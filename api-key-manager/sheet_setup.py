"""
sheet_setup.py: choosing a sheet and showing it (27 Dec 2026). Shared by excel_routes.py and gsheets_routes.py.

Choose the file → PhiXtra reads it and uses it straight away, every column, own headings. One question only when
the sheet has several price columns: "Which price do you quote?". Nothing else to set up; Change is there for a wrong pick.
"""
import sheet_columns as SC
import sheet_notices as SN


def look(L, link, sheet: str = "", row: int = 0) -> dict:
    """The file as it is now: its tabs, headings, and PhiXtra's pick of the name and the price."""
    book = L.book_of(link)
    if not any(any(any(r) for r in rows) for rows in book.values()):
        raise SC.SheetProblem("The file is empty. Add your products to it, or choose another file.")
    sheet = sheet if sheet in book else ""
    tab, found = SC.layout(book, sheet)
    row = row or found
    hs = SC.heads(book[tab], row)
    recs = SC.records(book[tab], row, 500)
    got = SC.pick(hs, recs) if recs else {"map": {"name": "", "price": ""}, "ask": []}
    example = lambda h: next((r[h] for r in recs if r.get(h)), "")     # noqa: E731
    return {"sheets": list(book), "sheet": tab, "row": row, "heads": [h for h in hs if h], "map": got["map"],
            "ask": [{"col": h, "example": example(h), "of": example(got["map"]["name"])} for h in got["ask"]], "rows": len(recs)}


def use(tenant_id: int, key: str):
    """The sheet's products are the business's products now. The ones used before are switched off and kept."""
    import product_hold
    product_hold.hold(tenant_id, key)
    for mod, k in (("xero_link", "xero"), ("hubspot_link", "hubspot")):
        try:
            m = __import__(mod)
            ol = m.link_for(tenant_id)
            if ol and (ol.get("settings") or {}).get("products_from") == k:
                m.save_settings(tenant_id, {"products_from": ""})
                m.remove_items(tenant_id)
        except Exception as e:
            print(f"⚠️ {key} settings stop {k} products:", e)
    for mod, k in (("bc_link", "bc"), ("excel_link", "excel"), ("gsheets_link", "gsheets")):
        if k == key:
            continue
        try:
            __import__(mod).stop_products(tenant_id)
        except Exception as e:
            print(f"⚠️ {key} settings stop {k} products:", e)


def first(L, tenant_id: int, key: str) -> bool:
    """A file was just chosen. True = in use; False = the page asks which price they quote."""
    link = L.active_link(tenant_id)
    v = look(L, link)
    if not v["rows"] or not v["map"]["name"]:
        raise SC.SheetProblem("PhiXtra found no products in this file. Your products need one row each, with headings above them.")
    s = {"sheet": v["sheet"], "header_row": v["row"], "column_map": v["map"], "columns": [], "ctag": "", "no_price": False,
         "ask": v["ask"], "setup_done": not v["ask"]}
    if v["ask"]:
        L.save_settings(tenant_id, s)
        return False
    if (link.get("settings") or {}).get("products_from") != key:
        use(tenant_id, key)
    L.save_settings(tenant_id, {**s, "products_from": key})
    L.start_sync(tenant_id)
    return True


def table(tenant_id: int, prefix: str, limit: int = 5):
    """The first rows, with the sheet's own headings, for the Excel / Google Sheets page."""
    import psycopg2.extras
    from db import get_db_connection
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        refs = SC._settings(tenant_id, prefix).get("first") or []          # the sheet's own first rows, in its order
        cur.execute("""SELECT id::text AS id, source_ref FROM products WHERE tenant_id=%s AND source_ref = ANY(%s)
                        ORDER BY array_position(%s::text[], source_ref::text) LIMIT %s""", (int(tenant_id), refs, refs, limit))
        ps = cur.fetchall()
    finally:
        cur.close(); conn.close()
    t = SC.table(tenant_id, prefix, ps) if ps else None
    return {"cols": t["cols"], "rows": [t["rows"][p["id"]] for p in ps]} if t else None


def note(tenant_id: int, prefix: str):
    return next((n for n in SN.notices(tenant_id) if n["prefix"] == prefix), None)


def kept_words(others: dict, shop_name: str) -> str:
    """What is switched off (and kept) while the sheet is used."""
    o, out = others or {}, []
    if o.get("list"):
        out.append(f"your uploaded list ({o['list']} product{'s' if o['list'] != 1 else ''})")
    if o.get("shop"):
        out.append(f"your {shop_name or 'shop'} products ({o['shop']})")
    if o.get("site"):
        out.append(f"your website's product pages ({o['site']})")
    return ", ".join(out)


def by_key(actor: dict) -> str:
    return str((actor or {}).get("key") or "")
