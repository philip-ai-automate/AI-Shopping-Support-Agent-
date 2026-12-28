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
        # HubSpot (19 Dec 2026): HubSpot products as the products, chosen in Integrations › HubSpot.
        hubspot = None
        try:
            import hubspot_link as _H
            _H.ensure_tables()
            _H.M.name_business(cur, tenant_id)
            cur.execute("""SELECT settings, account_id AS hub_id FROM connections
                            WHERE tenant_id=%s AND status='active' AND provider='hubspot'""", (int(tenant_id),))
            hr = cur.fetchone()
            if hr:
                hs = hr["settings"] or {}
                hub_url = (f"https://{hs.get('ui_domain') or 'app.hubspot.com'}/contacts/{hr['hub_id']}"
                           if hr.get("hub_id") else "")
                cur.execute("""SELECT id::text AS id FROM products WHERE tenant_id=%s AND is_active
                                 AND source_ref LIKE 'hubspot:%%'""", (int(tenant_id),))
                hubspot = {"on": hs.get("products_from") == "hubspot",
                           "items": {r["id"]: False for r in cur.fetchall()},
                           "synced_at": hs.get("items_synced_at") or "", "url": hub_url}
        except Exception:
            conn.rollback()
            hubspot = None
        # Business Central (21 Dec 2026): BC items as the products, chosen in Integrations › Business Central.
        bc = None
        try:
            import bc_link as _B
            _B.ensure_tables()
            cur.execute("""SELECT tenant_id, aad_tenant, settings FROM bc_links WHERE tenant_id=%s AND status='active'
                             AND settings->>'company_id' IS NOT NULL""", (int(tenant_id),))
            br = cur.fetchone()
            if br:
                bs = br["settings"] or {}
                cur.execute("""SELECT id::text AS id FROM products WHERE tenant_id=%s AND is_active
                                 AND source_ref LIKE 'bc:%%'""", (int(tenant_id),))
                bc = {"on": bs.get("products_from") == "bc", "items": {r["id"]: False for r in cur.fetchall()},
                      "synced_at": bs.get("items_synced_at") or "", "url": _B.open_url(dict(br))}
        except Exception:
            conn.rollback()
            bc = None
        # Excel on OneDrive and SharePoint (21 Dec 2026): the chosen sheet's rows as the products.
        xl = None
        try:
            import excel_link as _XL
            _XL.ensure_tables()
            cur.execute("""SELECT settings FROM excel_links WHERE tenant_id=%s AND status IN ('active','reconnect')
                             AND settings->>'item_id' IS NOT NULL""", (int(tenant_id),))
            xr = cur.fetchone()
            if xr:
                xs = xr["settings"] or {}
                cur.execute("""SELECT id::text AS id FROM products WHERE tenant_id=%s AND is_active
                                 AND source_ref LIKE 'xl:%%'""", (int(tenant_id),))
                xl = {"on": xs.get("products_from") == "excel", "items": {r["id"]: False for r in cur.fetchall()},
                      "synced_at": xs.get("read_ok_at") or "", "url": xs.get("web_url") or "",
                      "file": xs.get("file_name") or ""}
        except Exception:
            conn.rollback()
            xl = None
        # Google Sheets (21 Dec 2026): the picked sheet's rows as the products.
        gs = None
        try:
            import gsheets_link as _GS
            _GS.ensure_tables()
            cur.execute("""SELECT settings FROM gsheet_links WHERE tenant_id=%s AND status IN ('active','reconnect')
                             AND settings->>'file_id' IS NOT NULL""", (int(tenant_id),))
            gr = cur.fetchone()
            if gr:
                gss = gr["settings"] or {}
                cur.execute("""SELECT id::text AS id FROM products WHERE tenant_id=%s AND is_active
                                 AND source_ref LIKE 'gs:%%'""", (int(tenant_id),))
                gs = {"on": gss.get("products_from") == "gsheets", "items": {r["id"]: False for r in cur.fetchall()},
                      "synced_at": gss.get("read_ok_at") or "", "url": gss.get("web_url") or "",
                      "file": gss.get("file_name") or ""}
        except Exception:
            conn.rollback()
            gs = None
    finally:
        cur.close(); conn.close()
    wp = (t.get("website_platform") or "") == "wordpress"
    domain = (t.get("domain") or "").strip()
    shop_kind = "shopify" if shopify else ("woocommerce" if wp else None)
    # Products switched off but kept while HubSpot is the source (21 Dec 2026).
    try:
        import product_hold
        held = product_hold.held(int(tenant_id))
    except Exception as e:
        print("⚠️ product_source_ui held:", e)
        held = {"list": 0, "shop": 0, "site": 0}
    xero_on = bool(xero and xero["on"])
    hubspot_on = bool(hubspot and hubspot["on"])
    bc_on = bool(bc and bc["on"])
    xl_on = bool(xl and xl["on"])
    gs_on = bool(gs and gs["on"])
    return {
        "gs_connected": bool(gs),
        "gs_items": (gs or {}).get("items") or {},
        "gs_synced_at": (gs or {}).get("synced_at") or "",
        "gs_url": (gs or {}).get("url") or "",
        "gs_file": (gs or {}).get("file") or "",
        "xl_connected": bool(xl),
        "xl_items": (xl or {}).get("items") or {},
        "xl_synced_at": (xl or {}).get("synced_at") or "",
        "xl_url": (xl or {}).get("url") or "",
        "xl_file": (xl or {}).get("file") or "",
        "bc_connected": bool(bc),
        "bc_items": (bc or {}).get("items") or {},
        "bc_synced_at": (bc or {}).get("synced_at") or "",
        "bc_url": (bc or {}).get("url") or "",
        # site | shop | list | own | xero | hubspot | None. A connected app wins: it was chosen in its setup.
        "source": "xero" if xero_on else ("hubspot" if hubspot_on else ("bc" if bc_on else ("xl" if xl_on else ("gs" if gs_on else ps.get("source"))))),
        "hubspot_connected": bool(hubspot),
        "hubspot_items": (hubspot or {}).get("items") or {},
        # The connected app whose products are used (My Products & Services rows): name + items.
        "ext_name": "Xero" if xero_on else ("HubSpot" if hubspot_on else ("Business Central" if bc_on else ("Excel" if xl_on else ("Google Sheets" if gs_on else "")))),
        "ext_items": ((xero or {}).get("items") or {}) if xero_on else (((hubspot or {}).get("items") or {}) if hubspot_on
                                                                      else (((bc or {}).get("items") or {}) if bc_on
                                                                            else (((xl or {}).get("items") or {}) if xl_on
                                                                                  else (((gs or {}).get("items") or {}) if gs_on
                                                                                        else ((xero or {}).get("items") or {}))))),
        "xero_connected": bool(xero),
        "xero_items": (xero or {}).get("items") or {},      # product id → stock tracked in Xero
        "xero_synced_at": (xero or {}).get("synced_at") or "",
        # Products page source card (21 Dec 2026, mock-up AC6iDyPeZo3WyBYEG4TxCS).
        "hubspot_synced_at": (hubspot or {}).get("synced_at") or "",
        "hubspot_url": (hubspot or {}).get("url") or "",
        "is_shopify": bool(shopify),
        "counts": {"site": ps.get("site") or 0, "shop": ps.get("shop") or 0,
                   "list": ps.get("list_products") or 0, "own": ps.get("own") or 0},
        "shop_name": ps.get("shop_name") or "shop",
        "website_url": (site or {}).get("url") or "",
        "website_connected": bool(site),
        # WordPress shops send products through the plugin and Shopify through the
        # app; only other websites have their product pages read.
        "can_read_site": bool(site) and not wp and not shopify,
        "shop_kind": shop_kind,
        "held": held,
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
