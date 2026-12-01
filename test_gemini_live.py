import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import gemini_live


class FakeQuotaError(Exception):
    status_code = 429


class FakeResponse:
    def __init__(self, chunk: bytes, complete: bool, transcript: str = ""):
        part = SimpleNamespace(inline_data=SimpleNamespace(data=chunk))
        self.server_content = SimpleNamespace(
            model_turn=SimpleNamespace(parts=[part]) if chunk else None,
            output_transcription=SimpleNamespace(text=transcript) if transcript else None,
            input_transcription=None,
            turn_complete=complete,
            generation_complete=False,
        )


class FakeSession:
    def __init__(self):
        self.sent_text = []
        self.sent_audio = []

    async def send_client_content(self, **kwargs):
        self.sent_text.append(kwargs)

    async def send_realtime_input(self, **kwargs):
        self.sent_audio.append(kwargs)

    async def receive(self):
        yield FakeResponse(b"pcm-a", False, "မင်္ဂလာ")
        yield FakeResponse(b"pcm-b", True, "ပါ")


class FakeClient:
    def __init__(self, key, fail=False):
        self.key = key
        self.fail = fail
        self.session = FakeSession()
        self.config = None
        self.model = None
        self.closed = False
        self.aio = SimpleNamespace(live=SimpleNamespace(connect=self.connect), aclose=self.aclose)

    def connect(self, model, config):
        self.model = model
        self.config = config
        client = self

        class Connection:
            async def __aenter__(self):
                if client.fail:
                    raise FakeQuotaError("quota exhausted")
                return client.session

            async def __aexit__(self, exc_type, exc, tb):
                return False

        return Connection()

    async def aclose(self):
        self.closed = True


class GeminiLiveTests(unittest.TestCase):
    def test_key_pool_parser_is_unique_and_supports_legacy_key(self):
        self.assertEqual(
            gemini_live.parse_api_keys("first, second,first,", "legacy"),
            ["first", "second", "legacy"],
        )
        self.assertEqual(gemini_live.parse_api_keys("", "legacy"), ["legacy"])

    def test_setup_config_uses_audio_and_selected_preset_voice(self):
        config = gemini_live.build_live_config("Zephyr", "Use a calm narrator voice", True)
        self.assertEqual(config["response_modalities"], ["AUDIO"])
        self.assertEqual(
            config["speech_config"]["voice_config"]["prebuilt_voice_config"]["voice_name"],
            "Zephyr",
        )
        self.assertEqual(config["system_instruction"], "Use a calm narrator voice")
        self.assertIn("input_audio_transcription", config)
        self.assertIn("output_audio_transcription", config)
        with self.assertRaises(ValueError):
            gemini_live.build_live_config("Unknown", "test")

    def test_live_text_turn_assembles_all_audio_parts_and_transcript(self):
        client = FakeClient("only-key")
        clients = []

        def factory(**kwargs):
            instance = client
            clients.append((kwargs, instance))
            return instance

        result = asyncio.run(gemini_live.generate_live_response(
            api_keys=["only-key"],
            voice="Kore",
            system_instruction="Speak in Burmese.",
            text="နေကောင်းလား",
            history=[{"role": "model", "parts": [{"text": "မင်္ဂလာပါ"}]}],
            client_factory=factory,
        ))
        self.assertEqual(result.audio_pcm, b"pcm-apcm-b")
        self.assertEqual(result.output_transcript, "မင်္ဂလာပါ")
        self.assertEqual(client.model, "gemini-3.8-live")
        self.assertEqual(client.config["response_modalities"], ["AUDIO"])
        self.assertEqual(client.config["speech_config"]["voice_config"]["prebuilt_voice_config"]["voice_name"], "Kore")
        self.assertEqual(len(client.session.sent_text[0]["turns"]), 2)
        self.assertTrue(client.session.sent_text[0]["turn_complete"])
        self.assertTrue(client.closed)

    def test_audio_turn_sends_16khz_pcm_and_stream_end(self):
        client = FakeClient("only-key")
        result = asyncio.run(gemini_live.generate_live_response(
            api_keys=["only-key"],
            voice="Puck",
            system_instruction="Answer in Burmese.",
            audio_pcm=b"\x00\x00" * 12,
            client_factory=lambda **kwargs: client,
        ))
        blob = client.session.sent_audio[0]["audio"]
        self.assertEqual(blob.data, b"\x00\x00" * 12)
        self.assertEqual(blob.mime_type, "audio/pcm;rate=16000")
        self.assertEqual(client.session.sent_audio[1], {"audio_stream_end": True})
        self.assertEqual(result.audio_pcm, b"pcm-apcm-b")
        self.assertIn("input_audio_transcription", client.config)

    def test_websocket_quota_failure_rotates_to_next_key(self):
        created = []

        def factory(api_key, **kwargs):
            client = FakeClient(api_key, fail=(api_key == "quota-key"))
            created.append(client)
            return client

        result = asyncio.run(gemini_live.generate_live_response(
            api_keys=["quota-key", "working-key"],
            voice="Fenrir",
            system_instruction="Read clearly.",
            text="Hello",
            client_factory=factory,
        ))
        self.assertTrue(result.audio_pcm)
        self.assertEqual([client.key for client in created], ["quota-key", "working-key"])
        self.assertTrue(all(client.closed for client in created))

    def test_generate_content_falls_through_key_pool_and_preserves_system_prompt(self):
        first = SimpleNamespace(ok=False, status_code=429, text='{"error":"quota"}')
        second = SimpleNamespace(
            ok=True,
            status_code=200,
            text="",
            json=lambda: {"candidates": [{"content": {"parts": [{"text": "ဟုတ်ကဲ့"}]}}]},
        )
        with patch.object(gemini_live.requests, "post", side_effect=[first, second]) as post:
            answer = gemini_live.generate_text_reply(
                text="အဆင်ပြေလား",
                history=[],
                api_keys=["project-a", "project-b"],
                system_instruction="Answer briefly in Burmese.",
                audio_data=b"sample-audio",
                audio_mime_type="audio/wav",
            )
        self.assertEqual(answer, "ဟုတ်ကဲ့")
        self.assertIn("gemini-3.8-flash:generateContent", post.call_args_list[0].args[0])
        self.assertEqual(post.call_args_list[0].kwargs["headers"]["x-goog-api-key"], "project-a")
        self.assertEqual(post.call_args_list[1].kwargs["headers"]["x-goog-api-key"], "project-b")
        payload = post.call_args_list[1].kwargs["json"]
        self.assertEqual(payload["systemInstruction"]["parts"][0]["text"], "Answer briefly in Burmese.")
        self.assertEqual(payload["contents"][0]["parts"][0]["text"], "အဆင်ပြေလား")
        inline_audio = payload["contents"][0]["parts"][1]["inlineData"]
        self.assertEqual(inline_audio["mimeType"], "audio/wav")
        self.assertEqual(inline_audio["data"], "c2FtcGxlLWF1ZGlv")

    def test_audio_fallback_wav_has_expected_mono_pcm_header(self):
        wav_data = gemini_live.pcm_to_wav_bytes(b"\x00\x00" * 10)
        self.assertEqual(wav_data[:4], b"RIFF")
        self.assertEqual(wav_data[8:12], b"WAVE")
        with self.assertRaises(ValueError):
            gemini_live.pcm_to_wav_bytes(b"")


if __name__ == "__main__":
    unittest.main()
