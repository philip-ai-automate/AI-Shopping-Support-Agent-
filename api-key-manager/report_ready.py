"""Ready-made dashboards and each person's home dashboard (Custom Dashboards Phase 2, 6 Dec 2026,
approved mock-up CXTSJaCPgSe5u88yihhRuv boards 5-14).

Ready-made dashboards live in the database (report_ready_dashboards), never in code: PhiXtra staff
change them in Admin › Ready-made dashboards. Each business gets its own copy of every ready-made
dashboard that suits it (report_dashboards.ready_key), so every existing dashboard feature (filters,
click-through, Print, Make a copy) works on it unchanged. When PhiXtra changes a ready-made
dashboard its version goes up and every business's copy is rebuilt the next time it is opened.

The seed below is only the first version, written once into the database by ensure_tables().

Template box (JSON): {"kind": number|list|board|report|heading|needs|channels|chstatus|team|aishare,
                      "pick": widget key, "ready": ready-made report key (kind report),
                      "title": optional, "note": heading text, "x","y","w","h": grid place,
                      "color": title band / tile colour, "member": "me" (always the person looking)}
"""
import json

import psycopg2.extras

from db import get_db_connection

NAVY, BLUE, TEAL, VIOLET, SLATE, RED, AMBER = "#0B1D40", "#1B64BE", "#00796B", "#5B3FD0", "#475467", "#B42318", "#8A5300"
COLORS = [("navy", NAVY), ("blue", BLUE), ("teal", TEAL), ("violet", VIOLET), ("slate", SLATE), ("red", RED), ("amber", AMBER)]
AUDIENCES = [("all", "Every business"), ("b2b", "Quote-based businesses"), ("b2c", "Online shops")]


def _b(kind, x, y, w, h, **kw):
    d = {"kind": kind, "x": x, "y": y, "w": w, "h": h}
    d.update(kw)
    return d


SEED = [
    {"key": "sales_overview", "name": "Sales overview", "audience": "b2b", "sort": 10, "boxes": [
        _b("number", 0, 0, 3, 2, pick="sales_won", color=NAVY),
        _b("number", 3, 0, 3, 2, pick="open_deals", title="Pipeline value", color=BLUE),
        _b("number", 6, 0, 3, 2, pick="quotes_waiting_value", color=TEAL),
        _b("number", 9, 0, 3, 2, pick="conversion", color=VIOLET),
        _b("needs", 0, 2, 6, 5, title="What needs me now", color=RED),
        _b("channels", 6, 2, 6, 5, title="Where enquiries come from", color=BLUE),
        _b("team", 0, 7, 7, 4, title="How is my team doing", color=TEAL),
        _b("report", 7, 7, 5, 4, ready="deal_funnel", title="How many deals sit at each stage?", color=VIOLET),
    ]},
    {"key": "sales_overview_shop", "name": "Sales overview", "audience": "b2c", "sort": 10, "boxes": [
        _b("number", 0, 0, 3, 2, pick="sales_value", color=NAVY),
        _b("number", 3, 0, 3, 2, pick="orders", title="Orders", color=BLUE),
        _b("number", 6, 0, 3, 2, pick="orders_from_chats", color=TEAL),
        _b("number", 9, 0, 3, 2, pick="conversion_orders", color=VIOLET),
        _b("needs", 0, 2, 6, 4, title="What needs me now", color=RED),
        _b("channels", 6, 2, 6, 4, title="Where enquiries come from", color=BLUE),
        _b("report", 0, 6, 6, 4, ready="orders_week", title="How many orders do we get each week?", color=NAVY),
        _b("report", 6, 6, 6, 4, ready="top_products", title="Which products and services sell most?", color=VIOLET),
        _b("report", 0, 10, 6, 4, ready="orders_status", title="Where are our orders up to?", color=TEAL),
        _b("report", 6, 10, 6, 4, ready="cart_recovery", title="What happens to carts left behind?", color=SLATE),
    ]},
    {"key": "my_day", "name": "My day", "audience": "all", "sort": 20, "member": "me", "boxes": [
        _b("number", 0, 0, 3, 2, pick="quotes_won", title="My won this month", color=NAVY),
        _b("number", 3, 0, 3, 2, pick="open_deals", title="My open deals", color=BLUE),
        _b("number", 6, 0, 3, 2, pick="followups_due", title="My follow-ups due today", color=RED),
        _b("number", 9, 0, 3, 2, pick="chats_waiting", title="My chats waiting for a reply", color=AMBER),
        _b("list", 0, 2, 6, 5, pick="followups_today", title="My follow-ups due today", color=RED),
        _b("list", 6, 2, 6, 5, pick="chats_waiting", title="My chats waiting for a reply", color=AMBER),
        _b("list", 0, 7, 6, 5, pick="quotes_waiting", title="My quotes waiting on the buyer", color=TEAL),
        _b("list", 6, 7, 6, 5, pick="deals_quiet", title="My deals gone quiet", color=VIOLET),
        _b("list", 0, 12, 6, 4, pick="demos_week", title="Demos this week", color=BLUE),
        _b("list", 6, 12, 6, 4, pick="recent_activity", title="Recent activity", color=SLATE),
    ]},
    {"key": "inbox_ai", "name": "Inbox and AI Agent", "audience": "all", "sort": 30, "boxes": [
        _b("chstatus", 0, 0, 12, 3, title="Channel status", color=NAVY),
        _b("number", 0, 3, 3, 2, pick="enquiries_today", color=NAVY),
        _b("number", 3, 3, 3, 2, pick="answered_ai_today", color=VIOLET),
        _b("number", 6, 3, 3, 2, pick="answered_team_today", color=TEAL),
        _b("number", 9, 3, 3, 2, pick="chats_waiting", title="Waiting for a reply", color=AMBER),
        _b("list", 0, 5, 6, 4, pick="handovers", title="Chats your AI Agent handed to your team", color=AMBER),
        _b("list", 6, 5, 6, 4, pick="emails_approve", title="Emails waiting for your approval", color=RED),
        _b("list", 0, 9, 12, 4, pick="chats_waiting", title="Which chats are waiting for our reply?", color=RED),
        _b("aishare", 0, 13, 4, 4, title="How much did the AI Agent answer?", color=VIOLET),
        _b("report", 4, 13, 4, 4, ready="first_reply", title="How fast do we first reply?", color=TEAL),
        _b("report", 8, 13, 4, 4, ready="where_enquiries", title="Where do our enquiries come from?", color=BLUE),
    ]},
    {"key": "team_performance", "name": "Team performance", "audience": "all", "sort": 40, "boxes": [
        _b("number", 0, 0, 3, 2, pick="quotes_won", title="Won by the team", color=NAVY),
        _b("number", 3, 0, 3, 2, pick="followups_on_time", color=TEAL),
        _b("number", 6, 0, 3, 2, pick="avg_first_reply", color=BLUE),
        _b("number", 9, 0, 3, 2, pick="open_deals", title="Open deals", color=VIOLET),
        _b("team", 0, 2, 12, 4, title="Team table", color=NAVY),
        _b("board", 0, 6, 3, 4, pick="won_value", color=NAVY),
        _b("board", 3, 6, 3, 4, pick="deals_won", color=BLUE),
        _b("board", 6, 6, 3, 4, pick="chats_answered", color=TEAL),
        _b("board", 9, 6, 3, 4, pick="calls", color=VIOLET),
        _b("report", 0, 10, 6, 4, ready="followups", title="Are follow-ups done on time?", color=TEAL),
        _b("report", 6, 10, 6, 4, ready="open_deals_member", title="Who has the most open deals?", color=VIOLET),
    ]},
]

# The home Dashboard shows the person's home dashboard (Phase 2). False brings back the old fixed sections.
HOME_ON = True

# Settings › Dashboard › Ready-made (7 Dec 2026): first wording of each card. Saved once into
# report_ready_dashboards (description, for_label); Admin › Ready-made dashboards changes it after that.
_CARD_SEED = {
    "sales_overview": ("What have we sold, and where is each enquiry up to?", "Owners and managers"),
    "sales_overview_shop": ("Orders, sales and the enquiries that turn into orders.", "Online shops"),
    "my_day": ("What do I need to do today? Chats waiting, follow-ups due, quotes to send.", "Staff"),
    "inbox_ai": ("How many enquiries came in, how fast they were answered, and how much your AI Agent handled.", "Managers"),
    "team_performance": ("Who answered what, and who won what.", "Managers"),
}

_ok = False


def ensure_tables():
    """Tables + the first version of the ready-made dashboards (run_migrations.py)."""
    global _ok
    import report_dashboards as RD
    import report_access as RA
    import report_plan
    RD.ensure_tables()
    RD.ensure_widget_columns()
    RA.ensure_columns()
    report_plan.ensure_tables()      # ready_made columns (Phase 1)
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("""CREATE TABLE IF NOT EXISTS report_ready_dashboards (
                           id         SERIAL PRIMARY KEY,
                           key        VARCHAR(40) NOT NULL UNIQUE,
                           name       VARCHAR(80) NOT NULL,
                           audience   VARCHAR(8) NOT NULL DEFAULT 'all',
                           member     VARCHAR(8),
                           sort       INTEGER NOT NULL DEFAULT 0,
                           active     BOOLEAN NOT NULL DEFAULT TRUE,
                           version    INTEGER NOT NULL DEFAULT 1,
                           boxes      JSONB NOT NULL DEFAULT '[]'::jsonb,
                           updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           updated_by VARCHAR(160))""")
        cur.execute("""CREATE TABLE IF NOT EXISTS report_home_choice (
                           tenant_id  INTEGER NOT NULL,
                           person_key VARCHAR(64) NOT NULL,
                           dash_id    BIGINT NOT NULL REFERENCES report_dashboards(id) ON DELETE CASCADE,
                           updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           PRIMARY KEY (tenant_id, person_key))""")
        # Settings › Dashboard (7 Dec 2026): who chose each person's dashboard, and a one-time note
        # for the person when the company's IT chose it for them.
        for col, typ in (("set_by_key", "VARCHAR(64)"), ("set_by_label", "VARCHAR(160)"),
                         ("kind", "VARCHAR(10) NOT NULL DEFAULT 'self'"),
                         ("note_pending", "BOOLEAN NOT NULL DEFAULT FALSE")):
            cur.execute("SELECT 1 FROM information_schema.columns WHERE table_name='report_home_choice' AND column_name=%s",
                        (col,))
            if not cur.fetchone():
                cur.execute(f"ALTER TABLE report_home_choice ADD COLUMN {col} {typ}")
        for col, typ in (("ready_key", "VARCHAR(40)"), ("ready_version", "INTEGER")):
            cur.execute("SELECT 1 FROM information_schema.columns WHERE table_name='report_dashboards' AND column_name=%s", (col,))
            if not cur.fetchone():
                cur.execute(f"ALTER TABLE report_dashboards ADD COLUMN {col} {typ}")
        # One copy per business: two pages opening at once can't both build it.
        cur.execute("""CREATE UNIQUE INDEX IF NOT EXISTS uq_report_dash_ready ON report_dashboards (tenant_id, ready_key)
                        WHERE ready_key IS NOT NULL""")
        cur.execute("SELECT 1 FROM information_schema.columns WHERE table_name='report_dashboard_boxes' AND column_name='color'")
        if not cur.fetchone():
            cur.execute("ALTER TABLE report_dashboard_boxes ADD COLUMN color VARCHAR(9)")
        # The reports behind ready-made boxes belong to PhiXtra (before 7 Dec 2026 they were saved under
        # whoever opened the dashboard first, who could then change or delete them for everyone).
        cur.execute("""UPDATE report_defs r SET created_by_key = 'phixtra', created_by = 'PhiXtra'
                        WHERE COALESCE(r.created_by_key, '') <> 'phixtra'
                          AND EXISTS (SELECT 1 FROM report_dashboard_boxes b JOIN report_dashboards d ON d.id = b.dashboard_id
                                       WHERE b.report_id = r.id AND d.ready_key IS NOT NULL)""")
        cur.execute("CREATE TABLE IF NOT EXISTS plan_seed_seen (slug TEXT PRIMARY KEY)")
        cur.execute("SELECT 1 FROM plan_seed_seen WHERE slug='ready_dashboards_20261206'")
        if not cur.fetchone():
            for t in SEED:
                cur.execute("""INSERT INTO report_ready_dashboards (key, name, audience, member, sort, boxes, updated_by)
                               VALUES (%s,%s,%s,%s,%s,%s,'PhiXtra') ON CONFLICT (key) DO NOTHING""",
                            (t["key"], t["name"], t["audience"], t.get("member"), t["sort"], json.dumps(t["boxes"])))
            # Sales overview dashboards PhiXtra filled in before Phase 2 stay, renamed, with any changes the
            # business made. They still don't count towards the plan's dashboards limit (ready_made stays TRUE).
            cur.execute("""UPDATE report_dashboards SET name = 'Sales overview (my copy)'
                            WHERE COALESCE(ready_made, FALSE) AND ready_key IS NULL AND name = 'Sales overview'""")
            cur.execute("INSERT INTO plan_seed_seen (slug) VALUES ('ready_dashboards_20261206')")
        # Admin box editor (7 Dec 2026): a draft, the filters at the top, and the last 10 published versions.
        for col, typ in (("draft", "JSONB"), ("filters", "JSONB"), ("published_n", "INTEGER NOT NULL DEFAULT 0")):
            cur.execute("SELECT 1 FROM information_schema.columns WHERE table_name='report_ready_dashboards' AND column_name=%s",
                        (col,))
            if not cur.fetchone():
                cur.execute(f"ALTER TABLE report_ready_dashboards ADD COLUMN {col} {typ}")
        # The card on Settings › Dashboard › Ready-made (7 Dec 2026).
        for col, typ in (("description", "TEXT"), ("for_label", "VARCHAR(80)")):
            cur.execute("SELECT 1 FROM information_schema.columns WHERE table_name='report_ready_dashboards' AND column_name=%s",
                        (col,))
            if not cur.fetchone():
                cur.execute(f"ALTER TABLE report_ready_dashboards ADD COLUMN {col} {typ}")
        # No "Show numbers for" filter on any dashboard (7 Dec 2026, user): take it off every saved dashboard.
        cur.execute("SELECT 1 FROM plan_seed_seen WHERE slug='no_member_filter_20261207'")
        if not cur.fetchone():
            cur.execute("""UPDATE report_dashboards SET filters = filters - 'member'
                            WHERE jsonb_typeof(filters) = 'array' AND jsonb_exists(filters, 'member')""")
            cur.execute("""ALTER TABLE report_dashboards ALTER COLUMN filters SET DEFAULT '["period"]'::jsonb""")
            cur.execute("""UPDATE report_ready_dashboards SET filters = filters - 'member'
                            WHERE jsonb_typeof(filters) = 'array' AND jsonb_exists(filters, 'member')""")
            cur.execute("""UPDATE report_ready_dashboards SET draft = jsonb_set(draft, '{filters}', (draft->'filters') - 'member')
                            WHERE jsonb_typeof(draft->'filters') = 'array' AND jsonb_exists(draft->'filters', 'member')""")
            cur.execute("SELECT to_regclass('report_ready_versions') IS NOT NULL AS x")
            if cur.fetchone()[0]:
                cur.execute("""UPDATE report_ready_versions SET filters = filters - 'member'
                                WHERE jsonb_typeof(filters) = 'array' AND jsonb_exists(filters, 'member')""")
            cur.execute("INSERT INTO plan_seed_seen (slug) VALUES ('no_member_filter_20261207')")
        cur.execute("SELECT 1 FROM plan_seed_seen WHERE slug='ready_cards_20261207'")
        if not cur.fetchone():
            for k, (desc, for_label) in _CARD_SEED.items():
                cur.execute("""UPDATE report_ready_dashboards SET description = COALESCE(description, %s),
                                      for_label = COALESCE(for_label, %s) WHERE key = %s""", (desc, for_label, k))
            cur.execute("INSERT INTO plan_seed_seen (slug) VALUES ('ready_cards_20261207')")
        cur.execute("""CREATE TABLE IF NOT EXISTS report_ready_versions (
                           id           SERIAL PRIMARY KEY,
                           ready_id     INTEGER NOT NULL REFERENCES report_ready_dashboards(id) ON DELETE CASCADE,
                           n            INTEGER NOT NULL,
                           name         VARCHAR(80),
                           member       VARCHAR(8),
                           filters      JSONB,
                           boxes        JSONB NOT NULL DEFAULT '[]'::jsonb,
                           published_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           published_by VARCHAR(160),
                           UNIQUE (ready_id, n))""")
        cur.execute("SELECT id, boxes, name, member, updated_at, updated_by, published_n FROM report_ready_dashboards")
        for rid, boxes, name, member, at, by, pn in cur.fetchall():
            boxes, changed = _with_ids(boxes)
            if changed:              # every box gets an id, so a draft can say what changed (copies are not rebuilt)
                cur.execute("UPDATE report_ready_dashboards SET boxes=%s WHERE id=%s", (json.dumps(boxes), rid))
            if not pn and boxes:     # what businesses have today is version 1
                cur.execute("UPDATE report_ready_dashboards SET published_n = 1 WHERE id=%s", (rid,))
                cur.execute("""INSERT INTO report_ready_versions (ready_id, n, name, member, boxes, published_at, published_by)
                               VALUES (%s, 1, %s, %s, %s, %s, %s) ON CONFLICT (ready_id, n) DO NOTHING""",
                            (rid, name, member, json.dumps(boxes), at, by or "PhiXtra"))
        conn.commit()
        _ok = True
        print("✅ report_ready: ready-made dashboards ready")
    except Exception as e:
        conn.rollback()
        print("⚠️ report_ready.ensure_tables:", e)
    finally:
        cur.close()
        conn.close()


def _db():
    """A connection. Tables are made by run_migrations.py; a web request only checks they are there
    (never runs table changes itself — they can wait on locks while people use the portal)."""
    global _ok
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    if not _ok:
        cur.execute("SELECT to_regclass('report_ready_dashboards') IS NOT NULL AS t, to_regclass('report_home_choice') IS NOT NULL AS h")
        r = cur.fetchone()
        if not (r["t"] and r["h"]):
            conn.close()
            ensure_tables()
            conn = get_db_connection()
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        _ok = True
    return conn, cur


def templates(active_only=True) -> list:
    """active_only: what businesses get — switched on and published at least once."""
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM report_ready_dashboards" + (" WHERE active AND published_n > 0" if active_only else "") +
                    " ORDER BY sort, id")
        return cur.fetchall()
    finally:
        conn.close()


def suits(t, is_b2b, is_b2c) -> bool:
    a = t["audience"]
    if a == "b2c":
        return is_b2c and not is_b2b
    if a == "b2b":
        return is_b2b or not is_b2c
    return True


# ── Each business's copies ───────────────────────────────────────────────────

_LOCK = 61206      # advisory lock family: one sync per business at a time


def sync(tenant_id, actor, is_b2b, is_b2c, save_report) -> None:
    """Makes sure the business has an up-to-date copy of every ready-made dashboard that suits it.
    save_report(name, ready_key) -> report_defs id (made ready_made) or None if the business can't use it.
    One page at a time per business does this (a second page opening at the same moment shows what is there)."""
    tid = int(tenant_id)
    want = [t for t in templates() if suits(t, is_b2b, is_b2c)]
    lock = get_db_connection()
    try:
        lc = lock.cursor()
        lc.execute("SELECT pg_try_advisory_lock(%s, %s)", (_LOCK, tid))
        if not lc.fetchone()[0]:
            return
        lock.commit()
        try:
            conn, cur = _db()
            try:
                cur.execute("""SELECT id, ready_key, ready_version FROM report_dashboards
                                WHERE tenant_id=%s AND ready_key IS NOT NULL""", (tid,))
                have = {r["ready_key"]: r for r in cur.fetchall()}
            finally:
                conn.close()
            wanted = {t["key"] for t in want}
            for key, r in have.items():          # switched off, or no longer suits this business
                if key not in wanted:
                    _drop(tid, r["id"])
            for t in want:
                r = have.get(t["key"])
                if r and r["ready_version"] == t["version"]:
                    continue
                _build(tid, t, save_report, r["id"] if r else None)
        finally:
            lc.execute("SELECT pg_advisory_unlock(%s, %s)", (_LOCK, tid))
            lock.commit()
    finally:
        lock.close()


def _drop(tid, dash_id):
    conn, cur = _db()
    try:
        cur.execute("DELETE FROM report_dashboards WHERE id=%s AND tenant_id=%s AND ready_key IS NOT NULL", (dash_id, tid))
        _clean_reports(cur, tid)
        conn.commit()
    finally:
        conn.close()


def _clean_reports(cur, tid):
    """Reports PhiXtra made for dashboard boxes that no dashboard uses any more. Only ones over an hour old,
    so a report being added as a box right now is never removed before its box is saved."""
    cur.execute("""DELETE FROM report_defs r WHERE r.tenant_id=%s AND COALESCE(r.ready_made, FALSE)
                      AND r.created_at < NOW() - INTERVAL '1 hour'
                      AND NOT EXISTS (SELECT 1 FROM report_dashboard_boxes b WHERE b.report_id = r.id)""", (tid,))


def filter_list(t) -> list:
    """The filters at the top: as PhiXtra chose in the editor, else Time and Team member (Time only when the
    dashboard always shows the person's own work, like My day)."""
    # Time only: no dashboard-wide Team member filter ("Show numbers for") since 7 Dec 2026 (user: a dashboard is not a report).
    if t.get("filters") is not None:
        return [f for f in t["filters"] if f == "period"]
    return ["period"]


def _filters(t):
    return json.dumps(filter_list(t))


def _build(tid, t, save_report, dash_id=None):
    """(Re)builds one business's copy of ready-made dashboard t. The reports behind its boxes are saved
    first; the dashboard and all its boxes then change in one step, so nobody sees it half built."""
    rows = []
    pos = 0
    for b in t["boxes"] or []:
        kind = b.get("kind")
        rid = None
        if kind == "report":
            rid = save_report(b.get("title") or "", b.get("ready"))
            if not rid:
                continue
        pos += 1
        wcfg = {}
        if b.get("pick"):
            wcfg["pick"] = b["pick"]
        if b.get("title"):
            wcfg["title"] = b["title"]
        if t.get("member") == "me" or b.get("member") == "me":
            wcfg["member"] = "me"
        rows.append((rid, b.get("note") if kind == "heading" else None, pos, kind if kind != "report" else None,
                     json.dumps(wcfg), b.get("x", 0), b.get("y", 0), b.get("w", 6), b.get("h", 4), b.get("color")))
    conn, cur = _db()
    try:
        if dash_id:
            cur.execute("""UPDATE report_dashboards SET name=%s, ready_version=%s, updated_at=NOW(), visibility='everyone',
                                                        filters=%s
                            WHERE id=%s AND tenant_id=%s AND ready_key IS NOT NULL""",
                        (t["name"], t["version"], _filters(t), dash_id, tid))
            if not cur.rowcount:
                conn.rollback()
                return
            cur.execute("DELETE FROM report_dashboard_boxes WHERE dashboard_id=%s", (dash_id,))
        else:
            cur.execute("""INSERT INTO report_dashboards (tenant_id, name, position, created_by_key, created_by,
                                                          ready_made, ready_key, ready_version, visibility, filters)
                           VALUES (%s,%s,%s,'phixtra','PhiXtra',TRUE,%s,%s,'everyone',%s)
                           ON CONFLICT (tenant_id, ready_key) WHERE ready_key IS NOT NULL DO NOTHING RETURNING id""",
                        (tid, t["name"], t["sort"] - 1000, t["key"], t["version"], _filters(t)))
            r = cur.fetchone()
            if not r:                         # made a moment ago by another page
                conn.rollback()
                return
            dash_id = r["id"]
        for r in rows:
            cur.execute("""INSERT INTO report_dashboard_boxes (dashboard_id, report_id, note, size, position, kind, wcfg,
                                                               gx, gy, gw, gh, color)
                           VALUES (%s,%s,%s,'m',%s,%s,%s,%s,%s,%s,%s,%s)""", (dash_id,) + r)
        _clean_reports(cur, tid)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def ready_ids(tenant_id) -> dict:
    """{dash_id: ready_key} for this business's ready-made dashboards."""
    conn, cur = _db()
    try:
        cur.execute("SELECT id, ready_key FROM report_dashboards WHERE tenant_id=%s AND ready_key IS NOT NULL",
                    (int(tenant_id),))
        return {r["id"]: r["ready_key"] for r in cur.fetchall()}
    finally:
        conn.close()


# ── Home dashboard ───────────────────────────────────────────────────────────

def home_choice(tenant_id, person_key):
    conn, cur = _db()
    try:
        cur.execute("SELECT dash_id FROM report_home_choice WHERE tenant_id=%s AND person_key=%s",
                    (int(tenant_id), person_key))
        r = cur.fetchone()
        return r["dash_id"] if r else None
    finally:
        conn.close()


def home_row(tenant_id, person_key):
    """The saved choice with who made it (Settings › Dashboard, 7 Dec 2026), or None (default for the role)."""
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM report_home_choice WHERE tenant_id=%s AND person_key=%s", (int(tenant_id), person_key))
        return cur.fetchone()
    finally:
        conn.close()


def home_rows(tenant_id) -> dict:
    """person_key → saved choice, for the whole business (the team table)."""
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM report_home_choice WHERE tenant_id=%s", (int(tenant_id),))
        return {r["person_key"]: r for r in cur.fetchall()}
    finally:
        conn.close()


def set_home(tenant_id, person_key, dash_id, by=None) -> None:
    """by: whoever chose it for this person (the company's IT); None or the person = their own choice.
    IT's choice replaces the person's own, and the person sees a note once (user OK 7 Dec 2026)."""
    assigned = bool(by) and by.get("key") != person_key
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO report_home_choice (tenant_id, person_key, dash_id, kind, set_by_key, set_by_label, note_pending)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (tenant_id, person_key) DO UPDATE SET dash_id = EXCLUDED.dash_id, kind = EXCLUDED.kind,
                              set_by_key = EXCLUDED.set_by_key, set_by_label = EXCLUDED.set_by_label,
                              note_pending = EXCLUDED.note_pending, updated_at = NOW()""",
                    (int(tenant_id), person_key, int(dash_id), "assigned" if assigned else "self",
                     (by or {}).get("key") or person_key, (by or {}).get("label") if assigned else None, assigned))
        conn.commit()
    finally:
        conn.close()


def clear_home(tenant_id, person_key) -> None:
    """Back to the default for the person's role."""
    conn, cur = _db()
    try:
        cur.execute("DELETE FROM report_home_choice WHERE tenant_id=%s AND person_key=%s", (int(tenant_id), person_key))
        conn.commit()
    finally:
        conn.close()


def note_seen(tenant_id, person_key) -> None:
    conn, cur = _db()
    try:
        cur.execute("UPDATE report_home_choice SET note_pending = FALSE WHERE tenant_id=%s AND person_key=%s AND note_pending",
                    (int(tenant_id), person_key))
        conn.commit()
    finally:
        conn.close()


def default_key(is_owner, sees_all, has_crm, has_inbox) -> str:
    """Home before anyone chooses (board 7 C, user OK 6 Dec 2026)."""
    if is_owner or sees_all:
        return "sales_overview"
    if has_crm:
        return "my_day"
    if has_inbox:
        return "inbox_ai"
    return "sales_overview"


def default_key_for(perms: dict) -> str:
    """default_key for a team member from their role's ticks (the team table on Settings › Dashboard).
    Same rule as portal_routes._role_sees_all: "See all leads", or any Team tick, sees all."""
    perms = perms or {}
    sees_all = bool(perms.get("leads.see_all")) or any(v for k, v in perms.items() if k.startswith("team."))
    return default_key(False, sees_all, bool(perms.get("crm.pipeline_board_view")), bool(perms.get("inbox.page")))


# ── Admin › Ready-made dashboards ────────────────────────────────────────────

def get_template(tid):
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM report_ready_dashboards WHERE id=%s", (int(tid),))
        return cur.fetchone()
    finally:
        conn.close()


def save_template(tid, name, audience, sort, active, boxes, who, description=None, for_label=None) -> bool:
    """Saves PhiXtra's change; the version goes up so every business's copy is rebuilt.
    description / for_label: the card on Settings › Dashboard › Ready-made (None = unchanged)."""
    conn, cur = _db()
    try:
        cur.execute("""UPDATE report_ready_dashboards SET name=%s, audience=%s, sort=%s, active=%s, boxes=%s,
                              description = COALESCE(%s, description), for_label = COALESCE(%s, for_label),
                              version = version + 1, updated_at = NOW(), updated_by = %s
                        WHERE id=%s""", (name[:80], audience, int(sort), bool(active), json.dumps(boxes),
                                         description, for_label, who, int(tid)))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def box_label(b) -> str:
    """A ready-made box in words, for Admin."""
    import report_widgets as RW
    import report_plain as RP
    k = b.get("kind")
    if k == "heading":
        return "Heading “" + ((b.get("note") or "").strip().split("\n")[0][:60] or "Heading") + "”"
    if b.get("title"):
        return b["title"]
    if k == "report":
        return RP.QUESTIONS.get(b.get("ready") or "", b.get("ready") or "Report")
    sp = RW.BY_KIND.get(k, {}).get(b.get("pick") or "")
    return sp[1] if sp else RW.TYPE_NAMES.get(k, k or "")


# ── Admin box editor: draft, Publish, earlier versions (7 Dec 2026, user OK on mock-up boards 15–17:
#    draft then Publish, keep the last 10 versions, new ready-made dashboards) ─────────────────────────────

KEEP_VERSIONS = 10
COLOR_NAMES = {v: n.capitalize() for n, v in COLORS}
FILTER_NAMES = {"period": "Time"}   # no dashboard-wide Team member filter ("Show numbers for") since 7 Dec 2026 (user: a dashboard is not a report)
MAX_BOXES = 25


def _with_ids(boxes):
    """(boxes, changed): each box with its own number, so a change can be followed from draft to published."""
    out = [dict(b) for b in (boxes or []) if isinstance(b, dict)]
    top = max([b["id"] for b in out if isinstance(b.get("id"), int)] or [0])
    seen, changed = set(), False
    for b in out:
        if not isinstance(b.get("id"), int) or b["id"] in seen:
            top += 1
            b["id"], changed = top, True
        seen.add(b["id"])
    return out, changed


def clean_box(b):
    """A box from the editor, checked: only kinds, numbers, lists and questions that exist; places on the grid."""
    import report_widgets as RW
    import report_subjects as RS
    if not isinstance(b, dict) or b.get("kind") not in RW.TYPE_NAMES:
        return None
    k = b["kind"]
    try:
        out = {"kind": k, "id": int(b.get("id"))}
    except (TypeError, ValueError):
        return None
    if k in ("number", "list", "board"):
        if (b.get("pick") or "") not in RW.BY_KIND[k]:
            return None
        out["pick"] = b["pick"]
    elif k == "report":
        if (b.get("ready") or "") not in RS.READY_BY_KEY:
            return None
        out["ready"] = b["ready"]
    elif k == "heading":
        out["note"] = str(b.get("note") or "").strip()[:2000] or "Heading"
    if k != "heading":
        t = " ".join(str(b.get("title") or "").split())[:80]
        if t:
            out["title"] = t
        if b.get("color") in COLOR_NAMES:
            out["color"] = b["color"]
    if b.get("member") == "me":
        out["member"] = "me"
    dw, dh = RW.SIZE[k]
    p = RW.clean_place(b.get("x", 0), b.get("y", 0), b.get("w", dw), b.get("h", dh), k)
    if not p:
        return None
    out.update(x=p[0], y=p[1], w=p[2], h=p[3])
    return out


def clean_draft(d) -> dict:
    d = d if isinstance(d, dict) else {}
    boxes, ids = [], set()
    for b in (d.get("boxes") or [])[:MAX_BOXES]:
        c = clean_box(b)
        if c and c["id"] not in ids:
            boxes.append(c)
            ids.add(c["id"])
    boxes.sort(key=lambda b: (b["y"], b["x"]))
    member = "me" if d.get("member") == "me" else None
    filters = [f for f in ("period",) if f in (d.get("filters") or [])]
    return {"boxes": boxes, "member": member, "filters": filters}


def live_of(t) -> dict:
    """What businesses get now, in the draft's shape."""
    return {"boxes": _with_ids(t["boxes"])[0], "member": t.get("member"), "filters": filter_list(t)}


def draft_of(t) -> dict:
    return t.get("draft") or live_of(t)


def changes(t, d=None) -> list:
    """The draft's changes in words (Admin list, the editor's status and the Publish check)."""
    d = d if d is not None else t.get("draft")
    if not d:
        return []
    live = live_of(t)
    old = {b["id"]: b for b in live["boxes"]}
    new = {b["id"]: b for b in d.get("boxes") or []}
    out = []
    if (d.get("member") or None) != (live["member"] or None):
        out.append("Whose work: " + ("always the person’s own work" if d.get("member") == "me"
                                     else "everyone’s, with the Team member filter"))
    if sorted(d.get("filters") or []) != sorted(live["filters"]):
        out.append("Filters at the top: " + (" and ".join(FILTER_NAMES[f] for f in d.get("filters") or []) or "none"))
    for i, b in new.items():
        o = old.get(i)
        if not o:
            out.append("Added: " + box_label(b))
            continue
        lab = box_label(o)
        if (b.get("kind"), b.get("pick"), b.get("ready")) != (o.get("kind"), o.get("pick"), o.get("ready")):
            out.append(f"{lab}: now shows {box_label(dict(b, title=None))}")
        if b.get("kind") == "heading" and (b.get("note") or "") != (o.get("note") or ""):
            out.append(f"{lab}: words changed")
        elif (b.get("title") or "") != (o.get("title") or ""):
            out.append(f"{lab}: name changed to “{box_label(b)}”")
        if (b.get("color") or "") != (o.get("color") or ""):
            out.append(f"{lab}: colour changed to {COLOR_NAMES.get(b.get('color'), 'none')}")
        if tuple(b.get(k) for k in "xywh") != tuple(o.get(k) for k in "xywh"):
            out.append(f"{lab}: moved or resized")
    for i, o in old.items():
        if i not in new:
            out.append("Removed: " + box_label(o))
    return out


def save_draft(tid, d, who):
    """Saves the editor's boxes as the draft (nothing changes for businesses). (draft, changes) or None."""
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM report_ready_dashboards WHERE id=%s FOR UPDATE", (int(tid),))
        t = cur.fetchone()
        if not t:
            conn.rollback()
            return None
        d = clean_draft(d)
        ch = changes(t, d)
        keep = d if (ch or not t["published_n"]) else None     # no changes: no draft
        cur.execute("UPDATE report_ready_dashboards SET draft=%s, updated_at=NOW(), updated_by=%s WHERE id=%s",
                    (json.dumps(keep) if keep else None, who, int(tid)))
        conn.commit()
        return d, ch
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def discard_draft(tid) -> None:
    conn, cur = _db()
    try:
        cur.execute("UPDATE report_ready_dashboards SET draft=NULL WHERE id=%s AND published_n > 0", (int(tid),))
        conn.commit()
    finally:
        conn.close()


def publish(tid, who):
    """The draft becomes what every business gets (their copies are rebuilt the next time they open their
    dashboards). Returns the version number, "empty" or None (nothing to publish)."""
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM report_ready_dashboards WHERE id=%s FOR UPDATE", (int(tid),))
        t = cur.fetchone()
        if not t or not t["draft"]:
            conn.rollback()
            return None
        d = clean_draft(t["draft"])
        if not d["boxes"]:
            conn.rollback()
            return "empty"
        n = (t["published_n"] or 0) + 1
        cur.execute("""UPDATE report_ready_dashboards SET boxes=%s, member=%s, filters=%s, draft=NULL, published_n=%s,
                              version = version + 1, updated_at=NOW(), updated_by=%s WHERE id=%s""",
                    (json.dumps(d["boxes"]), d["member"], json.dumps(d["filters"]), n, who, int(tid)))
        cur.execute("""INSERT INTO report_ready_versions (ready_id, n, name, member, filters, boxes, published_by)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                    (int(tid), n, t["name"], d["member"], json.dumps(d["filters"]), json.dumps(d["boxes"]), who))
        cur.execute("DELETE FROM report_ready_versions WHERE ready_id=%s AND n <= %s", (int(tid), n - KEEP_VERSIONS))
        conn.commit()
        return n
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def versions(tid) -> list:
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, n, published_at, published_by, jsonb_array_length(boxes) AS nboxes
                         FROM report_ready_versions WHERE ready_id=%s ORDER BY n DESC""", (int(tid),))
        return cur.fetchall()
    finally:
        conn.close()


def versions_max_id(tid) -> int:
    """The highest box number in any kept version, so a new box never takes the number of an older one
    (Bring back would then call a different box "changed" instead of removed and added)."""
    conn, cur = _db()
    try:
        cur.execute("""SELECT COALESCE(MAX((b->>'id')::int), 0) AS m FROM report_ready_versions v,
                              jsonb_array_elements(v.boxes) b WHERE v.ready_id=%s AND (b->>'id') ~ '^[0-9]+$'""", (int(tid),))
        return cur.fetchone()["m"]
    finally:
        conn.close()


def bring_back(tid, vid, who):
    """An earlier version goes into the draft; businesses keep what they have until Publish."""
    conn, cur = _db()
    try:
        cur.execute("SELECT member, filters, boxes FROM report_ready_versions WHERE id=%s AND ready_id=%s",
                    (int(vid), int(tid)))
        v = cur.fetchone()
    finally:
        conn.close()
    if not v:
        return None
    return save_draft(tid, {"boxes": v["boxes"], "member": v["member"],
                            "filters": v["filters"] if v["filters"] is not None else filter_list(v)}, who)


def create_template(name, audience, who):
    """A new ready-made dashboard: nobody gets it until it is published."""
    import secrets
    conn, cur = _db()
    try:
        cur.execute("SELECT COALESCE(MAX(sort), 0) + 10 AS s FROM report_ready_dashboards")
        sort = min(999, cur.fetchone()["s"])
        draft = {"boxes": [], "member": None, "filters": ["period"]}
        cur.execute("""INSERT INTO report_ready_dashboards (key, name, audience, sort, boxes, draft, filters, published_n, updated_by)
                       VALUES (%s,%s,%s,%s,'[]'::jsonb,%s,%s,0,%s) RETURNING id""",
                    ("ready_" + secrets.token_hex(6), name[:80], audience, sort, json.dumps(draft),
                     json.dumps(draft["filters"]), who))
        rid = cur.fetchone()["id"]
        conn.commit()
        return rid
    finally:
        conn.close()


def register(bp):
    """Admin › Configuration › Ready-made dashboards (owner only, 6 Dec 2026; box editor 7 Dec 2026)."""
    from flask import flash, jsonify, redirect, render_template, request, session, url_for

    def _owner():
        from portal_admin_routes import _require_owner
        return _require_owner()

    def _who():
        from portal_admin_routes import _admin_user
        return _admin_user()

    def _audit(action, details):
        from db import insert_audit_log
        try:
            insert_audit_log(admin_username=_who(), action=action, details=details)
        except Exception as e:
            print("⚠️ ready dashboard audit:", e)

    def _businesses(t):
        import report_dashboard_routes as DR
        return [b for b in DR.ready_businesses() if suits(t, b["b2b"], b["b2c"])]

    @bp.route("/ready-dashboards")
    def ready_dashboards():
        r = _owner()
        if r:
            return r
        from portal_admin_routes import _disk_warning_ctx
        rows = templates(active_only=False)
        for t in rows:
            t["box_names"] = [box_label(b) for b in (t["boxes"] or [])]
            t["changes"] = changes(t) if t["published_n"] else []
        return render_template("portal/admin_ready_dashboards.html", rows=rows, audiences=AUDIENCES, **_disk_warning_ctx())

    @bp.route("/ready-dashboards/new", methods=["POST"])
    def ready_dashboards_new():
        r = _owner()
        if r:
            return r
        name = " ".join((request.form.get("name") or "").split())[:80]
        aud = request.form.get("audience") if request.form.get("audience") in dict(AUDIENCES) else "all"
        if not name:
            flash("Please give the new dashboard a name.", "warning")
            return redirect(url_for("portal_admin.ready_dashboards"))
        tid = create_template(name, aud, _who())
        _audit("ready_dashboard_new", {"id": tid, "name": name, "audience": aud})
        return redirect(url_for("portal_admin.ready_dashboards_edit", tid=tid))

    @bp.route("/ready-dashboards/<int:tid>", methods=["POST"])
    def ready_dashboards_save(tid):
        r = _owner()
        if r:
            return r
        t = get_template(tid)
        if not t:
            flash("That ready-made dashboard no longer exists.", "warning")
            return redirect(url_for("portal_admin.ready_dashboards"))
        f = request.form
        name = " ".join((f.get("name") or "").split())[:80]
        aud = f.get("audience") if f.get("audience") in dict(AUDIENCES) else t["audience"]
        try:
            sort = max(0, min(999, int(f.get("sort") or t["sort"])))
        except ValueError:
            sort = t["sort"]
        if not name:
            flash("Please give the dashboard a name.", "warning")
            return redirect(url_for("portal_admin.ready_dashboards"))
        save_template(tid, name, aud, sort, f.get("active") == "1", t["boxes"] or [], _who(),
                      description=" ".join((f.get("description") or "").split())[:300] if "description" in f else None,
                      for_label=" ".join((f.get("for_label") or "").split())[:80] if "for_label" in f else None)
        _audit("ready_dashboard_edit", {"id": tid, "name": name, "audience": aud, "sort": sort, "on": f.get("active") == "1"})
        flash("Saved. Every business sees the change the next time it opens its dashboards." if t["published_n"]
              else "Saved. Nobody gets this dashboard until you publish it.", "success")
        return redirect(url_for("portal_admin.ready_dashboards"))

    @bp.route("/ready-dashboards/<int:tid>/edit")
    def ready_dashboards_edit(tid):
        """Edit boxes (or ?view=live: Preview what businesses have now)."""
        r = _owner()
        if r:
            return r
        import report_widgets as RW
        import report_plain as RP
        import report_builder as RB
        import report_dashboard_routes as DR
        from portal_admin_routes import _disk_warning_ctx
        t = get_template(tid)
        if not t:
            flash("That ready-made dashboard no longer exists.", "warning")
            return redirect(url_for("portal_admin.ready_dashboards"))
        live_view = request.args.get("view") == "live" and t["published_n"] > 0
        d = live_of(t) if live_view else draft_of(t)
        biz = _businesses(t)
        pick = request.args.get("business", type=int) or session.get("ready_preview_tid")
        chosen = next((b for b in biz if b["id"] == pick), biz[0] if biz else None)
        if chosen:
            session["ready_preview_tid"] = chosen["id"]
        picks = {k: [{"key": x[0], "label": x[1], "help": x[2]} for x in src]
                 for k, src in (("number", RW.NUMBERS), ("list", RW.LISTS), ("board", RW.BOARDS))}
        offered = {x["key"]: x for x in DR._offer(set(RB.SUBJECTS))}
        topics = [{"key": k, "label": l, "qs": [offered[q] for q in keys if q in offered]} for k, l, keys in RP.TOPICS]
        topics = [x for x in topics if x["qs"]]
        live_ids = [b["id"] for b in live_of(t)["boxes"]] + [versions_max_id(tid)]
        return render_template("portal/admin_ready_edit.html", t=t, d=d, live_view=live_view,
                               changes=[] if live_view else changes(t, d),
                               businesses=biz, chosen=chosen, picks=picks, topics=topics,
                               types=RW.TYPES, self_kinds=sorted(RW.SELF), sizes=RW.SIZE, mins=RW.MIN,
                               colors=COLORS, color_names=COLOR_NAMES, filter_names=FILTER_NAMES,
                               questions={k: v["q"] for k, v in offered.items()},
                               type_names=RW.TYPE_NAMES, max_id=max(live_ids + [b["id"] for b in d["boxes"]] + [0]),
                               max_boxes=MAX_BOXES, versions=versions(tid), audiences=dict(AUDIENCES),
                               **_disk_warning_ctx())

    @bp.route("/ready-dashboards/<int:tid>/draft", methods=["POST"])
    def ready_dashboards_draft(tid):
        r = _owner()
        if r:
            return jsonify({"error": "Please log in again."}), 401
        out = save_draft(tid, request.get_json(silent=True) or {}, _who())
        if out is None:
            return jsonify({"error": "That ready-made dashboard no longer exists."}), 404
        return jsonify({"ok": True, "changes": out[1]})

    @bp.route("/ready-dashboards/<int:tid>/preview", methods=["POST"])
    def ready_dashboards_preview(tid):
        """One box worked out with the chosen business's figures (nothing saved)."""
        r = _owner()
        if r:
            return "", 401
        import report_dashboard_routes as DR
        body = request.get_json(silent=True) or {}
        t = get_template(tid)
        box = clean_box(body.get("box"))
        biz = {b["id"]: b for b in (_businesses(t) if t else [])}
        try:
            bid = int(body.get("business") or 0)
        except (TypeError, ValueError):
            bid = 0
        if not t or not box or bid not in biz:
            return '<div class="ge-loading">Nothing to show.</div>'
        try:
            h = max(140, min(1200, int(body.get("h") or 240)))
        except (TypeError, ValueError):
            h = 240
        try:
            html, why = DR.admin_preview(bid, box, body.get("member") == "me",
                                         [f for f in body.get("filters") or [] if f in FILTER_NAMES], h)
        except Exception as e:
            print("⚠️ ready-made preview:", e)
            html, why = None, "This box could not be worked out for this business."
        return html if html else f'<div class="ge-loading">{why}</div>'

    @bp.route("/ready-dashboards/<int:tid>/discard", methods=["POST"])
    def ready_dashboards_discard(tid):
        r = _owner()
        if r:
            return r
        discard_draft(tid)
        _audit("ready_dashboard_discard", {"id": tid})
        flash("Draft discarded. The boxes are back to what businesses have now.", "success")
        return redirect(url_for("portal_admin.ready_dashboards_edit", tid=tid))

    @bp.route("/ready-dashboards/<int:tid>/publish", methods=["POST"])
    def ready_dashboards_publish(tid):
        r = _owner()
        if r:
            return r
        t = get_template(tid)
        ch = changes(t) if t else []
        n = publish(tid, _who())
        if n == "empty":
            flash("Add at least one box before you publish.", "warning")
            return redirect(url_for("portal_admin.ready_dashboards_edit", tid=tid))
        if not n:
            flash("There is nothing to publish.", "warning")
            return redirect(url_for("portal_admin.ready_dashboards_edit", tid=tid))
        _audit("ready_dashboard_publish", {"id": tid, "name": t["name"], "version": n, "changes": ch[:40]})
        flash(f"Published version {n} of “{t['name']}”. Every business sees it the next time it opens its dashboards."
              + ("" if t["active"] else " It is switched off, so nobody sees it until you switch it on."), "success")
        return redirect(url_for("portal_admin.ready_dashboards"))

    @bp.route("/ready-dashboards/<int:tid>/versions/<int:vid>/bring-back", methods=["POST"])
    def ready_dashboards_bring_back(tid, vid):
        r = _owner()
        if r:
            return r
        out = bring_back(tid, vid, _who())
        if out is None:
            flash("That version is no longer kept.", "warning")
        else:
            _audit("ready_dashboard_bring_back", {"id": tid, "version_row": vid})
            flash("That version is in the draft now. Businesses keep what they have until you press Publish.", "success")
        return redirect(url_for("portal_admin.ready_dashboards_edit", tid=tid))


# ── Phone matching indexes (Phase 2 review, 7 Dec 2026) ─────────────────────
# "Orders from chats" and "Enquiries that became orders" match an order to a WhatsApp chat by the last 9
# digits of the phone number. These indexes hold exactly that expression, so the match stays fast for
# businesses with many orders and messages. The SQL in report_subjects.py must use the same expression.
PHONE9 = "RIGHT(regexp_replace(customer_phone, '\\D', '', 'g'), 9)"
_PHONE_IDX = [("ix_wa_log_phone9", "wa_message_log", f"(tenant_id, ({PHONE9}))"),
              ("ix_orders_phone9", "orders", f"(tenant_id, ({PHONE9}))")]


def ensure_phone_indexes():
    """Built CONCURRENTLY: people keep sending messages and orders while it runs. A build cut short by the
    deploy's lock limit leaves an unusable index; it is dropped and built again on the next try."""
    conn = get_db_connection()
    conn.autocommit = True
    cur = conn.cursor()
    try:
        for name, table, cols in _PHONE_IDX:
            cur.execute("SELECT to_regclass(%s) IS NOT NULL", (table,))
            if not cur.fetchone()[0]:
                continue
            cur.execute("""SELECT i.indisvalid FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid
                            WHERE c.relname = %s""", (name,))
            r = cur.fetchone()
            if r and r[0]:
                continue
            if r:
                cur.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
            cur.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} {cols}")
        print("✅ report_ready: phone matching indexes ready")
    except Exception as e:
        print("⚠️ report_ready.ensure_phone_indexes:", e)     # "lock timeout" here makes run_migrations try again
    finally:
        cur.close()
        conn.close()
