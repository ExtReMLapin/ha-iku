"""Tell the owner when claude.ai refuses for a usage limit or an expired session.

claude.ai answers HTTP 429 when the account reached its usage limit and HTTP 401/403 when the
session cookie is no longer valid. Both are counted in ``hass.data`` and shown as a persistent
notification, at most once an hour for each kind. A 429 given to a cookie that has no
``anthropic-device-id`` is the known rate limit of such sessions (see ``voice_web.with_device_id``),
not a usage limit: it is neither counted nor announced.
"""

from __future__ import annotations

import time
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN, LOGGER

DATA_ALERTS = f"{DOMAIN}_usage_alerts"
NOTIFICATION_PREFIX = f"{DOMAIN}_usage_"
# At most one notification per kind in this many seconds.
NOTIFY_INTERVAL = 3600
# Same cookie name as voice_web.DEVICE_COOKIE (not imported: voice_web imports this module).
DEVICE_COOKIE = "anthropic-device-id"

QUOTA = "quota"
AUTH = "auth"

# kind -> language -> (title, message)
TEXTS: dict[str, dict[str, tuple[str, str]]] = {
    QUOTA: {
        "en": (
            "Claude: usage limit reached",
            "Claude has reached its usage limit. The voice assistant will answer again once the "
            "limit is lifted (see your claude.ai account for the time).",
        ),
        "fr": (
            "Claude : limite d'usage atteinte",
            "Claude a atteint sa limite d'usage. L'assistant vocal répondra de nouveau quand la "
            "limite sera levée (l'heure est indiquée dans votre compte claude.ai).",
        ),
    },
    AUTH: {
        "en": (
            "Claude: website session expired",
            "The claude.ai cookie has expired. Log in again and give the new cookie in the "
            "integration's Reconfigure menu (Settings, Devices & services).",
        ),
        "fr": (
            "Claude : session expirée",
            "Le cookie claude.ai a expiré, reconnectez-vous et donnez le nouveau cookie dans le "
            "menu Reconfigurer de l'intégration (Paramètres, Appareils et services).",
        ),
    },
}


def _now() -> float:
    return time.monotonic()


def classify(status: int, cookie: str | None = None) -> str | None:
    """Return ``quota`` for a usage limit, ``auth`` for an expired session, else ``None``.

    ``cookie`` is the Cookie header that was sent: a 429 without a device id is the known
    device-id rate limit, not a usage limit. Pass ``None`` when the cookie is not known.
    """
    if status in (401, 403):
        return AUTH
    if status == 429:
        if cookie is not None and f"{DEVICE_COOKIE}=" not in cookie:
            return None
        return QUOTA
    return None


def _state(hass: HomeAssistant) -> dict[str, Any]:
    if DATA_ALERTS not in hass.data:
        hass.data[DATA_ALERTS] = {
            "counts": {QUOTA: 0, AUTH: 0},
            "last_notice": {},
        }
    return hass.data[DATA_ALERTS]


def counts(hass: HomeAssistant) -> dict[str, int]:
    """How many usage-limit and expired-session errors were seen since Home Assistant started."""
    return dict(_state(hass)["counts"])


def _text(hass: HomeAssistant, kind: str) -> tuple[str, str]:
    language = (getattr(hass.config, "language", None) or "en").lower()
    texts = TEXTS[kind]
    return texts["fr"] if language.startswith("fr") else texts["en"]


@callback
def note_status(hass: HomeAssistant, status: int, cookie: str | None = None) -> str | None:
    """Count an HTTP status from claude.ai and notify when it is a limit or an expired session."""
    kind = classify(status, cookie)
    if kind is None:
        return None
    state = _state(hass)
    state["counts"][kind] += 1
    now = _now()
    last = state["last_notice"].get(kind)
    if last is not None and now - last < NOTIFY_INTERVAL:
        return kind
    state["last_notice"][kind] = now
    title, message = _text(hass, kind)
    LOGGER.warning("claude.ai refused the request (HTTP %s): %s", status, kind)
    persistent_notification.async_create(
        hass, message, title=title, notification_id=f"{NOTIFICATION_PREFIX}{kind}"
    )
    return kind
