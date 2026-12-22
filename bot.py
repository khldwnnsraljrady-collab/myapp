import asyncio
from datetime import datetime, timedelta
import json
import os
import re

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telethon import TelegramClient
from telethon.errors import (
    ChatForwardsRestrictedError,
    FloodWaitError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)
from telethon.sessions import StringSession
from telethon.tl.types import Channel, Chat, User

API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]

SESSIONS_FILE = "user_sessions.json"
TASKS_FILE = "user_tasks.json"
TIME_FMT = "%Y-%m-%d %H:%M"

DURATION_PRESETS = {
    "1h": 3600,
    "5h": 5 * 3600,
    "1d": 86400,
    "1d5h": 86400 + 5 * 3600,
    "1mo": 30 * 86400,
    "1y": 365 * 86400,
}

pending_auth = {}    # {uid: {...}}
pending_tasks = {}   # {uid: {"step": ..., "draft": {...}, "dialogs": [...]}}
worker_clients = {}  # {uid: TelegramClient}


# ---------- Helpers ----------
def load_json(path: str) -> dict:
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_json(path: str, data: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def empty_builder(prefix: str) -> dict:
    return {
        "prefix": prefix,  # "start" or "end"
        "months": 0,
        "days": 0,
        "hours": 0,
        "minutes": 0,
    }


def format_builder(b: dict) -> str:
    return (
        f"{b['months']} شهر | {b['days']} يوم | "
        f"{b['hours']} ساعة | {b['minutes']} دقيقة"
    )


def apply_builder_to_time(base_str: str | None, b: dict) -> str:
    base_dt = datetime.strptime(base_str, TIME_FMT) if base_str else datetime.now()
    total_days = b.get("months", 0) * 30 + b.get("days", 0)
    delta = timedelta(
        days=total_days,
        hours=b.get("hours", 0),
        minutes=b.get("minutes", 0),
    )
    return (base_dt + delta).strftime(TIME_FMT)


def add_preset_to_time(base_str: str | None, preset_key: str) -> str:
    base_dt = datetime.strptime(base_str, TIME_FMT) if base_str else datetime.now()
    seconds = DURATION_PRESETS[preset_key]
    return (base_dt + timedelta(seconds=seconds)).strftime(TIME_FMT)


def parse_days_hours_minutes(text: str) -> tuple[int, int, int] | None:
    t = text.strip().lower()
    m_re = re.search(r"(\d+)\s*(?:mo|month|months|شهر|أشهر|اشهر)", t)
    d_re = re.search(r"(\d+)\s*(?:d|day|days|يوم|أيام|ايام)", t)
    h_re = re.search(r"(\d+)\s*(?:h|hr|hrs|hour|hours|ساعة|ساعات|س)", t)
    min_re = re.search(r"(\d+)\s*(?:m|min|mins|minute|minutes|دقيقة|دقائق|د)", t)

    if any([m_re, d_re, h_re, min_re]):
        months = int(m_re.group(1)) if m_re else 0
        days = int(d_re.group(1)) if d_re else 0
        hours = int(h_re.group(1)) if h_re else 0
        minutes = int(min_re.group(1)) if min_re else 0
        return months * 30 + days, hours, minutes

    parts = [p for p in re.split(r"[\s,،/+-]+", t) if p.isdigit()]
    if len(parts) == 2:
        return int(parts[0]), int(parts[1]), 0
    if len(parts) == 3:
        return int(parts[0]), int(parts[1]), int(parts[2])
    return None


def parse_tg_message_link(text: str) -> tuple[str | int, int] | None:
    """
    يدعم:
    - https://t.me/channel_username/123
    - https://t.me/c/1234567890/123
    """
    t = text.strip()
    m_priv = re.search(r"t\.me/c/(\d+)/(\d+)", t)
    if m_priv:
        peer_id = int(f"-100{m_priv.group(1)}")
        msg_id = int(m_priv.group(2))
        return peer_id, msg_id

    m_pub = re.search(r"t\.me/([A-Za-z0-9_]+)/(\d+)", t)
    if m_pub and m_pub.group(1).lower() != "c":
        return f"@{m_pub.group(1)}", int(m_pub.group(2))
    return None


def extract_forward_origin(msg) -> tuple[str | int, int] | None:
    """يستخرج المصدر وmessage_id من رسالة موجّهة للبوت (python-telegram-bot v22.8)."""
    origin = getattr(msg, "forward_origin", None)
    if not origin:
        return None
    # قناة عامة أو خاصة
    if getattr(origin, "type", None) == "channel" and getattr(origin, "chat", None):
        chat = origin.chat
        msg_id = getattr(origin, "message_id", None)
        if msg_id:
            peer = f"@{chat.username}" if chat.username else chat.id
            return peer, int(msg_id)
    return None


def format_task_summary(draft: dict) -> str:
    mode = draft.get("mode", "text")
    mode_label = "↪️ إعادة توجيه (Forward)" if mode == "forward" else "✉️ نص عادي"
    targets_count = len(draft.get("targets", []))
    interval = draft.get("interval_seconds", 0)
    start_at = draft.get("start_at") or "الآن"
    end_at = draft.get("end_at") or "مفتوح"

    if mode == "forward":
        content_line = f"• المصدر: {draft.get('source_peer')} | رسالة #{draft.get('source_msg_id')}"
    else:
        content_line = f"• النص: {(draft.get('message') or '')[:100]}"

    return (
        "📋 ملخص المهمة:\n"
        f"• النوع: {mode_label}\n"
        f"• الأهداف: {targets_count}\n"
        f"• الفاصل: كل {interval} ثانية\n"
        f"• البدء: {start_at}\n"
        f"• النهاية: {end_at}\n"
        f"{content_line}"
    )


# ---------- UI Keyboards ----------
def main_menu_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ مهمة جديدة", callback_data="menu_newtask")],
        [
            InlineKeyboardButton("📋 مهامي", callback_data="menu_tasks"),
            InlineKeyboardButton("🚪 خروج", callback_data="menu_logout"),
        ],
    ])


def mode_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✉️ إرسال نص عادي", callback_data="mode_text")],
        [InlineKeyboardButton("↪️ إعادة توجيه منشور/رسالة (Forward)", callback_data="mode_forward")],
        [InlineKeyboardButton("❌ إلغاء", callback_data="menu_main")],
    ])


def targets_kb(dialogs, selected, page=0, per_page=8):
    rows = []
    start = page * per_page
    chunk = dialogs[start:start + per_page]
    for i, d in enumerate(chunk):
        idx = start + i
        mark = "✅" if idx in selected else "⬜"
        rows.append([
            InlineKeyboardButton(
                f"{mark} {d['icon']} {d['title'][:40]}",
                callback_data=f"tg_toggle_{idx}",
            )
        ])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"tg_page_{page - 1}"))
    if start + per_page < len(dialogs):
        nav.append(InlineKeyboardButton("➡️", callback_data=f"tg_page_{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([
        InlineKeyboardButton(f"✅ تم ({len(selected)})", callback_data="tg_done"),
        InlineKeyboardButton("❌ إلغاء", callback_data="menu_main"),
    ])
    return InlineKeyboardMarkup(rows)


def interval_kb():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("10 ثوانٍ", callback_data="iv_10s"),
            InlineKeyboardButton("30 ثانية", callback_data="iv_30s"),
        ],
        [
            InlineKeyboardButton("1 دقيقة", callback_data="iv_1m"),
            InlineKeyboardButton("5 دقائق", callback_data="iv_5m"),
        ],
        [
            InlineKeyboardButton("15 دقيقة", callback_data="iv_15m"),
            InlineKeyboardButton("30 دقيقة", callback_data="iv_30m"),
        ],
        [
            InlineKeyboardButton("1 ساعة", callback_data="iv_1h"),
            InlineKeyboardButton("✏️ مخصص", callback_data="iv_custom"),
        ],
        [InlineKeyboardButton("❌ إلغاء", callback_data="menu_main")],
    ])


def when_kb(prefix: str):
    first_btn = (
        InlineKeyboardButton("▶️ الآن", callback_data=f"{prefix}_now")
        if prefix == "start"
        else InlineKeyboardButton("♾️ مفتوح", callback_data=f"{prefix}_open")
    )
    rows = [
        [first_btn, InlineKeyboardButton("🧩 مُركّب مدة", callback_data=f"{prefix}_builder")],
        [
            InlineKeyboardButton("+1 ساعة", callback_data=f"{prefix}_pre_1h"),
            InlineKeyboardButton("+5 ساعات", callback_data=f"{prefix}_pre_5h"),
        ],
        [
            InlineKeyboardButton("+1 يوم", callback_data=f"{prefix}_pre_1d"),
            InlineKeyboardButton("+1 يوم و5س", callback_data=f"{prefix}_pre_1d5h"),
        ],
    ]
    if prefix == "end":
        rows.append([
            InlineKeyboardButton("+1 شهر", callback_data=f"{prefix}_pre_1mo"),
            InlineKeyboardButton("+1 سنة", callback_data=f"{prefix}_pre_1y"),
        ])
    rows.append([
        InlineKeyboardButton("✏️ تاريخ ثابت", callback_data=f"{prefix}_custom"),
        InlineKeyboardButton("❌ إلغاء", callback_data="menu_main"),
    ])
    return InlineKeyboardMarkup(rows)


def duration_builder_kb(prefix: str):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔢 أشهر", callback_data=f"db_set_{prefix}_months"),
            InlineKeyboardButton("🔢 أيام", callback_data=f"db_set_{prefix}_days"),
        ],
        [
            InlineKeyboardButton("🔢 ساعات", callback_data=f"db_set_{prefix}_hours"),
            InlineKeyboardButton("🔢 دقائق", callback_data=f"db_set_{prefix}_minutes"),
        ],
        [
            InlineKeyboardButton("🔀 أيام + ساعات", callback_data=f"db_combo_{prefix}"),
            InlineKeyboardButton("🗑 تصفير", callback_data=f"db_reset_{prefix}"),
        ],
        [
            InlineKeyboardButton("✅ تطبيق", callback_data=f"db_apply_{prefix}"),
            InlineKeyboardButton("🔙 رجوع", callback_data=f"db_back_{prefix}"),
        ],
    ])


def confirm_kb():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ حفظ وتفعيل", callback_data="task_save"),
            InlineKeyboardButton("❌ إلغاء", callback_data="menu_main"),
        ],
    ])


def task_actions_kb(idx: int, active: bool):
    toggle = "⏸ إيقاف" if active else "▶️ تشغيل"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(toggle, callback_data=f"task_toggle_{idx}"),
            InlineKeyboardButton("🗑 حذف", callback_data=f"task_del_{idx}"),
        ],
        [InlineKeyboardButton("🔙 رجوع", callback_data="menu_tasks")],
    ])


# ---------- Commands ----------
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = str(update.effective_user.id)
    sessions = load_json(SESSIONS_FILE)
    if uid in sessions:
        await update.message.reply_text(
            "✅ حسابك مسجل.\nاختر من القائمة:",
            reply_markup=main_menu_kb(),
        )
        return

    client = TelegramClient(StringSession(), API_ID, API_HASH)
    await client.connect()
    pending_auth[uid] = {"client": client, "step": "phone"}
    await update.message.reply_text(
        "👋 أهلاً بك!\nأرسل رقم هاتفك مع رمز الدولة (مثال: +9677XXXXXXXX)."
    )


async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("القائمة الرئيسية:", reply_markup=main_menu_kb())


# ---------- Auth text router ----------
async def auth_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = str(update.effective_user.id)
    state = pending_auth[uid]
    client = state["client"]
    text = (update.message.text or "").strip()
    clean = "".join(text.split()) if state["step"] in ("phone", "code") else text
    try:
        if state["step"] == "phone":
            sent = await client.send_code_request(clean)
            state.update(phone=clean, phone_code_hash=sent.phone_code_hash, step="code")
            await update.message.reply_text("📩 أرسل كود التحقق:")
        elif state["step"] == "code":
            try:
                await client.sign_in(
                    phone=state["phone"],
                    code=clean,
                    phone_code_hash=state["phone_code_hash"],
                )
            except SessionPasswordNeededError:
                state["step"] = "2fa"
                await update.message.reply_text("🔐 أرسل كلمة مرور 2FA:")
                return
            sessions = load_json(SESSIONS_FILE)
            sessions[uid] = client.session.save()
            save_json(SESSIONS_FILE, sessions)
            await client.disconnect()
            pending_auth.pop(uid, None)
            await update.message.reply_text("✅ تم الربط! اختر:", reply_markup=main_menu_kb())
        elif state["step"] == "2fa":
            await client.sign_in(password=text)
            sessions = load_json(SESSIONS_FILE)
            sessions[uid] = client.session.save()
            save_json(SESSIONS_FILE, sessions)
            await client.disconnect()
            pending_auth.pop(uid, None)
            await update.message.reply_text("✅ تم التحقق! اختر:", reply_markup=main_menu_kb())
    except PhoneCodeInvalidError:
        await update.message.reply_text("❌ الكود غير صحيح. أعد الإرسال.")
    except PhoneCodeExpiredError:
        state["step"] = "phone"
        await update.message.reply_text("⌛ انتهت صلاحية الكود. أرسل الرقم مجدداً.")
    except PhoneNumberInvalidError:
        await update.message.reply_text("❌ رقم الهاتف غير صحيح.")
    except FloodWaitError as e:
        await update.message.reply_text(f"⏳ انتظر {e.seconds} ثانية.")
    except Exception as e:
        await update.message.reply_text(f"خطأ: {e}")


# ---------- Load dialogs ----------
async def fetch_dialogs(uid: str) -> list:
    sessions = load_json(SESSIONS_FILE)
    if uid not in sessions:
        return []
    client = TelegramClient(StringSession(sessions[uid]), API_ID, API_HASH)
    await client.connect()
    dialogs = []
    try:
        async for d in client.iter_dialogs(limit=200):
            ent = d.entity
            if isinstance(ent, Channel):
                icon = "📢" if getattr(ent, "broadcast", False) else "👥"
            elif isinstance(ent, Chat):
                icon = "👥"
            elif isinstance(ent, User):
                icon = "👤"
            else:
                icon = "💬"
            dialogs.append({
                "id": d.id,
                "title": d.name or str(d.id),
                "icon": icon,
            })
    except Exception as e:
        print("fetch_dialogs error:", e, flush=True)
    await client.disconnect()
    return dialogs


# ---------- Task draft text/forward router ----------
async def task_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = str(update.effective_user.id)
    state = pending_tasks[uid]
    msg = update.message
    text = (msg.text or msg.caption or "").strip()
    step = state["step"]

    if step == "message":
        if not text:
            await msg.reply_text("❌ أرسل نص الرسالة.")
            return
        state["draft"]["message"] = text
        state["step"] = "interval"
        await msg.reply_text("⏱ اختر الفاصل الزمني:", reply_markup=interval_kb())

    elif step == "forward_source":
        # 1) محاولة استخراج المصدر من رسالة موجّهة مباشرة إلى البوت
        parsed = extract_forward_origin(msg)
        # 2) أو من رابط t.me/channel/123 أو t.me/c/123456/123
        if not parsed and text:
            parsed = parse_tg_message_link(text)
        if not parsed:
            await msg.reply_text(
                "❌ لم أستطع تحديد الرسالة.\n"
                "• أرسل **رابط المنشور** (مثال: `https://t.me/channel/123` أو `https://t.me/c/123456789/45`)\n"
                "• أو **وجّه المنشور من القناة** مباشرة إلى هنا.",
            )
            return
        source_peer, source_msg_id = parsed
        state["draft"]["source_peer"] = source_peer
        state["draft"]["source_msg_id"] = source_msg_id
        state["step"] = "interval"
        await msg.reply_text(
            f"✅ تم التقاط المصدر: {source_peer} | رسالة #{source_msg_id}\n⏱ اختر الفاصل الزمني:",
            reply_markup=interval_kb(),
        )

    elif step == "iv_custom":
        try:
            s = text.lower()
            if s.endswith("s"):
                sec = int(s[:-1])
            elif s.endswith("m"):
                sec = int(s[:-1]) * 60
            elif s.endswith("h"):
                sec = int(s[:-1]) * 3600
            else:
                sec = int(s) * 60
            sec = max(10, sec)
        except ValueError:
            await msg.reply_text("❌ مثال: 90s أو 2m أو 1h")
            return
        state["draft"]["interval_seconds"] = sec
        state["step"] = "start_at"
        await msg.reply_text("▶️ اختر وقت البدء:", reply_markup=when_kb("start"))

    elif step.startswith("db_input_"):
        _, _, prefix, field = step.split("_", 3)
        if not text.isdigit():
            await msg.reply_text("❌ أرسل رقماً صحيحاً فقط (مثال: 5).")
            return
        val = int(text)
        b = state.setdefault("dur_builder", empty_builder(prefix))
        b[field] = val
        state["step"] = f"db_builder_{prefix}"
        await msg.reply_text(
            f"🧩 مُركّب المدة ({prefix}):\n{format_builder(b)}",
            reply_markup=duration_builder_kb(prefix),
        )

    elif step.startswith("db_combo_input_"):
        prefix = step.split("_")[-1]
        parsed = parse_days_hours_minutes(text)
        if not parsed:
            await msg.reply_text(
                "❌ مثال صحيح: 4 5 (يعني 4 أيام و5 ساعات) أو 4d 5h 30m"
            )
            return
        days, hours, minutes = parsed
        b = state.setdefault("dur_builder", empty_builder(prefix))
        b["days"] = days
        b["hours"] = hours
        b["minutes"] = minutes
        state["step"] = f"db_builder_{prefix}"
        await msg.reply_text(
            f"🧩 مُركّب المدة ({prefix}):\n{format_builder(b)}",
            reply_markup=duration_builder_kb(prefix),
        )

    elif step == "start_custom":
        try:
            dt = datetime.strptime(text, TIME_FMT).strftime(TIME_FMT)
        except ValueError:
            await msg.reply_text("❌ الصيغة: YYYY-MM-DD HH:MM")
            return
        state["draft"]["start_at"] = dt
        state["step"] = "end_at"
        await msg.reply_text(
            f"▶️ وقت البدء: {dt}\n⏹ اختر مدة أو وقت النهاية:",
            reply_markup=when_kb("end"),
        )

    elif step == "end_custom":
        try:
            dt = datetime.strptime(text, TIME_FMT).strftime(TIME_FMT)
        except ValueError:
            await msg.reply_text("❌ الصيغة: YYYY-MM-DD HH:MM")
            return
        state["draft"]["end_at"] = dt
        state["step"] = "confirm"
        await msg.reply_text(
            f"{format_task_summary(state['draft'])}\n\n✅ تأكيد المهمة؟",
            reply_markup=confirm_kb(),
        )


# ---------- Callback router ----------
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = str(q.from_user.id)
    data = q.data

    if data == "menu_main":
        pending_tasks.pop(uid, None)
        await q.edit_message_text("القائمة الرئيسية:", reply_markup=main_menu_kb())
        return

    if data == "menu_logout":
        sessions = load_json(SESSIONS_FILE)
        sessions.pop(uid, None)
        save_json(SESSIONS_FILE, sessions)
        pending_auth.pop(uid, None)
        pending_tasks.pop(uid, None)
        old_client = worker_clients.pop(uid, None)
        if old_client:
            try:
                await old_client.disconnect()
            except Exception:
                pass
        await q.edit_message_text("🚪 تم حذف الجلسة. أرسل /start للربط.")
        return

    if data == "menu_newtask":
        if uid not in load_json(SESSIONS_FILE):
            await q.edit_message_text("❗ سجّل أولاً عبر /start")
            return
        await q.edit_message_text("⏳ جاري جلب محادثاتك...")
        dialogs = await fetch_dialogs(uid)
        if not dialogs:
            await q.edit_message_text("⚠️ لا توجد محادثات.", reply_markup=main_menu_kb())
            return
        pending_tasks[uid] = {
            "step": "targets",
            "draft": {"active": True, "mode": "text"},
            "dialogs": dialogs,
            "selected": set(),
            "page": 0,
        }
        await q.edit_message_text(
            "1️⃣ اختر الأهداف (يمكن اختيار أكثر من هدف):",
            reply_markup=targets_kb(dialogs, pending_tasks[uid]["selected"], 0),
        )
        return

    if data.startswith("tg_toggle_"):
        st = pending_tasks.get(uid)
        if not st:
            await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
            return
        idx = int(data.split("_")[-1])
        st["selected"].symmetric_difference_update({idx})
        await q.edit_message_reply_markup(
            reply_markup=targets_kb(st["dialogs"], st["selected"], st["page"])
        )
        return

    if data.startswith("tg_page_"):
        st = pending_tasks.get(uid)
        if not st:
            await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
            return
        st["page"] = int(data.split("_")[-1])
        await q.edit_message_reply_markup(
            reply_markup=targets_kb(st["dialogs"], st["selected"], st["page"])
        )
        return

    if data == "tg_done":
        st = pending_tasks.get(uid)
        if not st:
            await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
            return
        if not st["selected"]:
            await q.answer("اختر هدفاً واحداً على الأقل!", show_alert=True)
            return
        st["draft"]["targets"] = [st["dialogs"][i]["id"] for i in sorted(st["selected"])]
        st["step"] = "mode"
        await q.edit_message_text("2️⃣ اختر نوع الإرسال:", reply_markup=mode_kb())
        return

    if data in ("mode_text", "mode_forward"):
        st = pending_tasks.get(uid)
        if not st:
            await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
            return
        if data == "mode_text":
            st["draft"]["mode"] = "text"
            st["step"] = "message"
            await q.edit_message_text("✉️ أرسل نص الرسالة:")
        else:
            st["draft"]["mode"] = "forward"
            st["step"] = "forward_source"
            await q.edit_message_text(
                "↪️ أرسل **رابط المنشور** (مثال: `https://t.me/channel/123`)\n"
                "أو **وجّه المنشور** مباشرة إلى البوت.",
            )
        return

    if data.startswith("iv_"):
        st = pending_tasks.get(uid)
        if not st:
            await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
            return
        val = data[3:]
        if val == "custom":
            st["step"] = "iv_custom"
            await q.edit_message_text("✏️ أرسل الفاصل (مثال: 90s, 2m, 1h):")
            return
        mapping = {
            "10s": 10, "30s": 30, "1m": 60, "5m": 300,
            "15m": 900, "30m": 1800, "1h": 3600,
        }
        st["draft"]["interval_seconds"] = mapping[val]
        st["step"] = "start_at"
        await q.edit_message_text("▶️ اختر وقت البدء:", reply_markup=when_kb("start"))
        return

    if data in ("start_now", "end_open"):
        st = pending_tasks.get(uid)
        if not st:
            await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
            return
        if data == "start_now":
            st["draft"]["start_at"] = None
            st["step"] = "end_at"
            await q.edit_message_text("⏹ اختر مدة أو وقت النهاية:", reply_markup=when_kb("end"))
        else:
            st["draft"]["end_at"] = None
            st["step"] = "confirm"
            await q.edit_message_text(
                f"{format_task_summary(st['draft'])}\n\n✅ تأكيد المهمة؟",
                reply_markup=confirm_kb(),
            )
        return

    if data.startswith(("start_pre_", "end_pre_")):
        st = pending_tasks.get(uid)
        if not st:
            await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
            return
        prefix, _, preset_key = data.split("_", 2)
        if prefix == "start":
            computed = add_preset_to_time(None, preset_key)
            st["draft"]["start_at"] = computed
            st["step"] = "end_at"
            await q.edit_message_text(
                f"▶️ وقت البدء: {computed}\n⏹ اختر مدة أو وقت النهاية:",
                reply_markup=when_kb("end"),
            )
        else:
            computed = add_preset_to_time(st["draft"].get("start_at"), preset_key)
            st["draft"]["end_at"] = computed
            st["step"] = "confirm"
            await q.edit_message_text(
                f"{format_task_summary(st['draft'])}\n\n✅ تأكيد المهمة؟",
                reply_markup=confirm_kb(),
            )
        return

    if data.endswith("_builder"):
        st = pending_tasks.get(uid)
        if not st:
            await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
            return
        prefix = data.split("_")[0]
        b = empty_builder(prefix)
        st["dur_builder"] = b
        st["step"] = f"db_builder_{prefix}"
        await q.edit_message_text(
            f"🧩 مُركّب المدة ({prefix}):\n{format_builder(b)}",
            reply_markup=duration_builder_kb(prefix),
        )
        return

    if data.startswith("db_set_"):
        st = pending_tasks.get(uid)
        if not st:
            await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
            return
        _, _, prefix, field = data.split("_", 3)
        labels = {
            "months": "عدد الأشهر (مثال: 5)",
            "days": "عدد الأيام (مثال: 5)",
            "hours": "عدد الساعات (مثال: 5)",
            "minutes": "عدد الدقائق (مثال: 30)",
        }
        st["step"] = f"db_input_{prefix}_{field}"
        await q.edit_message_text(f"🔢 أرسل {labels[field]}:")
        return

    if data.startswith("db_combo_"):
        st = pending_tasks.get(uid)
        if not st:
            await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
            return
        prefix = data.split("_")[-1]
        st["step"] = f"db_combo_input_{prefix}"
        await q.edit_message_text(
            "🔀 أرسل الأيام والساعات معاً (مثال: 4 5 لـ 4 أيام و5 ساعات، أو 4d 5h 30m):"
        )
        return

    if data.startswith("db_reset_"):
        st = pending_tasks.get(uid)
        if not st:
            await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
            return
        prefix = data.split("_")[-1]
        b = empty_builder(prefix)
        st["dur_builder"] = b
        await q.edit_message_text(
            f"🧩 مُركّب المدة ({prefix}):\n{format_builder(b)}",
            reply_markup=duration_builder_kb(prefix),
        )
        return

    if data.startswith("db_back_"):
        st = pending_tasks.get(uid)
        if not st:
            await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
            return
        prefix = data.split("_")[-1]
        st["step"] = "start_at" if prefix == "start" else "end_at"
        await q.edit_message_text(
            "▶️ اختر وقت البدء:" if prefix == "start" else "⏹ اختر مدة أو وقت النهاية:",
            reply_markup=when_kb(prefix),
        )
        return

    if data.startswith("db_apply_"):
        st = pending_tasks.get(uid)
        if not st:
            await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
            return
        prefix = data.split("_")[-1]
        b = st.get("dur_builder") or empty_builder(prefix)
        if prefix == "start":
            computed = apply_builder_to_time(None, b)
            st["draft"]["start_at"] = computed
            st["step"] = "end_at"
            await q.edit_message_text(
                f"▶️ وقت البدء: {computed}\n⏹ اختر مدة أو وقت النهاية:",
                reply_markup=when_kb("end"),
            )
        else:
            computed = apply_builder_to_time(st["draft"].get("start_at"), b)
            st["draft"]["end_at"] = computed
            st["step"] = "confirm"
            await q.edit_message_text(
                f"{format_task_summary(st['draft'])}\n\n✅ تأكيد المهمة؟",
                reply_markup=confirm_kb(),
            )
        return

    if data == "start_custom":
        st = pending_tasks.get(uid)
        if not st:
            await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
            return
        st["step"] = "start_custom"
        await q.edit_message_text("✏️ أرسل التاريخ (YYYY-MM-DD HH:MM):")
        return

    if data == "end_custom":
        st = pending_tasks.get(uid)
        if not st:
            await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
            return
        st["step"] = "end_custom"
        await q.edit_message_text("✏️ أرسل التاريخ (YYYY-MM-DD HH:MM):")
        return

    if data == "task_save":
        st = pending_tasks.get(uid)
        if not st:
            await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
            return
        st["draft"]["last_run"] = 0
        all_tasks = load_json(TASKS_FILE)
        all_tasks.setdefault(uid, []).append(st["draft"])
        save_json(TASKS_FILE, all_tasks)
        pending_tasks.pop(uid, None)
        await q.edit_message_text("✅ تم حفظ المهمة وتفعيلها.", reply_markup=main_menu_kb())
        return

    if data == "menu_tasks":
        tasks = load_json(TASKS_FILE).get(uid, [])
        if not tasks:
            await q.edit_message_text("📭 لا توجد مهام.", reply_markup=main_menu_kb())
            return
        rows = []
        for i, t in enumerate(tasks):
            status_icon = "🟢" if t.get("active") else "🔴"
            type_icon = "↪️" if t.get("mode") == "forward" else "✉️"
            rows.append([
                InlineKeyboardButton(
                    f"{status_icon} {type_icon} مهمة {i+1} | {t['interval_seconds']}ث | {len(t['targets'])} هدف",
                    callback_data=f"task_view_{i}",
                )
            ])
        rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="menu_main")])
        await q.edit_message_text("📋 مهامك:", reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith("task_view_"):
        idx = int(data.split("_")[-1])
        tasks = load_json(TASKS_FILE).get(uid, [])
        if idx >= len(tasks):
            await q.edit_message_text("غير موجود.", reply_markup=main_menu_kb())
            return
        t = tasks[idx]
        if t.get("mode") == "forward":
            detail = f"المصدر: {t.get('source_peer')} | رسالة #{t.get('source_msg_id')}"
            type_lbl = "↪️ إعادة توجيه"
        else:
            detail = f"النص: {(t.get('message') or '')[:80]}..."
            type_lbl = "✉️ نص عادي"
        text = (
            f"📌 مهمة {idx+1} ({type_lbl})\n"
            f"الحالة: {'🟢 مفعلة' if t.get('active') else '🔴 متوقفة'}\n"
            f"الفاصل: {t['interval_seconds']}ث\n"
            f"من: {t.get('start_at') or 'الآن'}\n"
            f"إلى: {t.get('end_at') or 'مفتوح'}\n"
            f"الأهداف: {len(t['targets'])}\n"
            f"{detail}"
        )
        await q.edit_message_text(text, reply_markup=task_actions_kb(idx, t.get("active")))
        return

    if data.startswith("task_toggle_"):
        idx = int(data.split("_")[-1])
        all_tasks = load_json(TASKS_FILE)
        tasks = all_tasks.get(uid, [])
        if idx >= len(tasks):
            await q.edit_message_text("غير موجود.", reply_markup=main_menu_kb())
            return
        tasks[idx]["active"] = not tasks[idx].get("active", False)
        save_json(TASKS_FILE, all_tasks)
        await q.edit_message_reply_markup(
            reply_markup=task_actions_kb(idx, tasks[idx]["active"])
        )
        return

    if data.startswith("task_del_"):
        idx = int(data.split("_")[-1])
        all_tasks = load_json(TASKS_FILE)
        tasks = all_tasks.get(uid, [])
        if idx < len(tasks):
            tasks.pop(idx)
            save_json(TASKS_FILE, all_tasks)
        await q.edit_message_text("🗑 تم الحذف.", reply_markup=main_menu_kb())
        return


# ---------- Unified message router ----------
async def message_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = str(update.effective_user.id)
    if uid in pending_auth:
        return await auth_text(update, context)
    if uid in pending_tasks:
        return await task_message(update, context)


# ---------- Sender worker ----------
async def sender_worker():
    while True:
        try:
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
                    if uid not in worker_clients:
                        c = TelegramClient(StringSession(session_str), API_ID, API_HASH)
                        await c.connect()
                        worker_clients[uid] = c

                    mode = task.get("mode", "text")
                    for target in task["targets"]:
                        try:
                            if mode == "forward":
                                await worker_clients[uid].forward_messages(
                                    entity=target,
                                    messages=int(task["source_msg_id"]),
                                    from_peer=task["source_peer"],
                                )
                            else:
                                await worker_clients[uid].send_message(target, task["message"])
                            await asyncio.sleep(3)
                        except FloodWaitError as e:
                            await asyncio.sleep(e.seconds + 2)
                            break
                        except ChatForwardsRestrictedError:
                            print(f"[user={uid}] target={target} forward restricted by source channel", flush=True)
                            break
                        except Exception as e:
                            print(f"[user={uid}] target={target} error: {e}", flush=True)
                    task["last_run"] = now_ts
                    changed = True

            if changed:
                save_json(TASKS_FILE, all_tasks)
        except Exception as e:
            print("worker error:", e, flush=True)
        await asyncio.sleep(10)


async def post_init(app: Application):
    app.create_task(sender_worker())
    print("Bot running...", flush=True)


def main():
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("menu", menu_cmd))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(~filters.COMMAND, message_router))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()


# import asyncio
# from datetime import datetime, timedelta
# import json
# import os
# import re

# from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
# from telegram.ext import (
#     Application,
#     CallbackQueryHandler,
#     CommandHandler,
#     ContextTypes,
#     MessageHandler,
#     filters,
# )
# from telethon import TelegramClient
# from telethon.errors import (
#     FloodWaitError,
#     PhoneCodeExpiredError,
#     PhoneCodeInvalidError,
#     PhoneNumberInvalidError,
#     SessionPasswordNeededError,
# )
# from telethon.sessions import StringSession
# from telethon.tl.types import Channel, Chat, User

# API_ID = int(os.environ["TG_API_ID"])
# API_HASH = os.environ["TG_API_HASH"]
# BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]

# SESSIONS_FILE = "user_sessions.json"
# TASKS_FILE = "user_tasks.json"
# TIME_FMT = "%Y-%m-%d %H:%M"

# DURATION_PRESETS = {
#     "1h": 3600,
#     "5h": 5 * 3600,
#     "1d": 86400,
#     "1d5h": 86400 + 5 * 3600,
#     "1mo": 30 * 86400,
#     "1y": 365 * 86400,
# }

# pending_auth = {}    # {uid: {...}}
# pending_tasks = {}   # {uid: {"step": ..., "draft": {...}, "dialogs": [...]}}
# worker_clients = {}  # {uid: TelegramClient}


# # ---------- Helpers ----------
# def load_json(path: str) -> dict:
#     if os.path.exists(path):
#         with open(path, "r", encoding="utf-8") as f:
#             return json.load(f)
#     return {}


# def save_json(path: str, data: dict) -> None:
#     with open(path, "w", encoding="utf-8") as f:
#         json.dump(data, f, ensure_ascii=False, indent=2)


# def empty_builder(prefix: str) -> dict:
#     return {
#         "prefix": prefix,  # "start" or "end"
#         "months": 0,
#         "days": 0,
#         "hours": 0,
#         "minutes": 0,
#     }


# def format_builder(b: dict) -> str:
#     return (
#         f"{b['months']} شهر | {b['days']} يوم | "
#         f"{b['hours']} ساعة | {b['minutes']} دقيقة"
#     )


# def apply_builder_to_time(base_str: str | None, b: dict) -> str:
#     base_dt = datetime.strptime(base_str, TIME_FMT) if base_str else datetime.now()
#     total_days = b.get("months", 0) * 30 + b.get("days", 0)
#     delta = timedelta(
#         days=total_days,
#         hours=b.get("hours", 0),
#         minutes=b.get("minutes", 0),
#     )
#     return (base_dt + delta).strftime(TIME_FMT)


# def add_preset_to_time(base_str: str | None, preset_key: str) -> str:
#     base_dt = datetime.strptime(base_str, TIME_FMT) if base_str else datetime.now()
#     seconds = DURATION_PRESETS[preset_key]
#     return (base_dt + timedelta(seconds=seconds)).strftime(TIME_FMT)


# def parse_days_hours_minutes(text: str) -> tuple[int, int, int] | None:
#     """
#     يدعم صيغ مثل:
#     - "4 5" -> (4, 5, 0)
#     - "4d 5h" -> (4, 5, 0)
#     - "4 أيام 5 ساعات 30 دقيقة" -> (4, 5, 30)
#     """
#     t = text.strip().lower()
#     m_re = re.search(r"(\d+)\s*(?:mo|month|months|شهر|أشهر|اشهر)", t)
#     d_re = re.search(r"(\d+)\s*(?:d|day|days|يوم|أيام|ايام)", t)
#     h_re = re.search(r"(\d+)\s*(?:h|hr|hrs|hour|hours|ساعة|ساعات|س)", t)
#     min_re = re.search(r"(\d+)\s*(?:m|min|mins|minute|minutes|دقيقة|دقائق|د)", t)

#     if any([m_re, d_re, h_re, min_re]):
#         months = int(m_re.group(1)) if m_re else 0
#         days = int(d_re.group(1)) if d_re else 0
#         hours = int(h_re.group(1)) if h_re else 0
#         minutes = int(min_re.group(1)) if min_re else 0
#         return months * 30 + days, hours, minutes

#     parts = [p for p in re.split(r"[\s,،/+-]+", t) if p.isdigit()]
#     if len(parts) == 2:
#         return int(parts[0]), int(parts[1]), 0
#     if len(parts) == 3:
#         return int(parts[0]), int(parts[1]), int(parts[2])
#     return None


# def format_task_summary(draft: dict) -> str:
#     targets_count = len(draft.get("targets", []))
#     interval = draft.get("interval_seconds", 0)
#     start_at = draft.get("start_at") or "الآن"
#     end_at = draft.get("end_at") or "مفتوح"
#     msg_preview = (draft.get("message") or "")[:100]
#     return (
#         "📋 ملخص المهمة:\n"
#         f"• الأهداف: {targets_count}\n"
#         f"• الفاصل: كل {interval} ثانية\n"
#         f"• البدء: {start_at}\n"
#         f"• النهاية: {end_at}\n"
#         f"• النص: {msg_preview}"
#     )


# # ---------- UI Keyboards ----------
# def main_menu_kb():
#     return InlineKeyboardMarkup([
#         [InlineKeyboardButton("➕ مهمة جديدة", callback_data="menu_newtask")],
#         [
#             InlineKeyboardButton("📋 مهامي", callback_data="menu_tasks"),
#             InlineKeyboardButton("🚪 خروج", callback_data="menu_logout"),
#         ],
#     ])


# def targets_kb(dialogs, selected, page=0, per_page=8):
#     rows = []
#     start = page * per_page
#     chunk = dialogs[start:start + per_page]
#     for i, d in enumerate(chunk):
#         idx = start + i
#         mark = "✅" if idx in selected else "⬜"
#         rows.append([
#             InlineKeyboardButton(
#                 f"{mark} {d['icon']} {d['title'][:40]}",
#                 callback_data=f"tg_toggle_{idx}",
#             )
#         ])
#     nav = []
#     if page > 0:
#         nav.append(InlineKeyboardButton("⬅️", callback_data=f"tg_page_{page - 1}"))
#     if start + per_page < len(dialogs):
#         nav.append(InlineKeyboardButton("➡️", callback_data=f"tg_page_{page + 1}"))
#     if nav:
#         rows.append(nav)
#     rows.append([
#         InlineKeyboardButton(f"✅ تم ({len(selected)})", callback_data="tg_done"),
#         InlineKeyboardButton("❌ إلغاء", callback_data="menu_main"),
#     ])
#     return InlineKeyboardMarkup(rows)


# def interval_kb():
#     return InlineKeyboardMarkup([
#         [
#             InlineKeyboardButton("10 ثوانٍ", callback_data="iv_10s"),
#             InlineKeyboardButton("30 ثانية", callback_data="iv_30s"),
#         ],
#         [
#             InlineKeyboardButton("1 دقيقة", callback_data="iv_1m"),
#             InlineKeyboardButton("5 دقائق", callback_data="iv_5m"),
#         ],
#         [
#             InlineKeyboardButton("15 دقيقة", callback_data="iv_15m"),
#             InlineKeyboardButton("30 دقيقة", callback_data="iv_30m"),
#         ],
#         [
#             InlineKeyboardButton("1 ساعة", callback_data="iv_1h"),
#             InlineKeyboardButton("✏️ مخصص", callback_data="iv_custom"),
#         ],
#         [InlineKeyboardButton("❌ إلغاء", callback_data="menu_main")],
#     ])


# def when_kb(prefix: str):
#     first_btn = (
#         InlineKeyboardButton("▶️ الآن", callback_data=f"{prefix}_now")
#         if prefix == "start"
#         else InlineKeyboardButton("♾️ مفتوح", callback_data=f"{prefix}_open")
#     )
#     rows = [
#         [first_btn, InlineKeyboardButton("🧩 مُركّب مدة", callback_data=f"{prefix}_builder")],
#         [
#             InlineKeyboardButton("+1 ساعة", callback_data=f"{prefix}_pre_1h"),
#             InlineKeyboardButton("+5 ساعات", callback_data=f"{prefix}_pre_5h"),
#         ],
#         [
#             InlineKeyboardButton("+1 يوم", callback_data=f"{prefix}_pre_1d"),
#             InlineKeyboardButton("+1 يوم و5س", callback_data=f"{prefix}_pre_1d5h"),
#         ],
#     ]
#     if prefix == "end":
#         rows.append([
#             InlineKeyboardButton("+1 شهر", callback_data=f"{prefix}_pre_1mo"),
#             InlineKeyboardButton("+1 سنة", callback_data=f"{prefix}_pre_1y"),
#         ])
#     rows.append([
#         InlineKeyboardButton("✏️ تاريخ ثابت", callback_data=f"{prefix}_custom"),
#         InlineKeyboardButton("❌ إلغاء", callback_data="menu_main"),
#     ])
#     return InlineKeyboardMarkup(rows)


# def duration_builder_kb(prefix: str):
#     return InlineKeyboardMarkup([
#         [
#             InlineKeyboardButton("🔢 أشهر", callback_data=f"db_set_{prefix}_months"),
#             InlineKeyboardButton("🔢 أيام", callback_data=f"db_set_{prefix}_days"),
#         ],
#         [
#             InlineKeyboardButton("🔢 ساعات", callback_data=f"db_set_{prefix}_hours"),
#             InlineKeyboardButton("🔢 دقائق", callback_data=f"db_set_{prefix}_minutes"),
#         ],
#         [
#             InlineKeyboardButton("🔀 أيام + ساعات", callback_data=f"db_combo_{prefix}"),
#             InlineKeyboardButton("🗑 تصفير", callback_data=f"db_reset_{prefix}"),
#         ],
#         [
#             InlineKeyboardButton("✅ تطبيق", callback_data=f"db_apply_{prefix}"),
#             InlineKeyboardButton("🔙 رجوع", callback_data=f"db_back_{prefix}"),
#         ],
#     ])


# def confirm_kb():
#     return InlineKeyboardMarkup([
#         [
#             InlineKeyboardButton("✅ حفظ وتفعيل", callback_data="task_save"),
#             InlineKeyboardButton("❌ إلغاء", callback_data="menu_main"),
#         ],
#     ])


# def task_actions_kb(idx: int, active: bool):
#     toggle = "⏸ إيقاف" if active else "▶️ تشغيل"
#     return InlineKeyboardMarkup([
#         [
#             InlineKeyboardButton(toggle, callback_data=f"task_toggle_{idx}"),
#             InlineKeyboardButton("🗑 حذف", callback_data=f"task_del_{idx}"),
#         ],
#         [InlineKeyboardButton("🔙 رجوع", callback_data="menu_tasks")],
#     ])


# # ---------- Commands ----------
# async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
#     uid = str(update.effective_user.id)
#     sessions = load_json(SESSIONS_FILE)
#     if uid in sessions:
#         await update.message.reply_text(
#             "✅ حسابك مسجل.\nاختر من القائمة:",
#             reply_markup=main_menu_kb(),
#         )
#         return

#     client = TelegramClient(StringSession(), API_ID, API_HASH)
#     await client.connect()
#     pending_auth[uid] = {"client": client, "step": "phone"}
#     await update.message.reply_text(
#         "👋 أهلاً بك!\nأرسل رقم هاتفك مع رمز الدولة (مثال: +9677XXXXXXXX)."
#     )


# async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
#     await update.message.reply_text("القائمة الرئيسية:", reply_markup=main_menu_kb())


# # ---------- Auth text router ----------
# async def auth_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
#     uid = str(update.effective_user.id)
#     state = pending_auth[uid]
#     client = state["client"]
#     text = (update.message.text or "").strip()
#     clean = "".join(text.split()) if state["step"] in ("phone", "code") else text
#     try:
#         if state["step"] == "phone":
#             sent = await client.send_code_request(clean)
#             state.update(phone=clean, phone_code_hash=sent.phone_code_hash, step="code")
#             await update.message.reply_text("📩 أرسل كود التحقق:")
#         elif state["step"] == "code":
#             try:
#                 await client.sign_in(
#                     phone=state["phone"],
#                     code=clean,
#                     phone_code_hash=state["phone_code_hash"],
#                 )
#             except SessionPasswordNeededError:
#                 state["step"] = "2fa"
#                 await update.message.reply_text("🔐 أرسل كلمة مرور 2FA:")
#                 return
#             sessions = load_json(SESSIONS_FILE)
#             sessions[uid] = client.session.save()
#             save_json(SESSIONS_FILE, sessions)
#             await client.disconnect()
#             pending_auth.pop(uid, None)
#             await update.message.reply_text("✅ تم الربط! اختر:", reply_markup=main_menu_kb())
#         elif state["step"] == "2fa":
#             await client.sign_in(password=text)
#             sessions = load_json(SESSIONS_FILE)
#             sessions[uid] = client.session.save()
#             save_json(SESSIONS_FILE, sessions)
#             await client.disconnect()
#             pending_auth.pop(uid, None)
#             await update.message.reply_text("✅ تم التحقق! اختر:", reply_markup=main_menu_kb())
#     except PhoneCodeInvalidError:
#         await update.message.reply_text("❌ الكود غير صحيح. أعد الإرسال.")
#     except PhoneCodeExpiredError:
#         state["step"] = "phone"
#         await update.message.reply_text("⌛ انتهت صلاحية الكود. أرسل الرقم مجدداً.")
#     except PhoneNumberInvalidError:
#         await update.message.reply_text("❌ رقم الهاتف غير صحيح.")
#     except FloodWaitError as e:
#         await update.message.reply_text(f"⏳ انتظر {e.seconds} ثانية.")
#     except Exception as e:
#         await update.message.reply_text(f"خطأ: {e}")


# # ---------- Load dialogs ----------
# async def fetch_dialogs(uid: str) -> list:
#     sessions = load_json(SESSIONS_FILE)
#     if uid not in sessions:
#         return []
#     client = TelegramClient(StringSession(sessions[uid]), API_ID, API_HASH)
#     await client.connect()
#     dialogs = []
#     try:
#         async for d in client.iter_dialogs(limit=200):
#             ent = d.entity
#             if isinstance(ent, Channel):
#                 icon = "📢" if getattr(ent, "broadcast", False) else "👥"
#             elif isinstance(ent, Chat):
#                 icon = "👥"
#             elif isinstance(ent, User):
#                 icon = "👤"
#             else:
#                 icon = "💬"
#             dialogs.append({
#                 "id": d.id,
#                 "title": d.name or str(d.id),
#                 "icon": icon,
#             })
#     except Exception as e:
#         print("fetch_dialogs error:", e, flush=True)
#     await client.disconnect()
#     return dialogs


# # ---------- Task draft text router ----------
# async def task_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
#     uid = str(update.effective_user.id)
#     state = pending_tasks[uid]
#     text = (update.message.text or "").strip()
#     step = state["step"]

#     if step == "message":
#         state["draft"]["message"] = text
#         state["step"] = "interval"
#         await update.message.reply_text("⏱ اختر الفاصل الزمني:", reply_markup=interval_kb())

#     elif step == "iv_custom":
#         try:
#             s = text.lower()
#             if s.endswith("s"):
#                 sec = int(s[:-1])
#             elif s.endswith("m"):
#                 sec = int(s[:-1]) * 60
#             elif s.endswith("h"):
#                 sec = int(s[:-1]) * 3600
#             else:
#                 sec = int(s) * 60
#             sec = max(10, sec)
#         except ValueError:
#             await update.message.reply_text("❌ مثال: 90s أو 2m أو 1h")
#             return
#         state["draft"]["interval_seconds"] = sec
#         state["step"] = "start_at"
#         await update.message.reply_text("▶️ اختر وقت البدء:", reply_markup=when_kb("start"))

#     elif step.startswith("db_input_"):
#         # db_input_{prefix}_{field}
#         _, _, prefix, field = step.split("_", 3)
#         if not text.isdigit():
#             await update.message.reply_text("❌ أرسل رقماً صحيحاً فقط (مثال: 5).")
#             return
#         val = int(text)
#         b = state.setdefault("dur_builder", empty_builder(prefix))
#         b[field] = val
#         state["step"] = f"db_builder_{prefix}"
#         await update.message.reply_text(
#             f"🧩 مُركّب المدة ({prefix}):\n{format_builder(b)}",
#             reply_markup=duration_builder_kb(prefix),
#         )

#     elif step.startswith("db_combo_input_"):
#         prefix = step.split("_")[-1]
#         parsed = parse_days_hours_minutes(text)
#         if not parsed:
#             await update.message.reply_text(
#                 "❌ مثال صحيح: 4 5 (يعني 4 أيام و5 ساعات) أو 4d 5h 30m"
#             )
#             return
#         days, hours, minutes = parsed
#         b = state.setdefault("dur_builder", empty_builder(prefix))
#         b["days"] = days
#         b["hours"] = hours
#         b["minutes"] = minutes
#         state["step"] = f"db_builder_{prefix}"
#         await update.message.reply_text(
#             f"🧩 مُركّب المدة ({prefix}):\n{format_builder(b)}",
#             reply_markup=duration_builder_kb(prefix),
#         )

#     elif step == "start_custom":
#         try:
#             dt = datetime.strptime(text, TIME_FMT).strftime(TIME_FMT)
#         except ValueError:
#             await update.message.reply_text("❌ الصيغة: YYYY-MM-DD HH:MM")
#             return
#         state["draft"]["start_at"] = dt
#         state["step"] = "end_at"
#         await update.message.reply_text(
#             f"▶️ وقت البدء: {dt}\n⏹ اختر مدة أو وقت النهاية:",
#             reply_markup=when_kb("end"),
#         )

#     elif step == "end_custom":
#         try:
#             dt = datetime.strptime(text, TIME_FMT).strftime(TIME_FMT)
#         except ValueError:
#             await update.message.reply_text("❌ الصيغة: YYYY-MM-DD HH:MM")
#             return
#         state["draft"]["end_at"] = dt
#         state["step"] = "confirm"
#         await update.message.reply_text(
#             f"{format_task_summary(state['draft'])}\n\n✅ تأكيد المهمة؟",
#             reply_markup=confirm_kb(),
#         )


# # ---------- Callback router ----------
# async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
#     q = update.callback_query
#     await q.answer()
#     uid = str(q.from_user.id)
#     data = q.data

#     if data == "menu_main":
#         pending_tasks.pop(uid, None)
#         await q.edit_message_text("القائمة الرئيسية:", reply_markup=main_menu_kb())
#         return

#     if data == "menu_logout":
#         sessions = load_json(SESSIONS_FILE)
#         sessions.pop(uid, None)
#         save_json(SESSIONS_FILE, sessions)
#         pending_auth.pop(uid, None)
#         pending_tasks.pop(uid, None)
#         old_client = worker_clients.pop(uid, None)
#         if old_client:
#             try:
#                 await old_client.disconnect()
#             except Exception:
#                 pass
#         await q.edit_message_text("🚪 تم حذف الجلسة. أرسل /start للربط.")
#         return

#     if data == "menu_newtask":
#         if uid not in load_json(SESSIONS_FILE):
#             await q.edit_message_text("❗ سجّل أولاً عبر /start")
#             return
#         await q.edit_message_text("⏳ جاري جلب محادثاتك...")
#         dialogs = await fetch_dialogs(uid)
#         if not dialogs:
#             await q.edit_message_text("⚠️ لا توجد محادثات.", reply_markup=main_menu_kb())
#             return
#         pending_tasks[uid] = {
#             "step": "targets",
#             "draft": {"active": True},
#             "dialogs": dialogs,
#             "selected": set(),
#             "page": 0,
#         }
#         await q.edit_message_text(
#             "1️⃣ اختر الأهداف (يمكن اختيار أكثر من هدف):",
#             reply_markup=targets_kb(dialogs, pending_tasks[uid]["selected"], 0),
#         )
#         return

#     if data.startswith("tg_toggle_"):
#         st = pending_tasks.get(uid)
#         if not st:
#             await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
#             return
#         idx = int(data.split("_")[-1])
#         st["selected"].symmetric_difference_update({idx})
#         await q.edit_message_reply_markup(
#             reply_markup=targets_kb(st["dialogs"], st["selected"], st["page"])
#         )
#         return

#     if data.startswith("tg_page_"):
#         st = pending_tasks.get(uid)
#         if not st:
#             await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
#             return
#         st["page"] = int(data.split("_")[-1])
#         await q.edit_message_reply_markup(
#             reply_markup=targets_kb(st["dialogs"], st["selected"], st["page"])
#         )
#         return

#     if data == "tg_done":
#         st = pending_tasks.get(uid)
#         if not st:
#             await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
#             return
#         if not st["selected"]:
#             await q.answer("اختر هدفاً واحداً على الأقل!", show_alert=True)
#             return
#         st["draft"]["targets"] = [st["dialogs"][i]["id"] for i in sorted(st["selected"])]
#         st["step"] = "message"
#         await q.edit_message_text("2️⃣ أرسل نص الرسالة:")
#         return

#     if data.startswith("iv_"):
#         st = pending_tasks.get(uid)
#         if not st:
#             await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
#             return
#         val = data[3:]
#         if val == "custom":
#             st["step"] = "iv_custom"
#             await q.edit_message_text("✏️ أرسل الفاصل (مثال: 90s, 2m, 1h):")
#             return
#         mapping = {
#             "10s": 10, "30s": 30, "1m": 60, "5m": 300,
#             "15m": 900, "30m": 1800, "1h": 3600,
#         }
#         st["draft"]["interval_seconds"] = mapping[val]
#         st["step"] = "start_at"
#         await q.edit_message_text("▶️ اختر وقت البدء:", reply_markup=when_kb("start"))
#         return

#     # ---- start / end presets & builder ----
#     if data in ("start_now", "end_open"):
#         st = pending_tasks.get(uid)
#         if not st:
#             await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
#             return
#         if data == "start_now":
#             st["draft"]["start_at"] = None
#             st["step"] = "end_at"
#             await q.edit_message_text("⏹ اختر مدة أو وقت النهاية:", reply_markup=when_kb("end"))
#         else:
#             st["draft"]["end_at"] = None
#             st["step"] = "confirm"
#             await q.edit_message_text(
#                 f"{format_task_summary(st['draft'])}\n\n✅ تأكيد المهمة؟",
#                 reply_markup=confirm_kb(),
#             )
#         return

#     if data.startswith(("start_pre_", "end_pre_")):
#         st = pending_tasks.get(uid)
#         if not st:
#             await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
#             return
#         prefix, _, preset_key = data.split("_", 2)
#         if prefix == "start":
#             computed = add_preset_to_time(None, preset_key)
#             st["draft"]["start_at"] = computed
#             st["step"] = "end_at"
#             await q.edit_message_text(
#                 f"▶️ وقت البدء: {computed}\n⏹ اختر مدة أو وقت النهاية:",
#                 reply_markup=when_kb("end"),
#             )
#         else:
#             computed = add_preset_to_time(st["draft"].get("start_at"), preset_key)
#             st["draft"]["end_at"] = computed
#             st["step"] = "confirm"
#             await q.edit_message_text(
#                 f"{format_task_summary(st['draft'])}\n\n✅ تأكيد المهمة؟",
#                 reply_markup=confirm_kb(),
#             )
#         return

#     if data.endswith("_builder"):
#         st = pending_tasks.get(uid)
#         if not st:
#             await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
#             return
#         prefix = data.split("_")[0]
#         b = empty_builder(prefix)
#         st["dur_builder"] = b
#         st["step"] = f"db_builder_{prefix}"
#         await q.edit_message_text(
#             f"🧩 مُركّب المدة ({prefix}):\n{format_builder(b)}",
#             reply_markup=duration_builder_kb(prefix),
#         )
#         return

#     if data.startswith("db_set_"):
#         st = pending_tasks.get(uid)
#         if not st:
#             await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
#             return
#         _, _, prefix, field = data.split("_", 3)
#         labels = {
#             "months": "عدد الأشهر (مثال: 5)",
#             "days": "عدد الأيام (مثال: 5)",
#             "hours": "عدد الساعات (مثال: 5)",
#             "minutes": "عدد الدقائق (مثال: 30)",
#         }
#         st["step"] = f"db_input_{prefix}_{field}"
#         await q.edit_message_text(f"🔢 أرسل {labels[field]}:")
#         return

#     if data.startswith("db_combo_"):
#         st = pending_tasks.get(uid)
#         if not st:
#             await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
#             return
#         prefix = data.split("_")[-1]
#         st["step"] = f"db_combo_input_{prefix}"
#         await q.edit_message_text(
#             "🔀 أرسل الأيام والساعات معاً (مثال: 4 5 لـ 4 أيام و5 ساعات، أو 4d 5h 30m):"
#         )
#         return

#     if data.startswith("db_reset_"):
#         st = pending_tasks.get(uid)
#         if not st:
#             await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
#             return
#         prefix = data.split("_")[-1]
#         b = empty_builder(prefix)
#         st["dur_builder"] = b
#         await q.edit_message_text(
#             f"🧩 مُركّب المدة ({prefix}):\n{format_builder(b)}",
#             reply_markup=duration_builder_kb(prefix),
#         )
#         return

#     if data.startswith("db_back_"):
#         st = pending_tasks.get(uid)
#         if not st:
#             await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
#             return
#         prefix = data.split("_")[-1]
#         st["step"] = "start_at" if prefix == "start" else "end_at"
#         await q.edit_message_text(
#             "▶️ اختر وقت البدء:" if prefix == "start" else "⏹ اختر مدة أو وقت النهاية:",
#             reply_markup=when_kb(prefix),
#         )
#         return

#     if data.startswith("db_apply_"):
#         st = pending_tasks.get(uid)
#         if not st:
#             await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
#             return
#         prefix = data.split("_")[-1]
#         b = st.get("dur_builder") or empty_builder(prefix)
#         if prefix == "start":
#             computed = apply_builder_to_time(None, b)
#             st["draft"]["start_at"] = computed
#             st["step"] = "end_at"
#             await q.edit_message_text(
#                 f"▶️ وقت البدء: {computed}\n⏹ اختر مدة أو وقت النهاية:",
#                 reply_markup=when_kb("end"),
#             )
#         else:
#             computed = apply_builder_to_time(st["draft"].get("start_at"), b)
#             st["draft"]["end_at"] = computed
#             st["step"] = "confirm"
#             await q.edit_message_text(
#                 f"{format_task_summary(st['draft'])}\n\n✅ تأكيد المهمة؟",
#                 reply_markup=confirm_kb(),
#             )
#         return

#     if data == "start_custom":
#         st = pending_tasks.get(uid)
#         if not st:
#             await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
#             return
#         st["step"] = "start_custom"
#         await q.edit_message_text("✏️ أرسل التاريخ (YYYY-MM-DD HH:MM):")
#         return

#     if data == "end_custom":
#         st = pending_tasks.get(uid)
#         if not st:
#             await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
#             return
#         st["step"] = "end_custom"
#         await q.edit_message_text("✏️ أرسل التاريخ (YYYY-MM-DD HH:MM):")
#         return

#     if data == "task_save":
#         st = pending_tasks.get(uid)
#         if not st:
#             await q.edit_message_text("انتهت الجلسة المؤقتة.", reply_markup=main_menu_kb())
#             return
#         st["draft"]["last_run"] = 0
#         all_tasks = load_json(TASKS_FILE)
#         all_tasks.setdefault(uid, []).append(st["draft"])
#         save_json(TASKS_FILE, all_tasks)
#         pending_tasks.pop(uid, None)
#         await q.edit_message_text("✅ تم حفظ المهمة وتفعيلها.", reply_markup=main_menu_kb())
#         return

#     if data == "menu_tasks":
#         tasks = load_json(TASKS_FILE).get(uid, [])
#         if not tasks:
#             await q.edit_message_text("📭 لا توجد مهام.", reply_markup=main_menu_kb())
#             return
#         rows = []
#         for i, t in enumerate(tasks):
#             status_icon = "🟢" if t.get("active") else "🔴"
#             rows.append([
#                 InlineKeyboardButton(
#                     f"{status_icon} مهمة {i+1} | {t['interval_seconds']}ث | {len(t['targets'])} هدف",
#                     callback_data=f"task_view_{i}",
#                 )
#             ])
#         rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="menu_main")])
#         await q.edit_message_text("📋 مهامك:", reply_markup=InlineKeyboardMarkup(rows))
#         return

#     if data.startswith("task_view_"):
#         idx = int(data.split("_")[-1])
#         tasks = load_json(TASKS_FILE).get(uid, [])
#         if idx >= len(tasks):
#             await q.edit_message_text("غير موجود.", reply_markup=main_menu_kb())
#             return
#         t = tasks[idx]
#         text = (
#             f"📌 مهمة {idx+1}\n"
#             f"الحالة: {'🟢 مفعلة' if t.get('active') else '🔴 متوقفة'}\n"
#             f"الفاصل: {t['interval_seconds']}ث\n"
#             f"من: {t.get('start_at') or 'الآن'}\n"
#             f"إلى: {t.get('end_at') or 'مفتوح'}\n"
#             f"الأهداف: {len(t['targets'])}\n"
#             f"النص: {t['message'][:80]}..."
#         )
#         await q.edit_message_text(text, reply_markup=task_actions_kb(idx, t.get("active")))
#         return

#     if data.startswith("task_toggle_"):
#         idx = int(data.split("_")[-1])
#         all_tasks = load_json(TASKS_FILE)
#         tasks = all_tasks.get(uid, [])
#         if idx >= len(tasks):
#             await q.edit_message_text("غير موجود.", reply_markup=main_menu_kb())
#             return
#         tasks[idx]["active"] = not tasks[idx].get("active", False)
#         save_json(TASKS_FILE, all_tasks)
#         await q.edit_message_reply_markup(
#             reply_markup=task_actions_kb(idx, tasks[idx]["active"])
#         )
#         return

#     if data.startswith("task_del_"):
#         idx = int(data.split("_")[-1])
#         all_tasks = load_json(TASKS_FILE)
#         tasks = all_tasks.get(uid, [])
#         if idx < len(tasks):
#             tasks.pop(idx)
#             save_json(TASKS_FILE, all_tasks)
#         await q.edit_message_text("🗑 تم الحذف.", reply_markup=main_menu_kb())
#         return


# # ---------- Unified text router ----------
# async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
#     uid = str(update.effective_user.id)
#     if uid in pending_auth:
#         return await auth_text(update, context)
#     if uid in pending_tasks:
#         return await task_text(update, context)


# # ---------- Sender worker ----------
# async def sender_worker():
#     while True:
#         try:
#             now_ts = asyncio.get_event_loop().time()
#             now_dt = datetime.now()
#             sessions = load_json(SESSIONS_FILE)
#             all_tasks = load_json(TASKS_FILE)
#             changed = False

#             for uid, tasks in all_tasks.items():
#                 session_str = sessions.get(uid)
#                 if not session_str:
#                     continue
#                 for task in tasks:
#                     if not task.get("active"):
#                         continue
#                     if task.get("start_at") and now_dt < datetime.strptime(task["start_at"], TIME_FMT):
#                         continue
#                     if task.get("end_at") and now_dt > datetime.strptime(task["end_at"], TIME_FMT):
#                         task["active"] = False
#                         changed = True
#                         continue
#                     if now_ts - task.get("last_run", 0) < task.get("interval_seconds", 3600):
#                         continue
#                     if uid not in worker_clients:
#                         c = TelegramClient(StringSession(session_str), API_ID, API_HASH)
#                         await c.connect()
#                         worker_clients[uid] = c
#                     for target in task["targets"]:
#                         try:
#                             await worker_clients[uid].send_message(target, task["message"])
#                             await asyncio.sleep(3)
#                         except FloodWaitError as e:
#                             await asyncio.sleep(e.seconds + 2)
#                             break
#                         except Exception as e:
#                             print(f"[user={uid}] target={target} error: {e}", flush=True)
#                     task["last_run"] = now_ts
#                     changed = True

#             if changed:
#                 save_json(TASKS_FILE, all_tasks)
#         except Exception as e:
#             print("worker error:", e, flush=True)
#         await asyncio.sleep(10)


# async def post_init(app: Application):
#     app.create_task(sender_worker())
#     print("Bot running...", flush=True)


# def main():
#     app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
#     app.add_handler(CommandHandler("start", start_cmd))
#     app.add_handler(CommandHandler("menu", menu_cmd))
#     app.add_handler(CallbackQueryHandler(on_callback))
#     app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))
#     app.run_polling(drop_pending_updates=True)


# if __name__ == "__main__":
#     main()
