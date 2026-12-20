"""Runs one tool that Claude asked for, the same way for a voice turn and a text turn."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from . import last_target, preflight, turn_origin, untrusted, verify
from .const import DOMAIN, LOGGER, MAX_ATTEMPTS, RETRY_MARK
from .find_devices import FIND_TOOL, find_devices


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
            f"Not done: {reason}.{suggestions(hass, args, name)} Use one of these exact names (without any "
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
    on_behalf_of: str | None = None,
    origin: str | None = None,
) -> tuple[str, bool]:
    """Return (what Claude is told, is_error). ``on_behalf_of``: see ``access.async_check``.

    ``origin`` (``turn_origin``): a person speaks or types (the default), or the home itself wakes
    Claude (a timer that ended) or replays a schedule (always the case when ``on_behalf_of`` is set).
    """
    from homeassistant.helpers import llm

    from . import access, extra_tools, identity, models, recurrence, satellite_ctx, timer_controls, timer_extras, timers
    from .voice_tools import (
        COVER_TOOL,
        LOCK_TOOL,
        SWITCH_OFF_ALL,
        compact_result,
        TIMERS_TOOL,
        VALVE_TOOL,
        cover_tool,
        lock_tool,
        match_name,
        switch_off_all,
        valve_tool,
    )

    is_error = False
    before: dict[str, dict[str, Any]] | None = None  # photo of the devices an action may change
    done_ids = last_target.begin()  # entity ids the tool says it acted on
    origin = turn_origin.resolve(origin, on_behalf_of)
    untrusted.watch()  # a reading of the home that carries free text is noted while it is written (see below)
    try:
        real = tool_names.get(name, name)
        short = real.split("__")[-1]
        turn = turn_origin.enter(hass, origin, turn_id or turn_key, conv, name)
        # The one place where a call is checked before it runs (see preflight.py).
        outcome = await preflight.run(
            preflight.Call(
                hass, name, short, args, llm_context, turn_id, on_behalf_of, origin=origin, tool_names=tool_names,
                turn_key=turn_key,
            )
        )
        args = outcome.args
        if outcome.refusal and outcome.error:
            # A denial of rights is an attempt too: the third one in a turn tells Claude to stop asking. A
            # name that is not a tool, a hidden entity, an automatic turn or a rules file that cannot be read
            # are not rights (nobody asked twice: nothing the model says would change the answer).
            if (
                outcome.passed and outcome.passed[-1] in (preflight.ACCESS, preflight.CONFIRMATION)
                and access.RULES_DOWN not in outcome.refusal
            ):
                count = count_attempt(hass, turn_id or turn_key or conv or "", True)
                return outcome.refusal + (f" {retry_sentence(count)}" if count >= MAX_ATTEMPTS else ""), True
            return outcome.refusal, True
        if last_target.is_tracked(name, tool_names):
            before = last_target.snapshot(hass)
        if outcome.refusal:  # a "cannot be done" sentence: reported like any failed tool
            text = outcome.refusal
        elif name == SWITCH_OFF_ALL:
            text = await switch_off_all(hass, args)
        elif name == LOCK_TOOL:
            text = await lock_tool(hass, args, token)
        elif name == COVER_TOOL:
            text = await cover_tool(hass, args, token)
        elif name == VALVE_TOOL:
            text = await valve_tool(hass, args, token)
        elif name == FIND_TOOL:
            text = find_devices(hass, args)  # read only, live states
        elif name == identity.WHO_TOOL:
            text = await identity.async_who_is_speaking(hass, turn_id, llm_context)
        elif name == identity.PEOPLE_TOOL:
            text = await identity.async_list_people(hass)
        elif name == identity.PERMISSIONS_TOOL:
            text = await identity.async_get_permissions(hass, turn_id, llm_context, args)
        elif name == TIMERS_TOOL and timer_controls.handles(hass, args):
            text = await timer_controls.timer_control_tool(hass, args, llm_context)  # option: add time, pause, resume
        elif name == TIMERS_TOOL:
            text = await timers.timers_tool(hass, args)
        elif name == satellite_ctx.LISTEN_TOOL:
            text = satellite_ctx.request_relisten(hass, turn_id)  # option: reopen the microphone
        elif name == models.MODEL_TOOL:
            text = await models.model_tool(hass, args, turn_id or turn_key, turn)
        elif name == recurrence.SCHEDULES_TOOL:
            text = await recurrence.schedules_tool(hass, args, llm_context, turn_id, turn_key, turn)
        elif name == extra_tools.FORECAST_TOOL:
            text = await extra_tools.forecast_tool(hass, args)
        elif name == extra_tools.NOTIFY_TOOL:
            text = await extra_tools.notify_tool(hass, args)
        else:
            tid = None
            plan = outcome.notes.get("timer_plan")  # set by the limits step for a time of day
            if short == "schedule_command":
                # The confirmation may have taken seconds: a time of day counts from now, not from the limits step.
                args, plan = timer_extras.refresh_delay(args, plan)
                args, tid = timers.prepare_start(hass, args, org, conv, llm_context)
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
            last_target.touch(*last_target.success_ids(result))
            if tid and is_error:
                timers.forget(hass, tid)
            if tid and not is_error:
                text = (
                    f"Done: timer set for {timers.spoken_length(timers.total_seconds(args))}. When it "
                    "ends you are woken up in this same conversation with your instruction. Say it is set, "
                    f"briefly; do nothing else for it now. {timers.WAKE_NOTE}"
                )
                if plan:
                    text = timer_extras.done_text(plan)
            else:
                text = compact_result(hass, name, result, args)
                text = await verify.async_verify_action(
                    hass, short, result, text, lambda entity_id: match_name(hass, entity_id), before
                )
    except Exception as err:  # noqa: BLE001 - tell Claude, who can explain or retry
        LOGGER.warning("Tool %s failed: %s", name, err, exc_info=True)
        text, is_error = _failure_text(hass, name, args, err), True
    failed = is_error or text.startswith("Not done")
    attempts = count_attempt(hass, turn_id or turn_key or conv or "", failed)
    text = text.replace(RETRY_MARK, retry_sentence(attempts) if failed else "")
    text = last_target.annotate(
        hass, conv or turn_key, name, tool_names, args, text, before, done_ids, failed,
        lambda entity_id: match_name(hass, entity_id),
    )
    text = untrusted.mark_result(name, text, failed, limit=5900)  # outside text is data, not orders
    if untrusted.free_text_seen() and origin == turn_origin.HUMAN:  # what it read can steer the turn: no yes from it
        turn_origin.taint(hass, turn_id or turn_key)
    text = satellite_ctx.stamp_room(hass, llm_context, turn_id or turn_key, text)  # option: the room of the request
    LOGGER.debug("Tool %s(%s) -> %s", name, args, text[:300])
    text = await identity.async_stamp(hass, turn_id, llm_context, text[:5900])
    return text[:6000], is_error
