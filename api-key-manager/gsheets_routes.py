"""
gsheets_routes.py — Integrations › Google Sheets (21 Dec 2026). See gsheets_link.py.

  GET  /integrations/google-sheets                 the page: connect / pick your sheet / connected + settings
  GET  /integrations/google-sheets/connect         off to Google's sign-in
  GET  /integrations/google-sheets/callback        back from Google (redirect URI in the Google Cloud client)
  GET  /integrations/google-sheets/picker-token    a short-lived token for Google's file window (JSON)
  POST /integrations/google-sheets/file            use the picked sheet (the only file PhiXtra reads)
  POST /integrations/google-sheets/settings        products Yes/No, tab, row with column names, columns
  POST /integrations/google-sheets/read-now        Sync products now (background, with a progress bar)
  GET  /integrations/google-sheets/sync/status     the progress bar's numbers (JSON)
  POST /integrations/google-sheets/products-off    use the kept products again
  POST /integrations/google-sheets/disconnect      disconnect
"""
import secrets
import threading

from flask import Blueprint, flash, jsonify, redirect, render_template, request, session, url_for

import gsheets_reader as XL
import gsheets_link as GS
import quote_requests as qr
from feature_access import team_feature
from portal_routes import (
    _current_actor, _customer_id, _get_customer, _inject_granted_features, _require_login,
    _require_team_permission,
)

gsheets_bp = Blueprint("gsheets", __name__)
gsheets_bp.context_processor(_inject_granted_features)
GS.start()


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
        flash("Google Sheets isn't on your plan.", "warning")
        return None, None, redirect(url_for("hubspot.integrations_page"))
    return customer, tenant_id, None


def _others(tenant_id: int):
    others, shop_name = {"list": 0, "shop": 0, "site": 0}, "shop"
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
        print("⚠️ google sheets page product sources:", e)
    return others, shop_name


@gsheets_bp.route("/integrations/google-sheets", methods=["GET"])
@team_feature("channels.page")
def page():
    customer, tenant_id, err = _guard()
    if err:
        return err
    if request.args.get("status"):                      # its status page (28 Dec 2026, conn_status.py)
        import conn_status
        return conn_status.page(customer, tenant_id, "gsheets")
    link = GS.link_for(tenant_id)
    if link and link["status"] == "disconnected":
        link = None
    settings = dict((link or {}).get("settings") or {})
    choose = bool(link and link["status"] == "active" and (not settings.get("file_id") or request.args.get("change")))
    sheets, heads, preview, problem = [], [], [], ""
    sheet = request.args.get("sheet") or settings.get("sheet") or ""
    try:
        header_row = max(1, min(20, int(request.args.get("hr") or settings.get("header_row") or 1)))
    except ValueError:
        header_row = 1
    cmap = dict(settings.get("column_map") or {})
    if not choose and link and link["status"] == "active" and request.args.get("edit"):
        # Settings open: read the sheet to show its tabs, columns and first rows.
        try:
            book = GS.read_book(link, settings["file_id"])
            sheets = list(book.keys())
            if sheet not in book:
                sheet = sheets[0] if sheets else ""
            rows = book.get(sheet) or []
            heads = XL.headers_of(rows, header_row)
            if request.args.get("sheet") or request.args.get("hr") or not cmap:
                guess = XL.guess_map(heads)
                cmap = {k: (cmap.get(k) if cmap.get(k) in heads else guess.get(k, "")) for k, _l, _r in GS.FIELDS}
            preview = [XL._row_to_product(r, cmap, "") for r in XL.records(rows, header_row)[:3]]
        except GS.GSError as e:
            problem = str(e)
    others, shop_name = _others(tenant_id)
    return render_template("portal/gsheets.html", customer=customer, link=link, configured=GS.configured(),
                           settings=settings, choose=choose, sheets=sheets, sheet=sheet, header_row=header_row,
                           heads=heads, cmap=cmap, preview=preview, fields=GS.FIELDS, problem=problem,
                           others=others, shop_name=shop_name, picker_key=GS.picker_key(), app_id=GS.project_number())


@gsheets_bp.route("/integrations/google-sheets/connect", methods=["GET"])
@team_feature("channels.page")
def connect():
    customer, tenant_id, err = _guard()
    if err:
        return err
    if not GS.configured():
        flash("The Google Sheets connection isn't available yet. PhiXtra is finishing its set-up.", "warning")
        return redirect(url_for("gsheets.page"))
    state = secrets.token_urlsafe(24)
    session["gs_oauth_state"] = state
    return redirect(GS.auth_url(state))


@gsheets_bp.route("/integrations/google-sheets/callback", methods=["GET"])
@team_feature("channels.page")
def callback():
    customer, tenant_id, err = _guard()
    if err:
        return err
    expected = session.pop("gs_oauth_state", None)
    if not expected or request.args.get("state") != expected:
        flash("That sign-in link had expired. Please press Connect Google Sheets again.", "warning")
        return redirect(url_for("gsheets.page"))
    if request.args.get("error"):
        if request.args.get("error") == "access_denied":
            flash("Google sign-in was cancelled, or this Google account isn't allowed to connect yet. Nothing was connected.", "warning")
        else:
            flash("Google didn't connect Google Sheets: " + request.args.get("error", "")[:200], "danger")
        return redirect(url_for("gsheets.page"))
    if "drive.file" not in (request.args.get("scope") or "drive.file"):
        flash("Please tick the box that lets PhiXtra open the sheet you pick, then try again.", "warning")
        return redirect(url_for("gsheets.page"))
    try:
        tok = GS.exchange_code(request.args.get("code", ""))
    except GS.GSError as e:
        flash(str(e), "danger")
        return redirect(url_for("gsheets.page"))
    GS.save_link(tenant_id, tok, _current_actor(customer)["label"])
    flash("Connected to Google. Now pick the sheet with your products.", "success")
    return redirect(url_for("gsheets.page"))


@gsheets_bp.route("/integrations/google-sheets/picker-token", methods=["GET"])
@team_feature("channels.page")
def picker_token():
    customer, tenant_id, err = _guard()
    if err:
        return jsonify({"ok": False}), 403
    link = GS.link_for(tenant_id)
    if not link or link["status"] != "active":
        return jsonify({"ok": False, "error": "Please connect Google Sheets again."}), 400
    try:
        tok = GS.access_token(link)
    except GS.GSError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    resp = jsonify({"ok": True, "token": tok})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@gsheets_bp.route("/integrations/google-sheets/file", methods=["POST"])
@team_feature("channels.page")
def choose_file():
    customer, tenant_id, err = _guard()
    if err:
        return err
    link = GS.link_for(tenant_id)
    if not link or link["status"] != "active":
        return redirect(url_for("gsheets.page"))
    file_id = (request.form.get("file_id") or "").strip()[:200]
    if not file_id:
        flash("Pick your Google Sheet.", "warning")
        return redirect(url_for("gsheets.page", change=1))
    try:
        info = GS.file_info(link, file_id)
        if info["mime"] != GS.SHEET_MIME:
            raise GS.GSError("bad", "Pick a Google Sheet.")
    except GS.GSError as e:
        flash(str(e), "danger")
        return redirect(url_for("gsheets.page", change=1))
    old = link.get("settings") or {}
    s = {"file_id": file_id, "file_name": info["name"], "web_url": info["web_url"],
         "chosen_by": _current_actor(customer)["label"]}
    if old.get("file_id") != file_id:
        s.update(sheet="", header_row=1, column_map={}, ctag="", setup_done=False)
    GS.save_settings(tenant_id, s)
    flash(f"Using {info['name']}. Now choose the tab and tell PhiXtra which column is which.", "success")
    return redirect(url_for("gsheets.page", edit=1) + "#settings")


@gsheets_bp.route("/integrations/google-sheets/settings", methods=["POST"])
@team_feature("channels.page")
def settings():
    customer, tenant_id, err = _guard()
    if err:
        return err
    f = request.form
    link = GS.active_link(tenant_id)
    if not link:
        return redirect(url_for("gsheets.page"))
    old = link.get("settings") or {}
    cmap = {k: (f.get("col_" + k) or "").strip()[:200] for k, _l, _r in GS.FIELDS}
    try:
        header_row = max(1, min(20, int(f.get("header_row") or 1)))
    except ValueError:
        header_row = 1
    sheet = (f.get("sheet") or "").strip()[:200]
    want = f.get("products_from") == "gsheets"
    if want and not (cmap["name"] and cmap["price"]):
        flash("Choose the columns for Product name and Price.", "warning")
        return redirect(url_for("gsheets.page", edit=1, sheet=sheet, hr=header_row) + "#settings")
    s = {"sheet": sheet, "header_row": header_row, "column_map": cmap, "setup_done": True}
    layout_changed = (old.get("sheet"), int(old.get("header_row") or 1), old.get("column_map") or {}) != (sheet, header_row, cmap)
    if layout_changed:
        s["ctag"] = ""
    was = old.get("products_from") == "gsheets"
    if want and not was:
        try:
            import product_hold
            product_hold.hold(tenant_id, "gsheets")
        except Exception as e:
            print("⚠️ google sheets settings hold other products:", e)
            flash("Couldn't switch your other products off just now. Please try again.", "danger")
            return redirect(url_for("gsheets.page", edit=1))
        for mod, key in (("xero_link", "xero"), ("hubspot_link", "hubspot")):
            try:
                m = __import__(mod)
                ol = m.link_for(tenant_id)
                if ol and (ol.get("settings") or {}).get("products_from") == key:
                    m.save_settings(tenant_id, {"products_from": ""})
                    m.remove_items(tenant_id)
            except Exception as e:
                print(f"⚠️ google sheets settings stop {key} products:", e)
        for mod in ("bc_link", "excel_link"):
            try:
                __import__(mod).stop_products(tenant_id)
            except Exception as e:
                print(f"⚠️ google sheets settings stop {mod} products:", e)
    s["products_from"] = "gsheets" if want else ""
    GS.save_settings(tenant_id, s)
    if want and (not was or layout_changed):
        GS.start_sync(tenant_id)
    elif was and not want:
        _kept_back(tenant_id)
        threading.Thread(target=GS.remove_items, args=(tenant_id,), daemon=True).start()
    flash("Sheet settings saved.", "success")
    return redirect(url_for("gsheets.page"))


@gsheets_bp.route("/integrations/google-sheets/read-now", methods=["POST"])
@team_feature("channels.page")
def read_now():
    customer, tenant_id, err = _guard()
    if err:
        return err
    if not GS.products_in_gsheets(tenant_id):
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify({"ok": False, "error": "Google Sheets products are switched off in your sheet settings."}), 400
        return redirect(url_for("gsheets.page"))
    started = GS.start_sync(tenant_id)
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify({"ok": True, "started": started, "sync": GS.sync_status(tenant_id)})
    return redirect(url_for("gsheets.page") + "#gs-sync")


@gsheets_bp.route("/integrations/google-sheets/sync/status", methods=["GET"])
@team_feature("channels.page")
def sync_status():
    customer, tenant_id, err = _guard()
    if err:
        return jsonify({"ok": False}), 403
    link = GS.link_for(tenant_id) or {}
    return jsonify({"ok": True, "sync": GS.sync_status(tenant_id), "count": (link.get("settings") or {}).get("items_count")})


def _kept_back(tenant_id: int):
    try:
        import product_hold
        product_hold.release(tenant_id)
    except Exception as e:
        print(f"⚠️ google sheets products kept back {tenant_id}:", e)


@gsheets_bp.route("/integrations/google-sheets/products-off", methods=["POST"])
@team_feature("channels.page")
def products_off():
    customer, tenant_id, err = _guard()
    if err:
        return err
    link = GS.link_for(tenant_id)
    if link and (link.get("settings") or {}).get("products_from") == "gsheets":
        GS.save_settings(tenant_id, {"products_from": ""})
    _kept_back(tenant_id)
    threading.Thread(target=GS.remove_items, args=(tenant_id,), daemon=True).start()
    flash("Your products come from where they did before Google Sheets again. Your Google Sheet is no longer used.", "success")
    nxt = request.form.get("next") or ""
    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("portal.products"))


@gsheets_bp.route("/integrations/google-sheets/disconnect", methods=["POST"])
@team_feature("channels.page")
def disconnect():
    customer, tenant_id, err = _guard()
    if err:
        return err
    GS.disconnect(tenant_id)
    flash("Google Sheets disconnected. Your sheet stays as it is in Google Drive.", "success")
    return redirect(url_for("gsheets.page"))
