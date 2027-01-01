"""
meta_messenger.py — Facebook Messenger webhook handling (omnichannel Phase
2, 2026-09-11).

Meta's Messenger payload has a different shape from WhatsApp's
("object": "page", entry[].messaging[] — vs entry[].changes[].value for
WhatsApp), so it gets its own small parser here rather than being squeezed
into message_normalizer.py, which is WhatsApp end to end. Dispatched from
meta_webhook.py's receive_webhook() when payload["object"] == "page".
"""
import asyncio
import hashlib
import hmac
import os

import psycopg2.extras
from wa_db import get_db_connection
from data_crypto import enc as _enc, dec as _dec   # message words encrypted at rest (10 Nov 2026)

_APP_SECRET = os.getenv("META_APP_SECRET", "") or os.getenv("FB_APP_SECRET", "")


def _verify_signature(body: bytes, sig_header: str) -> bool:
    """Same HMAC check as WhatsApp's — same app, same shared secret.
    Fails closed (16 Nov 2026): with no secret configured, every Messenger
    webhook is rejected rather than accepted unchecked."""
    if not _APP_SECRET:
        print("⚠️ [MESSENGER] no app secret set — rejecting webhook")
        return False
    expected = hmac.new(_APP_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(f"sha256={expected}", sig_header or "")


def _get_page(page_id: str):
    """The tenant that owns this connected Page, or None — a webhook for a
    Page we don't (or no longer) have connected is dropped quietly rather
    than treated as an error; Meta retries on non-200, and a stray/late
    delivery after a disconnect is an expected, harmless case."""
    conn = get_db_connection()
    if not conn:
        return None
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute(
            "SELECT tenant_id FROM fb_pages WHERE page_id=%s AND active=TRUE LIMIT 1",
            (page_id,),
        )
        return cur.fetchone()
    except Exception as e:
        print("⚠️ meta_messenger _get_page error:", e)
        return None
    finally:
        cur.close()
        conn.close()


def _log_message(tenant_id: int, page_id: str, psid: str, direction: str,
                  content: str, message_type: str = "text",
                  meta_message_id: str = None) -> bool:
    """Insert into fb_message_log. Same dedup shape as wa_db.log_message —
    ON CONFLICT against the partial unique index on meta_message_id."""
    conn = get_db_connection()
    if not conn:
        return False
    cur = conn.cursor()
    try:
        cur.execute(
            """
            INSERT INTO fb_message_log
              (tenant_id, page_id, psid, direction, content, message_type, meta_message_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (meta_message_id) WHERE meta_message_id IS NOT NULL DO NOTHING
            """,
            (tenant_id, page_id, psid, direction, _enc(content), message_type, meta_message_id),
        )
        conn.commit()
        return cur.rowcount > 0
    except Exception as e:
        print("⚠️ meta_messenger _log_message error:", e)
        return False
    finally:
        cur.close()
        conn.close()


async def handle_messenger_webhook(payload: dict, body: bytes, sig_header: str) -> None:
    """
    Parse and store inbound Messenger events. Best-effort throughout — the
    caller (meta_webhook.py) always returns HTTP 200 to Meta regardless of
    what happens in here, so problems are logged, never raised.
    """
    if not _verify_signature(body, sig_header):
        print("⚠️ [MESSENGER] HMAC mismatch — ignoring")
        return

    for entry in payload.get("entry", []) or []:
        page_id = entry.get("id", "")
        if not page_id:
            continue
        page = _get_page(page_id)
        if not page:
            continue
        tenant_id = page["tenant_id"]

        for event in entry.get("messaging", []) or []:
            # Delivery/read receipts carry no message content to store.
            if "delivery" in event or "read" in event:
                continue
            message = event.get("message")
            if not message:
                continue
            if message.get("is_echo"):
                # Our own outbound message, reflected back by Meta — already
                # logged when it was sent (see inbox_reply's Messenger
                # branch in portal_routes.py), so skip to avoid a duplicate.
                continue

            psid = (event.get("sender") or {}).get("id", "")
            if not psid:
                continue

            text = message.get("text", "")
            attachments = message.get("attachments") or []
            message_type = "text"
            if not text and attachments:
                # Media/sticker/location — Phase 2 stores a readable
                # placeholder rather than downloading and re-hosting the
                # attachment. That's the same media-handling work WhatsApp
                # already has for its own attachments; revisit here if
                # Messenger needs the same treatment.
                atype = attachments[0].get("type", "attachment")
                text = f"[{atype}]"
                if atype in ("image", "video", "audio"):
                    message_type = atype

            mid = message.get("mid") or None
            ok = _log_message(tenant_id, page_id, psid, "inbound", text, message_type, mid)
            if ok:
                print(f"📩 [MESSENGER] tenant={tenant_id} page={page_id} psid={psid} ({len(text or '')} chars)")
                # 26 Nov 2026: whoever claimed this chat hears about each new
                # message on their phone (PhiXtra app). Messenger has no name.
                try:
                    import staff_alerts
                    await staff_alerts.alert_customer_replied(
                        tenant_id, "messenger", f"fb:{page_id}:{psid}",
                        "Messenger customer", text if not text.startswith("[") else "Sent a photo or file.")
                except Exception as _ae:
                    print("⚠️ [MESSENGER] customer replied alert:", _ae)
                # 7 Dec 2026: the AI Agent answers (paid plans, Page set to
                # "AI Agent replies first"), else the team is alerted.
                # In the background, so Meta gets its 200 straight away.
                # 13 Dec 2026 (Image to Quotation phase 2): with the new photo
                # intake on, every photo in the message is kept and photos sent
                # close together get ONE reply after a short wait.
                try:
                    if await _photo_intake(tenant_id, page_id, psid, message, attachments):
                        continue
                except Exception as _pe:
                    print("⚠️ [MESSENGER] photo intake:", _pe)
                # 13 Dec 2026: if the AI Agent asked "have you sent all the
                # photos?", the AI reads this reply first.
                if message.get("text") and not attachments:
                    try:
                        import photo_intake_client as _pic
                        _ans = await _pic.answer(tenant_id, "messenger", f"fb:{page_id}:{psid}", text)
                        if _ans.get("awaiting"):
                            import messenger_ai
                            messenger_ai.start(tenant_id, page_id, psid, text, False,
                                               photo_note=_ans.get("note") or "", photo_extra=_ans)
                            continue
                    except Exception as _pa:
                        print("⚠️ [MESSENGER] photo answer:", _pa)
                try:
                    import messenger_ai
                    is_file = not message.get("text") and bool(attachments)
                    if message.get("text") or is_file:
                        messenger_ai.start(tenant_id, page_id, psid, text, is_file)
                except Exception as _me:
                    print("⚠️ [MESSENGER] AI Agent:", _me)


MAX_DOWNLOAD = 25 * 1024 * 1024


async def _download(url: str):
    """A Messenger attachment's bytes (Meta's CDN link needs no token)."""
    import httpx
    if not (url or "").startswith("https://"):
        return None
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as c:
            r = await c.get(url)
            if r.status_code == 200 and 0 < len(r.content) <= MAX_DOWNLOAD:
                return r.content
    except Exception as e:
        print(f"⚠️ [MESSENGER] photo download: {str(e)[:120]}")
    return None


async def _photo_intake(tenant_id: int, page_id: str, psid: str, message: dict, attachments: list) -> bool:
    """True when the message's photos went to the photo intake (the first
    photo of a set gets "have you sent all the photos?"); False otherwise."""
    images = [a for a in attachments if a.get("type") in ("image", "file") and (a.get("payload") or {}).get("url")
              and not (a.get("payload") or {}).get("sticker_id")]
    if not images:
        return False
    import photo_intake_client as pic
    st = await pic.intake_on(tenant_id)
    if not st.get("on"):
        return False
    t = asyncio.create_task(_photo_intake_bg(tenant_id, page_id, psid, message, images, st))
    _BG.add(t)
    t.add_done_callback(_BG.discard)
    return True


_BG: set = set()


async def _photo_intake_bg(tenant_id, page_id, psid, message, images, st):
    """Download and keep the photos in the background (Meta already has its 200)."""
    import photo_intake_client as pic
    import messenger_ai
    caption = (message.get("text") or "").strip()
    last, ask, replies = None, None, []
    for i, a in enumerate(images):
        data = await _download(a["payload"]["url"])
        if not data:
            continue
        name = f"photo{i + 1}.jpg"
        if a.get("type") == "file":           # Excel, Word, CSV, PDF (31 Dec 2026): the name is in Meta's link
            from urllib.parse import unquote, urlparse
            name = unquote(urlparse(a["payload"]["url"]).path.rsplit("/", 1)[-1]) or "file"
        added = await pic.add(tenant_id, "messenger", f"fb:{page_id}:{psid}", name, data,
                              customer_ref=psid, caption=caption)
        if added.get("ok"):
            last = added
            if added.get("ask"):
                if ask and ask.get("action") == "go_ahead" and ask.get("enquiry_id") != added.get("enquiry_id"):
                    replies.append(ask)     # an earlier set went ahead: its reply is still sent (review 13 Dec)
                ask = added
        else:
            print(f"⚠️ [MESSENGER] photo not kept tenant={tenant_id}: {added.get('problem')}")
    if not last:
        # nothing could be kept: the AI Agent answers as for any file
        messenger_ai.start(tenant_id, page_id, psid, caption or "[image]", not caption)
        return
    print(f"   [PHOTO INTAKE] Messenger {len(images)} photo(s) enquiry={last['enquiry_id']} count={last['count']}"
          f" AI Agent: {(ask or last).get('action', '-')}")
    if ask:
        await messenger_ai.typing_on(tenant_id, page_id, psid)
        for r in replies + [ask]:   # one chat lock: sent in order
            messenger_ai.start(tenant_id, page_id, psid, caption, False, photo_note=r.get("note") or "",
                               photo_extra=r)
