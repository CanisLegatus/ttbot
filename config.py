import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

WEBHOOK_URL = os.getenv("MAX_WEBHOOK_URL", "").strip()
DEV_POLLING = not WEBHOOK_URL
PROD_TOKEN = os.getenv("MAX_BOT_TOKEN", "")
DEV_TOKEN = os.getenv("MAX_DEV_BOT_TOKEN", "")
MAX_BOT_TOKEN = (DEV_TOKEN or PROD_TOKEN) if DEV_POLLING else PROD_TOKEN
MAX_API_BASE = "https://platform-api2.max.ru"
ADMIN_IDS = frozenset(os.getenv("ADMIN_IDS", "").replace(",", " ").split())
CHANNEL_IDS = frozenset(os.getenv("MAX_CHANNEL_IDS", "").replace(",", " ").split())
WEBHOOK_SECRET = os.getenv("MAX_WEBHOOK_SECRET", "")
_SECRET_PATTERN = r"[A-Za-z0-9_-]{32,256}"
DISPLAY_TZ = ZoneInfo(os.getenv("GIVEAWAY_TIMEZONE", "Europe/Moscow"))
COMMENTS_ENABLED = os.getenv("MAX_COMMENTS_ENABLED", "0") == "1"
DB_PATH = ROOT / (
    os.getenv("GIVEAWAY_DEV_DB_PATH", "techteam_dev.db") if DEV_POLLING
    else os.getenv("GIVEAWAY_DB_PATH", "techteam_giveaways.db")
)


def validate_webhook():
    if not re.fullmatch(_SECRET_PATTERN, WEBHOOK_SECRET):
        raise RuntimeError("MAX_WEBHOOK_SECRET должен содержать 32–256 символов A–Z, a–z, 0–9, _ или -")


def validate_worker():
    if DEV_POLLING and DEV_TOKEN and DEV_TOKEN == PROD_TOKEN:
        raise RuntimeError("Укажи отдельный MAX_DEV_BOT_TOKEN для явного тестового режима")
    if DEV_POLLING:
        prod_db = ROOT / os.getenv("GIVEAWAY_DB_PATH", "techteam_giveaways.db")
        if DB_PATH.resolve() == prod_db.resolve() or (
            DB_PATH.exists() and prod_db.exists() and DB_PATH.samefile(prod_db)
        ):
            raise RuntimeError("Для локального тестирования нужна отдельная база")
    if not MAX_BOT_TOKEN or not ADMIN_IDS or any(not re.fullmatch(r"[0-9]+", user) for user in ADMIN_IDS):
        raise RuntimeError("Настройте MAX_BOT_TOKEN и ADMIN_IDS")
    if any(not re.fullmatch(r"-?[0-9]+", channel) for channel in CHANNEL_IDS):
        raise RuntimeError("Проверьте MAX_CHANNEL_IDS")
