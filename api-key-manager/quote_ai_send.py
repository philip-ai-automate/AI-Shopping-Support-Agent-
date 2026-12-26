"""Image to Quotation core flow (user design 22 Dec 2026, mock-up H14dz3wnaAN2PN7JL73Qc9).

1. The customer sends a photo or a list; your AI Agent makes the request.
2. Your AI Agent drafts the quotation (quote_requests.auto_draft): in PhiXtra, and with
   "Quote prepared in HubSpot" also as a draft quote on the buyer's HubSpot deal.
3. after_draft(): your AI Agent asks the people who can approve quotations (portal/app
   alert + email; the usual 1-hour reminder). Nobody types or sends a quote.
4. A person who can approve presses "Approve · AI Agent sends it now" on the quotation
   (they may change a line first: their click approves the quotation as it is then).
5. approve_and_send(): your AI Agent sends it straight away on the channel the customer
   used, with the PDF and the online link, and the request moves to Quote sent.

Decided by the user 22 Dec 2026: approvers as today (quotes.approve, else the owner);
no approval = reminder only; HubSpot quotes go out as the PhiXtra PDF + link; an
approver's own change is approved by their click (no second approval).
"""
import re

import quote_requests as qr

ACTOR = qr.AUTO_ACTOR            # {"key": "ai", "label": "Your AI Agent"}


def _session(req: dict) -> str:
    sk = (req or {}).get("source_key")
    if sk is None and (req or {}).get("id"):
        # quote_requests.get() doesn't return source_key: read it here.
        from db import get_db_connection
        conn = get_db_connection()
        cur = conn.cursor()
        try:
            cur.execute("SELECT source_key FROM quote_requests WHERE id=%s", (req["id"],))
            sk = (cur.fetchone() or [None])[0]
        finally:
            cur.close(); conn.close()
    sk = sk or ""
    return sk[5:] if sk.startswith("chat:") else ""


def _first(req: dict) -> str:
    n = (req.get("buyer_name") or "").strip()
    return n.split()[0] if n else (req.get("buyer_company") or "the buyer")


def channel_for(tenant_id: int, req: dict) -> dict:
    """Where your AI Agent sends the quotation:
    {"via": "whatsapp"|"email"|"chat"|None, "to": ..., "email": ..., "chat": session, "label": "Amira on WhatsApp", "why": ...}
    The channel the customer used; WhatsApp only inside its 24-hour window (WhatsApp's own rule),
    then email if the buyer gave one."""
    import quote_quotes as qq
    sess = _session(req)
    phone = re.sub(r"\D", "", req.get("buyer_phone") or "")
    if sess.startswith("wa-"):
        phone = (re.findall(r"(\d{7,15})$", sess) or [phone])[0]
    email = (req.get("buyer_email") or "").strip().lower()
    name = _first(req)
    ch = req.get("channel")
    wa_why = ""
    if phone and ch in ("whatsapp", "manual", "phone"):
        ok, why = qq.wa_ready(tenant_id, phone)
        if ok:
            return {"via": "whatsapp", "to": phone, "email": email, "chat": "", "label": f"{name} on WhatsApp"}
        wa_why = (why if "24 hours" not in why else
                  "The buyer hasn't written on WhatsApp in the last 24 hours, and WhatsApp doesn't allow other "
                  "messages after that. There's no email address for this buyer.")
    web = sess if (sess and not sess.startswith("wa-") and ch == "chat") else ""
    if email:
        return {"via": "email", "to": email, "email": email, "chat": web,
                "label": f"{name} by email ({email})" + (" and in the website chat" if web else "")}
    if web:
        return {"via": "chat", "to": web, "email": "", "chat": web, "label": f"{name} in the website chat"}
    return {"via": None, "to": "", "email": "", "chat": "", "label": "",
            "why": wa_why or "This buyer has no WhatsApp chat open, email address or website chat to send it to."}


def after_draft(tenant_id: int, qid: int, req: dict, alert: bool = True, force_rfq: bool = False):
    """Right after your AI Agent drafted a quotation: HubSpot draft (if chosen), then ask
    for approval. Never raises (called from auto_draft)."""
    import quote_quotes as qq
    import quote_approval as qa
    try:
        req = qr.get(tenant_id, req["id"]) or req
        import customer_sync as CS
        if CS.hold(tenant_id, req["id"]):
            return                               # on hold: carries on when the business restores the customer
        CS.add_at_draft(tenant_id, req)          # a customer who isn't in the app yet is added now, with the draft
        if req.get("rfq") and not force_rfq:
            try:
                import rfq_ai_send
                if rfq_ai_send.on(tenant_id):
                    return          # made-to-order quotations the AI Agent sends by itself (price rules)
            except Exception:
                pass
        q = qq.get(tenant_id, qid)
        if not q or q["status"] != "draft":
            return
        if qr.settings(tenant_id).get("draft_in") == "hubspot":
            try:
                import hubspot_link as H
                if H.active_link(tenant_id):
                    H.push_quotation(tenant_id, q, req, ACTOR, draft=True)
            except Exception as e:
                print(f"⚠️ quote_ai_send HubSpot draft {qid}:", e)
        elif qr.settings(tenant_id).get("draft_in") == "xero":
            try:      # "Quote prepared in Xero" (22 Dec 2026): the draft quote in Xero straight away
                import xero_link as X
                if X.sends_xero_quote(tenant_id):
                    X.push_draft(tenant_id, q, req, ACTOR)
            except Exception as e:
                print(f"⚠️ quote_ai_send Xero draft {qid}:", e)
        if qa.reasons(tenant_id, q, req):
            import auto_followups as af
            ok, msg = qa.ask(tenant_id, qq.get(tenant_id, qid), req, ACTOR, member_id=None, portal_url=af.PORTAL,
                             alert=alert)
            print(f"   [I2Q FLOW] tenant={tenant_id} Q{qid} approval asked: {ok} {msg}")
    except Exception as e:
        print(f"⚠️ quote_ai_send.after_draft {qid}:", e)


def approve_and_send(tenant_id: int, qid: int, approver: dict) -> tuple:
    """The approver pressed "Approve · AI Agent sends it now" (lines already saved).
    Records the approval, then your AI Agent sends it. (ok, message for the approver)."""
    import quote_quotes as qq
    import quote_approval as qa
    why = qq.last_check(tenant_id, qid)
    if why:
        return False, why
    q = qq.get(tenant_id, qid)
    if not q or q["status"] != "draft":
        return False, "Only a draft quotation can be approved and sent."
    req = qr.get(tenant_id, q["request_id"]) if q.get("request_id") else None
    if not req:
        return False, "The request for this quotation is gone."
    chk = qq.checks(tenant_id, q, req)
    if not qq.can_send(chk):
        return False, "Finish these first: " + "; ".join(t for lvl, t in chk if lvl == "bad")
    ch = channel_for(tenant_id, req)
    if not ch["via"]:
        return False, "Your AI Agent can't send it: " + ch["why"]
    qa.approve_now(tenant_id, q, req, approver)
    q = qq.get(tenant_id, qid)
    return _send(tenant_id, q, req, ch, approver)


def _send(tenant_id: int, q: dict, req: dict, ch: dict, approver: dict) -> tuple:
    import quote_quotes as qq
    import quote_design as qd
    import quote_online as qon
    import rfq_ai_send as ras
    lang = qq.detect_lang(" ".join(x for x in (req.get("buyer_words"), req.get("notes")) if x))
    link = qon.link_for_quotation(tenant_id, q, lang if lang in dict(qq.LANGS) else "en")
    doc = qq.to_doc(tenant_id, q, qd.get(tenant_id), req)
    biz = qd.profile(tenant_id)["name"]
    if ch["via"] == "whatsapp":
        msg = ras.chat_text(q, doc, biz, link, None, True) if link else qq.cover(lang, q, req, tenant_id)[1]
        ok, why = qq.send(tenant_id, q["id"], "whatsapp", ch["to"], "", msg[:1000], ACTOR, checked=True)
    elif ch["via"] == "email":
        c = qq.ai_cover(q, tenant_id, link)
        subj, body = (c["subject"], c["body"]) if c else qq.cover(lang, q, req, tenant_id, link)
        ok, why = qq.send(tenant_id, q["id"], "email", ch["to"], subj, body, ACTOR, checked=True)
    else:
        ok, why = qq.send(tenant_id, q["id"], "chat", ch["to"], "",
                          ras.chat_text(q, doc, biz, link, None, False) if link else qq.cover(lang, q, req, tenant_id)[1],
                          ACTOR, checked=True)
    if not ok:
        _event(req["id"], f"Your AI Agent couldn't send quotation {qq.full_number(q)}: {why}")
        return False, f"Approved, but your AI Agent couldn't send it: {why}"
    if ch["via"] == "email" and ch.get("chat"):
        try:     # the buyer is in the website chat too: the quotation there as well
            ras._post_chat(tenant_id, ch["chat"], ras.chat_text(q, doc, biz, link, ch["to"], False) if link
                           else f"I've sent quotation {qq.full_number(q)} to {ch['to']}.", label=biz)
        except Exception as e:
            print(f"⚠️ quote_ai_send web chat copy {q['id']}:", e)
    _mark_ai_sent(q["id"])
    _event(req["id"], f"Sent by your AI Agent to {ch['label']} after {approver.get('label') or 'a manager'} approved it")
    _tell_team(tenant_id, q, req, ch, approver)
    print(f"   [I2Q FLOW] tenant={tenant_id} {qq.full_number(q)} approved by {approver.get('label')} → sent ({ch['via']})")
    return True, f"Approved. Your AI Agent sent quotation {qq.full_number(q)} to {ch['label']}."


def _mark_ai_sent(qid: int):
    from db import get_db_connection
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("""UPDATE quotations SET data = data || '{"ai_sent": true}'::jsonb WHERE id=%s""", (qid,))
        conn.commit()
    finally:
        cur.close(); conn.close()


def _event(request_id: int, what: str):
    from db import get_db_connection
    import psycopg2.extras
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        qr._event(cur, request_id, what[:500], ACTOR["label"])
        conn.commit()
    finally:
        cur.close(); conn.close()


def _tell_team(tenant_id: int, q: dict, req: dict, ch: dict, approver: dict):
    """A short note that it went: an app alert to the people who were asked to approve."""
    try:
        import quote_quotes as qq
        import quote_approval as qa
        a = (q.get("data") or {}).get("approval") or {}
        keys = [x.get("key") for x in a.get("approvers") or [] if x.get("key")]
        if approver.get("key") and approver["key"] not in keys:
            keys.append(approver["key"])
        if keys:
            qa._push(tenant_id, keys, f"{qq.full_number(q)} sent by your AI Agent",
                     f"Approved by {approver.get('label') or 'a manager'} · sent to {ch['label']}.",
                     f"/quotations/q/{q['id']}", f"quote-approval-{q['id']}")
    except Exception as e:
        print(f"⚠️ quote_ai_send tell team {q.get('id')}:", e)


def catch_up(tenant_id: int, alert: bool = False) -> dict:
    """One-off (user 22 Dec 2026): requests still open from before the core flow go through
    it now: your AI Agent drafts any that have no draft, and every draft not yet asked is
    put up for approval. alert=False: no email/app alert per quotation (they show in the
    orange "waiting for your approval" count and the box on Requests to quote)."""
    import quote_quotes as qq
    from db import get_db_connection
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT id FROM quote_requests WHERE tenant_id=%s AND status='to_quote' ORDER BY id", (tenant_id,))
        ids = [r[0] for r in cur.fetchall()]
    finally:
        cur.close(); conn.close()
    out = {"drafted": 0, "asked": 0, "skipped": 0}
    for rid in ids:
        req = qr.get(tenant_id, rid)
        if not req:
            continue
        drafts = [x for x in qq.for_request(tenant_id, rid) if x.get("status") == "draft"]
        if not drafts:
            if req.get("rfq_missing"):
                out["skipped"] += 1          # made-to-order request still collecting details
                continue
            qid = _draft_quiet(tenant_id, rid, alert)
            if qid:
                out["drafted"] += 1
            continue
        q = qq.get(tenant_id, drafts[0]["id"])
        if ((q.get("data") or {}).get("approval") or {}).get("status") in ("asked", "approved"):
            continue
        after_draft(tenant_id, q["id"], req, alert=alert, force_rfq=True)    # old ones: the RFQ chat is over
        if ((qq.get(tenant_id, q["id"]).get("data") or {}).get("approval") or {}).get("status") == "asked":
            out["asked"] += 1
    return out


def _draft_quiet(tenant_id: int, request_id: int, alert: bool):
    """auto_draft, with the approval alert only when alert=True."""
    return qr.auto_draft(tenant_id, request_id, alert=alert)
