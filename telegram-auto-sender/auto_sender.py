import asyncio
import os
from telethon import TelegramClient
from telethon.sessions import StringSession

API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]
SESSION_STRING = os.environ["TG_SESSION"]

# المعرّفات أو أسماء المستخدمين للمجموعات والأشخاص
TARGETS = ["@username_or_group"]
MESSAGE = "رسالة تلقائية"
INTERVAL_SECONDS = 3600  # كل ساعة

async def main():
    client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
    await client.start()
    print("Userbot started successfully.")

    while True:
        for target in TARGETS:
            try:
                await client.send_message(target, MESSAGE)
                print(f"Sent to {target}")
                await asyncio.sleep(5)
            except Exception as e:
                print(f"Error sending to {target}: {e}")
        await asyncio.sleep(INTERVAL_SECONDS)

asyncio.run(main())
