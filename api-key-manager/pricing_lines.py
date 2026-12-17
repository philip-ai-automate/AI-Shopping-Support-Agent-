"""
pricing_lines.py — the comparison table on phixtra.com/pricing, built from
the plans (25 Nov 2026, user: "how will the subscription plans on the
website update?").

Before: prices and every ✓ / — on the pricing page were typed into the
website's code a second time (page-phx-pricing.php + inc/phx-pricing-compare.php,
"Change both together"). Now:

  * Each LINE of the comparison lives here (Admin › Plans › Pricing page):
    the wording customers see, its link, its heading, and WHAT DECIDES IT —
      ticks   : ✓ when the plan has all of these Plan editor ticks
      limit   : a plan limit (team members, products …), "Unlimited" for -1
      support : the plan's own support line (Plan editor › Shown on the plan card)
    Admins never tick plans here, so the website can't disagree with what
    businesses really get.
  * The website reads /public/pricing.json (prices + both tables). It caches
    it and keeps the last good copy, so the page never breaks.
  * A line whose worked-out values differ from what the website shows today
    keeps the website's value until an admin either fixes the plan / line or
    presses "Use the plan values" — the website never changes by surprise.

The B2B table has one column per B2B plan. The Retail table has Free / Starter
/ Growth / Scale columns and a Website / WhatsApp / Website + WhatsApp switch,
each switch position reading a different plan.
"""
import json
import time

from db import get_db_connection

Y, N = "✓", "—"

TABLES = {
    "b2b": {
        "title": "B2B",
        "channels": ["all"],
        "columns": [("B2B Starter", {"all": "b2b_starter"}),
                    ("B2B Growth", {"all": "b2b"}),
                    ("B2B Scale", {"all": "b2b_scale"})],
    },
    "one": {          # one plan set for every business (14 Dec 2026)
        "title": "Plans",
        "channels": ["all"],
        "columns": [("Free", {"all": "connect"}), ("Starter", {"all": "one_starter"}),
                    ("Growth", {"all": "one_growth"}), ("Scale", {"all": "one_scale"})],
    },
    "retail": {
        "title": "Retail",
        "channels": ["web", "wa", "both"],
        "columns": [("Free", {"web": "connect", "wa": "connect", "both": "connect"}),
                    ("Starter", {"web": "web_startup", "wa": "starter", "both": "startup_dual"}),
                    ("Growth", {"web": "web_business", "wa": "growth", "both": "business_dual"}),
                    ("Scale", {"web": "web_enterprise", "wa": "pro", "both": "enterprise_dual"})],
    },
}
CHANNEL_NAMES = {"all": "", "web": "Website", "wa": "WhatsApp", "both": "Website + WhatsApp"}

LIMIT_FIELDS = {
    "ai_messages_limit": ("AI messages / month", "num"),
    "staff_limit": ("Team members (staff seats)", "num"),
    "broadcasts_limit": ("WhatsApp broadcasts / month", "num"),
    "products_limit": ("Products", "num"),
    "photos_per_product": ("Photos per product", "num"),
    "ai_designs_limit": ("AI designs / month", "month"),
    "data_sources_limit": ("Excel product files", "num"),
    "i2q_allowance": ("Image to Quotation enquiries / month", "num"),
    "custom_connections": ("Custom app connections (✓ when 1 or more)", "tick"),
    # 17 Dec 2026: pricing page v2
    "ai_agents_limit": ("AI Agents you can set up", "num"),
    "dashboards_limit": ("Custom dashboards", "num"),
    "custom_reports_limit": ("Custom reports", "num"),
    "has_ai_messages": ("Has AI Agent replies (✓ when 1 or more)", "tick"),
    "has_i2q": ("Has Image to Quotation (✓ when 1 or more)", "tick"),
}


def _ch(web, wa, both=None):
    return {"web": web, "wa": wa, "both": wa if both is None else both}


# Seed = the website as it is on 25 Nov 2026 (inc/phx-pricing-compare.php),
# each line given what decides it. site = what the website shows today.
_SEED = {
    "b2b": [
        ("Win more enquiries", [
            ("Never Miss an Enquiry", "enquiry-management-software", "ticks", ["inbox.page"], None, None, [Y, Y, Y]),
            ("Turn Website Visitors into Buyers", "ai-website-sales-agent", "ticks", ["store.website_connect"], None, None, [Y, Y, Y]),
            ("Reply in Their Language", "multilingual-sales-chat", "ticks", ["inbox.translate"], None, None, [N, Y, Y]),
            ("Win Back Abandoned Carts", "abandoned-cart-recovery", "ticks", ["woo.cart_recovery"], None, None, [N, Y, Y]),
            ("AI agent replies", "", "limit", [], "ai_messages_limit", None, ["Unlimited (fair use)"] * 3),
        ]),
        ("Close more deals", [
            ("Know Your Serious Buyers", "lead-qualification-software", "ticks", ["crm.ai_qualification"], None, None, [Y, Y, Y]),
            ("Quotes in Minutes", "quotation-software", "ticks", ["quotes.page"], None, None, [Y, Y, Y]),
            ("Follow Up Until They Buy", "automated-sales-follow-up", "ticks", ["leads.page"], None, None, [Y, Y, Y]),
            ("WhatsApp calls", "", "ticks", ["voice.calls"], None, None, [Y, Y, Y]),
        ]),
        ("Run your sales", [
            ("Every Deal in One Place", "free-crm", "ticks", ["crm.pipeline_board_view"], None, None, [Y, Y, Y]),
            ("See Every Sale Coming", "sales-dashboard", "ticks", ["reports.pipeline_overview"], None, None, [Y, Y, Y]),
            ("Companies, demos and Microsoft Bookings", "", "ticks", ["crm.companies_view", "crm.demos_view", "crm.bookings_connect"], None, None, [Y, Y, Y]),
            ("Custom report builder", "", "ticks", ["reports.custom"], None, None, [Y, Y, Y]),
        ]),
        ("Team and inbox", [
            ("Team members", "", "limit", [], "staff_limit", None, ["3", "10", "25"]),
            ("WhatsApp numbers", "", "limit", [], "staff_limit", "wa.connect_view", ["3", "10", "25"]),
            ("Shared team inbox", "", "ticks", ["inbox.claim_release"], None, None, [Y, Y, Y]),
            ("Import your WhatsApp chat history", "", "ticks", ["wa.history_import_view"], None, None, [Y, Y, Y]),
        ]),
        ("Marketing", [
            ("WhatsApp broadcasts", "", "limit", [], "broadcasts_limit", "legacy:feat_broadcasts", ["Unlimited"] * 3),
            ("WhatsApp message templates", "", "ticks", ["campaigns_wa.templates_view"], None, None, [Y, Y, Y]),
            ("Email campaigns and sequences", "", "ticks", ["legacy:feat_email_campaigns"], None, None, [Y, Y, Y]),
            ("Social media posts with AI designs", "", "limit", [], "ai_designs_limit", "social.posts_view", ["300 a month"] * 3),
        ]),
        ("Products and orders", [
            ("Products", "", "limit", [], "products_limit", None, ["Unlimited"] * 3),
            ("Photos per product", "", "limit", [], "photos_per_product", None, ["Unlimited"] * 3),
            ("Customers can shop by sending a photo", "", "ticks", ["legacy:feat_visual_match"], None, None, [Y, Y, Y]),
            ("Orders and discount settings", "", "ticks", ["ecom.orders_view", "ecom.discount_settings_view"], None, None, [Y, Y, Y]),
            ("Custom AI agent instructions", "", "ticks", ["ai.instructions_view"], None, None, [Y, Y, Y]),
        ]),
        ("Support", [
            ("Support", "", "support", [], None, None, ["Email", "Priority", "Priority + onboarding call"]),
        ]),
    ],
    "retail": [
        ("Win more sales", [
            ("AI agent replies a month", "", "limit", [], "ai_messages_limit", None,
             [N, _ch("1,000", "1,000", "1,500"), _ch("4,000", "4,000", "6,000"), _ch("12,000", "12,000", "20,000")]),
            ("Turn Website Visitors into Buyers", "ai-website-sales-agent", "ticks", ["store.website_connect"], None, None,
             [N, _ch(Y, N, Y), _ch(Y, N, Y), _ch(Y, N, Y)]),
            ("AI agent on your WhatsApp number", "", "ticks", ["wa.connect_view"], None, None,
             [N, _ch(N, Y), _ch(N, Y), _ch(N, Y)]),
            ("Win Back Abandoned Carts", "abandoned-cart-recovery", "ticks", ["woo.cart_recovery"], None, None,
             [N, N, _ch(Y, N, Y), _ch(Y, N, Y)]),
            ("Customers can shop by sending a photo", "", "ticks", ["legacy:feat_visual_match"], None, None, [N, N, N, Y]),
            ("WhatsApp calls", "", "ticks", ["voice.calls"], None, None, [N, N, N, _ch(N, Y)]),
        ]),
        ("Close and run your sales", [
            ("Follow Up Until They Buy", "automated-sales-follow-up", "ticks", ["leads.page"], None, None, [Y, Y, Y, Y]),
            ("Every Deal in One Place", "free-crm", "ticks", ["crm.pipeline_board_view"], None, None, [Y, Y, Y, Y]),
            ("Companies", "", "ticks", ["crm.companies_view"], None, None, [N, N, Y, Y]),
            ("Custom report builder", "", "ticks", ["reports.custom"], None, None, [N, _ch(Y, N, Y), Y, Y]),
        ]),
        ("Team and inbox", [
            ("Team members", "", "limit", [], "staff_limit", None, ["1", "1", "3", "10"]),
            ("WhatsApp numbers", "", "limit", [], "staff_limit", "wa.connect_view", ["1", _ch(N, "1"), _ch(N, "3"), _ch(N, "10")]),
            ("Shared team inbox", "", "ticks", ["inbox.claim_release"], None, None, [Y, Y, Y, Y]),
            ("Import your WhatsApp chat history", "", "ticks", ["wa.history_import_view"], None, None,
             [N, _ch(N, N, Y), _ch(N, Y), _ch(N, Y)]),
        ]),
        ("Marketing", [
            ("WhatsApp broadcasts a month", "", "limit", [], "broadcasts_limit", "legacy:feat_broadcasts",
             ["100", _ch(N, "500"), _ch(N, "5,000"), _ch(N, "Unlimited")]),
            ("WhatsApp message templates", "", "ticks", ["campaigns_wa.templates_view"], None, None,
             [Y, _ch(N, Y), _ch(N, Y), _ch(N, Y)]),
            ("Email campaigns and sequences", "", "ticks", ["legacy:feat_email_campaigns"], None, None, [N, N, Y, Y]),
            ("Social media posts with AI designs", "", "limit", [], "ai_designs_limit", "social.posts_view",
             [N, "30 a month", "100 a month", "300 a month"]),
        ]),
        ("Products and orders", [
            ("Products", "", "limit", [], "products_limit", None, ["50", "500", "2,000", "Unlimited"]),
            ("Photos per product", "", "limit", [], "photos_per_product", None, ["8", "8", "8", "Unlimited"]),
            ("Store sync (WooCommerce)", "", "ticks", ["ecom.woo_sync_view"], None, None, [N, _ch(Y, N, Y), _ch(Y, N, Y), _ch(Y, N, Y)]),
            ("Orders and discount settings", "", "ticks", ["ecom.orders_view", "ecom.discount_settings_view"], None, None,
             [N, _ch(N, N, Y), Y, Y]),
            ("Custom AI agent instructions", "", "ticks", ["ai.instructions_view"], None, None, [N, N, Y, Y]),
        ]),
        ("Support", [
            ("Support", "", "support", [], None, None, ["Help Center", "Email", "Priority email", "Priority + onboarding call"]),
        ]),
    ],
}
_ONE = "What's included"
_ONE_TEAM = "Team and support"
SEED_ONE = [
    (_ONE, "Image to Quotation",
     "Photos in, quotation out. Your AI Agent identifies each item from your products and services, confirms "
     "sizes and options with the customer, and drafts the quotation for your approval.",
     "limit", [], "i2q_allowance", "legacy:feat_visual_match", " a month", True),
    (_ONE, "Multilingual Enquiries",
     "Your AI Agent replies in your customer's language; your team sees every message in theirs.",
     "ticks", ["inbox.translate"], None, None, "", False),
    (_ONE, "24/7 Enquiry Desk",
     "Every enquiry on WhatsApp, Messenger, email and your website answered in seconds, day and night, "
     "from your own product and service information.",
     "limit", [], "ai_messages_limit", None, " replies a month", True),
    (_ONE, "Unified Inbox",
     "WhatsApp, Messenger, email and website chat in one shared Inbox. Each customer is one conversation "
     "across every channel, and your team can take over at any moment.",
     "ticks", ["inbox.page"], None, None, "", True),
    (_ONE, "Connected Apps",
     "PhiXtra works with the accounting, ecommerce and email systems you already run. Accepted quotations and "
     "customers go straight into them, and their status comes back automatically: no retyping, no double entry.",
     "ticks", ["channels.page", "leads.page"], None, None, "", True),
    (_ONE, "Custom App Connection",
     "We connect one more system you run (ERP, inventory or an in-house tool) to PhiXtra.",
     "limit", [], "custom_connections", None, "", False),
    (_ONE, "One-Click Quotations",
     "Your AI Agent prepares the quotation; your team checks it and approves in one click.",
     "ticks", ["quotes.page", "quotes.approve"], None, None, "", True),
    (_ONE, "Lead Intelligence",
     "Every enquiry scored, qualified and placed in your pipeline, so your team works the most serious "
     "enquiries first.",
     "ticks", ["crm.ai_qualification"], None, None, "", False),
    (_ONE, "Follow-Up Engine",
     "Your AI Agent writes every follow-up until the order is confirmed; your team approves each one.",
     "ticks", ["leads.page", "crm.ai_qualification"], None, None, "", True),
    (_ONE, "Enquiry-to-Order Pipeline",
     "Every enquiry tracked from first message to confirmed order, with ready-made reports.",
     "ticks", ["crm.pipeline_board_view", "reports.pipeline_overview"], None, None, "", False),
    (_ONE, "Custom Dashboards",
     "Build live dashboards of your own numbers and share them with your team.",
     "ticks", ["dashboard.build", "dashboard.share"], None, None, "", False),
    (_ONE, "Company Intelligence",
     "Company records and custom reports across every customer account.",
     "ticks", ["crm.companies_view", "reports.custom"], None, None, "", False),
    (_ONE, "AI Agent Playbook",
     "Your own rules and instructions for how your AI Agent handles your customers.",
     "ticks", ["store.info_edit", "crm.ai_qualification"], None, None, "", False),   # every paid plan (user, 14 Dec 2026)
    (_ONE, "Order Recovery",
     "Customers who leave an online order unfinished are followed up automatically.",
     "ticks", ["woo.cart_recovery"], None, None, "", False),
    (_ONE, "WhatsApp Voice",
     "Take and make WhatsApp calls inside your Inbox, logged against the customer.",
     "ticks", ["voice.calls"], None, None, "", False),
    (_ONE_TEAM, "Team members included",
     "People in your business who can sign in. Add more at any time for a monthly price per person.",
     "limit", [], "staff_limit", None, "", False),
    (_ONE_TEAM, "Support", "How we help you.", "support", [], None, None, "", False),
]
# 14 Dec 2026 (user): the table shows the AI Agent running the whole process.
_ONE_ORDER = [('What your AI Agent does', 'Image to Quotation'), ('What your AI Agent does', 'Multilingual Enquiries'), ('What your AI Agent does', '24/7 Enquiry Desk'), ('What your AI Agent does', 'Lead Intelligence'), ('What your AI Agent does', 'One-Click Quotations'), ('What your AI Agent does', 'Follow-Up Engine'), ('What your AI Agent does', 'Order Recovery'), ('What your AI Agent does', 'AI Agent Playbook'), ('Where your team works', 'Unified Inbox'), ('Where your team works', 'Enquiry-to-Order Pipeline'), ('Where your team works', 'Connected Apps'), ('Where your team works', 'Custom App Connection'), ('Where your team works', 'Custom Dashboards'), ('Where your team works', 'Company Intelligence'), ('Where your team works', 'WhatsApp Voice'), ('Team and support', 'Team members included'), ('Team and support', 'Support')]
_pos = {t: (i, h) for i, (h, t) in enumerate(_ONE_ORDER)}
SEED_ONE = sorted(((_pos[s[1]][1],) + tuple(s[1:]) for s in SEED_ONE), key=lambda s: _pos[s[1]][0])

# Lines that claim a difference the product doesn't have yet start hidden.
SEED_ONE_HIDDEN = {}   # AI Agent Playbook: on every paid plan (user, 14 Dec 2026)

_SEED_NOTES = {
    "Custom AI agent instructions": "The Custom AI Instructions pages were removed on 22 Nov (now About your business › Anything else). Reword this line or hide it.",
}


def ensure_tables(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS pricing_lines (
            id           SERIAL PRIMARY KEY,
            tbl          TEXT NOT NULL,            -- b2b | retail
            heading      TEXT NOT NULL,
            text         TEXT NOT NULL,
            link         TEXT NOT NULL DEFAULT '',
            kind         TEXT NOT NULL,            -- ticks | limit | support
            ticks        TEXT[] NOT NULL DEFAULT '{}',
            limit_field  TEXT,
            requires_key TEXT,
            site_vals    JSONB,                    -- what the website shows until accepted
            review_note  TEXT,
            hidden       BOOLEAN NOT NULL DEFAULT FALSE,
            sort         INTEGER NOT NULL DEFAULT 0,
            updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_by   TEXT
        )""")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS pricing_feature_dismissed (
            feature_key TEXT PRIMARY KEY,
            at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            by_who      TEXT
        )""")
    # 14 Dec 2026: a tooltip per line, the plan card's headlines, a suffix after limits
    cur.execute("ALTER TABLE pricing_lines ADD COLUMN IF NOT EXISTS tip TEXT NOT NULL DEFAULT ''")
    cur.execute("ALTER TABLE pricing_lines ADD COLUMN IF NOT EXISTS on_card BOOLEAN NOT NULL DEFAULT FALSE")
    cur.execute("ALTER TABLE pricing_lines ADD COLUMN IF NOT EXISTS suffix TEXT NOT NULL DEFAULT ''")
    # 17 Dec 2026 (pricing page v2): wording on the website's plan cards ('' = not on them;
    # {v} = the plan's value), and lines shown on phixtra.com only, not in the portal's plan cards
    cur.execute("ALTER TABLE pricing_lines ADD COLUMN IF NOT EXISTS site_card TEXT NOT NULL DEFAULT ''")
    cur.execute("ALTER TABLE pricing_lines ADD COLUMN IF NOT EXISTS site_only BOOLEAN NOT NULL DEFAULT FALSE")
    cur.execute("SELECT COUNT(*) FROM pricing_lines WHERE tbl='one'")
    if cur.fetchone()[0] == 0:
        sort = 0
        for heading, text, tip, kind, ticks, limit_field, req, suffix, card in SEED_ONE:
            sort += 10
            cur.execute("""
                INSERT INTO pricing_lines (tbl, heading, text, tip, kind, ticks, limit_field, requires_key,
                       suffix, on_card, hidden, review_note, sort, updated_by)
                VALUES ('one',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'seed')""",
                (heading, text, tip, kind, ticks, limit_field, req, suffix, card,
                 text in SEED_ONE_HIDDEN, SEED_ONE_HIDDEN.get(text), sort))
    cur.execute("SELECT COUNT(*) FROM pricing_lines")
    if cur.fetchone()[0] == 0:
        for tbl, heads in _SEED.items():
            sort = 0
            for heading, lines in heads:
                for text, link, kind, ticks, limit_field, req, site in lines:
                    sort += 10
                    cur.execute("""
                        INSERT INTO pricing_lines (tbl, heading, text, link, kind, ticks, limit_field,
                               requires_key, site_vals, review_note, sort, updated_by)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'seed')""",
                        (tbl, heading, text, link, kind, ticks, limit_field, req,
                         json.dumps(site), _SEED_NOTES.get(text), sort))


# ── Working out values ─────────────────────────────────────────────────────

def _plans(cur):
    cur.execute("""SELECT id, slug, name, price_ngn, price_usd, price_dollars, annual_discount_pct,
                          ai_messages_limit, staff_limit, broadcasts_limit, products_limit,
                          photos_per_product, ai_designs_limit, data_sources_limit, support_line,
                          i2q_allowance, custom_connections, ai_agents_limit, dashboards_limit, custom_reports_limit,
                          feat_advanced_ai, feat_broadcasts, feat_email_campaigns, feat_visual_match,
                          feat_fw_checkout, is_recommended
                   FROM plans""")
    cols = [d[0] for d in cur.description]
    plans = {r[1]: dict(zip(cols, r)) for r in cur.fetchall()}
    cur.execute("SELECT p.slug, g.feature_key FROM plan_feature_grants g JOIN plans p ON p.id = g.plan_id")
    for slug, key in cur.fetchall():
        plans[slug].setdefault("_keys", set()).add(key)
    for p in plans.values():
        p["has_ai_messages"] = p.get("ai_messages_limit")
        p["has_i2q"] = p.get("i2q_allowance")
        keys = p.setdefault("_keys", set())
        for col in ("feat_advanced_ai", "feat_broadcasts", "feat_email_campaigns", "feat_visual_match", "feat_fw_checkout"):
            if p.get(col):
                keys.add("legacy:" + col)
    return plans


def _fmt_num(v):
    if v is None:
        return N
    try:
        v = int(v)
    except (TypeError, ValueError):
        return str(v)
    if v < 0:
        return "Unlimited"
    if v == 0:
        return N
    return f"{v:,}"


def _value(line, plan):
    if not plan:
        return N
    keys = plan["_keys"]
    if line["requires_key"] and line["requires_key"] not in keys:
        return N
    if line["kind"] == "ticks":
        return Y if line["ticks"] and all(k in keys for k in line["ticks"]) else N
    if line["kind"] == "limit":
        if LIMIT_FIELDS.get(line["limit_field"], ("", ""))[1] == "tick":
            return Y if int(plan.get(line["limit_field"]) or 0) > 0 else N
        v = _fmt_num(plan.get(line["limit_field"]))
        if v not in (N, "Unlimited") and LIMIT_FIELDS.get(line["limit_field"], ("", ""))[1] == "month":
            v += " a month"
        if v != N and line.get("suffix"):
            v += line["suffix"]
        return v
    if line["kind"] == "support":
        return (plan.get("support_line") or N).replace(" support", "").strip() or N
    return N


def _norm_site(tbl, site):
    """site_vals → {channel: [v per column]}."""
    chans = TABLES[tbl]["channels"]
    out = {c: [] for c in chans}
    for v in site or []:
        for c in chans:
            out[c].append(v.get(c) if isinstance(v, dict) else v)
    return out


def _lines(cur, tbl=None):
    ensure_tables(cur)
    q = """SELECT id, tbl, heading, text, link, kind, ticks, limit_field, requires_key,
                  site_vals, review_note, hidden, sort, updated_at, updated_by, tip, on_card, suffix,
                  site_card, site_only
           FROM pricing_lines {} ORDER BY tbl, sort, id"""
    if tbl:
        cur.execute(q.format("WHERE tbl=%s"), (tbl,))
    else:
        cur.execute(q.format(""))
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def table_view(cur, tbl, pending=frozenset(), removed=frozenset()):
    """Everything the Admin tab and the feed need for one table."""
    plans = _plans(cur)
    T = TABLES[tbl]
    rows = []
    for ln in _lines(cur, tbl):
        computed = {c: [_value(ln, plans.get(slugs[c])) for _n, slugs in T["columns"]] for c in T["channels"]}
        site = _norm_site(tbl, ln["site_vals"]) if ln["site_vals"] is not None else None
        if ln["kind"] == "fixed":   # 17 Dec 2026: values typed in Admin, one per plan
            computed = site or {c: [N] * len(T["columns"]) for c in T["channels"]}
            site = None
        differs = site is not None and site != computed
        issues = []
        if ln["review_note"]:
            issues.append(("r", ln["review_note"]))
        gone = [k for k in (ln["ticks"] or []) if k in removed]
        if gone:
            issues.append(("r", "Its tick left the portal: " + ", ".join(gone) + ". Pick other ticks or hide the line."))
        waiting = [k for k in (ln["ticks"] or []) if k in pending]
        if waiting:
            issues.append(("a", "Its tick is new and has no plans yet. Choose plans for it first (Plans page)."))
        if differs:
            issues.append(("a", "The plans say something different from the website today (see the two rows). "
                                "Fix the plan or this line, or press “Use the plan values”."))
        shown = site if (site is not None and (differs or waiting)) else computed
        rows.append(dict(ln, computed=computed, site=site, shown=shown, differs=differs, issues=issues))
    cols = [n for n, _s in T["columns"]]
    prices = []
    for _n, slugs in T["columns"]:
        entry = {c: _price(plans.get(slugs[c])) for c in T["channels"]}
        entry["_name"] = _n
        prices.append(entry)
    return {"tbl": tbl, "title": T["title"], "channels": T["channels"], "columns": cols,
            "rows": rows, "prices": prices}


def _price(p):
    if not p:
        return None
    return {"slug": p["slug"], "name": p["name"], "gbp": float(p["price_usd"] or 0),
            "usd": float(p["price_dollars"] or 0), "ngn": int(p["price_ngn"] or 0),
            "annual_discount_pct": int(p["annual_discount_pct"] or 0),
            "team_members": p["staff_limit"], "recommended": bool(p.get("is_recommended"))}


def _catalog_sets(cur):
    try:
        import plan_catalog
        plan_catalog.ensure_tables(cur)
        cur.execute("SELECT feature_key, status FROM plan_catalog_state")
        rows = cur.fetchall()
        return (frozenset(k for k, s in rows if s == "pending"),
                frozenset(k for k, s in rows if s in ("removed", "cleaned")))
    except Exception:
        return frozenset(), frozenset()


# ── Public feed for phixtra.com/pricing ────────────────────────────────────

_FEED = {"at": 0, "body": None}


def feed():
    """Prices + both tables as the website should show them. Cached 60 s."""
    if _FEED["body"] and time.time() - _FEED["at"] < 60:
        return _FEED["body"]
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        pending, removed = _catalog_sets(cur)
        out = {"updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "tables": {}}
        for tbl in TABLES:
            v = table_view(cur, tbl, pending, removed)
            rows, last = [], None
            for r in v["rows"]:
                if r["hidden"]:
                    continue
                if r["heading"] != last:
                    rows.append({"heading": r["heading"]})
                    last = r["heading"]
                rows.append({"text": r["text"], "link": r["link"] or "", "values": r["shown"],
                             "tip": r.get("tip") or "", "on_card": bool(r.get("on_card")),
                             "site_card": r.get("site_card") or ""})
            out["tables"][tbl] = {"columns": v["columns"], "channels": v["channels"], "prices": v["prices"], "rows": rows}
        # Extras for the one plan set (14 Dec 2026): per extra enquiry and per extra team member a month
        cur.execute("SELECT key, price_gbp, price_usd, price_ngn FROM billing_extras WHERE key IN ('i2q_extra', 'extra_seat')")
        out["extras"] = {k: {"gbp": float(g or 0), "usd": float(u or 0), "ngn": int(n or 0)} for k, g, u, n in cur.fetchall()}
        conn.commit()
    finally:
        cur.close(); conn.close()
    body = json.dumps(out, ensure_ascii=False)
    _FEED.update(at=time.time(), body=body)
    return body


def clear_cache():
    _FEED["at"] = 0


# ── For Plan check / Admin ─────────────────────────────────────────────────

def issues(cur):
    pending, removed = _catalog_sets(cur)
    out = []
    for tbl in TABLES:
        for r in table_view(cur, tbl, pending, removed)["rows"]:
            if r["hidden"]:
                continue
            for _lvl, msg in r["issues"]:
                out.append({"table": TABLES[tbl]["title"], "line": r["text"], "issue": msg})
    return out


def unlisted_features(cur, catalog_entries):
    """Features decided in the last 30 days that no pricing line mentions and
    nobody chose to keep off the pricing page — the "show it?" prompt."""
    ensure_tables(cur)
    cur.execute("""SELECT feature_key FROM plan_catalog_state
                   WHERE decided_at > NOW() - INTERVAL '30 days' AND status='active'
                     AND COALESCE(decided_by,'') <> 'switch-over'""")
    recent = [r[0] for r in cur.fetchall()]
    if not recent:
        return []
    cur.execute("SELECT DISTINCT unnest(ticks) FROM pricing_lines")
    used = {r[0] for r in cur.fetchall()}
    cur.execute("SELECT feature_key FROM pricing_feature_dismissed")
    gone = {r[0] for r in cur.fetchall()}
    cur.execute("SELECT feature_key, COUNT(*) FROM plan_feature_grants WHERE feature_key = ANY(%s) GROUP BY 1", (recent,))
    n = dict(cur.fetchall())
    by_key = {e["key"]: e for e in catalog_entries}
    return [{"key": k, "label": f"{by_key[k]['page'] or ''} — {by_key[k]['action']}".strip(" —"),
             "plans": n.get(k, 0)} for k in recent if k not in used and k not in gone and k in by_key]


# ── The plan cards in the portal (Billing › Plans, 14 Dec 2026) ─────────────

def portal_plan_lines(cur):
    """The 'one' table for the portal's plan cards: {slug: [{text, tip, value,
    on_card}]} for each plan column, hidden lines left out."""
    v = table_view(cur, "one")
    slugs = [s["all"] for _n, s in TABLES["one"]["columns"]]
    out = {s: [] for s in slugs}
    try:   # shop-only (B2C) lines hidden in the portal (16 Dec 2026); Admin and the DB keep them
        from portal_routes import B2C_HIDDEN_KEYS
    except Exception:
        B2C_HIDDEN_KEYS = frozenset()
    for r in v["rows"]:
        if r["hidden"] or r.get("site_only"):
            continue
        _t = [k for k in (r.get("ticks") or []) if k]
        if _t and all(k in B2C_HIDDEN_KEYS for k in _t):
            continue
        for i, s in enumerate(slugs):
            out[s].append({"text": r["text"], "tip": r.get("tip") or "", "value": r["computed"]["all"][i],
                           "on_card": bool(r.get("on_card")), "heading": r["heading"]})
    return out
