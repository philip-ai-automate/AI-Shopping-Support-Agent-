"""
portal_app.py — Phase 1 portal entry point (portal.phixtra.com)
This file only wires blueprints together. No business logic here.
app.py (keys.phixtra.com) is completely separate and untouched.
"""
import os
import re
import html as _html
import psycopg2.extras
from flask import Flask
from markupsafe import Markup
from dotenv import load_dotenv

load_dotenv()


def create_app():
    flask_app = Flask(__name__, template_folder="templates", static_folder="static")
    flask_app.secret_key = os.getenv("PORTAL_SECRET_KEY", "change-this-secret-in-env")
    # 26 Nov 2026 (user): once signed in, the PhiXtra app stays signed in.
    # Only app sessions are made permanent (portal_routes._app_stays_signed_in);
    # browser logins still end when the browser closes. Removing a team
    # member still logs them out at once (_refresh_team_member_access).
    from datetime import timedelta as _td
    flask_app.config["PERMANENT_SESSION_LIFETIME"] = _td(days=3650)
    # Form security (CSRF): every form/action needs this session's token (QA Lead, live 25 Nov 2026)
    import csrf_protect
    csrf_protect.init_app(flask_app)
    # WhatsApp account health in the business portal (24 Nov 2026): bar, popup, Dashboard, WhatsApp Connect
    import wa_health as _wa_health
    _wa_health.register_portal(flask_app)
    # Switching a newly connected WhatsApp number on with Meta (30 Dec 2026)
    import wa_register as _wa_register
    flask_app.register_blueprint(_wa_register.wa_register_bp)
    # Excel sheet / Google Sheet needs reconnecting (27 Dec 2026): Dashboard, bar on the other pages
    import sheet_notices as _sheet_notices
    _sheet_notices.register(flask_app, _wa_health.logged_in_tenant)
    # One connection status design for every connection, and every problem on the Dashboard (28 Dec 2026)
    import conn_status as _conn_status
    _conn_status.register(flask_app, _wa_health.logged_in_tenant)
    flask_app.register_blueprint(_conn_status.conn_status_bp)
    _conn_status.start()
    # Page templates go live as soon as the file is saved, no restart (16 Nov 2026).
    flask_app.config["TEMPLATES_AUTO_RELOAD"] = True
    flask_app.jinja_env.auto_reload = True

    from portal_routes import portal_bp
    from portal_admin_routes import portal_admin_bp
    from portal_facebook_routes import facebook_bp
    from calls_routes import calls_bp
    from buffer_routes import buffer_bp
    from ai_design_routes import social_bp
    from upload_design_routes import upload_bp
    from social_calendar_routes import socialcal_bp
    from mailbox_routes import mailbox_bp
    from email_channel_routes import email_channel_bp   # Channels › Email (6 Dec 2026)
    from stage_followups_routes import sfu_bp            # AI Agent follow-up guides (8 Dec 2026)
    from bookings_routes import bookings_bp
    from school_routes import school_bp
    from portal_routes_estate import estate_bp

    # Database updates no longer run on every start (16 Nov 2026): on a restart one
    # waited on a lock and froze the whole portal for 5 minutes. They run from
    # run_migrations.py (deploy_portal.sh) with a 3-second lock limit instead.
    # PHIXTRA_STARTUP_MIGRATIONS=1 in .env brings back the old way.
    if os.getenv("PHIXTRA_STARTUP_MIGRATIONS") == "1":
        import run_migrations
        run_migrations.run_all()

    flask_app.register_blueprint(portal_bp)
    flask_app.register_blueprint(portal_admin_bp, url_prefix="/admin")
    flask_app.register_blueprint(facebook_bp)
    flask_app.register_blueprint(calls_bp)
    flask_app.register_blueprint(buffer_bp)
    flask_app.register_blueprint(social_bp)
    flask_app.register_blueprint(upload_bp)
    flask_app.register_blueprint(socialcal_bp)
    flask_app.register_blueprint(mailbox_bp)
    flask_app.register_blueprint(email_channel_bp)
    flask_app.register_blueprint(sfu_bp)
    from ask_phixtra import ask_bp            # Ask PhiXtra help panel (2026-11-18)
    flask_app.register_blueprint(ask_bp)
    from xero_routes import xero_bp           # Integration › Xero (2026-11-10)
    flask_app.register_blueprint(xero_bp)
    from hubspot_routes import hubspot_bp     # Settings › Integrations + HubSpot (2026-12-19)
    flask_app.register_blueprint(hubspot_bp)
    from bc_routes import bc_bp               # Integrations › Business Central (2026-12-21)
    flask_app.register_blueprint(bc_bp)
    from excel_routes import excel_bp         # Integrations › Excel on OneDrive and SharePoint (2026-12-21)
    flask_app.register_blueprint(excel_bp)
    from gsheets_routes import gsheets_bp     # Integrations › Google Sheets (2026-12-21)
    flask_app.register_blueprint(gsheets_bp)
    from google_login_routes import google_login_bp   # Sign up / log in with Google (2026-12-21)
    flask_app.register_blueprint(google_login_bp)
    from two_step_routes import two_step_bp           # Two-step login (2026-12-27)
    flask_app.register_blueprint(two_step_bp)
    from qbo_routes import qbo_bp             # Integration › QuickBooks (2026-11-10)
    flask_app.register_blueprint(qbo_bp)
    from sage_routes import sage_bp           # Integration › Sage (2026-11-10)
    flask_app.register_blueprint(sage_bp)
    from report_builder_routes import reports_bp   # Reports › report builder R1 (2026-11-19)
    flask_app.register_blueprint(reports_bp)
    from about_business_routes import about_bp     # AI Agent › About your business (2026-11-22)
    flask_app.register_blueprint(about_bp)
    from setup_wizard import wizard_bp             # the 9-step setup for new phixtra.com sign-ups (2027-01-01)
    flask_app.register_blueprint(wizard_bp)
    from agent_test_routes import agent_test_bp    # AI Agent > Test your AI Agent (2026-12-28)
    flask_app.register_blueprint(agent_test_bp)
    from rfq_routes import rfq_bp                  # Autonomous RFQ Agent (2026-12-17)
    flask_app.register_blueprint(rfq_bp)
    from contact_names import contact_names_bp     # who wrote the email (2026-12-10)
    flask_app.register_blueprint(contact_names_bp)
    from guardrail_inbox_routes import guardrail_inbox_bp   # Inbox › AI Agent hand-over box + saved answers (2026-12-10)
    flask_app.register_blueprint(guardrail_inbox_bp)
    from fact_check_routes import fact_check_bp   # Admin > Fact check + "Your buyers asked about this" (2026-12-26)
    flask_app.register_blueprint(fact_check_bp)
    # AI outreach drafts in Outlook (2026-11-04, PhiXtra pilot): CRM › AI Email Drafts.
    import outreach_drafts
    flask_app.register_blueprint(outreach_drafts.outreach_bp)
    outreach_drafts.start_loop()
    # AI Lead Qualification (2026-10-30): reads WhatsApp / website chats once the buyer pauses.
    import lead_qualify
    lead_qualify.start()
    # Discounts in Chat Phase 2 (11 Nov 2026): Used / Expired checked in Shopify every 30 minutes.
    import chat_discounts
    chat_discounts.start()
    # "AI Agent showed …" lines on leads linked to website chats (13 Nov 2026).
    import chat_products_shown
    chat_products_shown.start()
    # Quotations › Requests (2026-10-30): "did you send it?" alerts when a request's time is up.
    import quote_requests
    quote_requests.start()
    # A product on a waiting quotation is no longer available (25 Dec 2026): the customer is told and asked.
    import quote_unavailable
    quote_unavailable.start()
    # Customer details from the connected app (26 Dec 2026): HubSpot, Xero, QuickBooks, Sage, Business Central.
    import customer_sync
    customer_sync.start()
    from customer_sync_routes import customer_sync_bp
    flask_app.register_blueprint(customer_sync_bp)
    # B2B fair use (2026-10-31): warn PhiXtra when a B2B business passes 80% of its AI replies.
    import fair_use
    fair_use.start()
    # AI message alerts the owner chooses on Buy Credits (7 Dec 2026).
    import ai_alerts
    ai_alerts.start()
    import i2q_billing
    i2q_billing.start()      # Image to Quotation unread-photos reminder (14 Dec 2026)
    # Website "Add to quote" + quote list (2026-10-31, Quotations Phase 4): public, own checks.
    from quote_public import quote_public_bp
    flask_app.register_blueprint(quote_public_bp)
    # Online quotations (2026-11-10): the buyer's private quote link /q/<token>.
    from quote_online import quote_online_bp
    flask_app.register_blueprint(quote_online_bp)
    flask_app.register_blueprint(bookings_bp)
    from accounts_routes import accounts_bp
    flask_app.register_blueprint(accounts_bp)
    from lead_finder_routes import leadfinder_bp
    flask_app.register_blueprint(leadfinder_bp)
    flask_app.register_blueprint(school_bp, url_prefix="/school")
    flask_app.register_blueprint(estate_bp)
    # "Try it yourself" Seller side: /demo/<slug> login + demo-visitor lock
    from demo_visitor import demo_bp, enforce_demo_lock, demo_bar_context
    flask_app.register_blueprint(demo_bp)
    # PhiXtra for Shopify (2026-11-01, Step 1 Part 1: install & connect).
    import shopify_app
    if os.getenv("PHIXTRA_STARTUP_MIGRATIONS") == "1":
        shopify_app.ensure_tables()       # else run_migrations.py does it
    flask_app.register_blueprint(shopify_app.shopify_bp)
    flask_app.register_blueprint(shopify_app.shopify_root_bp)
    flask_app.before_request(enforce_demo_lock)

    # phixtra.com/pricing reads its prices and comparison table from here
    # (pricing_lines.py, 25 Nov 2026). Public, read-only, cached 60 s.
    @flask_app.route("/public/pricing.json")
    def public_pricing_json():
        from flask import Response
        import pricing_lines
        try:
            body = pricing_lines.feed()
        except Exception as e:
            print("⚠️ /public/pricing.json:", e)
            return Response('{"error":"unavailable"}', status=503, mimetype="application/json")
        resp = Response(body, mimetype="application/json")
        resp.headers["Cache-Control"] = "public, max-age=60"
        return resp

    # Who's Online (portal_presence): real page opens/actions, once a minute per person
    import portal_presence
    from flask import request as _pr_req, session as _pr_sess
    flask_app.before_request(lambda: portal_presence.record(_pr_req, _pr_sess))

    # Access log (Shopify 7A item 15, 7 Nov 2026): who opened / exported a buyer's record
    import access_log
    flask_app.after_request(access_log.after_request)
    flask_app.context_processor(demo_bar_context)

    # Feature -> Plans/Roles update policy (feature_access.py + plan_catalog.py,
    # 25 Nov 2026): the Plan editor's list follows the live menu; a brand-new
    # key is PENDING (on no plan, hidden from businesses) until an admin
    # chooses plans in Admin › Plans. Then log anything that doesn't line up.
    # Warns only here — deploy_portal.sh is what stops a bad update.
    try:
        from db import get_db_connection
        from feature_access import check_feature_access, PLAN_LOCK_CODE_PATHS
        from portal_routes import PLAN_FEATURE_CATALOG, PLAN_EDITOR_CATALOG, ROLE_FORM_GRID, PLAN_ONLY_FEATURE_KEYS
        import plan_catalog
        _pc = plan_catalog.sync_state(flask_app, PLAN_EDITOR_CATALOG, get_db_connection, PLAN_LOCK_CODE_PATHS)
        if _pc.get("new"):
            print(f"🆕 New plan features (see Admin › Plans): {', '.join(_pc['new'])}")
        if _pc.get("changed"):
            print(f"✏️ Plan features renamed or moved with the menu: {', '.join(_pc['changed'])}")
        if _pc.get("removed"):
            print(f"🗑️ Plan features no longer in the portal: {', '.join(_pc['removed'])}")
        for p in plan_catalog.check(flask_app, PLAN_EDITOR_CATALOG, PLAN_LOCK_CODE_PATHS)["blocking"]:
            print(f"⛔ PLAN CHECK — {p['area']}: {p['item']} — {p['fix']}")
        problems = check_feature_access(flask_app, PLAN_FEATURE_CATALOG, ROLE_FORM_GRID,
                                        PLAN_ONLY_FEATURE_KEYS, code_paths=PLAN_LOCK_CODE_PATHS)
        for p in problems:
            print(f"⚠️ FEATURES NOT IN ROLES — {p['area']}: {p['item']} — {p['fix']}")
    except Exception as e:
        print("⚠️ Feature/Roles check could not run:", e)

    @flask_app.template_filter("who")
    def _who(label, key=None):
        """{{ name|who }} / {{ name|who(key) }} — hides the owner's name from team members."""
        from portal_routes import display_actor
        return display_actor(label, key)

    @flask_app.template_filter("changed_by")
    def _changed_by(value):
        """Label for a stored "customer:<email>" / "team_member:<email>" actor.
        Team members never see the account owner's identity (company portal —
        user 2026-09-27), so an owner change reads as the company name."""
        from flask import session as _s, g as _gg
        v = str(value or "")
        kind, _, who = v.partition(":")
        if kind == "customer" and _s.get("team_member_id"):
            me = getattr(_gg, "_cached_portal_customer", None) or {}
            return me.get("tenant_name") or me.get("tenant_domain") or "the business"
        return who or v

    @flask_app.template_filter("with_plus")
    def _with_plus(value):
        """Prefix '+' only if not already present. Meta's display_phone_number
        comes back already formatted with a leading '+' — templates that did
        `+{{ display_phone_number }}` produced a literal double '++'."""
        s = str(value or "")
        return s if s.startswith("+") else f"+{s}"

    @flask_app.template_filter("phone_display")
    def _phone_display(value):
        """One on-screen format for phone numbers: +<country code><number>.
        Deals/contacts are stored in mixed formats ('234…', '+234…',
        '+234-803-…', Nigerian local '080…'); this only changes how they
        LOOK, never what's stored or matched (2026-09-28). Empty → ''."""
        import re as _re_pd
        digits = _re_pd.sub(r"\D", "", str(value or ""))
        if not digits:
            return ""
        if digits.startswith("0"):
            # Local number with no country code: shown as typed, never
            # guessed (any-country rule, 2026-09-28).
            return digits
        return "+" + digits

    @flask_app.template_filter("richtext")
    def _richtext(value):
        """Plain-text -> safe HTML for admin-authored copy (e.g. feature
        release pitch notes/demo instructions). All text is HTML-escaped
        first, then a tiny markup subset is applied line-by-line:
          - blank line   -> paragraph break
          - '- ' / '* '  -> bullet list item
          - '### '       -> small subheading
        Lets admins write '- point one' / '### Talking points' in a plain
        <textarea> and have it render as real headings/bullets, without
        allowing arbitrary HTML injection."""
        text = (value or "").strip()
        if not text:
            return Markup("")
        parts = []
        list_buf = []

        def _flush_list():
            if list_buf:
                items = "".join(f"<li>{_html.escape(li)}</li>" for li in list_buf)
                parts.append(f"<ul class='rt-list'>{items}</ul>")
                list_buf.clear()

        for block in re.split(r"\n\s*\n", text):
            for line in block.split("\n"):
                line = line.strip()
                if not line:
                    continue
                if line.startswith("### "):
                    _flush_list()
                    parts.append(f"<div class='rt-subhead'>{_html.escape(line[4:])}</div>")
                elif line.startswith(("- ", "* ")):
                    list_buf.append(line[2:])
                else:
                    _flush_list()
                    parts.append(f"<p>{_html.escape(line)}</p>")
            _flush_list()
        return Markup("".join(parts))

    from flask import request, redirect

    @flask_app.before_request
    def _subdomain_redirect():
        """Redirect subdomains to their blueprint prefix."""
        host = request.host.split(":")[0]
        if host == "school.phixtra.com" and not request.path.startswith("/school"):
            new_path = "/school" + request.path
            qs = ("?" + request.query_string.decode()) if request.query_string else ""
            return redirect(new_path + qs, code=302)
        if host == "home.phixtra.com" and not request.path.startswith("/estate"):
            new_path = "/estate" + request.path
            qs = ("?" + request.query_string.decode()) if request.query_string else ""
            return redirect(new_path + qs, code=302)

    @flask_app.before_request
    def _refresh_team_member_access():
        """A team member's role permissions used to be copied into the session
        once, at login — so unticking a permission, changing their role,
        deactivating or removing them only took effect after they logged out
        (found 2026-09-26). Re-read them on every request instead, for every
        blueprint. Deactivated/removed → logged out straight away. A database
        error keeps the session as it was rather than logging everyone out."""
        from flask import session, flash, url_for
        tm_id = session.get("team_member_id")
        if not tm_id or request.endpoint == "static":
            return None
        try:
            from db import get_db_connection
            from portal_routes import _parse_json_maybe_role
            conn = get_db_connection()
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute("""
                SELECT tm.is_active, tm.role_id, tm.department_id, r.permissions
                FROM team_members tm
                JOIN customers c ON c.id = %s AND c.tenant_id = tm.tenant_id
                LEFT JOIN tenant_roles r ON r.id = tm.role_id AND r.tenant_id = tm.tenant_id
                WHERE tm.id = %s
            """, (int(session.get("customer_id") or 0), int(tm_id)))
            row = cur.fetchone()
            cur.close(); conn.close()
        except Exception as e:
            print("⚠️ _refresh_team_member_access error:", e)
            return None
        if not row or not row["is_active"]:
            session.clear()
            flash("Your team account is no longer active. Contact your business owner.", "warning")
            return redirect(url_for("portal.login"))
        session["team_member_role_id"] = row["role_id"]
        session["team_member_dept_id"] = row["department_id"]
        session["team_member_permissions"] = _parse_json_maybe_role(row["permissions"]) if row["role_id"] else {}
        return None

    @flask_app.context_processor
    def _inject_staff_can_open():
        """staff_can_open('portal.orders') for the side menu: True for the
        account owner, and for a team member only if their role holds one of
        the permissions that page is labelled with (feature_access.py) — the
        same labels the page itself enforces, so the menu can never show a
        staff member a link that just bounces them back to the Inbox."""
        from flask import session
        from feature_access import route_access, TEAM, TEAM_ANY

        def staff_can_open(endpoint):
            # Shop-only (B2C) pages: hidden for every business (16 Dec 2026).
            try:
                from portal_routes import B2C_HIDDEN_ENDPOINTS
                if endpoint in B2C_HIDDEN_ENDPOINTS:
                    return False
            except Exception:
                pass
            # A page whose ticks are all still waiting for plans (plan_catalog)
            # is hidden from every business; PhiXtra staff opening the
            # account from Admin still see it, to try it out.
            if not session.get("impersonate_customer_id"):
                try:
                    import plan_catalog
                    if plan_catalog.endpoint_hidden(flask_app, endpoint):
                        return False
                except Exception:
                    pass
            if not session.get("team_member_id"):
                return True
            view = flask_app.view_functions.get(endpoint)
            kind, keys = route_access(view)
            if kind == TEAM_ANY:
                return True
            if kind != TEAM:
                return False
            perms = session.get("team_member_permissions") or {}
            return any(perms.get(k) for k in keys)

        def staff_can(feature_key):
            """Button-level check for actions whose route accepts several
            keys (e.g. bulk actions: delete vs edit). Owner always True."""
            if not session.get("team_member_id"):
                return True
            perms = session.get("team_member_permissions") or {}
            return bool(perms.get(feature_key))
        def plan_hidden(feature_key):
            """True while a plan tick is still waiting for plans (plan_catalog):
            templates hide the item completely — no link, no padlock."""
            try:
                from portal_routes import B2C_HIDDEN_KEYS
                if feature_key in B2C_HIDDEN_KEYS:
                    return True
            except Exception:
                pass
            if session.get("impersonate_customer_id"):
                return False
            try:
                import plan_catalog
                return feature_key in plan_catalog.pending_keys()
            except Exception:
                return False
        return {"staff_can_open": staff_can_open, "staff_can": staff_can, "plan_hidden": plan_hidden}

    @flask_app.before_request
    def _close_pending_pages():
        """A page whose ticks are all still waiting for plans is closed to
        businesses (typed-in links too) until an admin chooses plans."""
        from flask import session, url_for
        ep = request.endpoint
        if not ep or ep == "static" or not session.get("portal_logged_in") \
                or session.get("impersonate_customer_id") or ep == "portal.dashboard":
            return None
        try:
            import plan_catalog
            if plan_catalog.endpoint_hidden(flask_app, ep):
                return redirect(url_for("portal.dashboard"))
        except Exception as e:
            print("⚠️ _close_pending_pages:", e)
        return None

    @flask_app.context_processor
    def _inject_sms_enabled():
        """SMS_ENABLED for templates: the one on/off switch for everything SMS
        (menu, Sales Pipeline SMS bits, SMS consent row, SMS wording).
        Lives in portal_routes.py; off since 2026-09-28."""
        from portal_routes import SMS_ENABLED, VIDEO_TUTORIALS_ON
        return {"SMS_ENABLED": SMS_ENABLED, "VIDEO_TUTORIALS_ON": VIDEO_TUTORIALS_ON}

    @flask_app.context_processor
    def _inject_bookings_connected():
        """bookings_connected for the side menu (2026-11-03, user): the CRM
        "Demos" item shows only once the business has connected Microsoft
        Bookings (connected, or connected but asked to reconnect)."""
        from flask import session, g
        if not hasattr(g, "_bookings_connected"):
            g._bookings_connected = False
            cid = session.get("impersonate_customer_id") or session.get("customer_id")
            if session.get("portal_logged_in") and cid:
                try:
                    from db import get_db_connection
                    conn = get_db_connection(); cur = conn.cursor()
                    try:
                        cur.execute("""SELECT EXISTS (SELECT 1 FROM booking_connections b
                                         JOIN customers c ON c.tenant_id = b.tenant_id
                                        WHERE c.id = %s AND b.status IN ('active','needs_reconnect'))""", (cid,))
                        g._bookings_connected = bool(cur.fetchone()[0])
                    finally:
                        cur.close(); conn.close()
                except Exception as e:
                    print("⚠️ bookings_connected:", e)
        return {"bookings_connected": g._bookings_connected}

    # ── Global template context: inject current customer so every template,
    #    including base.html, can access avatar_data, first_name, etc.
    from flask import session as _session, g as _g

    @flask_app.context_processor
    def inject_current_customer():
        """Make `_portal_customer` available in every template when logged in.

        A Shared Team Inbox login keeps session["customer_id"] pointed at the
        ACCOUNT OWNER's row (so every other route's tenant_id resolution
        works unchanged — see login()/portal_routes.py). Without the check
        below, a logged-in team member would see the OWNER's name/avatar in
        their own sidebar. When session["team_member_id"] is set, build the
        identity from team_members instead, keeping tenant_domain/tenant_name
        from the shared tenant."""
        if not _session.get("portal_logged_in"):
            return {"_portal_customer": None}
        cid = _session.get("impersonate_customer_id") or _session.get("customer_id")
        if not cid:
            return {"_portal_customer": None}
        tm_id = _session.get("team_member_id")
        # Cache on g so we only hit the DB once per request
        if not hasattr(_g, "_cached_portal_customer"):
            try:
                from db import get_db_connection
                conn = get_db_connection()
                cur  = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
                if tm_id:
                    cur.execute("""
                        SELECT tm.id, tm.name AS first_name, '' AS last_name, tm.email,
                               tm.avatar_data, NULL AS phone_number, NULL AS timezone,
                               FALSE AS notif_billing, FALSE AS notif_usage, FALSE AS notif_marketing,
                               TRUE AS email_verified, tm.is_active, tm.created_at,
                               t.domain AS tenant_domain, t.name AS tenant_name, t.id AS tenant_id,
                               TRUE AS is_team_member,
                               COALESCE(NULLIF(TRIM(tm.first_name), ''), SPLIT_PART(TRIM(tm.name), ' ', 1)) AS greeting_name,
                               r.name AS role_name,
                               TRIM(COALESCE(o.first_name, '') || ' ' || COALESCE(o.last_name, '')) AS owner_name,
                               o.email AS owner_email
                        FROM team_members tm
                        JOIN tenants t ON t.id = tm.tenant_id
                        LEFT JOIN tenant_roles r ON r.id = tm.role_id AND r.tenant_id = tm.tenant_id
                        LEFT JOIN customers o ON o.id = %s AND o.tenant_id = tm.tenant_id
                        WHERE tm.id = %s
                    """, (int(cid), int(tm_id)))
                else:
                    cur.execute("""
                        SELECT c.id, c.first_name, c.last_name, c.email,
                               c.avatar_data, c.phone_number, c.timezone,
                               c.notif_billing, c.notif_usage, c.notif_marketing,
                               c.email_verified, c.is_active, c.created_at,
                               t.domain AS tenant_domain, t.name AS tenant_name, t.id AS tenant_id,
                               FALSE AS is_team_member, c.first_name AS greeting_name, NULL AS role_name,
                               TRIM(COALESCE(c.first_name, '') || ' ' || COALESCE(c.last_name, '')) AS owner_name,
                               c.email AS owner_email
                        FROM customers c
                        JOIN tenants t ON t.id = c.tenant_id
                        WHERE c.id = %s
                    """, (int(cid),))
                row = cur.fetchone()
                cur.close(); conn.close()
                _g._cached_portal_customer = row
            except Exception as e:
                print("⚠️ inject_current_customer error:", e)
                _g._cached_portal_customer = None
        return {"_portal_customer": _g._cached_portal_customer}

    @flask_app.context_processor
    def inject_support_whatsapp():
        """The "Need help?" button's WhatsApp number (PHIXTRA_SUPPORT_WHATSAPP,
        the one place it's set). Empty when unset, or on the PhiXtra Support
        account itself, so the button never tells support staff to message
        their own number."""
        digits = "".join(ch for ch in os.getenv("PHIXTRA_SUPPORT_WHATSAPP", "") if ch.isdigit())
        if not digits or not _session.get("portal_logged_in"):
            return {"support_whatsapp": ""}
        cid = _session.get("impersonate_customer_id") or _session.get("customer_id")
        if not hasattr(_g, "_cached_support_whatsapp"):
            _g._cached_support_whatsapp = digits
            try:
                from db import get_db_connection
                conn = get_db_connection()
                cur  = conn.cursor()
                cur.execute("""
                    SELECT 1 FROM wa_tenants w JOIN customers c ON c.tenant_id = w.tenant_id
                     WHERE c.id = %s AND regexp_replace(COALESCE(w.display_phone_number, ''), '\\D', '', 'g') = %s
                     LIMIT 1
                """, (int(cid or 0), digits))
                if cur.fetchone():
                    _g._cached_support_whatsapp = ""
                cur.close(); conn.close()
            except Exception as e:
                print("⚠️ inject_support_whatsapp error:", e)
        return {"support_whatsapp": _g._cached_support_whatsapp}

    @flask_app.context_processor
    def inject_has_woocommerce():
        """_has_site: the business has a website key (any platform) — the old
        meaning of _has_woocommerce, still used for website-wide items.
        _has_woocommerce: a real WooCommerce/WordPress shop (not Shopify, Wix…).
        _store_platform: woocommerce / shopify / website / none.
        Detect whether tenant has a WooCommerce plugin connected.
        Tenants with key_type='paid' or 'trial' have a WooCommerce site (Profile B).
        WhatsApp-only tenants (key_type='whatsapp' only) get Profile A — simplified sidebar.
        """
        if not _session.get("portal_logged_in"):
            return {"_has_woocommerce": False}
        cid = _session.get("impersonate_customer_id") or _session.get("customer_id")
        if not cid:
            return {"_has_woocommerce": False}
        if not hasattr(_g, "_cached_has_woocommerce"):
            try:
                from db import get_db_connection
                conn = get_db_connection()
                cur  = conn.cursor()
                cur.execute("SELECT tenant_id FROM customers WHERE id=%s", (int(cid),))
                row = cur.fetchone()
                if not row:
                    cur.close(); conn.close()
                    _g._cached_has_woocommerce = False
                else:
                    tenant_id = int(row[0])
                    cur.execute("""
                        SELECT 1 FROM api_keys
                        WHERE tenant_id=%s AND key_type IN ('paid','trial') AND is_active=TRUE
                        LIMIT 1
                    """, (tenant_id,))
                    has_site = cur.fetchone() is not None
                    # Store platform (2026-11-06): a Shopify store is not a
                    # WooCommerce shop. shopify = Shopify app installed (or
                    # signed up as Shopify); woocommerce = website key and
                    # platform WordPress or not recorded (older sign-ups);
                    # website = Wix / Squarespace / other; none = no website.
                    cur.execute("""SELECT COALESCE(t.website_platform,''),
                                          EXISTS(SELECT 1 FROM shopify_shops s
                                                 WHERE s.tenant_id=t.id AND s.uninstalled_at IS NULL)
                                   FROM tenants t WHERE t.id=%s""", (tenant_id,))
                    prow = cur.fetchone() or ("", False)
                    wp, shop_on = (prow[0] or "").lower(), bool(prow[1])
                    if shop_on or wp == "shopify":
                        platform = "shopify"
                    elif has_site and wp in ("", "wordpress"):
                        platform = "woocommerce"
                    elif has_site:
                        platform = "website"
                    else:
                        platform = "none"
                    # Shopify stores don't use Add products from Excel (an
                    # active list switches their Shopify products off) — the
                    # menu only shows it if one already exists, to remove it.
                    excel_ok = True
                    if platform == "shopify":
                        cur.execute("""SELECT 1 FROM data_sources WHERE tenant_id=%s AND is_active
                                         AND column_map IS NOT NULL LIMIT 1""", (tenant_id,))
                        excel_ok = cur.fetchone() is not None
                    _g._cached_excel_ok = excel_ok
                    _g._cached_has_site = has_site
                    _g._cached_store_platform = platform
                    # Discounts in Chat menu (11 Nov 2026): hidden for B2B businesses.
                    cur.execute("SELECT COALESCE(is_b2b, FALSE) FROM company_profiles WHERE tenant_id=%s", (tenant_id,))
                    _b2b = cur.fetchone()
                    _g._cached_is_b2b = bool(_b2b and _b2b[0])
                    # Discounts in Chat menu (9 Dec 2026): only when a store can
                    # really make the codes: the PhiXtra Shopify app is installed,
                    # or the PhiXtra WooCommerce plugin is connected (it has told
                    # PhiXtra its shop). A WordPress site without the plugin: hidden.
                    disc_ok = bool(shop_on)
                    if not disc_ok:
                        cur.execute("SELECT to_regclass('woo_shops') IS NOT NULL")
                        if cur.fetchone()[0]:
                            cur.execute("""SELECT 1 FROM woo_shops s JOIN api_keys ak ON ak.id = s.api_key_id
                                            WHERE s.tenant_id=%s AND ak.is_active LIMIT 1""", (tenant_id,))
                            disc_ok = cur.fetchone() is not None
                    _g._cached_discounts_menu = disc_ok
                    _g._cached_has_woocommerce = platform == "woocommerce"
                    cur.close(); conn.close()
            except Exception as e:
                print("⚠️ inject_has_woocommerce error:", e)
                _g._cached_has_woocommerce = False
        return {"_has_woocommerce": _g._cached_has_woocommerce,
                "_has_site": getattr(_g, "_cached_has_site", False),
                "_store_platform": getattr(_g, "_cached_store_platform", "none"),
                "_is_b2b": getattr(_g, "_cached_is_b2b", False),
                "_discounts_menu": getattr(_g, "_cached_discounts_menu", False),
                "_excel_products_ok": getattr(_g, "_cached_excel_ok", True)}

    @flask_app.context_processor
    def inject_tenant_features():
        """Inject _tenant_features dict into every template so the nav can gate feature links."""
        if not _session.get("portal_logged_in"):
            return {"_tenant_features": {}}
        cid = _session.get("impersonate_customer_id") or _session.get("customer_id")
        if not cid:
            return {"_tenant_features": {}}
        if not hasattr(_g, "_cached_tenant_features"):
            try:
                import json as _json
                from db import get_db_connection
                conn = get_db_connection()
                cur  = conn.cursor()
                cur.execute("SELECT tenant_id FROM customers WHERE id=%s", (int(cid),))
                row = cur.fetchone()
                if not row:
                    cur.close(); conn.close()
                    _g._cached_tenant_features = {}
                else:
                    cur.execute("SELECT features FROM tenants WHERE id=%s", (int(row[0]),))
                    feat_row = cur.fetchone()
                    cur.close(); conn.close()
                    raw = (feat_row or [None])[0]
                    if isinstance(raw, str):
                        _g._cached_tenant_features = _json.loads(raw) if raw else {}
                    elif isinstance(raw, dict):
                        _g._cached_tenant_features = dict(raw)
                    else:
                        _g._cached_tenant_features = {}
                    # WooCommerce Plugin features: the plan decides, not the
                    # stored flags (see PLUGIN_FEATURE_PLAN_KEYS).
                    from portal_routes import _plugin_features_for_tenant
                    _g._cached_tenant_features.update(_plugin_features_for_tenant(int(row[0])))
            except Exception as e:
                print("⚠️ inject_tenant_features error:", e)
                _g._cached_tenant_features = {}
        return {"_tenant_features": _g._cached_tenant_features}

    @flask_app.context_processor
    def inject_turnstile():
        return {"turnstile_site_key": os.getenv("TURNSTILE_SITE_KEY", "")}

    # Estate portal context processor (inject _re_tenant + _re_inbox_count)
    from portal_routes_estate import inject_re_tenant as _estate_ctx
    flask_app.context_processor(_estate_ctx)

    @flask_app.context_processor
    def inject_is_demo_tenant():
        """True when the logged-in customer belongs to a demo (ambassador sandbox) tenant."""
        if not _session.get("portal_logged_in"):
            return {"_is_demo_tenant": False, "_is_training_tenant": False}
        cid = _session.get("impersonate_customer_id") or _session.get("customer_id")
        if not cid:
            return {"_is_demo_tenant": False, "_is_training_tenant": False}
        if not hasattr(_g, "_cached_is_demo_tenant"):
            try:
                from db import get_db_connection
                conn = get_db_connection()
                cur  = conn.cursor()
                cur.execute("""
                    SELECT t.is_demo, t.is_training FROM tenants t
                    JOIN customers c ON c.tenant_id = t.id
                    WHERE c.id = %s
                """, (int(cid),))
                row = cur.fetchone()
                cur.close(); conn.close()
                _g._cached_is_demo_tenant = bool(row[0]) if row else False
                _g._cached_is_training_tenant = bool(row[1]) if row else False
            except Exception as e:
                print("⚠️ inject_is_demo_tenant error:", e)
                _g._cached_is_demo_tenant = False
                _g._cached_is_training_tenant = False
        return {"_is_demo_tenant": _g._cached_is_demo_tenant,
                "_is_training_tenant": getattr(_g, "_cached_is_training_tenant", False)}

    @flask_app.context_processor
    def inject_inbox_unread():
        """Red Inbox number = chats waiting for a reply on WhatsApp, Messenger
        and Web Chat (16 Nov 2026; was WhatsApp messages since the Inbox was
        last opened). See portal_routes._inbox_waiting."""
        empty = {'_inbox_unread_count': 0, '_inbox_waiting': {'wa': 0, 'fb': 0, 'web': 0, 'total': 0}}
        if not _session.get('portal_logged_in'):
            return empty
        if not (_session.get('impersonate_customer_id') or _session.get('customer_id')):
            return empty
        try:
            from portal_routes import _inbox_waiting
            w = _inbox_waiting()
            return {'_inbox_unread_count': w['total'], '_inbox_waiting': w}
        except Exception as e:
            print("⚠️ inject_inbox_unread error:", e)
            return empty

    @flask_app.context_processor
    def inject_campaign_review_pending():
        """Count pending Interested-reply reviews for the WhatsApp Campaigns
        sidebar badge (Campaign Intelligence — see
        project_wa_campaign_intelligence_proposal memory)."""
        if not _session.get('portal_logged_in'):
            return {'_campaign_review_pending_count': 0}
        cid = _session.get('impersonate_customer_id') or _session.get('customer_id')
        if not cid:
            return {'_campaign_review_pending_count': 0}
        try:
            from db import get_db_connection
            conn = get_db_connection()
            cur  = conn.cursor()
            cur.execute("SELECT tenant_id FROM customers WHERE id=%s", (int(cid),))
            row = cur.fetchone()
            if not row:
                cur.close(); conn.close()
                return {'_campaign_review_pending_count': 0}
            tenant_id = int(row[0])
            cur.execute(
                "SELECT COUNT(*) FROM wa_campaign_reply_reviews WHERE tenant_id=%s AND status='pending'",
                (tenant_id,),
            )
            count = int((cur.fetchone() or [0])[0])
            cur.close(); conn.close()
            return {'_campaign_review_pending_count': count}
        except Exception as e:
            print("⚠️ inject_campaign_review_pending error:", e)
            return {'_campaign_review_pending_count': 0}

    @flask_app.after_request
    def _no_shared_cache(resp):
        # Logged-in pages and downloads (quotation PDFs, exports…) must never
        # be kept by Cloudflare or any other shared cache: it caches .pdf etc.
        # by file type and would hand them to anyone with the link.
        # /static and /vault (public product photos) keep their own caching.
        try:
            from flask import request as _rq
            path = _rq.path or ""
            if not (path.startswith("/static/") or path.startswith("/vault")) and not resp.headers.get("Cache-Control"):
                resp.headers["Cache-Control"] = "private, no-store"
        except Exception:
            pass
        return resp

    return flask_app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5055, debug=False)
