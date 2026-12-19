import os, io, re, csv, json, time, asyncio, base64, shutil, hashlib, calendar, tempfile, sqlite3, secrets, logging, statistics
from datetime import datetime, timedelta

import httpx
try:  # диаграммы необязательны: без matplotlib отчёт придёт текстом
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
except ImportError:
    plt = None
from telegram import (Update, InlineKeyboardButton as B, InlineKeyboardMarkup as M, ReplyKeyboardMarkup, ReplyKeyboardRemove,
                      BotCommand, KeyboardButton, WebAppInfo, MenuButtonWebApp)
from telegram.ext import (Application, CommandHandler, MessageHandler, TypeHandler,
                          CallbackQueryHandler, ContextTypes, filters)

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # иначе в логи попадает токен бота из адреса запроса
TOKEN = os.getenv("BOT_TOKEN")
WEBAPP_URL = (os.getenv("WEBAPP_URL") or "").rstrip("/")  # https-адрес мини-приложения (домен из bothost)
WEB_PORT = int(os.getenv("PORT", "8080"))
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
_MENU_ROWS = [["💸 Расход", "💰 Доход"], ["🏦 Счета", "📊 Отчёты"], ["🎯 Цели", "📋 История"], ["🗓 Планирование", "⚙️ Настройки"]]
if WEBAPP_URL:
    _MENU_ROWS.insert(0, [KeyboardButton("📱 Приложение", web_app=WebAppInfo(url=WEBAPP_URL))])
MENU = ReplyKeyboardMarkup(_MENU_ROWS, resize_keyboard=True)
SECTION_BY_TEXT = {  # нижние кнопки (и кнопки прежних версий) -> раздел
    "💸 Расход": "exp", "💰 Доход": "inc", "🏦 Счета": "acc", "📊 Отчёты": "rep", "🎯 Цели": "goals",
    "📋 История": "hist", "🗓 Планирование": "plan", "⚙️ Настройки": "set",
    "➖ Расход": "exp", "➕ Доход": "inc", "📊 Отчёт": "rep", "💡 Свободно": "free", "⚠️ Лимиты": "lim",
    "🔒 Режим": "set", "👨‍👩‍👧 Семья": "fam"}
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
    ]:
        q(s, commit=True)
    for s in [  # миграции для баз старых версий
        "ALTER TABLE tx ADD COLUMN account_id INTEGER",
        "ALTER TABLE tx ADD COLUMN scope TEXT DEFAULT 'shared'",
        "ALTER TABLE tx ADD COLUMN ext_id TEXT",
        "ALTER TABLE users ADD COLUMN account_id INTEGER",
        "ALTER TABLE users ADD COLUMN personal INTEGER DEFAULT 0",
        "ALTER TABLE families ADD COLUMN save_pct INTEGER DEFAULT 20",
        "ALTER TABLE families ADD COLUMN auto_save INTEGER DEFAULT 0",
        "ALTER TABLE transfers ADD COLUMN tx_id INTEGER",
    ]:
        try:
            q(s, commit=True)
        except sqlite3.OperationalError:
            pass  # колонка уже есть
    for s_ in ["CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)",
               "CREATE TABLE IF NOT EXISTS goal_log(id INTEGER PRIMARY KEY, goal_id INTEGER, amount REAL, ts TEXT)"]:
        q(s_, commit=True)
    for s_ in ["ALTER TABLE users ADD COLUMN name TEXT", "ALTER TABLE users ADD COLUMN remind_hour INTEGER DEFAULT 21",
               "ALTER TABLE users ADD COLUMN last_active INTEGER"]:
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
    "Если денежных операций нет, верни {\"operations\":[]}."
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


async def ai_parse(text):
    """Список операций; [] — операций нет; None — все модели недоступны (нужен запасной разбор)."""
    data = await ai_call(SYSTEM_PROMPT, text)
    return None if data is None else clean_ops(data)


# ---------- Интерфейс: одно сообщение-меню ----------
def nav_kb(rows=None, back=None):
    """Клавиатура экрана: свои кнопки + «Назад» (если задан раздел выше) + «Меню»."""
    rows = [list(r) for r in (rows or [])]
    rows.append(([B("◀️ Назад", callback_data=back)] if back else []) + [B("🏠 Меню", callback_data="m:main")])
    return M(rows)


class Anchor:
    """Сообщение-меню: экран обновляется на месте, чат остаётся чистым."""

    def __init__(self, bot, chat_id, mid):
        self.bot, self.chat_id, self.message_id = bot, chat_id, mid

    async def edit_text(self, text, reply_markup=None, **kw):
        kb = reply_markup or nav_kb()
        try:
            await self.bot.edit_message_text(text, chat_id=self.chat_id, message_id=self.message_id, reply_markup=kb)
        except Exception as e:
            if "not modified" in str(e).lower():
                return
            m = await self.bot.send_message(self.chat_id, text, reply_markup=kb)
            self.message_id = m.message_id

    reply_text = edit_text


async def ask_input(msg, ud, text, pending, back="m:main"):
    """Просит ввести значение прямо в сообщении-меню; ввод пользователя потом удаляется."""
    ud["pending"] = pending
    ud["anchor"] = (msg.chat_id, msg.message_id)
    await msg.edit_text(text, reply_markup=M([[B("Отмена", callback_data=back)]]))


def menu_content(uid):
    fid = family_of(uid)
    now = datetime.now()
    balance = sum(account_balance(a[0]) for a in accounts_of(fid))
    inc, exp, _ = period_sums(fid, uid, now.replace(day=1, hour=0, minute=0, second=0, microsecond=0),
                              now + timedelta(seconds=1))
    text = (f"💼 Финансы\n💳 Баланс: {fmt(balance)}\nЗа месяц: доходы {fmt(inc)}, расходы {fmt(exp)}"
            + ("\nРежим: личные операции (видите только вы)" if is_personal(uid) else "")
            + "\n\nБыстрый ввод: напишите «кофе 250» или «+зарплата 50000»")
    kb = M([[B("💸 Расход", callback_data="m:exp"), B("💰 Доход", callback_data="m:inc")],
            [B("🏦 Счета", callback_data="m:acc"), B("📊 Отчёты", callback_data="m:rep")],
            [B("🎯 Цели", callback_data="m:goals"), B("📋 История", callback_data="m:hist")],
            [B("🗓 Планирование", callback_data="m:plan"), B("⚙️ Настройки", callback_data="m:set")]])
    return text, kb


HELP_TEXT = (
    "❓ Справка\n\n"
    "Ввод: «кофе 250» (расход), «+зарплата 50000» (доход), можно несколько операций сразу.\n"
    "Выписка: отправьте файл (CSV, XLSX, PDF) или скриншот операций.\n\n"
    "Команды:\n"
    "/menu — главное меню\n"
    "/ask вопрос — вопрос по вашим данным\n"
    "/find слово — поиск операции\n"
    "/summary — итоги недели, /summary month — месяца\n"
    "/export — выгрузка в Excel\n"
    "/goal Название СУММА — новая цель\n"
    "/limit Категория СУММА — лимит на месяц\n"
    "/regular Название СУММА ДЕНЬ — регулярный платёж\n"
    "/saving 20 — процент откладывания с зарплаты\n"
    "/reminder 21 — час вечернего напоминания\n"
    "/join КОД — присоединиться к семье")


async def show_settings(msg, uid, edit=True):
    fid = family_of(uid)
    pct = family_pct(fid)
    hour = q("SELECT COALESCE(remind_hour,21) FROM users WHERE user_id=?", (uid,), one=True)[0]
    personal = is_personal(uid)
    text = ("⚙️ Настройки\n"
            f"Режим ввода: {'личные операции (видите только вы)' if personal else 'общие операции (видит вся семья)'}\n"
            f"Откладывание с зарплаты: {f'{pct}%' if pct else 'выключено'}\n"
            f"Вечернее напоминание: {f'{hour}:00' if hour >= 0 else 'выключено'}")
    rows = [[B("👨‍👩‍👧 Перейти на общие" if personal else "🔒 Перейти на личные", callback_data="m:mode")],
            [B("🐷 Откладывание", callback_data="m:sav"), B("🕘 Напоминание", callback_data="m:rem")],
            [B("👨‍👩‍👧 Семья", callback_data="m:fam"), B("❓ Справка", callback_data="m:help")]]
    if uid in ADMIN_IDS:
        rows.append([B("🗄 Резервная копия", callback_data="m:bk")])
    await send(msg, text, nav_kb(rows), edit)


class Capture:
    """Принимает экран и отправляет его новым сообщением, запоминая его (для нижнего меню)."""

    def __init__(self, bot, chat_id):
        self.bot, self.chat_id, self.sent = bot, chat_id, None

    async def reply_text(self, text, reply_markup=None, **kw):
        self.sent = await self.bot.send_message(self.chat_id, text, reply_markup=reply_markup)
        return self.sent

    edit_text = reply_text


async def open_screen(update, ctx, sub):
    """Кнопка нижнего меню: убираем нажатие и прошлый экран, показываем новый раздел."""
    ud = ctx.user_data
    chat = update.effective_chat.id
    prev = ud.pop("screen", None)
    if prev:
        try:
            await ctx.bot.delete_message(prev[0], prev[1])
        except Exception:
            pass
    cap = Capture(ctx.bot, chat)
    await render_section(cap, update.effective_user.id, sub, edit=False)
    if cap.sent is not None:
        ud["screen"] = (chat, cap.sent.message_id)


async def render_section(msg, uid, sub, edit=True):
    fid = family_of(uid)
    if sub == "main":
        text, kb = menu_content(uid)
        await send(msg, text, kb, edit)
    elif sub in ("exp", "inc"):
        cats = EXP if sub == "exp" else INC
        rows = [[B(c, callback_data=f"c:{sub[0]}:{c}") for c in cats[i:i + 2]] for i in range(0, len(cats), 2)]
        await send(msg, ("💸 Расход" if sub == "exp" else "💰 Доход") + ": выберите категорию", nav_kb(rows), edit)
    elif sub == "acc":
        await show_accounts(msg, uid, edit)
    elif sub == "goals":
        await show_goals(msg, uid, edit)
    elif sub == "hist":
        await show_history(msg, uid, edit)
    elif sub == "rep":
        await send(msg, "📊 Отчёты\nВыберите период или раздел. Отчёт с диаграммой придёт отдельным сообщением.",
                   nav_kb([[B("7 дней", callback_data="r:7:7 дней"), B("30 дней", callback_data="r:30:30 дней"),
                            B("Всё время", callback_data="r:0:всё время")],
                           [B("📅 Итоги недели", callback_data="sm:w"), B("📅 Итоги месяца", callback_data="sm:m")],
                           [B("📈 Месяц к месяцу", callback_data="cm:0"), B("🔁 Обязательные", callback_data="rg:0")],
                           [B("📥 Экспорт в Excel", callback_data="m:xl"), B("❓ Задать вопрос", callback_data="aq:0")]]),
                   edit)
    elif sub == "xl":
        await send(msg, "📥 Экспорт в Excel: выберите период", nav_kb([[
            B("30 дней", callback_data="ex:30"), B("Этот месяц", callback_data="ex:m"),
            B("Всё время", callback_data="ex:0")]], back="m:rep"), edit)
    elif sub == "plan":
        await send(msg, "🗓 Планирование", nav_kb([
            [B("💡 Свободно на день", callback_data="m:free"), B("⚠️ Лимиты", callback_data="m:lim")],
            [B("🔁 Регулярные платежи", callback_data="m:reg")]]), edit)
    elif sub == "free":
        await show_free(msg, uid, edit)
    elif sub == "lim":
        await show_limits(msg, uid, edit)
    elif sub == "reg":
        await show_regular(msg, uid, edit)
    elif sub == "set":
        await show_settings(msg, uid, edit)
    elif sub == "mode":
        q("UPDATE users SET personal=1-COALESCE(personal,0) WHERE user_id=?", (uid,), commit=True)
        await show_settings(msg, uid, edit)
    elif sub == "sav":
        await send(msg, f"🐷 Сколько процентов с зарплаты предлагать откладывать? Сейчас: {family_pct(fid)}%",
                   nav_kb([[B(f"{v}%" if v else "Выкл", callback_data=f"sp:{v}") for v in (0, 10, 15, 20, 25, 30)]],
                          back="m:set"), edit)
    elif sub == "rem":
        await send(msg, "🕘 В какое время напоминать, если за день нет записей о тратах?",
                   nav_kb([[B("Выкл", callback_data="rm:-1")] + [B(f"{h}:00", callback_data=f"rm:{h}")
                                                                  for h in (18, 19, 20, 21, 22)]], back="m:set"), edit)
    elif sub == "fam":
        await show_family(msg, uid, edit)
    elif sub == "help":
        await send(msg, HELP_TEXT, nav_kb(back="m:set"), edit)
    elif sub == "bk" and uid in ADMIN_IDS:
        await send(msg, "🗄 Резервная копия базы\nКопия приходит автоматически раз в неделю (воскресенье, 10:00).\n"
                        "Восстановить из файла: команда /restore.",
                   nav_kb([[B("Скачать копию сейчас", callback_data="bk:0")]], back="m:set"), edit)


async def menu_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    family_of(update.effective_user.id)
    touch_user(update)
    await open_screen(update, ctx, "main")
    await cleanup_messages(update.message)


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    fid = family_of(uid)
    touch_user(update)
    code = q("SELECT code FROM families WHERE id=?", (fid,), one=True)[0]
    text, _ = menu_content(uid)
    await update.message.reply_text(text + f"\n\nКод семьи: {code}. Пригласить близких: /join {code}",
                                    reply_markup=MENU)
    await cleanup_messages(update.message)


# ---------- Регулярные платежи: добавление и изменение ----------
REG_RE = re.compile(r"(.+?)\s+(\d+(?:[.,]\d+)?)\s+(\d{1,2})(?:\s+(.+))?$")


def add_regular(uid, fid, name, amount, day, catname=None):
    cat = next((c for c in EXP if catname and c.lower() == catname.strip().lower()), None) \
        or keyword_category(name, EXP) or "Другое"
    now = datetime.now()
    passed = now.day >= min(day, calendar.monthrange(now.year, now.month)[1])
    rid = q_insert("INSERT INTO regular(family_id,user_id,name,amount,day,category,account_id,last_month)"
                   " VALUES(?,?,?,?,?,?,?,?)",
                   (fid, uid, name[:40], amount, day, cat, active_account(uid, fid),
                    now.strftime("%Y-%m") if passed else None))
    return rid, cat, passed


def regular_card(rid, fid):
    r = q("SELECT name,amount,day,category,account_id,last_month FROM regular WHERE id=? AND family_id=?",
          (rid, fid), one=True)
    if not r:
        return None
    name, amount, day, cat, aid, last = r
    done = last == datetime.now().strftime("%Y-%m")
    text = (f"🔁 {name}\nСумма: {fmt(amount)}\nДень месяца: {day}\nКатегория: {cat}\nСчёт: {account_name(aid)}\n"
            f"В этом месяце: {'дата платежа прошла' if done else 'ещё впереди'}\n\n"
            "Изменения действуют на будущие записи, уже записанные платежи остаются.")
    kb = nav_kb([[B("✏️ Сумма", callback_data=f"rea:{rid}"), B("📅 День", callback_data=f"red:{rid}")],
                 [B("📝 Название", callback_data=f"ren:{rid}"), B("🏷 Категория", callback_data=f"rec:{rid}")],
                 [B("🏦 Счёт", callback_data=f"reb:{rid}"), B("🗑 Удалить", callback_data=f"rx:{rid}")]],
                back="m:reg")
    return text, kb


async def show_regular(msg, uid, edit=False):
    fid = family_of(uid)
    apply_regular(fid)
    rows = q("SELECT id,name,amount,day FROM regular WHERE family_id=? ORDER BY day", (fid,))
    buttons = [[B(f"{n} · {fmt(a)} · {d}-го", callback_data=f"re:{i}")] for i, n, a, d in rows]
    buttons.append([B("➕ Добавить платёж", callback_data="radd:0")])
    if not rows:
        text = ("🔁 Регулярные платежи\nПока пусто. Сюда можно добавить аренду, интернет, подписки и другие "
                "обязательные траты: они будут записываться сами в нужный день.")
    else:
        total, left, lines = regular_totals(fid)
        text = (f"🔁 Регулярные платежи\nВсего в месяц: {fmt(total)}, осталось заплатить: {fmt(left)}\n\n"
                + "\n".join(lines) + "\n\nНажмите на платёж, чтобы изменить или удалить его.")
    await send(msg, text, nav_kb(buttons, back="m:plan"), edit)


async def regular_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    fid = family_of(uid)
    if not ctx.args:
        return await show_regular(update.message, uid)
    m = REG_RE.match(" ".join(ctx.args))
    if not m or not 1 <= int(m.group(3)) <= 31:
        return await update.message.reply_text(
            "Используйте: /regular Название СУММА ДЕНЬ [Категория]\nНапример: /regular Аренда 30000 5 Дом")
    rid, cat, passed = add_regular(uid, fid, m.group(1), float(m.group(2).replace(",", ".")), int(m.group(3)), m.group(4))
    card = regular_card(rid, fid)
    await update.message.reply_text(card[0] + ("\n\nВ этом месяце дата уже прошла, первая запись будет в следующем."
                                               if passed else ""), reply_markup=card[1])


# ---------- Операции ----------
async def add_tx(update, ctx, typ, amount, cat, note="", target=None):
    uid = update.effective_user.id
    fid = family_of(uid)
    aid = active_account(uid, fid)
    scope = "personal" if is_personal(uid) else "shared"
    tid = q_insert("INSERT INTO tx(family_id,user_id,type,amount,category,note,ts,account_id,scope)"
                   " VALUES(?,?,?,?,?,?,?,?,?)",
                   (fid, uid, typ, amount, cat, note, datetime.now().isoformat(), aid, scope))
    text = (("🔒 Личная операция\n" if scope == "personal" else "")
            + f"✅ Записано: {'доход' if typ == 'i' else 'расход'} {fmt(amount)} · {cat}"
            + (f" ({note})" if note else "") + f"\nСчёт: {account_name(aid)}")
    db = day_budget(fid, uid) if typ == "e" else None
    if db:
        text += (f"\n\n📆 Осталось на сегодня: {fmt(db['left'])} из {fmt(db['avail'])}" if db["left"] >= 0
                 else f"\n\n📆 Перерасход сегодня: {fmt(-db['left'])}")
    rows = [[B("✏️ Изменить", callback_data=f"t:{tid}"), B("↩️ Отменить", callback_data=f"tu:{tid}")]]
    auto = typ == "i" and (q("SELECT COALESCE(auto_save,0) FROM families WHERE id=?", (fid,), one=True) or [0])[0]
    if auto and family_pct(fid) > 0 and q("SELECT kind FROM accounts WHERE id=?", (aid,), one=True)[0] != "savings":
        text += "\n\n🐷 " + save_from_salary(fid, uid, tid, 0)  # галочка «откладывать автоматически» включена
    elif typ == "i" and cat == "Зарплата":
        pct = family_pct(fid)
        kind = q("SELECT kind FROM accounts WHERE id=?", (aid,), one=True)[0]
        if pct > 0 and kind != "savings":
            part = round(amount * pct / 100, 2)
            text += f"\n\nС зарплаты стоит отложить {pct}%: {fmt(part)}. Отложить в накопления?"
            rows.insert(0, [B(f"✅ Отложить {fmt(part)}", callback_data=f"sv:y:{tid}:0"),
                            B("Не откладывать", callback_data=f"sv:n:{tid}:0")])
    rows.append([B("➕ Ещё расход" if typ == "e" else "➕ Ещё доход", callback_data="m:exp" if typ == "e" else "m:inc"),
                 B("Меню", callback_data="m:main")])
    if target is not None:
        await target.edit_text(text, reply_markup=M(rows))
    else:
        await update.message.reply_text(text, reply_markup=M(rows))
    if typ == "e" and scope == "shared":
        await check_limit(ctx, fid, cat, amount)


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
    await update.message.reply_text(f"Цель «{m.group(1)}» создана", reply_markup=MENU)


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
    await update.message.reply_text(f"Лимит «{cat}»: {fmt(amount)} в месяц")


# ---------- Экраны ----------
async def show_limits(msg, uid, edit=False):
    fid = family_of(uid)
    rows = q("SELECT category, amount FROM limits WHERE family_id=?", (fid,))
    if not rows:
        text = "Лимитов нет.\nЗадать: /limit Еда 20000"
    else:
        lines = []
        for cat, lim in rows:
            s = spent_month(fid, cat)
            lines.append(("🚨 " if s >= lim else "✅ ") + f"{cat}: {fmt(s)} из {fmt(lim)} ({s / lim:.0%})" + (", превышен" if s >= lim else ""))
        text = "⚠️ Лимиты на месяц\n" + "\n".join(lines) + "\n\nЗадать или изменить: /limit Еда 20000\nУбрать: /limit Еда 0"
    await send(msg, text, nav_kb(back="m:plan"), edit)


async def show_goals(msg, uid, edit=False):
    fid = family_of(uid)
    rows = q("SELECT id,name,target,saved FROM goals WHERE family_id=?", (fid,))
    if not rows:
        text, kb = "Целей нет.\nСоздать: /goal Отпуск 150000", nav_kb()
    else:
        lines, kbl = [], []
        for gid, name, target, saved in rows:
            p = min(saved / target, 1) if target else 0
            bar = "█" * int(p * 10) + "░" * (10 - int(p * 10))
            fc = goal_forecast(gid, target, saved)
            lines.append(f"{name}\n{bar} {p:.0%}\n{fmt(saved)} из {fmt(target)}" + (f"\nПрогноз: {fc}" if fc else ""))
            kbl.append([B(f"➕ Пополнить «{name}»", callback_data=f"g:{gid}"), B("✏️ Изменить", callback_data=f"ge:{gid}")])
        text, kb = "🎯 Цели\n\n" + "\n\n".join(lines) + "\n\nНовая цель: /goal Название СУММА", nav_kb(kbl)
    await send(msg, text, kb, edit)


async def show_family(msg, uid, edit=False):
    fid = family_of(uid)
    code = q("SELECT code FROM families WHERE id=?", (fid,), one=True)[0]
    n = q("SELECT COUNT(*) FROM users WHERE family_id=?", (fid,), one=True)[0]
    names = ", ".join(user_name(u) for (u,) in q("SELECT user_id FROM users WHERE family_id=?", (fid,)))
    await send(msg, f"👨‍👩‍👧 Семья\nУчастников: {n} ({names})\nКод семьи: {code}\n"
                    f"Чтобы пригласить, пусть близкий напишет боту: /join {code}", nav_kb(back="m:set"), edit)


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
    text = (f"{label}\nДоходы: {fmt(inc)}\nРасходы: {fmt(exp)}\nИтого: {fmt(inc - exp)}\n"
            f"Баланс счетов: {fmt(balance)}\nНакоплено в целях: {fmt(saved)}\n\n"
            + "\n".join(f"{c}: {fmt(s)}" for c, s in cats))
    text += regular_block(fid) + person_block(fid, since)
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
KIND_ICON = {"cash": "", "card": "", "savings": ""}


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
    lines, rows, total = [], [], 0
    for aid, name, kind, _ in accounts_of(fid):
        bal = account_balance(aid)
        total += bal
        lines.append(f"{name}: {fmt(bal)}")
        rows.append([B(("✅ " if aid == active else "") + name, callback_data=f"as:{aid}"),
                     B("✏️", callback_data=f"ae:{aid}")])
    rows.append([B("➕ Добавить счёт", callback_data="an:0"), B("🔁 Перевод", callback_data="xf:0")])
    text = ("🏦 Счета\n" + "\n".join(lines) + f"\n\nОбщий баланс: {fmt(total)}\n"
            f"Операции записываются на счёт: {account_name(active)}\nНажмите на название, чтобы выбрать другой счёт.")
    await send(msg, text, nav_kb(rows), edit)


def account_card(aid, fid):
    r = q("SELECT name,kind FROM accounts WHERE id=? AND family_id=?", (aid, fid), one=True)
    if not r:
        return None
    text = f"🏦 Счёт «{r[0]}»\nБаланс: {fmt(account_balance(aid))}"
    kb = nav_kb([[B("💰 Задать остаток", callback_data=f"ab:{aid}"), B("📝 Название", callback_data=f"ar:{aid}")],
                 [B("🗑 Удалить", callback_data=f"ad:{aid}")]], back="al:0")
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
    lines = [f"{n} · {fmt(a)} · {d}-го " + ("оплачено" if lm == ym else "ещё предстоит") for n, a, d, lm in rows]
    return total, left, lines


def regular_block(fid):
    total, left, lines = regular_totals(fid)
    if not lines:
        return ""
    return f"\n\nОбязательные траты: {fmt(total)} в месяц, осталось заплатить {fmt(left)}"


# ---------- Откладывание с зарплаты ----------
def family_pct(fid):
    r = q("SELECT COALESCE(save_pct,20) FROM families WHERE id=?", (fid,), one=True)
    return r[0] if r else 20


def day_budget(fid, uid):
    """Лимит на день (режим «Ежедневно»): (доход за смену × дни дохода в месяце − откладывание − платежи − лимиты) / дней."""
    try:
        r = q("SELECT mode,basis,manual FROM app_plan WHERE family_id=?", (fid,), one=True)
    except sqlite3.OperationalError:
        return None
    if not r or r[0] != "daily":
        return None
    _, basis, manual = r
    now = datetime.now()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    dim = calendar.monthrange(now.year, now.month)[1]
    if manual is not None:
        inc_day = manual
    else:
        vals = [v for _, v in q("SELECT substr(ts,1,10), SUM(amount) FROM tx WHERE family_id=? AND type='i'"
                                " AND category IN ('Зарплата','Подработка') AND ts>=? AND " + VIS + " GROUP BY 1",
                                (fid, (today - timedelta(days=60)).isoformat(), uid))]  # как shift_avg в miniapp.py
        if not vals:
            return None
        inc_day = min(vals) if basis == "min" else statistics.mean(vals) if basis == "mean" else statistics.median(vals)
    inc_days = dim / 2  # график 4/4: доход бывает примерно в половине дней месяца
    income_m = inc_day * inc_days
    save = income_m * family_pct(fid) / 100
    ym = now.strftime("%Y-%m")
    lims = dict(q("SELECT category, amount FROM limits WHERE family_id=?", (fid,)))
    cat_sql = f" AND category NOT IN ({','.join('?' * len(lims))})" if lims else ""

    def spent_between(a, b):  # траты вне платежей и категорий с лимитом за [a, b)
        return q("SELECT COALESCE(SUM(amount),0) FROM tx WHERE family_id=? AND type='e' AND ts>=? AND ts<?"
                 " AND app_bill_id IS NULL" + cat_sql + " AND " + VIS,
                 (fid, a.isoformat(), b.isoformat(), *lims, uid), one=True)[0]
    try:
        bills = (q("SELECT COALESCE(SUM(total),0) FROM app_bills WHERE family_id=? AND ym=? AND COALESCE(daily,0)=0",
                   (fid, ym), one=True)[0]
                 + dim * q("SELECT COALESCE(SUM(daily),0) FROM app_bills WHERE family_id=? AND COALESCE(daily,0)>0",
                           (fid,), one=True)[0])
        spent = spent_between(today, today + timedelta(days=1))
    except sqlite3.OperationalError:
        return None  # таблиц мини-приложения ещё нет
    limits = sum(lims.values())
    day = (income_m - save - bills - limits) / dim
    # остаток дня переносится на следующий, перерасход вычитается; копим с даты старта, но не раньше 1-го числа
    key = f"carry_from:{fid}"
    cf = meta_get(key)
    if not cf:
        cf = today.strftime("%Y-%m-%d")
        meta_set(key, cf)
    start = max(today.replace(day=1), datetime.strptime(cf, "%Y-%m-%d"))
    days_before = (today - start).days
    carry = day * days_before - spent_between(start, today) if days_before > 0 else 0
    avail = day + carry
    return {"day": round(day), "carry": round(carry), "avail": round(avail), "left": round(avail - spent),
            "spent": round(spent), "income_m": round(income_m), "inc_day": round(inc_day), "inc_days": round(inc_days, 1),
            "save": round(save), "bills": round(bills), "limits": round(limits), "dim": dim}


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
        return "Уже отложено "
    sav = savings_account(fid)
    if r[1] == sav:
        return "Зарплата уже пришла на накопительный счёт, переводить не нужно."
    pct = family_pct(fid)
    amt = round(r[0] * pct / 100, 2)
    q_insert("INSERT INTO transfers(family_id,from_acc,to_acc,amount,ts,tx_id) VALUES(?,?,?,?,?,?)",
             (fid, r[1], sav, amt, datetime.now().isoformat(), tid))
    text = f"Отложено {fmt(amt)} ({pct}%): {account_name(r[1])} → {account_name(sav)}\n"
    g = q("SELECT name,target,saved FROM goals WHERE id=? AND family_id=?", (goal_id, fid), one=True) if goal_id else None
    if g:
        q("UPDATE goals SET saved=saved+? WHERE id=?", (amt, goal_id), commit=True)
        goal_log_add(goal_id, amt)
        text += f"{g[0]}: {fmt(g[2] + amt)} из {fmt(g[1])}\n"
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
async def show_free(msg, uid, edit=False):
    fid = family_of(uid)
    apply_regular(fid)
    now = datetime.now()
    ym = now.strftime("%Y-%m")
    days_left = calendar.monthrange(now.year, now.month)[1] - now.day + 1
    liquid = sum(account_balance(a[0]) for a in accounts_of(fid) if a[2] != "savings")
    reg = q("SELECT amount, category FROM regular WHERE family_id=? AND (last_month IS NULL OR last_month!=?)",
            (fid, ym))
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
        lines.append(f"минус регулярные до конца месяца: {fmt(upcoming)}")
    if reserve:
        lines.append(f"минус остатки по лимитам (зарезервированы): {fmt(reserve)}")
    lines.append(f"Свободно до конца месяца: {fmt(free)}")
    head = (f"💡 Свободно на день: {fmt(free / days_left)}" if free > 0
            else f"💡 Свободных денег нет, не хватает {fmt(-free)}")
    await send(msg, head + f"\nОсталось дней в месяце: {days_left} (с сегодняшним)\n\n" + "\n".join(lines),
               nav_kb(back="m:plan"), edit)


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
        return "цель достигнута "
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
    lines = [f"Месяц к месяцу (с 1 по {now.day} число)",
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
        return await msg.reply_text(f"{what} · {period}\nОпераций не найдено.")
    inc = sum(a for t, a, *_ in found if t == "i")
    exp = sum(a for t, a, *_ in found if t == "e")
    lines = [f"{what} · {period}", f"Найдено операций: {len(found)}"]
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
        return await msg.reply_text(f"По запросу «{query}» ничего не найдено.", reply_markup=nav_kb(back="h:0"))
    kb = nav_kb([[B(f"{'+' if t == 'i' else '−'}{fmt(a)} · {c} · {datetime.fromisoformat(ts):%d.%m.%y}"
                    + (f" · {n[:15]}" if n else "") + (" · личная" if s == "personal" else ""),
                    callback_data=f"t:{i}")] for i, t, a, c, n, ts, s in found[:15]], back="h:0")
    await msg.reply_text(f"Найдено: {len(found)}" + (" (показаны 15 последних)" if len(found) > 15 else "")
                         + ". Нажмите на операцию, чтобы изменить или удалить.", reply_markup=kb)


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
        await msg.reply_document(buf, filename=name + ".xlsx", caption=f"Операций: {len(data)}")
    except ImportError:  # без openpyxl — CSV, который открывается в Excel
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(header)
        for r in data:
            w.writerow([str(x).replace(".", ",") if isinstance(x, float) else x for x in r])
        await msg.reply_document(io.BytesIO(buf.getvalue().encode("utf-8-sig")), filename=name + ".csv",
                                 caption=f"Операций: {len(data)} (CSV, открывается в Excel)")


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
        f"Напомню в {r}:00, если за день не будет записано ни одной траты." if r >= 0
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
    text = (f"Нашёл {len(new)} новых операций ({new[0]['ts']:%d.%m.%Y} – {new[-1]['ts']:%d.%m.%Y})\n"
            f"Расходы: {fmt(exp)}\nДоходы: {fmt(inc)}\n"
            + (f"Пропущено дублей: {len(ops) - len(new)}\n" if len(ops) != len(new) else "")
            + "\n" + "\n".join(rows) + (f"\n… и ещё {len(new) - 12}" if len(new) > 12 else "")
            + f"\n\nСчёт: {account_name(aid)}" + (" · личные" if is_personal(uid) else "")
            + ("\nРаспознано нейросетью, сверьте суммы с банком." if image else "")
            + "\nПереводы между своими счетами могут считаться доходом или расходом, их потом можно удалить в «История».\n"
              "Файл из чата я удалил.")
    await update.message.reply_text(text, reply_markup=M([[
        B(f"Добавить {len(new)}", callback_data="im:y"), B("Отмена", callback_data="im:n")]]))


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
    wait = await update.message.reply_text("Разбираю…")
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
    wait = await update.message.reply_text("Читаю скриншот…")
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
    await bill_reminders(app, now)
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


async def bill_reminders(app, now):
    """Напоминания об обязательных платежах из мини-приложения: за 1 день и в день списания (с 9:00), всей семье."""
    if now.hour < 9:
        return
    ym = now.strftime("%Y-%m")
    last_day = calendar.monthrange(now.year, now.month)[1]
    try:
        rows = q("SELECT id,family_id,name,total,COALESCE(prepaid,0),due_day,last_notified,grp FROM app_bills"
                 " WHERE ym=? AND due_day IS NOT NULL AND COALESCE(notify,1)=1", (ym,))
    except sqlite3.OperationalError:
        return  # мини-приложение ещё не создало таблицу
    for bid, fid, name, total, prepaid, due, last, grp in rows:
        if grp:
            name = f"{grp} → {name}"
        left = total - prepaid - q("SELECT COALESCE(SUM(amount),0) FROM tx WHERE app_bill_id=? AND type='e'",
                                   (bid,), one=True)[0]
        left_days = min(due, last_day) - now.day
        if left <= 0.005 or left_days not in (0, 1):
            continue
        mark = f"{ym}:{left_days}"
        if last == mark or (last and last.endswith(":0") and left_days == 1):
            continue
        q("UPDATE app_bills SET last_notified=? WHERE id=?", (mark, bid), commit=True)
        text = (f"🔔 Сегодня списание: {name}\nОсталось заплатить {fmt(left)}" if left_days == 0
                else f"🔔 Завтра списание: {name}\nОсталось заплатить {fmt(left)}")
        for (u,) in q("SELECT user_id FROM users WHERE family_id=?", (fid,)):
            try:
                await app.bot.send_message(u, text)
            except Exception:
                logging.warning("платёж: напоминание не отправлено %s", u)


async def scheduler(app):
    await asyncio.sleep(10)
    while True:
        try:
            await run_jobs(app)
        except Exception:
            logging.exception("планировщик")
        await asyncio.sleep(60)


COMMANDS = [("menu", "Главное меню"), ("ask", "Вопрос по вашим данным"), ("find", "Поиск операции"),
            ("summary", "Итоги недели или месяца"), ("export", "Выгрузка в Excel"), ("goal", "Новая цель"),
            ("limit", "Лимит на категорию"), ("regular", "Регулярные платежи"), ("saving", "Процент откладывания"),
            ("reminder", "Вечернее напоминание"), ("join", "Присоединиться к семье")]


async def post_init(app):
    try:
        await app.bot.set_my_commands([BotCommand(c, d) for c, d in COMMANDS])
    except Exception:
        logging.warning("не удалось задать список команд")
    app.bot_data["scheduler"] = asyncio.create_task(scheduler(app))
    if WEBAPP_URL:  # мини-приложение: веб-сервер в этом же процессе + кнопка меню у бота
        try:
            import miniapp
            deps = dict(q=q, q_insert=q_insert, family_of=family_of, accounts_of=accounts_of,
                        account_balance=account_balance, active_account=active_account,
                        is_personal=is_personal, VIS=VIS, EXP=EXP, INC=INC,
                        savings_account=savings_account, family_pct=family_pct,
                        day_budget=day_budget)
            app.bot_data["web"] = await miniapp.start_server(TOKEN, deps, WEB_PORT)
            await app.bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Финансы", web_app=WebAppInfo(url=WEBAPP_URL)))
            logging.info("мини-приложение запущено на порту %s", WEB_PORT)
        except Exception:
            logging.exception("не удалось запустить мини-приложение")


# ---------- Редактирование ----------
def tx_visible(tid, fid, uid):
    return q("SELECT 1 FROM tx WHERE id=? AND family_id=? AND " + VIS, (tid, fid, uid), one=True) is not None


def tx_card(tid, fid, uid):
    r = q("SELECT type,amount,category,note,ts,account_id,scope,user_id FROM tx "
          "WHERE id=? AND family_id=? AND " + VIS, (tid, fid, uid), one=True)
    if not r:
        return None
    typ, amount, cat, note, ts, aid, scope, owner = r
    text = (f"{'💰 Доход' if typ == 'i' else '💸 Расход'}" + (" (личная операция)" if scope == "personal" else "")
            + f"\nСумма: {fmt(amount)}\nКатегория: {cat}\n"
            + (f"Комментарий: {note}\n" if note else "")
            + f"Счёт: {account_name(aid)}\nДата: {datetime.fromisoformat(ts):%d.%m.%Y %H:%M}")
    row2 = [B("🏦 Счёт", callback_data=f"tb:{tid}")]
    if owner == uid:
        row2.append(B("👨‍👩‍👧 Сделать общей" if scope == "personal" else "🔒 Сделать личной", callback_data=f"ts:{tid}"))
    kb = nav_kb([[B("✏️ Сумма", callback_data=f"ta:{tid}"), B("🏷 Категория", callback_data=f"tk:{tid}")],
                 row2, [B("🗑 Удалить", callback_data=f"td:{tid}")]], back="h:0")
    return text, kb


async def show_history(msg, uid, edit=False):
    fid = family_of(uid)
    rows = q("SELECT id,type,amount,category,ts,scope FROM tx WHERE family_id=? AND " + VIS
             + " ORDER BY ts DESC, id DESC LIMIT 10", (fid, uid))
    if not rows:
        text, kb = "История\nОпераций пока нет.", nav_kb()
    else:
        text = "📋 История: последние операции\nНажмите на операцию, чтобы изменить или удалить."
        buttons = [[B(f"{'+' if t == 'i' else '−'}{fmt(a)} · {c} · {datetime.fromisoformat(ts):%d.%m}"
                      + (" · личная" if s == "personal" else ""), callback_data=f"t:{i}")]
                   for i, t, a, c, ts, s in rows]
        buttons.append([B("🔎 Поиск", callback_data="fs:0")])
        kb = nav_kb(buttons)
    await send(msg, text, kb, edit)


def goal_card(gid, fid):
    r = q("SELECT name,target,saved FROM goals WHERE id=? AND family_id=?", (gid, fid), one=True)
    if not r:
        return None
    name, target, saved = r
    fc = goal_forecast(gid, target, saved)
    text = f"🎯 Цель «{name}»\nЦель: {fmt(target)}\nНакоплено: {fmt(saved)}" + (f"\nПрогноз: {fc}" if fc else "")
    kb = nav_kb([[B("🎯 Сумма цели", callback_data=f"gt:{gid}"), B("💰 Накоплено", callback_data=f"gs:{gid}")],
                 [B("📝 Название", callback_data=f"gn:{gid}"), B("🗑 Удалить", callback_data=f"gd:{gid}")]], back="gl:0")
    return text, kb


# ---------- Роутинг ----------


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    ud = ctx.user_data
    uid = update.effective_user.id
    fid = family_of(uid)
    touch_user(update)
    apply_regular(fid)

    if text in SECTION_BY_TEXT or text.lower() in ("меню", "menu"):
        ud.pop("pending", None)
        ud.pop("anchor", None)
        await cleanup_messages(update.message)  # убираем нажатие из чата
        return await open_screen(update, ctx, SECTION_BY_TEXT.get(text, "main"))

    pending = ud.pop("pending", None)
    anchor = ud.pop("anchor", None)
    if pending:
        kind = pending[0]
        target = Anchor(ctx.bot, *anchor) if anchor else update.message
        if anchor:
            await cleanup_messages(update.message)  # убираем ввод из чата

        async def retry(prompt):
            ud["pending"], ud["anchor"] = pending, anchor
            await target.edit_text(prompt, reply_markup=M([[B("Отмена", callback_data="m:main")]])) if anchor \
                else await update.message.reply_text(prompt)

        if kind == "restore":
            return await update.message.reply_text("Жду файл базы (.db), а не текст. Запустите /restore заново.")
        if kind == "find":
            return await show_found(target, uid, text)
        if kind == "ask":
            return await answer_question(target, uid, text)
        if kind == "gn":  # новое название цели
            q("UPDATE goals SET name=? WHERE id=? AND family_id=?", (text[:40], pending[1], fid), commit=True)
            return await show_goals(target, uid)
        if kind == "ar":  # новое название счёта
            q("UPDATE accounts SET name=? WHERE id=? AND family_id=?", (text[:30], pending[1], fid), commit=True)
            return await show_accounts(target, uid)
        if kind == "an":  # новый счёт: «Название [остаток]»
            m = re.match(r"(.+?)\s+(-?\d+(?:[.,]\d+)?)$", text)
            name, opening = (m.group(1), float(m.group(2).replace(",", "."))) if m else (text, 0.0)
            q("INSERT INTO accounts(family_id,name,kind,opening) VALUES(?,?,?,?)",
              (fid, name[:30], guess_kind(name), opening), commit=True)
            return await show_accounts(target, uid)
        if kind == "radd":  # новый регулярный платёж: «Название СУММА ДЕНЬ [Категория]»
            m = REG_RE.match(text)
            if not m or not 1 <= int(m.group(3)) <= 31:
                return await retry("Не понял. Напишите название, сумму и день месяца.\nНапример: Аренда 30000 5 Дом")
            rid, cat, passed = add_regular(uid, fid, m.group(1), float(m.group(2).replace(",", ".")),
                                           int(m.group(3)), m.group(4))
            card = regular_card(rid, fid)
            return await target.edit_text(card[0] + ("\n\nВ этом месяце дата уже прошла, первая запись будет в следующем."
                                                     if passed else ""), reply_markup=card[1])
        if kind == "ren":  # новое название регулярного платежа
            q("UPDATE regular SET name=? WHERE id=? AND family_id=?", (text[:40], pending[1], fid), commit=True)
            card = regular_card(pending[1], fid)
            return await target.edit_text(card[0], reply_markup=card[1]) if card else await show_regular(target, uid)
        if kind == "red":  # новый день месяца
            d = parse_amount(text)
            if d is None or d != int(d) or not 1 <= d <= 31:
                return await retry("Введите день месяца числом от 1 до 31")
            q("UPDATE regular SET day=? WHERE id=? AND family_id=?", (int(d), pending[1], fid), commit=True)
            card = regular_card(pending[1], fid)
            return await target.edit_text(card[0], reply_markup=card[1]) if card else await show_regular(target, uid)
        amount = parse_amount(text)
        if amount is None or (amount <= 0 and kind in ("ta", "gt", "xm", "rea")):
            return await retry("Введите сумму числом, например 250")
        if kind == "g":  # пополнить цель
            q("UPDATE goals SET saved=saved+? WHERE id=? AND family_id=?", (amount, pending[1], fid), commit=True)
            goal_log_add(pending[1], amount)
            return await show_goals(target, uid)
        if kind in ("gt", "gs"):  # изменить сумму цели / накоплено
            col = "target" if kind == "gt" else "saved"
            q(f"UPDATE goals SET {col}=? WHERE id=? AND family_id=?", (amount, pending[1], fid), commit=True)
            card = goal_card(pending[1], fid)
            return await target.edit_text(card[0], reply_markup=card[1]) if card else await show_goals(target, uid)
        if kind == "ta":  # изменить сумму операции
            if not tx_visible(pending[1], fid, uid):
                return await target.edit_text("Операция не найдена")
            q("UPDATE tx SET amount=? WHERE id=? AND family_id=?", (amount, pending[1], fid), commit=True)
            card = tx_card(pending[1], fid, uid)
            return await target.edit_text(card[0], reply_markup=card[1])
        if kind == "rea":  # новая сумма регулярного платежа
            q("UPDATE regular SET amount=? WHERE id=? AND family_id=?", (amount, pending[1], fid), commit=True)
            card = regular_card(pending[1], fid)
            return await target.edit_text(card[0], reply_markup=card[1]) if card else await show_regular(target, uid)
        if kind == "ab":  # задать фактический остаток счёта
            cur = account_balance(pending[1])
            q("UPDATE accounts SET opening=opening+? WHERE id=? AND family_id=?",
              (amount - cur, pending[1], fid), commit=True)
            return await show_accounts(target, uid)
        if kind == "xm":  # перевод между счетами
            _, a, b = pending
            q_insert("INSERT INTO transfers(family_id,from_acc,to_acc,amount,ts) VALUES(?,?,?,?,?)",
                     (fid, a, b, amount, datetime.now().isoformat()))
            return await show_accounts(target, uid)
        _, typ, cat = pending  # новая операция через меню
        note = re.sub(r"\d+(?:[.,]\d+)?", "", text).strip()
        return await add_tx(update, ctx, typ, amount, cat, note, target=target if anchor else None)

    if text.endswith("?") or text.lower().startswith("сколько"):
        return await answer_question(update.message, uid, text)

    ops = await ai_parse(text)
    if ops is None:  # нейросеть недоступна или лимиты кончились -> разбор по ключевым словам
        parsed = parse_quick(text)
        ops = [{"type": parsed[0], "amount": parsed[1], "category": parsed[2], "note": parsed[3]}] if parsed else []
    if not ops:
        return await update.message.reply_text(
            "Не нашёл операцию. Пример: «кофе 250» или «+зарплата 50000».\nГлавное меню: /menu")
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
    ud.pop("pending", None)  # любое нажатие кнопки отменяет незавершённый ввод
    ud.pop("anchor", None)
    ud["screen"] = (msg.chat_id, msg.message_id)  # текущий экран: его заменит кнопка нижнего меню

    async def show(card):
        if card:
            await msg.edit_text(card[0], reply_markup=card[1])
        else:
            await msg.edit_text("Не найдено (возможно, уже удалено).", reply_markup=nav_kb())

    def own_acc(aid):
        return q("SELECT 1 FROM accounts WHERE id=? AND family_id=?", (aid, fid), one=True) is not None

    def acc_rows(prefix, exclude=None):
        return [[B(nm, callback_data=f"{prefix}:{i}")] for i, nm, kd, _ in accounts_of(fid) if i != exclude]

    # --- меню и разделы ---
    if k == "m":
        await render_section(msg, uid, p[1], edit=True)
    elif k == "sp":
        q("UPDATE families SET save_pct=? WHERE id=?", (int(p[1]), fid), commit=True)
        await show_settings(msg, uid)
    elif k == "rm":
        q("UPDATE users SET remind_hour=? WHERE user_id=?", (int(p[1]), uid), commit=True)
        await show_settings(msg, uid)
    elif k == "bk":
        if uid in ADMIN_IDS:
            path = make_backup_file()
            with open(path, "rb") as f:
                await msg.reply_document(f, filename=os.path.basename(path),
                                         caption=f"🗄 Копия базы ({db_summary(path)}). Восстановить: /restore")
            os.remove(path)
    elif k == "sm":  # итоги недели / месяца на месте
        end = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        days = 30 if p[1] == "m" else 7
        text = period_summary(fid, uid, end - timedelta(days=days), end, "Итоги месяца" if days == 30 else "Итоги недели")
        await msg.edit_text(text or "За этот период операций нет.", reply_markup=nav_kb(back="m:rep"))
    elif k == "aq":
        await ask_input(msg, ud, "Напишите вопрос о своих финансах.\nНапример: сколько ушло на такси за осень?",
                        ("ask",), back="m:rep")
    elif k == "c":  # выбрана категория новой операции
        await ask_input(msg, ud, f"{'Расход' if p[1] == 'e' else 'Доход'}: {p[2]}\n"
                                 "Введите сумму, можно с комментарием, например: 250 кофе",
                        ("c", p[1], p[2]), back="m:exp" if p[1] == "e" else "m:inc")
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
        await ask_input(msg, ud, "Введите новую сумму", ("ta", int(p[1])), back=f"t:{p[1]}")
    elif k == "tk":
        r = q("SELECT type FROM tx WHERE id=? AND family_id=? AND " + VIS, (int(p[1]), fid, uid), one=True)
        if not r:
            return await show(None)
        cats = INC if r[0] == "i" else EXP
        rows = [[B(c, callback_data=f"tc:{p[1]}:{i}") for i, c in enumerate(cats) if i // 2 == row]
                for row in range((len(cats) + 1) // 2)]
        await msg.edit_text("Выберите категорию", reply_markup=nav_kb(rows, back=f"t:{p[1]}"))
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
        await msg.edit_text("Выберите счёт", reply_markup=nav_kb(acc_rows(f"tbs:{p[1]}"), back=f"t:{p[1]}"))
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
    elif k == "tu":  # отменить только что записанную операцию
        if tx_visible(int(p[1]), fid, uid):
            q("UPDATE transfers SET tx_id=NULL WHERE tx_id=?", (int(p[1]),), commit=True)
            q("DELETE FROM tx WHERE id=? AND family_id=?", (int(p[1]), fid), commit=True)
        await msg.edit_text("Операция отменена.", reply_markup=nav_kb())
    # --- цели ---
    elif k == "g":
        if not goal_card(int(p[1]), fid):
            return await show(None)
        await ask_input(msg, ud, "Сколько добавить в цель?", ("g", int(p[1])), back="gl:0")
    elif k == "gl":
        await show_goals(msg, uid, edit=True)
    elif k == "ge":
        await show(goal_card(int(p[1]), fid))
    elif k in ("gt", "gs", "gn"):
        if not goal_card(int(p[1]), fid):
            return await show(None)
        await ask_input(msg, ud, {"gt": "Введите новую сумму цели", "gs": "Сколько накоплено на самом деле?",
                                  "gn": "Введите новое название"}[k], (k, int(p[1])), back=f"ge:{p[1]}")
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
        await ask_input(msg, ud, "Введите название счёта и, если нужно, начальный остаток.\n"
                                 "Например: Накопительный 50000", ("an",), back="m:acc")
    elif k == "ae":
        await show(account_card(int(p[1]), fid))
    elif k in ("ab", "ar"):
        if not own_acc(int(p[1])):
            return await show(None)
        await ask_input(msg, ud, "Какой сейчас фактический остаток на счёте?" if k == "ab" else "Введите новое название",
                        (k, int(p[1])), back=f"ae:{p[1]}")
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
        await msg.edit_text("Перевод: откуда?", reply_markup=nav_kb(acc_rows("xs"), back="m:acc"))
    elif k == "xs":  # куда
        await msg.edit_text("Перевод: куда?", reply_markup=nav_kb(acc_rows(f"xt:{p[1]}", exclude=int(p[1])), back="xf:0"))
    elif k == "xt":
        if own_acc(int(p[1])) and own_acc(int(p[2])):
            await ask_input(msg, ud, f"Сумма перевода: {account_name(int(p[1]))} → {account_name(int(p[2]))}",
                            ("xm", int(p[1]), int(p[2])), back="m:acc")
    # --- отчёты ---
    elif k == "rg":
        total, left, lines = regular_totals(fid)
        text = ("Обязательных трат пока нет.\nДобавить: /regular Аренда 30000 5 Дом" if not lines else
                f"Обязательные траты\nВсего в месяц: {fmt(total)}\nОсталось заплатить в этом месяце: {fmt(left)}\n\n"
                + "\n".join(lines) + "\n\nИзменить список: Планирование → Регулярные платежи")
        await msg.edit_text(text, reply_markup=nav_kb(back="m:rep"))
    elif k == "cm":
        await msg.edit_text(compare_text(fid, uid), reply_markup=nav_kb(back="m:rep"))
    elif k == "ex":
        await do_export(msg, uid, p[1])
    elif k == "fs":
        await ask_input(msg, ud, "Что искать? Слово из описания, категория или сумма.", ("find",), back="h:0")
    # --- откладывание с зарплаты ---
    elif k == "sv":  # «Отложить»: выбор цели, если их несколько
        tid = int(p[2])
        if not q("SELECT 1 FROM tx WHERE id=? AND family_id=? AND type='i' AND " + VIS, (tid, fid, uid), one=True):
            return await show(None)
        if p[1] == "n":
            return await msg.edit_text("Хорошо, в этот раз не откладываем.", reply_markup=nav_kb())
        goals = q("SELECT id,name FROM goals WHERE family_id=? ORDER BY id", (fid,))
        if len(goals) > 1:
            rows = [[B(n, callback_data=f"svg:{tid}:{g}:0")] for g, n in goals]
            rows.append([B("Только на счёт накоплений", callback_data=f"svg:{tid}:0:0")])
            return await msg.edit_text("На какую цель отложить?", reply_markup=nav_kb(rows))
        await msg.edit_text(save_from_salary(fid, uid, tid, goals[0][0] if goals else 0), reply_markup=nav_kb())
    elif k == "svg":
        await msg.edit_text(save_from_salary(fid, uid, int(p[1]), int(p[2])), reply_markup=nav_kb())
    # --- регулярные платежи ---
    elif k == "radd":
        await ask_input(msg, ud, "Новый регулярный платёж.\nНапишите название, сумму, день месяца и, если хотите, "
                                 "категорию.\nНапример: Аренда 30000 5 Дом", ("radd",), back="m:reg")
    elif k == "re":
        await show(regular_card(int(p[1]), fid))
    elif k in ("rea", "red", "ren"):
        if not regular_card(int(p[1]), fid):
            return await show(None)
        await ask_input(msg, ud, {"rea": "Введите новую сумму", "red": "Введите день месяца (от 1 до 31)",
                                  "ren": "Введите новое название"}[k], (k, int(p[1])), back=f"re:{p[1]}")
    elif k == "rec":
        if not regular_card(int(p[1]), fid):
            return await show(None)
        rows = [[B(c, callback_data=f"rek:{p[1]}:{i}") for i, c in enumerate(EXP) if i // 2 == row]
                for row in range((len(EXP) + 1) // 2)]
        await msg.edit_text("Выберите категорию", reply_markup=nav_kb(rows, back=f"re:{p[1]}"))
    elif k == "rek":
        q("UPDATE regular SET category=? WHERE id=? AND family_id=?", (EXP[int(p[2])], int(p[1]), fid), commit=True)
        await show(regular_card(int(p[1]), fid))
    elif k == "reb":
        if not regular_card(int(p[1]), fid):
            return await show(None)
        await msg.edit_text("Выберите счёт, с которого списывается платёж",
                            reply_markup=nav_kb(acc_rows(f"rbs:{p[1]}"), back=f"re:{p[1]}"))
    elif k == "rbs":
        if own_acc(int(p[2])):
            q("UPDATE regular SET account_id=? WHERE id=? AND family_id=?", (int(p[2]), int(p[1]), fid), commit=True)
        await show(regular_card(int(p[1]), fid))
    elif k == "rx":
        await msg.edit_text("Удалить регулярный платёж? Уже записанные расходы останутся.", reply_markup=M([[
            B("Да, удалить", callback_data=f"rd:{p[1]}"), B("Отмена", callback_data=f"re:{p[1]}")]]))
    elif k == "rd":
        q("DELETE FROM regular WHERE id=? AND family_id=?", (int(p[1]), fid), commit=True)
        await show_regular(msg, uid, edit=True)
    # --- импорт выписки ---
    elif k == "im":
        data = ud.pop("import", None)
        if p[1] == "n":
            return await msg.edit_text("Импорт отменён.", reply_markup=nav_kb())
        if not data:
            return await msg.edit_text("Данные устарели. Отправьте файл выписки ещё раз.", reply_markup=nav_kb())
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
        await msg.edit_text(f"Добавлено операций: {len(rows)}. Счёт: {account_name(data['aid'])}.\n"
                            "Если баланс не совпадает с банком, задайте остаток: Счета, Изменить, Задать остаток.",
                            reply_markup=nav_kb())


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
            caption=f"🗄 Копия базы на сейчас ({db_summary(path)}). Чтобы восстановить, отправьте /restore и затем этот файл.")
    os.remove(path)


async def restore_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return await deny(update)
    ctx.user_data["pending"] = ("restore",)
    await update.message.reply_text(
        "Отправьте файл базы (.db), который вы получили через /backup.\n"
        "Текущие данные будут заменены. Перед заменой бот сохранит их копию на сервере.")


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
    await update.message.reply_text(f"База восстановлена.\nБыло: {old}\nСтало: {new}", reply_markup=MENU)


# ---------- Статистика пользователей (только администратор) ----------
async def track_activity(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Запоминает время последнего действия каждого пользователя (сообщение или нажатие кнопки)."""
    u = update.effective_user
    if not u or u.is_bot:
        return
    try:
        family_of(u.id)  # гарантирует, что пользователь есть в таблице users
        q("UPDATE users SET last_active=? WHERE user_id=?", (int(time.time()), u.id), commit=True)
    except Exception:
        logging.exception("учёт активности")  # учёт не должен ломать работу бота


async def stats_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return await deny(update)
    now = int(time.time())
    total = q("SELECT COUNT(*) FROM users", one=True)[0]

    def active(days):
        return q("SELECT COUNT(*) FROM users WHERE last_active>?", (now - days * 86400,), one=True)[0]
    await update.message.reply_text(
        "📈 Статистика бота\n"
        f"👥 Зарегистрировано: {total}\n"
        f"🟢 Активны за 24 часа: {active(1)}\n"
        f"📅 Активны за 7 дней: {active(7)}\n"
        f"🗓 Активны за 30 дней: {active(30)}")


def main():
    if not TOKEN:
        raise SystemExit("Не задана переменная окружения BOT_TOKEN")
    init_db()
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(TypeHandler(Update, track_activity), group=-1)  # учёт активности, не мешает остальным обработчикам
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", menu_cmd))
    app.add_handler(CommandHandler("join", join))
    app.add_handler(CommandHandler("goal", goal_cmd))
    app.add_handler(CommandHandler("limit", limit_cmd))
    app.add_handler(CommandHandler("regular", regular_cmd))
    app.add_handler(CommandHandler("saving", saving_cmd))
    app.add_handler(CommandHandler("id", id_cmd))
    app.add_handler(CommandHandler("backup", backup_cmd))
    app.add_handler(CommandHandler("restore", restore_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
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
