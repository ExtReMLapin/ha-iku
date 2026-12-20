"""How a spoken name is compared: one normalisation for the tools that find a device and for the access rules.

The tools resolve a name with accents, punctuation, case and small words ("the", "la", "du") set
aside. A rule of ``claude_access.yaml`` that names a device must be read the same way, or a request
spelled a little differently ("la porte", "Porte.") reaches the same device and escapes the rule.
So both use this module instead of each keeping a copy.
"""

from __future__ import annotations

import re
import unicodedata

STOPWORDS = {
    "the", "a", "an", "le", "la", "les", "l", "du", "de", "des", "d", "un", "une", "au", "aux",
    "mon", "ma", "mes", "el", "los", "las", "der", "die", "das",
}


def norm(text: str | None) -> str:
    """Lower case, no accents, every run of other characters becomes one space."""
    text = unicodedata.normalize("NFKD", text or "")
    return re.sub(r"[^a-z0-9]+", " ", "".join(c for c in text if not unicodedata.combining(c)).lower()).strip()


def tokens(text: str | None) -> set[str]:
    """The words of a name that matter (``norm`` without the small words)."""
    return {t for t in norm(text).split() if t not in STOPWORDS}


def same_name(given: str, wanted: str) -> bool:
    """Could these two texts name the same thing? Doubt means yes (the caller is a safety check).

    The words of one must all be among the words of the other, which is how a spoken name finds a
    device whose full name is longer ("porte" finds "Porte entrée"). A text without any word (only
    punctuation, only small words) cannot be told apart from anything, so it matches.
    """
    a, b = tokens(given), tokens(wanted)
    if not a or not b:
        return True
    return a <= b or b <= a
