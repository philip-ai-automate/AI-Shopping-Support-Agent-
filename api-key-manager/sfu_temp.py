"""
sfu_temp.py — Hot / Warm / Cold for follow-ups (board 15, 9 Dec 2026,
mock-up WaucrJbDvUV47FJm8tGnr4 version 1796845831-2f0a).

The customer's Hot / Warm / Cold starts from the AI Lead Qualification score
(lead_qualify.score). After that, follow-ups move it up or down:
  * the customer's own words in a reply (lead_qualify reads every reply and
    says "interest": up / down, with the words; the words must really be in
    the reply), one level at a time;
  * no reply to a follow-up by the time the next one is due: down one level.
The follow-up pace and the way it is written follow it (days_for, and the
AI writer is told the level). Every change is saved on the customer's
timeline with the reason. No settings.
"""
import datetime as _dt

import psycopg2.extras

import data_crypto
from db import get_db_connection

LEVELS = ["cold", "warm", "hot"]
ACTION_UP = "temperature_up"
ACTION_DOWN = "temperature_down"
_tables_ok = False


def _db():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def ensure_tables():
    global _tables_ok
    if _tables_ok:
        return
    conn, cur = _db()
    try:
        cur.execute("SET lock_timeout = '3s'")
        cur.execute("""CREATE TABLE IF NOT EXISTS sfu_temp (
                         tenant_id INTEGER NOT NULL,
                         lead_id   INTEGER NOT NULL,
                         tier      VARCHAR(10) NOT NULL,
                         how       VARCHAR(20) NOT NULL,          -- reply / noreply
                         why       VARCHAR(300),
                         words_enc TEXT,
                         ref_item  INTEGER,                       -- the follow-up that got no reply
                         at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                         PRIMARY KEY (tenant_id, lead_id))""")
        conn.commit()
        _tables_ok = True
    except Exception as e:
        conn.rollback()
        print("⚠️ sfu_temp tables:", e)
    finally:
        cur.close(); conn.close()


def names(tenant_id: int) -> dict:
    """The business's own names for Hot / Warm / Cold."""
    try:
        import merchant_pipeline
        lab = merchant_pipeline.get_effective_score_labels(tenant_id) or {}
        return {k: lab.get(k) or k.capitalize() for k in LEVELS}
    except Exception:
        return {k: k.capitalize() for k in LEVELS}


def base(tenant_id: int, lead: dict) -> str:
    """From the AI Lead Qualification score; Warm when it isn't on."""
    try:
        import lead_qualify
        s = lead_qualify.active(tenant_id)
        if s:
            return lead_qualify.score(lead, s)[1]
    except Exception as e:
        print("⚠️ sfu_temp base:", e)
    return "warm"


def row(cur, tenant_id: int, lead_id: int):
    ensure_tables()
    cur.execute("SELECT * FROM sfu_temp WHERE tenant_id=%s AND lead_id=%s", (tenant_id, lead_id))
    return cur.fetchone()


def current(cur, tenant_id: int, lead: dict) -> str:
    r = row(cur, tenant_id, lead["id"])
    return r["tier"] if r else base(tenant_id, lead)


def days_for(tier: str, days: list) -> list:
    """Follow-up days for this level. Warm = the business's own days; Hot =
    the 1st the same day (or next morning, by sending hours), the rest about
    half; Cold = every gap doubled."""
    days = [float(d) for d in days]
    if tier == "hot":
        return [0.2] + [max(1.0, float(int(d // 2))) for d in days[1:]]
    if tier == "cold":
        return [d * 2 for d in days]
    return days


def _set(cur, tenant_id: int, lead_id: int, tier: str, how: str, why: str, words: str = "", ref: int = None,
         was: str = ""):
    cur.execute("""INSERT INTO sfu_temp (tenant_id, lead_id, tier, how, why, words_enc, ref_item, at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,NOW())
                   ON CONFLICT (tenant_id, lead_id) DO UPDATE SET tier=EXCLUDED.tier, how=EXCLUDED.how,
                       why=EXCLUDED.why, words_enc=EXCLUDED.words_enc, ref_item=EXCLUDED.ref_item, at=NOW()""",
                (tenant_id, lead_id, tier, how, (why or "")[:300], data_crypto.enc(words[:1000]) if words else None, ref))
    if was == tier:
        return
    try:
        import staff_activity
        nm = names(tenant_id)
        up = LEVELS.index(tier) > LEVELS.index(was or tier)
        detail = f"{'Moved up' if up else 'Moved down'} to {nm[tier]} (was {nm.get(was, was)}): {why}"
        if words:
            detail += f' · "{words[:300]}"'
        staff_activity.log(ACTION_UP if up else ACTION_DOWN, tenant_id, lead_id=lead_id, detail=detail[:500],
                           actor_key="system:followup", actor_name="Your AI Agent", auto=True)
    except Exception as e:
        print("⚠️ sfu_temp timeline:", e)


def step(tier: str, by: int) -> str:
    return LEVELS[max(0, min(len(LEVELS) - 1, LEVELS.index(tier) + by))]


def cool_no_reply(cur, tenant_id: int, lead: dict, item_id: int) -> str:
    """No reply to follow-up item_id by the time the next one is due: down one
    level, once per follow-up. Returns the level now."""
    r = row(cur, tenant_id, lead["id"])
    was = r["tier"] if r else base(tenant_id, lead)
    if r and r["how"] == "noreply" and r["ref_item"] == item_id:
        return was
    now = step(was, -1)
    if now == was:
        # Already Cold: keep a record so it isn't checked again.
        # Already Cold: keep a record so the same follow-up isn't checked again.
        _set(cur, tenant_id, lead["id"], now, "noreply", "No reply to the last follow-up", ref=item_id, was=was)
        return now
    _set(cur, tenant_id, lead["id"], now, "noreply", "No reply to the last follow-up", ref=item_id, was=was)
    return now


def _said(words: str, text: str) -> bool:
    import re
    norm = lambda t: re.sub(r"[^\w%£$€]+", " ", (t or "").lower()).split()
    w, t = norm(words), " ".join(norm(text))
    return len(w) >= 2 and " ".join(w) in t


def from_reply(tenant_id: int, lead_id: int, r: dict, text: str) -> str:
    """lead_qualify read a reply. "interest": up/down with the customer's own
    words moves them one level, only once a follow-up has gone to them."""
    way = r.get("interest")
    words = (r.get("interest_words") or "").strip()
    if way not in ("up", "down") or not lead_id or not words or not _said(words, text):
        return ""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT 1 FROM sfu_items WHERE tenant_id=%s AND lead_id=%s AND status='sent' LIMIT 1""",
                    (tenant_id, lead_id))
        if not cur.fetchone():
            return ""          # before any follow-up the qualification score decides
        cur.execute("SELECT * FROM merchant_pipeline_leads WHERE tenant_id=%s AND id=%s", (tenant_id, lead_id))
        lead = cur.fetchone()
        if not lead:
            return ""
        r0 = row(cur, tenant_id, lead_id)
        was = r0["tier"] if r0 else base(tenant_id, lead)
        now = step(was, 1 if way == "up" else -1)
        if now != was:
            _set(cur, tenant_id, lead_id, now, "reply",
                 "Replied with more interest" if way == "up" else "Replied with less interest", words, was=was)
            conn.commit()
        return now
    except Exception as e:
        conn.rollback()
        print(f"⚠️ sfu_temp reply t{tenant_id} lead {lead_id}:", e)
        return ""
    finally:
        cur.close(); conn.close()


def show_many(tenant_id: int, lead_ids) -> dict:
    """{lead_id: (text, way)} for a page of customers, in two queries."""
    ids = list({int(i) for i in lead_ids if i})
    if not ids:
        return {}
    ensure_tables()
    nm = names(tenant_id)
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM sfu_temp WHERE tenant_id=%s AND lead_id = ANY(%s)", (tenant_id, ids))
        rows = {r["lead_id"]: r for r in cur.fetchall()}
        need = [i for i in ids if i not in rows]
        leads = {}
        if need:
            cur.execute("SELECT * FROM merchant_pipeline_leads WHERE tenant_id=%s AND id = ANY(%s)", (tenant_id, need))
            leads = {r["id"]: r for r in cur.fetchall()}
    finally:
        cur.close(); conn.close()
    out = {}
    for i in ids:
        r = rows.get(i)
        if r:
            down = r["how"] == "noreply" or "less" in (r.get("why") or "")
            arrow = "↓" if down else "↑"
            out[i] = (f"{nm[r['tier']]} · {arrow} {r.get('why') or ''}".strip(), "down" if down else "up")
        elif i in leads:
            out[i] = (nm[base(tenant_id, leads[i])], "")
    return out
