"""Set up your AI Agent (11 Dec 2026, mock-up SCQPk3iYZJNF71rVHLkWW4).

The About your business page became the ONE place for everything the AI Agent
needs. Settings that lived on other pages are MOVED here (not copied):
business country / selling currency / time zone (Account Settings), team hours
(Customise chat box), payment terms (Quotation design), Chat Translation
(Account Settings), hand-over rules (AI Agent › Handoff Rules) and the
messages a customer gets while a reply waits for the team (guardrail).
Their storage stays where it was, so everything that reads them keeps working.
"""
import json
import re

from db import get_db_connection

DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[03]0$")   # same as Customise chat box: on the hour or half hour

# Held-reply messages (decision 7.3): the business may change the wording.
HOLD_OPEN_STD = "Thanks, I'm checking this with the team, who'll reply here as soon as they're available."
HOLD_CLOSED_STD = "I've passed this to our sales team. They're back at [day and time] and will reply then."
HOLD_TOKEN = "[day and time]"
HOLD_MAX = 300


def _conn():
    return get_db_connection()


# ── Business details: country, selling currency, time zone ─────────────────
def details(tenant_id: int) -> dict:
    conn = _conn()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT business_country, timezone FROM customers WHERE tenant_id=%s
                        ORDER BY id LIMIT 1""", (int(tenant_id),))
        r = cur.fetchone()
        r = (r if isinstance(r, (list, tuple)) else (r.get("business_country"), r.get("timezone"))) if r else (None, None)
        cur.execute("SELECT selling_currency FROM tenants WHERE id=%s", (int(tenant_id),))
        c = cur.fetchone()
        cur_code = (c[0] if isinstance(c, (list, tuple)) else (c or {}).get("selling_currency")) if c else None
    finally:
        conn.close()
    import staff_activity
    tz = staff_activity.tenant_tz_name(int(tenant_id))
    return {"country": (r[0] or "") if r else "", "tz_saved": (r[1] or "") if r else "", "tz": tz,
            "currency": cur_code or "", "tz_choices": staff_activity.tz_choices(int(tenant_id))}


def save_details(tenant_id: int, form, actor: str) -> list:
    """Country, currency and time zone from the setup page. Returns warnings."""
    warns = []
    import phonenumbers
    country = (form.get("business_country") or "").strip().upper()
    if country and country not in phonenumbers.SUPPORTED_REGIONS:
        country = ""
    tz = (form.get("timezone") or "").strip()
    if tz:
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(tz)
        except Exception:
            tz = ""
    conn = _conn()
    try:
        cur = conn.cursor()
        if country:
            cur.execute("UPDATE customers SET business_country=%s WHERE tenant_id=%s", (country, int(tenant_id)))
        if tz:
            cur.execute("UPDATE customers SET timezone=%s WHERE tenant_id=%s", (tz, int(tenant_id)))
        conn.commit()
    finally:
        conn.close()
    try:
        import staff_activity
        staff_activity._tenant_tz.pop(int(tenant_id), None)
        from portal_routes import _tenant_country_cache
        _tenant_country_cache.clear()
    except Exception:
        pass
    code = (form.get("selling_currency") or "").strip().upper()
    if code:
        import selling_currency as SC
        if code in SC.currency_codes():
            res = SC.save_settings(int(tenant_id), code, None, None)
            if res.get("changed"):
                try:
                    from portal_routes import insert_audit_log
                    insert_audit_log(action="selling_currency_set", tenant_id=int(tenant_id),
                                     details={"selling_currency": code, "old": res.get("old"), "from": "setup_page"})
                except Exception:
                    pass
                if res.get("rates_cleared"):
                    warns.append(f"Your own exchange rates were cleared because they were set for {res.get('old')}.")
    return warns


# ── Team hours (were in Customise chat box) ──────────────────────────────────
def hours(tenant_id: int) -> dict:
    import chatbox_settings as CB
    cb = CB.get(int(tenant_id))
    return {"on": cb["hours_on"], "days": cb["hours"], "tz": cb["tz"]}


def hours_from_form(form) -> tuple[bool, list, list]:
    on = form.get("hours_on") == "1"
    days, errs = [], []
    for i in range(7):
        f = (form.get(f"hr_from{i}") or "09:00").strip()
        t = (form.get(f"hr_to{i}") or "17:30").strip()
        d_on = form.get(f"hr_on{i}") == "1"
        f = f if _TIME_RE.match(f) else "09:00"
        t = t if _TIME_RE.match(t) else "17:30"
        if d_on and t <= f:
            errs.append(f"{DAYS[i]}: the closing time must be after the opening time.")
        days.append({"on": d_on, "from": f, "to": t})
    if on and not any(d["on"] for d in days):
        errs.append("Tick at least one day your team works.")
    return on, days, errs


def save_hours(tenant_id: int, on: bool, days: list, actor: str) -> None:
    import chatbox_settings as CB
    conn = _conn()
    try:
        cur = conn.cursor()
        CB.ensure(cur)
        cur.execute("""INSERT INTO chatbox_settings (tenant_id, hours_on, hours, hours_tz, updated_at, updated_by)
                       VALUES (%s, %s, %s, %s, NOW(), %s)
                       ON CONFLICT (tenant_id) DO UPDATE SET hours_on=EXCLUDED.hours_on, hours=EXCLUDED.hours,
                             hours_tz=EXCLUDED.hours_tz, updated_at=NOW(), updated_by=EXCLUDED.updated_by""",
                    (int(tenant_id), bool(on), json.dumps(days), CB.tz_name(int(tenant_id)), (actor or "")[:120]))
        conn.commit()
    finally:
        conn.close()


def hours_line(h: dict) -> str:
    """Mon–Fri 9:00–17:30 style summary for the step's sub line."""
    if not h.get("on"):
        return ""
    fmt = lambda x: x[1:] if x.startswith("0") else x
    parts = []
    for i, d in enumerate(h["days"]):
        parts.append(f"{DAYS[i][:3]} {fmt(d['from'])}–{fmt(d['to'])}" if d["on"] else None)
    shown = [p for p in parts if p]
    return ", ".join(shown[:3]) + ("…" if len(shown) > 3 else "")


def migrate_old_about_hours(conn=None) -> int:
    """Decision 7.1: old About page hours are copied ONCE into the team hours of
    businesses that have no team hours set, then removed from the About record.
    Only lines that read as 'H:MM – H:MM' or 'Closed' are copied; anything else
    stays visible in Anything else so nothing is lost."""
    own = conn is None
    conn = conn or _conn()
    moved = 0
    try:
        cur = conn.cursor()
        cur.execute("SET LOCAL lock_timeout = '3s'")
        cur.execute("""SELECT p.tenant_id, p.data FROM ai_business_profile p
                        WHERE jsonb_typeof(p.data->'hours') = 'array'
                          AND EXISTS (SELECT 1 FROM jsonb_array_elements_text(p.data->'hours') h WHERE btrim(h) <> '')""")
        rows = cur.fetchall()
        rx = re.compile(r"^\s*(\d{1,2})[:.](\d{2})\s*(am|pm)?\s*(?:-|–|—|to)\s*(\d{1,2})[:.](\d{2})\s*(am|pm)?\s*$", re.I)

        def _h24(h, ap):
            h = int(h)
            if ap:
                if h > 12:
                    return None
                h = (h % 12) + (12 if ap.lower() == "pm" else 0)
            return h if h < 24 else None
        for r in rows:
            tid, data = (r[0], r[1]) if isinstance(r, (list, tuple)) else (r["tenant_id"], r["data"])
            if isinstance(data, str):
                data = json.loads(data)
            old = (data.get("hours") or []) + [""] * 7
            cur.execute("SELECT hours_on FROM chatbox_settings WHERE tenant_id=%s", (tid,))
            cb = cur.fetchone()
            cb_on = bool(cb[0] if isinstance(cb, (list, tuple)) else (cb or {}).get("hours_on")) if cb else False
            days, ok, leftover = [], True, []
            for i in range(7):
                line = (old[i] or "").strip()
                m = rx.match(line)
                if m:
                    h1, h2 = _h24(m.group(1), m.group(3)), _h24(m.group(4), m.group(6))
                    f = f"{h1:02d}:{m.group(2)}" if h1 is not None else ""
                    t = f"{h2:02d}:{m.group(5)}" if h2 is not None else ""
                    if _TIME_RE.match(f) and _TIME_RE.match(t) and t > f:
                        days.append({"on": True, "from": f, "to": t})
                        continue
                if not line or line.lower() in ("closed", "-", "—", "–"):
                    days.append({"on": False, "from": "09:00", "to": "17:30"})
                    continue
                ok = False
                leftover.append(f"{DAYS[i]}: {line}")
                days.append({"on": False, "from": "09:00", "to": "17:30"})
            if not cb_on and ok and any(d["on"] for d in days):
                save_hours_cur(cur, tid, days)
            elif not cb_on and leftover:
                # Can't read them as times: keep them in Anything else so nothing is lost.
                note = "Team hours (from your old About page):\n" + "\n".join(
                    f"{DAYS[i]}: {(old[i] or '').strip()}" for i in range(7) if (old[i] or "").strip())
                data["else_text"] = ((data.get("else_text") or "").rstrip() + "\n\n" + note).strip()
            data["hours"] = [""] * 7
            cur.execute("UPDATE ai_business_profile SET data=%s WHERE tenant_id=%s", (json.dumps(data), tid))
            moved += 1
        conn.commit()
    except Exception as e:
        conn.rollback()
        print("⚠️ setup_extras.migrate_old_about_hours:", e)
    finally:
        if own:
            conn.close()
    return moved


def save_hours_cur(cur, tenant_id: int, days: list) -> None:
    import chatbox_settings as CB
    CB.ensure(cur)
    cur.execute("""INSERT INTO chatbox_settings (tenant_id, hours_on, hours, hours_tz, updated_at, updated_by)
                   VALUES (%s, TRUE, %s, %s, NOW(), 'old About hours')
                   ON CONFLICT (tenant_id) DO UPDATE SET hours_on=TRUE, hours=EXCLUDED.hours,
                         hours_tz=EXCLUDED.hours_tz, updated_at=NOW()""",
                (int(tenant_id), json.dumps(days), CB.tz_name(int(tenant_id))))


# ── Payment terms (were in Quotation design) ─────────────────────────────────
def payment_terms(tenant_id: int) -> str:
    try:
        import quote_design
        return (quote_design.get(int(tenant_id)).get("payment_terms") or "").strip()
    except Exception:
        return ""


def save_payment_terms(tenant_id: int, text: str, actor: str) -> None:
    import quote_design
    quote_design.save(int(tenant_id), {"payment_terms": (text or "").strip()[:300]}, by_label=actor)


# ── Held-reply messages (decision 7.3) ───────────────────────────────────────
def hold_messages(p: dict) -> dict:
    o = (p.get("hold_open") or "").strip()
    c = (p.get("hold_closed") or "").strip()
    return {"open": o or HOLD_OPEN_STD, "closed": c or HOLD_CLOSED_STD,
            "open_std": HOLD_OPEN_STD, "closed_std": HOLD_CLOSED_STD}


def hold_from_form(form, p: dict, old: dict | None = None) -> list:
    """Checks + stores the two messages in the About record. Returns errors.
    Not sent, or not right: the saved messages are kept as they were."""
    errs = []
    for k in ("hold_open", "hold_closed"):
        p[k] = (old or {}).get(k) or ""
    if "hold_open" not in form:
        return errs
    o = " ".join((form.get("hold_open") or "").split())
    c = " ".join((form.get("hold_closed") or "").split())
    if not o:
        errs.append("The message for during your team's hours can't be empty.")
    if not c:
        errs.append("The message for outside your team's hours can't be empty.")
    if len(o) > HOLD_MAX or len(c) > HOLD_MAX:
        errs.append(f"Each message can be up to {HOLD_MAX} characters.")
    if c and HOLD_TOKEN not in c:
        errs.append(f"The message for outside your team's hours must keep {HOLD_TOKEN}, so customers know when to expect a reply.")
    if errs:
        return errs
    # Standard wording is stored as empty, so later wording fixes reach everyone who didn't change it.
    p["hold_open"] = "" if o == HOLD_OPEN_STD else o
    p["hold_closed"] = "" if c == HOLD_CLOSED_STD else c
    return []


# ── Hand-over rules (were on AI Agent › Handoff Rules) ───────────────────────
def handoff_rules(tenant_id: int) -> list:
    """The business's hand-over rules; the standard set is added the first time."""
    from portal_routes import _get_handoff_rules, _seed_default_rules
    rules = _get_handoff_rules(int(tenant_id))
    if not rules:
        _seed_default_rules(int(tenant_id))
        rules = _get_handoff_rules(int(tenant_id))
    # 31 Dec 2026: the four always-on rules are shown on their own (handover_standard.py).
    import handover_standard as HS
    out = []
    for r in rules:
        if HS.is_standard(r["trigger_text"]):
            continue
        text = r["trigger_text"] or ""
        label = text[8:9].upper() + text[9:] if text.startswith("Visitor ") else text
        label = label[9:10].upper() + label[10:] if label.startswith("Customer ") else label
        out.append({"id": r["id"], "text": text, "label": label, "type": r["trigger_type"], "on": bool(r["is_active"]),
                    "edit": "Customer " + text[8:] if text.startswith("Visitor ") else text,
                    "demo": next((d for k, d in RULE_DEMOS if k in text.lower()), None)})
    return out


# Example chats for the preview beside the rules: (words in the rule, (customer, AI Agent while the rule is off)).
RULE_DEMOS = [
    ("bulk orders or trade", ("Can we order in bulk?", "Yes. Which products do you need, and how many of each?")),
    ("returns, refunds", ("How do returns work?", "You can return unused items within 30 days, in their original packaging.")),
]


def files_state(p: dict) -> list:
    """Files customers can send: the four kinds with on/off and the preview chat (31 Dec 2026)."""
    from about_business import FILE_KINDS
    on = set(p.get("files_ok") or [])
    return [dict(f, on=f["key"] in on) for f in FILE_KINDS]
