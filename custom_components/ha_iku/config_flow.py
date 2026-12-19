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
    SubentryFlowResult,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import DOMAIN
from .web_archive import SessionError, async_set_web_session

CONF_COOKIE = "cookie"
ENTRY_NAME = "Claude"
AGENT_NAME = "Claude conversation"

# The cookie is a secret: the field shows dots, and the value is never shown again.
COOKIE_FIELD = selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD))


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
                data={},
                subentries=[first_agent],
            )
        schema = _name_schema(ENTRY_NAME).extend(COOKIE_SCHEMA.schema)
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

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry: ConfigEntry) -> dict[str, type[ConfigSubentryFlow]]:
        return {"conversation": AgentFlow}


class AgentFlow(ConfigSubentryFlow):
    """Add a conversation agent. Its only setting is its name."""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=_name_schema(AGENT_NAME))
        return self.async_create_entry(title=str(user_input.get(CONF_NAME) or AGENT_NAME), data={})

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return self.async_abort(reason="reconfigure_successful")
