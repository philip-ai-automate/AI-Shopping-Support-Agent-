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
    skip = {fmap.get(k) for k in ("name", "sku", "price", "image", "description")} | {"name", "price", "hs_status"}
    for f in HM.shown_fields(M.fields(tenant_id, HM.OBJ), fmap):
        if f["name"] in skip:
            continue
        v = _value(HM, f, data, fmap, s)
        if v:
            rows.append((f["label"], v, _tip(f, fmap)))
    return rows, link, HM._shown({}, data.get(fmap.get("description") or "description"))


def _value(HM, f: dict, data: dict, fmap: dict, s: dict) -> str:
    v = HM._plain(HM._shown(f, data.get(f["name"])))
    if v and f["name"] in (fmap.get("cost"), "hs_cost_of_goods_sold") and s.get("company_currency"):
        try:
            return RP.unit_money(_plain(v), s["company_currency"])
        except (ArithmeticError, TypeError, ValueError):
            pass
    return v


def _tip(f: dict, fmap: dict) -> str:
    if f["name"] in (fmap.get("cost"), "hs_cost_of_goods_sold"):
        return "Your staff see it. Customers are never told it."
    return "One of your own HubSpot fields." if f["is_custom"] else "Read from HubSpot."


def hubspot_list(tenant_id: int, products: list):
    """My Products & Services with the business's own HubSpot fields as its columns (27 Dec 2026): every field
    that is filled in for at least one product. {"cols": [{"label", "tip", "kind": name | price | ""}], "rows": {id: [value]}}"""
    import crm_mirror as M
    import hubspot_mirror as HM
    tenant_id = int(tenant_id)
    with M.db(tenant_id) as (_, cur):
        cur.execute("SELECT settings FROM connections WHERE tenant_id=%s AND provider='hubspot'", (tenant_id,))
        s = (cur.fetchone() or {}).get("settings") or {}
        fmap = s.get("field_map") or {}
        if not fmap.get("name"):
            return None
        cur.execute("""SELECT DISTINCT e.key FROM records r, jsonb_each_text(r.data) e
                        WHERE r.tenant_id=%s AND r.object_type=%s AND NOT r.deleted AND COALESCE(e.value, '') <> ''""",
                    (tenant_id, HM.OBJ))
        filled = {r["key"] for r in cur.fetchall()}
    fs = M.fields(tenant_id, HM.OBJ)
    label = {f["name"]: f["label"] for f in fs}
    own = [f for f in HM.shown_fields(fs, fmap) if f["name"] in filled
           and f["name"] not in {fmap.get("name"), fmap.get("price"), fmap.get("image"), "name", "price"}]
    last = {fmap.get("sku"): 0, fmap.get("description"): 2}
    own.sort(key=lambda f: last.get(f["name"], 1))       # the code first, the long text last
    refs = {str(p["id"]): str(p.get("source_ref") or "")[8:] for p in products}
    recs = {r["external_id"]: r["data"] or {} for r in M.records(tenant_id, HM.OBJ, [x for x in refs.values() if x])}
    return {"cols": [{"label": label.get(fmap["name"], "Name"), "tip": "The product name in HubSpot.", "kind": "name"},
                     {"label": label.get(fmap.get("price"), "Unit price"), "tip": "The price your AI Agent quotes from.", "kind": "price"}]
            + [{"label": f["label"], "tip": _tip(f, fmap), "kind": ""} for f in own],
            "rows": {i: ["", ""] + [_value(HM, f, recs.get(ref) or {}, fmap, s) for f in own] for i, ref in refs.items()}}


def own_table(tenant_id: int, app: str, products: list):
    """The product list with the business's own headings: HubSpot, Excel or Google Sheets."""
    if app == "HubSpot":
        return hubspot_list(tenant_id, products)
    if app == "Xero":
        import xero_items
        return xero_items.table(tenant_id, products)
    prefix = {"Excel": "xl:", "Google Sheets": "gs:"}.get(app)
    if not prefix:
        return None
    import sheet_columns
    return sheet_columns.table(tenant_id, prefix, products)


def view(tenant_id: int, product: dict) -> dict:
    app, ext = (str(product["source_ref"]).split(":", 1) + [""])[:2]
    name, short = APPS.get(app, ("the connected app", "the app"))
    a, own, link, desc, xero = attrs(product), [], "", product.get("description") or "", []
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
        if app == "xero":                                  # with Xero's own words (28 Dec 2026)
            try:
                import xero_items
                xero, words = xero_items.product_fields(tenant_id, product)
                desc = words if xero else desc
            except Exception as e:
                print("⚠️ product_app xero:", e)
        if app in ("xl", "gs"):                            # every column of the sheet (27 Dec 2026)
            try:
                import sheet_columns
                own = sheet_columns.product_fields(tenant_id, product)
            except Exception as e:
                print("⚠️ product_app sheet:", e)
    read = f"Read from {name}."
    active = bool(product.get("is_active"))
    fields = [("Name", product["name"], read), ("SKU", sku(product), read),
              ("Status", "Active" if active else "Inactive", "An inactive product is never quoted."),
              ("Category", product.get("category") or "", read)] + own
    if app in ("xl", "gs") and own:
        mine = {str(h).strip().lower() for h, _v, _t in own}
        fields, desc = own + ([] if mine & {"status", "product status", "item status", "state", "active"} else [fields[2]]), ""
    fields = xero or fields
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
    return {"app": name, "short": short, "fields": [f for f in fields if f[1]], "desc": desc, "desc_label": "Sales description" if xero else "Description", "prices": prices, "how": how,
            "link": link, "chat": chat, "tiered": bool(t)}
