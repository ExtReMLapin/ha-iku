# HA-Iku

Lets Claude, through your claude.ai subscription, answer by voice in Home Assistant and control your home with real tool calls.

Install: from your Home Assistant `config` folder, run the command below, restart Home Assistant, add the "HA-Iku" integration, then give it your claude.ai session with the `ha_iku.set_web_session` service.

```
curl -L https://github.com/ExtReMLapin/ha-iku/archive/refs/heads/main.tar.gz | tar xz --strip-components=2 -C custom_components ha-iku-main/custom_components/ha_iku
```
