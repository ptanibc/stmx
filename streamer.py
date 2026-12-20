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

import hashlib
import hmac
import logging
from dataclasses import dataclass

import config
from pyrogram.errors import FileReferenceExpired

log = logging.getLogger(__name__)

CHUNK_SIZE = 1024 * 1024  # 1 MiB — upload.GetFile ka maximum limit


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


async def iter_range(client, info: MediaInfo, start: int, end: int):
    """[start, end] (inclusive) bytes yield karta hai — chunk-aligned fetch + slicing.

    end = bada value (2^62-1) ka matlab: size unknown → poora file.
    FileReferenceExpired par message dobara fetch karke wahi byte se resume.
    """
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
