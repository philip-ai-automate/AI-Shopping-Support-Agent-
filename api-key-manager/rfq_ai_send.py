"""
rfq_ai_send.py — putting a message in the buyer's own chat (WhatsApp or website chat).

18 Dec 2026: your AI Agent could send made-to-order quotations by itself. Retired in the
RFQ Agent merge (26 Dec 2026): staff approve every quotation, then quote_ai_send.py
sends it with chat_text() and _post_chat() below.
"""
import json
import re
import threading
import time
from datetime import date

import psycopg2.extras

import data_crypto
from db import get_db_connection

ACTOR = {"key": "ai", "label": "Your AI Agent"}
CHAT_LABEL = "AI Agent"          # only if the business has no name: the business name is shown (user 18 Dec 2026)


def _db():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def _money(v, cur_code):
    import quote_requests as qr
    return qr.money(v, cur_code)


def chat_text(q: dict, doc: dict, biz: str, link: str, email: str, whatsapp: bool) -> str:
    """The quotation message in the chat (mock-up Da1HUGLWYa6WoKaadh9nP4)."""
    b = (lambda t: f"*{t}*") if whatsapp else (lambda t: f"**{t}**")
    lines = doc.get("lines") or []
    items = "\n".join(f"{ln['name']} × {'%g' % (ln.get('qty') or 0)}" for ln in lines[:6])
    vu = doc["valid_until"].strftime("%d %B %Y").lstrip("0")
    out = [b(f"Quotation {doc['number']}: {biz}"), "", items,
           f"Total: {b(_money(doc['subtotal'], doc['currency']))} excluding VAT, "
           f"{b(_money(doc['total'], doc['currency']))} with VAT",     # always both (user 18 Dec 2026)
           f"Valid until {b(vu)}", ""]
    out.append(f"View your quotation {doc['number']}: {link}" if whatsapp
               else f"[View your quotation {doc['number']}]({link})")
    out.append("")
    out.append((f"I've also sent it to {b(email)}. " if email else "") + "To go ahead, just reply here.")
    return "\n".join(out)


def _post_chat(tenant_id: int, session_id: str, text: str, label: str = "") -> tuple:
    """Put the message in the buyer's chat: WhatsApp (24-hour window: they just wrote) or website chat."""
    if session_id.startswith("wa-"):
        import requests as _req
        import auto_followups as af
        phone = (re.findall(r"(\d{7,15})$", session_id) or [""])[0]
        conn, cur = _db()
        try:
            if not af.window_open(cur, tenant_id, phone):
                return False, "WhatsApp 24-hour window closed"
            num = af.sending_number(cur, tenant_id, af.get_settings(tenant_id, cur), phone)
        finally:
            cur.close(); conn.close()
        if not num:
            return False, "no WhatsApp number connected"
        r = _req.post(f"{af.GRAPH}/{num['phone_number_id']}/messages", timeout=20,
                      headers={"Authorization": f"Bearer {num['access_token']}"},
                      json={"messaging_product": "whatsapp", "recipient_type": "individual", "to": phone,
                            "type": "text", "text": {"body": text[:4096], "preview_url": True}})
        if r.status_code != 200:
            print(f"⚠️ rfq ai send WA {r.status_code} {r.text[:300]}")
            return False, "WhatsApp didn't accept the message"
        meta_id = (r.json().get("messages") or [{}])[0].get("id")
        conn, cur = _db()
        try:
            cur.execute("""INSERT INTO wa_message_log (tenant_id, phone_number_id, customer_phone, direction, content,
                               message_type, meta_message_id, sent_by_label)
                           VALUES (%s,%s,%s,'outbound',%s,'agent_reply',%s,%s)""",
                        (tenant_id, num["phone_number_id"], phone, data_crypto.enc(text), meta_id, ACTOR["label"]))
            conn.commit()
        finally:
            cur.close(); conn.close()
        return True, "whatsapp"
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO web_chat_replies (tenant_id, session_id, content, sent_by_label)
                       VALUES (%s,%s,%s,%s)""", (tenant_id, session_id[:64], data_crypto.enc(text), (label or CHAT_LABEL)[:100]))
        conn.commit()
    finally:
        cur.close(); conn.close()
    return True, "web"
