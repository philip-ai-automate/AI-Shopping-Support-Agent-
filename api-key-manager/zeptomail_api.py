"""
Thin wrapper around ZeptoMail's transactional-email HTTP API. Used to send
bulk marketing campaigns (see "EMAIL CAMPAIGNS" section in portal_routes.py),
as opposed to portal_utils.py's send_email(), which is single-recipient/
blocking SMTP reserved for transactional mail (password resets, etc) — kept
on a separate Send Mail Token/Mail Agent so a marketing deliverability
problem never risks that transactional path.

Auth here is a static per-tenant "Send Mail Token" (Authorization:
Zoho-enczapikey <token>), NOT OAuth2 — ZeptoMail's domain/Mail Agent
management endpoints do require OAuth2 with separate scopes
(Zeptomail.Domains.CREATE etc), but that's not used here: domains and Mail
Agents are created manually in the ZeptoMail dashboard by an admin, and the
resulting Send Mail Token is entered per tenant via the admin panel
(portal_admin_routes.py) and stored encrypted in email_domains.

Region matches the existing transactional SMTP host (smtp.zeptomail.eu) —
ZeptoMail accounts are region-locked, so a .com token will not work against
the .eu API host or vice versa.
"""
import os
import requests

TIMEOUT = 20
API_URL = "https://api.zeptomail.eu/v1.1/email"


def send_email(send_mail_token: str, from_email: str, from_name: str,
                to_email: str, to_name: str, subject: str, html_body: str,
                reply_to: str = None, client_reference: str = None, inline_images: list = None):
    """Sends a single email via ZeptoMail's HTTP API. Returns (ok, error).
    reply_to: where the recipient's reply goes (e.g. the sending staff
    member's own mailbox), when it isn't the From address.
    client_reference: our own id for this email; ZeptoMail sends it back in
    its bounce webhook so the bounce finds the right campaign recipient."""
    payload = {
        "from": {"address": from_email, "name": from_name or ""},
        "to": [{"email_address": {"address": to_email, "name": to_name or ""}}],
        "subject": subject,
        "htmlbody": html_body,
    }
    if reply_to:
        payload["reply_to"] = [{"address": reply_to}]
    if client_reference:
        payload["client_reference"] = client_reference
    if inline_images:
        # [{"cid", "mime", "data": bytes}] shown inside the email (cid:...),
        # so no "download pictures" is needed (email signatures, 8 Dec 2026).
        import base64
        payload["inline_images"] = [{"mime_type": i["mime"], "content": base64.b64encode(i["data"]).decode(),
                                     "cid": i["cid"]} for i in inline_images]
    if os.getenv("PHIXTRA_ENV") == "staging":
        return _staging_trap(from_email, to_email, subject, html_body, reply_to, inline_images)
    try:
        r = requests.post(
            API_URL,
            json=payload,
            headers={
                "Authorization": f"Zoho-enczapikey {send_mail_token}",
                "Content-Type": "application/json",
            },
            timeout=TIMEOUT,
        )
    except requests.RequestException as e:
        return False, f"Could not reach ZeptoMail: {e}"

    if r.status_code in (200, 201):
        return True, None

    try:
        data = r.json()
        error = data.get("message") or data.get("error", {}).get("message") or r.text[:200]
    except ValueError:
        error = r.text[:200]
    return False, f"ZeptoMail returned {r.status_code}: {error}"


def _staging_trap(from_email, to_email, subject, html_body, reply_to, inline_images=None):
    """STAGING only (8 Nov 2026, item 11): never call ZeptoMail. Hand the email
    to the local mail trap (SMTP_HOST/PORT), which saves it and only passes on
    mail for staff on its allow list. Reports success so campaign flows can be tested."""
    import smtplib
    from email.message import EmailMessage
    m = EmailMessage()
    m["From"] = from_email; m["To"] = to_email; m["Subject"] = subject
    if reply_to:
        m["Reply-To"] = reply_to
    m.set_content("HTML email"); m.add_alternative(html_body or "", subtype="html")
    for i in inline_images or []:
        main, sub = (i["mime"].split("/", 1) + ["png"])[:2]
        m.get_payload()[1].add_related(i["data"], maintype=main, subtype=sub, cid=f"<{i['cid']}>")
    try:
        with smtplib.SMTP(os.getenv("SMTP_HOST", "127.0.0.1"), int(os.getenv("SMTP_PORT", "2525")), timeout=10) as s:
            s.send_message(m)
        return True, None
    except Exception as e:
        return False, f"Staging mail trap: {e}"
