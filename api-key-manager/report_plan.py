"""What a business's plan allows in Reports and Dashboards.

Custom Dashboards Phase 1 (6 Dec 2026, approved mock-up CXTSJaCPgSe5u88yihhRuv):
everything is decided by plan ticks and plan limits set in Admin › Plans, never
by plan names in code (the old fixed list of Starter plan names is gone).

  Plan ticks (plan_feature_grants):
    reports.custom             Custom Report Builder (build and save custom reports)
    dashboard.build            Build own dashboards (new, add / move / resize boxes)
    dashboard.share            Share dashboards with team members, roles or everyone
    dashboard.assign           Assign dashboards to staff (Settings › Dashboard › Ready-made)
  The three dashboard ticks moved from Reports to the Dashboard feature on 7 Dec 2026
  (were reports.dashboards_build / reports.dashboards_share; user OK, mock-up JEXZYxEerWHAiFojrk4s1M).
  Plan limits (plans columns, -1 = unlimited):
    dashboards_limit           own dashboards per business (ready-made ones never count)
    dashboard_widgets_limit    boxes on one dashboard
    custom_reports_limit       saved custom reports per business

Every plan sees the ready-made dashboards, their Time / Team member filters,
and click-through. (Print or save as PDF removed 7 Dec 2026: nobody needs it.)
"""
from flask import g, session

from db import get_db_connection

BUILD = "dashboard.build"
SHARE = "dashboard.share"
ASSIGN = "dashboard.assign"
_OLD_KEYS = {"reports.dashboards_build": BUILD, "reports.dashboards_share": SHARE}
CUSTOM = "reports.custom"

LIMIT_COLS = ("dashboards_limit", "dashboard_widgets_limit", "custom_reports_limit")
UNLIMITED = -1
OVERVIEW_FOLDER = "Sales overview"   # folder of the reports PhiXtra made before report_defs.ready_made


# ── Database (run_migrations.py) ────────────────────────────────────────────

# One-time seed, by level, so that nothing changes for any business on the day.
# These lists only describe the plans as they were on 6 Dec 2026; after the
# seed, Admin › Plans is the only thing that decides.
_SEED_SIMPLE = ("connect", "web_free", "starter", "startup_dual", "web_startup", "b2b_starter", "one_starter")
_SEED_GROWTH = ("growth", "business_dual", "web_business", "b2b", "one_growth")
_SEED_SCALE = ("pro", "enterprise_dual", "web_enterprise", "b2b_scale", "one_scale", "custom")
# Old plans and the new plan of their level (they follow its new ticks).
_SEED_FOLLOWS = {
    "one_starter": ("starter", "startup_dual", "web_startup", "b2b_starter"),
    "one_growth": ("growth", "business_dual", "web_business", "b2b"),
    "one_scale": ("pro", "enterprise_dual", "web_enterprise", "b2b_scale"),
}


def _col(cur, table, column):
    cur.execute("SELECT 1 FROM information_schema.columns WHERE table_name=%s AND column_name=%s", (table, column))
    return cur.fetchone() is not None


def _once(cur, marker):
    cur.execute("CREATE TABLE IF NOT EXISTS plan_seed_seen (slug TEXT PRIMARY KEY)")
    cur.execute("SELECT 1 FROM plan_seed_seen WHERE slug=%s", (marker,))
    if cur.fetchone():
        return False
    cur.execute("INSERT INTO plan_seed_seen (slug) VALUES (%s) ON CONFLICT DO NOTHING", (marker,))
    return True


def ensure_tables():
    try:   # the dashboards table must exist first, or ready_made is never added (fresh database)
        import report_dashboards as RD
        RD.ensure_tables()
    except Exception as e:
        print("⚠️ report_plan: dashboards table:", e)
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        for col in LIMIT_COLS:
            if not _col(cur, "plans", col):
                cur.execute(f"ALTER TABLE plans ADD COLUMN {col} INTEGER NOT NULL DEFAULT -1")
        if not _col(cur, "plans", "follows_plan_id"):
            cur.execute("ALTER TABLE plans ADD COLUMN follows_plan_id INTEGER REFERENCES plans(id) ON DELETE SET NULL")
        cur.execute("SELECT to_regclass('report_dashboards') IS NOT NULL")
        if cur.fetchone()[0] and not _col(cur, "report_dashboards", "ready_made"):
            cur.execute("ALTER TABLE report_dashboards ADD COLUMN ready_made BOOLEAN NOT NULL DEFAULT FALSE")
            # The Sales overview each business was given on its first visit.
            cur.execute("""UPDATE report_dashboards d SET ready_made = TRUE
                            WHERE d.name = 'Sales overview'
                              AND d.id = (SELECT MIN(x.id) FROM report_dashboards x WHERE x.tenant_id = d.tenant_id)""")
        cur.execute("SELECT to_regclass('report_defs') IS NOT NULL")
        if cur.fetchone()[0] and not _col(cur, "report_defs", "ready_made"):
            cur.execute("ALTER TABLE report_defs ADD COLUMN ready_made BOOLEAN NOT NULL DEFAULT FALSE")
            # Up to now only PhiXtra put reports in this folder (the boxes of the Sales overview).
            cur.execute("UPDATE report_defs SET ready_made = TRUE WHERE folder = %s", (OVERVIEW_FOLDER,))
        if _once(cur, "dashboards_phase1_20261206"):
            cur.execute("""UPDATE plans SET dashboards_limit = 0, dashboard_widgets_limit = 25, custom_reports_limit = 0
                            WHERE slug = ANY(%s)""", (list(_SEED_SIMPLE),))
            cur.execute("""UPDATE plans SET dashboards_limit = 10, dashboard_widgets_limit = 25, custom_reports_limit = 50
                            WHERE slug = ANY(%s)""", (list(_SEED_GROWTH),))
            cur.execute("""UPDATE plans SET dashboards_limit = -1, dashboard_widgets_limit = 25, custom_reports_limit = -1
                            WHERE slug = ANY(%s)""", (list(_SEED_SCALE),))
            # Who can build and share today = every plan outside the simple list.
            for key in (BUILD, SHARE):
                cur.execute("""INSERT INTO plan_feature_grants (plan_id, feature_key)
                               SELECT id, %s FROM plans WHERE slug <> ALL(%s)
                               ON CONFLICT DO NOTHING""", (key, list(_SEED_SIMPLE)))
            # The Custom Report Builder tick now really decides; simple plans had it
            # ticked but could never use it, so it comes off them.
            cur.execute("""DELETE FROM plan_feature_grants WHERE feature_key = %s
                            AND plan_id IN (SELECT id FROM plans WHERE slug = ANY(%s))""",
                        (CUSTOM, list(_SEED_SIMPLE)))
            for new_slug, olds in _SEED_FOLLOWS.items():
                cur.execute("""UPDATE plans SET follows_plan_id = (SELECT id FROM plans WHERE slug = %s)
                                WHERE slug = ANY(%s) AND follows_plan_id IS NULL""", (new_slug, list(olds)))
        if _once(cur, "dashboard_feature_20261207"):
            # Dashboard becomes its own feature (7 Dec 2026, user OK): Build and Share move from Reports;
            # plans and roles keep what they had under the old names.
            for old, new in _OLD_KEYS.items():
                cur.execute("""INSERT INTO plan_feature_grants (plan_id, feature_key)
                               SELECT plan_id, %s FROM plan_feature_grants WHERE feature_key = %s
                               ON CONFLICT DO NOTHING""", (new, old))
                cur.execute("DELETE FROM plan_feature_grants WHERE feature_key = %s", (old,))
            # Plan ticks as approved: Share dashboards = Scale only; Assign dashboards to staff = every plan.
            cur.execute("""DELETE FROM plan_feature_grants WHERE feature_key = %s
                            AND plan_id NOT IN (SELECT id FROM plans WHERE slug = ANY(%s))""", (SHARE, list(_SEED_SCALE)))
            cur.execute("""INSERT INTO plan_feature_grants (plan_id, feature_key) SELECT id, %s FROM plans
                           ON CONFLICT DO NOTHING""", (ASSIGN,))
            # Roles: whoever could build dashboards before (the Reports permission) still can.
            cur.execute("SELECT to_regclass('tenant_roles') IS NOT NULL")
            if cur.fetchone()[0]:
                cur.execute("""UPDATE tenant_roles
                                  SET permissions = permissions::jsonb || jsonb_build_object(%s::text, true, %s::text, true)
                                WHERE COALESCE(permissions::jsonb ->> 'reports.custom', 'false') = 'true'""", (BUILD, SHARE))
                cur.execute("UPDATE tenant_roles SET permissions = permissions::jsonb - %s::text[]", (list(_OLD_KEYS),))
            # Admin › Plans: the ticks were chosen above, so they are not NEW / hidden.
            cur.execute("SELECT to_regclass('plan_catalog_state') IS NOT NULL")
            if cur.fetchone()[0]:
                cur.execute("DELETE FROM plan_catalog_state WHERE feature_key = ANY(%s)", (list(_OLD_KEYS),))
                for k in (BUILD, SHARE, ASSIGN):
                    cur.execute("""INSERT INTO plan_catalog_state (feature_key, grp, page, status, decided_at, decided_by)
                                   VALUES (%s, 'Dashboard', 'Dashboard', 'active', NOW(), 'dashboard feature 7 Dec 2026')
                                   ON CONFLICT (feature_key) DO UPDATE SET status = 'active', decided_at = NOW()""", (k,))
        conn.commit()
        print("✅ report_plan: dashboard limits + ticks ready")
    except Exception as e:
        conn.rollback()
        print("⚠️ report_plan.ensure_tables:", e)
    finally:
        cur.close()
        conn.close()


# ── What this business may do (worked out once per request) ─────────────────

def _plan(tenant_id) -> dict:
    key = f"rp_plan_{int(tenant_id)}"
    if key not in g:
        out = {"keys": set(), "limits": {c: 0 for c in LIMIT_COLS}, "plan_id": None}
        try:
            conn = get_db_connection()
            try:
                cur = conn.cursor()
                cur.execute(f"""SELECT p.id, {', '.join('COALESCE(p.' + c + ', 0)' for c in LIMIT_COLS)}
                                 FROM tenants t JOIN plans p ON p.id = t.plan_id WHERE t.id = %s""", (int(tenant_id),))
                row = cur.fetchone()
                if row:
                    out["plan_id"] = row[0]
                    out["limits"] = dict(zip(LIMIT_COLS, row[1:]))
                    cur.execute("""SELECT feature_key FROM plan_feature_grants
                                    WHERE plan_id = %s AND feature_key = ANY(%s)""",
                                (row[0], [CUSTOM, BUILD, SHARE]))
                    out["keys"] = {r[0] for r in cur.fetchall()}
            finally:
                conn.close()
        except Exception as e:
            print("⚠️ report plan:", e)
        setattr(g, key, out)
    return getattr(g, key)


def custom_ok(tenant_id) -> bool:
    """Custom Report Builder ticked on this business's plan."""
    return CUSTOM in _plan(tenant_id)["keys"]


def build_ok(tenant_id) -> bool:
    """Build own dashboards ticked."""
    return BUILD in _plan(tenant_id)["keys"]


def share_ok(tenant_id) -> bool:
    """Share dashboards ticked."""
    return SHARE in _plan(tenant_id)["keys"]


def limit(tenant_id, col) -> int:
    """A plan limit; -1 = unlimited."""
    return int(_plan(tenant_id)["limits"].get(col, 0))


def under(tenant_id, col, used) -> bool:
    n = limit(tenant_id, col)
    return n == UNLIMITED or used < n


def own_dashboard_ids(tenant_id) -> list:
    """The business's own (not ready-made) dashboards, oldest first."""
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT id FROM report_dashboards WHERE tenant_id = %s AND NOT COALESCE(ready_made, FALSE)
                       ORDER BY id""", (int(tenant_id),))
        return [r[0] for r in cur.fetchall()]
    finally:
        conn.close()


def read_only_ids(tenant_id) -> set:
    """Own dashboards over the plan's limit (after moving down a plan): the
    newest ones become read-only; nothing is deleted."""
    n = limit(tenant_id, "dashboards_limit")
    if n == UNLIMITED:
        return set()
    ids = own_dashboard_ids(tenant_id)
    return set(ids[max(n, 0):])


def custom_report_count(tenant_id) -> int:
    """Saved custom reports: not the simple-page saves, not the reports PhiXtra made for
    dashboard boxes (report_defs.ready_made). The folder name plays no part."""
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT COUNT(*) FROM report_defs WHERE tenant_id = %s
                        AND COALESCE(config->>'kind', '') <> 'simple'
                        AND NOT COALESCE(ready_made, FALSE)""", (int(tenant_id),))
        return cur.fetchone()[0]
    finally:
        conn.close()


def is_owner() -> bool:
    return not session.get("team_member_id")


# ── The one-line notes a business sees (approved mock-up board 4) ───────────

def _plans_offered():
    """Plans a business can move to, cheapest first: [(name, plan_id, dashboards_limit)]."""
    if "rp_offered" not in g:
        rows = []
        try:
            conn = get_db_connection()
            try:
                cur = conn.cursor()
                legacy = "AND NOT COALESCE(is_legacy, FALSE)" if _col(cur, "plans", "is_legacy") else ""
                cur.execute(f"""SELECT name, id, COALESCE(dashboards_limit, 0) FROM plans
                                 WHERE is_active AND NOT COALESCE(is_custom, FALSE) {legacy}
                                   AND COALESCE(price_usd, 0) > 0
                                 ORDER BY COALESCE(price_usd, 0), sort_order""")
                rows = cur.fetchall()
                cur.execute("SELECT plan_id, feature_key FROM plan_feature_grants WHERE feature_key = ANY(%s)",
                            ([BUILD, SHARE],))
                grants = {}
                for pid, k in cur.fetchall():
                    grants.setdefault(pid, set()).add(k)
                rows = [(n, pid, lim, grants.get(pid, set())) for n, pid, lim in rows]
            finally:
                conn.close()
        except Exception as e:
            print("⚠️ report plan (offered):", e)
        g.rp_offered = rows
    return g.rp_offered


def _count_words(n) -> str:
    return "as many dashboards as you need" if n == UNLIMITED else f"up to {n} dashboard{'s' if n != 1 else ''}"


def notes(tenant_id, dash=None) -> dict:
    """{'build' | 'limit' | 'share' | 'read_only' | 'boxes': {'bold', 'text', 'plans'}} for this page.
    Owners get what the next plan gives and a See plans link; staff are told to ask the owner."""
    tid = int(tenant_id)
    owner = is_owner()
    ask = "Ask the account owner."
    out = {}
    offered = _plans_offered()
    if not build_ok(tid):
        nxt = next((p for p in offered if BUILD in p[3]), None)
        if owner and nxt:
            out["build"] = {"bold": "Build dashboards around your own sales.",
                            "text": f"{nxt[0]} lets you build {_count_words(nxt[2])}: quotes won by person, "
                                    f"deals gone quiet, enquiries by channel.", "plans": True}
        else:
            out["build"] = {"bold": "", "text": "Building your own dashboards is not on your plan. " +
                            ("" if owner else ask), "plans": owner}
    else:
        n, used = limit(tid, "dashboards_limit"), len(own_dashboard_ids(tid))
        if n != UNLIMITED and used >= n:
            plan_name = next((p[0] for p in offered if p[1] == _plan(tid)["plan_id"]), "your plan")
            more = next((p for p in offered if BUILD in p[3] and (p[2] == UNLIMITED or p[2] > n)), None)
            more_txt = (f" {more[0]} has no limit," if more and more[2] == UNLIMITED else
                        f" {more[0]} has {more[2]}," if more else "")
            out["limit"] = {"bold": "", "plans": owner and bool(more),
                            "text": f"You have {used} of {n} dashboards on {plan_name}.{more_txt} "
                                    f"{'or delete' if more else 'Delete'} one you no longer use." +
                                    ("" if owner else " " + ask)}
        if dash is not None and dash.get("id") in read_only_ids(tid):
            out["read_only"] = {"bold": "", "plans": owner,
                                "text": f"This dashboard is read-only: your plan includes {n} dashboard"
                                        f"{'s' if n != 1 else ''} and you have {used}." + ("" if owner else " " + ask)}
        w = limit(tid, "dashboard_widgets_limit")
        if dash is not None and w != UNLIMITED and len(dash.get("boxes") or []) >= w:
            out["boxes"] = {"bold": "", "plans": False,
                            "text": f"{w} boxes is the most for one dashboard. Start another dashboard for more."}
    if build_ok(tid) and not share_ok(tid):
        nxt = next((p for p in offered if SHARE in p[3]), None)
        if owner and nxt:
            out["share"] = {"bold": "Get your whole team working from the same numbers.",
                            "text": f"{nxt[0]} lets you share dashboards with team members and roles.", "plans": True}
    return out


def report_limit_note(tenant_id):
    """Text when a business has saved as many custom reports as its plan allows, else None."""
    n = limit(tenant_id, "custom_reports_limit")
    if n == UNLIMITED:
        return None
    used = custom_report_count(tenant_id)
    if used < n:
        return None
    return (f"Your plan includes {n} custom report{'s' if n != 1 else ''} and you have {used}. "
            "Delete one you no longer use" + (", or see Billing › Plans." if is_owner() else ". Or ask the account owner."))


def custom_ok_for_menu() -> bool:
    """For the side menu on every page: Custom Report Builder on this business's plan?"""
    cid = session.get("customer_id")
    if not session.get("portal_logged_in") or not cid:
        return False
    if "rp_menu_tid" not in g:
        try:
            conn = get_db_connection()
            try:
                cur = conn.cursor()
                cur.execute("SELECT tenant_id FROM customers WHERE id = %s", (int(cid),))
                row = cur.fetchone()
                g.rp_menu_tid = row[0] if row else None
            finally:
                conn.close()
        except Exception as e:
            print("⚠️ report plan (menu):", e)
            g.rp_menu_tid = None
    return bool(g.rp_menu_tid) and custom_ok(g.rp_menu_tid)
