"""fact_problems.py - what the fact check found, counted (26 Dec 2026). Uses no AI.

  shared()   PhiXtra Admin: problems that happen at MIN_BUSINESSES businesses or more in 30 days
  refresh()  one business's own: missing information buyers asked for, and words that may mean the same
  card()     the questions for "Your buyers asked about this" on Set up your AI Agent
  answer()   saves an answer in the business's own setup (an empty field, else Common questions)
"""
import re
import time

import psycopg2.extras

import fact_rules as R
from db import get_db_connection

DAYS = 30
MIN_BUSINESSES = 10       # decided by the user, 26 Dec 2026
MIN_BUYERS = 3            # different buyers before a business is asked
# topic -> (the question, what buyers asked about, an example answer, the field in Set up your AI Agent)
TOPICS = {
    "delivery_time": ("What is your delivery time?", "delivery times", "e.g. 2 to 3 working days in the UK", ("dl", "lead")),
    "delivery_cost": ("What does delivery cost?", "the cost of delivery", "e.g. £6, free over £150", ("dl", None)),
    "delivery_place": ("Where do you deliver?", "where you deliver", "e.g. UK mainland and Ireland", ("dl", "del")),
    "payment": ("How can customers pay?", "how they can pay", "e.g. Bank transfer, 30 days from invoice", (None, None)),
    "minimum": ("What is your minimum order?", "the minimum order", "e.g. £250 before VAT", (None, "moq")),
    "returns": ("What is your returns rule?", "returns", "e.g. Unused items within 30 days", ("rt", None)),
    "guarantee": ("What guarantee do you give?", "a guarantee", "e.g. 12 months on every product", (None, None)),
}
FIELD_NAMES = {"dl": "Delivery and returns", "rt": "Delivery and returns", "lead": "Trade terms", "del": "Trade terms", "moq": "Trade terms"}
_last = {}


def _q(sql, args=()):
    conn = get_db_connection()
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


# -- one business: what to ask it ------------------------------------------------

def _plain(name: str) -> tuple:
    """A buyer's word without sizes and quantities: 'jubilee clips 25-40 mm' -> ('jubilee', 'clip')."""
    ws = [w for w in re.findall(r"[^\W\d_]+", (name or "").lower()) if len(w) > 2 and w not in ("the", "and", "for", "with", "mmm", "inch")]
    return tuple(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in ws)


def refresh(tenant_id: int = None, wait: int = 300):
    """Count again (at most every few minutes). A question a business already decided on never comes back."""
    if time.time() - _last.get(tenant_id, 0) < wait:
        return
    _last[tenant_id] = time.time()
    R.ensure_tables()
    only, args = (" AND l.tenant_id=%s", [int(tenant_id)]) if tenant_id else ("", [])
    base = (f"l.created_at > NOW() - INTERVAL '{DAYS} days' AND l.channel NOT IN ('test','followup','quote') "
            "AND jsonb_typeof(l.statuses)='array'" + only)
    rows = _q(f"""SELECT l.tenant_id, s->>'topic' AS topic, COUNT(DISTINCT l.session_id) AS n
                    FROM guardrail_log l, jsonb_array_elements(CASE WHEN jsonb_typeof(l.statuses)='array' THEN l.statuses ELSE '[]'::jsonb END) s
                   WHERE {base} AND s->>'kind'='detail' AND s->>'status'='not_written' AND s->>'topic' = ANY(%s)
                   GROUP BY 1, 2 HAVING COUNT(DISTINCT l.session_id) >= %s""", args + [list(TOPICS), MIN_BUYERS])
    save = [(r["tenant_id"], "missing", r["topic"], "", "", r["n"]) for r in rows]
    el = "jsonb_array_elements(CASE WHEN jsonb_typeof({0}.statuses)='array' THEN {0}.statuses ELSE '[]'::jsonb END)"
    pairs = _q(f"""SELECT DISTINCT l.tenant_id, l.session_id, a->>'name' AS word, b->>'name' AS chose, b->>'quote' AS title
                     FROM guardrail_log l CROSS JOIN LATERAL {el.format('l')} a
                     JOIN guardrail_log n ON n.tenant_id=l.tenant_id AND n.session_id=l.session_id AND n.id>l.id
                                         AND n.created_at < l.created_at + INTERVAL '1 day'
                    CROSS JOIN LATERAL {el.format('n')} b
                    WHERE {base} AND a->>'kind'='item' AND a->>'status' IN ('could_fit','outside')
                      AND b->>'kind'='item' AND b->>'status'='offered' AND b->>'source'='list' AND COALESCE(b->>'quote','')<>''""", args)
    seen = {}
    for p in pairs:
        a, b = _plain(p["word"]), _plain(p["chose"])
        if not a or not b or len(a) > 4 or len(b) > 4 or set(a) <= set(b) or set(b) <= set(a):
            continue
        g = seen.setdefault((p["tenant_id"], " ".join(a), " ".join(b)), [set(), p["title"]])
        g[0].add(p["session_id"])
    save += [(t, "word", a, b, (g[1] or "")[:200], len(g[0])) for (t, a, b), g in seen.items() if len(g[0]) >= MIN_BUYERS]
    for row in save:
        _q("""INSERT INTO business_questions (tenant_id, kind, key, same_as, example, buyers) VALUES (%s,%s,%s,%s,%s,%s)
              ON CONFLICT (tenant_id, kind, key, same_as) DO UPDATE SET buyers=EXCLUDED.buyers, example=EXCLUDED.example
              WHERE business_questions.status='open'""", row)


def _view(r: dict) -> dict:
    n = r["buyers"]
    if r["kind"] == "word":
        return {"id": r["id"], "kind": "word", "title": f"Is \u201c{r['key']}\u201d the same as \u201c{r['same_as']}\u201d?",
                "why": f"{n} buyers asked for {r['key']}, then chose {r['example'] or r['same_as']}."}
    q, about, ex, _ = TOPICS[r["key"]]
    return {"id": r["id"], "kind": "missing", "title": q, "why": f"{n} buyers asked about {about} in the last {DAYS} days.", "example": ex}


def card(tenant_id: int) -> list:
    try:
        refresh(int(tenant_id))
        rows = _q("SELECT * FROM business_questions WHERE tenant_id=%s AND status='open' ORDER BY buyers DESC, id LIMIT 5", (int(tenant_id),))
        return [_view(r) for r in rows if r["kind"] == "word" or r["key"] in TOPICS]
    except Exception as e:
        print("\u26a0\ufe0f buyers asked:", e)
        return []


def _set_field(tenant_id: int, field: str, value: str, only_if: str, actor: str) -> bool:
    """Write one setup field, only when it still holds `only_if`."""
    import about_business as AB
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT pg_advisory_xact_lock(23122026, %s)", (int(tenant_id),))
        cur.execute("SELECT data FROM ai_business_profile WHERE tenant_id=%s FOR UPDATE", (tenant_id,))
        row = cur.fetchone()
        p = AB._clean(dict(row["data"]) if row and isinstance(row["data"], dict) else {})
        if (p.get(field) or "").strip() != (only_if or "").strip():
            conn.rollback()
            return False
        p[field] = value
        AB.save(conn, tenant_id, p, actor[:200], first_time=False, keep_old=bool(value))
        return True
    finally:
        conn.close()


def _field_for(tenant_id: int, topic: str):
    """The empty setup field this answer belongs in, when that step is in use; else None (Common questions)."""
    p = (_q("SELECT data FROM ai_business_profile WHERE tenant_id=%s", (tenant_id,)) or [{}])[0].get("data")
    p = p if isinstance(p, dict) else {}
    b2b = any(r["b"] for r in _q("SELECT COALESCE(is_b2b, FALSE) AS b FROM company_profiles WHERE tenant_id=%s", (tenant_id,)))
    b2b = b2b or isinstance(p.get("wiz"), dict)        # set up with the 9 steps: trade questions (1 Jan 2027)
    do = p.get("do") or []
    field = TOPICS[topic][3][1 if b2b else 0]
    if not field or (p.get(field) or "").strip() or (field == "moq" and p.get("moq_none")):
        return None
    if b2b:
        return field if "terms" in do else None
    return field if "delivery" in do and p.get("sells") in ("products", "both") else None


def _reindex():
    try:
        from portal_routes import _kick_reembed
        _kick_reembed()
    except Exception as e:
        print("\u26a0\ufe0f buyers asked re-index:", e)


def answer(tenant_id: int, qid: int, value: str, actor: str) -> dict:
    """Missing information: the answer. A word: 'yes' or 'no'."""
    import about_business as AB
    from guardrail_inbox_routes import add_faq
    r = (_q("SELECT * FROM business_questions WHERE id=%s AND tenant_id=%s AND status='open'", (qid, tenant_id)) or [None])[0]
    if not r:
        raise ValueError("This question was already answered.")
    if r["kind"] == "word":
        if value not in ("yes", "no"):
            raise ValueError("Choose Yes or No.")
        _q("UPDATE business_questions SET status=%s, decided_by=%s, decided_at=NOW() WHERE id=%s AND tenant_id=%s", (value, actor[:200], qid, tenant_id))
        R.forget(tenant_id)
        return {"message": f"Saved. \u201c{r['key']}\u201d now finds your {r['same_as']}." if value == "yes" else "Saved. You won\u2019t be asked this again."}
    value = re.sub(r"\s+", " ", value or "").strip()
    if not value:
        raise ValueError("Write your answer first.")
    q = TOPICS[r["key"]][0]
    field = _field_for(tenant_id, r["key"])
    value = value[:AB.LIMITS.get(field or "a", 300)]
    out = {"value": value}
    if field and _set_field(tenant_id, field, value, "", actor):
        saved, out["field"], where = f"field:{field}", field, FIELD_NAMES[field]
        _reindex()
    else:
        prev = add_faq(tenant_id, q, value, actor)
        saved, out["faq"], where = "faq:" + (prev or ""), q, "Common questions"
    _q("""UPDATE business_questions SET status='answered', answer=%s, saved_in=%s, decided_by=%s, decided_at=NOW()
           WHERE id=%s AND tenant_id=%s""", (value, saved, actor[:200], qid, tenant_id))
    out["message"] = f"Saved in \u201c{where}\u201d: {value}"
    return out


def undo(tenant_id: int, qid: int, actor: str) -> dict:
    """Back to the question. What was saved is taken out, unless someone changed it since."""
    from guardrail_inbox_routes import _change_faq, _same
    r = (_q("SELECT * FROM business_questions WHERE id=%s AND tenant_id=%s AND status<>'open'", (qid, tenant_id)) or [None])[0]
    if not r:
        raise ValueError("This was already undone.")
    out = {"value": r["answer"] or ""}
    if r["kind"] == "missing":
        kind, _, rest = (r["saved_in"] or "").partition(":")
        if kind == "field":
            _set_field(tenant_id, rest, "", r["answer"], actor)
            out["field"] = rest
            _reindex()
        else:
            q = out["faq"] = TOPICS[r["key"]][0]

            def change(faqs):
                left = [f for f in faqs if not (_same(f.get("q"), q) and (f.get("a") or "").strip() == (r["answer"] or "").strip())]
                return (left + ([{"q": q, "a": rest}] if rest else []), "ok") if len(left) != len(faqs) else (None, "changed")
            _change_faq(tenant_id, change, actor)
    _q("UPDATE business_questions SET status='open', answer=NULL, saved_in=NULL, decided_by=NULL, decided_at=NULL WHERE id=%s AND tenant_id=%s", (qid, tenant_id))
    R.forget(tenant_id)
    return out


# -- PhiXtra Admin: problems many businesses share -----------------------------------

def _hide(text: str) -> str:
    """No email address or phone number in an example."""
    text = re.sub(r"\S+@\S+", "[email]", text or "")
    return re.sub(r"\+?\d[\d\s()-]{7,}\d", "[number]", text).replace("**", "")[:220]


def _common(rows: list, least: int) -> str:
    """Words (3 to 7 together) that at least `least` businesses' sentences share; the longest wins."""
    seen = {}
    for r in rows:
        ws = re.findall(r"[^\W_]+(?:'[^\W_]+)?", re.sub(r"\[(?:email|number)\]", "", R.norm(r["quote"])))[:40]
        for n in range(3, 8):
            for i in range(len(ws) - n + 1):
                seen.setdefault(" ".join(ws[i:i + n]), set()).add(r["tenant_id"])
    good = [(len(k.split()), len(v), k) for k, v in seen.items() if len(v) >= least]
    return max(good)[2] if good else ""


def _todo(key: str, common: str) -> tuple:
    """(what to do, [(list, button)]). Only what the page can really do."""
    if common:
        say = f"Most of these say \u201c{common}\u201d. If that is fine, add it to Always fine and the check stops holding it back."
        acts = [("fine", "Add to Always fine")]
        if key in ("ai:2", "ai:3", "ai:0"):
            say += " If it is a promise, add it to Promises, so code always checks it."
            acts.append(("promise", "Add to Promises"))
        return say, acts
    return {"said_no": "The AI Agent said no before it looked properly. Improve the AI Agent instruction.",
            "price_other": "The AI Agent mixed up two products. Improve the AI Agent instruction.",
            }.get(key, "Improve the AI Agent instruction, so the AI Agent asks the team when this isn\u2019t written."), []


def shared(least: int = None) -> list:
    least = least or MIN_BUSINESSES
    rows = _q(f"""SELECT l.tenant_id, t.name, l.id, p->>'key' AS key, p->>'quote' AS quote
                    FROM guardrail_log l JOIN tenants t ON t.id=l.tenant_id,
                         jsonb_array_elements(CASE WHEN jsonb_typeof(l.problems)='array' THEN l.problems ELSE '[]'::jsonb END) p
                   WHERE l.created_at > NOW() - INTERVAL '{DAYS} days' AND l.channel <> 'test' AND l.outcome IN ('rewritten','held','problems')
                     AND COALESCE(t.name,'') NOT LIKE 'Deleted account%%'
                     AND COALESCE(p->>'key','') <> '' ORDER BY l.id DESC LIMIT 200000""")
    groups = {}
    for r in rows:
        r["quote"] = _hide(r["quote"])          # before anything is counted or shown
        groups.setdefault(r["key"], []).append(r)
    out = []
    for key, rs in groups.items():
        n = len({r["tenant_id"] for r in rs})
        if n < least:
            continue
        common = _common(rs[:4000], least)
        ex, used = [], set()
        for r in rs:
            if r["tenant_id"] not in used and (r["quote"] or "").strip() and (not common or common in R.norm(r["quote"])):
                used.add(r["tenant_id"])
                ex.append({"text": r["quote"], "name": r["name"]})
            if len(ex) == 3:
                break
        todo, acts = _todo(key, common)
        out.append({"key": key, "title": R.LABELS.get(key, "Something else the check doubted"), "businesses": n,
                    "times": len({r["id"] for r in rs}), "examples": ex, "todo": todo, "acts": acts, "common": common})
    return sorted(out, key=lambda x: -x["businesses"])[:10]


def asked_count() -> dict:
    refresh(None, wait=900)
    r = _q(f"""SELECT COUNT(DISTINCT tenant_id) AS asked, COUNT(DISTINCT tenant_id) FILTER (WHERE status<>'open') AS answered
                 FROM business_questions WHERE asked_at > NOW() - INTERVAL '{DAYS} days'""")[0]
    return r
