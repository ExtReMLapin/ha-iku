"""Ranked candidates for a device name that is doubtful (unknown, or fitting several devices).

When a name matches nothing, or matches several devices, Claude is told which devices exist, the
closest first, each with its room and its state. The code only lists and orders: it never picks
the device, because choosing between "Lampe salon" and "Lampe salon canapé" is the model's job
(or the user's, by a question).

The order is stable: same home and same wish give the same list, whatever the registry order.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from typing import Any, Iterable

from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from . import capabilities

try:
    from homeassistant.helpers.llm import rank_name_match
except ImportError:  # an older Home Assistant: same contract, written here
    def rank_name_match(query: str, names: Iterable[str], aliases: Iterable[str], other: Iterable[str]) -> int | None:
        """0 exact name, 1 exact alias, 2 partial name, 3 partial alias or other, None no match."""
        rank = None
        for name in names:
            if name.casefold() == query:
                return 0
            if query in name.casefold():
                rank = 2
        for alias in aliases:
            if alias.casefold() == query:
                return 1
            if rank is None and query in alias.casefold():
                rank = 3
        if rank is None and any(query in value.casefold() for value in other):
            rank = 3
        return rank

# Entries kept in a list for Claude (the rest is counted): a spoken answer never needs more.
MAX_CANDIDATES = 12

# Tiers, the lower the closer. The name asked for is compared with every name of the device.
TIER_EXACT = 0  # the same name
TIER_INSIDE = 1  # the name asked for is part of the device name ("lampe salon" in "lampe salon canape")
TIER_WORDS = 2  # every word asked for is in the device name, in any order
TIER_SHORTER = 3  # the device name is part of what was asked ("lampe salon gauche" for "lampe salon")
TIER_SHARED = 4  # at least one word in common
TIER_FAR = 5  # nothing in common: only the spelling can tell

# The devices a tool may reach, for the tools whose name tells the domain (Claude may leave
# "domain" out). Keys are the names Claude sees. Read from the capabilities table.
TOOL_DOMAINS: dict[str, list[str]] = capabilities.tool_domains()


@dataclass(frozen=True)
class Candidate:
    """One device that could be the one meant."""

    entity_id: str
    name: str  # the name to say back to the tool: the one Home Assistant accepts
    area: str | None
    state: str
    tier: int
    similarity: float
    in_area: bool


def _area_name(hass: HomeAssistant, entity_id: str) -> str | None:
    from .voice_tools import _entity_area

    entry = er.async_get(hass).async_get(entity_id)
    area = ar.async_get(hass).async_get_area(_entity_area(entry, dr.async_get(hass)) or "")
    return area.name if area else None


def _score(wanted: str, wanted_tokens: set[str], names: list[str]) -> tuple[int, float]:
    """(tier, similarity) of the best of the names of one device for what was asked."""
    from .voice_tools import _norm, _tokens

    best_tier, best_sim = TIER_FAR, 0.0
    for name in names:
        folded = _norm(name)
        if not folded:
            continue
        tokens = _tokens(name)
        rank = rank_name_match(wanted, (folded,), (), ())
        if rank == 0:
            tier = TIER_EXACT
        elif rank == 2:
            tier = TIER_INSIDE
        elif wanted_tokens and wanted_tokens <= tokens:
            tier = TIER_WORDS
        elif tokens and tokens <= wanted_tokens:
            tier = TIER_SHORTER
        elif wanted_tokens & tokens:
            tier = TIER_SHARED
        else:
            tier = TIER_FAR
        best_tier = min(best_tier, tier)
        best_sim = max(best_sim, difflib.SequenceMatcher(None, wanted, folded).ratio())
    return best_tier, best_sim


def rank_entities(
    hass: HomeAssistant, entity_ids: Iterable[str], name: Any = None, area: Any = None
) -> list[Candidate]:
    """The entities, closest to the spoken name first.

    Order: closeness of the name (see the tiers), then the ones in the room asked for, then the
    spelling, then the name and the id (so that two runs give the same list). Without a name,
    the ones in the room asked for come first, then the names in alphabetical order.
    """
    from .voice_tools import _area_matches, _names_of, _norm, _tokens, match_names

    name = name if isinstance(name, str) else None
    area = area if isinstance(area, str) else None
    wanted = _norm(name)
    wanted_tokens = _tokens(name)
    ranked: list[tuple[tuple[Any, ...], Candidate]] = []
    for entity_id in dict.fromkeys(entity_ids):
        state = hass.states.get(entity_id)
        if state is None:
            continue
        accepted = match_names(hass, entity_id)
        spoken = accepted[0]
        tier, similarity = (TIER_EXACT, 0.0)
        if wanted:
            names = list(dict.fromkeys([*accepted, *_names_of(hass, entity_id)]))
            tier, similarity = _score(wanted, wanted_tokens, names)
        in_area = bool(area) and _area_matches(hass, entity_id, area)
        candidate = Candidate(entity_id, spoken, _area_name(hass, entity_id), state.state, tier, similarity, in_area)
        key = (tier, not in_area, -round(similarity, 6), _norm(spoken), entity_id)
        ranked.append((key, candidate))
    return [candidate for _, candidate in sorted(ranked, key=lambda item: item[0])]


def describe(candidate: Candidate) -> str:
    """"Name (room, state)": what Claude reads for one device."""
    return f"{candidate.name} ({candidate.area or 'no room'}, {candidate.state})"


def format_candidates(candidates: list[Candidate], limit: int = MAX_CANDIDATES) -> str:
    """The candidates on one line, in the order given, the rest counted."""
    text = "; ".join(describe(c) for c in candidates[:limit])
    if len(candidates) > limit:
        text += f"; and {len(candidates) - limit} more"
    return text
