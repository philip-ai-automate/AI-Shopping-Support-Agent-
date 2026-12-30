"""
plan_set.py — one plan set for every business (6 Dec 2026, dev server first).

* Plans: Free (connect), Starter, Growth, Scale, Custom. Every channel is in
  every plan (channel_mode 'both'). The 11 older plans (Retail × channel, B2B)
  get plans.is_legacy = TRUE: hidden from sign-up and Billing › Plans, but the
  businesses on them keep their plan, price, seats, AI messages and ticks.
* Add-on "Quotes & RFQ": its own ticks (addon_feature_grants), a price per
  plan tier (plan_addon_prices) and a row per business (tenant_addons).
  A tick counts as granted when the plan OR an active add-on grants it.
* Extra staff seats: tenants.extra_seats, added to the plan's staff_limit.
* Extra AI messages: tenants.extra_ai_messages, bought in packs
  (credit_packages.package_type = 'ai_messages', credits = messages) and used
  only after the plan's monthly AI messages run out (ai-backend _check_quota).

Prices live in the database (Admin › Plans), never in code; the seed below
only fills them the first time.
"""
import psycopg2.extras

from db import get_db_connection

ADDON_QUOTES = "quotes"
ADDON_KEYS_SEED = {ADDON_QUOTES: ("quotes.page", "quotes.approve")}

# New plans: (slug, name, copy grants from, copy limits from, £, $, ₦, sort, recommended)
NEW_PLANS = (
    ("one_starter", "Starter", "startup_dual", "web_startup", 79, 105, 91000, 10, False),
    ("one_growth", "Growth", "business_dual", "web_business", 199, 264, 231000, 20, True),
    ("one_scale", "Scale", "enterprise_dual", "web_enterprise", 499, 663, 593000, 30, False),
)
NEW_PLAN_SLUGS = tuple(p[0] for p in NEW_PLANS)
TRIAL_PLAN_SLUG = "one_growth"      # Growth since 30 Dec 2026 (was Scale); trials already on Scale finish on Scale
# The free 14-day trial has its own number of AI Agent replies (28 Dec 2026, user: 500):
# plans.trial_ai_messages_limit. Empty = the plan's own monthly limit.
# The same words are in ai-backend/main.py and whatsapp-gateway/wa_plan_reset.py. t = tenants, p = plans.
TRIAL_PLAN_SLUGS = (TRIAL_PLAN_SLUG, "one_scale", "pro", "web_enterprise", "enterprise_dual", "b2b")
TRIAL_REPLIES_SEED = 500
ON_TRIAL_SQL = ("(t.trial_ends_at IS NOT NULL AND t.trial_ends_at > CURRENT_DATE"
                " AND (t.source_type = 'whatsapp' OR t.signup_channel IS NOT NULL))")
REPLY_LIMIT_SQL = ("(CASE WHEN p.trial_ai_messages_limit IS NOT NULL AND " + ON_TRIAL_SQL +
                   " THEN p.trial_ai_messages_limit ELSE COALESCE(p.ai_messages_limit, 100) END)")


def trial_replies(slug: str = TRIAL_PLAN_SLUG):
    """AI Agent replies in the free trial (None = the plan's own limit)."""
    try:
        conn = get_db_connection(); cur = conn.cursor()
        cur.execute("SELECT trial_ai_messages_limit FROM plans WHERE slug=%s", (slug,))
        r = cur.fetchone()
        cur.close(); conn.close()
        return int(r[0]) if r and r[0] is not None else None
    except Exception as e:
        print("⚠️ plan_set.trial_replies:", e)
        return None
# Add-on price per new plan tier: £, $, ₦
ADDON_PRICES_SEED = {"one_starter": (39, 52, 45000), "one_growth": (79, 105, 91000), "one_scale": (99, 132, 114000)}
SEAT_PRICE_SEED = (19, 25, 22000)          # £, $, ₦ a seat a month
AI_PACKS_SEED = (                           # name, messages, pence, ₦, sort
    ("1,000 AI messages", 1000, 1000, 11500, 1),
    ("5,000 AI messages", 5000, 4500, 52000, 2),
    ("20,000 AI messages", 20000, 16000, 185000, 3),
)
PAID_PLAN_TICKS = ("crm.ai_qualification",)   # every paid plan
# Chat Translation starts from Growth (user 7 Dec 2026): never on a Starter-tier plan.
GROWTH_UP_TICKS = ("inbox.translate",)
STARTER_TIER_SLUGS = ("one_starter", "starter", "web_startup", "startup_dual", "b2b_starter")


def _col(cur, table, column):
    cur.execute("SELECT 1 FROM information_schema.columns WHERE table_name=%s AND column_name=%s", (table, column))
    return cur.fetchone() is not None


def _once(cur, marker):
    """True the first time a marker is seen (plan_seed_seen), so an admin's
    later change is never undone on the next start."""
    cur.execute("SELECT 1 FROM plan_seed_seen WHERE slug=%s", (marker,))
    if cur.fetchone():
        return False
    cur.execute("INSERT INTO plan_seed_seen (slug) VALUES (%s) ON CONFLICT DO NOTHING", (marker,))
    return True


def ensure_tables():
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        for table, col, typ in (("plans", "is_legacy", "BOOLEAN NOT NULL DEFAULT FALSE"),
                                ("tenants", "extra_seats", "INTEGER NOT NULL DEFAULT 0"),
                                ("tenants", "extra_seats_sub_id", "VARCHAR(120)"),
                                ("tenants", "extra_ai_messages", "INTEGER NOT NULL DEFAULT 0"),
                                ("tenants", "extra_seats_ending", "INTEGER NOT NULL DEFAULT 0"),
                                ("plans", "trial_ai_messages_limit", "INTEGER")):
            if not _col(cur, table, col):
                cur.execute("SET LOCAL lock_timeout = '5s'")
                cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        # 500 AI Agent replies in the free trial (28 Dec 2026); running trials too.
        if _once(cur, "trial_replies_500_20261228"):
            cur.execute("UPDATE plans SET trial_ai_messages_limit=%s WHERE slug IN %s", (TRIAL_REPLIES_SEED, TRIAL_PLAN_SLUGS))
        # The free trial is Growth (30 Dec 2026): same 500 AI Agent replies.
        if _once(cur, "trial_growth_20261230"):
            cur.execute("UPDATE plans SET trial_ai_messages_limit=%s WHERE slug=%s AND trial_ai_messages_limit IS NULL",
                        (TRIAL_REPLIES_SEED, TRIAL_PLAN_SLUG))
        # Email channel on every plan (7 Dec 2026): its old plan ticks go.
        if _once(cur, "email_channel_every_plan_20261207"):
            cur.execute("DELETE FROM plan_feature_grants WHERE feature_key LIKE %s", ("channels.email_%",))
            cur.execute("SELECT to_regclass('plan_catalog_state')")
            if cur.fetchone()[0]:
                cur.execute("DELETE FROM plan_catalog_state WHERE feature_key LIKE %s", ("channels.email_%",))
        # AI message alerts the owner chooses on Buy Credits (7 Dec 2026).
        import ai_alerts
        ai_alerts.ensure_columns(cur)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS plan_addons (
                slug        VARCHAR(40) PRIMARY KEY,
                name        VARCHAR(120) NOT NULL,
                description TEXT,
                is_active   BOOLEAN NOT NULL DEFAULT TRUE,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS addon_feature_grants (
                addon_slug  VARCHAR(40) NOT NULL,
                feature_key VARCHAR(120) NOT NULL,
                PRIMARY KEY (addon_slug, feature_key))""")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS plan_addon_prices (
                addon_slug  VARCHAR(40) NOT NULL,
                plan_id     INTEGER NOT NULL,
                price_gbp   NUMERIC(10,2) NOT NULL DEFAULT 0,
                price_usd   NUMERIC(10,2) NOT NULL DEFAULT 0,
                price_ngn   INTEGER NOT NULL DEFAULT 0,
                stripe_price_id_monthly VARCHAR(120),
                stripe_usd_price_id_monthly VARCHAR(120),
                PRIMARY KEY (addon_slug, plan_id))""")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS tenant_addons (
                tenant_id   INTEGER NOT NULL,
                addon_slug  VARCHAR(40) NOT NULL,
                status      VARCHAR(20) NOT NULL DEFAULT 'active',   -- active | trial | cancelled
                source      VARCHAR(20),                             -- card | trial | admin | shopify
                trial_ends_at TIMESTAMPTZ,
                provider_subscription_id VARCHAR(120),
                started_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (tenant_id, addon_slug))""")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS billing_extras (
                key         VARCHAR(40) PRIMARY KEY,               -- 'extra_seat'
                name        VARCHAR(120) NOT NULL,
                price_gbp   NUMERIC(10,2) NOT NULL DEFAULT 0,
                price_usd   NUMERIC(10,2) NOT NULL DEFAULT 0,
                price_ngn   INTEGER NOT NULL DEFAULT 0,
                stripe_price_id_monthly VARCHAR(120),
                stripe_usd_price_id_monthly VARCHAR(120))""")

        # Credit packs may now sell AI message packs too.
        cur.execute("""SELECT pg_get_constraintdef(oid) FROM pg_constraint
                        WHERE conname='credit_packages_package_type_check'""")
        _ck = cur.fetchone()
        if _ck and "ai_messages" not in _ck[0]:
            cur.execute("SET LOCAL lock_timeout = '5s'")
            cur.execute("ALTER TABLE credit_packages DROP CONSTRAINT credit_packages_package_type_check")
            cur.execute("""ALTER TABLE credit_packages ADD CONSTRAINT credit_packages_package_type_check
                           CHECK (package_type IN ('topup', 'subscription', 'design_topup', 'ai_messages'))""")

        if _once(cur, "plan_set_20261206"):
            for slug, name, grants_from, limits_from, gbp, usd, ngn, sort, rec in NEW_PLANS:
                cur.execute("""
                    INSERT INTO plans (slug, name, price_ngn, price_usd, price_dollars, ai_messages_limit,
                        ai_agents_limit, broadcasts_limit, products_limit, data_sources_limit, feat_crm,
                        feat_advanced_ai, feat_integrations, feat_broadcasts, feat_full_reports, feat_multi_agents,
                        overage_per_msg_ngn, overage_per_msg_usd, is_active, sort_order, annual_discount_pct,
                        feat_visual_match, feat_fw_checkout, feat_email_campaigns, staff_limit, channel_mode,
                        is_custom, ai_designs_limit, allow_own_ai_key, support_line, is_recommended,
                        photos_per_product, is_legacy)
                    SELECT %s, %s, %s, %s, %s, l.ai_messages_limit,
                        g.ai_agents_limit, g.broadcasts_limit, l.products_limit, l.data_sources_limit, g.feat_crm,
                        g.feat_advanced_ai, g.feat_integrations, g.feat_broadcasts, g.feat_full_reports,
                        g.feat_multi_agents, g.overage_per_msg_ngn, g.overage_per_msg_usd, TRUE, %s,
                        l.annual_discount_pct, g.feat_visual_match, g.feat_fw_checkout, g.feat_email_campaigns,
                        l.staff_limit, 'both', FALSE, l.ai_designs_limit, g.allow_own_ai_key, g.support_line, %s,
                        l.photos_per_product, FALSE
                    FROM plans g, plans l WHERE g.slug=%s AND l.slug=%s
                    ON CONFLICT (slug) DO NOTHING""",
                            (slug, name, ngn, gbp, usd, sort, rec, grants_from, limits_from))
                cur.execute("""
                    INSERT INTO plan_feature_grants (plan_id, feature_key)
                    SELECT n.id, g.feature_key FROM plan_feature_grants g
                      JOIN plans s ON s.id = g.plan_id AND s.slug = %s
                      JOIN plans n ON n.slug = %s
                     WHERE g.feature_key <> ALL(%s)
                    ON CONFLICT DO NOTHING""", (grants_from, slug, list(ADDON_KEYS_SEED[ADDON_QUOTES])))
            # Every paid plan (old ones too) gets AI lead qualification.
            for key in PAID_PLAN_TICKS:
                cur.execute("""INSERT INTO plan_feature_grants (plan_id, feature_key)
                               SELECT id, %s FROM plans
                                WHERE slug NOT IN ('connect','web_free') AND COALESCE(price_usd,0) > 0
                               ON CONFLICT DO NOTHING""", (key,))
            # Older plans: kept for the businesses on them, hidden from new sign-ups.
            cur.execute("""UPDATE plans SET is_legacy = TRUE, is_recommended = FALSE
                            WHERE slug NOT IN ('connect','web_free','custom') AND slug <> ALL(%s)""",
                        (list(NEW_PLAN_SLUGS),))
            # The Quotes & RFQ add-on, its ticks and prices.
            cur.execute("""INSERT INTO plan_addons (slug, name, description) VALUES (%s, %s, %s)
                           ON CONFLICT DO NOTHING""",
                        (ADDON_QUOTES, "Quotes & RFQ",
                         "Turn trade enquiries into accepted quotes. Your AI Agent drafts the quote, you approve "
                         "it, the buyer accepts online, and every quote is followed up to the order."))
            for key in ADDON_KEYS_SEED[ADDON_QUOTES]:
                cur.execute("INSERT INTO addon_feature_grants VALUES (%s, %s) ON CONFLICT DO NOTHING",
                            (ADDON_QUOTES, key))
            for slug, (gbp, usd, ngn) in ADDON_PRICES_SEED.items():
                cur.execute("""INSERT INTO plan_addon_prices (addon_slug, plan_id, price_gbp, price_usd, price_ngn)
                               SELECT %s, id, %s, %s, %s FROM plans WHERE slug=%s ON CONFLICT DO NOTHING""",
                            (ADDON_QUOTES, gbp, usd, ngn, slug))
            cur.execute("""INSERT INTO billing_extras (key, name, price_gbp, price_usd, price_ngn)
                           VALUES ('extra_seat', 'Extra staff seat', %s, %s, %s) ON CONFLICT DO NOTHING""",
                        SEAT_PRICE_SEED)
            for name, msgs, pence, ngn, sort in AI_PACKS_SEED:
                cur.execute("""INSERT INTO credit_packages (name, credits, price_pence, price_ngn, currency,
                                   vat_rate, is_active, sort_order, package_type)
                               SELECT %s, %s, %s, %s, 'GBP', 20, TRUE, %s, 'ai_messages'
                                WHERE NOT EXISTS (SELECT 1 FROM credit_packages
                                                   WHERE package_type='ai_messages' AND credits=%s)""",
                            (name, msgs, pence, ngn, sort, msgs))
        # Chat Translation: Growth and up only (7 Dec 2026), older plans too.
        if _once(cur, "catalogue_keys_removed_20261207"):
            # "Add products from our list" removed 7 Dec 2026: its permissions
            # leave every plan and role (the businesses' saved picks are kept).
            _old = ["ecom.catalogue", "ecom.catalogue_view", "ecom.catalogue_edit"]
            cur.execute("DELETE FROM plan_feature_grants WHERE feature_key = ANY(%s)", (_old,))
            cur.execute("""UPDATE tenant_roles SET permissions = permissions::jsonb - %s::text[]
                            WHERE permissions::jsonb ?| %s::text[]""", (_old, _old))
        if _once(cur, "translate_growth_up_20261207"):
            for key in GROWTH_UP_TICKS:
                cur.execute("""DELETE FROM plan_feature_grants g USING plans p
                               WHERE p.id = g.plan_id AND g.feature_key = %s AND p.slug = ANY(%s)""",
                            (key, list(STARTER_TIER_SLUGS)))
                cur.execute("""INSERT INTO plan_feature_grants (plan_id, feature_key)
                               SELECT id, %s FROM plans
                                WHERE slug NOT IN ('connect', 'web_free', 'custom') AND slug <> ALL(%s)
                                  AND COALESCE(price_usd, 0) > 0
                               ON CONFLICT DO NOTHING""", (key, list(STARTER_TIER_SLUGS)))
        # Custom App Connection (14 Dec 2026): we connect one more system; Scale = 1
        cur.execute("ALTER TABLE plans ADD COLUMN IF NOT EXISTS custom_connections INTEGER NOT NULL DEFAULT 0")
        if _once(cur, "custom_connection_20261214"):
            cur.execute("UPDATE plans SET custom_connections = 1 WHERE slug = 'one_scale'")
        # Image to Quotation allowance and extras (14 Dec 2026)
        import i2q_billing
        i2q_billing.ensure(cur)
        # 14 Dec 2026 (user): the Quotes & RFQ add-on is removed. Quotations,
        # approvals and Image to Quotation are in every paid plan, and the new
        # plans cost £79 / £199 / £499 ($105 / $264 / $663, ₦91,000 / 231,000 / 593,000).
        # Custom dashboards: sharing wherever building is on (Growth and Scale).
        if _once(cur, "one_plan_v2_20261214"):
            for slug, _n, _g, _l, gbp, usd, ngn, _s, _r in NEW_PLANS:
                cur.execute("UPDATE plans SET price_usd=%s, price_dollars=%s, price_ngn=%s WHERE slug=%s",
                            (gbp, usd, ngn, slug))
            for key in ADDON_KEYS_SEED[ADDON_QUOTES]:
                cur.execute("""INSERT INTO plan_feature_grants (plan_id, feature_key)
                               SELECT id, %s FROM plans
                                WHERE slug NOT IN ('connect', 'web_free')
                                  AND (COALESCE(price_usd, 0) > 0 OR slug = 'custom')
                               ON CONFLICT DO NOTHING""", (key,))
            cur.execute("UPDATE plan_addons SET is_active = FALSE WHERE slug = %s", (ADDON_QUOTES,))
            cur.execute("""UPDATE tenant_addons SET status = 'cancelled', updated_at = NOW()
                            WHERE addon_slug = %s AND status <> 'cancelled'""", (ADDON_QUOTES,))
            cur.execute("""INSERT INTO plan_feature_grants (plan_id, feature_key)
                           SELECT plan_id, 'dashboard.share' FROM plan_feature_grants
                            WHERE feature_key = 'dashboard.build'
                           ON CONFLICT DO NOTHING""")
        conn.commit()
    except Exception as e:
        conn.rollback()
        print("⚠️  plan_set migration error:", e)
    finally:
        cur.close()
        conn.close()


def timeline(tenant_id, subject, body=""):
    """One line on the business's Accounts timeline (shared by every staff
    screen). Never raises."""
    try:
        import data_crypto
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""INSERT INTO am_activity (tenant_id, kind, subject, body, by_admin, ok)
                       VALUES (%s, 'status', %s, %s, NULL, TRUE)""",
                    (int(tenant_id), subject, data_crypto.enc(body or subject)))
        conn.commit()
        cur.close(); conn.close()
    except Exception as e:
        print("⚠️ plan_set.timeline error:", e)


# ── Add-ons ──────────────────────────────────────────────────────────────────

# SQL for "this tenant has an active add-on granting %(key)s", for direct checks.
ADDON_GRANT_SQL = """EXISTS (SELECT 1 FROM tenant_addons ta
                              JOIN addon_feature_grants ag ON ag.addon_slug = ta.addon_slug
                             WHERE ta.tenant_id = {tid} AND ag.feature_key = {key}
                               AND ta.status IN ('active','trial')
                               AND (ta.status <> 'trial' OR ta.trial_ends_at IS NULL OR ta.trial_ends_at > NOW()))"""


def addon_feature_keys(tenant_id) -> set:
    """Feature keys granted by the business's active add-ons. Never raises."""
    if not tenant_id:
        return set()
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""SELECT ag.feature_key FROM tenant_addons ta
                         JOIN addon_feature_grants ag ON ag.addon_slug = ta.addon_slug
                         JOIN plan_addons pa ON pa.slug = ta.addon_slug AND pa.is_active
                        WHERE ta.tenant_id = %s AND ta.status IN ('active','trial')
                          AND (ta.status <> 'trial' OR ta.trial_ends_at IS NULL OR ta.trial_ends_at > NOW())""",
                    (int(tenant_id),))
        keys = {r[0] for r in cur.fetchall()}
        cur.close(); conn.close()
        return keys
    except Exception as e:
        print("⚠️ addon_feature_keys error:", e)
        return set()


def tenant_addons(tenant_id) -> dict:
    """{addon_slug: row} for the business (any status)."""
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT * FROM tenant_addons WHERE tenant_id=%s", (int(tenant_id),))
    rows = {r["addon_slug"]: dict(r) for r in cur.fetchall()}
    cur.close(); conn.close()
    return rows


def set_addon(tenant_id, addon_slug, status, source=None, trial_ends_at=None, provider_subscription_id=None):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""INSERT INTO tenant_addons (tenant_id, addon_slug, status, source, trial_ends_at,
                                              provider_subscription_id)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (tenant_id, addon_slug) DO UPDATE SET
                       status = EXCLUDED.status, source = COALESCE(EXCLUDED.source, tenant_addons.source),
                       trial_ends_at = EXCLUDED.trial_ends_at,
                       provider_subscription_id = COALESCE(EXCLUDED.provider_subscription_id,
                                                           tenant_addons.provider_subscription_id),
                       updated_at = NOW()""",
                (int(tenant_id), addon_slug, status, source, trial_ends_at, provider_subscription_id))
    conn.commit()
    cur.close(); conn.close()


def addon_offer(addon_slug=ADDON_QUOTES):
    """The add-on with its price per plan: {'slug','name','description','prices': {plan_id: row}}."""
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT * FROM plan_addons WHERE slug=%s AND is_active", (addon_slug,))
    addon = cur.fetchone()
    if not addon:
        cur.close(); conn.close()
        return None
    cur.execute("""SELECT pp.*, p.slug AS plan_slug, p.name AS plan_name FROM plan_addon_prices pp
                     JOIN plans p ON p.id = pp.plan_id WHERE pp.addon_slug=%s ORDER BY p.sort_order""",
                (addon_slug,))
    prices = {r["plan_id"]: dict(r) for r in cur.fetchall()}
    cur.close(); conn.close()
    out = dict(addon)
    out["prices"] = prices
    return out


# ── Extras: seats and AI messages ────────────────────────────────────────────

def extra(key="extra_seat"):
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT * FROM billing_extras WHERE key=%s", (key,))
    row = cur.fetchone()
    cur.close(); conn.close()
    return dict(row) if row else None


def extra_seats(tenant_id) -> int:
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT COALESCE(extra_seats,0) FROM tenants WHERE id=%s", (int(tenant_id),))
        row = cur.fetchone()
        cur.close(); conn.close()
        return int(row[0]) if row else 0
    except Exception:
        return 0


def add_ai_messages(tenant_id, messages: int):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("UPDATE tenants SET extra_ai_messages = COALESCE(extra_ai_messages,0) + %s WHERE id=%s",
                (int(messages), int(tenant_id)))
    import ai_alerts
    cur.execute(ai_alerts.AFTER_BUY_SQL, (int(tenant_id),))
    conn.commit()
    cur.close(); conn.close()


def money_for(row, currency) -> float:
    """A price row's amount in GBP / USD / NGN (columns price_gbp, price_usd, price_ngn)."""
    if not row:
        return 0.0
    col = {"GBP": "price_gbp", "USD": "price_usd", "NGN": "price_ngn"}.get((currency or "").upper())
    return float(row.get(col) or 0) if col else 0.0


def addon_price(plan_id, currency, addon_slug=ADDON_QUOTES) -> float:
    """Monthly add-on price for a plan in a currency; 0 = not offered on that plan."""
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""SELECT pp.* FROM plan_addon_prices pp JOIN plan_addons a ON a.slug = pp.addon_slug
                        WHERE pp.addon_slug=%s AND pp.plan_id=%s AND a.is_active""", (addon_slug, int(plan_id)))
        row = cur.fetchone()
        cur.close(); conn.close()
        return money_for(row, currency)
    except Exception as e:
        print("⚠️ addon_price error:", e)
        return 0.0


def activate_from_payment(tenant_id, metadata, provider_subscription_id=None):
    """After a plan payment: the add-on is on when it was in the checkout,
    otherwise a card-paid or trial add-on ends (an admin-given one stays)."""
    try:
        if (metadata or {}).get("addon") == ADDON_QUOTES:
            set_addon(tenant_id, ADDON_QUOTES, "active", source="card",
                      provider_subscription_id=provider_subscription_id)
            timeline(tenant_id, "Bought the Quotes & RFQ add-on (card)")
        else:
            row = tenant_addons(tenant_id).get(ADDON_QUOTES)
            if row and row.get("source") != "admin" and row.get("status") != "cancelled":
                set_addon(tenant_id, ADDON_QUOTES, "cancelled")
                if row.get("status") == "active":
                    timeline(tenant_id, "Quotes & RFQ add-on ended (new plan bought without it)")
    except Exception as e:
        print("⚠️ plan_set.activate_from_payment error:", e)


def cancel_for_subscription(provider_subscription_id):
    """A cancelled card subscription ends the add-on bought with it."""
    if not provider_subscription_id:
        return
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""UPDATE tenant_addons SET status='cancelled', updated_at=NOW()
                        WHERE provider_subscription_id=%s AND status <> 'cancelled'""",
                    (provider_subscription_id,))
        conn.commit()
        cur.close(); conn.close()
    except Exception as e:
        print("⚠️ plan_set.cancel_for_subscription error:", e)



# ── Extra seats billing (Stripe subscription, quantity = seats) ──────────────

def _seat_row(tenant_id):
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("""SELECT COALESCE(extra_seats,0) AS extra_seats, extra_seats_sub_id,
                          COALESCE(extra_seats_ending,0) AS extra_seats_ending
                     FROM tenants WHERE id=%s""", (int(tenant_id),))
    row = cur.fetchone() or {}
    cur.close(); conn.close()
    return dict(row)


def seats_bought(tenant_id, seats, subscription_id):
    """A paid seat checkout (or a quantity raised on the seat subscription)."""
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""UPDATE tenants SET extra_seats = COALESCE(extra_seats,0) + %s,
                          extra_seats_sub_id = COALESCE(NULLIF(%s,''), extra_seats_sub_id)
                    WHERE id=%s""", (int(seats), subscription_id or "", int(tenant_id)))
    conn.commit()
    cur.close(); conn.close()
    timeline(tenant_id, f"Added {int(seats)} extra staff seat{'s' if int(seats) != 1 else ''}")


def seats_checkout_paid(tenant_id, seats, subscription_id):
    """A paid seat checkout from the Stripe webhook. Stripe may send the same
    event more than once: the seats are only added the first time this
    subscription is seen."""
    if not subscription_id:
        return
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""UPDATE tenants SET extra_seats = COALESCE(extra_seats,0) + %s, extra_seats_sub_id = %s
                    WHERE id=%s AND extra_seats_sub_id IS DISTINCT FROM %s""",
                (int(seats), subscription_id, int(tenant_id), subscription_id))
    added = cur.rowcount > 0
    conn.commit()
    cur.close(); conn.close()
    if added:
        timeline(tenant_id, f"Added {int(seats)} extra staff seat{'s' if int(seats) != 1 else ''}")


def seats_ending(tenant_id, seats):
    """Seats the owner removed: kept until the end of the paid month."""
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""UPDATE tenants SET extra_seats_ending = LEAST(COALESCE(extra_seats,0),
                                                                 COALESCE(extra_seats_ending,0) + %s)
                    WHERE id=%s""", (int(seats), int(tenant_id)))
    conn.commit()
    cur.close(); conn.close()
    timeline(tenant_id, f"Removed {int(seats)} extra staff seat{'s' if int(seats) != 1 else ''} (ends at the end of the month)")


def seats_period_renewed(subscription_id):
    """New month on a seat subscription: removed seats end now."""
    if not subscription_id:
        return
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""UPDATE tenants SET extra_seats = GREATEST(0, COALESCE(extra_seats,0) - COALESCE(extra_seats_ending,0)),
                          extra_seats_ending = 0
                    WHERE extra_seats_sub_id=%s AND COALESCE(extra_seats_ending,0) > 0""", (subscription_id,))
    conn.commit()
    cur.close(); conn.close()


def seats_subscription_ended(subscription_id):
    if not subscription_id:
        return
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""UPDATE tenants SET extra_seats = 0, extra_seats_ending = 0, extra_seats_sub_id = NULL
                        WHERE extra_seats_sub_id=%s""", (subscription_id,))
        conn.commit()
        cur.close(); conn.close()
    except Exception as e:
        print("⚠️ plan_set.seats_subscription_ended error:", e)
