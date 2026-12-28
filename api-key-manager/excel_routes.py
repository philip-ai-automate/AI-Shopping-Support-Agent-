"""
excel_routes.py — Integrations › Excel on OneDrive and SharePoint (21 Dec 2026). See excel_link.py.

  GET  /integrations/excel                 the page: connect / choose your file / connected + settings
  GET  /integrations/excel/files           files matching what is typed (JSON)
  GET  /integrations/excel/connect         off to Microsoft's sign-in (back at
                                           /integrations/microsoft/callback → finish_connect)
  POST /integrations/excel/file            use the chosen file (the only file PhiXtra reads)
  POST /integrations/excel/settings        products Yes/No, sheet, row with column names, columns
  POST /integrations/excel/read-now        Sync products now (background, with a progress bar)
  GET  /integrations/excel/sync/status     the progress bar's numbers (JSON)
  POST /integrations/excel/products-off    use the kept products again
  POST /integrations/excel/disconnect      disconnect
"""
import secrets
import threading

from flask import Blueprint, flash, jsonify, redirect, render_template, request, session, url_for

import excel_link as XL
import sheet_notices as SN
import sheet_setup as SS
from sheet_columns import SheetProblem, tier_heads
import quote_requests as qr
from feature_access import team_feature
from portal_routes import (
    _current_actor, _customer_id, _get_customer, _inject_granted_features, _require_login,
    _require_team_permission,
)

excel_bp = Blueprint("excel", __name__)
excel_bp.context_processor(_inject_granted_features)
XL.start()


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
        flash("Excel on OneDrive and SharePoint isn't on your plan.", "warning")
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
        print("⚠️ excel page product sources:", e)
    return others, shop_name


@excel_bp.route("/integrations/excel", methods=["GET"])
@team_feature("channels.page")
def page():
    customer, tenant_id, err = _guard()
    if err:
        return err
    if request.args.get("status"):                      # its status page (28 Dec 2026, conn_status.py)
        import conn_status
        return conn_status.page(customer, tenant_id, "excel")
    link = XL.link_for(tenant_id)
    if link and link["status"] == "disconnected":
        link = None
    settings = dict((link or {}).get("settings") or {})
    choose = bool(link and link["status"] == "active" and (not settings.get("item_id") or request.args.get("change")))
    problem, edit, notice = "", None, None
    files, more, q = [], False, (request.args.get("q") or "").strip()[:80]
    fpage = min(50, max(1, request.args.get("p", 1, type=int) or 1))
    if choose:
        try:
            files, more = XL.find_files(link, q, fpage)
        except XL.XLError as e:
            problem = str(e)
    elif link and link["status"] == "active" and request.args.get("edit"):
        # Change: the sheet's own tabs and columns, with what is used now.
        try:
            row = min(20, max(0, int(request.args.get("hr") or 0)))
        except ValueError:
            row = 0
        other = bool(request.args.get("sheet") or row)
        try:
            edit = SS.look(XL, link, request.args.get("sheet") or settings.get("sheet") or "", row or (0 if other else int(settings.get("header_row") or 0)))
            now = settings.get("column_map") or {}
            if not other:
                edit["map"] = {**edit["map"], **{k: (now.get(k) if now.get(k) in edit["heads"] else edit["map"][k]) for k in ("name", "price")}}
                if settings.get("no_price") or edit["map"]["price"] in tier_heads(edit["map"]["tiers"]):
                    edit["map"]["price"] = ""
        except (XL.XLError, SheetProblem) as e:
            problem = str(e)
    others, shop_name = _others(tenant_id)
    if link:
        notice = SS.note(tenant_id, "xl:")
    used = bool(link and settings.get("products_from") == "excel" and settings.get("setup_done"))
    return render_template("portal/excel.html", customer=customer, link=link, configured=XL.configured(),
                           settings=settings, choose=choose, problem=problem, edit=edit, notice=notice, used=used,
                           table=SS.table(tenant_id, "xl:") if used else None, sync=XL.sync_status(tenant_id) if used else {},
                           kept=SS.kept_words(others, shop_name), read_at=SN._when(tenant_id, settings.get("read_ok_at")),
                           files=files, more=more, fpage=fpage, q=q, needs_consent=session.get("xl_needs_consent"), consent_url=XL.admin_consent_url())


@excel_bp.route("/integrations/excel/files", methods=["GET"])
@team_feature("channels.page")
def files():
    """The files that match what is typed so far (JSON), for the suggestions under the search box."""
    customer, tenant_id, err = _guard()
    if err:
        return jsonify({"ok": False}), 403
    link, q = XL.link_for(tenant_id), (request.args.get("q") or "").strip()[:80]
    if not link or link["status"] != "active":
        return jsonify({"ok": False, "error": "Your Excel sheet needs reconnecting."})
    try:
        found = XL.find_files(link, q)[0][:8] if len(q) > 1 else []
    except XL.XLError as e:
        return jsonify({"ok": False, "error": str(e)})
    return jsonify({"ok": True, "files": [{k: str(f.get(k) or "") for k in ("item_id", "drive_id", "name", "where", "modified")} for f in found]})


@excel_bp.route("/integrations/excel/connect", methods=["GET"])
@team_feature("channels.page")
def connect():
    customer, tenant_id, err = _guard()
    if err:
        return err
    if not XL.configured():
        flash("The Excel connection isn't available yet. PhiXtra is finishing its set-up.", "warning")
        return redirect(url_for("excel.page"))
    state = secrets.token_urlsafe(24)
    session["ms_oauth_state"] = state
    session["ms_oauth_purpose"] = "excel"
    return redirect(XL.auth_url(state))


def finish_connect():
    """Back from Microsoft (the shared /integrations/microsoft/callback, mailbox_routes)."""
    session.pop("ms_oauth_purpose", None)
    customer, tenant_id, err = _guard()
    if err:
        return err
    expected = session.pop("ms_oauth_state", None)
    if not expected or request.args.get("state") != expected:
        flash("That sign-in link had expired. Please press Connect Excel again.", "warning")
        return redirect(url_for("excel.page"))
    if request.args.get("error"):
        desc = request.args.get("error_description", "")
        if (request.args.get("error") == "consent_required" or "AADSTS65001" in desc or "AADSTS90094" in desc
                or "AADSTS90008" in desc or "admin" in desc.lower()):
            session["xl_needs_consent"] = True
            flash("Your Microsoft admin needs to approve PhiXtra first. Send them the link below.", "warning")
        elif request.args.get("error") == "access_denied":
            flash("Microsoft sign-in was cancelled. Nothing was connected.", "warning")
        else:
            flash("Microsoft didn't connect Excel: " + (desc.splitlines()[0][:200] if desc else request.args.get("error")), "danger")
        return redirect(url_for("excel.page"))
    try:
        tok = XL.exchange_code(request.args.get("code", ""))
    except XL.XLError as e:
        if e.code == "consent":
            session["xl_needs_consent"] = True
        flash(str(e), "danger")
        return redirect(url_for("excel.page"))
    session.pop("xl_needs_consent", None)
    me, before = _current_actor(customer), XL.link_for(tenant_id) or {}
    XL.save_link(tenant_id, tok, me["label"])
    XL.save_settings(tenant_id, {"by_key": SS.by_key(me)})
    if (before.get("settings") or {}).get("item_id"):         # signed in again: the file is remembered and read at once
        if XL.start_sync(tenant_id):
            return redirect(url_for("excel.page", back=1))
        flash("Excel is connected again.", "success")
        return redirect(url_for("excel.page"))
    flash("Connected to Microsoft 365. Now choose the Excel file with your products.", "success")
    return redirect(url_for("excel.page"))


@excel_bp.route("/integrations/excel/file", methods=["POST"])
@team_feature("channels.page")
def choose_file():
    customer, tenant_id, err = _guard()
    if err:
        return err
    link = XL.link_for(tenant_id)
    if not link or link["status"] != "active":
        return redirect(url_for("excel.page"))
    drive_id, item_id = (request.form.get("drive_id") or "").strip(), (request.form.get("item_id") or "").strip()
    if not drive_id or not item_id:
        flash("Choose your Excel file.", "warning")
        return redirect(url_for("excel.page", change=1))
    try:
        info = XL.file_info(link, drive_id, item_id)
        if not info["name"].lower().endswith(".xlsx"):
            raise XL.XLError("bad", "Choose an Excel workbook (.xlsx).")
    except XL.XLError as e:
        flash(str(e), "danger")
        return redirect(url_for("excel.page", change=1))
    old = link.get("settings") or {}
    changed = old.get("item_id") != item_id
    s = {"drive_id": drive_id, "item_id": item_id, "file_name": info["name"], "web_url": info["web_url"],
         "where": info["where"], "chosen_by": _current_actor(customer)["label"]}
    if changed:
        s.update(sheet="", header_row=1, column_map={}, columns=[], ask=[], ctag="", setup_done=False)
        if old.get("products_from") == "excel":
            s["last_problem"] = None
    elif old.get("setup_done"):
        XL.save_settings(tenant_id, s)
        flash(f"Still using {info['name']}.", "success")
        return redirect(url_for("excel.page"))
    XL.save_settings(tenant_id, s)
    try:
        if SS.first(XL, tenant_id, "excel"):
            return redirect(url_for("excel.page", new=1))
        return redirect(url_for("excel.page") + "#price")
    except (XL.XLError, SheetProblem) as e:
        flash(str(e), "danger")
    except Exception as e:
        print("⚠️ excel first read:", e)
        flash("Your products couldn't be switched to this sheet just now. Please try again.", "danger")
    return redirect(url_for("excel.page", change=1))


@excel_bp.route("/integrations/excel/settings", methods=["POST"])
@team_feature("channels.page")
def settings():
    customer, tenant_id, err = _guard()
    if err:
        return err
    f = request.form
    link = XL.active_link(tenant_id)
    if not link:
        return redirect(url_for("excel.page"))
    old = link.get("settings") or {}
    cmap = {k: (f.get("col_" + k) or "").strip()[:200] for k in ("name", "price")}
    try:
        header_row = max(1, min(20, int(f.get("header_row") or 1)))
    except ValueError:
        header_row = 1
    sheet = (f.get("sheet") or "").strip()[:200]
    want = f.get("products_from") == "excel"
    if want and not cmap["name"]:
        flash("Choose the column with your product names.", "warning")
        return redirect(url_for("excel.page", edit=1, sheet=sheet, hr=header_row) + "#settings")
    s = {"sheet": sheet, "header_row": header_row, "column_map": cmap, "no_price": not cmap["price"], "ask": [], "setup_done": True}
    was_map = old.get("column_map") or {}
    layout_changed = (old.get("sheet"), int(old.get("header_row") or 1), was_map.get("name"), was_map.get("price")) != (sheet, header_row, cmap["name"], cmap["price"])
    if layout_changed:
        s["column_map"] = {**cmap, **({"key": was_map["key"]} if was_map.get("key") and old.get("sheet") == sheet else {})}
    else:
        s["column_map"] = {**was_map, **cmap}
    if layout_changed or old.get("last_problem"):
        s.update(ctag="", columns=[])                    # read again with these columns
    was = old.get("products_from") == "excel" and bool(old.get("setup_done"))
    if want and not was:
        try:
            SS.use(tenant_id, "excel")
        except Exception as e:
            print("⚠️ excel settings hold other products:", e)
            flash("Couldn't switch your other products off just now. Please try again.", "danger")
            return redirect(url_for("excel.page", edit=1))
    s["products_from"] = "excel" if want else ""
    XL.save_settings(tenant_id, s)
    if want and (not was or layout_changed or old.get("last_problem")):
        XL.start_sync(tenant_id)
    elif was and not want:
        _kept_back(tenant_id)
        threading.Thread(target=XL.remove_items, args=(tenant_id,), daemon=True).start()
    flash("Excel settings saved.", "success")
    return redirect(url_for("excel.page", new=1) if want and not was else url_for("excel.page"))


@excel_bp.route("/integrations/excel/read-now", methods=["POST"])
@team_feature("channels.page")
def read_now():
    customer, tenant_id, err = _guard()
    if err:
        return err
    if not XL.products_in_excel(tenant_id):
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify({"ok": False, "error": "Excel products are switched off in your Excel settings."}), 400
        return redirect(url_for("excel.page"))
    started = XL.start_sync(tenant_id)
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify({"ok": True, "started": started, "sync": XL.sync_status(tenant_id)})
    return redirect(url_for("excel.page") + "#xl-sync")


@excel_bp.route("/integrations/excel/sync/status", methods=["GET"])
@team_feature("channels.page")
def sync_status():
    customer, tenant_id, err = _guard()
    if err:
        return jsonify({"ok": False}), 403
    link = XL.link_for(tenant_id) or {}
    return jsonify({"ok": True, "sync": XL.sync_status(tenant_id), "count": (link.get("settings") or {}).get("items_count")})


def _kept_back(tenant_id: int):
    try:
        import product_hold
        product_hold.release(tenant_id)
    except Exception as e:
        print(f"⚠️ excel products kept back {tenant_id}:", e)


@excel_bp.route("/integrations/excel/products-off", methods=["POST"])
@team_feature("channels.page")
def products_off():
    customer, tenant_id, err = _guard()
    if err:
        return err
    link = XL.link_for(tenant_id)
    if link and (link.get("settings") or {}).get("products_from") == "excel":
        XL.save_settings(tenant_id, {"products_from": ""})
    _kept_back(tenant_id)
    threading.Thread(target=XL.remove_items, args=(tenant_id,), daemon=True).start()
    flash("Your products come from where they did before Excel again. Your Excel sheet is no longer used.", "success")
    nxt = request.form.get("next") or ""
    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("portal.products"))


@excel_bp.route("/integrations/excel/disconnect", methods=["POST"])
@team_feature("channels.page")
def disconnect():
    customer, tenant_id, err = _guard()
    if err:
        return err
    XL.disconnect(tenant_id)
    flash("Excel disconnected. Your file stays as it is in OneDrive or SharePoint.", "success")
    return redirect(url_for("excel.page"))
