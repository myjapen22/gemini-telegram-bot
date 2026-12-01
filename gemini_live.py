"""Small Google GenAI helpers for text replies and short-lived Live API turns."""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import wave
from dataclasses import dataclass
from typing import Any, Callable, Iterable
from urllib.parse import quote

import requests
from google import genai
from google.genai import types

logger = logging.getLogger("telegram-gemini-tts-bot.gemini-live")
LIVE_MODEL = "gemini-3.8-live"
LIVE_VOICES = (
    "Zephyr", "Kore", "Leda", "Aoede", "Callirrhoe", "Autonoe", "Despina", "Erinome",
    "Laomedeia", "Achernar", "Gacrux", "Pulcherrima", "Vindemiatrix", "Sulafat",
    "Puck", "Charon", "Fenrir", "Orus", "Enceladus", "Iapetus", "Umbriel", "Algieba",
    "Algenib", "Rasalgethi", "Alnilam", "Schedar", "Achird", "Zubenelgenubi", "Sadachbia",
    "Sadaltager",
)
GENERATE_CONTENT_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


@dataclass(frozen=True)
class LiveResult:
    audio_pcm: bytes
    output_transcript: str = ""
    input_transcript: str = ""


class GeminiLiveError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None, body: str = ""):
        self.status_code = status_code
        self.body = body
        super().__init__(message)


class GeminiTextError(RuntimeError):
    def __init__(self, status_code: int, model: str, body: str):
        self.status_code = status_code
        self.model = model
        self.body = body
        super().__init__(f"Gemini text API error {status_code} for {model}: {body[:1000]}")


def parse_api_keys(key_list: str | None, single_key: str | None = None) -> list[str]:
    """Return unique keys, preferring GEMINI_API_KEYS and retaining legacy-key compatibility."""
    candidates = []
    if key_list:
        candidates.extend(part.strip() for part in key_list.split(","))
    if single_key:
        candidates.append(single_key.strip())
    result: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if candidate and candidate not in seen:
            seen.add(candidate)
            result.append(candidate)
    return result


def build_live_config(voice: str, system_instruction: str, include_input_transcription: bool = False) -> dict[str, Any]:
    if voice not in LIVE_VOICES:
        raise ValueError(f"Unsupported Gemini Live voice: {voice}")
    config: dict[str, Any] = {
        "response_modalities": ["AUDIO"],
        "system_instruction": system_instruction.strip(),
        "speech_config": {
            "voice_config": {
                "prebuilt_voice_config": {"voice_name": voice},
            },
        },
        "output_audio_transcription": {},
    }
    if include_input_transcription:
        config["input_audio_transcription"] = {}
    return config


def _status_code(exc: Exception) -> int | None:
    for name in ("status_code", "code", "status"):
        value = getattr(exc, name, None)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
    return None


def _exception_text(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    body = getattr(response, "text", "") if response is not None else ""
    return str(body or exc)[:2000]


def _retryable_live_error(exc: Exception) -> bool:
    status = _status_code(exc)
    if status is not None:
        return status in {401, 403, 408, 429, 500, 502, 503, 504}
    name = type(exc).__name__.lower()
    module = type(exc).__module__.lower()
    return isinstance(exc, (TimeoutError, ConnectionError, OSError, asyncio.TimeoutError)) or any(
        fragment in name or fragment in module for fragment in ("connectionclosed", "websocket", "timeout")
    )


def _part_audio_bytes(part: Any) -> bytes:
    inline_data = getattr(part, "inline_data", None)
    if inline_data is None and isinstance(part, dict):
        inline_data = part.get("inline_data") or part.get("inlineData")
    if inline_data is None:
        return b""
    data = getattr(inline_data, "data", None) if not isinstance(inline_data, dict) else inline_data.get("data")
    if data is None:
        return b""
    if isinstance(data, bytes):
        return data
    if isinstance(data, bytearray):
        return bytes(data)
    if isinstance(data, str):
        return base64.b64decode(data)
    return bytes(data)


def _text_from_transcription(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return str(value.get("text", ""))
    return str(getattr(value, "text", "") or "")


async def _send_and_collect(
    session: Any,
    *,
    text: str | None,
    audio_pcm: bytes | None,
    history: list[dict[str, Any]],
    timeout_seconds: float,
) -> LiveResult:
    if text is None and not audio_pcm:
        raise ValueError("A text or audio input is required")
    if text is not None:
        turns = [*history, {"role": "user", "parts": [{"text": text}]}]
        await session.send_client_content(turns=turns, turn_complete=True)
    else:
        if history:
            await session.send_client_content(turns=history, turn_complete=False)
        await session.send_realtime_input(
            audio=types.Blob(data=audio_pcm, mime_type="audio/pcm;rate=16000")
        )
        await session.send_realtime_input(audio_stream_end=True)

    audio_chunks: list[bytes] = []
    output_text: list[str] = []
    input_text: list[str] = []
    async with asyncio.timeout(timeout_seconds):
        async for message in session.receive():
            content = getattr(message, "server_content", None)
            if content is None:
                continue
            model_turn = getattr(content, "model_turn", None)
            for part in getattr(model_turn, "parts", []) or []:
                audio = _part_audio_bytes(part)
                if audio:
                    audio_chunks.append(audio)
            out_transcript = _text_from_transcription(getattr(content, "output_transcription", None))
            in_transcript = _text_from_transcription(getattr(content, "input_transcription", None))
            if out_transcript:
                output_text.append(out_transcript)
            if in_transcript:
                input_text.append(in_transcript)
            if getattr(content, "turn_complete", False) or getattr(content, "generation_complete", False):
                break

    pcm = b"".join(audio_chunks)
    if not pcm:
        raise GeminiLiveError("Gemini Live completed without returning audio.")
    return LiveResult(pcm, "".join(output_text).strip(), "".join(input_text).strip())


async def generate_live_response(
    *,
    api_keys: Iterable[str],
    voice: str,
    system_instruction: str,
    text: str | None = None,
    audio_pcm: bytes | None = None,
    history: list[dict[str, Any]] | None = None,
    timeout_seconds: float = 90.0,
    client_factory: Callable[..., Any] | None = None,
) -> LiveResult:
    """Create one short-lived audio-response Live session, rotating configured keys on transient errors."""
    keys = list(dict.fromkeys(key.strip() for key in api_keys if key and key.strip()))
    if not keys:
        raise GeminiLiveError("No Gemini API key is configured.")
    if voice not in LIVE_VOICES:
        raise ValueError(f"Unsupported Gemini Live voice: {voice}")
    if client_factory is None:
        client_factory = genai.Client

    last_error: Exception | None = None
    for key_index, api_key in enumerate(keys):
        client = None
        try:
            client = client_factory(api_key=api_key, http_options={"api_version": "v1beta"})
            config = build_live_config(voice, system_instruction, include_input_transcription=audio_pcm is not None)
            async with asyncio.timeout(timeout_seconds):
                async with client.aio.live.connect(model=LIVE_MODEL, config=config) as session:
                    return await _send_and_collect(
                        session,
                        text=text,
                        audio_pcm=audio_pcm,
                        history=history or [],
                        timeout_seconds=timeout_seconds,
                    )
        except Exception as exc:
            last_error = exc
            retry = _retryable_live_error(exc)
            status = _status_code(exc)
            logger.warning(
                "Gemini Live attempt failed for key slot %s/%s: status=%s retryable=%s error=%s",
                key_index + 1, len(keys), status, retry, _exception_text(exc),
            )
            if not retry or key_index + 1 >= len(keys):
                break
        finally:
            if client is not None:
                aio_client = getattr(client, "aio", None)
                close = getattr(aio_client, "aclose", None)
                if close:
                    try:
                        await close()
                    except Exception:
                        logger.debug("Could not close GenAI async client", exc_info=True)

    status = _status_code(last_error) if last_error else None
    body = _exception_text(last_error) if last_error else ""
    raise GeminiLiveError(
        "Gemini Live request failed" + (f" (HTTP {status})" if status else "") + (f": {body}" if body else "."),
        status_code=status,
        body=body,
    ) from last_error


def generate_text_reply(
    *,
    text: str,
    history: list[dict[str, Any]],
    api_keys: Iterable[str],
    model: str = "gemini-3.8-flash",
    fallback_model: str = "",
    system_instruction: str = "",
    audio_data: bytes | None = None,
    audio_mime_type: str = "audio/wav",
    timeout_seconds: float = 60.0,
) -> str:
    """Generate an ordinary text-only reply with bounded model/key fallback."""
    keys = list(dict.fromkeys(key.strip() for key in api_keys if key and key.strip()))
    if not keys:
        raise GeminiTextError(0, model, "No Gemini API key is configured.")
    models = [model]
    if fallback_model and fallback_model != model:
        models.append(fallback_model)
    user_parts: list[dict[str, Any]] = [{"text": text}]
    if audio_data:
        user_parts.append({
            "inlineData": {
                "mimeType": audio_mime_type,
                "data": base64.b64encode(audio_data).decode("ascii"),
            },
        })
    request_payload: dict[str, Any] = {"contents": [*history, {"role": "user", "parts": user_parts}]}
    if system_instruction.strip():
        request_payload["systemInstruction"] = {"parts": [{"text": system_instruction.strip()}]}
    last_error: GeminiTextError | None = None

    for model_index, model_name in enumerate(models):
        endpoint = GENERATE_CONTENT_URL.format(model=quote(model_name, safe="-_."))
        for key_index, api_key in enumerate(keys):
            response = requests.post(
                endpoint,
                headers={"x-goog-api-key": api_key, "content-type": "application/json"},
                json=request_payload,
                timeout=timeout_seconds,
            )
            if response.ok:
                try:
                    payload = response.json()
                    parts = payload["candidates"][0]["content"]["parts"]
                    answer = "".join(str(part.get("text", "")) for part in parts if part.get("text"))
                except (ValueError, KeyError, IndexError, TypeError) as exc:
                    raise GeminiTextError(response.status_code, model_name, f"Invalid response: {response.text[:1500]}") from exc
                if not answer.strip():
                    raise GeminiTextError(response.status_code, model_name, "Gemini returned an empty text reply.")
                return answer.strip()

            last_error = GeminiTextError(response.status_code, model_name, response.text)
            should_rotate = response.status_code in {401, 403, 429}
            if should_rotate and key_index + 1 < len(keys):
                continue
            if model_index + 1 < len(models) and response.status_code in {400, 404, 429, 500, 502, 503, 504}:
                break
            raise last_error

    if last_error:
        raise last_error
    raise GeminiTextError(0, model, "Gemini returned no text reply.")


def pcm_to_wav_bytes(pcm: bytes, sample_rate: int = 16000) -> bytes:
    """Wrap mono 16-bit PCM in a WAV header for GenerateContent audio fallback."""
    if not pcm:
        raise ValueError("PCM audio cannot be empty")
    output = io.BytesIO()
    with wave.open(output, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm)
    return output.getvalue()
