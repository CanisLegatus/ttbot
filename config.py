import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

WEBHOOK_URL = os.getenv("MAX_WEBHOOK_URL", "").strip()
DEV_POLLING = not WEBHOOK_URL
MAX_BOT_TOKEN = os.getenv("MAX_BOT_TOKEN", "")
MAX_API_BASE = "https://platform-api2.max.ru"
ADMIN_IDS = frozenset(os.getenv("ADMIN_IDS", "").replace(",", " ").split())
CHANNEL_IDS = frozenset(os.getenv("MAX_CHANNEL_IDS", "").replace(",", " ").split())
WEBHOOK_SECRET = os.getenv("MAX_WEBHOOK_SECRET", "")
_SECRET_PATTERN = r"[A-Za-z0-9_-]{32,256}"
DISPLAY_TZ = ZoneInfo(os.getenv("GIVEAWAY_TIMEZONE", "Europe/Moscow"))
DB_PATH = ROOT / os.getenv("GIVEAWAY_DB_PATH", "techteam_giveaways.db")


def validate_webhook():
    if not re.fullmatch(_SECRET_PATTERN, WEBHOOK_SECRET):
        raise RuntimeError("MAX_WEBHOOK_SECRET должен содержать 32–256 символов A–Z, a–z, 0–9, _ или -")


def validate_worker():
    if not MAX_BOT_TOKEN or not ADMIN_IDS or any(not re.fullmatch(r"[0-9]+", user) for user in ADMIN_IDS):
        raise RuntimeError("Настройте MAX_BOT_TOKEN и ADMIN_IDS")
    if any(not re.fullmatch(r"-?[0-9]+", channel) for channel in CHANNEL_IDS):
        raise RuntimeError("Проверьте MAX_CHANNEL_IDS")
