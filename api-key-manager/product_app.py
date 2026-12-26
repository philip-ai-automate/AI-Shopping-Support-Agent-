"""
product_app.py — a product from a connected app, read-only (RFQ Agent merge, 26 Dec 2026,
mock-up VZKJdNtoNSPKM3gGzSdVKB, screen "Product from HubSpot"). The app is the only place to change it.
"""
from product_hand import _plain, attrs, sku
import price_tiers as PT
import rfq_price as RP

APPS = {"hubspot": ("HubSpot", "HubSpot"), "xero": ("Xero", "Xero"), "bc": ("Business Central", "Business Central"),
        "xl": ("your Excel sheet", "Excel"), "gs": ("your Google Sheet", "Google Sheets")}


def _hubspot(tenant_id: int, product: dict, ext: str):
    """(every field filled in for it in HubSpot, the link to it there)."""
    import crm_mirror as M
    import hubspot_mirror as HM
    link, rows = "", []
    with M.db(tenant_id) as (_, cur):
        cur.execute("SELECT settings, account_id FROM connections WHERE tenant_id=%s AND provider='hubspot' AND status='active'", (tenant_id,))
        c = cur.fetchone()
    s = (c or {}).get("settings") or {}
    if c and c.get("account_id"):
        link = f"https://{s.get('ui_domain') or 'app.hubspot.com'}/contacts/{c['account_id']}/record/0-7/{ext}"
    recs = M.records(tenant_id, HM.OBJ, [ext])
    data = (recs[0]["data"] if recs else {}) or {}
    fmap = s.get("field_map") or {}
    skip = {fmap.get(k) for k in ("name", "sku", "price", "image", "description", "cost")} | set(HM.STANDARD.values())
    for f in M.fields(tenant_id, HM.OBJ):
        if f["name"] in skip or not (f["is_custom"] or f["name"] in fmap.values()):
            continue
        v = HM._shown(f, data.get(f["name"]))
        if v:
            rows.append((f["label"], v, "One of your own HubSpot fields." if f["is_custom"] else "Read from HubSpot."))
    return rows, link, HM._shown({}, data.get(fmap.get("description") or "description"))


def view(tenant_id: int, product: dict) -> dict:
    app, ext = (str(product["source_ref"]).split(":", 1) + [""])[:2]
    name, short = APPS.get(app, ("the connected app", "the app"))
    a, own, link, desc = attrs(product), [], "", product.get("description") or ""
    if app == "hubspot":
        try:
            own, link, desc = _hubspot(tenant_id, product, ext)
        except Exception as e:
            print("⚠️ product_app hubspot:", e)
    else:
        try:
            import product_source_ui
            link = (product_source_ui.for_tenant(tenant_id) or {}).get({"bc": "bc_url", "xl": "xl_url", "gs": "gs_url"}.get(app, ""), "")
        except Exception as e:
            print("⚠️ product_app link:", e)
        link = link or ("https://go.xero.com/" if app == "xero" else "")
    read = f"Read from {name}."
    active = bool(product.get("is_active"))
    fields = [("Name", product["name"], read), ("SKU", sku(product), read),
              ("Status", "Active" if active else "Inactive", "An inactive product is never quoted."),
              ("Category", product.get("category") or "", read)] + own
    cur = product.get("currency") or RP.currency_for(tenant_id)
    t, prices, qty = PT.of(product), [], 10
    if t:
        prices = [(PT.span(x, y), RP.unit_money(p, cur) + (" in total" if t["model"] == "stairstep" else "")) for x, y, p in t["tiers"]]
        qty = t["tiers"][1 if len(t["tiers"]) > 1 else 0][0]
    elif not product.get("price_on_request") and product.get("price") is not None:
        prices = [("Any quantity", RP.unit_money(_plain(product["price"]), cur))]
    import quote_time
    when = quote_time.when(tenant_id)
    chat = [("in", f"Can you quote for {product['name']}?")]
    if not active:
        chat.append(("out", "I’m sorry, that one isn’t available."))
    else:
        chat += [("out", "Yes. How many do you need?"), ("in", f"{qty:,}")]
        chat.append(("out", f"Thanks. We’re preparing your quotation. You’ll have it {when}." if prices else
                     f"Thanks. I need to verify the {product['name']} with the team first. Please give me a little time and I’ll come back to you."))
    how = {"volume": "The price changes with the quantity, exactly as you set it in " + name + ".",
           "graduated": "Each part of the quantity has the price of its own order size, exactly as you set it in " + name + ".",
           "stairstep": "One fixed price for the whole order size, exactly as you set it in " + name + "."}.get((t or {}).get("model"),
                                                                                                        "The price your AI Agent quotes from.")
    return {"app": name, "short": short, "fields": [f for f in fields if f[1]], "desc": desc, "prices": prices, "how": how,
            "link": link, "chat": chat, "tiered": bool(t)}
