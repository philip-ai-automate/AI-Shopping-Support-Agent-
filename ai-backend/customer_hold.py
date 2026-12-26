"""
customer_hold.py: the customer in this chat can't be used in the business's app (archived in Xero,
inactive in QuickBooks or Sage, blocked in Business Central), so a quotation for them is on hold until
the business restores them (26 Dec 2026, portal: customer_sync.py). Your AI Agent takes the request as
usual, gives no time and never mentions the hold. Wording approved by the owner:
"Thank you, Amira. I have your request for 200 oak panels. The team will review it and I will send your
quotation here once it is ready."
"""
import re

from db import get_db_connection

TEXT = """

THIS CUSTOMER'S QUOTATION, IMPORTANT (this replaces every other instruction about when the quotation is sent and who sends it):
- Once you have what the quotation needs, or when they ask about their quotation, thank them by name if you know it, say what they asked for, and say that the team will review it and that you will send their quotation here once it is ready. For example: "Thank you, Amira. I have your request for 200 oak panels. The team will review it and I will send your quotation here once it is ready."
- Never say how long it takes or give a time or a date for the quotation, even if they ask: say you will send it as soon as it is ready.
- Don't say the quotation has been sent, is being sent now or is on its way.
- Never tell them that anything is on hold, archived, inactive or blocked, or that their record or account needs attention.
- Saying this is not a hand-over: set needs_handoff to false for it."""


def on(tenant_id: int, session_id: str) -> bool:
    """Is this chat's customer archived, inactive or blocked in the connected app, or is their quotation on hold
    because their company is? Never raises."""
    try:
        conn = get_db_connection()
    except Exception as e:
        print("⚠️ customer_hold:", e)
        return False
    try:
        cur = conn.cursor()
        cur.execute("SELECT to_regclass('app_customers') IS NOT NULL")
        if not cur.fetchone()[0]:
            return False
        m = re.search(r"(\d{7,15})$", session_id) if session_id.startswith("wa-") else None
        cur.execute("""SELECT 1 FROM app_customers a JOIN wa_contacts c ON c.id=a.contact_id
                        WHERE a.tenant_id=%s AND a.connected AND a.state IN ('archived','inactive','blocked')
                          AND (c.whatsapp_number=%s OR c.id IN
                               (SELECT l.wa_contact_id FROM lead_qual_sources q JOIN merchant_pipeline_leads l ON l.id=q.lead_id
                                 WHERE q.tenant_id=%s AND q.source_key=%s)) LIMIT 1""",
                    (tenant_id, m.group(1) if m else None, tenant_id, "chat:" + session_id))
        if cur.fetchone():
            return True
        cur.execute("""SELECT 1 FROM quote_holds h JOIN quote_requests r ON r.id=h.request_id AND r.status='to_quote'
                         JOIN wa_contacts c ON c.id=h.contact_id
                        WHERE h.tenant_id=%s AND h.released_at IS NULL AND h.company IS NOT NULL AND (c.whatsapp_number=%s OR r.lead_id IN
                              (SELECT q.lead_id FROM lead_qual_sources q WHERE q.tenant_id=%s AND q.source_key=%s)) LIMIT 1""",
                    (tenant_id, m.group(1) if m else None, tenant_id, "chat:" + session_id))
        return cur.fetchone() is not None
    except Exception as e:
        print("⚠️ customer_hold:", e)
        return False
    finally:
        conn.close()


_WHEN = re.compile(r"date|tim(?:e|ing)|when|sen[dt]|ready|long|turnaround|deadline|arriv|receiv|delay|\beta\b|soon|status|news|update|progress|today|tomorrow|\bdays?\b", re.I)


def without_when(statuses: list) -> list:
    """The reply check without "when is my quotation sent": no date is written anywhere, and that would make it a
    hand-over, which this answer is not. Everything else the customer asks is checked as usual."""
    return [s for s in statuses if not (s.get("status") == "not_written" and s.get("kind") == "detail"
                                        and "quot" in f"{s.get('name')} {s.get('of')}".lower() and _WHEN.search(str(s.get("name"))))]


def without_time(text: str) -> str:
    """The quotation rules without the time the business normally gives."""
    text = re.sub(r"tell them, in their language, that you are preparing their quotation.*?This is not a hand-over",
                  "say the team will review it and that you will send their quotation here once it is ready. This is not a hand-over", text)
    text = re.sub(r"who is preparing the quotation\. If they ask about it, say it is being prepared and will be sent to them[^.]*\.(?: Say this time exactly as written here\.)?",
                  "who will review it. If they ask about it, say the team will review it and that you will send the quotation "
                  "here once it is ready.", text)
    return text.replace("Say the team checks the quotation before it is sent.",
                        "Say the team will review it and that you will send the quotation here once it is ready.")
