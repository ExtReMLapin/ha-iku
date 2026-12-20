"""The tools API handed to Claude's voice mode: Assist's own tools plus ``who_is_home``."""

from __future__ import annotations

import contextlib
from collections.abc import Callable

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import llm

from .const import DOMAIN, LOGGER
from .extra_tools import history_tools


def api_id_for_subentry(subentry_id: str) -> str:
    """The id under which the API of a conversation agent is registered."""
    return f"{DOMAIN}.{subentry_id}"


def _is_exposed(hass: HomeAssistant, entity_id: str) -> bool:
    """Whether the entity is exposed to the Assist conversation agent."""
    try:
        from homeassistant.components import conversation
        from homeassistant.components.homeassistant import async_should_expose

        return async_should_expose(hass, conversation.DOMAIN, entity_id)
    except Exception:  # noqa: BLE001 - when in doubt, do not hide people
        return True


class WhoIsHomeTool(llm.Tool):
    """Tell who is home, from the person and device tracker entities exposed to Assist."""

    name = "who_is_home"
    title = "Who is home"
    description = (
        "Check which people are home or away based on person and device_tracker entities. "
        "Returns the state of all person entities."
    )
    parameters = vol.Schema({})
    # Home Assistant wants every tool to say which integration provides it (2027.10) and what it
    # does to the home; the tool stays in this plugin's own API, so no other assistant gets it.
    integration = DOMAIN
    annotations = llm.ToolAnnotations(read_only=True, destructive=False, idempotent=True, open_world=False)

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> llm.ToolResult:
        """Check who is home."""
        try:
            people = [
                {
                    "entity_id": state.entity_id,
                    "name": state.attributes.get("friendly_name", state.entity_id),
                    "state": state.state,
                    "source": state.attributes.get("source"),
                }
                for state in hass.states.async_all("person")
                if _is_exposed(hass, state.entity_id)
            ]
            trackers = [
                {
                    "entity_id": state.entity_id,
                    "name": state.attributes.get("friendly_name", state.entity_id),
                    "state": state.state,
                }
                for state in hass.states.async_all("device_tracker")
                if _is_exposed(hass, state.entity_id)
            ]
            return llm.ToolResult(data={"persons": people, "device_trackers": trackers})
        except Exception as err:  # noqa: BLE001
            LOGGER.error("who_is_home error: %s", err)
            return llm.ToolResult(data={"error": str(err)}, error=True)


class HaIkuToolsAPI(llm.API):
    """Assist's tools plus the ones of this integration, for one conversation agent."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, agent_id: str) -> None:
        agent = entry.subentries.get(agent_id)
        label = agent.title if agent else agent_id
        super().__init__(
            hass=hass,
            id=api_id_for_subentry(agent_id),
            name=f"HA-Iku — {entry.title} — {label}",
        )

    async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
        base = await llm.async_get_api(self.hass, llm.LLM_API_ASSIST, llm_context)
        return llm.APIInstance(
            tools=[*base.tools, WhoIsHomeTool(), *history_tools()],
            api_prompt=base.api_prompt,
            custom_serializer=base.custom_serializer,
            llm_context=llm_context,
            api=self,
        )


@callback
def register_tool_apis(hass: HomeAssistant, entry: ConfigEntry) -> Callable[[], None]:
    """Register the API of each conversation agent; the result removes them all."""
    removers: list[Callable[[], None]] = []
    for agent in entry.subentries.values():
        if agent.subentry_type == "conversation":
            tools_api = HaIkuToolsAPI(hass, entry, agent.subentry_id)
            try:
                removers.append(llm.async_register_api(hass, tools_api))
            except Exception as err:  # noqa: BLE001
                LOGGER.debug("API registration skipped (%s): %s", tools_api.id, err)

    def remove_all() -> None:
        for remove in removers:
            with contextlib.suppress(Exception):
                remove()

    return remove_all
