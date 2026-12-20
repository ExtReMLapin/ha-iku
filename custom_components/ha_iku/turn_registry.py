"""Bookkeeping of the spoken turns that are between two Assist stages.

Several turns can overlap (two satellites, two pipelines). Each stage hands a turn to the
next one through this registry instead of a single slot:

- ``pending``: turns whose transcript was returned by the speech-to-text stage and that no
  conversation agent has claimed yet. The key is the turn itself (``turn_id``); the
  conversation stage picks the one whose transcript equals the text it received.
- ``speaking``: claimed turns waiting for the text-to-speech stage. Home Assistant gives that
  stage no identifier of the pipeline (only the language, the options and the text), so the
  turn is chosen by the text being spoken when there are several candidates, and by order
  of arrival otherwise.

The registry never decides anything the model should decide; it only pairs the stages of one
turn. With a single turn it behaves like the two slots it replaces.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import OrderedDict
from collections.abc import AsyncGenerator
from typing import Any


def norm(text: str | None) -> str:
    """Lower-case text without anything that is not a letter or a digit."""
    return re.sub(r"[^\w]+", "", (text or "").lower())


class TurnRegistry:
    """The turns waiting for the next Assist stage, oldest first."""

    def __init__(self, ttl: float, speaking_factor: float = 3.0) -> None:
        self._ttl = ttl
        self._speaking_ttl = ttl * speaking_factor
        self._pending: OrderedDict[str, Any] = OrderedDict()
        self._speaking: OrderedDict[str, Any] = OrderedDict()

    # -- speech-to-text -> conversation ------------------------------------------

    def add_pending(self, turn: Any) -> None:
        self._pending.pop(turn.turn_id, None)
        self._pending[turn.turn_id] = turn

    def claim(self, text: str) -> Any | None:
        """Move the oldest pending turn whose transcript matches ``text`` to ``speaking``."""
        now = time.monotonic()
        wanted = norm(text)
        for turn_id, turn in list(self._pending.items()):
            if now - turn.handed_at > self._ttl:
                continue
            if norm(turn.transcript_text) != wanted:
                continue
            del self._pending[turn_id]
            self._speaking[turn_id] = turn
            return turn
        return None

    # -- conversation -> text-to-speech --------------------------------------------

    def speaking_candidates(self) -> list[Any]:
        """Claimed turns that are still recent, oldest first."""
        now = time.monotonic()
        return [t for t in self._speaking.values() if now - t.handed_at <= self._speaking_ttl]

    def take_speaking(self, first_text: str | None = None) -> Any | None:
        """Remove and return the turn to speak.

        ``first_text`` is the beginning of the text Home Assistant sends to the speech stage.
        It picks the turn whose reply contains it. With no match, or without text, the
        oldest candidate is taken.
        """
        candidates = self.speaking_candidates()
        if not candidates:
            return None
        chosen = candidates[0]
        wanted = norm(first_text)
        if wanted and len(candidates) > 1:
            for turn in candidates:
                if wanted in norm(getattr(turn, "reply_text", "")):
                    chosen = turn
                    break
        del self._speaking[chosen.turn_id]
        return chosen

    # -- housekeeping ---------------------------------------------------------------

    def discard(self, turn: Any) -> None:
        """Forget a turn that ended (closed, timed out)."""
        self._pending.pop(turn.turn_id, None)
        self._speaking.pop(turn.turn_id, None)

    def purge(self) -> None:
        """Drop the entries that nobody claimed in time."""
        now = time.monotonic()
        for store, ttl in ((self._pending, self._ttl), (self._speaking, self._speaking_ttl)):
            for turn_id in [k for k, t in store.items() if now - t.handed_at > ttl]:
                del store[turn_id]

    @property
    def oldest_pending(self) -> Any | None:
        return next(iter(self._pending.values()), None)

    @property
    def oldest_speaking(self) -> Any | None:
        return next(iter(self._speaking.values()), None)


# How long to wait for the first text of the answer when several turns could be the one spoken.
PEEK_SECONDS = 5.0


async def async_pick_speaking(
    registry: TurnRegistry, message_gen: AsyncGenerator[str], wait: float = PEEK_SECONDS
) -> tuple[Any | None, AsyncGenerator[str]]:
    """Take the turn to speak, and return the text generator to keep using.

    With zero or one candidate nothing is read from ``message_gen``. With several, its first
    piece is read to tell them apart, and then given back in front of the rest.
    """
    if len(registry.speaking_candidates()) <= 1:
        return registry.take_speaking(), message_gen

    async def _first() -> str:
        return await message_gen.__anext__()

    task = asyncio.ensure_future(_first())
    await asyncio.wait({task}, timeout=wait)
    first: str | None = None
    if task.done() and not task.cancelled() and task.exception() is None:
        first = task.result()
    turn = registry.take_speaking(first)

    async def _replay() -> AsyncGenerator[str]:
        try:
            yield await task
        except StopAsyncIteration:
            return
        async for piece in message_gen:
            yield piece

    return turn, _replay()
