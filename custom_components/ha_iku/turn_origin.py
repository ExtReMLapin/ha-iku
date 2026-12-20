"""Where a turn comes from: a person, or the home itself.

A turn is HUMAN when somebody speaks or types to the assistant. It is AUTOMATIC when nobody does:
a timer that ended and wakes Claude up, a schedule that is replayed. Claude can write anything
in the instruction of a timer, and a text found on a web page can make Claude write it, so an
automatic turn is never a person: it can neither say yes nor open the house.

Rules (the preflight step ``origin`` and the two-turn confirmations use them):

(a) an automatic turn never unlocks or opens an access (``refuse_opening``);
(b) an automatic turn is never the "later turn" that confirms a request, and cannot ask one;
(c) a request that waits for a yes is bound to the conversation and to a human turn: only the NEXT
    human turn OF THE SAME CONVERSATION can confirm it (each conversation counts its own turns: a
    person who speaks elsewhere in the home does not end the request), and only if that turn has
    not read outside text first (a calendar title, a forecast, a list: ``untrusted.SOURCES``). A
    request that the next turn does not resume (the user said no, or spoke of something else) is
    gone for good;
(d) there is a ceiling on the requests that wait (``MAX_PENDING``);
(e) an automatic turn drives nothing the capabilities table marks as sensitive (``capabilities.
    refuses_automatic``: what runs instead of switching, what is reached by name only, a siren...),
    no ``script__*`` tool, and neither sets a timer (no chain of wake-ups without a person) nor
    changes a schedule (``restrict_automatic``). Its "turn everything off" sweeps the lights only: what
    a person has to ask for (``include_plugs``, ``include_appliances``) is refused, except in a schedule
    the user asked for and was read back. A named plug or virtual switch stays drivable (a timer that
    switches one is a use of its own), and so does the thermostat (a decision to validate).

What the second turn proves, and what it does not. The yes is NOT verified: the code never reads what
the user says, "the next human turn of the conversation" is counted, not understood. It is Claude
who decides that a message means yes, as for every other tool. Any later human turn that calls the
tool again with the same parameters is taken as the yes; only a text read in that turn (the
``tainted`` flag) is held against it. A text read outside the plugin (web search, connectors) is not
seen. For a real, verified yes, put a ``confirmed`` rule on the tool in ``claude_access.yaml``
(``manage_schedules`` when ``action`` is cancel, ``set_model``): the phone of a person present then
IS the confirmation (``approved_on_phone``), in a single call and with nothing for the model to
repeat. The creation of a schedule is the exception: its first call reads the schedule back and rings
nobody, and the phone is asked once at the spoken yes, so it keeps its two turns (``recurrence``).
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from homeassistant.core import HomeAssistant

from .const import DOMAIN, LOGGER

HUMAN = "human"
AUTOMATIC = "automatic"

DATA_ORIGIN = f"{DOMAIN}_origin"
MAX_PENDING = 5  # requests that one turn may leave waiting for a yes, all tools together
MAX_TURNS = 50  # human turns remembered
MAX_CONVERSATIONS = 50  # conversations whose turns are counted (the oldest is forgotten, with its requests)


@dataclass(frozen=True)
class Turn:
    """What a tool needs to know about the turn that calls it."""

    origin: str = HUMAN
    ident: str | None = None  # turn_id (voice) or turn_key (typed); None when the turn is not known
    conv: str | None = None  # the claude.ai conversation
    epoch: int = 0  # the rank of this human turn in its conversation (0 when unknown or automatic)
    tainted: bool = False  # an outside text was read earlier in this turn

    @property
    def human(self) -> bool:
        return self.origin == HUMAN and bool(self.ident) and self.epoch > 0


def resolve(origin: str | None, on_behalf_of: str | None = None) -> str:
    """The origin of a call: the one that was given, else automatic for a replayed schedule."""
    if origin in (HUMAN, AUTOMATIC):
        return origin
    return AUTOMATIC if on_behalf_of is not None else HUMAN


def _state(hass: HomeAssistant) -> dict[str, Any]:
    return hass.data.setdefault(
        DATA_ORIGIN, {"epochs": OrderedDict(), "turns": OrderedDict(), "pending": {}}
    )


def _next_epoch(hass: HomeAssistant, conv: str | None) -> int:
    """The rank of a new human turn in its conversation. The count is kept PER conversation: a person who
    speaks elsewhere in the home (another satellite, the window) must not end the request of this one.

    A turn that cannot say which conversation it belongs to may be in any of them: it counts for all
    (the strict answer; it does not happen when the caller knows its conversation).
    """
    state = _state(hass)
    epochs: OrderedDict[str, int] = state["epochs"]
    if not conv:
        for key in epochs:
            epochs[key] += 1
        epochs[""] = epochs.get("", 0) + (0 if "" in epochs else 1)
        return epochs[""]
    epochs[conv] = epochs.get(conv, 0) + 1
    epochs.move_to_end(conv)
    while len(epochs) > MAX_CONVERSATIONS:
        gone, _ = epochs.popitem(last=False)
        for key in [k for k in state["pending"] if (k[2] or "") == gone]:
            state["pending"].pop(key, None)
    return epochs[conv]


def begin_turn(hass: HomeAssistant, ident: str | None, conv: str | None = None) -> int:
    """A human turn begins (it may never call a tool: "no" is a turn). Idempotent; returns its epoch.

    ``conv`` is the conversation it belongs to. A turn first seen without one takes the conversation
    of its first tool call (``enter``).
    """
    if not ident:
        return 0
    state = _state(hass)
    turns: OrderedDict[str, list[Any]] = state["turns"]
    record = turns.get(ident)
    if record is None:
        turns[ident] = [_next_epoch(hass, conv), False, conv or None]
        while len(turns) > MAX_TURNS:
            turns.popitem(last=False)
    elif conv and not record[2]:
        record[0], record[2] = _next_epoch(hass, conv), conv  # now it is known where this turn happens
    return turns[ident][0] if ident in turns else 0


def enter(hass: HomeAssistant, origin: str, ident: str | None, conv: str | None, tool: str) -> Turn:
    """Register a tool call and say which turn it belongs to."""
    if origin != HUMAN or not ident:
        return Turn(origin, ident, conv)
    from . import untrusted

    epoch = begin_turn(hass, ident, conv)
    record = _state(hass)["turns"].get(ident)
    if record is None:  # forgotten (more than MAX_TURNS turns ago): an unknown turn
        return Turn(origin, ident, conv)
    turn = Turn(origin, ident, conv, epoch, tainted=record[1])
    _forget_stale(hass, conv, epoch)
    # What it returns is text written by someone else. Not so for the tool that owns a waiting request
    # (listing or repeating the schedule that the user was just asked about), nor for a reading of the home
    # (``untrusted.READINGS``): that one spoils the turn only if what it read is free text (see ``taint``).
    if (
        tool in untrusted.SOURCES and tool not in untrusted.READINGS
        and tool not in {p["kind"] for p in _state(hass)["pending"].values()}
    ):
        record[1] = True
    return turn


def taint(hass: HomeAssistant, ident: str | None) -> None:
    """Hold against the turn that it has read an outside text (a reading of the home that carried free text)."""
    record = _state(hass)["turns"].get(ident) if ident else None
    if record is not None:
        record[1] = True


def _forget_stale(hass: HomeAssistant, conv: str | None, epoch: int) -> None:
    """Forget the requests of this conversation that a turn has gone past (others are not concerned)."""
    pending = _state(hass)["pending"]
    for key in [k for k, p in pending.items() if (k[2] or "") == (conv or "") and p["epoch"] + 1 < epoch]:
        pending.pop(key, None)


def refuse_opening(name: str, args: dict[str, Any]) -> str | None:
    """The refusal of an automatic turn that would unlock or open, or None.

    An entrance is a tool of a domain that the capabilities table marks as ``access`` (lock,
    cover, valve). Such a tool may only be driven in the direction that ``recurrence.ACTIONS``
    already replays without a person (lock, close): nothing else is ever done with nobody there,
    and what ``recurrence.NEVER`` names (unlock, open) least of all.
    """
    from . import capabilities, recurrence

    entrances = {
        tool for tool, domains in capabilities.tool_domains().items()
        if any(capabilities.get(domain).access for domain in domains)
    }
    if name not in entrances:
        return None
    safe = {fixed.get("action") for tool, fixed in recurrence.ACTIONS.values() if tool in entrances}
    action = args.get("action")
    if action in safe and action not in recurrence.NEVER:
        return None
    from .access import ONLY_THIS_REQUEST

    LOGGER.warning("An automatic turn tried %s(%s) and was refused", name, action)
    return (
        f"Not done: this was started by a timer or a schedule, with nobody present to say yes, and "
        f"{name} only does what is safe without a person ({', '.join(sorted(safe))}). Unlocking and "
        f"opening are only done when someone asks in person. Say so briefly. {ONLY_THIS_REQUEST}"
    )


# ------------------------------------------------------------------ requests that wait for a yes


def _key(turn: Turn, kind: str, key: str) -> tuple[str, str, str | None]:
    return (kind, key, turn.conv or None)


def take(hass: HomeAssistant, turn: Turn, kind: str, key: str, now: float, window: float) -> dict[str, Any] | None:
    """The waiting request, when this call is the yes of a request asked in the previous human turn.

    The request is taken out (it can only be confirmed once): give it back with ``restore`` when
    something after the yes refuses, so that the yes is not lost. A call that cannot confirm it,
    made in a later turn, ends it. None when this call is not a yes.
    """
    pending = _state(hass)["pending"]
    found = pending.get(_key(turn, kind, key))
    if found is None:
        return None
    if (
        turn.human and not turn.tainted and found["epoch"] + 1 == turn.epoch
        and now - found["at"] <= window
    ):
        return pending.pop(_key(turn, kind, key), None)
    if found["epoch"] != turn.epoch:
        pending.pop(_key(turn, kind, key), None)
    return None


def resume(hass: HomeAssistant, turn: Turn, kind: str, key: str, now: float, window: float) -> bool:
    """True when this call is the yes of a request that was asked in the previous human turn (see ``take``)."""
    return take(hass, turn, kind, key, now, window) is not None


def restore(hass: HomeAssistant, turn: Turn, kind: str, key: str, request: dict[str, Any]) -> None:
    """Put back the request that ``take`` returned, because what came after the yes refused (the phone said
    no or did not answer). It is the same request, asked in the same turn as before: it is still the yes
    of the turn that is running, and still dies with the next human turn."""
    _state(hass)["pending"].setdefault(_key(turn, kind, key), request)


def approved_on_phone(hass: HomeAssistant, turn: Turn, tool: str, args: dict[str, Any]) -> bool:
    """True when a person present has ALREADY approved this very call on the phone, so that no second
    turn is needed: a ``confirmed`` rule of ``claude_access.yaml`` applies to the call and a confirmer
    exists. The preflight (step ``confirmation``) asks it before the tool runs: a call that gets here
    was approved, or it would have been refused. (Except the creation of a schedule, which the preflight
    leaves to ``recurrence``: nothing was asked yet, so ``recurrence`` does not use this answer.) That is a verified yes, unlike the second turn, and the
    model has nothing to repeat. Never for an automatic turn: nobody is there, whatever a phone says.
    """
    if turn.origin != HUMAN:
        return False
    from . import access

    if access._state(hass)["confirm"] is None:
        return False
    rule = access._rule_for(access._load_rules(hass), tool, warn=False)  # empty or malformed: the strictest meaning
    if rule is None:
        return False
    return access._applies(rule, args, hass) and access._level(tool, rule) == "confirmed"


def ask(hass: HomeAssistant, turn: Turn, kind: str, key: str, now: float, window: float) -> str | None:
    """Record a request that waits for the user's yes. None when it is recorded, else the refusal."""
    if turn.origin != HUMAN:
        from .access import ONLY_THIS_REQUEST

        return (
            "Not done: this was started by a timer or a schedule, with nobody present to say yes. It is "
            f"only done when the user asks in person. Say so briefly. {ONLY_THIS_REQUEST}"
        )
    pending = _state(hass)["pending"]
    for old in [k for k, p in pending.items() if p["kind"] == kind and now - p["at"] > window]:
        pending.pop(old, None)
    _forget_stale(hass, turn.conv, turn.epoch)
    ident = _key(turn, kind, key)
    found = pending.get(ident)
    if found is not None and found["epoch"] == turn.epoch:
        return None  # asked again in the same turn: still waiting
    pending.pop(ident, None)
    # What one turn may leave waiting (the ones of the turn before die with the next one anyway).
    waiting = sum(1 for k, p in pending.items() if p["epoch"] == turn.epoch and (k[2] or "") == (turn.conv or ""))
    if waiting >= MAX_PENDING:
        return (
            f"Not done: {MAX_PENDING} requests already wait for a yes. They are forgotten after the "
            "user's next message: ask for this one again then."
        )
    pending[ident] = {"kind": kind, "epoch": turn.epoch, "at": now}
    return None


# ------------------------------------------------------------------ what an automatic turn never does


def _refused_text(what: str) -> str:
    from .access import ONLY_THIS_REQUEST

    LOGGER.warning("An automatic turn tried %s and was refused", what)
    return (
        "Not done: this was started by a timer or a schedule, with nobody present to answer for it, and "
        f"{what} is only done when someone asks in person. Say so briefly. {ONLY_THIS_REQUEST}"
    )


def _integration(real: str) -> str | None:
    """The prefix of a Home Assistant tool name (``script__arrosage`` -> ``script``)."""
    prefix, sep, _rest = real.partition("__")
    return prefix if sep else None


def restrict_automatic(
    hass: HomeAssistant, name: str, short: str, args: dict[str, Any], tool_names: dict[str, str] | None = None,
    scheduled: bool = False,
) -> tuple[dict[str, Any], str | None]:
    """What an automatic turn may do with this call: (arguments to go on with, refusal or None).

    Nothing here lists devices: what is sensitive is what the capabilities table says
    (``capabilities.refuses_automatic``), read for the domain a tool is made for, for the integration of
    a Home Assistant tool (``script__*``) and for the domains a turn_on / turn_off may reach. A
    call that also reaches ordinary devices goes on with the ordinary ones only; the code never
    picks a device, it only takes the sensitive domains out. An entrance keeps its own rule
    (``refuse_opening``). Two things are never done with nobody there, whatever they act on: setting a
    timer (a wake-up that sets a wake-up is a chain with no person in it) and changing a schedule. Nor
    does a wake-up sweep what a person has to ask for (``capabilities.refuses_automatic_sweep``); a
    ``scheduled`` replay is what the user asked for and was read back, so it keeps its flags.
    """
    from . import capabilities, recurrence
    from .voice_tools import SWEEP_FLAGS, SWITCH_OFF_ALL

    # NEEDS HARDWARE TEST: set a real timer by voice whose command is "press the button <a button exposed to
    # Assist>" (then the same with a camera, a script and a siren): when it ends, nothing is pressed or switched
    # and Claude says it cannot (log: "An automatic turn tried"); the same sentence typed or spoken by a person
    # still works; and a timer set by that wake-up is refused. The same with a timer whose instruction is "turn
    # everything off, plugs included": refused, while "turn everything off" alone turns off the lights.
    if name == SWITCH_OFF_ALL and not scheduled:
        # Any value that is not empty counts as asked: the tool only honours a real true, so this is the stricter side.
        asked = {kind for kind, flag in SWEEP_FLAGS.items() if args.get(flag)}
        if asked and capabilities.refuses_automatic_sweep(asked):
            return args, _refused_text(f"{name} with {' and '.join(SWEEP_FLAGS[kind] for kind in sorted(asked))}")
    if short == "schedule_command":
        return args, _refused_text("setting a timer")
    if name == recurrence.SCHEDULES_TOOL and args.get("action") in ("create", "cancel"):
        return args, _refused_text(f"{args['action']} of a schedule")
    real = (tool_names or {}).get(name, name)
    integration = _integration(real)
    if integration and capabilities.refuses_automatic(integration):
        return args, _refused_text(name)
    if any(capabilities.refuses_automatic(d) for d in capabilities.domains_of_tool(name)):
        return args, _refused_text(name)
    if short in ("HassTurnOn", "HassTurnOff"):
        return _restrict_generic(hass, short == "HassTurnOff", name, args)
    return args, None


def _restrict_generic(
    hass: HomeAssistant, turning_off: bool, name: str, args: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """turn_on / turn_off of an automatic turn: the domains it may reach, the sensitive ones taken out."""
    from . import capabilities
    from .voice_tools import find_entities

    reachable = capabilities.generic_domains(turning_off)
    allowed = [d for d in reachable if not capabilities.refuses_automatic(d)]
    domains = args.get("domain") or []
    if isinstance(domains, str):
        domains = [domains]
    if domains:
        kept = [d for d in domains if not capabilities.refuses_automatic(d)]
        if not kept:
            return args, _refused_text(f"{name} on {capabilities.spoken(domains[0])}")
        return ({**args, "domain": kept} if kept != domains else args), None
    if not args.get("name"):
        return args, None  # a room or a type without domain is narrowed to plain devices before this step
    sensitive = {d for d in reachable if capabilities.refuses_automatic(d)}
    fits = find_entities(hass, sensitive, args["name"], args.get("area")) if sensitive else []
    if not fits:
        return args, None
    if not find_entities(hass, set(allowed), args["name"], args.get("area")):
        return args, _refused_text(f"{name} on {capabilities.spoken(capabilities.domain_of(fits[0]))}")
    return {**args, "domain": allowed}, None  # the name also fits an ordinary device: those only
