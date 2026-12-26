"""quote_time.py — how long the team needs to approve a quotation, counted in the
business's own working hours, and the real time your AI Agent tells the buyer
(26 Dec 2026, RFQ Agent merge, mock-up VZKJdNtoNSPKM3gGzSdVKB).

One file, kept the same in api-key-manager/ and ai-backend/.

  approval time  quote_settings.settings.approve_mins (RFQ Agent › Quotation settings ›
                 Approval). Not saved yet: the time saved before this page existed.
  working hours  Set up your AI Agent (chatbox_settings). Not set there: the working
                 hours saved in Quotation settings before, Monday to Friday.
"""
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from db import get_db_connection

OLD_MINS = {"30m": 30, "1h": 60, "2h": 120, "4h": 240}      # "target" saved before 26 Dec 2026
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MIN_MINS, MAX_MINS = 5, 2400


def _hm(v):
    h, m = str(v).split(":")[:2]
    return int(h), int(m)


def week(hours_on, hours, start="08:00", end="18:00") -> list:
    """Seven {"on", "from", "to"}, Monday first."""
    if isinstance(hours, str):
        hours = json.loads(hours or "null")
    if hours_on and isinstance(hours, list) and len(hours) == 7 and any((h or {}).get("on") for h in hours):
        return [{"on": bool(h.get("on")), "from": h.get("from") or "09:00", "to": h.get("to") or "17:30"} for h in hours]
    return [{"on": i < 5, "from": start, "to": end} for i in range(7)]


def _zone(tz, country):
    """The time zone chosen in Settings, else the main zone of the business's country, else
    London; "UTC" counts as not chosen (the same answer as staff_activity.tenant_tz_name)."""
    tz = (tz or "").strip()
    if tz and tz.upper() != "UTC":
        return tz
    cc = (country or "").strip().upper()
    if cc:
        try:
            with open("/usr/share/zoneinfo/zone.tab") as f:
                for line in f:
                    p = line.split("\t")
                    if not line.startswith("#") and len(p) >= 3 and p[0].upper() == cc:
                        return p[2].strip()
        except OSError:
            pass
    return "Europe/London"


def rules(tenant_id: int) -> dict:
    """{"mins", "set", "legacy", "week", "tz", "from_setup"}: everything the clock needs."""
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT to_regclass('quote_settings') IS NOT NULL, to_regclass('chatbox_settings') IS NOT NULL")
        has_q, has_c = cur.fetchone()
        s, on, hrs = {}, False, None
        if has_q:
            cur.execute("SELECT settings FROM quote_settings WHERE tenant_id=%s", (int(tenant_id),))
            s = (cur.fetchone() or [None])[0] or {}
        if has_c:
            cur.execute("SELECT hours_on, hours FROM chatbox_settings WHERE tenant_id=%s", (int(tenant_id),))
            on, hrs = cur.fetchone() or (False, None)
        cur.execute("SELECT timezone, business_country FROM customers WHERE tenant_id=%s ORDER BY id LIMIT 1", (int(tenant_id),))
        tz = _zone(*(cur.fetchone() or (None, None)))
    finally:
        cur.close(); conn.close()
    return from_settings(s, on, hrs, tz)


def from_settings(s, hours_on=False, hours=None, tz=None) -> dict:
    s = s or {}
    old = s.get("target") or "1h"
    try:
        mins = int(s.get("approve_mins") or 0)
    except (TypeError, ValueError):
        mins = 0
    is_set = MIN_MINS <= mins <= MAX_MINS
    try:
        zone = ZoneInfo(tz or "Europe/London")
    except Exception:
        zone = ZoneInfo("Europe/London")
    return {"mins": mins if is_set else OLD_MINS.get(old, 60), "set": is_set,
            "legacy": "" if is_set or old in OLD_MINS else old,      # same_day / next_day saved before
            "week": week(hours_on, hours, s.get("work_start") or "08:00", s.get("work_end") or "18:00"),
            "tz": zone, "from_setup": bool(hours_on)}


# ── the clock ───────────────────────────────────────────────────────────────

def _at(day: datetime, hm) -> datetime:
    h, m = _hm(hm)
    return day.replace(hour=h, minute=m, second=0, microsecond=0)


def open_from(t: datetime, wk: list) -> datetime:
    """t when the business is working then, else when it next starts."""
    for _ in range(15):
        d = wk[t.weekday()]
        if d["on"] and d["to"] > d["from"]:
            if t < _at(t, d["from"]):
                return _at(t, d["from"])
            if t < _at(t, d["to"]):
                return t
        t = _at(t + timedelta(days=1), "00:00")
    return t


def add(start: datetime, mins: float, wk: list, tz) -> datetime:
    """start + mins of working time."""
    t, left = open_from(start.astimezone(tz), wk), timedelta(minutes=mins)
    for _ in range(400):
        end = _at(t, wk[t.weekday()]["to"])
        if t + left <= end:
            return t + left
        left -= end - t
        t = open_from(end + timedelta(seconds=1), wk)
    return t


def due(r: dict, start: datetime = None) -> datetime:
    start = (start or datetime.now(timezone.utc)).astimezone(r["tz"])
    if r["legacy"]:
        t = open_from(start, r["week"])
        if r["legacy"] == "next_day":
            t = open_from(_at(t, r["week"][t.weekday()]["to"]) + timedelta(seconds=1), r["week"])
        return _at(t, r["week"][t.weekday()]["to"])
    return add(start, r["mins"], r["week"], r["tz"])


# ── the words ───────────────────────────────────────────────────────────────

def dur(m: int) -> str:
    m = int(round(m))
    if m < 60:
        return f"{m} minutes"
    h, mm = divmod(m, 60)
    return ("1 hour" if h == 1 else f"{h} hours") + (f" {mm} minutes" if mm else "")


def clock(t: datetime) -> str:
    h = t.hour % 12 or 12
    return f"{h}{':%02d' % t.minute if t.minute else ''}{'am' if t.hour < 12 else 'pm'}"


def _up(t: datetime) -> datetime:
    """Up to the next 5 minutes: a promise like "by 10:05am", never 10:03."""
    extra = (5 - t.minute % 5) % 5
    if t.second or t.microsecond:
        t = t.replace(second=0, microsecond=0) + timedelta(minutes=1)
        extra = (5 - t.minute % 5) % 5
    return t + timedelta(minutes=extra)


def told(r: dict, now: datetime = None) -> str:
    """"within an hour" / "by 10am tomorrow": the true time for a buyer who asks now."""
    now = (now or datetime.now(timezone.utc)).astimezone(r["tz"])
    d = due(r, now)
    if not r["legacy"] and r["mins"] <= 120 and abs((d - now).total_seconds() - r["mins"] * 60) < 60:
        return "within " + ("an hour" if r["mins"] == 60 else dur(r["mins"]))
    return "by " + moment(r, d, now)


def moment(r: dict, d: datetime, now: datetime = None) -> str:
    """"10am tomorrow", "3pm today", "9:30am on Monday"."""
    now = (now or datetime.now(timezone.utc)).astimezone(r["tz"])
    d = _up(d.astimezone(r["tz"]))
    days = (d.date() - now.date()).days
    day = "today" if days == 0 else "tomorrow" if days == 1 else ("on " + DAYS[d.weekday()] if days < 7
                                                                  else f"on {DAYS[d.weekday()]} {d.day} {d.strftime('%B')}")
    return f"{clock(d)} {day}"


def week_words(wk: list) -> str:
    """"Monday to Friday, 9am to 5pm"."""
    out, i = [], 0
    while i < 7:
        if not wk[i]["on"]:
            i += 1; continue
        j = i
        while j < 6 and wk[j + 1]["on"] and (wk[j + 1]["from"], wk[j + 1]["to"]) == (wk[i]["from"], wk[i]["to"]):
            j += 1
        f, t = (clock(datetime(2026, 1, 1, *_hm(wk[i][k]))) for k in ("from", "to"))
        out.append(f"{DAYS[i]}{' to ' + DAYS[j] if j > i else ''}, {f} to {t}")
        i = j + 1
    return "; ".join(out)


def when(tenant_id: int) -> str:
    """For the AI Agent and the website quote list. Never raises."""
    try:
        return told(rules(int(tenant_id)))
    except Exception as e:
        print("⚠️ quote_time.when:", e)
        return ""
