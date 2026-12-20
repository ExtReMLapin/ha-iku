"""A tool of a spoken turn waits for the satellite context before it runs.

Home Assistant tells which satellite speaks only when the conversation agent takes the turn, and
that can be later than the first tool call of Claude when Home Assistant is slow. A tool that ran
before that did not know the room (and no speaker for the access rules). The wait is bounded by
what is left of the tool's own time, since claude.ai abandons a tool after about 15 s.

The values are in ``const.py`` (``CONTEXT_WAIT_SECONDS``, ``TOOL_DEADLINE_SECONDS``,
``TOOL_RESERVE_SECONDS``, ``LATENCY_LOG``) and are read at each call.
"""

from __future__ import annotations

import asyncio
import time
import weakref
from dataclasses import dataclass
from typing import Any

from . import const
from .const import DOMAIN, LOGGER

DATA_LATENCY = f"{DOMAIN}_context_latency"

# Read through this name so that a test can replace the clock.
now = time.monotonic

# Turns that already got their one warning.
_warned: weakref.WeakSet = weakref.WeakSet()


@dataclass
class LatencyStats:
    """What the tools of the spoken turns waited, since Home Assistant started (``LATENCY_LOG`` on)."""

    tools: int = 0
    waited: int = 0
    timeouts: int = 0
    wait_total_ms: float = 0.0
    wait_max_ms: float = 0.0


def wait_budget(started: float, at: float) -> float:
    """Seconds a tool asked at ``started`` may still wait at ``at`` (0 when its time is used up)."""
    left = const.TOOL_DEADLINE_SECONDS - const.TOOL_RESERVE_SECONDS - (at - started)
    return max(0.0, min(const.CONTEXT_WAIT_SECONDS, left))


async def async_wait_for_context(hass: Any, turn: Any, name: str, started: float) -> Any:
    """The ``llm_context`` of the turn: the claimed one, else the fallback it holds (``None`` without one).

    ``started`` is when the tool was asked (so a tool that stood in the line of the changes has
    less time left). Waits for the claim, no longer than ``wait_budget``, and picks the context
    up once more at the end, since the claim can land in the very instant the wait gives up.
    """
    begun = now()
    waited = False
    if not turn.claimed.is_set():
        budget = wait_budget(started, begun)
        if budget > 0:
            waited = True
            try:
                await asyncio.wait_for(turn.claimed.wait(), budget)
            except TimeoutError:
                pass
    known = turn.claimed.is_set()
    took = now() - begun
    if known:
        turn.mark("context_ready")
    elif turn not in _warned:
        _warned.add(turn)
        LOGGER.warning(
            "The tool %s ran without knowing which satellite is speaking: Home Assistant had not "
            "given the turn to the conversation agent after %.1f s",
            name, now() - started,
        )
    if const.LATENCY_LOG:
        _record(hass, turn, name, started, took, waited, known)
    # Not claimed: whatever the turn holds (None, or the context that ``satellite_ctx.fallback_context``
    # built from the estimate of the satellite at the speech step), never a guess made here.
    return turn.llm_context


def _record(hass: Any, turn: Any, name: str, started: float, took: float, waited: bool, known: bool) -> None:
    """Count one tool and log how late the claim was (claim minus tool call, in ms)."""
    stats = hass.data.get(DATA_LATENCY)
    if not isinstance(stats, LatencyStats):
        stats = hass.data[DATA_LATENCY] = LatencyStats()
    stats.tools += 1
    if waited:
        stats.waited += 1
        stats.wait_total_ms += took * 1000
        stats.wait_max_ms = max(stats.wait_max_ms, took * 1000)
    if not known:
        stats.timeouts += 1
    claimed_at = getattr(turn, "marks", {}).get("agent_started")
    claim_lag = None if claimed_at is None else round((claimed_at - started) * 1000)
    LOGGER.info(
        "Context latency, tool %s: waited %d ms, claim %s ms after the tool call, context %s "
        "(%d tools, %d waited, %d without context, longest wait %d ms)",
        name, round(took * 1000), claim_lag if claim_lag is not None else "never",
        "known" if known else "missing", stats.tools, stats.waited, stats.timeouts, round(stats.wait_max_ms),
    )
