import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("GEMINI_API_KEY", "dummy-test-key")
os.environ.setdefault("ALLOWED_TELEGRAM_USER_IDS", "7589831382")

import bot


class TTSRotationTests(unittest.TestCase):
    def test_large_key_pool_is_cycled_in_bounded_batches(self):
        bot._gemini_key_cursor = 0
        keys = [f"key-{index}" for index in range(8)]
        with patch.object(bot, "GEMINI_API_KEYS", keys), patch.object(bot, "GEMINI_MAX_KEY_ATTEMPTS", 3):
            self.assertEqual(bot.next_gemini_api_key_order(), ["key-0", "key-1", "key-2"])
            self.assertEqual(bot.next_gemini_api_key_order(), ["key-3", "key-4", "key-5"])
            self.assertEqual(bot.next_gemini_api_key_order(), ["key-6", "key-7", "key-0"])

    def test_tts_rotates_keys_then_uses_existing_model_fallback(self):
        bot._gemini_key_cursor = 0
        generated = []

        def fake_generate(text, voice, model, speed, style, api_key=None):
            generated.append((model, api_key))
            if model == bot.GEMINI_MODEL:
                raise bot.GeminiTTSAPIError(429, model, "quota exhausted")
            return "YQ=="

        def fake_ffmpeg(command, **kwargs):
            Path(command[-1]).write_bytes(b"test-mp3")
            return subprocess.CompletedProcess(command, 0)

        with patch.object(bot, "GEMINI_API_KEYS", ["project-a-key", "project-b-key"]), \
             patch.object(bot, "_generate_audio_base64", side_effect=fake_generate), \
             patch.object(bot.subprocess, "run", side_effect=fake_ffmpeg):
            result = bot.synthesize_speech("မင်္ဂလာပါ", "Kore", "normal", "trailer")
            try:
                self.assertEqual(result.read_bytes(), b"test-mp3")
            finally:
                bot.cleanup_audio(result)

        self.assertEqual(generated[0], (bot.GEMINI_MODEL, "project-a-key"))
        self.assertEqual(generated[1], (bot.GEMINI_MODEL, "project-b-key"))
        self.assertEqual(generated[2], (bot.GEMINI_FALLBACK_MODEL, "project-b-key"))


if __name__ == "__main__":
    unittest.main()
