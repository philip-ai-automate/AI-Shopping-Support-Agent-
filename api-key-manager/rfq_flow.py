"""rfq_flow.py — the one quotation feature, "RFQ Agent" (26 Dec 2026, mock-up
VZKJdNtoNSPKM3gGzSdVKB): what its pages share for standard and made-to-order products."""
import psycopg2.extras

from db import get_db_connection


def _db():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def source(tenant_id: int) -> dict:
    """The one place this business's products come from:
    {"key": hubspot|xero|…|shop|site|list|own|None, "name", "app": a connected app, "shop": a store}."""
    import product_source_ui
    d = product_source_ui.for_tenant(int(tenant_id))
    key = d.get("source")
    app = key in ("xero", "hubspot", "bc", "xl", "gs")
    name = (d["ext_name"] if app else "Shopify" if key == "shop" and d.get("is_shopify") else "WooCommerce" if key == "shop"
            else "Your website" if key == "site" else "Your product list" if key == "list" else "Added here by hand")
    return {"key": key, "name": name, "app": app, "shop": key == "shop", "hand": key in ("own", None)}


# ── Requests: one list, standard and made-to-order products, every stage ────

TABS = [("all", "All", "Every request."),
        ("collect", "Collecting details", "Your AI Agent is still asking the buyer for something."),
        ("answer", "Needs your answer", "Something has no price. Your AI Agent needs you."),
        ("approve", "To approve", "Drafted and waiting for you."),
        ("sent", "Sent", "With the buyer."),
        ("won", "Accepted", "The buyer said yes."),
        ("lost", "Lost", "The buyer said no or didn\u2019t reply.")]
TAB_WORDS = {k: w for k, w, _ in TABS}
OLD_TABS = {"to_quote": "approve", "quote_sent": "sent", "team": "approve", "ai": "collect"}      # links in earlier emails

STAGE = """CASE WHEN r.status='won' THEN 'won' WHEN r.status='lost' THEN 'lost' WHEN r.status='quote_sent' THEN 'sent'
     WHEN COALESCE(jsonb_array_length(r.rfq_missing), 0) > 0 THEN 'collect'
     WHEN EXISTS (SELECT 1 FROM quote_questions x WHERE x.request_id=r.id AND x.status='open') THEN 'answer'
     WHEN EXISTS (SELECT 1 FROM quote_questions x WHERE x.request_id=r.id AND x.status='no') THEN 'collect'
     WHEN r.lines @> '[{"option_needed": true}]' THEN 'collect' ELSE 'approve' END"""


def _ready():
    import quote_questions
    import quote_quotes
    import quote_requests as qr
    qr.ensure_tables(); quote_questions.ensure_tables(); quote_quotes.ensure_tables()


def counts(tenant_id: int, scope_key: str = None) -> dict:
    _ready()
    conn, cur = _db()
    try:
        cur.execute(f"""SELECT s, COUNT(*) AS n FROM (SELECT {STAGE} AS s FROM quote_requests r WHERE r.tenant_id=%s
                          AND (%s::text IS NULL OR r.assigned_key=%s)) t GROUP BY s""", (tenant_id, scope_key, scope_key))
        c = {x["s"]: x["n"] for x in cur.fetchall()}
        return {"all": sum(c.values()), **{k: c.get(k, 0) for k, _, _ in TABS[1:]}}
    finally:
        cur.close(); conn.close()


def stage_of(tenant_id: int, request_id: int) -> str:
    _ready()
    conn, cur = _db()
    try:
        cur.execute(f"SELECT {STAGE} AS s FROM quote_requests r WHERE r.tenant_id=%s AND r.id=%s", (tenant_id, request_id))
        return (cur.fetchone() or {}).get("s") or ""
    finally:
        cur.close(); conn.close()


def _what(r: dict) -> str:
    """What the buyer asked for, on one line: "500 Steel brackets and 2 more"."""
    ls = [x for x in r.get("lines") or [] if x.get("name")]
    if not ls:
        return r.get("rfq_summary") or ""
    a = ls[0]
    return ((f"{a['qty']:,.10g} " if a.get("qty") is not None else "") + a["name"]
            + (f" and {len(ls) - 1} more" if len(ls) > 1 else ""))


def day_time(d, now) -> str:
    """"11:20am today", "9am tomorrow", "9am, Mon 11 Jan"."""
    if not d:
        return ""
    import quote_time as QT
    d = d.astimezone(now.tzinfo)
    n = (d.date() - now.date()).days
    return QT.clock(d) + (" today" if n == 0 else " tomorrow" if n == 1 else " yesterday" if n == -1 else d.strftime(", %a %-d %b"))


def listing(tenant_id: int, tab: str, q: str, scope_key, now, limit: int = 300) -> list:
    import re
    import quote_online as qon
    import quote_quotes as qq
    import quote_questions as QN
    import quote_requests as qr
    _ready()
    where, args = ["r.tenant_id=%s"], [tenant_id]
    if tab in TAB_WORDS and tab != "all":
        where.append(f"({STAGE})=%s"); args.append(tab)
    if scope_key:
        where.append("r.assigned_key=%s"); args.append(scope_key)
    if q:
        m = re.fullmatch(r"(?i)\s*[qr]?\s*-?\s*(\d{1,9})\s*", q)      # "103" finds R-1030 … and Q-103x
        num, like = (m.group(1) + "%") if m else "-", f"%{q}%"
        where.append("""(r.rfq_summary ILIKE %s OR r.buyer_company ILIKE %s OR r.buyer_name ILIKE %s OR r.buyer_email ILIKE %s
                         OR r.ref_no::text LIKE %s OR EXISTS (SELECT 1 FROM jsonb_array_elements(r.lines) l WHERE l->>'name' ILIKE %s)
                         OR EXISTS (SELECT 1 FROM quotations n WHERE n.request_id=r.id AND regexp_replace(n.number, '\\D', '', 'g') LIKE %s))""")
        args += [like, like, like, like, num, like, num]
    conn, cur = _db()
    try:
        cur.execute(f"""SELECT r.id, r.ref_no, r.status, r.channel, r.buyer_company, r.buyer_name, r.lines, r.currency, r.rfq_summary,
                               r.rfq_missing, r.due_at, r.close_reason, r.quote_value, r.quote_currency, r.quote_valid_until, r.created_at,
                               {STAGE} AS stage, q.id AS qid, q.data AS qdata, q.currency AS qcur, q.status AS qstatus, q.version, q.number
                          FROM quote_requests r
                          LEFT JOIN LATERAL (SELECT id, data, currency, status, version, number FROM quotations
                                              WHERE tenant_id=r.tenant_id AND request_id=r.id ORDER BY version DESC, id DESC LIMIT 1) q ON TRUE
                         WHERE {' AND '.join(where)} ORDER BY r.created_at DESC LIMIT %s""", args + [limit])
        rows = [dict(x) for x in cur.fetchall()]
        cur.execute("""SELECT DISTINCT ON (e.quote_request_id) e.quote_request_id AS request_id, p.file_token AS token
                         FROM photo_enquiries e JOIN enquiry_photos p ON p.enquiry_id=e.id AND p.file_text IS NULL
                        WHERE e.tenant_id=%s AND e.quote_request_id = ANY(%s) ORDER BY e.quote_request_id, p.id""",
                    (tenant_id, [r["id"] for r in rows]))
        photos = {x["request_id"]: x["token"] for x in cur.fetchall()}
    finally:
        cur.close(); conn.close()
    ids = [r["id"] for r in rows]
    ask = QN.open_for(tenant_id, [r["id"] for r in rows if r["status"] == "to_quote"])
    try:
        opens = qon.opens_for(tenant_id, ids) if ids else {}
    except Exception:
        opens = {}
    for r in rows:
        r["what"], r["photo"] = _what(r), photos.get(r["id"])
        r["word"], st = TAB_WORDS[r["stage"]], r["stage"]
        mine = ask.get(r["id"]) or {}
        if st == "collect":
            miss = ", ".join(sorted({m["name"].lower() for m in r.get("rfq_missing") or []}))
            r["detail"] = (f"Asking: {miss}" if miss else f"Asking: a quotation without {', '.join(mine['no'])}?" if mine.get("no")
                           else "Asking: which option")
        elif st == "answer":
            r["detail"] = "No price: " + ", ".join(mine.get("open") or [])
        elif st == "approve":
            v = r.get("version") or 1
            r["detail"] = f"Version {v}, the buyer asked for a change" if v > 1 else ""
        elif st == "sent":
            r["detail"] = ("Valid until " + r["quote_valid_until"].strftime("%-d %b") + ", now past" if r.get("quote_valid_until") and r["quote_valid_until"] < now.date()
                           else "Opened by the buyer" if (opens.get(r["id"]) or {}).get("open_count") else "Not opened yet")
        else:
            r["detail"] = r.get("close_reason") or "" if st == "lost" else ""
        r["net"] = None
        if r.get("qdata") and st not in ("collect", "answer"):
            try:
                t = net_total(r["qdata"])
                r["net"] = qr.money(t, r["qcur"] or r["currency"]) if t is not None else None
            except Exception as e:
                print(f"⚠️ rfq_flow net {r['id']}:", e)
        elif st in ("sent", "won", "lost") and r.get("quote_value") is not None:
            r["net"] = qr.money(r["quote_value"], r["quote_currency"])
        r["by"] = day_time(r["due_at"], now) if st == "approve" else ""
        r["late"] = bool(st == "approve" and r["due_at"] and r["due_at"] < now)
        r["open_draft"] = st == "approve" and r.get("qid") and r["qstatus"] == "draft"
    return rows


def net_total(d: dict):
    """Products and charges before VAT, or None while a line has no price."""
    tot = 0.0
    for ln in d.get("lines") or []:
        if ln.get("option") == "B":
            continue
        if ln.get("price") in (None, "") or ln.get("qty") in (None, ""):
            return None
        tot += round(float(ln["price"]) * float(ln["qty"]) * (1 - float(ln.get("disc") or 0) / 100), 2)
    return round(tot + sum(float(c.get("price") or 0) * float(c.get("qty") or 1) for c in d.get("charges") or []), 2)
