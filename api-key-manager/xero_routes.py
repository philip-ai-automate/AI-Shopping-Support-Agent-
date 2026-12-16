"""
xero_routes.py — Integration › Xero (10 Nov 2026). See xero_link.py.

  GET  /integrations/xero                     the page (connect / status / settings)
  GET  /integrations/xero/connect             off to Xero sign-in
  GET  /integrations/xero/callback            back from Xero
  POST /integrations/xero/settings            every Xero setting (organisation, where quotes are made, shop
                                              orders, products, sales account, tax rates, quote branding)
  POST /integrations/xero/disconnect          disconnect (also removed at Xero)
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
        return None, None, redirect(url_for("portal.channels_page"))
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

    def xero_follows_own_quotes(tenant_id):
        """Quote sent form: the number is a Xero quote number PhiXtra follows."""
        try:
            return X.follows_own_quotes(int(tenant_id))
        except Exception:
            return False
    def xero_whatsapp_cover(tenant_id, request_id):
        """Send on WhatsApp form: the message that goes with the Xero quote."""
        try:
            return X.whatsapp_cover(int(tenant_id), int(request_id))
        except Exception:
            return ""
    def xero_open_quotes(tenant_id, request_id):
        """Request page, after "Make a draft quote in Xero": the open quotes Xero
        already has for this buyer. (ok, quotes, message)."""
        try:
            return X.open_quotes_for_buyer(int(tenant_id), int(request_id))
        except Exception as e:
            print("⚠️ xero open quotes:", e)
            return False, [], "Couldn't check Xero just now."
    return {"xero_card": xero_card, "xero_follows_own_quotes": xero_follows_own_quotes,
            "xero_whatsapp_cover": xero_whatsapp_cover, "xero_open_quotes": xero_open_quotes}


@xero_bp.route("/integrations/xero", methods=["GET"])
@team_feature("channels.page")
def page():
    customer, tenant_id, err = _guard()
    if err:
        return err
    link = X.link_for(tenant_id)
    if link and link["status"] == "disconnected":
        link = None
    settings = dict((link or {}).get("settings") or {})
    if link:
        # "Where do you make your quotes?" lives in Quotations › Settings (27 Nov 2026);
        # a connection made before then fills in the software here.
        try:
            qs = qr.set_software(tenant_id, "xero", only_if_empty=True, by_label="Xero connection")
            settings["quotes_in"] = ("phixtra" if qs.get("maker") == "phixtra"
                                     else "xero" if qs.get("software") == "xero" else "")
        except Exception as e:
            print("⚠️ xero page quotation settings:", e)
            settings["quotes_in"] = ""
    lists = X.xero_lists(tenant_id) if link and link["status"] == "active" else None
    shop_name = "online shop"
    try:
        from portal_routes import _product_sources
        shop_name = _product_sources(tenant_id).get("shop_name") or shop_name
    except Exception as e:
        print("⚠️ xero page product sources:", e)
    if not settings.get("shop_sends_orders") and settings.get("accepted_to"):
        # Saved before 23 Nov 2026 with the old "accepted quotations go to" choice.
        settings["shop_sends_orders"] = "yes" if settings["accepted_to"] == "shop" else "no"
    return render_template("portal/xero.html", customer=customer, link=link, configured=X.configured(),
                           has_shop=X._has_shop(tenant_id), settings=settings, lists=lists,
                           shop_name=shop_name, tax_classes=X.TAX_CLASSES)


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
    # Connecting again with "products in Xero" already chosen: read the items now.
    if X.products_in_xero(tenant_id):
        threading.Thread(target=_read_items, args=(tenant_id,), daemon=True).start()
    flash(f"Connected to Xero: {orgs[0].get('tenantName')}." + (" You gave access to more than one organisation; "
          "choose which one below." if len(orgs) > 1 else "") + " Now choose your Xero settings below.", "success")
    # edit=1: a business that connects again after disconnecting still has its
    # earlier settings (setup_done), and the form would otherwise stay hidden.
    return redirect(url_for("xero.page", edit=1) + "#settings")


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
    if f.get("quotes_in") in ("phixtra", "xero"):
        # Kept in Quotations › Settings, the one answer every job reads (27 Nov 2026).
        qr.set_software(tenant_id, "xero", maker="phixtra" if f.get("quotes_in") == "phixtra" else "own",
                        by_label=_current_actor(customer)["label"])
    s = {}
    # M5 (27 Nov 2026): "Are your products and prices in Xero?" Yes → the Xero items
    # are the products (one source at a time). A business with a shop isn't asked.
    was_xero = (link.get("settings") or {}).get("products_from") == "xero"
    want_xero = f.get("products_from") == "xero" and not X._has_shop(tenant_id)
    if f.get("products_from") in ("xero", "no"):
        if want_xero and not was_xero:
            lists = 0
            try:
                from portal_routes import _product_sources
                lists = _product_sources(tenant_id).get("lists") or 0
            except Exception as e:
                print("⚠️ xero settings product sources:", e)
            if lists:
                flash("Your products come from an uploaded Excel or CSV list. Remove the list in My Products & Services "
                      "first, then choose Xero here.", "warning")
                want_xero = False
            else:
                X.stop_other_product_sources(tenant_id)
        s["products_from"] = "xero" if want_xero else ""

    if X._has_shop(tenant_id):
        s["shop_sends_orders"] = f.get("shop_sends_orders")
    else:
        s["accepted_to"] = "xero"
    if org_changed:
        # Accounts, tax rates and branding belong to one organisation: choose them again.
        s.update({"account_code": "", "tax_default": "", "tax_classes": {}, "branding_theme": ""})
    elif "account_code" in f:
        s.update({"account_code": f.get("account_code"), "tax_default": f.get("tax_default"),
                  "tax_classes": {k: f.get(f"tax_class_{k}") for k, _ in X.TAX_CLASSES},
                  "branding_theme": f.get("branding_theme")})
        s["setup_done"] = True
    X.save_settings(tenant_id, s)
    if s.get("products_from") == "xero" and (not was_xero or org_changed):
        threading.Thread(target=_read_items, args=(tenant_id,), daemon=True).start()
    elif was_xero and s.get("products_from") == "":
        threading.Thread(target=X.remove_items, args=(tenant_id,), daemon=True).start()
    if org_changed:
        flash("Organisation changed. Now choose its sales account, tax rates and branding below, and save.", "warning")
    else:
        flash("Xero settings saved. Changes apply to the next quote; anything already sent stays as it is.", "success")
        return redirect(url_for("xero.page"))
    return redirect(url_for("xero.page", edit=1) + "#settings")


def _read_items(tenant_id):
    try:
        X.sync_items(tenant_id)
    except Exception as e:
        print(f"⚠️ xero items first read {tenant_id}:", e)


@xero_bp.route("/integrations/xero/disconnect", methods=["POST"])
@team_feature("channels.page")
def disconnect():
    customer, tenant_id, err = _guard()
    if err:
        return err
    X.disconnect(tenant_id)
    flash("Xero disconnected. Quotes and invoices already in Xero stay there.", "success")
    return redirect(url_for("xero.page"))


@xero_bp.route("/quotations/requests/<int:request_id>/xero-invoice", methods=["POST"])
@team_feature("leads.page")
def create_invoice(request_id: int):
    customer, tenant_id, err = _quotes_guard()
    if err:
        return err
    r = qr.get(tenant_id, request_id, _quotes_scope(customer))
    if not r:
        flash("Request not found.", "danger")
        return redirect(url_for("portal.quotes_requests"))
    ok, msg = X.create_invoice(tenant_id, request_id, _current_actor(customer), request.form.get("po_number") or "")
    flash(msg, "success" if ok else "warning")
    if request.form.get("back") == "deal" and r.get("lead_id"):
        return redirect(url_for("portal.opportunity_detail", lead_id=r["lead_id"]))
    return redirect(url_for("portal.quotes_request_detail", request_id=request_id))


def _request_or_back(customer, tenant_id, request_id):
    r = qr.get(tenant_id, request_id, _quotes_scope(customer))
    if not r:
        flash("Request not found.", "danger")
        return None, redirect(url_for("portal.quotes_requests"))
    return r, redirect(url_for("portal.quotes_request_detail", request_id=request_id))


@xero_bp.route("/quotations/requests/<int:request_id>/xero-quote/draft", methods=["POST"])
@team_feature("leads.page")
def draft_quote(request_id: int):
    """Make the AI Agent's draft quote in Xero, only when the salesperson asks
    (7 Dec 2026: no longer automatic). First press: if Xero already has open
    quotes for this buyer, nothing is made; the page lists them to link one
    instead. "Make a new draft anyway" (force=1) makes it regardless."""
    customer, tenant_id, err = _quotes_guard()
    if err:
        return err
    r, back = _request_or_back(customer, tenant_id, request_id)
    if not r:
        return back
    if request.form.get("force") != "1":
        ok, found, msg = X.open_quotes_for_buyer(tenant_id, request_id)
        if not ok:
            flash(msg + " Nothing was made.", "warning")
            return back
        if found:
            return redirect(url_for("portal.quotes_request_detail", request_id=request_id, xero_check=1) + "#xeroNext")
    ok, msg = X.draft_quote_for_request(tenant_id, request_id)
    flash(msg, "success" if ok else "warning")
    return back


@xero_bp.route("/quotations/requests/<int:request_id>/xero-quote/link", methods=["POST"])
@team_feature("leads.page")
def link_quote(request_id: int):
    """Link the quote already made in Xero to this request, by its number."""
    customer, tenant_id, err = _quotes_guard()
    if err:
        return err
    r, back = _request_or_back(customer, tenant_id, request_id)
    if not r:
        return back
    ok, msg = X.link_quote_to_request(tenant_id, request_id, request.form.get("number") or "", _current_actor(customer))
    flash(msg, "success" if ok else "warning")
    return back


@xero_bp.route("/quotations/requests/<int:request_id>/xero-quote/unlink", methods=["POST"])
@team_feature("leads.page")
def unlink_quote(request_id: int):
    """Undo a wrong link while the request is still to quote (Xero untouched)."""
    customer, tenant_id, err = _quotes_guard()
    if err:
        return err
    r, back = _request_or_back(customer, tenant_id, request_id)
    if not r:
        return back
    ok, msg = X.unlink_quote(tenant_id, request_id, _current_actor(customer))
    flash(msg, "success" if ok else "warning")
    return back


@xero_bp.route("/quotations/requests/<int:request_id>/xero-quote/whatsapp", methods=["POST"])
@team_feature("leads.page")
def quote_whatsapp(request_id: int):
    """M5: the request's Xero quote to the buyer on WhatsApp, as Xero's PDF."""
    customer, tenant_id, err = _quotes_guard()
    if err:
        return err
    r, back = _request_or_back(customer, tenant_id, request_id)
    if not r:
        return back
    ok, msg = X.send_quote_whatsapp(tenant_id, request_id, request.form.get("phone") or r.get("buyer_phone") or "",
                                    request.form.get("message") or "", _current_actor(customer))
    flash(msg, "success" if ok else "warning")
    return back


@xero_bp.route("/quotations/requests/<int:request_id>/xero-quote/confirm", methods=["POST"])
@team_feature("leads.page")
def confirm_yes(request_id: int):
    """M5: the salesperson confirms the buyer's yes. Accepted in Xero first;
    only then Won here, so the two never disagree. "Not yet" clears the prompt."""
    customer, tenant_id, err = _quotes_guard()
    if err:
        return err
    r, back = _request_or_back(customer, tenant_id, request_id)
    if not r:
        return back
    if request.form.get("action") == "dismiss":
        X.dismiss_yes(tenant_id, request_id)
        flash("Left as it is: nothing was marked accepted.", "success")
        return back
    actor = _current_actor(customer)
    yes = (X.own_quote(tenant_id, request_id) or {}).get("buyer_yes") or {}
    ok, msg = X.accept_in_xero(tenant_id, request_id, actor)
    if not ok:
        flash(msg + " The deal wasn't marked Won.", "warning")
        return back
    note = (f"Their order number {yes['po']}" if yes.get("po") else "") or (f"Accepted on {yes.get('via')}" if yes.get("via") else "")
    ok2, msg2, won_lead = qr.mark_won(tenant_id, request_id, None, actor, note[:300])
    if ok2 and won_lead:
        try:
            from portal_routes import _on_lead_won, _stamp_campaign_converted
            _stamp_campaign_converted(won_lead)
            _on_lead_won(tenant_id, won_lead)
        except Exception as e:
            print("⚠️ xero confirm won hooks:", e)
    flash(((msg + " ") if msg else "") + (msg2 if ok2 else msg2), "success" if ok2 else "warning")
    return back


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
