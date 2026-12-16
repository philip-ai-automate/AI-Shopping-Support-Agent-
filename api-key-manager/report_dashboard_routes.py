"""
report_dashboard_routes.py — Dashboards + drill-down (R3 19 Nov 2026; sharing R4).
Routes sit on reports_bp (report_builder_routes imports this module at its end).

Since 7 Dec 2026 (user OK, mock-up JEXZYxEerWHAiFojrk4s1M) Dashboard is its own feature, under
Settings › Dashboard › Ready-made and › Custom, not in the Reports menu. Permissions:
  dashboard.page    see the Dashboard (and open any dashboard shared with you)
  dashboard.build   build own dashboards (plan tick too: report_plan.build_ok)
  dashboard.share   share dashboards (plan tick too: report_plan.share_ok)
  dashboard.assign  choose each team member's dashboard (the owner always can)

  GET  /settings/dashboard/ready                   Settings › Dashboard › Ready-made (+ the team's dashboards)
  POST /settings/dashboard/ready/assign            choose a team member's dashboard (saved as it changes)
  GET  /settings/dashboard/custom                  Settings › Dashboard › Custom
  GET  /reports/dashboards                         old link: Settings › Dashboard › Ready-made
  GET  /reports/dashboards/<id>                    a dashboard; filters in the query string
  GET  /reports/dashboards/<id>/box/<box_id>       one box's contents (loaded by the page, in parallel)
  GET  /reports/dashboards/<id>/edit               edit mode (owner, or "others can edit")
  POST /reports/dashboards/new                     new dashboard
  POST /reports/dashboards/<id>/layout             save edit mode (order, sizes, filters, name)
  POST /reports/dashboards/<id>/add                add a saved report, a ready-made question or a text note
  POST /reports/dashboards/<id>/add-new            save a report built in the wizard and add it (20 Nov fix round)
  POST /reports/dashboards/<id>/fill               fill an empty dashboard with the ready-made Sales overview
  POST /reports/dashboards/<id>/home               "Use this one" / "Use as my dashboard"
  POST /reports/dashboards/<id>/copy               a dashboard of your own with the same boxes
                                                   (+ New dashboard › Start from a ready-made)
  POST /reports/dashboards/<id>/share              who can open it / what numbers they see / others can edit
  POST /reports/dashboards/<id>/delete             delete a dashboard (owner only; reports stay)
  POST /reports/builder/<rid>/add-to-dashboard     from the report builder
  GET  /reports/drill                              the records behind a number (drawer)

A dashboard shared with someone shows them its boxes even when the report
behind a box is not shared with them; they just don't get the "Open" link.
"""
import json
import re
from urllib.parse import urlencode

import psycopg2.extras
from flask import flash, jsonify, redirect, render_template, request, url_for

import report_access as RA
import report_home_widgets as RH
import report_plan as PLAN
import report_ready as RR
import report_widgets as RW
import report_builder as RB
import report_dashboards as RD
import report_plain as RP
import report_subjects as RS
from db import get_db_connection
from feature_access import team_feature
from portal_routes import _current_actor, _team_member_has_permission
from report_builder_routes import (
    NotAllowed, _allowed, _args_from_saved, _box_cfg, _chart_and_totals, _dash_filter_qs, _dash_filters, _query, _resolve, _results,
    _custom_only, _saved, _setup, _share_choices, _unscoped, reports_bp,
)


def _dash(ctx, dash_id, need="view"):
    d = RD.get_dashboard(ctx["tenant_id"], dash_id)
    v = ctx["viewer"]
    ok = {"view": RA.can_view, "edit": RA.can_edit, "manage": RA.can_manage}[need]
    return d if d and ok(d, v) else None


def _visible_dashboards(ctx):
    v = ctx["viewer"]
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT * FROM report_dashboards WHERE tenant_id=%s ORDER BY position, id", (ctx["tenant_id"],))
        return [d for d in cur.fetchall() if RA.can_view(d, v)]
    finally:
        conn.close()


def _plan_stop(ctx, d=None, json_ok=False, adding=False, new=False, back=None):
    """Custom Dashboards Phase 1 (6 Dec 2026): plan ticks and limits from Admin › Plans.
    None when allowed; else a redirect with the one-line note (or 403 for the page's own calls)."""
    tid = ctx["tenant_id"]
    msg = None
    if not PLAN.build_ok(tid):
        n = PLAN.notes(tid).get("build") or {}
        msg = (n.get("bold", "") + " " + n.get("text", "")).strip()
    elif new and not PLAN.under(tid, "dashboards_limit", len(PLAN.own_dashboard_ids(tid))):
        msg = PLAN.notes(tid)["limit"]["text"]
    elif d is not None and d.get("id") in PLAN.read_only_ids(tid):
        msg = PLAN.notes(tid, d)["read_only"]["text"]
    elif adding and d is not None and not PLAN.under(tid, "dashboard_widgets_limit", len(d.get("boxes") or [])):
        msg = PLAN.notes(tid, d)["boxes"]["text"]
    if not msg:
        return None
    if json_ok:
        return ("", 403)
    flash(msg, "info")
    if back:
        return redirect(back)
    return redirect(url_for("reports.dashboard", dash_id=d["id"]) if d is not None and d.get("id")
                    else url_for("reports.dash_settings_custom"))


# ── Ready-made dashboards + each person's home (Custom Dashboards Phase 2, 6 Dec 2026) ─────────────

def _hidden_picks(ctx) -> set:
    """Lists some people may not see, whatever dashboard they are on: Recent activity covers the whole
    business (staff who see only their own contacts don't get it); Demos this week needs the Demos plan
    tick and a Demos permission, like the Demos page."""
    hide = set()
    if not ctx["viewer"]["see_all"]:
        hide.add("recent_activity")
    try:
        from portal_routes import _get_tenant_plan, _plan_grants_feature
        plan_ok = _plan_grants_feature(_get_tenant_plan(ctx["tenant_id"]), "crm.demos_view")
    except Exception as e:
        print("⚠️ dashboard demos check:", e)
        plan_ok = False
    if not plan_ok or not (_team_member_has_permission("crm.demos_view") or _team_member_has_permission("crm.demos_all")):
        hide.add("demos_week")
    return hide


def _custom():
    """May this person build dashboards? Role tick "Build own dashboards" (Dashboard feature, 7 Dec 2026;
    was the Reports permission). The plan tick is checked separately (PLAN.build_ok)."""
    return _team_member_has_permission("dashboard.build")


def _share_role():
    """Role tick "Share dashboards" (the plan tick: PLAN.share_ok)."""
    return _team_member_has_permission("dashboard.share")


def _can_assign():
    """The owner always; staff whose role has "Assign dashboards to staff"."""
    return _team_member_has_permission("dashboard.assign")


def _sync_ready(ctx, customer):
    """Every ready-made dashboard that suits the business, built or brought up to date (report_ready.py).
    Built from the business's subjects, whoever happens to be looking."""
    tid = ctx["tenant_id"]
    try:
        whole = _allowed(tid, whole=True)
        is_b2b, is_b2c = _plan_kinds(whole)
        offered = {r["key"] for r in RS.ready_for(whole, is_b2b, is_b2c)}

        def save(name, key):
            r = RS.READY_BY_KEY.get(key)
            if not r or key not in offered:
                return None
            return _save_report(ctx, customer, whole, name or r["label"], _md(r["cfg"]), OVERVIEW_FOLDER, by_phixtra=True)

        RR.sync(tid, _current_actor(customer), is_b2b, is_b2c, save)
    except Exception as e:
        print("⚠️ ready-made dashboards sync:", e)


def _groups(ctx, custom=True):
    """Ready-made, your own, shared with you. Anyone who can see a custom dashboard may use it as
    their dashboard (7 Dec 2026), so custom no longer hides the other two."""
    v = ctx["viewer"]
    ds = _visible_dashboards(ctx)
    ready = [d for d in ds if d.get("ready_key")]
    rest = [d for d in ds if not d.get("ready_key")]
    return {"ready": ready, "own": [d for d in rest if RA.is_mine(d, v)],
            "shared": [d for d in rest if not RA.is_mine(d, v)]}


def _home_id(ctx, groups, custom):
    """The person's dashboard: their own choice or IT's, else the default for their role (D, 7 Dec 2026)."""
    v = ctx["viewer"]
    hid = RR.home_choice(ctx["tenant_id"], v["key"])
    allowed = {d["id"] for d in groups["ready"] + groups["own"] + groups["shared"]}
    if hid in allowed:
        return hid
    by = {d["ready_key"]: d["id"] for d in groups["ready"]}
    key = RR.default_key(v["is_owner_login"], v["see_all"], _team_member_has_permission("crm.pipeline_board_view"),
                         _team_member_has_permission("inbox.page"))
    for k in (key, "sales_overview", "sales_overview_shop"):
        if by.get(k):
            return by[k]
    return groups["ready"][0]["id"] if groups["ready"] else None


def page_data(customer, args, home=False):
    """Everything a dashboard page needs (the home Dashboard).
    None when the person can't see any dashboard."""
    customer, ctx, b2b, _scope, err = _setup(need="dashboard.page")
    if err:
        return None
    custom = _custom()
    _sync_ready(ctx, customer)
    groups = _groups(ctx)
    home_id = _home_id(ctx, groups, custom)
    # One dashboard on the home page, no drop-down (7 Dec 2026): it is changed in Settings › Dashboard.
    d = _dash(ctx, home_id) if home_id else None
    if not d:
        return None
    data = _view(ctx, customer, b2b, d, args, custom, groups, home_id)
    row = RR.home_row(ctx["tenant_id"], ctx["viewer"]["key"])
    if row and row.get("note_pending") and row.get("dash_id") == d["id"]:
        data["home_note"] = {"by": row.get("set_by_label") or "Your administrator", "name": d["name"]}
        RR.note_seen(ctx["tenant_id"], ctx["viewer"]["key"])
    return data


def _view(ctx, customer, b2b, d, args, custom, groups, home_id):
    flt = _dash_filters(args)
    filter_qs = urlencode(_dash_filter_qs(flt))
    hide = _hidden_picks(ctx)
    boxes = [b for b in RW.place_all(d["boxes"]) if RW.box_ok(b, b2b)
             and not (b["kind_v"] == "list" and (b.get("wcfg") or {}).get("pick") in hide)]
    for b in boxes:
        if b["kind_v"] == "heading":
            b["head"], b["more"] = RW.heading_parts(b.get("note"))
        b["title_v"] = RW.title_of(b, b.get("report_name") or RW.TYPE_NAMES.get(b["kind_v"], ""))
    v = ctx["viewer"]
    tid = ctx["tenant_id"]
    ready = bool(d.get("ready_key"))
    build = PLAN.build_ok(tid)                       # plan tick "Build own dashboards" (6 Dec 2026)
    read_only = d["id"] in PLAN.read_only_ids(tid)
    notes = PLAN.notes(tid, d)
    people, role_list = _share_choices(ctx)
    card = _ready_info().get(d.get("ready_key")) or {} if ready else {}
    return dict(customer=customer, dash=d, boxes=boxes, groups=groups, home_id=home_id, is_home=d["id"] == home_id,
                ready=ready, dashboards=groups["ready"] + groups["own"] + groups["shared"], flt=flt, filter_qs=filter_qs,
                dp_presets=RB.picker_presets(), people=ctx["people"], RB=RB, RA=RA, sizes=dict(RD.SIZES),
                can_edit=custom and build and not ready and not read_only and RA.can_edit(d, v),
                can_manage=custom and not ready and RA.can_manage(d, v),
                can_share=_share_role() and not ready and PLAN.share_ok(tid) and RA.can_manage(d, v),
                viewer=v, can_fill=custom and not ready and RA.can_edit(d, v) and not read_only, custom_ok=build and custom,
                custom=custom, desc=card.get("description") or "",
                back=url_for("reports.dash_settings_ready" if ready else "reports.dash_settings_custom"),
                back_label="Ready-made" if ready else "Custom",
                plan_notes=notes if custom else {k: n for k, n in notes.items() if k == "read_only"},
                plans_url=url_for("portal.billing_plans"), share_people=people, share_roles=role_list)


@reports_bp.route("/reports/dashboards")
@team_feature("dashboard.page")
def dashboards():
    """Old link (the Reports menu before 7 Dec 2026): dashboards live in Settings › Dashboard now."""
    return redirect(url_for("reports.dash_settings_ready"))


@reports_bp.route("/reports/dashboards/<int:dash_id>")
@team_feature("dashboard.page")
def dashboard(dash_id: int):
    """One dashboard: Preview / Open from Settings › Dashboard."""
    customer, ctx, b2b, _scope, err = _setup(need="dashboard.page")
    if err:
        return err
    _sync_ready(ctx, customer)
    d = _dash(ctx, dash_id)
    if not d:
        flash("That dashboard was not found, or it has not been shared with you.", "warning")
        return redirect(url_for("reports.dash_settings_ready"))
    groups = _groups(ctx)
    data = _view(ctx, customer, b2b, d, request.args, _custom(), groups, _home_id(ctx, groups, _custom()))
    return render_template("portal/report_dashboard.html", **data)


@reports_bp.route("/reports/dashboards/<int:dash_id>/home", methods=["POST"])
@team_feature("dashboard.page")
def dashboard_set_home(dash_id: int):
    """"Use this one" / "Use as my dashboard": the Dashboard menu opens this one for this person.
    A ready-made one, or any custom dashboard the person can see (7 Dec 2026)."""
    customer, ctx, b2b, _scope, err = _setup(need="dashboard.page")
    if err:
        return err
    d = _dash(ctx, dash_id)
    back = request.form.get("back") or ""
    if not d:
        flash("That dashboard was not found.", "warning")
        return redirect(url_for("reports.dash_settings_ready"))
    RR.set_home(ctx["tenant_id"], ctx["viewer"]["key"], dash_id)
    flash(f"{d['name']} is now your dashboard. It opens first when you log in.", "success")
    if back == "custom":
        return redirect(url_for("reports.dash_settings_custom"))
    if back == "view":
        return redirect(url_for("reports.dashboard", dash_id=dash_id))
    return redirect(url_for("reports.dash_settings_ready"))


def _copy_into(ctx, customer, d, name):
    """A dashboard of the person's own with the same boxes as d (+ New dashboard › Start from a ready-made).
    Its new id, or None."""
    did = RD.create_dashboard(ctx["tenant_id"], name, _current_actor(customer))
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("UPDATE report_dashboards SET filters=%s WHERE id=%s AND tenant_id=%s",
                    (json.dumps(d.get("filters") or []), did, ctx["tenant_id"]))
        actor = _current_actor(customer)
        for b in d["boxes"]:
            rid = b.get("report_id")
            if rid:                      # its own copy of each report (made-by-PhiXtra ones stay outside the reports limit)
                if not RA.can_view(_saved(ctx["tenant_id"], rid), ctx["viewer"]):
                    continue             # a report not shared with this person is not copied
                cur.execute("""INSERT INTO report_defs (tenant_id, name, subject, config, folder, created_by_key, created_by, ready_made)
                               SELECT tenant_id, name, subject, config, folder, %s, %s, COALESCE(ready_made, FALSE)
                                 FROM report_defs WHERE id=%s AND tenant_id=%s RETURNING id""",
                            (actor["key"], actor["label"], rid, ctx["tenant_id"]))
                r = cur.fetchone()
                rid = r["id"] if r else None
                if not rid:
                    continue
            wcfg = dict(b.get("wcfg") or {})
            cur.execute("""INSERT INTO report_dashboard_boxes (dashboard_id, report_id, note, size, position, kind, wcfg,
                                                               use_filters, gx, gy, gw, gh, color)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                        (did, rid, b.get("note"), b.get("size") or "m", b.get("position") or 0, b.get("kind"), json.dumps(wcfg),
                         b.get("use_filters", True), b.get("gx"), b.get("gy"), b.get("gw"), b.get("gh"), b.get("color")))
        conn.commit()
    except Exception as e:
        conn.rollback()
        print("⚠️ dashboard copy:", e)
        RD.delete_dashboard(ctx["tenant_id"], did)
        return None
    finally:
        conn.close()
    return did


@reports_bp.route("/reports/dashboards/<int:dash_id>/copy", methods=["POST"])
@team_feature("dashboard.build")
def dashboard_copy(dash_id: int):
    """A dashboard of your own with the same boxes, to change as you like."""
    customer, ctx, b2b, _scope, err = _setup(need="dashboard.build")
    if err:
        return err
    d = _dash(ctx, dash_id)
    if not d:
        flash("That dashboard was not found.", "warning")
        return redirect(url_for("reports.dash_settings_custom"))
    stop = _plan_stop(ctx, new=True, back=url_for("reports.dash_settings_custom"))
    if stop:
        return stop
    name = " ".join((request.form.get("name") or "").split())[:80] or (d["name"] + " (my copy)")[:80]
    did = _copy_into(ctx, customer, d, name)
    if not did:
        flash("Could not make a copy. Please try again.", "warning")
        return redirect(url_for("reports.dash_settings_custom"))
    return redirect(url_for("reports.dashboard_edit", dash_id=did))


@reports_bp.route("/reports/dashboards/<int:dash_id>/box/<int:box_id>")
@team_feature("reports.custom", "dashboard.page")
def dashboard_box(dash_id: int, box_id: int):
    """One widget's contents (loaded by the page, in parallel): a report, a number, an action list or a leaderboard."""
    customer, ctx, b2b, quote_scope, err = _setup(home=True)
    if err:
        return "", 403
    custom = _custom()
    args = request.args.copy()
    args["did"], args["bid"] = str(dash_id), str(box_id)
    try:
        cfg, rctx, rscope, source = _resolve(args, ctx, b2b, quote_scope, allow_none=True)
    except NotAllowed:
        return "", 404
    box = source["box"]
    d = source["dash"]
    if request.args.get("pv") == "1":                # Settings preview: the choices on screen, not saved yet
        d = _dash(ctx, dash_id, "edit")
        if not custom or not d or _plan_stop(ctx, d, json_ok=True):
            return "", 403
        box = _preview_box(ctx, customer, b2b, box, request.args)
        if box is None:
            return render_template("portal/_report_widget.html", kind="error", box={})
        active = set(d["filters"] or [])
        flt0 = _dash_filters({})      # the form's own "period" / "member" fields are the widget's, not dashboard filters
        if RW.kind_of(box) == "report":
            cfg = _box_cfg(box, b2b, flt0, active)
        elif RW.kind_of(box) in RW.SELF:
            cfg = RW.self_cfg(box, b2b, flt0, active, ctx["viewer"]["key"])
        else:
            cfg = RW.cfg_for(box, b2b, flt0, active, ctx["viewer"]["key"])
            if cfg is None:
                return render_template("portal/_report_widget.html", kind="error", box=box)
        rctx, rscope = ctx, quote_scope
    return _widget_html(ctx, b2b, box, d, dash_id, box_id, cfg, rctx, rscope, custom, request.args)


def _widget_html(ctx, b2b, box, d, dash_id, box_id, cfg, rctx, rscope, custom, args):
    """One widget's HTML once its settings are worked out. Also used by Admin › Ready-made dashboards to
    preview a box with one business's figures (custom=False: no links into the report builder)."""
    kind = RW.kind_of(box)
    flt = _dash_filter_qs(_dash_filters(args))
    drill_base = url_for("reports.drill") + "?" + urlencode(dict(flt, did=dash_id, bid=box_id))
    color = box.get("color") or ""
    me = ctx["viewer"]["key"]
    w = dict(box=box, title=RW.title_of(box, RW.TYPE_NAMES.get(kind, "")), color=color, drill_base=drill_base)
    if kind in RW.SELF:
        flt_d, active = _dash_filters(args), set((d or {}).get("filters") or [])
        conn, cur = RH.cursor()
        try:
            if kind == "needs":
                w["rows"] = RH.needs(cur, rctx, b2b, box, flt_d, active, me, rscope, ctx["tenant_id"])
            elif kind == "channels":
                w["ch"] = RH.channels(cur, rctx, b2b, box, flt_d, active, me, rscope)
                w["sub"] = _period_label(b2b, box, flt_d, active)
            elif kind == "aishare":
                w["ai"] = RH.aishare(cur, rctx, b2b, box, flt_d, active, me, rscope)
                w["sub"] = _period_label(b2b, box, flt_d, active)
            elif kind == "team":
                w["team"] = RH.team(cur, rctx, b2b, box, flt_d, active, rscope)
                w["sub"] = _period_label(b2b, box, flt_d, active)
            elif kind == "chstatus":
                w["chs"] = RH.channel_status(cur, rctx, b2b, ctx["tenant_id"], rscope)
        except Exception as e:
            conn.rollback()
            print(f"⚠️ widget {kind}:", e)
            return render_template("portal/_report_widget.html", kind="error", box=box)
        finally:
            conn.close()
        return render_template("portal/_report_widget.html", kind=kind, **w)
    subj = RB.SUBJECTS[cfg["subject"]]
    try:
        h = max(140, min(1200, int(args.get("h") or 240)))
    except ValueError:
        h = 240
    if kind == "number":
        sp = RW.spec(box)
        conn = get_db_connection()
        try:
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            if sp[0] in RW.COMBO:                    # worked out from two reports (Phase 2)
                value, sub2 = RH.combo_number(cur, rctx, b2b, box, cfg, _dash_filters(args),
                                              set((d or {}).get("filters") or []), me, rscope)
                warn = None
            else:
                n, val = RB.run_total(cur, rctx, cfg, rscope)
                m = RB.measure_of(cfg)
                value = RB.fmt(val or 0, m[3], rctx) if m[2] else f"{(n or 0):,}"
                if cfg.get("m") == "avg_first":          # minutes, as on the mock-up: "41 min", "1 h 40 min"
                    value = RH.minutes(val) if n else "—"
                warn = RW.WARN.get(sp[0]) if (n or 0) > 0 and not color else None
                sub2 = None
        except Exception as e:
            conn.rollback()
            print("⚠️ widget number:", e)
            return render_template("portal/_report_widget.html", kind="error", box=box)
        finally:
            conn.close()
        sub = RW.SUBS.get(sp[0]) or ("Right now" if sp[4] else cfg["period_label"])
        return render_template("portal/_report_widget.html", kind="number", value=value, warn=warn,
                               sub=sub + (" · " + sub2 if sub2 else ""), **w)
    if kind == "board":
        conn = get_db_connection()
        try:
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            summ = RB.run_summary(cur, rctx, cfg, rscope)
        except Exception as e:
            conn.rollback()
            print("⚠️ widget leaderboard:", e)
            return render_template("portal/_report_widget.html", kind="error", box=box)
        finally:
            conn.close()
        use_m = bool(RB.measure_of(cfg)[2])
        rows = []
        for r in summ["rows"]:
            num = r.get("mv") if use_m else r.get("n")
            rows.append({"label": r["labels"][0], "v": r["cells"][1] if use_m and len(r["cells"]) > 1 else r["cells"][0],
                         "num": float(num or 0), "rk": r["rk"]})
        rows.sort(key=lambda x: -x["num"])
        rows = rows[:RW.rows_for(box)]
        top = max([x["num"] for x in rows] or [0]) or 1
        for i, x in enumerate(rows, 1):
            x["rank"], x["pct"] = i, round(x["num"] * 100 / top)
        return render_template("portal/_report_widget.html", kind="board", rows=rows, sub=cfg["period_label"], **w)
    if kind == "list":
        sp = RW.spec(box)
        n_rows = RW.rows_for(box)
        conn = get_db_connection()
        try:
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            if sp[4].startswith("x_"):               # lists PhiXtra works out itself (Phase 2)
                if sp[0] in _hidden_picks(ctx):
                    return "", 404
                # Demos: your own unless you may see everyone's (same rule as the Demos page)
                only = (me if (box.get("wcfg") or {}).get("member") == "me"
                        or not _team_member_has_permission("crm.demos_all") else None)
                if sp[4] == "x_handovers":
                    rows, total = RH.handovers(cur, ctx["tenant_id"], n_rows)
                elif sp[4] == "x_emails":
                    rows, total = RH.emails_to_approve(cur, ctx["tenant_id"], n_rows)
                elif sp[4] == "x_demos":
                    rows, total = RH.demos_week(cur, ctx["tenant_id"], n_rows, only)
                else:
                    rows, total = RH.recent_activity(ctx["tenant_id"], n_rows)
                return render_template("portal/_report_widget.html", kind="list", rows=rows, total=total, **w)
            rows, total = RB.run_detailed(cur, rctx, dict(cfg, page=1), quote_scope=rscope)
            rows = rows[:n_rows]
            links = {}
            if sp[4] == "followup" and rows:
                cur.execute("SELECT id, lead_id FROM lead_followups WHERE id = ANY(%s)", ([r["id"] for r in rows],))
                links = {x["id"]: url_for("portal.opportunity_detail", lead_id=x["lead_id"]) for x in cur.fetchall()}
        except Exception as e:
            conn.rollback()
            print("⚠️ widget action list:", e)
            return render_template("portal/_report_widget.html", kind="error", box=box)
        finally:
            conn.close()
        for r in rows:
            if sp[4] == "deal":
                r["url"] = url_for("portal.opportunity_detail", lead_id=r["id"])
            elif sp[4] == "quote":
                r["url"] = url_for("portal.quotes_request_detail", request_id=r["id"])
            elif sp[4] == "inbox":
                r["url"] = url_for("portal.my_inbox", show="waiting")
            else:
                r["url"] = links.get(r["id"]) or url_for("portal.follow_ups_page")
        return render_template("portal/_report_widget.html", kind="list", rows=rows, total=total,
                               cols=[subj["columns"][k]["label"] for k in cfg["col"]], **w)
    # a report (chart or table)
    data = _results(rctx, cfg, rscope)
    headline, chart = ("", {"kind": "table"}) if data.get("error") else _chart_and_totals(rctx, cfg, rscope, data)
    box = dict(box, report_name=RW.title_of(box, box.get("report_name") or ""))
    report = _saved(ctx["tenant_id"], box["report_id"]) if box.get("report_id") else None
    if not RA.can_view(report, ctx["viewer"]) or not custom:
        open_url = ""
    elif not PLAN.custom_ok(ctx["tenant_id"]):
        open_url = url_for("reports.view", id=box["report_id"], **{k: v for k, v in flt.items() if k in ("period", "date_from", "date_to", "member")})
    else:
        open_url = url_for("reports.builder") + "?" + _query(cfg, id=box["report_id"])
    return render_template("portal/_report_box.html", box=box, cfg=cfg, d=data, chart=chart, headline=headline,
                           subj=subj, RB=RB, cid=("pv" if args.get("pv") == "1" else "box") + str(box_id), chart_h=h,
                           compare_label=(RB.compare_range(cfg) or (None, None, ""))[2],
                           drill_base=drill_base, open_url=open_url, color=color)


def _period_label(b2b, box, flt, active):
    """The Time a box follows, in words."""
    cfg = RW.apply_filters(RB.read_config(RW._md({"subject": "leads", "period": "this_month"}), b2b), box, flt, active)
    return cfg.get("period_label") or ""


def _self_ok(kind, b2b) -> bool:
    """Can this business use a Phase 2 box? (Each needs the report subject its numbers come from.)"""
    need = {"needs": ("conversations", "followups", "deals"), "channels": ("leads",), "chstatus": ("conversations",),
            "team": ("deals",), "aishare": ("conversations",)}.get(kind, ())
    return any(RB.subject_ok(x, b2b) for x in need)


def _settings_wcfg(f, kind, old=None):
    """The widget's own settings from the Settings form (or the preview's query string)."""
    w = dict(old or {})
    w["title"] = " ".join((f.get("title") or "").split())[:80]
    if f.get("time") in ("dash", "own"):
        w["time"] = f.get("time")
        if w["time"] == "own":
            p = f.get("period") or ""
            w["period"] = p if RB.period_ok(p) else "this_month"
            w["date_from"], w["date_to"] = (f.get("date_from") or "")[:10], (f.get("date_to") or "")[:10]
    if f.get("member") in ("dash", "own"):
        w["member"] = f.get("member")
        w["member_key"] = (f.get("member_key") or "")[:64] if w["member"] == "own" else ""
    if kind in RW.ROW_CHOICES:
        try:
            n = int(f.get("rows") or 0)
        except ValueError:
            n = 0
        if n in RW.ROW_CHOICES[kind]:
            w["rows"] = n
    return w


def _preview_box(ctx, customer, b2b, box, f):
    """A copy of the widget with the Settings choices on screen applied (nothing saved)."""
    kind = RW.kind_of(box)
    b = dict(box)
    if kind in ("number", "list", "board") and f.get("pick"):
        if f.get("pick") not in {a for a, _l, _h in RW.choices(kind, b2b)}:
            return None
        b["wcfg"] = dict(b.get("wcfg") or {}, pick=f.get("pick"))
    if kind == "report":
        rid = f.get("report_id", type=int)
        ready = f.get("ready") or ""
        if ready and ready in {x["key"] for x in _offer(b2b)}:
            r = RS.READY_BY_KEY[ready]
            b.update(config=r["cfg"], subject=r["cfg"]["subject"], report_name=RP.QUESTIONS.get(ready, r["label"]))
        elif rid:
            row = _saved(ctx["tenant_id"], rid)
            if not row or not RA.can_view(row, ctx["viewer"]):
                return None
            b.update(config=row["config"], subject=row["subject"], report_name=row["name"], report_id=rid)
    b["wcfg"] = _settings_wcfg(f, kind, b.get("wcfg"))
    b["use_filters"] = True
    return b


@reports_bp.route("/reports/dashboards/<int:dash_id>/edit")
@team_feature("dashboard.build")
def dashboard_edit(dash_id: int):
    """Edit a dashboard: widgets on a grid — drag, resize, + in an empty space (approved mock-up screen 7)."""
    customer, ctx, b2b, _scope, err = _setup(need="dashboard.build")
    if err:
        return err
    d = _dash(ctx, dash_id, "edit")
    if not d:
        flash("You can't change that dashboard.", "warning")
        return redirect(url_for("reports.dash_settings_custom"))
    stop = _plan_stop(ctx, d)
    if stop:
        return stop
    v = ctx["viewer"]
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT * FROM report_defs WHERE tenant_id=%s ORDER BY COALESCE(last_opened_at, updated_at) DESC",
                    (ctx["tenant_id"],))
        reports = [r for r in cur.fetchall() if r["subject"] in RB.SUBJECTS and r.get("folder") != OVERVIEW_FOLDER and
                   RB.subject_ok(r["subject"], b2b) and RA.can_view(r, v)]
    finally:
        conn.close()
    mine = []
    for r in reports:
        try:
            what = RP.plain_sentence(RB.read_config(_args_from_saved(r), b2b), ctx["tenant_id"])
        except Exception:
            what = RB.SUBJECTS[r["subject"]]["label"]
        mine.append({"id": r["id"], "name": r["name"], "what": what,
                     "who": "Saved by you" if RA.is_mine(r, v) else "Saved by " + (r.get("created_by") or "a team member")})
    offered = {x["key"]: x for x in _offer(b2b)}
    topics = []
    for key, label, keys in RP.TOPICS:
        qs = [offered[k] for k in keys if k in offered]
        if qs:
            topics.append({"key": key, "label": label, "qs": qs})
    widgets = []
    for b in RW.place_all(d["boxes"]):
        k = b["kind_v"]
        if k == "report" and not RB.subject_ok(b.get("subject") or "", b2b):
            continue
        sp = RW.spec(b)
        title = (b.get("report_name") if k == "report" else RW.heading_parts(b.get("note"))[0] if k == "heading"
                 else RW.TYPE_NAMES[k] if k in RW.SELF else (sp[1] if sp else "Not available"))
        o = RW.opts(b)
        head, more = RW.heading_parts(b.get("note"))
        widgets.append({"id": b["id"], "kind": k, "kind_name": RW.TYPE_NAMES[k],
                        "title": RW.title_of(b, title or "Heading") if k != "heading" else (head or "Heading"),
                        "default_title": (sp[1] if sp else RW.TYPE_NAMES[k] if k in RW.SELF else (b.get("report_name") or "")),
                        "own_title": (b.get("wcfg") or {}).get("title") or "",
                        "head": head, "more": more, "pick": (b.get("wcfg") or {}).get("pick") or "",
                        "report_id": b.get("report_id"), "use_filters": b.get("use_filters", True),
                        "has_time": RW.has_time(b), "right_now": bool(sp and k == "number" and sp[4]),
                        "has_member": RW.has_member(b),
                        "time": o["time"], "period": o.get("period") or "this_month",
                        "date_from": o.get("date_from") or "", "date_to": o.get("date_to") or "",
                        "member": o["member"], "member_key": o.get("member_key") or "",
                        "rows": RW.rows_for(b), "row_choices": RW.ROW_CHOICES.get(k, []),
                        "x": b["gx"], "y": b["gy"], "w": b["gw"], "h": b["gh"]})
    hide = _hidden_picks(ctx)
    picks = {k: [{"key": a, "label": l, "help": h} for a, l, h in RW.choices(k, b2b) if not (k == "list" and a in hide)]
             for k in ("number", "list", "board")}
    return render_template("portal/report_dashboard_edit.html", customer=customer, dash=d, widgets=widgets,
                           types=[t for t in RW.TYPES if t[0] not in RW.SELF or _self_ok(t[0], b2b)], self_kinds=RW.SELF,
                           picks=picks, topics=topics, mine=mine, sizes=RW.SIZE, mins=RW.MIN,
                           people=ctx["people"], dp_presets=RB.picker_presets(),
                           pick_help={k: {a: h for a, _l, h in RW.choices(k, b2b)} for k in ("number", "list", "board")},
                           right_now=[x[0] for x in RW.NUMBERS if x[4]],
                           dash_filters=RD.DASH_FILTERS, can_manage=RA.can_manage(d, v), RB=RB,
                           max_widgets=PLAN.limit(ctx["tenant_id"], "dashboard_widgets_limit"))


def _widget_from_form(ctx, customer, b2b, f):
    """(kind, pick, report_id, note) from the Add / Settings form, or None when it isn't allowed."""
    kind = f.get("kind") or ""
    if kind in ("number", "list", "board"):
        pick = f.get("pick") or ""
        if pick not in {a for a, _l, _h in RW.choices(kind, b2b)}:
            return None
        return kind, pick, None, None
    if kind == "heading":
        note = (f.get("note") or "").strip()[:2000] or "New heading"
        return kind, None, None, note
    if kind in RW.SELF:                               # Phase 2 boxes PhiXtra works out itself
        return (kind, None, None, None) if _self_ok(kind, b2b) else None
    if kind == "report":
        ready = f.get("ready") or ""
        if ready:
            r = RS.READY_BY_KEY.get(ready)
            if not r or ready not in {x["key"] for x in _offer(b2b)}:
                return None
            rid = _save_report(ctx, customer, b2b, r["label"], _md(r["cfg"]), OVERVIEW_FOLDER)
            return (kind, None, rid, None) if rid else None
        rid = f.get("report_id", type=int)
        if rid and RA.can_view(_saved(ctx["tenant_id"], rid), ctx["viewer"]):
            return kind, None, rid, None
    return None


@reports_bp.route("/reports/dashboards/new", methods=["POST"])
@team_feature("dashboard.build")
def dashboard_new():
    customer, ctx, b2b, _scope, err = _setup(need="dashboard.build")
    if err:
        return err
    stop = _plan_stop(ctx, new=True)
    if stop:
        return stop
    name = " ".join((request.form.get("name") or "").split())[:80]
    src = request.form.get("from_id", type=int) if request.form.get("start") == "ready" else None
    if src:
        d = _dash(ctx, src)
        if not d or not d.get("ready_key"):
            flash("That ready-made dashboard was not found.", "warning")
            return redirect(url_for("reports.dash_settings_custom"))
        did = _copy_into(ctx, customer, d, name or (d["name"] + " (my copy)")[:80])
        if not did:
            flash("Could not make the dashboard. Please try again.", "warning")
            return redirect(url_for("reports.dash_settings_custom"))
        return redirect(url_for("reports.dashboard_edit", dash_id=did))
    if not name:
        flash("Please give the dashboard a name.", "warning")
        return redirect(url_for("reports.dash_settings_custom"))
    did = RD.create_dashboard(ctx["tenant_id"], name, _current_actor(customer))
    return redirect(url_for("reports.dashboard_edit", dash_id=did))


@reports_bp.route("/reports/dashboards/<int:dash_id>/layout", methods=["POST"])
@team_feature("dashboard.build")
def dashboard_layout(dash_id: int):
    customer, ctx, b2b, _scope, err = _setup(need="dashboard.build")
    if err:
        return jsonify({"error": "Please log in again."}), 401
    d = _dash(ctx, dash_id, "edit")
    if not d:
        return jsonify({"error": "That dashboard was not found."}), 404
    if _plan_stop(ctx, d, json_ok=True):
        return jsonify({"error": "This dashboard can't be changed on your plan."}), 403
    body = request.get_json(silent=True) or {}
    name = " ".join(str(body.get("name") or "").split())[:80] or None
    ok = RD.save_layout(ctx["tenant_id"], dash_id, body.get("boxes") or [], body.get("filters") or [], name)
    if not ok:
        return jsonify({"error": "That dashboard was not found."}), 404
    return jsonify({"ok": True, "url": url_for("reports.dashboard", dash_id=dash_id)})


@reports_bp.route("/reports/dashboards/<int:dash_id>/add", methods=["POST"])
@team_feature("dashboard.build")
def dashboard_add(dash_id: int):
    """Add a widget where the person clicked "+ Add a widget here"."""
    customer, ctx, b2b, _scope, err = _setup(need="dashboard.build")
    if err:
        return err
    d = _dash(ctx, dash_id, "edit")
    if not d:
        flash("You can't change that dashboard.", "warning")
        return redirect(url_for("reports.dash_settings_custom"))
    stop = _plan_stop(ctx, d, adding=True)
    if stop:
        return stop
    w = _widget_from_form(ctx, customer, b2b, request.form)
    bid = None
    if w:
        kind, pick, rid, note = w
        dw, dh = RW.SIZE[kind]
        sw = request.form.get("w", type=int) or dw
        place = RW.clean_place(request.form.get("x") or 0, request.form.get("y") or 0,
                               dw if kind != "heading" else max(dw, sw), dh, kind)
        if place and place[0] + place[2] > RW.COLS:
            place = (RW.COLS - place[2],) + place[1:]
        bid = RD.add_widget(ctx["tenant_id"], dash_id, kind, place, pick=pick, report_id=rid, note=note) if place else None
    if not bid:
        flash(f"Could not add that widget (a dashboard holds up to {RD.MAX_BOXES}).", "warning")
    return redirect(url_for("reports.dashboard_edit", dash_id=dash_id) + (f"#box-{bid}" if bid else ""))


@reports_bp.route("/reports/dashboards/<int:dash_id>/box/<int:box_id>/settings", methods=["POST"])
@team_feature("dashboard.build")
def dashboard_widget_settings(dash_id: int, box_id: int):
    """A widget's Settings: what it shows, and whether it follows the dashboard's filters."""
    customer, ctx, b2b, _scope, err = _setup(need="dashboard.build")
    if err:
        return err
    d = _dash(ctx, dash_id, "edit")
    stop = _plan_stop(ctx, d) if d else None
    if stop:
        return stop
    box = next((b for b in (d or {}).get("boxes", []) if b["id"] == box_id), None)
    if not box:
        flash("You can't change that dashboard.", "warning")
        return redirect(url_for("reports.dash_settings_custom"))
    f = request.form.copy()
    kind = RW.kind_of(box)
    f["kind"] = kind
    rid, wcfg = None, dict(box.get("wcfg") or {})
    if kind == "heading":
        head = " ".join((f.get("heading") or "").split())[:200] or "Heading"
        more = (f.get("explanation") or "").strip()[:1800]
        RD.set_widget(ctx["tenant_id"], dash_id, box_id, wcfg, note=head + ("\n" + more if more else ""))
        flash("Widget updated.", "success")
        return redirect(url_for("reports.dashboard_edit", dash_id=dash_id) + f"#box-{box_id}")
    if kind in ("number", "list", "board"):
        if f.get("pick") not in {a for a, _l, _h in RW.choices(kind, b2b)}:
            flash("That choice is not available for your business.", "warning")
            return redirect(url_for("reports.dashboard_edit", dash_id=dash_id) + f"#box-{box_id}")
        wcfg["pick"] = f.get("pick")
    elif kind == "report" and (f.get("ready") or f.get("report_id")):
        w = _widget_from_form(ctx, customer, b2b, f)
        if not w:
            flash("That report is not available.", "warning")
            return redirect(url_for("reports.dashboard_edit", dash_id=dash_id) + f"#box-{box_id}")
        rid = w[2]
    wcfg = _settings_wcfg(f, kind, wcfg)
    RD.set_widget(ctx["tenant_id"], dash_id, box_id, wcfg, report_id=rid)
    flash("Widget updated.", "success")
    return redirect(url_for("reports.dashboard_edit", dash_id=dash_id) + f"#box-{box_id}")


@reports_bp.route("/reports/dashboards/<int:dash_id>/share", methods=["POST"])
@team_feature("dashboard.share")
def dashboard_share(dash_id: int):
    customer, ctx, b2b, _scope, err = _setup(need="dashboard.share")
    if err:
        return err
    if not PLAN.share_ok(ctx["tenant_id"]):          # plan tick "Share dashboards" (6 Dec 2026; role tick: the route)
        n = PLAN.notes(ctx["tenant_id"]).get("share") or {}
        flash((n.get("bold", "") + " " + n.get("text", "")).strip() or "Sharing dashboards is not on your plan.", "info")
        return redirect(url_for("reports.dashboard", dash_id=dash_id))
    v = ctx["viewer"]
    if not _dash(ctx, dash_id, "manage"):
        flash("Only the person who made this dashboard can change who sees it.", "warning")
        return redirect(url_for("reports.dash_settings_custom"))
    people, role_list = _share_choices(ctx)
    s = RA.clean_sharing(request.form, v, {k for k, _ in people}, {k for k, _ in role_list})
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE report_dashboards SET visibility=%s, share_with=%s, data_scope=%s, others_edit=%s, "
                    "created_by_key=COALESCE(created_by_key, %s), updated_at=NOW() WHERE id=%s AND tenant_id=%s",
                    (s["visibility"], json.dumps(s["share_with"]), s["data_scope"], s["others_edit"], v["key"],
                     dash_id, ctx["tenant_id"]))
        conn.commit()
    finally:
        conn.close()
    flash("Sharing saved.", "success")
    return redirect(url_for("reports.dashboard", dash_id=dash_id))


@reports_bp.route("/reports/dashboards/<int:dash_id>/delete", methods=["POST"])
@team_feature("dashboard.build")
def dashboard_delete(dash_id: int):
    customer, ctx, b2b, _scope, err = _setup(need="dashboard.build")
    if err:
        return err
    # No plan check: a business over its plan's dashboard limit must be able to delete one.
    if not _dash(ctx, dash_id, "manage"):
        flash("Only the person who made this dashboard can delete it.", "warning")
        return redirect(url_for("reports.dash_settings_custom"))
    ok = RD.delete_dashboard(ctx["tenant_id"], dash_id)
    flash("Dashboard deleted. The reports in it are still in All reports." if ok else "That dashboard was not found.",
          "success" if ok else "warning")
    return redirect(url_for("reports.dash_settings_custom"))


@reports_bp.route("/reports/builder/<int:report_id>/add-to-dashboard", methods=["POST"])
@team_feature("reports.custom")
def add_to_dashboard(report_id: int):
    customer, ctx, b2b, _scope, err = _setup()
    if err:
        return err
    if not _custom():
        flash("Your role can't build dashboards. Ask your administrator.", "warning")
        return redirect(url_for("reports.builder", id=report_id))
    stop = _plan_stop(ctx)
    if stop:
        return stop
    if not RA.can_view(_saved(ctx["tenant_id"], report_id), ctx["viewer"]):
        flash("That report was not found.", "warning")
        return redirect(url_for("reports.library"))
    did = request.form.get("dash_id", type=int)
    target = _dash(ctx, did, "edit") if did else None
    if did and not target:
        flash("You can't change that dashboard.", "warning")
        return redirect(url_for("reports.builder", id=report_id))
    back = url_for("reports.builder", id=report_id)
    if target:
        stop = _plan_stop(ctx, target, adding=True, back=back)
        if stop:
            return stop
    if not did:
        name = " ".join((request.form.get("new_name") or "").split())[:80]
        if not name:
            flash("Choose a dashboard, or name a new one.", "warning")
            return redirect(url_for("reports.builder", id=report_id))
        stop = _plan_stop(ctx, new=True, back=back)
        if stop:
            return stop
        did = RD.create_dashboard(ctx["tenant_id"], name, _current_actor(customer))
    bid = RD.add_box(ctx["tenant_id"], did, report_id=report_id)
    if not bid:
        flash("Could not add the report to that dashboard.", "warning")
        return redirect(url_for("reports.builder", id=report_id))
    flash("Added to the dashboard. Drag it where you want it.", "success")
    return redirect(url_for("reports.dashboard_edit", dash_id=did) + f"#box-{bid}")


@reports_bp.route("/reports/drill")
@team_feature("reports.custom", "dashboard.page")
def drill():
    customer, ctx, b2b, quote_scope, err = _setup(home=True)
    if err:
        return "", 403
    custom = _custom()
    if not custom and not (request.args.get("did", type=int) in RR.ready_ids(ctx["tenant_id"])
                           and request.args.get("bid", type=int)):
        return "", 403                                # home Dashboard: only boxes of ready-made dashboards
    try:
        dcfg, rctx, rscope, source = _resolve(request.args, ctx, b2b, quote_scope, drill=True)
    except NotAllowed:
        return "", 404
    base_cfg, _, _, _ = _resolve(request.args, ctx, b2b, quote_scope, drill=False)
    data = _results(rctx, dcfg, rscope)
    subj = RB.SUBJECTS[dcfg["subject"]]
    headline = ""
    if not data.get("error"):
        conn = get_db_connection()
        try:
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            n, mv = RB.run_total(cur, rctx, dict(dcfg, m=base_cfg["m"]), rscope)
            m = RB.measure_of(base_cfg)
            headline = f"{n:,} {subj['noun']}" + (f" · {m[1]} {RB.fmt(mv, m[3], ctx)}" if m[2] and mv is not None else "")
        except Exception as e:
            conn.rollback()
            print("⚠️ report drill total:", e)
        finally:
            conn.close()
    # Saved / box drills keep their own links so whole-business sharing carries to the export.
    keep = {k: request.args.get(k) for k in ("rid", "did", "bid", "period", "date_from", "date_to", "member", "cmp",
                                             "k1", "k2") if k in request.args}
    if source:
        export_url = url_for("reports.export", fmt="xlsx") + "?" + urlencode(dict(keep, drill="1"))
    else:
        export_url = url_for("reports.export", fmt="xlsx") + "?" + _query(dcfg)
    return render_template("portal/_report_drill.html", d=data, cfg=dcfg, subj=subj, headline=headline, RB=RB,
                           chips=[RB.filter_label(dcfg, f, ctx) for f in dcfg["f"]],
                           open_url=url_for("reports.builder") + "?" + _query(dcfg) if custom else "",
                           export_url=export_url if custom else "", whole=rctx is not ctx)


# ── 20 Nov 2026 fix round: ready-made boxes, build-and-add, filled-in Sales overview ─────────────

OVERVIEW_FOLDER = "Sales overview"


def _plan_kinds(b2b):
    return "quotes" in b2b, bool({"orders", "discounts", "carts"} & b2b)


def _offer(b2b) -> list:
    """The ready-made questions this business can add as a box."""
    is_b2b, is_b2c = _plan_kinds(b2b)
    out = []
    for r in RS.ready_for(b2b, is_b2b, is_b2c):
        ch = r["cfg"].get("chart", "auto")
        out.append({"key": r["key"], "q": RP.QUESTIONS.get(r["key"], r["label"]), "label": r["label"],
                    "how": RP.CHART_WORD.get(ch, "Chart") + " · " + r["desc"], "icon": RP.CHART_ICON.get(ch, "▮▮")})
    return out


def _save_report(ctx, customer, b2b, name, args, folder=None, by_phixtra=False):
    """Saves a report from report-page settings; returns its id (None if it can't be read).
    by_phixtra: a box of a ready-made dashboard — PhiXtra's, so no person can change or delete it."""
    try:
        cfg = RB.read_config(args, b2b)
    except Exception as e:
        print("⚠️ dashboard save report:", e)
        return None
    actor = {"key": "phixtra", "label": "PhiXtra"} if by_phixtra else _current_actor(customer)
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        # Reports PhiXtra makes for dashboard boxes are marked ready_made: they never count towards
        # the plan's Custom reports limit, whatever folder a business later puts its own reports in.
        cur.execute("INSERT INTO report_defs (tenant_id, name, subject, config, folder, created_by_key, created_by, ready_made) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                    (ctx["tenant_id"], (name or RB.SUBJECTS[cfg["subject"]]["label"])[:120], cfg["subject"],
                     json.dumps(RB.config_of(cfg)), folder, actor["key"], actor["label"], folder == OVERVIEW_FOLDER))
        rid = cur.fetchone()[0]
        conn.commit()
        return rid
    except Exception as e:
        conn.rollback()
        print("⚠️ dashboard save report:", e)
        return None
    finally:
        conn.close()


def _md(cfg: dict):
    return _args_from_saved({"config": cfg})


# Boxes of the ready-made Sales overview: (name, size, config). Each is skipped if the business can't use its subject.
_KPI_B2B = [
    ("Enquiries", "s", {"subject": "leads", "period": "this_quarter", "chart": "number"}),
    ("Quotes sent", "s", {"subject": "quotes", "datef": "firstsent", "period": "this_quarter", "chart": "number"}),
    ("Quotes won (value)", "s", {"subject": "quotes", "f": "qstatus|is|won", "m": "sum_qvalue", "datef": "qclosed",
                                 "period": "this_quarter", "chart": "number"}),
]
_KPI_B2C = [
    ("Orders", "s", {"subject": "orders", "period": "this_quarter", "chart": "number"}),
    ("Sales (order value)", "s", {"subject": "orders", "m": "sum_tot", "period": "this_quarter", "chart": "number"}),
    ("Enquiries", "s", {"subject": "leads", "period": "this_quarter", "chart": "number"}),
]
_READY_B2B = [("quotes_by_member", "m"), ("where_enquiries", "m"), ("quotes_waiting", "w"), ("deal_funnel", "m"), ("missed_replies", "m")]
_READY_B2C = [("orders_week", "w"), ("orders_status", "m"), ("top_products", "m"), ("where_enquiries", "m"), ("cart_recovery", "m")]


def _fill_overview(ctx, customer, b2b, dash_id) -> int:
    is_b2b, is_b2c = _plan_kinds(b2b)
    kpis = _KPI_B2B if is_b2b else (_KPI_B2C if is_b2c else _KPI_B2B[:1])
    ready = _READY_B2B if is_b2b else (_READY_B2C if is_b2c else [("where_enquiries", "m"), ("missed_replies", "m")])
    offered = {r["key"] for r in RS.ready_for(b2b, is_b2b, is_b2c)}
    n = 0
    for name, size, cfg in kpis:
        if not RB.subject_ok(cfg["subject"], b2b):
            continue
        rid = _save_report(ctx, customer, b2b, name, _md(cfg), OVERVIEW_FOLDER)
        if rid and RD.add_box(ctx["tenant_id"], dash_id, report_id=rid, size=size):
            n += 1
    for key, size in ready:
        r = RS.READY_BY_KEY.get(key)
        if not r or key not in offered:
            continue
        rid = _save_report(ctx, customer, b2b, r["label"], _md(r["cfg"]), OVERVIEW_FOLDER)
        if rid and RD.add_box(ctx["tenant_id"], dash_id, report_id=rid, size=size):
            n += 1
    return n


@reports_bp.route("/reports/dashboards/<int:dash_id>/fill", methods=["POST"])
@team_feature("dashboard.build")
def dashboard_fill(dash_id: int):
    customer, ctx, b2b, _scope, err = _setup(need="dashboard.build")
    if err:
        return err
    d = _dash(ctx, dash_id, "edit")
    if not d:
        flash("You can't change that dashboard.", "warning")
        return redirect(url_for("reports.dash_settings_custom"))
    if d["boxes"] or dash_id in PLAN.read_only_ids(ctx["tenant_id"]):
        return redirect(url_for("reports.dashboard", dash_id=dash_id))
    n = _fill_overview(ctx, customer, b2b, dash_id)
    flash(f"Added {n} boxes. Change anything with Edit dashboard." if n else "Nothing to add yet.", "success" if n else "warning")
    return redirect(url_for("reports.dashboard", dash_id=dash_id))


@reports_bp.route("/reports/dashboards/<int:dash_id>/add-new", methods=["POST"])
@team_feature("dashboard.build")
def dashboard_add_new(dash_id: int):
    """The wizard's "Create and add to dashboard": save the report, add it as a box, back to editing."""
    customer, ctx, b2b, _scope, err = _setup(need="dashboard.build")
    if err:
        return err
    d = _dash(ctx, dash_id, "edit")
    if not d:
        flash("You can't change that dashboard.", "warning")
        return redirect(url_for("reports.dash_settings_custom"))
    stop = _plan_stop(ctx, d, adding=True, back=url_for("reports.dashboard_edit", dash_id=dash_id)) or _custom_only(ctx)
    if stop:
        return stop
    note = PLAN.report_limit_note(ctx["tenant_id"])
    if note:
        flash(note, "info")
        return redirect(url_for("reports.dashboard_edit", dash_id=dash_id))
    args = request.form.copy()
    name = " ".join((args.pop("name", "") or "").split())[:120]
    rid = _save_report(ctx, customer, b2b, name, args)
    bid = RD.add_box(ctx["tenant_id"], dash_id, report_id=rid) if rid else None
    if not bid:
        flash("Could not add that report to the dashboard. Please try again.", "warning")
        return redirect(url_for("reports.dashboard_edit", dash_id=dash_id))
    flash(f"“{name or 'New report'}” saved and added to the dashboard.", "success")
    return redirect(url_for("reports.dashboard_edit", dash_id=dash_id) + f"#box-{bid}")


# ── Admin › Ready-made dashboards: preview with a business (7 Dec 2026, mock-up boards 15–17) ─────────────

_BIZ = {"at": 0.0, "rows": []}


def ready_businesses(fresh=False) -> list:
    """Every business that gets ready-made dashboards: [{id, name, b2b, b2c}], by name. Worked out at most every
    10 minutes (it reads what each business uses)."""
    import time
    if not fresh and _BIZ["rows"] and time.time() - _BIZ["at"] < 600:
        return _BIZ["rows"]
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT t.id, COALESCE(NULLIF(TRIM(t.name), ''), 'Unnamed business') FROM tenants t
                        WHERE COALESCE(t.status, '') NOT IN ('cancelled', 'suspended')
                          AND EXISTS (SELECT 1 FROM customers c WHERE c.tenant_id = t.id)
                        ORDER BY LOWER(t.name), t.id""")
        found = cur.fetchall()
    finally:
        conn.close()
    rows = []
    for tid, name in found:
        try:
            b2b, b2c = _plan_kinds(_allowed(tid, whole=True))
        except Exception as e:
            print("⚠️ ready-made preview businesses:", e)
            continue
        rows.append({"id": tid, "name": name, "b2b": b2b, "b2c": b2c})
    _BIZ.update(at=time.time(), rows=rows)
    return rows


def _owner_ctx(tenant_id):
    """(customer, ctx, allowed) for the business's owner, built without their login (Admin preview only)."""
    from portal_routes import _crm_report_ctx, _get_customer
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM customers WHERE tenant_id=%s ORDER BY id LIMIT 1", (int(tenant_id),))
        r = cur.fetchone()
    finally:
        conn.close()
    customer = _get_customer(r[0]) if r else None
    if not customer:
        return None, None, None
    ctx = _crm_report_ctx(customer)
    ctx["viewer"] = {"key": f"owner:{customer['id']}", "role": None, "see_all": True, "is_owner_login": True}
    allowed = _allowed(int(tenant_id), whole=True)
    ctx["allowed"] = allowed
    return customer, ctx, allowed


def admin_preview(tenant_id, tbox, member_me, filters, h=240):
    """One ready-made box (template JSON, report_ready.clean_box) worked out with one business's figures, as its
    owner would see it. Returns (html, None) or (None, why it shows nothing). Nothing is saved.
    Admin and the portal share the browser session: a staff login to some business in the same browser
    must not change what the owner's preview shows, so its keys are set aside while the box is worked out."""
    from flask import session
    keep = {k: session.pop(k) for k in ("team_member_id", "team_member_permissions", "team_member_name",
                                        "impersonate_customer_id") if k in session}
    try:
        return _admin_preview(tenant_id, tbox, member_me, filters, h)
    finally:
        session.update(keep)


def _admin_preview(tenant_id, tbox, member_me, filters, h):
    customer, ctx, allowed = _owner_ctx(tenant_id)
    if not ctx:
        return None, "That business was not found."
    k = tbox["kind"]
    wcfg = {}
    if tbox.get("pick"):
        wcfg["pick"] = tbox["pick"]
    if tbox.get("title"):
        wcfg["title"] = tbox["title"]
    if member_me or tbox.get("member") == "me":
        wcfg["member"] = "me"
    box = {"id": tbox["id"], "kind": k, "report_id": None, "note": tbox.get("note"), "color": tbox.get("color"),
           "use_filters": True, "wcfg": wcfg}
    gone = "This box is left out for this business: it doesn't use what the box counts."
    if k == "report":
        r = RS.READY_BY_KEY.get(tbox.get("ready") or "")
        if not r or r["key"] not in {x["key"] for x in _offer(allowed)}:
            return None, gone
        box.update(config=r["cfg"], subject=r["cfg"]["subject"],
                   report_name=tbox.get("title") or RP.QUESTIONS.get(r["key"], r["label"]))
    active = set(filters or [])
    flt0 = _dash_filters({})
    me = ctx["viewer"]["key"]
    if k in RW.SELF:
        if not _self_ok(k, allowed):
            return None, gone
        cfg = RW.self_cfg(box, allowed, flt0, active, me)
    elif k == "report":
        cfg = _box_cfg(box, allowed, flt0, active)
    else:
        if not RW.box_ok(box, allowed):
            return None, gone
        if k == "list" and tbox.get("pick") in _hidden_picks(ctx):
            return None, gone
        cfg = RW.cfg_for(box, allowed, flt0, active, me)
        if cfg is None:
            return None, gone
    from werkzeug.datastructures import MultiDict
    d = {"filters": list(active), "boxes": []}
    html = _widget_html(ctx, allowed, box, d, 0, tbox["id"], cfg, ctx, None, False, MultiDict({"h": str(int(h))}))
    return html, None


# ── Settings › Dashboard (7 Dec 2026, approved mock-up JEXZYxEerWHAiFojrk4s1M) ──────────────────────────
# Ready-made: each person's dashboard (the one the Dashboard menu opens), picked by the person or chosen
# for them by the company's IT (the owner, or a role with "Assign dashboards to staff"). IT's choice
# replaces the person's own and they see a note once; they may still pick another ready-made one (A).
# Custom: the dashboards made in the business (Growth and Scale build them).

def _ready_info() -> dict:
    """ready_key → the card wording (Admin › Ready-made dashboards)."""
    try:
        return {t["key"]: t for t in RR.templates(active_only=False)}
    except Exception as e:
        print("⚠️ ready-made cards:", e)
        return {}


def _box_counts(ids) -> dict:
    if not ids:
        return {}
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT dashboard_id, COUNT(*) FROM report_dashboard_boxes WHERE dashboard_id = ANY(%s)
                       GROUP BY dashboard_id""", (list(ids),))
        return dict(cur.fetchall())
    finally:
        conn.close()


def _team_rows(ctx, ready):
    """Every active team member: their dashboard, and how it was set."""
    tid = ctx["tenant_id"]
    homes = RR.home_rows(tid)
    by_key = {d["ready_key"]: d for d in ready}
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""SELECT m.id,
                              COALESCE(NULLIF(TRIM(m.name), ''), NULLIF(TRIM(CONCAT_WS(' ', m.first_name, m.last_name)), ''),
                                       'Team member') AS name,
                              r.name AS role_name, r.permissions
                         FROM team_members m
                         LEFT JOIN tenant_roles r ON r.id = m.role_id AND r.tenant_id = m.tenant_id
                        WHERE m.tenant_id = %s AND COALESCE(m.is_active, TRUE)
                        ORDER BY LOWER(COALESCE(m.name, m.first_name, ''))""", (tid,))
        members = cur.fetchall()
        cur.execute("SELECT id, name FROM report_dashboards WHERE tenant_id = %s", (tid,))
        names = {r["id"]: r["name"] for r in cur.fetchall()}
    finally:
        conn.close()
    out = []
    for m in members:
        key = f"team:{m['id']}"
        perms = m["permissions"] or {}
        if isinstance(perms, str):
            try:
                perms = json.loads(perms)
            except ValueError:
                perms = {}
        dflt = by_key.get(RR.default_key_for(perms)) or by_key.get("sales_overview") or \
            by_key.get("sales_overview_shop") or (ready[0] if ready else None)
        h = homes.get(key)
        chosen = h["dash_id"] if h and h["dash_id"] in names else None
        if not chosen:
            how = f"default for {m['role_name']}" if m["role_name"] else "default for their role"
        elif h.get("kind") == "assigned":
            how = f"chosen by {(h.get('set_by_label') or 'your administrator').split(' ')[0]}"
        else:
            how = "their own choice"
        out.append({"key": key, "name": m["name"], "role": m["role_name"] or "No role", "chosen": chosen,
                    "chosen_name": names.get(chosen), "default_name": dflt["name"] if dflt else "", "how": how})
    return out


@reports_bp.route("/settings/dashboard/ready")
@team_feature("dashboard.page")
def dash_settings_ready():
    """Settings › Dashboard › Ready-made: pick your dashboard; the owner / IT chooses the team's."""
    customer, ctx, b2b, _scope, err = _setup(need="dashboard.page")
    if err:
        return err
    _sync_ready(ctx, customer)
    v = ctx["viewer"]
    groups = _groups(ctx)
    home_id = _home_id(ctx, groups, _custom())
    info = _ready_info()
    cards = [{"d": d, "desc": (info.get(d["ready_key"]) or {}).get("description") or "",
              "for_label": (info.get(d["ready_key"]) or {}).get("for_label") or ""} for d in groups["ready"]]
    every = groups["ready"] + groups["own"] + groups["shared"]
    mine = next((d for d in every if d["id"] == home_id), None)
    row = RR.home_row(ctx["tenant_id"], v["key"])
    if row and row.get("dash_id") == home_id and row.get("kind") == "assigned":
        how = f"Chosen for you by {row.get('set_by_label') or 'your administrator'}. You can pick another one below."
    elif row and row.get("dash_id") == home_id:
        how = "You chose this one. You can pick another one below."
    else:
        how = "The usual dashboard for your role. You can pick another one below."
    team = _team_rows(ctx, groups["ready"]) if _can_assign() else None
    return render_template("portal/settings_dashboard_ready.html", customer=customer, cards=cards, mine=mine,
                           home_id=home_id, how=how, team=team, ready=groups["ready"],
                           custom_page=url_for("reports.dash_settings_custom"))


@reports_bp.route("/settings/dashboard/ready/assign", methods=["POST"])
@team_feature("dashboard.assign")
def dash_settings_assign():
    """The team table: choose a team member's dashboard ("" = the default for their role). Saved as it changes."""
    customer, ctx, b2b, _scope, err = _setup(need="dashboard.assign")
    if err:
        return jsonify({"error": "You can't choose dashboards for your team."}), 403
    tid = ctx["tenant_id"]
    m = re.fullmatch(r"team:(\d+)", request.form.get("person") or "")
    if not m:
        return jsonify({"error": "That team member was not found."}), 400
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM team_members WHERE id=%s AND tenant_id=%s AND COALESCE(is_active, TRUE)",
                    (int(m.group(1)), tid))
        ok = cur.fetchone() is not None
    finally:
        conn.close()
    if not ok:
        return jsonify({"error": "That team member was not found."}), 404
    person = m.group(0)
    did = request.form.get("dash_id", type=int)
    if not did:
        RR.clear_home(tid, person)
    else:
        d = _dash(ctx, did)
        if not d or not d.get("ready_key"):
            return jsonify({"error": "That ready-made dashboard was not found."}), 400
        RR.set_home(tid, person, did, by=_current_actor(customer))
    row = next((r for r in _team_rows(ctx, _groups(ctx)["ready"]) if r["key"] == person), None)
    return jsonify({"ok": True, "how": row["how"] if row else ""})


@reports_bp.route("/settings/dashboard/custom")
@team_feature("dashboard.page")
def dash_settings_custom():
    """Settings › Dashboard › Custom: dashboards made in the business (Growth and Scale build them)."""
    customer, ctx, b2b, _scope, err = _setup(need="dashboard.page")
    if err:
        return err
    _sync_ready(ctx, customer)
    tid = ctx["tenant_id"]
    v = ctx["viewer"]
    groups = _groups(ctx)
    home_id = _home_id(ctx, groups, _custom())
    build_plan = PLAN.build_ok(tid)
    role_build = _custom()
    read_only = PLAN.read_only_ids(tid)
    share = PLAN.share_ok(tid) and _share_role()
    items = groups["own"] + groups["shared"]
    counts = _box_counts([d["id"] for d in items])
    rows = [{"d": d, "mine": RA.is_mine(d, v), "boxes": counts.get(d["id"], 0), "shared": RA.sharing_label(d),
             "is_home": d["id"] == home_id,
             "can_edit": role_build and build_plan and d["id"] not in read_only and RA.can_edit(d, v),
             "can_share": share and RA.can_manage(d, v), "read_only": d["id"] in read_only} for d in items]
    lim = PLAN.limit(tid, "dashboards_limit")
    used = len(PLAN.own_dashboard_ids(tid))
    notes = PLAN.notes(tid)
    return render_template("portal/settings_dashboard_custom.html", customer=customer, rows=rows,
                           build_plan=build_plan, role_build=role_build, ready=groups["ready"],
                           limit=lim, used=used, can_new=role_build and build_plan and PLAN.under(tid, "dashboards_limit", used),
                           limit_note=notes.get("limit"), plans_url=url_for("portal.billing_plans"))
