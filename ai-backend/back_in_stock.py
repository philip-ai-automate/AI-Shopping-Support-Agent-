"""back_in_stock.py: "Notify When In Stock" emails (fixed 31 Dec 2026, security).

The key the chat box uses can be read in the shop's web page, so nothing it sends is trusted: the product's name and
link come from the shop's own product list, and the emails go out only when that list, updated by the shop itself
(phixtra-data-sync → /internal/stock-back-in), says the item is back."""
import re

import psycopg2.extras

from db import get_db_connection

MAX_PER_DAY = 5          # products one email address can sign up for in one shop in 24 hours
_EMAIL = re.compile(r"[^@\s<>\"',;]+@[^@\s<>\"',;]+\.[^@\s<>\"',;]+")


def _clean(t, n):
    return re.sub(r"\s+", " ", str(t or "")).strip()[:n]


def _db():
    conn = get_db_connection()
    if not conn:
        raise RuntimeError("no database")
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def sign_up(tenant_id: int, product_id: str, email: str) -> tuple:
    """(status code, words). 200 = saved."""
    email, pid = str(email or "").strip().lower(), str(product_id or "").strip()
    if len(email) > 254 or not _EMAIL.fullmatch(email):
        return 400, "Invalid email address"
    if not re.fullmatch(r"[0-9]{1,18}", pid):
        return 400, "This product isn't in the shop's list."
    conn, cur = _db()
    try:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"stock:{int(tenant_id)}:{email}",))
        cur.execute("SELECT title, url, in_stock FROM documents WHERE tenant_id=%s AND id=%s AND type='product'",
                    (int(tenant_id), "product-" + pid))
        p = cur.fetchone()
        if not p:
            return 400, "This product isn't in the shop's list."
        if p["in_stock"] is not False:
            return 400, "This product is in stock now."
        cur.execute("""SELECT count(*) AS n FROM stock_notifications WHERE tenant_id=%s AND email=%s AND product_id<>%s
                          AND created_at > NOW() - INTERVAL '24 hours'""", (int(tenant_id), email, pid))
        if cur.fetchone()["n"] >= MAX_PER_DAY:
            return 429, "This email address is waiting for enough products today. Please try again tomorrow."
        cur.execute("""INSERT INTO stock_notifications (tenant_id, product_id, product_name, product_url, email, status)
                       VALUES (%s,%s,%s,%s,%s,'pending')
                       ON CONFLICT (tenant_id, product_id, email) DO UPDATE SET
                           product_name=EXCLUDED.product_name, product_url=EXCLUDED.product_url,
                           created_at=CASE WHEN stock_notifications.status='notified' THEN NOW() ELSE stock_notifications.created_at END,
                           notified_at=CASE WHEN stock_notifications.status='notified' THEN NULL ELSE stock_notifications.notified_at END,
                           status=CASE WHEN stock_notifications.status='notified' THEN 'pending' ELSE stock_notifications.status END""",
                    (int(tenant_id), pid, _clean(p["title"], 512), str(p["url"] or "").strip()[:1024], email))
        conn.commit()
        return 200, "You'll be notified when this product is back in stock."
    finally:
        cur.close(); conn.close()


def send_due(tenant_id: int, send) -> dict:
    """Emails everyone whose product is in stock again in the shop's own list. One at a time, never twice.
    send(to_email=, product_name=, product_url=, store_name=) → True when sent."""
    done, seen = {"notified_count": 0, "failed_count": 0}, 0
    while True:
        conn, cur = _db()
        try:
            cur.execute("""SELECT n.id, n.email, d.title, d.url, t.domain FROM stock_notifications n
                             JOIN documents d ON d.tenant_id=n.tenant_id AND d.id='product-' || n.product_id
                             JOIN tenants t ON t.id=n.tenant_id
                            WHERE n.tenant_id=%s AND n.status='pending' AND n.id > %s AND d.type='product' AND d.in_stock IS TRUE
                            ORDER BY n.id LIMIT 1 FOR UPDATE OF n SKIP LOCKED""", (int(tenant_id), seen))
            r = cur.fetchone()
            if not r:
                return done
            seen, shop = r["id"], _clean(r["domain"], 200)
            url = str(r["url"] or "").strip()
            if not re.match(r"https?://", url, re.I):
                url = f"https://{shop}" if shop else ""
            sent = bool(send(to_email=r["email"], product_name=_clean(r["title"], 300) or "A product you were watching",
                             product_url=url, store_name=shop or "our store"))
            cur.execute("UPDATE stock_notifications SET status=%s, notified_at=CASE WHEN %s THEN NOW() ELSE notified_at END WHERE id=%s",
                        ("notified" if sent else "failed", sent, r["id"]))
            conn.commit()
            done["notified_count" if sent else "failed_count"] += 1
        finally:
            cur.close(); conn.close()
