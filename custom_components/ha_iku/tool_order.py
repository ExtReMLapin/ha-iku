"""Order of the tools of one spoken turn.

Claude may ask for several tools in the same turn ("turn on the lamp, then turn it off").
They arrive one by one but used to run at the same time, so a slow one could finish after a
fast one that was asked later. Tools that change something now run one after the other, in
the order they arrived; tools that only read never wait, and never make the others wait.
"""

from __future__ import annotations

import asyncio

from .const import LOGGER

# The names Claude sees of the tools that do not change anything. Any other name (a new
# tool, a script, an unknown one) is treated as a change: waiting a little is safe, running
# two changes in the wrong order is not.
READ_ONLY_TOOLS = frozenset(
    {
        "get_state",
        "find_devices",
        "get_datetime",
        "get_calendar_events",
        "get_history",
        "search_statistics",
        "read_list",
        "who_is_home",
        "get_forecast",
        "who_is_speaking",
        "list_people",
        "get_permissions",
    }
)

# A change that waits longer than this for the one before it goes anyway (a stuck tool must
# not freeze the turn: claude.ai gives up after about 15 s).
ORDER_WAIT = 12.0


class ToolTicket:
    """A place in the line of one turn. ``previous`` is the change that came before."""

    def __init__(self, previous: asyncio.Future | None, mine: asyncio.Future | None) -> None:
        self._previous = previous
        self._mine = mine

    async def wait_turn(self) -> None:
        """Return when every earlier change of the turn is over (at once for a read)."""
        if self._previous is None or self._previous.done():
            return
        try:
            await asyncio.wait_for(asyncio.shield(self._previous), ORDER_WAIT)
        except TimeoutError:
            LOGGER.warning("A tool waited more than %.0f s for the one before it: running it anyway", ORDER_WAIT)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the earlier tool failing is not this one's problem
            pass

    def release(self) -> None:
        """Say that this tool is over (success, failure or cancellation): the next one may start."""
        if self._mine is not None and not self._mine.done():
            self._mine.set_result(None)


class ToolOrder:
    """One per spoken turn. ``ticket`` must be called when a tool call arrives, not later."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._tail: asyncio.Future | None = None

    def ticket(self, name: str) -> ToolTicket:
        if name in READ_ONLY_TOOLS:
            return ToolTicket(None, None)
        mine = self._loop.create_future()
        ticket = ToolTicket(self._tail, mine)
        self._tail = mine
        return ticket
