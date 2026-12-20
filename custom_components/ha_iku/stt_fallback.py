"""Tell the user, out loud, that Claude could not be reached during a spoken turn.

When the speech-to-text step fails, Home Assistant's pipeline raises an error and ends
the run: it has no spoken error message, and what a satellite does on that error (a tone,
a light) is up to the satellite. So the user hears nothing.

What can be done cleanly: once the run is over, announce a short sentence on the satellite
that was listening (``assist_satellite.announce``). The sentence must not go through this
integration's own text-to-speech (it is Claude's voice, which is down), so it is played from
another text-to-speech engine, and only when that engine is unambiguous (one other engine).
Without one, or without exactly one satellite listening, nothing is said, and the event
``<domain>_voice_failure`` is still fired so an automation can react.
"""

from __future__ import annotations

import asyncio
import time

from homeassistant.components import tts
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN, LOGGER

EVENT_VOICE_FAILURE = f"{DOMAIN}_voice_failure"
DATA_LAST_ANNOUNCE = f"{DOMAIN}_stt_fallback_last"

# Do not repeat the sentence on the same satellite more often than this (seconds).
COOLDOWN = 20.0
# Wait this long for the satellite to leave listening/processing before announcing (seconds).
IDLE_WAIT = 10.0
IDLE_POLL = 0.25

MESSAGES = {
    "en": "Claude is unreachable right now.",
    "fr": "Claude est injoignable pour le moment.",
}


def spoken_message(language: str | None) -> str:
    """The sentence in the language of the turn (English when it is not one we have)."""
    base = (language or "").lower().replace("_", "-").split("-")[0]
    return MESSAGES.get(base, MESSAGES["en"])


def listening_satellite(hass: HomeAssistant) -> str | None:
    """The one satellite that is listening or answering now; None when it is not clear."""
    busy = [
        s.entity_id
        for s in hass.states.async_all("assist_satellite")
        if s.state not in ("idle", "unavailable", "unknown")
    ]
    return busy[0] if len(busy) == 1 else None


def other_tts_entities(hass: HomeAssistant) -> list[str]:
    """Text-to-speech entities that do not belong to this integration."""
    registry = er.async_get(hass)
    out = []
    for state in hass.states.async_all("tts"):
        entry = registry.async_get(state.entity_id)
        if entry is not None and entry.platform == DOMAIN:
            continue
        if state.state == "unavailable":
            continue
        out.append(state.entity_id)
    return out


def local_media_id(hass: HomeAssistant, message: str, language: str | None) -> str | None:
    """Media id of ``message`` spoken by the only other text-to-speech engine, else None."""
    usable = []
    for engine in other_tts_entities(hass):
        try:
            usable.append(tts.generate_media_source_id(hass, message, engine=engine, language=language))
        except Exception:  # noqa: BLE001 - this engine does not do this language
            LOGGER.debug("Text-to-speech %s cannot say the fallback sentence in %s", engine, language)
    if len(usable) == 1:
        return usable[0]
    if usable:
        LOGGER.debug("Several other text-to-speech engines: not choosing one for the fallback sentence")
    return None


async def _announce_when_idle(hass: HomeAssistant, satellite: str, message: str, media_id: str) -> None:
    """Wait for the failed run to end, then play the sentence (announcing earlier would cancel it)."""
    waited = 0.0
    while waited < IDLE_WAIT:
        state = hass.states.get(satellite)
        if state is None or state.state == "idle":
            break
        await asyncio.sleep(IDLE_POLL)
        waited += IDLE_POLL
    try:
        await hass.services.async_call(
            "assist_satellite",
            "announce",
            {"entity_id": satellite, "message": message, "media_id": media_id, "preannounce": False},
            blocking=True,
        )
    except Exception:  # noqa: BLE001 - the turn is lost anyway
        LOGGER.warning("Could not announce the voice failure on %s", satellite, exc_info=True)


def report_failure(hass: HomeAssistant, language: str | None, reason: str) -> None:
    """Called when a spoken turn failed because Claude could not be used. Never raises.

    Must not be awaited from inside the pipeline run: announcing cancels the running pipeline.
    """
    try:
        satellite = listening_satellite(hass)
        message = spoken_message(language)
        hass.bus.async_fire(
            EVENT_VOICE_FAILURE, {"reason": reason, "language": language, "satellite": satellite, "text": message}
        )
        if satellite is None:
            LOGGER.debug("Voice failure: no single satellite is listening, nothing to say")
            return
        last: dict[str, float] = hass.data.setdefault(DATA_LAST_ANNOUNCE, {})
        now = time.monotonic()
        if now - last.get(satellite, -COOLDOWN) < COOLDOWN:
            return
        media_id = local_media_id(hass, message, language)
        if media_id is None:
            LOGGER.debug("Voice failure: no unambiguous local text-to-speech, nothing is said")
            return
        last[satellite] = now
        hass.async_create_background_task(
            _announce_when_idle(hass, satellite, message, media_id), "claude voice failure announce"
        )
    except Exception:  # noqa: BLE001 - never break the Assist pipeline
        LOGGER.debug("Voice failure report failed", exc_info=True)
