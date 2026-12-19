"""Shared grocery-list Telegram bot with price comparison
(Hinam Plus Tnuvot, Telem Market Kadima, HaHishook)."""
import asyncio
import contextlib
import html
import logging
import os
import time

from telegram import (InlineKeyboardButton as B, InlineKeyboardMarkup as KB, InputMediaPhoto, MenuButtonWebApp,
                      Update, WebAppInfo)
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
    server_sources = [s for s in LABEL if s not in sources.BROWSER_SYNCED
                      and (s != "osher" or os.environ.get("OSHER_STORE_ID"))]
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
    main = o.get("hinam") or o.get("telem") or o.get("max") or o.get("hishook") or {}
    return icons.classify(it["text"], main.get("name", ""))


def item_image(it):
    o = it["offers"]
    for s in ("hinam", "telem", "max", "hishook"):  # store CDNs first; HaHishook's site sits behind Cloudflare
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


SHORT = {"hinam": "חינם פלוס", "telem": "תלם", "osher": "אושר עד", "hishook": "חישוק", "max": "מקס"}
REGULAR = ("hinam", "telem") + (("osher",) if os.environ.get("OSHER_STORE_ID") else ())  # weekly-shop stores
STORES = REGULAR + ("hishook", "max")
ALT = ("hishook", "max")  # alternative stores, each with its own "save for later" list
ALT_SITE = {"hishook": os.environ.get("HISHOOK_URL", "https://hahishook.com"),
            "max": os.environ.get("MAX_URL", "https://www.maxstock.co.il")}
ALT_MARK = {"hishook": "🟢", "max": "🟠"}  # "cheaper here" marks in the list


def pack_info(p, per_kg=False):
    """' · 80 ג׳ · ₪7.38/100ג׳' — pack size and price per 100 g/ml (per kg for fruit & veg), when known."""
    parts = []
    size = sources.parse_size(p.get("name", ""))
    if size:
        amt, kind = size
        if kind == "g":
            parts.append(f"{amt / 1000:g} ק״ג" if amt >= 1000 else f"{amt:g} ג׳")
        else:
            parts.append(f"{amt / 1000:g} ל׳" if amt >= 1000 else f"{amt:g} מ״ל")
    count = sources.parse_count(p.get("name", "")) if not size else None
    if count:
        parts.append(f"{count[0]} {count[1]} · {ils(p['price'] / count[0])}/יח׳")
    if p.get("unit_price"):
        grams = "גרם" in (p.get("unit") or "")
        if per_kg:
            parts.append(f"{ils(p['unit_price'] * 10)}/{'ק״ג' if grams else 'ליטר'}")
        else:
            parts.append(f"{ils(p['unit_price'])}/100{'ג׳' if grams else 'מ״ל'}")
    return "".join(f" · {x}" for x in parts)


def bar_of(v, best, width=8):
    """Price bar: cheapest = 3 blocks, the rest grow with how much more they cost (capped)."""
    n = 3 if not best else min(width, max(3, round(3 * v / best)))
    return "▰" * n


def item_card(it):
    """Short card: one line per store, ✅ on the cheapest, % more for the rest, winner's product name."""
    o, qty = it["offers"], it["qty"]
    found = {s: o[s] for s in STORES if o.get(s)}
    # compare per 100g/ml when every store has it (different pack sizes), otherwise by price
    # Compare like with like: per 100 g/ml when 2+ stores have it, else per unit (12 eggs, 32 rolls),
    # else by price. A store on a different basis is shown without a % and can't "win".
    grams = {s: p["unit_price"] for s, p in found.items() if p.get("unit_price")}
    counts = {s: sources.parse_count(p["name"]) for s, p in found.items()}
    counts = {s: c for s, c in counts.items() if c}
    words = [c[1] for c in counts.values()]
    word = max(set(words), key=words.count) if words else None
    per_count = {s: found[s]["price"] / c[0] for s, c in counts.items() if c[1] == word}
    if len(grams) >= 2:
        val = grams
    elif len(per_count) >= 2:
        val = per_count
    else:
        val = {s: p["price"] for s, p in found.items()}
    produce = item_icon(it)[0] == 0  # fruit & veg: compare per kilo
    basis = "g" if val is grams else ("n" if val is per_count else "p")

    def show(s):  # the number we rank by, in words: ₪1.58/100ג׳ · ₪15.80/ק״ג · ₪1.12/ביצה · ₪7.90
        v, p = val[s], found[s]
        if basis == "g":
            g = "גרם" in (p.get("unit") or "")
            if produce:
                return f"{ils(v * 10)}/{'ק״ג' if g else 'ליטר'}"
            return f"{ils(v)}/100{'ג׳' if g else 'מ״ל'}"
        if basis == "n":
            return f"{ils(v)}/יח׳"
        return ils(v * qty)

    def pack(p):  # small grey line: total price · pack size
        size = sources.parse_size(p.get("name", ""))
        bits = [ils(p["price"] * qty)] if basis != "p" else []
        if size:
            amt, kind = size
            bits.append((f"{amt / 1000:g} ק״ג" if amt >= 1000 else f"{amt:g} ג׳") if kind == "g"
                        else (f"{amt / 1000:g} ל׳" if amt >= 1000 else f"{amt:g} מ״ל"))
        elif sources.parse_count(p.get("name", "")):
            c = sources.parse_count(p["name"])
            bits.append(f"{c[0]} {c[1]}")
        return " · ".join(bits)

    head = f"{item_icon(it)[2]} <b>{H(it['text'])}</b>" + (f" ×{qty}" if qty > 1 else "")
    lines = [head]
    fixed = db.get_setting(f"fixed:{it['id']}")
    if fixed:
        lines.append(f"<i>✏️ {H(fixed)}</i>")
    osher_on = bool(os.environ.get("OSHER_STORE_ID"))
    regular = [s for s in REGULAR if s != "osher" or osher_on]
    ranked = sorted([s for s in regular if s in val], key=val.get)
    top = ranked[0] if ranked else None
    for i, s in enumerate(ranked, 1):
        p = found[s]
        if i == 1:
            lines.append(f"✅ 1. {SHORT[s]}  <b>{show(s)}</b>")

        else:
            pct = round((val[s] - val[top]) / val[top] * 100) if val[top] else 0
            lines.append(f"{i}. {SHORT[s]}  {show(s)}" + (f"  <i>+{pct}%</i>" if pct > 0 else ""))
        if p.get("alt"):
            lines.append(f"      <i>≈ {H(p['name'][:38])}</i>")
    for s in regular:  # in the store but not comparable (no weight / different unit)
        if s in found and s not in ranked:
            lines.append(f"▫️ {SHORT[s]}  {ils(found[s]['price'] * qty)}  <i>· בלי משקל</i>")
    missing = [SHORT[s] for s in regular if s not in found]
    if missing:
        lines.append(f"<i>➖ אין ב{', '.join(missing)}</i>")
    lines.append("<i>── חנויות הנחה ──</i>")
    for s in ALT:
        p = found.get(s)
        if not p:
            continue
        if s in val and top:
            diff = round((val[s] - val[top]) / val[top] * 100) if val[top] else 0
            if diff < 0:
                lines.append(f"{ALT_MARK[s]} {SHORT[s]}  <b>{show(s)}</b>  <i>{diff}% מ{SHORT[top]}</i>")
            else:
                lines.append(f"▫️ {SHORT[s]}  {show(s)}" + (f"  <i>+{diff}%</i>" if diff > 0 else ""))
        elif s in val:
            lines.append(f"▫️ {SHORT[s]}  {show(s)}")
        else:
            lines.append(f"▫️ {SHORT[s]}  {ils(p['price'] * qty)}  <i>· בלי משקל</i>")
        lines.append(f"      <i>{'≈ ' if p.get('alt') else ''}{H(p['name'][:38])}</i>")
    gone = [SHORT[s] for s in ALT if s not in found]
    if gone:
        lines.append(f"<i>➖ אין ב{', '.join(gone)}</i>")
    if top and not found[top].get("alt"):
        sub = H(found[top]['name'][:40]) + (f" · {ils(found[top]['price'] * qty)}" if basis != "p" else "")
        lines.insert(3 if fixed else 2, f"      <i>{sub}</i>")
    if it["list"] in ALT:
        lines.append(f"💾 ברשימת {SHORT[it['list']]}")
    return "\n".join(lines)


def item_kb(it):
    row = []
    if it["list"] not in ALT:  # always available: with a matched product or as a search link
        row.append(B("💾 חישוק", callback_data=f"hs:{it['id']}"))
        row.append(B("💾 מקס", callback_data=f"mx:{it['id']}"))
    row.append(B("🔁 מוצר אחר", callback_data=f"alt:{it['id']}"))
    row.append(B("🗑", callback_data=f"del:{it['id']}"))
    return KB([row])


def compute_offers(hh, it_id):
    it = db.item(it_id)
    fixed, changes = m.correct(it["text"])
    if changes:  # typo: keep the item under its correct name, and say so on the card
        db.set_item(it_id, text=fixed)
        db.set_setting(f"fixed:{it_id}", " · ".join(f"{w} ← {c}" for w, c in changes))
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
    "/max – מה ששמרנו לקנייה במקס סטוק\n"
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


def list_view(hh, private=None):
    """Grouped, coloured list in the message text; one row of buttons per item:
    tap the item = bought (disappears, undo available), 💾 = move to the HaHishook list."""
    if private is None:
        private = hh > 0  # groups have negative ids
    its = sorted(db.items(hh), key=lambda it: (item_icon(it)[0], it["id"]))
    last = db.get_setting(f"last_bought:{hh}")
    undo = db.item(int(last)) if last and last.isdigit() else None
    if undo and (undo["household_id"] != hh or undo["status"] != "done"):
        undo = None
    if not its:
        kb = KB([[B(f"↩️ החזר: {undo['text']}"[:40], callback_data=f"undo:{undo['id']}")]]) if undo else None
        return "🎉 הרשימה ריקה. שלחו הודעה כדי להוסיף פריטים.", kb
    active = [s for s in REGULAR if s != "osher" or os.environ.get("OSHER_STORE_ID")]
    tot, miss = {s: 0.0 for s in active}, {s: 0 for s in active}
    body, rows, last_dept = [], [], None
    for it in its:
        order, dept, emoji = item_icon(it)
        if dept != last_dept:
            body.append(f"\n{icons.color(order)} <b>{dept}</b>")
            last_dept = dept
        o = it["offers"]
        prices = {s: o[s]["price"] * it["qty"] for s in tot if o.get(s)}
        for s in tot:
            if s in prices:
                tot[s] += prices[s]
            else:
                miss[s] += 1
        cheapest = min(prices, key=prices.get) if prices else None
        where = f" · {SHORT[cheapest]} {ils(prices[cheapest])}" if cheapest else ""
        hs = "".join(f" {ALT_MARK[a]}" for a in ALT if (m.alt_saving(o, a) or 0) > 0)
        qty = f" ×{it['qty']}" if it["qty"] > 1 else ""
        body.append(f"{emoji} {H(it['text'])}{qty}<i>{where}</i>{hs}")
    head = [f"📝 <b>רשימת קניות</b> · {len(its)} פריטים",
            " · ".join(f"{SHORT[s]} <b>{ils(tot[s])}</b>" + (f" (חסר {miss[s]})" if miss[s] else "") for s in tot)]
    foot = ["", "<i>🟢 זול בחישוק · 🟠 זול במקס</i>"]
    rows.append([app_button(hh, private)])
    nav = [B("🔄 רענן", callback_data="list")]
    if undo:
        nav.insert(0, B(f"↩️ החזר: {undo['text']}"[:30], callback_data=f"undo:{undo['id']}"))
    rows.append(nav)
    return "\n".join(head + body + foot), KB(rows)


def list_data(hh):
    """Everything the mini app shows: totals, items grouped by department, undo."""
    its = sorted(db.items(hh), key=lambda it: (item_icon(it)[0], it["id"]))
    tot, miss = {s: 0.0 for s in ("hinam", "telem")}, {s: 0 for s in ("hinam", "telem")}
    groups = []
    for it in its:
        order, dept, emoji = item_icon(it)
        if not groups or groups[-1]["dept"] != dept:
            groups.append({"dept": dept, "order": order, "items": []})
        o, q_ = it["offers"], it["qty"]
        prices = {s: round(o[s]["price"] * q_, 2) for s in STORES if o.get(s)}
        for s in tot:
            if s in prices:
                tot[s] += prices[s]
            else:
                miss[s] += 1
        reg = {s: p for s, p in prices.items() if s in tot}
        cheapest = min(reg, key=reg.get) if reg else None
        groups[-1]["items"].append({
            "id": it["id"], "text": it["text"], "qty": q_, "emoji": emoji,
            "cheap": {"store": SHORT[cheapest], "price": reg[cheapest]} if cheapest else None,
            "alt": [a_ for a_ in ALT if (m.alt_saving(o, a_) or 0) > 0],
            "stores": [{"store": SHORT[s], "price": prices[s],
                        "name": o[s].get("name", ""), "best": s == cheapest} for s in STORES if s in prices],
        })
    last = db.get_setting(f"last_bought:{hh}")
    undo = db.item(int(last)) if last and last.isdigit() else None
    if undo and (undo["household_id"] != hh or undo["status"] != "done"):
        undo = None
    return {"count": len(its), "groups": groups,
            "totals": [{"store": SHORT[s], "total": round(tot[s], 2), "missing": miss[s]} for s in tot],
            "undo": {"id": undo["id"], "text": undo["text"]} if undo else None}


def list_action(hh, act, item_id):
    it = db.item(item_id)
    if not it or it["household_id"] != hh:
        return False
    if act == "buy":
        db.set_item(item_id, status="done")
        db.set_setting(f"last_bought:{hh}", item_id)
    elif act == "undo":
        db.set_item(item_id, status="open")
        db.set_setting(f"last_bought:{hh}", "")
    elif act in ("hishook", "max"):
        db.set_item(item_id, list=act)
    elif act == "del":
        db.set_item(item_id, status="deleted")
    else:
        return False
    return True


def app_button(hh, private):
    """Private chat: a Web App button. Group: Telegram only allows a t.me link to the bot's main mini app."""
    base = (os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
    if private:
        return B("📋 פתח את הרשימה", web_app=WebAppInfo(url=f"{base}/app"))
    return B("📋 פתח את הרשימה", url=f"https://t.me/{BOT_USERNAME[0]}?startapp=g{abs(hh)}")


BOT_USERNAME = [""]


async def list_cmd(update: Update, ctx):
    msg = await update.message.reply_text("⏳ טוען את הרשימה…")
    t, kb = list_view(hh_of(update))
    await msg.edit_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)


def alt_search_url(store, text):
    from urllib.parse import quote
    return f"{ALT_SITE[store]}/?s={quote(text)}&post_type=product"


def alt_view(hh, store="hishook"):
    name = SHORT[store]
    its = db.items(hh, lst=store)
    if not its:
        return f"רשימת {name} ריקה. ליד כל מוצר יש כפתור 💾 {name}.", None
    total, saved, rows = 0.0, 0.0, []
    lines = [f"💾 <b>לקנייה ב{'חישוק' if store == 'hishook' else 'מקס סטוק'}</b>", ""]
    for it in its:
        emoji = item_icon(it)[2]
        h = it["offers"].get(store)
        if h:
            cost = h["price"] * it["qty"]
            total += cost
            stores = [it["offers"][s]["price"] for s in REGULAR if it["offers"].get(s)]
            if stores:
                saved += max(0.0, min(stores) * it["qty"] - cost)
            link = f'<a href="{H(h["url"])}">{H(h["name"][:40])}</a>' if h.get("url") else H(h["name"][:40])
            lines.append(f"{emoji} {link} ×{it['qty']} · {ils(cost)}")
        else:  # no matched product: keep it on the list with a search link
            lines.append(f'{emoji} {H(it["text"])} ×{it["qty"]} · '
                         f'<a href="{H(alt_search_url(store, it["text"]))}">חיפוש ב{name}</a>')
        rows.append([B(f"🗑 {it['text']}"[:60], callback_data=f"del:{it['id']}")])
    lines += ["", f"סה״כ <b>{ils(total)}</b>" + (f" · חיסכון ~{ils(saved)}" if saved else "")]
    rows.append([B(f"🛍 פתח את {name}", url=ALT_SITE[store])])
    rows.append([B("🧹 קניתי – נקה", callback_data=f"clear:{store}")])
    return "\n".join(lines), KB(rows)


def hishook_view(hh):
    return alt_view(hh, "hishook")


async def max_cmd(update: Update, ctx):
    t, kb = alt_view(hh_of(update), "max")
    await update.message.reply_text(t, parse_mode=ParseMode.HTML, reply_markup=kb,
                                    disable_web_page_preview=True)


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
    if act not in ("buy", "hsl", "mxl", "list"):
        await qry.answer()
    if act == "noop":
        return

    if act in ("list", "clear") and rest not in ALT:
        if act == "clear":
            await qry.answer()
            db.clear(hh, "main", "done")
        else:  # refresh: re-match every open item, showing progress
            await qry.answer("🔄 מעדכן מחירים…")
            its = db.items(hh)
            step = max(1, len(its) // 4)
            for n, it in enumerate(its, 1):
                compute_offers(hh, it["id"])
                if n % step == 0 and n < len(its):
                    try:
                        await qry.edit_message_text(f"🔄 מעדכן מחירים… {round(n / len(its) * 100)}%")
                    except Exception:
                        pass
        t, kb = list_view(hh)
        return await qry.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
    if act == "clear" and rest in ALT:
        db.clear(hh, rest)
        return await qry.edit_message_text(f"🧹 רשימת {SHORT[rest]} נוקתה.")

    parts = rest.split(":")
    it = db.item(int(parts[0])) if parts and parts[0].isdigit() else None
    if not it or it["household_id"] != hh:
        if act in ("buy", "hsl", "mxl"):
            await qry.answer("הפריט כבר לא ברשימה")
            t, kb = list_view(hh)
            return await qry.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
        return await edit(qry, "הפריט כבר לא קיים.")

    if act in ("buy", "done"):  # one tap: bought -> gone from the list, undo button appears
        db.set_item(it["id"], status="done")
        db.set_setting(f"last_bought:{hh}", it["id"])
        await qry.answer(f"✅ {it['text']} נקנה")
        t, kb = list_view(hh)
        return await qry.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
    if act == "undo":
        db.set_item(it["id"], status="open")
        db.set_setting(f"last_bought:{hh}", "")
        t, kb = list_view(hh)
        return await qry.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
    if act in ("hsl", "mxl"):  # from the list: move to the HaHishook / Max Stock list in one tap
        store = "hishook" if act == "hsl" else "max"
        db.set_item(it["id"], list=store)
        await qry.answer(f"💾 {it['text']} עבר לרשימת {SHORT[store]}")
        t, kb = list_view(hh)
        return await qry.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb)
    if act == "del":
        was = it["list"]
        db.q("DELETE FROM items WHERE id=:i", i=it["id"])
        if was in ALT and "לקנייה ב" in (qry.message.text or ""):
            t, kb = alt_view(hh, was)
            return await qry.edit_message_text(t, parse_mode=ParseMode.HTML, reply_markup=kb,
                                               disable_web_page_preview=True)
        return await edit(qry, f"🗑 {H(it['text'])} הוסר.")
    if act in ("hs", "mx"):
        store = "hishook" if act == "hs" else "max"
        db.set_item(it["id"], list=store)
        it = db.item(it["id"])
        await notify_others(ctx, hh, update.effective_user.id, f"💾 {H(it['text'])} נשמר ל{SHORT[store]}")
        return await edit(qry, item_card(it), item_kb(it))
    if act == "alt":
        rows = []
        for s in STORES:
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
        ("list", "רשימת הקניות"), ("hishook", "רשימת החישוק"), ("max", "רשימת מקס סטוק"), ("invite", "הזמנת בן/בת זוג"),
        ("sources", "מצב מקורות מחירים"), ("refresh", "רענון מחירים"),
        ("synclink", "קישור סנכרון החישוק"), ("start", "עזרה")])
    BOT_USERNAME[0] = (await app.bot.get_me()).username
    base = (os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
    if base:  # the "📋 רשימה" button next to the message box in private chat
        with contextlib.suppress(Exception):
            await app.bot.set_chat_menu_button(menu_button=MenuButtonWebApp("📋 רשימה", WebAppInfo(f"{base}/app")))
    asyncio.create_task(maybe_refresh())


def build():
    db.init()
    app = Application.builder().token(os.environ["BOT_TOKEN"]).post_init(post_init).build()
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(CommandHandler("invite", invite))
    app.add_handler(CommandHandler("join", join_cmd))
    app.add_handler(CommandHandler("list", list_cmd))
    app.add_handler(CommandHandler(["hishook", "chishuk"], hishook_cmd))
    app.add_handler(CommandHandler("max", max_cmd))
    app.add_handler(CommandHandler("sources", sources_cmd))
    app.add_handler(CommandHandler("refresh", refresh_cmd))
    app.add_handler(CommandHandler("synclink", synclink_cmd))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    return app


if __name__ == "__main__":
    import server
    server.main()
