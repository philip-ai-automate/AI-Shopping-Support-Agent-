"""POST /guardrail/check — the same fact check for text the AI Agent wrote
outside a chat (follow-ups). 10 Dec 2026, guardrail build (decision: one set
of rules for every channel, approved mock-up v1796915360-3772).

Checks only; never rewrites, never sends. Internal: Bearer PHIXTRA_INTERNAL_TOKEN.
"""
import os

import psycopg2.extras
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

import guardrail as G
from db import get_db_connection

router = APIRouter()


class _CheckReq(BaseModel):
    tenant_id: int
    text: str
    business_said: str = ""     # what the business already told this customer (quote, team notes, earlier replies)
    customer_said: str = ""     # the customer's own words (never evidence)


def _products_and_currency(tenant_id: int):
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT selling_currency FROM tenants WHERE id=%s", (tenant_id,))
        t = cur.fetchone() or {}
        cur.execute("""SELECT id, title, left(content, 600) AS content, price_min, price_max, currency, type
                         FROM documents WHERE tenant_id=%s AND type='product' AND title IS NOT NULL
                        ORDER BY (price_min IS NULL), updated_at DESC NULLS LAST LIMIT 300""", (tenant_id,))
        return [dict(r) for r in cur.fetchall()], (t.get("selling_currency") or "")
    finally:
        conn.close()


class _HoldReq(BaseModel):
    tenant_id: int
    text: str = ""


@router.post("/guardrail/hold-message")
def guardrail_hold_message(req: _HoldReq, authorization: str = Header(default="")):
    """The business's own hand-over message for now (team hours), in the customer's
    language: for a chat the AI Agent couldn't answer (23 Dec 2026)."""
    expected = os.getenv("PHIXTRA_INTERNAL_TOKEN", "")
    if not expected or authorization.removeprefix("Bearer ").strip() != expected:
        raise HTTPException(status_code=401, detail="Unauthorized")
    from main import _cb_settings
    return {"message": G.holding_message(req.text, _cb_settings(int(req.tenant_id)), tenant_id=int(req.tenant_id))}


class _NoAiReq(BaseModel):
    tenant_id: int
    channel: str                # whatsapp | messenger | email
    chat_key: str
    text: str = ""
    plan_only: bool = False     # AI switched off: only when the plan itself has no AI replies


@router.post("/guardrail/no-ai-message")
def guardrail_no_ai_message(req: _NoAiReq, authorization: str = Header(default="")):
    """No AI replies on the plan, or they have run out: the message to send now,
    or "" when this chat already had it (no_ai_notice.py, 23 Dec 2026)."""
    expected = os.getenv("PHIXTRA_INTERNAL_TOKEN", "")
    if not expected or authorization.removeprefix("Bearer ").strip() != expected:
        raise HTTPException(status_code=401, detail="Unauthorized")
    if req.channel not in ("whatsapp", "messenger", "email"):
        raise HTTPException(status_code=400, detail="Unknown channel")
    import no_ai_notice as N
    if req.plan_only and not N.plan_has_no_ai(req.tenant_id):
        return {"message": "", "applies": False}
    return {"message": N.message(req.tenant_id, req.channel, req.chat_key[:400], req.text), "applies": True}


@router.post("/guardrail/check")
def guardrail_check(req: _CheckReq, authorization: str = Header(default="")):
    expected = os.getenv("PHIXTRA_INTERNAL_TOKEN", "")
    if not expected or authorization.removeprefix("Bearer ").strip() != expected:
        raise HTTPException(status_code=401, detail="Unauthorized")
    __import__("ai_models").set_tenant(req.tenant_id)  # cache key + usage log (12 Dec 2026)
    import main as _m
    about = _m._ab_block(int(req.tenant_id))
    docs, currency = _products_and_currency(int(req.tenant_id))
    facts = G.Facts(about, "WHAT THE BUSINESS ALREADY TOLD THIS CUSTOMER:\n" + (req.business_said or "")[:6000],
                    docs, currency, int(req.tenant_id))
    # Follow-ups may say a member of staff will confirm something (their own rule).
    probs = G.code_check(req.text, facts, False, False, req.customer_said or "", True)
    ai_probs, usage, err = G.ai_check(req.text, (req.customer_said or "")[-3000:], facts, [], True)
    import fact_code as FC
    probs = FC.second(probs + (ai_probs or []), req.text, facts)      # doubts looked up in code (26 Dec 2026)
    try:
        G.log(tenant_id=int(req.tenant_id), session_id="followup", channel="followup", run_mode=G.mode(),
              outcome="passed" if not probs else "problems", statuses=[], draft=req.text, problems=probs,
              retry=None, retry_problems=None, final=req.text, handed_over=False, ms=0, calls=1, error=err or "")
    except Exception as e:
        print("⚠️ guardrail check log:", e)
    return {"ok": not probs, "problems": [{"quote": p.get("quote", "")[:300], "why": p.get("why", "")[:300]}
                                          for p in probs[:6]],
            "error": err or ""}


class _TestReq(BaseModel):
    tenant_id: int
    text: str


@router.post("/guardrail/test-reply")
def guardrail_test_reply(req: _TestReq, authorization: str = Header(default="")):
    """Admin > Fact check > Test a reply: every sentence through the code check only. No AI, nothing saved or sent."""
    expected = os.getenv("PHIXTRA_INTERNAL_TOKEN", "")
    if not expected or authorization.removeprefix("Bearer ").strip() != expected:
        raise HTTPException(status_code=401, detail="Unauthorized")
    import fact_code as FC, fact_rules as R, main as _m
    tid, text = int(req.tenant_id), (req.text or "")[:4000]
    ss = FC.sentences(text)[:40]
    _, currency = _products_and_currency(tid)
    docs = G.lookup_products(tid, ss)
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""SELECT id, title, left(content, 20000) AS content, type, NULL AS price_min, NULL AS price_max, NULL AS currency
                         FROM documents WHERE tenant_id=%s AND type IN ('page','post','store_info') ORDER BY (type='store_info') DESC LIMIT 200""", (tid,))
        docs += [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()
    own = ""
    try:
        import one_instruction as _one
        own = (_one.compose(tid, "") or {}).get("own_rules") or ""
    except Exception as e:
        print("⚠️ test reply rules:", e)
    facts = G.Facts(_m._ab_block(tid) or "", own, docs, currency, tid)
    out = []
    for s in ss:
        probs = FC.second(G.code_check(s, facts, False), s, facts)
        why = [p["why"] for p in probs]
        if not probs:
            same = R.same_words(tid, s)
            why = [f"This business confirmed that {a} means {b}." for a, b in same]
            pr, am = FC.pairs(s, facts), FC._amounts(s)
            if pr:
                why += [f"The price is right for {p[4].get('title')}." for p in pr[:3]]
            elif am:
                why.append("The amount is in this business's information.")
            elif FC.always_fine(s):
                why.append("It is on the Always fine list.")
            if not why:
                why = ["Nothing in it that the rules stop."]
        out.append({"text": s, "ok": not probs, "why": " ".join(why)})
    return {"sentences": out}


# ── Quote requests follow the AI Agent (11 Dec 2026) ──────────────────────
# Approved 11 Dec: a quote request is made only for what the AI Agent decided
# the business offers or could offer. Its reply check already labelled each
# item (offered / could fit / outside) in guardrail_log; where it didn't reply
# (AI off, a team member's own mailbox, an answer to the business's own email)
# the same item check runs here without a reply. Unknown is never "outside".
class _ItemsReq(BaseModel):
    tenant_id: int
    names: list            # the items AI Lead Qualification read from the customer
    message: str = ""      # the customer's words
    session_id: str = ""   # the chat / email thread the AI Agent replied in, if any
    since: str = ""        # the customer's message time (ISO): only a decision made after it counts


def _wkey(s: str) -> set:
    import re as _re
    ws = set()
    for w in _re.findall(r"[^\W\d_]{4,}", G._norm(s)):
        ws.add(w[:-1] if w.endswith("s") and len(w) > 4 else w)
    return ws


def _match_status(name: str, statuses: list):
    """The AI Agent's status for one item name, None = it didn't decide on it.
    Several matches: 'outside' only when all of them are outside."""
    n = G._norm(name)
    items = [st for st in statuses or [] if (st.get("kind") or "item") == "item" and G._norm(st.get("name"))]
    # The same name (or one inside the other) first; shared words only when nothing closer.
    found = [st.get("status") for st in items if n and (n == G._norm(st["name"]) or n in G._norm(st["name"])
                                                       or G._norm(st["name"]) in n)]
    if not found:
        found = [st.get("status") for st in items if n and (_wkey(n) & _wkey(st["name"]))]
    if not found:
        return None
    return "outside" if all(f == "outside" for f in found) else next(f for f in found if f != "outside")


def _reply_statuses(tenant_id: int, session_id: str, since: str) -> list:
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""SELECT statuses FROM guardrail_log
                        WHERE tenant_id=%s AND session_id=%s AND channel <> 'quote' AND created_at >= %s::timestamptz
                          AND outcome <> 'error' AND jsonb_array_length(COALESCE(statuses,'[]'::jsonb)) > 0
                        ORDER BY id DESC LIMIT 1""", (tenant_id, session_id[:120], since))
        r = cur.fetchone()
        return list(r["statuses"]) if r else []
    except Exception as e:
        conn.rollback()
        print("⚠️ quote items: reply decision:", e)
        return []
    finally:
        conn.close()


def _check_facts(tenant_id: int):
    """The business's own information, as the reply step uses it."""
    import main as _m
    from ai_default_instruction import default_instruction
    docs, currency = _products_and_currency(tenant_id)
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT name, selling_currency, system_prompt, web_system_prompt FROM tenants WHERE id=%s", (tenant_id,))
        t = cur.fetchone() or {}
        cur.execute("""SELECT id, title, left(content, 900) AS content, type FROM documents
                        WHERE tenant_id=%s AND type IN ('page','post','store_info') AND COALESCE(content,'') <> ''
                        ORDER BY (COALESCE(title,'') ILIKE '%%about%%') DESC, updated_at DESC NULLS LAST LIMIT 6""",
                    (tenant_id,))
        pages = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()
    own = (t.get("web_system_prompt") or "").strip() or (t.get("system_prompt") or "").strip()
    if own and own == default_instruction(t.get("name"), t.get("selling_currency")).strip():
        own = ""
    return G.Facts(_m._ab_block(tenant_id), own, docs + pages, currency, int(tenant_id)), docs + pages


@router.post("/guardrail/items")
def guardrail_items(req: _ItemsReq, authorization: str = Header(default="")):
    """→ {"mode", "items": {name: offered|could_fit|outside|not_written}, "source"}.
    Mode off: nothing is decided (quote requests work as before)."""
    expected = os.getenv("PHIXTRA_INTERNAL_TOKEN", "")
    if not expected or authorization.removeprefix("Bearer ").strip() != expected:
        raise HTTPException(status_code=401, detail="Unauthorized")
    __import__("ai_models").set_tenant(req.tenant_id)  # cache key + usage log (12 Dec 2026)
    mode = G.mode()
    names = [str(n).strip()[:120] for n in (req.names or []) if str(n or "").strip()]
    if mode == "off" or not names:
        return {"mode": mode, "items": {}, "source": ""}
    tid = int(req.tenant_id)
    import time as _t
    t0 = _t.time()
    out, source, calls, err = {}, [], 0, ""
    if req.session_id and req.since:
        sts = _reply_statuses(tid, req.session_id, req.since)
        if not sts:
            _t.sleep(1.5)     # the reply's log is saved in the background a moment after the reply
            sts = _reply_statuses(tid, req.session_id, req.since)
        for n in names:
            st = _match_status(n, sts)
            if st:
                out[n] = st
        if out:
            source.append("reply")
    missing = [n for n in names if n not in out]
    if missing:
        try:
            facts, docs = _check_facts(tid)
            facts.add_products(G.lookup_products(tid, missing))       # every product that fits these names (26 Dec 2026)
            docs = facts.products + facts.website
            _r, rel, items, _u = G.understand((req.message or "")[-30000:], [], docs, facts, ask_about=missing)
            calls += 1
            sts = G.verify(items, facts, tid, rel)
            for n in missing:
                out[n] = _match_status(n, sts) or "could_fit"   # no decision is never "outside"
            source.append("check")
        except Exception as e:
            err = str(e)[:300]
            print("⚠️ quote items check:", e)
            for n in missing:
                out[n] = "could_fit"
    outside = [n for n, v in out.items() if v == "outside"]
    try:
        G.log(tid, req.session_id or "quote", "quote", mode, "outside" if outside else "kept",
              [{"name": n, "kind": "item", "status": v} for n, v in out.items()], "", [], None, None, "",
              False, int((_t.time() - t0) * 1000), calls, err)
    except Exception as e:
        print("⚠️ quote items log:", e)
    return {"mode": mode, "items": out, "source": "+".join(source)}


# ── About your business: drafts from the website (decision 6, 10 Dec 2026) ──
class _DraftReq(BaseModel):
    tenant_id: int
    fields: dict      # field name → what it is, e.g. {"what": "What the business does"}


_TEXT_FIELDS = ("what", "dl", "del", "pay_other", "addr", "payment_terms", "lead", "moq", "rt", "book")
_PRIORITY = ("about", "hours", "opening", "location", "find-us", "delivery", "shipping", "payment", "terms", "faq", "contact", "service", "who-we", "company")


@router.post("/about/draft")
def about_draft(req: _DraftReq, authorization: str = Header(default="")):
    """Drafts for empty About answers, only from the business's own website
    pages. Nothing is saved here: the owner checks and saves (decision 6)."""
    expected = os.getenv("PHIXTRA_INTERNAL_TOKEN", "")
    if not expected or authorization.removeprefix("Bearer ").strip() != expected:
        raise HTTPException(status_code=401, detail="Unauthorized")
    __import__("ai_models").set_tenant(req.tenant_id)  # cache key + usage log (12 Dec 2026)
    fields = {k: str(v)[:160] for k, v in (req.fields or {}).items() if k in _TEXT_FIELDS}
    want_faqs = "faqs" in (req.fields or {})
    want_hours = "hours" in (req.fields or {})
    if not fields and not want_faqs and not want_hours:
        return {"drafts": {}}
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""SELECT w.url, d.content FROM website_pages w JOIN documents d ON d.id = w.doc_id AND d.tenant_id = w.tenant_id
                        WHERE w.tenant_id=%s AND w.status='read' AND COALESCE(d.content,'') <> ''""", (req.tenant_id,))
        pages = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()
    if not pages:
        return {"drafts": {}}
    pages.sort(key=lambda p: (not any(k in p["url"].lower() for k in _PRIORITY), len(p["url"])))
    text, used = "", 0
    for p in pages:
        chunk = f"\n\n=== PAGE {p['url']} ===\n{p['content'][:5000]}"
        if used + len(chunk) > 24000:
            break
        text += chunk; used += len(chunk)
    props = {k: {"type": "object", "additionalProperties": False, "required": ["text", "quote"],
                  "properties": {"text": {"type": "string"}, "quote": {"type": "string"}}} for k in fields}
    extra = ""
    if want_faqs:
        # 11 Dec 2026 (Set up your AI Agent): questions customers ask, answered on the website.
        props["faqs"] = {"type": "array", "items": {"type": "object", "additionalProperties": False,
                         "required": ["q", "a", "quote"], "properties": {"q": {"type": "string"}, "a": {"type": "string"},
                                                                         "quote": {"type": "string"}}}}
        extra += ("\n- faqs: up to 5 questions customers commonly ask that the pages clearly answer (an FAQ page "
                  "first). q: the question, a: the answer in 1-2 sentences, quote: a sentence copied word for word "
                  "from the pages that supports the answer. [] when there are none.")
    if want_hours:
        # Only when the website lists them: hours are never invented.
        props["hours"] = {"type": "object", "additionalProperties": False, "required": ["days", "quote"],
                          "properties": {"quote": {"type": "string"}, "days": {"type": "array", "items": {
                              "type": "object", "additionalProperties": False, "required": ["on", "from", "to"],
                              "properties": {"on": {"type": "boolean"}, "from": {"type": "string"},
                                             "to": {"type": "string"}}}}}}
        extra += ("\n- hours: the business's opening or office hours, ONLY if the pages list them. days: exactly 7 "
                  "items Monday to Sunday, from/to as HH:MM 24-hour, on=false for closed days. quote: the words "
                  "copied from the pages. If the pages don't list hours: days [] and quote ''.")
    schema = {"name": "about_draft", "strict": True, "schema": {
        "type": "object", "additionalProperties": False, "required": list(props), "properties": props}}
    prompt = (
        "Draft short answers for a business's own information page, ONLY from its website pages below. For each "
        "field write 1-3 plain sentences in the business's own terms (no marketing words, no 'we are the best'). "
        "If the pages don't clearly say it, leave text '' (never guess, never fill a gap). quote: one sentence "
        "copied word for word from the pages that supports the draft ('' when text is '').\n"
        "FIELDS:\n" + "\n".join(f"- {k}: {v}" for k, v in fields.items()) + extra + "\n\nWEBSITE PAGES:" + text)
    try:
        resp = G._client().chat.completions.create(**__import__("ai_models").cache_args("about_draft"),
            model=G._model("about_draft"), messages=[{"role": "user", "content": prompt}],
            max_completion_tokens=3000 if (want_faqs or want_hours) else 1500,
            reasoning_effort=os.getenv("GUARDRAIL_REASONING_EFFORT", "low"),
            response_format={"type": "json_schema", "json_schema": schema})
        __import__("ai_models").log_call("about_draft", resp)
        import json as _json
        out = _json.loads(resp.choices[0].message.content or "{}")
    except Exception as e:
        print("⚠️ about draft:", e)
        return {"drafts": {}, "error": "draft failed"}
    drafts = {}
    for k in fields:
        d = out.get(k) or {}
        t, q = (d.get("text") or "").strip(), (d.get("quote") or "").strip()
        # Kept only when its sentence really is on the website (the same check as replies).
        if t and q and G.quote_found(q, text):
            drafts[k] = t[:1500 if k == "what" else 500]
    if want_faqs:
        faqs = []
        for f in (out.get("faqs") or [])[:5]:
            q, a, qt = (f.get("q") or "").strip(), (f.get("a") or "").strip(), (f.get("quote") or "").strip()
            if q and a and qt and G.quote_found(qt, text):
                faqs.append({"q": q[:300], "a": a[:1200]})
        if faqs:
            drafts["faqs"] = faqs
    if want_hours:
        h = out.get("hours") or {}
        days, qt = h.get("days") or [], (h.get("quote") or "").strip()
        import re as _re
        okt = lambda t: bool(_re.match(r"^([01]\d|2[0-3]):[03]0$", t or ""))
        if len(days) == 7 and qt and G.quote_found(qt, text) and any(d.get("on") for d in days) \
                and all((not d.get("on")) or (okt(d.get("from")) and okt(d.get("to")) and d["from"] < d["to"]) for d in days):
            drafts["hours"] = [{"on": bool(d.get("on")), "from": d.get("from") if d.get("on") else "09:00",
                                "to": d.get("to") if d.get("on") else "17:30"} for d in days]
    return {"drafts": drafts}
