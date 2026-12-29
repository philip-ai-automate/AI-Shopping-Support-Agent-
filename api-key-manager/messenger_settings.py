"""
messenger_settings.py — the AI Agent on Facebook Messenger (7 Dec 2026).

* fb_pages.ai_mode: 'ai' = your AI Agent replies first (default), 'staff' =
  staff reply only. fb_pages.agent_id: the AI Agent Profile for that Page
  (NULL = the business's default instruction).
* fb_chat_handover: one row = staff took the Messenger chat over (reason 'staff':
  the AI Agent stays quiet) or the AI Agent handed it to the team and keeps
  answering (29 Dec 2026). Hand back to
  the AI Agent = row removed. Read by the gateway (messenger_ai.py).
* Channels are never plan-gated (7 Dec 2026): every plan, the free one too,
  may connect Messenger. The AI Agent answers on paid plans only; that is the
  business's AI switch (tenants.ai_enabled / AI_OFF_FREE_PLAN_SLUGS).
"""
import psycopg2.extras

from db import get_db_connection

AI_LABEL = "AI Agent"


def _col(cur, table, column):
    cur.execute("SELECT 1 FROM information_schema.columns WHERE table_name=%s AND column_name=%s", (table, column))
    return cur.fetchone() is not None


def ensure_tables():
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        for col, typ in (("ai_mode", "VARCHAR(10) NOT NULL DEFAULT 'ai'"), ("agent_id", "INTEGER")):
            if not _col(cur, "fb_pages", col):
                cur.execute("SET LOCAL lock_timeout = '5s'")
                cur.execute(f"ALTER TABLE fb_pages ADD COLUMN {col} {typ}")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS fb_chat_handover (
                tenant_id      INTEGER NOT NULL,
                chat_key       VARCHAR(100) NOT NULL,
                reason         VARCHAR(20) NOT NULL DEFAULT 'staff',
                taken_by_key   VARCHAR(80),
                taken_by_label VARCHAR(200),
                created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (tenant_id, chat_key))""")
        # Channels are not plan-gated: the free plan may connect Messenger too.
        cur.execute("""INSERT INTO plan_feature_grants (plan_id, feature_key)
                       SELECT id, 'channels.connect_messenger' FROM plans WHERE slug IN ('connect', 'web_free')
                       ON CONFLICT DO NOTHING""")
        conn.commit()
    except Exception as e:
        conn.rollback()
        print("⚠️ messenger_settings.ensure_tables:", e)
    finally:
        cur.close(); conn.close()


def plan_ai_on(tenant_id: int) -> bool:
    """Does this business's plan include AI Agent replies? (free plans: no)."""
    from portal_routes import AI_OFF_FREE_PLAN_SLUGS
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute("""SELECT COALESCE(p.slug, 'free') AS slug, t.ai_enabled
                         FROM tenants t LEFT JOIN plans p ON p.id = t.plan_id WHERE t.id=%s""", (tenant_id,))
        r = cur.fetchone() or {}
    finally:
        cur.close(); conn.close()
    return r.get("slug") not in AI_OFF_FREE_PLAN_SLUGS and r.get("ai_enabled") is not False


def agents(tenant_id: int) -> list:
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute("SELECT id, name FROM tenant_agents WHERE tenant_id=%s ORDER BY name", (tenant_id,))
        return cur.fetchall() or []
    except Exception:
        conn.rollback()
        return []
    finally:
        cur.close(); conn.close()


def save_page(tenant_id: int, page_id: str, ai_mode: str, agent_id) -> bool:
    if ai_mode not in ("ai", "staff"):
        return False
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        if agent_id:
            cur.execute("SELECT 1 FROM tenant_agents WHERE id=%s AND tenant_id=%s", (int(agent_id), tenant_id))
            if not cur.fetchone():
                agent_id = None
        cur.execute("""UPDATE fb_pages SET ai_mode=%s, agent_id=%s
                        WHERE tenant_id=%s AND page_id=%s AND active""",
                    (ai_mode, int(agent_id) if agent_id else None, tenant_id, page_id))
        conn.commit()
        return cur.rowcount > 0
    finally:
        cur.close(); conn.close()


def page_ai_on(tenant_id: int, page_id: str) -> bool:
    """The AI Agent answers new messages on this Page (plan + Page setting)."""
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT ai_mode FROM fb_pages WHERE tenant_id=%s AND page_id=%s AND active", (tenant_id, page_id))
        r = cur.fetchone()
    finally:
        cur.close(); conn.close()
    return bool(r) and r[0] == "ai" and plan_ai_on(tenant_id)


def handover(tenant_id: int, chat_key: str):
    """The hand-over row for a chat, or None (the AI Agent is answering)."""
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute("SELECT * FROM fb_chat_handover WHERE tenant_id=%s AND chat_key=%s", (tenant_id, chat_key))
        return cur.fetchone()
    except Exception:
        conn.rollback()
        return None
    finally:
        cur.close(); conn.close()


def take_over(tenant_id: int, chat_key: str, actor: dict) -> None:
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("""INSERT INTO fb_chat_handover (tenant_id, chat_key, reason, taken_by_key, taken_by_label)
                       VALUES (%s, %s, 'staff', %s, %s)
                       ON CONFLICT (tenant_id, chat_key) DO UPDATE
                         SET reason='staff', taken_by_key=EXCLUDED.taken_by_key,
                             taken_by_label=EXCLUDED.taken_by_label, created_at=NOW()""",
                    (tenant_id, chat_key, actor.get("key"), actor.get("label")))
        conn.commit()
    finally:
        cur.close(); conn.close()


def hand_back(tenant_id: int, chat_key: str) -> None:
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("DELETE FROM fb_chat_handover WHERE tenant_id=%s AND chat_key=%s", (tenant_id, chat_key))
        conn.commit()
    finally:
        cur.close(); conn.close()
