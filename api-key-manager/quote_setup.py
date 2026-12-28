"""quote_setup.py — RFQ Agent › Set up quotations (26 Dec 2026, mock-up VZKJdNtoNSPKM3gGzSdVKB, screens 1-4):
four short steps shown in place of Requests until they are finished. Nothing is kept twice: each step
saves where the full page for it saves (HubSpot fields, Quotation settings, Business details, Quotation design)."""
import psycopg2.extras

from db import get_db_connection

STEPS = [("Your products", "Where they come from"), ("Check your fields", "Only when an app or sheet is connected"),
         ("Approval time", "How long your team needs"), ("Your details", "What prints on the quotation")]
SHEETS = {"xl": "Excel", "gs": "Google Sheets"}


def _db():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def needed(tenant_id: int, s: dict) -> bool:
    """Not finished yet, and no request has come in (a business already working with quotations is set up)."""
    if s.get("setup_done"):
        return False
    conn, cur = _db()
    try:
        cur.execute("SELECT 1 FROM quote_requests WHERE tenant_id=%s LIMIT 1", (int(tenant_id),))
        return cur.fetchone() is None
    finally:
        cur.close(); conn.close()


def fields_step(ps: dict, src: str = "") -> str:
    """'hubspot', 'xero', 'xl' or 'gs' when step 2 has something to check, else ''."""
    k = ps.get("source")
    if src in ("hubspot", "xero") and src != k and ps.get(src + "_connected"):
        return src                                # connected and chosen here, not live yet
    return k if k in ("hubspot", "xero", "xl", "gs") else ""


def picks(ps: dict, u: dict) -> list:
    """The places products can come from: {k, name, sub, tip, on} and how to choose it: href, or post + ask
    (`need` = the page a person must be allowed to open). u: the links, from the route."""
    src, held, out = ps.get("source"), ps.get("held") or {}, []
    app = src in ("hubspot", "xero", "bc", "xl", "gs")

    def add(k, name, sub, tip, need="", **go):
        out.append({"k": k, "name": name, "sub": sub, "tip": tip, "on": src == k, "need": need, **go})

    for k, name, con, tip in (
            ("hubspot", "HubSpot", ps.get("hubspot_connected"), "Products, prices and your own fields are read from HubSpot."),
            ("bc", "Business Central", ps.get("bc_connected"), "Items and prices are read from Business Central."),
            ("xero", "Xero", ps.get("xero_connected"), "Items and prices are read from Xero."),
            ("xl", "Excel", ps.get("xl_connected"), "Products and prices are read from your sheet on OneDrive or SharePoint."),
            ("gs", "Google Sheets", ps.get("gs_connected"), "Products and prices are read from your Google Sheet.")):
        add(k, name, "Connected" if con else "Not connected yet", tip, u[k][0],
            href=u["fields"] + k if k in ("hubspot", "xero") and con else u[k][1])
    kind = ps.get("shop_kind")
    for k, name in (("woocommerce", "WooCommerce"), ("shopify", "Shopify")):
        if kind and kind != k:
            continue
        on = src == "shop" and kind == k
        go = {"href": u["site"][1]} if not kind else {}
        if kind and not on:
            if held.get("shop"):
                go = {"post": u["off"], "ask": "Use your store\u2019s products again?"}
            elif app:
                go = {"post": u["off"], "ask": "Use your store\u2019s products?"}
            elif ps.get("wp_products_url") or ps.get("plugin_url"):
                go = {"href": ps.get("wp_products_url") or ps["plugin_url"], "out": True}
        out.append({"k": k, "name": name, "sub": "Connected" if kind else "Not connected yet", "on": on,
                    "tip": f"Products, options and prices are read from your {name} store.", "need": "" if kind else u["site"][0], **go})
    if not kind:
        w = {"post": u["off"], "ask": "Use your website\u2019s products again?"} if held.get("site") else (
            {"post": u["read_site"], "field": ("action", "on"), "ask": "Read products from your website?"} if ps.get("can_read_site") and not app
            else {"href": u["site"][1]} if not ps.get("website_connected") else {})
        if src == "site" or w:
            add("site", "Your website", "Connected" if ps.get("website_connected") else "Not connected yet",
                "Products and prices are read from your website\u2019s pages.", u["site"][0], **w)
    if src == "list" or not app or held.get("list"):
        add("list", "Your product list", "An Excel or CSV file you upload", "You upload your list again when something changes.", u["list"][0],
            **({"post": u["off"], "ask": "Use your uploaded list again?"} if held.get("list") else {"href": u["list"][1]}))
    hand = {"post": u["off"], "ask": "Add products by hand instead?"} if app else {"href": u["own"][1]} if src not in ("site",) else {}
    out.append({"k": "own", "name": "Added here by hand", "sub": "You type each product", "on": src == "own" or not src, "need": u["own"][0],
                "tip": "For a business without an app or store. You add each product and its price in PhiXtra.", **hand})
    return out


# ── step 4: what prints on the quotation ────────────────────────────────────

def details(tenant_id: int) -> dict:
    """The business name and address in their own boxes, from the same place the quotation takes them."""
    conn, cur = _db()
    try:
        cur.execute("""SELECT t.name, cp.registered_name, cp.trading_name, cp.address_line1, cp.city, cp.postcode, cp.reg_country,
                              c.company_name, c.billing_address_line1, c.billing_city, c.billing_postcode, c.billing_country
                         FROM tenants t LEFT JOIN company_profiles cp ON cp.tenant_id = t.id
                         LEFT JOIN LATERAL (SELECT * FROM customers WHERE tenant_id = t.id ORDER BY id LIMIT 1) c ON TRUE
                        WHERE t.id=%s""", (int(tenant_id),))
        r = cur.fetchone() or {}
    finally:
        cur.close(); conn.close()
    b = bool(r.get("billing_address_line1"))
    return {"name": r.get("company_name") or r.get("registered_name") or r.get("trading_name") or r.get("name") or "",
            "line1": (r.get("billing_address_line1") if b else r.get("address_line1")) or "",
            "city": (r.get("billing_city") if b else r.get("city")) or "",
            "postcode": (r.get("billing_postcode") if b else r.get("postcode")) or "",
            "country": ((r.get("billing_country") if b else r.get("reg_country")) or r.get("billing_country") or "GB").upper()}


def save_details(tenant_id: int, d: dict) -> None:
    """Into Settings › Business details (the owner's row), which every other page reads too."""
    conn, cur = _db()
    try:
        cur.execute("""UPDATE customers SET company_name=%s, billing_address_line1=%s, billing_city=%s, billing_postcode=%s, billing_country=%s
                        WHERE id=(SELECT id FROM customers WHERE tenant_id=%s ORDER BY id LIMIT 1)""",
                    (d["name"], d["line1"], d["city"] or None, d["postcode"] or None, d["country"], int(tenant_id)))
        conn.commit()
    finally:
        cur.close(); conn.close()


def read_details(f, countries) -> dict:
    c = lambda k, n: " ".join((f.get(k) or "").split())[:n]
    d = {"name": c("biz_name", 200), "line1": c("biz_line1", 200), "city": c("biz_city", 100), "postcode": c("biz_postcode", 20),
         "country": (f.get("biz_country") or "").upper()}
    if d["country"] not in dict(countries):
        raise ValueError("Choose your country from the list.")
    if not d["name"]:
        raise ValueError("Add your business name. It prints at the top of every quotation.")
    if not d["line1"]:
        raise ValueError("Add your address. It prints under your business name.")
    return d
