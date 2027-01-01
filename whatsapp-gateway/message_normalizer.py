from typing import Optional


def extract_statuses(payload: dict) -> Optional[list]:
    """
    Parse Meta's async delivery-status webhook (sent/delivered/read/failed).
    This is a separate payload shape from inbound messages and is the only
    place the real per-recipient outcome — including the specific error code
    when a message never delivered (e.g. 131049, marketing-message engagement
    throttling) — is ever reported. Returns None if this payload isn't a
    status event.
    """
    try:
        entry = (payload.get("entry") or [{}])[0]
        change = (entry.get("changes") or [{}])[0]
        value = change.get("value") or {}

        statuses = value.get("statuses")
        if not statuses:
            return None

        phone_number_id = (value.get("metadata") or {}).get("phone_number_id", "")

        out = []
        for s in statuses:
            errors = s.get("errors") or []
            err = errors[0] if errors else {}
            out.append({
                "phone_number_id": phone_number_id,
                "meta_message_id": s.get("id", ""),
                "status": s.get("status", ""),
                "error_code": err.get("code"),
                "error_title": err.get("title"),
                "error_message": (err.get("error_data") or {}).get("details") or err.get("message"),
            })
        return out
    except Exception as e:
        print("⚠️ message_normalizer status error:", e)
        return None


def normalize(payload: dict) -> Optional[dict]:
    """
    Parse a raw Meta webhook POST payload into a unified internal dict.
    Returns None for events that should be silently ignored (status updates,
    unknown types, empty content).

    Output keys:
      session_id, phone_number_id, customer_phone, customer_name,
      text, media_url, message_type, meta_message_id,
      action_type (None | "addcart" | "details" | "more"),
      action_product_id (str | None)
    """
    try:
        entry = (payload.get("entry") or [{}])[0]
        change = (entry.get("changes") or [{}])[0]
        value = change.get("value") or {}

        phone_number_id = (value.get("metadata") or {}).get("phone_number_id", "")

        # Delivery/read receipts — log-only, no AI action needed
        if value.get("statuses"):
            return None

        messages = value.get("messages")
        if not messages:
            return None

        msg = messages[0]
        msg_id = msg.get("id", "")
        customer_phone = msg.get("from", "")
        msg_type = msg.get("type", "")

        contacts = value.get("contacts") or [{}]
        customer_name = (contacts[0].get("profile") or {}).get("name", "")

        session_id = f"wa-meta-{phone_number_id}-{customer_phone}"

        text = None
        media_url = None
        media_caption = ""
        action_type = None
        action_product_id = None

        if msg_type == "text":
            text = (msg.get("text") or {}).get("body", "").strip()

        elif msg_type == "interactive":
            interactive = msg.get("interactive") or {}
            itype = interactive.get("type", "")

            if itype == "button_reply":
                btn = interactive.get("button_reply") or {}
                btn_id = btn.get("id", "")
                btn_title = btn.get("title", "").strip()
                if btn_id.startswith("addcart_"):
                    action_product_id = btn_id.replace("addcart_", "")
                    action_type = "addcart"
                    text = f"I want to add product {action_product_id} to my cart"
                elif btn_id.startswith("details_"):
                    action_product_id = btn_id.replace("details_", "")
                    action_type = "details"
                    text = f"Tell me more about product {action_product_id}"
                elif btn_id == "more":
                    action_type = "more"
                    text = "Show me more options"
                # Estate property buttons
                elif btn_id.startswith("inspect_"):
                    action_product_id = btn_id.replace("inspect_", "")
                    action_type = "inspect"
                    text = f"I'd like to book an inspection for listing {action_product_id}"
                elif btn_id.startswith("callback_"):
                    action_product_id = btn_id.replace("callback_", "")
                    action_type = "callback"
                    text = f"I'd like to request a callback about listing {action_product_id}"
                elif btn_id == "more_props":
                    action_type = "more_props"
                    text = "Please show me more properties"
                elif btn_id == "sq_team":   # starter button (22 Nov 2026)
                    text = "I would like to talk to a person from your team, please."
                else:
                    text = btn_title or btn_id

            elif itype == "list_reply":
                list_reply = interactive.get("list_reply") or {}
                selected_title = list_reply.get("title", "").strip()
                selected_id_raw = (list_reply.get("id") or "")
                if selected_id_raw.startswith("am_stuck_"):
                    # Account Manager "Which part was the problem?" list (2026-11-06)
                    action_type = "am_button"
                    action_product_id = selected_id_raw
                    text = selected_title or selected_id_raw
                elif selected_id_raw.startswith("elst_"):
                    # Estate property list selection
                    action_product_id = selected_id_raw.replace("elst_", "")
                    action_type = "estate_select"
                    text = f"I'm interested in {selected_title} (listing id: {action_product_id})"
                elif selected_id_raw.startswith("islot_"):
                    # Estate inspection slot selection
                    action_product_id = selected_id_raw.replace("islot_", "")
                    action_type = "slot_select"
                    text = f"I want to book the viewing slot on {selected_title} (slot_id: {action_product_id})"
                else:
                    # Ecommerce product list selection
                    selected_id = selected_id_raw.replace("prod_", "")
                    action_type = "list_select"
                    action_product_id = selected_id
                    text = f"I'm interested in {selected_title} (product id: {selected_id})"

        elif msg_type == "button":
            # A tap on a template's quick-reply button (2026-11-06). Before this
            # it fell through to "unknown type" and the tap was lost.
            btn = msg.get("button") or {}
            payload_ = (btn.get("payload") or "").strip()
            # Every business: the tap reaches the Inbox, the AI and campaign
            # reply tracking as if the customer had typed the button's words.
            text = (btn.get("text") or "").strip() or payload_
            if payload_.startswith("am_"):
                action_type = "am_button"   # PhiXtra Account Manager check-in
                action_product_id = payload_

        elif msg_type in ("image", "video", "document", "audio"):
            media = msg.get(msg_type) or {}
            caption = (media.get("caption") or "").strip()
            media_url = media.get("link") or media.get("id") or ""
            media_caption = caption
            text = caption if caption else f"[Customer sent a {msg_type}]"

        elif msg_type == "location":
            location = msg.get("location") or {}
            text = f"My location: {location.get('name', 'shared location')}"

        else:
            return None

        if not text:
            return None

        return {
            "session_id": session_id,
            "phone_number_id": phone_number_id,
            "customer_phone": customer_phone,
            "customer_name": customer_name,
            "text": text,
            "media_url": media_url,
            "media_caption": media_caption,
            "media_filename": ((msg.get("document") or {}).get("filename") or "") if msg_type == "document" else "",
            "media_mime": ((msg.get("document") or {}).get("mime_type") or "") if msg_type == "document" else "",
            "message_type": msg_type,
            "meta_message_id": msg_id,
            "action_type": action_type,
            "action_product_id": action_product_id,
        }

    except Exception as e:
        print("⚠️ message_normalizer error:", e)
        return None
