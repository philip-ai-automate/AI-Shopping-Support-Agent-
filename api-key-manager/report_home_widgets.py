"""Dashboard boxes PhiXtra works out itself (Custom Dashboards Phase 2, 6 Dec 2026, approved mock-up
CXTSJaCPgSe5u88yihhRuv boards 5 and 10-14).

Every number comes from the same report subjects as the rest of Reports (report_builder.run_total /
run_summary), so each person's own access rule applies and every count matches Reports. The few things
that are not a report (hand-overs waiting, emails to approve, demos, recent activity, channel health)
reuse the portal's own helpers.
"""
from datetime import datetime, timedelta, timezone

import psycopg2.extras
from flask import url_for

import report_builder as RB
import report_widgets as RW
from db import get_db_connection

CH_ORDER = ["website", "email", "whatsapp", "facebook"]
CH_LABEL = {"website": "Website chat", "email": "Email", "whatsapp": "WhatsApp", "facebook": "Messenger"}
CH_COLOR = {"website": "#257DE0", "email": "#F47230", "whatsapp": "#00B894", "facebook": "#F2A600"}
AI_COLOR, TEAM_COLOR = "#5B3FD0", "#475467"


def _cfg(raw, b2b, box, flt, active, me):
    return RW.apply_filters(RB.read_config(RW._md(raw), b2b), box, flt, active, me)


def _total(cur, rctx, cfg, scope):
    n, val = RB.run_total(cur, rctx, cfg, scope)
    return int(n or 0), float(val or 0)


def _ok(b2b, subject) -> bool:
    return RB.subject_ok(subject, b2b)


# ── Numbers worked out from two reports ─────────────────────────────────────

def combo_number(cur, rctx, b2b, box, cfg, flt, active, me, scope):
    """(value text, sub text) for a COMBO number; cfg = the first report, already filtered."""
    how, raw2, noun = RW.COMBO[RW.spec(box)[0]]
    n1, v1 = _total(cur, rctx, cfg, scope)
    n2, v2 = (0, 0.0)
    if _ok(b2b, raw2["subject"]):
        n2, v2 = _total(cur, rctx, _cfg(raw2, b2b, box, flt, active, me), scope)
    if how == "sum":
        m = RB.measure_of(cfg)
        return RB.fmt(v1 + v2, m[3], rctx), f"{n1 + n2:,} {noun}"
    pct = round(n1 * 100 / n2) if n2 else 0
    return f"{pct}%", f"{n1:,} of {n2:,} {noun}"


# ── What needs me now ───────────────────────────────────────────────────────

def needs(cur, rctx, b2b, box, flt, active, me, scope, tenant_id):
    """[{label, n, extra, level (red|amber), url}], lines with nothing in them left out."""
    out = []

    def line(label, subject, raw, level, url, money=False):
        if not _ok(b2b, subject):
            return
        cfg = _cfg(dict(raw, subject=subject, period="all"), b2b, box, flt, active, me)
        n, v = _total(cur, rctx, cfg, scope)
        if n:
            extra = RB.fmt(v, RB.measure_of(cfg)[3], rctx) if money and v else ""
            out.append({"label": label, "n": n, "extra": extra, "level": level, "url": url})

    line("Enquiries waiting for a reply", "conversations", {"f": "vwait|is|true"}, "amber",
         url_for("portal.my_inbox", show="waiting"))
    if _ok(b2b, "conversations"):
        total = handover_count(cur, tenant_id)
        if total:
            out.append({"label": "Chats your AI Agent handed to your team", "n": total, "extra": "", "level": "amber",
                        "url": url_for("portal.my_inbox", show="waiting")})
    line("Follow-ups overdue", "followups", {"f": "fstatus|is|overdue"}, "red", url_for("portal.follow_ups_page"))
    if _ok(b2b, "quotes"):
        o = RW.opts(box)
        member = (me if o.get("member") == "me" else o.get("member_key") if o.get("member") == "own"
                  else flt.get("member") if "member" in active else None)
        n = unopened_quotes(cur, tenant_id, scope, member)
        if n:
            out.append({"label": "Quotes not opened after 3 days", "n": n, "extra": "", "level": "amber",
                        "url": url_for("portal.quotes_requests")})
    line("Deals gone quiet for 7 days or more", "deals", {"f": ["outcome|is|open_deal", "quietdays|gte|7"], "m": "sum_value"},
         "red", url_for("portal.sales_pipeline"), money=True)
    return out


def unopened_quotes(cur, tenant_id, scope, member=None) -> int:
    """Quotes sent 3 or more days ago that the buyer has not opened (quote_links.open_count).
    member: the Team member chosen at the top ('__none__' = not assigned)."""
    cur.execute("SELECT to_regclass('quote_links') IS NOT NULL AS ok")
    links = (cur.fetchone() or {}).get("ok")
    opened = ("AND NOT EXISTS (SELECT 1 FROM quote_links ql WHERE ql.request_id = q.id AND COALESCE(ql.open_count, 0) > 0)"
              if links else "")
    sc, p = ("AND q.assigned_key = %s", [scope]) if scope else ("", [])
    if member == "__none__":
        sc += " AND q.assigned_key IS NULL"
    elif member:
        sc, p = sc + " AND q.assigned_key = %s", p + [member]
    cur.execute(f"""SELECT COUNT(*) AS n FROM quote_requests q
                     WHERE q.tenant_id = %s AND q.status = 'quote_sent'
                       AND q.quote_sent_at < NOW() - INTERVAL '3 days' {opened} {sc}""", [int(tenant_id)] + p)
    return int((cur.fetchone() or {}).get("n") or 0)


# ── Where enquiries come from + AI Agent share ──────────────────────────────

def _by(rows):
    out = {}
    for r in rows:
        k = (r.get("rk") or [None])[0]
        out[k] = r
    return out


def channels(cur, rctx, b2b, box, flt, active, me, scope):
    """Enquiries (leads by channel) and sales won from them, for the channels enquiries arrive on."""
    rows = []
    if _ok(b2b, "leads"):
        leads = RB.run_summary(cur, rctx, _cfg({"subject": "leads", "g1": "source", "view": "summary",
                                                "period": "this_month"}, b2b, box, flt, active, me), scope)["rows"]
        won = {}
        if _ok(b2b, "deals"):
            won = _by(RB.run_summary(cur, rctx, _cfg({"subject": "deals", "f": "outcome|is|won", "g1": "source",
                                                      "m": "sum_value", "datef": "won", "view": "summary",
                                                      "period": "this_month"}, b2b, box, flt, active, me), scope)["rows"])
        got = _by(leads)
        top = max([int(got[k].get("n") or 0) for k in CH_ORDER if k in got] or [0]) or 1
        for k in CH_ORDER:
            if k not in got:
                continue
            n = int(got[k].get("n") or 0)
            w = won.get(k)
            rows.append({"key": k, "label": CH_LABEL[k], "color": CH_COLOR[k], "n": n, "pct": round(n * 100 / top),
                         "won": (w["cells"][1] if w and len(w.get("cells") or []) > 1 else ""), "rk": [k]})
    return {"rows": rows, "ai": aishare(cur, rctx, b2b, box, flt, active, me, scope)}


def aishare(cur, rctx, b2b, box, flt, active, me, scope):
    if not _ok(b2b, "conversations"):
        return None
    base = {"subject": "conversations", "period": "this_month"}
    # Answered chats only: your AI Agent on its own, or your team replied. Chats nobody answered yet are left out.
    ai, _ = _total(cur, rctx, _cfg(dict(base, f="vaiok|is|true"), b2b, box, flt, active, me), scope)
    team, _ = _total(cur, rctx, _cfg(dict(base, f="vstaff|gte|1"), b2b, box, flt, active, me), scope)
    total = ai + team
    if not total:
        return {"ai": 0, "team": 0, "pct": 0, "total": 0}
    return {"ai": ai, "team": team, "pct": round(ai * 100 / total), "total": total}


# ── Team table ──────────────────────────────────────────────────────────────

def team(cur, rctx, b2b, box, flt, active, scope):
    """Per person: won value, deals won, follow-ups on time, chats answered, open deals. Ranks everyone,
    so it follows Time only (a person who sees only their own records sees only their own row)."""
    box = dict(box, wcfg=dict(box.get("wcfg") or {}, member="own", member_key=None))
    people = {}

    now_box = dict(box, wcfg=dict(box["wcfg"], time="own", period=""))   # open deals: right now, not the Time

    def add(raw, field, measure=False):
        if not _ok(b2b, raw["subject"]):
            return False
        cfg = _cfg(dict(raw, view="summary"), b2b, now_box if raw.get("period") == "all" else box, flt, active, None)
        for r in RB.run_summary(cur, rctx, cfg, scope)["rows"]:
            k = (r.get("rk") or [None])[0]
            if not k or k == "__none__":
                continue
            p = people.setdefault(k, {"key": k, "name": r["labels"][0]})
            p[field] = r["cells"][1] if measure and len(r["cells"]) > 1 else r.get("n")
            if measure:
                p[field + "_num"] = float(r.get("mv") or 0)
        return True

    if _ok(b2b, "quotes"):
        add({"subject": "quotes", "f": "qstatus|is|won", "g1": "qassigned", "m": "sum_qvalue", "datef": "qclosed",
             "period": "this_month"}, "won", True)
    else:
        add({"subject": "deals", "f": "outcome|is|won", "g1": "assigned", "m": "sum_value", "datef": "won",
             "period": "this_month"}, "won", True)
    add({"subject": "deals", "f": "outcome|is|won", "g1": "assigned", "datef": "won", "period": "this_month"}, "deals_won")
    add({"subject": "followups", "f": ["fstatus|not|cancelled", "fstatus|not|upcoming"], "g1": "fassigned",
         "datef": "fdue", "period": "this_month"}, "fu_all")
    add({"subject": "followups", "f": ["fstatus|not|cancelled", "fstatus|not|upcoming", "fontime|is|true"],
         "g1": "fassigned", "datef": "fdue", "period": "this_month"}, "fu_ok")
    has_chats = add({"subject": "activity", "f": "areply|is|true", "g1": "awho", "m": "sum_qty", "period": "this_month"},
                    "chats", True)
    add({"subject": "deals", "f": "outcome|is|open_deal", "g1": "assigned", "m": "sum_value", "period": "all"}, "open", True)
    add({"subject": "deals", "f": "outcome|is|open_deal", "g1": "assigned", "period": "all"}, "open_n")
    rows = []
    for p in people.values():
        a, ok = int(p.get("fu_all") or 0), int(p.get("fu_ok") or 0)
        pct = round(ok * 100 / a) if a else None
        p["fu_pct"] = pct
        p["fu_level"] = None if pct is None else ("ok" if pct >= 80 else ("warn" if pct >= 60 else "bad"))
        rows.append(p)
    rows.sort(key=lambda x: (-(x.get("won_num") or 0), x["name"].lower()))
    return {"rows": rows, "has_chats": has_chats, "won_label": "Won (value)"}


# ── Lists that are not a report ─────────────────────────────────────────────

def _ago(ts):
    if not ts:
        return ""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    mins = int((datetime.now(timezone.utc) - ts).total_seconds() // 60)
    if mins < 60:
        return f"{max(mins, 0)} min"
    if mins < 60 * 24:
        return f"{mins // 60} h {mins % 60:02d} min"
    return f"{mins // (60 * 24)} days"


def minutes(v) -> str:
    """Minutes in words: 41 min, 1 h 40 min, 2 days."""
    try:
        m = int(round(float(v or 0)))
    except (TypeError, ValueError):
        return "—"
    if m < 60:
        return f"{m} min"
    if m < 60 * 24:
        return f"{m // 60} h {m % 60:02d} min" if m % 60 else f"{m // 60} h"
    return f"{m // (60 * 24)} days"


def handover_count(cur, tenant_id) -> int:
    """All chats waiting after a hand-over: website, WhatsApp and Email (counted, not just the first page)."""
    tid = int(tenant_id)
    n = 0
    for table, where in (("handoff_requests", "status = 'pending'"), ("wa_handoff_state", "resolved_at IS NULL"),
                         ("email_threads", "ai_stopped AND needs_reply")):
        cur.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (table,))
        if (cur.fetchone() or {}).get("ok"):
            cur.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE tenant_id = %s AND {where}", (tid,))
            n += int((cur.fetchone() or {}).get("n") or 0)
    return n


def handovers(cur, tenant_id, limit):
    """Chats your AI Agent handed to your team that still wait: website, WhatsApp and Email, oldest first.
    Each channel is read oldest first, so the oldest are always in the list however many are waiting."""
    tid = int(tenant_id)
    items = []

    def exists(table):
        cur.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (table,))
        return bool((cur.fetchone() or {}).get("ok"))

    if exists("handoff_requests"):
        cur.execute("""SELECT created_at AS at, COALESCE(NULLIF(visitor_name, ''), NULLIF(visitor_email, ''), 'Website visitor') AS who,
                              visitor_message AS why
                         FROM handoff_requests WHERE tenant_id = %s AND status = 'pending'
                        ORDER BY created_at LIMIT %s""", (tid, limit))
        items += [(r["at"], r["who"], "website", r["why"]) for r in cur.fetchall()]
    if exists("wa_handoff_state"):
        cur.execute("""SELECT h.escalated_at AS at, h.customer_phone AS who,
                              (SELECT m.content FROM wa_message_log m WHERE m.tenant_id = h.tenant_id
                                  AND m.customer_phone = h.customer_phone AND m.direction = 'inbound'
                                ORDER BY m.created_at DESC LIMIT 1) AS why
                         FROM wa_handoff_state h WHERE h.tenant_id = %s AND h.resolved_at IS NULL
                        ORDER BY h.escalated_at LIMIT %s""", (tid, limit))
        items += [(r["at"], r["who"], "whatsapp", r["why"]) for r in cur.fetchall()]
    if exists("email_threads"):
        cur.execute("""SELECT COALESCE(NULLIF(customer_name, ''), customer_email) AS who, COALESCE(last_in_at, last_at) AS at,
                              subject AS why
                         FROM email_threads WHERE tenant_id = %s AND ai_stopped AND needs_reply
                        ORDER BY COALESCE(last_in_at, last_at) LIMIT %s""", (tid, limit))
        items += [(r["at"], r["who"], "email", r["why"]) for r in cur.fetchall()]
    far = datetime(1970, 1, 1, tzinfo=timezone.utc)
    items.sort(key=lambda x: (x[0].replace(tzinfo=timezone.utc) if x[0] and x[0].tzinfo is None else (x[0] or far)))
    rows = [{"cells": [who or "Customer", CH_LABEL[ch] + (" · " + (why or "")[:80] if why else ""), _ago(at)],
             "ch": ch, "url": url_for("portal.my_inbox", show="waiting")} for at, who, ch, why in items[:limit]]
    return rows, handover_count(cur, tid)


def emails_to_approve(cur, tenant_id, limit):
    cur.execute("SELECT to_regclass('email_messages') IS NOT NULL AS ok")
    if not (cur.fetchone() or {}).get("ok"):
        return [], 0
    cur.execute("""SELECT t.id, COALESCE(NULLIF(t.customer_name, ''), t.customer_email) AS who, t.subject, MIN(m.created_at) AS at
                     FROM email_messages m JOIN email_threads t ON t.id = m.thread_id
                    WHERE m.tenant_id = %s AND m.status = 'pending'
                    GROUP BY t.id ORDER BY MIN(m.created_at)""", (int(tenant_id),))
    allr = cur.fetchall()
    rows = [{"cells": [r["who"], r["subject"] or "(no subject)", _ago(r["at"])], "ch": "email",
             "url": url_for("portal.my_inbox", show="waiting")} for r in allr[:limit]]
    return rows, len(allr)


def demos_week(cur, tenant_id, limit, only_key):
    """Demos booked from now to the end of the week (Sunday), in the business's time zone."""
    try:
        import bookings_crm
        tz = bookings_crm.tenant_tz(cur, int(tenant_id))
    except Exception:
        tz = timezone.utc
    cur.execute("SELECT to_regclass('booking_appointments') IS NOT NULL AS ok")
    if not (cur.fetchone() or {}).get("ok"):
        return [], 0
    now = datetime.now(tz)
    end = (now + timedelta(days=6 - now.weekday())).replace(hour=23, minute=59, second=59)
    sc, p = ("AND l.assigned_key = %s", [only_key]) if only_key else ("", [])
    cur.execute(f"""SELECT a.id, a.start_at, l.customer_name, l.assigned_to, l.id AS lead_id
                      FROM booking_appointments a JOIN merchant_pipeline_leads l ON l.id = a.lead_id
                     WHERE a.tenant_id = %s AND a.status = 'booked' AND a.start_at >= %s AND a.start_at <= %s {sc}
                     ORDER BY a.start_at""", [int(tenant_id), now, end] + p)
    allr = cur.fetchall()
    rows = []
    for r in allr[:limit]:
        st = r["start_at"].astimezone(tz) if r["start_at"] else None
        rows.append({"cells": [r["customer_name"] or "Demo", (st.strftime("%a %d %b, %H:%M") if st else ""),
                               r["assigned_to"] or ""], "url": url_for("bookings.demos")})
    return rows, len(allr)


def recent_activity(tenant_id, limit):
    from portal_routes import _get_dashboard_recent_activity
    rows = []
    for r in _get_dashboard_recent_activity(int(tenant_id), limit=limit) or []:
        at = r.get("at")
        rows.append({"cells": [r.get("text") or "", _ago(at) + " ago" if at else ""], "url": r.get("url") or "#"})
    return rows, len(rows)


# ── Channel status ──────────────────────────────────────────────────────────

def channel_status(cur, rctx, b2b, tenant_id, scope):
    """Connected channels only: {key, label, color, state (ok|bad), waiting, extra, url}."""
    tid = int(tenant_id)
    waiting = {}
    if _ok(b2b, "conversations"):
        cfg = RB.read_config(RW._md({"subject": "conversations", "f": "vwait|is|true", "g1": "vch", "view": "summary",
                                     "period": "all"}), b2b)
        for r in RB.run_summary(cur, rctx, cfg, scope)["rows"]:
            waiting[(r.get("rk") or [None])[0]] = int(r.get("n") or 0)
    out = []
    cur.execute("SELECT chatbox_seen_at IS NOT NULL AS on FROM tenants WHERE id = %s", (tid,))
    if (cur.fetchone() or {}).get("on") or waiting.get("website"):
        out.append({"key": "website", "ok": True, "extra": "", "url": url_for("portal.my_inbox")})
    try:
        from portal_routes import _get_wa_connection
        if _get_wa_connection(tid):
            import wa_health
            v = wa_health.business_view(tid) or {}
            bad = v.get("state") == "red"
            out.append({"key": "whatsapp", "ok": not bad, "extra": "needs reconnecting" if bad else "",
                        "url": url_for("portal.whatsapp_connect")})
    except Exception as e:
        print("⚠️ channel status (WhatsApp):", e)
    try:
        import email_channel
        ec = email_channel.get_channel(tid)
        if ec and ec["status"] != "disconnected":
            ok = ec["status"] == "active"
            cur.execute("""SELECT COUNT(DISTINCT m.thread_id) AS n FROM email_messages m
                             JOIN email_threads t ON t.id = m.thread_id AND t.channel_id = %s
                            WHERE m.tenant_id = %s AND m.status = 'pending'""", (ec["id"], tid))   # own email only
            n = int((cur.fetchone() or {}).get("n") or 0)
            out.append({"key": "email", "ok": ok, "extra": (f"{n} email{'s' if n != 1 else ''} to approve" if n else "")
                        if ok else "needs reconnecting", "url": url_for("portal.my_inbox")})
    except Exception as e:
        print("⚠️ channel status (Email):", e)
    try:
        cur.execute("SELECT to_regclass('fb_pages') IS NOT NULL AS ok")
        if (cur.fetchone() or {}).get("ok"):
            cur.execute("SELECT 1 FROM fb_pages WHERE tenant_id = %s AND active LIMIT 1", (tid,))
            if cur.fetchone():
                out.append({"key": "facebook", "ok": True, "extra": "", "url": url_for("portal.my_inbox")})
    except Exception as e:
        cur.connection.rollback()
        print("⚠️ channel status (Messenger):", e)
    for c in out:
        c.update(label=CH_LABEL[c["key"]], color=CH_COLOR[c["key"]], waiting=waiting.get(c["key"], 0))
    return out


def cursor():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
