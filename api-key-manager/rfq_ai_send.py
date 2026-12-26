"""
rfq_ai_send.py — RFQ Agent › Settings: your AI Agent sends made-to-order
quotations itself (18 Dec 2026, user; mock-up Da1HUGLWYa6WoKaadh9nP4).

Off until the business ticks it (RFQ Agent › Settings, plans with price rules).
The AI Agent sends the quotation only when ALL of these are true:
  1. every must-have detail is collected,
  2. the buyer saw the summary and the price in the chat and said it's right,
  3. every line is priced by the business's price rules (nothing for the team to price),
  4. the quotation is made in PhiXtra (Quotation design),
and (user 18 Dec) no rule ticked in Quotation settings › Approvals applies
(total over an amount, discount, first quotation to a new buyer), and online
quotation links are on (the buyer gets the link). Otherwise the quotation waits
for a manager, as before.

How it goes (user 18 Dec): the AI Agent's reply thanks the buyer and says the
quotation is on its way; a few seconds later a separate message in the same chat
(website chat or WhatsApp) carries the online quotation link, and the PDF goes by
email when the buyer's email is known. The request shows "Sent by your AI Agent",
the team gets an alert, quote follow-ups run as for any sent quotation.
Image to Quotation (listed products) is never sent this way.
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


def ensure_tables():
    conn, cur = _db()
    try:
        cur.execute("""CREATE TABLE IF NOT EXISTS rfq_settings (
                         tenant_id INTEGER PRIMARY KEY,
                         settings JSONB NOT NULL DEFAULT '{}'::jsonb,
                         updated_by VARCHAR(200), updated_at TIMESTAMPTZ DEFAULT NOW())""")
        conn.commit()
    finally:
        cur.close(); conn.close()


def settings(tenant_id: int) -> dict:
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT settings FROM rfq_settings WHERE tenant_id=%s", (int(tenant_id),))
        r = cur.fetchone()
    finally:
        cur.close(); conn.close()
    raw = (r or {}).get("settings") or {}
    # 23 Dec 2026 (user): your AI Agent sends made-to-order quotations by default; staff approval
    # only when the business switches it on ("approve"). The old "ai_send" tick is no longer read.
    approve = bool(raw.get("approve"))
    return {"approve": approve, "ai_send": not approve}


def save_approve(tenant_id: int, approve: bool, by: str):
    """RFQ Agent › Settings: staff approve made-to-order quotations before they are sent."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO rfq_settings (tenant_id, settings, updated_by, updated_at) VALUES (%s,%s,%s,NOW())
                       ON CONFLICT (tenant_id) DO UPDATE SET settings=EXCLUDED.settings,
                              updated_by=EXCLUDED.updated_by, updated_at=NOW()""",
                    (int(tenant_id), psycopg2.extras.Json({"approve": bool(approve)}), (by or "")[:200]))
        conn.commit()
    finally:
        cur.close(); conn.close()


def approval_on(tenant_id: int) -> bool:
    try:
        return settings(tenant_id)["approve"]
    except Exception as e:
        print("⚠️ rfq_ai_send.approval_on:", e)
        return False


def save(tenant_id: int, ai_send: bool, by: str):
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO rfq_settings (tenant_id, settings, updated_by, updated_at) VALUES (%s,%s,%s,NOW())
                       ON CONFLICT (tenant_id) DO UPDATE SET settings=EXCLUDED.settings,
                              updated_by=EXCLUDED.updated_by, updated_at=NOW()""",
                    (int(tenant_id), psycopg2.extras.Json({"ai_send": bool(ai_send)}), (by or "")[:200]))
        conn.commit()
    finally:
        cur.close(); conn.close()


def available(tenant_id: int) -> bool:
    """The option needs price rules (Growth and Scale)."""
    import rfq_agent as RA
    import rfq_price as RP
    return RA.allowed(tenant_id) and RP.instant_allowed(tenant_id)


def on(tenant_id: int) -> bool:
    try:
        return available(tenant_id) and settings(tenant_id)["ai_send"]
    except Exception as e:
        print("⚠️ rfq_ai_send.on:", e)
        return False


# ── the checks ──────────────────────────────────────────────────────────────

def _lead_for_chat(cur, tenant_id: int, session_id: str):
    cur.execute("SELECT lead_id FROM lead_qual_sources WHERE tenant_id=%s AND source_key=%s",
                (tenant_id, "chat:" + session_id))
    r = cur.fetchone()
    if r and r["lead_id"]:
        return r["lead_id"]
    m = re.search(r"(\d{7,15})$", session_id) if session_id.startswith("wa-") else None
    if m:
        cur.execute("""SELECT id FROM merchant_pipeline_leads WHERE tenant_id=%s AND dropped_at IS NULL
                         AND (right(regexp_replace(COALESCE(whatsapp_number,''),'\\D','','g'),9)=%s
                              OR right(regexp_replace(COALESCE(phone,''),'\\D','','g'),9)=%s)
                        ORDER BY updated_at DESC NULLS LAST LIMIT 1""", (tenant_id, m.group(1)[-9:], m.group(1)[-9:]))
        r = cur.fetchone()
        return r["id"] if r else None
    return None


def _tax_rate(cur, tenant_id: int) -> float:
    """The VAT rate a new draft gets (quote_quotes.start: the last sent quotation's, else the default)."""
    import quote_quotes as qq
    cur.execute("""SELECT data->'tax' AS tax FROM quotations WHERE tenant_id=%s AND status='sent'
                    ORDER BY sent_at DESC LIMIT 1""", (tenant_id,))
    t = (cur.fetchone() or {}).get("tax") or dict(qq.TAX_DEFAULT)
    return float(t.get("rate") or 0)


def precheck(tenant_id: int, session_id: str, total_ex_vat: float, team_lines: bool) -> tuple:
    """Before the AI Agent tells the buyer it will send the quotation: (True, '') or (False, why).
    The same checks as at sending, from what is known in the chat (price rules total)."""
    import quote_quotes as qq
    import quote_design as qd
    import quote_requests as qr
    if not on(tenant_id):
        return False, "option off"
    if team_lines:
        return False, "a line is left for the team to price"
    if not qq.is_on(tenant_id):
        return False, "quotations are not made in PhiXtra"
    import customer_sync as CS
    if CS.chat_held(tenant_id, session_id):
        return False, "the customer is archived, inactive or blocked in the connected app"
    if not qd.ready(tenant_id):
        return False, "Quotation design not finished"
    s = qr.settings(tenant_id)
    if not s.get("online_link"):
        return False, "online quotation links are off"
    import quote_approval as qa
    r = qa.rules(tenant_id)
    conn, cur = _db()
    try:
        if r.get("appr_amount_on") and r.get("appr_amount") is not None:
            total = float(total_ex_vat or 0) * (1 + _tax_rate(cur, tenant_id) / 100)
            if total > float(r["appr_amount"]):
                return False, "Approvals rule: total over the amount"
        # appr_disc: lines priced by the price rules carry no discount (price = the rules' price)
        if r.get("appr_new_buyer"):
            lead_id = _lead_for_chat(cur, tenant_id, session_id)
            fake = {"id": 0, "lead_id": lead_id}
            m = re.search(r"(\d{7,15})$", session_id) if session_id.startswith("wa-") else None
            if m:
                fake["buyer_phone"] = m.group(1)
            if qa._new_buyer(cur, tenant_id, fake):
                return False, "Approvals rule: first quotation to a new buyer"
    finally:
        cur.close(); conn.close()
    return True, ""


def _final_checks(tenant_id: int, q: dict, req: dict) -> list:
    """What still stops the AI Agent sending this draft (empty = it may)."""
    import quote_quotes as qq
    import quote_approval as qa
    why = []
    if not on(tenant_id):
        why.append("staff approval is on" if approval_on(tenant_id) else "price rules aren't on this plan")
    if not req.get("rfq") or req.get("rfq_missing"):
        why.append("not every must-have detail is collected")
    d = q.get("data") or {}
    if not d.get("lines") or any(not ln.get("mto") or ln.get("price_by") != "rules" for ln in d["lines"]):
        why.append("not every line is priced by your price rules")
    if any(not c.get("rules") for c in d.get("charges") or []):
        why.append("a charge was not worked out by your price rules")
    # "Answer the buyer's question" is for the team: in an AI Agent made-to-order chat the AI Agent
    # has answered the buyer in the chat itself (18 Dec 2026 test), so it doesn't stop the AI Agent.
    bad = [t for lvl, t in qq.checks(tenant_id, q, req) if lvl == "bad" and not t.startswith("Answer the buyer's question")]
    why += bad
    rules_why = qa.reasons(tenant_id, q, req, own_rules_only=True)     # the business's own Approvals rules
    why += ["Approvals: " + w for w in rules_why]
    return why


# ── sending ─────────────────────────────────────────────────────────────────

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


def _event(tenant_id, request_id, what):
    import quote_requests as qr
    conn, cur = _db()
    try:
        qr._event(cur, request_id, what, ACTOR["label"])
        conn.commit()
    finally:
        cur.close(); conn.close()


def _alert(tenant_id, req, title, lines):
    try:
        import auto_followups as af
        import os
        portal = os.getenv("PORTAL_BASE_URL", "https://portal.phixtra.com")
        conn, cur = _db()
        try:
            af.notify(cur, tenant_id, "owner", f"rfq_ai_send:{req['id']}:{title[:20]}",
                      title, lines, lead_id=req.get("lead_id"), link=f"{portal}/quotations/requests/{req['id']}")
            conn.commit()
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print("⚠️ rfq ai send alert:", e)


def _find(tenant_id: int, session_id: str):
    """This chat's made-to-order request (To quote) and its draft quotation."""
    import quote_requests as qr
    import quote_quotes as qq
    conn, cur = _db()
    try:
        lead_id = _lead_for_chat(cur, tenant_id, session_id)
        if not lead_id:
            return None, None
        cur.execute("""SELECT id FROM quote_requests WHERE tenant_id=%s AND lead_id=%s AND rfq AND status='to_quote'
                        ORDER BY id DESC LIMIT 1""", (tenant_id, lead_id))
        r = cur.fetchone()
    finally:
        cur.close(); conn.close()
    if not r:
        return None, None
    req = qr.get(tenant_id, r["id"])
    drafts = [x for x in qq.for_request(tenant_id, r["id"]) if x.get("status") == "draft"]
    if not drafts:
        qr.auto_draft(tenant_id, r["id"])
        drafts = [x for x in qq.for_request(tenant_id, r["id"]) if x.get("status") == "draft"]
    q = qq.get(tenant_id, drafts[0]["id"]) if drafts else None
    return req, q


def send_now(tenant_id: int, session_id: str) -> dict:
    """The buyer confirmed: read the chat now (request + draft), check, send. Never raises."""
    try:
        import lead_qualify as lq
        import quote_quotes as qq
        import quote_design as qd
        import quote_online as qon
        conn, cur = _db()
        try:
            cur.execute("SELECT max(id) AS last FROM chat_messages WHERE tenant_id=%s AND session_id=%s AND role='user'",
                        (tenant_id, session_id))
            last = (cur.fetchone() or {}).get("last")
        finally:
            cur.close(); conn.close()
        if last:
            lq.qualify_chat(tenant_id, session_id, last)          # makes / updates the request and its draft
        req, q = _find(tenant_id, session_id)
        if not req or not q:
            print(f"   [RFQ AI SEND] tenant={tenant_id} {session_id}: no request or draft yet")
            return {"sent": False, "why": "no request or draft"}
        why = _final_checks(tenant_id, q, req)
        link = None
        if not why:
            link = qon.link_for_quotation(tenant_id, q, "en")
            if not link:
                why = ["online quotation links are off"]
        if why:
            _event(tenant_id, req["id"], "Your AI Agent didn't send this quotation by itself: " + "; ".join(why)[:400]
                   + ". It waits for approval.")
            # Core flow (22 Dec 2026): no "please send it" for a person; it goes up for approval
            # and your AI Agent sends it once approved.
            try:
                import quote_ai_send as _qas
                _qas.after_draft(tenant_id, q["id"], req, force_rfq=True)
            except Exception as e:
                print("⚠️ rfq ai send → approval:", e)
            print(f"   [RFQ AI SEND] tenant={tenant_id} R-{req['ref_no']} NOT sent: {why}")
            return {"sent": False, "why": why}
        if not qq._claim(q["id"]):
            return {"sent": False, "why": "already being sent"}
        try:
            doc = qq.to_doc(tenant_id, q, qd.get(tenant_id), req)
            pdf = qq.make_pdf(tenant_id, q, req)
            fname = qq.pdf_name(tenant_id, q)
            biz = qd.profile(tenant_id)["name"]
            email = (req.get("buyer_email") or "").strip().lower() or None
            emailed = False
            if email:
                subj, body = qq.cover("en", q, req, tenant_id, link)
                from portal_utils import send_email_with_attachment
                import html as _html
                s = qd.get(tenant_id)
                reply = (q["data"].get("prepared_by") or {}).get("email") or s.get("email") or None
                emailed = send_email_with_attachment(
                    email, subj, '<div style="font-family:Arial,sans-serif;font-size:14px;line-height:1.6;color:#17212E;'
                    'white-space:pre-line">' + _html.escape(body) + "</div>", pdf, fname, "application/pdf",
                    text_body=body, from_name=biz, reply_to=reply, cc_email=reply)
            ok, via = _post_chat(tenant_id, session_id,
                                 chat_text(q, doc, biz, link, email if emailed else None, session_id.startswith("wa-")), label=biz)
            if not ok and not emailed:
                qq._release(q["id"])
                _event(tenant_id, req["id"], f"Your AI Agent couldn't send this quotation ({via}). It waits for approval.")
                try:      # core flow (22 Dec 2026): up for approval, not "please send it"
                    import quote_ai_send as _qas
                    _qas.after_draft(tenant_id, q["id"], req, force_rfq=True)
                except Exception as e:
                    print("⚠️ rfq ai send → approval:", e)
                return {"sent": False, "why": via}
            sent_via = "email" if emailed else ("whatsapp" if via == "whatsapp" else "other")
            conn, cur = _db()
            try:
                cur.execute("""UPDATE quotations SET status='sent', pdf=%s, total=%s, sent_at=NOW(), sent_via=%s,
                                      sent_to=%s, sent_by=%s, data = data || '{"ai_sent": true}'::jsonb, updated_at=NOW()
                                WHERE id=%s AND status='sending'""",
                            (psycopg2.Binary(pdf), doc["total"], sent_via, (email or session_id)[:255],
                             ACTOR["label"], q["id"]))
                conn.commit()
            finally:
                cur.close(); conn.close()
            import quote_requests as qr
            qr.mark_sent(tenant_id, req["id"], {"value": doc["total"], "currency": doc["currency"],
                                                "valid_until": doc["valid_until"], "number": qq.full_number(q),
                                                "via": sent_via, "pdf": pdf, "pdf_name": fname}, ACTOR)
            where = ("in the WhatsApp chat" if via == "whatsapp" else "in the website chat") if ok else ""
            _event(tenant_id, req["id"], f"Sent by your AI Agent: quotation {qq.full_number(q)} "
                   + " and ".join(x for x in (where, f"by email to {email}" if emailed else "") if x) + ".")
            _alert(tenant_id, req, f"Your AI Agent sent quotation {qq.full_number(q)}",
                   [f"R-{req['ref_no']}: {req.get('buyer_company') or req.get('buyer_name') or 'a buyer'} confirmed the "
                    f"details and price, so your AI Agent sent quotation {qq.full_number(q)} for "
                    f"{_money(doc['total'], doc['currency'])} " + " and ".join(x for x in (where, "by email" if emailed else "") if x) + ".",
                    "Priced by your price rules. Quote follow-ups run as usual."])
            print(f"   [RFQ AI SEND] tenant={tenant_id} R-{req['ref_no']} SENT {qq.full_number(q)}, chat: {via if ok else 'NOT sent (' + via + ')'}"
                  + (" + email" if emailed else ""))
            return {"sent": True, "number": qq.full_number(q), "via": via, "emailed": emailed}
        except Exception:
            qq._release(q["id"])
            raise
    except Exception as e:
        print(f"⚠️ rfq_ai_send.send_now tenant={tenant_id} {session_id}:", e)
        return {"sent": False, "why": str(e)}


def send_later(tenant_id: int, session_id: str, wait: float = 3.0):
    """In the background, after the AI Agent's reply is saved."""
    from flask import current_app
    app = current_app._get_current_object()     # the quotation PDF is made from templates

    def run():
        time.sleep(wait)
        with app.app_context(), app.test_request_context("/"):
            send_now(tenant_id, session_id)
    threading.Thread(target=run, daemon=True).start()
