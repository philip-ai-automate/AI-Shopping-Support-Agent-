"""AI Agent follow-ups, part 2 (8 Dec 2026, mock-up WaucrJbDvUV47FJm8tGnr4,
plan doc NpQEv6m8iYyij6BthCQjud): finds customers who went quiet at a stage
that follows up, and your AI Agent writes each follow-up from that
customer's own conversation. Nothing is ever sent from here: every written
follow-up waits in Follow-ups › To approve until a person approves it
(user, 8 Dec 2026: always on, no switch). Sending is part 3.

One row per follow-up in sfu_items. A customer's "quiet since" (anchor) is
the latest of: their last message, the team's / AI Agent's last message (our
own follow-ups don't count), and when the deal entered the stage. Step n is
due `days[n]` days after the anchor. A reply, a team contact, a stage change
or a closed deal gives a new anchor, so open items for the old one stop.

Only businesses that saved Automatic follow-ups (sfu_settings row), on a plan
with the AI Agent, are checked. Old follow-up rules stop starting for them
(one follow-up strategy, decision 1).
"""
import datetime as _dt
import json
import os
import re

import data_crypto
import stage_followups as SF
from db import get_db_connection

KINDS = ("ai", "call", "remind", "hand", "noreach")   # "msg" (staff-sent Messenger) removed 9 Dec 2026, board 11;
                                           # "hand" = waiting for your team (sfu_handover.py, board 12)
OPEN = ("waiting", "todo")
DONE = ("approved", "sent", "rejected", "skipped", "stopped", "done", "failed")
REJECT_REASONS = ["Details are wrong", "Customer already replied", "Not the right time", "Wrong tone"]
MAX_REWRITES = 5
UNDO_MINUTES = 10
WRITES_PER_RUN = 10          # per business, per run (every 15 minutes)
LATE_START_DAYS = 14         # a 1st follow-up more than this late (e.g. just switched on): not started
FU_SENT_BY = "AI Agent follow-up"   # label part 3 puts on sent follow-ups (never counts as "us talking")
CONTACT_ACTIONS = ("call", "wa_sent", "messenger_sent", "webchat_sent", "reply_logged", "linkedin", "email_sent",
                   "demo_held", "meeting", "wa_logged", "email_logged", "meeting_logged",
                   "handover_handled")   # Mark handled (board 12): follow-ups start again from then
CHANNEL_LABEL = {"email": "Email", "whatsapp": "WhatsApp", "messenger": "Messenger", "web": "Website chat",
                 "phone": "Phone", "call": "Phone call", "meeting": "Meeting", "linkedin": "LinkedIn"}
# Board 18 (10 Dec 2026): calls and meetings your AI Agent can't see, as your team logged them.
TEAM_NOTE_KINDS = ("call", "meeting", "linkedin")
TEAM_NOTE_DAYS = 180

_ready = False


def _db():
    import psycopg2.extras
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def ensure_tables():
    global _ready
    if _ready:
        return
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("SET LOCAL lock_timeout = '5s'")
        # Board 12 (9 Dec 2026): each open customer's next follow-up date.
        cur.execute("""CREATE TABLE IF NOT EXISTS sfu_next (
                           tenant_id  INTEGER NOT NULL,
                           lead_id    INTEGER NOT NULL,
                           due_at     TIMESTAMPTZ NOT NULL,
                           stage      VARCHAR(30) NOT NULL,
                           step       SMALLINT NOT NULL,
                           tier       VARCHAR(10),
                           set_by     VARCHAR(200),
                           updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           PRIMARY KEY (tenant_id, lead_id))""")
        cur.execute("""CREATE TABLE IF NOT EXISTS sfu_items (
                           id            BIGSERIAL PRIMARY KEY,
                           tenant_id     INTEGER NOT NULL,
                           lead_id       INTEGER NOT NULL,
                           stage         VARCHAR(30) NOT NULL,
                           step          SMALLINT NOT NULL,
                           anchor        TIMESTAMPTZ NOT NULL,
                           channel       VARCHAR(20) NOT NULL,
                           kind          VARCHAR(10) NOT NULL,
                           template      BOOLEAN NOT NULL DEFAULT FALSE,
                           status        VARCHAR(12) NOT NULL,
                           subject_enc   TEXT,
                           body_enc      TEXT,
                           used          JSONB NOT NULL DEFAULT '[]'::jsonb,
                           why           TEXT NOT NULL DEFAULT '',
                           to_addr       VARCHAR(200),
                           send_at       TIMESTAMPTZ,
                           tz_name       VARCHAR(60),
                           assigned_key  VARCHAR(100),
                           rewrites      SMALLINT NOT NULL DEFAULT 0,
                           edited        BOOLEAN NOT NULL DEFAULT FALSE,
                           reject_reason VARCHAR(200),
                           stop_reason   VARCHAR(200),
                           decided_by    VARCHAR(200),
                           decided_key   VARCHAR(100),
                           decided_at    TIMESTAMPTZ,
                           prev_status   VARCHAR(12),
                           sent_at       TIMESTAMPTZ,
                           created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           UNIQUE (tenant_id, lead_id, stage, anchor, step))""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sfu_items_open ON sfu_items (tenant_id, status)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sfu_items_lead ON sfu_items (tenant_id, lead_id)")
        # Part 4 (8 Dec 2026): which chat message a sent follow-up is ('wa:<id>' / 'fb:<id>'), for the Inbox label.
        cur.execute("ALTER TABLE sfu_items ADD COLUMN IF NOT EXISTS sent_ref VARCHAR(40)")
        # 10 Dec 2026 (follow-up reports): when the customer first replied after this follow-up was sent.
        cur.execute("ALTER TABLE sfu_items ADD COLUMN IF NOT EXISTS replied_at TIMESTAMPTZ")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sfu_items_ref ON sfu_items (tenant_id, sent_ref) WHERE sent_ref IS NOT NULL")
        # After the last follow-up with no reply: once per deal, stage and quiet spell.
        cur.execute("""CREATE TABLE IF NOT EXISTS sfu_no_reply (
                           tenant_id  INTEGER NOT NULL,
                           lead_id    INTEGER NOT NULL,
                           stage      VARCHAR(30) NOT NULL,
                           anchor     TIMESTAMPTZ NOT NULL,
                           steps      SMALLINT NOT NULL,
                           moved_lost BOOLEAN NOT NULL DEFAULT FALSE,
                           at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           PRIMARY KEY (tenant_id, lead_id, stage, anchor))""")
        # Board 10 (8 Dec 2026): what's holding them up, from their own words.
        for col, typ in (("holdup", "VARCHAR(20)"), ("holdup_words_enc", "TEXT"), ("holdup_at", "TIMESTAMPTZ"),
                         ("holdup_channel", "VARCHAR(12)"), ("planned_enc", "TEXT")):
            cur.execute(f"ALTER TABLE sfu_items ADD COLUMN IF NOT EXISTS {col} {typ}")
        cur.execute("ALTER TABLE IF EXISTS sfu_plans ADD COLUMN IF NOT EXISTS moved_by VARCHAR(200)")
        # Board 10: a follow-up planned for a date the customer gave.
        cur.execute("""CREATE TABLE IF NOT EXISTS sfu_plans (
                           tenant_id  INTEGER NOT NULL,
                           lead_id    INTEGER NOT NULL,
                           stage      VARCHAR(30) NOT NULL,
                           anchor     TIMESTAMPTZ NOT NULL,
                           plan_on    DATE NOT NULL,
                           words_enc  TEXT,
                           said_at    TIMESTAMPTZ,
                           channel    VARCHAR(12),
                           created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           moved_by   VARCHAR(200),
                           PRIMARY KEY (tenant_id, lead_id))""")
        # 8 Dec 2026 (boards 8 + 9): a follow-up that can only go by email, with
        # no connected email for the deal, waits here until one is connected.
        cur.execute("""CREATE TABLE IF NOT EXISTS sfu_email_wait (
                           tenant_id    INTEGER NOT NULL,
                           lead_id      INTEGER NOT NULL,
                           assigned_key VARCHAR(40),
                           at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           PRIMARY KEY (tenant_id, lead_id))""")
        conn.commit()
        _ready = True
    except Exception as e:
        conn.rollback()
        print("⚠️ sfu_engine.ensure_tables error:", e)
    finally:
        conn.close()


def now():
    return _dt.datetime.now(_dt.timezone.utc)


# ── Which businesses ─────────────────────────────────────────────────────────

def tenants_on(cur) -> list:
    """Businesses that saved Automatic follow-ups, on a plan with the AI
    Agent (never the free plans), AI switched on, not training accounts."""
    from portal_routes import AI_OFF_FREE_PLAN_SLUGS
    cur.execute("""SELECT s.tenant_id FROM sfu_settings s
                     JOIN tenants t ON t.id = s.tenant_id AND NOT COALESCE(t.is_training, FALSE)
                     LEFT JOIN plans p ON p.id = t.plan_id
                    WHERE COALESCE(p.slug, 'free') <> ALL(%s) AND t.ai_enabled IS NOT FALSE
                    ORDER BY s.tenant_id""", (list(AI_OFF_FREE_PLAN_SLUGS) + ["free"],))
    return [r["tenant_id"] for r in cur.fetchall()]


def ai_followups_for(tenant_id: int) -> bool:
    """Board 18 (10 Dec 2026): this business has AI Agent follow-ups running
    (same rule as tenants_on: saved settings, a plan with the AI Agent, AI on)."""
    if not tenant_id:
        return False
    ensure_tables()
    SF.ensure_tables()
    from portal_routes import AI_OFF_FREE_PLAN_SLUGS
    conn, cur = _db()
    try:
        cur.execute("""SELECT s.stages FROM sfu_settings s
                         JOIN tenants t ON t.id = s.tenant_id AND NOT COALESCE(t.is_training, FALSE)
                         LEFT JOIN plans p ON p.id = t.plan_id
                        WHERE s.tenant_id=%s AND COALESCE(p.slug, 'free') <> ALL(%s) AND t.ai_enabled IS NOT FALSE""",
                    (tenant_id, list(AI_OFF_FREE_PLAN_SLUGS) + ["free"]))
        if not cur.fetchone():
            return False
    except Exception as e:
        conn.rollback()
        print("⚠️ ai_followups_for:", e)
        return False
    finally:
        cur.close(); conn.close()
    # At least one stage switched on (as the engine reads them), or nobody
    # would follow up after a logged call.
    try:
        return any((v or {}).get("on") for v in SF.settings(tenant_id)["stages"].values())
    except Exception as e:
        print("⚠️ ai_followups_for stages:", e)
        return False


def is_on(tenant_id: int) -> bool:
    """The business uses AI Agent follow-ups (so old rules no longer start)."""
    ensure_tables()
    SF.ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT 1 FROM sfu_settings WHERE tenant_id=%s", (tenant_id,))
        return bool(cur.fetchone())
    finally:
        cur.close(); conn.close()


# ── A customer's conversation, every channel ────────────────────────────────

def _chat_channel(session_id: str) -> str:
    if (session_id or "").startswith("fb-"):
        return "messenger"
    if (session_id or "").startswith("wa-"):
        return "whatsapp"
    return "web"


def fb_ids(session_id: str) -> tuple:
    """'fb-<page_id>-<psid>' (whatsapp-gateway/messenger_ai.py) → (page_id, psid)."""
    rest = (session_id or "")[3:] if (session_id or "").startswith("fb-") else ""
    page_id, _, psid = rest.partition("-")
    return (page_id, psid) if page_id and psid else ("", "")


def conversation(cur, tenant_id: int, lead: dict, phone: str = "", sessions: list = None) -> list:
    """Every message with this customer, oldest first:
    [{at, dir: 'in'|'out', by: 'customer'|'ai'|'staff'|'followup', channel, text}].
    sessions given (a chat contact with no lead yet, same_customer.py): those chats only."""
    out = []
    lead_id = (lead or {}).get("id")
    if sessions is None:
        cur.execute("""SELECT substr(source_key, 6) AS sid FROM lead_qual_sources
                        WHERE tenant_id=%s AND lead_id=%s AND source_key LIKE 'chat:%%'""", (tenant_id, lead_id))
        sessions = [r["sid"] for r in cur.fetchall()]
    # WhatsApp and Messenger come from their own logs below (every message, both ways)
    chat = [s for s in sessions if not s.startswith("wa-") and not s.startswith("fb-")]
    if chat:
        cur.execute("""SELECT session_id, role, content, created_at FROM chat_messages
                        WHERE tenant_id=%s AND session_id = ANY(%s) AND role IN ('user','assistant')
                        ORDER BY id DESC LIMIT 80""", (tenant_id, chat))
        for m in cur.fetchall():
            out.append({"at": m["created_at"], "dir": "in" if m["role"] == "user" else "out",
                        "by": "customer" if m["role"] == "user" else "ai", "channel": _chat_channel(m["session_id"]),
                        "text": data_crypto.dec(m["content"]) or ""})
        web = [s for s in chat if _chat_channel(s) == "web"]
        if web:
            cur.execute("""SELECT content, sent_by_label, created_at FROM web_chat_replies
                            WHERE tenant_id=%s AND session_id = ANY(%s) ORDER BY id DESC LIMIT 40""", (tenant_id, web))
            for m in cur.fetchall():
                out.append({"at": m["created_at"], "dir": "out", "by": "staff", "channel": "web",
                            "text": data_crypto.dec(m["content"]) or ""})
    for page_id, psid in {fb_ids(s) for s in sessions if s.startswith("fb-")}:
        if not psid:
            continue
        cur.execute("""SELECT direction, content, sent_by_label, created_at FROM fb_message_log
                        WHERE tenant_id=%s AND page_id=%s AND psid=%s ORDER BY id DESC LIMIT 60""",
                    (tenant_id, page_id, psid))
        for m in cur.fetchall():
            inbound = m["direction"] == "inbound"
            lbl = m["sent_by_label"] or ""
            by = "customer" if inbound else ("followup" if lbl == FU_SENT_BY else ("ai" if lbl in ("", "AI Agent") else "staff"))
            out.append({"at": m["created_at"], "dir": "in" if inbound else "out", "by": by, "channel": "messenger",
                        "text": data_crypto.dec(m["content"]) or ""})
    if phone:
        cur.execute("""SELECT direction, content, message_type, sent_by_label, created_at FROM wa_message_log
                        WHERE tenant_id=%s AND customer_phone=%s AND NOT COALESCE(is_historical, FALSE)
                        ORDER BY id DESC LIMIT 80""", (tenant_id, phone))
        import auto_followups as _af
        for m in cur.fetchall():
            inbound = m["direction"] == "inbound"
            lbl = m["sent_by_label"] or ""
            by = "customer" if inbound else ("followup" if lbl in (FU_SENT_BY, _af.FU_LABEL) else
                                            ("ai" if lbl in ("", "AI Agent") or m["message_type"] != "agent_reply" else "staff"))
            out.append({"at": m["created_at"], "dir": "in" if inbound else "out", "by": by, "channel": "whatsapp",
                        "text": data_crypto.dec(m["content"]) or ""})
    threads = []
    if lead_id:
        cur.execute("SELECT id FROM email_threads WHERE tenant_id=%s AND lead_id=%s", (tenant_id, lead_id))
        threads = [r["id"] for r in cur.fetchall()]
    if threads:
        cur.execute("""SELECT direction, author, sent_by, body_enc, COALESCE(sent_at, created_at) AS at, status
                         FROM email_messages WHERE tenant_id=%s AND thread_id = ANY(%s)
                        ORDER BY id DESC LIMIT 40""", (tenant_id, threads))
        for m in cur.fetchall():
            inbound = (m["direction"] or "").startswith("in")
            if not inbound and (m["status"] or "") not in ("", "sent"):
                continue          # drafts / waiting for approval / failed were never seen by the customer
            by = "customer" if inbound else ("followup" if (m["sent_by"] or "") == FU_SENT_BY else
                                            ("ai" if (m["author"] or "") == "ai" else "staff"))
            out.append({"at": m["at"], "dir": "in" if inbound else "out", "by": by, "channel": "email",
                        "text": data_crypto.dec(m["body_enc"]) or ""})
    out.sort(key=lambda m: m["at"])
    return out


# ── Where the deal is, and whether a follow-up is due ────────────────────────

_LEAD_COLS = """id, tenant_id, customer_name, contact_person, email, phone, whatsapp_number, wa_contact_id,
                stage, is_opportunity, outcome, dropped_at, created_at, opportunity_at, assigned_key, assigned_to,
                contact_channel, product_interest, quantity, delivery_country, purchase_timeline, business_type,
                deal_value, currency, qual_answers"""


def stage_key(lead: dict) -> str:
    import merchant_pipeline as _mp
    return _mp.open_stage(lead["stage"]) if lead.get("is_opportunity") else "lead"


def _stage_entered(cur, lead: dict):
    if not lead.get("is_opportunity"):
        return lead["created_at"]
    cur.execute("""SELECT max(created_at) AS t FROM merchant_pipeline_stage_history
                    WHERE lead_id=%s AND to_stage=%s""", (lead["id"], lead["stage"]))
    t = (cur.fetchone() or {}).get("t")
    return t or lead.get("opportunity_at") or lead["created_at"]


def _team_last(cur, tenant_id: int, lead_id: int):
    cur.execute("""SELECT max(created_at) AS t FROM staff_activity WHERE tenant_id=%s AND lead_id=%s
                     AND NOT COALESCE(auto, FALSE) AND action = ANY(%s)""",
                (tenant_id, lead_id, list(CONTACT_ACTIONS)))
    return (cur.fetchone() or {}).get("t")


def team_notes(cur, tenant_id: int, lead_id: int) -> list:
    """Board 18 (10 Dec 2026): what your team logged after a call, meeting or
    LinkedIn step (Log a call or meeting), as conversation lines your AI Agent
    reads. They are your team's words, never the customer's own (by='team_note')."""
    try:
        cur.execute("""SELECT kind, result, note, actor_name, created_at FROM lead_contact_notes
                        WHERE tenant_id=%s AND lead_id=%s AND kind = ANY(%s)
                          AND created_at > NOW() - make_interval(days => %s)
                        ORDER BY created_at DESC LIMIT 10""",
                    (tenant_id, lead_id, list(TEAM_NOTE_KINDS), TEAM_NOTE_DAYS))
        rows = cur.fetchall()
    except Exception as e:
        cur.connection.rollback()
        print("⚠️ sfu team notes:", e)
        return []
    out = []
    for r in rows:
        if not (r["note"] or "").strip():
            continue
        label = {"call": "a call", "meeting": "a meeting", "linkedin": "LinkedIn"}.get(r["kind"], r["kind"])
        res = (r["result"] or "").strip()          # saved as its label ("Answered")
        head = f"[After {label}" + (f", {res}" if res else "") + (f", noted by {r['actor_name']}" if r["actor_name"] else "") + "]"
        out.append({"at": r["created_at"], "dir": "out", "by": "team_note", "channel": r["kind"],
                    "text": f"{head} {r['note'].strip()}", "note": r["note"].strip()})
    return out


def situation(cur, tenant_id: int, lead: dict) -> dict:
    """Everything the engine decides from: conversation, anchor, channel."""
    import auto_followups as _af
    phone = _af.digits(lead.get("whatsapp_number"))
    if len(phone) < 8:
        phone = _af.person_whatsapp(cur, tenant_id, lead["id"], lead.get("wa_contact_id"))
    convo = conversation(cur, tenant_id, lead, phone)
    # Board 18: a logged call or meeting is part of what your AI Agent reads,
    # and the latest contact (the next follow-up counts from it).
    notes = team_notes(cur, tenant_id, lead["id"])
    if notes:
        convo = sorted(convo + notes, key=lambda m: m["at"])
    talk = [m for m in convo if m["by"] != "followup"]
    last_in = max((m["at"] for m in talk if m["dir"] == "in"), default=None)
    last_out = max((m["at"] for m in talk if m["dir"] == "out"), default=None)
    team = _team_last(cur, tenant_id, lead["id"])
    entered = _stage_entered(cur, lead)
    anchor = max(t for t in (last_in, last_out, team, entered) if t)
    waiting_on_us = bool(last_in and last_in >= anchor and last_in > max(t for t in (last_out, team, entered) if t))
    last_in_by = {}
    for m in convo:
        if m["dir"] == "in":
            last_in_by[m["channel"]] = m["at"]
    staff_last = max((t for t in [team] + [m["at"] for m in talk if m["by"] in ("staff", "team_note")] if t), default=None)
    return {"phone": phone, "convo": convo, "anchor": anchor, "last_in": last_in, "last_in_by": last_in_by,
            "waiting_on_us": waiting_on_us, "entered": entered, "staff_last": staff_last,
            "talked": bool(last_in or last_out or team)}


def pick_channel(cur, tenant_id: int, lead: dict, sit: dict, no_email: bool = False) -> tuple:
    """(channel, kind, template, why_words) on the customer's own channel
    (decision 2); None when there is no way to reach them. no_email: there
    is no connected email for this deal, so not by email."""
    t = now()
    # 9 Dec 2026 (user): a call only when phone is the only way to reach them.
    # "Prefers a call" with an email on file still goes by email.
    if (lead.get("contact_channel") or "").lower() in ("call", "phone") and not lead.get("email"):
        if lead.get("phone") or sit["phone"]:
            return "phone", "call", False, "prefers a phone call and gave no email"
    # Board 11 (9 Dec 2026): no Meta templates and no staff sends on Messenger.
    # With the customer's email, follow-ups go by email (WhatsApp only inside
    # its 24 hours). Without it: WhatsApp → a call job after 24 hours (we have
    # the number); Messenger → one follow-up inside 24 hours, then wait.
    has_email = bool(lead.get("email")) and not no_email
    order = sorted(sit["last_in_by"].items(), key=lambda kv: kv[1], reverse=True)
    for ch, at in order:
        if ch == "whatsapp" and sit["phone"]:
            import auto_followups as _af
            if not _af.opted_out(cur, tenant_id, sit["phone"]) and t - at < _dt.timedelta(hours=23, minutes=55):
                return "whatsapp", "ai", False, "free: inside WhatsApp's 24 hours"
            if has_email:
                return "email", "ai", False, "WhatsApp's 24 hours have passed, so by email"
            return "phone", "call", False, "WhatsApp's 24 hours have passed and there is no email, so call them"
        if ch == "messenger":
            if has_email:
                return "email", "ai", False, "they gave their email, so by email"
            sent = any(m["by"] == "followup" and m["channel"] == "messenger" and m["at"] > at for m in sit["convo"])
            if not sent and t - at < _dt.timedelta(hours=23):
                return "messenger", "ai", False, "inside Messenger's 24 hours (one follow-up only, no email given)"
            continue
        if ch == "email" and has_email:
            return "email", "ai", False, ""
        # Website chat: the visitor has gone, so the next channel they gave us.
    if has_email:
        return "email", "ai", False, ""
    if lead.get("phone") or sit["phone"]:
        return "phone", "call", False, "no email, only a phone number, so call them"
    return None


def _facts(lead: dict, qlabels: dict = None) -> list:
    """The customer's needs, in words (never internal question codes)."""
    f = []
    if lead.get("product_interest"):
        f.append(f"Interested in: {lead['product_interest']}")
    if lead.get("quantity"):
        f.append(f"Quantity: {lead['quantity']}")
    if lead.get("delivery_country"):
        f.append(f"Delivery to: {lead['delivery_country']}")
    if lead.get("purchase_timeline"):
        f.append(f"When they want it: {lead['purchase_timeline']}")
    if lead.get("business_type"):
        f.append(f"Type of business: {lead['business_type']}")
    answers = lead.get("qual_answers") or {}
    if isinstance(answers, str):
        try:
            answers = json.loads(answers)
        except ValueError:
            answers = {}
    for k, v in (answers.items() if isinstance(answers, dict) else []):
        a = (v or {}).get("answer") if isinstance(v, dict) else v
        label = (qlabels or {}).get(k)
        if a and label:
            f.append(f"{label}: {a}"[:200])
    return f[:12]


def _known(tenant_id: int, lead: dict, stage: str) -> tuple:
    """(known list, quote {"words", "summary"} or None) — quotes only at quote stages."""
    quote = None
    if stage in SF.QUOTE_STAGES:
        try:
            import quote_requests
            quote = quote_requests.summary_for_lead(tenant_id, lead["id"])
        except Exception as e:
            print("⚠️ sfu quote context:", e)
    return [], quote


def _staff_notes(cur, tenant_id: int, stage: str) -> list:
    """What staff taught the AI Agent: recent reject reasons and edits here."""
    cur.execute("""SELECT reject_reason FROM sfu_items WHERE tenant_id=%s AND stage=%s AND status='rejected'
                     AND reject_reason IS NOT NULL ORDER BY decided_at DESC LIMIT 6""", (tenant_id, stage))
    notes = []
    for r in cur.fetchall():
        notes.append("Staff rejected a recent follow-up because: " + r["reject_reason"].lower())
    return notes[:6]


def _sender(lead: dict) -> str:
    return (lead.get("assigned_to") or "").split(" ")[0]


def _send_time(tenant_id: int, phone: str, settings_cache: dict) -> tuple:
    """(send_at utc, tz name) inside the business's sending hours, in the
    customer's time zone when it can be told."""
    import auto_followups as _af
    s = settings_cache.get(tenant_id)
    if s is None:
        s = settings_cache[tenant_id] = _af.get_settings(tenant_id)
    ok, at = _af.sending_time(s, phone or "")
    tz = _af.customer_tz(phone, s["business_tz"]) if s.get("tz_mode") == "customer" else s["business_tz"]
    return at, tz


def _why(lead: dict, stage_name: str, sit: dict, step: int, chan_why: str, quote: str) -> str:
    first = (lead.get("contact_person") or lead.get("customer_name") or "This customer").split(" ")[0]
    days = max(0, (now() - sit["anchor"]).days)
    since = "today" if days == 0 else ("1 day" if days == 1 else f"{days} days")
    asked = lead.get("product_interest")
    last_ch = max(sit["last_in_by"].items(), key=lambda kv: kv[1])[0] if sit["last_in_by"] else ""
    if step == 0 and asked and last_ch:
        s = f"{first} asked about {asked} on {CHANNEL_LABEL.get(last_ch, last_ch)} and has not replied for {since}."
    elif quote:
        s = f"{first} has the {quote.split(',')[0]}. No reply for {since}."
    else:
        s = f"{first} has been quiet for {since} at {stage_name}."
    if chan_why:
        s += " " + chan_why[0].upper() + chan_why[1:] + "."
    return s[:500]


PLAN_MAX_DAYS = 183     # a customer's date more than 6 months away is not used


def _norm(t: str) -> str:
    """Lower case, apostrophes dropped, other punctuation and spaces → one space."""
    t = re.sub(r"[\u2018\u2019'`]", "", (t or "").lower())
    return re.sub(r"[\W_]+", " ", t).strip()


def said_by_customer(sit: dict, words: str):
    """The customer's own message these words come from, or None. Board 10:
    a reason or a date is only used when the customer really wrote it."""
    w = _norm(words)
    if len(w) < 6:
        return None
    for m in reversed(sit.get("convo") or []):
        if m.get("by") == "customer" and m.get("text") and w in _norm(m["text"]):
            return m
    return None


def said_in_team_note(sit: dict, words: str):
    """Board 18: your team's note of a call or meeting these words come from,
    or None. Only used for WHEN to follow up (a date the customer gave on the
    call), never for what's holding them up or moving the customer."""
    w = _norm(words)
    if len(w) < 6:
        return None
    for m in reversed(sit.get("convo") or []):
        if m.get("by") == "team_note" and m.get("note") and w in _norm(m["note"]):
            return m
    return None


def _fact_check(tenant_id: int, body: str, sit: dict, quote) -> list:
    """Guardrail (10 Dec 2026): the follow-up checked against the business's
    own information, like every chat reply. → problems ([] = fine or check down)."""
    try:
        import requests
        biz_said = [f"Quote sent: {quote.get('words')}" for _ in [0] if quote and quote.get("words")]
        biz_said += [(m["text"] or "")[:600] for m in sit["convo"][-30:] if m["text"] and m["by"] != "customer"]
        cust = [(m["text"] or "")[:600] for m in sit["convo"][-30:] if m["text"] and m["by"] == "customer"]
        r = requests.post(os.getenv("AI_BACKEND_URL", "http://127.0.0.1:8000").rstrip("/") + "/guardrail/check",
                          json={"tenant_id": int(tenant_id), "text": body, "business_said": "\n".join(biz_said),
                                "customer_said": "\n".join(cust)},
                          headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")}, timeout=60)
        return (r.json() or {}).get("problems") or [] if r.ok else []
    except Exception as e:
        print("⚠️ follow-up fact check:", e)
        return []


def _write(cur, tenant_id: int, lead: dict, stage: str, step: int, channel: str, sit: dict, names: dict,
           guides: dict, biz: dict, planned: str = "", no_plan: bool = False, ask: str = "", _fix: list = None) -> dict:
    """Your AI Agent writes it (nothing is sent). What it says is holding the
    customer up, and any date they gave, are kept only when the customer's own
    words are in the conversation (board 10)."""
    first = (lead.get("contact_person") or "").split(" ")[0] or None
    _, quote = _known(tenant_id, lead, stage)
    who = {"customer": "Customer", "ai": "AI Agent", "staff": "Staff", "followup": "Follow-up",
           "team_note": "Team's note of a call or meeting (not the customer's own writing)"}
    cust = {"name": first or "", "facts": _facts(lead, biz.get("qlabels")), "quote": quote,
            "temperature": sit.get("temperature") or "",
            "conversation": [(who[m["by"]], (m["text"] or "")[:600]) for m in sit["convo"][-30:] if m["text"]]}
    cur.execute("""SELECT body_enc FROM sfu_items WHERE tenant_id=%s AND lead_id=%s AND stage=%s AND anchor=%s
                     AND status IN ('approved','sent') ORDER BY step""", (tenant_id, lead["id"], stage, sit["anchor"]))
    earlier = [data_crypto.dec(r["body_enc"]) or "" for r in cur.fetchall()]
    import sfu_handover as HO
    rules = HO.active_rules(cur, tenant_id)
    w = SF.write((guides.get(stage) or {}).get("note") or "", stage, names.get(stage, stage), step,
                 "whatsapp" if channel == "whatsapp" else channel, cust,
                 {"name": biz.get("name"), "sender": _sender(lead), "about": biz.get("about"),
                  "offers": biz.get("offers")}, earlier=earlier, language=biz.get("language") or "",
                 staff_notes=(["The fact check found this in your last draft; fix it (leave out anything not in the "
                               "business's information, or say a member of staff will confirm it): " + p["why"]
                               for p in (_fix or [])][:4] + _staff_notes(cur, tenant_id, stage)),
                 planned=planned, handoff_rules=rules, ask=ask)
    # Board 12: a Handoff Rule fits the customer's own words (said since the
    # team / AI Agent last wrote) → hand over instead of following up.
    w["handoff_msg"] = None
    rule = next((r for r in rules if _norm(r) == _norm(w.get("handoff_rule"))), "") if w.get("handoff_rule") else ""
    if rule:
        hm = said_by_customer(sit, w.get("handoff_words"))
        # Only the team (a person, or a follow-up already sent) deals with it;
        # the AI Agent's own chat answer doesn't.
        last_out = max([m["at"] for m in sit["convo"] if m["dir"] == "out" and m["by"] in ("staff", "followup")]
                       + ([sit["staff_last"]] if sit.get("staff_last") else []), default=None)
        if hm and (not last_out or hm["at"] >= last_out - _dt.timedelta(minutes=1)):
            w["handoff_rule"], w["handoff_msg"] = rule, hm
    if not w.get("used"):
        w["used"] = cust["facts"][:5]
    # The quote summary comes from the quote itself, never from the AI Agent.
    mark = "[QUOTE SUMMARY]"
    body = re.sub(r"\[\s*quote[\s_]*summary\s*\]", mark, w.get("body") or "", flags=re.I)
    if quote and quote.get("summary") and w.get("quote_summary"):
        if mark in body:
            body = body.replace(mark, quote["summary"], 1)
        else:   # no place marked: before the sign-off (the last paragraph)
            paras = body.rstrip().split("\n\n")
            body = "\n\n".join(paras[:-1] + [quote["summary"], paras[-1]] if len(paras) > 1 else paras + [quote["summary"]])
    w["body"] = re.sub(r"\n{3,}", "\n\n", "\n".join(ln.replace(mark, "").rstrip() if ln.strip() != mark else ""
                                                        for ln in body.split("\n"))).strip()
    # What's holding them up: only with the customer's own words.
    m = said_by_customer(sit, w.get("holdup_words")) if w.get("holdup") in dict(SF.HOLDUPS) else None
    w["holdup"] = w["holdup"] if m else ""
    w["holdup_words"] = w.get("holdup_words") if m else ""
    w["holdup_msg"] = m
    # A date the customer gave: their own words, in the future, within 6 months.
    w["plan"] = None
    if w.get("date") and not planned and not no_plan:
        dm = said_by_customer(sit, w.get("date_words")) or said_in_team_note(sit, w.get("date_words"))
        try:
            d = _dt.date.fromisoformat(w["date"])
        except ValueError:
            d = None
        today = now().date()
        if dm and d and today < d <= today + _dt.timedelta(days=PLAN_MAX_DAYS):
            w["plan"] = {"on": d + _dt.timedelta(days=1), "words": w["date_words"], "msg": dm}
    # The fact check (guardrail, 10 Dec 2026): problems → written again once;
    # still problems → the card tells the person approving what to check.
    w["check_note"] = ""
    if w.get("body") and not w.get("handoff_msg") and not w.get("plan"):
        probs = _fact_check(tenant_id, w["body"], sit, quote)
        if probs and _fix is None:
            return _write(cur, tenant_id, lead, stage, step, channel, sit, names, guides, biz, planned=planned,
                          no_plan=no_plan, ask=ask, _fix=probs)
        if probs:
            w["check_note"] = ("Check before approving: " + " ".join(p["why"] for p in probs[:2]))[:300]
    return w


def _plan(cur, tenant_id: int, lead_id: int, stage: str, anchor):
    """The planned date for this deal's follow-up, if it still fits (same stage,
    and the customer hasn't written since)."""
    cur.execute("SELECT * FROM sfu_plans WHERE tenant_id=%s AND lead_id=%s", (tenant_id, lead_id))
    p = cur.fetchone()
    if p and (p["stage"] != stage or p["anchor"] != anchor):
        cur.execute("DELETE FROM sfu_plans WHERE tenant_id=%s AND lead_id=%s", (tenant_id, lead_id))
        return None
    return p


def _note_replies(cur, tenant_id: int, lead_id: int, convo: list) -> None:
    """Follow-up reports (10 Dec 2026): a sent follow-up counts as replied when the
    customer's first message after it arrives (any channel). Saved once."""
    cur.execute("""SELECT id, sent_at FROM sfu_items WHERE tenant_id=%s AND lead_id=%s AND status='sent'
                     AND sent_at IS NOT NULL AND replied_at IS NULL""", (tenant_id, lead_id))
    for it in cur.fetchall():
        first = min((m["at"] for m in convo or [] if m["by"] == "customer" and m["at"] > it["sent_at"]), default=None)
        if first:
            cur.execute("UPDATE sfu_items SET replied_at=%s WHERE id=%s AND replied_at IS NULL", (first, it["id"]))


def _stop_old(cur, tenant_id: int, lead: dict, stage: str, anchor, closed: bool) -> int:
    """Open items that no longer fit (new reply, stage change, deal closed)."""
    cur.execute("""SELECT id, stage, anchor, kind FROM sfu_items WHERE tenant_id=%s AND lead_id=%s AND status IN ('waiting','todo')""",
                (tenant_id, lead["id"]))
    n = 0
    for it in cur.fetchall():
        reason = None
        if it["kind"] == "hand" and not closed:
            continue      # waiting for your team: only a reply / Mark handled ends it (sfu_handover.py)
        if closed:
            reason = "The opportunity was closed"
        elif it["stage"] != stage:
            reason = "The opportunity moved to another step"
        elif anchor and it["anchor"] != anchor:
            reason = "They replied or your team got in touch"
        if reason:
            cur.execute("""UPDATE sfu_items SET status='stopped', stop_reason=%s, updated_at=NOW()
                            WHERE id=%s AND status IN ('waiting','todo')""", (reason, it["id"]))
            n += cur.rowcount
    return n


def check_lead(cur, tenant_id: int, lead: dict, s: dict, names: dict, guides: dict, biz: dict,
               cache: dict, write_budget: list) -> str:
    """Board 12 (9 Dec 2026): every open customer has a next follow-up date.
    Your AI Agent works it out (_check_lead); a date a person chose replaces
    it. Saved in sfu_next for Follow-ups › Upcoming."""
    lead.pop("_next", None)
    out = _check_lead(cur, tenant_id, lead, s, names, guides, biz, cache, write_budget)
    try:
        nx = lead.get("_next")
        if nx:
            cur.execute("""INSERT INTO sfu_next (tenant_id, lead_id, due_at, stage, step, tier, set_by, updated_at)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,NOW())
                           ON CONFLICT (tenant_id, lead_id) DO UPDATE SET due_at=EXCLUDED.due_at, stage=EXCLUDED.stage,
                               step=EXCLUDED.step, tier=EXCLUDED.tier, set_by=EXCLUDED.set_by, updated_at=NOW()""",
                        (tenant_id, lead["id"], nx["due"], nx["stage"], nx["step"], nx.get("tier"), nx.get("by")))
        else:
            cur.execute("DELETE FROM sfu_next WHERE tenant_id=%s AND lead_id=%s", (tenant_id, lead["id"]))
    except Exception as e:
        print(f"⚠️ sfu_next t{tenant_id} lead {lead['id']}:", e)
    return out


def _quote_open(cur, tenant_id: int, lead_id: int) -> bool:
    """A quote request for this customer that hasn't been sent yet."""
    try:
        cur.execute("""SELECT 1 FROM quote_requests WHERE tenant_id=%s AND lead_id=%s AND status='to_quote' LIMIT 1""",
                    (tenant_id, lead_id))
        return cur.fetchone() is not None
    except Exception:
        cur.connection.rollback()
        return False


def human_date(cur, tenant_id: int, lead_id: int):
    """The open follow-up date a person chose (lead page, Reschedule, Log what
    happened), or None. Automatic defaults (3 working days after a contact) and
    the AI's own dates don't count."""
    cur.execute("""SELECT id, due_date, set_by_name FROM lead_followups
                    WHERE tenant_id=%s AND lead_id=%s AND done_at IS NULL AND cancelled_at IS NULL
                      AND NOT auto AND COALESCE(set_by_name,'') NOT IN ('AI', 'Your AI Agent')
                    ORDER BY id DESC LIMIT 1""", (tenant_id, lead_id))
    return cur.fetchone()


def _check_lead(cur, tenant_id: int, lead: dict, s: dict, names: dict, guides: dict, biz: dict,
                cache: dict, write_budget: list) -> str:
    """One deal: stop what no longer fits, then add the next follow-up if
    it is due. Returns what happened (for tests / logs)."""
    closed = bool(lead.get("dropped_at") or lead.get("outcome") or lead.get("stage") == "won")
    stage = stage_key(lead)
    conf = s["stages"].get(stage) or {}
    # A quotation out with them: its own reminders, covered by its approval
    # (26 Dec 2026, quote_reminders.py). "Marked lost" works with these off too.
    import quote_reminders as QM
    quote_out = QM.current(cur, tenant_id, lead["id"]) if stage == "proposal_sent" and not closed else None
    if closed or (not conf.get("on") and not quote_out):
        _stop_old(cur, tenant_id, lead, stage, None, True if closed else False)
        if not closed:
            cur.execute("""UPDATE sfu_items SET status='stopped', stop_reason='Follow-ups are off for this stage',
                               updated_at=NOW() WHERE tenant_id=%s AND lead_id=%s AND status IN ('waiting','todo')""",
                        (tenant_id, lead["id"]))
        return "closed" if closed else "stage off"
    if stage == "qualified" and _quote_open(cur, tenant_id, lead["id"]):
        # Board 14 (9 Dec 2026): no follow-ups while the quote is being prepared;
        # the draft waits in Follow-ups › To approve. They start once it's sent.
        cur.execute("""UPDATE sfu_items SET status='stopped', stop_reason='Quote requested: the quote is being prepared',
                           updated_at=NOW() WHERE tenant_id=%s AND lead_id=%s AND status IN ('waiting','todo')
                           AND kind='ai' AND step >= 0""", (tenant_id, lead["id"]))
        return "quote requested: no follow-ups"
    sit = situation(cur, tenant_id, lead)
    _note_replies(cur, tenant_id, lead["id"], sit["convo"])
    if stage == "due_again":
        return _order_again(cur, tenant_id, lead, sit, conf)
    remind = stage in SF.REMIND_ONLY
    if remind:
        # "No one has contacted them yet": counted from when it reached the
        # stage, and never once someone on the team has been in touch.
        sit["anchor"] = sit["entered"]
    _stop_old(cur, tenant_id, lead, stage, sit["anchor"], False)
    if not remind:
        import sfu_send
        sfu_send.refresh_open(cur, tenant_id, lead, sit)
    # Board 12 (9 Dec 2026): a customer handed over to a person gets no
    # follow-ups until someone on the team replies or marks it handled.
    import sfu_handover as HO
    if HO.check(cur, tenant_id, lead, stage, sit):
        cur.execute("""UPDATE sfu_items SET status='stopped', stop_reason='Handed over to your team', updated_at=NOW()
                        WHERE tenant_id=%s AND lead_id=%s AND status IN ('waiting','todo') AND kind <> 'hand'""",
                    (tenant_id, lead["id"]))
        return "waiting for your team"
    if remind:
        if sit["staff_last"] and sit["staff_last"] >= sit["entered"]:
            return "your team already contacted them"
    else:
        if sit["waiting_on_us"]:
            return "customer is waiting for your reply"
        if not sit["talked"] and not lead.get("is_opportunity"):
            # Imported / typed-in leads who never wrote to you: that would be
            # cold outreach, not a follow-up.
            return "no conversation yet"
    if quote_out:
        return QM.check(cur, tenant_id, lead, sit, conf, quote_out, cache)
    cur.execute("""SELECT id, step, status, COALESCE(decided_at, created_at) AS at, sent_at FROM sfu_items
                    WHERE tenant_id=%s AND lead_id=%s AND stage=%s AND anchor=%s AND kind <> 'hand' AND step >= 0 ORDER BY step""",
                (tenant_id, lead["id"], stage, sit["anchor"]))
    have = cur.fetchall()
    if any(h["status"] in OPEN for h in have):
        return "one is already waiting"
    step = len(have)
    days = conf.get("days") or [1, 3, 7]
    if lead.get("old_record") and have and not remind:
        import sfu_temp as _ST0
        if _too_late(lead, have, _ST0.days_for(_ST0.current(cur, tenant_id, lead), days),
                     _plan(cur, tenant_id, lead["id"], stage, sit["anchor"]), human_date(cur, tenant_id, lead["id"]),
                     _today(tenant_id)):
            return "quiet too long to start now"
    # Board 15 (9 Dec 2026): pace and tone follow Hot / Warm / Cold; no reply to
    # the last follow-up by the time the next one is due moves them down a level.
    import sfu_temp as ST
    tier = ST.current(cur, tenant_id, lead)
    if step and not remind and have[-1]["status"] == "sent" and have[-1]["sent_at"] and step < len(days):
        replied = any(m["by"] == "customer" and m["at"] > have[-1]["sent_at"] for m in sit["convo"])
        tdays = ST.days_for(tier, days)
        if not replied and now() >= have[-1]["at"] + _dt.timedelta(days=tdays[step] - tdays[step - 1]):
            tier = ST.cool_no_reply(cur, tenant_id, lead, have[-1]["id"])
    sit["temperature"] = tier
    days = ST.days_for(tier, days) if not remind else days
    if step >= len(days):
        return _after_last(cur, tenant_id, lead, stage, sit, have, days, s, names)
    plan = _plan(cur, tenant_id, lead["id"], stage, sit["anchor"]) if not remind else None
    nxt = {"stage": stage, "step": step, "tier": tier, "by": "ai"}
    if plan and now().date() < plan["plan_on"]:
        lead["_next"] = dict(nxt, due=_day_start(plan["plan_on"], tenant_id), by="customer")
        return f"planned for {plan['plan_on'].isoformat()}"
    hd = human_date(cur, tenant_id, lead["id"]) if not remind else None
    if hd and _today(tenant_id) < hd["due_date"]:
        lead["_next"] = dict(nxt, due=_day_start(hd["due_date"], tenant_id), by=hd["set_by_name"] or "your team")
        return f"date set by {hd['set_by_name'] or 'your team'}"
    if lead.get("old_record"):
        # Back in the checks after 90 days: a date that passed long ago is not acted on now.
        lim = _today(tenant_id) - _dt.timedelta(days=OLD_LATE_DAYS)
        if plan and plan["plan_on"] < lim:
            plan = None
        if hd and hd["due_date"] < lim:
            hd = None
    due = sit["anchor"] + _dt.timedelta(days=days[step])
    if plan or hd:
        due = now()          # the customer's (or your team's) date has come
    elif step:
        # Keep the gap between follow-ups, counted from the last one.
        due = max(due, have[-1]["at"] + _dt.timedelta(days=days[step] - days[step - 1]))
    elif now() - due > _dt.timedelta(days=OLD_LATE_DAYS if lead.get("old_record") else LATE_START_DAYS):
        return "quiet too long to start now"
    if step == 0 and not plan and not remind and not lead.get("email"):
        # Board 11: a Messenger customer with no email gets one follow-up, and
        # only inside Meta's 24 hours, so it is written 20 hours after they wrote.
        m_at = sit["last_in_by"].get("messenger")
        if m_at and m_at == max(sit["last_in_by"].values()):
            due = min(due, m_at + _dt.timedelta(hours=MESSENGER_FIRST_HOURS))
    if now() < due:
        lead["_next"] = dict(nxt, due=due)
        return "not due yet"
    if remind:
        chan = ("phone", "remind", False, "")
        if lead.get("email"):
            chan = ("email", "remind", False, "")
    else:
        chan = pick_channel(cur, tenant_id, lead, sit)
        if chan and chan[0] == "email" and not _email_ok(cur, tenant_id, lead):
            # Email only through a connected email (never PhiXtra's): WhatsApp/Messenger
            # if open, else wait for the email to be connected. Never a call task
            # for a customer we have an email for (9 Dec 2026, user).
            other = pick_channel(cur, tenant_id, lead, sit, no_email=True)
            if not other or other[0] == "phone":
                return _email_wait(cur, tenant_id, lead)
            chan = other[:3] + (NO_EMAIL_WHY + (", so call them" if other[0] == "phone" else
                                                ", so on " + {"whatsapp": "WhatsApp", "messenger": "Messenger"}.get(other[0], other[0])),)
    if not chan:
        # Board 12: shown once in Needs your team, nothing more anyone can do.
        cur.execute("""INSERT INTO sfu_items (tenant_id, lead_id, stage, step, anchor, channel, kind, status, why, assigned_key)
                       VALUES (%s,%s,%s,-2,%s,'web','noreach','todo',%s,%s)
                       ON CONFLICT (tenant_id, lead_id, stage, anchor, step) DO NOTHING""",
                    (tenant_id, lead["id"], stage, sit["anchor"], "No email or phone number, so no follow-up is possible",
                     lead.get("assigned_key")))
        return "no way to reach them"
    _email_unwait(cur, tenant_id, lead["id"])
    channel, kind, template, chan_why = chan
    _, quote = _known(tenant_id, lead, stage)
    why = _why(lead, names.get(stage, stage), sit, step, chan_why, (quote or {}).get("words") or "")
    subject = body = planned = ""
    used = _facts(lead, biz.get("qlabels"))[:5]
    if kind == "ai":
        if write_budget[0] <= 0:
            return "write later (limit this run)"
        write_budget[0] -= 1
        planned = (data_crypto.dec(plan["words_enc"]) or "") if plan else ""
        w = _write(cur, tenant_id, lead, stage, step, channel, sit, names, guides, biz, planned=planned or "")
        if w.get("handoff_msg"):
            import sfu_handover as HO
            HO.hand_over(cur, tenant_id, lead, stage, sit, w["handoff_rule"], w["handoff_msg"])
            return "handed over to your team"
        subject, body, used = w["subject"], w["body"], w["used"]
        if w.get("plan"):
            # The customer gave a date: follow up the day after it instead (board 10).
            pl = w["plan"]
            cur.execute("""INSERT INTO sfu_plans (tenant_id, lead_id, stage, anchor, plan_on, words_enc, said_at, channel)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                           ON CONFLICT (tenant_id, lead_id) DO UPDATE SET stage=EXCLUDED.stage, anchor=EXCLUDED.anchor,
                               plan_on=EXCLUDED.plan_on, words_enc=EXCLUDED.words_enc, said_at=EXCLUDED.said_at,
                               channel=EXCLUDED.channel, created_at=NOW()""",
                        (tenant_id, lead["id"], stage, sit["anchor"], pl["on"], data_crypto.enc(pl["words"]),
                         pl["msg"].get("at"), pl["msg"].get("channel")))
            return f"planned for {pl['on'].isoformat()}"
        if not body:
            return "the AI Agent could not write it"
        if plan:
            why = (why + f" Planned for the date {(lead.get('contact_person') or 'the customer').split(' ')[0]} gave: "
                   f"\"{planned}\"")[:500]
        if w.get("check_note"):
            why = ((why + " ") if why else "") + w["check_note"]
            why = why[-500:] if len(why) > 500 else why
    elif kind == "remind":
        why = (f"{names.get(stage, stage)}: no one has contacted "
               f"{(lead.get('contact_person') or lead.get('customer_name') or 'them').split(' ')[0]} yet.")
        body = "; ".join(_facts(lead, biz.get("qlabels"))[:4])
    else:
        body = "; ".join(_facts(lead, biz.get("qlabels"))[:4])
    hw = w if kind == "ai" else {}
    hm = hw.get("holdup_msg") or {}
    send_at, tz = _send_time(tenant_id, sit["phone"], cache)
    to_addr = lead.get("email") if channel == "email" else (sit["phone"] if channel == "whatsapp" else
                                                           (lead.get("phone") or sit["phone"]) if channel == "phone" else None)
    if kind == "remind" and channel == "phone":
        to_addr = lead.get("phone") or sit["phone"] or None
    cur.execute("""INSERT INTO sfu_items (tenant_id, lead_id, stage, step, anchor, channel, kind, template, status,
                                          subject_enc, body_enc, used, why, to_addr, send_at, tz_name, assigned_key,
                                          holdup, holdup_words_enc, holdup_at, holdup_channel, planned_enc)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (tenant_id, lead_id, stage, anchor, step) DO NOTHING RETURNING id""",
                (tenant_id, lead["id"], stage, step, sit["anchor"], channel, kind, template,
                 "waiting" if kind == "ai" else "todo", data_crypto.enc(subject) if subject else None,
                 data_crypto.enc(body) if body else None, json.dumps(used), why, (to_addr or None),
                 send_at, tz, lead.get("assigned_key"), hw.get("holdup") or None,
                 data_crypto.enc(hw["holdup_words"]) if hw.get("holdup_words") else None,
                 hm.get("at"), hm.get("channel"),
                 data_crypto.enc(planned) if (plan and kind == "ai" and planned) else None))
    added = cur.fetchone()
    if added and plan:
        cur.execute("DELETE FROM sfu_plans WHERE tenant_id=%s AND lead_id=%s", (tenant_id, lead["id"]))
    if added and hd:
        # Your team's date has come and your AI Agent has written the follow-up for it.
        cur.execute("""UPDATE lead_followups SET done_at=NOW(), done_by_key='system:followup', done_by_name='Your AI Agent',
                              done_action='ai_followup' WHERE id=%s AND done_at IS NULL""", (hd["id"],))
    return "added" if added else "already added"


def _today(tenant_id: int) -> _dt.date:
    import lead_followups as _lf
    return _lf._today(tenant_id)


def _day_start(d: _dt.date, tenant_id: int) -> _dt.datetime:
    """9am on that day in the business's time zone (the date's time to show)."""
    import team_performance as _tp
    tz = _tp.tz_for(tenant_id)
    return _dt.datetime(d.year, d.month, d.day, 9, 0, tzinfo=tz).astimezone(_dt.timezone.utc)


ASK_STEP = -3     # sfu_items.step for a question your AI Agent asks to be sure (board 13)


def ask_customer(tenant_id: int, lead_id: int, question: str, why: str) -> str:
    """Board 13 (9 Dec 2026): your AI Agent isn't sure (did they accept the
    quote?), so it asks the customer: a short message your team approves in
    Follow-ups › To approve. Never Check these, never a hand-over."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute(f"SELECT {_LEAD_COLS} FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s", (lead_id, tenant_id))
        lead = cur.fetchone()
        if not lead or lead.get("dropped_at") or lead.get("outcome"):
            return "closed"
        cur.execute("""SELECT 1 FROM sfu_items WHERE tenant_id=%s AND lead_id=%s AND step=%s
                         AND status IN ('waiting','approved')""", (tenant_id, lead_id, ASK_STEP))
        if cur.fetchone():
            return "already asking"
        stage = stage_key(lead)
        sit = situation(cur, tenant_id, lead)
        chan = pick_channel(cur, tenant_id, lead, sit)
        if chan and chan[0] == "email" and not _email_ok(cur, tenant_id, lead):
            chan = pick_channel(cur, tenant_id, lead, sit, no_email=True)
        if not chan or chan[1] != "ai":
            return "no way to ask"
        channel = chan[0]
        s = SF.settings(tenant_id)
        w = _write(cur, tenant_id, lead, stage, 0, channel, sit, SF.stage_names(tenant_id), SF.guides(tenant_id, s),
                   business(tenant_id), no_plan=True, ask=question)
        if not w.get("body"):
            return "the AI Agent could not write it"
        send_at, tz = _send_time(tenant_id, sit["phone"], {})
        to_addr = lead.get("email") if channel == "email" else (sit["phone"] if channel == "whatsapp" else None)
        cur.execute("""INSERT INTO sfu_items (tenant_id, lead_id, stage, step, anchor, channel, kind, status, subject_enc,
                                              body_enc, used, why, to_addr, send_at, tz_name, assigned_key)
                       VALUES (%s,%s,%s,%s,%s,%s,'ai','waiting',%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (tenant_id, lead_id, stage, anchor, step) DO NOTHING RETURNING id""",
                    (tenant_id, lead_id, stage, ASK_STEP, now(), channel,
                     data_crypto.enc(w["subject"]) if w.get("subject") else None, data_crypto.enc(w["body"]),
                     json.dumps(w.get("used") or []), ("Your AI Agent wasn't sure, so it asks: " + why)[:500],
                     to_addr or None, send_at, tz, lead.get("assigned_key")))
        got = cur.fetchone()
        conn.commit()
        return "asked" if got else "already asking"
    finally:
        cur.close(); conn.close()


NO_EMAIL_WHY = "no email is connected for this opportunity"
MESSENGER_FIRST_HOURS = 20   # board 11: one Messenger follow-up, inside the 24 hours


def _email_ok(cur, tenant_id: int, lead: dict) -> bool:
    """A connected email this follow-up can go through (boards 8 + 9)."""
    import sfu_send
    try:
        return bool(sfu_send.email_from(cur, tenant_id, lead)["via"])
    except Exception as e:
        print("⚠️ sfu email check:", e)
        return False


def _email_wait(cur, tenant_id: int, lead: dict) -> str:
    cur.execute("""INSERT INTO sfu_email_wait (tenant_id, lead_id, assigned_key) VALUES (%s,%s,%s)
                   ON CONFLICT (tenant_id, lead_id) DO UPDATE SET assigned_key=EXCLUDED.assigned_key, at=NOW()""",
                (tenant_id, lead["id"], lead.get("assigned_key")))
    cur.connection.commit()
    return "waiting: no connected email"


def _email_unwait(cur, tenant_id: int, lead_id: int):
    cur.execute("DELETE FROM sfu_email_wait WHERE tenant_id=%s AND lead_id=%s", (tenant_id, lead_id))


def email_waits(tenant_id: int) -> dict:
    """{person_key: [deal names]} of follow-ups waiting for a connected email (open deals only)."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT l.assigned_key, COALESCE(NULLIF(l.contact_person,''), l.customer_name) AS who
                         FROM sfu_email_wait w JOIN merchant_pipeline_leads l ON l.id = w.lead_id AND l.tenant_id = w.tenant_id
                        WHERE w.tenant_id=%s AND l.outcome IS NULL AND l.dropped_at IS NULL AND l.stage <> 'won'
                          AND w.at > NOW() - INTERVAL '1 day' ORDER BY l.id""", (tenant_id,))
        out = {}
        for r in cur.fetchall():
            out.setdefault(r["assigned_key"] or "", []).append(r["who"] or "")
        return out
    finally:
        cur.close(); conn.close()


def _order_again(cur, tenant_id: int, lead: dict, sit: dict, conf: dict) -> str:
    """Time to order again (26 Dec 2026): no message to the customer. Whoever they
    belong to is reminded once, in Follow-ups › Needs your team."""
    if sit["staff_last"] and sit["staff_last"] >= sit["entered"]:
        return "your team already contacted them"
    phone = lead.get("phone") or sit["phone"]
    n = (conf.get("days") or [SF.ORDER_AGAIN_DAYS])[0]
    cur.execute("""INSERT INTO sfu_items (tenant_id, lead_id, stage, step, anchor, channel, kind, status, why, to_addr, assigned_key)
                   VALUES (%s,%s,'due_again',0,%s,%s,'remind','todo',%s,%s,%s)
                   ON CONFLICT (tenant_id, lead_id, stage, anchor, step) DO NOTHING RETURNING id""",
                (tenant_id, lead["id"], sit["entered"], "phone" if phone else "email",
                 f"Ordered {n} days ago. Ask if they need more.", (phone or lead.get("email") or None), lead.get("assigned_key")))
    return "added" if cur.fetchone() else "already reminded"


NO_REPLY_REASON = "Other: No reply after follow-up"
NO_REPLY_COLD_REASON = "No reply after follow-up (Cold)"


def _after_last(cur, tenant_id: int, lead: dict, stage: str, sit: dict, have: list, days: list, s: dict,
                names: dict) -> str:
    """After the last follow-up with no reply (plan: the salesperson is told,
    the deal shows "No reply after follow-up", and it stays open or moves to
    Lost as the business chose). Waits the same gap again after the last one."""
    reached = [h for h in have if h["status"] in ("sent", "done")]
    if not reached:
        return "all follow-ups done"
    gap = max(1, (days[-1] - days[-2]) if len(days) > 1 else days[0])
    # Counted from when the last follow-up actually went (not when it was approved).
    last_at = max((h.get("sent_at") or h["at"]) for h in have)
    if now() < last_at + _dt.timedelta(days=gap):
        return "all follow-ups done"
    cur.execute("""INSERT INTO sfu_no_reply (tenant_id, lead_id, stage, anchor, steps) VALUES (%s,%s,%s,%s,%s)
                   ON CONFLICT DO NOTHING RETURNING lead_id""", (tenant_id, lead["id"], stage, sit["anchor"], len(reached)))
    if not cur.fetchone():
        return "no reply after follow-up"
    lost = s.get("after_last") == "lost" and bool(lead.get("is_opportunity"))
    # Board 15 (9 Dec 2026, user: "keep Dropped"): a Cold customer who didn't
    # reply after the last follow-up moves to Dropped (leads and opportunities).
    cold = sit.get("temperature") == "cold"
    move = "dropped" if cold else ("lost" if lost else None)
    reason = NO_REPLY_COLD_REASON if cold else NO_REPLY_REASON
    first = ((lead.get("contact_person") or lead.get("customer_name") or "They").split(" ") or ["They"])[0]
    stage_name = names.get(stage, stage)
    n = len(reached)
    words = f"No reply after follow-up: {first} didn't reply to {n} follow-up{'s' if n != 1 else ''} at {stage_name}."
    lost = bool(move)
    if lost:
        cur.execute("""UPDATE merchant_pipeline_leads SET dropped_at=NOW(), dropped_reason=%s, outcome=%s, updated_at=NOW()
                        WHERE id=%s AND tenant_id=%s AND outcome IS NULL AND dropped_at IS NULL""",
                    (reason, move, lead["id"], tenant_id))
        if cur.rowcount:
            cur.execute("UPDATE sfu_no_reply SET moved_lost=TRUE WHERE tenant_id=%s AND lead_id=%s AND stage=%s AND anchor=%s",
                        (tenant_id, lead["id"], stage, sit["anchor"]))
            try:
                import lead_followups
                lead_followups.on_close(cur, lead["id"])
            except Exception as e:
                print("⚠️ sfu after-last close:", e)
            cur.connection.commit()
            try:
                # The same as a person marking it Lost: stage history, and the
                # deal's sent quotation closes so its quote follow-ups stop.
                import merchant_pipeline
                merchant_pipeline.record_stage_change(lead["id"], lead.get("stage"), move, FU_SENT_BY, reason)
            except Exception as e:
                print("⚠️ sfu after-last stage change:", e)
            words += (" It was moved to Dropped (Cold, and no reply after the last follow-up)." if cold
                      else " It was moved to Lost (your Pipeline Settings choice).")
            try:
                import sfu_moves
                sfu_moves.record(cur, tenant_id, lead, move, reason)
                cur.connection.commit()
                # Board 13: app alert too (the email notice is sent below).
                sfu_moves.alert(tenant_id, lead, move, reason, "", email=False)
            except Exception as e:
                print("⚠️ sfu after-last move record:", e)
        else:
            lost = False
    if not lost:
        words += " The opportunity stays open."
    try:
        import staff_activity
        staff_activity.log("followup_done", tenant_id, lead_id=lead["id"], detail=words[:500], auto=True,
                           actor_key="system:followup", actor_name=FU_SENT_BY)
    except Exception as e:
        print("⚠️ sfu after-last timeline:", e)
    cur.connection.commit()
    try:
        import auto_followups as _af
        _af.notify(cur, tenant_id, "owner", f"sfu-noreply:{lead['id']}:{stage}:{sit['anchor'].isoformat()}"[:120],
                   f"No reply after follow-up: {lead.get('contact_person') or lead.get('customer_name') or 'a customer'}",
                   [words, "Open the opportunity to decide what to do next."], lead_id=lead["id"], link=_af.deal_link(lead["id"]))
    except Exception as e:
        print("⚠️ sfu after-last notice:", e)
    return "no reply after follow-up"


# ── Part 4: on the deal and in the Inbox ─────────────────────────────────────

STEP_WORDS = ["1st", "2nd", "3rd"]


def caption(tenant_id: int, ref: str):
    """For a sent follow-up in the Inbox: {"step", "by", "key"} or None."""
    if not ref:
        return None
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT step, decided_by, decided_key, prev_status, kind FROM sfu_items
                        WHERE tenant_id=%s AND sent_ref=%s ORDER BY id DESC LIMIT 1""", (tenant_id, ref))
        r = cur.fetchone()
    finally:
        cur.close(); conn.close()
    if not r:
        return None
    return {"step": STEP_WORDS[min(int(r["step"]), 2)], "by": r["decided_by"] or "", "key": r["decided_key"] or ""}


def lead_for_chat(tenant_id: int, key: str):
    """The deal a Messenger chat ('fb:<page>:<psid>') belongs to."""
    parts = (key or "").split(":")
    if len(parts) != 3 or parts[0] != "fb":
        return None
    conn, cur = _db()
    try:
        cur.execute("""SELECT lead_id FROM lead_qual_sources WHERE tenant_id=%s AND source_key=%s
                        ORDER BY lead_id DESC LIMIT 1""", (tenant_id, f"chat:fb-{parts[1]}-{parts[2]}"))
        r = cur.fetchone()
        return r["lead_id"] if r else None
    finally:
        cur.close(); conn.close()


def lead_note(tenant_id: int, lead_id: int) -> dict:
    """What the deal and the Inbox show about AI Agent follow-ups:
    {"text", "tab", "kind"} or {} (nothing to say)."""
    if not lead_id or not is_on(tenant_id):
        return {}
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute(f"SELECT {_LEAD_COLS} FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s", (lead_id, tenant_id))
        lead = cur.fetchone()
        if not lead:
            return {}
        first = ((lead.get("contact_person") or lead.get("customer_name") or "they").split(" ") or ["they"])[0]
        cur.execute("""SELECT * FROM sfu_items WHERE tenant_id=%s AND lead_id=%s AND status IN ('waiting','todo','approved')
                        ORDER BY (kind = 'hand') DESC, id DESC LIMIT 1""", (tenant_id, lead_id))
        it = cur.fetchone()
        if it and it["kind"] == "hand":
            return {"kind": "hand", "tab": "now",
                    "text": f"Needs your team. Follow-ups to {first} wait until someone replies or marks it handled."}
        if it:
            step = "Reminder" if it["kind"] == "remind" else STEP_WORDS[min(int(it["step"]), 2)] + " follow-up"
            chan = CHANNEL_LABEL.get(it["channel"], it["channel"])
            if it["kind"] == "ai" and it["status"] == "waiting":
                return {"kind": "approve", "tab": "approve",
                        "text": f"{step} by {chan.lower() if it['channel'] == 'email' else chan} waits in Follow-ups › "
                                f"To approve. It stops if {first} replies."}
            if it["status"] == "approved":
                return {"kind": "approved", "tab": "approve",
                        "text": f"{step} by {chan.lower() if it['channel'] == 'email' else chan} is approved and sends "
                                f"in your sending hours. It stops if {first} replies."}
            if it["kind"] == "call":
                return {"kind": "call", "tab": "now",
                        "text": f"{step}: call {first}. It's waiting in Follow-ups › Needs your team."}
            return {"kind": "remind", "tab": "now",
                    "text": f"No one has contacted {first} yet. The reminder is in Follow-ups › Needs your team."}
        cur.execute("SELECT 1 FROM sfu_email_wait WHERE tenant_id=%s AND lead_id=%s", (tenant_id, lead_id))
        if cur.fetchone():
            return {"kind": "email_wait", "tab": "approve",
                    "text": f"Waiting: no email is connected for this opportunity, so your AI Agent can't follow up {first} "
                            f"by email. Connect it in Channels › Email."}
        cur.execute("""SELECT n.*, (SELECT max(created_at) FROM sfu_items i WHERE i.tenant_id=n.tenant_id
                                     AND i.lead_id=n.lead_id) AS last_item
                         FROM sfu_no_reply n WHERE n.tenant_id=%s AND n.lead_id=%s ORDER BY at DESC LIMIT 1""",
                    (tenant_id, lead_id))
        nr = cur.fetchone()
        if nr:
            sit = situation(cur, tenant_id, lead)
            if not (sit["last_in"] and sit["last_in"] > nr["at"]):
                return {"kind": "no_reply", "tab": "done",
                        "text": f"No reply after follow-up: {first} didn't reply to {nr['steps']} follow-up"
                                f"{'s' if nr['steps'] != 1 else ''}." + (" It was moved to Lost." if nr["moved_lost"]
                                                                       else "")}
        return {}
    finally:
        cur.close(); conn.close()


def note_words(tenant_id: int, note: dict) -> str:
    """lead_note's words."""
    return (note or {}).get("text") or ""


def business(tenant_id: int) -> dict:
    """Name, and the names of the business's own buying questions."""
    biz = dict(SF.business_info(tenant_id))
    try:
        import lead_qualify as _lq
        biz["qlabels"] = {q.get("id"): q.get("label") for q in (_lq.settings(tenant_id).get("questions") or [])
                          if q.get("id") and q.get("label")}
    except Exception as e:
        print("⚠️ sfu question names:", e)
        biz["qlabels"] = {}
    # In the customer's language on Growth plans and above (chat translation
    # plan tick); otherwise in the business's own team language.
    biz["language"] = ""
    try:
        import chat_translate as _ct
        if not _ct.allowed(tenant_id):
            biz["language"] = _ct.lang_name(_ct.settings(tenant_id).get("team_lang") or "en")
    except Exception as e:
        print("⚠️ sfu language:", e)
        biz["language"] = "English"
    return biz


# ── Who is still active (23 Dec 2026) ─────────────────────────────────────────
ACTIVE_DAYS = 90
OLD_LATE_DAYS = 1            # record over 90 days old: checked every 15 minutes once active, so
                             # anything later than this fell due while nobody was checking; not started


def _nine(col: str) -> str:
    """Last 9 digits of a number, or NULL when it is too short (matches ix_wa_log_phone9)."""
    return (f"CASE WHEN length(regexp_replace(COALESCE({col},'')::text, '\\D', '', 'g')) >= 8 "
            f"THEN right(regexp_replace({col}::text, '\\D', '', 'g'), 9) END")


def customer_wrote_sql(lead: str, since: str) -> str:
    """SQL: the customer wrote after `since`, on any channel. A message doesn't
    change the lead's own updated_at. `lead` is the leads table's alias; for a
    query run with parameters (percent signs are doubled)."""
    return f"""(EXISTS (SELECT 1 FROM lead_qual_sources qs JOIN chat_messages cm
                          ON cm.session_id = substr(qs.source_key, 6) AND cm.tenant_id = qs.tenant_id
                       WHERE qs.tenant_id = {lead}.tenant_id AND qs.lead_id = {lead}.id AND qs.source_key LIKE 'chat:%%'
                         AND cm.role = 'user' AND cm.created_at > {since})
             OR EXISTS (SELECT 1 FROM lead_qual_sources qs JOIN fb_message_log fm
                          ON fm.tenant_id = qs.tenant_id AND 'chat:fb-' || fm.page_id || '-' || fm.psid = qs.source_key
                       WHERE qs.tenant_id = {lead}.tenant_id AND qs.lead_id = {lead}.id AND qs.source_key LIKE 'chat:fb-%%'
                         AND fm.direction = 'inbound' AND fm.created_at > {since})
             OR EXISTS (SELECT 1 FROM wa_message_log wm
                       WHERE wm.tenant_id = {lead}.tenant_id AND wm.direction = 'inbound'
                         AND NOT COALESCE(wm.is_historical, FALSE) AND wm.created_at > {since}
                         AND right(regexp_replace(wm.customer_phone::text, '\\D', '', 'g'), 9) IN
                             ({_nine(lead + '.whatsapp_number')}, {_nine(lead + '.phone')},
                              (SELECT {_nine('wc.whatsapp_number')} FROM wa_contacts wc
                                WHERE wc.id = {lead}.wa_contact_id AND wc.tenant_id = {lead}.tenant_id)))
             OR EXISTS (SELECT 1 FROM email_threads et JOIN email_messages em ON em.thread_id = et.id AND em.tenant_id = et.tenant_id
                       WHERE et.tenant_id = {lead}.tenant_id AND et.lead_id = {lead}.id AND em.direction LIKE 'in%%'
                         AND COALESCE(em.sent_at, em.created_at) > {since}))"""


def active_sql(lead: str) -> str:
    """SQL: still followed up. Changed, wrote to you or contacted by your team
    in the last 90 days, or a date your team or the customer chose is still
    to come (or came in the last LATE_START_DAYS)."""
    since = f"NOW() - INTERVAL '{ACTIVE_DAYS} days'"
    acts = ", ".join("'" + a.replace("'", "") + "'" for a in CONTACT_ACTIONS)
    return f"""(COALESCE({lead}.updated_at, {lead}.created_at) > {since}
             OR EXISTS (SELECT 1 FROM lead_followups lf WHERE lf.tenant_id = {lead}.tenant_id AND lf.lead_id = {lead}.id
                         AND lf.done_at IS NULL AND lf.cancelled_at IS NULL AND NOT lf.auto
                         AND COALESCE(lf.set_by_name,'') NOT IN ('AI', 'Your AI Agent')
                         AND lf.due_date >= CURRENT_DATE - {LATE_START_DAYS})
             OR EXISTS (SELECT 1 FROM sfu_plans sp WHERE sp.tenant_id = {lead}.tenant_id AND sp.lead_id = {lead}.id
                         AND sp.plan_on >= CURRENT_DATE - {LATE_START_DAYS})
             OR EXISTS (SELECT 1 FROM staff_activity sa WHERE sa.tenant_id = {lead}.tenant_id AND sa.lead_id = {lead}.id
                         AND NOT COALESCE(sa.auto, FALSE) AND sa.action IN ({acts}) AND sa.created_at > {since})
             OR {customer_wrote_sql(lead, since)})"""


def _too_late(lead: dict, have: list, days: list, plan, hd, today) -> bool:
    """A customer whose record is over 90 days old, back in the checks because
    they wrote: never send what fell due while nobody was
    checking (OLD_LATE_DAYS), and never close them for not answering it."""
    if not lead.get("old_record") or not have:
        return False
    if any(d and d >= today - _dt.timedelta(days=OLD_LATE_DAYS) for d in
           ((plan or {}).get("plan_on"), (hd or {}).get("due_date"))):
        return False
    step = len(have)
    if step < len(days):
        gap = days[step] - days[step - 1]
    else:
        gap = max(1, (days[-1] - days[-2]) if len(days) > 1 else days[0])
    last = have[-1].get("sent_at") or have[-1]["at"]
    return now() - (last + _dt.timedelta(days=gap)) > _dt.timedelta(days=OLD_LATE_DAYS)


def run_tenant(tenant_id: int, lead_ids=None, budget: int = WRITES_PER_RUN) -> dict:
    """Check every open deal of one business (or just these deals)."""
    ensure_tables()
    s = SF.settings(tenant_id)
    names = SF.stage_names(tenant_id)
    guides = SF.guides(tenant_id, s)
    biz = business(tenant_id)
    cache, write_budget = {}, [budget]
    out = {}
    conn, cur = _db()
    try:
        q = f"""SELECT {_LEAD_COLS}, COALESCE(updated_at, created_at) <= NOW() - INTERVAL '{ACTIVE_DAYS} days' AS old_record
                  FROM merchant_pipeline_leads WHERE tenant_id=%s"""
        args = [tenant_id]
        if lead_ids:
            q += " AND id = ANY(%s)"
            args.append(list(lead_ids))
        else:
            # open deals, plus closed ones that still have open items to stop
            active = active_sql("merchant_pipeline_leads")
            # No longer followed up: leaves Follow-ups › Upcoming too (23 Dec 2026).
            cur.execute(f"""DELETE FROM sfu_next n WHERE n.tenant_id=%s AND NOT EXISTS (
                               SELECT 1 FROM merchant_pipeline_leads WHERE id=n.lead_id AND tenant_id=n.tenant_id
                                  AND dropped_at IS NULL AND outcome IS NULL AND stage <> 'won' AND {active})""", (tenant_id,))
            q += f""" AND ((dropped_at IS NULL AND outcome IS NULL AND stage <> 'won' AND {active})
                          OR id IN (SELECT lead_id FROM sfu_items WHERE tenant_id=%s AND status IN ('waiting','todo')))"""
            args.append(tenant_id)
        cur.execute(q + " ORDER BY id DESC LIMIT 2000", args)
        leads = cur.fetchall()
        conn.commit()
        for lead in leads:
            try:
                out[lead["id"]] = check_lead(cur, tenant_id, lead, s, names, guides, biz, cache, write_budget)
                if out[lead["id"]] != "waiting: no connected email":
                    _email_unwait(cur, tenant_id, lead["id"])     # no longer waiting for an email, whatever the reason
                conn.commit()
            except Exception as e:
                conn.rollback()
                out[lead["id"]] = "error: " + str(e)[:200]
                print(f"⚠️ sfu_engine lead {lead['id']}:", e)
    finally:
        cur.close(); conn.close()
    return out


def run() -> int:
    """Every 15 minutes (portal scheduler). One run at a time across workers."""
    ensure_tables()
    SF.ensure_tables()
    conn, cur = _db()
    added = 0
    try:
        cur.execute("SELECT pg_try_advisory_lock(80812026) AS ok")
        if not cur.fetchone()["ok"]:
            return 0
        try:
            tids = tenants_on(cur)
            conn.commit()
            for tid in tids:
                try:
                    res = run_tenant(tid)
                    added += sum(1 for v in res.values() if v == "added")
                except Exception as e:
                    print(f"⚠️ sfu_engine tenant {tid}:", e)
        finally:
            cur.execute("SELECT pg_advisory_unlock(80812026)")
            conn.commit()
    finally:
        cur.close(); conn.close()
    return added


# ── The Follow-ups page ──────────────────────────────────────────────────────

def _row(r: dict, names: dict) -> dict:
    r = dict(r)
    r["subject"] = data_crypto.dec(r.pop("subject_enc", None)) or ""
    r["body"] = data_crypto.dec(r.pop("body_enc", None)) or ""
    r["stage_name"] = names.get(r["stage"], r["stage"])
    r["step_words"] = ("Reminder" if r["kind"] == "remind" else "Hand-over" if r["kind"] == "hand" else "No way to reach them" if r["kind"] == "noreach" else "Question to confirm" if int(r["step"]) == ASK_STEP else
                       ["1st follow-up", "2nd follow-up", "3rd follow-up"][max(0, min(int(r["step"]), 2))])
    if r["kind"] == "hand":
        r["hand_rule"] = r.get("why") or ""
        r["hand_words"] = data_crypto.dec(r.get("holdup_words_enc")) if r.get("holdup_words_enc") else ""
    r["channel_label"] = CHANNEL_LABEL.get(r["channel"], r["channel"])
    r["first"] = ((r.get("contact_person") or r.get("customer_name") or "").split(" ") or [""])[0]
    r.update(holdup_view(r))
    return r


def holdup_view(r: dict) -> dict:
    """Board 10: {"holdup_label", "holdup_words", "holdup_when"} for the
    To approve table, the Read page and the deal page. "Not clear yet" when
    the customer didn't say why (only AI-written follow-ups say anything)."""
    if r.get("kind") != "ai":
        return {"holdup_label": "", "holdup_words": "", "holdup_when": ""}
    words = data_crypto.dec(r.get("holdup_words_enc")) if r.get("holdup_words_enc") else ""
    label = dict(SF.HOLDUPS).get(r.get("holdup") or "") if words else ""
    when = ""
    if label and r.get("holdup_at"):
        when = r["holdup_at"].strftime("%-d %b") + (", " + CHANNEL_LABEL.get(r.get("holdup_channel"), r.get("holdup_channel") or "")
                                                   if r.get("holdup_channel") else "")
    return {"holdup_label": label or SF.NOT_CLEAR, "holdup_words": words if label else "", "holdup_when": when}


def move_plan(tenant_id: int, lead_id: int, on, by: str) -> bool:
    """Change date on the deal also moves a follow-up planned for the
    customer's date (board 10: "Change date moves it like any follow-up")."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("UPDATE sfu_plans SET plan_on=%s, moved_by=%s WHERE tenant_id=%s AND lead_id=%s",
                    (on, (by or "")[:200], tenant_id, lead_id))
        conn.commit()
        return cur.rowcount > 0
    finally:
        cur.close(); conn.close()


def deal_insight(tenant_id: int, lead_id: int) -> dict:
    """Board 10, the deal page's Next follow-up card: what's holding them up
    (latest AI Agent follow-up with the customer's own words) and a follow-up
    planned for a date the customer gave. {} when there is nothing."""
    if not lead_id or not is_on(tenant_id):
        return {}
    ensure_tables()
    conn, cur = _db()
    try:
        out = {}
        cur.execute(f"SELECT {_LEAD_COLS} FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s", (lead_id, tenant_id))
        lead = cur.fetchone()
        if not lead:
            return {}
        stage = stage_key(lead)
        conf = (SF.settings(tenant_id)["stages"].get(stage) or {})
        if not conf.get("on"):
            return {}
        # The latest AI Agent follow-up at this stage (not one that was rejected,
        # skipped or stopped): its reason, only with the customer's own words.
        cur.execute("""SELECT * FROM sfu_items WHERE tenant_id=%s AND lead_id=%s AND stage=%s AND kind = 'ai'
                         AND status IN ('waiting','todo','approved','sent') ORDER BY id DESC LIMIT 1""",
                    (tenant_id, lead_id, stage))
        it = cur.fetchone()
        if it and it.get("holdup_words_enc"):
            v = holdup_view(it)
            if v["holdup_words"]:
                out["holdup"] = v
        cur.execute("SELECT * FROM sfu_plans WHERE tenant_id=%s AND lead_id=%s", (tenant_id, lead_id))
        p = cur.fetchone()
        if p and p["stage"] == stage and p["plan_on"] >= now().date():
            out["plan"] = {"on": p["plan_on"], "words": data_crypto.dec(p["words_enc"]) or "", "moved_by": p.get("moved_by") or "",
                           "first": ((lead.get("contact_person") or lead.get("customer_name") or "the customer").split(" ") or [""])[0]}
        return out
    finally:
        cur.close(); conn.close()


def items(tenant_id: int, lists=("waiting", "todo"), assigned=None, see_all=True, me_key="", is_owner=False,
          approver="assigned", channel=None, days_done=7, limit=200) -> list:
    """Rows for the page. assigned: a person's key, '' = unassigned, None = all."""
    ensure_tables()
    names = SF.stage_names(tenant_id)
    q = """SELECT i.*, l.customer_name, l.contact_person, l.assigned_to, l.is_opportunity, l.assigned_key AS lead_key
             FROM sfu_items i JOIN merchant_pipeline_leads l ON l.id = i.lead_id AND l.tenant_id = i.tenant_id
            WHERE i.tenant_id=%s"""
    args = [tenant_id]
    if "done" in lists:
        q += " AND i.status = ANY(%s) AND i.updated_at > NOW() - make_interval(days => %s)"
        args += [list(DONE), days_done]
    else:
        q += " AND i.status = ANY(%s)"
        args.append(list(lists))
        if "todo" in lists:   # "Move to tomorrow": out of To do now until then
            q += " AND (i.status <> 'todo' OR i.send_at IS NULL OR i.send_at <= NOW() + INTERVAL '12 hours')"
    if channel:
        q += " AND i.channel=%s"
        args.append(channel)
    if assigned is not None:
        q += " AND COALESCE(l.assigned_key,'') = %s"
        args.append(assigned)
    q += " ORDER BY COALESCE(i.send_at, i.created_at), i.id LIMIT %s"
    args.append(limit)
    conn, cur = _db()
    try:
        cur.execute(q, args)
        rows = [_row(r, names) for r in cur.fetchall()]
    finally:
        cur.close(); conn.close()
    return rows


def counts(tenant_id: int, assigned=None) -> dict:
    ensure_tables()
    conn, cur = _db()
    try:
        q = """SELECT i.status, count(*) AS n FROM sfu_items i
                 JOIN merchant_pipeline_leads l ON l.id = i.lead_id AND l.tenant_id = i.tenant_id
                WHERE i.tenant_id=%s AND i.status IN ('waiting','todo')"""
        args = [tenant_id]
        if assigned is not None:
            q += " AND COALESCE(l.assigned_key,'') = %s"
            args.append(assigned)
        cur.execute(q + " GROUP BY 1", args)
        return {r["status"]: int(r["n"]) for r in cur.fetchall()}
    finally:
        cur.close(); conn.close()


def get(tenant_id: int, item_id: int):
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT i.*, l.customer_name, l.contact_person, l.assigned_to, l.assigned_key AS lead_key
                         FROM sfu_items i JOIN merchant_pipeline_leads l ON l.id = i.lead_id AND l.tenant_id = i.tenant_id
                        WHERE i.tenant_id=%s AND i.id=%s""", (tenant_id, item_id))
        r = cur.fetchone()
        return _row(r, SF.stage_names(tenant_id)) if r else None
    finally:
        cur.close(); conn.close()


def can_decide(item: dict, approver: str, me_key: str, is_owner: bool) -> bool:
    """Who approves (Pipeline Settings): the deal's salesperson, the owner,
    or either. Deals nobody is assigned to: the owner."""
    mine = bool(me_key) and (item.get("lead_key") or item.get("assigned_key") or "") == me_key
    unassigned = not (item.get("lead_key") or item.get("assigned_key"))
    if item.get("channel") == "email" and item.get("kind") == "ai":
        # 8 Dec 2026: the salesperson on the deal approves its emails (they own the sale).
        return mine or (unassigned and is_owner)
    if approver == "owner":
        return is_owner
    # 'assigned' / 'either': the salesperson; the owner can always step in
    # (and is the one for deals nobody is assigned to).
    return mine or is_owner or (unassigned and is_owner)


def decide(tenant_id: int, item_id: int, action: str, by: str, by_key: str, subject=None, body=None,
           reason: str = "") -> tuple:
    """approve / reject / skip / done / later. Returns (ok, message)."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM sfu_items WHERE tenant_id=%s AND id=%s FOR UPDATE", (tenant_id, item_id))
        it = cur.fetchone()
        if not it:
            return False, "That follow-up is no longer there."
        if it["status"] not in OPEN:
            return False, "Someone already dealt with this follow-up."
        sets, args = ["prev_status=status", "decided_by=%s", "decided_key=%s", "decided_at=NOW()", "updated_at=NOW()"], \
            [by[:200], (by_key or "")[:100]]
        if action == "approve":
            if it["kind"] != "ai":
                return False, "Only follow-ups your AI Agent wrote can be approved."
            sets.append("status='approved'")
            if body is not None:
                body = body.strip()
                if not body:
                    return False, "The follow-up is empty. Write something or reject it."
                old_b = data_crypto.dec(it["body_enc"]) or ""
                old_s = data_crypto.dec(it["subject_enc"]) or ""
                subj = (subject or "").strip()[:150] if it["channel"] == "email" else ""
                if it["channel"] == "email" and not subj:
                    return False, "Give the email a subject."
                if body != old_b or subj != old_s:
                    sets += ["body_enc=%s", "subject_enc=%s", "edited=TRUE"]
                    args += [data_crypto.enc(body[:4000]), data_crypto.enc(subj) if subj else None]
        elif action == "reject":
            sets += ["status='rejected'", "reject_reason=%s"]
            args.append((reason or "No reason given")[:200])
        elif action in ("skip", "done"):
            sets.append("status=%s")
            args.append("skipped" if action == "skip" else "done")
            if reason:
                sets.append("stop_reason=%s")
                args.append(reason[:200])
        elif action == "later":
            if it["kind"] == "ai":
                return False, "Approve or reject this one."
            sets = ["send_at=NOW() + INTERVAL '1 day'", "updated_at=NOW()"]
            args = []
        else:
            return False, "Unknown action."
        cur.execute(f"UPDATE sfu_items SET {', '.join(sets)} WHERE id=%s AND status IN ('waiting','todo')",
                    args + [item_id])
        conn.commit()
        return True, ""
    finally:
        cur.close(); conn.close()


def undo(tenant_id: int, item_ids: list, by_key: str) -> int:
    """Put approved / rejected / skipped ones back, within 10 minutes and
    before anything was sent."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""UPDATE sfu_items SET status=prev_status, prev_status=NULL, decided_by=NULL, decided_key=NULL,
                              decided_at=NULL, reject_reason=NULL, updated_at=NOW()
                        WHERE tenant_id=%s AND id = ANY(%s) AND status IN ('approved','rejected','skipped','done')
                          AND sent_at IS NULL AND prev_status IN ('waiting','todo')
                          AND decided_at > NOW() - make_interval(mins => %s)""",
                    (tenant_id, [int(i) for i in item_ids], UNDO_MINUTES))
        n = cur.rowcount
        conn.commit()
        return n
    finally:
        cur.close(); conn.close()


def rewrite(tenant_id: int, item_id: int) -> tuple:
    """Write it again (fresh words, same facts). Returns (ok, message)."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM sfu_items WHERE tenant_id=%s AND id=%s", (tenant_id, item_id))
        it = cur.fetchone()
        if not it or it["status"] not in OPEN or it["kind"] != "ai":
            return False, "This follow-up can't be written again."
        if it["rewrites"] >= MAX_REWRITES:
            return False, f"Written {MAX_REWRITES} times already. Edit the words yourself instead."
        cur.execute(f"SELECT {_LEAD_COLS} FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s",
                    (it["lead_id"], tenant_id))
        lead = cur.fetchone()
        if not lead:
            return False, "The opportunity is no longer there."
        s = SF.settings(tenant_id)
        sit = situation(cur, tenant_id, lead)
        sit["anchor"] = it["anchor"]
        old = data_crypto.dec(it["body_enc"]) or ""
        w = _write(cur, tenant_id, lead, it["stage"], int(it["step"]), it["channel"], sit, SF.stage_names(tenant_id),
                   SF.guides(tenant_id, s), business(tenant_id), no_plan=True,
                   planned=(data_crypto.dec(it.get("planned_enc")) or "") if it.get("planned_enc") else "")
        if not w.get("body"):
            return False, "Your AI Agent could not write it just now. Try again in a minute."
        if w["body"].strip() == old.strip():
            return False, "Your AI Agent wrote the same words. Edit them yourself instead."
        hm = w.get("holdup_msg") or {}
        cur.execute("""UPDATE sfu_items SET subject_enc=%s, body_enc=%s, used=%s, rewrites=rewrites+1, edited=FALSE,
                              holdup=%s, holdup_words_enc=%s, holdup_at=%s, holdup_channel=%s,
                              updated_at=NOW() WHERE id=%s AND status IN ('waiting','todo')""",
                    (data_crypto.enc(w["subject"]) if w["subject"] else None, data_crypto.enc(w["body"]),
                     json.dumps(w["used"]), w.get("holdup") or None,
                     data_crypto.enc(w["holdup_words"]) if w.get("holdup_words") else None,
                     hm.get("at"), hm.get("channel"), item_id))
        conn.commit()
        return True, ""
    finally:
        cur.close(); conn.close()


def close_todo(tenant_id: int, lead_id: int, by: str, by_key: str, words: str = "") -> int:
    """Staff logged a contact on the deal: its open call / Messenger jobs are done."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""UPDATE sfu_items SET status='done', prev_status=status, decided_by=%s, decided_key=%s,
                              decided_at=NOW(), stop_reason=%s, updated_at=NOW()
                        WHERE tenant_id=%s AND lead_id=%s AND status='todo'""",
                    (by[:200], (by_key or "")[:100], ("Logged: " + words)[:200] if words else None, tenant_id, lead_id))
        n = cur.rowcount
        conn.commit()
        return n
    finally:
        cur.close(); conn.close()


def facts_for(tenant_id: int, item: dict) -> list:
    return [str(x) for x in (item.get("used") or [])][:8]
