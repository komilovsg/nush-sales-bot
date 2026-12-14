import asyncio
import json
import os
import re
import sqlite3
import urllib.request
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup, Update
from telegram.ext import Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, TypeHandler, ContextTypes, MessageHandler, filters

# .env рядом с bot.py (BOT_TOKEN=...), без лишних библиотек
_env = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if os.path.exists(_env):
    for _line in open(_env, encoding="utf-8"):
        if "=" in _line and not _line.lstrip().startswith("#"):
            _k, _v = _line.strip().split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

TOKEN = os.environ["BOT_TOKEN"]
TZ = ZoneInfo(os.getenv("TZ_NAME", "Asia/Dushanbe"))
REPORT_DAY = int(os.getenv("REPORT_DAY", "1"))  # 0=вс, 1=пн ... 6=сб
REPORT_HOUR = int(os.getenv("REPORT_HOUR", "10"))
DB = os.getenv("DB_PATH", "orders.db")
# владельцы через запятую: первая — Нуш (ей идут копии базы), дальше — кто поддерживает бота
OWNERS = [x.strip().lstrip("@").lower() for x in os.getenv("OWNER_USERNAME", "").split(",") if x.strip()]
OWNER_USERNAME = OWNERS[0] if OWNERS else ""
AI_MODEL = os.getenv("AI_MODEL", "gemini-2.5-flash-lite")  # бесплатный тариф Google AI Studio

MONTHS = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
          "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]

# --- правила (без ИИ) ---
# "план 150", "план на январь 150 заказов"
PLAN_RE = re.compile(r"\bплан\b(?:\s+на\s+[а-яё]+)?\s*[:\-—]?\s*(\d{1,5})", re.I)
# "продала", "продано 3", "продал 2 шт", "продажа", "+1 заказ", "оформила заказ"
SALE_RE = re.compile(r"(прода(л|ла|но|ли|жа|ём|ем)|оформ\w*\s+заказ|\+\s*\d+\s*заказ)", re.I)
COUNT_RE = re.compile(r"(?:прода\w*|\+)\s*(\d{1,3})\b|\b(\d{1,3})\s*(?:шт|заказ)", re.I)
NUM_RE = re.compile(r"#(\d+)")
# карточка заказа: «#49» + сумма/адрес/доставка/телефон
ORDER_CARD_RE = re.compile(r"(сумм|адрес|достав|телефон|сомон|смн|оплат|заказ)", re.I)
MAX_QTY = int(os.getenv("MAX_QTY", "20"))
NOT_SALE_RE = re.compile(r"\b(не\s+прода|отмен|возврат)", re.I)

db = sqlite3.connect(DB, check_same_thread=False)
db.executescript("""
CREATE TABLE IF NOT EXISTS sales (chat_id INT, user_id INT, name TEXT, qty INT, num INT, ts TEXT, msg_id INT);
CREATE TABLE IF NOT EXISTS plans (chat_id INT, user_id INT, name TEXT, month TEXT, plan INT,
                                  PRIMARY KEY (chat_id, user_id, month));
CREATE TABLE IF NOT EXISTS chats (chat_id INT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
""")


def now():
    return datetime.now(TZ)


def month_key(dt=None):
    return (dt or now()).strftime("%Y-%m")


def is_owner(user):
    return (user.username or "").lower() in OWNERS


_ok_chats, _bad_chats = set(), set()


async def guard(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Бот работает только в группах, где владелица — админ. Чужие группы — выходим."""
    chat = update.effective_chat
    if not OWNERS or not chat or chat.type == "private" or chat.id in _ok_chats:
        return
    if chat.id not in _bad_chats:
        try:
            admins = await ctx.bot.get_chat_administrators(chat.id)
            if any((a.user.username or "").lower() in OWNERS for a in admins):
                _ok_chats.add(chat.id)
                return
        except Exception:
            pass  # не смогли проверить — считаем группу чужой
        _bad_chats.add(chat.id)
        try:
            await ctx.bot.send_message(chat.id, "Этот бот работает только в группе Нуш. Выхожу 👋")
            await ctx.bot.leave_chat(chat.id)
        except Exception:
            pass
    raise ApplicationHandlerStop


def get_setting(key):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def parse_rules(text):
    """Возвращает ('plan', n) | ('sale', qty, num) | None. Чистые правила, без ИИ."""
    if m := PLAN_RE.search(text):
        return ("plan", int(m.group(1)))
    n = NUM_RE.search(text)
    if n and ORDER_CARD_RE.search(text) and not NOT_SALE_RE.search(text):
        return ("sale", 1, int(n.group(1)))  # одна карточка = один заказ
    if SALE_RE.search(text) and not NOT_SALE_RE.search(text):
        c = COUNT_RE.search(text)
        qty = int(c.group(1) or c.group(2)) if c else 1
        if qty > MAX_QTY or re.search(r"\d\s*(сом|смн|руб|\$|tjs|usd)", text, re.I):
            qty = 1  # «продала 500 сомони» — это цена, а не 500 заказов
        n = NUM_RE.search(text)
        return ("sale", max(qty, 1), int(n.group(1)) if n else None)
    return None


def gemini(system, text, schema=None):
    """Один запрос к Gemini. None — нет ключа или ошибка (тогда работает скрипт)."""
    key = get_setting("gemini_key")
    if not key:
        return None
    cfg = {"responseMimeType": "application/json", "responseSchema": schema} if schema else {}
    body = {"systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"parts": [{"text": text[:1500]}]}], "generationConfig": cfg}
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{AI_MODEL}:generateContent",
        data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "x-goog-api-key": key})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())["candidates"][0]["content"]["parts"][0]["text"]
    except Exception as e:  # лимит/ошибка ИИ — бот продолжает работать на скрипте
        print("AI error:", type(e).__name__)
        return None


def parse_ai(text):
    """Только если правила не сработали и есть ключ. Иначе None."""
    if not get_setting("gemini_key") or len(text) < 4 or not re.search(r"\d|клиент|забрал|взял|купил", text, re.I):
        return None  # дешёвый фильтр: не слать в ИИ каждое "привет"
    out = gemini("Сообщение из рабочего чата продавцов. Это отчёт о совершённой продаже/заказе? "
                 "qty — сколько заказов (по умолчанию 1).", text,
                 {"type": "OBJECT", "required": ["is_sale", "qty"],
                  "properties": {"is_sale": {"type": "BOOLEAN"}, "qty": {"type": "INTEGER"}}})
    try:
        data = json.loads(out) if out else None
    except ValueError:
        return None
    if data and data.get("is_sale"):
        n = NUM_RE.search(text)
        return ("sale", max(int(data.get("qty") or 1), 1), int(n.group(1)) if n else None)
    return None


def build_report(chat_id, month_start_dt=None):
    """Отчёт за месяц. По умолчанию — текущий; month_start_dt — начало другого (прошлого) месяца."""
    start_dt = month_start_dt or now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end_dt = (start_dt + timedelta(days=32)).replace(day=1)
    mk = month_key(start_dt)
    m = int(mk[5:])
    month_start, month_end = start_dt.isoformat(), end_dt.isoformat()
    week_start = (min(now(), end_dt) - timedelta(days=7)).isoformat()

    users = {}
    for uid, name, plan in db.execute(
            "SELECT user_id, name, plan FROM plans WHERE chat_id=? AND month=?", (chat_id, mk)):
        users[uid] = {"name": name, "plan": plan, "month": 0, "week": 0}
    for uid, name, month_qty, week_qty in db.execute(
            "SELECT user_id, name, SUM(qty), SUM(CASE WHEN ts>=? THEN qty ELSE 0 END) "
            "FROM sales WHERE chat_id=? AND ts>=? AND ts<? GROUP BY user_id",
            (week_start, chat_id, month_start, month_end)):
        u = users.setdefault(uid, {"name": name, "plan": None})
        u.update(month=month_qty, week=week_qty)

    total_plan = sum(u["plan"] or 0 for u in users.values())
    total = sum(u["month"] for u in users.values())
    week_total = sum(u["week"] for u in users.values())
    last = db.execute("SELECT MAX(num) FROM sales WHERE chat_id=?", (chat_id,)).fetchone()[0]

    lines = [f"План на {MONTHS[m - 1]} {total_plan} заказов" if total_plan
             else f"План на {MONTHS[m - 1]} не задан (напишите «план 75»)", ""]
    ranked = sorted(users.values(), key=lambda u: -u["month"])
    for i, u in enumerate(ranked, 1):
        plan = f" из {u['plan']}" if u["plan"] else ""
        lines.append(f"{i}. {u['name']} - {u['month']}{plan} заказ (за неделю +{u['week']})")
    if not ranked:
        lines.append("Продаж пока нет")
    lines += ["", f"Общая - {total} заказов (за неделю +{week_total})", ""]
    status = ""
    if total_plan:
        status = " - ВЫПОЛНЕН" if total >= total_plan else f" - осталось {total_plan - total}"
    lines.append(f"Счет остановился на #{last}{status}" if last else f"Итог{status or ': —'}")
    return "\n".join(lines)


async def on_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    text = msg.text or msg.caption or ""
    chat_id, u = update.effective_chat.id, update.effective_user
    db.execute("INSERT OR IGNORE INTO chats VALUES (?)", (chat_id,))
    db.commit()

    if text == BTN_SALE:
        db.execute("INSERT INTO sales VALUES (?,?,?,?,?,?,?)",
                   (chat_id, u.id, u.first_name, 1, None, now().isoformat(), msg.message_id))
        db.commit()
        return await msg.set_reaction("👍")
    if text == BTN_REPORT:
        return await msg.reply_text(build_report(chat_id))
    if text == BTN_UNDO:
        return await cmd_undo(update, ctx)

    me = ctx.bot.username
    replied_to_bot = msg.reply_to_message and msg.reply_to_message.from_user.id == ctx.bot.id
    if f"@{me}" in text or replied_to_bot:
        report = build_report(chat_id)
        answer = gemini("Ты помощник группы продавцов. Отвечай коротко по-русски, только по данным отчёта. "
                        "Если данных нет — так и скажи.\n\nОтчёт:\n" + report,
                        text.replace(f"@{me}", "").strip())
        return await msg.reply_text(answer or report)

    result = parse_rules(text) or parse_ai(text)
    if not result:
        return
    if result[0] == "plan":
        db.execute("INSERT OR REPLACE INTO plans VALUES (?,?,?,?,?)",
                   (chat_id, u.id, u.first_name, month_key(), result[1]))
        db.commit()
        return await msg.reply_text(f"✅ {u.first_name}, план на месяц: {result[1]}")

    _, qty, num = result
    if num and db.execute("SELECT 1 FROM sales WHERE chat_id=? AND num=?", (chat_id, num)).fetchone():
        return await msg.reply_text(f"⚠️ #{num} уже засчитан")
    db.execute("INSERT INTO sales VALUES (?,?,?,?,?,?,?)",
               (chat_id, u.id, u.first_name, qty, num, now().isoformat(), msg.message_id))
    db.commit()
    await msg.set_reaction("👍")


async def cmd_report(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(build_report(update.effective_chat.id))


async def cmd_undo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id, uid = update.effective_chat.id, update.effective_user.id
    row = db.execute("SELECT rowid, qty FROM sales WHERE chat_id=? AND user_id=? ORDER BY rowid DESC LIMIT 1",
                     (chat_id, uid)).fetchone()
    if not row:
        return await update.message.reply_text("Нечего отменять")
    db.execute("DELETE FROM sales WHERE rowid=?", (row[0],))
    db.commit()
    await update.message.reply_text(f"Отменена последняя продажа ({row[1]} шт.)")


async def cmd_setkey(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Только в личке с ботом и только владелица (OWNER_USERNAME)."""
    if update.effective_chat.type != "private":
        await update.message.delete()
        return await ctx.bot.send_message(update.effective_chat.id, "Ключ вводите только в личке с ботом!")
    if not is_owner(update.effective_user):
        return await update.message.reply_text("Ключ может ввести только владелец бота")
    if not ctx.args:
        return await update.message.reply_text("Пример: /setkey AIza...\nОтключить ИИ: /setkey off")
    if ctx.args[0] == "off":
        db.execute("DELETE FROM settings WHERE key='gemini_key'")
        db.commit()
        return await update.message.reply_text("ИИ выключен, работают только правила")
    db.execute("INSERT OR REPLACE INTO settings VALUES ('gemini_key', ?)", (ctx.args[0],))
    db.commit()
    await update.message.delete()  # не держим ключ в переписке
    await ctx.bot.send_message(update.effective_chat.id, "🔑 Ключ сохранён, ИИ включён (сообщение с ключом удалено)")


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if (update.effective_chat.type == "private" and OWNER_USERNAME
            and (u.username or "").lower() == OWNER_USERNAME):
        db.execute("INSERT OR REPLACE INTO settings VALUES ('owner_id', ?)", (str(u.id),))
        db.commit()
        await update.message.reply_text("👋 Нуш, запомнила вас: сюда буду присылать копию базы каждую неделю.")
    ai = "включён" if get_setting("gemini_key") else "выключен"
    await update.message.reply_text(
        "Пишите в группу как обычно:\n"
        "• «план 75» — ваш план на месяц\n"
        "• «продала», «продано 3», «#78 продала платье» — засчитаю продажу 👍\n\n"
        "Отметьте меня @ с вопросом — отвечу (с ИИ — своими словами, без — пришлю отчёт).\n\n"
        "/knopki — кнопки «➕ Продажа», «📊 Отчёт», «↩️ Отмена» над полем ввода\n"
        "/otchet — отчёт сейчас\n/otmena — отменить свою последнюю продажу\n"
        f"/setkey — ключ ИИ (в личке, только Нуш). ИИ сейчас {ai}.\n\n"
        "Отчёт приходит сам раз в неделю.")


BUTTONS = InlineKeyboardMarkup([
    [InlineKeyboardButton("➕ Продажа", callback_data="sale"),
     InlineKeyboardButton("📊 Отчёт", callback_data="report")],
    [InlineKeyboardButton("↩️ Отменить мою последнюю", callback_data="undo")],
])


BTN_SALE, BTN_REPORT, BTN_UNDO = "➕ Продажа", "📊 Отчёт", "↩️ Отмена"
KEYBOARD = ReplyKeyboardMarkup([[KeyboardButton(BTN_SALE), KeyboardButton(BTN_REPORT), KeyboardButton(BTN_UNDO)]],
                               resize_keyboard=True, is_persistent=True)


async def cmd_buttons(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⌨️ Кнопки включены — они теперь всегда над полем ввода.",
                                    reply_markup=KEYBOARD)
    m = await update.message.reply_text("Быстрые кнопки 👇 Продажа засчитывается тому, кто нажал.",
                                        reply_markup=BUTTONS)
    try:
        await m.pin(disable_notification=True)
    except Exception:
        pass  # нет права закреплять — кнопки всё равно работают


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q, u, chat_id = update.callback_query, update.effective_user, update.effective_chat.id
    if q.data == "sale":
        db.execute("INSERT INTO sales VALUES (?,?,?,?,?,?,?)",
                   (chat_id, u.id, u.first_name, 1, None, now().isoformat(), None))
        db.commit()
        mine = db.execute("SELECT COALESCE(SUM(qty),0) FROM sales WHERE chat_id=? AND user_id=? AND ts>=?",
                          (chat_id, u.id, now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                           .isoformat())).fetchone()[0]
        await q.answer(f"✅ {u.first_name}, +1! За месяц: {mine}")
    elif q.data == "undo":
        row = db.execute("SELECT rowid FROM sales WHERE chat_id=? AND user_id=? ORDER BY rowid DESC LIMIT 1",
                         (chat_id, u.id)).fetchone()
        if row:
            db.execute("DELETE FROM sales WHERE rowid=?", row)
            db.commit()
        await q.answer("↩️ Отменено" if row else "Нечего отменять")
    else:
        await q.answer()
        await ctx.bot.send_message(chat_id, build_report(chat_id))


async def set_menu(app):
    await app.bot.set_my_commands([
        BotCommand("knopki", "кнопки: продажа, отчёт, отмена"),
        BotCommand("otchet", "отчёт за месяц"),
        BotCommand("otmena", "отменить мою последнюю продажу"),
        BotCommand("backup", "копия базы Нуш (только владельцы)"),
        BotCommand("help", "как пользоваться"),
    ])


async def weekly(ctx: ContextTypes.DEFAULT_TYPE):
    for (chat_id,) in db.execute("SELECT chat_id FROM chats").fetchall():
        try:
            await ctx.bot.send_message(chat_id, "📊 Итоги недели\n\n" + build_report(chat_id))
            await send_backup(ctx.bot, chat_id)
        except Exception as e:
            print("send error", chat_id, type(e).__name__)


async def month_end(ctx: ContextTypes.DEFAULT_TYPE):
    """1-го числа: финальный итог прошлого месяца, чтобы цифры не потерялись при обнулении."""
    if now().day != 1:
        return
    prev = (now().replace(day=1) - timedelta(days=1)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    for (chat_id,) in db.execute("SELECT chat_id FROM chats").fetchall():
        try:
            await ctx.bot.send_message(chat_id, "🏁 Итог месяца\n\n" + build_report(chat_id, prev))
        except Exception as e:
            print("send error", chat_id, type(e).__name__)


async def send_backup(bot, chat_id):
    """Копия базы владельцу группы в личку (там же ключ ИИ — в группу не шлём).
    Работает, если владелец хоть раз написал боту /start в личке."""
    owner = get_setting("owner_id")
    if not owner:
        raise RuntimeError("owner has not sent /start")
    db.commit()
    with open(DB, "rb") as f:
        await bot.send_document(owner, f, filename=f"orders_{month_key()}.db",
                                caption="💾 Копия базы. Если бот переедет на другой хостинг — положите этот "
                                        "файл рядом с bot.py под именем orders.db, и все продажи вернутся.")


async def cmd_backup(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user):
        return await update.message.reply_text("Копию базы может запросить только владелец бота")
    try:
        await send_backup(ctx.bot, update.effective_chat.id)
        await update.message.reply_text("💾 Копия базы отправлена Нуш в личку")
    except Exception:
        await update.message.reply_text("Не смог отправить. Нуш, напишите мне /start в личку.")


def main():
    asyncio.set_event_loop(asyncio.new_event_loop())  # Python 3.14+ сам loop не создаёт
    app = Application.builder().token(TOKEN).post_init(set_menu).build()
    app.add_handler(TypeHandler(Update, guard), group=-1)
    app.add_handler(CommandHandler(["start", "help"], cmd_help))
    app.add_handler(CommandHandler(["otchet", "report"], cmd_report))
    app.add_handler(CommandHandler("otmena", cmd_undo))
    app.add_handler(CommandHandler("setkey", cmd_setkey))
    app.add_handler(CommandHandler("backup", cmd_backup))
    app.add_handler(CommandHandler("knopki", cmd_buttons))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler((filters.TEXT | filters.CAPTION) & ~filters.COMMAND & filters.ChatType.GROUPS,
                                   on_message))
    app.job_queue.run_daily(weekly, time(REPORT_HOUR, 0, tzinfo=TZ), days=(REPORT_DAY,))
    app.job_queue.run_daily(month_end, time(REPORT_HOUR, 5, tzinfo=TZ))
    app.run_polling()


if __name__ == "__main__":
    main()
