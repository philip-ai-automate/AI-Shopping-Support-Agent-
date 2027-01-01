"""
lead_qualify_ai.py — AI Lead Qualification, Phase 1 (30 Oct 2026, approved
plan https://claude.ai/artifact/1yo1cNY9ac33GpMRnXvnCp).

On WhatsApp and website chat the AI Sales Agent finds out, naturally while
it helps, the buying details the business asks for (CRM › Pipeline
Settings › AI Lead Qualification) that are still missing on the buyer's
lead. The portal (lead_qualify.py) reads the chat afterwards and saves the
answers on the lead.

Only for businesses whose plan has the "crm.ai_qualification" tick and
PhiXtra's own account, with AI Lead Qualification switched on.
"""
import os
import re
import time
from datetime import datetime, timezone

from db import get_db_connection

FEATURE_KEY = "crm.ai_qualification"
ALL_FIELDS = ["company", "business_type", "requirement", "quantity", "delivery_country", "timeline", "authority"]
QUESTIONS = {
    "company": "the name of their company",
    "business_type": "whether they are a wholesaler, distributor, retailer, reseller or the end user",
    "requirement": "exactly which products or services they need (model, specification, size)",
    "quantity": "how many / how much they need",
    "delivery_country": "where the order must be delivered (country and city)",
    "timeline": "when they intend to buy or need delivery",
    "authority": "whether they make the buying decision or buy for someone else (purchasing)",
}
# What on the lead answers each question.
LEAD_COLS = {"company": "customer_name", "business_type": "business_type", "requirement": "product_interest",
             "quantity": "quantity", "delivery_country": "delivery_country", "timeline": "purchase_timeline",
             "authority": "decision_maker_engaged"}

_cache = {}   # tenant_id -> (expires, settings or None)

def _settings(tenant_id: int):
    hit = _cache.get(tenant_id)
    if hit and hit[0] > time.time():
        return hit[1]
    s = None
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        ok = str(tenant_id) == (os.getenv("PLATFORM_TENANT_ID") or "").strip()
        if not ok:
            cur.execute("""SELECT 1 FROM tenants t JOIN plan_feature_grants g ON g.plan_id = t.plan_id
                            WHERE t.id=%s AND g.feature_key=%s LIMIT 1""", (tenant_id, FEATURE_KEY))
            ok = cur.fetchone() is not None
        if ok:
            s = {"enabled": True, "ask": list(ALL_FIELDS), "questions": []}
            try:
                cur.execute("SELECT settings FROM lead_qual_settings WHERE tenant_id=%s", (tenant_id,))
                r = cur.fetchone()
                raw = (r[0] if r else None) or {}
                if "enabled" in raw:
                    s["enabled"] = bool(raw["enabled"])
                if isinstance(raw.get("ask"), list):
                    s["ask"] = [f for f in ALL_FIELDS if f in raw["ask"]]
                s["points"] = raw.get("points") if isinstance(raw.get("points"), dict) else {}
                # The business's own qualifying questions (2026-10-30).
                s["questions"] = [q for q in (raw.get("questions") or [])
                                  if isinstance(q, dict) and q.get("id") and q.get("ask") and q.get("on", True)][:8]
            except Exception:
                conn.rollback()
            if not s["enabled"]:
                s = None
            else:
                # Quote requests only for a business with a product list (PhiXtra's own plans: none).
                try:
                    cur.execute("SELECT 1 FROM products WHERE tenant_id=%s AND is_active LIMIT 1", (tenant_id,))
                    s["quotes"] = cur.fetchone() is not None
                    if not s["quotes"]:
                        # WooCommerce / Shopify catalogues live in documents (type 'product'), 2026-11-12.
                        cur.execute("SELECT 1 FROM documents WHERE tenant_id=%s AND type='product' LIMIT 1", (tenant_id,))
                        s["quotes"] = cur.fetchone() is not None
                except Exception:
                    conn.rollback()
                    s["quotes"] = False
        cur.close()
    finally:
        conn.close()
    _cache[tenant_id] = (time.time() + 120, s)
    return s


def _known(tenant_id: int, session_id: str) -> dict:
    """The details already on this chat's lead (none yet = {})."""
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        try:
            cur.execute("""SELECT l.customer_name, l.business_type, l.product_interest, l.quantity,
                                  l.delivery_country, l.purchase_timeline, l.decision_maker_engaged, l.qual_answers, l.id
                             FROM lead_qual_sources q JOIN merchant_pipeline_leads l ON l.id = q.lead_id
                            WHERE q.tenant_id=%s AND q.source_key=%s""", (tenant_id, "chat:" + session_id))
            r = cur.fetchone()
            if not r:
                # Not read yet: a WhatsApp buyer already on the list, found by number.
                m = re.search(r"(\d{7,15})$", session_id) if session_id.startswith("wa-") else None
                if m:
                    cur.execute("""SELECT customer_name, business_type, product_interest, quantity,
                                          delivery_country, purchase_timeline, decision_maker_engaged, qual_answers, id
                                     FROM merchant_pipeline_leads
                                    WHERE tenant_id=%s AND dropped_at IS NULL
                                      AND (right(regexp_replace(COALESCE(whatsapp_number,''),'\\D','','g'),9)=%s
                                           OR right(regexp_replace(COALESCE(phone,''),'\\D','','g'),9)=%s)
                                    ORDER BY updated_at DESC NULLS LAST LIMIT 1""",
                                (tenant_id, m.group(1)[-9:], m.group(1)[-9:]))
                    r = cur.fetchone()
        except Exception:
            conn.rollback()
            r = None
        cur.close()
    finally:
        conn.close()
    if not r:
        return {}
    cols = ["customer_name", "business_type", "product_interest", "quantity", "delivery_country",
            "purchase_timeline", "decision_maker_engaged", "qual_answers", "lead_id"]
    return dict(zip(cols, r))


def _quote_mode(tenant_id: int, lead_id) -> str:
    """After handover the price belongs to the salesperson (Quotations,
    Phase 3): the AI doesn't discuss the quotation, it passes it on."""
    if not lead_id:
        return ""
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        try:
            cur.execute("""SELECT status, assigned_to, quote_number, ref_no, due_at FROM quote_requests
                            WHERE tenant_id=%s AND lead_id=%s AND status IN ('to_quote','quote_sent')
                              -- 18 Dec 2026 (user): not while a made-to-order request still misses details
                              AND NOT (COALESCE(rfq, FALSE) AND status='to_quote'
                                       AND COALESCE(jsonb_array_length(rfq_missing), 0) > 0)
                            ORDER BY id DESC LIMIT 1""", (tenant_id, lead_id))
            q = cur.fetchone()
        except Exception:
            conn.rollback()
            q = None
        cur.close()
    finally:
        conn.close()
    if not q:
        return ""
    status, person, number, ref_no, due = q
    who = (person or "").split()[0] if person and not person.startswith(("+", "Owner")) else "our sales team"
    if status == "to_quote":
        by = ""
        try:
            import quote_time
            r = quote_time.rules(int(tenant_id))
            if due and due > datetime.now(timezone.utc):
                by = f" by {quote_time.moment(r, due)}. Say this time exactly as written here"
        except Exception as e:
            print("⚠️ lead_qualify_ai quotation time:", e)
        return ("\n\nTHIS CUSTOMER'S QUOTATION: their quote request (R-%s) has been handed to %s, who is preparing the "
                "quotation. If they ask about it, say it is being prepared and will be sent to them%s. You may add products "
                "they ask for to their request, but never give a final price, a discount, a delivery cost or a delivery "
                "date: those come in the quotation. If they change something, repeat the change back to them. If they say the "
                "time has passed or that it is urgent, apologise once and set needs_handoff to true." % (ref_no, who, by))
    return ("\n\nTHIS CUSTOMER'S QUOTATION: a quotation (%s) has been sent to them by %s. Do NOT discuss, explain, "
            "change or negotiate its prices, discounts, payment terms or delivery, and never say whether a lower price "
            "is possible.\n"
            "- If they accept it or send a purchase order, thank them, ask for the purchase order number if they haven't given "
            "one, and set needs_handoff to true. Don't say the order is confirmed.\n"
            "- If they want a better price or a change, ask in the same reply what they would like, such as a target price or a "
            "new quantity, and set needs_handoff to true.\n"
            "- If they ask about its prices or terms, set needs_handoff to true.\n"
            "- If they decline it, thank them and ask once for the reason. Keep needs_handoff false.\n"
            "- If they want something new, collect the product, quantity, delivery place and date as a new request.\n"
            "You may still answer general questions about products and stock." % (number or "R-%s" % ref_no, who))


_qcache = {}   # tenant_id -> (expires, bool): Quotations and a product list


def _quotes_without_crm(tenant_id: int) -> bool:
    """18 Dec 2026 (user): Quotations (plan tick or add-on) and a product list, also
    without AI Lead Qualification: the chat reader makes their quotation requests too."""
    hit = _qcache.get(tenant_id)
    if hit and hit[0] > time.time():
        return hit[1]
    ok = False
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        try:
            ok = str(tenant_id) == (os.getenv("PLATFORM_TENANT_ID") or "").strip()
            if not ok:
                cur.execute("""SELECT 1 FROM tenants t JOIN plan_feature_grants g ON g.plan_id=t.plan_id
                                WHERE t.id=%s AND g.feature_key='quotes.page'
                               UNION ALL
                               SELECT 1 FROM tenant_addons ta
                                 JOIN addon_feature_grants ag ON ag.addon_slug=ta.addon_slug AND ag.feature_key='quotes.page'
                                 JOIN plan_addons pa ON pa.slug=ta.addon_slug AND pa.is_active
                                WHERE ta.tenant_id=%s AND ta.status IN ('active','trial')
                                  AND (ta.status <> 'trial' OR ta.trial_ends_at IS NULL OR ta.trial_ends_at > NOW())
                                LIMIT 1""", (tenant_id, tenant_id))
                ok = cur.fetchone() is not None
            if ok:
                cur.execute("SELECT 1 FROM products WHERE tenant_id=%s AND is_active LIMIT 1", (tenant_id,))
                ok = cur.fetchone() is not None
                if not ok:
                    cur.execute("SELECT 1 FROM documents WHERE tenant_id=%s AND type='product' LIMIT 1", (tenant_id,))
                    ok = cur.fetchone() is not None
        except Exception:
            conn.rollback()
            ok = False
        cur.close()
    finally:
        conn.close()
    _qcache[tenant_id] = (time.time() + 120, ok)
    return ok


def quote_state(tenant_id: int, session_id: str):
    """For quote_process.py (18 Dec 2026): None when the listed-products quotation
    part isn't added, else {"after"}. Added with AI Lead Qualification (as
    block 4 was) and, since 18 Dec, for every business with Quotations and products.
    Never raises."""
    try:
        s = _settings(int(tenant_id))
        if not (s and s.get("quotes")):
            if not _quotes_without_crm(int(tenant_id)):
                return None
            s = {}
        known = _known(int(tenant_id), session_id or "") if session_id else {}
        return {"after": _quote_mode(int(tenant_id), known.get("lead_id"))}
    except Exception as e:
        print("⚠️ lead_qualify_ai.quote_state:", e)
        return None


# Asked by the quotation process (quote_process.py) when it is in the chat: product, quantity,
# delivery and when needed. CRM lead qualification doesn't ask them again (decided 18 Dec 2026).
QUOTE_ASKS = ("requirement", "quantity", "delivery_country", "timeline")


def _by_importance(s: dict) -> list:
    """The details to ask, the ones the business gives most points first (31 Dec 2026)."""
    pts = {"requirement": 20, "commercial": 20, "timeline": 20, "authority": 15, "location": 10, **(s.get("points") or {})}
    crit = {"requirement": "requirement", "quantity": "commercial", "delivery_country": "location", "timeline": "timeline",
            "authority": "authority"}
    return sorted(s["ask"], key=lambda f: (f == "company", -float(pts.get(crit.get(f, ""), 0) or 0)))


def addon(tenant_id: int, session_id: str, quote_part: bool = True, quote_process_on: bool = False) -> str:
    """Extra instruction for this chat, or ''. Never raises.
    quote_part=False (18 Dec 2026): without the QUOTE REQUESTS text, which
    quote_process.py now writes; the chat then gets QUALIFYING THE BUYER only."""
    try:
        s = _settings(int(tenant_id))
        if not s:
            return ""
        quote = ""
        known = _known(int(tenant_id), session_id or "") if session_id else {}
        if s.get("quotes"):
            mode = _quote_mode(int(tenant_id), known.get("lead_id"))
            if mode:
                quote = mode       # after handover: no price talk, replaces the quote-request rules
        if not quote_part:
            quote = ""
        if not (s["ask"] or s.get("questions")):
            return quote
        missing = []
        for f in _by_importance(s):
            if quote_process_on and f in QUOTE_ASKS:
                continue
            v = known.get(LEAD_COLS[f])
            if f == "company" and v and (str(v).startswith("+") or "@" in str(v)):
                v = None        # the lead is only named after their number / email
            if not v:
                missing.append(QUESTIONS[f])
        answered = known.get("qual_answers") or {}
        for q in s.get("questions") or []:
            if not (answered.get(q["id"]) or {}).get("answer"):
                missing.append(str(q["ask"])[:200])
        if not missing:
            return quote
        return quote + (
            "\n\nQUALIFYING THE BUYER: when the customer shows interest in buying (asks about products, prices, "
            "stock, quantities or delivery), also find out, naturally, while you help them, the buying details "
            "below that they have not told you yet in this conversation. Rules: first answer what they asked; then "
            "ask at most ONE short, friendly question per reply; never ask for something they already said or that you can "
            "tell from their message, email signature or customer record; never "
            "ask these questions when they are only asking a general question, are not a buyer, or are upset. Never hold back "
            "an answer or a quotation for these details, and if you are asking for quotation details in this reply, leave "
            "these questions out. If they ignore a question, don't repeat it. Ask in the customer's language.\n"
            "Still to find out: " + "; ".join(missing) + "."
        )
    except Exception as e:
        print("⚠️ lead_qualify_ai.addon:", e)
        return ""
