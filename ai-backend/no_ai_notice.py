"""no_ai_notice.py: the one message a customer gets when the AI Agent can't
answer because the plan has no AI replies, or they have run out (23 Dec 2026,
David's test 3.12).

Sent once per chat, straight away. It can go again only after the team has
replied in that chat. The business's own "During / Outside your team's hours"
messages (Set up your AI Agent) are used when saved. Fixed text: it uses no AI
reply. Used by WhatsApp, Messenger and email (POST /guardrail/no-ai-message) and by
the website chat (web_team_chat.py). Email (23 Dec 2026): once per customer
address, not per email thread, so two automatic systems never answer each other.
"""
from db import get_db_connection

NO_AI_PLAN_SLUGS = ("connect", "web_free")      # same as web_team_chat.py

OPEN = {
    "en": "Thanks for your message. Our sales team has it and will reply here as soon as they are available.",
    "fr": "Merci pour votre message. Notre équipe commerciale l'a bien reçu et vous répondra ici dès qu'elle sera disponible.",
    "es": "Gracias por su mensaje. Nuestro equipo de ventas lo ha recibido y le responderá aquí en cuanto esté disponible.",
    "pt": "Obrigado pela sua mensagem. A nossa equipa de vendas já a recebeu e responderá aqui assim que estiver disponível.",
    "ar": "شكرًا على رسالتك. لقد وصلت إلى فريق المبيعات لدينا وسيرد عليك هنا في أقرب وقت ممكن.",
}
CLOSED = {
    "en": "Thanks for your message. Our sales team is back at {time} {when} and will reply here then.",
    "fr": "Merci pour votre message. Notre équipe commerciale sera de retour {when} à {time} et vous répondra ici à ce moment-là.",
    "es": "Gracias por su mensaje. Nuestro equipo de ventas volverá {when} a las {time} y le responderá aquí entonces.",
    "pt": "Obrigado pela sua mensagem. A nossa equipa de vendas estará de volta {when} às {time} e responderá aqui nessa altura.",
    "ar": "شكرًا على رسالتك. سيعود فريق المبيعات لدينا {when} الساعة {time} وسيرد عليك هنا حينها.",
}

# "The team has replied since the message": a person's reply, never the AI Agent's.
_TEAM_REPLIED = {
    "whatsapp": """SELECT 1 FROM wa_message_log m
                    WHERE m.tenant_id = n.tenant_id AND m.phone_number_id = split_part(n.chat_key, ':', 1)
                      AND m.customer_phone = split_part(n.chat_key, ':', 2) AND m.direction = 'outbound'
                      AND m.message_type = 'agent_reply' AND NOT COALESCE(m.is_historical, FALSE)
                      AND COALESCE(m.sent_by_label, '') NOT IN ('AI Agent', 'Your AI Agent')
                      AND m.created_at > n.sent_at""",
    "messenger": """SELECT 1 FROM fb_message_log m
                     WHERE m.tenant_id = n.tenant_id AND m.page_id = split_part(n.chat_key, ':', 2)
                       AND m.psid = split_part(n.chat_key, ':', 3) AND m.direction = 'outbound'
                       AND COALESCE(m.sent_by_label, '') NOT IN ('', 'AI Agent', 'Your AI Agent')
                       AND m.created_at > n.sent_at""",
    "email": """SELECT 1 FROM email_messages m JOIN email_threads t ON t.id = m.thread_id
                 WHERE t.tenant_id = n.tenant_id AND t.channel_id::text = split_part(n.chat_key, ':', 1)
                   AND lower(t.customer_email) = substr(n.chat_key, strpos(n.chat_key, ':') + 1)
                   AND m.direction = 'out' AND m.status = 'sent'
                   AND (m.author IN ('staff', 'outlook') OR m.sent_by LIKE 'AI Agent, approved%%')
                   AND COALESCE(m.sent_at, m.created_at) > n.sent_at""",
    "web": """SELECT 1 FROM web_chat_replies m
               WHERE m.tenant_id = n.tenant_id AND m.session_id = n.chat_key AND m.created_at > n.sent_at""",
}


def _table(cur) -> None:
    cur.execute("""CREATE TABLE IF NOT EXISTS no_ai_notice (
                       tenant_id INTEGER NOT NULL, channel TEXT NOT NULL, chat_key TEXT NOT NULL,
                       sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), PRIMARY KEY (tenant_id, channel, chat_key))""")


def plan_has_no_ai(tenant_id: int) -> bool:
    """The plan itself has no AI replies, and Meta's own AI isn't answering instead."""
    conn = get_db_connection()
    if not conn:
        return False
    try:
        cur = conn.cursor()
        cur.execute("""SELECT COALESCE(p.slug, ''), COALESCE(t.meta_ai_enabled, FALSE) FROM tenants t
                         LEFT JOIN plans p ON p.id = t.plan_id WHERE t.id = %s""", (int(tenant_id),))
        r = cur.fetchone()
        return bool(r) and r[0] in NO_AI_PLAN_SLUGS and not r[1]
    except Exception as e:
        print(f"⚠️ no_ai_notice plan tenant={tenant_id}: {e}")
        return False
    finally:
        conn.close()


def claim(tenant_id: int, channel: str, chat_key: str) -> bool:
    """True when the message should go now. One statement, so two quick
    messages from a customer never get it twice."""
    conn = get_db_connection()
    if not conn:
        return True      # never leave the customer without an answer
    try:
        cur = conn.cursor()
        _table(cur)
        cur.execute(f"""INSERT INTO no_ai_notice AS n (tenant_id, channel, chat_key) VALUES (%s, %s, %s)
                        ON CONFLICT (tenant_id, channel, chat_key) DO UPDATE SET sent_at = NOW()
                         WHERE EXISTS ({_TEAM_REPLIED[channel]})
                        RETURNING 1""", (int(tenant_id), channel, chat_key))
        due = cur.fetchone() is not None
        conn.commit()
        return due
    except Exception as e:
        conn.rollback()
        print(f"⚠️ no_ai_notice tenant={tenant_id}: {e}")
        return True
    finally:
        conn.close()


def text(tenant_id: int, customer_text: str, now=None) -> str:
    import guardrail as G
    from main import _cb_settings
    return G.holding_message(customer_text, _cb_settings(int(tenant_id)), now=now,
                             tenant_id=int(tenant_id), std=(OPEN, CLOSED))


def message(tenant_id: int, channel: str, chat_key: str, customer_text: str) -> str:
    """The text to send now, or '' when this chat already had it."""
    return text(tenant_id, customer_text) if claim(tenant_id, channel, chat_key) else ""
