"""The satellite that speaks: its room as information, and one claude.ai conversation per satellite.

Home Assistant tells the conversation agent which device is talking (``device_id`` of the
request). It tells the speech-to-text step nothing: the voice session of claude.ai is opened
there, before anyone knows which satellite it is. Three things are built on that, all behind
options that are OFF by default (see ``const.OPT_*``), so that a home with one pod behaves as
before:

- the room as a fact. One factual line, "This request comes from the room <Room>", given to
  Claude in the first tool result of a turn, in the text of a written turn, and (option
  ``tools``) in the description of the tools that take an ``area``. The code never picks a
  device because of it: it only says where the request comes from, and Claude decides what
  "the light" means. Home Assistant already uses the same room for homonymous names.
- one claude.ai conversation per satellite, so that "turn it off" said in the bedroom is not
  read against what was said in the living room. Created when the satellite first speaks,
  renewed on the same rules as the shared one (idle time, changed home) and when the satellite
  is moved to another room. ``auto`` separates only when there are two satellites or more.
- the small hooks of the options that need a microphone: ``listen_again`` (see below).

The satellite of a spoken turn is an ESTIMATE at the speech-to-text step (Home Assistant does
not say): the one satellite that is ``listening`` and has no open turn yet. Two candidates, or
none, mean no estimate (the shared conversation), never a guess. The conversation step gives
the real device, which is compared with the estimate and counted (``mismatches``).

``listen_again``: an answer that ends with a question mark already reopens the microphone,
Home Assistant derives ``continue_conversation`` from the text of the chat log. The tool lets
Claude ask for the same without a question; the flag is set on the result of the turn.

Barge-in (stopping the reply by speaking again) is not here on purpose: it is done by the
satellite (wake word during the playback), and Home Assistant gives a custom agent no call to
stop a playback. See HARDWARE_TESTS.md.
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
from dataclasses import dataclass
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.helpers.storage import Store

from .const import DOMAIN, LOGGER, OPT_CONVERSATIONS, OPT_RELISTEN, OPT_ROOM, OPT_TIMER_CONTROLS

OFF = "off"
ROOM_RESULT = "result"  # the line in the first tool result and in a written turn
ROOM_TOOLS = "tools"  # ... and in the description of the tools that take an area
CONV_AUTO = "auto"  # one conversation per satellite when there are two or more
CONV_ALWAYS = "always"  # even with a single satellite (for trials)

DEFAULTS: dict[str, Any] = {
    OPT_ROOM: OFF,
    OPT_CONVERSATIONS: OFF,
    OPT_TIMER_CONTROLS: False,
    OPT_RELISTEN: False,
}
CHOICES: dict[str, tuple[str, ...]] = {
    OPT_ROOM: (OFF, ROOM_RESULT, ROOM_TOOLS),
    OPT_CONVERSATIONS: (OFF, CONV_AUTO, CONV_ALWAYS),
}

STORE_VERSION = 1
DATA_OPTIONS = f"{DOMAIN}_satellite_options"
DATA_OPEN = f"{DOMAIN}_satellite_open_turns"
DATA_MISMATCH = f"{DOMAIN}_satellite_mismatch"
DATA_STAMPED = f"{DOMAIN}_satellite_stamped"
DATA_RELISTEN = f"{DOMAIN}_satellite_relisten"
DATA_WEB = f"{DOMAIN}_voice_web"

SAT_DOMAIN = "assist_satellite"
STAMP_TTL = 600.0
STAMP_MAX = 200
# A conversation nobody used for this many times its time to live is forgotten.
PURGE_FACTOR = 2.0
# The microphone is reopened at most this many times in a row, and a pause this long breaks the chain.
MAX_CHAIN = 3
CHAIN_WINDOW = 60.0


# ---------------------------------------------------------------- the options


async def async_load_options(hass: HomeAssistant) -> dict[str, Any]:
    """Load the options once (a private file of the plugin, next to the voice settings)."""
    if DATA_OPTIONS not in hass.data:
        stored = await Store(hass, STORE_VERSION, f"{DOMAIN}.satellite").async_load() or {}
        hass.data[DATA_OPTIONS] = {name: _valid(name, stored.get(name)) for name in DEFAULTS}
    return hass.data[DATA_OPTIONS]


def _valid(name: str, value: Any) -> Any:
    """The value if it is allowed for this option, else the default (off)."""
    default = DEFAULTS[name]
    if name in CHOICES:
        return value if value in CHOICES[name] else default
    return value if isinstance(value, bool) else default


def option(hass: HomeAssistant, name: str) -> Any:
    """The value of an option. Not loaded yet, or a bare test object: the default (off)."""
    data = getattr(hass, "data", None)
    stored = data.get(DATA_OPTIONS) if isinstance(data, dict) else None
    return _valid(name, stored.get(name)) if isinstance(stored, dict) else DEFAULTS[name]


def current_options(hass: HomeAssistant) -> dict[str, Any]:
    return {name: option(hass, name) for name in DEFAULTS}


async def async_set_options(hass: HomeAssistant, **values: Any) -> dict[str, Any]:
    """Change some options, keep them, and apply them at once (the next turn reads them)."""
    stored = await async_load_options(hass)
    for name, value in values.items():
        if name in DEFAULTS and value is not None:
            stored[name] = _valid(name, value)
    await Store(hass, STORE_VERSION, f"{DOMAIN}.satellite").async_save(dict(stored))
    LOGGER.info("Satellite options: %s", dict(stored))
    return dict(stored)


# ---------------------------------------------------------------- where a request comes from


@dataclass(frozen=True)
class Place:
    """A satellite and the room it stands in."""

    device_id: str  # device registry id of the satellite: the key of its conversation
    satellite: str | None  # entity id of its assist_satellite
    area: str | None  # name of the room, as the inventory names it
    source: str  # "context" (given by Home Assistant) or "listening" (estimate)


def _satellite_entry(hass: HomeAssistant, device_id: str) -> Any | None:
    """The assist_satellite entity of a device (None for a device that is not a satellite)."""
    for entry in er.async_entries_for_device(er.async_get(hass), device_id):
        if entry.domain == SAT_DOMAIN:
            return entry
    return None


def _room_name(hass: HomeAssistant, device_id: str, entry: Any | None) -> str | None:
    """The room of the device: the same rule as Home Assistant's own preference for the room.

    Home Assistant reads the area of the DEVICE (``async_get_effective_area_id``); the area of
    the entity only serves when the device has none.
    """
    device = dr.async_get(hass).async_get(device_id)
    area_id = dr.async_get_effective_area_id(hass, device) if device is not None else None
    if area_id is None and entry is not None:
        area_id = entry.area_id
    area = ar.async_get(hass).async_get_area(area_id) if area_id else None
    return area.name if area is not None else None


def place_of_device(hass: HomeAssistant, device_id: str | None, source: str = "context") -> Place | None:
    """The place of a device, only when it carries an assist_satellite entity."""
    if not device_id:
        return None
    try:
        entry = _satellite_entry(hass, device_id)
        if entry is None:
            return None
        return Place(device_id, entry.entity_id, _room_name(hass, device_id, entry), source)
    except Exception:  # noqa: BLE001 - the room is an extra: never break a turn for it
        LOGGER.debug("Could not read the place of device %s", device_id, exc_info=True)
        return None


def place_from_context(hass: HomeAssistant, llm_context: Any) -> Place | None:
    """The place of the request, from the device Home Assistant says is talking (exact)."""
    return place_of_device(hass, getattr(llm_context, "device_id", None), "context")


def text_place(hass: HomeAssistant, llm_context: Any) -> Place | None:
    """The place of a written turn; nothing is looked up while the options that use it are off."""
    if option(hass, OPT_ROOM) == OFF and option(hass, OPT_CONVERSATIONS) == OFF:
        return None
    return place_from_context(hass, llm_context)


def remember_turn(hass: HomeAssistant, turn: Any) -> None:
    """Note an open spoken turn, so that a second satellite is told from the first one."""
    open_turns = hass.data.setdefault(DATA_OPEN, [])
    open_turns[:] = [t for t in open_turns if not getattr(t, "_closed", False)]
    open_turns.append(turn)


def _taken(hass: HomeAssistant) -> set[str]:
    """Devices whose spoken turn is open and has no transcript yet."""
    out: set[str] = set()
    for turn in hass.data.get(DATA_OPEN, []):
        place = getattr(turn, "place", None)
        if place is None or getattr(turn, "_closed", False):
            continue
        transcript = getattr(turn, "transcript", None)
        if transcript is not None and transcript.done():
            continue
        out.add(place.device_id)
    return out


def listening_place(hass: HomeAssistant) -> Place | None:
    """The satellite that is speaking now, at the speech-to-text step. An estimate.

    Home Assistant passes nothing to the speech-to-text entity, but it has just written the state
    ``listening`` on the satellite that starts the run. The one satellite that is listening and
    has no open turn is the one. Zero or several: unknown (the shared conversation).

    NEEDS HARDWARE TEST: with the Echo alone and then with a second (virtual) satellite, that
    the estimate named the satellite that spoke on every turn ("Satellite of the turn" in the
    debug log; "differs" warnings and the counter must stay at zero).
    """
    if option(hass, OPT_ROOM) == OFF and option(hass, OPT_CONVERSATIONS) == OFF:
        return None
    # NEEDS HARDWARE TEST: that the satellite which spoke is the only one in the state "listening" when this runs
    try:
        taken = _taken(hass)
        found: list[Place] = []
        for state in hass.states.async_all(SAT_DOMAIN):
            if state.state != "listening":
                continue
            entry = er.async_get(hass).async_get(state.entity_id)
            device_id = getattr(entry, "device_id", None)
            if not device_id or device_id in taken:
                continue
            found.append(Place(device_id, state.entity_id, _room_name(hass, device_id, entry), "listening"))
    except Exception:  # noqa: BLE001
        LOGGER.debug("Could not look for the satellite that listens", exc_info=True)
        return None
    if len(found) != 1:
        LOGGER.debug("Satellite of the turn: %s candidate(s), no estimate", len(found))
        return None
    LOGGER.debug("Satellite of the turn (estimate): %s", found[0].satellite)
    return found[0]


def mismatches(hass: HomeAssistant) -> int:
    """How many times the estimate named another satellite than the one Home Assistant gave."""
    return int(hass.data.get(DATA_MISMATCH, 0))


def note_claim(hass: HomeAssistant, turn: Any, user_input: Any) -> None:
    """Compare the estimate with the device of the request, count a difference, keep the real one."""
    guess = getattr(turn, "place", None)
    if guess is None:
        return
    real = place_of_device(hass, getattr(user_input, "device_id", None), "context")
    if real is not None and real.device_id == guess.device_id:
        return
    hass.data[DATA_MISMATCH] = mismatches(hass) + 1
    LOGGER.warning(
        "The satellite estimated at the speech step (%s) differs from the one of the request (%s)",
        guess.satellite, real.satellite if real else getattr(user_input, "device_id", None),
    )
    turn.place = real


def fallback_context(hass: HomeAssistant, api: Any, place: Place | None) -> Any | None:
    """A request context that already names the satellite, for a tool that runs before the claim.

    The tools wait two seconds for the conversation step to say which device is talking. Past
    that, they used to run with no device at all. The estimate is better than nothing: it also
    gives Home Assistant its room preference back. None when there is nothing to build it from.
    """
    base = getattr(api, "llm_context", None)
    if place is None or base is None or not dataclasses.is_dataclass(base):
        return None
    return dataclasses.replace(base, device_id=place.device_id)


# ---------------------------------------------------------------- the room, given to Claude


def room_sentence(place: Place | None) -> str | None:
    """The one factual line. Nothing when the room is not known."""
    if place is None or not place.area:
        return None
    return f"This request comes from the room {place.area}."


def tools_room(hass: HomeAssistant, place: Place | None) -> str | None:
    """The sentence for the descriptions of the tools, only with the option ``tools``."""
    return room_sentence(place) if option(hass, OPT_ROOM) == ROOM_TOOLS else None


def stamp_room(hass: HomeAssistant, llm_context: Any, turn_key: str | None, text: str) -> str:
    """Add the room line to the first tool result of a turn (never more than once per turn).

    NEEDS HARDWARE TEST: that Claude never reads this line aloud, and what it does with it
    ("turn on the light" with no room named: one call with the room, or a question).
    """
    if option(hass, OPT_ROOM) == OFF or not turn_key:
        return text
    # NEEDS HARDWARE TEST: that Claude never reads this line aloud, and that "turn on the light" then names the room
    line = room_sentence(place_from_context(hass, llm_context))
    if line is None:
        return text
    stamped: dict[str, float] = hass.data.setdefault(DATA_STAMPED, {})
    now = time.monotonic()
    for key in [k for k, t in stamped.items() if now - t > STAMP_TTL]:
        del stamped[key]
    if turn_key in stamped:
        return text
    while len(stamped) >= STAMP_MAX:
        del stamped[min(stamped, key=stamped.get)]
    stamped[turn_key] = now
    return f"{text}\n{line}"


def with_room(hass: HomeAssistant, prompt: str, llm_context: Any) -> str:
    """A written turn from a satellite starts with the room line (the first message of the turn)."""
    if option(hass, OPT_ROOM) == OFF:
        return prompt
    line = room_sentence(place_from_context(hass, llm_context))
    return prompt if line is None else f"[{line}]\n{prompt}"


def adapt_specs(hass: HomeAssistant, specs: list[dict[str, Any]], room: str | None = None) -> list[dict[str, Any]]:
    """The tool specs with what the options add: timer controls, listen_again, the room sentence.

    The specs of the module are shared: a changed one is a copy.

    NEEDS HARDWARE TEST: that the room sentence in the descriptions makes Claude pass the room
    on "turn on the light" (compare ``result`` and ``tools``), and that it never answers with a
    room other than the one of the satellite.
    """
    from .timer_controls import extended_spec

    # NEEDS HARDWARE TEST: that the room sentence in the tool descriptions makes Claude give the room of the satellite
    out = list(specs)
    if option(hass, OPT_TIMER_CONTROLS):
        out = [extended_spec(s) if s.get("name") == "manage_timers" else s for s in out]
    if option(hass, OPT_RELISTEN):
        out.append(LISTEN_SPEC)
    if room:
        for i, spec in enumerate(out):
            if "area" in ((spec.get("input_schema") or {}).get("properties") or {}):
                out[i] = {**spec, "description": f"{spec.get('description') or ''} {room}".strip()}
    return out


# ---------------------------------------------------------------- one conversation per satellite


@dataclass
class Conv:
    """A claude.ai conversation that belongs to one satellite."""

    id: str
    used: float  # time.monotonic() of the last turn
    digest: str | None  # digest of the project instructions it began with
    area: str | None  # room of the satellite when it was created


def satellite_count(hass: HomeAssistant) -> int:
    return len(hass.states.async_all(SAT_DOMAIN))


def conversation_key(hass: HomeAssistant, place: Place | None) -> str:
    """The key of the conversation of this request: the device of the satellite, or "" (shared).

    "" is the conversation of today: written text from the window, a turn whose satellite is not
    known, and everything when the option is off. With ``auto`` a single satellite keeps it too.
    """
    mode = option(hass, OPT_CONVERSATIONS)
    if mode == OFF or place is None:
        return ""
    if mode == CONV_AUTO and satellite_count(hass) < 2:
        return ""
    return place.device_id


def entity_of_context(hass: HomeAssistant, llm_context: Any) -> str | None:
    """The satellite entity of the request, for the end of a timer (only with per-satellite conversations)."""
    if option(hass, OPT_CONVERSATIONS) == OFF:
        return None
    place = place_from_context(hass, llm_context)
    return place.satellite if place is not None else None


def _lock_of(web: Any, key: str) -> asyncio.Lock:
    """The lock of ONE satellite's conversation. The turns of the same satellite wait for each other (one
    conversation is created, not two); another satellite never waits for a slow call to claude.ai that is
    not its own."""
    locks: dict[str, asyncio.Lock] | None = getattr(web, "_keyed_locks", None)
    if not isinstance(locks, dict):
        locks = web._keyed_locks = {}
    return locks.setdefault(key, asyncio.Lock())


async def async_keyed_conversation(web: Any, api: Any, key: str) -> tuple[str, str]:
    """(organization, conversation) of one satellite; created when it first speaks.

    The same rules as the shared conversation (``VoiceWeb.async_conversation``): renewed when it
    was idle for ``CONVERSATION_TTL``, when the instructions of the project changed (each
    conversation keeps the digest it began with), and not while a timer pins it. Also renewed
    when the satellite was moved to another room.

    NEEDS HARDWARE TEST: two satellites speaking at the same time, each in its own conversation:
    claude.ai must accept both voice sessions on the same account without a 429 and without
    mixing the answers.
    """
    import uuid

    from . import timers
    from .voice_web import CONVERSATION_NAME, CONVERSATION_TTL, USE_PROJECT, VoiceWebError

    hass: HomeAssistant = web.hass
    # NEEDS HARDWARE TEST: two satellites speaking at once, each in its own conversation, with no 429 and no mixed answers
    # NEEDS HARDWARE TEST: with claude.ai slow (or cut) while satellite A opens its conversation, satellite B
    # still gets its own turn without waiting for A (each satellite has its own lock, see ``_lock_of``).
    org = await web.async_org()
    place = place_of_device(hass, key)
    area = place.area if place is not None else None
    async with _lock_of(web, key):
        now = time.monotonic()
        conv: Conv | None = web._keyed.get(key)
        pinned = conv is not None and timers.pinned(hass, conv.id)
        why = "first turn" if conv is None else None
        if conv is not None and not pinned:
            if now - conv.used > CONVERSATION_TTL:
                why = "idle"
            else:
                if api is not None:
                    try:
                        await web.async_sync_instructions(api)
                    except VoiceWebError:
                        pass
                    if web._instructions_digest != conv.digest:
                        why = "the home changed"
                if why is None and conv.area != area:
                    why = "the satellite moved"
        if why is not None:
            for other, old in list(web._keyed.items()):
                if other != key and now - old.used > CONVERSATION_TTL * PURGE_FACTOR and not timers.pinned(hass, old.id):
                    del web._keyed[other]
            if api is not None:
                try:
                    await web.async_sync_instructions(api)
                except VoiceWebError:
                    pass
            new_id = str(uuid.uuid4())
            name = f"{CONVERSATION_NAME} " + (f"{area} " if area else "") + _now_text()
            body: dict[str, Any] = {"uuid": new_id, "name": name}
            try:
                if USE_PROJECT and (project := await web.async_project()):
                    body["project_uuid"] = project
            except VoiceWebError:
                pass
            status, _data = await web._request("POST", f"/api/organizations/{org}/chat_conversations", body)
            if status >= 300:
                raise VoiceWebError(f"Could not create a conversation (HTTP {status})")
            LOGGER.info("New Claude conversation for satellite %s (%s)", place.satellite if place else key, why)
            conv = web._keyed[key] = Conv(new_id, now, web._instructions_digest, area)
        assert conv is not None
        conv.used = now
        return org, conv.id


def _now_text() -> str:
    from homeassistant.util import dt as dt_util

    return dt_util.now().strftime("%Y-%m-%d %H:%M")


def touch_keyed(web: Any, conv_id: str | None) -> bool:
    """Mark the conversation of a satellite as used now. False when it is not one of them."""
    for conv in getattr(web, "_keyed", {}).values():
        if conv.id == conv_id:
            conv.used = time.monotonic()
            return True
    return False


def is_keyed(hass: HomeAssistant, conv_id: str | None) -> bool:
    """True when this conversation belongs to one satellite (not the shared one)."""
    web = hass.data.get(DATA_WEB) if isinstance(hass.data, dict) else None
    keyed = getattr(web, "_keyed", None)
    return bool(conv_id) and isinstance(keyed, dict) and any(c.id == conv_id for c in keyed.values())


# ---------------------------------------------------------------- listen_again

LISTEN_TOOL = "listen_again"
LISTEN_SPEC = {
    "name": LISTEN_TOOL,
    "description": (
        "Reopen the microphone when your reply is finished, so that the user can answer without "
        "the wake word. Use it when you need an answer or a follow-up and your reply is not a "
        "question: a reply that ends with a question mark already does it."
    ),
    "input_schema": {"type": "object", "properties": {}},
}


def request_relisten(hass: HomeAssistant, turn_id: str | None) -> str:
    """The tool: remember that this spoken turn wants the microphone back."""
    if not option(hass, OPT_RELISTEN):
        return "Not done: reopening the microphone is not enabled."
    if not turn_id:
        return "Not done: this is a written conversation, there is no microphone to reopen."
    hass.data.setdefault(DATA_RELISTEN, {"asked": set(), "chain": {}})["asked"].add(turn_id)
    return "Done: the microphone will reopen after your reply. Keep your reply short."


def apply_relisten(hass: HomeAssistant, turn: Any, result: Any) -> Any:
    """Set ``continue_conversation`` on the result of a turn whose Claude asked for it.

    At most ``MAX_CHAIN`` times in a row for one satellite: past that, the flag is not set (the
    microphone is never left open by a loop).

    NEEDS HARDWARE TEST: that the Echo reopens its microphone after the reply (the log of the
    satellite shows a new "listening" without a wake word), that the next sentence reaches the
    same agent, and that silence closes it again.
    """
    state = hass.data.get(DATA_RELISTEN)
    if not state:
        return result
    # NEEDS HARDWARE TEST: that the satellite reopens its microphone after the reply when continue_conversation is set
    chain: dict[str, tuple[int, float]] = state["chain"]
    key = getattr(getattr(turn, "llm_context", None), "device_id", None) or ""
    if turn.turn_id not in state["asked"]:
        chain.pop(key, None)
        return result
    state["asked"].discard(turn.turn_id)
    now = time.monotonic()
    count, seen = chain.get(key, (0, now))
    count = 1 if now - seen > CHAIN_WINDOW else count + 1
    chain[key] = (count, now)
    if count > MAX_CHAIN:
        LOGGER.info("The microphone was reopened %s times in a row: not again", MAX_CHAIN)
        return result
    result.continue_conversation = True
    return result
