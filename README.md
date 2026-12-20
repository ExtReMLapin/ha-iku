# HA-Iku

Claude as the whole brain of your Home Assistant voice assistant, through your claude.ai subscription: it listens (its own speech recognition), thinks, remembers the conversation, answers in its own voice, and controls your home with real tool calls.

Why: a usual voice setup glues three separate parts together (speech-to-text, a language model, text-to-speech). Here all three are Claude's, in one session, so there is nothing to tune between them, and no API key to pay for. Reply sounds start about a second after you stop talking. You also get Internet access, timers, the choice of the Claude model by voice or in the interface, and per-tool access levels with phone confirmation.

Unofficial: it uses your claude.ai website session, not a documented API, so it can break when claude.ai changes.

Install: from your Home Assistant `config` folder, run the command below, restart Home Assistant, then add the "HA-Iku" integration and paste your claude.ai `sessionKey` cookie (the form explains where to find it). A direct link to the form: `<your Home Assistant address>/config/integrations/dashboard/add?domain=ha_iku`.

```
curl -L https://github.com/ExtReMLapin/ha-iku/archive/refs/heads/main.tar.gz | tar xz --strip-components=2 -C custom_components ha-iku-main/custom_components/ha_iku
```

## What it does

HA-Iku adds four entities to Home Assistant. Three of them are the stages of an Assist pipeline. Put all three in the same pipeline.

- **Claude voice mode** (speech-to-text). It streams the microphone audio to a voice session of claude.ai. The server finds the end of your sentence. The text it returns is what Claude heard.
- **Claude conversation** (conversation agent, one is created at setup). It takes the reply of that same session and gives it to Assist: the text, and the tool calls as they run. It has no model of its own.
- **Claude text-to-speech**. It plays the audio that the same session produced. It can also speak other messages (announcements, for example) with the claude.ai voices. The voice and the speed are options of each call. The default voice is `fr-douce`.
- **Claude model** (select). It chooses which Claude model answers. See "Choosing the model".

### A spoken turn

1. Assist sends the audio to the speech-to-text entity. The integration opens a voice session on claude.ai and registers the home tools in it.
2. claude.ai transcribes, reasons and speaks. When Claude calls a tool, the integration runs it inside Home Assistant and posts the result back to the session.
3. The transcript goes to Assist. The conversation entity recognises it as the turn that is already being answered and streams the reply text. The text-to-speech entity streams the audio of the same session.

If the pipeline uses another speech-to-text engine, the conversation entity does not find a waiting voice turn. It then treats the sentence as typed text.

### Typed text

Text typed in the Assist window goes to the same claude.ai conversation, with the same tools, in writing. The integration reads the answer stream, runs the tools that Claude asks for, and returns the final text. A timer that ends comes back the same way.

### Tools

Claude only sees the tools below. Tools that Home Assistant itself provides are offered only if Home Assistant provides them and the entities are exposed to Assist.

- Devices: `turn_on`, `turn_off`, `set_light`, `set_thermostat`, `set_fan_speed`, `turn_off_everything` (lights only unless asked for plugs or appliances)
- Locks, covers and valves: `lock`, `cover` (shutters, blinds, gate, garage door), `valve` (water, gas)
- Finding devices: `find_devices` (live search, for big homes)
- Schedules: `manage_schedules` ("every evening at 11 pm": create after a read-back and a yes, list, cancel)
- Media: `pause_media`, `resume_media`, `next_track`, `previous_track`, `set_volume`, `change_volume`
- State and time: `get_state`, `get_datetime`, `who_is_home`, `get_forecast`
- Lists and agenda: `read_list`, `add_to_list`, `check_off_list`, `get_calendar_events`
- History: `get_history`, `search_statistics` (only for entities exposed to Assist)
- Timers: `set_timer`, `manage_timers`
- Other: `send_notification` (to a phone of the home), `set_model`
- Scripts that you exposed to Assist are offered as tools too.
- Only when an identity provider is registered: `who_is_speaking`, `list_people`, `get_permissions`

Web search is done by claude.ai itself. It is not one of the tools above.

After `turn_on`, `turn_off` and `set_light` the integration reads the state back, and only says "done" if the device really changed. An alarm is read-only: it is never armed or disarmed by voice. `turn_on` and `turn_off` can never reach a lock, a gate, a shutter, a valve or a garage door. Only `lock`, `cover` and `valve` can. Without a name, `cover` moves only shutters, blinds and curtains.

### Timers

`set_timer` builds on the delayed commands of Home Assistant, with a delay or a time of day ("at 11 pm"). Pending timers survive a restart of Home Assistant. When the time is up, Claude is woken in the same conversation, with the instruction it gave itself. It can use any tool before it speaks. The result is announced on the satellite that heard the request. The conversation is kept alive while a timer runs. `manage_timers` lists and cancels timers.

### History

Every spoken turn lives in a claude.ai conversation named `HA voice <date> <time>`. The integration reuses a conversation until it has been idle for 15 minutes (never while a timer runs), and archives it on claude.ai after 10 minutes of silence. Nothing about a conversation is written on the Home Assistant host. The `get_history` and `search_statistics` tools answer questions about the past values of your devices.

### Conversations filed in a claude.ai project

The conversations go into a private claude.ai project called "Home Assistant voice". The instructions of that project carry the assistant's persona and an overview of the devices exposed to Assist, grouped by room. The voice mode takes no system prompt, so this project is where those instructions live. They are refreshed each time a new conversation starts.

### Choosing the model

The default is Haiku. Choose the model in the integration's **Configure** button (Settings, Devices & services, HA-Iku, on the `Claude` line) or with the gear of the conversation agent (also reachable from the Assist screen). Both hold the voice and the speed too, and show the model that answers now. The same choice is available as the `Claude model` selector, by voice (`set_model`), and with the `ha_iku.set_tts_voice` service: they all change the same saved setting, so a change made by voice shows in the menu the next time you open it.

- Haiku and Sonnet are applied at once.
- Heavier models (Opus, and the top-tier Fable and Mythos) come with a warning: they use your subscription allowance faster, and in the author's tests Opus started to speak a little later than Haiku. By voice, such a change is refused the first time. It is applied only if you ask again in a later sentence, within three minutes. From the selector or the service, it is applied at once, with a persistent notification.
- claude.ai may answer with another version than the one requested. The selector shows the last model that claude.ai reported.

### Access levels and phone confirmation

By default every exposed tool works. You can add rules in `claude_access.yaml` in the Home Assistant configuration folder. A rule applies to a tool, optionally only for some arguments, and has a level:

```yaml
tools:
  lock:     {when: {action: unlock}, level: confirmed}
  cover:    {when: {action: open},   level: confirmed}
  manage_timers: {level: identified}
```

- `everyone` (the default).
- `confirmed`: a person who is present approves on their phone. A notification with Allow and Refuse buttons goes to every `notify.mobile_app_*` service. No phone, no answer within 12 seconds, a refusal, or more than three requests waiting all mean "not done". This works without any speaker recognition and does not depend on who speaks.
- `identified`, and the `people` list: they need to know who is speaking, which this integration cannot tell by itself. They have effect only if an identity provider is registered. Without one, they are not enforced.

The file is reloaded when it changes. A refusal is reported to Claude as a plain sentence. The check fails closed: an unknown level counts as `confirmed`, a level that needs a way to check (identity provider, phone) and has none refuses, and a broken file keeps the last good rules (with none, only reading, locking and closing pass). A separate constant, `CONFIRM_ACCESS` in `voice_tools.py`, turns on a spoken "yes" in a later turn before unlocking or opening. It is off by default.

Every action on a lock, a gate or a garage door writes a log line and fires the event `ha_iku_access` (`entity_id`, `action`, `source`).

### Who is speaking

The integration does not recognise voices. It offers a socket for a separate provider that does: the provider receives the audio of each turn in parallel, says who spoke, and may refuse tools with its own reason. See `CLAUDE.md` for the contract.

### Services and events

- `ha_iku.set_tts_voice`: `voice`, `speed` (0.7 to 1.5) and `model`. Persistent.
- `ha_iku.set_web_session`: give a new cookie from a script. It is checked against claude.ai first.
- `ha_iku.archive_conversations`: export and tidy the voice conversations now (also done once a day).
- `ha_iku.reset_approvals`: lift the pause of phone approvals (see Access levels).
- Events: `ha_iku_voice_turn` (timings of a turn, no text), `ha_iku_timer_finished` (no text), `ha_iku_access`.

## Setup

Add the "HA-Iku" integration. The form asks for the value of your claude.ai `sessionKey` cookie. In a browser where you are signed in to claude.ai, open the developer tools (F12), then Application (Chrome, Edge) or Storage (Firefox), then Cookies, `https://claude.ai`, and copy the value of `sessionKey`. The form checks it against claude.ai, then keeps it in the private storage of Home Assistant. It is never shown again. The form also has a box, ticked by default: "Create the Claude assistant and make it the default". It creates an Assist assistant named `Claude` on the three entities, in the language of your Home Assistant, with the matching voice, and with "prefer local commands" off (Claude does the understanding). Untick it to build the pipeline yourself (Settings, Voice assistants, Add assistant) and select the three Claude entities in it. A notification then says where to change the model.

To talk to it with a browser microphone, Home Assistant must be reached over HTTPS (or from `localhost`): browsers refuse the microphone on plain `http://` addresses. Typing in the Assist window works everywhere.

When the session ends, Home Assistant asks for a new cookie. About ten days before the estimated end, a notification asks you to renew it from the integration's Reconfigure menu.

## Known limits

- The cookie gives access to your whole claude.ai account and it expires. The session lasts about 28 days when claude.ai gives no date. The integration keeps the renewed cookies that claude.ai sends back.
- It needs Internet. The audio, the transcripts and the reasoning all go through claude.ai. Nothing is processed locally.
- The voice session of claude.ai gives up on a tool that takes more than about 15 seconds (measured on a test bench). Tools must answer faster. This is why the phone confirmation waits only 12 seconds.
- The interface is not official or documented. It can change or close without notice. The terms of use have not been checked for this use.
- The audio and the transcripts appear in your claude.ai history. Nothing is written on the Home Assistant host.
- A timer that ends, or a schedule being replayed, never unlocks, opens, runs a script or a button, and cannot create or cancel a schedule: nobody is there to say yes.
- Anyone who can be heard is treated as the owner, unless you add rules and an identity provider. Do not expose a lock or a gate to Assist if that is not acceptable.
- The speaker's identity reaches Claude only through tool results. A turn where Claude calls no tool carries no identity. Typed text and the end of a timer have no speaker.
- One entry only, so one claude.ai account for the whole home.
- Designed for one speaker at a time. Two rooms talking together are not supported: the turns can cross, and every voice shares one claude.ai conversation (and its memory) for 15 minutes.
- The room of the satellite is not used for device commands unless you turn on the options "satellite room" and "one conversation per satellite" (off by default, not yet tried on a real satellite: see the options menu). Claude is told not to guess a room, so it asks which one if you do not name it.
- Timers are delayed commands, not native timers: no ring, no LED, lost when Home Assistant restarts. The announcement of a timer works with one satellite only.
- Music: pause, resume, next, previous and volume only. No "play this" by name.
- No local fallback. Without Internet or with an expired cookie, voice does not work at all.
- Not tested, and possibly wrong: sentence triggers and "prefer handling commands locally" (an action might run twice), `ask_question`, `start_conversation`, announcements to several satellites. No broadcast or intercom tool.
- It has been tested with generated speech and typed text on a test instance, not with a satellite, a real room or a real phone.
