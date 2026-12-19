# CLAUDE.md

Guide for a coding agent working on this repository. All paths are relative to the repository root.

## What this is

HA-Iku is a custom Home Assistant integration (domain `ha_iku`, code in `custom_components/ha_iku/`). Claude is the whole brain of an Assist voice pipeline: speech recognition, reasoning and voice all come from the voice mode of claude.ai, reached with the user's claude.ai session cookie. The home tools run inside Home Assistant. The claude.ai interface is unofficial and undocumented, so any part of it can change.

Targets Home Assistant 2026.12 on Python 3.14. `hacs.json` sets 2026.9.0 as the minimum: `schema_compat.py` needs the `probatio` library, which Home Assistant ships from 2026.9.

`docs/` and `tools/` may exist in a working copy. They are git-ignored notes and bench scripts, not part of the published code. Do not rely on them and do not commit them.

## File map

Everything below is in `custom_components/ha_iku/`.

- `__init__.py`: entry setup. Loads the cookie (raises reauth if there is none), registers the tools API and the phone confirmer, forwards to the four platforms (conversation, select, stt, tts), reloads on entry change. Removes legacy sign-in keys from the entry.
- `const.py`: `DOMAIN`, `LOGGER`, legacy entry keys.
- `config_flow.py`: the form (name + `sessionKey` cookie), reauth, reconfigure, the conversation subentry, and the options menu (model, voice, speed, with a confirmation step and warning for heavy models; it reads and writes the same saved settings as `tts.async_set_voice`). One entry only.
- `web_archive.py`: cookie parsing and checking (`normalize_cookie`, `async_set_web_session`), session-age warnings, Markdown export of conversations to `claude_conversations/`, archiving on claude.ai, the services `set_web_session` and `archive_conversations`, a daily tidy.
- `voice_web.py`: the core. `VoiceWeb` holds the cookie (private `Store`), the organisation, the current claude.ai conversation, the claude.ai project, and the hand-off between the three Assist stages. `VoiceTurn` is one spoken turn: WebSocket to claude.ai, microphone feed, frame and SSE parsing, tool execution, watchdog.
- `stt.py`: speech-to-text entity. Opens a `VoiceTurn`, pumps the audio into it, waits for the transcript, hands the turn over.
- `conversation.py`: conversation entity. Claims the voice turn whose transcript it receives and streams its text and tool calls into the chat log. Any other text becomes a typed turn. Also handles the end of a timer.
- `tts.py`: text-to-speech entity, the persisted voice/speed/model settings (`async_set_voice`), the `set_tts_voice` service. Plays the audio of a claimed voice turn, or synthesises other messages.
- `voice_tts.py`: client of the claude.ai text-to-speech WebSocket, voice lists, WAV helpers, sentence splitting.
- `voice_service.py`: the language list of the voice service.
- `text_turn.py`: a typed turn. Posts to the `/completion` route of the conversation, reads the SSE stream, runs tools, posts results, returns the final text.
- `voice_tools.py`: what Claude sees. Allowed Home Assistant tools and the names Claude sees, our own tool specs (`lock`, `cover`, `turn_off_everything`, `manage_timers`), the persona text, the home overview, result formatting, the guard that keeps `turn_on`/`turn_off` away from locks and covers, `CONFIRM_ACCESS`.
- `tool_runner.py`: `async_execute_tool`, shared by voice and typed turns. Runs the access check, dispatches to the right tool, stamps the speaker line, truncates the result.
- `extra_tools.py`: `get_forecast`, `send_notification`, and the history tools narrowed to exposed entities.
- `api.py`: the `llm.API` registered per conversation agent: Assist's tools + `who_is_home` + the history tools.
- `timers.py`: timers tagged `[timer <id>]`, linked to the claude.ai conversation that set them; listing, cancelling, the prompt used when one ends, the announcement.
- `models.py`: the account's model list (read from claude.ai, cached 6 h), model resolution, warnings, the `set_model` tool and its two-turn confirmation for heavy models.
- `select.py`: the model selector entity.
- `access.py`: the rule check (`claude_access.yaml`, levels, people) and the confirmer socket.
- `identity.py`: the identity provider socket and its three optional tools.
- `phone_confirm.py`: the built-in confirmer, a notification with Allow/Refuse on `notify.mobile_app_*`.
- `schema_compat.py`: re-exports `probatio.to_openapi` for tool schemas.
- `services.yaml`, `strings.json`, `translations/{en,fr}.json`: service and form texts. The cookie instructions in the forms live here.
- `manifest.json`: `after_dependencies` are `assist_pipeline` and `intent`; `dependencies` are `conversation`, `stt`, `tts`.

## Flow of a spoken turn

1. `stt.py` creates a `VoiceTurn` and calls `async_open`: it builds the tool list (`voice_tools.build_tools`), gets or creates the claude.ai conversation (`VoiceWeb.async_conversation`, which also syncs the project instructions when a new conversation starts), and opens the WebSocket `/api/ws/voice/...` with the language, voice, speed and model as parameters.
2. On `session_server_initialized` the turn registers the tools (`tools_register`) and flushes the audio it buffered. `stt.py` keeps feeding 16 kHz mono 16-bit PCM. The identity provider, if any, receives the same chunks.
3. claude.ai sends `message_complete` for the human message (transcript), then the answer as SSE events. Text deltas go to `text_q`, binary frames to `audio_q`. A `tool_use` block that is not a server tool (`SERVER_TOOLS`, i.e. `web_search`) is queued for the conversation entity and executed by `_run_tool`.
4. `_run_tool` waits up to 2 s for the conversation entity to claim the turn (so `llm_context` is known), calls `async_execute_tool`, then posts the result to `/tool_result`.
5. The transcript is resolved when claude.ai starts to answer, or 3 s after the last human message. `stt.py` returns it and calls `VoiceWeb.hand_over`.
6. `conversation.py` calls `VoiceWeb.claim` with the text it received. If the normalised text matches the pending transcript within 30 s, it takes the turn and streams `text_q` as the reply. Otherwise it is a typed turn.
7. `tts.py` calls `take_speaking` and streams `audio_q`, then closes the turn. Closing schedules the Markdown export of the conversation.

A turn is dropped by a watchdog after 90 s.

## Flow of a typed turn

`conversation.py` finds no pending voice turn and calls `text_turn.async_text_turn`: get or create the conversation, build the tools, POST the prompt to `/completion` with the tools, parse the SSE stream, and for each client tool call run `async_execute_tool` and POST the result while the stream is open. Text said before a tool call is discarded. The final text is the answer. The whole turn has a 120 s limit. A typed turn has no `turn_id`, so there is no speaker. A timer that ends arrives as text starting with `[timer <id>]`. `conversation.py` retrieves the record, wakes Claude in the conversation that set it (a new one if that one is gone), and announces the answer on the satellite.

## Conventions

- Tool names are the ones Claude sees (plain verbs: `turn_on`, `lock`, `cover`, `set_timer`, `set_model`, `get_state`...), not Home Assistant's. The mapping is `TOOL_NAMES` in `voice_tools.py`. Access rules, the identity provider and the logs use the Claude-facing names. The real Home Assistant name is in the `names` map built by `build_tools`.
- A Home Assistant tool is sent to Claude only if it is in `ALLOWED_TOOLS` (or is an exposed script `script__*`). To offer a new one, add it there and give it a name and a description in `TOOL_NAMES`.
- Behaviour lives in tool names, descriptions and results, not in the prompt. Keep `VOICE_PERSONA` short.
- Domain is `ha_iku`. Events: `ha_iku_voice_turn`, `ha_iku_timer_finished`, `ha_iku_access`. Home Assistant data keys are prefixed `ha_iku_`.
- Code, comments, tool texts, persona and documentation are in English. Claude replies in the user's language. User-visible strings of the config flow go through `strings.json` and `translations/`.
- A tool result that is a failure starts with "Not done:" and says what to do next. A success usually starts with "Done". Results are capped at 6000 characters.
- Only entities exposed to Assist (`async_should_expose(hass, "conversation", ...)`) may be reached.
- No secret in the code, logs, tests, commit messages or documentation.

## Identity and authorization contract

`access.async_check` runs before every tool, for voice and typed turns. It returns `None` to allow, or the text Claude is told.

An identity provider is any object registered with `identity.async_register_provider(hass, provider)`. Methods:

- `async_identify(turn_id, llm_context) -> str | None`: required. A name, or `None` for nobody known. Waited for at most 2 s when a rule needs it, 1 s when stamping a tool result. A late answer is `identity.LATE`, which is not the same as nobody known.
- `start_turn(turn_id, language)` and `feed(turn_id, pcm)`: optional. Called at the beginning of a spoken turn and for each audio chunk.
- `async_authorize(tool, args, speaker, llm_context) -> str | None`: optional. `None` allows. A sentence refuses, and Claude is told that sentence. An exception counts as a refusal.
- `people() -> list[str]`: optional. Adds the `list_people` tool.
- `async_permissions(person, speaker, llm_context)`: optional. Adds the `get_permissions` tool.

`who_is_speaking` exists whenever a provider is registered. Each spoken tool result gets a line `Speaker (voice recognition): <name>.` (or `nobody known`, or `not known yet`). A turn with no tool call carries no identity.

Rules file `claude_access.yaml` (Home Assistant config folder, reloaded on change):

- `level: everyone | identified | confirmed`, optional `when: {arg: value}` (all must match as strings), optional `people: [names]` (case-insensitive).
- `identified` and `people` need a provider. Without one they are not enforced. This is deliberate, and documented.
- `confirmed` calls the registered confirmer. `phone_confirm.py` registers one at setup. The confirmer returns `True` for yes. Anything else (`False` or a sentence) means no.

Meaning of a refusal: a refusal is "Not done: <reason>", followed by `ONLY_THIS_REQUEST` (all of them except "could not be identified in time", which only asks the user to repeat). That sentence is needed: without it, Claude remembers the refusal and refuses again, without calling the tool, when someone else speaks. Keep it on every new refusal text.

`CONFIRM_ACCESS` in `voice_tools.py` is a separate, off-by-default protection: opening or unlocking needs the same order again in a later turn. `models.set_model` uses the same idea for heavy models: the same request must come in a later turn within 3 minutes.

## Security rules, never to break

- The claude.ai cookie is a secret. Never read, print, log, copy or commit it. It lives in the private `Store` `ha_iku.session`. An old drop-box file `claude_web_session.txt` (and `claude_web_session.expires`) in the configuration folder is imported and deleted by `VoiceWeb._async_take_dropbox`. Do not open such a file. Never put a cookie in an example, a test fixture or a service call you write down.
- Do not edit by hand the files in Home Assistant's `.storage` folder. A hand edit has corrupted the registry before. Change state through the Home Assistant interface or API.
- Debug logging writes `claude_audit/` (transcripts, tool arguments and results). It is git-ignored and must stay so. Do not paste its content anywhere.
- Publish nothing (push, release, issue, pull request, directory submission) without the owner's agreement. Do not run commands that write to git unless asked.
- The dangerous Home Assistant tools (free service calls, creating automations, editing dashboards) are deliberately not offered to the voice. Do not add them.
- A new tool that reaches an entrance (lock, gate, garage, valve) must go through the access check and fire `ha_iku_access`, like `lock` and `cover`.

## Known traps

- About 15 seconds per tool: the voice session of claude.ai abandons a tool that has not answered by then (measured on a bench, the turn ended with an apology). Nothing in the code enforces it. Keep every tool fast. This is why `phone_confirm.CONFIRM_TIMEOUT` is 12 s.
- `turn_id` must be passed to `async_execute_tool` for voice turns. It is the key for the identity cache and for the speaker line. Without it a spoken turn looks like typed text: no speaker, `identified` rules refuse. Typed turns pass `turn_key` instead, used only by `set_model` to tell one typed turn from the next. `token` is another per-turn value, used by `lock` and `cover` for the spoken confirmation.
- A session without the `anthropic-device-id` cookie is rate limited by claude.ai (HTTP 429 from the second message on, even with a valid `sessionKey`). Found by bisecting the cookies of a real browser session: `sessionKey` plus any random UUID as `anthropic-device-id` is enough. `voice_web.with_device_id` adds one when the cookie has none, so the user only has to give `sessionKey`.
- One cookie, and it rotates. claude.ai sends new cookie values back and `_async_keep_new_cookies` stores them, only for cookie names already held. The stored copy is the current one. Do not reuse an older copy elsewhere, and do not assume two places can share one session.
- The instructions of the claude.ai project (persona and device overview) are synced only when a new conversation is created, and only if their digest changed. A device exposed later is not in the overview until the conversation is renewed (idle for 15 minutes). `get_state` reads live values.
- The tool list is built before Home Assistant says which satellite speaks (`llm_context` is `None` at `async_open`), so a tool that depends on the satellite must read it when it runs, as `timers.active_satellite` does.
- The model name is not validated by the voice route: an unknown name is answered by an Opus, the heaviest choice. Always go through `models.async_check_model`. claude.ai may also answer with another version than the one asked.
- A language code outside `voice_service.SUPPORTED_LANGUAGES` is handled as English without an error. Check real audio before adding one.
- `async_prewarm_tts` in `tts.py` is defined and not called anywhere.
- Home Assistant 2026.12 on Python 3.14: write code for that interpreter. Check Home Assistant's own source for an API before using it, as these interfaces move between releases.

## Testing without hardware

- Never test on the user's own Home Assistant. Use a throwaway instance, for example the Home Assistant container in Docker, with the demo integration for devices, on a separate port and a separate configuration folder. Copy only `custom_components/ha_iku/` into it.
- Voice can be tested with generated speech: render a sentence with a local text-to-speech, send it through an Assist pipeline run over the WebSocket API, and read the answer and the first-sound delay. Typed text and timers can be tested without audio.
- The phone confirmation can be tested with a fake `notify.mobile_app_*` service and by firing the `mobile_app_notification_action` event with the button ids the notification carried.
- An identity provider can be tested with a small fake object that has the methods above.
- Everything that goes through claude.ai needs a real session. Get the cookie from the owner through the integration's form or the `ha_iku.set_web_session` service. Never copy it to another place unless the owner asks, and never read it back.
- Debug logs: set the level of `custom_components.ha_iku` to debug. The level is lost on each restart. The log line "Model that answers" shows which model claude.ai used.
- Restart the container after a code change. Run a syntax and lint check on the files you touched.
- Not yet tested: a real satellite, a real room, a real phone, sentence triggers (they need "prefer handling commands locally", and Home Assistant might answer before the agent claims the turn).
- The text of a spoken answer is written far faster than it is read aloud. The voice session audio is closed only after `AUDIO_IDLE_SECONDS` without any sound (or at `playback_end`), never a fixed time after the text ends: a fixed 8 s cut the speech in the middle of a long answer. Home Assistant reopens the microphone when an answer ends with a question mark, so a cut audio looks like "it asked me to speak".
