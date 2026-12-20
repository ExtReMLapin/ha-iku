"""Binary sensors (doors, windows, motion, smoke...): the spoken state for the state readings.

Home Assistant says "on" / "off" for a binary sensor, which means "open" / "closed" for a door
but "detected" / "nothing" for a motion sensor. Claude is given the spoken meaning instead, by
device class. The words, and which classes are useful to a voice assistant, are in the
capabilities table (domain ``binary_sensor``); how many of them go into the home overview is
decided by the size of the whole inventory (``inventory.py``), not by a cap here. Everything is
read-only: nothing here acts on a device.
"""

from __future__ import annotations

from typing import Any

from . import capabilities

DOMAIN = "binary_sensor"

# device class -> (word when "on", word when "off"), as Claude should understand them.
CLASS_WORDS: dict[str, tuple[str, str]] = capabilities.get(DOMAIN).words


def spoken_state(device_class: str | None, state: str) -> str:
    """The state of a binary sensor in words (open, closed, detected...), or the raw state."""
    return capabilities.spoken_state(DOMAIN, device_class, state)


def live_state(item: dict[str, Any]) -> str | None:
    """The spoken state for one entry of the live context, or None if it is not a useful binary sensor."""
    if item.get("domain") != DOMAIN:
        return None
    device_class = (item.get("attributes") or {}).get("device_class")
    if device_class not in CLASS_WORDS:
        return None
    return spoken_state(device_class, str(item.get("state", "")))
