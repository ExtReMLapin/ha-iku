"""Ask a person to approve an action on their phone (the ``confirmed`` level of access.py).

A notification with two buttons goes to every phone that has the Home Assistant companion app
(the ``notify.mobile_app_*`` services). The answer comes back as the event
``mobile_app_notification_action``. The button ids carry a random number made for this single
request, so nothing the model says or does can answer in place of the person.

It fails on the safe side: no phone, no answer in 12 seconds, "Refuse" or too many requests
waiting all mean that the action is not done. This is the lock that holds even if the voice is
imitated (a television, a recording, a synthetic voice): it does not depend on who speaks.

A "Refuse" is remembered for up to a minute, for the same request (tool, action and target, not
the other arguments), from the same kind of origin (voice, typed, timer, schedule) in the same turn
(a voice turn by its id, a typed one by its key): the model, or a text it read, cannot repeat it until
the person gives in, and a later turn of the user is never blocked by it. A request that nobody
answered in time is remembered the same way (it is not sent again in that turn), with its own sentence. Nobody is blocked as a whole: a kind of origin that sends more than
``MAX_SENT`` notifications in a minute (answered, refused or left to expire, all count) is paused
until the minute is over, with one notification that says until when. The service
``reset_approvals`` (or a restart) lifts it at once. The notification shows the action and its
target first, and where the request comes from; the rest is cut short.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from homeassistant.core import Event, HomeAssistant, ServiceCall
from homeassistant.util import dt as dt_util

from . import access, textnorm
from .const import DOMAIN, LOGGER

EVENT = "mobile_app_notification_action"
# The voice session of claude.ai gives up on a tool that takes more than about 15 s (measured
# on the bench: the turn ended 15 s after the call, with an apology). The answer must come
# before that, with some margin for sending the notification. 12 s is short for a person who
# has to find the phone: that is a documented limit of confirming inside a voice turn.
CONFIRM_TIMEOUT = 12.0
MAX_PENDING = 3
DATA_PENDING = f"{DOMAIN}_confirm_pending"
# A refusal on the phone holds for this long (seconds), for the same request of the same origin and turn.
DATA_REFUSED = f"{DOMAIN}_confirm_refused"
REFUSAL_MEMORY = 60.0
# The key of a request that nobody answered in time is its key with this added (same store, same memory).
EXPIRED = "#expired"
# What a kind of origin may send: MAX_SENT notifications in RATE_WINDOW seconds, whatever became of them.
# Past that this kind waits for the window to pass (``DATA_BLOCKED``: origin -> when it ends, monotonic).
DATA_SENT = f"{DOMAIN}_confirm_sent"
DATA_BLOCKED = f"{DOMAIN}_confirm_blocked"
RATE_WINDOW = 60.0
# Six: a request that moves several shutters, each asked on its own, must go through; a flood must not.
MAX_SENT = 6
BLOCK_ID = f"{DOMAIN}_approvals_blocked"
SERVICE_RESET = "reset_approvals"
# The arguments that say what a request is about: a refusal is kept for these, not for the filler around them.
TARGET_KEYS = ("action", "name", "area", "entity_id", "domain")

TEXTS = {
    "fr": ("Claude demande ton accord", "Autoriser", "Refuser", "Une demande vocale veut faire :"),
    "en": ("Claude asks for your approval", "Allow", "Refuse", "A voice request wants to do:"),
}
# The introduction for a request that did not come from a voice (``access.ORIGIN``).
ORIGIN_INTRO = {
    "fr": {
        "text": "Une demande écrite veut faire :",
        "timer": "Un minuteur arrivé à échéance veut faire :",
        "scheduled": "Une action planifiée veut faire :",
    },
    "en": {
        "text": "A typed request wants to do:",
        "timer": "A timer that has ended wants to do:",
        "scheduled": "A scheduled action wants to do:",
    },
}
# The notification when a kind of origin is paused (one for all of them), and what the model is told.
BLOCKED_TEXTS = {
    "fr": (
        "Demandes d'approbation bloquées jusqu'à {until}",
        "Trop de demandes d'approbation du même genre (voix, texte, minuteur, planification) en une minute : "
        "ce genre est en pause jusqu'à {until}, les autres fonctionnent. Rien n'a été approuvé. Pour lever la "
        "pause tout de suite, appelle le service " + DOMAIN + "." + SERVICE_RESET + " ou redémarre Home Assistant.",
    ),
    "en": (
        "Approval requests blocked until {until}",
        "Too many approval requests of the same kind (voice, typed, timer, schedule) in a minute: this kind is "
        "paused until {until}, the others still work. Nothing was approved. To lift the pause now, call the "
        "service " + DOMAIN + "." + SERVICE_RESET + " or restart Home Assistant.",
    ),
}


def phones(hass: HomeAssistant) -> list[str]:
    """The names of the notify services of the phones of the home."""
    return [s for s in hass.services.async_services().get("notify", {}) if s.startswith("mobile_app_")]


# What the person has to see first: the action and the target. Anything else is cut short, so a
# long free text (or many keys) cannot push the target out of the notification.
# NEEDS HARDWARE TEST: on a real phone (iOS and Android companion app), the notification shows
# "action: ..., name: ..." first, the origin line, and the "…" of a cut value, without being
# cut itself by the phone's own limit before the target.
HEAD_KEYS = ("action", "name", "area", "floor")
HEAD_CHARS, TAIL_CHARS, MAX_CHARS = 60, 40, 160


def _part(key: Any, value: Any, limit: int) -> str:
    text = str(value)
    return f"{str(key)[:20]}: {text[:limit]}{'…' if len(text) > limit else ''}"


def describe(tool: str, args: dict[str, Any]) -> str:
    items = [(key, value) for key, value in args.items() if value not in (None, "")]
    parts = [_part(k, v, HEAD_CHARS) for name in HEAD_KEYS for k, v in items if k == name]
    room = MAX_CHARS - len(tool) - 4 - sum(len(part) + 2 for part in parts)
    for key, value in sorted((i for i in items if i[0] not in HEAD_KEYS), key=lambda i: len(str(i[1]))):
        part = _part(key, value, TAIL_CHARS)
        if len(part) + 2 > room:
            parts.append("…")
            break
        parts.append(part)
        room -= len(part) + 2
    return f"{tool} ({', '.join(parts)})" if parts else tool


def _request_key(tool: str, args: dict[str, Any], origin: str, turn: str | None) -> str:
    """The same request however it is spelled, from the same origin in the same turn.

    Only what the request is about counts (``TARGET_KEYS``), spelled like the tools read names (case,
    accents, punctuation, small words and the order of the words do not matter): an extra argument
    does not make it another request.
    """
    target: dict[str, list[str]] = {}
    for key in TARGET_KEYS:
        given = args.get(key)
        values = given if isinstance(given, (list, tuple, set, frozenset)) else [given]
        words = {" ".join(sorted(textnorm.tokens(str(v)))) or textnorm.norm(str(v)) for v in values if v not in (None, "")}
        if words:
            target[key] = sorted(words)
    return json.dumps([tool, target, origin, turn], sort_keys=True, default=str)


def _refused(hass: HomeAssistant) -> dict[str, float]:
    """The requests refused on a phone not long ago (request key -> when); old ones are dropped."""
    store: dict[str, float] = hass.data.setdefault(DATA_REFUSED, {})
    now = time.monotonic()
    for key in [k for k, at in store.items() if now - at > REFUSAL_MEMORY]:
        store.pop(key)
    return store


def _until(left: float) -> str:
    """The wall-clock time, hh:mm, at which ``left`` seconds from now are over."""
    return (dt_util.now() + timedelta(seconds=left)).strftime("%H:%M")


def _tell_blocked(hass: HomeAssistant, left: float | None) -> None:
    """The one notification about a pause: created when it starts, dismissed when it ends or is lifted.

    NEEDS HARDWARE TEST: on the real Home Assistant, send more than MAX_SENT approval requests in a minute (a
    rule ``confirmed`` and a few timers, or a script): exactly one persistent notification "blocked until hh:mm"
    appears with the local time, it goes when the minute is over or after the service reset_approvals, and the
    phone gets no more questions of that kind meanwhile.
    """
    from homeassistant.components import persistent_notification

    try:
        if left is None:
            persistent_notification.async_dismiss(hass, BLOCK_ID)
            return
        title, message = BLOCKED_TEXTS.get(hass.config.language.split("-")[0], BLOCKED_TEXTS["en"])
        until = _until(left)
        persistent_notification.async_create(
            hass, message.format(until=until), title=title.format(until=until), notification_id=BLOCK_ID
        )
    except Exception:  # noqa: BLE001 - the notice is a courtesy, the pause does not depend on it
        LOGGER.debug("Could not tell about the pause of the approvals", exc_info=True)


def _pause_left(hass: HomeAssistant, origin: str) -> float | None:
    """Seconds left of the pause of this kind of origin, or None when it is not paused (an ended pause is forgotten)."""
    blocked: dict[str, float] = hass.data.setdefault(DATA_BLOCKED, {})
    left = blocked.get(origin, 0.0) - time.monotonic()
    if left > 0:
        return left
    if blocked.pop(origin, None) is not None and not blocked:
        _tell_blocked(hass, None)
    return None


# The start of what a paused kind of origin is told (the scheduler recognises it: that is not the fault of a schedule).
PAUSED = "too many approval requests were sent to the phone in the last minute"


def _paused_text(left: float) -> str:
    return f"{PAUSED}, so none is sent until {_until(left)}. Do not retry before then."


def async_reset(hass: HomeAssistant) -> None:
    """Lift every pause and forget the refusals and the count (the service, and the tests)."""
    for key in (DATA_BLOCKED, DATA_SENT, DATA_REFUSED):
        hass.data.setdefault(key, {}).clear()
    _tell_blocked(hass, None)


def _register_service(hass: HomeAssistant) -> None:
    """The service that lifts a pause: one for the home, registered once."""
    if hass.services.has_service(DOMAIN, SERVICE_RESET):
        return

    async def _reset(call: ServiceCall) -> None:
        async_reset(hass)

    hass.services.async_register(DOMAIN, SERVICE_RESET, _reset)


async def _clear(hass: HomeAssistant, service: str, tag: str) -> None:
    try:
        await hass.services.async_call(
            "notify", service, {"message": "clear_notification", "data": {"tag": tag}}, blocking=True
        )
    except Exception:  # noqa: BLE001 - a phone that is off is not a problem here
        LOGGER.debug("Could not clear the notification on %s", service)


def confirmer(hass: HomeAssistant) -> Callable[[str, dict[str, Any], Any], Awaitable[bool]]:
    """Build the confirmer to give to ``access.async_register_confirmer``."""

    _register_service(hass)

    async def confirm(tool: str, args: dict[str, Any], llm_context: Any) -> bool | str:
        origin = access.ORIGIN.get()
        refused = _refused(hass)
        request = _request_key(tool, args, origin, access.TURN.get())
        if request in refused:
            LOGGER.info("%s was refused on the phone a moment ago: nobody is asked again", tool)
            return "the person refused this same request on the phone a moment ago, so nobody was asked again."
        if request + EXPIRED in refused:
            LOGGER.info("%s was not answered on the phone a moment ago: nobody is asked again", tool)
            return "nobody answered this same request on the phone a moment ago, so nobody was asked again."
        if (left := _pause_left(hass, origin)) is not None:
            LOGGER.info("%s is refused without a question: approval requests of this kind are paused", tool)
            return _paused_text(left)
        targets = phones(hass)
        if not targets:
            LOGGER.warning("%s needs a phone approval but no phone (notify.mobile_app_*) is known", tool)
            return "no phone is known to ask for the approval."
        pending: set[str] = hass.data.setdefault(DATA_PENDING, set())
        if len(pending) >= MAX_PENDING:
            LOGGER.warning("Too many approvals are waiting: %s refused", tool)
            return "too many approvals are already waiting."
        now = time.monotonic()
        sent = [at for at in hass.data.setdefault(DATA_SENT, {}).get(origin, []) if now - at < RATE_WINDOW]
        if len(sent) >= MAX_SENT:
            left = RATE_WINDOW - (now - sent[0])
            hass.data.setdefault(DATA_BLOCKED, {})[origin] = now + left
            LOGGER.warning("Too many approval requests (%s): none is sent for %.0f s", origin, left)
            _tell_blocked(hass, left)
            return _paused_text(left)
        hass.data[DATA_SENT][origin] = [*sent, now]  # counted when it is sent, answered or not: an expiry counts too
        lang = hass.config.language.split("-")[0]
        title, allow, refuse, intro = TEXTS.get(lang, TEXTS["en"])
        intro = ORIGIN_INTRO.get(lang, ORIGIN_INTRO["en"]).get(access.ORIGIN.get(), intro)
        request_id = uuid.uuid4().hex[:10]
        yes_id, no_id = f"CLAUDE_YES_{request_id}", f"CLAUDE_NO_{request_id}"
        answer: asyncio.Future[bool] = hass.loop.create_future()

        def _on_action(event: Event) -> None:
            action = event.data.get("action")
            if action in (yes_id, no_id) and not answer.done():
                answer.set_result(action == yes_id)

        unsubscribe = hass.bus.async_listen(EVENT, _on_action)
        pending.add(request_id)
        payload = {
            "title": title,
            "message": f"{intro} {describe(tool, args)}",
            "data": {
                "tag": f"claude_{request_id}",
                "timeout": int(CONFIRM_TIMEOUT),
                "priority": "high",
                "ttl": 0,
                "push": {"interruption-level": "time-sensitive"},
                "actions": [
                    {"action": yes_id, "title": allow},
                    {"action": no_id, "title": refuse, "destructive": True},
                ],
            },
        }
        try:
            sent = await asyncio.gather(
                *(hass.services.async_call("notify", name, payload, blocking=True) for name in targets),
                return_exceptions=True,
            )
            if all(isinstance(result, Exception) for result in sent):
                LOGGER.warning("No phone could be reached for the approval of %s", tool)
                return "the phone could not be reached."
            async with asyncio.timeout(CONFIRM_TIMEOUT):
                approved = await answer
            LOGGER.info("Approval of %s on the phone: %s", tool, "yes" if approved else "no")
            if not approved:
                refused[request] = time.monotonic()
            return True if approved else "the person refused it on the phone."
        except TimeoutError:
            # NEEDS HARDWARE TEST: leave a real phone alone for 12 s: the retry of the same request in the same
            # turn is not sent ("nobody answered ... a moment ago"); the next turn of the user rings again.
            refused[request + EXPIRED] = time.monotonic()
            LOGGER.info("Nobody answered the approval of %s in %.0f s", tool, CONFIRM_TIMEOUT)
            return f"nobody answered on the phone within {CONFIRM_TIMEOUT:.0f} seconds."
        finally:
            unsubscribe()
            pending.discard(request_id)
            for name in targets:  # take the buttons away from the phones
                hass.async_create_task(_clear(hass, name, f"claude_{request_id}"))

    return confirm
