"""Shared grocery-list Telegram bot with price comparison
(Hinam Plus Tnuvot, Telem Market Kadima, HaHishook)."""
import asyncio
import html
import logging
import os
import time

from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as KB, InputMediaPhoto, Update
from telegram.constants import ParseMode
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

import db
import icons
import matching as m
import sources

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("bot")
REFRESH_HOURS = float(os.environ.get("REFRESH_HOURS", "12"))
_refresh_lock = asyncio.Lock()
H = html.escape
LABEL = sources.SOURCES


# ---------- helpers ----------
def ils(x):
    return f"₪{x:.2f}".replace(".00", "")


def hh_of(update):
    """In a group chat the group itself is the shared list; in private chat it's the user's household."""
    chat = update.effective_chat
    if chat and chat.type in ("group", "supergroup"):
        if chat.id not in _known_groups:
            db.add_group(chat.id, chat.title)
            _known_groups.add(chat.id)
        return chat.id
    u = update.effective_user
    return db.household_of(u.id, u.first_name)


_known_groups = set()
SYNC_STALE_DAYS = float(os.environ.get("SYNC_STALE_DAYS", "3"))


async def alert(bot, text):
    """Problems go to the group(s); if the bot isn't in a group yet, to every user privately."""
    targets = db.group_ids() or db.all_users()
    for chat_id in targets:
        try:
            await bot.send_message(chat_id, "⚠️ " + text, parse_mode=ParseMode.HTML)
        except Exception as e:
            log.warning("alert to %s failed: %s", chat_id, e)


async def check_hishook_sync(bot):
    """Alert (max once a day) when a Chrome-synced catalog hasn't been synced for a few days."""
    if not db.get_setting("sync_link_sent"):
        return
    st_all = db.statuses()
    stale = []
    for src in sources.BROWSER_SYNCED:
        st = st_all.get(src)
        age_days = (time.time() - st["updated"]) / 86400 if st and st["updated"] else None
        if age_days is None or age_days >= SYNC_STALE_DAYS:
            stale.append(f"{LABEL[src]} ({f'{age_days:.0f} ימים' if age_days is not None else 'עוד לא סונכרן'})")
    last = float(db.get_setting("last_stale_alert", "0"))
    if not stale or time.time() - last < 86400:
        return
    db.set_setting("last_stale_alert", time.time())
    await alert(bot, "מחירים לא סונכרנו דרך Chrome: " + ", ".join(stale)
                + ". ייתכן שהסנכרון נכשל או שהמחשב כבוי.")


async def maybe_refresh(force=False):
    st = db.statuses()
    server_sources = [s for s in LABEL if s not in sources.BROWSER_SYNCED]
    stale = [s for s in server_sources if force or s not in st or time.time() - st[s]["updated"] > REFRESH_HOURS * 3600]
    if not stale or _refresh_lock.locked():
        return
    async with _refresh_lock:
        await sources.refresh(stale)


def offer_line(src, p, qty):
    if not p:
        return f"• {LABEL[src]}: לא נמצא"
    unit = f" ({ils(p['unit_price'])}/{p['unit']})" if p.get("unit_price") else ""
    total = f" · סה״כ {ils(p['price'] * qty)}" if qty > 1 else ""
    return f"• {LABEL[src]}: <b>{ils(p['price'])}</b>{unit}{total}\n   <i>{H(p['name'][:70])}</i>"


def item_icon(it):
    o = it["offers"]
    main = o.get("hinam") or o.get("telem") or o.get("hishook") or {}
    return icons.classify(it["text"], main.get("name", ""))


def item_image(it):
    o = it["offers"]
    for s in ("hinam", "telem", "hishook"):  # store CDNs first; HaHishook's site sits behind Cloudflare
        if o.get(s) and o[s].get("image"):
            return o[s]["image"]
    return None


async def edit(qry, text, kb=None, **kw):
    """Edit a bot message whether it is a photo card (caption) or plain text."""
    if qry.message and qry.message.photo:
        return await qry.edit_message_caption(caption=text, parse_mode=ParseMode.HTML, reply_markup=kb)
    return await qry.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb, **kw)


async def send_card(message, it):
    """Item card with the product photo when there is one; falls back to text if Telegram can't fetch it."""
    img = item_image(it)
    if img:
        try:
            return await message.reply_photo(photo=img, caption=item_card(it), parse_mode=ParseMode.HTML,
                                             reply_markup=item_kb(it))
        except Exception as e:
            log.info("photo failed (%s), sending text card", e)
    return await message.reply_text(item_card(it), parse_mode=ParseMode.HTML, reply_markup=item_kb(it))


SHORT = {"hinam": "חינם פלוס", "telem": "תלם", "hishook": "חישוק"}


def item_card(it):
    """Short card: one line per store, ✅ on the cheapest, % more for the rest, winner's product name."""
    o, qty = it["offers"], it["qty"]
    found = {s: o[s] for s in ("hinam", "telem", "hishook") if o.get(s)}
    # compare per 100g/ml when every store has it (different pack sizes), otherwise by price
    per_unit = len(found) > 1 and all(p.get("unit_price") for p in found.values())
    val = {s: (p["unit_price"] if per_unit else p["price"]) for s, p in found.items()}
    best = min(val, key=val.get) if val else None
    head = f"{item_icon(it)[2]} <b>{H(it['text'])}</b>" + (f" ×{qty}" if qty > 1 else "")
    lines = [head]
    for s in ("hinam", "telem", "hishook"):
        p = found.get(s)
        if not p:
            lines.append(f"➖ {SHORT[s]}  —")
            continue
        price = ils(p["price"] * qty)
        if s == best:
            mark = "🟢" if s == "hishook" else "✅"
            lines.append(f"{mark} {SHORT[s]}  <b>{price}</b>")
        else:
            pct = round((val[s] - val[best]) / val[best] * 100) if val[best] else 0
            lines.append(f"▫️ {SHORT[s]}  {price}" + (f"  <i>+{pct}%</i>" if pct > 0 else ""))
    if best:
        lines.append(f"<i>{H(found[best]['name'][:45])}</i>")
    if it["list"] == "hishook":
        lines.append("💾 ברשימת החישוק")
    return "\n".join(lines)


def item_kb(it):
    row = []
    if it["list"] != "hishook":  # always available: with a matched product or as a search link
        row.append(B("💾 לחישוק", callback_data=f"hs:{it['id']}"))
    row.append(B("🔁 מוצר אחר", callback_data=f"alt:{it['id']}"))
    row.append(B("🗑", callback_data=f"del:{it['id']}"))
    return KB([row])


def compute_offers(hh, it_id):
    it = db.item(it_id)
    offers = m.offers_for(hh, it["text"])
    db.set_offers(it_id, offers)
    return db.item(it_id)


async def notify_others(ctx, hh, me, text):
    if hh < 0:  # group chat: everyone already sees it
        return
    for uid in db.members(hh):
        if uid != me:
            try:
                await ctx.bot.send_message(uid, text, parse_mode=ParseMode.HTML)
            except Exception as e:
                log.warning("notify %s failed: %s", uid, e)


# ---------- commands ----------
HELP = (
    "👋 <b>בוט הקניות שלנו</b>\n\n"
    "פשוט שלחו הודעה, למשל:\n<code>חלב, 2 במבה, נייר טואלט</code>\n"
    "וכל פריט נכנס לרשימה המשותפת עם השוואת מחירים:\n"
    f"{LABEL['hinam']} · {LABEL['telem']} · החישוק\n\n"
    "/list – הרשימה (לחיצה על פריט = נקנה)\n"
    "/hishook – מה ששמרנו להזמנה מהחישוק\n"
    "/invite – קוד הצטרפות לבן/בת הזוג\n"
    "/sources – מצב מקורות המחירים\n"
    "/synclink – קישור חד-פעמי לסנכרון החישוק מ-Chrome\n"
    "/refresh – רענון מחירים עכשיו"
)


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    hh_of(update)
    if ctx.args:
        hh = db.join(update.effective_user.id, ctx.args[0], update.effective_user.first_name)
        if hh:
            await update.message.reply_text("✅ הצטרפת לרשימה המשותפת!")
    await update.message.reply_text(HELP, parse_mode=ParseMode.HTML)
    asyncio.create_task(maybe_refresh())


async def invite(update: Update, ctx):
    code = db.make_invite(hh_of(update))
    me = await ctx.bot.get_me()
    await update.message.reply_text(
        f"שלחו לבן/בת הזוג את הקישור הזה:\nhttps://t.me/{me.username}?start={code}\n\n"
        f"או שיכתבו לבוט: <code>/join {code}</code>", parse_mode=ParseMode.HTML)


async def join_cmd(update: Update, ctx):
    if not ctx.args:
        return await update.message.reply_text("כתבו: /join קוד")
    ok = db.join(update.effective_user.id, ctx.args[0], update.effective_user.first_name)
    await update.message.reply_text("✅ הצטרפת לרשימה המשותפת!" if ok else "❌ קוד לא נמצא")


def list_view(hh):
    its = db.items(hh)
    done = db.items(hh, status="done")
    if not its and not done:
        return "הרשימה ריקה 🎉 שלחו הודעה כדי להוסיף פריטים.", None
    tot = {"hinam": 0.0, "telem": 0.0}
    miss = {"hinam": 0, "telem": 0}
    lines = ["📝 <b>רשימת הקניות</b>"]
    rows = []
    its = sorted(its, key=lambda it: (item_icon(it)[0], it["id"]))
    last_dept = None
    for it in its:
        order, dept, emoji = item_icon(it)
        if dept != last_dept:
            rows.append([B(f"── {icons.DEPARTMENTS[order][1] if order < len(icons.DEPARTMENTS) else icons.OTHER[1]} {dept} ──",
                           callback_data="noop")])
            last_dept = dept
        o = it["offers"]
        prices = {s: o[s]["price"] * it["qty"] for s in tot if o.get(s)}
        for s in tot:
            if s in prices:
                tot[s] += prices[s]
            else:
                miss[s] += 1
        cheapest = min(prices, key=prices.get) if prices else None
        hs = " 🟢" if (m.hishook_saving(o) or 0) > 0 else ""
        where = f" · {LABEL[cheapest].split()[0]} {ils(prices[cheapest])}" if cheapest else ""
        label = f"⬜ {emoji} {it['text']}" + (f" ×{it['qty']}" if it['qty'] > 1 else "") + where + hs
        rows.append([B(label[:60], callback_data=f"done:{it['id']}")])
    if done:
        rows.append([B("── ✅ נקנו ──", callback_data="noop")])
    for it in done:
        rows.append([B(f"✅ {item_icon(it)[2]} {it['text']}"[:60], callback_data=f"undo:{it['id']}")])
    lines.append(" · ".join(
        f"{SHORT[s]} <b>{ils(tot[s])}</b>" + (f" (חסרים {miss[s]})" if miss[s] else "") for s in tot))
    lines.append("<i>לחיצה = נקנה · 🟢 זול יותר בחישוק</i>")
    rows.append([B("🧹 נקה שנקנו", callback_data="clear:done"), B("🔄 רענן", callback_data="list")])
    return "\n".join(lines), KB(rows)


async def list_cmd(update: Update, ctx):
    t, kb = list_view(hh_of(update))
    await update.message.reply_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)


def hishook_search_url(text):
    from urllib.parse import quote
    base = os.environ.get("HISHOOK_URL", "https://hahishook.com")
    return f"{base}/?s={quote(text)}&post_type=product"


def hishook_view(hh):
    its = db.items(hh, lst="hishook")
    if not its:
        return "רשימת החישוק ריקה. ליד כל מוצר יש כפתור 💾 לחישוק.", None
    total, saved, lines, rows = 0.0, 0.0, ["💾 <b>להזמנה מהחישוק</b>", ""], []
    for it in its:
        emoji = item_icon(it)[2]
        h = it["offers"].get("hishook")
        if h:
            cost = h["price"] * it["qty"]
            total += cost
            stores = [it["offers"][s]["price"] for s in ("hinam", "telem") if it["offers"].get(s)]
            if stores:
                saved += max(0.0, min(stores) * it["qty"] - cost)
            link = f'<a href="{H(h["url"])}">{H(h["name"][:40])}</a>' if h.get("url") else H(h["name"][:40])
            lines.append(f"{emoji} {link} ×{it['qty']} · {ils(cost)}")
        else:  # no matched product: keep it on the list with a search link
            lines.append(f'{emoji} {H(it["text"])} ×{it["qty"]} · <a href="{H(hishook_search_url(it["text"]))}">חיפוש בחישוק</a>')
        rows.append([B(f"🗑 {it['text']}"[:60], callback_data=f"del:{it['id']}")])
    lines += ["", f"סה״כ <b>{ils(total)}</b>" + (f" · חיסכון ~{ils(saved)}" if saved else "")]
    rows.append([B("🛍 פתח את החישוק", url=os.environ.get("HISHOOK_URL", "https://hahishook.com"))])
    rows.append([B("🧹 הזמנתי – נקה", callback_data="clear:hishook")])
    return "\n".join(lines), KB(rows)


async def hishook_cmd(update: Update, ctx):
    t, kb = hishook_view(hh_of(update))
    await update.message.reply_text(t, parse_mode=ParseMode.HTML, reply_markup=kb,
                                    disable_web_page_preview=True)


async def sources_cmd(update: Update, ctx):
    st = db.statuses()
    lines = ["📡 <b>מקורות מחירים</b>"]
    for s, label in LABEL.items():
        r = st.get(s)
        if not r:
            lines.append(f"⏳ {label}: עוד לא נטען")
            continue
        age = (time.time() - r["updated"]) / 3600
        icon = "✅" if not r["error"] else "⚠️"
        lines.append(f"{icon} {label}: {r['count']} מוצרים · לפני {age:.0f} שע׳"
                     + (f"\n   שגיאה: <code>{H(r['error'][:150])}</code>" if r["error"] else ""))
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def synclink_cmd(update: Update, ctx):
    base = os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL")
    if not base:
        return await update.message.reply_text("השרת עוד לא רץ עם כתובת ציבורית.")
    link = f"{base.rstrip('/')}/sync#k={db.import_key()}"
    db.set_setting("sync_link_sent", "1")
    try:  # the key only goes to a private chat, never to the group
        await ctx.bot.send_message(update.effective_user.id,
            "🔗 פתחו את הקישור הזה <b>פעם אחת</b> ב-Chrome של המחשב שמסנכרן את החישוק וחינם פלוס. "
            "הדפדפן יזכור אותו, ומאז הסנכרון רץ אוטומטית:\n" + link, parse_mode=ParseMode.HTML)
        if update.effective_chat.type != "private":
            await update.message.reply_text("שלחתי לך את הקישור בפרטי 🔒")
    except Exception:
        await update.message.reply_text("פתחו איתי צ'אט פרטי ושלחו /start, ואז נסו שוב.")


async def refresh_cmd(update: Update, ctx):
    msg = await update.message.reply_text("🔄 מרענן מחירים… (יכול לקחת כמה דקות)")
    await maybe_refresh(force=True)
    await msg.edit_text("✅ הסתיים. /sources לפרטים")


# ---------- free text = add items ----------
async def on_text(update: Update, ctx):
    hh = hh_of(update)
    parsed = m.parse_items(update.message.text)
    if not parsed:
        return
    await maybe_refresh()  # first run loads catalogs; afterwards only when stale
    asyncio.create_task(check_hishook_sync(ctx.bot))
    ids = [db.add_item(hh, t, q, update.effective_user.first_name) for t, q in parsed]
    its = [compute_offers(hh, i) for i in ids]
    if len(its) <= 4:
        for it in its:
            await send_card(update.message, it)
    else:
        t, kb = list_view(hh)
        await update.message.reply_text(f"✅ נוספו {len(its)} פריטים\n\n" + t, parse_mode=ParseMode.HTML, reply_markup=kb)
    names = ", ".join(H(t) + (f" ×{q}" if q > 1 else "") for t, q in parsed)
    await notify_others(ctx, hh, update.effective_user.id,
                        f"🛒 {H(update.effective_user.first_name or '')} הוסיף/ה: {names}")


# ---------- buttons ----------
async def on_button(update: Update, ctx):
    qry = update.callback_query
    hh = hh_of(update)
    data = qry.data
    act, _, rest = data.partition(":")
    await qry.answer()
    if act == "noop":
        return

    if act in ("list", "clear") and rest != "hishook":
        if act == "clear":
            db.clear(hh, "main", "done")
        else:  # refresh: re-match every open item against the latest catalogs and rules
            for it in db.items(hh):
                compute_offers(hh, it["id"])
        t, kb = list_view(hh)
        return await qry.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
    if act == "clear" and rest == "hishook":
        db.clear(hh, "hishook")
        return await qry.edit_message_text("🧹 רשימת החישוק נוקתה.")

    parts = rest.split(":")
    it = db.item(int(parts[0])) if parts and parts[0].isdigit() else None
    if not it or it["household_id"] != hh:
        return await edit(qry, "הפריט כבר לא קיים.")

    if act in ("done", "undo"):
        db.set_item(it["id"], status="done" if act == "done" else "open")
        t, kb = list_view(hh)
        return await qry.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
    if act == "del":
        was = it["list"]
        db.q("DELETE FROM items WHERE id=:i", i=it["id"])
        if was == "hishook" and "להזמנה מהחישוק" in (qry.message.text or ""):
            t, kb = hishook_view(hh)
            return await qry.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb,
                                               disable_web_page_preview=True)
        return await edit(qry, f"🗑 {H(it['text'])} הוסר.")
    if act == "hs":
        db.set_item(it["id"], list="hishook")
        it = db.item(it["id"])
        await notify_others(ctx, hh, update.effective_user.id, f"💾 {H(it['text'])} נשמר לחישוק")
        return await edit(qry, item_card(it), item_kb(it))
    if act == "alt":
        rows = []
        for s in ("hinam", "telem", "hishook"):
            for i, p in enumerate(m.candidates(it["text"], s, 3, strict=False)):
                rows.append([B(f"{LABEL[s].split()[0]} · {ils(p['price'])} · {p['name']}"[:62],
                               callback_data=f"pick:{it['id']}:{s}:{i}")])
        rows.append([B("↩️ חזרה", callback_data=f"back:{it['id']}")])
        return await edit(qry, f"בחרו את המוצר הנכון ל<b>{H(it['text'])}</b> (נזכור לפעם הבאה):", KB(rows))
    if act == "pick":
        s, i = parts[1], int(parts[2])
        cands = m.candidates(it["text"], s, 3, strict=False)
        if i < len(cands):
            db.set_pref(hh, m.norm(it["text"]), s, cands[i]["key"])
        it = compute_offers(hh, it["id"])
        img = item_image(it)
        if qry.message and qry.message.photo and img:  # show the newly chosen product's photo
            try:
                return await qry.edit_message_media(
                    InputMediaPhoto(img, caption=item_card(it), parse_mode=ParseMode.HTML), reply_markup=item_kb(it))
            except Exception as e:
                log.info("media edit failed: %s", e)
        return await edit(qry, item_card(it), item_kb(it))
    if act == "back":
        return await edit(qry, item_card(it), item_kb(it))


async def post_init(app: Application):
    await app.bot.set_my_commands([
        ("list", "רשימת הקניות"), ("hishook", "רשימת החישוק"), ("invite", "הזמנת בן/בת זוג"),
        ("sources", "מצב מקורות מחירים"), ("refresh", "רענון מחירים"),
        ("synclink", "קישור סנכרון החישוק"), ("start", "עזרה")])
    asyncio.create_task(maybe_refresh())


def build():
    db.init()
    app = Application.builder().token(os.environ["BOT_TOKEN"]).post_init(post_init).build()
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(CommandHandler("invite", invite))
    app.add_handler(CommandHandler("join", join_cmd))
    app.add_handler(CommandHandler("list", list_cmd))
    app.add_handler(CommandHandler(["hishook", "chishuk"], hishook_cmd))
    app.add_handler(CommandHandler("sources", sources_cmd))
    app.add_handler(CommandHandler("refresh", refresh_cmd))
    app.add_handler(CommandHandler("synclink", synclink_cmd))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    return app


if __name__ == "__main__":
    import server
    server.main()
