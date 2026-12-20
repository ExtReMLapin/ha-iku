"""HA-Iku: Claude's voice mode for Home Assistant."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady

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
    from . import recurrence

    # Scheduled actions replay through the plugin's own tools and never reach claude.ai: a missing
    # cookie is no reason to stop them. Read them first (a Store that cannot be read is retried, never
    # replaced by an empty one). A failed entry unloads whatever it registered, so without a cookie
    # the scheduler is deliberately not tied to the entry: it runs on, and the next good setup takes over.
    try:
        await recurrence.scheduler(hass).async_load()
    except Exception as err:  # noqa: BLE001
        raise ConfigEntryNotReady(f"Scheduled actions could not be read: {err}") from err
    if web.cookie() is None:
        await recurrence.async_setup(hass)
        raise ConfigEntryAuthFailed("No claude.ai session yet")
    _drop_legacy_keys(hass, entry)
    from . import satellite_ctx

    await satellite_ctx.async_load_options(hass)  # the options of the satellite (all off by default)
    entry.async_on_unload(register_tool_apis(hass, entry))
    entry.async_on_unload(access.async_register_confirmer(hass, phone_confirm.confirmer(hass)))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Put back the timers of the previous run (once per run of Home Assistant).
    from . import timer_extras

    await timer_extras.async_restore(hass)
    # Scheduled actions ("every evening at 22:00"): timers are armed again, and stopped on unload.
    from . import recurrence

    entry.async_on_unload(await recurrence.async_setup(hass))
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


async def async_remove_entry(hass: HomeAssistant, entry: HaIkuEntry) -> None:
    """The integration is removed: its schedules must not keep running (see ``async_setup_entry``)."""
    from . import recurrence

    recurrence.scheduler(hass).stop()


async def _reload_on_change(hass: HomeAssistant, entry: HaIkuEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
