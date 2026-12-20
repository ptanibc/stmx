"""
bot.py — Telegram File Stream Bot
=================================
Koi bhi file bhejo (2 GB tak) aur turant:
  * ▶️ Watch page  (browser me video/audio player)
  * ⬇️ High-speed download link
  * 📺 VLC stream link

Stack: Pyrogram (MTProto) + aiohttp web server — Render free tier ready.

Chalane ke liye:  python bot.py   (env vars set karke — README.md padho)
"""

import asyncio
import html as html_mod
import json as json_mod
import logging
import re
import shutil
import urllib.parse
from string import Template

from aiohttp import web
from pyrogram import Client, idle, filters
from pyrogram.handlers import MessageHandler
from pyrogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)

import config
import streamer
from streamer import MediaInfo, human_size, make_hash, verify_hash

log = logging.getLogger("bot")

# Pyrogram 2.2+: link preview disable karne ka naya tarika
# (purana `disable_web_page_preview=True` kwarg hata diya gaya hai — TypeError deta tha)
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

# ── Access control ─────────────────────────────────────────────────────
AUTH_FILTER = filters.user(list(config.AUTH_USERS)) if config.AUTH_USERS else filters.all

FILE_FILTER = (
    filters.document
    | filters.video
    | filters.audio
    | filters.photo
    | filters.animation
)


# ── Chhote helpers ─────────────────────────────────────────────────────
def _urls(info: MediaInfo) -> dict:
    """Ek file ke saare links banao (HMAC hash protected).

    Sandbox preview gateway deep paths (/watch/...) reliably route nahi
    karta — isliye links query-param form me hain (/?v=..., /?s=...).
    Ye Render jaise hosts par bhi bilkul waise hi chalte hain.
    """
    h = make_hash(info.chat_id, info.message_id)
    base = config.BASE_URL
    token = f"{info.chat_id}.{info.message_id}.{h}"
    name = urllib.parse.quote(info.file_name, safe="")
    stream = f"{base}/?s={token}&n={name}"
    return {
        "watch": f"{base}/?v={token}",
        "stream": stream,
        "mp4": f"{base}/?s={token}&m=1",  # on-the-fly MP4 remux (browser playback)
        "probe": f"{base}/?s={token}&probe=1",  # JSON info (audio tracks etc.)
        "dl": f"{base}/?s={token}&n={name}&dl=1",
        "vlc": "vlc://" + stream,
    }


def _disposition(mode: str, filename: str) -> str:
    """RFC 5987 safe Content-Disposition header."""
    fallback = filename.encode("ascii", "ignore").decode().replace('"', "").replace("\\", "")
    fallback = fallback or "file"
    quoted = urllib.parse.quote(filename, safe="")
    return f'{mode}; filename="{fallback}"; filename*=UTF-8\'\'{quoted}'


def parse_range(header: str, size: int):
    """HTTP Range header parse karo → (start, end) | None | 'invalid'."""
    if not header or not size or "," in header:
        return None
    m = re.match(r"^bytes=(\d*)-(\d*)$", header.strip())
    if not m or (not m.group(1) and not m.group(2)):
        return None
    if m.group(1):
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else size - 1
    else:  # bytes=-N → last N bytes
        start = max(0, size - int(m.group(2)))
        end = size - 1
    if start > end or start >= size:
        return "invalid"
    return start, min(end, size - 1)


def json_error(status: int, message: str) -> web.Response:
    return web.json_response({"ok": False, "error": message}, status=status)


# ── On-the-fly MP4 remux (MKV/AVI ko browser me chalane ke liye) ──────
# Safari/Chrome MKV nahi chala sakte — ffmpeg se stream-copy karke
# fragmented MP4 (fMP4) bana dete hain: re-encode nahi, CPU bahut kam,
# playback turant start hota hai. Probe se pata chalta hai ki audio
# track (AC3/DTS) browser-compatible hai ya nahi; nahi hai to audio
# AAC me re-encode hota hai (video copy hi rehta hai).
FFMPEG = shutil.which("ffmpeg") or ""

_BROWSERSAFE = ("mp4", "webm", "3gpp", "ogg", "mpeg", "aac", "wav", "flac")


def needs_remux(info: MediaInfo) -> bool:
    """MKV/AVI/WMV/FLV jaise containers browser me nahi chalte — remux chahiye."""
    mime = (info.mime_type or "").lower()
    if mime.startswith(("video/", "audio/")):
        return not any(x in mime for x in _BROWSERSAFE)
    return False


def _browser_playable(info: MediaInfo) -> bool:
    """Ye file ka <video>/<audio> tag browser me seedha chalega?"""
    return not needs_remux(info)


async def _probe_codecs(client, info: MediaInfo, pool=None) -> dict:
    """Pehle ~6MB se ffprobe karke codecs + audio tracks (languages) lao.

    Result 15 min cache hota hai (har request par 6MB re-fetch nahi).
    Fail hone par {} — tab ffmpeg safe-copy mode use karega.
    """
    import tempfile
    import time
    import os as _os

    cache_key = (info.chat_id, info.message_id)
    cached = _PROBE_CACHE.get(cache_key)
    if cached and time.time() - cached[0] < _PROBE_TTL:
        return cached[1]

    path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".probe", delete=False) as tf:
            path = tf.name
            got = 0
            async for chunk in streamer.iter_range(
                client, info, 0, 6 * 1024 * 1024 - 1, pool=pool
            ):
                tf.write(chunk)
                got += len(chunk)
                if got >= 6 * 1024 * 1024:
                    break
        if got < 1024:
            return {}
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "quiet", "-print_format", "json",
            "-show_streams", path,
            stdout=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
        data = json_mod.loads(out.decode() or "{}")
        codecs = {}
        tracks = []
        for st in data.get("streams", []):
            key = st.get("codec_type")
            name = (st.get("codec_name") or "").lower()
            if key in ("video", "audio") and key not in codecs:
                codecs[key] = name
            if key == "audio":
                lang = ((st.get("tags") or {}).get("language") or "und").lower()
                tracks.append({
                    "n": len(tracks),  # -map 0:a:N ka N
                    "lang": lang,
                    "codec": name,
                    "default": bool((st.get("disposition") or {}).get("default")),
                })
        codecs["tracks"] = tracks
        _PROBE_CACHE[cache_key] = (time.time(), codecs)
        return codecs
    except Exception as e:
        log.debug("Probe fail (%s) — copy mode use hoga", e)
        return {}
    finally:
        if path:
            try:
                _os.unlink(path)
            except OSError:
                pass


_PROBE_CACHE: dict = {}
_PROBE_TTL = 900  # 15 min

# ISO 639-2 → readable (common movie-audio languages)
LANG_NAMES = {
    "hin": "Hindi", "tam": "Tamil", "tel": "Telugu", "eng": "English",
    "mal": "Malayalam", "kan": "Kannada", "ben": "Bengali", "urd": "Urdu",
    "pun": "Punjabi", "mar": "Marathi", "guj": "Gujarati", "mlt": "Multi",
    "und": "Unknown", "jpn": "Japanese", "kor": "Korean", "chi": "Chinese",
    "spa": "Spanish", "fre": "French", "ger": "German", "ara": "Arabic",
}


def _track_label(t: dict) -> str:
    name = LANG_NAMES.get(t["lang"], t["lang"].upper())
    label = f"Track {t['n'] + 1}: {name}"
    if t.get("default"):
        label += " (Default)"
    return label


def _remux_cmd(codecs: dict, a_pos: int = 0) -> list:
    """ffmpeg args: video copy, audio compatible (AAC) ho to copy warna AAC re-encode.

    a_pos = kaunsa audio track (0 = pehla, probe ke order me).
    Note: sirf AAC copy hota hai — MP3/AC3 ko bhi AAC me convert karte
    hain (MP3-in-MP4 par kuch browsers, khaas Safari, atak jaate hain).
    """
    tail = [
        "-movflags", "frag_keyframe+empty_moov+default_base_moof",
        "-f", "mp4", "pipe:1",
    ]
    if not codecs:
        # Probe fail → safe generic: jo streams milen copy kar do
        # (optional maps — audio-only file par bhi error nahi aayega)
        return [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
            "-map", "0:v:0?", "-map", f"0:a:{a_pos}?", "-c", "copy", *tail,
        ]
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0"]
    if "video" in codecs:
        cmd += ["-map", "0:v:0", "-map", f"0:a:{a_pos}?"]
        cmd += ["-c:v", "copy"]
        if codecs.get("audio") == "aac":
            cmd += ["-c:a", "copy"]
        else:
            cmd += ["-c:a", "aac", "-b:a", "160k", "-ac", "2"]
    else:  # probe ne confirm kiya — audio-only file
        if codecs.get("audio") == "aac":
            cmd += ["-map", f"0:a:{a_pos}", "-c:a", "copy"]
        else:
            cmd += ["-map", f"0:a:{a_pos}", "-c:a", "aac", "-b:a", "160k"]
    return cmd + tail


async def _serve_remux(request: web.Request, info: MediaInfo) -> web.StreamResponse:
    """Telegram stream → ffmpeg pipe → fragmented MP4 HTTP response."""
    if request.method == "HEAD":
        return web.Response(status=200, headers={"Content-Type": "video/mp4"})

    codecs = await _probe_codecs(request.app["client"], info, pool=request.app.get("pool"))
    tracks = codecs.get("tracks") or []
    try:
        a_pos = int(request.query.get("a", "0") or 0)
    except ValueError:
        a_pos = 0
    if a_pos < 0 or (tracks and a_pos >= len(tracks)):
        a_pos = 0
    cmd = _remux_cmd(codecs, a_pos)
    log.info(
        "Remux start: %s (audio track %d/%s) — %s",
        info.file_name, a_pos + 1, len(tracks) or "?", " ".join(cmd[cmd.index("-i") + 2:]),
    )

    resp = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "video/mp4",
            "Cache-Control": "no-store",
            "Content-Disposition": _disposition("inline", info.file_name),
        },
    )
    await resp.prepare(request)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def feed_input():
        try:
            async for chunk in streamer.iter_range(
                request.app["client"], info, 0, (1 << 62) - 1,
                pool=request.app.get("pool"),
            ):
                proc.stdin.write(chunk)
                await proc.stdin.drain()
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    async def drain_stderr():
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                if len(stderr_log) < 20:
                    stderr_log.append(line.decode(errors="ignore").strip())
        except Exception:
            pass

    stderr_log: list = []
    feeder = asyncio.create_task(feed_input())
    errer = asyncio.create_task(drain_stderr())

    wrote = 0
    try:
        while True:
            chunk = await proc.stdout.read(256 * 1024)
            if not chunk:
                break
            await resp.write(chunk)
            wrote += len(chunk)
        await resp.write_eof()
    except (ConnectionResetError, asyncio.CancelledError):
        log.debug("Client ne remux stream rok di (pause/close) — normal hai")
    except Exception:
        log.exception("Remux ke beech error (file: %s)", info.file_name)
    finally:
        feeder.cancel()
        for task in (feeder, errer):
            try:
                await asyncio.wait_for(task, timeout=3)
            except Exception:
                pass
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        if wrote:
            log.info("Remux done: %s — %d bytes (exit %s)", info.file_name, wrote, proc.returncode)
        else:
            log.error("Remux ne 0 bytes diye: %s — stderr: %s", info.file_name, stderr_log[:5])
    return resp


def sync_base_url(request: web.Request) -> None:
    """Proxy/gateway ke forwarded headers se BASE_URL auto-correct karo.

    ZCode Sites / preview jaise reverse proxies ke peeche Host header
    internal hota hai — asli public host X-Forwarded-Host me aata hai aur
    scheme X-Forwarded-Proto me. Pehli external request par BASE_URL wahi
    ho jata hai — iske baad ke saare links public URL se banenge.

    Explicit BASE_URL (env/default ke alawa, jaise tunnel URL) kabhi
    override nahi hota — warna preview-panel requests usko flip kar deti.
    """
    host = (
        request.headers.get("X-Forwarded-Host")
        or request.headers.get("Host")
        or ""
    ).strip().lower()
    if not host or host.split(":")[0] in ("127.0.0.1", "localhost", "0.0.0.0"):
        return
    scheme = (request.headers.get("X-Forwarded-Proto") or "https").strip()
    url = f"{scheme}://{host}"
    if url == config.BASE_URL:
        return
    protected = bool(
        config.BASE_URL
        and not config.BASE_URL.endswith("fcapp.run")
        and not config.BASE_URL.startswith(("http://localhost", "http://127.0.0."))
    )
    if protected:
        return
    config.BASE_URL = url
    log.info("BASE_URL auto-update: %s (forwarded headers se)", url)


# ── Telegram handlers ──────────────────────────────────────────────────
async def start_handler(client: Client, message: Message):
    uid = message.from_user.id if message.from_user else "?"
    auth_line = (
        "✅ Aap **allowed users** me ho — files bhej sakte ho."
        if not config.AUTH_USERS or uid in config.AUTH_USERS
        else "⛔ Aap allowed list me **nahi** ho. Apni ID admin ko do."
    )
    await message.reply_text(
        f"👋 **Welcome!**\n\n"
        f"Ye bot kisi bhi Telegram file ka **instant Stream + Download link** "
        f"banata hai — browser me watch karo ya **VLC** me chalao.\n\n"
        f"**Kaise use karein:**\n"
        f"• Koi bhi file bhejo (video, audio, document — 2 GB tak)\n"
        f"• Turant links milenge: watch page, fast download aur VLC link\n\n"
        f"🆔 Aapki ID: `{uid}`\n{auth_line}",
        link_preview_options=NO_PREVIEW,
    )


async def help_handler(client: Client, message: Message):
    await message.reply_text(
        "**ℹ️ Help**\n\n"
        "• Koi file bhejo → links milenge (watch / download / VLC)\n"
        "• `/id` → apni Telegram ID dekho\n"
        "• Links private hote hain (HMAC-protected) — sirf allowed users ki files "
        "process hoti hain, par link jo bhi rakhega wo use kar sakta hai\n"
        "• Browser: link khulo, player me seek bhi kar sakte ho\n"
        "• VLC: link copy karo → Media → Open Network Stream → paste → Play",
        link_preview_options=NO_PREVIEW,
    )


async def id_handler(client: Client, message: Message):
    uid = message.from_user.id if message.from_user else message.chat.id
    await message.reply_text(f"🆔 Aapki Telegram ID: `{uid}`")


async def file_handler(client: Client, message: Message):
    """File aane par link banao aur buttons ke saath reply karo."""
    try:
        info = MediaInfo.from_message(message)
        urls = _urls(info)

        log.info(
            "File received: %s (%s) chat=%s msg=%s — watch=%s dl=%s",
            info.file_name,
            human_size(info.file_size),
            info.chat_id,
            info.message_id,
            urls["watch"],
            urls["dl"],
        )

        # BASE_URL abhi pata nahi (khali ya localhost) — links host ke bina
        # banenge jo Telegram me khulenge hi nahi. Isliye buttons ke bina
        # clear hint bhejo: pehle web page ek baar kholo, phir file dobara.
        if not config.BASE_URL or config.BASE_URL.startswith(
            ("http://localhost", "http://127.0.0.")
        ):
            await message.reply_text(
                "⚠️ **Pehle web page kholo, phir file dobara bhejo!**\n\n"
                "Abhi bot ka public URL pata nahi hai (BASE_URL set nahi hai), "
                "isliye is file ke links sahi nahi banenge.\n\n"
                "👉 Is file ka **watch/download page ek baar browser me kholo** "
                "(deployed site ka URL), ye bot ko apna public address bata dega. "
                "Uske baad agla file bhejo — links sahi banenge.",
                link_preview_options=NO_PREVIEW,
            )
            return

        text = (
            f"✅ **Link Ready!**\n\n"
            f"📁 File: `{info.file_name}`\n"
            f"📦 Size: **{human_size(info.file_size)}**\n\n"
            f"▶️ **Watch & Stream** ya ⬇️ **Download** button dabao.\n\n"
            f"📺 **VLC ke liye** ye link copy karo:\n"
            f"`{urls['stream']}`"
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("▶️ Watch & Stream", url=urls["watch"]),
                    InlineKeyboardButton("⬇️ Fast Download", url=urls["dl"]),
                ]
            ]
        )
        await message.reply_text(text, reply_markup=kb, link_preview_options=NO_PREVIEW)
    except Exception:
        log.exception("File process karne me error")
        await message.reply_text(
            "❌ Link banate waqt error aaya. Thodi der baad dobara try karo."
        )


# ── Web pages ──────────────────────────────────────────────────────────
PAGE_CSS = """
:root{--bg:#0a0a0f;--card:#141420;--line:#262637;--txt:#f2f2f7;--mut:#9a9ab0;--red:#e5395f}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font-family:system-ui,-apple-system,'Segoe UI',Roboto,'Noto Sans',sans-serif}
.wrap{max-width:680px;margin:0 auto;padding:clamp(12px,3vw,28px)}
.tag{color:var(--red);font-size:clamp(.72rem,3vw,.85rem);font-weight:700;letter-spacing:.09em;text-transform:uppercase;margin-top:6px;display:block}
h1{font-size:clamp(.98rem,3.6vw,1.18rem);line-height:1.45;word-break:break-word;margin:12px 2px 10px}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin:0 2px 14px}
.chip{background:var(--card);border:1px solid var(--line);border-radius:999px;padding:6px 12px;font-size:clamp(.72rem,2.6vw,.82rem);color:var(--mut)}
.player{background:#000;border-radius:18px;overflow:hidden;border:1px solid var(--line);margin-bottom:14px}
.player video{width:100%;max-width:100%;display:block;aspect-ratio:16/9;background:#000;object-fit:contain}
.player audio{width:100%;display:block;padding:18px 0;background:#000}
.player img.preview{width:100%;max-width:100%;display:block}
.noplay{aspect-ratio:16/9;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:10px;color:var(--mut);font-size:clamp(.85rem,3vw,.95rem);padding:18px;text-align:center}
.apps{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:10px}
.apps.single{grid-template-columns:1fr}
.pbtn{display:flex;align-items:center;justify-content:center;gap:10px;min-height:52px;border-radius:14px;font-weight:700;font-size:clamp(.92rem,3vw,1.02rem);text-decoration:none;color:#fff;border:1px solid}
.pbtn.mx{background:linear-gradient(180deg,#2b57c8,#1d3f9e);border-color:#3d6ae0}
.pbtn.vlc{background:linear-gradient(180deg,#c96f14,#a35308);border-color:#e28a2b}
.icon{width:26px;height:26px;border-radius:8px;background:rgba(255,255,255,.2);display:inline-flex;align-items:center;justify-content:center;font-size:13px}
.audrow{display:flex;align-items:center;gap:10px;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:10px 12px;margin-bottom:10px}
.audlabel{font-size:clamp(.82rem,3vw,.92rem);font-weight:700;color:var(--txt);white-space:nowrap}
.audsel{flex:1;min-height:42px;background:#0b0b12;color:var(--txt);border:1px solid var(--line);border-radius:10px;padding:6px 10px;font-size:clamp(.85rem,3vw,.95rem);font-family:inherit;outline:none;-webkit-appearance:none;appearance:none}
.dl{display:flex;align-items:center;justify-content:center;gap:10px;width:100%;min-height:56px;border-radius:14px;background:linear-gradient(180deg,#ee4b63,#d32f4b);color:#fff;font-weight:800;font-size:clamp(1rem,3.4vw,1.12rem);text-decoration:none;margin:4px 0 12px;box-shadow:0 8px 24px rgba(227,49,78,.25)}
.row2{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:14px}
.ghost{display:flex;align-items:center;justify-content:center;gap:8px;min-height:46px;border-radius:12px;border:1px solid var(--line);background:var(--card);color:var(--txt);font-weight:600;font-size:clamp(.85rem,3vw,.95rem);text-decoration:none;cursor:pointer;font-family:inherit}
button.ghost{padding:0 8px}
.tip{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:12px 14px;font-size:clamp(.8rem,3vw,.9rem);line-height:1.7;color:var(--mut);margin-top:4px}
.tip b{color:var(--txt)}
.tip code{background:#0b0b12;border:1px solid var(--line);border-radius:8px;padding:8px 10px;word-break:break-all;display:block;margin-top:8px;color:var(--txt);font-size:.78rem}
footer{margin:22px 0 8px;text-align:center;color:var(--mut);font-size:.8rem}
footer a{color:var(--red);text-decoration:none}
ul.f{line-height:1.95;color:var(--mut);padding-left:1.1em}
@media(max-width:520px){.apps,.row2{grid-template-columns:1fr}}
"""

# Platform-aware external-player buttons (Android intent / iOS vlc://)
# + audio track selector (probe JSON se bharta hai, switch par remux URL)
PLAYER_JS = Template(
    """<script>
(function(){
var u="$STREAMURL",mp4="$MP4URL";
var ua=navigator.userAgent||"";
var ios=/iPhone|iPad|iPod/i.test(ua)||(ua.indexOf("Macintosh")>-1&&navigator.maxTouchPoints>1);
var and=/Android/i.test(ua);
var mx=document.getElementById("mxBtn"),vlc=document.getElementById("vlcBtn"),apps=document.getElementById("apps");
var rest=u.replace(/^https?:\\/\\//,"");
if(vlc){vlc.href=ios?("vlc://"+u):("intent://"+rest+"#Intent;scheme=https;package=org.videolan.vlc;end");}
if(mx){mx.href="intent://"+rest+"#Intent;scheme=https;package=com.mxtech.videoplayer.ad;end";}
if(ios&&mx){mx.style.display="none";apps.className="apps single";}
if(!ios&&!and&&apps){apps.style.display="none";}
var sel=document.getElementById("audsel"),row=document.getElementById("audrow");
if(sel&&row){
fetch("$PROBEURL").then(function(r){return r.json()}).then(function(d){
var tr=(d&&d.tracks)||[];
if(tr.length>1){
row.style.display="flex";
tr.forEach(function(t,i){
var o=document.createElement("option");
o.value=i;o.textContent=t.label||("Track "+(i+1)+" ("+t.lang+")");
if(t.default){o.selected=true;}
sel.appendChild(o);
});
var v=document.querySelector("video");
var def=tr.findIndex(function(t){return t.default});
if(def>0&&v&&!v.currentTime){v.src=mp4+"&a="+def+"&cb="+Date.now();v.load();}
sel.onchange=function(){
if(!v){v=document.querySelector("video");if(!v)return;}
v.src=mp4+"&a="+sel.value+"&cb="+Date.now();
v.load();v.play();
};
}
}).catch(function(){});
}
})();
</script>"""
)

PAGE_TEMPLATE = Template(
    """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>$TITLE</title>
<style>$CSS</style>
</head><body><div class="wrap">
$BODY
<footer>Powered by <a href="https://t.me/$BOT">@$BOT</a> • High-Speed Telegram File Stream</footer>
</div>
<script>
(function(){var u="$STREAMURL";var b=document.getElementById('copy');
if(b){b.onclick=function(){navigator.clipboard.writeText(u).then(function(){b.textContent='✅ Copied!';},function(){window.prompt('Link:',u);});};}
})();
</script>
</body></html>"""
)


def _no_preview_block(msg: str) -> str:
    return (
        '<div class="player"><div class="noplay"><span style="font-size:2.1rem">📦</span>'
        f"<span>{msg} — neeche se <b>Download</b> karo ya VLC/MX Player app try karo.</span></div></div>"
    )


def _player_block(info: MediaInfo, urls: dict) -> str:
    mime = (info.mime_type or "").lower()
    name = html_mod.escape(info.file_name)
    if mime.startswith("image/"):
        return f'<div class="player"><img class="preview" src="{urls["stream"]}" alt="{name}"></div>'
    if mime.startswith("audio/"):
        src = urls["stream"] if _browser_playable(info) else (urls["mp4"] if FFMPEG else "")
        if src:
            return f'<div class="player"><audio controls playsinline preload="metadata" src="{src}"></audio></div>'
        return _no_preview_block("Is audio format ka browser preview nahi hai")
    if mime.startswith("video/"):
        if _browser_playable(info):
            src = urls["stream"]
        elif FFMPEG:
            src = urls["mp4"]  # on-the-fly MP4 remux
        else:
            src = ""
        if src:
            return (
                f'<div class="player"><video controls playsinline preload="metadata" '
                f'src="{src}"></video></div>'
            )
        return _no_preview_block("Browser MKV/AVI nahi chala sakta (ffmpeg bhi nahi hai)")
    return _no_preview_block("Is file type ka in-browser preview nahi hai")


def render_watch_page(info: MediaInfo, urls: dict, bot_username: str) -> str:
    size = human_size(info.file_size)
    chips = (
        f'<div class="chips"><span class="chip">📦 {size}</span>'
        f'<span class="chip">🎞 {html_mod.escape(info.mime_type)}</span>'
        + ('<span class="chip">⚡ MP4 Mode</span>' if needs_remux(info) and FFMPEG else "")
        + "</div>"
    )
    body = (
        f'<span class="tag">🎬 Now Streaming</span>'
        f"<h1>{html_mod.escape(info.file_name)}</h1>"
        f"{chips}"
        f"{_player_block(info, urls)}"
        f'<div class="audrow" id="audrow" style="display:none">'
        f'<span class="audlabel">🔊 Audio Track</span>'
        f'<select class="audsel" id="audsel"></select></div>'
        '<div class="apps" id="apps">'
        '<a class="pbtn mx" id="mxBtn" href="#" rel="nofollow"><span class="icon">▶</span>MX Player</a>'
        '<a class="pbtn vlc" id="vlcBtn" href="#"><span class="icon">▶</span>VLC Player</a>'
        "</div>"
        f'<a class="dl" href="{urls["dl"]}">⬇️ Download File ({size})</a>'
        '<div class="row2">'
        f'<button class="ghost" id="copy">📋 Copy Stream Link</button>'
        f'<a class="ghost" href="{urls["vlc"]}">📺 VLC — Desktop</a>'
        "</div>"
        '<div class="tip">'
        "🖥 <b>Browser me video nahi chal rahi?</b> MKV/AC3 jaise formats browser "
        "support nahi karte — upar ke <b>MX Player / VLC Player</b> button se app me "
        "kholo (seek + full speed), ya seedha Download karo.<br>"
        "📺 <b>Manual VLC:</b> VLC → Media → Open Network Stream → ye link paste karo: "
        f"<code>{urls['stream']}</code>"
        "</div>"
        + str(
            PLAYER_JS.substitute(
                STREAMURL=urls["stream"], MP4URL=urls["mp4"], PROBEURL=urls["probe"]
            )
        )
    )
    return PAGE_TEMPLATE.substitute(
        TITLE=html_mod.escape(info.file_name),
        CSS=PAGE_CSS,
        BODY=body,
        BOT=bot_username,
        STREAMURL=urls["stream"],
    )


def render_index_page(bot_username: str) -> str:
    body = (
        '<div class="tag">⚡ Telegram File Stream Bot</div>'
        "<h1>Files bhejo — instant stream &amp; download links pao</h1>"
        '<ul class="f">'
        "<li>🎬 Browser me seedha video/audio <b>watch</b> karo (seek support)</li>"
        "<li>⬇️ <b>High-speed download</b> — 1 GB file bhi minutes me</li>"
        "<li>📺 VLC / MX Player me <b>network stream</b> chalega</li>"
        "<li>📦 2 GB tak ki files — download kiye bina direct stream</li>"
        "</ul>"
        '<div class="tip">Bot ko Telegram par kholo: <a href="https://t.me/'
        f'{bot_username}"> @{bot_username}</a> — koi file bhejo, link mil jayega.</div>'
    )
    return PAGE_TEMPLATE.substitute(
        TITLE="Telegram File Stream Bot",
        CSS=PAGE_CSS,
        BODY=body,
        BOT=bot_username,
        STREAMURL="",
    )


def render_error_page(title: str, msg: str, bot_username: str) -> str:
    body = f'<div class="tag">❌ {title}</div><h1>{html_mod.escape(msg)}</h1>'
    return PAGE_TEMPLATE.substitute(
        TITLE=title, CSS=PAGE_CSS, BODY=body, BOT=bot_username, STREAMURL=""
    )


# ── Web handlers ───────────────────────────────────────────────────────
async def handle_index(request: web.Request) -> web.StreamResponse:
    """Landing page + saare query-param routes.

    Sandbox preview gateway sirf "/" route karta hai (deep paths 400 dete
    hain), isliye watch/stream sab kuch query params se hote hain:
      /?v=<chat>.<msg>.<hash>           → watch page
      /?s=<chat>.<msg>.<hash>&n=<naam>  → stream (player/VLC)
      /?s=...&dl=1                      → download
    """
    sync_base_url(request)
    if request.query.get("v") or request.query.get("s"):
        return await _serve_query(request)
    return web.Response(
        text=render_index_page(request.app["bot_username"]),
        content_type="text/html",
    )


def _parse_token(raw: str):
    """'-100123.42.abcdef0123456789' → (chat_id, msg_id, hash) | None."""
    parts = (raw or "").split(".")
    if len(parts) != 3:
        return None
    try:
        return int(parts[0]), int(parts[1]), parts[2]
    except ValueError:
        return None


async def _load_query_info(request: web.Request):
    """Query token verify karo + file info lao. (err, info) tuple return karta hai."""
    tok = _parse_token(request.query.get("v") or request.query.get("s") or "")
    if not tok:
        return json_error(400, "Bad link format"), None
    chat_id, msg_id, h = tok
    if not verify_hash(chat_id, msg_id, h):
        return json_error(403, "Invalid link token"), None
    try:
        info = await streamer.get_media_info(request.app["client"], chat_id, msg_id)
    except ValueError as e:
        return json_error(404, str(e)), None
    return None, info


async def _serve_query(request: web.Request) -> web.StreamResponse:
    """?v= → watch page, ?s= → stream/download."""
    if request.query.get("v"):
        err, info = await _load_query_info(request)
        if err:
            return web.Response(
                text=render_error_page(
                    "Link Error", "Link galat hai ya file delete ho gayi.",
                    request.app["bot_username"],
                ),
                status=err.status,
                content_type="text/html",
            )
        urls = _urls(info)
        return web.Response(
            text=render_watch_page(info, urls, request.app["bot_username"]),
            content_type="text/html",
        )

    # probe=1 → JSON info (audio tracks etc.) — watch page ka dropdown isse bharta hai
    if request.query.get("probe") == "1":
        err, info = await _load_query_info(request)
        if err:
            return err
        codecs = await _probe_codecs(request.app["client"], info, pool=request.app.get("pool"))
        tracks = [{**t, "label": _track_label(t)} for t in (codecs.get("tracks") or [])]
        return web.json_response({
            "ok": True,
            "video": codecs.get("video"),
            "audio": codecs.get("audio"),
            "tracks": tracks,
            "remux": bool(FFMPEG),
        })

    # m=1 → on-the-fly MP4 remux (MKV/AVI ko browser me chalane ke liye)
    if request.query.get("m") == "1":
        if not FFMPEG:
            return json_error(503, "Remux available nahi hai (ffmpeg missing)")
        err, info = await _load_query_info(request)
        if err:
            return err
        return await _serve_remux(request, info)

    err, info = await _load_query_info(request)
    if err:
        return err
    return await _serve_media(request, info, request.query.get("dl") == "1")


async def handle_health(request: web.Request) -> web.Response:
    sync_base_url(request)
    return web.json_response({"ok": True, "status": "alive"})


async def _load_info(request: web.Request):
    """Link verify karo + file info lao. (response, info) tuple return karta hai."""
    try:
        chat_id = int(request.match_info["chat_id"])
        msg_id = int(request.match_info["msg_id"])
    except ValueError:
        return json_error(400, "Bad link format"), None

    if not verify_hash(chat_id, msg_id, request.match_info["h"]):
        return json_error(403, "Invalid link token"), None

    try:
        info = await streamer.get_media_info(request.app["client"], chat_id, msg_id)
    except ValueError as e:
        return json_error(404, str(e)), None
    return None, info


async def handle_watch(request: web.Request) -> web.Response:
    sync_base_url(request)
    err, info = await _load_info(request)
    if err:
        msg = "Link galat hai ya file delete ho gayi."
        return web.Response(
            text=render_error_page("Link Error", msg, request.app["bot_username"]),
            status=err.status,
            content_type="text/html",
        )
    urls = _urls(info)
    return web.Response(
        text=render_watch_page(info, urls, request.app["bot_username"]),
        content_type="text/html",
    )


async def _serve_media(request: web.Request, info: MediaInfo, as_attachment: bool) -> web.StreamResponse:
    """File ko HTTP response me stream karo (Range/seek support ke saath)."""
    size = info.file_size

    rng = parse_range(request.headers.get("Range"), size)
    if rng == "invalid":
        resp = web.Response(status=416)
        resp.headers["Content-Range"] = f"bytes */{size}"
        return resp

    headers = {
        "Content-Type": info.mime_type,
        "Accept-Ranges": "bytes",
        "Content-Disposition": _disposition(
            "attachment" if as_attachment else "inline", info.file_name
        ),
    }

    if rng:
        start, end = rng
        status = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        headers["Content-Length"] = str(end - start + 1)
    elif size:
        start, end = 0, size - 1
        status = 200
        headers["Content-Length"] = str(size)
    else:  # size unknown → poora file stream karo
        start, end = 0, (1 << 62) - 1
        status = 200

    # HEAD request (download managers pehle HEAD bhejte hain) — headers
    # only, body stream na karo warna bekar ka Telegram download hota hai.
    if request.method == "HEAD":
        return web.Response(status=status, headers=headers)

    resp = web.StreamResponse(status=status)
    for key, value in headers.items():
        resp.headers[key] = value

    await resp.prepare(request)
    try:
        async for chunk in streamer.iter_range(
            request.app["client"], info, start, end,
            pool=request.app.get("pool"),
        ):
            await resp.write(chunk)
        await resp.write_eof()
    except (ConnectionResetError, asyncio.CancelledError):
        log.debug("Client ne stream rok di (pause/close) — normal hai")
    except Exception:
        log.exception("Stream ke beech error (file: %s)", info.file_name)
    return resp


async def handle_stream(request: web.Request) -> web.StreamResponse:
    """Purana path-style route (/stream/..., /dl/...) — Render jaise hosts ke liye."""
    sync_base_url(request)
    err, info = await _load_info(request)
    if err:
        return err
    return await _serve_media(
        request, info, request.path.startswith("/dl/") or request.query.get("dl") == "1"
    )


def create_app(client=None, bot_username: str = "this_bot") -> web.Application:
    app = web.Application()
    app["client"] = client
    app["bot_username"] = bot_username
    app.router.add_get("/", handle_index)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/watch/{chat_id}/{msg_id}/{h}", handle_watch)
    app.router.add_get("/stream/{chat_id}/{msg_id}/{h}/{filename}", handle_stream)
    app.router.add_get("/dl/{chat_id}/{msg_id}/{h}/{filename}", handle_stream)
    return app


# ── Main ───────────────────────────────────────────────────────────────
async def main():
    config.validate()

    bot = Client(
        "file-stream-bot",
        api_id=config.API_ID,
        api_hash=config.API_HASH,
        bot_token=config.BOT_TOKEN,
        workers=8,
        sleep_threshold=10,
        in_memory=True,
        max_concurrent_transmissions=20,  # ek saath kai HTTP streams parallel
    )
    bot.add_handler(MessageHandler(start_handler, filters.command("start") & AUTH_FILTER))
    bot.add_handler(MessageHandler(help_handler, filters.command("help") & AUTH_FILTER))
    bot.add_handler(MessageHandler(id_handler, filters.command("id")))
    bot.add_handler(MessageHandler(file_handler, FILE_FILTER & AUTH_FILTER))

    await bot.start()
    username = (bot.me.username if bot.me else None) or "this_bot"

    # Speed helper clients — ek MTProto session ~1.5-2 MB/s par capped hai;
    # har helper = apna connection (n helpers ≈ n x speed). Sab same bot
    # token par login hote hain, no_updates=True (sirf download ke liye).
    helpers = []
    for i in range(config.PARALLEL_CLIENTS):
        try:
            h = Client(
                f"fsb-helper-{i}",
                api_id=config.API_ID,
                api_hash=config.API_HASH,
                bot_token=config.BOT_TOKEN,
                workers=4,
                sleep_threshold=10,
                in_memory=True,
                no_updates=True,
            )
            await h.start()
            helpers.append(h)
        except Exception as e:
            log.warning("Helper client %d start nahi hua (%s) — bina iske chalega", i, e)
    pool = streamer.HelperPool(helpers)
    log.info("Speed pool: %d helper clients", len(pool))

    app = create_app(bot, username)
    app["pool"] = pool
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", config.PORT)
    await site.start()
    log.info(
        "Bot ready ✅  web: 0.0.0.0:%s | base_url: %s | auth_users: %s | helpers: %d",
        config.PORT,
        config.BASE_URL or "(BASE_URL set nahi hai!)",
        len(config.AUTH_USERS) or "PUBLIC",
        len(pool),
    )
    try:
        await idle()
    finally:
        await runner.cleanup()
        for h in helpers:
            try:
                await h.stop()
            except Exception:
                pass
        await bot.stop()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    asyncio.run(main())
