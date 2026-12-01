import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("GEMINI_API_KEY", "dummy-test-key")
os.environ.setdefault("ALLOWED_TELEGRAM_USER_IDS", "7589831382")

import bot


class RouteTests(unittest.IsolatedAsyncioTestCase):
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
