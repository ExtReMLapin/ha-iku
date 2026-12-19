"""Ask a person to approve an action on their phone (the ``confirmed`` level of access.py).

A notification with two buttons goes to every phone that has the Home Assistant companion app
(the ``notify.mobile_app_*`` services). The answer comes back as the event
``mobile_app_notification_action``. The button ids carry a random number made for this single
request, so nothing the model says or does can answer in place of the person.

It fails on the safe side: no phone, no answer in 12 seconds, "Refuse" or too many requests
waiting all mean that the action is not done. This is the lock that holds even if the voice is
imitated (a television, a recording, a synthetic voice): it does not depend on who speaks.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from homeassistant.core import Event, HomeAssistant

from .const import DOMAIN, LOGGER

EVENT = "mobile_app_notification_action"
# The voice session of claude.ai gives up on a tool that takes more than about 15 s (measured
# on the bench: the turn ended 15 s after the call, with an apology). The answer must come
# before that, with some margin for sending the notification. 12 s is short for a person who
# has to find the phone: that is a documented limit of confirming inside a voice turn.
CONFIRM_TIMEOUT = 12.0
MAX_PENDING = 3
DATA_PENDING = f"{DOMAIN}_confirm_pending"

TEXTS = {
    "fr": ("Claude demande ton accord", "Autoriser", "Refuser", "Une demande vocale veut faire :"),
    "en": ("Claude asks for your approval", "Allow", "Refuse", "A voice request wants to do:"),
}


def phones(hass: HomeAssistant) -> list[str]:
    """The names of the notify services of the phones of the home."""
    return [s for s in hass.services.async_services().get("notify", {}) if s.startswith("mobile_app_")]


def describe(tool: str, args: dict[str, Any]) -> str:
    parts = [f"{key}: {value}" for key, value in args.items() if value not in (None, "")]
    return (f"{tool} ({', '.join(parts)})" if parts else tool)[:160]


async def _clear(hass: HomeAssistant, service: str, tag: str) -> None:
    try:
        await hass.services.async_call(
            "notify", service, {"message": "clear_notification", "data": {"tag": tag}}, blocking=True
        )
    except Exception:  # noqa: BLE001 - a phone that is off is not a problem here
        LOGGER.debug("Could not clear the notification on %s", service)


def confirmer(hass: HomeAssistant) -> Callable[[str, dict[str, Any], Any], Awaitable[bool]]:
    """Build the confirmer to give to ``access.async_register_confirmer``."""

    async def confirm(tool: str, args: dict[str, Any], llm_context: Any) -> bool | str:
        targets = phones(hass)
        if not targets:
            LOGGER.warning("%s needs a phone approval but no phone (notify.mobile_app_*) is known", tool)
            return "no phone is known to ask for the approval."
        pending: set[str] = hass.data.setdefault(DATA_PENDING, set())
        if len(pending) >= MAX_PENDING:
            LOGGER.warning("Too many approvals are waiting: %s refused", tool)
            return "too many approvals are already waiting."
        title, allow, refuse, intro = TEXTS.get(hass.config.language.split("-")[0], TEXTS["en"])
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
            return True if approved else "the person refused it on the phone."
        except TimeoutError:
            LOGGER.info("Nobody answered the approval of %s in %.0f s", tool, CONFIRM_TIMEOUT)
            return f"nobody answered on the phone within {CONFIRM_TIMEOUT:.0f} seconds."
        finally:
            unsubscribe()
            pending.discard(request_id)
            for name in targets:  # take the buttons away from the phones
                hass.async_create_task(_clear(hass, name, f"claude_{request_id}"))

    return confirm
