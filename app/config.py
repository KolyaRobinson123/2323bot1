import hashlib
import os

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")

BASE_URL = (os.getenv("BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")

WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET") or hashlib.sha256(
    ("keeper:" + BOT_TOKEN).encode()
).hexdigest()[:48]

MAX_MEDIA_BYTES = int(float(os.getenv("MAX_MEDIA_MB", "20")) * 1024 * 1024)


def _db_url() -> str:
    url = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./keeper.db")
    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://"):]
    return url


DATABASE_URL = _db_url()
WEBAPP_URL = f"{BASE_URL}/app" if BASE_URL else ""
