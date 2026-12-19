import asyncio
import json
import os
from telethon import TelegramClient, events
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession

API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
SESSIONS_FILE = "user_sessions.json"

pending_auth = {}  # user_id -> {"client": client, "phone": str, "phone_code_hash": str, "step": str}

def load_sessions() -> dict:
    if os.path.exists(SESSIONS_FILE):
        with open(SESSIONS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_session(user_id: int, session_str: str) -> None:
    data = load_sessions()
    data[str(user_id)] = session_str
    with open(SESSIONS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

bot = TelegramClient("bot_controller", API_ID, API_HASH)

@bot.on(events.NewMessage(pattern="/start"))
async def start_handler(event):
    user_id = event.sender_id
    sessions = load_sessions()

    if str(user_id) in sessions:
        await event.respond("حسابك مسجل مسبقاً وجاهز للإرسال التلقائي.")
        return

    client = TelegramClient(StringSession(), API_ID, API_HASH)
    await client.connect()
    pending_auth[user_id] = {"client": client, "step": "phone"}
    await event.respond("أهلاً بك. لم يتم تسجيل حسابك بعد؛ أرسل رقم هاتفك مع رمز الدولة (مثال: +9677XXXXXXXX).")

@bot.on(events.NewMessage)
async def auth_flow_handler(event):
    if event.text.startswith("/"):
        return
    user_id = event.sender_id
    if user_id not in pending_auth:
        return

    state = pending_auth[user_id]
    client = state["client"]
    text = event.text.strip()

    if state["step"] == "phone":
        sent = await client.send_code_request(text)
        state["phone"] = text
        state["phone_code_hash"] = sent.phone_code_hash
        state["step"] = "code"
        await event.respond("تم إرسال كود التحقق إلى حسابك. أرسل الكود الآن (مثال: 12345).")

    elif state["step"] == "code":
        try:
            await client.sign_in(
                phone=state["phone"],
                code=text,
                phone_code_hash=state["phone_code_hash"],
            )
            session_str = client.session.save()
            save_session(user_id, session_str)
            del pending_auth[user_id]
            await event.respond("تم ربط حسابك بنجاح وحفظ الجلسة.")
        except SessionPasswordNeededError:
            state["step"] = "2fa"
            await event.respond("حسابك مفعّل عليه التحقق بخطوتين (2FA). أرسل كلمة المرور الآن.")

    elif state["step"] == "2fa":
        await client.sign_in(password=text)
        session_str = client.session.save()
        save_session(user_id, session_str)
        del pending_auth[user_id]
        await event.respond("تم التحقق وربط حسابك بنجاح.")

async def main():
    await bot.start(bot_token=BOT_TOKEN)
    print("Bot auth controller is running...")
    await bot.run_until_disconnected()

asyncio.run(main())
