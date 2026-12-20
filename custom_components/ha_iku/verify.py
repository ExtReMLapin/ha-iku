"""Read the state back after an action, so that "done" is only said when it is true."""

from __future__ import annotations

import asyncio
from typing import Any

from homeassistant.core import HomeAssistant

from . import capabilities, last_target
from .const import RETRY_MARK

# The tools whose effect is checked. The devices for which "on" and "off" are plain states, and
# which state means "off", are in the capabilities table.
CHECKED_TOOLS = ("HassTurnOn", "HassTurnOff", "HassLightSet")
WAIT_SECONDS = 2.0  # a slow device (Zigbee, Wi-Fi) may answer a little after the command
STEP_SECONDS = 0.25


def _wanted(short: str, state: str, domain: str = "light") -> bool:
    """Does this state match what the tool asked for?"""
    off = capabilities.get(domain).off_states or ("off",)
    if short == "HassTurnOff":
        return state in off
    # HassTurnOn and HassLightSet leave the device on
    return state not in (*off, *capabilities.UNAVAILABLE_STATES)


async def async_verify_action(
    hass: HomeAssistant, short: str, result: Any, text: str, name_of, before: dict[str, Any] | None = None
) -> str:
    """Append the state now to a successful result, or turn it into a failure when it did not take.

    ``name_of(entity_id)`` gives the name Claude knows the device by. ``before`` is the photo of
    the devices taken before the action (``last_target.snapshot``): it adds "Before: ...".
    """
    if short not in CHECKED_TOOLS or not isinstance(result, dict) or result.get("response_type") != "action_done":
        return text
    items = ((result.get("data") or {}).get("success")) or []
    ids = [
        str(i["id"])
        for i in items
        if isinstance(i, dict) and i.get("id") and capabilities.get(capabilities.domain_of(str(i["id"]))).off_states is not None
        and hass.states.get(str(i["id"]))
    ]
    if not ids:
        return text

    waited = 0.0
    while True:
        wrong = [e for e in ids if not _wanted(short, hass.states.get(e).state, capabilities.domain_of(e))]
        if not wrong or waited >= WAIT_SECONDS:
            break
        await asyncio.sleep(STEP_SECONDS)
        waited += STEP_SECONDS

    if wrong:
        seen = ", ".join(f"{name_of(e)} is {hass.states.get(e).state}" for e in wrong)
        return (
            f"Not done: the command was accepted but the state did not change ({seen}). The device "
            f"may be slow or offline. Do not say it is done. {RETRY_MARK}"
        )
    now = ", ".join(f"{name_of(e)} {last_target.describe(last_target.entry_of(hass.states.get(e)))}" for e in ids)
    prior = last_target.before_text(ids, before, name_of)
    return f"{text}{f' Before: {prior}.' if prior else ''} State now: {now}."
