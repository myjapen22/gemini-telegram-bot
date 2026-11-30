import base64
import asyncio
import html
import json
import hashlib
import logging
import math
import mimetypes
import threading
import msgpack
import os
import re
import subprocess
import shutil
import tempfile
import time
import unicodedata
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)
from telegram.constants import ChatAction

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
# HTTPX logs full Telegram API URLs at INFO, including the bot token in the URL path.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()


def _configured_gemini_api_keys() -> list[str]:
    """Read a comma-separated Gemini key pool, falling back to the legacy key."""
    configured = os.getenv("GEMINI_API_KEYS")
    if configured and configured.strip():
        candidates = [item.strip() for item in configured.split(",")]
    else:
        candidates = [os.getenv("GEMINI_API_KEY", "").strip()]
    return list(dict.fromkeys(item for item in candidates if item))


GEMINI_API_KEYS = _configured_gemini_api_keys()
GEMINI_API_KEY = GEMINI_API_KEYS[0] if GEMINI_API_KEYS else ""
ALLOWED_TELEGRAM_USER_IDS = [
    int(uid.strip())
    for uid in os.getenv("ALLOWED_TELEGRAM_USER_IDS", "").split(",")
    if uid.strip().isdigit()
]
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash-tts").strip()
GEMINI_FALLBACK_MODEL = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash-lite-tts").strip()
DEFAULT_VOICE = os.getenv("DEFAULT_VOICE", "Kore").strip()
DEFAULT_SPEED = os.getenv("DEFAULT_SPEED", "normal").strip()
DEFAULT_STYLE = os.getenv("DEFAULT_STYLE", "neutral").strip()
DEFAULT_VOICE_MODE = os.getenv("DEFAULT_VOICE_MODE", "single").strip()
MAX_TEXT_LENGTH = int(os.getenv("MAX_TEXT_LENGTH", "4000"))
TTS_INTER_SEGMENT_DELAY_SECONDS = float(os.getenv("TTS_INTER_SEGMENT_DELAY_SECONDS", "1.0"))
TTS_FALLBACK_RETRIES = max(1, int(os.getenv("TTS_FALLBACK_RETRIES", "2")))
TTS_RETRY_BACKOFF_SECONDS = float(os.getenv("TTS_RETRY_BACKOFF_SECONDS", "2.0"))
PORT = int(os.getenv("PORT", "10000"))
GEMINI_INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"


def _configured_elevenlabs_api_keys() -> list[str]:
    """Read a comma-separated pool, falling back to the legacy single-key variable."""
    configured = os.getenv("ELEVENLABS_API_KEYS")
    if configured and configured.strip():
        candidates = [item.strip() for item in configured.split(",")]
    else:
        candidates = [os.getenv("ELEVENLABS_API_KEY", "").strip()]
    return list(dict.fromkeys(item for item in candidates if item))


ELEVENLABS_API_KEYS = _configured_elevenlabs_api_keys()
ELEVENLABS_TTS_MODEL = "eleven_v4"
ELEVENLABS_TTS_FALLBACK_MODEL = "eleven_multilingual_v2"
ELEVENLABS_LOCAL_CHAR_QUOTA_PER_KEY = max(0, int(os.getenv("ELEVENLABS_LOCAL_CHAR_QUOTA_PER_KEY", "10000")))
ELEVENLABS_USAGE_FILE = Path(
    os.getenv("ELEVENLABS_USAGE_FILE", "/tmp/elevenlabs_usage.json").strip()
    or "/tmp/elevenlabs_usage.json"
)
ELEVENLABS_KEY_LOCK = threading.RLock()
ELEVENLABS_USAGE_LOCK = threading.Lock()
ELEVENLABS_ACTIVE_KEY_INDEX = 0
ELEVENLABS_VOICE_CACHE_TTL_SECONDS = 600
ELEVENLABS_VOICE_CACHE_LOCK = threading.Lock()
ELEVENLABS_VOICE_LOOKUP_CACHE: dict[tuple[str, str], tuple[float, str | None, int]] = {}

ELEVENLABS_VOICE_PRESETS = {
    "su": ("Su", "Calm & Conversational Female"),
    "yan": ("Yan", "Warm & Young Male"),
    "htet": ("Htet", "Calm Narrative Male"),
    "brian": ("Brian", "Deep Resonant Recap Male"),
    "adam": ("Adam", "Conversational Male"),
    "rachel": ("Rachel", "Clear Female"),
    "nicole": ("Nicole", "Warm & Expressive Female"),
    "george": ("George", "Warm & Mature Male"),
}

ELEVENLABS_OFFICIAL_VOICE_IDS = {
    "nicole": "piTKgcWaBjgDchigvfiM",
    "george": "JBFqnCBsd6RMkjVDRZzb",
}

# v4 has no numeric Style slider; movie delivery presets use supported v4 audio tags.
ELEVENLABS_STYLE_PRESETS = {
    "neutral": ("No extra style (Default)", 0.50, ""),
    "fast_paced_recap": ("🎬 Fast-Paced Recap", 0.38, "[excited]"),
    "suspense_thriller": ("😱 Suspense & Thriller", 0.34, "[whispers]"),
    "dramatic_emotional": ("🎭 Dramatic & Emotional", 0.36, "[emotional, dramatic narration]"),
    "action_energetic": ("💥 Action & Energetic", 0.32, "[excited]"),
    "funny_conversational": ("😆 Funny & Conversational", 0.46, "[mischievously]"),
    "dark_horror": ("👻 Dark & Horror", 0.30, "[whispers]"),
    "local_burmese_street_talk": ("🇲🇲 Local Burmese Street-Talk", 0.55, "[conversational Burmese delivery]"),
    "epic_cinematic_trailer": ("🔊 Epic & Cinematic Trailer", 0.28, "[low, resonant voice]"),
    "soft_sad_nostalgic": ("🥺 Soft & Sad / Nostalgic", 0.60, "[sad, gentle delivery]"),
    "satirical_sarcastic": ("😼 Satirical & Sarcastic", 0.40, "[sarcastic]"),
}
DEFAULT_ELEVENLABS_STYLE = "neutral"

ELEVENLABS_MODEL_CHOICES = {
    "v4": ("eleven_v4", "👑 Eleven v4 (V4) — Highest Quality & Emotion"),
    "v3": ("eleven_v3", "🎭 Eleven v3 (V3) — Expressive Model"),
    "turbo_v2_5": ("eleven_turbo_v2_5", "⚡ Turbo v2.5 (V2.5) — Fast Generation (Legacy)"),
    "multilingual_v2": ("eleven_multilingual_v2", "🌟 Multilingual v2 (V2) — Content Creation / Compatibility"),
    "v3_v2_combined": (None, "🔄 V2 + V3 Combined Mode — Try V3 first, then V2"),
}
DEFAULT_ELEVENLABS_MODEL_KEY = "v4"


def _utc_usage_period() -> str:
    return time.strftime("%Y-%m", time.gmtime())


def _elevenlabs_key_id(api_key: str) -> str:
    """Return a stable non-reversible identifier; never persist API key values."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


def _load_elevenlabs_usage_locked() -> dict:
    period = _utc_usage_period()
    try:
        state = json.loads(ELEVENLABS_USAGE_FILE.read_text(encoding="utf-8"))
        if isinstance(state, dict) and state.get("period") == period and isinstance(state.get("keys"), dict):
            return state
    except (OSError, ValueError, TypeError):
        pass
    return {"period": period, "keys": {}}


def _save_elevenlabs_usage_locked(state: dict) -> None:
    try:
        ELEVENLABS_USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = ELEVENLABS_USAGE_FILE.with_suffix(ELEVENLABS_USAGE_FILE.suffix + ".tmp")
        temporary.write_text(json.dumps(state, separators=(",", ":")), encoding="utf-8")
        temporary.replace(ELEVENLABS_USAGE_FILE)
    except OSError:
        logger.warning("Could not persist local ElevenLabs usage estimates.")


def record_elevenlabs_usage(api_key: str, characters: int) -> None:
    if not api_key or characters <= 0:
        return
    with ELEVENLABS_USAGE_LOCK:
        state = _load_elevenlabs_usage_locked()
        key_id = _elevenlabs_key_id(api_key)
        state["keys"][key_id] = int(state["keys"].get(key_id, 0)) + int(characters)
        _save_elevenlabs_usage_locked(state)


def elevenlabs_usage_snapshot(active_key_index: int | None = None) -> dict:
    keys = list(ELEVENLABS_API_KEYS)
    with ELEVENLABS_KEY_LOCK:
        selected_index = (
            ELEVENLABS_ACTIVE_KEY_INDEX if active_key_index is None else active_key_index
        )
    if keys:
        selected_index %= len(keys)
    else:
        selected_index = 0
    with ELEVENLABS_USAGE_LOCK:
        state = _load_elevenlabs_usage_locked()
    quota = ELEVENLABS_LOCAL_CHAR_QUOTA_PER_KEY
    items = []
    for index, api_key in enumerate(keys):
        used = max(0, int(state["keys"].get(_elevenlabs_key_id(api_key), 0)))
        items.append({"index": index, "used": used, "remaining": max(0, quota - used)})
    total_limit = quota * len(items)
    total_used = sum(item["used"] for item in items)
    return {
        "period": _utc_usage_period(),
        "active_index": selected_index,
        "keys": items,
        "quota_per_key": quota,
        "total_limit": total_limit,
        "total_used": total_used,
        "total_remaining": sum(item["remaining"] for item in items),
    }


def elevenlabs_usage_report(request_characters: int = 0, active_key_index: int | None = None) -> str:
    snapshot = elevenlabs_usage_snapshot(active_key_index)
    if not snapshot["keys"]:
        return (
            "ElevenLabs အတွက် API key မထည့်ရသေးပါ။ Render Environment တွင် "
            "ELEVENLABS_API_KEYS သို့မဟုတ် ELEVENLABS_API_KEY ကို ထည့်ပါ။"
        )
    active = snapshot["keys"][snapshot["active_index"]]
    return (
        f"📊 ယခုတောင်းဆိုမှုတွင် အသုံးပြုထားသည် (local estimate): {request_characters:,} characters\n"
        f"🔋 လက်ရှိ key အတွက် ခန့်မှန်းကျန်ရှိမှု: {active['remaining']:,} / "
        f"{snapshot['quota_per_key']:,} characters (Key {active['index'] + 1}/{len(snapshot['keys'])})\n"
        f"🌐 စုစုပေါင်း local pool ခန့်မှန်းကျန်ရှိမှု: {snapshot['total_remaining']:,} / "
        f"{snapshot['total_limit']:,} characters ({len(snapshot['keys'])} keys)\n"
        f"⚠️ ဤကိန်းဂဏန်းများသည် {snapshot['period']} UTC အတွက် bot ၏ local estimate သာဖြစ်ပြီး "
        "ElevenLabs live balance မဟုတ်ပါ။ 10,000/key သည် ခန့်မှန်းသတ်မှတ်ချက်သာဖြစ်သည်။ "
        "တူညီသော account မှ key များသည် quota တစ်ခုတည်းကို မျှဝေနိုင်ပြီး pool ပေါင်းလဒ်က အမှန်တကယ် balance ကို မဖော်ပြနိုင်ပါ။"
    )


def _configured_voice_clone_api_key() -> str:
    return (
        os.getenv("FISH_AUDIO_API_KEY")
        or os.getenv("VOICE_CLONE_API_KEY")
        or os.getenv("FISH_API_KEY")
        or ""
    ).strip()


VOICE_CLONE_API_KEY = _configured_voice_clone_api_key()
VOICE_CLONE_API_BASE_URL = (
    os.getenv("VOICE_CLONE_API_BASE_URL", "https://api.fish.audio").strip().rstrip("/")
    or "https://api.fish.audio"
)
VOICE_CLONE_TTS_MODEL = "s2.1-pro-free"
VOICE_CLONE_MAX_UPLOAD_MB = max(1, int(os.getenv("VOICE_CLONE_MAX_UPLOAD_MB", "12")))
VOICE_CLONE_MIN_AUDIO_SECONDS = max(1, int(os.getenv("VOICE_CLONE_MIN_AUDIO_SECONDS", "10")))
VOICE_CLONE_MAX_AUDIO_SECONDS = max(
    VOICE_CLONE_MIN_AUDIO_SECONDS, int(os.getenv("VOICE_CLONE_MAX_AUDIO_SECONDS", "60"))
)
VOICE_CLONE_SPEEDS = {"very_slow": 0.75, "normal": 1.0, "fast": 1.25, "very_fast": 1.5}
VOICE_CLONE_AUDIO_SUFFIXES = {".wav", ".mp3", ".m4a", ".opus", ".ogg", ".oga"}
VOICE_CLONE_OUTPUT_SAMPLE_RATE = 44100
VOICE_CLONE_OUTPUT_MP3_BITRATE = 192
VOICE_CLONE_TEMPERATURE = 0.7
VOICE_CLONE_TOP_P = 0.7
VOICE_CLONE_REPETITION_PENALTY = 1.2


def _load_voice_clone_pronunciation_overrides(raw_value: str) -> dict[str, str]:
    """Load optional literal text substitutions; disabled unless configured."""
    if not raw_value.strip():
        return {}
    try:
        values = json.loads(raw_value)
    except json.JSONDecodeError:
        logger.warning("Ignoring invalid VOICE_CLONE_PRONUNCIATION_OVERRIDES JSON.")
        return {}
    if not isinstance(values, dict):
        logger.warning("Ignoring pronunciation overrides: expected a JSON object.")
        return {}
    overrides = {}
    for source, replacement in values.items():
        if (
            not isinstance(source, str)
            or not source.strip()
            or not isinstance(replacement, str)
            or not replacement.strip()
        ):
            logger.warning("Ignoring invalid pronunciation override entry.")
            continue
        overrides[source.strip()] = replacement.strip()
    return overrides


VOICE_CLONE_PRONUNCIATION_OVERRIDES = _load_voice_clone_pronunciation_overrides(
    os.getenv("VOICE_CLONE_PRONUNCIATION_OVERRIDES", "")
)
MYANMAR_DIGIT_TRANSLATION = str.maketrans("၀၁၂၃၄၅၆၇၈၉", "0123456789")
CLONE_MARKUP_RE = re.compile(r"```|<\|[^|]{1,80}\|>|</?[A-Za-z][^>]{0,200}>")


def normalize_burmese_clone_text(
    text: str,
    *,
    apply_pronunciation_overrides: bool = False,
    normalize_digits: bool = True,
) -> str:
    """Normalize representation and spacing without removing Burmese marks."""
    if not isinstance(text, str):
        raise ValueError("Please send plain text to synthesize.")
    cleaned = text.replace("\ufeff", "").replace("\u200b", " ")
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    if CLONE_MARKUP_RE.search(cleaned):
        raise ValueError(
            "Clone TTS accepts plain text, not HTML tags, code blocks, or special speaker markup. "
            "Remove the formatting and resend the text."
        )
    for character in cleaned:
        category = unicodedata.category(character)
        if (category == "Cc" and character not in "\n\t") or (
            category == "Cf" and character not in {"\u200c", "\u200d"}
        ) or category in {"Cs", "Co", "Cn"}:
            raise ValueError(
                "The text contains an unsupported control or hidden-format character. "
                "Remove it and resend plain Burmese or Latin text with ordinary punctuation."
            )
    cleaned = unicodedata.normalize("NFC", cleaned)
    if normalize_digits:
        cleaned = cleaned.translate(MYANMAR_DIGIT_TRANSLATION)
    cleaned = re.sub(r"[^\S\n]+", " ", cleaned)
    cleaned = re.sub(r" +([,;:.!?၊။])", r"\1", cleaned)
    cleaned = re.sub(r" *\n *", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if not cleaned:
        raise ValueError("Please send non-empty text to synthesize.")
    if apply_pronunciation_overrides:
        for source in sorted(VOICE_CLONE_PRONUNCIATION_OVERRIDES, key=len, reverse=True):
            cleaned = cleaned.replace(source, VOICE_CLONE_PRONUNCIATION_OVERRIDES[source])
    return cleaned


def clean_voice_clone_transcript(transcript: str) -> str:
    """Clean spacing/Unicode while preserving spoken words and digits exactly."""
    return normalize_burmese_clone_text(
        transcript,
        apply_pronunciation_overrides=False,
        normalize_digits=False,
    )

VOICE_CATALOG = [
    ("Achernar", "Female", "Soft"),
    ("Achird", "Male", "Friendly"),
    ("Algenib", "Male", "Gravelly"),
    ("Algieba", "Male", "Smooth"),
    ("Alnilam", "Male", "Firm"),
    ("Aoede", "Female", "Breezy"),
    ("Autonoe", "Female", "Bright"),
    ("Callirrhoe", "Female", "Easy-going"),
    ("Charon", "Male", "Informative"),
    ("Despina", "Female", "Smooth"),
    ("Enceladus", "Male", "Breathy"),
    ("Erinome", "Female", "Clear"),
    ("Fenrir", "Male", "Excitable"),
    ("Gacrux", "Female", "Mature"),
    ("Iapetus", "Male", "Clear"),
    ("Kore", "Female", "Firm"),
    ("Laomedeia", "Female", "Upbeat"),
    ("Leda", "Female", "Youthful"),
    ("Orus", "Male", "Firm"),
    ("Pulcherrima", "Female", "Forward"),
    ("Puck", "Male", "Upbeat"),
    ("Rasalgethi", "Male", "Informative"),
    ("Sadachbia", "Male", "Lively"),
    ("Sadaltager", "Male", "Knowledgeable"),
    ("Schedar", "Male", "Even"),
    ("Sulafat", "Female", "Warm"),
    ("Umbriel", "Male", "Easy-going"),
    ("Vindemiatrix", "Female", "Gentle"),
    ("Zephyr", "Female", "Bright"),
    ("Zubenelgenubi", "Male", "Casual"),
]
VOICE_NAMES = {name for name, _, _ in VOICE_CATALOG}
VOICES = {
    name: {"gender": gender, "tone": tone, "description": f"{tone} Gemini voice"}
    for name, gender, tone in VOICE_CATALOG
}
VOICE_GUIDES = {
    "Achernar": "နူးညံ့သိမ်မွေ့သောအသံဖြစ်၍ စိတ်ခံစားမှုအသားပေး အကျဉ်းချုပ်များနှင့် မိသားစုဒရာမာများအတွက် သင့်တော်သည်။",
    "Achird": "ရင်းနှီးဖော်ရွေသော အသံအရည်အသွေးကြောင့် ရုပ်ရှင်အကျဉ်းချုပ်ပြောပြခြင်းနှင့် ဒရာမာဇာတ်လမ်းများအတွက် သင့်တော်သည်။",
    "Algenib": "အသံမှာ ကြမ်းရှရှ အရည်အသွေးရှိပြီး သည်းထိတ်ရင်ဖိုနှင့် အက်ရှင်ဇာတ်ကားများ၏ အကျဉ်းချုပ်ပြောပြမှုနှင့် လိုက်ဖက်သည်။",
    "Algieba": "ချောမွေ့သော အသံအရည်အသွေးက ရုပ်ရှင်အကျဉ်းချုပ်များနှင့် ဒရာမာဇာတ်လမ်းများကို ပြောပြရာတွင် သင့်တော်သည်။",
    "Alnilam": "အသံတည်ကြည်ခိုင်မာသောကြောင့် လှုပ်ရှားမှုနှင့် သည်းထိတ်ရင်ဖိုဇာတ်ကားများ၏ အကျဉ်းချုပ်ပြောပြရာတွင် သင့်တော်သည်။",
    "Aoede": "ပေါ့ပါးလန်းဆန်းသောအသံဖြင့် ဟာသနှင့် စွန့်စားခန်းရုပ်ရှင်အကျဉ်းချုပ်များကို တင်ဆက်ရန် သင့်တော်သည်။",
    "Autonoe": "တောက်ပကြည်လင်သော အသံအရည်အသွေးက ရုပ်ရှင်ဇာတ်လမ်းအကျဉ်းချုပ်နှင့် စွန့်စားခန်းဇာတ်ကားများကို ပြောပြရာတွင် သင့်တော်သည်။",
    "Callirrhoe": "အေးအေးဆေးဆေး သက်တောင့်သက်သာရှိသောအသံဖြစ်၍ ဟာသနှင့် နေ့စဉ်ဘဝဇာတ်လမ်းများအတွက် သင့်တော်သည်။",
    "Charon": "အချက်အလက်ကို ရှင်းလင်းတင်ပြသည့်အသံဖြစ်၍ ရုပ်ရှင်အကျဉ်းချုပ်နှင့် စုံထောက်ဇာတ်လမ်းများအတွက် သင့်တော်သည်။",
    "Despina": "အသံချောမွေ့သဖြင့် ဇာတ်လမ်းအကျဉ်းချုပ်ပြောပြမှုနှင့် ဒရာမာ၊ စုံထောက်ဇာတ်ကားများအတွက် သင့်တော်သည်။",
    "Enceladus": "အသက်ရှူသံပါသလို နူးညံ့သောအသံက သည်းထိတ်ရင်ဖိုနှင့် ဒရာမာဇာတ်လမ်းများကို ပြောပြရန် လိုက်ဖက်သည်။",
    "Erinome": "အသံထွက်ရှင်းလင်းပြီး နားလည်လွယ်သဖြင့် ရုပ်ရှင်အကျဉ်းချုပ်ပြောပြရာနှင့် စုံထောက်ဇာတ်ကားများအတွက် သင့်လျော်သည်။",
    "Fenrir": "စိတ်လှုပ်ရှားတက်ကြွသည့် အသံကြောင့် တိုက်ခိုက်ရေးနှင့် စွန့်စားခန်းဇာတ်ကားများကို အကျဉ်းချုပ်ပြောပြရာတွင် လိုက်ဖက်သည်။",
    "Gacrux": "ရင့်ကျက်သောအသံအရည်အသွေးကြောင့် ဇာတ်လမ်းပြန်လည်ပြောပြမှုနှင့် ဒရာမာဆန်သော ရုပ်ရှင်ဇာတ်လမ်းများအတွက် သင့်တော်သည်။",
    "Iapetus": "အသံကြည်လင်ပြတ်သားသဖြင့် အက်ရှင်နှင့် စုံထောက်ဇာတ်လမ်းများ၏ အကျဉ်းချုပ်ပြောပြရာတွင် သင့်တော်သည်။",
    "Kore": "ခိုင်မာပြတ်သားသောအသံဖြင့် စုံထောက်နှင့် သည်းထိတ်ရင်ဖိုဇာတ်ကားများကို ရှင်းလင်းတင်ပြရန် သင့်တော်သည်။",
    "Laomedeia": "တက်ကြွပျော်ရွှင်သောအသံက ဟာသနှင့် စွန့်စားခန်းဇာတ်ကားအကျဉ်းချုပ်များကို စိတ်ဝင်စားဖွယ် တင်ဆက်ရန် သင့်တော်သည်။",
    "Leda": "လူငယ်ဆန်သောအသံဖြစ်၍ လူငယ်အချစ်ဇာတ်လမ်းနှင့် အရွယ်ရောက်လာမှုဇာတ်ကားများအတွက် သင့်တော်သည်။",
    "Orus": "ခိုင်မာပြတ်သားသော အသံအရည်အသွေးဖြင့် အက်ရှင်နှင့် သည်းထိတ်ရင်ဖိုဇာတ်ကားများ၏ အကျဉ်းချုပ်ကို ပြောပြရန် သင့်တော်သည်။",
    "Pulcherrima": "ရှေ့ထွက်ထင်ရှားသော အသံအရည်အသွေးကြောင့် ဇာတ်ကားအကျဉ်းချုပ်ပြောပြမှုနှင့် စွန့်စားခန်းဇာတ်ကားများအတွက် သင့်တော်သည်။",
    "Puck": "တက်ကြွပျော်ရွှင်တဲ့ အသံအရောင်ကြောင့် ဟာသဇာတ်ကားနဲ့ စွန့်စားခန်းဇာတ်ကားတို့ရဲ့ အကျဉ်းချုပ်ပြောပြမှုမှာ သင့်တော်ပါတယ်။",
    "Rasalgethi": "အချက်အလက်ကို ရှင်းလင်းနားလည်လွယ်စွာတင်ပြသည့်အသံကြောင့် မှုခင်းနှင့် သမိုင်းဇာတ်လမ်းအကျဉ်းချုပ်များအတွက် သင့်တော်သည်။",
    "Sadachbia": "အသက်ဝင်တက်ကြွသော အသံကြောင့် ဟာသနှင့် စွန့်စားခန်းဇာတ်ကားများ၏ အကျဉ်းချုပ်ကို စိတ်ဝင်စားဖွယ် တင်ဆက်ပေးနိုင်သည်။",
    "Sadaltager": "ဗဟုသုတပြည့်ဝသည့်အသံဖြင့် သမိုင်းနှင့် စုံထောက်ဇာတ်ကားများကို အကျဉ်းချုပ်ပြောပြရန် သင့်တော်သည်။",
    "Schedar": "အသံအနေအထား တည်ငြိမ်ညီညာပြီး ဇာတ်လမ်းအကျဉ်းချုပ်နှင့် စုံထောက်ဇာတ်ကားများကို ပြောပြရာတွင် သင့်တော်သည်။",
    "Sulafat": "နွေးထွေးသောအသံအရည်အသွေးက မိသားစုဒရာမာနှင့် အချစ်ဇာတ်လမ်းများ၏ အကျဉ်းချုပ်ပြောပြမှုကို နားထောင်ရသက်သာစေသည်။",
    "Umbriel": "ပေါ့ပါးသက်သာသော အသံဖြင့် ဟာသနှင့် မိသားစုဇာတ်လမ်းများ၏ အကျဉ်းချုပ်ကို ပြောပြရန် သင့်တော်သည်။",
    "Vindemiatrix": "နူးညံ့သိမ်မွေ့တဲ့ အသံကြောင့် ဒရာမာနဲ့ မိသားစုဇာတ်ကားတွေကို အကျဉ်းချုပ်ပြောပြရာမှာ သင့်တော်ပါတယ်။",
    "Zephyr": "ကြည်လင်တောက်ပသောအသံက စိတ်လှုပ်ရှားဖွယ် အကျဉ်းချုပ်နှင့် စွန့်စားခန်းဇာတ်ကားများအတွက် သင့်တော်သည်။",
    "Zubenelgenubi": "ပေါ့ပေါ့ပါးပါး သဘာဝကျတဲ့ အသံစီးဆင်းမှုကြောင့် ဟာသနှင့် နေ့စဉ်ဘဝဇာတ်ကားများ၏ အကျဉ်းချုပ်ကို ပြောပြရာတွင် သင့်တော်သည်။",
}
for voice_name, guide in VOICE_GUIDES.items():
    VOICES[voice_name]["description"] = guide

SPEEDS = {
    "very_slow": "Speak very slowly with clear pauses",
    "slow": "Speak slightly slower than normal speed",
    "normal": "Speak at a natural, standard conversational speed",
    "fast": "Speak slightly faster than normal speed",
    "very_fast": "Speak very fast and briskly",
}

SPEED_LABELS = {
    "very_slow": "Very Slow",
    "slow": "Slow",
    "normal": "Normal",
    "fast": "Fast",
    "very_fast": "Very Fast",
}

STYLE_CATALOG = [
    ("suspense_thriller", "Suspense & Thriller", "လျှို့ဝှက်ချက်နဲ့ စိတ်တင်းမာမှုများတဲ့ ဇာတ်ဝင်ခန်းများအတွက်။", "Build suspense with controlled pauses, tension, and a mysterious dramatic tone"),
    ("dramatic_emotional", "Dramatic & Emotional", "ခံစားချက်ပြင်းထန်တဲ့ ဒရာမာနဲ့ ဇာတ်ကောင်အခိုက်အတန့်များအတွက်။", "Deliver expressive dramatic narration with emotional emphasis and measured pacing"),
    ("fast_paced_recap", "Fast-Paced Recap", "အဖြစ်အပျက်များကို မြန်မြန်ဆန်ဆန် ပြန်လည်တင်ပြရန်။", "Speak briskly and clearly, keeping the recap energetic and easy to follow"),
    ("action_energetic", "Action & Energetic", "တိုက်ခိုက်ခန်း၊ လိုက်လံခန်းနဲ့ အရှိန်မြင့်အခန်းများအတွက်။", "Use energetic, forceful delivery with dynamic emphasis for action scenes"),
    ("funny_conversational", "Funny & Conversational", "ဟာသနှင့် ပေါ့ပေါ့ပါးပါး စကားပြောဟန်ရှိသော အခန်းများအတွက်။", "Use a light, conversational delivery with playful comic timing"),
    ("dark_horror", "Dark & Horror", "ကြောက်မက်ဖွယ်၊ မှောင်မိုက်ပြီး စိတ်ခြောက်ခြားစေသော ဇာတ်လမ်းများအတွက်။", "Use a restrained, ominous, dark tone with deliberate pauses"),
    ("burmese_street_talk", "Local Burmese Street-Talk", "မြန်မာစကားပြောဆန်ဆန်၊ သဘာဝကျတဲ့ Recap များအတွက်။", "Use natural conversational Burmese phrasing and an informal, approachable cadence"),
    ("epic_cinematic_trailer", "Epic & Cinematic Trailer", "ကြီးကျယ်ခမ်းနားတဲ့ ဇာတ်ဝင်ခန်းနဲ့ Trailer ဟန်တင်ပြမှုအတွက်။", "Deliver grand cinematic narration that builds intensity and scale"),
    ("soft_sad_nostalgic", "Soft & Sad / Nostalgic", "ဝမ်းနည်းနူးညံ့မှုနဲ့ အတိတ်အမှတ်တရများကို ပြန်ပြောရန်။", "Speak softly and gently with a wistful, nostalgic emotional tone"),
    ("satirical_sarcastic", "Satirical & Sarcastic", "သရော်ဟန်၊ ခပ်ရွဲ့ရွဲ့ ဟာသပါသော ဇာတ်ကြောင်းများအတွက်။", "Use dry, satirical delivery with subtle sarcastic emphasis"),
]
STYLES = {key: prompt for key, _, _, prompt in STYLE_CATALOG}
STYLE_NAMES = {key: label for key, label, _, _ in STYLE_CATALOG}
STYLE_HINTS = {key: hint for key, _, hint, _ in STYLE_CATALOG}

# Accept legacy DEFAULT_STYLE values at startup and in direct request-builder tests.
LEGACY_STYLE_PROMPTS = {
    "neutral": "Read naturally without exaggerated emotion",
    "cheerful": "Read with a warm, cheerful, and upbeat tone",
    "dramatic": "Read with dramatic pacing, emotion, and emphasis",
    "news": "Read like a professional news broadcaster",
    "storytelling": "Read like a captivating narrator telling a story",
}
STYLE_PROMPTS = {**STYLES, **LEGACY_STYLE_PROMPTS}
LEGACY_STYLE_ALIASES = {
    "neutral": "fast_paced_recap",
    "cheerful": "funny_conversational",
    "dramatic": "dramatic_emotional",
    "news": "fast_paced_recap",
    "storytelling": "dramatic_emotional",
}

VOICE_MODES = {
    "single": "Single Speaker (uses current selected voice)",
    "multi": "Multi-Speaker (auto-selects voices per character)",
}

current_voice = DEFAULT_VOICE if DEFAULT_VOICE in VOICES else "Kore"
current_speed = DEFAULT_SPEED if DEFAULT_SPEED in SPEEDS else "normal"
current_style = (
    DEFAULT_STYLE
    if DEFAULT_STYLE in STYLES
    else LEGACY_STYLE_ALIASES.get(DEFAULT_STYLE, "dramatic_emotional")
)
current_voice_mode = DEFAULT_VOICE_MODE if DEFAULT_VOICE_MODE in VOICE_MODES else "single"


def is_owner(update: Update) -> bool:
    user = update.effective_user
    if not user:
        return False
    return not ALLOWED_TELEGRAM_USER_IDS or user.id in ALLOWED_TELEGRAM_USER_IDS


async def reject_unauthorized(update: Update) -> None:
    if update.message:
        await update.message.reply_text("Unauthorized user. Access denied.")


def progress_bar(percent: int) -> str:
    filled = min(10, max(0, percent // 10))
    return f"[{'█' * filled}{'░' * (10 - filled)}] {percent}%"


async def animate_progress(message, base_text: str, progress_state=None, progress_lock=None):
    percent = 5
    try:
        while percent < 90:
            await asyncio.sleep(1.2)
            if progress_state is not None and progress_lock is not None:
                with progress_lock:
                    completed = progress_state["completed"]
                    total = progress_state["total"]
                if total:
                    completed_goal = 5 + round(80 * completed / total)
                    next_segment_cap = (
                        5 + round(80 * (completed + 1) / total) - 1
                        if completed < total
                        else 90
                    )
                    percent = min(next_segment_cap, max(completed_goal, percent + 1))
            else:
                percent = min(90, percent + 5)
            await message.edit_text(f"{base_text}... {progress_bar(percent)}")
    except asyncio.CancelledError:
        pass
    except Exception:
        pass


ENGINE_LABELS = {
    "gemini": "Gemini TTS",
    "elevenlabs": "ElevenLabs Text-To-Speech (TTS)",
    "fish": "Fish Audio Voice Engine",
}


def active_engine(user_data: dict) -> str:
    engine = user_data.get("active_tts_engine", "gemini")
    return engine if engine in ENGINE_LABELS else "gemini"


def clear_legacy_elevenlabs_clone_state(user_data: dict) -> None:
    """Discard clone-only fields left by earlier bot versions; keep TTS choices."""
    for key in (
        "elevenlabs_pending_audio",
        "elevenlabs_pending_name",
        "elevenlabs_pending_voice_key",
        "elevenlabs_voice_id",
        "elevenlabs_active_voice_id",
        "elevenlabs_voice_name",
        "elevenlabs_named_voices",
    ):
        user_data.pop(key, None)


def select_engine(user_data: dict, engine: str) -> None:
    if engine not in ENGINE_LABELS:
        raise ValueError("Unknown TTS engine")
    if active_engine(user_data) != engine:
        clear_voice_clone_session(user_data)
    clear_legacy_elevenlabs_clone_state(user_data)
    user_data["active_tts_engine"] = engine


def welcome_text(engine: str = "gemini") -> str:
    return (
        "<b>Burmese Text-to-Speech Bot</b>\n\n"
        f"Active engine: <b>{html.escape(ENGINE_LABELS.get(engine, ENGINE_LABELS['gemini']))}</b>\n"
        f"Current Voice: {current_voice} ({VOICES[current_voice]['gender']}, {VOICES[current_voice]['tone']})\n"
        f"Voice mode: {VOICE_MODES[current_voice_mode]}\n\n"
        f"Current speed: {SPEED_LABELS[current_speed]}\n\n"
        f"Current style: {html.escape(STYLE_NAMES[current_style])}\n\n"
        "Choose an engine below, then send text. Use Settings to adjust Gemini voices and pacing."
    )


def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Gemini TTS", callback_data="engine:gemini")],
        [InlineKeyboardButton("ElevenLabs Text-To-Speech (TTS)", callback_data="engine:elevenlabs")],
        [InlineKeyboardButton("Fish Audio Voice Engine", callback_data="engine:fish")],
        [InlineKeyboardButton("Check Remaining Credits / Usage Stats", callback_data="menu:usage")],
        [InlineKeyboardButton("Help / Guide", callback_data="menu:help")],
        [InlineKeyboardButton("Gemini Voice / Speed / Style Settings", callback_data="menu:settings")],
    ])


def elevenlabs_menu_text(user_data: dict) -> str:
    voice_key = user_data.get("elevenlabs_selected_voice_key")
    if voice_key in ELEVENLABS_VOICE_PRESETS:
        voice_name, voice_description = ELEVENLABS_VOICE_PRESETS[voice_key]
        voice_label = f"{voice_name} — {voice_description}"
    else:
        voice_label = "Not selected"
    style_key = user_data.get("elevenlabs_style_key", DEFAULT_ELEVENLABS_STYLE)
    style_label = ELEVENLABS_STYLE_PRESETS.get(
        style_key, ELEVENLABS_STYLE_PRESETS[DEFAULT_ELEVENLABS_STYLE]
    )[0]
    model_key = user_data.get("elevenlabs_model_key", DEFAULT_ELEVENLABS_MODEL_KEY)
    if model_key not in ELEVENLABS_MODEL_CHOICES:
        model_key = DEFAULT_ELEVENLABS_MODEL_KEY
    model_label = ELEVENLABS_MODEL_CHOICES[model_key][1]
    return (
        "ElevenLabs Text-To-Speech (TTS)\n\n"
        f"Voice: {voice_label}\n"
        f"Movie style (optional): {style_label}\n\n"
        f"Model: {model_label}\n\n"
        "Choose a voice, optionally select a movie style, then send text for synthesis. "
        "This menu is text-only; choose Fish Audio from /start for voice cloning.\n\n"
        "Eleven v4 supports Burmese. The public Multilingual v2 language list does not include Burmese, so its compatibility fallback may not pronounce Burmese reliably. "
        "Model access and billing depend on your ElevenLabs account; free-tier access is not guaranteed. "
        "Movie delivery cues use supported audio tags; v4 has no numeric Style slider."
    )


def elevenlabs_menu_keyboard(user_data: dict) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🎙 Select a voice", callback_data="eleven:voices")],
        [InlineKeyboardButton("🎭 Select movie style (Optional)", callback_data="eleven:styles")],
        [InlineKeyboardButton("Change Model (မော်ဒယ် ရွေးချယ်ရန်)", callback_data="eleven:models")],
        [InlineKeyboardButton("« Main Menu", callback_data="menu:main")],
    ])


def elevenlabs_model_keyboard(user_data: dict) -> InlineKeyboardMarkup:
    selected = user_data.get("elevenlabs_model_key", DEFAULT_ELEVENLABS_MODEL_KEY)
    if selected not in ELEVENLABS_MODEL_CHOICES:
        selected = DEFAULT_ELEVENLABS_MODEL_KEY
    keyboard = []
    for model_key, (_model_id, label) in ELEVENLABS_MODEL_CHOICES.items():
        prefix = "✓ " if model_key == selected else ""
        keyboard.append([
            InlineKeyboardButton(f"{prefix}{label}", callback_data=f"eleven:model:{model_key}")
        ])
    keyboard.append([InlineKeyboardButton("« Back", callback_data="eleven:menu")])
    return InlineKeyboardMarkup(keyboard)


def elevenlabs_voice_keyboard(user_data: dict) -> InlineKeyboardMarkup:
    selected = user_data.get("elevenlabs_selected_voice_key")
    keyboard = []
    for key, (name, description) in ELEVENLABS_VOICE_PRESETS.items():
        prefix = "✓ " if key == selected else ""
        keyboard.append([InlineKeyboardButton(
            f"{prefix}{name} — {description}", callback_data=f"eleven:voice:{key}"
        )])
    keyboard.append([InlineKeyboardButton("« Back", callback_data="eleven:menu")])
    return InlineKeyboardMarkup(keyboard)


def elevenlabs_style_keyboard(user_data: dict) -> InlineKeyboardMarkup:
    selected = user_data.get("elevenlabs_style_key", DEFAULT_ELEVENLABS_STYLE)
    presets = list(ELEVENLABS_STYLE_PRESETS.items())
    keyboard = []
    for index in range(0, len(presets), 2):
        row = []
        for key, (label, _stability, _style) in presets[index:index + 2]:
            prefix = "✓ " if key == selected else ""
            row.append(InlineKeyboardButton(f"{prefix}{label}", callback_data=f"eleven:style:{key}"))
        keyboard.append(row)
    keyboard.append([InlineKeyboardButton("« Back", callback_data="eleven:menu")])
    return InlineKeyboardMarkup(keyboard)


def settings_keyboard() -> InlineKeyboardMarkup:
    keyboard = [
        [
            InlineKeyboardButton("🎙 Set Voice", callback_data="menu:voice"),
            InlineKeyboardButton("⚡ Set Speed", callback_data="menu:speed"),
        ],
        [
            InlineKeyboardButton("🎭 Set Style", callback_data="menu:style"),
            InlineKeyboardButton("👥 Voice Mode", callback_data="menu:mode"),
        ],
        [InlineKeyboardButton("« Engine Menu", callback_data="menu:main")],
    ]
    return InlineKeyboardMarkup(keyboard)


def voice_keyboard() -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(
            f"{'✓ ' if name == current_voice else ''}{name} ({gender[0]})",
            callback_data=f"voice:{name}",
        )
        for name, gender, _ in VOICE_CATALOG
    ]
    rows = [buttons[index : index + 3] for index in range(0, len(buttons), 3)]
    rows.append([InlineKeyboardButton("« Back", callback_data="menu:main")])
    return InlineKeyboardMarkup(rows)


def voice_menu_text() -> str:
    return (
        f"Gemini အသံ {len(VOICE_CATALOG)} မျိုးထဲမှ ရွေးပါ။\n"
        f"လက်ရှိရွေးထားသောအသံ: <b>{current_voice}</b> ({VOICES[current_voice]['gender']})\n"
        "အသံနမူနာကို အသံတစ်ခုကို နှိပ်ရွေးသည့်အခါမှသာ ဖန်တီးပေးပါမည်။"
    )


def style_keyboard() -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(
            f"{'✓ ' if key == current_style else ''}{label}",
            callback_data=f"style:{key}",
        )
        for key, label, _, _ in STYLE_CATALOG
    ]
    rows = [buttons[index : index + 2] for index in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton("« Back to Main Menu", callback_data="menu:main")])
    return InlineKeyboardMarkup(rows)


def style_menu_text() -> str:
    lines = [
        f"<b>Movie voiceover styles</b>\nလက်ရှိရွေးထားသောပုံစံ: <b>{html.escape(STYLE_NAMES[current_style])}</b>",
        STYLE_HINTS[current_style],
        "",
        "အသုံးပြုမည့်ဟန်ကို ရွေးပါ:",
    ]
    lines.extend(f"• {html.escape(label)} — {hint}" for _, label, hint, _ in STYLE_CATALOG)
    return "\n".join(lines)


def voice_selection_text(voice: str) -> str:
    return (
        f"ရွေးထားသောအသံ: <b>{voice}</b> ({VOICES[voice]['gender']})။\n\n"
        f"{VOICE_GUIDES[voice]}"
    )


def style_selection_text(style: str) -> str:
    return (
        f"အသံတင်ဆက်ပုံစံကို <b>{html.escape(STYLE_NAMES[style])}</b> သို့ ပြောင်းထားသည်။\n"
        f"{STYLE_HINTS[style]}"
    )


class GeminiTTSAPIError(RuntimeError):
    def __init__(self, status_code: int, model: str, body: str):
        self.status_code = status_code
        self.model = model
        self.body = body
        super().__init__(f"Gemini TTS API error {status_code} for {model}: {body[:1000]}")


class GeminiTTSRequestError(RuntimeError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"Gemini TTS request {reason}")


def _gemini_should_fallback(error: Exception) -> bool:
    """Return whether a Gemini failure is eligible for the configured fallback model."""
    if isinstance(error, GeminiTTSRequestError):
        return True
    if not isinstance(error, GeminiTTSAPIError):
        return False
    if error.status_code in {429, 500, 502, 503, 504}:
        return True
    body = (error.body or "").casefold()
    return any(
        marker in body
        for marker in ("resource_exhausted", "quota_exceeded", "rate_limit_exceeded")
    )


def _gemini_should_retry_same_model(error: Exception) -> bool:
    """Avoid spending another request on a model already rejected for quota."""
    if not _gemini_should_fallback(error):
        return False
    if isinstance(error, GeminiTTSAPIError):
        body = (error.body or "").casefold()
        if error.status_code == 429 or any(
            marker in body
            for marker in (
                "resource_exhausted",
                "quota_exceeded",
                "rate_limit_exceeded",
                "too_many_requests",
                "per day",
                "daily quota",
            )
        ):
            return False
    return True


def _gemini_sanitize_error_body(body: str) -> str:
    sanitized = " ".join(str(body or "").split())[:300]
    for api_key in GEMINI_API_KEYS:
        if api_key:
            sanitized = sanitized.replace(api_key, "[REDACTED]")
    return sanitized


class VoiceCloneAPIError(RuntimeError):
    def __init__(self, status_code: int, operation: str = "tts"):
        self.status_code = status_code
        self.operation = operation
        super().__init__(f"Voice-cloning provider returned HTTP {status_code}")


class VoiceCloneConfigurationError(RuntimeError):
    pass


class ElevenLabsConfigurationError(RuntimeError):
    pass


class ElevenLabsAPIError(RuntimeError):
    def __init__(
        self,
        status_code: int,
        operation: str,
        error_code: str = "",
        message: str = "",
        error_status: str = "",
        error_param: str = "",
    ):
        self.status_code = status_code
        self.operation = operation
        self.error_status = (error_status or "").strip().lower()
        self.error_code = (error_code or error_status or "").strip().lower()
        self.message = (message or "")[:500]
        self.error_param = (error_param or "").strip().lower()
        super().__init__(f"ElevenLabs {operation} failed with HTTP {status_code} ({self.error_code})")


def _elevenlabs_sanitize_provider_detail(value: str) -> str:
    """Trim provider detail and redact configured key values before logging or display."""
    sanitized = " ".join(str(value or "").split())[:500]
    for api_key in ELEVENLABS_API_KEYS:
        if api_key:
            sanitized = sanitized.replace(api_key, "[REDACTED]")
    return sanitized


def _elevenlabs_response_error(response) -> tuple[str, str, str, str]:
    try:
        payload = response.json()
    except (ValueError, AttributeError):
        return "", "", "", ""
    detail = payload.get("detail", payload) if isinstance(payload, dict) else {}
    if isinstance(detail, dict):
        status = detail.get("status") or ""
        code = detail.get("code") or detail.get("type") or ""
        message = detail.get("message") or ""
        param = detail.get("param") or ""
        return str(status), str(code), str(message), str(param)
    return "", "", str(detail) if detail else "", ""


def _elevenlabs_is_quota_error(error: ElevenLabsAPIError) -> bool:
    return "quota_exceeded" in {error.error_status, error.error_code}


def _elevenlabs_is_voice_read_permission_error(error: ElevenLabsAPIError) -> bool:
    if error.operation != "voice catalog":
        return False
    return bool(
        {error.error_status, error.error_code}
        & {"missing_permissions", "insufficient_permissions"}
    )


def _elevenlabs_should_fallback_from_model(error: ElevenLabsAPIError) -> bool:
    """Allow v2 fallback only for model/plan availability, not quota or key failures."""
    code = error.error_code.replace("-", "_")
    status = error.error_status.replace("-", "_")
    if {code, status} & {"insufficient_credits", "payment_required"}:
        return False
    if (
        _elevenlabs_is_quota_error(error)
        or code in {"insufficient_credits", "invalid_api_key", "missing_permissions"}
        or status in {"insufficient_credits", "invalid_api_key", "missing_permissions"}
    ):
        return False
    if code in {
        "model_not_found", "model_not_supported", "unsupported_model", "model_unavailable",
        "feature_not_available", "subscription_required", "model_access_denied",
    } or status in {
        "model_not_found", "model_not_supported", "unsupported_model", "model_unavailable",
        "feature_not_available", "subscription_required", "model_access_denied",
    }:
        return True
    model_ref = error.error_param in {"model", "model_id"}
    message = error.message.casefold()
    model_message = "model" in message and any(
        marker in message
        for marker in ("not found", "not supported", "unsupported", "unavailable", "not available")
    )
    if error.status_code == 402 and any(
        marker in message for marker in ("paid", "subscription", "plan", "upgrade", "model access")
    ):
        return True
    return bool(
        model_ref and code in {"invalid_parameters", "feature_not_available"}
        or error.status_code == 404 and model_message
    )


def _elevenlabs_should_rotate(error: ElevenLabsAPIError) -> bool:
    return _elevenlabs_is_quota_error(error)


def _voice_catalog_match_rank(voice: dict, requested_name: str) -> int | None:
    """Rank catalog entries by exact display name, then bounded name/label token match."""
    requested = requested_name.strip().casefold()
    if not requested:
        return None
    name = voice.get("name")
    if isinstance(name, str):
        normalized_name = " ".join(name.split()).casefold()
        if normalized_name == requested:
            return 0
        tokens = re.findall(r"[^\W_]+", normalized_name, flags=re.UNICODE)
        if requested in tokens:
            return 1

    labels = voice.get("labels")
    label_values = []
    if isinstance(labels, dict):
        label_values.extend(value for value in labels.values() if isinstance(value, str))
    elif isinstance(labels, list):
        label_values.extend(value for value in labels if isinstance(value, str))
    label_tokens = []
    for value in label_values:
        normalized_label = " ".join(value.split()).casefold()
        if normalized_label == requested:
            return 2
        label_tokens.extend(re.findall(r"[^\W_]+", normalized_label, flags=re.UNICODE))
    if requested in label_tokens:
        return 3
    return None


def _find_elevenlabs_voice_id(
    voices: object, requested_name: str, preferred_voice_id: str | None = None
) -> str | None:
    if not isinstance(voices, list):
        return None
    if preferred_voice_id:
        for voice in voices:
            if (
                isinstance(voice, dict)
                and voice.get("voice_id") == preferred_voice_id
                and _voice_catalog_match_rank(voice, requested_name) is not None
            ):
                return preferred_voice_id
        return None
    matches = []
    for position, voice in enumerate(voices):
        if not isinstance(voice, dict):
            continue
        voice_id = voice.get("voice_id")
        if not isinstance(voice_id, str) or not voice_id.strip():
            continue
        rank = _voice_catalog_match_rank(voice, requested_name)
        if rank is not None:
            matches.append((rank, position, voice_id.strip()))
    return min(matches)[2] if matches else None


def _elevenlabs_request(
    url: str, operation: str, *, http_method: str = "POST", **request_kwargs
) -> tuple[object, int]:
    """Try each configured key once only after an explicit quota_exceeded response."""
    global ELEVENLABS_ACTIVE_KEY_INDEX
    keys = list(ELEVENLABS_API_KEYS)
    if not keys:
        raise ElevenLabsConfigurationError(
            "Add ELEVENLABS_API_KEYS or ELEVENLABS_API_KEY in the Render Environment."
        )
    with ELEVENLABS_KEY_LOCK:
        start_index = ELEVENLABS_ACTIVE_KEY_INDEX % len(keys)

    last_error = None
    for attempt in range(len(keys)):
        key_index = (start_index + attempt) % len(keys)
        multipart_files = request_kwargs.get("files") or {}
        file_items = multipart_files.values() if isinstance(multipart_files, dict) else multipart_files
        for file_item in file_items:
            file_object = file_item[1] if isinstance(file_item, tuple) and len(file_item) > 1 else file_item
            if hasattr(file_object, "seek"):
                file_object.seek(0)
        headers = dict(request_kwargs.get("headers", {}) or {})
        headers["xi-api-key"] = keys[key_index]
        method = http_method.upper()
        if method not in {"GET", "POST"}:
            raise ValueError("ElevenLabs requests support only GET and POST here.")
        try:
            request = requests.get if method == "GET" else requests.post
            response = request(
                url,
                headers=headers,
                **{key: value for key, value in request_kwargs.items() if key != "headers"},
            )
        except requests.exceptions.RequestException:
            raise
        if response.ok:
            with ELEVENLABS_KEY_LOCK:
                ELEVENLABS_ACTIVE_KEY_INDEX = key_index
            return response, key_index
        error_status, error_code, error_message, error_param = _elevenlabs_response_error(response)
        last_error = ElevenLabsAPIError(
            response.status_code,
            operation,
            error_code=error_code or error_status,
            message=error_message,
            error_status=error_status,
            error_param=error_param,
        )
        if response.status_code == 402:
            logger.warning(
                "ElevenLabs %s returned HTTP 402; provider detail status=%r code=%r param=%r message=%r.",
                operation,
                _elevenlabs_sanitize_provider_detail(error_status),
                _elevenlabs_sanitize_provider_detail(error_code),
                _elevenlabs_sanitize_provider_detail(error_param),
                _elevenlabs_sanitize_provider_detail(error_message) or "[empty/non-JSON body]",
            )
        if not _elevenlabs_should_rotate(last_error) or attempt + 1 >= len(keys):
            break
        logger.warning(
            "ElevenLabs %s returned HTTP %s (%s); trying configured key %s of %s.",
            operation,
            response.status_code,
            error_code or error_status or "provider error",
            attempt + 2,
            len(keys),
        )
    raise last_error


def lookup_elevenlabs_voice_id(
    voice_name: str, *, force_refresh: bool = False,
    preferred_voice_id: str | None = None,
) -> tuple[str | None, int]:
    """Resolve an exact account voice name by checking each configured key's catalog."""
    global ELEVENLABS_ACTIVE_KEY_INDEX
    normalized_name = voice_name.strip().casefold()
    keys = list(ELEVENLABS_API_KEYS)
    if not keys:
        raise ElevenLabsConfigurationError(
            "Add ELEVENLABS_API_KEYS or ELEVENLABS_API_KEY in the Render Environment."
        )
    with ELEVENLABS_KEY_LOCK:
        start_index = ELEVENLABS_ACTIVE_KEY_INDEX % len(keys)
    pool_id = hashlib.sha256("\0".join(keys).encode("utf-8")).hexdigest()[:16]
    cache_key = (pool_id, normalized_name)
    now = time.monotonic()
    with ELEVENLABS_VOICE_CACHE_LOCK:
        cached = ELEVENLABS_VOICE_LOOKUP_CACHE.get(cache_key)
        if cached and cached[0] > now and not force_refresh and not preferred_voice_id:
            return cached[1], cached[2]

    successful_key_index = None
    last_error = None
    for attempt in range(len(keys)):
        key_index = (start_index + attempt) % len(keys)
        next_page_token = None
        seen_tokens = set()
        for _page in range(100):
            params = {"page_size": 100}
            if next_page_token:
                params["next_page_token"] = next_page_token
            try:
                response = requests.get(
                    "https://api.elevenlabs.io/v1/voices",
                    headers={"xi-api-key": keys[key_index]},
                    params=params,
                    timeout=(5, 8),
                )
            except requests.exceptions.RequestException as exc:
                last_error = exc
                break
            if not response.ok:
                error_status, error_code, error_message, error_param = _elevenlabs_response_error(response)
                last_error = ElevenLabsAPIError(
                    response.status_code,
                    "voice catalog",
                    error_code=error_code or error_status,
                    message=error_message,
                    error_status=error_status,
                    error_param=error_param,
                )
                logger.info(
                    "ElevenLabs voice catalog lookup failed for configured key %s of %s (HTTP %s).",
                    attempt + 1,
                    len(keys),
                    response.status_code,
                )
                if _elevenlabs_should_rotate(last_error):
                    break
                raise last_error

            successful_key_index = key_index
            with ELEVENLABS_KEY_LOCK:
                ELEVENLABS_ACTIVE_KEY_INDEX = key_index
            try:
                payload = response.json()
            except ValueError:
                last_error = RuntimeError("ElevenLabs returned an unreadable voice catalog response.")
                break
            voices = payload.get("voices", []) if isinstance(payload, dict) else []
            voice_id = _find_elevenlabs_voice_id(
                voices, normalized_name, preferred_voice_id=preferred_voice_id
            )
            if voice_id:
                with ELEVENLABS_VOICE_CACHE_LOCK:
                    ELEVENLABS_VOICE_LOOKUP_CACHE[cache_key] = (
                        time.monotonic() + ELEVENLABS_VOICE_CACHE_TTL_SECONDS,
                        voice_id,
                        key_index,
                    )
                return voice_id, key_index

            token = payload.get("next_page_token") if isinstance(payload, dict) else None
            has_more = payload.get("has_more", bool(token)) if isinstance(payload, dict) else False
            if not has_more or not isinstance(token, str) or not token or token in seen_tokens:
                break
            seen_tokens.add(token)
            next_page_token = token

    if last_error is not None:
        raise last_error
    result_index = successful_key_index if successful_key_index is not None else start_index
    return None, result_index


def _elevenlabs_style_settings(style_key: str) -> tuple[float, str]:
    _, stability, delivery_tag = ELEVENLABS_STYLE_PRESETS.get(
        style_key, ELEVENLABS_STYLE_PRESETS[DEFAULT_ELEVENLABS_STYLE]
    )
    return stability, delivery_tag


def _elevenlabs_v4_tagged_text(text: str, style_key: str) -> str:
    _, delivery_tag = _elevenlabs_style_settings(style_key)
    return f"{delivery_tag} {text}" if delivery_tag else text


def _elevenlabs_model_id_for_choice(model_key: str) -> str:
    if model_key == "v3_v2_combined":
        return "eleven_v3"
    if model_key in ELEVENLABS_MODEL_CHOICES:
        model_id = ELEVENLABS_MODEL_CHOICES[model_key][0]
        if model_id:
            return model_id
    return ELEVENLABS_TTS_MODEL


def _elevenlabs_request_text(text: str, style_key: str, model_id: str) -> str:
    if model_id in {"eleven_v4", "eleven_v3"}:
        return _elevenlabs_v4_tagged_text(text, style_key)
    return text


def _elevenlabs_payload_for_model(
    text: str, style_key: str, model_id: str
) -> tuple[dict, str]:
    cleaned_text = normalize_burmese_clone_text(text)
    request_text = _elevenlabs_request_text(cleaned_text, style_key, model_id)
    stability, _delivery_tag = _elevenlabs_style_settings(style_key)
    payload = {
        "text": request_text,
        "model_id": model_id,
        "voice_settings": {
            "stability": stability,
            "similarity_boost": 0.75,
            "use_speaker_boost": True,
        },
    }
    if model_id == "eleven_v4":
        payload["language_code"] = "my"
    return payload, request_text


def elevenlabs_request_character_count(
    text: str,
    style_key: str = DEFAULT_ELEVENLABS_STYLE,
    model_key: str = DEFAULT_ELEVENLABS_MODEL_KEY,
) -> int:
    cleaned_text = normalize_burmese_clone_text(text)
    return sum(
        len(_elevenlabs_request_text(chunk, style_key, _elevenlabs_model_id_for_choice(model_key)))
        for chunk in split_text_for_tts(cleaned_text)
    )


def _generate_elevenlabs_audio(
    text: str, voice_id: str, style_key: str = DEFAULT_ELEVENLABS_STYLE,
    model_key: str = DEFAULT_ELEVENLABS_MODEL_KEY,
) -> tuple[bytes, int]:
    primary_model = _elevenlabs_model_id_for_choice(model_key)
    payload, request_text = _elevenlabs_payload_for_model(text, style_key, primary_model)
    request_url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    request_options = {
        "headers": {"Content-Type": "application/json; charset=utf-8"},
        "params": {"output_format": "mp3_44100_128"},
        "timeout": (15, 120),
    }
    try:
        response, key_index = _elevenlabs_request(
            request_url,
            "tts",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            **request_options,
        )
    except ElevenLabsAPIError as exc:
        if primary_model == ELEVENLABS_TTS_FALLBACK_MODEL or not _elevenlabs_should_fallback_from_model(exc):
            raise
        logger.warning(
            "ElevenLabs model %s is unavailable for this TTS request (%s); retrying with %s.",
            primary_model,
            exc.error_code or exc.error_status or "model incompatibility",
            ELEVENLABS_TTS_FALLBACK_MODEL,
        )
        fallback_payload, request_text = _elevenlabs_payload_for_model(
            text, style_key, ELEVENLABS_TTS_FALLBACK_MODEL
        )
        response, key_index = _elevenlabs_request(
            request_url,
            "tts",
            data=json.dumps(fallback_payload, ensure_ascii=False).encode("utf-8"),
            **request_options,
        )
    if not response.content:
        raise RuntimeError("ElevenLabs returned an empty audio file.")
    record_elevenlabs_usage(ELEVENLABS_API_KEYS[key_index], len(request_text))
    return response.content, key_index


def compile_elevenlabs_to_mp3(
    text: str, voice_id: str, progress_callback=None,
    style_key: str = DEFAULT_ELEVENLABS_STYLE,
    model_key: str = DEFAULT_ELEVENLABS_MODEL_KEY,
) -> tuple[Path, int]:
    cleaned_text = normalize_burmese_clone_text(text)
    chunks = split_text_for_tts(cleaned_text)
    if not chunks:
        raise ValueError("Text contains no speakable lines.")
    master_dir = Path(tempfile.mkdtemp(prefix="telegram-elevenlabs-"))
    segment_paths: list[Path] = []
    last_key_index = 0
    try:
        for index, chunk in enumerate(chunks, start=1):
            if index > 1 and TTS_INTER_SEGMENT_DELAY_SECONDS > 0:
                time.sleep(TTS_INTER_SEGMENT_DELAY_SECONDS)
            audio_bytes, last_key_index = _generate_elevenlabs_audio(
                chunk, voice_id, style_key, model_key
            )
            segment_path = master_dir / f"segment_{index:04d}.mp3"
            segment_path.write_bytes(audio_bytes)
            segment_paths.append(segment_path)
            if progress_callback:
                progress_callback(index, len(chunks))
        output_path = master_dir / "elevenlabs-voiceover.mp3"
        if len(segment_paths) == 1:
            segment_paths[0].replace(output_path)
        else:
            concat_list = master_dir / "concat.txt"
            concat_list.write_text(
                "\n".join(f"file '{path.name}'" for path in segment_paths) + "\n",
                encoding="utf-8",
            )
            subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
                 "-i", str(concat_list), "-c:a", "libmp3lame", "-b:a", "128k", "-vn", str(output_path)],
                check=True,
                timeout=max(120, 30 * len(segment_paths)),
                cwd=master_dir,
            )
        if not output_path.exists() or output_path.stat().st_size == 0:
            raise RuntimeError("FFmpeg produced an empty ElevenLabs MP3.")
        return output_path, last_key_index
    except Exception:
        shutil.rmtree(master_dir, ignore_errors=True)
        raise


def _generate_voice_clone_audio(
    text: str, reference_audio: bytes, reference_transcript: str, speed: str
) -> bytes:
    if not VOICE_CLONE_API_KEY:
        raise VoiceCloneConfigurationError("Voice-cloning API key is not configured")
    synthesis_text = normalize_burmese_clone_text(text, apply_pronunciation_overrides=True)
    cleaned_transcript = clean_voice_clone_transcript(reference_transcript)
    payload = {
        "text": synthesis_text,
        "references": [{"audio": reference_audio, "text": cleaned_transcript}],
        "format": "mp3",
        # Fish's documented number-normalization rules do not include Burmese.
        # Myanmar digits are standardized locally so Fish does not auto-rewrite them.
        "normalize": False,
        "sample_rate": VOICE_CLONE_OUTPUT_SAMPLE_RATE,
        "mp3_bitrate": VOICE_CLONE_OUTPUT_MP3_BITRATE,
        "temperature": VOICE_CLONE_TEMPERATURE,
        "top_p": VOICE_CLONE_TOP_P,
        "repetition_penalty": VOICE_CLONE_REPETITION_PENALTY,
        "prosody": {"speed": VOICE_CLONE_SPEEDS.get(speed, 1.0)},
    }
    response = requests.post(
        f"{VOICE_CLONE_API_BASE_URL}/v1/tts",
        headers={
            "Authorization": f"Bearer {VOICE_CLONE_API_KEY}",
            "Content-Type": "application/msgpack",
            "model": VOICE_CLONE_TTS_MODEL,
        },
        data=msgpack.packb(payload, use_bin_type=True),
        timeout=(15, 120),
    )
    if not response.ok:
        raise VoiceCloneAPIError(response.status_code)
    if not response.content:
        raise RuntimeError("Voice-cloning provider returned empty audio")
    if "json" in response.headers.get("Content-Type", "").lower():
        raise RuntimeError("Voice-cloning provider returned an error instead of audio")
    return response.content


def _transcribe_voice_clone_audio(audio_path: Path) -> str:
    """Transcribe a voice-note input before synthesizing it in the saved reference voice."""
    if not VOICE_CLONE_API_KEY:
        raise VoiceCloneConfigurationError("Voice-cloning API key is not configured")
    mime_type = mimetypes.guess_type(audio_path.name)[0] or "application/octet-stream"
    with audio_path.open("rb") as audio_file:
        response = requests.post(
            f"{VOICE_CLONE_API_BASE_URL}/v1/asr",
            headers={
                "Authorization": f"Bearer {VOICE_CLONE_API_KEY}",
                "model": "transcribe-1-pro",
            },
            data={
                "ignore_timestamps": "true",
                "tag_audio_events": "false",
                "diarize": "false",
            },
            files={"audio": (audio_path.name, audio_file, mime_type)},
            timeout=(15, 120),
        )
    if not response.ok:
        raise VoiceCloneAPIError(response.status_code, operation="asr")
    try:
        result = response.json()
    except ValueError as exc:
        raise RuntimeError("Fish Audio returned an unreadable transcription response") from exc
    transcript = result.get("text") if isinstance(result, dict) else None
    if not isinstance(transcript, str) or not transcript.strip():
        raise ValueError("Fish Audio could not recognize speech in that voice note. Please try a clearer recording.")
    return transcript.strip()


def compile_cloned_voice_to_mp3(
    text: str, reference_audio_path: Path, reference_transcript: str, speed: str
) -> Path:
    chunks = split_text_for_tts(text)
    if not chunks or not any(chunk.strip() for chunk in chunks):
        raise ValueError("Please send non-empty text to synthesize")
    reference_audio = reference_audio_path.read_bytes()
    if not reference_audio or not reference_transcript.strip():
        raise ValueError("The reference audio and its exact transcript are both required")
    master_dir = Path(tempfile.mkdtemp(prefix="telegram-voice-clone-"))
    segment_paths: list[Path] = []
    try:
        for index, chunk in enumerate(chunks, start=1):
            if index > 1 and TTS_INTER_SEGMENT_DELAY_SECONDS > 0:
                time.sleep(TTS_INTER_SEGMENT_DELAY_SECONDS)
            audio_bytes = _generate_voice_clone_audio(
                chunk, reference_audio, reference_transcript, speed
            )
            segment_path = master_dir / f"segment_{index:04d}.mp3"
            segment_path.write_bytes(audio_bytes)
            segment_paths.append(segment_path)
        if len(segment_paths) == 1:
            return segment_paths[0]
        concat_list = master_dir / "concat.txt"
        concat_list.write_text(
            "\n".join(f"file '{path.name}'" for path in segment_paths) + "\n", encoding="utf-8"
        )
        final_path = master_dir / "voice-clone.mp3"
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
             "-i", str(concat_list), "-c:a", "libmp3lame", "-b:a", "192k", "-vn", str(final_path)],
            check=True,
            timeout=max(120, 30 * len(segment_paths)),
            cwd=master_dir,
        )
        if not final_path.exists() or final_path.stat().st_size == 0:
            raise RuntimeError("FFmpeg produced an empty cloned-voice MP3")
        return final_path
    except Exception:
        shutil.rmtree(master_dir, ignore_errors=True)
        raise


def transcode_clone_sample(source_path: Path, target_path: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(source_path),
         "-ac", "1", "-ar", "24000", "-c:a", "pcm_s16le", str(target_path)],
        check=True,
        timeout=30,
    )
    if not target_path.exists() or target_path.stat().st_size == 0:
        raise RuntimeError("Audio conversion produced an empty WAV sample")


def probe_audio_duration(audio_path: Path) -> float | None:
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path)],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return float(result.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def validate_voice_clone_sample_duration(duration: float | int | None) -> None:
    if duration is None:
        raise ValueError(
            "Could not verify the audio duration. Please send a supported clip between "
            f"{VOICE_CLONE_MIN_AUDIO_SECONDS} and {VOICE_CLONE_MAX_AUDIO_SECONDS} seconds long."
        )
    try:
        seconds = float(duration)
    except (TypeError, ValueError):
        seconds = float("nan")
    if not math.isfinite(seconds):
        raise ValueError(
            "Could not verify the audio duration. Please send a supported clip between "
            f"{VOICE_CLONE_MIN_AUDIO_SECONDS} and {VOICE_CLONE_MAX_AUDIO_SECONDS} seconds long."
        )
    if not VOICE_CLONE_MIN_AUDIO_SECONDS <= seconds <= VOICE_CLONE_MAX_AUDIO_SECONDS:
        raise ValueError(
            f"Please send a clip between {VOICE_CLONE_MIN_AUDIO_SECONDS} and "
            f"{VOICE_CLONE_MAX_AUDIO_SECONDS} seconds long."
        )


def validate_voice_clone_conversion_duration(duration: float | int | None) -> None:
    """Voice-note input can be short; only the reference sample requires 10+ seconds."""
    try:
        seconds = float(duration)
    except (TypeError, ValueError):
        seconds = float("nan")
    if not math.isfinite(seconds):
        raise ValueError("Could not verify the voice-note duration. Please send a supported audio clip.")
    if not 1 <= seconds <= VOICE_CLONE_MAX_AUDIO_SECONDS:
        raise ValueError(
            f"Please send a voice note between 1 and {VOICE_CLONE_MAX_AUDIO_SECONDS} seconds long."
        )


def validate_elevenlabs_sample_duration(duration: float | int | None) -> None:
    try:
        seconds = float(duration)
    except (TypeError, ValueError):
        seconds = float("nan")
    if not math.isfinite(seconds):
        raise ValueError("Could not verify the audio duration. Please send a supported audio clip.")
    if not ELEVENLABS_MIN_AUDIO_SECONDS <= seconds <= ELEVENLABS_MAX_AUDIO_SECONDS:
        raise ValueError(
            f"Please send a clear sample between {ELEVENLABS_MIN_AUDIO_SECONDS} and "
            f"{ELEVENLABS_MAX_AUDIO_SECONDS} seconds. For best results, use about 1–2 minutes."
        )


def clear_voice_clone_session(user_data: dict) -> None:
    sample_path = user_data.pop("voice_clone_sample_path", None)
    for key in (
        "voice_clone_pending_audio",
        "voice_clone_pending_transcript",
        "voice_clone_transcript",
        "voice_clone_model_id",
    ):
        user_data.pop(key, None)
    if sample_path:
        shutil.rmtree(Path(sample_path).parent, ignore_errors=True)


def clone_audio_attachment(message):
    if message.voice:
        return message.voice, "telegram-voice.opus", message.voice.duration, None
    attachment = message.audio or message.document
    if not attachment:
        return None, None, None, "Please send a Telegram voice note or an MP3, WAV, M4A, or Opus audio file."
    filename = getattr(attachment, "file_name", None) or ""
    mime_type = (getattr(attachment, "mime_type", None) or "").lower()
    suffix = Path(filename).suffix.lower()
    if not suffix:
        suffix = {
            "audio/mpeg": ".mp3",
            "audio/mp3": ".mp3",
            "audio/wav": ".wav",
            "audio/x-wav": ".wav",
            "audio/mp4": ".m4a",
            "audio/ogg": ".opus",
            "audio/opus": ".opus",
        }.get(mime_type, "")
    if suffix not in VOICE_CLONE_AUDIO_SUFFIXES:
        return None, None, None, "Unsupported audio format. Send a voice note, MP3, WAV, M4A, or Opus file."
    safe_suffix = ".opus" if suffix in {".ogg", ".oga"} else suffix
    duration = getattr(attachment, "duration", None)
    return attachment, f"voice-sample{safe_suffix}", duration, None


def _build_gemini_tts_payload(
    text: str, voice: str, speed: str, style: str, model: str
) -> dict:
    delivery = f"{STYLE_PROMPTS[style]}; {SPEEDS[speed]}"
    return {
        "model": model,
        "input": [
            {
                "type": "user_input",
                "content": [
                    {
                        "type": "text",
                        "text": text,
                        "annotations": [
                            {"type": "speech_metadata", "style": delivery}
                        ],
                    }
                ],
            }
        ],
        "response_format": {"type": "audio"},
        "generation_config": {"speech_config": [{"voice": voice}]},
    }


def _extract_interaction_audio_base64(data: dict) -> str | None:
    output_audio = data.get("output_audio")
    if isinstance(output_audio, dict) and isinstance(output_audio.get("data"), str):
        return output_audio["data"]

    steps = data.get("steps", [])
    if not isinstance(steps, list):
        return None
    for step in steps:
        if not isinstance(step, dict):
            continue
        content = step.get("content", [])
        if isinstance(content, dict):
            content = [content]
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("data"), str):
                return block["data"]
    return None


def _generate_audio_base64(
    text: str,
    voice: str,
    model: str,
    speed: str,
    style: str,
    api_key: str | None = None,
) -> str:
    payload = _build_gemini_tts_payload(text, voice, speed, style, model)
    headers = {"x-goog-api-key": api_key or GEMINI_API_KEY}
    try:
        res = requests.post(
            GEMINI_INTERACTIONS_URL, headers=headers, json=payload, timeout=60
        )
    except requests.exceptions.Timeout as exc:
        raise GeminiTTSRequestError("timed out") from exc
    except requests.exceptions.ConnectionError as exc:
        raise GeminiTTSRequestError("could not connect") from exc
    except requests.exceptions.RequestException as exc:
        raise GeminiTTSRequestError("failed due to a network error") from exc
    if not res.ok:
        raise GeminiTTSAPIError(res.status_code, model, res.text)

    try:
        data = res.json()
    except ValueError as exc:
        raise RuntimeError(f"Gemini returned an invalid JSON response ({model}).") from exc

    if not isinstance(data, dict):
        raise RuntimeError(f"Unexpected API response structure from Gemini ({model}).")
    audio_data = _extract_interaction_audio_base64(data)
    if audio_data:
        return audio_data
    raise RuntimeError(f"No audio data returned in Gemini Interactions response ({model}).")


def generate_audio_segment(text: str, voice: str, speed: str, style: str) -> bytes:
    api_keys = GEMINI_API_KEYS or ([GEMINI_API_KEY] if GEMINI_API_KEY else [])
    if not api_keys:
        raise RuntimeError("GEMINI_API_KEY is not configured.")

    models_to_try = [GEMINI_MODEL]
    if GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL != GEMINI_MODEL:
        models_to_try.append(GEMINI_FALLBACK_MODEL)

    last_exception = None
    for key_index, api_key in enumerate(api_keys):
        for model_index, attempt_model in enumerate(models_to_try):
            model_exception = None
            for attempt in range(1, TTS_FALLBACK_RETRIES + 1):
                try:
                    b64_str = _generate_audio_base64(
                        text, voice, attempt_model, speed, style, api_key
                    )
                    return base64.b64decode(b64_str)
                except GeminiTTSAPIError as exc:
                    last_exception = model_exception = exc
                    if not _gemini_should_fallback(exc):
                        logger.error(
                            "API Error %d on %s: %s", exc.status_code, attempt_model, exc.body[:200]
                        )
                        break
                    logger.warning(
                        "Gemini quota/transient response on %s with key slot %d "
                        "(attempt %d/%d; status=%s; provider=%s).",
                        attempt_model,
                        key_index + 1,
                        attempt,
                        TTS_FALLBACK_RETRIES,
                        getattr(exc, "status_code", "request"),
                        _gemini_sanitize_error_body(getattr(exc, "body", "")),
                    )
                    if attempt < TTS_FALLBACK_RETRIES and _gemini_should_retry_same_model(exc):
                        time.sleep(TTS_RETRY_BACKOFF_SECONDS * attempt)
                except Exception as exc:
                    last_exception = model_exception = exc
                    logger.error(
                        "Unexpected error generating audio with %s: %s", attempt_model, str(exc)
                    )
                    break

            if (
                model_exception is not None
                and model_index + 1 < len(models_to_try)
                and _gemini_should_fallback(model_exception)
            ):
                logger.warning(
                    "Gemini model %s failed; silently retrying with %s.",
                    attempt_model,
                    models_to_try[model_index + 1],
                )
                continue
            if model_exception is None or not _gemini_should_fallback(model_exception):
                break

        if (
            last_exception is not None
            and _gemini_should_fallback(last_exception)
            and key_index + 1 < len(api_keys)
        ):
            logger.warning(
                "Gemini models exhausted for key slot %d; silently rotating to key slot %d.",
                key_index + 1,
                key_index + 2,
            )
            continue
        break

    if last_exception:
        raise last_exception
    raise RuntimeError("Failed to generate audio segment.")


def _safe_unicode_cut(text: str, max_length: int) -> int:
    """Choose a chunk boundary that does not strand Burmese combining marks."""
    cut = min(max_length, len(text))
    while cut > 0 and cut < len(text) and (
        unicodedata.category(text[cut]).startswith("M")
        or text[cut] == "\u200d"
        or text[cut - 1] in {"\u1039", "\u200d"}
    ):
        cut -= 1
    if cut == 0:
        cut = min(max_length, len(text))
        while cut < len(text) and (
            unicodedata.category(text[cut]).startswith("M")
            or text[cut] == "\u200d"
            or text[cut - 1] in {"\u1039", "\u200d"}
        ):
            cut += 1
    return cut


def split_text_for_tts(text: str, max_chunk_len: int = 800) -> list[str]:
    """Split text at Burmese/Latin sentence, word, or safe Unicode boundaries."""
    if max_chunk_len < 1:
        raise ValueError("max_chunk_len must be positive")
    text = text.strip()
    if not text:
        return []

    pieces = re.split(r"(?<=[.!?။၊！？])\s+|\n+", text)
    chunks: list[str] = []
    current = ""
    for piece in pieces:
        piece = piece.strip()
        if not piece:
            continue
        while len(piece) > max_chunk_len:
            room = max_chunk_len - len(current) - (1 if current else 0)
            if room <= 0:
                chunks.append(current)
                current = ""
                room = max_chunk_len
            cut = piece.rfind(" ", 0, room + 1)
            if cut > 0:
                part, piece = piece[:cut].rstrip(), piece[cut:].lstrip()
            else:
                cut = _safe_unicode_cut(piece, room)
                part, piece = piece[:cut], piece[cut:]
            combined = f"{current} {part}".strip() if current else part
            if combined:
                chunks.append(combined)
            current = ""
        if current and len(current) + 1 + len(piece) > max_chunk_len:
            chunks.append(current)
            current = ""
        current = f"{current} {piece}".strip() if current else piece

    if current:
        chunks.append(current)
    return chunks


SPEAKER_LABEL_RE = re.compile(
    r"^\s*(?:\[\s*)?(?P<label>[^:：\[\]\n]{1,60})(?:\s*\])?\s*[:：]\s*(?P<text>.+)$",
    re.IGNORECASE,
)


def parse_script(text: str) -> list[tuple[str, str]]:
    """Parse English or Burmese speaker labels as routing metadata, not spoken text."""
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
            current_lines.append(match.group("text").strip())
        else:
            current_lines.append(line)
    flush()
    if not segments and text.strip():
        return [("Narrator", text.strip())]
    return segments


def voice_for_speaker(label: str, speaker_order: list[str]) -> str:
    """Choose a stable prebuilt voice by narrator/role hints, then speaker order."""
    normalized = label.lower()
    if normalized in {"narrator", "host"} or "ဇာတ်ကြောင်း" in normalized:
        return current_voice
    female_hints = (
        "female", "woman", "girl", "mother", "wife", "မိန်း", "မင်းသမီး", "အမေ", "အမျိုးသမီး"
    )
    male_hints = ("male", "man", "boy", "father", "husband", "ကျွန်တော်", "အမျိုးသား")
    if any(hint in normalized for hint in female_hints):
        return "Kore"
    if any(hint in normalized for hint in male_hints):
        return "Puck"
    dialogue_speakers = [
        speaker for speaker in speaker_order
        if speaker.lower() not in {"narrator", "host"} and "ဇာတ်ကြောင်း" not in speaker
    ]
    ordinal = dialogue_speakers.index(label) if label in dialogue_speakers else len(dialogue_speakers)
    return "Puck" if ordinal % 2 == 0 else "Kore"


def expand_script_segments(text: str) -> list[tuple[str, str, str]]:
    """Return role-labeled, size-bounded (speaker, transcript, voice) segments."""
    parsed = parse_script(text)
    speaker_order = list(dict.fromkeys(speaker for speaker, _ in parsed))
    expanded: list[tuple[str, str, str]] = []
    for speaker, block in parsed:
        assigned_voice = voice_for_speaker(speaker, speaker_order)
        expanded.extend(
            (speaker, chunk, assigned_voice)
            for chunk in split_text_for_tts(block)
        )
    return expanded


def compile_script_to_mp3(
    text: str,
    voice_mode: str,
    speed: str,
    style: str,
    progress_callback=None,
    prepared_segments: list[tuple[str, str, str]] | None = None,
) -> Path:
    if prepared_segments is not None:
        segments = prepared_segments
    elif voice_mode == "single":
        segments = [("Narrator", chunk, current_voice) for chunk in split_text_for_tts(text)]
    else:
        segments = expand_script_segments(text)
    if not segments:
        raise ValueError("Text contains no speakable lines.")

    master_dir = Path(tempfile.mkdtemp(prefix="telegram-tts-"))
    segment_paths: list[Path] = []
    try:
        for idx, (speaker, speech_text, voice_name) in enumerate(segments, start=1):
            if idx > 1 and TTS_INTER_SEGMENT_DELAY_SECONDS > 0:
                time.sleep(TTS_INTER_SEGMENT_DELAY_SECONDS)
            wav_path = master_dir / f"segment_{idx:04d}.wav"
            mp3_path = master_dir / f"segment_{idx:04d}.mp3"
            wav_path.write_bytes(generate_audio_segment(speech_text, voice_name, speed, style))
            subprocess.run(
                [
                    "ffmpeg", "-y", "-loglevel", "error", "-i", str(wav_path),
                    "-vn", "-c:a", "libmp3lame", "-b:a", "192k", str(mp3_path),
                ],
                check=True,
                timeout=90,
            )
            if not mp3_path.exists() or mp3_path.stat().st_size == 0:
                raise RuntimeError(f"FFmpeg produced an empty MP3 for segment {idx}.")
            segment_paths.append(mp3_path)
            if progress_callback:
                progress_callback(idx, len(segments))

        final_name = "voiceover.mp3" if voice_mode == "multi" else "generated_speech.mp3"
        final_mp3 = master_dir / final_name
        if len(segment_paths) == 1:
            segment_paths[0].replace(final_mp3)
        else:
            concat_list = master_dir / "concat.txt"
            concat_list.write_text(
                "\n".join(f"file '{path.name}'" for path in segment_paths) + "\n",
                encoding="utf-8",
            )
            subprocess.run(
                [
                    "ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
                    "-i", str(concat_list), "-c:a", "libmp3lame", "-b:a", "192k",
                    "-vn", str(final_mp3),
                ],
                check=True,
                timeout=max(120, 30 * len(segment_paths)),
                cwd=master_dir,
            )
        if not final_mp3.exists() or final_mp3.stat().st_size == 0:
            raise RuntimeError("FFmpeg produced an empty combined MP3 file.")
        return final_mp3
    except Exception:
        shutil.rmtree(master_dir, ignore_errors=True)
        raise


def convert_to_voice_note(mp3_path: Path) -> Path:
    ogg_path = mp3_path.with_suffix(".ogg")
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error",
            "-i", str(mp3_path),
            "-c:a", "libopus", "-b:a", "32k",
            str(ogg_path)
        ],
        check=True,
        timeout=30,
    )
    return ogg_path


VOICE_PREVIEW_TEXT = "မင်္ဂလာပါ၊ ဒီအသံနဲ့ မြန်မာ Movie Recap ကို နားထောင်ကြည့်ပါ။"


def _convert_preview_wav_to_mp3(wav_path: Path, mp3_path: Path) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error", "-i", str(wav_path),
            "-vn", "-c:a", "libmp3lame", "-b:a", "128k", str(mp3_path),
        ],
        check=True,
        timeout=30,
    )
    if not mp3_path.exists() or mp3_path.stat().st_size == 0:
        raise RuntimeError("Preview conversion produced an empty MP3")


async def send_voice_preview(message, voice: str) -> None:
    """Synthesize one short preview for an explicitly selected voice."""
    preview_dir = Path(tempfile.mkdtemp(prefix="gemini-voice-preview-"))
    wav_path = preview_dir / "voice-preview.wav"
    mp3_path = preview_dir / f"{voice}-burmese-preview.mp3"
    status = await message.reply_text(f"{voice} Burmese voice preview is generating…")
    try:
        # Reuse the ordinary Gemini model/fallback/retry path with snapshots only.
        preview_speed = current_speed
        preview_style = current_style
        wav_bytes = await asyncio.to_thread(
            generate_audio_segment,
            VOICE_PREVIEW_TEXT,
            voice,
            preview_speed,
            preview_style,
        )
        wav_path.write_bytes(wav_bytes)
        await asyncio.to_thread(_convert_preview_wav_to_mp3, wav_path, mp3_path)

        voice_note_path = None
        try:
            voice_note_path = await asyncio.to_thread(convert_to_voice_note, mp3_path)
        except Exception as exc:
            logger.info("Preview voice-note conversion unavailable (%s); using MP3 fallback.", type(exc).__name__)

        sent_voice_note = False
        if voice_note_path:
            try:
                with voice_note_path.open("rb") as audio_file:
                    await message.reply_voice(
                        voice=audio_file,
                        caption=f"{voice} Burmese voice preview",
                    )
                sent_voice_note = True
            except Exception as exc:
                logger.info("Preview voice-note delivery unavailable (%s); using MP3 fallback.", type(exc).__name__)

        if not sent_voice_note:
            try:
                with mp3_path.open("rb") as audio_file:
                    if not hasattr(message, "reply_audio"):
                        raise AttributeError("Audio attachments are unavailable")
                    await message.reply_audio(
                        audio=audio_file,
                        title=f"{voice} Burmese voice preview",
                        caption=f"{voice} Burmese voice preview",
                    )
            except Exception as exc:
                logger.info("Preview audio delivery unavailable (%s); using MP3 document fallback.", type(exc).__name__)
                with mp3_path.open("rb") as audio_file:
                    await message.reply_document(
                        document=audio_file,
                        filename=mp3_path.name,
                        caption=f"{voice} Burmese voice preview",
                    )
        await status.edit_text(f"{voice} voice preview sent.")
    except Exception as exc:
        logger.warning("Gemini voice preview failed (%s).", type(exc).__name__)
        await status.edit_text("အသံနမူနာကို ယခုဖန်တီးမရသေးပါ။ ခဏကြာပြီး ပြန်စမ်းကြည့်ပါ။")
    finally:
        shutil.rmtree(preview_dir, ignore_errors=True)


def tts_failure_message(exc: Exception) -> str:
    if isinstance(exc, VoiceCloneConfigurationError):
        return "Voice cloning is not configured. Add FISH_AUDIO_API_KEY in Render Environment; VOICE_CLONE_API_KEY and FISH_API_KEY remain accepted aliases. Do not send API keys in Telegram."
    if isinstance(exc, GeminiTTSRequestError):
        return f"Gemini TTS request {exc.reason}. Please try again in a few minutes."
    if isinstance(exc, VoiceCloneAPIError):
        if exc.status_code in {401, 403}:
            return "The Fish Audio API key is missing, invalid, or lacks access. Check FISH_AUDIO_API_KEY in Render Environment."
        if exc.status_code == 402:
            return "Fish Audio reports that no credit is available for this request. Check the provider account or wait for its allowance to return."
        if exc.status_code == 429:
            return "The voice-cloning provider's free-tier quota or rate limit has been reached. Please wait and try again later."
        if exc.status_code in {500, 502, 503, 504}:
            return "The voice-cloning provider is temporarily busy. Please try again in a few minutes."
        if exc.status_code == 413:
            return "The voice sample is too large for the provider. Send a shorter or smaller audio clip."
        if exc.status_code == 400:
            if exc.operation == "asr":
                return "Fish Audio could not process this voice note. Send a clear audio clip in MP3, WAV, M4A, or Opus format."
            return "The provider rejected this sample or request. Use a clear, single-speaker clip of at least 10 seconds in MP3, WAV, M4A, or Opus format."
        return "The voice-cloning API request failed. Please check the provider settings and try again."
    if isinstance(exc, requests.exceptions.Timeout):
        return "The voice-cloning provider timed out. Try a shorter voice note or text, then retry in a few minutes."
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "Could not connect to the voice-cloning provider. Please try again in a few minutes."
    if isinstance(exc, requests.exceptions.RequestException):
        return "The voice-cloning provider request failed. Please try again in a few minutes."
    if isinstance(exc, GeminiTTSAPIError):
        if exc.status_code == 429:
            return (
                f"Gemini primary and fallback TTS models were rate-limited; "
                f"the last model ({exc.model}) returned HTTP 429.\n\n"
                "Suggestions:\n"
                "• Wait a minute and try again.\n"
                "• Check your Google AI Studio quota limits."
            )
        if exc.status_code == 400:
            return (
                "Gemini rejected the text-to-speech request (HTTP 400). "
                "Please retry; if it repeats, contact the bot owner."
            )
        return f"Gemini API returned error code {exc.status_code}."
    return f"Failed to generate speech: {str(exc)}"


def elevenlabs_failure_message(exc: Exception) -> str:
    if isinstance(exc, ElevenLabsConfigurationError):
        return "ElevenLabs key မထည့်ရသေးပါ။ Render Environment တွင် ELEVENLABS_API_KEYS (comma-separated) သို့မဟုတ် ELEVENLABS_API_KEY ကို ထည့်ပါ။ Key များကို Telegram chat ထဲ မပို့ပါနှင့်။"
    if isinstance(exc, ElevenLabsAPIError):
        code = exc.error_code.replace("-", "_")
        status = exc.error_status.replace("-", "_")
        if _elevenlabs_is_quota_error(exc):
            return "ElevenLabs account ၏ credit/quota မလုံလောက်ပါ။ Key pool ထဲက key များကို တစ်ကြိမ်စီ စမ်းပြီးပါပြီ။ Key အများအပြားသည် account တစ်ခုတည်းနှင့် quota မျှဝေနိုင်ကြောင်း သတိပြုပါ။"
        if exc.status_code == 402:
            provider_status = _elevenlabs_sanitize_provider_detail(exc.error_status) or "unavailable"
            provider_code = _elevenlabs_sanitize_provider_detail(exc.error_code) or "unavailable"
            detail = f"provider status={provider_status}; code={provider_code}"
            if {status, code} & {"insufficient_credits", "payment_required"}:
                return (
                    f"ElevenLabs account credits/payment are unavailable ({detail}). "
                    "Check the ElevenLabs subscription, credits, and billing status."
                )
            if {status, code} & {"subscription_required", "model_access_denied", "feature_not_available"}:
                return (
                    f"ElevenLabs model/subscription entitlement is unavailable ({detail}). "
                    "The selected model may require a different plan; a compatibility model was attempted when eligible."
                )
            if not exc.error_status and not exc.error_code:
                detail = "provider status/code unavailable (empty or non-JSON response body)"
            return f"ElevenLabs returned HTTP 402 ({detail}). Check the provider account and model access."
        if exc.error_status == "missing_permissions" or code == "missing_permissions":
            if exc.operation == "voice catalog":
                return "ElevenLabs Voices (read) permission မရှိပါ။ ယခင်ရွေးထားသော explicit voice_id ရှိပါက catalog ကို မလိုဘဲ direct Text-to-Speech ကို စမ်းသုံးနိုင်သည်။ API key permissions ကိုလည်း စစ်ဆေးပါ။"
            return "ElevenLabs Text-to-Speech permission မရှိပါ။ API key ထဲတွင် Text to Speech permission ဖွင့်ထားကြောင်း စစ်ဆေးပါ။"
        if code == "invalid_api_key" or exc.error_status == "invalid_api_key":
            return "ElevenLabs API key ကို အတည်မပြုနိုင်ပါ။ Render Environment ထဲရှိ key ကို စစ်ဆေးပါ။ ဤအမှားသည် quota ပြည့်ခြင်း မဟုတ်ပါ။"
        if exc.status_code == 401:
            return "ElevenLabs API key သို့မဟုတ် permission ကို အတည်ပြုမရပါ (HTTP 401)။ ဤအမှားတစ်ခုတည်းကြောင့် quota ပြည့်သည်ဟု မဆိုလိုပါ။"
        if exc.status_code == 403:
            return "ElevenLabs TTS API permission မရှိပါ။ Render Environment ထဲရှိ API key permission နှင့် account access ကို စစ်ဆေးပါ။"
        if exc.status_code == 429:
            return "ElevenLabs rate/concurrency limit သို့မဟုတ် service busy ဖြစ်နေပါသည်။ တူညီသော subscription key များလဲခြင်းဖြင့် limit ကို မကျော်နိုင်ပါ။ ခဏစောင့်ပြီး ထပ်စမ်းပါ။"
        if code == "max_character_limit_exceeded":
            return "ဤ TTS request သည် မော်ဒယ်၏ စာလုံးအများဆုံးကန့်သတ်ချက်ကို ကျော်နေပါသည်။ စာသားကို ပိုတိုအောင် ခွဲပို့ပါ။"
        if code in {"feature_not_available", "model_not_found", "model_not_supported", "unsupported_model", "model_unavailable"}:
            return "ElevenLabs မော်ဒယ်/endpoint ကို ဤ key သို့မဟုတ် account တွင် မရနိုင်ပါ။ Bot သည် explicit model-unavailability အမှားတွင်သာ compatibility model ကို တစ်ကြိမ်စမ်းမည်။"
        return f"ElevenLabs API request မအောင်မြင်ပါ (HTTP {exc.status_code})။ Key permission နှင့် provider status ကို စစ်ဆေးပြီး ပြန်စမ်းပါ။"
    if isinstance(exc, requests.exceptions.Timeout):
        return "ElevenLabs တုံ့ပြန်မှု နောက်ကျနေပါသည်။ ခဏကြာပြီး ပြန်စမ်းပါ။"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "ElevenLabs သို့ ချိတ်ဆက်မရပါ။ ခဏကြာပြီး ပြန်စမ်းပါ။"
    if isinstance(exc, requests.exceptions.RequestException):
        return "ElevenLabs request မအောင်မြင်ပါ။ ခဏကြာပြီး ပြန်စမ်းပါ။"
    if isinstance(exc, ValueError):
        return str(exc)
    return "ElevenLabs TTS မအောင်မြင်ပါ။ ခဏကြာပြီး ပြန်စမ်းပါ။"


def fish_clone_prompt() -> str:
    return (
        "Fish Audio voice ကို စတင် clone လုပ်ရန် ကိုယ်ပိုင်အသံ သို့မဟုတ် clone လုပ်ခွင့်ရထားသော "
        "အသံတစ်ခု၏ Telegram voice note သို့မဟုတ် MP3/WAV/M4A/Opus clip ကို ပို့ပါ။ "
        f"ကြာချိန် {VOICE_CLONE_MIN_AUDIO_SECONDS}–{VOICE_CLONE_MAX_AUDIO_SECONDS} seconds နှင့် "
        f"အရွယ်အစား {VOICE_CLONE_MAX_UPLOAD_MB} MB အောက် ဖြစ်ရပါမည်။ အကောင်းဆုံးရလဒ်အတွက် "
        "15–30 seconds, one speaker, steady natural voice, and very little background noise ကို ရွေးပါ။ "
        "Sample ပြီးနောက် အမှန်တကယ်ကြားရသော စကားလုံးများကို exact word-for-word transcript အဖြစ် ပို့ပါ။ "
        "Setup ပြီးနောက် text သို့မဟုတ် Burmese voice note ပို့နိုင်ပါသည်။ ရပ်ရန် သို့မဟုတ် engine ပြောင်းရန် "
        "/start ကိုနှိပ်ပြီး မီနူးမှ အခြား engine ကို ရွေးပါ။"
    )


def begin_fish_clone_setup(user_data: dict) -> str:
    select_engine(user_data, "fish")
    clear_voice_clone_session(user_data)
    if not VOICE_CLONE_API_KEY:
        return "Fish Audio ကို မပြင်ဆင်ရသေးပါ။ Render Environment တွင် FISH_AUDIO_API_KEY ထည့်ပါ။"
    user_data["voice_clone_pending_audio"] = True
    return fish_clone_prompt()




def help_guide_text() -> str:
    return (
        "<b>အသုံးပြုပုံ</b>\n"
        "• Gemini TTS: Gemini 30-voice, style, speed နှင့် single/multi-speaker များကို အသုံးပြုပါ။\n"
        "• ElevenLabs Text-To-Speech (TTS): voice နှင့် optional movie delivery cue ကိုရွေးပြီး text ပို့ပါ။ Eleven v4 သည် Burmese ကို support လုပ်သော်လည်း အသံထွက်သည် voice နှင့်စာသားအလိုက် ကွာခြားနိုင်ပါသည်။\n"
        "• Fish Audio: အသံနမူနာနှင့် တိကျသော transcript ပေးပါ။ Voice note ကို စာသားအဖြစ် ပြောင်းပြီးမှ clone အသံဖြင့် ပြန်ဖန်တီးမည်။\n"
        "• Usage Stats သည် ElevenLabs အသုံးပြုမှု၏ bot-local estimate သာဖြစ်ပြီး provider ၏ real-time balance မဟုတ်ပါ။\n"
        "• /start သည် မီနူးကို ပြန်ဖွင့်သည်။ /clonevoice နှင့် /cancelclone legacy command များလည်း အလုပ်လုပ်နေဆဲဖြစ်သည်။"
    )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        await reject_unauthorized(update)
        return
    if update.message:
        await update.message.reply_text(
            welcome_text(active_engine(context.user_data)),
            reply_markup=main_menu_keyboard(),
            parse_mode="HTML"
        )


async def setvoice_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        await reject_unauthorized(update)
        return
    if update.message:
        await update.message.reply_text(
            voice_menu_text(),
            reply_markup=voice_keyboard(),
            parse_mode="HTML",
        )


async def setstyle_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        await reject_unauthorized(update)
        return
    if update.message:
        await update.message.reply_text(
            style_menu_text(),
            reply_markup=style_keyboard(),
            parse_mode="HTML",
        )


async def setspeed_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        await reject_unauthorized(update)
        return
    keyboard = []
    for spd_key, spd_label in SPEED_LABELS.items():
        keyboard.append([InlineKeyboardButton(spd_label, callback_data=f"speed:{spd_key}")])
    keyboard.append([InlineKeyboardButton("« Back to Settings", callback_data="menu:main")])
    if update.message:
        await update.message.reply_text("Select speed:", reply_markup=InlineKeyboardMarkup(keyboard))


async def clonevoice_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        await reject_unauthorized(update)
        return
    if not update.message:
        return
    await update.message.reply_text(begin_fish_clone_setup(context.user_data))


async def cancelclone_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        await reject_unauthorized(update)
        return
    clear_voice_clone_session(context.user_data)
    clear_legacy_elevenlabs_clone_state(context.user_data)
    context.user_data.pop("active_tts_engine", None)
    if update.message:
        await update.message.reply_text(
            "Clone mode is off. Local sample/session state was cleared. New text uses the existing Gemini TTS behavior."
        )


async def _handle_voice_clone_conversion(
    update: Update, context: ContextTypes.DEFAULT_TYPE, attachment, upload_name: str
) -> None:
    message = update.message
    if not message:
        return
    max_bytes = VOICE_CLONE_MAX_UPLOAD_MB * 1024 * 1024
    temp_dir = Path(tempfile.mkdtemp(prefix="telegram-clone-conversion-"))
    source_path = temp_dir / upload_name
    audio_path = None
    voice_note_path = None
    progress_task = None
    status_message = await message.reply_text(
        "Transcribing your Burmese voice note, then synthesizing the recognized words in your saved cloned voice…"
    )
    try:
        telegram_file = await context.bot.get_file(attachment.file_id)
        await telegram_file.download_to_drive(custom_path=str(source_path))
        if not source_path.exists() or source_path.stat().st_size == 0:
            raise RuntimeError("Telegram returned an empty audio file")
        if source_path.stat().st_size > max_bytes:
            raise ValueError(f"The downloaded file exceeds the {VOICE_CLONE_MAX_UPLOAD_MB} MB limit")
        validate_voice_clone_conversion_duration(await asyncio.to_thread(probe_audio_duration, source_path))
        progress_task = asyncio.create_task(
            animate_progress(status_message, "Transcribing and generating cloned-voice audio")
        )
        await message.chat.send_action(ChatAction.UPLOAD_DOCUMENT)
        recognized_text = await asyncio.to_thread(_transcribe_voice_clone_audio, source_path)
        recognized_text = normalize_burmese_clone_text(recognized_text)
        if len(recognized_text) > MAX_TEXT_LENGTH:
            raise ValueError(
                f"The recognized speech is too long ({len(recognized_text)} characters). "
                f"Maximum limit is {MAX_TEXT_LENGTH}."
            )
        reference_path = Path(context.user_data["voice_clone_sample_path"])
        reference_transcript = context.user_data["voice_clone_transcript"]
        if not reference_path.exists():
            clear_voice_clone_session(context.user_data)
            raise ValueError("The temporary reference sample expired. Choose Fish Audio from /start and upload it again.")
        audio_path = await asyncio.to_thread(
            compile_cloned_voice_to_mp3,
            recognized_text,
            reference_path,
            reference_transcript,
            current_speed,
        )
        progress_task.cancel()
        await asyncio.gather(progress_task, return_exceptions=True)
        progress_task = None
        try:
            voice_note_path = await asyncio.to_thread(convert_to_voice_note, audio_path)
        except Exception:
            logger.exception("Could not convert cloned MP3 from voice-note input; sending the MP3 only.")
        voice_note_sent = False
        if voice_note_path:
            try:
                with voice_note_path.open("rb") as voice_note_file:
                    await message.reply_voice(
                        voice=voice_note_file,
                        caption="Recognized speech synthesized with your cloned voice",
                    )
                voice_note_sent = True
            except Exception:
                logger.exception("Could not deliver converted voice note; sending the MP3 document instead.")
        with audio_path.open("rb") as audio_file:
            await message.reply_document(
                document=audio_file,
                filename="cloned-voice-converted.mp3",
                caption="Recognized speech synthesized with your cloned voice",
            )
        result_text = (
            "Voice note re-spoken in your cloned voice"
            if voice_note_sent
            else "Cloned MP3 sent. Telegram voice-note format was unavailable"
        )
        await status_message.edit_text(f"{result_text}... {progress_bar(100)}")
    except Exception as exc:
        if isinstance(exc, VoiceCloneAPIError):
            logger.exception("Fish Audio voice-note conversion failed with HTTP %s.", exc.status_code)
        else:
            logger.exception("Fish Audio voice-note conversion failed (%s).", type(exc).__name__)
        await status_message.edit_text(
            f"Voice-note processing failed... {progress_bar(100)}\n{tts_failure_message(exc)}"
        )
    finally:
        if progress_task:
            progress_task.cancel()
            await asyncio.gather(progress_task, return_exceptions=True)
        if audio_path:
            shutil.rmtree(audio_path.parent, ignore_errors=True)
        shutil.rmtree(temp_dir, ignore_errors=True)




async def clone_audio_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        await reject_unauthorized(update)
        return
    message = update.message
    if not message:
        return
    if active_engine(context.user_data) == "elevenlabs":
        await message.reply_text(
            "ElevenLabs TTS accepts text only. For free voice cloning, select Fish Audio Voice Engine from /start."
        )
        return
    if not context.user_data.get("voice_clone_pending_audio"):
        if context.user_data.get("voice_clone_pending_transcript"):
            await message.reply_text("Please send the exact transcript of your reference sample first.")
            return
        if context.user_data.get("voice_clone_sample_path") and context.user_data.get("voice_clone_transcript"):
            if not VOICE_CLONE_API_KEY:
                await message.reply_text(tts_failure_message(VoiceCloneConfigurationError("missing key")))
                return
            attachment, upload_name, duration, error = clone_audio_attachment(message)
            if error:
                await message.reply_text(error)
                return
            max_bytes = VOICE_CLONE_MAX_UPLOAD_MB * 1024 * 1024
            if attachment.file_size and attachment.file_size > max_bytes:
                await message.reply_text(f"That file is too large. The current limit is {VOICE_CLONE_MAX_UPLOAD_MB} MB.")
                return
            if duration is not None:
                try:
                    validate_voice_clone_conversion_duration(duration)
                except ValueError as exc:
                    await message.reply_text(str(exc))
                    return
            await _handle_voice_clone_conversion(update, context, attachment, upload_name)
            return
        await handle_other_message(update, context)
        return
    if not VOICE_CLONE_API_KEY:
        context.user_data.pop("voice_clone_pending_audio", None)
        await message.reply_text(tts_failure_message(VoiceCloneConfigurationError("missing key")))
        return
    attachment, upload_name, duration, error = clone_audio_attachment(message)
    if error:
        await message.reply_text(error)
        return
    max_bytes = VOICE_CLONE_MAX_UPLOAD_MB * 1024 * 1024
    if attachment.file_size and attachment.file_size > max_bytes:
        await message.reply_text(f"That file is too large. The current limit is {VOICE_CLONE_MAX_UPLOAD_MB} MB.")
        return
    if duration is not None:
        try:
            validate_voice_clone_sample_duration(duration)
        except ValueError as exc:
            await message.reply_text(str(exc))
            return

    temp_dir = Path(tempfile.mkdtemp(prefix="telegram-clone-upload-"))
    source_path = temp_dir / upload_name
    sample_path = temp_dir / "reference.wav"
    keep_sample = False
    status_message = await message.reply_text("Receiving the sample and preparing it for instant voice cloning…")
    try:
        telegram_file = await context.bot.get_file(attachment.file_id)
        await telegram_file.download_to_drive(custom_path=str(source_path))
        if not source_path.exists() or source_path.stat().st_size == 0:
            raise RuntimeError("Telegram returned an empty audio file")
        if source_path.stat().st_size > max_bytes:
            raise ValueError(f"The downloaded file exceeds the {VOICE_CLONE_MAX_UPLOAD_MB} MB limit")
        measured_duration = await asyncio.to_thread(probe_audio_duration, source_path)
        validate_voice_clone_sample_duration(measured_duration)
        await asyncio.to_thread(transcode_clone_sample, source_path, sample_path)
        source_path.unlink(missing_ok=True)
        clear_voice_clone_session(context.user_data)
        context.user_data["voice_clone_sample_path"] = str(sample_path)
        context.user_data["voice_clone_pending_transcript"] = True
        context.user_data.pop("voice_clone_pending_audio", None)
        keep_sample = True
        await status_message.edit_text(
            "Audio sample is ready. Send only the exact words audible in it, including repetitions or mixed-language words; "
            "do not add anything that was not spoken. Then send text to synthesize or send a Burmese voice note to be transcribed and synthesized in the cloned voice. "
            "Transcription and pronunciation are not guaranteed perfect. To stop or switch engines, open /start and select another engine."
        )
    except Exception as exc:
        logger.warning("Voice clone setup failed: %s", type(exc).__name__)
        detail = str(exc) if isinstance(exc, ValueError) else tts_failure_message(exc)
        await status_message.edit_text(f"Voice-clone setup failed. {detail}")
    finally:
        if not keep_sample:
            shutil.rmtree(temp_dir, ignore_errors=True)


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global current_voice, current_speed, current_style, current_voice_mode
    query = update.callback_query
    if not query:
        return
    await query.answer()

    if not is_owner(update):
        await query.edit_message_text("Unauthorized user.")
        return

    data = query.data or ""
    if data == "menu:main":
        await query.edit_message_text(
            welcome_text(active_engine(context.user_data)),
            reply_markup=main_menu_keyboard(),
            parse_mode="HTML"
        )
    elif data == "menu:settings":
        await query.edit_message_text(
            welcome_text(active_engine(context.user_data)),
            reply_markup=settings_keyboard(),
            parse_mode="HTML",
        )
    elif data == "menu:usage":
        await query.edit_message_text(
            elevenlabs_usage_report(),
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("« Main Menu", callback_data="menu:main")]]),
        )
    elif data == "menu:help":
        await query.edit_message_text(
            help_guide_text(),
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("« Main Menu", callback_data="menu:main")]]),
            parse_mode="HTML",
        )
    elif data in {"engine:gemini", "engine:elevenlabs", "engine:fish"}:
        engine = data.split(":", 1)[1]
        select_engine(context.user_data, engine)
        if engine == "gemini":
            await query.edit_message_text(
                welcome_text("gemini"), reply_markup=main_menu_keyboard(), parse_mode="HTML"
            )
        elif engine == "elevenlabs":
            if not ELEVENLABS_API_KEYS:
                await query.edit_message_text(
                    elevenlabs_failure_message(ElevenLabsConfigurationError("missing key")),
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("« Main Menu", callback_data="menu:main")]
                    ]),
                )
            else:
                await query.edit_message_text(
                    elevenlabs_menu_text(context.user_data),
                    reply_markup=elevenlabs_menu_keyboard(context.user_data),
                )
        else:
            if context.user_data.get("voice_clone_sample_path") and context.user_data.get("voice_clone_transcript"):
                await query.edit_message_text(
                    "Fish Audio အသံ clone အသင့်ဖြစ်ပါသည်။ Text သို့မဟုတ် Burmese voice note ပို့ပါ။",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("Replace Fish Audio Sample", callback_data="fish:clone")],
                        [InlineKeyboardButton("« Main Menu", callback_data="menu:main")],
                    ]),
                )
            else:
                await query.edit_message_text(
                    begin_fish_clone_setup(context.user_data),
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("« Main Menu", callback_data="menu:main")]
                    ]),
                )
    elif data == "eleven:menu":
        await query.edit_message_text(
            elevenlabs_menu_text(context.user_data),
            reply_markup=elevenlabs_menu_keyboard(context.user_data),
        )
    elif data == "eleven:voices":
        await query.edit_message_text(
            "Choose a named ElevenLabs voice. The descriptions are guidance labels; the exact voice must already be available in your account. If it is not, add it to your account or choose another voice.",
            reply_markup=elevenlabs_voice_keyboard(context.user_data),
        )
    elif data == "eleven:styles":
        await query.edit_message_text(
            "Choose an optional movie delivery style. Eleven v4 uses audio tags and Stability; it does not support the numeric Style slider.",
            reply_markup=elevenlabs_style_keyboard(context.user_data),
        )
    elif data == "eleven:models":
        await query.edit_message_text(
            "Choose an ElevenLabs model for your account. V4 is the default. Turbo v2.5 is a legacy model and may no longer be available. When a selected model is explicitly unavailable or requires a paid model entitlement, the bot tries Multilingual v2 with the same voice ID. "
            "V2 is not listed as supporting Burmese in ElevenLabs' public language table, and model access or billing depends on your account.",
            reply_markup=elevenlabs_model_keyboard(context.user_data),
        )
    elif data.startswith("eleven:model:"):
        model_key = data.removeprefix("eleven:model:")
        if model_key in ELEVENLABS_MODEL_CHOICES and data == f"eleven:model:{model_key}":
            context.user_data["elevenlabs_model_key"] = model_key
            _model_id, model_label = ELEVENLABS_MODEL_CHOICES[model_key]
            await query.edit_message_text(
                f"Selected model: {model_label}. This setting applies only to your account. Voice identity remains unchanged.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("« ElevenLabs Menu", callback_data="eleven:menu")],
                    [InlineKeyboardButton("Change Model", callback_data="eleven:models")],
                ]),
            )
        else:
            await _show_invalid_callback(query)
    elif data.startswith("eleven:voice:"):
        voice_key = data.removeprefix("eleven:voice:")
        if voice_key in ELEVENLABS_VOICE_PRESETS and data == f"eleven:voice:{voice_key}":
            voice_name, voice_description = ELEVENLABS_VOICE_PRESETS[voice_key]
            dynamic_voice = voice_key in {"su", "yan", "htet", "brian", "adam", "rachel"}
            voice_id = None if dynamic_voice else ELEVENLABS_OFFICIAL_VOICE_IDS.get(voice_key)
            lookup_failed = False
            permission_reuse = False
            if dynamic_voice:
                try:
                    account_voice_id, _ = await asyncio.to_thread(
                        lookup_elevenlabs_voice_id,
                        voice_name,
                        force_refresh=True,
                    )
                    if account_voice_id:
                        voice_id = account_voice_id
                except Exception as exc:
                    old_voice_id = context.user_data.get("elevenlabs_selected_voice_id")
                    old_voice_key = context.user_data.get("elevenlabs_selected_voice_key")
                    if (
                        isinstance(exc, ElevenLabsAPIError)
                        and _elevenlabs_is_voice_read_permission_error(exc)
                        and old_voice_key == voice_key
                        and old_voice_id
                    ):
                        voice_id = old_voice_id
                        permission_reuse = True
                        logger.info(
                            "ElevenLabs catalog permission unavailable; reusing the previously selected explicit voice ID for %s.",
                            voice_key,
                        )
                    else:
                        lookup_failed = True
                        logger.warning("ElevenLabs voice lookup failed for %s (%s).", voice_key, type(exc).__name__)
            if voice_id:
                context.user_data["elevenlabs_selected_voice_id"] = voice_id
                context.user_data["elevenlabs_selected_voice_key"] = voice_key
                status_note = (
                    " Voices (read) permission is unavailable, so the bot retained your previously selected voice ID and will try direct Text-to-Speech."
                    if permission_reuse else ""
                )
                await query.edit_message_text(
                    f"Selected {voice_name} — {voice_description}.{status_note} Send text to generate speech.",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("« ElevenLabs Menu", callback_data="eleven:menu")]]),
                )
            else:
                context.user_data.pop("elevenlabs_selected_voice_id", None)
                context.user_data.pop("elevenlabs_selected_voice_key", None)
                if lookup_failed:
                    await query.edit_message_text(
                        f"{voice_name} အသံစာရင်းကို ElevenLabs မှ ယခုအချိန် အတည်မပြုနိုင်ပါ။ "
                        "API key/အင်တာနက်ချိတ်ဆက်မှုကို စစ်ဆေးပြီး ပြန်ကြိုးစားပါ။ "
                        "အတည်မပြုနိုင်သော အသံဖြင့် synthesis မလုပ်ခဲ့ပါ။",
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("« Voice Menu", callback_data="eleven:voices")]]),
                    )
                    return
                await query.edit_message_text(
                    f"{voice_name} ကို သင့် ElevenLabs Voice Library/account ထဲတွင် မတွေ့ပါ။ "
                    "အဆိုပါအသံကို Voice Library ထဲသို့ ထည့်ပါ၊ သို့မဟုတ် ရရှိနိုင်သော အခြားအသံတစ်ခုကို ရွေးပါ။ "
                    "အခြား speaker သို့ အလိုအလျောက် မပြောင်းပါ။",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("« Voice Menu", callback_data="eleven:voices")]]),
                )
        else:
            await _show_invalid_callback(query)
    elif data.startswith("eleven:style:"):
        style_key = data.removeprefix("eleven:style:")
        if style_key in ELEVENLABS_STYLE_PRESETS and data == f"eleven:style:{style_key}":
            context.user_data["elevenlabs_style_key"] = style_key
            label, stability, delivery_tag = ELEVENLABS_STYLE_PRESETS[style_key]
            await query.edit_message_text(
                f"Selected {label}. v4 stability: {stability:.2f}; delivery cue: {delivery_tag or 'neutral'}. "
                "Eleven v4 uses audio tags instead of a numeric Style slider.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("« ElevenLabs Menu", callback_data="eleven:menu")]]),
            )
        else:
            await _show_invalid_callback(query)
    elif data == "fish:clone":
        await query.edit_message_text(
            begin_fish_clone_setup(context.user_data),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("« Main Menu", callback_data="menu:main")]
            ]),
        )
    elif data == "menu:voice":
        await query.edit_message_text(
            voice_menu_text(),
            reply_markup=voice_keyboard(),
            parse_mode="HTML",
        )
    elif data.startswith("voice:"):
        v_name = data.removeprefix("voice:")
        if v_name in VOICES and data == f"voice:{v_name}":
            current_voice = v_name
            await query.edit_message_text(
                voice_selection_text(v_name),
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("« Back to Voices", callback_data="menu:voice")],
                    [InlineKeyboardButton("« Back to Main Menu", callback_data="menu:main")],
                ]),
                parse_mode="HTML",
            )
            if query.message:
                await send_voice_preview(query.message, v_name)
        else:
            await _show_invalid_callback(query)
    elif data == "menu:speed":
        keyboard = []
        for spd_key, spd_label in SPEED_LABELS.items():
            prefix = "✓ " if spd_key == current_speed else ""
            keyboard.append([InlineKeyboardButton(f"{prefix}{spd_label}", callback_data=f"speed:{spd_key}")])
        keyboard.append([InlineKeyboardButton("« Back", callback_data="menu:main")])
        await query.edit_message_text("Select speed:", reply_markup=InlineKeyboardMarkup(keyboard))
    elif data.startswith("speed:"):
        spd_key = data.removeprefix("speed:")
        if spd_key in SPEEDS and data == f"speed:{spd_key}":
            current_speed = spd_key
            await query.edit_message_text(
                f"Speed changed to <b>{SPEED_LABELS[current_speed]}</b>.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("« Back to Menu", callback_data="menu:main")]]),
                parse_mode="HTML"
            )
        else:
            await _show_invalid_callback(query)
    elif data == "menu:style":
        await query.edit_message_text(
            style_menu_text(),
            reply_markup=style_keyboard(),
            parse_mode="HTML",
        )
    elif data.startswith("style:"):
        st_key = data.removeprefix("style:")
        if st_key in STYLE_NAMES and data == f"style:{st_key}":
            current_style = st_key
            await query.edit_message_text(
                style_selection_text(current_style),
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("« Back to Styles", callback_data="menu:style")],
                    [InlineKeyboardButton("« Back to Main Menu", callback_data="menu:main")],
                ]),
                parse_mode="HTML",
            )
        else:
            await _show_invalid_callback(query)
    elif data == "menu:mode":
        keyboard = [
            [InlineKeyboardButton(f"{'✓ ' if current_voice_mode == 'single' else ''}Single Speaker", callback_data="mode:single")],
            [InlineKeyboardButton(f"{'✓ ' if current_voice_mode == 'multi' else ''}Multi-Speaker (Script)", callback_data="mode:multi")],
            [InlineKeyboardButton("« Back", callback_data="menu:main")],
        ]
        await query.edit_message_text("Select voice mode:", reply_markup=InlineKeyboardMarkup(keyboard))
    elif data.startswith("mode:"):
        mode_key = data.removeprefix("mode:")
        if mode_key in VOICE_MODES and data == f"mode:{mode_key}":
            current_voice_mode = mode_key
            await query.edit_message_text(
                f"Voice mode changed to <b>{VOICE_MODES[current_voice_mode]}</b>.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("« Back to Menu", callback_data="menu:main")]]),
                parse_mode="HTML"
            )
        else:
            await _show_invalid_callback(query)
    else:
        await _show_invalid_callback(query)


async def _show_invalid_callback(query) -> None:
    try:
        await query.edit_message_text(
            "ရွေးချယ်မှု မမှန်ကန်ပါ။ မီနူးကို ပြန်ဖွင့်ပြီး ထပ်ရွေးပါ။",
            reply_markup=settings_keyboard(),
        )
    except Exception:
        logger.info("Could not refresh an expired or invalid menu callback.")


async def handle_elevenlabs_text(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    message = update.message
    if not message:
        return
    if not ELEVENLABS_API_KEYS:
        await message.reply_text(elevenlabs_failure_message(ElevenLabsConfigurationError("missing key")))
        return
    voice_id = context.user_data.get("elevenlabs_selected_voice_id")
    voice_key = context.user_data.get("elevenlabs_selected_voice_key")
    if not voice_id:
        await message.reply_text(
            "ရွေးထားသော ElevenLabs အသံကို မတွေ့ပါ။ အခြား speaker သို့ အလိုအလျောက် မပြောင်းပါ။ "
            "Voice Library ထဲတွင် ထည့်ပါ သို့မဟုတ် အခြားရရှိနိုင်သော အသံကို ရွေးပါ။",
            reply_markup=elevenlabs_menu_keyboard(context.user_data),
        )
        return
    if voice_key in {"su", "yan", "htet", "brian", "adam", "rachel"}:
        voice_name = ELEVENLABS_VOICE_PRESETS[voice_key][0]
        try:
            account_voice_id, _ = await asyncio.to_thread(
                lookup_elevenlabs_voice_id,
                voice_name,
                force_refresh=True,
                preferred_voice_id=voice_id,
            )
        except Exception as exc:
            if (
                isinstance(exc, ElevenLabsAPIError)
                and _elevenlabs_is_voice_read_permission_error(exc)
            ):
                logger.info(
                    "ElevenLabs catalog permission unavailable during revalidation; using the explicitly selected %s voice ID for direct TTS.",
                    voice_key,
                )
                account_voice_id = voice_id
            else:
                logger.warning(
                    "ElevenLabs voice revalidation failed for %s (%s).",
                    voice_key,
                    type(exc).__name__,
                )
                await message.reply_text(
                    f"{voice_name} အသံကို ElevenLabs account ထဲတွင် ယခုအချိန် အတည်မပြုနိုင်ပါ။ "
                    "API key/Voice Library ကို စစ်ဆေးပြီး ပြန်ကြိုးစားပါ။ အခြား speaker သို့ အလိုအလျောက် မပြောင်းပါ။"
                )
                return
        if not account_voice_id:
            context.user_data.pop("elevenlabs_selected_voice_id", None)
            context.user_data.pop("elevenlabs_selected_voice_key", None)
            await message.reply_text(
                f"{voice_name} ကို သင့် ElevenLabs Voice Library/account ထဲတွင် မတွေ့တော့ပါ။ "
                "အဆိုပါအသံကို Voice Library ထဲသို့ ထည့်ပြီး ပြန်ရွေးပါ၊ သို့မဟုတ် အခြားရရှိနိုင်သော အသံကို ရွေးပါ။ "
                "အခြား speaker သို့ အလိုအလျောက် မပြောင်းဘဲ အသံမထုတ်ပေးခဲ့ပါ။",
                reply_markup=elevenlabs_menu_keyboard(context.user_data),
            )
            return
        voice_id = account_voice_id
        context.user_data["elevenlabs_selected_voice_id"] = voice_id
    if len(text) > MAX_TEXT_LENGTH:
        await message.reply_text(
            f"Text too long ({len(text)} characters). Maximum is {MAX_TEXT_LENGTH}."
        )
        return
    try:
        cleaned_text = normalize_burmese_clone_text(text)
        spoken_text = " ".join(segment for _, segment in parse_script(cleaned_text)).strip()
        spoken_text = normalize_burmese_clone_text(spoken_text)
    except ValueError as exc:
        await message.reply_text(f"Text formatting issue; no audio was generated. {exc}")
        return
    chunks = split_text_for_tts(spoken_text)
    if not chunks:
        await message.reply_text("Please send non-empty text to generate speech.")
        return
    style_key = context.user_data.get("elevenlabs_style_key", DEFAULT_ELEVENLABS_STYLE)
    model_key = context.user_data.get("elevenlabs_model_key", DEFAULT_ELEVENLABS_MODEL_KEY)
    if model_key not in ELEVENLABS_MODEL_CHOICES:
        model_key = DEFAULT_ELEVENLABS_MODEL_KEY
    model_label = ELEVENLABS_MODEL_CHOICES[model_key][1]
    request_characters = elevenlabs_request_character_count(spoken_text, style_key, model_key)
    status_message = await message.reply_text(
        f"ElevenLabs {model_label} TTS generating… {progress_bar(5)}"
    )
    progress_state = {"completed": 0, "total": len(chunks)}
    progress_lock = threading.Lock()

    def record_segment_progress(completed: int, total: int) -> None:
        with progress_lock:
            progress_state["completed"] = completed
            progress_state["total"] = total

    progress_task = asyncio.create_task(
        animate_progress(status_message, "ElevenLabs TTS", progress_state, progress_lock)
    )
    audio_path = None
    voice_note_path = None
    active_index = None
    try:
        await message.chat.send_action(ChatAction.UPLOAD_DOCUMENT)
        audio_path, active_index = await asyncio.to_thread(
            compile_elevenlabs_to_mp3,
            spoken_text,
            voice_id,
            record_segment_progress,
            style_key,
            model_key,
        )
        progress_task.cancel()
        await asyncio.gather(progress_task, return_exceptions=True)
        progress_task = None
        try:
            voice_note_path = await asyncio.to_thread(convert_to_voice_note, audio_path)
        except Exception:
            logger.info("ElevenLabs voice-note conversion unavailable; MP3 delivery will continue.")
        report = elevenlabs_usage_report(request_characters, active_index)
        selected_voice_key = context.user_data.get("elevenlabs_selected_voice_key")
        voice_name = ELEVENLABS_VOICE_PRESETS.get(selected_voice_key, ("ElevenLabs voice", ""))[0]
        style_name = ELEVENLABS_STYLE_PRESETS.get(
            style_key, ELEVENLABS_STYLE_PRESETS[DEFAULT_ELEVENLABS_STYLE]
        )[0]
        audio_caption = f"{voice_name} — {style_name}\nRequested model: {model_label}\n\n{report}"
        if voice_note_path:
            try:
                with voice_note_path.open("rb") as voice_file:
                    await message.reply_voice(voice=voice_file, caption=audio_caption)
            except Exception:
                logger.info("ElevenLabs voice-note upload unavailable; MP3 delivery will continue.")
        with audio_path.open("rb") as audio_file:
            await message.reply_document(
                document=audio_file,
                filename="elevenlabs-voiceover.mp3",
                caption=audio_caption,
            )
        await status_message.edit_text(f"ElevenLabs audio ပို့ပြီးပါပြီ။ {progress_bar(100)}\n\n{report}")
    except Exception as exc:
        if progress_task:
            progress_task.cancel()
            await asyncio.gather(progress_task, return_exceptions=True)
        if isinstance(exc, ElevenLabsAPIError):
            logger.warning("ElevenLabs TTS failed with HTTP %s (%s).", exc.status_code, exc.error_code)
        else:
            logger.warning("ElevenLabs TTS failed (%s).", type(exc).__name__)
        await status_message.edit_text(
            f"ElevenLabs audio မအောင်မြင်ပါ။ {elevenlabs_failure_message(exc)}"
        )
    finally:
        if audio_path:
            shutil.rmtree(audio_path.parent, ignore_errors=True)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        await reject_unauthorized(update)
        return
    if not update.message or not update.message.text:
        return

    text = update.message.text.strip()
    if not text:
        return
    if active_engine(context.user_data) == "elevenlabs":
        await handle_elevenlabs_text(update, context, text)
        return
    if context.user_data.get("voice_clone_pending_audio"):
        await update.message.reply_text("Please send the audio sample first, or open /start and select another engine to stop setup.")
        return
    if context.user_data.get("voice_clone_pending_transcript"):
        try:
            transcript = clean_voice_clone_transcript(text)
        except ValueError as exc:
            await update.message.reply_text(f"Reference transcript issue: {exc}")
            return
        if len(transcript) > MAX_TEXT_LENGTH:
            await update.message.reply_text(f"Please keep the reference transcript under {MAX_TEXT_LENGTH} characters.")
            return
        context.user_data["voice_clone_transcript"] = transcript
        context.user_data.pop("voice_clone_pending_transcript", None)
        await update.message.reply_text(
            "Reference transcript saved. Please make sure it matches the uploaded audio word for word. "
            "Now send text to synthesize, or send a Burmese voice note. Voice notes are transcribed and then synthesized in the cloned voice; transcription and pronunciation may not be perfect."
        )
        return
    clone_sample_path = context.user_data.get("voice_clone_sample_path")
    clone_transcript = context.user_data.get("voice_clone_transcript")
    if clone_sample_path and clone_transcript:
        if len(text) > MAX_TEXT_LENGTH:
            await update.message.reply_text(
                f"Text is too long ({len(text)} characters). Maximum limit is {MAX_TEXT_LENGTH}."
            )
            return
        try:
            normalize_burmese_clone_text(text)
        except ValueError as exc:
            await update.message.reply_text(f"Text formatting issue; no audio was generated. {exc}")
            return
        sample_path = Path(clone_sample_path)
        if not sample_path.exists():
            clear_voice_clone_session(context.user_data)
            await update.message.reply_text("The temporary voice sample has expired. Choose Fish Audio from /start and upload it again.")
            return
        status_message = await update.message.reply_text(
            f"Generating speech with your private cloned voice... {progress_bar(5)}"
        )
        progress_task = None
        audio_path = None
        voice_note_path = None
        voice_note_sent = False
        try:
            spoken_text = " ".join(
                segment_text for _, segment_text in parse_script(text)
            ).strip()
            if not spoken_text:
                raise ValueError("Please send non-empty text to synthesize.")
            progress_task = asyncio.create_task(
                animate_progress(status_message, "Generating cloned-voice audio")
            )
            await update.message.chat.send_action(ChatAction.UPLOAD_DOCUMENT)
            audio_path = await asyncio.to_thread(
                compile_cloned_voice_to_mp3, spoken_text, sample_path, clone_transcript, current_speed
            )
            progress_task.cancel()
            await asyncio.gather(progress_task, return_exceptions=True)
            try:
                voice_note_path = await asyncio.to_thread(convert_to_voice_note, audio_path)
            except Exception:
                logger.exception("Could not convert cloned MP3 to a Telegram voice note; sending the MP3 only.")
            if voice_note_path:
                try:
                    with voice_note_path.open("rb") as voice_note_file:
                        await update.message.reply_voice(
                            voice=voice_note_file,
                            caption="Speech generated with your cloned voice",
                        )
                    voice_note_sent = True
                except Exception:
                    logger.exception("Could not deliver cloned voice note; sending the MP3 document instead.")
            with audio_path.open("rb") as audio_file:
                await update.message.reply_document(
                    document=audio_file,
                    filename="cloned-voiceover.mp3",
                    caption="Speech generated with your cloned voice",
                )
            if voice_note_sent:
                await status_message.edit_text(f"Cloned voiceover ready... {progress_bar(100)}")
            else:
                await status_message.edit_text(
                    f"Cloned MP3 sent. Telegram voice-note format was unavailable... {progress_bar(100)}"
                )
        except Exception as exc:
            if progress_task:
                progress_task.cancel()
                await asyncio.gather(progress_task, return_exceptions=True)
            if isinstance(exc, VoiceCloneAPIError):
                logger.exception("Cloned-voice synthesis failed with HTTP %s.", exc.status_code)
            else:
                logger.exception("Cloned-voice synthesis failed (%s).", type(exc).__name__)
            await status_message.edit_text(
                f"Cloned-voice generation failed... {progress_bar(100)}\n{tts_failure_message(exc)}"
            )
        finally:
            if audio_path:
                shutil.rmtree(audio_path.parent, ignore_errors=True)
        return
    selected_voice = current_voice
    selected_speed = current_speed
    selected_style = current_style
    selected_mode = current_voice_mode
    if len(text) > MAX_TEXT_LENGTH:
        await update.message.reply_text(
            f"Text is too long ({len(text)} characters). Maximum limit is {MAX_TEXT_LENGTH}."
        )
        return

    if selected_mode == "single":
        segments = [("Narrator", chunk, selected_voice) for chunk in split_text_for_tts(text)]
        mode_label = VOICE_MODES["single"]
    else:
        segments = expand_script_segments(text)
        mode_label = VOICE_MODES["multi"]
    if not segments:
        await update.message.reply_text("Please send non-empty text to generate speech.")
        return

    status_message = await update.message.reply_text(
        f"Generating TTS audio ({mode_label})... {progress_bar(5)}"
    )
    progress_state = {"completed": 0, "total": len(segments)}
    progress_lock = threading.Lock()

    def record_segment_progress(completed: int, total: int) -> None:
        with progress_lock:
            progress_state["completed"] = completed
            progress_state["total"] = total

    progress_task = asyncio.create_task(
        animate_progress(status_message, "Generating TTS audio", progress_state, progress_lock)
    )

    mp3_file_path = None
    voice_note_path = None
    try:
        await update.message.chat.send_action(ChatAction.UPLOAD_DOCUMENT)
        mp3_file_path = await asyncio.to_thread(
            compile_script_to_mp3,
            text,
            selected_mode,
            selected_speed,
            selected_style,
            record_segment_progress,
            segments,
        )
        progress_task.cancel()
        await asyncio.gather(progress_task, return_exceptions=True)
        await status_message.edit_text(f"TTS segments complete; packaging audio... {progress_bar(95)}")

        try:
            voice_note_path = await asyncio.to_thread(convert_to_voice_note, mp3_file_path)
        except Exception:
            logger.exception("Could not convert Gemini MP3 to a Telegram voice note; sending the MP3 document only.")
        if voice_note_path:
            try:
                with voice_note_path.open("rb") as vn_file:
                    caption = (
                        f"Voice: {selected_voice} | Speed: {SPEED_LABELS[selected_speed]}"
                        if selected_mode == "single"
                        else "Combined multi-speaker Gemini voiceover"
                    )
                    await update.message.reply_voice(voice=vn_file, caption=caption)
            except Exception:
                logger.exception("Could not deliver Gemini voice note; sending the MP3 document instead.")

        with mp3_file_path.open("rb") as mp3_file:
            await update.message.reply_document(
                document=mp3_file,
                filename="voiceover.mp3" if selected_mode == "multi" else "generated_speech.mp3",
                caption=(
                    "Combined multi-speaker voiceover (MP3)"
                    if selected_mode == "multi"
                    else "High-quality MP3 audio file"
                ),
            )

        await status_message.edit_text(f"Speech generated successfully! {progress_bar(100)}")

    except Exception as exc:
        progress_task.cancel()
        await asyncio.gather(progress_task, return_exceptions=True)
        if isinstance(exc, GeminiTTSAPIError):
            logger.error(
                "Gemini TTS failed after fallback attempts: model=%s status=%s provider=%s",
                exc.model,
                exc.status_code,
                _gemini_sanitize_error_body(exc.body),
            )
        else:
            logger.error("Error handling TTS text: %s", str(exc))
        await status_message.edit_text(
            f"Generation failed... {progress_bar(100)}\n{tts_failure_message(exc)}"
        )
    finally:
        if mp3_file_path and mp3_file_path.exists():
            shutil.rmtree(mp3_file_path.parent, ignore_errors=True)


async def handle_other_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update):
        await reject_unauthorized(update)
        return
    if update.message:
        await update.message.reply_text("Please send plain text to generate speech.")


class HealthHandler(BaseHTTPRequestHandler):
    """Minimal Render health endpoint; Telegram polling remains in the main thread."""

    def _health_body(self) -> bytes:
        return json.dumps({"status": "ok", "service": "telegram-gemini-tts"}).encode()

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


def build_application() -> Application:
    application = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("setvoice", setvoice_command))
    application.add_handler(CommandHandler("setstyle", setstyle_command))
    application.add_handler(CommandHandler("setspeed", setspeed_command))
    application.add_handler(CommandHandler("clonevoice", clonevoice_command))
    application.add_handler(CommandHandler("cancelclone", cancelclone_command))
    application.add_handler(
        CallbackQueryHandler(
            callback_handler,
            pattern=r"^(menu|engine|voice|speed|style|mode|eleven|fish|confirm|back):",
        )
    )
    application.add_handler(
        MessageHandler(filters.VOICE | filters.AUDIO | filters.Document.ALL, clone_audio_handler)
    )
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    application.add_handler(MessageHandler(~filters.TEXT & ~filters.COMMAND, handle_other_message))
    return application


if __name__ == "__main__":
    if not TELEGRAM_BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN environment variable is not set.")
        exit(1)
    if not GEMINI_API_KEY:
        logger.error("GEMINI_API_KEY environment variable is not set.")
        exit(1)

    start_health_server()
    app = build_application()
    logger.info("ElevenLabs API key pool loaded: %s key(s).", len(ELEVENLABS_API_KEYS))
    logger.info("Bot is starting polling...")
    app.run_polling()
