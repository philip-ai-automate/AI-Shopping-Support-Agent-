"""
quote_unavailable.py: a product on a waiting quotation is no longer available (25 Dec 2026, step 2 item 7).

For every place products come from. This file only READS what the connected app's own sync (or the shop,
or My Products & Services) saved; it changes no product.
  1. The quotation can't be approved or sent (quote_quotes.checks).
  2. Your AI Agent tells the customer by itself and offers the closest match, or asks whether they want
     the quotation without it.
  3. The customer's answer changes the request and the draft quotation; staff approve as usual.
  4. A chat staff have taken over, a customer who can't be reached, an unclear answer, a product that may
     only have been renamed: staff are told, nothing is sent.
The code decides what, when, to whom, the match and its price, and checks every message before it goes.
The AI only words the message and says which of the code's matches are the same kind of product.
"""
import difflib
import hashlib
import json
import re
import threading
import time
from datetime import timedelta

import psycopg2.extras

import data_crypto
import quote_requests as qr
from db import get_db_connection

APPS = ("xero:", "hubspot:", "bc:", "xl:", "gs:")
GONE_WORDS = {"hubspot:": "was deleted in HubSpot", "xero:": "is no longer available in Xero",
              "bc:": "is no longer available in Business Central", "xl:": "is no longer on your Excel sheet",
              "gs:": "is no longer on your Google sheet", "own": "was removed from My Products & Services",
              "off": "is switched off for your AI Agent", "shop": "is no longer on your website"}
# How long a product must be gone before the customer is told (the quotation is blocked at once): a sheet
# row that is being moved and a shop that sends its products again are back by then.
WAIT = {"xl:": timedelta(minutes=6), "gs:": timedelta(minutes=6), "shop": timedelta(minutes=15)}
MAX_TRIES = 10
CHOICES = 5
OPEN_OFFER = ("told", "back")
CODE_NAME = re.compile(r"code|sku|\bref|part|article|item\s*(no|num|#)|model", re.I)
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
        cur.execute("SELECT pg_advisory_xact_lock(80301063)")
        cur.execute("""CREATE TABLE IF NOT EXISTS quote_unavailable (
            id BIGSERIAL PRIMARY KEY, tenant_id INTEGER NOT NULL, request_id BIGINT NOT NULL, lead_id INTEGER,
            product_id TEXT NOT NULL, name TEXT NOT NULL, source TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'new', match_id TEXT, match_name TEXT, match_price TEXT,
            why TEXT, answer TEXT, words_enc TEXT, channel TEXT, tries INTEGER NOT NULL DEFAULT 0,
            seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), told_at TIMESTAMPTZ, answered_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), UNIQUE (tenant_id, request_id, product_id))""")
        # Businesses already looked at once: what was gone before that is for staff, no message.
        cur.execute("""CREATE TABLE IF NOT EXISTS quote_unavailable_since (
            tenant_id INTEGER PRIMARY KEY, at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        conn.commit()
        _ready = True
    finally:
        cur.close(); conn.close()


# ── which products are gone ─────────────────────────────────────────────────

def gone(tenant_id: int, lines: list) -> list:
    """[{"pid", "name", "source", "words"}] of these lines' products that are no longer available. Not a
    product: one from an app that was disconnected, or that isn't where the products come from now."""
    import hubspot_link as _H
    ids = list(dict.fromkeys(str(x["product_id"]) for x in lines or [] if x.get("product_id")))
    if not ids:
        return []
    names = {str(x["product_id"]): x.get("name") or "" for x in reversed(lines) if x.get("product_id")}
    conn, cur = _db()
    try:
        ext = _H.product_prefix(cur, tenant_id)
        cur.execute("""SELECT id::text AS id, name, is_active, COALESCE(source_ref,'') AS ref,
                              COALESCE(attributes,'') LIKE '%%"inactive": true%%' AS off
                         FROM products WHERE tenant_id=%s AND id::text = ANY(%s)""", (tenant_id, ids))
        have = {x["id"]: x for x in cur.fetchall()}
        docs = {}
        web = [i for i in ids if i not in have]
        if web and not ext:
            cur.execute("SELECT id, title, type FROM documents WHERE tenant_id=%s AND id = ANY(%s)", (tenant_id, web))
            docs = {x["id"]: x for x in cur.fetchall()}
            # WooCommerce options sent as products of their own: there while an option that was asked for is
            cur.execute("""SELECT id, option_of->>'id' AS of, option_of->>'name' AS title, type FROM documents
                            WHERE tenant_id=%s AND option_of->>'id' = ANY(%s) AND type IN ('product','product_off')""", (tenant_id, web))
            parts = {}
            for x in cur.fetchall():
                parts.setdefault(x["of"], []).append(x)
            for of, xs in parts.items():
                vids = {f"product-{x['variant_id']}" if x.get("variant_id") else None for x in lines if str(x.get("product_id")) == of}
                mine = xs if None in vids else [x for x in xs if x["id"] in vids]
                docs.pop(of, None)
                if mine:
                    docs[of] = {"id": of, "title": names[of] if None not in vids else xs[0]["title"],
                                "type": "product" if any(x["type"] == "product" for x in mine) else "product_off"}
            cur.execute("""SELECT split_part(id, '-', 1) AS k FROM documents WHERE tenant_id=%s AND type='product'
                              AND id NOT LIKE 'man-%%' AND id NOT LIKE 'xls-%%' GROUP BY 1""", (tenant_id,))
            alive = {x["k"] for x in cur.fetchall()}
        conn.commit()
    finally:
        cur.close(); conn.close()
    out = []
    for i in ids:
        p, src = have.get(i), None
        if p:
            mine = next((a for a in APPS if p["ref"].startswith(a)), None)
            if p["is_active"] or mine != ext:
                continue
            src = mine or "own"
        elif not ext and "-" in i and not i.startswith(("man-", "xls-")) and not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f-]{27}", i):
            d = docs.get(i)
            if d and d["type"] == "product_off":
                src = "off"
            elif not d and i.split("-")[0] in alive:      # nothing left at all = the shop was disconnected or is syncing
                src = "shop"
        if src:
            words = {"hubspot:": "is now Inactive in HubSpot", "xl:": "is discontinued or inactive in your Excel sheet",
                     "gs:": "is discontinued or inactive in your Google Sheet"}.get(src if p and p["off"] else "") or GONE_WORDS[src]
            nm = (p or docs.get(i) or {}).get("name") or (docs.get(i) or {}).get("title") or names[i]
            out.append({"pid": i, "name": nm, "source": src, "words": words})
    import customer_apps
    if not customer_apps.all_apps():             # released for HubSpot first (26 Dec 2026)
        out = [x for x in out if x["source"] in ("xl:", "gs:") or x["source"].rstrip(":") in customer_apps.APPS]     # Excel and Google Sheets: 27 Dec 2026
    return sorted(out, key=lambda x: x["name"].lower())


def _rows(cur, tenant_id: int, request_id: int) -> dict:
    cur.execute("SELECT * FROM quote_unavailable WHERE tenant_id=%s AND request_id=%s", (tenant_id, request_id))
    return {x["product_id"]: x for x in cur.fetchall()}


def _set(tenant_id: int, row_id: int, **kv):
    conn, cur = _db()
    try:
        cur.execute(f"UPDATE quote_unavailable SET {', '.join(k + '=%s' for k in kv)}, updated_at=NOW() WHERE id=%s AND tenant_id=%s",
                    list(kv.values()) + [row_id, tenant_id])
        conn.commit()
    finally:
        cur.close(); conn.close()


def messages(tenant_id: int, q: dict) -> list:
    """What the quotation page says about each product that is no longer available."""
    if q.get("status") != "draft":
        return []
    off = gone(tenant_id, (q.get("data") or {}).get("lines"))
    if not off:
        return []
    ensure_tables()
    conn, cur = _db()
    try:
        rows = _rows(cur, tenant_id, q["request_id"])
        conn.commit()
    finally:
        cur.close(); conn.close()
    out = []
    for g in off:
        r = rows.get(g["pid"]) or {}
        st, text = r.get("status") or "new", f"{g['name']} {g['words']}. "
        if st in ("new", "sending"):
            text += "Your AI Agent is about to tell the customer."
        elif st in OPEN_OFFER:
            text += ("Your AI Agent has told the customer and offered a close match: "
                     f"{r['match_name']} at {r['match_price']}. The quotation follows their answer." if r.get("match_name") else
                     "Your AI Agent has told the customer and asked if they want the quotation without it.")
        elif st == "renamed":
            text = f"{g['name']} {g['words']}. This product may have been renamed. Please check. The customer hasn't been told anything."
        elif st == "unclear":
            text += ("The customer answered, but it isn't clear what they want"
                     + (f": \u201c{data_crypto.dec(r['words_enc'])}\u201d" if r.get("words_enc") else "") + ". Please speak to them.")
        else:
            text += (r.get("why") or "Please tell the customer and change the quotation.")
        out.append(text)
    return out


# ── the closest match and its price ─────────────────────────────────────────

def _details(cur, tenant_id: int, pids: list) -> dict:
    keys = [k for i in pids for k in ("p:" + str(i), "d:" + str(i))]
    cur.execute("""SELECT product_key, name, value FROM product_fit_details WHERE tenant_id=%s AND product_key = ANY(%s)
                    ORDER BY position""", (tenant_id, keys))
    out = {}
    for r in cur.fetchall():
        out.setdefault(r["product_key"][2:], {})[r["name"].strip().lower()] = (r["value"] or "").strip()
    return out


def _flat(v) -> str:
    return re.sub(r"\W+", " ", str(v or "").lower()).strip()


def choices(tenant_id: int, name: str, pid: str, qty, currency: str, skip: set, products: dict) -> list:
    """The closest available products with a price, best first. A size or any other number that differs
    (in the name, or in a fit detail both have) means it isn't a match."""
    scored = []
    for p in products.values():
        if str(p["id"]) in skip or (p.get("currency") and currency and p["currency"].upper() != currency.upper()):
            continue
        sc = qr._closeness(name, p)
        if sc >= 0.5 and _price_words(p, qty, currency):
            scored.append((sc, p))
    scored.sort(key=lambda x: (-x[0], x[1]["name"].lower()))
    scored = scored[:30]
    if not scored:
        return []
    conn, cur = _db()
    try:
        det = _details(cur, tenant_id, [pid] + [p["id"] for _, p in scored])
        conn.commit()
    finally:
        cur.close(); conn.close()
    mine = {k: v for k, v in det.get(str(pid), {}).items() if re.search(r"\d", v) and not CODE_NAME.search(k)}
    ok = []
    for _, p in scored:
        d = det.get(str(p["id"]), {})
        if not any(k in d and _flat(d[k]) != _flat(v) for k, v in mine.items()):
            ok.append(dict(p, details={k: v for k, v in d.items() if not CODE_NAME.search(k)}))
    return ok[:CHOICES]


def _price_words(p: dict, qty, currency: str) -> str:
    """"£0.09 each", or "£60.00 for 600" when the price isn't one price for each."""
    v = qr.list_price(p, qty)
    if v is not None:
        return f"{qr.unit_money(v, currency)} each"
    a = qr.tier_amount(p, qty).get("amount")
    return f"{qr.money(a, currency)} for {qty:g}" if a is not None and qty else ""


def _same_kind(name: str, details: dict, options: list) -> list:
    """The options that are the same kind of product, for the same use, in the code's order."""
    import stage_followups as SF
    words = lambda n, d: n + (" (" + "; ".join(f"{k}: {v}" for k, v in list(d.items())[:12]) + ")" if d else "")   # noqa: E731
    r = SF._ask("A customer asked for a product that is no longer available: " + words(name, details) + ".\n"
                "Which of these could honestly be offered to them as a close match: the same kind of product, for the same use, in "
                "the same size? A washer is never a match for a nut. Another finish, brand or variant of the same thing is a "
                "match. When unsure, leave it out.\n"
                + "\n".join(f"{i}. {words(p['name'], p.get('details') or {})}" for i, p in enumerate(options, 1))
                + '\nAnswer only JSON: {"matches": [numbers]}')
    good = {int(x) for x in r.get("matches") or [] if str(x).isdigit()}
    return [p for i, p in enumerate(options, 1) if i in good]


def _renamed(tenant_id: int, row: dict, products: dict) -> bool:
    """A sheet or list knows a product by its name. A new product with the same code or almost the same
    name means it was probably only renamed."""
    if row["source"] not in ("xl:", "gs:", "own"):
        return False
    conn, cur = _db()
    try:
        cur.execute("""SELECT id::text AS id, name FROM products WHERE tenant_id=%s AND is_active AND id::text = ANY(%s)
                          AND created_at >= %s - INTERVAL '30 minutes'""", (tenant_id, [str(i) for i in products], row["seen_at"]))
        new = cur.fetchall()
        det = _details(cur, tenant_id, [row["product_id"]] + [x["id"] for x in new]) if new else {}
        conn.commit()
    finally:
        cur.close(); conn.close()
    codes = {_flat(v) for k, v in det.get(row["product_id"], {}).items() if v and CODE_NAME.search(k)}
    for x in new:
        if codes & {_flat(v) for k, v in det.get(x["id"], {}).items() if v and CODE_NAME.search(k)}:
            return True
        if difflib.SequenceMatcher(None, _flat(row["name"]), _flat(x["name"])).ratio() >= 0.85 or qr._closeness(row["name"], x) >= 0.75:
            return True
    return False


# ── reaching the customer ───────────────────────────────────────────────────

def taken_over(cur, tenant_id: int, lead: dict, sessions: list, phone: str) -> bool:
    """Staff took this customer's chat over: your AI Agent stays quiet (not after its own hand-over, 29 Dec 2026)."""
    cur.execute("SELECT 1 FROM wa_handoff_state WHERE tenant_id=%s AND resolved_at IS NULL AND takeover IS TRUE AND (session_id = ANY(%s) OR (%s <> '' AND customer_phone=%s))",
                (tenant_id, sessions, phone or "", phone or ""))
    if cur.fetchone():
        return True
    for table, col, vals in (("web_chat_takeover", "session_id", [s[:64] for s in sessions]),
                             ("fb_chat_handover", "chat_key", [s for s in sessions if s.startswith("fb-")]
                              + ["fb:" + s[3:].replace("-", ":", 1) for s in sessions if s.startswith("fb-")])):
        cur.execute("SELECT to_regclass(%s) AS t", (table,))
        if vals and cur.fetchone()["t"]:
            cur.execute(f"SELECT 1 FROM {table} WHERE tenant_id=%s AND {col} = ANY(%s)"
                        + (" AND reason='staff'" if table == "fb_chat_handover" else ""), (tenant_id, vals))
            if cur.fetchone():
                return True
    cur.execute("""SELECT ai_stopped AS quiet FROM email_threads WHERE tenant_id=%s AND lead_id=%s
                    ORDER BY last_at DESC LIMIT 1""", (tenant_id, lead["id"]))
    r = cur.fetchone()
    return bool(r and r["quiet"])


def _customer(cur, tenant_id: int, req: dict):
    """(lead, situation, sessions) or (None, None, [])."""
    import sfu_engine as SE
    cur.execute(f"SELECT {SE._LEAD_COLS} FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s", (req.get("lead_id"), tenant_id))
    lead = cur.fetchone()
    if not lead:
        return None, None, []
    lead = dict(lead, email=lead.get("email") or req.get("buyer_email"))
    cur.execute("SELECT substr(source_key, 6) AS s FROM lead_qual_sources WHERE tenant_id=%s AND lead_id=%s AND source_key LIKE 'chat:%%'",
                (tenant_id, lead["id"]))
    sessions = [x["s"] for x in cur.fetchall()]
    cur.execute("SELECT source_key FROM quote_requests WHERE id=%s", (req["id"],))
    sk = (cur.fetchone() or {}).get("source_key") or ""
    if sk.startswith("chat:") and sk[5:] not in sessions:
        sessions.append(sk[5:])
    return lead, SE.situation(cur, tenant_id, lead), sessions


def channels(cur, tenant_id: int, lead: dict, sit: dict) -> list:
    """Where to write, best first: the channel the customer used last. WhatsApp and Messenger only within
    24 hours of their last message; email any time."""
    import auto_followups as _af
    import sfu_engine as SE
    import sfu_send as SS
    t, out = SE.now(), []
    email = bool(lead.get("email")) and SE._email_ok(cur, tenant_id, lead)
    for ch, at in sorted(sit["last_in_by"].items(), key=lambda kv: kv[1], reverse=True):
        if ch == "whatsapp" and sit["phone"] and not _af.opted_out(cur, tenant_id, sit["phone"]) and _af.window_open(cur, tenant_id, sit["phone"]):
            out.append("whatsapp")
        elif ch == "messenger" and t - at < timedelta(hours=23, minutes=55) and SS.messenger_chat(cur, tenant_id, lead["id"]):
            out.append("messenger")
        elif email and "email" not in out:       # an email, or a website chat they have left, or a closed window
            out.append("email")
    if email and "email" not in out:
        out.append("email")
    return out


INSTRUCTION = """You are the AI Agent for {biz}. Write one short {ch} to a customer about the quotation they are waiting for.
Tell them, in this order:
{facts}
Rules:
- Say only what is above. No reason why, no apology longer than a few words, no stock, delivery, discount, date or other product, and no promise.
- Copy every product name and price exactly as written above, also when you write in another language.
- Address the customer by first name{name}. End with one clear question: {ask}.
- Friendly and plain, under 70 words. Never mention that you are an AI, staff, approval, an app or a list.
- {lang}
- {sign}
{convo}{fix}Answer only JSON: {{"subject": "...", "body": "..."}}"""


def write(tenant_id: int, lead: dict, sit: dict, channel: str, items: list) -> dict:
    """{"subject", "body"} checked by the code, or {} when the AI didn't get it right in three tries.
    items: [{"name", "match", "price"}] (match None = nothing close)."""
    import sfu_engine as SE
    import stage_followups as SF
    biz = SE.business(tenant_id)
    first = (lead.get("contact_person") or "").split(" ")[0]
    sender = SE._sender(lead)
    facts = "\n".join(
        f"- The {x['name']} on their quotation is no longer available. "
        + (f"The closest match we have is the {x['match']} at {x['price']}. They can have that instead, or have the {x['name']} left out."
           if x["match"] else "We have no close match. They can have the quotation without it.") for x in items)
    m, n = any(x["match"] for x in items), any(not x["match"] for x in items)
    ask = ("whether they would like the closest match instead or have it left out" if m and not n else
           "whether they would like the quotation without it" if n and not m else
           "for each product, whether they would like the closest match where there is one, or have it left out")
    last = [f"{'Customer' if x['by'] == 'customer' else 'Us'}: {(x['text'] or '')[:300]}" for x in sit["convo"][-6:] if x["text"]]
    fix = ""
    for _ in range(3):
        r = SF._ask(INSTRUCTION.format(
            biz=biz.get("name") or "the business", ch="email" if channel == "email" else "chat message", facts=facts,
            name=f" ({first})" if first else " only if you know it (you don't: greet them without a name)", ask=ask,
            lang=f"Write it in {biz['language']}." if biz.get("language") else "Write in the language the customer wrote in (English if you can't tell).",
            sign=(("Give a short subject line. Sign off with " + (f"{sender} and {biz.get('name')} on their own lines." if sender else f"{biz.get('name')} only."))
                  if channel == "email" else "No subject and no sign-off."),
            convo=("The conversation so far, only for its language and tone:\n" + "\n".join(last) + "\n") if last else "", fix=fix))
        body, subject = str(r.get("body") or "").strip(), str(r.get("subject") or "").strip()[:150] if channel == "email" else ""
        wrong = problems(body, subject, items, [first, sender, biz.get("name") or ""], channel)
        if not wrong:
            return {"subject": subject, "body": body}
        fix = "Your last draft was refused: " + "; ".join(wrong) + ". Fix that.\n"
        print(f"   [UNAVAILABLE] tenant={tenant_id} message refused:", wrong)
    return {}


def problems(body: str, subject: str, items: list, names: list, channel: str) -> list:
    """What is wrong with a message before it goes: every product and price must be there, exactly, and no
    other number or price."""
    one = lambda v: re.sub(r"\s+", " ", str(v or "")).lower()   # noqa: E731
    low, out = one(body), []
    if not body or len(body) > 1500 or "?" not in body and "？" not in body and "؟" not in body:
        out.append("it must be a short message with a question")
    for x in items:
        for v in (x["name"], x["match"]):
            if v and one(v) not in low:
                out.append(f"the name {v} must be in it exactly")
        if x["match"] and one(x["price"].split(" ")[0]) not in low:
            out.append(f"the price {x['price']} must be in it exactly")
    if channel == "email" and not subject:
        out.append("the subject is missing")
    rest = low + " " + one(subject)
    for v in sorted((one(v) for x in items for v in (x["name"], x["match"], x["price"], x["price"].split(" ")[0] if x["price"] else "") if v), key=len, reverse=True):
        rest = rest.replace(v, " ")
    for v in names:
        rest = rest.replace(one(v), " ") if v else rest
    if re.search(r"\d", rest):
        out.append("it has a number that isn't in the product names or prices")
    if "http" in rest or "www." in rest or "[" in rest:
        out.append("no links or placeholders")
    return out


def _send(cur, tenant_id: int, lead: dict, sit: dict, channel: str, w: dict) -> tuple:
    import sfu_send as SS
    it = {"id": 0, "tenant_id": tenant_id, "lead_id": lead["id"], "channel": channel, "template": None,
          "to_addr": lead.get("email") if channel == "email" else sit["phone"] if channel == "whatsapp" else None,
          "subject_enc": data_crypto.enc(w["subject"]) if w["subject"] else None, "body_enc": data_crypto.enc(w["body"])}
    return {"email": SS.send_email, "whatsapp": SS.send_whatsapp, "messenger": SS.send_messenger}[channel](cur, it, lead)


def _remember(cur, tenant_id: int, lead: dict, sessions: list, channel: str, text: str):
    """The AI Agent's own memory of the chat: it knows what it asked when the customer answers there."""
    if channel == "email":
        cur.execute("SELECT id FROM email_threads WHERE tenant_id=%s AND lead_id=%s ORDER BY last_at DESC LIMIT 1", (tenant_id, lead["id"]))
        t = cur.fetchone()
        sid = f"em-{tenant_id}-{t['id']}" if t else ""
    else:
        pre = "wa-" if channel == "whatsapp" else "fb-"
        sid = next((s for s in reversed(sessions) if s.startswith(pre)), "")
    if not sid:
        return
    cur.execute("SELECT 1 FROM chat_messages WHERE tenant_id=%s AND session_id=%s LIMIT 1", (tenant_id, sid))
    if cur.fetchone():
        cur.execute("INSERT INTO chat_messages (session_id, tenant_id, role, content) VALUES (%s,%s,'assistant',%s)",
                    (sid, tenant_id, data_crypto.enc(text)))


# ── every minute ────────────────────────────────────────────────────────────

def _tell_staff(tenant_id: int, req: dict, key: str, subject: str, line: str):
    import auto_followups as _af
    conn, cur = _db()
    try:
        _af.notify(cur, tenant_id, req.get("assigned_key") or "owner", f"quote_gone:{req['id']}:{key}"[:120], subject, [line],
                   lead_id=req.get("lead_id"), link=f"{_af.PORTAL}/quotations/requests/{req['id']}")
        conn.commit()
    except Exception as e:
        print(f"⚠️ quote_unavailable alert {req['id']}:", e)
    finally:
        cur.close(); conn.close()


def _for_staff(tenant_id: int, req: dict, rows: list, status: str, why: str):
    """Your AI Agent doesn't write (or can't): the quotation page, the history and an email tell staff."""
    names = ", ".join(r["name"] for r in rows)
    for r in rows:
        _set(tenant_id, r["id"], status=status, why=why)
    qr._qty_event(tenant_id, req["id"], f"No longer available: {names}. {why}")
    buyer = req.get("buyer_company") or req.get("buyer_name") or "a customer"
    _tell_staff(tenant_id, req, f"{status}:{rows[0]['id']}", f"No longer available on the quotation for {buyer}: {names}", why)


def check(tenant_id: int, request_id: int = None) -> int:
    """The business's waiting drafts. Returns how many customers were told."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT q.id, q.request_id, q.data, q.currency FROM quotations q JOIN quote_requests r ON r.id=q.request_id
                        WHERE q.tenant_id=%s AND q.status='draft' AND r.status='to_quote'""" + (" AND r.id=%s" if request_id else "")
                    + " ORDER BY q.id", (tenant_id,) + ((request_id,) if request_id else ()))
        drafts = cur.fetchall()
        cur.execute("INSERT INTO quote_unavailable_since (tenant_id) VALUES (%s) ON CONFLICT DO NOTHING RETURNING tenant_id", (tenant_id,))
        first_look = bool(cur.fetchone())
        conn.commit()
    finally:
        cur.close(); conn.close()
    told = 0
    for q in drafts:
        try:
            told += _one(tenant_id, q, first_look)
        except Exception as e:
            print(f"⚠️ quote_unavailable tenant={tenant_id} request={q['request_id']}:", e)
    return told


def _one(tenant_id: int, q: dict, first_look: bool) -> int:
    off = {g["pid"]: g for g in gone(tenant_id, q["data"].get("lines"))}
    conn, cur = _db()
    try:
        rows = _rows(cur, tenant_id, q["request_id"])
        if not off and not rows:
            conn.commit()
            return 0
        cur.execute("SELECT lead_id FROM quote_requests WHERE id=%s", (q["request_id"],))
        lead_id = (cur.fetchone() or {}).get("lead_id")
        on = {str(x.get("product_id")) for x in q["data"].get("lines") or []}
        for pid, g in off.items():
            r = rows.get(pid)
            if not r:
                cur.execute("""INSERT INTO quote_unavailable (tenant_id, request_id, lead_id, product_id, name, source, status, why)
                               VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                            (tenant_id, q["request_id"], lead_id, pid, g["name"], g["source"], "staff" if first_look else "new",
                             "Please tell the customer and change the quotation." if first_look else None))
            elif r["status"] == "back":
                cur.execute("UPDATE quote_unavailable SET status=%s, seen_at=NOW(), updated_at=NOW() WHERE id=%s",
                            ("told" if r["told_at"] else "new", r["id"]))
            elif r["status"] == "answered":        # the customer dealt with it, and someone put it on again
                cur.execute("UPDATE quote_unavailable SET status='staff', why=%s, updated_at=NOW() WHERE id=%s",
                            ("It was put back on after the customer answered. Please change the quotation.", r["id"]))
            elif r["status"] == "sending" and r["updated_at"] < _now(cur) - timedelta(minutes=15):
                cur.execute("UPDATE quote_unavailable SET status='staff', why=%s, updated_at=NOW() WHERE id=%s",
                            ("Your AI Agent may not have reached the customer. Please check the conversation.", r["id"]))
        back = [r["id"] for pid, r in rows.items() if pid not in off and pid in on and r["status"] in ("new", "told", "renamed", "staff", "unclear")]
        if back:
            cur.execute("UPDATE quote_unavailable SET status='back', updated_at=NOW() WHERE id = ANY(%s)", (back,))
        conn.commit()
        new = [r for pid, r in _rows(cur, tenant_id, q["request_id"]).items() if pid in off and r["status"] == "new"]
        now = _now(cur)
        conn.commit()
    finally:
        cur.close(); conn.close()
    if not new or any(now - r["seen_at"] < WAIT.get(r["source"], timedelta(0)) for r in new):
        return 0
    if any(r["source"] in ("hubspot:", "xero:", "xl:", "gs:") for r in new):       # asked once more, so a customer is never told by mistake
        try:
            import hubspot_mirror
            import sheet_columns
            pids = [r["product_id"] for r in new]
            srcs = {r["source"] for r in new}
            asked = (hubspot_mirror if "hubspot:" in srcs else __import__("xero_items") if "xero:" in srcs else sheet_columns).ask_now(tenant_id, pids)
            if not asked:
                return 0                                   # no answer now: again in a minute
        except Exception as e:
            print(f"⚠️ quote_unavailable asked once more {tenant_id}:", e)
            return 0
        still = {g["pid"] for g in gone(tenant_id, q["data"].get("lines"))}
        new = [r for r in new if r["product_id"] in still]
        if not new:
            return 0
    try:
        return _tell_customer(tenant_id, q, new)
    except Exception:
        conn, cur = _db()
        try:       # the AI doesn't answer: tried again every minute, then staff are told
            stuck = [r for r in _rows(cur, tenant_id, q["request_id"]).values() if r["status"] == "new" and r["tries"] >= MAX_TRIES]
            conn.commit()
        finally:
            cur.close(); conn.close()
        if stuck:
            _for_staff(tenant_id, qr.get(tenant_id, q["request_id"]), stuck, "staff",
                       "Your AI Agent couldn't tell the customer. Please contact them and change the quotation.")
        raise


def _now(cur):
    cur.execute("SELECT NOW() AS n")
    return cur.fetchone()["n"]


def _tell_customer(tenant_id: int, q: dict, new: list) -> int:
    import about_business
    import lead_qualify as LQ
    req = qr.get(tenant_id, q["request_id"])
    products = qr.products_for(tenant_id)
    ren = [r for r in new if _renamed(tenant_id, r, products)]
    if ren:
        _for_staff(tenant_id, req, ren, "renamed", "This product may have been renamed. Please check. The customer hasn't been told anything.")
        new = [r for r in new if r not in ren]
    if not new:
        return 0
    if about_business.is_ready_for_customers(tenant_id) is False or not LQ.active(tenant_id):
        _for_staff(tenant_id, req, new, "staff", "Your AI Agent isn't switched on for customers. Please tell the customer and change the quotation.")
        return 0
    conn, cur = _db()
    try:
        lead, sit, sessions = _customer(cur, tenant_id, req)
        if lead and (lead.get("dropped_at") or lead.get("outcome")):
            return 0
        if lead and taken_over(cur, tenant_id, lead, sessions, sit["phone"]):
            conn.commit()
            _for_staff(tenant_id, req, new, "staff", "Your team has taken over this chat, so your AI Agent hasn't written. Please tell the customer and change the quotation.")
            return 0
        ways = channels(cur, tenant_id, lead, sit) if lead else []
        conn.commit()
        if not ways:
            _for_staff(tenant_id, req, new, "staff", "Your AI Agent has no way to reach the customer now. Please contact them and change the quotation.")
            return 0
        tries = max(r["tries"] for r in new) + 1
        for r in new:
            _set(tenant_id, r["id"], tries=tries)
        items, skip = [], {str(x.get("product_id")) for x in q["data"].get("lines") or []} | {str(x.get("product_id")) for x in req["lines"]}
        for r in new:
            qty = next((x.get("qty") for x in req["lines"] if str(x.get("product_id")) == r["product_id"]), None)
            if qty is None:
                qty = sum(float(x.get("qty") or 0) for x in q["data"]["lines"] if str(x.get("product_id")) == r["product_id"]) or None
            opts = choices(tenant_id, r["name"], r["product_id"], qty, q["currency"], skip, products)
            if opts:
                det = _details(cur, tenant_id, [r["product_id"]]).get(r["product_id"], {})
                conn.commit()
                opts = _same_kind(r["name"], {k: v for k, v in det.items() if not CODE_NAME.search(k)}, opts)
            p = opts[0] if opts else None
            if p:
                skip = skip | {str(p["id"])}
            items.append({"row": r, "name": r["name"], "match": p["name"] if p else None, "match_id": str(p["id"]) if p else None,
                          "price": _price_words(p, qty, q["currency"]) if p else ""})
        why = ""
        for ch in ways:
            w = write(tenant_id, lead, sit, ch, items)
            if not w:
                why = "your AI Agent couldn't write a correct message"
                break
            # The last look: nobody took the chat over and nothing changed while it was written.
            if taken_over(cur, tenant_id, lead, sessions, sit["phone"]):
                conn.commit()
                return 0                                  # again in a minute: staff are told then
            cur.execute("SELECT data FROM quotations WHERE id=%s AND status='draft'", (q["id"],))
            d = cur.fetchone()
            still = {g["pid"] for g in gone(tenant_id, (d or {"data": {}})["data"].get("lines"))}
            if any(x["row"]["product_id"] not in still for x in items):
                conn.commit()
                return 0
            cur.execute("""UPDATE quote_unavailable SET status='sending', updated_at=NOW() WHERE tenant_id=%s AND id = ANY(%s)
                              AND status='new'""", (tenant_id, [r["id"] for r in new]))
            mine = cur.rowcount == len(new)
            conn.commit() if mine else conn.rollback()
            if not mine:
                return 0
            res, said = _send(cur, tenant_id, lead, sit, ch, w)
            if res == "sent":
                conn.commit()
                for x in items:
                    _set(tenant_id, x["row"]["id"], status="told", told_at=_now(cur), channel=ch, match_id=x["match_id"],
                         match_name=x["match"], match_price=x["price"] or None, why=None)
                try:
                    _remember(cur, tenant_id, lead, sessions, ch, w["body"])
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    print(f"⚠️ quote_unavailable chat memory {tenant_id}:", e)
                for x in items:
                    qr._qty_event(tenant_id, req["id"], f"No longer available: {x['name']}. Your AI Agent told the customer "
                                  f"({'WhatsApp' if ch == 'whatsapp' else ch.capitalize() if ch == 'messenger' else ch}) and "
                                  + (f"offered {x['match']} at {x['price']}." if x["match"] else "asked if they want the quotation without it."))
                print(f"   [UNAVAILABLE] tenant={tenant_id} R-{req['ref_no']} customer told by {ch}")
                return 1
            conn.commit()
            why = said
            if res == "failed" and "may" in said.lower() or "Check the Inbox" in said:
                break                                      # it may have gone: never again by itself
            for r in new:
                _set(tenant_id, r["id"], status="new")
            if res == "wait" and tries < MAX_TRIES:
                return 0
        else:
            if tries < 3:
                return 0
        if tries < 3 and why.startswith("your AI Agent couldn't write"):
            return 0
        _for_staff(tenant_id, req, new, "staff", f"Your AI Agent couldn't tell the customer: {why.rstrip('.')}. Please contact them and change the quotation.")
        return 0
    finally:
        conn.rollback(); cur.close(); conn.close()


# ── the customer's answer ───────────────────────────────────────────────────

def _open_rows(cur, tenant_id: int, lead_id: int) -> list:
    cur.execute("""SELECT u.* FROM quote_unavailable u JOIN quote_requests r ON r.id=u.request_id
                    WHERE u.tenant_id=%s AND r.lead_id=%s AND r.status='to_quote' AND u.told_at IS NOT NULL
                      AND u.status IN ('told','back','unclear')
                      AND EXISTS (SELECT 1 FROM quotations q WHERE q.request_id=r.id AND q.status='draft') ORDER BY u.id""", (tenant_id, lead_id))
    return cur.fetchall()


def offers(tenant_id: int, lead_id: int) -> list:
    """For the AI's reading of the customer's next message: what they were asked."""
    if not lead_id:
        return []
    ensure_tables()
    conn, cur = _db()
    try:
        rows = _open_rows(cur, tenant_id, lead_id)
        conn.commit()
    finally:
        cur.close(); conn.close()
    return [f"{r['name']}: we told them it is no longer available and " + (
            f"offered {r['match_name']} at {r['match_price']} instead, or to leave it out" if r["match_name"] else
            "asked if they want the quotation without it (nothing was offered instead)") for r in rows]


def _said_after(tenant_id: int, source_key: str, words: str, since) -> bool:
    """In a chat the whole conversation is read each time: the answer must come after our message."""
    if not (source_key or "").startswith("chat:"):
        return True
    conn, cur = _db()
    try:
        cur.execute("""SELECT content FROM chat_messages WHERE tenant_id=%s AND session_id=%s AND role='user' AND created_at > %s
                        ORDER BY id DESC LIMIT 40""", (tenant_id, source_key[5:], since))
        text = " ".join(_flat(data_crypto.dec(x["content"])) for x in cur.fetchall())
        conn.commit()
    finally:
        cur.close(); conn.close()
    return _flat(words) in text


def apply_answers(tenant_id: int, lead_id: int, channel: str, r: dict, source_key: str = "") -> dict:
    """The reading's swap_answers → the request and the draft quotation. {"changed": [..], "unclear": [..]} or None."""
    if not r.get("swap_answers") or not lead_id:
        return None
    conn, cur = _db()
    try:
        rows = _open_rows(cur, tenant_id, lead_id)
        lead, sit, sessions = _customer(cur, tenant_id, {"id": rows[0]["request_id"], "lead_id": lead_id}) if rows else (None, None, [])
        staff = bool(lead) and taken_over(cur, tenant_id, lead, sessions, sit["phone"])
        conn.commit()
    finally:
        cur.close(); conn.close()
    via = qr.CHANNEL_WORDS.get(qr.AI_CHANNEL.get(channel), channel).lower()
    todo, unclear = [], []
    for a in r["swap_answers"]:
        row = next((x for x in rows if _flat(x["name"]) == _flat(a["product"])), None)
        if not row or any(row is x for x, _ in todo + unclear) or not _said_after(tenant_id, source_key, a["words"], row["told_at"]):
            continue
        what = a["answer"] if a["sure"] else "unclear"
        if what == "swap" and not row["match_id"]:
            what = "unclear"
        (todo if what in ("swap", "remove") else unclear).append((row, dict(a, answer=what)))
    if staff or not (todo or unclear):
        return None
    out = {"changed": [], "unclear": []}
    for rid in dict.fromkeys(x["request_id"] for x, _ in todo):
        mine = [(x, a) for x, a in todo if x["request_id"] == rid]
        done, why = _change(tenant_id, rid, mine, via)
        out["changed"] += done
        unclear += [(x, dict(a, why=why)) for x, a in mine if x["name"] not in [n for n, _ in done]]
    for x, a in unclear:
        if x["status"] == "unclear" and data_crypto.dec(x["words_enc"] or "") == a["words"]:
            continue
        req = qr.get(tenant_id, x["request_id"])
        if a.get("why"):
            _set(tenant_id, x["id"], status="staff", why=a["why"], words_enc=data_crypto.enc(a["words"]), answered_at=_utc())
        else:
            _set(tenant_id, x["id"], status="unclear", words_enc=data_crypto.enc(a["words"]), answered_at=_utc())
        why = a.get("why") or "It isn't clear what they want. Please speak to them."
        qr._qty_event(tenant_id, x["request_id"], f"The customer answered about {x['name']} ({via}): {a['words'].rstrip('.')}. {why} Nothing on the quotation was changed.")
        _tell_staff(tenant_id, req, f"answer:{x['id']}:{hashlib.sha1(a['words'].encode()).hexdigest()[:10]}",
                    f"Please check: {req.get('buyer_company') or req.get('buyer_name') or 'a customer'} answered about {x['name']}",
                    f"They wrote by {via}: {a['words']}. {why}")
        out["unclear"].append(x["name"])
    if out["changed"]:
        settled = {_flat(v) for n, m in out["changed"] for v in (n, m) if v}      # its quantity is dealt with too
        r["qty_changes"] = [c for c in r.get("qty_changes") or []
                            if _flat(re.sub(r"^[\d.,]+(e\+\d+)? × ", "", c["product"])) not in settled]
        items = []
        for it in r.get("items") or []:
            if any(qr._closeness(it.get("product"), {"name": n}) >= 1 for n, _ in out["changed"]):
                continue
            items.append(it)
        r["items"] = items
    return out


def _utc():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


def _change(tenant_id: int, request_id: int, mine: list, via: str) -> tuple:
    """Swap or take off these products on the request and its draft quotation, then ask for approval again.
    ([(name, new name or None)], why the others couldn't be)."""
    import quote_design as qd
    import quote_quotes as qq
    products = qr.products_for(tenant_id)
    ids = {str(p["id"]): p for p in products.values()}
    conn, cur = _db()
    done, why, qid = [], "", None
    try:
        cur.execute("SELECT id, lines FROM quote_requests WHERE id=%s AND tenant_id=%s AND status='to_quote' FOR UPDATE", (request_id, tenant_id))
        req = cur.fetchone()
        cur.execute("""SELECT id, request_id, number, version, data, currency, sent_at, created_at FROM quotations
                        WHERE tenant_id=%s AND request_id=%s AND status='draft' ORDER BY id DESC LIMIT 1 FOR UPDATE""", (tenant_id, request_id))
        q = cur.fetchone()
        if not req or not q:
            conn.rollback()
            return [], "The quotation isn't a draft any more. Please check it."
        rl, d = [dict(x) for x in req["lines"]], json.loads(json.dumps(q["data"]))
        for row, a in mine:
            pid, p = row["product_id"], ids.get(row["match_id"]) if a["answer"] == "swap" else None
            if a["answer"] == "swap" and not p:
                why = f"They want the {row['match_name']}, but it isn't available any more. Please speak to them."
                continue
            olds = [x for x in d["lines"] if str(x.get("product_id")) == pid]
            if not olds:
                why = "Someone already changed this product on the quotation. Please check it."
                continue
            if not p and not [x for x in d["lines"] if x not in olds]:
                why = "They want it left out, and nothing else is on the quotation. Please speak to them."
                continue
            # the quotation's line(s)
            o, at = olds[0], next(i for i, x in enumerate(d["lines"]) if str(x.get("product_id")) == pid)
            qty = o["fixed"].get("qty") if o.get("fixed") else sum(float(x.get("qty") or 0) for x in olds)
            qty = a.get("qty") or qty              # "yes, but only 500"
            qty = int(qty) if qty == int(qty) else qty
            d["lines"] = [x for x in d["lines"] if str(x.get("product_id")) != pid]
            if p:
                unit = o["fixed"].get("unit") if o.get("fixed") else o.get("unit")
                d["lines"][at:at] = qq.priced({"product_id": p["id"], "name": p["name"], "code": p.get("sku") or "", "qty": qty,
                                               "unit": unit or "", "list_price": None, "price": None, "disc": 0, "note": ""}, p)
            # the request's line(s)
            new = []
            for x in rl:
                if str(x.get("product_id")) != pid:
                    new.append(x)
                elif p:
                    many = a.get("qty") or x.get("qty")
                    n = {**qr.tier_amount(p, many), "product_id": p["id"], "name": p["name"], "qty": many,
                         "unit": x.get("unit") or "", "price": qr.list_price(p, many), "note": ""}
                    if p.get("options"):
                        import store_options
                        n = store_options.on_request_line(n, p)
                    if not any(str(y.get("product_id")) == str(p["id"]) for y in new):
                        new.append(n)
            rl = new
            done.append((row["name"], p["name"] if p else None))
            cur.execute("UPDATE quote_unavailable SET status='answered', answer=%s, words_enc=%s, answered_at=NOW(), updated_at=NOW() WHERE id=%s",
                        (a["answer"], data_crypto.enc(a["words"]), row["id"]))
            qr._event(cur, request_id, f"The customer answered ({via}): {a['words'].rstrip('.')}. Your AI Agent "
                      + (f"put {p['name']} on the quotation instead of {row['name']}." if p else f"took {row['name']} off the quotation."),
                      qr.AI_ACTOR["label"])
        if not done:
            conn.rollback()
            return [], why
        d.pop("approval", None)
        d.pop("ai_draft", None)          # its message may name the old product or total: the standard one is used
        import rfq_agent
        if any(c.get("rules") for c in d.get("charges") or []) or d.get("rules_total") is not None:
            d["charges"] = [c for c in d.get("charges") or [] if not c.get("rules")] + rfq_agent.rules_charges(rl)
            t = rfq_agent.rules_told(rl)
            d.pop("rules_total", None)
            if t is not None:
                d["rules_total"] = t
        total = qq.to_doc(tenant_id, {**q, "data": d}, qd.get(tenant_id), req={})["total"]
        cur.execute("UPDATE quote_requests SET lines=%s, estimate=%s, updated_at=NOW() WHERE id=%s",
                    (psycopg2.extras.Json(rl), qr.estimate(rl), request_id))
        cur.execute("UPDATE quotations SET data=%s, total=%s, updated_at=NOW() WHERE id=%s", (psycopg2.extras.Json(d), total, q["id"]))
        conn.commit()
        qid = q["id"]
    finally:
        conn.rollback(); cur.close(); conn.close()
    try:
        qq.follow_prices(tenant_id, qid)
        if (d.get("shopify_site") or {}).get("location_id"):
            qq.refresh_shopify(tenant_id, qid)
        import quote_ai_send as _qas
        _qas.after_draft(tenant_id, qid, qr.get(tenant_id, request_id))
    except Exception as e:
        print(f"⚠️ quote_unavailable approval request={request_id}:", e)
    return done, why


def keep(tenant_id: int, lead_id: int, items: list, products: dict, new: bool = False, source_key: str = "") -> tuple:
    """A conversation is read again (or the customer writes more): what was already settled stays settled.
    ([items for a new line], [the request's own lines]). new = a separate new order: nothing is
    carried over from another request, only from the one this same chat made."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, lines, source_key FROM quote_requests WHERE tenant_id=%s AND lead_id=%s AND status IN ('to_quote','quote_sent')
                        ORDER BY id DESC LIMIT 10""", (tenant_id, lead_id))
        reqs = cur.fetchall()
        same = next((x for x in reqs if source_key and x["source_key"] == source_key and source_key.startswith("chat:")), None)
        if same or new:
            reqs = [same] if same else []
        cur.execute("""SELECT name, match_id, answer FROM quote_unavailable WHERE tenant_id=%s AND status='answered'
                          AND request_id = ANY(%s)""", (tenant_id, [x["id"] for x in reqs]))
        settled = cur.fetchall()
        conn.commit()
    finally:
        cur.close(); conn.close()
    lines = [ln for x in reqs for ln in x["lines"] if ln.get("product_id")]
    off = {g["pid"]: g["name"] for g in gone(tenant_id, lines)} if lines else {}
    if not off and not settled:
        return items, []
    live, out, kept = list(products.values()), [], []
    for it in items:
        nm = it.get("product") or ""
        best = max((qr._closeness(nm, p) for p in live), default=0.0)
        g = max(off, key=lambda i: qr._closeness(nm, {"name": off[i]}), default=None)
        if g and qr._closeness(nm, {"name": off[g]}) >= 0.5 and qr._closeness(nm, {"name": off[g]}) > best:
            kept += [ln for ln in lines if str(ln["product_id"]) == g and ln not in kept]
            continue
        s = max(settled, key=lambda x: qr._closeness(nm, x), default=None)
        if s and qr._closeness(nm, s) >= 0.5 and qr._closeness(nm, s) > best:
            if s["answer"] == "swap":
                kept += [ln for ln in lines if str(ln["product_id"]) == s["match_id"] and ln not in kept]
            continue
        out.append(it)
    for s in settled:              # what they chose stays on, also when the reading leaves it out
        if s["answer"] == "swap":
            kept += [ln for ln in lines if str(ln["product_id"]) == s["match_id"] and ln not in kept]
    return out, kept


# ── the loop ────────────────────────────────────────────────────────────────

def _loop():
    time.sleep(50)
    while True:
        lock = None
        try:
            ensure_tables()
            lock = get_db_connection()
            lock.autocommit = True
            c = lock.cursor()
            c.execute("SELECT pg_try_advisory_lock(80301064)")
            if c.fetchone()[0]:             # one portal worker at a time
                c.execute("SELECT DISTINCT tenant_id FROM quotations WHERE status='draft'")
                for (tid,) in c.fetchall():
                    try:
                        check(tid)
                    except Exception as e:
                        print(f"⚠️ quote_unavailable tenant={tid}:", e)
        except Exception as e:
            print("⚠️ quote_unavailable loop:", e)
        finally:
            if lock:
                try:
                    lock.close()             # closing the connection lets the lock go
                except Exception:
                    pass
        time.sleep(60)


def start():
    if not getattr(threading, "_phixtra_quote_unavailable_started", False):
        threading._phixtra_quote_unavailable_started = True  # type: ignore[attr-defined]
        threading.Thread(target=_loop, daemon=True).start()
