"""A turn of conversation in writing, on the same Claude conversation as the voice.

The claude.ai chat accepts the same client tools as the voice session. This module posts a text
message with the tools of the home, reads the stream of the answer, runs every tool Claude asks
for (the result goes back while the stream is open) and returns the final text. It serves what
does not come from a voice session: text typed in the Assist window, and the end of a timer.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import turn_origin
from .const import LOGGER
from .voice_web import BASE, VoiceWeb, VoiceWebError

TURN_TIMEOUT = 120


async def _refusal_detail(resp: aiohttp.ClientResponse) -> str:
    """Why claude.ai refused: its error message and the wait it asks for (never a cookie)."""
    detail = ""
    if wait := resp.headers.get("Retry-After"):
        detail += f", retry after {wait[:20]} s"
    try:
        raw = (await resp.content.read(600)).decode("utf-8", "replace")
        data = json.loads(raw)
        error = data.get("error", data) if isinstance(data, dict) else {}
        message = error.get("message") if isinstance(error, dict) else None
        kind = error.get("type") if isinstance(error, dict) else None
        text = " ".join(str(part) for part in (kind, message) if part)
    except (ValueError, aiohttp.ClientError):
        text = raw.strip()[:160] if "raw" in locals() else ""
    return f"{detail}: {text[:200]}" if text else detail


async def async_text_turn(
    hass: HomeAssistant,
    web: VoiceWeb,
    prompt: str,
    llm_context: Any,
    org: str | None = None,
    conv: str | None = None,
    origin: str = turn_origin.HUMAN,
) -> str:
    """Send ``prompt`` to a Claude conversation, run its tools, return what it finally says.

    ``origin``: a person typed the text (the default), or the home woke Claude up (a timer that ended):
    then no tool of this turn can open an access or confirm anything (``turn_origin``).
    """
    import uuid

    from . import satellite_ctx
    from .tool_runner import async_execute_tool
    from .voice_tools import build_tools

    turn_key = uuid.uuid4().hex  # tells one typed turn from the next (see turn_origin)
    api = await web.async_home_api(llm_context)
    place = satellite_ctx.text_place(hass, llm_context)  # None unless an option needs it
    if not org or not conv:
        key = satellite_ctx.conversation_key(hass, place)
        org, conv = await (web.async_conversation(api, key) if key else web.async_conversation(api))
    if origin == turn_origin.HUMAN:
        turn_origin.begin_turn(hass, turn_key, conv)  # a typed "no" is a turn too, even without a tool
    specs, names = build_tools(api, satellite_ctx.tools_room(hass, place))
    client_tools = {spec["name"] for spec in specs}
    token = f"text-{conv}"

    await web.async_load_cookie()
    headers = {**web.headers(), "Content-Type": "application/json", "Accept": "text/event-stream"}
    body = {
        "prompt": prompt,
        "timezone": str(hass.config.time_zone),
        "attachments": [],
        "files": [],
        "rendering_mode": "messages",
        "tools": specs,
    }
    from .models import DEFAULT_MODEL
    from .tts import async_load_settings

    body["model"] = (await async_load_settings(hass)).get("model") or DEFAULT_MODEL
    session = async_get_clientsession(hass)
    blocks: dict[int, dict[str, Any]] = {}
    texts: list[str] = []
    jobs: list[asyncio.Task] = []

    async def _run(tool_id: str, name: str, raw: str) -> None:
        try:
            args = json.loads(raw or "{}")
        except ValueError:
            args = {}
        text, is_error = await async_execute_tool(
            hass, web, llm_context, names, token, name, args, org, conv, turn_key=turn_key, origin=origin
        )
        try:
            await web.async_post_tool_result(org, conv, tool_id, text, is_error)
        except Exception:  # noqa: BLE001
            LOGGER.warning("Could not return the tool result", exc_info=True)

    async with asyncio.timeout(TURN_TIMEOUT):
        async with session.post(
            f"{BASE}/api/organizations/{org}/chat_conversations/{conv}/completion",
            headers=headers,
            data=json.dumps(body),
            timeout=aiohttp.ClientTimeout(total=TURN_TIMEOUT, sock_read=60),
        ) as resp:
            if resp.status != 200:
                web.note_status(resp.status)
                raise VoiceWebError(f"The text turn was refused (HTTP {resp.status}){await _refusal_detail(resp)}")
            async for raw in resp.content:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                try:
                    event = json.loads(line[5:].strip())
                except ValueError:
                    continue
                kind = event.get("type")
                index = event.get("index", -1)
                if kind == "content_block_start":
                    block = event.get("content_block") or {}
                    blocks[index] = {"type": block.get("type"), "name": block.get("name"), "id": block.get("id"), "json": ""}
                elif kind == "content_block_delta":
                    delta = event.get("delta") or {}
                    block = blocks.get(index)
                    if block is None:
                        continue
                    if delta.get("type") == "input_json_delta":
                        block["json"] += delta.get("partial_json", "")
                    elif block["type"] == "text" and delta.get("text"):
                        texts.append(delta["text"])
                elif kind == "content_block_stop":
                    block = blocks.pop(index, None)
                    if block and block["type"] == "tool_use" and block["name"] in client_tools:
                        # What was said before a tool is not the answer: keep what comes after.
                        texts.clear()
                        jobs.append(asyncio.create_task(_run(block["id"], block["name"], block["json"])))
                elif kind == "error":
                    raise VoiceWebError("Claude refused the text turn")
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
    if conv == getattr(web, "_conv", None):
        web.touch()
    else:
        satellite_ctx.touch_keyed(web, conv)
    await web._async_keep_new_cookies(resp)
    return "".join(texts).strip()
