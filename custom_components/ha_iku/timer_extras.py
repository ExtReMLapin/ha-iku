"""Timers: absolute times of day ("at 11 pm") and persistence across Home Assistant restarts.

Home Assistant's timers only live in memory. This module keeps a copy of the pending ones in a
``Store`` of the plugin, and puts them back at startup:

- a timer still in the future is started again with the time that is left;
- a timer that ended a little while ago (``CATCH_UP_SECONDS``) is run now;
- an older one is given up, and a persistent notification says so.

It also turns a time of day (or a full date and time) into a delay, in the time zone of Home
Assistant, so that Claude does not have to compute it.
"""

from __future__ import annotations

import math
import re
import time
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, LOGGER

STORE_VERSION = 1
SAVE_DELAY = 1.0
DATA_STORE = f"{DOMAIN}_timer_store"
DATA_RESTORED = f"{DOMAIN}_timers_restored"

# A timer that ended while Home Assistant was off is still run if it is this late or less.
CATCH_UP_SECONDS = 600.0

NOTIFICATION_PREFIX = f"{DOMAIN}_timer_lost_"

_NAMED = {
    "noon": dtime(12, 0),
    "midi": dtime(12, 0),
    "midnight": dtime(0, 0),
    "minuit": dtime(0, 0),
}
_CLOCK = re.compile(r"^(\d{1,2})(?::(\d{1,2}))?(?::(\d{1,2}))?\s*(am|pm)?$")
_HOUR_WORD = re.compile(r"\s*(?:h|heures?|hours?|uhr)\s*(?=\d|$)")

LOST_TITLE = {"en": "Timer lost", "fr": "Minuteur perdu"}
LOST_TEXT = {
    "en": (
        "A timer was lost while Home Assistant was off: \"{what}\" (planned for {when}). "
        "It was too late to run it."
    ),
    "fr": (
        "Un minuteur a été perdu pendant l'arrêt de Home Assistant : « {what} » (prévu pour "
        "{when}). Il était trop tard pour l'exécuter."
    ),
}


# ---------------------------------------------------------------- absolute time


def _parse_clock(text: str) -> dtime:
    """"23:00", "23h", "7 h 30", "7:30 pm", "noon" -> a time of day. ValueError if it is none."""
    text = text.strip().lower()
    if text in _NAMED:
        return _NAMED[text]
    text = _HOUR_WORD.sub(":", text).replace(" ", "")
    text = re.sub(r"(am|pm)$", r" \1", text).strip().rstrip(":")
    match = _CLOCK.match(text)
    if not match:
        raise ValueError(text)
    hour, minute, second, meridiem = int(match[1]), int(match[2] or 0), int(match[3] or 0), match[4]
    if meridiem:
        if not 1 <= hour <= 12:
            raise ValueError(text)
        hour = hour % 12 + (12 if meridiem == "pm" else 0)
    if hour == 24 and minute == 0 and second == 0:
        hour = 0
    if hour > 23 or minute > 59 or second > 59:
        raise ValueError(text)
    return dtime(hour, minute, second)


def _utc(moment: datetime) -> datetime:
    # Two aware datetimes with the same tzinfo subtract as wall clocks: go through UTC.
    return moment.astimezone(timezone.utc)


def resolve_at(at: Any, now: datetime | None = None) -> dict[str, Any]:
    """The delay to a time of day, or to a full date and time, in the time zone of Home Assistant.

    Returns ``seconds`` (at least 1), ``target`` (aware local datetime) and ``tomorrow`` (the time
    of day had already passed today, so tomorrow was chosen). Raises ValueError with a sentence
    for Claude when ``at`` cannot be used.
    """
    now = dt_util.as_local(now) if now is not None else dt_util.now()
    text = str(at or "").strip()
    tomorrow = False
    parsed = dt_util.parse_datetime(text) if re.search(r"\d-\d", text) else None
    if parsed is not None:
        target = parsed if parsed.tzinfo else parsed.replace(tzinfo=now.tzinfo)
        if _utc(target) <= _utc(now):
            raise ValueError("that moment is already in the past")
    else:
        try:
            clock = _parse_clock(text)
        except ValueError:
            raise ValueError(
                f"\"{text}\" is not a time. Give 24-hour HH:MM (for example \"23:00\" or \"07:30\"), or a "
                "full date and time (for example \"2026-12-25T07:30\")"
            ) from None
        target = datetime.combine(now.date(), clock, tzinfo=now.tzinfo)
        if _utc(target) <= _utc(now):
            tomorrow = True
            target = datetime.combine(now.date() + timedelta(days=1), clock, tzinfo=now.tzinfo)
    target = dt_util.as_local(target)
    seconds = max(1, math.ceil((_utc(target) - _utc(now)).total_seconds()))
    return {"seconds": seconds, "target": target, "tomorrow": tomorrow, "today": now.date()}


def split_seconds(seconds: int) -> dict[str, int]:
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    return {k: v for k, v in (("hours", hours), ("minutes", minutes), ("seconds", secs)) if v}


def with_absolute_time(hass: Any, args: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None, str | None]:
    """Turn ``at`` into hours/minutes/seconds. Returns (args, plan or None, error or None)."""
    if not str(args.get("at") or "").strip():
        return args, None, None
    from .timers import total_seconds

    if total_seconds(args):
        return args, None, "Not done: give either a delay (hours, minutes, seconds) or a time of day (at), not both."
    try:
        plan = resolve_at(args["at"])
    except ValueError as err:
        return args, None, f"Not done: {err}."
    fixed = {k: v for k, v in args.items() if k not in ("at", "hours", "minutes", "seconds")}
    fixed.update(split_seconds(plan["seconds"]))
    return fixed, plan, None


def refresh_delay(
    args: dict[str, Any], plan: dict[str, Any] | None, now: datetime | None = None
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Count the delay of a time of day again, from its fixed target, just before the timer starts.

    ``with_absolute_time`` runs in the limits step, before the access and the phone confirmation,
    which can take seconds: the timer would then ring that much too late. A delay given by the
    user (no plan) is a delay, and stays as it is.
    """
    if not plan:
        return args, plan
    now = dt_util.as_local(now) if now is not None else dt_util.now()
    seconds = max(1, math.ceil((_utc(plan["target"]) - _utc(now)).total_seconds()))
    if seconds == plan["seconds"]:
        return args, plan
    fixed = {k: v for k, v in args.items() if k not in ("hours", "minutes", "seconds")}
    fixed.update(split_seconds(seconds))
    return fixed, {**plan, "seconds": seconds}


def done_text(plan: dict[str, Any]) -> str:
    """What Claude is told once a timer set with an absolute time is running."""
    from .timers import WAKE_NOTE, spoken_length

    target: datetime = plan["target"]
    clock = target.strftime("%H:%M")
    wait = spoken_length(plan["seconds"])
    if plan["tomorrow"]:
        when = f"{clock} tomorrow (in {wait}): that time had already passed today, so tell the user it is for tomorrow"
    elif target.date() == plan["today"]:
        when = f"{clock} today (in {wait})"
    else:
        when = f"{clock} on {target.date().isoformat()} (in {wait})"
    return (
        f"Done: timer set for {when}. When it ends you are woken up in this same conversation with "
        f"your instruction. Say it is set, briefly; do nothing else for it now. {WAKE_NOTE}"
    )


# ---------------------------------------------------------------- persistence


def _store(hass: Any) -> Store:
    store = hass.data.get(DATA_STORE)
    if store is None:
        store = hass.data[DATA_STORE] = Store(hass, STORE_VERSION, f"{DOMAIN}.timers")
    return store


def snapshot(hass: Any) -> dict[str, Any]:
    """The pending timers, as they are saved. A timer that Home Assistant no longer has is left out."""
    from . import timers

    now = time.time()
    live = {tid for tid, _ha, _timer in timers._live(hass)} if timers._manager(hass) else None
    out = []
    for tid, record in hass.data.get(timers.DATA_TIMERS, {}).items():
        if (record.get("due", 0) <= now and not record.get("paused")) or (live is not None and tid not in live):
            continue
        item = {"id": tid}
        for key, value in record.items():
            if isinstance(value, (str, int, float)) or value is None:
                item[key] = value
        out.append(item)
    return {"timers": out}


def schedule_save(hass: Any) -> None:
    """Write the pending timers soon (several changes in a row make one write)."""
    try:
        _store(hass).async_delay_save(lambda: snapshot(hass), SAVE_DELAY)
    except Exception:  # noqa: BLE001 - losing a copy must never break a timer
        LOGGER.debug("Could not schedule the save of the timers", exc_info=True)


def _agent_id(hass: Any, record: dict[str, Any]) -> str | None:
    if isinstance(record.get("agent_id"), str) and record["agent_id"]:
        return record["agent_id"]
    for entry in er.async_get(hass).entities.values():
        if entry.platform == DOMAIN and entry.domain == "conversation":
            return entry.entity_id
    return None


def _notify_lost(hass: Any, record: dict[str, Any]) -> None:
    from homeassistant.components import persistent_notification

    lang = "fr" if str(getattr(hass.config, "language", "en")).startswith("fr") else "en"
    when = dt_util.as_local(dt_util.utc_from_timestamp(float(record.get("due") or 0))).strftime("%Y-%m-%d %H:%M")
    persistent_notification.async_create(
        hass,
        LOST_TEXT[lang].format(what=record.get("instruction") or "", when=when),
        title=LOST_TITLE[lang],
        notification_id=f"{NOTIFICATION_PREFIX}{record.get('id')}",
    )


async def async_restore(hass: Any) -> None:
    """Put the saved timers back, once per run of Home Assistant (a reload of the entry does not repeat it)."""
    if hass.data.get(DATA_RESTORED):
        return
    hass.data[DATA_RESTORED] = True
    try:
        await _async_restore(hass)
    except Exception:  # noqa: BLE001 - the integration must still start
        LOGGER.warning("Could not restore the timers", exc_info=True)


async def _async_restore(hass: Any) -> None:
    from . import timers

    items = (await _store(hass).async_load() or {}).get("timers") or []
    manager = timers._manager(hass)
    if not items:
        return
    if manager is None:
        LOGGER.warning("The timers of the previous run cannot be restored: no timer service")
        return
    registry: dict[str, dict[str, Any]] = hass.data.setdefault(timers.DATA_TIMERS, {})
    already = {tid for tid, _ha, _timer in timers._live(hass)}
    now = time.time()
    back = late = lost = 0
    for item in items:
        tid = str(item.get("id") or "")
        if not re.fullmatch(r"[0-9a-f]{8}", tid) or tid in already:
            continue
        record = {k: v for k, v in item.items() if k != "id"}
        left = float(record.get("due") or 0) - now
        if record.get("paused"):  # paused when Home Assistant stopped: put back paused, with its time left
            left = float(record.get("left") or 1)
        if left > 0:
            seconds = math.ceil(left)
        elif -left <= CATCH_UP_SECONDS:
            seconds = 1  # just over: run it now
        else:
            _notify_lost(hass, item)
            lost += 1
            continue
        record["due"] = now + seconds
        try:
            ha_id = manager.start_timer(
                record.get("device_id"),
                None,
                None,
                seconds,
                language=record.get("language") or hass.config.language,
                conversation_command=f"[timer {tid}] {record.get('instruction') or timers.DEFAULT_INSTRUCTION}",
                conversation_agent_id=_agent_id(hass, record),
            )
            if record.get("paused"):
                await manager.async_pause_timer(ha_id)
        except Exception:  # noqa: BLE001 - one bad record must not stop the others
            LOGGER.warning("Timer %s could not be restored", tid, exc_info=True)
            _notify_lost(hass, item)
            lost += 1
            continue
        registry[tid] = record
        if left > 0:
            back += 1
        else:
            late += 1
    LOGGER.info("Timers restored: %s running again, %s run late, %s given up", back, late, lost)
    schedule_save(hass)
