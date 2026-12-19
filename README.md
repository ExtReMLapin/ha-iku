# HA-Iku

Claude as the whole brain of your Home Assistant voice assistant, through your claude.ai subscription: it listens (its own speech recognition), thinks, remembers the conversation, answers in its own voice, and controls your home with real tool calls.

Why: a usual voice setup glues three separate parts together (speech-to-text, a language model, text-to-speech). Here all three are Claude's, in one session, so there is nothing to tune between them, and no API key to pay for. Reply sounds start about a second after you stop talking. You also get Internet access, timers, the choice of the Claude model by voice or in the interface, and per-tool access levels with phone confirmation.

Unofficial: it uses your claude.ai website session, not a documented API, so it can break when claude.ai changes.

Install: from your Home Assistant `config` folder, run the command below, restart Home Assistant, then add the "HA-Iku" integration and paste your claude.ai `sessionKey` cookie (the form explains where to find it).

```
curl -L https://github.com/ExtReMLapin/ha-iku/archive/refs/heads/main.tar.gz | tar xz --strip-components=2 -C custom_components ha-iku-main/custom_components/ha_iku
```
