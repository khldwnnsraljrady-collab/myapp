import asyncio
from datetime import datetime
import json
import os
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession

API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]

SESSIONS_FILE = "user_sessions.json"
TASKS_FILE = "user_tasks.json"
TIME_FMT = "%Y-%m-%d %H:%M"

def load_json(path: str) -> dict:
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_json(path: str, data: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

bot = TelegramClient("bot_controller", API_ID, API_HASH)
pending_task_setup = {}  # user_id -> {"step": ..., "draft": {...}}

def parse_targets(raw: str) -> list:
    parts = [p.strip() for p in raw.replace("،", ",").split(",")]
    targets = []
    for p in parts:
        if not p:
            continue
        if p.lstrip("-").isdigit():
            targets.append(int(p))
        else:
            targets.append(p)
    return targets

def parse_interval(raw: str) -> int:
    s = raw.strip().lower()
    if s.endswith("s"):
        return max(10, int(s[:-1]))
    if s.endswith("m"):
        return max(10, int(s[:-1]) * 60)
    if s.endswith("h"):
        return max(10, int(s[:-1]) * 3600)
    return max(10, int(s) * 60)  # الافتراضي: دقائق

@bot.on(events.NewMessage(pattern="/newtask"))
async def new_task_cmd(event):
    user_id = str(event.sender_id)
    sessions = load_json(SESSIONS_FILE)
    if user_id not in sessions:
        await event.respond("سجّل حسابك أولاً عبر /start.")
        return

    pending_task_setup[user_id] = {"step": "targets", "draft": {"active": True}}
    await event.respond(
        "1/5 أرسل الأهداف (أشخاص، مجموعات، قنوات) مفصولة بفاصلة:\n"
        "مثال: @mychannel, -1001234567890, @username"
    )

@bot.on(events.NewMessage(pattern="/tasks"))
async def list_tasks_cmd(event):
    user_id = str(event.sender_id)
    tasks = load_json(TASKS_FILE).get(user_id, [])
    if not tasks:
        await event.respond("لا توجد مهام إرسال حالياً. استخدم /newtask لإضافة مهمة.")
        return

    lines = []
    for i, t in enumerate(tasks):
        status = "مفعّلة" if t.get("active") else "متوقفة"
        lines.append(
            f"{i+1}. [{status}] كل {t['interval_seconds']}ث | "
            f"من: {t.get('start_at') or 'الآن'} | إلى: {t.get('end_at') or 'مفتوح'}\n"
            f"   الأهداف: {', '.join(map(str, t['targets']))}"
        )
    await event.respond("\n\n".join(lines))

@bot.on(events.NewMessage(pattern=r"^/stop_task(?:\s+(\d+))?$"))
async def stop_task_cmd(event):
    user_id = str(event.sender_id)
    idx_str = event.pattern_match.group(1)
    all_tasks = load_json(TASKS_FILE)
    tasks = all_tasks.get(user_id, [])
    if not tasks:
        await event.respond("لا توجد مهام لإيقافها.")
        return

    if idx_str:
        idx = int(idx_str) - 1
        if 0 <= idx < len(tasks):
            tasks[idx]["active"] = False
            save_json(TASKS_FILE, all_tasks)
            await event.respond(f"تم إيقاف المهمة رقم {idx+1}.")
        else:
            await event.respond("رقم المهمة غير صحيح.")
    else:
        for t in tasks:
            t["active"] = False
        save_json(TASKS_FILE, all_tasks)
        await event.respond("تم إيقاف جميع المهام.")

@bot.on(events.NewMessage)
async def task_wizard_handler(event):
    if event.text.startswith("/"):
        return
    user_id = str(event.sender_id)
    if user_id not in pending_task_setup:
        return

    state = pending_task_setup[user_id]
    draft = state["draft"]
    text = event.text.strip()

    if state["step"] == "targets":
        targets = parse_targets(text)
        if not targets:
            await event.respond("لم أتعرف على أي هدف. أعد الإرسال.")
            return
        draft["targets"] = targets
        state["step"] = "message"
        await event.respond("2/5 أرسل نص الرسالة التي تريد إرسالها تلقائياً:")

    elif state["step"] == "message":
        draft["message"] = text
        state["step"] = "interval"
        await event.respond(
            "3/5 حدد الفاصل الزمني (مثال: `1m` كل دقيقة، `2m` كل دقيقتين، `1h` كل ساعة، أو رقم بالدقائق):"
        )

    elif state["step"] == "interval":
        try:
            draft["interval_seconds"] = parse_interval(text)
        except ValueError:
            await event.respond("قيمة غير صحيحة. أرسل مثل `1m` أو `2m` أو `1h`.")
            return
        state["step"] = "start_at"
        await event.respond(
            "4/5 متى يبدأ الإرسال؟ أرسل `الآن` أو التاريخ والوقت بصيغة `YYYY-MM-DD HH:MM`:"
        )

    elif state["step"] == "start_at":
        if text in ("الآن", "now", "-"):
            draft["start_at"] = None
        else:
            datetime.strptime(text, TIME_FMT)
            draft["start_at"] = text
        state["step"] = "end_at"
        await event.respond(
            "5/5 إلى متى يستمر الإرسال؟ أرسل `مفتوح` أو التاريخ والوقت بصيغة `YYYY-MM-DD HH:MM`:"
        )

    elif state["step"] == "end_at":
        if text in ("مفتوح", "none", "-"):
            draft["end_at"] = None
        else:
            datetime.strptime(text, TIME_FMT)
            draft["end_at"] = text
        draft["last_run"] = 0

        all_tasks = load_json(TASKS_FILE)
        all_tasks.setdefault(user_id, []).append(draft)
        save_json(TASKS_FILE, all_tasks)
        del pending_task_setup[user_id]
        await event.respond("تم حفظ المهمة وتفعيل الإرسال التلقائي من حسابك.")

async def sender_worker():
    clients = {}  # user_id -> TelegramClient
    while True:
        now_ts = asyncio.get_event_loop().time()
        now_dt = datetime.now()
        sessions = load_json(SESSIONS_FILE)
        all_tasks = load_json(TASKS_FILE)
        changed = False

        for user_id, tasks in all_tasks.items():
            session_str = sessions.get(user_id)
            if not session_str:
                continue

            for task in tasks:
                if not task.get("active"):
                    continue

                if task.get("start_at"):
                    start_dt = datetime.strptime(task["start_at"], TIME_FMT)
                    if now_dt < start_dt:
                        continue

                if task.get("end_at"):
                    end_dt = datetime.strptime(task["end_at"], TIME_FMT)
                    if now_dt > end_dt:
                        task["active"] = False
                        changed = True
                        continue

                interval = task.get("interval_seconds", 3600)
                if now_ts - task.get("last_run", 0) < interval:
                    continue

                if user_id not in clients:
                    c = TelegramClient(StringSession(session_str), API_ID, API_HASH)
                    await c.connect()
                    clients[user_id] = c

                client = clients[user_id]
                for target in task["targets"]:
                    try:
                        await client.send_message(target, task["message"])
                        await asyncio.sleep(3)
                    except FloodWaitError as e:
                        await asyncio.sleep(e.seconds + 2)
                        break
                    except Exception as e:
                        print(f"[user={user_id}] target={target} error: {e}")

                task["last_run"] = now_ts
                changed = True

        if changed:
            save_json(TASKS_FILE, all_tasks)
        await asyncio.sleep(10)

async def main():
    await bot.start(bot_token=BOT_TOKEN)
    asyncio.create_task(sender_worker())
    print("Controller + Sender worker running...")
    await bot.run_until_disconnected()

asyncio.run(main())
