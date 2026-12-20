"""Add time to a timer, pause it, resume it: the timer manager of Assist, driven by Claude.

Home Assistant's own intents for this (HassIncreaseTimer, HassPauseTimer, HassUnpauseTimer) skip
every timer that has a command to run at its end, and all the timers Claude sets are of that
kind (``set_timer``), so "add two minutes" never reached them. The manager itself does the work
(``TimerManager.async_add_time``, ``async_pause_timer``, ``async_unpause_timer``), for every
timer it holds: the ones Claude set and the ones the satellite started by itself.

Which timer is not decided here beyond what Home Assistant's own matcher does: the words Claude
gives, then the timers of the satellite that is speaking; when that does not leave exactly one,
Claude is given the list and asks the user. Behind the option ``timer_controls`` (off).

NEEDS HARDWARE TEST: that the countdown shown or rung by the Echo follows the change (a timer the
satellite started itself sends an "updated" event to its handler; one with a command to run at
the end does not), and that a paused timer does not ring.
"""

from __future__ import annotations

import time
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant

from . import timers
from .const import LOGGER, OPT_TIMER_CONTROLS

ACTIONS = ("add_time", "pause", "resume")
ALL = "all"


def enabled(hass: HomeAssistant) -> bool:
    from .satellite_ctx import option

    return bool(option(hass, OPT_TIMER_CONTROLS))


def handles(hass: HomeAssistant, args: dict[str, Any]) -> bool:
    """Does this ``manage_timers`` call belong here? (an action of this module, or a list that shows them all)."""
    action = str(args.get("action") or "list")
    return action in ACTIONS or (action == "list" and enabled(hass))


def extended_spec(spec: dict[str, Any]) -> dict[str, Any]:
    """The ``manage_timers`` spec with the three actions and the amount of time to add."""
    schema = spec["input_schema"]
    props = dict(schema["properties"])
    props["action"] = {"type": "string", "enum": [*schema["properties"]["action"]["enum"], *ACTIONS]}
    props["match"] = {
        "type": "string",
        "description": (
            "A word of the timer's purpose or name, or \"all\" (pause and resume only). "
            "Leave it out when there is one timer."
        ),
    }
    for key, unit in (("hours", "hours"), ("minutes", "minutes"), ("seconds", "seconds")):
        props[key] = {"type": "integer", "description": f"Only for add_time: {unit} to add."}
    return {
        **spec,
        "description": (
            f"{spec['description']} Also: add_time (\"add two minutes\"), pause, resume. With several "
            "timers, say which one by its purpose; if it is not clear, ask the user."
        ),
        "input_schema": {**schema, "properties": props},
    }


def _label(hass: HomeAssistant, timer: Any) -> str:
    """What the timer is for, in words Claude can match: its purpose, its name, or its length."""
    match = timers.TAG.match(getattr(timer, "conversation_command", None) or "")
    if match:
        record = hass.data.get(timers.DATA_TIMERS, {}).get(match.group(1)) or {}
        return str(record.get("instruction") or match.group(2) or "timer")
    name = getattr(timer, "name", None)
    return str(name) if name else f"{timers.spoken_length(getattr(timer, 'created_seconds', 0) or timer.seconds_left)} timer"


def _line(hass: HomeAssistant, timer: Any) -> str:
    state = "" if getattr(timer, "is_active", True) else " (paused)"
    return f"{timers.spoken_length(timer.seconds_left)} left{state}, for: {_label(hass, timer)}"


def describe_all(hass: HomeAssistant) -> str:
    """The list of every timer the manager holds, paused ones marked (replaces the plain list)."""
    manager = timers._manager(hass)
    held = list(manager.timers.values()) if manager else []
    if not held:
        return "No timer is running."
    return "Timers:\n" + "\n".join(f"- {_line(hass, t)}" for t in held)


def _choose(hass: HomeAssistant, manager: Any, action: str, args: dict[str, Any], llm_context: Any) -> tuple[list[tuple[str, Any]], str | None]:
    """The timers to act on, or a sentence for Claude. Several are chosen only by an explicit "all"."""
    held = list(manager.timers.items())
    if action == "pause":
        held = [(i, t) for i, t in held if getattr(t, "is_active", True)]
    elif action == "resume":
        held = [(i, t) for i, t in held if not getattr(t, "is_active", True)]
    wanted = str(args.get("match") or "").strip().lower()
    if wanted == ALL:
        if action == "add_time":
            return [], "Not done: time is added to one timer at a time. Say which one."
        return held, None if held else _none_text(action)
    if wanted:
        held = [(i, t) for i, t in held if wanted in _label(hass, t).lower()]
    if len(held) == 1:
        return held, None
    if not held:
        return [], _none_text(action)
    # Home Assistant's own rule when several match: the ones of the satellite that is speaking.
    device = getattr(llm_context, "device_id", None)
    mine = [(i, t) for i, t in held if device and getattr(t, "device_id", None) == device]
    if len(mine) == 1:
        return mine, None
    listing = "; ".join(_line(hass, t) for _i, t in held)
    return [], f"Not done: several timers match ({listing}). Ask the user which one, then give a word of its purpose."


def _none_text(action: str) -> str:
    if action == "resume":
        return "Not done: no timer is paused."
    if action == "pause":
        return "Not done: no running timer to pause."
    return "Not done: no timer matches."


def _sync_record(hass: HomeAssistant, timer: Any) -> None:
    """Keep the plugin's own record of the timer (which conversation it wakes) in step with the manager."""
    match = timers.TAG.match(getattr(timer, "conversation_command", None) or "")
    record = hass.data.get(timers.DATA_TIMERS, {}).get(match.group(1)) if match else None
    if record is None:
        return
    now = time.time()
    left = timer.seconds_left
    if getattr(timer, "is_active", True):
        record.pop("paused", None)
        record.pop("left", None)
    else:
        record["paused"] = True
        record["left"] = left
    record["due"] = now + left
    timers._persist(hass)


async def timer_control_tool(hass: HomeAssistant, args: dict[str, Any], llm_context: Any) -> str:
    """The tool ``manage_timers`` with an action of this module (or the full list)."""
    if not enabled(hass):
        return "Not done: changing a timer is not enabled."
    action = str(args.get("action") or "list")
    if action == "list":
        return describe_all(hass)
    manager = timers._manager(hass)
    if manager is None:
        return "Not done: this home has no timer service."
    # NEEDS HARDWARE TEST: that the countdown of the satellite follows add_time, pause and resume
    seconds = timers.total_seconds(args)
    if action == "add_time" and seconds <= 0:
        return "Not done: say how much time to add (hours, minutes or seconds)."
    chosen, problem = _choose(hass, manager, action, args, llm_context)
    if problem:
        return problem
    done = []
    for ha_id, timer in chosen:
        try:
            if action == "add_time":
                await manager.async_add_time(ha_id, timedelta(seconds=seconds))
            elif action == "pause":
                await manager.async_pause_timer(ha_id)
            else:
                await manager.async_unpause_timer(ha_id)
        except Exception:  # noqa: BLE001 - it may have just ended
            LOGGER.debug("Timer %s could not be changed", ha_id, exc_info=True)
            return "Not done: that timer has just ended or no longer exists."
        _sync_record(hass, timer)
        done.append(f"{_label(hass, timer)}: {timers.spoken_length(timer.seconds_left)} left")
    verb = {"add_time": f"{timers.spoken_length(seconds)} added", "pause": "paused", "resume": "running again"}[action]
    return f"Done: {verb}. " + "; ".join(done) + "."
