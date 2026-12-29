"""
hubspot_routes.py — Settings › Integrations, and the HubSpot page (19 Dec 2026). See hubspot_link.py.

  GET  /integrations                        the Integrations page (HubSpot, Xero, Sage, QuickBooks,
                                            Microsoft Bookings; moved off Channels, owner's decision 16 Dec 2026)
  GET  /integrations/hubspot                the page (connect / status / settings)
  GET  /integrations/hubspot/connect        off to HubSpot's "allow PhiXtra" screen
  GET  /integrations/hubspot/callback       back from HubSpot
  POST /integrations/hubspot/go-live        "Match your fields" confirmed: HubSpot products become the products
  POST /integrations/hubspot/settings       where quotes are made, deal pipeline and stages
  POST /integrations/hubspot/read-now       Sync products now (runs in the background, with a progress bar)
  GET  /integrations/hubspot/sync/status    the progress bar's numbers (JSON)
  GET  /integrations/hubspot/sync           the sync status page (mock-up RA61fryKxXadgPGVomHxU7, 25 Dec 2026)
  POST /integrations/hubspot/disconnect     disconnect (also removed at HubSpot)
"""
import re
import secrets
import threading

from flask import Blueprint, flash, jsonify, redirect, render_template, request, session, url_for

import hubspot_link as H
import hubspot_mirror as HM
import quote_requests as qr
from feature_access import team_feature
from portal_routes import (
    _current_actor, _customer_id, _get_customer, _inject_granted_features, _require_login,
    _require_team_permission, _team_member_has_permission,
)

hubspot_bp = Blueprint("hubspot", __name__)
hubspot_bp.context_processor(_inject_granted_features)
H.start()


# ── Settings › Integrations ─────────────────────────────────────────────────

@hubspot_bp.route("/integrations", methods=["GET"])
@team_feature("channels.page", "crm.bookings_connect")
def integrations_page():
    r = _require_login()
    if r:
        return r
    customer = _get_customer(_customer_id())
    can_full = _team_member_has_permission("channels.page")
    can_bookings = _team_member_has_permission("crm.bookings_connect")
    if not can_full and not can_bookings:
        return _require_team_permission("channels.page")
    bookings_card = None
    if can_bookings:
        try:
            from bookings_routes import card_summary as _bookings_card
            bookings_card = _bookings_card(customer)
        except Exception as e:
            print("⚠️ integrations bookings card:", e)
    return render_template("portal/integrations.html", customer=customer, apps_ok=can_full,
                           bookings_card=bookings_card,
                           apps=_integration_apps(customer, can_full, bookings_card))


# Integrations page as an app directory (21 Dec 2026, mock-up B3FeBB9kkA8wqVPVLg9HGr
# version 2 approved): one row per app, Browse all / Connected tabs, categories,
# search and sort. Same apps and the same rules for who sees them as before.
CATEGORIES = [("crm", "CRM", "Apps that keep your contacts and deals"),
              ("erp", "Accounting & ERP", "Apps for your items, quotes, orders and invoices"),
              ("sheets", "Spreadsheets", "Files where you keep your products and prices"),
              ("bookings", "Bookings", "Apps where people book demos or meetings with you")]


def _integration_apps(customer, can_full: bool, bookings_card) -> list:
    tenant_id = int(customer["tenant_id"])
    out = []

    def add(app_id, name, logo, color, cat, desc, words, url, connect_label, link=None, account="",
            by="", at=None, warn_label="Needs reconnecting", setup_ok=True, feature=None):
        state = "off"
        if link:
            state = "on" if (link.get("status") == "active" and setup_ok) else "warn"
        out.append({"id": app_id, "name": name, "logo": logo, "color": color, "cat": cat,
                    "category": dict((c[0], c[1]) for c in CATEGORIES)[cat], "desc": desc, "words": words,
                    "url": url, "connect_label": connect_label, "state": state,
                    "status": "Connected" if state == "on" else (warn_label if state == "warn" else ""),
                    "account": account or "", "by": by or "",
                    "at": at.strftime("%d %b %Y") if at else "", "feature": feature})

    def live(link):
        return link if link and link.get("status") != "disconnected" else None

    if can_full and qr.allowed(tenant_id):
        try:
            hl = live(H.link_for(tenant_id))
            add("hubspot", "HubSpot", "H", "#FF7A59", "crm",
                "Your HubSpot products and prices for quotes, and quotes on the buyer's deal.",
                "crm deals contacts products quotes", url_for("hubspot.page"), "Connect HubSpot", hl,
                (hl or {}).get("hub_domain"), (hl or {}).get("connected_by"), (hl or {}).get("connected_at"))
        except Exception as e:
            print("⚠️ integrations hubspot row:", e)
        try:
            import bc_link as _B
            bl = live(_B.link_for(tenant_id))
            bs = (bl or {}).get("settings") or {}
            add("bc", "Microsoft Dynamics 365 Business Central", "BC", "#008575", "erp",
                "Your Business Central items and prices for quotes, and quotes as sales quotes.",
                "erp microsoft dynamics items sales quotes orders", url_for("bc.page"), "Connect Business Central",
                bl, bs.get("company_name"), (bl or {}).get("connected_by"), (bl or {}).get("connected_at"),
                warn_label=("Needs reconnecting" if (bl or {}).get("status") != "active" else "Finish setting up"),
                setup_ok=bool(bs.get("company_id") and bs.get("setup_done")))
        except Exception as e:
            print("⚠️ integrations business central row:", e)
        try:
            import xero_link as _X
            xl = live(_X.link_for(tenant_id))
            add("xero", "Xero", "x", "#13B5EA", "erp", "Your Xero items as your products; your AI Agent prepares quotes in PhiXtra or in Xero.",
                "accounting invoices quotes items", url_for("xero.page"), "Connect Xero", xl,
                (xl or {}).get("org_name"), (xl or {}).get("connected_by"), (xl or {}).get("connected_at"))
        except Exception as e:
            print("⚠️ integrations xero row:", e)
        try:
            import sage_link as _S
            sl = live(_S.link_for(tenant_id))
            add("sage", "Sage Accounting", "S", "#00A82D", "erp", "Accepted quotations become draft invoices in Sage.",
                "accounting invoices", url_for("sage.page"), "Connect Sage", sl,
                (sl or {}).get("business_name"), (sl or {}).get("connected_by"), (sl or {}).get("connected_at"))
        except Exception as e:
            print("⚠️ integrations sage row:", e)
        try:
            import qbo_link as _Q
            ql = live(_Q.link_for(tenant_id))
            add("qbo", "QuickBooks", "qb", "#2CA01C", "erp", "Accepted quotations become invoices in QuickBooks.",
                "accounting invoices intuit", url_for("qbo.page"), "Connect QuickBooks", ql,
                (ql or {}).get("company_name"), (ql or {}).get("connected_by"), (ql or {}).get("connected_at"))
        except Exception as e:
            print("⚠️ integrations quickbooks row:", e)
        try:
            import excel_link as _XL             # Excel on OneDrive and SharePoint (21 Dec 2026)
            el = live(_XL.link_for(tenant_id))
            es = (el or {}).get("settings") or {}
            add("excel", "Excel on OneDrive and SharePoint", "XL", "#107C41", "sheets",
                "Your products and prices straight from your Excel sheet, kept up to date with nothing to upload.",
                "excel spreadsheet sheet onedrive sharepoint microsoft 365 office price list products xlsx",
                url_for("excel.page"), "Connect Excel", el, es.get("file_name"), (el or {}).get("connected_by"),
                (el or {}).get("connected_at"),
                warn_label=("Needs reconnecting" if (el or {}).get("status") != "active"
                            else ("Choose your file" if not es.get("item_id") else "Finish setting up")),
                setup_ok=bool(es.get("item_id") and es.get("setup_done")))
        except Exception as e:
            print("⚠️ integrations excel row:", e)
        try:
            import gsheets_link as _GS           # Google Sheets (21 Dec 2026)
            gl = live(_GS.link_for(tenant_id))
            gss = (gl or {}).get("settings") or {}
            add("gsheets", "Google Sheets", "GS", "#188038", "sheets",
                "Your products and prices straight from your Google Sheet, kept up to date with nothing to upload.",
                "google sheets spreadsheet sheet drive workspace price list products",
                url_for("gsheets.page"), "Connect Google Sheets", gl, gss.get("file_name"), (gl or {}).get("connected_by"),
                (gl or {}).get("connected_at"),
                warn_label=("Needs reconnecting" if (gl or {}).get("status") != "active"
                            else ("Pick your sheet" if not gss.get("file_id") else "Finish setting up")),
                setup_ok=bool(gss.get("file_id") and gss.get("setup_done")))
        except Exception as e:
            print("⚠️ integrations google sheets row:", e)
    if bookings_card is not None:
        bk = bookings_card.get("conn")
        add("bookings", "Microsoft Bookings", "MB", "#0B1D40", "bookings",
            "Demos people book on your Bookings page show on their lead by themselves.",
            "calendar demos appointments meetings microsoft", url_for("bookings.page"), "Connect Bookings", bk,
            (bk or {}).get("business_name"), (bk or {}).get("owner_label"), (bk or {}).get("connected_at"),
            warn_label=("Choose your Bookings page" if (bk or {}).get("status") == "choose" else "Needs reconnecting"),
            feature="crm.bookings_connect")
    return out


# ── HubSpot ─────────────────────────────────────────────────────────────────

def _guard():
    """(customer, tenant_id, None) for people who may manage Integrations, on plans with Quotations."""
    r = _require_login()
    if r:
        return None, None, r
    r = _require_team_permission("channels.page")
    if r:
        return None, None, r
    customer = _get_customer(_customer_id())
    tenant_id = int(customer["tenant_id"])
    if not qr.allowed(tenant_id):
        flash("HubSpot isn't on your plan.", "warning")
        return None, None, redirect(url_for("hubspot.integrations_page"))
    return customer, tenant_id, None


@hubspot_bp.app_context_processor
def _hubspot_card():
    def hubspot_card():
        """For the Integrations page card (None when the plan has no Quotations)."""
        try:
            cust = _get_customer(_customer_id())
            if not cust or not qr.allowed(int(cust["tenant_id"])):
                return None
            link = H.link_for(int(cust["tenant_id"]))
            return {"link": link if link and link["status"] != "disconnected" else None}
        except Exception:
            return None

    def hubspot_follows_own_quotes(tenant_id):
        try:
            return H.follows_own_quotes(int(tenant_id))
        except Exception:
            return False
    return {"hubspot_card": hubspot_card, "hubspot_follows_own_quotes": hubspot_follows_own_quotes}


@hubspot_bp.route("/integrations/hubspot", methods=["GET"])
@team_feature("channels.page")
def page():
    customer, tenant_id, err = _guard()
    if err:
        return err
    link = H.link_for(tenant_id)
    if link and link["status"] == "disconnected":
        link = None
    settings = dict((link or {}).get("settings") or {})
    pipelines, tpl = [], {"list": [], "saved": "", "failed": False}
    if link and link["status"] == "active":
        try:
            pipelines = H.deal_pipelines(link)
        except H.HubSpotError as e:
            print("⚠️ hubspot page pipelines:", e)
        try:
            qs = qr.settings(tenant_id)
            settings["quotes_in"] = "phixtra"
            settings["draft_in"] = (qs.get("draft_in") or "phixtra") if qs.get("draft_in_chosen") else ""
            tpl = H.template_choice(link)
            import xero_link as X
            settings["xero_on"] = X.sends_xero_quote(tenant_id)
        except Exception as e:
            print("⚠️ hubspot page quotation settings:", e)
            settings["quotes_in"] = ""
    # 21 Dec 2026: HubSpot can be chosen whatever else the products came from; the
    # other products are switched off but kept (product_hold). Shown on the page.
    has_shop = False
    lists = 0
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
        print("⚠️ hubspot page product sources:", e)
    return render_template("portal/hubspot.html", customer=customer, link=link, configured=H.configured(),
                           settings=settings, setup=_setup(tenant_id, link), pipelines=pipelines, tpl=tpl, has_shop=has_shop, lists=lists, others=others, shop_name=shop_name,
                           leads=bool(link and H.has_leads(link)),
                           products=H.recent_products(tenant_id) if link else [],
                           sent=H.quotes_this_month(tenant_id) if link else {"count": 0, "last": None},
                           portal_url=(f"https://{settings.get('ui_domain') or 'app.hubspot.com'}"
                                       f"/contacts/{link['hub_id']}" if link and link.get("hub_id") else ""))


def _ago(t) -> str:
    t = HM._when(t)
    if not t:
        return ""
    n = int((HM._now() - t).total_seconds() // 60)
    if n < 1:
        return "just now"
    if n < 60:
        return f"{n} minute{'s' if n != 1 else ''} ago"
    n //= 60
    if n < 24:
        return f"{n} hour{'s' if n != 1 else ''} ago"
    return t.strftime("%d %b %Y")


def _setup(tenant_id: int, link) -> dict:
    """Products and prices + Match your fields (owner's process flow, page 2; 25 Dec 2026)."""
    if not link or link["status"] != "active":
        return {}
    s, st = link.get("settings") or {}, link.get("sync_state") or {}
    fs = HM.M.fields(tenant_id, HM.OBJ)
    fmap = s.get("field_map") or HM.suggest_map(tenant_id, s, fs)
    confirmed = bool(s.get("field_map_at"))
    lines = []
    for key, label, must, tip, _ in HM.NEEDS:
        choices = [{"name": f["name"], "label": f["label"] + (" (custom field)" if f["is_custom"] else "")}
                   for f in HM.field_choices(tenant_id, key, fs)]
        now = fmap.get(key) if fmap.get(key) in {c["name"] for c in choices} else ""
        lines.append({"key": key, "label": label, "must": must, "tip": tip, "choices": choices, "now": now,
                      "state": "Confirmed" if confirmed and now else ("Suggested" if now else ("Choose a field" if must else "Not used"))})
    return {"live": s.get("products_from") == "hubspot", "ready": bool(fs and st.get("full_check_at")),
            "confirmed": confirmed, "lines": lines, "count": HM.M.count(tenant_id, HM.OBJ),
            "ago": _ago(st.get("checked_at")), "problem": st.get("map_problem") or ""}


@hubspot_bp.route("/integrations/hubspot/go-live", methods=["POST"])
@team_feature("channels.page")
def go_live():
    """Match your fields: confirmed by an admin. The first time, HubSpot becomes where the products live."""
    customer, tenant_id, err = _guard()
    if err:
        return err
    # Set up quotations, step 2, sends this form too and gets the person back there.
    here = url_for("portal.rfq_setup")
    after, again = [v if (v := request.form.get(k) or "").startswith(here + "?step=") else "" for k in ("next", "back")]
    link = H.active_link(tenant_id)
    if not link:
        return redirect(url_for("hubspot.page"))
    fmap, problem = HM.clean_map(tenant_id, request.form, HM.M.fields(tenant_id, HM.OBJ))
    if problem:
        flash(problem, "warning")
        return redirect(again + "&src=hubspot" if again else url_for("hubspot.page", fields=1) + "#fields")
    was = (link.get("settings") or {}).get("products_from") == "hubspot"
    try:
        got = HM.go_live(tenant_id, fmap, _current_actor(customer)["label"])
    except Exception as e:
        print(f"⚠️ hubspot go live {tenant_id}:", e)
        why = str(e).replace(" PhiXtra is trying again.", "") if isinstance(e, H.HubSpotError) else "Something went wrong."
        flash(f"{why} Nothing was changed. Please press the button again.", "danger")
        return redirect(again + "&src=hubspot" if again else url_for("hubspot.page", fields=1) + "#fields")
    if got.get("waiting"):
        flash("Saved. PhiXtra is still reading your products. They go live when it has finished.", "success")
    else:
        flash("Saved. Your products now use these fields." if was else
              "Your HubSpot products are live. PhiXtra follows every change you make in HubSpot by itself.", "success")
    return redirect(after or url_for("hubspot.page") + "#products")


@hubspot_bp.route("/integrations/hubspot/connect", methods=["GET"])
@team_feature("channels.page")
def connect():
    customer, tenant_id, err = _guard()
    if err:
        return err
    if not H.configured():
        flash("The HubSpot connection isn't available yet. PhiXtra is finishing its set-up.", "warning")
        return redirect(url_for("hubspot.page"))
    state = secrets.token_urlsafe(24)
    session["hubspot_state"] = state
    return redirect(H.auth_url(state, tenant_id))


@hubspot_bp.route("/integrations/hubspot/callback", methods=["GET"])
@team_feature("channels.page")
def callback():
    customer, tenant_id, err = _guard()
    if err:
        return err
    if not session.get("hubspot_state") or request.args.get("state") != session.pop("hubspot_state", None):
        flash("That HubSpot sign-in link had expired. Please press Connect again.", "warning")
        return redirect(url_for("hubspot.page"))
    if request.args.get("error"):
        flash("HubSpot sign-in was cancelled. Nothing was connected." if request.args.get("error") == "access_denied"
              else "HubSpot didn't connect: " + request.args.get("error", "")[:120], "warning")
        return redirect(url_for("hubspot.page"))
    try:
        tok = H.exchange_code(request.args.get("code", ""))
        info = H.token_info(tok["access_token"])
    except H.HubSpotError as e:
        flash(str(e), "danger")
        return redirect(url_for("hubspot.page"))
    H.save_link(tenant_id, tok, info, _current_actor(customer)["label"])
    H.learn_account(tenant_id)
    H.start_sync(tenant_id)                      # fields, change feed, products (hubspot_mirror)
    flash(f"Connected to HubSpot ({info.get('hub_domain') or info.get('hub_id')}). PhiXtra is reading your products now.",
          "success")
    return redirect(url_for("hubspot.page") + "#products")


@hubspot_bp.route("/integrations/hubspot/settings", methods=["POST"])
@team_feature("channels.page")
def settings():
    customer, tenant_id, err = _guard()
    if err:
        return err
    f = request.form
    link = H.active_link(tenant_id)
    if not link:
        return redirect(url_for("hubspot.page"))
    who = _current_actor(customer)["label"]
    s = {}
    if f.get("draft_in") == "hubspot" and not re.sub(r"[^0-9A-Za-z_-]", "", f.get("quote_template") or ""):
        flash("Nothing was saved yet. Choose your HubSpot quote template first.", "warning")
        return redirect(url_for("hubspot.page", edit=1) + "#settings")
    # Core flow (22 Dec 2026): where your AI Agent prepares the draft (Quotation settings has the same choice).
    if f.get("draft_in") in ("phixtra", "hubspot"):
        _qs = qr.settings(tenant_id)
        if _qs.get("draft_in") != f["draft_in"] or not _qs.get("draft_in_chosen"):
            qr.save_settings(tenant_id, dict(_qs, draft_in=f["draft_in"], draft_in_chosen=True), who)
    # 22 Dec 2026: the template HubSpot publishes "Quote prepared in HubSpot" quotes with.
    if f.get("quote_template"):
        s["quote_template"] = re.sub(r"[^0-9A-Za-z_-]", "", f.get("quote_template") or "")[:40]
    # Gap 1 (19 Dec 2026): where new deals go, and the stage a won deal moves to.
    try:
        pipes = H.deal_pipelines(link)
    except H.HubSpotError as e:
        print("⚠️ hubspot settings pipelines:", e)
        pipes = None
    if pipes is not None:
        pipe_id, _, stage_id = (f.get("deal_place") or "").partition("|")
        p = next((p for p in pipes if p["id"] == pipe_id), None)
        if p and any(x["id"] == stage_id for x in p["open"]):
            s["deal_pipeline"], s["deal_stage"] = pipe_id, stage_id
        won = f.get("won_stage") or ""
        s["won_stage"] = won if p and any(x["id"] == won and x["won"] for x in p["closed"]) else ""
    s["setup_done"] = True
    H.save_settings(tenant_id, s)
    flash("HubSpot settings saved. Changes apply to the next quote; anything already sent stays as it is.", "success")
    return redirect(url_for("hubspot.page"))


@hubspot_bp.route("/integrations/hubspot/read-now", methods=["POST"])
@team_feature("channels.page")
def read_now():
    customer, tenant_id, err = _guard()
    if err:
        return err
    if not H.active_link(tenant_id):
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify({"ok": False, "error": "HubSpot isn't connected."}), 400
        return redirect(url_for("hubspot.page"))
    started = H.start_sync(tenant_id)
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify({"ok": True, "started": started, "sync": H.sync_status(tenant_id)})
    return redirect(url_for("hubspot.page") + "#hs-sync")


@hubspot_bp.route("/integrations/hubspot/sync/status", methods=["GET"])
@team_feature("channels.page")
def sync_status():
    customer, tenant_id, err = _guard()
    if err:
        return jsonify({"ok": False}), 403
    st = H.sync_status(tenant_id)
    link = H.link_for(tenant_id) or {}
    return jsonify({"ok": True, "sync": st, "count": (link.get("settings") or {}).get("items_count")})


# ── Sync status page ────────────────────────────────────────────────────────

# state: (label, heading, text, colour, dot)
SYNC_LOOKS = {
    "ok": ("Up to date", "Your products are up to date",
           "PhiXtra follows every change you make in HubSpot by itself.", "#1746C7", "#7CF5B5"),
    "first": ("Reading", "PhiXtra is reading your products",
              "This is the first time, so it can take a few minutes. You can leave this page.", "#1746C7", "#7CF5B5"),
    "late": ("Delayed", "HubSpot is taking longer than usual",
             "PhiXtra keeps working and is trying again. You don't need to do anything.", "#9A4B00", "#FFD479"),
    # No pause on approving and sending here: left out by the owner, 25 Dec 2026.
    "old": ("Not up to date", "PhiXtra couldn't check your prices for over an hour",
            "PhiXtra is trying again by itself. Until HubSpot answers, check the prices on a quotation before you approve it.",
            "#A3202B", "#FFB3B3"),
    "fields": ("Check your fields", "Your products have stopped updating", "", "#9A4B00", "#FFD479"),
    "reconnect": ("Not connected", "Reconnect HubSpot to carry on",
                  "PhiXtra no longer has access to your HubSpot account. Sign in to HubSpot again.", "#0B1D40", "#FF9C82"),
}


def _sync_ago(minutes) -> str:
    if minutes is None:
        return "Not yet"
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''} ago" if minutes else "Just now"
    h, m = divmod(minutes, 60)
    if h < 24:
        return f"{h} hour{'s' if h != 1 else ''}" + (f" {m} minute{'s' if m != 1 else ''}" if m else "") + " ago"
    return f"{h // 24} day{'s' if h // 24 != 1 else ''} ago"


def sync_view(tenant_id: int, link: dict) -> dict:
    """What the sync status page shows, from what the sync itself recorded."""
    from zoneinfo import ZoneInfo
    import staff_activity
    st = link.get("sync_state") or {}
    at = HM._when(st.get("checked_at"))
    mins = max(0, int((HM._now() - at).total_seconds() // 60)) if at else None
    if link["status"] != "active":
        state = "reconnect"
    elif mins is None:
        state = "first"
    elif st.get("map_problem"):
        state = "fields"
    elif mins < 15 and (st.get("error") or st.get("feed_problem") or any(
            (HM._now() - (HM._when(str(st.get(k)).split("|")[0]) or HM._now())).total_seconds() > 60
            for k in HM.M.PENDING if st.get(k))):
        state = "late"                            # a change is still to be saved: not up to date
    else:
        state = "ok" if mins < 15 else ("late" if mins <= 60 else "old")
    label, title, text, colour, dot = SYNC_LOOKS[state]
    try:
        tz = ZoneInfo(staff_activity.tenant_tz_name(tenant_id))
    except Exception:
        tz = ZoneInfo("Europe/London")
    today = HM._now().astimezone(tz).date()

    def when(t):
        t = t.astimezone(tz)
        return ("Today" if t.date() == today else f"{t.day} {t.strftime('%b')}") + t.strftime(", %H:%M")
    errors = [{"at": when(HM._when(e["at"])), "text": e["text"]} for e in reversed(st.get("errors") or [])]
    if state == "reconnect" and not errors:
        errors = [{"at": when(link["updated_at"]), "text": HM.REFUSED}]
    if state == "fields":
        errors.insert(0, {"at": "Now", "text": st["map_problem"]})
    # Where the marker stands: the three parts of the scale are 1 : 1.6 : 1 wide.
    pin = None
    if mins is not None:
        a, b = 100 / 3.6, 160 / 3.6
        pin = mins / 15 * a if mins < 15 else (a + (mins - 15) / 45 * b if mins <= 60 else a + b + min((mins - 60) / 120, 1) * a)
        pin = round(min(max(pin, 3), 97), 1)
    return {"state": state, "label": label, "title": title, "text": text or st.get("map_problem") or "", "colour": colour,
            "dot": dot, "ago": _sync_ago(mins), "part": None if mins is None else (0 if mins < 15 else 1 if mins <= 60 else 2),
            "pin": pin, "count": HM.M.count(tenant_id, HM.OBJ), "errors": errors}


@hubspot_bp.route("/integrations/hubspot/sync", methods=["GET"])
@team_feature("channels.page")
def sync_page():
    customer, tenant_id, err = _guard()
    if err:
        return err
    link = H.link_for(tenant_id)
    if not link or link["status"] == "disconnected":
        return redirect(url_for("hubspot.page"))
    return render_template("portal/_hubspot_sync_panel.html" if request.args.get("part") else "portal/hubspot_sync.html",
                           customer=customer, v=sync_view(tenant_id, link))


def _kept_back(tenant_id: int):
    """HubSpot products no longer used: the products switched off and kept come back."""
    try:
        import product_hold
        product_hold.release(tenant_id)
    except Exception as e:
        print(f"⚠️ hubspot products kept back {tenant_id}:", e)


@hubspot_bp.route("/integrations/hubspot/products-off", methods=["POST"])
@team_feature("channels.page")
def products_off():
    """'Use these instead' in Where your products come from (21 Dec 2026): stop using
    the HubSpot products and use the kept ones again."""
    customer, tenant_id, err = _guard()
    if err:
        return err
    link = H.link_for(tenant_id)
    if link and (link.get("settings") or {}).get("products_from") == "hubspot":
        H.save_settings(tenant_id, {"products_from": ""})
        _kept_back(tenant_id)
    threading.Thread(target=H.remove_items, args=(tenant_id,), daemon=True).start()
    flash("Your products come from where they did before HubSpot again. Your HubSpot products are no longer used.", "success")
    nxt = request.form.get("next") or ""
    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("portal.products"))


@hubspot_bp.route("/integrations/hubspot/disconnect", methods=["POST"])
@team_feature("channels.page")
def disconnect():
    customer, tenant_id, err = _guard()
    if err:
        return err
    H.disconnect(tenant_id)
    flash("HubSpot disconnected and PhiXtra's copy of your HubSpot data deleted. Contacts, deals and quotes already in HubSpot stay there.", "success")
    return redirect(url_for("hubspot.page"))
