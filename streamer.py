"""
streamer.py — High-speed streaming engine

Kurigram (maintained pyrogram fork) ke apne downloader (`Client.stream_media`
→ `Client.get_file`) ke upar HTTP Range slicing ka thin layer. Kurigram ke
engine me already ye sab built-in hai:

  * media-DC session + auth export/import (Client.get_session, is_media=True)
  * 8-chunk parallel prefetch pipeline (speed!)
  * CDN redirect handling (temporary CDN session)
  * 1 MB chunks (upload.GetFile) — Bot API ki 20 MB limit se bind nahi,
    2 GB tak ki files direct stream hoti hain

Is file ka kaam: message → MediaInfo, HMAC-secured link hashes, aur
[start, end] byte-range ka exact stream (browser seek / VLC ke liye).
"""

import asyncio
import hashlib
import hmac
import logging
from dataclasses import dataclass

import config
from pyrogram.errors import FileReferenceExpired, FloodWait

log = logging.getLogger(__name__)

CHUNK_SIZE = 1024 * 1024  # 1 MiB — upload.GetFile ka maximum limit


class HelperPool:
    """Extra bot clients — har client ka apna MTProto transport.

    Ek session ki TCP throughput ~1.5-2 MB/s par cap hoti hai (ek hi
    session me 4/8/12 parallel chunks bhi plateau karte hain). N chhote
    helper clients = n alag connections = ~n x speed. Public API
    (stream_media) hi use hota hai — koi raw internals nahi.
    """

    def __init__(self, clients):
        self.clients = list(clients)
        self._i = 0

    def next(self):
        if not self.clients:
            return None
        c = self.clients[self._i % len(self.clients)]
        self._i += 1
        return c

    def __len__(self):
        return len(self.clients)

    def __bool__(self):
        return bool(self.clients)


async def _fetch_chunk(client, file_id: str, offset_chunk: int, retries: int = 3) -> bytes:
    """Ek 1 MiB chunk laao — FloodWait par ruk kar dobara try."""
    for attempt in range(retries):
        try:
            buf = b""
            async for raw in client.stream_media(file_id, limit=1, offset=offset_chunk):
                buf += raw
            return buf
        except FloodWait as e:
            if attempt == retries - 1:
                raise
            wait = min(e.value, 30)
            log.info("FloodWait %ss (chunk %d) — %ss ruk kar retry", e.value, offset_chunk, wait)
            await asyncio.sleep(wait)
    return b""


async def _iter_range_parallel(pool: HelperPool, info: "MediaInfo", start: int, end: int):
    """Sliding-window parallel fetch — chunks order me yield hote hain.

    Window W = helpers x 4 (har helper par ~4 chunks in-flight).
    FileReferenceExpired: fresh reference lekar baaki chunks reschedule.
    """
    start_chunk, skip = divmod(start, CHUNK_SIZE)
    need = end - start + 1
    if need >= (1 << 61):
        need = None

    last_chunk = (
        None if need is None
        else start_chunk + -(-need // CHUNK_SIZE)  # ceil
    )
    window = max(len(pool) * 4, 4)
    pending = {}
    next_sched = start_chunk
    next_yield = start_chunk

    while True:
        # window bharo
        while len(pending) < window and (last_chunk is None or next_sched < last_chunk):
            c = pool.next()
            if c is None:
                break
            pending[next_sched] = asyncio.create_task(
                _fetch_chunk(c, info.file_id, next_sched)
            )
            next_sched += 1

        if not pending:
            return

        try:
            raw = await pending.pop(next_yield)
        except FileReferenceExpired:
            fresh = await get_media_info(pool.next(), info.chat_id, info.message_id)
            info.file_id = fresh.file_id
            log.info("File reference refresh (msg %s) — parallel chunks reschedule", info.message_id)
            for t in pending.values():
                t.cancel()
            pending.clear()
            next_sched = next_yield
            continue
        next_yield += 1

        if not raw:
            if need is None:
                return  # EOF
            continue  # known size: koi khaali chunk — aage badho

        if skip:
            if skip >= len(raw):
                skip -= len(raw)
                continue
            raw = raw[skip:]
            skip = 0

        if need is not None:
            take = min(len(raw), need)
            if take:
                yield raw[:take]
                need -= take
            if need <= 0:
                return
        else:
            yield raw


@dataclass
class MediaInfo:
    """Stream karne ke liye file ki zaroori details."""

    chat_id: int
    message_id: int
    file_id: str  # kurigram isse media DC, auth, CDN sab khud resolve karta hai
    file_size: int
    mime_type: str
    file_name: str

    @classmethod
    def from_message(cls, message) -> "MediaInfo":
        media = (
            message.document
            or message.video
            or message.audio
            or message.animation
            or message.photo
        )
        if media is None:
            raise ValueError("Is message me koi streamable file nahi hai.")

        # Photo ka size PhotoSize list me hota hai, document/video direct file_size.
        size = getattr(media, "file_size", None)
        if not size and getattr(media, "sizes", None):
            sizes = [s.file_size for s in media.sizes if getattr(s, "file_size", None)]
            size = max(sizes) if sizes else 0

        is_photo = message.photo is not None and message.document is None
        name = getattr(media, "file_name", None)
        if not name:
            ext = (media.mime_type or "file").split("/")[-1] or "bin"
            name = f"{message.id}.{ext}"

        return cls(
            chat_id=int(message.chat.id),
            message_id=message.id,
            file_id=media.file_id,
            file_size=int(size or 0),
            mime_type=media.mime_type
            or ("image/jpeg" if is_photo else "application/octet-stream"),
            file_name=name,
        )


async def get_media_info(client, chat_id: int, message_id: int) -> MediaInfo:
    """Message fetch karke MediaInfo banao (har request par fresh — file_reference expire hota hai)."""
    msg = await client.get_messages(chat_id, message_id)
    if not msg:
        raise ValueError("Message nahi mila (delete ho gaya ya galat link).")
    return MediaInfo.from_message(msg)


def make_hash(chat_id: int, message_id: int) -> str:
    """Link ke liye short HMAC hash — SECRET_KEY ke bina link guess nahi ho sakta."""
    msg = f"{chat_id}:{message_id}".encode()
    return hmac.new(config.SECRET_KEY.encode(), msg, hashlib.sha256).hexdigest()[:16]


def verify_hash(chat_id: int, message_id: int, token: str) -> bool:
    return hmac.compare_digest(make_hash(chat_id, message_id), token or "")


def human_size(num: float) -> str:
    num = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            return f"{num:.1f} {unit}" if unit != "B" else f"{int(num)} B"
        num /= 1024


async def iter_range(client, info: MediaInfo, start: int, end: int, pool: HelperPool | None = None):
    """[start, end] (inclusive) bytes yield karta hai — chunk-aligned fetch + slicing.

    pool diya ho to helper clients se parallel fetch hota hai (speed!);
    fail hone par wahi byte se sequential fallback (refresh logic ke saath).
    end = bada value (2^62-1) ka matlab: size unknown → poora file.
    """
    if pool is not None and len(pool):
        sent = 0
        try:
            async for chunk in _iter_range_parallel(pool, info, start, end):
                sent += len(chunk)
                yield chunk
            return
        except (FileReferenceExpired, FloodWait) as e:
            log.warning(
                "Parallel fetch fail (%s) — sequential fallback resume at +%d bytes",
                e.__class__.__name__, sent,
            )
            fresh = await get_media_info(client, info.chat_id, info.message_id)
            info.file_id = fresh.file_id
            async for chunk in iter_range(client, info, start + sent, end):
                yield chunk
            return

    start_chunk, skip = divmod(start, CHUNK_SIZE)
    need = end - start + 1
    unknown = need >= (1 << 61)
    if unknown:
        need = None

    for attempt in range(3):
        sent = 0
        try:
            limit = 0 if unknown else (end // CHUNK_SIZE) - start_chunk + 1
            async for raw in client.stream_media(
                info.file_id, limit=limit, offset=start_chunk
            ):
                if skip:
                    if skip >= len(raw):
                        skip -= len(raw)
                        continue
                    raw = raw[skip:]
                    skip = 0

                if need is not None and sent + len(raw) > need:
                    raw = raw[: need - sent]

                yield raw
                sent += len(raw)

                if need is not None and sent >= need:
                    return
            return
        except FileReferenceExpired:
            if attempt == 2:
                raise
            fresh = await get_media_info(client, info.chat_id, info.message_id)
            info.file_id = fresh.file_id
            skip += sent  # wahi byte se resume karo
            log.info("File reference refresh hua (msg %s) — resume at +%d bytes", info.message_id, sent)
