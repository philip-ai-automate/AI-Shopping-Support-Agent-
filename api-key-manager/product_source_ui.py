"""
product_source_ui.py — "Where your products come from" box (27 Nov 2026).

A business chooses ONE place its products come from (2026-10-18 rule):
its website's product pages, its WooCommerce / Shopify shop, an uploaded
Excel/CSV list, or products added by hand. Until now the only way to stop
reading products from the website was the Dashboard's setup checklist, which
goes away once setup is done. This box shows the current source and the other
choices on My Products & Services, Sync Website and Connect Website (where a
business lands after Delete Website).

No new routes: the box uses the existing actions
  POST /store-info/website/read-products  (action=on|off)
  /data-sources                           (uploading a list replaces the others)
  /products/add, /store-info/website/delete, /store-info/website/connect

Template global product_source() → dict, or None when it can't be worked out
(the box then isn't shown). Registered by setup_help_routes.register().
"""
import json

import psycopg2.extras

from db import get_db_connection

PLUGIN_PAGE_URL = "https://wordpress.org/plugins/phixtra-ai-shopping-assistant/"


def for_tenant(tenant_id: int) -> dict:
    from portal_routes import _product_sources       # one definition of "the source"
    ps = _product_sources(int(tenant_id))
    conn = get_db_connection(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute("SELECT url, status FROM website_sources WHERE tenant_id=%s", (int(tenant_id),))
        site = cur.fetchone()
        cur.execute("SELECT domain, website_platform FROM tenants WHERE id=%s", (int(tenant_id),))
        t = cur.fetchone() or {}
        cur.execute("SELECT 1 FROM shopify_shops WHERE tenant_id=%s AND uninstalled_at IS NULL LIMIT 1", (int(tenant_id),))
        shopify = cur.fetchone() is not None
        # M5 (27 Nov 2026): Xero items as the products, chosen in Integration › Xero.
        xero = None
        try:
            cur.execute("""SELECT settings FROM xero_links WHERE tenant_id=%s AND status='active'
                             AND xero_tenant_id IS NOT NULL""", (int(tenant_id),))
            xr = cur.fetchone()
            if xr:
                xs = xr["settings"] or {}
                cur.execute("""SELECT id::text AS id, attributes FROM products WHERE tenant_id=%s AND is_active
                                 AND source_ref LIKE 'xero:%%'""", (int(tenant_id),))
                items = {}
                for r in cur.fetchall():
                    try:
                        items[r["id"]] = bool(json.loads(r["attributes"] or "{}").get("tracked"))
                    except (TypeError, ValueError):
                        items[r["id"]] = False
                xero = {"on": xs.get("products_from") == "xero", "items": items,
                        "synced_at": xs.get("items_synced_at") or ""}
        except Exception:
            conn.rollback()
            xero = None
    finally:
        cur.close(); conn.close()
    wp = (t.get("website_platform") or "") == "wordpress"
    domain = (t.get("domain") or "").strip()
    shop_kind = "shopify" if shopify else ("woocommerce" if wp else None)
    xero_on = bool(xero and xero["on"])
    return {
        # site | shop | list | own | xero | None. Xero wins: it was chosen in Xero setup.
        "source": "xero" if xero_on else ps.get("source"),
        "xero_connected": bool(xero),
        "xero_items": (xero or {}).get("items") or {},      # product id → stock tracked in Xero
        "xero_synced_at": (xero or {}).get("synced_at") or "",
        "counts": {"site": ps.get("site") or 0, "shop": ps.get("shop") or 0,
                   "list": ps.get("list_products") or 0, "own": ps.get("own") or 0},
        "shop_name": ps.get("shop_name") or "shop",
        "website_url": (site or {}).get("url") or "",
        "website_connected": bool(site),
        # WordPress shops send products through the plugin and Shopify through the
        # app; only other websites have their product pages read.
        "can_read_site": bool(site) and not wp and not shopify,
        "shop_kind": shop_kind,
        "plugin_url": PLUGIN_PAGE_URL if wp else "",
        "wp_products_url": (f"https://{domain}/wp-admin/admin.php?page=phixaish-widget&tab=products"
                            if wp and domain else ""),
    }


def register(bp, customer_id):
    """customer_id() -> the logged-in business owner's customer id, or None."""

    @bp.app_template_global("product_source")
    def _product_source():
        try:
            cid = customer_id()
            if not cid:
                return None
            conn = get_db_connection(); cur = conn.cursor()
            try:
                cur.execute("SELECT tenant_id FROM customers WHERE id=%s", (int(cid),))
                r = cur.fetchone()
            finally:
                cur.close(); conn.close()
            return for_tenant(r[0]) if r and r[0] else None
        except Exception as e:
            print("⚠️ product_source box:", e)
            return None
