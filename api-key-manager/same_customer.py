"""Same customer on every channel (user, 9 Dec 2026; build plan
https://claude.ai/artifact/GxUFgBXJTLcmm57byBW3vh, mock-up 3QgGFZumKT3rHrybhmiX6v).

A customer who writes again on another channel (Messenger, then email) is one
customer. Three results, each kept in sc_pairs:
  joined    — Sure: the same email, number or channel account, or they gave it in
              the other conversation. Joined straight away; Undo puts both back.
  to_check  — Likely: your AI Agent read both conversations and found the
              customer's own words that link them. Staff decide.
  apart     — Not enough (a name only), Different customers, or an undone join.
Sure only ever comes from an exact fact; the AI's reading can make a pair Likely,
never Sure.

Chats with no email or number are kept as contacts (sc_contacts), hidden from
Leads, so they can be joined later. Unjoined contacts go 12 months after their
last message. Your AI Agent looks back 90 days for the same customer."""
import json
import re
from datetime import datetime, timedelta, timezone

import psycopg2.extras

from db import get_db_connection

LOOK_BACK_DAYS = 90            # user, 9 Dec 2026
KEEP_CONTACT_DAYS = 365        # unjoined chat contacts: 12 months after their last message
MAX_CANDIDATES = 6
CHANNEL_NAMES = {"email": "Email", "messenger": "Messenger", "whatsapp": "WhatsApp", "web": "Website chat",
                 "website": "Website chat", "shopify": "Shopify", "manual": "Added by staff"}
# A customer pointing at an earlier conversation ("my Facebook message about…").
_MENTION = re.compile(r"\b(facebook|messenger|fb|whats ?app|website|web ?site chat|live chat|chat(?:ted)?|"
                      r"messaged|emailed|e-?mail(?:ed)? you|wrote to you|spoke(?: to| with)|earlier|last week|"
                      r"yesterday|following up|follow(?:ing)? up|as discussed|my (?:last|previous|earlier) message)\b", re.I)
_MOVED_COLS = ("contact_person", "email", "phone", "whatsapp_number", "website", "product_interest", "business_type",
               "quantity", "delivery_country", "purchase_timeline", "deadline_date", "addr_country", "addr_city",
               "other_emails", "notes", "decision_maker_engaged", "qual_checks", "qual_answers", "customer_name",
               "company_id")
_tables_ok = False


def _db():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def ensure_tables():
    global _tables_ok
    if _tables_ok:
        return
    conn, cur = _db()
    try:
        cur.execute("SET LOCAL lock_timeout = '3s'")
        cur.execute("""CREATE TABLE IF NOT EXISTS sc_contacts (
                           id          BIGSERIAL PRIMARY KEY,
                           tenant_id   INTEGER NOT NULL,
                           session_id  TEXT NOT NULL,
                           channel     VARCHAR(12) NOT NULL,
                           name        VARCHAR(200),
                           details_enc TEXT,
                           lead_id     INTEGER,
                           first_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           last_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           checked_at  TIMESTAMPTZ,
                           UNIQUE (tenant_id, session_id))""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sc_contacts_open ON sc_contacts (tenant_id, last_at) WHERE lead_id IS NULL")
        cur.execute("""CREATE TABLE IF NOT EXISTS sc_pairs (
                           id            BIGSERIAL PRIMARY KEY,
                           tenant_id     INTEGER NOT NULL,
                           lead_id       INTEGER NOT NULL,        -- the customer kept (older)
                           other_lead_id INTEGER,                 -- the newer lead, or
                           contact_id    BIGINT,                  -- a chat contact, or
                           session_id    TEXT,                    -- a chat joined to the lead by an exact fact
                           status        VARCHAR(10) NOT NULL,    -- joined | to_check | apart
                           level         VARCHAR(10) NOT NULL,    -- sure | likely | not_enough | staff
                           how           VARCHAR(20),
                           reason        TEXT,
                           words         TEXT,                    -- the customer's own words the reason rests on
                           channels      VARCHAR(80),
                           decided_by    VARCHAR(200),
                           decided_at    TIMESTAMPTZ,
                           undo          JSONB,
                           undone_by     VARCHAR(200),
                           undone_at     TIMESTAMPTZ,
                           created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sc_pairs_t ON sc_pairs (tenant_id, status, created_at DESC)")
        cur.execute("""CREATE TABLE IF NOT EXISTS sc_scans (
                           tenant_id  INTEGER PRIMARY KEY,
                           done_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           found      INTEGER)""")
        cur.execute("ALTER TABLE sc_scans ADD COLUMN IF NOT EXISTS next_before INTEGER")       # the scan goes a few at a time
        cur.execute("ALTER TABLE sc_scans ADD COLUMN IF NOT EXISTS finished BOOLEAN NOT NULL DEFAULT FALSE")
        # Possible duplicates waiting in Check these move here once (9 Dec 2026).
        cur.execute("""WITH moved AS (
                           UPDATE lead_check_items SET status='moved', resolved_by='Same customer', resolved_at=NOW()
                            WHERE kind='duplicate' AND status='open' AND other_lead_id IS NOT NULL
                        RETURNING tenant_id, lead_id, other_lead_id, reason)
                       INSERT INTO sc_pairs (tenant_id, lead_id, other_lead_id, status, level, how, reason, channels)
                       SELECT m.tenant_id, m.other_lead_id, m.lead_id, 'to_check', 'likely', 'company_name',
                              replace(COALESCE(m.reason,''), ' The same buyer?', ''), NULL FROM moved m""")
        conn.commit()
        _tables_ok = True
    except Exception as e:
        conn.rollback()
        print("⚠️ same_customer.ensure_tables:", e)
    finally:
        cur.close(); conn.close()


def _enc(d: dict) -> str:
    import data_crypto
    return data_crypto.enc(json.dumps(d, default=str))


def _dec(s: str) -> dict:
    import data_crypto
    try:
        return json.loads(data_crypto.dec(s) or "{}")
    except Exception:
        return {}


def _norm(t: str) -> str:
    import sfu_engine
    return sfu_engine._norm(t)


def _digits(s) -> str:
    return re.sub(r"\D", "", str(s or ""))


def channel_of_session(session_id: str) -> str:
    import sfu_engine
    return sfu_engine._chat_channel(session_id)


def lead_channel(lead: dict) -> str:
    src = (lead.get("source") or lead.get("contact_channel") or "").lower()
    return {"website": "web", "reply": "email"}.get(src, src) or "email"


def _name(x) -> str:
    return CHANNEL_NAMES.get(x, (x or "").title() or "Other")


def _pair_exists(cur, tenant_id, a, b=None, contact_id=None, session_id=None) -> bool:
    """Any pair already about these two (either way round), whatever its status:
    a pair staff kept apart is never asked about again."""
    if contact_id:
        cur.execute("SELECT 1 FROM sc_pairs WHERE tenant_id=%s AND lead_id=%s AND contact_id=%s", (tenant_id, a, contact_id))
    elif session_id:
        cur.execute("SELECT 1 FROM sc_pairs WHERE tenant_id=%s AND lead_id=%s AND session_id=%s", (tenant_id, a, session_id))
    else:
        cur.execute("""SELECT 1 FROM sc_pairs WHERE tenant_id=%s AND ((lead_id=%s AND other_lead_id=%s)
                         OR (lead_id=%s AND other_lead_id=%s))""", (tenant_id, a, b, b, a))
    return cur.fetchone() is not None


# ── Contacts: chats with no email or number (phase 3) ───────────────────────

def save_contact(tenant_id: int, session_id: str, r: dict) -> int:
    """A chat your AI Agent read that left no email or number: kept as a contact
    (not in Leads) with what the customer said, so it can be joined later."""
    ensure_tables()
    channel = channel_of_session(session_id)
    details = {k: r.get(k) for k in ("contact_person", "company", "product_interest", "requirement", "quantity",
                                     "buyer_country", "summary") if r.get(k)}
    name = (r.get("contact_person") or r.get("company") or "").strip()[:200] or None
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO sc_contacts (tenant_id, session_id, channel, name, details_enc)
                       VALUES (%s,%s,%s,%s,%s)
                       ON CONFLICT (tenant_id, session_id) DO UPDATE SET last_at=NOW(),
                              name=COALESCE(EXCLUDED.name, sc_contacts.name),
                              details_enc=EXCLUDED.details_enc
                       RETURNING id""", (tenant_id, session_id, channel, name, _enc(details)))
        cid = cur.fetchone()["id"]
        conn.commit()
        return cid
    finally:
        cur.close(); conn.close()


def link_contact(tenant_id: int, session_id: str, lead_id: int) -> None:
    """The chat became (or joined) a lead: the contact is that customer now."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("UPDATE sc_contacts SET lead_id=%s, last_at=NOW() WHERE tenant_id=%s AND session_id=%s",
                    (lead_id, tenant_id, session_id))
        conn.commit()
    finally:
        cur.close(); conn.close()


def should_check_contact(tenant_id: int, contact_id: int, customer_text: str) -> bool:
    """Look for the same customer the first time a chat is kept, and again
    when the customer points at an earlier conversation (saves AI credits)."""
    conn, cur = _db()
    try:
        cur.execute("SELECT checked_at FROM sc_contacts WHERE id=%s AND tenant_id=%s", (contact_id, tenant_id))
        r = cur.fetchone()
    finally:
        cur.close(); conn.close()
    return bool(r) and (r["checked_at"] is None or bool(_MENTION.search(customer_text or "")))


def contact_count(tenant_id: int) -> int:
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT count(*) AS n FROM sc_contacts WHERE tenant_id=%s AND lead_id IS NULL", (tenant_id,))
        return cur.fetchone()["n"]
    finally:
        cur.close(); conn.close()


def purge_old_contacts() -> int:
    """Contacts that never became a customer go 12 months after their last message."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""DELETE FROM sc_contacts c WHERE lead_id IS NULL AND last_at < NOW() - %s
                         AND NOT EXISTS (SELECT 1 FROM sc_pairs p WHERE p.contact_id=c.id AND p.status='to_check')""",
                    (timedelta(days=KEEP_CONTACT_DAYS),))
        n = cur.rowcount
        conn.commit()
        return n
    finally:
        cur.close(); conn.close()


# ── Sure: joined by an exact fact (phase 4) ──────────────────────────────────

def on_exact_match(cur, tenant_id: int, lead: dict, session_id: str, channel: str, how: str, value: str) -> None:
    """A chat on another channel matched a customer by an exact fact (the same
    email or number). lead_qualify.act has already put the chat on that lead;
    this records the join so it shows in Joined, with its reason and Undo.
    Runs inside act()'s transaction."""
    if not session_id or not lead or lead_channel(lead) == channel:
        return
    ensure_tables()
    if _pair_exists(cur, tenant_id, lead["id"], session_id=session_id):
        return
    when = lead.get("created_at")
    first = f" on {when:%-d %b}" if isinstance(when, datetime) else ""
    what = {"email": "email address", "phone": "number", "whatsapp": "WhatsApp number"}.get(how, how)
    reason = f"Gave {value} on {_name(channel)}, the same {what} as the {_name(lead_channel(lead)).lower()} enquiry{first}"
    cur.execute("""INSERT INTO sc_pairs (tenant_id, lead_id, session_id, status, level, how, reason, channels,
                                         decided_by, decided_at, undo)
                   VALUES (%s,%s,%s,'joined','sure',%s,%s,%s,'Your AI Agent',NOW(),%s)""",
                (tenant_id, lead["id"], session_id, how, reason[:1000],
                 f"{_name(lead_channel(lead))} + {_name(channel)}",
                 psycopg2.extras.Json({"kind": "session", "session_id": session_id})))
    cur.execute("UPDATE sc_contacts SET lead_id=%s WHERE tenant_id=%s AND session_id=%s", (lead["id"], tenant_id, session_id))
    cur.execute("""INSERT INTO merchant_pipeline_stage_history (lead_id, from_stage, to_stage, changed_by, notes)
                   SELECT id, stage, stage, 'AI', %s FROM merchant_pipeline_leads WHERE id=%s""",
                (f"Joined into one customer: {reason}", lead["id"]))


# ── Likely: your AI Agent compares conversations (phase 4) ───────────────────

def _customer_words(convo: list, limit: int = 30) -> list:
    return [m for m in convo if m.get("by") == "customer" and (m.get("text") or "").strip()][-limit:]


def _lead_convo(cur, tenant_id: int, lead: dict) -> list:
    import sfu_engine, auto_followups as _af
    phone = _af.digits(lead.get("whatsapp_number"))
    convo = sfu_engine.conversation(cur, tenant_id, lead, phone if len(phone) >= 8 else "")
    if not _customer_words(convo):
        # Older email leads: what arrived in a team mailbox.
        cur.execute("""SELECT subject, snippet, received_at FROM email_replies WHERE tenant_id=%s AND lead_id=%s
                        ORDER BY received_at DESC NULLS LAST LIMIT 10""", (tenant_id, lead["id"]))
        for m in cur.fetchall():
            convo.append({"at": m["received_at"], "dir": "in", "by": "customer", "channel": "email",
                          "text": " ".join(x for x in (m["subject"], m["snippet"]) if x)})
    return convo


def _contact_convo(cur, tenant_id: int, c: dict) -> list:
    import sfu_engine
    return sfu_engine.conversation(cur, tenant_id, None, "", sessions=[c["session_id"]])


_NOT_NAMES = {"ltd", "limited", "plc", "inc", "llc", "llp", "gmbh", "the", "and", "company", "group", "global",
              "international", "services", "service", "solutions", "enterprises", "enterprise", "trading", "industries",
              "holdings", "nigeria", "new", "enquiry", "customer", "not", "given", "mrs", "miss", "sir",
              "madam", "team", "sales", "info", "admin", "office"}


def _name_tokens(*names) -> set:
    """Words of a person's or company's name. Email addresses and words that
    every business shares (Ltd, Services) never count as a name."""
    out = set()
    for n in names:
        n = re.sub(r"\S+@\S+|https?://\S+|www\.\S+", " ", n or "")
        for t in re.findall(r"[^\W\d_]{3,}", n):
            if t.lower() not in _NOT_NAMES:
                out.add(t.lower())
    return out


def _who(lead: dict) -> tuple:
    return (lead.get("contact_person") or "", lead.get("customer_name") or "")


def _candidates(cur, tenant_id: int, me: dict, my_channel: str, my_names: set, my_text: str,
                not_lead: int = None, not_contact: int = None) -> list:
    """Customers and chat contacts from the last 90 days, on another channel,
    that share a name or company with this one — or any recent ones when the
    customer points at an earlier conversation."""
    since = datetime.now(timezone.utc) - timedelta(days=LOOK_BACK_DAYS)
    mention = bool(_MENTION.search(my_text or ""))
    out = []
    cur.execute("""SELECT id, customer_name, contact_person, email, phone, whatsapp_number, source, contact_channel,
                          product_interest, quantity, created_at, outcome, assigned_key, assigned_to, stage, is_opportunity
                     FROM merchant_pipeline_leads
                    WHERE tenant_id=%s AND created_at >= %s AND id <> %s
                      AND COALESCE(dropped_reason,'') <> 'Duplicate' AND COALESCE(outcome,'') <> 'won'
                    ORDER BY created_at DESC LIMIT 400""", (tenant_id, since, not_lead or 0))
    for l in cur.fetchall():
        if lead_channel(l) == my_channel:
            continue
        shared = my_names & _name_tokens(*_who(l))
        if shared or mention:
            out.append(("lead", l, shared))
    cur.execute("""SELECT * FROM sc_contacts WHERE tenant_id=%s AND lead_id IS NULL AND last_at >= %s AND id <> %s
                    ORDER BY last_at DESC LIMIT 200""", (tenant_id, since, not_contact or 0))
    for c in cur.fetchall():
        if c["channel"] == my_channel:
            continue
        d = _dec(c["details_enc"])
        shared = my_names & _name_tokens(c.get("name"), d.get("contact_person"), d.get("company"))
        if shared or mention:
            out.append(("contact", dict(c, details=d), shared))
    # Name matches first, then the newest.
    out.sort(key=lambda x: (-len(x[2]), -(x[1].get("last_at") or x[1].get("created_at")).timestamp()))
    return out[:MAX_CANDIDATES]


def _ask(prompt: str) -> dict:
    import lead_qualify
    return lead_qualify._ask(prompt, job="same_customer")


def _compare(tenant_id: int, mine: dict, cands: list) -> dict:
    """Your AI Agent reads the new conversation and the candidates'. Returns
    {"index", "level": likely|not_enough, "words", "reason"} or {}."""
    def block(title, convo, extra):
        lines = [f"{m['at']:%a %-d %b %H:%M} {_name(m['channel'])}: {m['text'][:400]}" for m in _customer_words(convo, 12)
                 if isinstance(m.get("at"), datetime)]
        return f"{title}\n{extra}\n" + ("\n".join(lines) or "(no messages)")
    parts = [block("NEW CONVERSATION", mine["convo"], mine["about"])]
    for i, (_kind, _row, _shared, convo, about) in enumerate(cands):
        parts.append(block(f"EARLIER CUSTOMER {i}", convo, about))
    prompt = ("You work for a business. A customer has just written. Decide whether they are the same person as one of "
              "the earlier customers, who wrote on another channel.\n"
              "Only these count as evidence:\n"
              "- The new customer refers to the earlier conversation (for example \"following up on my Facebook message "
              "about the bottles\") and it matches what the earlier customer asked for.\n"
              "- The same name AND the same specific request, close in time.\n"
              "A name alone is NOT enough. Two different people at the same company are NOT the same customer, even "
              "with the same request.\n"
              "Answer in JSON: {\"index\": number of the earlier customer or null, \"level\": \"likely\" or "
              "\"not_enough\", \"words\": the new customer's exact words that show it (copied word for word from a "
              "NEW CONVERSATION line, or \"\"), \"reason\": one short plain sentence for the business's staff, "
              "naming the channel (for example \"She mentions her Facebook message about the same 200 bottles\"), never "
              "\"customer 0\" or \"customer 1\"}.\n\n"
              + "\n\n".join(parts))
    try:
        a = _ask(prompt) or {}
    except Exception as e:
        print("⚠️ same_customer compare:", e)
        return {}
    try:
        idx = int(a.get("index")) if a.get("index") is not None else None
    except (TypeError, ValueError):
        idx = None
    if idx is None or not (0 <= idx < len(cands)):
        return {}
    level = a.get("level") if a.get("level") in ("likely", "not_enough") else "not_enough"
    words = (a.get("words") or "").strip()
    # Two different people's names (Bisi and Olu at Zeta Foods) are never the same customer.
    mine_p, their_p = _name_tokens(mine.get("person")), _name_tokens(_person_of(cands[idx][0], cands[idx][1]))
    if mine_p and their_p and not (mine_p & their_p):
        level, words = "not_enough", ""
    if level == "likely":
        # The reason must rest on the customer's own words (same check as follow-ups).
        said = [m for m in _customer_words(mine["convo"], 60) if words and len(_norm(words)) >= 6
                and _norm(words) in _norm(m["text"])]
        if not said:
            level, words = "not_enough", ""
    reason = re.sub(r"\b(?:earlier |new )?customer \d+(?:'s)?\b", "the earlier customer", (a.get("reason") or "").strip(), flags=re.I)
    return {"index": idx, "level": level, "words": words[:500], "reason": reason[:500]}


def _person_of(kind: str, row: dict) -> str:
    if kind == "contact":
        return row.get("name") or (row.get("details") or {}).get("contact_person") or ""
    return row.get("contact_person") or ""


def _about(row: dict, kind: str) -> str:
    if kind == "contact":
        d = row.get("details") or {}
        return (f"{_name(row['channel'])} chat, name: {row.get('name') or 'not given'}; "
                f"wants: {d.get('product_interest') or d.get('requirement') or 'not said'}")
    return (f"{_name(lead_channel(row))} enquiry, name: {row.get('contact_person') or row.get('customer_name')}; "
            f"company: {row.get('customer_name')}; wants: {row.get('product_interest') or 'not said'}; "
            f"quantity: {row.get('quantity') or 'not said'}")


def recognise_lead(tenant_id: int, lead_id: int, text: str = None) -> dict:
    """A new customer arrived (any channel): is it someone who wrote before on
    another channel? Likely → To check; a name only → Kept apart."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, customer_name, contact_person, email, phone, whatsapp_number, source, contact_channel,
                              product_interest, quantity, created_at, wa_contact_id
                         FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s""", (lead_id, tenant_id))
        me = cur.fetchone()
        if not me:
            return {}
        convo = _lead_convo(cur, tenant_id, me)
        ch = lead_channel(me)
        if text and not any(_norm(text)[:200] in _norm(m["text"]) for m in _customer_words(convo, 200)):
            # The message that made this lead, not saved on it yet.
            convo.append({"at": datetime.now(timezone.utc), "dir": "in", "by": "customer", "channel": ch, "text": text[:4000]})
        text = " ".join(m["text"] for m in _customer_words(convo))
        cands = _candidates(cur, tenant_id, me, ch, _name_tokens(*_who(me)), text, not_lead=lead_id)
        return _decide(cur, conn, tenant_id, {"kind": "lead", "row": me, "convo": convo, "about": _about(me, "lead"),
                                               "channel": ch, "person": me.get("contact_person") or ""}, cands)
    finally:
        cur.close(); conn.close()


def recognise_contact(tenant_id: int, contact_id: int) -> dict:
    """A chat contact (no email or number) wrote: someone already on the list?"""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM sc_contacts WHERE id=%s AND tenant_id=%s AND lead_id IS NULL", (contact_id, tenant_id))
        c = cur.fetchone()
        if not c:
            return {}
        c = dict(c, details=_dec(c["details_enc"]))
        convo = _contact_convo(cur, tenant_id, c)
        text = " ".join(m["text"] for m in _customer_words(convo))
        names = _name_tokens(c.get("name"), c["details"].get("contact_person"))
        cands = [x for x in _candidates(cur, tenant_id, c, c["channel"], names, text, not_contact=contact_id)
                 if x[0] == "lead"]           # two contacts can't be joined: neither is a customer yet
        out = _decide(cur, conn, tenant_id, {"kind": "contact", "row": c, "convo": convo, "about": _about(c, "contact"),
                                              "channel": c["channel"], "person": _person_of("contact", c)}, cands)
        cur.execute("UPDATE sc_contacts SET checked_at=NOW() WHERE id=%s", (contact_id,))
        conn.commit()
        return out
    finally:
        cur.close(); conn.close()


def _decide(cur, conn, tenant_id: int, mine: dict, cands: list) -> dict:
    todo = []
    for kind, row, shared in cands:
        if kind == "lead":
            older, newer = (row, mine["row"]) if mine["kind"] == "contact" or row["created_at"] <= mine["row"]["created_at"] \
                else (mine["row"], row)
            if mine["kind"] == "contact":
                if _pair_exists(cur, tenant_id, row["id"], contact_id=mine["row"]["id"]):
                    continue
            elif _pair_exists(cur, tenant_id, older["id"], newer["id"]):
                continue
            todo.append((kind, row, shared, _lead_convo(cur, tenant_id, row), _about(row, "lead")))
        else:
            if _pair_exists(cur, tenant_id, mine["row"]["id"], contact_id=row["id"]):
                continue
            todo.append((kind, row, shared, _contact_convo(cur, tenant_id, row), _about(row, "contact")))
    if not todo:
        return {}
    a = _compare(tenant_id, mine, todo)
    if not a:
        return {}
    kind, row, shared, _c, _a = todo[a["index"]]
    same_person_name = _name_tokens(mine.get("person")) & _name_tokens(_person_of(kind, row)) if mine.get("person") \
        else bool(shared)
    if a["level"] == "not_enough" and not same_person_name:
        return {}                     # nothing alike enough to show anyone (same company only: linked, as today)
    # The kept customer is always a lead (the older one when both are leads).
    if mine["kind"] == "contact":
        lead_id, other, contact_id, chans = row["id"], None, mine["row"]["id"], (lead_channel(row), mine["channel"])
    elif kind == "contact":
        lead_id, other, contact_id, chans = mine["row"]["id"], None, row["id"], (mine["channel"], row["channel"])
    else:
        older, newer = (row, mine["row"]) if row["created_at"] <= mine["row"]["created_at"] else (mine["row"], row)
        lead_id, other, contact_id, chans = older["id"], newer["id"], None, (lead_channel(older), lead_channel(newer))
    if a["level"] == "likely":
        status, level, reason = "to_check", "likely", a["reason"] or "They mention the earlier conversation."
    else:
        status, level = "apart", "not_enough"
        reason = "Same name only. Nothing in their messages shows they are the same customer."
    cur.execute("""INSERT INTO sc_pairs (tenant_id, lead_id, other_lead_id, contact_id, status, level, how, reason, words,
                                         channels, decided_by, decided_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                (tenant_id, lead_id, other, contact_id, status, level, "ai", reason.strip()[:1000], a["words"] or None,
                 f"{_name(chans[0])} + {_name(chans[1])}",
                 "Your AI Agent" if status == "apart" else None, datetime.now(timezone.utc) if status == "apart" else None))
    pid = cur.fetchone()["id"]
    conn.commit()
    return {"pair_id": pid, "status": status}


# ── Join and Undo (phase 5) ──────────────────────────────────────────────────

def _filled(v) -> bool:
    return v is not None and str(v).strip() != ""


def _ids(cur, sql, args) -> list:
    cur.execute(sql, args)
    return [r["id"] for r in cur.fetchall()]


def _join_leads(cur, tenant_id: int, keep: dict, new: dict, by: str) -> dict:
    """Move everything from the newer lead onto the kept one. Returns what
    Undo needs to put both back exactly."""
    import lead_qualify as LQ
    undo = {"kind": "leads", "keep_before": {c: keep.get(c) for c in _MOVED_COLS},
            "new_before": {c: new.get(c) for c in ("outcome", "dropped_at", "dropped_reason", "stage", "updated_at")}}
    sets = {}
    for col in ("contact_person", "email", "phone", "whatsapp_number", "website", "product_interest", "business_type",
                "quantity", "delivery_country", "purchase_timeline", "deadline_date", "addr_country", "addr_city"):
        if not _filled(keep.get(col)) and _filled(new.get(col)):
            sets[col] = new[col]          # missing details only: never over what staff typed
    if _filled(new.get("email")) and new["email"] != keep.get("email") and "email" not in sets \
            and new["email"] not in (keep.get("other_emails") or ""):
        sets["other_emails"] = ", ".join(x for x in (keep.get("other_emails"), new["email"]) if x)
    if (keep.get("customer_name") or "") in ((keep.get("email") or ""), (keep.get("contact_person") or ""), "New enquiry") \
            and _filled(new.get("customer_name")) and new["customer_name"] not in (new.get("email"), new.get("contact_person")):
        sets["customer_name"] = new["customer_name"]          # a real company name beats a placeholder
    if not keep.get("company_id") and new.get("company_id"):
        sets["company_id"] = new["company_id"]
    if new.get("decision_maker_engaged") and not keep.get("decision_maker_engaged"):
        sets["decision_maker_engaged"] = True
    oc, nc = dict(keep.get("qual_checks") or {}), dict(new.get("qual_checks") or {})
    if nc:
        sets["qual_checks"] = psycopg2.extras.Json({k: bool(oc.get(k)) or bool(nc.get(k)) for k in set(oc) | set(nc)})
    oa, na = LQ.answers_for(keep), LQ.answers_for(new)
    if any(k not in oa for k in na):
        sets["qual_answers"] = psycopg2.extras.Json({**na, **oa})
    if sets:
        cur.execute(f"UPDATE merchant_pipeline_leads SET {', '.join(f'{c}=%s' for c in sets)}, updated_at=NOW() WHERE id=%s",
                    list(sets.values()) + [keep["id"]])
    t = tenant_id
    undo["moved"] = {
        "email_replies": _ids(cur, "UPDATE email_replies SET lead_id=%s WHERE lead_id=%s AND tenant_id=%s RETURNING id", (keep["id"], new["id"], t)),
        "email_events": _ids(cur, "UPDATE email_events SET lead_id=%s WHERE lead_id=%s AND tenant_id=%s RETURNING id", (keep["id"], new["id"], t)),
        "email_threads": _ids(cur, "UPDATE email_threads SET lead_id=%s WHERE lead_id=%s AND tenant_id=%s RETURNING id", (keep["id"], new["id"], t)),
        "lead_ai_decisions": _ids(cur, "UPDATE lead_ai_decisions SET lead_id=%s WHERE lead_id=%s AND tenant_id=%s RETURNING id", (keep["id"], new["id"], t)),
        "quote_requests": _ids(cur, "UPDATE quote_requests SET lead_id=%s WHERE lead_id=%s AND tenant_id=%s RETURNING id", (keep["id"], new["id"], t)),
    }
    cur.execute("UPDATE lead_qual_sources SET lead_id=%s WHERE lead_id=%s AND tenant_id=%s RETURNING source_key",
                (keep["id"], new["id"], t))
    undo["moved"]["sources"] = [r["source_key"] for r in cur.fetchall()]
    cur.execute("UPDATE sc_contacts SET lead_id=%s WHERE lead_id=%s AND tenant_id=%s RETURNING id", (keep["id"], new["id"], t))
    undo["moved"]["contacts"] = [r["id"] for r in cur.fetchall()]
    # The newer lead is closed as a duplicate; its open follow-ups end.
    undo["followups"] = _ids(cur, """UPDATE lead_followups SET cancelled_at=NOW() WHERE lead_id=%s AND done_at IS NULL
                                       AND cancelled_at IS NULL RETURNING id""", (new["id"],))
    # An already-closed deal (Lost, Not a Fit) keeps its outcome and date, so reports don't change.
    cur.execute("""UPDATE merchant_pipeline_leads SET dropped_at=COALESCE(dropped_at, NOW()), outcome=COALESCE(outcome, 'not_a_fit'),
                          updated_at=NOW(), dropped_reason='Duplicate' WHERE id=%s""", (new["id"],))
    cur.execute("""INSERT INTO merchant_pipeline_stage_history (lead_id, from_stage, to_stage, changed_by, notes)
                   VALUES (%s,%s,%s,%s,%s)""",
                (new["id"], new["stage"], "not_a_fit" if not (new.get("outcome") or new.get("dropped_at")) else (new.get("outcome") or new["stage"]),
                 by[:100], f"Joined into {keep['customer_name']} (same customer)"))
    return undo


def _join_contact(cur, tenant_id: int, keep: dict, c: dict) -> dict:
    d = _dec(c.get("details_enc"))
    undo = {"kind": "contact", "contact_id": c["id"],
            "keep_before": {k: keep.get(k) for k in ("contact_person", "product_interest", "quantity", "customer_name")}}
    sets = {}
    placeholder = (keep.get("customer_name") or "") in ("", "New enquiry") or "@" in (keep.get("customer_name") or "")
    if placeholder and _filled(d.get("company") or c.get("name")):
        sets["customer_name"] = (d.get("company") or c["name"])[:300]      # a real name beats an email address
    if not _filled(keep.get("contact_person")) and _filled(c.get("name")):
        sets["contact_person"] = c["name"][:200]
    if not _filled(keep.get("product_interest")) and _filled(d.get("product_interest") or d.get("requirement")):
        sets["product_interest"] = str(d.get("product_interest") or d.get("requirement"))[:500]
    if not _filled(keep.get("quantity")) and _filled(d.get("quantity")):
        sets["quantity"] = str(d["quantity"])[:100]
    if sets:
        cur.execute(f"UPDATE merchant_pipeline_leads SET {', '.join(f'{k}=%s' for k in sets)}, updated_at=NOW() WHERE id=%s",
                    list(sets.values()) + [keep["id"]])
    key = "chat:" + c["session_id"]
    cur.execute("SELECT lead_id FROM lead_qual_sources WHERE tenant_id=%s AND source_key=%s", (tenant_id, key))
    row = cur.fetchone()
    undo["source_had"] = row is not None
    undo["source_lead"] = (row or {}).get("lead_id")
    cur.execute("""INSERT INTO lead_qual_sources (tenant_id, source_key, lead_id, verdict, updated_at)
                   VALUES (%s,%s,%s,'joined',NOW())
                   ON CONFLICT (tenant_id, source_key) DO UPDATE SET lead_id=EXCLUDED.lead_id, updated_at=NOW()""",
                (tenant_id, key, keep["id"]))
    cur.execute("UPDATE sc_contacts SET lead_id=%s WHERE id=%s", (keep["id"], c["id"]))
    return undo


def join(tenant_id: int, pair_id: int, by: str) -> tuple:
    """Staff said Same customer (To check, or Join them in Kept apart)."""
    ensure_tables()
    import lead_qualify as LQ
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM sc_pairs WHERE id=%s AND tenant_id=%s FOR UPDATE", (pair_id, tenant_id))
        p = cur.fetchone()
        if not p or p["status"] == "joined":
            return False, "Already joined."
        cur.execute(f"SELECT {LQ._LEAD_COLS} FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s", (p["lead_id"], tenant_id))
        keep = cur.fetchone()
        if not keep:
            return False, "That customer no longer exists."
        c = None
        other_id = p["other_lead_id"]
        if not other_id and p["contact_id"]:
            cur.execute("SELECT * FROM sc_contacts WHERE id=%s AND tenant_id=%s", (p["contact_id"], tenant_id))
            c = cur.fetchone()
            if not c:
                return False, "That chat is no longer kept."
            if c["lead_id"] and c["lead_id"] != keep["id"]:
                other_id = c["lead_id"]          # the chat has since become a customer of its own
                cur.execute("UPDATE sc_pairs SET other_lead_id=%s WHERE id=%s", (other_id, pair_id))
        if other_id:
            cur.execute(f"SELECT {LQ._LEAD_COLS} FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s", (other_id, tenant_id))
            new = cur.fetchone()
            if not new:
                return False, "One of the two no longer exists."
            gone = next((x for x in (keep, new) if x.get("dropped_reason") == "Duplicate"), None)
            if gone:
                return False, f"{gone['customer_name']} was already joined into another customer."
            won = next((x for x in (keep, new) if x["outcome"] == "won"), None)
            if won:
                return False, (f"{won['customer_name']} is a Won deal. A new enquiry from a customer who already "
                               "bought stays its own deal, so they can't be joined.")
            # The customer kept is the open deal; a closed one joins it, never the other way.
            keep_closed = bool(keep["outcome"] or keep["dropped_at"])
            new_closed = bool(new["outcome"] or new["dropped_at"])
            if keep_closed and not new_closed:
                keep, new = new, keep
                cur.execute("UPDATE sc_pairs SET lead_id=%s, other_lead_id=%s WHERE id=%s", (keep["id"], new["id"], pair_id))
            undo = _join_leads(cur, tenant_id, keep, new, by)
        elif c:
            undo = _join_contact(cur, tenant_id, keep, c)
        else:
            return False, "Nothing to join."
        cur.execute("""UPDATE sc_pairs SET status='joined', level=CASE WHEN level='not_enough' THEN 'staff' ELSE level END,
                              decided_by=%s, decided_at=NOW(), undo=%s, undone_by=NULL, undone_at=NULL WHERE id=%s""",
                    (by[:200], psycopg2.extras.Json(undo, dumps=lambda o: json.dumps(o, default=str)), pair_id))
        cur.execute("""INSERT INTO merchant_pipeline_stage_history (lead_id, from_stage, to_stage, changed_by, notes)
                       VALUES (%s,%s,%s,%s,%s)""",
                    (keep["id"], keep["stage"], keep["stage"], by[:100], f"Joined into one customer ({p['channels']}): {p['reason'] or ''}"[:2000]))
        conn.commit()
        return True, f"Joined into one customer: {keep['customer_name']}."
    except Exception as e:
        conn.rollback()
        print("⚠️ same_customer.join:", e)
        return False, "Couldn't join them. Please try again."
    finally:
        cur.close(); conn.close()


def keep_apart(tenant_id: int, pair_id: int, by: str) -> tuple:
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""UPDATE sc_pairs SET status='apart', decided_by=%s, decided_at=NOW(),
                              reason=CASE WHEN level='likely' THEN 'Staff checked: different customers. ' || COALESCE(reason,'') ELSE reason END
                        WHERE id=%s AND tenant_id=%s AND status='to_check'""", (by[:200], pair_id, tenant_id))
        ok = cur.rowcount > 0
        conn.commit()
        return ok, ("Kept as different customers." if ok else "Already decided.")
    finally:
        cur.close(); conn.close()


def undo(tenant_id: int, pair_id: int, by: str) -> tuple:
    """Split a join back into two customers, exactly as before. Anything staff
    changed after the join stays on the kept customer."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM sc_pairs WHERE id=%s AND tenant_id=%s AND status='joined' FOR UPDATE", (pair_id, tenant_id))
        p = cur.fetchone()
        if not p:
            return False, "Already split."
        u = p["undo"] or {}
        cur.execute("SELECT id, customer_name, stage, updated_at FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s",
                    (p["lead_id"], tenant_id))
        keep = cur.fetchone()
        if not keep:
            return False, "That customer no longer exists."
        joined_at = p["decided_at"]

        def put_back(before: dict, sets_only_if_unchanged: bool = True):
            # Details the join filled in go back to empty, unless staff changed them since.
            cur.execute(f"SELECT {', '.join(before)} FROM merchant_pipeline_leads WHERE id=%s", (keep["id"],))
            now = cur.fetchone() or {}
            cur.execute("""SELECT 1 FROM merchant_pipeline_stage_history WHERE lead_id=%s AND created_at > %s
                             AND changed_by NOT IN ('AI') AND notes NOT LIKE 'Joined into one customer%%' LIMIT 1""",
                        (keep["id"], joined_at))
            staff_since = cur.fetchone() is not None
            sets = {}
            for col, old in before.items():
                if (now.get(col) if not isinstance(now.get(col), dict) else json.dumps(now.get(col), sort_keys=True, default=str)) != \
                        (old if not isinstance(old, dict) else json.dumps(old, sort_keys=True, default=str)):
                    if not staff_since or not sets_only_if_unchanged:
                        sets[col] = psycopg2.extras.Json(old) if isinstance(old, dict) else old
            if sets:
                cur.execute(f"UPDATE merchant_pipeline_leads SET {', '.join(f'{c}=%s' for c in sets)}, updated_at=NOW() WHERE id=%s",
                            list(sets.values()) + [keep["id"]])

        kind = u.get("kind")
        if kind == "leads":
            new_id = p["other_lead_id"]
            put_back(u.get("keep_before") or {})
            mv = u.get("moved") or {}
            for table in ("email_replies", "email_events", "email_threads", "lead_ai_decisions", "quote_requests"):
                if mv.get(table):
                    cur.execute(f"UPDATE {table} SET lead_id=%s WHERE id = ANY(%s) AND tenant_id=%s", (new_id, mv[table], tenant_id))
            if mv.get("sources"):
                cur.execute("UPDATE lead_qual_sources SET lead_id=%s WHERE tenant_id=%s AND source_key = ANY(%s)",
                            (new_id, tenant_id, mv["sources"]))
            if mv.get("contacts"):
                cur.execute("UPDATE sc_contacts SET lead_id=%s WHERE id = ANY(%s)", (new_id, mv["contacts"]))
            if u.get("followups"):
                cur.execute("UPDATE lead_followups SET cancelled_at=NULL WHERE id = ANY(%s)", (u["followups"],))
            nb = u.get("new_before") or {}
            cur.execute("""UPDATE merchant_pipeline_leads SET outcome=%s, dropped_at=%s, dropped_reason=%s, updated_at=NOW()
                           WHERE id=%s""", (nb.get("outcome"), nb.get("dropped_at"), nb.get("dropped_reason"), new_id))
            cur.execute("""INSERT INTO merchant_pipeline_stage_history (lead_id, from_stage, to_stage, changed_by, notes)
                           VALUES (%s,'not_a_fit',%s,%s,%s)""",
                        (new_id, nb.get("stage") or "new_lead", by[:100], f"Split from {keep['customer_name']}: not the same customer"))
        elif kind == "contact":
            put_back(u.get("keep_before") or {})
            c_id = u["contact_id"]
            cur.execute("SELECT session_id FROM sc_contacts WHERE id=%s", (c_id,))
            c = cur.fetchone()
            if c:
                key = "chat:" + c["session_id"]
                if u.get("source_had"):
                    cur.execute("UPDATE lead_qual_sources SET lead_id=%s WHERE tenant_id=%s AND source_key=%s",
                                (u.get("source_lead"), tenant_id, key))
                else:
                    cur.execute("DELETE FROM lead_qual_sources WHERE tenant_id=%s AND source_key=%s", (tenant_id, key))
            cur.execute("UPDATE sc_contacts SET lead_id=NULL WHERE id=%s", (c_id,))
        elif kind == "session":
            # A chat joined by an exact fact: it becomes a customer of its own.
            sid = u["session_id"]
            import lead_qualify as LQ
            ch = channel_of_session(sid)
            cur.execute("""SELECT contact_person, customer_name FROM merchant_pipeline_leads WHERE id=%s""", (keep["id"],))
            k = cur.fetchone() or {}
            cur.execute("""INSERT INTO merchant_pipeline_leads (tenant_id, customer_name, contact_person, stage, source, notes)
                           VALUES (%s,%s,%s,'new_lead',%s,%s) RETURNING id""",
                        (tenant_id, (k.get("contact_person") or k.get("customer_name") or "New enquiry")[:300],
                         k.get("contact_person"), {"web": "website"}.get(ch, ch),
                         f"Split from {keep['customer_name']}: staff said this {_name(ch).lower()} is a different customer"))
            new_id = cur.fetchone()["id"]
            LQ._stage_history(cur, new_id, None, "new_lead", f"Split from {keep['customer_name']}")
            cur.execute("UPDATE lead_qual_sources SET lead_id=%s WHERE tenant_id=%s AND source_key=%s",
                        (new_id, tenant_id, "chat:" + sid))
            cur.execute("UPDATE sc_contacts SET lead_id=%s WHERE tenant_id=%s AND session_id=%s", (new_id, tenant_id, sid))
            cur.execute("UPDATE sc_pairs SET other_lead_id=%s WHERE id=%s", (new_id, pair_id))
        else:
            return False, "This join can't be undone."
        cur.execute("""UPDATE sc_pairs SET status='apart', undone_by=%s, undone_at=NOW(),
                              reason='Join undone by ' || %s || '. ' || COALESCE(reason,'') WHERE id=%s""",
                    (by[:200], by[:100], pair_id))
        cur.execute("""INSERT INTO merchant_pipeline_stage_history (lead_id, from_stage, to_stage, changed_by, notes)
                       VALUES (%s,%s,%s,%s,%s)""",
                    (keep["id"], keep["stage"], keep["stage"], by[:100], f"Join undone: split back into two customers ({p['channels']})"))
        conn.commit()
        return True, "Split back into two customers."
    except Exception as e:
        conn.rollback()
        print("⚠️ same_customer.undo:", e)
        return False, "Couldn't undo the join. Please try again."
    finally:
        cur.close(); conn.close()


# ── One-off look through existing customers (user, 9 Dec 2026) ──────────────

SCAN_BATCH = 10


def scan_existing(tenant_id: int, batch: int = SCAN_BATCH) -> dict:
    """Once per business: customers already split today go to To check
    (never joined automatically). Last 90 days, newest first, a few customers
    each minute so live chats are never held up. {"done", "found"}."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("INSERT INTO sc_scans (tenant_id, found, finished) VALUES (%s, 0, FALSE) ON CONFLICT DO NOTHING", (tenant_id,))
        cur.execute("SELECT * FROM sc_scans WHERE tenant_id=%s FOR UPDATE", (tenant_id,))
        sc = cur.fetchone()
        if sc["finished"]:
            conn.commit()
            return {"done": True, "found": sc["found"] or 0}
        cur.execute("""SELECT id FROM merchant_pipeline_leads WHERE tenant_id=%s AND created_at >= %s
                         AND COALESCE(dropped_reason,'') <> 'Duplicate' AND COALESCE(outcome,'') <> 'won'
                         AND (%s::int IS NULL OR id < %s)
                        ORDER BY id DESC LIMIT %s""",
                    (tenant_id, datetime.now(timezone.utc) - timedelta(days=LOOK_BACK_DAYS),
                     sc["next_before"], sc["next_before"], batch))
        ids = [r["id"] for r in cur.fetchall()]
        cur.execute("UPDATE sc_scans SET next_before=%s, finished=%s, done_at=NOW() WHERE tenant_id=%s",
                    (min(ids) if ids else sc["next_before"], len(ids) < batch, tenant_id))
        conn.commit()
    finally:
        cur.close(); conn.close()
    found = 0
    for lid in ids:
        try:
            if recognise_lead(tenant_id, lid).get("status") == "to_check":
                found += 1
        except Exception as e:
            print(f"⚠️ same_customer scan tenant={tenant_id} lead={lid}:", e)
    conn, cur = _db()
    try:
        cur.execute("UPDATE sc_scans SET found=COALESCE(found,0)+%s WHERE tenant_id=%s RETURNING found, finished",
                    (found, tenant_id))
        r = cur.fetchone()
        conn.commit()
        return {"done": r["finished"], "found": r["found"]}
    finally:
        cur.close(); conn.close()


# ── The page: Leads › Same customer (phase 6) ────────────────────────────────

def counts(tenant_id: int, since=None, scope_sql: str = "", scope_params: tuple = ()) -> dict:
    """How many in each tab (To check always all; the others since a date when given)."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute(f"""SELECT p.status, count(*) AS n FROM sc_pairs p JOIN merchant_pipeline_leads l ON l.id = p.lead_id
                         WHERE p.tenant_id=%s {scope_sql}
                           AND (%s::timestamptz IS NULL OR p.status='to_check' OR COALESCE(p.decided_at, p.created_at) >= %s)
                         GROUP BY p.status""", (tenant_id, *scope_params, since, since))
        d = {r["status"]: r["n"] for r in cur.fetchall()}
        return {"to_check": d.get("to_check", 0), "joined": d.get("joined", 0), "apart": d.get("apart", 0)}
    finally:
        cur.close(); conn.close()


def pair_heads(tenant_id: int, status: str, scope_sql: str = "", scope_params: tuple = ()) -> list:
    """Just the pair ids in one tab (no conversations): for permission checks."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute(f"""SELECT p.id FROM sc_pairs p JOIN merchant_pipeline_leads l ON l.id = p.lead_id
                         WHERE p.tenant_id=%s AND p.status=%s {scope_sql}""", (tenant_id, status) + tuple(scope_params))
        return cur.fetchall()
    finally:
        cur.close(); conn.close()


def pairs(tenant_id: int, status: str, scope_sql: str = "", scope_params: tuple = ()) -> list:
    """Rows for one tab, newest first, with both sides' names and messages."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute(f"""SELECT p.*, l.customer_name, l.contact_person, l.email, l.phone, l.whatsapp_number, l.source,
                               l.contact_channel, l.product_interest, l.created_at AS lead_created,
                               l.assigned_to, l.assigned_key, l.stage, l.is_opportunity
                          FROM sc_pairs p JOIN merchant_pipeline_leads l ON l.id = p.lead_id
                         WHERE p.tenant_id=%s AND p.status=%s {scope_sql}
                         ORDER BY COALESCE(p.decided_at, p.created_at) DESC LIMIT 100""",
                    (tenant_id, status) + tuple(scope_params))
        rows = [dict(r) for r in cur.fetchall()]
        for r in rows:
            r["a"] = _side_lead(cur, tenant_id, r["lead_id"])
            if r["other_lead_id"]:
                r["b"] = _side_lead(cur, tenant_id, r["other_lead_id"])
            elif r["contact_id"]:
                cur.execute("SELECT * FROM sc_contacts WHERE id=%s", (r["contact_id"],))
                c = cur.fetchone()
                r["b"] = _side_contact(cur, tenant_id, c) if c else None
            elif r["session_id"]:
                r["b"] = _side_session(cur, tenant_id, r["session_id"])
            else:
                r["b"] = None
        rows = [r for r in rows if r["a"] and r["b"]]
        for r in rows:
            r["m"] = _match(r["a"], r["b"])
            r["channels"] = r["channels"] or f"{r['a']['channel']} + {r['b']['channel']}"
            # First contact = the earlier one; the title = a person's name, not an email address.
            wa, wb = r["a"].get("when"), r["b"].get("when")
            r["x"], r["y"] = (r["b"], r["a"]) if (wa and wb and wb < wa) else (r["a"], r["b"])
            r["title"] = next((n for n in (r["a"]["name"], r["b"]["name"]) if n and "@" not in n and n != "Not given"),
                              r["a"]["name"])
        return rows
    finally:
        cur.close(); conn.close()


def _match(a: dict, b: dict) -> dict:
    """The Match column: Same · Similar · Different, blank when one side is missing."""
    def cmp(x, y, loose=True):
        if not (x or "").strip() or not (y or "").strip() or "Not given" in (x, y):
            return ""
        if _norm(x) == _norm(y):
            return "Same"
        if loose and (_name_tokens(x) & _name_tokens(y)):
            return "Similar"
        return "Different"
    out = {"name": cmp(a.get("name"), b.get("name")), "address": cmp(a.get("address"), b.get("address"), False),
           "wants": cmp(a.get("wants"), b.get("wants")), "when": ""}
    if isinstance(a.get("when"), datetime) and isinstance(b.get("when"), datetime):
        d = abs((b["when"] - a["when"]).days)
        out["when"] = "Same day" if d == 0 else (f"{d} day{'s' if d != 1 else ''} apart")
    return out


def _wants(qty, what) -> str:
    qty, what = str(qty or "").strip(), str(what or "").strip()
    return what if qty and qty in what else " ".join(x for x in (qty, what) if x)


def _first_last(convo: list) -> tuple:
    said = _customer_words(convo, 200)
    return (said[0] if said else None), (said[-1] if said else None)


def _side_lead(cur, tenant_id: int, lead_id: int):
    cur.execute("""SELECT id, customer_name, contact_person, email, phone, whatsapp_number, source, contact_channel,
                          product_interest, quantity, created_at, wa_contact_id, outcome, dropped_reason
                     FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s""", (lead_id, tenant_id))
    l = cur.fetchone()
    if not l:
        return None
    convo = _lead_convo(cur, tenant_id, l)
    first, last = _first_last(convo)
    return {"kind": "lead", "id": l["id"], "channel": _name(lead_channel(l)),
            "name": l["contact_person"] or l["customer_name"], "company": l["customer_name"] if l["contact_person"] else "",
            "address": l["email"] or l["phone"] or (("+" + l["whatsapp_number"]) if l["whatsapp_number"] else ""),
            "wants": _wants(l["quantity"], l["product_interest"]),
            "when": (first or {}).get("at") or l["created_at"], "words": (first or {}).get("text") or ""}


def _side_contact(cur, tenant_id: int, c: dict):
    d = _dec(c.get("details_enc"))
    convo = _contact_convo(cur, tenant_id, c)
    first, _last = _first_last(convo)
    return {"kind": "contact", "id": c["id"], "channel": _name(c["channel"]), "name": c["name"] or d.get("contact_person") or "Not given",
            "company": d.get("company") or "", "address": "Not given",
            "wants": _wants(d.get("quantity"), d.get("product_interest") or d.get("requirement")),
            "when": (first or {}).get("at") or c["first_at"], "words": (first or {}).get("text") or ""}


def _side_session(cur, tenant_id: int, session_id: str):
    import sfu_engine
    convo = sfu_engine.conversation(cur, tenant_id, None, "", sessions=[session_id])
    first, _last = _first_last(convo)
    return {"kind": "session", "id": None, "channel": _name(channel_of_session(session_id)), "name": "", "company": "",
            "address": "", "wants": "", "when": (first or {}).get("at"), "words": (first or {}).get("text") or ""}


def for_lead(tenant_id: int, lead_id: int) -> dict:
    """The customer page: joins of this customer, its channels and one history."""
    ensure_tables()
    import sfu_engine, auto_followups as _af
    conn, cur = _db()
    try:
        cur.execute("""SELECT * FROM sc_pairs WHERE tenant_id=%s AND lead_id=%s AND status='joined'
                        ORDER BY decided_at DESC""", (tenant_id, lead_id))
        joins = [dict(r) for r in cur.fetchall()]
        cur.execute("""SELECT id, customer_name, contact_person, email, other_emails, phone, whatsapp_number, wa_contact_id,
                              source, contact_channel FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s""",
                    (lead_id, tenant_id))
        l = cur.fetchone()
        if not l:
            return {}
        phone = _af.digits(l.get("whatsapp_number"))
        if len(phone) < 8:
            phone = _af.person_whatsapp(cur, tenant_id, l["id"], l.get("wa_contact_id"))
        convo = sfu_engine.conversation(cur, tenant_id, l, phone)
        last_by = {}
        for m in convo:
            if m["by"] == "customer":
                last_by[m["channel"]] = m["at"]
        chans = []
        for ch, at in sorted(last_by.items(), key=lambda x: x[1], reverse=True):
            addr = {"email": l.get("email"), "whatsapp": ("+" + phone) if phone else "", "web": "Website chat",
                    "messenger": l.get("contact_person") or l.get("customer_name")}.get(ch) or ""
            chans.append({"channel": _name(ch), "address": addr, "last": at})
        return {"joins": joins, "channels": chans, "history": convo[-80:]}
    finally:
        cur.close(); conn.close()
