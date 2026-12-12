"""Price sources: each returns a list of products
{key, name, price, unit_price (per 100g/100ml/unit or None), unit, url}."""
import asyncio
import logging
import os
import re

import httpx

import db

log = logging.getLogger("sources")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
      "Accept-Language": "he-IL,he;q=0.9"}

SOURCES = {
    "hishook": "החישוק",
    "max": "מקס סטוק",
    "hinam": os.environ.get("HINAM_LABEL", "חינם פלוס תנובות"),
    "telem": os.environ.get("TELEM_LABEL", "תלם מרקט קדימה"),
}

# ---------- unit parsing ----------
_UNIT = re.compile(r"(\d+(?:[.,]\d+)?)\s*(ק\"ג|קג|קילו|ק'ג|גרם|גר'|גר|ג'|ג\b|מ\"ל|מל|מ'ל|ליטר|ל'|ל\b)")


def parse_size(name):
    """-> (amount, 'g'|'ml') or None"""
    m = _UNIT.search(name or "")
    if not m:
        return None
    n = float(m.group(1).replace(",", "."))
    u = m.group(2)
    if u.startswith("ק"):
        return n * 1000, "g"
    if u.startswith("ג"):
        return n, "g"
    if u.startswith("ליטר") or u in ("ל'", "ל"):
        return n * 1000, "ml"
    return n, "ml"


_COUNT = re.compile(r"(\d+)\s*(גלילים|גליל|יחידות|יח'|יח\b|יחי|זוגות|שקיות|כביסות)")


def parse_count(name):
    """'נייר טואלט 32 גלילים' -> (32, 'גלילים'); counts of rolls / units / bags in a pack."""
    m = _COUNT.search(name or "")
    if not m or int(m.group(1)) < 2:
        return None
    word = m.group(2)
    word = {"גליל": "גלילים", "יח'": "יח׳", "יח": "יח׳", "יחי": "יח׳", "יחידות": "יח׳"}.get(word, word)
    return int(m.group(1)), word


def with_unit_price(p):
    if p.get("unit_price"):
        return p
    s = parse_size(p["name"])
    if s and s[0] > 0 and p.get("price"):
        p["unit_price"] = round(p["price"] / s[0] * 100, 2)
        p["unit"] = "100 גרם" if s[1] == "g" else "100 מ\"ל"
    else:
        p["unit_price"], p["unit"] = None, None
    return p


def _name(v):
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, list):  # wolt legacy [{lang, value}]
        for x in v:
            if isinstance(x, dict) and x.get("value"):
                return str(x["value"]).strip()
    if isinstance(v, dict):  # {"1": {"short": ..}} or {"he": ..}
        for x in v.values():
            n = _name(x) if not isinstance(x, dict) else (x.get("short") or x.get("long") or _name(x.get("name")))
            if n:
                return n
    return None


def walk_products(obj, price_keys=("price", "baseprice", "regularPrice"), minor_units=False):
    """Generic extractor: any dict with a name-like field and a numeric price."""
    out = []

    def rec(o):
        if isinstance(o, dict):
            name = _name(o.get("name")) or _name(o.get("names")) or _name(o.get("localName"))
            price = None
            for k in price_keys:
                v = o.get(k)
                if isinstance(v, (int, float)) and v > 0:
                    price = v
                    break
                if isinstance(v, dict) and isinstance(v.get("amount"), (int, float)):
                    price = v["amount"]
                    break
            if price is None and isinstance(o.get("branch"), dict):
                v = o["branch"].get("regularPrice")
                if isinstance(v, (int, float)) and v > 0:
                    price = v
            if name and price:
                out.append({"key": str(o.get("id") or o.get("productId") or name),
                            "name": name, "price": price / 100 if minor_units else float(price),
                            "unit_price": None, "unit": None, "url": None})
            for v in o.values():
                if isinstance(v, (dict, list)):
                    rec(v)
        elif isinstance(o, list):
            for v in o:
                rec(v)
    rec(obj)
    seen, uniq = set(), []
    for p in out:
        if p["key"] not in seen:
            seen.add(p["key"])
            uniq.append(p)
    return uniq


# ---------- HaHishook (WooCommerce Store API; behind a Cloudflare browser check) ----------
def parse_hishook(items):
    """items: Store API product objects (or the trimmed copies the Chrome sync sends)."""
    out = []
    for p in items:
        pr = p.get("prices") or {}
        minor = int(pr.get("currency_minor_unit", 2))
        try:
            price = int(pr.get("price")) / 10 ** minor
        except (TypeError, ValueError):
            continue
        if price <= 0 or p.get("is_in_stock") is False:
            continue
        desc = re.sub("<[^>]+>", " ", p.get("short_description") or "")
        name = re.sub("<[^>]+>", "", p.get("name") or "").strip()
        imgs = p.get("images") or []
        image = (imgs[0].get("thumbnail") or imgs[0].get("src")) if imgs else None
        out.append(with_unit_price({"key": str(p["id"]), "name": re.sub(r"\s+", " ", f"{name} {desc}").strip()[:200],
                                    "price": price, "url": p.get("permalink"), "image": image}))
    return out


async def fetch_hishook(client):
    """Direct server fetch - only used if HISHOOK_SERVER_FETCH is set (normally blocked by Cloudflare)."""
    base = os.environ.get("HISHOOK_URL", "https://hahishook.com")
    raw, page = [], 1
    while page < 100:
        r = await client.get(f"{base}/wp-json/wc/store/v1/products",
                             params={"per_page": 100, "page": page}, headers={"Accept": "application/json"})
        if "text/html" in r.headers.get("content-type", ""):
            raise RuntimeError(f"HaHishook returned a Cloudflare challenge (HTTP {r.status_code})")
        r.raise_for_status()
        data = r.json()
        if not data:
            break
        raw += data
        page += 1
    return parse_hishook(raw)


# ---------- Telem Market via Wolt (verified: ~3,300 products, 101 leaf categories) ----------
WOLT_UNIT = {"gram": ("g", "100 גרם"), "kilogram": ("kg", "ק\"ג"), "milliliter": ("ml", "100 מ\"ל"),
             "liter": ("l", "ליטר"), "piece": ("pc", "יח'")}


async def fetch_wolt(client, slug):
    api = f"https://consumer-api.wolt.com/consumer-api/consumer-assortment/v1/venues/slug/{slug}/assortment"
    root = (await client.get(api, params={"language": "he"})).raise_for_status().json()
    leaves = []

    def rec(cs):
        for c in cs or []:
            if c.get("subcategories"):
                rec(c["subcategories"])
            elif c.get("slug"):
                leaves.append(c["slug"])
    rec(root.get("categories"))
    url = f"https://wolt.com/he/isr/hasharon/venue/{slug}"
    out, seen = [], set()
    for s in leaves:
        r = await client.get(f"{api}/categories/slug/{s}", params={"language": "he"})
        if r.status_code != 200:
            continue
        for it in r.json().get("items", []):
            if not it.get("price") or it["id"] in seen:
                continue
            seen.add(it["id"])
            imgs = it.get("images") or []
            p = {"key": it.get("barcode_gtin") or it["id"], "name": it["name"].strip(),
                 "price": it["price"] / 100, "url": url, "unit_price": None, "unit": None,
                 "image": imgs[0].get("url") if imgs else None}
            up = it.get("unit_price") or {}
            if up.get("price") and up.get("unit") in ("gram", "milliliter") and up.get("base"):
                p["unit_price"] = round(up["price"] / 100 / up["base"] * 100, 2)
                p["unit"] = WOLT_UNIT[up["unit"]][1]
            elif up.get("price") and up.get("unit") in ("kilogram", "liter"):
                p["unit_price"] = round(up["price"] / 100 / (up.get("base") or 1) / 10, 2)
                p["unit"] = "100 גרם" if up["unit"] == "kilogram" else "100 מ\"ל"
            if it.get("unit_info") and it["unit_info"] not in p["name"]:
                p["name"] += f" {it['unit_info']}"
            out.append(with_unit_price(p))
        await asyncio.sleep(0.2)
    return out


# ---------- Hinam Plus online store (verified: retailer 1054, branch 92 = תנובות, ~9,800 products) ----------
HINAM_UNIT = {2: ("g", 1), 5: ("ml", 1), 6: ("ml", 1000)}  # unitOfMeasure.id -> (kind, factor)


def parse_hinam(items, base="https://www.hinam-plus.com"):
    """items: Hinam Plus /products objects (or trimmed copies from the Chrome sync)."""
    out = []
    for p in items:
        price = (p.get("branch") or {}).get("regularPrice")
        name = p.get("localName") or _name(p.get("names"))
        if not price or not name:
            continue
        img = p.get("image")
        img = img.get("url") if isinstance(img, dict) else img
        if img:
            img = re.sub(r"\{\{size\}\}", "large", img)
            img = re.sub(r"\{\{extension[^}]*\}\}", "jpg", img)
        item = {"key": str(p.get("barcode") or p["id"]), "name": name.strip(), "price": float(price),
                "url": base, "unit_price": None, "unit": None, "image": img}
        uom = (p.get("unitOfMeasure") or {}).get("id")
        if uom in HINAM_UNIT and p.get("weight"):
            kind, f = HINAM_UNIT[uom]
            amount = p["weight"] * f
            if amount > 0:
                item["unit_price"] = round(item["price"] / amount * 100, 2)
                item["unit"] = "100 גרם" if kind == "g" else "100 מ\"ל"
        out.append(with_unit_price(item))
    return out


async def fetch_hinam(client):
    """Direct server fetch - Cloudflare answers 403 to servers, so normally synced from Chrome."""
    import json as _json
    base = os.environ.get("HINAM_URL", "https://www.hinam-plus.com")
    rid = os.environ.get("HINAM_RETAILER", "1054")
    bid = os.environ.get("HINAM_BRANCH_ID", "92")
    flt = _json.dumps({"must": {"exists": ["family.id", "branch.regularPrice"],
                                "term": {"branch.isActive": True, "branch.isVisible": True}},
                       "mustNot": {"term": {"branch.regularPrice": 0, "branch.isOutOfStock": True}}})
    raw, offset = [], 0
    while True:
        r = await client.get(f"{base}/v2/retailers/{rid}/branches/{bid}/products",
                             params={"appId": 4, "filters": flt, "from": offset, "size": 500},
                             headers={"Accept": "application/json"})
        r.raise_for_status()
        batch = r.json().get("products", [])
        raw += batch
        offset += len(batch)
        if len(batch) < 500:
            break
        await asyncio.sleep(0.3)
    return parse_hinam(raw, base)


# sources that the server can't reach (Cloudflare) and that arrive via the Chrome sync instead
BROWSER_SYNCED = [x for x in os.environ.get("BROWSER_SYNCED", "hishook,hinam,max").split(",") if x]
# Max Stock is WooCommerce too, so its products parse exactly like HaHishook's
PARSERS = {"hishook": lambda items: parse_hishook(items), "hinam": lambda items: parse_hinam(items),
           "max": lambda items: parse_hishook(items)}
MIN_PRODUCTS = {"hishook": 100, "hinam": 1000, "max": 200}


async def refresh(which=None):
    which = which or list(SOURCES)
    async with httpx.AsyncClient(headers=UA, timeout=30, follow_redirects=True) as client:
        for s in which:
            try:
                if s == "hishook":
                    prods = await fetch_hishook(client)
                elif s == "telem":
                    prods = await fetch_wolt(client, os.environ.get("TELEM_WOLT_SLUG", "telem-market-kadima"))
                elif s == "hinam":
                    prods = await fetch_hinam(client)
                else:
                    continue
                if not prods:
                    raise RuntimeError("0 products returned")
                db.replace_catalog(s, prods)
                log.info("%s: %d products", s, len(prods))
            except Exception as e:
                log.exception("source %s failed", s)
                db.source_error(s, e)
