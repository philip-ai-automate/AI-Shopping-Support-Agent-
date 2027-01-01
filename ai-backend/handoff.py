"""
handoff.py  —  Human handoff detection for the PhiXtra AI chat endpoint.

The model reports needs_handoff as a structured JSON field (see llm.py's
structured_handoff mode) rather than a hidden text tag — models don't
reliably include a literal string in free-text output even when they intend
to escalate, which silently drops the alert. Given needs_handoff=True, this
module:
  1. Extracts a WhatsApp/phone number if one was shared in the conversation
  2. Logs a row to the handoff_requests table
  3. Sends an immediate email alert to the store owner

All operations are best-effort — failures are logged but never crash /chat.
"""

import os
import re
import smtplib
import psycopg2.extras
from email.message import EmailMessage
from data_crypto import enc as _enc, dec as _dec   # visitor details encrypted at rest (10 Nov 2026)
from db import get_db_connection

# Regex to extract phone / WhatsApp numbers from text.
# Matches international and local formats:  +44 7911 123456  /  07911123456  /  +1-800-555-0100
_PHONE_PATTERN = re.compile(
    r"(?<!\d)"                    # not preceded by a digit
    r"(\+?\d[\d\s\-\(\)\.]{7,18}\d)"  # the number itself
    r"(?!\d)",                    # not followed by a digit
    re.ASCII,
)

_PORTAL_BASE_URL = os.getenv("PORTAL_BASE_URL", "https://portal.phixtra.com").rstrip("/")
BRAND = "#030C18"


# ── Phone extraction ──────────────────────────────────────────────────────────

def _extract_phone(text: str) -> str:
    """Return the first phone-like number found in text, or empty string."""
    if not text:
        return ""
    m = _PHONE_PATTERN.search(text)
    if m:
        # Normalise: strip spaces and dashes for storage
        raw = m.group(1).strip()
        return raw
    return ""


# ── Email sending (same SMTP config as portal_utils.py) ──────────────────────



# ── DB helpers ────────────────────────────────────────────────────────────────

def _log_handoff_db(
    tenant_id: int,
    session_id: str,
    whatsapp_number: str,
    visitor_message: str,
) -> int | None:
    """Insert a row into handoff_requests. Returns new row id or None on error."""
    try:
        conn = get_db_connection()
        if not conn:
            return None
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO handoff_requests
                (tenant_id, session_id, whatsapp_number, visitor_message, status)
            VALUES (%s, %s, %s, %s, 'pending')
            RETURNING id
            """,
            (
                tenant_id,
                session_id,
                _enc(whatsapp_number or None),          # visitor details encrypted at rest (10 Nov 2026)
                _enc((visitor_message or "")[:1000]),
            ),
        )
        conn.commit()
        row = cur.fetchone()
        new_id = int(row[0]) if row else None
        cur.close()
        conn.close()
        return new_id
    except Exception as e:
        print(f"⚠️ [HANDOFF] DB log failed: {e}")
        return None


def _get_tenant_contact_email(tenant_id: int) -> str:
    """Look up the store owner's email so we know where to send the alert.

    Prefers:
      1. A custom handoff_notify_email if the column exists and is filled in.
      2. The account email of the earliest active customer for this tenant.

    The email_verified gate has been intentionally removed — store owners who
    have not clicked their verification link would otherwise never receive
    handoff alerts at all.
    """
    try:
        conn = get_db_connection()
        if not conn:
            print(f"⚠️ [HANDOFF] DB connection failed — cannot fetch tenant email for tenant_id={tenant_id}")
            return ""
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

        # First try: dedicated handoff notification email column (may not exist yet)
        try:
            cur.execute(
                """
                SELECT handoff_notify_email, email FROM customers
                WHERE tenant_id = %s AND is_active = TRUE
                ORDER BY email_verified DESC, id ASC LIMIT 1
                """,
                (tenant_id,),
            )
            row = cur.fetchone()
            if row:
                result = row.get("handoff_notify_email") or row.get("email") or ""
                cur.close()
                conn.close()
                if result:
                    print(f"✅ [HANDOFF] Sending alert to: {result}")
                else:
                    print(f"⚠️ [HANDOFF] Customer row found but email is empty for tenant_id={tenant_id}")
                return result
        except Exception:
            # handoff_notify_email column doesn't exist yet — fall back to basic query
            try:
                cur.execute(
                    """
                    SELECT email FROM customers
                    WHERE tenant_id = %s AND is_active = TRUE
                    ORDER BY email_verified DESC, id ASC LIMIT 1
                    """,
                    (tenant_id,),
                )
                row = cur.fetchone()
                cur.close()
                conn.close()
                result = (row or {}).get("email") or ""
                if result:
                    print(f"✅ [HANDOFF] Sending alert to: {result}")
                else:
                    print(f"⚠️ [HANDOFF] No active customer found for tenant_id={tenant_id}")
                return result
            except Exception as inner_e:
                print(f"⚠️ [HANDOFF] Fallback email query failed: {inner_e}")
                return ""

        return ""
    except Exception as e:
        print(f"⚠️ [HANDOFF] Could not fetch tenant email: {e}")
        return ""


def _get_chat_summary(tenant_id: int, session_id: str) -> str:
    """Fetch any stored AI summary for this session (from chat_summaries table)."""
    try:
        conn = get_db_connection()
        if not conn:
            return ""
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(
            "SELECT summary_text FROM chat_summaries WHERE session_id=%s AND tenant_id=%s",
            (session_id, tenant_id),
        )
        row = cur.fetchone()
        cur.close()
        conn.close()
        return _dec((row or {}).get("summary_text")) or ""
    except Exception:
        return ""


# ── Main public function called from main.py ──────────────────────────────────

# With the reply check on, guardrail.strip_clashing puts "follow RULES FOR EVERY REPLY below" here.
HOW_PLAIN = ("When you set needs_handoff to true, ALSO warmly tell the customer in your reply text, in the customer's own "
             "language, that a team member will be in touch soon.")


def build_handoff_instruction(tenant_id: int) -> str:
    """
    Reads the active handoff rules for this tenant from the DB and returns
    a ready-to-append system prompt instruction block.

    The four always-on rules (handover_standard.py, 31 Dec 2026) come first, so
    there is always a block, also when a business has no rules of its own on.

    This function never raises.
    """
    import handover_standard as _HS
    rows = []
    try:
        conn = get_db_connection()
        if not conn:
            raise RuntimeError("no database connection")
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""
            SELECT trigger_text, trigger_type
            FROM handoff_rules
            WHERE tenant_id = %s AND is_active = TRUE
            ORDER BY sort_order ASC, id ASC
        """, (tenant_id,))
        rows = cur.fetchall() or []
        cur.close()
        conn.close()
    except Exception as e:
        print(f"⚠️ [HANDOFF] build_handoff_instruction DB error: {e}")

    rows = [r for r in rows if not _HS.is_standard(r["trigger_text"])]
    visitor_rules = _HS.rules("visitor_initiated") + [r["trigger_text"] for r in rows if r["trigger_type"] == "visitor_initiated"]
    ai_rules      = _HS.rules("ai_initiated") + [r["trigger_text"] for r in rows if r["trigger_type"] == "ai_initiated"]

    lines = [
        "",
        "",
        "[HANDOFF RULES — READ CAREFULLY]",
        "Your response includes a separate needs_handoff field (true/false). Set it to true when this customer",
        "needs a human team member. Evaluate this on EVERY reply, not just when asked directly.",
        HOW_PLAIN,
        "",
        "ALWAYS set needs_handoff to true when the customer:",
        "- asks for a person or a call",
        "- makes a complaint",
        "- accepts a quotation, sends a purchase order, or asks for a better price or a change to a quotation already sent",
        "- asks about an invoice or a refund, or asks about a payment or bank details and the answer is not in the business's information",
        "- asks about an existing order",
        "- asks for a discount, a price match, a special price or their account price",
        "",
        "Also set needs_handoff to true when ANY of the following occur:",
    ]

    if visitor_rules:
        lines.append("")
        lines.append("CUSTOMER SAYS OR ASKS:")
        for rule in visitor_rules:
            lines.append(f"- {rule}")

    if ai_rules:
        lines.append("")
        lines.append("YOU DECIDE (even if the customer has not asked for a human):")
        for rule in ai_rules:
            lines.append(f"- {rule}")

    lines += [
        "",
        "IMPORTANT RULES:",
        "- For CUSTOMER SAYS OR ASKS rules: fire when the customer clearly says something matching the rule.",
        "- For YOU DECIDE rules: these are the business's explicit instructions. Fire them even if you feel you could",
        "  handle the situation yourself. Do NOT skip them just because you can write a polite reply.",
        "- Do NOT trigger a handoff for routine product questions, for collecting the details of a quotation, or for an",
        "  item that has no price in a quotation request.",
        "- A 'could not answer' trigger means you have NO real answer to give at all. If you were able to substantively",
        "  answer the question and are only missing one small detail, that is NOT a failure to answer: say so plainly in",
        "  your reply and continue the conversation normally.",
    ]

    return "\n".join(lines)


def detect_and_process_handoff(
    answer: str,
    needs_handoff: bool,
    user_message: str,
    tenant_id: int,
    session_id: str,
    store_domain: str = "",
) -> tuple:
    """
    Given the model's structured needs_handoff decision (see llm.py's
    structured_handoff mode), logs a handoff request when needed.

    If needs_handoff:
      - Extracts a phone number if one was already mentioned in the conversation
      - Logs to handoff_requests table

    NO email is sent here. The single alert email is sent later by
    update_handoff_contact() — once the visitor either submits their
    contact details or clicks Skip on the in-widget form. This guarantees
    staff receive exactly ONE email, containing everything available.

    Returns (answer_str, handoff_triggered_bool).
    This function never raises.
    """
    if not needs_handoff:
        print(f"ℹ️ [HANDOFF] needs_handoff=False for session={session_id} — no handoff triggered (this is normal for non-handoff messages)")
        return answer, False

    print(f"🙋 [HANDOFF] Triggered for tenant_id={tenant_id} session={session_id}")

    # 1. Try to extract a phone number already mentioned in the conversation
    whatsapp_number = _extract_phone(user_message) or _extract_phone(answer)

    # Channels › Email (6 Dec 2026): the Inbox already shows the email as
    # "Needs your reply"; no website-chat hand-over row. Messenger ('fb-',
    # 7 Dec 2026): the gateway records the hand-over and alerts the team.
    # The business testing its own AI Agent (28 Dec 2026): nothing is recorded, no one is alerted.
    if str(session_id).startswith(("em-", "fb-")) or re.match(r"playground-ab\d+-(wa|wb|ms|em)-", str(session_id)):
        return answer, True

    # 2. Log to DB — email will be sent when the contact form is submitted or skipped
    _log_handoff_db(
        tenant_id=tenant_id,
        session_id=session_id,
        whatsapp_number=whatsapp_number,
        visitor_message=(user_message or "")[:500],
    )

    print(f"✅ [HANDOFF] Logged to DB for session={session_id} — waiting for contact form")
    return answer, True


# ── Contact capture ─────────────────────────────────────────────────────────
# Called when the visitor submits the in-widget contact form after a handoff.

# ── One Address Book Phase 2 (2026-09-28): web chat visitor → contact ─────────

def _contact_phone(raw: str, country: str = None) -> str:
    """Same contact phone format as the portal's _normalise_contact_phone:
    digits, country code first, no '+'. '+…'/'00…' keep their own code; a
    local '0…' gets the business's country code; no country set → kept as
    typed (never guessed)."""
    import phonenumbers as _pn
    s = (raw or "").strip()
    digits = re.sub(r"[^\d]", "", s)
    if not digits:
        return ""
    if s.startswith("+"):
        return digits
    if digits.startswith("00"):
        return digits[2:]
    country = (country or "").upper()
    if country not in _pn.SUPPORTED_REGIONS:
        return digits
    if digits.startswith("0"):
        try:
            return _pn.format_number(_pn.parse(digits, country), _pn.PhoneNumberFormat.E164)[1:]
        except Exception:
            return digits
    try:
        if _pn.is_valid_number(_pn.parse("+" + digits, None)):
            return digits
    except Exception:
        pass
    try:
        n = _pn.parse(digits, country)
        if _pn.is_valid_number(n):
            return _pn.format_number(n, _pn.PhoneNumberFormat.E164)[1:]
    except Exception:
        pass
    return digits


def save_web_visitor_contact(tenant_id: int, name: str, phone: str, email: str) -> None:
    """A website chat visitor who left a number or email becomes a contact.
    The number goes in the Phone number box (the form asks for "Mobile /
    WhatsApp number", so it isn't proven to be on WhatsApp; staff can move
    it). Finds the same person by that number in either box, or by email
    (any capitals); fills only EMPTY details, never overwrites, and never
    puts a number on a contact when another contact already has it. Nobody
    matched → new contact, source 'web'. Best-effort: never raises."""
    try:
        conn = get_db_connection()
        if not conn:
            return
        cur = conn.cursor()
        cur.execute("SELECT business_country FROM customers WHERE tenant_id=%s "
                    "AND business_country IS NOT NULL ORDER BY id LIMIT 1", (tenant_id,))
        row = cur.fetchone()
        num = _contact_phone(phone, row[0] if row else None)
        if not (8 <= len(num) <= 15):
            num = ""
        email = (email or "").strip()[:200]
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            email = ""
        name = (name or "").strip()[:200]
        if not (num or email):
            cur.close(); conn.close()
            return
        found = None
        if num:
            cur.execute("SELECT id FROM wa_contacts WHERE tenant_id=%s AND (phone=%s OR whatsapp_number=%s) "
                        "ORDER BY (lower(email)=lower(%s)) DESC NULLS LAST, id LIMIT 1", (tenant_id, num, num, email or ""))
            found = cur.fetchone()
        if not found and email:
            cur.execute("SELECT id FROM wa_contacts WHERE tenant_id=%s AND lower(email)=lower(%s) "
                        "ORDER BY id LIMIT 1", (tenant_id, email))
            found = cur.fetchone()
        if found:
            cid = found[0]
            cur.execute("SELECT phone, whatsapp_number, email, display_name FROM wa_contacts WHERE id=%s", (cid,))
            c_phone, c_wa, c_email, c_name = cur.fetchone()
            sets, vals = [], []
            if num and not c_phone and num != c_wa:
                cur.execute("SELECT 1 FROM wa_contacts WHERE tenant_id=%s AND id<>%s AND (phone=%s OR whatsapp_number=%s)",
                            (tenant_id, cid, num, num))
                if not cur.fetchone():
                    sets.append("phone=%s"); vals.append(num)
            if email and not c_email:
                sets.append("email=%s"); vals.append(email)
            if name and not c_name:
                sets.append("display_name=%s"); vals.append(name)
            if sets:
                cur.execute(f"UPDATE wa_contacts SET {', '.join(sets)}, updated_at=NOW() WHERE id=%s", vals + [cid])
        else:
            cur.execute("INSERT INTO wa_contacts (tenant_id, phone, email, display_name, source) "
                        "VALUES (%s, %s, %s, %s, 'web')", (tenant_id, num or None, email or None, name or None))
        conn.commit()
        cur.close(); conn.close()
    except Exception as e:
        print(f"⚠️ [HANDOFF] save_web_visitor_contact tenant={tenant_id}: {e}")


def update_handoff_contact(
    tenant_id: int,
    session_id: str,
    visitor_name: str,
    visitor_phone: str,
    visitor_email: str,
    store_domain: str = "",
    send_alert: bool = True,
) -> bool:
    """
    Called when the visitor submits OR skips the in-widget contact form.
    send_alert=False (website chat answered by the team, 2026-10-06): the
    staff chat alerts already cover it, so no hand-over email here.

    1. Updates the handoff_requests row with whatever contact details were provided
       (all fields may be empty if the visitor clicked Skip — that is fine).
    2. Sends the ONE alert email to the store owner, containing:
       - The visitor's original message (from the DB)
       - Their name, mobile and email (if provided)
       - A WhatsApp button (if a phone number is available)
       - A link to the full conversation

    This is the only place an email is sent — detect_and_process_handoff
    deliberately does NOT send one, so staff always receive exactly one email.

    Returns True if the DB update succeeded. Never raises.
    """
    # ── 1. Fetch the existing handoff row so we have the original visitor message
    #       and any phone number already extracted from the conversation
    original_message  = ""
    existing_phone    = ""
    try:
        conn = get_db_connection()
        if conn:
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute(
                """
                SELECT visitor_message, whatsapp_number
                FROM handoff_requests
                WHERE session_id = %s AND tenant_id = %s AND status = 'pending'
                ORDER BY id DESC LIMIT 1
                """,
                (session_id, tenant_id),
            )
            row = cur.fetchone() or {}
            original_message = (_dec(row.get("visitor_message")) or "")[:300]
            existing_phone   = _dec(row.get("whatsapp_number")) or ""
            cur.close()
            conn.close()
    except Exception as e:
        print(f"⚠️ [HANDOFF] Could not fetch original handoff row: {e}")

    # Use the form phone if provided, otherwise keep whatever was already in the DB
    final_phone = (visitor_phone or "").strip() or existing_phone

    # ── 2. Update the DB row with the contact details from the form
    updated = False
    try:
        conn = get_db_connection()
        if not conn:
            print(f"⚠️ [HANDOFF] update_handoff_contact: no DB connection")
        else:
            cur = conn.cursor()
            try:
                cur.execute(
                    """
                    UPDATE handoff_requests
                    SET visitor_name    = COALESCE(NULLIF(%s,''), visitor_name),
                        visitor_email   = COALESCE(NULLIF(%s,''), visitor_email),
                        whatsapp_number = COALESCE(NULLIF(%s,''), whatsapp_number)
                    WHERE id = (
                        SELECT id FROM handoff_requests
                        WHERE session_id = %s AND tenant_id = %s AND status = 'pending'
                        ORDER BY id DESC LIMIT 1
                    )
                    """,
                    (
                        _enc((visitor_name  or "")[:200]),
                        _enc((visitor_email or "")[:254]),
                        _enc(final_phone),
                        session_id,
                        tenant_id,
                    ),
                )
            except Exception:
                # visitor_name / visitor_email columns not yet migrated — update phone only
                cur.execute(
                    """
                    UPDATE handoff_requests
                    SET whatsapp_number = COALESCE(NULLIF(%s,''), whatsapp_number)
                    WHERE id = (
                        SELECT id FROM handoff_requests
                        WHERE session_id = %s AND tenant_id = %s AND status = 'pending'
                        ORDER BY id DESC LIMIT 1
                    )
                    """,
                    (
                        _enc(final_phone),
                        session_id,
                        tenant_id,
                    ),
                )
            conn.commit()
            updated = cur.rowcount > 0
            cur.close()
            conn.close()
            print(f"✅ [HANDOFF] Contact details saved for session={session_id}")
    except Exception as e:
        print(f"⚠️ [HANDOFF] update_handoff_contact DB error: {e}")

    # Web chat visitor who left a number or email becomes a contact (2026-09-28)
    save_web_visitor_contact(tenant_id, visitor_name, final_phone, visitor_email)

    # ── 3. Send the ONE alert email with everything we know
    if not send_alert:
        return updated
    contact_email = _get_tenant_contact_email(tenant_id)
    if contact_email:
        original_message = _with_team_translation(tenant_id, original_message)
        chat_summary = _get_chat_summary(tenant_id, session_id)
        _send_handoff_email_full(
            to_email=contact_email,
            store_domain=store_domain or str(tenant_id),
            session_id=session_id,
            visitor_name=visitor_name,
            visitor_phone=final_phone,
            visitor_email=visitor_email,
            visitor_message=original_message,
            chat_summary=chat_summary[:400] if chat_summary else "",
        )
    else:
        print(f"⚠️ [HANDOFF] No contact email found for tenant_id={tenant_id} — email skipped")

    return updated


def _with_team_translation(tenant_id: int, message: str) -> str:
    """Chat Translation, AI Sales Agent for B2B (2026-10-29): the alert shows
    the buyer's words and, when they aren't in the team's language, the team's
    language too. Only for businesses whose plan has the "inbox.translate"
    tick (and PhiXtra's own account) with Chat Translation switched on.
    Kept in step with api-key-manager/chat_translate.py."""
    msg = (message or "").strip()
    if not msg:
        return message
    try:
        conn = get_db_connection(); cur = conn.cursor()
        try:
            pid = (os.getenv("PLATFORM_TENANT_ID") or "").strip()
            cur.execute("""SELECT 1 FROM tenants t JOIN plan_feature_grants g ON g.plan_id = t.plan_id
                            WHERE t.id = %s AND g.feature_key = 'inbox.translate' LIMIT 1""", (int(tenant_id),))
            ok = cur.fetchone() is not None or (pid.isdigit() and int(pid) == int(tenant_id))
            if not ok:
                return message
            cur.execute("SELECT enabled, team_lang FROM chat_translation_settings WHERE tenant_id=%s", (int(tenant_id),))
            row = cur.fetchone()
            if row and not row[0]:
                return message
            team = (row[1] if row else None) or "en"
        finally:
            cur.close(); conn.close()
        import json as _json
        from llm import _get_client
        resp = _get_client().chat.completions.create(**__import__("ai_models").cache_args("handoff_translate"),
            model=__import__("ai_models").model("handoff_translate", os.getenv("OPENAI_CHAT_MODEL", "gpt-5.6-luna")),
            messages=[{"role": "user", "content":
                       f"Detect the language of this customer message (ISO 639-1). If it is not '{team}', translate it "
                       f"into that language, keeping numbers, prices and names exactly. Reply as JSON "
                       f'{{"lang": "..", "translation": "..." or null}}.\n\nMessage:\n{msg[:1000]}'}],
            response_format={"type": "json_object"})
        __import__("ai_models").log_call("handoff_translate", resp)
        d = _json.loads(resp.choices[0].message.content or "{}")
        tr = (d.get("translation") or "").strip()
        if tr and (d.get("lang") or "").lower() != team and tr != msg:
            return f"{msg} — Translated: {tr}"
    except Exception as e:
        print(f"⚠️ [HANDOFF] team translation skipped: {e}")
    return message


def _send_handoff_email_full(
    to_email: str,
    store_domain: str,
    session_id: str,
    visitor_name: str,
    visitor_phone: str,
    visitor_email: str,
    visitor_message: str,
    chat_summary: str,
) -> bool:
    """
    Sends the single handoff alert email to the store owner.
    Contains the visitor's contact details (name, phone, email) and their message.
    """
    host       = os.getenv("SMTP_HOST",     "").strip()
    port       = int(os.getenv("SMTP_PORT", "587"))
    user       = os.getenv("SMTP_USER",     "").strip()
    password   = os.getenv("SMTP_PASSWORD", "").strip()
    from_email = os.getenv("SMTP_FROM",     user or "no-reply@phixtra.com").strip()
    use_tls    = os.getenv("SMTP_USE_TLS",  "1").strip() == "1"
    use_ssl    = os.getenv("SMTP_USE_SSL",  "0").strip() == "1"

    if not host or not from_email or not to_email:
        print("⚠️ [HANDOFF] SMTP not configured or no recipient — skipping email")
        return False

    archive_link = f"{_PORTAL_BASE_URL}/chat-archive?open={session_id}"

    # WhatsApp button
    wa_btn = ""
    wa_display = visitor_phone or "Not provided"
    if visitor_phone:
        digits = re.sub(r"[^\d+]", "", visitor_phone)
        wa_url = f"https://wa.me/{digits.lstrip('+')}"
        wa_btn = (
            f'<p style="margin:16px 0 0">'
            f'<a href="{wa_url}" style="background:#25D366;color:#fff;padding:10px 20px;'
            f'border-radius:10px;text-decoration:none;font-weight:700;display:inline-block">'
            f'💬 Open WhatsApp Chat</a></p>'
        )

    # Summary block
    summary_block = ""
    if chat_summary:
        summary_block = (
            f'<div style="background:#f3f4f6;border-radius:10px;padding:14px 16px;margin-top:14px">'
            f'<strong style="color:#555;font-size:12px;text-transform:uppercase;letter-spacing:.05em">'
            f'Conversation Summary</strong>'
            f'<p style="margin:8px 0 0;color:#374151;font-size:14px">{chat_summary}</p>'
            f'</div>'
        )

    html = f"""
    <div style="font-family:Arial,sans-serif;max-width:560px">
      <h2 style="color:{BRAND};margin:0 0 4px">🙋 Visitor Requesting Human Help</h2>
      <p style="color:#888;font-size:13px;margin:0 0 20px">{store_domain}</p>

      <table style="border-collapse:collapse;width:100%;margin-bottom:16px">
        <tr>
          <td style="padding:8px 12px;font-weight:700;background:#f3f4f6;border:1px solid #e5e7eb;width:140px;font-size:13px">Name</td>
          <td style="padding:8px 12px;border:1px solid #e5e7eb;font-size:14px;font-weight:700;color:{BRAND}">{visitor_name or "Not provided"}</td>
        </tr>
        <tr>
          <td style="padding:8px 12px;font-weight:700;background:#f3f4f6;border:1px solid #e5e7eb;font-size:13px">Mobile / WhatsApp</td>
          <td style="padding:8px 12px;border:1px solid #e5e7eb;font-size:14px;font-weight:700;color:{BRAND}">{wa_display}</td>
        </tr>
        <tr>
          <td style="padding:8px 12px;font-weight:700;background:#f3f4f6;border:1px solid #e5e7eb;font-size:13px">Email Address</td>
          <td style="padding:8px 12px;border:1px solid #e5e7eb;font-size:14px;font-weight:700;color:{BRAND}">{visitor_email or "Not provided"}</td>
        </tr>
        <tr>
          <td style="padding:8px 12px;font-weight:700;background:#f3f4f6;border:1px solid #e5e7eb;font-size:13px">Their Message</td>
          <td style="padding:8px 12px;border:1px solid #e5e7eb;font-size:14px">{visitor_message or "—"}</td>
        </tr>
      </table>

      {summary_block}
      {wa_btn}

      <p style="margin:18px 0 0">
        <a href="{archive_link}"
           style="background:{BRAND};color:#fff;padding:10px 20px;border-radius:10px;
                  text-decoration:none;font-weight:700;display:inline-block">
          📋 Read Full Conversation
        </a>
      </p>

      <p style="color:#aaa;font-size:12px;margin-top:22px">
        This alert was sent automatically by PhiXtra. Mark it as handled in your portal dashboard.
      </p>
    </div>"""

    text = (
        f"VISITOR REQUESTING HUMAN HELP — {store_domain}\n\n"
        f"Name:    {visitor_name   or 'Not provided'}\n"
        f"Mobile:  {wa_display}\n"
        f"Email:   {visitor_email  or 'Not provided'}\n"
        f"Message: {visitor_message or '—'}\n\n"
        f"Read the full conversation: {archive_link}\n"
    )
    if visitor_phone:
        digits = re.sub(r"[^\d+]", "", visitor_phone)
        text += f"Open WhatsApp: https://wa.me/{digits.lstrip('+')}\n"

    msg            = EmailMessage()
    msg["From"]    = from_email
    msg["To"]      = to_email
    msg["Subject"] = f"🙋 Visitor wants human help — {store_domain}"
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")

    try:
        if use_ssl:
            import ssl as _ssl
            ctx = _ssl.create_default_context()
            with smtplib.SMTP_SSL(host, port, timeout=20, context=ctx) as server:
                if user and password:
                    server.login(user, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=20) as server:
                if use_tls:
                    server.starttls()
                if user and password:
                    server.login(user, password)
                server.send_message(msg)
        print(f"✅ [HANDOFF] Alert email sent to {to_email}")
        return True
    except Exception as e:
        print(f"⚠️ [HANDOFF] Email send failed: {e}")
        return False


