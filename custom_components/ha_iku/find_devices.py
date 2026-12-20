"""The ``find_devices`` tool: look the home up when needed, instead of receiving all of it in advance.

The overview sent to claude.ai when a conversation starts is a photo: it grows with the home, it
gets old (a device added later is not in it) and a long list degrades the answers. This tool is
the other half of the design: Claude asks, the home answers with the live states.

It only reads. It never acts and never chooses: it returns a short ranked list (name to say back,
room, type, state in words, whether a tool can control it) and Claude, or the user, picks. Only
the devices exposed to Assist can be found. Nothing is done, so no action check applies, but it
reads the live states exactly as ``get_state`` does: the access rules of ``get_state`` apply to it
too (``ACCESS_LIKE``, used by ``preflight.py``), and a rule written for ``find_devices`` itself
applies as well.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import area_registry as ar

FIND_TOOL = "find_devices"
# The tool whose access rules also apply to this one: it reads the same live states.
ACCESS_LIKE = "get_state"

# Devices listed in one answer (a room of a dozen devices fits); the rest is counted.
MAX_RESULTS = 15
# Rooms or types named as a way out of an empty answer.
MAX_HINTS = 20
# A device whose name shares no word with the query is still kept when the spelling is this close
# (0.6 is the default of difflib.get_close_matches): a misheard word is not a different device.
SPELLING = 0.6

# Added to the failure messages of the other tools, which already list their candidates.
FIND_HINT = " Not the right one? find_devices searches the whole home, any room, type or spelling."

FIND_SPEC = {
    "name": FIND_TOOL,
    "description": (
        "Search the devices of the home, live. Use it when the name asked for is not in the device "
        "list, when several could fit, to see what exists in a room or of one kind, or when the "
        "list may be out of date. Gives the name to use, room, type, current state and whether it "
        "can be controlled, best match first. It never acts and never chooses: if several fit, ask."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Name, or part of it, as the user said it."},
            "area": {"type": "string", "description": "Room, as written in the device list. Not inside query."},
            "type": {
                "type": "string",
                "description": "Kind, in English: a domain (light, cover, sensor...) or a class (door, motion, temperature...).",
            },
        },
    },
}


def _text(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _kinds(state: State) -> set[str]:
    """What an entity can be called by type: its domain and its device class."""
    from .voice_tools import _norm

    kinds = {_norm(state.domain)}
    if isinstance(state.attributes.get("device_class"), str):
        kinds.add(_norm(state.attributes["device_class"]))
    return kinds


def _is_kind(state: State, wanted: str) -> bool:
    """True when the type asked for is the domain or the class of the entity (a plural is accepted)."""
    from .voice_tools import _norm

    word = _norm(wanted)
    asked = {word}
    for ending in ("s", "es"):
        if word.endswith(ending):
            asked.add(word[: -len(ending)])
    return bool(asked & _kinds(state))


def _controllable(domain: str) -> bool:
    """Can one of our tools act on this domain? Read from the capabilities table."""
    from . import capabilities

    return capabilities.get(domain).mode == capabilities.CONTROLLED


def _line(candidate: Any, state: State) -> str:
    from .voice_tools import live_reading

    item = {"state": state.state, "attributes": dict(state.attributes), "domain": state.domain}
    kind = state.domain
    if isinstance(state.attributes.get("device_class"), str):
        kind += " " + state.attributes["device_class"]
    reading = live_reading(item)[:80]
    control = "controllable" if _controllable(state.domain) else "read only"
    return f"- {candidate.name} ({candidate.area or 'no room'}, {kind}, {reading}, {control})"


def _none(why: str, hints: dict[str, list[str]]) -> str:
    text = f"found: none. {why}"
    for label, values in hints.items():
        if values:
            shown = sorted(set(values))[:MAX_HINTS]
            text += f" {label}: {', '.join(shown)}{', ...' if len(set(values)) > MAX_HINTS else ''}."
    return text


def find_devices(hass: HomeAssistant, args: dict[str, Any]) -> str:
    """The devices that fit a name, a room and/or a type, from the live states."""
    from homeassistant.components.homeassistant.exposed_entities import async_should_expose

    from .candidates import TIER_EXACT, TIER_SHARED, rank_entities
    from .voice_tools import _area_matches, _norm

    query, area, kind = _text(args.get("query")), _text(args.get("area")), _text(args.get("type"))
    states = [s for s in hass.states.async_all() if async_should_expose(hass, "conversation", s.entity_id)]
    areas = list(ar.async_get(hass).async_list_areas())

    if area and _norm(area) not in {_norm(n) for a in areas for n in (a.name, *a.aliases)}:
        return _none(f'No room called "{area}".', {"Rooms": [a.name for a in areas]})
    if kind and not any(_is_kind(s, kind) for s in states):
        present = [k for s in states for k in (s.domain, s.attributes.get("device_class")) if isinstance(k, str)]
        return _none(f'No device of type "{kind}".', {"Types": present})

    pool = [
        s
        for s in states
        if (not area or _area_matches(hass, s.entity_id, area)) and (not kind or _is_kind(s, kind))
    ]
    ranked = rank_entities(hass, [s.entity_id for s in pool], query, area)
    if query:
        ranked = [c for c in ranked if c.tier <= TIER_SHARED or c.similarity >= SPELLING]
    if not ranked:
        scope = " ".join(p for p in (f"in {area}" if area else "", f"of type {kind}" if kind else "") if p)
        text = _none(f'Nothing matches "{query}"{" " + scope if scope else ""}.' if query else f"Nothing {scope}.", {})
        if query and pool:
            text += f" {len(pool)} other device(s) fit the room and type: leave query out to list them."
        elif query:
            text += " Try without query, with a room or a type."
        return text

    exact = query and any(c.tier == TIER_EXACT for c in ranked)
    header = f"found: {len(ranked)}"
    if query:
        header += f" ({'exact name match, ' if exact else 'no exact name, '}closest first)"
    if len(ranked) > MAX_RESULTS:
        header += f". Showing the first {MAX_RESULTS}: narrow with area, type or query"
        if not area:
            by_room = Counter(c.area or "no room" for c in ranked)
            header += ". Rooms: " + ", ".join(f"{r} ({n})" for r, n in by_room.most_common(MAX_HINTS))
    lines = [header]
    for candidate in ranked[:MAX_RESULTS]:
        state = hass.states.get(candidate.entity_id)
        if state is not None:
            lines.append(_line(candidate, state))
    return "\n".join(lines)
