"""
email_channel.py — Channels › Email: Microsoft 365 (6 Dec 2026, approved
mock-up board 10 "Email.dc.html" on https://claude.ai/artifact/2RNAYMqR3ZCFDhx6GUv3n4).

One enquiries mailbox per business (decision A), e.g. sales@. It may be the
mailbox of the person who signs in, or a shared mailbox they can open in
Outlook (they type its address). Every minute the portal reads the emails
that arrived in that mailbox's Inbox folder since the last check and:

  * leaves out automatic emails (out-of-office, bounces, no-reply),
    newsletters, the business's own colleagues (same domain or a team
    member) and Junk (only the Inbox folder is read) — decision C;
  * keeps each email thread as one conversation (email_threads /
    email_messages, words encrypted at rest), with its attachments
    (inbox_files, channel 'email');
  * joins the customer to All Contacts and the Sales Pipeline: their open
    lead (or a new one) and its contact / company. Businesses with AI Lead
    Qualification also get the AI's reading of the email, and with Quotes &
    RFQ a request to quote, with the email's attachments on it;
  * asks the AI Agent for a reply (one AI message each, decision D). Reply
    mode 'approve' (default, decision B): the reply waits in Inbox › Email ›
    To approve. Mode 'auto': it is sent straight away from the mailbox, in
    the same email thread.

Emails the business sends itself from Outlook in a thread are read from Sent
Items: the AI Agent stops on that thread (same as Take over in the Inbox).
Only emails that arrive after connecting come in. Nothing is ever deleted
from the mailbox. This is separate from Integration › Microsoft 365
(mailbox_routes.py, each salesperson's own reply tracking).

Microsoft access: delegated sign-in with Mail.ReadWrite + Mail.Send (and the
.Shared versions when a shared mailbox is used); Microsoft's helpers are in
outlook_mail.py (same app registration and redirect address).
"""
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import psycopg2.extras
import requests

import data_crypto
import outlook_mail as M
from db import get_db_connection

SCOPES_OWN = "openid email profile offline_access User.Read Mail.ReadWrite Mail.Send"
SCOPES_SHARED = SCOPES_OWN + " Mail.ReadWrite.Shared Mail.Send.Shared"
CHECK_EVERY = timedelta(minutes=1)
MAX_PER_CHECK = 40
MAX_FILE = 25 * 1024 * 1024
AI_URL = os.getenv("AI_BACKEND_URL", "http://127.0.0.1:8000").rstrip("/")
KEY_PREFIX = "em:"
# Our own replies carry this hidden mark (a MAPI named property, never shown
# in Outlook), so Sent Items never mistakes them for the team's own replies.
SENT_MARK = "String {6b0e2a52-3c1f-4c55-9d1e-9a5c8f3e7b21} Name PhiXtraSent"
_READY = False

_SKIP_SENDER = re.compile(r"^(no-?reply|do-?not-?reply|mailer-daemon|postmaster|bounce[s]?|notifications?)[@+.-]", re.I)


def _db():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def ensure_tables():
    global _READY
    if _READY:
        return
    conn, cur = _db()
    try:
        cur.execute("SET LOCAL lock_timeout = '3s'")
        cur.execute("""CREATE TABLE IF NOT EXISTS email_channels (
            id BIGSERIAL PRIMARY KEY,
            tenant_id INTEGER NOT NULL,
            user_key VARCHAR(40),              -- the person who uses it (owner:<id> / team:<id>), 8 Dec 2026
            email VARCHAR(255),                -- the mailbox customers write to
            signin_email VARCHAR(255),         -- who signed in (same as email unless shared)
            display_name VARCHAR(160),
            provider_user_id VARCHAR(80),
            shared BOOLEAN NOT NULL DEFAULT FALSE,
            scopes TEXT,
            refresh_token_enc TEXT,
            access_token_enc TEXT,
            access_expires_at TIMESTAMPTZ,
            status VARCHAR(20) NOT NULL DEFAULT 'active',   -- active | reconnect | disconnected
            last_error TEXT,
            reply_mode VARCHAR(10) NOT NULL DEFAULT 'approve',  -- approve | auto
            in_watermark TIMESTAMPTZ,
            sent_watermark TIMESTAMPTZ,
            next_check_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_checked_at TIMESTAMPTZ,
            last_customer_at TIMESTAMPTZ,
            setup_done_at TIMESTAMPTZ,
            test_received_at TIMESTAMPTZ,
            connected_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            connected_by VARCHAR(160),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        cur.execute("""CREATE TABLE IF NOT EXISTS email_threads (
            id BIGSERIAL PRIMARY KEY,
            tenant_id INTEGER NOT NULL,
            channel_id BIGINT NOT NULL,
            conversation_id VARCHAR(400) NOT NULL,
            customer_email VARCHAR(255) NOT NULL,
            customer_name VARCHAR(200),
            subject TEXT,
            lead_id BIGINT,
            contact_id BIGINT,
            ai_stopped BOOLEAN NOT NULL DEFAULT FALSE,
            stopped_by VARCHAR(160),
            needs_reply BOOLEAN NOT NULL DEFAULT TRUE,
            last_in_at TIMESTAMPTZ,
            last_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (tenant_id, channel_id, conversation_id))""")
        # 8 Dec 2026: several connected emails per business, one per person.
        cur.execute("ALTER TABLE email_channels ADD COLUMN IF NOT EXISTS user_key VARCHAR(40)")
        # Guardrail (10 Dec 2026): your AI Agent handed this email to the team;
        # it stays quiet on the thread until someone replies.
        cur.execute("ALTER TABLE email_threads ADD COLUMN IF NOT EXISTS handover_at TIMESTAMPTZ")
        cur.execute("ALTER TABLE email_channels DROP CONSTRAINT IF EXISTS email_channels_tenant_id_key")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS email_channels_person_uq ON email_channels (tenant_id, user_key)")
        cur.execute("ALTER TABLE email_threads DROP CONSTRAINT IF EXISTS email_threads_tenant_id_conversation_id_key")
        cur.execute("""DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='email_threads_tenant_channel_conv_key') THEN
                ALTER TABLE email_threads ADD CONSTRAINT email_threads_tenant_channel_conv_key
                    UNIQUE (tenant_id, channel_id, conversation_id);
            END IF; END $$""")
        cur.execute("CREATE INDEX IF NOT EXISTS email_threads_list_idx ON email_threads (tenant_id, last_at DESC)")
        cur.execute("""CREATE TABLE IF NOT EXISTS email_messages (
            id BIGSERIAL PRIMARY KEY,
            tenant_id INTEGER NOT NULL,
            thread_id BIGINT NOT NULL,
            graph_id VARCHAR(400),
            internet_message_id VARCHAR(600),
            direction VARCHAR(4) NOT NULL,          -- in | out
            author VARCHAR(10) NOT NULL,            -- customer | ai | staff | outlook
            sent_by VARCHAR(160),
            subject TEXT,
            body_enc TEXT,
            status VARCHAR(10) NOT NULL,            -- received | pending | sent | discarded | failed
            error TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            sent_at TIMESTAMPTZ)""")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS email_messages_graph_uq ON email_messages (tenant_id, graph_id) WHERE graph_id IS NOT NULL")
        cur.execute("CREATE INDEX IF NOT EXISTS email_messages_thread_idx ON email_messages (thread_id, created_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS email_messages_imid_idx ON email_messages (tenant_id, internet_message_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS email_messages_pending_idx ON email_messages (tenant_id) WHERE status='pending'")
        # Requests to quote made from an email keep the email's attachments.
        cur.execute("""CREATE TABLE IF NOT EXISTS quote_request_files (
            id BIGSERIAL PRIMARY KEY,
            tenant_id INTEGER NOT NULL,
            request_id BIGINT NOT NULL,
            token VARCHAR(64) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (request_id, token))""")
        conn.commit()
        _READY = True
    except Exception as e:
        conn.rollback()
        print("⚠️ email_channel tables:", e)
    finally:
        cur.close(); conn.close()


# ── the business's channel ──────────────────────────────────────────────────

def viewer_key():
    """The logged-in person ('owner:<id>' / 'team:<id>'), or None outside a request."""
    try:
        from flask import has_request_context, session
        if not has_request_context() or not session.get("portal_logged_in"):
            return None
        tm = session.get("team_member_id")
        return f"team:{int(tm)}" if tm else f"owner:{int(session.get('customer_id'))}"
    except Exception:
        return None


def get_channel(tenant_id: int, user_key: str = None):
    """A person's connected email (default: whoever is logged in)."""
    ensure_tables()
    user_key = user_key or viewer_key()
    if not user_key:
        return None
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM email_channels WHERE tenant_id=%s AND user_key=%s", (tenant_id, user_key))
        return cur.fetchone()
    finally:
        cur.close(); conn.close()


def channels(tenant_id: int) -> list:
    """Every connected email of the business (Channels › Email list)."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT * FROM email_channels WHERE tenant_id=%s AND status <> 'disconnected'
                        ORDER BY connected_at, id""", (tenant_id,))
        return cur.fetchall()
    finally:
        cur.close(); conn.close()


def active_for(cur, tenant_id: int, user_key: str):
    """That person's connected email when it works, else None."""
    if not user_key:
        return None
    cur.execute("SELECT * FROM email_channels WHERE tenant_id=%s AND user_key=%s AND status='active'", (tenant_id, user_key))
    return cur.fetchone()


def _mine_sql(alias: str = "t"):
    """SQL + args so a person sees only the emails of the email they connected."""
    k = viewer_key()
    if not k:
        return "", []
    return (f" AND {alias}.channel_id IN (SELECT id FROM email_channels WHERE tenant_id={alias}.tenant_id AND user_key=%s)",
            [k])


def menu_state(tenant_id: int):
    """'on', 'fix' (emails have stopped: reconnect) or None. For the side menu."""
    try:
        conn, cur = _db()
        try:
            cur.execute("SELECT to_regclass('email_channels') IS NOT NULL AS ok")
            if not cur.fetchone()["ok"]:
                return None
            cur.execute("SELECT status FROM email_channels WHERE tenant_id=%s AND status <> 'disconnected'", (tenant_id,))
            rows = cur.fetchall()
            mine = None
            k = viewer_key()
            if k:
                cur.execute("SELECT status FROM email_channels WHERE tenant_id=%s AND user_key=%s", (tenant_id, k))
                mine = cur.fetchone()
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print("⚠️ email_channel menu_state:", e)
        return None
    if not rows:
        return None
    if mine and mine["status"] == "reconnect":
        return "fix"
    return "on"


def used_by_other(tenant_id: int, mailbox: str, user_key: str):
    """The name of someone else already using this email, or None."""
    conn, cur = _db()
    try:
        cur.execute("""SELECT connected_by FROM email_channels WHERE tenant_id=%s AND lower(email)=lower(%s)
                         AND status <> 'disconnected' AND COALESCE(user_key,'') <> %s LIMIT 1""",
                    (tenant_id, mailbox, user_key or ""))
        r = cur.fetchone()
        return (r["connected_by"] or "someone on your team") if r else None
    finally:
        cur.close(); conn.close()


def save_connection(tenant_id: int, who: dict, mailbox: str, shared: bool, tok: dict, scopes: str,
                    by_label: str, encrypt, user_key: str) -> None:
    """After Microsoft sign-in, for the person who connected it. A different
    mailbox starts fresh (only emails from now on); the same one carries on."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""
            INSERT INTO email_channels (tenant_id, user_key, email, signin_email, display_name, provider_user_id, shared, scopes,
                   refresh_token_enc, access_token_enc, access_expires_at, status, last_error,
                   in_watermark, sent_watermark, next_check_at, connected_at, connected_by, updated_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'active',NULL,NOW(),NOW(),NOW(),NOW(),%s,NOW())
            ON CONFLICT (tenant_id, user_key) DO UPDATE SET
                signin_email=EXCLUDED.signin_email, display_name=EXCLUDED.display_name,
                provider_user_id=EXCLUDED.provider_user_id, shared=EXCLUDED.shared, scopes=EXCLUDED.scopes,
                refresh_token_enc=EXCLUDED.refresh_token_enc, access_token_enc=EXCLUDED.access_token_enc,
                access_expires_at=EXCLUDED.access_expires_at, status='active', last_error=NULL,
                next_check_at=NOW(), updated_at=NOW(), connected_by=EXCLUDED.connected_by,
                in_watermark = CASE WHEN lower(email_channels.email) = lower(EXCLUDED.email)
                                     AND email_channels.status <> 'disconnected'
                                    THEN email_channels.in_watermark ELSE NOW() END,
                sent_watermark = CASE WHEN lower(email_channels.email) = lower(EXCLUDED.email)
                                       AND email_channels.status <> 'disconnected'
                                      THEN email_channels.sent_watermark ELSE NOW() END,
                setup_done_at = CASE WHEN lower(email_channels.email) = lower(EXCLUDED.email)
                                     THEN email_channels.setup_done_at END,
                test_received_at = CASE WHEN lower(email_channels.email) = lower(EXCLUDED.email)
                                        THEN email_channels.test_received_at END,
                connected_at = CASE WHEN lower(email_channels.email) = lower(EXCLUDED.email)
                                     AND email_channels.status <> 'disconnected'
                                    THEN email_channels.connected_at ELSE NOW() END,
                email=EXCLUDED.email""",
            (tenant_id, user_key, mailbox.lower(), who["email"], who["name"], who["id"], shared, scopes,
             encrypt(tok.get("refresh_token") or ""), encrypt(tok["access_token"]), tok["expires_at"],
             (by_label or "")[:160]))
        conn.commit()
    finally:
        cur.close(); conn.close()


def set_reply_mode(tenant_id: int, mode: str, user_key: str = None) -> bool:
    if mode not in ("approve", "auto"):
        return False
    conn, cur = _db()
    try:
        cur.execute("UPDATE email_channels SET reply_mode=%s, updated_at=NOW() WHERE tenant_id=%s AND user_key=%s",
                    (mode, tenant_id, user_key or viewer_key()))
        conn.commit()
        return cur.rowcount > 0
    finally:
        cur.close(); conn.close()


def finish_setup(tenant_id: int, user_key: str = None) -> None:
    conn, cur = _db()
    try:
        cur.execute("UPDATE email_channels SET setup_done_at=COALESCE(setup_done_at, NOW()) WHERE tenant_id=%s AND user_key=%s",
                    (tenant_id, user_key or viewer_key()))
        conn.commit()
    finally:
        cur.close(); conn.close()


def disconnect(tenant_id: int, user_key: str = None) -> None:
    """Stops reading this person's mailbox. Emails already in the Inbox stay."""
    conn, cur = _db()
    try:
        cur.execute("""UPDATE email_channels SET status='disconnected', refresh_token_enc=NULL, access_token_enc=NULL,
                              access_expires_at=NULL, last_error=NULL, updated_at=NOW() WHERE tenant_id=%s AND user_key=%s""",
                    (tenant_id, user_key or viewer_key()))
        conn.commit()
    finally:
        cur.close(); conn.close()


# ── Microsoft Graph, for /me or a shared mailbox ────────────────────────────

def _base(ch) -> str:
    return f"{M.GRAPH}/users/{quote(ch['email'], safe='@.')}" if ch.get("shared") else f"{M.GRAPH}/me"


def _req(token: str, method: str, url: str, params=None, body=None, text_body=True) -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    if text_body:
        headers["Prefer"] = 'outlook.body-content-type="text"'
    try:
        r = requests.request(method, url, params=params, json=body, timeout=M.TIMEOUT, headers=headers)
    except requests.RequestException as e:
        raise M.GraphError("temporary", f"Could not reach Microsoft: {e}")
    if r.status_code == 401:
        raise M.GraphError("reconnect", "Microsoft no longer accepts this sign-in. Reconnect Microsoft 365.")
    if r.status_code == 403:
        # Not a sign-out: this account isn't allowed to do this (e.g. no
        # "Send As" on a shared mailbox). check() decides what it means.
        raise M.GraphError("denied", "Microsoft didn't allow this for the mailbox. Ask your IT to give you full access "
                                     "and Send As permission on it in Microsoft 365, then try again.")
    if r.status_code == 404:
        raise M.GraphError("gone", "Microsoft couldn't find that email.")
    if r.status_code not in (200, 201, 202, 204):
        raise M.GraphError("temporary", f"Microsoft returned {r.status_code}: {r.text[:200]}")
    return r.json() if r.content and r.headers.get("content-type", "").startswith("application/json") else {}


def check_mailbox_access(token: str, mailbox: str, shared: bool) -> None:
    """Raises GraphError when the signed-in person can't open that mailbox."""
    base = f"{M.GRAPH}/users/{quote(mailbox, safe='@.')}" if shared else f"{M.GRAPH}/me"
    _req(token, "GET", f"{base}/mailFolders/inbox", {"$select": "id"})


def _access_token(cur, ch, decrypt, encrypt) -> str:
    now = datetime.now(timezone.utc)
    if ch["access_token_enc"] and ch["access_expires_at"] and ch["access_expires_at"] > now:
        tok = decrypt(ch["access_token_enc"])
        if tok:
            return tok
    rt = decrypt(ch["refresh_token_enc"] or "")
    if not rt:
        raise M.GraphError("reconnect", "Microsoft no longer accepts this sign-in. Reconnect Microsoft 365.")
    t = M.refresh(rt, ch.get("scopes") or SCOPES_OWN)
    cur.execute("""UPDATE email_channels SET access_token_enc=%s, access_expires_at=%s,
                       refresh_token_enc=COALESCE(%s, refresh_token_enc), updated_at=NOW() WHERE id=%s""",
                (encrypt(t["access_token"]), t["expires_at"],
                 encrypt(t["refresh_token"]) if t.get("refresh_token") else None, ch["id"]))
    cur.connection.commit()
    return t["access_token"]


def _addr(x) -> tuple:
    a = (x or {}).get("emailAddress") or {}
    return (a.get("address") or "").strip().lower(), (a.get("name") or "").strip()


def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


_AUTO_SUBJECT = M._AUTO_SUBJECT


def _is_automatic_or_bulk(token: str, base: str, msg: dict) -> bool:
    """Out-of-office, bounces, newsletters and mailing lists."""
    if _AUTO_SUBJECT.search(msg.get("subject") or ""):
        return True
    sender, _ = _addr(msg.get("from"))
    if _SKIP_SENDER.search(sender):
        return True
    try:   # platform notices (LinkedIn, PayPal, Xero …) are automatic emails too
        import lead_qualify as _lq
        if _lq._SKIP_SENDER.search(sender) or _lq._SKIP_DOMAINS.search(sender.split("@")[-1]):
            return True
    except Exception:
        pass
    try:
        d = _req(token, "GET", f"{base}/messages/{msg['id']}", {"$select": "internetMessageHeaders"})
    except M.GraphError:
        return False
    for h in d.get("internetMessageHeaders") or []:
        name, value = (h.get("name") or "").lower(), (h.get("value") or "").lower()
        if name == "auto-submitted" and value and value != "no":
            return True
        if name in ("x-autoreply", "x-autorespond", "list-unsubscribe", "list-id"):
            return True
        if name == "precedence" and value in ("auto_reply", "bulk", "junk", "list"):
            return True
    return False


def _clean_text(t: str, limit: int = 20000) -> str:
    t = (t or "").replace("\r", "")
    t = re.sub(r"[ \t]+\n", "\n", t)
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    return t[:limit]


def _attachments(token: str, base: str, msg_id: str) -> list:
    """[(name, bytes)] for real file attachments (not inline logos)."""
    out = []
    try:
        d = _req(token, "GET", f"{base}/messages/{msg_id}/attachments",
                 {"$select": "id,name,contentType,size,isInline"})
    except M.GraphError as e:
        print("⚠️ email attachments list:", e)
        return out
    for a in d.get("value") or []:
        if a.get("@odata.type") != "#microsoft.graph.fileAttachment" or a.get("isInline"):
            continue
        if int(a.get("size") or 0) > MAX_FILE + 1024 * 1024:
            continue
        try:
            full = _req(token, "GET", f"{base}/messages/{msg_id}/attachments/{a['id']}")
            import base64
            data = base64.b64decode(full.get("contentBytes") or "")
            if data:
                out.append((a.get("name") or "file", data))
        except Exception as e:
            print("⚠️ email attachment read:", e)
    return out


def _pictures(token: str, base: str, msg_id: str) -> list:
    """Image to Quotation phase 2 (13 Dec 2026): [(name, bytes)] for every
    picture in the email, attached OR pasted in the text (inline). Graph's
    hasAttachments leaves pasted pictures out, so this always asks."""
    out = []
    try:
        d = _req(token, "GET", f"{base}/messages/{msg_id}/attachments",
                 {"$select": "id,name,contentType,size,isInline"})
    except M.GraphError as e:
        print("⚠️ email pictures list:", e)
        return out
    import base64
    for a in d.get("value") or []:
        if a.get("@odata.type") != "#microsoft.graph.fileAttachment":
            continue
        ctype = (a.get("contentType") or "").lower()
        name = a.get("name") or "photo"
        if not (ctype.startswith("image/") or name.lower().rsplit(".", 1)[-1] in ("jpg", "jpeg", "png", "heic", "heif")):
            continue
        if int(a.get("size") or 0) > MAX_FILE + 1024 * 1024:
            continue
        try:
            full = _req(token, "GET", f"{base}/messages/{msg_id}/attachments/{a['id']}")
            data = base64.b64decode(full.get("contentBytes") or "")
            if data:
                out.append((name, data))
        except Exception as e:
            print("⚠️ email picture read:", e)
    return out


def _photo_enquiry(tenant_id: int, thread_id: int, msg_row: int, sender: str, pictures: list):
    """Customer photos of one email join the thread's open photo enquiry and
    get one reply; signature logos are left out. Returns (tokens kept, the AI
    Agent's note or None, sha256 of every picture handled: kept or a logo)."""
    import hashlib
    import photo_intake as _pi
    st = _pi.settings()
    import customer_files as CF
    eid, tokens, handled, refused = None, [], set(), None
    for name, data in pictures:
        sha = hashlib.sha256(data or b"").hexdigest()
        if not (CF.is_doc(name) or CF.is_refused(name)):
            try:
                name, data, _conv = _pi.to_jpeg_if_heic(name, data)
            except ValueError as e:
                print("⚠️ email photo:", e)
                continue
            if _pi.is_signature_logo(tenant_id, sender, data, st):
                handled.add(sha)
                continue
        added = _pi.add_photo(tenant_id, "email", f"{KEY_PREFIX}{thread_id}", name, data, customer_ref=sender,
                              source_ref=f"em:{msg_row}")
        if added.get("ok") and added.get("kept"):
            handled.add(sha)
            eid = added["enquiry_id"]
            if added.get("token"):
                tokens.append(added["token"])
        elif added.get("ok"):
            handled.add(sha)        # over the 10-photo limit: counted, not kept
            eid = added["enquiry_id"]
        elif added.get("refuse"):
            refused = refused or name
    if not eid:
        return tokens, (CF.refuse_note(refused) if refused else None), handled
    enq = _pi.close(eid)
    note = _pi.ai_note(enq, "email") if enq else None
    if note and refused:
        note += "\n\n" + CF.refuse_note(refused)
    return tokens, note, handled


# ── reading the mailbox ─────────────────────────────────────────────────────

def _colleague(cur, tenant_id: int, ch: dict, sender: str) -> bool:
    own = (ch.get("email") or "").split("@")[-1]
    signin = (ch.get("signin_email") or "").split("@")[-1]
    dom = sender.split("@")[-1]
    if not dom or sender in ((ch.get("email") or "").lower(), (ch.get("signin_email") or "").lower()):
        return True
    if dom in (own, signin):
        return True
    cur.execute("SELECT 1 FROM team_members WHERE tenant_id=%s AND lower(email)=%s LIMIT 1", (tenant_id, sender))
    return bool(cur.fetchone())


def _thread_for(cur, ch, conv_id: str, sender: str, name: str, subject: str, when: datetime) -> dict:
    cur.execute("""INSERT INTO email_threads (tenant_id, channel_id, conversation_id, customer_email, customer_name,
                                              subject, needs_reply, last_in_at, last_at)
                   VALUES (%s,%s,%s,%s,%s,%s,TRUE,%s,%s)
                   ON CONFLICT (tenant_id, channel_id, conversation_id) DO UPDATE SET
                       needs_reply=TRUE, last_in_at=EXCLUDED.last_in_at,
                       last_at=GREATEST(email_threads.last_at, EXCLUDED.last_at),
                       customer_name=COALESCE(email_threads.customer_name, EXCLUDED.customer_name)
                   RETURNING *""",
                (ch["tenant_id"], ch["id"], conv_id[:400], sender, (name or "")[:200] or None,
                 (subject or "")[:1000], when, when))
    return cur.fetchone()


def _link_crm(ch, thread: dict, msg: dict, sender: str, name: str, received: datetime, body: str, token: str) -> dict:
    """Every customer who emails is on All Contacts and the Sales Pipeline
    (user, 6 Dec 2026: MUST). AI Lead Qualification (when on the plan) reads
    the email first: it fills the lead and makes a request to quote. Then the
    customer's lead is made if there still isn't one, and joined to a contact.
    Returns {"lead_id", "contact_id", "quote_request"}."""
    tenant_id = ch["tenant_id"]
    out = {}
    mb_like = {"id": -int(ch["id"]), "tenant_id": tenant_id, "email": ch["email"],
               "owner_key": ch.get("user_key"), "owner_label": ch.get("connected_by") or ch["email"],
               "shared": bool(ch.get("shared"))}
    try:
        import lead_qualify
        done = lead_qualify.on_inbox_email(mb_like, msg, sender, received, token,
                                           body=body, checked=True, record_name=name,
                                           session_id=f"em-{tenant_id}-{thread['id']}") or {}
        if done.get("lead_id"):
            out["lead_id"] = done["lead_id"]
            out["recorded"] = True
        if done.get("quote_request"):
            out["quote_request"] = done["quote_request"]
    except Exception as e:
        print("⚠️ email_channel AI qualification:", e)
    conn, cur = _db()
    try:
        import lead_qualify
        lead_id = out.get("lead_id")
        if not lead_id and thread.get("lead_id"):
            cur.execute(f"SELECT {lead_qualify._LEAD_COLS} FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s",
                        (thread["lead_id"], tenant_id))
            old = cur.fetchone()
            if old and lead_qualify._is_open(old):
                lead_id = old["id"]       # a closed / Won deal: find or make the customer's open lead below
        if not lead_id:
            m = lead_qualify.find_buyer(cur, tenant_id, [sender])
            if m.get("lead") and lead_qualify._is_open(m["lead"]):
                lead_id = m["lead"]["id"]
            else:
                like = m.get("lead") or m.get("company_lead")
                person = name if name and "@" not in name else None
                cur.execute("""INSERT INTO merchant_pipeline_leads
                                 (tenant_id, customer_name, contact_person, email, stage, contact_channel, source,
                                  company_id, notes)
                               VALUES (%s,%s,%s,%s,'new_lead','email','email',%s,%s) RETURNING id""",
                            (tenant_id, ((like or {}).get("customer_name") or person or sender)[:300],
                             (person or "")[:200] or None, sender, (like or {}).get("company_id"),
                             f"First email: {(msg.get('subject') or '')[:200]}"))
                lead_id = cur.fetchone()["id"]
                cur.execute("""INSERT INTO merchant_pipeline_stage_history (lead_id, from_stage, to_stage, changed_by, notes)
                               VALUES (%s,NULL,'new_lead',%s,%s)""",
                            (lead_id, "Email", f"Created from an email to {ch['email']}"))
            conn.commit()
        out["lead_id"] = lead_id
        if lead_id and not out.get("recorded"):
            cur.execute("SELECT wa_contact_id FROM merchant_pipeline_leads WHERE id=%s", (lead_id,))
            contact_id = (cur.fetchone() or {}).get("wa_contact_id")
            cur.execute("""INSERT INTO email_replies (tenant_id, mailbox_id, message_id, lead_id, contact_id, from_email,
                                                      subject, snippet, web_link, received_at)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                           ON CONFLICT (mailbox_id, message_id) DO NOTHING RETURNING id""",
                        (tenant_id, -int(ch["id"]), msg["id"][:255], lead_id, contact_id, sender,
                         (msg.get("subject") or "")[:500], M.reply_lines(body, 600), msg.get("webLink"), received))
            row = cur.fetchone()
            if row:
                cur.execute("""INSERT INTO email_events (tenant_id, lead_id, contact_id, email, kind, detail, actor, created_at)
                               VALUES (%s,%s,%s,%s,'enquiry',%s,%s,%s) RETURNING id""",
                            (tenant_id, lead_id, contact_id, sender, "Email to " + ch["email"],
                             "Channels › Email", received))
                cur.execute("UPDATE email_replies SET event_id=%s WHERE id=%s", (cur.fetchone()["id"], row["id"]))
            conn.commit()
    except Exception as e:
        conn.rollback()
        print("⚠️ email_channel lead:", e)
    finally:
        cur.close(); conn.close()
    if out.get("lead_id"):
        try:
            from portal_routes import _link_lead_to_contact_now
            out["contact_id"] = _link_lead_to_contact_now(tenant_id, int(out["lead_id"]))
        except Exception as e:
            print("⚠️ email_channel contact:", e)
    return out


def _save_files(tenant_id: int, thread_id: int, msg_row_id: int, files: list) -> list:
    """Keeps the email's attachments (same checks and store as Inbox files)."""
    import inbox_attach
    tokens = []
    for name, data in files:
        try:
            info, data2, err = inbox_attach.prepare(name, data)
            if err or not info:
                continue
            tok = inbox_attach.save(tenant_id, f"{KEY_PREFIX}{thread_id}", "email", info, data2, sent_by="Customer")
            inbox_attach.link(tok, f"em:{msg_row_id}")
            tokens.append(tok)
        except Exception as e:
            print("⚠️ email file save:", e)
    return tokens


def _files_on_request(tenant_id: int, request_id: int, tokens: list) -> None:
    if not tokens:
        return
    conn, cur = _db()
    try:
        for t in tokens:
            cur.execute("""INSERT INTO quote_request_files (tenant_id, request_id, token) VALUES (%s,%s,%s)
                           ON CONFLICT DO NOTHING""", (tenant_id, request_id, t))
        conn.commit()
    finally:
        cur.close(); conn.close()


def request_files(tenant_id: int, request_id: int) -> list:
    """[{token, url, name, size}] for Quotations › request page."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT f.token, i.filename, i.ext, i.size_bytes FROM quote_request_files f
                       JOIN inbox_files i ON i.token = f.token AND i.tenant_id = f.tenant_id
                       WHERE f.tenant_id=%s AND f.request_id=%s ORDER BY f.id""", (tenant_id, request_id))
        import inbox_attach
        return [{"token": r["token"], "name": r["filename"], "ext": r["ext"],
                 "size": inbox_attach.size_words(r["size_bytes"])} for r in cur.fetchall()]
    except Exception as e:
        conn.rollback()
        print("⚠️ request_files:", e)
        return []
    finally:
        cur.close(); conn.close()


def _read_inbox(cur, ch, token: str) -> int:
    base = _base(ch)
    since = ch["in_watermark"] or ch["connected_at"]
    d = _req(token, "GET", f"{base}/mailFolders/inbox/messages", {
        "$filter": f"receivedDateTime ge {since.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "$orderby": "receivedDateTime asc",
        "$select": "id,conversationId,from,subject,bodyPreview,receivedDateTime,internetMessageId,hasAttachments,isDraft,webLink",
        "$top": str(MAX_PER_CHECK),
    })
    msgs = [m for m in d.get("value", []) if not m.get("isDraft")]
    found = 0
    newest = since
    for msg in msgs:
        received = _dt(msg["receivedDateTime"])
        newest = max(newest, received)
        cur.execute("SELECT 1 FROM email_messages WHERE tenant_id=%s AND graph_id=%s", (ch["tenant_id"], msg["id"]))
        if cur.fetchone():
            continue
        imid = (msg.get("internetMessageId") or "")[:600]
        if imid:
            cur.execute("SELECT 1 FROM email_messages WHERE tenant_id=%s AND internet_message_id=%s", (ch["tenant_id"], imid))
            if cur.fetchone():
                continue
        sender, name = _addr(msg.get("from"))
        if not sender or "@" not in sender or _colleague(cur, ch["tenant_id"], ch, sender):
            continue
        if _is_automatic_or_bulk(token, base, msg):
            continue
        try:
            full = _req(token, "GET", f"{base}/messages/{msg['id']}", {"$select": "uniqueBody,body"})
            body = _clean_text((full.get("uniqueBody") or {}).get("content") or (full.get("body") or {}).get("content") or "")
        except M.GraphError:
            body = msg.get("bodyPreview") or ""
        body = body or msg.get("bodyPreview") or ""
        # 10 Dec 2026: the name the email is signed with, not just the account's
        # name (a shared or someone else's mailbox); PHILIP → Philip.
        import contact_names as _cn
        _who = _cn.resolve(cur, ch["tenant_id"], sender, name, body)
        name, greet_name = _who["record"], _who["greet"]
        thread = _thread_for(cur, ch, msg.get("conversationId") or msg["id"], sender, name, msg.get("subject"), received)
        cur.execute("""INSERT INTO email_messages (tenant_id, thread_id, graph_id, internet_message_id, direction, author,
                                                   subject, body_enc, status, created_at)
                       VALUES (%s,%s,%s,%s,'in','customer',%s,%s,'received',%s) RETURNING id""",
                    (ch["tenant_id"], thread["id"], msg["id"], imid or None, (msg.get("subject") or "")[:1000],
                     data_crypto.enc(body), received))
        msg_row = cur.fetchone()["id"]
        # A newer email from the customer replaces a reply still waiting for approval.
        cur.execute("""UPDATE email_messages SET status='discarded', error='A newer email arrived'
                       WHERE thread_id=%s AND status='pending'""", (thread["id"],))
        cur.execute("""UPDATE email_channels SET last_customer_at=GREATEST(COALESCE(last_customer_at, %s), %s),
                              test_received_at=COALESCE(test_received_at, CASE WHEN setup_done_at IS NULL THEN NOW() END)
                       WHERE id=%s""", (received, received, ch["id"]))
        cur.connection.commit()
        found += 1

        files = _attachments(token, base, msg["id"]) if msg.get("hasAttachments") else []
        # 13 Dec 2026 (Image to Quotation phase 2): with the photo intake on, the
        # email's photos (attached and pasted) become one photo enquiry; other
        # files are kept as before.
        photo_tokens, photo_note = [], None
        try:
            import photo_intake as _pi
            if _pi.on_for(ch["tenant_id"]):
                import customer_files as _cf      # Excel, Word, CSV and PDF files too (31 Dec 2026)
                pics = _pictures(token, base, msg["id"]) + [f for f in files if _cf.is_doc(f[0]) or _cf.is_refused(f[0])]
                if pics:
                    photo_tokens, photo_note, handled = _photo_enquiry(ch["tenant_id"], thread["id"], msg_row,
                                                                       sender, pics)
                    import hashlib as _hl
                    files = [f for f in files if _hl.sha256(f[1] or b"").hexdigest() not in handled]
                elif (body or "").strip():
                    # phase 4 (13 Dec 2026): the customer's answer about the items read
                    # from their photos (the new part of the email only: uniqueBody)
                    ans = _pi.fit_answer(ch["tenant_id"], "email", f"{KEY_PREFIX}{thread['id']}", body[:2000])
                    if ans.get("awaiting") and ans.get("note"):
                        photo_note = ans["note"]
        except Exception as e:
            print("⚠️ email photo intake:", e)
        tokens = (_save_files(ch["tenant_id"], thread["id"], msg_row, files) if files else []) + photo_tokens
        # 11 Dec 2026: your AI Agent answers first, so the quote request follows
        # what it decided about each item (offered / could fit / outside).
        try:
            _ai_answer(cur, ch, thread, msg_row, body, msg.get("subject") or "", greet_name, token,
                       photo_note=photo_note)
        except Exception as e:
            cur.connection.rollback()
            print("⚠️ email AI answer:", e)
        crm = _link_crm(ch, thread, msg, sender, name, received, body, token)
        if crm.get("lead_id") or crm.get("contact_id"):
            cur.execute("UPDATE email_threads SET lead_id=COALESCE(%s, lead_id), contact_id=COALESCE(%s, contact_id) WHERE id=%s",
                        (crm.get("lead_id"), crm.get("contact_id"), thread["id"]))
            cur.connection.commit()
        qreq = crm.get("quote_request") or {}
        if qreq.get("id") and tokens:
            _files_on_request(ch["tenant_id"], int(qreq["id"]), tokens)
        thread = dict(thread, lead_id=crm.get("lead_id") or thread.get("lead_id"))
        try:   # 10 Dec 2026: who wrote it, on the contact (mock-up FfQn7UxUAJ2tnR1iRDmCKL)
            _cid = crm.get("contact_id") or thread.get("contact_id")
            _cn.note_account(cur, ch["tenant_id"], _cid, _who["account"])
            cur.connection.commit()
            if _who["check"]:
                _cn.ask(ch["tenant_id"], _who["check"], sender, thread["id"], ch["id"])
        except Exception as e:
            cur.connection.rollback()
            print("⚠️ email contact name:", e)
    cur.execute("UPDATE email_channels SET in_watermark=%s WHERE id=%s", (newest, ch["id"]))
    cur.connection.commit()
    return found


def _read_sent(cur, ch, token: str) -> None:
    """Emails the business sent itself from Outlook in a customer's thread:
    shown in the conversation, and the AI Agent stops on that thread."""
    base = _base(ch)
    since = ch["sent_watermark"] or ch["connected_at"]
    d = _req(token, "GET", f"{base}/mailFolders/sentitems/messages", {
        "$filter": f"sentDateTime ge {since.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "$orderby": "sentDateTime asc",
        "$select": "id,conversationId,internetMessageId,subject,sentDateTime,bodyPreview,from",
        "$expand": f"singleValueExtendedProperties($filter=id eq '{SENT_MARK}')",
        "$top": str(MAX_PER_CHECK),
    })
    newest = since
    for m in d.get("value", []):
        sent = _dt(m["sentDateTime"])
        newest = max(newest, sent)
        if m.get("singleValueExtendedProperties"):
            continue        # one of our own replies
        imid = (m.get("internetMessageId") or "")[:600]
        cur.execute("""SELECT 1 FROM email_messages WHERE tenant_id=%s AND (graph_id=%s OR (%s <> '' AND internet_message_id=%s))""",
                    (ch["tenant_id"], m["id"], imid, imid))
        if cur.fetchone():
            continue
        cur.execute("SELECT * FROM email_threads WHERE tenant_id=%s AND channel_id=%s AND conversation_id=%s",
                    (ch["tenant_id"], ch["id"], (m.get("conversationId") or "")[:400]))
        th = cur.fetchone()
        if not th:
            continue
        try:
            full = _req(token, "GET", f"{base}/messages/{m['id']}", {"$select": "uniqueBody,body"})
            body = _clean_text((full.get("uniqueBody") or {}).get("content") or (full.get("body") or {}).get("content") or "")
        except M.GraphError:
            body = m.get("bodyPreview") or ""
        _who, who_name = _addr(m.get("from"))
        cur.execute("""INSERT INTO email_messages (tenant_id, thread_id, graph_id, internet_message_id, direction, author,
                                                   sent_by, subject, body_enc, status, created_at, sent_at)
                       VALUES (%s,%s,%s,%s,'out','outlook',%s,%s,%s,'sent',%s,%s)""",
                    (ch["tenant_id"], th["id"], m["id"], imid or None, (who_name or "Outlook")[:160],
                     (m.get("subject") or "")[:1000], data_crypto.enc(body), sent, sent))
        cur.execute("""UPDATE email_messages SET status='discarded', error='Answered from Outlook'
                       WHERE thread_id=%s AND status='pending'""", (th["id"],))
        cur.execute("""UPDATE email_threads SET ai_stopped=TRUE, stopped_by=COALESCE(stopped_by, %s),
                              needs_reply = (last_in_at IS NOT NULL AND last_in_at > %s), last_at=GREATEST(last_at, %s),
                              handover_at=NULL
                       WHERE id=%s""", ("Replied from Outlook", sent, sent, th["id"]))
        import email_guard_alerts as _ega
        _ega.done(cur, th["id"])
        cur.connection.commit()
    cur.execute("UPDATE email_channels SET sent_watermark=%s WHERE id=%s", (newest, ch["id"]))
    cur.connection.commit()


# ── the AI Agent's reply ────────────────────────────────────────────────────

def _ai_state(tenant_id: int) -> str:
    """'on', or why the AI Agent doesn't answer: 'plan' (no AI on the plan /
    switched off) or 'not_ready' (About your business not turned on yet)."""
    conn, cur = _db()
    try:
        cur.execute("""SELECT COALESCE(p.slug,'free') AS slug, t.ai_enabled, t.is_demo,
                              COALESCE((to_jsonb(t)->>'ai_agent_ready')::boolean, TRUE) AS ready
                         FROM tenants t LEFT JOIN plans p ON p.id = t.plan_id WHERE t.id=%s""", (tenant_id,))
        r = cur.fetchone() or {}
    finally:
        cur.close(); conn.close()
    from portal_routes import AI_OFF_FREE_PLAN_SLUGS
    if r.get("slug") in AI_OFF_FREE_PLAN_SLUGS or r.get("ai_enabled") is False:
        return "plan"
    if r.get("ready") is False and not r.get("is_demo"):
        return "not_ready"
    return "on"


def _api_key(tenant_id: int):
    """The business's AI key; one is made for an email-only business."""
    conn, cur = _db()
    try:
        cur.execute("SELECT phixtra_api_key FROM wa_tenants WHERE tenant_id=%s AND active AND phixtra_api_key IS NOT NULL LIMIT 1", (tenant_id,))
        r = cur.fetchone()
        if r:
            return r["phixtra_api_key"]
        cur.execute("""SELECT api_key_plain FROM api_keys WHERE tenant_id=%s AND is_active
                         AND COALESCE(api_key_plain,'') <> '' ORDER BY id DESC LIMIT 1""", (tenant_id,))
        r = cur.fetchone()
        if r:
            return r["api_key_plain"]
        from portal_routes import _generate_api_key_and_hash
        plain, hashed = _generate_api_key_and_hash()
        # Same kind of key a WhatsApp sign-up gets: no expiry, the plan's AI
        # messages are the only limit (api_keys allows paid / trial / whatsapp).
        cur.execute("""INSERT INTO api_keys (tenant_id, api_key_hash, api_key_plain, is_active, website, key_type, tokens_used)
                       VALUES (%s,%s,%s,TRUE,NULL,'whatsapp',0)""", (tenant_id, hashed, plain))
        conn.commit()
        return plain
    finally:
        cur.close(); conn.close()


def _business_name(tenant_id: int) -> str:
    conn, cur = _db()
    try:
        cur.execute("SELECT name FROM tenants WHERE id=%s", (tenant_id,))
        return ((cur.fetchone() or {}).get("name") or "").strip()
    finally:
        cur.close(); conn.close()


def _email_addon(business: str, name: str, subject: str) -> str:
    first = (name or "").split()[0] if name and "@" not in name else ""
    return ("[Channel: this enquiry came by EMAIL" + (f" from {name}" if name else "") +
            (f', subject "{subject[:150]}"' if subject else "") + ". Write your answer as the body of an email reply: "
            f"start with \"{'Hi ' + first if first else 'Hello'},\" (if the email is clearly signed by a different "
            "person, greet the person who signed it), then short plain paragraphs. No markdown, no **bold**, "
            "no headings, no emojis, no product cards. Answer every question in the email. "
            "If you hand the customer over to the team, say a colleague will reply by email. "
            f"End with \"Kind regards,\" on its own line and then \"{business or 'The team'}\". "
            "Do not repeat the customer's email or add a subject line.]")


def _plain_to_html(text: str) -> str:
    import html as _h
    paras = [p for p in re.split(r"\n\s*\n", (text or "").strip()) if p.strip()]
    return "".join(f"<p>{_h.escape(p).replace(chr(10), '<br>')}</p>" for p in paras)


def _strip_md(text: str) -> str:
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", text or "")
    t = re.sub(r"(?m)^#{1,6}\s*", "", t)
    t = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 (\2)", t)
    return t.strip()


def _no_ai_reply(cur, ch, thread: dict, body: str, subject: str, name: str, token: str, plan_only: bool = False) -> None:
    """No AI replies on the plan, or they have run out (23 Dec 2026): the
    customer gets the fixed message once, straight away (whichever way AI
    Agent replies are sent: this one isn't written by AI), and the team is told
    the email needs its answer. plan_only: AI switched off; only when the plan
    itself has no AI replies."""
    tenant_id = ch["tenant_id"]
    chat_key = f"{ch['id']}:{(thread.get('customer_email') or '').strip().lower()}"
    try:
        r = requests.post(f"{AI_URL}/guardrail/no-ai-message", timeout=20,
                          json={"tenant_id": int(tenant_id), "channel": "email", "chat_key": chat_key,
                                "text": (body or subject or "")[:2000], "plan_only": plan_only},
                          headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")})
        r.raise_for_status()
        out = r.json()
    except Exception as e:
        print(f"⚠️ email no-AI message tenant={tenant_id}:", e)
        out = {"message": "", "applies": not plan_only}
    if not out.get("applies"):
        return      # the business switched its AI Agent off: the team answers, as before
    import email_guard_alerts as _ega
    _ega.alert(tenant_id, ch["id"], thread["id"], "no_ai", name or thread.get("customer_email") or "")
    msg = (out.get("message") or "").strip()
    if not msg:
        return      # this customer already had it
    first = (name or "").split()[0] if (name or "").strip() and "@" not in name else ""
    text = f"{'Hi ' + first if first else 'Hello'},\n\n{msg}\n\nKind regards,\n{_business_name(tenant_id) or 'The team'}"
    cur.execute("""INSERT INTO email_messages (tenant_id, thread_id, direction, author, sent_by, subject, body_enc, status)
                   VALUES (%s,%s,'out','ai','AI Agent',%s,%s,'sending') RETURNING id""",
                (tenant_id, thread["id"], ("Re: " + subject)[:1000] if subject else None, data_crypto.enc(text)))
    reply_id = cur.fetchone()["id"]
    cur.connection.commit()
    try:
        send_reply(cur, ch, thread, reply_id, text, token, by="AI Agent", keep_waiting=True)
    except Exception as e:
        print(f"⚠️ email no-AI message not sent tenant={tenant_id}:", e)
        try:
            cur.connection.rollback()
            cur.execute("UPDATE email_messages SET status='failed', error=%s WHERE id=%s AND status='sending'",
                        (str(e)[:500], reply_id))
            # Not sent, so the customer's next email may get it.
            cur.execute("DELETE FROM no_ai_notice WHERE tenant_id=%s AND channel='email' AND chat_key=%s",
                        (tenant_id, chat_key))
            cur.connection.commit()
        except Exception:
            pass


def _ai_answer(cur, ch, thread: dict, in_row: int, body: str, subject: str, name: str, token: str,
               photo_note: str = None) -> None:
    if thread.get("ai_stopped"):
        return
    tenant_id = ch["tenant_id"]
    # After a hand-over the AI Agent keeps answering (29 Dec 2026); the email stays
    # "Needs your reply" until someone in the team answers (send_reply).
    _st = _ai_state(tenant_id)
    if _st != "on":
        if _st == "plan":
            _no_ai_reply(cur, ch, thread, body, subject, name, token, plan_only=True)
        return      # the team answers from the Inbox
    key = _api_key(tenant_id)
    if not key:
        return
    msg = (f"Subject: {subject}\n\n" if subject else "") + (body or "")[:6000]
    payload = {"api_key": key, "message": msg, "session_id": f"em-{tenant_id}-{thread['id']}",
               "channel": "email", "system_addon": _email_addon(_business_name(tenant_id), name, subject)}
    if photo_note:
        payload["system_addon"] = (payload["system_addon"] or "") + "\n\n" + photo_note
    try:
        r = requests.post(f"{AI_URL}/chat", json=payload, timeout=120,
                          headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")})
        out = r.json() if r.ok else {}
        if not r.ok:
            print(f"⚠️ email AI reply tenant={tenant_id}: AI Agent answered {r.status_code}; the team answers this email")
    except Exception as e:
        print(f"⚠️ email AI reply tenant={tenant_id}:", e)
        return
    if out.get("quota_exceeded"):
        _no_ai_reply(cur, ch, thread, body, subject, name, token)
        return      # out of AI messages: the team answers
    import email_guard_alerts as _ega
    _who = name or thread.get("customer_email") or ""
    _handed = bool(out.get("handoff_triggered")) or bool(out.get("guardrail_held"))
    if _handed:
        cur.execute("UPDATE email_threads SET handover_at=NOW(), needs_reply=TRUE WHERE id=%s", (thread["id"],))
        cur.connection.commit()
    if out.get("guardrail_held"):
        # The fact check held the AI Agent's reply: nothing goes to the customer;
        # the team gets the email with a suggested reply (decision 3 + 7).
        _ega.alert(tenant_id, ch["id"], thread["id"], "held", _who)
        return
    reply = _strip_md((out.get("reply") or "").strip())
    if not reply:
        return
    auto = ch.get("reply_mode") == "auto"
    # Auto mode: 'sending' straight away, so nobody can also approve it from the Inbox.
    cur.execute("""INSERT INTO email_messages (tenant_id, thread_id, direction, author, sent_by, subject, body_enc, status)
                   VALUES (%s,%s,'out','ai','AI Agent',%s,%s,%s) RETURNING id""",
                (tenant_id, thread["id"], ("Re: " + subject)[:1000] if subject else None, data_crypto.enc(reply),
                 "sending" if auto else "pending"))
    reply_id = cur.fetchone()["id"]
    cur.connection.commit()
    if not auto:
        _ega.alert(tenant_id, ch["id"], thread["id"], "approve", _who)
    elif _handed:
        _ega.alert(tenant_id, ch["id"], thread["id"], "handover", _who)
    elif out.get("team_chased"):     # they ask again about what the team has: a reminder (31 Dec 2026)
        _ega.alert(tenant_id, ch["id"], thread["id"], "chased", _who)
    if auto:
        try:
            # Handed over to the team: the reply says a colleague will follow up,
            # and the email stays "Needs your reply".
            send_reply(cur, ch, thread, reply_id, reply, token, by="AI Agent",
                       keep_waiting=bool(out.get("handoff_triggered") or out.get("team_chased")))
        except Exception as e:
            print(f"⚠️ email AI auto-send tenant={tenant_id}:", e)
            try:
                cur.connection.rollback()
                cur.execute("UPDATE email_messages SET status='failed', error=%s WHERE id=%s AND status='sending'",
                            (str(e)[:500], reply_id))
                cur.connection.commit()
            except Exception:
                pass


def _drop_draft(token: str, base: str, draft_id: str) -> None:
    """A reply that couldn't be sent doesn't stay in the business's Drafts."""
    try:
        _req(token, "DELETE", f"{base}/messages/{draft_id}")
    except Exception:
        pass


def send_reply(cur, ch, thread: dict, reply_id, text: str, token: str, by: str, keep_waiting: bool = False,
               retry_on_fail: bool = False, extra_html: str = "", inline_images: list = None, html: str = None) -> None:
    """Sends from the mailbox in the customer's email thread (a reply to their
    latest email). reply_id = a pending row to send (approved), or None for a
    reply the team wrote. Raises GraphError."""
    base = _base(ch)
    cur.execute("""SELECT graph_id FROM email_messages WHERE thread_id=%s AND direction='in' AND graph_id IS NOT NULL
                   ORDER BY created_at DESC LIMIT 1""", (thread["id"],))
    last_in = cur.fetchone()
    if not last_in:
        raise M.GraphError("gone", "The customer's email is no longer in the mailbox.")
    draft = _req(token, "POST", f"{base}/messages/{last_in['graph_id']}/createReply", body={}, text_body=False)
    try:
        quoted = ((draft.get("body") or {}).get("content") or "")
        html = html or _plain_to_html(text)
        _req(token, "PATCH", f"{base}/messages/{draft['id']}", body={
            "body": {"contentType": "HTML", "content": f"<div>{html}</div>{extra_html or ''}{quoted}"},
            "toRecipients": [{"emailAddress": {"address": thread["customer_email"],
                                               "name": thread.get("customer_name") or thread["customer_email"]}}],
            "singleValueExtendedProperties": [{"id": SENT_MARK, "value": "1"}],
        }, text_body=False)
        for i in inline_images or []:     # an email signature picture, inside the email (8 Dec 2026)
            import base64
            _req(token, "POST", f"{base}/messages/{draft['id']}/attachments", body={
                "@odata.type": "#microsoft.graph.fileAttachment", "name": i.get("name") or "signature",
                "contentType": i["mime"], "contentBytes": base64.b64encode(i["data"]).decode(),
                "isInline": True, "contentId": i["cid"]}, text_body=False)
        d = _req(token, "GET", f"{base}/messages/{draft['id']}", {"$select": "internetMessageId,subject"})
    except M.GraphError:
        _drop_draft(token, base, draft["id"])
        raise
    imid = (d.get("internetMessageId") or "")[:600] or None
    if reply_id:
        cur.execute("""UPDATE email_messages SET internet_message_id=%s, body_enc=%s, sent_by=%s
                       WHERE id=%s""", (imid, data_crypto.enc(text), by[:160], reply_id))
    else:
        cur.execute("""INSERT INTO email_messages (tenant_id, thread_id, internet_message_id, direction, author, sent_by,
                                                   subject, body_enc, status)
                       VALUES (%s,%s,%s,'out','staff',%s,%s,%s,'sending') RETURNING id""",
                    (ch["tenant_id"], thread["id"], imid, by[:160], (d.get("subject") or "")[:1000], data_crypto.enc(text)))
        reply_id = cur.fetchone()["id"]
    cur.connection.commit()     # known as ours before it reaches Sent Items
    try:
        _req(token, "POST", f"{base}/messages/{draft['id']}/send", body={}, text_body=False)
    except M.GraphError as e:
        _drop_draft(token, base, draft["id"])
        # An approval goes back to "To approve" so it can be sent again;
        # anything else is shown as not sent.
        cur.execute("""UPDATE email_messages SET status = CASE WHEN author='ai' AND %s THEN 'pending' ELSE 'failed' END,
                              error=%s WHERE id=%s""", (bool(retry_on_fail), str(e)[:500], reply_id))
        cur.connection.commit()
        raise
    cur.execute("UPDATE email_messages SET status='sent', sent_at=NOW(), error=NULL WHERE id=%s", (reply_id,))
    cur.execute("""UPDATE email_messages SET status='discarded' WHERE thread_id=%s AND status='pending' AND id<>%s""",
                (thread["id"], reply_id))
    _ho_open = False
    if by.startswith("AI Agent"):
        # An AI Agent reply (sent or approved) while the AI handed this email
        # over: the email still needs the team's own answer (10 Dec 2026).
        cur.execute("SELECT handover_at FROM email_threads WHERE id=%s", (thread["id"],))
        _h = cur.fetchone()
        _ho_open = bool(_h and _h["handover_at"])
        keep_waiting = keep_waiting or _ho_open
    cur.execute("UPDATE email_threads SET needs_reply=%s, last_at=NOW() WHERE id=%s", (keep_waiting, thread["id"]))
    if _ho_open and by != "AI Agent":
        # The team approved the AI Agent's hand-over reply: the approval wait is
        # done, and the team is told the email still needs its answer.
        import email_guard_alerts as _ega
        _ega.done(cur, thread["id"])
        cur.connection.commit()
        _ega.alert(ch["tenant_id"], ch["id"], thread["id"], "handover",
                   thread.get("customer_name") or thread.get("customer_email") or "")
    elif not by.startswith("AI Agent"):
        # Someone replied: the hand-over is done and no reminder is due (10 Dec 2026).
        cur.execute("UPDATE email_threads SET handover_at=NULL WHERE id=%s", (thread["id"],))
        import email_guard_alerts as _ega
        _ega.done(cur, thread["id"])
        try:
            cur.execute("SAVEPOINT gr_close")
            cur.execute("""UPDATE guardrail_handover SET status='closed', closed_at=NOW()
                            WHERE tenant_id=%s AND session_id=%s AND status='open'""",
                        (ch["tenant_id"], f"em-{ch['tenant_id']}-{thread['id']}"))
            cur.execute("RELEASE SAVEPOINT gr_close")
        except Exception:
            cur.execute("ROLLBACK TO SAVEPOINT gr_close")
    elif keep_waiting is False:
        import email_guard_alerts as _ega
        _ega.done(cur, thread["id"])
    cur.connection.commit()


def send_new(cur, ch, to_email: str, to_name: str, subject: str, text: str, token: str, by: str,
             extra_html: str = "", inline_images: list = None, lead_id: int = None, html: str = None) -> None:
    """A new email from this mailbox (an AI Agent follow-up to a customer who
    hasn't emailed it). Saved as a conversation, so their reply lands in it
    and the AI Agent answers there. Raises GraphError."""
    base = _base(ch)
    draft = _req(token, "POST", f"{base}/messages", body={
        "subject": subject or "Following up",
        "body": {"contentType": "HTML", "content": f"<div>{html or _plain_to_html(text)}</div>{extra_html or ''}"},
        "toRecipients": [{"emailAddress": {"address": to_email, "name": to_name or to_email}}],
        "singleValueExtendedProperties": [{"id": SENT_MARK, "value": "1"}],
    }, text_body=False)
    try:
        for i in inline_images or []:
            import base64
            _req(token, "POST", f"{base}/messages/{draft['id']}/attachments", body={
                "@odata.type": "#microsoft.graph.fileAttachment", "name": i.get("name") or "signature",
                "contentType": i["mime"], "contentBytes": base64.b64encode(i["data"]).decode(),
                "isInline": True, "contentId": i["cid"]}, text_body=False)
        d = _req(token, "GET", f"{base}/messages/{draft['id']}", {"$select": "internetMessageId,conversationId,subject"})
    except M.GraphError:
        _drop_draft(token, base, draft["id"])
        raise
    cur.execute("""INSERT INTO email_threads (tenant_id, channel_id, conversation_id, customer_email, customer_name, subject,
                                              lead_id, needs_reply, last_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,FALSE,NOW())
                   ON CONFLICT (tenant_id, channel_id, conversation_id) DO UPDATE SET last_at=NOW() RETURNING id""",
                (ch["tenant_id"], ch["id"], (d.get("conversationId") or draft["id"])[:400], to_email.lower(),
                 (to_name or "")[:200] or None, (d.get("subject") or subject or "")[:1000], lead_id))
    th_id = cur.fetchone()["id"]
    cur.execute("""INSERT INTO email_messages (tenant_id, thread_id, internet_message_id, direction, author, sent_by,
                                               subject, body_enc, status)
                   VALUES (%s,%s,%s,'out','ai',%s,%s,%s,'sending') RETURNING id""",
                (ch["tenant_id"], th_id, (d.get("internetMessageId") or "")[:600] or None, by[:160],
                 (d.get("subject") or subject or "")[:1000], data_crypto.enc(text)))
    row_id = cur.fetchone()["id"]
    cur.connection.commit()     # known as ours before it reaches Sent Items
    try:
        _req(token, "POST", f"{base}/messages/{draft['id']}/send", body={}, text_body=False)
    except M.GraphError as e:
        _drop_draft(token, base, draft["id"])
        cur.execute("UPDATE email_messages SET status='failed', error=%s WHERE id=%s", (str(e)[:500], row_id))
        cur.connection.commit()
        raise
    cur.execute("UPDATE email_messages SET status='sent', sent_at=NOW() WHERE id=%s", (row_id,))
    cur.connection.commit()


# ── checking each mailbox every minute ──────────────────────────────────────

def check(channel_id: int) -> dict:
    from portal_routes import _decrypt_key, _encrypt_key
    conn, cur = _db()
    locked = False
    try:
        # One check of a mailbox at a time, even when a slow check (AI Agent
        # replies) runs past the next minute and another worker claims it.
        cur.execute("SELECT pg_try_advisory_lock(80612061, %s) AS ok", (int(channel_id),))
        locked = bool(cur.fetchone()["ok"])
        conn.commit()
        if not locked:
            return {"ok": True, "found": 0, "busy": True}
        cur.execute("SELECT * FROM email_channels WHERE id=%s", (channel_id,))
        ch = cur.fetchone()
        if not ch or ch["status"] != "active":
            return {"ok": False}
        try:
            token = _access_token(cur, ch, _decrypt_key, _encrypt_key)
            found = _read_inbox(cur, ch, token)
            cur.execute("SELECT * FROM email_channels WHERE id=%s", (channel_id,))
            ch = cur.fetchone()
            _read_sent(cur, ch, token)
        except M.GraphError as e:
            conn.rollback()
            if e.code in ("reconnect", "consent", "denied"):   # can't open the mailbox any more
                cur.execute("UPDATE email_channels SET status='reconnect', last_error=%s, updated_at=NOW() WHERE id=%s",
                            (str(e)[:500], channel_id))
            else:
                cur.execute("UPDATE email_channels SET last_error=%s WHERE id=%s", (str(e)[:500], channel_id))
            conn.commit()
            return {"ok": False, "error": str(e)}
        cur.execute("UPDATE email_channels SET last_checked_at=NOW(), last_error=NULL WHERE id=%s", (channel_id,))
        conn.commit()
        return {"ok": True, "found": found}
    except Exception as e:
        conn.rollback()
        print(f"⚠️ email channel {channel_id} check:", e)
        return {"ok": False, "error": "Couldn't check the mailbox."}
    finally:
        if locked:
            try:
                conn.rollback()
                cur.execute("SELECT pg_advisory_unlock(80612061, %s)", (int(channel_id),))
                conn.commit()
            except Exception:
                pass
        cur.close(); conn.close()


def _due() -> list:
    """Claimed with SKIP LOCKED + a moved next_check_at, so the portal's
    workers never read the same mailbox at once. Practice businesses skipped."""
    conn, cur = _db()
    try:
        cur.execute("""UPDATE email_channels SET next_check_at = NOW() + %s
                       WHERE id IN (SELECT c.id FROM email_channels c
                                    JOIN tenants tn ON tn.id = c.tenant_id AND NOT COALESCE(tn.is_training, FALSE)
                                    WHERE c.status='active' AND c.next_check_at <= NOW()
                                    ORDER BY c.next_check_at LIMIT 50 FOR UPDATE OF c SKIP LOCKED)
                       RETURNING id""", (CHECK_EVERY,))
        ids = [r["id"] for r in cur.fetchall()]
        conn.commit()
        return ids
    finally:
        cur.close(); conn.close()


def _loop():
    time.sleep(40)
    ensure_tables()
    while True:
        try:
            for cid in _due():
                check(cid)
        except Exception as e:
            print("⚠️ email channel checker:", e)
        try:
            import email_guard_alerts as _ega
            _ega.reminders()
        except Exception as e:
            print("⚠️ email wait reminders:", e)
        time.sleep(30)


if not getattr(threading, "_phixtra_email_channel_started", False):
    threading._phixtra_email_channel_started = True  # type: ignore[attr-defined]
    threading.Thread(target=_loop, daemon=True).start()


# ── Inbox ───────────────────────────────────────────────────────────────────

def _wait_words(since) -> str:
    if not since:
        return ""
    mins = max(int((datetime.now(timezone.utc) - since).total_seconds() // 60), 1)
    if mins < 60:
        return f"waiting {mins} min"
    if mins < 60 * 24:
        return f"waiting {mins // 60} h"
    return f"waiting {mins // (60 * 24)} d"


def conversations(tenant_id: int, can_see=None) -> list:
    """Every email thread, newest first, with its state:
    'approve' (a reply waits for approval), 'team' (needs your team), 'done'."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""
            SELECT t.*, p.id AS pending_id, p.created_at AS pending_at,
                   lm.body_enc AS last_body, lm.direction AS last_dir
              FROM email_threads t
              LEFT JOIN LATERAL (SELECT id, created_at FROM email_messages
                                  WHERE thread_id=t.id AND status='pending' ORDER BY id DESC LIMIT 1) p ON TRUE
              LEFT JOIN LATERAL (SELECT body_enc, direction FROM email_messages
                                  WHERE thread_id=t.id AND status IN ('received','sent','sending')
                                  ORDER BY created_at DESC LIMIT 1) lm ON TRUE
             WHERE t.tenant_id=%s""" + _mine_sql()[0] + """ ORDER BY t.last_at DESC LIMIT 300""", [tenant_id] + _mine_sql()[1])
        rows = cur.fetchall()
    except Exception as e:
        conn.rollback()
        print("⚠️ email conversations:", e)
        rows = []
    finally:
        cur.close(); conn.close()
    out = []
    for r in rows:
        key = f"{KEY_PREFIX}{r['id']}"
        if can_see and not can_see(key, r["customer_email"]):
            continue
        r = dict(r)
        r["key"] = key
        r["state"] = "approve" if r["pending_id"] else ("team" if r["needs_reply"] else "done")
        r["waiting_since"] = r["last_in_at"] if r["state"] != "done" else None
        r["wait_words"] = _wait_words(r["waiting_since"])
        r["preview"] = re.sub(r"\s+", " ", data_crypto.dec(r.pop("last_body")) or "")[:90]
        out.append(r)
    return out


def messages(tenant_id: int, thread_id: int) -> list:
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, direction, author, sent_by, subject, body_enc, status, error, created_at, sent_at
                         FROM email_messages WHERE tenant_id=%s AND thread_id=%s AND status <> 'discarded'
                        ORDER BY created_at, id""", (tenant_id, thread_id))
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        cur.close(); conn.close()
    import inbox_attach
    files = {}
    try:
        inbox_attach.ensure_table()
        conn, cur = _db()
        try:
            cur.execute("""SELECT log_ref, token, ext, kind, filename, size_bytes FROM inbox_files
                            WHERE tenant_id=%s AND log_ref = ANY(%s) ORDER BY id""",
                        (tenant_id, [f"em:{r['id']}" for r in rows]))
            for f in cur.fetchall():
                files.setdefault(f["log_ref"], []).append({
                    "url": inbox_attach.inbox_url(f["token"], f["ext"]), "kind": f["kind"], "name": f["filename"],
                    "size": inbox_attach.size_words(f["size_bytes"])})
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print("⚠️ email files:", e)
    for r in rows:
        r["body"] = data_crypto.dec(r.pop("body_enc")) or ""
        r["files"] = files.get(f"em:{r['id']}", [])
    return rows


def thread(tenant_id: int, thread_id: int):
    conn, cur = _db()
    try:
        sql, args = _mine_sql()
        cur.execute("SELECT * FROM email_threads t WHERE t.tenant_id=%s AND t.id=%s" + sql, [tenant_id, thread_id] + args)
        return cur.fetchone()
    finally:
        cur.close(); conn.close()


def waiting_counts(tenant_id: int, can_see=None) -> dict:
    """{"approve": replies waiting for approval, "team": emails needing a
    reply from the team, "total"} — for the Inbox's red numbers."""
    try:
        conn, cur = _db()
        try:
            cur.execute("SELECT to_regclass('email_threads') IS NOT NULL AS ok")
            if not cur.fetchone()["ok"]:
                return {"approve": 0, "team": 0, "total": 0}
            cur.execute("""SELECT t.id, t.customer_email,
                                  EXISTS(SELECT 1 FROM email_messages m WHERE m.thread_id=t.id AND m.status='pending') AS pend
                             FROM email_threads t WHERE t.tenant_id=%s AND t.needs_reply""" + _mine_sql()[0],
                        [tenant_id] + _mine_sql()[1])
            rows = cur.fetchall()
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print("⚠️ email waiting:", e)
        return {"approve": 0, "team": 0, "total": 0}
    a = t = 0
    for r in rows:
        if can_see and not can_see(f"{KEY_PREFIX}{r['id']}", r["customer_email"]):
            continue
        if r["pend"]:
            a += 1
        else:
            t += 1
    return {"approve": a, "team": t, "total": a + t}


def stop_ai(tenant_id: int, thread_id: int, by: str) -> None:
    conn, cur = _db()
    try:
        cur.execute("""UPDATE email_threads SET ai_stopped=TRUE, stopped_by=%s WHERE tenant_id=%s AND id=%s""",
                    (by[:160], tenant_id, thread_id))
        cur.execute("""UPDATE email_messages SET status='discarded', error=%s
                       WHERE tenant_id=%s AND thread_id=%s AND status='pending'""",
                    (f"Taken over by {by}"[:500], tenant_id, thread_id))
        conn.commit()
    finally:
        cur.close(); conn.close()


def team_send(tenant_id: int, thread_id: int, text: str, by: str, reply_id: int = None) -> tuple:
    """Send an approved reply (reply_id, possibly edited) or the team's own
    reply. (ok, message)."""
    from portal_routes import _decrypt_key, _encrypt_key
    text = (text or "").strip()
    if not text:
        return False, "Write a reply first."
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM email_threads WHERE tenant_id=%s AND id=%s", (tenant_id, thread_id))
        th = cur.fetchone()
        if not th:
            return False, "That email conversation is no longer here."
        cur.execute("SELECT * FROM email_channels WHERE tenant_id=%s AND id=%s", (tenant_id, th["channel_id"]))
        ch = cur.fetchone()
        if not ch or ch["status"] == "disconnected":
            return False, "This email isn't connected any more. Connect it on Channels › Email first."
        if ch["status"] != "active":
            return False, "Microsoft has signed this mailbox out. Reconnect it on Channels › Email, then send again."
        if reply_id:
            # Claimed in one step: two people pressing Send never send it twice.
            cur.execute("""UPDATE email_messages SET status='sending', error=NULL
                           WHERE id=%s AND thread_id=%s AND status='pending' RETURNING id""", (reply_id, thread_id))
            claimed = cur.fetchone()
            conn.commit()
            if not claimed:
                return False, "That reply was already sent or replaced by a newer email."
        else:
            # The team writes its own reply: the AI Agent stops on this thread.
            cur.execute("UPDATE email_threads SET ai_stopped=TRUE, stopped_by=COALESCE(stopped_by, %s) WHERE id=%s",
                        (by[:160], thread_id))
            conn.commit()
        try:
            token = _access_token(cur, ch, _decrypt_key, _encrypt_key)
            send_reply(cur, ch, th, reply_id, text, token, by=("AI Agent, approved by " + by) if reply_id else by,
                       retry_on_fail=bool(reply_id))
        except M.GraphError as e:
            if reply_id:   # not sent before the draft step: back to "To approve"
                cur.execute("UPDATE email_messages SET status='pending', error=%s WHERE id=%s AND status='sending'",
                            (str(e)[:500], reply_id))
                conn.commit()
            if e.code == "reconnect":
                cur.execute("UPDATE email_channels SET status='reconnect', last_error=%s WHERE id=%s", (str(e)[:500], ch["id"]))
                conn.commit()
            return False, str(e)
        except Exception as e:
            conn.rollback()
            print(f"⚠️ email send tenant={tenant_id}:", e)
            if reply_id:
                cur.execute("UPDATE email_messages SET status='pending', error=NULL WHERE id=%s AND status='sending'", (reply_id,))
                conn.commit()
            return False, "Couldn't send the email. Please try again."
        return True, f"Sent from {ch['email']}."
    finally:
        cur.close(); conn.close()


def next_to_approve(tenant_id: int, after_thread: int, can_see=None):
    """The next conversation with a reply waiting for approval (oldest wait first)."""
    for c in sorted([c for c in conversations(tenant_id, can_see) if c["state"] == "approve" and c["id"] != after_thread],
                    key=lambda c: c["waiting_since"] or c["last_at"]):
        return c["key"]
    return None



def _is_picture(name: str, data: bytes) -> bool:
    ext = (name or "").lower().rsplit(".", 1)[-1]
    if ext in ("jpg", "jpeg", "png", "heic", "heif"):
        return True
    d = data or b""
    return d[:3] == b"\xff\xd8\xff" or d[:8] == b"\x89PNG\r\n\x1a\n"
