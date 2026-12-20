"""Which Claude model answers the home: the models of the account, the choice, the warnings.

The list comes from claude.ai itself (the same list its model picker shows), so a model the
account does not have is never offered. The home talks to Haiku unless someone chooses
otherwise: it is the fastest, and a home assistant does not need more. Bigger models are
allowed, but the person is told what that means, and a request made by voice has to be
confirmed in a later sentence (see ``model_tool``).
"""

from __future__ import annotations

import re
import time
import unicodedata
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_send

from . import turn_origin
from .const import DOMAIN, LOGGER

DEFAULT_MODEL = "claude-haiku-5-5"
MODEL_TOOL = "set_model"
SIGNAL_SETTINGS = f"{DOMAIN}_settings_changed"
DATA_MODELS = f"{DOMAIN}_models"
DATA_SEEN = f"{DOMAIN}_model_seen"
NOTIFICATION_ID = f"{DOMAIN}_model"

LIST_TTL = 6 * 3600.0
FALLBACK_TTL = 600.0
CONFIRM_WINDOW = 180.0  # a heavy model must be confirmed within this time, in a later turn
FAMILIES = ("haiku", "sonnet", "opus", "fable", "mythos")

# Used when claude.ai cannot be asked (no session yet): the three models measured here.
FALLBACK_MODELS = [
    {"id": "claude-sonnet-5-5", "name": "Claude Sonnet 5.5", "description": "", "notice": "", "overflow": False},
    {"id": "claude-haiku-5-5", "name": "Claude Haiku 5.5", "description": "", "notice": "", "overflow": False},
    {"id": "claude-opus-5-5", "name": "Claude Opus 5.5", "description": "", "notice": "", "overflow": False},
]

MODEL_SPEC = {
    "name": MODEL_TOOL,
    "description": (
        "Change which Claude model answers the home (voice and typed text), or tell which one "
        "it is now. Call it whenever the user asks, for any model: this tool alone decides and "
        "warns. 'model' is a family (haiku, sonnet, opus, fable, mythos), a full name such as "
        "'opus 4.8', or 'default'. Leave it out to learn the current model and the choices."
    ),
    "input_schema": {
        "type": "object",
        "properties": {"model": {"type": "string"}},
    },
}


def _norm(text: str | None) -> str:
    text = unicodedata.normalize("NFKD", (text or "").lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[\s.\-_]+", " ", text).strip()


def family(model_id: str) -> str | None:
    """Return haiku, sonnet, opus, fable or mythos, or None for a name we do not know."""
    for word in FAMILIES:
        if word in model_id.lower():
            return word
    return None


def tier(model_id: str) -> str:
    """light (Haiku, Sonnet), heavy (Opus and anything unknown) or top (Fable, Mythos)."""
    fam = family(model_id)
    if fam in ("haiku", "sonnet"):
        return "light"
    if fam in ("fable", "mythos"):
        return "top"
    return "heavy"


def _entries(data: Any) -> list[dict[str, Any]]:
    """Collect the model entries of the website's start data (it holds the list twice)."""
    found: list[dict[str, Any]] = []
    seen: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "claude_ai_bootstrap_models_config" and isinstance(value, list):
                    for item in value:
                        if not isinstance(item, dict):
                            continue
                        mid = item.get("model")
                        if not isinstance(mid, str) or mid in seen or item.get("inactive"):
                            continue
                        seen.add(mid)
                        found.append(
                            {
                                "id": mid,
                                "name": str(item.get("name") or mid),
                                "description": str(item.get("description") or ""),
                                "notice": str(item.get("notice_text") or ""),
                                "overflow": bool(item.get("overflow")),
                            }
                        )
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    return found


async def async_account_models(hass: HomeAssistant) -> list[dict[str, Any]]:
    """The models of the account (cached for 6 hours); a short built-in list if unreachable."""
    cached = hass.data.get(DATA_MODELS)
    if cached and time.monotonic() < cached["until"]:
        return cached["list"]
    from .voice_web import get_voice_web

    models: list[dict[str, Any]] = []
    try:
        web = get_voice_web(hass)
        org = await web.async_org()
        status, data = await web.async_request("GET", f"/api/bootstrap/{org}/app_start")
        if status == 200:
            models = _entries(data)
        else:
            LOGGER.debug("The model list answered HTTP %s", status)
    except Exception:  # noqa: BLE001
        LOGGER.debug("Could not read the model list", exc_info=True)
    if models:
        hass.data[DATA_MODELS] = {"list": models, "until": time.monotonic() + LIST_TTL, "account": True}
        return models
    if cached:  # keep the old list rather than the short one
        cached["until"] = time.monotonic() + FALLBACK_TTL
        return cached["list"]
    hass.data[DATA_MODELS] = {
        "list": FALLBACK_MODELS, "until": time.monotonic() + FALLBACK_TTL, "account": False,
    }
    return FALLBACK_MODELS


def resolve(models: list[dict[str, Any]], wanted: str) -> dict[str, Any] | str | None:
    """Find a model from what was asked: ``"default"``, an id, a name or a family."""
    word = _norm(wanted)
    if word in ("", "default", "defaut", "par defaut"):
        return "default"
    for entry in models:
        if word == _norm(entry["id"]) or word == _norm(entry["name"]):
            return entry
    if word in FAMILIES:  # the newest one of the family; the ones the picker shows first
        members = [m for m in models if family(m["id"]) == word]
        members.sort(key=lambda m: m["overflow"])  # stable: list order is newest first
        return members[0] if members else None
    for entry in models:
        if word in _norm(entry["id"]) or word in _norm(entry["name"]):
            return entry
    return None


def name_of(models: list[dict[str, Any]], model_id: str) -> str:
    for entry in models:
        if entry["id"] == model_id:
            return entry["name"]
    return model_id


def warning(entry: dict[str, Any]) -> str | None:
    """What the person must know before a heavy model answers the home (None for light ones)."""
    level = tier(entry["id"])
    if level == "light":
        return None
    name = entry["name"]
    if level == "heavy":
        base = entry["notice"] or f"{name} uses the allowance of the Claude subscription faster than Haiku or Sonnet"
        return (
            f"{base}. In the tests made here it also began to speak a little later than Haiku. "
            "For a home, Haiku is the normal choice."
        )
    about = entry["description"] or "a model for the hardest tasks"
    return (
        f"{name} is described by claude.ai as: \"{about}\". For lights, the calendar or a timer it is "
        "almost certainly a waste: it very probably uses the allowance of the subscription faster, "
        "and its delay and consumption were not measured here. Use it for a moment if there is real "
        "work for it, then go back to the default."
    )


async def async_check_model(hass: HomeAssistant, model: str) -> str | None:
    """Turn what a service received into the value to store (None means the default)."""
    models = await async_account_models(hass)
    found = resolve(models, model)
    if found == "default":
        return None
    if isinstance(found, dict):
        return found["id"]
    names = ", ".join(m["id"] for m in models)
    raise ServiceValidationError(f"Unknown model '{model}' for this account. Choices: default, {names}.")


def current_model(hass: HomeAssistant) -> str:
    """The model in use now (the default one when nothing is chosen)."""
    from .tts import DATA_SETTINGS

    return (hass.data.get(DATA_SETTINGS) or {}).get("model") or DEFAULT_MODEL


async def async_after_change(hass: HomeAssistant, new: str | None) -> None:
    """Tell the person when a heavy model is chosen; tell the entity the value changed."""
    models = await async_account_models(hass)
    chosen = new or DEFAULT_MODEL
    entry = next((m for m in models if m["id"] == chosen), None)
    note = warning(entry) if entry else None
    if note:
        persistent_notification.async_create(
            hass, f"{entry['name']} now answers the home. {note}\n\nTo go back: say \"use the default model\" "
            "or choose Default in the Claude model selector.",
            title="Claude model", notification_id=NOTIFICATION_ID,
        )
    else:
        persistent_notification.async_dismiss(hass, NOTIFICATION_ID)
    async_dispatcher_send(hass, SIGNAL_SETTINGS)


def note_served(hass: HomeAssistant, served: str | None) -> None:
    """Remember which model the website said it used (shown on the selector)."""
    if served and hass.data.get(DATA_SEEN) != served:
        hass.data[DATA_SEEN] = served
        async_dispatcher_send(hass, SIGNAL_SETTINGS)


async def model_tool(
    hass: HomeAssistant, args: dict[str, Any], turn_key: str | None, turn: turn_origin.Turn | None = None
) -> str:
    """The ``set_model`` tool.

    A light model is applied at once. A heavy one (Opus, Fable, Mythos) is refused the first
    time with the warning; it is applied only when the same request comes again in the NEXT
    human turn of the same conversation (the next sentence of the user, within 3 minutes), so
    the model cannot confirm on its own, a timer that wakes Claude up is never that turn, and a
    text found on a web page cannot switch the home to a heavy model by itself (``turn_origin``). With a
    ``confirmed`` rule on ``set_model`` in ``claude_access.yaml``, the phone of a person present is the
    yes instead: one call, nothing for the model to repeat.
    """
    from .tts import async_set_voice

    models = await async_account_models(hass)
    cur_id = current_model(hass)
    cur_name = name_of(models, cur_id)
    wanted = str(args.get("model") or "").strip()
    if not wanted:
        light = ", ".join(m["name"] for m in models if tier(m["id"]) == "light")
        heavy = ", ".join(m["name"] for m in models if tier(m["id"]) != "light")
        return (
            f"The model answering now is {cur_name}. Light choices: {light}. "
            f"Heavy choices (need a confirmation): {heavy}. 'default' is Haiku."
        )
    found = resolve(models, wanted)
    if found is None:
        names = ", ".join(m["name"] for m in models)
        return f"Not done: no model matches '{wanted}' on this account. Choices: {names}, or default."
    target_id = DEFAULT_MODEL if found == "default" else found["id"]
    entry = next((m for m in models if m["id"] == target_id), None) or {
        "id": target_id, "name": target_id, "description": "", "notice": "", "overflow": False,
    }
    if target_id == cur_id:
        return f"Nothing to change: {entry['name']} is already answering."
    note = warning(entry)
    if note:
        now = time.monotonic()
        turn = turn or turn_origin.Turn(ident=turn_key)  # no turn given: it can ask, never confirm
        # A ``confirmed`` rule on set_model makes the phone of a person present the yes (no second turn).
        # NEEDS HARDWARE TEST: "use Opus" with a `confirmed` rule on set_model rings the phone once, within the
        # 15 s of the voice session, and the model changes in that same call.
        if not turn_origin.approved_on_phone(hass, turn, MODEL_TOOL, args) and not turn_origin.resume(
            hass, turn, MODEL_TOOL, target_id, now, CONFIRM_WINDOW
        ):
            if refused := turn_origin.ask(hass, turn, MODEL_TOOL, target_id, now, CONFIRM_WINDOW):
                return refused
            return (
                f"Not done yet. {note} Tell the user this in your own words and ask whether they "
                "really want it. Do not call set_model again during this answer: call it again "
                "only after the user has said yes in a later message."
            )
    await async_set_voice(hass, model="default" if found == "default" else target_id)
    LOGGER.info("The model was changed to %s by voice or text", target_id)
    tail = " Say 'use the default model' to go back." if note else ""
    return f"Done: {entry['name']} will answer from the user's next sentence (voice and typed text).{tail}"
