"""The model that answers the home, as a selector (all the models of the account)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .models import (
    DATA_MODELS,
    DATA_SEEN,
    DEFAULT_MODEL,
    SIGNAL_SETTINGS,
    FALLBACK_MODELS,
    async_account_models,
    current_model,
    name_of,
    warning,
)
from .tts import DATA_SETTINGS, async_load_settings, async_set_voice

DEFAULT_LABEL = "Default"


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add the model selector."""
    async_add_entities([ClaudeModelSelect(entry)])


class ClaudeModelSelect(SelectEntity):
    """Choose Claude's model: the Default (Haiku), or any model the account has."""

    _attr_has_entity_name = True
    _attr_name = "Claude model"
    _attr_icon = "mdi:brain"

    def __init__(self, entry: ConfigEntry) -> None:
        self._attr_unique_id = f"{entry.entry_id}_model"

    def _models(self) -> list[dict[str, Any]]:
        cached = self.hass.data.get(DATA_MODELS)
        return cached["list"] if cached else FALLBACK_MODELS

    def _label(self, model_id: str) -> str:
        return f"{DEFAULT_LABEL} ({name_of(self._models(), DEFAULT_MODEL)})" if model_id == "default" else name_of(self._models(), model_id)

    @property
    def options(self) -> list[str]:
        names = [m["name"] for m in self._models()]
        current = self.current_option
        if current and current not in names and not current.startswith(DEFAULT_LABEL):
            names.append(current)
        return [self._label("default"), *names]

    @property
    def current_option(self) -> str | None:
        stored = (self.hass.data.get(DATA_SETTINGS) or {}).get("model")
        return self._label(stored) if stored else self._label("default")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        model_id = current_model(self.hass)
        entry = next((m for m in self._models() if m["id"] == model_id), None)
        return {
            "model_id": model_id,
            "notice": warning(entry) if entry else None,
            "last_model_named_by_claude_ai": self.hass.data.get(DATA_SEEN),
        }

    async def async_added_to_hass(self) -> None:
        await async_load_settings(self.hass)
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_SETTINGS, self._changed))
        await async_account_models(self.hass)
        self.async_write_ha_state()

    @callback
    def _changed(self) -> None:
        self.async_write_ha_state()

    async def async_select_option(self, option: str) -> None:
        if option.startswith(DEFAULT_LABEL):
            await async_set_voice(self.hass, model="default")
            return
        match = next((m for m in self._models() if m["name"] == option), None)
        await async_set_voice(self.hass, model=match["id"] if match else option)
