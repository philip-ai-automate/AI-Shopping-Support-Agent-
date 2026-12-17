"""
staff_alerts.py — instant staff alerts when a chat needs a person (2026-09-25).

When a message arrives that no AI will answer (a new chat on an account with
the AI switched off, or a chat the AI hands over), every active team member
of that account who has "Chat alerts" switched on — and who is allowed to see
that chat — gets a WhatsApp alert on their personal number plus an email,
within seconds. If no staff member has replied 10 minutes later, the ones who
asked for it get a single reminder.

Alert settings are team-member properties (team_members.alert_enabled,
alert_reminder, alert_phone), set on the portal's Team page. If nobody on the
account has alerts on, the account owner's email is alerted instead so no
chat is missed silently.

Every WhatsApp alert is sent from ONE PhiXtra number (env
PHIXTRA_ALERT_SENDER_PHONE_NUMBER_ID) using ONE approved template on that
number (wa_templates types 'staff_chat_alert' / 'staff_chat_reminder'), so no
merchant needs a Meta template of their own. Until the template is approved,
a plain-text message is tried, which Meta only delivers if the staff member
messaged the sender number in the last 24 hours — the email always goes.
"""

import asyncio
import html as _html
import os
import re
import smtplib
from datetime import datetime, timezone, timedelta
from email.message import EmailMessage

import psycopg2.extras

import push_notify

from wa_db import get_db_connection, get_active_template
from data_crypto import enc as _enc, dec as _dec   # visitor details + previews encrypted at rest (10 Nov 2026)
from meta_sender import send_text, send_template

NEW_CHAT_WINDOW = timedelta(hours=2)   # one alert per chat per 2 hours

# 17 Dec 2026 (user): every AI hand-over is its own record and its own alert,
# on every channel, and each shows separately on the phone (no stacking).
# The 2-hour window above still applies to "new chat" alerts only.
def _alert_tag(base: str, reason: str, alert_id) -> str:
    return f"{base}-h{alert_id}" if reason == "handoff" and alert_id else base


def _one_reminder_per_chat(cur, tenant_id: int, channel: str, chat_key: str) -> None:
    """A new hand-over alert restarts the chat's 10-minute reminder clock:
    earlier alerts of the same chat send no reminder of their own."""
    cur.execute("""UPDATE chat_alerts SET reminder_sent_at = NOW()
                    WHERE tenant_id=%s AND channel=%s AND chat_key=%s
                      AND reminder_sent_at IS NULL AND replied_at IS NULL""",
                (tenant_id, channel, chat_key))
REMINDER_AFTER  = timedelta(minutes=10)
_PORTAL = os.getenv("PORTAL_BASE_URL", "https://portal.phixtra.com").rstrip("/")
_WAT = timezone(timedelta(hours=1))


def _digits(p) -> str:
    return re.sub(r"\D", "", p or "")


def _one_line(s) -> str:
    """Meta refuses template values with new lines, tabs or 4+ spaces in a row."""
    return re.sub(r"\s+", " ", str(s or "")).strip() or "-"


def _sender_id() -> str:
    return (os.getenv("PHIXTRA_ALERT_SENDER_PHONE_NUMBER_ID") or "").strip()


def _support_ids() -> set:
    """PhiXtra's own support number(s): only there do we look the sender up
    as a PhiXtra merchant — never on a merchant's account, where it would
    leak one business's details to another."""
    raw = os.getenv("PHIXTRA_SUPPORT_PHONE_NUMBER_IDS", "")
    return {x.strip() for x in raw.split(",") if x.strip()}


def _setting(cur, key: str, default: str = "") -> str:
    """system_settings value (26 Nov 2026: staff_wa_alerts, android_app_url).
    Set by PhiXtra, never hard-coded here."""
    try:
        cur.execute("SELECT setting_value FROM system_settings WHERE setting_key=%s", (key,))
        r = cur.fetchone()
        v = (r or {}).get("setting_value") if isinstance(r, dict) else (r[0] if r else None)
        return (v if v is not None else default).strip()
    except Exception:
        return default


def _wa_alerts_on(cur) -> bool:
    """WhatsApp alerts to staff end on the day the Android app goes live
    (user 26 Nov 2026: handovers by the PhiXtra app + email only).
    system_settings staff_wa_alerts = 'off' turns them off."""
    return _setting(cur, "staff_wa_alerts", "on").lower() != "off"


def _app_url(cur) -> str:
    """Google Play link for the PhiXtra app; empty until the app is live, and
    then nothing about the app is shown."""
    u = _setting(cur, "android_app_url", "")
    return u if u.startswith("https://") else ""


def _ios_app_url(cur) -> str:
    """App Store link for the iPhone app (2 Dec 2026); empty until it is live."""
    u = _setting(cur, "ios_app_url", "")
    return u if u.startswith("https://") else ""


def _mark_app_box(cur, tenant_id: int, recips: list) -> None:
    """Recipients whose phone doesn't get PhiXtra app alerts yet get a 'Get the
    app' box at the bottom of the alert email (stops once they turn alerts on).
    The box shows a button for each store the app is live on."""
    url, ios = _app_url(cur), _ios_app_url(cur)
    for r in recips:
        r.pop("app_url", None); r.pop("ios_url", None)
        if not (url or ios) or not r.get("email"):
            continue
        try:
            if r.get("kind") == "member" and r.get("id"):
                cur.execute("SELECT 1 FROM push_devices WHERE tenant_id=%s AND team_member_id=%s LIMIT 1",
                            (tenant_id, r["id"]))
                has = bool(cur.fetchone())
            elif r.get("kind") == "owner":
                has = push_notify.has_owner_devices(cur, tenant_id)
            else:
                has = True
        except Exception:
            has = True
        if not has:
            r["app_url"], r["ios_url"] = url, ios


def _ensure_schema(cur) -> None:
    """Idempotent. The portal's migrations create these too; the gateway
    creates them itself so an alert never fails on a fresh start order."""
    for col, typ in (("alert_enabled", "BOOLEAN NOT NULL DEFAULT FALSE"),
                     ("alert_reminder", "BOOLEAN NOT NULL DEFAULT TRUE"),
                     ("alert_phone", "VARCHAR(32)")):
        cur.execute(f"ALTER TABLE team_members ADD COLUMN IF NOT EXISTS {col} {typ}")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS chat_alerts (
            id               BIGSERIAL PRIMARY KEY,
            tenant_id        INTEGER NOT NULL,
            channel          VARCHAR(20) NOT NULL DEFAULT 'whatsapp',
            chat_key         VARCHAR(128) NOT NULL,
            phone_number_id  VARCHAR(64),
            reason           VARCHAR(20) NOT NULL,
            customer_label   TEXT,
            preview          TEXT,
            recipients       JSONB NOT NULL DEFAULT '[]',
            first_alert_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            reminder_sent_at TIMESTAMPTZ,
            replied_at       TIMESTAMPTZ
        )""")
    cur.execute("CREATE INDEX IF NOT EXISTS chat_alerts_open_idx ON chat_alerts (tenant_id, channel, chat_key, first_alert_at)")


def init_staff_alert_tables() -> None:
    conn = get_db_connection()
    if not conn:
        return
    cur = conn.cursor()
    try:
        _ensure_schema(cur)
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"⚠️ [STAFF ALERT] schema error: {e}")
    finally:
        cur.close(); conn.close()


# ── Who is alerted ───────────────────────────────────────────────────────────

def _recipients(cur, tenant_id: int, phone_number_id: str) -> list:
    """Active team members with alerts on who can answer chats on this
    number — i.e. have it ticked on the Team page (team_member_numbers,
    2026-10-01, was per AI agent). Same "zero rows = zero access" rule as
    the Inbox, so nobody is alerted about a chat they can't open; when
    nobody qualifies the caller falls back to the owner's email."""
    cur.execute("""
        SELECT tm.id, tm.name, tm.email, tm.alert_phone, tm.alert_reminder
          FROM team_members tm
         WHERE tm.tenant_id = %s AND tm.is_active AND tm.alert_enabled
           AND EXISTS (SELECT 1 FROM team_member_numbers n
                        WHERE n.team_member_id = tm.id AND n.phone_number_id = %s)
         ORDER BY tm.id
    """, (tenant_id, phone_number_id))
    return [dict(r, kind="member") for r in cur.fetchall() or []]


def _member_sees_chat(cur, tenant_id: int, member_id: int, numbers=(), emails=(), claim_key: str = "") -> bool:
    """Same rule as the portal Inbox (_inbox_can_see, user 2026-10-08): a
    member whose role lacks "See all chats" (inbox.see_all, or any
    Team-management tick) is only alerted about chats with their own
    contacts, chats they claimed, or people who belong to nobody yet."""
    cur.execute("""SELECT r.permissions FROM team_members tm
                     LEFT JOIN tenant_roles r ON r.id = tm.role_id AND r.tenant_id = tm.tenant_id
                    WHERE tm.id = %s""", (member_id,))
    perms = ((cur.fetchone() or {}).get("permissions")) or {}
    if isinstance(perms, str):
        import json as _json
        perms = _json.loads(perms or "{}")
    if perms.get("inbox.see_all") or any(v for k, v in perms.items() if k.startswith("team.")):
        return True
    me = f"team:{int(member_id)}"
    ds = [d for d in (_digits(n) for n in numbers) if len(d) >= 7]
    es = [e.strip().lower() for e in emails if e and e.strip()]
    owners = []
    if ds or es:
        cur.execute("""
            SELECT c.added_by_key AS k FROM wa_contacts c
             WHERE c.tenant_id = %(t)s AND c.added_by_key IS NOT NULL
               AND (regexp_replace(COALESCE(c.whatsapp_number,''), '\\D', '', 'g') = ANY(%(d)s)
                    OR regexp_replace(COALESCE(c.phone,''), '\\D', '', 'g') = ANY(%(d)s)
                    OR lower(c.email) = ANY(%(e)s))
            UNION ALL
            SELECT l.assigned_key FROM merchant_pipeline_leads l
              LEFT JOIN wa_contacts c ON c.id = l.wa_contact_id
             WHERE l.tenant_id = %(t)s AND l.assigned_key IS NOT NULL
               AND (regexp_replace(COALESCE(l.whatsapp_number,''), '\\D', '', 'g') = ANY(%(d)s)
                    OR regexp_replace(COALESCE(l.phone,''), '\\D', '', 'g') = ANY(%(d)s)
                    OR lower(l.email) = ANY(%(e)s)
                    OR regexp_replace(COALESCE(c.whatsapp_number,''), '\\D', '', 'g') = ANY(%(d)s)
                    OR regexp_replace(COALESCE(c.phone,''), '\\D', '', 'g') = ANY(%(d)s)
                    OR lower(c.email) = ANY(%(e)s))
        """, {"t": tenant_id, "d": ds, "e": es})
        owners = [r["k"] for r in cur.fetchall() or []]
    if me in owners:
        return True
    if claim_key:
        if claim_key.startswith(("web:", "fb:")):
            cur.execute("SELECT assigned_to_key FROM wa_conversation_assignments WHERE tenant_id=%s AND customer_phone=%s",
                        (tenant_id, claim_key))
        else:
            cur.execute("""SELECT assigned_to_key FROM wa_conversation_assignments
                            WHERE tenant_id=%s AND regexp_replace(customer_phone, '\\D', '', 'g') = %s""",
                        (tenant_id, _digits(claim_key)))
        r = cur.fetchone()
        if r and r.get("assigned_to_key"):
            return r["assigned_to_key"] == me
    return not owners


def _only_who_may_see(cur, tenant_id: int, recips: list, numbers=(), emails=(), claim_key: str = "") -> list:
    return [r for r in recips if r.get("kind") != "member" or not r.get("id")
            or _member_sees_chat(cur, tenant_id, r["id"], numbers, emails, claim_key)]


def _web_identity(cur, tenant_id: int, session_id: str):
    cur.execute("""SELECT (ARRAY_AGG(whatsapp_number ORDER BY created_at DESC) FILTER (WHERE whatsapp_number IS NOT NULL))[1] AS wa,
                          (ARRAY_AGG(visitor_email ORDER BY created_at DESC) FILTER (WHERE visitor_email IS NOT NULL))[1] AS em
                     FROM handoff_requests WHERE tenant_id=%s AND session_id=%s""", (tenant_id, session_id))
    r = cur.fetchone() or {}
    wa, em = _dec(r.get("wa")), _dec(r.get("em"))
    return [wa] if wa else [], [em] if em else []


def _owner_fallback(cur, tenant_id: int) -> list:
    cur.execute("""
        SELECT COALESCE(c.handoff_notify_email, c.email) AS email,
               COALESCE(NULLIF(c.first_name, ''), 'there') AS name
          FROM customers c
         WHERE c.tenant_id = %s AND c.is_active
         ORDER BY c.id LIMIT 1
    """, (tenant_id,))
    r = cur.fetchone()
    if not r or not r.get("email"):
        return []
    return [{"id": None, "kind": "owner", "name": r["name"], "email": r["email"],
             "alert_phone": None, "alert_reminder": True}]


def _with_owner_devices(cur, tenant_id: int, recips: list) -> list:
    """Add the owner's phone-notification devices as a recipient (no WhatsApp,
    no email — those keep their own rules) when the owner turned any on."""
    if any(r.get("kind") in ("owner", "owner_push") for r in recips):
        return recips
    if push_notify.has_owner_devices(cur, tenant_id):
        return recips + [{"id": None, "kind": "owner_push", "name": "Owner", "email": None,
                          "alert_phone": None, "alert_reminder": True}]
    return recips


def _real(recips) -> bool:
    """Was anyone alerted by WhatsApp/email (not just the owner's devices)?"""
    return any((r or {}).get("kind") in ("member", "owner") for r in (recips or []))


def _customer_label(cur, phone_number_id: str, customer_phone: str, profile_name: str) -> str:
    if phone_number_id in _support_ids():
        tail = _digits(customer_phone)[-10:]
        if tail:
            cur.execute("""
                SELECT t.name FROM customers c JOIN tenants t ON t.id = c.tenant_id
                 WHERE RIGHT(regexp_replace(COALESCE(c.phone_number, ''), '\\D', '', 'g'), 10) = %s
                 ORDER BY c.id LIMIT 1
            """, (tail,))
            r = cur.fetchone()
            if r and r.get("name"):
                return r["name"]
    return (profile_name or "").strip() or f"+{_digits(customer_phone)}"


# ── Sending ──────────────────────────────────────────────────────────────────

def _send_email(to_email: str, subject: str, heading: str, account: str,
                rows: list, footer: str, app_url: str = "", url: str = "/inbox",
                ios_url: str = "") -> None:
    host = os.getenv("SMTP_HOST", "").strip()
    port = int(os.getenv("SMTP_PORT", "587"))
    user = os.getenv("SMTP_USER", "").strip()
    password = os.getenv("SMTP_PASSWORD", "").strip()
    sender = os.getenv("SMTP_FROM", user or "no-reply@phixtra.com").strip()
    if not host or not to_email:
        return
    app_box = ""
    if app_url or ios_url:
        _btn = ('<a href="{}" style="display:inline-block;background:#000;color:#fff;padding:8px 14px;border-radius:8px;'
                'text-decoration:none;font-weight:700;font-size:13px;margin:0 8px 6px 0">{}</a>')
        app_box = (
            '<div style="margin-top:16px;background:#E8F0FE;border-radius:10px;padding:14px 16px">'
            '<p style="margin:0 0 4px;font-weight:800;font-size:14px;color:#0B2A5B">Get handovers instantly: install the PhiXtra app</p>'
            '<p style="margin:0 0 10px;font-size:13px;color:#344054">Your phone alerts you the moment a customer needs a person.</p>'
            + (_btn.format(_html.escape(app_url), "Get it on Google Play") if app_url else "")
            + (_btn.format(_html.escape(ios_url), "Download on the App Store") if ios_url else "")
            + '</div>')
    trs = "".join(
        f'<tr><td style="padding:7px 10px;border:1px solid #E5E7EB;background:#F9FAFB;font-weight:700;width:130px;font-size:13px">{_html.escape(k)}</td>'
        f'<td style="padding:7px 10px;border:1px solid #E5E7EB;font-size:13.5px">{_html.escape(v)}</td></tr>'
        for k, v in rows)
    body = f"""
    <div style="font-family:Arial,sans-serif;max-width:560px;margin:0 auto;color:#101828">
      <div style="background:#030C18;padding:16px 20px;border-radius:12px 12px 0 0">
        <p style="color:#25D366;font-size:11px;font-weight:800;letter-spacing:.1em;text-transform:uppercase;margin:0 0 4px">{_html.escape(account)}</p>
        <h2 style="color:#fff;margin:0;font-size:19px">{_html.escape(heading)}</h2>
      </div>
      <div style="border:1px solid #E5E7EB;border-top:none;border-radius:0 0 12px 12px;padding:18px 20px">
        <table style="border-collapse:collapse;width:100%;margin:0 0 16px">{trs}</table>
        <a href="{_html.escape(_PORTAL + url if url.startswith('/') else _PORTAL + '/inbox')}" style="display:inline-block;background:#25D366;color:#03240F;padding:11px 18px;border-radius:10px;text-decoration:none;font-weight:800">Open the Inbox and reply</a>
        <p style="color:#667085;font-size:12.5px;margin-top:14px">{_html.escape(footer)}</p>{app_box}
      </div>
    </div>"""
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, to_email, subject
    msg.set_content("\n".join(f"{k}: {v}" for k, v in rows) + f"\n\nReply: {_PORTAL}/inbox\n\n{footer}"
                    + ("\n\nGet handovers instantly: install the PhiXtra app."
                       + (f"\nGoogle Play: {app_url}" if app_url else "")
                       + (f"\nApp Store: {ios_url}" if ios_url else "") if (app_url or ios_url) else ""))
    msg.add_alternative(body, subtype="html")
    try:
        with smtplib.SMTP(host, port, timeout=15) as s:
            s.starttls()
            if user and password:
                s.login(user, password)
            s.send_message(msg)
    except Exception as e:
        print(f"⚠️ [STAFF ALERT] email to {to_email} failed: {e}")


async def _send_whatsapp(to_phone: str, template_type: str, params: list, text: str) -> bool:
    to = _digits(to_phone)
    sid = _sender_id()
    if not to or not sid:
        return False
    conn = get_db_connection()
    if not conn:
        return False
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute("SELECT tenant_id, access_token FROM wa_tenants WHERE phone_number_id=%s AND active LIMIT 1", (sid,))
        s = cur.fetchone()
    finally:
        cur.close(); conn.close()
    if not s:
        print(f"⚠️ [STAFF ALERT] alert sender {sid} not connected")
        return False
    tmpl = get_active_template(int(s["tenant_id"]), template_type)
    if tmpl and await send_template(sid, s["access_token"], to, tmpl["template_name"],
                                    tmpl["language_code"], [_one_line(p) for p in params]):
        return True
    return await send_text(sid, s["access_token"], to, text)


async def _deliver(recipients: list, *, account: str, label: str, preview: str,
                   when: str, reminder: bool, channel: str = "WhatsApp",
                   tenant_id: int = None, url: str = "/inbox", tag: str = "",
                   reason: str = "new_chat") -> None:
    preview80 = (preview or "")[:80]
    wa_on, app_url = True, ""
    conn = get_db_connection()
    if conn:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        try:
            wa_on = _wa_alerts_on(cur)
            if tenant_id:
                _mark_app_box(cur, int(tenant_id), recipients)
        finally:
            cur.close(); conn.close()
    for r in recipients:
        if reminder and not r.get("alert_reminder"):
            continue
        if reminder:
            text = (f"⏰ *Still waiting: 10 minutes, no reply*\nAccount: *{account}*\n"
                    f"👤 *{label}* is still waiting for a reply.\n\n👉 Reply now: {_PORTAL}/inbox")
            params = [account, label]
            subject = f"⏰ Still waiting for a reply: {label}"
            heading = "A chat has waited 10 minutes"
            footer = "Nobody on your team has replied yet. This is the only reminder for this chat."
        else:
            text = (f"🆘 *New chat needs a reply*\nAccount: *{account}*\n\n👤 From: *{label}*\n"
                    f"💬 \"{preview80}\"\n🕐 {when}\n\n👉 Reply now: {_PORTAL}/inbox")
            params = [account, label, preview80 or "-", when]
            subject = f"🆘 New chat needs a reply: {label}"
            heading = "A chat is waiting for a reply"
            footer = "If nobody replies within 10 minutes, you'll get one reminder."
        # 8 Dec 2026 (user): PhiXtra sends no WhatsApp alerts. Email + app only.
        if r.get("email"):
            await asyncio.to_thread(_send_email, r["email"], subject, heading, account,
                                    [("From", label), ("Channel", channel),
                                     ("Message", preview or "-"), ("Received", when)], footer,
                                    r.get("app_url") or "", url, r.get("ios_url") or "")
    # Phone notifications (2026-10-11): the same people's devices, plus every
    # device the owner turned on. Each person's WhatsApp/email above is unchanged.
    if tenant_id:
        member_ids = [r["id"] for r in recipients if r.get("kind") == "member" and r.get("id")
                      and (not reminder or r.get("alert_reminder"))]
        include_owner = any(r.get("kind") in ("owner", "owner_push") for r in recipients)
        if member_ids or include_owner:
            if reminder:
                title, body = f"Reminder · {label} is still waiting", f"{account} · Nobody has replied for 10 minutes."
            elif channel == "Website chat":
                title = f"{account} · Website chat"
                body = f'{label}: "{preview80}"' if preview80 else "A website visitor asked to talk to a person."
            elif reason == "handoff":
                title = f"{account} · AI Agent handed over {label}"
                body = f'"{preview80}"' if preview80 else "A customer is waiting for a person."
            else:
                title = f"{account} · {label} needs a reply"
                body = f'"{preview80}"' if preview80 else "A new chat is waiting for a reply."
            try:
                await push_notify.push_to(int(tenant_id), member_ids, include_owner,
                                          title=title, body=body, url=url, tag=tag or url)
            except Exception as e:
                print(f"⚠️ [STAFF ALERT] phone notifications tenant={tenant_id} failed: {e}")


# ── Entry points ─────────────────────────────────────────────────────────────

async def alert_chat_needs_reply(tenant_id: int, phone_number_id: str, customer_phone: str,
                                 text: str, profile_name: str = "", reason: str = "new_chat",
                                 allow_owner_fallback: bool = True) -> bool:
    """Alert staff that a WhatsApp chat needs a person. Once per chat per
    NEW_CHAT_WINDOW. Returns True if anyone (member or owner) was alerted —
    callers with their own older fallback (the AI hand-over alert) pass
    allow_owner_fallback=False and use their own path when this is False."""
    conn = get_db_connection()
    if not conn:
        return False
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        _ensure_schema(cur)
        _prev = None
        if reason != "handoff":        # every hand-over alerts (17 Dec 2026)
            cur.execute("""
                SELECT recipients FROM chat_alerts
                 WHERE tenant_id=%s AND channel='whatsapp' AND chat_key=%s
                   AND first_alert_at > NOW() - %s
                 LIMIT 1
            """, (tenant_id, _digits(customer_phone), NEW_CHAT_WINDOW))
            _prev = cur.fetchone()
        if _prev:
            conn.commit()
            # Already alerted for this chat: whoever took it over hears about
            # each new message (26 Nov 2026).
            asyncio.create_task(alert_customer_replied(
                tenant_id, "whatsapp", customer_phone,
                _customer_label(cur, phone_number_id, customer_phone, profile_name), text))
            # Only the owner's devices were told → the caller's own owner
            # alert still runs, exactly as before phone notifications.
            return _real(_prev.get("recipients"))
        recips = _only_who_may_see(cur, tenant_id, _recipients(cur, tenant_id, phone_number_id),
                                   [customer_phone], [], customer_phone)
        if not recips and allow_owner_fallback:
            recips = _owner_fallback(cur, tenant_id)
        alerted = _real(recips)
        recips = _with_owner_devices(cur, tenant_id, recips)
        if not recips:
            conn.commit()
            return False
        cur.execute("SELECT name FROM tenants WHERE id=%s", (tenant_id,))
        account = ((cur.fetchone() or {}).get("name") or "Your business").strip()
        label = _customer_label(cur, phone_number_id, customer_phone, profile_name)
        if reason == "handoff":
            _one_reminder_per_chat(cur, tenant_id, "whatsapp", _digits(customer_phone))
        cur.execute("""
            INSERT INTO chat_alerts (tenant_id, channel, chat_key, phone_number_id, reason,
                                     customer_label, preview, recipients)
            VALUES (%s, 'whatsapp', %s, %s, %s, %s, %s, %s) RETURNING id
        """, (tenant_id, _digits(customer_phone), phone_number_id, reason, _enc(label),
              _enc((text or "")[:500]), psycopg2.extras.Json(recips)))
        _aid = (cur.fetchone() or {}).get("id")
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"⚠️ [STAFF ALERT] tenant={tenant_id} error: {e}")
        return False
    finally:
        cur.close(); conn.close()
    when = datetime.now(_WAT).strftime("%-d %b, %H:%M WAT")
    await _deliver(recips, account=account, label=label, preview=text, when=when, reminder=False,
                   tenant_id=tenant_id, url=push_notify.chat_url("whatsapp", _digits(customer_phone)),
                   tag=_alert_tag(f"chat-{tenant_id}-{_digits(customer_phone)}", reason, _aid), reason=reason)
    print(f"✅ [STAFF ALERT] tenant={tenant_id} chat={_digits(customer_phone)} → {len(recips)} recipient(s) ({reason})")
    return alerted


async def alert_messenger_needs_reply(tenant_id: int, chat_key: str, text: str,
                                      reason: str = "new_chat") -> bool:
    """A Messenger chat needs a person (7 Dec 2026): the team answers this
    Page, or the AI Agent handed the chat over. Same people, channels and
    once-per-chat window as WhatsApp; recipients = active members with alerts
    on and ticked for this Page (else the owner). chat_key = 'fb:<page>:<psid>'."""
    conn = get_db_connection()
    if not conn:
        return False
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    label = "Facebook contact ····" + chat_key.rsplit(":", 1)[-1][-4:]
    try:
        _ensure_schema(cur)
        if reason != "handoff":        # every hand-over alerts (17 Dec 2026)
            cur.execute("""SELECT 1 FROM chat_alerts
                            WHERE tenant_id=%s AND channel='messenger' AND chat_key=%s
                              AND first_alert_at > NOW() - %s AND reason = %s LIMIT 1""",
                        (tenant_id, chat_key, NEW_CHAT_WINDOW, reason))
            if cur.fetchone():
                conn.commit()
                return False
        # 10 Dec 2026 (board 19): only people ticked for THIS Page (team_member_fb_pages).
        _page = chat_key.split(":")[1] if chat_key.count(":") >= 2 else ""
        cur.execute("""SELECT tm.id, tm.name, tm.email, tm.alert_phone, tm.alert_reminder
                         FROM team_members tm
                        WHERE tm.tenant_id = %s AND tm.is_active AND tm.alert_enabled
                          AND EXISTS (SELECT 1 FROM team_member_fb_pages fp
                                       WHERE fp.team_member_id = tm.id AND fp.page_id = %s)
                        ORDER BY tm.id""", (tenant_id, _page))
        recips = [dict(r, kind="member") for r in cur.fetchall() or []]
        recips = _only_who_may_see(cur, tenant_id, recips, [], [], chat_key)
        if not recips:
            recips = _owner_fallback(cur, tenant_id)
        recips = _with_owner_devices(cur, tenant_id, recips)
        if not recips:
            conn.commit()
            return False
        cur.execute("SELECT name FROM tenants WHERE id=%s", (tenant_id,))
        account = ((cur.fetchone() or {}).get("name") or "Your business").strip()
        if reason == "handoff":
            _one_reminder_per_chat(cur, tenant_id, "messenger", chat_key)
        cur.execute("""
            INSERT INTO chat_alerts (tenant_id, channel, chat_key, phone_number_id, reason,
                                     customer_label, preview, recipients)
            VALUES (%s, 'messenger', %s, NULL, %s, %s, %s, %s) RETURNING id
        """, (tenant_id, chat_key, reason, _enc(label), _enc((text or "")[:500]),
              psycopg2.extras.Json(recips)))
        _aid = (cur.fetchone() or {}).get("id")
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"⚠️ [STAFF ALERT] messenger tenant={tenant_id} error: {e}")
        return False
    finally:
        cur.close(); conn.close()
    when = datetime.now(_WAT).strftime("%-d %b, %H:%M WAT")
    await _deliver(recips, account=account, label=label, preview=text, when=when, reminder=False,
                   channel="Messenger", tenant_id=tenant_id,
                   url=push_notify.chat_url("messenger", chat_key),
                   tag=_alert_tag(f"chat-{tenant_id}-{chat_key}", reason, _aid), reason=reason)
    print(f"✅ [STAFF ALERT] tenant={tenant_id} messenger chat → {len(recips)} recipient(s) ({reason})")
    return True


def _claimer(cur, tenant_id: int, channel: str, chat_key: str):
    """Who took over / claimed this chat: ('member', id) or ('owner', None),
    or None. Website chats: the take-over row first, then a claim."""
    keys = []
    if channel == "web":
        try:
            cur.execute("SELECT taken_by_key FROM web_chat_takeover WHERE tenant_id=%s AND session_id=%s",
                        (tenant_id, chat_key[:64]))
            r = cur.fetchone()
            if r and r.get("taken_by_key"):
                keys.append(r["taken_by_key"])
        except Exception:
            cur.connection.rollback()
        cur.execute("SELECT assigned_to_key FROM wa_conversation_assignments WHERE tenant_id=%s AND customer_phone=%s",
                    (tenant_id, "web:" + chat_key))
    elif channel == "messenger":
        cur.execute("SELECT assigned_to_key FROM wa_conversation_assignments WHERE tenant_id=%s AND customer_phone=%s",
                    (tenant_id, chat_key))
    else:
        cur.execute("""SELECT assigned_to_key FROM wa_conversation_assignments
                        WHERE tenant_id=%s AND customer_phone NOT LIKE 'web:%%' AND customer_phone NOT LIKE 'fb:%%'
                          AND regexp_replace(customer_phone, '\\D', '', 'g') = %s""",
                    (tenant_id, _digits(chat_key)))
    r = cur.fetchone()
    if r and r.get("assigned_to_key"):
        keys.append(r["assigned_to_key"])
    for k in keys:
        if k.startswith("team:"):
            try:
                mid = int(k[5:])
            except ValueError:
                continue
            cur.execute("SELECT 1 FROM team_members WHERE id=%s AND tenant_id=%s AND is_active", (mid, tenant_id))
            if cur.fetchone():
                return ("member", mid)
        elif k.startswith("owner:"):
            return ("owner", None)
    return None


async def alert_customer_replied(tenant_id: int, channel: str, chat_key: str,
                                 label: str, preview: str) -> int:
    """26 Nov 2026 (board 9): after someone takes over / claims a chat, every
    new message from that customer alerts that person only, on their phone
    (PhiXtra app). Alerts from one chat share a tag, so they stack instead of
    filling the lock screen. No email: one per message would be too many.
    channel: 'whatsapp' (chat_key = phone), 'web' (session id), 'messenger'
    (chat_key = 'fb:<page>:<psid>'). Never raises."""
    conn = get_db_connection()
    if not conn:
        return 0
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        who = _claimer(cur, int(tenant_id), channel, chat_key)
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"⚠️ [STAFF ALERT] claimer lookup tenant={tenant_id}: {e}")
        who = None
    finally:
        cur.close(); conn.close()
    if not who:
        return 0
    name = (label or "").strip() or "Your customer"
    p80 = (preview or "").strip()[:80]
    if channel == "web":
        url, tag = push_notify.chat_url("web", chat_key), f"chat-{tenant_id}-{chat_key}"
    elif channel == "messenger":
        url, tag = push_notify.chat_url("messenger", chat_key), f"chat-{tenant_id}-{chat_key}"
    else:
        url, tag = push_notify.chat_url("whatsapp", _digits(chat_key)), f"chat-{tenant_id}-{_digits(chat_key)}"
    try:
        return await push_notify.push_to(int(tenant_id), [who[1]] if who[0] == "member" else [],
                                         who[0] == "owner", title=f"{name} replied",
                                         body=f'"{p80}"' if p80 else "Sent you a message.",
                                         url=url, tag=tag)
    except Exception as e:
        print(f"⚠️ [STAFF ALERT] customer replied tenant={tenant_id}: {e}")
        return 0


async def run_alert_reminders() -> int:
    """Every minute: one reminder for chats alerted 10+ minutes ago that no
    staff member has replied to. A staff reply is any non-AI, non-campaign
    outbound message logged after the alert."""
    conn = get_db_connection()
    if not conn:
        return 0
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    due = []
    try:
        _ensure_schema(cur)
        cur.execute("""
            SELECT a.id, a.tenant_id, a.chat_key, a.customer_label, a.preview, a.recipients,
                   a.first_alert_at, t.name AS account,
                   a.channel,
                   CASE WHEN a.channel = 'web' THEN
                   EXISTS (SELECT 1 FROM web_chat_replies w
                            WHERE w.tenant_id = a.tenant_id AND w.session_id = a.chat_key
                              AND w.created_at > a.first_alert_at)
                   WHEN a.channel = 'messenger' THEN
                   EXISTS (SELECT 1 FROM fb_message_log f
                            WHERE f.tenant_id = a.tenant_id
                              AND 'fb:' || f.page_id || ':' || f.psid = a.chat_key
                              AND f.direction = 'outbound'
                              AND COALESCE(f.sent_by_label, '') <> 'AI Agent'
                              AND f.created_at > a.first_alert_at)
                   ELSE
                   EXISTS (SELECT 1 FROM wa_message_log m
                            WHERE m.tenant_id = a.tenant_id
                              AND regexp_replace(m.customer_phone, '\\D', '', 'g') = a.chat_key
                              AND m.direction = 'outbound'
                              AND COALESCE(m.is_historical, FALSE) = FALSE
                              AND COALESCE(m.message_type, '') NOT IN ('ai_reply', 'campaign')
                              AND m.created_at > a.first_alert_at) END AS replied
              FROM chat_alerts a JOIN tenants t ON t.id = a.tenant_id
             WHERE a.reminder_sent_at IS NULL AND a.replied_at IS NULL
               AND a.first_alert_at <= NOW() - %s
               AND a.first_alert_at > NOW() - %s
        """, (REMINDER_AFTER, NEW_CHAT_WINDOW))
        for a in cur.fetchall() or []:
            if a["replied"]:
                cur.execute("UPDATE chat_alerts SET replied_at=NOW() WHERE id=%s", (a["id"],))
            else:
                cur.execute("UPDATE chat_alerts SET reminder_sent_at=NOW() WHERE id=%s", (a["id"],))
                # Re-check who may see it now — a claim since the first alert
                # makes the chat the claimer's (2026-10-08).
                if a["channel"] == "web":
                    _wn, _we = _web_identity(cur, a["tenant_id"], a["chat_key"])
                    _ck = "web:" + a["chat_key"]
                elif a["channel"] == "messenger":
                    _wn, _we, _ck = [], [], a["chat_key"]
                else:
                    _wn, _we, _ck = [a["chat_key"]], [], a["chat_key"]
                a["recipients"] = _only_who_may_see(cur, a["tenant_id"], list(a["recipients"] or []), _wn, _we, _ck)
                due.append(a)
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"⚠️ [STAFF ALERT] reminder sweep error: {e}")
        return 0
    finally:
        cur.close(); conn.close()
    for a in due:
        await _deliver(a["recipients"] or [], account=(a["account"] or "Your business"),
                       label=_dec(a["customer_label"]) or f"+{a['chat_key']}", preview=_dec(a["preview"]) or "",
                       when="", reminder=True,
                       channel={"web": "Website chat", "messenger": "Messenger"}.get(a["channel"], "WhatsApp"),
                       tenant_id=a["tenant_id"],
                       url=push_notify.chat_url(a["channel"] if a["channel"] in ("web", "messenger") else "whatsapp",
                                                a["chat_key"]),
                       tag=f"chat-{a['tenant_id']}-{a['chat_key']}")
    if due:
        print(f"✅ [STAFF ALERT] {len(due)} reminder(s) sent")
    return len(due)


# ── Website chats (2026-10-06) ───────────────────────────────────────────────
# The AI backend queues a row in web_chat_alert_queue for every website chat
# message that needs a person (AI off, or the AI handed over). Checked every
# few seconds; one alert per chat per NEW_CHAT_WINDOW, same as WhatsApp.

def _web_recipients(cur, tenant_id: int) -> list:
    """Active team members with alerts on who can open Web Chat (the Web
    Chat tick on the Team page)."""
    cur.execute("""
        SELECT tm.id, tm.name, tm.email, tm.alert_phone, tm.alert_reminder
          FROM team_members tm
         WHERE tm.tenant_id = %s AND tm.is_active AND tm.alert_enabled
           AND COALESCE(tm.webchat_access, FALSE)
         ORDER BY tm.id
    """, (tenant_id,))
    return [dict(r, kind="member") for r in cur.fetchall() or []]


async def process_web_chat_alerts() -> int:
    conn = get_db_connection()
    if not conn:
        return 0
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    todo, replied = [], []
    try:
        cur.execute("""
            UPDATE web_chat_alert_queue SET processed_at = NOW()
             WHERE id IN (SELECT id FROM web_chat_alert_queue WHERE processed_at IS NULL
                           ORDER BY id LIMIT 100 FOR UPDATE SKIP LOCKED)
            RETURNING id, tenant_id, session_id, label, preview, reason, allow_owner, created_at
        """)
        seen = set()
        for q in sorted(cur.fetchall() or [], key=lambda r: r["id"]):
            q["label"], q["preview"] = _dec(q["label"]), _dec(q["preview"])
            _ho = q.get("reason") == "handoff"     # every hand-over alerts (17 Dec 2026)
            k = (q["tenant_id"], q["session_id"])
            if not _ho:
                if k in seen:
                    continue
                seen.add(k)
                cur.execute("""SELECT 1 FROM chat_alerts WHERE tenant_id=%s AND channel='web' AND chat_key=%s
                                 AND first_alert_at > NOW() - %s LIMIT 1""",
                            (q["tenant_id"], q["session_id"], NEW_CHAT_WINDOW))
                if cur.fetchone():
                    replied.append(q)
                    continue
            _wn, _we = _web_identity(cur, q["tenant_id"], q["session_id"])
            recips = _only_who_may_see(cur, q["tenant_id"], _web_recipients(cur, q["tenant_id"]),
                                       _wn, _we, "web:" + q["session_id"])
            if not recips and q["allow_owner"]:
                recips = _owner_fallback(cur, q["tenant_id"])
            recips = _with_owner_devices(cur, q["tenant_id"], recips)
            if not recips:
                continue
            cur.execute("SELECT name FROM tenants WHERE id=%s", (q["tenant_id"],))
            account = ((cur.fetchone() or {}).get("name") or "Your business").strip()
            if _ho:
                _one_reminder_per_chat(cur, q["tenant_id"], "web", q["session_id"])
            cur.execute("""
                INSERT INTO chat_alerts (tenant_id, channel, chat_key, reason, customer_label, preview, recipients)
                VALUES (%s, 'web', %s, %s, %s, %s, %s) RETURNING id
            """, (q["tenant_id"], q["session_id"], q["reason"], _enc(q["label"]), _enc(q["preview"]),
                  psycopg2.extras.Json(recips)))
            q["alert_id"] = (cur.fetchone() or {}).get("id")
            todo.append((recips, account, q))
        cur.execute("DELETE FROM web_chat_alert_queue WHERE processed_at < NOW() - INTERVAL '7 days'")
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"⚠️ [STAFF ALERT] web queue error: {e}")
        return 0
    finally:
        cur.close(); conn.close()
    for q in replied:
        await alert_customer_replied(q["tenant_id"], "web", q["session_id"],
                                     q["label"] or "Website visitor", q["preview"] or "")
    for recips, account, q in todo:
        when = q["created_at"].astimezone(_WAT).strftime("%-d %b, %H:%M WAT")
        await _deliver(recips, account=account, label=q["label"] or "Website visitor",
                       preview=q["preview"] or "", when=when, reminder=False, channel="Website chat",
                       tenant_id=q["tenant_id"], url=push_notify.chat_url("web", q["session_id"]),
                       tag=_alert_tag(f"chat-{q['tenant_id']}-{q['session_id']}", q.get("reason"), q.get("alert_id")),
                       reason=q.get("reason") or "new_chat")
        print(f"✅ [STAFF ALERT] tenant={q['tenant_id']} web chat={q['session_id']} → {len(recips)} recipient(s) ({q['reason']})")
    return len(todo)


def web_reply_email(cur, tenant_id: int, session_id: str, text: str, staff_label: str):
    """(to, subject, html, text, reply_to) for a staff reply that has to go
    by email because the visitor left the page — or None without an email.
    Same wording as the portal's _send_webchat_reply."""
    cur.execute("""
        SELECT (ARRAY_AGG(visitor_email ORDER BY id DESC) FILTER (WHERE COALESCE(visitor_email,'') <> ''))[1] AS email,
               (ARRAY_AGG(visitor_name  ORDER BY id DESC) FILTER (WHERE COALESCE(visitor_name,'')  <> ''))[1] AS name
          FROM handoff_requests WHERE tenant_id=%s AND session_id=%s
    """, (tenant_id, session_id))
    v = cur.fetchone() or {}
    v = {"email": _dec(v.get("email")), "name": _dec(v.get("name"))}
    if not v.get("email"):
        return None
    cur.execute("""SELECT t.name, t.domain, COALESCE(c.handoff_notify_email, c.email) AS owner_email
                     FROM tenants t LEFT JOIN customers c ON c.tenant_id = t.id AND c.is_active
                    WHERE t.id=%s ORDER BY c.id LIMIT 1""", (tenant_id,))
    t = cur.fetchone() or {}
    business = (t.get("name") or "us").strip()
    first = (v.get("name") or "").strip().split(" ")[0]
    who = (staff_label or "").strip().split(" ")[0]
    who = "" if (not who or "@" in who) else who
    site = (t.get("domain") or "").strip()
    greet = f"Hi {first}," if first else "Hi,"
    lead = f"{who} from {business} replied to your message:" if who else f"{business} replied to your message:"
    again = f"You can reply to this email, or chat with us again at {site}." if site else "You can reply to this email."
    html_body = (f'<div style="font-family:Arial,sans-serif;max-width:560px;color:#111E2D;font-size:15px;line-height:1.55">'
                 f'<p>{_html.escape(greet)}</p><p>{_html.escape(lead)}</p>'
                 f'<p style="border-left:3px solid #0B1D40;padding-left:12px;white-space:pre-wrap">{_html.escape(text)}</p>'
                 f'<p>{_html.escape(again)}</p></div>')
    text_body = f"{greet}\n\n{lead}\n\n{text}\n\n{again}"
    return v["email"], f"Reply from {business}", html_body, text_body, t.get("owner_email")


def _send_visitor_email(to_email, subject, html_body, text_body, reply_to) -> bool:
    host = os.getenv("SMTP_HOST", "").strip()
    port = int(os.getenv("SMTP_PORT", "587"))
    user = os.getenv("SMTP_USER", "").strip()
    password = os.getenv("SMTP_PASSWORD", "").strip()
    sender = os.getenv("SMTP_FROM", user or "no-reply@phixtra.com").strip()
    if not host or not to_email:
        return False
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, to_email, subject
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")
    try:
        with smtplib.SMTP(host, port, timeout=15) as s:
            s.starttls()
            if user and password:
                s.login(user, password)
            s.send_message(msg)
        return True
    except Exception as e:
        print(f"⚠️ [WEB CHAT] reply email to {to_email} failed: {e}")
        return False


async def email_unseen_web_replies() -> int:
    """A staff reply sent while the visitor was on the page but never shown
    in their chat box (they left in the meantime) goes by email after 2
    minutes, once."""
    conn = get_db_connection()
    if not conn:
        return 0
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    sent = 0
    try:
        cur.execute("""
            SELECT id, tenant_id, session_id, content, sent_by_label FROM web_chat_replies
             WHERE delivered_at IS NULL AND emailed_at IS NULL
               AND created_at < NOW() - INTERVAL '2 minutes' AND created_at > NOW() - INTERVAL '1 day'
             ORDER BY id LIMIT 50
        """)
        for r in cur.fetchall() or []:
            mail = web_reply_email(cur, r["tenant_id"], r["session_id"], _dec(r["content"]), r["sent_by_label"])
            if not mail:
                continue
            if await asyncio.to_thread(_send_visitor_email, *mail):
                cur.execute("UPDATE web_chat_replies SET emailed_at = NOW() WHERE id=%s", (r["id"],))
                conn.commit()
                sent += 1
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"⚠️ [WEB CHAT] unseen reply sweep error: {e}")
    finally:
        cur.close(); conn.close()
    return sent


def is_staff_alert_reply(phone_number_id: str, customer_phone: str) -> bool:
    """True when a team member replies to an alert on the alert-sender number.
    Those messages must not reach the AI or raise alerts of their own."""
    if not phone_number_id or phone_number_id != _sender_id():
        return False
    tail = _digits(customer_phone)[-10:]
    if not tail:
        return False
    conn = get_db_connection()
    if not conn:
        return False
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT 1 FROM team_members
             WHERE is_active AND alert_enabled AND alert_phone IS NOT NULL
               AND RIGHT(regexp_replace(alert_phone, '\\D', '', 'g'), 10) = %s
             LIMIT 1
        """, (tail,))
        return cur.fetchone() is not None
    except Exception:
        return False
    finally:
        cur.close(); conn.close()
