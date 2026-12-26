"""
stage_followups.py — AI Agent follow-up for each stage (8 Dec 2026).

Approved mock-up https://claude.ai/artifact/WaucrJbDvUV47FJm8tGnr4 and plan
https://claude.ai/artifact/NpQEv6m8iYyij6BthCQjud ("Follows up", job 3).

When a customer goes quiet in a stage that has follow-up switched on, your AI
Agent writes a follow-up for that customer, from their own conversation, on
the channel they wrote on. It NEVER sends on its own: staff approve every
follow-up (always on, no setting to switch it off).

Every business setting lives in the database, never in the code:
  sfu_presets   — PhiXtra's ready-made starting setups (B2B supplier, Shop,
                  Services): stages on/off, timing, starting writing guides and
                  sample customers for the preview. Seeded once, then edited in
                  Admin. A business picks one; it never overwrites a guide the
                  business has edited.
  sfu_settings  — one row per business: which setup, each stage's switch and
                  timing, who approves, what happens after the last follow-up.
                  Sending hours and days are the business's existing follow-up
                  hours (followup_settings, auto_followups.py).
  sfu_guides    — the business's own writing guide per stage (only when edited).

Stage keys: 'lead' (an enquiry that is not a deal yet) and the Sales Pipeline
stages from merchant_pipeline.py. 'new_lead' (New Opportunity) never messages
the customer: it reminds the salesperson instead.
"""
import copy
import datetime as _dt
import json
import re

import psycopg2.extras

from db import get_db_connection

# Stages that can follow up, in pipeline order. Names come from the business's
# own stage names (merchant_pipeline.get_effective_stage_labels) at show time.
# Enquiry to order (9 Dec 2026): Lead → Quote requested → Quote sent → Due again.
# new_lead / contacted / negotiating were merged into the new steps.
STAGES = ["lead", "qualified", "proposal_sent", "due_again"]
REMIND_ONLY = {"new_lead", "due_again"}   # no message to the customer: the team is reminded
ORDER_AGAIN_DAYS = 90                     # starting point: days after the last order
STOP_WORDS = ("won", "lost", "dropped", "not_a_fit")
STAGE_WHEN = {    # what the customer did before going quiet (the "Follow-up starts when…" column)
    "lead": "Asked about a product or service",
    "qualified": "Asked for a quote",
    "proposal_sent": "A quote or proposal was sent",
    "due_again": "The number of days since their last order has passed",
}
APPROVERS = [("assigned", "The person the opportunity is assigned to"), ("owner", "The owner"), ("either", "Either of them")]
AFTER_LAST = [("keep", "Keep the opportunity open and tell the person it is assigned to"), ("lost", "Move the opportunity to Lost")]
MAX_STEPS = 3

_tables_ready = False


def _db():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


# ── Seed: PhiXtra's starting setups (written to sfu_presets once; edited in Admin) ──

SIG_MODES = [("each", "Each person's own"), ("one", "One signature for the whole business")]

# 8 Dec 2026 (mock-up boards 1 + 2): no ready-made business types and no
# PhiXtra-written goals. One starting setup for every business: which stages
# follow up and when. Your AI Agent works out each follow-up itself from the
# conversation, the stage and the business's own information.
_DEFAULT_STAGES = {"lead": {"on": True, "days": [1, 3, 7]}, "qualified": {"on": True, "days": [1, 3, 7]},
                   "proposal_sent": {"on": True, "days": [2, 5, 8]}, "due_again": {"on": True, "days": [ORDER_AGAIN_DAYS]}}
DEFAULT_PRESET = "default"
MAX_NOTE = 1000


def ensure_tables():
    """New tables only (no ALTER on hot tables), short lock timeout, then the
    starting setups are seeded once (never overwritten: Admin edits stay)."""
    global _tables_ready
    if _tables_ready:
        return
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("SET LOCAL lock_timeout = '5s'")
        cur.execute("""CREATE TABLE IF NOT EXISTS sfu_presets (
                           key         VARCHAR(30) PRIMARY KEY,
                           label       VARCHAR(80) NOT NULL,
                           hint        TEXT NOT NULL DEFAULT '',
                           position    INTEGER NOT NULL DEFAULT 0,
                           stages      JSONB NOT NULL DEFAULT '{}'::jsonb,
                           guides      JSONB NOT NULL DEFAULT '{}'::jsonb,
                           samples     JSONB NOT NULL DEFAULT '[]'::jsonb,
                           active      BOOLEAN NOT NULL DEFAULT TRUE,
                           updated_by  VARCHAR(200),
                           updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        cur.execute("""CREATE TABLE IF NOT EXISTS sfu_settings (
                           tenant_id   INTEGER PRIMARY KEY,
                           preset      VARCHAR(30) NOT NULL DEFAULT 'b2b',
                           stages      JSONB NOT NULL DEFAULT '{}'::jsonb,
                           approver    VARCHAR(12) NOT NULL DEFAULT 'assigned',
                           after_last  VARCHAR(8) NOT NULL DEFAULT 'keep',
                           updated_by  VARCHAR(200),
                           updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        cur.execute("""CREATE TABLE IF NOT EXISTS sfu_guides (
                           tenant_id   INTEGER NOT NULL,
                           stage       VARCHAR(30) NOT NULL,
                           guide       JSONB NOT NULL,
                           updated_by  VARCHAR(200),
                           updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           PRIMARY KEY (tenant_id, stage))""")
        cur.execute("""INSERT INTO sfu_presets (key, label, hint, position, stages, guides, samples, updated_by)
                       VALUES (%s,'Every business','',0,%s,'{}'::jsonb,'[]'::jsonb,'Seeded by PhiXtra')
                       ON CONFLICT (key) DO NOTHING""",
                    (DEFAULT_PRESET, json.dumps(_DEFAULT_STAGES)))
        # RFQ Agent merge (26 Dec 2026): the starting days changed, once, for
        # businesses that haven't chosen their own.
        cur.execute("""UPDATE sfu_presets SET stages=%s, updated_at=NOW() WHERE key=%s AND stages->'due_again'->'days' = '[1, 3, 7]'""",
                    (json.dumps(_DEFAULT_STAGES), DEFAULT_PRESET))
        # The old ready-made business types (B2B supplier, Shop, Services) are retired.
        cur.execute("UPDATE sfu_presets SET active=FALSE WHERE key <> %s AND active", (DEFAULT_PRESET,))
        conn.commit()
        _tables_ready = True
    except Exception as e:
        conn.rollback()
        print("⚠️ stage_followups.ensure_tables error:", e)
    finally:
        conn.close()


# ── Reading and cleaning ─────────────────────────────────────────────────────

def presets() -> list:
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM sfu_presets WHERE active ORDER BY position, key")
        return [dict(r) for r in cur.fetchall()]
    finally:
        cur.close(); conn.close()


def preset(key: str = None) -> dict:
    """The one starting setup (the key is ignored: no business types)."""
    key = DEFAULT_PRESET
    ps = presets()
    return next((p for p in ps if p["key"] == key), None) or next((p for p in ps if p["key"] == DEFAULT_PRESET), None) \
        or (ps[0] if ps else {"key": DEFAULT_PRESET, "label": "", "stages": {}, "guides": {}, "samples": []})


def _days(raw, n_max=MAX_STEPS, top=60) -> list:
    out = []
    for d in (raw or [])[:n_max]:
        try:
            d = int(d)
        except (TypeError, ValueError):
            continue
        if 1 <= d <= top:
            out.append(d)
    out = sorted(set(out))
    return out


def clean_stage(raw: dict, base: dict, stage: str) -> dict:
    raw = raw or {}
    # A stage added after the starting setup was saved (Due again, 9 Dec 2026)
    # starts from the code's starting setup.
    base = base or _DEFAULT_STAGES.get(stage) or {"on": False, "days": [1, 3, 7]}
    on = bool(raw.get("on", base.get("on")))
    days = _days(raw.get("days")) or _days(base.get("days")) or ([1] if stage in REMIND_ONLY else [1, 3, 7])
    if stage == "due_again":
        # One number: days after the last order. A list of days is the old kind of
        # setting (days of quiet at this stage), so it starts again from 90.
        own = raw.get("days") if isinstance(raw.get("days"), list) and len(raw.get("days")) == 1 else base.get("days")
        days = (_days(own, 1, 730) if isinstance(own, list) and len(own) == 1 else []) or [ORDER_AGAIN_DAYS]
    elif stage in REMIND_ONLY:
        days = days[:1]
    return {"on": on, "days": days}


def settings(tenant_id: int) -> dict:
    """The business's follow-up settings, filled in from its starting setup."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM sfu_settings WHERE tenant_id=%s", (tenant_id,))
        row = dict(cur.fetchone() or {})
    finally:
        cur.close(); conn.close()
    p = preset(row.get("preset") or DEFAULT_PRESET)
    own = row.get("stages") or {}
    stages = {s: clean_stage(own.get(s), (p.get("stages") or {}).get(s), s) for s in STAGES}
    return {"preset": p["key"], "preset_label": p.get("label", ""), "stages": stages,
            "approver": row.get("approver") if row.get("approver") in dict(APPROVERS) else "assigned",
            "after_last": row.get("after_last") if row.get("after_last") in dict(AFTER_LAST) else "keep",
            "saved": bool(row), "updated_by": row.get("updated_by"), "updated_at": row.get("updated_at")}


def save_settings(tenant_id: int, data: dict, actor: str) -> dict:
    ensure_tables()
    cur_s = settings(tenant_id)
    p = preset(data.get("preset") or cur_s["preset"])
    stages = {}
    for s in STAGES:
        raw = (data.get("stages") or {}).get(s)
        stages[s] = clean_stage(raw, cur_s["stages"].get(s), s) if raw is not None else cur_s["stages"][s]
    approver = data.get("approver") if data.get("approver") in dict(APPROVERS) else cur_s["approver"]
    after_last = data.get("after_last") if data.get("after_last") in dict(AFTER_LAST) else cur_s["after_last"]
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO sfu_settings (tenant_id, preset, stages, approver, after_last, updated_by, updated_at)
                       VALUES (%s,%s,%s,%s,%s,%s,NOW())
                       ON CONFLICT (tenant_id) DO UPDATE SET preset=EXCLUDED.preset, stages=EXCLUDED.stages,
                           approver=EXCLUDED.approver, after_last=EXCLUDED.after_last,
                           updated_by=EXCLUDED.updated_by, updated_at=NOW()""",
                    (tenant_id, p["key"], json.dumps(stages), approver, after_last, (actor or "")[:200]))
        conn.commit()
    finally:
        cur.close(); conn.close()
    return settings(tenant_id)


def clean_guide(raw: dict, base: dict = None) -> dict:
    """A stage's optional note from the business, in its own words (boards 1 + 2)."""
    raw = raw or {}
    note = str(raw.get("note") or "").replace("\r", "").strip()
    return {"note": re.sub(r"\n{3,}", "\n\n", note)[:MAX_NOTE]}


def guides(tenant_id: int, s: dict = None) -> dict:
    """{stage: {"note", "edited"}}: the business's optional note per stage (empty to start)."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT stage, guide FROM sfu_guides WHERE tenant_id=%s", (tenant_id,))
        own = {r["stage"]: r["guide"] for r in cur.fetchall()}
    finally:
        cur.close(); conn.close()
    out = {}
    for st in STAGES:
        if st in REMIND_ONLY:
            continue
        g = clean_guide(own.get(st))
        g["edited"] = bool(g["note"])
        out[st] = g
    return out


def save_guide(tenant_id: int, stage: str, raw: dict, actor: str) -> dict:
    """Save (or, when empty, remove) the business's note for a stage."""
    if stage not in STAGES or stage in REMIND_ONLY:
        raise ValueError("stage")
    g = clean_guide(raw)
    conn, cur = _db()
    try:
        if g["note"]:
            cur.execute("""INSERT INTO sfu_guides (tenant_id, stage, guide, updated_by, updated_at) VALUES (%s,%s,%s,%s,NOW())
                           ON CONFLICT (tenant_id, stage) DO UPDATE SET guide=EXCLUDED.guide, updated_by=EXCLUDED.updated_by,
                               updated_at=NOW()""", (tenant_id, stage, json.dumps(g), (actor or "")[:200]))
        else:
            cur.execute("DELETE FROM sfu_guides WHERE tenant_id=%s AND stage=%s", (tenant_id, stage))
        conn.commit()
    finally:
        cur.close(); conn.close()
    g["edited"] = bool(g["note"])
    return g


def stage_names(tenant_id: int) -> dict:
    import merchant_pipeline as mp
    labels = mp.get_effective_stage_labels(tenant_id)
    names = {s: labels.get(s, s) for s in STAGES}
    names["stops"] = ", ".join(labels.get(k, k) for k in STOP_WORDS)
    return names


def day_words(days: list) -> str:
    if not days:
        return ""
    if len(days) == 1:
        return f"After {days[0]} day" + ("s" if days[0] != 1 else "")
    return "After " + ", ".join(str(d) for d in days[:-1]) + " and " + str(days[-1]) + " days"


# ── Your AI Agent writes one follow-up ───────────────────────────────────────

CHANNEL_WORDS = {"email": "email", "whatsapp": "WhatsApp message", "messenger": "Facebook Messenger message",
                 "instagram": "Instagram message"}
# Board 10 (8 Dec 2026): why the customer went quiet. Only from their own words.
HOLDUPS = [("comparing", "Comparing suppliers"), ("price", "The price"), ("approval", "Waiting for approval"),
           ("date", "Waiting for a date"), ("details", "Needs more details")]
NOT_CLEAR = "Not clear yet"


def _ask(prompt: str) -> dict:
    import ai_designer as D
    client = D._client("followup", "platform")
    resp = client.chat.completions.create(**__import__("ai_models").cache_args("followup"), model=__import__("ai_models").model("followup", D.TEXT_MODEL), messages=[{"role": "user", "content": prompt}],
                                          response_format={"type": "json_object"})
    __import__("ai_models").log_call("followup", resp)
    return json.loads(resp.choices[0].message.content or "{}")


TEMP_TONE = {
    "hot": "This customer is very interested (Hot): be direct and move to the next step now (the quote, the order, "
           "confirming the details). No small talk.",
    "warm": "This customer is interested (Warm): answer what is still open and ask the one thing that is missing.",
    "cold": "This customer is not very interested right now (Cold): keep it short and light, no pressure, and give "
            "them an easy way to reply.",
}


def write(note: str, stage: str, stage_name: str, step: int, channel: str, customer: dict, business: dict,
          earlier: list = None, language: str = "", staff_notes: list = None, planned: str = "", ask: str = "",
          handoff_rules: list = None) -> dict:
    """One follow-up, written fresh for this customer (mock-up boards 2 + 10).

    Your AI Agent works out what this follow-up should do from the customer's
    conversation, the deal's stage and the business's own information. The
    business may add a note for the stage. Nothing is sent here.

    customer: {name, facts, conversation: [(who, words)], quote: {...} or None}
    business: {name, sender, about, offers, b2b}
    planned:  the customer's own words about a date, when this follow-up was
              planned for it (so it isn't planned again).
    Returns {"subject", "body", "used", "holdup", "holdup_words", "date", "date_words", "quote_summary"}.
    """
    step = max(0, min(MAX_STEPS - 1, int(step or 0)))
    ch = CHANNEL_WORDS.get(channel, "message")
    convo = "\n".join(f"{w}: {t}" for w, t in (customer.get("conversation") or [])[-30:])
    biz_name = business.get("name") or "the business"
    lines = [
        f"You are the AI Agent for {biz_name}. Write follow-up number {step + 1} of {MAX_STEPS} to one customer "
        f"who went quiet. The opportunity is at the stage \"{stage_name}\" ({STAGE_WHEN.get(stage, '')}).",
        (f"Channel: {ch}. Write as {business['sender']} from {biz_name}." if business.get("sender") else
         f"Channel: {ch}. Write as the team at {biz_name} (no person's name)."),
        "First work out what this follow-up should do for this customer at this stage: answer what is still "
        "unanswered, deal with what is holding them up, and offer the one next step that fits how this business "
        "sells (for example a quote, a booking or an order). Each follow-up says something new.",
        "ALWAYS, NO EXCEPTIONS: use only facts from the conversation, the quote and the business information below. "
        "Never make up a price, discount, delivery date, stock or anything else. When you are not sure of a fact, "
        "say a member of staff will confirm it.",
    ]
    if business.get("about"):
        lines.append("The business's own information:\n" + business["about"][:3500])
    if business.get("offers"):
        lines.append("Some of what the business offers: " + "; ".join(business["offers"][:15]) + ".")
    lines += [
        f"The customer's name: {customer.get('name') or 'not known (greet them without a name)'}.",
        "What the customer asked for:",
        "\n".join("- " + f for f in (customer.get("facts") or [])) or "- (no details)",
    ]
    q = customer.get("quote")
    if q:
        lines.append(f"The quote they were sent: {q['words']}.")
    if convo:
        lines.append("The conversation so far, oldest first:\n" + convo[:6000])
        if "Team's note of a call or meeting" in convo:
            # Board 18 (10 Dec 2026): calls and meetings your team logged.
            lines.append("Lines marked \"Team's note of a call or meeting\" are what the business's team wrote down after "
                         "talking to the customer by phone or in person. Build on them (for example \"as we discussed\"), "
                         "but never quote them as the customer's own writing and never use them for what is holding "
                         "the customer up.")
    if note:
        lines.append("What the business wants you to know at this stage (follow it):\n" + note[:MAX_NOTE])
    if staff_notes:
        lines.append("Learn from the business's staff (avoid these mistakes):\n" + "\n".join("- " + n for n in staff_notes[:6]))
    if earlier:
        lines.append("Follow-ups already sent (do not repeat them):\n" + "\n---\n".join(e[:800] for e in earlier[-3:]))
    if planned:
        lines.append(f"This follow-up was planned for the date the customer gave: \"{planned}\". That time has come.")
    if ask:
        # Board 13 (9 Dec 2026): not sure → your AI Agent asks the customer.
        lines.append("Your only job in this message: ask the customer this one question, briefly and politely, in "
                     f"your own words: \"{ask[:300]}\". Nothing else, no other follow-up, no promises.")
    # Board 15 (9 Dec 2026): the tone follows Hot / Warm / Cold.
    temp = customer.get("temperature") or ""
    if temp in TEMP_TONE:
        lines.append(TEMP_TONE[temp])
    lines += [
        "Rules: address the customer by first name; be specific to what they asked for; one clear question or next "
        "step; never \"just checking in\" with nothing new; say \"products and services\", never \"products\" alone, "
        "when talking in general; never mention that you are an AI unless asked. Under 120 words.",
        ("Write it in this language: " + language + ".") if language else "Write in the language the customer wrote in.",
        ("This is an email: a short subject line about what they asked for is required. Sign off with "
         + ("the salesperson's first name and the business name on their own lines." if business.get("sender")
            else "the business name only.")) if channel == "email" else
        ("This is a chat message: no subject. Sign with "
         + ("the first name and business name on one line." if business.get("sender") else "the business name only.")),
        "Never sign with any other person's name.",
        "Also say what is holding them up, ONLY if the customer's own words say it: one of "
        + ", ".join(k for k, _ in HOLDUPS) + ". Copy their exact words. If they didn't say why, use \"\".",
        ("" if planned else
         "If the customer said when to talk again or when they will be ready (a day or date in the future), give "
         "that date as YYYY-MM-DD and copy their exact words. A team's note of a call or meeting counts here: then "
         "copy the note's exact words. Otherwise \"\"."),
        ("If the customer buys for a business or someone else decides, set quote_summary to true: write one short "
         "line introducing it (for example: here is a short summary you can forward), then the line [QUOTE SUMMARY] on "
         "its own, before your sign-off. It is filled in from the quote; never write the summary yourself and never "
         "offer to send one. Otherwise set quote_summary to false and leave the line out." if q else ""),
        (("The business's Handoff Rules (when one fits, a person on the team must take over instead of a "
          "follow-up):\n" + "\n".join("- " + r for r in handoff_rules[:20]) +
          "\nCheck ONLY the customer's own messages since a person on the business's team last wrote (the AI Agent's own chat replies don't count). If one rule clearly fits, copy that "
          "rule's exact text into handoff_rule and the customer's exact words into handoff_words. Never guess: "
          "if no rule clearly fits, use \"\" for both.") if handoff_rules else ""),
        f"Today is {_dt.date.today().isoformat()}.",
        'Answer only JSON: {"subject": "...", "body": "...", "used": ["the customer\'s needs you used, short"], '
        '"holdup": "", "holdup_words": "", "date": "", "date_words": "", "quote_summary": false, '
        '"handoff_rule": "", "handoff_words": ""}',
    ]
    r = _ask("\n".join(x for x in lines if x))
    body = str(r.get("body") or "").strip()
    subject = str(r.get("subject") or "").strip()[:150]
    if channel == "email" and body and not subject:
        want = next((f.split(":", 1)[1].strip() for f in (customer.get("facts") or []) if f.lower().startswith("interested in:")), "")
        subject = (f"Your enquiry about {want}" if want else f"Following up from {biz_name}")[:150]
    return {"subject": "" if channel != "email" else subject, "body": body[:4000],
            "used": [str(x)[:160] for x in (r.get("used") or [])][:8],
            "holdup": str(r.get("holdup") or "").strip().lower(), "holdup_words": str(r.get("holdup_words") or "").strip()[:300],
            "date": str(r.get("date") or "").strip()[:10], "date_words": str(r.get("date_words") or "").strip()[:300],
            "quote_summary": bool(r.get("quote_summary")) and bool(q),
            "handoff_rule": str(r.get("handoff_rule") or "").strip()[:300] if handoff_rules else "",
            "handoff_words": str(r.get("handoff_words") or "").strip()[:500] if handoff_rules else ""}


QUOTE_STAGES = ("proposal_sent", "negotiating")


def business_info(tenant_id: int) -> dict:
    """The business's name, its own information (About your business, which
    also holds what the website reader found) and some of what it offers."""
    conn, cur = _db()
    try:
        cur.execute("SELECT name FROM tenants WHERE id=%s", (tenant_id,))
        r = cur.fetchone() or {}
        out = {"name": (r.get("name") or "").strip(), "about": "", "offers": [], "b2b": False}
        try:
            cur.execute("""SELECT title, content FROM documents WHERE tenant_id=%s AND type='store_info'
                            ORDER BY id""", (tenant_id,))
            out["about"] = "\n\n".join(f"{d['title']}:\n{(d['content'] or '').strip()}" for d in cur.fetchall()
                                       if (d["content"] or "").strip())[:4000]
            cur.execute("""SELECT title FROM documents WHERE tenant_id=%s AND type='product' AND title IS NOT NULL
                            ORDER BY updated_at DESC NULLS LAST LIMIT 15""", (tenant_id,))
            out["offers"] = [d["title"][:80] for d in cur.fetchall()]
            cur.execute("SELECT COALESCE(is_b2b, FALSE) AS b FROM company_profiles WHERE tenant_id=%s", (tenant_id,))
            b = cur.fetchone()
            out["b2b"] = bool(b and b["b"])
        except Exception as e:
            conn.rollback()
            print("⚠️ follow-up business info:", e)
        return out
    finally:
        cur.close(); conn.close()
