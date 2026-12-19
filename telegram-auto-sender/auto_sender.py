import asyncio
import os
from telethon import TelegramClient

API_ID = int(os.getenv("TG_API_ID", "31922377"))
API_HASH = os.getenv("TG_API_HASH", "9c321629cdf94e60bf0e238c97fda596")

# ضع أسماء المستخدمين أو معرفات المجموعات أو الأرقام هنا
TARGETS = ["@username_or_group", -1001234567890]
MESSAGE = "رسالة تلقائية من السيرفر"
INTERVAL_SECONDS = 3600  # ساعة واحدة

async def main():
    client = TelegramClient("my_user_session", API_ID, API_HASH)
    await client.start()  # سيطلب رقم الهاتف وكود التحقق في المرة الأولى فقط
    while True:
        for target in TARGETS:
            try:
                await client.send_message(target, MESSAGE)
                await asyncio.sleep(5)  # فاصل قصير لتقليل خطر التقييد
            except Exception as e:
                print(f"Error sending to {target}: {e}")
        await asyncio.sleep(INTERVAL_SECONDS)

asyncio.run(main())
