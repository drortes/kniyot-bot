"""Turn free text into list items and match items to catalog products."""
import re
import time

from rapidfuzz import fuzz, process

import icons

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
    "נוטלה": "ממרח שוקולד", "קורנפלקס": "פתיתי תירס", "שוקו": "משקה שוקו", "קולה": "משקה קולה",
    "תפוצ'יפס": "צ'יפס", "תפוציפס": "צ'יפס", "פריגת": "מיץ", "טורטיה": "טורטיות",
}


# Plain staples -> what a household means by default (fresh, regular size, no flavour).
DEFAULTS = {
    "חלב": "חלב טרי 3% 1 ליטר", "לחם": "לחם אחיד פרוס", "ביצים": "ביצים L 12", "ביצה": "ביצים L 12",
    "קוטג": "קוטג 5% 250 גרם", "גבינה לבנה": "גבינה לבנה 5% 250 גרם", "גבינה צהובה": "גבינה צהובה פרוסה 28%",
    "שמנת": "שמנת חמוצה 15%", "שמנת מתוקה": "שמנת מתוקה 32%", "יוגורט": "יוגורט 3%", "חמאה": "חמאה 200 גרם",
    "לבן": "לבן 3%", "אשל": "אשל 3%", "סוכר": "סוכר לבן 1 ק\"ג", "קמח": "קמח לבן 1 ק\"ג",
    "מלח": "מלח שולחן 1 ק\"ג", "שמן": "שמן קנולה 1 ליטר", "שמן זית": "שמן זית כתית מעולה 750 מ\"ל",
    "אורז": "אורז פרסי 1 ק\"ג", "פסטה": "ספגטי 500 גרם", "קפה": "קפה נמס", "תה": "תה ויסוצקי",
    "טחינה": "טחינה גולמית", "נייר טואלט": "נייר טואלט 32 גלילים", "מגבונים": "מגבונים לחים",
    "עגבניות": "עגבניה", "מלפפונים": "מלפפון", "בננות": "בננה", "תפוחים": "תפוח", "בצל": "בצל יבש",
    "תפוחי אדמה": "תפוח אדמה", "גזר": "גזר", "חזה עוף": "חזה עוף טרי", "שניצל": "שניצל עוף טרי",
    "פיתות": "פיתות", "במבה": "במבה 80 גרם", "קורנפלקס": "קורנפלקס",
}
# Words that turn the item into a *different product*: never offered, not even as an alternative.
HARD = [
    "קליק", "מילקי", "טבלה", "תפזורת", "מיקס", "פרה", "חטיף", "ממרח", "משקה", "עוגה", "עוגיות", "וופל",
    "ביסקוויט", "גלידה", "פודינג", "מעדן", "סבון", "שמפו", "סכין", "מזון לחתולים", "מזון לכלבים", "מיץ", "קמח",
    "סלט", "רוטב", "אבקת", "תרסיס", "קציפה", "מרוכז", "חלבה", "צ'יפס", "רסק", "מחית", "שימורי", "בקופסאות",
    "אטריות", "נודלס", "לוקשן", "פתיתים", "קרקרים", "הפתעה", "קינדר", "ממתק", "סוכריות", "צעצוע",
]
# Words that make a *close variant*: skipped when the exact item exists, offered (marked ≈) when it doesn't.
SOFT = [
    "קוקוס", "שקדים", "סויה", "שיבולת", "אורז", "עמיד", "שוקו", "שוקולד", "קקאו", "וניל", "תות", "בננה",
    "ללא לקטוז", "לקטוז", "דל", "לייט", "light", "0%", "1%", "אורגני", "אורגניים", "מועשר", "בטעם", "קפה",
    "מותסס", "עזים", "כבשים", "ללא גלוטן", "מלא", "כוסמין", "שיפון", "קרם", "מוקפא", "קפוא", "מיני",
    "במלח", "בחומץ", "חמוץ", "חמוצים", "כבוש", "כבושים", "מיובש", "מיובשים", "מבושל", "מבושלת",
    "טבעוני", "טבעונית", "בדבש", "דבש", "מצופה", "בציפוי", "frosted", "במילוי",
]
VARIANTS = HARD + SOFT

_SYN = {"נטול": "ללא", "נטולת": "ללא", "נטולי": "ללא", "בלי": "ללא"}


def _tokens(s):
    return {_SYN.get(t, t) for t in re.findall(r"[\w%]+", (s or "").lower())}


_FINALS = str.maketrans("ךםןףץ", "כמנפצ")


def _stem(w):
    """-> (stem, plural?)  מלפפונים->(מלפפונ,True) מלפפון->(מלפפונ,False) עגבניה->(עגבני,False)"""
    for suf, plural in (("ים", True), ("ות", True), ("י", True), ("ה", False)):
        if len(w) - len(suf) >= 3 and w.endswith(suf):
            return w[: -len(suf)].translate(_FINALS), plural
    return w.translate(_FINALS), False


def _word_match(w, t):
    """same word, or singular/plural of each other (not just any shared root: חלבה != חלב)."""
    if w == t:
        return True
    (sw, pw), (st, pt) = _stem(w), _stem(t)
    return (pw or pt) and sw == st


def _has(tokens, phrase):
    """phrase words all present as whole words (singular/plural and prefixes ה/ו/ב/ל/מ/ש allowed)."""
    def ok(w):
        return any(_word_match(w, t) or (len(t) > 3 and t[0] in "הובלמש" and _word_match(w, t[1:]))
                   for t in tokens)
    return all(ok(w) for w in _tokens(phrase))


def _has_exact(tokens, phrase):
    def ok(w):
        return any(t == w or (len(t) == len(w) + 1 and t[0] in "הובלמש" and t[1:] == w) for t in tokens)
    return all(ok(w) for w in _tokens(phrase))


def _variant_hits(name, query, words=None):
    nt, qt = _tokens(name), _tokens(query)
    return [v for v in (words or VARIANTS) if _has_exact(nt, v) and not _has(qt, v)]


def candidates(query, source, limit=3, strict=True, generic=True):
    prods, names = _load(source)
    if not prods:
        return []
    raw = norm(query)
    # "X לא Y" = X without Y ("שקדים לא קלויים"); "ללא Y" stays a product attribute ("ללא סוכר")
    banned = [_stem(w)[0] for w in re.findall(r"(?:^| )לא (\S+)", raw)]
    raw = re.sub(r"(?:^| )לא \S+", " ", raw).strip() or raw
    query = raw if banned else query
    qn = norm(DEFAULTS.get(raw) or DEFAULTS.get(raw.rstrip("ים")) or query)
    if source == "hishook" and generic:
        for brand, gen in GENERIC.items():
            if norm(brand) in qn:
                qn = qn.replace(norm(brand), norm(gen))
    # every word the user wrote must really be in the product name (no "לבנה" -> "לאבנה");
    # for a brand mapped to a generic name (HaHishook), the generic words count instead
    mapped = source == "hishook" and generic and any(norm(b) in raw for b in GENERIC)
    required = [w for w in (qn if mapped else raw).split()[: (2 if mapped else 4)]
                if len(w) > 1 and not w.isdigit()]
    head = required[0] if required else ""
    produce = bool(required) and icons.classify(query)[0] == 0
    if required:
        toks = _token_cache(source, names)
        hits = [(None, fuzz.token_set_ratio(qn, names[i]), i) for i in range(len(names))
                if _has(toks[i], " ".join(required))]
    else:
        hits = process.extract(qn, names, scorer=fuzz.token_set_ratio, limit=120, score_cutoff=45)
    ranked = []
    for _, score, idx in hits:
        n = names[idx]
        if required and not _has(_tokens(n), " ".join(required)):
            continue
        if produce:  # fruit & veg: the item itself must lead the name ("קמח גזר", "אפונה וגזר" are not carrots)
            lead = re.findall(r"[\w%]+", prods[idx]["name"].lower())[:2]
            if not any(_word_match(required[0], t) for t in lead):
                continue
        if banned and any(t.translate(_FINALS).startswith(b) or t[1:].translate(_FINALS).startswith(b)
                          for t in _tokens(n) for b in banned):
            continue
        if _variant_hits(prods[idx]["name"], f"{query} {qn}", HARD):  # a different product altogether
            continue
        bad = _variant_hits(prods[idx]["name"], f"{query} {qn}", SOFT)
        if bad and strict:
            continue
        bonus = fuzz.token_set_ratio(qn, n) / 4 - 25 * len(bad)  # variants last when shown at all
        if n.startswith(head):
            bonus += 15
        if banned and "טבעי" in n:  # "not roasted/salted..." -> the natural one
            bonus += 10
        bonus -= min(len(n) - len(qn), 60) / 5  # prefer plain, short names
        ranked.append((score + bonus, prods[idx]))
    ranked.sort(key=lambda x: -x[0])
    return [p for _, p in ranked[:limit]]


_tok_cache = {}


def _token_cache(source, names):
    c = _tok_cache.get(source)
    if not c or c[0] is not names:
        c = (names, [_tokens(n) for n in names])
        _tok_cache[source] = c
    return c[1]


def best(hh, query, source):
    key = db.get_pref(hh, norm(query), source)
    if key:
        for p in _load(source)[0]:
            if p["key"] == key:
                return p
    # exact product under its own name, then under the generic name (brands HaHishook doesn't carry)
    for gen in (False, True):
        c = candidates(query, source, 1, generic=gen)
        if c:
            return dict(c[0], alt=True) if gen and source == "hishook" and _generic_used(query) else c[0]
    # no exact product: the closest variant, marked ≈ in the card
    for gen in (False, True):
        c = candidates(query, source, 1, strict=False, generic=gen)
        if c:
            return dict(c[0], alt=True)
    return None


def _generic_used(query):
    q = norm(query)
    return any(norm(b) in q for b in GENERIC)


# ---------- spelling correction against the words that actually appear in the catalogs ----------
_vocab_cache = {"stamp": None, "freq": {}, "by_key": {}}
_PHON = str.maketrans({"ק": "כ", "ך": "כ", "ת": "ט", "ש": "ס", "ע": "א", "ם": "מ", "ן": "נ", "ף": "פ", "ץ": "צ"})
KEEP = {"לא", "ללא", "בלי", "עם", "של", "גרם", "ליטר", "קג"}


def _phonetic(w):
    """sound-alike key: כ/ק, ט/ת, ס/ש, א/ע, final ה≈א, and no ו/י (often added or dropped)"""
    w = w.translate(_PHON)
    if len(w) > 2 and w.endswith("ה"):
        w = w[:-1] + "א"
    return w[0] + w[1:].replace("ו", "").replace("י", "") if w else w


def _vocab():
    stamp = tuple(sorted((k, v["updated"]) for k, v in db.statuses().items()))
    if _vocab_cache["stamp"] != stamp:
        freq = {}
        for src in ("hinam", "telem", "osher", "hishook", "max"):
            for n in _load(src)[1]:
                for t in set(re.findall(r"[א-ת]{3,}", n)):
                    freq[t] = freq.get(t, 0) + 1
        by_key = {}
        for t, f in freq.items():
            k = _phonetic(t)
            if f > by_key.get(k, ("", 0))[1]:
                by_key[k] = (t, f)
        _vocab_cache.update(stamp=stamp, freq=freq, by_key=by_key)
    return _vocab_cache["freq"], _vocab_cache["by_key"]


def correct_word(w):
    """-> the catalog spelling of w, or w itself when it's already a known word / nothing close enough."""
    if len(w) < 3 or not re.fullmatch(r"[א-ת]+", w) or w in KEEP:
        return w
    freq, by_key = _vocab()
    if w in freq or any(_word_match(w, t) for t in freq):  # known word, or its singular/plural is
        return w
    hit = by_key.get(_phonetic(w))
    if hit:
        return hit[0]
    # one or two wrong letters: the most common catalog word within that distance
    from rapidfuzz.distance import Levenshtein
    best, best_f = None, 0
    limit = 1 if len(w) <= 5 else 2
    for t, f in freq.items():
        if abs(len(t) - len(w)) <= limit and f >= 2 and Levenshtein.distance(w, t, score_cutoff=limit) <= limit:
            if f > best_f:
                best, best_f = t, f
    return best or w


def correct(text):
    """-> (corrected text, [(wrong, right), ...])"""
    words, changes = text.split(), []
    out = []
    for w in words:
        c = correct_word(w)
        if c != w:
            changes.append((w, c))
        out.append(c)
    return " ".join(out), changes


def offers_for(hh, query):
    return {s: best(hh, query, s) for s in ("hinam", "telem", "osher", "hishook", "max")}


def comparable(p):
    """value used to compare across stores: per-100 price when known, else unit price"""
    return p["unit_price"] if p.get("unit_price") else p["price"]


def alt_saving(offers, src="hishook"):
    """% saved buying at an alternative store (HaHishook / Max Stock) vs. the cheaper regular store, or None."""
    h = offers.get(src)
    stores = [offers[s] for s in ("hinam", "telem", "osher") if offers.get(s)]
    if not h or not stores:
        return None
    both_unit = h.get("unit_price") and all(s.get("unit_price") for s in stores)
    key = (lambda p: p["unit_price"]) if both_unit else (lambda p: p["price"])
    ref = min(key(s) for s in stores)
    return round((ref - key(h)) / ref * 100) if ref else None


def hishook_saving(offers):
    return alt_saving(offers, "hishook")
