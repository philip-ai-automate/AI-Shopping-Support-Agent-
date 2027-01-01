"""
lead_qualify.py — AI Lead Qualification, Phase 1 (30 Oct 2026, approved
plan https://claude.ai/artifact/1yo1cNY9ac33GpMRnXvnCp, user: "go ahead
with Phase 1").

The AI decides who is a real buyer, on every channel:
  - New enquiry emails in a connected Outlook mailbox (mailbox_routes calls
    on_inbox_email for mail that isn't a campaign reply). Invoices,
    newsletters, colleagues etc. are skipped and never stored.
  - Replies to the business's emails (email_reply_actions.on_reply calls
    on_reply): interested / price / not now / not interested.
  - WhatsApp and website chats: a background check reads each conversation
    once the buyer pauses and saves what they said on the lead. The AI
    Sales Agent itself asks the missing questions (ai-backend lead_qualify_ai).

Seven things are collected (company, business type, requirement, quantity,
location, timeline, buying authority) and the lead gets a score out of 100
from six criteria, each worth the business's own points. Hot / Warm / Cold
bands are the business's own too (CRM › Pipeline Settings). Every AI
decision is logged with its reason and can be undone (lead_ai_decisions);
when the AI isn't sure, the lead goes in Check these (lead_check_items).
One buyer, one record: email, any way of writing the number, company
domain / name, open deal vs new requirement.

Only for businesses whose plan has the "crm.ai_qualification" tick (the
B2B plan) and PhiXtra's own account — same rule as Chat Translation.
"""
import json
import os
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone

import psycopg2.extras

from db import get_db_connection

FEATURE_KEY = "crm.ai_qualification"
AI_NAME = "AI"                      # "Qualified by AI" (approved wording)
PORTAL = os.getenv("PORTAL_BASE_URL", "https://portal.phixtra.com")

# The seven things the AI finds out (key, label shown in settings).
ASK_FIELDS = [("company", "company"), ("business_type", "business type"), ("requirement", "product"),
              ("quantity", "quantity"), ("delivery_country", "delivery country"), ("timeline", "timeline"),
              ("authority", "who decides")]
# Score criteria (key, label, default points).
CRITERIA = [("verified", "Verified business", 15), ("requirement", "Clear product requirement", 20),
            ("commercial", "Commercial quantity", 20), ("timeline", "Confirmed purchasing timeline", 20),
            ("authority", "Decision maker or purchasing authority", 15), ("location", "Delivery location confirmed", 10)]
# Which question each score criterion comes from: a question that isn't
# asked (switched off in settings) isn't scored either (2026-10-30 redesign).
CRITERION_ASK = {"verified": "company", "requirement": "requirement", "commercial": "quantity",
                 "timeline": "timeline", "authority": "authority", "location": "delivery_country"}
BUSINESS_TYPES = ["Wholesaler", "Distributor", "Retailer", "Reseller", "Manufacturer", "End user",
                  "Service business", "Other"]
INTENT_WORDS = {"full_rfq": "Full RFQ", "wants_talk": "Wants to talk", "price_request": "Price request",
                "question": "Enquiry", "not_now": "Not now", "not_interested": "Not interested",
                "auto_reply": "Auto-reply", "not_enquiry": "Not an enquiry"}
STRONG_INTENTS = ("full_rfq", "wants_talk", "price_request")
CHANNEL_WORDS = {"email": "email enquiry", "reply": "email reply", "whatsapp": "WhatsApp", "web": "website chat",
                 "messenger": "Messenger chat"}

DEFAULTS = {
    "enabled": True,
    "ask": [k for k, _ in ASK_FIELDS],
    "min_qty": 50, "min_value": 1000,
    "deliver_to": "",                 # blank = anywhere
    "hot_from": 75, "warm_from": 45,
    "points": {k: p for k, _, p in CRITERIA},
    "on_hot_qualify": True, "on_hot_alert": True,
    "read_inbox": True,
    "owner_rule": "inbox",            # inbox | turns | none
    # The business's own qualifying questions (2026-10-30): [{"id", "label",
    # "ask", "good_if", "points"}]. The AI asks them like the standard ones,
    # judges each answer against "good_if" and they count in the score.
    "questions": [],
    # Team members left out of "share in turn" (ids), e.g. a training account.
    "rotation_skip": [],
    # Who gets new leads from each mailbox (9 Dec 2026): {"sales@x.com": "turns" |
    # "owner:<id>" | "team:<id>"}. Missing = mailbox_rule()'s default.
    "mailbox_owner": {},
}
_OWNER_KEY = re.compile(r"^(owner|team):\d+$")
MAX_QUESTIONS = 8
_QID = re.compile(r"^q[a-z0-9]{4,12}$")


def new_question_id() -> str:
    import secrets
    return "q" + secrets.token_hex(4)

# Personal / free email domains: never "the same company".
_FREE_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "ymail.com", "hotmail.com", "hotmail.co.uk",
    "outlook.com", "live.com", "msn.com", "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com",
    "gmx.com", "gmx.de", "web.de", "mail.com", "yandex.com", "yandex.ru", "zoho.com", "qq.com", "163.com",
    "126.com", "rocketmail.com", "btinternet.com", "sky.com", "orange.fr", "free.fr", "laposte.net",
}
# Senders that are never a buyer writing in (platform notices, newsletters).
_SKIP_SENDER = re.compile(
    r"^(no-?reply|do-?not-?reply|donotreply|notifications?|notify|alerts?|newsletter|news|mailer|"
    r"mailer-daemon|postmaster|bounce[s]?|marketing|updates?|digest|billing|invoices?|receipts?|"
    r"accounts?-?payable|security|support-noreply)[@.+-]", re.I)
_SKIP_DOMAINS = re.compile(
    r"(^|\.)(linkedin\.com|facebookmail\.com|facebook\.com|google\.com|microsoft\.com|office\.com|"
    r"office365\.com|apple\.com|amazon\.[a-z.]+|paypal\.[a-z.]+|stripe\.com|zoho\.[a-z.]+|zeptomail\.[a-z.]+|"
    r"mailchimp\.com|sendgrid\.net|hubspot\.com|hubspotemail\.net|intuit\.com|xero\.com|quickbooks\.com|"
    r"slack\.com|zoom\.us|calendly\.com|canva\.com|github\.com|godaddy\.com|wordpress\.com|"
    r"cyberpanel\.net|meta\.com|whatsapp\.com|twitter\.com|x\.com|tiktok\.com|youtube\.com|"
    r"medium\.com|substack\.com|eventbrite\.[a-z.]+|prospeo\.io|openai\.com|anthropic\.com)$", re.I)


# ── who has it, and their settings ──────────────────────────────────────────

def _db():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


_tables_ok = False


def ensure_tables():
    global _tables_ok
    if _tables_ok:
        return
    conn, cur = _db()
    try:
        cur.execute("SET lock_timeout = '5s'")
        cur.execute("""CREATE TABLE IF NOT EXISTS lead_qual_settings (
                           tenant_id  INTEGER PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
                           settings   JSONB NOT NULL DEFAULT '{}'::jsonb,
                           since      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           rr_last    VARCHAR(64),
                           updated_by VARCHAR(200),
                           updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        cur.execute("""CREATE TABLE IF NOT EXISTS lead_ai_decisions (
                           id           BIGSERIAL PRIMARY KEY,
                           tenant_id    INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                           lead_id      INTEGER NOT NULL,
                           channel      VARCHAR(12),
                           intent       VARCHAR(20),
                           summary      TEXT,
                           reason       TEXT,
                           score        SMALLINT,
                           tier         VARCHAR(8),
                           before       JSONB,
                           created_lead BOOLEAN NOT NULL DEFAULT FALSE,
                           qualified    BOOLEAN NOT NULL DEFAULT FALSE,
                           created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           undone_at    TIMESTAMPTZ,
                           undone_by    VARCHAR(200))""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_lead_ai_decisions_lead ON lead_ai_decisions (lead_id, created_at DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_lead_ai_decisions_tenant ON lead_ai_decisions (tenant_id, created_at DESC)")
        cur.execute("""CREATE TABLE IF NOT EXISTS lead_check_items (
                           id            BIGSERIAL PRIMARY KEY,
                           tenant_id     INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                           lead_id       INTEGER NOT NULL,
                           other_lead_id INTEGER,
                           kind          VARCHAR(12) NOT NULL,
                           reason        TEXT,
                           status        VARCHAR(10) NOT NULL DEFAULT 'open',
                           created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           resolved_by   VARCHAR(200),
                           resolved_at   TIMESTAMPTZ)""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_lead_check_items_open ON lead_check_items (tenant_id) WHERE status='open'")
        # What has been read already: an email ("mail:<mailbox>:<message id>")
        # or a chat ("chat:<session id>", last message read + its lead).
        cur.execute("""CREATE TABLE IF NOT EXISTS lead_qual_sources (
                           tenant_id  INTEGER NOT NULL,
                           source_key TEXT NOT NULL,
                           lead_id    INTEGER,
                           last_seen  BIGINT,
                           verdict    VARCHAR(20),
                           updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           PRIMARY KEY (tenant_id, source_key))""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_lead_qual_sources_lead ON lead_qual_sources (lead_id)")
        conn.commit()
        _tables_ok = True
    except Exception as e:
        conn.rollback()
        print("⚠️ lead_qualify tables:", e)
    finally:
        cur.close(); conn.close()


def allowed(tenant_id) -> bool:
    if not tenant_id:
        return False
    try:
        import accounts_core
        if accounts_core.is_platform_tenant(tenant_id):
            return True
    except Exception:
        pass
    conn, cur = _db()
    try:
        cur.execute("""SELECT 1 FROM tenants t JOIN plan_feature_grants g ON g.plan_id = t.plan_id
                        WHERE t.id = %s AND g.feature_key = %s LIMIT 1""", (int(tenant_id), FEATURE_KEY))
        return cur.fetchone() is not None
    finally:
        cur.close(); conn.close()


def _clean_settings(raw: dict) -> dict:
    s = json.loads(json.dumps(DEFAULTS))
    raw = raw or {}
    for k in ("enabled", "on_hot_qualify", "on_hot_alert", "read_inbox"):
        if k in raw:
            s[k] = bool(raw[k])
    if isinstance(raw.get("ask"), list):
        s["ask"] = [k for k, _ in ASK_FIELDS if k in raw["ask"]]
    for k, lo, hi in (("min_qty", 0, 10_000_000), ("min_value", 0, 1_000_000_000),
                      ("hot_from", 1, 100), ("warm_from", 0, 99)):
        try:
            if raw.get(k) not in (None, ""):
                s[k] = max(lo, min(hi, int(float(raw[k]))))
        except (TypeError, ValueError):
            pass
    if s["warm_from"] >= s["hot_from"]:
        s["warm_from"] = max(0, s["hot_from"] - 1)
    if isinstance(raw.get("points"), dict):
        for k, _, _ in CRITERIA:
            try:
                if raw["points"].get(k) not in (None, ""):
                    s["points"][k] = max(0, min(100, int(float(raw["points"][k]))))
            except (TypeError, ValueError):
                pass
    if isinstance(raw.get("deliver_to"), str):
        s["deliver_to"] = re.sub(r"\s+", " ", raw["deliver_to"]).strip()[:4000]
    if raw.get("owner_rule") in ("inbox", "turns", "none"):
        s["owner_rule"] = raw["owner_rule"]
    if isinstance(raw.get("mailbox_owner"), dict):
        s["mailbox_owner"] = {str(k).strip().lower()[:255]: v for k, v in list(raw["mailbox_owner"].items())[:200]
                              if "@" in str(k) and (v == "turns" or _OWNER_KEY.match(str(v or "")))}
    if isinstance(raw.get("rotation_skip"), list):
        s["rotation_skip"] = sorted({int(x) for x in raw["rotation_skip"] if str(x).isdigit()})[:500]
    if isinstance(raw.get("questions"), list):
        qs, seen = [], set()
        for q in raw["questions"]:
            if not isinstance(q, dict):
                continue
            label = re.sub(r"\s+", " ", str(q.get("label") or "")).strip()[:40]
            ask = re.sub(r"\s+", " ", str(q.get("ask") or "")).strip()[:200]
            if not label and not ask:
                continue
            qid = str(q.get("id") or "")
            if not _QID.match(qid) or qid in seen:
                qid = new_question_id()
            seen.add(qid)
            try:
                pts = max(0, min(100, int(float(q.get("points") or 0))))
            except (TypeError, ValueError):
                pts = 0
            on = q.get("on", True)
            qs.append({"id": qid, "label": label or ask[:40], "ask": ask or label,
                       "good_if": re.sub(r"\s+", " ", str(q.get("good_if") or "")).strip()[:200], "points": pts,
                       "on": on is True or on in ("1", "true", "on")})
            if len(qs) >= MAX_QUESTIONS:
                break
        s["questions"] = qs
    return s


def settings(tenant_id) -> dict:
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT settings, since FROM lead_qual_settings WHERE tenant_id=%s", (int(tenant_id),))
        r = cur.fetchone()
        if not r:
            # First use: from now on (old mail is never turned into leads).
            cur.execute("""INSERT INTO lead_qual_settings (tenant_id) VALUES (%s) ON CONFLICT DO NOTHING""",
                        (int(tenant_id),))
            conn.commit()
            cur.execute("SELECT settings, since FROM lead_qual_settings WHERE tenant_id=%s", (int(tenant_id),))
            r = cur.fetchone()
    finally:
        cur.close(); conn.close()
    s = _clean_settings((r or {}).get("settings") or {})
    s["since"] = (r or {}).get("since")
    return s


def save_settings(tenant_id, raw: dict, by_label: str = "") -> dict:
    s = _clean_settings(raw)
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO lead_qual_settings (tenant_id, settings, updated_by, updated_at)
                       VALUES (%s, %s, %s, NOW())
                       ON CONFLICT (tenant_id) DO UPDATE SET settings=EXCLUDED.settings,
                              updated_by=EXCLUDED.updated_by, updated_at=NOW()""",
                    (int(tenant_id), psycopg2.extras.Json(s), (by_label or "")[:200]))
        conn.commit()
    finally:
        cur.close(); conn.close()
    return s


def quotes_only(tenant_id):
    """18 Dec 2026 (user): a business with Quotations and a product list but without
    AI Lead Qualification (not on its plan, or switched off) still gets a lead in
    PhiXtra CRM and a quotation request from its chats. Only that: no score-based
    move to the Sales Pipeline, no "Qualified by AI" alert, no lead follow-up, no own
    questions. Settings for the reader, or None. Never raises."""
    try:
        if active(tenant_id):
            return None
        import quote_requests
        if not quote_requests.allowed(tenant_id):
            return None
        conn, cur = _db()
        try:
            cur.execute("SELECT 1 FROM products WHERE tenant_id=%s AND is_active LIMIT 1", (int(tenant_id),))
            has = cur.fetchone() is not None
            if not has:
                cur.execute("SELECT 1 FROM documents WHERE tenant_id=%s AND type='product' LIMIT 1", (int(tenant_id),))
                has = cur.fetchone() is not None
        finally:
            cur.close(); conn.close()
        if not has:
            return None
        s = settings(tenant_id)
        s.update({"ask": [], "questions": [], "on_hot_qualify": False, "on_hot_alert": False, "quotes_only": True})
        return s
    except Exception as e:
        print("⚠️ lead_qualify.quotes_only:", e)
        return None


def reader_settings(tenant_id):
    """What the chat reader works with: AI Lead Qualification, or quotation requests only."""
    return active(tenant_id) or quotes_only(tenant_id)


def active(tenant_id):
    """Settings when the business has AI Lead Qualification and it is on, else None."""
    try:
        if not allowed(tenant_id):
            return None
        s = settings(tenant_id)
        return s if s["enabled"] else None
    except Exception as e:
        print("⚠️ lead_qualify.active:", e)
        return None


# ── the score ───────────────────────────────────────────────────────────────

def _filled(v) -> bool:
    return v is not None and str(v).strip() != ""


def checks_for(lead: dict) -> dict:
    """Each criterion met or not. The AI's judgement (qual_checks) counts
    first; a criterion it never judged follows the lead's own details."""
    ai = lead.get("qual_checks") or {}
    if isinstance(ai, str):
        try:
            ai = json.loads(ai)
        except ValueError:
            ai = {}
    fallback = {
        "verified": _filled(lead.get("website")),
        "requirement": _filled(lead.get("product_interest")),
        "commercial": _filled(lead.get("quantity")),
        "timeline": _filled(lead.get("purchase_timeline")) or lead.get("deadline_date") is not None,
        "authority": bool(lead.get("decision_maker_engaged")),
        "location": _filled(lead.get("delivery_country")),
    }
    return {k: (bool(ai[k]) if isinstance(ai.get(k), bool) else fallback[k]) for k, _, _ in CRITERIA}


def tier_for(score: int, s: dict) -> str:
    return "hot" if score >= s["hot_from"] else ("warm" if score >= s["warm_from"] else "cold")


def answers_for(lead: dict) -> dict:
    a = lead.get("qual_answers") or {}
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except ValueError:
            a = {}
    return a if isinstance(a, dict) else {}


def scored_points(s: dict) -> dict:
    """Points of each standard criterion that counts (its question is asked)."""
    return {k: (int(s["points"].get(k, 0)) if CRITERION_ASK[k] in s["ask"] else 0) for k, _, _ in CRITERIA}


def own_questions(s: dict) -> list:
    """The business's own questions that are switched on."""
    return [q for q in s.get("questions") or [] if q.get("on", True)]


def total_points(s: dict) -> int:
    return sum(scored_points(s).values()) + sum(int(q["points"]) for q in own_questions(s))


def score(lead: dict, s: dict) -> tuple:
    """(score, tier, breakdown) — breakdown lines for the lead page. The
    score is always out of 100: points got ÷ all points the business set."""
    met = checks_for(lead)
    ans = answers_for(lead)
    lines, got_all = [], 0
    sp = scored_points(s)
    for k, label, _ in CRITERIA:
        pts = sp[k]
        if not pts:
            continue
        got = pts if met[k] else 0
        got_all += got
        lines.append({"label": label, "points": got, "of": pts, "active": met[k]})
    for q in own_questions(s):
        ok = (ans.get(q["id"]) or {}).get("met") is True
        got = q["points"] if ok else 0
        got_all += got
        lines.append({"label": q["label"], "points": got, "of": q["points"], "active": ok,
                      "answer": (ans.get(q["id"]) or {}).get("answer")})
    tp = total_points(s)
    total = min(100, round(got_all * 100 / tp)) if tp else 0
    return total, tier_for(total, s), lines


def score_sql(s: dict, a: str = "mpl") -> str:
    """The same score in SQL (points are whole numbers from settings)."""
    def chk(key, fallback):
        return (f"COALESCE(CASE WHEN jsonb_typeof({a}.qual_checks->'{key}')='boolean' "
                f"THEN ({a}.qual_checks->>'{key}')::boolean END, {fallback})")
    p = scored_points(s)
    tp = total_points(s)
    if not tp:
        return "0"
    parts = [
        (p["verified"], chk("verified", f"COALESCE({a}.website,'')<>''")),
        (p["requirement"], chk("requirement", f"COALESCE({a}.product_interest,'')<>''")),
        (p["commercial"], chk("commercial", f"COALESCE({a}.quantity,'')<>''")),
        (p["timeline"], chk("timeline", f"(COALESCE({a}.purchase_timeline,'')<>'' OR {a}.deadline_date IS NOT NULL)")),
        (p["authority"], chk("authority", f"COALESCE({a}.decision_maker_engaged, FALSE)")),
        (p["location"], chk("location", f"COALESCE({a}.delivery_country,'')<>''")),
    ]
    for q in own_questions(s):
        if _QID.match(q["id"]):
            parts.append((int(q["points"]), f"(({a}.qual_answers->'{q['id']}'->>'met') = 'true')"))
    got = " + ".join(f"(CASE WHEN {c} THEN {n} ELSE 0 END)" for n, c in parts if n)
    return f"LEAST(100, ROUND(({got or '0'}) * 100.0 / {tp}))"


# ── the AI read ─────────────────────────────────────────────────────────────

def _ask(prompt: str, job: str = "lead_qualify") -> dict:
    import ai_designer as D, ai_models
    client = D._client("lead_qualify", "platform")
    resp = client.chat.completions.create(**__import__("ai_models").cache_args(job),
        model=ai_models.model(job, os.getenv("LEAD_QUALIFY_MODEL", D.TEXT_MODEL)),
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"})
    __import__("ai_models").log_call(job, resp)
    return json.loads(resp.choices[0].message.content or "{}")


def _products_for(products: list, text: str, room: int = 30000) -> tuple:
    """(names, all of them?): every product while there is room; else the ones that share words with the text first."""
    if sum(len(n) + 3 for n in products) <= room:
        return products, True
    stem = lambda w: w[:-1] if len(w) > 3 and w.endswith("s") else w          # noqa: E731
    words = lambda t: {stem(w) for w in re.findall(r"[^\W_]+", (t or "").lower())}    # noqa: E731
    want, out, used = words(text), [], 0
    for n in sorted(products, key=lambda n: -sum(1 if w.isdigit() else 2 for w in want & words(n))):
        used += len(n) + 3
        if used > room:
            break
        out.append(n)
    return out, False


def _business_context(tenant_id: int) -> dict:
    conn, cur = _db()
    try:
        cur.execute("""SELECT t.name, cp.sells, cp.trading_name, cp.reg_country
                         FROM tenants t LEFT JOIN company_profiles cp ON cp.tenant_id = t.id WHERE t.id=%s""",
                    (tenant_id,))
        t = cur.fetchone() or {}
        cur.execute("""SELECT name FROM products WHERE tenant_id=%s AND COALESCE(is_active, TRUE)
                        ORDER BY updated_at DESC NULLS LAST""", (tenant_id,))
        products = [r["name"] for r in cur.fetchall() if r["name"]]
    finally:
        cur.close(); conn.close()
    try:
        import selling_currency
        currency = selling_currency.tenant_currency(tenant_id)
    except Exception:
        currency = ""
    return {"name": t.get("trading_name") or t.get("name") or "the business", "sells": t.get("sells") or "",
            "country": t.get("reg_country") or "", "products": products, "currency": currency}


def read(tenant_id: int, kind: str, text: str, s: dict, known: dict = None, today: date = None) -> dict:
    """The AI's reading of one email / reply / chat. kind: email | reply | chat."""
    biz = _business_context(tenant_id)
    names, all_names = _products_for(biz["products"], text)
    today = today or date.today()
    what = {
        "email": "an email that arrived in the business's sales inbox",
        "reply": "a reply to an email the business sent to this lead",
        "chat": "a chat between a buyer and the business's AI sales agent (BUYER / AGENT lines)",
    }[kind]
    known_txt = ""
    if known:
        bits = {k: v for k, v in known.items() if _filled(v)}
        if bits:
            known_txt = "What the business already has on this buyer: " + json.dumps(bits, default=str) + "\n"
    own_q = own_questions(s)
    own_txt = ""
    if own_q:
        own_txt = ("\nThe business's own qualifying questions (answer each from the text; null = not answered):\n" +
                   "\n".join(f'- id "{q["id"]}": {q["ask"]}' + (f' — counts as a good answer if: {q["good_if"]}' if q["good_if"] else "")
                              for q in own_q) + "\n")
    # Autonomous RFQ Agent (17 Dec 2026): made-to-order products and their details.
    mto_txt = ""
    try:
        import rfq_agent
        mto_txt = rfq_agent.read_brief(tenant_id)
    except Exception as e:
        print("⚠️ lead_qualify rfq brief:", e)
    opt_txt = ""                 # store products with options (26 Dec 2026)
    try:
        import store_options
        opt_txt = store_options.for_reader(tenant_id, text)
    except Exception as e:
        print("⚠️ lead_qualify options:", e)
    rules = [f"A commercial quantity is at least {s['min_qty']} units or {s['min_value']} {biz['currency']} in value."]
    if s.get("deliver_to"):
        rules.append(f"The business delivers to: {s['deliver_to']}.")
    prompt = f"""You qualify sales leads for {biz['name']}, a business that sells to other businesses.
What they sell: {biz['sells'] or 'see the product list'}.
Products / services{'' if all_names else f" ({len(names)} of {len(biz['products'])}, the closest to the text)"}: {' | '.join(names) or 'not listed'}.
{' '.join(rules)}{mto_txt}
Today is {today.isoformat()}.{own_txt}

Below is {what}.
{known_txt}
Decide three things: is this a genuine potential customer (a real business or buyer, not a student,
competitor, job seeker, supplier, spam, newsletter, invoice, colleague or platform notice)? Is there a real
requirement the business can fulfil? Are they likely to buy (timeline, decision maker, asking for price/call)?

Use ONLY what is written. Never invent a value: unknown = null. Keep every value short, in English
(translate if the buyer wrote in another language), but keep company and person names as written.

Reply with JSON only:
{{
 "is_enquiry": true/false,       // a potential customer asking to buy / about products or services
 "intent": "full_rfq" | "wants_talk" | "price_request" | "question" | "not_now" | "not_interested" | "auto_reply" | "not_enquiry",
   // full_rfq = gives the product, quantity and where/when in one go; wants_talk = asks for a call/meeting/WhatsApp;
   // price_request = asks for a price or a quotation, OR says they want, need, order or would like to buy a product and
   //   how many ("i want 500 padlocks", "send me 20 rolls", "add 100 of the M8"), even when they never say "price" or
   //   "quote". In a chat this also holds when the product and the number came in different messages, or when they only
   //   answered the AGENT's questions about that order, and it stays so after a last "yes", "thanks" or "5 days".
   // question = only asks something (is it in stock, what size, do you deliver) and has not said they want to buy it;
   // not_now = interested later; not_interested = says no / already has a supplier
 "company": string|null, "contact_person": string|null, "job_title": string|null,
 "email": string|null, "phones": [strings written in the text, with + and country code if given],
 "website": string|null,
 "business_type": one of {json.dumps(BUSINESS_TYPES)} or null,
 "requirement": string|null,     // what products/services, with specs
 "quantity": string|null,        // e.g. "200 units", "5,000 boxes a month"
 "buyer_country": ISO 3166 two-letter code of where the buyer is | null,
 "buyer_city": string|null,
 "delivery_country": country name where delivery must happen | null,
 "timeline": string|null,        // when they intend to buy, e.g. "within 3 weeks"
 "deadline_date": "YYYY-MM-DD"|null,   // only if a date can be worked out from the timeline
 "authority": "decision_maker" | "purchasing" | "unknown",
 "checks": {{
   "verified": true/false,       // clearly a genuine business (company named, business email/website, real trade)
   "requirement": true/false,    // a clear product/service need the business can supply
   "commercial": true/false/null,// quantity meets the commercial quantity above (null = no quantity given)
   "timeline": true/false,       // a purchasing timeline is stated
   "authority": true/false,      // decision maker or purchasing person
   "location": true/false        // delivery location given{' and within where the business delivers' if s.get('deliver_to') else ''}
 }},
 "follow_up_date": "YYYY-MM-DD"|null,  // for not_now: when they said to come back
 "not_fit_reason": string|null,        // for not_interested: their reason in a few words
 "new_requirement": true/false,        // known buyer asking for something different from what the business already has on them
 "answers": {{ "<question id>": {{"answer": "their answer in a few words" | null, "met": true/false/null}} }},  // the business's own questions only
 "items": [ {{"product": string, "qty": number|null, "unit": string|null, "note": string|null}} ],
   // ONLY when they ask for prices / a quotation for specific products, or say they want to buy or order them: one entry
   //   per product they named. Not a product they only asked a general question about, and not one they no longer want.
   //   A product from the customer's photo: only once the AGENT and the BUYER have settled which product it is.
   // product = the exact name from the business's product list when it is clearly that product, else what they asked for
   //   TRANSLATED INTO ENGLISH (e.g. "kompostierbare Strohhalme" → "compostable straws").
   // An extra they want on a product that isn't one of that product's own details (e.g. a logo stamped on it) = an entry of its own.
   // qty = the number they gave for it; unit = the unit in English ("cases", "boxes", "packs", "kg"); note = size/colour/spec they added, in English.
   // In a chat, list everything they asked a price for or want to buy in the WHOLE conversation. One entry per product:
   // when they change a quantity, the latest wins; when they ask for more on top, give the total (500, then "300 more" = 800);
   // when the AGENT is still asking whether they want more or instead, keep the earlier quantity. Otherwise [].{(chr(10) + '''   // These products come in options. Add "option" to their entry: the option the buyer chose, copied exactly from the
   // product's list below; null when they didn't say which, or when what they said fits more than one. Never guess, never
   // take the cheapest. Two options of one product = two entries. In a chat, their latest choice wins.
''' + opt_txt) if opt_txt else ''}{'''
   // Made-to-order products: also "details" as explained above.''' if mto_txt else ''}{'''
 "rfq_summary": string|null,     // made-to-order requests only, as explained above''' if mto_txt else ''}
 "quote_answer": "accept" | "change" | "decline" | "question" | null,
   // ONLY when "quotation_sent" is in what the business already has, and only about THAT quotation:
   // accept = clearly accepts it / places the order; change = asks for a different price, quantity, product or terms;
   // decline = says no (too expensive, bought elsewhere, no longer needed); question = asks about it without deciding;
   // null = not about the quotation (or no quotation_sent). In a chat, judge the buyer's LATEST messages.
 "qty_changes": [ {{"product": string, "qty": number|null, "sure": true/false, "words": string}} ],
   // ONLY when "quote_items_now" is in what the business already has: the buyer's LATEST messages change HOW MANY they
   // want of a product on that list. product = its name copied exactly from that list; qty = the new TOTAL for it
   // ("add 100 more" to 600 = 700); words = the buyer's EXACT words that say it (copied, not translated).
   // sure = true only when it is clear which product, and the new total, and that they want it. false when any of these
   // is not clear (e.g. "maybe 300", "can we do less?", a number that could be for more than one product): qty = the
   // likely total, or null. Only asking what another quantity would cost, or a separate new order = no entry.
   // A change the AGENT has already confirmed with the new total = no entry. Else [].
 "swap_answers": [ {{"product": string, "answer": "swap"|"remove"|"unclear", "qty": number|null, "sure": true/false, "words": string}} ],
   // ONLY when "no_longer_available" is in what the business already has and the buyer answers it in their LATEST
   // messages, one entry for each product they answer about: product = the unavailable product's name copied exactly
   // from that list; swap = they want the product we offered instead; remove = they want the quotation without it
   // (also when nothing was offered and they agree). A plain "yes" to an offered product = swap; a plain "no thanks" to
   // it = unclear, unless they also say to go on without it. unclear = anything else about it (another product, a
   // question, not sure). qty = how many of the offered product, only when they give a number in the answer ("yes, but only
   500"), else null. words = the buyer's EXACT words of the answer (copied, not translated). sure = true only when
   // it is clear. A message about something else = no entry. Else [].
 "quote_po": string|null,        // their order / PO number if they gave one when accepting
 "quote_detail": string|null,    // in English, short: what change they want / why they declined / their question,
                                 // keeping their EXACT figures (e.g. "£29 a case for 150 cases instead of 100")
 "deliver_to": string|null,      // the delivery place they gave (city, country or address) for this order
 "needed_by": "YYYY-MM-DD"|null, // the date they need it by, only if it can be worked out
 "quote_extras": {{"delivery_term": string|null, "currency": string|null, "documents": string|null, "certificates": string|null,
                  "sample": string|null, "payment_terms": string|null, "earlier_price": string|null}},
   // ONLY what the BUYER said about the quotation they want, short, keeping their exact figures and codes; null = not said.
   // delivery_term = e.g. "FOB Lagos", "CIF", "they collect"; currency = the currency they want the quotation in;
   // documents = papers they need with it (e.g. "commercial invoice, packing list"); certificates = e.g. "ISO 9001, CE";
   // sample = a sample they want first; payment_terms = terms they asked for (e.g. "30 days"); earlier_price = a price they
   // say they had before, with the product. Never what the AGENT said, and never a guess.
 "company_answer": "yes" | "no" | null,
   // ONLY when the business asked them whether they are with a named company ("Are you with X? We already work
   // with Y there.") and they answered it in their LATEST messages: yes = they are with that company; no = they
   // are not. null otherwise. Never guess.
 "company_answer_words": string|null,  // the buyer's EXACT words of that answer (copied), else null
 "move": "lost" | "dropped" | "not_fit" | null,
   // ONLY when the buyer CLEARLY says it in their LATEST messages: lost = they chose another supplier / bought
   // elsewhere; dropped = their project or need was cancelled; not_fit = they can't buy from this business (e.g. they
   // only buy from local or approved suppliers, or are outside the area served). null otherwise. Never guess.
 "move_words": string|null,      // the buyer's EXACT words that say it (copied, not translated), else null
 "interest": "up" | "down" | null,
   // Compared with before, in the buyer's LATEST messages: up = clearly more interested (asks for details, a quote,
   // wants to go ahead); down = clearly less interested (not a priority now, postponed, cooling off). null = no change
   // or not clear. Never guess.
 "interest_words": string|null,  // the buyer's EXACT words that show it (copied, not translated), else null
 "reason": "one short plain sentence: why you decided this (what they want, how much, where, when, what is missing)",
 "confidence": number 0-1
}}

TEXT:
\"\"\"{(text or '')[:60000]}\"\"\""""
    out = _ask(prompt)
    if not isinstance(out, dict):
        return {}
    # The AI's answer is checked before anything is saved: text fields are
    # text (a number like 200 becomes "200"), phones a list, confidence a number.
    for k in ("company", "contact_person", "job_title", "email", "website", "requirement", "quantity",
              "buyer_country", "buyer_city", "delivery_country", "timeline", "deadline_date",
              "follow_up_date", "not_fit_reason", "reason", "authority", "business_type", "interest_words", "move_words", "company_answer_words"):
        v = out.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = str(v)
        elif not isinstance(v, str):
            out[k] = None
        else:
            out[k] = v.strip() or None
    ph = out.get("phones")
    if isinstance(ph, str):
        ph = [ph]
    out["phones"] = [str(p) for p in (ph if isinstance(ph, list) else []) if isinstance(p, (str, int))][:5]
    try:
        out["confidence"] = float(out.get("confidence"))
    except (TypeError, ValueError):
        out["confidence"] = None
    ids = {q["id"] for q in own_q}
    ans = {}
    for qid, v in (out.get("answers") if isinstance(out.get("answers"), dict) else {}).items():
        if qid in ids and isinstance(v, dict):
            a = v.get("answer")
            a = str(a).strip()[:300] if isinstance(a, (str, int, float)) and not isinstance(a, bool) and str(a).strip() else None
            m = v.get("met") if isinstance(v.get("met"), bool) else None
            if a or m is not None:
                ans[qid] = {"answer": a, "met": m}
    out["answers"] = ans
    items = []
    for it in (out.get("items") if isinstance(out.get("items"), list) else []):
        if not isinstance(it, dict):
            continue
        name = it.get("product")
        if not isinstance(name, str) or not name.strip():
            continue
        q = it.get("qty")
        try:
            q = float(str(q).replace(",", "")) if q not in (None, "") and not isinstance(q, bool) else None
            q = q if q is not None and 0 <= q <= 1e9 else None
        except (TypeError, ValueError):
            q = None
        item = {"product": re.sub(r"\s+", " ", name).strip()[:300], "qty": q,
                "unit": str(it.get("unit")).strip()[:40] if isinstance(it.get("unit"), str) else None,
                "note": str(it.get("note")).strip()[:300] if isinstance(it.get("note"), str) else None}
        if opt_txt and isinstance(it.get("option"), str) and it["option"].strip().lower() not in ("", "null", "none", "unknown"):
            item["option"] = re.sub(r"\s+", " ", it["option"]).strip()[:200]
        det = it.get("details")
        if mto_txt and isinstance(det, dict):
            # RFQ Agent: the customer's answers, as short text
            item["details"] = {re.sub(r"\s+", " ", str(k)).strip()[:80]: re.sub(r"\s+", " ", str(v)).strip()[:300]
                               for k, v in list(det.items())[:25]
                               if str(k).strip() and v not in (None, "", [], {}) and not isinstance(v, bool)
                               and str(v).strip().lower() not in ("null", "none", "unknown")}
        items.append(item)
    out["items"] = items
    rs = out.get("rfq_summary")
    out["rfq_summary"] = re.sub(r"\s+", " ", rs).strip()[:80] if mto_txt and isinstance(rs, str) and rs.strip() else None
    for k in ("deliver_to", "needed_by", "quote_po", "quote_detail"):
        v = out.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            v = str(v)
        out[k] = v.strip()[:300] if isinstance(v, str) and v.strip() else None
    if out.get("needed_by") and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", out["needed_by"]):
        out["needed_by"] = None
    import quote_extras
    out["quote_extras"] = quote_extras.clean(out.get("quote_extras"))
    qa = out.get("quote_answer")
    out["quote_answer"] = qa if qa in ("accept", "change", "decline", "question") and known and known.get("quotation_sent") else None
    # A changed quantity (25 Dec 2026): only with the buyer's own words, found in the text.
    flat = lambda v: re.sub(r"\W+", " ", str(v or "").lower()).strip()    # noqa: E731
    chg = []
    for c in (out.get("qty_changes") if isinstance(out.get("qty_changes"), list) and known and known.get("quote_items_now") else [])[:50]:
        if not isinstance(c, dict) or not flat(c.get("product")) or not flat(c.get("words")) or flat(c["words"]) not in flat(text):
            continue
        try:
            n = float(str(c.get("qty")).replace(",", "")) if not isinstance(c.get("qty"), bool) else None
            n = n if n is not None and 0 < n <= 1e9 else None
        except (TypeError, ValueError):
            n = None
        chg.append({"product": str(c["product"]).strip()[:300], "qty": n, "sure": c.get("sure") is True and n is not None,
                    "words": str(c["words"]).strip()[:300]})
    out["qty_changes"] = chg
    # The answer about a product that is no longer available (25 Dec 2026): the same.
    ans = []
    for c in (out.get("swap_answers") if isinstance(out.get("swap_answers"), list) and known and known.get("no_longer_available") else [])[:20]:
        if isinstance(c, dict) and c.get("answer") in ("swap", "remove", "unclear") and flat(c.get("product")) and flat(c.get("words")) \
                and flat(c["words"]) in flat(text):
            try:
                n = float(str(c.get("qty")).replace(",", "")) if not isinstance(c.get("qty"), bool) else None
                n = n if n is not None and 0 < n <= 1e9 else None
            except (TypeError, ValueError):
                n = None
            ans.append({"product": str(c["product"]).strip()[:300], "answer": c["answer"], "qty": n, "sure": c.get("sure") is True,
                        "words": str(c["words"]).strip()[:300]})
    out["swap_answers"] = ans
    out["is_enquiry"] = out.get("is_enquiry") is True
    out["new_requirement"] = out.get("new_requirement") is True
    out["intent"] = out.get("intent") if out.get("intent") in INTENT_WORDS else (
        "question" if out.get("is_enquiry") else "not_enquiry")
    if out.get("business_type") not in BUSINESS_TYPES:
        out["business_type"] = None
    out["checks"] = {k: v for k, v in (out.get("checks") or {}).items()
                     if k in dict((c, 1) for c, _, _ in CRITERIA) and isinstance(v, bool)}
    return out


# ── one buyer, one record ───────────────────────────────────────────────────

def _digits(v) -> str:
    return re.sub(r"\D", "", v or "")


def _norm_phones(phones, region: str = None) -> list:
    """Numbers as +<country><number>. Written without + they are read as the
    buyer's own country's; with no country known they are never guessed."""
    import phonenumbers
    out = []
    for p in phones or []:
        p = str(p).strip()
        try:
            n = phonenumbers.parse(p, (region or "").upper() or None) if not p.startswith("+") else phonenumbers.parse(p, None)
        except phonenumbers.NumberParseException:
            if _digits(p) and not p.startswith("+") and len(_digits(p)) >= 11:
                try:
                    n = phonenumbers.parse("+" + _digits(p), None)    # e.g. 2348031234567
                except phonenumbers.NumberParseException:
                    continue
            else:
                continue
        if phonenumbers.is_valid_number(n):
            e = phonenumbers.format_number(n, phonenumbers.PhoneNumberFormat.E164)
            if e not in out:
                out.append(e)
    return out


def _domain(email: str) -> str:
    e = (email or "").strip().lower()
    return e.split("@", 1)[1] if "@" in e else ""


def _site_domain(url: str) -> str:
    u = re.sub(r"^https?://", "", (url or "").strip().lower())
    return re.sub(r"^www\.", "", u.split("/")[0])


_LEAD_COLS = """id, tenant_id, customer_name, contact_person, phone, whatsapp_number, email, other_emails, website,
                notes, product_interest, business_type, quantity, delivery_country, purchase_timeline, deadline_date,
                decision_maker_engaged, addr_country, addr_city, qual_checks, qual_answers, qual_by, qual_reason, qual_at,
                is_opportunity, stage, outcome, dropped_at, dropped_reason, assigned_key, assigned_to,
                wa_contact_id, company_id, source, created_at"""


def find_buyer(cur, tenant_id: int, emails=(), phones=(), company: str = None, website: str = None) -> dict:
    """{"lead": the buyer's latest lead or None, "how": what matched,
        "company_lead": a lead at the same company (new person) or None,
        "unsure": a possible match the AI must not merge by guessing}."""
    emails = [e.strip().lower() for e in emails if e and "@" in e]
    keys = [d[-9:] for d in (_digits(p) for p in phones) if len(d) >= 7]
    order = "ORDER BY (dropped_at IS NULL) DESC, updated_at DESC NULLS LAST, id DESC LIMIT 1"
    if emails:
        cur.execute(f"""SELECT {_LEAD_COLS} FROM merchant_pipeline_leads
                        WHERE tenant_id=%s AND (lower(email) = ANY(%s)
                              OR string_to_array(lower(COALESCE(other_emails,'')), ', ') && %s::text[]) {order}""",
                    (tenant_id, emails, emails))
        r = cur.fetchone()
        if r:
            return {"lead": r, "how": "email"}
    for k in keys:
        cur.execute(f"""SELECT {_LEAD_COLS} FROM merchant_pipeline_leads
                        WHERE tenant_id=%s AND (right(regexp_replace(COALESCE(whatsapp_number,''),'\\D','','g'),9)=%s
                              OR right(regexp_replace(COALESCE(phone,''),'\\D','','g'),9)=%s) {order}""",
                    (tenant_id, k, k))
        r = cur.fetchone()
        if r:
            return {"lead": r, "how": "number"}
    # Same company: the email's company domain or the website.
    doms = {d for d in (_domain(e) for e in emails) if d and d not in _FREE_DOMAINS}
    if website and _site_domain(website):
        doms.add(_site_domain(website))
    for d in doms:
        cur.execute(f"""SELECT {_LEAD_COLS} FROM merchant_pipeline_leads
                        WHERE tenant_id=%s AND (lower(email) LIKE %s OR lower(COALESCE(other_emails,'')) LIKE %s
                              OR regexp_replace(lower(COALESCE(website,'')), '^https?://(www\\.)?', '') LIKE %s) {order}""",
                    (tenant_id, f"%@{d}", f"%@{d}%", f"{d}%"))
        r = cur.fetchone()
        if r:
            return {"lead": None, "how": "company", "company_lead": r}
    # Same company name but nothing else in common: never merged by guessing.
    if company and len(company.strip()) >= 3:
        cur.execute(f"""SELECT {_LEAD_COLS} FROM merchant_pipeline_leads
                        WHERE tenant_id=%s AND lower(customer_name)=lower(%s) {order}""", (tenant_id, company.strip()))
        r = cur.fetchone()
        if r:
            return {"lead": None, "how": "unsure", "unsure": r}
    return {"lead": None, "how": None}


# ── what the AI does with its reading ───────────────────────────────────────

def _is_open(lead) -> bool:
    return lead and lead.get("dropped_at") is None and not lead.get("outcome")


def _stage_history(cur, lead_id, from_stage, to_stage, notes):
    cur.execute("""INSERT INTO merchant_pipeline_stage_history (lead_id, from_stage, to_stage, changed_by, notes)
                   VALUES (%s,%s,%s,%s,%s)""", (lead_id, from_stage, to_stage, AI_NAME, (notes or "")[:2000]))


def mailbox_rule(s: dict, mb: dict) -> str:
    """Who gets new leads from this mailbox: "turns" or a person's key.
    The business's choice on the page; else a shared mailbox, or one the
    business owner connected, takes turns, and a person's own mailbox
    gives its leads to that person (user, 9 Dec 2026)."""
    email = (mb.get("email") or "").strip().lower()
    chosen = (s.get("mailbox_owner") or {}).get(email)
    if chosen:
        return chosen
    key = mb.get("owner_key") or ""
    if mb.get("shared") or key.startswith("owner:") or not _OWNER_KEY.match(key):
        return "turns"
    return key


def _person(cur, tenant_id: int, key: str):
    """(key, name) of an owner or active team member, or None."""
    kind, _, pid = key.partition(":")
    if kind == "team":
        cur.execute("SELECT name FROM team_members WHERE id=%s AND tenant_id=%s AND is_active", (int(pid), tenant_id))
        r = cur.fetchone()
        return (key, r["name"]) if r else None
    cur.execute("SELECT first_name FROM customers WHERE id=%s AND tenant_id=%s", (int(pid), tenant_id))
    r = cur.fetchone()
    return (key, (r["first_name"] or "").strip() or "Owner") if r else None   # as _current_actor names the owner


def _pick_owner(cur, tenant_id: int, s: dict, inbox_owner: tuple = None, mailbox: dict = None):
    """(key, label) for a lead nobody owns, by the business's rule."""
    if s["owner_rule"] == "none":
        return None
    if s["owner_rule"] == "inbox" and mailbox:
        rule = mailbox_rule(s, mailbox)
        if rule != "turns":
            who = _person(cur, tenant_id, rule)
            if who:
                return who
    elif s["owner_rule"] == "inbox" and inbox_owner and inbox_owner[0]:
        return inbox_owner
    if s["owner_rule"] in ("inbox", "turns"):
        cur.execute("""SELECT tm.id, tm.name FROM team_members tm
                         LEFT JOIN tenant_roles r ON r.id = tm.role_id AND r.tenant_id = tm.tenant_id
                        WHERE tm.tenant_id=%s AND tm.is_active
                          AND (r.permissions->>'leads.page') IN ('true', '1')
                        ORDER BY tm.id""", (tenant_id,))
        skip = set(s.get("rotation_skip") or [])
        team = [(f"team:{r['id']}", r["name"]) for r in cur.fetchall() if r["id"] not in skip]
        if not team:
            return None
        cur.execute("SELECT rr_last FROM lead_qual_settings WHERE tenant_id=%s FOR UPDATE", (tenant_id,))
        last = (cur.fetchone() or {}).get("rr_last")
        keys = [k for k, _ in team]
        nxt = team[(keys.index(last) + 1) % len(team)] if last in keys else team[0]
        cur.execute("UPDATE lead_qual_settings SET rr_last=%s WHERE tenant_id=%s", (nxt[0], tenant_id))
        return nxt
    return None


def _create_lead(cur, tenant_id: int, r: dict, channel: str, ctx: dict, like: dict = None) -> int:
    """A new lead from what the buyer wrote (like = a lead of the same buyer
    or company, whose contact / company it joins)."""
    email = (ctx.get("email") or r.get("email") or "").strip().lower() or None
    wa = _digits(ctx.get("wa_number")) or None
    phones = [p for p in (r.get("phones") or []) if len(_digits(p)) >= 7]
    phone = None
    if phones and not (wa and _digits(phones[0])[-9:] == wa[-9:]):
        phone = phones[0]
    company = (r.get("company") or "").strip() or None
    person = (r.get("contact_person") or ctx.get("name") or "").strip() or None
    if like and not company:
        company = like.get("customer_name")
    name = company or person or email or (f"+{wa}" if wa else "New enquiry")
    source = {"email": "email", "reply": "email", "whatsapp": "whatsapp", "web": "website", "messenger": "messenger"}[channel]
    cur.execute("""INSERT INTO merchant_pipeline_leads
                     (tenant_id, customer_name, contact_person, email, phone, whatsapp_number, website,
                      addr_country, addr_city, stage, contact_channel, source, wa_contact_id, company_id, notes)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'new_lead',%s,%s,%s,%s,%s) RETURNING id""",
                (tenant_id, name[:300], (person or "")[:200] or None, email, phone, wa,
                 (r.get("website") or "")[:300] or None,
                 (r.get("buyer_country") or "")[:2].upper() or None, (r.get("buyer_city") or "")[:100] or None,
                 "email" if source == "email" else ("whatsapp" if source == "whatsapp" else None), source,
                 None, (like or {}).get("company_id"),
                 (f"Job title: {r['job_title']}" if r.get("job_title") else None)))
    lead_id = cur.fetchone()["id"]
    _stage_history(cur, lead_id, None, "new_lead", f"Created by AI from a {CHANNEL_WORDS[channel]}")
    return lead_id


def _fill(cur, lead: dict, r: dict, staff_owned: bool) -> dict:
    """Save what the AI found on the lead. Never overwrites what a person
    typed; the AI's own earlier answers are updated as the buyer adds detail.
    Returns the previous values of everything changed (for Undo)."""
    before, sets = {}, {}

    def put(col, val, replace_own=False):
        if val is None or (isinstance(val, str) and not val.strip()):
            return
        cur_v = lead.get(col)
        if _filled(cur_v) and not (replace_own and not staff_owned):
            return
        if cur_v == val:
            return
        before[col] = cur_v
        sets[col] = val
        lead[col] = val

    if r.get("company") and _placeholder_name(lead):
        # 14 Dec 2026: the entry was named after the person, the email address
        # or the number only because no company was known yet. Once the buyer
        # names their company (often in an email signature) it takes over.
        # A name a person typed is never a placeholder, so it is never replaced.
        put_name = r["company"].strip()[:300]
        if put_name.lower() != (lead.get("customer_name") or "").strip().lower():
            before["customer_name"], sets["customer_name"], lead["customer_name"] = lead["customer_name"], put_name, put_name
            new_co = _company_for_name(cur, lead, put_name)
            if new_co and new_co != lead.get("company_id"):
                before["company_id"], sets["company_id"], lead["company_id"] = lead.get("company_id"), new_co, new_co
    put("contact_person", (r.get("contact_person") or "").strip()[:200] or None)
    put("website", (r.get("website") or "").strip()[:300] or None)
    put("product_interest", (r.get("requirement") or "").strip()[:500] or None, replace_own=True)
    put("business_type", r.get("business_type"), replace_own=True)
    put("quantity", (r.get("quantity") or "").strip()[:200] or None, replace_own=True)
    put("delivery_country", (r.get("delivery_country") or "").strip()[:80] or None, replace_own=True)
    put("purchase_timeline", (r.get("timeline") or "").strip()[:200] or None, replace_own=True)
    if r.get("deadline_date"):
        try:
            put("deadline_date", date.fromisoformat(str(r["deadline_date"])[:10]))
        except ValueError:
            pass
    put("addr_country", (r.get("buyer_country") or "").strip()[:2].upper() or None)
    put("addr_city", (r.get("buyer_city") or "").strip()[:100] or None)
    if r.get("authority") in ("decision_maker", "purchasing") and not lead.get("decision_maker_engaged"):
        before["decision_maker_engaged"] = lead.get("decision_maker_engaged")
        sets["decision_maker_engaged"] = True
        lead["decision_maker_engaged"] = True
    # Numbers: the buyer's email address / numbers they wrote.
    email = (r.get("email") or "").strip().lower()
    if email and "@" in email and email != (lead.get("email") or "").lower():
        if not lead.get("email"):
            put("email", email)
        elif email not in (lead.get("other_emails") or "").lower():
            before["other_emails"] = lead.get("other_emails")
            sets["other_emails"] = ", ".join(x for x in (lead.get("other_emails"), email) if x)
            lead["other_emails"] = sets["other_emails"]
    for p in r.get("phones") or []:
        d = _digits(p)
        if len(d) < 7 or any(_digits(lead.get(f))[-9:] == d[-9:] for f in ("phone", "whatsapp_number") if lead.get(f)):
            continue
        if not lead.get("phone"):
            put("phone", p)
        elif d[-9:] not in _digits(lead.get("notes")):
            line = f"Other numbers (from the buyer): {p}"
            before.setdefault("notes", lead.get("notes"))
            sets["notes"] = (lead.get("notes") + "\n" + line) if lead.get("notes") else line
            lead["notes"] = sets["notes"]
    # The business's own questions: a person's answer is never replaced.
    old_ans = answers_for(lead)
    new_ans = json.loads(json.dumps(old_ans))
    for qid, v in (r.get("answers") or {}).items():
        cur_a = new_ans.get(qid) or {}
        if cur_a.get("by") == "staff":
            continue
        a = {"answer": v.get("answer") or cur_a.get("answer"), "by": "ai",
             "met": (v["met"] or bool(cur_a.get("met"))) if isinstance(v.get("met"), bool) else cur_a.get("met")}
        new_ans[qid] = a
    if new_ans != old_ans:
        before["qual_answers"] = old_ans or None
        sets["qual_answers"] = psycopg2.extras.Json(new_ans)
        lead["qual_answers"] = new_ans
    # The AI's judgement of each criterion.
    checks = dict(lead.get("qual_checks") or {})
    new_checks = dict(checks)
    for k, v in (r.get("checks") or {}).items():
        if isinstance(v, bool):
            # Once met, a criterion stays met when a later message doesn't repeat it.
            new_checks[k] = v or bool(checks.get(k))
    if new_checks != checks:
        before["qual_checks"] = checks or None
        sets["qual_checks"] = psycopg2.extras.Json(new_checks)
        lead["qual_checks"] = new_checks
    if sets:
        cols = ", ".join(f"{c}=%s" for c in sets)
        cur.execute(f"UPDATE merchant_pipeline_leads SET {cols}, updated_at=NOW() WHERE id=%s",
                    list(sets.values()) + [lead["id"]])
    return {k: (v.isoformat() if isinstance(v, (date, datetime)) else v) for k, v in before.items()}


def _placeholder_name(lead: dict) -> bool:
    """True when the entry's name is only standing in for a company not
    known yet: the number, the email address, the person's own name, or
    "New enquiry"."""
    name = (lead.get("customer_name") or "").strip().lower()
    if not name or name.startswith("+") or name == "new enquiry" or "@" in name:
        return True
    return name in {(lead.get(k) or "").strip().lower() for k in ("contact_person", "email")} - {""}


def _company_for_name(cur, lead: dict, name: str):
    """Moves an entry off a company the AI Agent made from a stand-in name
    (the person's name) to the real company. Returns the company id to use,
    or None to leave the entry's company as it is. A company a person made
    or chose is never changed."""
    co = lead.get("company_id")
    if co:
        cur.execute("SELECT name, added_by_key FROM crm_companies WHERE id=%s AND tenant_id=%s", (co, lead["tenant_id"]))
        row = cur.fetchone()
        if not row or row["added_by_key"] != "ai":
            return None
        old = (row["name"] or "").strip().lower()
        if old not in {(lead.get(k) or "").strip().lower() for k in ("contact_person", "email")} - {""}:
            return None
    cur.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (lead["tenant_id"], name.lower()))
    cur.execute("SELECT id FROM crm_companies WHERE tenant_id=%s AND lower(name)=lower(%s)", (lead["tenant_id"], name))
    row = cur.fetchone()
    if row:
        return row["id"]
    if not co:
        return None          # no company yet: _qualify makes one when the entry qualifies
    cur.execute("INSERT INTO crm_companies (tenant_id, name, added_by_key) VALUES (%s,%s,%s) RETURNING id",
                (lead["tenant_id"], name[:200], "ai"))
    return cur.fetchone()["id"]


def _qualify(cur, lead: dict, why: str) -> bool:
    if lead.get("is_opportunity") or not _is_open(lead):
        return False
    company_id = lead.get("company_id")
    name = (lead.get("customer_name") or "").strip()
    # 14 Dec 2026: never make a company out of the person's own name.
    if not company_id and name and not _placeholder_name(lead):
        cur.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (lead["tenant_id"], name.lower()))
        cur.execute("SELECT id FROM crm_companies WHERE tenant_id=%s AND lower(name)=lower(%s)", (lead["tenant_id"], name))
        row = cur.fetchone()
        if row:
            company_id = row["id"]
        else:
            cur.execute("INSERT INTO crm_companies (tenant_id, name, added_by_key) VALUES (%s,%s,%s) RETURNING id",
                        (lead["tenant_id"], name[:200], "ai"))
            company_id = cur.fetchone()["id"]
    import merchant_pipeline as _mp
    cur.execute(f"""UPDATE merchant_pipeline_leads SET is_opportunity=TRUE, opportunity_at=NOW(), updated_at=NOW(),
                          {_mp.TO_QUOTE_REQUESTED_SQL},
                          company_id=COALESCE(company_id, %s) WHERE id=%s AND NOT is_opportunity""",
                (company_id, lead["id"]))
    if not cur.rowcount:
        return False
    _stage_history(cur, lead["id"], lead["stage"], "opportunity", f"Qualified by AI — became an Opportunity. {why}")
    new_stage = _mp.open_stage(lead["stage"])
    if new_stage != lead["stage"]:
        _stage_history(cur, lead["id"], lead["stage"], new_stage, "Moved by itself: qualified by your AI Agent")
        lead["stage"] = new_stage
    lead["is_opportunity"] = True
    return True


def _not_a_fit(cur, lead: dict, reason: str) -> bool:
    if not _is_open(lead):
        return False
    cur.execute("""UPDATE merchant_pipeline_leads SET dropped_at=NOW(), dropped_reason=%s, outcome='not_a_fit',
                          updated_at=NOW() WHERE id=%s AND outcome IS NULL""", (reason[:300], lead["id"]))
    if not cur.rowcount:
        return False
    _stage_history(cur, lead["id"], lead["stage"], "not_a_fit", reason)
    try:
        import lead_followups
        lead_followups.on_close(cur, lead["id"])
    except Exception as e:
        print("⚠️ lead_qualify follow-up close:", e)
    lead["outcome"] = "not_a_fit"
    return True


def _log_decision(cur, tenant_id, lead_id, channel, r, summary, total, tier, before, created, qualified):
    cur.execute("""INSERT INTO lead_ai_decisions (tenant_id, lead_id, channel, intent, summary, reason, score, tier,
                                                  before, created_lead, qualified)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                (tenant_id, lead_id, channel, r.get("intent"), summary[:500], (r.get("reason") or "")[:1000],
                 total, tier, psycopg2.extras.Json(before), created, qualified))
    return cur.fetchone()["id"]


def _shopify_trade(cur, tenant_id: int, lead: dict, r: dict, ctx: dict, created: bool) -> dict:
    """Shopify Part 4: the buyer's Shopify B2B company, linked to the lead.
    A new lead takes the company's name and the contact's name. {} = none."""
    try:
        cur.execute("SELECT 1 FROM shopify_shops WHERE tenant_id=%s AND uninstalled_at IS NULL AND b2b_status='done'",
                    (tenant_id,))
        if not cur.fetchone():
            return {}
        import shopify_b2b
        emails = [e for e in (ctx.get("email"), r.get("email"), lead.get("email")) if e]
        phones = []
        for p in ([ctx.get("wa_number"), lead.get("whatsapp_number")]):
            if _digits(p):
                phones.append("+" + _digits(p))
        phones += [p for p in list(r.get("phones") or []) + [lead.get("phone")] if p]
        m = shopify_b2b.match(tenant_id, emails, phones, location_id=r.get("_shopify_location"),
                              logged_in_email=r.get("_shopify_login_email"), cur=cur)
        if not m:
            return {}
        shopify_b2b.link_lead(cur, tenant_id, lead["id"], m)
        if created and m.get("company"):
            cur.execute("""UPDATE merchant_pipeline_leads SET customer_name=%s,
                                  contact_person=COALESCE(NULLIF(contact_person,''), %s)
                            WHERE id=%s""", (m["company"][:300], (m.get("contact_name") or "")[:200] or None, lead["id"]))
            lead["customer_name"] = m["company"][:300]
            if not lead.get("contact_person") and m.get("contact_name"):
                lead["contact_person"] = m["contact_name"][:200]
        return m
    except Exception as e:
        print(f"⚠️ lead_qualify shopify trade tenant={tenant_id}: {e}")
        return {}


def follow_ai_agent(tenant_id: int, r: dict, words: str, session_id: str = "", since=None) -> dict:
    """Quote requests follow your AI Agent (approved 11 Dec 2026, the wardrobes /
    inverters enquiries). Each item the customer asks about keeps the decision
    the AI Agent made in its reply (offered / could fit / outside); where it
    didn't reply, the same item check runs without a reply (ai-backend
    /guardrail/items). Items outside what the business does never become quote
    lines. When EVERY item is outside: no quote request, no Quote requested,
    no sales opportunity and no Product interest change; the lead stays.
    Unknown is never outside. Only when GUARDRAIL_MODE is on; shadow = logged
    only. Never raises; any failure leaves the reading as it was."""
    try:
        if not r.get("is_enquiry") or r.get("intent") in ("not_enquiry", "auto_reply", "not_interested"):
            return {}
        if r.get("quote_answer") and not r.get("new_requirement"):
            return {}       # an answer to a quotation already sent
        items = list(r.get("items") or [])
        names = [it["product"] for it in items if it.get("product")]
        if not names and (r.get("requirement") or "").strip():
            names = [r["requirement"].strip()[:120]]
        if not names:
            return {}
        import requests
        body = {"tenant_id": int(tenant_id), "names": names, "message": (words or "")[-30000:],
                "session_id": session_id or "", "since": since.isoformat() if hasattr(since, "isoformat") else (since or "")}
        url = os.getenv("AI_BACKEND_URL", "http://127.0.0.1:8000").rstrip("/") + "/guardrail/items"
        hdr = {"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")}
        res = requests.post(url, json=body, headers=hdr, timeout=60)
        out = res.json() if res.ok else {}
        dec = out.get("items") or {}
        outside = [n for n in names if dec.get(n) == "outside"]
        info = {"mode": out.get("mode"), "outside": outside, "source": out.get("source")}
        if not outside:
            return info
        if out.get("mode") != "on":
            print(f"   [AI-QUALIFY] shadow: would leave out {outside} (tenant={tenant_id})")
            return info
        low = {n.lower() for n in outside}
        r["items"] = [it for it in items if (it.get("product") or "").lower() not in low]
        if len(outside) == len(names):
            r["all_outside"] = True
            r["items"] = []
            r["requirement"] = None
            r["quantity"] = None
            r["new_requirement"] = False
            if r.get("intent") in STRONG_INTENTS:
                r["intent"] = "question"
            if isinstance(r.get("checks"), dict):
                r["checks"]["requirement"] = False
                r["checks"]["commercial"] = None
            r["reason"] = (f"Asked about {', '.join(outside)}, which your AI Agent said the business doesn't "
                           f"offer. " + (r.get("reason") or "")).strip()[:1000]
        return info
    except Exception as e:
        print(f"⚠️ lead_qualify follow AI Agent tenant={tenant_id}:", e)
        return {}


def act(tenant_id: int, channel: str, r: dict, ctx: dict, s: dict) -> dict:
    """Do what the reading says. ctx: lead_id (known), email, wa_number,
    name, inbox_owner (key, label), source_key, text. Returns what was done."""
    done = {"intent": r.get("intent")}
    region = r.get("buyer_country")
    if not region and ctx.get("wa_number"):
        try:
            import phonenumbers
            region = phonenumbers.region_code_for_number(phonenumbers.parse("+" + _digits(ctx["wa_number"]), None))
        except Exception:
            region = None
    r["phones"] = _norm_phones(r.get("phones"), region)
    conn, cur = _db()
    try:
        lead, created, check = None, False, None
        if ctx.get("lead_id"):
            cur.execute(f"SELECT {_LEAD_COLS} FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s",
                        (ctx["lead_id"], tenant_id))
            lead = cur.fetchone()
        if not lead:
            if not r.get("is_enquiry") or r.get("intent") in ("not_enquiry", "auto_reply"):
                return {**done, "skipped": True}
            if channel in ("web", "messenger") and not (r.get("email") or r.get("phones")):
                # A website visitor who left no email or number: no lead yet
                # (nobody could contact them). Read again when they write more.
                return {**done, "skipped": True, "no_contact": True}
            emails = [e for e in (ctx.get("email"), r.get("email")) if e]
            phones = [p for p in [ctx.get("wa_number")] + list(r.get("phones") or []) if p]
            m = find_buyer(cur, tenant_id, emails, phones, r.get("company"), r.get("website"))
            if m.get("lead") and _is_open(m["lead"]) and not (r.get("new_requirement") and m["lead"].get("is_opportunity")):
                lead = m["lead"]
                done["matched"] = m["how"]
                if ctx.get("session_id"):
                    # A chat on another channel, the same email or number: one customer (Sure).
                    import same_customer as SC
                    value = (r.get("email") or ctx.get("email") or "") if m["how"] == "email" else \
                        next((p for p in phones if _digits(p)[-9:] in (_digits(lead.get("phone")) + _digits(lead.get("whatsapp_number")))), phones[0] if phones else "")
                    SC.on_exact_match(cur, tenant_id, lead, ctx["session_id"], channel, m["how"], value)
            else:
                like = m.get("lead") or m.get("company_lead")
                lead_id = _create_lead(cur, tenant_id, r, channel, ctx, like=like)
                created = True
                cur.execute(f"SELECT {_LEAD_COLS} FROM merchant_pipeline_leads WHERE id=%s", (lead_id,))
                lead = cur.fetchone()
                if m.get("lead"):
                    done["repeat_of"] = m["lead"]["id"]
                if m.get("unsure"):
                    check = (m["unsure"]["id"], f"Same company name as {m['unsure']['customer_name']}, "
                                                "but a different email and number.", m["unsure"])
        lead = dict(lead)
        wa = _digits(ctx.get("wa_number"))
        if wa and not lead.get("whatsapp_number"):
            # They wrote on WhatsApp from this number: it is their WhatsApp number.
            cur.execute("""UPDATE merchant_pipeline_leads SET whatsapp_number=%s WHERE id=%s
                           AND COALESCE(whatsapp_number,'')=''""", (wa, lead["id"]))
            lead["whatsapp_number"] = wa
        # Shopify Part 4 (3 Nov 2026): an existing Shopify B2B trade customer?
        trade = _shopify_trade(cur, tenant_id, lead, r, ctx, created)
        if trade:
            done["trade_customer"] = {"company": trade["company"], "how": trade["how"], "certain": trade["certain"]}
        staff_owned = lead.get("qual_by") == "staff"
        before = {"_open": _is_open(lead), "is_opportunity": lead.get("is_opportunity"), "stage": lead.get("stage"),
                  "assigned_key": lead.get("assigned_key"), "assigned_to": lead.get("assigned_to"),
                  "outcome": lead.get("outcome"), "dropped_reason": lead.get("dropped_reason"),
                  "qual_by": lead.get("qual_by"), "qual_reason": lead.get("qual_reason")}
        before["fields"] = _fill(cur, lead, r, staff_owned)
        total, tier, _ = score(lead, s)
        intent = r.get("intent")
        actions = []

        # A trade customer's enquiry goes to whoever last dealt with that company.
        if trade and not lead.get("assigned_key"):
            import shopify_b2b
            who = shopify_b2b.company_owner(cur, tenant_id, trade["shop"], trade["company_id"], not_lead=lead["id"])
            if who:
                cur.execute("""UPDATE merchant_pipeline_leads SET assigned_key=%s, assigned_to=%s
                               WHERE id=%s AND assigned_key IS NULL""", (who[0], who[1], lead["id"]))
                if cur.rowcount:
                    lead["assigned_key"], lead["assigned_to"] = who
                    actions.append(f"assigned to {who[1]} (looks after {trade['company']})")
        # Owner for a lead nobody owns.
        if not lead.get("assigned_key") and (trade or created or intent in STRONG_INTENTS or tier == "hot"):
            who = _pick_owner(cur, tenant_id, s, ctx.get("inbox_owner"), ctx.get("mailbox"))
            if who:
                cur.execute("""UPDATE merchant_pipeline_leads SET assigned_key=%s, assigned_to=%s
                               WHERE id=%s AND assigned_key IS NULL""", (who[0], who[1], lead["id"]))
                if cur.rowcount:
                    lead["assigned_key"], lead["assigned_to"] = who
                    actions.append(f"assigned to {who[1]}")

        qualified = False
        reason = (r.get("reason") or "").strip()
        if trade:
            # The AI's reading judges a stranger ("no company…"); for a known
            # trade customer that would mislead the salesperson.
            site = (trade.get("location") or {}).get("name")
            reason = f"Existing Shopify trade customer: {trade['company']}" + (f" ({site})" if site else "") + "."
        if r.get("quote_answer"):
            pass    # an answer to a quotation: Quotations decides (Won / Lost / change), never Not a Fit here
        elif r.get("move") in ("lost", "dropped", "not_fit") and r.get("move_words"):
            pass    # board 13 (9 Dec 2026): sfu_moves decides from their own words (_quote_hook)
        elif intent == "not_interested" and channel in ("chat", "whatsapp", "web", "messenger"):
            pass    # a chat is too casual ("just looking") to close a lead by itself; it stays as it is
        elif intent == "not_interested":
            why = "Not interested" + (f": {r['not_fit_reason']}" if r.get("not_fit_reason") else "")
            if _not_a_fit(cur, lead, why):
                actions.append("closed as Not a Fit, follow-ups stopped")
        elif r.get("all_outside"):
            pass    # only things the business doesn't offer (11 Dec 2026): no Quote requested, no opportunity
        elif trade and _is_open(lead) and not s.get("quotes_only"):
            # Existing customers skip lead scoring: straight to the Sales Pipeline.
            qualified = _qualify(cur, lead, f"Existing Shopify trade customer: {trade['company']}.")
            if qualified:
                actions.append("existing trade customer — moved to the Sales Pipeline")
        elif _is_open(lead) and s["on_hot_qualify"] and (tier == "hot" or intent in STRONG_INTENTS):
            qualified = _qualify(cur, lead, reason)
            if qualified:
                actions.append("Qualified — moved to the Sales Pipeline")

        cur.execute("""UPDATE merchant_pipeline_leads SET qual_reason=%s, qual_at=NOW(),
                              qual_by=CASE WHEN %s THEN 'ai' ELSE qual_by END WHERE id=%s""",
                    (reason[:1000] or None, qualified or not staff_owned, lead["id"]))
        summary_bits = ([INTENT_WORDS.get(intent, "Enquiry"), f"Existing trade customer · {trade['company']}"] + actions
                        if trade else
                        [INTENT_WORDS.get(intent, "Enquiry"), f"{tier.capitalize()} · {total}"] + actions)
        summary = " · ".join(summary_bits)
        dec_id = _log_decision(cur, tenant_id, lead["id"], channel, r, summary, total, tier, before, created, qualified)
        if check:
            # Same company name, different email and number. Board 13 (9 Dec 2026):
            # your AI Agent asks the customer (after this is saved), never your team.
            done["_ask_company"] = dict(check[2])
        elif r.get("confidence") is not None and r["confidence"] < 0.6 and r.get("is_enquiry"):
            cur.execute("""INSERT INTO lead_check_items (tenant_id, lead_id, kind, reason)
                           SELECT %s,%s,'unsure',%s WHERE NOT EXISTS (SELECT 1 FROM lead_check_items
                                  WHERE lead_id=%s AND kind='unsure' AND status='open')""",
                        (tenant_id, lead["id"], f"The AI wasn't sure about this {CHANNEL_WORDS[channel]}: {reason}"[:1000],
                         lead["id"]))
        conn.commit()
        done.update({"lead_id": lead["id"], "created": created, "score": total, "tier": tier,
                     "qualified": qualified, "decision_id": dec_id, "actions": actions})
        other = done.pop("_ask_company", None)
        if other:
            try:
                import sfu_company
                done["company_question"] = sfu_company.ask(tenant_id, lead["id"], other)
            except Exception as e:
                print("⚠️ lead_qualify company question:", e)
    except Exception as e:
        conn.rollback()
        print(f"⚠️ lead_qualify.act tenant={tenant_id} channel={channel}:", e)
        return {**done, "error": str(e)}
    finally:
        cur.close(); conn.close()

    # Contact link, follow-up, alert — after the lead is saved.
    lead_id = done["lead_id"]
    if created:
        try:
            from portal_routes import _link_lead_to_contact_now
            _link_lead_to_contact_now(tenant_id, lead_id)
        except Exception as e:
            print("⚠️ lead_qualify contact link:", e)
        if ctx.get("session_id") or channel in ("email", "whatsapp"):
            try:
                # Someone who wrote before on another channel? (Likely → Same customer › To check)
                import same_customer as SC
                done["same_customer"] = SC.recognise_lead(tenant_id, lead_id, ctx.get("text"))
            except Exception as e:
                print("⚠️ lead_qualify same customer:", e)
    if not s.get("quotes_only"):
        _after(tenant_id, lead_id, channel, r, done, s)
    return done


def _after(tenant_id, lead_id, channel, r, done, s):
    intent = r.get("intent")
    conn, cur = _db()
    try:
        cur.execute("SELECT assigned_key, customer_name, contact_person FROM merchant_pipeline_leads WHERE id=%s",
                    (lead_id,))
        lead = cur.fetchone() or {}
    finally:
        cur.close(); conn.close()
    try:
        import lead_followups as _fu
        today = _fu._today(tenant_id)
        actor = {"key": lead.get("assigned_key") or "", "label": AI_NAME}
        ch = "whatsapp" if channel == "whatsapp" else ("email" if channel in ("email", "reply") else None)
        if intent == "not_now":
            due = None
            try:
                due = date.fromisoformat(str(r.get("follow_up_date"))[:10]) if r.get("follow_up_date") else None
            except ValueError:
                due = None
            if not due or due <= today:
                due = today + timedelta(days=60)
            _fu.set_next(tenant_id, lead_id, due, actor, source="reply_logged",
                         note=f"Not now — AI: {r.get('reason') or ''}"[:300], channel=ch)
            done["followup"] = due.isoformat()
        elif done.get("qualified") or intent in STRONG_INTENTS:
            _fu.set_next(tenant_id, lead_id, today, actor, source="reply_logged",
                         note=f"AI: {r.get('reason') or ''}"[:300], channel=ch)
            done["followup"] = today.isoformat()
        elif done.get("created") and done.get("tier") == "warm":
            due = _fu.add_working_days(today, 2)
            _fu.set_next(tenant_id, lead_id, due, actor, source="reply_logged",
                         note=f"AI: {r.get('reason') or ''}"[:300], channel=ch)
            done["followup"] = due.isoformat()
    except Exception as e:
        print("⚠️ lead_qualify follow-up:", e)
    # Tell the lead's owner when a buyer is qualified (once per lead).
    if done.get("qualified") and s.get("on_hot_alert"):
        try:
            import auto_followups as _af
            conn, cur = _db()
            try:
                who = lead.get("contact_person") or lead.get("customer_name") or "A customer"
                biz = lead.get("customer_name") or ""
                lines = [f"Your AI Agent qualified {who}{' (' + biz + ')' if biz and biz != who else ''} "
                         f"from a {CHANNEL_WORDS.get(channel, channel)}. Score {done['score']}.",
                         f"Why: {r.get('reason') or '—'}",
                         "It is on the Sales Pipeline and on your Follow-ups for today.",
                         "If the AI got it wrong, open the deal and press Undo."]
                done["alert"] = _af.notify(cur, tenant_id, "owner", f"ai_qualified:{lead_id}",
                                           f"Qualified by AI: {biz or who}", lines, lead_id=lead_id,
                                           link=f"{PORTAL}/sales-pipeline/{lead_id}")
            finally:
                cur.close(); conn.close()
        except Exception as e:
            print("⚠️ lead_qualify alert:", e)


# ── Undo, Check these ───────────────────────────────────────────────────────

def lead_decisions(tenant_id: int, lead_id: int, limit: int = 10) -> list:
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, channel, intent, summary, reason, score, tier, created_lead, qualified,
                              created_at, undone_at, undone_by
                         FROM lead_ai_decisions WHERE tenant_id=%s AND lead_id=%s
                        ORDER BY created_at DESC LIMIT %s""", (tenant_id, lead_id, limit))
        return cur.fetchall()
    finally:
        cur.close(); conn.close()


def undo_target(decisions: list, lead: dict):
    """The decision the lead page's Undo button undoes: the AI qualifying
    this deal while it is still on the Sales Pipeline, else the AI closing
    it, else the AI's latest decision."""
    live = [d for d in decisions if not d.get("undone_at")]
    if lead.get("is_opportunity"):
        q = next((d for d in live if d.get("qualified")), None)
        if q:
            return q
    if lead.get("outcome") == "not_a_fit":
        q = next((d for d in live if d.get("intent") == "not_interested"), None)
        if q:
            return q
    return live[0] if live else None


def undo(tenant_id: int, decision_id: int, by_label: str, lead_id: int = None) -> tuple:
    """Undo one AI decision. Qualified → back to All Leads (what the buyer
    told us stays); closed → reopened; a lead the AI made → closed as not a
    real enquiry; otherwise the details it saved go back as they were."""
    conn, cur = _db()
    try:
        cur.execute("""SELECT * FROM lead_ai_decisions WHERE id=%s AND tenant_id=%s AND undone_at IS NULL FOR UPDATE""",
                    (decision_id, tenant_id))
        d = cur.fetchone()
        if not d or (lead_id and d["lead_id"] != lead_id):
            return False, "Already undone.", None
        b = d["before"] or {}
        cur.execute(f"SELECT {_LEAD_COLS} FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s", (d["lead_id"], tenant_id))
        lead = cur.fetchone()
        if not lead:
            return False, "Lead not found.", None
        note = f"AI decision undone by {by_label}"
        sets, hist, msg = {}, None, "Undone."
        if d["qualified"] and lead["is_opportunity"]:
            sets.update({"is_opportunity": False, "opportunity_at": None, "qual_by": None})
            hist = ("opportunity", lead["stage"], f"{note} — back to All Leads")
            msg = "Undone — the lead is back in All Leads, waiting for a decision."
        elif d["intent"] == "not_interested" and lead["outcome"] == "not_a_fit" and b.get("_open"):
            sets.update({"dropped_at": None, "dropped_reason": None, "outcome": None})
            hist = ("not_a_fit", lead["stage"], f"{note} — reopened")
            msg = "Undone — the lead is open again."
        elif d["created_lead"] and _is_open(lead):
            sets.update({"dropped_at": datetime.now(timezone.utc), "outcome": "not_a_fit", "dropped_reason": "Invalid lead"})
            hist = (lead["stage"], "not_a_fit", f"{note} — not a real enquiry")
            msg = "Undone — the lead is closed as not a real enquiry."
        else:
            for col, val in (b.get("fields") or {}).items():
                if col in ("qual_checks", "qual_answers"):
                    sets[col] = psycopg2.extras.Json(val) if val else None
                elif col == "deadline_date":
                    sets[col] = date.fromisoformat(val) if val else None
                else:
                    sets[col] = val
            sets["qual_reason"] = b.get("qual_reason")
            msg = "Undone — the details the AI saved are back as they were."
        cols = ", ".join(f"{c}=%s" for c in sets)
        cur.execute(f"UPDATE merchant_pipeline_leads SET {cols}, updated_at=NOW() WHERE id=%s",
                    list(sets.values()) + [lead["id"]])
        if hist:
            cur.execute("""INSERT INTO merchant_pipeline_stage_history (lead_id, from_stage, to_stage, changed_by, notes)
                           VALUES (%s,%s,%s,%s,%s)""", (lead["id"], hist[0], hist[1], by_label[:100], hist[2]))
        if sets.get("outcome") == "not_a_fit":
            import lead_followups
            lead_followups.on_close(cur, lead["id"])
        cur.execute("UPDATE lead_ai_decisions SET undone_at=NOW(), undone_by=%s WHERE id=%s", (by_label[:200], decision_id))
        conn.commit()
        return True, msg, lead["id"]
    except Exception as e:
        conn.rollback()
        print("⚠️ lead_qualify.undo:", e)
        return False, "Couldn't undo this. Please try again.", None
    finally:
        cur.close(); conn.close()


def check_items(tenant_id: int, scope_sql: str = "", scope_params=()) -> list:
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute(f"""SELECT ci.*, l.customer_name, l.contact_person, l.email, l.phone, l.whatsapp_number,
                               l.product_interest, l.quantity, l.is_opportunity, l.qual_reason, l.source,
                               o.customer_name AS o_name, o.contact_person AS o_person, o.email AS o_email,
                               o.phone AS o_phone, o.whatsapp_number AS o_wa, o.product_interest AS o_product,
                               o.is_opportunity AS o_is_opp
                          FROM lead_check_items ci
                          JOIN merchant_pipeline_leads l ON l.id = ci.lead_id
                          LEFT JOIN merchant_pipeline_leads o ON o.id = ci.other_lead_id
                         WHERE ci.tenant_id=%s AND ci.status='open' {scope_sql}
                         ORDER BY ci.created_at DESC LIMIT 200""", (tenant_id, *scope_params))
        return cur.fetchall()
    finally:
        cur.close(); conn.close()


def open_check_count(tenant_id: int) -> int:
    try:
        ensure_tables()
        conn, cur = _db()
        try:
            cur.execute("SELECT count(*) AS n FROM lead_check_items WHERE tenant_id=%s AND status='open'", (tenant_id,))
            return int(cur.fetchone()["n"])
        finally:
            cur.close(); conn.close()
    except Exception:
        return 0


def resolve_check(tenant_id: int, item_id: int, action: str, by_label: str) -> tuple:
    """action: merge | separate | done."""
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM lead_check_items WHERE id=%s AND tenant_id=%s AND status='open' FOR UPDATE",
                    (item_id, tenant_id))
        it = cur.fetchone()
        if not it:
            return False, "Already sorted."
        msg = "Done."
        if action == "merge" and it["other_lead_id"]:
            cur.execute(f"SELECT {_LEAD_COLS} FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s",
                        (it["lead_id"], tenant_id))
            new = cur.fetchone()
            cur.execute(f"SELECT {_LEAD_COLS} FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s",
                        (it["other_lead_id"], tenant_id))
            old = cur.fetchone()
            if not new or not old:
                return False, "One of the two leads no longer exists."
            sets = {}
            for col in ("contact_person", "email", "phone", "whatsapp_number", "website", "product_interest",
                        "business_type", "quantity", "delivery_country", "purchase_timeline", "deadline_date",
                        "addr_country", "addr_city"):
                if not _filled(old.get(col)) and _filled(new.get(col)):
                    sets[col] = new[col]
            extra = []
            if _filled(new.get("email")) and new["email"] != old.get("email") and "email" not in sets \
                    and new["email"] not in (old.get("other_emails") or ""):
                sets["other_emails"] = ", ".join(x for x in (old.get("other_emails"), new["email"]) if x)
            for f in ("phone", "whatsapp_number"):
                if _filled(new.get(f)) and f not in sets and _digits(new[f])[-9:] not in \
                        (_digits(old.get("phone")) + _digits(old.get("whatsapp_number")) + _digits(old.get("notes"))):
                    extra.append(new[f])
            if new.get("decision_maker_engaged") and not old.get("decision_maker_engaged"):
                sets["decision_maker_engaged"] = True
            oc, nc = dict(old.get("qual_checks") or {}), dict(new.get("qual_checks") or {})
            if nc:
                sets["qual_checks"] = psycopg2.extras.Json({k: bool(oc.get(k)) or bool(nc.get(k)) for k in set(oc) | set(nc)})
            oa, na = answers_for(old), answers_for(new)
            if any(k not in oa for k in na):
                sets["qual_answers"] = psycopg2.extras.Json({**na, **oa})
            if extra:
                line = "Other numbers (merged): " + ", ".join(extra)
                sets["notes"] = (old["notes"] + "\n" + line) if old.get("notes") else line
            if sets:
                cols = ", ".join(f"{c}=%s" for c in sets)
                cur.execute(f"UPDATE merchant_pipeline_leads SET {cols}, updated_at=NOW() WHERE id=%s",
                            list(sets.values()) + [old["id"]])
            # Their messages and the AI's notes go with them.
            cur.execute("UPDATE email_replies SET lead_id=%s WHERE lead_id=%s AND tenant_id=%s", (old["id"], new["id"], tenant_id))
            cur.execute("UPDATE email_events SET lead_id=%s WHERE lead_id=%s AND tenant_id=%s", (old["id"], new["id"], tenant_id))
            cur.execute("UPDATE lead_qual_sources SET lead_id=%s WHERE lead_id=%s AND tenant_id=%s", (old["id"], new["id"], tenant_id))
            cur.execute("UPDATE lead_ai_decisions SET lead_id=%s WHERE lead_id=%s AND tenant_id=%s", (old["id"], new["id"], tenant_id))
            cur.execute("""UPDATE merchant_pipeline_leads SET dropped_at=NOW(), outcome='not_a_fit', updated_at=NOW(),
                                  dropped_reason='Duplicate' WHERE id=%s AND outcome IS NULL""", (new["id"],))
            cur.execute("""INSERT INTO merchant_pipeline_stage_history (lead_id, from_stage, to_stage, changed_by, notes)
                           VALUES (%s,%s,'not_a_fit',%s,%s)""",
                        (new["id"], new["stage"], by_label[:100], f"Merged into {old['customer_name']} (same customer)"))
            cur.execute("""INSERT INTO merchant_pipeline_stage_history (lead_id, from_stage, to_stage, changed_by, notes)
                           VALUES (%s,%s,%s,%s,%s)""",
                        (old["id"], old["stage"], old["stage"], by_label[:100],
                         f"Merged in the new enquiry from {new['contact_person'] or new['customer_name']}"))
            import lead_followups
            lead_followups.on_close(cur, new["id"])
            msg = f"Merged into {old['customer_name']}."
        elif action == "separate":
            msg = "Kept as two separate buyers."
        cur.execute("""UPDATE lead_check_items SET status=%s, resolved_by=%s, resolved_at=NOW() WHERE id=%s""",
                    ({"merge": "merged", "separate": "kept"}.get(action, "done"), by_label[:200], item_id))
        conn.commit()
        return True, msg
    except Exception as e:
        conn.rollback()
        print("⚠️ lead_qualify.resolve_check:", e)
        return False, "Couldn't do that. Please try again."
    finally:
        cur.close(); conn.close()


# ── channel 1: email ────────────────────────────────────────────────────────

def _seen(cur, tenant_id, key) -> bool:
    cur.execute("SELECT 1 FROM lead_qual_sources WHERE tenant_id=%s AND source_key=%s", (tenant_id, key))
    return cur.fetchone() is not None


def _mark(tenant_id, key, verdict, lead_id=None, last_seen=None):
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO lead_qual_sources (tenant_id, source_key, lead_id, last_seen, verdict, updated_at)
                       VALUES (%s,%s,%s,%s,%s,NOW())
                       ON CONFLICT (tenant_id, source_key) DO UPDATE SET lead_id=COALESCE(EXCLUDED.lead_id, lead_qual_sources.lead_id),
                              last_seen=EXCLUDED.last_seen, verdict=EXCLUDED.verdict, updated_at=NOW()""",
                    (tenant_id, key[:500], lead_id, last_seen, verdict[:20]))
        conn.commit()
    finally:
        cur.close(); conn.close()


def on_inbox_email(mb: dict, msg: dict, sender: str, received: datetime, token: str,
                   body: str = None, checked: bool = False, record_name: str = None,
                   session_id: str = None) -> dict:
    """A message in a connected mailbox that isn't a reply to a campaign.
    Never raises. Only a buyer's enquiry is kept (on the lead, like a reply).
    Channels › Email (6 Dec 2026, email_channel.py) passes the words it has
    already read (body) and checked=True: it has already left out automatic
    emails and newsletters, and may be a shared mailbox (not /me)."""
    tenant_id = mb["tenant_id"]
    try:
        s = active(tenant_id)
        if not s or not s["read_inbox"]:
            return {}
        if s.get("since") and received < s["since"]:
            return {}
        own_dom = _domain(mb.get("email"))
        dom = _domain(sender)
        if not dom or (own_dom and dom == own_dom) or _SKIP_SENDER.search(sender) or _SKIP_DOMAINS.search(dom):
            return {}
        key = f"mail:{mb['id']}:{msg['id']}"
        conn, cur = _db()
        try:
            if _seen(cur, tenant_id, key):
                return {}
            # Colleagues on the team are never buyers.
            cur.execute("""SELECT 1 FROM team_members WHERE tenant_id=%s AND lower(email)=%s
                           UNION ALL SELECT 1 FROM customers WHERE tenant_id=%s AND lower(email)=%s LIMIT 1""",
                        (tenant_id, sender, tenant_id, sender))
            if cur.fetchone():
                return {}
        finally:
            cur.close(); conn.close()
        import outlook_mail as M
        if not checked and (M.is_automatic(token, msg) or _is_newsletter(token, msg)):
            _mark(tenant_id, key, "skipped")
            return {}
        body = body if body is not None else _message_text(token, msg)
        name = (((msg.get("from") or {}).get("emailAddress") or {}).get("name") or "").strip()
        # 10 Dec 2026: the person who signed, not the email account's name
        # (Channels › Email passes the name it decided, incl. one contact per address).
        import email_names
        name = record_name or email_names.best(name, body)
        text = f"From: {name} <{sender}>\nSubject: {msg.get('subject') or ''}\n\n{body}"
        # A buyer answering a quotation (sent from the business's own software,
        # so the answer arrives as a new email): the AI is told about the quote.
        known = None
        conn, cur = _db()
        try:
            m = find_buyer(cur, tenant_id, [sender])
        finally:
            cur.close(); conn.close()
        if m.get("lead") and _is_open(m["lead"]):
            known = {}
            _add_quote_context(tenant_id, m["lead"]["id"], known)
            known = known or None
        r = read(tenant_id, "email", text, s, known=known)
        follow_ai_agent(tenant_id, r, text, session_id or "", received if session_id else None)
        if record_name and r.get("is_enquiry"):
            r["contact_person"] = record_name      # the same name on the contact, pipeline and Inbox
        if r.get("quote_answer") or r.get("qty_changes") or r.get("swap_answers"):
            r["is_enquiry"] = True      # "Yes, go ahead, PO 4471" is about the quote, not a new enquiry
        if not r.get("is_enquiry") or r.get("intent") in ("not_enquiry", "auto_reply"):
            _mark(tenant_id, key, "not_enquiry")    # nothing about the email is kept
            return {"skipped": True}
        ctx = {"email": sender, "name": name if name and "@" not in name else None,
               "inbox_owner": (mb["owner_key"], mb.get("owner_label") or mb.get("email")), "mailbox": mb,
               "text": f"{msg.get('subject') or ''}\n{body}"}
        if known and (r.get("quote_answer") or r.get("qty_changes") or r.get("swap_answers")):
            ctx["lead_id"] = m["lead"]["id"]
        done = act(tenant_id, "email", r, ctx, s)
        if done.get("lead_id"):
            _record_email_on_lead(mb, msg, sender, received, done["lead_id"], body)
            _quote_hook(tenant_id, "email", r, done, key, body)
        _mark(tenant_id, key, r.get("intent") or "enquiry", done.get("lead_id"))
        print(f"   [AI-QUALIFY] email tenant={tenant_id} from={sender} → {done}")
        return done
    except Exception as e:
        print(f"⚠️ lead_qualify.on_inbox_email tenant={tenant_id}:", e)
        return {}


def _message_text(token, msg) -> str:
    import outlook_mail as M
    try:
        d = M._get(token, f"{M.GRAPH}/me/messages/{msg['id']}", {"$select": "uniqueBody,body"})
        txt = ((d.get("uniqueBody") or {}).get("content") or (d.get("body") or {}).get("content") or "").strip()
        if txt:
            return re.sub(r"\n{3,}", "\n\n", txt)[:8000]
    except Exception as e:
        print("⚠️ lead_qualify message text:", e)
    return msg.get("bodyPreview") or ""


def _is_newsletter(token, msg) -> bool:
    import outlook_mail as M
    try:
        d = M._get(token, f"{M.GRAPH}/me/messages/{msg['id']}", {"$select": "internetMessageHeaders"})
    except Exception:
        return False
    for h in d.get("internetMessageHeaders") or []:
        if (h.get("name") or "").lower() in ("list-unsubscribe", "list-id"):
            return True
    return False


def _record_email_on_lead(mb, msg, sender, received, lead_id, body):
    """The enquiry goes on the lead's Emails tab (like a reply)."""
    import outlook_mail as M
    conn, cur = _db()
    try:
        cur.execute("SELECT wa_contact_id FROM merchant_pipeline_leads WHERE id=%s", (lead_id,))
        contact_id = (cur.fetchone() or {}).get("wa_contact_id")
        cur.execute("""INSERT INTO email_replies (tenant_id, mailbox_id, message_id, lead_id, contact_id, from_email,
                                                  subject, snippet, web_link, received_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (mailbox_id, message_id) DO NOTHING RETURNING id""",
                    (mb["tenant_id"], mb["id"], msg["id"], lead_id, contact_id, sender,
                     (msg.get("subject") or "")[:500], M.reply_lines(body, 600), msg.get("webLink"), received))
        row = cur.fetchone()
        if row:
            cur.execute("""INSERT INTO email_events (tenant_id, lead_id, contact_id, email, kind, detail, actor, created_at)
                           VALUES (%s,%s,%s,%s,'enquiry',%s,%s,%s) RETURNING id""",
                        (mb["tenant_id"], lead_id, contact_id, sender, "New enquiry email",
                         f"Outlook ({mb.get('owner_label') or mb.get('email')})", received))
            cur.execute("UPDATE email_replies SET event_id=%s WHERE id=%s", (cur.fetchone()["id"], row["id"]))
        conn.commit()
    except Exception as e:
        conn.rollback()
        print("⚠️ lead_qualify record email:", e)
    finally:
        cur.close(); conn.close()


# ── channel 2: replies to the business's emails ─────────────────────────────

def on_reply(tenant_id: int, lead_id: int, reply_id: int, text: str, owner: tuple = None) -> dict:
    """After email_reply_actions.on_reply: what the reply means."""
    try:
        s = active(tenant_id)
        if not s or not lead_id or not (text or "").strip():
            return {}
        conn, cur = _db()
        try:
            cur.execute(f"SELECT {_LEAD_COLS} FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s", (lead_id, tenant_id))
            lead = cur.fetchone()
        finally:
            cur.close(); conn.close()
        if not lead:
            return {}
        known = {k: lead.get(k) for k in ("customer_name", "contact_person", "product_interest", "quantity",
                                           "delivery_country", "purchase_timeline", "business_type")}
        if answers_for(lead):
            known["answers to the business's own questions"] = {k: v.get("answer") for k, v in answers_for(lead).items()}
        _add_quote_context(tenant_id, lead_id, known)
        r = read(tenant_id, "reply", text, s, known=known)
        if r.get("intent") in ("auto_reply", "not_enquiry") and not r.get("is_enquiry"):
            return {"skipped": True}
        r["is_enquiry"] = True
        follow_ai_agent(tenant_id, r, text)
        done = act(tenant_id, "reply", r, {"lead_id": lead_id, "inbox_owner": owner}, s)
        _quote_hook(tenant_id, "reply", r, done, f"reply:{reply_id}", text)
        print(f"   [AI-QUALIFY] reply tenant={tenant_id} lead={lead_id} → {done}")
        return done
    except Exception as e:
        print(f"⚠️ lead_qualify.on_reply tenant={tenant_id}:", e)
        return {}


def _add_quote_context(tenant_id, lead_id, known: dict):
    """known["quotation_sent"] = the quotation this buyer has (if any)."""
    try:
        import quote_requests
        q = quote_requests.context_for_lead(tenant_id, lead_id)
        if q:
            known["quotation_sent"] = q
        now = quote_requests.items_for_lead(tenant_id, lead_id)
        if now:
            known["quote_items_now"] = now
        import quote_unavailable
        import quote_questions
        off = quote_unavailable.offers(tenant_id, lead_id) + quote_questions.offers(tenant_id, lead_id)
        if off:
            known["no_longer_available"] = off
    except Exception as e:
        print("⚠️ lead_qualify quote context:", e)


def _quote_hook(tenant_id, channel, r, done, source_key, buyer_words):
    _quote_hook_inner(tenant_id, channel, r, done, source_key, buyer_words)
    if (done.get("quote_request") or {}).get("id"):      # a logo, a design or a list they sent goes with it (31 Dec 2026)
        import customer_files
        customer_files.attach(tenant_id, done["quote_request"]["id"], customer_files.convs_of(tenant_id, source_key, done.get("lead_id")))
    if done.get("lead_id") and not done.get("error") and r.get("quote_extras"):
        import quote_extras
        quote_extras.save(tenant_id, done["lead_id"], (done.get("quote_request") or {}).get("id"), r["quote_extras"])
    try:
        if done.get("lead_id") and not done.get("error") and r.get("company_answer"):
            import sfu_company
            a = sfu_company.answer(tenant_id, done["lead_id"], r, buyer_words or "")
            if a:
                done["company_answer"] = a
    except Exception as e:
        print("⚠️ lead_qualify company answer:", e)
    # Board 13 (9 Dec 2026): Lost / Dropped / Not a Fit from the customer's own
    # clear words, after any quote answer was dealt with. Never raises.
    try:
        if done.get("lead_id") and not done.get("error") and r.get("move"):
            import sfu_moves
            moved = sfu_moves.from_words(tenant_id, done["lead_id"], r, buyer_words or "", channel)
            if moved:
                done["moved"] = moved
    except Exception as e:
        print("⚠️ lead_qualify move:", e)


def _quote_hook_inner(tenant_id, channel, r, done, source_key, buyer_words):
    """A price request / full RFQ naming products becomes a quote request
    in Quotations › Requests (Intelligent RFQ Phase 2). Never raises."""
    # Board 15 (9 Dec 2026): a reply after a follow-up moves the customer up or
    # down (Hot / Warm / Cold), only from their own words.
    try:
        if done.get("lead_id") and not done.get("error") and r.get("interest"):
            import sfu_temp
            moved = sfu_temp.from_reply(tenant_id, done["lead_id"], r, buyer_words or "")
            if moved:
                done["temperature"] = moved
    except Exception as e:
        print("⚠️ lead_qualify temperature:", e)
    try:
        if not done.get("lead_id") or done.get("error"):
            return
        import quote_requests
        # The customer answered about a product that is no longer available (25 Dec 2026).
        if r.get("swap_answers"):
            import quote_unavailable
            import quote_questions
            left_out = quote_questions.apply_answers(tenant_id, done["lead_id"], channel, r, source_key)      # "yes, without it" (26 Dec 2026)
            done["swap"] = quote_unavailable.apply_answers(tenant_id, done["lead_id"], channel, r, source_key)
            if (done["swap"] or left_out) and not r.get("qty_changes") and not r.get("items"):
                return
        # The customer changed how many they want (25 Dec 2026): your AI Agent updates the quotation.
        qc = quote_requests.read_qty_changes(tenant_id, done["lead_id"], r, source_key)
        if qc:
            done["qty_change"] = quote_requests.apply_qty_changes(tenant_id, done["lead_id"], channel, r, qc, source_key)
            if done["qty_change"].get("done"):
                return
        if r.get("quote_answer"):
            ans = quote_requests.on_answer(tenant_id, done["lead_id"], channel, r, source_key)
            if ans:
                done["quote_answer"] = ans
                if not r.get("new_requirement"):
                    return
        res = quote_requests.from_ai(tenant_id, done["lead_id"], channel, r, source_key, buyer_words)
        if res:
            done["quote_request"] = res
    except Exception as e:
        print(f"⚠️ lead_qualify quote hook tenant={tenant_id}:", e)


# ── channel 3: WhatsApp and website chats ───────────────────────────────────

CHAT_PAUSE = timedelta(seconds=45)     # read a chat once the buyer has paused
CHAT_LOOK_BACK = timedelta(days=2)
_SKIP_SESSIONS = ("test-", "demo-", "cw-", "em-")   # em- = Channels › Email, read when the email arrives


def _chat_channel(session_id: str) -> tuple:
    """('whatsapp', number), ('messenger', None) or ('web', None)."""
    if (session_id or "").startswith("fb-"):          # Facebook Messenger (7 Dec 2026)
        return "messenger", None
    m = re.match(r"^wa-(?:meta-)?(?:\d+-)?(\d{7,15})$", session_id or "")
    if session_id.startswith("wa-") and m:
        return "whatsapp", m.group(1)
    if session_id.startswith("wa-"):
        return "whatsapp", (re.findall(r"(\d{7,15})$", session_id) or [None])[0]
    return "web", None


def _due_chats(tenant_ids: list) -> list:
    conn, cur = _db()
    try:
        cur.execute("""SELECT m.tenant_id, m.session_id, max(m.id) AS last_id
                         FROM chat_messages m
                        WHERE m.tenant_id = ANY(%s) AND m.role='user' AND m.created_at > NOW() - %s
                          AND NOT (m.session_id LIKE 'test-%%' OR m.session_id LIKE 'demo-%%' OR m.session_id LIKE 'cw-%%' OR m.session_id LIKE 'em-%%'
                                   -- the business's own test chat never makes a lead or a request (RFQ Agent board 2a, 17 Dec 2026)
                                   OR m.session_id LIKE 'playground-%%')
                        GROUP BY m.tenant_id, m.session_id
                       HAVING max(m.created_at) < NOW() - %s""", (tenant_ids, CHAT_LOOK_BACK, CHAT_PAUSE))
        rows = cur.fetchall()
        out = []
        for r in rows:
            cur.execute("SELECT last_seen, lead_id FROM lead_qual_sources WHERE tenant_id=%s AND source_key=%s",
                        (r["tenant_id"], "chat:" + r["session_id"]))
            seen = cur.fetchone()
            if seen and (seen["last_seen"] or 0) >= r["last_id"]:
                continue
            r["lead_id"] = (seen or {}).get("lead_id")
            out.append(r)
        conn.commit()
        return out[:20]
    finally:
        cur.close(); conn.close()


def qualify_chat(tenant_id: int, session_id: str, last_id: int, lead_id: int = None, s: dict = None) -> dict:
    s = s or reader_settings(tenant_id)
    key = "chat:" + session_id
    if not s:
        return {}
    channel, number = _chat_channel(session_id)
    conn, cur = _db()
    try:
        cur.execute("""SELECT role, content, created_at FROM (SELECT id, role, content, created_at FROM chat_messages
                         WHERE tenant_id=%s AND session_id=%s AND id <= %s ORDER BY id DESC LIMIT 40) x ORDER BY id""",
                    (tenant_id, session_id, last_id))
        import data_crypto   # chat words encrypted at rest (10 Nov 2026)
        msgs = [dict(m, content=data_crypto.dec(m["content"])) for m in cur.fetchall()]
        known = None
        if not lead_id and number:
            # First read of this WhatsApp chat: a buyer already on the list, found by number.
            m = find_buyer(cur, tenant_id, (), [number])
            if m.get("lead") and _is_open(m["lead"]):
                lead_id = m["lead"]["id"]
                # The customer's number, now on WhatsApp: one customer (Sure).
                import same_customer as SC
                SC.on_exact_match(cur, tenant_id, m["lead"], session_id, "whatsapp", "number", "+" + number)
                conn.commit()
        if lead_id:
            cur.execute(f"SELECT {_LEAD_COLS} FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s", (lead_id, tenant_id))
            lead = cur.fetchone()
            if lead and _is_open(lead):
                known = {k: lead.get(k) for k in ("customer_name", "contact_person", "product_interest", "quantity",
                                                   "delivery_country", "purchase_timeline", "business_type")}
                if answers_for(lead):
                    known["answers to the business's own questions"] = {k: v.get("answer") for k, v in answers_for(lead).items()}
                _add_quote_context(tenant_id, lead_id, known)
            else:
                lead_id = None
    finally:
        cur.close(); conn.close()
    lines = []
    for m in msgs:
        txt = re.sub(r"\s+", " ", m["content"] or "").strip()
        if txt:
            lines.append(("BUYER: " if m["role"] == "user" else "AGENT: ") + txt[:800])
    if not lines:
        _mark(tenant_id, key, "empty", lead_id, last_id)
        return {}
    r = read(tenant_id, "chat", "\n".join(lines), s, known=known)
    _add_logged_in(tenant_id, session_id, r)
    if lead_id and r.get("quote_answer"):
        r["is_enquiry"] = True
    if lead_id and not r.get("is_enquiry"):
        r["is_enquiry"] = True
    _first_in = next((m["created_at"] for m in msgs if m["role"] == "user"), None)
    follow_ai_agent(tenant_id, r, "\n".join(l[7:] for l in lines if l.startswith("BUYER: ")), session_id, _first_in)
    if not lead_id and (not r.get("is_enquiry") or r.get("intent") in ("not_enquiry", "auto_reply")):
        _mark(tenant_id, key, "not_enquiry", None, last_id)
        return {"skipped": True}
    ctx = {"lead_id": lead_id, "wa_number": number, "session_id": session_id,
           "text": "\n".join(l[7:] for l in lines if l.startswith("BUYER: "))}
    if lead_id:
        r["is_enquiry"] = True
    done = act(tenant_id, channel, r, ctx, s)
    try:
        import same_customer as SC
        if done.get("no_contact"):
            # No email or number yet: kept as a contact (not in Leads) so it can be joined later.
            cid = SC.save_contact(tenant_id, session_id, r)
            buyer = " ".join(l[7:] for l in lines if l.startswith("BUYER: "))
            if SC.should_check_contact(tenant_id, cid, buyer):
                done["same_customer"] = SC.recognise_contact(tenant_id, cid)
        elif done.get("lead_id"):
            SC.link_contact(tenant_id, session_id, done["lead_id"])
    except Exception as e:
        print("⚠️ lead_qualify chat contact:", e)
    _quote_hook(tenant_id, channel, r, done, key,
                "\n".join(l[7:] for l in lines if l.startswith("BUYER: ")))
    import quote_no_contact as QNC
    _mark(tenant_id, key, (QNC.WAITING if QNC.wanted(tenant_id, r) else "no_contact") if done.get("no_contact")
          else (r.get("intent") or "enquiry"), done.get("lead_id"), last_id)
    print(f"   [AI-QUALIFY] chat tenant={tenant_id} session={session_id} → {done}")
    return done


def _add_logged_in(tenant_id: int, session_id: str, r: dict):
    """A customer logged in to the website (WordPress plugin 3.9.16): the
    details the website sent fill in whatever the chat didn't say."""
    try:
        conn, cur = _db()
        try:
            cur.execute("SELECT to_regclass('chat_visitors') IS NOT NULL AS ok")
            if not cur.fetchone()["ok"]:
                return
            cur.execute("SELECT * FROM chat_visitors WHERE tenant_id=%s AND session_id=%s",
                        (tenant_id, session_id))
            v = cur.fetchone()
        finally:
            cur.close(); conn.close()
        if not v:
            return
        import data_crypto     # stored encrypted (7 Nov 2026)
        v = dict(v)
        for k in ("name", "email", "phone", "company"):
            v[k] = data_crypto.dec(v.get(k))
        if v["email"] and not r.get("email"):
            r["email"] = v["email"]
        if v["phone"]:
            r["phones"] = list(r.get("phones") or []) + [v["phone"]]
        if v["company"] and not r.get("company"):
            r["company"] = v["company"]
        if v["name"] and not r.get("contact_person"):
            r["contact_person"] = v["name"]
        # Shopify Part 4: a signed, logged-in Shopify buyer (certain match).
        if v.get("shopify_signed") and v["email"]:
            r["_shopify_login_email"] = v["email"]
            r["_shopify_location"] = v.get("shopify_location_id")
    except Exception as e:
        print("⚠️ lead_qualify logged-in visitor:", e)


def _tenants_on() -> list:
    conn, cur = _db()
    try:
        cur.execute("""SELECT DISTINCT t.id FROM tenants t JOIN plan_feature_grants g ON g.plan_id=t.plan_id
                        WHERE g.feature_key=%s""", (FEATURE_KEY,))
        ids = [r["id"] for r in cur.fetchall()]
        # 18 Dec 2026: and every business with Quotations (plan tick or the add-on), for quotation requests
        cur.execute("""SELECT DISTINCT t.id FROM tenants t JOIN plan_feature_grants g ON g.plan_id=t.plan_id
                        WHERE g.feature_key='quotes.page'
                       UNION
                       SELECT DISTINCT ta.tenant_id FROM tenant_addons ta
                         JOIN addon_feature_grants ag ON ag.addon_slug=ta.addon_slug AND ag.feature_key='quotes.page'
                        WHERE ta.status IN ('active','trial')""")
        ids += [r["id"] for r in cur.fetchall() if r["id"] not in ids]
    finally:
        cur.close(); conn.close()
    try:
        import accounts_core
        pid = accounts_core.platform_tenant_id()
        if pid and pid not in ids:
            ids.append(pid)
    except Exception:
        pass
    return [t for t in ids if reader_settings(t)]


def _loop():
    time.sleep(40)
    while True:
        lock_conn = None
        try:
            ensure_tables()
            lock_conn = get_db_connection()
            lock_conn.autocommit = True
            lc = lock_conn.cursor()
            lc.execute("SELECT pg_try_advisory_lock(80301030)")
            if lc.fetchone()[0]:     # only one portal worker reads chats at a time
                try:
                    tenants = _tenants_on()
                    if tenants:
                        cache = {}
                        for c in _due_chats(tenants):
                            s = cache.setdefault(c["tenant_id"], reader_settings(c["tenant_id"]))
                            try:
                                qualify_chat(c["tenant_id"], c["session_id"], c["last_id"], c.get("lead_id"), s)
                            except Exception as e:
                                print(f"⚠️ lead_qualify chat {c['session_id']}:", e)
                                _mark(c["tenant_id"], "chat:" + c["session_id"], "error", c.get("lead_id"), c["last_id"])
                        import quote_no_contact
                        quote_no_contact.show(tenants)
                        _same_customer_chores(tenants)
                finally:
                    lc.execute("SELECT pg_advisory_unlock(80301030)")
        except Exception as e:
            print("⚠️ lead_qualify loop:", e)
        finally:
            if lock_conn:
                try:
                    lock_conn.close()
                except Exception:
                    pass
        time.sleep(60)


_sc_last_purge = [0.0]


def _same_customer_chores(tenants: list) -> None:
    """Same customer (9 Dec 2026): the one-off look through each business's
    existing customers (10 customers a minute), and once a day the chat
    contacts that never became customers after 12 months go."""
    try:
        import same_customer as SC
        SC.ensure_tables()
        conn, cur = _db()
        try:
            cur.execute("SELECT tenant_id FROM sc_scans WHERE tenant_id = ANY(%s) AND finished", (tenants,))
            done = {r["tenant_id"] for r in cur.fetchall()}
        finally:
            cur.close(); conn.close()
        todo = [t for t in tenants if t not in done]
        if todo:
            n = SC.scan_existing(todo[0])          # a few customers a minute, so live chats aren't held up
            if n.get("done"):
                print(f"   [SAME-CUSTOMER] scan tenant={todo[0]} finished → {n['found']} to check")
        if time.time() - _sc_last_purge[0] > 86400:
            _sc_last_purge[0] = time.time()
            n = SC.purge_old_contacts()
            if n:
                print(f"   [SAME-CUSTOMER] {n} old chat contacts removed")
    except Exception as e:
        print("⚠️ same customer chores:", e)


def start():
    if not getattr(threading, "_phixtra_lead_qualify_started", False):
        threading._phixtra_lead_qualify_started = True  # type: ignore[attr-defined]
        threading.Thread(target=_loop, daemon=True).start()
