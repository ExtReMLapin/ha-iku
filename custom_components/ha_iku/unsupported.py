"""Clean refusals for what turn_on / turn_off must not, or cannot, do.

What Home Assistant's generic HassTurnOn / HassTurnOff really do (read in its source):

- ``alarm_control_panel``: there is no turn_on or turn_off service, so the intent fails with
  "Service turn_on does not support entity". It never works, and it must never be made to work
  by voice (arming or disarming an alarm is a security decision), so it is refused up front.
- ``climate``: turn_on / turn_off call ``climate.turn_on`` / ``climate.turn_off``, which need the
  TURN_ON / TURN_OFF feature of the thermostat. Without it the call fails with an error that the
  runner would present as "use one of these names". It is refused with a plain sentence instead.
  A thermostat that does support it is left to Home Assistant (verify.py reads the state back).
  The same holds for the other domains the table says are reached only by feature.
- ``scene``, ``button``: turn_on starts or presses them, there is no turn_off (the intent fails
  with "cannot be turned off", or the service does not exist). Refused with a plain sentence.

Which domains are in which case is not decided here: it is the capabilities table. A domain the
table marks read only, or does not know, is refused the same way; what the table says a call may
reach (a siren by its name, a scene for turn_on only...) goes through to Home Assistant.
"""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from . import capabilities

# ClimateEntityFeature.TURN_ON and TURN_OFF, as written in the capabilities table.
CLIMATE_TURN_ON, CLIMATE_TURN_OFF = capabilities.get("climate").features


def _only_this_request() -> str:
    from .access import ONLY_THIS_REQUEST

    return ONLY_THIS_REQUEST


def check_unsupported(hass: HomeAssistant, short: str, args: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """Return (args, refusal) for a HassTurnOn / HassTurnOff that targets what it cannot drive.

    Never picks a device: it only refuses what is certain to fail or to be unsafe (an alarm, a
    reading, a heater without the feature, an off for a scene), and keeps those out of any call
    that also names something that can be driven.
    """
    from .voice_tools import _label, find_entities

    off = short == "HassTurnOff"
    drivable = capabilities.generic_domains(off)
    domains = args.get("domain") or []
    if isinstance(domains, str):
        domains = [domains]
    name, area = args.get("name"), args.get("area")

    # --- explicit domains: the ones the call cannot reach are left out, and only when nothing is
    # left is it refused. What is not by voice (the alarm) refuses the whole call, and says so.
    if domains:
        for domain in domains:
            if capabilities.get(domain).mode == capabilities.NOT_BY_VOICE:
                return args, f"{capabilities.refusal(domain)} {_only_this_request()}"
        usable = set(capabilities.generic_domains(off, by_name=bool(name)))
        kept = [d for d in domains if d in usable]
        if not kept:
            return args, f"{capabilities.refusal(domains[0], off, bool(name))} {_only_this_request()}"
        if kept != domains:
            args = {**args, "domain": kept}
            domains = kept

    # --- by name: a device of a domain that cannot be driven answers to the name
    if not domains and name:
        present = {capabilities.domain_of(s.entity_id) for s in hass.states.async_all()}
        blocked = {d for d in present if d not in drivable and not capabilities.get(d).access}
        found = find_entities(hass, blocked, name, area) if blocked else []
        if found:
            if not find_entities(hass, set(drivable), name, area):
                return args, f"{capabilities.refusal(capabilities.domain_of(found[0]), off)} {_only_this_request()}"
            # The name also fits something drivable: keep the others out of the call.
            args = {**args, "domain": drivable}
            domains = args["domain"]

    # --- heater, siren, water heater: only when every device concerned lacks the feature, and
    # nothing else fits
    featured = [d for d in capabilities.FEATURE_DOMAINS if d in domains or (not domains and name)]
    if featured and (name or area):
        others = set(domains or drivable) - set(capabilities.FEATURE_DOMAINS)
        if not (find_entities(hass, others, name, area) if others else []):
            heaters = find_entities(hass, set(featured), name, area)
            lacking = [e for e in heaters if not _has_feature(hass, e, off)]
            if heaters and len(lacking) == len(heaters):
                verb = "turned off" if off else "turned on"
                tools = list(dict.fromkeys(t for e in heaters for t in capabilities.tools_of(capabilities.domain_of(e))))
                only = f", only the target temperature can be set ({tools[0]})" if tools else ""
                return args, (
                    f"Not done: {', '.join(_label(hass, e) for e in heaters)} cannot be {verb} by "
                    f"voice{only}. Tell the user briefly. {_only_this_request()}"
                )
    return args, None


def _has_feature(hass: HomeAssistant, entity_id: str, turning_off: bool) -> bool:
    """Does the device declare the feature its domain needs to be turned on (or off)?"""
    on_bit, off_bit = capabilities.get(capabilities.domain_of(entity_id)).features
    state = hass.states.get(entity_id)
    return bool(state and int(state.attributes.get("supported_features", 0) or 0) & (off_bit if turning_off else on_bit))
