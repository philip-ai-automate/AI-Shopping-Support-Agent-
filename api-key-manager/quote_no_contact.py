"""quote_no_contact.py: a website or Messenger customer wants a quotation but left no email or number (31 Dec 2026).

Nobody could be told before: the request was skipped without a word. Now, once the chat has been quiet for
QUIET_MIN minutes (they may still be typing their email), the conversation is shown to the team as needing them,
once per chat. If they leave an email or number later, the request is made as usual."""
import os

import psycopg2.extras

from db import get_db_connection

WAITING, SHOWN = "quote_no_contact", "quote_nc_shown"      # lead_qual_sources.verdict (20 characters at most)
QUIET_MIN = 10


def wanted(tenant_id: int, r: dict) -> bool:
    import quote_requests as QR
    return bool(r.get("intent") in QR.QUOTE_INTENTS and r.get("items") and QR.allowed(tenant_id))


def _why() -> str:
    return "Wants a quotation but left no email or phone number. Reply in this chat."


def show(tenants: list) -> int:
    n = 0
    try:
        conn = get_db_connection(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        try:
            cur.execute("""UPDATE lead_qual_sources SET verdict=%s
                            WHERE tenant_id = ANY(%s) AND verdict=%s AND source_key LIKE 'chat:%%'
                              AND updated_at BETWEEN NOW() - INTERVAL '2 days' AND NOW() - make_interval(mins => %s)
                        RETURNING tenant_id, source_key""", (SHOWN, list(tenants), WAITING, QUIET_MIN))
            due = [dict(r) for r in cur.fetchall()]
            conn.commit()
            for d in due:
                try:
                    n += bool(_one(cur, int(d["tenant_id"]), d["source_key"][5:]))
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    print(f"⚠️ quote_no_contact {d['source_key']}:", e)
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print("⚠️ quote_no_contact.show:", e)
    return n


def _one(cur, tenant_id: int, session: str) -> bool:
    import data_crypto
    if session.startswith(("playground-", "test-", "demo-", "cw-", "wa-", "em-")):
        return False
    if session.startswith("fb-"):
        page, _, psid = session[3:].partition("-")
        cur.execute("""INSERT INTO fb_chat_handover (tenant_id, chat_key, reason) VALUES (%s,%s,'ai')
                       ON CONFLICT (tenant_id, chat_key) DO NOTHING RETURNING 1""", (tenant_id, f"fb:{page}:{psid}"))
        if not cur.fetchone():
            return False                    # already with the team
        cur.connection.commit()
        _tell(cur, tenant_id, f"fb:{page}:{psid}")
        return True
    # website chat: the Inbox shows it needs the team; the gateway sends the staff alert
    cur.execute("SELECT 1 FROM handoff_requests WHERE tenant_id=%s AND session_id=%s AND status='pending' LIMIT 1", (tenant_id, session))
    if cur.fetchone():
        return False
    cur.execute("""INSERT INTO handoff_requests (tenant_id, session_id, visitor_message, status) VALUES (%s,%s,%s,'pending')""",
                (tenant_id, session, data_crypto.enc(_why())))
    cur.execute("""INSERT INTO web_chat_alert_queue (tenant_id, session_id, label, preview, reason, allow_owner)
                   VALUES (%s,%s,%s,%s,'handoff',TRUE)""",
                (tenant_id, session[:64], data_crypto.enc("Website visitor"), data_crypto.enc(_why())))
    return True


def _tell(cur, tenant_id: int, chat_key: str) -> None:
    """App alert + one email to the owner (never WhatsApp)."""
    from urllib.parse import quote
    url, title = "/inbox?phone=" + quote(chat_key, safe=""), "A Messenger customer wants a quotation"
    try:
        import requests
        requests.post(os.getenv("WA_GATEWAY_INTERNAL_URL", "http://127.0.0.1:8001") + "/internal/push-send",
                      json={"tenant_id": tenant_id, "team_member_ids": [], "include_owner": True, "title": title,
                            "body": _why(), "url": url, "tag": f"quote-nc-{chat_key}"},
                      headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")}, timeout=15)
    except Exception as e:
        print("⚠️ quote_no_contact push:", e)
    try:
        import auto_followups as AF
        base = (os.getenv("PORTAL_BASE_URL") or "").rstrip("/")
        AF.notify(cur, tenant_id, "owner", f"quote-nc:{chat_key}", title, [_why()], link=(base + url) if base else "")
    except Exception as e:
        print("⚠️ quote_no_contact email:", e)
