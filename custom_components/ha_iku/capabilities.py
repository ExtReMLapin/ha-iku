"""The one table of what the plugin can do with each kind of device (Home Assistant domain).

Everything that used to be a list written by hand in several modules (the domains of the home
overview, the ones turn_on / turn_off may reach, the entrances, the ones whose state is read
back after an action, the ones photographed before an action, the domains each tool is for, the
spoken words of a binary sensor) is read from here. A new kind of device is one row, and a
domain that has no row needs nothing at all: it gets the safe default.

The rows are the domains that Home Assistant's own turn_on / turn_off intent can drive (read in
its source: ``intent/__init__.py`` and the ``services.yaml`` of each component, and checked by a
test against the Home Assistant that runs the suite), plus the domains our own tools drive.

The default for an unknown domain (``UNKNOWN``): it is listed in the home overview as read
only, its state is read with get_state, and no generic tool (turn_on, turn_off) ever acts on
it. The only way to drive a device is to give its domain a row that says how.

This module imports nothing from the plugin, so every other module can import it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# What Claude can do with the devices of a domain.
CONTROLLED = "controlled"  # at least one tool changes it
READ_ONLY = "read only"  # listed, readable with get_state, nothing changes it
NOT_BY_VOICE = "not by voice"  # readable, but acting on it by voice is refused, for a reason

# How turn_on / turn_off reach the domain.
PLAIN = "plain"  # always: "on" and "off" are plain states
BY_FEATURE = "by feature"  # only for devices that declare it (``features``)
# By name only: a device that is named, never a whole room. "Turn off the living room" must not
# switch off a siren, a camera, an automation or press a button that happens to be in it.
NAMED = "named"

# turn_off_everything: which domains it reaches. ALWAYS: what is on is turned off. ASKED: only
# when the user asked for it (plugs and switches may power a freezer, ``include_plugs``).
# APPLIANCES: only when asked too (a ventilation, a humidifier in a baby's room: ``include_appliances``).
SWEEP_ALWAYS = "always"
SWEEP_ASKED = "asked"
SWEEP_APPLIANCES = "appliances"

# What a turn that no person started (a timer that ended, a replayed schedule) may do with the domain
# (``turn_origin``). "" is the default and is read from the other fields: a domain that runs
# something instead of switching it (``momentary``) or that is reached by name only (``NAMED``)
# is one that a timer's wake-up never drives. ``AUTOMATIC_ALLOW`` / ``AUTOMATIC_REFUSE`` say it outright.
AUTOMATIC_ALLOW = "allow"
AUTOMATIC_REFUSE = "refuse"

# The states that never mean "on" whatever the domain.
UNAVAILABLE_STATES = ("unavailable", "unknown")


@dataclass(frozen=True)
class Capability:
    """What the plugin does with one domain."""

    mode: str = READ_ONLY
    # The tools made for this domain (the names Claude sees), besides the generic turn_on / turn_off.
    tools: tuple[str, ...] = ()
    # Do turn_on / turn_off act on it: PLAIN, BY_FEATURE, NAMED or "" (never).
    generic: str = ""
    # BY_FEATURE only: the supported_features bit that allows (turn on, turn off). The values are
    # Home Assistant's (a test compares them with its enums).
    features: tuple[int, int] = (0, 0)
    # An entrance: lock, gate, garage, valve. Own tool, access check, event, never turn_on / turn_off.
    access: bool = False
    # The states that mean "off", when the effect of turn_on / turn_off is read back (None: not read back).
    off_states: tuple[str, ...] | None = None
    # Photographed before an action so that "Before / Now" can be said.
    snapshot: bool = False
    # turn_on runs something instead of switching it (scene, script): there is no "off", so a
    # timetable never replays it (see recurrence).
    momentary: bool = False
    # momentary only: turn_off still does something (a script is stopped). A scene or a button
    # has no off at all: Home Assistant fails the call, so it is refused with a plain sentence.
    off_stops: bool = False
    # turn_off_everything: SWEEP_ALWAYS, SWEEP_ASKED, SWEEP_APPLIANCES or "" (never).
    sweep: str = ""
    # NOT_BY_VOICE: why (in the overview) and the whole sentence Claude is told when asked anyway.
    reason: str = ""
    refusal: str = ""
    # What an automatic turn (nobody present: a timer's wake-up) may do: "" = read it from the fields
    # above (momentary or NAMED: refuse, else allow), or AUTOMATIC_ALLOW / AUTOMATIC_REFUSE. An
    # entrance (``access``) has its own rule, by direction (``turn_origin.refuse_opening``).
    automatic: str = ""
    # Spoken meaning of "on" and "off" by device class; the classes listed here are the useful
    # ones: a class that is not here is counted in the overview instead of being listed.
    words: dict[str, tuple[str, str]] = field(default_factory=dict)

    @property
    def on_off(self) -> bool:
        return bool(self.generic)

    @property
    def has_off(self) -> bool:
        """Can turn_off do something to a device of this domain?"""
        return not self.momentary or self.off_stops

    @property
    def automatic_refused(self) -> bool:
        """Does a turn that nobody started never drive this domain?"""
        if self.automatic:
            return self.automatic == AUTOMATIC_REFUSE
        return self.momentary or self.generic == NAMED

    @property
    def sweep_asked(self) -> bool:
        """Is the domain swept by turn_off_everything only when a person asks for it (plugs, fans...)?

        A turn that nobody started never asks, so it never sweeps such a domain (``turn_origin``).
        """
        return bool(self.sweep) and self.sweep != SWEEP_ALWAYS

    @property
    def rare(self) -> bool:
        """Driven only by name with turn_on / turn_off, and no tool of ours is made for it.

        An automation, a camera, a siren, a button... Such a device is not named one by one in a big
        home (see ``inventory``): it is counted by room, and named only once it has been used.
        """
        return self.mode == CONTROLLED and self.generic in (NAMED, BY_FEATURE) and not self.tools and not self.access

    def listed_one_by_one(self, device_class: str | None) -> bool:
        """False for a device class that has no spoken meaning in a domain that defines some."""
        return not self.words or (device_class or "") in self.words


# Order matters for PLAIN_DOMAINS (the order of the choices offered to Claude).
TABLE: dict[str, Capability] = {
    "light": Capability(CONTROLLED, ("set_light",), PLAIN, off_states=("off",), snapshot=True, sweep=SWEEP_ALWAYS),
    "switch": Capability(CONTROLLED, (), PLAIN, off_states=("off",), snapshot=True, sweep=SWEEP_ASKED),
    "fan": Capability(CONTROLLED, ("set_fan_speed",), PLAIN, off_states=("off",), snapshot=True, sweep=SWEEP_APPLIANCES),
    "media_player": Capability(
        CONTROLLED,
        ("pause_media", "resume_media", "next_track", "previous_track", "set_volume", "change_volume"),
        PLAIN,
        snapshot=True,
    ),
    "scene": Capability(CONTROLLED, (), PLAIN, momentary=True),
    "script": Capability(CONTROLLED, (), PLAIN, momentary=True, off_stops=True),
    "humidifier": Capability(CONTROLLED, (), PLAIN, off_states=("off",), snapshot=True, sweep=SWEEP_APPLIANCES),
    # No row for vacuum: Home Assistant 2026.12 has no vacuum.turn_on / turn_off (its services are start,
    # stop, pause, return_to_base...), so turn_on / turn_off cannot drive it. It is read only (the default).
    # NEEDS HARDWARE TEST: "turn on the vacuum" with a vacuum exposed (the demo integration has one): the
    # refusal is spoken ("a vacuum cannot be turned on or off"), no service is called, and "turn off the
    # living room" with the vacuum in the room does not log "Service call failed for vacuum".
    "input_boolean": Capability(CONTROLLED, (), PLAIN, off_states=("off",), snapshot=True),
    # A thermostat only turns on / off when it declares the feature (ClimateEntityFeature.TURN_ON
    # = 256, TURN_OFF = 128, fixed values of the Home Assistant enum); its target is set by tool.
    "climate": Capability(
        CONTROLLED, ("set_thermostat",), BY_FEATURE, features=(256, 128), off_states=("off",), snapshot=True
    ),
    # NEEDS HARDWARE TEST: turn_on / turn_off by name on a real siren, water heater, remote, automation,
    # camera, alert and button of a Home Assistant (the demo integration has most of them): the
    # call goes through, the device reacts, and a device that lacks the feature gets the plain refusal.
    # The siren and the water heater turn on / off only when they declare it (SirenEntityFeature
    # TURN_ON = 1, TURN_OFF = 2; WaterHeaterEntityFeature.ON_OFF = 8, for both).
    # A siren is plain to switch, and the last thing a timer's wake-up may sound: refused to it outright.
    "siren": Capability(CONTROLLED, (), BY_FEATURE, features=(1, 2), automatic=AUTOMATIC_REFUSE),
    "water_heater": Capability(CONTROLLED, (), BY_FEATURE, features=(8, 8)),
    # Driven by Home Assistant's turn_on / turn_off, by name only. A button (and an input button)
    # is pressed by turn_on and has no off.
    "automation": Capability(CONTROLLED, (), NAMED),
    "remote": Capability(CONTROLLED, (), NAMED),
    "camera": Capability(CONTROLLED, (), NAMED),
    "alert": Capability(CONTROLLED, (), NAMED),
    "button": Capability(CONTROLLED, (), NAMED, momentary=True),
    "input_button": Capability(CONTROLLED, (), NAMED, momentary=True),
    # Entrances: own tool, never the generic ones.
    "lock": Capability(CONTROLLED, ("lock",), access=True, snapshot=True),
    "cover": Capability(CONTROLLED, ("cover",), access=True, snapshot=True),
    "valve": Capability(CONTROLLED, ("valve",), access=True, snapshot=True),
    "todo": Capability(CONTROLLED, ("read_list", "add_to_list", "check_off_list")),
    # Arming or disarming is a security decision: read, never act.
    "alarm_control_panel": Capability(
        NOT_BY_VOICE,
        reason="read only, never armed or disarmed",
        refusal=(
            "Not done: the alarm cannot be armed or disarmed by voice, for safety. Say so briefly "
            "and do not try another tool for it."
        ),
    ),
    # Home Assistant says on / off; what a person says depends on the class of the sensor.
    "binary_sensor": Capability(
        READ_ONLY,
        words={
            "smoke": ("alert", "nothing"),
            "gas": ("alert", "nothing"),
            "moisture": ("alert", "nothing"),
            "door": ("open", "closed"),
            "window": ("open", "closed"),
            "garage_door": ("open", "closed"),
            "opening": ("open", "closed"),
            "motion": ("detected", "not detected"),
            "presence": ("detected", "not detected"),
            "occupancy": ("detected", "not detected"),
        },
    ),
    # No row for sensor, person, calendar, weather, group... : they are the default (read only).
    # A group has none because Home Assistant itself fails turn_on / turn_off on one (the group
    # domain has no such service); a light group is a light.
}

# A domain without a row.
UNKNOWN = Capability(READ_ONLY)


def get(domain: str) -> Capability:
    """The capability of a domain; the safe default when the table does not know it."""
    return TABLE.get(domain, UNKNOWN)


def domain_of(entity_id: str) -> str:
    return entity_id.split(".", 1)[0]


def _domains(test) -> list[str]:
    return [domain for domain, cap in TABLE.items() if test(cap)]


# Derived once from the table; the other modules import these names.
PLAIN_DOMAINS: list[str] = _domains(lambda c: c.generic == PLAIN)
FEATURE_DOMAINS: list[str] = _domains(lambda c: c.generic == BY_FEATURE)
REPLAYABLE_DOMAINS: list[str] = _domains(lambda c: c.generic == PLAIN and not c.momentary)
ACCESS_DOMAINS: frozenset[str] = frozenset(_domains(lambda c: c.access))
VERIFIED_DOMAINS: frozenset[str] = frozenset(_domains(lambda c: c.off_states is not None))
SNAPSHOT_DOMAINS: tuple[str, ...] = tuple(_domains(lambda c: c.snapshot))


def tool_domains() -> dict[str, list[str]]:
    """Tool name (as Claude sees it) -> the domains it is made for."""
    found: dict[str, list[str]] = {}
    for domain, cap in TABLE.items():
        for tool in cap.tools:
            found.setdefault(tool, []).append(domain)
    return found


def tools_of(domain: str) -> tuple[str, ...]:
    """The tools made for this domain (the names Claude sees)."""
    return get(domain).tools


def domains_of_tool(tool: str) -> set[str]:
    """The domains a tool of ours is made for, read from the table (empty for an unknown tool)."""
    return set(tool_domains().get(tool, ()))


def refuses_automatic(domain: str) -> bool:
    """Does a turn that no person started (a timer's wake-up) never drive this domain? Read from the table."""
    return get(domain).automatic_refused


def refuses_automatic_sweep(asked: set[str]) -> bool:
    """Would turn_off_everything, asked for these kinds (``SWEEP_ASKED``, ``SWEEP_APPLIANCES``), reach a domain that
    only a person may ask to sweep? Read from the table."""
    return any(get(domain).sweep_asked for domain in sweep_domains(asked=asked))


def drives_generically(domain: str) -> bool:
    """May turn_on / turn_off act on this domain (an entrance never)?"""
    cap = get(domain)
    return cap.on_off and not cap.access


def generic_domains(turning_off: bool = False, by_name: bool = True) -> list[str]:
    """The domains turn_on (or turn_off) can act on, in the order of the table.

    A domain that is reached by name only is left out when no name is given (``by_name=False``),
    and one that has no off (a scene, a button) is left out of turn_off.
    """
    return [
        domain
        for domain, cap in TABLE.items()
        if cap.on_off and not cap.access and (cap.has_off or not turning_off) and (by_name or cap.generic != NAMED)
    ]


def sweep_domains(asked: bool | set[str] = False) -> list[str]:
    """The domains turn_off_everything reaches.

    ``asked``: the kinds the user asked for (``SWEEP_ASKED``, ``SWEEP_APPLIANCES``), or True for all of them.
    """
    kinds = {SWEEP_ASKED, SWEEP_APPLIANCES} if asked is True else set(asked or ())
    return _domains(lambda c: c.sweep == SWEEP_ALWAYS or c.sweep in kinds)


def spoken(domain: str) -> str:
    """The domain in words, with its article: "a siren", "an automation", "a water heater".

    The technical identifier (``water_heater``) is never shown to Claude in a sentence.
    """
    word = domain.replace("_", " ")
    return f"{'an' if word[:1] in 'aeiou' else 'a'} {word}"


def tag(domain: str, device_class: str | None = None, say_mode: bool = True) -> str:
    """What is written in brackets after a device: its domain and what is possible.

    A device a tool changes has its domain only; the others say so (``read only``, ``not by
    voice``). ``say_mode=False`` leaves ``read only`` out, for a list that already says it once.
    """
    cap = get(domain)
    if cap.mode == CONTROLLED:
        return domain
    if cap.mode == NOT_BY_VOICE:
        return f"{domain}, {cap.mode}: {cap.reason}"
    text = f"{domain}, {device_class}" if device_class and device_class in cap.words else domain
    return f"{text}, {cap.mode}" if say_mode else text


def refusal(domain: str, turning_off: bool = False, named: bool = True) -> str:
    """The sentence for a turn_on / turn_off aimed at a domain that cannot be driven by them.

    ``named``: a device was named in the call (a domain reached by name only is refused without).
    """
    cap = get(domain)
    if cap.refusal:
        return cap.refusal
    thing = spoken(domain)
    if cap.on_off and not cap.access:
        if turning_off and not cap.has_off:
            return f"Not done: {thing} has no off, turn_on only starts it. Tell the user briefly."
        if cap.generic == NAMED and not named:
            return (
                f"Not done: {thing} is turned on or off by its exact name only, never with a room or a "
                "type. Give its name from the device list."
            )
    if cap.mode == CONTROLLED and cap.tools:
        return f"Not done: {thing} is not turned on or off. Use {', '.join(cap.tools)}."
    return (
        f"Not done: {thing} cannot be turned on or off. It is {cap.mode} (get_state gives its "
        "state). Tell the user briefly."
    )


def spoken_state(domain: str, device_class: str | None, state: str) -> str:
    """The state in words (open, closed, detected...) when the table has them, else the raw state."""
    words = get(domain).words.get(device_class or "")
    if words is None:
        return state
    if state == "on":
        return words[0]
    if state == "off":
        return words[1]
    return state  # unavailable, unknown


def attributes_class(attributes: Any) -> str | None:
    value = (attributes or {}).get("device_class") if hasattr(attributes, "get") else None
    return str(value) if value else None
