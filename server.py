"""Web server: Telegram webhook + HaHishook catalog sync endpoints.

HaHishook sits behind a Cloudflare browser check, so the catalog is read in the owner's own
Chrome (as a normal visitor) and handed to /sync-receive via postMessage; that page posts it to
/import/hishook with the import key the owner stored once by opening the /synclink link."""
import contextlib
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
HISHOOK_ORIGIN = "https://hahishook.com"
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
const st = document.getElementById('status'), key = localStorage.getItem('kniyot_import_key');
function done(state, msg) { st.dataset.state = state; st.textContent = msg;
  if (window.opener) window.opener.postMessage({kniyot: 'result', state, msg}, '%(origin)s'); }
async function report(err) { try { await fetch('/sync-error', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Import-Key': key || ''}, body: JSON.stringify({error: err})}); } catch (e) {} }
if (!key) done('error', '❌ אין מפתח סנכרון בדפדפן הזה. שלחו לבוט /synclink.');
else if (!window.opener) done('error', '❌ הדף צריך להיפתח מתוך החישוק.');
else {
  st.textContent = '⏳ ממתין לנתונים מהחישוק…';
  window.addEventListener('message', async (ev) => {
    if (ev.origin !== '%(origin)s' || !ev.data || ev.data.kniyot !== 'catalog') return;
    if (ev.data.error) { await report(ev.data.error); return done('error', '❌ ' + ev.data.error); }
    try {
      const r = await fetch('/import/hishook', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Import-Key': key}, body: JSON.stringify(ev.data.products)});
      const j = await r.json();
      if (!r.ok) { await report(j.error || ('HTTP ' + r.status)); return done('error', '❌ ' + (j.error || r.status)); }
      done('ok', '✅ סונכרנו ' + j.count + ' מוצרים');
    } catch (e) { await report(String(e)); done('error', '❌ ' + e); }
  });
  window.opener.postMessage({kniyot: 'ready'}, '%(origin)s');
}
""" % {"origin": HISHOOK_ORIGIN}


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


async def import_hishook(request: Request):
    if not _key_ok(request):
        return JSONResponse({"error": "bad key"}, status_code=403)
    try:
        prods = sources.parse_hishook(await request.json())
    except Exception as e:
        return JSONResponse({"error": f"bad payload: {e}"}, status_code=400)
    if len(prods) < 100:  # a real catalog has ~900 products; refuse obviously broken syncs
        await botapp.alert(tg.bot, f"סנכרון החישוק החזיר רק {len(prods)} מוצרים – לא עודכן.")
        return JSONResponse({"error": f"only {len(prods)} products"}, status_code=422)
    was_failing = db.get_setting("hishook_sync_failing") == "1"
    db.replace_catalog("hishook", prods)
    db.set_setting("hishook_sync_failing", "0")
    if was_failing:
        await botapp.alert(tg.bot, f"✅ סנכרון החישוק חזר לעבוד ({len(prods)} מוצרים).")
    return JSONResponse({"count": len(prods)})


async def sync_error(request: Request):
    if not _key_ok(request):
        return JSONResponse({"error": "bad key"}, status_code=403)
    err = str((await request.json()).get("error", "unknown"))[:300]
    db.source_error("hishook", err)
    db.set_setting("hishook_sync_failing", "1")
    await botapp.alert(tg.bot, f"סנכרון החישוק נכשל: <code>{botapp.H(err)}</code>")
    return JSONResponse({"ok": True})


async def health(request):
    st = db.statuses()
    return JSONResponse({s: {"count": r["count"], "age_h": round((time.time() - r["updated"]) / 3600, 1),
                             "error": r["error"]} for s, r in st.items()})


async def startup():
    await tg.initialize()
    await botapp.post_init(tg)
    if PUBLIC:
        await tg.bot.set_webhook(PUBLIC + HOOK_PATH, secret_token=SECRET, drop_pending_updates=True,
                                 allowed_updates=Update.ALL_TYPES)
    await tg.start()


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
    Route("/import/hishook", import_hishook, methods=["POST"]),
    Route("/sync-error", sync_error, methods=["POST"]),
    Route("/", health), Route("/health", health),
], lifespan=lifespan)


def main():
    if not PUBLIC:  # local development: long polling, no web server
        tg.run_polling(drop_pending_updates=True)
        return
    uvicorn.run(web, host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))


if __name__ == "__main__":
    main()
