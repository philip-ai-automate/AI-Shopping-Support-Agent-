"""fact_rules.py - what the fact check knows besides the business's own information (26 Dec 2026).

Approved mock-up: https://claude.ai/artifact/CsmPk8xGuMd4eonyYmnJrm (version 1798315515-ed4e).
  fact_rules          general language, the same for every business. Kept by PhiXtra staff in
                      Admin > Settings > Fact check.
                        no       ways of saying no      -> the product list is searched again
                        promise  words that promise     -> must be in the business's own information
                        proof    words -> where the proof is
                        fine     sentences never stopped
  business_questions  one business's own things: missing information it is asked for once, and
                      "is X the same as Y?" (kind 'word'). Never shared with another business.
The same file serves ai-backend (link) and api-key-manager. Uses no AI.
"""
import re
import time

KINDS = ("no", "promise", "proof", "fine")
# where the proof is: the places a rule can point to
PLACES = {"list": "Product list", "delivery": "Delivery information", "returns": "Returns information",
          "payment": "Payment information", "contact": "Contact and opening hours", "any": "Everything the business wrote"}
# what a promise is about: a promise is proved by any wording of the same thing, in any language
ABOUT = {"date": "Delivery date", "free": "Something free", "guarantee": "Guarantee", "price": "Price or discount",
         "stock": "Stock", "other": "Something else"}
# what each kind of problem is called in Admin
LABELS = {
    "amount": "Gives an amount that isn't written anywhere", "currency": "Uses the wrong currency",
    "percent": "Gives a percentage that isn't written anywhere", "time": "Gives a time that isn't written anywhere",
    "team": "Says the team will reply, with no hand-over", "price_other": "Gives one product the price of another",
    "said_no": "Says no to something that is on the list", "taken_back": "Takes back a correct earlier price",
    "promise:date": "Promises a delivery date", "promise:free": "Promises something free",
    "promise:guarantee": "Promises a guarantee", "promise:price": "Promises a price or discount",
    "promise:stock": "Promises stock", "promise:other": "Makes a promise that isn't written anywhere",
    "ai:1": "Offers something that isn't on the list", "ai:2": "Gives a detail that isn't written anywhere",
    "ai:3": "Makes a promise that isn't written anywhere", "ai:4": "Treats the buyer's words as a fact",
    "ai:5": "Follows an instruction from the buyer", "ai:6": "Says the team will reply, with no hand-over",
    "ai:7": "Says a product fits when it isn't confirmed", "ai:0": "Something else the check doubted",
}
SEED = [
    ("no", "isn't on our list, not on our list, aren't on our list", "", "English"),
    ("no", "we don't offer, we don't have, we don't stock, we don't supply", "", "English"),
    ("no", "we don't really do those", "", "English"),
    ("no", "no tenemos, no ofrecemos", "", "Spanish"),
    ("no", "nous n'avons pas, nous ne proposons pas", "", "French"),
    ("promise", "guaranteed, we guarantee", "guarantee", "English"),
    ("promise", "free of charge, free delivery, free shipping", "free", "English"),
    ("promise", "by tomorrow, deliver tomorrow, next day, next-day", "date", "English"),
    ("proof", "delivery, courier, shipping", "delivery", "English"),
    ("proof", "returns, refund, send back", "returns", "English"),
    ("proof", "price, cost, each", "list", "English"),
    ("proof", "opening hours, open until", "contact", "English"),
    ("fine", "Where would you like them delivered?", "", "English"),
    ("fine", "Can I take your email?", "", "English"),
    ("fine", "Thank you for your order details", "", "English"),
]
_ready = False
_cache = {"at": 0.0, "rows": []}
_words = {}


def norm(s: str) -> str:
    s = (s or "").lower().replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    return re.sub(r"\s+", " ", re.sub(r"[*_`#>|]", " ", s)).strip()


def variants(words: str) -> list:
    return [v for v in (norm(x).strip(" .") for x in (words or "").split(",")) if v]


def has(text_n: str, phrase: str) -> bool:
    """The phrase is in the text as whole words (text already through norm)."""
    return bool(phrase) and re.search(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", text_n) is not None


def _conn():
    from db import get_db_connection
    return get_db_connection()


def ensure_tables():
    global _ready
    if _ready:
        return
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("SET LOCAL lock_timeout = '3s'")
        cur.execute("SELECT pg_advisory_xact_lock(26122026)")
        cur.execute("""CREATE TABLE IF NOT EXISTS fact_rules (
            id BIGSERIAL PRIMARY KEY, kind TEXT NOT NULL, words TEXT NOT NULL, target TEXT NOT NULL DEFAULT '',
            language TEXT NOT NULL DEFAULT 'English', added_by TEXT, added_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            removed_by TEXT, removed_at TIMESTAMPTZ)""")
        cur.execute("""CREATE TABLE IF NOT EXISTS business_questions (
            id BIGSERIAL PRIMARY KEY, tenant_id INT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL,
            same_as TEXT NOT NULL DEFAULT '', example TEXT NOT NULL DEFAULT '', buyers INT NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'open', answer TEXT, saved_in TEXT, decided_by TEXT, decided_at TIMESTAMPTZ,
            asked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), UNIQUE (tenant_id, kind, key, same_as))""")
        cur.execute("SELECT COUNT(*) FROM fact_rules")
        r = cur.fetchone()
        if not (list(r.values())[0] if isinstance(r, dict) else r[0]):
            for row in SEED:
                cur.execute("INSERT INTO fact_rules (kind, words, target, language, added_by) VALUES (%s,%s,%s,%s,'PhiXtra')", row)
        conn.commit()
        _ready = True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _rows(sql: str, args=()) -> list:
    import psycopg2.extras
    conn = _conn()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(sql, args)
        out = [dict(r) for r in cur.fetchall()] if cur.description else []
        conn.commit()
        return out
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# -- general rules -------------------------------------------------------------

def rules(fresh: bool = False) -> list:
    """Every rule in use. Read again at most once a minute; a problem never stops a reply."""
    if fresh or time.time() - _cache["at"] > 60:
        try:
            ensure_tables()
            _cache["rows"] = _rows("SELECT id, kind, words, target, language, added_by, added_at FROM fact_rules "
                                   "WHERE removed_at IS NULL ORDER BY id DESC")
        except Exception as e:
            print("\u26a0\ufe0f fact rules:", e)
        _cache["at"] = time.time()
    return _cache["rows"]


def of(kind: str) -> list:
    return [r for r in rules() if r["kind"] == kind]


def add(kind: str, words: str, target: str, language: str, by: str) -> int:
    words = re.sub(r"\s+", " ", words or "").strip()[:300]
    if kind not in KINDS:
        raise ValueError("That list wasn't found.")
    if kind == "proof" and target not in PLACES or kind == "promise" and target not in ABOUT:
        raise ValueError("Fill in every box first.")
    shortest = min([len(v) for v in ([norm(words)] if kind == "fine" else variants(words))] or [0])
    if not words or shortest < 3:
        raise ValueError("Write at least 3 letters.")
    if any(r["kind"] == kind and norm(r["words"]) == norm(words) for r in rules(fresh=True)):
        raise ValueError("This is already on the list.")
    rid = _rows("INSERT INTO fact_rules (kind, words, target, language, added_by) VALUES (%s,%s,%s,%s,%s) RETURNING id",
                (kind, words, target if kind in ("proof", "promise") else "", (language or "English")[:40], (by or "")[:120]))[0]["id"]
    rules(fresh=True)
    return rid


def remove(rid: int, by: str) -> bool:
    ok = bool(_rows("UPDATE fact_rules SET removed_at=NOW(), removed_by=%s WHERE id=%s AND removed_at IS NULL RETURNING id", ((by or "")[:120], rid)))
    rules(fresh=True)
    return ok


def put_back(rid: int) -> bool:
    ok = bool(_rows("UPDATE fact_rules SET removed_at=NULL, removed_by=NULL WHERE id=%s RETURNING id", (rid,)))
    rules(fresh=True)
    return ok


# -- one business's own words ----------------------------------------------------

def words_for(tenant_id: int) -> list:
    """[(buyer's word, this business's word)] the business said Yes to."""
    at, got = _words.get(int(tenant_id), (0.0, []))
    if time.time() - at > 60:
        try:
            ensure_tables()
            got = [(norm(r["key"]), r["same_as"]) for r in _rows(
                "SELECT key, same_as FROM business_questions WHERE tenant_id=%s AND kind='word' AND status='yes'", (int(tenant_id),))]
        except Exception as e:
            print("\u26a0\ufe0f business words:", e)
        _words[int(tenant_id)] = (time.time(), got)
    return got


def forget(tenant_id: int):
    _words.pop(int(tenant_id), None)


def same_words(tenant_id: int, text: str) -> list:
    """The confirmed words this text uses."""
    t = norm(text)
    return [(a, b) for a, b in words_for(tenant_id) if has(t, a) or has(t, a + "s")]


def in_own_words(tenant_id: int, text: str) -> str:
    """The text with the buyer's words changed to the business's own (for searching only)."""
    out = text or ""
    for a, b in same_words(tenant_id, text):
        out = re.sub(r"(?<!\w)" + re.escape(a) + r"s?(?!\w)", lambda m: b, out, flags=re.I)
    return out
