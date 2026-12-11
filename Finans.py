import os, io, re, json, time, shutil, tempfile, sqlite3, secrets, logging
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
MENU = ReplyKeyboardMarkup(
    [["➖ Расход", "➕ Доход"], ["📊 Отчёт", "📋 История"], ["🎯 Цели", "⚠️ Лимиты"], ["👨‍👩‍👧 Семья"]],
    resize_keyboard=True)
MENU_BUTTONS = {"➖ Расход", "➕ Доход", "📊 Отчёт", "📋 История", "🎯 Цели", "⚠️ Лимиты", "👨‍👩‍👧 Семья"}


# ---------- БД ----------
def q(sql, args=(), one=False, commit=False):
    con = sqlite3.connect(DB)
    cur = con.execute(sql, args)
    rows = cur.fetchall()
    if commit:
        con.commit()
    con.close()
    return (rows[0] if rows else None) if one else rows


def q_insert(sql, args=()):
    con = sqlite3.connect(DB)
    cur = con.execute(sql, args)
    con.commit()
    rid = cur.lastrowid
    con.close()
    return rid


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
    ]:
        q(s, commit=True)


def family_of(uid):
    r = q("SELECT family_id FROM users WHERE user_id=?", (uid,), one=True)
    if r:
        return r[0]
    code = secrets.token_hex(3).upper()
    q("INSERT INTO families(code) VALUES(?)", (code,), commit=True)
    fid = q("SELECT id FROM families WHERE code=?", (code,), one=True)[0]
    q("INSERT INTO users VALUES(?,?)", (uid, fid), commit=True)
    return fid


def month_start():
    return datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()


def spent_month(fid, cat):
    return q("SELECT COALESCE(SUM(amount),0) FROM tx WHERE family_id=? AND type='e' AND category=? AND ts>=?",
             (fid, cat, month_start()), one=True)[0]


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


async def ai_parse(text):
    """Список операций; [] — операций нет; None — все модели недоступны (нужен запасной разбор)."""
    async with httpx.AsyncClient(timeout=25) as cli:
        for spec in AI_MODELS:
            prov_name, model = spec.split(":", 1)
            prov = PROVIDERS.get(prov_name)
            if not prov or not prov["key"] or _cooldown.get(spec, 0) > time.time():
                continue
            if prov["system"]:
                messages = [{"role": "system", "content": SYSTEM_PROMPT},
                            {"role": "user", "content": text}]
            else:  # Gemma не принимает system-роль -> инструкция в пользовательском сообщении
                messages = [{"role": "user",
                             "content": SYSTEM_PROMPT + "\n\nСообщение пользователя: " + text}]
            body = {"model": model, "messages": messages, "temperature": 0, "max_tokens": 800}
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
                return clean_ops(data)
            except (KeyError, IndexError, ValueError, TypeError):
                logging.warning("%s: некорректный ответ", spec)
                continue
    return None


# ---------- Операции ----------
async def add_tx(update, ctx, typ, amount, cat, note=""):
    uid = update.effective_user.id
    fid = family_of(uid)
    tid = q_insert("INSERT INTO tx(family_id,user_id,type,amount,category,note,ts) VALUES(?,?,?,?,?,?,?)",
                   (fid, uid, typ, amount, cat, note, datetime.now().isoformat()))
    sign = "➕" if typ == "i" else "➖"
    await update.message.reply_text(
        f"{sign} {fmt(amount)} · {cat}" + (f" ({note})" if note else ""),
        reply_markup=M([[B("✏️ Изменить", callback_data=f"t:{tid}")]]))
    if typ == "e":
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
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    fid = family_of(update.effective_user.id)
    code = q("SELECT code FROM families WHERE id=?", (fid,), one=True)[0]
    await update.message.reply_text(
        "Привет! Я веду семейный бюджет.\n\n"
        "Быстрый ввод: «кофе 250» (расход) или «+зарплата 50000» (доход).\n"
        "Или используйте кнопки ниже.\n\n"
        f"Код семьи: {code}\nПусть близкие напишут боту: /join {code}",
        reply_markup=MENU)


async def join(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        return await update.message.reply_text("Используйте: /join КОД")
    r = q("SELECT id FROM families WHERE code=?", (ctx.args[0].upper(),), one=True)
    if not r:
        return await update.message.reply_text("Код не найден")
    uid = update.effective_user.id
    q("INSERT OR REPLACE INTO users VALUES(?,?)", (uid, r[0]), commit=True)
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
            lines.append(f"🎯 {name}\n{bar} {p:.0%}\n{fmt(saved)} из {fmt(target)}")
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
    fid = family_of(update.effective_user.id)
    since = (datetime.now() - timedelta(days=days)).isoformat() if days else "0"
    inc = q("SELECT COALESCE(SUM(amount),0) FROM tx WHERE family_id=? AND type='i' AND ts>=?", (fid, since), one=True)[0]
    exp = q("SELECT COALESCE(SUM(amount),0) FROM tx WHERE family_id=? AND type='e' AND ts>=?", (fid, since), one=True)[0]
    cats = q("SELECT category, SUM(amount) FROM tx WHERE family_id=? AND type='e' AND ts>=? "
             "GROUP BY category ORDER BY 2 DESC", (fid, since))
    saved = q("SELECT COALESCE(SUM(saved),0) FROM goals WHERE family_id=?", (fid,), one=True)[0]
    text = (f"📊 {label}\nДоходы: {fmt(inc)}\nРасходы: {fmt(exp)}\nИтого: {fmt(inc - exp)}\n"
            f"Накоплено в целях: {fmt(saved)}\n\n" + "\n".join(f"{c}: {fmt(s)}" for c, s in cats))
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


# ---------- Редактирование ----------
def tx_card(tid, fid):
    r = q("SELECT type,amount,category,note,ts FROM tx WHERE id=? AND family_id=?", (tid, fid), one=True)
    if not r:
        return None
    typ, amount, cat, note, ts = r
    text = (f"{'➕ Доход' if typ == 'i' else '➖ Расход'}\nСумма: {fmt(amount)}\nКатегория: {cat}\n"
            + (f"Комментарий: {note}\n" if note else "")
            + f"Дата: {datetime.fromisoformat(ts):%d.%m.%Y %H:%M}")
    kb = M([[B("✏️ Сумма", callback_data=f"ta:{tid}"), B("🏷 Категория", callback_data=f"tk:{tid}")],
            [B("🗑 Удалить", callback_data=f"td:{tid}"), B("◀️ История", callback_data="h:0")]])
    return text, kb


async def show_history(msg, uid, edit=False):
    fid = family_of(uid)
    rows = q("SELECT id,type,amount,category,ts FROM tx WHERE family_id=? ORDER BY id DESC LIMIT 10", (fid,))
    if not rows:
        text, kb = "Операций пока нет", None
    else:
        text = "Последние операции. Нажмите, чтобы изменить или удалить:"
        kb = M([[B(f"{'+' if t == 'i' else '−'}{fmt(a)} · {c} · {datetime.fromisoformat(ts):%d.%m}",
                   callback_data=f"t:{i}")] for i, t, a, c, ts in rows])
    if edit:
        await msg.edit_text(text, reply_markup=kb)
    else:
        await msg.reply_text(text, reply_markup=kb)


def goal_card(gid, fid):
    r = q("SELECT name,target,saved FROM goals WHERE id=? AND family_id=?", (gid, fid), one=True)
    if not r:
        return None
    name, target, saved = r
    text = f"🎯 {name}\nЦель: {fmt(target)}\nНакоплено: {fmt(saved)}"
    kb = M([[B("🎯 Сумма цели", callback_data=f"gt:{gid}"), B("💰 Накоплено", callback_data=f"gs:{gid}")],
            [B("✏️ Название", callback_data=f"gn:{gid}"), B("🗑 Удалить", callback_data=f"gd:{gid}")],
            [B("◀️ Цели", callback_data="gl:0")]])
    return text, kb


# ---------- Роутинг ----------
async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    ud = ctx.user_data
    uid = update.effective_user.id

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
            B("Всё время", callback_data="r:0:всё время")]]))
    if text == "📋 История":
        return await show_history(update.message, uid)
    if text == "🎯 Цели":
        return await show_goals(update.message, uid)
    if text == "⚠️ Лимиты":
        return await show_limits(update)
    if text == "👨‍👩‍👧 Семья":
        return await show_family(update)

    pending = ud.pop("pending", None)
    if pending:
        kind, fid = pending[0], family_of(uid)
        if kind == "restore":
            return await update.message.reply_text("Жду файл базы (.db), а не текст. Запустите /restore заново.")
        if kind == "gn":  # новое название цели
            q("UPDATE goals SET name=? WHERE id=? AND family_id=?", (text[:40], pending[1], fid), commit=True)
            await update.message.reply_text("✅ Название изменено", reply_markup=MENU)
            return await show_goals(update.message, uid)
        amount = parse_amount(text)
        if amount is None or (amount <= 0 and kind in ("ta", "gt")):
            ud["pending"] = pending
            return await update.message.reply_text("Введите сумму числом, например 250")
        if kind == "g":  # добавить в цель
            q("UPDATE goals SET saved=saved+? WHERE id=? AND family_id=?", (amount, pending[1], fid), commit=True)
            await update.message.reply_text(f"🎯 +{fmt(amount)} в цель", reply_markup=MENU)
            return await show_goals(update.message, uid)
        if kind in ("gt", "gs"):  # изменить сумму цели / накоплено
            col = "target" if kind == "gt" else "saved"
            q(f"UPDATE goals SET {col}=? WHERE id=? AND family_id=?", (amount, pending[1], fid), commit=True)
            await update.message.reply_text("✅ Сохранено", reply_markup=MENU)
            card = goal_card(pending[1], fid)
            return await update.message.reply_text(card[0], reply_markup=card[1]) if card else None
        if kind == "ta":  # изменить сумму операции
            q("UPDATE tx SET amount=? WHERE id=? AND family_id=?", (amount, pending[1], fid), commit=True)
            await update.message.reply_text("✅ Сумма изменена", reply_markup=MENU)
            card = tx_card(pending[1], fid)
            return await update.message.reply_text(card[0], reply_markup=card[1]) if card else None
        _, typ, cat = pending  # новая операция через кнопки
        note = re.sub(r"\d+(?:[.,]\d+)?", "", text).strip()
        return await add_tx(update, ctx, typ, amount, cat, note)

    ops = await ai_parse(text)
    if ops is None:  # нейросеть недоступна или лимиты кончились -> разбор по ключевым словам
        parsed = parse_quick(text)
        ops = [{"type": parsed[0], "amount": parsed[1], "category": parsed[2], "note": parsed[3]}] if parsed else []
    if not ops:
        return await update.message.reply_text(
            "Не нашёл операцию. Пример: «кофе 250» или «+зарплата 50000»", reply_markup=MENU)
    for o in ops:
        await add_tx(update, ctx, o["type"], o["amount"], o["category"], o["note"])


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cq = update.callback_query
    await cq.answer()
    p = cq.data.split(":")
    k, msg, uid = p[0], cq.message, cq.from_user.id
    fid = family_of(uid)
    ud = ctx.user_data

    async def show(card):
        if card:
            await msg.edit_text(card[0], reply_markup=card[1])
        else:
            await msg.edit_text("Не найдено (возможно, уже удалено)")

    if k == "c":  # выбрана категория новой операции
        ud["pending"] = ("c", p[1], p[2])
        await msg.reply_text(f"{p[2]}: введите сумму (можно с комментарием: «250 кофе»)")
    elif k == "r":
        await report(update, ctx, int(p[1]), p[2])
    elif k == "h":
        await show_history(msg, uid, edit=True)
    # --- операции ---
    elif k == "t":
        await show(tx_card(int(p[1]), fid))
    elif k == "ta":
        ud["pending"] = ("ta", int(p[1]))
        await msg.reply_text("Введите новую сумму")
    elif k == "tk":
        r = q("SELECT type FROM tx WHERE id=? AND family_id=?", (int(p[1]), fid), one=True)
        if not r:
            return await show(None)
        cats = INC if r[0] == "i" else EXP
        kb = [[B(c, callback_data=f"tc:{p[1]}:{i}") for i, c in enumerate(cats) if i // 3 == row]
              for row in range((len(cats) + 2) // 3)]
        await msg.edit_text("Выберите категорию:", reply_markup=M(kb))
    elif k == "tc":
        r = q("SELECT type FROM tx WHERE id=? AND family_id=?", (int(p[1]), fid), one=True)
        if not r:
            return await show(None)
        cat = (INC if r[0] == "i" else EXP)[int(p[2])]
        q("UPDATE tx SET category=? WHERE id=? AND family_id=?", (cat, int(p[1]), fid), commit=True)
        await show(tx_card(int(p[1]), fid))
    elif k == "td":
        await msg.edit_text("Удалить эту операцию?", reply_markup=M([[
            B("Да, удалить", callback_data=f"tdy:{p[1]}"), B("Отмена", callback_data=f"t:{p[1]}")]]))
    elif k == "tdy":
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
            caption="Копия базы. Чтобы восстановить, отправьте /restore и затем этот файл.")
    os.remove(path)


async def restore_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return await deny(update)
    ctx.user_data["pending"] = ("restore",)
    await update.message.reply_text(
        "Отправьте файл базы (.db), который вы получили через /backup.\n"
        "⚠️ Текущие данные будут заменены. Перед заменой бот сохранит их копию на сервере.")


async def on_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    pending = ctx.user_data.get("pending")
    if not pending or pending[0] != "restore":
        return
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
    if os.path.exists(DB):
        shutil.copy(DB, DB + ".before_restore")
    shutil.copy(tmp, DB)
    os.remove(tmp)
    init_db()
    await update.message.reply_text("✅ База восстановлена.", reply_markup=MENU)


def main():
    if not TOKEN:
        raise SystemExit("Не задана переменная окружения BOT_TOKEN")
    init_db()
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("join", join))
    app.add_handler(CommandHandler("goal", goal_cmd))
    app.add_handler(CommandHandler("limit", limit_cmd))
    app.add_handler(CommandHandler("id", id_cmd))
    app.add_handler(CommandHandler("backup", backup_cmd))
    app.add_handler(CommandHandler("restore", restore_cmd))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling()


if __name__ == "__main__":
    main()
