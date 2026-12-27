# Run once in Termux; prints the SESSION value for Render.
from telethon.sync import TelegramClient
from telethon.sessions import StringSession

api_id = int(input("API ID: "))
api_hash = input("API hash: ").strip()
with TelegramClient(StringSession(), api_id, api_hash) as c:
    print("\nSESSION (keep secret):\n" + c.session.save())
