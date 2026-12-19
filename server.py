"""Web server: Telegram webhook + HaHishook catalog sync endpoints.

HaHishook sits behind a Cloudflare browser check, so the catalog is read in the owner's own
Chrome (as a normal visitor) and handed to /sync-receive via postMessage; that page posts it to
/import/hishook with the import key the owner stored once by opening the /synclink link."""
import asyncio
import contextlib
import json
import logging
import os
import time

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse
from starlette.routing import Route
from telegram import Update

import app as botapp
import db
import sources

log = logging.getLogger("server")
TOKEN = os.environ["BOT_TOKEN"]
PUBLIC = (os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
HOOK_PATH = "/tg-" + TOKEN.split(":")[0]
SECRET = os.environ.get("WEBHOOK_SECRET")
SYNC_ORIGINS = {"https://hahishook.com": "hishook", "https://www.hinam-plus.com": "hinam",
                "https://www.maxstock.co.il": "max"}
tg = botapp.build()

PAGE = """<!doctype html><html dir="rtl" lang="he"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>סנכרון החישוק</title>
<body style="font-family:system-ui;max-width:560px;margin:40px auto;padding:0 16px;line-height:1.6">
<h2>🛒 סנכרון החישוק</h2><p id="status" data-state="idle">%s</p>
<script>%s</script></body></html>"""

SAVE_KEY_JS = """
const m = location.hash.match(/k=([^&]+)/), st = document.getElementById('status');
if (m) { localStorage.setItem('kniyot_import_key', m[1]); history.replaceState(null, '', location.pathname); }
const ok = !!localStorage.getItem('kniyot_import_key');
st.dataset.state = ok ? 'ok' : 'error';
st.textContent = ok ? '✅ הדפדפן הזה מחובר לסנכרון. אפשר לסגור את הדף.' : '❌ אין מפתח. שלחו לבוט /synclink ופתחו את הקישור.';
"""

RECEIVE_JS = """
const ORIGINS = %(origins)s;
const st = document.getElementById('status'), key = localStorage.getItem('kniyot_import_key');
let opener = window.opener, openerOrigin = null;
function done(state, msg) { st.dataset.state = state; st.textContent = msg;
  if (opener && openerOrigin) opener.postMessage({kniyot: 'result', state, msg}, openerOrigin); }
async function report(source, err) { try { await fetch('/sync-error/' + source, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Import-Key': key || ''}, body: JSON.stringify({error: err})}); } catch (e) {} }
if (!key) st.textContent = '❌ אין מפתח סנכרון בדפדפן הזה. שלחו לבוט /synclink.';
else if (!opener) st.textContent = '❌ הדף צריך להיפתח מתוך אתר החנות.';
else {
  st.textContent = '⏳ ממתין לנתונים…';
  window.addEventListener('message', async (ev) => {
    const source = ORIGINS[ev.origin];
    if (!source || !ev.data || ev.data.kniyot !== 'catalog') return;
    openerOrigin = ev.origin;
    if (ev.data.error) { await report(source, ev.data.error); return done('error', '❌ ' + ev.data.error); }
    try {
      const r = await fetch('/import/' + source, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Import-Key': key}, body: JSON.stringify(ev.data.products)});
      const j = await r.json();
      if (!r.ok) { await report(source, j.error || ('HTTP ' + r.status)); return done('error', '❌ ' + (j.error || r.status)); }
      done('ok', '✅ ' + source + ': סונכרנו ' + j.count + ' מוצרים');
    } catch (e) { await report(source, String(e)); done('error', '❌ ' + e); }
  });
  for (const o of Object.keys(ORIGINS)) { try { opener.postMessage({kniyot: 'ready'}, o); } catch (e) {} }
}
""" % {"origins": json.dumps(SYNC_ORIGINS)}


def _key_ok(request):
    return request.headers.get("X-Import-Key") == db.import_key()


async def telegram_hook(request: Request):
    if SECRET and request.headers.get("X-Telegram-Bot-Api-Secret-Token") != SECRET:
        return PlainTextResponse("forbidden", status_code=403)
    await tg.update_queue.put(Update.de_json(await request.json(), tg.bot))
    return PlainTextResponse("ok")


async def sync_page(request):
    return HTMLResponse(PAGE % ("…", SAVE_KEY_JS))


async def sync_receive(request):
    return HTMLResponse(PAGE % ("…", RECEIVE_JS))


async def import_catalog(request: Request):
    src = request.path_params["source"]
    if not _key_ok(request):
        return JSONResponse({"error": "bad key"}, status_code=403)
    if src not in sources.PARSERS:
        return JSONResponse({"error": "unknown source"}, status_code=404)
    label = botapp.LABEL[src]
    try:
        prods = sources.PARSERS[src](await request.json())
    except Exception as e:
        return JSONResponse({"error": f"bad payload: {e}"}, status_code=400)
    if len(prods) < sources.MIN_PRODUCTS[src]:  # refuse obviously broken syncs
        db.source_error(src, f"only {len(prods)} products")
        await botapp.alert(tg.bot, f"סנכרון {label} החזיר רק {len(prods)} מוצרים – לא עודכן.")
        return JSONResponse({"error": f"only {len(prods)} products"}, status_code=422)
    was_failing = db.get_setting(f"{src}_sync_failing") == "1"
    db.replace_catalog(src, prods)
    db.set_setting(f"{src}_sync_failing", "0")
    if was_failing:
        await botapp.alert(tg.bot, f"✅ סנכרון {label} חזר לעבוד ({len(prods)} מוצרים).")
    return JSONResponse({"count": len(prods)})


async def sync_error(request: Request):
    src = request.path_params["source"]
    if not _key_ok(request) or src not in sources.PARSERS:
        return JSONResponse({"error": "bad key"}, status_code=403)
    err = str((await request.json()).get("error", "unknown"))[:300]
    db.source_error(src, err)
    db.set_setting(f"{src}_sync_failing", "1")
    await botapp.alert(tg.bot, f"סנכרון {botapp.LABEL[src]} נכשל: <code>{botapp.H(err)}</code>")
    return JSONResponse({"ok": True})


async def osher_stores_page(request):
    """List Osher Ad branches so the owner can pick one (set OSHER_STORE_ID in Render)."""
    import asyncio as _a
    try:
        rows = await _a.to_thread(sources.osher_stores)
    except Exception as e:
        return PlainTextResponse(f"error: {e}", status_code=502)
    rows.sort(key=lambda r: (r[2] or "", r[1] or ""))
    return PlainTextResponse("\n".join(f"{sid}\t{city}\t{name}" for sid, name, city in rows))


# ---------- mini app (/app): the shopping list as a page inside Telegram ----------
def _webapp_user(request):
    """Check Telegram's signature on initData -> (user dict, start_param) or None."""
    import hashlib
    import hmac
    from urllib.parse import parse_qsl
    raw = request.headers.get("X-Init-Data", "")
    data = dict(parse_qsl(raw, keep_blank_values=True))
    got = data.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    if not got or not hmac.compare_digest(hmac.new(key, check.encode(), hashlib.sha256).hexdigest(), got):
        return None
    if time.time() - int(data.get("auth_date", "0")) > 7 * 86400:
        return None
    return json.loads(data.get("user", "{}")), data.get("start_param", "")


async def _hh(request):
    who = _webapp_user(request)
    if not who or not who[0].get("id"):
        return None
    user, start = who
    if start.startswith("g") and start[1:].isdigit():  # opened from the group: must be a member
        chat = -int(start[1:])
        try:
            mem = await tg.bot.get_chat_member(chat, user["id"])
        except Exception:
            return None
        return chat if mem.status in ("creator", "administrator", "member", "restricted") else None
    groups = db.group_ids()  # private chat: the group list if the user is in exactly one group
    mine = []
    for g in groups:
        with contextlib.suppress(Exception):
            if (await tg.bot.get_chat_member(g, user["id"])).status in ("creator", "administrator", "member"):
                mine.append(g)
    return mine[0] if len(mine) == 1 else db.household_of(user["id"], user.get("first_name"))


_PAGE = open(os.path.join(os.path.dirname(__file__), "miniapp.html"), encoding="utf-8").read()


async def miniapp(request):
    return HTMLResponse(_PAGE)


async def api_list(request):
    hh = await _hh(request)
    if hh is None:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    return JSONResponse(botapp.list_data(hh))


async def api_act(request):
    hh = await _hh(request)
    if hh is None:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    ok = botapp.list_action(hh, request.path_params["act"], int(request.path_params["item"]))
    return JSONResponse({"ok": ok}, status_code=200 if ok else 400)


async def health(request):
    st = db.statuses()
    return JSONResponse({s: {"count": r["count"], "age_h": round((time.time() - r["updated"]) / 3600, 1),
                             "error": r["error"]} for s, r in st.items()})


async def startup():
    await tg.initialize()
    await botapp.post_init(tg)
    if PUBLIC:
        # Render's free plan sleeps; the message that wakes it is waiting in Telegram's queue,
        # so never drop pending updates, and only (re)register when the URL actually changed.
        info = await tg.bot.get_webhook_info()
        if info.url != PUBLIC + HOOK_PATH:
            await tg.bot.set_webhook(PUBLIC + HOOK_PATH, secret_token=SECRET, drop_pending_updates=False,
                                     allowed_updates=Update.ALL_TYPES)
    await tg.start()
    if PUBLIC and os.environ.get("KEEP_AWAKE", "1") == "1":
        asyncio.create_task(keep_awake())


async def keep_awake():
    """Ping our own public URL every 10 minutes so the first /list doesn't wait ~20-50s for a cold start."""
    import httpx
    async with httpx.AsyncClient(timeout=20) as c:
        while True:
            await asyncio.sleep(600)
            try:
                await c.get(PUBLIC + "/health")
            except Exception as e:
                log.info("keep-awake ping failed: %s", e)


async def shutdown():
    await tg.stop()
    await tg.shutdown()


@contextlib.asynccontextmanager
async def lifespan(_app):
    await startup()
    yield
    await shutdown()


web = Starlette(routes=[
    Route(HOOK_PATH, telegram_hook, methods=["POST"]),
    Route("/sync", sync_page), Route("/sync-receive", sync_receive),
    Route("/import/{source}", import_catalog, methods=["POST"]),
    Route("/sync-error/{source}", sync_error, methods=["POST"]),
    Route("/osher-stores", osher_stores_page),
    Route("/app", miniapp), Route("/api/list", api_list),
    Route("/api/{act}/{item:int}", api_act, methods=["POST"]),
    Route("/", health), Route("/health", health),
], lifespan=lifespan)


def main():
    if not PUBLIC:  # local development: long polling, no web server
        tg.run_polling(drop_pending_updates=True)
        return
    uvicorn.run(web, host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))


if __name__ == "__main__":
    main()
