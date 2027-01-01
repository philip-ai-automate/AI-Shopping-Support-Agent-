"""chase.py: the customer chases something the team already has ("any news?", "hello?"), 31 Dec 2026.

The team is reminded on the SAME hand-over: no second one is made. The AI Agent marks such a
reply with TAG (guardrail.passed_block), in any language. At most one reminder an hour per chat.
Website chat: the alert goes in the queue here. WhatsApp, Messenger and email: /chat answers
"team_chased" and the channel sends its own alert.
"""
import json
import re

from db import get_db_connection
from guardrail import CHASE_TAG as TAG

EVERY_MIN = 60
_ANY = re.compile(r"<<<\s*PHIXTRA_CHASED\s*>>>")


def clean(answer: str) -> str:
    return _ANY.sub("", answer).rstrip() if answer and "PHIXTRA_CHASED" in answer else answer


# Only a greeting ("hello?", "hello", "hi") while the team has ANYTHING of theirs, not only a complaint (1 Jan 2027, user).
STILL_HERE = {
    "en": "Hello, I'm still here. The team already has your message and will reply here. Can I help with anything else?",
    "fr": "Bonjour, je suis toujours là. L'équipe a déjà votre message et vous répondra ici. Puis-je vous aider pour autre chose ?",
    "es": "Hola, sigo aquí. El equipo ya tiene su mensaje y le responderá aquí. ¿Puedo ayudarle con algo más?",
    "pt": "Olá, continuo aqui. A equipa já tem a sua mensagem e vai responder aqui. Posso ajudar com mais alguma coisa?",
    "de": "Hallo, ich bin noch da. Das Team hat Ihre Nachricht bereits und antwortet Ihnen hier. Kann ich Ihnen sonst noch helfen?",
    "it": "Buongiorno, sono ancora qui. Il team ha già il suo messaggio e le risponderà qui. Posso aiutarla con altro?",
    "nl": "Hallo, ik ben er nog. Het team heeft uw bericht al en antwoordt u hier. Kan ik u nog ergens anders mee helpen?",
    "ar": "مرحبًا، ما زلت هنا. رسالتك لدى الفريق بالفعل وسيرد عليك هنا. هل يمكنني مساعدتك في شيء آخر؟",
}


def greeting_while_waiting(tenant_id: int, session_id: str, message: str) -> str:
    """The reply to a message that is only a greeting while the team has something of theirs, else ''.
    Email isn't answered here: its reply needs the email's own layout (guardrail.passed_block tells the AI)."""
    import guardrail
    lang = guardrail.greeting_lang(message or "")
    if not lang or re.match(r"em-|playground-ab\d+-em-", session_id or ""):
        return ""
    return STILL_HERE.get(lang, STILL_HERE["en"]) if guardrail.passed_to_team(tenant_id, session_id) is not None else ""


def waiting_greeting(tenant_id: int, session_id: str, message: str) -> bool:
    """Only "hello?" while the team has something of theirs: they are waiting."""
    if not re.search(r"[?؟？]", message or ""):
        return False
    import guardrail
    return guardrail.passed_to_team(tenant_id, session_id) is not None


def remind(tenant_id: int, session_id: str, message: str) -> bool:
    """True when a reminder is due now. Never raises."""
    if session_id.startswith(("playground-", "test-", "cw-")):
        return False
    try:
        import guardrail
        if guardrail.passed_to_team(tenant_id, session_id) is None:
            return False
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("""UPDATE guardrail_handover SET details = COALESCE(details, '{}'::jsonb) || jsonb_build_object(
                                  'chased_at', NOW()::text, 'chased', COALESCE((details->>'chased')::int, 0) + 1)
                            WHERE id = (SELECT id FROM guardrail_handover WHERE tenant_id=%s AND session_id=%s AND status='open'
                                         ORDER BY id DESC LIMIT 1)
                              AND created_at < NOW() - INTERVAL '2 minutes'
                              AND COALESCE((details->>'chased_at')::timestamptz, 'epoch') < NOW() - make_interval(mins => %s)
                        RETURNING id""", (tenant_id, session_id[:120], EVERY_MIN))
            due = cur.fetchone() is not None
            if due and not session_id.startswith(("wa-", "fb-", "em-")):
                from web_team_chat import contact_for, queue_alert, visitor_label
                import psycopg2.extras
                c2 = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
                queue_alert(cur, tenant_id, session_id, visitor_label(contact_for(c2, tenant_id, session_id)),
                            message, reason="handoff", allow_owner=False)
                c2.close()
            conn.commit()
            cur.close()
        finally:
            conn.close()
        if due:
            print(f"   🔔 customer is waiting: team reminded tenant={tenant_id} session={session_id}")
        return due
    except Exception as e:
        print("⚠️ chase.remind:", e)
        return False
