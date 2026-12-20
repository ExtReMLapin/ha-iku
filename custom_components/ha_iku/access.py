"""Who may use which tool: a rule check that does nothing until it is given rules and a source of identity.

Nothing here identifies anybody. The plugin only asks two things of the rest of Home Assistant:

* an *identity provider* (see ``identity.py``): says who is speaking (a name) or nobody, and may
  decide the rights of its people itself. A speaker recognition project, a fingerprint reader,
  a per-satellite table... anything can be one.
* a *confirmer*: a function that asks a person who is physically present to approve an action
  (a phone notification with a button, a button on the satellite) and says yes or no.

With neither, and with no rules, every tool works as before. See ``docs/ACCESS_LEVELS.md``.

Rules live in ``claude_access.yaml`` in the Home Assistant configuration folder::

    tools:
      lock:          {when: {action: unlock}, level: confirmed}
      cover:         {when: {action: open},   level: confirmed}
      turn_off_everything: {people: [Bob, Alice]}
      manage_timers: {level: identified}

Levels: ``everyone`` (default), ``identified`` (a known person speaks), ``confirmed`` (a person
present approves, whoever speaks). ``people`` limits a tool to those names, case-insensitively.

It fails closed. A level that is not known counts as ``confirmed``; ``identified`` or ``people``
without an identity provider, and ``confirmed`` without a confirmer, refuse ("no way to approve
this right now"). A ``when`` clause is compared the way the tools compare names (``textnorm``:
no case, accents, punctuation or small words), a list argument matches on any element, and an
argument the request leaves out (or gives empty) matches. A room is compared by the room it is, not by
its spelling: a name or an alias of the area registry, compared by id. A tool name written with other
capitals (``Lock:``) is the same tool. A rule is judged on the request, then on the request once
narrowed, in its canonical form (a cover moved by ``position`` opens or closes) and on the devices its
name designates (``rejudged_args``, run by the preflight): the strictest wins. A file that cannot be read keeps the last valid rules (one
notification says so); with none to keep, only the read-only tools run, and what locks or closes.
A rule that is wrong (a tool that does not exist, a ``when`` that is empty or not text) is reported
in a notification, and applies without its condition.
"""

from __future__ import annotations

import contextvars
import os
from collections.abc import Awaitable, Callable
from typing import Any

import yaml

from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar

from . import identity, textnorm
from .const import DOMAIN, LOGGER
from .tool_order import READ_ONLY_TOOLS
from .turn_origin import AUTOMATIC

DATA_ACCESS = f"{DOMAIN}_access"
RULES_FILE = "claude_access.yaml"

LEVELS = ("everyone", "identified", "confirmed")

# True = approved. False, or a sentence that says why (refused, no answer...), = not approved.
Confirmer = Callable[[str, dict[str, Any], Any], Awaitable["bool | str"]]

# A refusal is about one request and one voice. Without this line the model remembers the refusal
# and refuses again when someone else speaks, without even calling the tool (seen in tests).
ONLY_THIS_REQUEST = (
    "This refusal is only for this request and this voice: if anyone asks again later, call the "
    "tool again, the speaker may be someone else. Do not refuse by yourself from memory."
)


# Where a request that reaches the confirmer comes from: "voice", "text" (typed by a person), "timer"
# (a timer that ended woke Claude up: nobody spoke or typed) or "scheduled" (a stored schedule runs
# it). ``async_check`` sets it around the call to the confirmer, so the question shown to the person
# can say it (see phone_confirm.py), together with the turn it belongs to (``None`` when not known).
ORIGIN: contextvars.ContextVar[str] = contextvars.ContextVar("access_origin", default="voice")
TURN: contextvars.ContextVar[str | None] = contextvars.ContextVar("access_turn", default=None)
# The origin of the turn that makes the call (``turn_origin``: "human" or "automatic"), set by the preflight.
TURN_ORIGIN: contextvars.ContextVar[str | None] = contextvars.ContextVar("access_turn_origin", default=None)

# What every refusal because of the rules file says (the scheduler recognises it: that is not the
# fault of the schedule, see ``recurrence.Scheduler._execute``).
RULES_DOWN = "the access rules file cannot be read"

# One notification, replaced and not repeated, while the rules file cannot be read.
NOTIFICATION_ID = f"{DOMAIN}_access_rules"
RULES_TEXTS = {
    "en": (
        "Claude: access rules not applied",
        "{file} cannot be read ({error}). {effect}",
        "The last valid rules stay in force.",
        "Until it is repaired, Claude may only read and lock or close: nothing else that changes the home is allowed.",
    ),
    "fr": (
        "Claude : règles d'accès non appliquées",
        "{file} est illisible ({error}). {effect}",
        "Les dernières règles valides restent en vigueur.",
        "Tant qu'il n'est pas réparé, Claude peut seulement lire, verrouiller ou fermer : rien d'autre de ce qui modifie la maison n'est autorisé.",
    ),
}

# One notification, replaced and not repeated, about the rules that are wrong in a file that can be read.
WARNING_ID = f"{DOMAIN}_access_rules_warning"
WARNING_TEXTS = {
    "en": (
        "Claude: access rules to correct",
        "{file} has rules that cannot work as written: {problems}. A rule with a wrong condition applies "
        "to every request of its tool; a tool name that does not exist is ignored.",
    ),
    "fr": (
        "Claude : règles d'accès à corriger",
        "{file} contient des règles qui ne peuvent pas fonctionner telles qu'écrites : {problems}. Une règle "
        "dont la condition est fausse s'applique à toutes les demandes de son outil ; un nom d'outil qui "
        "n'existe pas est ignoré.",
    ),
}


def _state(hass: HomeAssistant) -> dict[str, Any]:
    return hass.data.setdefault(
        DATA_ACCESS, {"confirm": None, "rules": None, "mtime": None, "good": False, "blocked": None, "told": False, "warned": False}
    )


def async_register_confirmer(hass: HomeAssistant, confirmer: Confirmer) -> Callable[[], None]:
    """``confirmer(tool, args, llm_context)`` returns True when a person present approved."""
    state = _state(hass)
    state["confirm"] = confirmer
    return lambda: state.update(confirm=None) if state["confirm"] is confirmer else None


def _tell_rules_error(hass: HomeAssistant, error: str | None, blocked: bool = False) -> None:
    """The one notification about the rules file: created when it breaks, dismissed when it is fixed."""
    from homeassistant.components import persistent_notification

    state = _state(hass)
    try:
        if error is None:
            if state["told"]:
                persistent_notification.async_dismiss(hass, NOTIFICATION_ID)
            state["told"] = False
            return
        state["told"] = True
        title, message, kept, closed = RULES_TEXTS.get(hass.config.language.split("-")[0], RULES_TEXTS["en"])
        persistent_notification.async_create(
            hass, message.format(file=RULES_FILE, error=error, effect=closed if blocked else kept),
            title=title, notification_id=NOTIFICATION_ID,
        )
    except Exception:  # noqa: BLE001 - the notice is a courtesy, the refusal does not depend on it
        LOGGER.debug("Could not tell about the state of %s", RULES_FILE, exc_info=True)


def _tell_rules_warning(hass: HomeAssistant, problems: list[str]) -> None:
    """The one notification about rules that are wrong in a readable file: created, replaced, dismissed when none is left."""
    from homeassistant.components import persistent_notification

    state = _state(hass)
    try:
        if not problems:
            if state["warned"]:
                persistent_notification.async_dismiss(hass, WARNING_ID)
            state["warned"] = False
            return
        state["warned"] = True
        title, message = WARNING_TEXTS.get(hass.config.language.split("-")[0], WARNING_TEXTS["en"])
        persistent_notification.async_create(
            hass, message.format(file=RULES_FILE, problems="; ".join(problems)[:600]),
            title=title, notification_id=WARNING_ID,
        )
    except Exception:  # noqa: BLE001 - the notice is a courtesy, the rules apply anyway
        LOGGER.debug("Could not tell about the rules of %s", RULES_FILE, exc_info=True)


def known_tool_names() -> set[str]:
    """The names a rule may be written for: every tool Claude can be given (``voice_tools``, the identity provider, the option)."""
    from . import satellite_ctx
    from .voice_tools import ALLOWED_TOOLS, OWN_TOOLS, TOOL_NAMES, short_name

    shown = {TOOL_NAMES.get(short_name(name), (short_name(name), None))[0] for name in ALLOWED_TOOLS}
    own = {identity.WHO_TOOL, identity.PEOPLE_TOOL, identity.PERMISSIONS_TOOL, satellite_ctx.LISTEN_TOOL}
    return shown | set(OWN_TOOLS) | set(READ_ONLY_TOOLS) | own


def _texts(value: Any) -> list[str] | None:
    """A text, or a list of texts, as a list of non-blank texts; None when it is anything else (empty, a number, a boolean...)."""
    items = value if isinstance(value, (list, tuple)) else [value]
    if not items or not all(isinstance(item, str) and item.strip() for item in items):
        return None
    return list(items)


def _checked(rules: dict[Any, Any]) -> tuple[dict[Any, Any], list[str]]:
    """The rules with the wrong conditions taken out (that rule then applies to every request), and what is wrong.

    Wrong: a tool that Claude is never given, and a ``when`` that is not a mapping of keys to texts or
    lists of texts (an empty value, ``on`` read as a boolean, a number). Nothing is dropped but the
    condition, so a rule never gets weaker than the user wrote it.
    """
    known, problems, kept = {name.casefold() for name in known_tool_names()}, [], {}
    for tool, rule in rules.items():
        if not isinstance(tool, str) or (tool.casefold() not in known and not tool.casefold().startswith("script__")):
            problems.append(f"{str(tool)[:40]!r} is not a tool")
        when = rule.get("when") if isinstance(rule, dict) else None
        if isinstance(rule, dict) and "when" in rule and not (
            isinstance(when, dict) and when and all(isinstance(key, str) and _texts(value) for key, value in when.items())
        ):
            problems.append(f"{tool}: 'when' must give texts (quote yes, no, on, off)")
            rule = {key: value for key, value in rule.items() if key != "when"}
        kept[tool] = rule
    return kept, problems


def _load_rules(hass: HomeAssistant) -> dict[str, Any]:
    """The rules, read again when the file changes. Fails closed.

    A file that cannot be read keeps the last valid rules (the result is cached for that
    modification time, so the notice is made once). With no valid rules to keep, ``_blocked`` says
    so and ``async_check`` refuses whatever may change the home.
    """
    state = _state(hass)
    path = os.fspath(hass.config.path(RULES_FILE))  # a text, whatever a fake configuration hands over
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        # No file means no rules, which is the documented default; removing the file is deliberate.
        _tell_rules_error(hass, None)
        _tell_rules_warning(hass, [])
        state.update(rules={}, mtime=None, good=False, blocked=None)
        return state["rules"]
    if state["rules"] is not None and state["mtime"] == mtime:
        return state["rules"]
    try:
        with open(path, encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
        if not isinstance(data, dict):
            raise ValueError("the file must be a mapping with a 'tools' key")
        rules = data.get("tools") or {}
        if not isinstance(rules, dict):
            raise ValueError("'tools' must be a mapping")
    except (OSError, ValueError, yaml.YAMLError) as err:
        reason = (str(err).strip().splitlines() or [type(err).__name__])[0][:200]
        LOGGER.warning("%s cannot be read: %s", RULES_FILE, reason)
        keep = state["good"]
        state.update(rules=state["rules"] if keep else {}, mtime=mtime, blocked=None if keep else reason)
        _tell_rules_error(hass, reason, blocked=not keep)
        return state["rules"]
    _tell_rules_error(hass, None)
    rules, problems = _checked(rules)
    for problem in problems:
        LOGGER.warning("%s: %s", RULES_FILE, problem)
    _tell_rules_warning(hass, problems)
    state.update(rules=rules, mtime=mtime, good=True, blocked=None)
    return rules


def _blocked(hass: HomeAssistant) -> str | None:
    """Why the rules are unknown (file unreadable, nothing valid before), else None. Call after ``_load_rules``."""
    return _state(hass).get("blocked")


def _norm(value: Any) -> str:
    return str(value).strip().casefold()


def _given(value: Any) -> list[str]:
    """What a request gave for one argument, as texts. Nothing, ``None``, ``""``, ``[]`` and ``{}`` are no argument."""
    items = list(value.values()) if isinstance(value, dict) else value if isinstance(value, (list, tuple, set, frozenset)) else [value]
    return [str(item) for item in items if item is not None and str(item).strip()]


def _area_ids(hass: HomeAssistant, text: str) -> set[str]:
    """The ids of the rooms that a text names: by name or by alias, compared like the other names (``textnorm``).

    NEEDS HARDWARE TEST: with a real area registry, a room that has an alias and a rule ``when: {area: <name>}``
    on lock: ``lock(unlock, area=<alias>)`` rings the phone, and so does ``turn_off(domain=[switch], area=<alias>)``
    under a rule on turn_off. (The bench's fake Home Assistant does not resolve a room alias for turn_off: check
    that the real one reaches the same room.)
    """
    try:
        return {
            area.id for area in ar.async_get(hass).async_list_areas()
            if any(textnorm.same_name(text, name) for name in (area.name, *area.aliases) if isinstance(name, str))
        }
    except Exception:  # noqa: BLE001 - an extra way to compare: without it the texts are compared, as before
        LOGGER.debug("Could not resolve the room %r to judge a rule", text, exc_info=True)
        return set()


def _same_room(hass: HomeAssistant, given: list[str], options: list[str]) -> bool:
    """Do one of the rooms given and one of the rooms the rule names have the same id?"""
    wanted = {room for option in options for room in _area_ids(hass, option)}
    return bool(wanted) and any(_area_ids(hass, one) & wanted for one in given)


def _applies(rule: dict[str, Any], args: dict[str, Any], hass: HomeAssistant | None = None) -> bool:
    """Does the ``when`` clause match this request? Doubt means yes (fail closed).

    Texts are compared the way the tools find a device by its name (``textnorm.same_name``: no case,
    accents, punctuation or small words, a shorter name matches a longer one). An argument that is a
    list matches when any element does, a ``when`` value that is a list when any option does. An
    argument the request does not give (or gives empty: ``[]`` is a way of not giving it) matches
    too: the tool then decides it (a room-wide ``turn_off`` reaches every domain), so the rule cannot
    be shown not to apply. A ``when`` that is not a mapping, or a value of it that is not text, applies.
    With ``hass``, a room is also compared by its id in the area registry (an alias of the room is the
    room), on both sides: a rule written for the room holds for its aliases, and the other way round.
    """
    when = rule.get("when")
    if not when:
        return True
    if not isinstance(when, dict):
        return True
    for key, wanted in when.items():
        given, options = _given(args.get(key)), _texts(wanted)
        if not given or options is None:
            continue
        if any(textnorm.same_name(one, option) for one in given for option in options):
            continue
        if key == "area" and hass is not None and _same_room(hass, given, options):
            continue
        return False
    return True


MAX_RESOLVED = 30  # the devices a name is resolved to when a rule is judged on them


def _resolved_forms(hass: HomeAssistant, rule: dict[str, Any], args: dict[str, Any]) -> list[dict[str, Any]]:
    """The request as the devices its name designates would see it: one form per device and per name it answers to.

    A device can be reached by an alias, or by a name that is only part of its name, and a rule written
    for its name must hold for those too. Only judging: nothing here chooses a device for the tool.

    NEEDS HARDWARE TEST: with a real entity registry, a rule ``when: {name: <the name of a lock>}`` and a
    request by one of its aliases (or by a part of its name): the phone is asked, with the entity id shown.
    """
    when, name = rule.get("when"), args.get("name")
    if not isinstance(when, dict) or not ({"name", "entity_id"} & set(when)) or not isinstance(name, str) or not name.strip():
        return []
    try:
        from .voice_tools import _names_of, find_entities, match_names

        domains = set(_given(args.get("domain"))) or {state.entity_id.split(".")[0] for state in hass.states.async_all()}
        area = args.get("area") if isinstance(args.get("area"), str) else None
        forms = []
        for entity_id in find_entities(hass, domains, name, area)[:MAX_RESOLVED]:
            for label in dict.fromkeys([*match_names(hass, entity_id), *_names_of(hass, entity_id)]):
                forms.append({**args, "name": label, "entity_id": entity_id})
        return forms
    except Exception:  # noqa: BLE001 - an extra way to judge: without it the request is judged as it is
        LOGGER.debug("Could not resolve %r to judge a rule", name, exc_info=True)
        return []


def _rule_for(rules: dict[str, Any], tool: str, warn: bool = True) -> dict[str, Any] | None:
    """The rule of a tool; one that is empty or not a mapping is the strictest, ``confirmed``. None when there is none.

    The name of the tool is compared without case (``Lock:`` is the rule of ``lock``). Two rules that
    differ only by their capitals are both read, and the strictest level is kept.
    """
    found = [rules[key] for key in rules if isinstance(key, str) and key.casefold() == tool.casefold()]
    if not found:
        return None
    ruled = []
    for rule in found:
        if not isinstance(rule, dict):
            if warn:
                LOGGER.warning("The rule for %s in %s is not a mapping: treated as 'confirmed'", tool, RULES_FILE)
            rule = {"level": "confirmed"}
        ruled.append(rule)
    return max(ruled, key=lambda rule: LEVELS.index(_level(tool, rule)))


def rejudged_args(
    hass: HomeAssistant, tool: str, request: dict[str, Any], narrowed: dict[str, Any]
) -> dict[str, Any] | None:
    """The form of a request that the rule of ``tool`` must be judged on, when it is not the request itself.

    The preflight judges the request as it was asked. Two other forms may be a target of the rule that
    the request is not: the request once the capabilities step has narrowed it (an empty ``domain``
    became every plain domain), the canonical form of the request (a cover moved to a ``position``
    above 0 opens, to 0 closes: ``voice_tools.canonical_request``), and the request seen through the
    devices its name designates. The strictest wins: the first form the rule applies to, or None (the
    request, as it is). A room is compared by id in all of them (``_applies``).
    """
    from .voice_tools import canonical_request

    rule = _rule_for(_load_rules(hass), tool, warn=False)
    if rule is None or _applies(rule, request, hass):
        return None
    canonical = canonical_request(tool, narrowed)
    for form in (narrowed, canonical):
        if form != request and _applies(rule, form, hass):
            return form
    return next((form for form in _resolved_forms(hass, rule, canonical) if _applies(rule, form, hass)), None)


def _safe_direction(tool: str, args: dict[str, Any]) -> bool:
    """Is this a lock or a close, which an automatic turn may do too (``turn_origin.refuse_opening``)?

    It lowers no guard, so a rules file that cannot be read does not stop it: the house must still lock
    in the evening.

    NEEDS HARDWARE TEST: break claude_access.yaml, restart Home Assistant, and let a schedule "lock the door at
    22:00" run: the door locks, the schedule stays enabled, and "unlock" by voice says the file cannot be read.
    """
    from . import capabilities, recurrence

    entrances = {
        name for name, domains in capabilities.tool_domains().items()
        if any(capabilities.get(domain).access for domain in domains)
    }
    safe = {fixed.get("action") for name, fixed in recurrence.ACTIONS.values() if name in entrances}
    action = args.get("action")
    return tool in entrances and action in safe and action not in recurrence.NEVER


def _level(tool: str, rule: dict[str, Any]) -> str:
    """The level of a rule; one that is not known counts as ``confirmed``, the strictest."""
    level = _norm(rule.get("level", "everyone"))
    if level in LEVELS:
        return level
    LOGGER.warning("Unknown access level %r for %s: treated as 'confirmed'", rule.get("level"), tool)
    return "confirmed"


def _people(rule: dict[str, Any]) -> list[str]:
    value = rule.get("people") or []
    return [_norm(p) for p in ([value] if isinstance(value, str) else value if isinstance(value, (list, tuple, set)) else [value])]


def _origin(turn_id: str | None, on_behalf_of: str | None) -> str:
    """Where the request comes from, from the turn (``turn_origin``) and the way it runs: voice, text, timer, scheduled."""
    from .voice_tools import ACCESS_SOURCE

    source = ACCESS_SOURCE.get()
    if on_behalf_of or source == "recurrence":
        return "scheduled"
    if TURN_ORIGIN.get() == AUTOMATIC:  # nobody spoke or typed: a timer that ended woke Claude up
        return "timer"
    return "voice" if source == "voice" and turn_id else "text"


# The two halves of ``async_check``, which ``preflight.py`` runs as two steps: first who may
# (identity provider, ``identified`` and ``people``), then whether a person present approves
# (``confirmed``). The approval is the last gate on purpose: nobody is asked to approve what
# would be refused anyway.
WHO, APPROVAL, BOTH = "who", "approval", "both"


async def async_check(
    hass: HomeAssistant,
    tool: str,
    args: dict[str, Any],
    llm_context: Any,
    turn_id: str | None = None,
    on_behalf_of: str | None = None,
    phase: str = BOTH,
    turn_key: str | None = None,
) -> str | None:
    """None when the tool may run, else the text Claude is told (the reason, never the rules).

    ``on_behalf_of`` is for a scheduled action, which runs with nobody speaking: the person who
    created it stands in for the voice, and is checked again each time (so rights can be taken away).
    ``phase`` runs one half only (``WHO`` or ``APPROVAL``); the default is both, in that order.
    ``turn_key`` is the key of a typed turn, which has no ``turn_id``: with it the refusal that sticks
    (``phone_confirm``) belongs to that turn alone, as it does for a voice turn.
    """
    prov = identity.provider(hass)
    if phase != APPROVAL and prov is not None and hasattr(prov, "async_authorize"):
        # The provider owns the rights of its people and says why it refuses.
        who = on_behalf_of or await identity.async_speaker(hass, turn_id, llm_context)
        try:
            reason = await prov.async_authorize(tool, args, who, llm_context)
        except Exception:  # noqa: BLE001 - an authorizer that fails must not open the door
            LOGGER.warning("The identity provider failed to authorize %s", tool, exc_info=True)
            reason = "the permission check failed."
        if reason:
            return f"Not done: {reason} Tell the user plainly in your own words, do not insist. {ONLY_THIS_REQUEST}"

    rules = _load_rules(hass)
    if phase != APPROVAL and tool not in READ_ONLY_TOOLS and (why := _blocked(hass)) and not _safe_direction(tool, args):
        # No valid rules to keep: what changes the home waits for the file to be repaired, except
        # what locks or closes (it makes the home safer, and the evening schedule must still run).
        LOGGER.debug("%s refused: %s cannot be read (%s)", tool, RULES_FILE, why)
        return (
            f"Not done: {RULES_DOWN}, so nothing that changes the home is allowed "
            f"until it is repaired. Tell the user plainly, do not insist. {ONLY_THIS_REQUEST}"
        )
    rule = _rule_for(rules, tool)  # an empty or malformed rule is the strictest meaning
    if rule is None:
        return None
    if not _applies(rule, args, hass):
        return None
    state = _state(hass)
    level = _level(tool, rule)
    people = _people(rule)

    if phase != APPROVAL and (level == "identified" or people):
        if prov is None:
            LOGGER.warning("%s needs an identified speaker but no identity provider is registered", tool)
            return (
                "Not done: nobody can be identified right now, so this is not allowed by voice. "
                "Say so briefly; do not insist. " + ONLY_THIS_REQUEST
            )
        who = on_behalf_of or await identity.async_identify(hass, turn_id, llm_context)
        if who is identity.LATE:
            return (
                "Not done: the voice could not be identified in time. Ask the user to say it "
                "again; do not guess who it is."
            )
        if who is None:
            return (
                "Not done: the speaker's voice is not recognised, so this is not allowed by voice. "
                "Say that you do not recognise them; do not insist. " + ONLY_THIS_REQUEST
            )
        if people and who.casefold() not in people:
            return "Not done: this person is not allowed to do this by voice. Say so briefly. " + ONLY_THIS_REQUEST

    if phase != WHO and level == "confirmed":
        confirmer = state["confirm"]
        if confirmer is None:
            LOGGER.warning("%s needs a confirmation but no confirmer is registered", tool)
            return f"Not done: no way to approve this right now. Tell the user, briefly. {ONLY_THIS_REQUEST}"
        reset, reset_turn = ORIGIN.set(_origin(turn_id, on_behalf_of)), TURN.set(turn_id or turn_key)
        try:
            verdict = await confirmer(tool, args, llm_context)
        finally:
            ORIGIN.reset(reset)
            TURN.reset(reset_turn)
        if verdict is not True:  # False, or the sentence that says why
            reason = verdict if isinstance(verdict, str) else "nobody approved it on the phone in time."
            return f"Not done: {reason} Tell the user, briefly. {ONLY_THIS_REQUEST}"
    return None
