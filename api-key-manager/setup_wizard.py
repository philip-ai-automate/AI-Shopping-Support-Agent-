"""The 9-step setup of Set up your AI Agent (1 Jan 2027, approved mock-up VzFLJo7t5wqiyZYLDtFCPw).

A business that signed up on phixtra.com sees one step at a time until it turns its AI Agent on;
after that the full page (about_business_routes.page) is back. WooCommerce plugin and Shopify
sign-ups keep the page as it was (owner's decision, a later phase).

Every step is saved on its own: only that step's answers change, so drafts on a later step are never
saved before the business has seen them. Where the business is: ai_business_profile.data["wiz"]
= {"max": highest step open, "site": "none" when it has no website, "done": turned on here}.

  POST /ai-agent/about-your-business/step        save one step (JSON)
  POST /ai-agent/about-your-business/website     connect the website and read it (the business pressed the button)
  POST /ai-agent/about-your-business/site-products  read products from the website's product pages
  GET  /ai-agent/about-your-business/state       website + products, asked every few seconds while something is read
  POST /ai-agent/about-your-business/turn-on     everything there? then the AI Agent goes on

Before the AI Agent is on, pressing a channel opens this setup (no locks shown anywhere).
"""
import re

import psycopg2.extras
from flask import Blueprint, g, jsonify, redirect, request, session, url_for

import about_business as AB
import about_business_routes as R
from feature_access import team_feature

wizard_bp = Blueprint("setup_wizard", __name__)

# key, name on the progress card, the page's own step (sections key)
STEPS = [("website", "Website"), ("about", "Business"), ("products", "Products"), ("trade", "Trade terms"),
         ("hours", "Hours"), ("files", "Files"), ("stock", "Stock"), ("handover", "Hand-over"), ("test", "Test")]
KEYS = [k for k, _ in STEPS]
N = len(STEPS)
# The answers each step may change. Hours, payment terms and hand-over rules have their own tables.
FIELDS = {"about": ("business_name", "what", "sells", "do", "bp"),
          "trade": ("moq", "moq_none", "lead", "del", "del_cost", "place_terms", "trade_rt", "warranty"),
          "files": ("files_ok",), "stock": ("stock_reply", "stock_skip")}
# Apps that give the AI Agent its products (never QuickBooks or Sage: they don't).
APPS = {"hubspot": ("HubSpot", "Products"), "xero": ("Xero", "Items"), "excel": ("Excel", "OneDrive or SharePoint"),
        "gsheets": ("Google Sheets", "Your sheet"), "bc": ("Business Central", "Items")}
CHANNELS = {"chat": "website chat", "email": "email", "whatsapp": "WhatsApp", "messenger": "Messenger",
            "mailbox": "your mailbox"}


def top(p: dict) -> int:
    """The highest step that is open (1 to 9)."""
    try:
        return max(1, min(N, int((p.get("wiz") or {}).get("max") or 1)))
    except (TypeError, ValueError):
        return 1


def _apps(customer) -> list:
    from hubspot_routes import _integration_apps
    from portal_routes import _team_member_has_permission
    try:
        rows = _integration_apps(customer, _team_member_has_permission("channels.page"), None)
    except Exception as e:
        print("⚠️ setup steps, apps:", e)
        return []
    by = {r["id"]: r for r in rows}
    return [{"id": k, "name": n, "sub": sub, "logo": by[k]["logo"], "color": by[k]["color"], "url": by[k]["url"],
             "state": by[k]["state"]} for k, (n, sub) in APPS.items() if k in by]


def _price(r) -> str:
    v = r.get("price_min")
    if v is None or v == "":
        return ""
    import selling_currency as SC
    code = (r.get("currency") or "").upper()
    pre = next((c["prefix"] for c in SC.currencies() if c["code"] == code), (code + " ") if code else "")
    try:
        v = float(v)
        return f"{pre}{v:,.2f}" if v else ""
    except (TypeError, ValueError):
        return ""


def _products(cur, tenant_id: int) -> dict:
    prod = AB.product_info(cur, tenant_id)
    src = AB.product_source(tenant_id)
    return {"count": prod["usable"], "app": src.get("app") or "", "from": src.get("from") or "",
            "rows": [{"t": r["title"] or "", "p": _price(r)} for r in prod["rows"][:3]]}


def _site(tenant_id: int) -> dict:
    from portal_routes import _website_progress, _website_source
    s = _website_source(tenant_id)
    if not s:
        return {"on": False}
    pr = _website_progress(tenant_id, s)
    return {"on": True, "url": re.sub(r"^https?://", "", s["url"] or "").rstrip("/"), "read": bool(s.get("last_read_at")),
            "busy": pr["status"] in ("pending", "reading"), "pages": pr["read"], "expected": pr["expected"], "pct": pr["pct"],
            "eta": pr["eta"], "error": (s.get("status_detail") or "") if pr["status"] == "error" else "",
            "products": bool(s.get("read_products"))}


def channel_name() -> str:
    """The channel that was pressed, for the message on the page."""
    return CHANNELS.get((request.args.get("from") or "").lower(), "")


def context(cur, tenant_id: int, customer, p: dict) -> dict:
    """What the page needs to show the steps."""
    first = p.get("do") or []
    return {"max": top(p), "steps": STEPS, "n": N, "apps": _apps(customer), "site": _site(tenant_id),
            "no_site": (p.get("wiz") or {}).get("site") == "none", "products": _products(cur, tenant_id),
            "from": channel_name(), "terms_on": "terms" in first}


def _start(edit=True):
    """(customer, tenant_id, conn, cur, info, prod, p, first, error)"""
    customer, tenant_id, err = R._guard(edit=edit)
    if err:
        return (None,) * 8 + ((jsonify({"ok": False, "error": "Please reload the page and log in again."}), 401),)
    conn, cur = R._db()
    info = AB.business_info(cur, tenant_id)
    if not info["wizard"]:          # turned on in another tab, or not this kind of sign-up
        cur.close(); conn.close()
        return (None,) * 8 + ((jsonify({"ok": False, "reload": url_for("about.page")}), 200),)
    prod = AB.product_info(cur, tenant_id)
    p, first = AB.load(cur, tenant_id, info, prod)
    return customer, tenant_id, conn, cur, info, prod, p, first, None


def _missing(info, p, prod, web, keys) -> list:
    return [x for x in AB.sections(info, p, prod, web, True) if x["status"] == "need" and x["key"] in keys]


@wizard_bp.route("/ai-agent/about-your-business/step", methods=["POST"])
@team_feature(*R.VIEW_KEYS)
def save_step():
    customer, tenant_id, conn, cur, info, prod, p, first, err = _start()
    if err:
        return err
    from portal_routes import _kick_reembed, _store_info_actor
    import setup_extras as SX
    try:
        key = request.form.get("step") or ""
        if key not in KEYS[:-1]:
            return jsonify({"ok": False, "error": "Please reload the page and try again."}), 400
        n = KEYS.index(key) + 1
        if n > top(p):
            return jsonify({"ok": False, "error": "This step opens after the one before it."})
        who = _store_info_actor(customer)["audit_username"]
        formp = AB.from_form(request.form, info, p)
        newp = {k: v for k, v in p.items() if k not in ("_from_store_info", "_old_too_long")}
        newp["model"] = info["model"]
        for f in FIELDS.get(key, ()):
            newp[f] = formp[f]
        wiz = dict(newp.get("wiz") or {})
        msg = ""
        if key == "website":
            if request.form.get("no_site") == "1":
                wiz["site"] = "none"
            elif _site(tenant_id)["on"]:
                wiz.pop("site", None)
            elif wiz.get("site") != "none":
                msg = "Read your website, or press “I don’t have a website”."
        elif key == "hours":
            on, days, errs = SX.hours_from_form(request.form)
            if errs or not on:
                msg = " ".join(errs) or "Choose when your team works."
            else:
                SX.save_hours(tenant_id, True, days, who)
                info["cb_hours"] = AB.cb_hours(tenant_id)
        elif key == "trade" and "payment_terms" in request.form:
            SX.save_payment_terms(tenant_id, request.form.get("payment_terms"), who)
        newp["payment_terms"] = R._payment_terms(tenant_id)
        if not msg:
            miss = _missing(info, newp, prod, None, (key,))
            if miss:
                msg = "Still needed: " + ", ".join(miss[0]["missing"]) + "."
        if not msg and request.form.get("switch_offer") != "1":
            wiz["max"] = max(top(p), n + 1)
        newp["wiz"] = wiz
        AB.save(conn, tenant_id, newp, who, first, keep_old=bool(first and p.get("_old_too_long")))
        R.forget_count(tenant_id)
        if key in ("about", "trade", "hours"):
            _kick_reembed()
        return jsonify({"ok": not msg, "error": msg, "max": top(newp), "terms_on": "terms" in (newp.get("do") or [])})
    finally:
        cur.close(); conn.close()


@wizard_bp.route("/ai-agent/about-your-business/state")
@team_feature(*R.VIEW_KEYS)
def state():
    customer, tenant_id, err = R._guard(edit=False)
    if err:
        return jsonify({"ok": False}), 401
    conn, cur = R._db()
    try:
        return jsonify({"ok": True, "site": _site(tenant_id), "products": _products(cur, tenant_id),
                        "apps": {a["id"]: a["state"] for a in _apps(customer)}})
    finally:
        cur.close(); conn.close()


@wizard_bp.route("/ai-agent/about-your-business/website", methods=["POST"])
@team_feature(*R.EDIT_KEYS)
def website():
    """Connect and read, in one press. Nothing is opened before the business presses the button."""
    customer, tenant_id, conn, cur, info, prod, p, first, err = _start()
    if err:
        return err
    from portal_routes import (_connect_website, _start_website_reader, _store_info_actor, _team_member_has_permission,
                               insert_audit_log)
    try:
        if not R._plan_has(tenant_id, "store.website_connect") or not _team_member_has_permission("store.info_create"):
            return jsonify({"ok": False, "error": "You don’t have permission to connect a website. Ask the account owner."})
        actor = _store_info_actor(customer)
        if not _site(tenant_id)["on"]:
            raw = (request.form.get("url") or "").strip()[:300]
            if not raw:
                return jsonify({"ok": False, "error": "Type your website address first."})
            cur.close(); conn.close()           # nothing waits in the database while the website is opened
            res = _connect_website(tenant_id, raw, actor)
            conn, cur = R._db()
            if not res.get("ok"):
                return jsonify({"ok": False, "error": "We couldn’t read that website: "
                                                      + (res.get("reason") or "check the address and try again") + ""})
        cur.execute("""UPDATE website_sources SET status='pending', status_detail=NULL, stage='finding', pages_read=0,
                              pages_expected=NULL, now_reading=NULL, finished_at=NULL
                        WHERE tenant_id=%s AND status <> 'reading' RETURNING 1""", (tenant_id,))
        go = cur.fetchone()
        conn.commit()
        if go:
            _start_website_reader(tenant_id)
            insert_audit_log(admin_username=actor["audit_username"], action="website_sync_now", tenant_id=tenant_id)
        return jsonify({"ok": True, "site": _site(tenant_id)})
    finally:
        cur.close(); conn.close()


@wizard_bp.route("/ai-agent/about-your-business/site-products", methods=["POST"])
@team_feature(*R.EDIT_KEYS)
def site_products():
    customer, tenant_id, conn, cur, info, prod, p, first, err = _start()
    if err:
        return err
    from portal_routes import _product_sources, _start_website_reader, _store_info_actor, insert_audit_log
    try:
        if not _site(tenant_id)["on"]:
            return jsonify({"ok": False, "need_site": True, "error": "Add your website in step 1 first."})
        ps = _product_sources(tenant_id)
        if ps["lists"]:
            return jsonify({"ok": False, "error": "Your products come from the list you uploaded. Remove that list first to read "
                                                  "them from your website."})
        if ps["shop"]:
            return jsonify({"ok": False, "error": "Your products already come from your shop."})
        cur.execute("""UPDATE website_sources SET read_products=TRUE, status=CASE WHEN status='reading' THEN status ELSE 'pending' END,
                              status_detail=NULL, stage='finding', pages_read=0, pages_expected=NULL, finished_at=NULL
                        WHERE tenant_id=%s""", (tenant_id,))
        conn.commit()
        _start_website_reader(tenant_id)
        insert_audit_log(admin_username=_store_info_actor(customer)["audit_username"], action="website_read_products_on",
                         tenant_id=tenant_id, details={"from": "setup steps"})
        return jsonify({"ok": True, "site": _site(tenant_id)})
    finally:
        cur.close(); conn.close()


@wizard_bp.route("/ai-agent/about-your-business/turn-on", methods=["POST"])
@team_feature(*R.EDIT_KEYS)
def turn_on():
    customer, tenant_id, conn, cur, info, prod, p, first, err = _start()
    if err:
        return err
    from portal_routes import _store_info_actor, insert_audit_log
    try:
        who = _store_info_actor(customer)["audit_username"]
        miss = _missing(info, p, prod, None, KEYS)
        if miss or top(p) < N:
            at = min([KEYS.index(x["key"]) + 1 for x in miss] + ([top(p)] if top(p) < N else []))
            return jsonify({"ok": False, "step": at, "error": ("Still needed: " + ", ".join(miss[0]["missing"]) + ".") if miss
                            else "Finish this step first."})
        newp = {k: v for k, v in p.items() if not k.startswith("_")}
        newp["wiz"] = dict(newp.get("wiz") or {}, done=True)
        newp["payment_terms"] = R._payment_terms(tenant_id)
        newp["model"] = info["model"]
        AB.save(conn, tenant_id, newp, who, first)
        cur.execute("UPDATE tenants SET ai_agent_ready=TRUE WHERE id=%s", (tenant_id,))
        conn.commit()
        R.forget_count(tenant_id)
        insert_audit_log(admin_username=who, action="ai_agent_turned_on", tenant_id=tenant_id, details={"from": "setup steps"})
        return jsonify({"ok": True, "go": url_for("about.page")})
    finally:
        cur.close(); conn.close()


# ── A channel pressed before the AI Agent is on opens the setup ──────────────
_CHANNEL_PAGES = {"portal.settings_chatbox": "chat", "portal.whatsapp_connect": "whatsapp",
                  "facebook.messenger_connect": "messenger", "email_channel.page": "email",
                  "mailbox.page": "mailbox", "mailbox.connect": "mailbox"}
_CONNECTED = {"chat": "SELECT 1 FROM tenants WHERE id=%s AND chatbox_seen_at IS NOT NULL",
              "whatsapp": "SELECT 1 FROM wa_tenants WHERE tenant_id=%s AND active LIMIT 1",
              "messenger": "SELECT 1 FROM fb_pages WHERE tenant_id=%s AND active LIMIT 1",
              "email": "SELECT 1 FROM email_channels WHERE tenant_id=%s AND status <> 'disconnected' LIMIT 1",
              "mailbox": "SELECT 1 FROM mailbox_connections WHERE tenant_id=%s AND status <> 'disconnected' LIMIT 1"}


def _connected(cur, tenant_id: int, ch: str) -> bool:
    for c in ("email", "mailbox") if ch == "mailbox" else (ch,):
        cur.execute(_CONNECTED[c], (tenant_id,))
        if cur.fetchone() is not None:
            return True
    return False


@wizard_bp.before_app_request
def _channel_opens_setup():
    ch = _CHANNEL_PAGES.get(request.endpoint)
    if not ch or request.method != "GET" or request.args.get("status") or not R.setup_page_open():
        return None
    try:
        from portal_routes import _customer_id, _get_customer
        tid = int(_get_customer(_customer_id())["tenant_id"])
        conn, cur = R._db()
        try:
            if not AB.business_info(cur, tid)["wizard"]:
                return None
            on = _connected(cur, tid, ch)
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print("⚠️ channel opens setup:", e)
        return None                 # never in the way of a business because of our own problem
    return None if on else redirect(url_for("about.page", **{"from": ch}))


# ── The pop-up that explains it first (1 Jan 2027, approved mock-up 4hQx7jTBsU8GqpyuefKA26) ──
@wizard_bp.route("/ai-agent/about-your-business/channel")
@team_feature(*R.VIEW_KEYS)
def channel_check():
    """A channel was pressed: explain the process first ({pop: true, …}), or just open it ({pop: false})."""
    ch = request.args.get("ch") or ""
    if request.args.get("to"):
        ch = next((c for e, c in _CHANNEL_PAGES.items() if url_for(e) == request.args["to"]), "")
    if ch not in _CONNECTED or not R.setup_page_open():
        return jsonify({"pop": False})
    customer, tenant_id, err = R._guard(edit=False)
    if err:
        return jsonify({"pop": False})
    conn, cur = R._db()
    try:
        info = AB.business_info(cur, tenant_id)
        if not info["wizard"] or _connected(cur, tenant_id, ch):
            return jsonify({"pop": False})
        cur.execute("SELECT data FROM ai_business_profile WHERE tenant_id=%s", (tenant_id,))
        r = cur.fetchone()
        data = r["data"] if r and isinstance(r["data"], dict) else {}
        return jsonify({"pop": True, "name": CHANNELS[ch], "n": N,
                        "at": top(data) if isinstance(data.get("wiz"), dict) else 1,
                        "go": url_for("about.page", **{"from": ch, "seen": 1})})
    finally:
        cur.close(); conn.close()


@wizard_bp.app_context_processor
def _popup_ctx():
    def channel_popup_data():
        """For base.html: only while this business is in the 9-step setup (known from the menu's number)."""
        if not getattr(g, "setup_wizard_on", False):
            return None
        here = request.endpoint == "about.page"
        frm = (request.args.get("from") or "").lower()
        return {"check": url_for("setup_wizard.channel_check"), "paths": [url_for(e) for e in _CHANNEL_PAGES], "here": here,
                "auto": frm if here and frm in CHANNELS and not request.args.get("seen") else ""}
    return {"channel_popup_data": channel_popup_data}
