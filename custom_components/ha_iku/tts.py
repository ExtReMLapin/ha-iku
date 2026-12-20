"""Text-to-speech platform backed by the claude.ai streaming voice service.

It speaks with the claude.ai website session (a cookie). The voice and the speed can be
changed on the fly: per call (``options``), per assistant (its "voice" setting), or
globally with the ``ha_iku.set_tts_voice`` service, which changes the
default used whenever the caller does not ask for a specific voice.
"""

from __future__ import annotations


from collections.abc import AsyncGenerator
from typing import Any

import voluptuous as vol

from homeassistant.components.tts import (
    TextToSpeechEntity,
    TTSAudioRequest,
    TTSAudioResponse,
    TtsAudioType,
    Voice,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.storage import Store

from .const import DOMAIN, LOGGER
from .voice_service import note_language
from .voice_web import DATA_WEB, VoiceWebError, get_voice_web
from .voice_tts import (
    ALL_VOICES,
    BASE_VOICES,
    MAX_SPEED,
    MIN_SPEED,
    LANGUAGE_VOICES,
    ClaudeTtsError,
    async_prewarm,
    async_synthesize,
    async_synthesize_stream,
    pcm_to_wav,
    streaming_wav_header,
    voice_language,
)

DEFAULT_VOICE = "fr-douce"
DEFAULT_SPEED = 1.0
STORE_VERSION = 1
SERVICE_SET_VOICE = "set_tts_voice"

DATA_ENTITIES = f"{DOMAIN}_tts_entities"
DATA_SETTINGS = f"{DOMAIN}_tts_settings"

# Home Assistant language codes this engine accepts.
SUPPORTED_LANGUAGES = [
    "fr", "fr-FR", "fr-CA", "en", "en-US", "en-GB", "de", "de-DE", "de-AT",
    "es", "es-ES", "es-419", "it", "pt", "pt-BR", "pt-PT", "ru", "tr", "uk",
    "hi", "id", "ja", "ko", "yue", "zh", "zh-CN",
]  # fmt: skip

SET_VOICE_SCHEMA = vol.Schema(
    {
        vol.Optional("voice"): cv.string,
        vol.Optional("model"): cv.string,
        vol.Optional("speed"): vol.All(
            vol.Coerce(float), vol.Range(min=MIN_SPEED, max=MAX_SPEED)
        ),
    }
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up text-to-speech for a Claude subscription entry."""
    entity = ClaudeTextToSpeechEntity(config_entry)
    async_add_entities([entity])

    entities: list[ClaudeTextToSpeechEntity] = hass.data.setdefault(DATA_ENTITIES, [])
    entities.append(entity)
    config_entry.async_on_unload(lambda: entities.remove(entity))

    if not hass.services.has_service(DOMAIN, SERVICE_SET_VOICE):

        async def _handle_set_voice(call: ServiceCall) -> None:
            await async_set_voice(
                hass, voice=call.data.get("voice"), speed=call.data.get("speed"),
                model=call.data.get("model"),
            )

        hass.services.async_register(
            DOMAIN, SERVICE_SET_VOICE, _handle_set_voice, schema=SET_VOICE_SCHEMA
        )


async def async_load_settings(hass: HomeAssistant) -> dict[str, Any]:
    """Return the persisted global voice settings (loaded once)."""
    if DATA_SETTINGS not in hass.data:
        stored = await Store(hass, STORE_VERSION, f"{DOMAIN}.tts").async_load() or {}
        hass.data[DATA_SETTINGS] = {
            "voice": stored.get("voice", DEFAULT_VOICE),
            "speed": stored.get("speed", DEFAULT_SPEED),
            # None: the model claude.ai picks by itself (Haiku at the time of writing).
            "model": stored.get("model") or None,
        }
    return hass.data[DATA_SETTINGS]


async def async_set_voice(
    hass: HomeAssistant,
    *,
    voice: str | None = None,
    speed: float | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Change the default voice and/or speed, persist it, and apply it right away."""
    if voice is not None and voice not in ALL_VOICES:
        raise ServiceValidationError(
            f"Unknown voice '{voice}'. Available: {', '.join(ALL_VOICES)}"
        )
    settings = await async_load_settings(hass)
    if model is not None:
        # "" or "default" goes back to the default model (Haiku). The voice route does not
        # refuse an unknown name: it answers with an Opus, the heaviest choice. So the name
        # must be one of the models of the account (see models.py).
        from .models import async_check_model

        settings["model"] = await async_check_model(hass, model)
    if voice is not None:
        settings["voice"] = voice
    if speed is not None:
        settings["speed"] = min(MAX_SPEED, max(MIN_SPEED, float(speed)))
    await Store(hass, STORE_VERSION, f"{DOMAIN}.tts").async_save(dict(settings))
    for entity in hass.data.get(DATA_ENTITIES, []):
        entity.apply_settings(settings)
    LOGGER.info(
        "Claude voice settings: %s at speed %.2f, model %s",
        settings["voice"], settings["speed"], settings["model"] or "default",
    )
    if model is not None:
        from .models import async_after_change

        await async_after_change(hass, settings["model"])
    return dict(settings)


async def async_prewarm_tts(hass: HomeAssistant) -> None:
    """Dial the speech socket ahead of an answer (called when a voice interaction starts)."""
    entities: list[ClaudeTextToSpeechEntity] = hass.data.get(DATA_ENTITIES, [])
    if entities:
        await entities[0].async_prewarm()


class ClaudeTextToSpeechEntity(TextToSpeechEntity):
    """Speak with the voices of the Claude apps."""

    _attr_has_entity_name = True
    _attr_name = "Claude text-to-speech"
    _attr_default_language = "fr"
    _attr_supported_languages = SUPPORTED_LANGUAGES
    _attr_supported_options = ["voice", "speed"]

    def __init__(self, config_entry: ConfigEntry) -> None:
        """Initialize."""
        self._config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_tts"
        self._attr_default_options = {
            "voice": DEFAULT_VOICE,
            "speed": DEFAULT_SPEED,
        }

    async def async_added_to_hass(self) -> None:
        """Load the persisted voice choice."""
        await super().async_added_to_hass()
        self.apply_settings(await async_load_settings(self.hass))

    @callback
    def apply_settings(self, settings: dict[str, Any]) -> None:
        """Make the new default voice/speed the one merged into every request.

        Home Assistant caches audio by (message, language, options): the default has
        to live in ``default_options`` so a voice change never serves stale audio.
        """
        self._attr_default_options = {
            "voice": settings["voice"],
            "speed": settings["speed"],
        }
        if self.hass is not None and self.entity_id:
            self.async_write_ha_state()

    @callback
    def async_get_supported_voices(self, language: str) -> list[Voice] | None:
        """List the voices that can speak ``language``."""
        prefix = language.split("-")[0].lower()
        voices = [
            voice
            for voice in LANGUAGE_VOICES
            if (voice_language(voice) or "").split("-")[0].lower() == prefix
        ]
        return [Voice(voice, voice) for voice in (*voices, *BASE_VOICES)]

    async def _async_headers(self) -> dict[str, str]:
        """Return the website session headers the speech service expects."""
        web = get_voice_web(self.hass)
        await web.async_load_cookie()
        try:
            headers = web.headers()
        except VoiceWebError as err:
            raise HomeAssistantError(f"No claude.ai session for text-to-speech: {err}") from err
        headers.pop("Accept", None)
        return headers

    async def async_prewarm(self) -> None:
        """Open the socket for the default voice so the answer starts sooner."""
        voice, speed = self._resolve_options({})
        try:
            headers = await self._async_headers()
        except HomeAssistantError:
            return
        await async_prewarm(
            async_get_clientsession(self.hass),
            headers,
            voice=voice,
            speed=speed,
            language=self.default_language,
        )

    def _resolve_options(self, options: dict[str, Any]) -> tuple[str, float]:
        """Pick the voice and speed for one request (call options, else the default)."""
        voice = str(options.get("voice") or self._attr_default_options["voice"])
        if voice not in ALL_VOICES:
            LOGGER.warning("Unknown Claude voice '%s', using %s", voice, DEFAULT_VOICE)
            voice = DEFAULT_VOICE
        try:
            speed = float(options.get("speed") or self._attr_default_options["speed"])
        except (TypeError, ValueError):
            speed = DEFAULT_SPEED
        return voice, speed

    async def async_stream_tts_audio(
        self, request: TTSAudioRequest
    ) -> TTSAudioResponse:
        """Speak while the answer is still being written.

        Home Assistant feeds the text in as the model produces it. Each sentence goes
        to the speech service as soon as it is complete, and the audio is returned as
        a live WAV stream, so the first words are heard long before the answer ends.
        """
        web = self.hass.data.get(DATA_WEB)
        turn = None
        if web is not None:
            # With several turns at once, the text being spoken tells which one this is.
            turn, request.message_gen = await web.async_take_speaking(request.message_gen)
        if turn is not None:
            return TTSAudioResponse("wav", self._voice_turn_audio(turn, request))

        voice, speed = self._resolve_options(request.options)
        headers = await self._async_headers()
        session = async_get_clientsession(self.hass)
        language = request.language.split("-")[0]
        note_language(language)

        async def _audio() -> AsyncGenerator[bytes]:
            yield streaming_wav_header()
            try:
                async for pcm in async_synthesize_stream(
                    session,
                    headers,
                    request.message_gen,
                    voice=voice,
                    speed=speed,
                    language=language,
                ):
                    yield pcm
            except ClaudeTtsError as err:
                LOGGER.error("Text-to-speech failed: %s", err)
                raise HomeAssistantError(f"Claude text-to-speech failed: {err}") from err

        return TTSAudioResponse("wav", _audio())

    async def _voice_turn_audio(self, turn, request: TTSAudioRequest) -> AsyncGenerator[bytes]:
        """Play the audio that Claude's voice mode produced for this turn."""

        async def _drain() -> None:
            async for _ in request.message_gen:
                pass

        drain = self.hass.async_create_background_task(_drain(), "claude voice drain")
        yield streaming_wav_header()
        try:
            while True:
                chunk = await turn.audio_q.get()
                if chunk is None:
                    break
                turn.mark("tts_first_chunk")
                yield chunk
        finally:
            drain.cancel()
            await turn.async_close()

    async def async_get_tts_audio(
        self, message: str, language: str, options: dict[str, Any]
    ) -> TtsAudioType:
        """Synthesize ``message`` in one go and return it as a WAV file."""
        voice, speed = self._resolve_options(options)
        note_language(language)
        headers = await self._async_headers()
        try:
            pcm = await async_synthesize(
                async_get_clientsession(self.hass),
                headers,
                message,
                voice=voice,
                speed=speed,
                language=language.split("-")[0],
            )
        except ClaudeTtsError as err:
            LOGGER.error("Text-to-speech failed: %s", err)
            raise HomeAssistantError(f"Claude text-to-speech failed: {err}") from err
        return "wav", pcm_to_wav(pcm)
