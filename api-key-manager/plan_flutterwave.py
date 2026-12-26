"""
plan_flutterwave.py — cancelled and replaced plans paid through Flutterwave
(26 Dec 2026, approved; the Stripe twin is plan_stripe.py).

How Flutterwave differs from Stripe (its v3 docs, read 26 Dec 2026):
- A cancelled subscription stops at once; there is no "at period end". So the
  plan keeps running here and end_due() (daily, trial_jobs.py) ends it when the
  paid period is over.
- It holds no credit. Unused days come off the first payment of the new plan.
- Its messages carry no subscription number: it is looked up after the payment.
"""
import os
from datetime import datetime, timezone

import psycopg2.extras
import requests

from db import get_db_connection

API = "https://api.flutterwave.com/v3"
MIN_PAYMENT = 100        # a card payment is always needed to start the new plan
_ready = False


def ensure():
    global _ready
    if _ready:
        return
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT count(*) FROM information_schema.columns WHERE table_name='plan_subscriptions'
                        AND column_name IN ('fw_plan_id','fw_credit','ends_at_period_end')""")
        if cur.fetchone()[0] < 3:
            cur.execute("SET LOCAL lock_timeout='5s'")
            cur.execute("""ALTER TABLE plan_subscriptions
                             ADD COLUMN IF NOT EXISTS fw_plan_id VARCHAR(40),
                             ADD COLUMN IF NOT EXISTS fw_credit NUMERIC NOT NULL DEFAULT 0,
                             ADD COLUMN IF NOT EXISTS ends_at_period_end BOOLEAN NOT NULL DEFAULT FALSE""")
        conn.commit()
        _ready = True
    finally:
        conn.close()


def _q(sql, args=()):
    ensure()
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(sql, args)
        out = [dict(r) for r in cur.fetchall()] if cur.description else []
        conn.commit()
        return out
    finally:
        conn.close()


def _call(method, path, **params):
    r = requests.request(method, API + path, params=params or None, timeout=15,
                         headers={"Authorization": f"Bearer {os.getenv('FW_SECRET_KEY')}"})
    d = r.json()
    if d.get("status") != "success":
        raise RuntimeError(f"Flutterwave {method} {path}: {r.status_code} {str(d.get('message'))[:120]}")
    return d.get("data") or []


def _rows(tenant_id):
    return _q("""SELECT * FROM plan_subscriptions WHERE tenant_id=%s AND payment_provider='flutterwave'
                 ORDER BY id""", (int(tenant_id),))


def _same(s, email, plan):
    return (str(s.get("plan")) == str(plan)
            and ((s.get("customer") or {}).get("customer_email") or "").strip().lower() == (email or "").strip().lower())


def find_sub(email, plan, transaction_id=None, known=()):
    """The running subscription of this customer on this payment plan, or None
    when it can't be told for certain. Only PhiXtra's own payment plan is looked
    at: other products share the same Flutterwave account."""
    if not email or not plan:
        return None
    if transaction_id:
        hit = [s for s in _call("GET", "/subscriptions", transaction_id=transaction_id) if _same(s, email, plan)]
        if len(hit) == 1:
            return str(hit[0]["id"])
    hit = [s for s in _call("GET", "/subscriptions", email=email, plan=plan, status="active")
           if _same(s, email, plan) and s.get("status") == "active" and str(s["id"]) not in known]
    return str(hit[0]["id"]) if len(hit) == 1 else None


def _stop(row, known=()):
    """Stops one subscription. Raises when Flutterwave can't be told or the
    subscription can't be found."""
    email, plan = row.get("provider_customer_id"), row.get("fw_plan_id")
    all_ = [s for s in _call("GET", "/subscriptions", email=email, plan=plan) if _same(s, email, plan)] \
        if email and plan else []
    sub = row.get("provider_subscription_id") or None
    if not sub:
        left = [s for s in all_ if str(s["id"]) not in known]
        running = [s for s in left if s.get("status") == "active"]
        if left and not running:
            return                           # already stopped
        if len(running) != 1:
            raise RuntimeError(f"subscription not found for payment {row.get('tx_ref')}")
        sub = str(running[0]["id"])
    if any(str(s["id"]) == str(sub) and s.get("status") != "active" for s in all_):
        return                               # already stopped
    _call("PUT", f"/subscriptions/{sub}/cancel")


def has_plan(tenant_id) -> bool:
    return any(r["status"] == "active" for r in _rows(tenant_id))


def _known(rows, but=None):
    return {str(r["provider_subscription_id"]) for r in rows
            if r.get("provider_subscription_id") and r is not but}


def cancel_at_period_end(tenant_id):
    """Stops the payments now, keeps the plan until the paid period is over.
    Returns the plan's last day. Raises if Flutterwave could not be told."""
    rows = _rows(tenant_id)
    row = [r for r in rows if r["status"] == "active"][-1]
    _stop(row, _known(rows, row))
    _q("UPDATE plan_subscriptions SET ends_at_period_end=TRUE, updated_at=NOW() WHERE id=%s", (row["id"],))
    if end_replaced(tenant_id, row.get("provider_subscription_id")):
        raise RuntimeError("an older plan payment could not be stopped")
    return row["current_period_end"]


def end_replaced(tenant_id, keep_sub_id) -> list:
    """After a new plan is active: stops the older payments. Returns the ones
    that could not be stopped."""
    failed, rows = [], _rows(tenant_id)
    now_on = [r for r in rows if r["status"] == "active"]
    done = {str(keep_sub_id)} if keep_sub_id else set()
    for r in rows:
        sub = r.get("provider_subscription_id")
        if r["status"] == "active" or r["ends_at_period_end"] or (sub and str(sub) in done):
            continue
        try:
            if not sub and any(n.get("fw_plan_id") == r.get("fw_plan_id") and not n.get("provider_subscription_id")
                               for n in now_on):
                raise RuntimeError("can't tell the old payment from the new one")
            _stop(r, _known(rows, r) | done)
            # remembered as stopped, so it isn't asked again at every renewal
            _q("UPDATE plan_subscriptions SET ends_at_period_end=TRUE, updated_at=NOW() WHERE id=%s", (r["id"],))
            if sub:
                done.add(str(sub))
        except Exception as e:
            print(f"⚠️ plan_flutterwave: could not stop {sub or r.get('tx_ref')} of tenant {tenant_id}: {e}")
            failed.append(f"Flutterwave {sub or r.get('tx_ref')}")
    return failed


def unused_credit(tenant_id) -> int:
    """What the unused days of the plan in use are worth now."""
    rows = [r for r in _rows(tenant_id) if r["status"] == "active" and (r["currency"] or "").upper() == "NGN"]
    if not rows:
        return 0
    r = rows[-1]
    a, b, now = r["current_period_start"], r["current_period_end"], datetime.now(timezone.utc)
    if not a or not b or b <= now or b <= a:
        return 0
    value = float(r["amount"] or 0) + float(r["fw_credit"] or 0)     # what the whole period was worth
    return int(value * min(1.0, (b - now) / (b - a)))


def first_payment(tenant_id, price: int):
    """(amount to charge now, credit taken off). Later payments are the full price."""
    credit = max(0, min(unused_credit(tenant_id), int(price) - MIN_PAYMENT))
    return int(price) - credit, credit


def on_cancelled(data) -> None:
    """Flutterwave says a subscription was cancelled (by the customer in its
    email, or after failed payments). Only the plan in use counts."""
    email = ((data.get("customer") or {}).get("email") or (data.get("customer") or {}).get("customer_email") or "")
    plan = str((data.get("plan") or {}).get("id") or "")
    if not email or not plan:
        return
    for r in _q("""SELECT * FROM plan_subscriptions WHERE payment_provider='flutterwave' AND status='active'
                     AND NOT ends_at_period_end AND fw_plan_id=%s AND lower(provider_customer_id)=lower(%s)""",
                (plan, email.strip())):
        running = [str(s["id"]) for s in _call("GET", "/subscriptions", email=r["provider_customer_id"], plan=plan, status="active")
                   if _same(s, email, plan) and s.get("status") == "active"]
        sub = r.get("provider_subscription_id")
        if (str(sub) in running) if sub else running:
            continue                         # an older one was cancelled; this one still runs
        _q("UPDATE plan_subscriptions SET ends_at_period_end=TRUE, updated_at=NOW() WHERE id=%s", (r["id"],))


def end_due() -> int:
    """Daily: cancelled plans whose paid period is over go back to PhiXtra
    Connect, exactly as when Stripe ends a plan."""
    done = _q("""UPDATE plan_subscriptions SET status='cancelled', updated_at=NOW()
                  WHERE payment_provider='flutterwave' AND status='active' AND ends_at_period_end
                    AND current_period_end < NOW() RETURNING tenant_id""")
    ids = [r["tenant_id"] for r in done]
    if ids:
        _q("UPDATE tenants SET plan_id=(SELECT id FROM plans WHERE slug='connect' LIMIT 1) WHERE id = ANY(%s)", (ids,))
        import portal_routes as pr
        pr._sync_wa_ai_to_plan(ids)
        pr._trim_staff_to_connect_seats(ids)
    return len(ids)
