"""Shared constants."""

import logging

DOMAIN = "ha_iku"
LOGGER = logging.getLogger(__name__.rpartition(".")[0])

# Failed tool results carry this mark; the runner replaces it with where the turn stands
# ("attempt 2 of 3: correct and try again", or "stop and say you could not").
RETRY_MARK = "<<RETRY>>"
MAX_ATTEMPTS = 3

# Set in the entry data when the form asked for the assistant; setup creates it once, then removes it.
CONF_CREATE_ASSISTANT = "create_assistant"

# Options for what needs a satellite (see satellite_ctx.py). All off by default; they are kept
# with the voice settings, and shown in the options form.
OPT_ROOM = "satellite_room"  # off | result | tools: tell Claude which room the request comes from
OPT_CONVERSATIONS = "satellite_conversations"  # off | auto | always: one claude.ai conversation per satellite
OPT_TIMER_CONTROLS = "timer_controls"  # add time to, pause and resume a timer
OPT_RELISTEN = "relisten"  # Claude may ask for the microphone to reopen after its reply

# Entry keys that an earlier version used for a sign-in token. Setup deletes them.
LEGACY_ENTRY_KEYS = ("provider", "access_token", "refresh_token", "expires_at")

# A tool of a spoken turn waits at most this long (seconds) for the conversation agent to take the
# turn, which is how Home Assistant tells which satellite speaks. It also never waits longer than
# what is left of the tool's own time: claude.ai gives up on a tool after TOOL_DEADLINE_SECONDS, and
# TOOL_RESERVE_SECONDS is kept to run the tool and post its result. The default is the old fixed wait,
# 2 s: a turn that is never claimed (speech recognition alone, no conversation agent of the plugin) makes
# every tool of the turn wait this long, and two tools in a row must stay far from the 15 s of claude.ai.
# A slow Home Assistant that claims the turn later than 2 s is the case for a longer wait: set this to 6.0
# (it is read at each call, nothing else to change; MIGRATION.md says how).
# NEEDS HARDWARE TEST: measure the real delay between the tool call and the claim on the Pi 4 with a real
# satellite (set LATENCY_LOG), then decide whether CONTEXT_WAIT_SECONDS should be longer than 2.0.
CONTEXT_WAIT_SECONDS = 2.0
TOOL_DEADLINE_SECONDS = 15.0
TOOL_RESERVE_SECONDS = 5.0
# Off by default: count and log, for each tool of a spoken turn, how long it waited for the context.
LATENCY_LOG = False
