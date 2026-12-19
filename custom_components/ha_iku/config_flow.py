"""Adding the integration: one entry, one conversation agent, nothing to sign in to."""

from __future__ import annotations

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

from .const import DOMAIN

ENTRY_NAME = "Claude"
AGENT_NAME = "Claude conversation"


def _name_schema(default: str) -> vol.Schema:
    return vol.Schema({vol.Optional(CONF_NAME, default=default): str})


class HaIkuConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The claude.ai session cookie is given afterwards, with the ``set_web_session`` service."""
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=_name_schema(ENTRY_NAME))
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
