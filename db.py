"""Storage layer. Uses DATABASE_URL (Postgres, e.g. free Supabase/Neon) when set,
otherwise a local SQLite file. All SQL is portable between the two."""
import json
import os
import secrets
import time

from sqlalchemy import create_engine, text

_url = os.environ.get("DATABASE_URL") or f"sqlite:///{os.environ.get('DATA_DIR', '.')}/kniyot.db"
if _url.startswith("postgres://"):
    _url = "postgresql+psycopg://" + _url[len("postgres://"):]
elif _url.startswith("postgresql://"):
    _url = "postgresql+psycopg://" + _url[len("postgresql://"):]
engine = create_engine(_url, pool_pre_ping=True, future=True)
IS_PG = engine.dialect.name == "postgresql"
PK = "SERIAL PRIMARY KEY" if IS_PG else "INTEGER PRIMARY KEY AUTOINCREMENT"

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users (
        user_id BIGINT PRIMARY KEY, household_id BIGINT NOT NULL, name TEXT)""",
    """CREATE TABLE IF NOT EXISTS invites (
        code TEXT PRIMARY KEY, household_id BIGINT NOT NULL, created REAL)""",
    f"""CREATE TABLE IF NOT EXISTS items (
        id {PK}, household_id BIGINT NOT NULL, text TEXT NOT NULL, qty INTEGER DEFAULT 1,
        status TEXT DEFAULT 'open', list TEXT DEFAULT 'main', added_by TEXT,
        created REAL, offers TEXT)""",
    """CREATE TABLE IF NOT EXISTS prefs (
        household_id BIGINT, query TEXT, source TEXT, product_key TEXT,
        PRIMARY KEY (household_id, query, source))""",
    """CREATE TABLE IF NOT EXISTS catalog (
        source TEXT, key TEXT, name TEXT, price REAL, unit_price REAL, unit TEXT,
        url TEXT, image TEXT, PRIMARY KEY (source, key))""",
    """CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT)""",
    """CREATE TABLE IF NOT EXISTS groups (chat_id BIGINT PRIMARY KEY, title TEXT)""",
    """CREATE TABLE IF NOT EXISTS source_status (
        source TEXT PRIMARY KEY, updated REAL, count INTEGER, error TEXT)""",
]


def init():
    with engine.begin() as c:
        for s in SCHEMA:
            c.execute(text(s))
    try:  # migration for databases created before product images existed
        with engine.begin() as c:
            c.execute(text("ALTER TABLE catalog ADD COLUMN image TEXT"))
    except Exception:
        pass


def q(sql, **kw):
    with engine.begin() as c:
        r = c.execute(text(sql), kw)
        return [dict(x._mapping) for x in r] if r.returns_rows else r.rowcount


# ---------- households ----------
def household_of(user_id, name=None):
    rows = q("SELECT household_id FROM users WHERE user_id=:u", u=user_id)
    if rows:
        return rows[0]["household_id"]
    q("INSERT INTO users(user_id, household_id, name) VALUES(:u,:u,:n)", u=user_id, n=name)
    return user_id


def make_invite(household_id):
    code = secrets.token_hex(3).upper()
    q("INSERT INTO invites(code, household_id, created) VALUES(:c,:h,:t)",
      c=code, h=household_id, t=time.time())
    return code


def join(user_id, code, name=None):
    rows = q("SELECT household_id FROM invites WHERE code=:c", c=code.strip().upper())
    if not rows:
        return None
    hh = rows[0]["household_id"]
    household_of(user_id, name)
    q("UPDATE users SET household_id=:h WHERE user_id=:u", h=hh, u=user_id)
    return hh


def members(household_id):
    return [r["user_id"] for r in q("SELECT user_id FROM users WHERE household_id=:h", h=household_id)]


# ---------- items ----------
def add_item(hh, txt, qty, by):
    q("INSERT INTO items(household_id, text, qty, added_by, created) VALUES(:h,:t,:q,:b,:c)",
      h=hh, t=txt, q=qty, b=by, c=time.time())
    return q("SELECT max(id) AS id FROM items WHERE household_id=:h", h=hh)[0]["id"]


def item(item_id):
    r = q("SELECT * FROM items WHERE id=:i", i=item_id)
    if not r:
        return None
    it = r[0]
    it["offers"] = json.loads(it["offers"]) if it["offers"] else {}
    return it


def set_offers(item_id, offers):
    q("UPDATE items SET offers=:o WHERE id=:i", o=json.dumps(offers, ensure_ascii=False), i=item_id)


def items(hh, lst="main", status="open"):
    out = q("SELECT * FROM items WHERE household_id=:h AND list=:l AND status=:s ORDER BY id",
            h=hh, l=lst, s=status)
    for it in out:
        it["offers"] = json.loads(it["offers"]) if it["offers"] else {}
    return out


def set_item(item_id, **fields):
    sets = ", ".join(f"{k}=:{k}" for k in fields)
    q(f"UPDATE items SET {sets} WHERE id=:id", id=item_id, **fields)


def clear(hh, lst, status=None):
    if status:
        return q("DELETE FROM items WHERE household_id=:h AND list=:l AND status=:s", h=hh, l=lst, s=status)
    return q("DELETE FROM items WHERE household_id=:h AND list=:l", h=hh, l=lst)


# ---------- prefs ----------
def get_pref(hh, query, source):
    r = q("SELECT product_key FROM prefs WHERE household_id=:h AND query=:q AND source=:s",
          h=hh, q=query, s=source)
    return r[0]["product_key"] if r else None


def set_pref(hh, query, source, key):
    q("DELETE FROM prefs WHERE household_id=:h AND query=:q AND source=:s", h=hh, q=query, s=source)
    q("INSERT INTO prefs VALUES(:h,:q,:s,:k)", h=hh, q=query, s=source, k=key)


# ---------- catalog ----------
def replace_catalog(source, products):
    uniq = {}
    for p in products:  # store APIs sometimes repeat an item across pages / share a barcode
        uniq.setdefault(p["key"], p)
    products = list(uniq.values())
    with engine.begin() as c:
        c.execute(text("DELETE FROM catalog WHERE source=:s"), {"s": source})
        if products:
            c.execute(text("INSERT INTO catalog(source, key, name, price, unit_price, unit, url, image) "
                           "VALUES(:source,:key,:name,:price,:unit_price,:unit,:url,:image)"),
                      [dict(p, source=source, image=p.get("image")) for p in products])
        c.execute(text("DELETE FROM source_status WHERE source=:s"), {"s": source})
        c.execute(text("INSERT INTO source_status VALUES(:s,:t,:n,NULL)"),
                  {"s": source, "t": time.time(), "n": len(products)})


def source_error(source, err):
    """keep the last successful time/count; only record the error"""
    old = q("SELECT updated, count FROM source_status WHERE source=:s", s=source)
    q("DELETE FROM source_status WHERE source=:s", s=source)
    q("INSERT INTO source_status VALUES(:s,:t,:n,:e)", s=source,
      t=old[0]["updated"] if old else 0, n=old[0]["count"] if old else 0, e=str(err)[:300])


def get_setting(k, default=None):
    r = q("SELECT v FROM settings WHERE k=:k", k=k)
    return r[0]["v"] if r else default


def set_setting(k, v):
    q("DELETE FROM settings WHERE k=:k", k=k)
    q("INSERT INTO settings VALUES(:k,:v)", k=k, v=str(v))


def import_key():
    k = get_setting("import_key")
    if not k:
        k = secrets.token_urlsafe(24)
        set_setting("import_key", k)
    return k


def add_group(chat_id, title):
    q("DELETE FROM groups WHERE chat_id=:c", c=chat_id)
    q("INSERT INTO groups VALUES(:c,:t)", c=chat_id, t=title)


def remove_group(chat_id):
    q("DELETE FROM groups WHERE chat_id=:c", c=chat_id)


def group_ids():
    return [r["chat_id"] for r in q("SELECT chat_id FROM groups")]


def all_users():
    return [r["user_id"] for r in q("SELECT user_id FROM users")]


def statuses():
    return {r["source"]: r for r in q("SELECT * FROM source_status")}


def catalog(source):
    return q("SELECT key, name, price, unit_price, unit, url, image FROM catalog WHERE source=:s", s=source)
