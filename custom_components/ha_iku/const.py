"""Shared constants."""

import logging

DOMAIN = "ha_iku"
LOGGER = logging.getLogger(__name__.rpartition(".")[0])

# Entry keys that an earlier version used for a sign-in token. Setup deletes them.
LEGACY_ENTRY_KEYS = ("provider", "access_token", "refresh_token", "expires_at")
