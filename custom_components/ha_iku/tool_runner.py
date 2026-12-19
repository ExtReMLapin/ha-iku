"""Runs one tool that Claude asked for, the same way for a voice turn and a text turn."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from .const import DOMAIN, LOGGER, MAX_ATTEMPTS, RETRY_MARK

# The device list shows "Name (also: alias, alias)". Claude sometimes copies the whole line
# as the name, which matches nothing: keep the first name only.
_ALIAS_SUFFIX = " (also: "


def _failure_text(hass: HomeAssistant, name: str, args: dict[str, Any], err: Exception) -> str:
    """What Claude is told when a tool raised: enough to correct itself once, like a coding agent.

    A name that matches nothing comes with the names that exist. Any other error is shown
    in short, and Claude may change what it asked once before it gives up.
    """
    from homeassistant.helpers import intent

    from .voice_tools import suggestions

    reason = str(err).strip().splitlines()[0][:200] if str(err).strip() else type(err).__name__
    if isinstance(err, intent.IntentError):
        return (
            f"Not done: {reason}.{suggestions(hass, args)} Use one of these exact names (without any "
            f"'(also: ...)' part). {RETRY_MARK}"
        )
    return (
        f"Not done: the action failed ({reason}). If a different name, room or value could work, "
        f"correct it and try again. {RETRY_MARK}"
    )


ATTEMPT_WINDOW = 90.0  # seconds: failures this far apart are not the same effort


def count_attempt(hass: HomeAssistant, key: str, failed: bool) -> int:
    """Failures in a row for this turn (0 after a success); a quiet gap starts over."""
    import time

    store: dict[str, tuple[int, float]] = hass.data.setdefault(f"{DOMAIN}_attempts", {})
    now = time.monotonic()
    count, seen = store.get(key, (0, now))
    if not failed:
        store.pop(key, None)
        return 0
    count = 1 if now - seen > ATTEMPT_WINDOW else count + 1
    store[key] = (count, now)
    for old in [k for k, (_, t) in store.items() if now - t > ATTEMPT_WINDOW * 4]:
        store.pop(old, None)
    return count


def retry_sentence(count: int) -> str:
    """Where the turn stands, for Claude. The retries are silent: no message between attempts."""
    if count < MAX_ATTEMPTS:
        return (
            f"This was attempt {count} of {MAX_ATTEMPTS}: correct what you can and try again, "
            "without saying anything yet."
        )
    return f"{MAX_ATTEMPTS} attempts failed: stop, and say briefly that you could not."


def clean_device_names(args: dict[str, Any]) -> dict[str, Any]:
    """Drop the "(also: ...)" part that was copied from the device list into a name."""
    fixed = dict(args)
    for key in ("name", "area", "floor"):
        value = fixed.get(key)
        if isinstance(value, str) and _ALIAS_SUFFIX in value:
            fixed[key] = value.split(_ALIAS_SUFFIX, 1)[0].strip()
    return fixed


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
            args, refused = guard_generic_call(hass, short, clean_device_names(args))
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
        text, is_error = _failure_text(hass, name, args, err), True
    failed = is_error or text.startswith("Not done")
    attempts = count_attempt(hass, turn_id or turn_key or conv or "", failed)
    text = text.replace(RETRY_MARK, retry_sentence(attempts) if failed else "")
    LOGGER.debug("Tool %s(%s) -> %s", name, args, text[:300])
    text = await identity.async_stamp(hass, turn_id, llm_context, text[:5900])
    return text[:6000], is_error
