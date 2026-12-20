"""
test_bot.py — Bot ka HTTP layer mock Telegram client ke saath test karo.

Real Telegram credentials ki zaroorat NAHI — FakeClient pyrogram ki API
(get_messages / stream_media) ki nakli copy hai. Chalane ke liye:
    python test_bot.py
Exit code 0 = sab pass.

Coverage:
  * /health, / (index page)
  * /?v= watch page (video/audio/image player block)
  * /?s= full stream (byte-exact body, headers)
  * Range/seek requests (206, suffix range, open-end range, 416)
  * /?s=...&dl=1 download mode (Content-Disposition attachment)
  * Purane path routes /stream/... aur /dl/...
  * Security: galat hash → 403, bad format → 400, deleted msg → 404
  * SECRET_KEY stability (restart par links na mare)
"""

import asyncio
import hashlib
import hmac
import os
import sys
import urllib.parse

# config import se pehle env set karo (config module-level padta hai)
os.environ["API_ID"] = "123456"
os.environ["API_HASH"] = "0" * 32
os.environ["BOT_TOKEN"] = "123456:TEST-TEST-TEST-TEST-TEST-TEST"
os.environ.pop("SECRET_KEY", None)
os.environ.pop("BASE_URL", None)
os.environ.pop("RENDER_EXTERNAL_URL", None)

from aiohttp import web  # noqa: E402

import config  # noqa: E402
import streamer  # noqa: E402
from bot import (  # noqa: E402
    _parse_token,
    _remux_cmd,
    _urls,
    create_app,
    needs_remux,
    parse_range,
    _disposition,
)

CHUNK = streamer.CHUNK_SIZE
DATA_SIZE = CHUNK * 3 + 524288  # 3.5 MiB
DATA = bytes(bytearray((i * 7 + 3) % 256 for i in range(DATA_SIZE)))

CHAT_ID = -1001234567890
MSG_ID = 42
FILE_NAME = "movie ✨ test.mp4"


class FakeDocument:
    file_id = "FAKE_FILE_ID_1"
    file_size = DATA_SIZE
    mime_type = "video/mp4"
    file_name = FILE_NAME


class FakeChat:
    id = CHAT_ID


class FakeMessage:
    id = MSG_ID
    chat = FakeChat()
    document = FakeDocument()
    video = None
    audio = None
    animation = None
    photo = None


class FakeClient:
    """pyrogram.Client ka test double — get_messages + stream_media."""

    def __init__(self):
        self.messages = {MSG_ID: FakeMessage()}

    async def get_messages(self, chat_id, message_id):
        return self.messages.get(message_id)

    async def stream_media(self, file_id, limit=0, offset=0):
        """Kurigram jaisa: offset = chunk index, har chunk 1 MiB."""
        pos = offset * CHUNK
        sent_chunks = 0
        while True:
            chunk = DATA[pos : pos + CHUNK]
            if not chunk:
                return
            yield chunk
            pos += CHUNK
            sent_chunks += 1
            if limit and sent_chunks >= limit:
                return


# ── chhote assertions ──────────────────────────────────────────────────
_failures = []


def check(name, cond, extra=""):
    tag = "PASS" if cond else "FAIL"
    print(f"  [{tag}] {name}" + (f"  ({extra})" if extra and not cond else ""))
    if not cond:
        _failures.append(name)


async def main():
    config.validate()
    fake = FakeClient()
    app = create_app(fake, "test_bot")
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    base = f"http://127.0.0.1:{port}"

    import aiohttp

    async with aiohttp.ClientSession() as s:
        token = f"{CHAT_ID}.{MSG_ID}.{streamer.make_hash(CHAT_ID, MSG_ID)}"
        name = urllib.parse.quote(FILE_NAME, safe="")

        # 1. health
        async with s.get(f"{base}/health") as r:
            j = await r.json()
            check("health 200 + ok", r.status == 200 and j.get("ok") is True)

        # 2. index page
        async with s.get(base + "/") as r:
            body = await r.text()
            check(
                "index 200 + bot name",
                r.status == 200 and "test_bot" in body and "Stream" in body,
            )

        # 3. watch page (?v=)
        async with s.get(f"{base}/?v={token}") as r:
            body = await r.text()
            check(
                "watch page 200 + video player + stream src",
                r.status == 200
                and "<video" in body
                and f"/?s={token}" in body
                and FILE_NAME in body,
            )

        # 4. full stream (?s=)
        async with s.get(f"{base}/?s={token}&n={name}") as r:
            body = await r.read()
            check(
                "stream 200 byte-exact",
                r.status == 200 and body == DATA,
                f"got {len(body)} bytes",
            )
            check(
                "stream headers (type/ranges/length)",
                r.headers.get("Content-Type") == "video/mp4"
                and r.headers.get("Accept-Ranges") == "bytes"
                and r.headers.get("Content-Length") == str(DATA_SIZE),
            )
            check(
                "inline disposition",
                r.headers.get("Content-Disposition", "").startswith("inline"),
            )

        # 5. Range: bytes=1000000-1999999
        async with s.get(
            f"{base}/?s={token}",
            headers={"Range": "bytes=1000000-1999999"},
        ) as r:
            body = await r.read()
            check(
                "range middle 206 byte-exact",
                r.status == 206
                and body == DATA[1000000:2000000]
                and r.headers.get("Content-Range")
                == f"bytes 1000000-1999999/{DATA_SIZE}",
            )

        # 6. Range: bytes=3500000- (open end)
        async with s.get(
            f"{base}/?s={token}", headers={"Range": "bytes=3500000-"}
        ) as r:
            body = await r.read()
            check(
                "range open-end 206",
                r.status == 206 and body == DATA[3500000:],
            )

        # 7. Range: bytes=-100 (suffix)
        async with s.get(f"{base}/?s={token}", headers={"Range": "bytes=-100"}) as r:
            body = await r.read()
            check(
                "range suffix 206",
                r.status == 206 and body == DATA[-100:],
            )

        # 8. Range: out-of-bounds → 416
        async with s.get(
            f"{base}/?s={token}", headers={"Range": f"bytes={DATA_SIZE + 5}-"}
        ) as r:
            check("range out-of-bounds 416", r.status == 416)

        # 9. download mode (?dl=1)
        async with s.get(f"{base}/?s={token}&n={name}&dl=1") as r:
            body = await r.read()
            cd = r.headers.get("Content-Disposition", "")
            check(
                "download 200 + attachment disposition",
                r.status == 200
                and body == DATA
                and cd.startswith("attachment")
                and "filename*" in cd,
                cd[:60],
            )

        # 10. purane path routes
        safe_ascii = "file.mp4"
        async with s.get(f"{base}/stream/{CHAT_ID}/{MSG_ID}/{streamer.make_hash(CHAT_ID, MSG_ID)}/{safe_ascii}") as r:
            body = await r.read()
            check("path route /stream/ 200 byte-exact", r.status == 200 and body == DATA)
        async with s.get(f"{base}/dl/{CHAT_ID}/{MSG_ID}/{streamer.make_hash(CHAT_ID, MSG_ID)}/{safe_ascii}") as r:
            cd = r.headers.get("Content-Disposition", "")
            check("path route /dl/ attachment", r.status == 200 and cd.startswith("attachment"))

        # 11. security: wrong hash / bad format / missing message
        async with s.get(f"{base}/?s={CHAT_ID}.{MSG_ID}." + "0" * 16) as r:
            check("wrong hash → 403", r.status == 403)
        async with s.get(f"{base}/?s=kachra") as r:
            check("bad format → 400", r.status == 400)
        async with s.get(f"{base}/?s={CHAT_ID}.{MSG_ID + 1}.{streamer.make_hash(CHAT_ID, MSG_ID + 1)}") as r:
            check("missing message → 404", r.status == 404)

        # 12. watch page error path (HTML error page, not JSON)
        async with s.get(f"{base}/?v={CHAT_ID}.{MSG_ID}." + "0" * 16) as r:
            body = await r.text()
            check(
                "watch bad-hash HTML error page",
                r.status == 403 and "html" in body.lower(),
            )

        # 13. audio + image player blocks
        for mime, needle in (("audio/mpeg", "<audio"), ("image/jpeg", "<img")):
            fake.messages[MSG_ID].document = FakeDocument()  # fresh doc har case me
            fake.messages[MSG_ID].document.mime_type = mime
            async with s.get(f"{base}/?v={token}") as r:
                body = await r.text()
                check(f"player block {mime}", needle in body)

        # 14. HEAD request
        async with s.head(f"{base}/?s={token}&n={name}") as r:
            check(
                "HEAD has Content-Length",
                r.status == 200 and r.headers.get("Content-Length") == str(DATA_SIZE),
            )

    await runner.cleanup()

    # 15. SECRET_KEY stability — validate() dobara chalao, same hash aana chahiye
    h1 = streamer.make_hash(CHAT_ID, MSG_ID)
    config.SECRET_KEY = ""
    config.validate()
    h2 = streamer.make_hash(CHAT_ID, MSG_ID)
    # expected = HMAC(SECRET_KEY, "chat:msg") jaisa hi config khud banata hai
    derived_key = hashlib.sha256(
        f"file-stream-bot:{os.environ['BOT_TOKEN']}".encode()
    ).hexdigest()
    expected = hmac.new(
        derived_key.encode(), f"{CHAT_ID}:{MSG_ID}".encode(), hashlib.sha256
    ).hexdigest()[:16]
    check(
        "SECRET_KEY stable across restarts (BOT_TOKEN derived)",
        h1 == h2 == expected,
        f"{h1} / {h2} / {expected}",
    )

    # 16. unit: _parse_token / parse_range / disposition
    check(
        "_parse_token negative chat id",
        _parse_token(f"{CHAT_ID}.{MSG_ID}.abcd1234abcd1234")
        == (CHAT_ID, MSG_ID, "abcd1234abcd1234"),
    )
    check("_parse_token junk → None", _parse_token("x.y") is None)
    check(
        "parse_range suffix",
        parse_range("bytes=-50", 1000) == (950, 999),
    )
    check(
        "parse_range open end",
        parse_range("bytes=100-", 1000) == (100, 999),
    )
    check("parse_range invalid → 'invalid'", parse_range("bytes=5000-", 1000) == "invalid")
    check("parse_range multi → None", parse_range("bytes=0-1,5-9", 1000) is None)
    check(
        "_disposition unicode safe",
        'filename*=UTF-8' in _disposition("attachment", "filé ✓.mp4"),
    )
    check(
        "human_size",
        streamer.human_size(0) == "0 B" and streamer.human_size(1536) == "1.5 KB",
    )

    # ── Remux / new-link checks ──────────────────────────────────────────
    class _FakeInfo:
        chat_id = CHAT_ID
        message_id = MSG_ID
        file_id = "FAKE"
        file_size = 100
        mime_type = "video/x-matroska"
        file_name = "movie.mkv"

    fi = _FakeInfo()
    check("needs_remux MKV → True", needs_remux(fi) is True)
    fi.mime_type = "video/mp4"
    check("needs_remux MP4 → False", needs_remux(fi) is False)
    fi.mime_type = "video/x-matroska"
    u = _urls(fi)
    check("_urls mp4 link (m=1)", "m=1" in u.get("mp4", ""))
    check("_urls mp4 token same as stream", f"s={CHAT_ID}.{MSG_ID}." in u["mp4"])
    cmd = _remux_cmd({"video": "h264", "audio": "aac"})
    check(
        "remux cmd copy mode",
        "-c:v" in cmd and "copy" in cmd and "empty_moov" in " ".join(cmd),
    )
    cmd2 = _remux_cmd({"video": "h264", "audio": "ac3"})
    check("remux cmd ac3 → aac re-encode", "aac" in cmd2 and "160k" in cmd2)
    check(
        "remux cmd probe fail → safe copy",
        "copy" in _remux_cmd({}),
    )

    print()
    if _failures:
        print(f"❌ {len(_failures)} test fail hue: {_failures}")
        return 1
    print("✅ Sab tests pass!")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
