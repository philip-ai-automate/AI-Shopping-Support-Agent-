"""followup_list.py: each person's daily follow-up list (8 Dec 2026, mock-up
WaucrJbDvUV47FJm8tGnr4 artboard 7).

One numbered list per person, in the order to do them: late first, then
today. Each line says who, what to do in plain words, and has one button
named after that job ("Read and approve", "Send", "Call", "Open"). Nothing is
ever approved from the list itself: "Read and approve" opens the whole
follow-up the AI Agent wrote.

Each person picks their own time and days (followup_list_prefs; new people
start at 08:00, Monday to Friday). Sent by email and the PhiXtra app only:
PhiXtra sends no WhatsApp alerts. Follow-ups still not done at the end of a
day also go at the top of the owner's and the person's line manager's next
list ("Not done by your team"), at the time each of them chose.

Replaces the gateway's fixed-8am sender (whatsapp-gateway/followup_alerts.py).
Run every 5 minutes from the portal's scheduler loop; every send is claimed
once per person per day (followup_list_log), so several workers never send
it twice.
"""
import datetime as _dt
import html as _html
import os
import re

import psycopg2.extras

from db import get_db_connection

PORTAL = (os.getenv("PORTAL_BASE_URL") or "https://portal.phixtra.com").rstrip("/")
DEFAULT = {"on": True, "time": "08:00", "days": "12345", "email": True, "app": True}
DAY_NAMES = [("1", "Mon"), ("2", "Tue"), ("3", "Wed"), ("4", "Thu"), ("5", "Fri"), ("6", "Sat"), ("7", "Sun")]
TIMES = [f"{h:02d}:{m:02d}" for h in range(24) for m in (0, 30)]
SEND_WINDOW = _dt.timedelta(hours=3)    # sent up to 3 hours after the chosen time, never later that day
MAX_ROWS = 30

_ready = False


def _db():
    conn = get_db_connection()
    conn.autocommit = True
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def ensure_tables():
    global _ready
    if _ready:
        return
    conn, cur = _db()
    try:
        cur.execute("SET lock_timeout = '5s'")
        cur.execute("""CREATE TABLE IF NOT EXISTS followup_list_prefs (
                           tenant_id  INTEGER NOT NULL,
                           person_key VARCHAR(40) NOT NULL,
                           is_on      BOOLEAN NOT NULL DEFAULT TRUE,
                           at_time    VARCHAR(5) NOT NULL DEFAULT '08:00',
                           days       VARCHAR(7) NOT NULL DEFAULT '12345',
                           by_email   BOOLEAN NOT NULL DEFAULT TRUE,
                           by_app     BOOLEAN NOT NULL DEFAULT TRUE,
                           updated_by VARCHAR(200),
                           updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           PRIMARY KEY (tenant_id, person_key))""")
        cur.execute("""CREATE TABLE IF NOT EXISTS followup_list_log (
                           tenant_id  INTEGER NOT NULL,
                           person_key VARCHAR(40) NOT NULL,
                           day        DATE NOT NULL,
                           rows_n     INTEGER,
                           sent_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           PRIMARY KEY (tenant_id, person_key, day))""")
        _ready = True
    finally:
        cur.close(); conn.close()


# ── Each person's choice ─────────────────────────────────────────────────────

def clean(data: dict) -> dict:
    t = (data.get("time") or "").strip()
    days = "".join(d for d, _ in DAY_NAMES if d in str(data.get("days") or ""))
    return {"on": bool(data.get("on")),
            "time": t if t in TIMES else DEFAULT["time"],
            "days": days,
            "email": bool(data.get("email")),
            "app": bool(data.get("app"))}


def prefs(tenant_id: int, key: str) -> dict:
    return prefs_many(tenant_id).get(key) or dict(DEFAULT)


def prefs_many(tenant_id: int) -> dict:
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM followup_list_prefs WHERE tenant_id=%s", (tenant_id,))
        return {r["person_key"]: {"on": r["is_on"], "time": r["at_time"], "days": r["days"],
                                  "email": r["by_email"], "app": r["by_app"]} for r in cur.fetchall()}
    finally:
        cur.close(); conn.close()


def save(tenant_id: int, key: str, data: dict, by: str) -> dict:
    ensure_tables()
    p = clean(data)
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO followup_list_prefs (tenant_id, person_key, is_on, at_time, days, by_email, by_app,
                                                        updated_by, updated_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,NOW())
                       ON CONFLICT (tenant_id, person_key) DO UPDATE SET is_on=EXCLUDED.is_on, at_time=EXCLUDED.at_time,
                           days=EXCLUDED.days, by_email=EXCLUDED.by_email, by_app=EXCLUDED.by_app,
                           updated_by=EXCLUDED.updated_by, updated_at=NOW()""",
                    (tenant_id, key, p["on"], p["time"], p["days"], p["email"], p["app"], (by or "")[:200]))
    finally:
        cur.close(); conn.close()
    return p


def _tz(tenant_id: int):
    from team_performance import tz_for
    return tz_for(tenant_id)


def next_send(tenant_id: int, p: dict, now: _dt.datetime = None):
    """The next local date-time this person's list goes, or None (off / no days)."""
    if not p.get("on") or not p.get("days"):
        return None
    tz = _tz(tenant_id)
    now = (now or _dt.datetime.now(_dt.timezone.utc)).astimezone(tz)
    hh, mm = (int(x) for x in p["time"].split(":"))
    for add in range(0, 8):
        d = now.date() + _dt.timedelta(days=add)
        at = _dt.datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz)
        if str(d.isoweekday()) in p["days"] and at > now:
            return at
    return None


def next_words(tenant_id: int, p: dict) -> str:
    at = next_send(tenant_id, p)
    if not at:
        return "Off" if not p.get("on") else "No days picked"
    today = _dt.datetime.now(at.tzinfo).date()
    day = "today" if at.date() == today else ("tomorrow" if at.date() == today + _dt.timedelta(days=1)
                                              else at.strftime("%A"))
    return f"{day[0].upper() + day[1:]} {at.strftime('%H:%M')}"


def summary_words(p: dict) -> str:
    """"07:30, Monday to Friday · email and app" (My daily list line)."""
    if not p.get("on"):
        return "Off"
    how = " and ".join(w for w, on in (("email", p.get("email")), ("app", p.get("app"))) if on) or "not sent anywhere"
    return f"{p['time']}, {days_words(p.get('days') or '')} · {how}"


def days_words(days: str) -> str:
    names = [n for d, n in DAY_NAMES if d in (days or "")]
    if days == "12345":
        return "Monday to Friday"
    if days == "123456":
        return "Monday to Saturday"
    if days == "1234567":
        return "every day"
    return ", ".join(names) or "no days"


# ── People ───────────────────────────────────────────────────────────────────

def people(cur, tenant_id: int) -> list:
    """The owner and every active team member, with their key and line manager."""
    out = []
    cur.execute("""SELECT id, COALESCE(NULLIF(first_name,''), 'there') AS first, email,
                          trim(coalesce(first_name,'') || ' ' || coalesce(last_name,'')) AS name
                     FROM customers WHERE tenant_id=%s AND is_active ORDER BY id LIMIT 1""", (tenant_id,))
    o = cur.fetchone()
    if o:
        out.append({"key": f"owner:{o['id']}", "kind": "owner", "member_id": None, "first": o["first"],
                    "name": o["name"] or o["first"], "email": o["email"], "manager_id": None})
    cur.execute("""SELECT id, name, COALESCE(NULLIF(first_name,''), split_part(name,' ',1)) AS first, email,
                          line_manager_id
                     FROM team_members WHERE tenant_id=%s AND is_active ORDER BY id""", (tenant_id,))
    for m in cur.fetchall():
        out.append({"key": f"team:{m['id']}", "kind": "member", "member_id": m["id"], "first": m["first"] or "",
                    "name": m["name"] or "", "email": m["email"], "manager_id": m["line_manager_id"]})
    return out


# ── What is on each list ─────────────────────────────────────────────────────

def _local_day(at, tz):
    return at.astimezone(tz).date() if at else None


def _when(day, today, late):
    if not late:
        return "Today"
    if day == today - _dt.timedelta(days=1):
        return "Since yesterday"
    return "Since " + day.strftime("%a %-d %b")


FU_ACTION = {"call": "Call them", "email": "Email them", "whatsapp": "Message them on WhatsApp",
             "linkedin": "Contact them on LinkedIn", "meeting": "Meet them", "messenger": "Message them on Messenger"}
APPROVE_WORDS = {"email": "the email", "whatsapp": "the WhatsApp message", "messenger": "the Messenger message",
                 "web": "the website chat message"}


def rows_by_person(tenant_id: int, owner_key: str, today: _dt.date) -> dict:
    """{person_key: [row, ...]} for every person, late first, then today."""
    import sfu_engine as SE
    import stage_followups as SF
    import lead_followups as LF
    tz = _tz(tenant_id)
    out = {}
    seen = set()

    def add(key, row):
        out.setdefault(key or owner_key, []).append(row)
        seen.add((key or owner_key, row["lead_id"]))

    if SE.is_on(tenant_id):
        approver = SF.settings(tenant_id)["approver"]
        for it in SE.items(tenant_id, lists=("waiting", "todo"), limit=2000):
            lead_key = it.get("lead_key") or ""
            if it["status"] == "waiting" and it["kind"] == "ai":
                # Emails: the salesperson on the deal approves (8 Dec 2026).
                key = (lead_key or owner_key) if it["channel"] == "email" else (
                    owner_key if approver == "owner" else (lead_key or owner_key))
                day = _local_day(it.get("created_at"), tz)
                late = bool(day and day < today)
                add(key, {"lead_id": it["lead_id"], "who": it.get("contact_person") or it.get("customer_name") or "",
                          "company": it.get("customer_name") if it.get("contact_person") else "",
                          "action": f"Approve {APPROVE_WORDS.get(it['channel'], 'the message')} your AI Agent wrote",
                          "late": late, "since": day, "when": _when(day, today, late),
                          "button": "Read and approve", "url": f"/follow-ups/ai/{it['id']}/read",
                          "assignee": lead_key or owner_key})
            elif it["status"] == "todo" and it["kind"] == "hand":
                # Board 12: customers waiting for a person come first on the list.
                key = lead_key or owner_key
                day = _local_day(it.get("anchor") or it.get("created_at"), tz)
                add(key, {"lead_id": it["lead_id"], "who": it.get("contact_person") or it.get("customer_name") or "",
                          "company": it.get("customer_name") if it.get("contact_person") else "",
                          "action": "Reply: " + (it.get("hand_rule") or "waiting for your team"),
                          "late": True, "first": True, "since": day, "when": _when(day, today, bool(day and day < today)),
                          "button": "Reply", "url": "/follow-ups?tab=now", "assignee": key})
            elif it["status"] == "todo" and it["kind"] in ("call", "remind"):
                key = lead_key or owner_key
                day = _local_day(it.get("send_at") or it.get("created_at"), tz)
                late = bool(day and day < today)
                row = {"lead_id": it["lead_id"], "who": it.get("contact_person") or it.get("customer_name") or "",
                       "company": it.get("customer_name") if it.get("contact_person") else "",
                       "late": late, "since": day, "when": _when(day, today, late), "assignee": key}
                if it["kind"] == "call":
                    row.update(action=f"Call {it.get('first') or 'them'} ({it['step_words'].lower()})", button="Call",
                               url=f"/follow-ups/ai/{it['id']}/read")
                else:
                    row.update(action="Nobody has contacted them yet", button="Open",
                               url=f"/leads/{it['lead_id']}")
                add(key, row)

    # Board 14 (9 Dec 2026): a quotation your AI Agent prepared stays at the top
    # of the owner's list (and the list of the person on the request) until sent.
    for q in quote_drafts(tenant_id):
        day = _local_day(q["created_at"], tz)
        late = bool(day and day < today)
        row = {"lead_id": q["lead_id"] or -q["id"], "who": q["who"], "company": q["company"],
               "action": f"Approve the quotation your AI Agent prepared ({q['number']})",
               "late": late, "first": True, "since": day, "when": _when(day, today, late),
               "button": "Read and approve", "url": "/follow-ups?tab=approve", "quote": True}
        for key in dict.fromkeys([owner_key, q["assigned_key"] or owner_key]):
            add(key, dict(row, assignee=q["assigned_key"] or owner_key))

    due = LF.due_list(tenant_id, assigned=None, days_ahead=0)
    for r in due["overdue"] + due["today"]:
        key = r.get("assigned_key") or owner_key
        if (key, r["lead_id"]) in seen:      # one line per deal: the AI Agent's job already covers it
            continue
        late = r["due_date"] < today
        add(key, {"lead_id": r["lead_id"], "who": r.get("contact_name") or r.get("customer_name") or "",
                  "company": r.get("customer_name") if r.get("contact_name") else "",
                  "action": (r.get("note") or "").strip() or FU_ACTION.get(r.get("channel") or "", "Follow up"),
                  "late": late, "since": r["due_date"], "when": _when(r["due_date"], today, late),
                  "button": "Open", "url": f"/leads/{r['lead_id']}#followup", "assignee": key})

    for key, rows in out.items():
        rows.sort(key=lambda x: (not x.get("first"), not x["late"], x["since"] or today, x["who"].lower()))
    return out


def quote_drafts(tenant_id: int) -> list:
    """Quotations your AI Agent prepared by itself, not sent yet (board 14)."""
    conn, cur = _db()
    try:
        cur.execute("""SELECT q.id, q.number, q.version, q.created_at, r.lead_id, r.assigned_key,
                              COALESCE(NULLIF(r.buyer_name,''), r.buyer_company, '') AS who,
                              CASE WHEN COALESCE(r.buyer_name,'') <> '' THEN COALESCE(r.buyer_company,'') ELSE '' END AS company
                         FROM quotations q JOIN quote_requests r ON r.id=q.request_id AND r.tenant_id=q.tenant_id
                        WHERE q.tenant_id=%s AND q.status='draft' AND (q.data->>'auto_ai')::boolean IS TRUE
                          AND r.status='to_quote' ORDER BY q.created_at LIMIT 100""", (tenant_id,))
        rows = cur.fetchall()
    except Exception as e:
        conn.rollback()
        print("⚠️ follow-up list quotation drafts:", e)
        rows = []
    finally:
        cur.close(); conn.close()
    for r in rows:
        r["number"] = r["number"] + (f" v{r['version']}" if (r.get("version") or 1) > 1 else "")
    return rows


def _gone_names(tenant_id: int, keys: list) -> dict:
    """Names for keys of people no longer on the team."""
    ids = [int(k[5:]) for k in keys if k.startswith("team:") and k[5:].isdigit()]
    out = {k: "Someone no longer on your team" for k in keys}
    if not ids:
        return out
    conn, cur = _db()
    try:
        cur.execute("SELECT id, name FROM team_members WHERE tenant_id=%s AND id = ANY(%s)", (tenant_id, ids))
        for r in cur.fetchall():
            if r["name"]:
                out[f"team:{r['id']}"] = f"{r['name']} (no longer on your team)"
    finally:
        cur.close(); conn.close()
    return out


def build(tenant_id: int, person: dict, everyone: list, by_person: dict) -> dict:
    """This person's own rows, plus (owner / line manager) their team's late ones."""
    own = by_person.get(person["key"], [])
    team = []
    names = {p["key"]: p["name"] or p["first"] for p in everyone}
    if person["kind"] == "owner":
        team_keys = [p["key"] for p in everyone if p["key"] != person["key"]]
        # Deals still assigned to someone no longer on the team (or to nobody
        # we know): nobody else gets them, so the owner does.
        gone = [k for k in by_person if k not in names]
        if gone:
            names.update(_gone_names(tenant_id, gone))
            team_keys += gone
    else:
        team_keys = [p["key"] for p in everyone if p.get("manager_id") and p["manager_id"] == person["member_id"]]
    for k in team_keys:
        for r in by_person.get(k, []):
            if r.get("quote") and person["kind"] == "owner":
                continue         # already on the owner's own list (board 14)
            if r["late"]:
                team.append(dict(r, person=names.get(k, "")))
    team.sort(key=lambda x: (x["since"] or _dt.date.max, x["person"].lower()))
    return {"rows": own, "team": team, "notes": _email_notes(tenant_id, person, everyone, names)}


def _email_notes(tenant_id: int, person: dict, everyone: list, names: dict) -> list:
    """Follow-ups waiting because no email is connected (boards 8 + 9). The
    person: their own count. The owner: who hasn't connected (never emails)."""
    try:
        import sfu_engine as SE
        waits = SE.email_waits(tenant_id)
    except Exception as e:
        print("⚠️ follow-up list email waits:", e)
        return []
    if not waits:
        return []
    owner_key = next((p["key"] for p in everyone if p["kind"] == "owner"), "")
    out = []
    mine = waits.get(person["key"], []) + (waits.get("", []) if person["kind"] == "owner" else [])
    if mine:
        out.append(f"{_plural(len(mine), 'follow-up')} {'is' if len(mine) == 1 else 'are'} waiting because you "
                   f"haven't connected your email. Connect it in Channels › Email.")
    if person["kind"] == "owner":
        others = [k for k in waits if k and k != owner_key]
        if others:
            who = [names.get(k) or "Someone" for k in others]
            n = sum(len(waits[k]) for k in others)
            who_words = who[0] if len(who) == 1 else ", ".join(who[:-1]) + " and " + who[-1]
            out.append(f"{who_words} {'hasn' if len(who) == 1 else 'haven'}'t connected "
                       f"{'an email' if len(who) == 1 else 'their emails'}, so {_plural(n, 'follow-up')} can't go by email.")
    return out


# ── The message ──────────────────────────────────────────────────────────────

def _plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def headline(lst: dict) -> tuple:
    rows, team = lst["rows"], lst["team"]
    late = sum(1 for r in rows if r["late"])
    if rows:
        title = _plural(len(rows), "follow-up") + " today" + (f", {late} late" if late else "")
        first = rows[0]
        start = f"Start with {first['who']}: {first['action'][0].lower() + first['action'][1:]}."
    elif team:
        title = _plural(len(team), "follow-up") + " not done by your team"
        start = f"{team[0]['person']}: {team[0]['who']}, {team[0]['when'].lower()}."
    else:
        title = "Follow-ups waiting for a connected email"
        start = (lst.get("notes") or [""])[0]
    return title, start


def _btn(text, url, primary):
    style = ("background:#030C18;color:#ffffff;border:1px solid #030C18" if primary
             else "background:#ffffff;color:#030C18;border:1px solid #CBD5E1")
    return (f'<a href="{_html.escape(url)}" style="display:inline-block;{style};text-decoration:none;font-weight:700;'
            f'border-radius:10px;padding:10px 14px;font-size:14px;white-space:nowrap">{_html.escape(text)}</a>')


def _row_html(n, r, show_person=False):
    e = _html.escape
    who = f"<b>{e(r['who'])}</b>" + (f' <span style="color:#5D6673">· {e(r["company"])}</span>' if r.get("company") else "")
    when_col = "#B42318" if r["late"] else "#5D6673"
    dot = ("background:#030C18;color:#ffffff" if r["late"] else "background:#E2E8F0;color:#030C18")
    person = f'<div style="font-size:13px;color:#5D6673">{e(r["person"])}</div>' if show_person else ""
    return f"""<tr>
<td style="padding:12px 10px 12px 0;border-top:1px solid #E2E8F0;vertical-align:top;width:30px">
  <div style="width:26px;height:26px;border-radius:13px;{dot};font-size:13px;font-weight:700;text-align:center;line-height:26px">{n}</div></td>
<td style="padding:12px 10px 12px 0;border-top:1px solid #E2E8F0;vertical-align:top;font-size:14px;line-height:1.45">
  {who}<div>{e(r['action'])}</div>{person}
  <div style="font-size:13px;font-weight:600;color:{when_col}">{e(r['when'])}</div></td>
<td style="padding:12px 0;border-top:1px solid #E2E8F0;vertical-align:middle;text-align:right">{_btn(r['button'], PORTAL + r['url'], r['late'])}</td>
</tr>"""


def greeting(hour: int) -> str:
    return "Good morning" if hour < 12 else ("Good afternoon" if hour < 18 else "Good evening")


def email_html(person: dict, lst: dict, p: dict, test: bool = False, hello: str = "Hello") -> tuple:
    e = _html.escape
    title, start = headline(lst)
    rows, team = lst["rows"][:MAX_ROWS], lst["team"][:MAX_ROWS]
    late = [r for r in rows if r["late"]]
    today = [r for r in rows if not r["late"]]
    parts, n = [], 0

    def section(label, items, colour, show_person=False):
        nonlocal n
        if not items:
            return
        parts.append(f'<tr><td colspan="3" style="padding:16px 0 6px;font-size:12px;font-weight:700;letter-spacing:.06em;'
                     f'text-transform:uppercase;color:{colour}">{e(label)}</td></tr>')
        for r in items:
            n += 1
            parts.append(_row_html(n, r, show_person))

    section("Late", late, "#B42318")
    section("Today", today, "#344054")
    if team:
        section(f"Not done by your team ({len(lst['team'])})", team, "#B42318", True)
    more = len(lst["rows"]) - len(rows) + len(lst["team"]) - len(team)
    if not lst["rows"] and not lst["team"]:
        intro = "Some follow-ups are waiting."
    elif lst["rows"]:
        intro = f"You have {_plural(len(lst['rows']), 'follow-up')} today." + (f" {len(late)} {'is' if len(late) == 1 else 'are'} late." if late else "")
    else:
        intro = f"{_plural(len(lst['team']), 'follow-up')} from your team {'was' if len(lst['team']) == 1 else 'were'} not done on time."
    why = ("This is a test of your daily follow-up list." if test else
           f"Sent at {p['time']} because that is the time chosen for you ({days_words(p['days'])}). "
           f"Change it at the top of your Follow-ups page.")
    note_style = ("margin:0 0 10px;background:#FFF7ED;border:1px solid #FDBA74;border-radius:10px;"
                  "padding:10px 12px;font-size:14px")
    notes_html = "".join(
        f'<p style="{note_style}">{e(n)} '
        + (_btn("Connect your email", PORTAL + "/channels/email", False) if "you haven't" in n else "") + "</p>"
        for n in lst.get("notes") or [])
    body = f"""<div style="font-family:Arial,Helvetica,sans-serif;color:#030C18;max-width:640px;margin:0 auto">
<span style="display:none;max-height:0;overflow:hidden">{e(start)}</span>
<p style="margin:0;font-size:14px;color:#5D6673">{e(hello)} {e(person['first'])},</p>
<p style="margin:2px 0 12px;font-size:20px;font-weight:700">{e(intro)}</p>
{notes_html}
<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse">{''.join(parts)}</table>
{f'<p style="font-size:13px;color:#5D6673">And {more} more in PhiXtra.</p>' if more > 0 else ''}
<p style="margin:18px 0 10px">{_btn('Open my list in PhiXtra', PORTAL + '/follow-ups?who=me', True)}</p>
<p style="font-size:12.5px;color:#5D6673;margin:0">{e(why)} Nothing is sent to your customers until you approve it.</p>
</div>"""
    text = [title, ""] + list(lst.get("notes") or []) + ([""] if lst.get("notes") else [])
    for i, r in enumerate(rows + team, 1):
        text.append(f"{i}. {r['who']}: {r['action']} ({r['when']}) {PORTAL + r['url']}")
    return ("Test: " if test else "") + title, body, "\n".join(text)


def deliver(tenant_id: int, person: dict, lst: dict, p: dict, test: bool = False) -> dict:
    from portal_utils import send_email
    out = {"email": False, "app": 0, "email_tried": False}
    if not lst["rows"] and not lst["team"] and not lst.get("notes"):
        return out
    hello = greeting(_dt.datetime.now(_tz(tenant_id)).hour)
    subject, body, text = email_html(person, lst, p, test, hello)
    if p.get("email") and person.get("email"):
        out["email_tried"] = True
        try:
            out["email"] = bool(send_email(person["email"], subject, body, text))
        except Exception as e:
            print("⚠️ follow-up list email:", e)
    if p.get("app"):
        title, start = headline(lst)
        first_url = ((lst["rows"] or lst["team"])[0]["url"] if (lst["rows"] or lst["team"]) else "/channels/email")
        try:
            import requests
            r = requests.post(os.getenv("WA_GATEWAY_INTERNAL_URL", "http://127.0.0.1:8001") + "/internal/push-send",
                              json={"tenant_id": int(tenant_id),
                                    "team_member_ids": [person["member_id"]] if person["member_id"] else [],
                                    "include_owner": person["kind"] == "owner",
                                    "title": (("Test: " if test else "") + title)[:120], "body": start[:180],
                                    "url": first_url, "tag": f"followup-list-{person['key']}"},
                              headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")}, timeout=20)
            out["app"] = int((r.json() or {}).get("sent") or 0) if r.ok else 0
        except Exception as e:
            print("⚠️ follow-up list push:", e)
    return out


# ── Sending ──────────────────────────────────────────────────────────────────

def _claim(cur, tenant_id: int, key: str, day: _dt.date) -> bool:
    cur.execute("""INSERT INTO followup_list_log (tenant_id, person_key, day) VALUES (%s,%s,%s)
                   ON CONFLICT DO NOTHING RETURNING day""", (tenant_id, key, day))
    return bool(cur.fetchone())


def _release(cur, tenant_id: int, key: str, day: _dt.date):
    try:
        cur.execute("DELETE FROM followup_list_log WHERE tenant_id=%s AND person_key=%s AND day=%s",
                    (tenant_id, key, day))
    except Exception as e:
        print("⚠️ follow-up list release:", e)


def due_now(p: dict, local: _dt.datetime) -> bool:
    if not p.get("on") or str(local.isoweekday()) not in (p.get("days") or ""):
        return False
    hh, mm = (int(x) for x in p["time"].split(":"))
    start = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return start <= local < start + SEND_WINDOW


def run_tenant(tenant_id: int, now: _dt.datetime = None) -> int:
    ensure_tables()
    tz = _tz(tenant_id)
    local = (now or _dt.datetime.now(_dt.timezone.utc)).astimezone(tz)
    today = local.date()
    pr = prefs_many(tenant_id)
    conn, cur = _db()
    sent = 0
    try:
        everyone = people(cur, tenant_id)
        due = [p for p in everyone if due_now(pr.get(p["key"], DEFAULT), local)]
        if not due:
            return 0
        owner_key = next((p["key"] for p in everyone if p["kind"] == "owner"), "")
        by_person = None
        for person in due:
            if not _claim(cur, tenant_id, person["key"], today):
                continue
            try:
                if by_person is None:
                    by_person = rows_by_person(tenant_id, owner_key, today)
                lst = build(tenant_id, person, everyone, by_person)
                n = len(lst["rows"]) + len(lst["team"]) + len(lst.get("notes") or [])
                cur.execute("UPDATE followup_list_log SET rows_n=%s WHERE tenant_id=%s AND person_key=%s AND day=%s",
                            (n, tenant_id, person["key"], today))
                if n:
                    out = deliver(tenant_id, person, lst, pr.get(person["key"], DEFAULT))
                    if out["email_tried"] and not out["email"] and not out["app"]:
                        raise RuntimeError("the email didn't send")
                    sent += 1
            except Exception as e:
                # Nothing reached them: give the day back so the next run (every
                # 5 minutes, inside their 3 hours) tries again.
                print(f"⚠️ follow-up list {tenant_id} {person['key']}:", e)
                _release(cur, tenant_id, person["key"], today)
    finally:
        cur.close(); conn.close()
    return sent


def run(now: _dt.datetime = None) -> int:
    """Every 5 minutes: each business with follow-ups open."""
    ensure_tables()
    conn, cur = _db()
    try:
        # Never for demo or staff-practice businesses (their people have made-up email addresses).
        cur.execute("""SELECT x.tenant_id FROM (
                           SELECT tenant_id FROM lead_followups WHERE done_at IS NULL AND cancelled_at IS NULL
                                                                  AND due_date <= CURRENT_DATE + 1
                           UNION SELECT tenant_id FROM sfu_items WHERE status IN ('waiting','todo')
                           UNION SELECT tenant_id FROM quotations WHERE status='draft'
                                                                    AND (data->>'auto_ai')::boolean IS TRUE) x
                         JOIN tenants t ON t.id = x.tenant_id
                        WHERE NOT COALESCE(t.is_demo, FALSE) AND NOT COALESCE(t.is_training, FALSE)""")
        tids = [r["tenant_id"] for r in cur.fetchall()]
    except Exception as e:
        print("⚠️ follow-up list tenants:", e)
        tids = []
    finally:
        cur.close(); conn.close()
    total = 0
    for tid in tids:
        try:
            total += run_tenant(int(tid), now)
        except Exception as e:
            print(f"⚠️ follow-up list tenant {tid}:", e)
    return total


def send_test(tenant_id: int, key: str, you: bool = False) -> dict:
    """"Send a test now": this person's list as it is now, to them only."""
    ensure_tables()
    conn, cur = _db()
    try:
        everyone = people(cur, tenant_id)
    finally:
        cur.close(); conn.close()
    person = next((p for p in everyone if p["key"] == key), None)
    if not person:
        return {"ok": False, "error": "That person isn't on your team."}
    owner_key = next((p["key"] for p in everyone if p["kind"] == "owner"), "")
    today = _dt.datetime.now(_tz(tenant_id)).date()
    lst = build(tenant_id, person, everyone, rows_by_person(tenant_id, owner_key, today))
    if not lst["rows"] and not lst["team"] and not lst.get("notes"):
        return {"ok": True, "empty": True, "message": ("You have" if you else f"{person['first']} has")
                + " no follow-ups today, so there's nothing to send."}
    p = dict(prefs(tenant_id, key), email=True, app=True)
    out = deliver(tenant_id, person, lst, p, test=True)
    bits = (["email"] if out["email"] else []) + (["the PhiXtra app"] if out["app"] else [])
    who = "you" if you else person["first"]
    return {"ok": True, "message": (f"Sent to {who} by " + " and ".join(bits) + ".") if bits
            else ("Couldn't send it: no email address or app for " + who + ".")}


def app_status(tenant_id: int) -> dict:
    """{person_key: 'Android phone' / 'iPhone' / ''}: phones with the PhiXtra app."""
    conn, cur = _db()
    try:
        cur.execute("""SELECT team_member_id, device_label FROM push_devices WHERE tenant_id=%s""", (tenant_id,))
        out = {}
        for d in cur.fetchall():
            if (d["device_label"] or "") in ("Android phone", "iPhone", "iPad"):
                k = f"team:{d['team_member_id']}" if d["team_member_id"] else "owner"
                out.setdefault(k, d["device_label"])
        return out
    except Exception:
        return {}
    finally:
        cur.close(); conn.close()


def send_app_link(tenant_id: int, key: str, android: str, ios: str) -> dict:
    from portal_utils import send_email
    conn, cur = _db()
    try:
        person = next((p for p in people(cur, tenant_id) if p["key"] == key), None)
    finally:
        cur.close(); conn.close()
    if not person or not person.get("email"):
        return {"ok": False, "error": "No email address for this person."}
    links = [(n, u) for n, u in (("iPhone", ios), ("Android", android)) if u]
    if not links:
        return {"ok": False, "error": "The PhiXtra app links aren't set up yet."}
    btns = " ".join(_btn(f"Get it for {n}", u, True) for n, u in links)
    body = f"""<div style="font-family:Arial,Helvetica,sans-serif;color:#030C18;max-width:560px">
<p style="font-size:18px;font-weight:700;margin:0 0 8px">Get your follow-ups on your phone</p>
<p style="font-size:14px;line-height:1.5">Hi {_html.escape(person['first'])}, install the PhiXtra app to get your daily
follow-up list and chat alerts, and to approve follow-ups from anywhere. Log in with your usual PhiXtra email and password,
then allow notifications.</p><p>{btns}</p></div>"""
    ok = send_email(person["email"], "Get the PhiXtra app on your phone", body,
                    "Install the PhiXtra app: " + " ".join(u for _, u in links))
    return {"ok": bool(ok), "message": f"App link emailed to {person['first']}." if ok else "The email didn't send."}
