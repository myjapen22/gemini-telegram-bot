import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ["TELEGRAM_BOT_TOKEN"] = "123456:dummy"
os.environ["GEMINI_API_KEY"] = "dummy-gemini-key"
os.environ["VOICE_CLONE_API_KEY"] = "dummy-fish-key"
os.environ["ALLOWED_TELEGRAM_USER_IDS"] = "1"
os.environ["PORT"] = "0"

import bot  # noqa: E402


class FakeStatus:
    def __init__(self):
        self.edits = []

    async def edit_text(self, text):
        self.edits.append(text)


class FakeChat:
    async def send_action(self, action):
        return None


class FakeMessage:
    def __init__(self, text=""):
        self.text = text
        self.replies = []
        self.status = None
        self.document_payload = None
        self.voice_payload = None
        self.chat = FakeChat()

    async def reply_text(self, text, **kwargs):
        self.replies.append((text, kwargs))
        self.status = FakeStatus()
        return self.status

    async def reply_document(self, document, filename=None, caption=None):
        self.document_payload = document.read()
        self.document_filename = filename
        self.document_caption = caption

    async def reply_voice(self, voice, caption=None):
        self.voice_payload = voice.read()
        self.voice_caption = caption


class FakeCallback:
    def __init__(self, data):
        self.data = data
        self.message = FakeMessage()
        self.edits = []

    async def answer(self):
        return None

    async def edit_message_text(self, text, **kwargs):
        self.edits.append((text, kwargs))


def owner_update(message=None, callback_query=None):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=1),
        message=message,
        callback_query=callback_query,
    )


def response(status, payload=None, content=b"audio-bytes"):
    return SimpleNamespace(
        ok=200 <= status < 300,
        status_code=status,
        content=content,
        headers={"Content-Type": "audio/mpeg"},
        json=lambda: payload or {},
    )


class ElevenLabsKeyConfigurationTests(unittest.TestCase):
    def test_comma_separated_list_falls_back_to_legacy_single_key_and_deduplicates(self):
        with patch.dict(
            os.environ,
            {"ELEVENLABS_API_KEYS": " alpha, beta ,,alpha ", "ELEVENLABS_API_KEY": "fallback"},
            clear=True,
        ):
            self.assertEqual(bot._configured_elevenlabs_api_keys(), ["alpha", "beta"])
        with patch.dict(os.environ, {"ELEVENLABS_API_KEY": " one-key "}, clear=True):
            self.assertEqual(bot._configured_elevenlabs_api_keys(), ["one-key"])

    def test_key_pool_accepts_more_than_one_hundred_keys(self):
        keys = ",".join(f"key-{index}" for index in range(125))
        with patch.dict(os.environ, {"ELEVENLABS_API_KEYS": keys}, clear=True):
            configured = bot._configured_elevenlabs_api_keys()
        self.assertEqual(len(configured), 125)
        self.assertEqual(configured[-1], "key-124")


class ElevenLabsRotationTests(unittest.TestCase):
    def setUp(self):
        self.keys_patch = patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one", "key-two", "key-three"])
        self.keys_patch.start()
        self.index_patch = patch.object(bot, "ELEVENLABS_ACTIVE_KEY_INDEX", 0)
        self.index_patch.start()
        self.addCleanup(self.index_patch.stop)
        self.addCleanup(self.keys_patch.stop)

    def test_invalid_api_key_does_not_rotate(self):
        with patch.object(
            bot.requests,
            "post",
            return_value=response(401, {"detail": {"status": "invalid_api_key", "message": "Invalid key"}}),
        ) as post:
            with self.assertRaises(bot.ElevenLabsAPIError) as raised:
                bot._elevenlabs_request("https://example.test/tts", "tts", json={"text": "ဟယ်လို"})
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.kwargs["headers"]["xi-api-key"], "key-one")
        self.assertEqual(raised.exception.error_status, "invalid_api_key")
        self.assertEqual(bot.ELEVENLABS_ACTIVE_KEY_INDEX, 0)

    def test_quota_error_rotates_but_concurrency_429_does_not(self):
        with patch.object(
            bot.requests,
            "post",
            side_effect=[
                response(400, {"detail": {"status": "quota_exceeded", "message": "No quota"}}),
                response(200),
            ],
        ) as post:
            _, index = bot._elevenlabs_request("https://example.test/tts", "tts")
        self.assertEqual(index, 1)
        self.assertEqual(post.call_count, 2)

        with patch.object(
            bot.requests,
            "post",
            side_effect=[
                response(401, {"detail": {"status": "quota_exceeded", "message": "No credits"}}),
                response(200),
            ],
        ) as post:
            result, index = bot._elevenlabs_request("https://example.test/tts", "tts")
        self.assertTrue(result.ok)
        self.assertEqual(index, 2)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0].kwargs["headers"]["xi-api-key"], "key-two")
        self.assertEqual(post.call_args_list[1].kwargs["headers"]["xi-api-key"], "key-three")

        with patch.object(
            bot.requests,
            "post",
            return_value=response(429, {"detail": {"code": "concurrent_limit_exceeded", "message": "Wait"}}),
        ) as post:
            with self.assertRaises(bot.ElevenLabsAPIError) as raised:
                bot._elevenlabs_request("https://example.test/tts", "tts")
        self.assertEqual(raised.exception.status_code, 429)
        post.assert_called_once()

    def test_provider_error_never_exposes_a_key_in_exception_text(self):
        with patch.object(
            bot.requests,
            "post",
            return_value=response(401, {"detail": {"status": "invalid_api_key", "message": "Invalid key"}}),
        ):
            with self.assertRaises(bot.ElevenLabsAPIError) as raised:
                bot._elevenlabs_request("https://example.test/tts", "tts")
        self.assertNotIn("key-one", str(raised.exception))
        self.assertEqual(raised.exception.error_code, "invalid_api_key")

    def test_catalog_does_not_rotate_on_invalid_key_but_rotates_on_quota(self):
        with patch.object(
            bot.requests,
            "get",
            return_value=response(401, {"detail": {"status": "invalid_api_key", "message": "Invalid key"}}),
        ) as get:
            with self.assertRaises(bot.ElevenLabsAPIError):
                bot._elevenlabs_request("https://example.test/voices", "voice catalog", http_method="GET")
        self.assertEqual(get.call_count, 1)
        with patch.object(
            bot.requests,
            "get",
            side_effect=[
                response(403, {"detail": {"code": "quota_exceeded", "message": "No credits"}}),
                response(200, {"voices": []}, b""),
            ],
        ) as get:
            result, index = bot._elevenlabs_request(
                "https://example.test/voices", "voice catalog", http_method="GET"
            )
        self.assertTrue(result.ok)
        self.assertEqual(index, 1)
        self.assertEqual(get.call_args_list[1].kwargs["headers"]["xi-api-key"], "key-two")

    def test_missing_permissions_does_not_rotate_catalog_key(self):
        with patch.object(
            bot.requests,
            "get",
            return_value=response(401, {"detail": {"status": "missing_permissions", "message": "voices_read"}}),
        ) as get:
            with self.assertRaises(bot.ElevenLabsAPIError) as raised:
                bot._elevenlabs_request("https://example.test/voices", "voice catalog", http_method="GET")
        self.assertEqual(get.call_count, 1)
        self.assertEqual(raised.exception.error_status, "missing_permissions")
        self.assertFalse(bot._elevenlabs_should_rotate(raised.exception))

    def test_only_exact_quota_exceeded_status_or_code_rotates(self):
        for error in (
            bot.ElevenLabsAPIError(401, "tts", error_status="quota-exceeded"),
            bot.ElevenLabsAPIError(402, "tts", error_code="insufficient_credits"),
            bot.ElevenLabsAPIError(429, "tts", error_code="rate_limit_exceeded"),
        ):
            with self.subTest(error=error.error_code):
                self.assertFalse(bot._elevenlabs_should_rotate(error))

    def test_error_status_and_code_are_preserved_separately(self):
        parsed = bot._elevenlabs_response_error(
            response(401, {"detail": {"status": "missing_permissions", "code": "voices_read", "message": "Permission off"}})
        )
        self.assertEqual(parsed, ("missing_permissions", "voices_read", "Permission off", ""))


class ElevenLabsProviderTests(unittest.TestCase):
    def setUp(self):
        self.keys_patch = patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one"])
        self.keys_patch.start()
        self.addCleanup(self.keys_patch.stop)

    def test_burmese_text_uses_eleven_v4_utf8_language_and_records_tagged_characters(self):
        with tempfile.TemporaryDirectory() as temp:
            usage_path = Path(temp) / "usage.json"
            with patch.object(bot, "ELEVENLABS_USAGE_FILE", usage_path), patch.object(
                bot.requests, "post", return_value=response(200, {}, b"mp3-bytes")
            ) as post:
                audio, index = bot._generate_elevenlabs_audio(
                    "မင်္ဂလာပါ။", "voice-123", "fast_paced_recap"
                )
            self.assertEqual(audio, b"mp3-bytes")
            self.assertEqual(index, 0)
            args, kwargs = post.call_args
            self.assertEqual(args[0], "https://api.elevenlabs.io/v1/text-to-speech/voice-123")
            self.assertEqual(kwargs["headers"]["xi-api-key"], "key-one")
            self.assertEqual(kwargs["headers"]["Content-Type"], "application/json; charset=utf-8")
            self.assertEqual(kwargs["params"], {"output_format": "mp3_44100_128"})
            payload_bytes = kwargs["data"]
            self.assertIn("မင်္ဂလာပါ။".encode("utf-8"), payload_bytes)
            self.assertNotIn(b"\\u", payload_bytes)
            payload = json.loads(payload_bytes.decode("utf-8"))
            self.assertEqual(payload["text"], "[excited] မင်္ဂလာပါ။")
            self.assertEqual(payload["model_id"], "eleven_v4")
            self.assertEqual(payload["language_code"], "my")
            self.assertEqual(
                payload["voice_settings"],
                {
                    "stability": 0.38,
                    "similarity_boost": 0.75,
                    "use_speaker_boost": True,
                },
            )
            self.assertEqual(kwargs["timeout"], (15, 120))
            saved = __import__("json").loads(usage_path.read_text(encoding="utf-8"))
            self.assertEqual(sum(saved["keys"].values()), len("[excited] မင်္ဂလာပါ။"))
            self.assertNotIn("key-one", usage_path.read_text(encoding="utf-8"))

    def test_v4_horror_delivery_uses_audio_tag_and_omits_numeric_style(self):
        with patch.object(bot.requests, "post", return_value=response(200, {}, b"audio")) as post:
            bot._generate_elevenlabs_audio("ဟယ်လို", "voice-123", "dark_horror")
        payload = json.loads(post.call_args.kwargs["data"].decode("utf-8"))
        self.assertEqual(payload["text"], "[whispers] ဟယ်လို")
        self.assertEqual(payload["model_id"], "eleven_v4")
        self.assertEqual(payload["language_code"], "my")
        self.assertNotIn("style", payload["voice_settings"])
        self.assertEqual(
            payload["voice_settings"],
            {"stability": 0.30, "similarity_boost": 0.75, "use_speaker_boost": True},
        )

    def test_model_unavailability_retries_v2_with_same_voice_and_utf8_without_v4_fields(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(bot, "ELEVENLABS_USAGE_FILE", Path(temp) / "usage.json"), patch.object(
                bot.requests,
                "post",
                side_effect=[
                    response(400, {"detail": {"code": "model_not_supported", "message": "Model unavailable"}}),
                    response(200, {}, b"v2-audio"),
                ],
            ) as post:
                audio, index = bot._generate_elevenlabs_audio("မင်္ဂလာပါ။", "exact-su-id", "dark_horror")
        self.assertEqual(audio, b"v2-audio")
        self.assertEqual(index, 0)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0].args[0], post.call_args_list[1].args[0])
        first_payload = json.loads(post.call_args_list[0].kwargs["data"].decode("utf-8"))
        second_bytes = post.call_args_list[1].kwargs["data"]
        second_payload = json.loads(second_bytes.decode("utf-8"))
        self.assertEqual(first_payload["text"], "[whispers] မင်္ဂလာပါ။")
        self.assertEqual(first_payload["model_id"], "eleven_v4")
        self.assertIn("မင်္ဂလာပါ။".encode("utf-8"), second_bytes)
        self.assertEqual(second_payload["text"], "မင်္ဂလာပါ။")
        self.assertEqual(second_payload["model_id"], "eleven_multilingual_v2")
        self.assertNotIn("language_code", second_payload)
        self.assertNotIn("[whispers]", second_payload["text"])

    def test_v4_fallback_is_not_triggered_by_quota_permission_or_generic_errors(self):
        failures = [
            (401, {"detail": {"status": "quota_exceeded", "message": "No credits"}}),
            (401, {"detail": {"status": "missing_permissions", "message": "TTS access denied"}}),
            (401, {"detail": {"status": "invalid_api_key", "message": "Bad key"}}),
            (500, {"detail": {"code": "server_error", "message": "Temporary failure"}}),
        ]
        for status, payload in failures:
            with self.subTest(payload=payload), patch.object(
                bot.requests, "post", return_value=response(status, payload)
            ) as post:
                with self.assertRaises(bot.ElevenLabsAPIError):
                    bot._generate_elevenlabs_audio("မင်္ဂလာပါ။", "exact-voice-id")
                post.assert_called_once()

    def test_quota_message_requires_explicit_quota_status_or_code(self):
        status_401 = bot.ElevenLabsAPIError(401, "tts", error_status="missing_permissions")
        generic_402 = bot.ElevenLabsAPIError(402, "tts", error_status="payment_required")
        quota_code = bot.ElevenLabsAPIError(400, "tts", error_code="quota_exceeded")
        self.assertNotIn("quota မလုံလောက်", bot.elevenlabs_failure_message(status_401))
        self.assertNotIn("quota မလုံလောက်", bot.elevenlabs_failure_message(generic_402))
        self.assertIn("quota မလုံလောက်", bot.elevenlabs_failure_message(quota_code))

    def test_402_payment_and_credit_errors_are_clear_and_do_not_fallback(self):
        for provider_error in ("payment_required", "insufficient_credits"):
            with self.subTest(provider_error=provider_error):
                error = bot.ElevenLabsAPIError(402, "tts", error_status=provider_error)
                message = bot.elevenlabs_failure_message(error)
                self.assertIn(provider_error, message)
                self.assertIn("credits/payment", message)
                self.assertFalse(bot._elevenlabs_should_fallback_from_model(error))

    def test_402_model_entitlement_errors_are_clear_and_fallback(self):
        for provider_error in ("subscription_required", "model_access_denied", "feature_not_available"):
            with self.subTest(provider_error=provider_error):
                error = bot.ElevenLabsAPIError(402, "tts", error_code=provider_error)
                message = bot.elevenlabs_failure_message(error)
                self.assertIn(provider_error, message)
                self.assertIn("entitlement", message)
                self.assertTrue(bot._elevenlabs_should_fallback_from_model(error))

    def test_402_message_can_qualify_for_model_fallback(self):
        error = bot.ElevenLabsAPIError(
            402,
            "tts",
            message="This model requires a paid subscription plan.",
        )
        self.assertTrue(bot._elevenlabs_should_fallback_from_model(error))

    def test_402_empty_or_non_json_body_is_explicitly_reported(self):
        error = bot.ElevenLabsAPIError(402, "tts")
        message = bot.elevenlabs_failure_message(error)
        self.assertIn("status/code unavailable", message)
        self.assertIn("HTTP 402", message)
        non_json = SimpleNamespace(
            ok=False,
            status_code=402,
            content=b"payment required",
            headers={},
            json=lambda: (_ for _ in ()).throw(ValueError("not JSON")),
        )
        with patch.object(bot.requests, "post", return_value=non_json):
            with self.assertRaises(bot.ElevenLabsAPIError) as raised:
                bot._elevenlabs_request("https://example.test/tts", "tts")
        self.assertEqual(bot.elevenlabs_failure_message(raised.exception), message)

    def test_402_logging_redacts_configured_key_and_includes_provider_fields(self):
        secret = "test-elevenlabs-secret"
        with patch.object(bot, "ELEVENLABS_API_KEYS", [secret]), patch.object(
            bot.requests,
            "post",
            return_value=response(
                402,
                {
                    "detail": {
                        "status": "payment_required",
                        "code": "insufficient_credits",
                        "param": "model_id",
                        "message": f"account {secret} requires payment",
                    }
                },
            ),
        ):
            with self.assertLogs(bot.logger, level="WARNING") as logs:
                with self.assertRaises(bot.ElevenLabsAPIError):
                    bot._elevenlabs_request("https://example.test/tts", "tts")
        joined = "\n".join(logs.output)
        self.assertIn("status='payment_required'", joined)
        self.assertIn("code='insufficient_credits'", joined)
        self.assertIn("param='model_id'", joined)
        self.assertNotIn(secret, joined)

    def test_quota_user_message_only_when_every_configured_key_reports_quota_exceeded(self):
        quota_response = response(401, {"detail": {"status": "quota_exceeded", "message": "No credits"}})
        with patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one", "key-two", "key-three"]), patch.object(
            bot, "ELEVENLABS_ACTIVE_KEY_INDEX", 0
        ), patch.object(bot.requests, "post", side_effect=[quota_response, quota_response, quota_response]) as post:
            with self.assertRaises(bot.ElevenLabsAPIError) as raised:
                bot._elevenlabs_request("https://example.test/tts", "tts")
        self.assertEqual(post.call_count, 3)
        self.assertIn("quota မလုံလောက်", bot.elevenlabs_failure_message(raised.exception))

        mixed_responses = [
            response(401, {"detail": {"code": "quota_exceeded", "message": "No credits"}}),
            response(401, {"detail": {"status": "missing_permissions", "message": "No TTS access"}}),
        ]
        with patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one", "key-two"]), patch.object(
            bot, "ELEVENLABS_ACTIVE_KEY_INDEX", 0
        ), patch.object(bot.requests, "post", side_effect=mixed_responses):
            with self.assertRaises(bot.ElevenLabsAPIError) as raised:
                bot._elevenlabs_request("https://example.test/tts", "tts")
        self.assertNotIn("quota မလုံလောက်", bot.elevenlabs_failure_message(raised.exception))

    def test_elevenlabs_voice_creation_helper_is_removed(self):
        self.assertFalse(hasattr(bot, "create_elevenlabs_voice"))
        self.assertFalse(hasattr(bot, "transcode_elevenlabs_sample"))

    def test_usage_report_is_local_and_labels_estimates_not_live_balances(self):
        with tempfile.TemporaryDirectory() as temp:
            usage_path = Path(temp) / "usage.json"
            with patch.object(bot, "ELEVENLABS_USAGE_FILE", usage_path), patch.object(
                bot, "ELEVENLABS_LOCAL_CHAR_QUOTA_PER_KEY", 10000
            ):
                bot.record_elevenlabs_usage("key-one", 250)
                report = bot.elevenlabs_usage_report(100, active_key_index=0)
            self.assertIn("100 characters", report)
            self.assertIn("9,750 / 10,000", report)
            self.assertIn("local estimate", report)
            self.assertIn("live balance မဟုတ်ပါ", report)
            self.assertIn("quota တစ်ခုတည်း", report)


class ElevenLabsMenuTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot.ELEVENLABS_VOICE_LOOKUP_CACHE.clear()

    async def test_start_shows_all_requested_engine_and_help_options(self):
        message = FakeMessage("/start")
        await bot.start_command(owner_update(message), SimpleNamespace(user_data={}))
        text, kwargs = message.replies[0]
        self.assertIn("Burmese Text-to-Speech Bot", text)
        buttons = [button for row in kwargs["reply_markup"].inline_keyboard for button in row]
        button_text = {button.text for button in buttons}
        self.assertIn("Gemini TTS", button_text)
        self.assertIn("ElevenLabs Text-To-Speech (TTS)", button_text)
        self.assertIn("Fish Audio Voice Engine", button_text)
        self.assertIn("Check Remaining Credits / Usage Stats", button_text)
        self.assertIn("Help / Guide", button_text)

    async def test_model_menu_includes_all_choices_and_defaults_to_v4(self):
        user_data = {}
        buttons = [
            button
            for row in bot.elevenlabs_model_keyboard(user_data).inline_keyboard
            for button in row
        ]
        self.assertEqual(user_data.get("elevenlabs_model_key"), None)
        self.assertEqual(bot.DEFAULT_ELEVENLABS_MODEL_KEY, "v4")
        self.assertEqual(bot._elevenlabs_model_id_for_choice("v4"), "eleven_v4")
        self.assertEqual(
            {button.callback_data for button in buttons if button.callback_data.startswith("eleven:model:")},
            {f"eleven:model:{key}" for key in bot.ELEVENLABS_MODEL_CHOICES},
        )
        selected = [button for button in buttons if button.text.startswith("✓ ")]
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0].callback_data, "eleven:model:v4")
        self.assertIn("Change Model (မော်ဒယ် ရွေးချယ်ရန်)", " ".join(
            button.text for row in bot.elevenlabs_menu_keyboard(user_data).inline_keyboard for button in row
        ))

    async def test_model_selection_is_stored_per_user_and_updates_selected_marker(self):
        user_one = {"elevenlabs_selected_voice_id": "voice-one"}
        user_two = {"elevenlabs_selected_voice_id": "voice-two"}
        callback = FakeCallback("eleven:model:turbo_v2_5")
        await bot.callback_handler(owner_update(callback_query=callback), SimpleNamespace(user_data=user_one))
        self.assertEqual(user_one["elevenlabs_model_key"], "turbo_v2_5")
        self.assertEqual(user_one["elevenlabs_selected_voice_id"], "voice-one")
        self.assertNotIn("elevenlabs_model_key", user_two)
        self.assertIn("only to your account", callback.edits[-1][0])
        selected = [
            button
            for row in bot.elevenlabs_model_keyboard(user_one).inline_keyboard
            for button in row
            if button.text.startswith("✓ ")
        ]
        self.assertEqual([button.callback_data for button in selected], ["eleven:model:turbo_v2_5"])

    def test_model_payloads_apply_supported_model_specific_fields(self):
        text = "မင်္ဂလာပါ"
        v4, _ = bot._elevenlabs_payload_for_model(text, "dark_horror", "eleven_v4")
        v3, _ = bot._elevenlabs_payload_for_model(text, "dark_horror", "eleven_v3")
        turbo, _ = bot._elevenlabs_payload_for_model(text, "dark_horror", "eleven_turbo_v2_5")
        multilingual, _ = bot._elevenlabs_payload_for_model(text, "dark_horror", "eleven_multilingual_v2")
        self.assertEqual(v4["model_id"], "eleven_v4")
        self.assertEqual(v4["language_code"], "my")
        self.assertEqual(v4["text"], "[whispers] " + text)
        self.assertEqual(v3["model_id"], "eleven_v3")
        self.assertEqual(v3["text"], "[whispers] " + text)
        self.assertNotIn("language_code", v3)
        for payload, model_id in ((turbo, "eleven_turbo_v2_5"), (multilingual, "eleven_multilingual_v2")):
            self.assertEqual(payload["model_id"], model_id)
            self.assertEqual(payload["text"], text)
            self.assertNotIn("language_code", payload)
            self.assertNotIn("style", payload["voice_settings"])
            self.assertEqual(payload["voice_settings"]["similarity_boost"], 0.75)

    async def test_switching_from_fish_to_gemini_clears_temporary_clone_state(self):
        with tempfile.TemporaryDirectory() as temp:
            clone_dir = Path(temp) / "clone"
            clone_dir.mkdir()
            sample = clone_dir / "reference.wav"
            sample.write_bytes(b"sample")
            user_data = {
                "active_tts_engine": "fish",
                "voice_clone_sample_path": str(sample),
                "voice_clone_transcript": "private transcript",
                "voice_clone_pending_transcript": True,
            }
            callback = FakeCallback("engine:gemini")
            await bot.callback_handler(owner_update(callback_query=callback), SimpleNamespace(user_data=user_data))
            self.assertEqual(user_data, {"active_tts_engine": "gemini"})
            self.assertFalse(clone_dir.exists())
            self.assertIn("Gemini TTS", callback.edits[0][0])

    async def test_selecting_elevenlabs_opens_tts_menu_without_clone_controls(self):
        callback = FakeCallback("engine:elevenlabs")
        with patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one"]):
            user_data = {}
            await bot.callback_handler(owner_update(callback_query=callback), SimpleNamespace(user_data=user_data))
        self.assertEqual(user_data["active_tts_engine"], "elevenlabs")
        self.assertNotIn("elevenlabs_pending_audio", user_data)
        buttons = [button for row in callback.edits[0][1]["reply_markup"].inline_keyboard for button in row]
        button_text = " ".join(button.text for button in buttons)
        self.assertIn("Select a voice", button_text)
        self.assertIn("Select movie style (Optional)", button_text)
        self.assertFalse(any("clone" in button.text.casefold() for button in buttons))

    async def test_voice_and_style_menus_include_all_requested_presets(self):
        voice_callback = FakeCallback("eleven:voices")
        style_callback = FakeCallback("eleven:styles")
        context = SimpleNamespace(user_data={"active_tts_engine": "elevenlabs"})
        await bot.callback_handler(owner_update(callback_query=voice_callback), context)
        await bot.callback_handler(owner_update(callback_query=style_callback), context)
        voice_buttons = [b for row in voice_callback.edits[0][1]["reply_markup"].inline_keyboard for b in row]
        style_buttons = [b for row in style_callback.edits[0][1]["reply_markup"].inline_keyboard for b in row]
        voice_text = " ".join(button.text for button in voice_buttons)
        style_text = " ".join(button.text for button in style_buttons)
        for name, description in bot.ELEVENLABS_VOICE_PRESETS.values():
            self.assertIn(name, voice_text)
            self.assertIn(description, voice_text)
        for label, _stability, _style in bot.ELEVENLABS_STYLE_PRESETS.values():
            self.assertIn(label, style_text)

    async def test_six_named_preset_voices_use_fresh_dynamic_catalog_matches(self):
        expected = {
            "su": ("Su", "account-su-id"),
            "yan": ("Yan", "account-yan-id"),
            "htet": ("Htet", "account-htet-id"),
            "brian": ("Brian", "account-brian-id"),
            "adam": ("Adam", "account-adam-id"),
            "rachel": ("Rachel", "account-rachel-id"),
        }
        for voice_key, (voice_name, voice_id) in expected.items():
            with self.subTest(voice_key=voice_key):
                callback = FakeCallback(f"eleven:voice:{voice_key}")
                user_data = {"active_tts_engine": "elevenlabs"}
                with patch.object(bot, "lookup_elevenlabs_voice_id", return_value=(voice_id, 0)) as lookup:
                    await bot.callback_handler(
                        owner_update(callback_query=callback), SimpleNamespace(user_data=user_data)
                    )
                self.assertEqual(user_data["elevenlabs_selected_voice_id"], voice_id)
                self.assertEqual(user_data["elevenlabs_selected_voice_key"], voice_key)
                lookup.assert_called_once_with(voice_name, force_refresh=True)
                self.assertIn("Send text", callback.edits[-1][0])

    async def test_su_catalog_empty_clears_selection_and_reports_missing_in_burmese(self):
        callback = FakeCallback("eleven:voice:su")
        user_data = {
            "active_tts_engine": "elevenlabs",
            "elevenlabs_selected_voice_id": "old-selected-voice-id",
            "elevenlabs_selected_voice_key": "adam",
        }
        bot.ELEVENLABS_VOICE_LOOKUP_CACHE.clear()
        with patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one"]), patch.object(
            bot.requests, "get", return_value=response(200, {"voices": []}, b"")
        ) as get:
            await bot.callback_handler(owner_update(callback_query=callback), SimpleNamespace(user_data=user_data))
        self.assertNotIn("elevenlabs_selected_voice_id", user_data)
        self.assertNotIn("elevenlabs_selected_voice_key", user_data)
        self.assertIn("Su ကို သင့် ElevenLabs Voice Library/account ထဲတွင် မတွေ့ပါ", callback.edits[-1][0])
        self.assertIn("အခြား speaker သို့ အလိုအလျောက် မပြောင်းပါ", callback.edits[-1][0])
        self.assertEqual(get.call_args.args[0], "https://api.elevenlabs.io/v1/voices")

    async def test_su_selection_refreshes_a_cached_catalog_match(self):
        callback = FakeCallback("eleven:voice:su")
        user_data = {"active_tts_engine": "elevenlabs"}
        keys = ["key-one"]
        pool_id = bot.hashlib.sha256("\0".join(keys).encode("utf-8")).hexdigest()[:16]
        bot.ELEVENLABS_VOICE_LOOKUP_CACHE[(pool_id, "su")] = (
            bot.time.monotonic() + bot.ELEVENLABS_VOICE_CACHE_TTL_SECONDS,
            "stale-su-id",
            0,
        )
        with patch.object(bot, "ELEVENLABS_API_KEYS", keys), patch.object(
            bot.requests,
            "get",
            return_value=response(200, {"voices": [{"name": "Su", "voice_id": "refreshed-su-id"}]}, b""),
        ) as get:
            await bot.callback_handler(owner_update(callback_query=callback), SimpleNamespace(user_data=user_data))
        self.assertEqual(user_data["elevenlabs_selected_voice_id"], "refreshed-su-id")
        get.assert_called_once()

    async def test_su_catalog_searches_all_configured_keys_for_exact_account_voice(self):
        callback = FakeCallback("eleven:voice:su")
        user_data = {"active_tts_engine": "elevenlabs"}
        bot.ELEVENLABS_VOICE_LOOKUP_CACHE.clear()
        catalog_match = response(200, {"voices": [{"name": "Su", "voice_id": "account-su-id"}]}, b"")
        with patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one", "key-two"]), patch.object(
            bot.requests, "get", side_effect=[response(200, {"voices": []}, b""), catalog_match]
        ) as get:
            await bot.callback_handler(owner_update(callback_query=callback), SimpleNamespace(user_data=user_data))
        self.assertEqual(user_data["elevenlabs_selected_voice_id"], "account-su-id")
        self.assertEqual(user_data["elevenlabs_selected_voice_key"], "su")
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args_list[0].kwargs["headers"]["xi-api-key"], "key-one")
        self.assertEqual(get.call_args_list[1].kwargs["headers"]["xi-api-key"], "key-two")
        self.assertIn("Selected Su", callback.edits[-1][0])

    async def test_six_named_voices_force_fresh_catalog_lookups(self):
        for voice_key, voice_name in (("su", "Su"), ("yan", "Yan"), ("htet", "Htet"),
                                      ("brian", "Brian"), ("adam", "Adam"), ("rachel", "Rachel")):
            with self.subTest(voice_key=voice_key):
                callback = FakeCallback(f"eleven:voice:{voice_key}")
                user_data = {"active_tts_engine": "elevenlabs"}
                with patch.object(
                    bot, "lookup_elevenlabs_voice_id", return_value=(f"account-{voice_key}", 0)
                ) as lookup:
                    await bot.callback_handler(
                        owner_update(callback_query=callback), SimpleNamespace(user_data=user_data)
                    )
                self.assertEqual(user_data["elevenlabs_selected_voice_id"], f"account-{voice_key}")
                lookup.assert_called_once_with(voice_name, force_refresh=True)

    async def test_missing_yan_voice_does_not_swap_to_another_speaker(self):
        callback = FakeCallback("eleven:voice:yan")
        user_data = {
            "active_tts_engine": "elevenlabs",
            "elevenlabs_selected_voice_id": "old-selected-voice-id",
            "elevenlabs_selected_voice_key": "adam",
        }
        bot.ELEVENLABS_VOICE_LOOKUP_CACHE.clear()
        with patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one"]), patch.object(
            bot.requests, "get", return_value=response(200, {"voices": []}, b"")
        ):
            await bot.callback_handler(owner_update(callback_query=callback), SimpleNamespace(user_data=user_data))
        self.assertNotIn("elevenlabs_selected_voice_id", user_data)
        self.assertNotIn("elevenlabs_selected_voice_key", user_data)
        self.assertIn("အခြား speaker သို့ အလိုအလျောက် မပြောင်းပါ", callback.edits[-1][0])

    async def test_custom_voice_lookup_error_never_selects_adam(self):
        callback = FakeCallback("eleven:voice:htet")
        user_data = {"active_tts_engine": "elevenlabs"}
        with patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one"]), patch.object(
            bot, "lookup_elevenlabs_voice_id", side_effect=RuntimeError("catalog unavailable")
        ):
            await bot.callback_handler(owner_update(callback_query=callback), SimpleNamespace(user_data=user_data))
        self.assertNotIn("elevenlabs_selected_voice_id", user_data)
        self.assertIn("အတည်မပြုနိုင်သော အသံဖြင့် synthesis မလုပ်ခဲ့ပါ", callback.edits[-1][0])

    async def test_style_selection_is_per_user_and_shows_selected_controls(self):
        callback = FakeCallback("eleven:style:dark_horror")
        user_data = {"active_tts_engine": "elevenlabs"}
        await bot.callback_handler(owner_update(callback_query=callback), SimpleNamespace(user_data=user_data))
        self.assertEqual(user_data["elevenlabs_style_key"], "dark_horror")
        self.assertIn("[whispers]", callback.edits[-1][0])
        self.assertIn("0.30", callback.edits[-1][0])

    def test_legacy_clone_state_is_removed_but_tts_selections_are_preserved(self):
        user_data = {
            "elevenlabs_pending_audio": True,
            "elevenlabs_pending_name": "Brian",
            "elevenlabs_voice_id": "clone-id",
            "elevenlabs_active_voice_id": "clone-id",
            "elevenlabs_voice_name": "Brian",
            "elevenlabs_named_voices": {"brian": "clone-id"},
            "elevenlabs_selected_voice_key": "brian",
            "elevenlabs_selected_voice_id": "account-voice-id",
            "elevenlabs_style_key": "dark_horror",
        }
        bot.clear_legacy_elevenlabs_clone_state(user_data)
        self.assertEqual(
            user_data,
            {
                "elevenlabs_selected_voice_key": "brian",
                "elevenlabs_selected_voice_id": "account-voice-id",
                "elevenlabs_style_key": "dark_horror",
            },
        )

    def test_voice_lookup_matches_case_insensitive_prefixed_suffixed_names_and_labels(self):
        bot.ELEVENLABS_VOICE_LOOKUP_CACHE.clear()
        catalog = {"voices": [
            {"name": "My Su Alternate", "voice_id": "prefixed-id"},
            {"name": "Yan Narration", "voice_id": "yan-id"},
            {"name": "Local Voice", "labels": {"description": "Htet Burmese narrator"}, "voice_id": "label-id"},
        ]}
        with patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one"]), patch.object(
            bot.requests, "get", return_value=response(200, catalog, b"")
        ) as get:
            self.assertEqual(bot.lookup_elevenlabs_voice_id("su"), ("prefixed-id", 0))
            self.assertEqual(bot.lookup_elevenlabs_voice_id("Yan"), ("yan-id", 0))
            self.assertEqual(bot.lookup_elevenlabs_voice_id("Htet"), ("label-id", 0))
            self.assertEqual(bot.lookup_elevenlabs_voice_id("Su"), ("prefixed-id", 0))
        self.assertEqual(get.call_count, 3)
        self.assertEqual(get.call_args.args[0], "https://api.elevenlabs.io/v1/voices")

    def test_voice_lookup_pages_through_full_catalog(self):
        bot.ELEVENLABS_VOICE_LOOKUP_CACHE.clear()
        with patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one"]), patch.object(
            bot.requests,
            "get",
            side_effect=[
                response(200, {"voices": [{"name": "Unrelated", "voice_id": "other"}], "has_more": True, "next_page_token": "page-2"}, b""),
                response(200, {"voices": [{"name": "Htet Narrator", "voice_id": "htet-id"}], "has_more": False}, b""),
            ],
        ) as get:
            self.assertEqual(bot.lookup_elevenlabs_voice_id("Htet", force_refresh=True), ("htet-id", 0))
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args_list[1].kwargs["params"]["next_page_token"], "page-2")

    def test_preferred_id_match_does_not_switch_to_another_same_name_voice(self):
        catalog = {"voices": [
            {"name": "Su Burmese", "voice_id": "other-su-id"},
            {"name": "My Su Voice", "voice_id": "selected-su-id"},
        ]}
        with patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one"]), patch.object(
            bot.requests, "get", return_value=response(200, catalog, b"")
        ) as get:
            self.assertEqual(
                bot.lookup_elevenlabs_voice_id(
                    "Su", force_refresh=True, preferred_voice_id="selected-su-id"
                ),
                ("selected-su-id", 0),
            )
        get.assert_called_once()
        with patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one"]), patch.object(
            bot.requests,
            "get",
            return_value=response(200, {"voices": [{"name": "Su Burmese", "voice_id": "other-su-id"}]}, b""),
        ):
            self.assertEqual(
                bot.lookup_elevenlabs_voice_id(
                    "Su", force_refresh=True, preferred_voice_id="removed-su-id"
                ),
                (None, 0),
            )

    def test_character_estimate_counts_v4_delivery_tags_sent_to_provider(self):
        self.assertEqual(
            bot.elevenlabs_request_character_count("မင်္ဂလာပါ", "dark_horror"),
            len("[whispers] မင်္ဂလာပါ"),
        )

    def test_combined_mode_tries_v3_then_v2_with_same_voice_id(self):
        voice_id = "locked-burmese-voice-id"
        paid_model_error = bot.ElevenLabsAPIError(
            402,
            "tts",
            error_status="subscription_required",
            message="A paid subscription is required for this model",
        )
        success = response(200, content=b"combined-mode-audio")
        with patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one"]), patch.object(
            bot, "_elevenlabs_request", side_effect=[paid_model_error, (success, 0)]
        ) as request, patch.object(bot, "record_elevenlabs_usage") as record_usage:
            audio, key_index = bot._generate_elevenlabs_audio(
                "မင်္ဂလာပါ", voice_id, "dark_horror", "v3_v2_combined"
            )
        self.assertEqual(audio, b"combined-mode-audio")
        self.assertEqual(key_index, 0)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[0].args[:2], (
            f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}", "tts"
        ))
        self.assertEqual(request.call_args_list[1].args[:2], request.call_args_list[0].args[:2])
        primary_payload = json.loads(request.call_args_list[0].kwargs["data"].decode("utf-8"))
        fallback_payload = json.loads(request.call_args_list[1].kwargs["data"].decode("utf-8"))
        self.assertEqual(primary_payload["model_id"], "eleven_v3")
        self.assertEqual(fallback_payload["model_id"], "eleven_multilingual_v2")
        self.assertEqual(primary_payload["text"], "[whispers] မင်္ဂလာပါ")
        self.assertEqual(fallback_payload["text"], "မင်္ဂလာပါ")
        record_usage.assert_called_once()

    def test_unavailable_selected_model_falls_back_to_multilingual_v2(self):
        unavailable = bot.ElevenLabsAPIError(
            404,
            "tts",
            error_status="model_unavailable",
            message="The selected model is unavailable",
        )
        with patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one"]), patch.object(
            bot, "_elevenlabs_request", side_effect=[unavailable, (response(200, content=b"audio"), 0)]
        ) as request, patch.object(bot, "record_elevenlabs_usage"):
            bot._generate_elevenlabs_audio("ဟယ်လို", "selected-voice-id", model_key="v4")
        self.assertEqual(request.call_count, 2)
        self.assertIn("selected-voice-id", request.call_args_list[0].args[0])
        self.assertEqual(request.call_args_list[0].args[0], request.call_args_list[1].args[0])
        self.assertEqual(
            json.loads(request.call_args_list[1].kwargs["data"].decode("utf-8"))["model_id"],
            "eleven_multilingual_v2",
        )

    def test_quota_invalid_key_and_generic_errors_do_not_trigger_model_fallback(self):
        errors = (
            bot.ElevenLabsAPIError(401, "tts", error_status="quota_exceeded"),
            bot.ElevenLabsAPIError(401, "tts", error_status="invalid_api_key"),
            bot.ElevenLabsAPIError(402, "tts", error_status="insufficient_credits"),
            bot.ElevenLabsAPIError(500, "tts", error_status="server_error", message="Internal error"),
        )
        for error in errors:
            with self.subTest(error=error.error_status), patch.object(
                bot, "ELEVENLABS_API_KEYS", ["key-one"]
            ), patch.object(bot, "_elevenlabs_request", side_effect=error) as request:
                with self.assertRaises(bot.ElevenLabsAPIError):
                    bot._generate_elevenlabs_audio("ဟယ်လို", "same-voice-id", model_key="v4")
                request.assert_called_once()

    async def test_elevenlabs_audio_input_directs_users_to_fish_audio(self):
        message = FakeMessage()
        context = SimpleNamespace(user_data={"active_tts_engine": "elevenlabs"})
        await bot.clone_audio_handler(owner_update(message), context)
        self.assertIn("accepts text only", message.replies[0][0])
        self.assertIn("Fish Audio", message.replies[0][0])

    async def test_elevenlabs_text_sends_mp3_and_usage_breakdown(self):
        message = FakeMessage("မင်္ဂလာပါ")
        user_data = {
            "active_tts_engine": "elevenlabs",
            "elevenlabs_selected_voice_id": "voice-abc",
            "elevenlabs_selected_voice_key": "brian",
            "elevenlabs_style_key": "dark_horror",
            "elevenlabs_model_key": "v3_v2_combined",
        }
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "speech.mp3"
            output.write_bytes(b"mp3 bytes")

            def create_voice_note(audio_path):
                voice_note = audio_path.with_suffix(".ogg")
                voice_note.write_bytes(b"ogg bytes")
                return voice_note

            with patch.object(bot, "compile_elevenlabs_to_mp3", return_value=(output, 0)) as compile_audio, patch.object(
                bot, "convert_to_voice_note", side_effect=create_voice_note
            ), patch.object(
                bot, "elevenlabs_usage_report", return_value="LOCAL USAGE REPORT"
            ), patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one"]), patch.object(
                bot, "lookup_elevenlabs_voice_id", return_value=("account-brian-id", 0)
            ):
                await bot.handle_text(owner_update(message), SimpleNamespace(user_data=user_data))
        self.assertEqual(compile_audio.call_args.args[1], "account-brian-id")
        self.assertEqual(compile_audio.call_args.args[3], "dark_horror")
        self.assertEqual(compile_audio.call_args.args[4], "v3_v2_combined")
        self.assertEqual(message.document_payload, b"mp3 bytes")
        self.assertEqual(message.voice_payload, b"ogg bytes")
        self.assertEqual(message.document_filename, "elevenlabs-voiceover.mp3")
        self.assertIn("LOCAL USAGE REPORT", message.document_caption)
        self.assertIn("LOCAL USAGE REPORT", message.voice_caption)
        self.assertIn("Brian", message.document_caption)
        self.assertIn("Dark & Horror", message.document_caption)
        self.assertIn("Requested model:", message.document_caption)
        self.assertIn("V2 + V3 Combined Mode", message.document_caption)
        self.assertIn("V2 + V3 Combined Mode", message.replies[0][0])
        self.assertIn("LOCAL USAGE REPORT", message.status.edits[-1])
        self.assertIn("100%", message.status.edits[-1])

    async def test_custom_voice_is_revalidated_before_synthesis_and_uses_fresh_id(self):
        message = FakeMessage("မင်္ဂလာပါ")
        user_data = {
            "active_tts_engine": "elevenlabs",
            "elevenlabs_selected_voice_id": "stale-voice-id",
            "elevenlabs_selected_voice_key": "su",
        }
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "speech.mp3"
            output.write_bytes(b"mp3 bytes")
            with patch.object(bot, "lookup_elevenlabs_voice_id", return_value=("fresh-su-id", 0)) as lookup, patch.object(
                bot, "compile_elevenlabs_to_mp3", return_value=(output, 0)
            ) as compile_audio, patch.object(
                bot, "convert_to_voice_note", side_effect=OSError("skip voice note")
            ), patch.object(
                bot, "elevenlabs_usage_report", return_value="LOCAL USAGE REPORT"
            ), patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one"]):
                await bot.handle_elevenlabs_text(
                    owner_update(message), SimpleNamespace(user_data=user_data), message.text
                )
        lookup.assert_called_once_with(
            "Su", force_refresh=True, preferred_voice_id="stale-voice-id"
        )
        self.assertEqual(user_data["elevenlabs_selected_voice_id"], "fresh-su-id")
        self.assertEqual(compile_audio.call_args.args[1], "fresh-su-id")
        self.assertEqual(compile_audio.call_args.args[4], bot.DEFAULT_ELEVENLABS_MODEL_KEY)

    async def test_missing_voices_read_permission_uses_existing_explicit_voice_id_for_direct_tts(self):
        message = FakeMessage("မင်္ဂလာပါ")
        selected_id = "exact-su-voice-id"
        user_data = {
            "active_tts_engine": "elevenlabs",
            "elevenlabs_selected_voice_id": selected_id,
            "elevenlabs_selected_voice_key": "su",
        }
        catalog_permission_error = bot.ElevenLabsAPIError(
            401,
            "voice catalog",
            error_code="missing_permissions",
            error_status="missing_permissions",
            message="voices_read permission disabled",
        )
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "speech.mp3"
            output.write_bytes(b"direct-tts-mp3")
            with patch.object(
                bot, "lookup_elevenlabs_voice_id", side_effect=catalog_permission_error
            ) as lookup, patch.object(
                bot, "compile_elevenlabs_to_mp3", return_value=(output, 0)
            ) as compile_audio, patch.object(
                bot, "convert_to_voice_note", side_effect=OSError("skip voice note")
            ), patch.object(
                bot, "elevenlabs_usage_report", return_value="LOCAL USAGE REPORT"
            ), patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one"]):
                await bot.handle_elevenlabs_text(
                    owner_update(message), SimpleNamespace(user_data=user_data), message.text
                )
        lookup.assert_called_once_with("Su", force_refresh=True, preferred_voice_id=selected_id)
        self.assertEqual(compile_audio.call_args.args[1], selected_id)
        self.assertEqual(user_data["elevenlabs_selected_voice_id"], selected_id)
        self.assertEqual(user_data["elevenlabs_selected_voice_key"], "su")
        self.assertEqual(message.document_payload, b"direct-tts-mp3")

    async def test_voice_selection_retains_same_speaker_id_when_catalog_permission_is_missing(self):
        callback = FakeCallback("eleven:voice:su")
        selected_id = "previous-su-id"
        user_data = {
            "active_tts_engine": "elevenlabs",
            "elevenlabs_selected_voice_id": selected_id,
            "elevenlabs_selected_voice_key": "su",
        }
        permission_error = bot.ElevenLabsAPIError(
            401,
            "voice catalog",
            error_code="missing_permissions",
            error_status="missing_permissions",
        )
        with patch.object(bot, "lookup_elevenlabs_voice_id", side_effect=permission_error):
            await bot.callback_handler(
                owner_update(callback_query=callback), SimpleNamespace(user_data=user_data)
            )
        self.assertEqual(user_data["elevenlabs_selected_voice_id"], selected_id)
        self.assertEqual(user_data["elevenlabs_selected_voice_key"], "su")
        self.assertIn("previously selected voice ID", callback.edits[-1][0])

    async def test_all_six_named_voices_are_revalidated_and_locked_during_synthesis(self):
        names = ("Su", "Yan", "Htet", "Brian", "Adam", "Rachel")
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "speech.mp3"
            with patch.object(
                bot,
                "lookup_elevenlabs_voice_id",
                side_effect=lambda name, **kwargs: (f"fresh-{name.casefold()}-id", 0),
            ) as lookup, patch.object(
                bot, "compile_elevenlabs_to_mp3", return_value=(output, 0)
            ) as compile_audio, patch.object(
                bot, "convert_to_voice_note", side_effect=OSError("skip voice note")
            ), patch.object(
                bot, "elevenlabs_usage_report", return_value="LOCAL USAGE REPORT"
            ), patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one"]):
                for voice_name in names:
                    output.parent.mkdir(parents=True, exist_ok=True)
                    output.write_bytes(b"mp3 bytes")
                    voice_key = voice_name.casefold()
                    selected_id = f"selected-{voice_key}-id"
                    user_data = {
                        "active_tts_engine": "elevenlabs",
                        "elevenlabs_selected_voice_id": selected_id,
                        "elevenlabs_selected_voice_key": voice_key,
                    }
                    message = FakeMessage("မင်္ဂလာပါ")
                    await bot.handle_elevenlabs_text(
                        owner_update(message), SimpleNamespace(user_data=user_data), message.text
                    )
                    self.assertEqual(
                        user_data["elevenlabs_selected_voice_id"], f"fresh-{voice_key}-id"
                    )
                    self.assertEqual(compile_audio.call_args.args[1], f"fresh-{voice_key}-id")

        self.assertEqual(lookup.call_count, len(names))
        self.assertEqual(
            [call.args[0] for call in lookup.call_args_list], list(names)
        )
        self.assertTrue(
            all(call.kwargs["preferred_voice_id"].startswith("selected-") for call in lookup.call_args_list)
        )

    async def test_missing_custom_voice_during_synthesis_clears_selection_without_audio(self):
        message = FakeMessage("မင်္ဂလာပါ")
        user_data = {
            "active_tts_engine": "elevenlabs",
            "elevenlabs_selected_voice_id": "stale-voice-id",
            "elevenlabs_selected_voice_key": "yan",
        }
        with patch.object(bot, "lookup_elevenlabs_voice_id", return_value=(None, 0)), patch.object(
            bot, "compile_elevenlabs_to_mp3"
        ) as compile_audio, patch.object(bot, "ELEVENLABS_API_KEYS", ["key-one"]):
            await bot.handle_elevenlabs_text(
                owner_update(message), SimpleNamespace(user_data=user_data), message.text
            )
        compile_audio.assert_not_called()
        self.assertNotIn("elevenlabs_selected_voice_id", user_data)
        self.assertIn("Yan ကို သင့် ElevenLabs Voice Library/account ထဲတွင် မတွေ့တော့ပါ", message.replies[0][0])

    async def test_elevenlabs_text_without_locked_voice_is_not_synthesized_as_adam(self):
        message = FakeMessage("မင်္ဂလာပါ")
        user_data = {"active_tts_engine": "elevenlabs"}
        with patch.object(bot, "compile_elevenlabs_to_mp3") as compile_audio, patch.object(
            bot, "ELEVENLABS_API_KEYS", ["key-one"]
        ):
            await bot.handle_elevenlabs_text(
                owner_update(message), SimpleNamespace(user_data=user_data), message.text
            )
        compile_audio.assert_not_called()
        self.assertIn("အခြား speaker သို့ အလိုအလျောက် မပြောင်းပါ", message.replies[0][0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
