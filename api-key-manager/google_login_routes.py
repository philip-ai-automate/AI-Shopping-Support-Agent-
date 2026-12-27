"""
google_login_routes.py — Sign up and log in with Google (21 Dec 2026). See google_login.py.

  GET      /login/google                  off to Google (?intent=signup|login, ?next=)
  GET      /login/google/callback         back from Google (redirect URI of client "PhiXtra sign-up")
  GET/POST /register/google               Finish your sign-up (business name, based, website, how heard)
  GET/POST /login/google/connect          this email already has a PhiXtra login: password once (or an
                                          email code), then Google is connected
  POST     /settings/google/remove        Settings › Security: stop logging in with Google
  POST     /settings/google/set-password  Settings › Security: email a link to set a password

22 Dec 2026, Microsoft (same pages, same rules): /login/microsoft, /login/microsoft/callback
(redirect URI of the Entra app "PhiXtra sign-up"), /register/microsoft, /login/microsoft/connect,
/settings/microsoft/remove. Session gl_* keys carry the provider.
"""
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import psycopg2.extras
from flask import Blueprint, flash, redirect, render_template, request, session, url_for

import google_login as GL
from db import get_db_connection
from feature_access import any_team_member, owner_only, public_route
from portal_utils import send_email, verify_password, make_token

google_login_bp = Blueprint("glogin", __name__)


@google_login_bp.context_processor
def _menu_plan():
    """The menu padlocks need the plan list on every page (21 Dec 2026 fix: without it
    every menu item showed a padlock here, even on the free trial)."""
    from portal_routes import _inject_granted_features
    return _inject_granted_features()
PENDING_HOURS = 24


def _pr():
    import portal_routes as P
    return P


def _now():
    return datetime.now(timezone.utc)


def _in_app() -> bool:
    try:
        return _pr()._in_app() or bool(session.get("px_app"))
    except Exception:
        return False


@google_login_bp.app_context_processor
def _google_login_ctx():
    def google_login_on():
        """Show the Google buttons: set up, and not inside the iPhone or Android app."""
        try:
            return GL.configured() and not _in_app()
        except Exception:
            return False

    def google_identity_here():
        try:
            if session.get("team_member_id"):
                return GL.identity_for(team_member_id=session["team_member_id"])
            if session.get("customer_id"):
                return GL.identity_for(customer_id=session["customer_id"])
        except Exception:
            return None
        return None

    def signed_up_with_google(customer_id):
        try:
            return int(customer_id) in GL.made_with_google([customer_id])
        except Exception:
            return False
    def has_password_here():
        try:
            kind, me = _me()
            return bool(me) and GL.has_password(me.get("password_hash"))
        except Exception:
            return True

    def ms_login_on():
        """Show the Microsoft buttons: set up, and not inside the iPhone or Android app."""
        try:
            return GL.configured("microsoft") and not _in_app()
        except Exception:
            return False

    def login_identities_here():
        """{provider: identity} for who is logged in (Settings › Security › Sign-in methods)."""
        try:
            if session.get("team_member_id"):
                return GL.identities_for(team_member_id=session["team_member_id"])
            if session.get("customer_id"):
                return GL.identities_for(customer_id=session["customer_id"])
        except Exception:
            pass
        return {}

    def signed_up_with(customer_id):
        """'Google' / 'Microsoft' when the account was made with that button, else ''."""
        try:
            return GL.PROVIDERS.get(GL.made_with([customer_id]).get(int(customer_id)), "")
        except Exception:
            return ""
    return {"google_login_on": google_login_on, "google_identity_here": google_identity_here,
            "signed_up_with_google": signed_up_with_google, "has_password_here": has_password_here,
            "ms_login_on": ms_login_on, "login_identities_here": login_identities_here,
            "signed_up_with": signed_up_with}


# ── logging people in ───────────────────────────────────────────────────────

def _log_in_staff(tm: dict, nxt=None):
    """The same session today's Log in sets for a team member (portal_routes.login)."""
    P = _pr()
    conn = get_db_connection(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute("SELECT id FROM customers WHERE tenant_id=%s ORDER BY id ASC LIMIT 1", (int(tm["tenant_id"]),))
        owner = cur.fetchone()
        if owner:
            cur.execute("UPDATE team_members SET last_login_at=NOW() WHERE id=%s", (int(tm["id"]),))
            conn.commit()
    finally:
        cur.close(); conn.close()
    if not owner:
        flash("This account isn't fully set up yet. Contact your business owner.", "danger")
        return redirect(url_for("portal.login"))
    session.clear()
    session["portal_logged_in"] = True
    session["customer_id"] = int(owner["id"])
    session["team_member_id"] = int(tm["id"])
    session["team_member_name"] = tm["name"]
    session["team_member_email"] = tm["email"]
    role_id = tm.get("role_id")
    session["team_member_role_id"] = role_id
    role = P._get_role(int(role_id), int(tm["tenant_id"])) if role_id else None
    session["team_member_permissions"] = role["permissions"] if role else {}
    home = P._staff_home_endpoint()
    return redirect(nxt or (url_for(home) if home else url_for("portal.my_inbox")))


def _log_in_owner(c: dict, google_email: str, nxt=None):
    P = _pr()
    if not int(c.get("is_active") or 0):
        flash("Your account has been disabled. Contact support.", "danger")
        return redirect(url_for("portal.login"))
    if not c.get("email_verified") and (c.get("email") or "").lower() == google_email.lower():
        # Google has just confirmed this same email.
        conn = get_db_connection(); cur = conn.cursor()
        try:
            cur.execute("UPDATE customers SET email_verified=TRUE, verify_token=NULL WHERE id=%s", (int(c["id"]),))
            cur.execute("UPDATE tenants SET status='active' WHERE id=%s AND status='pending'", (c.get("tenant_id"),))
            conn.commit()
        finally:
            cur.close(); conn.close()
        c = dict(c, email_verified=True)
    need = P._confirm_needed(c)
    if need:
        return P._hold_login(c, *need, nxt=nxt, flow="login")
    P._log_in_owner(int(c["id"]))
    return redirect(nxt or url_for("portal.dashboard"))


def _row(table: str, row_id: int):
    conn = get_db_connection(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute(f"SELECT * FROM {table} WHERE id=%s", (int(row_id),))
        return cur.fetchone()
    finally:
        cur.close(); conn.close()


# ── Google ──────────────────────────────────────────────────────────────────

def _name(provider: str) -> str:
    return GL.PROVIDERS.get(provider, "Google")


@google_login_bp.route("/login/google", methods=["GET"])
@public_route
def start():
    return _start("google")


@google_login_bp.route("/login/microsoft", methods=["GET"])
@public_route
def ms_start():
    return _start("microsoft")


def _start(provider: str):
    if not GL.configured(provider):
        flash(f"{_name(provider)} sign-in isn't available yet.", "warning")
        return redirect(url_for("portal.login"))
    state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    session["gl_state"], session["gl_nonce"], session["gl_provider"] = state, nonce, provider
    session["gl_intent"] = "signup" if request.args.get("intent") == "signup" else "login"
    session["gl_next"] = _pr()._safe_next(request.args.get("next")) or ""
    ref = (request.args.get("ref") or "").strip().lower()[:30]
    if ref:
        session["gl_ref"] = ref
    return redirect(GL.ms_auth_url(state, nonce) if provider == "microsoft" else GL.auth_url(state, nonce))


@google_login_bp.route("/login/google/callback", methods=["GET"])
@public_route
def callback():
    return _callback("google")


@google_login_bp.route("/login/microsoft/callback", methods=["GET"])
@public_route
def ms_callback():
    return _callback("microsoft")


def _callback(provider: str):
    N = _name(provider)
    intent = session.pop("gl_intent", "login")
    nxt = session.pop("gl_next", "") or None
    back = url_for("portal.register") if intent == "signup" else url_for("portal.login")
    expected, nonce = session.pop("gl_state", None), session.pop("gl_nonce", None)
    started = session.pop("gl_provider", "google")
    if not expected or request.args.get("state") != expected or started != provider:
        flash(f"That {N} sign-in had expired. Please press the {N} button again.", "warning")
        return redirect(back)
    if request.args.get("error"):
        if request.args.get("error") != "access_denied":
            print(f"⚠️ {provider} sign-in error:", request.args.get("error"), (request.args.get("error_description") or "")[:200])
            flash(f"{N} didn't sign you in. Please try again.", "danger")
        return redirect(back)
    try:
        code = request.args.get("code", "")
        person = GL.ms_person_from_code(code, nonce) if provider == "microsoft" else GL.person_from_code(code, nonce)
    except GL.GLError as e:
        flash(str(e), "danger")
        return redirect(back)

    ident = GL.identity(person["sub"], provider)
    if ident:                                             # already connected: log straight in
        if ident.get("team_member_id"):
            tm = _row("team_members", ident["team_member_id"])
            if tm and tm.get("is_active"):
                GL.touch(ident["id"])
                return _log_in_staff(tm, nxt)
        elif ident.get("customer_id"):
            c = _row("customers", ident["customer_id"])
            if c:
                GL.touch(ident["id"])
                return _log_in_owner(c, person["email"], nxt)
        GL.remove(customer_id=ident.get("customer_id"), team_member_id=ident.get("team_member_id"), provider=provider)

    kind, row = GL.login_for_email(person["email"])
    if kind and GL.provider_owns_mailbox(provider, person):
        # 21 Dec (Gmail) / 22 Dec (personal Microsoft mailboxes), owner: the provider runs
        # this mailbox itself, so its confirmation is enough: connect straight away.
        if kind == "owner":
            GL.connect(person, customer_id=row["id"], provider=provider)
        else:
            GL.connect(person, team_member_id=row["id"], provider=provider)
        _notify_connected(row["email"], row.get("first_name") if kind == "owner" else (row.get("name") or "").split(" ")[0],
                          person["email"], provider)
        resp = _log_in_owner(row, person["email"], nxt) if kind == "owner" else _log_in_staff(row, nxt)
        flash(f"{N} is now connected to your PhiXtra login. Next time, just press \u201cLog in with {N}\u201d.", "success")
        return resp
    if kind:                                              # a company address with a PhiXtra login: ask once
        session["gl_link"] = {"sub": person["sub"], "email": person["email"], "kind": kind, "id": int(row["id"]),
                              "provider": provider,
                              "until": (_now() + timedelta(minutes=30)).isoformat(), "next": nxt or ""}
        session.pop("gl_code", None)
        return redirect(url_for("glogin.connect_existing", provider=provider))

    keep = session.get("gl_signup") or {}
    session["gl_signup"] = {"sub": person["sub"], "email": person["email"], "first": person["first"],
                            "last": person["last"], "name": person["name"], "provider": provider,
                            "until": (_now() + timedelta(hours=PENDING_HOURS)).isoformat(),
                            "answers": keep.get("answers") if keep.get("sub") == person["sub"] else {}}
    if intent == "login":
        flash(f"There's no PhiXtra account for {person['email']} yet. Answer three quick questions to start your "
              "free trial, or go back to log in with another account.", "info")
    return redirect(url_for("glogin.finish", provider=provider))


def _pending(key):
    p = session.get(key)
    if not p:
        return None
    try:
        if datetime.fromisoformat(p["until"]) < _now():
            session.pop(key, None)
            return None
    except Exception:
        session.pop(key, None)
        return None
    return p


# ── Finish your sign-up ─────────────────────────────────────────────────────

@google_login_bp.route("/register/google", methods=["GET", "POST"], defaults={"provider": "google"})
@google_login_bp.route("/register/microsoft", methods=["GET", "POST"], defaults={"provider": "microsoft"})
@public_route
def finish(provider="google"):
    P = _pr()
    p = _pending("gl_signup")
    if p:
        provider = p.get("provider") or "google"
    N = _name(provider)
    if not p:
        flash(f"Please press \u201cSign up with {N}\u201d again.", "warning")
        return redirect(url_for("portal.register"))
    if request.method == "GET":
        if request.args.get("not_me"):
            session.pop("gl_signup", None)
            return redirect(url_for("portal.register"))
        return render_template("portal/google_finish.html", p=p, a=p.get("answers") or {}, prov=provider, prov_name=N,
                               hear_about_us_options=P.HEAR_ABOUT_US_OPTIONS)

    f = request.form
    a = {"business_name": (f.get("business_name") or "").strip()[:200],
         "business_based": (f.get("business_based") or "").strip().upper()[:2],
         "website": (f.get("website") or "").strip()[:200],
         "hear_about_us": (f.get("hear_about_us") or "").strip().lower()[:50]}
    p["answers"] = a
    session["gl_signup"] = p
    problem = ("Business name is required." if not a["business_name"]
               else "Please choose where your business is based." if a["business_based"] not in P._pn.SUPPORTED_REGIONS
               else "Please tell us how you heard about us." if a["hear_about_us"] not in dict(P.HEAR_ABOUT_US_OPTIONS)
               else "")
    if problem:
        flash(problem, "danger")
        return redirect(url_for("glogin.finish", provider=provider))
    ip = request.headers.get("X-Forwarded-For", request.remote_addr).split(",")[0].strip()
    if not P._reg_rate_ok(ip):
        flash("Too many attempts. Try later.", "danger")
        return redirect(url_for("glogin.finish", provider=provider))
    if GL.identity(p["sub"], provider) or GL.login_for_email(p["email"])[0]:
        session.pop("gl_signup", None)
        flash(f"This {N} account already has a PhiXtra login. Press \u201cLog in with {N}\u201d.", "info")
        return redirect(url_for("portal.login"))
    site = a["website"].replace("https://", "").replace("http://", "").strip("/").lower() or None
    res = P._register_web_merchant(
        first_name=p["first"], last_name=p["last"] or "-", email=p["email"], password="", phone_number=None,
        tenant_domain=site, hear_about_us=a["hear_about_us"], ref_code=session.pop("gl_ref", "") or "",
        business_country=a["business_based"], signup_channel="both", business_name=a["business_name"],
        website_platform=None, selling_currency=P._selling_currency.default_for_country(a["business_based"]),
        pw_hash=GL.NO_PASSWORD, confirmed=True)
    if not isinstance(res, dict) or not res.get("ok"):
        if isinstance(res, dict) and res.get("reason") == "domain_taken":
            flash("This website already has a PhiXtra account. Leave the website out, or contact "
                  "support@phixtra.com if you need access.", "warning")
            return redirect(url_for("glogin.finish", provider=provider))
        flash("An account with that email already exists. Please log in.", "warning")
        return redirect(url_for("portal.login"))
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute("SELECT id FROM customers WHERE tenant_id=%s ORDER BY id LIMIT 1", (int(res["tenant_id"]),))
        cid = int(cur.fetchone()[0])
    finally:
        cur.close(); conn.close()
    GL.connect({"sub": p["sub"], "email": p["email"]}, customer_id=cid, made_account=True, provider=provider)
    session.pop("gl_signup", None)
    try:                                                  # 14-day trial from the start, as today's sign-up
        P._start_wa_ai_trial(int(res["tenant_id"]))
    except Exception as e:
        print(f"⚠️ {provider} sign-up trial:", e)
    P._send_welcome_after_confirm(cid)
    P._log_in_owner(cid)
    flash(f"Welcome to PhiXtra! You're signed up with {N}.", "success")
    return redirect(url_for("portal.dashboard"))


# ── This email already has a PhiXtra login: password once ───────────────────

def _notify_connected(email: str, first: str, google_email: str, provider: str = "google"):
    N = _name(provider)
    when = datetime.now(timezone.utc).strftime("%-d %b %Y at %H:%M UTC")
    import html as _h
    send_email(email, f"{N} was connected to your PhiXtra login",
               f"""<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.6;color:#111E2D">
<p>Hi {_h.escape(first or 'there')},</p>
<p>{N} ({_h.escape(google_email)}) was connected to your PhiXtra login on {when}. You can now log in with
the \u201cLog in with {N}\u201d button.</p>
<p>Not you? Remove it in Settings \u203a Security and change your password.</p></div>""",
               text_body=f"{N} ({google_email}) was connected to your PhiXtra login on {when}. "
                         "Not you? Remove it in Settings › Security and change your password.")


@google_login_bp.route("/login/google/connect", methods=["GET", "POST"], defaults={"provider": "google"})
@google_login_bp.route("/login/microsoft/connect", methods=["GET", "POST"], defaults={"provider": "microsoft"})
@public_route
def connect_existing(provider="google"):
    import login_guard
    p = _pending("gl_link")
    if p:
        provider = p.get("provider") or "google"
    N = _name(provider)
    here = url_for("glogin.connect_existing", provider=provider)
    if not p:
        flash(f"Please press the {N} button again.", "warning")
        return redirect(url_for("portal.login"))
    table = "customers" if p["kind"] == "owner" else "team_members"
    row = _row(table, p["id"])
    if not row:
        session.pop("gl_link", None)
        return redirect(url_for("portal.login"))
    can_pw = GL.has_password(row.get("password_hash"))
    if request.method == "GET":
        biz = ""
        try:
            conn = get_db_connection(); cur = conn.cursor()
            cur.execute("SELECT name FROM tenants WHERE id=%s", (row["tenant_id"],))
            t = cur.fetchone(); biz = (t[0] if t else "") or ""
            cur.close(); conn.close()
        except Exception:
            pass
        return render_template("portal/google_connect.html", p=p, biz=biz, can_pw=can_pw, prov=provider, prov_name=N,
                               code_sent=bool(session.get("gl_code")))

    act = request.form.get("act") or "password"
    if act == "send_code":
        code = GL.new_code()
        session["gl_code"] = {"h": hashlib.sha256((code + p["sub"]).encode()).hexdigest(), "until": GL.code_expires(), "tries": 0}
        send_email(p["email"], f"Your PhiXtra code: {code}",
                   f"""<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.6;color:#111E2D">
<p>Your code to connect {N} to your PhiXtra login is:</p>
<p style="font-size:28px;font-weight:700;letter-spacing:6px;color:#0B1D40;margin:14px 0">{code}</p>
<p>It works for 10 minutes. If you didn't try to log in to PhiXtra, ignore this email.</p></div>""",
                   text_body=f"Your code to connect {N} to your PhiXtra login is {code}. It works for 10 minutes.")
        flash(f"We've emailed a 6-digit code to {p['email']}.", "success")
        return redirect(here)

    ok = False
    if act == "code":
        gc = session.get("gl_code") or {}
        code = (request.form.get("code") or "").strip()
        if not gc or datetime.fromisoformat(gc["until"]) < _now() or int(gc.get("tries") or 0) >= 5:
            session.pop("gl_code", None)
            flash("That code has expired. Press \u201cEmail me a code\u201d again.", "warning")
            return redirect(here)
        ok = hashlib.sha256((code + p["sub"]).encode()).hexdigest() == gc["h"]
        if not ok:
            gc["tries"] = int(gc.get("tries") or 0) + 1
            session["gl_code"] = gc
            flash("That code isn't right. Please check the email and try again.", "danger")
            return redirect(here)
    else:
        if login_guard.paused("portal", p["email"]):
            flash(login_guard.MSG_PAUSED, "danger")
            return redirect(here)
        ok = can_pw and verify_password((request.form.get("password") or "").strip(), row.get("password_hash") or "")
        if not ok:
            login_guard.failed("portal", p["email"])
            flash(f"That isn't your PhiXtra password. Use the password you log in to PhiXtra with, not your {N} password, or press \u201cEmail me a code instead\u201d.", "danger")
            return redirect(here)
        login_guard.cleared("portal", p["email"])

    session.pop("gl_link", None); session.pop("gl_code", None)
    link = {"sub": p["sub"], "email": p["email"], "provider": provider}
    nxt = p.get("next") or None
    # Two-step login (27 Dec 2026): a password alone can't connect a new way to log in.
    import two_step_routes
    held = two_step_routes.gate(p["kind"], row, nxt, connect=link) if row.get("is_active") else None
    return held or finish_connect(p["kind"], row, link, nxt)


def finish_connect(kind, row, link, nxt=None):
    """Connect the Google / Microsoft account to this PhiXtra login and log in."""
    provider = link["provider"]
    N = _name(provider)
    person = {"sub": link["sub"], "email": link["email"]}
    if kind == "owner":
        GL.connect(person, customer_id=row["id"], provider=provider)
        _notify_connected(row["email"], row.get("first_name"), person["email"], provider)
        resp = _log_in_owner(row, person["email"], nxt)
    else:
        GL.connect(person, team_member_id=row["id"], provider=provider)
        _notify_connected(row["email"], (row.get("name") or "").split(" ")[0], person["email"], provider)
        resp = _log_in_staff(row, nxt)
    flash(f"{N} is now connected to your PhiXtra login. Next time, just press \u201cLog in with {N}\u201d.", "success")
    return resp


# ── Settings › Security › Sign-in methods ───────────────────────────────────

def _me():
    """('staff', team_members row) or ('owner', customers row) for who is logged in."""
    if session.get("team_member_id"):
        return "staff", _row("team_members", session["team_member_id"])
    return "owner", _row("customers", session.get("customer_id"))


@google_login_bp.route("/settings/google/remove", methods=["POST"], defaults={"provider": "google"})
@google_login_bp.route("/settings/microsoft/remove", methods=["POST"], defaults={"provider": "microsoft"})
@any_team_member
def settings_remove(provider="google"):
    N = _name(provider)
    r = _pr()._require_login()
    if r:
        return r
    kind, me = _me()
    if not me:
        return redirect(url_for("portal.settings"))
    ids = GL.identities_for(customer_id=None if kind == "staff" else me["id"],
                            team_member_id=me["id"] if kind == "staff" else None)
    others = [GL.PROVIDERS[k] for k in ids if k != provider and k in GL.PROVIDERS]
    pw = GL.has_password(me.get("password_hash"))
    if not pw and not others:                             # never remove the last way to log in
        flash(f"Set a password first, so you can still log in after {N} is removed.", "warning")
        return redirect(url_for("portal.settings") + "#security")
    GL.remove(customer_id=None if kind == "staff" else me["id"], team_member_id=me["id"] if kind == "staff" else None,
              provider=provider)
    left = " or ".join((["your email and password"] if pw else []) + others)
    try:
        send_email(me["email"], f"{N} was removed from your PhiXtra login",
                   f"<p>{N} was removed from your PhiXtra login. You now log in with {left}.</p>"
                   "<p>Not you? Change your password and contact support@phixtra.com.</p>",
                   text_body=f"{N} was removed from your PhiXtra login. Not you? Change your password.")
    except Exception as e:
        print(f"⚠️ {provider} removed email:", e)
    flash(f"{N} removed. You now log in with {left}.", "success")
    return redirect(url_for("portal.settings") + "#security")


@google_login_bp.route("/settings/google/set-password", methods=["POST"])
@owner_only
def settings_set_password():
    r = _pr()._require_login()
    if r:
        return r
    kind, me = _me()
    if kind != "owner" or not me:
        return redirect(url_for("portal.settings"))
    token = make_token(24)
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute("UPDATE customers SET reset_token=%s, reset_expires_at=%s WHERE id=%s",
                    (token, _now() + timedelta(hours=2), int(me["id"])))
        conn.commit()
    finally:
        cur.close(); conn.close()
    _pr()._send_reset_email(me["email"], token, me.get("first_name") or "there")
    flash(f"We've emailed a link to {me['email']} to set your password. It works for 2 hours.", "success")
    return redirect(url_for("portal.settings") + "#security")
