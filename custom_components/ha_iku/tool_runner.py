"""Runs one tool that Claude asked for, the same way for a voice turn and a text turn."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from .const import LOGGER


async def async_execute_tool(
    hass: HomeAssistant,
    web: Any,
    llm_context: Any,
    tool_names: dict[str, str],
    token: str,
    name: str,
    args: dict[str, Any],
    org: str | None = None,
    conv: str | None = None,
    turn_id: str | None = None,
    turn_key: str | None = None,
) -> tuple[str, bool]:
    """Return (what Claude is told, is_error)."""
    from homeassistant.helpers import llm

    from . import access, extra_tools, identity, models, timers
    from .voice_tools import (
        COVER_TOOL,
        LOCK_TOOL,
        SWITCH_OFF_ALL,
        compact_result,
        TIMERS_TOOL,
        cover_tool,
        guard_generic_call,
        lock_tool,
        switch_off_all,
    )

    is_error = False
    try:
        refusal = await access.async_check(hass, name, args, llm_context, turn_id)
        if refusal:
            return refusal, True
        if name == SWITCH_OFF_ALL:
            text = await switch_off_all(hass, args)
        elif name == LOCK_TOOL:
            text = await lock_tool(hass, args, token)
        elif name == COVER_TOOL:
            text = await cover_tool(hass, args, token)
        elif name == identity.WHO_TOOL:
            text = await identity.async_who_is_speaking(hass, turn_id, llm_context)
        elif name == identity.PEOPLE_TOOL:
            text = await identity.async_list_people(hass)
        elif name == identity.PERMISSIONS_TOOL:
            text = await identity.async_get_permissions(hass, turn_id, llm_context, args)
        elif name == TIMERS_TOOL:
            text = await timers.timers_tool(hass, args)
        elif name == models.MODEL_TOOL:
            text = await models.model_tool(hass, args, turn_id or turn_key)
        elif name == extra_tools.FORECAST_TOOL:
            text = await extra_tools.forecast_tool(hass, args)
        elif name == extra_tools.NOTIFY_TOOL:
            text = await extra_tools.notify_tool(hass, args)
        else:
            real = tool_names.get(name, name)
            short = real.split("__")[-1]
            args, refused = guard_generic_call(hass, short, args)
            if refused:
                text = refused
            else:
                tid = None
                if short == "schedule_command":
                    if not timers.total_seconds(args):
                        return "Not done: give a duration (hours, minutes or seconds).", True
                    args, tid = timers.prepare_start(hass, args, org, conv)
                api = await web.async_home_api(llm_context)
                try:
                    result = await api.async_call_tool(llm.ToolInput(tool_name=real, tool_args=args))
                except Exception:
                    if tid:
                        timers.forget(hass, tid)
                    raise
                if isinstance(result, llm.ToolResult):
                    is_error = bool(result.error)
                    result = result.data
                if tid and is_error:
                    timers.forget(hass, tid)
                if tid and not is_error:
                    text = (
                        f"Done: timer set for {timers.spoken_length(timers.total_seconds(args))}. When it "
                        "ends you are woken up in this same conversation with your instruction. Say it is set, "
                        "briefly; do nothing else for it now."
                    )
                else:
                    text = compact_result(hass, name, result, args)
    except Exception as err:  # noqa: BLE001 - tell Claude, who can explain or retry
        LOGGER.warning("Tool %s failed: %s", name, err, exc_info=True)
        text, is_error = (
            "Not done: a technical error stopped the action. Say so briefly, without details, "
            "and do not insist.",
            True,
        )
    LOGGER.debug("Tool %s(%s) -> %s", name, args, text[:300])
    text = await identity.async_stamp(hass, turn_id, llm_context, text[:5900])
    return text[:6000], is_error
