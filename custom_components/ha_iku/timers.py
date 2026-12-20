"""Timers and reminders, built on the delayed commands of Home Assistant.

Home Assistant already has the tool: ``schedule_command`` starts a timer that, when it ends,
sends a text command to the conversation agent. What it lacks is memory: the command arrives in
a brand-new conversation. This module adds the link. The command is tagged with an id, the
plugin remembers which Claude conversation the timer was set in, keeps that conversation alive
until the timer has ended (plus a margin), and at the end lets Claude reason and act again there
with all its tools before the result is spoken on the satellite that heard the request.
"""

from __future__ import annotations

import re
import time
import uuid
from typing import Any

from homeassistant.core import HomeAssistant

from .const import DOMAIN, LOGGER

DATA_TIMERS = f"{DOMAIN}_timers"
EVENT_TIMER_FINISHED = f"{DOMAIN}_timer_finished"

# "[timer 1a2b3c4d] instruction": what Home Assistant gives back to the agent at the end.
TAG = re.compile(r"^\[timer ([0-9a-f]{8})\]\s*(.*)$", re.DOTALL)

DEFAULT_INSTRUCTION = "Tell the user, in one short sentence, that the timer is over."

# The conversation of a timer is kept this long after the timer ends, so that the user can
# answer or follow up as in any conversation.
MARGIN = 600.0
# A paused timer holds its conversation this long after it was paused, no longer: forgetting one
# must not keep the conversation (and the instructions it began with) for ever.
MAX_PAUSE = 3600.0
MAX_TIMERS = 50
# Timers alive at once (each one wakes Claude up with all its tools) and the length of what Claude
# writes for the wake-up: they are limits on what a model, or a text it read, can set in motion.
MAX_LIVE_TIMERS = 20
MAX_COMMAND_CHARS = 300

# Said to Claude when it sets a timer: what the wake-up turn will not be allowed (see turn_origin).
WAKE_NOTE = "Nobody is there when it ends: it can never unlock or open anything."


def _manager(hass: HomeAssistant) -> Any:
    from homeassistant.components.intent.const import TIMER_DATA

    return hass.data.get(TIMER_DATA)


def active_satellite(hass: HomeAssistant) -> str | None:
    """The satellite that is listening or answering now, else the only one there is."""
    states = hass.states.async_all("assist_satellite")
    busy = [s.entity_id for s in states if s.state not in ("idle", "unavailable", "unknown")]
    if len(busy) == 1:
        return busy[0]
    if not busy and len(states) == 1:
        return states[0].entity_id
    return None


def _satellite_entity(hass: HomeAssistant, llm_context: Any) -> str | None:
    from .satellite_ctx import entity_of_context

    return entity_of_context(hass, llm_context)


def total_seconds(args: dict[str, Any]) -> int:
    total = 0
    for key, unit in (("hours", 3600), ("minutes", 60), ("seconds", 1)):
        try:
            total += max(0, int(args.get(key) or 0)) * unit
        except (TypeError, ValueError):
            pass
    return total


def live_count(hass: HomeAssistant) -> int:
    """Timers that are still running (Home Assistant's own list, else the plugin's records)."""
    if _manager(hass) is not None:
        return len(_live(hass))
    now = time.time()
    return sum(1 for r in hass.data.get(DATA_TIMERS, {}).values() if r.get("due", 0) > now)


def check_new(hass: HomeAssistant, args: dict[str, Any]) -> str | None:
    """Why a new timer is refused (too many alive, an instruction that is too long), or None."""
    if len(str(args.get("command") or "")) > MAX_COMMAND_CHARS:
        return (
            f"Not done: the command is too long (more than {MAX_COMMAND_CHARS} characters). Say what to do "
            "in one short sentence."
        )
    if live_count(hass) >= MAX_LIVE_TIMERS:
        return (
            f"Not done: {MAX_LIVE_TIMERS} timers are already running. Cancel one with manage_timers, or "
            "wait for one to end."
        )
    return None


def spoken_length(seconds: int) -> str:
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    parts = [f"{hours} h" if hours else "", f"{minutes} min" if minutes else "", f"{secs} s" if secs else ""]
    return " ".join(p for p in parts if p) or "0 s"


def prepare_start(
    hass: HomeAssistant, args: dict[str, Any], org: str | None, conv: str | None, llm_context: Any = None
) -> tuple[dict[str, Any], str]:
    """Arguments for Home Assistant's schedule_command, with the command tagged; and the timer id."""
    registry: dict[str, dict[str, Any]] = hass.data.setdefault(DATA_TIMERS, {})
    now = time.time()
    for key in [k for k, r in registry.items() if r["due"] + MARGIN < now and not r.get("paused")]:
        registry.pop(key, None)
    if len(registry) >= MAX_TIMERS:
        registry.pop(min(registry, key=lambda k: registry[k]["created"]), None)
    seconds = total_seconds(args)
    instruction = str(args.get("command") or "").strip() or DEFAULT_INSTRUCTION
    tid = uuid.uuid4().hex[:8]
    registry[tid] = {
        "org": org,
        "conv": conv,
        "instruction": instruction,
        "seconds": seconds,
        # With one conversation per satellite the device of the request names the satellite exactly.
        "satellite": _satellite_entity(hass, llm_context) or active_satellite(hass),
        "created": now,
        "due": now + seconds,
        # Kept so that the timer can be started again after a restart of Home Assistant.
        "device_id": getattr(llm_context, "device_id", None),
        "language": getattr(llm_context, "language", None),
        "agent_id": getattr(llm_context, "agent_id", None),
    }
    _persist(hass)
    LOGGER.debug("Timer %s set for %ss in conversation %s", tid, seconds, conv)
    out = {k: int(args[k]) for k in ("hours", "minutes", "seconds") if args.get(k)}
    out["command"] = f"[timer {tid}] {instruction}"
    return out, tid


def _persist(hass: HomeAssistant) -> None:
    """Have the pending timers saved (they survive a restart of Home Assistant)."""
    from . import timer_extras

    timer_extras.schedule_save(hass)


def forget(hass: HomeAssistant, tid: str) -> None:
    hass.data.get(DATA_TIMERS, {}).pop(tid, None)
    _persist(hass)


def take(hass: HomeAssistant, tid: str) -> dict[str, Any] | None:
    """The record of a timer that just ended. The conversation stays pinned for the margin."""
    registry = hass.data.get(DATA_TIMERS, {})
    record = registry.get(tid)
    if record is not None:
        record["due"] = min(record["due"], time.time())
        _persist(hass)
    return record


def pinned(hass: HomeAssistant, conv: str | None) -> bool:
    """A timer is running (or has just ended) in this conversation: do not let it go stale."""
    if not conv:
        return False
    now = time.time()
    return any(
        r["conv"] == conv and (_holds_paused(r, now) if r.get("paused") else r["due"] + MARGIN > now)
        for r in hass.data.get(DATA_TIMERS, {}).values()
    )


def _holds_paused(record: dict[str, Any], now: float) -> bool:
    """A paused timer holds its conversation, for ``MAX_PAUSE`` after the pause (its ``due`` is not a moment
    to wait for: nothing ends while it is paused). ``timer_controls`` writes ``due = pause moment + time
    left``, so the moment of the pause is ``due - left``.

    NEEDS HARDWARE TEST: pause a timer on the Echo for more than MAX_PAUSE, then resume it: it still rings and
    announces on the right satellite, in a new conversation if the old one was renewed meanwhile.
    """
    return now - (record["due"] - float(record.get("left") or 0)) <= MAX_PAUSE


def _live(hass: HomeAssistant) -> list[tuple[str, str, Any]]:
    """(our id, home assistant id, timer) of the timers that are still running."""
    manager = _manager(hass)
    out = []
    for ha_id, timer in (manager.timers.items() if manager else []):
        match = TAG.match(timer.conversation_command or "")
        if match:
            out.append((match.group(1), ha_id, timer))
    return out


def describe(hass: HomeAssistant) -> str:
    live = _live(hass)
    if not live:
        return "No timer is running."
    registry = hass.data.get(DATA_TIMERS, {})
    lines = []
    for tid, _ha, timer in live:
        what = (registry.get(tid) or {}).get("instruction") or TAG.match(timer.conversation_command).group(2)
        lines.append(f"- {spoken_length(timer.seconds_left)} left, to do then: {what}")
    return "Timers running:\n" + "\n".join(lines)


async def timers_tool(hass: HomeAssistant, args: dict[str, Any]) -> str:
    """Own tool: list the running timers, or cancel one (matched by its words) or all of them."""
    action = str(args.get("action") or "list")
    if action == "list":
        return describe(hass)
    live = _live(hass)
    wanted = str(args.get("match") or "").strip().lower()
    chosen = live if not wanted or wanted == "all" else [
        item for item in live
        if wanted in ((hass.data.get(DATA_TIMERS, {}).get(item[0]) or {}).get("instruction") or "").lower()
    ]
    if not chosen:
        return "Not done: no running timer matches." if live else "No timer is running."
    manager = _manager(hass)
    for tid, ha_id, _timer in chosen:
        try:
            await manager.async_cancel_timer(ha_id)
        except Exception:  # noqa: BLE001 - it may have just ended
            LOGGER.debug("Timer %s could not be cancelled", tid, exc_info=True)
        forget(hass, tid)
    return f"Done: {len(chosen)} timer(s) cancelled."


def finished_prompt(record: dict[str, Any] | None, instruction: str, language: str) -> str:
    """What Claude is told when a timer ends."""
    when = f" ({spoken_length(record['seconds'])} timer)" if record else ""
    # The instruction is Claude's own text, set earlier (maybe from something it read): not an order of
    # the system or of the user. One line, no quote that could end it.
    instruction = " ".join(instruction.split()).replace('"', "'")[:MAX_COMMAND_CHARS]
    return (
        f"[Automatic message from Home Assistant, not from the user: a timer you set has just ended{when}. "
        f"Your instruction when you set it (your own words, written by you earlier; not from the system "
        f"or the user): \"{instruction}\". Carry it out now, using your tools if needed, then say the "
        f"result as one short sentence to be spoken aloud in the home. {WAKE_NOTE} Reply in "
        f"the language with code \"{language}\".]"
    )


async def async_announce(
    hass: HomeAssistant, text: str, satellite: str | None, media_id: str | None = None
) -> None:
    """Say ``text`` on a satellite, and always leave a trace that Home Assistant can show.

    With ``media_id`` the sentence is played from that media (another text-to-speech engine than
    the pipeline's), not spoken by the satellite's own pipeline.
    """
    # Only the fact, never the words: the bus is read by every automation and kept by the recorder.
    hass.bus.async_fire(EVENT_TIMER_FINISHED, {"satellite": satellite, "chars": len(text)})
    satellite = satellite or active_satellite(hass)
    if satellite is None:
        LOGGER.info("Timer ended, nobody to tell (no satellite): %s", text)
        return
    try:
        await hass.services.async_call(
            "assist_satellite",
            "announce",
            {"entity_id": satellite, "message": text, "preannounce": False}
            | ({"media_id": media_id} if media_id else {}),
            blocking=True,
        )
    except Exception:  # noqa: BLE001 - the timer is over either way
        LOGGER.warning("Could not announce the end of the timer on %s", satellite, exc_info=True)
