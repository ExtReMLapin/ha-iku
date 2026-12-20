"""Adding the integration: one entry, one conversation agent, and the claude.ai cookie."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import CONF_CREATE_ASSISTANT, DOMAIN, OPT_CONVERSATIONS, OPT_RELISTEN, OPT_ROOM, OPT_TIMER_CONTROLS
from .models import DATA_SEEN, DEFAULT_MODEL, async_account_models, current_model, name_of, tier, warning
from .satellite_ctx import CHOICES, async_set_options, current_options
from .tts import async_load_settings, async_set_voice
from .voice_tts import ALL_VOICES
from .web_archive import SessionError, async_set_web_session

CONF_COOKIE = "cookie"
CONF_MODEL = "model"
CONF_VOICE = "voice"
CONF_SPEED = "speed"
CONF_CONFIRM = "confirm"
ENTRY_NAME = "Claude"
AGENT_NAME = "Claude conversation"

# The cookie is a secret: the field shows dots, and the value is never shown again.
COOKIE_FIELD = selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD))


def _satellite_fields(hass: Any) -> dict[Any, Any]:
    """The options that need a satellite (all off by default): see satellite_ctx.py."""
    now = current_options(hass)
    fields: dict[Any, Any] = {}
    for key in (OPT_ROOM, OPT_CONVERSATIONS):
        fields[vol.Required(key, default=now[key])] = selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=list(CHOICES[key]), mode=selector.SelectSelectorMode.DROPDOWN, translation_key=key
            )
        )
    for key in (OPT_TIMER_CONTROLS, OPT_RELISTEN):
        fields[vol.Required(key, default=now[key])] = bool
    return fields


def _name_schema(default: str) -> vol.Schema:
    return vol.Schema({vol.Optional(CONF_NAME, default=default): str})


COOKIE_SCHEMA = vol.Schema({vol.Required(CONF_COOKIE): COOKIE_FIELD})


class HaIkuConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def _keep_cookie(self, raw: str, errors: dict[str, str]) -> bool:
        try:
            await async_set_web_session(self.hass, raw)
        except SessionError as err:
            errors["base"] = err.code
            return False
        return True

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        errors: dict[str, str] = {}
        if user_input is not None and await self._keep_cookie(user_input[CONF_COOKIE], errors):
            first_agent = {
                "subentry_type": "conversation",
                "title": AGENT_NAME,
                "data": {},
                "unique_id": None,
            }
            return self.async_create_entry(
                title=str(user_input.get(CONF_NAME) or ENTRY_NAME),
                data={CONF_CREATE_ASSISTANT: bool(user_input.get(CONF_CREATE_ASSISTANT, True))},
                subentries=[first_agent],
            )
        schema = _name_schema(ENTRY_NAME).extend(COOKIE_SCHEMA.schema)
        schema = schema.extend({vol.Optional(CONF_CREATE_ASSISTANT, default=True): bool})
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The session ended or was refused: ask for a new cookie."""
        errors: dict[str, str] = {}
        if user_input is not None and await self._keep_cookie(user_input[CONF_COOKIE], errors):
            return self.async_update_reload_and_abort(self._get_reauth_entry(), reason="reauth_successful")
        return self.async_show_form(step_id="reauth_confirm", data_schema=COOKIE_SCHEMA, errors=errors)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Replace the cookie before it ends."""
        errors: dict[str, str] = {}
        if user_input is not None and await self._keep_cookie(user_input[CONF_COOKIE], errors):
            return self.async_update_reload_and_abort(self._get_reconfigure_entry(), reason="reconfigure_successful")
        return self.async_show_form(step_id="reconfigure", data_schema=COOKIE_SCHEMA, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return HaIkuOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry: ConfigEntry) -> dict[str, type[ConfigSubentryFlow]]:
        return {"conversation": AgentFlow}


class _ModelVoiceSteps:
    """The model, the voice and the speed in one form, kept with the voice settings.

    It is offered in two places, which change the same saved setting: the Configure
    button of the entry and the gear of the conversation agent in the Assist screen.
    """

    _asked: dict[str, Any]
    _models: list[dict[str, Any]]

    def _match_model(self, typed: str) -> str | None:
        """The id of the model that was picked or typed: its id, its name, or a name that is unique."""
        text = str(typed).strip().lower()
        if text.startswith("default"):
            return "default"
        for model in self._models:
            if text in (model["id"].lower(), model["name"].lower()):
                return model["id"]
        found = [m["id"] for m in self._models if text and text in m["name"].lower()]
        return found[0] if len(found) == 1 else None

    async def _async_settings(self, user_input: dict[str, Any] | None, step_id: str):
        settings = await async_load_settings(self.hass)
        self._models = await async_account_models(self.hass)
        errors: dict[str, str] = {}
        if user_input is not None:
            chosen = self._match_model(user_input[CONF_MODEL])
            if chosen is None:
                errors[CONF_MODEL] = "unknown_model"
            if user_input[CONF_VOICE] not in ALL_VOICES:
                errors[CONF_VOICE] = "unknown_voice"
            if not errors:
                self._asked = {**user_input, CONF_MODEL: chosen}
                if chosen != (settings.get("model") or "default") and chosen != "default" and tier(chosen) != "light":
                    return await self.async_step_confirm_model()
                return await self._apply(self._asked)
        default_label = f"Default ({name_of(self._models, DEFAULT_MODEL)})"
        models = [default_label, *(m["name"] for m in self._models)]
        shown = name_of(self._models, settings["model"]) if settings.get("model") else default_label
        schema = vol.Schema(
            {
                vol.Required(CONF_MODEL, default=shown): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=models, mode=selector.SelectSelectorMode.DROPDOWN, custom_value=True
                    )
                ),
                vol.Required(CONF_VOICE, default=settings["voice"]): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(ALL_VOICES), mode=selector.SelectSelectorMode.DROPDOWN, custom_value=True
                    )
                ),
                vol.Required(CONF_SPEED, default=settings["speed"]): selector.NumberSelector(
                    selector.NumberSelectorConfig(min=0.7, max=1.5, step=0.05, mode=selector.NumberSelectorMode.SLIDER)
                ),
                **_satellite_fields(self.hass),
            }
        )
        served = self.hass.data.get(DATA_SEEN)
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
            description_placeholders={
                "current": name_of(self._models, current_model(self.hass)),
                "served": f" ({served})" if served else "",
            },
        )

    async def async_step_confirm_model(self, user_input: dict[str, Any] | None = None):
        """A heavy model uses the subscription faster: ask once more, with the warning."""
        chosen = self._asked[CONF_MODEL]
        entry = next((m for m in self._models if m["id"] == chosen), None)
        if user_input is not None:
            data = dict(self._asked)
            if not user_input[CONF_CONFIRM]:
                data[CONF_MODEL] = (await async_load_settings(self.hass)).get("model") or "default"
            return await self._apply(data)
        return self.async_show_form(
            step_id="confirm_model",
            data_schema=vol.Schema({vol.Required(CONF_CONFIRM, default=False): bool}),
            description_placeholders={
                "model": entry["name"] if entry else chosen,
                "notice": (warning(entry) if entry else None) or "",
            },
        )

    async def _apply(self, data: dict[str, Any]):
        await async_set_voice(
            self.hass, voice=data[CONF_VOICE], speed=float(data[CONF_SPEED]), model=data[CONF_MODEL]
        )
        await async_set_options(self.hass, **{key: data.get(key) for key in current_options(self.hass)})
        return self._done()


class AgentFlow(_ModelVoiceSteps, ConfigSubentryFlow):
    """Add a conversation agent (its name), and change the model and the voice from its gear."""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=_name_schema(AGENT_NAME))
        return self.async_create_entry(title=str(user_input.get(CONF_NAME) or AGENT_NAME), data={})

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self._async_settings(user_input, "reconfigure")

    def _done(self) -> SubentryFlowResult:
        return self.async_abort(reason="reconfigure_successful")


class HaIkuOptionsFlow(_ModelVoiceSteps, OptionsFlow):
    """The Configure button of the entry."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._async_settings(user_input, "init")

    def _done(self) -> ConfigFlowResult:
        return self.async_create_entry(data={})
