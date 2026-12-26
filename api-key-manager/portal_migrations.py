"""
portal_migrations.py  — pgvector/PostgreSQL edition

All tables were created by pg_schema.sql and data migrated.
ensure_portal_tables() is a no-op but kept so startup code continues to work.
_column_exists() is retained for any future migration additions.
"""
import psycopg2.extras
from db import get_db_connection


def _column_exists(cur, table: str, column: str) -> bool:
    cur.execute(
        """SELECT COUNT(*) FROM information_schema.columns
           WHERE table_schema = 'public' AND table_name = %s AND column_name = %s""",
        (table, column),
    )
    return int((cur.fetchone() or [0])[0]) > 0


def _constraint_exists(cur, constraint_name: str) -> bool:
    cur.execute(
        "SELECT COUNT(*) FROM pg_constraint WHERE conname=%s",
        (constraint_name,),
    )
    return int((cur.fetchone() or [0])[0]) > 0


def _table_exists(cur, table: str) -> bool:
    cur.execute(
        "SELECT COUNT(*) FROM information_schema.tables "
        "WHERE table_schema='public' AND table_name=%s",
        (table,),
    )
    return int((cur.fetchone() or [0])[0]) > 0


# Every feature-grant backfill below runs on EVERY portal start. Until
# 2026-09-23 each one re-ticked its keys on every plan each time, silently
# undoing anything an admin had unticked in the Plan editor. Now a key is only
# ever granted the first time it is seen (feature_catalog_seen, also used by
# feature_access.sync_new_feature_keys_to_plans); after that the Plan editor
# is the only thing that decides it.
_GRANT_ONCE_SQL = (
    "INSERT INTO plan_feature_grants (plan_id, feature_key) "
    "SELECT v.p, v.k FROM (VALUES (%s, %s)) AS v(p, k) "
    "WHERE NOT EXISTS (SELECT 1 FROM feature_catalog_seen s WHERE s.feature_key = v.k) "
    "ON CONFLICT DO NOTHING"
)


def _seed_plans_once(cur, slugs, sql):
    """Run a built-in plan seed only if none of its slugs was ever seeded.
    Without this, a plan the admin deletes came straight back on the next
    restart (ON CONFLICT only stops duplicates, not re-creation)."""
    cur.execute("SELECT 1 FROM plan_seed_seen WHERE slug = ANY(%s) LIMIT 1", (list(slugs),))
    if cur.fetchone():
        return
    cur.execute(sql)
    cur.execute("INSERT INTO plan_seed_seen (slug) SELECT unnest(%s::text[]) ON CONFLICT DO NOTHING",
                (list(slugs),))


def ensure_portal_tables():
    """Idempotent: create multi-category catalogue tables if they don't exist."""
    conn = get_db_connection()
    cur  = conn.cursor()
    try:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS feature_catalog_seen (
                feature_key TEXT PRIMARY KEY,
                first_seen_at TIMESTAMP NOT NULL DEFAULT NOW()
            )""")
        conn.commit()

        # ── admin_users: role/permissions for scoped support-team logins ──
        if not _column_exists(cur, "admin_users", "role"):
            cur.execute("ALTER TABLE admin_users ADD COLUMN role VARCHAR NOT NULL DEFAULT 'owner'")
        if not _column_exists(cur, "admin_users", "permissions"):
            cur.execute("ALTER TABLE admin_users ADD COLUMN permissions JSONB NOT NULL DEFAULT '{}'")
        if not _column_exists(cur, "admin_users", "active"):
            cur.execute("ALTER TABLE admin_users ADD COLUMN active BOOLEAN NOT NULL DEFAULT TRUE")
        conn.commit()

        # ── tenants.signup_product: which storefront (portal.phixtra.com vs
        # connect.phixtra.com) a merchant actually signed up through, captured
        # once at registration so the admin Customers filter can tell Portal
        # and Connect accounts apart later — ai_enabled alone isn't reliable
        # for this since staff can flip it any time after signup.
        if not _column_exists(cur, "tenants", "signup_product"):
            cur.execute("ALTER TABLE tenants ADD COLUMN signup_product VARCHAR(20) NOT NULL DEFAULT 'portal'")
            # One-off backfill for accounts that existed before this column:
            # ai_enabled was set to `not is_connect_host()` at signup time, so
            # it's the best available guess for rows we didn't tag directly.
            cur.execute("UPDATE tenants SET signup_product='connect' WHERE ai_enabled=FALSE")
            conn.commit()

        # ── ambassador_leads ──────────────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ambassador_leads (
                id                  SERIAL PRIMARY KEY,
                ambassador_id       INT REFERENCES ambassadors(id),
                business_name       TEXT NOT NULL,
                contact_name        TEXT,
                phone               TEXT,
                email               TEXT,
                notes               TEXT,
                status              TEXT DEFAULT 'new',
                closed_at           TIMESTAMPTZ,
                commission_triggered BOOLEAN DEFAULT FALSE,
                created_at          TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        # ambassador_commissions.tenant_id must allow NULL for lead commissions
        # (leads don't have a corresponding tenant record)
        if _column_exists(cur, "ambassador_commissions", "tenant_id"):
            cur.execute("""
                ALTER TABLE ambassador_commissions
                ALTER COLUMN tenant_id DROP NOT NULL
            """)

        # ── CRM pipeline columns on ambassador_leads (replaces flat status model) ──
        _lead_pipeline_columns = [
            ("industry",               "TEXT"),
            ("stage",                  "VARCHAR(30) NOT NULL DEFAULT 'lead'"),
            ("contact_channel",        "TEXT"),
            ("contact_date",           "DATE"),
            ("contact_response",       "TEXT"),
            ("demo_date",              "DATE"),
            ("demo_reaction",          "TEXT"),
            ("req_phone",              "BOOLEAN NOT NULL DEFAULT FALSE"),
            ("req_meta_account",       "BOOLEAN NOT NULL DEFAULT FALSE"),
            ("req_whatsapp_connected", "BOOLEAN NOT NULL DEFAULT FALSE"),
            ("req_product_list",       "BOOLEAN NOT NULL DEFAULT FALSE"),
            ("onboarding_date",        "DATE"),
            ("onboarding_notes",       "TEXT"),
            ("tenant_id",              "INTEGER REFERENCES tenants(id)"),
            ("dropped_at",             "TIMESTAMPTZ"),
            ("dropped_reason",         "TEXT"),
            ("last_reviewed_at",       "TIMESTAMPTZ"),
            # Scheduled-vs-completed split: these hold a *planned* date for the
            # next activity (e.g. "demo booked for 9 Jul") without touching
            # `stage` or the completion date columns above. Cleared once the
            # matching completion date is actually logged.
            ("contact_scheduled_date",     "DATE"),
            ("demo_scheduled_date",        "DATE"),
            ("onboarding_scheduled_date",  "DATE"),
            # Free-text context for partial requirements-checklist progress,
            # e.g. "waiting on dedicated phone number" — lets the 4 req_*
            # checkboxes be saved incrementally before all 4 are true.
            ("requirements_notes",         "TEXT"),
            # Onboarding checklist — this is the work done *during* the
            # onboarding stage, so unlike req_*/requirements_confirmed (which
            # gates entry into a stage) these gate the EXIT into active_client.
            ("onboard_products_uploaded",  "BOOLEAN NOT NULL DEFAULT FALSE"),
            ("onboard_whatsapp_connected", "BOOLEAN NOT NULL DEFAULT FALSE"),
            ("onboard_login_sent",         "BOOLEAN NOT NULL DEFAULT FALSE"),
            ("onboard_client_trained",     "BOOLEAN NOT NULL DEFAULT FALSE"),
            ("onboarding_checklist_notes", "TEXT"),
            # Direct admin→Sales Manager assignment, independent of the normal
            # ambassador_id/recruited_by_id chain — used for customers who signed
            # up on their own (company campaign/promo, not an ambassador referral)
            # but still need a manager chasing them for onboarding follow-up.
            # ambassador_id stays NULL on these rows; team_pipeline() matches on
            # this column as well as recruited_by_id so they show up in that
            # manager's queue like any other lead.
            ("sales_manager_id",           "INTEGER REFERENCES ambassadors(id)"),
        ]
        for col_name, col_def in _lead_pipeline_columns:
            if not _column_exists(cur, "ambassador_leads", col_name):
                cur.execute(f"ALTER TABLE ambassador_leads ADD COLUMN {col_name} {col_def}")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS lead_stage_history (
                id          SERIAL PRIMARY KEY,
                lead_id     INTEGER NOT NULL REFERENCES ambassador_leads(id) ON DELETE CASCADE,
                from_stage  VARCHAR(30),
                to_stage    VARCHAR(30) NOT NULL,
                changed_by  TEXT,
                notes       TEXT,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS lead_support_tickets (
                id          SERIAL PRIMARY KEY,
                lead_id     INTEGER NOT NULL REFERENCES ambassador_leads(id) ON DELETE CASCADE,
                subject     TEXT NOT NULL,
                notes       TEXT,
                created_by  TEXT,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                resolved_at TIMESTAMPTZ
            )
        """)

        # ── sales_manager_targets — admin-set monthly KPI targets per Sales
        # Manager, measured automatically against their real Team Pipeline
        # activity (see lead_pipeline.sales_manager_month_progress). One row
        # per manager per calendar month (period_month always the 1st).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS sales_manager_targets (
                id                     SERIAL PRIMARY KEY,
                ambassador_id          INTEGER NOT NULL REFERENCES ambassadors(id) ON DELETE CASCADE,
                period_month           DATE NOT NULL,
                target_new_leads       INTEGER NOT NULL DEFAULT 0,
                target_demos_done      INTEGER NOT NULL DEFAULT 0,
                target_active_clients  INTEGER NOT NULL DEFAULT 0,
                notes                  TEXT,
                created_by             TEXT,
                created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE (ambassador_id, period_month)
            )
        """)
        conn.commit()

        # ── merchant_pipeline_leads — merchant-facing Sales Pipeline CRM ──────
        # Deliberately a SEPARATE table (and separate history table below) from
        # ambassador_leads/lead_stage_history: this tracks a merchant's own
        # customers/deals, not PhiXtra onboarding leads. Keeping them fully
        # isolated avoids any lead_id collision between the two systems.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS merchant_pipeline_leads (
                id                  SERIAL PRIMARY KEY,
                tenant_id           INTEGER NOT NULL REFERENCES tenants(id),
                customer_name       TEXT NOT NULL,
                contact_person      TEXT,
                phone               TEXT,
                email               TEXT,
                notes               TEXT,
                deal_value          NUMERIC,
                stage               VARCHAR(30) NOT NULL DEFAULT 'new_lead',
                contact_channel     TEXT,
                contact_date        DATE,
                contact_notes       TEXT,
                qualified_date      DATE,
                qualified_notes     TEXT,
                proposal_date       DATE,
                proposal_notes      TEXT,
                negotiation_notes   TEXT,
                won_date            DATE,
                dropped_at          TIMESTAMPTZ,
                dropped_reason      TEXT,
                created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS merchant_pipeline_stage_history (
                id          SERIAL PRIMARY KEY,
                lead_id     INTEGER NOT NULL REFERENCES merchant_pipeline_leads(id) ON DELETE CASCADE,
                from_stage  VARCHAR(30),
                to_stage    VARCHAR(30) NOT NULL,
                changed_by  TEXT,
                notes       TEXT,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        conn.commit()

        # ── brevo_tenants — per-tenant Brevo API key + synced list ─────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS brevo_tenants (
                id              SERIAL PRIMARY KEY,
                tenant_id       INTEGER NOT NULL UNIQUE REFERENCES tenants(id),
                api_key         TEXT NOT NULL,
                folder_id       INTEGER,
                list_id         INTEGER,
                list_name       TEXT,
                connected_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                last_synced_at  TIMESTAMPTZ,
                last_sync_count INTEGER
            )
        """)
        conn.commit()

        # ── catalogue_categories ──────────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS catalogue_categories (
                id          SERIAL PRIMARY KEY,
                name        VARCHAR(100) NOT NULL,
                slug        VARCHAR(100) NOT NULL UNIQUE,
                icon        VARCHAR(50)  NOT NULL DEFAULT 'box',
                description TEXT,
                sort_order  INT          NOT NULL DEFAULT 0,
                is_active   BOOLEAN      NOT NULL DEFAULT TRUE,
                created_by  VARCHAR(100),
                created_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW()
            )
        """)

        # ── catalogue_attribute_definitions ──────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS catalogue_attribute_definitions (
                id              SERIAL PRIMARY KEY,
                category_id     INT          NOT NULL REFERENCES catalogue_categories(id) ON DELETE CASCADE,
                attribute_key   VARCHAR(50)  NOT NULL,
                attribute_label VARCHAR(100) NOT NULL,
                data_type       VARCHAR(20)  NOT NULL DEFAULT 'text',
                unit            VARCHAR(20),
                is_filterable   BOOLEAN      NOT NULL DEFAULT FALSE,
                is_required     BOOLEAN      NOT NULL DEFAULT FALSE,
                sort_order      INT          NOT NULL DEFAULT 0,
                UNIQUE (category_id, attribute_key)
            )
        """)

        # ── catalogue_products ────────────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS catalogue_products (
                id           SERIAL PRIMARY KEY,
                category_id  INT          NOT NULL REFERENCES catalogue_categories(id) ON DELETE CASCADE,
                brand        VARCHAR(128),
                model_name   VARCHAR(256) NOT NULL,
                model_number VARCHAR(128),
                sku          VARCHAR(128) UNIQUE,
                description  TEXT,
                image_url    TEXT,
                is_active    BOOLEAN      NOT NULL DEFAULT TRUE,
                created_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                updated_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_cat_products_category
                ON catalogue_products(category_id)
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_cat_products_brand
                ON catalogue_products(brand)
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_cat_products_active
                ON catalogue_products(is_active)
        """)

        # ── catalogue_product_attributes ──────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS catalogue_product_attributes (
                product_id       INT  NOT NULL REFERENCES catalogue_products(id) ON DELETE CASCADE,
                attribute_def_id INT  NOT NULL REFERENCES catalogue_attribute_definitions(id) ON DELETE CASCADE,
                value            TEXT,
                PRIMARY KEY (product_id, attribute_def_id)
            )
        """)

        # ── catalogue_uploads ─────────────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS catalogue_uploads (
                id             SERIAL PRIMARY KEY,
                admin_username VARCHAR(100),
                category_id    INT         REFERENCES catalogue_categories(id) ON DELETE SET NULL,
                filename       VARCHAR(255),
                total_rows     INT         NOT NULL DEFAULT 0,
                successful     INT         NOT NULL DEFAULT 0,
                failed         INT         NOT NULL DEFAULT 0,
                status         VARCHAR(20) NOT NULL DEFAULT 'completed',
                error_details  JSONB       NOT NULL DEFAULT '[]',
                created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)

        # ── onboarding_state: catalogue_setup_done column ────────────────
        if not _column_exists(cur, "onboarding_state", "catalogue_setup_done"):
            cur.execute("""
                ALTER TABLE onboarding_state
                ADD COLUMN catalogue_setup_done BOOLEAN NOT NULL DEFAULT FALSE
            """)

        # ── merchant_product_catalogue ────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS merchant_product_catalogue (
                merchant_id  INT          NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
                product_id   INT          NOT NULL REFERENCES catalogue_products(id) ON DELETE CASCADE,
                is_active    BOOLEAN      NOT NULL DEFAULT TRUE,
                selected_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                PRIMARY KEY (merchant_id, product_id)
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_merchant_cat_merchant
                ON merchant_product_catalogue(merchant_id)
        """)

        # ── plans ─────────────────────────────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS plans (
                id                  SERIAL PRIMARY KEY,
                slug                VARCHAR(32)   UNIQUE NOT NULL,
                name                VARCHAR(64)   NOT NULL,
                price_ngn           INTEGER       NOT NULL DEFAULT 0,
                price_usd           NUMERIC(10,2) NOT NULL DEFAULT 0,
                ai_messages_limit   INTEGER       NOT NULL DEFAULT 100,
                ai_agents_limit     INTEGER       NOT NULL DEFAULT 1,
                broadcasts_limit    INTEGER       NOT NULL DEFAULT 0,
                products_limit      INTEGER       NOT NULL DEFAULT 50,
                data_sources_limit  INTEGER       NOT NULL DEFAULT 1,
                feat_crm            BOOLEAN       NOT NULL DEFAULT FALSE,
                feat_advanced_ai    BOOLEAN       NOT NULL DEFAULT FALSE,
                feat_integrations   BOOLEAN       NOT NULL DEFAULT FALSE,
                feat_broadcasts     BOOLEAN       NOT NULL DEFAULT FALSE,
                feat_full_reports   BOOLEAN       NOT NULL DEFAULT FALSE,
                feat_multi_agents   BOOLEAN       NOT NULL DEFAULT FALSE,
                overage_per_msg_ngn NUMERIC(10,4) NOT NULL DEFAULT 10,
                overage_per_msg_usd NUMERIC(10,6) NOT NULL DEFAULT 0.006000,
                is_active           BOOLEAN       NOT NULL DEFAULT TRUE,
                sort_order          INTEGER       NOT NULL DEFAULT 0,
                created_at          TIMESTAMPTZ   NOT NULL DEFAULT NOW()
            )
        """)

        # Built-in plans are seeded once only — see _seed_plans_once. Every
        # plan that exists now counts as seeded, so a deleted one stays gone.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS plan_seed_seen (
                slug      VARCHAR(64) PRIMARY KEY,
                seen_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("INSERT INTO plan_seed_seen (slug) SELECT slug FROM plans ON CONFLICT DO NOTHING")

        # Seed the 4 plans (idempotent — slug is UNIQUE)
        _seed_plans_once(cur, ["free", "starter", "growth", "pro"], """
            INSERT INTO plans
                (slug, name, price_ngn, price_usd,
                 ai_messages_limit, ai_agents_limit, broadcasts_limit,
                 products_limit, data_sources_limit,
                 feat_crm, feat_advanced_ai, feat_integrations,
                 feat_broadcasts, feat_full_reports, feat_multi_agents,
                 overage_per_msg_ngn, overage_per_msg_usd, sort_order)
            VALUES
              ('free',    'Free',    0,      0,     100,    1,  0,    50,   1,  FALSE,FALSE,FALSE,FALSE,FALSE,FALSE, 10,     0.006000, 0),
              ('starter', 'Starter', 15000,  10.00, 2000,   2,  500,  500,  3,  TRUE, FALSE,TRUE, TRUE, TRUE, TRUE,   5,     0.003000, 1),
              ('growth',  'Growth',  48000,  30.00, 10000,  5,  5000, 2000, 10, TRUE, TRUE, TRUE, TRUE, TRUE, TRUE,   3,     0.002000, 2),
              ('pro',     'Pro',     120000, 75.00, 50000, -1,  -1,   -1,   -1, TRUE, TRUE, TRUE, TRUE, TRUE, TRUE,   2,     0.001200, 3)
            ON CONFLICT (slug) DO NOTHING
        """)

        # ── quota_overage_log ──────────────────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS quota_overage_log (
                id          BIGSERIAL PRIMARY KEY,
                tenant_id   INTEGER      NOT NULL,
                logged_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                plan_slug   VARCHAR(32),
                msgs_used   INTEGER,
                msgs_limit  INTEGER,
                rate_ngn    NUMERIC(10,4),
                notified    BOOLEAN      NOT NULL DEFAULT FALSE
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_quota_overage_tenant
                ON quota_overage_log(tenant_id, logged_at)
        """)

        # ── tenants: add plan columns ──────────────────────────────────────────
        if not _column_exists(cur, "tenants", "plan_id"):
            cur.execute("ALTER TABLE tenants ADD COLUMN plan_id INTEGER REFERENCES plans(id) DEFAULT 1")
        if not _column_exists(cur, "tenants", "billing_cycle"):
            cur.execute("ALTER TABLE tenants ADD COLUMN billing_cycle VARCHAR(10) NOT NULL DEFAULT 'monthly'")
        if not _column_exists(cur, "tenants", "plan_period_start"):
            cur.execute("ALTER TABLE tenants ADD COLUMN plan_period_start DATE NOT NULL DEFAULT CURRENT_DATE")
        if not _column_exists(cur, "tenants", "quota_notified_at"):
            cur.execute("ALTER TABLE tenants ADD COLUMN quota_notified_at TIMESTAMPTZ DEFAULT NULL")
        if not _column_exists(cur, "tenants", "trial_ends_at"):
            cur.execute("ALTER TABLE tenants ADD COLUMN trial_ends_at DATE DEFAULT NULL")
        if not _column_exists(cur, "tenants", "is_founder"):
            cur.execute("ALTER TABLE tenants ADD COLUMN is_founder BOOLEAN NOT NULL DEFAULT FALSE")
        if not _column_exists(cur, "tenants", "founder_year"):
            cur.execute("ALTER TABLE tenants ADD COLUMN founder_year SMALLINT NOT NULL DEFAULT 0")
        if not _column_exists(cur, "tenants", "trial_granted_at"):
            cur.execute("ALTER TABLE tenants ADD COLUMN trial_granted_at TIMESTAMPTZ DEFAULT NULL")
        if not _column_exists(cur, "tenants", "ai_enabled"):
            # PhiXtra-admin-controlled switch: whether this tenant's WhatsApp
            # number is allowed to receive AI-generated replies at all.
            # Defaults TRUE so every existing AI-product tenant is unaffected;
            # PhiXtra Connect signups explicitly set this FALSE at registration.
            cur.execute("ALTER TABLE tenants ADD COLUMN ai_enabled BOOLEAN NOT NULL DEFAULT TRUE")
        if not _column_exists(cur, "wa_tenants", "ai_enabled"):
            # Same PhiXtra-admin-only switch, per WhatsApp number (2026-10-01):
            # a business with two numbers can keep AI on one (sales) and make
            # the other staff-only (support). AI replies only when BOTH this
            # and tenants.ai_enabled are on. Defaults TRUE — no change for
            # any existing number.
            cur.execute("ALTER TABLE wa_tenants ADD COLUMN ai_enabled BOOLEAN NOT NULL DEFAULT TRUE")
        if not _column_exists(cur, "wa_tenants", "label"):
            # A short name the business gives each WhatsApp number, e.g.
            # "Sales" or "Support line" (2026-10-01) — shown under the number
            # on the Connect page and the Team access panel. Optional.
            cur.execute("ALTER TABLE wa_tenants ADD COLUMN label VARCHAR(60)")
        if not _column_exists(cur, "tenants", "crm_enabled"):
            # PhiXtra-admin-controlled switch: whether this tenant's Sales
            # Pipeline (CRM) pages are unlocked on PhiXtra Connect. Defaults
            # TRUE as of 2026-09-08 — CRM ships free to every Connect
            # business by default; admin can still turn it off per business
            # if ever needed. This flag is ONLY ever checked when the
            # request is on connect.phixtra.com — it has zero effect on
            # portal.phixtra.com, where Sales Pipeline is already available
            # to every tenant regardless of plan.
            cur.execute("ALTER TABLE tenants ADD COLUMN crm_enabled BOOLEAN NOT NULL DEFAULT TRUE")

        # ── wa_campaign_recipients ─────────────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS wa_campaign_recipients (
                id          BIGSERIAL PRIMARY KEY,
                campaign_id BIGINT      NOT NULL REFERENCES wa_campaigns(id) ON DELETE CASCADE,
                tenant_id   INTEGER     NOT NULL,
                phone       VARCHAR(30) NOT NULL,
                status      VARCHAR(20) NOT NULL DEFAULT 'pending',
                error_msg   TEXT,
                sent_at     TIMESTAMPTZ
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_wcr_campaign
                ON wa_campaign_recipients(campaign_id)
        """)
        # meta_message_id: lets the async delivery-status webhook (sent →
        # delivered → read, or failed with Meta's real rejection reason) match
        # back to the recipient row it belongs to — the initial send only
        # knows "accepted by Meta", not what happens to the message after.
        if not _column_exists(cur, "wa_campaign_recipients", "meta_message_id"):
            cur.execute("ALTER TABLE wa_campaign_recipients ADD COLUMN meta_message_id VARCHAR(128)")
        if not _column_exists(cur, "wa_campaign_recipients", "updated_at"):
            cur.execute("ALTER TABLE wa_campaign_recipients ADD COLUMN updated_at TIMESTAMPTZ DEFAULT NOW()")
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_wcr_meta_message_id
                ON wa_campaign_recipients(meta_message_id)
        """)

        # ── email_domains: per-tenant ZeptoMail sending identity ────────────────
        # Admin-configured, not tenant self-serve: the Mail Agent + domain
        # verification (SPF/DKIM) happen manually in the ZeptoMail dashboard
        # under the platform's own ZeptoMail account (ZeptoMail's domain/agent
        # management API requires a separate OAuth2 grant, not worth building
        # for this volume yet). An admin pastes the resulting Send Mail Token
        # here per tenant after doing that setup. Token is encrypted at rest
        # with the same Fernet helper Zoho/Google Sheets use (_encrypt_ds).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_domains (
                id                  SERIAL PRIMARY KEY,
                tenant_id           INTEGER      NOT NULL UNIQUE,
                domain              VARCHAR(255) NOT NULL,
                from_email          VARCHAR(255) NOT NULL,
                from_name           VARCHAR(120),
                zeptomail_token_enc TEXT         NOT NULL,
                status              VARCHAR(20)  NOT NULL DEFAULT 'active',
                created_at          TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                updated_at          TIMESTAMPTZ  NOT NULL DEFAULT NOW()
            )
        """)

        # ── email_campaigns ───────────────────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_campaigns (
                id             BIGSERIAL PRIMARY KEY,
                tenant_id      INTEGER      NOT NULL,
                name           VARCHAR(255) NOT NULL,
                subject        VARCHAR(255) NOT NULL,
                preheader      VARCHAR(255),
                html_body      TEXT         NOT NULL,
                status         VARCHAR(20)  NOT NULL DEFAULT 'draft',
                scheduled_at   TIMESTAMPTZ,
                segment_id     INTEGER,
                recipients     TEXT,
                total_count    INTEGER      NOT NULL DEFAULT 0,
                sent_count     INTEGER      NOT NULL DEFAULT 0,
                failed_count   INTEGER      NOT NULL DEFAULT 0,
                from_domain_id INTEGER REFERENCES email_domains(id),
                created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                completed_at   TIMESTAMPTZ
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_email_campaigns_tenant
                ON email_campaigns(tenant_id)
        """)
        if not _column_exists(cur, "email_campaigns", "exclude_label_ids"):
            cur.execute("ALTER TABLE email_campaigns ADD COLUMN exclude_label_ids INTEGER[]")

        # ── email_campaign_recipients ────────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_campaign_recipients (
                id          BIGSERIAL PRIMARY KEY,
                campaign_id BIGINT       NOT NULL REFERENCES email_campaigns(id) ON DELETE CASCADE,
                tenant_id   INTEGER      NOT NULL,
                email       VARCHAR(255) NOT NULL,
                status      VARCHAR(20)  NOT NULL DEFAULT 'pending',
                error_msg   TEXT,
                sent_at     TIMESTAMPTZ
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_ecr_campaign
                ON email_campaign_recipients(campaign_id)
        """)

        # ── email_suppressions: unsubscribe/bounce/complaint do-not-email list ──
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_suppressions (
                id         BIGSERIAL PRIMARY KEY,
                tenant_id  INTEGER      NOT NULL,
                email      VARCHAR(255) NOT NULL,
                reason     VARCHAR(20)  NOT NULL DEFAULT 'unsubscribe',
                created_at TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                UNIQUE(tenant_id, email)
            )
        """)

        # ── email_segments / email_segment_leads: reusable named groups of Sales
        # Pipeline contacts, so a campaign can target a saved subset instead of
        # only "all pipeline contacts" or a one-off pasted list ──────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_segments (
                id         SERIAL PRIMARY KEY,
                tenant_id  INTEGER      NOT NULL,
                name       VARCHAR(120) NOT NULL,
                created_at TIMESTAMPTZ  NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_email_segments_tenant
                ON email_segments(tenant_id)
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_segment_leads (
                segment_id INTEGER NOT NULL REFERENCES email_segments(id) ON DELETE CASCADE,
                lead_id    INTEGER NOT NULL REFERENCES merchant_pipeline_leads(id) ON DELETE CASCADE,
                added_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (segment_id, lead_id)
            )
        """)

        # ── lead_labels / lead_label_leads: freeform status tags on a Sales Pipeline
        # lead (e.g. "Bounced", "VIP"). Deliberately a separate system from
        # email_segments — a segment is an audience you'd email; a label is a fact
        # about the lead itself, and must never show up as something you can pick as
        # a campaign's send-to audience. ─────────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS lead_labels (
                id         SERIAL PRIMARY KEY,
                tenant_id  INTEGER      NOT NULL,
                name       VARCHAR(60)  NOT NULL,
                created_at TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                UNIQUE(tenant_id, name)
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_lead_labels_tenant
                ON lead_labels(tenant_id)
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS lead_label_leads (
                label_id INTEGER NOT NULL REFERENCES lead_labels(id) ON DELETE CASCADE,
                lead_id  INTEGER NOT NULL REFERENCES merchant_pipeline_leads(id) ON DELETE CASCADE,
                added_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (label_id, lead_id)
            )
        """)

        # ── lead_website_checks: record of the one-off website check of 16 Oct
        # 2026 (why each lead's saved website failed). Not read by the portal;
        # labels are manual. No FK on purpose: one would lock merchant_pipeline_leads. ──
        cur.execute("""
            CREATE TABLE IF NOT EXISTS lead_website_checks (
                lead_id    INTEGER PRIMARY KEY,
                tenant_id  INTEGER     NOT NULL,
                website    TEXT,
                reason     TEXT        NOT NULL,
                checked_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)

        # ── Labels for every business, 2026-10-16: colour, meaning, and who can
        # see each label — business (everyone), private (only whoever made it)
        # or group (chosen departments/staff + whoever made it). Business label
        # names stay unique per business; private/group names may repeat.
        # label_visible(id) is the ONE rule every page uses to hide labels a
        # person may not see — it reads who is asking from phixtra.actor_*
        # (set per connection by db.get_db_connection). Owners don't see staff's
        # private/group labels either (user, 2026-10-16). ──────────────────────
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name='lead_labels'")
        _ll_cols = {r[0] for r in cur.fetchall()}
        for _col, _ddl in (("colour", "VARCHAR(12)"), ("description", "VARCHAR(200)"),
                           ("visibility", "VARCHAR(10) NOT NULL DEFAULT 'business'"),
                           ("created_by_key", "VARCHAR(40)")):
            if _col not in _ll_cols:
                cur.execute("SET LOCAL lock_timeout = '5s'")
                cur.execute(f"ALTER TABLE lead_labels ADD COLUMN IF NOT EXISTS {_col} {_ddl}")
        cur.execute("SELECT 1 FROM pg_constraint WHERE conname='lead_labels_tenant_id_name_key'")
        if cur.fetchone():
            cur.execute("SET LOCAL lock_timeout = '5s'")
            cur.execute("ALTER TABLE lead_labels DROP CONSTRAINT IF EXISTS lead_labels_tenant_id_name_key")
        cur.execute("SELECT to_regclass('lead_labels_business_name_uq')")
        if cur.fetchone()[0] is None:
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS lead_labels_business_name_uq "
                        "ON lead_labels (tenant_id, name) WHERE visibility='business'")
        if not _table_exists(cur, "lead_label_access"):
            cur.execute("""
                CREATE TABLE IF NOT EXISTS lead_label_access (
                    label_id INTEGER    NOT NULL REFERENCES lead_labels(id) ON DELETE CASCADE,
                    kind     VARCHAR(6) NOT NULL,          -- 'dept' or 'member'
                    ref_id   INTEGER    NOT NULL,          -- tenant_departments.id / team_members.id
                    PRIMARY KEY (label_id, kind, ref_id)
                )
            """)
        cur.execute("SELECT 1 FROM pg_proc WHERE proname='label_visible'")
        if not cur.fetchone():
            cur.execute("""
                CREATE OR REPLACE FUNCTION label_visible(p_id INTEGER) RETURNS BOOLEAN
                LANGUAGE sql STABLE AS $$
                    SELECT EXISTS (
                        SELECT 1 FROM lead_labels l WHERE l.id = p_id AND (
                            l.visibility = 'business'
                            OR l.created_by_key = current_setting('phixtra.actor_key', true)
                            OR (l.visibility = 'group' AND EXISTS (
                                SELECT 1 FROM lead_label_access a WHERE a.label_id = l.id AND (
                                    (a.kind = 'member' AND a.ref_id::text = current_setting('phixtra.actor_member', true))
                                 OR (a.kind = 'dept'   AND a.ref_id::text = current_setting('phixtra.actor_dept', true))))))
                    )
                $$
            """)
        # New tick "Add and remove labels on leads" — starts ON only for roles
        # that already had "Edit a Label" (user, 2026-10-16); plans that grant
        # Edit a Label grant it too. Set once.
        cur.execute("CREATE TABLE IF NOT EXISTS role_key_backfill_seen (feature_key TEXT PRIMARY KEY)")
        cur.execute("SELECT 1 FROM role_key_backfill_seen WHERE feature_key='crm.tags_assign'")
        if not cur.fetchone() and _table_exists(cur, "tenant_roles") and _table_exists(cur, "plan_feature_grants"):
            cur.execute("""UPDATE tenant_roles SET permissions = permissions || jsonb_build_object('crm.tags_assign', true)
                           WHERE (permissions->>'crm.tags_edit') = 'true'""")
            cur.execute("SELECT plan_id FROM plan_feature_grants WHERE feature_key='crm.tags_edit'")
            for (_pid,) in cur.fetchall():
                cur.execute(_GRANT_ONCE_SQL, (_pid, "crm.tags_assign"))
            cur.execute("INSERT INTO feature_catalog_seen (feature_key) VALUES ('crm.tags_assign') ON CONFLICT DO NOTHING")
            cur.execute("INSERT INTO role_key_backfill_seen (feature_key) VALUES ('crm.tags_assign')")

        # ── Your own columns on Leads + Sales Pipeline (2026-10-16). Anyone may
        # make a private or group column; a column for everyone needs a role tick.
        # Values of a private column are only seen by whoever made it. Types:
        # text, number, date, yesno, choice, multi. Choices are [{id,name,colour}]
        # and values store choice ids, so renaming a choice never touches values.
        # column_visible(id) = the ONE rule, same as label_visible(). ───────────
        if not _table_exists(cur, "lead_columns"):
            cur.execute("""
                CREATE TABLE IF NOT EXISTS lead_columns (
                    id             SERIAL PRIMARY KEY,
                    tenant_id      INTEGER      NOT NULL,
                    name           VARCHAR(60)  NOT NULL,
                    col_type       VARCHAR(10)  NOT NULL,
                    choices        JSONB        NOT NULL DEFAULT '[]'::jsonb,
                    visibility     VARCHAR(10)  NOT NULL DEFAULT 'private',
                    created_by_key VARCHAR(40),
                    created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS lead_columns_tenant_idx ON lead_columns (tenant_id)")
        if not _table_exists(cur, "lead_column_access"):
            cur.execute("""
                CREATE TABLE IF NOT EXISTS lead_column_access (
                    column_id INTEGER    NOT NULL REFERENCES lead_columns(id) ON DELETE CASCADE,
                    kind      VARCHAR(6) NOT NULL,
                    ref_id    INTEGER    NOT NULL,
                    PRIMARY KEY (column_id, kind, ref_id)
                )
            """)
        # No FK to merchant_pipeline_leads on purpose (would lock that busy table).
        if not _table_exists(cur, "lead_column_values"):
            cur.execute("""
                CREATE TABLE IF NOT EXISTS lead_column_values (
                    column_id      INTEGER     NOT NULL REFERENCES lead_columns(id) ON DELETE CASCADE,
                    lead_id        INTEGER     NOT NULL,
                    value          JSONB       NOT NULL,
                    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_by_key VARCHAR(40),
                    PRIMARY KEY (column_id, lead_id)
                )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS lead_column_values_lead_idx ON lead_column_values (lead_id)")
        if not _table_exists(cur, "lead_column_hidden"):
            cur.execute("""
                CREATE TABLE IF NOT EXISTS lead_column_hidden (
                    column_id INTEGER     NOT NULL REFERENCES lead_columns(id) ON DELETE CASCADE,
                    actor_key VARCHAR(40) NOT NULL,
                    PRIMARY KEY (column_id, actor_key)
                )
            """)
        cur.execute("SELECT 1 FROM pg_proc WHERE proname='column_visible'")
        if not cur.fetchone():
            cur.execute("""
                CREATE OR REPLACE FUNCTION column_visible(p_id INTEGER) RETURNS BOOLEAN
                LANGUAGE sql STABLE AS $$
                    SELECT EXISTS (
                        SELECT 1 FROM lead_columns c WHERE c.id = p_id AND (
                            c.visibility = 'business'
                            OR c.created_by_key = current_setting('phixtra.actor_key', true)
                            OR (c.visibility = 'group' AND EXISTS (
                                SELECT 1 FROM lead_column_access a WHERE a.column_id = c.id AND (
                                    (a.kind = 'member' AND a.ref_id::text = current_setting('phixtra.actor_member', true))
                                 OR (a.kind = 'dept'   AND a.ref_id::text = current_setting('phixtra.actor_dept', true))))))
                    )
                $$
            """)
        # Ticks: "Make my own columns" ON for every role that can open Leads
        # (user, 2026-10-16); the three "for everyone" ticks start off for roles
        # (the owner always has them). Plans that include Leads get all four.
        cur.execute("CREATE TABLE IF NOT EXISTS role_key_backfill_seen (feature_key TEXT PRIMARY KEY)")
        cur.execute("SELECT 1 FROM role_key_backfill_seen WHERE feature_key='crm.columns_own'")
        if not cur.fetchone() and _table_exists(cur, "tenant_roles") and _table_exists(cur, "plan_feature_grants"):
            cur.execute("""UPDATE tenant_roles SET permissions = permissions || jsonb_build_object('crm.columns_own', true)
                           WHERE (permissions->>'leads.page') = 'true'""")
            cur.execute("SELECT plan_id FROM plan_feature_grants WHERE feature_key='leads.page'")
            _lp = [r[0] for r in cur.fetchall()]
            for _k in ("crm.columns_own", "crm.columns_create", "crm.columns_edit", "crm.columns_delete"):
                for _pid in _lp:
                    cur.execute(_GRANT_ONCE_SQL, (_pid, _k))
                cur.execute("INSERT INTO feature_catalog_seen (feature_key) VALUES (%s) ON CONFLICT DO NOTHING", (_k,))
            cur.execute("INSERT INTO role_key_backfill_seen (feature_key) VALUES ('crm.columns_own')")

        # ── The Comeback Sequence: automatic onboarding win-back emails ───────────
        # onboarding_nudge_log's UNIQUE(customer_id, email_key) is the concurrency
        # guard — two gunicorn workers scanning at the same moment both try the
        # INSERT, only one wins, so a customer can never receive the same fixed
        # email twice regardless of how many workers/scans overlap.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS onboarding_nudge_log (
                id          BIGSERIAL PRIMARY KEY,
                customer_id INTEGER      NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
                tenant_id   INTEGER      NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                email_key   VARCHAR(40)  NOT NULL,
                sent_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                UNIQUE(customer_id, email_key)
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_onboarding_nudge_log_sent_at
                ON onboarding_nudge_log(sent_at DESC)
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS onboarding_nudge_unsubscribes (
                id          SERIAL PRIMARY KEY,
                customer_id INTEGER      NOT NULL UNIQUE REFERENCES customers(id) ON DELETE CASCADE,
                email       VARCHAR(255) NOT NULL,
                created_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS onboarding_nudge_settings (
                id      SMALLINT PRIMARY KEY DEFAULT 1,
                enabled BOOLEAN  NOT NULL DEFAULT TRUE,
                CHECK (id = 1)
            )
        """)
        cur.execute("""
            INSERT INTO onboarding_nudge_settings (id, enabled)
            VALUES (1, TRUE)
            ON CONFLICT (id) DO NOTHING
        """)

        # ── login_attempts: rate-limit failed ambassador logins ───────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS login_attempts (
                id           SERIAL       PRIMARY KEY,
                ip_address   VARCHAR(45)  NOT NULL,
                email        VARCHAR(255),
                attempted_at TIMESTAMPTZ  NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_login_attempts_ip_time
            ON login_attempts(ip_address, attempted_at)
        """)

        # ── ambassador_audit_log: permanent login audit trail (success/fail/logout) ──
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ambassador_audit_log (
                id              SERIAL       PRIMARY KEY,
                ambassador_id   INTEGER      REFERENCES ambassadors(id),
                email_attempted VARCHAR(255),
                event_type      VARCHAR(20)  NOT NULL,
                failure_reason  VARCHAR(50),
                ip_address      VARCHAR(45),
                user_agent      TEXT,
                created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_amb_audit_ambassador
            ON ambassador_audit_log(ambassador_id, created_at)
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_amb_audit_event
            ON ambassador_audit_log(event_type, created_at)
        """)

        # ── Unique constraints on ambassadors: block duplicate phone / whatsapp ──
        if _table_exists(cur, "ambassadors"):
            if not _constraint_exists(cur, "ambassadors_phone_key"):
                cur.execute(
                    "ALTER TABLE ambassadors ADD CONSTRAINT ambassadors_phone_key UNIQUE (phone)"
                )
            if not _constraint_exists(cur, "ambassadors_whatsapp_key"):
                cur.execute(
                    "ALTER TABLE ambassadors ADD CONSTRAINT ambassadors_whatsapp_key UNIQUE (whatsapp_number)"
                )

        # ── Per-ambassador demo portal tenant ─────────────────────────────────────
        if not _column_exists(cur, "tenants", "is_demo"):
            cur.execute(
                "ALTER TABLE tenants ADD COLUMN is_demo BOOLEAN NOT NULL DEFAULT FALSE"
            )
        # Staff practice account (2026-10-02): a private copy of a business's
        # setup with made-up data. Also is_demo (kept out of customer reports);
        # is_training shows the training banner and blocks real email sending.
        if not _column_exists(cur, "tenants", "is_training"):
            cur.execute(
                "ALTER TABLE tenants ADD COLUMN is_training BOOLEAN NOT NULL DEFAULT FALSE"
            )
        # Account kind real / demo / test (8 Nov 2026, item 11) — see account_kind.py
        import account_kind as _ak
        _ak.schema(cur)
        if _table_exists(cur, "ambassadors"):
            if not _column_exists(cur, "ambassadors", "demo_tenant_id"):
                cur.execute(
                    "ALTER TABLE ambassadors ADD COLUMN demo_tenant_id INTEGER REFERENCES tenants(id)"
                )
            if not _column_exists(cur, "ambassadors", "demo_token"):
                cur.execute(
                    "ALTER TABLE ambassadors ADD COLUMN demo_token VARCHAR(64) UNIQUE"
                )

        # ── Sales Manager role + recruitment hierarchy ────────────────────────────
        if _table_exists(cur, "ambassadors"):
            if not _column_exists(cur, "ambassadors", "role"):
                cur.execute(
                    "ALTER TABLE ambassadors ADD COLUMN role VARCHAR(20) NOT NULL DEFAULT 'ambassador'"
                )
            if not _column_exists(cur, "ambassadors", "recruited_by_id"):
                cur.execute(
                    "ALTER TABLE ambassadors ADD COLUMN recruited_by_id INTEGER REFERENCES ambassadors(id)"
                )
            if not _column_exists(cur, "ambassadors", "managed_product"):
                cur.execute(
                    "ALTER TABLE ambassadors ADD COLUMN managed_product VARCHAR(20)"
                )
                # Backfill (2026-07-06 redesign): infer each existing sales
                # manager's product from whichever product their own recruits
                # are enrolled in most. Ambiguous/no-recruit managers are left
                # NULL — admin must set managed_product manually before that
                # manager can recruit again.
                if _table_exists(cur, "ambassador_products"):
                    cur.execute("""
                        UPDATE ambassadors sm
                        SET managed_product = sub.product
                        FROM (
                            SELECT DISTINCT ON (a.recruited_by_id)
                                   a.recruited_by_id, ap.product
                            FROM ambassadors a
                            JOIN ambassador_products ap ON ap.ambassador_id = a.id
                            WHERE a.recruited_by_id IS NOT NULL
                            GROUP BY a.recruited_by_id, ap.product
                            ORDER BY a.recruited_by_id, COUNT(*) DESC
                        ) sub
                        WHERE sm.id = sub.recruited_by_id
                          AND sm.role = 'sales_manager'
                          AND sm.managed_product IS NULL
                    """)

        # ── tenant_agents: AI agent profiles per tenant ──────────────────────────
        if not _table_exists(cur, "tenant_agents"):
            cur.execute("""
                CREATE TABLE tenant_agents (
                    id            SERIAL PRIMARY KEY,
                    tenant_id     INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                    name          VARCHAR(100) NOT NULL DEFAULT 'Default Agent',
                    description   TEXT,
                    system_prompt TEXT NOT NULL DEFAULT '',
                    is_active     BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE UNIQUE INDEX uq_one_active_agent_per_tenant
                    ON tenant_agents (tenant_id) WHERE is_active = TRUE
            """)
            cur.execute("""
                INSERT INTO tenant_agents (tenant_id, name, system_prompt, is_active)
                SELECT t.id, 'Default Agent', COALESCE(t.system_prompt, ''), TRUE
                FROM tenants t
            """)

        # ── wa_tenants: multi-number support ────────────────────────────────────
        # Drop old 1-number-per-tenant unique constraint if still present
        cur.execute("""
            SELECT constraint_name FROM information_schema.table_constraints
            WHERE table_name='wa_tenants' AND constraint_name='wa_tenants_tenant_id_key'
        """)
        if cur.fetchone():
            cur.execute("ALTER TABLE wa_tenants DROP CONSTRAINT wa_tenants_tenant_id_key")

        # Add agent_id FK column to wa_tenants if missing
        if not _column_exists(cur, "wa_tenants", "agent_id"):
            cur.execute("""
                ALTER TABLE wa_tenants
                ADD COLUMN agent_id INTEGER REFERENCES tenant_agents(id) ON DELETE SET NULL
            """)

        # Rename agents_limit → ai_agents_limit if old column still exists
        if _column_exists(cur, "plans", "agents_limit"):
            cur.execute("ALTER TABLE plans RENAME COLUMN agents_limit TO ai_agents_limit")
            cur.execute("UPDATE plans SET ai_agents_limit = 1 WHERE slug = 'free'")
            cur.execute("UPDATE plans SET ai_agents_limit = 1 WHERE slug = 'starter'")
            cur.execute("UPDATE plans SET ai_agents_limit = 3 WHERE slug = 'growth'")
            cur.execute("UPDATE plans SET ai_agents_limit = 10 WHERE slug = 'pro'")

        # ── catalogue_departments ─────────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS catalogue_departments (
                id          SERIAL PRIMARY KEY,
                name        VARCHAR(100) NOT NULL,
                slug        VARCHAR(100) NOT NULL UNIQUE,
                icon        VARCHAR(50)  NOT NULL DEFAULT '🏪',
                description TEXT,
                sort_order  INT          NOT NULL DEFAULT 0,
                is_active   BOOLEAN      NOT NULL DEFAULT TRUE,
                created_by  VARCHAR(100),
                created_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW()
            )
        """)

        # Seed 7 built-in departments (idempotent)
        cur.execute("""
            INSERT INTO catalogue_departments (name, slug, icon, description, sort_order)
            VALUES
              ('Electronics',          'electronics',   '📱', 'Phones, laptops, TVs, gadgets and accessories',            1),
              ('Pharmacy',             'pharmacy',      '💊', 'Medications, supplements, medical devices and health aids', 2),
              ('Beauty & Cosmetics',   'beauty',        '💄', 'Skincare, haircare, makeup and personal care products',     3),
              ('Supermarket / FMCG',   'supermarket',   '🛒', 'Food, beverages, household items and everyday consumables', 4),
              ('Office Equipment',     'office',        '🖨', 'Printers, furniture, stationery and office supplies',       5),
              ('Furniture',            'furniture',     '🛋', 'Home and office furniture, décor and fixtures',             6),
              ('Apparel & Fashion',    'fashion',       '👗', 'Clothing, footwear, bags and fashion accessories',          7)
            ON CONFLICT (slug) DO NOTHING
        """)

        # ── catalogue_subcategories ───────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS catalogue_subcategories (
                id          SERIAL PRIMARY KEY,
                category_id INT          NOT NULL REFERENCES catalogue_categories(id) ON DELETE CASCADE,
                name        VARCHAR(100) NOT NULL,
                slug        VARCHAR(100) NOT NULL,
                sort_order  INT          NOT NULL DEFAULT 0,
                is_active   BOOLEAN      NOT NULL DEFAULT TRUE,
                UNIQUE (category_id, slug)
            )
        """)

        # ── catalogue_categories: add department_id column ────────────────
        if not _column_exists(cur, "catalogue_categories", "department_id"):
            cur.execute("""
                ALTER TABLE catalogue_categories
                ADD COLUMN department_id INT REFERENCES catalogue_departments(id) ON DELETE SET NULL
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_cat_categories_department
                    ON catalogue_categories(department_id)
            """)

        # ── onboarding_state: default_department_id for admin-assigned dept
        if not _column_exists(cur, "onboarding_state", "default_department_id"):
            cur.execute("""
                ALTER TABLE onboarding_state
                ADD COLUMN default_department_id INT REFERENCES catalogue_departments(id) ON DELETE SET NULL
            """)

        # ── catalogue_variant_types ───────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS catalogue_variant_types (
                id          SERIAL PRIMARY KEY,
                category_id INT          NOT NULL REFERENCES catalogue_categories(id) ON DELETE CASCADE,
                name        VARCHAR(50)  NOT NULL,
                sort_order  INT          NOT NULL DEFAULT 0,
                UNIQUE (category_id, name)
            )
        """)

        # ── catalogue_variant_options ─────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS catalogue_variant_options (
                id              SERIAL PRIMARY KEY,
                variant_type_id INT          NOT NULL REFERENCES catalogue_variant_types(id) ON DELETE CASCADE,
                value           VARCHAR(100) NOT NULL,
                sort_order      INT          NOT NULL DEFAULT 0,
                UNIQUE (variant_type_id, value)
            )
        """)

        # ── catalogue_product_variants ────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS catalogue_product_variants (
                id             SERIAL PRIMARY KEY,
                product_id     INT           NOT NULL REFERENCES catalogue_products(id) ON DELETE CASCADE,
                sku            VARCHAR(128)  UNIQUE,
                price_modifier NUMERIC(10,2) NOT NULL DEFAULT 0,
                stock_status   VARCHAR(20)   NOT NULL DEFAULT 'in_stock',
                is_active      BOOLEAN       NOT NULL DEFAULT TRUE,
                variant_combo  JSONB         NOT NULL DEFAULT '{}',
                created_at     TIMESTAMPTZ   NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_prod_variants_product
                ON catalogue_product_variants(product_id)
        """)

        # ── merchant_product_variants ─────────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS merchant_product_variants (
                merchant_id INT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
                variant_id  INT NOT NULL REFERENCES catalogue_product_variants(id) ON DELETE CASCADE,
                is_active   BOOLEAN NOT NULL DEFAULT TRUE,
                selected_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (merchant_id, variant_id)
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_merchant_prod_variants_merchant
                ON merchant_product_variants(merchant_id)
        """)

        # ── catalogue_products: extended fields (Phase 3) ────────────────
        for col, ddl in [
            ("barcode",         "VARCHAR(64)"),
            ("unit_of_measure", "VARCHAR(20)"),
            ("weight_value",    "NUMERIC(10,3)"),
            ("weight_unit",     "VARCHAR(10)"),
            ("shelf_life_days", "INT"),
            ("requires_rxn",    "BOOLEAN"),
            ("regulatory_ref",  "VARCHAR(128)"),
            ("dimensions_cm",   "VARCHAR(64)"),
        ]:
            if not _column_exists(cur, "catalogue_products", col):
                cur.execute(f"ALTER TABLE catalogue_products ADD COLUMN {col} {ddl}")

        # ── catalogue_industry_templates ──────────────────────────────────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS catalogue_industry_templates (
                id            SERIAL PRIMARY KEY,
                name          VARCHAR(100) NOT NULL,
                slug          VARCHAR(100) NOT NULL UNIQUE,
                department_id INT REFERENCES catalogue_departments(id) ON DELETE SET NULL,
                attributes    JSONB        NOT NULL DEFAULT '[]',
                is_builtin    BOOLEAN      NOT NULL DEFAULT FALSE,
                created_by    VARCHAR(100),
                created_at    TIMESTAMPTZ  NOT NULL DEFAULT NOW()
            )
        """)

        # Seed 7 built-in templates (idempotent via slug UNIQUE)
        import json as _json

        _templates = [
            ("Electronics", "electronics", "electronics", [
                {"key": "storage",       "label": "Storage",          "data_type": "text",   "unit": "GB",  "is_required": False, "is_filterable": True,  "sort_order": 1},
                {"key": "ram",           "label": "RAM",              "data_type": "text",   "unit": "GB",  "is_required": False, "is_filterable": True,  "sort_order": 2},
                {"key": "display",       "label": "Display Size",     "data_type": "text",   "unit": "inch","is_required": False, "is_filterable": False, "sort_order": 3},
                {"key": "processor",     "label": "Processor",        "data_type": "text",   "unit": "",    "is_required": False, "is_filterable": False, "sort_order": 4},
                {"key": "battery",       "label": "Battery",          "data_type": "text",   "unit": "mAh", "is_required": False, "is_filterable": False, "sort_order": 5},
                {"key": "connectivity",  "label": "Connectivity",     "data_type": "text",   "unit": "",    "is_required": False, "is_filterable": True,  "sort_order": 6},
                {"key": "colour",        "label": "Colour",           "data_type": "text",   "unit": "",    "is_required": False, "is_filterable": True,  "sort_order": 7},
                {"key": "warranty",      "label": "Warranty",         "data_type": "text",   "unit": "months","is_required": False,"is_filterable": False,"sort_order": 8},
            ]),
            ("Pharmacy", "pharmacy", "pharmacy", [
                {"key": "generic_name",  "label": "Generic Name",     "data_type": "text",   "unit": "",    "is_required": True,  "is_filterable": True,  "sort_order": 1},
                {"key": "dosage_form",   "label": "Dosage Form",      "data_type": "text",   "unit": "",    "is_required": True,  "is_filterable": True,  "sort_order": 2},
                {"key": "strength",      "label": "Strength",         "data_type": "text",   "unit": "mg/ml","is_required": True, "is_filterable": True,  "sort_order": 3},
                {"key": "pack_size",     "label": "Pack Size",        "data_type": "text",   "unit": "",    "is_required": True,  "is_filterable": False, "sort_order": 4},
                {"key": "nafdac_no",     "label": "NAFDAC No.",       "data_type": "text",   "unit": "",    "is_required": False, "is_filterable": False, "sort_order": 5},
                {"key": "requires_rxn",  "label": "Prescription Required","data_type":"boolean","unit":"","is_required": True,  "is_filterable": True,  "sort_order": 6},
                {"key": "controlled",    "label": "Controlled Substance","data_type":"boolean","unit":"",  "is_required": False, "is_filterable": False, "sort_order": 7},
                {"key": "manufacturer",  "label": "Manufacturer",     "data_type": "text",   "unit": "",    "is_required": False, "is_filterable": True,  "sort_order": 8},
            ]),
            ("Beauty & Cosmetics", "beauty", "beauty", [
                {"key": "skin_type",     "label": "Skin Type",        "data_type": "text",   "unit": "",    "is_required": False, "is_filterable": True,  "sort_order": 1},
                {"key": "ingredients",   "label": "Key Ingredients",  "data_type": "text",   "unit": "",    "is_required": False, "is_filterable": False, "sort_order": 2},
                {"key": "volume",        "label": "Volume / Weight",  "data_type": "text",   "unit": "ml/g","is_required": True,  "is_filterable": True,  "sort_order": 3},
                {"key": "shade",         "label": "Shade / Variant",  "data_type": "text",   "unit": "",    "is_required": False, "is_filterable": True,  "sort_order": 4},
                {"key": "spf",           "label": "SPF",              "data_type": "text",   "unit": "",    "is_required": False, "is_filterable": False, "sort_order": 5},
                {"key": "cruelty_free",  "label": "Cruelty-Free",     "data_type": "boolean","unit": "",    "is_required": False, "is_filterable": True,  "sort_order": 6},
                {"key": "usage",         "label": "Usage Instructions","data_type": "text",  "unit": "",    "is_required": False, "is_filterable": False, "sort_order": 7},
            ]),
            ("Supermarket / FMCG", "supermarket", "supermarket", [
                {"key": "weight_volume", "label": "Weight / Volume",  "data_type": "text",   "unit": "",    "is_required": True,  "is_filterable": False, "sort_order": 1},
                {"key": "uom",           "label": "Unit of Measure",  "data_type": "text",   "unit": "",    "is_required": True,  "is_filterable": True,  "sort_order": 2},
                {"key": "pack_size",     "label": "Pack Size",        "data_type": "text",   "unit": "",    "is_required": False, "is_filterable": True,  "sort_order": 3},
                {"key": "barcode",       "label": "Barcode / UPC",    "data_type": "text",   "unit": "",    "is_required": False, "is_filterable": False, "sort_order": 4},
                {"key": "shelf_life",    "label": "Shelf Life",       "data_type": "number", "unit": "days","is_required": False, "is_filterable": False, "sort_order": 5},
                {"key": "country_origin","label": "Country of Origin","data_type": "text",   "unit": "",    "is_required": False, "is_filterable": False, "sort_order": 6},
            ]),
            ("Apparel & Fashion", "fashion", "fashion", [
                {"key": "gender",        "label": "Gender",           "data_type": "text",   "unit": "",    "is_required": True,  "is_filterable": True,  "sort_order": 1},
                {"key": "material",      "label": "Material",         "data_type": "text",   "unit": "",    "is_required": False, "is_filterable": True,  "sort_order": 2},
                {"key": "size_range",    "label": "Size Range",       "data_type": "text",   "unit": "",    "is_required": False, "is_filterable": True,  "sort_order": 3},
                {"key": "colour",        "label": "Colour",           "data_type": "text",   "unit": "",    "is_required": False, "is_filterable": True,  "sort_order": 4},
                {"key": "care",          "label": "Care Instructions","data_type": "text",   "unit": "",    "is_required": False, "is_filterable": False, "sort_order": 5},
                {"key": "style",         "label": "Style",            "data_type": "text",   "unit": "",    "is_required": False, "is_filterable": True,  "sort_order": 6},
            ]),
            ("Furniture", "furniture", "furniture", [
                {"key": "material",      "label": "Material",         "data_type": "text",   "unit": "",    "is_required": True,  "is_filterable": True,  "sort_order": 1},
                {"key": "dimensions",    "label": "Dimensions (L×W×H)","data_type": "text",  "unit": "cm",  "is_required": False, "is_filterable": False, "sort_order": 2},
                {"key": "finish",        "label": "Finish / Colour",  "data_type": "text",   "unit": "",    "is_required": False, "is_filterable": True,  "sort_order": 3},
                {"key": "weight_cap",    "label": "Weight Capacity",  "data_type": "number", "unit": "kg",  "is_required": False, "is_filterable": False, "sort_order": 4},
                {"key": "assembly",      "label": "Assembly Required","data_type": "boolean","unit": "",    "is_required": False, "is_filterable": False, "sort_order": 5},
                {"key": "room_type",     "label": "Room Type",        "data_type": "text",   "unit": "",    "is_required": False, "is_filterable": True,  "sort_order": 6},
            ]),
            ("Office Equipment", "office", "office", [
                {"key": "equipment_type","label": "Equipment Type",   "data_type": "text",   "unit": "",    "is_required": True,  "is_filterable": True,  "sort_order": 1},
                {"key": "connectivity",  "label": "Connectivity",     "data_type": "text",   "unit": "",    "is_required": False, "is_filterable": True,  "sort_order": 2},
                {"key": "power_watts",   "label": "Power Consumption","data_type": "number", "unit": "W",   "is_required": False, "is_filterable": False, "sort_order": 3},
                {"key": "warranty",      "label": "Warranty",         "data_type": "number", "unit": "months","is_required": False,"is_filterable": False,"sort_order": 4},
                {"key": "colour",        "label": "Colour",           "data_type": "text",   "unit": "",    "is_required": False, "is_filterable": False, "sort_order": 5},
            ]),
        ]

        for (tpl_name, tpl_slug, dept_slug, attrs) in _templates:
            cur.execute(
                "SELECT id FROM catalogue_departments WHERE slug=%s", (dept_slug,)
            )
            dept_row = cur.fetchone()
            dept_id  = dept_row[0] if dept_row else None
            cur.execute("""
                INSERT INTO catalogue_industry_templates
                    (name, slug, department_id, attributes, is_builtin)
                VALUES (%s, %s, %s, %s, TRUE)
                ON CONFLICT (slug) DO NOTHING
            """, (tpl_name, tpl_slug, dept_id, _json.dumps(attrs)))

        conn.commit()

        # ── ambassador_products: per-product membership/approval ──────────
        # Extends the ambassador program from Portal-only to Portal + School +
        # Estate. One ambassador identity/login/ref_code (unchanged), but each
        # product is approved and tiered independently via this table.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ambassador_products (
                id                 SERIAL PRIMARY KEY,
                ambassador_id      INT NOT NULL REFERENCES ambassadors(id) ON DELETE CASCADE,
                product            VARCHAR(20) NOT NULL,
                status             VARCHAR(20) NOT NULL DEFAULT 'pending',
                partnership_start  DATE,
                approved_at        TIMESTAMPTZ,
                approved_by        VARCHAR(100),
                rejected_at        TIMESTAMPTZ,
                rejected_reason    TEXT,
                terminated_at      TIMESTAMPTZ,
                terminated_reason  TEXT,
                created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE (ambassador_id, product)
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_amb_products_ambassador
                ON ambassador_products(ambassador_id)
        """)

        # One-time backfill (2026-07-06): every ambassador that existed BEFORE
        # the multi-product redesign gets their legacy Portal status carried
        # over as a 'portal' row. This must never fire for ambassadors created
        # after the cutoff below — this function runs on every app startup,
        # and product enrollment now comes solely from a recruiting sales
        # manager (or an explicit admin assignment), never an automatic
        # Portal grant. Without this cutoff, restarting the app would
        # silently re-enroll every ambassador who happens to have zero
        # ambassador_products rows (including brand-new organic signups
        # awaiting admin assignment) into Portal on the next restart — a real
        # bug caught during the 2026-07-07 sales-manager-scoping redesign.
        cur.execute("""
            INSERT INTO ambassador_products
                (ambassador_id, product, status, partnership_start, approved_at, approved_by)
            SELECT id, 'portal', status, partnership_start, approved_at, approved_by
            FROM ambassadors
            WHERE created_at < '2026-07-07'::timestamptz
            ON CONFLICT (ambassador_id, product) DO NOTHING
        """)

        # ── ref_code capture on School + Estate ────────────────────────────
        # Referral tracking parity with portal `tenants.ref_code` — School and
        # Estate registration previously had no way to record who referred them.
        if not _column_exists(cur, "school_profiles", "ref_code"):
            cur.execute("ALTER TABLE school_profiles ADD COLUMN ref_code VARCHAR(30)")
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_school_profiles_ref_code
                    ON school_profiles(ref_code) WHERE ref_code IS NOT NULL
            """)
        if not _column_exists(cur, "re_tenants", "ref_code"):
            cur.execute("ALTER TABLE re_tenants ADD COLUMN ref_code VARCHAR(30)")
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_re_tenants_ref_code
                    ON re_tenants(ref_code) WHERE ref_code IS NOT NULL
            """)

        # ── ambassador_commissions / ambassador_leads: product-aware ──────
        # Both tables could only ever link to a merchant `tenants` row. Add
        # sibling nullable FKs so a School or Estate referral can be recorded
        # too, disambiguated by the new `product` column.
        for _tbl in ("ambassador_commissions", "ambassador_leads"):
            if not _column_exists(cur, _tbl, "product"):
                cur.execute(
                    f"ALTER TABLE {_tbl} ADD COLUMN product VARCHAR(20) NOT NULL DEFAULT 'portal'"
                )
            if not _column_exists(cur, _tbl, "school_id"):
                cur.execute(
                    f"ALTER TABLE {_tbl} ADD COLUMN school_id INT REFERENCES school_profiles(id) ON DELETE SET NULL"
                )
            if not _column_exists(cur, _tbl, "estate_tenant_id"):
                cur.execute(
                    f"ALTER TABLE {_tbl} ADD COLUMN estate_tenant_id INT REFERENCES re_tenants(id) ON DELETE SET NULL"
                )
            cur.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{_tbl}_school ON {_tbl}(school_id)"
            )
            cur.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{_tbl}_estate ON {_tbl}(estate_tenant_id)"
            )
            _check_name = f"{_tbl}_one_product_link"
            if not _constraint_exists(cur, _check_name):
                cur.execute(f"""
                    ALTER TABLE {_tbl} ADD CONSTRAINT {_check_name} CHECK (
                        (CASE WHEN tenant_id IS NOT NULL THEN 1 ELSE 0 END +
                         CASE WHEN school_id IS NOT NULL THEN 1 ELSE 0 END +
                         CASE WHEN estate_tenant_id IS NOT NULL THEN 1 ELSE 0 END) <= 1
                    )
                """)

            # Fix-up for DBs where the school_id/estate_tenant_id FKs were already
            # created without ON DELETE SET NULL (bug found 2026-07-06: deleting a
            # school/estate tenant with any commission/lead history raised a FK
            # violation — e.g. blocked Estate's self-serve "delete my account").
            for _fk_col, _fk_table in (("school_id", "school_profiles"), ("estate_tenant_id", "re_tenants")):
                cur.execute("""
                    SELECT confdeltype FROM pg_constraint
                    WHERE conrelid = %s::regclass AND conname = %s
                """, (_tbl, f"{_tbl}_{_fk_col}_fkey"))
                _row = cur.fetchone()
                if _row and _row[0] != 'n':  # 'n' = ON DELETE SET NULL
                    cur.execute(f"ALTER TABLE {_tbl} DROP CONSTRAINT {_tbl}_{_fk_col}_fkey")
                    cur.execute(f"""
                        ALTER TABLE {_tbl} ADD CONSTRAINT {_tbl}_{_fk_col}_fkey
                            FOREIGN KEY ({_fk_col}) REFERENCES {_fk_table}(id) ON DELETE SET NULL
                    """)

        # ── ambassador_documents: admin-shared files (PDF/Word/Excel/PPT) ──
        # Admin uploads a document from /admin and tags it with which
        # product(s) (portal/school/estate) it applies to. Ambassadors see
        # it on their own /ambassador/documents page, gated by which
        # products they are 'active' on in ambassador_products.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ambassador_documents (
                id                 SERIAL PRIMARY KEY,
                title              VARCHAR(255) NOT NULL,
                description        TEXT,
                original_filename  VARCHAR(255) NOT NULL,
                stored_filename    VARCHAR(255) NOT NULL,
                file_ext           VARCHAR(10) NOT NULL,
                file_size_bytes    BIGINT,
                products           TEXT[] NOT NULL,
                uploaded_by        VARCHAR(255),
                created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_ambassador_documents_products
                ON ambassador_documents USING GIN(products)
        """)

        # Admin Social Media Posts + PhiXtra's Buffer removed 13 Nov 2026 (user): their two
        # admin-only tables go. Businesses' social tables are untouched.
        cur.execute("DROP TABLE IF EXISTS social_media_posts")
        cur.execute("DROP TABLE IF EXISTS buffer_channel_map")

        # ── Buffer connections (2026-09-25): every business connects its OWN
        # Buffer account on Integration › Buffer, and PhiXtra admin has one
        # of its own. owner_key is 'tenant:<id>' or 'admin'. The key is
        # Fernet-encrypted (same helper as payment gateways); only its last
        # 4 characters are ever shown back.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS buffer_accounts (
                owner_key         VARCHAR(40) PRIMARY KEY,
                tenant_id         INTEGER,
                api_key_enc       TEXT NOT NULL,
                key_last4         VARCHAR(8),
                organization_id   VARCHAR(64),
                organization_name VARCHAR(255),
                status            VARCHAR(20) NOT NULL DEFAULT 'ok',
                last_error        TEXT,
                last_checked_at   TIMESTAMPTZ,
                alert_sent_at     TIMESTAMPTZ,
                connected_by      VARCHAR(255),
                connected_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        # One row per social account inside that Buffer; `enabled` is the
        # "Use in PhiXtra" switch on the connect/manage page.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS buffer_channels (
                owner_key       VARCHAR(40) NOT NULL REFERENCES buffer_accounts(owner_key) ON DELETE CASCADE,
                channel_id      VARCHAR(64) NOT NULL,
                service         VARCHAR(40),
                name            VARCHAR(255),
                display_name    VARCHAR(255),
                avatar          TEXT,
                is_disconnected BOOLEAN NOT NULL DEFAULT FALSE,
                enabled         BOOLEAN NOT NULL DEFAULT TRUE,
                updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (owner_key, channel_id)
            )
        """)
        # When the channel list was last re-read from Buffer — pages that show
        # the accounts re-read it once it's over 10 minutes old, so an account
        # added in Buffer later turns up without "Check connection now".
        cur.execute("ALTER TABLE buffer_accounts ADD COLUMN IF NOT EXISTS channels_checked_at TIMESTAMPTZ")
        # A business's own Social Media (the admin's live in social_media_posts).
        # channel_ids = the Buffer channels picked; buffer_post_ids maps each
        # channel id to the post Buffer created for it.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS tenant_social_posts (
                id                SERIAL PRIMARY KEY,
                tenant_id         INTEGER NOT NULL,
                caption           TEXT NOT NULL,
                image_filename    VARCHAR(255),
                original_filename VARCHAR(255),
                public_token      VARCHAR(64) UNIQUE,
                channel_ids       TEXT[] NOT NULL DEFAULT '{}',
                status            VARCHAR(20) NOT NULL DEFAULT 'draft',
                scheduled_for     TIMESTAMPTZ,
                buffer_post_ids   JSONB,
                channel_results   JSONB,
                buffer_error      TEXT,
                created_by        VARCHAR(255),
                created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                sent_at           TIMESTAMPTZ
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_tenant_social_posts_tenant ON tenant_social_posts (tenant_id, created_at DESC)")
        # A second, wide (1200x628) picture for Facebook / LinkedIn / X when
        # the post was made with the AI Post Designer; the main image is square.
        if not _column_exists(cur, "tenant_social_posts", "wide_image_filename"):
            cur.execute("ALTER TABLE tenant_social_posts ADD COLUMN wide_image_filename VARCHAR(255)")
        # Per-network captions from the AI Post Designer ({service: text});
        # NULL means every network uses `caption`.
        if not _column_exists(cur, "tenant_social_posts", "captions"):
            cur.execute("ALTER TABLE tenant_social_posts ADD COLUMN captions JSONB")

        # ── Upload Design (2026-09-25): posts made from the business's own
        # images / videos. media = {service: [{"kind": "image"|"video", "file": name}]}
        if not _column_exists(cur, "tenant_social_posts", "media"):
            cur.execute("ALTER TABLE tenant_social_posts ADD COLUMN media JSONB")

        # ── Social Media approval + calendar (2026-09-26) — see social_workflow.py.
        for col, typ in (("approval", "VARCHAR(12)"), ("approval_note", "TEXT"),
                         ("requested_action", "VARCHAR(10)"), ("submitted_by", "VARCHAR(255)"),
                         ("submitted_by_key", "VARCHAR(40)"), ("submitted_at", "TIMESTAMPTZ"),
                         ("decided_by", "VARCHAR(255)"), ("decided_at", "TIMESTAMPTZ")):
            cur.execute(f"ALTER TABLE tenant_social_posts ADD COLUMN IF NOT EXISTS {col} {typ}")
        # Person responsible + due date (2026-09-26). owner_key is 'owner:<customer id>'
        # or 'team:<team member id>'; owner_label keeps the name shown even if they leave.
        for col, typ in (("owner_key", "VARCHAR(40)"), ("owner_label", "VARCHAR(255)"), ("due_date", "DATE")):
            cur.execute(f"ALTER TABLE tenant_social_posts ADD COLUMN IF NOT EXISTS {col} {typ}")
        cur.execute("""CREATE INDEX IF NOT EXISTS idx_tenant_social_posts_waiting
                       ON tenant_social_posts (tenant_id) WHERE status='draft' AND approval='waiting'""")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS social_settings (
                tenant_id         INTEGER PRIMARY KEY,
                approval_required BOOLEAN NOT NULL DEFAULT FALSE,
                updated_by        VARCHAR(255),
                updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS social_post_events (
                id         SERIAL PRIMARY KEY,
                tenant_id  INTEGER NOT NULL,
                post_id    INTEGER NOT NULL,
                action     VARCHAR(30) NOT NULL,
                actor      VARCHAR(255),
                note       TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_social_post_events_post ON social_post_events (tenant_id, post_id)")
        # ── Social Media analytics (2026-09-26) — see social_analytics.py.
        # One row per post per account, holding the numbers Buffer last gave.
        # metrics = {type: value} as Buffer names them (reach, impressions, …);
        # a type missing means that network doesn't give it, not zero.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS social_post_metrics (
                tenant_id          INTEGER NOT NULL,
                buffer_post_id     VARCHAR(64) NOT NULL,
                post_id            INTEGER NOT NULL,
                channel_id         VARCHAR(64) NOT NULL,
                service            VARCHAR(40),
                metrics            JSONB NOT NULL DEFAULT '{}',
                metrics_updated_at TIMESTAMPTZ,
                fetched_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (tenant_id, buffer_post_id)
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_social_post_metrics_post ON social_post_metrics (tenant_id, post_id)")
        cur.execute("ALTER TABLE social_settings ADD COLUMN IF NOT EXISTS metrics_checked_at TIMESTAMPTZ")
        # ── "Plan my month with AI" (2026-09-26) — see social_ai_planner.py.
        # items = [{i, date, topic, theme, captions, cta, brief, post_id}];
        # post_id is set once that suggestion is added as a draft.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS social_ai_plans (
                id         SERIAL PRIMARY KEY,
                tenant_id  INTEGER NOT NULL,
                month      DATE NOT NULL,
                settings   JSONB NOT NULL DEFAULT '{}',
                items      JSONB NOT NULL DEFAULT '[]',
                source     VARCHAR(12) NOT NULL,
                created_by VARCHAR(255),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_social_ai_plans_tenant ON social_ai_plans (tenant_id, created_at DESC)")
        for col, typ in (("plan_topic", "VARCHAR(160)"), ("plan_brief", "TEXT"), ("ai_plan_id", "INTEGER")):
            cur.execute(f"ALTER TABLE tenant_social_posts ADD COLUMN IF NOT EXISTS {col} {typ}")
        # A design being uploaded and checked, before it becomes a post.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS upload_drafts (
                id          SERIAL PRIMARY KEY,
                tenant_id   INTEGER NOT NULL,
                channels    JSONB NOT NULL DEFAULT '[]',
                items       JSONB NOT NULL DEFAULT '[]',
                fixes       JSONB NOT NULL DEFAULT '{}',
                post_id     INTEGER,
                created_by  VARCHAR(255),
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_upload_drafts_tenant ON upload_drafts (tenant_id, created_at DESC)")

        # ── AI Post Designer (2026-09-25) ──────────────────────────────────
        # Plans: a separate monthly AI design allowance that never touches the
        # AI-message (chat) allowance, and whether a business may connect its
        # own AI key. Example figures are set once when the column is first
        # added; admin changes them in the Plan editor.
        if not _column_exists(cur, "plans", "ai_designs_limit"):
            cur.execute("ALTER TABLE plans ADD COLUMN ai_designs_limit INTEGER NOT NULL DEFAULT 0")
            cur.execute("""
                UPDATE plans SET ai_designs_limit = CASE
                    WHEN slug IN ('free', 'custom') THEN 5
                    WHEN slug IN ('starter', 'startup_dual') THEN 30
                    WHEN slug IN ('growth', 'business_dual') THEN 100
                    WHEN slug IN ('pro', 'enterprise_dual') THEN 300
                    ELSE 0 END""")
        if not _column_exists(cur, "plans", "allow_own_ai_key"):
            cur.execute("ALTER TABLE plans ADD COLUMN allow_own_ai_key BOOLEAN NOT NULL DEFAULT TRUE")
        # Plan card (2026-10-02): the support line and the "Recommended" badge
        # come from the Plan editor, not the pricing page. Filled once with
        # the wording each card showed before, so nothing changes on day one.
        if not _column_exists(cur, "plans", "support_line"):
            cur.execute("ALTER TABLE plans ADD COLUMN support_line VARCHAR(120)")
            cur.execute("""
                UPDATE plans SET support_line = CASE
                    WHEN slug IN ('starter', 'startup_dual') THEN 'Email support'
                    WHEN slug IN ('growth', 'business_dual') THEN 'Priority email support'
                    WHEN slug IN ('pro', 'enterprise_dual') THEN 'Priority support + onboarding call'
                    ELSE 'Help Center support' END""")
        if not _column_exists(cur, "plans", "is_recommended"):
            cur.execute("ALTER TABLE plans ADD COLUMN is_recommended BOOLEAN NOT NULL DEFAULT FALSE")
            cur.execute("UPDATE plans SET is_recommended = TRUE WHERE slug IN ('pro', 'enterprise_dual')")
        # Top-ups can have a naira price too (paid via Flutterwave), next to
        # the £ card price (Stripe). NULL = sold in £ only. 2026-09-25.
        if not _column_exists(cur, "credit_packages", "price_ngn"):
            cur.execute("ALTER TABLE credit_packages ADD COLUMN price_ngn INTEGER")
        if not _column_exists(cur, "invoices", "fw_tx_ref"):
            cur.execute("ALTER TABLE invoices ADD COLUMN fw_tx_ref VARCHAR(120)")
        if not _column_exists(cur, "invoices", "payment_provider"):
            cur.execute("ALTER TABLE invoices ADD COLUMN payment_provider VARCHAR(20)")
        # Credit Top-ups may now sell "AI designs" packs too.
        cur.execute("""SELECT pg_get_constraintdef(oid) FROM pg_constraint
                       WHERE conname='credit_packages_package_type_check'""")
        _ck = cur.fetchone()
        if _ck and "design_topup" not in _ck[0]:
            cur.execute("ALTER TABLE credit_packages DROP CONSTRAINT credit_packages_package_type_check")
            cur.execute("""ALTER TABLE credit_packages ADD CONSTRAINT credit_packages_package_type_check
                           CHECK (package_type IN ('topup', 'subscription', 'design_topup'))""")
        # Bought "AI designs" top-up packs land here (never in token_balance).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS tenant_design_balances (
                tenant_id      INTEGER PRIMARY KEY,
                design_credits INTEGER NOT NULL DEFAULT 0,
                updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
        # Brand Kit per business ('tenant:<id>') and one for PhiXtra admin ('admin').
        cur.execute("""
            CREATE TABLE IF NOT EXISTS brand_kits (
                owner_key     VARCHAR(40) PRIMARY KEY,
                logo_filename VARCHAR(255),
                color_main    VARCHAR(9)  NOT NULL DEFAULT '#1F2A44',
                color_accent  VARCHAR(9)  NOT NULL DEFAULT '#F2B134',
                color_bg      VARCHAR(9)  NOT NULL DEFAULT '#F7F4EE',
                display_name  VARCHAR(120),
                contact_line  VARCHAR(160),
                style         VARCHAR(20) NOT NULL DEFAULT 'bold',
                voice         VARCHAR(40) NOT NULL DEFAULT 'warm',
                updated_by    VARCHAR(255),
                updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
        # A business's own AI key (Fernet-encrypted, last 4 shown), same model
        # as Buffer: when present, AI designs are unlimited and billed to them.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ai_keys (
                owner_key       VARCHAR(40) PRIMARY KEY,
                tenant_id       INTEGER,
                api_key_enc     TEXT NOT NULL,
                key_last4       VARCHAR(8),
                status          VARCHAR(20) NOT NULL DEFAULT 'ok',
                last_error      TEXT,
                last_checked_at TIMESTAMPTZ,
                connected_by    VARCHAR(255),
                connected_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
        # One design session = one post being designed (the 4 options, their
        # restyles, rewrites used, feedback). Variants live in JSONB.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ai_design_sessions (
                id             SERIAL PRIMARY KEY,
                owner_key      VARCHAR(40) NOT NULL,
                tenant_id      INTEGER,
                source         VARCHAR(20) NOT NULL,
                product        JSONB,
                idea           TEXT,
                offer          TEXT,
                channels       JSONB NOT NULL DEFAULT '[]',
                picture_mode   VARCHAR(20) NOT NULL DEFAULT 'product',
                subject_image  VARCHAR(255),
                ai_image       VARCHAR(255),
                variants       JSONB NOT NULL DEFAULT '[]',
                selected       INTEGER NOT NULL DEFAULT 0,
                rewrites_used  INTEGER NOT NULL DEFAULT 0,
                sets_made      INTEGER NOT NULL DEFAULT 0,
                feedback       JSONB,
                post_id        INTEGER,
                created_by     VARCHAR(255),
                created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ai_design_sessions_owner ON ai_design_sessions (owner_key, created_at DESC)")
        # Every AI action: what it used (allowance / top-up / own key / admin)
        # and whether it failed (failed = never counted).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ai_design_usage (
                id          SERIAL PRIMARY KEY,
                owner_key   VARCHAR(40) NOT NULL,
                tenant_id   INTEGER,
                session_id  INTEGER,
                action      VARCHAR(30) NOT NULL,
                source      VARCHAR(20) NOT NULL,
                counted     BOOLEAN NOT NULL DEFAULT FALSE,
                failed      BOOLEAN NOT NULL DEFAULT FALSE,
                note        TEXT,
                created_by  VARCHAR(255),
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_ai_design_usage_owner ON ai_design_usage (owner_key, created_at DESC)")
        # 👍 / 👎 per design — what "learns the business's taste".
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ai_design_taste (
                id         SERIAL PRIMARY KEY,
                owner_key  VARCHAR(40) NOT NULL,
                session_id INTEGER,
                variant    INTEGER,
                style      VARCHAR(20),
                layout     VARCHAR(20),
                vote       SMALLINT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE (session_id, variant)
            )""")

        # ── ambassador_broadcasts: admin WhatsApp broadcasts to ambassadors ──
        # Log of each admin-sent WhatsApp update (via one reusable Meta
        # template) — who it targeted, recipient ids, and delivery counts.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ambassador_broadcasts (
                id             SERIAL PRIMARY KEY,
                message_body   TEXT NOT NULL,
                target_product VARCHAR(20) NOT NULL,
                recipient_ids  JSONB NOT NULL,
                total_count    INT NOT NULL DEFAULT 0,
                sent_count     INT NOT NULL DEFAULT 0,
                failed_count   INT NOT NULL DEFAULT 0,
                skipped_count  INT NOT NULL DEFAULT 0,
                status         VARCHAR(20) NOT NULL DEFAULT 'sending',
                created_by     VARCHAR(255),
                created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                sent_at        TIMESTAMPTZ
            )
        """)
        if not _column_exists(cur, "ambassador_broadcasts", "failed_recipients"):
            cur.execute("""
                ALTER TABLE ambassador_broadcasts
                ADD COLUMN failed_recipients JSONB NOT NULL DEFAULT '[]'::jsonb
            """)

        # ── Visual Product Match: Pro-plan feature gate ─────────────────────
        # Mirrors feat_crm/feat_advanced_ai — a plan-level capability flag.
        # Only 'pro' gets TRUE; per-tenant opt-in still lives in
        # tenants.features JSON (visual_product_match key), same pattern as
        # product_recommendation/related_products.
        if not _column_exists(cur, "plans", "feat_visual_match"):
            cur.execute("""
                ALTER TABLE plans
                ADD COLUMN feat_visual_match BOOLEAN NOT NULL DEFAULT FALSE
            """)
            cur.execute("UPDATE plans SET feat_visual_match = TRUE WHERE slug = 'pro'")

        # ── Email Campaigns: Pro-plan-only feature gate ─────────────────────
        # Unlike feat_broadcasts (Starter+), this is Pro-only — native ZeptoMail
        # bulk email has a real per-message send cost, so it's reserved for the
        # top tier rather than opened up during a "product discovery" period.
        # Gating always applies regardless of WhatsApp connection status (see
        # _require_email_campaigns_plan in portal_routes.py) — unlike
        # _require_plan_feature, there is no web-only-tenant bypass here.
        if not _column_exists(cur, "plans", "feat_email_campaigns"):
            cur.execute("""
                ALTER TABLE plans
                ADD COLUMN feat_email_campaigns BOOLEAN NOT NULL DEFAULT FALSE
            """)
            cur.execute("UPDATE plans SET feat_email_campaigns = TRUE WHERE slug = 'pro'")

        # ── Visual Product Match: image embedding column on documents ──────
        # Additive, nullable — existing text `embedding` column and all
        # search.py queries are untouched. Populated by ai-backend/image_search.py
        # (sync-on-write) and a one-off backfill for existing rows.
        if not _column_exists(cur, "documents", "image_embedding"):
            cur.execute("ALTER TABLE documents ADD COLUMN image_embedding vector(512)")
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_documents_image_embedding ON documents
                    USING hnsw (image_embedding vector_cosine_ops)
                    WITH (m = 16, ef_construction = 64)
            """)

        # ── feature_releases: Ambassador "What's New" board ─────────────────
        # Lets admins publish new sellable capabilities (e.g. Visual Product
        # Match) as sales-enablement cards ambassadors/sales managers see in
        # their Hub. Publishing optionally fires a WhatsApp broadcast reusing
        # the existing ambassador_broadcasts send path (send_ambassador_wa_template).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS feature_releases (
                id                 SERIAL PRIMARY KEY,
                title              VARCHAR(200) NOT NULL,
                summary            TEXT NOT NULL,
                pitch_notes        TEXT,
                demo_instructions  TEXT,
                playbook_note      VARCHAR(255),
                product            VARCHAR(20) NOT NULL DEFAULT 'all',
                min_plan           VARCHAR(40) NOT NULL DEFAULT 'All plans',
                status             VARCHAR(20) NOT NULL DEFAULT 'draft',
                notify_whatsapp    BOOLEAN NOT NULL DEFAULT TRUE,
                broadcast_id       INT REFERENCES ambassador_broadcasts(id) ON DELETE SET NULL,
                created_by         VARCHAR(255),
                published_at       TIMESTAMPTZ,
                created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)

        # ── Ambassador password reset ─────────────────────────────────────────
        if _table_exists(cur, "ambassadors"):
            if not _column_exists(cur, "ambassadors", "reset_token"):
                cur.execute(
                    "ALTER TABLE ambassadors ADD COLUMN reset_token VARCHAR(64) UNIQUE"
                )
            if not _column_exists(cur, "ambassadors", "reset_expires_at"):
                cur.execute(
                    "ALTER TABLE ambassadors ADD COLUMN reset_expires_at TIMESTAMP"
                )

        # ── Ambassador inactivity policy (day 3 reminder / day 7 deactivate /
        # day 30 soft-delete) ─────────────────────────────────────────────────
        if _table_exists(cur, "ambassadors"):
            if not _column_exists(cur, "ambassadors", "last_login_at"):
                cur.execute(
                    "ALTER TABLE ambassadors ADD COLUMN last_login_at TIMESTAMPTZ"
                )
            if not _column_exists(cur, "ambassadors", "inactivity_reminder_sent_at"):
                cur.execute(
                    "ALTER TABLE ambassadors ADD COLUMN inactivity_reminder_sent_at TIMESTAMPTZ"
                )
            if not _column_exists(cur, "ambassadors", "suspended_at"):
                cur.execute(
                    "ALTER TABLE ambassadors ADD COLUMN suspended_at TIMESTAMPTZ"
                )
            if not _column_exists(cur, "ambassadors", "suspended_reason"):
                cur.execute(
                    "ALTER TABLE ambassadors ADD COLUMN suspended_reason VARCHAR(50)"
                )
            if not _column_exists(cur, "ambassadors", "deleted_at"):
                cur.execute(
                    "ALTER TABLE ambassadors ADD COLUMN deleted_at TIMESTAMPTZ"
                )

        # ── Sales Pipeline → Brevo sync UX: per-lead sync tracking ─────────
        # updated_at lets sync tell "changed since last push" apart from
        # "never changed" so the default sync can skip already-current leads.
        if _table_exists(cur, "merchant_pipeline_leads"):
            if not _column_exists(cur, "merchant_pipeline_leads", "updated_at"):
                cur.execute(
                    "ALTER TABLE merchant_pipeline_leads ADD COLUMN updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()"
                )
            if not _column_exists(cur, "merchant_pipeline_leads", "brevo_synced_at"):
                cur.execute(
                    "ALTER TABLE merchant_pipeline_leads ADD COLUMN brevo_synced_at TIMESTAMPTZ"
                )

        # ── Sales Pipeline → Brevo sync UX: background sync progress ───────
        # Large syncs (hundreds+ of leads) run in a background thread rather
        # than blocking the request, since one HTTP call per lead to Brevo
        # can take minutes — these columns let the poll endpoint report
        # progress from any gunicorn worker, not just the one running the sync.
        if _table_exists(cur, "brevo_tenants"):
            if not _column_exists(cur, "brevo_tenants", "sync_status"):
                cur.execute(
                    "ALTER TABLE brevo_tenants ADD COLUMN sync_status TEXT NOT NULL DEFAULT 'idle'"
                )
            if not _column_exists(cur, "brevo_tenants", "sync_total"):
                cur.execute(
                    "ALTER TABLE brevo_tenants ADD COLUMN sync_total INTEGER NOT NULL DEFAULT 0"
                )
            if not _column_exists(cur, "brevo_tenants", "sync_progress"):
                cur.execute(
                    "ALTER TABLE brevo_tenants ADD COLUMN sync_progress INTEGER NOT NULL DEFAULT 0"
                )
            if not _column_exists(cur, "brevo_tenants", "sync_started_at"):
                cur.execute(
                    "ALTER TABLE brevo_tenants ADD COLUMN sync_started_at TIMESTAMPTZ"
                )
            if not _column_exists(cur, "brevo_tenants", "sync_skipped"):
                cur.execute(
                    "ALTER TABLE brevo_tenants ADD COLUMN sync_skipped INTEGER NOT NULL DEFAULT 0"
                )
            if not _column_exists(cur, "brevo_tenants", "sync_synced_ids"):
                cur.execute(
                    "ALTER TABLE brevo_tenants ADD COLUMN sync_synced_ids TEXT"
                )
            if not _column_exists(cur, "brevo_tenants", "sync_failed_json"):
                cur.execute(
                    "ALTER TABLE brevo_tenants ADD COLUMN sync_failed_json TEXT"
                )
            if not _column_exists(cur, "brevo_tenants", "sync_error"):
                cur.execute(
                    "ALTER TABLE brevo_tenants ADD COLUMN sync_error TEXT"
                )

        # ── zoho_campaigns_tenants — per-tenant Zoho Campaigns OAuth + synced
        # list. Unlike Brevo (static API key), Zoho requires OAuth2: each
        # tenant authorizes their own Zoho account, and we store their
        # refresh token (encrypted) plus the accounts-server host Zoho
        # returned for their data center (US/EU/IN/etc — refresh calls must
        # go back to that same DC, never a hardcoded accounts.zoho.com).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS zoho_campaigns_tenants (
                id                SERIAL PRIMARY KEY,
                tenant_id         INTEGER NOT NULL UNIQUE REFERENCES tenants(id),
                refresh_token_enc TEXT NOT NULL,
                accounts_server   TEXT NOT NULL DEFAULT 'https://accounts.zoho.com',
                list_key          TEXT,
                list_name         TEXT,
                connected_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                last_synced_at    TIMESTAMPTZ,
                last_sync_count   INTEGER,
                sync_status       TEXT NOT NULL DEFAULT 'idle',
                sync_total        INTEGER NOT NULL DEFAULT 0,
                sync_progress     INTEGER NOT NULL DEFAULT 0,
                sync_started_at   TIMESTAMPTZ,
                sync_skipped      INTEGER NOT NULL DEFAULT 0,
                sync_synced_ids   TEXT,
                sync_failed_json  TEXT,
                sync_error        TEXT
            )
        """)

        if _table_exists(cur, "merchant_pipeline_leads"):
            if not _column_exists(cur, "merchant_pipeline_leads", "zoho_synced_at"):
                cur.execute(
                    "ALTER TABLE merchant_pipeline_leads ADD COLUMN zoho_synced_at TIMESTAMPTZ"
                )
            # website — a proper field of its own (rendered as a clickable link
            # in the pipeline table) rather than a URL buried in free-text notes.
            if not _column_exists(cur, "merchant_pipeline_leads", "website"):
                cur.execute(
                    "ALTER TABLE merchant_pipeline_leads ADD COLUMN website TEXT"
                )

        # ── wa_contacts: personalization phrase for outbound sales campaigns ──
        if _table_exists(cur, "wa_contacts"):
            if not _column_exists(cur, "wa_contacts", "personalization_note"):
                cur.execute(
                    "ALTER TABLE wa_contacts ADD COLUMN personalization_note TEXT"
                )
            # STOP opt-out: set by the WhatsApp gateway when a customer replies
            # STOP/UNSUBSCRIBE/etc; checked by the portal's campaign sender so
            # opted-out contacts are never sent a marketing template again.
            if not _column_exists(cur, "wa_contacts", "opted_out"):
                cur.execute(
                    "ALTER TABLE wa_contacts ADD COLUMN opted_out BOOLEAN NOT NULL DEFAULT FALSE"
                )
            if not _column_exists(cur, "wa_contacts", "opted_out_at"):
                cur.execute(
                    "ALTER TABLE wa_contacts ADD COLUMN opted_out_at TIMESTAMPTZ"
                )

        # ── wa_history_imports — tracks each chat-history upload batch, so an
        # import can be listed and undone as a unit (delete by batch id) ──────
        cur.execute("""
            CREATE TABLE IF NOT EXISTS wa_history_imports (
                id              SERIAL PRIMARY KEY,
                tenant_id       INTEGER NOT NULL REFERENCES tenants(id),
                wa_tenant_id    INTEGER REFERENCES wa_tenants(id),
                customer_phone  VARCHAR(32) NOT NULL,
                customer_label  TEXT,
                source_filename TEXT,
                message_count   INTEGER NOT NULL DEFAULT 0,
                skipped_media   INTEGER NOT NULL DEFAULT 0,
                skipped_system  INTEGER NOT NULL DEFAULT 0,
                imported_by     TEXT,
                created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)

        # ── wa_message_log: flag imported rows so they never get counted in
        # live dashboard stats (today/month/active-conversation aggregates),
        # and can be traced back to / deleted with their import batch ────────
        if not _column_exists(cur, "wa_message_log", "is_historical"):
            cur.execute(
                "ALTER TABLE wa_message_log ADD COLUMN is_historical BOOLEAN NOT NULL DEFAULT FALSE"
            )
        if not _column_exists(cur, "wa_message_log", "import_batch_id"):
            cur.execute(
                "ALTER TABLE wa_message_log ADD COLUMN import_batch_id INTEGER "
                "REFERENCES wa_history_imports(id) ON DELETE CASCADE"
            )
        # media_url: populated only by history-import media extraction (a
        # "With Media" .zip export) — live Meta webhook messages never set
        # this, since Meta's inbound media is a short-lived ID, not a
        # permanent URL; content there stays caption-only as before.
        if not _column_exists(cur, "wa_message_log", "media_url"):
            cur.execute("ALTER TABLE wa_message_log ADD COLUMN media_url TEXT")

        if not _column_exists(cur, "wa_history_imports", "media_extracted"):
            cur.execute(
                "ALTER TABLE wa_history_imports ADD COLUMN media_extracted INTEGER NOT NULL DEFAULT 0"
            )

        # ── wa_campaigns: which connected number a campaign sends from ──────
        # Nullable — existing campaigns predate this column. _send_campaign_now
        # falls back to the tenant's oldest active connection (deterministic,
        # matching the old accidental behavior) when it's NULL.
        if not _column_exists(cur, "wa_campaigns", "wa_tenant_id"):
            cur.execute(
                "ALTER TABLE wa_campaigns ADD COLUMN wa_tenant_id INTEGER REFERENCES wa_tenants(id)"
            )

        # ── customers.hear_about_us: "How did you hear about us?" — captured at
        # registration for marketing-channel attribution. Nullable since existing
        # customers registered before this field existed; new signups are required
        # to answer it (enforced in the /register route, not the DB).
        if not _column_exists(cur, "customers", "hear_about_us"):
            cur.execute("ALTER TABLE customers ADD COLUMN hear_about_us VARCHAR(30)")

        # ── customers.signup_link_source (12 Nov 2026): where the sign-up link
        # came from — utm_source/medium/campaign on the link the visitor clicked
        # (e.g. "chatgpt.com"), else the referring site. Shown in Admin beside
        # "How did you hear about us". Nullable: older sign-ups have none.
        if not _column_exists(cur, "customers", "signup_link_source"):
            cur.execute("ALTER TABLE customers ADD COLUMN signup_link_source VARCHAR(200)")

        # ── team_members: Shared Team Inbox — staff logins scoped to a tenant ──
        # Single flat 'agent' role for v1 (Inbox-only, enforced by a
        # before_request allowlist in portal_routes.py). The owner's login
        # stays the `customers` row; team members are additional logins that
        # share the same tenant_id.
        if not _table_exists(cur, "team_members"):
            cur.execute("""
                CREATE TABLE team_members (
                    id                SERIAL PRIMARY KEY,
                    tenant_id         INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                    name              VARCHAR(200) NOT NULL,
                    email             VARCHAR(255) NOT NULL UNIQUE,
                    password_hash     VARCHAR(255),
                    role              VARCHAR(30) NOT NULL DEFAULT 'agent',
                    is_active         BOOLEAN NOT NULL DEFAULT TRUE,
                    invite_token      VARCHAR(64),
                    invite_expires_at TIMESTAMPTZ,
                    invited_by        INTEGER REFERENCES customers(id),
                    last_login_at     TIMESTAMPTZ,
                    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)

        # ── team_member_agents: which AI Agent(s) a team member may see ────────
        # A team member with ZERO rows here sees NOTHING in the Inbox — this
        # is a deny-by-default access-control table, not a soft label like
        # wa_conversation_assignments above. Real FK on purpose (unlike the
        # assignment table) since this genuinely gates data access.
        if not _table_exists(cur, "team_member_agents"):
            cur.execute("""
                CREATE TABLE team_member_agents (
                    team_member_id INTEGER NOT NULL REFERENCES team_members(id) ON DELETE CASCADE,
                    tenant_agent_id INTEGER NOT NULL REFERENCES tenant_agents(id) ON DELETE CASCADE,
                    PRIMARY KEY (team_member_id, tenant_agent_id)
                )
            """)

        # ── team_member_numbers: which WhatsApp number(s) a team member may
        # answer (2026-10-01). Replaces team_member_agents as the access rule —
        # staff are given numbers, not AI Agents. Keyed by Meta's
        # phone_number_id (not wa_tenants.id) so a number that's disconnected
        # and reconnected keeps its staff. Same deny-by-default rule: zero
        # rows = no WhatsApp chats. team_member_agents is kept, unused, as a
        # rollback record. One-off carry-over: everyone gets every number
        # their agent(s) were linked to, so nobody loses access.
        if not _table_exists(cur, "team_member_numbers"):
            cur.execute("""
                CREATE TABLE team_member_numbers (
                    team_member_id  INTEGER NOT NULL REFERENCES team_members(id) ON DELETE CASCADE,
                    phone_number_id VARCHAR(64) NOT NULL,
                    PRIMARY KEY (team_member_id, phone_number_id)
                )
            """)
            cur.execute("""
                INSERT INTO team_member_numbers (team_member_id, phone_number_id)
                SELECT DISTINCT tma.team_member_id, wt.phone_number_id
                  FROM team_member_agents tma
                  JOIN team_members tm ON tm.id = tma.team_member_id
                  JOIN wa_tenants wt ON wt.agent_id = tma.tenant_agent_id
                                    AND wt.tenant_id = tm.tenant_id
                 WHERE wt.phone_number_id IS NOT NULL
                ON CONFLICT DO NOTHING
            """)

        # ── wa_conversation_assignments: "who's handling this chat" ────────────
        # assigned_to_key/label are denormalized strings ("owner:<id>" /
        # "team:<id>") rather than a polymorphic FK, since the owner and team
        # members live in two different tables and this is a soft
        # coordination record, not an access-control one.
        if not _table_exists(cur, "wa_conversation_assignments"):
            cur.execute("""
                CREATE TABLE wa_conversation_assignments (
                    id               SERIAL PRIMARY KEY,
                    tenant_id        INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                    customer_phone   VARCHAR(40) NOT NULL,
                    assigned_to_key  VARCHAR(60) NOT NULL,
                    assigned_to_label VARCHAR(200) NOT NULL,
                    assigned_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    UNIQUE (tenant_id, customer_phone)
                )
            """)

        # ── plans.staff_limit: extra team seats beyond the owner ───────────────
        # Defaults to 0 (COALESCE at read time) — a tenant on a plan with no
        # staff_limit set does not silently get a free team seat.
        if not _column_exists(cur, "plans", "staff_limit"):
            cur.execute("ALTER TABLE plans ADD COLUMN staff_limit INTEGER")
            cur.execute("UPDATE plans SET staff_limit = 0  WHERE slug = 'free'")
            cur.execute("UPDATE plans SET staff_limit = 1  WHERE slug = 'starter'")
            cur.execute("UPDATE plans SET staff_limit = 3  WHERE slug = 'growth'")
            cur.execute("UPDATE plans SET staff_limit = 10 WHERE slug = 'pro'")

        # ── wa_message_log.sent_by_label: which human sent a manual reply ──────
        # Set only on outbound 'agent_reply' rows sent via the Inbox, so the
        # chat bubble can show the actual staff member's name instead of a
        # generic "You" once more than one human can reply on an account.
        if not _column_exists(cur, "wa_message_log", "sent_by_label"):
            cur.execute("ALTER TABLE wa_message_log ADD COLUMN sent_by_label VARCHAR(200)")

        # ── sms_campaigns: Sales Pipeline bulk SMS (support@phixtra.com only) ──
        # Sends via the single shared BulkSMSNigeria account (see bulksmsng_api.py;
        # was eBulkSMS until the 2026-08-06 switch).
        # Recipients are resolved once at send time (Sales Pipeline selection
        # and/or an uploaded CSV/Excel list, merged and de-duplicated) and
        # stored as a newline-joined snapshot, same shape as email_campaigns.
        if not _table_exists(cur, "sms_campaigns"):
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sms_campaigns (
                    id           BIGSERIAL PRIMARY KEY,
                    tenant_id    INTEGER      NOT NULL,
                    message      TEXT         NOT NULL,
                    recipients   TEXT,
                    total_count  INTEGER      NOT NULL DEFAULT 0,
                    sent_count   INTEGER      NOT NULL DEFAULT 0,
                    failed_count INTEGER      NOT NULL DEFAULT 0,
                    status       VARCHAR(20)  NOT NULL DEFAULT 'sending',
                    error        TEXT,
                    created_by   VARCHAR(200),
                    created_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                    completed_at TIMESTAMPTZ
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_sms_campaigns_tenant
                    ON sms_campaigns(tenant_id)
            """)
        if not _column_exists(cur, "sms_campaigns", "sender"):
            cur.execute("ALTER TABLE sms_campaigns ADD COLUMN sender VARCHAR(20)")

        # ── sms_pipeline_segments / sms_pipeline_segment_leads: reusable named
        # groups of Sales Pipeline contacts for the SMS Campaign tool, mirroring
        # wa_pipeline_segments/wa_pipeline_segment_leads exactly (same shape).
        # SMS Campaign is support@phixtra.com-only, but these tables carry a
        # tenant_id like the others in case that ever changes.
        if not _table_exists(cur, "sms_pipeline_segments"):
            cur.execute("""
                CREATE TABLE sms_pipeline_segments (
                    id         SERIAL PRIMARY KEY,
                    tenant_id  INTEGER      NOT NULL,
                    name       VARCHAR(120) NOT NULL,
                    created_at TIMESTAMPTZ  NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_sms_pipeline_segments_tenant
                    ON sms_pipeline_segments(tenant_id)
            """)
        if not _table_exists(cur, "sms_pipeline_segment_leads"):
            cur.execute("""
                CREATE TABLE sms_pipeline_segment_leads (
                    segment_id INTEGER NOT NULL REFERENCES sms_pipeline_segments(id) ON DELETE CASCADE,
                    lead_id    INTEGER NOT NULL REFERENCES merchant_pipeline_leads(id) ON DELETE CASCADE,
                    added_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (segment_id, lead_id)
                )
            """)

        # ── wa_pipeline_segments / wa_pipeline_segment_leads: reusable named
        # groups of Sales Pipeline contacts for WhatsApp Campaign, mirroring
        # email_segments/email_segment_leads exactly (same shape, phone instead
        # of email). Deliberately separate from the older wa_segments/
        # wa_segment_members pair, which groups wa_contacts (WhatsApp Contacts
        # page) — a different, unrelated contact table not tied to the CRM.
        if not _table_exists(cur, "wa_pipeline_segments"):
            cur.execute("""
                CREATE TABLE wa_pipeline_segments (
                    id         SERIAL PRIMARY KEY,
                    tenant_id  INTEGER      NOT NULL,
                    name       VARCHAR(120) NOT NULL,
                    created_at TIMESTAMPTZ  NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_wa_pipeline_segments_tenant
                    ON wa_pipeline_segments(tenant_id)
            """)
        if not _table_exists(cur, "wa_pipeline_segment_leads"):
            cur.execute("""
                CREATE TABLE wa_pipeline_segment_leads (
                    segment_id INTEGER NOT NULL REFERENCES wa_pipeline_segments(id) ON DELETE CASCADE,
                    lead_id    INTEGER NOT NULL REFERENCES merchant_pipeline_leads(id) ON DELETE CASCADE,
                    added_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (segment_id, lead_id)
                )
            """)

        # ── wa_campaigns.pipeline_segment_id: which WhatsApp Segment (if any)
        # a campaign was sent to. Separate column from the older segment_id
        # (wa_segments), left untouched for backward compatibility with
        # campaigns created before this feature existed.
        if not _column_exists(cur, "wa_campaigns", "pipeline_segment_id"):
            cur.execute(
                "ALTER TABLE wa_campaigns ADD COLUMN pipeline_segment_id "
                "INTEGER REFERENCES wa_pipeline_segments(id) ON DELETE SET NULL"
            )

        # ══════════════════════════════════════════════════════════════════
        # CRM merge (2026-09-09) — one "CRM" contact record instead of two
        # disconnected ones (WhatsApp Contacts vs Sales Pipeline leads).
        # Purely additive: no existing table/column is touched or dropped.
        #   - crm_companies: new, optional "company" a contact can belong to.
        #   - wa_contacts.company_id / merchant_pipeline_leads.company_id:
        #     link each side to the same company.
        #   - merchant_pipeline_leads.wa_contact_id: the canonical link from a
        #     deal to the WhatsApp Contact it belongs to (wa_contacts stays
        #     the "person" record — it already has the note log, tags,
        #     segments, message history the merged profile is built on).
        #   - crm_match_candidates: near-matches the automatic phone-number
        #     matching wasn't sure about, held here for a human to confirm —
        #     see crm_merge_backfill.py, run once by hand after this deploys.
        # ══════════════════════════════════════════════════════════════════
        if not _table_exists(cur, "crm_companies"):
            cur.execute("""
                CREATE TABLE crm_companies (
                    id         SERIAL PRIMARY KEY,
                    tenant_id  INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                    name       TEXT NOT NULL,
                    website    TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("CREATE INDEX idx_crm_companies_tenant ON crm_companies(tenant_id)")

        if not _column_exists(cur, "wa_contacts", "company_id"):
            cur.execute(
                "ALTER TABLE wa_contacts ADD COLUMN company_id "
                "INTEGER REFERENCES crm_companies(id) ON DELETE SET NULL"
            )
            cur.execute("CREATE INDEX idx_wa_contacts_company ON wa_contacts(company_id)")

        if not _column_exists(cur, "merchant_pipeline_leads", "company_id"):
            cur.execute(
                "ALTER TABLE merchant_pipeline_leads ADD COLUMN company_id "
                "INTEGER REFERENCES crm_companies(id) ON DELETE SET NULL"
            )
            cur.execute("CREATE INDEX idx_mpl_company ON merchant_pipeline_leads(company_id)")

        if not _column_exists(cur, "merchant_pipeline_leads", "wa_contact_id"):
            cur.execute(
                "ALTER TABLE merchant_pipeline_leads ADD COLUMN wa_contact_id "
                "INTEGER REFERENCES wa_contacts(id) ON DELETE SET NULL"
            )
            cur.execute("CREATE INDEX idx_mpl_wa_contact ON merchant_pipeline_leads(wa_contact_id)")

        # Address (2026-10-04): so businesses can be filtered by country and
        # state / county / province. Same five boxes on companies, leads and
        # contacts; a company's address is copied onto its leads and contacts
        # (see _save_address_family in portal_routes.py) so every list filters
        # on its own row. addr_country = ISO code ('NG', 'GB', …).
        for _t in ("crm_companies", "merchant_pipeline_leads", "wa_contacts"):
            for _col, _typ in (("addr_street", "VARCHAR(255)"), ("addr_city", "VARCHAR(120)"),
                               ("addr_state", "VARCHAR(120)"), ("addr_country", "VARCHAR(2)"),
                               ("addr_postcode", "VARCHAR(20)")):
                if not _column_exists(cur, _t, _col):
                    cur.execute(f"ALTER TABLE {_t} ADD COLUMN {_col} {_typ}")
            cur.execute(f"CREATE INDEX IF NOT EXISTS idx_{_t}_addr ON {_t} (tenant_id, addr_country, addr_state)")

        # Other emails (2026-10-04): every extra email a company uses, besides
        # the main Email (campaigns keep using the main one). Comma-separated.
        for _t in ("merchant_pipeline_leads", "wa_contacts"):
            if not _column_exists(cur, _t, "other_emails"):
                cur.execute(f"ALTER TABLE {_t} ADD COLUMN other_emails TEXT")

        # Business category + Number of employees (2026-10-06): free text with
        # a pick-list built from what each business already uses, so any
        # business's own categories / size bands work.
        for _t in ("merchant_pipeline_leads", "wa_contacts"):
            if not _column_exists(cur, _t, "business_category"):
                cur.execute(f"ALTER TABLE {_t} ADD COLUMN business_category VARCHAR(120)")
            if not _column_exists(cur, _t, "employees"):
                cur.execute(f"ALTER TABLE {_t} ADD COLUMN employees VARCHAR(40)")
            cur.execute(f"CREATE INDEX IF NOT EXISTS idx_{_t}_bizcat ON {_t} (tenant_id, business_category)")
            # Which Import made the row (crm_imports.id) — "View imported leads".
            if not _column_exists(cur, _t, "import_id"):
                cur.execute(f"ALTER TABLE {_t} ADD COLUMN import_id INTEGER")
            cur.execute(f"CREATE INDEX IF NOT EXISTS idx_{_t}_import ON {_t} (tenant_id, import_id)")

        # Import history (2026-10-06): one row per finished Import (Leads or
        # Contacts), with the skipped rows / numbers to check kept as CSV text
        # so they can be downloaded afterwards.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS crm_imports (
                id            SERIAL PRIMARY KEY,
                tenant_id     INTEGER NOT NULL,
                file_name     VARCHAR(255),
                sheets        TEXT,
                created_mode  VARCHAR(20),
                label         VARCHAR(120),
                assigned_text TEXT,
                added         INTEGER NOT NULL DEFAULT 0,
                updated       INTEGER NOT NULL DEFAULT 0,
                joined        INTEGER NOT NULL DEFAULT 0,
                skipped       INTEGER NOT NULL DEFAULT 0,
                to_check      INTEGER NOT NULL DEFAULT 0,
                errors        INTEGER NOT NULL DEFAULT 0,
                skipped_csv   TEXT,
                check_csv     TEXT,
                created_by    VARCHAR(160),
                status        VARCHAR(20) NOT NULL DEFAULT 'running',
                total_rows    INTEGER NOT NULL DEFAULT 0,
                done_rows     INTEGER NOT NULL DEFAULT 0,
                error_text    TEXT,
                finished_at   TIMESTAMPTZ,
                created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS crm_imports_t_idx ON crm_imports (tenant_id, created_at DESC)")

        # Who added a contact / company ("team:<id>"), 2026-10-08: staff
        # without "See all leads and contacts" see the contacts of their own
        # leads plus the ones they added (_scope_leads_sql in portal_routes).
        cur.execute("ALTER TABLE wa_contacts ADD COLUMN IF NOT EXISTS added_by_key VARCHAR(40)")
        cur.execute("ALTER TABLE crm_companies ADD COLUMN IF NOT EXISTS added_by_key VARCHAR(40)")
        cur.execute("CREATE INDEX IF NOT EXISTS wa_contacts_added_by_idx ON wa_contacts (tenant_id, added_by_key)")
        cur.execute("CREATE INDEX IF NOT EXISTS mpl_assigned_contact_idx ON merchant_pipeline_leads (assigned_key, wa_contact_id)")

        # New role ticks, set ONCE on roles that already exist (user 2026-10-06):
        # "See all leads" starts ON wherever a role could already open Leads (so
        # nobody loses leads overnight), "Import" starts ON wherever a role could
        # already import contacts. New roles start with both off.
        cur.execute("CREATE TABLE IF NOT EXISTS role_key_backfill_seen (feature_key TEXT PRIMARY KEY)")
        # 2026-10-08: one tick per area. Contacts/Companies start as Leads was
        # set (they shared it until now); "See all chats" starts ON wherever a
        # role could open the Inbox (how the Inbox worked before today).
        for _new, _from in (("leads.see_all", "leads.page"), ("crm.import", "crm.contacts_create"),
                            ("crm.contacts_see_all", "leads.see_all"), ("inbox.see_all", "inbox.page")):
            cur.execute("SELECT 1 FROM role_key_backfill_seen WHERE feature_key=%s", (_new,))
            if cur.fetchone():
                continue
            cur.execute("""UPDATE tenant_roles SET permissions = permissions || jsonb_build_object(%s::text, true)
                           WHERE (permissions->>%s) = 'true'""", (_new, _from))
            cur.execute("INSERT INTO role_key_backfill_seen (feature_key) VALUES (%s)", (_new,))

        if not _table_exists(cur, "crm_company_notes"):
            cur.execute("""
                CREATE TABLE crm_company_notes (
                    id         SERIAL PRIMARY KEY,
                    company_id INTEGER NOT NULL REFERENCES crm_companies(id) ON DELETE CASCADE,
                    tenant_id  INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                    author_id  INTEGER,
                    body       TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("CREATE INDEX idx_crm_company_notes_company ON crm_company_notes(company_id)")

        if not _table_exists(cur, "crm_match_candidates"):
            cur.execute("""
                CREATE TABLE crm_match_candidates (
                    id               SERIAL PRIMARY KEY,
                    tenant_id        INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                    wa_contact_id    INTEGER REFERENCES wa_contacts(id) ON DELETE CASCADE,
                    pipeline_lead_id INTEGER REFERENCES merchant_pipeline_leads(id) ON DELETE CASCADE,
                    reason           TEXT,
                    status           VARCHAR(20) NOT NULL DEFAULT 'pending',
                    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    resolved_at      TIMESTAMPTZ
                )
            """)
            cur.execute("""
                CREATE INDEX idx_crm_match_candidates_tenant
                    ON crm_match_candidates(tenant_id) WHERE status = 'pending'
            """)

        # ══════════════════════════════════════════════════════════════════
        # Tags unification (2026-09-09) — one shared tag vocabulary for both
        # WhatsApp Contacts and Sales Pipeline deals, instead of two separate
        # systems (wa_contacts.tags free-text array vs lead_labels/
        # lead_label_leads). lead_labels stays the tag-definition table (it
        # already has real, actively-used data — Bounced/High Lead/HOT
        # LEADS — and campaigns' bounce-suppression exclude-picker reads it;
        # untouched, no rename, to avoid re-testing that path). This just
        # adds the missing other half: a Contact-to-label link table,
        # mirroring lead_label_leads. wa_contacts.tags is left in place,
        # frozen/unread going forward — no data dropped, see
        # lead_tags_unify_backfill.py for the one-time carry-over.
        # ══════════════════════════════════════════════════════════════════
        if not _table_exists(cur, "lead_label_contacts"):
            cur.execute("""
                CREATE TABLE lead_label_contacts (
                    label_id   INTEGER NOT NULL REFERENCES lead_labels(id) ON DELETE CASCADE,
                    contact_id INTEGER NOT NULL REFERENCES wa_contacts(id) ON DELETE CASCADE,
                    added_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (label_id, contact_id)
                )
            """)
            cur.execute("CREATE INDEX idx_lead_label_contacts_contact ON lead_label_contacts(contact_id)")

        # ══════════════════════════════════════════════════════════════════
        # Saved filter views (2026-09-09) — the Contacts filter panel's
        # "Save this filter as a view" action. Tenant-wide (any staff login
        # sees and can use every saved view), not per-user — matches how
        # Segments/Tags/Labels already work here. `filters` stores just the
        # filter fields (status_filter/tag_filter/segment_filter/date_from/
        # date_to/has_phone/has_email/has_pers) — never the free-text search
        # box, so a view is a reusable filter combo, not a one-off search.
        # ══════════════════════════════════════════════════════════════════
        if not _table_exists(cur, "contact_filter_views"):
            cur.execute("""
                CREATE TABLE contact_filter_views (
                    id         SERIAL PRIMARY KEY,
                    tenant_id  INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                    name       TEXT NOT NULL,
                    filters    JSONB NOT NULL DEFAULT '{}',
                    created_by INTEGER,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("CREATE INDEX idx_contact_filter_views_tenant ON contact_filter_views(tenant_id)")

        # ══════════════════════════════════════════════════════════════════
        # Custom Report Builder saved reports (2026-09-10, Phase 3) — same
        # pattern as contact_filter_views above, extended to cover a whole
        # report definition (entity + columns + filters + grouping), not
        # just a filter set. Tenant-wide, same reasoning as Segments/Tags/
        # contact_filter_views.
        # ══════════════════════════════════════════════════════════════════
        if not _table_exists(cur, "custom_report_views"):
            cur.execute("""
                CREATE TABLE custom_report_views (
                    id         SERIAL PRIMARY KEY,
                    tenant_id  INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                    entity     TEXT NOT NULL,
                    name       TEXT NOT NULL,
                    config     JSONB NOT NULL DEFAULT '{}',
                    created_by INTEGER,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("CREATE INDEX idx_custom_report_views_tenant ON custom_report_views(tenant_id, entity)")

        # ══════════════════════════════════════════════════════════════════
        # Contact Person on All Contacts (2026-09-09) — mirrors the field
        # Sales Pipeline deals already have. Needed because a Contact's
        # "Display Name" is often the BUSINESS name in practice (real data
        # confirmed this — e.g. "Ojasweb Digital Academy"), same as a deal's
        # "Customer Name" — so there was nowhere to record the actual human
        # you deal with there, same gap Sales Pipeline already solved.
        # ══════════════════════════════════════════════════════════════════
        if not _column_exists(cur, "wa_contacts", "contact_person"):
            cur.execute("ALTER TABLE wa_contacts ADD COLUMN contact_person TEXT")

        # ══════════════════════════════════════════════════════════════════
        # Unified consent (2026-09-09) — today "opted out" only ever meant
        # WhatsApp (wa_contacts.opted_out); Email had its own, separate
        # suppression list (email_suppressions, keyed by email) and SMS had
        # NO opt-out at all. wa_contacts is the one real contact identity
        # here (see the crm_companies/company_id block above), so it also
        # becomes the one place a channel-specific opt-out is recorded —
        # email_opted_out / sms_opted_out sit next to the existing
        # opted_out (left untouched: the WhatsApp gateway service and the
        # campaign-send opted_out check both already depend on its exact
        # name and meaning). email_suppressions stays the source of truth
        # the email send path checks — a cross-channel opt-out writes INTO
        # it rather than replacing it, so that already-live check needs no
        # change. contact_consent_log is the audit trail: every opt-out/
        # opt-in, on any channel, from any source (a WhatsApp STOP reply,
        # an email unsubscribe click, or a staff member toggling it by
        # hand), gets one row.
        # ══════════════════════════════════════════════════════════════════
        if not _column_exists(cur, "wa_contacts", "email_opted_out"):
            cur.execute("ALTER TABLE wa_contacts ADD COLUMN email_opted_out BOOLEAN NOT NULL DEFAULT FALSE")
        if not _column_exists(cur, "wa_contacts", "email_opted_out_at"):
            cur.execute("ALTER TABLE wa_contacts ADD COLUMN email_opted_out_at TIMESTAMPTZ")
        if not _column_exists(cur, "wa_contacts", "sms_opted_out"):
            cur.execute("ALTER TABLE wa_contacts ADD COLUMN sms_opted_out BOOLEAN NOT NULL DEFAULT FALSE")
        if not _column_exists(cur, "wa_contacts", "sms_opted_out_at"):
            cur.execute("ALTER TABLE wa_contacts ADD COLUMN sms_opted_out_at TIMESTAMPTZ")

        # ── wa_contacts: separate Phone number + WhatsApp number (2026-09-28,
        # One Address Book Phase 1a). Same two fields leads already have.
        # WhatsApp features use ONLY whatsapp_number; PressOne/SMS use ONLY
        # phone — never one in place of the other. Until now wa_contacts.phone
        # was the number every WhatsApp feature used, so on first run it moves
        # into whatsapp_number and phone starts empty (only proven data kept).
        # Either number, both, or neither (email-only contact) is allowed.
        if not _column_exists(cur, "wa_contacts", "whatsapp_number"):
            cur.execute("ALTER TABLE wa_contacts ADD COLUMN whatsapp_number VARCHAR(32)")
            cur.execute("ALTER TABLE wa_contacts ALTER COLUMN phone DROP NOT NULL")
            cur.execute("UPDATE wa_contacts SET whatsapp_number = phone, phone = NULL")
        if not _constraint_exists(cur, "wa_contacts_tenant_id_whatsapp_number_key"):
            cur.execute(
                "ALTER TABLE wa_contacts ADD CONSTRAINT wa_contacts_tenant_id_whatsapp_number_key "
                "UNIQUE (tenant_id, whatsapp_number)"
            )
        # Phase 1b (2026-09-28): contacts made from a Sales Lead get source 'lead'.
        cur.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname='wa_contacts_source_check'")
        _src = cur.fetchone()
        if _src and "'lead'" not in _src[0]:
            cur.execute("ALTER TABLE wa_contacts DROP CONSTRAINT wa_contacts_source_check")
            cur.execute("ALTER TABLE wa_contacts ADD CONSTRAINT wa_contacts_source_check "
                        "CHECK (source IN ('manual','csv','whatsapp','web','lead'))")

        # Phase 4a (2026-09-28): one segment system. A segment belongs to the
        # team member who made it (NULL = the business owner); same names are
        # allowed; WhatsApp (pipeline) segments are moved into contact
        # segments once (moved_to_segment_id marks the move).
        cur.execute("ALTER TABLE wa_segments ADD COLUMN IF NOT EXISTS created_by_member_id INTEGER "
                    "REFERENCES team_members(id) ON DELETE SET NULL")
        cur.execute("ALTER TABLE wa_segments DROP CONSTRAINT IF EXISTS wa_segments_tenant_id_name_key")
        cur.execute("CREATE INDEX IF NOT EXISTS wa_segments_tenant_idx ON wa_segments(tenant_id)")
        cur.execute("ALTER TABLE wa_pipeline_segments ADD COLUMN IF NOT EXISTS moved_to_segment_id INTEGER "
                    "REFERENCES wa_segments(id) ON DELETE SET NULL")
        cur.execute("SELECT id, tenant_id, name FROM wa_pipeline_segments WHERE moved_to_segment_id IS NULL FOR UPDATE")
        for _ps in cur.fetchall():
            _ps_id, _ps_t, _ps_name = (_ps["id"], _ps["tenant_id"], _ps["name"]) if isinstance(_ps, dict) else _ps
            cur.execute("INSERT INTO wa_segments (tenant_id, name, description) VALUES (%s, %s, %s) RETURNING id",
                        (_ps_t, _ps_name, "Moved from WhatsApp Segments"))
            _r = cur.fetchone()
            _new_id = _r["id"] if isinstance(_r, dict) else _r[0]
            cur.execute("""INSERT INTO wa_segment_members (segment_id, contact_id)
                           SELECT DISTINCT %s, l.wa_contact_id FROM wa_pipeline_segment_leads sl
                           JOIN merchant_pipeline_leads l ON l.id = sl.lead_id
                           WHERE sl.segment_id = %s AND l.wa_contact_id IS NOT NULL
                           ON CONFLICT DO NOTHING""", (_new_id, _ps_id))
            cur.execute("UPDATE wa_pipeline_segments SET moved_to_segment_id=%s WHERE id=%s", (_new_id, _ps_id))

        # 2026-09-28 (user): each module has its OWN segments. CRM Segments,
        # WhatsApp Segments and Email Segments all live in wa_segments (members
        # are contacts) but are kept apart by `module`; each module's page and
        # Role ticks only ever touch its own. The segments moved over from the
        # old WhatsApp Segments belong to WhatsApp.
        cur.execute("ALTER TABLE wa_segments ADD COLUMN IF NOT EXISTS module VARCHAR(20) NOT NULL DEFAULT 'crm'")
        cur.execute("CREATE INDEX IF NOT EXISTS wa_segments_tenant_module_idx ON wa_segments(tenant_id, module)")
        # Email Segments (module='email') are recorded on an email campaign in
        # their own column; segment_id stays for the older lead-based groups.
        cur.execute("ALTER TABLE email_campaigns ADD COLUMN IF NOT EXISTS contact_segment_id INTEGER "
                    "REFERENCES wa_segments(id) ON DELETE SET NULL")
        cur.execute("""UPDATE wa_segments SET module='whatsapp'
                       WHERE module='crm' AND id IN (SELECT moved_to_segment_id FROM wa_pipeline_segments
                                                     WHERE moved_to_segment_id IS NOT NULL)""")

        if not _table_exists(cur, "contact_consent_log"):
            cur.execute("""
                CREATE TABLE contact_consent_log (
                    id         SERIAL PRIMARY KEY,
                    tenant_id  INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                    contact_id INTEGER NOT NULL REFERENCES wa_contacts(id) ON DELETE CASCADE,
                    channel    VARCHAR(20) NOT NULL,  -- 'whatsapp' | 'email' | 'sms' | 'all'
                    action     VARCHAR(20) NOT NULL,  -- 'opted_out' | 'opted_in'
                    reason     TEXT,
                    source     VARCHAR(30) NOT NULL,  -- 'whatsapp_reply' | 'email_unsubscribe' | 'manual_staff' | 'bounce'
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("CREATE INDEX idx_consent_log_contact ON contact_consent_log(contact_id, created_at DESC)")

        # ══════════════════════════════════════════════════════════════════
        # WhatsApp Campaign Intelligence (2026-09-09) — extends the existing
        # Sent/Delivered/Read/Failed campaign tracking with what happens
        # AFTER delivery: Replied, Interested, Not interested, Opportunity,
        # Converted. A reply is always classified and flagged automatically
        # (wa_campaign_recipients.reply_text/replied_at, status moved to
        # 'replied'/'interested'/'not_interested') — that part is never
        # gated. Only the follow-on ACTION (auto-creating a Sales Pipeline
        # opportunity from an "interested" reply) is gated by
        # tenants.campaign_reply_auto_actions: TRUE (default) creates the
        # opportunity immediately; FALSE queues it in
        # wa_campaign_reply_reviews for a staff member to approve/reject
        # first. See project_wa_campaign_intelligence_proposal memory.
        # ══════════════════════════════════════════════════════════════════
        if not _column_exists(cur, "tenants", "campaign_reply_auto_actions"):
            cur.execute("ALTER TABLE tenants ADD COLUMN campaign_reply_auto_actions BOOLEAN NOT NULL DEFAULT TRUE")

        if not _column_exists(cur, "wa_campaign_recipients", "reply_text"):
            cur.execute("ALTER TABLE wa_campaign_recipients ADD COLUMN reply_text TEXT")
        if not _column_exists(cur, "wa_campaign_recipients", "replied_at"):
            cur.execute("ALTER TABLE wa_campaign_recipients ADD COLUMN replied_at TIMESTAMPTZ")
        if not _column_exists(cur, "wa_campaign_recipients", "pipeline_lead_id"):
            cur.execute(
                "ALTER TABLE wa_campaign_recipients ADD COLUMN pipeline_lead_id "
                "INTEGER REFERENCES merchant_pipeline_leads(id) ON DELETE SET NULL"
            )

        if not _table_exists(cur, "wa_campaign_reply_reviews"):
            cur.execute("""
                CREATE TABLE wa_campaign_reply_reviews (
                    id            SERIAL PRIMARY KEY,
                    tenant_id     INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                    campaign_id   BIGINT REFERENCES wa_campaigns(id) ON DELETE CASCADE,
                    recipient_id  BIGINT NOT NULL REFERENCES wa_campaign_recipients(id) ON DELETE CASCADE,
                    phone         VARCHAR(30) NOT NULL,
                    reply_text    TEXT,
                    sentiment     VARCHAR(20) NOT NULL,   -- currently only 'interested'
                    confidence    NUMERIC,
                    status        VARCHAR(20) NOT NULL DEFAULT 'pending',  -- 'pending' | 'approved' | 'rejected'
                    pipeline_lead_id INTEGER REFERENCES merchant_pipeline_leads(id) ON DELETE SET NULL,
                    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    resolved_at   TIMESTAMPTZ,
                    resolved_by   TEXT
                )
            """)
            cur.execute("CREATE INDEX idx_reply_reviews_tenant_pending ON wa_campaign_reply_reviews(tenant_id, status)")
            cur.execute("CREATE UNIQUE INDEX idx_reply_reviews_recipient_pending ON wa_campaign_reply_reviews(recipient_id) WHERE status = 'pending'")

        # ══════════════════════════════════════════════════════════════════
        # Sales Pipeline / Leads redesign (2026-09-09) — approved via design
        # canvas after user feedback on the Lead Scoring build. See
        # project_sales_pipeline_leads_redesign memory for the full design.
        # Three additions:
        #   - merchant_pipeline_leads.outcome distinguishes WHY a deal is
        #     closed-without-winning: 'lost' (pursued it, customer chose
        #     someone else) vs 'dropped' (decided not to pursue at all).
        #     dropped_at/dropped_reason (existing columns) stay the generic
        #     "closed unsuccessfully" timestamp+reason for BOTH — every
        #     existing "dropped_at IS NULL" = active-pipeline check across
        #     the app keeps working unchanged for either outcome.
        #   - tenants.pipeline_stage_labels / lead_score_labels let a
        #     business rename the 6 stage names / 3 score tiers to their own
        #     words — defaults (New Lead/Contacted/.../Won, Hot/Warm/Cold)
        #     apply whenever a key is missing, so an empty '{}' means
        #     "using every default."
        # ══════════════════════════════════════════════════════════════════
        if not _column_exists(cur, "merchant_pipeline_leads", "outcome"):
            cur.execute("ALTER TABLE merchant_pipeline_leads ADD COLUMN outcome VARCHAR(10)")
        if not _column_exists(cur, "tenants", "pipeline_stage_labels"):
            cur.execute("ALTER TABLE tenants ADD COLUMN pipeline_stage_labels JSONB NOT NULL DEFAULT '{}'")
        if not _column_exists(cur, "tenants", "lead_score_labels"):
            cur.execute("ALTER TABLE tenants ADD COLUMN lead_score_labels JSONB NOT NULL DEFAULT '{}'")
        if not _column_exists(cur, "merchant_pipeline_leads", "product_interest"):
            # From the Lead record field list the user specified — what
            # product/service this Lead is actually interested in, distinct
            # from free-text notes.
            cur.execute("ALTER TABLE merchant_pipeline_leads ADD COLUMN product_interest TEXT")
        if not _column_exists(cur, "merchant_pipeline_leads", "source"):
            # The CHANNEL this Lead came from — 'whatsapp', 'facebook',
            # 'instagram', or 'manual' (typed in directly). Facebook/Instagram
            # aren't wired to any creation path yet (those channels don't
            # exist in the product) but the field accepts them for when they
            # are. NULL for every pre-existing row — real, not guessed, going
            # forward. Which specific WhatsApp CAMPAIGN, if any, is a separate
            # thing ("Campaign source") derived via wa_campaign_recipients,
            # not stored redundantly here.
            cur.execute("ALTER TABLE merchant_pipeline_leads ADD COLUMN source VARCHAR(20)")
        else:
            # 2026-09-09 correction: source used to record HOW the row was
            # created (manual/contact/campaign) — redefined to record the
            # CHANNEL instead (whatsapp/facebook/instagram/manual), per
            # project_leads_page_redesign memory. Both old non-manual values
            # meant a WhatsApp contact/reply either way, so this is a safe,
            # lossless one-time relabel, not a guess.
            cur.execute("UPDATE merchant_pipeline_leads SET source='whatsapp' WHERE source IN ('contact', 'campaign')")
        if not _column_exists(cur, "merchant_pipeline_leads", "assigned_to"):
            # Real "Assigned salesperson" field on the Lead record itself —
            # free text (no team-member table linkage yet, so no permissions
            # model to half-build) rather than the earlier ambassador-only
            # or derived-from-history stand-ins.
            cur.execute("ALTER TABLE merchant_pipeline_leads ADD COLUMN assigned_to TEXT")
        if not _column_exists(cur, "merchant_pipeline_leads", "assigned_key"):
            # Bulk lead work (2026-10-02): Assigned Salesperson becomes a pick
            # of a real person -- same actor keys the inbox claims use
            # ('owner:<customer id>' / 'team:<team member id>'). assigned_to
            # keeps the display name alongside it for reports and exports.
            cur.execute("ALTER TABLE merchant_pipeline_leads ADD COLUMN assigned_key VARCHAR(40)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_mpl_tenant_assigned_key "
                        "ON merchant_pipeline_leads (tenant_id, assigned_key)")

        # ══════════════════════════════════════════════════════════════════
        # Facebook Messenger — Phase 1 of the omnichannel plan (2026-09-11):
        # connecting a Page and remembering it. Mirrors wa_tenants' shape
        # (one row per connected channel identity, its own access token,
        # an `active` flag) rather than inventing a new pattern. Multiple
        # active Pages per tenant are allowed on purpose, same as wa_tenants
        # allows multiple numbers — no reason a business runs only one Page.
        # `subscribed` starts FALSE: Phase 1 only stores the connection, it
        # does not turn on live message delivery yet (that's Phase 2 — the
        # Inbox handling has to exist first, or messages would arrive and be
        # silently dropped). `fb_user_id` is the Facebook account that did
        # the login/authorization, kept so the Facebook Data Deletion
        # callback (portal_facebook_routes.py) can actually find and remove
        # a business owner's connected Pages on request, instead of always
        # reporting "no data" — see that file's own long-standing comment
        # about this being the moment to wire it up.
        # ══════════════════════════════════════════════════════════════════
        if not _table_exists(cur, "fb_pages"):
            cur.execute("""
                CREATE TABLE fb_pages (
                    id               SERIAL PRIMARY KEY,
                    tenant_id        INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                    page_id          TEXT NOT NULL UNIQUE,
                    page_name        TEXT,
                    access_token     TEXT NOT NULL,
                    fb_user_id       TEXT,
                    active           BOOLEAN NOT NULL DEFAULT TRUE,
                    subscribed       BOOLEAN NOT NULL DEFAULT FALSE,
                    connected_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("CREATE INDEX idx_fb_pages_tenant ON fb_pages(tenant_id) WHERE active")
            cur.execute("CREATE INDEX idx_fb_pages_fb_user ON fb_pages(fb_user_id)")

        # ══════════════════════════════════════════════════════════════════
        # Facebook Messenger — Phase 2 (2026-09-11): messages actually flow
        # into the shared Inbox now. fb_message_log mirrors wa_message_log's
        # shape (same dedup pattern: a partial unique index on
        # meta_message_id, exactly like log_message() in wa_db.py already
        # does for WhatsApp). Conversations are identified by (page_id,
        # psid) — Facebook never gives us a phone number or name, only this
        # anonymous per-Page id, so there is no "customer_phone" here.
        #
        # Reuses wa_conversation_assignments — the WhatsApp claim-before-
        # reply table — for Messenger's claim system too, rather than
        # building a second one: a Messenger conversation's claim key is
        # the text "fb:<page_id>:<psid>" stored in that same
        # customer_phone column. The column is genuinely just an opaque
        # per-conversation string key already (nothing in that table reads
        # it as a phone number), so this is a real reuse, not a hack — it's
        # widened from VARCHAR(40) to VARCHAR(80) purely for headroom, since
        # a Page id + a PSID together run longer than a phone number.
        # ══════════════════════════════════════════════════════════════════
        if not _table_exists(cur, "fb_message_log"):
            cur.execute("""
                CREATE TABLE fb_message_log (
                    id              SERIAL PRIMARY KEY,
                    tenant_id       INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                    page_id         TEXT NOT NULL,
                    psid            TEXT NOT NULL,
                    direction       TEXT NOT NULL,
                    content         TEXT,
                    message_type    TEXT NOT NULL DEFAULT 'text',
                    meta_message_id TEXT,
                    sent_by_label   TEXT,
                    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("CREATE INDEX idx_fb_message_log_conv ON fb_message_log(tenant_id, page_id, psid, created_at)")
            cur.execute("""
                CREATE UNIQUE INDEX idx_fb_message_log_dedup ON fb_message_log(meta_message_id)
                WHERE meta_message_id IS NOT NULL
            """)

        cur.execute("""
            SELECT character_maximum_length FROM information_schema.columns
            WHERE table_name='wa_conversation_assignments' AND column_name='customer_phone'
        """)
        _cp_len = (cur.fetchone() or [40])[0]
        if _cp_len and _cp_len < 80:
            cur.execute("ALTER TABLE wa_conversation_assignments ALTER COLUMN customer_phone TYPE VARCHAR(80)")

        # ══════════════════════════════════════════════════════════════════
        # Messenger team access (2026-09-11, urgent — flagged same day
        # Phase 2 shipped). Facebook Pages have no per-agent concept the way
        # WhatsApp numbers do (team_member_agents scopes WHICH AI Agent a
        # team member sees), so Messenger gets its own explicit switch
        # instead of being folded into that table. Deny-by-default, same
        # philosophy as team_member_agents: FALSE until the owner turns it
        # on for that person.
        # ══════════════════════════════════════════════════════════════════
        if not _column_exists(cur, "team_members", "messenger_access"):
            cur.execute("ALTER TABLE team_members ADD COLUMN messenger_access BOOLEAN NOT NULL DEFAULT FALSE")

        # ── team_member_fb_pages (10 Dec 2026, mock-up board 19): which
        # Facebook Page(s) a team member answers, one tick per Page like
        # team_member_numbers for WhatsApp. Replaces the single
        # messenger_access switch (kept, unused, as a rollback record).
        # Deny-by-default. One-off carry-over: anyone who had the old switch
        # on gets every Page their business has connected.
        if not _table_exists(cur, "team_member_fb_pages"):
            cur.execute("""
                CREATE TABLE team_member_fb_pages (
                    team_member_id INTEGER NOT NULL REFERENCES team_members(id) ON DELETE CASCADE,
                    page_id        VARCHAR(64) NOT NULL,
                    PRIMARY KEY (team_member_id, page_id)
                )
            """)
            cur.execute("""
                INSERT INTO team_member_fb_pages (team_member_id, page_id)
                SELECT tm.id, p.page_id FROM team_members tm
                  JOIN fb_pages p ON p.tenant_id = tm.tenant_id AND p.active
                 WHERE tm.messenger_access
                ON CONFLICT DO NOTHING
            """)

        # ══════════════════════════════════════════════════════════════════
        # Web Chat team access (2026-09-18, follow-up requested right after
        # the Web Chat channel shipped). Same reasoning as Messenger's
        # switch above — a website-chat session isn't tied to any one AI
        # Agent persona the way a WhatsApp number is, so it gets its own
        # explicit switch instead of being folded into team_member_agents.
        # Deny-by-default: FALSE until the owner turns it on for that person.
        # ══════════════════════════════════════════════════════════════════
        if not _column_exists(cur, "team_members", "webchat_access"):
            cur.execute("ALTER TABLE team_members ADD COLUMN webchat_access BOOLEAN NOT NULL DEFAULT FALSE")

        # ══════════════════════════════════════════════════════════════════
        # Web Chat in the shared Inbox (2026-09-18). The AI website chat
        # widget's human-handoff requests (handoff_requests table) used to
        # only ever show as a "pending" card on the Dashboard — invisible
        # from the Inbox where every other channel lives, which is how a
        # real visitor's handoff sat unanswered without anyone noticing.
        # web_chat_replies stores a staff member's real replies. Unlike
        # WhatsApp/Messenger there's no live API session to push a message
        # back into once the visitor has left the site, so a reply here
        # goes out by email to whatever address they left on the handoff
        # contact form — this table is purely a log of what was sent, for
        # the Inbox thread to display. Claim system reuses
        # wa_conversation_assignments again, same pattern as Messenger's
        # "fb:<page_id>:<psid>" key: key = "web:<session_id>".
        # ══════════════════════════════════════════════════════════════════
        if not _table_exists(cur, "web_chat_replies"):
            cur.execute("""
                CREATE TABLE web_chat_replies (
                    id              SERIAL PRIMARY KEY,
                    tenant_id       INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                    session_id      VARCHAR(64) NOT NULL,
                    content         TEXT NOT NULL,
                    sent_by_label   TEXT,
                    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("CREATE INDEX idx_web_chat_replies_session ON web_chat_replies(tenant_id, session_id, created_at)")

        # Website team chat (2026-10-06): on PhiXtra Connect (AI off) staff
        # answer website visitors themselves, and their replies show in the
        # visitor's chat box live. web_chat_presence = when the visitor's
        # chat box last checked in (on the page now = within 30 seconds);
        # delivered_at = the chat box showed the reply; emailed_at = it went
        # by email because the visitor had left. web_chat_alert_queue hands
        # new website chats to the WhatsApp gateway's staff alerts.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS web_chat_presence (
                tenant_id    INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                session_id   VARCHAR(64) NOT NULL,
                last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (tenant_id, session_id)
            )""")
        for _col in ("delivered_at", "emailed_at"):
            if not _column_exists(cur, "web_chat_replies", _col):
                cur.execute(f"ALTER TABLE web_chat_replies ADD COLUMN {_col} TIMESTAMPTZ")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS web_chat_alert_queue (
                id           BIGSERIAL PRIMARY KEY,
                tenant_id    INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                session_id   VARCHAR(64) NOT NULL,
                label        TEXT,
                preview      TEXT,
                reason       VARCHAR(20) NOT NULL DEFAULT 'new_chat',
                allow_owner  BOOLEAN NOT NULL DEFAULT TRUE,
                created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                processed_at TIMESTAMPTZ
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS web_chat_alert_queue_open_idx ON web_chat_alert_queue (processed_at, id)")

        # ══════════════════════════════════════════════════════════════════
        # Meta Business AI connector (2026-09-12). Lets a tenant hand their
        # WhatsApp number's replies over to Meta's own built-in AI instead of
        # PhiXtra's, while PhiXtra stays the CRM underneath: Store Information/
        # System Instruction saves are mirrored to Meta's Business Info/FAQ/
        # Skills APIs, and a new connector lets Meta's AI push leads back into
        # the Sales Pipeline. Deny-by-default — FALSE changes nothing for any
        # existing tenant until they opt in. See project_phixtra_meta_business_
        # agent_connector memory.
        # ══════════════════════════════════════════════════════════════════
        if not _column_exists(cur, "tenants", "meta_ai_enabled"):
            cur.execute("ALTER TABLE tenants ADD COLUMN meta_ai_enabled BOOLEAN NOT NULL DEFAULT FALSE")
        if not _column_exists(cur, "tenants", "meta_ai_last_synced_at"):
            cur.execute("ALTER TABLE tenants ADD COLUMN meta_ai_last_synced_at TIMESTAMPTZ")
        if not _column_exists(cur, "tenants", "meta_ai_last_sync_error"):
            cur.execute("ALTER TABLE tenants ADD COLUMN meta_ai_last_sync_error TEXT")
        # Maps a local FAQ/skill fragment to the id Meta gave it back, so a
        # re-save updates the same Meta-side entry (PUT) instead of creating
        # a duplicate every time. key identifies which local fragment this is
        # (e.g. "faq" for the single Store Info FAQ block, or a wizard
        # behaviour id) since Meta has no id of its own to match back to.
        # Replaces the single bundled meta_ai_last_sync_error: one failure
        # (e.g. Business Info) used to abort Skills/FAQ too and overwrite any
        # earlier per-item detail with one vague message, leaving the admin
        # unable to tell which of the three actually went through. Each of
        # business_info/faq/skills now runs independently and writes its own
        # {ok, error, synced_at} into this JSON instead of sharing one field.
        if not _column_exists(cur, "tenants", "meta_ai_sync_status"):
            cur.execute("ALTER TABLE tenants ADD COLUMN meta_ai_sync_status JSONB NOT NULL DEFAULT '{}'")
        if not _column_exists(cur, "tenants", "meta_ai_eligible"):
            cur.execute("ALTER TABLE tenants ADD COLUMN meta_ai_eligible BOOLEAN")
        if not _column_exists(cur, "tenants", "meta_ai_eligibility_checked_at"):
            cur.execute("ALTER TABLE tenants ADD COLUMN meta_ai_eligibility_checked_at TIMESTAMPTZ")
        # The original file a merchant uploads on Store Information used to
        # be discarded after text extraction — only the extracted text was
        # kept. That meant Files sync to Meta had to rebuild a lossy
        # synthetic .docx from the text instead of sending the real file.
        # Now the original bytes + filename are kept too, so Meta gets the
        # actual PDF/image/etc. unchanged. NULL for anything uploaded before
        # this change (falls back to the old text-rebuild in that case).
        if not _column_exists(cur, "documents", "file_bytes"):
            cur.execute("ALTER TABLE documents ADD COLUMN file_bytes BYTEA")
        if not _column_exists(cur, "documents", "file_name"):
            cur.execute("ALTER TABLE documents ADD COLUMN file_name TEXT")
        # Store Information rebuild (2026-09-21) — a real Create/Modify/Delete
        # flow needed a "who changed this" answer on the record itself (the
        # audit_logs table has the permanent trail, but the List/Modify pages
        # need a fast "last changed by" without joining audit_logs). NULL for
        # every row saved before this column existed.
        if not _column_exists(cur, "documents", "updated_by"):
            cur.execute("ALTER TABLE documents ADD COLUMN updated_by TEXT")
        # A store product's options, each with its own price and code (26 Dec 2026)
        if not _column_exists(cur, "documents", "options"):
            cur.execute("ALTER TABLE documents ADD COLUMN options JSONB")
        # A WooCommerce option sent as a product of its own: the product it belongs to (26 Dec 2026)
        if not _column_exists(cur, "documents", "option_of"):
            cur.execute("ALTER TABLE documents ADD COLUMN option_of JSONB")
        # A product is known by its business and its number, not the number alone: every shop numbers its own
        # products, so two businesses can both have a product 123 (26 Dec 2026)
        cur.execute("""SELECT 1 FROM pg_constraint WHERE conrelid='documents'::regclass AND contype='p'
                         AND pg_get_constraintdef(oid) = 'PRIMARY KEY (id)'""")
        if cur.fetchone():
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS documents_tenant_id_id_key ON documents (tenant_id, id)")
            cur.execute("""ALTER TABLE documents DROP CONSTRAINT documents_pkey,
                             ADD CONSTRAINT documents_pkey PRIMARY KEY USING INDEX documents_tenant_id_id_key""")
        if not _table_exists(cur, "meta_ai_synced_items"):
            cur.execute("""
                CREATE TABLE meta_ai_synced_items (
                    id          SERIAL PRIMARY KEY,
                    tenant_id   INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                    kind        VARCHAR(20) NOT NULL,   -- 'faq' | 'skill'
                    key         VARCHAR(100) NOT NULL,  -- local fragment identifier
                    meta_id     TEXT NOT NULL,           -- id Meta returned
                    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    UNIQUE (tenant_id, kind, key)
                )
            """)

        # ══════════════════════════════════════════════════════════════════
        # WhatsApp calls (2026-10-20) — replaced PressOne, which no business
        # had connected (its two empty tables are dropped here). Customers
        # call the business's WhatsApp number; it rings for every team
        # member allowed to answer, first to answer takes it. Calls arrive
        # on the gateway (wa_calls.py); answering happens in the browser
        # (static/portal/wa-calls.js) through calls_routes.py.
        # ══════════════════════════════════════════════════════════════════
        for _t in ("pressone_calls", "pressone_accounts"):
            if _table_exists(cur, _t):
                cur.execute("SET LOCAL lock_timeout = '3s'")
                cur.execute(f"DROP TABLE {_t}")
        if not _table_exists(cur, "wa_calls"):
            cur.execute("""
                CREATE TABLE wa_calls (
                    id               BIGSERIAL PRIMARY KEY,
                    tenant_id        INTEGER NOT NULL,
                    phone_number_id  TEXT NOT NULL,
                    wa_call_id       TEXT UNIQUE,
                    direction        VARCHAR(10) NOT NULL DEFAULT 'in',   -- in / out
                    customer_phone   TEXT NOT NULL,
                    customer_name    TEXT,
                    lead_id          BIGINT,
                    contact_id       BIGINT,
                    ring_first_key   VARCHAR(160),
                    status           VARCHAR(20) NOT NULL DEFAULT 'ringing',
                    -- ringing / answering / answered / completed / missed /
                    -- out_of_hours / rejected / failed / calling (outgoing)
                    missed_reason    VARCHAR(30),   -- no_answer / out_of_hours / nobody_online / declined
                    offer_sdp        TEXT,
                    answer_sdp       TEXT,
                    answered_by_key  VARCHAR(160),
                    answered_by_name VARCHAR(160),
                    started_by_key   VARCHAR(160),
                    started_by_name  VARCHAR(160),
                    callback_by_key  VARCHAR(160),
                    callback_by_name VARCHAR(160),
                    callback_at      TIMESTAMPTZ,
                    auto_reply       VARCHAR(20),   -- sent / failed
                    error            TEXT,
                    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    answered_at      TIMESTAMPTZ,
                    ended_at         TIMESTAMPTZ,
                    duration         INTEGER
                )""")
            cur.execute("CREATE INDEX wa_calls_tenant_idx ON wa_calls (tenant_id, created_at DESC)")
            cur.execute("CREATE INDEX wa_calls_live_idx ON wa_calls (status) WHERE status IN ('ringing','answering','answered','calling')")
            cur.execute("CREATE INDEX wa_calls_phone_idx ON wa_calls (tenant_id, customer_phone)")
        if not _table_exists(cur, "wa_call_settings"):
            cur.execute("""
                CREATE TABLE wa_call_settings (
                    phone_number_id  TEXT PRIMARY KEY,
                    tenant_id        INTEGER NOT NULL,
                    incoming_on      BOOLEAN NOT NULL DEFAULT FALSE,
                    outgoing_on      BOOLEAN NOT NULL DEFAULT FALSE,
                    ring_first       BOOLEAN NOT NULL DEFAULT TRUE,
                    ring_first_secs  INTEGER NOT NULL DEFAULT 15,
                    hours_on         BOOLEAN NOT NULL DEFAULT FALSE,
                    hours            JSONB,         -- {"days":[1..5],"from":"0900","to":"1700","tz":"Africa/Lagos"}
                    missed_message   TEXT,
                    meta_status      TEXT,          -- last result from Meta when saving
                    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_by       VARCHAR(160)
                )""")
        if not _table_exists(cur, "wa_call_permissions"):
            cur.execute("""
                CREATE TABLE wa_call_permissions (
                    phone_number_id  TEXT NOT NULL,
                    customer_phone   TEXT NOT NULL,
                    tenant_id        INTEGER NOT NULL,
                    status           VARCHAR(20) NOT NULL,   -- requested / accepted / rejected
                    permanent        BOOLEAN NOT NULL DEFAULT FALSE,
                    expires_at       TIMESTAMPTZ,
                    requested_by     VARCHAR(160),
                    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (phone_number_id, customer_phone)
                )""")
        # Call-back deadline (2026-10-20): a missed call must be called back
        # within N minutes of calling time, or the managers are alerted.
        for _t, _c, _ddl in (("wa_call_settings", "callback_on", "BOOLEAN NOT NULL DEFAULT TRUE"),
                             ("wa_call_settings", "callback_mins", "INTEGER NOT NULL DEFAULT 30"),
                             ("wa_calls", "callback_due_at", "TIMESTAMPTZ"),
                             ("wa_calls", "overdue_alerted_at", "TIMESTAMPTZ")):
            if not _column_exists(cur, _t, _c):
                cur.execute("SET LOCAL lock_timeout = '3s'")
                cur.execute(f"ALTER TABLE {_t} ADD COLUMN {_c} {_ddl}")
        if not _table_exists(cur, "call_presence"):
            # Who has the portal open (heartbeat from wa-calls.js), so a missed
            # call can say "nobody had the portal open".
            cur.execute("""
                CREATE TABLE call_presence (
                    tenant_id  INTEGER NOT NULL,
                    actor_key  VARCHAR(160) NOT NULL,
                    last_seen  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (tenant_id, actor_key)
                )""")
        # Answering calls is like replying to chats: roles that may reply in
        # the Inbox start with "Answer WhatsApp calls" ticked (once).
        cur.execute("SELECT 1 FROM feature_catalog_seen WHERE feature_key='calls.answer'")
        if not cur.fetchone():
            cur.execute("""UPDATE tenant_roles SET permissions = permissions || '{"calls.answer": true}'::jsonb
                           WHERE (permissions->>'inbox.reply')::boolean IS TRUE""")

        # ══════════════════════════════════════════════════════════════════
        # Dual Agent Plan pricing (2026-09-18) — see project_dual_agent_pricing
        # memory. The WhatsApp AI Sales Agent and Website (WooCommerce) AI
        # Sales Agent share one account/API key/quota, which made running
        # both cost the same as running just one. Fix: a parallel "dual"
        # tier per plan level, priced at single-channel price x1.8 (the
        # x1.5 then x1.2 formula agreed with the user), applied on top of
        # TODAY's live single-channel prices (not the older figures an
        # earlier design mockup assumed). Existing single-channel plans keep
        # their slugs (only their display name changes) so nothing that
        # already references slug='pro' etc. breaks.
        # ══════════════════════════════════════════════════════════════════
        if not _column_exists(cur, "plans", "channel_mode"):
            cur.execute("ALTER TABLE plans ADD COLUMN channel_mode VARCHAR(20) NOT NULL DEFAULT 'whatsapp'")
        # 2026-09-23: "single" split into whatsapp / woocommerce ("Who sees
        # this plan"). Every existing single-channel plan was a WhatsApp plan.
        cur.execute("""
            SELECT character_maximum_length FROM information_schema.columns
             WHERE table_name='plans' AND column_name='channel_mode'""")
        if (cur.fetchone() or [20])[0] < 20:
            cur.execute("ALTER TABLE plans ALTER COLUMN channel_mode TYPE VARCHAR(20)")
        cur.execute("ALTER TABLE plans ALTER COLUMN channel_mode SET DEFAULT 'whatsapp'")
        cur.execute("UPDATE plans SET channel_mode='whatsapp' WHERE channel_mode='single'")
        if not _column_exists(cur, "plans", "parent_plan_id"):
            cur.execute("ALTER TABLE plans ADD COLUMN parent_plan_id INTEGER REFERENCES plans(id)")
        if not _column_exists(cur, "plans", "is_custom"):
            cur.execute("ALTER TABLE plans ADD COLUMN is_custom BOOLEAN NOT NULL DEFAULT FALSE")
        if not _column_exists(cur, "tenants", "dual_agent_grandfathered"):
            # Manually set by an admin for a merchant who was already running
            # both channels before the dual pricing launched, so they keep
            # their existing single-channel price instead of being pushed
            # onto the new dual price. Checked live on 2026-09-18: no real
            # merchant qualifies today (only 2 internal PhiXtra accounts run
            # both channels) — this exists for future admin use.
            cur.execute("ALTER TABLE tenants ADD COLUMN dual_agent_grandfathered BOOLEAN NOT NULL DEFAULT FALSE")

        # Rename display names only (slugs unchanged) — guarded so a later
        # admin rename via the new plan editor is never overwritten by a re-run.
        cur.execute("UPDATE plans SET name='Startup'    WHERE slug='starter' AND name='Starter'")
        cur.execute("UPDATE plans SET name='Business'   WHERE slug='growth'  AND name='Growth'")
        cur.execute("UPDATE plans SET name='Enterprise' WHERE slug='pro'     AND name='Pro'")

        # Seed the 3 Dual Agent tiers (idempotent — slug is UNIQUE). Limits and
        # feature flags mirror the parent single-channel tier exactly — this
        # fixes the unfair PRICE, it does not change what a tier includes.
        _seed_plans_once(cur, ["startup_dual"], """
            INSERT INTO plans
                (slug, name, price_ngn, price_usd,
                 ai_messages_limit, ai_agents_limit, broadcasts_limit,
                 products_limit, data_sources_limit,
                 feat_crm, feat_advanced_ai, feat_integrations,
                 feat_broadcasts, feat_full_reports, feat_multi_agents,
                 feat_visual_match, feat_fw_checkout, feat_email_campaigns,
                 overage_per_msg_ngn, overage_per_msg_usd,
                 annual_discount_pct, staff_limit, sort_order,
                 channel_mode, parent_plan_id)
            SELECT 'startup_dual', 'Startup — Dual Agent', 45000, 27.00,
                   ai_messages_limit, ai_agents_limit, broadcasts_limit,
                   products_limit, data_sources_limit,
                   feat_crm, feat_advanced_ai, feat_integrations,
                   feat_broadcasts, feat_full_reports, feat_multi_agents,
                   feat_visual_match, feat_fw_checkout, feat_email_campaigns,
                   overage_per_msg_ngn, overage_per_msg_usd,
                   annual_discount_pct, staff_limit, 11,
                   'dual', id
            FROM plans WHERE slug='starter'
            ON CONFLICT (slug) DO NOTHING
        """)
        _seed_plans_once(cur, ["business_dual"], """
            INSERT INTO plans
                (slug, name, price_ngn, price_usd,
                 ai_messages_limit, ai_agents_limit, broadcasts_limit,
                 products_limit, data_sources_limit,
                 feat_crm, feat_advanced_ai, feat_integrations,
                 feat_broadcasts, feat_full_reports, feat_multi_agents,
                 feat_visual_match, feat_fw_checkout, feat_email_campaigns,
                 overage_per_msg_ngn, overage_per_msg_usd,
                 annual_discount_pct, staff_limit, sort_order,
                 channel_mode, parent_plan_id)
            SELECT 'business_dual', 'Business — Dual Agent', 135000, 81.00,
                   ai_messages_limit, ai_agents_limit, broadcasts_limit,
                   products_limit, data_sources_limit,
                   feat_crm, feat_advanced_ai, feat_integrations,
                   feat_broadcasts, feat_full_reports, feat_multi_agents,
                   feat_visual_match, feat_fw_checkout, feat_email_campaigns,
                   overage_per_msg_ngn, overage_per_msg_usd,
                   annual_discount_pct, staff_limit, 12,
                   'dual', id
            FROM plans WHERE slug='growth'
            ON CONFLICT (slug) DO NOTHING
        """)
        _seed_plans_once(cur, ["enterprise_dual"], """
            INSERT INTO plans
                (slug, name, price_ngn, price_usd,
                 ai_messages_limit, ai_agents_limit, broadcasts_limit,
                 products_limit, data_sources_limit,
                 feat_crm, feat_advanced_ai, feat_integrations,
                 feat_broadcasts, feat_full_reports, feat_multi_agents,
                 feat_visual_match, feat_fw_checkout, feat_email_campaigns,
                 overage_per_msg_ngn, overage_per_msg_usd,
                 annual_discount_pct, staff_limit, sort_order,
                 channel_mode, parent_plan_id)
            SELECT 'enterprise_dual', 'Enterprise — Dual Agent', 360000, 178.20,
                   ai_messages_limit, ai_agents_limit, broadcasts_limit,
                   products_limit, data_sources_limit,
                   feat_crm, feat_advanced_ai, feat_integrations,
                   feat_broadcasts, feat_full_reports, feat_multi_agents,
                   feat_visual_match, feat_fw_checkout, feat_email_campaigns,
                   overage_per_msg_ngn, overage_per_msg_usd,
                   annual_discount_pct, staff_limit, 13,
                   'dual', id
            FROM plans WHERE slug='pro'
            ON CONFLICT (slug) DO NOTHING
        """)
        # Custom tier — no fixed price, "Talk to Sales". Shown regardless of
        # which channel-mode toggle the merchant has selected on the billing
        # page (channel_mode='both').
        _seed_plans_once(cur, ["custom"], """
            INSERT INTO plans
                (slug, name, price_ngn, price_usd, is_custom, channel_mode,
                 sort_order, is_active,
                 feat_crm, feat_advanced_ai, feat_integrations,
                 feat_broadcasts, feat_full_reports, feat_multi_agents,
                 feat_visual_match, feat_fw_checkout, feat_email_campaigns)
            VALUES ('custom', 'Custom', 0, 0, TRUE, 'both', 99, TRUE,
                    TRUE, TRUE, TRUE, TRUE, TRUE, TRUE, TRUE, TRUE, TRUE)
            ON CONFLICT (slug) DO NOTHING
        """)

        # ══════════════════════════════════════════════════════════════════
        # Granular plan feature grants (2026-09-18) — the admin Plan Editor
        # previously only had 9 flat feature checkboxes (feat_crm etc.), and
        # most of them (feat_crm, feat_integrations, feat_visual_match) were
        # decorative: shown as ✓/✗ on the billing page but never actually
        # checked by any route, per the audit done before this migration was
        # written. This table lets admin gate real sub-pages individually
        # (e.g. CRM → Companies, Segments, Pipeline Board, Tags, Contacts)
        # instead of one all-or-nothing "CRM" switch.
        #
        # IMPORTANT — every one of these sub-pages is LIVE and fully open to
        # every tenant today (no gate existed before this migration). So this
        # seed grants every existing plan every key below, preserving exactly
        # today's behaviour. Nobody loses access at migration time — the new
        # checkboxes only start doing something the next time an admin
        # unchecks one for a specific plan. Plans created AFTER this
        # migration via the new editor start with nothing granted (an
        # explicit admin choice), which is normal/expected for a brand new
        # plan and is not a live-tenant regression.
        # ══════════════════════════════════════════════════════════════════
        if not _table_exists(cur, "plan_feature_grants"):
            cur.execute("""
                CREATE TABLE plan_feature_grants (
                    plan_id     INTEGER NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
                    feature_key VARCHAR(60) NOT NULL,
                    PRIMARY KEY (plan_id, feature_key)
                )
            """)
            _new_gate_keys = [
                "leads.page", "team.manage",
                "crm.contacts", "crm.companies", "crm.pipeline_board",
                "crm.segments", "crm.tags", "crm.merge_review", "crm.pipeline_settings",
                "ai.handoff_rules",
                "reports.pipeline_overview", "reports.leads_sources", "reports.custom",
                "reports.usage", "reports.cart", "reports.billing",
                "ecom.woo_sync", "ecom.data_sources",
                "ecom.products", "ecom.orders", "ecom.customers", "ecom.discount_settings",
                "woo.product_recommendation", "woo.cross_selling", "woo.cart_recovery",
                "woo.verified_specs", "woo.chat_archive", "woo.message_templates",
                "store.info", "analytics.page",
                "inbox.page", "channels.page", "voice.calls",
                "wa.connect", "wa.handoff_reports",
            ]
            cur.execute("SELECT id FROM plans")
            _all_plan_ids = [r[0] for r in cur.fetchall()]
            for _pid in _all_plan_ids:
                for _key in _new_gate_keys:
                    cur.execute(
                        _GRANT_ONCE_SQL,
                        (_pid, _key),
                    )
        else:
            # Table already existed (created before ecom.products/orders/
            # customers/discount_settings/leads.page/team.manage were added
            # to the catalog) — backfill just these newer keys for every
            # existing plan so nobody loses access to pages that were fully
            # open before this change either.
            cur.execute("SELECT id FROM plans")
            _all_plan_ids = [r[0] for r in cur.fetchall()]
            for _pid in _all_plan_ids:
                for _key in ("ecom.products", "ecom.orders", "ecom.customers", "ecom.discount_settings",
                             "leads.page", "team.manage",
                             "woo.product_recommendation", "woo.cross_selling", "woo.cart_recovery",
                             "woo.verified_specs", "woo.chat_archive", "woo.message_templates",
                             "store.info", "analytics.page",
                             "inbox.page", "channels.page", "voice.calls",
                             "wa.connect", "wa.handoff_reports"):
                    cur.execute(
                        _GRANT_ONCE_SQL,
                        (_pid, _key),
                    )

        # ══════════════════════════════════════════════════════════════════
        # Module/feature tagging pass (2026-09-19) — closing the gap where
        # several real sidebar screens (Dashboard, Billing, Settings, API
        # Keys, AI Agent Profiles, My Catalogue, Help/Video Tutorials,
        # WhatsApp Report) had NO feature_key at all, so PLAN_FEATURE_CATALOG
        # couldn't be reused as the module list for team-member role
        # permissions (found while scoping real access control). This backfill
        # grants every one of these new keys to every EXISTING plan, same
        # "don't take away something that was already open" rule as every
        # earlier key-catalog expansion above — purely additive, no visible
        # change to any customer from this pass alone.
        # ══════════════════════════════════════════════════════════════════
        cur.execute("SELECT id FROM plans")
        _all_plan_ids_tagging = [r[0] for r in cur.fetchall()]
        for _pid in _all_plan_ids_tagging:
            for _key in ("dashboard.page", "billing.subscription", "billing.credits",
                         "billing.invoices", "billing.payment_gateways", "settings.account",
                         "help.tutorials", "help.videos", "wa.report",
                         "ai.api_keys", "ai.agent_profiles"):
                cur.execute(
                    _GRANT_ONCE_SQL,
                    (_pid, _key),
                )

        # ── Follow-up same day: three groups (WhatsApp Campaigns, Email
        # Campaigns, Cart Recovery) only had ONE key covering the whole
        # group — every sub-item inside shared it, same coarse-grain problem
        # as team.manage. Flagged by the user after reviewing the first
        # module map. Splitting each sub-item its own key, same non-breaking
        # universal backfill as above (the existing group-level legacy/woo
        # key is untouched and still controls the group header's own lock).
        for _pid in _all_plan_ids_tagging:
            for _key in ("campaigns_wa.all", "campaigns_wa.segments", "campaigns_wa.reports",
                         "campaigns_wa.needs_review",
                         "campaigns_email.all", "campaigns_email.segments", "campaigns_email.reports",
                         "woo.cart_recovery_settings", "woo.cart_recovery_templates"):
                cur.execute(
                    _GRANT_ONCE_SQL,
                    (_pid, _key),
                )

        # ── Second follow-up same day: Inbox and Channels each had exactly
        # ONE key covering everything inside them — a restricted team member
        # role couldn't separate "can view the Inbox" from "can reply/resolve/
        # takeover/edit contacts", or "can view Channels" from "can connect a
        # new Messenger Page / PressOne number" (a real admin-level action).
        # Flagged by the user. inbox.page/channels.page keep their existing
        # meaning (the page itself); these are additive siblings.
        for _pid in _all_plan_ids_tagging:
            for _key in ("inbox.reply", "inbox.claim_release", "inbox.resolve",
                         "inbox.takeover", "inbox.manage_contact",
                         "channels.connect_messenger", "channels.connect_pressone"):
                cur.execute(
                    _GRANT_ONCE_SQL,
                    (_pid, _key),
                )

        # ── Third follow-up same day: Store Information was also one flat
        # key. Its route (store_info()) actually handles 3 distinct actions
        # via a hidden `action` form field — confirmed by reading the route
        # body, not guessed: default save (edit business details/AI knowledge
        # text), `upload_doc` and `delete_doc` (add/remove a document the AI
        # indexes for its own knowledge). Uploading/deleting what the AI
        # learns from is a meaningfully bigger action than editing a text
        # blurb, so it gets its own key rather than folding into "edit".
        # store.info keeps its existing meaning (view); these are additive.
        for _pid in _all_plan_ids_tagging:
            for _key in ("store.info_edit", "store.info_documents"):
                cur.execute(
                    _GRANT_ONCE_SQL,
                    (_pid, _key),
                )

        # ── Fourth follow-up same day: Settings and Leads.
        # Settings' real page (`settings()`, /settings) fans out into 6 real
        # POST routes (settings_profile/_password/_avatar/_notifications/
        # _business/_cancel_plan) confirmed by reading each — grouped into 4
        # keys: password and cancel-plan kept apart from the rest since
        # they're the two genuinely higher-stakes ones (account security,
        # and cancelling a paid plan) — everything else (profile/avatar/
        # notifications) is low-stakes personal preference, grouped together.
        # settings.account keeps its existing meaning (view).
        # (`/settings/payments` is a DIFFERENT route — already tagged
        # billing.payment_gateways in the Billing module, not touched here.)
        # Leads: `leads_page()` handles both view and create (POST) on the
        # same URL; `/leads/create-from-conversation` is the same create
        # action from a different entry point, folded into one key.
        # `/leads/<id>` (Lead Command Centre) is view-only — no new key
        # needed, covered by the existing leads.page. Actually editing a
        # lead's pipeline stage happens via /sales-pipeline/<id>/... routes,
        # already covered by the CRM module — out of scope here.
        for _pid in _all_plan_ids_tagging:
            for _key in ("settings.profile_edit", "settings.business_edit",
                         "settings.password", "settings.cancel_plan",
                         "leads.create"):
                cur.execute(
                    _GRANT_ONCE_SQL,
                    (_pid, _key),
                )

        # ══════════════════════════════════════════════════════════════════
        # tenant_roles (2026-09-19) — real, named, reusable custom roles a
        # business defines for its own team. permissions is keyed by the
        # SAME feature_key strings as PLAN_FEATURE_CATALOG (the catalog
        # above, also the /admin/modules source of truth) — user explicitly
        # chose to keep the 75 real named features as individual on/off
        # toggles rather than a generic View/Create/Modify/Delete per module,
        # after being shown that several features (Inbox's "Resolve"/"Take
        # over", Settings' "Cancel plan") don't map cleanly onto those 4
        # generic verbs. See project_team_access_control memory for the full
        # design history.
        # ══════════════════════════════════════════════════════════════════
        if not _table_exists(cur, "tenant_roles"):
            cur.execute("""
                CREATE TABLE tenant_roles (
                    id          SERIAL PRIMARY KEY,
                    tenant_id   INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                    name        VARCHAR(100) NOT NULL,
                    permissions JSONB NOT NULL DEFAULT '{}',
                    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    UNIQUE (tenant_id, name)
                )
            """)

        if not _column_exists(cur, "team_members", "role_id"):
            cur.execute(
                "ALTER TABLE team_members ADD COLUMN role_id INTEGER "
                "REFERENCES tenant_roles(id) ON DELETE SET NULL"
            )
            # Backfill EXISTING team members only (tenants that already use
            # this feature today) with a "Support Agent" role that grants
            # EXACTLY today's real behavior — full Inbox access, nothing
            # else — so when enforcement actually gets wired later, nobody's
            # access silently changes on the day this ships. New tenants
            # get their default role lazily created on first visit to the
            # Team/Roles page (_ensure_default_role() in portal_routes.py),
            # not here — no reason to pre-create an unused role for every
            # tenant in the system that has never touched Team.
            _default_support_agent_perms = (
                '{"inbox.page": true, "inbox.reply": true, '
                '"inbox.claim_release": true, "inbox.resolve": true, '
                '"inbox.takeover": true, "inbox.manage_contact": true}'
            )
            cur.execute("SELECT DISTINCT tenant_id FROM team_members")
            _tenant_ids_with_team = [r[0] for r in cur.fetchall()]
            for _tid in _tenant_ids_with_team:
                cur.execute(
                    "INSERT INTO tenant_roles (tenant_id, name, permissions) "
                    "VALUES (%s, %s, %s::jsonb) RETURNING id",
                    (_tid, "Support Agent", _default_support_agent_perms),
                )
                _role_id = cur.fetchone()[0]
                cur.execute(
                    "UPDATE team_members SET role_id=%s WHERE tenant_id=%s AND role_id IS NULL",
                    (_role_id, _tid),
                )

        # ══════════════════════════════════════════════════════════════════
        # team_members profile fields (2026-09-19, follow-up right after the
        # Roles system shipped — user tried creating a user and found the
        # form too thin). first_name/last_name mirror customers' exact
        # types (VARCHAR(100) each, confirmed by reading that table before
        # adding these, not guessed). The existing `name` column is kept
        # as-is and NOT removed — it's read in many places already (chat
        # attribution "Sent by X", avatar initials, invite emails) and is
        # set to "first_name last_name" at creation time in portal_routes.py,
        # so none of those existing call sites need to change.
        # line_manager_id is self-referential (another team_members row),
        # not free text — nullable, SET NULL on delete so removing a manager
        # never blocks or cascades into deleting their reports.
        # ══════════════════════════════════════════════════════════════════
        if not _column_exists(cur, "team_members", "first_name"):
            cur.execute("ALTER TABLE team_members ADD COLUMN first_name VARCHAR(100)")
        if not _column_exists(cur, "team_members", "last_name"):
            cur.execute("ALTER TABLE team_members ADD COLUMN last_name VARCHAR(100)")
        # department / position_title used to be added here and then dropped
        # further down on every startup — each pass left 2 dead columns
        # behind, and on 2026-10-01 team_members hit Postgres's 1600-column
        # limit, which aborted these migrations. They're gone for good now.
        if not _column_exists(cur, "team_members", "avatar_data"):
            cur.execute("ALTER TABLE team_members ADD COLUMN avatar_data TEXT")
        if not _column_exists(cur, "team_members", "line_manager_id"):
            cur.execute(
                "ALTER TABLE team_members ADD COLUMN line_manager_id INTEGER "
                "REFERENCES team_members(id) ON DELETE SET NULL"
            )

        # ══════════════════════════════════════════════════════════════════
        # Departments & Positions (2026-09-19, same-day follow-up) — user
        # correctly pointed out department/position_title were free-text
        # fields with no way to ever CREATE a department or position, so the
        # dropdown had nothing real to offer. Replaced with real, named,
        # reusable, owner-managed lists — same pattern as tenant_roles, not
        # a new pattern invented for this. Confirmed both free-text columns
        # were still empty for every real row (only 1 real team member
        # existed, department/position_title both blank) before dropping
        # them, so this is a clean replace, not a lossy migration.
        # ══════════════════════════════════════════════════════════════════
        if not _table_exists(cur, "tenant_departments"):
            cur.execute("""
                CREATE TABLE tenant_departments (
                    id         SERIAL PRIMARY KEY,
                    tenant_id  INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                    name       VARCHAR(100) NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    UNIQUE (tenant_id, name)
                )
            """)
        if not _table_exists(cur, "tenant_positions"):
            cur.execute("""
                CREATE TABLE tenant_positions (
                    id         SERIAL PRIMARY KEY,
                    tenant_id  INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                    name       VARCHAR(100) NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    UNIQUE (tenant_id, name)
                )
            """)
        if not _column_exists(cur, "team_members", "department_id"):
            cur.execute(
                "ALTER TABLE team_members ADD COLUMN department_id INTEGER "
                "REFERENCES tenant_departments(id) ON DELETE SET NULL"
            )
        if not _column_exists(cur, "team_members", "position_id"):
            cur.execute(
                "ALTER TABLE team_members ADD COLUMN position_id INTEGER "
                "REFERENCES tenant_positions(id) ON DELETE SET NULL"
            )
        # Free-text columns from the previous pass — replaced by the FK
        # columns above, confirmed empty everywhere first (see comment
        # above), safe to drop rather than leave two parallel/confusing
        # systems sitting side by side.
        if _column_exists(cur, "team_members", "department"):
            cur.execute("ALTER TABLE team_members DROP COLUMN department")
        if _column_exists(cur, "team_members", "position_title"):
            cur.execute("ALTER TABLE team_members DROP COLUMN position_title")

        # Location — staff can be in a different city/country from the
        # business itself. Country reuses the EXACT same code/name list
        # already used for billing_country in settings.html (read that
        # template first, not guessed), for a consistent dropdown across the
        # app rather than a second, different country list.
        if not _column_exists(cur, "team_members", "location_city"):
            cur.execute("ALTER TABLE team_members ADD COLUMN location_city VARCHAR(100)")
        if not _column_exists(cur, "team_members", "location_country"):
            cur.execute("ALTER TABLE team_members ADD COLUMN location_country VARCHAR(10)")

        # ── "Super User" design (2026-09-19): Team's single "team.manage" key
        # had the same flat-key problem already fixed for Inbox/Channels/
        # Store Information/Settings — split into granular keys so a
        # delegated, capped role (e.g. a "Super User" that can create team
        # members and assign roles, but can never touch Payment/Billing or
        # hold/hand out delete permissions — enforced in portal_routes.py's
        # _cap_delegated_role_permissions / _feature_catalog_for_actor /
        # _assignable_roles_for_actor) has something real to be granted.
        # team.manage itself is kept (still the plan-tier gate + base "can
        # see the Team page" grant, same pattern as inbox.page) — these are
        # additive, non-breaking, same backfill method as every prior split.
        cur.execute("SELECT id FROM plans")
        _all_plan_ids_tagging = [r[0] for r in cur.fetchall()]
        for _pid in _all_plan_ids_tagging:
            for _key in ("team.members_create", "team.members_assign_role",
                         "team.members_deactivate", "team.members_remove",
                         "team.members_channel_access", "team.roles_manage",
                         "team.roles_delete", "team.departments_manage",
                         "team.departments_delete", "team.positions_manage",
                         "team.positions_delete"):
                cur.execute(
                    _GRANT_ONCE_SQL,
                    (_pid, _key),
                )

        # ── CRM granularity split (2026-09-19): the user pointed out there
        # was no way to give a staff member "view only" — CRM's 7 keys each
        # covered an entire area (view+create+edit+delete all bundled into
        # one switch). Split into 22 real keys (view/create/edit/delete
        # where those actions genuinely exist; named actions — confirm/
        # reject a merge — where they don't, same principle already used
        # for Inbox/Team). Backfill the new keys into plan_feature_grants
        # for every plan (same non-breaking pattern as every prior split),
        # THEN — the part that matters for not silently taking access away
        # — expand every EXISTING role that has an old flat key ticked so
        # it also gets every corresponding new split key ticked. The old
        # key strings are left sitting harmlessly in the permissions JSONB
        # (same as every other superseded key in this app) — nothing reads
        # them anymore, but they're not stripped out.
        cur.execute("SELECT id FROM plans")
        _all_plan_ids_tagging = [r[0] for r in cur.fetchall()]
        _CRM_SPLIT_KEYS = (
            "crm.contacts_view", "crm.contacts_create", "crm.contacts_edit", "crm.contacts_delete",
            "crm.companies_view", "crm.companies_create", "crm.companies_edit",
            "crm.pipeline_board_view", "crm.pipeline_board_edit",
            "crm.segments_view", "crm.segments_create", "crm.segments_edit", "crm.segments_delete",
            "crm.tags_view", "crm.tags_create", "crm.tags_edit", "crm.tags_delete",
            "crm.merge_review_view", "crm.merge_review_confirm", "crm.merge_review_reject",
            "crm.pipeline_settings_view", "crm.pipeline_settings_edit",
        )
        for _pid in _all_plan_ids_tagging:
            for _key in _CRM_SPLIT_KEYS:
                cur.execute(
                    _GRANT_ONCE_SQL,
                    (_pid, _key),
                )

        _CRM_OLD_TO_NEW = {
            "crm.contacts":          ["crm.contacts_view", "crm.contacts_create", "crm.contacts_edit", "crm.contacts_delete"],
            "crm.companies":         ["crm.companies_view", "crm.companies_create", "crm.companies_edit"],
            "crm.pipeline_board":    ["crm.pipeline_board_view", "crm.pipeline_board_edit"],
            "crm.segments":          ["crm.segments_view", "crm.segments_create", "crm.segments_edit", "crm.segments_delete"],
            "crm.tags":              ["crm.tags_view", "crm.tags_create", "crm.tags_edit", "crm.tags_delete"],
            "crm.merge_review":      ["crm.merge_review_view", "crm.merge_review_confirm", "crm.merge_review_reject"],
            "crm.pipeline_settings": ["crm.pipeline_settings_view", "crm.pipeline_settings_edit"],
        }
        try:
            cur.execute("SELECT id, permissions FROM tenant_roles")
            for _role_id, _perms_raw in cur.fetchall():
                _perms = _perms_raw if isinstance(_perms_raw, dict) else (_json.loads(_perms_raw) if _perms_raw else {})
                _changed = False
                for _old_key, _new_keys in _CRM_OLD_TO_NEW.items():
                    if _perms.get(_old_key):
                        for _nk in _new_keys:
                            if not _perms.get(_nk):
                                _perms[_nk] = True
                                _changed = True
                if _changed:
                    cur.execute(
                        "UPDATE tenant_roles SET permissions=%s WHERE id=%s",
                        (_json.dumps(_perms), _role_id),
                    )
        except Exception as e:
            print("⚠️  CRM permissions granularity migration error:", e)

        # ── Ecommerce & Integrations granularity split (2026-09-19, same
        # ask as CRM above) — 7 flat keys -> 18 real ones. Companies had no
        # delete route so none was invented there; same principle applies
        # here: Orders/Customers/Woo Sync only get the split their real
        # routes support (no "create an order" or "delete a customer"
        # action exists, so no such key exists either).
        _ECOM_SPLIT_KEYS = (
            "ecom.products_view", "ecom.products_create", "ecom.products_edit", "ecom.products_delete",
            "ecom.orders_view", "ecom.orders_manage", "ecom.orders_cancel",
            "ecom.customers_view",
            "ecom.woo_sync_view", "ecom.woo_sync_delete",
            "ecom.data_sources_view", "ecom.data_sources_create", "ecom.data_sources_edit", "ecom.data_sources_delete",
            "ecom.discount_settings_view", "ecom.discount_settings_edit",
        )
        for _pid in _all_plan_ids_tagging:
            for _key in _ECOM_SPLIT_KEYS:
                cur.execute(
                    _GRANT_ONCE_SQL,
                    (_pid, _key),
                )

        _ECOM_OLD_TO_NEW = {
            "ecom.products":          ["ecom.products_view", "ecom.products_create", "ecom.products_edit", "ecom.products_delete"],
            "ecom.orders":            ["ecom.orders_view", "ecom.orders_manage", "ecom.orders_cancel"],
            "ecom.customers":         ["ecom.customers_view"],
            "ecom.woo_sync":          ["ecom.woo_sync_view", "ecom.woo_sync_delete"],
            "ecom.data_sources":      ["ecom.data_sources_view", "ecom.data_sources_create", "ecom.data_sources_edit", "ecom.data_sources_delete"],
            "ecom.discount_settings": ["ecom.discount_settings_view", "ecom.discount_settings_edit"],
        }
        try:
            cur.execute("SELECT id, permissions FROM tenant_roles")
            for _role_id, _perms_raw in cur.fetchall():
                _perms = _perms_raw if isinstance(_perms_raw, dict) else (_json.loads(_perms_raw) if _perms_raw else {})
                _changed = False
                for _old_key, _new_keys in _ECOM_OLD_TO_NEW.items():
                    if _perms.get(_old_key):
                        for _nk in _new_keys:
                            if not _perms.get(_nk):
                                _perms[_nk] = True
                                _changed = True
                if _changed:
                    cur.execute(
                        "UPDATE tenant_roles SET permissions=%s WHERE id=%s",
                        (_json.dumps(_perms), _role_id),
                    )
        except Exception as e:
            print("⚠️  Ecommerce permissions granularity migration error:", e)

        # ── Campaigns granularity split (2026-09-19, same ask) — WhatsApp
        # Campaigns' 4 real keys -> 8, Email Campaigns' 3 real keys -> 10.
        # "Send" (incl. test-sends) kept separate from create/edit for both
        # channels — sending has a real external effect (uses send quota,
        # reaches real customers) distinct from composing.
        _CAMPAIGNS_SPLIT_KEYS = (
            "campaigns_wa.all_view", "campaigns_wa.all_create", "campaigns_wa.all_send", "campaigns_wa.all_delete",
            "campaigns_wa.segments_view", "campaigns_wa.reports_view",
            "campaigns_wa.needs_review_view", "campaigns_wa.needs_review_manage",
            "campaigns_email.all_view", "campaigns_email.all_create", "campaigns_email.all_edit",
            "campaigns_email.all_send", "campaigns_email.all_delete",
            "campaigns_email.segments_view", "campaigns_email.segments_create",
            "campaigns_email.segments_edit", "campaigns_email.segments_delete",
            "campaigns_email.reports_view",
        )
        for _pid in _all_plan_ids_tagging:
            for _key in _CAMPAIGNS_SPLIT_KEYS:
                cur.execute(
                    _GRANT_ONCE_SQL,
                    (_pid, _key),
                )

        _CAMPAIGNS_OLD_TO_NEW = {
            "campaigns_wa.all":          ["campaigns_wa.all_view", "campaigns_wa.all_create", "campaigns_wa.all_send", "campaigns_wa.all_delete"],
            "campaigns_wa.segments":     ["campaigns_wa.segments_view"],
            "campaigns_wa.reports":      ["campaigns_wa.reports_view"],
            "campaigns_wa.needs_review": ["campaigns_wa.needs_review_view", "campaigns_wa.needs_review_manage"],
            "campaigns_email.all":       ["campaigns_email.all_view", "campaigns_email.all_create", "campaigns_email.all_edit", "campaigns_email.all_send", "campaigns_email.all_delete"],
            "campaigns_email.segments":  ["campaigns_email.segments_view", "campaigns_email.segments_create", "campaigns_email.segments_edit", "campaigns_email.segments_delete"],
            "campaigns_email.reports":   ["campaigns_email.reports_view"],
        }
        try:
            cur.execute("SELECT id, permissions FROM tenant_roles")
            for _role_id, _perms_raw in cur.fetchall():
                _perms = _perms_raw if isinstance(_perms_raw, dict) else (_json.loads(_perms_raw) if _perms_raw else {})
                _changed = False
                for _old_key, _new_keys in _CAMPAIGNS_OLD_TO_NEW.items():
                    if _perms.get(_old_key):
                        for _nk in _new_keys:
                            if not _perms.get(_nk):
                                _perms[_nk] = True
                                _changed = True
                if _changed:
                    cur.execute(
                        "UPDATE tenant_roles SET permissions=%s WHERE id=%s",
                        (_json.dumps(_perms), _role_id),
                    )
        except Exception as e:
            print("⚠️  Campaigns permissions granularity migration error:", e)

        # ── WooCommerce Plugin granularity split (2026-09-19, same ask).
        # `woo.cart_recovery` itself (the plan-tier gate) is untouched —
        # only the two role-permission keys built alongside it
        # (`woo.cart_recovery_settings`, `woo.cart_recovery_templates`) get
        # split, same as every module so far.
        _WOO_SPLIT_KEYS = (
            "woo.cart_recovery_view", "woo.cart_recovery_edit",
            "woo.cart_recovery_templates_view", "woo.cart_recovery_templates_edit",
            "woo.verified_specs_view", "woo.verified_specs_create", "woo.verified_specs_delete",
            "woo.chat_archive_view",
            "woo.message_templates_view", "woo.message_templates_edit",
        )
        for _pid in _all_plan_ids_tagging:
            for _key in _WOO_SPLIT_KEYS:
                cur.execute(
                    _GRANT_ONCE_SQL,
                    (_pid, _key),
                )

        _WOO_OLD_TO_NEW = {
            "woo.cart_recovery_settings":  ["woo.cart_recovery_view", "woo.cart_recovery_edit"],
            "woo.cart_recovery_templates": ["woo.cart_recovery_templates_view", "woo.cart_recovery_templates_edit"],
            "woo.verified_specs":          ["woo.verified_specs_view", "woo.verified_specs_create", "woo.verified_specs_delete"],
            "woo.chat_archive":            ["woo.chat_archive_view"],
            "woo.message_templates":       ["woo.message_templates_view", "woo.message_templates_edit"],
        }
        try:
            cur.execute("SELECT id, permissions FROM tenant_roles")
            for _role_id, _perms_raw in cur.fetchall():
                _perms = _perms_raw if isinstance(_perms_raw, dict) else (_json.loads(_perms_raw) if _perms_raw else {})
                _changed = False
                for _old_key, _new_keys in _WOO_OLD_TO_NEW.items():
                    if _perms.get(_old_key):
                        for _nk in _new_keys:
                            if not _perms.get(_nk):
                                _perms[_nk] = True
                                _changed = True
                if _changed:
                    cur.execute(
                        "UPDATE tenant_roles SET permissions=%s WHERE id=%s",
                        (_json.dumps(_perms), _role_id),
                    )
        except Exception as e:
            print("⚠️  WooCommerce permissions granularity migration error:", e)

        # ── Billing granularity split (2026-09-19, same ask) — 4 keys ->
        # 9. Payment Gateways got a 4-way split on purpose: revealing a
        # live secret key is meaningfully more sensitive than just seeing
        # a gateway is connected, so it's its own permission
        # (`_reveal_secret`), separate from viewing connection status
        # (`_view`), connecting/configuring one (`_manage`), and
        # disconnecting one (`_remove`). Nothing here was marked
        # destructive — disconnecting a gateway or removing a saved card
        # doesn't delete a business record, it's reversible.
        _BILLING_SPLIT_KEYS = (
            "billing.subscription_view", "billing.subscription_manage",
            "billing.credits_view", "billing.credits_manage",
            "billing.invoices_view",
            "billing.payment_gateways_view", "billing.payment_gateways_manage",
            "billing.payment_gateways_remove", "billing.payment_gateways_reveal_secret",
        )
        for _pid in _all_plan_ids_tagging:
            for _key in _BILLING_SPLIT_KEYS:
                cur.execute(
                    _GRANT_ONCE_SQL,
                    (_pid, _key),
                )

        _BILLING_OLD_TO_NEW = {
            "billing.subscription":     ["billing.subscription_view", "billing.subscription_manage"],
            "billing.credits":          ["billing.credits_view", "billing.credits_manage"],
            "billing.invoices":         ["billing.invoices_view"],
            "billing.payment_gateways": ["billing.payment_gateways_view", "billing.payment_gateways_manage",
                                          "billing.payment_gateways_remove", "billing.payment_gateways_reveal_secret"],
        }
        try:
            cur.execute("SELECT id, permissions FROM tenant_roles")
            for _role_id, _perms_raw in cur.fetchall():
                _perms = _perms_raw if isinstance(_perms_raw, dict) else (_json.loads(_perms_raw) if _perms_raw else {})
                _changed = False
                for _old_key, _new_keys in _BILLING_OLD_TO_NEW.items():
                    if _perms.get(_old_key):
                        for _nk in _new_keys:
                            if not _perms.get(_nk):
                                _perms[_nk] = True
                                _changed = True
                if _changed:
                    cur.execute(
                        "UPDATE tenant_roles SET permissions=%s WHERE id=%s",
                        (_json.dumps(_perms), _role_id),
                    )
        except Exception as e:
            print("⚠️  Billing permissions granularity migration error:", e)

        # ── AI Assistant granularity split (2026-09-19, same ask). The
        # role-permission use of `legacy:feat_advanced_ai` is replaced by
        # two brand-new keys (`ai.instructions_view`/`_edit`) — the legacy
        # key ITSELF is left untouched in the catalog, since it's also the
        # Admin Plan editor's toggle for whether a plan includes Custom AI
        # Instructions at all (a completely separate mechanism, reading a
        # real boolean column via `_plan_grants_feature`) — removing it
        # would have broken that, not just today's ask.
        _AI_SPLIT_KEYS = (
            "ai.instructions_view", "ai.instructions_edit",
            "ai.handoff_rules_view", "ai.handoff_rules_create", "ai.handoff_rules_edit", "ai.handoff_rules_delete",
            "ai.api_keys_view", "ai.api_keys_revoke",
            "ai.agent_profiles_view", "ai.agent_profiles_create", "ai.agent_profiles_edit", "ai.agent_profiles_delete",
        )
        for _pid in _all_plan_ids_tagging:
            for _key in _AI_SPLIT_KEYS:
                cur.execute(
                    _GRANT_ONCE_SQL,
                    (_pid, _key),
                )

        _AI_OLD_TO_NEW = {
            "legacy:feat_advanced_ai": ["ai.instructions_view", "ai.instructions_edit"],
            "ai.handoff_rules":        ["ai.handoff_rules_view", "ai.handoff_rules_create", "ai.handoff_rules_edit", "ai.handoff_rules_delete"],
            "ai.api_keys":             ["ai.api_keys_view", "ai.api_keys_revoke"],
            "ai.agent_profiles":       ["ai.agent_profiles_view", "ai.agent_profiles_create", "ai.agent_profiles_edit", "ai.agent_profiles_delete"],
        }
        try:
            cur.execute("SELECT id, permissions FROM tenant_roles")
            for _role_id, _perms_raw in cur.fetchall():
                _perms = _perms_raw if isinstance(_perms_raw, dict) else (_json.loads(_perms_raw) if _perms_raw else {})
                _changed = False
                for _old_key, _new_keys in _AI_OLD_TO_NEW.items():
                    if _perms.get(_old_key):
                        for _nk in _new_keys:
                            if not _perms.get(_nk):
                                _perms[_nk] = True
                                _changed = True
                if _changed:
                    cur.execute(
                        "UPDATE tenant_roles SET permissions=%s WHERE id=%s",
                        (_json.dumps(_perms), _role_id),
                    )
        except Exception as e:
            print("⚠️  AI Assistant permissions granularity migration error:", e)

        # ── Channels granularity split (2026-09-19, same ask) — only
        # PressOne had anything to split (Messenger has no disconnect
        # route at all, confirmed by grep, so `channels.connect_messenger`
        # stays a single key — nothing invented for an action that
        # doesn't exist). `channels.connect_pressone` -> view/manage/remove,
        # same 3-way shape as Billing's Payment Gateways.
        _CHANNELS_SPLIT_KEYS = (
            "channels.connect_pressone_view", "channels.connect_pressone_manage", "channels.connect_pressone_remove",
        )
        for _pid in _all_plan_ids_tagging:
            for _key in _CHANNELS_SPLIT_KEYS:
                cur.execute(
                    _GRANT_ONCE_SQL,
                    (_pid, _key),
                )

        try:
            cur.execute("SELECT id, permissions FROM tenant_roles")
            for _role_id, _perms_raw in cur.fetchall():
                _perms = _perms_raw if isinstance(_perms_raw, dict) else (_json.loads(_perms_raw) if _perms_raw else {})
                if _perms.get("channels.connect_pressone"):
                    _changed = False
                    for _nk in _CHANNELS_SPLIT_KEYS:
                        if not _perms.get(_nk):
                            _perms[_nk] = True
                            _changed = True
                    if _changed:
                        cur.execute(
                            "UPDATE tenant_roles SET permissions=%s WHERE id=%s",
                            (_json.dumps(_perms), _role_id),
                        )
        except Exception as e:
            print("⚠️  Channels permissions granularity migration error:", e)

        # ── Final granularity pass, 2026-09-19 — Team's remaining bundled
        # sub-actions (channel access was 3 channel types in 1 switch;
        # roles/departments/positions bundled create+edit) and Store
        # Information's `store.info_documents` (upload+delete bundled).
        # Settings' `settings.profile_edit` was checked and deliberately
        # left bundled — profile/avatar/notifications are all "edit my own
        # low-stakes account stuff" with no real view/create/delete
        # distinction to make, not an oversight.
        #
        # IMPORTANT: `TEAM_MANAGEMENT_FEATURE_KEYS` in portal_routes.py
        # (which decides what makes a role "Super User"-shaped for the
        # delegation cap) was updated to the new key names in the same
        # commit as this migration — if that set is ever out of sync with
        # a Team catalog rename, a delegated role could hold Payment/
        # delete permissions the cap was supposed to block. Checked.
        _TEAM2_SPLIT_KEYS = (
            "team.members_agent_access", "team.members_messenger_access", "team.members_webchat_access",
            "team.roles_create", "team.roles_edit",
            "team.departments_create", "team.departments_edit",
            "team.positions_create", "team.positions_edit",
        )
        for _pid in _all_plan_ids_tagging:
            for _key in _TEAM2_SPLIT_KEYS:
                cur.execute(
                    _GRANT_ONCE_SQL,
                    (_pid, _key),
                )
        _STORE_INFO_SPLIT_KEYS = ("store.info_documents_upload", "store.info_documents_delete")
        for _pid in _all_plan_ids_tagging:
            for _key in _STORE_INFO_SPLIT_KEYS:
                cur.execute(
                    _GRANT_ONCE_SQL,
                    (_pid, _key),
                )

        _TEAM2_OLD_TO_NEW = {
            "team.members_channel_access": ["team.members_agent_access", "team.members_messenger_access", "team.members_webchat_access"],
            "team.roles_manage":           ["team.roles_create", "team.roles_edit"],
            "team.departments_manage":     ["team.departments_create", "team.departments_edit"],
            "team.positions_manage":       ["team.positions_create", "team.positions_edit"],
            "store.info_documents":        ["store.info_documents_upload", "store.info_documents_delete"],
        }
        try:
            cur.execute("SELECT id, permissions FROM tenant_roles")
            for _role_id, _perms_raw in cur.fetchall():
                _perms = _perms_raw if isinstance(_perms_raw, dict) else (_json.loads(_perms_raw) if _perms_raw else {})
                _changed = False
                for _old_key, _new_keys in _TEAM2_OLD_TO_NEW.items():
                    if _perms.get(_old_key):
                        for _nk in _new_keys:
                            if not _perms.get(_nk):
                                _perms[_nk] = True
                                _changed = True
                if _changed:
                    cur.execute(
                        "UPDATE tenant_roles SET permissions=%s WHERE id=%s",
                        (_json.dumps(_perms), _role_id),
                    )
        except Exception as e:
            print("⚠️  Team/Store-Info final granularity migration error:", e)

        # ── Store Information rebuild (2026-09-21) — added a real Create and
        # Delete flow for custom Store Information entries. Before this,
        # store.info_edit only covered the 7 fixed text sections; there was
        # no "create a new entry" or "delete an entry" concept at all
        # (deletion only ever existed for uploaded documents). Anyone who
        # could already edit Store Information should be able to create/
        # delete their own custom entries too, so backfill the two new keys
        # onto every plan, then expand every existing role that already has
        # store.info_edit ticked to also get them ticked — same non-breaking
        # pattern as every prior split above.
        cur.execute("SELECT id FROM plans")
        _all_plan_ids_tagging = [r[0] for r in cur.fetchall()]
        _STORE_INFO2_SPLIT_KEYS = ("store.info_create", "store.info_delete")
        for _pid in _all_plan_ids_tagging:
            for _key in _STORE_INFO2_SPLIT_KEYS:
                cur.execute(
                    _GRANT_ONCE_SQL,
                    (_pid, _key),
                )
        try:
            cur.execute("SELECT id, permissions FROM tenant_roles")
            for _role_id, _perms_raw in cur.fetchall():
                _perms = _perms_raw if isinstance(_perms_raw, dict) else (_json.loads(_perms_raw) if _perms_raw else {})
                if _perms.get("store.info_edit"):
                    _changed = False
                    for _nk in _STORE_INFO2_SPLIT_KEYS:
                        if not _perms.get(_nk):
                            _perms[_nk] = True
                            _changed = True
                    if _changed:
                        cur.execute(
                            "UPDATE tenant_roles SET permissions=%s WHERE id=%s",
                            (_json.dumps(_perms), _role_id),
                        )
        except Exception as e:
            print("⚠️  Store Information create/delete granularity migration error:", e)

        # ── WhatsApp module enforcement (2026-09-19) — a real gap found
        # during an end-to-end verification pass: `wa.connect`/
        # `wa.handoff_reports` had real routes (connect/disconnect/delete
        # your WhatsApp number, view handoff reports) but had NEVER been
        # wired to any `_require_team_permission()` check at all, and
        # weren't in any `*_DELEGATED_ENDPOINTS` bypass set either — so
        # team members were still fully blocked by the blanket
        # before_request rule (no live security gap), but the Roles UI's
        # checkboxes for this module did nothing. Split into
        # view/manage/delete — deleting a WhatsApp connection is genuinely
        # destructive (a real `DELETE FROM wa_tenants`, distinct from
        # disconnect's reversible `active=FALSE`).
        _WHATSAPP_SPLIT_KEYS = (
            "wa.connect_view", "wa.connect_manage", "wa.connect_delete",
            "wa.handoff_reports_view",
        )
        for _pid in _all_plan_ids_tagging:
            for _key in _WHATSAPP_SPLIT_KEYS:
                cur.execute(
                    _GRANT_ONCE_SQL,
                    (_pid, _key),
                )

        _WHATSAPP_OLD_TO_NEW = {
            "wa.connect":         ["wa.connect_view", "wa.connect_manage", "wa.connect_delete"],
            "wa.handoff_reports": ["wa.handoff_reports_view"],
        }
        try:
            cur.execute("SELECT id, permissions FROM tenant_roles")
            for _role_id, _perms_raw in cur.fetchall():
                _perms = _perms_raw if isinstance(_perms_raw, dict) else (_json.loads(_perms_raw) if _perms_raw else {})
                _changed = False
                for _old_key, _new_keys in _WHATSAPP_OLD_TO_NEW.items():
                    if _perms.get(_old_key):
                        for _nk in _new_keys:
                            if not _perms.get(_nk):
                                _perms[_nk] = True
                                _changed = True
                if _changed:
                    cur.execute(
                        "UPDATE tenant_roles SET permissions=%s WHERE id=%s",
                        (_json.dumps(_perms), _role_id),
                    )
        except Exception as e:
            print("⚠️  WhatsApp module permissions migration error:", e)

        # New "Reset Password" ability for team members — added 2026-09-19
        # after the account owner found there was no way to recover a team
        # member's login if the one-time password shown at creation was
        # missed (no self-service reset exists for team members at all).
        # Brand new permission (not a split of an existing one), so only
        # needs the plan-grants backfill — no existing tenant_roles row
        # should silently gain it, unlike a genuine key split.
        for _pid in _all_plan_ids_tagging:
            cur.execute(
                _GRANT_ONCE_SQL,
                (_pid, "team.members_reset_password"),
            )

        # Sales Pipeline lead scoring rebuild (2026-09-20) — the old formula
        # scored 50 of its 100 points on Deal Value, a field the Add/Edit
        # Lead form has always labelled "(optional)" — so a lead could never
        # reach Hot without it, and almost nobody was filling it in. Replaced
        # with a scoring model built from real sales-activity signals instead
        # (see _pipeline_scored_from_sql() in portal_routes.py). Three of
        # those signals — Budget Confirmed, Decision-Maker Engaged, and a
        # stated Deadline — don't exist as data anywhere yet, so they need
        # a real place to live on the lead record.
        if _table_exists(cur, "merchant_pipeline_leads"):
            if not _column_exists(cur, "merchant_pipeline_leads", "budget_confirmed"):
                cur.execute(
                    "ALTER TABLE merchant_pipeline_leads ADD COLUMN budget_confirmed BOOLEAN NOT NULL DEFAULT FALSE"
                )
            if not _column_exists(cur, "merchant_pipeline_leads", "decision_maker_engaged"):
                cur.execute(
                    "ALTER TABLE merchant_pipeline_leads ADD COLUMN decision_maker_engaged BOOLEAN NOT NULL DEFAULT FALSE"
                )
            if not _column_exists(cur, "merchant_pipeline_leads", "deadline_date"):
                cur.execute(
                    "ALTER TABLE merchant_pipeline_leads ADD COLUMN deadline_date DATE"
                )

        # Lead → Opportunity redesign (2026-09-21, every business, not just
        # one tenant) — a Lead only enters the Sales Pipeline once a
        # salesperson actively decides it's a real opportunity ("Qualify" on
        # the Leads page). is_opportunity is that decision; it's deliberately
        # separate from qualified_date (already on this table) — checked live
        # first and found qualified_date is blank on every real lead already
        # sitting at Qualified-or-later, so reusing it would have wrongly
        # hidden them the moment this shipped. Backfilled true for every such
        # lead, on every tenant, so nothing already in progress disappears.
        if _table_exists(cur, "merchant_pipeline_leads"):
            if not _column_exists(cur, "merchant_pipeline_leads", "is_opportunity"):
                cur.execute(
                    "ALTER TABLE merchant_pipeline_leads ADD COLUMN is_opportunity BOOLEAN NOT NULL DEFAULT FALSE"
                )
            if not _column_exists(cur, "merchant_pipeline_leads", "opportunity_at"):
                cur.execute(
                    "ALTER TABLE merchant_pipeline_leads ADD COLUMN opportunity_at TIMESTAMPTZ"
                )
            cur.execute("""
                UPDATE merchant_pipeline_leads
                   SET is_opportunity = TRUE,
                       opportunity_at = COALESCE(opportunity_at, updated_at, created_at)
                 WHERE is_opportunity = FALSE
                   AND stage IN ('qualified','proposal_sent','negotiating','won')
            """)

        # ── PhiXtra Connect plan (2026-09-25) ────────────────────────────
        # The free, no-AI plan every WhatsApp merchant starts on and falls back
        # to when the 2-week AI trial ends unpaid. Built from the Free plan's
        # columns + grants minus every AI key and the Ecommerce pages (those
        # are for WooCommerce merchants). Free itself becomes the
        # WooCommerce-only fallback (WooCommerce trials still end there).
        # Seeded once — deleting it later won't bring it back.
        _seed_plans_once(cur, ["connect"], """
            INSERT INTO plans
                (slug, name, price_ngn, price_usd, ai_messages_limit, ai_agents_limit,
                 broadcasts_limit, products_limit, data_sources_limit,
                 feat_crm, feat_advanced_ai, feat_integrations, feat_broadcasts,
                 feat_full_reports, feat_multi_agents, overage_per_msg_ngn,
                 overage_per_msg_usd, is_active, sort_order, annual_discount_pct,
                 feat_visual_match, feat_fw_checkout, feat_email_campaigns,
                 staff_limit, channel_mode, is_custom)
            SELECT 'connect', 'PhiXtra Connect', 0, 0, 0, ai_agents_limit,
                   broadcasts_limit, products_limit, data_sources_limit,
                   feat_crm, FALSE, feat_integrations, TRUE,
                   feat_full_reports, feat_multi_agents, 0, 0, TRUE, -1,
                   annual_discount_pct, FALSE, feat_fw_checkout, feat_email_campaigns,
                   1, 'whatsapp', FALSE
              FROM plans WHERE slug='free'
            ON CONFLICT (slug) DO NOTHING;

            INSERT INTO plan_feature_grants (plan_id, feature_key)
            SELECT (SELECT id FROM plans WHERE slug='connect'), g.feature_key
              FROM plan_feature_grants g
             WHERE g.plan_id = (SELECT id FROM plans WHERE slug='free')
               AND g.feature_key NOT LIKE 'ai.%'
               AND (g.feature_key NOT LIKE 'woo.%'
                    OR g.feature_key IN ('woo.message_templates_view', 'woo.message_templates_edit'))
               AND g.feature_key NOT LIKE 'ecom.%'
               AND g.feature_key NOT IN ('reports.usage', 'inbox.resolve', 'inbox.takeover',
                                         'dashboard.handoff_handled', 'wa.handoff_reports_view')
            ON CONFLICT DO NOTHING;

            UPDATE plans SET channel_mode='woocommerce' WHERE slug='free';
        """)

        # Trial reminder emails (3 days left / ends today / ended) — one of
        # each per business, so a restart or re-run never double-sends.
        for _col in ("trial_reminder_3d_at", "trial_reminder_0d_at", "trial_ended_email_at"):
            if not _column_exists(cur, "tenants", _col):
                cur.execute(f"ALTER TABLE tenants ADD COLUMN {_col} TIMESTAMPTZ")

        # ── Website sign-ups (2026-10-05) ────────────────────────────────────
        # signup_channel = 'whatsapp' | 'website' | 'both' for businesses on
        # the free-start + 2-week-trial system; NULL = older website businesses.
        if not _column_exists(cur, "tenants", "signup_channel"):
            cur.execute("ALTER TABLE tenants ADD COLUMN signup_channel VARCHAR(10)")
        # What the website is built on: wordpress | shopify | wix | squarespace | other
        if not _column_exists(cur, "tenants", "website_platform"):
            cur.execute("ALTER TABLE tenants ADD COLUMN website_platform VARCHAR(20)")
        # Setup checklist (phase 3): when the automatic website check started,
        # and when the PhiXtra chat box was first found on the website.
        for _col in ("website_autocheck_at", "chatbox_seen_at"):
            if not _column_exists(cur, "tenants", _col):
                cur.execute(f"ALTER TABLE tenants ADD COLUMN {_col} TIMESTAMPTZ")
        # Paste-in chat box (phase 4): one public website key per business.
        # Public on purpose (it sits in the page's code); the AI service only
        # answers it from the business's own website address.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS site_widget_keys (
                tenant_id  INTEGER PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
                site_key   VARCHAR(64) UNIQUE NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
        # One-click "Connect to PhiXtra" in the WordPress plugin (2026-10-18):
        # a logged-in owner approves, the plugin swaps the one-time code for the
        # API key server to server. Only the code's hash is kept; 10 minutes, once.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS wp_connect_codes (
                code_hash  VARCHAR(64) PRIMARY KEY,
                tenant_id  INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                site_host  VARCHAR(255) NOT NULL,
                created_by VARCHAR(255),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                used_at    TIMESTAMPTZ
            )""")

        # Website-only plans, seeded once and switched OFF until go-live (the
        # admin switches them on in the Plan editor). Prices/limits from the
        # website pricing page; features = the matching Dual Agent plan minus
        # WhatsApp and WhatsApp Campaigns, plus product list upload on every
        # plan. Website Free = PhiXtra Connect's features minus WhatsApp, plus
        # Store Information + Connect Website + the API key page, AI off.
        _seed_plans_once(cur, ["web_free", "web_startup", "web_business", "web_enterprise"], """
            INSERT INTO plans
                (slug, name, price_ngn, price_usd, ai_messages_limit, ai_agents_limit,
                 broadcasts_limit, products_limit, data_sources_limit,
                 feat_crm, feat_advanced_ai, feat_integrations, feat_broadcasts,
                 feat_full_reports, feat_multi_agents, overage_per_msg_ngn,
                 overage_per_msg_usd, is_active, sort_order, annual_discount_pct,
                 feat_visual_match, feat_fw_checkout, feat_email_campaigns,
                 staff_limit, channel_mode, is_custom, ai_designs_limit, allow_own_ai_key)
            SELECT 'web_free', 'Website Free', 0, 0, 0, ai_agents_limit,
                   0, products_limit, data_sources_limit,
                   feat_crm, FALSE, feat_integrations, FALSE,
                   feat_full_reports, feat_multi_agents, 0, 0, FALSE, -1,
                   0, FALSE, FALSE, feat_email_campaigns,
                   1, 'woocommerce', FALSE, ai_designs_limit, allow_own_ai_key
              FROM plans WHERE slug='connect'
            ON CONFLICT (slug) DO NOTHING;

            INSERT INTO plans
                (slug, name, price_ngn, price_usd, ai_messages_limit, ai_agents_limit,
                 broadcasts_limit, products_limit, data_sources_limit,
                 feat_crm, feat_advanced_ai, feat_integrations, feat_broadcasts,
                 feat_full_reports, feat_multi_agents, overage_per_msg_ngn,
                 overage_per_msg_usd, is_active, sort_order, annual_discount_pct,
                 feat_visual_match, feat_fw_checkout, feat_email_campaigns,
                 staff_limit, channel_mode, is_custom, ai_designs_limit, allow_own_ai_key)
            SELECT v.slug, v.name, v.ngn, v.gbp, v.msgs, v.agents,
                   0, d.products_limit, d.data_sources_limit,
                   d.feat_crm, d.feat_advanced_ai, d.feat_integrations, FALSE,
                   d.feat_full_reports, d.feat_multi_agents, d.overage_per_msg_ngn,
                   d.overage_per_msg_usd, FALSE, v.sort, d.annual_discount_pct,
                   d.feat_visual_match, FALSE, d.feat_email_campaigns,
                   d.staff_limit, 'woocommerce', FALSE, d.ai_designs_limit, d.allow_own_ai_key
              FROM (VALUES ('web_startup',    'Startup — Website',     45000,  39.00,  2000,  1, 21, 'startup_dual'),
                           ('web_business',   'Business — Website',   150000, 129.00, 10000,  3, 22, 'business_dual'),
                           ('web_enterprise', 'Enterprise — Website', 450000, 379.00, 50000, 10, 23, 'enterprise_dual'))
                   AS v(slug, name, ngn, gbp, msgs, agents, sort, dual)
              JOIN plans d ON d.slug = v.dual
            ON CONFLICT (slug) DO NOTHING;

            INSERT INTO plan_feature_grants (plan_id, feature_key)
            SELECT w.id, g.feature_key
              FROM (VALUES ('web_startup', 'startup_dual'), ('web_business', 'business_dual'),
                           ('web_enterprise', 'enterprise_dual')) AS m(web, dual)
              JOIN plans w ON w.slug = m.web
              JOIN plans d ON d.slug = m.dual
              JOIN plan_feature_grants g ON g.plan_id = d.id
             WHERE g.feature_key NOT LIKE 'wa.%'
               AND g.feature_key NOT LIKE 'campaigns_wa.%'
               AND g.feature_key NOT LIKE 'woo.message_templates_%'
            ON CONFLICT DO NOTHING;

            INSERT INTO plan_feature_grants (plan_id, feature_key)
            SELECT w.id, g.feature_key
              FROM plans w
              JOIN plans c ON c.slug = 'connect'
              JOIN plan_feature_grants g ON g.plan_id = c.id
             WHERE w.slug = 'web_free'
               AND g.feature_key NOT LIKE 'wa.%'
               AND g.feature_key NOT LIKE 'campaigns_wa.%'
               AND g.feature_key NOT LIKE 'woo.message_templates_%'
            ON CONFLICT DO NOTHING;

            INSERT INTO plan_feature_grants (plan_id, feature_key)
            SELECT w.id, k.key
              FROM plans w
              CROSS JOIN (VALUES ('store.info'), ('store.info_create'), ('store.info_edit'),
                                 ('store.info_delete'), ('store.info_documents_upload'),
                                 ('store.info_documents_delete'), ('store.website_connect'),
                                 ('ai.api_keys_view')) AS k(key)
             WHERE w.slug = 'web_free'
            ON CONFLICT DO NOTHING;

            INSERT INTO plan_feature_grants (plan_id, feature_key)
            SELECT w.id, k.key
              FROM plans w
              CROSS JOIN (VALUES ('ecom.data_sources_view'), ('ecom.data_sources_create')) AS k(key)
             WHERE w.slug IN ('web_free', 'web_startup', 'web_business', 'web_enterprise')
            ON CONFLICT DO NOTHING;
        """)

        # ── Staff chat alerts (2026-09-25): per-team-member alert settings and
        # the per-chat alert log the WhatsApp gateway's reminder sweep reads.
        for _col, _typ in (("alert_enabled", "BOOLEAN NOT NULL DEFAULT FALSE"),
                           ("alert_reminder", "BOOLEAN NOT NULL DEFAULT TRUE"),
                           ("alert_phone", "VARCHAR(32)")):
            if not _column_exists(cur, "team_members", _col):
                cur.execute(f"ALTER TABLE team_members ADD COLUMN {_col} {_typ}")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS chat_alerts (
                id               BIGSERIAL PRIMARY KEY,
                tenant_id        INTEGER NOT NULL,
                channel          VARCHAR(20) NOT NULL DEFAULT 'whatsapp',
                chat_key         VARCHAR(128) NOT NULL,
                phone_number_id  VARCHAR(64),
                reason           VARCHAR(20) NOT NULL,
                customer_label   TEXT,
                preview          TEXT,
                recipients       JSONB NOT NULL DEFAULT '[]',
                first_alert_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                reminder_sent_at TIMESTAMPTZ,
                replied_at       TIMESTAMPTZ
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS chat_alerts_open_idx ON chat_alerts (tenant_id, channel, chat_key, first_alert_at)")

        # "Fix this answer" (2026-10-03): which AI reply a correction came
        # from. The correction itself is a Store Information entry
        # (documents id store_info-<tenant>-fix-…), so the AI finds it.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ai_corrections (
                id             SERIAL PRIMARY KEY,
                tenant_id      INTEGER NOT NULL,
                doc_id         VARCHAR(120) NOT NULL,
                channel        VARCHAR(10) NOT NULL,
                conv_key       TEXT NOT NULL,
                source_ref     VARCHAR(40),
                question       TEXT,
                wrong_answer   TEXT,
                created_by     VARCHAR(160),
                created_label  VARCHAR(160),
                created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS ai_corrections_conv_idx ON ai_corrections (tenant_id, conv_key)")

        # Connect Website (2026-10-03): a business's own website, read by
        # website_reader.py into documents (type 'page', id site-<tenant>-…).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS website_sources (
                tenant_id      INTEGER PRIMARY KEY,
                url            TEXT NOT NULL,
                frequency      VARCHAR(10) NOT NULL DEFAULT 'weekly',
                status         VARCHAR(12) NOT NULL DEFAULT 'pending',
                status_detail  TEXT,
                pages_read     INTEGER NOT NULL DEFAULT 0,
                started_at     TIMESTAMPTZ,
                last_read_at   TIMESTAMPTZ,
                next_read_at   TIMESTAMPTZ,
                created_by     VARCHAR(160),
                created_label  VARCHAR(160),
                created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS website_pages (
                id             SERIAL PRIMARY KEY,
                tenant_id      INTEGER NOT NULL,
                url            TEXT NOT NULL,
                title          TEXT,
                doc_id         VARCHAR(80),
                status         VARCHAR(12) NOT NULL,
                skip_reason    TEXT,
                last_read_at   TIMESTAMPTZ,
                UNIQUE (tenant_id, url)
            )""")

        # Connect Website v2 (2026-10-03): Connect only checks the website can
        # be reached; reading starts from Sync Website. 'connected' = checked,
        # never read. 'manual' = read only when Sync now is clicked.
        cur.execute("ALTER TABLE website_sources ALTER COLUMN frequency SET DEFAULT 'manual'")
        cur.execute("ALTER TABLE website_sources ADD COLUMN IF NOT EXISTS site_title TEXT")
        cur.execute("ALTER TABLE website_sources ADD COLUMN IF NOT EXISTS pages_found INTEGER")
        # Sync Website progress bar (17 Dec 2026): step, about how many pages, page being read, finish time
        for _col, _typ in (("stage", "VARCHAR(12)"), ("pages_expected", "INTEGER"),
                           ("now_reading", "TEXT"), ("finished_at", "TIMESTAMPTZ")):
            cur.execute(f"ALTER TABLE website_sources ADD COLUMN IF NOT EXISTS {_col} {_typ}")
        # The business can let Sync website read its product pages too (2026-10-18),
        # for websites without a shop plugin or product list. Off by default.
        if not _column_exists(cur, "website_sources", "read_products"):
            cur.execute("ALTER TABLE website_sources ADD COLUMN read_products BOOLEAN NOT NULL DEFAULT FALSE")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS website_connect_attempts (
                id             SERIAL PRIMARY KEY,
                tenant_id      INTEGER NOT NULL,
                url            TEXT NOT NULL,
                ok             BOOLEAN NOT NULL,
                reason         TEXT,
                detail         TEXT,
                http_status    INTEGER,
                created_by     VARCHAR(160),
                created_label  VARCHAR(160),
                created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS website_connect_attempts_t_idx ON website_connect_attempts (tenant_id, created_at DESC)")
        # Automatic re-reading (daily/weekly/monthly) = paid plans only; the
        # Plan editor tick decides from here on (granted once, never again).
        cur.execute("""SELECT id FROM plans WHERE COALESCE(price_ngn, 0) > 0 OR COALESCE(is_custom, FALSE)""")
        for (pid,) in cur.fetchall():
            cur.execute(_GRANT_ONCE_SQL, (pid, "store.website_schedule"))
        cur.execute("INSERT INTO feature_catalog_seen (feature_key) VALUES ('store.website_schedule') ON CONFLICT DO NOTHING")
        # Connect Website itself = website plans only (Dual Agent, WooCommerce,
        # Custom). WhatsApp-only plans are for businesses that don't connect a
        # website (user, 2026-10-03). Granted once; the Plan editor decides after.
        cur.execute("""SELECT id FROM plans WHERE channel_mode IN ('dual', 'both', 'woocommerce')
                       OR COALESCE(is_custom, FALSE)""")
        for (pid,) in cur.fetchall():
            cur.execute(_GRANT_ONCE_SQL, (pid, "store.website_connect"))
        cur.execute("INSERT INTO feature_catalog_seen (feature_key) VALUES ('store.website_connect') ON CONFLICT DO NOTHING")

        # ── Email outreach (2026-10-08): designed emails, saved templates,
        # name filling, opens/clicks/replies on the lead's history. ──
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_brand_settings (
                tenant_id      INTEGER PRIMARY KEY,
                logo_url       TEXT,
                brand_color    VARCHAR(9),
                footer_address TEXT,
                footer_note    TEXT,
                signoff        TEXT,
                updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_templates (
                id           BIGSERIAL PRIMARY KEY,
                tenant_id    INTEGER      NOT NULL,
                name         VARCHAR(255) NOT NULL,
                fields       JSONB        NOT NULL DEFAULT '{}'::jsonb,
                created_by   VARCHAR(160),
                created_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                updated_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW()
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS email_templates_t_idx ON email_templates (tenant_id, name)")
        for _col, _type in (("reply_to", "VARCHAR(255)"), ("fields", "JSONB"), ("track", "BOOLEAN")):
            if not _column_exists(cur, "email_campaigns", _col):
                cur.execute(f"ALTER TABLE email_campaigns ADD COLUMN {_col} {_type}")
        for _col, _type in (("lead_id", "BIGINT"), ("contact_id", "BIGINT"), ("token", "VARCHAR(40)"),
                            ("opened_at", "TIMESTAMPTZ"), ("open_count", "INTEGER NOT NULL DEFAULT 0"),
                            ("clicked_at", "TIMESTAMPTZ"), ("click_count", "INTEGER NOT NULL DEFAULT 0"),
                            ("replied_at", "TIMESTAMPTZ")):
            if not _column_exists(cur, "email_campaign_recipients", _col):
                cur.execute(f"ALTER TABLE email_campaign_recipients ADD COLUMN {_col} {_type}")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS ecr_token_idx ON email_campaign_recipients (token) WHERE token IS NOT NULL")
        cur.execute("CREATE INDEX IF NOT EXISTS ecr_lead_idx ON email_campaign_recipients (lead_id) WHERE lead_id IS NOT NULL")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_events (
                id           BIGSERIAL PRIMARY KEY,
                tenant_id    INTEGER      NOT NULL,
                campaign_id  BIGINT,
                recipient_id BIGINT,
                lead_id      BIGINT,
                contact_id   BIGINT,
                email        VARCHAR(255),
                kind         VARCHAR(20)  NOT NULL,
                detail       TEXT,
                actor        VARCHAR(160),
                created_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW()
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS email_events_lead_idx ON email_events (lead_id, created_at DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS email_events_contact_idx ON email_events (contact_id, created_at DESC)")
        # Tracking + CRM history = plans that already have Email Campaigns
        # (user 2026-10-08: "Pro and above"); the Plan editor decides after.
        cur.execute("SELECT id FROM plans WHERE COALESCE(feat_email_campaigns, FALSE)")
        for (pid,) in cur.fetchall():
            cur.execute(_GRANT_ONCE_SQL, (pid, "campaigns_email.tracking"))
        cur.execute("INSERT INTO feature_catalog_seen (feature_key) VALUES ('campaigns_email.tracking') ON CONFLICT DO NOTHING")

        # ── Email sequences (2026-10-08): a run of saved emails sent days
        # apart, each step automatic or sent by hand; stops on reply,
        # unsubscribe or a closed lead. Each step has its own email_campaigns
        # row (status 'sequence') so tracking, reports and lead history work
        # unchanged. ──
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_sequences (
                id          BIGSERIAL PRIMARY KEY,
                tenant_id   INTEGER      NOT NULL,
                name        VARCHAR(255) NOT NULL,
                status      VARCHAR(20)  NOT NULL DEFAULT 'paused',
                reply_to    VARCHAR(255),
                created_by  VARCHAR(160),
                created_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                updated_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW()
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS email_sequences_t_idx ON email_sequences (tenant_id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_sequence_steps (
                id           BIGSERIAL PRIMARY KEY,
                sequence_id  BIGINT       NOT NULL REFERENCES email_sequences(id) ON DELETE CASCADE,
                position     INTEGER      NOT NULL,
                template_id  BIGINT,
                wait_days    INTEGER      NOT NULL DEFAULT 0,
                send_mode    VARCHAR(10)  NOT NULL DEFAULT 'auto',
                campaign_id  BIGINT
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS email_sequence_steps_s_idx ON email_sequence_steps (sequence_id, position)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_sequence_people (
                id           BIGSERIAL PRIMARY KEY,
                tenant_id    INTEGER      NOT NULL,
                sequence_id  BIGINT       NOT NULL REFERENCES email_sequences(id) ON DELETE CASCADE,
                email        VARCHAR(255) NOT NULL,
                lead_id      BIGINT,
                contact_id   BIGINT,
                steps_sent   INTEGER      NOT NULL DEFAULT 0,
                next_due_at  TIMESTAMPTZ,
                status       VARCHAR(20)  NOT NULL DEFAULT 'active',
                stop_reason  TEXT,
                added_by     VARCHAR(160),
                added_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                last_sent_at TIMESTAMPTZ,
                watch_from   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                updated_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW()
            )""")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS esp_seq_email_idx ON email_sequence_people (sequence_id, lower(email))")
        cur.execute("CREATE INDEX IF NOT EXISTS esp_due_idx ON email_sequence_people (status, next_due_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS esp_lead_idx ON email_sequence_people (lead_id) WHERE lead_id IS NOT NULL")
        if not _column_exists(cur, "email_campaigns", "sequence_id"):
            cur.execute("ALTER TABLE email_campaigns ADD COLUMN sequence_id BIGINT")
        # "Send as" (2026-10-20): a sequence can go out from one team
        # member's own address on the business's sending domain.
        for _col in ("from_name", "from_email"):
            if not _column_exists(cur, "email_sequences", _col):
                cur.execute("SET LOCAL lock_timeout = '3s'")
                cur.execute(f"ALTER TABLE email_sequences ADD COLUMN {_col} VARCHAR(255)")
        # Sending schedule (2026-10-20): start date, new people per day,
        # sending hours/days, time zone — see _seq_schedule().
        if not _column_exists(cur, "email_sequences", "schedule"):
            cur.execute("SET LOCAL lock_timeout = '3s'")
            cur.execute("ALTER TABLE email_sequences ADD COLUMN schedule JSONB")
        # Same plans as tracking (approved 2026-10-08: tracking, sequences and
        # mailbox on Pro and above); the Plan editor decides after.
        _seq_keys = ("campaigns_email.sequences_view", "campaigns_email.sequences_create",
                     "campaigns_email.sequences_edit", "campaigns_email.sequences_send",
                     "campaigns_email.sequences_delete")
        cur.execute("SELECT id FROM plans WHERE COALESCE(feat_email_campaigns, FALSE)")
        for (pid,) in cur.fetchall():
            for _k in _seq_keys:
                cur.execute(_GRANT_ONCE_SQL, (pid, _k))
        for _k in _seq_keys:
            cur.execute("INSERT INTO feature_catalog_seen (feature_key) VALUES (%s) ON CONFLICT DO NOTHING", (_k,))

        # ── Saved Emails access (2026-10-08): staff see the saved emails they
        # saved plus ones the owner / IT shared with them; "See all saved
        # emails" (campaigns_email.saved_see_all) opens them all. Old rows
        # (no key) count as the business's own: only see-all can see them. ──
        cur.execute("ALTER TABLE email_templates ADD COLUMN IF NOT EXISTS created_by_key VARCHAR(40)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_template_shares (
                template_id    BIGINT       NOT NULL REFERENCES email_templates(id) ON DELETE CASCADE,
                team_member_id INTEGER      NOT NULL,
                shared_by      VARCHAR(160),
                created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                PRIMARY KEY (template_id, team_member_id)
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS ets_member_idx ON email_template_shares (team_member_id)")
        cur.execute("SELECT id FROM plans WHERE COALESCE(feat_email_campaigns, FALSE)")
        for (pid,) in cur.fetchall():
            cur.execute(_GRANT_ONCE_SQL, (pid, "campaigns_email.saved_see_all"))
        cur.execute("INSERT INTO feature_catalog_seen (feature_key) VALUES ('campaigns_email.saved_see_all') ON CONFLICT DO NOTHING")

        # ── Write with AI (2026-10-08): drafts the AI wrote on New Email.
        # Uses the AI designs balance (ai_design_usage, actions email_draft /
        # email_rewrite). The Roles tick starts ON for roles that can already
        # create emails (approved: "a tick so you can turn it off"). ──
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_ai_drafts (
                id             BIGSERIAL PRIMARY KEY,
                tenant_id      INTEGER      NOT NULL,
                created_by_key VARCHAR(40),
                brief          TEXT,
                kind           VARCHAR(30),
                tone           VARCHAR(30),
                result         JSONB,
                rewrites_used  INTEGER      NOT NULL DEFAULT 0,
                created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                updated_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW()
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS email_ai_drafts_t_idx ON email_ai_drafts (tenant_id, created_at DESC)")
        cur.execute("SELECT id FROM plans WHERE COALESCE(feat_email_campaigns, FALSE)")
        for (pid,) in cur.fetchall():
            cur.execute(_GRANT_ONCE_SQL, (pid, "campaigns_email.ai_write"))
        cur.execute("INSERT INTO feature_catalog_seen (feature_key) VALUES ('campaigns_email.ai_write') ON CONFLICT DO NOTHING")
        cur.execute("CREATE TABLE IF NOT EXISTS role_key_backfill_seen (feature_key TEXT PRIMARY KEY)")
        cur.execute("SELECT 1 FROM role_key_backfill_seen WHERE feature_key='campaigns_email.ai_write'")
        if not cur.fetchone():
            cur.execute("""UPDATE tenant_roles SET permissions = permissions || jsonb_build_object('campaigns_email.ai_write', true)
                           WHERE (permissions->>'campaigns_email.all_create') = 'true'""")
            cur.execute("INSERT INTO role_key_backfill_seen (feature_key) VALUES ('campaigns_email.ai_write')")

        # ── Outlook reply tracking (2026-10-09): each staff member connects
        # their OWN Microsoft 365 mailbox (Integration page); every 2 minutes
        # replies from people the business emailed land on the lead. Only
        # matching replies are stored (email_replies); other mail never is.
        # Plans: the email plans (same as tracking). No role auto-ticked. ──
        cur.execute("""
            CREATE TABLE IF NOT EXISTS mailbox_connections (
                id                BIGSERIAL PRIMARY KEY,
                tenant_id         INTEGER      NOT NULL,
                owner_key         VARCHAR(40)  NOT NULL,
                owner_label       VARCHAR(160),
                provider          VARCHAR(20)  NOT NULL DEFAULT 'microsoft',
                email             VARCHAR(255),
                display_name      VARCHAR(160),
                provider_user_id  VARCHAR(80),
                refresh_token_enc TEXT,
                access_token_enc  TEXT,
                access_expires_at TIMESTAMPTZ,
                watermark         TIMESTAMPTZ,
                status            VARCHAR(20)  NOT NULL DEFAULT 'active',
                last_error        TEXT,
                last_checked_at   TIMESTAMPTZ,
                next_check_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                replies_found     INTEGER      NOT NULL DEFAULT 0,
                connected_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                updated_at        TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                UNIQUE (tenant_id, owner_key, provider)
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS mailbox_connections_due_idx ON mailbox_connections (next_check_at) WHERE status='active'")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_replies (
                id           BIGSERIAL PRIMARY KEY,
                tenant_id    INTEGER      NOT NULL,
                mailbox_id   BIGINT       NOT NULL,
                message_id   VARCHAR(255) NOT NULL,
                event_id     BIGINT,
                campaign_id  BIGINT,
                recipient_id BIGINT,
                lead_id      BIGINT,
                contact_id   BIGINT,
                from_email   VARCHAR(255),
                subject      TEXT,
                snippet      TEXT,
                web_link     TEXT,
                received_at  TIMESTAMPTZ,
                created_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                UNIQUE (mailbox_id, message_id)
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS email_replies_event_idx ON email_replies (event_id)")
        # Emails a person sends from their connected Outlook to a Sales
        # Pipeline deal (2026-10-28): one row per message per deal, and each
        # person's own "follow-up after N days" for those emails. New tables only.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS mailbox_sent_emails (
                id          BIGSERIAL PRIMARY KEY,
                tenant_id   INTEGER      NOT NULL,
                mailbox_id  BIGINT       NOT NULL,
                message_id  VARCHAR(255) NOT NULL,
                lead_id     BIGINT       NOT NULL,
                event_id    BIGINT,
                to_email    VARCHAR(255),
                subject     TEXT,
                snippet     TEXT,
                web_link    TEXT,
                sent_at     TIMESTAMPTZ,
                followup_due DATE,
                created_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                UNIQUE (mailbox_id, message_id, lead_id)
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS mailbox_sent_emails_event_idx ON mailbox_sent_emails (event_id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS mailbox_followup_days (
                tenant_id   INTEGER     NOT NULL,
                owner_key   VARCHAR(40) NOT NULL,
                days        INTEGER     NOT NULL,
                updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (tenant_id, owner_key)
            )""")
        cur.execute("CREATE TABLE IF NOT EXISTS system_notices_sent (notice_key TEXT PRIMARY KEY, sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW())")
        cur.execute("SELECT id FROM plans WHERE COALESCE(feat_email_campaigns, FALSE)")
        for (pid,) in cur.fetchall():
            cur.execute(_GRANT_ONCE_SQL, (pid, "campaigns_email.mailbox_connect"))
        cur.execute("INSERT INTO feature_catalog_seen (feature_key) VALUES ('campaigns_email.mailbox_connect') ON CONFLICT DO NOTHING")

        # ── Microsoft Bookings (2026-10-18, bookings_routes.py): a business
        # connects its Bookings page; demos booked there land on the lead.
        # Plans: the same as Outlook reply tracking. No role auto-ticked. ──
        cur.execute("""
            CREATE TABLE IF NOT EXISTS booking_connections (
                id                BIGSERIAL PRIMARY KEY,
                tenant_id         INTEGER      NOT NULL UNIQUE,
                owner_key         VARCHAR(40),
                owner_label       VARCHAR(160),
                email             VARCHAR(255),
                provider_user_id  VARCHAR(80),
                refresh_token_enc TEXT,
                access_token_enc  TEXT,
                access_expires_at TIMESTAMPTZ,
                business_id       VARCHAR(255),
                business_name     VARCHAR(255),
                businesses        JSONB,
                status            VARCHAR(20)  NOT NULL DEFAULT 'active',
                last_error        TEXT,
                last_checked_at   TIMESTAMPTZ,
                next_check_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                found_count       INTEGER      NOT NULL DEFAULT 0,
                connected_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                updated_at        TIMESTAMPTZ  NOT NULL DEFAULT NOW()
            )""")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS booking_appointments (
                id             BIGSERIAL PRIMARY KEY,
                tenant_id      INTEGER      NOT NULL,
                connection_id  BIGINT,
                business_id    VARCHAR(255),
                appointment_id VARCHAR(255) NOT NULL,
                customer_name  VARCHAR(200),
                email          VARCHAR(255),
                phone          VARCHAR(60),
                notes          TEXT,
                service_name   VARCHAR(200),
                start_at       TIMESTAMPTZ  NOT NULL,
                end_at         TIMESTAMPTZ,
                moved_from     TIMESTAMPTZ,
                join_url       TEXT,
                booked_at      TIMESTAMPTZ,
                lead_id        BIGINT,
                created_lead   BOOLEAN      NOT NULL DEFAULT FALSE,
                status         VARCHAR(16)  NOT NULL DEFAULT 'booked',
                marked_by      VARCHAR(160),
                cancelled_at   TIMESTAMPTZ,
                first_seen_at  TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                updated_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                UNIQUE (tenant_id, appointment_id)
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS booking_appointments_lead_idx ON booking_appointments (tenant_id, lead_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS booking_appointments_email_idx ON booking_appointments (tenant_id, lower(email))")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS booking_events (
                id             BIGSERIAL PRIMARY KEY,
                tenant_id      INTEGER      NOT NULL,
                appointment_id BIGINT,
                lead_id        BIGINT,
                kind           VARCHAR(20)  NOT NULL,
                detail         TEXT,
                actor          VARCHAR(160),
                created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW()
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS booking_events_lead_idx ON booking_events (tenant_id, lead_id)")
        cur.execute("SELECT id FROM plans WHERE COALESCE(feat_email_campaigns, FALSE)")
        for (pid,) in cur.fetchall():
            cur.execute(_GRANT_ONCE_SQL, (pid, "crm.bookings_connect"))
        cur.execute("INSERT INTO feature_catalog_seen (feature_key) VALUES ('crm.bookings_connect') ON CONFLICT DO NOTHING")

        # ── Demo alerts + outcomes + Demos page (2026-10-22) ─────────────────
        # demo_alert_log: every alert sent once (gateway demo_alerts.py).
        # demo_outcomes: "How did it go?" on the lead page, with the next step.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS demo_alert_log (
                id         BIGSERIAL PRIMARY KEY,
                tenant_id  INTEGER      NOT NULL,
                kind       VARCHAR(20)  NOT NULL,
                ref        VARCHAR(80)  NOT NULL,
                created_at TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                UNIQUE (kind, ref)
            )""")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS demo_outcomes (
                appointment_id BIGINT       PRIMARY KEY,
                tenant_id      INTEGER      NOT NULL,
                lead_id        BIGINT,
                outcome        VARCHAR(20)  NOT NULL,
                next_step      VARCHAR(300),
                next_date      DATE,
                note           TEXT,
                stage_from     VARCHAR(30),
                stage_to       VARCHAR(30),
                marked_by      VARCHAR(160),
                created_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW()
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS demo_outcomes_tenant_idx ON demo_outcomes (tenant_id, next_date)")
        cur.execute("SELECT id FROM plans WHERE COALESCE(feat_email_campaigns, FALSE)")
        for (pid,) in cur.fetchall():
            for k in ("crm.demos_view", "crm.demos_all"):
                cur.execute(_GRANT_ONCE_SQL, (pid, k))
        cur.execute("INSERT INTO feature_catalog_seen (feature_key) VALUES ('crm.demos_view'), ('crm.demos_all') ON CONFLICT DO NOTHING")

        # ── Daily Targets (2026-10-24, daily_targets.py) ─────────────────────
        # One target per person per start day; every plan with Leads gets the
        # three CRM ticks (roles still tick them).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS daily_targets (
                tenant_id      INTEGER      NOT NULL,
                actor_key      VARCHAR(40)  NOT NULL,
                effective_from DATE         NOT NULL,
                target         INTEGER,
                set_by         VARCHAR(200),
                updated_at     TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
                PRIMARY KEY (tenant_id, actor_key, effective_from)
            )""")
        cur.execute("SELECT DISTINCT plan_id FROM plan_feature_grants WHERE feature_key = 'leads.page'")
        for (pid,) in cur.fetchall():
            for k in ("crm.targets_own", "crm.targets_team", "crm.targets_set"):
                cur.execute(_GRANT_ONCE_SQL, (pid, k))
        cur.execute("INSERT INTO feature_catalog_seen (feature_key) VALUES ('crm.targets_own'), ('crm.targets_team'), "
                    "('crm.targets_set') ON CONFLICT DO NOTHING")

        # ── Selling currency (2026-10-11) ────────────────────────────────────
        # The currency a business's customers see (AI, WhatsApp, website chat)
        # and its CRM/reports use. Separate from plan payments (₦/£ only).
        # Adding a currency later = one new row here.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS selling_currencies (
                code       VARCHAR(3)  PRIMARY KEY,
                name       VARCHAR(40) NOT NULL,
                prefix     VARCHAR(8)  NOT NULL,
                country    VARCHAR(2),
                sort_order INTEGER     NOT NULL DEFAULT 0
            )""")
        # AED (UAE dirham, prefix 'AED ', country AE, sort 1) was removed on
        # 2026-10-11 — English-only AI for now. To bring it back, add its row.
        cur.execute("""
            INSERT INTO selling_currencies (code, name, prefix, country, sort_order) VALUES
                ('GBP', 'British pound',  '£',    'GB', 2),
                ('USD', 'US dollar',      '$',    'US', 3),
                ('NGN', 'Nigerian naira', '₦',    'NG', 4)
            ON CONFLICT (code) DO NOTHING""")
        # Every existing business = naira (exactly today's behaviour).
        if not _column_exists(cur, "tenants", "selling_currency"):
            cur.execute("ALTER TABLE tenants ADD COLUMN selling_currency VARCHAR(3) NOT NULL DEFAULT 'NGN'")
        # TRUE = signed up without the sign-up form (WordPress plugin, WhatsApp
        # chat sign-up): asked "What currency do you sell in?" once on the
        # dashboard. Existing businesses = FALSE (they stay on naira).
        if not _column_exists(cur, "tenants", "currency_needs_choice"):
            cur.execute("ALTER TABLE tenants ADD COLUMN currency_needs_choice BOOLEAN NOT NULL DEFAULT FALSE")
        # Website chat's own AI instruction (2026-10-12), edited on System
        # Instruction › Website chat. Filled once, when the column is created,
        # with exactly what each website chat used until now (the active
        # agent's wording, else the business's own), so no answer changes.
        # Empty = the standard PhiXtra instruction (ai_default_instruction.py).
        if not _column_exists(cur, "tenants", "web_system_prompt"):
            cur.execute("ALTER TABLE tenants ADD COLUMN web_system_prompt TEXT")
            cur.execute("""
                UPDATE tenants t SET web_system_prompt = NULLIF(COALESCE(
                    (SELECT ta.system_prompt FROM tenant_agents ta
                      WHERE ta.tenant_id = t.id AND ta.is_active ORDER BY ta.id LIMIT 1),
                    t.system_prompt), '')""")
        # 'daily' = market rate fetched once a day; 'own' = rates the business typed.
        if not _column_exists(cur, "tenants", "fx_rate_mode"):
            cur.execute("ALTER TABLE tenants ADD COLUMN fx_rate_mode VARCHAR(5) NOT NULL DEFAULT 'daily'")
        # Deals, orders and products keep the currency they were saved in once
        # a business changes its selling currency (selling_currency.save_settings
        # stamps the old one). NULL = the business's current selling currency.
        for _tbl in ("merchant_pipeline_leads", "orders", "products"):
            if _table_exists(cur, _tbl) and not _column_exists(cur, _tbl, "currency"):
                cur.execute(f"ALTER TABLE {_tbl} ADD COLUMN currency VARCHAR(3)")
        # Totals in the business's current currency (2026-10-11, option 1):
        # a deal/order saved in another currency (before a currency change) is
        # converted at the business's own rate if it set one, else the daily
        # rate. No rate known → face value. NULL currency = already current.
        cur.execute("""
            CREATE OR REPLACE FUNCTION fx_to_selling(amount NUMERIC, from_cur TEXT, tid INTEGER)
            RETURNS NUMERIC LANGUAGE sql STABLE AS $fx$
              SELECT CASE
                WHEN amount IS NULL OR from_cur IS NULL THEN amount
                ELSE (SELECT CASE
                        WHEN upper(from_cur) = t.selling_currency THEN amount
                        ELSE amount * COALESCE(
                          (SELECT r.rate FROM tenant_fx_rates r
                            WHERE t.fx_rate_mode = 'own' AND r.tenant_id = t.id
                              AND r.from_currency = upper(from_cur)),
                          (SELECT s.per_usd / NULLIF(f.per_usd, 0) FROM fx_rates s, fx_rates f
                            WHERE s.currency = t.selling_currency AND f.currency = upper(from_cur)),
                          1)
                      END
                      FROM tenants t WHERE t.id = tid)
              END
            $fx$""")
        # A deal value or product price typed after a currency change is in the
        # business's current currency: clear the old stamp when the amount
        # changes (unless the same update sets a currency itself).
        cur.execute("""
            CREATE OR REPLACE FUNCTION clear_stamped_currency() RETURNS trigger
            LANGUAGE plpgsql AS $t$
            BEGIN
              IF NEW.currency IS NOT DISTINCT FROM OLD.currency AND OLD.currency IS NOT NULL
                 AND to_jsonb(NEW) -> TG_ARGV[0] IS DISTINCT FROM to_jsonb(OLD) -> TG_ARGV[0] THEN
                NEW.currency := NULL;
              END IF;
              RETURN NEW;
            END $t$""")
        for _tbl, _col in (("merchant_pipeline_leads", "deal_value"), ("products", "price")):
            cur.execute(f"DROP TRIGGER IF EXISTS {_tbl}_clear_currency ON {_tbl}")
            cur.execute(f"""CREATE TRIGGER {_tbl}_clear_currency BEFORE UPDATE OF {_col} ON {_tbl}
                            FOR EACH ROW EXECUTE FUNCTION clear_stamped_currency('{_col}')""")
        # Phone notifications (2026-10-11): each person's devices that accept
        # chat-alert notifications. team_member_id NULL = the account owner.
        # Sent by the WhatsApp gateway (push_notify.py).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS push_devices (
                id             BIGSERIAL PRIMARY KEY,
                tenant_id      INTEGER     NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                team_member_id INTEGER,
                customer_id    INTEGER,
                endpoint       TEXT        NOT NULL UNIQUE,
                p256dh         TEXT        NOT NULL,
                auth           TEXT        NOT NULL,
                device_label   VARCHAR(80),
                created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                last_sent_at   TIMESTAMPTZ,
                last_error     TEXT,
                fail_count     INTEGER     NOT NULL DEFAULT 0
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS push_devices_tenant_idx ON push_devices (tenant_id, team_member_id)")
        # iPhone app (2 Dec 2026): Apple devices sit in the same table, endpoint
        # "apns:<device token>", with the app that registered and Apple's
        # sandbox/production service. Face ID lock: per person off switch,
        # owner can require it for everyone.
        cur.execute("ALTER TABLE push_devices ADD COLUMN IF NOT EXISTS app_id VARCHAR(80)")
        cur.execute("ALTER TABLE push_devices ADD COLUMN IF NOT EXISTS apns_env VARCHAR(12)")
        cur.execute("ALTER TABLE team_members ADD COLUMN IF NOT EXISTS app_faceid_off BOOLEAN NOT NULL DEFAULT FALSE")
        cur.execute("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS app_faceid_owner_off BOOLEAN NOT NULL DEFAULT FALSE")
        cur.execute("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS app_faceid_required BOOLEAN NOT NULL DEFAULT FALSE")
        # Market rates, as units of each currency per 1 US dollar (fx_rates_job.py).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS fx_rates (
                currency   VARCHAR(3)    PRIMARY KEY,
                per_usd    NUMERIC(20,8) NOT NULL,
                fetched_at TIMESTAMPTZ   NOT NULL DEFAULT NOW()
            )""")
        # A business's own rates: 1 unit of from_currency = rate units of its
        # selling currency.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS tenant_fx_rates (
                tenant_id     INTEGER       NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                from_currency VARCHAR(3)    NOT NULL,
                rate          NUMERIC(20,8) NOT NULL CHECK (rate > 0),
                updated_at    TIMESTAMPTZ   NOT NULL DEFAULT NOW(),
                PRIMARY KEY (tenant_id, from_currency)
            )""")

        # Each person's "Per page" choice on list pages (Pipeline, Leads,
        # Contacts), so it stays after a refresh or coming back — 2026-10-13.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS user_list_prefs (
                tenant_id  INTEGER     NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                actor_key  VARCHAR(64) NOT NULL,
                page_key   VARCHAR(40) NOT NULL,
                per_page   VARCHAR(8)  NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (tenant_id, actor_key, page_key)
            )""")
        # Each person's last All Leads filters (2026-10-17): page_key 'leads_filters'.
        if not _column_exists(cur, "user_list_prefs", "filters"):
            cur.execute("SET LOCAL lock_timeout = '5s'")
            cur.execute("ALTER TABLE user_list_prefs ADD COLUMN IF NOT EXISTS filters TEXT")

        # Who created / deleted each WhatsApp message template from the portal
        # (Meta keeps the template itself; this is the business's own record,
        # so misuse can be traced — 2026-10-13).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS wa_template_submissions (
                id                 SERIAL PRIMARY KEY,
                tenant_id          INTEGER     NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                waba_id            VARCHAR(64) NOT NULL,
                meta_template_id   VARCHAR(64),
                name               VARCHAR(512) NOT NULL,
                language           VARCHAR(16) NOT NULL,
                category           VARCHAR(32),
                submitted_by_key   VARCHAR(64),
                submitted_by_label VARCHAR(200),
                created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                deleted_by_label   VARCHAR(200),
                deleted_at         TIMESTAMPTZ
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_wa_tpl_sub_tenant ON wa_template_submissions (tenant_id, waba_id)")

        # Plan prices by country (2026-10-17): businesses outside Nigeria and
        # the UK see and pay in dollars. Filled once from the pound price
        # (plans.price_usd holds POUNDS) at that day's rate, to the nearest
        # whole dollar — the user: "just convert pounds prices to dollar".
        # Changed in the Plan editor afterwards. Stripe dollar prices are
        # stored apart from the pound ones.
        if not _column_exists(cur, "plans", "price_dollars"):
            cur.execute("SET LOCAL lock_timeout = '5s'")
            cur.execute("ALTER TABLE plans ADD COLUMN price_dollars NUMERIC(10,2) NOT NULL DEFAULT 0")
            cur.execute("""
                UPDATE plans p SET price_dollars = ROUND(p.price_usd / r.per_usd)
                  FROM fx_rates r
                 WHERE r.currency = 'GBP' AND r.per_usd > 0 AND p.price_usd > 0""")
        for _col in ("stripe_usd_price_id_monthly", "stripe_usd_price_id_annual"):
            if not _column_exists(cur, "plans", _col):
                cur.execute("SET LOCAL lock_timeout = '5s'")
                cur.execute(f"ALTER TABLE plans ADD COLUMN {_col} VARCHAR(100)")

        # Anything a backfill above granted this run is now "seen" — never
        # re-granted on a later start (see _GRANT_ONCE_SQL).
        cur.execute("""
            INSERT INTO feature_catalog_seen (feature_key)
            SELECT DISTINCT feature_key FROM plan_feature_grants
            ON CONFLICT DO NOTHING""")

        conn.commit()
    except Exception as e:
        conn.rollback()
        print("⚠️  catalogue migration error:", e)
    finally:
        cur.close()
        conn.close()


# ── AI Sales Agent for B2B (2026-10-29) ────────────────────────────────────
# company_profiles: the company details a B2B business gives at sign-up
# (shown on its quotes and invoices). is_b2b marks the business as on the
# AI Sales Agent for B2B, so its 2-week trial starts on the 'b2b' plan.
# The 'b2b' plan is seeded once from Enterprise — Dual Agent (same limits,
# same feature ticks) and starts hidden (is_active FALSE) until its price is
# set in the Plan Editor.
B2B_PLAN_SLUG = "b2b"


def ensure_b2b_tables():
    from db import get_db_connection
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        if not _table_exists(cur, "company_profiles"):
            cur.execute("""
                CREATE TABLE company_profiles (
                    tenant_id        INTEGER PRIMARY KEY,
                    is_b2b           BOOLEAN NOT NULL DEFAULT FALSE,
                    registered_name  VARCHAR(200),
                    trading_name     VARCHAR(200),
                    reg_country      VARCHAR(2),
                    reg_number       VARCHAR(60),
                    vat_number       VARCHAR(60),
                    address_line1    VARCHAR(255),
                    city             VARCHAR(120),
                    postcode         VARCHAR(30),
                    sells            VARCHAR(60),
                    job_title        VARCHAR(120),
                    wa_number        VARCHAR(30),
                    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )""")
        # Chat links (2026-10-29): chat.phixtra.com/c/<slug> opens a business's
        # chat full screen (ai-backend chat_link_page). is_demo = the
        # "Try as a Buyer" demo, with a link to the seller side.
        if not _table_exists(cur, "chat_links"):
            cur.execute("""
                CREATE TABLE chat_links (
                    slug        VARCHAR(60) PRIMARY KEY,
                    tenant_id   INTEGER NOT NULL,
                    enabled     BOOLEAN NOT NULL DEFAULT TRUE,
                    is_demo     BOOLEAN NOT NULL DEFAULT FALSE,
                    suggestions JSONB,
                    seller_url  VARCHAR(255),
                    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )""")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_chat_links_tenant ON chat_links (tenant_id)")
        # Chat Translation (2026-10-29), B2B only — see chat_translate.py.
        if not _table_exists(cur, "chat_translation_settings"):
            cur.execute("""
                CREATE TABLE chat_translation_settings (
                    tenant_id   INTEGER PRIMARY KEY,
                    enabled     BOOLEAN NOT NULL DEFAULT TRUE,
                    team_lang   VARCHAR(10) NOT NULL DEFAULT 'en',
                    reply_mode  VARCHAR(12) NOT NULL DEFAULT 'translate',
                    updated_by  VARCHAR(120),
                    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )""")
        if not _table_exists(cur, "message_translations"):
            cur.execute("""
                CREATE TABLE message_translations (
                    tenant_id   INTEGER NOT NULL,
                    src_hash    CHAR(64) NOT NULL,
                    target_lang VARCHAR(10) NOT NULL,
                    src_lang    VARCHAR(10),
                    translated  TEXT,
                    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (tenant_id, src_hash, target_lang)
                )""")
        if not _table_exists(cur, "sent_translations"):
            cur.execute("""
                CREATE TABLE sent_translations (
                    tenant_id     INTEGER NOT NULL,
                    sent_hash     CHAR(64) NOT NULL,
                    original      TEXT NOT NULL,
                    original_lang VARCHAR(10),
                    sent_lang     VARCHAR(10),
                    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (tenant_id, sent_hash)
                )""")
        _seed_plans_once(cur, [B2B_PLAN_SLUG], f"""
            INSERT INTO plans (slug, name, price_ngn, price_usd, price_dollars, ai_messages_limit, ai_agents_limit,
                               broadcasts_limit, products_limit, data_sources_limit, feat_crm, feat_advanced_ai,
                               feat_integrations, feat_broadcasts, feat_full_reports, feat_multi_agents,
                               overage_per_msg_ngn, overage_per_msg_usd, is_active, sort_order, annual_discount_pct,
                               feat_visual_match, feat_fw_checkout, feat_email_campaigns, staff_limit, channel_mode,
                               parent_plan_id, is_custom, ai_designs_limit, allow_own_ai_key, support_line,
                               is_recommended, photos_per_product)
            SELECT '{B2B_PLAN_SLUG}', 'AI Sales Agent for B2B', price_ngn, price_usd, price_dollars, ai_messages_limit,
                   ai_agents_limit, broadcasts_limit, products_limit, data_sources_limit, feat_crm, feat_advanced_ai,
                   feat_integrations, feat_broadcasts, feat_full_reports, feat_multi_agents,
                   overage_per_msg_ngn, overage_per_msg_usd, FALSE, sort_order + 1, annual_discount_pct,
                   feat_visual_match, feat_fw_checkout, feat_email_campaigns, staff_limit, channel_mode,
                   parent_plan_id, FALSE, ai_designs_limit, allow_own_ai_key, support_line,
                   FALSE, photos_per_product
              FROM plans WHERE slug = 'enterprise_dual'
            ON CONFLICT DO NOTHING;
            INSERT INTO plan_feature_grants (plan_id, feature_key)
            SELECT b.id, g.feature_key FROM plan_feature_grants g
              JOIN plans d ON d.id = g.plan_id AND d.slug = 'enterprise_dual'
              JOIN plans b ON b.slug = '{B2B_PLAN_SLUG}'
            ON CONFLICT DO NOTHING;""")
        # The "Chat translation" tick goes on the B2B plan only. Marked as
        # seen first, so the start-up rule "a brand-new tick goes on every
        # plan" (feature_access.sync_new_feature_keys_to_plans) skips it.
        cur.execute("SELECT 1 FROM feature_catalog_seen WHERE feature_key='inbox.translate'")
        if not cur.fetchone():
            cur.execute("""INSERT INTO plan_feature_grants (plan_id, feature_key)
                           SELECT id, 'inbox.translate' FROM plans WHERE slug = %s
                           ON CONFLICT DO NOTHING""", (B2B_PLAN_SLUG,))
            cur.execute("INSERT INTO feature_catalog_seen (feature_key) VALUES ('inbox.translate') ON CONFLICT DO NOTHING")
        # AI Lead Qualification (30 Oct 2026): the same — a B2B plan tick only.
        cur.execute("SELECT 1 FROM feature_catalog_seen WHERE feature_key='crm.ai_qualification'")
        if not cur.fetchone():
            cur.execute("""INSERT INTO plan_feature_grants (plan_id, feature_key)
                           SELECT id, 'crm.ai_qualification' FROM plans WHERE slug = %s
                           ON CONFLICT DO NOTHING""", (B2B_PLAN_SLUG,))
            cur.execute("INSERT INTO feature_catalog_seen (feature_key) VALUES ('crm.ai_qualification') ON CONFLICT DO NOTHING")
        # The buying details the AI collects on a lead, and its decision.
        for _col, _type in (("business_type", "VARCHAR(40)"), ("quantity", "TEXT"), ("delivery_country", "VARCHAR(80)"),
                            ("purchase_timeline", "TEXT"), ("qual_checks", "JSONB"), ("qual_by", "VARCHAR(10)"),
                            ("qual_reason", "TEXT"), ("qual_at", "TIMESTAMPTZ"), ("qual_answers", "JSONB")):
            if not _column_exists(cur, "merchant_pipeline_leads", _col):
                cur.execute("SET LOCAL lock_timeout = '5s'")
                cur.execute(f"ALTER TABLE merchant_pipeline_leads ADD COLUMN {_col} {_type}")
        conn.commit()
    except Exception as e:
        conn.rollback()
        print("⚠️  B2B migration error:", e)
    finally:
        cur.close()
        conn.close()


def ensure_coexist_tables():
    """Keep-your-number (WhatsApp Business app + PhiXtra), 2026-11-09: one row
    per number that keeps the Business app — what we asked Meta to copy and how
    far it got. Written by the portal (connect) and the gateway (webhooks)."""
    from db import get_db_connection
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS wa_coexist_sync (
                phone_number_id      TEXT PRIMARY KEY,
                tenant_id            INTEGER NOT NULL,
                connected_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                on_biz_app           BOOLEAN,
                want_contacts        BOOLEAN NOT NULL DEFAULT TRUE,
                contacts_request_id  TEXT,
                contacts_requested_at TIMESTAMPTZ,
                contacts_count       INTEGER NOT NULL DEFAULT 0,
                contacts_done_at     TIMESTAMPTZ,
                history_request_id   TEXT,
                history_requested_at TIMESTAMPTZ,
                history_progress     INTEGER NOT NULL DEFAULT 0,
                history_messages     INTEGER NOT NULL DEFAULT 0,
                history_declined     BOOLEAN NOT NULL DEFAULT FALSE,
                history_done_at      TIMESTAMPTZ,
                last_error           TEXT,
                updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS wa_coexist_sync_tenant ON wa_coexist_sync (tenant_id)")
        conn.commit()
    except Exception as e:
        conn.rollback()
        print("⚠️  Coexist migration error:", e)
    finally:
        cur.close()
        conn.close()


def ensure_wa_usage_column():
    """tenants.wa_number_usage: the sign-up answer to "How do you use this
    number today?" (biz_app / normal / new / later), 2026-11-09."""
    from db import get_db_connection
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute("ALTER TABLE tenants ADD COLUMN IF NOT EXISTS wa_number_usage TEXT")
        conn.commit()
    except Exception as e:
        conn.rollback(); print("⚠️  wa_number_usage migration error:", e)
    finally:
        cur.close(); conn.close()


def ensure_handoff_text_columns():
    """handoff_requests visitor details are stored encrypted (10 Nov 2026);
    scrambled values are longer than the old VARCHAR limits, so the three
    fields are plain TEXT. No-op once done."""
    from db import get_db_connection
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute("""SELECT count(*) FROM information_schema.columns WHERE table_name='handoff_requests'
                         AND column_name IN ('visitor_name','visitor_email','whatsapp_number')
                         AND data_type <> 'text'""")
        if cur.fetchone()[0]:
            cur.execute("""ALTER TABLE handoff_requests ALTER COLUMN visitor_name TYPE TEXT,
                           ALTER COLUMN visitor_email TYPE TEXT, ALTER COLUMN whatsapp_number TYPE TEXT""")
        conn.commit()
    except Exception as e:
        conn.rollback(); print("⚠️  handoff text columns migration error:", e)
    finally:
        cur.close(); conn.close()


def ensure_inbox_done_table():
    """Inbox "Mark as done" (16 Nov 2026): a chat that needs no reply leaves the
    waiting list and the red number. It is waiting again as soon as the
    customer writes after done_at. chat_key = WhatsApp number, 'fb:…' or 'web:…'."""
    from db import get_db_connection
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute("""CREATE TABLE IF NOT EXISTS inbox_done (
                           tenant_id     INTEGER     NOT NULL,
                           chat_key      TEXT        NOT NULL,
                           done_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           done_by_key   TEXT,
                           done_by_label TEXT,
                           PRIMARY KEY (tenant_id, chat_key))""")
        conn.commit()
        print("✅ inbox_done ready")
    except Exception as e:
        conn.rollback(); print("⚠️  inbox_done migration error:", e)
    finally:
        cur.close(); conn.close()
