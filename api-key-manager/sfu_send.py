"""AI Agent follow-ups, part 3 (8 Dec 2026, mock-up WaucrJbDvUV47FJm8tGnr4):
sending what staff approved, on the customer's own channel.

  * Email: as a reply in the customer's own email conversation when they
    wrote to the business's connected mailbox (Channels › Email); otherwise
    from the business's sending address, with replies going to the
    salesperson. The email signature (image or HTML, each salesperson's own
    or one for the business) goes under it; an image is inside the email.
  * WhatsApp: the approved words inside the 24 hours. Board 11 (9 Dec 2026):
    no Meta templates; after 24 hours it goes by email, else a call job
    (window_closed).
  * Messenger: inside 24 hours like any reply; after that it isn't sent
    (board 11: your AI Agent waits until they write again).

Every minute run_due() sends approved follow-ups that are due: inside the
business's sending hours, never before the 10-minute undo time is over, and
never if the customer replied or the deal closed meanwhile. Each send goes on
the customer's timeline. Nothing here ever writes or approves a follow-up.
"""
import datetime as _dt
import html as _html
import io
import re
from html.parser import HTMLParser

import data_crypto
import sfu_engine as SE
import stage_followups as SF
from db import get_db_connection

GRAPH = "https://graph.facebook.com/v19.0"
SIG_CID = "sfu-signature"
SIG_MAX_BYTES = 1024 * 1024
SIG_MAX_HTML = 10000
SIG_WIDTHS = [400, 300, 480]
SENDS_PER_RUN = 40
GIVE_UP_DAYS = 2          # an approved follow-up that still can't go after this is marked "not sent"
_ready = False


def _db():
    import psycopg2.extras
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def ensure_tables():
    global _ready
    if _ready:
        return
    SF.ensure_tables()
    SE.ensure_tables()
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("SET LOCAL lock_timeout = '5s'")
        cur.execute("""CREATE TABLE IF NOT EXISTS email_signatures (
                           tenant_id   INTEGER NOT NULL,
                           owner_key   VARCHAR(100) NOT NULL,      -- 'business', 'owner:<id>', 'team:<id>'
                           kind        VARCHAR(8) NOT NULL DEFAULT 'none',
                           image       BYTEA,
                           mime        VARCHAR(40),
                           img_w       INTEGER,
                           img_h       INTEGER,
                           width       INTEGER NOT NULL DEFAULT 400,
                           link        TEXT,
                           html        TEXT,
                           updated_by  VARCHAR(200),
                           updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           PRIMARY KEY (tenant_id, owner_key))""")
        cur.execute("""CREATE TABLE IF NOT EXISTS email_signature_mode (
                           tenant_id   INTEGER PRIMARY KEY,
                           mode        VARCHAR(8) NOT NULL DEFAULT 'each',
                           updated_by  VARCHAR(200),
                           updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        conn.commit()
        _ready = True
    except Exception as e:
        conn.rollback()
        print("⚠️ sfu_send.ensure_tables error:", e)
    finally:
        conn.close()


def now():
    return _dt.datetime.now(_dt.timezone.utc)


# ── Email signatures ─────────────────────────────────────────────────────────

_OK_TAGS = {"table", "tbody", "thead", "tr", "td", "th", "div", "span", "p", "br", "b", "strong", "i", "em", "u",
            "a", "img", "font", "hr", "small", "h1", "h2", "h3", "h4", "ul", "ol", "li", "center", "sup", "sub"}
_VOID = {"br", "img", "hr"}
_DROP_WITH_CONTENT = {"script", "style", "iframe", "object", "embed", "form", "video", "audio", "noscript", "svg",
                      "math", "template", "head", "title", "select", "textarea", "button"}
_OK_ATTRS = {"style", "href", "src", "alt", "width", "height", "align", "valign", "cellpadding", "cellspacing",
             "border", "color", "face", "size", "bgcolor", "title", "colspan", "rowspan", "target"}


class _Clean(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.out, self.skip, self.removed, self.http_img = [], 0, False, False

    def handle_starttag(self, tag, attrs):
        if tag in _DROP_WITH_CONTENT:
            self.skip += 1
            self.removed = True
            return
        if self.skip:
            return
        if tag not in _OK_TAGS:
            self.removed = True
            return
        keep = []
        for k, v in attrs:
            k = (k or "").lower()
            v = v or ""
            if k not in _OK_ATTRS:
                self.removed = True
                continue
            low = re.sub(r"\s", "", v).lower()
            if k == "href" and not re.match(r"^(https?:|mailto:|tel:|#)", low):
                self.removed = True
                continue
            if k == "src":
                if low.startswith("http:"):
                    self.http_img = True
                if not low.startswith("https:"):
                    self.removed = True
                    continue
            if k == "style" and re.search(r"expression\(|javascript:|url\(|@import|behavior:", low):
                self.removed = True
                continue
            if k == "target":
                v = "_blank"
            keep.append(f'{k}="{_html.escape(v, quote=True)}"')
        if tag == "a":
            keep.append('rel="noopener"')
        self.out.append(f"<{tag}{(' ' + ' '.join(keep)) if keep else ''}>")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in _DROP_WITH_CONTENT:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip or tag not in _OK_TAGS or tag in _VOID:
            return
        self.out.append(f"</{tag}>")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(_html.escape(data, quote=False))

    def handle_entityref(self, name):
        if not self.skip:
            self.out.append(f"&{name};")

    def handle_charref(self, name):
        if not self.skip:
            self.out.append(f"&#{name};")

    def handle_comment(self, data):
        self.removed = True


def clean_html(raw: str) -> dict:
    """{"html", "removed", "http_img", "too_long"}: only safe email HTML is kept."""
    raw = raw or ""
    p = _Clean()
    try:
        p.feed(raw)
        p.close()
    except Exception:
        return {"html": "", "removed": True, "http_img": False, "too_long": len(raw) > SIG_MAX_HTML}
    return {"html": "".join(p.out).strip(), "removed": p.removed, "http_img": p.http_img,
            "too_long": len(raw) > SIG_MAX_HTML}


def read_image(data: bytes) -> tuple:
    """(mime, w, h) for a PNG or JPG up to 1 MB, else raises ValueError(words)."""
    if not data:
        raise ValueError("Choose a PNG or JPG picture.")
    if len(data) > SIG_MAX_BYTES:
        raise ValueError("The picture is bigger than 1 MB. Save it smaller and try again.")
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        im.verify()
        fmt = (im.format or "").upper()
        w, h = im.size
    except Exception:
        raise ValueError("That file isn't a picture we can use. Choose a PNG or JPG.")
    if fmt not in ("PNG", "JPEG"):
        raise ValueError("Use a PNG or JPG picture.")
    if w < 20 or h < 10 or w > 3000 or h > 2000:
        raise ValueError("The picture's size looks wrong. Best is under 600 pixels wide.")
    return ("image/png" if fmt == "PNG" else "image/jpeg"), w, h


def signature(tenant_id: int, owner_key: str) -> dict:
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM email_signatures WHERE tenant_id=%s AND owner_key=%s", (tenant_id, owner_key))
        r = cur.fetchone()
        if not r:
            return {"kind": "none", "owner_key": owner_key, "width": 400}
        r = dict(r)
        r["image"] = bytes(r["image"]) if r.get("image") is not None else None
        return r
    finally:
        cur.close(); conn.close()


def save_signature(tenant_id: int, owner_key: str, kind: str, by: str, image: bytes = None, width=None,
                   link: str = None, html: str = None, keep_image: bool = True) -> tuple:
    """(ok, words). kind: image / html / none."""
    ensure_tables()
    if kind not in ("image", "html", "none"):
        return False, "Choose Image, HTML or None."
    old = signature(tenant_id, owner_key)
    try:
        width = int(width or old.get("width") or 400)
    except (TypeError, ValueError):
        width = 400
    width = width if width in SIG_WIDTHS else 400
    link = (link or "").strip()[:500]
    if link and not re.match(r"^https?://", link, re.I):
        link = "https://" + link
    if link and not re.match(r"^https?://[^\s\"'<>]+\.[^\s\"'<>]+$", link, re.I):
        return False, "The link doesn't look like a web address."
    mime, w, h = old.get("mime"), old.get("img_w"), old.get("img_h")
    img = old.get("image") if keep_image else None
    if image:
        try:
            mime, w, h = read_image(image)
        except ValueError as e:
            return False, str(e)
        img = image
    if kind == "image" and not img:
        return False, "Choose your signature picture first."
    clean = old.get("html") or ""
    note = ""
    if html is not None:
        if len(html) > SIG_MAX_HTML:
            return False, f"The HTML is too long: keep it under {SIG_MAX_HTML:,} characters."
        c = clean_html(html)
        clean = c["html"]
        if c["removed"]:
            note = " Some code was removed for safety (scripts, forms or unsafe links)."
        if c["http_img"]:
            note += " A picture uses http, not https: it won't show."
    if kind == "html" and not clean:
        return False, "Paste your signature HTML first."
    import psycopg2
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO email_signatures (tenant_id, owner_key, kind, image, mime, img_w, img_h, width, link, html,
                                                     updated_by, updated_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())
                       ON CONFLICT (tenant_id, owner_key) DO UPDATE SET kind=EXCLUDED.kind, image=EXCLUDED.image,
                           mime=EXCLUDED.mime, img_w=EXCLUDED.img_w, img_h=EXCLUDED.img_h, width=EXCLUDED.width,
                           link=EXCLUDED.link, html=EXCLUDED.html, updated_by=EXCLUDED.updated_by, updated_at=NOW()""",
                    (tenant_id, owner_key, kind, psycopg2.Binary(img) if img else None, mime, w, h, width,
                     link or None, clean or None, (by or "")[:200]))
        conn.commit()
    finally:
        cur.close(); conn.close()
    return True, "Signature saved." + note


def sig_block(sig: dict, img_src: str = None) -> tuple:
    """(html, inline_images) to put under an email; ('', []) for none."""
    if not sig or sig.get("kind") == "none":
        return "", []
    if sig["kind"] == "html" and sig.get("html"):
        return f'<div style="margin-top:14px">{sig["html"]}</div>', []
    if sig["kind"] == "image" and sig.get("image"):
        w = int(sig.get("width") or 400)
        if sig.get("img_w"):
            w = min(w, int(sig["img_w"]))
        h = int(round(sig["img_h"] * w / sig["img_w"])) if sig.get("img_w") and sig.get("img_h") else None
        img = (f'<img src="{_html.escape(img_src or "cid:" + SIG_CID)}" width="{w}"' + (f' height="{h}"' if h else "")
               + ' alt="Email signature" style="display:block;border:0;max-width:100%;height:auto">')
        if sig.get("link"):
            img = f'<a href="{_html.escape(sig["link"])}" rel="noopener">{img}</a>'
        ext = "png" if sig.get("mime") == "image/png" else "jpg"
        return (f'<div style="margin-top:14px">{img}</div>',
                [{"cid": SIG_CID, "mime": sig["mime"], "data": sig["image"], "name": f"signature.{ext}"}])
    return "", []


def sig_mode(tenant_id: int) -> str:
    """'each' (each salesperson's own) or 'one' (the business's)."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT mode FROM email_signature_mode WHERE tenant_id=%s", (tenant_id,))
        m = (cur.fetchone() or {}).get("mode")
        return m if m in dict(SF.SIG_MODES) else "each"
    finally:
        cur.close(); conn.close()


def set_sig_mode(tenant_id: int, mode: str, by: str) -> None:
    if mode not in dict(SF.SIG_MODES):
        return
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO email_signature_mode (tenant_id, mode, updated_by) VALUES (%s,%s,%s)
                       ON CONFLICT (tenant_id) DO UPDATE SET mode=EXCLUDED.mode, updated_by=EXCLUDED.updated_by,
                           updated_at=NOW()""", (tenant_id, mode, (by or "")[:200]))
        conn.commit()
    finally:
        cur.close(); conn.close()


def signature_for(tenant_id: int, assigned_key: str) -> dict:
    """Whose signature goes on a follow-up: the deal's salesperson's own (when
    'each' and they set one), else the business's."""
    if sig_mode(tenant_id) == "each" and assigned_key:
        s = signature(tenant_id, assigned_key)
        if s.get("kind") != "none":
            return s
    return signature(tenant_id, "business")


def text_html(text: str) -> str:
    out = []
    for block in re.split(r"\n\s*\n", (text or "").strip()):
        if block.strip():
            esc = _html.escape(block.strip()).replace("\n", "<br>")
            esc = re.sub(r"(https?://[^\s<]+)", r'<a href="\1">\1</a>', esc)
            out.append(f'<p style="margin:0 0 12px">{esc}</p>')
    return "".join(out)


def email_html(text: str, sig_html: str) -> str:
    return ('<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:1.5;color:#1f1f1f">'
            + text_html(text) + (sig_html or "") + "</div>")


# ── Sending ──────────────────────────────────────────────────────────────────

def _lead(cur, tenant_id, lead_id):
    cur.execute(f"SELECT {SE._LEAD_COLS} FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s", (lead_id, tenant_id))
    return cur.fetchone()


def _person_email(cur, tenant_id: int, key: str) -> tuple:
    """(name, email) of a salesperson key ('owner:<id>' / 'team:<id>')."""
    try:
        kind, rid = (key or "").split(":", 1)
        rid = int(rid)
    except ValueError:
        return "", ""
    if kind == "team":
        cur.execute("SELECT name, email FROM team_members WHERE id=%s AND tenant_id=%s AND is_active", (rid, tenant_id))
    else:
        cur.execute("SELECT trim(coalesce(first_name,'') || ' ' || coalesce(last_name,'')) AS name, email "
                    "FROM customers WHERE id=%s AND tenant_id=%s", (rid, tenant_id))
    r = cur.fetchone() or {}
    return (r.get("name") or "").strip(), (r.get("email") or "").strip()


def _person_email_simple(tenant_id: int, key: str) -> tuple:
    if key == "business":
        return "", ""
    conn, cur = _db()
    try:
        return _person_email(cur, tenant_id, key)
    finally:
        cur.close(); conn.close()


def _email_thread(cur, tenant_id: int, lead_id: int, email: str):
    """The customer's own email conversation with the business's connected mailbox."""
    cur.execute("""SELECT t.* FROM email_threads t JOIN email_channels c ON c.id = t.channel_id AND c.tenant_id = t.tenant_id
                    WHERE t.tenant_id=%s AND (t.lead_id=%s OR lower(t.customer_email)=lower(%s))
                      AND EXISTS (SELECT 1 FROM email_messages m WHERE m.thread_id=t.id AND m.direction='in')
                    ORDER BY t.last_at DESC NULLS LAST LIMIT 1""", (tenant_id, lead_id, email or "-"))
    return cur.fetchone()


def email_from(cur, tenant_id: int, lead: dict, to: str = None) -> dict:
    """Where a follow-up email goes from (8 Dec 2026, mock-up boards 8 + 9).
    Only through an email connected in Channels › Email, never PhiXtra's:
      1. the connected email the customer wrote to, as a reply in that conversation;
      2. else the connected email of the salesperson on the deal, as a new email;
      3. else none: no email follow-up.
    Also shown on the Read and approve page. {"via": "mailbox"|"new"|None, "email", ...}"""
    import email_channel as EC
    to = (to or lead.get("email") or "").strip()
    th = _email_thread(cur, tenant_id, lead["id"], to) if to else None
    if th:
        cur.execute("SELECT * FROM email_channels WHERE tenant_id=%s AND id=%s", (tenant_id, th["channel_id"]))
        ch = cur.fetchone()
        if ch and ch["status"] == "active":
            return {"via": "mailbox", "email": ch["email"], "name": ch.get("display_name") or "", "reply_to": None,
                    "thread": th, "channel": ch}
    ch = EC.active_for(cur, tenant_id, lead.get("assigned_key") or _owner_key(cur, tenant_id))
    if ch:
        return {"via": "new", "email": ch["email"], "name": ch.get("display_name") or "", "reply_to": None, "channel": ch}
    return {"via": None, "email": "", "name": "", "reply_to": None}


def _owner_key(cur, tenant_id: int) -> str:
    """Deals nobody is assigned to belong to the owner."""
    cur.execute("SELECT id FROM customers WHERE tenant_id=%s AND is_active ORDER BY id LIMIT 1", (tenant_id,))
    r = cur.fetchone()
    return f"owner:{r['id']}" if r else ""


def send_email(cur, it: dict, lead: dict) -> tuple:
    """('sent' | 'failed' | 'wait', words). Only through a connected email."""
    import email_channel as EC
    from portal_routes import _decrypt_key, _encrypt_key
    tenant_id = it["tenant_id"]
    to = (it.get("to_addr") or lead.get("email") or "").strip()
    if not to or "@" not in to:
        return "failed", "No email address on this deal."
    text = data_crypto.dec(it["body_enc"]) or ""
    subject = data_crypto.dec(it["subject_enc"]) or "Following up"
    sig_html, inline = sig_block(signature_for(tenant_id, lead.get("assigned_key")))
    route = email_from(cur, tenant_id, lead, to)
    if not route["via"]:
        return "wait", "No connected email for this deal. Connect it in Channels › Email."
    ch = route["channel"]
    try:
        token = EC._access_token(cur, ch, _decrypt_key, _encrypt_key)
        if route["via"] == "mailbox":
            EC.send_reply(cur, ch, route["thread"], None, text, token, by=SE.FU_SENT_BY, extra_html=sig_html,
                          inline_images=inline, html=text_html(text))
            return "sent", f"Sent from {ch['email']} in {lead.get('contact_person') or 'their'} email conversation."
        EC.send_new(cur, ch, to, lead.get("contact_person") or "", subject, text, token, by=SE.FU_SENT_BY,
                    extra_html=sig_html, inline_images=inline, lead_id=lead["id"], html=text_html(text))
        return "sent", f"Sent from {ch['email']}."
    except EC.M.GraphError as e:
        cur.connection.rollback()
        if e.code in ("temporary", "reconnect"):
            return "wait", str(e)
        print(f"⚠️ sfu email tenant={tenant_id}:", e)
        return "failed", str(e)[:200]
    except Exception as e:
        cur.connection.rollback()
        print(f"⚠️ sfu email tenant={tenant_id}:", e)
        # It may have gone already: never send it again.
        return "failed", ("Something went wrong while sending from " + ch["email"]
                          + ". Check the Inbox to see whether it went.")


def send_whatsapp(cur, it: dict, lead: dict) -> tuple:
    """('sent' | 'failed' | 'wait' | 'closed', words)."""
    import auto_followups as _af
    import requests
    tenant_id = it["tenant_id"]
    phone = _af.digits(it.get("to_addr")) or _af.digits(lead.get("whatsapp_number"))
    if len(phone) < 8:
        return "failed", "No WhatsApp number on this deal."
    if _af.opted_out(cur, tenant_id, phone):
        return "failed", "They asked to stop on WhatsApp."
    s = _af.get_settings(tenant_id, cur)
    num = _af.sending_number(cur, tenant_id, s, phone)
    if not num:
        return "wait", "No connected WhatsApp number."
    if not _af.number_quality_ok(num):
        return "wait", "Paused: Meta lowered this number's quality."
    text = data_crypto.dec(it["body_enc"]) or ""
    if it.get("template") or not _af.window_open(cur, tenant_id, phone):
        # Old template follow-ups (no Meta templates since board 11) count as closed too.
        return "closed", "WhatsApp's 24 hours ended before it was sent."
    payload = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": phone,
               "type": "text", "text": {"body": text}}
    try:
        r = requests.post(f"{GRAPH}/{num['phone_number_id']}/messages",
                          headers={"Authorization": f"Bearer {num['access_token']}"}, json=payload, timeout=15)
    except Exception as e:
        print("⚠️ sfu WhatsApp send:", e)
        return "wait", "Could not reach WhatsApp."
    if r.status_code != 200:
        try:
            err = r.json().get("error", {})
            why = (err.get("error_data") or {}).get("details") or err.get("message") or ""
        except Exception:
            why = ""
        print(f"⚠️ [SFU WA] tenant={tenant_id} {r.status_code} {r.text[:300]}")
        return "failed", ("WhatsApp did not accept it" + (f": {why}" if why else "."))[:300]
    try:
        meta_id = (r.json().get("messages") or [{}])[0].get("id")
    except Exception:
        meta_id = None
    _log_sent(cur, """INSERT INTO wa_message_log (tenant_id, phone_number_id, customer_phone, direction, content,
                           message_type, meta_message_id, sent_by_label)
                       VALUES (%s,%s,%s,'outbound',%s,'followup',%s,%s)""",
              (tenant_id, num["phone_number_id"], phone, data_crypto.enc(text), meta_id, SE.FU_SENT_BY), it, "wa")
    return "sent", "Sent on WhatsApp."


def _log_sent(cur, sql: str, args: tuple, it: dict = None, prefix: str = ""):
    """Copy a sent message into the chat. It has already gone to the customer,
    so a failure here must never undo the send (or it would be sent twice).
    Remembers which chat message it is (it["sent_ref"]) for the Inbox label."""
    cur.execute("SAVEPOINT sfu_log")
    try:
        cur.execute(sql + " RETURNING id", args)
        row = cur.fetchone()
        if it is not None and row:
            it["sent_ref"] = f"{prefix}:{row['id']}"
        cur.execute("RELEASE SAVEPOINT sfu_log")
    except Exception as e:
        cur.execute("ROLLBACK TO SAVEPOINT sfu_log")
        print("⚠️ sfu: sent, but the chat copy wasn't saved:", e)


def messenger_chat(cur, tenant_id: int, lead_id: int):
    """(page_id, psid, page token, last customer message time) or None."""
    cur.execute("""SELECT substr(source_key, 6) AS sid FROM lead_qual_sources
                    WHERE tenant_id=%s AND lead_id=%s AND source_key LIKE 'chat:fb-%%'""", (tenant_id, lead_id))
    for r in cur.fetchall():
        page_id, psid = SE.fb_ids(r["sid"])
        if not psid:
            continue
        cur.execute("SELECT access_token FROM fb_pages WHERE tenant_id=%s AND page_id=%s AND active=TRUE",
                    (tenant_id, page_id))
        pg = cur.fetchone()
        if not pg:
            continue
        cur.execute("""SELECT max(created_at) AS t FROM fb_message_log WHERE tenant_id=%s AND page_id=%s AND psid=%s
                         AND direction='inbound'""", (tenant_id, page_id, psid))
        return page_id, psid, pg["access_token"], (cur.fetchone() or {}).get("t")
    return None


def send_messenger(cur, it: dict, lead: dict) -> tuple:
    """Inside 24 hours: a normal reply. After that it isn't sent ("closed", board 11)."""
    import requests
    tenant_id = it["tenant_id"]
    chat = messenger_chat(cur, tenant_id, lead["id"])
    if not chat:
        return "failed", "This customer's Messenger chat or Facebook Page is no longer connected."
    page_id, psid, token, last_in = chat
    age = (now() - last_in) if last_in else _dt.timedelta(days=99)
    if age >= _dt.timedelta(hours=23, minutes=55):
        return "closed", "Messenger's 24 hours ended before it was sent."
    body = {"recipient": {"id": psid}, "message": {"text": data_crypto.dec(it["body_enc"])},
            "messaging_type": "RESPONSE"}
    try:
        r = requests.post(f"{GRAPH}/me/messages", params={"access_token": token}, json=body, timeout=15)
    except Exception as e:
        return "wait", f"Could not reach Facebook: {e}"
    if r.status_code != 200:
        try:
            why = (r.json().get("error") or {}).get("message") or ""
        except Exception:
            why = ""
        return "failed", ("Facebook did not accept it" + (f": {why}" if why else "."))[:300]
    mid = None
    try:
        mid = r.json().get("message_id")
    except Exception:
        pass
    _log_sent(cur, """INSERT INTO fb_message_log (tenant_id, page_id, psid, direction, content, message_type,
                                                   meta_message_id, sent_by_label)
                       VALUES (%s,%s,%s,'outbound',%s,'text',%s,%s)""",
              (tenant_id, page_id, psid, data_crypto.enc(body["message"]["text"]), mid, SE.FU_SENT_BY), it, "fb")
    return "sent", "Sent on Messenger."


def _timeline(it: dict, words: str, action: str):
    try:
        import staff_activity
        staff_activity.log(action, it["tenant_id"], lead_id=it["lead_id"], detail=words[:500],
                           actor_key=it.get("decided_key") or "system:followup",
                           actor_name=it.get("decided_by") or SE.FU_SENT_BY,
                           auto=True)
    except Exception as e:
        print("⚠️ sfu send timeline:", e)


def _finish(cur, it: dict, status: str, words: str):
    cur.execute("""UPDATE sfu_items SET status=%s, stop_reason=%s, sent_at=CASE WHEN %s='sent' THEN NOW() ELSE sent_at END,
                          sent_ref=COALESCE(%s, sent_ref), updated_at=NOW() WHERE id=%s""",
                (status, words[:200], status, it.get("sent_ref"), it["id"]))
    cur.connection.commit()


def window_closed(cur, it: dict, lead: dict, phone: str = "") -> tuple:
    """Meta's 24 hours ended before this WhatsApp or Messenger follow-up went
    (board 11, 9 Dec 2026: no Meta templates, no staff sends on Messenger).
    WhatsApp: with an email and a connected email it is taken out so your AI
    Agent writes it again as an email (staff approve it); else a call job on
    the number they WhatsApped from. Messenger: it stops and your AI Agent
    waits until they write again. Doesn't commit. (status, words)."""
    why0 = it.get("why") or ""
    if it["channel"] == "whatsapp":
        email_ok = False
        if lead.get("email"):
            try:
                email_ok = bool(email_from(cur, it["tenant_id"], lead)["via"])
            except Exception as e:
                print("⚠️ sfu window_closed email check:", e)
        if email_ok or lead.get("email"):
            # We have their email: written again as an email, or it waits until the
            # email is connected. Never a call task then (9 Dec 2026, user).
            cur.execute("DELETE FROM sfu_items WHERE id=%s AND status IN ('waiting','todo','approved','sending')",
                        (it["id"],))
            return "rewrite", ("WhatsApp's 24 hours ended before it was sent, so your AI Agent writes it again as an email"
                               if email_ok else "WhatsApp's 24 hours ended before it was sent. It goes by email once your email is connected")
        import auto_followups as _af
        number = _af.digits(it.get("to_addr")) or _af.digits(phone) or _af.digits(lead.get("whatsapp_number")) \
            or _af.digits(lead.get("phone"))
        if number:
            cur.execute("""UPDATE sfu_items SET channel='phone', kind='call', template=FALSE, status='todo', to_addr=%s,
                                  why=%s, updated_at=NOW() WHERE id=%s""",
                        ("+" + number, (why0 + " WhatsApp's 24 hours ended before it was sent and there is no email, "
                                        "so call them.")[:500], it["id"]))
            return "todo", "WhatsApp's 24 hours ended, so it is now a call"
        cur.execute("UPDATE sfu_items SET status='stopped', stop_reason=%s, updated_at=NOW() WHERE id=%s",
                    ("WhatsApp's 24 hours ended before it was sent", it["id"]))
        return "stopped", "WhatsApp's 24 hours ended before it was sent"
    cur.execute("UPDATE sfu_items SET status='stopped', stop_reason=%s, updated_at=NOW() WHERE id=%s",
                ("Messenger's 24 hours ended before it was sent; your AI Agent waits until they write again", it["id"]))
    return "stopped", "Messenger's 24 hours ended before it was sent; your AI Agent waits until they write again"


def _replied_since(cur, it: dict, lead: dict) -> bool:
    sit = SE.situation(cur, it["tenant_id"], lead)
    return bool(sit["last_in"] and sit["last_in"] > it["anchor"])


def send_one(item_id: int) -> tuple:
    """Send one approved follow-up if it is due. (status, words)."""
    ensure_tables()
    conn, cur = _db()
    sent_out = [False]
    try:
        cur.execute("""UPDATE sfu_items SET status='sending', updated_at=NOW()
                        WHERE id=%s AND status='approved' AND sent_at IS NULL RETURNING *""", (item_id,))
        it = cur.fetchone()
        conn.commit()
        if not it:
            return "skip", "Already sent or not approved."

        why0 = it.get("why") or ""

        def back(words, at=None):
            if at is None and it.get("decided_at") and now() - it["decided_at"] > _dt.timedelta(days=GIVE_UP_DAYS):
                # Kept failing for days: stop trying, so staff see it wasn't sent.
                _finish(cur, it, "failed", f"Not sent: {words}")
                _timeline(it, f"AI Agent follow-up NOT sent after {GIVE_UP_DAYS} days of trying: {words}",
                          "followup_done")
                return "failed", words
            cur.execute("""UPDATE sfu_items SET status='approved', stop_reason=%s,
                                  send_at=COALESCE(%s, NOW() + INTERVAL '30 minutes'), updated_at=NOW()
                            WHERE id=%s AND status='sending'""", (words[:200], at, it["id"]))
            conn.commit()
            return "wait", words

        lead = _lead(cur, it["tenant_id"], it["lead_id"])
        if not lead:
            _finish(cur, it, "stopped", "The deal is no longer there")
            return "stopped", "The deal is no longer there"
        if lead.get("dropped_at") or lead.get("outcome") or lead.get("stage") == "won":
            _finish(cur, it, "stopped", "The deal was closed before it was sent")
            return "stopped", "The deal was closed before it was sent"
        if _replied_since(cur, it, lead):
            _finish(cur, it, "stopped", "They replied before it was sent")
            _timeline(it, "AI Agent follow-up not sent: the customer replied first", "followup_done")
            return "stopped", "They replied before it was sent"
        import auto_followups as _af
        ok_now, nxt = _af.sending_time(_af.get_settings(it["tenant_id"], cur),
                                       it.get("to_addr") if it["channel"] == "whatsapp" else (lead.get("whatsapp_number") or ""))
        if not ok_now:
            return back("Waiting for sending hours", nxt)
        ch = it["channel"]
        if ch == "email":
            res, words = send_email(cur, it, lead)
            action = "email_sent"
        elif ch == "whatsapp":
            res, words = send_whatsapp(cur, it, lead)
            action = "wa_sent"
        elif ch == "messenger":
            res, words = send_messenger(cur, it, lead)
            action = "messenger_sent"
        else:
            res, words, action = "failed", "This follow-up can't be sent automatically.", ""
        if res == "sent":
            sent_out[0] = True
        if res == "wait":
            return back(words)
        if res == "closed":
            st, w2 = window_closed(cur, it, lead)
            conn.commit()
            if it.get("decided_at"):
                _timeline(it, f"Approved AI Agent follow-up not sent: {w2}", "followup_done")
            return st, w2
        if res == "sent":
            sent_out[0] = True
            _finish(cur, it, "sent", words)
            step = ["1st", "2nd", "3rd"][min(int(it["step"]), 2)]
            _timeline(it, f"AI Agent follow-up sent ({step}, {SE.CHANNEL_LABEL.get(ch, ch)}), approved by "
                          f"{it.get('decided_by') or 'staff'}: {words}", action or "followup_done")
            return "sent", words
        _finish(cur, it, "failed", words)
        _timeline(it, f"AI Agent follow-up NOT sent: {words}", "followup_done")
        return "failed", words
    except Exception as e:
        conn.rollback()
        print(f"⚠️ sfu send_one {item_id}:", e)
        try:
            if sent_out[0]:
                # It reached the customer: never send it again.
                cur.execute("UPDATE sfu_items SET status='sent', sent_at=COALESCE(sent_at, NOW()) WHERE id=%s", (item_id,))
                conn.commit()
                return "sent", "Sent"
            cur.execute("UPDATE sfu_items SET status='approved', send_at=NOW() + INTERVAL '15 minutes' WHERE id=%s AND status='sending'",
                        (item_id,))
            conn.commit()
        except Exception:
            pass
        return "wait", "Something went wrong; it will be tried again."
    finally:
        cur.close(); conn.close()


def refresh_open(cur, tenant_id: int, lead: dict, sit: dict) -> int:
    """Waiting follow-ups whose chat window closed before staff decided
    (board 11): WhatsApp → written again as an email, else a call job;
    Messenger → stopped, your AI Agent waits. Called by the engine."""
    cur.execute("""SELECT * FROM sfu_items WHERE tenant_id=%s AND lead_id=%s AND status IN ('waiting','todo')
                     AND channel IN ('whatsapp','messenger')""", (tenant_id, lead["id"]))
    n, t = 0, now()
    for it in cur.fetchall():
        last = (sit.get("last_in_by") or {}).get(it["channel"])
        age = (t - last) if last else _dt.timedelta(days=99)
        if it["kind"] == "ai" and it["status"] == "waiting" and age >= _dt.timedelta(hours=23, minutes=55):
            window_closed(cur, it, lead, sit.get("phone") or "")
            n += 1
    return n


def run_due() -> int:
    """Every minute: approved follow-ups whose time has come (and whose undo
    time is over). Rows stuck in 'sending' for 15 minutes go back."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""UPDATE sfu_items SET status = 'approved'
                        WHERE status='sending' AND updated_at < NOW() - INTERVAL '15 minutes'""")
        cur.execute("""SELECT id FROM sfu_items WHERE status='approved' AND sent_at IS NULL AND channel <> 'phone'
                         AND COALESCE(send_at, NOW()) <= NOW()
                         AND decided_at <= NOW() - make_interval(mins => %s)
                       ORDER BY decided_at LIMIT %s""", (SE.UNDO_MINUTES, SENDS_PER_RUN))
        ids = [r["id"] for r in cur.fetchall()]
        conn.commit()
    finally:
        cur.close(); conn.close()
    sent = 0
    for i in ids:
        st, _ = send_one(i)
        sent += st == "sent"
    return sent
