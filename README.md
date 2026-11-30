# Telegram Gemini Text-to-Speech Bot

Private Telegram bot with Gemini TTS, ElevenLabs Text-To-Speech, and Fish Audio instant voice cloning. It converts audio with FFmpeg and delivers voice notes plus downloadable MP3 files through Telegram.

## Render free web-service mode

This project runs Telegram long polling and a small HTTP health server in the same process. Render uses `/health` to check that the process is alive. The web service binds to `0.0.0.0:$PORT`.

The included `render.yaml` creates a Docker-based free web service. An external monitor such as UptimeRobot can request the Render `/health` URL periodically, but free-host sleep policies and provider limits can change; this is a best-effort workaround, not a guaranteed 24/7 SLA.

## Included deployment files

- `bot.py` — Telegram bot, Gemini TTS, MP3 delivery, long-text chunking, multi-user authorization, and `/health`.
- `requirements.txt` — Python dependencies.
- `Dockerfile` — Python + FFmpeg runtime.
- `render.yaml` — Render free web-service Blueprint.
- `.env.example` — safe environment template.

## Required environment variables

```text
TELEGRAM_BOT_TOKEN=<BotFather token>
GEMINI_API_KEY=<Google AI Studio API key>
# Optional comma-separated Gemini key pool; takes precedence over GEMINI_API_KEY.
GEMINI_API_KEYS=<key-1>,<key-2>
ALLOWED_TELEGRAM_USER_IDS=7589831382
GEMINI_MODEL=gemini-3.8-flash-tts
GEMINI_FALLBACK_MODEL=gemini-3.8-flash-lite-tts
DEFAULT_VOICE=Kore
DEFAULT_SPEED=normal
MAX_TEXT_LENGTH=4000
# Optional ElevenLabs. Prefer a comma-separated pool; the single key is a fallback.
ELEVENLABS_API_KEYS=<key-1>,<key-2>
# ELEVENLABS_API_KEY=<single-key-fallback>
ELEVENLABS_LOCAL_CHAR_QUOTA_PER_KEY=10000
```

`ELEVENLABS_API_KEYS` supports any number of comma-separated keys and takes precedence over `ELEVENLABS_API_KEY`. Keep key values only in Render's **Environment** settings; do not commit them or send them in Telegram. Startup logs print the key count only. The bot rotates to another configured key only when the response body explicitly reports `detail.status == "quota_exceeded"` or `detail.code == "quota_exceeded"`. HTTP 401/402/429 alone, invalid keys, and missing permissions do not trigger rotation. Telegram reports quota exhaustion only if each key tried for that request explicitly reports `quota_exceeded`.

Production ElevenLabs and Gemini key-pool changes are managed in Render's **Environment** settings; no production key values belong in this repository. After removing or rotating entries there, confirm the resulting pool count and redeploy the service.

The ElevenLabs submenu's **Change Model (မော်ဒယ် ရွေးချယ်ရန်)** button stores a model per Telegram user. **Eleven v4** is the default; the menu also offers **Eleven v3**, **Turbo v2.5**, **Multilingual v2**, and **V2 + V3 Combined Mode**. ElevenLabs documents Turbo v2.5 as a legacy model and recommends Flash v2.5 as its replacement; this bot keeps Turbo v2.5 available because it is a requested choice, but it may no longer be available to an account. Combined mode tries v3 first, then v2. A selected model retries with `eleven_multilingual_v2` only when ElevenLabs explicitly reports model unavailability or a paid-plan/model-entitlement requirement (including HTTP 402 responses that describe such a requirement). Quota exhaustion, insufficient credits, invalid keys, missing permissions, and generic errors do not trigger model fallback. All retries preserve the selected `voice_id`; model fallback is not a voice fallback. The bot sends Burmese as UTF-8. It uses `language_code: "my"` and supported delivery tags for v4; v3 also receives supported delivery tags, while v2-family payloads omit those v4-only fields. Eleven v4 lists Burmese among its supported languages, but pronunciation can still vary by voice and text. ElevenLabs' public language table does not list Burmese for Multilingual v2, and the provider documentation does not guarantee that v2 is free-tier compatible; account access and billing depend on the user's subscription. The v4 and v3 movie-style presets use supported audio tags and Stability values rather than an unsupported numeric Style slider. Audio-tag behavior can vary by voice and should not be treated as a guarantee. The bot's **Check Remaining Credits / Usage Stats** button performs no provider call: it reports bot-local characters sent through each key, using `ELEVENLABS_LOCAL_CHAR_QUOTA_PER_KEY` (default `10000`) as a configurable estimate. It is not a live provider balance; keys on the same account can share a quota, and the summed pool can overstate real available usage. Counters are kept in `/tmp/elevenlabs_usage.json`, reset at UTC month boundaries, and may be lost when Render replaces the ephemeral instance. See [Eleven v4](https://elevenlabs.io/docs/overview/capabilities/text-to-speech/eleven-v4), [models](https://elevenlabs.io/docs/overview/models), and [ElevenLabs supported languages](https://elevenlabs.io/docs/help-center/other/what-languages-do-you-support).

The ElevenLabs TTS submenu keeps voice, movie-style, and model choices per Telegram user, independently of Gemini settings. Su, Yan, Htet, Brian, Adam, and Rachel are resolved dynamically against the full paginated `/v1/voices` catalogs across configured keys. Matching is case-insensitive and recognizes a bounded voice-name token or label, including prefixed or suffixed display names; exact display-name matches take priority. The selected voice is revalidated before every synthesis, and the same selected `voice_id` must still be present and match its name or label. If the catalog returns `missing_permissions` (for example, `voices_read` is disabled), the bot does not rotate or invalidate the key: it attempts direct TTS with the already selected explicit `voice_id`. If no such ID is already selected, it asks the user to enable Voices (read) or select the voice when catalog access is restored. A genuinely missing voice clears the selection and receives Burmese guidance to add it to the ElevenLabs Voice Library/account or choose another voice. It never substitutes a different speaker. TTS payloads use explicit UTF-8 JSON and preserve Burmese Unicode. v4 requests include `model_id: "eleven_v4"` and `language_code: "my"`; other models receive their own model ID and supported fields. Usage reporting itself remains local-only.

## Render deployment

1. Create a private GitHub repository and push this project.
2. In Render, choose **New → Blueprint**, select the repository, and apply `render.yaml`.
3. Enter `TELEGRAM_BOT_TOKEN` and `GEMINI_API_KEY`. To enable ElevenLabs, add `ELEVENLABS_API_KEYS` with a comma-separated key list, or add `ELEVENLABS_API_KEY` for one key. Do not put secrets in `render.yaml` or `.env.example`.
4. Confirm the service is a **Web Service** on the `free` plan.
5. After deployment, open the service URL plus `/health`. It should return:

   ```json
   {"status":"ok","service":"telegram-gemini-tts"}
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

## Telegram menu and commands

Use `/start` to open the inline menu. Select Gemini TTS, ElevenLabs Text-To-Speech (TTS), Fish Audio Voice Engine, Check Remaining Credits / Usage Stats, or Help / Guide. Selecting an engine updates only that user's active session; switching away clears pending local Fish Audio sample state while keeping the user's ElevenLabs TTS choices. Gemini voice, speed, style, and multi-speaker settings remain available under the menu's settings button.

To test ElevenLabs, open `/start`, choose **ElevenLabs Text-To-Speech (TTS)**, select one of the six voices available by name in the configured ElevenLabs account, optionally choose one of the ten movie delivery presets, and use **Change Model (မော်ဒယ် ရွေးချယ်ရန်)** to switch from the v4 default. The selected choice is stored for that Telegram user. Combined mode requests v3 first and falls back to v2 when a model/plan access error qualifies. If a named voice is missing from the account, add it to the voice library or choose another voice; this bot does not create ElevenLabs clones and does not swap the selected speaker. Eleven v4 supports Burmese, but exact pronunciation is not guaranteed. Multilingual v2's documented language list omits Burmese and its free-tier availability is not guaranteed. Fish Audio remains the voice-cloning option. Generated voice-note/MP3 captions show the requested model and bot-local character estimate.

The usage menu is local-only and makes no API request. Its estimate applies the configured per-key budget for the current UTC month and should not be interpreted as the account's actual available balance.

## Legacy bot commands

- `/start`
- `/setvoice` — complete Gemini prebuilt voice catalog
- `/setspeed` — Slow, Normal, Fast
- `/clonevoice` — legacy command to start Fish Audio voice cloning; use a clear 15–30 second reference sample and an exact transcript. Add `FISH_AUDIO_API_KEY` in Render Environment (`VOICE_CLONE_API_KEY` and `FISH_API_KEY` remain supported aliases). Once setup is complete, send text for clone TTS or a Burmese voice note for transcription followed by synthesis in the saved reference voice. Voice-note output depends on transcription quality and is not direct acoustic voice conversion or a guarantee of perfect pronunciation.
- `/cancelclone` — clear clone session state and return to the default Gemini TTS engine.

For Burmese clone speech, the bot normalizes Unicode to NFC, tidies whitespace, converts Myanmar digits to standard Arabic digits in synthesis text, and preserves Burmese combining marks and joiners. The reference transcript keeps its original spoken words and digit forms, with spacing cleanup only, so it stays aligned with the uploaded sample. Fish Audio's text rewriter is disabled for clone requests because its documented number-normalization language list does not include Burmese. Synthesis uses the documented `s2.1-pro-free` model and MP3 output at 44.1 kHz / 192 kbps, with the provider's documented sampling defaults.

Pronunciation changes are optional and disabled by default. To replace exact literal text only in synthesized narration (never in the reference transcript), set `VOICE_CLONE_PRONUNCIATION_OVERRIDES` to a JSON object in Render Environment, for example `{"ကျွန်တော်":"ကျနော်"}`. Use only replacements that preserve the intended meaning and test the result with a short sentence.

Messages longer than 4,000 characters are split safely into multiple downloadable MP3 files. Unauthorized users receive a private-bot message and cannot call Gemini.

The primary model is Google's Gemini 3.8 Flash TTS model. If it returns a temporary 429/5xx error, the bot silently retries the supported Gemini 3.8 Flash-Lite TTS model, then rotates through any configured `GEMINI_API_KEYS` pool before reporting failure. A 429 caused by the project's Free Tier daily quota may still affect every key on the same project and cannot be bypassed by using `gemini-2.0-flash`; that model is not a TTS audio-output model. The bot logs the model, key slot, and sanitized API response without logging key values, and reports a quota failure to Telegram only after all eligible model/key attempts fail.
