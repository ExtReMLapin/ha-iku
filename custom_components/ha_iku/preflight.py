"""The one check that runs before a tool: an ordered list of named steps, each answering the same way.

Before this module, every new case added a guard somewhere else (the access rules, the redirect
of turn_on away from entrances, the refusal of what cannot be driven, the copied "(also: ...)"
suffix, the timer limits, the scheduling whitelist). Now ``tool_runner.async_execute_tool`` calls
``run`` once, before it dispatches, and a new guard is a new step in ``STEPS``.

A step receives the ``Call`` and answers with a ``Verdict``:

* ``proceed()``: nothing to say, the next step runs;
* ``modify(args, **notes)``: the call goes on with other arguments (and ``notes`` for the dispatcher);
* ``refuse(message, error=...)``: the call stops here and ``message`` is what Claude is told.

The order is part of the design, and tests pin it. From the cheapest and most certain to the
one that disturbs a person:

0. ``known_tool``: a name that is not one of the tools given to Claude is not run at all (the
   access rules and the guards are keyed by those names, so an unknown name would slip past them);
1. ``normalize``: clean the arguments (they are judged and run in their clean form);
2. ``exposure``: an entity the home did not expose to Assist is out of reach, whatever the tool;
3. ``capabilities``: what the capabilities table (and the scheduling whitelist) says cannot be
   done with this kind of device or request, or must be narrowed;
4. ``rejudge``: the access rules are judged on the request as it was asked, and also on the form
   that step 3 narrowed it to and on the devices its name designates; the strictest wins;
5. ``limits``: arguments that are out of range for the tool;
6. ``origin``: a turn that nobody started (a timer that ended, a replayed schedule) never unlocks or opens,
   drives nothing sensitive (``capabilities``), sets no timer and changes no schedule;
7. ``access``: who may (identity provider, ``identified``, ``people``);
8. ``confirmation``: a person present approves (phone notification). The creation of a schedule
   is the exception: it is approved when it is about to be saved, not at the question (``recurrence``).

Rule of the order: everything that needs no one and changes nothing comes first, then who is
asking, and the confirmation is last. So a request that would be refused for its content never
reaches a rights check, and nobody is asked to approve something that would be refused anyway.
When in doubt about the position of a step, the most restrictive position wins.

What is NOT here, on purpose: whatever needs the device the model means. Several lights called
"Lamp" in two rooms is for Claude to settle, so the spoken confirmation of an entrance (lock,
cover, valve), the two-turn confirmation of a schedule or of a heavy model, and the checks of
"which device" stay in their tools. The preflight never chooses a device.

The steps are plain functions of the ``Call`` (they read the home, they change nothing), so each
one is tested alone; ``access`` and ``confirmation`` are coroutines because the identity provider
and the confirmer are.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from homeassistant.core import HomeAssistant, valid_entity_id

from . import turn_origin
from .const import LOGGER
from .find_devices import ACCESS_LIKE, FIND_TOOL

CONTINUE, MODIFY, REFUSE = "continue", "modify", "refuse"

# The step names, in the order they run.
KNOWN_TOOL, NORMALIZE, EXPOSURE, CAPABILITIES, REJUDGE, LIMITS, ORIGIN, ACCESS, CONFIRMATION = (
    "known_tool", "normalize", "exposure", "capabilities", "rejudge", "limits", "origin", "access", "confirmation",
)

# The device list shows "Name (also: alias, alias)". Claude sometimes copies the whole line
# as the name (or as a search), which matches nothing: the suffix is dropped wherever it is
# found, except in the keys that carry free text, which are the user's words, not a device.
_ALIAS_SUFFIX = re.compile(r"\s*\(also:[^)]*(?:\)|$)")
_FREE_TEXT_KEYS = frozenset({"message", "title", "command", "item"})

# A tool that reads like another one is judged by the rules of that one too (and by its own).
# find_devices gives the live state of the devices exactly as get_state does.
RULES_OF: dict[str, str] = {FIND_TOOL: ACCESS_LIKE}


@dataclass(frozen=True)
class Verdict:
    """What a step says about the call."""

    kind: str
    args: dict[str, Any] | None = None  # MODIFY: the arguments the call goes on with
    message: str = ""  # REFUSE: what Claude is told
    # REFUSE: True = a denial, returned as is and flagged as an error. False = a "cannot be done"
    # sentence that goes through the usual reporting (counted as a failed attempt, stamped).
    error: bool = False
    notes: dict[str, Any] = field(default_factory=dict)  # MODIFY: data for the dispatcher


PROCEED = Verdict(CONTINUE)


def proceed() -> Verdict:
    return PROCEED


def modify(args: dict[str, Any], **notes: Any) -> Verdict:
    return Verdict(MODIFY, args=args, notes=notes)


def refuse(message: str, error: bool = False) -> Verdict:
    return Verdict(REFUSE, message=message, error=error)


@dataclass
class Call:
    """One tool call that Claude asked for, as the steps see it."""

    hass: HomeAssistant
    name: str  # the name Claude sees (``turn_on``), the one the access rules use
    short: str  # the Home Assistant name without its prefix (``HassTurnOn``); ``name`` for our own tools
    args: dict[str, Any]
    llm_context: Any = None
    turn_id: str | None = None
    on_behalf_of: str | None = None
    # The arguments once normalised, before any step narrows them: what the rights are judged on.
    # Narrowing only removes targets, so judging the request is never less strict.
    request: dict[str, Any] | None = None
    notes: dict[str, Any] = field(default_factory=dict)
    # Tool -> the form of the request its access rule is judged on, when that is not the request (``rejudge``).
    rejudged: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Who started the turn: a person ("human") or the home itself ("automatic"), see ``turn_origin``.
    origin: str = "human"
    # The tools Claude was given: name it sees -> Home Assistant name (``voice_tools.build_tools``).
    tool_names: dict[str, str] | None = None
    # The key of a typed turn (it has no ``turn_id``): tells one typed turn from the next in ``access``.
    turn_key: str | None = None

    @property
    def judged(self) -> dict[str, Any]:
        return self.args if self.request is None else self.request

    def judged_for(self, tool: str) -> dict[str, Any]:
        """The arguments the rules of ``tool`` are judged on: the request, or the form ``rejudge`` found stricter."""
        return self.rejudged.get(tool, self.judged)


@dataclass(frozen=True)
class Outcome:
    """The result of the pipeline: either the arguments to run with, or a refusal."""

    args: dict[str, Any]
    refusal: str | None = None
    error: bool = False
    notes: dict[str, Any] = field(default_factory=dict)
    passed: tuple[str, ...] = ()  # the steps that ran, in order (the last one refused, if any)


# ------------------------------------------------------------------------------------ steps


def known_names(hass: HomeAssistant, tool_names: dict[str, str] | None) -> set[str]:
    """The tools that exist for Claude: the ones Home Assistant gave, ours, and the identity provider's."""
    from . import identity, satellite_ctx
    from .const import OPT_RELISTEN
    from .voice_tools import OWN_TOOLS

    known = {*(tool_names or ()), *OWN_TOOLS, *(spec["name"] for spec in identity.provider_specs(hass))}
    if satellite_ctx.option(hass, OPT_RELISTEN):  # listen_again is declared to Claude only when this option is on
        known.add(satellite_ctx.LISTEN_TOOL)
    return known


def unknown_tool_text(name: Any, known: set[str]) -> str:
    """What Claude is told when it calls a tool it was not given (the voice path answers with it too)."""
    from .access import ONLY_THIS_REQUEST

    shown = str(name)[:60]
    return (
        f"Not done: there is no tool called \"{shown}\". Use only these tools: "
        f"{', '.join(sorted(known)[:60])}. {ONLY_THIS_REQUEST}"
    )


def check_known_tool(call: Call) -> Verdict:
    """A tool that was not declared is not run: the rules and the guards are keyed by the declared names.

    Without this, a name that Claude was never given (the Home Assistant name of a tool, or a tool
    of Home Assistant that is not offered) would reach Home Assistant's full tool list, with the
    access rules written for ``turn_on`` or ``cover`` not applying to it. The runner gets the
    names from the same list that was sent to claude.ai, so nothing declared is ever refused.
    """
    known = known_names(call.hass, call.tool_names)
    return PROCEED if call.name in known else refuse(unknown_tool_text(call.name, known), error=True)


def _clean_value(value: Any, key: str | None = None) -> Any:
    """``value`` without the "(also: ...)" suffix, in any string and in any string of a list or dict."""
    if isinstance(value, str):
        if key in _FREE_TEXT_KEYS:
            return value
        return _ALIAS_SUFFIX.sub("", value).strip() or value
    if isinstance(value, (list, tuple)):
        return [_clean_value(item, key) for item in value]
    if isinstance(value, dict):
        return {k: _clean_value(item, k) for k, item in value.items()}
    return value


def normalize(call: Call) -> Verdict:
    """Arguments in their clean form, for every tool (the access rules see the clean form too)."""
    fixed = {key: _clean_value(value, key) for key, value in call.args.items()}
    return modify(fixed) if fixed != call.args else PROCEED


# What ``reach`` answers when an entity id cannot be used.
UNKNOWN, HIDDEN = "unknown", "hidden"


def _exists(hass: HomeAssistant, entity_id: str) -> bool:
    """An entity that has a state or a registry entry (a disabled one has no state)."""
    from homeassistant.helpers import entity_registry as er

    return hass.states.get(entity_id) is not None or er.async_get(hass).async_get(entity_id) is not None


def _domain_exists(hass: HomeAssistant, domain: str) -> bool:
    """The domain of an entity id that Home Assistant really has (an integration loaded, or entities)."""
    return bool(hass.states.async_all(domain)) or domain in hass.config.components


def _should_expose(hass: HomeAssistant, entity_id: str) -> bool:
    """Exposed to Assist? ``async_get_should_expose`` only reads: ``async_should_expose`` stores a
    default for an id it has never seen, so a made-up id would be written into core.exposed_entities."""
    from homeassistant.components.homeassistant.const import DATA_EXPOSED_ENTITIES

    manager = hass.data.get(DATA_EXPOSED_ENTITIES)
    # Without the manager nothing can be said to be exposed: the restrictive answer.
    return bool(manager is not None and manager.async_get_should_expose("conversation", entity_id))


def reach(hass: HomeAssistant, entity_id: str) -> str | None:
    """Why this entity id may not be used (``HIDDEN`` or ``UNKNOWN``), or None when it may.

    Only an id of the home is judged. A text that merely looks like one ("21.5", "lemonde.fr") has
    no entity and no domain of Home Assistant behind it: it is not an entity id and is left alone.
    An id of a domain the home has, with no such entity, is a guess: ``UNKNOWN``, not ``HIDDEN``.
    """
    if _exists(hass, entity_id):
        return None if _should_expose(hass, entity_id) else HIDDEN
    return UNKNOWN if _domain_exists(hass, entity_id.split(".", 1)[0]) else None


def _entity_ids(value: Any, key: str | None = None) -> Iterator[str]:
    """Every string that looks like an entity id, in any argument (at any depth of lists and dicts).

    Not in the keys that carry free text (``_FREE_TEXT_KEYS``): a message or an item is the user's
    words, whatever it looks like, and ``normalize`` leaves it alone for the same reason.
    """
    if isinstance(value, str):
        if key not in _FREE_TEXT_KEYS and valid_entity_id(value):
            yield value
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _entity_ids(item, key)
    elif isinstance(value, dict):
        for k, item in value.items():
            yield from _entity_ids(item, k)


def exposure(call: Call) -> Verdict:
    """An entity of the home that is not exposed to Assist is out of reach, for every tool.

    Arguments are found by their shape (an entity id), not by the name of the argument, so a
    tool that gets an id argument tomorrow is covered; then ``reach`` keeps only the ids that
    belong to the home. Names (``name``, ``area``) are matched by the tools among exposed
    devices only; they cannot be judged here without picking a device.
    """
    from .access import ONLY_THIS_REQUEST

    # NEEDS HARDWARE TEST: with the real claude.ai, a hidden id and a made-up id give the same answer and
    # Claude then asks the user for the name of a device instead of trying other ids; a notification whose
    # text is an entity id is sent.
    for key, value in call.args.items():
        for entity_id in _entity_ids(value, key):
            # One sentence for an id that is hidden and for one that does not exist: this step runs
            # before the rights, so two sentences would tell an unidentified voice which ids exist.
            if reach(call.hass, entity_id):  # HIDDEN or UNKNOWN
                return refuse(
                    f"Not done: {entity_id} is not available to the assistant. Entity ids are not something the "
                    f"user says: use the name of the device as in the device list, or find_devices. {ONLY_THIS_REQUEST}",
                    error=True,
                )
    return PROCEED


def check_capabilities(call: Call) -> Verdict:
    """What the capabilities table says about this request, and the scheduling whitelist.

    A turn_on / turn_off never reaches an entrance (lock, cover, valve), an alarm or a reading, and
    a room-wide one is narrowed to the plain devices (``voice_tools.guard_generic_call``, built on
    ``capabilities.py``). A schedule may only replay what ``recurrence.ACTIONS`` allows.
    """
    from . import recurrence
    from .voice_tools import guard_generic_call

    if call.name == recurrence.SCHEDULES_TOOL:
        # list and cancel have nothing to whitelist; create is judged on what it would replay.
        refused = recurrence.refuse_what(str(call.args.get("what") or "").strip()) if call.args.get("action") == "create" else None
        return refuse(refused) if refused else PROCEED
    args, refused = guard_generic_call(call.hass, call.short, call.args)
    if refused:
        return refuse(refused)
    return modify(args) if args != call.args else PROCEED


def _judged_tools(call: Call) -> tuple[str, ...]:
    """The tools whose access rules judge this call: its own, and the one it reads like (``RULES_OF``)."""
    return (call.name, *([RULES_OF[call.name]] if call.name in RULES_OF else []))


def rejudge(call: Call) -> Verdict:
    """Judge the rules again on what the call became: narrowed by the capabilities, or seen through its devices.

    The access step judges ``call.request``, the call as it was asked. Narrowing only removes targets,
    except when it fills in what was left out (an empty ``domain`` became every plain domain), and a
    name can be an alias of the device a rule is written for. For each tool, a rule that applies to
    one of those forms and not to the request is judged on that form instead (``access.rejudged_args``).
    """
    from . import access

    for tool in _judged_tools(call):
        try:
            form = access.rejudged_args(call.hass, tool, call.judged, call.args)
        except Exception:  # noqa: BLE001 - an extra judgement: the access step judges the request itself and fails closed
            LOGGER.debug("Could not judge the rules of %s again", tool, exc_info=True)
            continue
        if form is not None:
            call.rejudged[tool] = form
    return PROCEED


def check_limits(call: Call) -> Verdict:
    """Arguments out of range for the tool. Only the delayed command has any today.

    ``at`` (a time of day) becomes a delay, and the plan is handed to the dispatcher in
    ``notes["timer_plan"]`` to word the answer. Both delay and time, a time that cannot be read,
    or no duration at all, are refused.
    """
    if call.short != "schedule_command":
        return PROCEED
    from . import timer_extras, timers

    args, plan, bad_time = timer_extras.with_absolute_time(call.hass, call.args)
    if bad_time:
        return refuse(bad_time, error=True)
    if not timers.total_seconds(args):
        return refuse("Not done: give a duration (hours, minutes or seconds) or a time of day (at).", error=True)
    if too_many := timers.check_new(call.hass, args):  # timers alive, length of the instruction
        return refuse(too_many, error=True)
    return modify(args, timer_plan=plan)


def check_origin(call: Call) -> Verdict:
    """A turn that no person started (a timer that ended, a replayed schedule) never opens anything.

    Nobody is there to say yes, whatever Claude was told to do and by what it read. The judgement
    reads the arguments, not the words of the instruction (``turn_origin.refuse_opening``). Nor does
    such a turn drive what the capabilities table marks as sensitive, set a timer or change a
    schedule (``turn_origin.restrict_automatic``): a call that also reaches ordinary devices goes on
    with those only, and the sweep of a wake-up never reaches what a person has to ask for (plugs...).
    """
    if call.origin != turn_origin.AUTOMATIC:
        return PROCEED
    refused = turn_origin.refuse_opening(call.name, call.args)
    if refused:
        return refuse(refused, error=True)
    from . import access

    # A schedule the user asked for, and was read back, keeps what she asked (plugs...); a wake-up never does.
    scheduled = access._origin(call.turn_id, call.on_behalf_of) == "scheduled"
    args, refused = turn_origin.restrict_automatic(
        call.hass, call.name, call.short, call.args, call.tool_names, scheduled=scheduled
    )
    if refused:
        return refuse(refused, error=True)
    return modify(args) if args != call.args else PROCEED


async def _ask(call: Call, phase: str) -> Verdict:
    """Ask ``access.async_check`` about the tool, then about the tool whose rules it shares (``RULES_OF``)."""
    from . import access

    reset = access.TURN_ORIGIN.set(call.origin)  # only words the question to the person (a timer is not a typed text)
    try:
        for tool in _judged_tools(call):
            refusal = await access.async_check(
                call.hass, tool, call.judged_for(tool), call.llm_context, call.turn_id, call.on_behalf_of, phase=phase,
                turn_key=call.turn_key,
            )
            if refusal:
                return refuse(refusal, error=True)
    finally:
        access.TURN_ORIGIN.reset(reset)
    return PROCEED


async def check_access(call: Call) -> Verdict:
    """Who may: the identity provider and the ``identified`` / ``people`` rules (``access.py``)."""
    from . import access

    return await _ask(call, access.WHO)


async def check_confirmation(call: Call) -> Verdict:
    """A person present approves (the ``confirmed`` rules): the last gate, the only one that disturbs someone.

    Not for the creation of a schedule: its first call only reads the schedule back and saves nothing,
    so it must not ring a phone. ``recurrence`` asks when the user's yes arrives and it is about to save.
    """
    from . import access, recurrence

    if call.name == recurrence.SCHEDULES_TOOL and call.args.get("action") == "create":
        return PROCEED
    return await _ask(call, access.APPROVAL)


@dataclass(frozen=True)
class Step:
    name: str
    check: Callable[[Call], Verdict | Awaitable[Verdict]]


STEPS: tuple[Step, ...] = (
    Step(KNOWN_TOOL, check_known_tool),
    Step(NORMALIZE, normalize),
    Step(EXPOSURE, exposure),
    Step(CAPABILITIES, check_capabilities),
    Step(REJUDGE, rejudge),
    Step(LIMITS, check_limits),
    Step(ORIGIN, check_origin),
    Step(ACCESS, check_access),
    Step(CONFIRMATION, check_confirmation),
)


async def run(call: Call, steps: tuple[Step, ...] | None = None) -> Outcome:
    """Run the steps in order. The first refusal stops everything; a modification feeds the next steps."""
    passed: list[str] = []
    for step in STEPS if steps is None else steps:
        verdict = step.check(call)
        if inspect.isawaitable(verdict):
            verdict = await verdict
        passed.append(step.name)
        if verdict.kind == REFUSE:
            return Outcome(call.args, verdict.message, verdict.error, call.notes, tuple(passed))
        if verdict.kind == MODIFY:
            call.args = verdict.args if verdict.args is not None else call.args
            call.notes.update(verdict.notes)
        if step.name == NORMALIZE:
            call.request = call.args
    return Outcome(call.args, None, False, call.notes, tuple(passed))
