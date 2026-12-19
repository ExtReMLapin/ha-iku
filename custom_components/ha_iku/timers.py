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
MAX_TIMERS = 50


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


def total_seconds(args: dict[str, Any]) -> int:
    total = 0
    for key, unit in (("hours", 3600), ("minutes", 60), ("seconds", 1)):
        try:
            total += max(0, int(args.get(key) or 0)) * unit
        except (TypeError, ValueError):
            pass
    return total


def spoken_length(seconds: int) -> str:
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    parts = [f"{hours} h" if hours else "", f"{minutes} min" if minutes else "", f"{secs} s" if secs else ""]
    return " ".join(p for p in parts if p) or "0 s"


def prepare_start(
    hass: HomeAssistant, args: dict[str, Any], org: str | None, conv: str | None
) -> tuple[dict[str, Any], str]:
    """Arguments for Home Assistant's schedule_command, with the command tagged; and the timer id."""
    registry: dict[str, dict[str, Any]] = hass.data.setdefault(DATA_TIMERS, {})
    now = time.time()
    for key in [k for k, r in registry.items() if r["due"] + MARGIN < now]:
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
        "satellite": active_satellite(hass),
        "created": now,
        "due": now + seconds,
    }
    LOGGER.debug("Timer %s set for %ss in conversation %s", tid, seconds, conv)
    out = {k: int(args[k]) for k in ("hours", "minutes", "seconds") if args.get(k)}
    out["command"] = f"[timer {tid}] {instruction}"
    return out, tid


def forget(hass: HomeAssistant, tid: str) -> None:
    hass.data.get(DATA_TIMERS, {}).pop(tid, None)


def take(hass: HomeAssistant, tid: str) -> dict[str, Any] | None:
    """The record of a timer that just ended. The conversation stays pinned for the margin."""
    registry = hass.data.get(DATA_TIMERS, {})
    record = registry.get(tid)
    if record is not None:
        record["due"] = min(record["due"], time.time())
    return record


def pinned(hass: HomeAssistant, conv: str | None) -> bool:
    """A timer is running (or has just ended) in this conversation: do not let it go stale."""
    if not conv:
        return False
    now = time.time()
    return any(r["conv"] == conv and r["due"] + MARGIN > now for r in hass.data.get(DATA_TIMERS, {}).values())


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
    return (
        f"[Automatic message from Home Assistant, not from the user: a timer you set has just ended{when}. "
        f"Your instruction when you set it: \"{instruction}\". Carry it out now, using your tools if "
        f"needed, then say the result as one short sentence to be spoken aloud in the home. Reply in "
        f"the language with code \"{language}\".]"
    )


async def async_announce(hass: HomeAssistant, text: str, satellite: str | None) -> None:
    """Say ``text`` on a satellite, and always leave a trace that Home Assistant can show."""
    hass.bus.async_fire(EVENT_TIMER_FINISHED, {"text": text, "satellite": satellite})
    satellite = satellite or active_satellite(hass)
    if satellite is None:
        LOGGER.info("Timer ended, nobody to tell (no satellite): %s", text)
        return
    try:
        await hass.services.async_call(
            "assist_satellite",
            "announce",
            {"entity_id": satellite, "message": text, "preannounce": False},
            blocking=True,
        )
    except Exception:  # noqa: BLE001 - the timer is over either way
        LOGGER.warning("Could not announce the end of the timer on %s", satellite, exc_info=True)
