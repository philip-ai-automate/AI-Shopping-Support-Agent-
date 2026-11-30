"""The account owner deletes their own business account (30 Nov 2026).

Asked for by the user for Google Play (account deletion from inside the app).
Decided 30 Nov 2026:
  * Only the account owner (the person who created the account) can delete
    it. Staff (team logins) never see the box, and an admin logged in as the
    business can't delete it either.
  * 14 days to change their mind. Straight away the business is paused:
    AI Agent off, WhatsApp numbers off (no messages in or out, no
    follow-ups), website chat box / plugin keys off, team logins off, and a
    card plan set not to renew. The owner can still log in, sees one page
    "Your account will be deleted on …" and can click Keep my account, which
    puts back exactly what was switched off.
  * Day 14: the same delete as inactive accounts (inactivity_core.
    delete_business). Billing and invoice records stay (tax law).
  * Shopify stores remove PhiXtra in their Shopify admin first: Shopify bills
    their plan and asks us to delete the store's data.
  * PhiXtra's own, demo and test accounts can't be deleted this way.

Emails: to the owner when asked, 3 days before, and when deleted; to
PhiXtra's admins when asked, kept and deleted. The hourly job is
account_delete_jobs.py.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from html import escape

import psycopg2.extras

from db import get_db_connection, insert_audit_log
import inactivity_core as ic

GRACE_DAYS = 14
REMIND_DAYS = 3
LOGIN_URL = ic.LOGIN_URL


def _db():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


_ready = False


def ensure_tables():
    global _ready
    if _ready:
        return
    conn, cur = _db()
    try:
        cur.execute("SET LOCAL lock_timeout = '3s'")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS account_delete_requests (
                tenant_id     INTEGER PRIMARY KEY,
                customer_id   INTEGER,
                email         TEXT,
                first_name    TEXT,
                business_name TEXT,
                reason        TEXT,
                requested_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                delete_on     TIMESTAMPTZ NOT NULL,
                paused        JSONB NOT NULL DEFAULT '{}'::jsonb,
                reminded_at   TIMESTAMPTZ,
                kept_at       TIMESTAMPTZ,
                deleted_at    TIMESTAMPTZ,
                last_error    TEXT
            )""")
        conn.commit()
        _ready = True
    finally:
        cur.close(); conn.close()


def _when(dt) -> str:
    return f"{dt.day} {dt.strftime('%B %Y')}"


# ── Who may delete ───────────────────────────────────────────────────────────

def box_state(tenant_id: int) -> dict:
    """What the owner's Settings › Security box shows.
    kind: 'ok' | 'shopify' | 'not_real' (PhiXtra's own, demo, test)."""
    tenant_id = int(tenant_id)
    conn, cur = _db()
    try:
        cur.execute("SELECT name, account_kind FROM tenants WHERE id=%s", (tenant_id,))
        t = cur.fetchone() or {}
        try:
            cur.execute("SELECT 1 FROM shopify_shops WHERE tenant_id=%s AND uninstalled_at IS NULL LIMIT 1", (tenant_id,))
            shopify = bool(cur.fetchone())
        except Exception:
            conn.rollback()
            shopify = False
    finally:
        cur.close(); conn.close()
    if tenant_id in ic.PROTECTED_TENANT_IDS or t.get("account_kind") != "real":
        kind = "not_real"
    elif shopify:
        kind = "shopify"
    else:
        kind = "ok"
    return {"kind": kind, "business_name": t.get("name") or "", "grace_days": GRACE_DAYS}


def pending(tenant_id: int):
    """The open request for this business, or None."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT * FROM account_delete_requests
                        WHERE tenant_id=%s AND kept_at IS NULL AND deleted_at IS NULL""", (int(tenant_id),))
        return cur.fetchone()
    finally:
        cur.close(); conn.close()


def pending_for_customer(customer_id: int):
    """The open request for this login's business (portal gate, every request)."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT r.tenant_id, r.delete_on, r.business_name FROM account_delete_requests r
                         JOIN customers c ON c.tenant_id = r.tenant_id
                        WHERE c.id=%s AND r.kept_at IS NULL AND r.deleted_at IS NULL""", (int(customer_id),))
        return cur.fetchone()
    finally:
        cur.close(); conn.close()


# ── Ask / keep ───────────────────────────────────────────────────────────────

def request_delete(customer: dict, reason: str) -> dict:
    """Pause the business now and set the delete date. Returns the request."""
    ensure_tables()
    tenant_id = int(customer["tenant_id"])
    st = box_state(tenant_id)
    if st["kind"] != "ok":
        raise ValueError(st["kind"])
    now = datetime.now(timezone.utc)
    delete_on = now + timedelta(days=GRACE_DAYS)
    conn, cur = _db()
    try:
        cur.execute("SELECT id FROM tenants WHERE id=%s FOR UPDATE", (tenant_id,))
        cur.execute("""SELECT 1 FROM account_delete_requests
                        WHERE tenant_id=%s AND kept_at IS NULL AND deleted_at IS NULL""", (tenant_id,))
        if cur.fetchone():
            conn.rollback()
            return pending(tenant_id)
        paused = _pause(cur, tenant_id)
        cur.execute("""INSERT INTO account_delete_requests
                         (tenant_id, customer_id, email, first_name, business_name, reason, requested_at,
                          delete_on, paused, reminded_at, kept_at, deleted_at, last_error)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL,NULL,NULL,NULL)
                       ON CONFLICT (tenant_id) DO UPDATE SET
                         customer_id=EXCLUDED.customer_id, email=EXCLUDED.email, first_name=EXCLUDED.first_name,
                         business_name=EXCLUDED.business_name, reason=EXCLUDED.reason,
                         requested_at=EXCLUDED.requested_at, delete_on=EXCLUDED.delete_on, paused=EXCLUDED.paused,
                         reminded_at=NULL, kept_at=NULL, deleted_at=NULL, last_error=NULL""",
                    (tenant_id, int(customer["id"]), customer.get("email"), customer.get("first_name"),
                     st["business_name"], (reason or "")[:500] or None, now, delete_on,
                     psycopg2.extras.Json(paused)))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close(); conn.close()
    insert_audit_log(admin_username=f"customer:{customer.get('email')}", action="account_delete_requested",
                     tenant_id=tenant_id, details={"delete_on": delete_on.isoformat(), "reason": reason or "",
                                                   "paused": paused})
    r = pending(tenant_id)
    _email_owner("asked", r)
    _email_admins("asked", r)
    return r


def keep(tenant_id: int, by: str) -> bool:
    """Owner changed their mind: put back exactly what was switched off."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT * FROM account_delete_requests
                        WHERE tenant_id=%s AND kept_at IS NULL AND deleted_at IS NULL FOR UPDATE""", (int(tenant_id),))
        r = cur.fetchone()
        if not r:
            conn.rollback()
            return False
        _restore(cur, int(tenant_id), r["paused"] or {})
        cur.execute("UPDATE account_delete_requests SET kept_at=NOW() WHERE tenant_id=%s", (int(tenant_id),))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close(); conn.close()
    insert_audit_log(admin_username=by, action="account_delete_cancelled", tenant_id=int(tenant_id), details={})
    _email_admins("kept", r)
    return True


def _ids(cur, sql, args) -> list:
    cur.execute(sql, args)
    return [int(x["id"]) for x in cur.fetchall()]


def _pause(cur, tenant_id: int) -> dict:
    """Switch the business off; returns what was on, so Keep can put it back."""
    cur.execute("SELECT ai_enabled, meta_ai_enabled FROM tenants WHERE id=%s", (tenant_id,))
    t = cur.fetchone() or {}
    p = {
        "ai_enabled": bool(t.get("ai_enabled")),
        "meta_ai_enabled": bool(t.get("meta_ai_enabled")),
        "wa_ids": _ids(cur, "SELECT id FROM wa_tenants WHERE tenant_id=%s AND active IS TRUE", (tenant_id,)),
        "key_ids": _ids(cur, "SELECT id FROM api_keys WHERE tenant_id=%s AND is_active IS TRUE", (tenant_id,)),
        "team_ids": _ids(cur, "SELECT id FROM team_members WHERE tenant_id=%s AND is_active IS TRUE", (tenant_id,)),
        "sub_ids": [],
    }
    cur.execute("SELECT to_regclass('subscriptions') IS NOT NULL AS ok")
    if cur.fetchone()["ok"]:
        p["sub_ids"] = _ids(cur, """SELECT s.id FROM subscriptions s JOIN customers c ON c.id=s.customer_id
                                     WHERE c.tenant_id=%s AND s.status IN ('active','past_due')
                                       AND NOT COALESCE(s.cancel_at_period_end, FALSE)""", (tenant_id,))
    cur.execute("UPDATE tenants SET ai_enabled=FALSE, meta_ai_enabled=FALSE WHERE id=%s", (tenant_id,))
    if p["wa_ids"]:
        cur.execute("UPDATE wa_tenants SET active=FALSE WHERE id = ANY(%s)", (p["wa_ids"],))
    if p["key_ids"]:
        cur.execute("UPDATE api_keys SET is_active=FALSE WHERE id = ANY(%s)", (p["key_ids"],))
    if p["team_ids"]:
        cur.execute("UPDATE team_members SET is_active=FALSE WHERE id = ANY(%s)", (p["team_ids"],))
    if p["sub_ids"]:
        cur.execute("UPDATE subscriptions SET cancel_at_period_end=TRUE, updated_at=NOW() WHERE id = ANY(%s)", (p["sub_ids"],))
    # Plans billed by a payment provider (not Shopify) can't be stopped from
    # here: PhiXtra's admins are told in the "asked" email.
    cur.execute("""SELECT payment_provider FROM plan_subscriptions
                    WHERE tenant_id=%s AND status='active' AND payment_provider <> 'shopify'""", (tenant_id,))
    p["provider_plans"] = [x["payment_provider"] for x in cur.fetchall()]
    return p


def _restore(cur, tenant_id: int, p: dict):
    cur.execute("UPDATE tenants SET ai_enabled=%s, meta_ai_enabled=%s WHERE id=%s",
                (bool(p.get("ai_enabled", True)), bool(p.get("meta_ai_enabled", False)), tenant_id))
    if p.get("wa_ids"):
        cur.execute("UPDATE wa_tenants SET active=TRUE WHERE tenant_id=%s AND id = ANY(%s)", (tenant_id, p["wa_ids"]))
    if p.get("key_ids"):
        cur.execute("UPDATE api_keys SET is_active=TRUE WHERE tenant_id=%s AND id = ANY(%s)", (tenant_id, p["key_ids"]))
    if p.get("team_ids"):
        cur.execute("UPDATE team_members SET is_active=TRUE WHERE tenant_id=%s AND id = ANY(%s)", (tenant_id, p["team_ids"]))
    if p.get("sub_ids"):
        cur.execute("UPDATE subscriptions SET cancel_at_period_end=FALSE, updated_at=NOW() WHERE id = ANY(%s)", (p["sub_ids"],))


# ── The job ──────────────────────────────────────────────────────────────────

def due() -> list[dict]:
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT * FROM account_delete_requests
                        WHERE kept_at IS NULL AND deleted_at IS NULL ORDER BY delete_on""")
        return cur.fetchall()
    finally:
        cur.close(); conn.close()


def remind(r: dict):
    _email_owner("remind", r)
    conn, cur = _db()
    try:
        cur.execute("UPDATE account_delete_requests SET reminded_at=NOW() WHERE tenant_id=%s", (r["tenant_id"],))
        conn.commit()
    finally:
        cur.close(); conn.close()


def delete_now(r: dict) -> dict:
    """Day 14. Cancels any card plan, deletes everything, then blanks the request
    (kept only as a dated record that the owner asked)."""
    tenant_id = int(r["tenant_id"])
    conn, cur = _db()
    try:
        cur.execute("SELECT to_regclass('subscriptions') IS NOT NULL AS ok")
        if cur.fetchone()["ok"]:
            cur.execute("""UPDATE subscriptions s SET status='cancelled', updated_at=NOW()
                             FROM customers c WHERE c.id=s.customer_id AND c.tenant_id=%s
                              AND s.status IN ('active','past_due')""", (tenant_id,))
        cur.execute("""UPDATE plan_subscriptions SET status='cancelled', updated_at=NOW()
                        WHERE tenant_id=%s AND status='active'""", (tenant_id,))
        conn.commit()
    finally:
        cur.close(); conn.close()
    try:
        res = ic.delete_business(tenant_id, "owner asked (Settings › Delete your account)")
    except Exception as e:
        conn, cur = _db()
        try:
            cur.execute("UPDATE account_delete_requests SET last_error=%s WHERE tenant_id=%s", (str(e)[:500], tenant_id))
            conn.commit()
        finally:
            cur.close(); conn.close()
        raise
    _email_owner("deleted", r)
    conn, cur = _db()
    try:
        cur.execute("""UPDATE account_delete_requests SET deleted_at=NOW(), email=NULL, first_name=NULL,
                              business_name=NULL, customer_id=NULL, last_error=NULL WHERE tenant_id=%s""", (tenant_id,))
        conn.commit()
    finally:
        cur.close(); conn.close()
    _email_admins("deleted", dict(r, removed=res))
    return res


# ── Emails ───────────────────────────────────────────────────────────────────

def _usable(email) -> bool:
    e = (email or "").strip().lower()
    return bool(e) and "@" in e and not any(e.endswith("@" + d) or e.endswith("." + d) for d in ic.NO_EMAIL_DOMAINS)


def email_content(kind: str, r: dict):
    first = escape((r.get("first_name") or "").strip() or "there")
    biz = escape(r.get("business_name") or "your business")
    when = _when(r["delete_on"]) if r.get("delete_on") else ""
    what = "all its contacts, leads, chats, quotes, products, team logins and its WhatsApp connection"
    if kind == "asked":
        return (f"Your PhiXtra account will be deleted on {when}",
                "Your account will be deleted",
                [f"Hi {first}, you asked us to delete your PhiXtra account for <b>{biz}</b>.",
                 f"It will be deleted on <b>{when}</b>, with {what}. Until then your AI Agent, WhatsApp, "
                 "chat box and team logins are switched off, and your plan won't renew.",
                 "Changed your mind? Log in and click <b>Keep my account</b> before then. "
                 "Everything is switched back on as it was."],
                "Log in to keep my account", LOGIN_URL)
    if kind == "remind":
        return (f"Reminder: your PhiXtra account will be deleted on {when}",
                f"{REMIND_DAYS} days until your account is deleted",
                [f"Hi {first}, your PhiXtra account for <b>{biz}</b> will be deleted on <b>{when}</b>, "
                 f"as you asked, with {what}. This can't be undone.",
                 "To keep it, log in and click <b>Keep my account</b> before then."],
                "Log in to keep my account", LOGIN_URL)
    return ("Your PhiXtra account has been deleted",
            "Your account has been deleted",
            [f"Hi {first}, as you asked, your PhiXtra account for <b>{biz}</b> was deleted today.",
             "Billing and invoice records are kept for 7 years, as tax law requires. Everything else is gone.",
             "You're welcome to sign up again any time."],
            "Sign up again", ic.REGISTER_URL)


def _email_owner(kind: str, r: dict):
    if not r or not _usable(r.get("email")):
        return False
    try:
        from portal_routes import _render_comeback_email_html
        from portal_utils import send_email
        subject, heading, paragraphs, cta, url = email_content(kind, r)
        html = _render_comeback_email_html(heading, paragraphs, cta, url, unsubscribe_url=None,
                                           final_note="Questions? Reply to this email or contact support@phixtra.com.")
        return send_email(r["email"], subject, html, reply_to="support@phixtra.com")
    except Exception as e:
        print("⚠️ account_delete owner email:", kind, e)
        return False


def _email_admins(kind: str, r: dict):
    to = [a.strip() for a in os.getenv("ADMIN_EMAILS", "").split(",") if a.strip()]
    if not to or not r:
        return
    biz = escape(r.get("business_name") or "—")
    lines = {
        "asked": f"The owner of <b>{biz}</b> asked to delete their account. It's paused now and will be "
                 f"deleted on {_when(r['delete_on'])}.",
        "kept": f"The owner of <b>{biz}</b> clicked Keep my account. Everything was switched back on.",
        "deleted": f"<b>{biz}</b> was deleted today, as its owner asked.",
    }[kind]
    extra = ""
    if kind == "asked" and r.get("reason"):
        extra += f"<p>Reason: {escape(r['reason'])}</p>"
    provs = (r.get("paused") or {}).get("provider_plans") or []
    if kind == "asked" and provs:
        extra += (f"<p><b>Action:</b> this business pays through {escape(', '.join(provs))}. "
                  "Cancel the plan there so they aren't charged again.</p>")
    if kind == "deleted" and r.get("removed"):
        rr = r["removed"]
        extra += f"<p>{sum(rr['rows_removed'].values())} records and {rr['files_removed']} files removed.</p>"
    html = (f"<div style='font-family:Arial,sans-serif;font-size:13px;color:#0f172a'>"
            f"<h2 style='font-size:17px'>Account deletion</h2><p>{lines}</p>{extra}"
            f"<p>See it in Admin › Customers.</p></div>")
    subject = {"asked": "Account deletion asked", "kept": "Account deletion cancelled",
               "deleted": "Account deleted"}[kind] + f": {r.get('business_name') or ''}"
    try:
        from portal_utils import send_email
        for addr in to:
            send_email(addr, subject, html)
    except Exception as e:
        print("⚠️ account_delete admin email:", kind, e)
