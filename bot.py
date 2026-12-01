import base64
import asyncio
import json
import logging
import os
import re
import subprocess
import shutil
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests
from gemini_live import (
    LIVE_MODEL,
    LIVE_VOICES,
    GeminiLiveError,
    GeminiTextError,
    generate_live_response,
    generate_text_reply,
    parse_api_keys,
    pcm_to_wav_bytes,
)
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("telegram-gemini-tts-bot")
logging.getLogger("httpx").setLevel(logging.WARNING)

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
GEMINI_API_KEYS = parse_api_keys(os.getenv("GEMINI_API_KEYS"), os.getenv("GEMINI_API_KEY"))
if not GEMINI_API_KEYS:
    raise ValueError("Configure GEMINI_API_KEY or GEMINI_API_KEYS")
GEMINI_API_KEY = GEMINI_API_KEYS[0]
_allowed_ids = os.getenv("ALLOWED_TELEGRAM_USER_IDS", os.getenv("TELEGRAM_USER_ID", ""))
ALLOWED_TELEGRAM_USER_IDS = {
    int(value.strip()) for value in _allowed_ids.split(",") if value.strip().isdigit()
}
if not ALLOWED_TELEGRAM_USER_IDS:
    raise ValueError("Configure at least one Telegram user ID")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash-tts")
GEMINI_FALLBACK_MODEL = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash-lite-tts")
GEMINI_TEXT_MODEL = os.getenv("GEMINI_TEXT_MODEL", "gemini-3.8-flash")
GEMINI_TEXT_FALLBACK_MODEL = os.getenv("GEMINI_TEXT_FALLBACK_MODEL", "")
GEMINI_LIVE_MODEL = LIVE_MODEL
LIVE_RESPONSE_TIMEOUT_SECONDS = max(15, int(os.getenv("LIVE_RESPONSE_TIMEOUT_SECONDS", "90")))
GEMINI_MAX_KEY_ATTEMPTS = max(1, int(os.getenv("GEMINI_MAX_KEY_ATTEMPTS", "5")))
MAX_TEXT_LENGTH = int(os.getenv("MAX_TEXT_LENGTH", "4000"))
TTS_INTER_SEGMENT_DELAY_SECONDS = float(os.getenv("TTS_INTER_SEGMENT_DELAY_SECONDS", "1.0"))
TTS_FALLBACK_RETRIES = max(1, int(os.getenv("TTS_FALLBACK_RETRIES", "2")))
TTS_RETRY_BACKOFF_SECONDS = float(os.getenv("TTS_RETRY_BACKOFF_SECONDS", "2.0"))
PORT = int(os.getenv("PORT", "10000"))
GEMINI_INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
_gemini_key_cursor = 0
_gemini_key_lock = threading.Lock()
LIVE_DEFAULT_INSTRUCTIONS = (
    "You are a helpful Burmese voice assistant. Answer questions naturally and concisely in Burmese unless the user uses another language. "
    "If the user gives text to read or narrate, speak that text faithfully without adding an introduction. "
    "Always answer using speech."
)

# Official Gemini prebuilt TTS catalog: 30 documented voices.
# The catalog is intentionally included locally so /setvoice works without a catalog API call.
VOICE_CATALOG = [
    ("Zephyr", "Female"), ("Kore", "Female"), ("Leda", "Female"),
    ("Aoede", "Female"), ("Callirrhoe", "Female"), ("Autonoe", "Female"),
    ("Despina", "Female"), ("Erinome", "Female"), ("Laomedeia", "Female"),
    ("Achernar", "Female"), ("Gacrux", "Female"), ("Pulcherrima", "Female"),
    ("Vindemiatrix", "Female"), ("Sulafat", "Female"),
    ("Puck", "Male"), ("Charon", "Male"), ("Fenrir", "Male"),
    ("Orus", "Male"), ("Enceladus", "Male"), ("Iapetus", "Male"),
    ("Umbriel", "Male"), ("Algieba", "Male"), ("Algenib", "Male"),
    ("Rasalgethi", "Male"), ("Alnilam", "Male"), ("Schedar", "Male"),
    ("Achird", "Male"), ("Zubenelgenubi", "Male"), ("Sadachbia", "Male"),
    ("Sadaltager", "Male"),
]
VOICE_NAMES = {name for name, _ in VOICE_CATALOG}
VOICE_TONES = {
    "Zephyr": "Bright / Clear", "Kore": "Firm / Strong", "Leda": "Youthful / Energetic",
    "Aoede": "Breezy / Relaxed", "Callirrhoe": "Easy-going / Friendly", "Autonoe": "Bright / Cheerful",
    "Despina": "Smooth / Gentle", "Erinome": "Clear / Articulate", "Laomedeia": "Upbeat / Positive",
    "Achernar": "Soft / Warm", "Gacrux": "Mature / Steady", "Pulcherrima": "Forward / Enterprising",
    "Vindemiatrix": "Gentle / Delicate", "Sulafat": "Warm / Approachable", "Puck": "Upbeat / Lively",
    "Charon": "Calm / Informative / Professional", "Fenrir": "Excitable / Energetic", "Orus": "Firm / Lower",
    "Enceladus": "Soft / Breathy", "Iapetus": "Clear / Deep", "Umbriel": "Easy-going / Relaxed",
    "Algieba": "Smooth / Flowing", "Algenib": "Gravelly / Textured", "Rasalgethi": "Informative Narrator",
    "Alnilam": "Confident / Firm", "Schedar": "Even / Steady", "Achird": "Friendly / Kind",
    "Zubenelgenubi": "Casual / Relaxed", "Sadachbia": "Lively / Vivid", "Sadaltager": "Knowledgeable / Deep",
}
VOICE_CATEGORIES = {"female": "Female", "male": "Male"}
VOICE_PAGE_SIZE = 8
DEFAULT_VOICE = os.getenv("DEFAULT_VOICE", "Kore")
if DEFAULT_VOICE not in VOICE_NAMES:
    DEFAULT_VOICE = "Kore"

SPEEDS = {
    "very_slow": "very slow, deliberate pace",
    "normal": "natural conversational pace",
    "fast": "brisk, energetic pace",
    "very_fast": "very fast, energetic pace",
}
SPEED_LABELS = {
    "very_slow": "0.75x Very Slow",
    "normal": "1.0x Normal",
    "fast": "1.25x Fast",
    "very_fast": "1.5x Very Fast",
}
STYLE_CATALOG = [
    ("suspense", "Suspense & Thriller", "Speak like a tense Burmese movie narrator building suspense and anticipation."),
    ("dramatic", "Dramatic & Emotional", "Speak like a dramatic Burmese movie narrator with deep emotion and expressive feeling."),
    ("recap", "Fast-Paced Recap", "Speak like a fast, clear Burmese movie recap narrator with energetic pacing."),
    ("action", "Action & Energetic", "Speak like an action movie narrator in Burmese: powerful, urgent, and energetic."),
    ("funny", "Funny & Conversational", "Speak like a funny, friendly Burmese storyteller having a lively conversation."),
    ("horror", "Dark & Horror", "Speak like a dark Burmese horror narrator: eerie, low, tense, and unsettling."),
    ("street", "Local Burmese Street-Talk", "Speak naturally like a local Burmese storyteller using relaxed, authentic street-talk."),
    ("trailer", "Epic & Cinematic Trailer", "Speak like an epic Burmese movie trailer narrator with grand cinematic intensity."),
    ("nostalgic", "Soft & Sad / Nostalgic", "Speak softly like a sad, nostalgic Burmese movie narrator with tender emotion."),
    ("satirical", "Satirical & Sarcastic", "Speak like a witty Burmese narrator using playful satire and dry sarcasm."),
]
STYLE_NAMES = {key: label for key, label, _ in STYLE_CATALOG}
STYLE_PROMPTS = {key: prompt for key, _, prompt in STYLE_CATALOG}
STYLE_LIVE_INSTRUCTIONS = {
    "suspense": "Read the following text with intense suspense, dramatic pauses, and a thrilling voice accent suitable for movie recaps.",
    "dramatic": "Read the following text with expressive dramatic emotion, measured pacing, and emphasis on important story moments.",
    "recap": "Read the following text briskly and clearly in an energetic movie-recap storytelling style.",
    "action": "Read the following text with energetic, forceful delivery and dynamic emphasis suitable for action scenes.",
    "funny": "Read the following text in a light, playful, natural conversational style with comic timing.",
    "horror": "Read the following text with a restrained, ominous, dark, and unsettling voice, using deliberate pauses.",
    "street": "Read the following text in a natural, casual, local Burmese conversational tone and storytelling style.",
    "trailer": "Read the following text with a deep, authoritative, energetic, and grand cinematic narration style.",
    "nostalgic": "Read the following text with a soft, emotional, gentle, and nostalgic tone.",
    "satirical": "Read the following text with dry, satirical delivery and subtle sarcastic emphasis.",
}
VOICE_MODES = {
    "single": "👤 Single Speaker",
    "multi": "👥 Multi-Speaker",
}
VOICE_MODE_DESCRIPTIONS = {
    "single": "အသံတစ်သံတည်းဖြင့် စာသားတစ်ခုလုံးကို Narrator အဖြစ် ဖတ်ပေးမည်။",
    "multi": "Speaker/Narrator/Character အလိုက် အလိုအလျောက်ခွဲပြီး အသံများပြောင်းကာ ဇာတ်ညွှန်းတစ်ခုလုံးကို MP3 တစ်ဖိုင်အဖြစ် ပေါင်းပေးမည်။",
}
STYLE_DESCRIPTIONS = {
    "suspense": "💡 သင့်တော်သည့် ဇာတ်လမ်း: သဲထိတ်ရင်ဖို၊ စုံထောက်၊ မှုခင်းဇာတ်လမ်းများ။\n🎙️ အလိုက်ဖက်ဆုံး အသံ: Puck သို့မဟုတ် Charon",
    "dramatic": "💡 သင့်တော်သည့် ဇာတ်လမ်း: အချစ်၊ မိသားစု၊ ဘဝဇာတ်ကြောင်း ဒရာမာများ။\n🎙️ အလိုက်ဖက်ဆုံး အသံ: Kore သို့မဟုတ် Leda",
    "recap": "💡 သင့်တော်သည့် ဇာတ်လမ်း: Shorts, TikTok, Facebook Reels, 5 Min Recaps\n🎙️ အလိုက်ဖက်ဆုံး အသံ: Achird သို့မဟုတ် Fenrir",
    "action": "💡 သင့်တော်သည့် ဇာတ်လမ်း: အက်ရှင်၊ သိုင်းဇာတ်လမ်း၊ စူပါဟီးရိုးများ။\n🎙️ အလိုက်ဖက်ဆုံး အသံ: Fenrir သို့မဟုတ် Orion",
    "funny": "💡 သင့်တော်သည့် ဇာတ်လမ်း: ဟာသ၊ အန်နီမေးရှင်း ကာတွန်း၊ ပေါ့ပေါ့ပါးပါး ဇာတ်လမ်းများ။\n🎙️ အလိုက်ဖက်ဆုံး အသံ: Puck သို့မဟုတ် Achird",
    "horror": "💡 သင့်တော်သည့် ဇာတ်လမ်း: သရဲကား၊ စိတ္တဇ လူသတ်သမား၊ ခြောက်ခြားဖွယ် ဇာတ်လမ်းများ။\n🎙️ အလိုက်ဖက်ဆုံး အသံ: Charon",
    "street": "💡 သင့်တော်သည့် ဇာတ်လမ်း: TikTok/Facebook Short Video၊ လူငယ်ကြိုက် ဇာတ်လမ်းများ။\n🎙️ အလိုက်ဖက်ဆုံး အသံ: Achird သို့မဟုတ် Puck",
    "trailer": "💡 သင့်တော်သည့် ဇာတ်လမ်း: ရုပ်ရှင် ကြော်ငြာအသံ၊ Sci-Fi၊ သမိုင်းဝင် ကာတွန်း/ရုပ်ရှင်များ။\n🎙️ အလိုက်ဖက်ဆုံး အသံ: Orion သို့မဟုတ် Charon",
    "nostalgic": "💡 သင့်တော်သည့် ဇာတ်လမ်း: ဝမ်းနည်းဖွယ် အချစ်၊ မိသားစု ဒရာမာများ။\n🎙️ အလိုက်ဖက်ဆုံး အသံ: Leda သို့မဟုတ် Kore",
    "satirical": "💡 သင့်တော်သည့် ဇာတ်လမ်း: Movie Mistakes Review၊ စောင်းမြောင်း ရယ်စရာ ဇာတ်လမ်းများ။\n🎙️ အလိုက်ဖက်ဆုံး အသံ: Puck သို့မဟုတ် Achird",
}
VOICE_DESCRIPTIONS = {
    "Kore": "💡 အချစ်၊ မိသားစု၊ ဒရာမာနှင့် ဝမ်းနည်းဖွယ် ဇာတ်လမ်းများအတွက် အထူးကောင်းမွန်သည်။",
    "Leda": "💡 အေးဆေးညင်သာသော ဇာတ်လမ်းများ၊ ပုံပြင်များနှင့် အလွမ်းကားများအတွက် သင့်တော်သည်။",
    "Puck": "💡 စုံထောက်၊ သဲထိတ်ရင်ဖို၊ ဟာသနှင့် ပေါ့ပေါ့ပါးပါး Movie Review များအတွက် အထူးကောင်းမွန်သည်။",
    "Charon": "💡 သရဲကား၊ စိတ္တဇ လူသတ်သမားနှင့် Horror ဇာတ်လမ်းများအတွက် အနက်သံ အကောင်းဆုံးဖြစ်သည်။",
    "Fenrir": "💡 အက်ရှင်၊ TikTok Shorts နှင့် မြန်မြန်ဆန်ဆန် ဇာတ်လမ်းပြောပြရန် သင့်တော်သည်။",
    "Achird": "💡 အက်ရှင်၊ TikTok Shorts နှင့် မြန်မြန်ဆန်ဆန် ဇာတ်လမ်းပြောပြရန် သင့်တော်သည်။",
    "Orion": "💡 Superhero ကားများနှင့် ရုပ်ရှင် ကြော်ငြာအသံ (Trailer Style) အတွက် အသံဩဇာ အပြည့်ပါသည်။",
}
FEMALE_VOICE_FALLBACK = "💡 အချစ်၊ မိသားစု၊ ဒရာမာ၊ ပုံပြင်များနှင့် အေးဆေးညင်သာသော ဇာတ်လမ်းများအတွက် သင့်တော်ပါသည်။"
MALE_VOICE_FALLBACK = "💡 အက်ရှင်၊ သဲထိတ်ရင်ဖို၊ စုံထောက်၊ TikTok/Reels Shorts နှင့် Movie Recaps များအတွက် သင့်တော်ပါသည်။"
current_voice = DEFAULT_VOICE
current_speed = os.getenv("DEFAULT_SPEED", "normal")
if current_speed not in SPEEDS:
    current_speed = "normal"
current_style = os.getenv("DEFAULT_STYLE", "trailer")
if current_style not in STYLE_NAMES:
    current_style = "trailer"
current_voice_mode = os.getenv("VOICE_MODE", "multi")
if current_voice_mode not in VOICE_MODES:
    current_voice_mode = "multi"


def is_owner(update: Update) -> bool:
    return bool(update.effective_user and update.effective_user.id in ALLOWED_TELEGRAM_USER_IDS)


async def reject_unauthorized(update: Update) -> None:
    if update.message:
        await update.message.reply_text("Sorry, this bot is private and only available to authorized users.")


def selected_voice(user_data: dict | None = None) -> str:
    value = (user_data or {}).get("gemini_voice") or (user_data or {}).get("live_voice") or current_voice
    return value if value in VOICE_NAMES else current_voice


def voices_in_category(category: str) -> list[tuple[int, str, str]]:
    gender = VOICE_CATEGORIES[category]
    return [(index, name, voice_gender) for index, (name, voice_gender) in enumerate(VOICE_CATALOG) if voice_gender == gender]


def voice_category_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("👩 Female Voices (အမျိုးသမီး အသံများ)", callback_data="voicecat:female")],
        [InlineKeyboardButton("👨 Male Voices (အမျိုးသား အသံများ)", callback_data="voicecat:male")],
        [InlineKeyboardButton("↩ Back to main menu", callback_data="menu:home")],
    ])


def voice_page_keyboard(
    category: str, page: int = 0, pending_index: int | None = None, user_data: dict | None = None
) -> InlineKeyboardMarkup:
    if category not in VOICE_CATEGORIES:
        return voice_category_keyboard()
    catalog = voices_in_category(category)
    page_count = max(1, (len(catalog) + VOICE_PAGE_SIZE - 1) // VOICE_PAGE_SIZE)
    page = max(0, min(page, page_count - 1))
    selected = selected_voice(user_data)
    buttons = []
    for absolute_index, name, gender in catalog[page * VOICE_PAGE_SIZE:(page + 1) * VOICE_PAGE_SIZE]:
        marker = "⏳ " if pending_index == absolute_index else "✓ " if name == selected else ""
        buttons.append(InlineKeyboardButton(f"{marker}{name}\n{VOICE_TONES[name]}", callback_data=f"voicepick:{category}:{absolute_index}"))
    rows = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"voicepage:{category}:{page - 1}"))
    if page + 1 < page_count:
        navigation.append(InlineKeyboardButton("Next ➡️", callback_data=f"voicepage:{category}:{page + 1}"))
    if navigation:
        rows.append(navigation)
    if pending_index is not None:
        rows.append([InlineKeyboardButton("✅ Confirm", callback_data=f"confirm:voice:{pending_index}")])
    rows.append([InlineKeyboardButton("↩ Voice Categories", callback_data="menu:voice")])
    rows.append([InlineKeyboardButton("↩ Back to main menu", callback_data="menu:home")])
    return InlineKeyboardMarkup(rows)


def voice_keyboard(user_data: dict | None = None) -> InlineKeyboardMarkup:
    """Compatibility entry point: /start → Select Voice opens categories."""
    return voice_category_keyboard()


def voice_description(name: str, gender: str) -> str:
    tone = VOICE_TONES.get(name, "")
    if name in VOICE_DESCRIPTIONS:
        return f"🎚️ Catalog tone: {tone}\n{VOICE_DESCRIPTIONS[name]}"
    fallback = FEMALE_VOICE_FALLBACK if gender == "Female" else MALE_VOICE_FALLBACK
    return f"🎚️ Catalog tone: {tone}\n{fallback}"


def speed_keyboard() -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(
            f"{'✓ ' if current_speed == key else ''}{SPEED_LABELS[key]}",
            callback_data=f"speed:{key}",
        )
        for key in SPEEDS
    ]
    return InlineKeyboardMarkup([[button] for button in buttons] + [[
        InlineKeyboardButton("↩ Back to main menu", callback_data="menu:home")
    ]])


def style_keyboard(pending_key: str | None = None, user_data: dict | None = None) -> InlineKeyboardMarkup:
    selected_style = (user_data or {}).get("gemini_style_key", current_style)
    buttons = [
        InlineKeyboardButton(
            f"{'⏳ ' if pending_key == key else '✓ ' if selected_style == key else ''}{label}",
            callback_data=f"style:{key}",
        )
        for key, label, _ in STYLE_CATALOG
    ]
    rows = [buttons[index : index + 2] for index in range(0, len(buttons), 2)]
    if pending_key is not None:
        rows.append([InlineKeyboardButton("✅ Confirm", callback_data=f"confirm:style:{pending_key}")])
    rows.append([InlineKeyboardButton("↩ Back to main menu", callback_data="menu:home")])
    return InlineKeyboardMarkup(rows)


def voice_mode_keyboard(pending_mode: str | None = None) -> InlineKeyboardMarkup:
    rows = [[
        InlineKeyboardButton(
            f"{'⏳ ' if pending_mode == key else '✓ ' if current_voice_mode == key else ''}{label}",
            callback_data=f"mode:{key}",
        )
    ] for key, label in VOICE_MODES.items()]
    if pending_mode is not None:
        rows.append([InlineKeyboardButton("✅ Confirm", callback_data=f"confirm:mode:{pending_mode}")])
    rows.append([InlineKeyboardButton("↩ Back to main menu", callback_data="menu:home")])
    return InlineKeyboardMarkup(rows)


def confirmation_keyboard(kind: str, value: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Confirm / Select", callback_data=f"confirm:{kind}:{value}")],
        [InlineKeyboardButton("🔙 Back to List", callback_data=f"back:{kind}")],
    ])


def start_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💬 Reply engine (Text / Live / TTS)", callback_data="menu:engine")],
        [InlineKeyboardButton("🎙 Gemini Live voice & instructions", callback_data="menu:livevoice")],
        [InlineKeyboardButton("🎙 Select Voice", callback_data="menu:voice")],
        [InlineKeyboardButton("🗣 Select Voice Mode", callback_data="menu:mode")],
        [InlineKeyboardButton("⚡ Select Speed", callback_data="menu:speed")],
        [InlineKeyboardButton("🎬 Select Movie Style", callback_data="menu:style")],
    ])


ENGINE_LABELS = {
    "text": "Text chat (text-token output)",
    "live": "Gemini Live voice chat (audio output)",
    "tts": "Gemini TTS (existing audio synthesis)",
}


def engine_keyboard(user_data: dict | None = None) -> InlineKeyboardMarkup:
    user_data = user_data or {}
    selected = user_data.get("engine", "text")
    labels = {
        "text": "💬 Text chat (default; text output)",
        "live": "🎙 Gemini Live voice chat (audio output)",
        "tts": "🔊 Gemini TTS (existing synthesis)",
    }
    rows = [[InlineKeyboardButton(("✓ " if selected == key else "") + label, callback_data=f"engine:{key}")]
            for key, label in labels.items()]
    rows.append([InlineKeyboardButton("↩ Back to main menu", callback_data="menu:home")])
    return InlineKeyboardMarkup(rows)


def live_voice_keyboard(user_data: dict | None = None) -> InlineKeyboardMarkup:
    user_data = user_data or {}
    selected = user_data.get("live_voice", "Kore")
    buttons = [
        InlineKeyboardButton(("✓ " if selected == voice else "") + voice, callback_data=f"livevoice:{voice}")
        for voice in LIVE_VOICES
    ]
    rows = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton("📝 Set system instructions", callback_data="liveprompt:set")])
    rows.append([InlineKeyboardButton("♻ Clear custom instructions", callback_data="liveprompt:clear")])
    rows.append([InlineKeyboardButton("↩ Back to main menu", callback_data="menu:home")])
    return InlineKeyboardMarkup(rows)


def welcome_text(user_data: dict | None = None) -> str:
    user_data = user_data or {}
    engine = user_data.get("engine", "text")
    live_voice = user_data.get("live_voice", "Kore")
    return (
        "Welcome to the private Gemini TTS bot.\n\n"
        f"Reply engine: {ENGINE_LABELS.get(engine, ENGINE_LABELS['text'])}\n"
        f"Live voice: {live_voice}\n"
        f"Current voice: {current_voice}\n"
        f"Voice mode: {VOICE_MODES[current_voice_mode]}\n"
        f"Current speed: {SPEED_LABELS[current_speed]}\n\n"
        f"Current style: {STYLE_NAMES.get(user_data.get('gemini_style_key'), current_style)}\n\n"
        "Text chat is the default and returns text. Select Gemini Live for spoken, turn-by-turn voice chat, "
        "or select Gemini TTS to synthesize the supplied text."
    )


def extract_audio_base64(payload: dict) -> str | None:
    output_audio = payload.get("output_audio")
    if isinstance(output_audio, dict) and output_audio.get("data"):
        return output_audio["data"]
    for step in reversed(payload.get("steps", [])):
        if step.get("type") != "model_output":
            continue
        for content in reversed(step.get("content", [])):
            if content.get("type") == "audio" and content.get("data"):
                return content["data"]
    return None


class GeminiTTSAPIError(RuntimeError):
    def __init__(self, status_code: int, model: str, body: str):
        self.status_code = status_code
        self.model = model
        self.body = body
        super().__init__(f"Gemini TTS API error {status_code} for {model}: {body[:1000]}")


def next_gemini_api_key_order() -> list[str]:
    """Rotate the first key used per request; callers may try the remaining keys on quota/auth errors."""
    global _gemini_key_cursor
    with _gemini_key_lock:
        start = _gemini_key_cursor % len(GEMINI_API_KEYS)
        _gemini_key_cursor = (start + GEMINI_MAX_KEY_ATTEMPTS) % len(GEMINI_API_KEYS)
    ordered = GEMINI_API_KEYS[start:] + GEMINI_API_KEYS[:start]
    return ordered[:GEMINI_MAX_KEY_ATTEMPTS]


def _generate_audio_base64(
    text: str, voice: str, model: str, speed: str, style: str, api_key: str | None = None
) -> str:
    delivery = f"{STYLE_PROMPTS[style]}; {SPEEDS[speed]}"
    payload = {
        "model": model,
        "input": [{
            "type": "user_input",
            "content": [{
                "type": "text",
                "text": text,
                "annotations": [{
                    "type": "speech_metadata",
                    "style": delivery,
                }],
            }],
        }],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": [{"voice": voice}]},
    }
    response = requests.post(
        GEMINI_INTERACTIONS_URL,
        headers={"x-goog-api-key": api_key or GEMINI_API_KEY, "content-type": "application/json"},
        json=payload,
        timeout=120,
    )
    if not response.ok:
        raise GeminiTTSAPIError(response.status_code, model, response.text)
    try:
        response_payload = response.json()
    except ValueError as exc:
        raise RuntimeError(f"Gemini returned non-JSON response for {model}: {response.text[:1000]}") from exc
    audio_b64 = extract_audio_base64(response_payload)
    if not audio_b64:
        raise RuntimeError(f"Gemini returned no audio data for {model}: {response.text[:1000]}")
    return audio_b64


def synthesize_speech(text: str, voice: str, speed: str, style: str = "trailer") -> Path:
    """Generate audio with the existing primary/lite fallback plus configured API-key rotation."""
    models = [GEMINI_MODEL]
    if GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL not in models:
        models.append(GEMINI_FALLBACK_MODEL)
    audio_b64 = None
    last_api_error = None
    retryable_statuses = {429, 500, 502, 503, 504}
    key_retry_statuses = {401, 403, 429}
    for model_index, model in enumerate(models):
        max_attempts = TTS_FALLBACK_RETRIES if model_index else 1
        for attempt in range(1, max_attempts + 1):
            advance_model = False
            retry_attempt = False
            key_order = next_gemini_api_key_order()
            for key_index, api_key in enumerate(key_order):
                try:
                    audio_b64 = _generate_audio_base64(text, voice, model, speed, style, api_key)
                    if model_index:
                        logger.info(
                            "Gemini TTS fallback succeeded for speaker turn: model=%s voice=%s attempt=%s",
                            model, voice, attempt,
                        )
                    break
                except GeminiTTSAPIError as exc:
                    last_api_error = exc
                    logger.error(
                        "Gemini TTS request failed: model=%s status=%s key_slot=%s/%s voice=%s attempt=%s/%s body=%s",
                        exc.model, exc.status_code, key_index + 1, len(key_order),
                        voice, attempt, max_attempts, exc.body[:2000],
                    )
                    if exc.status_code in key_retry_statuses and key_index + 1 < len(key_order):
                        continue
                    if model_index == 0 and exc.status_code in retryable_statuses and len(models) > 1:
                        logger.warning(
                            "Primary model rate-limited/unavailable after configured keys; invoking fallback model=%s",
                            GEMINI_FALLBACK_MODEL,
                        )
                        advance_model = True
                        break
                    if exc.status_code in retryable_statuses and attempt < max_attempts:
                        retry_attempt = True
                        break
                    raise
            if audio_b64 or advance_model:
                break
            if retry_attempt:
                delay = TTS_RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1))
                logger.warning("Retrying Gemini TTS fallback after %.1fs", delay)
                time.sleep(delay)
        if audio_b64:
            break
    if not audio_b64:
        if last_api_error:
            raise last_api_error
        raise RuntimeError("Gemini returned no audio data")

    temp_dir = Path(tempfile.mkdtemp(prefix="telegram-gemini-tts-"))
    wav_path = temp_dir / "speech.wav"
    mp3_path = temp_dir / "speech.mp3"
    try:
        wav_path.write_bytes(base64.b64decode(audio_b64))
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(wav_path), "-codec:a", "libmp3lame", "-b:a", "192k", "-vn", str(mp3_path)],
            check=True,
            timeout=90,
        )
        if not mp3_path.exists() or mp3_path.stat().st_size == 0:
            raise RuntimeError("FFmpeg produced an empty MP3 file")
        wav_path.unlink(missing_ok=True)
        return mp3_path
    except Exception:
        for path in (wav_path, mp3_path):
            path.unlink(missing_ok=True)
        temp_dir.rmdir()
        raise


def cleanup_audio(audio_path: Path) -> None:
    audio_path.unlink(missing_ok=True)
    for leftover in audio_path.parent.iterdir():
        leftover.unlink(missing_ok=True)
    audio_path.parent.rmdir()


def convert_to_voice_note(mp3_path: Path) -> Path:
    """Convert a generated MP3 preview to Telegram Voice Note OGG/Opus."""
    ogg_path = mp3_path.parent / "preview.ogg"
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error", "-i", str(mp3_path),
                "-c:a", "libopus", "-b:a", "64k", "-vbr", "on", "-vn", str(ogg_path),
            ],
            check=True,
            timeout=90,
        )
        if not ogg_path.exists() or ogg_path.stat().st_size == 0:
            raise RuntimeError("FFmpeg produced an empty OGG voice note")
        return ogg_path
    except Exception:
        ogg_path.unlink(missing_ok=True)
        raise


def tts_failure_message(exc: Exception) -> str:
    if isinstance(exc, GeminiTTSAPIError):
        if exc.status_code == 429:
            return (
                "Google Gemini TTS quota/rate limit reached for this API project. "
                "Please wait for the quota reset or enable a paid Gemini tier."
            )
        if exc.status_code in {500, 502, 503, 504}:
            return "Google Gemini TTS is temporarily busy. Please try again in a few minutes."
        if exc.status_code in {401, 403}:
            return "The Gemini API key is invalid or lacks access to the selected TTS model."
    return "I could not generate audio right now. Please try again later."


def progress_bar(percent: int, width: int = 10) -> str:
    filled = max(0, min(width, round(percent * width / 100)))
    return f"[{'█' * filled}{'░' * (width - filled)}] {percent}%"


async def animate_progress(status_message, prefix: str = "Generating audio") -> None:
    """Keep Telegram status visibly moving while the blocking TTS request runs."""
    stages = (15, 25, 35, 45, 55, 65, 75, 82)
    try:
        for percent in stages:
            await asyncio.sleep(2.5)
            await status_message.edit_text(f"{prefix}... {progress_bar(percent)}")
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug("Unable to update Telegram progress message", exc_info=True)


class HealthHandler(BaseHTTPRequestHandler):
    """Minimal Render health endpoint; Telegram polling remains in the main thread."""

    def _health_body(self) -> bytes:
        return json.dumps({
            "status": "ok",
            "service": "telegram-gemini-tts",
            "live_model": GEMINI_LIVE_MODEL,
            "commit": os.getenv("RENDER_GIT_COMMIT", "local"),
        }).encode()

    def do_GET(self) -> None:
        if self.path.rstrip("/") not in ("", "/health"):
            self.send_response(404)
            self.end_headers()
            return
        body = self._health_body()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self) -> None:
        if self.path.rstrip("/") not in ("", "/health"):
            self.send_response(404)
            self.end_headers()
            return
        body = self._health_body()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        logger.info("health-server: " + format, *args)


def start_health_server() -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, name="health-server", daemon=True)
    thread.start()
    logger.info("Health endpoint listening on 0.0.0.0:%s/health", PORT)
    return server


def split_text_for_tts(text: str, max_length: int = MAX_TEXT_LENGTH) -> list[str]:
    """Split long text at paragraph/sentence/word boundaries without exceeding the TTS limit."""
    if len(text) <= max_length:
        return [text]

    pieces = re.split(r"(?<=[.!?။！？])\s+|\n+", text)
    chunks: list[str] = []
    current = ""
    for piece in pieces:
        piece = piece.strip()
        if not piece:
            continue
        candidate = f"{current} {piece}".strip() if current else piece
        if len(candidate) <= max_length:
            current = candidate
            continue
        if current:
            chunks.append(current)
            current = ""
        while len(piece) > max_length:
            cut = piece.rfind(" ", 0, max_length + 1)
            if cut <= 0:
                cut = max_length
            chunks.append(piece[:cut].strip())
            piece = piece[cut:].strip()
        current = piece
    if current:
        chunks.append(current)
    return chunks


SPEAKER_LABEL_RE = re.compile(
    # Any non-empty label before a line-leading colon is metadata only. This
    # intentionally supports Burmese names such as ရှာနန်းဝေး, စနစ်, and ဂျန်ဂျုန်း.
    r"^\s*(?:\[\s*)?(?P<label>[^:：\[\]\n]{1,60})(?:\s*\])?\s*[:：]\s*(?P<text>.+)$",
    re.IGNORECASE,
)


def parse_script(text: str) -> list[tuple[str, str]]:
    """Parse labels as routing metadata; never include the labels in spoken text."""
    segments: list[tuple[str, str]] = []
    current_label = "Narrator"
    current_lines: list[str] = []

    def flush() -> None:
        content = " ".join(line.strip() for line in current_lines if line.strip()).strip()
        if content:
            segments.append((current_label, content))

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            flush()
            current_lines.clear()
            continue
        match = SPEAKER_LABEL_RE.match(line)
        if match:
            flush()
            current_lines.clear()
            current_label = re.sub(r"\s+", " ", match.group("label")).strip()
            # Only the captured dialogue text is retained; the label and its
            # separator are deliberately discarded before TTS synthesis.
            current_lines.append(match.group("text").strip())
        else:
            current_lines.append(line)
    flush()

    if not segments:
        return [("Narrator", text.strip())]
    return segments


def voice_for_speaker(label: str, speaker_order: list[str], preferred_voice: str | None = None) -> str:
    """Choose a stable voice profile from role/name hints and speaker order."""
    normalized = label.lower()
    if normalized in {"narrator", "host"}:
        return preferred_voice or current_voice
    female_hints = ("female", "woman", "girl", "mother", "wife", "မ", "မိန်း", "အမေ")
    male_hints = ("male", "man", "boy", "father", "husband", "ကျွန်တော်", "အမျိုးသား")
    if any(hint in normalized for hint in female_hints):
        return "Kore"
    if any(hint in normalized for hint in male_hints):
        return "Puck"
    dialogue_speakers = [speaker for speaker in speaker_order if speaker.lower() not in {"narrator", "host"}]
    ordinal = dialogue_speakers.index(label) if label in dialogue_speakers else len(dialogue_speakers)
    if ordinal % 2 == 0:
        return "Puck"
    return "Kore"


def expand_script_segments(text: str, preferred_voice: str | None = None) -> list[tuple[str, str, str]]:
    """Return (speaker, text, assigned voice), splitting oversized blocks safely."""
    parsed = parse_script(text)
    speaker_order: list[str] = []
    for speaker, _ in parsed:
        if speaker not in speaker_order:
            speaker_order.append(speaker)
    expanded: list[tuple[str, str, str]] = []
    for speaker, block in parsed:
        assigned_voice = voice_for_speaker(speaker, speaker_order, preferred_voice)
        for chunk in split_text_for_tts(block):
            expanded.append((speaker, chunk, assigned_voice))
    return expanded


def compile_script_to_mp3(segments: list[tuple[str, str, str]], speed: str, style: str) -> Path:
    """Synthesize all speaker segments and concatenate them into one MP3."""
    master_dir = Path(tempfile.mkdtemp(prefix="telegram-gemini-script-"))
    segment_paths: list[Path] = []
    try:
        for index, (_, segment_text, assigned_voice) in enumerate(segments, start=1):
            if index > 1 and TTS_INTER_SEGMENT_DELAY_SECONDS > 0:
                logger.info(
                    "Rate-limit pacing: waiting %.2fs before speaker turn %s/%s",
                    TTS_INTER_SEGMENT_DELAY_SECONDS, index, len(segments),
                )
                time.sleep(TTS_INTER_SEGMENT_DELAY_SECONDS)
            logger.info(
                "Synthesizing speaker turn %s/%s with voice=%s; fallback=%s",
                index, len(segments), assigned_voice, GEMINI_FALLBACK_MODEL,
            )
            generated = synthesize_speech(segment_text, assigned_voice, speed, style)
            target = master_dir / f"segment_{index:04d}.mp3"
            shutil.copy2(generated, target)
            cleanup_audio(generated)
            segment_paths.append(target)
        if not segment_paths:
            raise ValueError("No speech segments were detected")
        concat_list = master_dir / "concat.txt"
        concat_list.write_text("\n".join(f"file '{path.name}'" for path in segment_paths) + "\n", encoding="utf-8")
        final_path = master_dir / "voiceover.mp3"
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
             "-i", str(concat_list), "-c:a", "libmp3lame", "-b:a", "192k", "-vn", str(final_path)],
            check=True,
            timeout=max(120, 30 * len(segment_paths)),
            cwd=master_dir,
        )
        if not final_path.exists() or final_path.stat().st_size == 0:
            raise RuntimeError("FFmpeg produced an empty combined MP3 file")
        for path in segment_paths:
            path.unlink(missing_ok=True)
        concat_list.unlink(missing_ok=True)
        return final_path
    except Exception:
        shutil.rmtree(master_dir, ignore_errors=True)
        raise


def live_system_instruction(user_data: dict) -> str:
    style = user_data.get("gemini_live_system_instruction")
    if not style:
        style_key = user_data.get("gemini_style_key", current_style)
        style = STYLE_LIVE_INSTRUCTIONS.get(style_key, STYLE_LIVE_INSTRUCTIONS["trailer"])
    custom = str(user_data.get("live_instructions", "")).strip()
    parts = [style]
    if custom:
        parts.append(custom)
    parts.append(LIVE_DEFAULT_INSTRUCTIONS)
    return "\n\n".join(parts)


def append_turn(history: list[dict], user_text: str, assistant_text: str) -> list[dict]:
    if user_text.strip():
        history.append({"role": "user", "parts": [{"text": user_text.strip()}]})
    if assistant_text.strip():
        history.append({"role": "model", "parts": [{"text": assistant_text.strip()}]})
    return history[-12:]


def live_pcm_to_mp3(pcm: bytes) -> Path:
    if not pcm:
        raise ValueError("Gemini Live returned empty audio")
    temp_dir = Path(tempfile.mkdtemp(prefix="telegram-gemini-live-"))
    pcm_path = temp_dir / "live-response.pcm"
    mp3_path = temp_dir / "live-response.mp3"
    try:
        pcm_path.write_bytes(pcm)
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-f", "s16le", "-ar", "24000", "-ac", "1",
             "-i", str(pcm_path), "-codec:a", "libmp3lame", "-b:a", "128k", "-vn", str(mp3_path)],
            check=True,
            timeout=90,
        )
        if not mp3_path.exists() or mp3_path.stat().st_size == 0:
            raise RuntimeError("FFmpeg produced an empty Gemini Live MP3")
        pcm_path.unlink(missing_ok=True)
        return mp3_path
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise


async def send_mp3_voice(message, audio_path: Path, caption: str) -> None:
    voice_note_path = None
    try:
        voice_note_path = await asyncio.to_thread(convert_to_voice_note, audio_path)
        with voice_note_path.open("rb") as voice_file:
            await message.reply_voice(voice=voice_file, caption=caption[:900])
    finally:
        shutil.rmtree(audio_path.parent, ignore_errors=True)


async def handle_text_chat(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    status = await update.message.reply_text("Thinking (text-only reply)...")
    history = context.user_data.setdefault("text_history", [])
    try:
        answer = await asyncio.to_thread(
            generate_text_reply,
            text=text,
            history=history,
            api_keys=next_gemini_api_key_order(),
            model=GEMINI_TEXT_MODEL,
            fallback_model=GEMINI_TEXT_FALLBACK_MODEL,
        )
        context.user_data["text_history"] = append_turn(history, text, answer)
        await status.delete()
        for chunk in split_text_for_tts(answer, max_length=3900):
            await update.message.reply_text(chunk)
    except Exception as exc:
        logger.exception("Gemini text chat failed")
        detail = "The text reply could not be generated. Please try again."
        if isinstance(exc, GeminiTextError) and exc.status_code == 429:
            detail = "Gemini text-model quota/rate limit reached for the configured project. Please wait and retry."
        elif isinstance(exc, GeminiTextError) and exc.status_code in {401, 403}:
            detail = "The configured Gemini API key is invalid or does not have access to the text model."
        await status.edit_text(detail)


def live_fallback_allowed(exc: GeminiLiveError) -> bool:
    return exc.status_code is None or exc.status_code in {408, 429, 500, 502, 503, 504}


async def live_text_fallback(
    text: str | None,
    audio_pcm: bytes | None,
    context: ContextTypes.DEFAULT_TYPE,
) -> Path:
    history = context.user_data.get("live_history", [])
    instructions = live_system_instruction(context.user_data)
    if audio_pcm:
        text_for_model = "Please understand the user's voice message and answer it briefly in Burmese."
        audio_data = pcm_to_wav_bytes(audio_pcm)
    else:
        text_for_model = text or ""
        audio_data = None
    answer = await asyncio.to_thread(
        generate_text_reply,
        text=text_for_model,
        history=history,
        api_keys=next_gemini_api_key_order(),
        model=GEMINI_TEXT_MODEL,
        fallback_model=GEMINI_TEXT_FALLBACK_MODEL,
        system_instruction=instructions,
        audio_data=audio_data,
        audio_mime_type="audio/wav",
    )
    return await asyncio.to_thread(
        synthesize_speech,
        answer,
        selected_voice(context.user_data),
        current_speed,
        current_style,
    )


async def handle_live_text(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    status = await update.message.reply_text("Gemini Live is listening and preparing a spoken reply...")
    voice = context.user_data.get("live_voice", "Kore")
    history = context.user_data.get("live_history", [])
    try:
        result = await generate_live_response(
            api_keys=next_gemini_api_key_order(),
            voice=voice,
            system_instruction=live_system_instruction(context.user_data),
            text=text,
            history=history,
            timeout_seconds=LIVE_RESPONSE_TIMEOUT_SECONDS,
        )
        context.user_data["live_history"] = append_turn(history, text, result.output_transcript or "I replied verbally.")
        audio_path = await asyncio.to_thread(live_pcm_to_mp3, result.audio_pcm)
        await send_mp3_voice(update.message, audio_path, f"Gemini Live · {voice}")
        await status.delete()
    except GeminiLiveError as exc:
        logger.exception("Gemini Live text turn failed")
        if live_fallback_allowed(exc):
            try:
                fallback_path = await live_text_fallback(text, None, context)
                await send_mp3_voice(update.message, fallback_path, f"Gemini TTS fallback · {voice}")
                context.user_data["live_history"] = append_turn(history, text, "Answered using the text-plus-TTS fallback.")
                await status.edit_text("Gemini Live was unavailable or rate-limited; the reply was generated with text mode and standard Gemini TTS.")
                return
            except Exception:
                logger.exception("Text/TTS fallback after Gemini Live failure also failed")
        await status.edit_text(
            "Gemini Live voice reply failed. "
            + ("The Live model may be rate-limited; select Gemini TTS or retry later." if exc.status_code == 429
               else "Check the Gemini API key/model access and try again.")
        )
    except Exception:
        logger.exception("Gemini Live text turn failed unexpectedly")
        await status.edit_text("Gemini Live voice reply failed unexpectedly. Please try again or select Gemini TTS.")


async def handle_live_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    audio_message = message.voice or message.audio
    if not audio_message:
        return
    if context.user_data.get("engine", "text") != "live":
        await message.reply_text(
            "Voice-note chat is available in Gemini Live mode. Select it from /start → Reply engine."
        )
        return
    if audio_message.file_size and audio_message.file_size > 20 * 1024 * 1024:
        await message.reply_text("This audio file is too large. Please send a voice note under 20 MB.")
        return

    status = await message.reply_text("Gemini Live is processing your voice message...")
    temp_dir = Path(tempfile.mkdtemp(prefix="telegram-gemini-live-input-"))
    pcm_path = temp_dir / "input-16k.pcm"
    input_path = None
    try:
        telegram_file = await audio_message.get_file()
        suffix = Path(telegram_file.file_path or "voice.ogg").suffix or ".ogg"
        input_path = temp_dir / f"telegram-input{suffix}"
        await telegram_file.download_to_drive(custom_path=input_path)
        await asyncio.to_thread(
            subprocess.run,
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(input_path), "-f", "s16le",
             "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1", str(pcm_path)],
            check=True,
            timeout=90,
        )
        audio_pcm = pcm_path.read_bytes()
        if not audio_pcm or len(audio_pcm) > 16000 * 2 * 120:
            raise ValueError("Please send an audio message no longer than 2 minutes.")
        voice = context.user_data.get("live_voice", "Kore")
        history = context.user_data.get("live_history", [])
        result = await generate_live_response(
            api_keys=next_gemini_api_key_order(),
            voice=voice,
            system_instruction=live_system_instruction(context.user_data),
            audio_pcm=audio_pcm,
            history=history,
            timeout_seconds=LIVE_RESPONSE_TIMEOUT_SECONDS,
        )
        input_text = result.input_transcript or "The user sent a voice message."
        context.user_data["live_history"] = append_turn(
            history, input_text, result.output_transcript or "I replied verbally."
        )
        audio_path = await asyncio.to_thread(live_pcm_to_mp3, result.audio_pcm)
        await send_mp3_voice(message, audio_path, f"Gemini Live · {voice}")
        await status.delete()
    except GeminiLiveError as exc:
        logger.exception("Gemini Live audio turn failed")
        if live_fallback_allowed(exc):
            try:
                fallback_path = await live_text_fallback(None, audio_pcm if "audio_pcm" in locals() else None, context)
                await send_mp3_voice(message, fallback_path, "Text model + standard Gemini TTS fallback")
                await status.edit_text("Gemini Live was unavailable or rate-limited; your voice message was answered through text mode and standard Gemini TTS.")
                return
            except Exception:
                logger.exception("Audio text/TTS fallback after Gemini Live failure also failed")
        await status.edit_text(
            "Gemini Live voice chat failed. "
            + ("The Live model may be rate-limited; please retry later or send text." if exc.status_code == 429
               else "Check Gemini Live model access and try again.")
        )
    except Exception as exc:
        logger.exception("Gemini Live audio message failed")
        await status.edit_text(f"Could not process that audio message: {str(exc)[:300]}")
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        await reject_unauthorized(update)
    elif update.message:
        context.user_data.setdefault("engine", "text")
        context.user_data.setdefault("live_voice", "Kore")
        context.user_data.setdefault("live_instructions", "")
        await update.message.reply_text(welcome_text(context.user_data), reply_markup=start_keyboard())


async def setvoice_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        await reject_unauthorized(update)
    elif update.message:
        active_voice = selected_voice(context.user_data)
        current_gender = next(gender for name, gender in VOICE_CATALOG if name == active_voice)
        await update.message.reply_text(
            f"Current voice: {active_voice} ({current_gender})\n{voice_description(active_voice, current_gender)}\n\n"
            f"Choose one of the {len(VOICE_CATALOG)} Gemini voices:",
            reply_markup=voice_keyboard(context.user_data),
        )


async def setspeed_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        await reject_unauthorized(update)
    elif update.message:
        await update.message.reply_text(
            f"Current speed: {SPEED_LABELS[current_speed]}\nChoose a speed:",
            reply_markup=speed_keyboard(),
        )


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global current_voice, current_speed, current_style, current_voice_mode
    query = update.callback_query
    if not query or not is_owner(update):
        return
    await query.answer()
    kind, value = query.data.split(":", 1)
    if kind == "engine" and value in ENGINE_LABELS:
        context.user_data["engine"] = value
        context.user_data.pop("awaiting_live_prompt", None)
        await query.edit_message_text(
            f"✅ Reply engine selected: {ENGINE_LABELS[value]}\n\n"
            + ("Ordinary messages will receive text replies; no audio is generated." if value == "text"
               else "Text and voice-note messages will use Gemini Live audio responses." if value == "live"
               else "Sent text will be synthesized using the existing Gemini TTS pipeline."),
            reply_markup=start_keyboard(),
        )
    elif kind == "livevoice" and value in LIVE_VOICES:
        context.user_data["live_voice"] = value
        context.user_data["gemini_voice"] = value
        current_voice = value
        await query.edit_message_text(
            f"✅ Gemini Live voice selected: {value}",
            reply_markup=live_voice_keyboard(context.user_data),
        )
    elif kind == "liveprompt" and value == "set":
        context.user_data["awaiting_live_prompt"] = True
        await query.edit_message_text(
            "Send the system instructions to use for future Gemini Live replies (maximum 1,000 characters). "
            "Examples: ‘Speak in a calm, reflective Burmese narration style’ or ‘Use a clear, measured news-anchor delivery’. "
            "Your next text message will be saved as instructions, not spoken.\n\n"
            f"Current: {context.user_data.get('live_instructions') or 'Default Burmese voice assistant instructions'}",
            reply_markup=live_voice_keyboard(context.user_data),
        )
    elif kind == "liveprompt" and value == "clear":
        context.user_data["live_instructions"] = ""
        context.user_data.pop("awaiting_live_prompt", None)
        await query.edit_message_text(
            "Custom Gemini Live system instructions cleared; the built-in Burmese assistant defaults are active.",
            reply_markup=live_voice_keyboard(context.user_data),
        )
    elif kind == "voicecat" and value in VOICE_CATEGORIES:
        label = VOICE_CATEGORIES[value]
        await query.edit_message_text(
            f"{('👩' if value == 'female' else '👨')} {label} Voices — choose a voice (page 1):",
            reply_markup=voice_page_keyboard(value, 0, user_data=context.user_data),
        )
    elif kind == "voicepage":
        category, page_text = value.split(":", 1)
        if category not in VOICE_CATEGORIES or not page_text.isdigit():
            await query.edit_message_text("Unknown voice page.", reply_markup=voice_category_keyboard())
            return
        page = int(page_text)
        await query.edit_message_text(
            f"{('👩' if category == 'female' else '👨')} {VOICE_CATEGORIES[category]} Voices — page {page + 1}:",
            reply_markup=voice_page_keyboard(category, page, user_data=context.user_data),
        )
    elif kind == "confirm":
        confirm_kind, confirm_value = value.split(":", 1)
        if confirm_kind == "voice":
            index = int(confirm_value)
            if context.user_data.get("pending_voice_index") != index or not 0 <= index < len(VOICE_CATALOG):
                await query.edit_message_text("This voice preview has expired. Please choose a voice again.", reply_markup=voice_category_keyboard())
                return
            current_voice = VOICE_CATALOG[index][0]
            context.user_data["gemini_voice"] = current_voice
            context.user_data["live_voice"] = current_voice
            context.user_data.pop("pending_voice_index", None)
            await query.edit_message_text(
                f"✅ Voice selected: {current_voice}\n{voice_description(current_voice, VOICE_CATALOG[index][1])}",
                reply_markup=start_keyboard(),
            )
        elif confirm_kind == "style":
            if context.user_data.get("pending_style_key") != confirm_value or confirm_value not in STYLE_NAMES:
                await query.edit_message_text("This style preview has expired. Please choose a style again.", reply_markup=style_keyboard())
                return
            current_style = confirm_value
            context.user_data["gemini_style_key"] = confirm_value
            context.user_data["gemini_live_system_instruction"] = STYLE_LIVE_INSTRUCTIONS[confirm_value]
            context.user_data["engine"] = "live"
            context.user_data.pop("pending_style_key", None)
            await query.edit_message_text(
                f"✅ Movie style selected: {STYLE_NAMES[confirm_value]}\n\n{STYLE_DESCRIPTIONS[confirm_value]}\n\n"
                "Gemini Live is now active. Send raw story text; no prefix or extra instruction is required.",
                reply_markup=start_keyboard(),
            )
        elif confirm_kind == "mode":
            if context.user_data.get("pending_voice_mode") != confirm_value or confirm_value not in VOICE_MODES:
                await query.edit_message_text(
                    "This Voice Mode selection has expired. Please choose again.",
                    reply_markup=voice_mode_keyboard(),
                )
                return
            current_voice_mode = confirm_value
            context.user_data.pop("pending_voice_mode", None)
            await query.edit_message_text(
                f"✅ Voice Mode selected: {VOICE_MODES[current_voice_mode]}\n{VOICE_MODE_DESCRIPTIONS[current_voice_mode]}",
                reply_markup=start_keyboard(),
            )
    elif kind == "back":
        context.user_data.pop("pending_voice_index", None)
        context.user_data.pop("pending_style_key", None)
        if value == "voice":
            current_gender = next(gender for name, gender in VOICE_CATALOG if name == current_voice)
            await query.edit_message_text(
                f"Current voice: {current_voice} ({current_gender})\n{voice_description(current_voice, current_gender)}\n\nChoose a Gemini voice:",
                reply_markup=voice_category_keyboard(),
            )
        elif value == "style":
            await query.edit_message_text(
                f"Current movie style: {STYLE_NAMES.get(context.user_data.get('gemini_style_key'), current_style)}\n"
                f"{STYLE_DESCRIPTIONS.get(context.user_data.get('gemini_style_key'), STYLE_DESCRIPTIONS[current_style])}\n\n"
                "Choose a voiceover style:",
                reply_markup=style_keyboard(user_data=context.user_data),
            )
    elif kind == "menu" and value == "home":
        context.user_data.pop("pending_voice_index", None)
        context.user_data.pop("pending_style_key", None)
        context.user_data.pop("pending_voice_mode", None)
        await query.edit_message_text(welcome_text(context.user_data), reply_markup=start_keyboard())
    elif kind == "menu" and value == "engine":
        await query.edit_message_text(
            f"Current engine: {ENGINE_LABELS.get(context.user_data.get('engine', 'text'), ENGINE_LABELS['text'])}\n\n"
            "Choose an engine. Text chat uses text output. Audio is produced only when you choose a voice engine.",
            reply_markup=engine_keyboard(context.user_data),
        )
    elif kind == "menu" and value == "livevoice":
        await query.edit_message_text(
            f"Gemini Live model: {GEMINI_LIVE_MODEL}\n"
            f"Current Live voice: {context.user_data.get('live_voice', 'Kore')}\n"
            f"System instructions: {context.user_data.get('live_instructions') or 'Default Burmese voice assistant instructions'}\n\n"
            "Select a preset voice or set a custom system instruction. Live voice-note conversations are handled as "
            "short-lived turn-by-turn sessions, rather than a continuously open Telegram call.",
            reply_markup=live_voice_keyboard(context.user_data),
        )
    elif kind == "menu" and value == "voice":
        await query.edit_message_text(
            f"Current voice: {selected_voice(context.user_data)}\n\nChoose a voice category:",
            reply_markup=voice_category_keyboard(),
        )
    elif kind == "menu" and value == "speed":
        await query.edit_message_text(
            f"Current speed: {SPEED_LABELS[current_speed]}\nChoose a speech speed:",
            reply_markup=speed_keyboard(),
        )
    elif kind == "menu" and value == "mode":
        await query.edit_message_text(
            f"Current Voice Mode: {VOICE_MODES[current_voice_mode]}\n{VOICE_MODE_DESCRIPTIONS[current_voice_mode]}\n\n"
            "Choose how the script should be spoken:",
            reply_markup=voice_mode_keyboard(),
        )
    elif kind == "menu" and value == "style":
        await query.edit_message_text(
            f"Current movie style: {STYLE_NAMES.get(context.user_data.get('gemini_style_key'), current_style)}\n"
            f"{STYLE_DESCRIPTIONS.get(context.user_data.get('gemini_style_key'), STYLE_DESCRIPTIONS[current_style])}\n\n"
            "Choose a voiceover style:",
            reply_markup=style_keyboard(user_data=context.user_data),
        )
    elif kind in {"voice", "voicepick"}:
        if kind == "voicepick":
            category, index_text = value.split(":", 1)
            if category not in VOICE_CATEGORIES or not index_text.isdigit():
                await query.edit_message_text("Unknown voice selection.", reply_markup=voice_category_keyboard())
                return
            index = int(index_text)
        else:
            index = int(value)
            if index < 0 or index >= len(VOICE_CATALOG):
                await query.edit_message_text("Unknown voice selection.")
                return
            category = "female" if VOICE_CATALOG[index][1] == "Female" else "male"
        if index < 0 or index >= len(VOICE_CATALOG):
            await query.edit_message_text("Unknown voice selection.")
            return
        preview_voice, gender = VOICE_CATALOG[index]
        context.user_data["pending_voice_index"] = index
        description = voice_description(preview_voice, gender)
        await query.edit_message_text(
            f"Selected: {preview_voice} ({gender}) — Pending Confirmation\n"
            f"{description}\n\n"
            "Preview audio is being generated. Use ✅ Confirm to apply this voice.",
            reply_markup=voice_page_keyboard(
                category,
                next(position // VOICE_PAGE_SIZE for position, item in enumerate(voices_in_category(category)) if item[0] == index),
                pending_index=index,
                user_data=context.user_data,
            ),
        )
        speaker = "ကျွန်တော်" if gender == "Male" else "ကျွန်မ"
        preview_text = f"မင်္ဂလာပါ၊ {speaker}ကတော့ {preview_voice} ဖြစ်ပါတယ်။"
        audio_path = None
        voice_note_path = None
        try:
            await query.message.chat.send_action(ChatAction.UPLOAD_DOCUMENT)
            audio_path = await __import__("asyncio").to_thread(
                synthesize_speech, preview_text, preview_voice, current_speed, current_style
            )
            voice_note_path = await __import__("asyncio").to_thread(convert_to_voice_note, audio_path)
            with voice_note_path.open("rb") as voice_file:
                await query.message.reply_voice(voice=voice_file)
        except Exception as exc:
            logger.exception("Voice preview generation failed for %s", preview_voice)
            await query.message.reply_text(f"Preview for {preview_voice} failed: {tts_failure_message(exc)}")
        finally:
            if voice_note_path:
                cleanup_audio(voice_note_path)
            elif audio_path:
                cleanup_audio(audio_path)
    elif kind == "speed" and value in SPEEDS:
        current_speed = value
        await query.edit_message_text(
            f"Speed changed to {SPEED_LABELS[value]}.",
            reply_markup=start_keyboard(),
        )
    elif kind == "style" and value in STYLE_NAMES:
        current_style = value
        context.user_data["gemini_style_key"] = value
        context.user_data["gemini_live_system_instruction"] = STYLE_LIVE_INSTRUCTIONS[value]
        context.user_data["engine"] = "live"
        await query.edit_message_text(
            f"✅ Movie style selected: {STYLE_NAMES[value]}\n\n"
            f"{STYLE_DESCRIPTIONS[value]}\n\n"
            "Gemini Live is now active. Send raw story text; no prefix or extra instruction is required.",
            reply_markup=start_keyboard(),
        )
    elif kind == "mode" and value in VOICE_MODES:
        context.user_data["pending_voice_mode"] = value
        await query.edit_message_text(
            f"Selected: {VOICE_MODES[value]} — Pending Confirmation\n\n"
            f"{VOICE_MODE_DESCRIPTIONS[value]}\n\n"
            "Use ✅ Confirm to apply this Voice Mode.",
            reply_markup=voice_mode_keyboard(value),
        )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        await reject_unauthorized(update)
        return
    if not update.message or not update.message.text:
        return
    text = update.message.text.strip()
    if not text:
        return
    if context.user_data.get("awaiting_live_prompt"):
        if len(text) > 1000:
            await update.message.reply_text("System instructions must be 1,000 characters or fewer. Send a shorter instruction.")
            return
        context.user_data["live_instructions"] = text
        context.user_data.pop("awaiting_live_prompt", None)
        await update.message.reply_text(
            "✅ Gemini Live system instructions saved. Your next message will be treated as a request.\n\n"
            + text[:1000],
            reply_markup=live_voice_keyboard(context.user_data),
        )
        return

    engine = context.user_data.setdefault("engine", "text")
    if engine == "text":
        await handle_text_chat(update, context, text)
        return
    if engine == "live":
        await handle_live_text(update, context, text)
        return

    active_voice = selected_voice(context.user_data)
    if current_voice_mode == "single":
        segments = [("Narrator", chunk, active_voice) for chunk in split_text_for_tts(text)]
        mode_label = VOICE_MODES["single"]
    else:
        segments = expand_script_segments(text, active_voice)
        mode_label = VOICE_MODES["multi"]
    speaker_count = len({speaker for speaker, _, _ in segments})
    status_message = await update.message.reply_text(
        f"{mode_label}: analyzing {speaker_count} role(s) and generating one combined MP3... {progress_bar(5)}"
    )
    progress_task = asyncio.create_task(animate_progress(status_message, "Generating combined audio"))
    audio_path = None
    try:
        await update.message.chat.send_action(ChatAction.UPLOAD_DOCUMENT)
        logger.info(
            "Voice mode=%s segments=%s speakers=%s assignments=%s",
            current_voice_mode,
            len(segments), speaker_count, [(speaker, voice) for speaker, _, voice in segments],
        )
        audio_path = await asyncio.to_thread(
            compile_script_to_mp3, segments, current_speed, current_style
        )
        progress_task.cancel()
        await asyncio.gather(progress_task, return_exceptions=True)
        await status_message.edit_text(
            f"Combining {len(segments)} speaker segment(s) into one MP3... {progress_bar(90)}"
        )
        with audio_path.open("rb") as audio_file:
            await update.message.reply_document(
                document=audio_file,
                filename="voiceover.mp3",
                caption=f"Combined {mode_label} voiceover ({speaker_count} role(s))",
            )
        await status_message.edit_text(f"Voiceover ready... {progress_bar(100)}")
    except Exception as exc:
        progress_task.cancel()
        await asyncio.gather(progress_task, return_exceptions=True)
        logger.exception("Combined multi-speaker Gemini TTS generation failed")
        await status_message.edit_text(
            f"Combined audio generation failed... {progress_bar(100)}\n{tts_failure_message(exc)}"
        )
    finally:
        if audio_path:
            shutil.rmtree(audio_path.parent, ignore_errors=True)


async def handle_audio_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        await reject_unauthorized(update)
        return
    if update.message and (update.message.voice or update.message.audio):
        await handle_live_audio(update, context)


async def handle_other_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        await reject_unauthorized(update)
    elif update.message:
        await update.message.reply_text("Send text, or use /setvoice or /setspeed.")


def build_application() -> Application:
    application = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("setvoice", setvoice_command))
    application.add_handler(CommandHandler("setspeed", setspeed_command))
    application.add_handler(CallbackQueryHandler(callback_handler, pattern=r"^(menu|voice|voicecat|voicepage|voicepick|speed|style|mode|confirm|back|engine|livevoice|liveprompt):"))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    application.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, handle_audio_message))
    application.add_handler(MessageHandler(~filters.TEXT & ~filters.COMMAND, handle_other_message))
    return application


if __name__ == "__main__":
    start_health_server()
    logger.info(
        "Starting Gemini bot for %s authorized users: tts_model=%s live_model=%s text_model=%s gemini_key_count=%s voice=%s speed=%s",
        len(ALLOWED_TELEGRAM_USER_IDS), GEMINI_MODEL, GEMINI_LIVE_MODEL, GEMINI_TEXT_MODEL,
        len(GEMINI_API_KEYS), current_voice, current_speed,
    )
    build_application().run_polling(allowed_updates=Update.ALL_TYPES)
