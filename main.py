"""Send .get <link> (or a links .txt) in Saved Messages -> 480p MP4 in your channel."""
import asyncio, hashlib, html, json, os, re, subprocess, tempfile, urllib.request
from pathlib import Path
from urllib.parse import urljoin, urlparse

import yt_dlp
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession
from telethon.tl.types import DocumentAttributeVideo

MAX_ITEMS = 200
MAX_BYTES = 2000 * 1024 * 1024
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# ── link extraction (from your snippet) ─────────────────────
MEDIA_RE = re.compile(r"""https?://[^\s"'<>\\]+?\.(?:mp4|m3u8|mpd|webm)(?:\?[^\s"'<>\\]*)?""", re.I)
LINK_RE = re.compile(r"""href=['"]([^'"]+)['"]""", re.I)
SRC_RE = re.compile(r"""<(?:video|source)\b[^>]*?\ssrc=["']([^"']+)["'][^>]*>""", re.I)
Q480 = re.compile(r"(?<![0-9a-z])480p?(?![0-9a-z])", re.I)
OTHER_Q = re.compile(r"(?<![0-9a-z])(144|240|360|720|1080|1440|2160)p?(?![0-9a-z])", re.I)

queue = asyncio.Queue()
state = {"now": "idle", "sent": 0, "failed": 0, "gen": 0}


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        if "html" not in r.headers.get("Content-Type", ""):
            return ""
        return r.read(3_000_000).decode("utf-8", "ignore")


def media_links(page, text):
    """Return (480p links, other links) found in a page."""
    text = html.unescape(text.replace("\\/", "/"))
    found = {}  # link -> is it 480p
    for m in SRC_RE.finditer(text):
        link = urljoin(page, m.group(1))
        labelled = re.search(r"""(?:res|label|size|data-quality)=["']480p?["']""", m.group(0), re.I)
        found[link] = bool(labelled or Q480.search(link))
    for m in MEDIA_RE.finditer(text):
        found.setdefault(m.group(0), bool(Q480.search(m.group(0))))
    good = sorted((u for u, q in found.items() if q), key=lambda u: ".mp4" not in u.lower())
    return good, [u for u, q in found.items() if not q]


def list_items(url):
    """Turn a playlist / listing link into video links."""
    if MEDIA_RE.fullmatch(url):
        return [url]
    try:
        opts = {"extract_flat": "in_playlist", "quiet": True, "playlistend": MAX_ITEMS}
        with yt_dlp.YoutubeDL(opts) as y:
            info = y.extract_info(url, download=False)
        if info.get("extractor_key") != "Generic":
            if "entries" not in info:
                return [url]
            return [e.get("url") or e.get("webpage_url") for e in info["entries"] if e]
    except Exception:
        pass
    text = fetch(url)
    good, other = media_links(url, text)
    if len(good) > 1:          # page lists many 480p files
        return good[:MAX_ITEMS]
    if good or other:          # single video page
        return [url]
    host = urlparse(url).netloc  # listing page: follow its video links
    pages = []
    for m in LINK_RE.finditer(text):
        link = urljoin(url, html.unescape(m.group(1))).split("#")[0]
        p = urlparse(link)
        if p.netloc == host and "video" in p.path.lower() and link != url:
            pages.append(link)
    return list(dict.fromkeys(pages))[:MAX_ITEMS] or [url]


def download(url, folder):
    target, headers = url, {"User-Agent": UA}
    if not MEDIA_RE.fullmatch(url):
        try:
            good, _ = media_links(url, fetch(url))
        except Exception:
            good = []
        if good:
            target, headers["Referer"] = good[0], url
    direct = MEDIA_RE.fullmatch(target) is not None
    if direct and not Q480.search(target) and target == url and OTHER_Q.search(target):
        raise RuntimeError("not a 480p link, skipped")
    opts = {"outtmpl": f"{folder}/%(title).80B.%(ext)s", "quiet": True,
            "noplaylist": True, "max_filesize": MAX_BYTES, "http_headers": headers}
    if not direct:  # only 480p, nothing else
        opts["format"] = ("bv*[height=480]+ba/b[height=480]/"
                          "b[format_id*=480]/bv*[width=480]+ba/b[width=480]")
    with yt_dlp.YoutubeDL(opts) as y:
        y.extract_info(target)
    files = [p for p in Path(folder).iterdir() if p.suffix != ".part"]
    if not files:
        raise RuntimeError("nothing downloaded (too big or unsupported)")
    return max(files, key=lambda p: p.stat().st_size)


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json",
                          "-show_streams", "-show_format", str(path)],
                         capture_output=True, check=True, text=True).stdout
    return json.loads(out)


def to_mp4(src):
    """Real MP4 with an audio track, so Telegram never shows it as a GIF."""
    has_audio = any(s["codec_type"] == "audio" for s in probe(src)["streams"])
    out = src.with_name(src.stem + "_tg.mp4")
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src)]
    if has_audio:
        cmd += ["-map", "0:v:0", "-map", "0:a:0"]
    else:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                "-map", "0:v:0", "-map", "1:a:0", "-shortest"]
    cmd += ["-c:v", "copy", "-c:a", "aac", "-movflags", "+faststart", str(out)]
    subprocess.run(cmd, check=True, capture_output=True)
    src.unlink()
    info = probe(out)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    attr = DocumentAttributeVideo(duration=int(float(info["format"].get("duration", 0))),
                                  w=v["width"], h=v["height"], supports_streaming=True)
    return out, attr


async def process(client, target, url):
    key = url.split("?")[0] if MEDIA_RE.fullmatch(url) else url
    tag = "#v" + hashlib.sha1(key.encode()).hexdigest()[:12]
    if await client.get_messages(target, search=tag, limit=1):
        return  # already in the channel
    with tempfile.TemporaryDirectory() as tmp:
        raw = await asyncio.to_thread(download, url, tmp)
        name = raw.stem
        state["now"] = name
        path, attr = await asyncio.to_thread(to_mp4, raw)
        for _ in range(3):
            try:
                await client.send_file(target, str(path), caption=f"{name}\n{tag}",
                                       attributes=[attr], supports_streaming=True)
                state["sent"] += 1
                return
            except FloodWaitError as e:
                await asyncio.sleep(e.seconds + 2)
        raise RuntimeError("upload kept hitting flood wait")


async def worker(client, target):
    while True:
        gen, url = await queue.get()
        if gen != state["gen"]:
            continue
        state["now"] = url
        try:
            await process(client, target, url)
        except Exception as e:
            state["failed"] += 1
            await client.send_message("me", f"❌ {url}\n{str(e)[:300]}")
        state["now"] = "idle"
        await asyncio.sleep(10)


def txt_links(text):
    """One link per line; blank lines and # comments are ignored."""
    lines = (l.strip() for l in text.splitlines())
    return [l for l in lines if l.startswith(("http://", "https://"))]


async def health(reader, writer):
    await reader.read(1024)
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK")
    await writer.drain()
    writer.close()


async def main():
    channel = os.environ["CHANNEL"]
    target = int(channel) if channel.lstrip("-").isdigit() else channel
    await asyncio.start_server(health, "0.0.0.0", int(os.getenv("PORT", 10000)))
    client = TelegramClient(StringSession(os.environ["SESSION"]),
                            int(os.environ["API_ID"]), os.environ["API_HASH"])
    await client.start()
    await client.get_dialogs()

    @client.on(events.NewMessage(chats="me", pattern=r"(?s)^\.(get|status|clear)\b(.*)"))
    async def command(event):
        cmd, rest = event.pattern_match.groups()
        if cmd == "get":
            f = event.file
            if f and (f.name or "").endswith(".txt") and f.size < 1_000_000:
                rest += "\n" + (await event.download_media(bytes)).decode("utf-8-sig", "ignore")
            links = list(dict.fromkeys(txt_links(rest)))
            if not links:
                return await event.reply("Put one link per line, or attach a .txt with caption .get")
            gen, added, bad = state["gen"], 0, 0
            for link in links:
                try:
                    items = await asyncio.to_thread(list_items, link)
                except Exception:
                    bad += 1
                    continue
                if gen != state["gen"]:
                    return
                for item in items:
                    queue.put_nowait((gen, item))
                added += len(items)
            await event.reply(f"📥 Queued {added} | ❌ Bad links {bad}")
        elif cmd == "status":
            await event.reply(
                f"[ 📊 STATUS ]\n🎬 Now: {state['now']}\n✅ Sent: {state['sent']}\n"
                f"⏳ Waiting: {queue.qsize()}\n⚠️ Failed: {state['failed']}")
        else:
            state["gen"] += 1
            await event.reply("🧹 Queue cleared")

    task = asyncio.create_task(worker(client, target))
    await client.run_until_disconnected()
    task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
