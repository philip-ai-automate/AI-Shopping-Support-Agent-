"""product_source.py: is a connected app the one place this business's products come from? (1 Jan 2027)

Shared by the portal and the AI service (link in ai-backend). While Excel, Google Sheets, HubSpot, Xero or Business
Central is the source, products added by hand are kept but not offered (user, 21 Dec 2026 and 1 Jan 2027).
"""

_SQL = {
    "xero_links": """SELECT 'xero:' FROM xero_links WHERE tenant_id=%s AND status='active' AND settings->>'products_from'='xero'""",
    "connections": """SELECT 'hubspot:' FROM connections WHERE tenant_id=%s AND status='active' AND provider='hubspot'
                        AND settings->>'products_from'='hubspot'""",
    "bc_links": """SELECT 'bc:' FROM bc_links WHERE tenant_id=%s AND status='active' AND settings->>'products_from'='bc'""",
    "excel_links": """SELECT 'xl:' FROM excel_links WHERE tenant_id=%s AND status IN ('active','reconnect')
                        AND settings->>'products_from'='excel' AND settings->>'item_id' IS NOT NULL""",
    "gsheet_links": """SELECT 'gs:' FROM gsheet_links WHERE tenant_id=%s AND status IN ('active','reconnect')
                        AND settings->>'products_from'='gsheets' AND settings->>'file_id' IS NOT NULL""",
}


def app_prefix(cur, tenant_id: int) -> str:
    """'xl:', 'hubspot:' ... when that app's products are the products, else ''. The same rules as
    hubspot_link.product_prefix. cur: any cursor of the caller, in a transaction."""
    first = lambda r: None if r is None else (next(iter(r.values())) if hasattr(r, "values") else r[0])   # noqa: E731
    cur.execute("SELECT set_config('phixtra.tenant_id', %s, true)", (str(int(tenant_id)),))     # "connections" shows one business only
    for table, sql in _SQL.items():
        cur.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (table,))
        if not first(cur.fetchone()):
            continue
        cur.execute(sql, (int(tenant_id),))
        p = first(cur.fetchone())
        if p:
            return p
    return ""
