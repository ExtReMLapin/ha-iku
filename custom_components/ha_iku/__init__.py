"""HA-Iku: Claude's voice mode for Home Assistant."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed

from .const import CONF_CREATE_ASSISTANT, LEGACY_ENTRY_KEYS, LOGGER

PLATFORMS = (Platform.CONVERSATION, Platform.SELECT, Platform.STT, Platform.TTS)

type HaIkuEntry = ConfigEntry


def _drop_legacy_keys(hass: HomeAssistant, entry: HaIkuEntry) -> None:
    stale = [key for key in LEGACY_ENTRY_KEYS if key in entry.data]
    if not stale:
        return
    kept = {key: value for key, value in entry.data.items() if key not in stale}
    hass.config_entries.async_update_entry(entry, data=kept)
    LOGGER.info("Removed the unused Claude sign-in token from the configuration")


async def async_setup_entry(hass: HomeAssistant, entry: HaIkuEntry) -> bool:
    """Everything goes through the claude.ai website session: its cookie is asked for in the
    integration's forms and kept in Home Assistant's private storage."""
    from . import access, phone_confirm
    from .api import register_tool_apis
    from .voice_web import get_voice_web

    web = get_voice_web(hass)
    await web.async_load_cookie()
    if web.cookie() is None:
        raise ConfigEntryAuthFailed("No claude.ai session yet")
    _drop_legacy_keys(hass, entry)
    entry.async_on_unload(register_tool_apis(hass, entry))
    entry.async_on_unload(access.async_register_confirmer(hass, phone_confirm.confirmer(hass)))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    if entry.data.get(CONF_CREATE_ASSISTANT):
        from .assistant import async_create_assistant

        # Before the update listener below exists, so that clearing the flag does not reload the entry.
        if await async_create_assistant(hass, entry):
            kept = {key: value for key, value in entry.data.items() if key != CONF_CREATE_ASSISTANT}
            hass.config_entries.async_update_entry(entry, data=kept)
    entry.async_on_unload(entry.add_update_listener(_reload_on_change))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: HaIkuEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _reload_on_change(hass: HomeAssistant, entry: HaIkuEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
