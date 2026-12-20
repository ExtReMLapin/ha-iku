"""A timer ended while Claude could not be reached: say so locally.

When a timer ends, Claude is woken up in writing to carry out its instruction and to say the
result. If that written turn fails (cookie expired, network down), nothing would be spoken and
the user would never know the timer had ended. This module builds a short sentence without any
help from Claude, and sends it through the usual announcement path (``timers.async_announce``).
"""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from . import stt_fallback, timers
from .const import LOGGER

MAX_LABEL = 60

# Spoken when the timer ended and Claude could not be reached. {what} is the label of the timer.
_OUTAGE = {
    "en": "{what} is over, but Claude cannot be reached.",
    "fr": "{what} est terminé, mais Claude est injoignable.",
    "de": "{what} ist abgelaufen, aber Claude ist nicht erreichbar.",
    "es": "{what} ha terminado, pero no se puede contactar con Claude.",
    "it": "{what} è terminato, ma Claude non è raggiungibile.",
    "nl": "{what} is afgelopen, maar Claude is onbereikbaar.",
}

# The start of the sentence, with a label (the words of the timer) or without any.
_WITH_LABEL = {
    "en": "The timer \"{label}\"",
    "fr": "Le minuteur « {label} »",
    "de": "Der Timer „{label}“",
    "es": "El temporizador «{label}»",
    "it": "Il timer «{label}»",
    "nl": "De timer \"{label}\"",
}
_WITH_LENGTH = {
    "en": "The {length} timer",
    "fr": "Le minuteur de {length}",
    "de": "Der {length}-Timer",
    "es": "El temporizador de {length}",
    "it": "Il timer da {length}",
    "nl": "De timer van {length}",
}
_PLAIN = {
    "en": "The timer",
    "fr": "Le minuteur",
    "de": "Der Timer",
    "es": "El temporizador",
    "it": "Il timer",
    "nl": "De timer",
}


def label_of(record: dict[str, Any] | None, instruction: str) -> str:
    """The words that tell the user which timer this is: what it was for, if it was said."""
    text = " ".join((instruction or "").split())
    if text and text != timers.DEFAULT_INSTRUCTION:
        return text if len(text) <= MAX_LABEL else text[: MAX_LABEL - 1].rstrip() + "…"
    return ""


def outage_text(record: dict[str, Any] | None, instruction: str, language: str) -> str:
    """The sentence to say, in the language of the timer (English when it is not known)."""
    lang = (language or "en").split("-")[0].lower()
    if lang not in _OUTAGE:
        lang = "en"
    label = label_of(record, instruction)
    if label:
        what = _WITH_LABEL[lang].format(label=label)
    elif record and record.get("seconds"):
        what = _WITH_LENGTH[lang].format(length=timers.spoken_length(record["seconds"]))
    else:
        what = _PLAIN[lang]
    return _OUTAGE[lang].format(what=what)


async def async_announce_outage(
    hass: HomeAssistant, record: dict[str, Any] | None, instruction: str, language: str
) -> None:
    """Say, on the satellite that heard the request, that the timer ended without Claude."""
    text = outage_text(record, instruction, language)
    LOGGER.info("Timer ended and Claude could not be reached: %s", text)
    # The pipeline's own voice is Claude's, which is what is down: use another engine when there
    # is exactly one (stt_fallback.local_media_id), else the usual announcement (event and log).
    media_id = stt_fallback.local_media_id(hass, text, language)
    if media_id is None:
        await timers.async_announce(hass, text, (record or {}).get("satellite"))
    else:
        await timers.async_announce(hass, text, (record or {}).get("satellite"), media_id)
