"""Мини-приложение Telegram для Finans.py: веб-сервер + API.
Подключается из Finans.py, использует те же функции и ту же базу."""
import hmac, hashlib, json, os, time
from datetime import datetime
from urllib.parse import parse_qsl

from aiohttp import web

HERE = os.path.dirname(os.path.abspath(__file__))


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

    def auth(request):
        uid = check_init_data(request.headers.get("X-Init-Data", ""), token)
        if uid is None:
            raise web.HTTPUnauthorized(text="bad initData")
        return uid

    async def index(request):
        return web.FileResponse(os.path.join(HERE, "index.html"))

    async def data(request):
        uid = auth(request)
        fid = family_of(uid)
        accs = accounts_of(fid)
        month = datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
        sums = {t: q("SELECT COALESCE(SUM(amount),0) FROM tx WHERE family_id=? AND type=? AND ts>=? AND " + VIS,
                     (fid, t, month, uid), one=True)[0] for t in ("i", "e")}
        cats = q("SELECT category, SUM(amount) FROM tx WHERE family_id=? AND type='e' AND ts>=? AND " + VIS
                 + " GROUP BY category ORDER BY 2 DESC", (fid, month, uid))
        txs = q("SELECT id,type,amount,category,note,ts,account_id,scope,user_id FROM tx WHERE family_id=? AND "
                + VIS + " ORDER BY ts DESC LIMIT 50", (fid, uid))
        return web.json_response({
            "accounts": [{"id": a[0], "name": a[1], "balance": account_balance(a[0])} for a in accs],
            "active": active_account(uid, fid),
            "personal": is_personal(uid),
            "month": {"income": sums["i"], "expense": sums["e"]},
            "cats": [{"name": c, "sum": s} for c, s in cats],
            "tx": [{"id": t[0], "type": t[1], "amount": t[2], "category": t[3], "note": t[4], "ts": t[5],
                    "account": t[6], "personal": t[7] == "personal", "mine": t[8] == uid} for t in txs],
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
        ids = [a[0] for a in accounts_of(fid)]
        aid = body.get("account")
        if aid not in ids:
            aid = active_account(uid, fid)
        scope = "personal" if is_personal(uid) else "shared"
        tid = q_insert("INSERT INTO tx(family_id,user_id,type,amount,category,note,ts,account_id,scope)"
                       " VALUES(?,?,?,?,?,?,?,?,?)",
                       (fid, uid, typ, amount, cat, note, datetime.now().isoformat(), aid, scope))
        return web.json_response({"id": tid})

    async def delete(request):
        uid = auth(request)
        body = await request.json()
        fid = family_of(uid)
        q("DELETE FROM tx WHERE id=? AND family_id=? AND user_id=?", (body.get("id"), fid, uid), commit=True)
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/health", lambda r: web.Response(text="ok"))
    app.router.add_post("/api/data", data)
    app.router.add_post("/api/add", add)
    app.router.add_post("/api/delete", delete)
    return app


async def start_server(token, deps, port):
    runner = web.AppRunner(make_app(token, deps))
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    return runner
