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

# Quotations (Intelligent RFQ Phase 2, 30 Oct 2026): how soon the business
# promises a quotation (Quotations › Quotation settings), in the buyer's words.
QUOTE_WHEN = {"30m": "within about 30 minutes in working hours", "1h": "within about an hour in working hours",
              "2h": "within about 2 hours in working hours", "4h": "within about 4 hours in working hours",
              "same_day": "by the end of the working day", "next_day": "by the end of the next working day"}


def _quote_when(tenant_id: int) -> str:
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        try:
            cur.execute("SELECT settings->>'target' FROM quote_settings WHERE tenant_id=%s", (tenant_id,))
            r = cur.fetchone()
        except Exception:
            conn.rollback()
            r = None
        cur.close()
    finally:
        conn.close()
    return QUOTE_WHEN.get((r or [None])[0] or "1h", QUOTE_WHEN["1h"])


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
                # The business's own qualifying questions (2026-10-30).
                s["questions"] = [q for q in (raw.get("questions") or [])
                                  if isinstance(q, dict) and q.get("id") and q.get("ask") and q.get("on", True)][:8]
            except Exception:
                conn.rollback()
            if not s["enabled"]:
                s = None
            else:
                s["quote_when"] = _quote_when(tenant_id)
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
            cur.execute("""SELECT status, assigned_to, quote_number, ref_no FROM quote_requests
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
    status, person, number, ref_no = q
    who = (person or "").split()[0] if person and not person.startswith(("+", "Owner")) else "our sales team"
    if status == "to_quote":
        return ("\n\nTHIS CUSTOMER'S QUOTATION: their quote request (R-%s) has been handed to %s, who is preparing the "
                "quotation. If they ask about it, say it is being prepared and will be sent to them. You may add products "
                "they ask for to their request, but never give a final price, a discount, a delivery cost or a delivery "
                "date: those come in the quotation." % (ref_no, who))
    return ("\n\nTHIS CUSTOMER'S QUOTATION: a quotation (%s) has been sent to them by %s. Do NOT discuss, explain, "
            "change or negotiate its prices, discounts, payment terms or delivery, and never say whether a lower price "
            "is possible. If they ask about any of that, or accept or decline it, thank them and say you have passed "
            "their message to %s, who will reply to them. You may still answer general questions about products and "
            "stock." % (number or "R-%s" % ref_no, who, who))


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
    part isn't added, else {"when", "after"}. Added with AI Lead Qualification (as
    block 4 was) and, since 18 Dec, for every business with Quotations and products.
    Never raises."""
    try:
        s = _settings(int(tenant_id))
        if not (s and s.get("quotes")):
            if not _quotes_without_crm(int(tenant_id)):
                return None
            s = {"quote_when": _quote_when(int(tenant_id))}
        known = _known(int(tenant_id), session_id or "") if session_id else {}
        return {"when": s.get("quote_when", QUOTE_WHEN["1h"]), "after": _quote_mode(int(tenant_id), known.get("lead_id"))}
    except Exception as e:
        print("⚠️ lead_qualify_ai.quote_state:", e)
        return None


# Asked by the quotation process (quote_process.py) when it is in the chat: product, quantity,
# delivery and when needed. CRM lead qualification doesn't ask them again (decided 18 Dec 2026).
QUOTE_ASKS = ("requirement", "quantity", "delivery_country", "timeline")


def addon(tenant_id: int, session_id: str, quote_part: bool = True, quote_process_on: bool = False) -> str:
    """Extra instruction for this chat, or ''. Never raises.
    quote_part=False (18 Dec 2026): without the QUOTE REQUESTS text, which
    quote_process.py now writes; the chat then gets QUALIFYING THE BUYER only."""
    try:
        s = _settings(int(tenant_id))
        if not s:
            return ""
        quote = "" if not s.get("quotes") else (
            "\n\nQUOTE REQUESTS: when the customer asks for prices or a quotation for specific products, make sure "
            "you know, for each product, how many they need; then where it must be delivered and by when; and, on "
            "website chat, the email address to send the quotation to (on WhatsApp it can come here). Ask only for "
            "what is missing, one short question per reply, in the customer's language. Once you have it, tell them "
            "their request has gone to the sales team and the quotation will be sent to them "
            + s.get("quote_when", QUOTE_WHEN["1h"]) + ". You may give list prices exactly as listed, but never "
            "offer a discount, a final price, a delivery cost or a delivery date of your own: those come in the "
            "quotation from the sales team. Always ask when they need it if they haven't said (board 14, 9 Dec "
            "2026), and never promise a date for the order or its delivery."
        )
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
        for f in s["ask"]:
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
            "stock, quantities or delivery), also find out — naturally, while you help them — the buying details "
            "below that they have not told you yet in this conversation. Rules: first answer what they asked; then "
            "ask at most ONE short, friendly question per reply; never ask for something they already said; never "
            "ask these questions when they are only asking a general question, are not a buyer, or are upset; "
            "never make them feel interrogated, and don't ask at all once they have given everything; ask in the "
            "customer's language. A buyer who sends a full request (product, quantity, where and when) is not asked "
            "anything more except what is truly missing.\n"
            "Still to find out: " + "; ".join(missing) + "."
        )
    except Exception as e:
        print("⚠️ lead_qualify_ai.addon:", e)
        return ""
