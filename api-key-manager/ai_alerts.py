"""
ai_alerts.py — AI message alerts the owner chooses on Buy Credits (7 Dec 2026).

Nothing is fixed in code: the account owner ticks the levels (50, 75, 80, 90,
100% of this month's AI messages), optionally "extra AI messages drop below N",
and where the alert goes (a bar in the portal, a push notification on the
PhiXtra app, or both). Nothing is ticked until the owner chooses. Owner only.

Each level is sent once per AI-message period (tenants.plan_period_start, else
the 1st of the month). The check runs every 5 minutes in the portal process,
one server at a time (advisory lock), like fair_use.py.

tenants columns:
  ai_alert_levels       '80,90,100'  chosen levels ('' = none)
  ai_alert_extra_below  N or NULL    extra AI messages alert level (NULL = off)
  ai_alert_portal       bar in the portal
  ai_alert_push         push notification on the app
  ai_alert_period       period start the sent list belongs to
  ai_alert_sent         what was sent this period: levels, 'x' (extra low),
                        's' (AI Agent stopped)
  ai_alert_bar          JSON {"title","body"} shown to the owner until
                        dismissed, a pack is bought, or the period renews
"""
import json
import os
import threading
import time
from datetime import date

import psycopg2.extras

from db import get_db_connection

LEVELS = (50, 75, 80, 90, 100)
EXTRA_MAX = 1_000_000
_LOCK = 70120703
_EVERY = 5 * 60

COLUMNS = (
    ("ai_alert_levels", "VARCHAR(40) NOT NULL DEFAULT ''"),
    ("ai_alert_extra_below", "INTEGER"),
    ("ai_alert_portal", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("ai_alert_push", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("ai_alert_period", "DATE"),
    ("ai_alert_sent", "VARCHAR(60) NOT NULL DEFAULT ''"),
    ("ai_alert_bar", "TEXT"),
)

# Run inside the purchase's own transaction when an AI messages pack is bought:
# the bar goes, and the "extra low" / "stopped" alerts can come again.
AFTER_BUY_SQL = """UPDATE tenants SET ai_alert_bar = NULL,
    ai_alert_sent = COALESCE(array_to_string(array_remove(array_remove(
        string_to_array(NULLIF(ai_alert_sent, ''), ','), 'x'), 's'), ','), '')
  WHERE id = %s"""


def ensure_columns(cur) -> None:
    for col, typ in COLUMNS:
        cur.execute("""SELECT 1 FROM information_schema.columns
                        WHERE table_name='tenants' AND column_name=%s""", (col,))
        if not cur.fetchone():
            cur.execute("SET LOCAL lock_timeout = '5s'")
            cur.execute(f"ALTER TABLE tenants ADD COLUMN {col} {typ}")


def _split(s) -> set:
    return {p for p in (s or "").split(",") if p}


def _join(items) -> str:
    def key(p):
        return (0, int(p)) if p.isdigit() else (1, p)
    return ",".join(sorted(set(items), key=key))


def _next_period(start: date) -> date:
    y, m = (start.year + 1, 1) if start.month == 12 else (start.year, start.month + 1)
    for d in (start.day, 30, 29, 28):
        try:
            return date(y, m, d)
        except ValueError:
            continue
    return date(y, m, 28)


def _fmt_date(d: date) -> str:
    return f"{d.day} {d:%b}"


# ── Settings (Buy Credits box) ───────────────────────────────────────────────
def get_settings(tenant_id: int) -> dict:
    out = {"levels": set(), "extra_on": False, "extra_below": 200, "portal": False, "push": False}
    try:
        conn = get_db_connection(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""SELECT ai_alert_levels, ai_alert_extra_below, ai_alert_portal, ai_alert_push
                         FROM tenants WHERE id=%s""", (int(tenant_id),))
        r = cur.fetchone() or {}
        cur.close(); conn.close()
        out["levels"] = {int(p) for p in _split(r.get("ai_alert_levels")) if p.isdigit()}
        if r.get("ai_alert_extra_below") is not None:
            out["extra_on"] = True
            out["extra_below"] = int(r["ai_alert_extra_below"])
        out["portal"] = bool(r.get("ai_alert_portal"))
        out["push"] = bool(r.get("ai_alert_push"))
    except Exception as e:
        print("⚠️ ai_alerts.get_settings:", e)
    return out


def save_settings(tenant_id: int, form) -> None:
    levels = [str(l) for l in LEVELS if form.get(f"level_{l}")]
    extra = None
    if form.get("extra_on"):
        try:
            extra = max(1, min(EXTRA_MAX, int(str(form.get("extra_below") or "").strip())))
        except ValueError:
            extra = 200
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute("""UPDATE tenants SET ai_alert_levels=%s, ai_alert_extra_below=%s,
                              ai_alert_portal=%s, ai_alert_push=%s,
                              ai_alert_bar = CASE WHEN %s THEN ai_alert_bar ELSE NULL END
                        WHERE id=%s""",
                    (",".join(levels), extra, bool(form.get("send_portal")), bool(form.get("send_push")),
                     bool(form.get("send_portal")), int(tenant_id)))
        conn.commit()
    finally:
        cur.close(); conn.close()


def owner_devices(tenant_id: int) -> list:
    """The owner's phones with PhiXtra notifications on (push_devices)."""
    try:
        conn = get_db_connection(); cur = conn.cursor()
        cur.execute("""SELECT COALESCE(NULLIF(device_label,''), 'Phone') FROM push_devices
                        WHERE tenant_id=%s AND team_member_id IS NULL ORDER BY created_at""", (int(tenant_id),))
        rows = [r[0] for r in cur.fetchall()]
        cur.close(); conn.close()
        return rows
    except Exception:
        return []


# ── The portal bar ───────────────────────────────────────────────────────────
def bar(tenant_id: int) -> dict | None:
    try:
        conn = get_db_connection(); cur = conn.cursor()
        cur.execute("SELECT ai_alert_bar FROM tenants WHERE id=%s AND ai_alert_portal", (int(tenant_id),))
        r = cur.fetchone()
        cur.close(); conn.close()
        return json.loads(r[0]) if r and r[0] else None
    except Exception:
        return None


def dismiss(tenant_id: int) -> None:
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute("UPDATE tenants SET ai_alert_bar = NULL WHERE id=%s", (int(tenant_id),))
        conn.commit()
    finally:
        cur.close(); conn.close()


# ── The check ────────────────────────────────────────────────────────────────
def _wording(kind: str, used: int, limit: int, extra: int, renew: date, level: int = 0, trial: bool = False) -> dict:
    if trial and kind == "level":       # the free trial's own replies (28 Dec 2026)
        return {"title": f"{level}% of your free trial's AI Agent replies used",
                "body": f"{used:,} of {limit:,}. Choose a plan to keep your AI Agent answering."}
    if trial and kind == "using_extra":
        return {"title": "Your free trial's AI Agent replies are all used",
                "body": f"Your AI Agent is now using your extra replies: {extra:,} left."}
    if trial and kind == "stopped":
        return {"title": "Your free trial's AI Agent replies are all used",
                "body": "Your AI Agent has stopped. Choose a plan and it starts again straight away."}
    if kind == "level":
        return {"title": f"{level}% of this month's AI Agent replies used",
                "body": f"{used:,} of {limit:,}. Top up so your AI Agent keeps answering every enquiry."}
    if kind == "using_extra":
        return {"title": "This month's AI Agent replies are all used",
                "body": f"Your AI Agent is now using your extra replies: {extra:,} left."}
    if kind == "stopped":
        return {"title": "This month's AI Agent replies are all used",
                "body": f"Your AI Agent has stopped replying until {_fmt_date(renew)}. "
                        "Buy more AI Agent replies to turn it back on now."}
    # extra low
    return {"title": f"Only {extra:,} extra AI Agent replies left",
            "body": "Top up so your AI Agent keeps answering."}


def decide(r: dict) -> tuple:
    """(alert dict or None, new sent set) for one business. Pure: no database."""
    limit, used, extra = int(r["lim"]), int(r["used"]), int(r["extra"])
    period = r["period_start"]
    sent = _split(r["sent"]) if r.get("alert_period") == period else set()
    chosen = {int(p) for p in _split(r["levels"]) if p.isdigit()}
    renew = _next_period(period)
    trial = bool(r.get("on_trial"))
    alert = None
    if limit <= 0:            # no AI (Connect) or unlimited: nothing to count
        return None, sent
    crossed = [l for l in sorted(chosen) if used >= l * limit / 100 and str(l) not in sent]
    if crossed:
        top = crossed[-1]
        sent |= {str(l) for l in crossed}
        if top == 100:
            if extra > 0:
                alert = _wording("using_extra", used, limit, extra, renew, trial=trial)
            else:
                alert = _wording("stopped", used, limit, extra, renew, trial=trial)
                sent.add("s")
        else:
            alert = _wording("level", used, limit, extra, renew, top, trial=trial)
    over = used >= limit
    if not alert and over and 100 in chosen and extra <= 0 and "s" not in sent:
        alert = _wording("stopped", used, limit, extra, renew, trial=trial)
        sent.add("s")
    below = r.get("extra_below")
    if not alert and over and below is not None and 0 < extra < int(below) and "x" not in sent:
        alert = _wording("extra_low", used, limit, extra, renew)
        sent.add("x")
    return alert, sent


def _due() -> list:
    conn = get_db_connection(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        from plan_set import ON_TRIAL_SQL, REPLY_LIMIT_SQL
        cur.execute(f"""
            SELECT t.id AS tenant_id, {REPLY_LIMIT_SQL} AS lim, {ON_TRIAL_SQL} AS on_trial,
                   COALESCE(t.plan_period_start, date_trunc('month', now())::date) AS period_start,
                   COALESCE(t.extra_ai_messages, 0) AS extra,
                   t.ai_alert_levels AS levels, t.ai_alert_extra_below AS extra_below,
                   t.ai_alert_portal AS portal, t.ai_alert_push AS push,
                   t.ai_alert_period AS alert_period, t.ai_alert_sent AS sent,
                   (SELECT COUNT(*) FROM usage_events u
                     WHERE u.tenant_id = t.id
                       AND u.created_at >= COALESCE(t.plan_period_start, date_trunc('month', now())::date)) AS used
              FROM tenants t LEFT JOIN plans p ON p.id = t.plan_id
             WHERE (t.ai_alert_levels <> '' OR t.ai_alert_extra_below IS NOT NULL)
               AND (t.ai_alert_portal OR t.ai_alert_push)""")
        return [dict(r) for r in cur.fetchall()]
    finally:
        cur.close(); conn.close()


def _push(tenant_id: int, alert: dict) -> None:
    try:
        import requests
        requests.post(os.getenv("WA_GATEWAY_INTERNAL_URL", "http://127.0.0.1:8001") + "/internal/push-send",
                      json={"tenant_id": int(tenant_id), "team_member_ids": [], "include_owner": True,
                            "title": alert["title"][:120], "body": alert["body"][:180],
                            "url": "/dashboard", "tag": "phixtra-ai-messages"},
                      headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")},
                      timeout=15)
    except Exception as e:
        print("⚠️ ai_alerts push:", e)


def run_once() -> int:
    sent_n = 0
    for r in _due():
        alert, sent = decide(r)
        new_period = r.get("alert_period") != r["period_start"]
        if not alert and not new_period:
            continue
        conn = get_db_connection(); cur = conn.cursor()
        try:
            if alert:
                cur.execute("""UPDATE tenants SET ai_alert_period=%s, ai_alert_sent=%s,
                                      ai_alert_bar = CASE WHEN ai_alert_portal THEN %s ELSE NULL END
                                WHERE id=%s""",
                            (r["period_start"], _join(sent), json.dumps(alert), r["tenant_id"]))
            else:   # a new period: last period's bar and sent list go
                cur.execute("""UPDATE tenants SET ai_alert_period=%s, ai_alert_sent='', ai_alert_bar=NULL
                                WHERE id=%s""", (r["period_start"], r["tenant_id"]))
            conn.commit()
        finally:
            cur.close(); conn.close()
        if alert:
            if r["push"]:
                _push(r["tenant_id"], alert)
            sent_n += 1
    return sent_n


def _loop():
    time.sleep(120)
    while True:
        conn = None
        try:
            conn = get_db_connection(); conn.autocommit = True; cur = conn.cursor()
            cur.execute("SELECT pg_try_advisory_lock(%s)", (_LOCK,))
            if cur.fetchone()[0]:
                try:
                    n = run_once()
                    if n:
                        print(f"📣 ai_alerts: {n} alert(s) sent")
                finally:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (_LOCK,))
            cur.close()
        except Exception as e:
            print("⚠️ ai_alerts loop:", e)
        finally:
            try:
                if conn:
                    conn.close()
            except Exception:
                pass
        time.sleep(_EVERY)


_started = False


def start():
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_loop, daemon=True, name="ai_alerts").start()
