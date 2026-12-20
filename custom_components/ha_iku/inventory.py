"""The inventory of the home (what Claude is told it has) and the lookup tool for a big home.

The inventory is generated from the devices exposed to Assist and the capabilities table: nothing
is written here per domain. Every device is a name and a tag ``[domain]`` (or ``[domain, read
only]`` / ``[domain, not by voice: ...]`` when no tool changes it).

Size policy. The inventory is part of the instructions Claude reads at the start of each
conversation, so it has a target size, ``TARGET_CHARS``. A home that fits is listed in full. A
home that does not is reduced by steps, never by dropping devices of a domain at some arbitrary
number, and the first step that fits is kept:

1. ``FULL``: every device by name, by room.
2. ``GROUPED``: the devices a tool changes (and the ones that are not by voice) stay by name; the
   readings (sensors, binary sensors, anything read only) are counted by room and by class. Their
   values are read with get_state, which does not need their names. The rare devices (an
   automation, a camera, a siren, a button: ``capabilities.Capability.rare``) are counted by room
   too, and only the ``RARE_NAMED`` used most recently stay by name: they are driven by name only
   and seldom, so naming each of them made a home with dozens of them fall to step 4 early.
3. ``COMPACT``: the same names, written once per type in a room, without the aliases and without
   the tag repeated on each device. It closes the gap that used to exist between step 2 and the
   rooms: a mixed home went from 7870 characters at 350 devices to 2087 at 400, and from one call
   to two for every command (measured, see the report of the change).
4. ``ROOMS``: the rooms and how many devices of each type they hold, then as many names as the
   target still allows, the devices the home uses most first (``last_target.most_used``), the
   others by room: a command on a named device is still one call, and the list shrinks with the
   home instead of falling to nothing. Any other name is looked up with the ``find_devices`` tool
   (by room, name or type).

The last step is used even if it is still over the target: a home with hundreds of rooms is not
made smaller by dropping some of them.

Step 3 and the names of step 4 are behind ``EXTRA_STEPS``, off by default: they change what Claude
reads in a big home, and how it reacts can only be seen with the real chatbot (see
HARDWARE_TESTS.md). Off, the ladder is the one of the previous version: FULL, GROUPED, ROOMS.

The text is the instructions of the claude.ai project, and a new text starts a new conversation.
The use ranking of step 4 is therefore read once and kept for ``PICK_TTL`` (a few hours), not
recomputed at every action.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from . import capabilities, last_target
from .const import DOMAIN, LOGGER
from .find_devices import FIND_TOOL

# Target size of the inventory, in characters: about 2500 tokens, with the persona under 11000
# characters of instructions (about 200 devices named in full).
TARGET_CHARS = 8000

FULL, GROUPED, COMPACT, ROOMS = 0, 1, 2, 3
NO_ROOM = "No room"
NAMES_HEADER = f"Exact names of some of them (a device that is not here: {FIND_TOOL}):"

# Step 3 and the names of step 4.
# NEEDS HARDWARE TEST: with a home of more than about 350 devices (or a target lowered to force it),
# a command on a device that is named in the inventory takes one tool call, and one on a device that
# is not named takes find_devices first and then the action; Claude must not invent a name, and a
# conversation must not be restarted at every command (the text is stable between two refreshes).
EXTRA_STEPS = False

# Step 4: how many used devices the ranking keeps, and for how long it is kept.
USED_NAMES = 300
PICK_TTL = 6 * 3600.0
PICK_KEY = f"{DOMAIN}_inventory_used"

# Step 2 and 3: how many rare devices stay by name (the ones used most recently), kept like the ranking above.
RARE_NAMED = 10
RARE_KEY = f"{DOMAIN}_inventory_rare"
RARE_HEADER = "Not named"  # said once for the whole home, with the tool that gives the names (RARE_FOOTER)
RARE_FOOTER = f"Not named: their exact name comes from {FIND_TOOL} (by room, name or type)."


@dataclass(frozen=True)
class Entry:
    """One exposed device, as the inventory sees it."""

    entity_id: str
    domain: str
    device_class: str | None
    area: str
    label: str  # name, and "(also: ...)" when there are aliases
    tag: str
    name: str = ""  # the name Home Assistant accepts first, alone


def entries(hass: HomeAssistant) -> list[Entry]:
    """The devices exposed to Assist, with their room, label and tag."""
    from homeassistant.components.homeassistant.exposed_entities import async_should_expose

    from . import voice_tools

    areas, registry, devices = ar.async_get(hass), er.async_get(hass), dr.async_get(hass)
    found = []
    for state in hass.states.async_all():
        if not async_should_expose(hass, "conversation", state.entity_id):
            continue
        domain = capabilities.domain_of(state.entity_id)
        device_class = capabilities.attributes_class(state.attributes)
        area = areas.async_get_area(voice_tools._entity_area(registry.async_get(state.entity_id), devices) or "")
        names = voice_tools.match_names(hass, state.entity_id)
        label = names[0] + (" (also: " + ", ".join(names[1:]) + ")" if len(names) > 1 else "")
        found.append(
            Entry(state.entity_id, domain, device_class, area.name if area else NO_ROOM, label,
                  capabilities.tag(domain, device_class, say_mode=False), names[0])
        )
    return found


def _count_text(counts: Counter[str]) -> str:
    return ", ".join(f"{key} x{n}" if n > 1 else key for key, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def _class_key(entry: Entry) -> str:
    """"temperature sensor", "door binary_sensor", or the domain alone."""
    return f"{entry.device_class} {entry.domain}" if entry.device_class else entry.domain


def _by_room(items: list[Entry]) -> dict[str, list[Entry]]:
    rooms: dict[str, list[Entry]] = {}
    for entry in items:
        rooms.setdefault(entry.area, []).append(entry)
    return rooms


def _rooms_in_order(rooms: dict[str, Any]) -> list[str]:
    return sorted(rooms, key=lambda a: (a == NO_ROOM, a))


def _render(items: list[Entry], tier: int, named: list[Entry] | None = None, keep: frozenset[str] = frozenset()) -> str:
    """The inventory text for one step of the ladder (``named``: the devices named in step 4).

    ``keep``: the rare devices that stay by name in steps 2 and 3 (the others are counted by room).
    """
    # A class without spoken meaning in a domain that defines some (a battery, a tamper sensor) is
    # counted, not listed: it says nothing useful aloud. Read with get_state if ever asked.
    useful = [capabilities.get(e.domain).listed_one_by_one(e.device_class) for e in items]
    skipped = [e for e, ok in zip(items, useful) if not ok]
    listed = [e for e, ok in zip(items, useful) if ok]
    if skipped:
        LOGGER.debug("Inventory: not listed one by one (class without spoken meaning): %s", _count_text(Counter(_class_key(e) for e in skipped)))
    rooms = _by_room(items if tier == ROOMS else listed)

    if tier == ROOMS:
        lines = [
            f"Rooms and number of devices (a big home: find the exact names with {FIND_TOOL}, by room, "
            "name or type; states and readings: get_state):"
        ]
        for room in _rooms_in_order(rooms):
            lines.append(f"- {room} ({len(rooms[room])}): " + _count_text(Counter(e.domain for e in rooms[room])))
        if named:
            lines.append(NAMES_HEADER)
            for room in _rooms_in_order(_by_room(named)):
                lines.append(f"- {room}: " + "; ".join(sorted(f"{e.label} [{e.tag}]" for e in _by_room(named)[room])))
        return "\n".join(lines)

    if tier == COMPACT:
        lines = ["Devices by room, by type (states and readings: get_state). Use these names as they are when you call a tool:"]
    else:
        lines = ["Devices by room (states and readings: get_state). Use the name before \"(also: ...)\" when you call a tool:"]
    counted_rare = False
    for room in _rooms_in_order(rooms):
        # What a tool changes, then (said once for the room) what is read only.
        members = rooms[room]
        is_read = [capabilities.get(e.domain).mode == capabilities.READ_ONLY for e in members]
        reads = [e for e, r in zip(members, is_read) if r]
        # Counted, not named: the rare devices that were not used lately (steps 2 and 3 only).
        is_rare = [tier in (GROUPED, COMPACT) and capabilities.get(e.domain).rare and e.entity_id not in keep for e in members]
        rares = [e for e, r in zip(members, is_rare) if r]
        is_listed = [not (r or x) for r, x in zip(is_read, is_rare)]
        if tier == COMPACT:  # one tag for all the devices of a type
            by_tag: dict[str, list[str]] = {}
            for e, listed_ in zip(members, is_listed):
                if listed_:
                    by_tag.setdefault(e.tag, []).append(e.name or e.label)
            texts = ["; ".join(f"[{tag}] " + ", ".join(sorted(names)) for tag, names in sorted(by_tag.items()))]
        else:
            texts = ["; ".join(sorted(f"{e.label} [{e.tag}]" for e, listed_ in zip(members, is_listed) if listed_))]
        if rares:
            counted_rare = True
            texts.append(f"{RARE_HEADER}: {_count_text(Counter(_class_key(e) for e in rares))}")
        if reads:
            if tier in (GROUPED, COMPACT):  # counted by class (their values are read with get_state)
                reading = _count_text(Counter(_class_key(e) for e in reads))
            else:
                reading = "; ".join(sorted(f"{e.label} [{e.tag}]" for e in reads))
            texts.append(f"Read only: {reading}")
        lines.append(f"- {room}: " + ". ".join(t for t in texts if t))
    if counted_rare:
        lines.append(RARE_FOOTER)
    if skipped:
        lines.append("Not listed, read with get_state: " + _count_text(Counter(_class_key(e) for e in skipped)))
    return "\n".join(lines)


def most_used_entries(hass: HomeAssistant, items: list[Entry]) -> list[Entry]:
    """The devices a tool changes that the home uses most, the most used first.

    From the use counted by ``last_target`` (how often, then how recently). The ranking is read
    once and kept for ``PICK_TTL``: the text of the inventory must not change at every action, a
    new text is a new conversation. Nothing used yet: none.
    """
    controlled = {e.entity_id: e for e in items if capabilities.get(e.domain).mode == capabilities.CONTROLLED}
    now = time.monotonic()
    cached = hass.data.get(PICK_KEY)
    if cached and now - cached[0] < PICK_TTL and all(i in controlled for i in cached[1]):
        ids = cached[1]
    else:
        ids = [i for i in last_target.most_used(hass) if i in controlled][:USED_NAMES]
        if ids:
            hass.data[PICK_KEY] = (now, ids)
        else:
            hass.data.pop(PICK_KEY, None)
    return [controlled[i] for i in ids]


def rare_named(hass: HomeAssistant, items: list[Entry]) -> frozenset[str]:
    """The rare devices that stay by name in steps 2 and 3: the ``RARE_NAMED`` used most recently.

    Read once and kept for ``PICK_TTL`` like the ranking of step 4: the text of the inventory must not
    change at every action, a new text is a new conversation. Nothing used yet: none.

    NEEDS HARDWARE TEST: in a home above the target size with many automations, buttons or cameras, a
    command on a rare device that is not named takes find_devices and then the action (two calls), one
    that was used lately takes one call; Claude never invents a name.
    """
    rare = {e.entity_id for e in items if capabilities.get(e.domain).rare}
    now = time.monotonic()
    cached = hass.data.get(RARE_KEY)
    if isinstance(cached, tuple) and now - cached[0] < PICK_TTL and cached[1] <= rare:
        return cached[1]
    ids = frozenset([i for i in last_target.most_recent(hass) if i in rare][:RARE_NAMED])
    if ids:
        hass.data[RARE_KEY] = (now, ids)
    else:
        hass.data.pop(RARE_KEY, None)
    return ids


def names_that_fit(hass: HomeAssistant, items: list[Entry], base: str, target: int) -> list[Entry]:
    """The devices to name in step 4: the used ones, then the others by room, while the text fits.

    ``base`` is the text without names. It stops at the first device that does not fit, so that a
    device is never named before one that matters more.
    """
    used = most_used_entries(hass, items)
    taken = {e.entity_id for e in used}
    others = sorted(  # a rare device is named only when it was used (``used`` above)
        (
            e for e in items
            if capabilities.get(e.domain).mode == capabilities.CONTROLLED and not capabilities.get(e.domain).rare
            and e.entity_id not in taken
        ),
        key=lambda e: (e.area == NO_ROOM, e.area, e.label),
    )
    size, rooms, chosen = len(base) + 1 + len(NAMES_HEADER), set(), []
    for entry in used + others:
        item = f"{entry.label} [{entry.tag}]"
        cost = len(item) + (2 if entry.area in rooms else len(entry.area) + 5)  # "; " or "\n- room: "
        if size + cost > target:
            break
        size += cost
        rooms.add(entry.area)
        chosen.append(entry)
    return chosen


def build(hass: HomeAssistant, target: int | None = None) -> str:
    """The inventory of the home: the first step of the ladder that fits the target size."""
    items = entries(hass)
    if not items:
        return "No device is exposed to the assistant yet."
    target = TARGET_CHARS if target is None else target
    for tier in (FULL, GROUPED, COMPACT) if EXTRA_STEPS else (FULL, GROUPED):
        text = _render(items, tier, keep=rare_named(hass, items) if tier else frozenset())
        if len(text) <= target:
            break
    else:
        tier = ROOMS
        text = base = _render(items, tier)
        if EXTRA_STEPS:
            text = _render(items, tier, names_that_fit(hass, items, base, target))
    # Quiet when the home fits; a reduced inventory is worth one line each time it is built.
    LOGGER.log(
        logging.INFO if tier else logging.DEBUG, "Inventory of %d devices: %d characters, step %d (target %d)", len(items), len(text), tier, target
    )
    return text
