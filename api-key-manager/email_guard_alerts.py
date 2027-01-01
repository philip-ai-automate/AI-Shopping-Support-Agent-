"""email_guard_alerts.py — an alert when an email needs your reply (10 Dec 2026).

Guardrail decision 3 (https://claude.ai/artifact/9kfjt3Kt4vx5E7jPy6VK8w): until
now nothing told anyone when an email was waiting. Now the person whose
mailbox it is gets an email and a PhiXtra app alert when:
  approve  — your AI Agent wrote a reply that waits for approval
  held     — your AI Agent's reply was held by the fact check (nothing sent)
  handover — your AI Agent handed the email to the team
  no_ai    — no AI replies on the plan, or they have run out (23 Dec 2026)
plus ONE reminder 10 minutes later if it is still waiting (like the chat
channels). Never WhatsApp. Never raises.
"""
import os
import threading
import time
from urllib.parse import quote

import psycopg2.extras

from db import get_db_connection

REMIND_AFTER_MIN = 10
PORTAL = (os.getenv("PORTAL_BASE_URL") or "https://portal.phixtra.com").rstrip("/")
_OK = False
_LOCK = threading.Lock()

WORDS = {
    "approve": ("An email reply is waiting for your approval",
                "Your AI Agent wrote a reply to {who}. Check it and press Send."),
    "held": ("An email needs your reply",
             "Your AI Agent didn't send a reply to {who}: it couldn't check every fact. A suggested reply is ready."),
    "handover": ("An email needs your reply",
                 "Your AI Agent handed {who}'s email to you. A suggested reply is ready."),
    "chased": ("A customer is waiting for your reply",
               "{who} asked again about something your AI Agent already passed to you."),
    "no_ai": ("An email needs your reply",
              "Your AI Agent has no AI replies available, so the email from {who} is waiting for you."),
}


def _ensure(cur):
    global _OK
    if _OK:
        return
    with _LOCK:
        if _OK:
            return
        cur.execute("SET lock_timeout = '3s'")
        cur.execute("""CREATE TABLE IF NOT EXISTS email_wait_alerts (
            id BIGSERIAL PRIMARY KEY, tenant_id INT NOT NULL, thread_id BIGINT NOT NULL, kind TEXT NOT NULL,
            sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), reminder_at TIMESTAMPTZ, done_at TIMESTAMPTZ)""")
        cur.execute("""CREATE INDEX IF NOT EXISTS email_wait_alerts_open ON email_wait_alerts (sent_at)
                       WHERE done_at IS NULL AND reminder_at IS NULL""")
        cur.connection.commit()
        _OK = True


def _person(cur, tenant_id: int, user_key: str) -> dict | None:
    """The mailbox's person: email, and who to send the app alert to."""
    kind, _, pid = (user_key or "").partition(":")
    try:
        pid = int(pid)
    except Exception:
        return None
    if kind == "owner":
        cur.execute("SELECT email FROM customers WHERE id=%s AND tenant_id=%s", (pid, tenant_id))
        r = cur.fetchone()
        return {"email": r["email"], "member_ids": [], "owner": True} if r else None
    if kind == "team":
        cur.execute("SELECT email FROM team_members WHERE id=%s AND tenant_id=%s AND is_active", (pid, tenant_id))
        r = cur.fetchone()
        return {"email": r["email"], "member_ids": [pid], "owner": False} if r else None
    return None


def _send(tenant_id: int, person: dict, thread_id: int, kind: str, who: str, reminder: bool) -> None:
    title, body = WORDS[kind]
    body = body.format(who=who or "a customer")
    if reminder:
        title = "Reminder: " + title[0].lower() + title[1:]
    foot = ("Your customer is told once that your team will reply." if kind == "no_ai"
            else "Nothing is sent to your customer until you send it.")
    url = "/inbox?phone=" + quote(f"em:{thread_id}", safe="")
    try:
        import html
        from portal_utils import send_email
        if person.get("email"):
            send_email(person["email"], title,
                       f"""<div style="font-family:Arial,Helvetica,sans-serif;color:#030C18;max-width:600px">
<p style="font-size:18px;font-weight:700;margin:0 0 8px">{html.escape(title)}</p>
<p style="margin:0 0 14px">{html.escape(body)}</p>
<p><a href="{PORTAL + url}" style="background:#0B1D40;color:#fff;padding:10px 16px;border-radius:8px;text-decoration:none">Open the email in PhiXtra</a></p>
<p style="font-size:12.5px;color:#5D6673">{foot}</p></div>""",
                       f"{title}\n\n{body}\n\n{PORTAL + url}")
    except Exception as e:
        print("⚠️ email wait alert (email):", e)
    try:
        import requests
        requests.post(os.getenv("WA_GATEWAY_INTERNAL_URL", "http://127.0.0.1:8001") + "/internal/push-send",
                      json={"tenant_id": int(tenant_id), "team_member_ids": person.get("member_ids") or [],
                            "include_owner": bool(person.get("owner")), "title": title[:120], "body": body[:180],
                            "url": url,
                            # 17 Dec 2026 (user): each alert shows separately on the phone
                            "tag": f"email-wait-{thread_id}" + ("" if reminder else f"-{int(time.time() * 1000)}")},
                      headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")}, timeout=15)
    except Exception as e:
        print("⚠️ email wait alert (app):", e)


def alert(tenant_id: int, channel_id: int, thread_id: int, kind: str, who: str) -> None:
    """First alert for this wait. Runs in the background."""
    def _run():
        conn = get_db_connection()
        if not conn:
            return
        try:
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            _ensure(cur)
            cur.execute("SELECT user_key FROM email_channels WHERE id=%s AND tenant_id=%s", (channel_id, tenant_id))
            ch = cur.fetchone()
            person = _person(cur, tenant_id, (ch or {}).get("user_key"))
            cur.execute("""UPDATE email_wait_alerts SET done_at=NOW() WHERE thread_id=%s AND done_at IS NULL""",
                        (thread_id,))
            cur.execute("INSERT INTO email_wait_alerts (tenant_id, thread_id, kind) VALUES (%s,%s,%s)",
                        (tenant_id, thread_id, kind))
            conn.commit()
            if person:
                _send(tenant_id, person, thread_id, kind, who, False)
        except Exception as e:
            conn.rollback()
            print("⚠️ email wait alert:", e)
        finally:
            conn.close()
    threading.Thread(target=_run, daemon=True).start()


def done(cur, thread_id: int) -> None:
    """Someone answered: no reminder. Uses the caller's transaction."""
    try:
        cur.execute("SAVEPOINT ega_done")
        cur.execute("UPDATE email_wait_alerts SET done_at=NOW() WHERE thread_id=%s AND done_at IS NULL", (thread_id,))
        cur.execute("RELEASE SAVEPOINT ega_done")
    except Exception as e:
        # e.g. the table isn't there yet: nothing to stop; the caller's work stays.
        try:
            cur.execute("ROLLBACK TO SAVEPOINT ega_done")
        except Exception:
            pass
        print("⚠️ email wait alert done:", e)


def reminders() -> int:
    """One reminder, 10 minutes on, for waits nobody has answered."""
    conn = get_db_connection()
    if not conn:
        return 0
    n = 0
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        _ensure(cur)
        cur.execute(f"""UPDATE email_wait_alerts a SET reminder_at=NOW()
                         WHERE a.id IN (SELECT id FROM email_wait_alerts WHERE done_at IS NULL AND reminder_at IS NULL
                                          AND sent_at < NOW() - INTERVAL '{int(REMIND_AFTER_MIN)} minutes'
                                          ORDER BY sent_at LIMIT 50 FOR UPDATE SKIP LOCKED)
                        RETURNING a.id, a.tenant_id, a.thread_id, a.kind""")
        due = cur.fetchall()
        conn.commit()
        for a in due:
            cur.execute("""SELECT t.needs_reply, t.channel_id, COALESCE(t.customer_name, t.customer_email) AS who,
                                  EXISTS (SELECT 1 FROM email_messages m WHERE m.thread_id=t.id AND m.status='pending') AS pending
                             FROM email_threads t WHERE t.id=%s""", (a["thread_id"],))
            t = cur.fetchone()
            if not t or not (t["needs_reply"] or t["pending"]):
                continue
            cur.execute("SELECT user_key FROM email_channels WHERE id=%s", (t["channel_id"],))
            ch = cur.fetchone()
            person = _person(cur, a["tenant_id"], (ch or {}).get("user_key"))
            if person:
                _send(a["tenant_id"], person, a["thread_id"], a["kind"], t["who"], True)
                n += 1
    except Exception as e:
        conn.rollback()
        print("⚠️ email wait reminders:", e)
    finally:
        conn.close()
    return n
