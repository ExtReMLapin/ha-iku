"""What the Claude voice services have in common: the languages they speak."""

from __future__ import annotations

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

