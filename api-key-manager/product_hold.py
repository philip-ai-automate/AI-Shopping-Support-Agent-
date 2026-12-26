"""
product_hold.py — products switched off but kept (21 Dec 2026).

When a connected app (HubSpot) becomes the one place a business's products
come from, the products it had before (uploaded list, WooCommerce / Shopify
shop, website product pages) are SWITCHED OFF BUT KEPT (user decision
21 Dec 2026), so choosing them again brings them straight back.

How: their documents change type 'product' → 'product_held' and
'product_off' → 'product_off_held'. Everything that reads products reads
type 'product' (or 'product_off'), so held ones are not used anywhere.
A trigger on documents keeps NEW writes held while the hold is on (list
re-imports, the WooCommerce plugin, the Shopify sync, the website reader),
so held products stay up to date and nothing slips back in.
Hand-added / connected-app products ('man-' documents) are never held:
own_products_ai already chooses which of those reach the AI.
"""
import psycopg2.extras

from db import get_db_connection

_ready = False


def ensure():
    global _ready
    if _ready:
        return
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute("""CREATE TABLE IF NOT EXISTS product_source_hold (
                           tenant_id INTEGER PRIMARY KEY,
                           app       TEXT NOT NULL,
                           held_at   TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        cur.execute("""CREATE OR REPLACE FUNCTION product_hold_trg() RETURNS trigger AS $f$
            BEGIN
              IF NEW.type IN ('product', 'product_off') AND NEW.id NOT LIKE 'man-%'
                 AND EXISTS (SELECT 1 FROM product_source_hold h WHERE h.tenant_id = NEW.tenant_id) THEN
                NEW.type := CASE NEW.type WHEN 'product' THEN 'product_held' ELSE 'product_off_held' END;
              END IF;
              RETURN NEW;
            END $f$ LANGUAGE plpgsql""")
        cur.execute("""SELECT 1 FROM pg_trigger WHERE tgname='product_hold' AND tgrelid='documents'::regclass""")
        if not cur.fetchone():
            cur.execute("""CREATE TRIGGER product_hold BEFORE INSERT OR UPDATE ON documents
                           FOR EACH ROW EXECUTE FUNCTION product_hold_trg()""")
        conn.commit()
        _ready = True
    finally:
        cur.close(); conn.close()


def hold(tenant_id: int, app: str, cur=None) -> int:
    """Switch off (and keep) every product that isn't hand-added / from the app.
    cur: part of the caller's own save (call ensure() before it)."""
    conn = None
    if cur is None:
        ensure()
        conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute("""INSERT INTO product_source_hold (tenant_id, app) VALUES (%s, %s)
                       ON CONFLICT (tenant_id) DO UPDATE SET app = EXCLUDED.app""", (int(tenant_id), app))
        cur.execute("""UPDATE documents SET type = CASE type WHEN 'product' THEN 'product_held' ELSE 'product_off_held' END
                        WHERE tenant_id=%s AND type IN ('product','product_off') AND id NOT LIKE 'man-%%'""",
                    (int(tenant_id),))
        n = cur.rowcount
        if conn:
            conn.commit()
        return n
    finally:
        if conn:
            cur.close(); conn.close()


def release(tenant_id: int) -> int:
    """The kept products are used again, exactly as they were."""
    ensure()
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute("DELETE FROM product_source_hold WHERE tenant_id=%s", (int(tenant_id),))
        cur.execute("""UPDATE documents SET type = CASE type WHEN 'product_held' THEN 'product' ELSE 'product_off' END
                        WHERE tenant_id=%s AND type IN ('product_held','product_off_held')""", (int(tenant_id),))
        n = cur.rowcount
        conn.commit()
        return n
    finally:
        cur.close(); conn.close()


def held(tenant_id: int) -> dict:
    """Kept products by where they came from: {'list': n, 'shop': n, 'site': n}."""
    ensure()
    conn = get_db_connection(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute("""SELECT COUNT(*) FILTER (WHERE id LIKE 'xls-%%') AS list,
                              COUNT(*) FILTER (WHERE id LIKE 'site-%%') AS site,
                              COUNT(*) FILTER (WHERE id NOT LIKE 'xls-%%' AND id NOT LIKE 'site-%%') AS shop
                         FROM documents WHERE tenant_id=%s AND type IN ('product_held','product_off_held')""",
                    (int(tenant_id),))
        r = cur.fetchone() or {}
        return {k: int(r.get(k) or 0) for k in ("list", "shop", "site")}
    finally:
        cur.close(); conn.close()
