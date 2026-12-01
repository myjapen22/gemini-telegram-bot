# Gemini Live API implementation notes

Research captured 2026-12-01.

## Official requirements used

- SDK quick start: https://ai.google.dev/gemini-api/docs/live-api/get-started-sdk
  - Python uses `google-genai`, an async `client.aio.live.connect(model=..., config=...)` session, `response_modalities: ["AUDIO"]`, then text via `send_realtime_input(text=...)` and audio response chunks from `server_content.model_turn.parts[].inline_data.data`.
  - API version is v1beta.
- Capabilities and configuration: https://ai.google.dev/gemini-api/docs/live-api/capabilities
  - Gemini 3.8 Live requires audio response modality; speech voice uses `speech_config.voice_config.prebuilt_voice_config.voice_name`.
  - Audio output is raw little-endian 16-bit PCM at 24 kHz. Audio input is 16 kHz PCM (mono conversion for Telegram samples).
  - Configure `input_audio_transcription`/`output_audio_transcription` if transcripts are useful.
  - The SDK example supports `gemini-3.8-live` and `send_client_content` for text turns.
- WebSocket schema reference: https://ai.google.dev/api/live
  - The setup message takes model, generation config, and optional system instruction; real-time input supports text and audio blobs.
- Session limits: https://ai.google.dev/gemini-api/docs/live-api/session-management
  - Audio-only sessions are limited to 15 minutes and a connection to around 10 minutes unless session-resumption/context compression is used. The Telegram bot uses one bounded session per message, then closes it, so long-lived connections are deliberately not maintained.
- Standard text model: https://ai.google.dev/gemini-api/docs/models/gemini-3.8-flash
  - `gemini-3.8-flash` accepts text/audio/image/video/PDF inputs and returns text, so it is used for default chat and the text-token fallback.
- Gemini Live model and pricing: https://ai.google.dev/gemini-api/docs/models/gemini-3.8-live
  - The model card identifies `gemini-3.8-live` as stable and documents `response_modalities=["AUDIO"]` for Live API use. Its current pricing table lists Free Tier input/output as free of charge; usage quotas still apply and pricing may change.
- Project quota scope: https://ai.google.dev/gemini-api/docs/rate-limits
  - Gemini rate limits are applied per project, not per API key. Multiple keys from the same project cannot bypass a project quota. A configured key pool is only useful when keys represent independently limited projects or for key-specific auth issues.
- Render deployment marker: https://render.com/docs/environment-variables
  - Render provides `RENDER_GIT_COMMIT` at runtime, so `/health` reports the deployed commit SHA alongside the service and Live model.

## Compatibility decision

`gemini-3.8-live` is an explicit audio route, not the default text-query route. A separate text engine uses Gemini GenerateContent for ordinary chat; the existing standard Gemini TTS engine remains available as an explicit TTS option. Live text and Telegram voice-note input are processed through a short-lived WebSocket session and produce audio only when the user selects the Live voice route.
