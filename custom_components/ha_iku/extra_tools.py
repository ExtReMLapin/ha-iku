"""Tools Home Assistant does not give to the voice assistant, or gives only to administrators.

- ``get_forecast``: the forecast of the weather source of the home.
- ``send_notification``: a message on a phone of the home.
- history tools: Home Assistant's own statistics tools, narrowed to the entities that are
  exposed to the assistant (the original ones read any statistic and are for administrators).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from homeassistant.core import HomeAssistant, valid_entity_id
from homeassistant.helpers.llm import ToolResult

from .const import LOGGER

FORECAST_TOOL = "get_forecast"
NOTIFY_TOOL = "send_notification"

FORECAST_SPEC = {
    "name": FORECAST_TOOL,
    "description": (
        "Weather forecast of the home's own weather source: daily (default), hourly or twice "
        "daily. For the weather right now use get_state; for another city search the web."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "type": {"type": "string", "enum": ["daily", "hourly", "twice_daily"]},
            "name": {"type": "string", "description": "Weather source, only when there are several."},
        },
    },
}

NOTIFY_SPEC = {
    "name": NOTIFY_TOOL,
    "description": (
        "Send a text notification to a phone of the home (to read later, a link, a list, "
        "something to remember). Not for urgent alerts. Give the person or device in 'to' when "
        "there are several; the answer lists the valid ones."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "message": {"type": "string"},
            "title": {"type": "string"},
            "to": {"type": "string", "description": "Who or which phone, as listed."},
        },
        "required": ["message"],
    },
}

EXTRA_SPECS = [FORECAST_SPEC, NOTIFY_SPEC]
EXTRA_NAMES = frozenset({FORECAST_TOOL, NOTIFY_TOOL})


def _norm(text: str | None) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    return re.sub(r"[^a-z0-9]+", " ", "".join(c for c in text if not unicodedata.combining(c)).lower()).strip()


def exposed(hass: HomeAssistant, entity_id: str) -> bool:
    from homeassistant.components.homeassistant.exposed_entities import async_should_expose

    return async_should_expose(hass, "conversation", entity_id)


def _pick(states: list[Any], wanted: str | None) -> Any | None:
    if not states:
        return None
    if wanted:
        key = _norm(wanted)
        for state in states:
            if key and key in _norm(state.name):
                return state
        return None
    return states[0]


async def forecast_tool(hass: HomeAssistant, args: dict[str, Any]) -> str:
    states = [s for s in hass.states.async_all("weather") if exposed(hass, s.entity_id)]
    state = _pick(states, args.get("name"))
    if state is None:
        names = ", ".join(s.name for s in states)
        return "Not done: no such weather source." + (f" Available: {names}." if names else "")
    kind = args.get("type") if args.get("type") in ("daily", "hourly", "twice_daily") else "daily"
    try:
        response = await hass.services.async_call(
            "weather", "get_forecasts", {"entity_id": state.entity_id, "type": kind},
            blocking=True, return_response=True,
        )
    except Exception as err:  # noqa: BLE001 - often "does not support this type"
        LOGGER.debug("Forecast failed: %s", err)
        return f"Not done: {state.name} gives no {kind} forecast."
    rows = (response.get(state.entity_id) or {}).get("forecast") or []
    keep = ("datetime", "condition", "temperature", "templow", "precipitation",
            "precipitation_probability", "wind_speed")
    rows = [{k: r[k] for k in keep if r.get(k) is not None} for r in rows[: 12 if kind == "hourly" else 7]]
    unit = state.attributes.get("temperature_unit", "")
    import json

    return json.dumps({"source": state.name, "type": kind, "temperature_unit": unit, "forecast": rows},
                      ensure_ascii=False)


def notification_targets(hass: HomeAssistant) -> dict[str, tuple[str, str]]:
    """Label -> (kind, id): the phones of the home, and the notify entities exposed to the assistant."""
    targets: dict[str, tuple[str, str]] = {}
    for service in hass.services.async_services().get("notify", {}):
        if service.startswith("mobile_app_"):
            targets[service[len("mobile_app_"):].replace("_", " ")] = ("service", service)
    for state in hass.states.async_all("notify"):
        if exposed(hass, state.entity_id):
            targets[state.name] = ("entity", state.entity_id)
    return targets


async def notify_tool(hass: HomeAssistant, args: dict[str, Any]) -> str:
    message = str(args.get("message") or "").strip()[:600]
    if not message:
        return "Not done: no message."
    targets = notification_targets(hass)
    if not targets:
        return "Not done: no phone is set up to receive notifications."
    wanted = str(args.get("to") or "").strip()
    if wanted:
        key = _norm(wanted)
        found = [label for label in targets if key and (key in _norm(label) or _norm(label) in key)]
    else:
        found = list(targets) if len(targets) == 1 else []
    if len(found) != 1:
        return "Not done: say who it is for. Valid: " + ", ".join(targets) + "."
    kind, ref = targets[found[0]]
    title = str(args.get("title") or "").strip()[:100]
    if kind == "service":
        data = {"message": message, **({"title": title} if title else {})}
        await hass.services.async_call("notify", ref, data, blocking=True)
    else:
        data = {"entity_id": ref, "message": message, **({"title": title} if title else {})}
        await hass.services.async_call("notify", "send_message", data, blocking=True)
    return f"Done: notification sent to {found[0]}."


# --------------------------------------------------------------------------- history

try:
    from homeassistant.components.history.llm import GetHistoryTool, SearchStatisticsTool
except ImportError:  # pragma: no cover - the history component is part of the core
    GetHistoryTool = SearchStatisticsTool = None  # type: ignore[assignment,misc]


def _ids(raw: Any) -> list[str]:
    items = raw if isinstance(raw, list) else [raw]
    out = []
    for item in items:
        if isinstance(item, dict):
            item = item.get("statistic_id") or item.get("id")
        if isinstance(item, str):
            out.append(item)
    return out


if GetHistoryTool is not None:

    class ExposedGetHistory(GetHistoryTool):
        """The history of the entities that are exposed to the assistant, and only those."""

        async def async_call(self, hass, tool_input, llm_context):  # type: ignore[no-untyped-def]
            for sid in _ids(tool_input.tool_args.get("statistic_ids")):
                if valid_entity_id(sid) and not exposed(hass, sid):
                    return ToolResult(data={"error": f"{sid} is not available to the assistant"}, error=True)
            return await super().async_call(hass, tool_input, llm_context)

    class ExposedSearchStatistics(SearchStatisticsTool):
        async def async_call(self, hass, tool_input, llm_context):  # type: ignore[no-untyped-def]
            result = await super().async_call(hass, tool_input, llm_context)
            data = result.data if isinstance(result, ToolResult) else result
            if isinstance(data, dict) and isinstance(data.get("statistics"), list):
                data["statistics"] = [
                    s for s in data["statistics"]
                    if not valid_entity_id(s.get("statistic_id", "")) or exposed(hass, s["statistic_id"])
                ]
            return result


def history_tools() -> list[Any]:
    if GetHistoryTool is None:
        return []
    return [ExposedGetHistory(), ExposedSearchStatistics()]
