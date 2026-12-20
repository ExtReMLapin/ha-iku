"""Remember the last actions Claude did and how the devices looked before, per conversation.

Claude has to chain requests ("turn it back on", "same in the bedroom", "put it back as it
was", "a bit louder"). The model resolves the reference; this module only keeps facts and hands
them back, as information and never as an order:

- before an action the state of every candidate device is photographed (state, brightness,
  colour, position, speed, volume, target temperature); after it the result carries
  "Before: Salon on 20%.";
- the targets come from the tool that ran, as entity ids (``touch``), never from a sentence;
- the last ``MAX_ENTRIES`` actions (targets, action, state before, state after, time) form a
  journal kept for a short time (``TTL``) in ``hass.data``, per claude.ai conversation. It is
  repeated in the results where it helps: a failed call (the name was wrong or missing) and a
  read of the home (``GetLiveContext``), and only the actions that still have something to put
  back. There is no undo tool: Claude calls the usual tool, with its usual access checks.

When the conversation has no journal of its own (it expired and claude.ai started a new one),
the most recent journal of another conversation is offered, labelled as such, without the
actions on an entrance (lock, cover, valve): who unlocked what is not told to another
conversation, which may be somebody else's. The code never picks a device in the model's place:
it only lists what happened.
"""

from __future__ import annotations

import time
from contextvars import ContextVar
from typing import Any, Callable

from homeassistant.core import HomeAssistant

from . import capabilities
from .const import DOMAIN, LOGGER

STORE_KEY = f"{DOMAIN}_last_target"
USAGE_KEY = f"{DOMAIN}_usage"
MAX_USAGE = 1000  # devices whose use is counted
TTL = 600.0  # seconds a last target stays available
MERGE_WINDOW = 3.0  # tools called together ("turn off A and B") build one target list
MAX_LISTED = 8  # devices named in one line
MAX_RECORDS = 50  # conversations kept
MAX_ENTRIES = 5  # actions kept per conversation
LINE_LIMIT = 5900  # the runner cuts the result to this length

# The Home Assistant tools whose effect is remembered (short names), and the read tool that
# gets the last target appended.
TRACKED_SHORT = frozenset(
    {
        "HassTurnOn",
        "HassTurnOff",
        "HassLightSet",
        "HassFanSetSpeed",
        "HassSetVolume",
        "HassSetVolumeRelative",
        "HassClimateSetTemperature",
        "HassMediaPause",
        "HassMediaUnpause",
    }
)
READ_SHORT = frozenset({"GetLiveContext"})
SNAPSHOT_DOMAINS = capabilities.SNAPSHOT_DOMAINS  # the domains of the capabilities table that say so
# Light colour modes that are not a colour: brightness and on/off say everything.
PLAIN_COLOR_MODES = frozenset({"onoff", "brightness", "unknown", "color_temp"})


def _now() -> float:
    return time.monotonic()


def _own_names() -> tuple[str, ...]:
    from .voice_tools import COVER_TOOL, LOCK_TOOL, SWITCH_OFF_ALL, VALVE_TOOL

    return COVER_TOOL, LOCK_TOOL, SWITCH_OFF_ALL, VALVE_TOOL


def short_of(name: str, tool_names: dict[str, str]) -> str:
    """The Home Assistant short tool name behind the name Claude used (HassTurnOn...)."""
    return tool_names.get(name, name).split("__")[-1]


def is_tracked(name: str, tool_names: dict[str, str]) -> bool:
    """Does this tool change a device whose previous state is worth keeping?"""
    return name in _own_names() or short_of(name, tool_names) in TRACKED_SHORT


def is_read(name: str, tool_names: dict[str, str]) -> bool:
    return short_of(name, tool_names) in READ_SHORT


# ------------------------------------------------------------------------- the snapshot


def _pct(value: Any, scale: float) -> int | None:
    return round(float(value) * 100 / scale) if isinstance(value, (int, float)) else None


def entry_of(state: Any) -> dict[str, Any]:
    """What is kept about one device: its state and the numbers a person would say."""
    attrs = state.attributes or {}
    mode = attrs.get("color_mode")  # only an "on" light reports its colour
    rgb = attrs.get("rgb_color")
    kelvin = attrs.get("color_temp_kelvin")
    return {
        "state": str(state.state),
        "brightness": _pct(attrs.get("brightness"), 255),
        "position": attrs.get("current_position") if isinstance(attrs.get("current_position"), (int, float)) else None,
        "speed": attrs.get("percentage") if isinstance(attrs.get("percentage"), (int, float)) else None,
        "volume": _pct(attrs.get("volume_level"), 1),
        "target": attrs.get("temperature") if isinstance(attrs.get("temperature"), (int, float)) else None,
        "kelvin": round(kelvin) if mode == "color_temp" and isinstance(kelvin, (int, float)) else None,
        "rgb": tuple(rgb) if mode and mode not in PLAIN_COLOR_MODES and isinstance(rgb, (list, tuple)) else None,
    }


def snapshot(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    """The state of every device of the domains an action can reach, right now."""
    try:
        return {s.entity_id: entry_of(s) for s in hass.states.async_all(list(SNAPSHOT_DOMAINS))}
    except Exception:  # noqa: BLE001 - never block an action because the photo failed
        LOGGER.debug("last_target: snapshot failed", exc_info=True)
        return {}


def describe(entry: dict[str, Any]) -> str:
    """"on 40%", "off", "open position 70%", "playing volume 30%", "on 80% 2700 K"."""
    text = entry["state"]
    if entry.get("brightness") is not None:
        text += f" {entry['brightness']}%"
    if entry.get("kelvin") is not None:
        text += f" {entry['kelvin']} K"
    if entry.get("rgb") is not None:
        text += " color " + ",".join(str(round(c)) for c in entry["rgb"])
    if entry.get("target") is not None:
        text += f" target {entry['target']:g}"
    if entry.get("speed") is not None:
        text += f" speed {round(entry['speed'])}%"
    if entry.get("position") is not None:
        text += f" position {round(entry['position'])}%"
    if entry.get("volume") is not None:
        text += f" volume {entry['volume']}%"
    return text


def _listing(ids: list[str], entries: dict[str, dict[str, Any]], name_of: Callable[[str], str]) -> str:
    shown = [f"{name_of(e)} {describe(entries[e])}" for e in ids[:MAX_LISTED] if e in entries]
    if len(ids) > MAX_LISTED:
        shown.append(f"and {len(ids) - MAX_LISTED} more")
    return ", ".join(shown)


def before_text(ids: list[str], before: dict[str, dict[str, Any]] | None, name_of: Callable[[str], str]) -> str:
    """"Salon on 20%, Cuisine off": how these devices were before the action."""
    return _listing(ids, before or {}, name_of)


def success_ids(result: Any) -> list[str]:
    """The entity ids a Home Assistant intent says it acted on."""
    if not isinstance(result, dict):
        return []
    items = (result.get("data") or {}).get("success") or []
    return [str(i["id"]) for i in items if isinstance(i, dict) and i.get("id") and "." in str(i["id"])]


# --------------------------------------------------------- the targets, as the tool reports them

# The entity ids the tool being run has acted on. The tool says them itself (``touch``) at the
# place where it calls the service, so that no sentence has to be read back to find a device.
# One list per tool run: a task copies the context, so two tools in parallel never share one.
_TOUCHED: ContextVar[list[str] | None] = ContextVar("ha_iku_touched", default=None)


def begin() -> list[str]:
    """Start collecting the targets of the tool that is about to run; the list fills as it goes."""
    ids: list[str] = []
    _TOUCHED.set(ids)
    return ids


def touch(*entity_ids: str) -> None:
    """Called by a tool for the devices it acted on (does nothing outside a tool run)."""
    ids = _TOUCHED.get()
    if ids is not None:
        ids.extend(e for e in entity_ids if e not in ids)


# ----------------------------------------------------------------------- the journal


def _store(hass: HomeAssistant) -> dict[str, list[dict[str, Any]]]:
    """conversation -> its journal, oldest action first."""
    return hass.data.setdefault(STORE_KEY, {})


def _prune(store: dict[str, list[dict[str, Any]]], now: float) -> None:
    for key in list(store):
        store[key] = [r for r in store[key] if now - r["ts"] <= TTL]
        if not store[key]:
            del store[key]
    while len(store) > MAX_RECORDS:
        del store[min(store, key=lambda k: store[k][-1]["ts"])]


def _count_use(hass: HomeAssistant, ids: list[str], now: float) -> None:
    """Count one more use for each device (kept in memory: a restart starts again)."""
    usage: dict[str, list[float]] = hass.data.setdefault(USAGE_KEY, {})
    for entity_id in ids:
        count = usage.setdefault(entity_id, [0, now])
        count[0] += 1
        count[1] = now
    while len(usage) > MAX_USAGE:
        del usage[min(usage, key=lambda k: (usage[k][0], usage[k][1]))]


def most_used(hass: HomeAssistant) -> list[str]:
    """The devices acted on, the most used first (then the most recent)."""
    usage: dict[str, list[float]] = hass.data.get(USAGE_KEY) or {}
    return sorted(usage, key=lambda k: (-usage[k][0], -usage[k][1], k))


def most_recent(hass: HomeAssistant) -> list[str]:
    """The devices acted on, the most recently used first."""
    usage: dict[str, list[float]] = hass.data.get(USAGE_KEY) or {}
    return sorted(usage, key=lambda k: (-usage[k][1], k))


def record(
    hass: HomeAssistant,
    conv: str | None,
    action: str,
    ids: list[str],
    before: dict[str, dict[str, Any]],
    name_of: Callable[[str], str],
) -> None:
    """Add this action to the journal of the conversation, with the state of its devices before."""
    ids = [e for e in ids if e in before and hass.states.get(e) is not None]
    if not ids:
        return
    store, now = _store(hass), _now()
    _count_use(hass, ids, now)
    _prune(store, now)
    journal = store.setdefault(conv or "", [])
    old = journal[-1] if journal else None
    merge = old is not None and old["action"] == action and now - old["ts"] <= MERGE_WINDOW
    rec = old if merge else {"action": action, "targets": [], "before": {}, "after": {}}
    for entity_id in ids:
        if entity_id not in rec["before"]:
            rec["targets"].append({"id": entity_id, "label": name_of(entity_id), "domain": entity_id.split(".")[0]})
            rec["before"][entity_id] = before[entity_id]
        rec["after"][entity_id] = entry_of(hass.states.get(entity_id))
    rec["ts"] = now
    if not merge:
        journal.append(rec)
        del journal[:-MAX_ENTRIES]


def _on_entrance(rec: dict[str, Any]) -> bool:
    """Did this action reach an entrance (a domain the table marks ``access``)?"""
    return any(capabilities.get(str(t.get("domain"))).access for t in rec["targets"])


def get_journal(hass: HomeAssistant, conv: str | None) -> tuple[list[dict[str, Any]], bool]:
    """(actions, from_another_conversation), newest first. The own journal of the conversation
    comes first; without one, the freshest journal of any other conversation (case of a
    conversation that expired and was replaced), from which the actions on an entrance are
    left out: a stranger's conversation must not learn that a door was unlocked."""
    store, now = _store(hass), _now()
    fresh = {k: [r for r in v if now - r["ts"] <= TTL] for k, v in store.items()}
    fresh = {k: v for k, v in fresh.items() if v}
    own = fresh.pop(conv or "", None)
    if own:
        return own[::-1], False
    from .satellite_ctx import is_keyed

    others = {k: [r for r in v if not _on_entrance(r)] for k, v in fresh.items()}
    others = {k: v for k, v in others.items() if v}
    if others and not is_keyed(hass, conv):  # the journal of another pod is not offered to a satellite's own conversation
        return max(others.values(), key=lambda v: v[-1]["ts"])[::-1], True
    return [], False


def get_last(hass: HomeAssistant, conv: str | None) -> tuple[dict[str, Any] | None, bool]:
    """(the latest action of the journal, from_another_conversation)."""
    entries, other = get_journal(hass, conv)
    return (entries[0] if entries else None), other


def _ago(seconds: float) -> str:
    return f"{round(seconds)} s ago" if seconds < 120 else f"{round(seconds / 60)} min ago"


def _to_put_back(hass: HomeAssistant, rec: dict[str, Any]) -> bool:
    """Is one of the devices of this action still unlike what it was before it?"""
    for entity_id, old in rec["before"].items():
        state = hass.states.get(entity_id)
        if state is not None and entry_of(state) != old:
            return True
    return False


def _moves(rec: dict[str, Any]) -> str:
    targets = rec["targets"]
    moves = [
        f"{t['label']} ({t['domain']}) {describe(rec['before'][t['id']])} -> {describe(rec['after'][t['id']])}"
        for t in targets[:MAX_LISTED]
    ]
    if len(targets) > MAX_LISTED:
        moves.append(f"and {len(targets) - MAX_LISTED} more")
    return ", ".join(moves)


def journal_line(hass: HomeAssistant, conv: str | None) -> str:
    """The recent actions, newest first, each device as "before -> after", or "" when there is
    nothing worth saying. An action whose devices are all back to their state before is left
    out: there is nothing left to put back."""
    entries, other = get_journal(hass, conv)
    entries = [r for r in entries if _to_put_back(hass, r)]
    if not entries:
        return ""
    now = _now()
    head = "Recent actions" + (" (from an earlier conversation, may be unrelated)" if other else "")
    items = " ".join(f"{n}) {r['action']} {_moves(r)}, {_ago(now - r['ts'])}." for n, r in enumerate(entries, 1))
    return f"{head}, newest first (before -> after): {items}"


# ---------------------------------------------------------------- the runner's hook


def _append(text: str, extra: str) -> str:
    if not extra:
        return text
    # The runner cuts a result at LINE_LIMIT: shorten the body, never the note.
    return f"{text[: max(LINE_LIMIT - len(extra) - 1, 0)]} {extra}"


def annotate(
    hass: HomeAssistant,
    conv: str | None,
    name: str,
    tool_names: dict[str, str],
    args: dict[str, Any],
    text: str,
    before: dict[str, dict[str, Any]] | None,
    done_ids: list[str],
    failed: bool,
    name_of: Callable[[str], str],
) -> str:
    """Add the "Before/Now" line to a successful action and journal it; add the journal to a
    failed call and to a read of the home. ``done_ids`` are the entity ids the tool reported
    (``touch``, ``success_ids``). Never raises: a result is worth more than a note."""
    try:
        if failed:
            # A failed action (wrong or missing name) is where the journal helps; other tools' failures are not.
            return _append(text, journal_line(hass, conv)) if before is not None else text
        if before is not None:
            ids = [e for e in done_ids if e in before and hass.states.get(e) is not None]
            if not ids:
                return text
            action = str(args.get("action") or name)  # "close", "unlock"... for the own tools
            extra = ""
            if "Before:" not in text:
                now = _listing(ids, {e: entry_of(hass.states.get(e)) for e in ids}, name_of)
                extra = f"Before: {before_text(ids, before, name_of)}. Now: {now}."
            record(hass, conv, action, ids, before, name_of)
            return _append(text, extra)
        if is_read(name, tool_names):
            return _append(text, journal_line(hass, conv))
    except Exception:  # noqa: BLE001
        LOGGER.warning("last_target: could not annotate the result of %s", name, exc_info=True)
    return text
