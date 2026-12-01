# Telegram Gemini Text, Live Voice, and TTS Bot

Private Telegram bot with three per-user routes: text-only Gemini chat by default, Gemini Multimodal Live voice turns, and the existing Gemini TTS script-generation pipeline. Live voice turns accept Telegram voice notes or typed messages, use preset voices and custom system instructions, and convert audio with FFmpeg. No local ML model is loaded.

## Render free web-service mode

This project runs Telegram long polling and a small HTTP health server in the same process. Render uses `/health` to check that the process is alive. The web service binds to `0.0.0.0:$PORT`.

The included `render.yaml` creates a Docker-based free web service. An external monitor such as UptimeRobot can request the Render `/health` URL periodically, but free-host sleep policies and provider limits can change; this is a best-effort workaround, not a guaranteed 24/7 SLA.

## Included deployment files

- `bot.py` — Telegram menus, per-user engine state, Gemini TTS fallback, audio conversion, multi-user authorization, and `/health`.
- `gemini_live.py` — Google GenAI Live WebSocket client and text-response fallback helpers.
- `test_gemini_live.py` — mocked Live SDK, key rotation, text fallback, and audio-framing tests.
- `requirements.txt` — Python dependencies.
- `Dockerfile` — Python + FFmpeg runtime.
- `render.yaml` — Render free web-service Blueprint.
- `.env.example` — safe environment template.

## Required environment variables

```text
TELEGRAM_BOT_TOKEN=<BotFather token>
GEMINI_API_KEY=<Google AI Studio API key>
# Optional comma-separated additional keys; keys from the same project share its quota.
GEMINI_API_KEYS=<key-1,key-2>
ALLOWED_TELEGRAM_USER_IDS=7589831382
GEMINI_MODEL=gemini-3.8-flash-tts
GEMINI_FALLBACK_MODEL=gemini-3.8-flash-lite-tts
GEMINI_TEXT_MODEL=gemini-3.8-flash
LIVE_RESPONSE_TIMEOUT_SECONDS=90
GEMINI_MAX_KEY_ATTEMPTS=5
DEFAULT_VOICE=Kore
DEFAULT_SPEED=normal
MAX_TEXT_LENGTH=4000
```

## Render deployment

1. Create a private GitHub repository and push this project.
2. In Render, choose **New → Blueprint**, select the repository, and apply `render.yaml`.
3. Enter `TELEGRAM_BOT_TOKEN` and `GEMINI_API_KEY` when Render asks for secret values. `GEMINI_API_KEYS` is optional and can hold comma-separated keys from independently limited projects.
4. Confirm the service is a **Web Service** on the `free` plan.
5. After deployment, open the service URL plus `/health`. It should return:

   ```json
   {"status":"ok","service":"telegram-gemini-tts","live_model":"gemini-3.8-live","commit":"<Render commit SHA>"}
   ```

6. For best-effort wakeups, create an UptimeRobot HTTP monitor for `https://<your-render-subdomain>.onrender.com/health` with a 5-minute interval. UptimeRobot requires its own account and may not prevent all platform sleep behavior.

Use exactly one running instance for a given Telegram bot token.

## Local Docker test

```bash
docker build -t telegram-gemini-tts .
docker run --rm -p 10000:10000 --env-file .env telegram-gemini-tts
curl http://localhost:10000/health
```

## Local Python test

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
sudo apt-get install -y ffmpeg
cp .env.example .env
python test_config.py
python bot.py
```

## Bot commands

- `/start`
- `/setvoice` — complete Gemini prebuilt voice catalog
- `/setspeed` — Slow, Normal, Fast

Use `/start` to choose **Text chat** (default), **Gemini Live voice chat**, or **Gemini TTS**. In Live mode, send a text prompt or Telegram voice note/audio clip; each turn uses a bounded Live API session. The Live menu lets you choose Zephyr, Puck, Charon, Kore, or Fenrir and save custom system instructions. To use the original script-to-MP3 workflow, select Gemini TTS. Messages longer than 4,000 characters are split safely into multiple MP3 segments in that route. Unauthorized users cannot call Gemini.

Gemini 3.8 Live uses audio response mode, so regular queries use the separate text-only `gemini-3.8-flash` route. Live connection or quota failures fall back to text generation followed by standard Gemini TTS when possible. The bot accepts `GEMINI_API_KEYS` and rotates keys on key-specific authorization/quota errors. Gemini rate limits are project-scoped, so multiple keys from the same project do not add quota. Existing primary/lite TTS model fallback remains available. Google's [current model pricing page](https://ai.google.dev/gemini-api/docs/models/gemini-3.8-live) lists Gemini 3.8 Live as free of charge on the Free Tier, but applicable quotas and pricing can change.
