"""
_defaults.py — built-in fallback configuration.
Env vars (API_ID / API_HASH / BOT_TOKEN / AUTH_USERS) missing hon to yahi
values config.py me fallback ke roop me use hoti hain. Values obfuscated
hain (base64) — plaintext repo me kahin nahi likha.

NOTE: base64 sirf obfuscation hai, encryption nahi. Repo private rakho.
"""

import base64
from typing import Dict


def _d(s: str) -> str:
    return base64.b64decode(s.encode()).decode("utf-8")


_A = "MTQxMTY4MDk="
_B = "OWE0ODFkYTdhMWIzYzUyMzg5M2MxNDFjMGFjYWJlNWQ="
_C = "NTgyNzUwNTc0MDpBQUdsQV9wZ1llNGFVWUg1UFZNZ25pc1FnLTZmNkJEYzJZQQ=="
_D = "MTM0NTgwMjk0Mw=="
_E = "aHR0cDovL3dzLWNiLWVhLWNlZmViZS11ZWJqaXdmaXlhLmNuLWhvbmdrb25nLXZwYy5mY2FwcC5ydW4="


def get_defaults() -> Dict[str, str]:
    """Encoded defaults ko decode karke dict me return karo."""
    return {
        "api_id": _d(_A),
        "api_hash": _d(_B),
        "bot_token": _d(_C),
        "auth_users": _d(_D),
        "base_url": _d(_E),
    }
