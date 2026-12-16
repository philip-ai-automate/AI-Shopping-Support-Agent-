"""Board 13 part 3 (9 Dec 2026): same company? Your AI Agent asks the customer.

A new enquiry has the same company name as a customer you already have, but
a different email and number. Your AI Agent never joins them on a guess and
never sends it to your team to decide: it asks the customer, "Are you with
Grant Interiors in Leeds? We already work with Holly Grant there." (a message
your team approves in Follow-ups › To approve, like every follow-up).
  Yes      → added to that company as a new contact (Contacts › Companies),
             with the conversation; on the timeline.
  No       → kept as a new customer.
  No answer→ kept separate, nothing joined."""
import psycopg2.extras

import data_crypto
from db import get_db_connection

AI_BY = "Your AI Agent"
ACTION = "same_company_added"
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
        cur.execute("""CREATE TABLE IF NOT EXISTS sfu_company_asks (
                           id            BIGSERIAL PRIMARY KEY,
                           tenant_id     INTEGER NOT NULL,
                           lead_id       INTEGER NOT NULL,      -- the new customer
                           other_lead_id INTEGER NOT NULL,      -- the customer you already have
                           company       VARCHAR(300),
                           asked         VARCHAR(30),           -- asked | already asking | no way to ask | ...
                           answer        VARCHAR(10),           -- yes | no
                           words_enc     TEXT,
                           asked_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           answered_at   TIMESTAMPTZ,
                           UNIQUE (tenant_id, lead_id, other_lead_id))""")
        conn.commit()
        _ready = True
    finally:
        cur.close(); conn.close()


def question(other: dict) -> str:
    company = (other.get("customer_name") or "").strip()
    city = (other.get("addr_city") or "").strip()
    person = (other.get("contact_person") or "").strip()
    q = f"Are you with {company}" + (f" in {city}" if city else "") + "?"
    return q + (f" We already work with {person} there." if person else " We already work with them.")


def ask(tenant_id: int, lead_id: int, other: dict) -> str:
    """Once per pair. Returns what happened."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO sfu_company_asks (tenant_id, lead_id, other_lead_id, company)
                       VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id""",
                    (tenant_id, lead_id, other["id"], (other.get("customer_name") or "")[:300]))
        row = cur.fetchone()
        conn.commit()
    finally:
        cur.close(); conn.close()
    if not row:
        return "asked before"
    import sfu_engine as SE
    try:
        res = SE.ask_customer(tenant_id, lead_id, question(other),
                              f"same company name as {other.get('customer_name')}, but a different email and number")
    except Exception as e:
        print("⚠️ sfu_company ask:", e)
        res = "error"
    conn, cur = _db()
    try:
        cur.execute("UPDATE sfu_company_asks SET asked=%s WHERE id=%s", (res[:30], row["id"]))
        conn.commit()
    finally:
        cur.close(); conn.close()
    return res


def _said(words: str, text: str) -> bool:
    import re
    n = lambda t: re.sub(r"[^\w]+", " ", (t or "").lower()).strip()
    w = n(words)
    return len(w) >= 2 and w in n(text)


def answer(tenant_id: int, lead_id: int, r: dict, text: str) -> str:
    """The customer answered the question (qualification AI field
    company_answer + their exact words). Returns yes / no / ""."""
    ans = r.get("company_answer")
    if ans not in ("yes", "no"):
        return ""
    words = (r.get("company_answer_words") or "").strip()
    if not _said(words, text):
        return ""
    ensure_tables()
    conn, cur = _db()
    try:
        # Only a question that really went to them (sent), still unanswered.
        cur.execute("""SELECT a.* FROM sfu_company_asks a
                        WHERE a.tenant_id=%s AND a.lead_id=%s AND a.answer IS NULL AND a.asked='asked'
                          AND EXISTS (SELECT 1 FROM sfu_items i WHERE i.tenant_id=a.tenant_id AND i.lead_id=a.lead_id
                                        AND i.step=-3 AND i.status='sent' AND i.created_at >= a.asked_at - INTERVAL '1 minute')
                        ORDER BY a.id DESC LIMIT 1 FOR UPDATE""", (tenant_id, lead_id))
        a = cur.fetchone()
        if not a:
            return ""
        cur.execute("UPDATE sfu_company_asks SET answer=%s, words_enc=%s, answered_at=NOW() WHERE id=%s",
                    (ans, data_crypto.enc(words[:600]), a["id"]))
        conn.commit()
        if ans == "no":
            return "no"
        cur.execute("SELECT * FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s", (a["other_lead_id"], tenant_id))
        other = cur.fetchone()
        if not other:
            return ""
        company_id = other.get("company_id")
        name = (other.get("customer_name") or a["company"] or "").strip()
        if not company_id:
            cur.execute("SELECT id FROM crm_companies WHERE tenant_id=%s AND lower(name)=lower(%s) LIMIT 1", (tenant_id, name))
            row = cur.fetchone()
            if row:
                company_id = row["id"]
            else:
                cur.execute("INSERT INTO crm_companies (tenant_id, name, added_by_key) VALUES (%s,%s,'ai') RETURNING id",
                            (tenant_id, name[:200]))
                company_id = cur.fetchone()["id"]
            cur.execute("UPDATE merchant_pipeline_leads SET company_id=%s WHERE id=%s AND company_id IS NULL",
                        (company_id, other["id"]))
        cur.execute("""UPDATE merchant_pipeline_leads SET company_id=%s, customer_name=%s, updated_at=NOW()
                        WHERE id=%s AND tenant_id=%s""", (company_id, name[:300], lead_id, tenant_id))
        conn.commit()
    finally:
        cur.close(); conn.close()
    try:
        from portal_routes import _link_lead_to_contact_now
        _link_lead_to_contact_now(tenant_id, lead_id)      # the new contact, under that company
    except Exception as e:
        print("⚠️ sfu_company contact:", e)
    try:
        import staff_activity
        staff_activity.log(ACTION, tenant_id, lead_id=lead_id, company_id=company_id,
                           detail=f"Added to {name} as a new contact by your AI Agent. Their words: \"{words[:300]}\""[:500],
                           actor_key="system:followup", actor_name=AI_BY, auto=True)
    except Exception as e:
        print("⚠️ sfu_company timeline:", e)
    return "yes"
