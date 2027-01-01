"""
messenger_ai.py — the AI Agent answers Facebook Messenger (7 Dec 2026).

Called by meta_messenger.py after an inbound Messenger message is logged.
Same rules as the other channels:
  * The plan decides: no AI Agent on the free plans (AI_OFF_FREE_PLAN_SLUGS)
    or when tenants.ai_enabled is off; not before "About your business" is
    turned on (ai_agent_ready). Then the team answers from the Inbox.
  * Each Page: fb_pages.ai_mode 'ai' (AI Agent replies first) or 'staff'
    (staff reply only), and an optional AI Agent Profile (fb_pages.agent_id).
  * A row in fb_chat_handover = the AI Agent handed the chat to the team, or
    staff took it over (reason 'staff'). Only a take-over makes the AI Agent quiet
    (29 Dec 2026); after its own hand-over it keeps answering. Hand back = row gone.
  * AI replies use the plan's AI messages (ai-backend /chat counts them).
Session ids start 'fb-' so the AI backend treats them like email: website
instruction (or the Page's profile), no website-only extras.
Never raises: problems are logged and the team answers.
"""
import asyncio
import os
import re

import httpx
import psycopg2.extras

from wa_db import get_db_connection
from data_crypto import enc as _enc

_AI_BACKEND_URL = os.getenv("AI_BACKEND_URL", "http://127.0.0.1:8000").rstrip("/")
_GRAPH = "https://graph.facebook.com/v19.0"
AI_OFF_FREE_PLAN_SLUGS = ("connect", "web_free")      # same as portal_routes.py
AI_LABEL = "AI Agent"
_MAX = 1900                                            # Messenger allows 2,000 characters a message


def _state(tenant_id: int, page_id: str):
    """(ai_on, page row, api_key). ai_on False = the team answers."""
    conn = get_db_connection()
    if not conn:
        return False, None, None
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute("""SELECT page_id, page_name, access_token,
                              COALESCE(to_jsonb(p)->>'ai_mode', 'ai') AS ai_mode,
                              (to_jsonb(p)->>'agent_id')::int AS agent_id
                         FROM fb_pages p WHERE tenant_id=%s AND page_id=%s AND active""",
                    (tenant_id, page_id))
        page = cur.fetchone()
        cur.execute("""SELECT COALESCE(pl.slug, 'free') AS slug, t.ai_enabled, t.is_demo,
                              COALESCE((to_jsonb(t)->>'ai_agent_ready')::boolean, TRUE) AS ready
                         FROM tenants t LEFT JOIN plans pl ON pl.id = t.plan_id WHERE t.id=%s""", (tenant_id,))
        t = cur.fetchone() or {}
        ai_on = bool(page) and page["ai_mode"] == "ai" \
            and t.get("slug") not in AI_OFF_FREE_PLAN_SLUGS and t.get("ai_enabled") is not False \
            and not (t.get("ready") is False and not t.get("is_demo"))
        key = None
        if ai_on:
            cur.execute("""SELECT phixtra_api_key FROM wa_tenants WHERE tenant_id=%s AND active
                              AND phixtra_api_key IS NOT NULL LIMIT 1""", (tenant_id,))
            r = cur.fetchone()
            key = r["phixtra_api_key"] if r else None
            if not key:
                cur.execute("""SELECT api_key_plain FROM api_keys WHERE tenant_id=%s AND is_active
                                  AND COALESCE(api_key_plain,'') <> '' ORDER BY id DESC LIMIT 1""", (tenant_id,))
                r = cur.fetchone()
                key = r["api_key_plain"] if r else None
        return ai_on and bool(key), page, key
    except Exception as e:
        print("⚠️ [MESSENGER AI] state:", e)
        return False, None, None
    finally:
        cur.close(); conn.close()


def handed_over(tenant_id: int, chat_key: str) -> bool:
    conn = get_db_connection()
    if not conn:
        return False
    cur = conn.cursor()
    try:
        cur.execute("SELECT 1 FROM fb_chat_handover WHERE tenant_id=%s AND chat_key=%s AND reason='staff'", (tenant_id, chat_key))
        return cur.fetchone() is not None
    except Exception:
        return False
    finally:
        cur.close(); conn.close()


def hand_over(tenant_id: int, chat_key: str, reason: str) -> None:
    """reason: 'ai' (the AI Agent handed over), 'quota' (out of AI messages)."""
    conn = get_db_connection()
    if not conn:
        return
    cur = conn.cursor()
    try:
        cur.execute("""INSERT INTO fb_chat_handover (tenant_id, chat_key, reason)
                       VALUES (%s, %s, %s) ON CONFLICT (tenant_id, chat_key) DO NOTHING""",
                    (tenant_id, chat_key, reason))
        conn.commit()
    except Exception as e:
        print("⚠️ [MESSENGER AI] hand over:", e)
    finally:
        cur.close(); conn.close()


def _agent_prompt(agent_id):
    if not agent_id:
        return None
    conn = get_db_connection()
    if not conn:
        return None
    cur = conn.cursor()
    try:
        cur.execute("SELECT system_prompt FROM tenant_agents WHERE id=%s", (int(agent_id),))
        r = cur.fetchone()
        return ((r[0] if r else "") or "").strip() or None
    except Exception:
        return None
    finally:
        cur.close(); conn.close()


def _plain(text: str) -> str:
    """Messenger shows plain text: no **bold** markers or markdown links."""
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", text or "")
    t = re.sub(r"(?m)^#{1,6}\s*", "", t)
    t = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 (\2)", t)
    return t.strip()


def _parts(text: str) -> list:
    out, t = [], text
    while len(t) > _MAX:
        cut = t.rfind("\n", 0, _MAX)
        cut = cut if cut > _MAX // 2 else t.rfind(" ", 0, _MAX)
        cut = cut if cut > 0 else _MAX
        out.append(t[:cut].strip()); t = t[cut:].strip()
    if t:
        out.append(t)
    return out


async def typing_on(tenant_id: int, page_id: str, psid: str) -> None:
    """Show "typing…" on Messenger while the AI Agent waits for the rest of a
    customer's photos (13 Dec 2026). Only when the AI Agent will answer."""
    try:
        if handed_over(tenant_id, f"fb:{page_id}:{psid}"):
            return
        ai_on, page, _key = _state(tenant_id, page_id)
        if not ai_on or not page:
            return
        async with httpx.AsyncClient(timeout=5) as client:
            await client.post(f"{_GRAPH}/me/messages", params={"access_token": page["access_token"]},
                              json={"recipient": {"id": psid}, "sender_action": "typing_on"})
    except Exception as e:
        print(f"⚠️ [MESSENGER AI] typing: {str(e)[:120]}")


async def send(tenant_id: int, page: dict, psid: str, text: str, label: str = AI_LABEL) -> bool:
    """Send on Messenger and log it in the Inbox. True when every part went."""
    ok_all = True
    async with httpx.AsyncClient(timeout=15) as client:
        for part in _parts(text):
            mid = None
            try:
                r = await client.post(f"{_GRAPH}/me/messages", params={"access_token": page["access_token"]},
                                      json={"recipient": {"id": psid}, "message": {"text": part},
                                            "messaging_type": "RESPONSE"})
                ok = r.status_code == 200
                mid = (r.json() or {}).get("message_id") if ok else None
                if not ok:
                    print(f"⚠️ [MESSENGER AI] send failed tenant={tenant_id}: {r.status_code} {r.text[:200]}")
            except Exception as e:
                ok = False
                print(f"⚠️ [MESSENGER AI] send error tenant={tenant_id}: {e}")
            if not ok:
                ok_all = False
                break
            conn = get_db_connection()
            if conn:
                cur = conn.cursor()
                try:
                    cur.execute("""INSERT INTO fb_message_log (tenant_id, page_id, psid, direction, content,
                                                               message_type, meta_message_id, sent_by_label)
                                   VALUES (%s, %s, %s, 'outbound', %s, 'text', %s, %s)
                                   ON CONFLICT (meta_message_id) WHERE meta_message_id IS NOT NULL DO NOTHING""",
                                (tenant_id, page["page_id"], psid, _enc(part), mid, label))
                    conn.commit()
                except Exception as e:
                    print("⚠️ [MESSENGER AI] log:", e)
                finally:
                    cur.close(); conn.close()
    return ok_all


async def _alert(tenant_id: int, chat_key: str, text: str, reason: str) -> None:
    try:
        import staff_alerts
        await staff_alerts.alert_messenger_needs_reply(tenant_id, chat_key, text, reason=reason)
    except Exception as e:
        print("⚠️ [MESSENGER AI] staff alert:", e)


async def _no_ai_text(tenant_id: int, chat_key: str, text: str, plan_only: bool = False) -> str:
    """No AI replies on the plan, or run out (23 Dec 2026): the message to send
    now, or "" when this chat already had it (ai-backend no_ai_notice.py)."""
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(f"{_AI_BACKEND_URL}/guardrail/no-ai-message",
                                  json={"tenant_id": int(tenant_id), "channel": "messenger", "chat_key": chat_key,
                                        "text": (text or "")[:2000], "plan_only": plan_only},
                                  headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")})
            r.raise_for_status()
            return (r.json().get("message") or "").strip()
    except Exception as e:
        print(f"⚠️ [MESSENGER AI] no-AI message not read: {e}")
        import reply_language
        return "" if plan_only else reply_language.text("team_will_reply", text or "")


def no_ai_not_sent(tenant_id: int, channel: str, chat_key: str) -> None:
    """The one message couldn't be delivered (23 Dec 2026): forget it, so the
    customer's next message gets it (as email does)."""
    conn = get_db_connection()
    if not conn:
        return
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM no_ai_notice WHERE tenant_id=%s AND channel=%s AND chat_key=%s",
                    (int(tenant_id), channel, chat_key))
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"⚠️ no-AI message not sent, not cleared tenant={tenant_id}: {e}")
    finally:
        conn.close()


_TASKS: set = set()          # strong references, so running replies aren't garbage-collected
_LOCKS: dict = {}            # one reply at a time per chat (two quick messages → two answers in order)


def start(tenant_id: int, page_id: str, psid: str, text: str, is_file: bool = False, photo_note: str = None,
          photo_extra: dict = None) -> None:
    """Run handle() in the background so Meta gets its 200 straight away.
    photo_note: the photo intake's note (13 Dec 2026); photo_extra: its
    product cards / text-only choice (phase 3)."""
    t = asyncio.create_task(_locked(tenant_id, page_id, psid, text, is_file, photo_note, photo_extra))
    _TASKS.add(t)
    t.add_done_callback(_TASKS.discard)


async def _locked(tenant_id, page_id, psid, text, is_file, photo_note=None, photo_extra=None):
    key = f"fb:{page_id}:{psid}"
    lock = _LOCKS.setdefault(key, asyncio.Lock())
    try:
        async with lock:
            return await handle(tenant_id, page_id, psid, text, is_file, photo_note, photo_extra)
    except Exception as e:
        print(f"⚠️ [MESSENGER AI] tenant={tenant_id}: {e}")
    finally:
        if not lock.locked() and not getattr(lock, "_waiters", None):
            _LOCKS.pop(key, None)


async def handle(tenant_id: int, page_id: str, psid: str, text: str, is_file: bool = False,
                 photo_note: str = None, photo_extra: dict = None) -> str:
    """After an inbound message is logged. Returns what happened (for logs/tests)."""
    chat_key = f"fb:{page_id}:{psid}"
    if handed_over(tenant_id, chat_key):
        return "handed_over"          # whoever took it over is told by alert_customer_replied
    ai_on, page, api_key = _state(tenant_id, page_id)
    if not ai_on:
        if page and page.get("ai_mode") == "ai":     # not when the business chose to answer this Page itself
            notice = await _no_ai_text(tenant_id, chat_key, text, plan_only=True)
            if notice and await send(tenant_id, page, psid, notice) is False:
                no_ai_not_sent(tenant_id, "messenger", chat_key)
        await _alert(tenant_id, chat_key, text, "new_chat")
        return "team_answers"

    msg = text
    if photo_note:
        msg = (text or "").strip() if (text or "").strip() and not text.startswith("[") else \
            "(The customer sent photos or a file on Messenger, with no words.)"
    elif is_file:
        kind = (text or "[file]").strip("[]") or "file"
        msg = f"(The customer sent {'an' if kind[:1] in 'aeiou' else 'a'} {kind} on Messenger, with no words.)"
    payload = {"api_key": api_key, "message": msg[:4000], "session_id": f"fb-{page_id}-{psid}",
               "channel": "messenger"}
    if photo_note:
        payload["system_addon"] = photo_note
    if photo_extra:
        payload["photo_cards"] = photo_extra.get("cards") or None
        payload["photo_text_only"] = bool(photo_extra.get("text_only"))
        payload["photo_unmatched"] = photo_extra.get("unmatched") or None
        payload["photo_confirmed"] = photo_extra.get("confirmed") or None
    prompt = None   # 11 Dec 2026: one AI Agent per business; no profile per Page any more
    if prompt:
        payload["override_system_prompt"] = prompt
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.post(f"{_AI_BACKEND_URL}/chat", json=payload,
                                  headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")})
            r.raise_for_status()
            out = r.json()
    except Exception as e:
        print(f"⚠️ [MESSENGER AI] /chat failed tenant={tenant_id}: {e}")
        await _alert(tenant_id, chat_key, text, "new_chat")
        return "ai_error"

    if out.get("quota_exceeded"):
        notice = await _no_ai_text(tenant_id, chat_key, text)
        if notice and await send(tenant_id, page, psid, notice) is False:
            no_ai_not_sent(tenant_id, "messenger", chat_key)
        hand_over(tenant_id, chat_key, "quota")
        await _alert(tenant_id, chat_key, text, "handoff")
        return "quota"

    reply = _plain(out.get("reply") or "")
    for p in (out.get("product_recommendations") or [])[:5]:
        name = (p.get("name") or p.get("product_name") or "").strip()
        url = (p.get("url") or p.get("product_url") or p.get("permalink") or "").strip()
        if name and name not in reply:
            reply += f"\n• {name}" + (f" — {url}" if url else "")
    blank = not reply
    if blank:
        import reply_language
        reply = reply_language.text("blank_answer", text)
    if not await send(tenant_id, page, psid, reply.strip()):
        # Facebook refused the reply (e.g. the Page was disconnected): the team answers.
        hand_over(tenant_id, chat_key, "ai")
        await _alert(tenant_id, chat_key, text, "handoff")
        return "send_failed"
    if out.get("handoff_triggered") or blank:
        hand_over(tenant_id, chat_key, "ai")
        await _alert(tenant_id, chat_key, text, "handoff")
        return "handoff"
    if out.get("team_chased"):       # they ask again about what the team has: a reminder, no new hand-over (31 Dec 2026)
        await _alert(tenant_id, chat_key, text, "handoff")
    return "ai_replied"
