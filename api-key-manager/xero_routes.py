"""
xero_routes.py — Integration › Xero (10 Nov 2026). See xero_link.py.

  GET  /integrations/xero                     the page (connect / status / settings)
  GET  /integrations/xero/connect             off to Xero sign-in
  GET  /integrations/xero/callback            back from Xero
  POST /integrations/xero/go-live             the items are checked: they become the products (28 Dec 2026, as HubSpot)
  GET, POST /integrations/xero/settings       Xero settings (organisation, where quotes are made, sales account,
                                              default tax rate, quote branding)
  POST /integrations/xero/disconnect          disconnect (also removed at Xero)
  POST /integrations/xero/products-off        back to the products used before Xero (23 Dec 2026)
  POST /integrations/xero/read-now            Sync products now (20 Dec 2026, as HubSpot)
  GET  /integrations/xero/sync/status         progress of that sync, for the bar
  POST /quotations/requests/<id>/xero-invoice accepted quotation → accepted Xero quote (Milestone 2, 25 Nov 2026;
                                              was a draft invoice)
  POST /quotations/requests/<id>/xero-quote/draft     M5: the AI Agent's draft quote in Xero, now
  POST /quotations/requests/<id>/xero-quote/whatsapp  M5: the Xero quote to the buyer on WhatsApp (Xero's PDF)
  POST /quotations/requests/<id>/xero-quote/confirm   M5: the buyer said yes → Accepted in Xero, then Won
  POST /public/xero/webhook                   Xero tells PhiXtra an invoice changed (signed)
"""
import json
import secrets
import threading

from flask import Blueprint, flash, jsonify, redirect, render_template, request, session, url_for

import quote_requests as qr
import xero_items as XI
import xero_link as X
from feature_access import public_route, team_feature
from portal_routes import (
    _current_actor, _customer_id, _get_customer, _inject_granted_features, _quotes_guard, _quotes_scope,
    _require_login, _require_team_permission, _team_member_has_permission,
)

xero_bp = Blueprint("xero", __name__)
xero_bp.context_processor(_inject_granted_features)
# Quotes made in Xero (Milestone 3): the 2-minute watcher. One per worker, but an
# advisory lock lets only one run at a time (same as Sage's checker).
X.start()


def _guard():
    """(customer, tenant_id, None) for people who may manage Integration, B2B plans only."""
    r = _require_login()
    if r:
        return None, None, r
    r = _require_team_permission("channels.page")
    if r:
        return None, None, r
    customer = _get_customer(_customer_id())
    tenant_id = int(customer["tenant_id"])
    if not qr.allowed(tenant_id):
        flash("Xero is part of the AI Sales Agent for B2B plan.", "warning")
        return None, None, redirect(url_for("hubspot.integrations_page"))
    return customer, tenant_id, None


@xero_bp.app_context_processor
def _xero_card():
    def xero_card():
        """For the Integration page card (None when not on a B2B plan)."""
        try:
            cust = _get_customer(_customer_id())
            if not cust or not qr.allowed(int(cust["tenant_id"])):
                return None
            link = X.link_for(int(cust["tenant_id"]))
            return {"link": link if link and link["status"] != "disconnected" else None}
        except Exception:
            return None

    return {"xero_card": xero_card}


@xero_bp.route("/integrations/xero", methods=["GET"])
@team_feature("channels.page")
def page():
    customer, tenant_id, err = _guard()
    if err:
        return err
    if request.args.get("status"):                      # its status page (conn_status.py)
        import conn_status
        return conn_status.page(customer, tenant_id, "xero")
    link = X.link_for(tenant_id)
    if link and link["status"] == "disconnected":
        link = None
    if request.args.get("edit") and link:               # links from before the settings had their own page
        return redirect(url_for("xero.settings_page"))
    if link:
        try:      # a connection made before 27 Nov 2026 fills in the software on Quotation settings
            qr.set_software(tenant_id, "xero", only_if_empty=True, by_label="Xero connection")
        except Exception as e:
            print("⚠️ xero page quotation settings:", e)
    kept = 0
    try:
        from portal_routes import _product_sources
        import product_hold
        ps, held = _product_sources(tenant_id), product_hold.held(tenant_id)
        kept = sum((ps.get(k) or 0) for k in ("list_products", "shop", "site")) + sum(held.values())
    except Exception as e:
        print("⚠️ xero page product sources:", e)
    return render_template("portal/xero.html", customer=customer, link=link, configured=X.configured(),
                           setup=XI.check(tenant_id, link), kept=kept,
                           portal_url="https://go.xero.com/" if link and link["status"] == "active" else "")


@xero_bp.route("/integrations/xero/go-live", methods=["POST"])
@team_feature("channels.page")
def go_live():
    """Check your items: confirmed. Xero becomes where the products live."""
    customer, tenant_id, err = _guard()
    if err:
        return err
    # Set up quotations, step 2, sends this form too and gets the person back there.
    here = url_for("portal.rfq_setup")
    after, again = [v if (v := request.form.get(k) or "").startswith(here + "?step=") else "" for k in ("next", "back")]
    if not X.link_for(tenant_id):
        return redirect(url_for("xero.page"))
    was = X.products_in_xero(tenant_id)
    try:
        XI.go_live(tenant_id, _current_actor(customer)["label"])
    except Exception as e:
        print(f"⚠️ xero go live {tenant_id}:", e)
        flash(f"{e if isinstance(e, X.XeroError) else 'Something went wrong.'} Nothing was changed.", "danger")
        return redirect(again + "&src=xero" if again else url_for("xero.page") + "#products")
    XI.start(tenant_id)                      # and what changed in Xero since the items were read
    if not was:
        flash("Your Xero items are live. PhiXtra follows every change you make in Xero by itself.", "success")
    return redirect(after or url_for("xero.page") + "#products")


@xero_bp.route("/integrations/xero/release-notes", methods=["GET"])
@team_feature("channels.page")
def release_note():
    """One-page release note for the Xero integration (7 Dec 2026)."""
    customer, tenant_id, err = _guard()
    if err:
        return err
    return render_template("portal/help/xero_release_note.html", customer=customer)


@xero_bp.route("/integrations/xero/connect", methods=["GET"])
@team_feature("channels.page")
def connect():
    customer, tenant_id, err = _guard()
    if err:
        return err
    try:
        from sage_routes import other_accounts as _other
        _o = _other(tenant_id, "xero")
        if _o:
            flash(f"{_o} is connected. PhiXtra works with one accounts package at a time: disconnect {_o} first.", "warning")
            return redirect(url_for("xero.page"))
    except Exception as e:
        print("⚠️ xero connect qbo check:", e)
    if not X.configured():
        flash("The Xero connection isn't available yet. PhiXtra is finishing its set-up.", "warning")
        return redirect(url_for("xero.page"))
    state = secrets.token_urlsafe(24)
    session["xero_state"] = state
    return redirect(X.auth_url(state))


@xero_bp.route("/integrations/xero/callback", methods=["GET"])
@team_feature("channels.page")
def callback():
    customer, tenant_id, err = _guard()
    if err:
        return err
    if not session.get("xero_state") or request.args.get("state") != session.pop("xero_state", None):
        flash("That Xero sign-in link had expired. Please press Connect again.", "warning")
        return redirect(url_for("xero.page"))
    if request.args.get("error"):
        flash("Xero sign-in was cancelled. Nothing was connected." if request.args.get("error") == "access_denied"
              else "Xero didn't connect: " + request.args.get("error", "")[:120], "warning")
        return redirect(url_for("xero.page"))
    try:
        tok = X.exchange_code(request.args.get("code", ""))
        orgs = X.connections(tok["access_token"])
    except X.XeroError as e:
        flash(str(e), "danger")
        return redirect(url_for("xero.page"))
    if not orgs:
        flash("No Xero organisation was chosen. Please connect again and tick your organisation.", "warning")
        return redirect(url_for("xero.page"))
    X.save_link(tenant_id, tok, orgs, _current_actor(customer)["label"])
    try:
        qr.set_software(tenant_id, "xero", by_label=_current_actor(customer)["label"])
    except Exception as e:
        print("⚠️ xero connect quotation settings:", e)
    XI.start(tenant_id)                      # the items are read at once (28 Dec 2026)
    link = X.link_for(tenant_id) or {}
    flash(f"Connected to Xero ({link.get('org_name') or 'your organisation'}). PhiXtra is reading your items now."
          + (" You gave access to more than one organisation: choose which one under Xero settings." if len(orgs) > 1 else ""), "success")
    return redirect(url_for("xero.page") + "#products")


@xero_bp.route("/integrations/xero/settings", methods=["GET"], endpoint="settings_page")
@team_feature("channels.page")
def settings_page():
    customer, tenant_id, err = _guard()
    if err:
        return err
    link = X.link_for(tenant_id)
    if not link or link["status"] != "active":
        return redirect(url_for("xero.page"))
    return render_template("portal/xero_settings.html", customer=customer, link=link, settings=link.get("settings") or {},
                           draft_in="xero" if qr.settings(tenant_id).get("draft_in") == "xero" else "phixtra",
                           lists=X.xero_lists(tenant_id))


@xero_bp.route("/integrations/xero/settings", methods=["POST"])
@team_feature("channels.page")
def settings():
    customer, tenant_id, err = _guard()
    if err:
        return err
    f = request.form
    link = X.link_for(tenant_id)
    if not link or link["status"] == "disconnected":
        return redirect(url_for("xero.page"))
    org_changed = bool(f.get("org")) and f.get("org") != link.get("xero_tenant_id")
    if org_changed:
        X.choose_org(tenant_id, f.get("org"))
    if f.get("draft_in") in ("phixtra", "xero"):
        # 22 Dec 2026 (user): where your AI Agent prepares the draft quote; kept in Quotations ›
        # Settings (draft_in), the one answer every job reads. Quotes are always made by the AI Agent.
        who = _current_actor(customer)["label"]
        qr.set_software(tenant_id, "xero", maker="phixtra", by_label=who)
        _qs = qr.settings(tenant_id)
        if f["draft_in"] == "xero" or _qs.get("draft_in") == "xero":
            if _qs.get("draft_in") != f["draft_in"]:
                qr.save_settings(tenant_id, dict(_qs, draft_in=f["draft_in"]), who)
    if org_changed:                          # its accounts, tax rates, branding and items: chosen and read again
        XI.start(tenant_id)
        flash("Organisation changed. PhiXtra is reading its items now. Choose its sales account, tax rate and branding below, and save.", "warning")
        return redirect(url_for("xero.settings_page"))
    X.save_settings(tenant_id, {**{k: f.get(k) for k in ("account_code", "tax_default", "branding_theme") if k in f}, "setup_done": True})
    flash("Xero settings saved. Changes apply to the next quote; anything already sent stays as it is.", "success")
    return redirect(url_for("xero.page"))


def _kept_back(tenant_id: int):
    try:
        import product_hold
        product_hold.release(tenant_id)
    except Exception as e:
        print(f"⚠️ xero products kept back {tenant_id}:", e)


@xero_bp.route("/integrations/xero/products-off", methods=["POST"])
@team_feature("channels.page")
def products_off():
    """My Products & Services: use the kept products again instead of the Xero items (23 Dec 2026)."""
    customer, tenant_id, err = _guard()
    if err:
        return err
    link = X.link_for(tenant_id)
    if link and (link.get("settings") or {}).get("products_from") == "xero":
        X.save_settings(tenant_id, {"products_from": ""})
        XI._set(tenant_id, items_ok_at=None, items_ok_by=None)
        _kept_back(tenant_id)
        threading.Thread(target=X.remove_items, args=(tenant_id,), daemon=True).start()
    flash("Your products come from where they did before Xero again. Your Xero items are no longer used.", "success")
    nxt = request.form.get("next") or ""
    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt else url_for("portal.products"))


@xero_bp.route("/integrations/xero/read-now", methods=["POST"])
@team_feature("channels.page")
def read_now():
    """Sync products now (20 Dec 2026, from the HubSpot page): reads the Xero items with a progress bar."""
    customer, tenant_id, err = _guard()
    if err:
        return err
    if (X.link_for(tenant_id) or {}).get("status") != "active":
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify({"ok": False, "error": "Xero isn't connected."}), 400
        return redirect(url_for("xero.page"))
    started = X.start_sync(tenant_id)
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify({"ok": True, "started": started, "sync": X.sync_status(tenant_id)})
    return redirect(url_for("xero.page", status=1) if request.form.get("conn_status") else url_for("xero.page") + "#products")


@xero_bp.route("/integrations/xero/sync/status", methods=["GET"])
@team_feature("channels.page")
def sync_status():
    customer, tenant_id, err = _guard()
    if err:
        return jsonify({"ok": False}), 403
    st = X.sync_status(tenant_id)
    link = X.link_for(tenant_id) or {}
    return jsonify({"ok": True, "sync": st, "count": (link.get("settings") or {}).get("items_count")})


@xero_bp.route("/integrations/xero/disconnect", methods=["POST"])
@team_feature("channels.page")
def disconnect():
    customer, tenant_id, err = _guard()
    if err:
        return err
    X.disconnect(tenant_id)
    flash("Xero disconnected. Quotes and invoices already in Xero stay there.", "success")
    return redirect(url_for("xero.page"))


@xero_bp.route("/public/xero/webhook", methods=["POST"])
@public_route
def webhook():
    body = request.get_data(cache=True)
    if not X.webhook_ok(body, request.headers.get("x-xero-signature", "")):
        return "", 401          # Xero's "intent to receive" check expects 401 for a bad signature
    try:
        payload = json.loads(body or b"{}")
    except ValueError:
        return "", 200
    threading.Thread(target=X.handle_events, args=(payload,), daemon=True).start()
    return "", 200
