"""Turn free text into list items and match items to catalog products."""
import re
import time

from rapidfuzz import fuzz, process

import db

_NIQQUD = re.compile(r"[֑-ׇ]")
_cache = {}  # source -> (loaded_at, products, normalized names)


def norm(s):
    s = _NIQQUD.sub("", s or "").lower()
    s = re.sub(r"[\"'׳״`.,()\-/|%+*]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


_NUM_WORDS = {"שני": 2, "שתי": 2, "שלוש": 3, "שלושה": 3, "ארבע": 4, "ארבעה": 4, "חמש": 5, "חמישה": 5}


def parse_items(text):
    """'חלב, 2 במבה\nלחם ונייר טואלט' -> [(text, qty)]"""
    parts = re.split(r"[,\n،;]+", text)
    out = []
    for p in parts:
        p = re.sub(r"^\s*[-•*\d]+[.)]\s+", "", p).strip()  # bullets / numbering "1."
        if not p:
            continue
        qty = 1
        m = re.match(r"^(\d+)\s*(?:x|×|יח'?)?\s+(.+)$", p) or re.match(r"^(.+?)\s*(?:x|×)\s*(\d+)$", p)
        if m:
            a, b = m.groups()
            qty, p = (int(a), b) if a.isdigit() else (int(b), a)
        else:
            w = p.split(" ", 1)
            if len(w) == 2 and w[0] in _NUM_WORDS:
                qty, p = _NUM_WORDS[w[0]], w[1]
        if len(p) > 1:
            out.append((p.strip(), max(1, min(qty, 99))))
    return out


def _load(source):
    st = db.statuses().get(source)
    stamp = st["updated"] if st else 0
    c = _cache.get(source)
    if not c or c[0] != stamp:
        prods = db.catalog(source)
        c = (stamp, prods, [norm(p["name"]) for p in prods])
        _cache[source] = c
    return c[1], c[2]


# Brand names -> generic words, so HaHishook (no big brands) still finds an equivalent.
GENERIC = {
    "במבה": "חטיף בוטנים", "ביסלי": "חטיף", "קוטג": "גבינת קוטג", "פתיבר": "ביסקוויט",
    "נוטלה": "ממרח שוקולד", "קורנפלקס": "דגני בוקר", "שוקו": "משקה שוקו", "קולה": "משקה קולה",
    "תפוצ'יפס": "צ'יפס", "תפוציפס": "צ'יפס", "פריגת": "מיץ", "טורטיה": "טורטיות",
}


def candidates(query, source, limit=3):
    prods, names = _load(source)
    if not prods:
        return []
    qn = norm(query)
    if source == "hishook":
        for brand, generic in GENERIC.items():
            if norm(brand) in qn:
                qn = qn.replace(norm(brand), norm(generic))
    hits = process.extract(qn, names, scorer=fuzz.token_set_ratio, limit=40, score_cutoff=70)
    ranked = []
    for _, score, idx in hits:
        n = names[idx]
        bonus = 0
        if n.startswith(qn):
            bonus += 12
        elif re.search(rf"(^| ){re.escape(qn.split()[0])}( |$)", n):
            bonus += 5
        bonus -= min(len(n) - len(qn), 60) / 6  # prefer tighter names
        bonus += fuzz.partial_ratio(qn, n) / 20
        ranked.append((score + bonus, prods[idx]))
    ranked.sort(key=lambda x: -x[0])
    return [p for _, p in ranked[:limit]]


def best(hh, query, source):
    key = db.get_pref(hh, norm(query), source)
    if key:
        for p in _load(source)[0]:
            if p["key"] == key:
                return p
    c = candidates(query, source, 1)
    return c[0] if c else None


def offers_for(hh, query):
    return {s: best(hh, query, s) for s in ("hinam", "telem", "hishook")}


def comparable(p):
    """value used to compare across stores: per-100 price when known, else unit price"""
    return p["unit_price"] if p.get("unit_price") else p["price"]


def hishook_saving(offers):
    """% saved buying at HaHishook vs. the cheaper of the regular stores, or None."""
    h = offers.get("hishook")
    stores = [offers[s] for s in ("hinam", "telem") if offers.get(s)]
    if not h or not stores:
        return None
    both_unit = h.get("unit_price") and all(s.get("unit_price") for s in stores)
    key = (lambda p: p["unit_price"]) if both_unit else (lambda p: p["price"])
    ref = min(key(s) for s in stores)
    return round((ref - key(h)) / ref * 100) if ref else None
