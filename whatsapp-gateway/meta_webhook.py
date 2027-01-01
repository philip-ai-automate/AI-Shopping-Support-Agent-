import selling_currency as _sc
from currency import fmt_amount
import asyncio
from wa_format import to_whatsapp_text
import hashlib
import hmac
import json
import os
import re
import smtplib
from email.message import EmailMessage
from typing import Optional

import httpx
import psycopg2.extras
from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import PlainTextResponse

from tenant_router import get_tenant_by_phone_number_id
from wa_db import get_db_connection as _get_db
from message_normalizer import normalize, extract_statuses
from meta_sender import send_text, send_template, mark_as_read, send_typing
from response_formatter import dispatch_response
from interactive_handler import handle_addcart, handle_details, handle_list_select
from wa_db import log_message, is_handoff_active, is_campaign_recipient, create_handoff, cache_products, get_wa_shop_session, delete_wa_shop_session, get_viewed_products, get_active_template, update_campaign_recipient_status, get_session_products, mark_product_viewed, record_cross_channel_optout, get_latest_campaign_recipient_for_reply, record_campaign_reply_flag, queue_campaign_reply_for_review, create_pipeline_opportunity_from_reply, ensure_contact_from_inbound
from wa_onboarding import handle_onboarding_message
from wa_shopping import handle_shopping_message, WA_SHOPPING_OFF
from visual_match import evaluate_visual_match
from staff_alerts import alert_chat_needs_reply, is_staff_alert_reply

router = APIRouter()

_APP_SECRET             = os.getenv("META_APP_SECRET", "")
_VERIFY_TOKEN           = os.getenv("WEBHOOK_VERIFY_TOKEN", "")
_SETUP_PHONE_NUMBER_ID  = os.getenv("WA_SETUP_PHONE_NUMBER_ID", "")
_AI_BACKEND_URL = os.getenv("AI_BACKEND_URL", "http://127.0.0.1:8000").rstrip("/")


def _get_agent_system_prompt(agent_id: int) -> str | None:
    """Fetch the system_prompt for a specific tenant_agent row. Returns None on any error."""
    try:
        conn = _get_db()
        if not conn:
            return None
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT system_prompt FROM tenant_agents WHERE id = %s", (agent_id,))
        row = cur.fetchone()
        cur.close(); conn.close()
        return (row["system_prompt"] or "").strip() or None
    except Exception as e:
        print(f"⚠️ [META] _get_agent_system_prompt error agent_id={agent_id}: {e}")
        return None

_ORDER_KEYWORDS = frozenset({
    "i want to order", "place an order", "i'd like to order",
    "i'll take", "i will take", "i want to buy",
    "how do i order", "how to order", "can i order",
    "i want to purchase", "i'd like to buy",
})

_DISCOUNT_KEYWORDS = frozenset({
    "discount", "get a discount", "want a discount", "any discount",
    "give me a discount", "can i get a discount", "offer a discount",
    "better price", "lower price", "negotiate",
})

# Exact-match only (not substring) — "stop" as a bare word in normal shopping
# chat ("please stop, show me the red one instead") must NOT trigger this.
_OPT_OUT_KEYWORDS = frozenset({
    "stop", "unsubscribe", "cancel", "opt out", "optout",
    "stop messages", "remove me", "unsub",
    "stop promotions",   # Meta's built-in marketing opt-out button
})


def _wants_opt_out(text: str) -> bool:
    return (text or "").strip().lower() in _OPT_OUT_KEYWORDS


def _contact_phone(raw: str) -> str:
    """Contact phone format: digits only, country code first, no '+'.
    WhatsApp always sends the full international number (any country), so
    no local-number guessing is needed here."""
    return re.sub(r"[^\d]", "", raw or "")




def _fast_reply_on(tenant_id) -> bool:
    """Typing indicator + faster AI answers (2026-10-03), switched on per
    business by WA_FAST_REPLY_TENANTS in .env: "all", a list of tenant ids, or
    empty (off). Change it in .env, then restart the gateway."""
    raw = (os.getenv("WA_FAST_REPLY_TENANTS", "") or "").strip().lower()
    if not raw:
        return False
    if raw == "all":
        return True
    return str(tenant_id) in {x.strip() for x in raw.split(",") if x.strip()}

async def _no_answer(tenant_id: int, phone_number_id: str, access_token: str, customer_phone: str, text: str) -> None:
    """The AI Agent couldn't answer (23 Dec 2026): the customer gets the business's
    own hand-over message instead of "technical issue", and the team is alerted.
    The chat isn't handed over: the AI Agent answers the next message."""
    msg = ""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(f"{_AI_BACKEND_URL}/guardrail/hold-message",
                                  json={"tenant_id": int(tenant_id), "text": (text or "")[:2000]},
                                  headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")})
            r.raise_for_status()
            msg = (r.json().get("message") or "").strip()
    except Exception as e:
        print(f"⚠️ [META] hand-over message not read: {e}")
    if not msg:
        import reply_language
        msg = reply_language.text("team_will_reply", text or "")
    await send_text(phone_number_id, access_token, customer_phone, msg)
    log_message(tenant_id, phone_number_id, customer_phone, "outbound", msg)
    await notify_merchant_handoff(tenant_id, phone_number_id, access_token, customer_phone, text)


async def _no_ai_message(tenant_id: int, phone_number_id: str, access_token: str, customer_phone: str,
                         text: str, profile_name: str = "", plan_only: bool = False) -> None:
    """No AI replies on the plan, or they have run out (23 Dec 2026): the
    customer gets one message straight away (once, until the team has replied)
    and the team is alerted. plan_only: AI switched off; the message goes only
    when the plan itself has no AI replies."""
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(f"{_AI_BACKEND_URL}/guardrail/no-ai-message",
                                  json={"tenant_id": int(tenant_id), "channel": "whatsapp",
                                        "chat_key": f"{phone_number_id}:{customer_phone}",
                                        "text": (text or "")[:2000], "plan_only": plan_only},
                                  headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")})
            r.raise_for_status()
            msg = (r.json().get("message") or "").strip()
    except Exception as e:
        print(f"⚠️ [META] no-AI message not read: {e}")
        import reply_language
        msg = "" if plan_only else reply_language.text("team_will_reply", text or "")
    if msg:
        if await send_text(phone_number_id, access_token, customer_phone, msg) is False:
            import messenger_ai      # not delivered: the customer's next message gets it
            messenger_ai.no_ai_not_sent(tenant_id, "whatsapp", f"{phone_number_id}:{customer_phone}")
        else:
            log_message(tenant_id, phone_number_id, customer_phone, "outbound", msg)
    asyncio.create_task(alert_chat_needs_reply(tenant_id, phone_number_id, customer_phone, text,
                                               profile_name=profile_name, reason="new_chat"))


def _reply_wait() -> float:
    """How long to wait for the AI Agent's reply before telling the customer
    something went wrong (23 Dec 2026, slow replies): a safety net for a rare
    slow reply. WA_REPLY_WAIT_SECONDS in .env; 30 when not set, as before."""
    try:
        return max(10.0, float(os.getenv("WA_REPLY_WAIT_SECONDS") or 30))
    except ValueError:
        return 30.0


async def _handle_opt_out(tenant_id: int, customer_phone: str, phone_number_id: str, access_token: str) -> None:
    """Records the opt-out (upsert — the customer may not have an existing
    wa_contacts row yet), then extends it to Email and SMS too — a "STOP"
    on WhatsApp means stop everywhere, not just here — before confirming it
    back to the customer. Called instead of all normal AI/shopping/handoff
    processing for this message."""
    # One contact phone format (digits, country code first, no '+'), so the
    # STOP lands on the existing contact instead of creating a '+' duplicate.
    phone = _contact_phone(customer_phone)
    saved = False
    try:
        conn = _get_db()
        if conn:
            cur = conn.cursor()
            cur.execute(
                # STOP came from the contact's WhatsApp number (2026-09-28:
                # contacts keep Phone number and WhatsApp number separately).
                """INSERT INTO wa_contacts (tenant_id, whatsapp_number, opted_out, opted_out_at, source)
                       VALUES (%s, %s, TRUE, NOW(), 'whatsapp')
                   ON CONFLICT (tenant_id, whatsapp_number) DO UPDATE
                       SET opted_out=TRUE, opted_out_at=NOW()""",
                (tenant_id, phone),
            )
            conn.commit()
            saved = True
            cur.close(); conn.close()
    except Exception as e:
        print(f"⚠️ [META] opt-out DB write error tenant={tenant_id} phone={customer_phone}: {e}")

    record_cross_channel_optout(tenant_id, phone, reason='Replied "STOP" to a WhatsApp campaign')

    if not saved:      # never confirm what wasn't recorded
        return
    msg = ("You've been unsubscribed from marketing messages on WhatsApp, email and SMS, and won't "
           "receive further campaign texts. This won't affect your ability to message us directly.")
    try:
        if await send_text(phone_number_id, access_token, customer_phone, msg) is not False:
            log_message(tenant_id, phone_number_id, customer_phone, "outbound", msg)
    except Exception as e:
        print(f"⚠️ [META] opt-out confirmation send error: {e}")


async def _handle_campaign_reply_flag(tenant: dict, tenant_id: int, customer_phone: str, text: str) -> None:
    """Campaign Intelligence: classifies a reply from a past campaign
    recipient (Interested / Not interested / neutral) and always records that
    flag on the campaign report — this "flagging" step is never gated. Only
    the follow-on action for an Interested reply (creating a Sales Pipeline
    opportunity) is gated by the business's own campaign_reply_auto_actions
    switch: on (default) creates it immediately, off queues it for a staff
    member to approve/reject on the new Needs Review screen instead.
    Fire-and-forget from the webhook — never blocks or affects the AI reply
    the customer actually receives."""
    if not text or not text.strip():
        return
    recipient = get_latest_campaign_recipient_for_reply(tenant_id, customer_phone)
    if not recipient:
        return
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                f"{_AI_BACKEND_URL}/classify-campaign-reply",
                json={"api_key": tenant["phixtra_api_key"], "message": text},
            )
            resp.raise_for_status()
            result = resp.json()
        sentiment  = result.get("sentiment", "neutral")
        confidence = float(result.get("confidence", 0.0) or 0.0)
    except Exception as e:
        print(f"⚠️ [CAMPAIGN_INTEL] classify-campaign-reply failed, treating as neutral: {e}")
        sentiment, confidence = "neutral", 0.0

    new_status = record_campaign_reply_flag(
        recipient["id"], recipient["status"], sentiment, confidence, text,
    )
    print(f"   [CAMPAIGN_INTEL] recipient_id={recipient['id']} tenant={tenant_id} "
          f"phone={customer_phone} sentiment={sentiment} confidence={confidence} -> status={new_status}")

    if new_status != "interested":
        return

    if tenant.get("campaign_reply_auto_actions", True):
        create_pipeline_opportunity_from_reply(
            tenant_id, recipient["campaign_id"], recipient["id"], customer_phone, text,
        )
    else:
        queue_campaign_reply_for_review(
            tenant_id, recipient["campaign_id"], recipient["id"], customer_phone, text, confidence,
        )


def _send_handoff_email(
    to_email: str,
    biz_name: str,
    customer_phone: str,
    last_message: str,
) -> None:
    """Send a handoff alert email to the merchant. Fire-and-forget — never raises."""
    host     = os.getenv("SMTP_HOST", "").strip()
    port     = int(os.getenv("SMTP_PORT", "587"))
    user     = os.getenv("SMTP_USER", "").strip()
    password = os.getenv("SMTP_PASSWORD", "").strip()
    sender   = os.getenv("SMTP_FROM", user or "noreply@phixtra.com").strip()

    if not host or not to_email:
        print(f"⚠️ [HANDOFF EMAIL] SMTP not configured or no recipient — skipping")
        return

    portal_url   = os.getenv("PORTAL_BASE_URL", "https://portal.phixtra.com")
    digits_only  = re.sub(r'[^\d]', '', customer_phone)
    wa_url       = f"https://wa.me/{digits_only}"
    preview    = (last_message or "")[:200]

    html = f"""
    <div style="font-family:Arial,sans-serif;max-width:560px">
      <h2 style="color:#030C18;margin:0 0 4px">🙋 Customer Needs Your Attention</h2>
      <p style="color:#888;font-size:13px;margin:0 0 20px">{biz_name}</p>
      <table style="border-collapse:collapse;width:100%;margin-bottom:16px">
        <tr>
          <td style="padding:8px 12px;font-weight:700;background:#f3f4f6;border:1px solid #e5e7eb;width:140px;font-size:13px">WhatsApp</td>
          <td style="padding:8px 12px;border:1px solid #e5e7eb;font-size:14px;font-weight:700;color:#030C18">+{customer_phone}</td>
        </tr>
        <tr>
          <td style="padding:8px 12px;font-weight:700;background:#f3f4f6;border:1px solid #e5e7eb;font-size:13px">Last message</td>
          <td style="padding:8px 12px;border:1px solid #e5e7eb;font-size:14px">{preview}</td>
        </tr>
      </table>
      <p style="margin:0 0 10px">
        <a href="{wa_url}" style="background:#25D366;color:#fff;padding:10px 20px;border-radius:10px;text-decoration:none;font-weight:700;display:inline-block;margin-right:10px">💬 Open WhatsApp</a>
        <a href="{portal_url}/inbox" style="background:#030C18;color:#fff;padding:10px 20px;border-radius:10px;text-decoration:none;font-weight:700;display:inline-block">📋 View in Portal</a>
      </p>
      <p style="color:#aaa;font-size:12px;margin-top:22px">Sent automatically by PhiXtra. Mark as handled in your portal inbox.</p>
    </div>"""

    text = (
        f"Customer needs your attention — {biz_name}\n\n"
        f"WhatsApp: +{customer_phone}\n"
        f"Last message: {preview}\n\n"
        f"Reply on WhatsApp: {wa_url}\n"
        f"View in portal: {portal_url}/inbox\n"
    )

    msg = EmailMessage()
    msg["From"]    = sender
    msg["To"]      = to_email
    msg["Subject"] = f"🙋 Customer needs your attention — {biz_name}"
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")

    try:
        with smtplib.SMTP(host, port, timeout=15) as server:
            server.starttls()
            if user and password:
                server.login(user, password)
            server.send_message(msg)
        print(f"✅ [HANDOFF EMAIL] Alert sent to {to_email}")
    except Exception as e:
        print(f"⚠️ [HANDOFF EMAIL] Failed to send to {to_email}: {e}")


async def notify_merchant_handoff(
    tenant_id: int,
    phone_number_id: str,
    access_token: str,
    customer_phone: str,
    last_customer_message: str,
) -> None:
    """
    Send a real-time WhatsApp alert to the merchant's personal phone when
    a customer requests a human agent.
    Sends FROM the tenant's own WhatsApp Business number.
    Silently skips if no personal phone is configured.

    Since 2026-09-25 the team members' own Chat alerts (staff_alerts.py) go
    first; this older owner alert only runs when nobody on the team has
    alerts switched on, so existing accounts keep getting what they had.
    """
    try:
        if await alert_chat_needs_reply(tenant_id, phone_number_id, customer_phone,
                                        last_customer_message, reason="handoff",
                                        allow_owner_fallback=False):
            return
    except Exception as _se:
        print(f"⚠️ staff alert on handoff failed, using owner alert: {_se}")

    from wa_db import get_db_connection as _gdb
    from datetime import datetime as _dt

    conn = _gdb()
    if not conn:
        return
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT t.name AS biz_name, t.report_phone,
                   c.phone_number AS fallback_phone,
                   COALESCE(c.handoff_notify_email, c.email) AS alert_email
            FROM tenants t
            LEFT JOIN customers c ON c.tenant_id = t.id AND c.is_active = TRUE
            WHERE t.id = %s
            ORDER BY c.id ASC LIMIT 1
        """, (tenant_id,))
        row = cur.fetchone()
        if not row:
            return

        biz_name    = (row[0] or f"Business {tenant_id}").strip()
        to_phone    = ((row[1] or row[2] or "")).strip().lstrip("+")
        alert_email = (row[3] or "").strip()


        now_str = _dt.now().strftime("%-d %b %Y, %H:%M")
        preview = (last_customer_message or "")[:80]

        msg = (
            f"🙋 *New Handoff — {biz_name}*\n\n"
            f"A customer needs your attention:\n\n"
            f"👤 Customer: +{customer_phone}\n"
            f"💬 Last message: \"{preview}\"\n"
            f"🕐 Time: {now_str}\n\n"
            f"👉 Reply here: portal.phixtra.com/inbox"
        )

        # 8 Dec 2026 (user): PhiXtra sends no WhatsApp alerts. The owner hears
        # by email (below) and the PhiXtra app (alert_chat_needs_reply above
        # already sent the phone notification to the owner's devices).
        if False and to_phone:
            # Prefer the approved template — works even outside the 24h session
            # window (see phixtra_daily_report incident). Falls back to plain
            # text, which only delivers if the merchant messaged the business
            # number in the last 24h.
            tmpl = get_active_template(tenant_id, "handoff_alert")
            sent = False
            if tmpl:
                sent = await send_template(
                    phone_number_id, access_token, to_phone,
                    tmpl["template_name"], tmpl["language_code"],
                    [biz_name, customer_phone, preview, now_str],
                )
            if not sent:
                await send_text(phone_number_id, access_token, to_phone, msg)
            print(f"✅ [HANDOFF NOTIFY] WA sent to merchant {to_phone} for tenant={tenant_id} (via {'template' if sent else 'text'})")

        # Email fallback — always fires if an alert email is configured
        if alert_email:
            _send_handoff_email(alert_email, biz_name, customer_phone, last_customer_message)
        else:
            print(f"ℹ️ [HANDOFF EMAIL] No alert email for tenant={tenant_id} — skipping")

    except Exception as e:
        print(f"⚠️ notify_merchant_handoff error: {e}")
    finally:
        cur.close()
        conn.close()


# ── WhatsApp for WooCommerce merchants needs a Dual Agent plan (2026-09-24) ──
# The rule itself lives in wa_db.wa_locked_for_tenant (shared with the
# cart-recovery, order-update and payment-reminder senders).
from wa_db import wa_locked_for_tenant as _wa_locked_for_tenant


def _notify_merchant_wa_dual_lock(tenant_id: int, plan_id, phone_number_id: str,
                                  access_token: str) -> None:
    """One WhatsApp alert to the merchant per plan they're on while locked.
    tenants.features['_wa_dual_lock_notified_plan'] remembers the plan_id we
    last alerted for, so moving plans (e.g. Dual → Free again) alerts again."""
    import json as _json
    import threading
    from wa_db import get_db_connection as _gdb

    conn = _gdb()
    if not conn:
        return
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT t.features, c.phone_number
            FROM tenants t
            LEFT JOIN customers c ON c.tenant_id = t.id AND c.is_active = TRUE
            WHERE t.id = %s
            ORDER BY c.id ASC LIMIT 1
        """, (tenant_id,))
        row = cur.fetchone()
        if not row:
            return
        raw, merchant_phone = row
        try:
            feats = raw if isinstance(raw, dict) else (_json.loads(raw) if raw else {})
        except Exception:
            feats = {}
        if feats.get("_wa_dual_lock_notified_plan") == plan_id:
            return
        cur.execute("""
            UPDATE tenants
            SET features = (COALESCE(NULLIF(features, '')::jsonb, '{}'::jsonb)
                            || jsonb_build_object('_wa_dual_lock_notified_plan', %s::int))::text
            WHERE id = %s""", (plan_id, tenant_id))
        conn.commit()
        if not merchant_phone:
            return

        msg = (
            "⚠️ *PhiXtra Alert — WhatsApp paused*\n\n"
            "WhatsApp is part of the Dual Agent plan. Your current plan runs the "
            "AI Sales Agent on your website only, so your AI has stopped answering "
            "customers on WhatsApp.\n\n"
            "Upgrade to a Dual Agent plan and it starts answering again straight "
            "away. You don't need to reconnect your number.\n\n"
            "👉 portal.phixtra.com/billing/plans?view=dual"
        )
        to = merchant_phone.lstrip("+")

        def _send():
            import asyncio as _aio2
            from meta_sender import send_text as _st
            _aio2.run(_st(phone_number_id, access_token, to, msg))
        threading.Thread(target=_send, daemon=True).start()
    except Exception as e:
        print(f"⚠️ _notify_merchant_wa_dual_lock error: {e}")
    finally:
        cur.close()
        conn.close()


def _is_school_phone(phone_number_id: str) -> bool:
    """Return True if phone_number_id is registered in school_profiles."""
    from wa_db import get_db_connection as _gdb
    conn = _gdb()
    if not conn:
        return False
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT 1 FROM school_profiles WHERE wa_phone_number_id=%s AND is_active=TRUE LIMIT 1",
            (phone_number_id,)
        )
        return cur.fetchone() is not None
    except Exception:
        return False
    finally:
        cur.close()
        conn.close()




def _wants_order(text: str) -> bool:
    lower = text.lower()
    return any(kw in lower for kw in _ORDER_KEYWORDS)


def _wants_discount_start(text: str) -> bool:
    lower = text.lower().strip()
    return any(kw in lower for kw in _DISCOUNT_KEYWORDS)


def _verify_signature(body: bytes, sig_header: str, secret: str = "") -> bool:
    """
    Verify Meta HMAC-SHA256 signature from X-Hub-Signature-256 header.
    Uses the provided secret (tenant-level), falling back to the platform
    META_APP_SECRET env var. If neither is set, passes to allow initial setup.
    """
    effective_secret = secret or _APP_SECRET
    if not effective_secret:
        return True
    expected = hmac.new(effective_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(f"sha256={expected}", sig_header or "")


@router.get("/meta-webhook")
async def verify_webhook(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
):
    """
    One-time Meta webhook verification handshake.
    Called by Meta when you register the webhook URL in the App dashboard.
    """
    if hub_mode == "subscribe" and hub_verify_token == _VERIFY_TOKEN and hub_challenge:
        print("✅ [META] Webhook verified — challenge returned")
        return PlainTextResponse(hub_challenge)
    print(f"⚠️ [META] Verification failed: mode={hub_mode} token_match={hub_verify_token == _VERIFY_TOKEN}")
    return PlainTextResponse("Verification failed", status_code=403)


@router.post("/meta-webhook")
async def receive_webhook(
    request: Request,
    x_hub_signature_256: Optional[str] = Header(None),
):
    """
    Meta webhook receiver — handles all inbound WhatsApp events.
    Always returns HTTP 200; non-200 causes Meta to retry indefinitely.
    """
    body = await request.body()

    try:
        payload = json.loads(body)
    except Exception:
        return {"status": "ok"}

    # Facebook Messenger events use a completely different payload shape
    # ("object": "page", entry[].messaging[]) from WhatsApp's — dispatch
    # them to their own handler and stop here. Omnichannel Phase 2,
    # 2026-09-11 — see meta_messenger.py.
    if payload.get("object") == "page":
        from meta_messenger import handle_messenger_webhook
        await handle_messenger_webhook(payload, body, x_hub_signature_256 or "")
        return {"status": "ok"}

    # Meta account-health warnings (24 Nov 2026): banned/restricted, quality,
    # reviews, alerts. Kept for the portal's health check (meta_health_events.py);
    # until now they fell through to "ignored" below.
    from meta_health_events import is_health_payload, only_health, store_health_events
    if is_health_payload(payload):
        store_health_events(payload, body, x_hub_signature_256 or "")
        if only_health(payload):
            return {"status": "ok", "reason": "health"}

    # WhatsApp calls (2026-10-20): call events, call statuses and replies to
    # "Can we call you?" — see wa_calls.py. Handled before message statuses
    # because outgoing-call statuses use the same "statuses" list.
    from wa_calls import is_call_payload, first_phone_number_id, handle_call_webhook
    if is_call_payload(payload):
        _cpnid = first_phone_number_id(payload)
        # KeyLand (home.phixtra.com) numbers have their own calls (keyland_calls.py)
        from estate_webhook import get_estate_tenant_by_phone_number_id as _kl_tenant, _verify_estate_signature as _kl_sig
        _kl = _kl_tenant(_cpnid) if _cpnid else None
        if _kl:
            if not _kl_sig(body, x_hub_signature_256 or "", _kl.get("wa_app_secret") or ""):
                print("⚠️ [META] HMAC mismatch on KeyLand call webhook — ignoring")
                return {"status": "ok"}
            from keyland_calls import handle as _kl_calls
            await _kl_calls(payload, _kl)
            return {"status": "ok", "reason": "keyland_call"}
        _ctenant = get_tenant_by_phone_number_id(_cpnid) if _cpnid else None
        if not _verify_signature(body, x_hub_signature_256 or "", (_ctenant or {}).get("app_secret") or ""):
            print("⚠️ [META] HMAC mismatch on call webhook — ignoring")
            return {"status": "ok"}
        await handle_call_webhook(payload)
        return {"status": "ok", "reason": "call"}

    # Keep-your-number numbers (Business app + PhiXtra, 2026-11-09): copied
    # chats, copied contacts and replies sent from the phone app — see
    # coexist_sync.py. Normal customer messages still come as "messages".
    from coexist_sync import is_coexist_payload, first_phone_number_id as _cx_pnid, handle as _cx_handle
    if is_coexist_payload(payload):
        _xpnid = _cx_pnid(payload)
        _xtenant = get_tenant_by_phone_number_id(_xpnid) if _xpnid else None
        if not _xtenant:
            return {"status": "ok", "reason": "coexist_unknown_number"}
        if not _verify_signature(body, x_hub_signature_256 or "", _xtenant.get("app_secret") or ""):
            print("⚠️ [META] HMAC mismatch on coexist webhook — ignoring")
            return {"status": "ok"}
        _cx_handle(payload, _xtenant)
        return {"status": "ok", "reason": "coexist"}

    # Delivery-status callbacks (sent/delivered/read/failed) are a distinct
    # payload shape from inbound messages — handle and return early so they
    # never fall through to message-handling logic below.
    statuses = extract_statuses(payload)
    if statuses:
        status_pnid = statuses[0]["phone_number_id"]
        status_tenant = get_tenant_by_phone_number_id(status_pnid) if status_pnid else None
        status_secret = (status_tenant or {}).get("app_secret") or ""
        if not _verify_signature(body, x_hub_signature_256 or "", status_secret):
            print("⚠️ [META] HMAC mismatch on status webhook — ignoring")
            return {"status": "ok"}
        for s in statuses:
            if s.get("meta_message_id"):
                update_campaign_recipient_status(
                    s["meta_message_id"], s["status"],
                    s.get("error_code"), s.get("error_title"), s.get("error_message"),
                )
                _store_msg_status(s)
        return {"status": "ok", "reason": "status_update"}

    msg = normalize(payload)
    if msg is None:
        return {"status": "ok", "reason": "ignored"}

    phone_number_id   = msg["phone_number_id"]
    customer_phone    = msg["customer_phone"]
    session_id        = msg["session_id"]
    text              = msg["text"]
    meta_message_id   = msg["meta_message_id"]
    action_type       = msg["action_type"]
    action_product_id = msg["action_product_id"]

    # ── Route to onboarding handler if this is the setup number ──────────────
    if _SETUP_PHONE_NUMBER_ID and phone_number_id == _SETUP_PHONE_NUMBER_ID:
        if not _verify_signature(body, x_hub_signature_256 or ""):
            print("⚠️ [META] HMAC mismatch on setup number")
            return {"status": "ok"}
        # Dedup using tenant_id=0 (sentinel for pre-provisioning messages)
        logged = log_message(
            tenant_id=0,
            phone_number_id=phone_number_id,
            customer_phone=customer_phone,
            direction="inbound",
            content=text,
            message_type=msg["message_type"],
            meta_message_id=meta_message_id,
        )
        if not logged:
            return {"status": "ok", "reason": "duplicate"}
        print(f"📋 [ONBOARDING] {customer_phone}: ({len(text or '')} chars)")
        await handle_onboarding_message(msg)
        return {"status": "ok"}

    # ── Route to School Gateway (port 8002) if phone_number_id belongs to a school ──
    _school_check = _is_school_phone(phone_number_id)
    if _school_check:
        print(f"🏫 [META] Forwarding to school gateway — phone_number_id={phone_number_id}")
        try:
            async with httpx.AsyncClient(timeout=10.0) as _client:
                await _client.post("http://127.0.0.1:8002/webhook", json=payload)
        except Exception as _e:
            print(f"⚠️ [META] School gateway forward error: {_e}")
        return {"status": "ok"}

    # ── Route to Estate handler if phone_number_id belongs to an estate tenant ──
    from estate_webhook import (
        get_estate_tenant_by_phone_number_id as _get_estate_tenant,
        handle_estate_message as _handle_estate,
    )
    _estate_tenant = _get_estate_tenant(phone_number_id)
    if _estate_tenant:
        print(f"🏠 [META] Estate tenant={_estate_tenant['id']} — phone_number_id={phone_number_id}")
        await _handle_estate(msg, _estate_tenant, body, x_hub_signature_256 or "")
        return {"status": "ok"}

    tenant = get_tenant_by_phone_number_id(phone_number_id)
    if not tenant:
        print(f"⚠️ [META] No active tenant for phone_number_id={phone_number_id}")
        return {"status": "ok", "reason": "no_tenant"}

    # Verify HMAC signature using the tenant's app_secret (falls back to platform secret)
    if not _verify_signature(body, x_hub_signature_256 or "", tenant.get("app_secret") or ""):
        print("⚠️ [META] HMAC mismatch — possible spoofed request, ignoring")
        return {"status": "ok"}

    tenant_id    = int(tenant["tenant_id"])
    api_key      = tenant["phixtra_api_key"]
    access_token = tenant["access_token"]
    # Prices in replies to this message use this business's selling currency.
    _sc.set_current_tenant(tenant_id)

    # Dedup: INSERT IGNORE returns rowcount=0 if meta_message_id already seen
    logged = log_message(
        tenant_id=tenant_id,
        phone_number_id=phone_number_id,
        customer_phone=customer_phone,
        direction="inbound",
        content=text,
        message_type=msg["message_type"],
        meta_message_id=meta_message_id,
    )
    if not logged:
        print(f"   [META] Duplicate message_id={meta_message_id} — skipped")
        return {"status": "ok", "reason": "duplicate"}

    print(f"✅ [META] session={session_id} from={customer_phone} action={action_type or 'text'} ({len(text or '')} chars)")

    # ── Account Manager check-in buttons (2026-11-06): only for a customer
    # Kelvin is handling (am_wa_quiet). The tap is already logged above. ──
    if action_type == "am_button" and _am_quiet(tenant_id, customer_phone):
        try:
            import am_flow
            await am_flow.handle(tenant_id, phone_number_id, access_token, customer_phone,
                                 action_product_id or "", text)
        except Exception as e:
            print("⚠️ [AM] button handler:", e)
        return {"status": "ok", "reason": "account_manager_button"}

    # ── A team member answering a staff alert on the PhiXtra alert-sender
    # number: kept in the log, but never answered by the AI and never
    # alerted on (see staff_alerts.py). ───────────────────────────────────
    if is_staff_alert_reply(phone_number_id, customer_phone):
        print(f"   [META] staff alert reply from={customer_phone} — no AI, no alert")
        return {"status": "ok", "reason": "staff_alert_reply"}

    # One Address Book Phase 2 (2026-09-28): everyone who messages becomes a
    # contact (WhatsApp number + WhatsApp profile name). Before the STOP
    # check, so a STOP from a new number lands on this same contact.
    ensure_contact_from_inbound(tenant_id, customer_phone, msg.get("customer_name") or "")

    # Mark message as read (blue ticks) — fire-and-forget
    asyncio.create_task(mark_as_read(phone_number_id, access_token, meta_message_id))

    # ── STOP opt-out — takes priority over everything else, including an
    # active handoff. A compliance-relevant request shouldn't get stuck
    # behind unrelated conversation state. ──────────────────────────────────
    if _wants_opt_out(text):
        print(f"🛑 [META] opt-out from={customer_phone} tenant={tenant_id}")
        await _handle_opt_out(tenant_id, customer_phone, phone_number_id, access_token)
        return {"status": "ok", "reason": "opted_out"}

    # ── WooCommerce merchant without a Dual Agent plan — WhatsApp is locked.
    # The message is already logged above; the AI stays silent. The customer
    # gets the same polite fallback as the out-of-messages case and the
    # merchant one alert. Upgrading re-enables it at once, no reconnect. ──
    _wa_locked, _wa_plan_id = _wa_locked_for_tenant(tenant_id)
    if _wa_locked:
        print(f"🔒 [META] tenant={tenant_id} WooCommerce merchant without Dual Agent — AI skipped")
        await _no_ai_message(tenant_id, phone_number_id, access_token, customer_phone, text,
                             profile_name=msg.get("customer_name") or "")
        try:
            _notify_merchant_wa_dual_lock(tenant_id, _wa_plan_id, phone_number_id, access_token)
        except Exception as _le:
            print(f"⚠️ [META] dual-lock merchant notify error: {_le}")
        return {"status": "ok", "reason": "wa_needs_dual_plan"}

    # ── PhiXtra Connect / AI-off gate — a PhiXtra-admin-only switch per
    # business (tenants.ai_enabled). Off means this business's WhatsApp
    # number is staff-only: the message is already logged above so it shows
    # in the Inbox, but nothing past this point (AI, shopping journey,
    # handoff, Campaign Intelligence classification) may fire. Staff replies
    # go out via the portal's own inbox_reply() send path, which never
    # touches this file. Moved ABOVE Campaign Intelligence on 2026-09-09 —
    # the reply classifier below is itself an AI (LLM) call and billed as
    # AI usage, so a Connect business with AI off must never trigger it
    # either, not just the shopping/chat AI. This stays TRUE (unaffected)
    # for portal.phixtra.com Sales AI tenants, which default ai_enabled=True
    # at signup. ─────────────────────────────────────────────────────────
    if not tenant.get("ai_enabled", True):
        print(f"   [META] AI off for tenant={tenant_id} — staff-only, no AI reply")
        # Nobody else will answer this chat — alert the team straight away. On a
        # plan with no AI replies the customer also gets one message.
        await _no_ai_message(tenant_id, phone_number_id, access_token, customer_phone, text,
                             profile_name=msg.get("customer_name") or "", plan_only=True)
        return {"status": "ok", "reason": "ai_disabled"}

    # ── Campaign Intelligence — classify + flag a reply on the campaign
    # funnel (Replied/Interested/Not interested). Runs for every campaign
    # recipient's reply on an AI-enabled tenant, including one currently in
    # a human handoff (handoff only pauses the AI's own chat reply, not this
    # classification). Fire-and-forget so it never delays the customer's
    # actual reply or the staff Inbox. ───────────────────────────────────
    _is_campaign_reply = is_campaign_recipient(tenant_id, customer_phone)
    if _is_campaign_reply and msg.get("message_type") in ("text", "button"):
        asyncio.create_task(_handle_campaign_reply_flag(tenant, tenant_id, customer_phone, text))

    # ── Account Manager gate (2026-11-06): a signed-up customer that PhiXtra's
    # Account Manager is talking to from Admin › Inbox — the AI stays quiet,
    # the message is already logged above and shows in the admin Inbox. ────
    if _am_quiet(tenant_id, customer_phone):
        print(f"   [META] Account Manager chat {customer_phone} — AI skipped")
        return {"status": "ok", "reason": "account_manager"}

    # ── Handoff gate ──────────────────────────────────────────────────────────
    if is_handoff_active(session_id):
        # Allow HANDOFF_DISCOUNT sessions through so the customer can proceed or cancel
        _hs = get_wa_shop_session(session_id)
        if _hs and _hs.get("state") == "HANDOFF_DISCOUNT" and not WA_SHOPPING_OFF:
            print(f"   [META] HANDOFF_DISCOUNT session — routing to shopping handler")
            await handle_shopping_message(msg, tenant, _hs)
            return {"status": "ok", "reason": "shopping"}
        print(f"   [META] Handoff active for session={session_id} — AI skipped")
        # 26 Nov 2026: whoever took this chat over hears about each new message.
        try:
            from staff_alerts import alert_customer_replied
            asyncio.create_task(alert_customer_replied(
                tenant_id, "whatsapp", customer_phone,
                (msg.get("customer_name") or "").strip() or f"+{customer_phone}",
                text or "Sent a photo or file."))
        except Exception as _ae:
            print(f"⚠️ [META] customer replied alert: {_ae}")
        return {"status": "ok", "reason": "handoff_active"}

    # ── Automatic replies (2026-10-31): don't let the AI answer a customer's
    # "away" / auto-reply message, and stop two automatic systems answering
    # each other. The message is already logged above, so it's in the Inbox.
    if msg.get("message_type") == "text":
        try:
            import auto_reply_guard
            _guard = auto_reply_guard.check(int(tenant_id), customer_phone, text)
        except Exception as _ge:
            print(f"⚠️ auto_reply_guard failed: {_ge}")
            _guard = None
        if _guard == "auto_reply":
            print(f"   [META] Automatic reply from {customer_phone} — AI stays quiet")
            return {"status": "ok", "reason": "auto_reply"}
        if _guard == "loop":
            print(f"   [META] Reply loop with {customer_phone} — chat handed to the team")
            create_handoff(session_id, tenant_id, customer_phone)
            await notify_merchant_handoff(tenant_id, phone_number_id, access_token, customer_phone, text)
            return {"status": "ok", "reason": "reply_loop"}

    # ── Campaign reply gate — AI handles normally ─────────────────────────────
    # Campaign recipients are served by AI like any other customer.
    # Escalation is handled by the merchant's configured handoff rules (portal →
    # Handoff Settings), which the AI enforces via its system prompt. No separate
    # notification needed here.
    if not is_handoff_active(session_id) and _is_campaign_reply:
        print(f"   [META] Campaign recipient reply — AI handling session={session_id}")

    # ── Numbered product selection — replaces WhatsApp's old interactive list,
    # whose 24-character title limit made same-model variants indistinguishable.
    # The AI now sends a plain numbered list; the customer replies with a bare
    # number for full details, or "ORDER <number>" / "BUY <number>" to buy.
    # Resolves against the cached session products (same list_order the
    # numbered text was built from).
    # ── Product photos (2026-10-25): "MORE", "show me the back", "in red" —
    # answered from the photos the business labelled, without the AI.
    # Photo enquiries (13 Dec 2026): if the AI Agent asked "have you sent all
    # the photos?", the AI reads this reply (finished / more coming / other).
    if msg.get("message_type") == "text" and text and not is_handoff_active(session_id):
        try:
            import photo_intake_client as _pic
            _ans = await _pic.answer(tenant_id, "whatsapp", f"wa:{phone_number_id}:{customer_phone}", text)
            if _ans.get("awaiting"):
                print(f"   [PHOTO INTAKE] WhatsApp reply read: {_ans.get('outcome')} enquiry={_ans.get('enquiry_id')}")
                await _photo_reply_wa(_ans, tenant_id, api_key, phone_number_id, access_token, customer_phone,
                                      session_id, text)
                return {"status": "ok", "reason": "photo_enquiry_answer"}
        except Exception as _pa:
            print(f"⚠️ [PHOTO INTAKE] answer: {_pa}")
    if msg.get("message_type") == "text" and not is_handoff_active(session_id):
        try:
            import wa_photos
            if await wa_photos.handle(phone_number_id, access_token, customer_phone, session_id, tenant_id, text):
                log_message(tenant_id, phone_number_id, customer_phone, "outbound", "[Product photos sent]")
                return {"status": "ok", "reason": "product_photos"}
        except Exception as _wp_err:
            print(f"⚠️ [META] product photos: {_wp_err}")

    _order_num = None
    if msg.get("message_type") == "text":
        _bare_num = re.fullmatch(r"(\d{1,2})", text.strip())
        _order_num = re.fullmatch(r"(?:order|buy)\s+(\d{1,2})", text.strip(), re.IGNORECASE)

        if _bare_num:
            _session_products = get_session_products(session_id)
            _idx = int(_bare_num.group(1))
            if 1 <= _idx <= len(_session_products):
                _product_id = _session_products[_idx - 1]["product_id"]
                _handled = await handle_list_select(
                    phone_number_id, access_token, customer_phone, _product_id, session_id
                )
                if _handled:
                    log_message(tenant_id, phone_number_id, customer_phone, "outbound",
                                f"[Product detail sent for numbered selection {_idx}]")
                    return {"status": "ok", "reason": "numbered_detail"}
                # not resolvable — fall through to AI

        elif _order_num:
            _session_products = get_session_products(session_id)
            _idx = int(_order_num.group(1))
            if 1 <= _idx <= len(_session_products):
                mark_product_viewed(session_id, _session_products[_idx - 1]["product_id"])
                print(f"   [META] Numbered order selection idx={_idx} marked viewed for session={session_id}")
            else:
                _order_num = None  # out of range — don't force the shopping route
            # falls through — _order_num truthy routes this to the shopping handler below

    # ── Shopping journey routing ──────────────────────────────────────────────
    shop_session = get_wa_shop_session(session_id)
    # COMPLETE sessions are finished — delete so customer can start a fresh order
    if shop_session and shop_session.get("state") == "COMPLETE":
        delete_wa_shop_session(session_id)
        shop_session = None
    # PAYMENT_PENDING / PAYMENT_REVIEW: if the customer asks a new question (not CANCEL,
    # not a payment photo), let the AI answer it — shopping session stays open in the DB.
    _shopping_state = shop_session.get("state") if shop_session else None
    _override_to_ai = (
        _shopping_state in ("PAYMENT_PENDING", "PAYMENT_REVIEW", "AWAITING_FW_PAYMENT")
        and msg.get("message_type") == "text"
        and text.strip().lower() not in {"cancel", "stop", "exit", "quit", "cancel order", "abort"}
    )
    if not WA_SHOPPING_OFF and ((shop_session and not _override_to_ai) or _wants_order(text) or _wants_discount_start(text) or _order_num):
        state_label = shop_session["state"] if shop_session else "new"
        print(f"   [META] Shopping route session={session_id} state={state_label}")
        await handle_shopping_message(msg, tenant, shop_session)
        return {"status": "ok", "reason": "shopping"}

    # ── Interactive button actions that bypass the AI ─────────────────────────
    if action_type == "addcart" and action_product_id and not WA_SHOPPING_OFF:
        handled = await handle_addcart(
            phone_number_id, access_token, customer_phone, action_product_id, session_id
        )
        if handled:
            log_message(tenant_id, phone_number_id, customer_phone, "outbound",
                        f"[Checkout message sent for product {action_product_id}]")
            return {"status": "ok", "reason": "addcart_handled"}
        # Not in cache — fall through to AI

    if action_type == "details" and action_product_id:
        handled = await handle_details(
            phone_number_id, access_token, customer_phone, action_product_id, session_id
        )
        if handled:
            log_message(tenant_id, phone_number_id, customer_phone, "outbound",
                        f"[Product details sent for product {action_product_id}]")
            return {"status": "ok", "reason": "details_handled"}
        # Not in cache — fall through to AI

    if action_type == "list_select" and action_product_id:
        handled = await handle_list_select(
            phone_number_id, access_token, customer_phone, action_product_id, session_id
        )
        if handled:
            log_message(tenant_id, phone_number_id, customer_phone, "outbound",
                        f"[Product card sent for product {action_product_id}]")
            return {"status": "ok", "reason": "list_select_handled"}
        # Not in cache — fall through to AI

    # ── Visual Product Match (Pro plan, opt-in) ────────────────────────────────
    # "media_url" on an inbound image is actually the WhatsApp media ID
    # (Meta only ever gives a `link` on outbound messages the gateway sends).
    visual_match_ctx = ""
    media_caption = msg.get("media_caption", "")
    # Photo enquiries (Image to Quotation phase 2, 13 Dec 2026): when the new
    # intake is on, photos close together get ONE reply after a short wait.
    _skip_vm = False
    if msg.get("message_type") in ("image", "document") and msg.get("media_url"):     # files too (31 Dec 2026)
        try:
            _pi_state = await _photo_intake_wa(msg, tenant, tenant_id, api_key, phone_number_id,
                                               access_token, customer_phone, session_id)
        except Exception as _pi_err:
            print(f"⚠️ [PHOTO INTAKE] {_pi_err}")
            _pi_state = None
        if _pi_state == "handled":
            return {"status": "ok", "reason": "photo_enquiry"}
        if _pi_state == "failed":
            _skip_vm = True
            visual_match_ctx = ("[System note: The customer sent a file that could not be opened. Say so politely and ask them to "
                                "type the products and quantities they need, or to send it again.]"
                                if msg.get("message_type") == "document" else
                                "[System note: The customer sent a photo that could not be opened. "
                                "Ask them to send it again, or to tell you what the item is.]")
    if msg.get("message_type") == "image":
        print(f"   [META] inbound image message_type={msg.get('message_type')!r} media_url={msg.get('media_url')!r} caption_len={len(media_caption or '')}")
    if msg.get("message_type") == "image" and msg.get("media_url") and not _skip_vm:
        try:
            vm_result = await evaluate_visual_match(
                tenant_id, api_key, access_token, msg["media_url"], media_caption,
            )
        except Exception as _vm_err:
            print(f"⚠️ [META] visual match error: {_vm_err}")
            vm_result = {"branch": "skip"}

        if vm_result["branch"] == "confident":
            print(f"   [VISUAL_MATCH] confident match session={session_id} product={vm_result['product_title']!r} score={vm_result['score']} in_stock={vm_result['in_stock']}")
            if vm_result["in_stock"]:
                visual_match_ctx = (
                    f"[System note: The customer just sent a photo. Image analysis matched it to "
                    f"\"{vm_result['product_title']}\" in your catalog with high confidence, and it IS "
                    f"in stock. Confirm this is the item they mean and recommend it using the normal "
                    f"product tag format — per your existing rules, do NOT state price, stock status, or "
                    f"any other detail in your text reply, the automatic product card handles that "
                    f"accurately. Just write one short confirming sentence and the tag.]"
                )
            else:
                # search_documents_with_meta (which builds the product tag/card) only
                # returns in-stock items, so this exact product will never resolve to a
                # card via the tag — must be stated in plain text or the customer never
                # learns it's unavailable.
                visual_match_ctx = (
                    f"[System note: The customer's photo matched \"{vm_result['product_title']}\", but "
                    f"that exact item is out of stock. Tell them it's out of stock and suggest similar "
                    f"in-stock alternatives using your normal product tag.]"
                )
            text = f"{vm_result['product_title']} — is this available?" if not media_caption.strip() else text

        elif vm_result["branch"] == "suggested":
            print(f"   [VISUAL_MATCH] suggested match session={session_id} product={vm_result['product_title']!r} score={vm_result['score']}")
            visual_match_ctx = (
                f"[System note: The customer just sent a photo. Image analysis suggests it might be "
                f"\"{vm_result['product_title']}\" in your catalog, but it is not a certain match. "
                f"Ask the customer to confirm this is the item they mean (name it specifically in your "
                f"question) — do NOT use the product tag yet and do NOT state price or stock status "
                f"until they confirm, since you don't yet know for certain which item this is.]"
            )
            text = f"{vm_result['product_title']} — is this available?" if not media_caption.strip() else text

        elif vm_result["branch"] == "uncertain" and vm_result["action"] == "handoff":
            print(f"   [VISUAL_MATCH] uncertain match, handing off session={session_id}")
            import reply_language
            handoff_msg = reply_language.text("photo_check", media_caption)
            await send_text(phone_number_id, access_token, customer_phone, handoff_msg)
            log_message(tenant_id, phone_number_id, customer_phone, "outbound", handoff_msg)
            create_handoff(session_id, tenant_id, customer_phone)
            await notify_merchant_handoff(tenant_id, phone_number_id, access_token, customer_phone, text)
            return {"status": "ok", "reason": "visual_match_handoff"}

        elif vm_result["branch"] == "uncertain":
            visual_match_ctx = (
                "[System note: The customer just sent a photo but it could not be confidently "
                "matched to a specific item in your catalog. Ask them to tell you the product "
                "name, or briefly describe it (color/type), so you can help — do not guess "
                "which product it is.]"
            )

    # ── Inject viewed-product context so AI knows the customer journey ────────
    viewed = get_viewed_products(session_id)
    if viewed:
        if len(viewed) == 1:
            p = viewed[0]
            stock = "In Stock" if p.get("in_stock", True) else "Out of Stock"
            ctx = (
                f"[Background reference only — do not let this override the customer's current request: "
                f"The customer viewed {p['product_name']} ({stock}) earlier today. "
                f"If they are asking about something different now, respond to their current request. "
                + ("" if WA_SHOPPING_OFF else "If they want to order, tell them to reply ORDER.")
                + "]"
            )
        else:
            lines = []
            for i, p in enumerate(viewed, 1):
                stock = "In Stock" if p.get("in_stock", True) else "Out of Stock"
                lines.append(f"{p['product_name']} ({stock})")
            ctx = (
                f"[Background reference only — do not let this override the customer's current request: "
                f"The customer viewed these products earlier today: "
                + ", ".join(lines)
                + ". If they are now asking about a different product, respond to that. "
                + ("" if WA_SHOPPING_OFF else "If they want to order, tell them to reply ORDER.")
                + "]"
            )
        ai_message = f"{ctx}\n\n{text}"
    else:
        ai_message = text

    if visual_match_ctx:
        ai_message = f"{visual_match_ctx}\n\n{ai_message}"

    # When bypassing the shopping handler, tell the AI about the pending order so it
    # can answer the customer's question AND append a one-line payment reminder.
    if _override_to_ai and shop_session and not WA_SHOPPING_OFF:
        _cart = shop_session.get("cart") or {}
        if isinstance(_cart, str):
            try:
                _cart = json.loads(_cart)
            except Exception:
                _cart = {}
        _pname = _cart.get("product_name", "your order")
        _price = _cart.get("final_price") or _cart.get("unit_price") or 0
        _price_str = fmt_amount(_price)
        if _shopping_state == "PAYMENT_PENDING":
            _state_hint  = "awaiting payment proof photo"
            _reminder_ln = "reminding them to send their payment proof photo for this pending order"
        elif _shopping_state == "AWAITING_FW_PAYMENT":
            _state_hint  = "awaiting payment via the checkout link already sent"
            _reminder_ln = "reminding them to tap the payment link already sent above to complete this order"
        else:
            _state_hint  = "under store payment review"
            _reminder_ln = "reminding them their payment is being reviewed and they'll be notified once confirmed"
        _order_ctx = (
            f"[System note: This customer has an ACTIVE ORDER for {_pname} ({_price_str}) "
            f"that is currently {_state_hint}. "
            f"Respond to their question normally, then end with ONE brief sentence "
            f"{_reminder_ln}.]"
        )
        print(f"   [META] Pending-order system_addon set for state={_shopping_state}")

    # Send immediate ack so customer sees a response before AI finishes thinking
    _ack = (tenant.get("typing_ack_text") or "").strip()
    if _ack:
        await send_text(phone_number_id, access_token, customer_phone, _ack)

    # ── Call Phixtra AI backend ───────────────────────────────────────────────
    # 2026-10-03: show "typing…" while the AI writes, and ask for the faster
    # answer setting (WHATSAPP_REASONING_EFFORT in ai-backend). Businesses in
    # WA_FAST_REPLY_TENANTS ("all", or ids like "19,17"); empty = off.
    _fast = _fast_reply_on(tenant_id)
    if _fast:
        asyncio.create_task(send_typing(phone_number_id, access_token, meta_message_id))
    _chat_payload: dict = {"api_key": api_key, "message": ai_message, "session_id": session_id}
    if _fast:
        _chat_payload["channel"] = "whatsapp"
    if _override_to_ai and shop_session:
        _chat_payload["system_addon"] = _order_ctx
    # Per-number agent: fetch assigned agent's system prompt and override the tenant default
    # 11 Dec 2026: one AI Agent per business (Set up your AI Agent). A profile
    # chosen per WhatsApp number is no longer used; the business's own AI Agent answers.
    _agent_id = None
    if _agent_id:
        _agent_prompt = _get_agent_system_prompt(int(_agent_id))
        if _agent_prompt:
            _chat_payload["override_system_prompt"] = _agent_prompt
    try:
        async with httpx.AsyncClient(timeout=_reply_wait()) as client:
            resp = await client.post(
                f"{_AI_BACKEND_URL}/chat",
                json=_chat_payload,
                headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")},
            )
            resp.raise_for_status()
            result = resp.json()
    except Exception as e:
        print(f"⚠️ [META] /chat failed session={session_id}: {e}")
        await _no_answer(tenant_id, phone_number_id, access_token, customer_phone, text)
        return {"status": "ok", "reason": "chat_error"}

    # ── Quota exceeded — stop AI, tell the customer ──────────────────────────
    if result.get("quota_exceeded"):
        print(f"🚫 [META] quota_exceeded for tenant={tenant_id} — sending fallback")
        await _no_ai_message(tenant_id, phone_number_id, access_token, customer_phone, text,
                             profile_name=msg.get("customer_name") or "")

        # The owner's AI message alerts are chosen on Buy Credits (7 Dec 2026,
        # ai_alerts.py); the fixed WhatsApp "Quota Reached" message is removed.

        return {"status": "ok", "reason": "quota_exceeded"}
    # ─────────────────────────────────────────────────────────────────────────

    reply             = to_whatsapp_text((result.get("reply") or "").strip())
    handoff_triggered = bool(result.get("handoff_triggered"))
    products          = result.get("product_recommendations") or []

    # Cache product data so "Add to Cart" / "View Details" taps can resolve URLs
    if products:
        cache_products(session_id, products)

    # Send reply + interactive messages (list or buttons depending on product count).
    # First reply to a new customer: with the business's starter buttons (22 Nov 2026).
    _sent = False
    if reply and not products and not handoff_triggered:
        try:
            from wa_db import starter_buttons
            from meta_sender import send_reply_buttons
            _btns = starter_buttons(tenant_id, phone_number_id, customer_phone)
            if _btns:
                _sent = await send_reply_buttons(phone_number_id, access_token, customer_phone, reply, _btns)
        except Exception as _sb_err:
            print(f"⚠️ starter buttons: {_sb_err}")
    if not _sent:
        await dispatch_response(phone_number_id, access_token, customer_phone, reply, products, session_id)

    # Log the outbound reply for analytics
    log_label = f"[{len(products)} product(s) + reply]" if products else reply
    log_message(tenant_id, phone_number_id, customer_phone, "outbound", log_label)

    if handoff_triggered:
        print(f"🙋 [META] AI handoff triggered — escalating session={session_id}")
        create_handoff(session_id, tenant_id, customer_phone)
        await notify_merchant_handoff(tenant_id, phone_number_id, access_token, customer_phone, text)
    elif result.get("team_chased"):      # they ask again about what the team has: a reminder, no new hand-over (31 Dec 2026)
        await notify_merchant_handoff(tenant_id, phone_number_id, access_token, customer_phone, text)

    return {"status": "ok", "handoff_triggered": handoff_triggered}



# ── Admin › Inbox helpers (2026-11-06) ────────────────────────────────────────
_STATUS_RANK = {"sent": 1, "delivered": 2, "read": 3, "failed": 4}


def _store_msg_status(s: dict):
    """Keep the latest delivery status of every message (sent/delivered/read/failed),
    not only campaign ones, so the admin Inbox can show ticks."""
    try:
        from wa_db import get_db_connection as _gdc
        conn = _gdc(); cur = conn.cursor()
        try:
            st = (s.get("status") or "")[:20]
            cur.execute("""INSERT INTO wa_msg_status (meta_message_id, status, error) VALUES (%s,%s,%s)
                           ON CONFLICT (meta_message_id) DO UPDATE SET status=EXCLUDED.status, status_at=NOW(),
                               error=COALESCE(EXCLUDED.error, wa_msg_status.error)
                           WHERE (CASE wa_msg_status.status WHEN 'sent' THEN 1 WHEN 'delivered' THEN 2
                                  WHEN 'read' THEN 3 WHEN 'failed' THEN 4 ELSE 0 END) < %s""",
                        (s["meta_message_id"][:128], st, (s.get("error_title") or s.get("error_message") or None),
                         _STATUS_RANK.get(st, 0)))
            # when each step happened (2026-11-06): sent / delivered / read / failed times
            col = {"sent": "sent_at", "delivered": "delivered_at", "read": "read_at", "failed": "failed_at"}.get(st)
            if col:
                cur.execute(f"UPDATE wa_msg_status SET {col}=COALESCE({col}, NOW()) WHERE meta_message_id=%s",
                            (s["meta_message_id"][:128],))
                if st == "read":   # a read message was delivered too, even if that update never came
                    cur.execute("UPDATE wa_msg_status SET delivered_at=COALESCE(delivered_at, NOW()) WHERE meta_message_id=%s",
                                (s["meta_message_id"][:128],))
            conn.commit()
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print("⚠️ _store_msg_status:", e)


def _am_quiet(tenant_id, customer_phone) -> bool:
    try:
        from wa_db import get_db_connection as _gdc
        import re as _re
        conn = _gdc(); cur = conn.cursor()
        try:
            cur.execute("SELECT 1 FROM am_wa_quiet WHERE tenant_id=%s AND phone=%s",
                        (int(tenant_id), _re.sub(r"\D", "", customer_phone or "")))
            return cur.fetchone() is not None
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print("⚠️ _am_quiet:", e)
        return False


# ── Photo enquiries (Image to Quotation phase 2, 13 Dec 2026) ─────────────────
# Photos sent close together = one enquiry and ONE reply (photo_intake_client.py).
# Runs only when the new intake is on for the business; otherwise the old
# Visual Product Match below is untouched.

# Not a product that has such a word in its name ("receipt rolls", "heat transfer paper"), nor "payment terms".
_PAYMENT = re.compile(r"\b(?:paid|payment(?!\s+(?:terms?|terminals?))|proof of|deposit(?:ed)?|remittance|bank slip|transferred|"
                      r"(?:bank|wire|money) transfer|(?:receipt|transfer|proof)(?=\s*(?:$|[.,!:;#]|for\b|of\b|from\b|to\b|attached\b|"
                      r"below\b|here\b|done\b|made\b|sent\b|slip\b|receipt\b)))\b", re.I)
_MIME_EXT = {"application/pdf": ".pdf", "text/csv": ".csv", "application/vnd.ms-excel": ".xls", "application/msword": ".doc",
             "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
             "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
             "image/jpeg": ".jpg", "image/png": ".png"}


async def _photo_intake_wa(msg: dict, tenant: dict, tenant_id: int, api_key: str, phone_number_id: str,
                           access_token: str, customer_phone: str, session_id: str):
    """'handled' (kept; the first photo of a set gets the AI Agent's "have you
    sent all the photos?", later ones are added quietly), 'failed' (intake on
    but the photo couldn't be kept) or None (intake off / not a product ask)."""
    caption = msg.get("media_caption", "") or ""
    if _PAYMENT.search(caption):         # a payment slip or receipt isn't a request (31 Dec 2026: any other words are read)
        return None
    import photo_intake_client as pic
    st = await pic.intake_on(tenant_id)
    if not st.get("on"):
        return None
    from media_resolver import resolve_and_download_media
    is_file, name = msg.get("message_type") == "document", "photo.jpg"
    if is_file:
        name = msg.get("media_filename") or "file"
        if "." not in name:
            name += _MIME_EXT.get((msg.get("media_mime") or "").split(";")[0].strip().lower(), "")
        data = await resolve_and_download_media(msg["media_url"], access_token, 25 * 1024 * 1024)
    else:
        data = await resolve_and_download_media(msg["media_url"], access_token)
    if not data:
        return "failed"
    added = await pic.add(tenant_id, "whatsapp", f"wa:{phone_number_id}:{customer_phone}", name, data,
                          customer_ref=customer_phone, caption=caption)
    if not added.get("ok"):
        print(f"⚠️ [PHOTO INTAKE] WhatsApp photo not kept tenant={tenant_id}: {added.get('problem')}")
        return "failed"
    print(f"   [PHOTO INTAKE] WhatsApp photo kept enquiry={added['enquiry_id']} count={added['count']}"
          f" AI Agent: {added.get('action', '-')}")
    if added.get("ask"):
        _mid = msg.get("meta_message_id")
        if _mid:
            asyncio.create_task(send_typing(phone_number_id, access_token, _mid))
        await _photo_reply_wa(added, tenant_id, api_key, phone_number_id, access_token, customer_phone,
                              session_id, caption)
    return "handled"


async def _photo_reply_wa(info: dict, tenant_id: int, api_key: str, phone_number_id: str, access_token: str,
                          customer_phone: str, session_id: str, caption: str) -> None:
    """The AI Agent's reply about a set of photos: asking whether all are sent,
    or answering the customer's reply to that. `info["note"]` steers it."""
    if is_handoff_active(session_id):
        return          # someone took the chat over while the photos came in
    payload = {"api_key": api_key, "session_id": session_id, "system_addon": info.get("note") or "",
               "photo_cards": info.get("cards") or None, "photo_text_only": bool(info.get("text_only")),
               "photo_unmatched": info.get("unmatched") or None, "photo_confirmed": info.get("confirmed") or None,
               "message": (caption or "").strip() or "(The customer sent photos or a file, with no words.)"}
    if _fast_reply_on(tenant_id):
        payload["channel"] = "whatsapp"
    try:
        async with httpx.AsyncClient(timeout=_reply_wait()) as client:
            resp = await client.post(f"{_AI_BACKEND_URL}/chat", json=payload,
                                     headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")})
            resp.raise_for_status()
            result = resp.json()
    except Exception as e:
        print(f"⚠️ [PHOTO INTAKE] /chat failed session={session_id}: {e}")
        await _no_answer(tenant_id, phone_number_id, access_token, customer_phone, caption or "Sent photos or a file.")
        return
    if result.get("quota_exceeded"):
        await _no_ai_message(tenant_id, phone_number_id, access_token, customer_phone, caption or "Sent photos or a file.")
        return
    reply = to_whatsapp_text((result.get("reply") or "").strip())
    products = result.get("product_recommendations") or []
    if products:
        cache_products(session_id, products)
    await dispatch_response(phone_number_id, access_token, customer_phone, reply, products, session_id)
    log_message(tenant_id, phone_number_id, customer_phone, "outbound",
                f"[{len(products)} product(s) + reply]" if products else reply)
    if result.get("handoff_triggered"):
        create_handoff(session_id, tenant_id, customer_phone)
        await notify_merchant_handoff(tenant_id, phone_number_id, access_token, customer_phone,
                                      caption or "Sent photos or a file.")
    elif result.get("team_chased"):
        await notify_merchant_handoff(tenant_id, phone_number_id, access_token, customer_phone,
                                      caption or "Sent photos or a file.")
