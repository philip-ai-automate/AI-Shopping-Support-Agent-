"""contact_names.py — who wrote the email, in All Contacts and the Sales Pipeline (10 Dec 2026).

Approved mock-up: https://claude.ai/artifact/FfQn7UxUAJ2tnR1iRDmCKL
- The contact, the Sales Pipeline and the Inbox use the person who SIGNED the
  email (email_names.best), written normally (PHILIP → Philip).
- The contact shows "Writes from an email account named …" when the email
  account's name is a different person.
- One contact per email address. A later email signed by a different name
  changes nothing: the team is asked (box in the Inbox email and on the
  contact, one email + app alert) to "Change the name" or "Keep" it.
  Your AI Agent greets whoever signed meanwhile.
"""
import os
import threading
from urllib.parse import quote

import psycopg2.extras
from flask import Blueprint, flash, redirect, request

from db import get_db_connection
import email_names as N

contact_names_bp = Blueprint("contact_names", __name__)
_OK = False
_LOCK = threading.Lock()


def ensure(cur):
    global _OK
    if _OK:
        return
    with _LOCK:
        if _OK:
            return
        cur.execute("SET lock_timeout = '3s'")
        cur.execute("ALTER TABLE wa_contacts ADD COLUMN IF NOT EXISTS email_account_name VARCHAR(200)")
        cur.execute("""CREATE TABLE IF NOT EXISTS contact_name_checks (
            id BIGSERIAL PRIMARY KEY, tenant_id INT NOT NULL, contact_id INT NOT NULL, email TEXT NOT NULL,
            old_name TEXT, new_name TEXT NOT NULL, thread_id BIGINT, channel_id INT,
            status TEXT NOT NULL DEFAULT 'pending', created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            decided_by TEXT, decided_at TIMESTAMPTZ)""")
        cur.execute("""CREATE UNIQUE INDEX IF NOT EXISTS contact_name_checks_once
                       ON contact_name_checks (contact_id, lower(new_name))""")
        cur.connection.commit()
        _OK = True


def _first(n: str) -> str:
    return (n or "").split()[0].lower() if (n or "").split() else ""


def _contact(cur, tenant_id: int, email: str):
    cur.execute("""SELECT id, display_name, contact_person, company_id FROM wa_contacts
                    WHERE tenant_id=%s AND lower(email)=lower(%s) ORDER BY id LIMIT 1""", (tenant_id, email))
    return cur.fetchone()


def resolve(cur, tenant_id: int, email: str, account_name: str, body: str) -> dict:
    """{record: name for the contact / pipeline / Inbox, greet: name the AI Agent
    greets, account: the account's name when it is a different person,
    check: (contact_id, old, new) when a different name signs a known contact}."""
    ensure(cur)
    greet = N.best(account_name, body)
    signed = N.tidy(N.signed_name(body))
    acct = N.tidy(account_name) if account_name and "@" not in account_name else ""
    record, check = greet, None
    c = _contact(cur, tenant_id, email)
    if c:
        # The person on the contact; a contact with a company is named after the company, so only its person counts.
        known = (c["contact_person"] or "").strip() or ("" if c["company_id"] else (c["display_name"] or "").strip())
        if known and "@" not in known:
            record = known                        # one contact per address: nothing changes by itself
            if signed and _first(signed) != _first(known):
                check = (c["id"], known, signed)
    return {"record": record, "greet": greet, "check": check,
            "account": acct if acct and _first(acct) != _first(record) else ""}


def note_account(cur, tenant_id: int, contact_id, account: str) -> None:
    """'Writes from an email account named …' on the contact (kept up to date)."""
    if not contact_id:
        return
    ensure(cur)
    cur.execute("""UPDATE wa_contacts SET email_account_name=%s WHERE id=%s AND tenant_id=%s
                     AND email_account_name IS DISTINCT FROM %s""",
                ((account or None) and account[:200], contact_id, tenant_id, (account or None) and account[:200]))


def ask(tenant_id: int, check: tuple, email: str, thread_id: int, channel_id: int) -> None:
    """A different name signed a known contact's email: record it once and alert
    the mailbox's person (email + app, no reminder, never WhatsApp)."""
    contact_id, old, new = check
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        ensure(cur)
        cur.execute("""INSERT INTO contact_name_checks (tenant_id, contact_id, email, old_name, new_name, thread_id, channel_id)
                       VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id""",
                    (tenant_id, contact_id, email, old, new[:200], thread_id, channel_id))
        made = cur.fetchone()
        conn.commit()
        if not made:
            return                                     # asked before (or kept): never again for this name
        cur.execute("SELECT user_key FROM email_channels WHERE id=%s AND tenant_id=%s", (channel_id, tenant_id))
        ch = cur.fetchone()
        import email_guard_alerts as A
        person = A._person(cur, tenant_id, (ch or {}).get("user_key"))
    finally:
        conn.close()
    if person:
        threading.Thread(target=_alert, args=(tenant_id, person, thread_id, email, old, new), daemon=True).start()


def _alert(tenant_id, person, thread_id, email, old, new):
    import html
    title = "Is this a different person?"
    body = f"An email from {email} is signed {new}. Your contact for this address is {old}. Choose which name to keep."
    url = "/inbox?phone=" + quote(f"em:{thread_id}", safe="")
    portal = (os.getenv("PORTAL_BASE_URL") or "https://portal.phixtra.com").rstrip("/")
    try:
        from portal_utils import send_email
        if person.get("email"):
            send_email(person["email"], title,
                       f"""<div style="font-family:Arial,Helvetica,sans-serif;color:#030C18;max-width:600px">
<p style="font-size:18px;font-weight:700;margin:0 0 8px">{title}</p><p style="margin:0 0 14px">{html.escape(body)}</p>
<p><a href="{portal + url}" style="background:#0B1D40;color:#fff;padding:10px 16px;border-radius:8px;text-decoration:none">Open the email in PhiXtra</a></p>
<p style="font-size:12.5px;color:#5D6673">Nothing changes until you choose.</p></div>""",
                       f"{title}\n\n{body}\n\n{portal + url}")
    except Exception as e:
        print("⚠️ name check alert (email):", e)
    try:
        import requests
        requests.post(os.getenv("WA_GATEWAY_INTERNAL_URL", "http://127.0.0.1:8001") + "/internal/push-send",
                      json={"tenant_id": int(tenant_id), "team_member_ids": person.get("member_ids") or [],
                            "include_owner": bool(person.get("owner")), "title": title,
                            "body": f"An email from {email} is signed {new}, not {old}."[:180],
                            "url": url, "tag": f"name-check-{thread_id}"},
                      headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")}, timeout=15)
    except Exception as e:
        print("⚠️ name check alert (app):", e)


def _pending(where: str, args: tuple):
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        ensure(cur)
        cur.execute(f"""SELECT id, contact_id, email, old_name, new_name FROM contact_name_checks
                         WHERE status='pending' AND {where} ORDER BY id DESC LIMIT 1""", args)
        r = cur.fetchone()
        return dict(r) if r else None
    except Exception as e:
        conn.rollback()
        print("⚠️ name check read:", e)
        return None
    finally:
        conn.close()


@contact_names_bp.app_template_global("name_check_for_thread")
def name_check_for_thread(tenant_id, thread_id):
    return _pending("tenant_id=%s AND thread_id=%s", (int(tenant_id), int(thread_id))) if tenant_id and thread_id else None


@contact_names_bp.app_template_global("name_check_for_contact")
def name_check_for_contact(tenant_id, contact_id):
    return _pending("tenant_id=%s AND contact_id=%s", (int(tenant_id), int(contact_id))) if tenant_id and contact_id else None


def decide(tenant_id: int, check_id: int, action: str, actor: str) -> dict | None:
    """change: the contact, its Sales Pipeline cards and its emails take the new
    name (only where they still show the old one). keep: nothing changes."""
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        ensure(cur)
        cur.execute("""UPDATE contact_name_checks SET status=%s, decided_by=%s, decided_at=NOW()
                        WHERE id=%s AND tenant_id=%s AND status='pending' RETURNING *""",
                    ("changed" if action == "change" else "kept", actor[:200], check_id, tenant_id))
        c = cur.fetchone()
        if c and action == "change":
            old, new, cid = c["old_name"] or "", c["new_name"], c["contact_id"]
            cur.execute("""UPDATE wa_contacts SET
                               contact_person = CASE WHEN lower(COALESCE(contact_person,''))=lower(%s) OR COALESCE(contact_person,'')=''
                                                     THEN %s ELSE contact_person END,
                               display_name   = CASE WHEN lower(COALESCE(display_name,''))=lower(%s) THEN %s ELSE display_name END,
                               updated_at=NOW()
                            WHERE id=%s AND tenant_id=%s""", (old, new, old, new, cid, tenant_id))
            cur.execute("""UPDATE merchant_pipeline_leads SET
                               contact_person = CASE WHEN lower(COALESCE(contact_person,''))=lower(%s) THEN %s ELSE contact_person END,
                               customer_name  = CASE WHEN lower(COALESCE(customer_name,''))=lower(%s) THEN %s ELSE customer_name END
                            WHERE tenant_id=%s AND wa_contact_id=%s""", (old, new, old, new, tenant_id, cid))
            cur.execute("""UPDATE email_threads SET customer_name=%s
                            WHERE tenant_id=%s AND lower(customer_email)=lower(%s) AND lower(COALESCE(customer_name,''))=lower(%s)""",
                        (new, tenant_id, c["email"], old))
            # The account's name stays on the contact only while it is a different person.
            cur.execute("""UPDATE wa_contacts SET email_account_name=NULL WHERE id=%s AND tenant_id=%s
                             AND split_part(lower(COALESCE(email_account_name,'')),' ',1)=split_part(lower(%s),' ',1)""",
                        (cid, tenant_id, new))
        conn.commit()
        return dict(c) if c else None
    finally:
        conn.close()


@contact_names_bp.route("/contacts/name-check/<int:check_id>", methods=["POST"])
def name_check_decide(check_id: int):
    from portal_routes import (_require_login, _get_customer, _customer_id, _current_actor,
                               _team_member_has_permission)
    r = _require_login()
    if r:
        return r
    back = request.form.get("back") or "/inbox"
    if not back.startswith("/"):
        back = "/inbox"
    if not _team_member_has_permission("crm.contacts_edit"):
        flash("You don't have permission to change contacts. Ask the account owner.", "warning")
        return redirect(back)
    customer = _get_customer(_customer_id())
    actor = _current_actor(customer)
    action = "change" if request.form.get("action") == "change" else "keep"
    c = decide(int(customer["tenant_id"]), check_id, action, actor["label"])
    if not c:
        flash("Someone already chose for this email.", "info")
    elif action == "change":
        flash(f"Changed to {c['new_name']} on the contact, the Sales Pipeline and the Inbox.", "success")
    else:
        flash(f"Kept {c['old_name']}. You won't be asked again about {c['new_name']}.", "success")
    return redirect(back)
