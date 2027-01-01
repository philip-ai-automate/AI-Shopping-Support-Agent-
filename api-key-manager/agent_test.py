"""agent_test.py — AI Agent > Test your AI Agent (28 Dec 2026, mock-up EwiDWcKeXm7UYtHP3fAfrP).

A business writes to its own AI Agent as a customer would, as if on WhatsApp, its website chat, Messenger or
email, and sees what the customer sees, up to the quotation. The same code answers, reads the photos and makes the
quotation as for a real customer, with one difference: nothing leaves this page. No lead, request, quotation number,
alert, reminder, email or message is made, and connected apps are not touched.

Sessions are playground-ab<tenant>-<wa|wb|ms|em>-<id>; photos are kept with channel "test".
"""
import json
import os
import re
from datetime import date, datetime

import psycopg2.extras
import requests

from db import get_db_connection

CHANNELS = {"wa": "WhatsApp", "wb": "Website chat", "ms": "Messenger", "em": "Email"}
_WORDS = {"wa": "WhatsApp", "wb": "your website chat", "ms": "Messenger", "em": "email"}
_AI_URL = os.getenv("AI_BACKEND_URL", "http://127.0.0.1:8000").rstrip("/")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
MAX_TEXT = 4000


def _db():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def ensure_tables():
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute("SET LOCAL lock_timeout = '3s'")
        cur.execute("""CREATE TABLE IF NOT EXISTS agent_test_quotes (
                           id          BIGSERIAL    PRIMARY KEY,
                           tenant_id   INTEGER      NOT NULL,
                           session_id  VARCHAR(120) NOT NULL,
                           read_upto   BIGINT       NOT NULL DEFAULT 0,
                           items       JSONB        NOT NULL DEFAULT '[]',
                           number      VARCHAR(60),
                           currency    VARCHAR(8),
                           req         JSONB,
                           data        JSONB,
                           approved_at TIMESTAMPTZ,
                           created_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW())""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_agent_test_quotes ON agent_test_quotes (tenant_id, session_id, id)")
        conn.commit()
    except Exception as e:
        conn.rollback(); print("⚠️  agent_test migration error:", e)
    finally:
        cur.close(); conn.close()


def session_id(tenant_id: int, ch: str, sid: str) -> str:
    return f"playground-ab{int(tenant_id)}-{ch}-{sid}"


# ── one message ──────────────────────────────────────────────────────────────

def _photos(tenant_id: int, ch: str, sess: str, files: list, text: str) -> tuple:
    """Photos of this message → (what the AI Agent is told, problem for the person testing)."""
    import photo_intake as PI
    if not PI.on_for(tenant_id):
        return None, "Your plan doesn't include photo enquiries, so your AI Agent can't read photos."
    import customer_files as CF
    eid, problems, over, refused = None, [], 0, None
    for name, data in files:
        r = PI.add_photo(tenant_id, "test", sess, name, data, customer_ref="Test", caption=text)
        if r.get("ok"):
            eid = r["enquiry_id"]
            over += 0 if r.get("kept") else 1
        elif r.get("refuse"):
            refused = name
        else:
            problems.append(f"{name}: {r.get('problem') or 'this file could not be sent'}")
    if not eid and refused:                 # your AI Agent answers politely, as it does for a customer
        return {"note": CF.refuse_note(refused), "cards": [], "text_only": False}, " ".join(problems)
    if not eid:
        return None, " ".join(problems) or "This photo couldn't be sent. Use a JPG, PNG or iPhone photo."
    if ch == "em":                      # an email brings all its photos at once
        enq = PI.close(eid)
        d = {"note": PI.ai_note(enq, "email"), **PI.extras(eid)} if enq else None
    else:                               # as in a chat: "have you sent them all?"
        d = PI.decide_photo(eid, _WORDS[ch], always_reply=True)
    return d, " ".join(problems)


def _plain(t: str) -> str:
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", t or "")
    t = re.sub(r"(?m)^#{1,6}\s*", "", t)
    return re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 (\2)", t).strip()


def ask(tenant_id: int, ch: str, sid: str, text: str, files: list, subject: str = "") -> dict:
    """The customer's message → what your AI Agent answers. {"ok": False, "error"} when it can't."""
    import email_channel as EC
    import photo_intake as PI
    sess, text = session_id(tenant_id, ch, sid), (text or "").strip()[:MAX_TEXT]
    d, problem = (None, "")
    if files:
        d, problem = _photos(tenant_id, ch, sess, files, text)
        if d is None and not text:
            return {"ok": False, "error": problem}
    elif text and PI.on_for(tenant_id):  # an answer about photos sent before?
        a = (PI.fit_answer(tenant_id, "test", sess, text) if ch == "em"
             else PI.answer(tenant_id, "test", sess, text, _WORDS[ch]))
        d = a if a.get("awaiting") else None
    msg = text or "(The customer sent photos or a file, with no words.)"
    payload = {"api_key": EC._api_key(tenant_id), "session_id": sess, "message": msg}
    note = (d or {}).get("note") or ""
    if ch == "em":
        subject = (subject or "").strip()[:150]
        payload.update(channel="email", message=(f"Subject: {subject}\n\n" if subject else "") + msg)
        note = EC._email_addon(EC._business_name(tenant_id), "", subject) + ("\n\n" + note if note else "")
    elif ch in ("wa", "ms"):
        payload["channel"] = "whatsapp" if ch == "wa" else "messenger"
    if note:
        payload["system_addon"] = note
    if d:
        payload.update(photo_cards=d.get("cards") or None, photo_text_only=bool(d.get("text_only")),
                       photo_unmatched=d.get("unmatched") or None, photo_confirmed=d.get("confirmed") or None)
    try:
        r = requests.post(f"{_AI_URL}/chat", json=payload, timeout=150,
                          headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")})
        if r.status_code == 401 and "credits" in r.text:       # auth.py: no AI credits left on this account
            return {"ok": False, "error": "Your AI credits are used up, so your AI Agent can't answer customers or this test."}
        out = r.json() if r.ok else {}
    except Exception as e:
        print("⚠️ agent_test ask:", str(e)[:200])
        out = {}
    if out.get("quota_exceeded"):
        return {"ok": False, "error": "Your AI Agent has used all its replies, so it can't answer the test."}
    reply, held = (out.get("reply") or "").strip(), bool(out.get("guardrail_held"))
    if not reply and not held:
        return {"ok": False, "error": "Your AI Agent didn't answer. Please try again in a moment."}
    prods = [{"name": p.get("name") or "", "price": p.get("price") or "", "image": p.get("image_url") or "",
              "url": p.get("url") or ""} for p in (out.get("product_recommendations") or [])[:10] if p.get("name")]
    if ch in ("ms", "em"):              # these show plain text only
        reply = _plain(reply)
        if ch == "ms":
            for p in prods[:5]:
                if p["name"] not in reply:
                    reply += f"\n• {p['name']}" + (f" — {p['url']}" if p["url"] else "")
        prods = []
    src = out.get("sources") if isinstance(out.get("sources"), dict) else {}
    return {"ok": True, "reply": "" if (held and ch == "em") else reply, "held": held,
            "handed_over": bool(out.get("handoff_triggered")) or held, "products": prods, "photo_problem": problem,
            "sources": src.get("items") or [], "not_found": bool(src.get("not_found")),
            "rfq": out.get("rfq") if isinstance(out.get("rfq"), list) else []}


# ── the quotation ────────────────────────────────────────────────────────────

def _latest(cur, tenant_id: int, sess: str):
    cur.execute("SELECT * FROM agent_test_quotes WHERE tenant_id=%s AND session_id=%s ORDER BY id DESC LIMIT 1", (tenant_id, sess))
    return cur.fetchone()


def get(tenant_id: int, qid: int):
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM agent_test_quotes WHERE id=%s AND tenant_id=%s AND data IS NOT NULL", (int(qid), int(tenant_id)))
        return cur.fetchone()
    finally:
        cur.close(); conn.close()


def _photo_lines(tenant_id: int, sess: str) -> tuple:
    """(request lines from the settled photos, still asking the customer?)"""
    import photo_intake as PI
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, status, waiting, fit, fit_status FROM photo_enquiries
                        WHERE tenant_id=%s AND channel='test' AND conv_key=%s ORDER BY id""", (tenant_id, sess))
        rows = cur.fetchall()
    finally:
        cur.close(); conn.close()
    lines, asking = [], False
    for e in rows:
        if e["status"] == "open" or e["fit_status"] == "asking":
            asking = True
        elif e["fit_status"] == "done" and e["fit"]:
            lines += PI._fit_call(tenant_id, "lines", fit=e["fit"], timeout=30).get("lines") or []
    return lines, asking


def _text_items(tenant_id: int, ch: str, sess: str, msgs: list) -> dict:
    """What the customer asked for in words, read as in a real chat."""
    import lead_qualify as LQ
    s = LQ.reader_settings(tenant_id)
    if not s:
        return {}
    buyer = "\n".join(m["content"] for m in msgs if m["role"] == "user")
    if ch == "em" and sum(m["role"] == "user" for m in msgs) == 1:
        r = LQ.read(tenant_id, "email", buyer, s)
    else:
        r = LQ.read(tenant_id, "chat", "\n".join(("BUYER: " if m["role"] == "user" else "AGENT: ")
                                                 + re.sub(r"\s+", " ", m["content"])[:800] for m in msgs), s)
    LQ.follow_ai_agent(tenant_id, r, buyer, sess, next((m["created_at"] for m in msgs if m["role"] == "user"), None))
    return r


def _plain_json(v):
    from decimal import Decimal
    return float(v) if isinstance(v, Decimal) else v.isoformat() if isinstance(v, (date, datetime)) else str(v)


def _key(ln: dict):
    return ln.get("product_id") or (ln.get("name") or "").strip().lower()


def quote(tenant_id: int, ch: str, sid: str) -> dict:
    """After a reply: is there a quotation now? {"state": "none"|"asking"|"details"|"request"|"quote", ...}"""
    import data_crypto
    import quote_quotes as qq
    import quote_requests as qr
    sess = session_id(tenant_id, ch, sid)
    if not qr.allowed(tenant_id):
        return {"state": "off"}
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, role, content, created_at FROM (SELECT * FROM chat_messages WHERE tenant_id=%s AND session_id=%s
                         ORDER BY id DESC LIMIT 40) x ORDER BY id""", (tenant_id, sess))
        msgs = [dict(m, content=(data_crypto.dec(m["content"]) or "").strip()) for m in cur.fetchall()]
        old = _latest(cur, tenant_id, sess)
        conn.commit()
    finally:
        cur.close(); conn.close()
    last = max([m["id"] for m in msgs if m["role"] == "user"] or [0])
    if not last:
        return {"state": "none"}
    if old and old["read_upto"] >= last:
        return _card(tenant_id, ch, old, msgs)
    photo, asking = _photo_lines(tenant_id, sess)
    if asking:
        return {"state": "asking"}      # the questions about the photos come first
    r = _text_items(tenant_id, ch, sess, [m for m in msgs if m["content"]])
    products = qr.products_for(tenant_id)
    lines = qr.photo_rows(photo, products) if photo else []
    if products and r.get("intent") in qr.QUOTE_INTENTS and r.get("items"):
        off = qr.unavailable_products(tenant_id)
        items = [it for it in r["items"] if not (off and qr.is_unavailable(it.get("product"), products, off))]
        have = {_key(ln) for ln in lines}
        # rfq_agent pairs lines with items one to one, so the check comes before anything is left out
        said = qr.lines_from_items(items, products)
        import rfq_agent
        if rfq_agent.allowed(tenant_id):
            rfq_agent.apply_to_lines(tenant_id, said, items)
        lines += [ln for ln in said if _key(ln) not in have]
    if not lines and old and old["items"]:
        lines = old["items"]            # "thanks" and the like change nothing
    lines = json.loads(json.dumps(lines[:qr.MAX_LINES], default=_plain_json))
    buyer = " ".join(m["content"] for m in msgs if m["role"] == "user")
    mail = _EMAIL.findall(buyer)
    req = {"id": None, "lead_id": None, "ref_no": None, "lines": lines, "buyer_company": "", "buyer_name": "Test customer",
           "buyer_email": mail[-1].rstrip(".") if mail else "", "buyer_phone": "", "notes": "", "buyer_words": buyer[:3000],
           "deliver_to": r.get("deliver_to") or r.get("delivery_country") or ((old or {}).get("req") or {}).get("deliver_to") or "",
           "needed_by": None, "assigned_key": None, "assigned_to": None}
    data = number = code = None
    missing = [x for ln in lines for x in ln.get("mto_missing") or []]
    same = old and old["items"] == lines and old["data"]
    if same:
        data, number, code = old["data"], old["number"], old["currency"]
    elif lines and not missing and qq.is_on(tenant_id):
        data, number, code = _draft(tenant_id, req)
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO agent_test_quotes (tenant_id, session_id, read_upto, items, number, currency, req, data, approved_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
                    (tenant_id, sess, last, psycopg2.extras.Json(lines), number, code, psycopg2.extras.Json(req),
                     psycopg2.extras.Json(data) if data else None, old["approved_at"] if same else None))
        row = cur.fetchone(); conn.commit()
    finally:
        cur.close(); conn.close()
    return _card(tenant_id, ch, row, msgs)


def _draft(tenant_id: int, req: dict) -> tuple:
    """The quotation your AI Agent drafts: the same code as for a real request, nothing saved, no number used."""
    import quote_ai_draft as QAD
    import quote_design as qd
    import quote_quotes as qq
    import selling_currency
    s = qd.get(tenant_id)
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, first_name, last_name FROM customers WHERE tenant_id=%s ORDER BY id LIMIT 1""", (tenant_id,))
        o = cur.fetchone()
        r = dict(req, assigned_key=f"owner:{o['id']}" if o else None)
        data = qq.first_data(cur, tenant_id, r, s, {"key": "ai", "label": qd.profile(tenant_id)["name"]})
        conn.commit()
    finally:
        cur.close(); conn.close()
    try:
        code = selling_currency.tenant_currency(tenant_id)
    except Exception:
        code = None
    if hasattr(qq, "settle_tax"):              # VAT rates from a sheet
        qq.settle_tax(data)
    number = qd.number_text(s, int(s["next_number"]), date.today().year)
    if QAD.enabled(tenant_id):
        q = {"id": None, "data": data, "number": number, "version": 1, "status": "draft", "currency": code}
        data = QAD.fill(tenant_id, q, req)[0]
    return json.loads(json.dumps(data, default=_plain_json)), number, code


def as_quotation(row: dict) -> dict:
    return {"id": None, "request_id": None, "number": row["number"], "version": 1, "status": "draft", "data": row["data"],
            "currency": row["currency"], "created_at": row["created_at"]}


def _doc(tenant_id: int, row: dict) -> dict:
    import quote_quotes as qq
    q = as_quotation(row)
    return qq.to_doc(tenant_id, q, qq._design(tenant_id, q), row["req"])


def _route(ch: str, req: dict) -> str:
    """Why the quotation can't reach this customer yet, or ''."""
    if ch == "ms" and not req.get("buyer_email"):
        return "From Messenger, the quotation goes by email, and this customer hasn't given an email address yet. Send one in the chat."
    return ""


def _card(tenant_id: int, ch: str, row: dict, msgs: list) -> dict:
    """What the page shows beside the chat."""
    import quote_quotes as qq
    import quote_requests as qr
    lines = row["items"] or []
    if not lines:
        return {"state": "none"}
    missing = [f"{x} ({ln['name']})" for ln in lines for x in ln.get("mto_missing") or []]
    if missing:
        return {"state": "details", "missing": missing}
    if not row["data"]:
        return {"state": "request", "lines": [{"name": ln["name"], "qty": f"{ln.get('qty') or 0:g}"} for ln in lines]}
    q, req, cur_code = as_quotation(row), dict(row["req"]), row["currency"]
    mail = [m for t in msgs if t["role"] == "user" for m in _EMAIL.findall(t["content"])]
    if mail and not req.get("buyer_email"):
        req["buyer_email"] = mail[-1].rstrip(".")
    doc = _doc(tenant_id, row)
    bad = [t for lvl, t in qq.checks(tenant_id, q, req) if lvl == "bad"]
    why = _route(ch, req)
    app = {"hubspot": "HubSpot", "xero": "Xero"}.get(qr.settings(tenant_id).get("draft_in") or "")
    return {"state": "quote", "id": row["id"], "number": doc["number"], "approved": bool(row["approved_at"]),
            "lines": [{"name": ln["name"], "qty": f"{ln.get('qty') or 0:g}",
                       "price": qr.unit_money(ln["price"], cur_code) if d.get("price") not in (None, "") else "No price"}
                      for ln, d in zip(doc["lines"], row["data"]["lines"])],
            "subtotal": qr.money(doc["subtotal"], cur_code), "total": qr.money(doc["total"], cur_code),
            "taxes": [{"label": x["label"] or "VAT", "amount": qr.money(x["amount"], cur_code)} for x in
                      doc.get("taxes") or [{"label": doc["tax"].get("label"), "amount": doc["tax_amount"]}]],
            "charges": [{"name": c["name"], "amount": qr.money(float(c.get("qty") or 1) * float(c.get("price") or 0), cur_code)}
                        for c in doc["charges"]],
            "bad": bad + ([why] if why else []), "app": app}


def approve(tenant_id: int, ch: str, sid: str, qid: int, base_url: str) -> dict:
    """Approve in the test → what the customer would get on this channel. Nothing is sent."""
    import quote_design as qd
    import quote_quotes as qq
    import rfq_ai_send as RAS
    row = get(tenant_id, qid)
    if not row or row["session_id"] != session_id(tenant_id, ch, sid):
        return {"ok": False, "error": "This test quotation is gone. Start the test again."}
    q, req = as_quotation(row), row["req"]
    bad = [t for lvl, t in qq.checks(tenant_id, q, req) if lvl == "bad"]
    if _route(ch, req):
        bad.append(_route(ch, req))
    if bad:
        return {"ok": False, "error": "Finish these first: " + "; ".join(bad)}
    conn, cur = _db()
    try:
        cur.execute("UPDATE agent_test_quotes SET approved_at=COALESCE(approved_at, NOW()) WHERE id=%s", (row["id"],))
        conn.commit()
    finally:
        cur.close(); conn.close()
    link, doc, biz = f"{base_url}/ai-agent/test/quotation/{row['id']}", _doc(tenant_id, row), qd.profile(tenant_id)["name"]
    out = {"ok": True, "chat": "", "email": None, "link": link, "pdf": qq.pdf_name(tenant_id, q), "id": row["id"]}
    if ch == "wa":
        out["chat"] = RAS.chat_text(q, doc, biz, link, None, True)
    elif ch == "wb":
        out["chat"] = RAS.chat_text(q, doc, biz, link, req.get("buyer_email") or None, False)
    if ch in ("ms", "em") or (ch == "wb" and req.get("buyer_email")):
        lang = qq.detect_lang(req.get("buyer_words") or "")
        c = qq.ai_cover(q, tenant_id, link)
        subj, body = (c["subject"], c["body"]) if c else qq.cover(lang, q, req, tenant_id, link)
        out["email"] = {"subject": subj, "body": body, "to": req.get("buyer_email") or "Test customer",
                        "from": (q["data"].get("prepared_by") or {}).get("name") or biz}
    return out


_STAMP = ('<div aria-label="Test" style="position:fixed;left:50%;top:46%;transform:translate(-50%,-50%) rotate(-8deg);'
          'border:5px solid #C2410C;color:#C2410C;border-radius:12px;font:800 54px/1.1 Arial,sans-serif;padding:4px 30px;'
          'opacity:.45;pointer-events:none;z-index:99">TEST</div>')


def html(tenant_id: int, row: dict, screen: bool = True) -> str:
    import quote_quotes as qq
    page = qq.render(tenant_id, as_quotation(row), screen=screen, req=row["req"])
    i = page.rfind("</body>")
    return page[:i] + _STAMP + page[i:] if i >= 0 else page + _STAMP


def pdf(tenant_id: int, row: dict) -> bytes:
    import quote_design as qd
    return qd.render_pdf(html(tenant_id, row, False), qd.get(tenant_id).get("footer") or qd.profile(tenant_id)["name"],
                         row["number"] + " (test)")
