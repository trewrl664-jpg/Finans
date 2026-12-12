import os, io, re, csv, json, time, asyncio, base64, shutil, hashlib, calendar, tempfile, sqlite3, secrets, logging
from datetime import datetime, timedelta

import httpx
try:  # диаграммы необязательны: без matplotlib отчёт придёт текстом
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
except ImportError:
    plt = None
from telegram import Update, InlineKeyboardButton as B, InlineKeyboardMarkup as M, ReplyKeyboardMarkup
from telegram.ext import (Application, CommandHandler, MessageHandler,
                          CallbackQueryHandler, ContextTypes, filters)

logging.basicConfig(level=logging.INFO)
TOKEN = os.getenv("BOT_TOKEN")
DB = os.getenv("DB_PATH", "budget.db")
os.environ["TZ"] = os.getenv("BOT_TZ", "MSK-3")  # часовой пояс бота (по умолчанию Москва)
if hasattr(time, "tzset"):
    time.tzset()

EXP = ["Еда", "Транспорт", "Дом", "Коммуналка", "Здоровье", "Одежда", "Развлечения", "Связь", "Другое"]
INC = ["Зарплата", "Подработка", "Подарок", "Другое"]
KEYWORDS = {
    "Еда": ["еда", "кофе", "продукты", "магазин", "обед", "ужин", "кафе", "пятерочка", "магнит"],
    "Транспорт": ["такси", "бензин", "метро", "автобус", "проезд"],
    "Коммуналка": ["коммуналка", "коммунальные", "жкх", "квитанция", "электричество", "свет", "вода",
                  "газ", "отопление", "водоснабжение", "домофон", "капремонт", "мусор"],
    "Дом": ["аренда", "квартира", "интернет", "ремонт"],
    "Здоровье": ["аптека", "врач", "лекарства"],
    "Одежда": ["одежда", "обувь"],
    "Развлечения": ["кино", "игры", "подписка", "отдых"],
    "Связь": ["телефон", "связь", "мобильный"],
    "Зарплата": ["зарплата", "зп", "аванс"],
    "Подработка": ["подработка", "заказ"],
    "Подарок": ["подарок"],
}
# Категории банковской выписки -> наши (по вхождению подстроки)
HINTS = [("супермаркет", "Еда"), ("ресторан", "Еда"), ("фастфуд", "Еда"), ("кафе", "Еда"), ("продукт", "Еда"),
         ("транспорт", "Транспорт"), ("такси", "Транспорт"), ("топливо", "Транспорт"), ("азс", "Транспорт"),
         ("аптек", "Здоровье"), ("медицин", "Здоровье"), ("здоров", "Здоровье"),
         ("одежд", "Одежда"), ("обув", "Одежда"), ("развлеч", "Развлечения"), ("кино", "Развлечения"),
         ("связь", "Связь"), ("мобильн", "Связь"), ("жкх", "Коммуналка"), ("коммунал", "Коммуналка"),
         ("ремонт", "Дом")]
MENU = ReplyKeyboardMarkup(
    [["➖ Расход", "➕ Доход"], ["📊 Отчёт", "📋 История"], ["🏦 Счета", "💡 Свободно"], ["🧾 Обязательные"],
     ["🎯 Цели", "⚠️ Лимиты"], ["🔒 Режим", "👨‍👩‍👧 Семья"]],
    resize_keyboard=True)
MENU_BUTTONS = {"🧾 Обязательные", "➖ Расход", "➕ Доход", "📊 Отчёт", "📋 История", "🏦 Счета", "💡 Свободно",
                "🎯 Цели", "⚠️ Лимиты", "🔒 Режим", "👨‍👩‍👧 Семья"}
VIS = "(scope='shared' OR user_id=?)"  # личные операции видны только автору


# ---------- БД ----------
def q(sql, args=(), one=False, commit=False):
    con = sqlite3.connect(DB)
    try:
        rows = con.execute(sql, args).fetchall()
        if commit:
            con.commit()
    finally:
        con.close()
    return (rows[0] if rows else None) if one else rows


def q_insert(sql, args=()):
    con = sqlite3.connect(DB)
    try:
        cur = con.execute(sql, args)
        con.commit()
        return cur.lastrowid
    finally:
        con.close()


def init_db():
    for s in [
        "CREATE TABLE IF NOT EXISTS families(id INTEGER PRIMARY KEY, code TEXT UNIQUE)",
        "CREATE TABLE IF NOT EXISTS users(user_id INTEGER PRIMARY KEY, family_id INTEGER)",
        "CREATE TABLE IF NOT EXISTS tx(id INTEGER PRIMARY KEY, family_id INTEGER, user_id INTEGER,"
        " type TEXT, amount REAL, category TEXT, note TEXT, ts TEXT)",
        "CREATE TABLE IF NOT EXISTS goals(id INTEGER PRIMARY KEY, family_id INTEGER,"
        " name TEXT, target REAL, saved REAL DEFAULT 0)",
        "CREATE TABLE IF NOT EXISTS limits(family_id INTEGER, category TEXT, amount REAL,"
        " PRIMARY KEY(family_id, category))",
        "CREATE TABLE IF NOT EXISTS accounts(id INTEGER PRIMARY KEY, family_id INTEGER, name TEXT,"
        " kind TEXT, opening REAL DEFAULT 0)",
        "CREATE TABLE IF NOT EXISTS transfers(id INTEGER PRIMARY KEY, family_id INTEGER, from_acc INTEGER,"
        " to_acc INTEGER, amount REAL, ts TEXT)",
        "CREATE TABLE IF NOT EXISTS regular(id INTEGER PRIMARY KEY, family_id INTEGER, user_id INTEGER,"
        " name TEXT, amount REAL, day INTEGER, category TEXT, account_id INTEGER, last_month TEXT)",
        "CREATE TABLE IF NOT EXISTS bills(id INTEGER PRIMARY KEY, family_id INTEGER, user_id INTEGER,"
        " name TEXT, amount REAL, category TEXT, ym TEXT)",
    ]:
        q(s, commit=True)
    for s in [  # миграции для баз старых версий
        "ALTER TABLE tx ADD COLUMN account_id INTEGER",
        "ALTER TABLE tx ADD COLUMN scope TEXT DEFAULT 'shared'",
        "ALTER TABLE tx ADD COLUMN ext_id TEXT",
        "ALTER TABLE tx ADD COLUMN bill_id INTEGER",
        "ALTER TABLE users ADD COLUMN account_id INTEGER",
        "ALTER TABLE users ADD COLUMN personal INTEGER DEFAULT 0",
        "ALTER TABLE families ADD COLUMN save_pct INTEGER DEFAULT 20",
        "ALTER TABLE transfers ADD COLUMN tx_id INTEGER",
    ]:
        try:
            q(s, commit=True)
        except sqlite3.OperationalError:
            pass  # колонка уже есть
    for s_ in ["CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)",
               "CREATE TABLE IF NOT EXISTS goal_log(id INTEGER PRIMARY KEY, goal_id INTEGER, amount REAL, ts TEXT)"]:
        q(s_, commit=True)
    for s_ in ["ALTER TABLE users ADD COLUMN name TEXT", "ALTER TABLE users ADD COLUMN remind_hour INTEGER DEFAULT 21"]:
        try:
            q(s_, commit=True)
        except sqlite3.OperationalError:
            pass
    q("UPDATE transfers SET tx_id=NULL WHERE tx_id IS NOT NULL AND (tx_id NOT IN (SELECT id FROM tx)"
      " OR ts < (SELECT ts FROM tx WHERE tx.id=transfers.tx_id))", commit=True)


def family_of(uid):
    r = q("SELECT family_id FROM users WHERE user_id=?", (uid,), one=True)
    if r:
        return r[0]
    code = secrets.token_hex(3).upper()
    q("INSERT INTO families(code) VALUES(?)", (code,), commit=True)
    fid = q("SELECT id FROM families WHERE code=?", (code,), one=True)[0]
    q("INSERT INTO users(user_id,family_id) VALUES(?,?)", (uid, fid), commit=True)
    return fid


def month_start():
    return datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()


def spent_month(fid, cat):  # только общие расходы: личные не влияют на лимиты семьи
    return q("SELECT COALESCE(SUM(amount),0) FROM tx WHERE family_id=? AND type='e' AND category=? "
             "AND scope='shared' AND ts>=?", (fid, cat, month_start()), one=True)[0]


def fmt(x):
    return f"{x:,.0f}".replace(",", " ") + " ₽"


# ---------- Нейросети: Gemma (Google) + Groq, переключение при лимитах ----------
PROVIDERS = {
    "google": {"url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
               "key": os.getenv("GEMINI_API_KEY"), "system": False, "json_mode": False},
    "groq": {"url": "https://api.groq.com/openai/v1/chat/completions",
             "key": os.getenv("GROQ_API_KEY"), "system": True, "json_mode": True},
}
# Порядок = приоритет. Меняется переменной AI_MODELS (провайдер:модель через запятую).
AI_MODELS = [m.strip() for m in os.getenv(
    "AI_MODELS",
    "groq:openai/gpt-oss-120b,groq:openai/gpt-oss-20b,groq:qwen/qwen3.8-27b"
).split(",") if ":" in m]
_cooldown = {}  # "провайдер:модель" -> unix-время, до которого модель пропускаем

SYSTEM_PROMPT = (
    "Ты помощник по учёту семейных финансов. Из сообщения пользователя извлеки все денежные операции. "
    "Ответь строго JSON без пояснений и без markdown: "
    '{"operations":[{"type":"e","amount":250,"category":"Еда","note":"кофе"}]}. '
    "type: \"e\" — расход, \"i\" — доход. amount — положительное число в рублях "
    "(«2к» = 2000, «1.5 тыс» = 1500). note — короткое описание. "
    "Категории расходов: " + ", ".join(EXP) + ". Категории доходов: " + ", ".join(INC) + ". "
    "Выбирай наиболее подходящую категорию, если не подходит ни одна — «Другое». "
    "Обязательные платежи (коммуналка, аренда, кредит, интернет и т.п.) с общей суммой и оплаченной частью — "
    "это НЕ обычные расходы: не добавляй их в operations, а верни в массиве bills. Формат элемента: "
    '{"name":"Коммуналка","total":8000,"paid":4700,"category":"Коммуналка","mode":"set"}. '
    "name — короткое название в именительном падеже. total — полная сумма платежа (null, если не названа). "
    "paid — число из фразы (null, если не названо). mode: "
    "\"set\" — paid это всего оплачено; \"add\" — paid это новая доплата; "
    "\"left\" — paid это сколько ещё осталось заплатить; \"full\" — платёж оплачен полностью (paid = null). "
    "Если только меняется общая сумма — total заполни, paid = null, mode \"set\". "
    "Примеры: «8000 коммуналка, оплачено 4700» -> total 8000, paid 4700, set. "
    "«коммуналка 8000, внёс 4700» и «оплатил 4700 из 8000 за коммуналку» -> то же. "
    "«аренда 30000, ещё не платил» -> total 30000, paid 0, set. "
    "«доплатил за коммуналку 1000» и «ещё внёс 1000 по коммуналке» -> paid 1000, add. "
    "«за свет отдал 3к из 5к» -> total 5000, paid 3000, set. "
    "«8000 коммуналка, осталось 3300» и «осталось заплатить 3300 по коммуналке» -> paid 3300, left. "
    "«закрыл коммуналку» и «коммуналка оплачена полностью» -> full. "
    "«коммуналка теперь 9000» и «поменяй сумму коммуналки на 9000» -> total 9000, paid null, set. "
    "Если денежных операций и платежей нет, верни {\"operations\":[],\"bills\":[]}."
)


def clean_ops(data):
    ops = []
    for o in data.get("operations", []):
        try:
            typ = o["type"] if o["type"] in ("e", "i") else "e"
            amount = float(o["amount"])
            if amount <= 0:
                continue
            cats = INC if typ == "i" else EXP
            cat = o.get("category") if o.get("category") in cats else "Другое"
            ops.append({"type": typ, "amount": amount, "category": cat,
                        "note": str(o.get("note", ""))[:60]})
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return ops


def extract_json(content):
    m = re.search(r"\{.*\}", content, re.S)
    return json.loads(m.group()) if m else None


async def ai_call(system_prompt, text, max_tokens=800):
    """JSON-ответ нейросети (dict) или None, если все модели недоступны."""
    text = scrub_pii(text)
    async with httpx.AsyncClient(timeout=25) as cli:
        for spec in AI_MODELS:
            prov_name, model = spec.split(":", 1)
            prov = PROVIDERS.get(prov_name)
            if not prov or not prov["key"] or _cooldown.get(spec, 0) > time.time():
                continue
            if prov["system"]:
                messages = [{"role": "system", "content": system_prompt},
                            {"role": "user", "content": text}]
            else:  # Gemma не принимает system-роль -> инструкция в пользовательском сообщении
                messages = [{"role": "user",
                             "content": system_prompt + "\n\nСообщение пользователя: " + text}]
            body = {"model": model, "messages": messages, "temperature": 0, "max_tokens": max_tokens}
            if prov["json_mode"]:
                body["response_format"] = {"type": "json_object"}
            try:
                r = await cli.post(prov["url"], headers={"Authorization": f"Bearer {prov['key']}"}, json=body)
            except httpx.HTTPError as e:
                logging.warning("%s: сеть: %s", spec, e)
                _cooldown[spec] = time.time() + 30
                continue
            if r.status_code == 429:  # лимит исчерпан -> следующая модель
                try:
                    wait = min(float(r.headers.get("retry-after", 300)), 6 * 3600)
                except ValueError:
                    wait = 300
                _cooldown[spec] = time.time() + wait
                logging.warning("%s: лимит, пауза %.0f с", spec, wait)
                continue
            if r.status_code != 200:
                logging.warning("%s: HTTP %s %s", spec, r.status_code, r.text[:200])
                _cooldown[spec] = time.time() + 300
                continue
            try:
                data = extract_json(r.json()["choices"][0]["message"]["content"])
                if data is None:
                    raise ValueError("нет JSON")
                logging.info("Разобрано моделью %s", spec)
                return data
            except (KeyError, IndexError, ValueError, TypeError):
                logging.warning("%s: некорректный ответ", spec)
                continue
    return None


def clean_bills(data):
    out = []
    raw = data.get("bills")
    for b in raw if isinstance(raw, list) else []:
        try:
            name = str(b.get("name") or "").strip()[:40]
            total = b.get("total")
            total = float(total) if total not in (None, "") else None
            paid = b.get("paid")
            paid = float(paid) if paid not in (None, "") else None
            mode = b.get("mode") if b.get("mode") in ("set", "add", "left", "full") else "set"
            if not name or (mode != "full" and total is None and paid is None) \
                    or (mode in ("add", "left") and paid is None):
                continue
            if (total is not None and total <= 0) or (paid is not None and paid < 0):
                continue
            cat = b.get("category") if b.get("category") in EXP else (keyword_category(name, EXP) or "Другое")
            out.append({"name": name, "total": total, "paid": paid, "category": cat,
                        "mode": mode})
        except (TypeError, ValueError, AttributeError):
            continue
    return out


async def ai_parse(text):
    """(операции, платежи); ([], []) — ничего нет; None — все модели недоступны (нужен запасной разбор)."""
    data = await ai_call(SYSTEM_PROMPT, text)
    return None if data is None else (clean_ops(data), clean_bills(data))


# ---------- Операции ----------
async def add_tx(update, ctx, typ, amount, cat, note=""):
    uid = update.effective_user.id
    fid = family_of(uid)
    aid = active_account(uid, fid)
    scope = "personal" if is_personal(uid) else "shared"
    tid = q_insert("INSERT INTO tx(family_id,user_id,type,amount,category,note,ts,account_id,scope)"
                   " VALUES(?,?,?,?,?,?,?,?,?)",
                   (fid, uid, typ, amount, cat, note, datetime.now().isoformat(), aid, scope))
    sign = "➕" if typ == "i" else "➖"
    sent = await update.message.reply_text(
        ("🔒 " if scope == "personal" else "") + f"{sign} {fmt(amount)} · {cat}"
        + (f" ({note})" if note else "") + f"\n🏦 {account_name(aid)}",
        reply_markup=M([[B("✏️ Изменить", callback_data=f"t:{tid}"), B("↩️ Отменить", callback_data=f"tu:{tid}")]]))
    if typ == "e" and scope == "shared":
        await check_limit(ctx, fid, cat, amount)
    if typ == "i" and cat == "Зарплата":
        pct = family_pct(fid)
        mid = getattr(sent, "message_id", 0)  # подтверждение удалим после ответа на вопрос
        if pct > 0:
            await update.message.reply_text(
                f"💰 С зарплаты {fmt(amount)} нужно отложить {pct}%: {fmt(round(amount * pct / 100, 2))}\n"
                "Отложить в накопления?",
                reply_markup=M([[B("✅ Откладывать", callback_data=f"sv:y:{tid}:{mid}"),
                                 B("❌ Нет", callback_data=f"sv:n:{tid}:{mid}")]]))


async def check_limit(ctx, fid, cat, amount):
    r = q("SELECT amount FROM limits WHERE family_id=? AND category=?", (fid, cat), one=True)
    if not r:
        return
    limit, now = r[0], spent_month(fid, cat)
    before = now - amount
    msg = None
    if before < limit <= now:
        msg = f"🚨 Лимит «{cat}» превышен: {fmt(now)} из {fmt(limit)}"
    elif before < 0.8 * limit <= now:
        msg = f"⚠️ «{cat}»: потрачено {now / limit:.0%} лимита ({fmt(now)} из {fmt(limit)})"
    if msg:
        for (u,) in q("SELECT user_id FROM users WHERE family_id=?", (fid,)):
            try:
                await ctx.bot.send_message(u, msg)
            except Exception:
                pass


def parse_quick(text):
    """«кофе 250» -> расход, «+зарплата 50000» -> доход."""
    m = re.search(r"(\d+(?:[.,]\d+)?)", text)
    if not m:
        return None
    amount = float(m.group(1).replace(",", "."))
    rest = (text[:m.start()] + text[m.end():]).strip()
    typ = "i" if rest.startswith("+") else "e"
    note = rest.lstrip("+-").strip()
    cats = INC if typ == "i" else EXP
    cat = "Другое"
    low = note.lower()
    for c, words in KEYWORDS.items():
        if c in cats and any(w in low for w in words):
            cat = c
            break
    return typ, amount, cat, note


def parse_amount(text):
    m = re.search(r"\d+(?:[.,]\d+)?", text)
    return float(m.group().replace(",", ".")) if m else None


# ---------- Команды ----------
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    fid = family_of(update.effective_user.id)
    touch_user(update)
    code = q("SELECT code FROM families WHERE id=?", (fid,), one=True)[0]
    await update.message.reply_text(
        "Привет! Я веду семейный бюджет.\n\n"
        "Быстрый ввод: «кофе 250» (расход) или «+зарплата 50000» (доход).\n"
        "Или используйте кнопки ниже.\n\n"
        "🏦 Счета и переводы · 💡 Свободно на день · 🔒 Режим (личные операции)\n"
        "📥 Отправьте файл выписки (CSV, XLSX, PDF) или скриншот операций, и я добавлю их.\n"
        "🔁 Регулярные платежи: /regular · 🔎 Поиск: /find · 📅 Итоги: /summary\n"
        "🧾 Обязательные платежи: «8000 коммуналка, оплачено 4700», потом «доплатил за коммуналку 1000». Все фразы: /phrases\n"
        "❓ Вопросы по данным: /ask сколько ушло на такси за осень?\n"
        "📥 Экспорт: /export · 🕘 Напоминание: /reminder\n\n"
        f"Код семьи: {code}\nПусть близкие напишут боту: /join {code}",
        reply_markup=MENU)


PHRASES = (
    "🧾 Обязательные платежи\n\n"
    "Создать с частичной оплатой:\n"
    "• 8000 коммуналка, оплачено 4700\n"
    "• коммуналка 8000, внёс 4700\n"
    "• оплатил 4700 из 8000 за коммуналку\n"
    "• за свет отдал 3к из 5к\n"
    "• 8000 коммуналка, осталось 3300\n"
    "• аренда 30000, ещё не платил\n\n"
    "Доплатить:\n"
    "• доплатил за коммуналку 1000\n"
    "• ещё внёс 1000 по коммуналке\n\n"
    "Закрыть и исправить:\n"
    "• закрыл коммуналку\n"
    "• коммуналка оплачена полностью\n"
    "• коммуналка теперь 9000\n"
    "• оплачено 3000 из 8500 коммуналка\n"
    "• осталось заплатить 2000 по коммуналке\n\n"
    "Несколько сразу: каждый платёж с новой строки или через «;».\n"
    "Суммы можно писать «3к» и «1.5 тыс».\n\n"
    "💸 Обычные траты и доходы\n"
    "• кофе 250, такси 400 и продукты 1.5к\n"
    "• +зарплата 50000\n\n"
    "❓ Вопросы: сколько ушло на такси за осень?\n"
    "Список платежей: кнопка «🧾 Обязательные».")


async def phrases_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(PHRASES)


async def join(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        return await update.message.reply_text("Используйте: /join КОД")
    r = q("SELECT id FROM families WHERE code=?", (ctx.args[0].upper(),), one=True)
    if not r:
        return await update.message.reply_text("Код не найден")
    uid = update.effective_user.id
    q("INSERT INTO users(user_id,family_id) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET "
      "family_id=excluded.family_id, account_id=NULL", (uid, r[0]), commit=True)
    await update.message.reply_text("Вы в семье! Бюджет теперь общий.", reply_markup=MENU)


async def goal_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    # /goal Отпуск 150000
    m = re.match(r"(.+?)\s+(\d+(?:[.,]\d+)?)$", " ".join(ctx.args))
    if not m:
        return await update.message.reply_text("Используйте: /goal Название СУММА\nНапример: /goal Отпуск 150000")
    fid = family_of(update.effective_user.id)
    q("INSERT INTO goals(family_id,name,target) VALUES(?,?,?)",
      (fid, m.group(1), float(m.group(2).replace(",", "."))), commit=True)
    await update.message.reply_text(f"🎯 Цель «{m.group(1)}» создана", reply_markup=MENU)


async def limit_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    # /limit Еда 20000   |  /limit Еда 0 — удалить
    fid = family_of(update.effective_user.id)
    m = re.match(r"(.+?)\s+(\d+(?:[.,]\d+)?)$", " ".join(ctx.args))
    if not m:
        return await update.message.reply_text(
            "Используйте: /limit Категория СУММА\nНапример: /limit Еда 20000\n"
            "Сумма 0 удаляет лимит.\n\nКатегории: " + ", ".join(EXP))
    cat = next((c for c in EXP if c.lower() == m.group(1).lower()), None)
    if not cat:
        return await update.message.reply_text("Нет такой категории. Доступны: " + ", ".join(EXP))
    amount = float(m.group(2).replace(",", "."))
    if amount == 0:
        q("DELETE FROM limits WHERE family_id=? AND category=?", (fid, cat), commit=True)
        return await update.message.reply_text(f"Лимит «{cat}» удалён")
    q("INSERT OR REPLACE INTO limits VALUES(?,?,?)", (fid, cat, amount), commit=True)
    await update.message.reply_text(f"⚠️ Лимит «{cat}»: {fmt(amount)} в месяц")


# ---------- Экраны ----------
async def show_limits(update):
    fid = family_of(update.effective_user.id)
    rows = q("SELECT category, amount FROM limits WHERE family_id=?", (fid,))
    if not rows:
        return await update.message.reply_text("Лимитов нет. Задайте: /limit Еда 20000")
    lines = []
    for cat, lim in rows:
        s = spent_month(fid, cat)
        lines.append(f"{'🚨' if s >= lim else '✅'} {cat}: {fmt(s)} / {fmt(lim)} ({s / lim:.0%})")
    await update.message.reply_text("Лимиты за месяц:\n" + "\n".join(lines))


async def show_goals(msg, uid, edit=False):
    fid = family_of(uid)
    rows = q("SELECT id,name,target,saved FROM goals WHERE family_id=?", (fid,))
    if not rows:
        text, kb = "Целей нет. Создайте: /goal Отпуск 150000", None
    else:
        lines, kbl = [], []
        for gid, name, target, saved in rows:
            p = min(saved / target, 1) if target else 0
            bar = "█" * int(p * 10) + "░" * (10 - int(p * 10))
            fc = goal_forecast(gid, target, saved)
            lines.append(f"🎯 {name}\n{bar} {p:.0%}\n{fmt(saved)} из {fmt(target)}" + (f"\n📈 {fc}" if fc else ""))
            kbl.append([B(f"➕ В «{name}»", callback_data=f"g:{gid}"), B("✏️", callback_data=f"ge:{gid}")])
        text, kb = "\n\n".join(lines), M(kbl)
    if edit:
        await msg.edit_text(text, reply_markup=kb)
    else:
        await msg.reply_text(text, reply_markup=kb)


async def show_family(update):
    fid = family_of(update.effective_user.id)
    code = q("SELECT code FROM families WHERE id=?", (fid,), one=True)[0]
    n = q("SELECT COUNT(*) FROM users WHERE family_id=?", (fid,), one=True)[0]
    await update.message.reply_text(f"Участников: {n}\nКод семьи: {code}\nПриглашение: /join {code}")


async def report(update, ctx, days, label):
    uid = update.effective_user.id
    fid = family_of(uid)
    apply_regular(fid)
    since = (datetime.now() - timedelta(days=days)).isoformat() if days else "0"
    base = "FROM tx WHERE family_id=? AND ts>=? AND " + VIS
    args = (fid, since, uid)
    inc = q("SELECT COALESCE(SUM(amount),0) " + base + " AND type='i'", args, one=True)[0]
    exp = q("SELECT COALESCE(SUM(amount),0) " + base + " AND type='e'", args, one=True)[0]
    cats = q("SELECT category, SUM(amount) " + base + " AND type='e' GROUP BY category ORDER BY 2 DESC", args)
    saved = q("SELECT COALESCE(SUM(saved),0) FROM goals WHERE family_id=?", (fid,), one=True)[0]
    balance = sum(account_balance(a[0]) for a in accounts_of(fid))
    text = (f"📊 {label}\nДоходы: {fmt(inc)}\nРасходы: {fmt(exp)}\nИтого: {fmt(inc - exp)}\n"
            f"Баланс счетов: {fmt(balance)}\nНакоплено в целях: {fmt(saved)}\n\n"
            + "\n".join(f"{c}: {fmt(s)}" for c, s in cats))
    text += bills_block(fid) + person_block(fid, since)
    msg = update.callback_query.message
    if not cats:
        return await msg.reply_text(text + "\nРасходов за период нет")
    if plt is None:
        return await msg.reply_text(text)
    fig, ax = plt.subplots(figsize=(5, 5))
    ax.pie([s for _, s in cats], labels=[c for c, _ in cats], autopct="%1.0f%%")
    ax.set_title(f"Расходы: {label}")
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=110, bbox_inches="tight")
    plt.close(fig)
    buf.seek(0)
    await msg.reply_photo(buf, caption=text)


# ---------- Счета ----------
KIND_ICON = {"cash": "💵", "card": "💳", "savings": "🏦"}


async def send(msg, text, kb=None, edit=False):
    if edit:
        await msg.edit_text(text, reply_markup=kb)
    else:
        await msg.reply_text(text, reply_markup=kb)


def accounts_of(fid):
    sql = "SELECT id,name,kind,opening FROM accounts WHERE family_id=? ORDER BY id"
    rows = q(sql, (fid,))
    if not rows:
        for name, kind in (("Карта", "card"), ("Наличные", "cash")):
            q("INSERT INTO accounts(family_id,name,kind) VALUES(?,?,?)", (fid, name, kind), commit=True)
        rows = q(sql, (fid,))
    if q("SELECT 1 FROM tx WHERE family_id=? AND account_id IS NULL LIMIT 1", (fid,), one=True):
        q("UPDATE tx SET account_id=? WHERE family_id=? AND account_id IS NULL", (rows[0][0], fid), commit=True)
    return rows


def active_account(uid, fid):
    ids = [a[0] for a in accounts_of(fid)]
    r = q("SELECT account_id FROM users WHERE user_id=?", (uid,), one=True)
    if r and r[0] in ids:
        return r[0]
    q("UPDATE users SET account_id=? WHERE user_id=?", (ids[0], uid), commit=True)
    return ids[0]


def account_name(aid):
    r = q("SELECT name FROM accounts WHERE id=?", (aid,), one=True)
    return r[0] if r else "—"


def account_balance(aid):
    one = lambda sql: q(sql, (aid,), one=True)[0]
    return (one("SELECT COALESCE(opening,0) FROM accounts WHERE id=?")
            + one("SELECT COALESCE(SUM(amount),0) FROM tx WHERE account_id=? AND type='i'")
            - one("SELECT COALESCE(SUM(amount),0) FROM tx WHERE account_id=? AND type='e'")
            + one("SELECT COALESCE(SUM(amount),0) FROM transfers WHERE to_acc=?")
            - one("SELECT COALESCE(SUM(amount),0) FROM transfers WHERE from_acc=?"))


def is_personal(uid):
    r = q("SELECT personal FROM users WHERE user_id=?", (uid,), one=True)
    return bool(r and r[0])


def guess_kind(name):
    low = name.lower()
    if any(w in low for w in ("накоп", "вклад", "копил")):
        return "savings"
    if any(w in low for w in ("налич", "кошел")):
        return "cash"
    return "card"


async def show_accounts(msg, uid, edit=False):
    fid = family_of(uid)
    apply_regular(fid)
    active = active_account(uid, fid)
    lines, kb, total = [], [], 0
    for aid, name, kind, _ in accounts_of(fid):
        bal = account_balance(aid)
        total += bal
        lines.append(f"{KIND_ICON.get(kind, '💳')} {name}: {fmt(bal)}")
        kb.append([B(f"{'✅' if aid == active else '⚪'} {name}", callback_data=f"as:{aid}"),
                   B("✏️", callback_data=f"ae:{aid}")])
    kb.append([B("➕ Счёт", callback_data="an:0"), B("🔁 Перевод", callback_data="xf:0")])
    text = ("Счета:\n" + "\n".join(lines) + f"\n\nОбщий баланс: {fmt(total)}\n"
            f"Новые операции идут на счёт: {account_name(active)}\n(нажмите на счёт, чтобы выбрать другой)")
    await send(msg, text, M(kb), edit)


def account_card(aid, fid):
    r = q("SELECT name,kind FROM accounts WHERE id=? AND family_id=?", (aid, fid), one=True)
    if not r:
        return None
    text = f"{KIND_ICON.get(r[1], '💳')} {r[0]}\nБаланс: {fmt(account_balance(aid))}"
    kb = M([[B("💰 Задать остаток", callback_data=f"ab:{aid}"), B("✏️ Название", callback_data=f"ar:{aid}")],
            [B("🗑 Удалить", callback_data=f"ad:{aid}"), B("◀️ Счета", callback_data="al:0")]])
    return text, kb


# ---------- Регулярные платежи ----------
def apply_regular(fid):
    """Записывает наступившие регулярные платежи (без планировщика: при любом обращении к боту)."""
    rows = q("SELECT id,user_id,name,amount,day,category,account_id,last_month FROM regular WHERE family_id=?", (fid,))
    if not rows:
        return
    now = datetime.now()
    ym = now.strftime("%Y-%m")
    last_day = calendar.monthrange(now.year, now.month)[1]
    ids = [a[0] for a in accounts_of(fid)]
    for rid, uid, name, amount, day, cat, aid, last in rows:
        d = min(day, last_day)
        if last != ym and now.day >= d:
            ts = now.replace(day=d, hour=9, minute=0, second=0, microsecond=0).isoformat()
            q_insert("INSERT INTO tx(family_id,user_id,type,amount,category,note,ts,account_id,scope)"
                     " VALUES(?,?,?,?,?,?,?,?,?)",
                     (fid, uid, "e", amount, cat, name, ts, aid if aid in ids else ids[0], "shared"))
            q("UPDATE regular SET last_month=? WHERE id=?", (ym, rid), commit=True)


def keyword_category(text, cats):
    low = text.lower()
    for c, words in KEYWORDS.items():
        if c in cats and any(w in low for w in words):
            return c
    return None


def regular_totals(fid):
    """(всего в месяц, осталось заплатить в этом месяце, строки списка)"""
    ym = datetime.now().strftime("%Y-%m")
    rows = q("SELECT name,amount,day,last_month FROM regular WHERE family_id=? ORDER BY day", (fid,))
    total = sum(r[1] for r in rows)
    left = sum(r[1] for r in rows if r[3] != ym)
    lines = [f"{n} · {fmt(a)} · {d}-го " + ("✅ оплачено" if lm == ym else "⏳ ещё предстоит") for n, a, d, lm in rows]
    return total, left, lines


def regular_block(fid):
    total, left, lines = regular_totals(fid)
    if not lines:
        return ""
    return f"\n\n🔁 Обязательные траты: {fmt(total)} в месяц, осталось заплатить {fmt(left)}"


async def show_regular(msg, uid, edit=False):
    fid = family_of(uid)
    apply_regular(fid)
    rows = q("SELECT id,name,amount,day,category FROM regular WHERE family_id=? ORDER BY day", (fid,))
    if not rows:
        return await send(msg, "Регулярных платежей нет.\nДобавьте: /regular Название СУММА ДЕНЬ [Категория]\n"
                               "Например: /regular Аренда 30000 5 Дом", None, edit)
    text = "🔁 Регулярные платежи (записываются сами в нужный день):\n" + "\n".join(
        f"{n} · {fmt(a)} · {d}-го · {c}" for _, n, a, d, c in rows)
    kb = M([[B(f"🗑 {n}", callback_data=f"rd:{i}")] for i, n, _, _, _ in rows]
           + [[B("◀️ Обязательные", callback_data="bl:0")]])
    await send(msg, text, kb, edit)


async def regular_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    fid = family_of(uid)
    if not ctx.args:
        return await show_regular(update.message, uid)
    m = re.match(r"(.+?)\s+(\d+(?:[.,]\d+)?)\s+(\d{1,2})(?:\s+(.+))?$", " ".join(ctx.args))
    if not m or not 1 <= int(m.group(3)) <= 31:
        return await update.message.reply_text(
            "Используйте: /regular Название СУММА ДЕНЬ [Категория]\nНапример: /regular Аренда 30000 5 Дом")
    name, amount, day = m.group(1), float(m.group(2).replace(",", ".")), int(m.group(3))
    cat = next((c for c in EXP if m.group(4) and c.lower() == m.group(4).strip().lower()), None) \
        or keyword_category(name, EXP) or "Другое"
    now = datetime.now()
    passed = now.day >= min(day, calendar.monthrange(now.year, now.month)[1])
    q("INSERT INTO regular(family_id,user_id,name,amount,day,category,account_id,last_month) VALUES(?,?,?,?,?,?,?,?)",
      (fid, uid, name, amount, day, cat, active_account(uid, fid), now.strftime("%Y-%m") if passed else None),
      commit=True)
    await update.message.reply_text(
        f"🔁 {name}: {fmt(amount)} каждое {day}-е число, категория «{cat}»"
        + ("\nВ этом месяце дата уже прошла, первая запись будет в следующем." if passed else ""))


# ---------- Обязательные платежи с частичной оплатой ----------
NUM_RX = r"\d+(?:[.,]\d+)?(?:к|\s?тыс\.?|\s?тысяч\w*)?(?![а-яё])"
PAID_RX = re.compile(r"(?:оплачен[оаы]?|оплатил[аио]?|заплатил[аио]?|внесено|внёс|внес|выплачено|отдал[аи]?)"
                     r"\s*[:\-]?\s*(" + NUM_RX + ")")


def _num(x):
    v = float(re.match(r"\d+(?:[.,]\d+)?", x).group().replace(",", "."))
    return v * 1000 if re.search(r"[а-яё]", x) else v


def _clean_name(x):
    x = re.sub(r"[,;:.\-–—!]|₽|\bруб\w*|\bр\b|\bиз\b", " ", x)
    x = re.sub(r"^(?:за|по|на)\s+", "", " ".join(x.split()))
    return (x[:1].upper() + x[1:])[:40]


def parse_bill(text):
    """«8000 коммуналка, оплачено 4700» -> платёж (без нейросети, точный формат)."""
    low = text.lower()
    m = PAID_RX.search(low)
    if not m:
        return None
    rest = low[:m.start()] + " " + low[m.end():]
    m2 = re.search(NUM_RX, rest)
    if not m2:
        return None
    total, name = _num(m2.group()), _clean_name(re.sub(NUM_RX, " ", rest))
    if not name or total <= 0:
        return None
    return {"name": name, "total": total, "paid": _num(m.group(1)),
            "category": keyword_category(name, EXP) or "Другое", "mode": "set"}


NOISE = r"\bпо\b|\bза\b|\bна\b|\bпока\b|\bплат[её]ж\w*|\bсумм\w*|\bещ[её]\b|\bнов\w+\b|\bдобавь\b"
VERBS = r"доплат\w*|оплатил\w*|оплачен\w*|заплатил\w*|внес\w*|внёс\w*|отдал\w*|добавил\w*"
LEFT_RX = re.compile(r"остал(?:ось|ся|ась)(?:\s+(?:заплатить|оплатить|доплатить|внести|выплатить))?\s*[:\-]?\s*("
                     + NUM_RX + ")")
FULL_RX = re.compile(r"закры[лв]\w*|погасил\w*|полностью|целиком")
TOTAL_RX = re.compile(r"теперь|поменя\w+|измени\w*|исправ\w+")
NEW_RX = re.compile(r"обязательн\w+|нов\w+\s+плат[её]ж|не\s+(?:оплач\w*|оплатил\w*|платил\w*)")


def _bill(name, total, paid, mode):
    return {"name": name, "total": total, "paid": paid, "mode": mode,
            "category": keyword_category(name, EXP) or "Другое"}


def parse_bill_left(text):
    """«8000 коммуналка, осталось 3300», «осталось заплатить 3300 по коммуналке»."""
    low = text.lower()
    m = LEFT_RX.search(low)
    if not m:
        return None
    rest = low[:m.start()] + " " + low[m.end():]
    m2 = re.search(NUM_RX, rest)
    name = _clean_name(re.sub(NOISE, " ", re.sub(NUM_RX, " ", rest)))
    return _bill(name, _num(m2.group()) if m2 else None, _num(m.group(1)), "left") if name else None


def parse_bill_add(text):
    """«доплатил за коммуналку 1000», «ещё внёс 1000 по коммуналке»."""
    low = text.lower()
    if re.search(r"\bне\s+(?:оплат|плат|внес|внёс)", low):
        return None
    if not ("доплат" in low or (re.search(r"\bещ[её]\b", low) and re.search(r"оплатил|внес|внёс|заплатил|отдал|добавил", low))):
        return None
    m = re.search(NUM_RX, low)
    if not m:
        return None
    rest = low[:m.start()] + " " + low[m.end():]
    name = _clean_name(re.sub(NOISE, " ", re.sub(VERBS, " ", rest)))
    return _bill(name, None, _num(m.group()), "add") if name and _num(m.group()) > 0 else None


def parse_bill_full(text):
    """«закрыл коммуналку», «коммуналка оплачена полностью»."""
    low = text.lower()
    if not FULL_RX.search(low):
        return None
    m = re.search(NUM_RX, low)
    rest = FULL_RX.sub(" ", re.sub(VERBS + r"|\bвсе\b|\bвсё\b", " ", re.sub(NUM_RX, " ", low)))
    name = _clean_name(re.sub(NOISE, " ", rest))
    return _bill(name, _num(m.group()) if m else None, None, "full") if name else None


def parse_bill_total(text):
    """«коммуналка теперь 9000», «поменяй сумму коммуналки на 9000»."""
    low = text.lower()
    m = re.search(NUM_RX, low)
    if not TOTAL_RX.search(low) or not m:
        return None
    name = _clean_name(re.sub(NOISE, " ", TOTAL_RX.sub(" ", re.sub(NUM_RX, " ", low))))
    return _bill(name, _num(m.group()), None, "set") if name else None


def parse_bill_new(text):
    """«аренда 30000, ещё не платил», «обязательный платёж 5000 интернет»."""
    low = text.lower()
    m = re.search(NUM_RX, low)
    if not NEW_RX.search(low) or not m:
        return None
    name = _clean_name(re.sub(NOISE, " ", NEW_RX.sub(" ", re.sub(NUM_RX, " ", low))))
    return _bill(name, _num(m.group()), None, "set") if name else None


def parse_bills_text(text):
    """Все строки сообщения (через перенос или «;») — платежи, иначе None (тогда решает нейросеть)."""
    parts = [x.strip() for x in re.split(r"[\n;]+", text) if x.strip()]
    res = [parse_bill(x) or parse_bill_left(x) or parse_bill_add(x) or parse_bill_full(x)
           or parse_bill_total(x) or parse_bill_new(x) for x in parts]
    return res if res and all(res) else None


def _key(x):
    return re.sub(r"^за\s+", "", x.lower().replace("ё", "е").strip())


def same_bill(a, b):  # «коммуналка» = «коммуналку», «аренда» = «аренду»
    a, b = _key(a), _key(b)
    return a == b or (len(a) >= 5 and len(b) >= 5 and a[:5] == b[:5])


def bill_paid(bid):  # оплачено = сумма расходов, привязанных к платежу
    return q("SELECT COALESCE(SUM(amount),0) FROM tx WHERE bill_id=?", (bid,), one=True)[0]


def find_bill(fid, name, allow_old=False):
    ym = datetime.now().strftime("%Y-%m")
    for bid, nm in q("SELECT id,name FROM bills WHERE family_id=? AND ym=?", (fid, ym)):
        if same_bill(nm, name):
            return bid
    if allow_old:  # неоплаченный хвост прошлых месяцев
        for bid, nm, amount in q("SELECT id,name,amount FROM bills WHERE family_id=? AND ym<? ORDER BY ym DESC",
                                 (fid, ym)):
            if same_bill(nm, name) and amount - bill_paid(bid) > 0.005:
                return bid
    return None


def bills_open(fid):
    """Платежи этого месяца и неоплаченные хвосты прошлых: (id, имя, сумма, категория, месяц, оплачено)."""
    ym = datetime.now().strftime("%Y-%m")
    out = []
    for bid, name, amount, cat, bym in q(
            "SELECT id,name,amount,category,ym FROM bills WHERE family_id=? ORDER BY ym DESC, id", (fid,)):
        paid = bill_paid(bid)
        if bym == ym or amount - paid > 0.005:
            out.append((bid, name, amount, cat, bym, paid))
    return out


def set_bill_paid(bid, fid, uid, target):
    """Делает «оплачено» равным target: недостающее добавляет расходом, лишнее убирает из последних оплат."""
    r = q("SELECT name,category FROM bills WHERE id=? AND family_id=?", (bid, fid), one=True)
    if not r:
        return None
    diff = round(target - bill_paid(bid), 2)
    if diff > 0:
        q_insert("INSERT INTO tx(family_id,user_id,type,amount,category,note,ts,account_id,scope,bill_id)"
                 " VALUES(?,?,?,?,?,?,?,?,?,?)",
                 (fid, uid, "e", diff, r[1], f"{r[0]} (оплата)", datetime.now().isoformat(),
                  active_account(uid, fid), "shared", bid))
    elif diff < 0:
        need = -diff
        for tid, a in q("SELECT id,amount FROM tx WHERE bill_id=? ORDER BY ts DESC, id DESC", (bid,)):
            if need <= 0.005:
                break
            if a <= need + 0.005:
                q("DELETE FROM tx WHERE id=?", (tid,), commit=True)
                need -= a
            else:
                q("UPDATE tx SET amount=? WHERE id=?", (round(a - need, 2), tid), commit=True)
                need = 0
    return diff, r[1]


def bill_card(bid, fid):
    r = q("SELECT name,amount,category,ym FROM bills WHERE id=? AND family_id=?", (bid, fid), one=True)
    if not r:
        return None
    name, amount, cat, bym = r
    paid = bill_paid(bid)
    left = max(amount - paid, 0)
    p = min(paid / amount, 1) if amount else 0
    bar = "█" * int(p * 10) + "░" * (10 - int(p * 10))
    text = (f"🧾 {name}" + (f" · {bym}" if bym != datetime.now().strftime("%Y-%m") else "")
            + f"\nСумма: {fmt(amount)}\n✅ Оплачено: {fmt(paid)}\n{bar} {p:.0%}\n"
            + (f"⏳ Осталось оплатить: {fmt(left)}" if left > 0.005 else
               "🎉 Оплачено полностью" + (f" (переплата {fmt(paid - amount)})" if paid - amount > 0.005 else ""))
            + f"\nКатегория: {cat}")
    kb = M([[B("💸 Доплатить", callback_data=f"bp:{bid}"), B("✏️ Оплачено", callback_data=f"bs:{bid}")],
            [B("💰 Общая сумма", callback_data=f"bt:{bid}"), B("🏷 Название", callback_data=f"bn:{bid}")],
            [B("🗑 Удалить", callback_data=f"bd:{bid}"), B("◀️ Обязательные", callback_data="bl:0")]])
    return text, kb


async def apply_bill(update, ctx, b):
    uid = update.effective_user.id
    fid = family_of(uid)
    mode, paid = b["mode"], b["paid"]
    bid = find_bill(fid, b["name"], allow_old=b["total"] is None)
    if bid is None:
        if b["total"] is None:
            return await update.message.reply_text(
                f"Не нашёл платёж «{b['name']}». Сначала создайте его с полной суммой, например: "
                f"«8000 {b['name'].lower()}, оплачено 0»")
        bid = q_insert("INSERT INTO bills(family_id,user_id,name,amount,category,ym) VALUES(?,?,?,?,?,?)",
                       (fid, uid, b["name"], b["total"], b["category"], datetime.now().strftime("%Y-%m")))
    elif b["total"] is not None:
        q("UPDATE bills SET amount=? WHERE id=?", (b["total"], bid), commit=True)
    amount = q("SELECT amount FROM bills WHERE id=?", (bid,), one=True)[0]
    target = None
    if mode == "add" and paid is not None:
        target = bill_paid(bid) + paid
    elif mode == "left" and paid is not None:
        target = max(amount - paid, 0)
    elif mode == "full":
        target = amount
    elif mode == "set" and paid is not None:
        target = paid
    if target is not None:
        res = set_bill_paid(bid, fid, uid, target)
        if res and res[0] > 0:
            await check_limit(ctx, fid, res[1], res[0])
    card = bill_card(bid, fid)
    await update.message.reply_text(card[0], reply_markup=card[1])


def reg_rows(fid):
    return q("SELECT name,amount,day,last_month FROM regular WHERE family_id=? ORDER BY day", (fid,))


def bills_block(fid):
    rows, reg = bills_open(fid), reg_rows(fid)
    if not rows and not reg:
        return ""
    ym = datetime.now().strftime("%Y-%m")
    total = sum(r[2] for r in rows) + sum(r[1] for r in reg)
    left = sum(max(r[2] - r[5], 0) for r in rows) + sum(r[1] for r in reg if r[3] != ym)
    return f"\n\n🧾 Обязательные: всего {fmt(total)}, осталось оплатить {fmt(left)}"


async def show_bills(msg, uid, edit=False):
    fid = family_of(uid)
    apply_regular(fid)
    rows, reg = bills_open(fid), reg_rows(fid)
    cur = datetime.now().strftime("%Y-%m")
    if not rows and not reg:
        return await send(msg, "Обязательных платежей пока нет.\nНапишите, например: «8000 коммуналка, оплачено 4700»\n"
                               "Все фразы: /phrases", None, edit)
    lines, kb = [], []
    for bid, name, amount, cat, bym, paid in rows:
        left = max(amount - paid, 0)
        icon = "✅" if left <= 0.005 else ("🟡" if paid > 0 else "⏳")
        lines.append(f"{icon} {name}" + (f" ({bym})" if bym != cur else "") + f": {fmt(paid)} из {fmt(amount)}"
                     + (f", осталось {fmt(left)}" if left > 0.005 else ""))
        kb.append([B(f"✏️ {name}", callback_data=f"bc:{bid}")])
    for n, a, d, lm in reg:
        lines.append(f"✅ {n}: {fmt(a)}, оплачено" if lm == cur else f"🔁 {n}: {fmt(a)}, спишется само {d}-го")
    total = sum(r[2] for r in rows) + sum(r[1] for r in reg)
    left = sum(max(r[2] - r[5], 0) for r in rows) + sum(r[1] for r in reg if r[3] != cur)
    text = ("🧾 Обязательные\n\n" + "\n".join(lines)
            + f"\n\nВсего: {fmt(total)}\nОсталось оплатить: {fmt(left)}"
            + ("\n\n🔁 — автоплатёж: бот сам запишет его в нужный день." if reg else ""))
    kb.append([B("⚙️ Автоплатежи", callback_data="rl:0")])
    await send(msg, text, M(kb), edit)


# ---------- Откладывание с зарплаты ----------
def family_pct(fid):
    r = q("SELECT COALESCE(save_pct,20) FROM families WHERE id=?", (fid,), one=True)
    return r[0] if r else 20


def savings_account(fid):
    """Накопительный счёт семьи; если его нет, создаётся «Накопления»."""
    for aid, _, kind, _ in accounts_of(fid):
        if kind == "savings":
            return aid
    return q_insert("INSERT INTO accounts(family_id,name,kind) VALUES(?,?,?)", (fid, "Накопления", "savings"))


def save_from_salary(fid, uid, tid, goal_id):
    """Переводит долю зарплаты на накопительный счёт и (если указана цель) добавляет её в цель."""
    r = q("SELECT amount,account_id FROM tx WHERE id=? AND family_id=? AND type='i' AND " + VIS,
          (tid, fid, uid), one=True)
    if not r:
        return "Зарплата не найдена (возможно, её удалили)."
    if q("SELECT 1 FROM transfers t JOIN tx ON tx.id=t.tx_id WHERE t.tx_id=? AND t.ts>=tx.ts", (tid,), one=True):
        return "Уже отложено ✅"
    sav = savings_account(fid)
    if r[1] == sav:
        return "Зарплата уже пришла на накопительный счёт, переводить не нужно."
    pct = family_pct(fid)
    amt = round(r[0] * pct / 100, 2)
    q_insert("INSERT INTO transfers(family_id,from_acc,to_acc,amount,ts,tx_id) VALUES(?,?,?,?,?,?)",
             (fid, r[1], sav, amt, datetime.now().isoformat(), tid))
    text = f"✅ Отложено {fmt(amt)} ({pct}%): {account_name(r[1])} → {account_name(sav)}\n"
    g = q("SELECT name,target,saved FROM goals WHERE id=? AND family_id=?", (goal_id, fid), one=True) if goal_id else None
    if g:
        q("UPDATE goals SET saved=saved+? WHERE id=?", (amt, goal_id), commit=True)
        goal_log_add(goal_id, amt)
        text += f"🎯 {g[0]}: {fmt(g[2] + amt)} из {fmt(g[1])}\n"
    return text + f"Теперь на «{account_name(sav)}»: {fmt(account_balance(sav))}"


async def saving_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    fid = family_of(update.effective_user.id)
    if ctx.args and ctx.args[0].isdigit() and 0 <= int(ctx.args[0]) <= 90:
        q("UPDATE families SET save_pct=? WHERE id=?", (int(ctx.args[0]), fid), commit=True)
    pct = family_pct(fid)
    await update.message.reply_text(
        f"С каждой зарплаты предлагаю откладывать {pct}%." if pct else "Откладывание с зарплаты выключено."
        + "\nИзменить: /saving 15 (число от 0 до 90, 0 — выключить)")


# ---------- Свободно на день ----------
async def show_free(msg, uid):
    fid = family_of(uid)
    apply_regular(fid)
    now = datetime.now()
    ym = now.strftime("%Y-%m")
    days_left = calendar.monthrange(now.year, now.month)[1] - now.day + 1
    liquid = sum(account_balance(a[0]) for a in accounts_of(fid) if a[2] != "savings")
    reg = q("SELECT amount, category FROM regular WHERE family_id=? AND (last_month IS NULL OR last_month!=?)",
            (fid, ym))
    reg = list(reg) + [(r[2] - r[5], r[3]) for r in bills_open(fid) if r[2] - r[5] > 0.005]  # недоплаченные обязательные
    upcoming = sum(a for a, _ in reg)
    reg_cat = {}
    for a, c in reg:
        reg_cat[c] = reg_cat.get(c, 0) + a
    reserve = 0
    for cat, lim in q("SELECT category, amount FROM limits WHERE family_id=?", (fid,)):
        reserve += max(lim - spent_month(fid, cat) - reg_cat.get(cat, 0), 0)
    free = liquid - upcoming - reserve
    lines = [f"На счетах (без накопительных): {fmt(liquid)}"]
    if upcoming:
        lines.append(f"− обязательные платежи до конца месяца: {fmt(upcoming)}")
    if reserve:
        lines.append(f"− остатки по лимитам (зарезервированы): {fmt(reserve)}")
    lines.append(f"= свободно до конца месяца: {fmt(free)}")
    head = (f"💡 Свободно на день: {fmt(free / days_left)}" if free > 0
            else f"💡 Свободных денег нет, не хватает {fmt(-free)}")
    await msg.reply_text(head + f"\nОсталось дней в месяце: {days_left} (с сегодняшним)\n\n" + "\n".join(lines))


# ---------- Импорт выписки ----------
CAT_PROMPT = (
    "Ты помощник по учёту финансов. Для каждой операции выбери категорию. "
    "Категории расходов: " + ", ".join(EXP) + ". Категории доходов: " + ", ".join(INC) + ". "
    'Ответь строго JSON: {"categories":["..."]} — по одному названию на операцию, в том же порядке '
    "и в том же количестве. Если ничего не подходит, пиши «Другое»."
)
STMT_PROMPT = (
    "Из текста банковской выписки извлеки все операции по счёту. Ответь строго JSON: "
    '{"operations":[{"date":"ДД.ММ.ГГГГ","type":"e","amount":250,"category":"Еда","note":"описание"}]}. '
    "type: \"e\" — расход (списание), \"i\" — доход (поступление). amount — положительное число. "
    "Категории расходов: " + ", ".join(EXP) + ". Категории доходов: " + ", ".join(INC) + ". "
    "Пропускай итоги, остатки и служебные строки. Если операций нет, верни {\"operations\":[]}."
)
DATE_FORMATS = ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M", "%d.%m.%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d")


def parse_dt(s):
    s = str(s).strip()
    for f in DATE_FORMATS:
        try:
            return datetime.strptime(s, f)
        except ValueError:
            pass
    return None


def parse_money(s):
    s = re.sub(r"[^\d.\-+]", "", str(s).replace("\xa0", "").replace("−", "-").replace(" ", "").replace(",", "."))
    try:
        return float(s)
    except ValueError:
        return None


def decode_bytes(data):
    for enc in ("utf-8-sig", "cp1251"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            pass
    return data.decode("utf-8", "ignore")


def rows_to_ops(rows):
    """Таблица выписки -> операции. None, если заголовок не найден."""
    hdr = next((i for i, r in enumerate(rows[:40])
                if any("дата" in str(c).lower() for c in r) and any("сумма" in str(c).lower() for c in r)), None)
    if hdr is None:
        return None
    low = [str(c).strip().lower() for c in rows[hdr]]

    def find(*names):
        for n in names:
            for j, c in enumerate(low):
                if n in c:
                    return j
        return None

    c_date, c_amt = find("дата операции", "дата"), find("сумма операции", "сумма платежа", "сумма")
    c_desc = find("описание", "назначение", "наименование", "контрагент", "получатель")
    c_cat, c_status = find("категория"), find("статус")
    if c_date is None or c_amt is None:
        return None
    ops = []
    for r in rows[hdr + 1:]:
        if len(r) <= max(c_date, c_amt):
            continue
        if c_status is not None and len(r) > c_status and any(
                w in str(r[c_status]).lower() for w in ("failed", "отклон")):
            continue
        dt, amt = parse_dt(r[c_date]), parse_money(r[c_amt])
        if dt is None or not amt:
            continue
        desc = str(r[c_desc]).strip() if c_desc is not None and len(r) > c_desc else ""
        hint = str(r[c_cat]).strip() if c_cat is not None and len(r) > c_cat else ""
        ops.append({"ts": dt, "type": "i" if amt > 0 else "e", "amount": abs(amt),
                    "desc": (desc or hint)[:80], "hint": hint, "category": None})
    return ops or None


def hint_category(hint, cats):
    low = hint.lower()
    for key, cat in HINTS:
        if key in low and cat in cats:
            return cat
    return None


async def categorize_ops(ops):
    unknown = {}
    for o in ops:
        cats = INC if o["type"] == "i" else EXP
        o["category"] = hint_category(o["hint"], cats) or keyword_category(o["desc"], cats)
        if o["category"] is None:
            unknown.setdefault((o["type"], o["desc"]), []).append(o)
    keys = list(unknown)[:200]
    for i in range(0, len(keys), 40):
        chunk = keys[i:i + 40]
        prompt = "Операции:\n" + "\n".join(
            f"{n + 1}. [{'доход' if t == 'i' else 'расход'}] {d}" for n, (t, d) in enumerate(chunk))
        data = await ai_call(CAT_PROMPT, prompt, 2500)
        res = data.get("categories") if isinstance(data, dict) else None
        if isinstance(res, list) and len(res) == len(chunk):
            for (t, d), c in zip(chunk, res):
                for o in unknown[(t, d)]:
                    o["category"] = c if c in (INC if t == "i" else EXP) else "Другое"
    for o in ops:
        o["category"] = o["category"] or "Другое"


async def ai_statement(text):
    """Разбор произвольного текста выписки (PDF и нестандартные таблицы) нейросетью."""
    chunks, cur = [], ""
    for line in text.splitlines():
        if len(cur) + len(line) > 6000:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    chunks.append(cur)
    ops = []
    for ch in chunks[:10]:
        data = await ai_call(STMT_PROMPT, ch, 3500)
        if not isinstance(data, dict):
            return None
        for o in data.get("operations", []):
            try:
                dt, amt = parse_dt(o["date"]), float(o["amount"])
                if dt is None or amt <= 0:
                    continue
                typ = "i" if o.get("type") == "i" else "e"
                cat = o.get("category") if o.get("category") in (INC if typ == "i" else EXP) else "Другое"
                ops.append({"ts": dt, "type": typ, "amount": amt, "desc": str(o.get("note", ""))[:80],
                            "hint": "", "category": cat})
            except (KeyError, TypeError, ValueError):
                continue
    return ops


async def parse_statement(name, data):
    ext = name.lower().rsplit(".", 1)[-1] if "." in name else ""
    rows = text = None
    if ext in ("csv", "txt"):
        text = decode_bytes(data)
        delim = ";" if text.count(";") >= text.count(",") else ","
        rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    elif ext in ("xlsx", "xlsm"):
        try:
            import openpyxl
        except ImportError:
            return None, "Для .xlsx на сервере нет библиотеки openpyxl. Отправьте выписку в CSV."
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        rows = [[c.strftime("%d.%m.%Y %H:%M:%S") if isinstance(c, datetime) else ("" if c is None else str(c))
                 for c in r] for r in wb.active.iter_rows(values_only=True)]
        text = "\n".join(";".join(r) for r in rows)
    elif ext == "pdf":
        try:
            import pypdf
        except ImportError:
            return None, "Для PDF на сервере нет библиотеки pypdf. Отправьте выписку в CSV."
        try:
            text = "\n".join((p.extract_text() or "") for p in pypdf.PdfReader(io.BytesIO(data)).pages)
        except Exception:
            return None, "Не удалось прочитать PDF"
    else:
        return None, "Поддерживаются файлы .csv, .xlsx и .pdf"
    ops = rows_to_ops(rows) if rows else None
    if ops:
        await categorize_ops(ops)
        return ops, None
    if not text or not text.strip():
        return None, "В файле нет текста (скан-картинка не подойдёт)"
    ops = await ai_statement(text)
    if ops is None:
        return None, "Формат файла не распознан, а нейросеть сейчас недоступна. Попробуйте позже или отправьте CSV."
    return (ops, None) if ops else (None, "Не нашёл операций в файле")


# ---------- Защита данных ----------
PII_PATTERNS = [
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[email]"),
    (re.compile(r"(?:\+7|\b8)[\s(\-]*\d{3}[\s)\-]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}\b"), "[телефон]"),
    (re.compile(r"\b\d{4}[ -]?\d{4}[ -]?\d{4}[ -]?\d{4}(?:[ -]?\d{2,3})?\b"), "[номер карты]"),
    (re.compile(r"\b\d{12,}\b"), "[номер]"),
]


def scrub_pii(text):
    """Вырезает номера карт, счетов, телефоны и email перед отправкой текста в нейросеть."""
    for pat, rep in PII_PATTERNS:
        text = pat.sub(rep, text)
    return text


def touch_user(update):
    u = update.effective_user
    name = (u.first_name or u.username or "Участник")[:30]
    q("UPDATE users SET name=? WHERE user_id=? AND (name IS NULL OR name!=?)", (name, u.id, name), commit=True)


def user_name(uid):
    r = q("SELECT name FROM users WHERE user_id=?", (uid,), one=True)
    return r[0] if r and r[0] else f"ID {uid}"


def meta_get(key):
    r = q("SELECT value FROM meta WHERE key=?", (key,), one=True)
    return r[0] if r else None


def meta_set(key, value):
    q("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
      (key, value), commit=True)


# ---------- Прогноз по целям ----------
def goal_log_add(gid, amount):
    q("INSERT INTO goal_log(goal_id,amount,ts) VALUES(?,?,?)", (gid, amount, datetime.now().isoformat()), commit=True)


def goal_forecast(gid, target, saved):
    if target and saved >= target:
        return "цель достигнута 🎉"
    since = (datetime.now() - timedelta(days=90)).isoformat()
    total, first = q("SELECT COALESCE(SUM(amount),0), MIN(ts) FROM goal_log WHERE goal_id=? AND ts>=?",
                     (gid, since), one=True)
    if not total or total <= 0 or not first:
        return None
    days = max((datetime.now() - datetime.fromisoformat(first)).days, 14)
    need_days = (target - saved) / (total / days)
    if need_days > 3650:
        return "при таком темпе цель очень далека"
    when = datetime.now() + timedelta(days=need_days)
    return f"при таком темпе накопите через {need_days / 30.4:.1f} мес. (≈ {when:%m.%Y})"


# ---------- Итоги и сравнение ----------
def period_sums(fid, uid, start, end):
    base = "FROM tx WHERE family_id=? AND ts>=? AND ts<? AND " + VIS
    args = (fid, start.isoformat(), end.isoformat(), uid)
    inc = q("SELECT COALESCE(SUM(amount),0) " + base + " AND type='i'", args, one=True)[0]
    cats = dict(q("SELECT category, SUM(amount) " + base + " AND type='e' GROUP BY category", args))
    return inc, sum(cats.values()), cats


def change(cur, prev):
    return f" ({(cur - prev) / prev * 100:+.0f}%)" if prev else ""


def period_summary(fid, uid, start, end, title):
    inc, exp, cats = period_sums(fid, uid, start, end)
    if not inc and not exp:
        return None
    pinc, pexp, pcats = period_sums(fid, uid, start - (end - start), start)
    last = end - timedelta(days=1)
    lines = [f"📅 {title} ({start:%d.%m}–{last:%d.%m})", f"Доходы: {fmt(inc)}{change(inc, pinc)}",
             f"Расходы: {fmt(exp)}{change(exp, pexp)}", f"Итого: {fmt(inc - exp)}"]
    top = sorted(cats.items(), key=lambda x: -x[1])[:5]
    if top:
        lines += ["", "Больше всего потрачено:"] + [f"• {c}: {fmt(v)}{change(v, pcats.get(c, 0))}" for c, v in top]
    risky = []
    for cat, lim in q("SELECT category, amount FROM limits WHERE family_id=?", (fid,)):
        s = spent_month(fid, cat)
        if lim and s / lim >= 0.8:
            risky.append(f"• {cat}: {s / lim:.0%} лимита")
    if risky:
        lines += ["", "Лимиты на исходе:"] + risky
    goals = []
    for gid, name, target, saved in q("SELECT id,name,target,saved FROM goals WHERE family_id=?", (fid,)):
        fc = goal_forecast(gid, target, saved)
        goals.append(f"• {name}: {min(saved / target, 1) if target else 0:.0%}" + (f", {fc}" if fc else ""))
    if goals:
        lines += ["", "Цели:"] + goals
    return "\n".join(lines)


def compare_text(fid, uid):
    now = datetime.now()
    cur_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    prev_start = (cur_start - timedelta(days=1)).replace(day=1)
    prev_end = min(prev_start + (now - cur_start), cur_start)
    inc, exp, cats = period_sums(fid, uid, cur_start, now + timedelta(seconds=1))
    pinc, pexp, pcats = period_sums(fid, uid, prev_start, prev_end)
    lines = [f"📈 Месяц к месяцу (с 1 по {now.day} число)",
             f"Расходы: {fmt(exp)}, в прошлом месяце {fmt(pexp)}{change(exp, pexp)}",
             f"Доходы: {fmt(inc)}, в прошлом месяце {fmt(pinc)}{change(inc, pinc)}", ""]
    for c in sorted(set(cats) | set(pcats), key=lambda x: -max(cats.get(x, 0), pcats.get(x, 0))):
        lines.append(f"{c}: {fmt(cats.get(c, 0))} (было {fmt(pcats.get(c, 0))}){change(cats.get(c, 0), pcats.get(c, 0))}")
    return "\n".join(lines) if (exp or pexp or inc or pinc) else "Пока нечего сравнивать: нет операций."


def person_block(fid, since):
    if q("SELECT COUNT(*) FROM users WHERE family_id=?", (fid,), one=True)[0] < 2:
        return ""
    rows = q("SELECT user_id, SUM(amount) FROM tx WHERE family_id=? AND ts>=? AND type='e' AND scope='shared' "
             "GROUP BY user_id ORDER BY 2 DESC", (fid, since))
    if not rows:
        return ""
    return "\n\nКто потратил (общие траты):\n" + "\n".join(f"{user_name(u)}: {fmt(s)}" for u, s in rows)


async def summary_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    fid = family_of(uid)
    month = bool(ctx.args) and ctx.args[0].lower() in ("month", "месяц", "м")
    days = 30 if month else 7
    end = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    text = period_summary(fid, uid, end - timedelta(days=days), end, "Итоги месяца" if month else "Итоги недели")
    await update.message.reply_text((text or "За этот период операций нет.") + "\n\nДругой период: /summary month")


# ---------- Вопросы нейросети по данным ----------
def ask_prompt():
    return (f"Преобразуй вопрос о семейных финансах в JSON-фильтр. Сегодня {datetime.now():%Y-%m-%d}. Формат: "
            '{"type":"e","categories":[],"keywords":[],"date_from":null,"date_to":null,"group_by":"none"}. '
            'type: "e" — расходы, "i" — доходы, "any" — всё. group_by: "none", "category", "month" или "person". '
            "Категории расходов: " + ", ".join(EXP) + ". Категории доходов: " + ", ".join(INC) + ". "
            "categories — только из этих списков (пусто = все). keywords — слова для поиска в описании операции "
            "(например «такси»). date_from и date_to — даты ГГГГ-ММ-ДД включительно или null: переведи период из "
            "вопроса («осенью», «в прошлом месяце», «за неделю») в даты. Ответь только JSON.")


async def answer_question(msg, uid, text):
    fid = family_of(uid)
    data = await ai_call(ask_prompt(), text, 800)
    if not isinstance(data, dict):
        return await msg.reply_text("Не смог разобрать вопрос: нейросеть сейчас недоступна. Попробуйте позже.")
    typ = data.get("type") if data.get("type") in ("e", "i") else None
    cats = [c for c in (data.get("categories") or []) if c in EXP + INC]
    kws = [str(k).lower().strip() for k in (data.get("keywords") or []) if str(k).strip()]
    d_from, d_to = parse_dt(data.get("date_from") or ""), parse_dt(data.get("date_to") or "")
    group = data.get("group_by") if data.get("group_by") in ("category", "month", "person") else "none"
    rows = q("SELECT type,amount,category,note,ts,user_id FROM tx WHERE family_id=? AND " + VIS, (fid, uid))
    found = []
    for t, a, c, n, ts, u in rows:
        dt = datetime.fromisoformat(ts)
        if typ and t != typ:
            continue
        if d_from and dt < d_from or d_to and dt >= d_to + timedelta(days=1):
            continue
        if kws:
            hay = f"{n or ''} {c}".lower()
            if not any(k in hay for k in kws):
                continue
        elif cats and c not in cats:
            continue
        found.append((t, a, c, dt, u))
    what = ", ".join(kws or cats) or "все операции"
    period = (f"{d_from:%d.%m.%Y}" if d_from else "…") + "–" + (f"{d_to:%d.%m.%Y}" if d_to else "…") \
        if (d_from or d_to) else "за всё время"
    if not found:
        return await msg.reply_text(f"🔎 {what} · {period}\nОпераций не найдено.")
    inc = sum(a for t, a, *_ in found if t == "i")
    exp = sum(a for t, a, *_ in found if t == "e")
    lines = [f"🔎 {what} · {period}", f"Найдено операций: {len(found)}"]
    if typ == "e" or (not typ and not inc):
        lines += [f"Сумма: {fmt(exp)}", f"В среднем: {fmt(exp / len(found))}"]
    elif typ == "i" or (not typ and not exp):
        lines += [f"Сумма: {fmt(inc)}", f"В среднем: {fmt(inc / len(found))}"]
    else:
        lines += [f"Доходы: {fmt(inc)}", f"Расходы: {fmt(exp)}"]
    if group != "none":
        agg = {}
        for t, a, c, dt, u in found:
            key = c if group == "category" else dt.strftime("%Y-%m") if group == "month" else user_name(u)
            agg[key] = agg.get(key, 0) + a
        lines.append("")
        lines += [f"{k}: {fmt(v)}" for k, v in sorted(agg.items(), key=lambda x: (-x[1] if group != "month" else x[0]))[:12]]
    await msg.reply_text("\n".join(lines))


async def ask_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        return await update.message.reply_text(
            "Задайте вопрос о своих финансах, например:\n/ask сколько ушло на такси за осень?\n"
            "Вопрос можно просто написать в чат, если он начинается со слова «сколько» или заканчивается «?».")
    await answer_question(update.message, update.effective_user.id, " ".join(ctx.args))


# ---------- Поиск в истории ----------
async def show_found(msg, uid, query):
    fid = family_of(uid)
    rows = q("SELECT id,type,amount,category,note,ts,scope FROM tx WHERE family_id=? AND " + VIS
             + " ORDER BY ts DESC, id DESC LIMIT 3000", (fid, uid))
    qq = query.lower().strip()
    num = parse_amount(qq) if re.fullmatch(r"[\d\s.,]+", qq) else None
    found = [r for r in rows if (num is not None and abs(r[2] - num) < 0.01)
             or qq in (r[3] or "").lower() or qq in (r[4] or "").lower()]
    if not found:
        return await msg.reply_text(f"По запросу «{query}» ничего не найдено.")
    kb = M([[B(f"{'🔒' if s == 'personal' else ''}{'+' if t == 'i' else '−'}{fmt(a)} · {c} · "
               f"{datetime.fromisoformat(ts):%d.%m.%y}" + (f" · {n[:15]}" if n else ""), callback_data=f"t:{i}")]
             for i, t, a, c, n, ts, s in found[:15]])
    await msg.reply_text(f"Найдено: {len(found)}" + (" (показаны 15 последних)" if len(found) > 15 else "")
                         + ". Нажмите, чтобы изменить или удалить:", reply_markup=kb)


async def find_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        return await update.message.reply_text("Используйте: /find слово, категория или сумма\nНапример: /find такси")
    await show_found(update.message, update.effective_user.id, " ".join(ctx.args))


# ---------- Экспорт ----------
async def do_export(msg, uid, arg):
    fid = family_of(uid)
    now = datetime.now()
    if arg == "m":
        since = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
    elif arg == "0":
        since = "0"
    else:
        since = (now - timedelta(days=int(arg))).isoformat()
    rows = q("SELECT tx.ts, tx.type, tx.amount, tx.category, tx.note, COALESCE(a.name,''), COALESCE(u.name,''), tx.scope "
             "FROM tx LEFT JOIN accounts a ON a.id=tx.account_id LEFT JOIN users u ON u.user_id=tx.user_id "
             "WHERE tx.family_id=? AND tx.ts>=? AND (tx.scope='shared' OR tx.user_id=?) ORDER BY tx.ts",
             (fid, since, uid))
    if not rows:
        return await msg.reply_text("За этот период операций нет.")
    header = ["Дата", "Тип", "Сумма", "Категория", "Описание", "Счёт", "Кто", "Режим"]
    data = [[datetime.fromisoformat(ts).strftime("%d.%m.%Y %H:%M"), "Доход" if t == "i" else "Расход", a, c, n or "",
             acc, who, "личная" if s == "personal" else "общая"] for ts, t, a, c, n, acc, who, s in rows]
    name = f"operations_{now:%Y-%m-%d}"
    try:
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Операции"
        ws.append(header)
        for r in data:
            ws.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        await msg.reply_document(buf, filename=name + ".xlsx", caption=f"📥 Операций: {len(data)}")
    except ImportError:  # без openpyxl — CSV, который открывается в Excel
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(header)
        for r in data:
            w.writerow([str(x).replace(".", ",") if isinstance(x, float) else x for x in r])
        await msg.reply_document(io.BytesIO(buf.getvalue().encode("utf-8-sig")), filename=name + ".csv",
                                 caption=f"📥 Операций: {len(data)} (CSV, открывается в Excel)")


async def export_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Экспорт в Excel. За какой период?", reply_markup=M([[
        B("30 дней", callback_data="ex:30"), B("Этот месяц", callback_data="ex:m"),
        B("Всё время", callback_data="ex:0")]]))


# ---------- Напоминание ----------
async def reminder_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    family_of(uid)
    if ctx.args:
        a = ctx.args[0].lower()
        if a in ("off", "выкл"):
            hour = -1
        elif a.isdigit() and 0 <= int(a) <= 23:
            hour = int(a)
        else:
            return await update.message.reply_text("Используйте: /reminder 21 (час напоминания) или /reminder off")
        q("UPDATE users SET remind_hour=? WHERE user_id=?", (hour, uid), commit=True)
    r = q("SELECT COALESCE(remind_hour,21) FROM users WHERE user_id=?", (uid,), one=True)[0]
    await update.message.reply_text(
        f"🕘 Напомню в {r}:00, если за день не будет записано ни одной траты." if r >= 0
        else "Вечернее напоминание выключено.")
    if not ctx.args:
        await update.message.reply_text("Изменить: /reminder 20 или /reminder off")


# ---------- Скриншоты (нейросеть с поддержкой изображений) ----------
VISION_MODEL = os.getenv("VISION_MODEL", "qwen/qwen3.8-27b")


def vision_prompt():
    now = datetime.now()
    return ("На изображении скриншот истории банковских операций. Извлеки все видимые операции. Ответь строго JSON: "
            '{"operations":[{"date":"ДД.ММ.ГГГГ","type":"e","amount":250,"category":"Еда","note":"описание"}]}. '
            f"Сегодня {now:%d.%m.%Y}. Если дата показана заголовком дня («30 ноября»), применяй её ко всем операциям "
            f"под ним. Если года нет, считай {now.year}-й. type: «e» — расход (покупка, списание), «i» — поступление "
            "(знак «+» или зелёная сумма). amount — положительное число. Категории расходов: " + ", ".join(EXP)
            + ". Категории доходов: " + ", ".join(INC) + ". Пропускай итоги и служебные строки. "
            'Если операций не видно, верни {"operations":[]}.')


def ops_from_ai(data):
    ops, now = [], datetime.now()
    for o in data.get("operations", []):
        try:
            dt, amt = parse_dt(o["date"]), float(o["amount"])
            if dt is None or amt <= 0:
                continue
            if dt > now + timedelta(days=1):
                dt = dt.replace(year=dt.year - 1)
            typ = "i" if o.get("type") == "i" else "e"
            cat = o.get("category") if o.get("category") in (INC if typ == "i" else EXP) else "Другое"
            ops.append({"ts": dt, "type": typ, "amount": amt, "desc": str(o.get("note", ""))[:80],
                        "hint": "", "category": cat})
        except (KeyError, TypeError, ValueError):
            continue
    return ops


async def parse_image(image, mime="image/jpeg"):
    key = PROVIDERS["groq"]["key"]
    if not key:
        return None, "Для скриншотов нужен ключ GROQ_API_KEY."
    if _cooldown.get("vision", 0) > time.time():
        return None, "Модель для скриншотов сейчас недоступна (лимит). Попробуйте позже или отправьте файл выписки."
    b64 = base64.b64encode(image).decode()
    if len(b64) > 4_000_000:
        return None, "Изображение слишком большое. Отправьте скриншот поменьше."
    body = {"model": VISION_MODEL, "temperature": 0, "max_tokens": 4000,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": vision_prompt()},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}]}]}
    async with httpx.AsyncClient(timeout=90) as cli:
        try:
            r = await cli.post(PROVIDERS["groq"]["url"], headers={"Authorization": f"Bearer {key}"}, json=body)
        except httpx.HTTPError as e:
            logging.warning("vision: сеть: %s", e)
            return None, "Не удалось связаться с нейросетью. Попробуйте позже."
    if r.status_code != 200:
        logging.warning("vision: HTTP %s %s", r.status_code, r.text[:200])
        _cooldown["vision"] = time.time() + (300 if r.status_code == 429 else 600)
        return None, "Нейросеть не смогла прочитать скриншот (лимит или модель недоступна). Отправьте файл выписки."
    try:
        data = extract_json(r.json()["choices"][0]["message"]["content"])
        ops = ops_from_ai(data) if data else []
    except (KeyError, IndexError, ValueError, TypeError):
        return None, "Не удалось разобрать ответ нейросети. Попробуйте ещё раз."
    return (ops, None) if ops else (None, "Не нашёл операций на изображении.")


# ---------- Приём выписки: файлы и скриншоты ----------
async def offer_import(update, ctx, ops, image=False):
    uid = update.effective_user.id
    fid = family_of(uid)
    existing = {r[0] for r in q("SELECT ext_id FROM tx WHERE family_id=? AND ext_id IS NOT NULL", (fid,))}
    seen, new = {}, []
    for o in ops:
        base = hashlib.sha1(f"{o['ts']:%Y-%m-%d %H:%M}|{o['type']}|{o['amount']:.2f}|{o['desc']}".encode()).hexdigest()[:16]
        n = seen.get(base, 0)
        seen[base] = n + 1
        o["ext"] = f"{base}#{n}"
        if o["ext"] not in existing:
            new.append(o)
    if not new:
        return await update.message.reply_text(f"Все {len(ops)} операций уже есть в учёте, ничего не добавлено.")
    aid = active_account(uid, fid)
    ctx.user_data["import"] = {"ops": new, "aid": aid}
    new.sort(key=lambda o: o["ts"])
    exp = sum(o["amount"] for o in new if o["type"] == "e")
    inc = sum(o["amount"] for o in new if o["type"] == "i")
    rows = [f"{o['ts']:%d.%m} {'+' if o['type'] == 'i' else '−'}{fmt(o['amount'])} · {o['category']}"
            + (f" · {o['desc'][:22]}" if o["desc"] else "") for o in new[:12]]
    text = (f"📥 Нашёл {len(new)} новых операций ({new[0]['ts']:%d.%m.%Y} – {new[-1]['ts']:%d.%m.%Y})\n"
            f"Расходы: {fmt(exp)}\nДоходы: {fmt(inc)}\n"
            + (f"Пропущено дублей: {len(ops) - len(new)}\n" if len(ops) != len(new) else "")
            + "\n" + "\n".join(rows) + (f"\n… и ещё {len(new) - 12}" if len(new) > 12 else "")
            + f"\n\nСчёт: {account_name(aid)}" + (" · 🔒 личные" if is_personal(uid) else "")
            + ("\n🖼 Распознано нейросетью, сверьте суммы с банком." if image else "")
            + "\nПереводы между своими счетами могут считаться доходом или расходом, их потом можно удалить в «📋 История».\n"
              "Файл из чата я удалил.")
    await update.message.reply_text(text, reply_markup=M([[
        B(f"✅ Добавить {len(new)}", callback_data="im:y"), B("❌ Отмена", callback_data="im:n")]]))


async def cleanup_messages(*msgs):
    for m in msgs:
        try:
            await m.delete()
        except Exception:
            pass  # нет прав или сообщение уже удалено


async def on_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    pending = ctx.user_data.get("pending")
    if pending and pending[0] == "restore":
        return await do_restore(update, ctx)
    uid = update.effective_user.id
    family_of(uid)
    doc = update.message.document
    if doc.file_size and doc.file_size > 15 * 1024 * 1024:
        return await update.message.reply_text("Файл слишком большой (больше 15 МБ)")
    wait = await update.message.reply_text("⏳ Разбираю…")
    image = (doc.mime_type or "").startswith("image/")
    try:
        tg_file = await doc.get_file()
        data = bytes(await tg_file.download_as_bytearray())
        ops, err = await (parse_image(data, doc.mime_type) if image else parse_statement(doc.file_name or "", data))
    except Exception:
        logging.exception("импорт выписки")
        return await update.message.reply_text("Не удалось прочитать файл")
    await cleanup_messages(update.message, wait)
    if err:
        return await ctx.bot.send_message(update.effective_chat.id, err)
    await offer_import(update, ctx, ops, image)


async def on_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    family_of(update.effective_user.id)
    wait = await update.message.reply_text("⏳ Читаю скриншот…")
    try:
        tg_file = await update.message.photo[-1].get_file()
        ops, err = await parse_image(bytes(await tg_file.download_as_bytearray()))
    except Exception:
        logging.exception("скриншот")
        return await update.message.reply_text("Не удалось прочитать изображение")
    await cleanup_messages(update.message, wait)
    if err:
        return await ctx.bot.send_message(update.effective_chat.id, err)
    await offer_import(update, ctx, ops, image=True)


# ---------- Планировщик: бэкап раз в неделю, итоги, напоминания ----------
def make_backup_file():
    path = os.path.join(tempfile.gettempdir(), f"budget_{datetime.now():%Y-%m-%d_%H-%M}.db")
    src, dst = sqlite3.connect(DB), sqlite3.connect(path)
    src.backup(dst)
    dst.close()
    src.close()
    return path


async def send_summaries(app, start, end, title):
    for uid, fid in q("SELECT user_id, family_id FROM users"):
        text = period_summary(fid, uid, start, end, title)
        if text:
            try:
                await app.bot.send_message(uid, text)
            except Exception:
                logging.warning("итоги: не отправлено %s", uid)
            await asyncio.sleep(0.05)


async def run_jobs(app):
    now = datetime.now()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week = now.strftime("%G-W%V")
    if now.weekday() == 6 and now.hour >= 10 and meta_get("backup_week") != week:  # воскресенье, 10:00
        meta_set("backup_week", week)
        if ADMIN_IDS:
            path = make_backup_file()
            for aid in ADMIN_IDS:
                try:
                    with open(path, "rb") as f:
                        await app.bot.send_document(aid, f, filename=os.path.basename(path),
                                                    caption=f"🗄 Еженедельная копия базы ({db_summary(path)}). Восстановить: /restore")
                except Exception:
                    logging.exception("автобэкап")
            os.remove(path)
        else:
            logging.warning("Автобэкап пропущен: не задана переменная ADMIN_IDS")
    if now.weekday() == 0 and now.hour >= 9 and meta_get("summary_week") != week:  # понедельник, 9:00
        meta_set("summary_week", week)
        await send_summaries(app, midnight - timedelta(days=7), midnight, "Итоги недели")
    month = now.strftime("%Y-%m")
    if now.day == 1 and now.hour >= 9 and meta_get("summary_month") != month:  # 1-е число, 9:00
        meta_set("summary_month", month)
        await send_summaries(app, (midnight - timedelta(days=1)).replace(day=1), midnight, "Итоги месяца")
    today = now.strftime("%Y-%m-%d")
    for uid, fid, hour in q("SELECT user_id, family_id, COALESCE(remind_hour,21) FROM users"):
        if hour < 0 or now.hour < hour or meta_get(f"remind:{uid}") == today:
            continue
        meta_set(f"remind:{uid}", today)
        if q("SELECT 1 FROM tx WHERE family_id=? AND type='e' AND ts>=? LIMIT 1", (fid, midnight.isoformat()), one=True):
            continue
        try:
            await app.bot.send_message(uid, "🕘 Сегодня ещё нет записей о тратах. Добавьте их, пока не забыли, "
                                            "например: «кофе 250». Отключить напоминание: /reminder off")
        except Exception:
            logging.warning("напоминание: не отправлено %s", uid)


async def scheduler(app):
    await asyncio.sleep(10)
    while True:
        try:
            await run_jobs(app)
        except Exception:
            logging.exception("планировщик")
        await asyncio.sleep(60)


async def post_init(app):
    app.bot_data["scheduler"] = asyncio.create_task(scheduler(app))


# ---------- Редактирование ----------
def tx_visible(tid, fid, uid):
    return q("SELECT 1 FROM tx WHERE id=? AND family_id=? AND " + VIS, (tid, fid, uid), one=True) is not None


def tx_card(tid, fid, uid):
    r = q("SELECT type,amount,category,note,ts,account_id,scope,user_id FROM tx "
          "WHERE id=? AND family_id=? AND " + VIS, (tid, fid, uid), one=True)
    if not r:
        return None
    typ, amount, cat, note, ts, aid, scope, owner = r
    text = (f"{'➕ Доход' if typ == 'i' else '➖ Расход'}" + (" · 🔒 личная" if scope == "personal" else "")
            + f"\nСумма: {fmt(amount)}\nКатегория: {cat}\n"
            + (f"Комментарий: {note}\n" if note else "")
            + f"Счёт: {account_name(aid)}\nДата: {datetime.fromisoformat(ts):%d.%m.%Y %H:%M}")
    row2 = [B("🏦 Счёт", callback_data=f"tb:{tid}")]
    if owner == uid:
        row2.append(B("👨‍👩‍👧 Сделать общей" if scope == "personal" else "🔒 Сделать личной",
                      callback_data=f"ts:{tid}"))
    kb = M([[B("✏️ Сумма", callback_data=f"ta:{tid}"), B("🏷 Категория", callback_data=f"tk:{tid}")],
            row2,
            [B("🗑 Удалить", callback_data=f"td:{tid}"), B("◀️ История", callback_data="h:0")]])
    return text, kb


async def show_history(msg, uid, edit=False):
    fid = family_of(uid)
    rows = q("SELECT id,type,amount,category,ts,scope FROM tx WHERE family_id=? AND " + VIS
             + " ORDER BY ts DESC, id DESC LIMIT 10", (fid, uid))
    if not rows:
        text, kb = "Операций пока нет", None
    else:
        text = "Последние операции. Нажмите, чтобы изменить или удалить:"
        buttons = [[B(f"{'🔒' if s == 'personal' else ''}{'+' if t == 'i' else '−'}{fmt(a)} · {c} · "
                      f"{datetime.fromisoformat(ts):%d.%m}", callback_data=f"t:{i}")] for i, t, a, c, ts, s in rows]
        buttons.append([B("🔎 Поиск", callback_data="fs:0")])
        kb = M(buttons)
    await send(msg, text, kb, edit)


def goal_card(gid, fid):
    r = q("SELECT name,target,saved FROM goals WHERE id=? AND family_id=?", (gid, fid), one=True)
    if not r:
        return None
    name, target, saved = r
    fc = goal_forecast(gid, target, saved)
    text = f"🎯 {name}\nЦель: {fmt(target)}\nНакоплено: {fmt(saved)}" + (f"\n📈 {fc}" if fc else "")
    kb = M([[B("🎯 Сумма цели", callback_data=f"gt:{gid}"), B("💰 Накоплено", callback_data=f"gs:{gid}")],
            [B("✏️ Название", callback_data=f"gn:{gid}"), B("🗑 Удалить", callback_data=f"gd:{gid}")],
            [B("◀️ Цели", callback_data="gl:0")]])
    return text, kb


# ---------- Роутинг ----------
async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    ud = ctx.user_data
    uid = update.effective_user.id
    fid = family_of(uid)
    touch_user(update)
    apply_regular(fid)

    if text in MENU_BUTTONS:
        ud.pop("pending", None)  # нажатие меню отменяет незавершённый ввод
    if text == "➖ Расход":
        return await update.message.reply_text("Категория:", reply_markup=M(
            [[B(c, callback_data=f"c:e:{c}") for c in EXP[i:i + 3]] for i in range(0, len(EXP), 3)]))
    if text == "➕ Доход":
        return await update.message.reply_text("Категория:", reply_markup=M(
            [[B(c, callback_data=f"c:i:{c}") for c in INC[i:i + 2]] for i in range(0, len(INC), 2)]))
    if text == "📊 Отчёт":
        return await update.message.reply_text("Период:", reply_markup=M([[
            B("7 дней", callback_data="r:7:7 дней"), B("30 дней", callback_data="r:30:30 дней"),
            B("Всё время", callback_data="r:0:всё время")],
            [B("📈 Месяц к месяцу", callback_data="cm:0"), B("🔁 Обязательные", callback_data="rg:0")],
            [B("📥 Excel: 30 дн.", callback_data="ex:30"), B("месяц", callback_data="ex:m"),
             B("всё", callback_data="ex:0")]]))
    if text == "📋 История":
        return await show_history(update.message, uid)
    if text == "🧾 Обязательные":
        return await show_bills(update.message, uid)
    if text == "🏦 Счета":
        return await show_accounts(update.message, uid)
    if text == "💡 Свободно":
        return await show_free(update.message, uid)
    if text == "🎯 Цели":
        return await show_goals(update.message, uid)
    if text == "⚠️ Лимиты":
        return await show_limits(update)
    if text == "👨‍👩‍👧 Семья":
        return await show_family(update)
    if text == "🔒 Режим":
        q("UPDATE users SET personal=1-COALESCE(personal,0) WHERE user_id=?", (uid,), commit=True)
        return await update.message.reply_text(
            "🔒 Режим: личные. Новые операции видите только вы." if is_personal(uid)
            else "👨‍👩‍👧 Режим: общие. Новые операции видит вся семья.", reply_markup=MENU)

    pending = ud.pop("pending", None)
    if pending:
        kind = pending[0]
        if kind == "restore":
            return await update.message.reply_text("Жду файл базы (.db), а не текст. Запустите /restore заново.")
        if kind == "find":
            return await show_found(update.message, uid, text)
        if kind == "gn":  # новое название цели
            q("UPDATE goals SET name=? WHERE id=? AND family_id=?", (text[:40], pending[1], fid), commit=True)
            await update.message.reply_text("✅ Название изменено", reply_markup=MENU)
            return await show_goals(update.message, uid)
        if kind == "bn":  # новое название обязательного платежа
            q("UPDATE bills SET name=? WHERE id=? AND family_id=?", (text[:40], pending[1], fid), commit=True)
            card = bill_card(pending[1], fid)
            return await update.message.reply_text(card[0], reply_markup=card[1]) if card else None
        if kind == "ar":  # новое название счёта
            q("UPDATE accounts SET name=? WHERE id=? AND family_id=?", (text[:30], pending[1], fid), commit=True)
            await update.message.reply_text("✅ Название изменено", reply_markup=MENU)
            return await show_accounts(update.message, uid)
        if kind == "an":  # новый счёт: «Название [остаток]»
            m = re.match(r"(.+?)\s+(-?\d+(?:[.,]\d+)?)$", text)
            name, opening = (m.group(1), float(m.group(2).replace(",", "."))) if m else (text, 0.0)
            q("INSERT INTO accounts(family_id,name,kind,opening) VALUES(?,?,?,?)",
              (fid, name[:30], guess_kind(name), opening), commit=True)
            await update.message.reply_text(f"✅ Счёт «{name[:30]}» добавлен", reply_markup=MENU)
            return await show_accounts(update.message, uid)
        amount = parse_amount(text)
        if amount is None or (amount <= 0 and kind in ("ta", "gt", "xm", "bp", "bt")):
            ud["pending"] = pending
            return await update.message.reply_text("Введите сумму числом, например 250")
        if kind == "g":  # добавить в цель
            q("UPDATE goals SET saved=saved+? WHERE id=? AND family_id=?", (amount, pending[1], fid), commit=True)
            goal_log_add(pending[1], amount)
            await update.message.reply_text(f"🎯 +{fmt(amount)} в цель", reply_markup=MENU)
            return await show_goals(update.message, uid)
        if kind in ("gt", "gs"):  # изменить сумму цели / накоплено
            col = "target" if kind == "gt" else "saved"
            q(f"UPDATE goals SET {col}=? WHERE id=? AND family_id=?", (amount, pending[1], fid), commit=True)
            await update.message.reply_text("✅ Сохранено", reply_markup=MENU)
            card = goal_card(pending[1], fid)
            return await update.message.reply_text(card[0], reply_markup=card[1]) if card else None
        if kind in ("bp", "bs", "bt"):  # обязательный платёж: доплатить / оплачено / общая сумма
            bid = pending[1]
            if kind == "bt":
                q("UPDATE bills SET amount=? WHERE id=? AND family_id=?", (amount, bid, fid), commit=True)
            else:
                res = set_bill_paid(bid, fid, uid, bill_paid(bid) + amount if kind == "bp" else amount)
                if res and res[0] > 0:
                    await check_limit(ctx, fid, res[1], res[0])
            card = bill_card(bid, fid)
            if not card:
                return await update.message.reply_text("Платёж не найден")
            return await update.message.reply_text(card[0], reply_markup=card[1])
        if kind == "ta":  # изменить сумму операции
            if not tx_visible(pending[1], fid, uid):
                return await update.message.reply_text("Операция не найдена")
            q("UPDATE tx SET amount=? WHERE id=? AND family_id=?", (amount, pending[1], fid), commit=True)
            await update.message.reply_text("✅ Сумма изменена", reply_markup=MENU)
            card = tx_card(pending[1], fid, uid)
            return await update.message.reply_text(card[0], reply_markup=card[1]) if card else None
        if kind == "ab":  # задать фактический остаток счёта
            cur = account_balance(pending[1])
            q("UPDATE accounts SET opening=opening+? WHERE id=? AND family_id=?",
              (amount - cur, pending[1], fid), commit=True)
            await update.message.reply_text("✅ Остаток задан", reply_markup=MENU)
            return await show_accounts(update.message, uid)
        if kind == "xm":  # перевод между счетами
            _, a, b = pending
            q_insert("INSERT INTO transfers(family_id,from_acc,to_acc,amount,ts) VALUES(?,?,?,?,?)",
                     (fid, a, b, amount, datetime.now().isoformat()))
            await update.message.reply_text(
                f"🔁 {fmt(amount)}: {account_name(a)} → {account_name(b)}", reply_markup=MENU)
            return await show_accounts(update.message, uid)
        _, typ, cat = pending  # новая операция через кнопки
        note = re.sub(r"\d+(?:[.,]\d+)?", "", text).strip()
        return await add_tx(update, ctx, typ, amount, cat, note)

    if text.endswith("?") or text.lower().startswith("сколько"):
        return await answer_question(update.message, uid, text)

    bills = parse_bills_text(text)  # точный формат («8000 коммуналка, оплачено 4700») разбираем сразу
    ops = []
    if bills is None:
        res = await ai_parse(text)
        if res is None:  # нейросеть недоступна или лимиты кончились -> разбор по ключевым словам
            bills = []
            parsed = parse_quick(text)
            ops = [{"type": parsed[0], "amount": parsed[1], "category": parsed[2], "note": parsed[3]}] if parsed else []
        else:
            ops, bills = res
    if not ops and not bills:
        return await update.message.reply_text(
            "Не нашёл операцию. Пример: «кофе 250», «+зарплата 50000» или «8000 коммуналка, оплачено 4700»",
            reply_markup=MENU)
    for b in bills:
        await apply_bill(update, ctx, b)
    for o in ops:
        await add_tx(update, ctx, o["type"], o["amount"], o["category"], o["note"])


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cq = update.callback_query
    await cq.answer()
    p = cq.data.split(":")
    k, msg, uid = p[0], cq.message, cq.from_user.id
    fid = family_of(uid)
    touch_user(update)
    apply_regular(fid)
    ud = ctx.user_data

    async def show(card):
        if card:
            await msg.edit_text(card[0], reply_markup=card[1])
        else:
            await msg.edit_text("Не найдено (возможно, уже удалено)")

    async def drop(mid):  # удалить служебное сообщение с подтверждением зарплаты
        if mid:
            try:
                await ctx.bot.delete_message(msg.chat_id, mid)
            except Exception:
                pass

    def own_acc(aid):
        return q("SELECT 1 FROM accounts WHERE id=? AND family_id=?", (aid, fid), one=True) is not None

    def acc_buttons(prefix, exclude=None):
        return M([[B(f"{KIND_ICON.get(kd, '💳')} {nm}", callback_data=f"{prefix}:{i}")]
                  for i, nm, kd, _ in accounts_of(fid) if i != exclude])

    if k == "c":  # выбрана категория новой операции
        ud["pending"] = ("c", p[1], p[2])
        await msg.reply_text(f"{p[2]}: введите сумму (можно с комментарием: «250 кофе»)")
    elif k == "r":
        await report(update, ctx, int(p[1]), p[2])
    elif k == "h":
        await show_history(msg, uid, edit=True)
    # --- операции ---
    elif k == "t":
        await show(tx_card(int(p[1]), fid, uid))
    elif k == "ta":
        if not tx_visible(int(p[1]), fid, uid):
            return await show(None)
        ud["pending"] = ("ta", int(p[1]))
        await msg.reply_text("Введите новую сумму")
    elif k == "tk":
        r = q("SELECT type FROM tx WHERE id=? AND family_id=? AND " + VIS, (int(p[1]), fid, uid), one=True)
        if not r:
            return await show(None)
        cats = INC if r[0] == "i" else EXP
        kb = [[B(c, callback_data=f"tc:{p[1]}:{i}") for i, c in enumerate(cats) if i // 3 == row]
              for row in range((len(cats) + 2) // 3)]
        await msg.edit_text("Выберите категорию:", reply_markup=M(kb))
    elif k == "tc":
        r = q("SELECT type FROM tx WHERE id=? AND family_id=? AND " + VIS, (int(p[1]), fid, uid), one=True)
        if not r:
            return await show(None)
        q("UPDATE tx SET category=? WHERE id=? AND family_id=?",
          ((INC if r[0] == "i" else EXP)[int(p[2])], int(p[1]), fid), commit=True)
        await show(tx_card(int(p[1]), fid, uid))
    elif k == "ts":  # личная <-> общая (только автор)
        r = q("SELECT scope FROM tx WHERE id=? AND family_id=? AND user_id=?", (int(p[1]), fid, uid), one=True)
        if not r:
            return await show(None)
        q("UPDATE tx SET scope=? WHERE id=?", ("shared" if r[0] == "personal" else "personal", int(p[1])), commit=True)
        await show(tx_card(int(p[1]), fid, uid))
    elif k == "tb":  # сменить счёт операции
        if not tx_visible(int(p[1]), fid, uid):
            return await show(None)
        await msg.edit_text("Выберите счёт:", reply_markup=acc_buttons(f"tbs:{p[1]}"))
    elif k == "tbs":
        if not (tx_visible(int(p[1]), fid, uid) and own_acc(int(p[2]))):
            return await show(None)
        q("UPDATE tx SET account_id=? WHERE id=? AND family_id=?", (int(p[2]), int(p[1]), fid), commit=True)
        await show(tx_card(int(p[1]), fid, uid))
    elif k == "td":
        if not tx_visible(int(p[1]), fid, uid):
            return await show(None)
        await msg.edit_text("Удалить эту операцию?", reply_markup=M([[
            B("Да, удалить", callback_data=f"tdy:{p[1]}"), B("Отмена", callback_data=f"t:{p[1]}")]]))
    elif k == "tdy":
        if tx_visible(int(p[1]), fid, uid):
            q("UPDATE transfers SET tx_id=NULL WHERE tx_id=?", (int(p[1]),), commit=True)
            q("DELETE FROM tx WHERE id=? AND family_id=?", (int(p[1]), fid), commit=True)
        await show_history(msg, uid, edit=True)
    # --- цели ---
    elif k == "g":
        if not goal_card(int(p[1]), fid):
            return await show(None)
        ud["pending"] = ("g", int(p[1]))
        await msg.reply_text("Сколько добавить в цель?")
    elif k == "gl":
        await show_goals(msg, uid, edit=True)
    elif k == "ge":
        await show(goal_card(int(p[1]), fid))
    elif k in ("gt", "gs", "gn"):
        if not goal_card(int(p[1]), fid):
            return await show(None)
        ud["pending"] = (k, int(p[1]))
        await msg.reply_text({"gt": "Введите новую сумму цели", "gs": "Сколько накоплено на самом деле?",
                              "gn": "Введите новое название"}[k])
    elif k == "gd":
        await msg.edit_text("Удалить цель? Накопленная сумма в учёте тоже пропадёт.", reply_markup=M([[
            B("Да, удалить", callback_data=f"gdy:{p[1]}"), B("Отмена", callback_data=f"ge:{p[1]}")]]))
    elif k == "gdy":
        q("DELETE FROM goals WHERE id=? AND family_id=?", (int(p[1]), fid), commit=True)
        await show_goals(msg, uid, edit=True)
    # --- счета ---
    elif k == "as":
        if own_acc(int(p[1])):
            q("UPDATE users SET account_id=? WHERE user_id=?", (int(p[1]), uid), commit=True)
        await show_accounts(msg, uid, edit=True)
    elif k == "al":
        await show_accounts(msg, uid, edit=True)
    elif k == "an":
        ud["pending"] = ("an",)
        await msg.reply_text("Введите название счёта и, если нужно, начальный остаток.\n"
                             "Например: Накопительный 50000")
    elif k == "ae":
        await show(account_card(int(p[1]), fid))
    elif k in ("ab", "ar"):
        if not own_acc(int(p[1])):
            return await show(None)
        ud["pending"] = (k, int(p[1]))
        await msg.reply_text("Какой сейчас фактический остаток на счёте?" if k == "ab" else "Введите новое название")
    elif k == "ad":
        aid = int(p[1])
        used = q("SELECT (SELECT COUNT(*) FROM tx WHERE account_id=?)+(SELECT COUNT(*) FROM transfers "
                 "WHERE from_acc=? OR to_acc=?)", (aid, aid, aid), one=True)[0]
        if len(accounts_of(fid)) < 2:
            await cq.answer("Нельзя удалить единственный счёт", show_alert=True)
        elif used:
            await cq.answer("На счёте есть операции. Сначала перенесите их на другой счёт.", show_alert=True)
        else:
            await msg.edit_text("Удалить счёт?", reply_markup=M([[
                B("Да, удалить", callback_data=f"ady:{aid}"), B("Отмена", callback_data=f"ae:{aid}")]]))
    elif k == "ady":
        q("DELETE FROM accounts WHERE id=? AND family_id=?", (int(p[1]), fid), commit=True)
        await show_accounts(msg, uid, edit=True)
    elif k == "xf":  # перевод: откуда
        await msg.edit_text("Откуда перевести?", reply_markup=acc_buttons("xs"))
    elif k == "xs":  # куда
        await msg.edit_text("Куда перевести?", reply_markup=acc_buttons(f"xt:{p[1]}", exclude=int(p[1])))
    elif k == "xt":
        if own_acc(int(p[1])) and own_acc(int(p[2])):
            ud["pending"] = ("xm", int(p[1]), int(p[2]))
            await msg.reply_text(f"Сумма перевода: {account_name(int(p[1]))} → {account_name(int(p[2]))}")
    elif k == "tu":  # отменить только что записанную операцию
        if tx_visible(int(p[1]), fid, uid):
            q("UPDATE transfers SET tx_id=NULL WHERE tx_id=?", (int(p[1]),), commit=True)
            q("DELETE FROM tx WHERE id=? AND family_id=?", (int(p[1]), fid), commit=True)
        await msg.edit_text("↩️ Операция отменена")
    elif k == "rg":
        await show_bills(msg, uid)
    # --- обязательные платежи ---
    elif k == "rl":
        await show_regular(msg, uid, edit=True)
    elif k == "bl":
        await show_bills(msg, uid, edit=True)
    elif k == "bc":
        await show(bill_card(int(p[1]), fid))
    elif k in ("bp", "bs", "bt", "bn"):
        if not bill_card(int(p[1]), fid):
            return await show(None)
        ud["pending"] = (k, int(p[1]))
        await msg.reply_text({"bp": "Сколько доплатили сейчас?", "bs": "Сколько оплачено всего?",
                              "bt": "Введите новую общую сумму платежа", "bn": "Введите новое название"}[k])
    elif k == "bd":
        await msg.edit_text("Удалить платёж? Уже внесённые оплаты останутся в расходах.", reply_markup=M([[
            B("Да, удалить", callback_data=f"bdy:{p[1]}"), B("Отмена", callback_data=f"bc:{p[1]}")]]))
    elif k == "bdy":
        if q("SELECT 1 FROM bills WHERE id=? AND family_id=?", (int(p[1]), fid), one=True):
            q("UPDATE tx SET bill_id=NULL WHERE bill_id=?", (int(p[1]),), commit=True)
            q("DELETE FROM bills WHERE id=? AND family_id=?", (int(p[1]), fid), commit=True)
        await show_bills(msg, uid, edit=True)
    elif k == "cm":
        await msg.reply_text(compare_text(fid, uid))
    elif k == "ex":
        await do_export(msg, uid, p[1])
    elif k == "fs":
        ud["pending"] = ("find",)
        await msg.reply_text("Что искать? Слово из описания, категория или сумма.")
    # --- откладывание с зарплаты ---
    elif k == "sv":  # «Откладывать»: выбор цели, если их несколько
        tid = int(p[2])
        mid = int(p[3]) if len(p) > 3 else 0
        if not q("SELECT 1 FROM tx WHERE id=? AND family_id=? AND type='i' AND " + VIS, (tid, fid, uid), one=True):
            return await show(None)
        if p[1] == "n":
            await msg.edit_text("Хорошо, в этот раз не откладываем.")
            return await drop(mid)
        goals = q("SELECT id,name FROM goals WHERE family_id=? ORDER BY id", (fid,))
        if len(goals) > 1:
            kb = [[B(f"🎯 {n}", callback_data=f"svg:{tid}:{g}:{mid}")] for g, n in goals]
            kb.append([B("Только на счёт накоплений", callback_data=f"svg:{tid}:0:{mid}")])
            return await msg.edit_text("На какую цель отложить?", reply_markup=M(kb))
        await msg.edit_text(save_from_salary(fid, uid, tid, goals[0][0] if goals else 0))
        await drop(mid)
    elif k == "svg":
        await msg.edit_text(save_from_salary(fid, uid, int(p[1]), int(p[2])))
        await drop(int(p[3]) if len(p) > 3 else 0)
    # --- регулярные платежи ---
    elif k == "rd":
        q("DELETE FROM regular WHERE id=? AND family_id=?", (int(p[1]), fid), commit=True)
        await show_regular(msg, uid, edit=True)
    # --- импорт выписки ---
    elif k == "im":
        data = ud.pop("import", None)
        if p[1] == "n":
            return await msg.edit_text("Импорт отменён")
        if not data:
            return await msg.edit_text("Данные устарели. Отправьте файл выписки ещё раз.")
        scope = "personal" if is_personal(uid) else "shared"
        rows = [(fid, uid, o["type"], o["amount"], o["category"], o["desc"], o["ts"].isoformat(),
                 data["aid"], scope, o["ext"]) for o in data["ops"]]
        con = sqlite3.connect(DB)
        try:
            con.executemany("INSERT INTO tx(family_id,user_id,type,amount,category,note,ts,account_id,scope,ext_id)"
                            " VALUES(?,?,?,?,?,?,?,?,?,?)", rows)
            con.commit()
        finally:
            con.close()
        await msg.edit_text(f"✅ Добавлено операций: {len(rows)}. Счёт: {account_name(data['aid'])}.\n"
                            "Если баланс не совпадает с банком, задайте остаток: 🏦 Счета → ✏️ → «Задать остаток».")


# ---------- Резервная копия и восстановление (только администратор) ----------
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.isdigit()}
REQUIRED_TABLES = {"families", "users", "tx", "goals", "limits"}


async def deny(update):
    await update.message.reply_text(
        f"Команда только для администратора.\nВаш Telegram ID: {update.effective_user.id}\n"
        "Чтобы получить доступ, добавьте этот ID в переменную ADMIN_IDS на хостинге "
        "(несколько ID через запятую) и перезапустите бота.")


async def id_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Ваш Telegram ID: {update.effective_user.id}")


def db_summary(path):
    """Коротко, что лежит в файле базы: чтобы проверить копию до восстановления."""
    try:
        con = sqlite3.connect(path)
        n = con.execute("SELECT COUNT(*) FROM tx").fetchone()[0]
        goals = con.execute("SELECT name, saved FROM goals").fetchall()
        con.close()
    except sqlite3.Error:
        return "содержимое не прочитано"
    return f"операций: {n}; цели: " + (", ".join(f"{g} {fmt(v)}" for g, v in goals) or "нет")


async def backup_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return await deny(update)
    path = os.path.join(tempfile.gettempdir(), f"budget_{datetime.now():%Y-%m-%d_%H-%M}.db")
    src, dst = sqlite3.connect(DB), sqlite3.connect(path)
    src.backup(dst)  # согласованная копия, даже если бот сейчас пишет в базу
    dst.close()
    src.close()
    with open(path, "rb") as f:
        await update.message.reply_document(
            f, filename=os.path.basename(path),
            caption=f"Копия базы на сейчас ({db_summary(path)}). Чтобы восстановить, отправьте /restore и затем этот файл.")
    os.remove(path)


async def restore_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return await deny(update)
    ctx.user_data["pending"] = ("restore",)
    await update.message.reply_text(
        "Отправьте файл базы (.db), который вы получили через /backup.\n"
        "⚠️ Текущие данные будут заменены. Перед заменой бот сохранит их копию на сервере.")


async def do_restore(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return await deny(update)
    ctx.user_data.pop("pending", None)
    doc = update.message.document
    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        return await update.message.reply_text("Файл слишком большой (больше 20 МБ)")
    tmp = os.path.join(tempfile.gettempdir(), "restore_upload.db")
    tg_file = await doc.get_file()
    await tg_file.download_to_drive(tmp)
    try:
        con = sqlite3.connect(tmp)
        ok = con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        con.close()
    except sqlite3.DatabaseError:
        ok, tables = False, set()
    if not ok or not REQUIRED_TABLES <= tables:
        os.remove(tmp)
        return await update.message.reply_text("Это не файл базы бота. Данные не изменены.")
    old = db_summary(DB) if os.path.exists(DB) else "базы не было"
    new = db_summary(tmp)
    if os.path.exists(DB):
        shutil.copy(DB, DB + ".before_restore")
    shutil.copy(tmp, DB)
    os.remove(tmp)
    init_db()
    await update.message.reply_text(f"✅ База восстановлена.\nБыло: {old}\nСтало: {new}", reply_markup=MENU)


def main():
    if not TOKEN:
        raise SystemExit("Не задана переменная окружения BOT_TOKEN")
    init_db()
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("join", join))
    app.add_handler(CommandHandler("goal", goal_cmd))
    app.add_handler(CommandHandler("limit", limit_cmd))
    app.add_handler(CommandHandler("regular", regular_cmd))
    app.add_handler(CommandHandler("saving", saving_cmd))
    app.add_handler(CommandHandler("id", id_cmd))
    app.add_handler(CommandHandler("phrases", phrases_cmd))
    app.add_handler(CommandHandler("help", phrases_cmd))
    app.add_handler(CommandHandler("backup", backup_cmd))
    app.add_handler(CommandHandler("restore", restore_cmd))
    app.add_handler(CommandHandler("summary", summary_cmd))
    app.add_handler(CommandHandler("ask", ask_cmd))
    app.add_handler(CommandHandler("find", find_cmd))
    app.add_handler(CommandHandler("export", export_cmd))
    app.add_handler(CommandHandler("reminder", reminder_cmd))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling()


if __name__ == "__main__":
    main()
