"""
bc_routes.py — Integrations › Microsoft Dynamics 365 Business Central (21 Dec 2026). See bc_link.py.

  GET  /integrations/business-central              the page (connect / status / settings)
  GET  /integrations/business-central/connect      off to Microsoft's sign-in (back at
                                                   /integrations/microsoft/callback → finish_connect)
  POST /integrations/business-central/settings     environment, company, products, quotes, PDF, account
  POST /integrations/business-central/read-now     Sync products now (background, with a progress bar)
  GET  /integrations/business-central/sync/status  the progress bar's numbers (JSON)
  POST /integrations/business-central/products-off use the kept products again
  POST /integrations/business-central/disconnect   disconnect
"""
import secrets
import threading

from flask import Blueprint, flash, jsonify, redirect, render_template, request, session, url_for

import bc_link as B
import quote_requests as qr
from feature_access import team_feature
from portal_routes import (
    _current_actor, _customer_id, _get_customer, _inject_granted_features, _require_login,
    _require_team_permission,
)

bc_bp = Blueprint("bc", __name__)
bc_bp.context_processor(_inject_granted_features)
B.start()


def _guard():
    r = _require_login()
    if r:
        return None, None, r
    r = _require_team_permission("channels.page")
    if r:
        return None, None, r
    customer = _get_customer(_customer_id())
    tenant_id = int(customer["tenant_id"])
    if not qr.allowed(tenant_id):
        flash("Business Central isn't on your plan.", "warning")
        return None, None, redirect(url_for("hubspot.integrations_page"))
    return customer, tenant_id, None


def _has_shop(tenant_id: int) -> bool:
    try:
        import xero_link as X
        return X._has_shop(tenant_id)
    except Exception:
        return False


@bc_bp.app_context_processor
def _bc_card():
    def bc_card():
        try:
            cust = _get_customer(_customer_id())
            if not cust or not qr.allowed(int(cust["tenant_id"])):
                return None
            link = B.link_for(int(cust["tenant_id"]))
            return {"link": link if link and link["status"] != "disconnected" else None}
        except Exception:
            return None

    def bc_follows_own_quotes(tenant_id):
        try:
            return B.follows_own_quotes(int(tenant_id))
        except Exception:
            return False
    return {"bc_card": bc_card, "bc_follows_own_quotes": bc_follows_own_quotes}


@bc_bp.route("/integrations/business-central", methods=["GET"])
@team_feature("channels.page")
def page():
    customer, tenant_id, err = _guard()
    if err:
        return err
    if request.args.get("status"):                      # its status page (28 Dec 2026, conn_status.py)
        import conn_status
        return conn_status.page(customer, tenant_id, "bc")
    link = B.link_for(tenant_id)
    if link and link["status"] == "disconnected":
        link = None
    settings = dict((link or {}).get("settings") or {})
    envs, cos, accts, problem = [], [], [], ""
    env = request.args.get("env") or settings.get("environment") or ""
    if link and link["status"] == "active":
        try:
            envs = B.environments(link)
            env = env if env in envs else (settings.get("environment") or envs[0])
            cos = B.companies(link, env)
        except B.BCError as e:
            problem = str(e)
        if B.active_link(tenant_id) and env == settings.get("environment"):
            try:
                accts = B.accounts(link)
            except B.BCError as e:
                print("⚠️ bc page accounts:", e)
        try:
            qs = qr.settings(tenant_id)
            settings["quotes_in"] = ("phixtra" if qs.get("maker") == "phixtra"
                                     else "bc" if qs.get("software") == B.SOFTWARE_KEY else "")
        except Exception as e:
            print("⚠️ bc page quotation settings:", e)
            settings["quotes_in"] = ""
    others = {"list": 0, "shop": 0, "site": 0}
    shop_name = "shop"
    try:
        from portal_routes import _product_sources
        import product_hold
        ps = _product_sources(tenant_id)
        shop_name = ps.get("shop_name") or "shop"
        held = product_hold.held(tenant_id)
        others = {"list": (ps.get("list_products") or 0) + held["list"],
                  "shop": (ps.get("shop") or 0) + held["shop"],
                  "site": (ps.get("site") or 0) + held["site"]}
    except Exception as e:
        print("⚠️ bc page product sources:", e)
    return render_template("portal/businesscentral.html", customer=customer, link=link, configured=B.configured(),
                           settings=settings, envs=envs, env=env, companies=cos, accounts=accts, problem=problem,
                           has_shop=_has_shop(tenant_id), others=others, shop_name=shop_name,
                           needs_consent=session.get("bc_needs_consent"), consent_url=B.admin_consent_url(),
                           sent=B.quotes_this_month(tenant_id) if link else 0,
                           open_url=B.open_url(link) if link else "")


@bc_bp.route("/integrations/business-central/connect", methods=["GET"])
@team_feature("channels.page")
def connect():
    customer, tenant_id, err = _guard()
    if err:
        return err
    if not B.configured():
        flash("The Business Central connection isn't available yet. PhiXtra is finishing its set-up.", "warning")
        return redirect(url_for("bc.page"))
    state = secrets.token_urlsafe(24)
    session["ms_oauth_state"] = state
    session["ms_oauth_purpose"] = "businesscentral"
    return redirect(B.auth_url(state))


def finish_connect():
    """Back from Microsoft (the shared /integrations/microsoft/callback, mailbox_routes)."""
    session.pop("ms_oauth_purpose", None)
    customer, tenant_id, err = _guard()
    if err:
        return err
    expected = session.pop("ms_oauth_state", None)
    if not expected or request.args.get("state") != expected:
        flash("That sign-in link had expired. Please press Connect again.", "warning")
        return redirect(url_for("bc.page"))
    if request.args.get("error"):
        desc = request.args.get("error_description", "")
        if (request.args.get("error") == "consent_required" or "AADSTS65001" in desc or "AADSTS90094" in desc
                or "AADSTS90008" in desc or "admin" in desc.lower()):
            session["bc_needs_consent"] = True
            flash("Your Microsoft admin needs to approve PhiXtra first. Send them the link below.", "warning")
        elif request.args.get("error") == "access_denied":
            flash("Microsoft sign-in was cancelled. Nothing was connected.", "warning")
        else:
            flash("Microsoft didn't connect Business Central: " + (desc.splitlines()[0][:200] if desc else request.args.get("error")), "danger")
        return redirect(url_for("bc.page"))
    try:
        tok = B.exchange_code(request.args.get("code", ""))
    except B.BCError as e:
        if e.code == "consent":
            session["bc_needs_consent"] = True
        flash(str(e), "danger")
        return redirect(url_for("bc.page"))
    session.pop("bc_needs_consent", None)
    B.save_link(tenant_id, tok, _current_actor(customer)["label"])
    flash("Connected to Business Central. Now choose your environment, company and settings below.", "success")
    return redirect(url_for("bc.page", edit=1) + "#settings")


@bc_bp.route("/integrations/business-central/settings", methods=["POST"])
@team_feature("channels.page")
def settings():
    customer, tenant_id, err = _guard()
    if err:
        return err
    f = request.form
    link = B.link_for(tenant_id)
    if not link or link["status"] != "active":
        return redirect(url_for("bc.page"))
    who = _current_actor(customer)["label"]
    old = link.get("settings") or {}
    env = (f.get("environment") or "").strip()
    try:
        cos = B.companies(link, env) if env else []
    except B.BCError as e:
        flash(str(e), "danger")
        return redirect(url_for("bc.page", edit=1))
    co = next((c for c in cos if c["id"] == f.get("company_id")), None)
    if not co:
        flash("Choose your Business Central company.", "warning")
        return redirect(url_for("bc.page", edit=1, env=env) + "#settings")
    s = {"environment": env, "company_id": co["id"], "company_name": co["name"]}
    co_changed = (old.get("company_id"), old.get("environment")) != (co["id"], env)
    B.save_settings(tenant_id, s)
    link = B.link_for(tenant_id)
    if co_changed or not old.get("lcy"):
        s["lcy"] = B.company_currency(link)
    if co_changed:
        s.update(account_number="", items_synced_at=None)
        if old.get("products_from") == "bc":
            B.remove_items(tenant_id)                 # another company's items: read again below

    if f.get("quotes_in") == "phixtra":
        qr.set_software(tenant_id, "", maker="phixtra", by_label=who)
    elif f.get("quotes_in") == "bc":
        qr.set_software(tenant_id, B.SOFTWARE_KEY, maker="own", by_label=who)
    if f.get("pdf") in ("bc", "phixtra"):
        s["pdf"] = f["pdf"]
    if "account_number" in f and not co_changed:
        s["account_number"] = (f.get("account_number") or "").strip()[:20]
    if _has_shop(tenant_id) and f.get("shop_sends_orders") in ("yes", "no"):
        s["shop_sends_orders"] = f["shop_sends_orders"]

    was = old.get("products_from") == "bc"
    want = f.get("products_from") == "bc"
    if want and not was:
        try:
            import product_hold
            product_hold.hold(tenant_id, "bc")
        except Exception as e:
            print("⚠️ bc settings hold other products:", e)
            flash("Couldn't switch your other products off just now. Please try again.", "danger")
            return redirect(url_for("bc.page", edit=1))
        try:
            import xero_link as X
            xl = X.link_for(tenant_id)
            if xl and (xl.get("settings") or {}).get("products_from") == "xero":
                X.save_settings(tenant_id, {"products_from": ""})
                X.remove_items(tenant_id)
        except Exception as e:
            print("⚠️ bc settings stop xero products:", e)
        try:
            import hubspot_link as H
            hl = H.link_for(tenant_id)
            if hl and (hl.get("settings") or {}).get("products_from") == "hubspot":
                H.save_settings(tenant_id, {"products_from": ""})
                H.remove_items(tenant_id)
        except Exception as e:
            print("⚠️ bc settings stop hubspot products:", e)
        try:
            import excel_link as _XL             # Excel too (21 Dec 2026)
            _XL.stop_products(tenant_id)
        except Exception as e:
            print("⚠️ bc settings stop excel products:", e)
        try:
            import gsheets_link as _GS           # Google Sheets too (21 Dec 2026)
            _GS.stop_products(tenant_id)
        except Exception as e:
            print("⚠️ bc settings stop google sheets products:", e)
    s["products_from"] = "bc" if want else ""
    s["setup_done"] = True
    B.save_settings(tenant_id, s)
    if want and (not was or co_changed):
        B.start_sync(tenant_id)
    elif was and not want:
        _kept_back(tenant_id)
        threading.Thread(target=B.remove_items, args=(tenant_id,), daemon=True).start()
    flash("Business Central settings saved. Changes apply to the next quote; anything already sent stays as it is.", "success")
    return redirect(url_for("bc.page"))


@bc_bp.route("/integrations/business-central/read-now", methods=["POST"])
@team_feature("channels.page")
def read_now():
    customer, tenant_id, err = _guard()
    if err:
        return err
    if not B.products_in_bc(tenant_id):
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify({"ok": False, "error": "Business Central items are switched off in your Business Central settings."}), 400
        return redirect(url_for("bc.page"))
    started = B.start_sync(tenant_id)
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify({"ok": True, "started": started, "sync": B.sync_status(tenant_id)})
    return redirect(url_for("bc.page") + "#bc-sync")


@bc_bp.route("/integrations/business-central/sync/status", methods=["GET"])
@team_feature("channels.page")
def sync_status():
    customer, tenant_id, err = _guard()
    if err:
        return jsonify({"ok": False}), 403
    link = B.link_for(tenant_id) or {}
    return jsonify({"ok": True, "sync": B.sync_status(tenant_id), "count": (link.get("settings") or {}).get("items_count")})


def _kept_back(tenant_id: int):
    try:
        import product_hold
        product_hold.release(tenant_id)
    except Exception as e:
        print(f"⚠️ bc products kept back {tenant_id}:", e)


@bc_bp.route("/integrations/business-central/products-off", methods=["POST"])
@team_feature("channels.page")
def products_off():
    customer, tenant_id, err = _guard()
    if err:
        return err
    link = B.link_for(tenant_id)
    if link and (link.get("settings") or {}).get("products_from") == "bc":
        B.save_settings(tenant_id, {"products_from": ""})
    _kept_back(tenant_id)
    threading.Thread(target=B.remove_items, args=(tenant_id,), daemon=True).start()
    flash("Your products come from where they did before Business Central again. Your Business Central items are no longer used.", "success")
    nxt = request.form.get("next") or ""
    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("portal.products"))


@bc_bp.route("/integrations/business-central/disconnect", methods=["POST"])
@team_feature("channels.page")
def disconnect():
    customer, tenant_id, err = _guard()
    if err:
        return err
    B.disconnect(tenant_id)
    flash("Business Central disconnected. Customers, quotes and orders already in Business Central stay there.", "success")
    return redirect(url_for("bc.page"))
