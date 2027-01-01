"""Hand-over in AI Agent follow-ups (9 Dec 2026, mock-up WaucrJbDvUV47FJm8tGnr4
board 12, version 1796836399-bb6a).

One set of rules: AI Agent > Handoff Rules (table handoff_rules) is the ONLY
place a business says when a customer needs a person (user, 9 Dec 2026: no
second place). Follow-ups use the same rules:

1. A customer already handed over (website chat, WhatsApp, Messenger or email)
   gets no follow-ups until someone on the team replies or marks it handled.
2. When a follow-up is due and an active rule fits the customer's OWN words,
   no follow-up is written: the customer is handed to the team instead (the
   chat shows "Needs your team" in the Inbox, and the deal owner gets an app
   alert and an email).

Each open hand-over is one row in sfu_items (kind 'hand', step -1, status
'todo') shown in Follow-ups > Needs your team > Handed over. A reply from
the team, or Mark handled, closes it and follow-ups start again from then.
"""
import datetime as _dt
import os

import data_crypto
from db import get_db_connection

STEP = -1                       # sfu_items.step for hand-over rows (never a follow-up step)
CHAT_WORDS = "Handed over in the chat"
ACTION_START = "handover_started"
ACTION_DONE = "handover_handled"   # counts as the team getting in touch (sfu_engine.CONTACT_ACTIONS)
MAX_DAYS = 30                   # a hand-over nobody answered for this long no longer holds follow-ups back


def _db():
    import psycopg2.extras
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def active_rules(cur, tenant_id: int) -> list:
    """The always-on rules (31 Dec 2026), then the business's own Handoff Rules that are on, in their order."""
    import handover_standard as HS
    try:
        cur.execute("""SELECT trigger_text FROM handoff_rules WHERE tenant_id=%s AND is_active = TRUE
                        ORDER BY sort_order, id""", (tenant_id,))
        return HS.rules() + [r["trigger_text"].strip() for r in cur.fetchall()
                             if (r["trigger_text"] or "").strip() and not HS.is_standard(r["trigger_text"])]
    except Exception as e:
        cur.connection.rollback()
        print("⚠️ follow-up hand-over rules:", e)
        return HS.rules()


def _sessions(cur, tenant_id: int, lead_id: int) -> list:
    cur.execute("""SELECT substr(source_key, 6) AS sid FROM lead_qual_sources
                    WHERE tenant_id=%s AND lead_id=%s AND source_key LIKE 'chat:%%'""", (tenant_id, lead_id))
    return [r["sid"] for r in cur.fetchall()]


def _fb_key(sid: str) -> str:
    rest = sid[3:]
    page_id, _, psid = rest.partition("-")
    return f"fb:{page_id}:{psid}" if page_id and psid else ""


def records(cur, tenant_id: int, lead: dict, phone: str = "") -> list:
    """Every open hand-over for this customer, any channel, oldest first:
    [{channel, at, key, words}]. key = the Inbox chat key."""
    import email_channel as E
    out = []
    sids = _sessions(cur, tenant_id, lead["id"])
    web = [s for s in sids if not s.startswith(("wa-", "fb-"))]
    if web:
        cur.execute("""SELECT session_id, created_at, visitor_message FROM handoff_requests
                        WHERE tenant_id=%s AND session_id = ANY(%s) AND status='pending'""", (tenant_id, web))
        for r in cur.fetchall():
            out.append({"channel": "web", "at": r["created_at"], "key": "web:" + r["session_id"],
                        "words": data_crypto.dec(r["visitor_message"]) or ""})
    if phone:
        cur.execute("""SELECT escalated_at FROM wa_handoff_state WHERE tenant_id=%s AND customer_phone=%s
                         AND resolved_at IS NULL AND NOT takeover""", (tenant_id, phone))
        for r in cur.fetchall():
            out.append({"channel": "whatsapp", "at": r["escalated_at"], "key": phone, "words": ""})
    fb = [k for k in (_fb_key(s) for s in sids if s.startswith("fb-")) if k]
    if fb:
        cur.execute("""SELECT chat_key, created_at FROM fb_chat_handover
                        WHERE tenant_id=%s AND chat_key = ANY(%s) AND reason='ai'""", (tenant_id, fb))
        for r in cur.fetchall():
            out.append({"channel": "messenger", "at": r["created_at"], "key": r["chat_key"], "words": ""})
    # Email: the AI Agent handed the thread over (it stays "Needs your reply"
    # after the AI Agent's own answer went out).
    cur.execute("""SELECT t.id, t.last_in_at FROM email_threads t
                    WHERE t.tenant_id=%s AND t.lead_id=%s AND t.needs_reply AND t.last_in_at IS NOT NULL
                      AND EXISTS (SELECT 1 FROM email_messages m WHERE m.thread_id=t.id AND m.direction LIKE 'out%%'
                                     AND m.author='ai' AND m.status='sent'
                                     AND COALESCE(m.sent_at, m.created_at) >= t.last_in_at)""",
                (tenant_id, lead["id"]))
    for r in cur.fetchall():
        out.append({"channel": "email", "at": r["last_in_at"], "key": f"{E.KEY_PREFIX}{r['id']}", "words": ""})
    since = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=MAX_DAYS)
    return sorted([o for o in out if o["at"] and o["at"] > since], key=lambda o: o["at"])


def open_for(cur, tenant_id: int, lead: dict, sit: dict):
    """The open hand-over for this customer, or None. A message from the team
    after it started means it was handled (any channel)."""
    recs = records(cur, tenant_id, lead, sit.get("phone") or "")
    it = open_item(cur, tenant_id, lead["id"])
    if it and it["anchor"] > _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=MAX_DAYS):
        # Our own row (e.g. a rule that fitted when a follow-up was due) holds
        # until the team replies after it or marks it handled.
        recs.append({"channel": it["channel"], "at": it["anchor"], "key": it["to_addr"] or "",
                     "words": data_crypto.dec(it["holdup_words_enc"]) if it.get("holdup_words_enc") else ""})
        recs.sort(key=lambda o: o["at"])
    if not recs:
        return None
    h = recs[0]
    staff = [m["at"] for m in sit.get("convo") or [] if m.get("by") == "staff"]
    if sit.get("staff_last"):
        staff.append(sit["staff_last"])
    if any(t and t > h["at"] for t in staff):
        return None
    if not h["words"]:
        # The customer's last message before (or at) the hand-over.
        for m in reversed(sit.get("convo") or []):
            if m.get("by") == "customer" and m.get("text") and m["at"] <= h["at"] + _dt.timedelta(minutes=2):
                h["words"], h["said_at"], h["said_on"] = m["text"], m["at"], m.get("channel")
                break
    h.setdefault("said_at", h["at"])
    h.setdefault("said_on", h["channel"])
    return h


def open_item(cur, tenant_id: int, lead_id: int):
    cur.execute("""SELECT * FROM sfu_items WHERE tenant_id=%s AND lead_id=%s AND kind='hand' AND status='todo'
                    ORDER BY id DESC LIMIT 1""", (tenant_id, lead_id))
    return cur.fetchone()


def add_item(cur, tenant_id: int, lead: dict, stage: str, at, rule: str, words: str, said_at, said_on, key: str):
    """One 'Waiting for your team' row. Returns its id if new."""
    if open_item(cur, tenant_id, lead["id"]):
        return None
    cur.execute("""INSERT INTO sfu_items (tenant_id, lead_id, stage, step, anchor, channel, kind, status, why,
                                          to_addr, assigned_key, holdup_words_enc, holdup_at, holdup_channel)
                   VALUES (%s,%s,%s,%s,%s,%s,'hand','todo',%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (tenant_id, lead_id, stage, anchor, step) DO NOTHING RETURNING id""",
                (tenant_id, lead["id"], stage, STEP, at, said_on or "web", (rule or CHAT_WORDS)[:500], (key or "")[:200],
                 lead.get("assigned_key"), data_crypto.enc(words[:2000]) if words else None, said_at, said_on))
    r = cur.fetchone()
    return r["id"] if r else None


def close_items(cur, tenant_id: int, lead_id: int, how: str, by: str = "", by_key: str = "") -> int:
    cur.execute("""UPDATE sfu_items SET status='done', stop_reason=%s, decided_by=NULLIF(%s,''),
                          decided_key=NULLIF(%s,''), decided_at=NOW(), updated_at=NOW()
                    WHERE tenant_id=%s AND lead_id=%s AND kind='hand' AND status='todo'""",
                (how[:200], by[:200], by_key[:100], tenant_id, lead_id))
    return cur.rowcount


def check(cur, tenant_id: int, lead: dict, stage: str, sit: dict) -> bool:
    """Engine step (before any follow-up is written). True = the customer is
    waiting for the team, so no follow-up now."""
    h = open_for(cur, tenant_id, lead, sit)
    if not h:
        close_items(cur, tenant_id, lead["id"], "Your team replied")
        return False
    if add_item(cur, tenant_id, lead, stage, h["at"], "", h["words"], h["said_at"], h["said_on"], h["key"]):
        _timeline(tenant_id, lead["id"], CHAT_WORDS)
    return True


def _chat_key(cur, tenant_id: int, lead: dict, sit: dict, channel: str) -> str:
    import email_channel as E
    if channel == "whatsapp":
        return sit.get("phone") or ""
    if channel == "email":
        cur.execute("SELECT id FROM email_threads WHERE tenant_id=%s AND lead_id=%s ORDER BY last_at DESC NULLS LAST LIMIT 1",
                    (tenant_id, lead["id"]))
        r = cur.fetchone()
        return f"{E.KEY_PREFIX}{r['id']}" if r else ""
    sids = _sessions(cur, tenant_id, lead["id"])
    if channel == "messenger":
        return next((k for k in (_fb_key(s) for s in sids if s.startswith("fb-")) if k), "")
    web = [s for s in sids if not s.startswith(("wa-", "fb-"))]
    return ("web:" + web[-1]) if web else ""


def hand_over(cur, tenant_id: int, lead: dict, stage: str, sit: dict, rule: str, msg: dict) -> bool:
    """A rule fits the customer's own message (msg, from the conversation):
    open the chat's hand-over so the Inbox shows "Needs your team", add the
    row, save it on the timeline and alert the deal owner (app + email)."""
    channel = msg.get("channel") or "web"
    key = _chat_key(cur, tenant_id, lead, sit, channel)
    words = (msg.get("text") or "")[:2000]
    try:
        if channel == "web" and key:
            cur.execute("""INSERT INTO handoff_requests (tenant_id, session_id, visitor_message, status)
                           VALUES (%s,%s,%s,'pending')""", (tenant_id, key[4:], data_crypto.enc(words)))
        elif channel == "whatsapp" and key:
            cur.execute("""UPDATE wa_handoff_state SET resolved_at=NULL, escalated_at=NOW(),
                                  takeover=(takeover IS TRUE AND resolved_at IS NULL)
                            WHERE tenant_id=%s AND customer_phone=%s""", (tenant_id, key))
            if not cur.rowcount:
                cur.execute("SELECT phone_number_id FROM wa_tenants WHERE tenant_id=%s ORDER BY id LIMIT 1", (tenant_id,))
                pn = (cur.fetchone() or {}).get("phone_number_id")
                if pn:
                    cur.execute("""INSERT INTO wa_handoff_state (session_id, tenant_id, customer_phone)
                                   VALUES (%s,%s,%s) ON CONFLICT (session_id) DO UPDATE
                                   SET resolved_at=NULL, escalated_at=NOW(),
                                       takeover=(wa_handoff_state.takeover IS TRUE AND wa_handoff_state.resolved_at IS NULL)""",
                                (f"wa-meta-{pn}-{key}", tenant_id, key))
        elif channel == "messenger" and key:
            cur.execute("""INSERT INTO fb_chat_handover (tenant_id, chat_key, reason) VALUES (%s,%s,'ai')
                           ON CONFLICT (tenant_id, chat_key) DO NOTHING""", (tenant_id, key))
        elif channel == "email" and key:
            cur.execute("UPDATE email_threads SET needs_reply=TRUE WHERE tenant_id=%s AND id=%s",
                        (tenant_id, int(key[len("em:"):])))
    except Exception as e:
        cur.connection.rollback()
        print(f"⚠️ follow-up hand-over t{tenant_id} lead {lead['id']}:", e)
    new = add_item(cur, tenant_id, lead, stage, msg.get("at") or _dt.datetime.now(_dt.timezone.utc), rule, words,
                   msg.get("at"), channel, key)
    cur.connection.commit()
    if new:
        _timeline(tenant_id, lead["id"], rule)
        alert(tenant_id, lead, rule, words)
    return bool(new)


def _timeline(tenant_id: int, lead_id: int, rule: str):
    try:
        import staff_activity
        staff_activity.log(ACTION_START, tenant_id, lead_id=lead_id, detail=("Handed over: " + rule)[:500],
                           actor_key="system:followup", actor_name="Your AI Agent", auto=True)
    except Exception as e:
        print("⚠️ follow-up hand-over timeline:", e)


def alert(tenant_id: int, lead: dict, rule: str, words: str):
    """App alert + email to the deal owner (the account owner if nobody has it),
    the same people a chat hand-over alerts. Never WhatsApp (8 Dec 2026)."""
    name = lead.get("contact_person") or lead.get("customer_name") or "A customer"
    title = f"{name} needs your team"
    body = f"Handoff Rule: {rule}"[:180]
    url = "/follow-ups?tab=now"
    key = lead.get("assigned_key") or ""
    try:
        import requests
        requests.post(os.getenv("WA_GATEWAY_INTERNAL_URL", "http://127.0.0.1:8001") + "/internal/push-send",
                      json={"tenant_id": int(tenant_id),
                            "team_member_ids": [int(key[5:])] if key.startswith("team:") and key[5:].isdigit() else [],
                            "include_owner": not key.startswith("team:"),
                            "title": title[:120], "body": body, "url": url, "tag": f"handover-{lead['id']}"},
                      headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")}, timeout=15)
    except Exception as e:
        print("⚠️ follow-up hand-over push:", e)
    try:
        import auto_followups as _af
        conn, cur = _db()
        try:
            base = (os.getenv("PORTAL_BASE_URL") or "").rstrip("/")
            _af.notify(cur, tenant_id, "owner", f"handover:{lead['id']}:{_dt.date.today().isoformat()}", title,
                       [f"Your AI Agent did not write a follow-up to {name}. One of your Handoff Rules fits:",
                        rule, f"Their words: \"{words[:400]}\"" if words else "",
                        "No follow-ups go to them until someone on your team replies or marks it handled."],
                       lead_id=lead["id"], link=(base + url) if base else "")
            conn.commit()
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print("⚠️ follow-up hand-over email:", e)


def mark_handled(tenant_id: int, item_id: int, by: str, by_key: str) -> tuple:
    """Mark handled (Follow-ups page): closes the chat's hand-over in every
    channel, the row, and saves it on the timeline. Follow-ups start again
    from now (the action counts as the team getting in touch)."""
    conn, cur = _db()
    try:
        cur.execute("""SELECT i.*, l.whatsapp_number, l.wa_contact_id FROM sfu_items i
                         JOIN merchant_pipeline_leads l ON l.id=i.lead_id AND l.tenant_id=i.tenant_id
                        WHERE i.tenant_id=%s AND i.id=%s AND i.kind='hand'""", (tenant_id, item_id))
        it = cur.fetchone()
        if not it:
            return False, "This hand-over is no longer open."
        if it["status"] != "todo":
            return False, "Someone already handled this one."
        import auto_followups as _af
        phone = _af.digits(it.get("whatsapp_number"))
        if len(phone) < 8:
            phone = _af.person_whatsapp(cur, tenant_id, it["lead_id"], it.get("wa_contact_id"))
        lead = {"id": it["lead_id"]}
        for r in records(cur, tenant_id, lead, phone):
            if r["channel"] == "web":
                cur.execute("""UPDATE handoff_requests SET status='handled', handled_at=NOW()
                                WHERE tenant_id=%s AND session_id=%s AND status='pending'""", (tenant_id, r["key"][4:]))
            elif r["channel"] == "whatsapp":
                cur.execute("""UPDATE wa_handoff_state SET resolved_at=NOW()
                                WHERE tenant_id=%s AND customer_phone=%s AND resolved_at IS NULL""", (tenant_id, r["key"]))
            elif r["channel"] == "messenger":
                cur.execute("DELETE FROM fb_chat_handover WHERE tenant_id=%s AND chat_key=%s AND reason='ai'",
                            (tenant_id, r["key"]))
            elif r["channel"] == "email":
                cur.execute("UPDATE email_threads SET needs_reply=FALSE WHERE tenant_id=%s AND id=%s",
                            (tenant_id, int(r["key"][3:])))
        close_items(cur, tenant_id, it["lead_id"], "Marked handled", by, by_key)
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"⚠️ follow-up mark handled t{tenant_id} #{item_id}:", e)
        return False, "Something went wrong. Please try again."
    finally:
        cur.close(); conn.close()
    try:
        import staff_activity
        staff_activity.log(ACTION_DONE, tenant_id, lead_id=it["lead_id"], detail="Marked handled",
                           actor_key=by_key or None, actor_name=by or None)
    except Exception as e:
        print("⚠️ follow-up mark handled timeline:", e)
    return True, "Marked handled. Follow-ups start again from today."


def inbox_url(item: dict) -> str:
    key = item.get("to_addr") or ""
    if not key:
        return ""
    from urllib.parse import quote
    return "/inbox?phone=" + quote(key, safe=":")
