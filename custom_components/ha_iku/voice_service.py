"""What the Claude voice services have in common: the languages they speak."""

from __future__ import annotations

from .const import LOGGER

# Languages of the voice service. A code outside this list is NOT rejected: the service silently
# handles it as English. Only add a code after checking it against real audio.
SUPPORTED_LANGUAGES = [
    # Documented.
    "cs",
    "da",
    "de",
    "el",
    "en",
    "es",
    "fr",
    "hi",
    "id",
    "it",
    "ja",
    "ko",
    "nl",
    "no",
    "pl",
    "pt",
    "ru",
    "sv",
    "tr",
    "uk",
    # Undocumented, verified working.
    "ar",
    "ca",
    "fi",
    "he",
    "hu",
    "ro",
    "th",
    "vi",
    "zh",
]


# Base codes already reported, so that each unknown language is logged once per run.
_REPORTED_LANGUAGES: set[str] = set()


def note_language(language: str | None) -> bool:
    """Log (once per language) that a language is outside the list; return whether it is supported.

    The service handles an unknown code as English, without any error, so the turn goes on.
    """
    code = str(language or "").replace("_", "-").split("-")[0].strip().lower()
    if code in SUPPORTED_LANGUAGES:
        return True
    if code not in _REPORTED_LANGUAGES:
        _REPORTED_LANGUAGES.add(code)
        LOGGER.warning(
            "Language %r is not in the list of the Claude voice service: it is handled as English", language
        )
    return False
