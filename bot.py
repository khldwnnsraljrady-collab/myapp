import asyncio
from datetime import datetime
import json
import os
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters
from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)
from telethon.sessions import StringSession

API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]

SESSIONS_FILE = "user_sessions.json"
TASKS_FILE = "user_tasks.json"
TIME_FMT = "%Y-%m-%d %H:%M"

pending_auth = {}
pending_tasks = {}

def load_json(path: str) -> dict:
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_json(path: str, data: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def parse_targets(raw: str) -> list:
    parts = [p.strip() for p in raw.replace("،", ",").split(",")]
    targets = []
    for p in parts:
        if not p:
            continue
        targets.append(int(p) if p.lstrip("-").isdigit() else p)
    return targets

def parse_interval(raw: str) -> int:
    s = raw.strip().lower()
    if s.endswith("s"):
        return max(10, int(s[:-1]))
    if s.endswith("m"):
        return max(10, int(s[:-1]) * 60)
    if s.endswith("h"):
        return max(10, int(s[:-1]) * 3600)
    return max(10, int(s) * 60)

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = str(update.effective_user.id)
    sessions = load_json(SESSIONS_FILE)
    if uid in sessions:
        await update.message.reply_text(
            "حسابك مسجل وجاهز.\nالأوامر: /newtask ، /tasks ، /stop_task ، /logout"
        )
        return

    client = TelegramClient(StringSession(), API_ID, API_HASH)
    await client.connect()
    pending_auth[uid] = {"client": client, "step": "phone"}
    await update.message.reply_text(
        "أهلاً بك. أرسل رقم هاتفك مع رمز الدولة (مثال: +9677XXXXXXXX)."
    )

async def logout_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = str(update.effective_user.id)
    sessions = load_json(SESSIONS_FILE)
    if uid in sessions:
        del sessions[uid]
        save_json(SESSIONS_FILE, sessions)
    pending_auth.pop(uid, None)
    await update.message.reply_text("تم حذف الجلسة. أرسل /start لإعادة الربط.")

async def newtask_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = str(update.effective_user.id)
    if uid not in load_json(SESSIONS_FILE):
        await update.message.reply_text("سجّل حسابك أولاً عبر /start.")
        return
    pending_tasks[uid] = {"step": "targets", "draft": {"active": True}}
    await update.message.reply_text(
        "1/5 أرسل الأهداف مفصولة بفاصلة (مثال: @channel, -1001234567890, @user):"
    )

async def tasks_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = str(update.effective_user.id)
    tasks = load_json(TASKS_FILE).get(uid, [])
    if not tasks:
        await update.message.reply_text("لا توجد مهام. استخدم /newtask.")
        return
    lines = [
        f"{i+1}. [{'مفعّلة' if t.get('active') else 'متوقفة'}] كل {t['interval_seconds']}ث | "
        f"من: {t.get('start_at') or 'الآن'} | إلى: {t.get('end_at') or 'مفتوح'}\n"
        f"   الأهداف: {', '.join(map(str, t['targets']))}"
        for i, t in enumerate(tasks)
    ]
    await update.message.reply_text("\n\n".join(lines))

async def stop_task_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = str(update.effective_user.id)
    all_tasks = load_json(TASKS_FILE)
    tasks = all_tasks.get(uid, [])
    if not tasks:
        await update.message.reply_text("لا توجد مهام لإيقافها.")
        return
    if context.args and context.args[0].isdigit():
        idx = int(context.args[0]) - 1
        if 0 <= idx < len(tasks):
            tasks[idx]["active"] = False
            save_json(TASKS_FILE, all_tasks)
            await update.message.reply_text(f"تم إيقاف المهمة {idx+1}.")
            return
    for t in tasks:
        t["active"] = False
    save_json(TASKS_FILE, all_tasks)
    await update.message.reply_text("تم إيقاف جميع المهام.")

async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = str(update.effective_user.id)
    text = (update.message.text or "").strip()

    if uid in pending_auth:
        state = pending_auth[uid]
        client = state["client"]
        clean = "".join(text.split()) if state["step"] in ("phone", "code") else text
        try:
            if state["step"] == "phone":
                sent = await client.send_code_request(clean)
                state["phone"] = clean
                state["phone_code_hash"] = sent.phone_code_hash
                state["step"] = "code"
                await update.message.reply_text("تم إرسال الكود. أرسل كود التحقق الآن.")
            elif state["step"] == "code":
                try:
                    await client.sign_in(
                        phone=state["phone"],
                        code=clean,
                        phone_code_hash=state["phone_code_hash"],
                    )
                except SessionPasswordNeededError:
                    state["step"] = "2fa"
                    await update.message.reply_text("أرسل كلمة مرور التحقق بخطوتين (2FA).")
                    return
                sessions = load_json(SESSIONS_FILE)
                sessions[uid] = client.session.save()
                save_json(SESSIONS_FILE, sessions)
                await client.disconnect()
                del pending_auth[uid]
                await update.message.reply_text("تم ربط حسابك وحفظ الجلسة.")
            elif state["step"] == "2fa":
                await client.sign_in(password=text)
                sessions = load_json(SESSIONS_FILE)
                sessions[uid] = client.session.save()
                save_json(SESSIONS_FILE, sessions)
                await client.disconnect()
                del pending_auth[uid]
                await update.message.reply_text("تم التحقق وربط حسابك.")
        except PhoneCodeInvalidError:
            await update.message.reply_text("الكود غير صحيح. أعد إرساله.")
        except PhoneCodeExpiredError:
            state["step"] = "phone"
            await update.message.reply_text("انتهت صلاحية الكود. أرسل الرقم مجدداً.")
        except PhoneNumberInvalidError:
            await update.message.reply_text("رقم الهاتف غير صحيح.")
        except FloodWaitError as e:
            await update.message.reply_text(f"انتظر {e.seconds} ثانية ثم أعد المحاولة.")
        except Exception as e:
            await update.message.reply_text(f"خطأ: {e}")
        return

    if uid in pending_tasks:
        state = pending_tasks[uid]
        draft = state["draft"]
        step = state["step"]
        if step == "targets":
            targets = parse_targets(text)
            if not targets:
                await update.message.reply_text("أدخل هدفاً واحداً على الأقل.")
                return
            draft["targets"] = targets
            state["step"] = "message"
            await update.message.reply_text("2/5 أرسل نص الرسالة:")
        elif step == "message":
            draft["message"] = text
            state["step"] = "interval"
            await update.message.reply_text("3/5 الفاصل الزمني (مثال: 1m، 2m، 1h):")
        elif step == "interval":
            try:
                draft["interval_seconds"] = parse_interval(text)
            except ValueError:
                await update.message.reply_text("قيمة غير صحيحة. مثال: 1m أو 1h.")
                return
            state["step"] = "start_at"
            await update.message.reply_text("4/5 وقت البدء: اكتب الآن أو YYYY-MM-DD HH:MM")
        elif step == "start_at":
            draft["start_at"] = None if text in ("الآن", "now", "-") else datetime.strptime(text, TIME_FMT).strftime(TIME_FMT)
            state["step"] = "end_at"
            await update.message.reply_text("5/5 وقت النهاية: اكتب مفتوح أو YYYY-MM-DD HH:MM")
        elif step == "end_at":
            draft["end_at"] = None if text in ("مفتوح", "none", "-") else datetime.strptime(text, TIME_FMT).strftime(TIME_FMT)
            draft["last_run"] = 0
            all_tasks = load_json(TASKS_FILE)
            all_tasks.setdefault(uid, []).append(draft)
            save_json(TASKS_FILE, all_tasks)
            del pending_tasks[uid]
            await update.message.reply_text("تم حفظ المهمة وتفعيلها.")

async def sender_worker():
    clients = {}
    while True:
        now_ts = asyncio.get_event_loop().time()
        now_dt = datetime.now()
        sessions = load_json(SESSIONS_FILE)
        all_tasks = load_json(TASKS_FILE)
        changed = False

        for uid, tasks in all_tasks.items():
            session_str = sessions.get(uid)
            if not session_str:
                continue
            for task in tasks:
                if not task.get("active"):
                    continue
                if task.get("start_at") and now_dt < datetime.strptime(task["start_at"], TIME_FMT):
                    continue
                if task.get("end_at") and now_dt > datetime.strptime(task["end_at"], TIME_FMT):
                    task["active"] = False
                    changed = True
                    continue
                if now_ts - task.get("last_run", 0) < task.get("interval_seconds", 3600):
                    continue
                if uid not in clients:
                    c = TelegramClient(StringSession(session_str), API_ID, API_HASH)
                    await c.connect()
                    clients[uid] = c
                for target in task["targets"]:
                    try:
                        await clients[uid].send_message(target, task["message"])
                        await asyncio.sleep(3)
                    except FloodWaitError as e:
                        await asyncio.sleep(e.seconds + 2)
                        break
                    except Exception as e:
                        print(f"[user={uid}] target={target} error: {e}", flush=True)
                task["last_run"] = now_ts
                changed = True

        if changed:
            save_json(TASKS_FILE, all_tasks)
        await asyncio.sleep(10)

async def post_init(app: Application):
    app.create_task(sender_worker())
    print("Bot API controller + Sender worker running...", flush=True)

def main():
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("logout", logout_cmd))
    app.add_handler(CommandHandler("newtask", newtask_cmd))
    app.add_handler(CommandHandler("tasks", tasks_cmd))
    app.add_handler(CommandHandler("stop_task", stop_task_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
