"""
config.py — Environment variables / configuration
Saari settings yahan se aati hain (Render dashboard ya local .env file se).
"""

import hashlib
import logging
import os

try:
    from dotenv import load_dotenv
    # Local development ke liye .env file (agar hai) load karo.
    # Render par env vars dashboard se aate hain, dotenv hona zaroori nahi.
    load_dotenv()
except ImportError:
    pass

log = logging.getLogger(__name__)

# Built-in defaults (_defaults.py) — env vars missing hon to yahi use hoti hain.
# File me encoded values hain, plaintext nahi. File delete karo to sirf env
# vars se chalta hai.
try:
    from _defaults import get_defaults
    _DEFAULTS = get_defaults()
except ImportError:
    _DEFAULTS = {}


def _parse_ids(raw: str) -> set:
    """'123, 456' jaise string ko {123, 456} set me convert karo."""
    return {int(x) for x in raw.replace(" ", "").split(",") if x.isdigit()}


# ── Zaroori credentials ────────────────────────────────────────────────
# Priority: env var > built-in default (_defaults.py).
API_ID: int = int(
    os.getenv("API_ID") or _DEFAULTS.get("api_id", "") or 0
)
API_HASH: str = (
    os.getenv("API_HASH", "").strip() or _DEFAULTS.get("api_hash", "")
)
BOT_TOKEN: str = (
    os.getenv("BOT_TOKEN", "").strip() or _DEFAULTS.get("bot_token", "")
)

# ── Access control ─────────────────────────────────────────────────────
# Comma-separated Telegram user IDs. Khali chhoda to bot public ho jayega!
AUTH_USERS: set = _parse_ids(
    os.getenv("AUTH_USERS", "") or _DEFAULTS.get("auth_users", "")
)

# ── Link security ──────────────────────────────────────────────────────
# Har link me HMAC hash lagta hai ( SECRET_KEY se banta hai ).
# Set nahi kiya to har restart par naya random key banega aur purane
# saare links mar jayenge — isliye Render par YE HAMESHA SET KARO.
SECRET_KEY: str = os.getenv("SECRET_KEY", "").strip()

# ── Public URL ─────────────────────────────────────────────────────────
# Render par: https://<service-name>.onrender.com  (aakhri / ke bina)
# Render ye khud RENDER_EXTERNAL_URL env var set karta hai — isliye agar
# BASE_URL khali hai to wahi fallback use hota hai (links hamesha absolute).
BASE_URL: str = (
    os.getenv("BASE_URL", "").strip().rstrip("/")
    or os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    or _DEFAULTS.get("base_url", "").rstrip("/")
)

# ── Server ─────────────────────────────────────────────────────────────
PORT: int = int(os.getenv("PORT", "10000") or 10000)

# ── Speed helpers ──────────────────────────────────────────────────────
# Extra download connections (har ek ~1.5-2 MB/s deta hai). 512 MB RAM
# wale free tiers par 2 theek; powerful machine par 4 bhi chal jata hai.
PARALLEL_CLIENTS: int = max(0, int(os.getenv("PARALLEL_CLIENTS", "2") or 2))


def validate() -> None:
    """Bot start hone se pehle zaroori vars check karo."""
    global SECRET_KEY

    missing = []
    if not API_ID:
        missing.append("API_ID")
    if not API_HASH:
        missing.append("API_HASH")
    if not BOT_TOKEN:
        missing.append("BOT_TOKEN")

    if missing:
        raise SystemExit(
            "\n[CONFIG ERROR] Ye environment variables missing hain: "
            + ", ".join(missing)
            + "\nREADME.md ke 'Setup' section ko padho aur Render dashboard / .env me set karo."
        )

    if not AUTH_USERS:
        log.warning(
            "AUTH_USERS khali hai — bot PUBLIC hai, koi bhi use kar sakta hai. "
            "Access limited rakhna hai to apne user IDs comma-separated set karo."
        )

    if not SECRET_KEY:
        # Fallback: BOT_TOKEN se stable key derive karo (SHA-256).
        # Pehle random key banti thi — har restart/redeploy par naya key banta
        # aur saare purane stream links 403 dene lagte the. Ab token jab tak
        # same hai, links restart ke baad bhi chalte rahenge.
        SECRET_KEY = hashlib.sha256(
            f"file-stream-bot:{BOT_TOKEN}".encode()
        ).hexdigest()
        log.warning(
            "SECRET_KEY set nahi hai — BOT_TOKEN se stable key derive kar li "
            "gayi hai. Links restart ke baad bhi chalenge. Alag key chahiye to "
            "SECRET_KEY env var set karo."
        )

    if not BASE_URL:
        log.warning(
            "BASE_URL set nahi hai — Render par RENDER_EXTERNAL_URL se auto-detect "
            "try hoga, warna pehli web request par forwarded headers se fix ho "
            "jayega. Bot ko deploy karke ek baar web page kholo, phir links "
            "public URL se banenge."
        )
