"""Pages of two-step login for businesses (27 Dec 2026). The rules are in two_step.py.

  gate()                                 called by every password log-in, before anyone is let in
  GET/POST /login/code                   enter the code
  GET/POST /login/two-step[/app|/email]  staff whose business requires it set it up, before being let in
  GET      /settings/two-step[/…]        turn on, change, turn off, recovery codes (your own login only)
  POST     /team/two-step-required       owner: require it for all staff
  POST     /team/<id>/two-step/reset     owner: a team member lost their phone

Session: ts_pending = who has given the right password but no code yet (10 minutes, not logged in);
ts_secret = the authenticator key being set up; ts_ok = a code was just given in Settings (5 minutes);
ts_codes = new recovery codes, shown once; ts_next = the page to open after them.
"""
import time

import psycopg2.extras
from flask import (Blueprint, current_app, flash, redirect, render_template, request, session, url_for)

import login_guard
import two_step as T
from db import get_db_connection
from feature_access import any_team_member, owner_only, public_route

two_step_bp = Blueprint("twostep", __name__)
WRONG = "That code isn't right or has expired. Try the newest code."
WAIT = "Too many wrong codes. Please wait 15 minutes."


def _pr():
    import portal_routes
    return portal_routes


@two_step_bp.context_processor
def _menu_plan():
    return _pr()._inject_granted_features()        # menu padlocks, as in google_login_routes


def _row(kind, pid):
    conn = get_db_connection(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute(f"SELECT * FROM {'customers' if kind == 'owner' else 'team_members'} WHERE id=%s", (int(pid),))
        return cur.fetchone()
    finally:
        cur.close(); conn.close()


def _first(kind, row) -> str:
    return (row.get("first_name") or (row.get("name") or "").split(" ")[0] or "").strip()


def _log(action, kind, row, **more):
    _pr().insert_audit_log(action=action, tenant_id=row.get("tenant_id"),
                           details={"who": kind, "id": int(row["id"]), **more})


def _send(kind, row, logging_in=True):
    return T.send_email_code(kind, row["id"], row["tenant_id"], row["email"], _first(kind, row), logging_in)


# ── logging in ──────────────────────────────────────────────────────────────

def gate(kind, row, nxt=None, connect=None):
    """Right password. None = let them in now; else the page to show first. connect = a Google or
    Microsoft account to connect to this login once the code is right."""
    if not row or not T.enabled():
        return None
    pid = int(row["id"])
    st = T.get(kind, pid)
    if st:
        if T.is_trusted(kind, pid, request.cookies.get(T.cookie_name(kind, pid))):
            return None
    elif connect or kind != "staff" or not T.staff_required(row["tenant_id"]):
        return None
    for k in ("ts_secret", "ts_ok", "ts_codes", "ts_next"):
        session.pop(k, None)
    session["ts_pending"] = {"kind": kind, "id": pid, "at": time.time(), "next": nxt or "", "connect": connect}
    if not st:
        return redirect(url_for("twostep.login_setup"))
    if st["method"] == "email":
        ok, msg = _send(kind, row)
        if not ok:
            flash(msg, "danger")
    return redirect(url_for("twostep.login_code"))


def _pending():
    """(kind, row) of who is half-way through logging in, or (None, None)."""
    p = session.get("ts_pending")
    if T.fresh(p):
        row = _row(p["kind"], p["id"])
        if row and row.get("is_active"):
            return p["kind"], row
    session.pop("ts_pending", None)
    return None, None


def _again():
    flash("Please log in again.", "warning")
    return redirect(url_for("portal.login"))


def _let_in(kind, row, trust=False):
    p = session.pop("ts_pending", None) or {}
    nxt = p.get("next") or None
    import google_login_routes as G
    if p.get("connect"):
        resp = G.finish_connect(kind, row, p["connect"], nxt)
    elif kind == "staff":
        resp = G._log_in_staff(row, nxt)
    else:
        _pr()._log_in_owner(int(row["id"]))
        resp = redirect(nxt or url_for("portal.dashboard"))
    if trust and session.get("portal_logged_in"):
        resp.set_cookie(T.cookie_name(kind, row["id"]), T.trust(kind, row["id"], row["tenant_id"]),
                        max_age=T.TRUST_DAYS * 86400, httponly=True, samesite="Lax", path="/",
                        secure=bool(current_app.config.get("SESSION_COOKIE_SECURE")))
    return resp


def _check(kind, row, st, mode, code):
    """'ok', 'wrong' or 'wait'."""
    ident = f"{kind}{row['id']}"
    if T.too_many_wrong(ident):
        return "wait"
    if mode == "recovery":
        ok = T.check_recovery_code(kind, row["id"], code)
    elif mode == "app" and st["method"] == "app":
        ok = T.check_app_code(kind, row["id"], code)
    else:
        ok = T.check_email_code(kind, row["id"], code)
    if ok:
        login_guard.cleared(T.SCOPE, ident)
        return "ok"
    login_guard.failed(T.SCOPE, ident)
    _log("two_step_wrong_code", kind, row, how=mode)
    return "wrong"


def _mode(st):
    m = request.values.get("mode")
    return m if m in ("email", "recovery") or (m == "app" and st["method"] == "app") else st["method"]


@two_step_bp.route("/login/code", methods=["GET", "POST"])
@public_route
def login_code():
    kind, row = _pending()
    st = T.get(kind, row["id"]) if row else {}
    if not st:
        return _again()
    mode = _mode(st)
    if request.method == "POST":
        if request.form.get("action") == "email":
            ok, msg = _send(kind, row)
            flash(msg, "success" if ok else "danger")
            return redirect(url_for("twostep.login_code", mode="email" if ok else mode))
        res = _check(kind, row, st, mode, request.form.get("code"))
        if res == "ok":
            _log("two_step_login", kind, row, how=mode)
            resp = _let_in(kind, row, trust=bool(request.form.get("trust")))
            if mode == "recovery":
                left = T.get(kind, row["id"]).get("codes_left", 0)
                flash(f"Recovery code used. You have {left} left. You can get new ones in Settings › Security.", "warning")
            return resp
        flash(WAIT if res == "wait" else WRONG, "danger")
        return redirect(url_for("twostep.login_code", mode=mode))
    return render_template("portal/two_step_login.html", step="code", mode=mode, st=st, email=row["email"])


# ── setting up: the same steps in Settings and, when required, while logging in ─

def _app_step():
    if not session.get("ts_secret"):
        session["ts_secret"] = T.new_secret()
    return session["ts_secret"]


def _qr(secret, email):
    from urllib.parse import quote
    return T.qr_svg(f"otpauth://totp/PhiXtra:{quote(email)}?secret={secret}&issuer=PhiXtra&digits=6&period=30")


def _try_turn_on(kind, row, method):
    """The new recovery codes, or None (a message is flashed)."""
    ident, code = f"{kind}{row['id']}", request.form.get("code")
    if T.too_many_wrong(ident):
        flash(WAIT, "danger")
        return None
    secret = step = None
    if method == "app":
        secret = session.get("ts_secret")
        step = T.match_step(secret, code) if secret else None
        ok = step is not None
    else:
        ok = T.check_email_code(kind, row["id"], code)
    if not ok:
        login_guard.failed(T.SCOPE, ident)
        flash("That code didn't match. Check the time on your phone is right and type the newest code."
              if method == "app" else WRONG, "danger")
        return None
    login_guard.cleared(T.SCOPE, ident)
    codes = T.turn_on(kind, row["id"], row["tenant_id"], method, secret, step)
    session.pop("ts_secret", None)
    _log("two_step_on", kind, row, method=method)
    return codes


def _setup_values(method, row):
    if method != "app":
        return {}
    s = _app_step()
    return {"qr": _qr(s, row["email"]), "secret": " ".join(s[i:i + 4] for i in range(0, len(s), 4))}


@two_step_bp.route("/login/two-step", methods=["GET", "POST"], defaults={"method": None})
@two_step_bp.route("/login/two-step/<any(app,email):method>", methods=["GET", "POST"])
@public_route
def login_setup(method=None):
    kind, row = _pending()
    if not row or kind != "staff":
        return _again()
    if T.get(kind, row["id"]):
        return redirect(url_for("twostep.login_code"))
    if request.method == "POST":
        if request.form.get("action") == "email":
            ok, msg = _send(kind, row, logging_in=False)
            flash(msg, "success" if ok else "danger")
            return redirect(url_for("twostep.login_setup", method="email" if ok else None))
        if not method:
            return redirect(url_for("twostep.login_setup", method="app" if request.form.get("action") == "app" else None))
        codes = _try_turn_on(kind, row, method)
        if not codes:
            return redirect(url_for("twostep.login_setup", method=method))
        nxt = session["ts_pending"].get("next")
        _let_in(kind, row)
        session["ts_codes"] = codes
        if nxt:
            session["ts_next"] = nxt               # the page they wanted, once the codes are saved
        return redirect(url_for("twostep.recovery_codes"))
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute("SELECT name FROM tenants WHERE id=%s", (row["tenant_id"],))
        biz = (cur.fetchone() or ("",))[0] or "Your business"
    finally:
        cur.close(); conn.close()
    return render_template("portal/two_step_login.html", step=method or "choose", email=row["email"], biz=biz,
                           **_setup_values(method, row))


# ── Settings › Security ─────────────────────────────────────────────────────

def _back_url() -> str:
    """Settings › Security; a team member whose role can't open Settings goes to their own first page."""
    P = _pr()
    if session.get("team_member_id") and not P._team_member_has_permission("settings.account"):
        return url_for(P._staff_home_endpoint() or "portal.my_inbox")
    return url_for("portal.settings") + "#security"


def _back():
    return redirect(_back_url())


def _view_only() -> bool:
    """PhiXtra staff viewing as the business, and demo visitors, never change someone's login."""
    return bool(session.get("impersonate_customer_id") or session.get("demo_visitor")
                or session.get("demo_amb_id") or session.get("customer_id") == 89)


def _me():
    """(kind, row, redirect-or-None)"""
    r = _pr()._require_login()
    if r:
        return None, None, r
    if not T.enabled():
        return None, None, _back()
    if _view_only():
        flash("Only the person who uses this login can change two-step login.", "warning")
        return None, None, _back()
    kind = "staff" if session.get("team_member_id") else "owner"
    row = _row(kind, session["team_member_id"] if kind == "staff" else session["customer_id"])
    return kind, row, None if row else _back()


@two_step_bp.app_template_global()
def two_step_here():
    """The Two-step login card in Settings; None hides it."""
    try:
        if not session.get("portal_logged_in"):
            return None
        kind = "staff" if session.get("team_member_id") else "owner"
        pid = session["team_member_id"] if kind == "staff" else _pr()._customer_id()
        st = T.card(kind, pid)
        return st and {**st, "view_only": _view_only()}
    except Exception as e:
        print("⚠️ two_step_here:", type(e).__name__, e)
        return None


def _confirmed(st) -> bool:
    """Once it's on, changing anything needs a code first (a computer left logged in)."""
    ok = session.get("ts_ok")
    me = f"{session.get('team_member_id') or 0}:{session.get('customer_id')}"
    return not st or (T.fresh(ok, 5) and ok.get("me") == me)


def _ask(purpose):
    return redirect(url_for("twostep.confirm", purpose=purpose))


def _page(step, **kw):
    P = _pr()
    return render_template("portal/two_step_settings.html", customer=P._get_customer(P._customer_id()), step=step,
                           is_staff=bool(session.get("team_member_id")), **{"back": _back_url(), **kw})


@two_step_bp.route("/settings/two-step", methods=["GET", "POST"])
@any_team_member
def choose():
    kind, row, r = _me()
    if r: return r
    if not _confirmed(T.get(kind, row["id"])):
        return _ask("change")
    if request.method == "POST":
        if request.form.get("action") != "email":
            return redirect(url_for("twostep.set_up", method="app"))
        ok, msg = _send(kind, row, logging_in=False)
        flash(msg, "success" if ok else "danger")
        return redirect(url_for("twostep.set_up", method="email") if ok else url_for("twostep.choose"))
    return _page("choose", email=row["email"])


@two_step_bp.route("/settings/two-step/<any(app,email):method>", methods=["GET", "POST"])
@any_team_member
def set_up(method):
    kind, row, r = _me()
    if r: return r
    if not _confirmed(T.get(kind, row["id"])):
        return _ask("change")
    if request.method == "POST":
        if method == "email" and request.form.get("action") == "email":
            ok, msg = _send(kind, row, logging_in=False)
            flash(msg, "success" if ok else "danger")
            return redirect(url_for("twostep.set_up", method="email") if ok else url_for("twostep.choose"))
        codes = _try_turn_on(kind, row, method)
        if not codes:
            return redirect(url_for("twostep.set_up", method=method))
        session.pop("ts_ok", None)
        session["ts_codes"] = codes
        return redirect(url_for("twostep.recovery_codes"))
    return _page(method, email=row["email"], **_setup_values(method, row))


@two_step_bp.route("/settings/two-step/recovery-codes", methods=["GET", "POST"])
@any_team_member
def recovery_codes():
    kind, row, r = _me()
    if r: return r
    st = T.get(kind, row["id"])
    if request.method == "POST":                       # Get new codes
        if not st:
            return _back()
        if not _confirmed(st):
            return _start_confirm(kind, row, st, "codes")
        session["ts_codes"] = T.renew_recovery_codes(kind, row["id"])
        session.pop("ts_ok", None)
        _log("two_step_new_recovery_codes", kind, row)
        return redirect(url_for("twostep.recovery_codes"))
    codes, nxt = session.pop("ts_codes", None), session.pop("ts_next", None)
    if not codes:
        return _back()
    resp = current_app.make_response(_page("recovery", codes=codes, back=nxt or _back_url()))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@two_step_bp.route("/settings/two-step/forget-devices", methods=["POST"])
@any_team_member
def forget_devices():
    kind, row, r = _me()
    if r: return r
    T.forget_devices(kind, row["id"])
    _log("two_step_devices_removed", kind, row)
    flash("Every device will ask for a code at the next login.", "success")
    return _back()


def _start_confirm(kind, row, st, purpose):
    if st["method"] == "email":
        ok, msg = _send(kind, row, logging_in=False)
        flash(msg, "success" if ok else "danger")
    return _ask(purpose)


@two_step_bp.route("/settings/two-step/confirm/<any(off,change,codes):purpose>", methods=["GET", "POST"])
@any_team_member
def confirm(purpose):
    """Enter a code first: to turn two-step login off, change it, or get new recovery codes."""
    kind, row, r = _me()
    if r: return r
    st = T.get(kind, row["id"])
    if not st:
        return _back()
    if purpose == "off" and kind == "staff" and T.staff_required(row["tenant_id"]):
        flash("Your business requires two-step login for all staff.", "warning")
        return _back()
    mode = _mode(st)
    if request.method == "POST":
        act = request.form.get("action")
        if act == "start":
            return _start_confirm(kind, row, st, purpose)
        if act == "email":
            ok, msg = _send(kind, row, logging_in=False)
            flash(msg, "success" if ok else "danger")
            return redirect(url_for("twostep.confirm", purpose=purpose, mode="email" if ok else mode))
        res = _check(kind, row, st, mode, request.form.get("code"))
        if res != "ok":
            flash(WAIT if res == "wait" else WRONG, "danger")
            return redirect(url_for("twostep.confirm", purpose=purpose, mode=mode))
        if purpose == "off":
            T.turn_off(kind, row["id"])
            _log("two_step_off", kind, row)
            flash("Two-step login is off. You now log in with your password only.", "success")
            return _back()
        if purpose == "codes":
            session["ts_codes"] = T.renew_recovery_codes(kind, row["id"])
            _log("two_step_new_recovery_codes", kind, row)
            return redirect(url_for("twostep.recovery_codes"))
        session["ts_ok"] = {"at": time.time(), "me": f"{session.get('team_member_id') or 0}:{session.get('customer_id')}"}
        return redirect(url_for("twostep.choose"))
    return _page("confirm", purpose=purpose, mode=mode, st=st, email=row["email"])


# ── Settings › Team (owner only) ────────────────────────────────────────────

def _owner():
    """(tenant_id, redirect-or-None)"""
    P = _pr()
    r = P._require_login()
    if r:
        return None, r
    c = P._get_customer(P._customer_id())
    if session.get("team_member_id") or _view_only() or not T.enabled():
        flash("Only the account owner can change this.", "warning")
        return None, redirect(url_for("portal.team_page"))
    return int(c["tenant_id"]), P._require_plan_sub_feature(c, "team.manage", "Team Management")


@two_step_bp.route("/team/two-step-required", methods=["POST"])
@owner_only
def team_required():
    tid, r = _owner()
    if r: return r
    on = request.form.get("required") == "1"
    T.set_staff_required(tid, on)
    _pr().insert_audit_log(action="two_step_required_" + ("on" if on else "off"), tenant_id=tid, details={})
    flash("Two-step login is now required for all staff. They set it up at their next login." if on else
          "Two-step login is no longer required. Each person can choose in their own settings.", "success")
    return redirect(url_for("portal.team_page") + "#two-step")


@two_step_bp.route("/team/<int:member_id>/two-step/reset", methods=["POST"])
@owner_only
def team_reset(member_id):
    tid, r = _owner()
    if r: return r
    m = _row("staff", member_id)
    if not m or int(m["tenant_id"]) != tid:
        flash("Team member not found.", "danger")
    elif T.turn_off("staff", member_id):
        _log("two_step_reset_by_owner", "staff", m)
        flash(f"Two-step login reset for {m['name']}. They can set it up again after logging in with their password."
              if not T.staff_required(tid) else
              f"Two-step login reset for {m['name']}. They set it up again at their next login.", "success")
    else:
        flash(f"Two-step login is already off for {m['name']}.", "warning")
    return redirect(url_for("portal.team_page"))


@two_step_bp.app_template_global()
def two_step_team(tenant_id):
    try:
        return T.team_state(tenant_id)
    except Exception as e:
        print("⚠️ two_step_team:", type(e).__name__, e)
        return None


@two_step_bp.app_template_global()
def two_step_owner_on(customer_id) -> bool:
    try:
        return bool(T.get("owner", customer_id))
    except Exception as e:
        print("⚠️ two_step_owner_on:", type(e).__name__, e)
        return False
