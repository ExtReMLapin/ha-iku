"""Shared constants."""

import logging

DOMAIN = "ha_iku"
LOGGER = logging.getLogger(__name__.rpartition(".")[0])

# Set in the entry data when the form asked for the assistant; setup creates it once, then removes it.
CONF_CREATE_ASSISTANT = "create_assistant"

# Entry keys that an earlier version used for a sign-in token. Setup deletes them.
LEGACY_ENTRY_KEYS = ("provider", "access_token", "refresh_token", "expires_at")
