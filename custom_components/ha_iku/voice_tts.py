"""Text-to-speech client for the claude.ai streaming voice service.

This is the service behind the "read aloud" button of the Claude apps. It is a
WebSocket: the client sends ``text_chunk`` frames then ``close_stream``; the server
answers with binary audio frames and a final ``SpeechComplete`` (or ``SpeechError``)
text frame. It is called the way the website calls it, with the claude.ai session
cookie. It is not a public API and may change or stop working without notice.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterable
from contextlib import suppress
import io
import json
import re
import struct
import time
from urllib.parse import urlencode
import wave

import aiohttp

from .const import LOGGER

TTS_BASE_URL = "wss://claude.ai"
TTS_PATH = "/api/ws/text_to_speech/text_stream"

OUTPUT_FORMAT = "pcm_16000"
SAMPLE_RATE = 16000

MAX_CHUNK_CHARS = 800
KEEPALIVE_INTERVAL = 4.0
OPEN_TIMEOUT = 25.0
FRAME_TIMEOUT = 20.0
STREAM_FRAME_TIMEOUT = 90.0  # includes the time the model spends writing

MIN_SPEED = 0.7
MAX_SPEED = 1.5

# Voices that speak any language (the language is then passed explicitly).
BASE_VOICES = ("buttery", "airy", "glassy", "rounded")
# Language-specific voices, as listed by the apps ("<language>-<name>").
LANGUAGE_VOICES = tuple(
    "de-AT-hell.de-AT-sanft.de-hell.de-sanft.es-419-clara.es-419-suave.es-clara."
    "es-suave.fr-CA-claire.fr-CA-douce.fr-claire.fr-douce.hi-shant.hi-ujjwal."
    "id-lembut.id-ringan.it-chiara.it-dolce.ja-akarui.ja-maroyaka.ko-balgeun."
    "ko-chabunhan.pt-BR-clara.pt-BR-suave.pt-PT-clara.pt-PT-suave.ru-myagkiy."
    "ru-zvonkiy.tr-parlak.tr-yumusak.uk-lahidnyi.uk-yaskravyi.yue-mingloeng."
    "yue-seonhau.zh-CN-mingkuai.zh-CN-rouhe".split(".")
)
ALL_VOICES = BASE_VOICES + LANGUAGE_VOICES

_EMOJI_RE = re.compile(
    "[\U0001f000-\U0001faff\u2600-\u27bf\u2300-\u23ff\u2b00-\u2bff\ufe0f\u200d]"
)
_CODE_BLOCK_RE = re.compile(r"```.*?```", re.S)


class ClaudeTtsError(Exception):
    """Raised when the speech service refuses or fails."""


def voice_language(voice: str) -> str | None:
    """Return the language prefix of a language-specific voice (e.g. ``fr``)."""
    if voice in BASE_VOICES:
        return None
    match = re.match(r"^([a-z]{2,3}(?:-[A-Z0-9]{2,3})?)-[a-z]+$", voice)
    return match.group(1) if match else None


def clean_text(text: str) -> str:
    """Strip what a speech engine should not read out loud (emoji, markdown, code)."""
    text = _CODE_BLOCK_RE.sub(" ", text)
    text = _EMOJI_RE.sub("", text)
    text = re.sub(r"`+", "", text)
    text = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", text)
    text = re.sub(r"[*_~]{1,3}(\S(?:.*?\S)?)[*_~]{1,3}", r"\1", text)
    text = re.sub(r"(?m)^\s*[-*+]\s+", "", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def split_text(text: str) -> list[str]:
    """Cut text into chunks of at most MAX_CHUNK_CHARS, on sentence boundaries."""
    if len(text) <= MAX_CHUNK_CHARS:
        return [text]
    parts = re.split(r"(?<=[.!?\u061f\u06d4])\s+|(?<=\n\n)\s*", text)
    chunks: list[str] = []
    current = ""
    for part in parts:
        while len(part) > MAX_CHUNK_CHARS:  # one very long sentence
            if current:
                chunks.append(current)
                current = ""
            chunks.append(part[:MAX_CHUNK_CHARS])
            part = part[MAX_CHUNK_CHARS:]
        if current and len(current) + len(part) + 1 > MAX_CHUNK_CHARS:
            chunks.append(current)
            current = part
        else:
            current = f"{current} {part}".strip()
    if current:
        chunks.append(current)
    return chunks


def pcm_to_wav(pcm: bytes) -> bytes:
    """Wrap 16 kHz mono 16-bit PCM in a WAV container."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)
    return buffer.getvalue()


def streaming_wav_header() -> bytes:
    """WAV header of unknown length, as Home Assistant itself writes for live audio."""
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 0xFFFFFFFF, b"WAVE", b"fmt ", 16, 1, 1,
        SAMPLE_RATE, SAMPLE_RATE * 2, 2, 16, b"data", 0xFFFFFFFF,
    )  # fmt: skip


# A sentence ends at . ! ? … (optionally followed by a closing quote/bracket) and a
# space, or at a line break. The space is required so "3.5" is not cut in two.
_SENTENCE_END = re.compile(r"[.!?\u2026]+[\"\u00bb\u201d)\]]*\s|\n+")
MIN_SENTENCE_CHARS = 12


def _pop_sentence(buffer: str) -> tuple[str | None, str]:
    """Split off the first complete sentence of ``buffer`` (None if there is none)."""
    for match in _SENTENCE_END.finditer(buffer):
        if match.end() >= MIN_SENTENCE_CHARS:
            return buffer[: match.end()], buffer[match.end():]
    if len(buffer) > MAX_CHUNK_CHARS:  # no punctuation at all: cut at a space
        cut = buffer.rfind(" ", 0, MAX_CHUNK_CHARS) or MAX_CHUNK_CHARS
        return buffer[:cut], buffer[cut:]
    return None, buffer


def build_url(voice: str, speed: float, language: str | None) -> str:
    """Build the WebSocket URL for one reading."""
    params = {
        "output_format": OUTPUT_FORMAT,
        "voice": voice,
        "tts_speed": f"{min(MAX_SPEED, max(MIN_SPEED, speed)):.2f}",
    }
    if language and voice in BASE_VOICES:
        params["language"] = language
    return f"{TTS_BASE_URL}{TTS_PATH}?{urlencode(params)}"


# Sockets opened ahead of time, keyed by URL (voice, speed and language are in it).
# Dialling costs about 0.65 s; the apps open their connections before the first word is
# written, and so do we: a voice interaction starts with listening, so the socket for
# the answer is dialled then and is ready when the first sentence comes out.
POOL_TTL = 25.0
_POOL: dict[str, tuple[aiohttp.ClientWebSocketResponse, asyncio.Task]] = {}


def _take_prewarmed(url: str) -> aiohttp.ClientWebSocketResponse | None:
    """Hand over a ready socket for ``url`` (and stop keeping it alive), if any."""
    entry = _POOL.pop(url, None)
    if entry is None:
        return None
    ws, holder = entry
    holder.cancel()
    return None if ws.closed else ws


async def async_prewarm(
    session: aiohttp.ClientSession,
    headers: dict[str, str],
    *,
    voice: str,
    speed: float = 1.0,
    language: str | None = None,
) -> None:
    """Dial the speech socket now so the next reading does not wait for the handshake."""
    url = build_url(voice, speed, language)
    current = _POOL.get(url)
    if current is not None and not current[0].closed:
        return
    try:
        async with asyncio.timeout(OPEN_TIMEOUT):
            ws = await session.ws_connect(
                url, headers=headers, max_msg_size=0
            )
    except (aiohttp.ClientError, TimeoutError) as err:
        LOGGER.debug("Claude TTS prewarm failed: %s", err)
        return

    async def _hold() -> None:
        deadline = time.monotonic() + POOL_TTL
        try:
            while time.monotonic() < deadline and not ws.closed:
                await asyncio.sleep(KEEPALIVE_INTERVAL)
                if not ws.closed:
                    await ws.send_str('{"type":"keep_alive"}')
        except asyncio.CancelledError:
            raise  # taken by a reading: the socket now belongs to it
        except Exception:  # noqa: BLE001 - a dead socket is simply dropped
            pass
        entry = _POOL.get(url)
        if entry is not None and entry[0] is ws:
            _POOL.pop(url, None)
        with suppress(Exception):
            await ws.close()

    _POOL[url] = (ws, asyncio.create_task(_hold()))
    LOGGER.debug("Claude TTS socket prewarmed for %s", url)


async def _open_socket(
    session: aiohttp.ClientSession, headers: dict[str, str], url: str
) -> aiohttp.ClientWebSocketResponse:
    """Use a prewarmed socket if there is one, else dial."""
    ws = _take_prewarmed(url)
    if ws is not None:
        LOGGER.debug("Claude TTS: using a prewarmed socket")
        return ws
    try:
        async with asyncio.timeout(OPEN_TIMEOUT):
            return await session.ws_connect(
                url, headers=headers, max_msg_size=0
            )
    except (aiohttp.ClientError, TimeoutError) as err:
        raise ClaudeTtsError(f"connection failed: {err}") from err


async def async_synthesize(
    session: aiohttp.ClientSession,
    headers: dict[str, str],
    text: str,
    *,
    voice: str,
    speed: float = 1.0,
    language: str | None = None,
) -> bytes:
    """Return 16 kHz mono 16-bit PCM for ``text``."""
    text = clean_text(text)
    if not text:
        raise ClaudeTtsError("nothing to say")

    url = build_url(voice, speed, language)
    audio = bytearray()
    ws = await _open_socket(session, headers, url)

    async def _keepalive() -> None:
        while True:
            await asyncio.sleep(KEEPALIVE_INTERVAL)
            await ws.send_str('{"type":"keep_alive"}')

    keepalive = asyncio.create_task(_keepalive())
    try:
        for chunk in split_text(text):
            await ws.send_str(json.dumps({"type": "text_chunk", "text": chunk}))
        await ws.send_str('{"type":"close_stream"}')

        while True:
            msg = await ws.receive(timeout=FRAME_TIMEOUT)
            if msg.type == aiohttp.WSMsgType.BINARY:
                audio += msg.data
            elif msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    frame = json.loads(msg.data)
                except ValueError:
                    continue
                kind = frame.get("type")
                if kind == "SpeechComplete":
                    break
                if kind == "SpeechError":
                    raise ClaudeTtsError(
                        f"speech error {frame.get('error_code')} "
                        f"(limit: {frame.get('limit')})"
                    )
                if kind == "error":
                    raise ClaudeTtsError(f"server error: {str(frame)[:200]}")
            elif msg.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.CLOSING,
            ):
                break
            elif msg.type == aiohttp.WSMsgType.ERROR:
                raise ClaudeTtsError(f"websocket error: {ws.exception()}")
    except TimeoutError as err:
        raise ClaudeTtsError("no data from the speech service") from err
    finally:
        keepalive.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await keepalive
        with suppress(Exception):
            await ws.close()

    if not audio:
        raise ClaudeTtsError("the speech service returned no audio")
    LOGGER.debug("Claude TTS: %d bytes of audio for voice %s", len(audio), voice)
    return bytes(audio)


async def async_synthesize_stream(
    session: aiohttp.ClientSession,
    headers: dict[str, str],
    text_chunks: AsyncIterable[str],
    *,
    voice: str,
    speed: float = 1.0,
    language: str | None = None,
) -> AsyncGenerator[bytes]:
    """Speak text as it is written, yielding PCM as soon as the service produces it.

    The socket is opened right away, so the connection is ready when the first
    sentence comes out of the language model. Each complete sentence is sent as it
    appears, and audio flows back while the rest of the answer is still being written.
    """
    url = build_url(voice, speed, language)
    ws = await _open_socket(session, headers, url)

    sender_error: list[BaseException] = []

    async def _send_sentence(sentence: str) -> bool:
        cleaned = clean_text(sentence)
        if cleaned:
            for part in split_text(cleaned):
                await ws.send_str(json.dumps({"type": "text_chunk", "text": part}))
        return bool(cleaned)

    async def _sender() -> None:
        sent_any = False
        buffer = ""
        try:
            async for delta in text_chunks:
                buffer += delta
                while (sentence := _pop_sentence(buffer))[0] is not None:
                    buffer = sentence[1]
                    sent_any |= await _send_sentence(sentence[0])
            if buffer.strip():
                sent_any |= await _send_sentence(buffer)
            if not sent_any:
                raise ClaudeTtsError("nothing to say")
            await ws.send_str('{"type":"close_stream"}')
        except asyncio.CancelledError:
            raise
        except BaseException as err:  # noqa: BLE001 - reported to the reader below
            sender_error.append(err)
            with suppress(Exception):
                await ws.close()

    async def _keepalive() -> None:
        while True:
            await asyncio.sleep(KEEPALIVE_INTERVAL)
            await ws.send_str('{"type":"keep_alive"}')

    sender = asyncio.create_task(_sender())
    keepalive = asyncio.create_task(_keepalive())
    got_audio = False
    try:
        while True:
            try:
                msg = await ws.receive(timeout=STREAM_FRAME_TIMEOUT)
            except TimeoutError as err:
                raise ClaudeTtsError("no data from the speech service") from err
            if msg.type == aiohttp.WSMsgType.BINARY:
                got_audio = True
                yield msg.data
            elif msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    frame = json.loads(msg.data)
                except ValueError:
                    continue
                kind = frame.get("type")
                if kind == "SpeechComplete":
                    break
                if kind == "SpeechError":
                    raise ClaudeTtsError(
                        f"speech error {frame.get('error_code')} "
                        f"(limit: {frame.get('limit')})"
                    )
                if kind == "error":
                    raise ClaudeTtsError(f"server error: {str(frame)[:200]}")
            elif msg.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.CLOSING,
            ):
                break
            elif msg.type == aiohttp.WSMsgType.ERROR:
                raise ClaudeTtsError(f"websocket error: {ws.exception()}")
        if sender_error:
            raise ClaudeTtsError(str(sender_error[0]) or type(sender_error[0]).__name__)
        if not got_audio:
            raise ClaudeTtsError("the speech service returned no audio")
    finally:
        for task in (sender, keepalive):
            task.cancel()
        for task in (sender, keepalive):
            with suppress(asyncio.CancelledError, Exception):
                await task
        with suppress(Exception):
            await ws.close()
