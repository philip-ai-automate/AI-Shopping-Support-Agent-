"""
price_exact.py — prices are kept exactly as the business set them (25 Dec 2026).

The owner: "you are not to change pricing away from what the business set up; the portal
captures it the same way, including decimals". Unit prices were stored with two decimals
(0.045 became 0.05 or 0.04). These columns now keep every decimal. Totals stay in pence.
"""
from db import get_db_connection

COLUMNS = (("products", "price"), ("documents", "price_min"), ("documents", "price_max"), ("order_items", "unit_price"))


def ensure_columns():
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        for table, col in COLUMNS:
            cur.execute("""SELECT numeric_scale FROM information_schema.columns
                            WHERE table_schema=current_schema() AND table_name=%s AND column_name=%s""", (table, col))
            r = cur.fetchone()
            if not r or r[0] is None:
                continue
            cur.execute("SET LOCAL lock_timeout = '5s'")
            if (table, col) == ("products", "price"):     # its trigger names the column: taken off and put back
                cur.execute("SELECT pg_get_triggerdef(oid) FROM pg_trigger WHERE tgname='products_clear_currency'")
                trg = cur.fetchone()
                cur.execute("DROP TRIGGER IF EXISTS products_clear_currency ON products")
            cur.execute(f"ALTER TABLE {table} ALTER COLUMN {col} TYPE NUMERIC")
            if (table, col) == ("products", "price") and trg:
                cur.execute(trg[0])
            conn.commit()
            print(f"price_exact: {table}.{col} keeps every decimal")
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close(); conn.close()


if __name__ == "__main__":
    ensure_columns()
