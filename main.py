"""Send .get <link> in Saved Messages -> video lands in your channel."""
import asyncio, hashlib, os, tempfile
from pathlib import Path

import yt_dlp
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
SESSION = os.environ["SESSION"]
CHANNEL = os.environ["CHANNEL"]
TARGET = int(CHANNEL) if CHANNEL.lstrip("-").isdigit() else CHANNEL
MAX_ITEMS = 25
MAX_BYTES = 2000 * 1024 * 1024

queue = asyncio.Queue()
state = {"now": "idle", "sent": 0, "failed": 0, "gen": 0}


def list_items(url):
    opts = {"extract_flat": "in_playlist", "quiet": True,
            "playlistend": MAX_ITEMS}
    with yt_dlp.YoutubeDL(opts) as y:
        info = y.extract_info(url, download=False)
    if "entries" not in info:
        return [url]
    return [e.get("url") or e.get("webpage_url") for e in info["entries"] if e]


def download(url, folder):
    opts = {"outtmpl": f"{folder}/%(title).80B.%(ext)s", "quiet": True,
            "noplaylist": True, "max_filesize": MAX_BYTES,
            "format": "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
            "merge_output_format": "mp4"}
    with yt_dlp.YoutubeDL(opts) as y:
        y.extract_info(url)
    files = [p for p in Path(folder).iterdir() if p.suffix != ".part"]
    if not files:
        raise RuntimeError("nothing downloaded (too big or unsupported)")
    return max(files, key=lambda p: p.stat().st_size)


async def process(client, url):
    tag = "#v" + hashlib.sha1(url.encode()).hexdigest()[:12]
    # the channel itself is the memory: survives Render restarts
    if await client.get_messages(TARGET, search=tag, limit=1):
        return
    with tempfile.TemporaryDirectory() as tmp:  # deleted after upload
        path = await asyncio.to_thread(download, url, tmp)
        state["now"] = path.stem
        for _ in range(3):
            try:
                await client.send_file(TARGET, str(path),
                                       caption=f"{path.stem}\n{tag}",
                                       supports_streaming=True)
                state["sent"] += 1
                return
            except FloodWaitError as e:
                await asyncio.sleep(e.seconds + 2)
        raise RuntimeError("upload kept hitting flood wait")


async def worker(client):
    while True:
        gen, url = await queue.get()
        if gen != state["gen"]:
            continue
        state["now"] = url
        try:
            await process(client, url)
        except Exception as e:
            state["failed"] += 1
            await client.send_message("me", f"❌ {url}\n{str(e)[:300]}")
        state["now"] = "idle"
        await asyncio.sleep(10)


async def health(reader, writer):
    await reader.read(1024)
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK")
    await writer.drain()
    writer.close()


async def main():
    await asyncio.start_server(health, "0.0.0.0", int(os.getenv("PORT", 10000)))
    client = TelegramClient(StringSession(SESSION), API_ID, API_HASH)
    await client.start()
    await client.get_dialogs()

    @client.on(events.NewMessage(chats="me", pattern=r"^\.(get|status|clear)(?:\s+(\S+))?$"))
    async def command(event):
        cmd, url = event.pattern_match.groups()
        if cmd == "get" and url and url.startswith(("http://", "https://")):
            try:
                items = await asyncio.to_thread(list_items, url)
            except Exception as e:
                return await event.reply(f"❌ {str(e)[:300]}")
            for item in items:
                queue.put_nowait((state["gen"], item))
            await event.reply(f"📥 Queued {len(items)}")
        elif cmd == "status":
            await event.reply(
                f"[ 📊 STATUS ]\n🎬 Now: {state['now']}\n✅ Sent: {state['sent']}\n"
                f"⏳ Waiting: {queue.qsize()}\n⚠️ Failed: {state['failed']}")
        elif cmd == "clear":
            state["gen"] += 1
            await event.reply("🧹 Queue cleared")

    task = asyncio.create_task(worker(client))
    await client.run_until_disconnected()
    task.cancel()


asyncio.run(main())
