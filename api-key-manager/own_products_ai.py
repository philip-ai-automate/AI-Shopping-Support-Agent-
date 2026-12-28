"""Products a business adds itself (My Products, or the WhatsApp sign-up chat)
reach the AI (2026-10-25).

Before this they lived only in the products table, which the WhatsApp ORDER
flow reads but the AI's answers never search (they search documents). So a
business that added products by hand still got "we don't have that".

Each hand-added product gets one document 'man-<tenant>-<products.id>'.
Products that came from an uploaded list already have their own 'xls-'
document (same name), so they are skipped here. Only rows that changed are
written, so the 5-minute run (cron: own_products_ai.py --all) is cheap.
"""
import sys

import psycopg2.extras

from db import get_db_connection
import price_tiers as _tiers
import selling_currency as _selling_currency


def _prefix(tenant_id: int) -> str:
    return f"man-{int(tenant_id)}-"


def _untracked_xero(p) -> bool:
    """A Xero item without stock tracking is always available (Xero keeps no count)."""
    if str(p.get("source_ref") or "").startswith("hubspot:"):
        return True                       # HubSpot keeps no stock count (19 Dec 2026)
    if not str(p.get("source_ref") or "").startswith("xero:"):
        return False
    try:
        import json
        return not json.loads(p.get("attributes") or "{}").get("tracked")
    except (TypeError, ValueError):
        return True


def _unit_money(v, code) -> str:
    return _selling_currency.currency_label((code or "GBP").upper())["prefix"] + _selling_currency.unit_digits(v)


def _own_sku(p) -> str:
    """The SKU of a product added by hand (an app's SKU is already in its description)."""
    if p.get("source_ref"):
        return ""
    import product_hand
    return product_hand.sku(p)


def _extras_text(m, tiers, currency) -> str:
    """What is added to the price of a product kept in stock (26 Dec 2026), and its smallest order."""
    import rfq_price
    out = []
    if tiers and tiers["tiers"][0][0] > 1 and not (m or {}).get("min_qty"):
        out.append(f"Smallest order: {tiers['tiers'][0][0]:,}")
    r = (m or {}).get("rules") or {}
    add = [f"{rfq_price.cond_label(x['cond'], m.get('details'))}: {_unit_money(x['price'], currency)} more each" for x in r.get("extras") or []]
    add += [f"{x['label']}: {_unit_money(x['price'], currency)} once for the order"
            + ("" if x["cond"].get("op") == "always" else f" when {rfq_price.cond_label(x['cond'], m.get('details'))}") for x in r.get("oneoffs") or []]
    if add:
        out.append("Added to the price: " + "; ".join(add))
    return "\n".join(out)


def _mto_text(m) -> str:
    """RFQ Agent (17 Dec 2026): what the customer can choose, written into the
    product's entry so the AI Agent and its reply check both read it as the
    business's own product facts."""
    if not m:
        return ""
    import rfq_agent
    out = []
    for d in m.get("details") or []:
        if d.get("type") == "file":
            t = f"Can include the customer's own {d['name'].lower()}: they send " + (d.get("what") or "a photo or file")
        elif d.get("type") == "place":
            t = (f"{d['name']}: to the customer's own place; the customer gives the "
                 + rfq_agent.PLACE_WORDS.get(d.get("ask"), "Full address").lower())
        else:
            t = "Customer chooses " + d["name"] + ": " + rfq_agent.summary(d)
        out.append(t)
    if m.get("min_qty"):
        out.append("Minimum quantity: %g" % float(m["min_qty"]))
    if m.get("lead_days"):
        out.append(f"Lead time: {int(m['lead_days'])} days")
    return "\n".join(out)


def sync(tenant_id: int) -> tuple[int, int]:
    """Bring this business's hand-added products onto the AI.
    Returns (written, removed)."""
    tenant_id = int(tenant_id)
    prefix = _prefix(tenant_id)
    currency = _selling_currency.tenant_currency(tenant_id) or None
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        # Products in Xero (M5, 27 Nov 2026): while the business's Xero items are its
        # products, ONLY they reach the AI (hand-added ones stay listed, unused);
        # otherwise Xero copies never do (a disconnected Xero's prices go stale).
        # HubSpot (19 Dec 2026): the same for HubSpot products (one connected app at a time).
        import hubspot_link as _H
        ext = _H.product_prefix(cur, tenant_id)
        # Names the Excel upload already brought are left out. Read on their own (25 Dec 2026):
        # compared inside one query, this took 12 s right after a first import of 5,000 products.
        cur.execute("""SELECT DISTINCT title FROM documents
                        WHERE tenant_id = %s AND id LIKE %s AND type IN ('product', 'product_off')
                          AND title IS NOT NULL""", (tenant_id, f"xls-{tenant_id}-%"))
        uploaded = {r["title"] for r in cur.fetchall()}
        # Set to Inactive in HubSpot (25 Dec 2026) or Discontinued in the sheet (27 Dec 2026): kept as 'product_inactive', so your AI Agent can say it
        # isn't available. Nothing that reads type 'product' sees it, so it is never quoted.
        cur.execute("""SELECT p.is_active, p.id, p.name, p.description, p.price, p.stock_quantity, p.category,
                              p.image_url, p.currency, p.is_service, p.price_on_request, p.source_ref, p.attributes
                         FROM products p
                        WHERE p.tenant_id = %s
                          AND (p.is_active OR ((p.source_ref LIKE 'hubspot:%%' OR p.source_ref LIKE 'xl:%%' OR p.source_ref LIKE 'gs:%%') AND p.attributes LIKE '%%"inactive": true%%'))
                          AND """ + _H.product_filter_sql(ext).format(a="p."), (tenant_id,))
        rows = [r for r in cur.fetchall() if r["name"] not in uploaded]
        cur.execute("""SELECT id, type, title, content, price_min, in_stock, categories_text, image_url, currency
                         FROM documents WHERE tenant_id = %s AND id LIKE %s""", (tenant_id, prefix + "%"))
        before = {r["id"]: r for r in cur.fetchall()}
        written, now_ids = 0, set()
        # Autonomous RFQ Agent (17 Dec 2026): made-to-order products are always
        # available and have no list price for the AI Agent (the team prices each request).
        mto_ids, mto_rows = set(), {}
        try:
            cur.execute("SELECT to_regclass('product_mto') IS NOT NULL AS ok")
            if cur.fetchone()["ok"]:
                cur.execute("SELECT to_jsonb(m) AS m FROM product_mto m WHERE tenant_id=%s", (tenant_id,))
                mto_rows = {r["m"]["product_id"]: r["m"] for r in cur.fetchall()}
                mto_ids = {k for k, m in mto_rows.items() if m.get("made", True)}
        except Exception:
            conn.rollback()
        for p in rows:
            doc_id = prefix + str(p["id"])
            now_ids.add(doc_id)
            name = (p["name"] or "").strip()
            cat = (p["category"] or "").strip()
            desc = (p["description"] or "").strip()
            # Services (2026-10-25): always available; "Price: on request"
            # tells the AI to pass price questions to the team.
            # what is asked and priced per request is only for products added by hand (26 Dec 2026)
            row = None if p["source_ref"] else mto_rows.get(str(p["id"]))
            mto = bool(row) and str(p["id"]) in mto_ids
            off = not p["is_active"]
            tiers = None if (mto or off) else _tiers.of(p)      # HubSpot price tiers (25 Dec 2026)
            lines = (name, "Type: Service" if p["is_service"] else "",
                     ("Made to order: made to the customer's own details; the price is worked out from the "
                      "business's order sizes and extras once every detail is known"
                      if mto and row.get("price_method") == "rules"
                      and (row.get("rules") or {}).get("bands")
                      else "Made to order: made to the customer's own details; the team prices each request") if mto else "",
                     _mto_text(row),
                     # not for made-to-order: "on request" makes the AI Agent hand the chat over (17 Dec test)
                     "Price: on request (the team confirms the price)" if (p["price_on_request"] and not mto and not off and not tiers) else "",
                     _tiers.facts(tiers, lambda v, c=(p["currency"] or currency): _unit_money(v, c)) if tiers else "",
                     "" if mto or off else _extras_text(row, tiers, p["currency"] or currency),
                     f"SKU: {_own_sku(p)}" if _own_sku(p) else "", f"Category: {cat}" if cat else "", desc)
            want = {
                "type": "product_inactive" if off else "product",
                "title": name[:512],
                "content": "\n".join(x for x in lines if x),
                "price_min": (float(p["price"]) if p["price"] and float(p["price"]) > 0
                              and not p["price_on_request"] and not mto and not off else None),
                "in_stock": mto or bool(p["is_service"]) or int(p["stock_quantity"] or 0) > 0 or _untracked_xero(p),
                "categories_text": cat or None,
                "image_url": p["image_url"] or None,
                "currency": p["currency"] or currency,
            }
            old = before.get(doc_id)
            if old and old["type"] == "product_off" and not off:
                want["type"] = "product_off"
            if old and all((float(old[k]) if k == "price_min" and old[k] is not None else old[k]) == v
                           for k, v in want.items()):
                continue
            cur.execute("""
                INSERT INTO documents (id, tenant_id, type, title, content, price_min, price_max, in_stock,
                                       categories_text, image_url, currency, updated_by, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'my-products', NOW())
                ON CONFLICT (tenant_id, id) DO UPDATE SET
                    type = EXCLUDED.type, title = EXCLUDED.title, price_min = EXCLUDED.price_min, price_max = EXCLUDED.price_max,
                    in_stock = EXCLUDED.in_stock, categories_text = EXCLUDED.categories_text,
                    image_url = EXCLUDED.image_url, currency = EXCLUDED.currency, updated_by = EXCLUDED.updated_by,
                    updated_at = NOW(),
                    content = EXCLUDED.content,
                    embedding = CASE WHEN documents.content IS DISTINCT FROM EXCLUDED.content
                                       OR documents.title IS DISTINCT FROM EXCLUDED.title
                                     THEN NULL ELSE documents.embedding END
            """, (doc_id, tenant_id, want["type"], want["title"], want["content"], want["price_min"], want["price_min"],
                  want["in_stock"], want["categories_text"], want["image_url"], want["currency"]))
            written += 1
        gone = [i for i in before if i not in now_ids]
        if gone:
            cur.execute("DELETE FROM documents WHERE tenant_id = %s AND id = ANY(%s)", (tenant_id, gone))
        conn.commit()
        return written, len(gone)
    finally:
        cur.close()
        conn.close()


def sync_all() -> None:
    """Every business with hand-added products, or with old ones to remove."""
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""SELECT DISTINCT tenant_id FROM products
                   UNION SELECT DISTINCT tenant_id FROM documents WHERE id LIKE 'man-%%'""")
    ids = [r[0] for r in cur.fetchall()]
    cur.close()
    conn.close()
    for tid in ids:
        try:
            w, g = sync(tid)
            if w or g:
                print(f"own_products_ai tenant={tid} written={w} removed={g}")
        except Exception as e:
            print(f"⚠️ own_products_ai tenant={tid}: {e}")


if __name__ == "__main__":
    if "--all" in sys.argv:
        sync_all()
    elif len(sys.argv) > 1:
        print(sync(int(sys.argv[1])))
