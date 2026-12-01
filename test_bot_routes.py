import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("GEMINI_API_KEY", "dummy-test-key")
os.environ.setdefault("ALLOWED_TELEGRAM_USER_IDS", "7589831382")

import bot


class RouteTests(unittest.IsolatedAsyncioTestCase):
    def test_voice_menu_has_two_categories_and_eight_or_fewer_voice_buttons_per_page(self):
        categories = bot.voice_category_keyboard().inline_keyboard
        self.assertEqual(categories[0][0].callback_data, "voicecat:female")
        self.assertEqual(categories[1][0].callback_data, "voicecat:male")
        self.assertEqual(
            {name for name, _ in bot.VOICE_CATALOG},
            set(bot.LIVE_VOICES),
        )
        for category in ("female", "male"):
            for page in (0, 1):
                keyboard = bot.voice_page_keyboard(category, page).inline_keyboard
                voice_buttons = [
                    button for row in keyboard
                    for button in row
                    if button.callback_data.startswith("voicepick:")
                ]
                self.assertLessEqual(len(voice_buttons), bot.VOICE_PAGE_SIZE)
                self.assertTrue(all(button.callback_data.startswith(f"voicepick:{category}:") for button in voice_buttons))

    async def test_movie_style_selection_persists_exact_live_instruction_and_activates_live(self):
        expected = {
            "street": "Read the following text in a natural, casual, local Burmese conversational tone and storytelling style.",
            "suspense": "Read the following text with intense suspense, dramatic pauses, and a thrilling voice accent suitable for movie recaps.",
            "nostalgic": "Read the following text with a soft, emotional, gentle, and nostalgic tone.",
            "horror": "Read the following text with a restrained, ominous, dark, and unsettling voice, using deliberate pauses.",
            "trailer": "Read the following text with a deep, authoritative, energetic, and grand cinematic narration style.",
        }
        for style, instruction in expected.items():
            query = SimpleNamespace(
                data=f"style:{style}",
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            update = SimpleNamespace(
                callback_query=query,
                effective_user=SimpleNamespace(id=7589831382),
            )
            context = SimpleNamespace(user_data={})
            await bot.callback_handler(update, context)
            self.assertEqual(context.user_data["gemini_style_key"], style)
            self.assertEqual(context.user_data["gemini_live_system_instruction"], instruction)
            self.assertEqual(context.user_data["engine"], "live")
            self.assertIn("no prefix", query.edit_message_text.await_args.args[0])

    def test_live_system_instruction_contains_persisted_style_and_raw_reading_rule(self):
        user_data = {
            "gemini_style_key": "street",
            "gemini_live_system_instruction": bot.STYLE_LIVE_INSTRUCTIONS["street"],
        }
        instruction = bot.live_system_instruction(user_data)
        self.assertIn(bot.STYLE_LIVE_INSTRUCTIONS["street"], instruction)
        self.assertIn("speak that text faithfully without adding an introduction", instruction)

    async def test_confirmed_voice_is_saved_for_live_and_tts(self):
        query = SimpleNamespace(data="confirm:voice:0", answer=AsyncMock(), edit_message_text=AsyncMock())
        update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=7589831382))
        context = SimpleNamespace(user_data={"pending_voice_index": 0})
        await bot.callback_handler(update, context)
        self.assertEqual(context.user_data["gemini_voice"], "Zephyr")
        self.assertEqual(context.user_data["live_voice"], "Zephyr")
        self.assertEqual(bot.selected_voice(context.user_data), "Zephyr")

    def make_update(self, text):
        message = SimpleNamespace(text=text, reply_text=AsyncMock())
        return SimpleNamespace(
            message=message,
            effective_user=SimpleNamespace(id=7589831382),
        )

    async def test_fresh_user_defaults_to_text_chat(self):
        update = self.make_update("What is happening?")
        context = SimpleNamespace(user_data={})
        with patch.object(bot, "handle_text_chat", new_callable=AsyncMock) as text_handler, \
             patch.object(bot, "handle_live_text", new_callable=AsyncMock) as live_handler:
            await bot.handle_text(update, context)
        self.assertEqual(context.user_data["engine"], "text")
        text_handler.assert_awaited_once_with(update, context, "What is happening?")
        live_handler.assert_not_awaited()

    async def test_live_engine_routes_to_live_handler_per_user(self):
        update = self.make_update("Tell me a story")
        context = SimpleNamespace(user_data={"engine": "live", "live_voice": "Fenrir"})
        with patch.object(bot, "handle_text_chat", new_callable=AsyncMock) as text_handler, \
             patch.object(bot, "handle_live_text", new_callable=AsyncMock) as live_handler:
            await bot.handle_text(update, context)
        live_handler.assert_awaited_once_with(update, context, "Tell me a story")
        text_handler.assert_not_awaited()

    async def test_pending_system_instruction_is_saved_not_synthesized(self):
        update = self.make_update("Speak like a calm Burmese narrator")
        context = SimpleNamespace(user_data={"engine": "live", "awaiting_live_prompt": True})
        with patch.object(bot, "handle_live_text", new_callable=AsyncMock) as live_handler:
            await bot.handle_text(update, context)
        self.assertEqual(context.user_data["live_instructions"], "Speak like a calm Burmese narrator")
        self.assertNotIn("awaiting_live_prompt", context.user_data)
        live_handler.assert_not_awaited()
        update.message.reply_text.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
