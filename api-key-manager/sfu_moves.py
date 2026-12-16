"""Board 13 (9 Dec 2026): your AI Agent moves a customer to Lost, Dropped or
Not a Fit by itself, only from the customer's own clear words ("we've gone
with another supplier", "the project was cancelled", "we only buy local").

Every move: stage history, the customer's timeline, an app alert + email to
the owner (never WhatsApp), and Undo (Follow-ups › Done) puts them back on
the step they were on. Moves after no reply to the last follow-up are listed
here too (they have no words)."""
import datetime as _dt
import os

import psycopg2.extras

import data_crypto
from db import get_db_connection

AI_BY = "Your AI Agent"
ACTION = "ai_moved"
ACTION_UNDO = "ai_move_undone"
SURE = 0.7
KINDS = {
    # move → (outcome for an opportunity, outcome for a lead, reason saved)
    "lost": ("lost", "not_a_fit", "Chose another supplier"),
    "dropped": ("dropped", "dropped", "Project cancelled"),
    "not_fit": ("not_a_fit", "not_a_fit", "Outside who you serve"),
}
WORDS = {"lost": "Lost", "dropped": "Dropped", "not_a_fit": "Not a Fit"}
_ready = False


def _db():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def ensure_tables():
    global _ready
    if _ready:
        return
    conn, cur = _db()
    try:
        cur.execute("""CREATE TABLE IF NOT EXISTS sfu_moves (
                           id          BIGSERIAL PRIMARY KEY,
                           tenant_id   INTEGER NOT NULL,
                           lead_id     INTEGER NOT NULL,
                           outcome     VARCHAR(20) NOT NULL,
                           from_stage  VARCHAR(30),
                           reason      VARCHAR(300),
                           words_enc   TEXT,
                           channel     VARCHAR(20),
                           at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           undone_at   TIMESTAMPTZ,
                           undone_by   VARCHAR(200))""")
        cur.execute("CREATE INDEX IF NOT EXISTS sfu_moves_t ON sfu_moves (tenant_id, at DESC)")
        conn.commit()
        _ready = True
    finally:
        cur.close(); conn.close()


def said(words: str, text: str) -> bool:
    import re
    n = lambda t: re.sub(r"[^\w]+", " ", (t or "").lower()).strip()
    w = n(words)
    return len(w) >= 6 and w in n(text)


def record(cur, tenant_id: int, lead: dict, outcome: str, reason: str, words: str = "", channel: str = "") -> int:
    """Save one move (the lead is already closed by the caller)."""
    ensure_tables()
    cur.execute("""INSERT INTO sfu_moves (tenant_id, lead_id, outcome, from_stage, reason, words_enc, channel)
                   VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                (tenant_id, lead["id"], outcome, lead.get("stage"), (reason or "")[:300],
                 data_crypto.enc(words[:600]) if words else None, (channel or "")[:20] or None))
    return cur.fetchone()["id"]


def from_words(tenant_id: int, lead_id: int, r: dict, text: str, channel: str = "") -> str:
    """The qualification AI read a clear Lost / Dropped / Not a Fit in the
    customer's words. Returns the outcome, or "" (nothing moved)."""
    mv = r.get("move")
    if mv not in KINDS:
        return ""
    words = (r.get("move_words") or "").strip()
    conf = r.get("confidence")
    if not said(words, text) or conf is None or conf < SURE:
        return ""            # never on a guess: follow-ups carry on as normal
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s FOR UPDATE", (lead_id, tenant_id))
        lead = cur.fetchone()
        if not lead or lead.get("outcome") or lead.get("dropped_at") or lead.get("stage") == "won":
            return ""
        opp_out, lead_out, reason = KINDS[mv]
        outcome = opp_out if lead.get("is_opportunity") else lead_out
        if mv == "not_fit" and r.get("not_fit_reason"):
            reason = str(r["not_fit_reason"])[:200]
        saved = f"{reason}: \"{words[:200]}\""
        cur.execute("""UPDATE merchant_pipeline_leads SET dropped_at=NOW(), dropped_reason=%s, outcome=%s, updated_at=NOW()
                        WHERE id=%s AND tenant_id=%s AND outcome IS NULL AND dropped_at IS NULL""",
                    (saved[:300], outcome, lead_id, tenant_id))
        if not cur.rowcount:
            return ""
        try:
            import lead_followups
            lead_followups.on_close(cur, lead_id)
        except Exception as e:
            print("⚠️ sfu_moves follow-up close:", e)
        record(cur, tenant_id, lead, outcome, reason, words, channel)
        conn.commit()
    finally:
        cur.close(); conn.close()
    try:
        import merchant_pipeline
        merchant_pipeline.record_stage_change(lead_id, lead.get("stage"), outcome, AI_BY, saved[:300])
    except Exception as e:
        print("⚠️ sfu_moves stage change:", e)
    _timeline(tenant_id, lead_id, f"Moved to {WORDS[outcome]} by your AI Agent. {reason}: \"{words[:300]}\"")
    alert(tenant_id, lead, outcome, reason, words)
    return outcome


def _timeline(tenant_id, lead_id, detail, action=ACTION, actor_key="system:followup", actor_name=AI_BY, auto=True):
    try:
        import staff_activity
        staff_activity.log(action, tenant_id, lead_id=lead_id, detail=detail[:500], actor_key=actor_key,
                           actor_name=actor_name, auto=auto)
    except Exception as e:
        print("⚠️ sfu_moves timeline:", e)


def alert(tenant_id: int, lead: dict, outcome: str, reason: str, words: str, email: bool = True):
    """App alert + email to the owner of the deal (account owner if nobody). Never WhatsApp."""
    name = lead.get("contact_person") or lead.get("customer_name") or "A customer"
    title = f"{name} moved to {WORDS[outcome]} by your AI Agent"
    url = "/follow-ups?tab=done"
    key = lead.get("assigned_key") or ""
    try:
        import requests
        requests.post(os.getenv("WA_GATEWAY_INTERNAL_URL", "http://127.0.0.1:8001") + "/internal/push-send",
                      json={"tenant_id": int(tenant_id),
                            "team_member_ids": [int(key[5:])] if key.startswith("team:") and key[5:].isdigit() else [],
                            "include_owner": True,
                            "title": title[:120], "body": (f"{reason}: \"{words}\"" if words else reason)[:180],
                            "url": url, "tag": f"aimove-{lead['id']}"},
                      headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")}, timeout=15)
    except Exception as e:
        print("⚠️ sfu_moves push:", e)
    if not email:
        return      # the caller sends its own email
    try:
        import auto_followups as _af
        conn, cur = _db()
        try:
            base = (os.getenv("PORTAL_BASE_URL") or "").rstrip("/")
            _af.notify(cur, tenant_id, "owner", f"aimove:{lead['id']}:{outcome}:{_dt.date.today().isoformat()}", title,
                       [f"{reason}." + (f" Their words: \"{words[:400]}\"" if words else ""),
                        "Follow-ups to them have stopped. If that's wrong, press Undo in Follow-ups › Done: they go back "
                        "to the step they were on and follow-ups start again."],
                       lead_id=lead["id"], link=(base + url) if base else "")
            conn.commit()
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print("⚠️ sfu_moves email:", e)


def undo(tenant_id: int, move_id: int, by: str, by_key: str) -> tuple:
    """Put the customer back on the step they were on (only if nobody changed it since)."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM sfu_moves WHERE id=%s AND tenant_id=%s FOR UPDATE", (move_id, tenant_id))
        m = cur.fetchone()
        if not m or m["undone_at"]:
            return False, "Nothing to undo."
        cur.execute("""UPDATE merchant_pipeline_leads SET dropped_at=NULL, dropped_reason=NULL, outcome=NULL, updated_at=NOW()
                        WHERE id=%s AND tenant_id=%s AND outcome=%s""", (m["lead_id"], tenant_id, m["outcome"]))
        if not cur.rowcount:
            return False, "Someone has changed this customer since, so there's nothing to undo."
        cur.execute("UPDATE sfu_moves SET undone_at=NOW(), undone_by=%s WHERE id=%s", (by[:200], move_id))
        cur.execute("""INSERT INTO merchant_pipeline_stage_history (lead_id, from_stage, to_stage, changed_by, notes)
                       VALUES (%s,%s,%s,%s,%s)""",
                    (m["lead_id"], m["outcome"], m["from_stage"] or "lead", by[:200], "Undo: back to the step it was on"))
        conn.commit()
    finally:
        cur.close(); conn.close()
    _timeline(tenant_id, m["lead_id"], f"Undo: back from {WORDS.get(m['outcome'], m['outcome'])}. Follow-ups start again.",
              action=ACTION_UNDO, actor_key=by_key, actor_name=by, auto=False)
    return True, ""


def recent(tenant_id: int, days: int = 7, lead_ids=None) -> list:
    ensure_tables()
    conn, cur = _db()
    try:
        q = """SELECT m.*, l.customer_name, l.contact_person, l.is_opportunity, l.assigned_key, l.assigned_to
                 FROM sfu_moves m JOIN merchant_pipeline_leads l ON l.id=m.lead_id AND l.tenant_id=m.tenant_id
                WHERE m.tenant_id=%s AND m.at > NOW() - make_interval(days => %s)"""
        args = [tenant_id, days]
        if lead_ids is not None:
            q += " AND m.lead_id = ANY(%s)"
            args.append(list(lead_ids))
        cur.execute(q + " ORDER BY m.at DESC LIMIT 200", args)
        rows = cur.fetchall()
    finally:
        cur.close(); conn.close()
    for r in rows:
        r["words"] = data_crypto.dec(r["words_enc"]) if r.get("words_enc") else ""
        r["outcome_word"] = WORDS.get(r["outcome"], r["outcome"])
    return rows
