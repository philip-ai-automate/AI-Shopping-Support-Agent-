"""ask_email.py — your AI Agent asks for the customer's email (9 Dec 2026,
mock-up board 11 https://claude.ai/artifact/WaucrJbDvUV47FJm8tGnr4).

On every chat channel (website chat, WhatsApp, Messenger) your AI Agent asks,
early, with one line: "In case we lose connection, can I take your email so I
can still get back to you?" With the email, follow-ups go by email and don't
depend on Meta's rules.

  - Never when the customer already gave an email or the business has it.
  - If they don't give it: one more ask, only when the reply has something
    real to send ("I've got the prices for you. What email shall I send them
    to?"). Never more than 2 asks for one chat.
  - Email conversations (em-) and Chatwoot (cw-) are never asked.

The AI marks the reply that asks with ASK_TAG; after_reply() takes the mark
out and counts the ask (table chat_email_asks, shown in the Inbox panel).
The email itself is saved on the customer by AI Lead Qualification
(lead_qualify.py reads the chat), as before.
"""
import re

from db import get_db_connection

ASK_TAG = "<<<PHIXTRA_ASKED_EMAIL>>>"
MAX_ASKS = 2
LINE = "In case we lose connection, can I take your email so I can still get back to you?"
SKIP_PREFIXES = ("cw-", "em-")


def _skip(session_id: str) -> bool:
    """No email question here: Chatwoot, email, and an email test (Test your AI Agent, 28 Dec 2026)."""
    return session_id.startswith(SKIP_PREFIXES) or bool(re.match(r"playground-ab\d+-em-", session_id))
_EMAIL = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_TAG_ANY = re.compile(r"<<<\s*PHIXTRA_ASKED_EMAIL\s*>>>")
_ready = [False]


def ensure_table(cur) -> None:
    if _ready[0]:
        return
    cur.execute("""CREATE TABLE IF NOT EXISTS chat_email_asks (
                       tenant_id   INTEGER NOT NULL,
                       session_id  VARCHAR(120) NOT NULL,
                       asks        SMALLINT NOT NULL DEFAULT 0,
                       last_ask_at TIMESTAMPTZ,
                       given_at    TIMESTAMPTZ,
                       created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                       PRIMARY KEY (tenant_id, session_id))""")
    _ready[0] = True


def has_email(text: str) -> bool:
    return bool(_EMAIL.search(text or ""))


def _known_email(cur, tenant_id: int, session_id: str) -> bool:
    """The business already has this customer's email: on the chat's lead,
    or (WhatsApp) on the lead with this number."""
    cur.execute("""SELECT 1 FROM lead_qual_sources q JOIN merchant_pipeline_leads l ON l.id = q.lead_id
                    WHERE q.tenant_id=%s AND q.source_key=%s AND COALESCE(l.email,'') LIKE '%%@%%'""",
                (tenant_id, "chat:" + session_id))
    if cur.fetchone():
        return True
    m = re.search(r"(\d{7,15})$", session_id) if session_id.startswith("wa-") else None
    if m:
        cur.execute("""SELECT 1 FROM merchant_pipeline_leads
                        WHERE tenant_id=%s AND dropped_at IS NULL AND COALESCE(email,'') LIKE '%%@%%'
                          AND (right(regexp_replace(COALESCE(whatsapp_number,''),'\\D','','g'),9)=%s
                               OR right(regexp_replace(COALESCE(phone,''),'\\D','','g'),9)=%s)
                        LIMIT 1""", (tenant_id, m.group(1)[-9:], m.group(1)[-9:]))
        if cur.fetchone():
            return True
    return False


def addon(tenant_id: int, session_id: str, message: str, visitor: dict = None) -> str:
    """The instruction for this reply, or ''. Never raises."""
    session_id = str(session_id or "")
    if not session_id or _skip(session_id):
        return ""
    try:
        conn = get_db_connection()
        if not conn:
            return ""
        try:
            cur = conn.cursor()
            ensure_table(cur)
            cur.execute("SELECT asks, given_at FROM chat_email_asks WHERE tenant_id=%s AND session_id=%s",
                        (tenant_id, session_id))
            row = cur.fetchone()
            asks, given = (int(row[0] or 0), row[1]) if row else (0, None)
            if not given and (has_email(message) or has_email((visitor or {}).get("email") if isinstance(visitor, dict) else "")):
                cur.execute("""INSERT INTO chat_email_asks (tenant_id, session_id, given_at) VALUES (%s,%s,NOW())
                               ON CONFLICT (tenant_id, session_id) DO UPDATE SET given_at=COALESCE(chat_email_asks.given_at, NOW())""",
                            (tenant_id, session_id))
                given = True
            known = bool(given) or _known_email(cur, tenant_id, session_id)
            conn.commit()
            cur.close()
        finally:
            conn.close()
    except Exception as e:
        print("⚠️ ask_email.addon:", e)
        return ""
    if known:
        return ("\n\nCUSTOMER'S EMAIL: we already have this customer's email address. Never ask for it again. Send "
                "quotations there unless the customer gives another address.")
    if asks >= MAX_ASKS:
        return ("\n\nCUSTOMER'S EMAIL: you have already asked for this customer's email twice. Never ask for it "
                "again as a contact detail in this conversation. One exception: if they want a quotation, you may ask once where "
                "to send it. If they say no, follow WHERE TO SEND IT.")
    if asks == 0:
        return (
            "\n\nASK FOR THE CUSTOMER'S EMAIL: in this reply, after you have helped with what they asked, ask "
            f"for their email with this line: \"{LINE}\" Keep exactly this meaning and reason; you may adjust the "
            "words slightly so it reads naturally, and write it in the language of your reply. Never give any "
            "other reason (no offers, news or marketing). Never ask if the customer already gave an email in this "
            "conversation. When you ask for the email, ask no other question in the same reply. If this reply "
            "already has to ask something else, ask for the email in your next reply instead. If the customer wants a "
            "quotation, don't use this line: follow WHERE TO SEND IT instead, without the mark below. "
            f"In the reply that asks for the email, put {ASK_TAG} at the very end (it is removed before "
            "the customer sees it)."
        )
    return (
        "\n\nCUSTOMER'S EMAIL (asked once, not given): ask ONE more time, and only in a reply where you give "
        "or have something real to send them (prices, product or booking details), for example: "
        "\"I've got the prices for you. What email shall I send them to?\" Still give that information here in "
        "the chat too. Never ask in your reply to them saying no, never give any other reason, and ask no other "
        "question in that reply. If this reply has nothing real to send, do not ask. If the customer wants a "
        "quotation, follow WHERE TO SEND IT instead, without the mark below. In the reply that asks, "
        f"put {ASK_TAG} at the very end (it is removed before the customer sees it)."
    )


def after_reply(tenant_id: int, session_id: str, answer: str) -> str:
    """Takes the mark out of the AI's reply and counts the ask. Never raises."""
    if not answer or "PHIXTRA_ASKED_EMAIL" not in answer:
        return answer
    clean = _TAG_ANY.sub("", answer).rstrip()
    session_id = str(session_id or "")
    if not session_id or _skip(session_id):
        return clean
    try:
        conn = get_db_connection()
        if conn:
            try:
                cur = conn.cursor()
                ensure_table(cur)
                cur.execute("""INSERT INTO chat_email_asks (tenant_id, session_id, asks, last_ask_at) VALUES (%s,%s,1,NOW())
                               ON CONFLICT (tenant_id, session_id) DO UPDATE
                                  SET asks=LEAST(chat_email_asks.asks + 1, %s), last_ask_at=NOW()
                                WHERE chat_email_asks.given_at IS NULL""", (tenant_id, session_id, MAX_ASKS))
                conn.commit()
                cur.close()
            finally:
                conn.close()
    except Exception as e:
        print("⚠️ ask_email.after_reply:", e)
    return clean


# ── Code check (16 Dec 2026): asking for the email is an "Always followed" rule.
# If the AI was told to ask in this reply and didn't (no mark), and the reply
# asks nothing else, the code adds the line itself, in the customer's language.
LINES = {
    "en": LINE,
    "fr": "Au cas où nous perdrions la connexion, puis-je avoir votre adresse e-mail pour pouvoir vous recontacter ?",
    "es": "Por si perdemos la conexión, ¿me podría dar su correo electrónico para poder volver a contactarle?",
    "pt": "Caso percamos a ligação, pode dar-me o seu email para que eu possa voltar a contactá-lo?",
    "ar": "في حال انقطع الاتصال، هل يمكنني الحصول على بريدك الإلكتروني حتى أتمكن من التواصل معك لاحقًا؟",
}
_TAGS = re.compile(r"<<<.*?>>>", re.S)


# A quotation is being talked about, or the email was already asked for: the "lose connection" line is not added.
_QUOTE_WORDS = re.compile(r"\bquot(?:e|es|ed|ation|ations)\b|\bdevis\b|cotiza|presupuesto|cota[çc]|or[çc]amento|\bangebot|\bofferte|"
                          r"preventiv|عرض (?:ال)?سعر|عرض أسعار|التسعير", re.I)
_EMAIL_WORDS = re.compile(r"e-?mail|courriel|correo|\bposta elettronica|بريد", re.I)


def _not_now(message: str, answer: str, history: list) -> bool:
    said = [(str(m.get("role")), str(m.get("content") or "")) for m in (history or []) if isinstance(m, dict)]
    if any(_QUOTE_WORDS.search(t) for t in [message or "", answer or ""] + [c for _, c in said]):
        return True
    return any(r == "assistant" and _EMAIL_WORDS.search(c) for r, c in said)


def ensure_asked(tenant_id: int, session_id: str, message: str, answer: str, visitor: dict = None, history: list = None) -> str:
    """The reply, with the email line added when the AI skipped its first ask. Never raises."""
    session_id = str(session_id or "")
    if not answer or not session_id or _skip(session_id):
        return answer
    visible = _TAGS.sub("", answer).strip()
    if not visible or any(q in visible for q in ("?", "\u061f", "\uff1f")):
        return answer       # nothing to add to, or it asks something else: the AI asks next time
    if _not_now(message, _TAGS.sub("", answer), history):
        return answer       # WHERE TO SEND IT (quote_process.py) asks for it, or it was already asked
    try:
        conn = get_db_connection()
        if not conn:
            return answer
        try:
            cur = conn.cursor()
            ensure_table(cur)
            cur.execute("SELECT asks, given_at FROM chat_email_asks WHERE tenant_id=%s AND session_id=%s",
                        (tenant_id, session_id))
            row = cur.fetchone()
            asks, given = (int(row[0] or 0), row[1]) if row else (0, None)
            if asks or given or has_email(message) or has_email((visitor or {}).get("email") if isinstance(visitor, dict) else "") \
                    or _known_email(cur, tenant_id, session_id):
                return answer
            import reply_language
            lang = reply_language.detect(message or "")
            letters = [c for c in visible if c.isalpha()]
            if lang == "en" and letters and sum(1 for c in letters if ord(c) > 0x24F) / len(letters) > 0.3:
                return answer   # a language we have no line for: never force English into it
            line = LINES.get(lang) or LINE
            cut = answer.find("<<<")
            answer = (answer[:cut].rstrip() + "\n\n" + line + "\n" + answer[cut:]) if cut >= 0 \
                else (answer.rstrip() + "\n\n" + line)
            cur.execute("""INSERT INTO chat_email_asks (tenant_id, session_id, asks, last_ask_at) VALUES (%s,%s,1,NOW())
                           ON CONFLICT (tenant_id, session_id) DO UPDATE SET asks=chat_email_asks.asks+1, last_ask_at=NOW()
                           WHERE chat_email_asks.given_at IS NULL""", (tenant_id, session_id))
            conn.commit()
            cur.close()
            print(f"   📧 ask_email: the AI skipped the ask; the code added it (tenant {tenant_id}, {lang})")
        finally:
            conn.close()
    except Exception as e:
        print("⚠️ ask_email.ensure_asked:", e)
    return answer
