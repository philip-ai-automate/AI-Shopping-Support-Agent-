"""Items on hold: your AI Agent's follow-up (user approved 22 Dec 2026).

An item from the customer's photos is on hold ("Wait") when a must-know detail
is still unknown after asking. The items already confirmed go on the quotation
as normal; for the item on hold your AI Agent reminds the customer:

    touch 1  the next working day, from the start of working hours
    touch 2  working day 3
    touch 3  working day 7 (the last one), then your AI Agent hands the
             conversation over to your staff (Inbox + app + email alert)

Any reply from the customer stops the reminders. "Not ready yet" → your AI
Agent says it'll check back in 2 weeks (photo_fit "later"), sends one reminder
after 14 days, then hands over. If the customer answers later, the item goes on
the quotation (quote_requests._photo_lines_to_quote).

Channels: WhatsApp (a normal message inside the 24-hour window, else a
WhatsApp-approved template this module creates for the business by API),
email (in the customer's email thread), website chat (by email when the
customer gave one, else in the chat, seen when they open it again).
Messenger is not sent (Meta's 24-hour rule); its schedule still runs and ends
in the hand-over.

Wording and days are in the database (photo_intake_settings), not in code.
"""
import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone

import psycopg2.extras

from db import get_db_connection

DEFAULTS = {
    "hold_days": "1,3,7",
    "hold_later_days": 14,
    "hold_words_1": "Hi {name}, {questions} Reply here and I'll add it.",
    "hold_words_2": "Hi {name}, a quick reminder about {reminders} If you're not sure, a photo of the label works too.",
    "hold_words_3": ("Hi {name}, I'll stop reminding you about {items}. Whenever you know the {missing}, just reply "
                     "here and I'll add it to your quotation."),
}
ACTOR = "Your AI Agent"
STATES_OPEN = ("active", "later", "stopped", "handed")      # answers about the item are still read
GRAPH = "https://graph.facebook.com/v21.0"


# ── tables ───────────────────────────────────────────────────────────────────

_ready = False


def ensure_tables():
    global _ready
    if _ready:
        return
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute("SET LOCAL lock_timeout = '5s'")
        for col, typ in (("hold_state", "VARCHAR(10)"), ("hold_step", "SMALLINT NOT NULL DEFAULT 0"),
                         ("hold_since", "TIMESTAMPTZ"), ("hold_next_at", "TIMESTAMPTZ"),
                         ("hold_last_at", "TIMESTAMPTZ")):
            cur.execute(f"ALTER TABLE photo_enquiries ADD COLUMN IF NOT EXISTS {col} {typ}")
        cur.execute("""CREATE INDEX IF NOT EXISTS idx_photo_enq_hold ON photo_enquiries (hold_next_at)
                        WHERE hold_state IN ('active', 'later')""")
        cur.execute("ALTER TABLE photo_intake_settings ADD COLUMN IF NOT EXISTS hold_days VARCHAR(40)")
        cur.execute("ALTER TABLE photo_intake_settings ADD COLUMN IF NOT EXISTS hold_later_days INTEGER")
        for k in ("hold_words_1", "hold_words_2", "hold_words_3"):
            cur.execute(f"ALTER TABLE photo_intake_settings ADD COLUMN IF NOT EXISTS {k} TEXT")
        cur.execute("""UPDATE photo_intake_settings SET hold_days=COALESCE(hold_days, %s),
                              hold_later_days=COALESCE(hold_later_days, %s), hold_words_1=COALESCE(hold_words_1, %s),
                              hold_words_2=COALESCE(hold_words_2, %s), hold_words_3=COALESCE(hold_words_3, %s)
                        WHERE id=1""",
                    (DEFAULTS["hold_days"], DEFAULTS["hold_later_days"], DEFAULTS["hold_words_1"],
                     DEFAULTS["hold_words_2"], DEFAULTS["hold_words_3"]))
        cur.execute("""CREATE TABLE IF NOT EXISTS photo_hold_templates (
                           tenant_id   BIGINT      NOT NULL,
                           waba_id     VARCHAR(40) NOT NULL,
                           name        VARCHAR(80) NOT NULL,
                           step        SMALLINT    NOT NULL,
                           body        TEXT        NOT NULL,
                           fields      TEXT        NOT NULL DEFAULT '',
                           status      VARCHAR(12) NOT NULL DEFAULT 'pending',
                           reason      TEXT,
                           meta_id     VARCHAR(40),
                           checked_at  TIMESTAMPTZ,
                           created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           PRIMARY KEY (tenant_id, waba_id, name))""")
        conn.commit()
        _ready = True
    except Exception as e:
        conn.rollback(); print("⚠️ photo_hold.ensure_tables:", e)
    finally:
        cur.close(); conn.close()


def settings() -> dict:
    out = dict(DEFAULTS)
    conn = get_db_connection(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute("SELECT * FROM photo_intake_settings WHERE id=1")
        row = cur.fetchone() or {}
        for k in DEFAULTS:
            if row.get(k) not in (None, ""):
                out[k] = row[k]
    except Exception as e:
        conn.rollback(); print("⚠️ photo_hold.settings:", e)
    finally:
        cur.close(); conn.close()
    try:
        out["days"] = [int(x) for x in str(out["hold_days"]).split(",") if x.strip()][:3] or [1, 3, 7]
    except ValueError:
        out["days"] = [1, 3, 7]
    return out


# ── working days ─────────────────────────────────────────────────────────────

def _work(tenant_id):
    import quote_requests as QR
    from team_performance import tz_for
    s = QR.settings(tenant_id)
    return QR._hm(s.get("work_start") or "09:00"), QR._hm(s.get("work_end") or "17:00"), tz_for(tenant_id)


def working_day_start(tenant_id, since: datetime, n: int) -> datetime:
    """The start of the n-th working day (Mon–Fri) after the day of `since`, business time."""
    ws, _we, tz = _work(tenant_id)
    d = since.astimezone(tz)
    count = 0
    while count < n:
        d = d + timedelta(days=1)
        if d.weekday() < 5:
            count += 1
    return d.replace(hour=ws.hour, minute=ws.minute, second=0, microsecond=0)


def in_hours(tenant_id, when: datetime = None) -> datetime:
    """`when` if inside working hours, else the next working-day start."""
    import quote_requests as QR
    ws, we, tz = _work(tenant_id)
    return QR._next_working_start((when or datetime.now(timezone.utc)).astimezone(tz), ws, we)


# ── state changes (called from photo_intake) ─────────────────────────────────

def started(cur, enq: dict, held: bool) -> None:
    """settle(): items on hold start the reminders once; none left → done.
    (Columns made by photo_intake.ensure_tables: no DDL inside settle's transaction.)"""
    if held:
        if (enq.get("hold_state") or "") in ("", "done"):
            first = working_day_start(enq["tenant_id"], datetime.now(timezone.utc), settings()["days"][0])
            cur.execute("""UPDATE photo_enquiries SET hold_state='active', hold_step=0, hold_since=NOW(),
                                  hold_next_at=%s WHERE id=%s""", (first, enq["id"]))
    elif enq.get("hold_state") in STATES_OPEN:
        cur.execute("UPDATE photo_enquiries SET hold_state='done', hold_next_at=NULL WHERE id=%s", (enq["id"],))


def replied(enquiry_id) -> None:
    """The customer wrote (anything): the reminders stop."""
    ensure_tables()
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute("""UPDATE photo_enquiries SET hold_state='stopped', hold_next_at=NULL
                        WHERE id=%s AND hold_state IN ('active', 'later')""", (int(enquiry_id),))
        conn.commit()
    finally:
        cur.close(); conn.close()


def later(enquiry_id, tenant_id) -> None:
    """They're not ready yet: one more reminder after hold_later_days, then the hand-over."""
    ensure_tables()
    when = in_hours(tenant_id, datetime.now(timezone.utc) + timedelta(days=int(settings()["hold_later_days"])))
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute("""UPDATE photo_enquiries SET hold_state='later', hold_next_at=%s, hold_since=COALESCE(hold_since, NOW())
                        WHERE id=%s AND COALESCE(hold_state, '') IN ('', 'active', 'stopped', 'later', 'handed')""",
                    (when, int(enquiry_id)))
        conn.commit()
    finally:
        cur.close(); conn.close()


# ── the words ────────────────────────────────────────────────────────────────

def _first_name(lead: dict) -> str:
    n = (lead or {}).get("contact_person") or ""
    n = n.strip().split(" ")[0] if n.strip() and "@" not in n and not n.strip().startswith("+") else ""
    return n or "there"


def _and(xs: list) -> str:
    xs = [x for x in xs if x]
    return xs[0] if len(xs) == 1 else (", ".join(xs[:-1]) + " and " + xs[-1]) if xs else ""


def _options(it: dict) -> str:
    miss = [m.lower() for m in it.get("missing") or []]
    vals = []
    for o in it.get("options") or []:
        det = {str(k).lower(): str(v) for k, v in (o.get("details") or {}).items() if str(v).strip()}
        v = next((det[m] for m in miss if m in det), "")
        if not re.search(r"[A-Za-z\"'½¼¾]", v):     # a bare number ("1.6") says nothing: the product's own name
            v = o.get("name") or v
        if v and v not in vals:
            vals.append(v)
    vals = vals[:4]
    return vals[0] if len(vals) == 1 else (", ".join(vals[:-1]) + " or " + vals[-1]) if vals else ""


def _missing(it: dict) -> str:
    return _and([str(m).lower() for m in it.get("missing") or []]) or "detail"


def _what(i: dict) -> str:
    """The item as the AI read it, without its own "a"/"an"/"the" ("a nylon lock nut" → "nylon lock nut")."""
    return re.sub(r"^(a|an|the)\s+", "", (i.get("what") or "item").strip(), flags=re.I) or "item"


def words(step: int, fit: dict, lead: dict) -> tuple:
    """(text, {placeholder: value}) for touch `step` (1, 2, 3; 'later' uses 2)."""
    s = settings()
    held = [i for i in (fit or {}).get("items") or [] if i.get("state") == "held"]
    done = [i for i in (fit or {}).get("items") or [] if i.get("state") in ("confirmed", "both")]
    name = _first_name(lead)
    what = _what
    if step == 1:
        qs = []
        for k, i in enumerate(held):
            q = f"for the {what(i)} in your photo, which {_missing(i)} do you need: {_options(i)}?"
            qs.append(q[0].upper() + q[1:] if (k or done) else q)
        lead_in = f"your quotation for {_and(['the ' + what(i) for i in done])} is on its way. " if done else ""
        val = lead_in + " ".join(qs)
        vals = {"name": name, "questions": val}
        text = s["hold_words_1"].replace("{name}", name).replace("{questions}", val)
    elif step == 2:
        parts = []
        for k, i in enumerate(held):
            p = f"the {what(i)} in your photo: is it {_options(i)}?" if k == 0 else f"And the {what(i)}: is it {_options(i)}?"
            parts.append(p)
        val = " ".join(parts)
        vals = {"name": name, "reminders": val}
        text = s["hold_words_2"].replace("{name}", name).replace("{reminders}", val)
    else:
        items = _and(["the " + what(i) for i in held])
        miss = _and(sorted({str(m).lower() for i in held for m in (i.get("missing") or [])})) or "details"
        vals = {"name": name, "items": items, "missing": miss}
        text = (s["hold_words_3"].replace("{name}", name).replace("{items}", items).replace("{missing}", miss))
    return re.sub(r"\s+", " ", text).strip(), vals


# ── WhatsApp templates (created by API, once per business and wording) ───────

def _template_body(step: int) -> tuple:
    """(Meta body with {{1}}.., template name) from the wording in the database."""
    w = settings()[f"hold_words_{step}"]
    order = []

    def rep(m):
        f = m.group(1)
        if f not in order:
            order.append(f)
        return "{{" + str(order.index(f) + 1) + "}}"
    body = re.sub(r"\{(name|questions|reminders|items|missing)\}", rep, w)
    h = hashlib.sha1(body.encode()).hexdigest()[:6]
    return body, f"phixtra_item_reminder_{step}_{h}", order


SAMPLES = {"name": "Sam", "questions": "for the valve in your photo, which size do you need: 15 mm or 22 mm?",
           "reminders": "the valve in your photo: is it 15 mm or 22 mm?", "items": "the valve", "missing": "size"}


def template(cur, tenant_id: int, num: dict, step: int, http=None) -> tuple:
    """(name, status) of this business's reminder template for `step`, made with
    Meta now if it doesn't exist yet. status approved / pending / rejected."""
    import requests
    http = http or requests
    body, name, order = _template_body(step)
    waba = num.get("waba_id") or ""
    if not waba:
        return name, "rejected"
    cur.execute("SELECT * FROM photo_hold_templates WHERE tenant_id=%s AND waba_id=%s AND name=%s",
                (tenant_id, waba, name))
    t = cur.fetchone()
    if t and t["status"] == "pending" and t.get("meta_id") and (
            not t.get("checked_at") or t["checked_at"] < datetime.now(timezone.utc) - timedelta(minutes=10)):
        try:
            got = http.get(f"{GRAPH}/{t['meta_id']}", params={"access_token": num["access_token"],
                                                              "fields": "status,rejected_reason"}, timeout=10).json()
            st = {"APPROVED": "approved", "REJECTED": "rejected", "DISABLED": "rejected",
                  "PAUSED": "pending"}.get((got.get("status") or "").upper(), "pending")
            cur.execute("""UPDATE photo_hold_templates SET status=%s, reason=%s, checked_at=NOW()
                            WHERE tenant_id=%s AND waba_id=%s AND name=%s""",
                        (st, got.get("rejected_reason"), tenant_id, waba, name))
            return name, st
        except Exception as e:
            print("⚠️ photo_hold template check:", e)
    if t:
        if t["status"] == "pending" and t["created_at"] < datetime.now(timezone.utc) - timedelta(hours=24):
            return name, "stuck"        # Meta hasn't approved it in a day: this reminder goes another way
        return name, t["status"]
    comp = {"type": "BODY", "text": body}
    if order:
        comp["example"] = {"body_text": [[SAMPLES[f] for f in order]]}
    payload = {"name": name, "language": "en", "category": "UTILITY", "components": [comp]}
    status, reason, meta_id = "pending", None, None
    try:
        r = http.post(f"{GRAPH}/{waba}/message_templates", params={"access_token": num["access_token"]},
                      json=payload, timeout=30)
        data = r.json() if r.content else {}
        if r.status_code == 200:
            meta_id = str(data.get("id") or "")
            status = "approved" if (data.get("status") or "").upper() == "APPROVED" else "pending"
        elif r.status_code == 400:
            status = "rejected"         # Meta refused the wording itself
            reason = ((data.get("error") or {}).get("error_user_msg") or (data.get("error") or {}).get("message")
                      or "unknown reason")[:400]
        else:                           # busy, token or server problem: not recorded, tried again next time
            print(f"⚠️ photo_hold template submit {r.status_code}: {r.text[:200]}")
            return name, "pending"
    except Exception as e:
        print("⚠️ photo_hold template submit:", e)
        return name, "pending"          # not recorded: tried again next time
    cur.execute("""INSERT INTO photo_hold_templates (tenant_id, waba_id, name, step, body, fields, status, reason,
                                                     meta_id, checked_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW()) ON CONFLICT DO NOTHING""",
                (tenant_id, waba, name, step, body, ",".join(order), status, reason, meta_id))
    print(f"   [PHOTO HOLD] template {name} for tenant={tenant_id}: {status} {reason or ''}")
    return name, status


# ── sending ──────────────────────────────────────────────────────────────────

def _lead(cur, enq):
    import photo_intake as PI
    lid = PI._lead_for(cur, enq)
    if not lid:
        return None
    cur.execute("""SELECT id, contact_person, customer_name, email, assigned_key, assigned_to
                     FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s""", (lid, enq["tenant_id"]))
    return cur.fetchone()


def _email_channel(cur, tenant_id, channel_id=None):
    if channel_id:
        cur.execute("SELECT * FROM email_channels WHERE id=%s AND tenant_id=%s", (channel_id, tenant_id))
    else:
        cur.execute("""SELECT * FROM email_channels WHERE tenant_id=%s AND COALESCE(status, '') <> 'reconnect'
                        ORDER BY id LIMIT 1""", (tenant_id,))
    return cur.fetchone()


def _thread(cur, tenant_id, thread_id):
    cur.execute("SELECT * FROM email_threads WHERE id=%s AND tenant_id=%s", (thread_id, tenant_id))
    return cur.fetchone()


def _email_new(cur, tenant_id, lead, text) -> tuple:
    import email_channel as E
    from portal_routes import _decrypt_key, _encrypt_key
    to = (lead or {}).get("email") or ""
    if not to or "@" not in to:
        return False, "no email address"
    ch = _email_channel(cur, tenant_id)
    if not ch:
        return False, "no email channel connected"
    token = E._access_token(cur, ch, _decrypt_key, _encrypt_key)
    E.send_new(cur, ch, to, lead.get("contact_person") or "", "Your quotation", text, token, by=ACTOR,
               lead_id=lead.get("id"))
    return True, f"by email ({to})"


def _number(cur, tid, pnid):
    cur.execute("""SELECT id, phone_number_id, waba_id, access_token FROM wa_tenants
                    WHERE tenant_id=%s AND phone_number_id=%s AND active AND access_token IS NOT NULL""", (tid, pnid))
    return cur.fetchone()


def _send_wa(cur, enq, lead, step, text, vals, http=None) -> tuple:
    """('sent'|'wait'|'skip', why)."""
    import requests
    import auto_followups as AF
    http = http or requests
    tid = enq["tenant_id"]
    pnid, phone = enq["conv_key"][3:].split(":", 1)
    if AF.opted_out(cur, tid, phone):
        return "skip", "they asked to stop on WhatsApp"
    num = _number(cur, tid, pnid)
    if not num:
        return "skip", "the WhatsApp number isn't connected any more"
    if AF.window_open(cur, tid, phone):
        payload = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": phone,
                   "type": "text", "text": {"body": text}}
        mode = "text"
    else:
        name, st = template(cur, tid, num, min(step, 3), http=http)
        if st == "pending":
            return "wait", "waiting for WhatsApp to approve the reminder message"
        if st != "approved":
            ok, how = _email_new(cur, tid, lead, text)
            why = "WhatsApp hasn't approved the reminder message" if st == "stuck" else \
                  "WhatsApp didn't approve the reminder message"
            return ("sent", how) if ok else ("skip", why + " and " + how)
        order = _template_body(min(step, 3))[2]          # the template's {{1}}, {{2}}… in its own order
        tpl = {"name": name, "language": {"code": "en"}}
        if order:
            tpl["components"] = [{"type": "body", "parameters": [
                {"type": "text", "text": str(vals.get(f) or "-")[:1000]} for f in order]}]
        payload = {"messaging_product": "whatsapp", "to": phone, "type": "template", "template": tpl}
        mode = "template"
    r = http.post(f"{GRAPH}/{pnid}/messages", headers={"Authorization": f"Bearer {num['access_token']}"},
                  json=payload, timeout=15)
    if r.status_code != 200:
        print(f"⚠️ [PHOTO HOLD] WhatsApp {r.status_code} {r.text[:300]}")
        return "skip", "WhatsApp didn't accept the message"
    try:
        meta_id = (r.json().get("messages") or [{}])[0].get("id")
    except Exception:
        meta_id = None
    try:                               # sent: a logging problem must never send it twice
        import data_crypto
        cur.execute("SAVEPOINT hold_log")
        cur.execute("""INSERT INTO wa_message_log (tenant_id, phone_number_id, customer_phone, direction, content,
                           message_type, meta_message_id, sent_by_label)
                       VALUES (%s,%s,%s,'outbound',%s,'followup',%s,%s)""",
                    (tid, pnid, phone, data_crypto.enc(text), meta_id, ACTOR))
    except Exception as e:
        cur.execute("ROLLBACK TO SAVEPOINT hold_log")
        print("⚠️ [PHOTO HOLD] WhatsApp log:", e)
    return "sent", f"on WhatsApp ({mode})"


def send(cur, enq, lead, step, http=None) -> tuple:
    """Send touch `step` on the conversation's channel. ('sent'|'wait'|'skip', why, text)."""
    text, vals = words(step, enq["fit"], lead)
    key = enq.get("conv_key") or ""
    tid = enq["tenant_id"]
    try:
        if enq["channel"] == "whatsapp" and key.startswith("wa:"):
            res, why = _send_wa(cur, enq, lead, step, text, vals, http=http)
            return res, why, text
        if enq["channel"] == "email" and key.startswith("em:"):
            import email_channel as E
            from portal_routes import _decrypt_key, _encrypt_key
            th = _thread(cur, tid, int(key[3:]))
            ch = _email_channel(cur, tid, th["channel_id"]) if th else None
            if not th or not ch:
                return "skip", "the email conversation or mailbox is gone", text
            token = E._access_token(cur, ch, _decrypt_key, _encrypt_key)
            E.send_reply(cur, ch, th, None, text, token, by=ACTOR, keep_waiting=False)
            return "sent", "by email", text
        if enq["channel"] == "webchat" and key.startswith("wc:"):
            ok, how = _email_new(cur, tid, lead, text) if (lead or {}).get("email") else (False, "")
            if ok:
                return "sent", how, text
            import rfq_ai_send as RAS
            import email_channel as E
            ok2, why2 = RAS._post_chat(tid, key[3:], text, label=E._business_name(tid))
            return ("sent" if ok2 else "skip"), ("in the website chat" if ok2 else str(why2)), text
        return "skip", "Messenger reminders aren't sent (Meta's 24-hour rule)", text
    except Exception as e:
        # never tried again: it may already have reached the customer (no double reminders)
        cur.connection.rollback()
        print(f"⚠️ [PHOTO HOLD] send enquiry={enq['id']}:", e)
        return "skip", "couldn't send: " + str(e)[:150], text


# ── hand-over to your staff ──────────────────────────────────────────────────

def hand_over(cur, enq, lead, last_text: str) -> None:
    """After the last reminder: your AI Agent opens the conversation's hand-over
    (Inbox shows it needs your team) and alerts the deal owner (app + email,
    never WhatsApp)."""
    import data_crypto
    tid, key = enq["tenant_id"], enq.get("conv_key") or ""
    held = [i for i in (enq["fit"] or {}).get("items") or [] if i.get("state") == "held"]
    items = _and(["the " + _what(i) for i in held]) or "an item"
    miss = _and(sorted({str(m).lower() for i in held for m in (i.get("missing") or [])})) or "details"
    who = (lead or {}).get("contact_person") or (lead or {}).get("customer_name") or "A customer"
    n = int(enq.get("hold_step") or 0)
    why = (f"No answer about {items} in their photos after they said they weren't ready and a reminder 2 weeks later"
           if enq.get("hold_state") == "later" else
           f"No answer about {items} in their photos after {n} reminder{'' if n == 1 else 's'}")
    try:
        if enq["channel"] == "whatsapp" and key.startswith("wa:"):
            pnid, phone = key[3:].split(":", 1)
            # a chat your staff already took over stays theirs (takeover is never undone here)
            cur.execute("""INSERT INTO wa_handoff_state (session_id, tenant_id, customer_phone, escalated_at)
                           VALUES (%s,%s,%s,NOW()) ON CONFLICT (session_id) DO UPDATE
                           SET resolved_at=NULL, escalated_at=NOW()
                           WHERE wa_handoff_state.takeover IS NOT TRUE""",
                        (f"wa-meta-{pnid}-{phone}", tid, phone))
        elif enq["channel"] == "webchat" and key.startswith("wc:"):
            cur.execute("""INSERT INTO handoff_requests (tenant_id, session_id, visitor_message, status)
                           VALUES (%s,%s,%s,'pending')""", (tid, key[3:], data_crypto.enc(why)))
        elif enq["channel"] == "email" and key.startswith("em:"):
            cur.execute("UPDATE email_threads SET needs_reply=TRUE WHERE tenant_id=%s AND id=%s", (tid, int(key[3:])))
        cur.connection.commit()
    except Exception as e:
        cur.connection.rollback()
        print(f"⚠️ [PHOTO HOLD] Inbox hand-over enquiry={enq['id']}:", e)
    if enq.get("quote_request_id"):
        try:
            import quote_requests as QR
            c2 = get_db_connection(); k2 = c2.cursor()
            try:
                QR._event(k2, enq["quote_request_id"], f"Your AI Agent handed this over to your staff: {why}.", ACTOR)
                c2.commit()
            finally:
                k2.close(); c2.close()
        except Exception as e:
            print("⚠️ [PHOTO HOLD] hand-over event:", e)
    title = f"{who} needs your team"
    base = (os.getenv("PORTAL_BASE_URL") or "").rstrip("/")
    url = f"/pipeline/lead/{lead['id']}" if lead else "/inbox"
    first = (f"{who} said they weren't ready yet. Your AI Agent reminded them about {items} in their photos "
             "2 weeks later and got no answer." if enq.get("hold_state") == "later" else
             f"Your AI Agent reminded {who} about {items} in their photos and got no answer.")
    lines = [first,
             "Items already confirmed are on their quotation.",
             f"Please get in touch with them about the {miss}.",
             f"Last reminder: \"{last_text[:400]}\""]
    try:
        import requests
        akey = (lead or {}).get("assigned_key") or ""
        requests.post(os.getenv("WA_GATEWAY_INTERNAL_URL", "http://127.0.0.1:8001") + "/internal/push-send",
                      json={"tenant_id": int(tid),
                            "team_member_ids": [int(akey[5:])] if akey.startswith("team:") and akey[5:].isdigit() else [],
                            "include_owner": not akey.startswith("team:"),
                            "title": title[:120], "body": why[:180], "url": url, "tag": f"photo-hold-{enq['id']}"},
                      headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")}, timeout=15)
    except Exception as e:
        print("⚠️ [PHOTO HOLD] push:", e)
    try:
        import auto_followups as AF
        c3 = get_db_connection(); k3 = c3.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        try:
            AF.notify(k3, tid, "owner", f"photo-hold:{enq['id']}", title, lines,
                      lead_id=(lead or {}).get("id"), link=(base + url) if base else "")
            c3.commit()
        finally:
            k3.close(); c3.close()
    except Exception as e:
        print("⚠️ [PHOTO HOLD] email alert:", e)


def _replied_since(cur, enq, lead, since) -> bool:
    """The customer wrote on any channel since `since` (a reminder may have gone by
    email while the photos came on WhatsApp or the website chat): any reply stops."""
    tid, key = enq["tenant_id"], enq.get("conv_key") or ""
    phones = set()
    if key.startswith("wa:"):
        phones.add(key.split(":", 2)[2])
    cur.execute("SELECT whatsapp_number FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s",
                ((lead or {}).get("id") or 0, tid))
    r = cur.fetchone()
    if r and r.get("whatsapp_number"):
        phones.add(r["whatsapp_number"].lstrip("+"))
    if phones:
        cur.execute("""SELECT 1 FROM wa_message_log WHERE tenant_id=%s AND customer_phone = ANY(%s)
                          AND direction='inbound' AND created_at > %s LIMIT 1""", (tid, list(phones), since))
        if cur.fetchone():
            return True
    if lead:
        cur.execute("""SELECT 1 FROM email_messages m JOIN email_threads t ON t.id = m.thread_id
                        WHERE t.tenant_id=%s AND t.lead_id=%s AND m.direction='in' AND m.created_at > %s LIMIT 1""",
                    (tid, lead["id"], since))
        if cur.fetchone():
            return True
    return False


# ── the timer (every minute, from photo_intake.due) ──────────────────────────

def due(limit: int = 20, http=None) -> int:
    """Send each reminder that's due. Returns how many went out."""
    ensure_tables()
    import photo_intake as PI
    conn = get_db_connection(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute("""SELECT id FROM photo_enquiries WHERE hold_state IN ('active', 'later') AND hold_next_at <= NOW()
                        ORDER BY hold_next_at LIMIT %s""", (limit,))
        ids = [r["id"] for r in cur.fetchall()]
    finally:
        cur.close(); conn.close()
    sent = 0
    s = settings()
    for eid in ids:
        conn = get_db_connection(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        try:
            cur.execute("""SELECT * FROM photo_enquiries WHERE id=%s AND hold_state IN ('active', 'later')
                              AND hold_next_at <= NOW() FOR UPDATE SKIP LOCKED""", (eid,))
            enq = cur.fetchone()
            if not enq:
                conn.commit(); continue
            tid = enq["tenant_id"]
            if not PI.on_for(tid):
                conn.commit(); continue
            held = [i for i in (enq["fit"] or {}).get("items") or [] if i.get("state") == "held"]
            open_req = True
            if enq.get("quote_request_id"):
                cur.execute("SELECT status FROM quote_requests WHERE id=%s", (enq["quote_request_id"],))
                r = cur.fetchone()
                open_req = bool(r and r["status"] in ("to_quote", "quote_sent"))
            if not held or not open_req:
                cur.execute("UPDATE photo_enquiries SET hold_state='done', hold_next_at=NULL WHERE id=%s", (eid,))
                conn.commit(); continue
            now_ok = in_hours(tid)
            if now_ok > datetime.now(timezone.utc) + timedelta(minutes=1):
                cur.execute("UPDATE photo_enquiries SET hold_next_at=%s WHERE id=%s", (now_ok, eid))
                conn.commit(); continue
            # claimed first: an overlapping run (the gateway calls every minute) can't send it again
            cur.execute("UPDATE photo_enquiries SET hold_next_at=NOW() + INTERVAL '30 minutes' WHERE id=%s", (eid,))
            conn.commit()
            lead = _lead(cur, enq)
            try:
                if _replied_since(cur, enq, lead, enq.get("hold_last_at") or enq["hold_since"]):
                    cur.execute("UPDATE photo_enquiries SET hold_state='stopped', hold_next_at=NULL WHERE id=%s", (eid,))
                    conn.commit()
                    print(f"   [PHOTO HOLD] enquiry={eid}: the customer wrote, reminders stopped")
                    continue
            except Exception as e:
                conn.rollback()
                print("⚠️ [PHOTO HOLD] reply check:", e)
            last = enq["hold_state"] == "later" or enq["hold_step"] + 1 >= len(s["days"])
            step = 2 if enq["hold_state"] == "later" else enq["hold_step"] + 1
            res, why, text = send(cur, enq, lead, step if enq["hold_state"] != "later" else 2, http=http)
            if res == "wait":
                cur.execute("UPDATE photo_enquiries SET hold_next_at=NOW() + INTERVAL '1 hour' WHERE id=%s", (eid,))
                conn.commit()
                print(f"   [PHOTO HOLD] enquiry={eid} touch {step} waits: {why}")
                continue
            if res == "sent":
                sent += 1
            new_step = enq["hold_step"] + (0 if enq["hold_state"] == "later" else 1)
            if last:
                cur.execute("""UPDATE photo_enquiries SET hold_state='handed', hold_step=%s, hold_next_at=NULL,
                                      hold_last_at=NOW() WHERE id=%s""", (new_step, eid))
            else:
                nxt = working_day_start(tid, enq["hold_since"], s["days"][new_step])
                cur.execute("""UPDATE photo_enquiries SET hold_step=%s, hold_next_at=%s, hold_last_at=NOW()
                                WHERE id=%s""", (new_step, nxt, eid))
            conn.commit()
            if enq.get("quote_request_id"):
                import quote_requests as QR
                QR._event(cur, enq["quote_request_id"],
                          (f"Your AI Agent sent reminder {step if enq['hold_state'] != 'later' else 'after 2 weeks'} "
                           f"about the item on hold {why}" if res == "sent" else
                           f"Your AI Agent couldn't send reminder {step} about the item on hold: {why}"), ACTOR)
                conn.commit()
            print(f"   [PHOTO HOLD] enquiry={eid} touch {step}: {res} {why}")
            if last:
                hand_over(cur, dict(enq, hold_step=new_step), lead, text)
        except Exception as e:
            conn.rollback()
            print(f"⚠️ [PHOTO HOLD] enquiry={eid}:", e)
        finally:
            cur.close(); conn.close()
    return sent
