"""Scheduled actions: one action at a date and time, or repeating ("every evening at 22:00").

The ``manage_schedules`` tool (create, list, cancel) keeps small structured records in a private
``Store``; a Home Assistant timer per record fires them. At the time the plugin replays the
action itself with ``tool_runner.async_execute_tool``: no request to claude.ai, no cookie, no
voice. So the replay goes through the same checks as a spoken order, every time: the access
rules, the guard that keeps ``turn_on`` away from locks, and the check of the state afterwards.

Design rules:

- A record holds a structured action from a short allow-list (turn on/off, turn everything off,
  lock, close shutters). Opening and unlocking are never scheduled: nobody is there to say yes.
- A device is stored by entity id and a room by area id, then turned back into the CURRENT names
  at each run: a renamed device or room changes nothing. A device that is gone makes the run fail;
  the code never replaces it with another one, and it never picks a device when several fit.
- Creating takes two turns, like ``set_model`` for a heavy model: the first call only says what
  would be saved (time, days, devices) and the same request must come again in the NEXT human turn
  of the same conversation (``turn_origin``: a timer that wakes Claude up is never that turn). A
  text found on a web page cannot create a schedule on its own. With a ``confirmed`` rule on
  ``manage_schedules`` in ``claude_access.yaml`` the phone of a person present is asked once more,
  at the yes, just before the schedule is saved (the first call rings nobody). There is also a volume
  limit and a notification on the phones. Cancelling several schedules is different: there the phone
  IS the yes (``turn_origin.approved_on_phone``): one call, verified.
- At run time nobody speaks: the speaker is the person who created it (``on_behalf_of`` of
  ``access.async_check``). The rights are checked again each time, so they can be taken away.
- A run that is more than ``CATCH_UP_SECONDS`` late (Home Assistant was off, the machine slept)
  is skipped and written in the logbook. A record that fails ``MAX_FAILURES`` times in a row is
  switched off, with a Repair. Nothing is ever deleted behind the user's back: cancelling more
  than one schedule, or one that secures the home (lock, shutters), takes two turns like creating,
  and goes through the access check of the action that would no longer run.
- A run is never lost silently: whatever goes wrong (the tools are not there, the device is
  gone, an unexpected error) ends as a failure that is written down, notified and counted. A
  one-off is removed only after its run has ended, and the moment of a run is saved after it.
- A device is followed by the identity the entity registry gives it (``unique_id``), not only by
  its entity id: another device that takes over the entity id is not the same device.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from collections.abc import Callable
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any

from homeassistant.const import EVENT_LOGBOOK_ENTRY
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import capabilities, turn_origin
from .const import DOMAIN, LOGGER, MAX_ATTEMPTS

SCHEDULES_TOOL = "manage_schedules"
STORE_VERSION = 1
DATA_SCHEDULER = f"{DOMAIN}_scheduler"
DATA_CREATED = f"{DOMAIN}_schedule_created"
DATA_WORDS = f"{DOMAIN}_schedule_domain_words"
EVENT_RUN = f"{DOMAIN}_recurrence_run"
EVENT_CHANGED = f"{DOMAIN}_recurrence_changed"

MAX_RECORDS = 20
MAX_CREATED_PER_HOUR = 5
CONFIRM_WINDOW = 180.0  # the same request must come again within this time, in a later turn
CATCH_UP_SECONDS = 600.0  # a run later than this is skipped
MAX_FAILURES = 3  # in a row, then the record is switched off
LISTED_DEVICES = 8

# Replayable actions: what -> (tool of Claude, fixed arguments). Everything else is refused, when
# creating and again when running (the Store can be edited by hand).
ACTIONS: dict[str, tuple[str, dict[str, Any]]] = {
    "turn_on": ("turn_on", {}),
    "turn_off": ("turn_off", {}),
    "turn_off_everything": ("turn_off_everything", {}),
    # The tools of the entrances are read from the capabilities table (the domain is the key).
    "lock": (capabilities.tools_of("lock")[0], {"action": "lock"}),
    "close": (capabilities.tools_of("cover")[0], {"action": "close"}),
}
NEVER = {
    "unlock": "unlocking",
    "open": "opening",
}

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_ID = re.compile(r"^[0-9a-f]{8}$")
_ENTITY = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
_TIME = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

SCHEDULES_SPEC = {
    "name": SCHEDULES_TOOL,
    "description": (
        "Schedule a home action at a set time, once or repeating, without waking you up: \"every evening "
        "at 10 pm turn off the living room\", \"tomorrow at 7 close the shutters\". Actions: turn_on, "
        "turn_off, turn_off_everything, lock, close (shutters). Unlocking and opening can never be "
        "scheduled. Also lists or cancels schedules. Nothing is saved until the user has heard it and said "
        "yes: the first create call answers with what to read back; after their yes in a later message, "
        "call create again with exactly the same parameters."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["create", "list", "cancel"]},
            "what": {"type": "string", "enum": list(ACTIONS)},
            "time": {"type": "string", "description": "24-hour HH:MM, home time zone."},
            "repeat": {"type": "string", "enum": ["once", "daily"], "description": "daily with days: only those days."},
            "days": {"type": "array", "items": {"type": "string", "enum": list(DAYS)}},
            "date": {"type": "string", "description": "Once only, YYYY-MM-DD; leave out for the next such time."},
            "name": {"type": "string", "description": "Exact device name from the device list."},
            "area": {"type": "string", "description": "Room, when no name is given."},
            "domain": {"type": "array", "items": {"type": "string"}, "description": "turn_on/turn_off with area: device types."},
            "except_areas": {"type": "array", "items": {"type": "string"}, "description": "turn_off_everything: rooms to spare."},
            "include_media": {"type": "boolean"},
            "include_plugs": {"type": "boolean"},
            "match": {"type": "string", "description": "cancel: a word of the schedule, its HH:MM, or \"all\"."},
        },
        "required": ["action"],
    },
}


# ------------------------------------------------------------------------------------ texts

TEXTS = {
    "en": {
        "verbs": {
            "turn_on": "turn on", "turn_off": "turn off", "turn_off_everything": "turn everything off",
            "lock": "lock", "close": "close the shutters of",
        },
        "everything": "turn everything off",
        "spare": "except {rooms}", "media": "media players too", "plugs": "plugs too",
        "room": "room {area}", "daily": "every day at {t}",
        "days": "every {days} at {t}", "once": "once, {day} at {t}",
        "today": "today", "tomorrow": "tomorrow",
        "weekdays": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
        "created_title": "Action scheduled by Claude",
        "created": "Claude scheduled: {when}, {what}.",
        "failed_title": "Scheduled action not done",
        "failed": "{when}, {what}: not done ({reason}).",
        "off": "{when}, {what}: switched off after {n} failures in a row ({reason}).",
        "j_ok": "{when}, {what}: done",
        "j_failed": "{when}, {what}: not done ({reason})",
        "j_skipped": "{when}, {what}: skipped, it was {late} minutes late (Home Assistant was off or asleep)",
        "j_missed": "missed, Home Assistant was off or asleep",
        "gone": "the device is gone", "bad": "invalid entry in the saved schedules",
        # The reasons a run fails, by key (see ``Reason``). English is the text kept in the record and
        # told to Claude; the others are what the user reads in notifications, logbook and Repairs.
        "reasons": {
            "gone_device": "the device does not exist any more or is no longer exposed to the assistant",
            "gone_room": "the room does not exist any more",
            "gone_ambiguous": "several devices are now called {name}",
            "gone_replaced": "the device is not the same any more: another device took its identifier",
            "tools_unavailable": "the assistant's tools are not available (the Claude integration is not loaded)",
            "no_confirmer": "this action needs an approval on a phone and the approval service is not loaded",
            "rules_unreadable": "the access rules file cannot be read",
            "approvals_paused": "approval requests to the phone are paused for a moment (too many were sent)",
            "not_identified": "the voice could not be identified in time",
            "not_recognised": "the person is not recognised",
            "not_allowed": "this person is not allowed to do this",
            "not_approved": "nobody approved it on the phone in time",
            "no_detail": "no detail",
        },
    },
    "fr": {
        "verbs": {
            "turn_on": "allumer", "turn_off": "éteindre", "turn_off_everything": "tout éteindre",
            "lock": "verrouiller", "close": "fermer les volets de",
        },
        "everything": "tout éteindre",
        "spare": "sauf {rooms}", "media": "lecteurs multimédia inclus", "plugs": "prises incluses",
        "room": "la pièce {area}", "daily": "tous les jours à {t}",
        "days": "chaque {days} à {t}", "once": "une fois, {day} à {t}",
        "today": "aujourd'hui", "tomorrow": "demain",
        "weekdays": ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"],
        "created_title": "Action programmée par Claude",
        "created": "Claude a programmé : {when}, {what}.",
        "failed_title": "Action programmée non faite",
        "failed": "{when}, {what} : non fait ({reason}).",
        "off": "{when}, {what} : désactivée après {n} échecs de suite ({reason}).",
        "j_ok": "{when}, {what} : fait",
        "j_failed": "{when}, {what} : non fait ({reason})",
        "j_skipped": "{when}, {what} : sautée, {late} minutes de retard (Home Assistant était éteint ou en veille)",
        "j_missed": "manquée, Home Assistant était éteint ou en veille",
        "gone": "l'appareil n'existe plus", "bad": "entrée invalide dans les programmations enregistrées",
        "reasons": {
            "gone_device": "l'appareil n'existe plus ou n'est plus exposé à l'assistant",
            "gone_room": "la pièce n'existe plus",
            "gone_ambiguous": "plusieurs appareils s'appellent maintenant {name}",
            "gone_replaced": "l'appareil n'est plus le même : un autre appareil a repris son identifiant",
            "tools_unavailable": "les outils de l'assistant ne sont pas disponibles (l'intégration Claude n'est pas chargée)",
            "no_confirmer": "cette action demande une approbation sur un téléphone et le service d'approbation n'est pas chargé",
            "rules_unreadable": "le fichier des règles d'accès est illisible",
            "approvals_paused": "les demandes d'approbation au téléphone sont en pause un moment (trop ont été envoyées)",
            "not_identified": "la voix n'a pas pu être identifiée à temps",
            "not_recognised": "la personne n'est pas reconnue",
            "not_allowed": "cette personne n'a pas le droit de faire cela",
            "not_approved": "personne n'a approuvé sur le téléphone à temps",
            "no_detail": "sans détail",
        },
    },
}


def _lang(hass: HomeAssistant) -> str:
    return "fr" if str(getattr(hass.config, "language", "en")).startswith("fr") else "en"


def _clock(hhmm: str, lang: str) -> str:
    hour, minute = hhmm.split(":")
    if lang == "fr":
        return f"{int(hour)} h" if minute == "00" else f"{int(hour)} h {minute}"
    return hhmm


# ------------------------------------------------------------------------------ the clock


def _now() -> datetime:
    return dt_util.utcnow()


def _slot(hhmm: str, day: date) -> datetime:
    """The moment (UTC) of a wall-clock time on a day, in the time zone of Home Assistant.

    A time that does not exist (2:30 when the clocks go forward) is the valid moment after it; a
    time that happens twice (when they go back) is the first one, so it runs once.
    """
    hour, minute = int(hhmm[:2]), int(hhmm[3:])
    return datetime.combine(day, dtime(hour, minute), tzinfo=dt_util.get_default_time_zone()).astimezone(timezone.utc)


def _local_date(moment: datetime) -> date:
    return moment.astimezone(dt_util.get_default_time_zone()).date()


def _on_day(rec: dict[str, Any], day: date) -> bool:
    return rec["days"] is None or day.weekday() in rec["days"]


def next_run(rec: dict[str, Any], after: datetime) -> datetime | None:
    """The first run strictly after ``after`` (UTC), or None (a one-off that is over)."""
    if rec["date"]:
        slot = _slot(rec["time"], date.fromisoformat(rec["date"]))
        return slot if slot > after else None
    first = _local_date(after)
    for offset in range(9):
        day = first + timedelta(days=offset)
        if _on_day(rec, day) and (slot := _slot(rec["time"], day)) > after:
            return slot
    return None


def last_due(rec: dict[str, Any], now: datetime) -> datetime | None:
    """The latest run that should already have happened (at or before ``now``)."""
    if rec["date"]:
        slot = _slot(rec["time"], date.fromisoformat(rec["date"]))
        return slot if slot <= now else None
    first = _local_date(now)
    for offset in range(9):
        day = first - timedelta(days=offset)
        if _on_day(rec, day) and (slot := _slot(rec["time"], day)) <= now:
            return slot
    return None


def _day_word(moment: datetime, now: datetime, lang: str) -> str:
    day, today = _local_date(moment), _local_date(now)
    if day == today:
        return TEXTS[lang]["today"]
    if day == today + timedelta(days=1):
        return TEXTS[lang]["tomorrow"]
    return day.isoformat()


def when_text(rec: dict[str, Any], lang: str = "en") -> str:
    texts = TEXTS[lang]
    clock = _clock(rec["time"], lang)
    if rec["date"]:
        day = date.fromisoformat(rec["date"])
        return texts["once"].format(day=day.isoformat(), t=clock)
    if rec["days"] is None:
        return texts["daily"].format(t=clock)
    return texts["days"].format(days=", ".join(texts["weekdays"][d] for d in rec["days"]), t=clock)


def when_text_relative(rec: dict[str, Any], now: datetime, lang: str = "en") -> str:
    """Like ``when_text`` but a one-off says today / tomorrow, as people speak."""
    if not rec["date"]:
        return when_text(rec, lang)
    slot = _slot(rec["time"], date.fromisoformat(rec["date"]))
    return TEXTS[lang]["once"].format(day=_day_word(slot, now, lang), t=_clock(rec["time"], lang))


# --------------------------------------------------------------------------------- records


def _domains_for(what: str) -> list[str]:
    """The domains an action may be replayed on, read from the capabilities table (scenes and
    scripts, which run instead of switching, are not in it)."""
    own = capabilities.tool_domains().get(ACTIONS.get(what, ("",))[0])  # lock -> lock, close -> cover (their own tools)
    return list(own) if own else list(capabilities.REPLAYABLE_DOMAINS)


def clean_action(raw: Any) -> dict[str, Any] | None:
    """The action of a record, in its exact stored shape, or None when it is not replayable."""
    if not isinstance(raw, dict) or raw.get("what") not in ACTIONS:
        return None
    what = raw["what"]
    if what == "turn_off_everything":
        areas = raw.get("except_area_ids") or []
        if not isinstance(areas, list) or not all(isinstance(a, str) and a for a in areas):
            return None
        return {
            "what": what, "except_area_ids": sorted(set(areas)),
            "include_media": raw.get("include_media") is True, "include_plugs": raw.get("include_plugs") is True,
        }
    entity_id, area_id = raw.get("entity_id"), raw.get("area_id")
    allowed = _domains_for(what)
    if (entity_id is None) == (area_id is None):
        return None  # exactly one target
    if entity_id is not None:
        if not isinstance(entity_id, str) or not _ENTITY.match(entity_id) or entity_id.split(".")[0] not in allowed:
            return None
        action = {"what": what, "entity_id": entity_id}
        if "unique_id" in raw:  # absent: a record from before the identity was kept, adopted at its next run
            if raw["unique_id"] is not None and not isinstance(raw["unique_id"], str):
                return None
            action["unique_id"] = raw["unique_id"] or None
        return action
    if not isinstance(area_id, str) or not area_id:
        return None
    action: dict[str, Any] = {"what": what, "area_id": area_id}
    if what in ("turn_on", "turn_off"):
        domains = raw.get("domains")
        if not isinstance(domains, list) or not domains or not all(d in allowed for d in domains):
            return None
        action["domains"] = sorted(set(domains))
    return action


def clean_record(raw: Any) -> dict[str, Any] | None:
    """A record from the Store (or a new one), checked and rebuilt field by field; None if invalid."""
    try:
        if not isinstance(raw, dict) or not _ID.match(str(raw.get("id"))) or not _TIME.match(str(raw.get("time"))):
            return None
        days = raw.get("days")
        if days is not None:
            if not isinstance(days, list) or not days or not all(isinstance(d, int) and 0 <= d <= 6 for d in days):
                return None
            days = sorted(set(days))
        when = raw.get("date")
        if when is not None:
            when = date.fromisoformat(str(when)).isoformat()
            if days is not None:
                return None
        action = clean_action(raw.get("action"))
        if action is None:
            return None
        by = raw.get("created_by")
        last = raw.get("last_run")
        return {
            "id": raw["id"], "enabled": raw.get("enabled", True) is True, "time": raw["time"], "days": days,
            "date": when, "action": action, "created": float(raw.get("created") or 0),
            "created_by": by if isinstance(by, str) and by else None,
            "last_run": float(last) if isinstance(last, (int, float)) else None,
            "last_result": str(raw["last_result"])[:200] if raw.get("last_result") else None,
            "failures": int(raw.get("failures") or 0),
            "off_reason": str(raw["off_reason"])[:200] if raw.get("off_reason") else None,
        }
    except (TypeError, ValueError, KeyError):
        return None


class Reason(str):
    """Why a run failed: the English text (kept in the record, told to Claude) that also knows its
    key in ``TEXTS[lang]["reasons"]``, so that the user reads it in their own language.

    ``transient`` is for a cause outside the record (the assistant's tools are not loaded): it is
    reported, but it does not count towards switching the record off.
    """

    key: str | None
    params: dict[str, Any]
    transient: bool

    def __new__(cls, text: str, key: str | None = None, transient: bool = False, **params: Any) -> "Reason":
        obj = super().__new__(cls, text)
        obj.key, obj.params, obj.transient = key, params, transient
        return obj


# What the access layer and the confirmer say when they refuse (English sentences for Claude, with
# no code of their own): the fragment to find, and the key of its translation. The first match wins.
COMMON_REASONS = (
    ("could not be identified in time", "not_identified"),
    ("not recognised", "not_recognised"),
    ("not allowed", "not_allowed"),
    ("may not do this", "not_allowed"),
    ("nobody approved", "not_approved"),
)


def reason_of(text: str) -> Reason:
    """A ``Reason`` for a failure text: the key of a common refusal when it is one, else the text itself."""
    if isinstance(text, Reason):
        return text
    low = text.casefold()
    return Reason(text, next((key for fragment, key in COMMON_REASONS if fragment in low), None))


def reason_text(reason: str, lang: str) -> str:
    """The reason in the language of the user; English, and any reason we have no key for, as it is."""
    key = getattr(reason, "key", None)
    sentence = TEXTS[lang]["reasons"].get(key) if key else None
    if not sentence or lang == "en":
        return str(reason)
    return sentence.format(**getattr(reason, "params", {}))


def make_reason(key: str, transient: bool = False, **params: Any) -> Reason:
    """The ``Reason`` of a key of ``TEXTS[lang]["reasons"]``, with its English text."""
    return Reason(TEXTS["en"]["reasons"][key].format(**params), key, transient, **params)


class Gone(Exception):
    """The target of a record does not exist (any more): the run fails, nothing else is touched."""

    def __init__(self, key: str, **params: Any) -> None:
        self.reason = make_reason(key, **params)
        super().__init__(str(self.reason))


def _unique_id(hass: HomeAssistant, entity_id: str) -> str | None:
    """The identity the entity registry gives a device (it survives a rename of the entity id), or
    None for an entity that has no registry entry."""
    entry = er.async_get(hass).async_get(entity_id)
    unique = getattr(entry, "unique_id", None) if entry is not None else None
    return unique if isinstance(unique, str) and unique else None


def _area_name(hass: HomeAssistant, area_id: str) -> str:
    area = ar.async_get(hass).async_get_area(area_id)
    if area is None:
        raise Gone("gone_room")
    return area.name


def resolve_call(hass: HomeAssistant, action: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The tool and the arguments of a record, with the names the home has NOW.

    Raises Gone when the device or the room cannot be found any more, or when a name became
    ambiguous: the code stops there, it never chooses another device.
    """
    from .voice_tools import find_entities, match_name

    tool, args = ACTIONS[action["what"]][0], dict(ACTIONS[action["what"]][1])
    if action["what"] == "turn_off_everything":
        args["except_areas"] = [_area_name(hass, a) for a in action["except_area_ids"]]
        args["include_media"], args["include_plugs"] = action["include_media"], action["include_plugs"]
        return tool, args
    if "entity_id" in action:
        entity_id = action["entity_id"]
        name = match_name(hass, entity_id) if hass.states.get(entity_id) else None
        found = find_entities(hass, set(_domains_for(action["what"])), name) if name else []
        if entity_id not in found:
            raise Gone("gone_device")
        if len(found) > 1:
            raise Gone("gone_ambiguous", name=name)
        current = _unique_id(hass, entity_id)
        if "unique_id" not in action:
            action["unique_id"] = current  # a record from before the identity was kept: adopt it, once
        elif action["unique_id"] != current:
            raise Gone("gone_replaced")
        return tool, {**args, "name": name}
    args["area"] = _area_name(hass, action["area_id"])
    if "domains" in action:
        args["domain"] = list(action["domains"])
    return tool, args


def describe(hass: HomeAssistant, action: dict[str, Any], lang: str = "en") -> str:
    """The action in words, with the names the home has now (nothing stored but ids)."""
    texts = TEXTS[lang]
    what = action["what"]
    if what == "turn_off_everything":
        parts = [texts["everything"]]
        if action["except_area_ids"]:
            names = []
            for area_id in action["except_area_ids"]:
                area = ar.async_get(hass).async_get_area(area_id)
                names.append(area.name if area else area_id)
            parts.append(texts["spare"].format(rooms=", ".join(names)))
        parts += [texts["media"]] * action["include_media"] + [texts["plugs"]] * action["include_plugs"]
        return ", ".join(parts)
    if "entity_id" in action:
        from .voice_tools import match_name

        target = match_name(hass, action["entity_id"]) if hass.states.get(action["entity_id"]) else action["entity_id"]
    else:
        area = ar.async_get(hass).async_get_area(action["area_id"])
        target = texts["room"].format(area=area.name if area else action["area_id"])
        if "domains" in action:
            target += f" ({', '.join(domain_word(hass, d, lang) for d in action['domains'])})"
    return f"{texts['verbs'][what]} {target}"


async def async_load_domain_words(hass: HomeAssistant) -> None:
    """The names Home Assistant itself gives its device types in the language of the home ("light"
    is "Lumière"), for what is said to the user. Read from its own translations, for the domains of
    the capabilities table: no list of ours. Without them (English, or a failure) the domain is said as it is."""
    lang = _lang(hass)
    if lang == "en" or lang in hass.data.get(DATA_WORDS, {}):
        return
    from homeassistant.helpers import translation

    words: dict[str, str] = {}
    try:
        found = await translation.async_get_translations(hass, lang, "title", list(capabilities.TABLE))
        for domain in capabilities.TABLE:
            title = found.get(f"component.{domain}.title")
            if isinstance(title, str) and title.strip():
                words[domain] = title.strip().lower()
    except Exception:  # noqa: BLE001 - a nicety: the raw domain is still understood
        LOGGER.debug("Could not read the names of the device types", exc_info=True)
    hass.data.setdefault(DATA_WORDS, {})[lang] = words


def domain_word(hass: HomeAssistant, domain: str, lang: str) -> str:
    """A device type in words (``async_load_domain_words`` has read them); English keeps the domain."""
    words = hass.data.get(DATA_WORDS) if lang != "en" else None
    return words.get(lang, {}).get(domain, domain) if isinstance(words, dict) else domain


# -------------------------------------------------------------------------- the scheduler


def _short_reason(text: str) -> str:
    """The reason of a failed result, without the retry sentences meant for the model."""
    from .tool_runner import retry_sentence

    for sentence in (retry_sentence(1), retry_sentence(MAX_ATTEMPTS)):
        text = text.replace(sentence, "")
    text = re.sub(r"^\s*Not done:\s*", "", text.strip())
    return (text.split(". ")[0].strip().rstrip(".") or "no detail")[:160]


class Scheduler:
    """The records, their timers, and the run of one record."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.store: Store = Store(hass, STORE_VERSION, f"{DOMAIN}.recurrences")
        self.records: dict[str, dict[str, Any]] = {}
        self.invalid: list[Any] = []
        self.loaded = False
        self._timers: dict[str, Callable[[], None]] = {}
        self._stops: list[Callable[[], None]] = []
        self._load_lock = asyncio.Lock()

    # ---- storage

    async def async_load(self) -> None:
        async with self._load_lock:  # two callers at once read the Store once
            if self.loaded:
                return
            # ``loaded`` is set only after a good read: a failed read (the disk) raises, nothing is
            # marked as loaded, and the first save can never overwrite the records that were not read.
            data = await self.store.async_load()
            items = data.get("items") if isinstance(data, dict) else None
            self.invalid = list(data.get("invalid") or []) if isinstance(data, dict) else []
            for raw in items or []:
                rec = clean_record(raw)
                if rec is None:
                    self.invalid.append(raw)
                else:
                    self.records[rec["id"]] = rec
            self.loaded = True
        await async_load_domain_words(self.hass)
        if self.invalid:
            LOGGER.warning("%s scheduled action(s) in the Store are invalid and will never run", len(self.invalid))
            self._issue("invalid", TEXTS[_lang(self.hass)]["bad"], str(len(self.invalid)))

    async def async_save(self) -> None:
        await self.store.async_save({"items": list(self.records.values()), "invalid": self.invalid})

    # ---- timers

    def start(self) -> Callable[[], None]:
        """Arm the timers now and run what was missed once Home Assistant has started; returns the stop.

        Starting twice (the entry is set up again) replaces the first start: nothing is listened to twice.
        """
        self.stop()
        self._stops.append(async_at_started(self.hass, self._async_started))
        self._stops.append(self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._on_registry))
        return self.stop

    def stop(self) -> None:
        for stop in self._stops:
            stop()
        self._stops.clear()
        for rid in list(self._timers):
            self._disarm(rid)

    async def _async_started(self, _hass: HomeAssistant) -> None:
        now = _now()
        recs = [r for r in self.records.values() if r["enabled"]]
        for rec in recs:
            try:
                self._arm(rec)
            except Exception:  # noqa: BLE001 - one bad record must not keep the others from being armed
                LOGGER.warning("Scheduled action %s could not be armed", rec["id"], exc_info=True)
        for rec in recs:
            try:
                prev = last_due(rec, now)
                if prev is not None and prev.timestamp() > max(rec["last_run"] or 0, rec["created"]):
                    await self.async_fire(rec["id"], prev.timestamp())
            except Exception:  # noqa: BLE001 - nor from being made up
                LOGGER.warning("Scheduled action %s could not be made up", rec["id"], exc_info=True)

    def _disarm(self, rid: str) -> None:
        stop = self._timers.pop(rid, None)
        if stop is not None:
            stop()

    def _arm(self, rec: dict[str, Any]) -> None:
        self._disarm(rec["id"])
        due = next_run(rec, max(_now(), datetime.fromtimestamp(rec["last_run"] or 0, timezone.utc)))
        if due is None or not rec["enabled"]:
            return
        rid, stamp = rec["id"], due.timestamp()

        async def _fire(_when: datetime) -> None:
            await self.async_fire(rid, stamp)

        self._timers[rid] = async_track_point_in_utc_time(self.hass, _fire, due)

    @callback
    def _on_registry(self, event: Event) -> None:
        """A device whose entity id changed is the same device: follow it."""
        data = event.data
        old, new = data.get("old_entity_id"), data.get("entity_id")
        if data.get("action") != "update" or not old or not new or old == new:
            return
        changed = False
        for rec in self.records.values():
            if rec["action"].get("entity_id") == old:
                rec["action"]["entity_id"] = new
                changed = True
        if changed:
            self.hass.async_create_task(self.async_save())

    # ---- a run

    async def async_fire(self, rid: str, due: float) -> None:
        """Run the record for its scheduled moment ``due`` (a timestamp), once.

        Whatever happens, the run ends as a result that is written down. The moment is marked as run
        in memory at once (so that no second run of it starts), and saved only after the run; a
        one-off is removed only after its run has ended.
        """
        rec = self.records.get(rid)
        if rec is None or not rec["enabled"] or due <= (rec["last_run"] or 0):
            return  # cancelled, off, or this moment was already handled (reload, restart)
        now = _now()
        previous = rec["last_run"]
        rec["last_run"] = due
        once = rec["date"] is not None
        try:
            if once:
                self._disarm(rid)
            else:
                self._arm(rec)
        except Exception:  # noqa: BLE001 - the run itself still happens
            LOGGER.warning("Scheduled action %s could not be armed again", rid, exc_info=True)
        try:
            try:
                await self._run(rec, due, now, once)
            except Exception as err:  # noqa: BLE001 - nothing is lost silently
                LOGGER.warning("Scheduled action %s failed unexpectedly", rid, exc_info=True)
                reason = reason_of(str(err)[:160] or type(err).__name__)
                rec["last_result"] = str(reason)
                try:
                    await self._failed(rec, reason, now, due)
                except Exception:  # noqa: BLE001
                    LOGGER.warning("Scheduled action %s: the failure could not be reported", rid, exc_info=True)
        except asyncio.CancelledError:  # Home Assistant stops: it did not end, so it is not marked as run
            rec["last_run"] = previous
            raise
        if once:
            self.records.pop(rid, None)
        try:
            await self.async_save()
        except Exception:  # noqa: BLE001 - the records stay in memory; the next save writes them
            LOGGER.warning("Scheduled actions could not be saved", exc_info=True)

    async def _run(self, rec: dict[str, Any], due: float, now: datetime, once: bool) -> None:
        rid = rec["id"]
        lang = _lang(self.hass)
        texts = TEXTS[lang]
        late = now.timestamp() - due
        if late > CATCH_UP_SECONDS:
            LOGGER.warning("Scheduled action %s skipped: %.0f s late", rid, late)
            rec["last_result"] = "skipped"
            self._log(rec, texts["j_skipped"].format(
                when=when_text(rec, lang), what=self._what(rec, lang), late=int(late // 60)))
            if once:  # it will not come back: say so, like a failure
                await self._failed(rec, texts["j_missed"], now)
            return
        ok, detail = await self._execute(rec, due)
        rec["last_result"] = "ok" if ok else str(detail)
        if ok:
            rec["failures"] = 0
            ir.async_delete_issue(self.hass, DOMAIN, f"recurrence_{rid}")
            self._log(rec, texts["j_ok"].format(when=when_text(rec, lang), what=self._what(rec, lang)))
            self._event(rid, rec, True, detail, due)
            return
        await self._failed(rec, detail, now, due)

    async def _failed(self, rec: dict[str, Any], reason: str, now: datetime, due: float | None = None) -> None:
        lang = _lang(self.hass)
        texts = TEXTS[lang]
        # A cause outside the record (the assistant's tools are not loaded) is reported but not counted:
        # it must not switch off a schedule that is fine.
        if not getattr(reason, "transient", False):
            rec["failures"] += 1
        said = reason_text(reason, lang)  # the user reads it in their language; the record keeps English
        what, when = self._what(rec, lang), when_text(rec, lang)
        self._log(rec, texts["j_failed"].format(when=when, what=what, reason=said))
        self._event(rec["id"], rec, False, str(reason), due)
        recurring = rec["date"] is None
        if recurring and rec["failures"] >= MAX_FAILURES:
            rec["enabled"] = False
            rec["off_reason"] = str(reason)
            self._disarm(rec["id"])
            message = texts["off"].format(when=when, what=what, n=rec["failures"], reason=said)
        else:
            message = texts["failed"].format(when=when, what=what, reason=said)
        if not recurring or not rec["enabled"]:
            self._issue(rec["id"], f"{when}, {what}", said)
        await self.async_notify(texts["failed_title"], message)

    async def _execute(self, rec: dict[str, Any], due: float) -> tuple[bool, str]:
        """Replay the action through the same path as a spoken order. Returns (done, short text).

        Everything that can go wrong is inside the try blocks: the failure is the answer.
        """
        from . import access
        from .phone_confirm import PAUSED
        from .tool_runner import async_execute_tool
        from .voice_tools import ACCESS_SOURCE
        from .voice_web import get_voice_web

        try:
            tool, args = resolve_call(self.hass, rec["action"])
        except Gone as err:
            return False, err.reason
        except Exception as err:  # noqa: BLE001 - a run must end, with the reason
            LOGGER.warning("Scheduled action %s could not be prepared", rec["id"], exc_info=True)
            return False, reason_of(str(err)[:160] or type(err).__name__)
        try:
            names = await self._tool_names(get_voice_web(self.hass), tool)
        except Exception:  # noqa: BLE001 - the tools API is not registered (the entry is not loaded)
            LOGGER.warning("Scheduled action %s: the assistant's tools are not available", rec["id"], exc_info=True)
            return False, make_reason("tools_unavailable", transient=True)
        if self._confirmer_missing(tool, args):
            return False, make_reason("no_confirmer", transient=True)
        web = get_voice_web(self.hass)
        reset = ACCESS_SOURCE.set("recurrence")
        try:
            text, is_error = await async_execute_tool(
                self.hass, web, None, names, f"recurrence:{rec['id']}:{int(due)}", tool, args,
                turn_key=f"recurrence:{rec['id']}", on_behalf_of=rec["created_by"], origin=turn_origin.AUTOMATIC,
            )
        except Exception as err:  # noqa: BLE001 - a run must end, with the reason
            LOGGER.warning("Scheduled action %s failed", rec["id"], exc_info=True)
            return False, reason_of(str(err)[:160] or type(err).__name__)
        finally:
            ACCESS_SOURCE.reset(reset)
        failed = is_error or any(mark in text for mark in ("Not done", "Failed"))
        if failed and access.RULES_DOWN in text:  # not the fault of the schedule: reported, never counted
            return False, make_reason("rules_unreadable", transient=True)
        # NEEDS HARDWARE TEST: with more than MAX_SENT approval requests in the minute of a ``confirmed`` schedule,
        # the run says "paused" in the log and the notification, and the schedule is still enabled the next day.
        if failed and PAUSED in text:  # nor is a pause of the approvals (a flood from elsewhere): never counted
            return False, make_reason("approvals_paused", transient=True)
        return (False, reason_of(_short_reason(text))) if failed else (True, text[:200])

    def _confirmer_missing(self, tool: str, args: dict[str, Any]) -> bool:
        """True when a rule wants a person to approve this on the phone and nobody can be asked (the
        confirmer lives with the entry): the run must not go on without the approval."""
        from . import access

        rule = access._rule_for(access._load_rules(self.hass), tool, warn=False)  # empty or malformed: the strictest
        if rule is None or access._state(self.hass)["confirm"] is not None:
            return False
        return access._applies(rule, args, self.hass) and access._level(tool, rule) == "confirmed"

    @staticmethod
    async def _tool_names(web: Any, tool: str) -> dict[str, str]:
        """For turn_on / turn_off, the Home Assistant tool behind the name Claude uses."""
        if tool not in ("turn_on", "turn_off"):
            return {}
        from .voice_tools import TOOL_NAMES, short_name

        api = await web.async_home_api()
        real = {short_name(t.name): t.name for t in api.tools}
        return {shown: real[ha] for ha, (shown, _d) in TOOL_NAMES.items() if shown == tool and ha in real}

    # ---- what the user can see

    def _what(self, rec: dict[str, Any], lang: str) -> str:
        return describe(self.hass, rec["action"], lang)

    def _log(self, rec: dict[str, Any], message: str) -> None:
        LOGGER.info("Scheduled action %s: %s", rec["id"], message)
        self.hass.bus.async_fire(EVENT_LOGBOOK_ENTRY, {"name": "Claude", "message": message, "domain": DOMAIN})

    def _event(self, rid: str, rec: dict[str, Any], ok: bool, result: str, due: float | None) -> None:
        self.hass.bus.async_fire(EVENT_RUN, {
            "id": rid, "what": rec["action"]["what"], "ok": ok, "result": result[:200],
            "scheduled_for": datetime.fromtimestamp(due, timezone.utc).isoformat() if due else None,
        })

    def _issue(self, key: str, what: str, reason: str) -> None:
        ir.async_create_issue(
            self.hass, DOMAIN, f"recurrence_{key}", is_fixable=False, severity=ir.IssueSeverity.WARNING,
            translation_key="recurrence_failed", translation_placeholders={"what": what, "reason": reason},
        )

    async def async_notify(self, title: str, message: str) -> None:
        """A notification on the phones of the home; a persistent one when there is no phone."""
        from homeassistant.components import persistent_notification

        from .phone_confirm import phones

        try:
            targets = phones(self.hass)
            if not targets:
                persistent_notification.async_create(self.hass, message, title=title)
            for service in targets:
                await self.hass.services.async_call(
                    "notify", service, {"title": title, "message": message}, blocking=False)
        except Exception:  # noqa: BLE001 - the notification is a courtesy, never a reason to fail
            LOGGER.debug("Could not send the notification", exc_info=True)


def scheduler(hass: HomeAssistant) -> Scheduler:
    sched = hass.data.get(DATA_SCHEDULER)
    if sched is None:
        sched = hass.data[DATA_SCHEDULER] = Scheduler(hass)
    return sched


async def async_setup(hass: HomeAssistant) -> Callable[[], None]:
    """Load the records and arm them. The records outlive a reload of the entry; the timers do not."""
    sched = scheduler(hass)
    await sched.async_load()
    return sched.start()


# --------------------------------------------------------------------------- the tool


def _key(rec: dict[str, Any]) -> str:
    body = json.dumps([rec["action"], rec["time"], rec["days"], rec["date"]], sort_keys=True)
    return hashlib.sha1(body.encode()).hexdigest()[:16]


def _parse_days(raw: Any) -> list[int] | str:
    if not isinstance(raw, list) or not raw:
        return "Not done: days must be a list such as [\"mon\", \"wed\"]."
    out = set()
    for item in raw:
        word = str(item).strip().lower()[:3]
        if word not in DAYS:
            return f"Not done: \"{item}\" is not a day. Use {', '.join(DAYS)}."
        out.add(DAYS.index(word))
    return sorted(out)


def _resolve_target(
    hass: HomeAssistant, what: str, args: dict[str, Any]
) -> tuple[dict[str, Any] | None, list[str], str | None]:
    """Turn what Claude asked for into a stored action. Returns (action, device names now, error).

    Several matches or none is an error that lists the candidates: Claude asks, the code never picks.
    """
    from .candidates import format_candidates, rank_entities
    from .voice_tools import (
        _norm, _not_found, find_entities, guard_generic_call, HARMLESS_COVER_CLASSES, match_name,
    )

    if what == "turn_off_everything":
        spared, unknown = [], []
        for wanted in args.get("except_areas") or []:
            area = next((a for a in ar.async_get(hass).async_list_areas()
                         if _norm(str(wanted)) in {_norm(a.name), *(_norm(x) for x in a.aliases)}), None)
            (spared if area else unknown).append(area.id if area else str(wanted))
        if unknown:
            return None, [], f"Not done: no room named {', '.join(unknown)}."
        action = clean_action({
            "what": what, "except_area_ids": spared,
            "include_media": args.get("include_media") is True, "include_plugs": args.get("include_plugs") is True,
        })
        return action, [], None
    domains = _domains_for(what)
    name, area_text = str(args.get("name") or "").strip(), str(args.get("area") or "").strip()
    if not name and not area_text:
        return None, [], "Not done: give the name of a device, or a room (with the device types for turn_on/turn_off)."
    if name:
        found = find_entities(hass, set(domains), name, area_text or None)
        if not found:
            return None, [], _not_found(hass, "device", set(domains), name, area_text or None)
        if len(found) > 1:
            ranked = format_candidates(rank_entities(hass, found, name, area_text or None))
            return None, [], f"Not done: several devices match, closest first: {ranked}. Ask which one."
        action = {"what": what, "entity_id": found[0], "unique_id": _unique_id(hass, found[0])}
        guard_args = {"name": match_name(hass, found[0])}
        labels = [match_name(hass, found[0])]
    else:
        area = next((a for a in ar.async_get(hass).async_list_areas()
                     if _norm(area_text) in {_norm(a.name), *(_norm(x) for x in a.aliases)}), None)
        if area is None:
            rooms = ", ".join(sorted(a.name for a in ar.async_get(hass).async_list_areas()))
            return None, [], f"Not done: no room named {area_text}. Rooms: {rooms}."
        action = {"what": what, "area_id": area.id}
        guard_args = {"area": area.name}
        if what in ("turn_on", "turn_off"):
            asked = args.get("domain") or []
            asked = [asked] if isinstance(asked, str) else asked
            if not asked or not all(d in domains for d in asked):
                return None, [], (
                    "Not done: with a room, say which device types (domain), among: " + ", ".join(domains) + "."
                )
            action["domains"] = sorted(set(asked))
            guard_args["domain"] = action["domains"]
            found = find_entities(hass, set(asked), None, area.name)
        else:
            found = find_entities(hass, set(domains), None, area.name)
            if what == "close":  # like the cover tool without a name: never the gate or the garage
                found = [e for e in found if hass.states.get(e).attributes.get("device_class") in HARMLESS_COVER_CLASSES]
            if what == "lock" and len(found) > 1:
                ranked = format_candidates(rank_entities(hass, found, None, area.name))
                return None, [], f"Not done: several locks in this room, closest first: {ranked}. Ask which one."
        if not found:
            return None, [], f"Not done: nothing of this kind in the room {area.name}."
        labels = sorted(match_name(hass, e) for e in found)
    if what in ("turn_on", "turn_off"):
        _args, refused = guard_generic_call(hass, "HassTurnOn" if what == "turn_on" else "HassTurnOff", guard_args)
        if refused:
            return None, [], refused
    return clean_action(action), labels, None


def _list_devices(labels: list[str]) -> str:
    if len(labels) <= 1:
        return ""
    shown = ", ".join(labels[:LISTED_DEVICES]) + (f" and {len(labels) - LISTED_DEVICES} more" if len(labels) > LISTED_DEVICES else "")
    return f": {shown} ({len(labels)} devices now)"


def refuse_what(what: str) -> str | None:
    """The whitelist of what may be scheduled: a refusal, or None. The preflight asks it first;
    ``_create`` asks it again, so that no other caller of the tool can skip it."""
    if what in NEVER:
        return f"Not done: {NEVER[what]} is never scheduled; it is only done when someone asks in person."
    if what not in ACTIONS:
        return f"Not done: what must be one of: {', '.join(ACTIONS)}."
    return None


async def schedules_tool(
    hass: HomeAssistant, args: dict[str, Any], llm_context: Any = None, turn_id: str | None = None,
    turn_key: str | None = None, turn: turn_origin.Turn | None = None,
) -> str:
    """The ``manage_schedules`` tool."""
    sched = scheduler(hass)
    await sched.async_load()
    action = args.get("action")
    if action == "list":
        return _list(sched)
    if action == "cancel":
        return await _cancel(
            sched, str(args.get("match") or "").strip(), llm_context, turn_id,
            turn or turn_origin.Turn(ident=turn_id or turn_key), args,
        )
    if action != "create":
        return "Not done: the action must be create, list or cancel."
    turn = turn or turn_origin.Turn(ident=turn_id or turn_key)  # no turn given: it can ask, never confirm
    return await _create(sched, args, llm_context, turn_id, turn_key, turn)


def _recent_creations(hass: HomeAssistant, now: datetime) -> list[float]:
    return [t for t in hass.data.get(DATA_CREATED, []) if now.timestamp() - t < 3600]


def _admission_refusal(sched: Scheduler, key: str, now: datetime) -> str | None:
    """Why a new record may not be added right now (a duplicate, the volume limits), or None. It reads
    the live state: ask it again after any wait, just before writing."""
    if any(_key(r) == key for r in sched.records.values()):
        return "Nothing to change: this is already scheduled."
    if len(sched.records) >= MAX_RECORDS:
        return f"Not done: {MAX_RECORDS} scheduled actions already exist. Cancel one first."
    if len(_recent_creations(sched.hass, now)) >= MAX_CREATED_PER_HOUR:
        return "Not done: too many schedules were created in the last hour. Try again later."
    return None


async def _create(
    sched: Scheduler, args: dict[str, Any], llm_context: Any, turn_id: str | None, turn_key: str | None,
    turn: turn_origin.Turn,
) -> str:
    from . import access, identity
    from .timer_extras import _parse_clock

    hass = sched.hass
    what = str(args.get("what") or "").strip()
    refused = refuse_what(what)
    if refused:
        return refused
    try:
        clock = _parse_clock(str(args.get("time") or ""))
    except ValueError:
        return "Not done: give the time as 24-hour HH:MM, for example \"22:00\"."
    if clock.second:
        return "Not done: give the time as HH:MM, without seconds."
    hhmm = f"{clock.hour:02d}:{clock.minute:02d}"
    repeat, days, day = args.get("repeat"), None, None
    if args.get("days") is not None:
        days = _parse_days(args["days"])
        if isinstance(days, str):
            return days
        days = None if len(days) == 7 else days
    if args.get("date"):
        try:
            day = date.fromisoformat(str(args["date"])[:10]).isoformat()
        except ValueError:
            return "Not done: the date must be YYYY-MM-DD."
    if (day or repeat == "once") and (days is not None or repeat == "daily"):
        return "Not done: a schedule is either once (with a date, or the next such time) or repeating (daily, with days), not both."
    if not day and repeat not in ("once", "daily") and args.get("days") is None:
        return "Not done: say whether it happens once (and when) or repeats (every day, or on some days)."
    now = _now()
    if repeat == "once" and not day:
        first = next_run({"time": hhmm, "days": None, "date": None}, now)
        day = _local_date(first).isoformat()
    target, labels, error = _resolve_target(hass, what, args)
    if error:
        return error
    rec = {"id": "", "time": hhmm, "days": days, "date": day, "action": target}
    if day and _slot(hhmm, date.fromisoformat(day)) <= now:
        return "Not done: that moment is already in the past."
    key = _key(rec)
    if refused := _admission_refusal(sched, key, now):
        return refused
    # NEEDS HARDWARE TEST: with a `confirmed` rule on manage_schedules (when action is create) AND one on the tool
    # that the schedule replays, the yes of "schedule the lights off at 22:00" rings the phone twice in the same call
    # (12 s each at most): check that the voice turn does not give up, and that the notification reads
    # "manage_schedules (action: create, ...)" with the origin line.
    stamp = now.timestamp()
    # Creating always takes the two turns, even with a ``confirmed`` rule: the first call reads the schedule
    # back and rings nobody (the preflight leaves it, nothing is saved); the phone rings once, at the yes.
    held = turn_origin.take(hass, turn, SCHEDULES_TOOL, key, stamp, CONFIRM_WINDOW)
    if held is None:
        if refused := turn_origin.ask(hass, turn, SCHEDULES_TOOL, key, stamp, CONFIRM_WINDOW):
            return refused
        words = f"{when_text_relative(rec, now)}, {describe(hass, target)}{_list_devices(labels)}"
        return (
            f"Awaiting confirmation: nothing is saved yet. Schedule: {words}. Read this back to the user in "
            "their language, with the time, the days and the devices, and ask if it is right. Do not call this "
            "tool again during this answer: call it again with exactly the same parameters only after the user "
            "has said yes in a later message."
        )
    # NEEDS HARDWARE TEST: with ``manage_schedules: {level: confirmed}``, ask for a schedule by voice: the phone
    # stays quiet at the read-back and rings once after the spoken yes, within the 12 s of the voice turn.
    # The user said yes: the phone is asked now for the schedule itself (the preflight left it, since the
    # question wrote nothing), then the same checks as the spoken order, for the person who is speaking.
    if refusal := await access.async_check(
        hass, SCHEDULES_TOOL, args, llm_context, turn_id, phase=access.APPROVAL, turn_key=turn_key
    ):
        turn_origin.restore(hass, turn, SCHEDULES_TOOL, key, held)  # the yes stays good for this turn
        return refusal
    try:
        tool, call_args = resolve_call(hass, target)
    except Gone as err:
        turn_origin.restore(hass, turn, SCHEDULES_TOOL, key, held)
        return f"Not done: {err}."
    refusal = await access.async_check(hass, tool, call_args, llm_context, turn_id, turn_key=turn_key)
    if refusal:  # the yes stays good for this turn: a refusal on the phone does not use it up
        turn_origin.restore(hass, turn, SCHEDULES_TOOL, key, held)
        return refusal
    speaker = await identity.async_speaker(hass, turn_id, llm_context) if turn_id else None
    # The checks above were made before the waits (the phone, the identity): another request may have
    # been saved meanwhile. Check again, and write with no await in between.
    now = _now()
    if refused := _admission_refusal(sched, key, now):
        return refused
    if day and _slot(hhmm, date.fromisoformat(day)) <= now:  # the wait went past a one-off's moment
        return "Not done: that moment is already in the past."
    rec.update(
        id=uuid.uuid4().hex[:8], enabled=True, created=now.timestamp(), created_by=speaker, last_run=None,
        last_result=None, failures=0, off_reason=None,
    )
    rec = clean_record(rec)
    sched.records[rec["id"]] = rec
    hass.data[DATA_CREATED] = [*_recent_creations(hass, now), now.timestamp()]
    await sched.async_save()
    sched._arm(rec)
    lang = _lang(hass)
    hass.bus.async_fire(EVENT_CHANGED, {"id": rec["id"], "change": "created", "what": target["what"]})
    await sched.async_notify(
        TEXTS[lang]["created_title"],
        TEXTS[lang]["created"].format(when=when_text_relative(rec, now, lang), what=describe(hass, target, lang)),
    )
    first = next_run(rec, now)
    return (
        f"Done: {when_text_relative(rec, now)}, {describe(hass, target)}. First run: "
        f"{_day_word(first, now, 'en')} at {hhmm}. Say it is set, briefly; the user also got a notification."
    )


def _list(sched: Scheduler) -> str:
    if not sched.records:
        return "No scheduled action."
    now = _now()
    lines = []
    for rec in sorted(sched.records.values(), key=lambda r: (r["time"], r["id"])):
        line = f"{when_text_relative(rec, now)}: {describe(sched.hass, rec['action'])}"
        if not rec["enabled"]:
            line += f" (off: {rec['off_reason'] or 'failed several times'})"
        elif rec["date"] is None:
            following = next_run(rec, now)
            line += f" (next: {_day_word(following, now, 'en')})" if following else ""
        if rec["enabled"] and rec["last_result"] not in (None, "ok", "skipped"):
            line += f" (last run not done: {rec['last_result']})"
        lines.append(line)
    return f"{len(lines)} scheduled action(s): " + "; ".join(lines) + "."


def _protects(what: str) -> bool:
    """Does this action secure the home (an entrance: lock, shutters)? Read from the capabilities table."""
    return any(capabilities.get(domain).access for domain in _domains_for(what))


CANCEL_ASK = (
    "Awaiting confirmation: nothing is cancelled yet. Would cancel: {words}. Read this back to the user in "
    "their language and ask if it is right. Do not call this tool again during this answer: call it again "
    "with exactly the same parameters only after the user has said yes in a later message."
)


async def _cancel_refusal(
    sched: Scheduler, chosen: list[dict[str, Any]], llm_context: Any, turn_id: str | None, phase: str,
    turn_key: str | None = None,
) -> str | None:
    """The access check of the tool each cancelled action would have run, for the person who speaks
    now: who may do it (``phase`` WHO), and the approval on a phone (BOTH). A rule that says nobody
    but Alice may lock the door also says nobody but Alice may remove the schedule that locks it."""
    from . import access

    # NEEDS HARDWARE TEST: cancelling several schedules whose tool has a `confirmed` rule asks the phone
    # once per different tool call, one after the other (12 s each at most); see HARDWARE_TESTS.md.
    seen: set[str] = set()
    for rec in chosen:
        try:
            tool, args = resolve_call(sched.hass, rec["action"])
        except Exception:  # noqa: BLE001 - the device is gone: judge the action on its own
            tool, args = ACTIONS[rec["action"]["what"]][0], dict(ACTIONS[rec["action"]["what"]][1])
        mark = json.dumps([tool, args], sort_keys=True)
        if mark in seen:
            continue
        seen.add(mark)
        if refusal := await access.async_check(
            sched.hass, tool, args, llm_context, turn_id, phase=phase, turn_key=turn_key
        ):
            return refusal
    return None


async def _cancel(
    sched: Scheduler, match: str, llm_context: Any = None, turn_id: str | None = None,
    turn: turn_origin.Turn | None = None, args: dict[str, Any] | None = None,
) -> str:
    from . import access
    from .timer_extras import _parse_clock
    from .voice_tools import _norm

    hass = sched.hass
    if not sched.records:
        return "No scheduled action to cancel."
    wanted = _norm(match)
    if wanted in ("all", "everything"):
        chosen = list(sched.records.values())
    elif not wanted:
        chosen = list(sched.records.values()) if len(sched.records) == 1 else []
    else:
        try:
            clock = _parse_clock(match)
            hhmm = f"{clock.hour:02d}:{clock.minute:02d}"
            chosen = [r for r in sched.records.values() if r["time"] == hhmm]
        except ValueError:
            words = set(wanted.split())
            chosen = [
                r for r in sched.records.values()
                if words <= set(_norm(f"{describe(hass, r['action'])} {when_text(r)}").split())
            ]
    if not chosen:
        return "Not done: no schedule matches. " + _list(sched)
    if len(chosen) > 1 and wanted not in ("all", "everything"):
        return "Not done: several schedules match, ask which one (by its time). " + "; ".join(
            f"{when_text(r)}: {describe(hass, r['action'])}" for r in chosen
        )
    # Removing more than one schedule, or one that secures the home, takes two turns like creating one;
    # the access check comes first, so that nobody is asked to confirm what they may not do.
    needs_yes = len(chosen) > 1 or any(_protects(r["action"]["what"]) for r in chosen)
    held = None
    if needs_yes:
        # Like creating: the phone of a person present when a ``confirmed`` rule covers the call, else the
        # yes must come in the NEXT human turn of this conversation (turn_origin), never from a timer or a
        # replayed schedule.
        turn = turn or turn_origin.Turn()
        key = "cancel:" + hashlib.sha1(",".join(sorted(r["id"] for r in chosen)).encode()).hexdigest()[:16]
        stamp = _now().timestamp()
        if args is None or not turn_origin.approved_on_phone(hass, turn, SCHEDULES_TOOL, args):
            held = turn_origin.take(hass, turn, SCHEDULES_TOOL, key, stamp, CONFIRM_WINDOW)
            if held is None:
                if refusal := await _cancel_refusal(sched, chosen, llm_context, turn_id, access.WHO, turn.ident):
                    return refusal
                if refused := turn_origin.ask(hass, turn, SCHEDULES_TOOL, key, stamp, CONFIRM_WINDOW):
                    return refused
                return CANCEL_ASK.format(
                    words="; ".join(f"{when_text(r)}: {describe(hass, r['action'])}" for r in chosen))
    if refusal := await _cancel_refusal(
        sched, chosen, llm_context, turn_id, access.BOTH, turn.ident if turn else None
    ):
        if held:  # the yes stays good for this turn: a refusal on the phone does not use it up
            turn_origin.restore(hass, turn, SCHEDULES_TOOL, key, held)
        return refusal
    for rec in chosen:
        sched.records.pop(rec["id"], None)
        sched._disarm(rec["id"])
        ir.async_delete_issue(hass, DOMAIN, f"recurrence_{rec['id']}")
        hass.bus.async_fire(EVENT_CHANGED, {"id": rec["id"], "change": "cancelled", "what": rec["action"]["what"]})
    await sched.async_save()
    return "Done: " + "; ".join(f"{when_text(r)}: {describe(hass, r['action'])}" for r in chosen) + " cancelled."
