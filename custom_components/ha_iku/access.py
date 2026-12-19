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
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from typing import Any

import yaml

from homeassistant.core import HomeAssistant

from . import identity
from .const import DOMAIN, LOGGER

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


def _state(hass: HomeAssistant) -> dict[str, Any]:
    return hass.data.setdefault(DATA_ACCESS, {"confirm": None, "rules": None, "mtime": None})


def async_register_confirmer(hass: HomeAssistant, confirmer: Confirmer) -> Callable[[], None]:
    """``confirmer(tool, args, llm_context)`` returns True when a person present approved."""
    state = _state(hass)
    state["confirm"] = confirmer
    return lambda: state.update(confirm=None) if state["confirm"] is confirmer else None


def _load_rules(hass: HomeAssistant) -> dict[str, Any]:
    state = _state(hass)
    path = hass.config.path(RULES_FILE)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        state["rules"], state["mtime"] = {}, None
        return state["rules"]
    if state["rules"] is not None and state["mtime"] == mtime:
        return state["rules"]
    try:
        with open(path, encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
        rules = data.get("tools") or {}
        if not isinstance(rules, dict):
            raise ValueError("'tools' must be a mapping")
    except (OSError, ValueError, yaml.YAMLError) as err:
        LOGGER.warning("%s ignored: %s", RULES_FILE, err)
        rules = {}
    state["rules"], state["mtime"] = rules, mtime
    return rules


def _applies(rule: dict[str, Any], args: dict[str, Any]) -> bool:
    return all(str(args.get(k)) == str(v) for k, v in (rule.get("when") or {}).items())


async def async_check(
    hass: HomeAssistant, tool: str, args: dict[str, Any], llm_context: Any, turn_id: str | None = None
) -> str | None:
    """None when the tool may run, else the text Claude is told (the reason, never the rules)."""
    prov = identity.provider(hass)
    if prov is not None and hasattr(prov, "async_authorize"):
        # The provider owns the rights of its people and says why it refuses.
        who = await identity.async_speaker(hass, turn_id, llm_context)
        try:
            reason = await prov.async_authorize(tool, args, who, llm_context)
        except Exception:  # noqa: BLE001 - an authorizer that fails must not open the door
            LOGGER.warning("The identity provider failed to authorize %s", tool, exc_info=True)
            reason = "the permission check failed."
        if reason:
            return f"Not done: {reason} Tell the user plainly in your own words, do not insist. {ONLY_THIS_REQUEST}"

    rule = _load_rules(hass).get(tool)
    if not isinstance(rule, dict) or not _applies(rule, args):
        return None
    state = _state(hass)
    level = rule.get("level", "everyone")
    people = [str(p).casefold() for p in (rule.get("people") or [])]
    if level not in LEVELS:
        LOGGER.warning("Unknown access level %r for %s", level, tool)
        return None

    if level == "identified" or people:
        if prov is None:
            LOGGER.debug("%s needs an identified speaker but no identity provider is registered", tool)
        else:
            who = await identity.async_identify(hass, turn_id, llm_context)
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

    if level == "confirmed":
        confirmer = state["confirm"]
        if confirmer is None:
            LOGGER.debug("%s needs a confirmation but no confirmer is registered", tool)
        else:
            verdict = await confirmer(tool, args, llm_context)
            if verdict is not True:  # False, or the sentence that says why
                reason = verdict if isinstance(verdict, str) else "nobody approved it on the phone in time."
                return f"Not done: {reason} Tell the user, briefly. {ONLY_THIS_REQUEST}"
    return None
