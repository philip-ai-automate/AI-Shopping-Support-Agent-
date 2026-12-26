"""
quote_reminders.py — reminders after a quotation (RFQ Agent merge, 26 Dec 2026,
mock-up https://claude.ai/artifact/VZKJdNtoNSPKM3gGzSdVKB, "Follow-up settings"
and "Reminder wording").

A quotation a person approved here carries its own three reminders: the
business's own wording, on the business's own days after the quotation went out.
Approving the quotation covers them, so they never wait in Follow-ups › To
approve. A reply stops them; what is left counts from the last contact. After
the business's number of days with no reply the quotation is marked lost.

Only quotations sent since this was built (data.reminders on the quotation) are
covered. Older ones, and opportunities moved to Quote sent without a quotation
from here, are followed up as before: your AI Agent writes, a person approves.
"""
import datetime as _dt
import json
import re

import data_crypto
from sfu_engine import _db, now

TOKENS = ["First Name", "Quote Number", "Quote Value", "Valid Until", "Quote Link"]
MAX_TEXT = 700
# Seeded once into the starting setup (sfu_presets.guides.reminders); after that
# they come from the database.
_START = ["Hi {{First Name}}, did you get a chance to look at quotation {{Quote Number}}? Happy to answer any questions.",
          "Hi {{First Name}}, your quotation {{Quote Number}} for {{Quote Value}} is still open. You can view or accept it "
          "here: {{Quote Link}}",
          "Hi {{First Name}}, quotation {{Quote Number}} is valid until {{Valid Until}}. Would you like to go ahead?"]
_BASE = {"warn_on": True, "warn_days": 3, "lost_days": 14}
NO_REPLY = "No reply"
AGENT = {"label": "Your AI Agent", "key": "system:followup"}

_ready = False


def ensure_tables():
    global _ready
    if _ready:
        return
    import stage_followups as SF
    SF.ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SET LOCAL lock_timeout = '5s'")
        cur.execute("""CREATE TABLE IF NOT EXISTS quote_reminders (
                           tenant_id  INTEGER PRIMARY KEY,
                           data       JSONB NOT NULL DEFAULT '{}'::jsonb,
                           updated_by VARCHAR(200),
                           updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        cur.execute("""UPDATE sfu_presets SET guides = guides || %s::jsonb
                        WHERE key='default' AND NOT (guides ? 'reminders')""", (json.dumps({"reminders": _START}),))
        conn.commit()
        _ready = True
    except Exception as e:
        conn.rollback()
        print("⚠️ quote_reminders tables:", e)
    finally:
        cur.close(); conn.close()


def _int(v, lo, hi, d):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return d


def start_texts() -> list:
    import stage_followups as SF
    t = (SF.preset().get("guides") or {}).get("reminders") or _START
    return [str(x) for x in t][:3]


def settings(tenant_id: int) -> dict:
    """{texts: [3], warn_on, warn_days, lost_days (0 = never)}"""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT data FROM quote_reminders WHERE tenant_id=%s", (tenant_id,))
        own = (cur.fetchone() or {}).get("data") or {}
        warn = _BASE["warn_days"]
        if "warn_days" not in own:
            # The number of days the business already chose for this notice.
            cur.execute("""SELECT days FROM followup_rules WHERE tenant_id=%s AND trigger='quote_expiring'
                            ORDER BY enabled DESC, position, id LIMIT 1""", (tenant_id,))
            r = cur.fetchone()
            warn = int(r["days"]) if r and r.get("days") is not None else warn
    except Exception as e:
        conn.rollback()
        print("⚠️ quote_reminders settings:", e)
        own, warn = {}, _BASE["warn_days"]
    finally:
        cur.close(); conn.close()
    base = start_texts()
    texts = [str(x or "").strip() for x in (own.get("texts") or [])][:3]
    texts = [(texts[i] if i < len(texts) and texts[i] else base[i]) for i in range(3)]
    return {"texts": texts, "warn_on": bool(own.get("warn_on", True)), "warn_days": _int(own.get("warn_days"), 0, 90, warn),
            "lost_days": _int(own.get("lost_days"), 0, 365, _BASE["lost_days"])}


def save(tenant_id: int, data: dict, actor: str) -> dict:
    s = settings(tenant_id)
    if data.get("texts") is not None:
        t = [re.sub(r"[ \t]+", " ", str(x or "").replace("\r", "")).strip()[:MAX_TEXT] for x in data["texts"]][:3]
        s["texts"] = [(t[i] if i < len(t) and t[i] else s["texts"][i]) for i in range(3)]
    if "warn_on" in data:
        s["warn_on"] = bool(data["warn_on"])
    s["warn_days"] = _int(data.get("warn_days"), 0, 90, s["warn_days"])
    s["lost_days"] = _int(data.get("lost_days"), 0, 365, s["lost_days"])
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO quote_reminders (tenant_id, data, updated_by) VALUES (%s,%s,%s)
                       ON CONFLICT (tenant_id) DO UPDATE SET data=EXCLUDED.data, updated_by=EXCLUDED.updated_by,
                           updated_at=NOW()""", (tenant_id, json.dumps(s), (actor or "")[:200]))
        conn.commit()
    finally:
        cur.close(); conn.close()
    return s


def problem(texts: list) -> str:
    """A placeholder nobody can fill in, or ''."""
    for t in texts:
        for m in re.findall(r"\{\{\s*(.*?)\s*\}\}", t or ""):
            if m not in TOKENS:
                return f"“{{{{{m}}}}}” can't be filled in. Use one of: " + ", ".join("{{%s}}" % x for x in TOKENS) + "."
    return ""


def fill(text: str, v: dict) -> str:
    """The words with this buyer's details. A sentence whose detail is missing is left out."""
    out = []
    for s in re.split(r"(?<=[.!?])\s+", (text or "").strip()):
        need = re.findall(r"\{\{\s*(.*?)\s*\}\}", s)
        if any(not v.get(n) for n in need if n != "First Name"):
            continue
        s = re.sub(r"\{\{\s*(.*?)\s*\}\}", lambda m: v.get(m.group(1)) or "", s)
        out.append(re.sub(r"\s+,", ",", re.sub(r"[ \t]{2,}", " ", s)).strip())
    return " ".join(out).strip()


def on(tenant_id: int) -> bool:
    """Are reminders after a quotation sent for this business?"""
    try:
        import sfu_engine as SE
        import stage_followups as SF
        return SE.is_on(tenant_id) and SF.settings(tenant_id)["stages"]["proposal_sent"]["on"]
    except Exception as e:
        print("⚠️ quote_reminders on:", e)
        return False


def days(tenant_id: int) -> list:
    import stage_followups as SF
    return SF.settings(tenant_id)["stages"]["proposal_sent"]["days"]


def plan(tenant_id: int, sent=None) -> dict:
    """What happens after it is sent, for the pages: {on, days, dates, lost_days, lost_on}."""
    from team_performance import tz_for
    s = settings(tenant_id)
    t = (sent or now()).astimezone(tz_for(tenant_id)).date()
    is_on = on(tenant_id)
    d = days(tenant_id) if is_on else []
    import sfu_engine as SE
    lost = s["lost_days"] if SE.is_on(tenant_id) else 0
    return {"on": is_on, "days": d, "dates": [t + _dt.timedelta(days=x) for x in d],
            "lost_days": lost, "lost_on": t + _dt.timedelta(days=lost) if lost else None}


def current(cur, tenant_id: int, lead_id: int):
    """The quotation out with this customer whose approval covers its reminders, or None."""
    try:
        cur.execute("""SELECT r.id AS request_id, r.buyer_name, r.quote_sent_at, q.id AS qid, q.version, q.sent_by
                         FROM quote_requests r
                         JOIN quotations q ON q.request_id=r.id AND q.tenant_id=r.tenant_id AND q.status='sent'
                        WHERE r.tenant_id=%s AND r.lead_id=%s AND r.status='quote_sent'
                          AND (q.data->>'reminders')::boolean IS TRUE
                        ORDER BY q.sent_at DESC LIMIT 1""", (tenant_id, lead_id))
        return cur.fetchone()
    except Exception as e:
        cur.connection.rollback()
        print("⚠️ quote_reminders current:", e)
        return None


def cover(cur, tenant_id: int, qid: int):
    """Called as the quotation goes out: its approval covers its reminders."""
    cur.execute("""UPDATE quotations SET data = data || '{"reminders": true}'::jsonb WHERE id=%s AND tenant_id=%s""",
                (qid, tenant_id))


def _sent_already(cur, tenant_id: int, lead_id: int, since) -> list:
    cur.execute("""SELECT id, step, status, anchor, sent_at, COALESCE(decided_at, created_at) AS at FROM sfu_items
                    WHERE tenant_id=%s AND lead_id=%s AND stage='proposal_sent' AND kind IN ('ai','call') AND step >= 0
                      AND created_at >= %s ORDER BY created_at""", (tenant_id, lead_id, since))
    return cur.fetchall()


def values(cur, tenant_id: int, lead: dict) -> dict:
    import auto_followups as AF
    f = AF.quote_fields(cur, tenant_id, lead["id"])
    name = (lead.get("contact_person") or "").split(" ")[0]
    return {"First Name": name or "there", "Quote Number": f["quote_number"], "Quote Value": f["quote_value"],
            "Valid Until": f["quote_valid_until"], "Quote Link": f["quote_link"]}


def _in_their_language(tenant_id: int, sit: dict, text: str) -> str:
    """The business's own words, translated only when the buyer writes another language."""
    try:
        import quote_questions as QN
        return QN._in_their_words(sit, text, False)[0] or text
    except Exception as e:
        print("⚠️ reminder language:", e)
        return text


def check(cur, tenant_id: int, lead: dict, sit: dict, conf: dict, q: dict, cache: dict) -> str:
    """One customer with a quotation out: the next reminder, or marked lost."""
    import sfu_engine as SE
    s = cache.setdefault(("qrem", tenant_id), None) or settings(tenant_id)
    cache[("qrem", tenant_id)] = s
    t = now()
    anchor = sit["anchor"]
    if s["lost_days"] and t >= anchor + _dt.timedelta(days=s["lost_days"]):
        hd = SE.human_date(cur, tenant_id, lead["id"])
        if not hd or hd["due_date"] <= SE._today(tenant_id):
            cur.connection.commit()
            import quote_requests as QR
            ok, words = QR.close(tenant_id, q["request_id"], NO_REPLY, dict(AGENT))
            if ok:
                _tell_lost(cur, tenant_id, lead, q, s["lost_days"])
                return "marked lost: no reply"
            print(f"⚠️ quote_reminders lost R{q['request_id']}:", words)
    if not conf.get("on"):
        return "stage off"
    dd = [int(x) for x in conf.get("days") or []]
    had = _sent_already(cur, tenant_id, lead["id"], q["quote_sent_at"] - _dt.timedelta(minutes=5))
    if any(h["status"] in ("approved", "sending", "waiting", "todo") for h in had):
        return "one is already on its way"
    k = len([h for h in had if h["status"] in ("sent", "done", "failed", "skipped")])
    if k >= len(dd):
        return "all reminders sent"
    due = anchor + _dt.timedelta(days=dd[k])
    if had and had[-1]["anchor"] == anchor:
        due = max(due, (had[-1]["sent_at"] or had[-1]["at"]) + _dt.timedelta(days=dd[k] - dd[k - 1] if k else dd[0]))
    by = "quote"
    hd = SE.human_date(cur, tenant_id, lead["id"])
    if hd:
        if SE._today(tenant_id) < hd["due_date"]:
            due, by = SE._day_start(hd["due_date"], tenant_id), hd["set_by_name"] or "your team"
        else:
            due = t
    if t < due:
        lead["_next"] = {"stage": "proposal_sent", "step": k, "tier": None, "by": by, "due": due}
        return "not due yet"
    if t - due > _dt.timedelta(days=SE.LATE_START_DAYS):
        return "too late to remind now"
    chan = SE.pick_channel(cur, tenant_id, lead, sit)
    if chan and chan[0] == "email" and not SE._email_ok(cur, tenant_id, lead):
        other = SE.pick_channel(cur, tenant_id, lead, sit, no_email=True)
        if not other or other[0] == "phone":
            return SE._email_wait(cur, tenant_id, lead)
        chan = other
    if not chan:
        return "no way to reach them"
    SE._email_unwait(cur, tenant_id, lead["id"])
    channel, kind = chan[0], chan[1]
    v = values(cur, tenant_id, lead)
    text = s["texts"][min(k, 2)]
    subject = body = ""
    if kind == "ai":
        body = _in_their_language(tenant_id, sit, fill(text, v))
        subject = f"Your quotation {v['Quote Number']}" if channel == "email" else ""
        if not body:
            return "the reminder has no words to send"
    first = v["First Name"] if v["First Name"] != "there" else "The buyer"
    why = f"{['1st', '2nd', '3rd'][min(k, 2)]} of {len(dd)} reminders for quotation {v['Quote Number']}. " \
          + (f"Covered by the approval of the quotation." if kind == "ai" else f"{first} hasn't answered. Call them.")
    send_at, tz = SE._send_time(tenant_id, sit["phone"], cache)
    to = lead.get("email") if channel == "email" else (lead.get("phone") or sit["phone"]) if channel == "phone" else sit["phone"]
    cur.execute("""INSERT INTO sfu_items (tenant_id, lead_id, stage, step, anchor, channel, kind, template, status,
                                          subject_enc, body_enc, used, why, to_addr, send_at, tz_name, assigned_key,
                                          decided_by, decided_at)
                   VALUES (%s,%s,'proposal_sent',%s,%s,%s,%s,FALSE,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (tenant_id, lead_id, stage, anchor, step) DO NOTHING RETURNING id""",
                (tenant_id, lead["id"], k, anchor, channel, kind, "approved" if kind == "ai" else "todo",
                 data_crypto.enc(subject) if subject else None, data_crypto.enc(body) if body else None,
                 json.dumps(["Quotation " + v["Quote Number"]]), why, to or None, send_at, tz, lead.get("assigned_key"),
                 (q.get("sent_by") or "") if kind == "ai" else None,
                 t - _dt.timedelta(minutes=SE.UNDO_MINUTES) if kind == "ai" else None))
    got = cur.fetchone()
    if got and hd:
        cur.execute("""UPDATE lead_followups SET done_at=NOW(), done_by_key='system:followup', done_by_name='Your AI Agent',
                              done_action='ai_followup' WHERE id=%s AND done_at IS NULL""", (hd["id"],))
    return "added" if got else "already added"


def _tell_lost(cur, tenant_id: int, lead: dict, q: dict, n: int):
    try:
        import auto_followups as AF
        who = lead.get("contact_person") or lead.get("customer_name") or "The buyer"
        AF.notify(cur, tenant_id, lead.get("assigned_key") or "owner", f"qlost:{q['qid']}"[:120],
                  f"Quotation marked lost: {who} didn't reply",
                  [f"{who} hasn't replied for {n} days, so the quotation was marked lost. You can reopen it."],
                  lead_id=lead["id"], link=f"{AF.PORTAL}/rfq-agent/requests/{q['request_id']}")
        cur.connection.commit()
    except Exception as e:
        print("⚠️ quote_reminders tell lost:", e)
