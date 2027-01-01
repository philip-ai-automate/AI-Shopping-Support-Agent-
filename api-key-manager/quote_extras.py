"""quote_extras.py: what the buyer said about the quotation besides products, quantities, place and date (31 Dec 2026):
delivery term, currency, documents, certificates, sample, payment terms and a price they say they had before.
Read by lead_qualify.read, kept in quote_requests.extras, shown on the request and the quotation page."""
import re

import psycopg2.extras

from db import get_db_connection

FIELDS = (("delivery_term", "Delivery term"), ("currency", "Currency asked for"), ("documents", "Documents"),
          ("certificates", "Certificates"), ("sample", "Sample"), ("payment_terms", "Payment terms asked for"),
          ("earlier_price", "Earlier price, buyer's words"))
_NONE = ("", "null", "none", "unknown", "n/a", "no", "not said")


def clean(raw) -> dict:
    out = {}
    for k, _ in FIELDS:
        v = raw.get(k) if isinstance(raw, dict) else None
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            v = str(v)
        v = re.sub(r"\s+", " ", v).strip()[:200] if isinstance(v, str) else ""
        if v.lower() not in _NONE:
            out[k] = v
    return out


def save(tenant_id: int, lead_id: int, request_id, extras: dict) -> None:
    """On this request, or the buyer's request still open. The latest words win; nothing said is ever removed. Never raises."""
    extras = clean(extras)
    if not extras:
        return
    try:
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("""UPDATE quote_requests SET extras = COALESCE(extras, '{}'::jsonb) || %s
                            WHERE id = COALESCE(%s, (SELECT id FROM quote_requests WHERE tenant_id=%s AND lead_id=%s
                                                       AND status IN ('to_quote','quote_sent') ORDER BY id DESC LIMIT 1))
                              AND tenant_id=%s AND status IN ('to_quote','quote_sent')""",
                        (psycopg2.extras.Json(extras), request_id, tenant_id, lead_id, tenant_id))
            conn.commit()
            cur.close()
        finally:
            conn.close()
    except Exception as e:
        print(f"⚠️ quote_extras.save tenant={tenant_id}:", e)


def rows(req) -> list:
    """[(label, words)] for the pages."""
    x = clean((req or {}).get("extras") or {})
    return [(label, x[k]) for k, label in FIELDS if k in x]


def said(req) -> dict:
    return dict(rows(req))
