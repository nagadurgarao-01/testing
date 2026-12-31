"""VaaniAI: a small, turn-based Exotel Voicebot server."""
import asyncio
import base64
import hmac
import io
import logging
import math
import os
import struct
import time
import uuid
import wave
from collections import deque
from contextlib import suppress

import httpx
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("vaaniai")
# Avoid logging upstream URLs or other request metadata.
logging.getLogger("httpx").setLevel(logging.WARNING)
app = FastAPI(title="VaaniAI")
RATES = {8000, 16000, 24000}
LANGS = {"en-IN", "te-IN"}
active_calls = 0
_whisper = None


def env(name, default=""):
    return os.getenv(name, default).strip()


def missing_config():
    names = ["SARVAM_API_KEY", "OPENROUTER_API_KEY", "EXOTEL_WS_PASSWORD"]
    return [name for name in names if not env(name)]


@app.get("/")
@app.get("/health")
async def health():
    missing = missing_config()
    return JSONResponse({
        "service": "VaaniAI",
        "ready": not missing,
        "missing_environment_variables": missing,
        "speech_to_text": env("STT_PROVIDER", "sarvam"),
        "active_calls": active_calls,
    }, status_code=200 if not missing else 503)


def authorized(websocket):
    password = env("EXOTEL_WS_PASSWORD")
    if not password:
        return False
    expected = "Basic " + base64.b64encode(("vaaniai:" + password).encode()).decode()
    actual = websocket.headers.get("authorization", "")
    return hmac.compare_digest(actual.encode(), expected.encode())


def pcm_wav(pcm, rate):
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(pcm)
    return out.getvalue()


def rms(pcm):
    if not pcm or len(pcm) % 2:
        return 0
    samples = struct.unpack("<%dh" % (len(pcm) // 2), pcm)
    return math.sqrt(sum(s * s for s in samples) / len(samples))


class Utterance:
    """Collect voiced audio with pre-roll and finish at silence or a time cap."""
    def __init__(self, rate):
        self.rate = rate
        self.frame = rate * 2 // 50  # 20 ms
        self.threshold = int(env("VAD_THRESHOLD", "350"))
        self.end_frames = max(15, int(env("VAD_SILENCE_MS", "800")) // 20)
        self.reset()

    def reset(self):
        self.pre = deque(maxlen=12)
        self.parts = []
        self.onset = 0
        self.quiet = 0
        self.voiced = 0

    def feed(self, frame):
        if len(frame) != self.frame:
            return None
        speaking = rms(frame) >= self.threshold
        if not self.parts:
            self.pre.append(frame)
            self.onset = self.onset + 1 if speaking else 0
            if self.onset >= 3:
                self.parts = list(self.pre)
                self.voiced = self.onset
                self.quiet = 0
            return None
        self.parts.append(frame)
        if speaking:
            self.voiced += 1
            self.quiet = 0
        else:
            self.quiet += 1
        # 18-second max; Sarvam's REST STT accepts clips up to 30 s.
        if self.quiet >= self.end_frames or len(self.parts) >= 900:
            result = b"".join(self.parts) if self.voiced >= 12 else None
            self.reset()
            return result
        return None


def whisper_sync(pcm, rate):
    """Optional local STT. Install requirements-whisper.txt first."""
    global _whisper
    from faster_whisper import WhisperModel
    if _whisper is None:
        _whisper = WhisperModel(env("WHISPER_MODEL", "tiny"), device="cpu",
                                compute_type="int8", cpu_threads=1)
    segments, info = _whisper.transcribe(io.BytesIO(pcm_wav(pcm, rate)),
                                         beam_size=1, vad_filter=True)
    text = " ".join(s.text.strip() for s in segments).strip()
    return text, "te-IN" if info.language == "te" else "en-IN"


# Protect shared local model when several calls overlap.
_whisper_lock = asyncio.Lock()


async def transcribe(client, pcm, rate):
    provider = env("STT_PROVIDER", "sarvam")
    if provider == "faster-whisper":
        async with _whisper_lock:
            return await asyncio.to_thread(whisper_sync, pcm, rate)
    if provider != "sarvam":
        raise ValueError("Unknown STT_PROVIDER")
    response = await client.post(
        "https://api.sarvam.ai/speech-to-text",
        headers={"api-subscription-key": env("SARVAM_API_KEY")},
        files={"file": ("speech.wav", pcm_wav(pcm, rate), "audio/wav")},
        data={"model": env("SARVAM_STT_MODEL", "saaras:v4"),
              "mode": "codemix", "language_code": "unknown"},
    )
    response.raise_for_status()
    data = response.json()
    text = (data.get("transcript") or "").strip()
    language = data.get("language_code") or "en-IN"
    return text, language if language in LANGS else "en-IN"


async def answer(client, history, text, language):
    lang = "Telugu (Telugu script, natural English technical terms when appropriate)" if language == "te-IN" else "English"
    system = (
        "You are VaaniAI, a friendly AI assistant on a phone call. "
        "Reply in " + lang + ", matching the caller's style. "
        "Keep replies short (one to three spoken sentences), clear and accurate. "
        "Use plain speech: no Markdown, code blocks, URLs or long lists. "
        "If asked for code, explain the logic verbally. Do not claim to perform actions."
    )
    response = await client.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={"Authorization": "Bearer " + env("OPENROUTER_API_KEY"),
                 "X-Title": "VaaniAI"},
        json={"model": env("LLM_MODEL", "openai/gpt-4o-mini"),
              "messages": [{"role": "system", "content": system}]
              + history[-10:] + [{"role": "user", "content": text}],
              "max_tokens": 180, "temperature": 0.4},
    )
    response.raise_for_status()
    result = response.json()["choices"][0]["message"]["content"]
    if not isinstance(result, str) or not result.strip():
        raise ValueError("Empty LLM answer")
    return result.strip()[:800]


async def synthesize(client, text, language, rate):
    response = await client.post(
        "https://api.sarvam.ai/text-to-speech",
        headers={"api-subscription-key": env("SARVAM_API_KEY")},
        json={"text": text, "language_code": language,
              "model": env("SARVAM_TTS_MODEL", "bulbul:v3"),
              "speaker": env("SARVAM_SPEAKER", "priya"),
              "speech_sample_rate": rate, "output_audio_codec": "linear16"},
    )
    response.raise_for_status()
    pcm = base64.b64decode(response.json()["audios"][0], validate=True)
    # Some API versions return a WAV container; strip it only when format matches.
    if pcm[:4] == b"RIFF":
        with wave.open(io.BytesIO(pcm), "rb") as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, rate):
                raise ValueError("Unexpected TTS WAV format")
            pcm = wav.readframes(wav.getnframes())
    if not pcm or len(pcm) % 2 or len(pcm) > rate * 2 * 60:
        raise ValueError("Invalid TTS PCM length")
    return pcm


class Call:
    def __init__(self, ws, client, sid, rate):
        self.ws = ws
        self.client = client
        self.sid = sid
        self.rate = rate
        self.vad = Utterance(rate)
        self.history = []
        self.language = "en-IN"
        self.turns = 0
        self.task = None
        self.mark_name = None
        self.mark_event = asyncio.Event()

    def busy(self):
        return self.task is not None and not self.task.done()

    async def say(self, text, language):
        pcm = await synthesize(self.client, text, language, self.rate)
        frame = self.rate * 2 // 50
        chunk = 5 * frame  # 100ms, documented Exotel recommendation
        pcm += b"\x00" * ((-len(pcm)) % frame)
        for offset in range(0, len(pcm), chunk):
            audio = pcm[offset:offset + chunk]
            await self.ws.send_json({"event": "media", "stream_sid": self.sid,
                                     "media": {"payload": base64.b64encode(audio).decode()}})
            # Pace output to avoid flooding Exotel's playback buffer.
            await asyncio.sleep(len(audio) / (self.rate * 2))
        self.mark_name = uuid.uuid4().hex
        self.mark_event.clear()
        await self.ws.send_json({"event": "mark", "stream_sid": self.sid,
                                 "mark": {"name": self.mark_name}})
        # Wait for playback completion, with a bounded fallback.
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.mark_event.wait(), 3)
        self.mark_name = None

    async def greet(self):
        try:
            await self.say("Hello! I am VaaniAI, your AI assistant. "
                           "You can speak in Telugu or English. How can I help you?", "en-IN")
        except Exception as exc:
            log_error("greeting", exc)

    async def respond(self, pcm):
        try:
            text, language = await transcribe(self.client, pcm, self.rate)
            if not text:
                await self.say("Sorry, I did not catch that. Please repeat.", "en-IN")
                return
            self.language = language
            log.info("Speech recognized; requesting AI response (turn %d)", self.turns)
            reply = await answer(self.client, self.history, text, language)
            await self.say(reply, language)
            self.history.extend([{"role": "user", "content": text},
                                 {"role": "assistant", "content": reply}])
            self.history = self.history[-10:]
            log.info("AI response sent (turn %d)", self.turns)
        except Exception as exc:
            log_error("conversation", exc)
            with suppress(Exception):
                await self.say("Sorry, I am having trouble connecting. Please try again.",
                               "en-IN")
        finally:
            self.vad.reset()

    async def shutdown(self):
        if self.task is not None:
            self.task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self.task
        self.history.clear()


def log_error(stage, exc):
    if isinstance(exc, httpx.HTTPStatusError):
        # Do not log API keys, full provider error bodies or customer speech.
        log.warning("%s failed: %s HTTP %s", stage,
                    exc.request.url.host, exc.response.status_code)
    else:
        log.warning("%s failed: %s", stage, type(exc).__name__)


@app.websocket("/voice")
async def voice(ws: WebSocket):
    global active_calls
    # Exotel can supply Basic Auth using the credentials in its wss:// URL.
    if missing_config() or not authorized(ws):
        await ws.close(code=1008)
        return
    if active_calls >= int(env("MAX_CALLS", "2")):
        await ws.close(code=1013)
        return
    active_calls += 1
    call = None
    accepted = False
    try:
        await ws.accept()
        accepted = True
        deadline = time.monotonic() + int(env("MAX_CALL_SECONDS", "300"))
        async with httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=8.0), trust_env=False) as client:
            try:
                while time.monotonic() < deadline:
                    # Continue draining media even while an AI response is generated.
                    message = await asyncio.wait_for(ws.receive_json(),
                                                     min(20, max(0.1, deadline - time.monotonic())))
                    event = message.get("event")
                    if event == "start" and call is None:
                        start = message.get("start", {})
                        account = env("EXOTEL_ACCOUNT_SID")
                        if account and start.get("account_sid") != account:
                            await ws.close(code=1008)
                            accepted = False
                            return
                        sid = start.get("stream_sid") or message.get("stream_sid")
                        rate = int(start.get("media_format", {}).get("sample_rate", 8000))
                        if not isinstance(sid, str) or not sid or rate not in RATES:
                            await ws.close(code=1008)
                            accepted = False
                            return
                        call = Call(ws, client, sid, rate)
                        log.info("Exotel call connected (%d Hz)", rate)
                        call.task = asyncio.create_task(call.greet())
                    elif event == "stop":
                        break
                    elif call is not None and event == "mark":
                        if message.get("mark", {}).get("name") == call.mark_name:
                            call.mark_event.set()
                    elif call is not None and event == "media" and not call.busy():
                        if message.get("stream_sid", call.sid) != call.sid:
                            continue
                        payload = message.get("media", {}).get("payload", "")
                        if not isinstance(payload, str) or len(payload) > 1500:
                            continue
                        try:
                            frame = base64.b64decode(payload, validate=True)
                        except (ValueError, TypeError):
                            continue
                        utterance = call.vad.feed(frame)
                        if utterance:
                            if call.turns >= int(env("MAX_TURNS", "15")):
                                break
                            call.turns += 1
                            call.task = asyncio.create_task(call.respond(utterance))
            finally:
                if call:
                    await call.shutdown()
    except (WebSocketDisconnect, asyncio.TimeoutError):
        pass
    except Exception as exc:
        log_error("call", exc)
    finally:
        active_calls -= 1
        if accepted:
            with suppress(Exception):
                await ws.close()
        log.info("Call ended")
