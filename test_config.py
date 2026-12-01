import os

from dotenv import load_dotenv

load_dotenv(dotenv_path=".env")

required = ["TELEGRAM_BOT_TOKEN", "ALLOWED_TELEGRAM_USER_IDS"]
missing = [name for name in required if not os.getenv(name)]
if not (os.getenv("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEYS")):
    missing.append("GEMINI_API_KEY or GEMINI_API_KEYS")
if missing:
    raise SystemExit("Missing environment variables: " + ", ".join(missing))

configured_ids = [value.strip() for value in os.environ["ALLOWED_TELEGRAM_USER_IDS"].split(",")]
if not configured_ids or any(not value.isdigit() or int(value) <= 0 for value in configured_ids):
    raise SystemExit("ALLOWED_TELEGRAM_USER_IDS must contain positive numeric IDs separated by commas")

import bot  # noqa: E402

assert len(bot.VOICE_CATALOG) == 30
assert {"Aoede", "Charon", "Fenrir", "Kore", "Puck", "Despina", "Iapetus", "Rasalgethi", "Sadachbia", "Sulafat", "Zephyr"} <= bot.VOICE_NAMES
assert set(bot.SPEEDS) == {"very_slow", "normal", "fast", "very_fast"}
assert bot.SPEED_LABELS == {
    "very_slow": "0.75x Very Slow",
    "normal": "1.0x Normal",
    "fast": "1.25x Fast",
    "very_fast": "1.5x Very Fast",
}
assert bot.ALLOWED_TELEGRAM_USER_IDS
assert bot.GEMINI_LIVE_MODEL == "gemini-3.8-live"
assert bot.GEMINI_TEXT_MODEL == "gemini-3.8-flash"
assert len(bot.LIVE_VOICES) == 30
assert set(bot.LIVE_VOICES) == bot.VOICE_NAMES
assert len([name for name, gender in bot.VOICE_CATALOG if gender == "Female"]) == 14
assert len([name for name, gender in bot.VOICE_CATALOG if gender == "Male"]) == 16
assert set(bot.VOICE_TONES) == bot.VOICE_NAMES
assert bot.engine_keyboard({"engine": "text"}).inline_keyboard[0][0].callback_data == "engine:text"
assert bot.live_voice_keyboard({"live_voice": "Kore"}).inline_keyboard[0][1].callback_data == "livevoice:Kore"
with open("Dockerfile", encoding="utf-8") as dockerfile:
    assert "COPY gemini_live.py ." in dockerfile.read()
app = bot.build_application()
assert app is not None
print("Gemini text/Live/TTS configuration and application construction passed; no network calls were made.")
