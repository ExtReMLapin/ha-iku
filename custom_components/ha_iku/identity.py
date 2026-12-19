"""The socket for a speaker identity provider. The recognition itself is NOT in this plugin.

A separate integration (speaker recognition, fingerprint reader, a table per satellite...) registers
one provider. The plugin then:

* tells it a spoken turn begins (``start_turn``) and hands it the microphone audio live (``feed``),
  the same 16 kHz mono 16-bit PCM it sends to claude.ai, so the recognition runs in parallel;
* asks it who spoke when a tool is about to run (``async_identify``), and lets it refuse the tool
  with its own reason (``async_authorize``);
* adds one line, "Speaker: Alice", to every tool result of a spoken turn. There is no tool for
  it: the model cannot be told in the prompt of a voice session, but it reads its tool results.
  A turn without any tool call therefore does not carry the identity (a documented limit).

Only ``async_identify`` is required. Every other method is optional. Typed text and the end of a
timer have no voice: the speaker is then unknown, and the provider is not asked.

Provider contract (any object with these methods)::

    def start_turn(self, turn_id: str, language: str) -> None
    def feed(self, turn_id: str, pcm: bytes) -> None
    async def async_identify(self, turn_id: str, llm_context) -> str | None      # a name, or None
    async def async_authorize(self, tool: str, args: dict, speaker: str | None, llm_context) -> str | None
        # None = allowed; a sentence = refused, and Claude is told that sentence
    def people(self) -> list[str]                                               # for menus
    async def async_permissions(self, person: str | None, speaker: str | None, llm_context) -> Any
        # what ``person`` (None = the speaker) may do: a sentence, a list or a dict

See ``docs/ACCESS_LEVELS.md``.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from homeassistant.core import HomeAssistant

from .const import DOMAIN, LOGGER

DATA_IDENTITY = f"{DOMAIN}_identity"
IDENTIFY_TIMEOUT = 2.0   # waited at most when a rule needs the name
STAMP_TIMEOUT = 1.0      # waited at most to put the name on a tool result
MAX_REMEMBERED = 20      # turns kept
MAX_AGE = 600.0          # seconds a turn is kept

def _state(hass: HomeAssistant) -> dict[str, Any]:
    return hass.data.setdefault(DATA_IDENTITY, {"provider": None, "cache": {}, "last": None})


def async_register_provider(hass: HomeAssistant, provider: Any) -> Any:
    """Register the identity provider. Returns the function that removes it."""
    state = _state(hass)
    state["provider"] = provider
    LOGGER.info("A speaker identity provider is registered")

    def _remove() -> None:
        if state["provider"] is provider:
            state["provider"] = None

    return _remove


def provider(hass: HomeAssistant) -> Any | None:
    return _state(hass)["provider"]


def provider_registered(hass: HomeAssistant) -> bool:
    return provider(hass) is not None


def start_turn(hass: HomeAssistant, turn_id: str, language: str) -> None:
    prov = provider(hass)
    if prov is not None and hasattr(prov, "start_turn"):
        try:
            prov.start_turn(turn_id, language)
        except Exception:  # noqa: BLE001 - a provider must never break the voice
            LOGGER.debug("Identity provider start_turn failed", exc_info=True)


def feed(hass: HomeAssistant, turn_id: str, chunk: bytes) -> None:
    prov = provider(hass)
    if prov is not None and hasattr(prov, "feed"):
        try:
            prov.feed(turn_id, chunk)
        except Exception:  # noqa: BLE001
            LOGGER.debug("Identity provider feed failed", exc_info=True)


LATE = object()  # the provider has not finished: not the same thing as "nobody known"


async def async_identify(
    hass: HomeAssistant, turn_id: str | None, llm_context: Any, timeout: float = IDENTIFY_TIMEOUT
) -> Any:
    """The speaker of a spoken turn: a name, ``None`` (nobody known) or ``LATE`` (not finished in time).

    The provider has been working on the audio since the turn began, so the answer is normally
    ready by the first tool call. The wait is bounded; a provider that is still computing is not
    cancelled, so a later call of the same turn gets its answer. What is remembered is bounded
    in number and in age.
    """
    prov = provider(hass)
    if prov is None or turn_id is None:
        return None
    state = _state(hass)
    cache, tasks = state["cache"], state.setdefault("tasks", {})
    now = time.monotonic()
    for key in [k for k, (_n, at) in cache.items() if now - at > MAX_AGE]:
        cache.pop(key, None)
    if turn_id in cache:
        return cache[turn_id][0]
    task = tasks.get(turn_id)
    if task is None:
        task = tasks[turn_id] = asyncio.ensure_future(prov.async_identify(turn_id, llm_context))
        while len(tasks) > MAX_REMEMBERED:
            tasks.pop(next(iter(tasks)))
    try:
        who = await asyncio.wait_for(asyncio.shield(task), timeout)
    except TimeoutError:
        return LATE
    except Exception:  # noqa: BLE001 - a provider that fails: nobody known
        LOGGER.debug("Identity provider failed", exc_info=True)
        who = None
    tasks.pop(turn_id, None)
    who = str(who).strip()[:60] if who else None
    while len(cache) >= MAX_REMEMBERED:
        cache.pop(next(iter(cache)))
    cache[turn_id] = (who, now)
    state["last"] = (turn_id, who, now)
    return who


async def async_speaker(
    hass: HomeAssistant, turn_id: str | None, llm_context: Any, timeout: float = IDENTIFY_TIMEOUT
) -> str | None:
    """Like ``async_identify`` but a late answer counts as nobody known."""
    who = await async_identify(hass, turn_id, llm_context, timeout)
    return None if who is LATE else who


def last_speaker(hass: HomeAssistant) -> tuple[str | None, float] | None:
    """(name, age in seconds) of the last spoken turn, for other parts of the home. None if too old."""
    last = _state(hass)["last"]
    if last is None or time.monotonic() - last[2] > MAX_AGE:
        return None
    return last[1], time.monotonic() - last[2]


async def async_stamp(hass: HomeAssistant, turn_id: str | None, llm_context: Any, text: str) -> str:
    """Add the speaker line to a tool result of a spoken turn (nothing for text or without provider)."""
    if turn_id is None or not provider_registered(hass):
        return text
    who = await async_identify(hass, turn_id, llm_context, STAMP_TIMEOUT)
    if who is LATE:
        line = "Speaker (voice recognition): not known yet, still being identified."
    elif who:
        line = f"Speaker (voice recognition): {who}."
    else:
        line = "Speaker (voice recognition): nobody known."
    return f"{text}\n{line}"


# The tool exists only when a provider is registered: nothing is added for a home without one.
WHO_TOOL = "who_is_speaking"
WHO_SPEC = {
    "name": WHO_TOOL,
    "description": (
        "Who is speaking right now, as recognised from the voice. Use it when the user asks who "
        "they are or whether you recognise them. Never guess a name yourself."
    ),
    "input_schema": {"type": "object", "properties": {}},
}


PEOPLE_TOOL = "list_people"
PERMISSIONS_TOOL = "get_permissions"
PEOPLE_SPEC = {
    "name": PEOPLE_TOOL,
    "description": "The names of the people registered for voice recognition (who the home knows).",
    "input_schema": {"type": "object", "properties": {}},
}
PERMISSIONS_SPEC = {
    "name": PERMISSIONS_TOOL,
    "description": (
        "What a person may do by voice. Use it when someone was refused and asks what they are "
        "allowed to do, or asks about someone else's permissions. Leave 'person' out for the "
        "speaker. The answer may be refused: say so, do not insist."
    ),
    "input_schema": {"type": "object", "properties": {"person": {"type": "string"}}},
}
PROVIDER_TOOL_NAMES = frozenset({WHO_TOOL, PEOPLE_TOOL, PERMISSIONS_TOOL})


def provider_specs(hass: HomeAssistant) -> list[dict[str, Any]]:
    """The tool specs a provider earns: each optional tool exists only if it has the method."""
    prov = provider(hass)
    if prov is None:
        return []
    specs = [WHO_SPEC]
    if hasattr(prov, "people"):
        specs.append(PEOPLE_SPEC)
    if hasattr(prov, "async_permissions"):
        specs.append(PERMISSIONS_SPEC)
    return specs


async def async_list_people(hass: HomeAssistant) -> str:
    """Text of the ``list_people`` tool."""
    prov = provider(hass)
    if prov is None or not hasattr(prov, "people"):
        return "No list of people is available."
    try:
        names = [str(name) for name in prov.people()]
    except Exception:  # noqa: BLE001
        LOGGER.warning("The identity provider failed to list its people", exc_info=True)
        return "The list of people could not be read."
    return "Registered people: " + ", ".join(names) + "." if names else "Nobody is registered."


async def async_get_permissions(
    hass: HomeAssistant, turn_id: str | None, llm_context: Any, args: dict[str, Any]
) -> str:
    """Text of the ``get_permissions`` tool. Who may ask about whom is the provider's business:
    ``async_authorize`` has already seen this tool and its ``person`` argument."""
    prov = provider(hass)
    if prov is None or not hasattr(prov, "async_permissions"):
        return "Permissions are not managed here, so there is nothing to report."
    person = str(args.get("person") or "").strip() or None
    speaker = await async_speaker(hass, turn_id, llm_context) if turn_id else None
    try:
        result = await prov.async_permissions(person, speaker, llm_context)
    except Exception:  # noqa: BLE001
        LOGGER.warning("The identity provider failed to give permissions", exc_info=True)
        return "The permissions could not be read."
    if result is None or result == "" or result == [] or result == {}:
        who = person or speaker or "this voice"
        return f"No permissions are known for {who}."
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
    return text[:1500]


async def async_who_is_speaking(hass: HomeAssistant, turn_id: str | None, llm_context: Any) -> str:
    """Text of the ``who_is_speaking`` tool."""
    if not provider_registered(hass):
        return "Speaker recognition is not set up, so you cannot know who is speaking."
    if turn_id is None:
        return "This is not a voice turn (typed text or a timer): there is no voice to recognise."
    who = await async_identify(hass, turn_id, llm_context)
    if who is LATE:
        return "The identification is not finished yet. Say you are not sure yet; do not guess."
    if who:
        return f"The speaker is recognised as {who}."
    return "The voice is not recognised: it matches nobody known. Say so plainly, do not guess."
