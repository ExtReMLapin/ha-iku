"""Archive of the voice conversations and care of the claude.ai website session.

Every voice turn lives in a claude.ai conversation named "HA voice yyyy-mm-dd hh:mm". After a
turn, the whole conversation is exported to a Markdown file in the ``claude_conversations``
folder of the Home Assistant configuration (one file per conversation, rewritten as the
conversation grows). The same module watches the website session (it lasts about 28 days)
and offers the ``set_web_session`` service to renew it.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
import os
import re
import time
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import DOMAIN, LOGGER
from .voice_web import SESSION_LIFETIME_DAYS, VoiceWebError, get_voice_web, session_key

ARCHIVE_DIR = "claude_conversations"
# Names of the conversations this plugin creates ("Maison jj/mm" was the first, French, name).
# A digit must follow so that nobody else's conversation is ever filed or archived by mistake.
POD_CONVERSATION = re.compile(r"^(HA voice|Maison) \d")
SESSION_WARNING_DAYS = 18
ARCHIVE_DELAY = 3.0
# A conversation is archived on claude.ai this long after its last turn.
CLAIM_ARCHIVE_AFTER = 600.0
STALE_AFTER = 900.0

SERVICE_SET_SESSION = "set_web_session"
SERVICE_ARCHIVE = "archive_conversations"
NOTIFICATION_ID = f"{DOMAIN}_web_session"

SET_SESSION_SCHEMA = vol.Schema({vol.Required("cookie"): cv.string})
ARCHIVE_SCHEMA = vol.Schema({vol.Optional("limit", default=200): vol.All(int, vol.Range(min=1, max=500))})


# ---------------------------------------------------------------- rendering


def _local(value: str | None) -> datetime | None:
    parsed = dt_util.parse_datetime(value) if value else None
    return dt_util.as_local(parsed) if parsed else None


def _block_text(block: dict[str, Any]) -> str:
    kind = block.get("type")
    if kind == "text":
        return str(block.get("text") or "").strip()
    if kind == "tool_use":
        args = json.dumps(block.get("input") or {}, ensure_ascii=False)
        return f"> Tool `{block.get('name')}`: {args}"
    if kind == "tool_result":
        parts = block.get("content")
        if isinstance(parts, list):
            text = " ".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))
        else:
            text = str(parts or "")
        return f"> Result: {text.strip()}"
    return ""


def render_conversation(data: dict[str, Any]) -> str:
    """Return the Markdown of one exported conversation."""
    created = _local(data.get("created_at"))
    lines = [f"# {data.get('name') or 'Conversation'}", ""]
    if created:
        lines.append(f"Conversation of {created:%Y-%m-%d %H:%M} (claude.ai, `{data.get('uuid')}`).")
        lines.append("")
    for message in data.get("chat_messages", []):
        who = "User" if message.get("sender") == "human" else "Claude"
        when = _local(message.get("created_at"))
        stamp = f" ({when:%H:%M:%S})" if when else ""
        body = [t for t in (_block_text(b) for b in message.get("content", [])) if t]
        if not body and message.get("text"):
            body = [str(message["text"]).strip()]
        if not body:
            continue
        lines.append(f"**{who}**{stamp}:")
        lines.append("")
        lines.extend(body)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _file_name(data: dict[str, Any]) -> str:
    created = _local(data.get("created_at")) or dt_util.now()
    return f"{created:%Y-%m-%d_%H-%M}_{str(data.get('uuid', ''))[:8]}.md"


def _write_file(directory: str, name: str, text: str) -> str:
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, name)
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.replace(temp, path)
    return path


# ------------------------------------------------------------------ archive


async def async_archive_conversation(hass: HomeAssistant, conversation_id: str) -> str | None:
    """Export one conversation to its Markdown file; return the path."""
    web = get_voice_web(hass)
    org = await web.async_org()
    status, data = await web.async_request(
        "GET",
        f"/api/organizations/{org}/chat_conversations/{conversation_id}"
        "?tree=True&rendering_mode=messages&render_all_tools=true",
    )
    if status != 200 or not isinstance(data, dict):
        raise VoiceWebError(f"Could not read conversation {conversation_id[:8]} (HTTP {status})")
    text = render_conversation(data)
    return await hass.async_add_executor_job(
        _write_file, hass.config.path(ARCHIVE_DIR), _file_name(data), text
    )


async def async_archive_all(hass: HomeAssistant, limit: int = 200) -> int:
    """Export every voice conversation of the pod (used to catch up); return how many."""
    web = get_voice_web(hass)
    org = await web.async_org()
    status, data = await web.async_request(
        "GET", f"/api/organizations/{org}/chat_conversations?limit={limit}"
    )
    if status != 200 or not isinstance(data, list):
        raise VoiceWebError(f"Could not list the conversations (HTTP {status})")
    done = 0
    for item in data:
        if not POD_CONVERSATION.match(str(item.get("name", ""))):
            continue
        try:
            await async_archive_conversation(hass, str(item["uuid"]))
            done += 1
        except VoiceWebError as err:
            LOGGER.warning("Archive skipped: %s", err)
        await asyncio.sleep(0.2)
    return done


class ArchiveScheduler:
    """Export a conversation a little after each turn, and archive it on claude.ai once it is idle."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._timers: dict[str, asyncio.TimerHandle] = {}
        self._closers: dict[str, asyncio.TimerHandle] = {}

    @callback
    def schedule(self, conversation_id: str) -> None:
        for table, delay, job in (
            (self._timers, ARCHIVE_DELAY, self._export),
            (self._closers, CLAIM_ARCHIVE_AFTER, self._close),
        ):
            previous = table.pop(conversation_id, None)
            if previous is not None:
                previous.cancel()
            table[conversation_id] = self._hass.loop.call_later(
                delay, lambda job=job: self._hass.async_create_task(job(conversation_id))
            )

    async def _export(self, conversation_id: str) -> None:
        self._timers.pop(conversation_id, None)
        try:
            path = await async_archive_conversation(self._hass, conversation_id)
            LOGGER.debug("Conversation archived in %s", path)
        except Exception as err:  # noqa: BLE001 - archiving must never disturb a voice turn
            LOGGER.warning("Could not archive the conversation: %s", err)

    async def _close(self, conversation_id: str) -> None:
        self._closers.pop(conversation_id, None)
        try:
            await async_archive_conversation(self._hass, conversation_id)
            await async_set_archived(self._hass, conversation_id)
        except Exception as err:  # noqa: BLE001
            LOGGER.warning("Could not archive the conversation on claude.ai: %s", err)


async def async_set_archived(hass: HomeAssistant, conversation_id: str) -> None:
    """Archive a conversation on claude.ai (it leaves the main list, nothing is deleted)."""
    web = get_voice_web(hass)
    org = await web.async_org()
    status, _ = await web.async_request(
        "PUT", f"/api/organizations/{org}/chat_conversations/{conversation_id}", {"is_archived": True}
    )
    if status >= 300:
        raise VoiceWebError(f"Could not archive conversation {conversation_id[:8]} (HTTP {status})")


async def async_tidy(hass: HomeAssistant, limit: int = 200) -> tuple[int, int]:
    """Catch up: export every voice conversation of the pod, move it into the project, archive the idle ones.

    Returns (exported, archived).
    """
    web = get_voice_web(hass)
    org = await web.async_org()
    project = await web.async_project()
    status, data = await web.async_request(
        "GET", f"/api/organizations/{org}/chat_conversations?limit={limit}"
    )
    if status != 200 or not isinstance(data, list):
        raise VoiceWebError(f"Could not list the conversations (HTTP {status})")
    exported = archived = 0
    now = dt_util.utcnow()
    for item in data:
        if not POD_CONVERSATION.match(str(item.get("name", ""))):
            continue
        cid = str(item["uuid"])
        try:
            if project and item.get("project_uuid") != project:
                await web.async_request(
                    "PUT", f"/api/organizations/{org}/chat_conversations/{cid}", {"project_uuid": project}
                )
            await async_archive_conversation(hass, cid)
            exported += 1
            updated = dt_util.parse_datetime(item.get("updated_at") or "")
            idle = updated is None or (now - updated).total_seconds() > STALE_AFTER
            from . import timers

            if idle and not item.get("is_archived") and not timers.pinned(hass, cid):
                await async_set_archived(hass, cid)
                archived += 1
        except VoiceWebError as err:
            LOGGER.warning("Tidy skipped: %s", err)
        await asyncio.sleep(0.2)
    return exported, archived


# ------------------------------------------------------------------ session


class SessionError(ServiceValidationError):
    """A cookie that cannot be used; ``code`` is the key of the message shown in the form."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@callback
def async_notify_session_problem(hass: HomeAssistant, expired: bool, left_days: float | None = None) -> None:
    """Ask for a new cookie, once in a while: the sign-in prompt of the integration, or a note."""
    web = get_voice_web(hass)
    now = time.monotonic()
    if now - web.last_session_notice < 6 * 3600:
        return
    web.last_session_notice = now
    if expired:
        for entry in hass.config_entries.async_entries(DOMAIN):
            entry.async_start_reauth(hass)
        return
    left = max(0, round(left_days or 0))
    persistent_notification.async_create(
        hass,
        f"The claude.ai website session ends in about {left} day(s). Give a new cookie in the "
        "integration's Reconfigure menu (Settings, Devices & services).",
        title="Claude: website session",
        notification_id=NOTIFICATION_ID,
    )


async def async_check_session_age(hass: HomeAssistant) -> None:
    web = get_voice_web(hass)
    await web.async_load_cookie()
    left = web.session_days_left()
    if left is not None and left <= SESSION_LIFETIME_DAYS - SESSION_WARNING_DAYS:
        async_notify_session_problem(hass, expired=left <= 0, left_days=left)


def normalize_cookie(raw: str) -> str:
    """Accept a full Cookie header, a ``sessionKey=...`` pair, or the bare session key."""
    text = raw.strip().strip('"').strip()
    if text.lower().startswith("cookie:"):
        text = text[7:].strip()
    if "sessionKey=" in text:
        return text
    if re.fullmatch(r"[A-Za-z0-9_\-]{20,}", text):
        return f"sessionKey={text}"
    raise SessionError("cookie_format", "Cookie not recognised: expected the sessionKey value or the whole Cookie header")


async def async_set_web_session(hass: HomeAssistant, raw: str) -> None:
    """Check a new website cookie against claude.ai, then keep it as the session."""
    cookie = normalize_cookie(raw)
    web = get_voice_web(hass)
    try:
        status = await web.async_probe(cookie)
    except (aiohttp.ClientError, TimeoutError) as err:
        raise SessionError("cannot_connect", f"claude.ai could not be reached: {err}") from err
    if status != 200:
        raise SessionError("cookie_refused", f"claude.ai refused this session (HTTP {status}); nothing was changed")
    await web.async_load_cookie()
    same = session_key(cookie) == session_key(web.cookie())
    await web.async_save_cookie(cookie, web.expires if same else None)
    web.reset_session()
    persistent_notification.async_dismiss(hass, NOTIFICATION_ID)
    LOGGER.info("The claude.ai website session was renewed")


@callback
def async_register_services(hass: HomeAssistant) -> None:
    """Register the archive and session services once, and the daily session check."""
    if hass.services.has_service(DOMAIN, SERVICE_SET_SESSION):
        return

    async def _set_session(call: ServiceCall) -> None:
        await async_set_web_session(hass, call.data["cookie"])

    async def _archive(call: ServiceCall) -> None:
        try:
            exported, archived = await async_tidy(hass, call.data["limit"])
        except VoiceWebError as err:
            async_notify_session_problem(hass, expired=True)
            raise ServiceValidationError(str(err)) from err
        LOGGER.info(
            "%d conversation(s) exported to %s, %d archived on claude.ai",
            exported, hass.config.path(ARCHIVE_DIR), archived,
        )

    hass.services.async_register(DOMAIN, SERVICE_SET_SESSION, _set_session, schema=SET_SESSION_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_ARCHIVE, _archive, schema=ARCHIVE_SCHEMA)

    async def _daily(_now: datetime | None = None) -> None:
        await async_check_session_age(hass)
        try:
            await async_tidy(hass)
        except Exception as err:  # noqa: BLE001
            LOGGER.debug("Daily tidy skipped: %s", err)

    async_track_time_interval(hass, _daily, timedelta(hours=24))
    hass.async_create_task(_daily())
