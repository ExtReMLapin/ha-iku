"""The ``valve`` tool: open or close a water, gas or heating valve.

Same mechanism as ``cover``: a spoken yes before opening (when CONFIRM_ACCESS is on) and a
record of every action on an entrance (log line + event). Closing never asks: shutting a water
valve is the safe direction. The code never picks a valve for the model: when several fit, it
lists them and the model asks. Helpers shared with the lock and cover tools live in
``voice_tools``; they are imported when the tool runs (voice_tools imports this module).
"""

from __future__ import annotations

import asyncio
from typing import Any

from homeassistant.core import HomeAssistant

from . import capabilities, last_target
from .const import RETRY_MARK

VALVE_TOOL = "valve"

# How long to wait for the valve to report the move (a slow valve reports "opening" or "closing"
# at once, a plain relay may take a moment to answer).
WAIT_SECONDS = 2.0
STEP_SECONDS = 0.25


def make_valve_spec(confirm: str = "") -> dict[str, Any]:
    """The tool spec; ``confirm`` is the sentence about the spoken yes (empty when it is off)."""
    return {
        "name": VALVE_TOOL,
        "description": (
            "Open or close a valve: the water supply, a gas valve, a heating or irrigation valve. "
            "Give the exact valve name from the device list, or the room when the valve of a room "
            "is meant." + confirm
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["open", "close"]},
                "name": {"type": "string", "description": "Exact valve name from the device list."},
                "area": {"type": "string", "description": "Room, when no name is given."},
            },
            "required": ["action"],
        },
    }


async def _wait_for_move(hass: HomeAssistant, entity_id: str, wanted: tuple[str, str]) -> str | None:
    """The state of the valve once it is in, or on its way to, the wanted position.

    Returns the last state seen when it never got there (None if the entity vanished).
    """
    waited = 0.0
    while True:
        state = hass.states.get(entity_id)
        if state is None:
            return None
        if state.state in wanted or state.state == "unknown" or waited >= WAIT_SECONDS:
            return state.state
        await asyncio.sleep(STEP_SECONDS)
        waited += STEP_SECONDS


async def valve_tool(hass: HomeAssistant, args: dict[str, Any], turn_token: str) -> str:
    from .candidates import format_candidates, rank_entities
    from .voice_tools import (
        _announce_access,
        _label,
        _not_found,
        _awaiting,
        confirmation_needed,
        find_entities,
    )

    action = args.get("action")
    if action not in ("open", "close"):
        return "Not done: the action must be open or close."
    domains = capabilities.domains_of_tool(VALVE_TOOL)  # the table says which domain this tool is for
    name, area = args.get("name"), args.get("area")
    if not name and not area:
        # Nothing to go on: list the valves, let the model ask or retry with a name.
        known = sorted(_label(hass, e) for e in find_entities(hass, domains))
        return "Not done: give the name of the valve." + (
            f" Available: {', '.join(known)}." if known else " There is no valve in the home."
        )
    found = find_entities(hass, domains, name, area)
    if not found:
        return _not_found(hass, "valve", domains, name, area)
    if len(found) > 1:
        ranked = format_candidates(rank_entities(hass, found, name, area))
        return f"Not done: several valves match, closest first: {ranked}. Ask which one."
    entity_id = found[0]
    label = _label(hass, entity_id)
    if action == "open" and confirmation_needed(entity_id, "open", turn_token):
        return _awaiting("open", [label])
    await hass.services.async_call(
        "valve", "open_valve" if action == "open" else "close_valve", {"entity_id": entity_id}, blocking=True
    )
    last_target.touch(entity_id)
    _announce_access(hass, entity_id, action)
    wanted = ("open", "opening") if action == "open" else ("closed", "closing")
    seen = await _wait_for_move(hass, entity_id, wanted)
    if seen in ("open", "closed"):
        if seen not in wanted:
            return (
                f"Not done: the command was accepted but {label} is still {seen}. The valve may be "
                f"blocked or offline. Do not say it is done. {RETRY_MARK}"
            )
        return f"Done: {label} {'opened' if action == 'open' else 'closed'}."
    if seen in ("opening", "closing"):
        return f"Done: {label} is {seen}."
    if seen == "unknown":
        return (
            f"The command was sent to {label} but the valve does not report its state, so it is not "
            "confirmed. Say that it was sent, not that it is done."
        )
    return (
        f"Not done: {label} is {seen or 'gone'}, it did not take the command. Do not say it is "
        f"done. {RETRY_MARK}"
    )
