"""
plan_stripe.py — tells Stripe when a card-paid plan is cancelled or replaced
(26 Dec 2026, approved: cancel stops the payments at the end of the paid
period; a new plan replaces the old one instead of adding a second payment).

Only plans paid by card (plan_subscriptions.payment_provider = 'stripe').
"""
import os
from datetime import datetime, timezone

import psycopg2.extras
import stripe

from db import get_db_connection

ENDED = ("canceled", "incomplete_expired")


def _rows(tenant_id):
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""SELECT provider_subscription_id AS sub, status FROM plan_subscriptions
                        WHERE tenant_id=%s AND payment_provider='stripe'
                          AND COALESCE(provider_subscription_id,'') <> '' ORDER BY id""", (int(tenant_id),))
        return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def _get(sub_id):
    """The subscription as plain data, or None when Stripe says it is gone."""
    stripe.api_key = os.getenv("STRIPE_SECRET_KEY")
    try:
        sub = stripe.Subscription.retrieve(sub_id).to_dict()
    except stripe.InvalidRequestError as e:
        if getattr(e, "code", "") == "resource_missing":
            return None
        raise
    return None if sub.get("status") in ENDED else sub


def _end_date(sub):
    ts = sub.get("cancel_at") or sub.get("current_period_end") or max(
        [i.get("current_period_end") or 0 for i in ((sub.get("items") or {}).get("data") or [])] or [0])
    return datetime.fromtimestamp(ts, timezone.utc) if ts else None


def has_card_plan(tenant_id) -> bool:
    return any(r["status"] == "active" for r in _rows(tenant_id))


def cancel_at_period_end(tenant_id):
    """Stops every plan and extra-seat payment at the end of its paid period.
    Returns the plan's last day. Raises if Stripe could not be told."""
    end = None
    rows = _rows(tenant_id)
    subs = {r["sub"]: r["status"] for r in rows}
    import plan_set
    seats = plan_set._seat_row(tenant_id).get("extra_seats_sub_id")
    if seats:
        subs.setdefault(seats, "seats")
    for sub_id, status in subs.items():
        sub = _get(sub_id)
        if not sub:
            continue
        if not sub.get("cancel_at_period_end"):
            sub = stripe.Subscription.modify(sub_id, cancel_at_period_end=True).to_dict()
        if status == "active":
            end = _end_date(sub)
    if end is None:
        raise RuntimeError("no running plan payment found in Stripe")
    return end


def end_replaced(tenant_id, keep_sub_id) -> list:
    """After a new plan is active: ends the older card plans in Stripe now.
    Unused paid days go to the business's Stripe balance and come off its next
    payment. Returns the ones Stripe could not end."""
    failed = []
    for sub_id in {r["sub"] for r in _rows(tenant_id) if r["status"] != "active"} - {keep_sub_id}:
        try:
            sub = _get(sub_id)
            if not sub:
                continue
            paid = sub.get("status") == "active"     # no credit for days that were never paid
            stripe.Subscription.cancel(sub_id, prorate=paid, invoice_now=paid)
        except Exception as e:
            print(f"⚠️ plan_stripe: could not end {sub_id} of tenant {tenant_id}: {e}")
            failed.append(sub_id)
    return failed
