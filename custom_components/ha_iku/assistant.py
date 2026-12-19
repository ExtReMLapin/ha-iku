"""The Assist assistant that goes with the integration, created once when it is added."""

from __future__ import annotations

from homeassistant.components.persistent_notification import async_create as notify
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import language as language_util

from .const import DOMAIN, LOGGER
from .tts import DEFAULT_VOICE, SUPPORTED_LANGUAGES, async_load_settings, async_set_voice
from .voice_tts import ALL_VOICES

ASSISTANT_NAME = "Claude"

NOTICE = {
    "fr": (
        "L'assistant « Claude » est créé et défini comme assistant par défaut.\n\n"
        "- **Changer de modèle** (Haiku, Sonnet…) : Paramètres → Appareils et services → "
        "HA-Iku → bouton **Configurer**.\n"
        "- **Parler avec lui** : le micro d'un navigateur ne marche qu'en HTTPS "
        "(ou depuis `localhost`) ; sinon, écrivez-lui dans la fenêtre Assist."
    ),
    "en": (
        "The “Claude” assistant is created and set as the default assistant.\n\n"
        "- **Change the model** (Haiku, Sonnet…): Settings → Devices & services → "
        "HA-Iku → **Configure** button.\n"
        "- **Talk to it**: a browser microphone only works over HTTPS "
        "(or from `localhost`); otherwise, type to it in the Assist window."
    ),
}


def voice_for(language: str) -> str:
    """The voice that speaks the language of the house, else one that speaks any language."""
    if language.lower().startswith("fr") and "CA" not in language.upper():
        return DEFAULT_VOICE
    for prefix in (language, language.split("-")[0]):
        found = [v for v in ALL_VOICES if v.lower().startswith(f"{prefix.lower()}-")]
        # "de-hell" (plain German) before "de-AT-hell" (a regional variant)
        found.sort(key=lambda v: v.count("-"))
        if found:
            return found[0]
    return "buttery"


def _engine_language(language: str) -> str:
    matches = language_util.matches(language, SUPPORTED_LANGUAGES)
    return matches[0] if matches else "en"


async def async_create_assistant(hass: HomeAssistant, entry) -> bool:
    """Create the assistant on the three entities and make it the default one. Once only."""
    if not await async_setup_component(hass, "assist_pipeline", {}):
        LOGGER.warning("Assist is not available: the Claude assistant was not created")
        return False
    from homeassistant.components.assist_pipeline.pipeline import KEY_ASSIST_PIPELINE

    registry = er.async_get(hass)
    ids = {
        "conversation": registry.async_get_entity_id("conversation", DOMAIN, next(iter(entry.subentries), "")),
        "stt": registry.async_get_entity_id("stt", DOMAIN, f"{entry.entry_id}_stt_voice_mode"),
        "tts": registry.async_get_entity_id("tts", DOMAIN, f"{entry.entry_id}_tts"),
    }
    if not all(ids.values()):
        LOGGER.warning("The Claude entities are not ready: the assistant was not created (%s)", ids)
        return False

    store = hass.data[KEY_ASSIST_PIPELINE].pipeline_store
    if any(item.conversation_engine == ids["conversation"] for item in store.data.values()):
        return True  # already there: never make a second one

    language = hass.config.language
    pipeline = await store.async_create_item(
        {
            "name": ASSISTANT_NAME,
            "language": language,
            "conversation_engine": ids["conversation"],
            "conversation_language": language,
            "stt_engine": ids["stt"],
            "stt_language": _engine_language(language),
            "tts_engine": ids["tts"],
            "tts_language": _engine_language(language),
            "tts_voice": None,
            "wake_word_entity": None,
            "wake_word_id": None,
            # Claude answers everything itself, with its own tools: the built-in commands
            # of Home Assistant would only get in the way of what it understands.
            "prefer_local_intents": False,
        }
    )
    store.async_set_preferred_item(pipeline.id)

    # The voice follows the language of the house (a new install has no saved choice yet).
    settings = await async_load_settings(hass)
    voice = voice_for(language)
    if settings.get("voice") != voice:
        await async_set_voice(hass, voice=voice)

    notify(
        hass,
        NOTICE["fr" if language.lower().startswith("fr") else "en"],
        title="HA-Iku",
        notification_id=f"{DOMAIN}_ready",
    )
    return True
