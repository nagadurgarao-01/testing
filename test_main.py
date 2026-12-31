"""Offline tests: no credentials or external requests are needed."""
import base64
import io
import json
import os
import struct
import time
import unittest
import wave
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

import main

TEST_ENV = {
    "SARVAM_API_KEY": "test-sarvam",
    "OPENROUTER_API_KEY": "test-openrouter",
    "EXOTEL_WS_PASSWORD": "test-password",
    "EXOTEL_ACCOUNT_SID": "",
    "STT_PROVIDER": "sarvam",
    "VAD_THRESHOLD": "350",
    "VAD_SILENCE_MS": "800",
    "MAX_CALLS": "2",
    "MAX_CALL_SECONDS": "300",
    "MAX_TURNS": "15",
}
AUTH = {"Authorization": "Basic " + base64.b64encode(b"vaaniai:test-password").decode()}


class AudioTests(unittest.TestCase):
    def test_vad(self):
        for rate in main.RATES:
            utterance = main.Utterance(rate)
            silent = b"\x00" * utterance.frame
            speaking = struct.pack("<h", 1200) * (utterance.frame // 2)
            for _ in range(50):
                self.assertIsNone(utterance.feed(silent))
            for _ in range(25):
                self.assertIsNone(utterance.feed(speaking))
            clips = [utterance.feed(silent) for _ in range(40)]
            self.assertIsNotNone(clips[-1])
            self.assertGreater(len(clips[-1]), len(speaking) * 25)

    def test_wav(self):
        with wave.open(io.BytesIO(main.pcm_wav(b"\x00" * 640, 16000))) as audio:
            self.assertEqual(audio.getframerate(), 16000)
            self.assertEqual(audio.getnchannels(), 1)
            self.assertEqual(audio.getsampwidth(), 2)
            self.assertEqual(audio.readframes(320), b"\x00" * 640)


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_requests(self):
        def fake_http(request):
            if request.url.path == "/speech-to-text":
                self.assertEqual(request.headers["api-subscription-key"], "test-sarvam")
                self.assertIn(b"codemix", request.content)
                self.assertIn(b"RIFF", request.content)
                return httpx.Response(200, json={"transcript": "Python అంటే ఏమిటి?",
                                                  "language_code": "te-IN"})
            if request.url.path == "/api/v1/chat/completions":
                self.assertEqual(request.headers["authorization"], "Bearer test-openrouter")
                body = json.loads(request.content)
                self.assertIn("Telugu", body["messages"][0]["content"])
                self.assertEqual(body["messages"][-1]["content"], "Python అంటే ఏమిటి?")
                return httpx.Response(200, json={"choices": [{"message": {"content": "Python ఒక programming language."}}]})
            if request.url.path == "/text-to-speech":
                body = json.loads(request.content)
                self.assertEqual(body["language_code"], "te-IN")
                self.assertEqual(body["speech_sample_rate"], 16000)
                self.assertEqual(body["output_audio_codec"], "linear16")
                return httpx.Response(200, json={"audios": [base64.b64encode(b"\x00" * 640).decode()]})
            self.fail(f"Unexpected API: {request.url.path}")

        with patch.dict(os.environ, TEST_ENV, clear=False):
            async with httpx.AsyncClient(transport=httpx.MockTransport(fake_http)) as client:
                text, lang = await main.transcribe(client, b"\x00" * 640, 16000)
                reply = await main.answer(client, [], text, lang)
                result = await main.synthesize(client, reply, lang, 16000)
                self.assertEqual(result, b"\x00" * 640)


class CallTests(unittest.TestCase):
    def test_health_and_auth(self):
        with patch.dict(os.environ, TEST_ENV, clear=False), TestClient(main.app) as client:
            self.assertTrue(client.get("/health").json()["ready"])
            with self.assertRaises(Exception) as result:
                with client.websocket_connect("/voice"):
                    self.fail("Unauthorized connection accepted")
            self.assertEqual(getattr(result.exception, "code", None), 1008)

    def test_multiturn_and_isolation(self):
        answers = []
        async def fake_stt(client, pcm, rate):
            self.assertGreater(len(pcm), rate)
            return "What is Python?", "en-IN"
        async def fake_answer(client, history, question, language):
            answers.append(list(history))
            return "Python is a programming language."
        async def fake_tts(client, text, lang, rate):
            return b"\x00" * (rate * 2 // 50)

        def receive_playback(ws):
            frame = ws.receive_json()
            self.assertEqual(frame["event"], "media")
            self.assertEqual(len(base64.b64decode(frame["media"]["payload"])), 640)
            mark = ws.receive_json()
            self.assertEqual(mark["event"], "mark")
            ws.send_json(mark)
            time.sleep(0.05)

        def send_question(ws):
            for sample, count in [(1300, 25), (0, 40)]:
                payload = base64.b64encode(struct.pack("<h", sample) * 320).decode()
                for _ in range(count):
                    ws.send_json({"event": "media", "stream_sid": "test",
                                  "media": {"payload": payload}})
            receive_playback(ws)

        with patch.dict(os.environ, TEST_ENV, clear=False), \
                patch.object(main, "transcribe", fake_stt), \
                patch.object(main, "answer", fake_answer), \
                patch.object(main, "synthesize", fake_tts), \
                TestClient(main.app) as client:
            for turns in [2, 1]:
                with client.websocket_connect("/voice", headers=AUTH) as ws:
                    ws.send_json({"event": "connected"})
                    ws.send_json({"event": "start", "stream_sid": "test",
                                  "start": {"stream_sid": "test",
                                            "media_format": {"sample_rate": "16000"}}})
                    receive_playback(ws)
                    for _ in range(turns):
                        send_question(ws)
                    ws.send_json({"event": "stop"})
            self.assertEqual([len(history) for history in answers], [0, 2, 0])


if __name__ == "__main__":
    unittest.main()
