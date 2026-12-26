"""
quote_questions.py — an item on a quotation has no price (26 Dec 2026, mock-up VZKJdNtoNSPKM3gGzSdVKB).

What has no price can't be quoted, and your AI Agent never makes one up. The whole quotation waits:
  1. The buyer is asked for a little time (in the chat by your AI Agent itself; written here when it wasn't).
  2. The business is asked: "Yes. I've added it with a price" or "No, we don't offer it" (app + email).
  3. The answer goes to the buyer straight away. Yes: the price goes on the draft and approval is asked.
     No: the buyer is offered a quotation without it, and their own answer changes the request and draft.
Nothing here ever sets a price: it is read from the place the products come from.
"""
import json
import re
from datetime import datetime, timezone

import psycopg2.extras

import data_crypto
import quote_requests as qr
from db import get_db_connection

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
        cur.execute("SELECT pg_advisory_xact_lock(80301071)")
        # status: open (the business is asked) → yes | no (the buyer is asked) → out | closed
        cur.execute("""CREATE TABLE IF NOT EXISTS quote_questions (
            id BIGSERIAL PRIMARY KEY, tenant_id INTEGER NOT NULL, request_id BIGINT NOT NULL, lead_id INTEGER,
            product_id TEXT, name TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
            asked_text_enc TEXT, told_text_enc TEXT, note_enc TEXT, words_enc TEXT, channel TEXT, reach TEXT,
            answered_by TEXT, answered_at TIMESTAMPTZ, told_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        cur.execute("""CREATE UNIQUE INDEX IF NOT EXISTS quote_questions_one ON quote_questions
                       (tenant_id, request_id, lower(name)) WHERE status IN ('open','no')""")
        conn.commit()
        _ready = True
    finally:
        cur.close(); conn.close()


# ── which items have no price ───────────────────────────────────────────────

def _priced(p) -> bool:
    return bool(p) and (bool(p.get("tiers")) or qr.list_price(p) is not None
                        or any(o.get("price") is not None for o in p.get("options") or [] if isinstance(o, dict)))


def unpriced(tenant_id: int, data: dict) -> list:
    """[{"name", "product_id"}] of a draft's lines that can't be priced from the business's products."""
    lines = [ln for ln in (data or {}).get("lines") or [] if ln.get("price") in (None, "") and not ln.get("fixed")
             and ln.get("fit") not in ("team", "held") and not (ln.get("ai_suggest") and not ln.get("product_id"))]
    if not lines:
        return []
    products = qr.products_for(tenant_id)
    ids = {str(p["id"]): p for p in products.values()}
    out = []
    for ln in lines:
        p = ids.get(str(ln.get("product_id") or ""))
        if _priced(p) or not (ln.get("name") or "").strip():
            continue                        # it has a price: a missing quantity or option is asked in the chat
        if not any(x["name"].lower() == ln["name"].lower() for x in out):
            out.append({"name": ln["name"].strip(), "product_id": str(ln["product_id"]) if ln.get("product_id") else None})
    return out


def waiting_choice(req: dict) -> bool:
    """The buyer hasn't said which option they want: your AI Agent is still asking."""
    return any(ln.get("option_needed") for ln in (req or {}).get("lines") or [])


# ── rows ────────────────────────────────────────────────────────────────────

def rows(tenant_id: int, request_id: int, statuses=("open",)) -> list:
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM quote_questions WHERE tenant_id=%s AND request_id=%s AND status = ANY(%s) ORDER BY id",
                    (tenant_id, request_id, list(statuses)))
        return [dict(x) for x in cur.fetchall()]
    finally:
        cur.close(); conn.close()


def last_answer(tenant_id: int, request_id: int) -> list:
    """The questions answered together last (for the page after your answer)."""
    r = [x for x in rows(tenant_id, request_id, ("yes", "no", "out")) if x["answered_at"]]
    if not r:
        return []
    t = max(x["answered_at"] for x in r)
    return [x for x in r if x["answered_at"] == t]


def open_for(tenant_id: int, request_ids: list) -> dict:
    """{request_id: {"open": [names], "no": [names]}} for the Requests page."""
    if not request_ids:
        return {}
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT request_id, status, name FROM quote_questions WHERE tenant_id=%s AND request_id = ANY(%s)
                          AND status IN ('open','no') ORDER BY id""", (tenant_id, list(request_ids)))
        out = {}
        for x in cur.fetchall():
            out.setdefault(x["request_id"], {"open": [], "no": []})[x["status"]].append(x["name"])
        return out
    finally:
        cur.close(); conn.close()


def _set(ids: list, **kv):
    conn, cur = _db()
    try:
        cur.execute(f"UPDATE quote_questions SET {', '.join(k + '=%s' for k in kv)}, updated_at=NOW() WHERE id = ANY(%s)",
                    list(kv.values()) + [ids])
        conn.commit()
    finally:
        cur.close(); conn.close()


# ── what the buyer is told: fixed words, only translated ────────────────────

def _and(names: list) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _hi(first: str) -> str:
    return f", {first}" if first else ""


def wait_text(first: str, names: list, others: bool) -> str:
    return (f"Thanks{_hi(first)}. " + ("We have the rest. " if others else "")
            + f"I need to verify {_and(names)} with our team first, so please give me a little time. I\u2019ll come back to you.")


def answer_text(first: str, yes: list, no: list, others: bool, note: str = "", when: str = "") -> str:
    """The message a business's answer sends (also shown on the question page before they send it)."""
    out = []
    if yes:
        out.append(f"Good news{_hi(first)}: we can offer {_and(yes)}.")
    if no:
        out.append((f"Thanks for waiting{_hi(first)}. " if not yes else "") + f"We don\u2019t offer {_and(no)}.")
    if note:
        out.append(note.rstrip() + ("" if note.rstrip()[-1:] in ".!?" else "."))
    if no and (others or yes):
        out.append(f"Would you like a quotation for the rest without {'it' if len(no) == 1 else 'them'}?")
    elif yes:
        out.append("We\u2019re preparing your quotation." + (f" You\u2019ll have it {when}." if when else ""))
    return " ".join(out)


def _first(req: dict) -> str:
    n = (req.get("buyer_name") or "").strip()
    return n.split()[0] if n and not n.startswith("+") and "@" not in n else ""


def when(tenant_id: int) -> str:
    try:
        import quote_time
        return quote_time.when(tenant_id) or ""
    except Exception as e:
        print("⚠️ quote_questions when:", e)
        return ""


# ── reaching the buyer ──────────────────────────────────────────────────────

def _source_key(req: dict) -> str:
    conn, cur = _db()
    try:
        cur.execute("SELECT source_key FROM quote_requests WHERE id=%s", (req["id"],))
        return (cur.fetchone() or {}).get("source_key") or ""
    finally:
        cur.close(); conn.close()


def _in_their_words(sit: dict, text: str, waiting: bool) -> tuple:
    """(the text in the buyer's language, already said in the chat). English stays exactly as it is."""
    import stage_followups as SF
    last = [x for x in (sit.get("convo") or [])[-8:] if x.get("text")]
    if not last:
        return text, False
    talk = "\n".join(f"{'Customer' if x['by'] == 'customer' else 'Us'}: {x['text'][:400]}" for x in last)
    try:
        r = SF._ask("A conversation between a business and a customer:\n" + talk + "\n\nAnswer only JSON: {\"english\": true/false (the customer "
                    "writes in English), \"text\": the message below translated into the customer's language (word for word, keep names, "
                    "numbers and product names exactly; the same text when they write in English), \"told\": true/false (our LAST message "
                    "already tells the customer that we need to check or verify this with the team and will come back to them)}\n\nMessage: " + text)
    except Exception as e:
        print("⚠️ quote_questions language:", e)
        return text, False
    told = bool(waiting and r.get("told") and last[-1]["by"] != "customer")
    t = str(r.get("text") or "").strip()
    return (text if r.get("english") is not False or not t or len(t) > 4 * len(text) + 80 else t), told


def tell(tenant_id: int, req: dict, text: str, waiting: bool = False) -> dict:
    """Your AI Agent writes to the buyer where they asked. {"sent", "text", "channel", "why"}."""
    import quote_unavailable as UN
    import sfu_engine as SE
    if not _source_key(req):
        return {"sent": False, "text": text, "channel": None, "why": "byhand"}      # added by your team: no chat to write in
    import about_business
    import lead_qualify as LQ
    if about_business.is_ready_for_customers(tenant_id) is False or not LQ.active(tenant_id):
        return {"sent": False, "text": text, "channel": None, "why": "Your AI Agent isn\u2019t switched on for customers, so please tell the buyer yourself."}
    conn, cur = _db()
    try:
        lead, sit, sessions = UN._customer(cur, tenant_id, req)
        if not lead:
            return {"sent": False, "text": text, "channel": None, "why": "Your AI Agent has no way to reach the buyer, so please tell them yourself."}
        if UN.taken_over(cur, tenant_id, lead, sessions, sit["phone"]):
            conn.commit()
            return {"sent": False, "text": text, "channel": None, "why": "Your team has taken over this chat, so your AI Agent hasn\u2019t written. Please tell the buyer."}
        words, told = _in_their_words(sit, text, waiting)
        if told:
            conn.commit()
            return {"sent": True, "text": None, "channel": None, "why": ""}
        biz = SE.business(tenant_id)
        web = next((s for s in reversed(sessions) if not s.startswith(("wa-", "fb-", "em-"))), None)
        if web and req.get("channel") == "chat":
            import rfq_ai_send as RAS
            ok, _w = RAS._post_chat(tenant_id, web, words, label=biz.get("name") or "")
            if ok and not UN.channels(cur, tenant_id, lead, sit):
                conn.commit()
                return {"sent": True, "text": words, "channel": "chat", "why": ""}
        why = "Your AI Agent has no way to reach the buyer now, so please tell them yourself."
        for ch in UN.channels(cur, tenant_id, lead, sit):
            w = {"subject": f"Your quotation from {biz.get('name')}" if ch == "email" else "",
                 "body": words + (f"\n\n{biz.get('name')}" if ch == "email" else "")}
            res, said = UN._send(cur, tenant_id, lead, sit, ch, w)
            conn.commit()
            if res == "sent":
                try:
                    UN._remember(cur, tenant_id, lead, sessions, ch, w["body"])
                    conn.commit()
                except Exception as e:
                    conn.rollback()
                    print(f"⚠️ quote_questions chat memory {tenant_id}:", e)
                return {"sent": True, "text": words, "channel": ch, "why": ""}
            why = f"Your AI Agent couldn\u2019t reach the buyer ({str(said).rstrip('.')}), so please tell them yourself."
            if res == "failed" and "may" in str(said).lower():
                break                       # it may have gone: never twice
        return {"sent": False, "text": words, "channel": None, "why": why}
    except Exception as e:
        print(f"⚠️ quote_questions tell request={req.get('id')}:", e)
        return {"sent": False, "text": text, "channel": None, "why": "Your AI Agent couldn\u2019t reach the buyer, so please tell them yourself."}
    finally:
        conn.rollback(); cur.close(); conn.close()


# ── 1. the question ─────────────────────────────────────────────────────────

def look(tenant_id: int, q: dict, req: dict, quiet: bool = False) -> bool:
    """Called with every new or changed draft, before approval is asked. True = the quotation waits: something
    on it has no price. quiet = no message and no alert (drafts from before this was built)."""
    ensure_tables()
    miss = unpriced(tenant_id, q.get("data"))
    names = {x["name"].lower() for x in miss}
    conn, cur = _db()
    try:
        cur.execute("""UPDATE quote_questions SET status='closed', updated_at=NOW() WHERE tenant_id=%s AND request_id=%s
                          AND status IN ('open','no') AND NOT (lower(name) = ANY(%s))""", (tenant_id, req["id"], list(names)))
        cur.execute("SELECT lower(name) AS n FROM quote_questions WHERE tenant_id=%s AND request_id=%s AND status IN ('open','no')",
                    (tenant_id, req["id"]))
        had = {x["n"] for x in cur.fetchall()}
        new = [x for x in miss if x["name"].lower() not in had]
        ids = []
        for x in new:
            cur.execute("""INSERT INTO quote_questions (tenant_id, request_id, lead_id, product_id, name)
                           VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id""",
                        (tenant_id, req["id"], req.get("lead_id"), x["product_id"], x["name"]))
            r = cur.fetchone()
            ids += [r["id"]] if r else []
        if miss:
            cur.execute("UPDATE quotations SET data = data - 'approval', updated_at=NOW() WHERE id=%s AND status='draft' AND data ? 'approval'", (q["id"],))
            cur.execute("UPDATE quote_requests SET due_at=NULL WHERE id=%s AND status='to_quote'", (req["id"],))
        if ids:
            qr._event(cur, req["id"], "No price for " + _and([x["name"] for x in new]) + ". Your AI Agent asked your team.", qr.AI_ACTOR["label"])
        conn.commit()
    finally:
        cur.close(); conn.close()
    if ids and not quiet:
        others = len((q.get("data") or {}).get("lines") or []) > len(miss)
        res = tell(tenant_id, req, wait_text(_first(req), [x["name"] for x in new], others), waiting=True)
        if res["sent"] and res["text"]:
            qr._qty_event(tenant_id, req["id"], "Your AI Agent asked the buyer for a little time to verify it.")
        _set(ids, asked_text_enc=data_crypto.enc(res["text"]) if res["sent"] and res["text"] else None, channel=res["channel"],
             reach=None if res["sent"] or res["why"] == "byhand" else res["why"])
        _ask_team(tenant_id, req, new, ids[0])
    return bool(miss)


def _ask_team(tenant_id: int, req: dict, items: list, first_id: int):
    """In the app and by email, to the people who approve quotations."""
    try:
        import auto_followups as AF
        import quote_approval as QA
        import rfq_flow
        who = QA.approvers(tenant_id)
        buyer = req.get("buyer_company") or req.get("buyer_name") or "A buyer"
        names, src = _and([x["name"] for x in items]), rfq_flow.source(tenant_id)["name"]
        title = f"Your AI Agent asks: do you offer {names}?"
        line = f"{buyer} wants {names}. There is no price for {'it' if len(items) == 1 else 'them'} in {src}, so the quotation waits for your answer."
        path = f"/rfq-agent/requests/{req['id']}"
        QA._push(tenant_id, [w["key"] for w in who], title, line, path, f"quote-question-{req['id']}")
        for w in who:
            if w.get("email"):
                QA._mail(w["email"], title, [line], AF.PORTAL + path, "Answer")
    except Exception as e:
        print(f"⚠️ quote_questions alert request={req.get('id')}:", e)


# ── 2. the business answers ─────────────────────────────────────────────────

def _find(products: dict, row: dict):
    ids = {str(p["id"]): p for p in products.values()}
    p = ids.get(row["product_id"] or "")
    return p if _priced(p) else next((x for x in [qr.match_product(row["name"], products)] if _priced(x)), None)


def answer(tenant_id: int, request_id: int, answers: dict, note: str, actor: dict) -> tuple:
    """answers: {question id: "yes"|"no"}. (ok, message)."""
    req = qr.get(tenant_id, request_id)
    todo = rows(tenant_id, request_id)
    if not req or req["status"] != "to_quote" or not todo:
        return False, "This question was already answered."
    if any(answers.get(x["id"]) not in ("yes", "no") for x in todo):
        return False, "Choose an answer for each item."
    import rfq_flow
    _s = rfq_flow.source(tenant_id)
    src = "your products" if _s["hand"] else _s["name"]
    yes, no = [x for x in todo if answers[x["id"]] == "yes"], [x for x in todo if answers[x["id"]] == "no"]
    if yes:
        products = qr.products_for(tenant_id)
        found = {x["id"]: _find(products, x) for x in yes}
        none = [x["name"] for x in yes if not found[x["id"]]]
        if none:
            return False, (f"There is still no price for {_and(none)} in {src}. Add {'it' if len(none) == 1 else 'them'} with a price there first, "
                           "then send your answer again.")
    note = " ".join((note or "").split())[:500]
    conn, cur = _db()
    try:
        cur.execute("UPDATE quote_questions SET status='closed' WHERE id = ANY(%s) AND status='open'", ([x["id"] for x in todo],))
        if cur.rowcount != len(todo):
            conn.rollback()
            return False, "This question was already answered."
        conn.commit()                       # one answer only, whoever is first
    finally:
        cur.close(); conn.close()
    now = datetime.now(timezone.utc)
    if yes:
        _price(tenant_id, request_id, [(x, found[x["id"]]) for x in yes])
    qid, others = _draft(tenant_id, request_id, {x["name"].lower() for x in todo})
    res = tell(tenant_id, req, answer_text(_first(req), [x["name"] for x in yes], [x["name"] for x in no], others, note, when(tenant_id)))
    told = data_crypto.enc(res["text"]) if res["sent"] and res["text"] else None
    for part, st in ((yes, "yes"), (no, "no")):
        if part:
            _set([x["id"] for x in part], status=st, note_enc=data_crypto.enc(note) if note else None, answered_by=actor.get("label") or "",
                 answered_at=now, told_text_enc=told, told_at=now if told else None, channel=res["channel"],
                 reach=None if res["sent"] or res["why"] == "byhand" else res["why"])
    qr._qty_event(tenant_id, request_id, (actor.get("label") or "Your team") + " answered: " + "; ".join(
        ([f"yes, {_and([x['name'] for x in yes])}"] if yes else []) + ([f"no, not {_and([x['name'] for x in no])}"] if no else []))
        + (". Your AI Agent told the buyer." if told else "."))
    if no and res["why"] == "byhand":                    # your team's own request: nobody to ask, it just comes off
        _take_off(tenant_id, request_id, no, "")
    elif not no and qid:
        _carry_on(tenant_id, request_id, qid)
    return True, res["why"] if res["why"] not in ("", "byhand") else ""


def _draft(tenant_id: int, request_id: int, names: set) -> tuple:
    """(the draft's id, whether anything else is on it)."""
    conn, cur = _db()
    try:
        cur.execute("SELECT id, data FROM quotations WHERE tenant_id=%s AND request_id=%s AND status='draft' ORDER BY id DESC LIMIT 1",
                    (tenant_id, request_id))
        q = cur.fetchone()
        return (q["id"], any((x.get("name") or "").lower() not in names for x in q["data"].get("lines") or [])) if q else (None, False)
    finally:
        cur.close(); conn.close()


def _carry_on(tenant_id: int, request_id: int, qid: int):
    import quote_ai_send as QAS
    QAS.after_draft(tenant_id, qid, qr.get(tenant_id, request_id))


def _change(tenant_id: int, request_id: int, fn):
    """fn(request lines, draft lines) → both changed, in one go."""
    import quote_design as qd
    import quote_quotes as qq
    conn, cur = _db()
    try:
        cur.execute("SELECT lines FROM quote_requests WHERE id=%s AND tenant_id=%s FOR UPDATE", (request_id, tenant_id))
        r = cur.fetchone()
        cur.execute("""SELECT id, request_id, number, version, data, currency, sent_at, created_at FROM quotations
                        WHERE tenant_id=%s AND request_id=%s AND status='draft' ORDER BY id DESC LIMIT 1 FOR UPDATE""", (tenant_id, request_id))
        q = cur.fetchone()
        rl, d = [dict(x) for x in r["lines"]], json.loads(json.dumps(q["data"])) if q else {"lines": []}
        rl, d["lines"] = fn(rl, d.get("lines") or [])
        cur.execute("UPDATE quote_requests SET lines=%s, estimate=%s, updated_at=NOW() WHERE id=%s", (psycopg2.extras.Json(rl), qr.estimate(rl), request_id))
        if q:
            d.pop("approval", None); d.pop("ai_draft", None)
            total = qq.to_doc(tenant_id, {**q, "data": d}, qd.get(tenant_id), req={})["total"]
            cur.execute("UPDATE quotations SET data=%s, total=%s, updated_at=NOW() WHERE id=%s", (psycopg2.extras.Json(d), total, q["id"]))
        conn.commit()
    finally:
        conn.rollback(); cur.close(); conn.close()


def _price(tenant_id: int, request_id: int, pairs: list):
    """The product, now with a price, goes on the request and the draft in place of the unpriced line."""
    import quote_quotes as qq

    def fn(rl, dl):
        for row, p in pairs:
            low = row["name"].lower()
            for x in rl:
                if (x.get("name") or "").lower() == low:
                    x.update(qr.tier_amount(p, x.get("qty")), product_id=p["id"], name=p["name"], price=qr.list_price(p, x.get("qty")))
            i = next((i for i, x in enumerate(dl) if (x.get("name") or "").lower() == low), None)
            if i is not None:
                o = {k: v for k, v in dl[i].items() if k not in ("ai", "ai_suggest", "ai_suggest_why")}
                dl[i:i + 1] = qq.priced(dict(o, product_id=p["id"], name=p["name"], code=p.get("sku") or "", price=None, list_price=None), p)
        return rl, dl
    _change(tenant_id, request_id, fn)


def _take_off(tenant_id: int, request_id: int, items: list, words: str, via: str = "") -> bool:
    """The items your business doesn't offer come off; the rest goes on to approval. False = nothing is left."""
    names = {x["name"].lower() for x in items}
    qid, others = _draft(tenant_id, request_id, names)
    if not others:
        return False
    keep = lambda ls: [x for x in ls if (x.get("name") or "").lower() not in names]   # noqa: E731
    _change(tenant_id, request_id, lambda rl, dl: (keep(rl) or rl, keep(dl)))
    _set([x["id"] for x in items], status="out", words_enc=data_crypto.enc(words) if words else None)
    qr._qty_event(tenant_id, request_id, (f"The buyer answered ({via}): {words.rstrip('.')}. " if words else "")
                  + f"Your AI Agent took {_and([x['name'] for x in items])} off the quotation.")
    if qid:
        _carry_on(tenant_id, request_id, qid)
    return True


# ── 3. the buyer answers "a quotation without it?" ──────────────────────────

def _asked_buyer(tenant_id: int, lead_id: int) -> list:
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT x.* FROM quote_questions x JOIN quote_requests r ON r.id=x.request_id
                        WHERE x.tenant_id=%s AND r.lead_id=%s AND r.status='to_quote' AND x.status='no' ORDER BY x.id""", (tenant_id, lead_id))
        return [dict(r) for r in cur.fetchall()]
    finally:
        cur.close(); conn.close()


def offers(tenant_id: int, lead_id: int) -> list:
    """For the AI's reading of the buyer's next message."""
    return [f"{r['name']}: we told them we don't offer it and asked if they want the quotation without it (nothing was offered instead)"
            for r in (_asked_buyer(tenant_id, lead_id) if lead_id else [])]


def apply_answers(tenant_id: int, lead_id: int, channel: str, r: dict, source_key: str = "") -> list:
    """The reading's swap_answers about items we don't offer. Returns the names that came off."""
    import quote_unavailable as UN
    if not r.get("swap_answers") or not lead_id:
        return []
    asked = _asked_buyer(tenant_id, lead_id)
    via = qr.CHANNEL_WORDS.get(qr.AI_CHANNEL.get(channel), channel).lower()
    off = {}
    for a in r["swap_answers"]:
        row = next((x for x in asked if UN._flat(x["name"]) == UN._flat(a["product"])), None)
        if row and a.get("sure") and a["answer"] == "remove" and (not row["told_at"] or UN._said_after(tenant_id, source_key, a["words"], row["told_at"])):
            off.setdefault(row["request_id"], []).append((row, a["words"]))
    done = []
    for rid, xs in off.items():
        if _take_off(tenant_id, rid, [x for x, _ in xs], xs[0][1], via):
            done += [x["name"] for x, _ in xs]
    if done:
        r["items"] = [it for it in r.get("items") or [] if not any(qr._closeness(it.get("product"), {"name": n}) >= 1 for n in done)]
    return done


def keep_out(tenant_id: int, lead_id: int, items: list) -> list:
    """The whole chat is read again: what the buyer already agreed to leave out isn't put back on."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT x.name FROM quote_questions x JOIN quote_requests r ON r.id=x.request_id
                        WHERE x.tenant_id=%s AND r.lead_id=%s AND r.status IN ('to_quote','quote_sent') AND x.status='out'""", (tenant_id, lead_id))
        out = [x["name"] for x in cur.fetchall()]
    finally:
        cur.close(); conn.close()
    return [it for it in items if not any(qr._closeness(it.get("product"), {"name": n}) >= 0.8 for n in out)] if out else items
