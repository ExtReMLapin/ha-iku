"""Conversation support: relays the replies of Claude's voice mode to Home Assistant.

Claude already answers inside the claude.ai voice session while the user speaks. This agent
hands that reply, its tool calls and its text to the Assist pipeline as the answer to the
turn. It has no model of its own: a message that did not come from a voice session is sent to
the same Claude conversation in writing, with the same tools (text typed in the Assist window,
and the end of a timer, which Home Assistant sends back as text).
"""

import asyncio
from homeassistant.components import conversation
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, llm
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import outage, satellite_ctx, timers, turn_origin
from .const import DOMAIN, LOGGER
from .text_turn import async_text_turn
from .voice_web import DATA_WEB, VoiceWebError, get_voice_web

Request = conversation.ConversationInput
ChatLog = conversation.ChatLog
Result = conversation.ConversationResult


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, add_entities: AddConfigEntryEntitiesCallback
) -> None:
    for agent in entry.subentries.values():
        if agent.subentry_type == "conversation":
            add_entities([HaIkuConversationEntity(entry, agent)], config_subentry_id=agent.subentry_id)


# Spoken when Claude produced nothing: Home Assistant must never be left without an answer.
_NO_ANSWER = {
    "en": "Sorry, I could not answer.",
    "fr": "Désolé, je n'ai pas pu répondre.",
    "de": "Entschuldigung, ich konnte nicht antworten.",
    "es": "Lo siento, no pude responder.",
    "it": "Mi dispiace, non ho potuto rispondere.",
    "nl": "Sorry, ik kon niet antwoorden.",
}

# Said when the written turn failed (the website refused, no session, timeout).
_FAILED = {
    "en": "Sorry, I could not reach Claude.",
    "fr": "Désolé, je n'arrive pas à joindre Claude.",
    "de": "Entschuldigung, ich erreiche Claude nicht.",
    "es": "Lo siento, no puedo contactar con Claude.",
    "it": "Mi dispiace, non riesco a raggiungere Claude.",
    "nl": "Sorry, ik kan Claude niet bereiken.",
}


class HaIkuConversationEntity(
    conversation.ConversationEntity,
    conversation.AbstractConversationAgent,
    Entity,
):
    """The conversation agent: it hands the voice session's reply to Assist."""

    supported_languages = MATCH_ALL
    _attr_supports_streaming = True
    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, entry: ConfigEntry, subentry: ConfigSubentry) -> None:
        """Initialize the agent."""
        self.entry = entry
        self.subentry = subentry
        self._attr_unique_id = subentry.subentry_id
        self._attr_device_info = dr.DeviceInfo(
            identifiers={(DOMAIN, subentry.subentry_id)},
            name=subentry.title,
            manufacturer="Claude",
            model="Voice mode",
            entry_type=dr.DeviceEntryType.SERVICE,
        )

    async def _async_handle_message(self, user_input: Request, chat_log: ChatLog) -> Result:
        web = self.hass.data.get(DATA_WEB)
        if web is not None and (turn := web.claim(user_input.text)) is not None:
            turn.llm_context = user_input.as_llm_context(DOMAIN)
            # NEEDS HARDWARE TEST: say "no" (a spoken turn without any tool) after Claude asks a yes/no
            # question for a schedule: the next request to schedule must ask again, not confirm.
            # NEEDS HARDWARE TEST: with one conversation per satellite, ask for a schedule on satellite A, speak
            # on satellite B ("what time is it"), then say yes on A: the schedule is created (the turn of B is
            # counted in its own conversation). With the shared conversation, B's turn ends A's request: ask again.
            # The conversation of the turn counts it: a person who speaks elsewhere does not end a waiting request.
            turn_origin.begin_turn(self.hass, turn.turn_id, getattr(turn, "_conv", None))  # a spoken "no" is a turn too
            satellite_ctx.note_claim(self.hass, turn, user_input)  # the estimate against the real device
            turn.claimed.set()
            return await self._async_handle_voice_turn(user_input, chat_log, turn)

        # Not a spoken turn: typed text, or a timer that ends. Claude answers in writing.
        lang = (user_input.language or "en").split("-")[0]
        try:
            answer = await self._async_written_turn(user_input, lang)
        except (VoiceWebError, TimeoutError, OSError) as err:
            LOGGER.warning("The written turn failed: %s", err)
            answer = ""
        chat_log.async_add_assistant_content_without_tools(
            conversation.AssistantContent(
                agent_id=self.entity_id,
                content=answer or _FAILED.get(lang, _FAILED["en"]),
            )
        )
        return conversation.async_get_result_from_chat_log(user_input, chat_log)

    async def _async_written_turn(self, user_input: conversation.ConversationInput, lang: str) -> str:
        """Send the text to Claude (same conversation, same tools) and return its answer."""
        web = get_voice_web(self.hass)
        llm_context = user_input.as_llm_context(DOMAIN)
        tagged = timers.TAG.match(user_input.text)
        if tagged is None:
            text = satellite_ctx.with_room(self.hass, user_input.text, llm_context)  # option: room line
            return await async_text_turn(self.hass, web, text, llm_context, origin=turn_origin.HUMAN)

        # A timer set by Claude has ended: wake Claude up where it was set, then say the result.
        # Nobody spoke: this turn is automatic, it opens nothing and confirms nothing (turn_origin).
        # NEEDS HARDWARE TEST: set a real timer by voice whose command is "unlock the front door"; when it
        # ends, the lock must stay locked and Claude must say it cannot (log: "An automatic turn tried").
        record = timers.take(self.hass, tagged.group(1))
        prompt = timers.finished_prompt(record, tagged.group(2), lang)
        org = conv = None
        if record:
            org, conv = record["org"], record["conv"]
        try:
            try:
                answer = await async_text_turn(
                    self.hass, web, prompt, llm_context, org, conv, origin=turn_origin.AUTOMATIC
                )
            except VoiceWebError:
                if conv is None:
                    raise
                # The old conversation is gone: start a new one and say what it is about.
                LOGGER.info("The conversation of the timer is gone; starting a new one")
                answer = await async_text_turn(
                    self.hass, web, prompt, llm_context, origin=turn_origin.AUTOMATIC
                )
        except (VoiceWebError, TimeoutError, OSError):
            # Claude cannot be reached: still tell the user that the timer ended.
            self.hass.async_create_task(
                outage.async_announce_outage(self.hass, record, tagged.group(2), lang)
            )
            raise
        if answer:
            self.hass.async_create_task(
                timers.async_announce(self.hass, answer, (record or {}).get("satellite"))
            )
        return answer

    async def _async_handle_voice_turn(self, user_input: Request, chat_log: ChatLog, turn) -> Result:
        """Take the reply of a turn that Claude's voice mode already answered."""

        spoke = False

        async def _stream():
            nonlocal spoke
            need_role = True
            while True:
                try:
                    item = await asyncio.wait_for(turn.text_q.get(), 30)
                except TimeoutError:
                    return
                if item is None:
                    return
                kind = item[0]
                turn.mark("agent_first_delta")
                if kind == "text":
                    if need_role:
                        yield {"role": "assistant"}
                        need_role = False
                    yield {"content": item[1]}
                    spoke = spoke or bool(item[1].strip())
                elif kind == "tool_call":
                    # Already running inside Claude's session: show it to Home Assistant
                    # as an external call, which also lets it start the voice at once.
                    if need_role:
                        yield {"role": "assistant"}
                        need_role = False
                    yield {
                        "tool_calls": [
                            llm.ToolInput(
                                id=item[1], tool_name=item[2], tool_args=item[3], external=True
                            )
                        ]
                    }
                elif kind == "tool_result":
                    yield {
                        "role": "tool_result",
                        "tool_call_id": item[1],
                        "tool_name": item[2],
                        "result": llm.ToolResult(data={"result": item[3]}, error=bool(item[4])),
                    }
                    need_role = True

        async def _deltas():
            async for delta in _stream():
                yield delta
            if not spoke:
                # Never leave Home Assistant without an answer to say.
                yield {"role": "assistant"}
                yield {"content": _NO_ANSWER.get((user_input.language or "en").split("-")[0], _NO_ANSWER["en"])}

        async for _content in chat_log.async_add_delta_content_stream(
            self.entity_id, _deltas()
        ):
            pass
        result = conversation.async_get_result_from_chat_log(user_input, chat_log)
        # NEEDS HARDWARE TEST: that the satellite listens again after the reply when Claude called listen_again
        return satellite_ctx.apply_relisten(self.hass, turn, result)  # option: Claude asked to listen again
