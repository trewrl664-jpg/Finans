"""Мини-приложение Telegram для Finans.py: веб-сервер + API.
Подключается из Finans.py, использует те же функции и ту же базу."""
import hmac, hashlib, json, os, time, statistics, io, csv, logging, calendar, math
from datetime import datetime, timedelta, date
from urllib.parse import parse_qsl

import aiohttp
from aiohttp import web

HERE = os.path.dirname(os.path.abspath(__file__))
MON_NOM = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]
MON_GEN = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]
SUBCATS = ("Еда", "Другое")  # у этих категорий есть свои подкатегории
THEME_MODES = {"tg", "light", "dark"}
THEME_COLORS = {"emerald", "blue", "graphite", "turquoise", "pink", "black", "mono",
                "auto", "winter", "spring", "summer", "autumn", "orange"}


def check_init_data(init_data, token, max_age=86400):
    """Проверяет подпись Telegram (initData). Возвращает user_id или None."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        got_hash = pairs.pop("hash", "")
        data_check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, got_hash):
            return None
        if time.time() - int(pairs.get("auth_date", 0)) > max_age:
            return None
        return int(json.loads(pairs["user"])["id"])
    except Exception:
        return None


def make_app(token, deps):
    q, q_insert = deps["q"], deps["q_insert"]
    family_of, accounts_of = deps["family_of"], deps["accounts_of"]
    account_balance, active_account = deps["account_balance"], deps["active_account"]
    is_personal, VIS = deps["is_personal"], deps["VIS"]
    EXP, INC = deps["EXP"], deps["INC"]
    savings_account, family_pct = deps["savings_account"], deps["family_pct"]
    day_budget = deps["day_budget"]


    def ensure_schema():
        q("CREATE TABLE IF NOT EXISTS app_bills(id INTEGER PRIMARY KEY, family_id INTEGER, name TEXT, total REAL,"
          " prepaid REAL DEFAULT 0, ym TEXT, category TEXT, repeat INTEGER DEFAULT 0)", commit=True)
        q("CREATE TABLE IF NOT EXISTS app_plan(family_id INTEGER PRIMARY KEY, mode TEXT DEFAULT 'month',"
          " basis TEXT DEFAULT 'median', income REAL DEFAULT 0, pay_days TEXT DEFAULT '', manual REAL)", commit=True)
        q("CREATE TABLE IF NOT EXISTS app_msg(family_id INTEGER PRIMARY KEY, text TEXT, user_id INTEGER, ts TEXT)", commit=True)
        q("CREATE TABLE IF NOT EXISTS app_status(family_id INTEGER PRIMARY KEY, text TEXT)", commit=True)
        q("CREATE TABLE IF NOT EXISTS app_prefs(user_id INTEGER PRIMARY KEY, theme TEXT)", commit=True)
        q("CREATE TABLE IF NOT EXISTS app_goals(id INTEGER PRIMARY KEY, family_id INTEGER, name TEXT, target REAL,"
          " saved REAL DEFAULT 0)", commit=True)
        q("CREATE TABLE IF NOT EXISTS app_subcats(id INTEGER PRIMARY KEY, family_id INTEGER, category TEXT, name TEXT)", commit=True)
        q("CREATE TABLE IF NOT EXISTS app_sublimits(family_id INTEGER, category TEXT, sub TEXT, amount REAL,"
          " PRIMARY KEY(family_id, category, sub))", commit=True)
        for alter in ("ALTER TABLE tx ADD COLUMN subcat TEXT",
                      "ALTER TABLE tx ADD COLUMN app_bill_id INTEGER",
                      "ALTER TABLE app_bills ADD COLUMN due_day INTEGER",
                      "ALTER TABLE app_bills ADD COLUMN notify INTEGER DEFAULT 1",
                      "ALTER TABLE app_bills ADD COLUMN last_notified TEXT",
                      "ALTER TABLE app_bills ADD COLUMN grp TEXT",
                      "ALTER TABLE app_bills ADD COLUMN daily REAL DEFAULT 0",
                      "ALTER TABLE app_bills ADD COLUMN daily_from TEXT",
                      "ALTER TABLE families ADD COLUMN auto_save INTEGER DEFAULT 0",
                      "ALTER TABLE app_prefs ADD COLUMN shift_on INTEGER DEFAULT 0",
                      "ALTER TABLE app_prefs ADD COLUMN shift_start TEXT",
                      "ALTER TABLE app_bills ADD COLUMN sort INTEGER",
                      "ALTER TABLE app_plan ADD COLUMN reserve_next INTEGER DEFAULT 0"):
            try:
                q(alter, commit=True)
            except Exception:
                pass  # колонка уже есть

    def roll_bills(fid):
        """Повторяющиеся счета переходят на новый месяц сами (с нулевой оплатой)."""
        ym = datetime.now().strftime("%Y-%m")
        last = {}
        for name, total, cat, due, nt, grp, srt in q("SELECT name,total,category,due_day,COALESCE(notify,1),grp,sort FROM app_bills"
                                           " WHERE family_id=? AND repeat=1 AND ym<? ORDER BY ym", (fid, ym)):
            last[name] = (total, cat, due, nt, grp, srt)
        for name, (total, cat, due, nt, grp, srt) in last.items():
            # ym>=? — счёт, перенесённый на следующий месяц, не создаётся заново в этом
            if not q("SELECT 1 FROM app_bills WHERE family_id=? AND name=? AND ym>=? AND ym!='daily'",
                     (fid, name, ym), one=True):
                q_insert("INSERT INTO app_bills(family_id,name,total,prepaid,ym,category,repeat,due_day,notify,grp)"
                         " VALUES(?,?,?,?,?,?,1,?,?,?)", (fid, name, total, 0, ym, cat, due, nt, grp))
                if srt:  # новый месяц сохраняет порядок, выставленный перетаскиванием
                    q("UPDATE app_bills SET sort=? WHERE family_id=? AND name=? AND ym=?", (srt, fid, name, ym), commit=True)

    def daily_balance(bid, prepaid, daily, dfrom):
        """Баланс ежедневного платежа: стартовый + внесённое - списание за прошедшие дни."""
        topups = q("SELECT COALESCE(SUM(amount),0) FROM tx WHERE app_bill_id=? AND type='e'", (bid,), one=True)[0]
        try:
            days = max((datetime.now().date() - datetime.strptime(dfrom, "%Y-%m-%d").date()).days, 0)
        except (TypeError, ValueError):
            days = 0
        return prepaid + topups - daily * days, topups

    SHIFT_ON, SHIFT_CYCLE = 4, 8  # график 4/4: 4 рабочих дня, 4 выходных

    def shift_start_of(uid):
        """Личная настройка пользователя: первый день текущей рабочей четвёрки (если функция включена) или None."""
        r = q("SELECT COALESCE(shift_on,0), shift_start FROM app_prefs WHERE user_id=?", (uid,), one=True)
        try:
            return datetime.strptime(r[1], "%Y-%m-%d").date() if r and r[0] and r[1] else None
        except (TypeError, ValueError):
            return None

    def shift_avg(fid, uid):
        """Средний доход за смену: сумма «Зарплата» и «Подработка» по дням за 60 дней, среднее по дням с доходом."""
        since = (datetime.now() - timedelta(days=60)).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        vals = [r[1] for r in q("SELECT substr(ts,1,10), SUM(amount) FROM tx WHERE family_id=? AND type='i'"
                                " AND category IN ('Зарплата','Подработка') AND ts>=? AND " + VIS + " GROUP BY 1",
                                (fid, since, uid))]
        return (round(statistics.mean(vals)) if len(vals) >= 3 else None), len(vals)

    def shift_payload(fid, uid):
        r = q("SELECT COALESCE(shift_on,0) FROM app_prefs WHERE user_id=?", (uid,), one=True)
        if not (r and r[0]):
            return {"on": False}  # у остальных членов семьи блока нет, пока сами не включат
        start = shift_start_of(uid)
        avg, n = shift_avg(fid, uid)
        out = {"on": True, "start": start.isoformat() if start else None, "avg": avg, "n": n, "today": None}
        if start:
            i = (datetime.now().date() - start).days % SHIFT_CYCLE
            out["today"] = {"work": i < SHIFT_ON, "n": i + 1 if i < SHIFT_ON else i - SHIFT_ON + 1}
        return out

    def bills_payload(fid, uid=None):
        now = datetime.now()
        ym = now.strftime("%Y-%m")
        out = []
        start = shift_start_of(uid)
        for bid, name, total, prepaid, cat, rep, due, nt, grp, daily, dfrom, bym in q(
                "SELECT id,name,total,COALESCE(prepaid,0),category,repeat,due_day,COALESCE(notify,1),grp,"
                "COALESCE(daily,0),daily_from,ym FROM app_bills"
                " WHERE family_id=? AND (ym>=? OR COALESCE(daily,0)>0) ORDER BY COALESCE(sort,1000000), ym, COALESCE(due_day,99), id", (fid, ym)):
            if daily and daily > 0:
                bal, _t = daily_balance(bid, prepaid, daily, dfrom)
                out.append({"id": bid, "name": name, "total": 0, "paid": 0, "left": 0, "category": cat,
                            "repeat": False, "prepaid": prepaid, "due_day": None, "due_set": None,
                            "notify": False, "late": 0, "group": grp or "", "daily": daily,
                            "bal": round(max(bal, 0), 2), "days": int(max(bal, 0) // daily)})
                continue
            paid = prepaid + q("SELECT COALESCE(SUM(amount),0) FROM tx WHERE app_bill_id=? AND type='e'", (bid,), one=True)[0]
            left = max(total - paid, 0)
            moved = bym > ym  # перенесён на следующий месяц
            year, month = int(bym[:4]), int(bym[5:7])
            last_day = calendar.monthrange(year, month)[1]
            d = min(due, last_day) if due else None
            late = (now.day - d) if (not moved and d and left > 0.005 and now.day > d) else 0  # просрочка в днях
            sp = None
            if start and left > 0.005:  # сколько откладывать со смены до дня списания (сам день не считается)
                today = now.date()
                stop = date(year, month, d) if d else date(year, month, last_day) + timedelta(days=1)
                days_left = max((stop - today).days, 0)
                shifts = sum(1 for k in range(days_left)
                             if (today + timedelta(days=k) - start).days % SHIFT_CYCLE < SHIFT_ON)
                sp = {"shifts": shifts, "days_left": days_left,
                      "per_shift": math.ceil(left / shifts) if shifts else None,
                      "per_day": math.ceil(left / days_left) if days_left else None,
                      "until": (stop if d else stop - timedelta(days=1)).isoformat()}
            out.append({"id": bid, "name": name, "total": total, "paid": paid, "left": left,
                        "category": cat, "repeat": bool(rep), "prepaid": prepaid,
                        "due_day": d, "due_set": due, "notify": bool(nt), "late": late, "group": grp or "",
                        "sp": sp, "moved": moved, "due_month": month})
        return out

    def next_forecast(fid):
        """Что появится в следующем месяце само: повторяющиеся платежи, которых там ещё нет (прогноз)."""
        now = datetime.now()
        ym = now.strftime("%Y-%m")
        y, m0 = divmod(now.year * 12 + now.month, 12)
        last = calendar.monthrange(y, m0 + 1)[1]
        out = []
        for name, total, cat, due, grp in q("SELECT name,total,category,due_day,grp FROM app_bills"
                                            " WHERE family_id=? AND repeat=1 AND ym=?", (fid, ym)):
            if q("SELECT 1 FROM app_bills WHERE family_id=? AND name=? AND ym>? AND ym!='daily'",
                 (fid, name, ym), one=True):
                continue  # уже перенесён на следующий месяц, показывается как перенесённый
            out.append({"name": name, "total": total, "category": cat, "due": min(due, last) if due else None,
                        "group": grp or ""})
        return out

    def grp_arg(v):
        """Название группы (необязательно): пусто -> None."""
        return (str(v or "").strip()[:40]) or None

    def due_arg(v):
        """День списания: пусто -> None, иначе 1..31."""
        if v in (None, ""):
            return None
        try:
            d = int(v)
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="due_day")
        if not 1 <= d <= 31:
            raise web.HTTPBadRequest(text="due_day")
        return d


    def plan_payload(fid, uid):
        """План месяца: режим дохода, настройки и реальные цифры за 14 дней."""
        mode, basis, income, pdays, manual, rnext = q(
            "SELECT mode,basis,income,pay_days,manual,COALESCE(reserve_next,0) FROM app_plan WHERE family_id=?",
            (fid,), one=True
        ) or ("month", "median", 0, "", None, 0)
        now = datetime.now()
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start = (today - timedelta(days=14)).isoformat()

        def daily(typ, extra=""):
            rows = q("SELECT substr(ts,1,10), SUM(amount) FROM tx WHERE family_id=? AND type=? AND ts>=? AND ts<? AND "
                     + VIS + extra + " GROUP BY 1", (fid, typ, start, today.isoformat(), uid))
            return [r[1] for r in rows]

        def stat(vals):
            if not vals:
                return None
            return round(min(vals) if basis == "min" else statistics.mean(vals) if basis == "mean"
                         else statistics.median(vals), 2)
        inc_vals = [r[1] for r in q(  # как shift_avg: 60 дней, зарплата и подработка
            "SELECT substr(ts,1,10), SUM(amount) FROM tx WHERE family_id=? AND type='i'"
            " AND category IN ('Зарплата','Подработка') AND ts>=? AND " + VIS + " GROUP BY 1",
            (fid, (today - timedelta(days=60)).isoformat(), uid))]
        exp_vals = daily("e", " AND app_bill_id IS NULL")
        exp_vals += [0] * max(0, 14 - len(exp_vals))  # дни без трат тоже считаются
        month = today.replace(day=1).isoformat()
        reserve = total = 0
        try:
            for cat, lim in q("SELECT category, amount FROM limits WHERE family_id=?", (fid,)):
                spent = q("SELECT COALESCE(SUM(amount),0) FROM tx WHERE family_id=? AND type='e' AND category=?"
                          " AND scope='shared' AND ts>=?", (fid, cat, month), one=True)[0]
                total += lim
                reserve += max(lim - spent, 0)
        except Exception:
            pass  # таблицы лимитов ещё нет
        return {"mode": mode, "basis": basis, "income": income or 0,
                "pay_days": [int(x) for x in pdays.split() if x.isdigit()], "manual": manual, "reserve_next": bool(rnext),
                "inc_day": stat(inc_vals), "exp_day": stat(exp_vals), "n": len(inc_vals),
                "limits": total, "reserve": reserve}

    def subs_of(fid):
        """{'Еда': ['Продукты', ...], 'Другое': [...]} в порядке создания."""
        out = {c: [] for c in SUBCATS}
        for cat, name in q("SELECT category, name FROM app_subcats WHERE family_id=? ORDER BY id", (fid,)):
            if cat in out:
                out[cat].append(name)
        return out

    def auto_on(fid):
        r = q("SELECT COALESCE(auto_save,0) FROM families WHERE id=?", (fid,), one=True)
        return bool(r and r[0])

    def goals_of(fid):
        return [{"id": gid, "name": name, "target": target, "saved": saved}
                for gid, name, target, saved in q(
                    "SELECT id,name,target,COALESCE(saved,0) FROM app_goals WHERE family_id=? ORDER BY id", (fid,))]

    def allocated(fid):
        return q("SELECT COALESCE(SUM(saved),0) FROM app_goals WHERE family_id=?", (fid,), one=True)[0]

    def savings_payload(fid):
        sav = savings_account(fid)
        names = {a[0]: a[1] for a in accounts_of(fid)}
        hist = []
        for tid, fa, ta, amt, ts, txid in q(
                "SELECT id,from_acc,to_acc,amount,ts,tx_id FROM transfers WHERE family_id=? AND (from_acc=? OR to_acc=?)"
                " ORDER BY ts DESC LIMIT 30", (fid, sav, sav)):
            inc = ta == sav
            hist.append({"id": tid, "in": inc, "amount": amt, "ts": ts, "auto": bool(txid),
                         "other": names.get(fa if inc else ta, "—")})
        bal = account_balance(sav)
        return {"account": sav, "balance": bal, "pct": family_pct(fid),
                "auto": auto_on(fid), "history": hist,
                "goals": goals_of(fid), "free": max(0, round(bal - allocated(fid), 2))}

    def num(v, allow_zero=False):
        try:
            x = round(float(v), 2)
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="number")
        if x < 0 or (x == 0 and not allow_zero) or x >= 1e9:
            raise web.HTTPBadRequest(text="number")
        return x

    def auth(request):
        uid = check_init_data(request.headers.get("X-Init-Data", ""), token)
        if uid is None:
            raise web.HTTPUnauthorized(text="bad initData")
        return uid

    async def index(request):
        # без кэша: иначе Telegram показывает старую версию страницы после обновления
        return web.FileResponse(os.path.join(HERE, "index.html"),
                                headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})

    async def data(request):
        uid = auth(request)
        fid = family_of(uid)
        ensure_schema()
        roll_bills(fid)
        accs = accounts_of(fid)
        month = datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
        sums = {t: q("SELECT COALESCE(SUM(amount),0) FROM tx WHERE family_id=? AND type=? AND ts>=? AND " + VIS,
                     (fid, t, month, uid), one=True)[0] for t in ("i", "e")}
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        today_exp = q("SELECT COALESCE(SUM(amount),0) FROM tx WHERE family_id=? AND type='e' AND ts>=? AND " + VIS,
                      (fid, today, uid), one=True)[0]
        days = [r[0] for r in q("SELECT DISTINCT substr(ts,1,10) FROM tx WHERE family_id=? AND " + VIS
                                + " ORDER BY 1 DESC LIMIT 400", (fid, uid))]
        cats = q("SELECT category, SUM(amount) FROM tx WHERE family_id=? AND type='e' AND ts>=? AND " + VIS
                 + " GROUP BY category ORDER BY 2 DESC", (fid, month, uid))
        txs = q("SELECT id,type,amount,category,note,ts,account_id,scope,user_id,subcat FROM tx WHERE family_id=? AND "
                + VIS + " ORDER BY ts DESC LIMIT 50", (fid, uid))
        return web.json_response({
            "accounts": [{"id": a[0], "name": a[1], "balance": account_balance(a[0])} for a in accs],
            "active": active_account(uid, fid),
            "personal": is_personal(uid),
            "month": {"income": sums["i"], "expense": sums["e"]},
            "today": today_exp,
            "days": days,
            "cats": [{"name": c, "sum": s} for c, s in cats],
            "tx": [{"id": t[0], "type": t[1], "amount": t[2], "category": t[3], "note": t[4], "ts": t[5],
                    "account": t[6], "personal": t[7] == "personal", "mine": t[8] == uid, "sub": t[9]} for t in txs],
            "subs": subs_of(fid),
            "msg": msg_payload(fid, uid),
            "status": (q("SELECT text FROM app_status WHERE family_id=?", (fid,), one=True) or [""])[0] or "",
            "bills": bills_payload(fid, uid),
            "next": next_forecast(fid),
            "shift": shift_payload(fid, uid),
            "savings": savings_payload(fid),
            "plan": plan_payload(fid, uid),
            "dayb": day_budget(fid, uid),
            "theme": (q("SELECT theme FROM app_prefs WHERE user_id=?", (uid,), one=True) or ["dark:emerald"])[0],
            "exp": EXP, "inc": INC,
        })

    async def add(request):
        uid = auth(request)
        body = await request.json()
        typ = "i" if body.get("type") == "i" else "e"
        try:
            amount = round(float(body.get("amount")), 2)
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="amount")
        if not (0 < amount < 1e9):
            raise web.HTTPBadRequest(text="amount")
        cat = body.get("category")
        if cat not in (INC if typ == "i" else EXP):
            cat = "Другое"
        note = str(body.get("note", ""))[:200]
        fid = family_of(uid)
        ensure_schema()
        subcat = body.get("sub") if typ == "e" and body.get("sub") in subs_of(fid).get(cat, []) else None
        ids = [a[0] for a in accounts_of(fid)]
        aid = body.get("account")
        if aid not in ids:
            aid = active_account(uid, fid)
        scope = "personal" if is_personal(uid) else "shared"
        when = datetime.now()
        if body.get("date"):  # операция задним числом: "YYYY-MM-DD", в будущее нельзя
            try:
                day = datetime.strptime(str(body["date"])[:10], "%Y-%m-%d")
                if day.date() < when.date():
                    when = day.replace(hour=12)
            except ValueError:
                pass
        tid = q_insert("INSERT INTO tx(family_id,user_id,type,amount,category,note,ts,account_id,scope,subcat)"
                       " VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (fid, uid, typ, amount, cat, note, when.isoformat(), aid, scope, subcat))
        saved = 0
        if typ == "i" and auto_on(fid):
            sav = savings_account(fid)
            if aid != sav:  # доход пришёл не на накопительный счёт: переводим долю
                saved = round(amount * family_pct(fid) / 100, 2)
                if saved > 0:
                    q_insert("INSERT INTO transfers(family_id,from_acc,to_acc,amount,ts,tx_id) VALUES(?,?,?,?,?,?)",
                             (fid, aid, sav, saved, when.isoformat(), tid))
        return web.json_response({"id": tid, "saved": saved, "dayb": day_budget(fid, uid)})

    async def delete(request):
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        bill_name = None  # если удаляем оплату платежа, скажем об этом в приложении
        row = q("SELECT app_bill_id FROM tx WHERE id=? AND family_id=? AND user_id=?", (body.get("id"), fid, uid), one=True)
        if row:
            if row[0]:
                b = q("SELECT name FROM app_bills WHERE id=?", (row[0],), one=True)
                bill_name = b[0] if b else None
            q("DELETE FROM transfers WHERE tx_id=?", (body.get("id"),), commit=True)  # автоотложенное возвращается
        q("DELETE FROM tx WHERE id=? AND family_id=? AND user_id=?", (body.get("id"), fid, uid), commit=True)
        return web.json_response({"ok": True, "bill": bill_name})


    def own_bill(fid, bid):
        r = q("SELECT id,name,category FROM app_bills WHERE id=? AND family_id=?", (bid, fid), one=True)
        if not r:
            raise web.HTTPNotFound(text="bill")
        return r

    async def bill_add(request):
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        ensure_schema()
        name = str(body.get("name", "")).strip()[:40]
        if not name:
            raise web.HTTPBadRequest(text="name")
        cat = body.get("category") if body.get("category") in EXP else "Другое"
        daily = num(body.get("daily") or 0, allow_zero=True)
        if daily > 0:  # ежедневное списание: баланс уменьшается сам, пополняется через «Внести»
            bal = num(body.get("balance") or 0, allow_zero=True)
            q_insert("INSERT INTO app_bills(family_id,name,total,prepaid,ym,category,repeat,due_day,notify,grp,daily,daily_from)"
                     " VALUES(?,?,?,?,?,?,0,NULL,0,?,?,?)",
                     (fid, name, 0, bal, "daily", cat, grp_arg(body.get("group")), daily,
                      datetime.now().strftime("%Y-%m-%d")))
            return web.json_response({"ok": True})
        total = num(body.get("total"))
        prepaid = num(body.get("prepaid") or 0, allow_zero=True)
        q_insert("INSERT INTO app_bills(family_id,name,total,prepaid,ym,category,repeat,due_day,notify,grp)"
                 " VALUES(?,?,?,?,?,?,?,?,?,?)",
                 (fid, name, total, prepaid, datetime.now().strftime("%Y-%m"), cat, 1 if body.get("repeat") else 0,
                  due_arg(body.get("due_day")), 0 if body.get("notify") is False else 1,
                  grp_arg(body.get("group"))))
        return web.json_response({"ok": True})

    async def shift_set(request):
        """Личная настройка графика 4/4: on — включить/выключить, start — первый день текущей четвёрки."""
        uid = auth(request)
        body = await request.json()
        ensure_schema()
        q("INSERT OR IGNORE INTO app_prefs(user_id, theme) VALUES(?, 'dark:emerald')", (uid,), commit=True)
        if "on" in body:
            q("UPDATE app_prefs SET shift_on=? WHERE user_id=?", (1 if body["on"] else 0, uid), commit=True)
        if "start" in body:
            try:
                d = datetime.strptime(str(body["start"]), "%Y-%m-%d").date()
            except ValueError:
                raise web.HTTPBadRequest(text="start")
            if abs((d - datetime.now().date()).days) > 400:
                raise web.HTTPBadRequest(text="start")
            q("UPDATE app_prefs SET shift_start=? WHERE user_id=?", (d.isoformat(), uid), commit=True)
        return web.json_response({"ok": True})

    async def bill_edit(request):
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        bid, name, _ = own_bill(fid, body.get("id"))
        new_name = str(body.get("name", name)).strip()[:40] or name
        cat = body.get("category") if body.get("category") in EXP else "Другое"
        old_pre, old_daily, old_from = q("SELECT COALESCE(prepaid,0),COALESCE(daily,0),daily_from FROM app_bills WHERE id=?",
                                         (bid,), one=True)
        daily = num(body.get("daily") or 0, allow_zero=True)
        if daily > 0:
            cur, topups = daily_balance(bid, old_pre, old_daily, old_from)
            bal = cur if body.get("balance") in (None, "") else num(body.get("balance"), allow_zero=True)
            # пересчёт от сегодняшнего дня, чтобы новая сумма в день не меняла прошлые дни
            q("UPDATE app_bills SET name=?, total=0, category=?, repeat=0, due_day=NULL, notify=0, grp=?, daily=?,"
              " daily_from=?, prepaid=?, ym='daily', last_notified=NULL WHERE id=?",
              (new_name, cat, grp_arg(body.get("group")), daily, datetime.now().strftime("%Y-%m-%d"),
               bal - topups, bid), commit=True)
            return web.json_response({"ok": True})
        total = num(body.get("total"))
        if old_daily > 0:  # обратно в обычный платёж
            q("UPDATE app_bills SET daily=0, daily_from=NULL, prepaid=0, ym=? WHERE id=?",
              (datetime.now().strftime("%Y-%m"), bid), commit=True)
        q("UPDATE app_bills SET name=?, total=?, category=?, repeat=?, due_day=?, notify=?, grp=?, last_notified=NULL"
          " WHERE id=?",
          (new_name, total, cat, 1 if body.get("repeat") else 0, due_arg(body.get("due_day")),
           0 if body.get("notify") is False else 1, grp_arg(body.get("group")), bid), commit=True)
        return web.json_response({"ok": True})

    async def bill_move(request):
        """Перенести платёж на следующий месяц (back — вернуть в текущий). Внесённые деньги сохраняются."""
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        bid, _, _ = own_bill(fid, body.get("id"))
        now = datetime.now()
        if body.get("back"):
            ym = now.strftime("%Y-%m")
        else:
            y, m0 = divmod(now.year * 12 + now.month, 12)
            ym = f"{y}-{m0 + 1:02d}"
        q("UPDATE app_bills SET ym=?, last_notified=NULL WHERE id=? AND COALESCE(daily,0)=0", (ym, bid), commit=True)
        return web.json_response({"ok": True})

    async def bill_order(request):
        """Порядок платежей на странице: сохраняет перетаскивание (список id сверху вниз)."""
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        ensure_schema()
        ids = body.get("ids")
        if not isinstance(ids, list) or len(ids) > 500:
            raise web.HTTPBadRequest(text="ids")
        for pos, bid in enumerate(ids):
            try:
                bid = int(bid)
            except (TypeError, ValueError):
                continue
            q("UPDATE app_bills SET sort=? WHERE id=? AND family_id=?", (pos + 1, bid, fid), commit=True)
        return web.json_response({"ok": True})

    async def bill_pay(request):
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        bid, name, cat = own_bill(fid, body.get("id"))
        amount = num(body.get("amount"))
        ids = [a[0] for a in accounts_of(fid)]
        aid = body.get("account")
        if aid not in ids:
            aid = active_account(uid, fid)
        # платёж по счёту — общий расход семьи (виден всем), он же попадает в баланс и отчёты
        tid = q_insert("INSERT INTO tx(family_id,user_id,type,amount,category,note,ts,account_id,scope,app_bill_id)"
                       " VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (fid, uid, "e", amount, cat or "Другое", name, datetime.now().isoformat(), aid, "shared", bid))
        return web.json_response({"id": tid})

    async def bill_delete(request):
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        bid, name, _ = own_bill(fid, body.get("id"))
        # остановить повторение и убрать счёт; уже внесённые расходы остаются в истории
        q("UPDATE app_bills SET repeat=0 WHERE family_id=? AND name=?", (fid, name), commit=True)
        q("UPDATE tx SET app_bill_id=NULL WHERE app_bill_id=?", (bid,), commit=True)
        q("DELETE FROM app_bills WHERE id=?", (bid,), commit=True)
        return web.json_response({"ok": True})

    async def save_move(request):
        """Пополнить накопления (in) или снять с них (out)."""
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        sav = savings_account(fid)
        amount = num(body.get("amount"))
        ids = [a[0] for a in accounts_of(fid) if a[0] != sav]
        acc = body.get("account")
        if acc not in ids:
            raise web.HTTPBadRequest(text="account")
        if body.get("dir") == "out":
            if amount > account_balance(sav) + 0.001:
                raise web.HTTPBadRequest(text="not enough")
            ensure_schema()
            if amount > account_balance(sav) - allocated(fid) + 0.001:
                raise web.HTTPBadRequest(text="reserved")  # часть денег закреплена за целями
            fa, ta = sav, acc
        else:
            fa, ta = acc, sav
        q_insert("INSERT INTO transfers(family_id,from_acc,to_acc,amount,ts) VALUES(?,?,?,?,?)",
                 (fid, fa, ta, amount, datetime.now().isoformat()))
        return web.json_response({"ok": True})

    async def save_auto(request):
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        ensure_schema()
        if "pct" in body:
            try:
                pct = int(body["pct"])
            except (TypeError, ValueError):
                raise web.HTTPBadRequest(text="pct")
            if not 1 <= pct <= 90:
                raise web.HTTPBadRequest(text="pct")
            q("UPDATE families SET save_pct=? WHERE id=?", (pct, fid), commit=True)
        if "auto" in body:
            q("UPDATE families SET auto_save=? WHERE id=?", (1 if body["auto"] else 0, fid), commit=True)
        return web.json_response({"ok": True})

    async def save_delete(request):
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        sav = savings_account(fid)
        q("DELETE FROM transfers WHERE id=? AND family_id=? AND (from_acc=? OR to_acc=?)",
          (body.get("id"), fid, sav, sav), commit=True)
        return web.json_response({"ok": True})

    async def goal_add(request):
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        ensure_schema()
        name = str(body.get("name", "")).strip()[:40]
        if not name:
            raise web.HTTPBadRequest(text="name")
        target = num(body.get("target"))
        q_insert("INSERT INTO app_goals(family_id,name,target,saved) VALUES(?,?,?,0)", (fid, name, target))
        return web.json_response({"ok": True})

    async def goal_move(request):
        """Внести в цель из нераспределённых накоплений (in) или вернуть обратно (out)."""
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        ensure_schema()
        g = q("SELECT id,COALESCE(saved,0) FROM app_goals WHERE id=? AND family_id=?", (body.get("id"), fid), one=True)
        if not g:
            raise web.HTTPNotFound(text="goal")
        amount = num(body.get("amount"))
        if body.get("dir") == "out":
            if amount > g[1] + 0.001:
                raise web.HTTPBadRequest(text="not enough")
            new = g[1] - amount
        else:
            if amount > account_balance(savings_account(fid)) - allocated(fid) + 0.001:
                raise web.HTTPBadRequest(text="no free")
            new = g[1] + amount
        q("UPDATE app_goals SET saved=? WHERE id=?", (round(new, 2), g[0]), commit=True)
        return web.json_response({"ok": True})

    async def goal_delete(request):
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        ensure_schema()
        q("DELETE FROM app_goals WHERE id=? AND family_id=?", (body.get("id"), fid), commit=True)
        return web.json_response({"ok": True})

    def msg_payload(fid, uid):
        r = q("SELECT text,user_id,ts FROM app_msg WHERE family_id=?", (fid,), one=True)
        if not r or not r[0]:
            return None
        nm = q("SELECT name FROM users WHERE user_id=?", (r[1],), one=True)
        try:
            ts = datetime.fromisoformat(r[2]).strftime("%d.%m %H:%M")
        except Exception:
            ts = ""
        return {"text": r[0], "name": (nm[0] if nm and nm[0] else "Участник"), "ts": ts, "mine": r[1] == uid}

    async def msg_set(request):
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        ensure_schema()
        text = str(body.get("text", "")).strip()[:300]
        q("INSERT INTO app_msg(family_id,text,user_id,ts) VALUES(?,?,?,?)"
          " ON CONFLICT(family_id) DO UPDATE SET text=excluded.text,user_id=excluded.user_id,ts=excluded.ts",
          (fid, text, uid, datetime.now().isoformat()), commit=True)
        return web.json_response({"ok": True})

    async def status_set(request):
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        ensure_schema()
        text = str(body.get("text", "")).strip()[:40]
        q("INSERT INTO app_status(family_id,text) VALUES(?,?)"
          " ON CONFLICT(family_id) DO UPDATE SET text=excluded.text", (fid, text), commit=True)
        return web.json_response({"ok": True})

    async def plan_set(request):
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        ensure_schema()
        mode = "daily" if body.get("mode") == "daily" else "month"
        basis = body.get("basis") if body.get("basis") in ("min", "median", "mean") else "median"
        income = num(body.get("income") or 0, allow_zero=True)
        days = []
        for x in str(body.get("pay_days", "")).replace(",", " ").split():
            if x.isdigit() and 1 <= int(x) <= 31 and int(x) not in days:
                days.append(int(x))
        manual = body.get("manual")
        manual = None if manual in (None, "") else num(manual, allow_zero=True)
        rnext = 1 if body.get("reserve_next") else 0
        q("INSERT INTO app_plan(family_id,mode,basis,income,pay_days,manual,reserve_next) VALUES(?,?,?,?,?,?,?)"
          " ON CONFLICT(family_id) DO UPDATE SET mode=excluded.mode,basis=excluded.basis,income=excluded.income,"
          "pay_days=excluded.pay_days,manual=excluded.manual,reserve_next=excluded.reserve_next",
          (fid, mode, basis, income, " ".join(map(str, sorted(days[:2]))), manual, rnext), commit=True)
        return web.json_response({"ok": True})

    async def export(request):
        """Выгрузка операций в Excel: файл приходит в чат с ботом."""
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        now = datetime.now()
        period = body.get("period")
        if period == "week":
            since = (now - timedelta(days=7)).isoformat()
        elif period == "month":
            since = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
        elif period == "all":
            since = "0"
        else:
            raise web.HTTPBadRequest(text="period")
        rows = q("SELECT tx.ts, tx.type, tx.amount, tx.category, tx.note, COALESCE(a.name,''), COALESCE(u.name,''), tx.scope "
                 "FROM tx LEFT JOIN accounts a ON a.id=tx.account_id LEFT JOIN users u ON u.user_id=tx.user_id "
                 "WHERE tx.family_id=? AND tx.ts>=? AND (tx.scope='shared' OR tx.user_id=?) ORDER BY tx.ts",
                 (fid, since, uid))
        if not rows:
            return web.json_response({"count": 0})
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
            content, fname = buf.getvalue(), name + ".xlsx"
            ctype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        except ImportError:  # без openpyxl: CSV, открывается в Excel
            sbuf = io.StringIO()
            w = csv.writer(sbuf, delimiter=";")
            w.writerow(header)
            for r in data:
                w.writerow([str(x).replace(".", ",") if isinstance(x, float) else x for x in r])
            content, fname, ctype = sbuf.getvalue().encode("utf-8-sig"), name + ".csv", "text/csv"
        form = aiohttp.FormData()
        form.add_field("chat_id", str(uid))
        form.add_field("caption", f"Операций: {len(data)}")
        form.add_field("document", content, filename=fname, content_type=ctype)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
                async with s.post(f"https://api.telegram.org/bot{token}/sendDocument", data=form) as r:
                    ok = r.status == 200
        except aiohttp.ClientError:
            ok = False
        if not ok:
            logging.warning("экспорт: Telegram не принял файл")
            raise web.HTTPBadGateway(text="telegram")
        return web.json_response({"count": len(data)})

    async def limits_set(request):
        """Лимиты на месяц по категориям: пустое или 0 — лимит убирается."""
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        lim = body.get("limits") or {}
        for cat in EXP:
            if cat not in lim:
                continue
            v = lim[cat]
            amount = num(0 if v in (None, "") else v, allow_zero=True)
            if amount == 0:
                q("DELETE FROM limits WHERE family_id=? AND category=?", (fid, cat), commit=True)
            else:
                q("INSERT OR REPLACE INTO limits(family_id,category,amount) VALUES(?,?,?)", (fid, cat, amount), commit=True)
        ensure_schema()
        for cat, items in (body.get("subs") or {}).items():
            if cat not in SUBCATS or not isinstance(items, list):
                continue
            seen = []
            for it in items[:30]:
                if not isinstance(it, dict):
                    continue
                name = str(it.get("name", "")).strip()[:30]
                if not name or name in seen:
                    continue
                seen.append(name)
                old = str(it.get("old") or "").strip()
                if old and old != name:  # переименование: операции переезжают вместе с названием
                    q("UPDATE tx SET subcat=? WHERE family_id=? AND category=? AND subcat=?", (name, fid, cat, old), commit=True)
                it["_n"] = name
            q("DELETE FROM app_subcats WHERE family_id=? AND category=?", (fid, cat), commit=True)
            q("DELETE FROM app_sublimits WHERE family_id=? AND category=?", (fid, cat), commit=True)
            for it in items[:30]:
                name = it.get("_n") if isinstance(it, dict) else None
                if not name:
                    continue
                q_insert("INSERT INTO app_subcats(family_id,category,name) VALUES(?,?,?)", (fid, cat, name))
                v = it.get("limit")
                amount = num(0 if v in (None, "") else v, allow_zero=True)
                if amount > 0:
                    q("INSERT OR REPLACE INTO app_sublimits(family_id,category,sub,amount) VALUES(?,?,?,?)",
                      (fid, cat, name, amount), commit=True)
            # операции с удалёнными подкатегориями становятся «без подкатегории»
            q("UPDATE tx SET subcat=NULL WHERE family_id=? AND category=? AND subcat IS NOT NULL AND subcat NOT IN "
              "(SELECT name FROM app_subcats WHERE family_id=? AND category=?)", (fid, cat, fid, cat), commit=True)
        return web.json_response({"ok": True})

    async def set_theme(request):
        uid = auth(request)
        body = await request.json()
        theme = str(body.get("theme", ""))
        mode, _, rest = theme.partition(":")
        color, _, style = rest.partition(":")
        if mode not in THEME_MODES or color not in THEME_COLORS or style not in ("", "classic", "new"):
            raise web.HTTPBadRequest(text="theme")
        ensure_schema()
        q("INSERT INTO app_prefs(user_id,theme) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET theme=excluded.theme",
          (uid, theme), commit=True)
        return web.json_response({"ok": True})

    async def cats(request):
        """Расходы по категориям за выбранную неделю или месяц (off: 0 — текущий, -1 — прошлый и т.д.)."""
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        mode = "week" if body.get("mode") == "week" else "month"
        try:
            off = int(body.get("off", 0))
        except (TypeError, ValueError):
            off = 0
        off = max(-240, min(0, off))  # в будущее листать нельзя
        now = datetime.now()
        if mode == "week":
            start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
            start += timedelta(weeks=off)
            end = start + timedelta(days=7)
            last = end - timedelta(days=1)
            if start.month == last.month:
                label = f"{start.day}–{last.day} {MON_GEN[last.month - 1]}"
            else:
                label = f"{start.day} {MON_GEN[start.month - 1]} – {last.day} {MON_GEN[last.month - 1]}"
            if last.year != now.year:
                label += f" {last.year}"
        else:
            y, m0 = divmod(now.year * 12 + now.month - 1 + off, 12)
            y2, m2 = divmod(now.year * 12 + now.month + off, 12)
            start, end = datetime(y, m0 + 1, 1), datetime(y2, m2 + 1, 1)
            label = f"{MON_NOM[m0]} {y}"
        rows = q("SELECT category, SUM(amount) FROM tx WHERE family_id=? AND type='e' AND ts>=? AND ts<? AND " + VIS
                 + " GROUP BY category ORDER BY 2 DESC", (fid, start.isoformat(), end.isoformat(), uid))
        try:
            limits = {c: a for c, a in q("SELECT category, amount FROM limits WHERE family_id=?", (fid,))}
        except Exception:
            limits = {}
        ensure_schema()
        subs_out = {}
        sub_rows = q("SELECT category, COALESCE(subcat,''), SUM(amount) FROM tx WHERE family_id=? AND type='e' AND ts>=? AND ts<?"
                     " AND " + VIS + " GROUP BY 1,2", (fid, start.isoformat(), end.isoformat(), uid))
        sub_limits = {(c, s): a for c, s, a in q("SELECT category, sub, amount FROM app_sublimits WHERE family_id=?", (fid,))}
        for cat, names in subs_of(fid).items():
            if not names:
                continue
            by = {s: v for c, s, v in sub_rows if c == cat}
            items = [{"name": n, "sum": by.get(n, 0), "limit": sub_limits.get((cat, n))} for n in names]
            items = [i for i in items if i["sum"] or i["limit"]]
            total_cat = sum(v for c, s, v in sub_rows if c == cat)
            subs_out[cat] = {"items": items, "none": max(0, round(total_cat - sum(i["sum"] for i in items), 2))}
        # для нового стиля: движение денег по дням и операции за выбранный период
        period = (fid, start.isoformat(), end.isoformat(), uid)
        flow = q("SELECT substr(ts,1,10), SUM(CASE WHEN type='i' THEN amount ELSE 0 END),"
                 " SUM(CASE WHEN type='e' THEN amount ELSE 0 END) FROM tx WHERE family_id=? AND ts>=? AND ts<? AND "
                 + VIS + " GROUP BY 1 ORDER BY 1", period)
        txs = q("SELECT id,type,amount,category,note,ts,scope,user_id,subcat FROM tx WHERE family_id=? AND ts>=? AND ts<?"
                " AND " + VIS + " ORDER BY ts DESC LIMIT 500", period)
        return web.json_response({"mode": mode, "off": off, "label": label, "limits": limits, "subs": subs_out,
                                  "income": sum(r[1] for r in flow),
                                  "flow": [{"day": d, "in": i, "out": e} for d, i, e in flow],
                                  "tx": [{"id": t[0], "type": t[1], "amount": t[2], "category": t[3], "note": t[4],
                                          "ts": t[5], "personal": t[6] == "personal", "mine": t[7] == uid,
                                          "sub": t[8]} for t in txs],
                                  "total": sum(r[1] for r in rows),
                                  "cats": [{"name": c, "sum": v} for c, v in rows]})

    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/health", lambda r: web.Response(text="ok"))
    app.router.add_post("/api/data", data)
    app.router.add_post("/api/add", add)
    app.router.add_post("/api/delete", delete)
    app.router.add_post("/api/cats", cats)
    app.router.add_post("/api/theme", set_theme)
    app.router.add_post("/api/limits/set", limits_set)
    app.router.add_post("/api/export", export)
    app.router.add_post("/api/plan", plan_set)
    app.router.add_post("/api/msg", msg_set)
    app.router.add_post("/api/status", status_set)
    app.router.add_post("/api/save/move", save_move)
    app.router.add_post("/api/save/auto", save_auto)
    app.router.add_post("/api/save/delete", save_delete)
    app.router.add_post("/api/goal/add", goal_add)
    app.router.add_post("/api/goal/move", goal_move)
    app.router.add_post("/api/goal/delete", goal_delete)
    app.router.add_post("/api/shift/set", shift_set)
    app.router.add_post("/api/bill/add", bill_add)
    app.router.add_post("/api/bill/edit", bill_edit)
    app.router.add_post("/api/bill/pay", bill_pay)
    app.router.add_post("/api/bill/move", bill_move)
    app.router.add_post("/api/bill/order", bill_order)
    app.router.add_post("/api/bill/delete", bill_delete)
    return app


async def start_server(token, deps, port):
    runner = web.AppRunner(make_app(token, deps))
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    return runner
