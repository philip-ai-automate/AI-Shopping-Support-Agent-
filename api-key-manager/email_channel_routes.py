"""
email_channel_routes.py — Channels › Email (Microsoft 365) pages and the
Inbox's Email actions (6 Dec 2026, mock-up board 10). Logic: email_channel.py.

  GET  /channels/email                      the page (connect / set up / connected)
  POST /channels/email/connect              off to Microsoft (optional shared mailbox address)
       /integrations/microsoft/callback     back from Microsoft → finish_connect() (mailbox_routes)
  POST /channels/email/reply-mode           "How should your AI Agent reply?" (saves itself)
  GET  /channels/email/status               test email arrived? replies waiting?
  POST /channels/email/done                 set-up finished
  POST /channels/email/disconnect           stop reading the mailbox (emails stay)
  POST /inbox/email/<id>/send               send the AI Agent's reply (as edited) → next to approve
  POST /inbox/email/<id>/reply              the team's own reply (AI Agent stops on the thread)
  POST /inbox/email/<id>/takeover           AI Agent stops on the thread
"""
import re
import secrets

from flask import Blueprint, flash, jsonify, redirect, render_template, request, session, url_for

import email_channel as E
import outlook_mail as M
from feature_access import team_feature
from portal_routes import (
    _current_actor, _customer_id, _decrypt_key, _encrypt_key, _get_customer, _inbox_can_see,
    _inject_granted_features, _require_login, _require_plan_sub_feature, _require_team_permission,
    _team_member_has_permission,
)

VIEW, MANAGE, DELETE = "channels.email_view", "channels.email_manage", "channels.email_delete"
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")

email_channel_bp = Blueprint("email_channel", __name__)
email_channel_bp.context_processor(_inject_granted_features)


def _guard(key: str):
    r = _require_login()
    if r:
        return None, None, r
    customer = _get_customer(_customer_id())
    # Every plan has the Email channel (7 Dec 2026: channels are never gated).
    # The three keys stay as Roles ticks: which staff may open, connect, disconnect.
    r = _require_team_permission(key)
    if r:
        return None, None, r
    return customer, int(customer["tenant_id"]), None


def _can_see(tenant_id):
    return lambda key, email: _inbox_can_see(tenant_id, key, (), [email])


@email_channel_bp.route("/channels/email")
@team_feature(VIEW)
def page():
    customer, tenant_id, r = _guard(VIEW)
    if r:
        return r
    if request.args.get("status"):                      # its status page (28 Dec 2026, conn_status.py)
        import conn_status
        return conn_status.page(customer, tenant_id, "email")
    ch = E.get_channel(tenant_id)
    if ch and ch["status"] == "disconnected":
        ch = None
    waiting = E.waiting_counts(tenant_id, _can_see(tenant_id)) if ch else {}
    scopes = session.get("email_ch_scopes") or E.SCOPES_OWN
    return render_template(
        "portal/channels_email.html", customer=customer, ch=ch, waiting=waiting,
        needs_consent=bool(session.get("email_ch_consent")),
        it_link=M.admin_consent_url(scopes) if M.configured() else "",
        ai_state=E._ai_state(tenant_id),
        can_manage=_team_member_has_permission(MANAGE), can_delete=_team_member_has_permission(DELETE),
        shared_typed=session.get("email_ch_shared") or "",
        last_ago=_ago(ch["last_customer_at"]) if ch else "",
        all_channels=E.channels(tenant_id),
    )


def _ago(t) -> str:
    if not t:
        return ""
    from datetime import datetime, timezone
    mins = max(int((datetime.now(timezone.utc) - t).total_seconds() // 60), 0)
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins} min ago"
    if mins < 60 * 24:
        return f"{mins // 60} h ago"
    return f"{mins // (60 * 24)} days ago"


@email_channel_bp.route("/channels/email/connect", methods=["POST"])
@team_feature(MANAGE)
def connect():
    customer, tenant_id, r = _guard(MANAGE)
    if r:
        return r
    if not M.configured() or M.secret_expired():
        flash("The Microsoft connection isn't available right now. Please try again later.", "warning")
        return redirect(url_for("email_channel.page"))
    shared = (request.form.get("shared_address") or "").strip().lower()
    if shared and not _EMAIL_RE.match(shared):
        flash("That shared mailbox address doesn't look right. Check it and press Connect again.", "warning")
        return redirect(url_for("email_channel.page"))
    if not shared and request.form.get("use_saved_shared"):
        ch = E.get_channel(tenant_id)
        if ch and ch.get("shared"):
            shared = ch["email"]      # Reconnect keeps the same shared mailbox
    scopes = E.SCOPES_SHARED if shared else E.SCOPES_OWN
    state = secrets.token_urlsafe(24)
    session["ms_oauth_state"] = state
    session["ms_oauth_purpose"] = "email_channel"
    session["ms_oauth_scopes"] = scopes
    session["email_ch_scopes"] = scopes
    session["email_ch_shared"] = shared
    return redirect(M.auth_url(state, scopes))


def finish_connect():
    """Back from Microsoft (called by mailbox_routes.callback)."""
    session.pop("ms_oauth_purpose", None)
    customer, tenant_id, r = _guard(MANAGE)
    if r:
        return r
    expected = session.pop("ms_oauth_state", None)
    scopes = session.pop("ms_oauth_scopes", None) or E.SCOPES_OWN
    shared = session.get("email_ch_shared") or ""
    if not expected or request.args.get("state") != expected:
        flash("That sign-in link had expired. Please press Connect again.", "warning")
        return redirect(url_for("email_channel.page"))
    if request.args.get("error"):
        desc = request.args.get("error_description", "")
        if (request.args.get("error") == "consent_required" or "AADSTS65001" in desc or "AADSTS90094" in desc
                or "AADSTS90008" in desc or "admin" in desc.lower()):
            session["email_ch_consent"] = True
            flash("Your company's IT needs to approve AI Sales Agent first. Send them the link below.", "warning")
        elif request.args.get("error") == "access_denied":
            flash("Microsoft sign-in was cancelled. Nothing was connected.", "warning")
        else:
            flash("Microsoft didn't connect the mailbox: " + (desc.splitlines()[0][:200] if desc else request.args.get("error")), "danger")
        return redirect(url_for("email_channel.page"))
    who = {}
    try:
        tok = M.exchange_code(request.args.get("code", ""), scopes)
        who = M.me(tok["access_token"])
        # 10 Dec 2026: their own address typed in the shared box = their own email.
        if shared and shared == (who.get("email") or "").strip().lower():
            shared = ""
            session["email_ch_shared"] = ""
        mailbox = shared or who["email"]
        E.check_mailbox_access(tok["access_token"], mailbox, bool(shared))
    except M.GraphError as e:
        if e.code == "consent":
            session["email_ch_consent"] = True
        elif shared and e.code in ("reconnect", "gone", "denied"):
            flash(f"You typed {shared} in the shared mailbox box, but signed in as {who.get('email') or 'another account'}, "
                  f"and that account can't open {shared}. To connect your own email, empty the shared mailbox box and "
                  f"press Connect again. To connect {shared} as a shared mailbox, your IT needs to give your account "
                  f"access to it in Outlook first.", "danger")
        else:
            flash(str(e), "danger")
        return redirect(url_for("email_channel.page"))
    actor = _current_actor(customer)
    other = E.used_by_other(tenant_id, mailbox, actor["key"])
    if other:
        flash(f"{mailbox} is already connected by {other}. Each email can be connected once.", "warning")
        return redirect(url_for("email_channel.page"))
    E.save_connection(tenant_id, who, mailbox, bool(shared), tok, scopes,
                      actor["label"], _encrypt_key, actor["key"])
    session.pop("email_ch_consent", None)
    session.pop("email_ch_shared", None)
    return redirect(url_for("email_channel.page"))


@email_channel_bp.route("/channels/email/reply-mode", methods=["POST"])
@team_feature(MANAGE)
def reply_mode():
    customer, tenant_id, r = _guard(MANAGE)
    if r:
        return jsonify({"ok": False, "error": "You can't change this."}), 403
    mode = (request.form.get("mode") or (request.get_json(silent=True) or {}).get("mode") or "").strip()
    if not E.set_reply_mode(tenant_id, mode):
        return jsonify({"ok": False, "error": "Couldn't save. Please try again."}), 400
    return jsonify({"ok": True, "mode": mode})


@email_channel_bp.route("/channels/email/status")
@team_feature(VIEW)
def status():
    customer, tenant_id, r = _guard(VIEW)
    if r:
        return jsonify({"ok": False}), 403
    ch = E.get_channel(tenant_id)
    if not ch:
        return jsonify({"ok": False})
    return jsonify({"ok": True, "test_received": bool(ch["test_received_at"]), "status": ch["status"],
                    "waiting": E.waiting_counts(tenant_id, _can_see(tenant_id))})


@email_channel_bp.route("/channels/email/done", methods=["POST"])
@team_feature(MANAGE)
def done():
    customer, tenant_id, r = _guard(MANAGE)
    if r:
        return r
    E.finish_setup(tenant_id)
    return redirect(url_for("email_channel.page"))


@email_channel_bp.route("/channels/email/disconnect", methods=["POST"])
@team_feature(DELETE)
def disconnect():
    customer, tenant_id, r = _guard(DELETE)
    if r:
        return r
    E.disconnect(tenant_id)
    flash("Email is disconnected. Emails already in your Inbox stay.", "success")
    return redirect(url_for("email_channel.page"))


# ── Inbox actions ───────────────────────────────────────────────────────────

def _inbox_guard(thread_id: int, key: str):
    r = _require_login()
    if r:
        return None, None, None, r
    if not _team_member_has_permission(key):
        return None, None, None, ("forbidden", 403)
    customer = _get_customer(_customer_id())
    tenant_id = int(customer["tenant_id"])
    th = E.thread(tenant_id, thread_id)
    if not th or not _inbox_can_see(tenant_id, f"{E.KEY_PREFIX}{thread_id}", (), [th["customer_email"]]):
        return None, None, None, ("Not found", 404)
    return customer, tenant_id, th, None


@email_channel_bp.route("/inbox/email/<int:thread_id>/send", methods=["POST"])
@team_feature("inbox.reply")
def inbox_send(thread_id: int):
    customer, tenant_id, th, r = _inbox_guard(thread_id, "inbox.reply")
    if r:
        return r
    reply_id = request.form.get("reply_id", type=int)
    ok, msg = E.team_send(tenant_id, thread_id, request.form.get("body"), _current_actor(customer)["label"], reply_id)
    flash(msg, "success" if ok else "danger")
    if ok and request.form.get("filter") == "approve":
        nxt = E.next_to_approve(tenant_id, thread_id, _can_see(tenant_id))
        if nxt:
            return redirect(url_for("portal.my_inbox", phone=nxt, em="approve"))
    return redirect(url_for("portal.my_inbox", phone=f"{E.KEY_PREFIX}{thread_id}",
                            em=request.form.get("filter") or None))


@email_channel_bp.route("/inbox/email/<int:thread_id>/reply", methods=["POST"])
@team_feature("inbox.reply")
def inbox_reply(thread_id: int):
    customer, tenant_id, th, r = _inbox_guard(thread_id, "inbox.reply")
    if r:
        return r
    ok, msg = E.team_send(tenant_id, thread_id, request.form.get("body"), _current_actor(customer)["label"])
    flash(msg, "success" if ok else "danger")
    return redirect(url_for("portal.my_inbox", phone=f"{E.KEY_PREFIX}{thread_id}", em=request.form.get("filter") or None))


@email_channel_bp.route("/inbox/email/<int:thread_id>/takeover", methods=["POST"])
@team_feature("inbox.takeover")
def inbox_takeover(thread_id: int):
    customer, tenant_id, th, r = _inbox_guard(thread_id, "inbox.takeover")
    if r:
        return r
    E.stop_ai(tenant_id, thread_id, _current_actor(customer)["label"])
    flash("You've taken over this email. Your AI Agent won't reply in this thread.", "success")
    return redirect(url_for("portal.my_inbox", phone=f"{E.KEY_PREFIX}{thread_id}", em=request.form.get("filter") or None))


@email_channel_bp.route("/quotations/requests/<int:request_id>/files/<token>")
@team_feature("leads.page")
def request_file(request_id: int, token: str):
    """An attachment of the email a request to quote came from. Same people
    who can open the request (Quotations access + the request's scope)."""
    r = _require_login()
    if r:
        return r
    r = _require_team_permission("leads.page")
    if r:
        return r
    from portal_routes import _quotes_guard, _quotes_scope, _inbox_file_response
    import inbox_attach
    import quote_requests as qr
    customer, tenant_id, err = _quotes_guard()
    if err:
        return err
    if not qr.get(tenant_id, request_id, _quotes_scope(customer)):
        return ("Not found", 404)
    if token not in {f["token"] for f in E.request_files(tenant_id, request_id)}:
        return ("Not found", 404)
    row = inbox_attach.get(token)
    if not row or int(row["tenant_id"]) != tenant_id:
        return ("Not found", 404)
    return _inbox_file_response(row, public=False)
