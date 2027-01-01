"""
unavailable.py — products a business has set to Inactive in HubSpot, and prices that depend on the
quantity (HubSpot step 2, items 2 and 3, 25 Dec 2026).

An inactive product is a document of type 'product_inactive' (own_products_ai). Everything that reads
products reads type 'product', so it is never quoted. Only this file, the photo reading and the
guardrail know it: your AI Agent says it isn't available and offers close matches that are active,
from the business's own products. With no close match it says so and offers nothing else.
"""
import json
import re

import psycopg2.extras

import price_tiers as T
from db import get_db_connection

TYPE = "product_inactive"
_SMALL = {"mm", "cm", "x", "the", "of", "a", "an", "and", "for", "with", "in", "pcs", "off", "no"}


def tokens(text) -> set:
    """'Hex bolts M12 x 60' → {'hex', 'bolt', 'm', '12', '60'}"""
    out = set()
    for w in re.findall(r"\d+(?:\.\d+)?|[^\W\d_]+", str(text or "").lower().replace("×", "x")):
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        if w not in _SMALL:
            out.add(w)
    return out


def find(tenant_id: int, query: str, q_vec=None, k: int = 3) -> list:
    """The inactive products closest to the message ([] straight away for a business with none)."""
    import search as S
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM documents WHERE tenant_id=%s AND type=%s LIMIT 1", (int(tenant_id), TYPE))
        if not cur.fetchone():
            return []
        cur.close()
        only, q = [f"type = '{TYPE}'"], S._clean_search_query(query)
        rows = S._run_keyword_search(conn, int(tenant_id), q, k * 2, only, [])
        if q_vec is None:
            try:
                q_vec = S._embed_query(query)
            except Exception as e:
                print("⚠️ unavailable embedding:", e)
        if q_vec is not None:
            rows = S._rrf_merge(S._run_vector_search(conn, int(tenant_id), q_vec, k * 2, only, []), rows, k)
        return [dict(r) for r in rows[:k]]
    except Exception as e:
        print("⚠️ unavailable.find:", e)
        return []
    finally:
        conn.close()


def asked_for(name: str, message: str, listed, products: list):
    """The inactive product the customer means, or None. It must fit their words better than every
    active product: "M12 bolts" is not the 60 mm one when a 50 mm one is on the list."""
    return _means(name, message, listed, [d for d in products if d.get("type") == TYPE],
                  [d for d in products if d.get("type") != TYPE])


def out_of_stock(tenant_id: int, name: str, message: str, listed, products: list) -> str:
    """The name to use for an out-of-stock product the customer means ("" = none). As strict as
    asked_for: a product in stock that fits their words as well wins."""
    off = [d for d in products if d.get("type") == "product" and d.get("in_stock") is False]
    off = _stock_counted(tenant_id, off)
    if not off:
        return ""
    ids = {d.get("id") for d in off}
    on = [d for d in products if d.get("type") == "product" and d.get("id") not in ids]
    first = _means(name, message, listed, off, on)
    if not first:
        return ""
    # several sizes fit and all are out: the customer's own words, not one size
    more = _means(name, message, None, [d for d in off if d is not first], on)
    return str(name if more else first.get("title") or name)[:120]


def _stock_counted(tenant_id: int, docs: list) -> list:
    """Without the Business Central items that have no stock count there: 0 only means "not counted"."""
    ids = {str(d["id"]).rsplit("-", 1)[-1]: d for d in docs if str(d.get("id") or "").startswith(f"man-{int(tenant_id)}-")}
    if not ids:
        return docs
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("""SELECT id::text FROM products WHERE tenant_id=%s AND id::text = ANY(%s) AND source_ref LIKE 'bc:%%'
                              AND COALESCE(attributes,'') NOT LIKE '%%"bc_counted": true%%'""", (int(tenant_id), list(ids)))
            skip = {ids[x[0]].get("id") for x in cur.fetchall()}
        finally:
            conn.close()
    except Exception as e:
        print("⚠️ unavailable stock count:", e)
        return []
    return [d for d in docs if d.get("id") not in skip]


def stock_reply(tenant_id: int) -> str:
    """The business's own reply for an item that is out of stock (Set up your AI Agent). "" = not written yet."""
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT data->>'stock_reply' FROM ai_business_profile WHERE tenant_id=%s", (int(tenant_id),))
            x = cur.fetchone()
        finally:
            conn.close()
        return ((x[0] if x else "") or "").strip()[:300]
    except Exception as e:
        print("⚠️ unavailable stock reply:", e)
        return ""


def _means(name: str, message: str, listed, off: list, active: list):
    if not off:
        return None
    on = [tokens(f"{d.get('title')} {d.get('content')}") for d in active]

    def fits(want, d):
        if not want:
            return False
        have = tokens(f"{d.get('title')} {d.get('content')}")
        nums = {t for t in want if t[0].isdigit()}
        mine = len(want & have) / len(want)
        return nums <= have and mine >= 0.5 and all(mine > len(want & o) / len(want) for o in on)

    first = sorted(off, key=lambda d: d is not listed)
    want = tokens(name)
    for d in first:
        if fits(want, d):
            return d
    if listed and any(d is listed for d in off):        # the size is in their message, not in the short name
        have = tokens(f"{listed.get('title')} {listed.get('content')}")
        more = {t for t in tokens(message) if t[0].isdigit() and t in have}
        if more and fits(want | more, listed):
            return listed
    return None


def close_matches(tenant_id: int, title: str) -> list:
    """Active products of the same kind, from this business only (photo_read's own check)."""
    import photo_read as pr
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        docs = pr._docs(cur, tenant_id, pr._text_ids(tenant_id, title))
        rules = pr._rules(cur, tenant_id)
        cands = [pr.candidate(cur, tenant_id, d, False, rules) for d in docs.values()]
    finally:
        cur.close(); conn.close()
    return pr._same_kind(title, "", cands)


def tiers_for(cur, tenant_id: int, product_id):
    """The price tiers of a portal product, or None."""
    cur.execute("SELECT attributes FROM products WHERE tenant_id=%s AND id::text=%s", (int(tenant_id), str(product_id)))
    r = cur.fetchone()
    return T.of({"attributes": (r["attributes"] if isinstance(r, dict) else r[0]) if r else None})


def money(tenant_id: int, currency: str):
    from search import _fmt_currency_val
    return lambda v: _fmt_currency_val(v, currency or "", tenant_id)


_QTY = re.compile(r"(?<![\w.,/\-])(\d[\d,]*(?:\.\d+)?)(?=\s*(?:pcs|pieces|units|off|x)?(?:$|[^\w/\-]))", re.I)


def quantities(texts: list) -> list:
    out = []
    for t in texts:
        for m in _QTY.finditer(str(t or "")):
            v = m.group(1).rstrip(",").replace(",", "")
            try:
                f = float(v)
            except ValueError:
                continue
            if 0 < f <= 1e7 and f not in out:
                out.append(f)
    return out


def price_note(tenant_id: int, message: str, history: list, docs: list) -> str:
    """The price for the customer's quantity, worked out here in code from the business's own tiers."""
    hits = [d for d in docs or [] if (d.get("type") == "product") and "Price by quantity (" in (d.get("content") or "")]
    if not hits:
        return ""
    texts = [message] + [h.get("content") for h in reversed(history or [])
                         if isinstance(h, dict) and h.get("role") == "user"][:3]
    qs, lines = quantities(texts), []
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        for d in hits:                    # every product with quantity prices (26 Dec 2026)
            if sum(map(len, lines)) > 20000:      # what the AI can read with the rest
                break
            t = tiers_for(cur, tenant_id, str(d["id"]).split("-", 2)[-1])
            for q in qs if t else []:
                w = T.words(t, q, money(tenant_id, d.get("currency") or ""))
                if w:
                    lines.append(f"PRICE FROM THE PRICE RULES — {d.get('title')} (for {q:g}): {w} "
                                 "(worked out by PhiXtra from the business's own price tiers)")
        cur.close()
    finally:
        conn.close()
    return ("\n\n[PRICE BY QUANTITY] The price of some products depends on how many the customer wants (the business data "
            "says \"Price by quantity\"). When the customer asks the price of one: if they have said how many, give the "
            "price for that quantity, exactly as worked out below. If they haven't said how many, don't give a price "
            "yet: ask how many they need."
            + ("\nThe lines below are for the numbers in the customer's messages; use the one that is their quantity.\n"
               + "\n".join(lines) if lines else ""))


# ── what this customer was already told ─────────────────────────────────────

def told(tenant_id: int, session_id: str) -> list:
    """The products on this customer's open quotation they were told are no longer available, with what was offered
    (portal: quote_unavailable.py sends that message). Never raises."""
    try:
        conn = get_db_connection()
    except Exception as e:
        print("⚠️ unavailable.told:", e)
        return []
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT to_regclass('quote_unavailable') IS NOT NULL AS ok")
        if not cur.fetchone()["ok"]:
            return []
        m = re.fullmatch(r"em-\d+-(\d+)", session_id or "")
        cur.execute("""SELECT u.name, u.match_name, u.match_price FROM quote_unavailable u
                         JOIN quote_requests r ON r.id=u.request_id AND r.status='to_quote'
                        WHERE u.tenant_id=%s AND u.told_at IS NOT NULL AND u.status IN ('told','unclear','answered')
                          AND (r.lead_id IN (SELECT lead_id FROM lead_qual_sources WHERE tenant_id=%s AND source_key=%s)
                               OR r.lead_id IN (SELECT lead_id FROM email_threads WHERE tenant_id=%s AND id=%s))
                        ORDER BY u.id LIMIT 10""",
                    (int(tenant_id), int(tenant_id), "chat:" + session_id, int(tenant_id), int(m.group(1)) if m else None))
        return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        print("⚠️ unavailable.told:", e)
        return []
    finally:
        conn.close()


def told_note(rows: list) -> str:
    if not rows:
        return ""
    return ("\n\n[ALREADY SAID TO THIS CUSTOMER ABOUT THEIR QUOTATION] These messages were sent by the business and are correct:\n"
            + "\n".join(f"- {r['name']} is no longer available. " + (
                f"They were offered {r['match_name']} at {r['match_price']} instead, or to have it left out." if r["match_name"] else
                "They were asked if they want the quotation without it.") for r in rows)
            + "\nNever correct, take back or apologise for this. When their message answers it, thank them and confirm in one "
              "short sentence what they chose; their quotation is changed to match. Don't say again that it is not available. "
              "Their answer is not a hand-over: set needs_handoff to false for it.")


def without_told(statuses: list, rows: list) -> list:
    names = {" ".join(sorted(tokens(r["name"]))) for r in rows}
    return [s for s in statuses if s.get("status") != "inactive" or " ".join(sorted(tokens(s.get("title")))) not in names]
