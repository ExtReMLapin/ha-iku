"""Speech-to-text platform: Claude's voice mode (the claude.ai web app).

The whole spoken turn is handed to a voice session of the claude.ai website. The server
finds the end of the sentence itself, so Home Assistant does not. The reply text and audio
come out of the same session, taken by the conversation and text-to-speech entities of
this integration. The transcript returned here is what Claude heard.

This relies on the session cookie of the claude.ai website (see ``voice_web.py``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterable

from homeassistant.components.stt import (
    AudioBitRates,
    AudioChannels,
    AudioCodecs,
    AudioFormats,
    AudioSampleRates,
    SpeechAudioProcessing,
    SpeechMetadata,
    SpeechResult,
    SpeechResultState,
    SpeechToTextEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import LOGGER
from .models import DEFAULT_MODEL
from .stt_fallback import report_failure
from .voice_service import SUPPORTED_LANGUAGES
from .voice_web import TRANSCRIPT_TIMEOUT, VoiceTurn, VoiceWebError, get_voice_web


def _failure() -> SpeechResult:
    return SpeechResult(text=None, result=SpeechResultState.ERROR)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, add_entities: AddConfigEntryEntitiesCallback
) -> None:
    add_entities([ClaudeVoiceModeEntity(entry)])

    from .web_archive import async_register_services

    async_register_services(hass)


class ClaudeVoiceModeEntity(SpeechToTextEntity):
    """Hand the whole spoken turn to Claude's voice mode."""

    # What the voice session takes in: 16 kHz, 16-bit, mono PCM.
    supported_languages = SUPPORTED_LANGUAGES
    supported_formats = [AudioFormats.WAV]
    supported_codecs = [AudioCodecs.PCM]
    supported_bit_rates = [AudioBitRates.BITRATE_16]
    supported_sample_rates = [AudioSampleRates.SAMPLERATE_16000]
    supported_channels = [AudioChannels.CHANNEL_MONO]

    _attr_has_entity_name = True
    _attr_name = "Claude voice mode"

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_stt_voice_mode"

    @property
    def audio_processing(self) -> SpeechAudioProcessing:
        """Claude's server decides where the sentence ends."""
        return SpeechAudioProcessing(
            requires_external_vad=False,
            prefers_auto_gain_enabled=True,
            prefers_noise_reduction_enabled=True,
        )

    async def async_process_audio_stream(self, metadata: SpeechMetadata, stream: AsyncIterable[bytes]) -> SpeechResult:
        """Stream the audio to a voice session and return what Claude heard."""
        from .tts import async_load_settings

        web = get_voice_web(self.hass)
        settings = await async_load_settings(self.hass)
        turn = VoiceTurn(
            self.hass, web, metadata.language, settings["voice"], settings["speed"],
            settings.get("model") or DEFAULT_MODEL,
        )

        async def _pump() -> None:
            try:
                async for chunk in stream:
                    turn.feed(chunk)
                LOGGER.debug("Voice audio stream closed by Home Assistant after %.1f s", turn.fed_bytes / 32000)
            except asyncio.CancelledError:
                LOGGER.debug("Voice audio pump cancelled after %.1f s", turn.fed_bytes / 32000)
                raise
            except Exception:  # noqa: BLE001
                LOGGER.debug("Voice audio stream failed", exc_info=True)

        pump = self.hass.async_create_background_task(_pump(), "claude voice audio")
        try:
            await turn.async_open()
            text = await asyncio.wait_for(turn.transcript, TRANSCRIPT_TIMEOUT)
        except VoiceWebError as err:
            LOGGER.error("Voice mode is not available: %s", err)
            report_failure(self.hass, metadata.language, str(err))
            pump.cancel()
            await turn.async_close()
            return _failure()
        except TimeoutError:
            LOGGER.debug("Voice mode heard nothing")
            text = None
        except Exception:  # noqa: BLE001 - never break the Assist pipeline
            LOGGER.exception("Unexpected voice mode failure")
            report_failure(self.hass, metadata.language, "unexpected error")
            pump.cancel()
            await turn.async_close()
            return _failure()
        pump.cancel()

        if text:
            web.hand_over(turn)
            return SpeechResult(text=text, result=SpeechResultState.SUCCESS)
        await turn.async_close()
        return SpeechResult(text="", result=SpeechResultState.SUCCESS)
