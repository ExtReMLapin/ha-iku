"""Claude's full voice mode (the claude.ai web app) used as one Assist turn.

The speech-to-text entity opens a voice session and streams the microphone audio to it.
Claude's server finds the end of the sentence, transcribes, answers, calls the home tools
tool and speaks the reply. The conversation entity then takes the reply text, and the
text-to-speech entity takes the reply audio, from the very same session, so a single
Claude turn is spread over the three Assist stages.

This relies on the session of the claude.ai website (a cookie), the same one the text-to-speech
of announcements uses, and on an undocumented interface. The cookie lives in ``claude_web_session.txt`` in the
Home Assistant configuration folder; it is never logged.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import contextlib
import time
from email.utils import parsedate_to_datetime
import uuid
from typing import Any
from urllib.parse import urlencode

import aiohttp

from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import identity, usage_alerts
from .const import DOMAIN, LOGGER
from .tool_order import ToolOrder, ToolTicket
from .turn_registry import TurnRegistry, async_pick_speaking
from .voice_service import note_language

DATA_WEB = f"{DOMAIN}_voice_web"

# Drop-box: a file with this name in the configuration folder is imported, then deleted.
COOKIE_FILE = "claude_web_session.txt"
EXPIRY_FILE = "claude_web_session.expires"
# The website session lasts about this many days.
SESSION_LIFETIME_DAYS = 28
# claude.ai answers "rate limited" (HTTP 429) from the second message on to a session that has
# no device id: found by removing cookies one half at a time. Any random UUID is enough.
DEVICE_COOKIE = "anthropic-device-id"


def session_key(cookie: str | None) -> str:
    """The value of the sessionKey cookie, to tell one session from another."""
    for part in (cookie or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == "sessionKey":
            return value
    return ""


def with_device_id(cookie: str, previous: str | None = None) -> str:
    """Add a device id when the cookie has none: the one of the previous cookie, else a new one."""
    if f"{DEVICE_COOKIE}=" in cookie:
        return cookie
    for part in (previous or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == DEVICE_COOKIE and value:
            return f"{cookie}; {DEVICE_COOKIE}={value}"
    return f"{cookie}; {DEVICE_COOKIE}={uuid.uuid4()}"
BASE = "https://claude.ai"
WS_BASE = "wss://claude.ai"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
)

# A claude.ai conversation is reused while it was used less than this long ago
# Claude keeps the whole conversation, so this is how long it remembers what was said (Home
# Assistant itself forgets its own chat log after five minutes, which does not matter here).
CONVERSATION_TTL = 900.0
# How long one turn may take, from the first audio to the last, before it is dropped.
TURN_WATCHDOG = 90.0
# A claimed turn must be taken by the next stage within this time.
HANDOFF_TTL = 30.0
# Wait for the transcript this long after the first audio.
TRANSCRIPT_TIMEOUT = 25.0
# The text of an answer is written far faster than it is spoken: the audio is closed only
# after this long without any sound, never a fixed time after the text ended.
AUDIO_IDLE_SECONDS = 8.0

# Tools the voice session of claude.ai runs on its own side.
SERVER_TOOLS = frozenset({"web_search"})

# claude.ai project ("folder") that holds the voice conversations.
# Name of the claude.ai project that holds the voice conversations. The first version of this
# plugin named it in French: such a project is found, renamed and kept.
PROJECT_NAME = "Home Assistant voice"
LEGACY_PROJECT_NAMES = ("Maison (Home Assistant)",)
PROJECT_DESCRIPTION = "Voice conversations of the Home Assistant pod. Filed and archived automatically."
# Conversations created by this plugin are named "<CONVERSATION_NAME> <date> <time>".
CONVERSATION_NAME = "HA voice"
USE_PROJECT = True



def _cookie_expiry(morsel: Any) -> float | None:
    """End of a cookie, as a timestamp, from its Max-Age or Expires attribute."""
    try:
        if morsel["max-age"]:
            return time.time() + float(morsel["max-age"])
        if morsel["expires"]:
            return parsedate_to_datetime(morsel["expires"]).timestamp()
    except (TypeError, ValueError):
        pass
    return None


class VoiceWebError(Exception):
    """The web voice session could not be used."""


def _norm(text: str | None) -> str:
    return re.sub(r"[^\w]+", "", (text or "").lower())


class VoiceWeb:
    """Shared state: the website session, the conversation, and the hand-off between stages."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store = Store(hass, 1, f"{DOMAIN}.session", private=True)
        self._cookie: str | None = None
        self._expires: float | None = None
        self._saved = 0.0
        self._loaded = False
        self._dropbox_checked = 0.0
        self.org: str | None = None
        self._conv: str | None = None
        self._conv_used = 0.0
        # One conversation per satellite (option, see satellite_ctx.py): key = device id of the satellite.
        self._keyed: dict[str, Any] = {}
        self._keyed_lock = asyncio.Lock()
        # Turns between two Assist stages: one entry per overlapping turn, not one slot.
        self.turns = TurnRegistry(HANDOFF_TTL)
        self.last_session_notice = -1e9
        self._archiver: Any = None
        self.project: str | None = None
        self._instructions_digest: str | None = None

    # -- the website session -------------------------------------------------

    def cookie(self) -> str | None:
        """The cookie header of the website session (call ``async_load_cookie`` first)."""
        return self._cookie

    @property
    def expires(self) -> float | None:
        return self._expires

    def session_days_left(self) -> float | None:
        """Days before the session ends: the real date when the website gave it, else an estimate."""
        if self._cookie is None:
            return None
        if self._expires:
            return (self._expires - time.time()) / 86400
        if self._saved:
            return SESSION_LIFETIME_DAYS - (time.time() - self._saved) / 86400
        return None

    async def async_load_cookie(self) -> None:
        """Load the session from Home Assistant's private storage, and take any dropped file."""
        if not self._loaded:
            stored = await self._store.async_load() or {}
            self._cookie = stored.get("cookie") or None
            self._expires = stored.get("expires")
            self._saved = stored.get("saved") or 0.0
            self._loaded = True
            if self._cookie and (fixed := with_device_id(self._cookie)) != self._cookie:
                self._cookie = fixed
                await self._store.async_save({"cookie": fixed, "expires": self._expires, "saved": self._saved})
        now = time.monotonic()
        if now - self._dropbox_checked > 30.0:
            self._dropbox_checked = now
            await self._async_take_dropbox()

    async def async_save_cookie(self, cookie: str, expires: float | None = None) -> None:
        cookie = with_device_id(cookie, self._cookie)
        self._cookie, self._expires, self._saved, self._loaded = cookie, expires, time.time(), True
        await self._store.async_save({"cookie": cookie, "expires": expires, "saved": self._saved})

    async def _async_take_dropbox(self) -> None:
        """Import, then delete, a cookie file left in the configuration folder.

        A script may leave one there, and so did the first versions. The cookie then lives only
        in the private storage, never in a loose file.
        """
        path = self.hass.config.path(COOKIE_FILE)
        expiry_path = self.hass.config.path(EXPIRY_FILE)

        def _read() -> tuple[str, float | None] | None:
            try:
                with open(path, encoding="utf-8") as handle:
                    text = handle.read().strip()
            except OSError:
                return None
            try:
                with open(expiry_path, encoding="utf-8") as handle:
                    expires = float(handle.read().strip())
            except (OSError, ValueError):
                expires = None
            return text, expires

        def _remove() -> None:
            for name in (path, expiry_path):
                with contextlib.suppress(OSError):
                    os.remove(name)

        found = await self.hass.async_add_executor_job(_read)
        if found is None:
            return
        text, expires = found
        if text and text != self._cookie:
            await self.async_save_cookie(text, expires)
            self.reset_session()
            LOGGER.info("Took the website session from %s and deleted that file", COOKIE_FILE)
        await self.hass.async_add_executor_job(_remove)

    def headers(self) -> dict[str, str]:
        cookie = self.cookie()
        if not cookie:
            raise VoiceWebError("No website session: give the claude.ai cookie in the integration's Reconfigure menu")
        return {
            "Cookie": cookie,
            "User-Agent": USER_AGENT,
            "Origin": BASE,
            "Referer": f"{BASE}/new",
            "Accept": "application/json",
        }

    async def _request(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        await self.async_load_cookie()
        session = async_get_clientsession(self.hass)
        async with session.request(
            method,
            f"{BASE}{path}",
            headers={**self.headers(), "Content-Type": "application/json"},
            data=None if body is None else json.dumps(body),
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            raw = await resp.read()
        await self._async_keep_new_cookies(resp)
        self.note_status(resp.status)
        try:
            return resp.status, json.loads(raw) if raw else None
        except ValueError:
            return resp.status, raw[:200]

    async_request = _request

    def note_status(self, status: int) -> None:
        """Count a usage limit (429) or an expired session (401/403) and notify (usage_alerts)."""
        usage_alerts.note_status(self.hass, status, self.cookie())

    # -- keeping the session alive -------------------------------------------

    async def _async_keep_new_cookies(self, resp: aiohttp.ClientResponse) -> None:
        """Keep the cookies the website sends back, as a browser does.

        Only cookies we already hold are updated, and only to a new value; nothing is ever
        removed, and no value is logged.
        """
        if not self._cookie:
            return
        fresh = {name: morsel for name, morsel in resp.cookies.items() if morsel.value}
        pairs = [part.strip().split("=", 1) for part in self._cookie.split(";") if "=" in part]
        known = {name: i for i, (name, _value) in enumerate(pairs)}
        changed = []
        for name, morsel in fresh.items():
            if name in known and pairs[known[name]][1] != morsel.value:
                pairs[known[name]][1] = morsel.value
                changed.append(name)
        if not changed:
            return
        expires = self._expires
        if "sessionKey" in changed:
            expires = _cookie_expiry(fresh["sessionKey"])
        await self.async_save_cookie("; ".join(f"{n}={v}" for n, v in pairs), expires)
        if "sessionKey" in changed:
            end = time.strftime("%Y-%m-%d", time.localtime(expires)) if expires else "unknown"
            LOGGER.info("claude.ai renewed the website session (new end date %s)", end)
        else:
            LOGGER.debug("claude.ai refreshed %d cookie(s)", len(changed))

    async def async_probe(self, cookie: str) -> int:
        """Return the HTTP status of the website when it is given this cookie."""
        session = async_get_clientsession(self.hass)
        async with session.get(
            f"{BASE}/api/organizations",
            headers={"Cookie": cookie, "User-Agent": USER_AGENT, "Origin": BASE, "Accept": "application/json"},
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            await resp.read()
            return resp.status

    async def async_project(self) -> str | None:
        """Return the claude.ai project that holds the voice conversations (created if missing)."""
        if self.project:
            return self.project
        org = await self.async_org()
        status, data = await self._request("GET", f"/api/organizations/{org}/projects?limit=100")
        if status == 200 and isinstance(data, list):
            for item in data:
                if item.get("name") == PROJECT_NAME:
                    self.project = str(item["uuid"])
                    return self.project
            for item in data:
                if item.get("name") in LEGACY_PROJECT_NAMES:
                    self.project = str(item["uuid"])
                    await self._request(
                        "PUT",
                        f"/api/organizations/{org}/projects/{self.project}",
                        {"name": PROJECT_NAME, "description": PROJECT_DESCRIPTION},
                    )
                    return self.project
        status, data = await self._request(
            "POST",
            f"/api/organizations/{org}/projects",
            {
                "name": PROJECT_NAME,
                "description": PROJECT_DESCRIPTION,
                "is_private": True,
            },
        )
        if status < 300 and isinstance(data, dict) and data.get("uuid"):
            self.project = str(data["uuid"])
        else:
            LOGGER.warning("Could not create the claude.ai project (HTTP %s)", status)
        return self.project

    # -- the home: the very tools of the Home Assistant agent ----------------------------

    def _home_api_ids(self) -> list[str]:
        """The tools API of the first conversation agent (Assist plus the plugin's own tools)."""
        from homeassistant.helpers import llm

        from .api import api_id_for_subentry

        for entry in self.hass.config_entries.async_entries(DOMAIN):
            for sub in entry.subentries.values():
                if sub.subentry_type == "conversation":
                    return [api_id_for_subentry(sub.subentry_id)]
        return [llm.LLM_API_ASSIST]

    async def async_home_api(self, llm_context: Any = None) -> Any:
        """Return the tools API of the Home Assistant agent (Assist plus the plugin's own tools)."""
        from homeassistant.helpers import llm

        api_ids = self._home_api_ids()
        if llm_context is None:
            # The voice session registers its tools before Home Assistant says which agent will
            # answer. Some tools (timers) are only offered to a known agent: give it ours.
            from homeassistant.helpers import entity_registry as er

            agent_id = next(
                (e.entity_id for e in er.async_get(self.hass).entities.values()
                 if e.platform == DOMAIN and e.domain == "conversation"),
                None,
            )
            llm_context = llm.LLMContext(
                platform=DOMAIN,
                context=Context(),
                language=None,
                assistant="conversation",
                device_id=None,
                agent_id=agent_id,
            )
        return await llm.async_get_api(self.hass, api_ids, llm_context)

    async def async_sync_instructions(self, api: Any) -> bool:
        """Keep the instructions of the claude.ai project in step with the home.

        Returns True when new instructions were sent. A conversation that is already open keeps
        the instructions it began with, so the caller starts a new one in that case.

        The voice session takes no system prompt, but it follows the instructions of its
        project: they carry the persona and the overview of areas and devices.
        """
        from .voice_tools import instructions

        text = instructions(self.hass)
        digest = hashlib.sha256(text.encode()).hexdigest()
        if digest == self._instructions_digest:
            return False
        project = await self.async_project()
        if not project:
            return False
        org = await self.async_org()
        status, _ = await self._request(
            "PUT", f"/api/organizations/{org}/projects/{project}", {"prompt_template": text}
        )
        if status < 300:
            self._instructions_digest = digest
            return True
        LOGGER.warning("Could not update the project instructions (HTTP %s)", status)
        return False

    def reset_session(self) -> None:
        """Forget what depends on the previous cookie."""
        self.project = None
        self._instructions_digest = None
        self.org = None
        self._conv = None
        self._keyed.clear()

    def schedule_archive(self, conversation_id: str) -> None:
        """Archive the conversation on claude.ai once it is idle (nothing is written on the host)."""
        from .web_archive import ArchiveScheduler

        if self._archiver is None:
            self._archiver = ArchiveScheduler(self.hass)
        self._archiver.schedule(conversation_id)

    async def async_org(self) -> str:
        if self.org:
            return self.org
        status, data = await self._request("GET", "/api/organizations")
        if status in (401, 403):
            from .web_archive import async_notify_session_problem

            async_notify_session_problem(self.hass, expired=True)
        if status != 200 or not isinstance(data, list) or not data:
            raise VoiceWebError(f"The website session was refused (HTTP {status}); log in again")
        self.org = str(data[0]["uuid"])
        return self.org

    async def async_conversation(self, api: Any = None, key: str = "") -> tuple[str, str]:
        """Return (organization, conversation), creating a conversation when the last one is stale.

        ``key`` (a satellite's device id) asks for the conversation of that satellite; "" is the shared one.
        """
        if key:
            from .satellite_ctx import async_keyed_conversation

            return await async_keyed_conversation(self, api, key)
        org = await self.async_org()
        now = time.monotonic()
        from . import timers

        pinned = timers.pinned(self.hass, self._conv)
        stale = now - self._conv_used > CONVERSATION_TTL and not pinned
        if self._conv is not None and not stale and api is not None and not pinned:
            # A renamed device or a new alias: the open conversation still has the old names.
            try:
                if await self.async_sync_instructions(api):
                    LOGGER.info("The home changed: starting a new Claude conversation with the new names")
                    stale = True
            except VoiceWebError:
                pass
        if self._conv is None or stale:
            conv = str(uuid.uuid4())
            name = f"{CONVERSATION_NAME} " + dt_util.now().strftime("%Y-%m-%d %H:%M")
            if api is not None:
                try:
                    await self.async_sync_instructions(api)
                except VoiceWebError:
                    pass
            body: dict[str, Any] = {"uuid": conv, "name": name}
            try:
                if USE_PROJECT and (project := await self.async_project()):
                    body["project_uuid"] = project
            except VoiceWebError:
                pass
            status, data = await self._request(
                "POST", f"/api/organizations/{org}/chat_conversations", body
            )
            if status >= 300:
                raise VoiceWebError(f"Could not create a conversation (HTTP {status})")
            self._conv = conv
        self._conv_used = now
        return org, self._conv

    def touch(self, conv: str | None = None) -> None:
        from .satellite_ctx import touch_keyed

        if not touch_keyed(self, conv):
            self._conv_used = time.monotonic()

    async def async_post_tool_result(
        self, org: str, conv: str, tool_use_id: str, text: str, is_error: bool
    ) -> None:
        status, _ = await self._request(
            "POST",
            f"/api/organizations/{org}/chat_conversations/{conv}/tool_result",
            {"tool_use_id": tool_use_id, "content": [{"type": "text", "text": text}], "is_error": is_error},
        )
        if status >= 300:
            LOGGER.warning("The tool result was refused (HTTP %s)", status)

    # -- hand-off between the three Assist stages -----------------------------

    @property
    def pending(self) -> VoiceTurn | None:
        """The oldest turn waiting for the conversation stage (None when there is none)."""
        return self.turns.oldest_pending

    @property
    def speaking(self) -> VoiceTurn | None:
        """The oldest turn waiting for the text-to-speech stage (None when there is none)."""
        return self.turns.oldest_speaking

    def hand_over(self, turn: VoiceTurn) -> None:
        turn.handed_at = time.monotonic()
        turn.mark("stt_returned")
        self.turns.purge()
        self.turns.add_pending(turn)

    def claim(self, text: str) -> VoiceTurn | None:
        """The conversation stage takes the turn whose transcript it was just given."""
        turn = self.turns.claim(text)
        if turn is not None:
            turn.mark("agent_started")
        return turn

    def take_speaking(self, first_text: str | None = None) -> VoiceTurn | None:
        """The text-to-speech stage takes the audio of the turn being answered."""
        turn = self.turns.take_speaking(first_text)
        if turn is not None:
            turn.mark("tts_started")
        return turn

    async def async_take_speaking(self, message_gen: Any) -> tuple[VoiceTurn | None, Any]:
        """Like ``take_speaking``, telling overlapping turns apart by the text being spoken.

        Returns the turn and the text generator to keep using (its first piece is read when
        several turns are waiting).
        """
        turn, message_gen = await async_pick_speaking(self.turns, message_gen)
        if turn is not None:
            turn.mark("tts_started")
        return turn, message_gen

    def discard(self, turn: VoiceTurn) -> None:
        """Forget a turn that ended without being handed on."""
        self.turns.discard(turn)


def get_voice_web(hass: HomeAssistant) -> VoiceWeb:
    if DATA_WEB not in hass.data:
        hass.data[DATA_WEB] = VoiceWeb(hass)
    return hass.data[DATA_WEB]


class VoiceTurn:
    """One spoken exchange with Claude's voice mode."""

    def __init__(
        self, hass: HomeAssistant, web: VoiceWeb, language: str, voice: str, speed: float, model: str | None = None
    ) -> None:
        self.hass = hass
        self.model = model
        self.model_seen: str | None = None
        self.web = web
        self.language = language.split("-")[0]
        note_language(language)
        self.voice = voice
        self.speed = speed
        self.transcript: asyncio.Future[str | None] = hass.loop.create_future()
        self.transcript_text = ""
        self.text_q: asyncio.Queue[tuple | None] = asyncio.Queue()
        self.audio_q: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._audio_seen = time.monotonic()
        self._audio_closed = False
        self.handed_at = time.monotonic()
        self.t_open = time.monotonic()
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._reader: asyncio.Task | None = None
        self._ready = False
        self._buffer: list[bytes] = []
        self._tool_calls: dict[int, list[str]] = {}
        self._done_tools: set[str] = set()
        self._tasks: set[asyncio.Task] = set()
        self._org = ""
        self._conv = ""
        self._closed = False
        self._watchdog: asyncio.TimerHandle | None = None
        self.marks: dict[str, float] = {}
        self._speech_end_ms: int | None = None
        self.input_ends = 0
        self.tool_specs: list[dict[str, Any]] = []
        self._tool_names: dict[str, str] = {}
        # Tools that change something run in the order they arrived (reads do not wait).
        self._tool_order = ToolOrder(hass.loop)
        self._api: Any = None
        self.llm_context: Any = None
        # Who is asking: a spoken confirmation must come from a LATER turn than the question.
        self.token = uuid.uuid4().hex
        # Identity: a speaker provider, if any, gets the audio of this turn while Claude does.
        self.turn_id = self.token
        identity.start_turn(hass, self.turn_id, self.language)
        self.claimed = asyncio.Event()
        # The satellite that speaks, as far as the speech step can tell (satellite_ctx; None when off).
        self.place: Any = None
        # What Claude said so far: lets the speech stage tell overlapping turns apart.
        self.reply_text = ""
        self._resolve_timer: asyncio.TimerHandle | None = None
        self.fed_bytes = 0
        self._last_feed = 0.0

    def mark(self, name: str) -> None:
        """Record when something happened in this turn (first time only)."""
        self.marks.setdefault(name, time.monotonic())

    def timeline(self) -> dict[str, int]:
        """Milliseconds of each step, counted from the end of the speech."""
        ref = self.marks.get("speech_end") or self.marks.get("audio_first") or self.t_open
        return {k: round((v - ref) * 1000) for k, v in sorted(self.marks.items(), key=lambda kv: kv[1])}

    async def async_open(self) -> None:
        self.mark("open")
        from . import satellite_ctx

        # NEEDS HARDWARE TEST: that this estimate names the satellite that spoke (see satellite_ctx.listening_place)
        self.place = satellite_ctx.listening_place(self.hass)
        if self.place is not None:
            satellite_ctx.remember_turn(self.hass, self)
        await self.web.async_load_cookie()
        self._api = await self.web.async_home_api()
        from .voice_tools import build_tools

        if self.place is not None and getattr(self, "llm_context", None) is None:
            # A tool that runs before the conversation step answers names the satellite anyway.
            self.llm_context = satellite_ctx.fallback_context(self.hass, self._api, self.place)
        self.tool_specs, self._tool_names = build_tools(self._api, satellite_ctx.tools_room(self.hass, self.place))
        key = satellite_ctx.conversation_key(self.hass, self.place)
        if key:
            self._org, self._conv = await self.web.async_conversation(self._api, key)
        else:
            self._org, self._conv = await self.web.async_conversation(self._api)
        params = {
            "input_encoding": "linear16",
            "input_sample_rate": "16000",
            "input_channels": "1",
            "output_format": "pcm_16000",
            "language": self.language,
            "timezone": str(self.hass.config.time_zone),
            "tts_speed": f"{self.speed:.2f}",
            "server_interrupt_enabled": "false",
            "client_aec": "false",
            "client_platform": "web_claude_ai",
            "entry_source": "chat_button",
            "connect_reason": "initial",
            "voice": self.voice,
            "capabilities": "client_tools",
        }
        if self.model:
            params["model"] = self.model
        url = f"{WS_BASE}/api/ws/voice/organizations/{self._org}/chat_conversations/{self._conv}?{urlencode(params)}"
        session = async_get_clientsession(self.hass)
        headers = self.web.headers()
        headers.pop("Accept", None)
        try:
            self._ws = await session.ws_connect(url, headers=headers, max_msg_size=0, heartbeat=20)
        except aiohttp.WSServerHandshakeError as err:
            self.web.note_status(err.status)
            raise
        self.mark("ws_connected")
        self._reader = self.hass.async_create_background_task(self._read(), "claude voice turn")
        self._watchdog = self.hass.loop.call_later(TURN_WATCHDOG, lambda: self.hass.async_create_task(self.async_close()))

    def feed(self, chunk: bytes) -> None:
        """Send microphone audio (16 kHz mono 16-bit PCM); kept until the session is ready."""
        if self._closed or self.transcript.done():
            # Once the sentence is taken, more sound would only restart the server's
            # listening and cancel the answer being prepared.
            return
        self.mark("audio_first")
        identity.feed(self.hass, self.turn_id, chunk)
        self.fed_bytes += len(chunk)
        self._last_feed = time.monotonic()
        if not self._ready:
            self._buffer.append(chunk)
            return
        self._send_bytes(chunk)

    def _send_bytes(self, chunk: bytes) -> None:
        if self._ws is not None and not self._ws.closed:
            self._track(self._ws.send_bytes(chunk))

    def _send_json(self, payload: dict[str, Any]) -> None:
        if self._ws is not None and not self._ws.closed:
            self._track(self._ws.send_str(json.dumps(payload)))

    def _track(self, coro) -> None:
        task = self.hass.async_create_background_task(coro, "claude voice send")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # -- incoming frames --------------------------------------------------------

    async def _read(self) -> None:
        assert self._ws is not None
        try:
            async for msg in self._ws:
                if msg.type == aiohttp.WSMsgType.BINARY:
                    self.mark("reply_audio_first")
                    self._audio_seen = time.monotonic()
                    self.audio_q.put_nowait(msg.data)
                elif msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        self._on_frame(json.loads(msg.data))
                    except Exception:  # noqa: BLE001 - one bad frame must not end the turn
                        LOGGER.debug("Unreadable voice frame", exc_info=True)
                else:
                    break
        except Exception:  # noqa: BLE001
            LOGGER.debug("The voice session ended with an error", exc_info=True)
        finally:
            self._finish()

    def _finish(self) -> None:
        if not self.transcript.done():
            self.transcript.set_result(None)
        self.text_q.put_nowait(None)
        self._close_audio()

    def _close_audio(self) -> None:
        if not self._audio_closed:
            self._audio_closed = True
            self.audio_q.put_nowait(None)

    def _watch_audio(self) -> None:
        """Close the audio once no sound has come for AUDIO_IDLE_SECONDS."""
        if self._audio_closed:
            return
        idle = time.monotonic() - self._audio_seen
        if idle >= AUDIO_IDLE_SECONDS:
            self._close_audio()
        else:
            self.hass.loop.call_later(AUDIO_IDLE_SECONDS - idle, self._watch_audio)

    def _on_frame(self, frame: dict[str, Any]) -> None:
        kind = frame.get("type")
        if kind not in ("tts_word",):
            LOGGER.debug(
                "voice frame +%dms %s %s",
                round((time.monotonic() - self.t_open) * 1000),
                kind,
                json.dumps(frame, ensure_ascii=False)[:160],
            )
        if kind == "session_server_initialized":
            self.mark("session_ready")
            self._send_json({"type": "tools_register", "data": {"tools": self.tool_specs}})
            self._ready = True
            for chunk in self._buffer:
                self._send_bytes(chunk)
            self._buffer.clear()
        elif kind == "user_input_end":
            # The server may announce an end of sentence on a pause, then another one when
            # the person goes on: the last one before the answer is the real end.
            if "audio_first" in self.marks:
                offset = frame.get("speech_end_offset_ms")
                if isinstance(offset, (int, float)):
                    self.marks["speech_end"] = self.marks["audio_first"] + offset / 1000.0
            self.marks["end_detected"] = time.monotonic()
            self.input_ends += 1
        elif kind == "message_complete":
            data = frame.get("data") or {}
            if data.get("sender") == "human" and not self.transcript.done():
                self.mark("transcript_final")
                parts = [b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"]
                self.transcript_text = "".join(parts).strip()
                # The server cuts at short pauses and holds its answer while the person
                # goes on talking: the sentence is final when Claude starts to answer
                # (or, failing that, after a short wait).
                if self._resolve_timer is not None:
                    self._resolve_timer.cancel()
                self._resolve_timer = self.hass.loop.call_later(3.0, self._resolve)
            elif data.get("sender") != "human":
                self.mark("reply_complete")
        elif kind == "transcript_empty":
            if not self.transcript.done():
                self.transcript.set_result(None)
        elif kind == "message_sse":
            event = frame.get("event") or {}
            self._on_sse(event.get("data", event))
        elif kind == "playback_end":
            self.mark("reply_audio_end")
            self._close_audio()
        elif kind == "error":
            LOGGER.warning("Voice session error: %s", json.dumps(frame)[:300])

    def _resolve(self) -> None:
        """Hand the final sentence to the Assist pipeline."""
        if self._resolve_timer is not None:
            self._resolve_timer.cancel()
            self._resolve_timer = None
        if not self.transcript.done() and self.transcript_text:
            self.mark("transcript_given")
            self.transcript.set_result(self.transcript_text)

    def _on_sse(self, ev: dict[str, Any]) -> None:
        etype = ev.get("type")
        index = ev.get("index")
        if etype == "message_start":
            self.model_seen = (ev.get("message") or {}).get("model") or self.model_seen
            from .models import note_served

            note_served(self.hass, self.model_seen)
            LOGGER.debug("Model that answers: %s (asked: %s)", self.model_seen, self.model or "default")
            seen, asked = self.model_seen, self.model
            if seen and asked and seen != asked and not asked.startswith(seen):
                LOGGER.warning(
                    "The voice session answered with %s, not the %s that was asked: check the model setting",
                    seen, asked,
                )
            self._resolve()
        elif etype == "content_block_start":
            block = ev.get("content_block") or {}
            # Tools that claude.ai runs by itself (web search) are not ours to execute.
            if block.get("type") == "tool_use" and block.get("name") not in SERVER_TOOLS:
                self._tool_calls[index] = [block.get("id", ""), block.get("name", ""), ""]
        elif etype == "content_block_delta":
            delta = ev.get("delta") or {}
            if delta.get("type") == "text_delta":
                self.mark("reply_text_first")
                self.reply_text += delta.get("text", "")
                self.text_q.put_nowait(("text", delta.get("text", "")))
            elif delta.get("type") == "input_json_delta" and index in self._tool_calls:
                self._tool_calls[index][2] += delta.get("partial_json", "")
        elif etype == "content_block_stop" and index in self._tool_calls:
            tool_id, name, raw = self._tool_calls.pop(index)
            if tool_id and tool_id not in self._done_tools:
                self._done_tools.add(tool_id)
                try:
                    args = json.loads(raw or "{}")
                except ValueError:
                    args = {}
                self.mark("tool_called")
                if not self._declared(name):
                    # Same filter as a typed turn (``text_turn``): only a tool that was sent to Claude runs.
                    self._track(self._refuse_undeclared(tool_id, name))
                    return
                self.text_q.put_nowait(("tool_call", tool_id, name, args))
                self._track(self._run_tool(tool_id, name, raw, self._tool_order.ticket(name)))
        elif etype == "message_stop":
            self.text_q.put_nowait(None)
            # The audio normally ends with ``playback_end``; do not wait forever if it does not.
            self.hass.loop.call_later(AUDIO_IDLE_SECONDS, self._watch_audio)

    # -- the tool -------------------------------------------------------------------

    def _declared(self, name: str) -> bool:
        """Is this a tool that was sent to Claude for this turn?"""
        return name in self._tool_names or any(spec.get("name") == name for spec in self.tool_specs)

    async def _refuse_undeclared(self, tool_id: str, name: str) -> None:
        """A tool call for a name that was never declared: nothing runs, and Claude is told so.

        NEEDS HARDWARE TEST: with the real claude.ai voice session, see whether it ever emits a tool_use
        for a name that tools_register did not list, and that it takes this error result without hanging.
        """
        from .preflight import known_names, unknown_tool_text

        LOGGER.warning("Claude called a tool that was not offered (%s): not run", str(name)[:60])
        text = unknown_tool_text(name, known_names(self.hass, self._tool_names) | {s["name"] for s in self.tool_specs})
        try:
            await self.web.async_post_tool_result(self._org, self._conv, tool_id, text, True)
        except Exception:  # noqa: BLE001
            LOGGER.warning("Could not return the tool result", exc_info=True)

    async def _run_tool(self, tool_id: str, name: str, raw: str, ticket: ToolTicket | None = None) -> None:
        from . import context_wait

        asked = context_wait.now()  # the 15 s of claude.ai count from here, the line of changes included
        try:
            if ticket is not None:
                await ticket.wait_turn()
            await self._run_tool_now(tool_id, name, raw, asked)
        finally:
            if ticket is not None:
                ticket.release()

    async def _run_tool_now(self, tool_id: str, name: str, raw: str, asked: float | None = None) -> None:
        from . import context_wait
        from .tool_runner import async_execute_tool

        try:
            args = json.loads(raw or "{}")
        except ValueError:
            args = {}
        # Home Assistant knows which satellite is speaking once the agent has the turn: wait for it,
        # within the time the tool has left (see context_wait).
        # NEEDS HARDWARE TEST: with LATENCY_LOG on, read the delay between the tool call and the claim
        # on the Pi 4 with a real satellite (see HARDWARE_TESTS.md), then tune CONTEXT_WAIT_SECONDS.
        llm_context = await context_wait.async_wait_for_context(
            self.hass, self, name, context_wait.now() if asked is None else asked
        )
        text, is_error = await async_execute_tool(
            self.hass, self.web, llm_context, self._tool_names, self.token, name, args,
            self._org, self._conv, self.turn_id,
        )
        self.mark("tool_done")
        self.text_q.put_nowait(("tool_result", tool_id, name, text, is_error))
        try:
            await self.web.async_post_tool_result(self._org, self._conv, tool_id, text, is_error)
        except Exception:  # noqa: BLE001
            LOGGER.warning("Could not return the tool result", exc_info=True)

    # -- closing --------------------------------------------------------------------

    async def async_close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.web.discard(self)
        if "audio_first" in self.marks:
            timeline = self.timeline()
            LOGGER.info(
                "Voice turn (%d characters heard): %d end(s) of sentence, %.1f s of audio sent, timeline (ms after the last end of speech): %s",
                len(self.transcript_text),
                self.input_ends,
                self.fed_bytes / 32000,
                timeline,
            )
            self.hass.bus.async_fire(f"{DOMAIN}_voice_turn", {"timeline_ms": timeline})  # never the words heard
        if self._resolve_timer is not None:
            self._resolve_timer.cancel()
        if self._watchdog is not None:
            self._watchdog.cancel()
        self.web.touch(self._conv)
        if self.transcript_text and self._conv:
            self.web.schedule_archive(self._conv)
        if self._ws is not None and not self._ws.closed:
            try:
                await self._ws.close()
            except Exception:  # noqa: BLE001
                pass
        if self._reader is not None and not self._reader.done():
            self._reader.cancel()
        self._finish()
