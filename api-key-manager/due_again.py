"""
due_again.py — Enquiry to order, step 5 "Due again" (9 Dec 2026).

A past customer is due to order again when their usual time between orders
has passed. Worked out only from the business's own Won opportunities: a
customer (same company, else same email, else same WhatsApp / phone number)
with at least two Won orders has a usual gap (the middle one of the gaps
between orders). Once that gap has passed since the last Won order, and the
customer has nothing open, PhiXtra adds a new opportunity at Due again,
assigned to whoever had the last order. The AI Agent follow-ups then write a
follow-up for staff to approve (stage_followups "due_again"). Nothing is sent
here. Once a day; never twice for the same last order.
"""
import re
from datetime import date

import psycopg2.extras

from db import get_db_connection

MIN_GAP_DAYS = 7          # gaps shorter than a week are one order split in parts, not a habit
MAX_PER_RUN = 500


def _db():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def ensure_tables():
    conn, cur = _db()
    try:
        cur.execute("SET LOCAL lock_timeout = '3s'")
        cur.execute("""CREATE TABLE IF NOT EXISTS due_again_runs (
                           day DATE PRIMARY KEY, ran_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), added INTEGER)""")
        conn.commit()
    except Exception as e:
        conn.rollback()
        print("⚠️ due_again tables:", e)
    finally:
        cur.close(); conn.close()


def _digits(v) -> str:
    return re.sub(r"\D", "", v or "")


def customer_key(r: dict) -> str:
    if r.get("company_id"):
        return f"c{r['company_id']}"
    if (r.get("email") or "").strip():
        return "e" + r["email"].strip().lower()
    d = _digits(r.get("whatsapp_number")) or _digits(r.get("phone"))
    return ("p" + d[-10:]) if len(d) >= 8 else ""


def usual_gap(days: list) -> int:
    """The middle gap between orders (days), or 0 if there is no habit yet."""
    days = sorted(set(days))
    gaps = sorted(b - a for a, b in zip(days, days[1:]) if (b - a) >= MIN_GAP_DAYS)
    if not gaps:
        return 0
    return gaps[len(gaps) // 2]


def find_due(cur, tenant_id: int, today: date = None) -> list:
    """Customers due again: [{key, last (won row), gap, due_on}]."""
    today = today or date.today()
    cur.execute("""SELECT id, customer_name, contact_person, email, phone, whatsapp_number, wa_contact_id,
                          company_id, assigned_key, assigned_to, currency, product_interest, contact_channel,
                          COALESCE(won_date, updated_at::date, created_at::date) AS won_on
                     FROM merchant_pipeline_leads
                    WHERE tenant_id=%s AND (outcome='won' OR stage='won')""", (tenant_id,))
    groups = {}
    for r in cur.fetchall():
        k = customer_key(r)
        if k:
            groups.setdefault(k, []).append(r)
    if not groups:
        return []
    cur.execute("""SELECT company_id, email, phone, whatsapp_number, source, created_at::date AS made_on,
                          (outcome IS NULL AND dropped_at IS NULL AND COALESCE(stage,'') <> 'won') AS open
                     FROM merchant_pipeline_leads
                    WHERE tenant_id=%s AND ((outcome IS NULL AND dropped_at IS NULL AND COALESCE(stage,'') <> 'won')
                                            OR source='due_again')""", (tenant_id,))
    open_keys, made = set(), {}
    for r in cur.fetchall():
        keys = {customer_key(r)}
        if (r.get("email") or "").strip():
            keys.add("e" + r["email"].strip().lower())
        d = _digits(r.get("whatsapp_number")) or _digits(r.get("phone"))
        if len(d) >= 8:
            keys.add("p" + d[-10:])
        for k in keys - {""}:
            if r["open"]:
                open_keys.add(k)
            if r["source"] == "due_again":
                made[k] = max(made.get(k) or r["made_on"], r["made_on"])
    out = []
    for k, rows in groups.items():
        if len(rows) < 2:
            continue
        rows.sort(key=lambda r: r["won_on"])
        gap = usual_gap([r["won_on"].toordinal() for r in rows])
        if not gap:
            continue
        last = rows[-1]
        due_on = date.fromordinal(last["won_on"].toordinal() + gap)
        if due_on > today:
            continue
        other = {"e" + last["email"].strip().lower()} if (last.get("email") or "").strip() else set()
        d = _digits(last.get("whatsapp_number")) or _digits(last.get("phone"))
        if len(d) >= 8:
            other.add("p" + d[-10:])
        if ({k} | other) & open_keys:
            continue
        if any((made.get(x) and made[x] >= last["won_on"]) for x in {k} | other):
            continue           # already added once since this last order
        out.append({"key": k, "last": last, "gap": gap, "due_on": due_on, "orders": len(rows)})
    return out


def add(cur, tenant_id: int, item: dict) -> int:
    last = item["last"]
    cur.execute("""INSERT INTO merchant_pipeline_leads
                     (tenant_id, customer_name, contact_person, email, phone, whatsapp_number, wa_contact_id, company_id,
                      assigned_key, assigned_to, currency, product_interest, contact_channel, stage, source,
                      is_opportunity, opportunity_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'due_again','due_again',TRUE,NOW()) RETURNING id""",
                (tenant_id, last["customer_name"], last.get("contact_person"), last.get("email"), last.get("phone"),
                 last.get("whatsapp_number"), last.get("wa_contact_id"), last.get("company_id"),
                 last.get("assigned_key"), last.get("assigned_to"), last.get("currency"),
                 last.get("product_interest"), last.get("contact_channel")))
    lead_id = cur.fetchone()["id"]
    note = (f"Moved by itself: usually orders about every {item['gap']} days "
            f"({item['orders']} orders); last order {last['won_on'].strftime('%d %b %Y')}.")
    cur.execute("""INSERT INTO merchant_pipeline_stage_history (lead_id, from_stage, to_stage, changed_by, notes)
                   VALUES (%s, NULL, 'due_again', 'PhiXtra', %s)""", (lead_id, note))
    return lead_id


def run_tenant(tenant_id: int, today: date = None) -> list:
    conn, cur = _db()
    added = []
    try:
        for item in find_due(cur, tenant_id, today)[:MAX_PER_RUN]:
            added.append(add(cur, tenant_id, item))
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"⚠️ due_again tenant {tenant_id}:", e)
    finally:
        cur.close(); conn.close()
    return added


def run(today: date = None) -> int:
    """Once a day (portal scheduler): every business with Won opportunities."""
    ensure_tables()
    today = today or date.today()
    conn, cur = _db()
    try:
        cur.execute("INSERT INTO due_again_runs (day) VALUES (%s) ON CONFLICT DO NOTHING RETURNING day", (today,))
        if not cur.fetchone():
            conn.commit()
            return 0
        cur.execute("""SELECT DISTINCT tenant_id FROM merchant_pipeline_leads
                        WHERE outcome='won' OR stage='won'""")
        tids = [r["tenant_id"] for r in cur.fetchall()]
        conn.commit()
    finally:
        cur.close(); conn.close()
    n = 0
    for tid in tids:
        n += len(run_tenant(tid, today))
    conn, cur = _db()
    try:
        cur.execute("UPDATE due_again_runs SET added=%s WHERE day=%s", (n, today))
        conn.commit()
    finally:
        cur.close(); conn.close()
    return n
