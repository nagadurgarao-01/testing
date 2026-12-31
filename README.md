# VaaniAI – telephone voice assistant (MVP)

Call an Exotel number → Voicebot WebSocket → speech recognition → OpenRouter
→ Sarvam text-to-speech → hear an AI answer on the same phone call.

The prototype uses a separate in-memory conversation per call. No database,
OTP, saved profile, or permanent conversation history. It supports Telugu and
English and attempts code-mixed recognition. Speak one at a time: it listens
after the greeting or AI answer finishes. This is a turn-based, not a fully
real-time interruptible assistant.

## Deploy from an Android phone

1. Download and extract the ZIP using your phone's Files app.
2. Open https://github.com/new in your mobile browser. Use Desktop site if needed.
   Create a repository named VaaniAI (private recommended).
3. Open the repo, select Add file → Upload files. Upload the **contents** of the
   extracted VaaniAI folder into the repository root; do not upload just the ZIP
   or nest all files in another folder. At least upload main.py, requirements.txt,
   README.md, render.yaml and test_main.py. Commit changes. The other files are
   optional for the default deployment. Never upload a file containing real API keys.
4. Open https://dashboard.render.com/ and connect your GitHub account. Select
   New → Web Service → your VaaniAI repository.
5. Set the following values:

   | Field | Value |
   |---|---|
   | Name | vaaniai (or another available name) |
   | Runtime | Python 3 |
   | Root directory | leave blank |
   | Build command | pip install -r requirements.txt |
   | Start command | uvicorn main:app --host 0.0.0.0 --port $PORT |
   | Health check path | /health |
   | Instance | Free (test only) |

   Alternatively choose New → Blueprint for the included render.yaml configuration.
6. Under Environment Variables add:

   | Key | Value |
   |---|---|
   | OPENROUTER_API_KEY | your real OpenRouter key |
   | SARVAM_API_KEY | your real Sarvam key |
   | EXOTEL_WS_PASSWORD | a unique, random 32+ character alphanumeric secret you create |
   | LLM_MODEL | openai/gpt-4o-mini |
   | PYTHON_VERSION | 3.12.10 |
   | STT_PROVIDER | sarvam |
   | EXOTEL_ACCOUNT_SID | optional, your Exotel Account SID |

   Set a reasonable spending limit on the provider keys. No need to share them
   in ChatGPT or commit them to GitHub. Do not reuse any account password as
   EXOTEL_WS_PASSWORD. Use letters and digits so the value is safe in a URL.
7. Deploy. Wait for Live and open your generated URL:
   https://YOUR-SERVICE.onrender.com/health
   It should show "ready": true. This checks only local secret configuration,
   not the validity of the API keys. No API calls are made by /health.

## Connect Exotel to the deployed app

You need Exotel Voicebot / AgentStream **bidirectional** access for the existing
virtual number. Exotel approval may be required on trial accounts. No Exotel
API token is needed in Python for an inbound dashboard flow.

1. In the Exotel dashboard (https://my.exotel.com/), open App Bazaar and
   create a custom call flow named VaaniAI.
2. Add the Voicebot applet, connected to the start of the call. Do not select
   the one-way Stream applet. Disable recording unless you need it and obtain consent.
3. Enter the following static WebSocket URL (substitute actual values):

   wss://vaaniai:YOUR_WS_PASSWORD@YOUR-SERVICE.onrender.com/voice?sample-rate=16000

   Exotel's protocol supports Basic Auth using the username and password in the
   WebSocket URL. The secret is the same EXOTEL_WS_PASSWORD set on Render.
   Keep this full URL private; do not include it in screenshots or public repos.
4. Save the flow. Open ExoPhones and assign it to the existing virtual number.
   Some accounts use a Manage/Settings option to select the incoming call flow.
5. Open your Render /health URL and wait for ready=true immediately before
   dialing if using the Free plan. The free service sleeps after inactivity,
   and a cold start can take longer than Exotel's WebSocket handshake timeout.
6. Dial the number from a permitted/verified phone. Wait for the voice greeting,
   ask a question, pause for a reply, and ask another question.

Expected logs: Exotel call connected → Speech recognized → AI response sent.
The app doesn't intentionally store recordings, phone numbers or transcripts
in logs. During a call, speech is sent to Sarvam (default STT) and text to the
LLM and TTS providers; provider retention terms still apply. Inform test callers
and get consent. This test app limits concurrent calls to two, each call to five
minutes and fifteen questions, to help limit costs.

## Why cloud STT by default?

Render's Free instance only has 512 MB RAM. Running a local Whisper model is
likely to be slow or exceed the limit. The default Sarvam speech recognition
uses the same Sarvam key as speech synthesis, avoiding a large model download.
It does not require a third API key.

To try the originally planned Faster-Whisper, use a sufficiently provisioned
Render service (start with at least 2 GB RAM), change the build command to
`pip install -r requirements-whisper.txt`, set STT_PROVIDER=faster-whisper,
and optionally set WHISPER_MODEL=tiny or base. The first recognition may have
to download the model; availability, speed and RAM usage must be tested.
This optional mode has not been run in the development environment.

## Troubleshooting

| Symptom | Check |
|---|---|
| Number plays existing greeting/flow | Assign VaaniAI to the correct ExoPhone |
| Voicebot missing | Request AgentStream bidirectional enablement from Exotel |
| Call drops, no connection log | Wake Render; check full wss URL, /voice path, credentials and Voicebot access |
| Health says ready=false | Set missing variables and redeploy |
| No greeting, logs show HTTP 401/403 | Verify provider API keys and credits/permissions |
| HTTP 400 from Sarvam | Verify your account supports selected STT/TTS models and speaker; inspect provider dashboard |
| HTTP 429/402 | Check rate limits, available funds and account quota |
| Bot doesn't hear you | Wait for the greeting; check logs; reduce VAD_THRESHOLD (e.g. 200) if voice is quiet |
| Bot triggers in silence | Increase VAD_THRESHOLD (e.g. 600) or test in a quieter room |
| Reply is delayed | Cloud API requests and speech endpointing add latency; check Render logs and provider status |
| Call ends around 5 minutes | Demo limit MAX_CALL_SECONDS; increase deliberately if needed |

## Local tests (optional; not required for deploy)

Install requirements, then run `python -m unittest -v test_main`. The tests mock
providers and simulate Exotel frame events. Real telephone integration requires
live Exotel account access, funded provider keys, deployment and an actual test
call. Do not interpret a passing mock test as a live-call success.

## Official integration documentation

- https://developer.exotel.com/docs/agentstream/websocket-protocol
- https://developer.exotel.com/docs/getting-started/quickstart-voice-bot
- https://docs.sarvam.ai/api-reference/speech-to-text/transcribe
- https://docs.sarvam.ai/api-reference/text-to-speech/convert
- https://openrouter.ai/openai/gpt-4o-mini
- https://render.com/docs/websocket
- https://render.com/docs/free
