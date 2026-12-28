"""
xero_link.py — Xero for accepted quotations (10 Nov 2026).

Milestone 2 (25 Nov 2026): the button now sends the accepted PhiXtra quotation
to Xero as an ACCEPTED Xero quote (same lines, prices, discounts, tax matched to
the business's Xero tax rates), never twice. The business turns it into an
invoice in Xero; PhiXtra then finds that invoice and follows it (paid / overdue)
as below. One handover per sale: when the business's shop sends its orders to
Xero, the quotation becomes a shop order instead and nothing goes to Xero; a
quotation that already went one way can't go the other. Quotations sent before
this as draft invoices keep showing their invoice. Text below is the original.

AI Sales Agent for B2B (Quotations). The owner connects the business's Xero
once (Integration › Xero). On an Accepted quotation the salesperson presses
"Create Xero invoice": PhiXtra makes a DRAFT sales invoice in Xero with the
quoted lines and prices, for the buyer's Xero contact (found by email, then
name, or created). Xero tells PhiXtra when the invoice changes (webhook), so
the deal shows "Invoice INV-0042 · paid / overdue". Payment chasing stays in
Xero (decision 4). One invoice per quotation.

Decisions (10 Nov 2026): B2B plans only · Draft · a business with a shop
(WooCommerce / Shopify) chooses ONE place for accepted quotes: shop order or
Xero invoice · Xero chases payment · tests on Xero's Demo Company.

Settings in .env: XERO_CLIENT_ID, XERO_CLIENT_SECRET, XERO_WEBHOOK_KEY,
optional XERO_REDIRECT_URI, XERO_SCOPES.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode

import psycopg2.extras
import requests

import data_crypto
from db import get_db_connection
import quote_requests as qr

AUTH_URL = "https://login.xero.com/identity/connect/authorize"
TOKEN_URL = "https://identity.xero.com/connect/token"
REVOKE_URL = "https://identity.xero.com/connect/revocation"
CONNECTIONS_URL = "https://api.xero.com/connections"
API = "https://api.xero.com/api.xro/2.0"
TIMEOUT = 25
# New Xero apps use granular scopes: invoices + contacts, and (23 Nov 2026) read-only
# settings so Integration › Xero can list the business's accounts, tax rates and
# branding themes. Connections made before then must connect again to grant it.
SCOPES = os.getenv("XERO_SCOPES", "openid profile email offline_access accounting.invoices accounting.contacts "
                                  "accounting.settings.read")
REDIRECT_URI = os.getenv("XERO_REDIRECT_URI", "https://portal.phixtra.com/integrations/xero/callback")

STATUS_WORDS = {"DRAFT": "Draft in Xero", "SUBMITTED": "Awaiting approval", "AUTHORISED": "Awaiting payment",
                "PAID": "Paid", "VOIDED": "Voided", "DELETED": "Deleted", "OVERDUE": "Overdue"}


class XeroError(Exception):
    """code: reconnect · config · temporary · permission · bad (Xero refused the data)."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def client_id() -> str:
    return os.getenv("XERO_CLIENT_ID", "").strip()


def _secret() -> str:
    return os.getenv("XERO_CLIENT_SECRET", "").strip()


def configured() -> bool:
    return bool(client_id() and _secret())


def _db():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


_ready = False


def ensure_tables():
    global _ready
    if _ready:
        return
    conn, cur = _db()
    try:
        # Never queue behind a busy table: a waiting ALTER blocks every read of it (26 Nov 2026).
        cur.execute("SET lock_timeout = '5s'")
        cur.execute("""CREATE TABLE IF NOT EXISTS xero_links (
                           tenant_id      INTEGER PRIMARY KEY,
                           xero_tenant_id VARCHAR(64),
                           org_name       VARCHAR(200),
                           orgs           JSONB,
                           connection_id  VARCHAR(64),
                           access_enc     TEXT,
                           refresh_enc    TEXT,
                           expires_at     TIMESTAMPTZ,
                           status         VARCHAR(20) NOT NULL DEFAULT 'active',
                           last_error     TEXT,
                           settings       JSONB NOT NULL DEFAULT '{}'::jsonb,
                           connected_by   VARCHAR(200),
                           connected_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        cur.execute("ALTER TABLE quotations ADD COLUMN IF NOT EXISTS xero_invoice JSONB")
        conn.commit()
        # Quotes made in Xero (Milestone 3, 26 Nov 2026): the Xero quote a
        # salesperson named at Quote sent, followed until Won / Lost and invoiced.
        qr.ensure_tables()
        cur.execute("SET lock_timeout = '5s'")
        cur.execute("ALTER TABLE quote_requests ADD COLUMN IF NOT EXISTS xero_quote JSONB")
        cur.execute("""CREATE INDEX IF NOT EXISTS idx_quote_requests_xero_quote ON quote_requests (tenant_id)
                        WHERE xero_quote IS NOT NULL AND status IN ('quote_sent','won')""")
        conn.commit()
        _ready = True
    except Exception as e:
        conn.rollback()
        print("⚠️ xero tables:", e)
    finally:
        cur.close(); conn.close()


# ── sign-in ─────────────────────────────────────────────────────────────────

def auth_url(state: str) -> str:
    return AUTH_URL + "?" + urlencode({"response_type": "code", "client_id": client_id(), "redirect_uri": REDIRECT_URI,
                                       "scope": SCOPES, "state": state})


def _token(fields: dict) -> dict:
    basic = base64.b64encode(f"{client_id()}:{_secret()}".encode()).decode()
    try:
        r = requests.post(TOKEN_URL, data=fields, headers={"Authorization": f"Basic {basic}"}, timeout=TIMEOUT)
    except requests.RequestException:
        raise XeroError("temporary", "Xero didn't answer. Please try again in a minute.")
    d = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code != 200 or "access_token" not in d:
        if d.get("error") in ("invalid_grant",):
            raise XeroError("reconnect", "The Xero sign-in has expired. Please connect Xero again.")
        if d.get("error") in ("invalid_client", "unauthorized_client"):
            raise XeroError("config", "PhiXtra's Xero app settings are wrong. Please tell PhiXtra support.")
        raise XeroError("temporary", "Xero didn't accept the sign-in just now. Please try again.")
    d["expires_at"] = datetime.now(timezone.utc) + timedelta(seconds=int(d.get("expires_in") or 1800) - 60)
    return d


def exchange_code(code: str) -> dict:
    return _token({"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT_URI})


def connections(access: str) -> list:
    r = requests.get(CONNECTIONS_URL, headers={"Authorization": f"Bearer {access}"}, timeout=TIMEOUT)
    if r.status_code != 200:
        raise XeroError("temporary", "Couldn't read your Xero organisations. Please try again.")
    return [c for c in r.json() if c.get("tenantType") == "ORGANISATION"]


def save_link(tenant_id: int, tok: dict, orgs: list, by_label: str):
    ensure_tables()
    old = link_for(tenant_id) or {}
    first = next((o for o in orgs if o.get("tenantId") == old.get("xero_tenant_id")), orgs[0] if orgs else {})
    conn, cur = _db()
    try:
        if old.get("xero_tenant_id") and old["xero_tenant_id"] != first.get("tenantId"):
            _other_org(cur, tenant_id)
        cur.execute("""INSERT INTO xero_links (tenant_id, xero_tenant_id, org_name, orgs, connection_id, access_enc,
                              refresh_enc, expires_at, status, last_error, connected_by, connected_at, updated_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'active',NULL,%s,NOW(),NOW())
                       ON CONFLICT (tenant_id) DO UPDATE SET xero_tenant_id=EXCLUDED.xero_tenant_id,
                              org_name=EXCLUDED.org_name, orgs=EXCLUDED.orgs, connection_id=EXCLUDED.connection_id,
                              access_enc=EXCLUDED.access_enc, refresh_enc=EXCLUDED.refresh_enc,
                              expires_at=EXCLUDED.expires_at, status='active', last_error=NULL,
                              connected_by=EXCLUDED.connected_by, connected_at=NOW(), updated_at=NOW()""",
                    (int(tenant_id), first.get("tenantId"), (first.get("tenantName") or "")[:200],
                     psycopg2.extras.Json([{"id": o.get("tenantId"), "name": o.get("tenantName"), "conn": o.get("id")}
                                           for o in orgs]),
                     first.get("id"), data_crypto.enc(tok["access_token"]), data_crypto.enc(tok.get("refresh_token") or ""),
                     tok["expires_at"], by_label[:200]))
        conn.commit()
    finally:
        cur.close(); conn.close()


ORG_KEYS = ["items_synced_at", "items_read_at", "items_count", "read_errors", "lists_at", "rates", "accounts", "currency",
            "sync", "account_code", "tax_default", "tax_classes", "branding_theme"]


def _other_org(cur, tenant_id: int):
    """Items, accounts, tax rates and branding belong to one organisation: read or chosen again for another one."""
    import xero_items
    cur.execute("UPDATE xero_links SET settings = COALESCE(settings, '{}'::jsonb) - %s::text[] WHERE tenant_id=%s", (ORG_KEYS, int(tenant_id)))
    xero_items.forget(cur, tenant_id)
    # never quoted from the other organisation: they come back when its own items are read
    cur.execute("UPDATE products SET is_active=FALSE, updated_at=NOW() WHERE tenant_id=%s AND source_ref LIKE 'xero:%%' AND is_active", (int(tenant_id),))


def link_for(tenant_id: int):
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM xero_links WHERE tenant_id=%s", (int(tenant_id),))
        return cur.fetchone()
    finally:
        cur.close(); conn.close()


def choose_org(tenant_id: int, xero_tenant_id: str) -> bool:
    link = link_for(tenant_id)
    if not link:
        return False
    org = next((o for o in (link.get("orgs") or []) if o.get("id") == xero_tenant_id), None)
    if not org:
        return False
    conn, cur = _db()
    try:
        if org["id"] != link.get("xero_tenant_id"):
            _other_org(cur, tenant_id)
        cur.execute("UPDATE xero_links SET xero_tenant_id=%s, org_name=%s, connection_id=%s, updated_at=NOW() WHERE tenant_id=%s",
                    (org["id"], (org.get("name") or "")[:200], org.get("conn"), int(tenant_id)))
        conn.commit()
        return True
    finally:
        cur.close(); conn.close()


TAX_CLASSES = (("standard", "Standard"), ("reduced", "Reduced"), ("zero", "Zero"))
PRODUCT_SOURCES = ("site", "shop", "list", "xero")


def _code(v, n=50) -> str:
    return re.sub(r"[^A-Za-z0-9\-_.]", "", str(v or ""))[:n]


def save_settings(tenant_id: int, s: dict):
    """Every Xero setting from Integration › Xero ("Xero settings, all in one place",
    23 Nov 2026). Keys left out of `s` keep their saved value.

    accepted_to stays the switch the rest of the code reads: the business's shop
    already sends orders to Xero → 'shop' (a won quote becomes a shop order only);
    otherwise → 'xero'. Never both."""
    clean = {}
    if "account_code" in s:
        clean["account_code"] = _code(s.get("account_code"), 20)
    if "shop_sends_orders" in s:
        clean["shop_sends_orders"] = "yes" if s.get("shop_sends_orders") == "yes" else "no"
        clean["accepted_to"] = "shop" if clean["shop_sends_orders"] == "yes" else "xero"
    elif "accepted_to" in s:
        clean["accepted_to"] = "xero" if s.get("accepted_to") == "xero" else "shop"
    # "Where do you make your quotes?" is no longer kept here: it is Quotations ›
    # Settings (maker), written by xero_routes.settings (27 Nov 2026).
    if "products_from" in s:
        clean["products_from"] = s.get("products_from") if s.get("products_from") in PRODUCT_SOURCES else ""
    if "tax_default" in s:
        clean["tax_default"] = _code(s.get("tax_default"))
    if "tax_classes" in s:
        clean["tax_classes"] = {k: _code((s.get("tax_classes") or {}).get(k)) for k, _ in TAX_CLASSES}
    if "branding_theme" in s:
        t = str(s.get("branding_theme") or "").strip().lower()
        clean["branding_theme"] = t if re.fullmatch(r"[0-9a-f\-]{36}", t) else ""
    if s.get("setup_done"):
        clean["setup_done"] = True
    conn, cur = _db()
    try:
        cur.execute("UPDATE xero_links SET settings = settings || %s, updated_at=NOW() WHERE tenant_id=%s",
                    (psycopg2.extras.Json(clean), int(tenant_id)))
        conn.commit()
    finally:
        cur.close(); conn.close()


_lists_cache = {}          # tenant_id → (time, xero_tenant_id, lists)
LISTS_TTL = 600


def xero_lists(tenant_id: int, fresh: bool = False) -> dict:
    """The business's own Xero lists for the settings page (read only):
    {accounts: [{code, name}], tax_rates: [{type, name, rate}], themes: [{id, name}], error: str | None}."""
    out = {"accounts": [], "tax_rates": [], "themes": [], "error": None}
    link = link_for(tenant_id)
    if not link or link["status"] != "active" or not link.get("xero_tenant_id"):
        return out
    hit = _lists_cache.get(int(tenant_id))
    if hit and not fresh and hit[1] == link["xero_tenant_id"] and time.time() - hit[0] < LISTS_TTL:
        return hit[2]
    try:
        d = _call(link, "GET", "/Accounts", params={"where": 'Class=="REVENUE"&&Status=="ACTIVE"'}, settings_read=True)
        out["accounts"] = sorted(({"code": a.get("Code"), "name": a.get("Name")} for a in d.get("Accounts") or []
                                  if a.get("Code")), key=lambda a: a["code"])
        d = _call(link, "GET", "/TaxRates", settings_read=True)
        out["tax_rates"] = [{"type": t.get("TaxType"), "name": t.get("Name"), "rate": t.get("EffectiveRate")}
                            for t in d.get("TaxRates") or []
                            if t.get("Status") == "ACTIVE" and t.get("CanApplyToRevenue") and t.get("TaxType")]
        d = _call(link, "GET", "/BrandingThemes", settings_read=True)
        out["themes"] = [{"id": t.get("BrandingThemeID"), "name": t.get("Name")}
                         for t in sorted(d.get("BrandingThemes") or [], key=lambda t: t.get("SortOrder") or 0)
                         if t.get("BrandingThemeID")]
    except XeroError as e:
        out = {"accounts": [], "tax_rates": [], "themes": [], "error": str(e)}
        return out                       # not cached: try again on the next visit
    except Exception as e:
        print("⚠️ xero lists:", e)
        return {"accounts": [], "tax_rates": [], "themes": [], "error": "Couldn't read your Xero lists just now. Please try again."}
    _lists_cache[int(tenant_id)] = (time.time(), link["xero_tenant_id"], out)
    return out


def disconnect(tenant_id: int):
    link = link_for(tenant_id)
    if not link:
        return
    try:
        tok = _access(link)
        if link.get("connection_id"):
            requests.delete(f"{CONNECTIONS_URL}/{link['connection_id']}", headers={"Authorization": f"Bearer {tok}"},
                            timeout=TIMEOUT)
        rt = data_crypto.dec(link.get("refresh_enc") or "")
        if rt:
            basic = base64.b64encode(f"{client_id()}:{_secret()}".encode()).decode()
            requests.post(REVOKE_URL, data={"token": rt}, headers={"Authorization": f"Basic {basic}"}, timeout=TIMEOUT)
    except Exception as e:
        print("⚠️ xero disconnect at Xero:", e)
    conn, cur = _db()
    try:
        # items_synced_at goes too: on connecting again the items are read at once,
        # not 5 minutes after the last read of the old connection.
        cur.execute("""UPDATE xero_links SET status='disconnected', access_enc=NULL, refresh_enc=NULL, updated_at=NOW(),
                              settings = COALESCE(settings, '{}'::jsonb) - %s::text[]
                        WHERE tenant_id=%s""", (ORG_KEYS[:9] + ["items_ok_at", "items_ok_by", "products_from"], int(tenant_id)))
        import xero_items
        xero_items.forget(cur, tenant_id)
        conn.commit()
    finally:
        cur.close(); conn.close()
    # M5: prices from a disconnected Xero would go stale; the business's own products come back.
    try:
        remove_items(tenant_id)
    except Exception as e:
        print("⚠️ xero disconnect items:", e)
    if (link.get("settings") or {}).get("products_from") == "xero":
        try:
            import product_hold                  # 23 Dec 2026: the kept products are used again
            product_hold.release(tenant_id)
        except Exception as e:
            print("⚠️ xero disconnect kept products:", e)


def _mark(tenant_id: int, status: str, err: str = None):
    conn, cur = _db()
    try:
        cur.execute("UPDATE xero_links SET status=%s, last_error=%s, updated_at=NOW() WHERE tenant_id=%s",
                    (status, err, int(tenant_id)))
        conn.commit()
    finally:
        cur.close(); conn.close()


_refresh_lock = threading.Lock()


def _access(link: dict) -> str:
    """A fresh access token (Xero tokens last 30 minutes; refresh tokens rotate)."""
    if link.get("expires_at") and link["expires_at"] > datetime.now(timezone.utc) + timedelta(seconds=30):
        return data_crypto.dec(link["access_enc"])
    with _refresh_lock:
        fresh = link_for(link["tenant_id"])        # another worker may have refreshed already
        if fresh and fresh.get("expires_at") and fresh["expires_at"] > datetime.now(timezone.utc) + timedelta(seconds=30):
            return data_crypto.dec(fresh["access_enc"])
        try:
            tok = _token({"grant_type": "refresh_token", "refresh_token": data_crypto.dec(fresh["refresh_enc"] or "")})
        except XeroError as e:
            if e.code == "reconnect":
                _mark(link["tenant_id"], "reconnect", str(e))
            raise
        conn, cur = _db()
        try:
            cur.execute("""UPDATE xero_links SET access_enc=%s, refresh_enc=%s, expires_at=%s, status='active',
                                  last_error=NULL, updated_at=NOW() WHERE tenant_id=%s""",
                        (data_crypto.enc(tok["access_token"]), data_crypto.enc(tok.get("refresh_token") or ""),
                         tok["expires_at"], link["tenant_id"]))
            conn.commit()
        finally:
            cur.close(); conn.close()
        return tok["access_token"]


def _call(link: dict, method: str, path: str, params: dict = None, body: dict = None, idem: str = None,
          settings_read: bool = False, quotes: bool = False, since: datetime = None) -> dict:
    access = _access(link)
    if not access:
        # The stored token couldn't be read (e.g. the encryption key isn't available to
        # this process). That says nothing about the business's Xero: don't mark it.
        raise XeroError("config", "PhiXtra couldn't read its Xero sign-in. Please tell PhiXtra support.")
    headers = {"Authorization": f"Bearer {access}", "xero-tenant-id": link["xero_tenant_id"],
               "Accept": "application/json"}
    if idem:
        headers["Idempotency-Key"] = idem
    if since:
        # Only records created or changed after this moment (UTC), so one read covers them all.
        headers["If-Modified-Since"] = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    if path.startswith(("/Items", "/Quotes")):
        params = {**(params or {}), "unitdp": 4}          # else Xero rounds unit prices to 2 decimals: 0.0457 → 0.05 (28 Dec 2026)
    try:
        r = requests.request(method, API + path, params=params, json=body, headers=headers, timeout=TIMEOUT)
    except requests.RequestException:
        raise XeroError("temporary", "Xero didn't answer. Please try again in a minute.")
    if settings_read and r.status_code in (401, 403):
        # A connection made before 23 Nov 2026 has no permission to read settings.
        # That is not a broken connection, so it is not marked for reconnecting.
        raise XeroError("permission", "Connect Xero again so PhiXtra can read your accounts, tax rates and branding.")
    if quotes and (r.status_code == 403 or (r.status_code == 401 and "Authorization" in (r.text or "")[:300])):
        # Signed in, but this connection wasn't given permission for quotes.
        raise XeroError("permission", "Your Xero connection doesn't allow PhiXtra to make quotes. "
                                      "Connect Xero again under Integrations › Xero and allow it.")
    if r.status_code == 401:
        _mark(link["tenant_id"], "reconnect", "Xero access was removed")
        raise XeroError("reconnect", "PhiXtra no longer has access to your Xero. Please connect Xero again.")
    if r.status_code == 429:
        raise XeroError("temporary", "Xero is busy (too many requests). Please try again in a minute.")
    d = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code == 400:
        msgs = []
        for el in d.get("Elements") or []:
            msgs += [v.get("Message") for v in el.get("ValidationErrors") or [] if v.get("Message")]
        raise XeroError("bad", "Xero didn't accept it: " + ("; ".join(msgs[:3]) or d.get("Message") or "invalid data"))
    if r.status_code >= 300:
        raise XeroError("temporary", f"Xero answered with an error ({r.status_code}). Please try again.")
    return d


# ── contacts and invoices ───────────────────────────────────────────────────

def _q(v: str) -> str:
    return (v or "").replace("\\", "").replace('"', "")


def find_contact(link: dict, req: dict):
    """The buyer's ContactID in Xero (by email, phone number, then name), or None. Never creates."""
    email = (req.get("buyer_email") or "").strip().lower()
    name = (req.get("buyer_company") or req.get("buyer_name") or email or "Buyer").strip()[:250]
    if email:
        d = _call(link, "GET", "/Contacts", params={"where": f'EmailAddress!=null&&EmailAddress.ToLower()=="{_q(email)}"'})
        if d.get("Contacts"):
            return d["Contacts"][0]["ContactID"]
    import xero_items                            # then by phone number, as for HubSpot (28 Dec 2026)
    by_phone = xero_items.contact_by_phone(link, [req.get("buyer_phone")])
    if by_phone:
        return by_phone
    d = _call(link, "GET", "/Contacts", params={"where": f'Name.ToLower()=="{_q(name.lower())}"'})
    if d.get("Contacts"):
        return d["Contacts"][0]["ContactID"]
    return None


def find_or_create_contact(link: dict, req: dict) -> tuple:
    """(ContactID, 'existing' | 'created'). A customer PhiXtra already knows there is used as they are."""
    import customer_sync as CS                   # customers from the connected app (26 Dec 2026)
    known, _, _ = CS.known(link, req, "xero")
    if known:
        return known, "existing"
    found = find_contact(link, req)
    if found:
        CS.used(link, req, "xero", found, False)
        return found, "existing"
    email = (req.get("buyer_email") or "").strip().lower()
    name = (req.get("buyer_company") or req.get("buyer_name") or email or "Buyer").strip()[:250]
    person = (req.get("buyer_name") or "").split()
    c = {"Name": name, "EmailAddress": email or None,
         "FirstName": person[0] if person else None, "LastName": " ".join(person[1:]) or None}
    if req.get("buyer_phone"):
        c["Phones"] = [{"PhoneType": "DEFAULT", "PhoneNumber": req["buyer_phone"][:50]}]
    d = _call(link, "POST", "/Contacts", body={"Contacts": [{k: v for k, v in c.items() if v}]})
    CS.used(link, req, "xero", d["Contacts"][0]["ContactID"], True)
    return d["Contacts"][0]["ContactID"], "created"


def _parse_date(s):
    if not s:
        return None
    m = re.match(r"(\d{4}-\d{2}-\d{2})", str(s))
    if m:
        return m.group(1)
    m = re.search(r"/Date\((\d+)", str(s))
    if m:
        return datetime.fromtimestamp(int(m.group(1)) / 1000, timezone.utc).date().isoformat()
    return None


def _inv_view(inv: dict, link: dict, prev: dict = None) -> dict:
    o = dict(prev or {})
    o.update({"invoice_id": inv.get("InvoiceID"), "number": inv.get("InvoiceNumber") or o.get("number") or "",
              "status": inv.get("Status") or o.get("status"), "total": inv.get("Total"),
              "amount_due": inv.get("AmountDue"), "currency": inv.get("CurrencyCode"),
              "due": _parse_date(inv.get("DueDateString") or inv.get("DueDate")),
              "url": f"https://go.xero.com/AccountsReceivable/View.aspx?InvoiceID={inv.get('InvoiceID')}",
              "org": link.get("org_name") or "",
              "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    return o


def _quote_view(xq: dict, link: dict, prev: dict = None) -> dict:
    """The Xero quote kept on the quotation (column xero_invoice, kind='quote').
    Once the business turns it into an invoice in Xero, the invoice fields
    (invoice_id, number, status, amount_due, due) are added by _find_invoice."""
    o = dict(prev or {})
    o.pop("pending", None)
    o.update({"kind": "quote", "quote_id": xq.get("QuoteID") or o.get("quote_id"),
              "quote_number": xq.get("QuoteNumber") or o.get("quote_number") or "",
              "quote_status": xq.get("Status") or o.get("quote_status"),
              "quote_total": xq.get("Total") if xq.get("Total") is not None else o.get("quote_total"),
              "currency": xq.get("CurrencyCode") or o.get("currency"),
              "quote_url": f"https://go.xero.com/app/quotes/view/{xq.get('QuoteID') or o.get('quote_id')}",
              "org": link.get("org_name") or o.get("org") or "",
              "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    if not o.get("invoice_id"):
        o["total"] = o["quote_total"]
    return o


QUOTE_WORDS = {"DRAFT": "Draft quote in Xero", "SENT": "Sent quote in Xero (not yet accepted)",
               "ACCEPTED": "Accepted quote in Xero", "DECLINED": "Quote declined in Xero",
               "INVOICED": "Invoiced in Xero", "DELETED": "Quote deleted in Xero", "PENDING": "Being sent to Xero…",
               "UNLINKED": "Not checked in Xero yet", "PROBLEM": "Not found in Xero"}


def state_of(o: dict) -> dict:
    """Words for what PhiXtra made in Xero. Before 25 Nov 2026 that was a draft
    invoice; since then an accepted quote, which becomes an invoice in Xero.
    Overdue = awaiting payment past its due date."""
    o = dict(o or {})
    if o.get("kind") == "quote" and not o.get("invoice_id"):
        st = "PENDING" if o.get("pending") else (o.get("quote_status") or "ACCEPTED")
        if o.get("problem"):
            st = "PROBLEM"
        elif o.get("unlinked"):
            st = "UNLINKED"
        o["key"] = "Q_" + st
        o["word"] = QUOTE_WORDS.get(st, st.capitalize())
        o["paid"] = False
        o["label"] = f"Xero quote {o.get('quote_number') or ''}".strip()
        o["url"] = o.get("quote_url")
        return o
    st = o.get("status") or "DRAFT"
    if st == "AUTHORISED" and o.get("due") and o["due"] < date.today().isoformat() and float(o.get("amount_due") or 0) > 0:
        st = "OVERDUE"
    o["key"] = st
    o["word"] = STATUS_WORDS.get(st, st.capitalize())
    o["paid"] = st == "PAID"
    o["label"] = f"Invoice {o.get('number') or '(draft)'}"
    return o


# ── which place for an accepted quotation ───────────────────────────────────

def _has_shop(tenant_id: int) -> bool:
    try:
        import woo_orders as _wo
        if _wo.has_shop(tenant_id) or _wo._shopify_on(tenant_id):
            return True
    except Exception:
        pass
    return False


def chosen(tenant_id: int) -> str:
    """'xero' when accepted quotes go to Xero; 'shop' when a shop order is made
    instead; '' when Xero isn't connected."""
    link = link_for(tenant_id)
    if not link or link["status"] == "disconnected" or not link.get("xero_tenant_id"):
        return ""
    # 22 Dec 2026 (user): PhiXtra makes no invoices, so a won quote never goes to Xero:
    # a shop business keeps its shop order.
    return "shop" if _has_shop(tenant_id) else ""


def _latest_sent(cur, tenant_id: int, request_id: int):
    cur.execute("""SELECT * FROM quotations
                    WHERE tenant_id=%s AND request_id=%s AND status='sent'
                    ORDER BY version DESC, id DESC LIMIT 1""", (tenant_id, request_id))
    return cur.fetchone()


def _went_to_shop(q: dict) -> bool:
    """The quotation already became a shop order (WooCommerce or Shopify)."""
    return bool(q.get("woo_order") or q.get("shopify_draft_id"))


def _lead_won(cur, tenant_id: int, req: dict) -> bool:
    if not req.get("lead_id"):
        return False
    try:
        cur.execute("SELECT outcome FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s",
                    (req["lead_id"], tenant_id))
        r = cur.fetchone()
        return bool(r and r["outcome"] == "won")
    except Exception:
        cur.connection.rollback()
        return False


PENDING_STALE = timedelta(minutes=3)


def _no_quote(tenant_id: int, request_id: int) -> dict:
    """Won, but no quotation sent from PhiXtra's quotation maker. why:
    own_software: the business makes quotes in its own software (Quotations ›
      settings), PhiXtra only holds the value: nothing to send, and the quote is
      already in that software (in Xero when that's what they use).
    draft: a PhiXtra quotation exists but was never sent.
    none: no quotation at all."""
    s = qr.settings(tenant_id)
    if s.get("maker") != "phixtra":
        return {"state": "no_quote", "why": "own_software",
                "software": "Xero" if s.get("software") == "xero" else ""}
    conn, cur = _db()
    try:
        cur.execute("SELECT 1 FROM quotations WHERE tenant_id=%s AND request_id=%s AND status IN ('draft','sending') LIMIT 1",
                    (tenant_id, request_id))
        draft = cur.fetchone()
    finally:
        cur.close(); conn.close()
    return {"state": "no_quote", "why": "draft" if draft else "none"}


def for_request(tenant_id: int, request_id: int, refresh: bool = True) -> dict:
    """{state: none | ready | reconnect | made | no_quote | pending, invoice?}.
    no_quote: the deal is Won but no PhiXtra quotation was sent, so there is
    nothing to put in Xero."""
    ensure_tables()
    if not qr.allowed(tenant_id):
        return {"state": "none"}
    req = qr.get(tenant_id, request_id)
    if not req:
        return {"state": "none"}
    own = own_quote(tenant_id, request_id)
    if own:
        # A quote made in Xero and named at Quote sent: the status job keeps it fresh.
        return {"state": "made", "invoice": state_of(own), "own": True}
    # Read, then close, BEFORE calling anything else (chosen() → other modules'
    # ensure_tables may ALTER TABLE quotations): an open read here made that
    # ALTER wait on this same page, and every quotations read queued behind it
    # until the worker was killed (found 26 Nov 2026: hung saves, duplicates).
    conn, cur = _db()
    try:
        q = _latest_sent(cur, tenant_id, request_id)
        lead_won = req["status"] != "won" and not q and _lead_won(cur, tenant_id, req)
        conn.commit()
    finally:
        cur.close(); conn.close()
    if req["status"] != "won":
        if lead_won and chosen(tenant_id) == "xero":
            return _no_quote(tenant_id, request_id)
        return {"state": "none"}
    if not q:
        return _no_quote(tenant_id, request_id) if chosen(tenant_id) == "xero" else {"state": "none"}
    link = link_for(tenant_id)
    o = q.get("xero_invoice")
    if o and o.get("pending"):
        try:
            started = datetime.fromisoformat(o.get("started_at"))
        except Exception:
            started = None
        if started and datetime.now(timezone.utc) - started < PENDING_STALE:
            return {"state": "made", "invoice": state_of(o), "qid": q["id"]}
        o = None                     # a send that never finished: may be tried again (same idempotency key)
    if o:
        o = dict(o)
        # No webhook for quotes, and a fallback when an invoice webhook is missed:
        # re-read at most every 30 minutes, when the page is opened.
        done = o.get("status") in ("PAID", "VOIDED", "DELETED") if o.get("invoice_id") \
            else o.get("quote_status") in ("DELETED",)
        if refresh and link and link["status"] == "active" and not done:
            try:
                last = datetime.fromisoformat(o.get("checked_at")) if o.get("checked_at") else None
                if not last or datetime.now(timezone.utc) - last > timedelta(minutes=30):
                    o = refresh_invoice(tenant_id, q["id"]) or o
            except Exception as e:
                print("⚠️ xero refresh:", e)
        return {"state": "made", "invoice": state_of(o), "qid": q["id"]}
    if _went_to_shop(q):
        return {"state": "none"}     # one handover per sale: it already went to the shop as an order
    if chosen(tenant_id) != "xero":
        return {"state": "none"}
    if link["status"] == "reconnect":
        return {"state": "reconnect", "qid": q["id"]}
    return {"state": "ready", "qid": q["id"]}


def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _tax_type(link: dict, rate: float) -> tuple:
    """(LineAmountTypes, TaxType or None, problem or None) for the quotation's one
    tax rate, matched to the business's own Xero tax rates."""
    s = link.get("settings") or {}
    classes = s.get("tax_classes") or {}
    lists = xero_lists(link["tenant_id"])
    rates = {t["type"]: _num(t["rate"]) for t in lists.get("tax_rates") or []}
    if not rates:
        # Can't read the business's tax rates (connected before 23 Nov 2026).
        if rate == 0:
            return "NoTax", None, None
        if s.get("tax_default"):
            return "Exclusive", s["tax_default"], None
        return "Exclusive", None, None        # the sales account's own tax rate; totals are compared after
    want = ([classes.get("zero")] if rate == 0 else []) + [s.get("tax_default"), classes.get("standard"),
                                                         classes.get("reduced"), classes.get("zero")]
    for t in want:
        if t and t in rates and abs(rates[t] - rate) < 0.001:
            return "Exclusive", t, None
    if rate == 0:
        return "NoTax", None, None
    same = [t for t, r in rates.items() if abs(r - rate) < 0.001]
    if same:
        return "Exclusive", same[0], None
    return None, None, (f"The quotation charges tax at {rate:g}%, but your Xero has no sales tax rate at {rate:g}%. "
                        "Add it in Xero (Settings › Tax rates) or choose it under Integrations › Xero, then try again.")


def _claim(tenant_id: int, qid: int, actor: dict) -> bool:
    """Mark the quotation as being sent, so a second press (or a second
    salesperson) can't send it again at the same time."""
    conn, cur = _db()
    try:
        stale = (datetime.now(timezone.utc) - PENDING_STALE).isoformat(timespec="seconds")
        cur.execute("""UPDATE quotations SET xero_invoice=%s WHERE id=%s AND tenant_id=%s
                          AND (xero_invoice IS NULL OR (xero_invoice->>'pending' = 'true'
                               AND xero_invoice->>'started_at' < %s))""",
                    (psycopg2.extras.Json({"kind": "quote", "pending": True, "by": actor.get("label") or "",
                                           "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}),
                     qid, tenant_id, stale))
        conn.commit()
        return cur.rowcount == 1
    finally:
        cur.close(); conn.close()


def _save(tenant_id: int, qid: int, o):
    conn, cur = _db()
    try:
        cur.execute("UPDATE quotations SET xero_invoice=%s WHERE id=%s AND tenant_id=%s",
                    (psycopg2.extras.Json(o) if o is not None else None, qid, tenant_id))
        conn.commit()
    finally:
        cur.close(); conn.close()


def _quote_from_quotation(tenant_id: int, q: dict, req: dict, link: dict, po: str = "") -> tuple:
    """A sent PhiXtra quotation as a Xero quote body (no contact, no status yet):
    its lines, prices, discounts, charges, tax, reference, terms and branding.
    (body with "_expect" and "_num", or None, problem). Shared by Milestone 2
    (accepted quote after the sale) and M5 (Xero quote + PDF when sending)."""
    import quote_quotes as qq
    d = q.get("data") or {}
    s = link.get("settings") or {}
    acct = s.get("account_code") or None
    rate = _num((d.get("tax") or {}).get("rate"))
    amount_types, tax_type, problem = _tax_type(link, rate)
    if problem:
        return None, problem + " Nothing was sent."
    own = {}                                    # products with their own VAT rate (27 Dec 2026)
    for v in {qq.line_vat(d, ln) for ln in d.get("lines") or []} - {None, rate}:
        _, own[v], problem = _tax_type(link, v)
        if problem:
            return None, problem + " Nothing was sent."
        own[v] = own[v] or "NONE"
    # Each line is linked to its Xero item, with the item's own account and tax rate (28 Dec 2026).
    import xero_items
    mine = xero_items.of_products(tenant_id, [ln.get("product_id") for ln in d.get("lines") or [] if not ln.get("mto")])
    rates = s.get("rates") or {}
    lines = []
    for ln in d.get("lines") or []:
        if ln.get("price") is None or not ln.get("qty"):
            continue
        li = {"Description": (ln.get("name") or "Item")[:4000] + (f" ({ln['code']})" if ln.get("code") else ""),
              "Quantity": float(ln["qty"]), "UnitAmount": round(float(ln["price"]), 4)}
        if _num(ln.get("disc")):
            li["DiscountRate"] = round(_num(ln["disc"]), 2)
        if qq.line_vat(d, ln) in own:
            li["TaxType"] = own[qq.line_vat(d, ln)]
        it = mine.get(str(ln.get("product_id") or "")) or {}
        sd, charged = it.get("SalesDetails") or {}, qq.line_vat(d, ln)
        charged = rate if charged is None else charged
        if it.get("Code"):
            li["ItemCode"] = it["Code"]
        if sd.get("AccountCode"):
            li["AccountCode"] = sd["AccountCode"]
        # the item's own tax rate, unless staff approved another one: the total is always the approved one
        if amount_types != "NoTax" and sd.get("TaxType") in rates and abs(rates[sd["TaxType"]]["rate"] - charged) < 0.001:
            li["TaxType"] = sd["TaxType"]
        lines.append(li)
    for c in d.get("charges") or []:
        amt = _num(c.get("price"))
        if amt:
            lines.append({"Description": (c.get("name") or "Charge")[:4000], "Quantity": float(c.get("qty") or 1),
                          "UnitAmount": amt})
    if not lines:
        return None, "The quotation has no priced lines to send to Xero."
    for li in lines:
        if acct:
            li.setdefault("AccountCode", acct)
        if tax_type:
            li.setdefault("TaxType", tax_type)
    # What the buyer saw on the PhiXtra quotation, to check Xero's sum against.
    try:
        expect = float(qq.to_doc(tenant_id, q, qq.qd.get(tenant_id), req)["total"])
    except Exception as e:
        print("⚠️ xero quote expected total:", e)
        expect = None
    num = q["number"] + (f" v{q['version']}" if (q.get("version") or 1) > 1 else "")
    po = (po or (req.get("ai_answer") or {}).get("po") or "").strip()
    ref = (f"{num} · PO {po}" if po else num)[:255]
    xq = {"Date": date.today().isoformat(),
          "LineAmountTypes": amount_types, "Reference": ref, "Title": f"Quotation {num}"[:100],
          "LineItems": lines}
    if d.get("valid_until"):
        xq["ExpiryDate"] = d["valid_until"][:10]
    cur_code = (q.get("currency") or req.get("quote_currency") or "").upper()
    if cur_code:
        xq["CurrencyCode"] = cur_code
    summary = qq.note_text(d).strip()
    if summary:
        xq["Summary"] = summary[:3000]
    terms = " · ".join(x for x in (d.get("deliver_terms"), d.get("deliver_place")) if x)
    if terms:
        xq["Terms"] = ("Delivery: " + terms)[:4000]
    if s.get("branding_theme"):
        xq["BrandingThemeID"] = s["branding_theme"]
    xq["_expect"], xq["_num"] = expect, num
    return xq, ""


def sends_xero_quote(tenant_id: int) -> bool:
    """"Quote prepared in Xero" chosen (22 Dec 2026, user): your AI Agent makes the draft
    quote in Xero and, once approved, the customer gets the Xero quote (Xero's PDF)."""
    try:
        if qr.settings(tenant_id).get("draft_in") != "xero":
            return False
    except Exception:
        return False
    link = link_for(tenant_id)
    return bool(link and link["status"] == "active" and link.get("xero_tenant_id"))


def quotes_via_xero(tenant_id: int) -> bool:
    """The sent quotation is in Xero too: while Xero is connected and quotes are made in PhiXtra (28 Dec 2026, as for
    HubSpot). The customer gets the PhiXtra PDF, or Xero's with "Quote prepared in Xero"."""
    try:
        if sends_xero_quote(tenant_id):
            return True
        link = link_for(tenant_id)
        return bool(qr.settings(tenant_id).get("maker") == "phixtra" and link and link["status"] == "active" and link.get("xero_tenant_id"))
    except Exception:
        return False


def _sig(body: dict) -> str:
    """What the Xero draft shows of a quotation: the same = nothing to update there."""
    return hashlib.sha1(json.dumps({k: v for k, v in body.items() if k not in ("Date", "_expect", "_num")},
                                   sort_keys=True, default=str).encode()).hexdigest()


def draft_saved(tenant_id: int, qids) -> None:
    """A draft changed: staff saved it (26 Dec 2026, user), or its Xero price moved (28 Dec 2026). The AI Agent's draft
    quote in Xero follows it, in the background so nothing waits. Only with "Quote prepared in Xero" and only when Xero
    has this draft. Never raises."""
    qids = list(qids) if isinstance(qids, (list, tuple, set)) else [qids]

    def work():
        import quote_quotes as qq
        for qid in qids:                      # one after the other: a price can be on many drafts
            try:
                if not sends_xero_quote(tenant_id):
                    return
                q = qq.get(tenant_id, qid)
                if q and q["status"] == "draft" and q["request_id"]:
                    push_draft(tenant_id, q, qr.get(tenant_id, q["request_id"]), qr.AUTO_ACTOR, follow=True)
            except Exception as e:
                print(f"⚠️ xero draft follows {tenant_id}/{qid}:", e)
    if qids:
        threading.Thread(target=work, daemon=True).start()


def _put_quote(tenant_id: int, q: dict, req: dict, link: dict, actor: dict, draft: bool, follow: bool = False) -> tuple:
    """_make_quote, one at a time per request: a draft being updated never lands after the approved one."""
    import hubspot_link
    import quote_quotes as qq
    with hubspot_link._one_at_a_time(req["id"]) as mine:
        if draft:
            q = qq.get(tenant_id, q["id"]) if mine else None     # as it is now, not as it was before waiting
            if not q or q["status"] != "draft":
                return True, {}
            if follow:
                own = own_quote(tenant_id, req["id"]) or {}
                if own.get("quotation_id") != q["id"] or own.get("source") != "phixtra" or own.get("quote_status") != "DRAFT":
                    return True, {}
                body, _problem = _quote_from_quotation(tenant_id, q, req, link)
                if body and own.get("sig") == _sig(body):
                    return True, own
        return _make_quote(tenant_id, q, req, link, actor, draft)


def _make_quote(tenant_id: int, q: dict, req: dict, link: dict, actor: dict, draft: bool) -> tuple:
    """Make the Xero quote for this quotation version as a DRAFT, or bring the draft already
    made for it up to date (lines, prices, terms). (True, view) or (False, problem).
    Raises XeroError when Xero refuses."""
    own = own_quote(tenant_id, req["id"]) or {}
    body, problem = _quote_from_quotation(tenant_id, q, req, link)
    if not body:
        return False, problem
    expect = body.pop("_expect")
    body.pop("_num", None)
    sig = _sig(body)
    num = q["number"] + (f" v{q['version']}" if (q.get("version") or 1) > 1 else "")
    what = ""
    if own.get("quotation_id") == q["id"] and own.get("quote_id") and own.get("quote_status") != "DELETED":
        xq = (_call(link, "GET", f"/Quotes/{own['quote_id']}", quotes=True).get("Quotes") or [{}])[0]
        if xq.get("Status") == "DRAFT":
            upd = dict(body, QuoteID=own["quote_id"], Status="DRAFT",
                       Contact={"ContactID": own.get("contact_id") or (xq.get("Contact") or {}).get("ContactID")})
            fp = hashlib.sha1(json.dumps(upd, sort_keys=True, default=str).encode()).hexdigest()[:10]
            xq = (_call(link, "POST", "/Quotes", body={"Quotes": [upd]}, idem=f"phxu-{tenant_id}-{q['id']}-{fp}",
                        quotes=True).get("Quotes") or [{}])[0] or xq
            what = f"Draft quote {xq.get('QuoteNumber') or own.get('quote_number') or ''} brought up to date in Xero"
        view = _quote_view(xq, link, dict(own, phixtra_total=expect, draft=draft and xq.get("Status") == "DRAFT"))
    else:
        contact_id, contact_how = find_or_create_contact(link, req)
        body.update(Contact={"ContactID": contact_id}, Status="DRAFT")
        fp = hashlib.sha1(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:10]
        res = _call(link, "POST", "/Quotes", body={"Quotes": [body]}, idem=f"phxs-{tenant_id}-{q['id']}-{fp}", quotes=True)
        xq = (res.get("Quotes") or [{}])[0]
        if not xq.get("QuoteID"):
            return False, "Xero didn't return the quote."
        view = _quote_view(xq, link, {"kind": "quote", "source": "phixtra", "quotation_id": q["id"],
                                      "contact": contact_how, "contact_id": contact_id,
                                      "reference": body.get("Reference") or "", "phixtra_total": expect,
                                      "by": (actor or {}).get("label") or "", "draft": draft,
                                      "created_at": date.today().isoformat(),
                                      **({"earlier": _earlier(own)} if _earlier(own) else {})})
        what = (f"Your AI Agent prepared quotation {num} in Xero as draft quote {view.get('quote_number') or ''}"
                if draft else f"Quotation {num} made in Xero as quote {view.get('quote_number') or ''}")
        if contact_how == "created":
            what += "; a new Xero contact was made for the buyer"
    if expect is not None and view.get("quote_total") is not None and abs(_num(view["quote_total"]) - expect) > 0.05:
        view["total_differs"] = True
    view["sig"] = sig
    conn, cur = _db()
    try:
        _save_own(cur, req["id"], view)      # kept: a retry reuses this Xero quote
        if what:
            qr._event(cur, req["id"], " ".join(what.split()), (actor or {}).get("label") or "")
        conn.commit()
    finally:
        cur.close(); conn.close()
    return True, view


def _earlier(own: dict) -> list:
    """[{id, number}]: Xero quotes of this request's earlier versions the buyer has, still to be Declined there."""
    out = list(own.get("earlier") or [])
    if own.get("source") == "phixtra" and own.get("quote_id") and not own.get("draft") and own.get("quote_status") != "DELETED":
        out.append({"id": own["quote_id"], "number": own.get("quote_number") or ""})
    return out


def _decline_earlier(tenant_id: int, request_id: int, link: dict, actor: dict) -> str:
    """The buyer has the revised quotation: the earlier version's quote in Xero is Declined (28 Dec 2026, user).
    One accepted or invoiced in Xero is left as it is. Returns a short note. Never raises."""
    note, left, lines = "", [], []
    for e in (own_quote(tenant_id, request_id) or {}).get("earlier") or []:
        n = e.get("number") or ""
        try:
            xq = (_call(link, "GET", f"/Quotes/{e['id']}", quotes=True).get("Quotes") or [{}])[0]
            st = xq.get("Status")
            if st == "DRAFT":                          # sent to the buyer, but Xero wasn't told at the time
                xq = _set_quote_status(link, xq, "SENT") or xq
                st = xq.get("Status")
            if st == "SENT":
                _set_quote_status(link, xq, "DECLINED")
                lines.append(f"Xero quote {n} marked Declined: a revised quotation was sent")
                note += f" The earlier quote {n} is Declined in Xero."
            elif st in ("ACCEPTED", "INVOICED"):
                note += f" The earlier quote {n} stays as it is in Xero ({QUOTE_WORDS[st]})."
        except Exception as x:
            if not isinstance(x, XeroError):
                print(f"⚠️ xero earlier quote {tenant_id}/{request_id}:", x)
            left.append(e)
            lines.append(f"The earlier Xero quote {n} wasn't marked Declined: Xero wasn't updated. Mark it Declined there")
            note += f" Xero didn't mark the earlier quote {n} Declined: mark it Declined there."
    conn, cur = _db()
    try:
        cur.execute("""UPDATE quote_requests SET xero_quote = CASE WHEN %s THEN jsonb_set(xero_quote, '{earlier}', %s) ELSE xero_quote - 'earlier' END
                        WHERE id=%s AND xero_quote ? 'earlier'""", (bool(left), psycopg2.extras.Json(left), request_id))
        for t in lines:
            qr._event(cur, request_id, t, (actor or {}).get("label") or "")
        conn.commit()
    finally:
        cur.close(); conn.close()
    return note


def push_draft(tenant_id: int, q: dict, req: dict, actor: dict, follow: bool = False) -> str:
    """"Quote prepared in Xero": your AI Agent's draft goes into Xero as a DRAFT quote for
    the buyer's Xero contact straight away, and follows the quotation (new items) until it
    is sent. Never raises. Returns a short note."""
    link = link_for(tenant_id)
    if not link or link["status"] != "active":
        return ""
    try:
        ok, view = _put_quote(tenant_id, q, req, link, actor, draft=True, follow=follow)
    except XeroError as e:
        ok, view = False, str(e)
    except Exception as e:
        print(f"⚠️ xero draft {tenant_id}/{q.get('id')}:", e)
        ok, view = False, "Couldn't reach Xero just now"
    if not ok:
        conn, cur = _db()
        try:
            qr._event(cur, req["id"], f"The draft quote wasn't put in Xero: {view}"[:500], (actor or {}).get("label") or "")
            conn.commit()
        finally:
            cur.close(); conn.close()
        return f" Xero wasn't updated ({view})."
    return f" It's draft quote {view.get('quote_number')} in Xero." if view else ""


def drop_draft(tenant_id: int, request_id: int, qid: int, actor: dict) -> None:
    """The draft was deleted in PhiXtra: its draft quote in Xero is deleted too (only a
    draft PhiXtra made for that quotation). Never raises."""
    try:
        own = own_quote(tenant_id, request_id) or {}
        if own.get("quotation_id") != qid or not own.get("quote_id") or own.get("source") != "phixtra":
            return
        link = link_for(tenant_id)
        if not link or link["status"] != "active":
            return
        xq = (_call(link, "GET", f"/Quotes/{own['quote_id']}", quotes=True).get("Quotes") or [{}])[0]
        if xq.get("Status") != "DRAFT":
            return
        xq = _set_quote_status(link, xq, "DELETED") or xq
        conn, cur = _db()
        try:
            _save_own(cur, request_id, dict(_quote_view(xq, link, own), draft=False))
            qr._event(cur, request_id, f"Draft quote {own.get('quote_number') or ''} deleted in Xero".replace("  ", " "),
                      (actor or {}).get("label") or "")
            conn.commit()
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print(f"⚠️ xero drop draft {tenant_id}/{qid}:", e)


def prepare_quotation(tenant_id: int, q: dict, req: dict, actor: dict) -> tuple:
    """Before a PhiXtra quotation is sent: the Xero quote for this version is made (or its
    draft brought up to date with the approved lines). With "Quote prepared in Xero" the
    customer gets Xero's PDF; otherwise the PhiXtra PDF (pdf None here).
    (ok, {"pdf", "view"} | problem). finish_quotation() marks it Sent once the buyer has it."""
    link = link_for(tenant_id)
    if not link or link["status"] != "active":
        return False, "Xero isn't connected, so the quotation can't be made in Xero. Connect Xero again under Integration."
    try:
        ok, view = _put_quote(tenant_id, q, req, link, actor, draft=False)
        if not ok:
            return False, view
        pdf = _pdf(link, f"/Quotes/{view['quote_id']}") if sends_xero_quote(tenant_id) else None
    except XeroError as e:
        return False, str(e) + " Nothing was sent."
    return True, {"pdf": pdf, "view": view}


def push_sent(tenant_id: int, q: dict, req: dict, actor: dict) -> str:
    """"Quote prepared in PhiXtra": the buyer has the quotation, now it is added to Xero, marked Sent. Xero not answering
    never stops a quotation. Returns a short note. Never raises."""
    link = link_for(tenant_id)
    if not link or link["status"] != "active":
        return ""
    try:
        ok, view = _put_quote(tenant_id, q, req, link, actor, draft=False)
    except XeroError as e:
        ok, view = False, str(e)
    except Exception as e:
        print(f"⚠️ xero sent quotation {tenant_id}/{q.get('id')}:", e)
        ok, view = False, "Couldn't reach Xero just now."
    if not ok:
        conn, cur = _db()
        try:
            qr._event(cur, req["id"], f"The quotation wasn't added to Xero: {view}"[:500], (actor or {}).get("label") or "")
            conn.commit()
        finally:
            cur.close(); conn.close()
        return f" Xero wasn't updated ({str(view).rstrip('.')})."
    note = finish_quotation(tenant_id, req["id"], view, "", actor) or ""
    return f" It is quote {view.get('quote_number')} in Xero." + note


def finish_quotation(tenant_id: int, request_id: int, view: dict, via: str, actor: dict) -> str:
    """The buyer has the quotation: mark the Xero quote Sent and follow it
    (Accepted → Won after the salesperson confirms, then the invoice). Returns a note."""
    link = link_for(tenant_id)
    note = ""
    try:
        xq = (_call(link, "GET", f"/Quotes/{view['quote_id']}", quotes=True).get("Quotes") or [{}])[0]
        if xq.get("Status") == "DRAFT":
            xq = _set_quote_status(link, xq, "SENT") or xq
        view = _quote_view(xq, link, view)
    except XeroError as e:
        note = f" The buyer has it, but Xero didn't mark quote {view.get('quote_number')} Sent ({e}): mark it Sent in Xero."
    conn, cur = _db()
    try:
        _save_own(cur, request_id, view)
        view["draft"] = False
        _save_own(cur, request_id, view)
        if view.get("quote_status") == "SENT":
            qr._event(cur, request_id, f"Xero quote {view.get('quote_number')} marked Sent", (actor or {}).get("label") or "")
        conn.commit()
    finally:
        cur.close(); conn.close()
    if view.get("earlier"):
        note += _decline_earlier(tenant_id, request_id, link, actor)
    return note


def create_invoice(tenant_id: int, request_id: int, actor: dict, po: str = "") -> tuple:
    """Accepted PhiXtra quotation → an ACCEPTED quote in the business's Xero
    (Milestone 2, 25 Nov 2026). The business turns it into an invoice in Xero.
    Name kept from the draft-invoice version (route and staff permission use it)."""
    import quote_quotes as qq
    st = for_request(tenant_id, request_id, refresh=False)
    if st["state"] == "made":
        o = st["invoice"]
        return True, f"{o.get('label') or 'It'} is already in Xero for this quotation. Nothing was sent again."
    if st["state"] == "reconnect":
        return False, "PhiXtra no longer has access to your Xero. Connect Xero again under Integration."
    if st["state"] == "no_quote":
        if st.get("why") == "own_software":
            return False, "This business makes its quotes in its own software, so PhiXtra has no items to send to Xero."
        if st.get("why") == "draft":
            return False, "The quotation is still a draft. Send it to the buyer first, then send it to Xero."
        return False, "No quotation was made in PhiXtra on this deal, so there is nothing to send to Xero."
    if st["state"] != "ready":
        return False, "This quotation can't be sent to Xero."
    link = link_for(tenant_id)
    req = qr.get(tenant_id, request_id)
    conn, cur = _db()
    try:
        q = _latest_sent(cur, tenant_id, request_id)
    finally:
        cur.close(); conn.close()
    xq0, problem = _quote_from_quotation(tenant_id, q, req, link, po)
    if not xq0:
        return False, problem
    expect, num = xq0.pop("_expect"), xq0.pop("_num")
    if not _claim(tenant_id, q["id"], actor):
        return True, "This quotation is already being sent to Xero, or is there already. Nothing was sent again."
    try:
        contact_id, contact_how = find_or_create_contact(link, req)
        xq = dict(xq0, Contact={"ContactID": contact_id}, Status="SENT")
        res = _call(link, "POST", "/Quotes", body={"Quotes": [xq]}, idem=f"phxq-{tenant_id}-{q['id']}", quotes=True)
    except XeroError as e:
        _save(tenant_id, q["id"], None)          # nothing made: free to try again
        return False, str(e) + " Nothing was sent."
    except Exception as e:
        _save(tenant_id, q["id"], None)
        print("⚠️ xero quote create:", e)
        return False, "Couldn't send the quote to Xero just now. Nothing was sent. Please try again."
    made = (res.get("Quotes") or [{}])[0]
    o = _quote_view(made, link, {"contact": contact_how, "contact_id": contact_id, "reference": xq0.get("Reference") or "",
                                 "phixtra_total": expect, "by": actor.get("label") or "",
                                 "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    _save(tenant_id, q["id"], o)                 # kept from here on: never sent again
    # Step 2: the buyer accepted in PhiXtra, so mark it accepted in Xero.
    accept_note = ""
    if made.get("QuoteID") and made.get("Status") != "ACCEPTED":
        try:
            r2 = _call(link, "POST", f"/Quotes/{made['QuoteID']}", quotes=True,
                       body={"Quotes": [{"QuoteID": made["QuoteID"], "Contact": {"ContactID": contact_id},
                                         "Date": xq["Date"], "Status": "ACCEPTED"}]})
            o = _quote_view((r2.get("Quotes") or [{}])[0], link, o)
            _save(tenant_id, q["id"], o)
        except XeroError as e:
            print("⚠️ xero quote accept:", e)
            accept_note = " Xero didn't let PhiXtra mark it accepted; mark it Accepted in Xero."
    diff = ""
    if expect is not None and o.get("quote_total") is not None and abs(_num(o["quote_total"]) - expect) > 0.05:
        diff = (f" Check it: Xero's total is {_num(o['quote_total']):.2f}, the PhiXtra quotation's is {expect:.2f}"
                " (usually a tax rate difference).")
        o["total_differs"] = True
        _save(tenant_id, q["id"], o)
    conn, cur = _db()
    try:
        what = f"Sent to Xero as quote {o.get('quote_number') or ''} ({QUOTE_WORDS.get(o.get('quote_status'), o.get('quote_status'))}) from {num}"
        if contact_how == "created":
            what += "; a new Xero contact was made for the buyer"
        qr._event(cur, request_id, " ".join(what.split()), actor.get("label") or "")
        conn.commit()
    finally:
        cur.close(); conn.close()
    return True, (f"Quote {o.get('quote_number') or ''} is in Xero as accepted. Turn it into an invoice in Xero "
                  "(Quotes › Accepted › Create invoice).").replace("  ", " ") + accept_note + diff


def _find_invoice(link: dict, o: dict):
    """The invoice the business made in Xero from the accepted quote: same
    contact, dated on or after the quote, reference or quote number matching."""
    if not o.get("contact_id"):
        return None
    d = _call(link, "GET", "/Invoices", params={"where": f'Type=="ACCREC"&&Contact.ContactID==guid("{_q(o["contact_id"])}")',
                                                 "order": "Date DESC", "page": 1})
    keys = [k for k in (o.get("reference"), o.get("quote_number")) if k]
    since = (o.get("created_at") or "")[:10]
    for inv in d.get("Invoices") or []:
        if inv.get("Status") in ("DELETED", "VOIDED"):
            continue
        refs = " ".join(str(inv.get(f) or "") for f in ("Reference", "InvoiceNumber"))
        dt = _parse_date(inv.get("DateString") or inv.get("Date")) or ""
        if dt >= since and any(k in refs for k in keys):
            return inv
    return None


def refresh_invoice(tenant_id: int, quotation_id: int):
    """Re-read what PhiXtra made in Xero; writes a history line when its state changes."""
    link = link_for(tenant_id)
    if not link or link["status"] != "active":
        return None
    conn, cur = _db()
    try:
        cur.execute("SELECT id, request_id, xero_invoice FROM quotations WHERE id=%s AND tenant_id=%s", (quotation_id, tenant_id))
        q = cur.fetchone()
    finally:
        cur.close(); conn.close()
    old = dict((q or {}).get("xero_invoice") or {})
    if not old or old.get("pending"):
        return None
    new = old
    if old.get("invoice_id"):
        d = _call(link, "GET", f"/Invoices/{old['invoice_id']}")
        new = _inv_view((d.get("Invoices") or [{}])[0], link, old)
    elif old.get("quote_id"):
        d = _call(link, "GET", f"/Quotes/{old['quote_id']}", quotes=True)
        new = _quote_view((d.get("Quotes") or [{}])[0], link, old)
        if new.get("quote_status") == "INVOICED":
            inv = _find_invoice(link, new)
            if inv:
                new = _inv_view(inv, link, new)
    else:
        return None
    before, after = state_of(old), state_of(new)
    if after["key"] == "PAID" and before["key"] != "PAID" and not new.get("paid_at"):
        new["paid_at"] = new["checked_at"]
    conn, cur = _db()
    try:
        cur.execute("UPDATE quotations SET xero_invoice=%s WHERE id=%s", (psycopg2.extras.Json(new), quotation_id))
        if before["key"] != after["key"] or before.get("label") != after.get("label"):
            qr._event(cur, q["request_id"], f"{after['label']}: {after['word']}", "Xero")
        conn.commit()
    finally:
        cur.close(); conn.close()
    return new


# ── webhooks ────────────────────────────────────────────────────────────────

def webhook_ok(body: bytes, signature: str) -> bool:
    key = os.getenv("XERO_WEBHOOK_KEY", "").strip()
    if not key or not signature:
        return False
    want = base64.b64encode(hmac.new(key.encode(), body, hashlib.sha256).digest()).decode()
    return hmac.compare_digest(want, signature.strip())


def handle_events(payload: dict):
    """22 Dec 2026 (user): PhiXtra stops at the accepted quote, so Xero's invoice events
    are no longer read. The webhook still answers Xero.
    26 Dec 2026: contact events say which customers changed (customer_sync.py)."""
    import customer_sync as CS
    who = {}
    for ev in payload.get("events") or []:
        if str(ev.get("eventCategory")).upper() == "CONTACT" and ev.get("resourceId") and ev.get("tenantId"):
            who.setdefault(ev["tenantId"], []).append(ev["resourceId"])
    for xt, ids in who.items():
        CS.told("xero", xt, ids)
    return
    ids = {}
    for ev in payload.get("events") or []:
        if ev.get("eventCategory") == "INVOICE" and ev.get("resourceId") and ev.get("tenantId"):
            ids.setdefault(ev["tenantId"], set()).add(ev["resourceId"])
    if not ids:
        return
    ensure_tables()
    conn, cur = _db()
    try:
        for xt, inv_ids in ids.items():
            cur.execute("""SELECT q.id, q.tenant_id FROM quotations q JOIN xero_links x ON x.tenant_id=q.tenant_id
                            WHERE x.xero_tenant_id=%s AND q.xero_invoice->>'invoice_id' = ANY(%s)""",
                        (xt, list(inv_ids)))
            rows = cur.fetchall()
            cur.execute("""SELECT r.id, r.tenant_id FROM quote_requests r JOIN xero_links x ON x.tenant_id=r.tenant_id
                            WHERE x.xero_tenant_id=%s AND r.xero_quote->>'invoice_id' = ANY(%s)""",
                        (xt, list(inv_ids)))
            own_rows = cur.fetchall()
            conn.commit()
            for r in rows:
                try:
                    refresh_invoice(r["tenant_id"], r["id"])
                except Exception as e:
                    print("⚠️ xero webhook refresh:", e)
            for r in own_rows:
                try:
                    refresh_own_quote(r["tenant_id"], r["id"])
                except Exception as e:
                    print("⚠️ xero webhook own quote:", e)
    finally:
        cur.close(); conn.close()


def invoices_for_requests(tenant_id: int, request_ids: list) -> dict:
    """{request_id: invoice state} for the Sales Pipeline Quotation column."""
    if not request_ids:
        return {}
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT DISTINCT ON (request_id) request_id, xero_invoice FROM quotations
                        WHERE tenant_id=%s AND request_id = ANY(%s) AND status='sent'
                        ORDER BY request_id, version DESC, id DESC""", (tenant_id, list(request_ids)))
        out = {r["request_id"]: state_of(r["xero_invoice"]) for r in cur.fetchall() if r["xero_invoice"]}
        # Quotes made in Xero (Milestone 3): the quote, then its invoice.
        cur.execute("""SELECT id, xero_quote FROM quote_requests
                        WHERE tenant_id=%s AND id = ANY(%s) AND xero_quote IS NOT NULL""", (tenant_id, list(request_ids)))
        for r in cur.fetchall():
            out.setdefault(r["id"], state_of(r["xero_quote"]))
        return out
    finally:
        cur.close(); conn.close()


# ── Quotes made in Xero (Milestone 3, 26 Nov 2026) ─────────────────────────
# The business makes its quotes in Xero (Quotations › Settings: own software).
# At Quote sent the salesperson types the Xero quote number; PhiXtra finds that
# quote in the connected Xero, checks it is for this buyer, and keeps it on the
# request (quote_requests.xero_quote, same shape as quotations.xero_invoice with
# kind='quote', source='own'). A job runs every 5 minutes: Accepted / Invoiced
# → Won, Declined → Lost (both stop the deal's follow-ups). Then the invoice
# made from it is found (_find_invoice) and followed until paid, also every 2
# minutes. Since 27 Nov 2026 it asks Xero once per business per pass for all
# changed quotes and once per 50 followed invoices (_own_tenant_pass), not once
# per deal. Businesses with no Xero quote waiting are never called.

XERO_ACTOR = {"key": None, "label": "Xero"}
OWN_LOOP_SECONDS = 60          # looks what is due: items (xero_items.EVERY) and quotes (QUOTES_EVERY)
QUOTES_EVERY = timedelta(minutes=4, seconds=30)   # so every 5 minutes: Xero's free plan allows 1,000 requests a day
OWN_PER_TENANT = 40            # Xero allows 60 calls a minute per organisation
_NAME_NOISE = {"ltd", "limited", "inc", "llc", "plc", "co", "company", "the", "gmbh", "pty", "sa", "srl", "bv", "corp"}


def follows_own_quotes(tenant_id: int) -> bool:
    """True when this business quotes in its own software and that software is
    Xero, connected to PhiXtra: the quote number typed at Quote sent is then
    looked up in Xero and followed. One answer only (27 Nov 2026): Quotations ›
    Settings (maker + software); Integration › Xero writes into it."""
    try:
        s = qr.settings(tenant_id)
    except Exception:
        return False
    if s.get("maker") != "own" or s.get("software") != "xero":
        return False
    link = link_for(tenant_id)
    return bool(link and link["status"] != "disconnected" and link.get("xero_tenant_id"))


def own_quote(tenant_id: int, request_id: int):
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT xero_quote FROM quote_requests WHERE id=%s AND tenant_id=%s", (request_id, tenant_id))
        r = cur.fetchone()
    finally:
        cur.close(); conn.close()
    return dict(r["xero_quote"]) if r and r.get("xero_quote") else None


def _xero_codes(tenant_id: int, product_ids: list) -> dict:
    """product id → {"code", "price", "name"} for products that are Xero items (M5)."""
    ids = [str(i) for i in product_ids if i]
    if not ids:
        return {}
    conn, cur = _db()
    try:
        cur.execute("""SELECT id::text AS id, name, price, price_on_request, attributes FROM products
                        WHERE tenant_id=%s AND id::text = ANY(%s) AND source_ref LIKE 'xero:%%'""", (int(tenant_id), ids))
        out = {}
        for r in cur.fetchall():
            try:
                code = (json.loads(r["attributes"] or "{}").get("xero_code") or "").strip()
            except (TypeError, ValueError):
                code = ""
            if code:
                out[r["id"]] = {"code": code, "name": r["name"] or "",
                                "price": None if r["price_on_request"] else float(r["price"] or 0)}
        return out
    finally:
        cur.close(); conn.close()


def draft_quote_for_request(tenant_id: int, request_id: int) -> tuple:
    """M5 (27 Nov 2026), quotes made in Xero: the AI Agent puts the buyer's
    request into the business's Xero as a DRAFT quote, for the salesperson to
    finish (prices, terms) and send. Lines that are Xero items go in by item
    code, so Xero fills in the item's own price, account and tax; other lines
    go in as text for the salesperson to price. Kept on the request
    (xero_quote, source='ai_draft') and followed by the 2-minute job like any
    Xero quote: Sent → Quote sent, Accepted → Won, Declined → Lost, then the
    invoice until paid. Once per request (Idempotency-Key). (ok, message)."""
    if not follows_own_quotes(tenant_id):
        return False, "This business doesn't make its quotes in Xero."
    req = qr.get(tenant_id, request_id)
    if not req:
        return False, "Request not found."
    if req.get("status") != "to_quote":
        return False, "Only a request still to quote gets a draft."
    if own_quote(tenant_id, request_id):
        return True, "This request already has a quote in Xero."
    link = link_for(tenant_id)
    if not link or link["status"] != "active":
        return False, "Xero isn't connected."
    s = link.get("settings") or {}
    codes = _xero_codes(tenant_id, [ln.get("product_id") for ln in req.get("lines") or []])
    # A line not linked to a Xero item (typed by hand, or by the AI) still matches
    # one by its Xero item code or exact name.
    by_word = {}
    every = qr.products_for(tenant_id)
    all_items = _xero_codes(tenant_id, [pid for pid, p in every.items() if p.get("sku")])
    for pid, item in all_items.items():
        by_word.setdefault(item["code"].strip().lower(), item)
        by_word.setdefault((item.get("name") or "").strip().lower(), item)
    lines = []
    import quote_quotes as _qq
    for ln in req.get("lines") or []:
        if ln.get("fit") == "held" or ln.get("option") == "B":
            continue        # photo enquiries: on hold stays off; Option B is the alternative
        qty = float(ln.get("qty") or 1)
        item = codes.get(str(ln.get("product_id") or "")) or by_word.get((ln.get("name") or "").strip().lower())
        note = _qq.quotation_note(ln).strip()     # never the team's own notes
        name = (item or {}).get("name") or ln.get("name") or "Item"
        # Xero needs a price on every line (27 Nov 2026: "Unit Amount cannot be
        # empty"): a Xero item's own sales price, read from Xero; other lines 0,
        # for the salesperson to price in Xero.
        li = {"Description": (name + (f" ({note})" if note else ""))[:4000], "Quantity": qty,
              "UnitAmount": round(float((item or {}).get("price") or 0), 4) if item else 0}
        if item:
            li["ItemCode"] = item["code"]
            item_priced = item.get("price") is not None
        else:
            item_priced = False
        if ln.get("mto"):
            # RFQ Agent (17 Dec 2026): made to the customer's details. The Xero item's own
            # price doesn't apply: the price rules' price, else 0 for the salesperson to price.
            import rfq_agent as _rfq
            det = _rfq.details_text(ln)
            li["Description"] = (name + (f" ({det})" if det else ""))[:4000]
            rp = ln.get("price") if ln.get("price_by") == "rules" else None
            li["UnitAmount"] = round(float(rp), 4) if rp is not None else 0
            item_priced = rp is not None
        if s.get("account_code"):
            li["AccountCode"] = s["account_code"]
        if s.get("tax_default"):
            li["TaxType"] = s["tax_default"]
        li["_priced"] = item_priced
        lines.append(li)
    # the price rules' one-off charges and delivery (RFQ Agent), as lines of their own
    try:
        import rfq_agent as _rfq
        for c in _rfq.rules_charges(req.get("lines")):
            li = {"Description": c["name"][:4000], "Quantity": 1, "UnitAmount": round(float(c["price"]), 4), "_priced": True}
            if s.get("account_code"):
                li["AccountCode"] = s["account_code"]
            if s.get("tax_default"):
                li["TaxType"] = s["tax_default"]
            lines.append(li)
    except Exception as e:
        print("⚠️ xero draft quote: price rules charges:", e)
    if not lines:
        return False, "The request has no lines to put in a quote."
    try:
        contact_id, contact_how = find_or_create_contact(link, req)
        priced = sum(1 for li in lines if li.pop("_priced"))
        xq = {"Contact": {"ContactID": contact_id}, "Date": date.today().isoformat(), "Status": "DRAFT",
              "Reference": f"R-{req['ref_no']}", "Title": "Quotation"[:100], "LineItems": lines}
        # No Summary: it prints on the PDF the buyer gets. The salesperson adds their own.
        if s.get("branding_theme"):
            xq["BrandingThemeID"] = s["branding_theme"]
        # The key includes the content, so a corrected retry isn't answered with Xero's earlier refusal.
        fp = hashlib.sha1(json.dumps(xq, sort_keys=True, default=str).encode()).hexdigest()[:10]
        res = _call(link, "POST", "/Quotes", body={"Quotes": [xq]}, idem=f"phxd-{tenant_id}-{request_id}-{fp}", quotes=True)
    except XeroError as e:
        return False, str(e)
    made = (res.get("Quotes") or [{}])[0]
    if not made.get("QuoteID"):
        return False, "Xero didn't return the quote."
    o = _quote_view(made, link, {"kind": "quote", "source": "ai_draft", "contact": contact_how, "contact_id": contact_id,
                                 "reference": xq["Reference"], "by": "AI Agent", "created_at": date.today().isoformat(),
                                 "priced_lines": priced, "lines": len(lines)})
    conn, cur = _db()
    try:
        cur.execute("UPDATE quote_requests SET xero_quote=%s WHERE id=%s AND tenant_id=%s AND xero_quote IS NULL",
                    (psycopg2.extras.Json(o), request_id, tenant_id))
        if cur.rowcount:
            unpriced = o["lines"] - o["priced_lines"]
            qr._event(cur, request_id, f"Draft quote {o.get('quote_number') or ''} made in Xero by the AI Agent"
                      + (f" ({unpriced} line{'s' if unpriced != 1 else ''} not in your Xero items: add the price)" if unpriced else "")
                      + ". Finish it and send it from Xero, or with Send on WhatsApp here.", "AI Agent")
        conn.commit()
    finally:
        cur.close(); conn.close()
    return True, f"Draft quote {o.get('quote_number') or ''} made in Xero."


def draft_quote_later(tenant_id: int, request_id: int):
    """Switched off 7 Dec 2026. PhiXtra no longer makes a Xero draft by itself
    when the AI Agent saves a request: the team often already has a quote for it
    in Xero, and a second draft for the same buyer caused clashes. The request
    page now offers "Link a Xero quote" (by its number) or "Make a draft quote in
    Xero" (a button, which first shows quotes already in Xero for this buyer).
    Kept because quote_requests.create (root-owned) still calls it."""
    return None


def _pdf(link: dict, path: str) -> bytes:
    """A Xero document as its PDF (the business's own Xero branding)."""
    access = _access(link)
    if not access:
        raise XeroError("config", "PhiXtra couldn't read its Xero sign-in. Please tell PhiXtra support.")
    try:
        r = requests.get(API + path, headers={"Authorization": f"Bearer {access}", "xero-tenant-id": link["xero_tenant_id"],
                                              "Accept": "application/pdf"}, timeout=TIMEOUT)
    except requests.RequestException:
        raise XeroError("temporary", "Xero didn't answer. Please try again in a minute.")
    if r.status_code == 401:
        raise XeroError("reconnect", "PhiXtra no longer has access to your Xero. Please connect Xero again.")
    if r.status_code == 429:
        raise XeroError("temporary", "Xero is busy (too many requests). Please try again in a minute.")
    if r.status_code != 200 or not r.content.startswith(b"%PDF"):
        raise XeroError("temporary", f"Xero didn't give the PDF ({r.status_code}). Please try again.")
    return r.content


def _set_quote_status(link: dict, xq: dict, status: str) -> dict:
    """Xero needs the contact and date with a status change."""
    body = {"QuoteID": xq["QuoteID"], "Contact": {"ContactID": (xq.get("Contact") or {}).get("ContactID")},
            "Date": _parse_date(xq.get("DateString") or xq.get("Date")) or date.today().isoformat(), "Status": status}
    d = _call(link, "POST", f"/Quotes/{xq['QuoteID']}", body={"Quotes": [body]}, quotes=True)
    return (d.get("Quotes") or [{}])[0]


def whatsapp_cover(tenant_id: int, request_id: int) -> str:
    req = qr.get(tenant_id, request_id) or {}
    own = own_quote(tenant_id, request_id) or {}
    first = (req.get("buyer_name") or "").split(" ")[0]
    return (f"Hello{(' ' + first) if first else ''}, please find our quotation {own.get('quote_number') or ''} attached. "
            "If you have any questions, just reply here.").replace("  ", " ")


def send_quote_whatsapp(tenant_id: int, request_id: int, phone: str, message: str, actor: dict) -> tuple:
    """M5 (27 Nov 2026), quotes made in Xero: send the request's Xero quote to
    the buyer on WhatsApp as Xero's own PDF, show it in the Inbox, mark it Sent
    in Xero and the request Quote sent. Order: WhatsApp first, Xero after, so
    Xero never says Sent for a quote the buyer didn't get. (ok, message)."""
    import quote_quotes as qq
    own = own_quote(tenant_id, request_id)
    if not own or not own.get("quote_id") or own.get("unlinked"):
        return False, "There's no Xero quote on this request yet."
    req = qr.get(tenant_id, request_id)
    if not req or req.get("status") not in ("to_quote", "quote_sent"):
        return False, "Only an open request's quote can be sent."
    message = (message or "").strip()[:1000]
    if not message:
        return False, "Write a short message to go with the quote."
    ok, num = qq.wa_ready(tenant_id, phone)
    if not ok:
        return False, num
    link = link_for(tenant_id)
    if not link or link["status"] != "active":
        return False, "Xero isn't connected."
    try:
        xq = (_call(link, "GET", f"/Quotes/{own['quote_id']}", quotes=True).get("Quotes") or [{}])[0]
        if xq.get("Status") not in ("DRAFT", "SENT"):
            return False, f"Quote {own.get('quote_number')} is {QUOTE_WORDS.get(xq.get('Status'), xq.get('Status') or '').lower()}, so it isn't sent again."
        if not xq.get("LineItems") or not float(xq.get("Total") or 0):
            return False, f"Quote {own.get('quote_number')} has no prices yet. Finish it in Xero first."
        pdf = _pdf(link, f"/Quotes/{own['quote_id']}")
    except XeroError as e:
        return False, str(e) + " Nothing was sent."
    fname = f"Quotation {xq.get('QuoteNumber') or own.get('quote_number') or ''}.pdf".replace("  ", " ")
    digits = re.sub(r"\D", "", phone or "")
    sent, why = qq._send_wa_document(tenant_id, num, digits, pdf, fname, message, actor)
    if not sent:
        return False, why
    note = ""
    if xq.get("Status") == "DRAFT":
        try:
            xq = _set_quote_status(link, xq, "SENT") or xq
        except XeroError as e:
            note = f" The buyer has it, but Xero didn't mark it Sent ({e}): mark it Sent in Xero."
    new = _quote_view(xq, link, own)
    if req["status"] == "to_quote":
        ok2, msg = qr.mark_sent(tenant_id, request_id, {
            "value": float(xq.get("Total") or 0), "currency": xq.get("CurrencyCode") or req.get("currency") or "",
            "valid_until": (datetime.strptime(_parse_date(xq.get("ExpiryDateString") or xq.get("ExpiryDate")), "%Y-%m-%d").date()
                            if _parse_date(xq.get("ExpiryDateString") or xq.get("ExpiryDate")) else None),
            "number": xq.get("QuoteNumber") or None, "via": "whatsapp", "pdf": pdf, "pdf_name": fname,
            "xero_quote": new}, actor)
        if not ok2:
            note += " " + msg
    else:
        conn, cur = _db()
        try:
            _save_own(cur, request_id, new)
            qr._event(cur, request_id, f"Xero quote {xq.get('QuoteNumber')} sent again on WhatsApp", actor.get("label") or "")
            conn.commit()
        finally:
            cur.close(); conn.close()
    return True, f"Quote {xq.get('QuoteNumber')} sent to the buyer on WhatsApp and marked Sent in Xero.{note}"


def accept_in_xero(tenant_id: int, request_id: int, actor: dict) -> tuple:
    """M5 (27 Nov 2026): the salesperson confirmed the buyer's yes (or pressed
    Won), so the request's Xero quote becomes Accepted in Xero. Never called by
    the AI on its own. Safe to repeat. (ok, message); ok with "" = nothing to do."""
    own = own_quote(tenant_id, request_id)
    if not own or not own.get("quote_id") or own.get("unlinked") or own.get("problem"):
        return True, ""
    if own.get("quote_status") in ("ACCEPTED", "INVOICED"):
        return True, ""
    link = link_for(tenant_id)
    if not link or link["status"] != "active":
        return False, "Xero isn't connected, so the quote wasn't marked Accepted there. Mark it Accepted in Xero."
    try:
        xq = (_call(link, "GET", f"/Quotes/{own['quote_id']}", quotes=True).get("Quotes") or [{}])[0]
        st = xq.get("Status")
        if st == "DRAFT":
            xq = _set_quote_status(link, xq, "SENT") or xq
            st = xq.get("Status")
        if st == "SENT":
            xq = _set_quote_status(link, xq, "ACCEPTED") or xq
        elif st not in ("ACCEPTED", "INVOICED"):
            return False, f"Quote {own.get('quote_number')} is {QUOTE_WORDS.get(st, st or '').lower()}, so it can't be accepted."
    except XeroError as e:
        return False, f"Xero didn't mark quote {own.get('quote_number')} Accepted ({e}). Mark it Accepted in Xero."
    new = _quote_view(xq, link, own)
    new.pop("buyer_yes", None)
    new.pop("ignore_closed", None)
    conn, cur = _db()
    try:
        _save_own(cur, request_id, new)
        qr._event(cur, request_id, f"Xero quote {new.get('quote_number')} marked Accepted", (actor or {}).get("label") or "")
        conn.commit()
    finally:
        cur.close(); conn.close()
    return True, f"Quote {new.get('quote_number')} is Accepted in Xero too."


# ── Lost, Undo and Reopen reach the Xero quote too (28 Dec 2026, as for HubSpot) ──
# ignore_closed on xero_quote, "won" / "lost": undone in PhiXtra while Xero may still say so. refresh_own_quote doesn't
# act on it until the quote has left that answer.

CLOSED = {"ACCEPTED": "won", "INVOICED": "won", "DECLINED": "lost"}


def _followed(tenant_id: int, request_id: int):
    own = own_quote(tenant_id, request_id)
    return own if own and own.get("quote_id") and not own.get("unlinked") and not own.get("problem") else None


def _status_to(tenant_id: int, request_id: int, own: dict, link: dict, to: str, what: str, actor: dict) -> dict:
    """The Xero quote to Sent or Declined, kept on the request with a line in its history. {} when Xero has it already."""
    xq = (_call(link, "GET", f"/Quotes/{own['quote_id']}", quotes=True).get("Quotes") or [{}])[0]
    if not xq.get("QuoteID"):
        raise XeroError("bad", "Xero didn't find the quote.")
    st = xq.get("Status")
    undone = own.get("ignore_closed") == "won"       # Undo couldn't reach Xero: Accepted there no longer counts
    if st in ("INVOICED", "DELETED") or (to == "DECLINED" and st == "ACCEPTED" and not undone):
        return {"stuck": QUOTE_WORDS.get(st, st)}
    done = st != to
    if to == "DECLINED" and st in ("DRAFT", "ACCEPTED"):
        xq = _set_quote_status(link, xq, "SENT") or xq
    if done:
        xq = _set_quote_status(link, xq, to) or xq
    new = _quote_view(xq, link, own)
    for k in ("ignore_closed", "buyer_yes"):
        new.pop(k, None)
    conn, cur = _db()
    try:
        _save_own(cur, request_id, new)
        if done:
            qr._event(cur, request_id, f"Xero quote {new.get('quote_number')} {what}", (actor or {}).get("label") or "")
        conn.commit()
    finally:
        cur.close(); conn.close()
    return {"done": done}


def on_lost(tenant_id: int, request_id: int, actor: dict) -> str:
    """A sent quotation is Lost in PhiXtra: its Xero quote is Declined. Returns a short note."""
    own = _followed(tenant_id, request_id)
    if not own or own.get("quote_status") == "DECLINED":
        return ""
    n, link = own.get("quote_number") or "", link_for(tenant_id)
    if not link or link["status"] != "active":
        return "" if not link or link["status"] == "disconnected" else f" Xero isn't connected: mark quote {n} Declined there."
    try:
        got = _status_to(tenant_id, request_id, own, link, "DECLINED", "marked Declined", actor)
    except XeroError as e:
        return f" Xero wasn't updated ({str(e).rstrip('.')}): mark quote {n} Declined there."
    if got.get("stuck"):
        return f" The quote in Xero stays as it is ({got['stuck']})."
    return f" Quote {n} is Declined in Xero too."


def hold_closed(cur, request_id: int, word: str):
    """Undo / Reopen, in the same save as the request going back to Quote sent: what Xero still says doesn't count."""
    cur.execute("""UPDATE quote_requests SET xero_quote = xero_quote || jsonb_build_object('ignore_closed', %s::text)
                    WHERE id=%s AND xero_quote->>'quote_id' IS NOT NULL""", (word, request_id))


def on_back(tenant_id: int, request_id: int, actor: dict) -> str:
    """After Undo / Reopen: the Xero quote is put back to Sent. Returns a short note."""
    own = _followed(tenant_id, request_id)
    if not own or own.get("quote_status") in ("DRAFT", "DELETED"):
        return ""
    n, link = own.get("quote_number") or "", link_for(tenant_id)
    if not link or link["status"] != "active":
        return "" if not link or link["status"] == "disconnected" else f" Xero isn't connected: put quote {n} back to Sent there."
    try:
        got = _status_to(tenant_id, request_id, own, link, "SENT", "put back to Sent", actor)
    except XeroError as e:
        return f" Xero wasn't updated ({str(e).rstrip('.')}): put quote {n} back to Sent there."
    if got.get("stuck"):
        return f" The quote in Xero stays as it is ({got['stuck']})."
    return f" Quote {n} is Sent again in Xero too." if got["done"] else ""


def buyer_said_yes(tenant_id: int, request_id: int, detail: str, via: str, po: str = None) -> bool:
    """The AI read a yes from the buyer on a quote PhiXtra follows in Xero.
    Nothing is accepted: the request waits for the salesperson to confirm."""
    own = own_quote(tenant_id, request_id)
    if not own or not own.get("quote_id") or own.get("unlinked") or own.get("problem"):
        return False
    own["buyer_yes"] = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        "detail": (detail or "")[:300], "via": via or "", "po": (po or "")[:60]}
    conn, cur = _db()
    try:
        _save_own(cur, request_id, own)
        conn.commit()
    finally:
        cur.close(); conn.close()
    return True


def dismiss_yes(tenant_id: int, request_id: int) -> None:
    own = own_quote(tenant_id, request_id)
    if own and own.pop("buyer_yes", None) is not None:
        conn, cur = _db()
        try:
            _save_own(cur, request_id, own)
            conn.commit()
        finally:
            cur.close(); conn.close()


def _norm_name(v: str) -> str:
    words = re.sub(r"[^a-z0-9 ]+", " ", (v or "").lower()).split()
    return " ".join(w for w in words if w not in _NAME_NOISE)


def _buyer_matches(link: dict, contact: dict, req: dict) -> bool:
    """The Xero quote's contact is this request's buyer: same email (the
    contact's or one of its people), or the same name (company or person)."""
    email = (req.get("buyer_email") or "").strip().lower()
    if email:
        emails = {(contact.get("EmailAddress") or "").lower()}
        if email not in emails and contact.get("ContactID"):
            try:
                c = (_call(link, "GET", f"/Contacts/{contact['ContactID']}").get("Contacts") or [{}])[0]
                emails.add((c.get("EmailAddress") or "").lower())
                emails |= {(p.get("EmailAddress") or "").lower() for p in c.get("ContactPersons") or []}
            except XeroError:
                pass
        if email in emails:
            return True
    cn = _norm_name(contact.get("Name"))
    for n in (_norm_name(req.get("buyer_company")), _norm_name(req.get("buyer_name"))):
        if n and cn and (n == cn or (min(len(n), len(cn)) >= 4 and (n in cn or cn in n))):
            return True
    return False


def _find_quote(link: dict, number: str):
    d = _call(link, "GET", "/Quotes", params={"QuoteNumber": number}, quotes=True)
    want = number.strip().lower()
    return next((x for x in d.get("Quotes") or [] if (x.get("QuoteNumber") or "").strip().lower() == want), None)


def _buyer_words(req: dict) -> str:
    return req.get("buyer_company") or req.get("buyer_name") or req.get("buyer_email") or "this buyer"


def link_own_quote(tenant_id: int, request_id, number: str, value, actor: dict, req: dict = None) -> tuple:
    """At Quote sent. (ok, xero_quote | None, message). ok False: don't save,
    show the message. ok True with a message: saved, but say why it isn't
    followed yet (the Xero connection needs attention; the job tries again).
    New request form (28 Nov 2026): request_id None and req = the typed buyer,
    to check the number before the request is saved."""
    number = (number or "").strip()
    req = req or qr.get(tenant_id, request_id)
    link = link_for(tenant_id)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    base = {"kind": "quote", "source": "own", "quote_number": number, "created_at": now,
            "by": (actor or {}).get("label") or "", "recorded_total": float(value) if value is not None else None}
    if not req or not link:
        return False, None, "Xero isn't connected."
    try:
        xq = _find_quote(link, number)
    except XeroError as e:
        if e.code == "temporary":
            return False, None, f"Couldn't check quote {number} in Xero just now. Nothing was saved. Please try again."
        return True, dict(base, unlinked=True), (f"Saved, but PhiXtra can't read your Xero yet ({e}) "
                                                 f"Quote {number} will be followed once Xero is connected again.")
    org = link.get("org_name") or "your Xero"
    if not xq:
        return False, None, (f"There's no quote {number} in {org}. Type the number exactly as Xero shows it "
                             "(for example QU-0042). Nothing was saved.")
    if xq.get("Status") == "DELETED":
        return False, None, f"Quote {number} was deleted in Xero. Nothing was saved."
    contact = xq.get("Contact") or {}
    if not _buyer_matches(link, contact, req):
        return False, None, (f"Quote {number} in Xero is for {contact.get('Name') or 'another contact'}, "
                             f"not {_buyer_words(req)}. Check the number, or correct the buyer on this request "
                             "(Edit). Nothing was saved.")
    conn, cur = _db()
    try:
        cur.execute("""SELECT ref_no FROM quote_requests WHERE tenant_id=%s AND id<>%s AND status IN ('to_quote','quote_sent','won')
                         AND xero_quote->>'quote_id' = %s LIMIT 1""", (tenant_id, int(request_id or 0), xq.get("QuoteID")))
        dup = cur.fetchone()
    finally:
        cur.close(); conn.close()
    if dup:
        return False, None, f"Quote {number} is already recorded on request R-{dup['ref_no']}. Nothing was saved."
    o = _quote_view(xq, link, dict(base, contact_id=contact.get("ContactID"), reference=xq.get("Reference") or ""))
    qd = _parse_date(xq.get("DateString") or xq.get("Date"))
    if qd:
        o["created_at"] = qd               # the invoice made from it is dated on or after this
    if value is not None and o.get("quote_total") is not None and abs(_num(o["quote_total"]) - float(value)) > 0.05:
        o["total_differs"] = True
    return True, o, ""



# ── Quotes made in Xero, before Quote sent (7 Dec 2026) ─────────────────────
# One clean flow instead of an automatic draft: on a request still to quote the
# team either links the quote they already made in Xero (by its number) or
# presses "Make a draft quote in Xero". That button first lists the open quotes
# Xero already has for this buyer, so a second quote for the same thing is only
# made when the salesperson says so.

OPEN_QUOTE_STATUSES = ("DRAFT", "SENT", "ACCEPTED")


def _recorded_quote_ids(tenant_id: int, except_request: int) -> dict:
    """QuoteID → R-number for Xero quotes already on another live request."""
    conn, cur = _db()
    try:
        cur.execute("""SELECT ref_no, xero_quote->>'quote_id' AS qid FROM quote_requests
                        WHERE tenant_id=%s AND id<>%s AND status IN ('to_quote','quote_sent','won')
                          AND xero_quote->>'quote_id' IS NOT NULL""", (tenant_id, int(except_request or 0)))
        return {r["qid"]: r["ref_no"] for r in cur.fetchall()}
    finally:
        cur.close(); conn.close()


def open_quotes_for_buyer(tenant_id: int, request_id: int) -> tuple:
    """(ok, [ {number, status, total, currency, date, reference, url} ], message).
    Xero's open quotes (draft, sent, accepted) for this request's buyer that no
    other request has claimed. Finds the contact only; never creates one."""
    req = qr.get(tenant_id, request_id)
    link = link_for(tenant_id)
    if not req or not link or link["status"] != "active":
        return False, [], "Xero isn't connected."
    try:
        contact_id = find_contact(link, req)
        if not contact_id:
            return True, [], ""
        d = _call(link, "GET", "/Quotes", params={"ContactID": contact_id, "order": "Date DESC"}, quotes=True)
    except XeroError as e:
        return False, [], str(e)
    taken = _recorded_quote_ids(tenant_id, request_id)
    out = []
    for xq in d.get("Quotes") or []:
        if xq.get("Status") not in OPEN_QUOTE_STATUSES or xq.get("QuoteID") in taken:
            continue
        out.append({"number": xq.get("QuoteNumber") or "", "status": (xq.get("Status") or "").title(),
                    "total": xq.get("Total"), "currency": xq.get("CurrencyCode") or "",
                    "date": _parse_date(xq.get("DateString") or xq.get("Date")) or "",
                    "reference": xq.get("Reference") or "",
                    "url": f"https://go.xero.com/app/quotes/view/{xq.get('QuoteID')}"})
    return True, out[:10], ""


def link_quote_to_request(tenant_id: int, request_id: int, number: str, actor: dict) -> tuple:
    """Link the quote already made in Xero to a request still to quote. Same
    checks as at Quote sent (found, not deleted, this buyer, not on another
    request). The 2-minute job then follows it: sent in Xero → Quote sent here,
    accepted → Won, declined → Lost. (ok, message)."""
    if not follows_own_quotes(tenant_id):
        return False, "This business doesn't make its quotes in Xero."
    number = (number or "").strip()
    if not number:
        return False, "Type the Xero quote number (for example QU-0042)."
    req = qr.get(tenant_id, request_id)
    if not req:
        return False, "Request not found."
    if req.get("status") != "to_quote":
        return False, "This request isn't waiting for a quote any more. Use Quote sent to record a new one."
    had = own_quote(tenant_id, request_id)
    if had and (had.get("quote_number") or "").strip().lower() == number.lower():
        return True, f"Quote {number} is already linked to this request."
    ok, o, msg = link_own_quote(tenant_id, request_id, number, None, actor, req)
    if not ok:
        return False, msg
    o = dict(o, linked_before_sent=True)
    conn, cur = _db()
    try:
        _save_own(cur, request_id, o)
        qr._event(cur, request_id, (f"Linked to Xero quote {o.get('quote_number') or number}" + (f" (instead of {had.get('quote_number')})" if had else "")
                                    + ": PhiXtra follows it in Xero."), (actor or {}).get("label") or "")
        conn.commit()
    finally:
        cur.close(); conn.close()
    if o.get("unlinked"):
        return True, msg
    # Already sent (or answered) in Xero: move the request on now, not in 5 minutes.
    try:
        refresh_own_quote(tenant_id, request_id)
    except XeroError as e:
        print(f"⚠️ xero link R{request_id}:", e)
    return True, f"Linked to Xero quote {o.get('quote_number') or number}. PhiXtra follows it from here."


def unlink_quote(tenant_id: int, request_id: int, actor: dict) -> tuple:
    """Undo a link while the request is still to quote (wrong number picked).
    Nothing is changed or deleted in Xero."""
    req = qr.get(tenant_id, request_id)
    if not req:
        return False, "Request not found."
    if req.get("status") != "to_quote":
        return False, "Only a request still to quote can be unlinked."
    had = own_quote(tenant_id, request_id)
    if not had:
        return True, "No Xero quote was linked."
    conn, cur = _db()
    try:
        cur.execute("UPDATE quote_requests SET xero_quote=NULL WHERE id=%s AND tenant_id=%s AND status='to_quote'",
                    (request_id, tenant_id))
        qr._event(cur, request_id, f"Unlinked from Xero quote {had.get('quote_number') or ''} (it stays in Xero as it is)",
                  (actor or {}).get("label") or "")
        conn.commit()
    finally:
        cur.close(); conn.close()
    return True, f"Unlinked. Quote {had.get('quote_number') or ''} is unchanged in Xero."

def _save_own(cur, request_id: int, o: dict):
    cur.execute("UPDATE quote_requests SET xero_quote=%s WHERE id=%s", (psycopg2.extras.Json(o), request_id))


def refresh_own_quote(tenant_id: int, request_id: int, xq: dict = None, inv: dict = None, read_at: datetime = None):
    """Re-read one followed Xero quote (or its invoice) and act on it.
    xq / inv: the quote or invoice the job already read for the whole business
    in one call (27 Nov 2026), so nothing more is asked of Xero for it. read_at: when it was asked."""
    read_at, given = (read_at or datetime.now(timezone.utc)).replace(microsecond=0), bool(xq)
    link = link_for(tenant_id)
    if not link or link["status"] != "active":
        return None
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, ref_no, status, lead_id, buyer_company, buyer_name, buyer_email, xero_quote, currency
                         FROM quote_requests WHERE id=%s AND tenant_id=%s""", (request_id, tenant_id))
        r = cur.fetchone()
    finally:
        cur.close(); conn.close()
    old = dict((r or {}).get("xero_quote") or {})
    if not old or old.get("problem"):
        return None
    new = dict(old)
    if old.get("unlinked") or not old.get("quote_id"):
        xq = _find_quote(link, old.get("quote_number") or "")
        if not xq:
            new["problem"] = "not_found"
        elif not _buyer_matches(link, xq.get("Contact") or {}, r):
            new["problem"] = "other_buyer"
        else:
            new.pop("unlinked", None)
            new = _quote_view(xq, link, dict(new, contact_id=(xq.get("Contact") or {}).get("ContactID"),
                                             reference=xq.get("Reference") or ""))
        new["checked_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    elif old.get("invoice_id"):
        if not inv:
            d = _call(link, "GET", f"/Invoices/{old['invoice_id']}")
            inv = (d.get("Invoices") or [{}])[0]
        new = _inv_view(inv, link, old)
    else:
        if not xq:
            d = _call(link, "GET", f"/Quotes/{old['quote_id']}", quotes=True)
            xq = (d.get("Quotes") or [{}])[0]
        new = _quote_view(xq, link, old)
        if new.get("quote_status") == "INVOICED":
            inv = _find_invoice(link, new)
            if inv:
                new = _inv_view(inv, link, new)
    before, after = state_of(old), state_of(new)
    if after["key"] == "PAID" and before["key"] != "PAID" and not new.get("paid_at"):
        new["paid_at"] = new["checked_at"]
    # Undone or reopened here while Xero still says so: not marked again until Xero has let that answer go.
    held = CLOSED.get(new.get("quote_status")) if new.get("ignore_closed") else None
    conn, cur = _db()
    try:
        cur.execute("SELECT status, xero_quote FROM quote_requests WHERE id=%s FOR UPDATE", (request_id,))
        now = cur.fetchone()
        nq = (now or {}).get("xero_quote") or {}
        if not now or nq.get("quote_id") != old.get("quote_id") or (
                _checked(nq) and _checked(nq) >= read_at and (given or _checked(nq) != _checked(old))):
            conn.rollback()                     # PhiXtra changed it while Xero was being read: looked at again next time
            return None
        r = dict(r, status=now["status"])
        if nq.get("ignore_closed"):
            new["ignore_closed"] = nq["ignore_closed"]
            held = CLOSED.get(new.get("quote_status"))
        if new.get("ignore_closed") and held != new["ignore_closed"]:
            new.pop("ignore_closed")
            held = None
        _save_own(cur, request_id, new)
        if before["key"] != after["key"] or before.get("label") != after.get("label"):
            qr._event(cur, request_id, f"{after['label']}: {after['word']}", "Xero")
        conn.commit()
    finally:
        cur.close(); conn.close()
    # The deal follows the quote's answer in Xero, once.
    qs = new.get("quote_status")
    num = new.get("quote_number") or ""
    if (r["status"] == "to_quote" and qs in ("SENT", "ACCEPTED", "INVOICED", "DECLINED")
            and not new.get("problem") and not new.get("unlinked")):
        # M5: the draft made for this request was sent from Xero → Quote sent here.
        ok, _m = qr.mark_sent(tenant_id, request_id, {
            "value": new.get("quote_total") or 0, "currency": new.get("currency") or r.get("currency") or "",
            "valid_until": None, "number": num or None, "via": "software", "xero_quote": new}, XERO_ACTOR)
        if ok:
            r = dict(r, status="quote_sent")
    if r["status"] == "quote_sent" and not held and not new.get("problem") and not new.get("unlinked"):
        if qs in ("ACCEPTED", "INVOICED"):
            qr.mark_won(tenant_id, request_id, None, XERO_ACTOR, f"Accepted in Xero ({num})",
                        heard={"words": f"Quote {num} was marked Accepted in Xero"})
        elif qs == "DECLINED":
            qr.close(tenant_id, request_id, f"Declined in Xero ({num})", XERO_ACTOR)
    return new


def _own_rows() -> list:
    """Followed Xero quotes still waiting for an answer (Quote sent, 180 days),
    or won with an invoice not yet paid (120 days)."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT r.id, r.tenant_id, r.status, r.xero_quote FROM quote_requests r
                         JOIN xero_links x ON x.tenant_id=r.tenant_id AND x.status='active'
                        WHERE r.xero_quote IS NOT NULL AND r.xero_quote->>'problem' IS NULL
                          AND COALESCE(r.xero_quote->>'quote_status','') <> 'DELETED'
                          AND ((r.status='to_quote' AND r.created_at > NOW() - INTERVAL '180 days')
                            OR (r.status='quote_sent' AND r.quote_sent_at > NOW() - INTERVAL '180 days'))
                          -- 22 Dec 2026 (user): PhiXtra stops at accepted; no invoice or payment following
                        ORDER BY r.tenant_id, r.id""")
        return cur.fetchall()
    finally:
        cur.close(); conn.close()


def _checked(o: dict):
    try:
        return datetime.fromisoformat(o.get("checked_at")) if o.get("checked_at") else None
    except (TypeError, ValueError):
        return None


def _own_tenant_pass(tid: int, rows: list):
    """One business, one pass (27 Nov 2026). Xero allows about 5,000 calls a day
    per organisation, so instead of one call per followed quote every 5 minutes:
      · ONE read of the quotes created or changed since the last pass
        (If-Modified-Since): Accepted / Declined / Invoiced are seen within 5 minutes;
      · ONE read (per 50) of the followed invoices by ID: sent, part paid, paid,
        overdue are seen within 5 minutes.
    About 290 calls a day per business, however many deals it has open.
    Rare cases keep their own call, at most every 30 minutes: a quote number not
    yet found in Xero (unlinked), and a quote Invoiced whose invoice isn't found."""
    link = link_for(tid)
    if not link or link["status"] != "active" or not link.get("xero_tenant_id"):
        return
    now = datetime.now(timezone.utc)
    stale = lambda o: (_checked(o) or now - timedelta(days=1)) < now - timedelta(minutes=30)
    one_by_one, quote_rows, inv_rows = [], {}, {}
    for r in rows:
        o = r["xero_quote"] or {}
        if o.get("unlinked") or not o.get("quote_id"):
            if stale(o):
                one_by_one.append(r["id"])
        elif o.get("invoice_id"):
            inv_rows[o["invoice_id"]] = r["id"]
        elif o.get("quote_status") == "INVOICED":
            if stale(o):
                one_by_one.append(r["id"])      # its invoice wasn't found last time: look again
        else:
            quote_rows[o["quote_id"]] = r
    calls = 0

    if quote_rows:
        oldest = min((_checked(r["xero_quote"] or {}) or now - timedelta(days=1)) for r in quote_rows.values())
        since = max(oldest, now - timedelta(days=30)) - timedelta(minutes=5)   # margin for clocks
        started, seen, complete = now, {}, False
        for page in range(1, 6):
            d = _call(link, "GET", "/Quotes", params={"page": page}, quotes=True, since=since)
            calls += 1
            got = d.get("Quotes") or []
            for xq in got:
                if xq.get("QuoteID") in quote_rows:
                    seen[xq["QuoteID"]] = xq
            if len(got) < 100:
                complete = True
                break
        for qid, xq in seen.items():
            try:
                refresh_own_quote(tid, quote_rows[qid]["id"], xq=xq, read_at=started)
            except XeroError as e:
                print(f"⚠️ xero own quote {quote_rows[qid]['id']}:", e)
                if e.code in ("reconnect", "config", "permission"):
                    return
            except Exception as e:
                print(f"⚠️ xero own quote {quote_rows[qid]['id']}:", e)
        rest = [r["id"] for q, r in quote_rows.items() if q not in seen]
        if complete and rest:
            # Unchanged in Xero since the last pass: remember this pass, so the
            # next one asks only for what changes after it.
            conn, cur = _db()
            try:
                cur.execute("""UPDATE quote_requests SET xero_quote = jsonb_set(xero_quote, '{checked_at}', to_jsonb(%s::text))
                                WHERE tenant_id=%s AND id = ANY(%s) AND xero_quote IS NOT NULL""",
                            (started.isoformat(timespec="seconds"), tid, rest))
                conn.commit()
            finally:
                cur.close(); conn.close()
        elif rest:
            # More than 500 quotes changed at once (or Xero ignored the date): read ours one by one.
            one_by_one += [rid for rid in rest if stale(next(r for r in quote_rows.values() if r["id"] == rid)["xero_quote"] or {})]

    ids = list(inv_rows)
    for i in range(0, len(ids), 50):
        chunk = ids[i:i + 50]
        d = _call(link, "GET", "/Invoices", params={"IDs": ",".join(chunk)})
        calls += 1
        for inv in d.get("Invoices") or []:
            rid = inv_rows.get(inv.get("InvoiceID"))
            if not rid:
                continue
            try:
                refresh_own_quote(tid, rid, inv=inv)
            except Exception as e:
                print(f"⚠️ xero own invoice {rid}:", e)

    for rid in one_by_one[:max(0, OWN_PER_TENANT - calls)]:
        try:
            refresh_own_quote(tid, rid)
        except XeroError as e:
            print(f"⚠️ xero own quote {rid}:", e)
            if e.code in ("reconnect", "config", "permission"):
                return
        except Exception as e:
            print(f"⚠️ xero own quote {rid}:", e)


def _quotes_due(tid: int) -> bool:
    """One look at the waiting quotes every 5 minutes for each business, whichever worker does it."""
    conn, cur = _db()
    try:
        cur.execute("""UPDATE xero_links SET settings = COALESCE(settings, '{}'::jsonb) || jsonb_build_object('quotes_looked_at', NOW())
                        WHERE tenant_id=%s AND (settings->>'quotes_looked_at' IS NULL
                                                OR (settings->>'quotes_looked_at')::timestamptz < NOW() - %s)""", (int(tid), QUOTES_EVERY))
        conn.commit()
        return cur.rowcount == 1
    finally:
        cur.close(); conn.close()


def _own_loop_once():
    per = {}
    for r in _own_rows():
        per.setdefault(r["tenant_id"], []).append(r)
    for tid, rows in per.items():
        try:
            if not qr.allowed(tid) or not _quotes_due(tid):
                continue
        except Exception:
            continue
        try:
            _own_tenant_pass(tid, rows)
        except XeroError as e:
            print(f"⚠️ xero own quotes business {tid}:", e)       # this business's Xero needs attention
        except Exception as e:
            print(f"⚠️ xero own quotes business {tid}:", e)


# ── Xero items as the business's products (M5, 27 Nov 2026) ─────────────────
# Integration › Xero: "Are your products and prices in Xero?" Yes (only for a
# business without a WooCommerce / Shopify shop) → every sold Xero item becomes
# a product in My Products & Services (products.source_ref = 'xero:<ItemID>'),
# with its sales price, and own_products_ai.py puts them on the AI Agent. They
# are read and kept by xero_items.py (28 Dec 2026) and can't be edited
# in PhiXtra. While Xero is the source, products added by hand stay listed but
# the AI Agent doesn't use them, and the website's product pages aren't read.

def products_in_xero(tenant_id: int) -> bool:
    link = link_for(tenant_id)
    return bool(link and link["status"] == "active" and link.get("xero_tenant_id")
                and (link.get("settings") or {}).get("products_from") == "xero")


# Sync products now + progress bar (20 Dec 2026, HubSpot page = the template for every
# integration). settings.sync = {stage: starting|reading|saving|learning|done|error, read, total,
# saved, started_at, finished_at, result, error}. Only a sync started from the page writes it.
SYNC_RUNNING = ("starting", "reading", "saving", "learning")


def _sync_set(tenant_id: int, **kw):
    conn, cur = _db()
    try:
        cur.execute("""UPDATE xero_links SET settings = jsonb_set(COALESCE(settings, '{}'::jsonb), '{sync}',
                              COALESCE(settings->'sync', '{}'::jsonb) || %s) WHERE tenant_id=%s""",
                    (psycopg2.extras.Json(kw), int(tenant_id)))
        conn.commit()
    finally:
        cur.close(); conn.close()


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sync_status(tenant_id: int) -> dict:
    link = link_for(tenant_id)
    st = dict(((link or {}).get("settings") or {}).get("sync") or {})
    if st.get("stage") in SYNC_RUNNING:
        try:   # a sync whose worker died (restart) is not shown as running for ever
            started = datetime.fromisoformat(st.get("started_at"))
            if (datetime.now(timezone.utc) - started).total_seconds() > 1800:
                st.update(stage="error", error="The sync stopped before it finished. Please press Sync products now again.")
        except Exception:
            pass
    return st


def start_sync(tenant_id: int) -> bool:
    """Read every item now, with progress, in the background. False if one is already running."""
    import xero_items
    return xero_items.start(tenant_id)


def sync_items(tenant_id: int, progress: bool = False) -> dict:
    import xero_items
    return xero_items.sync(tenant_id, progress)


def remove_items(tenant_id: int) -> int:
    """No longer using Xero for products (answered No, or disconnected):
    the Xero copies go, and the business's own products are used again."""
    conn, cur = _db()
    try:
        cur.execute("DELETE FROM products WHERE tenant_id=%s AND source_ref LIKE 'xero:%%'", (int(tenant_id),))
        n = cur.rowcount
        conn.commit()
    finally:
        cur.close(); conn.close()
    try:
        import own_products_ai
        own_products_ai.sync(int(tenant_id))
    except Exception as e:
        print(f"⚠️ xero items removed → AI {tenant_id}:", e)
    return n


def stop_other_product_sources(tenant_id: int) -> int:
    """Xero becomes the one source: website product pages stop being read
    (same as Stop reading products; the website's other pages stay)."""
    conn, cur = _db()
    try:
        cur.execute("UPDATE website_sources SET read_products=FALSE WHERE tenant_id=%s AND read_products", (int(tenant_id),))
        cur.execute("DELETE FROM documents WHERE tenant_id=%s AND type IN ('product','product_off') AND id LIKE %s",
                    (int(tenant_id), f"site-{int(tenant_id)}-%"))
        n = cur.rowcount
        conn.commit()
        return n
    finally:
        cur.close(); conn.close()


def _items_loop_once():
    import xero_items
    xero_items.ensure()
    for tid in xero_items.due():
        try:
            xero_items.sync(tid)
        except Exception as e:
            print(f"⚠️ xero items {tid}:", e)


def _own_loop():
    time.sleep(45)
    while True:
        lock_conn = None
        try:
            lock_conn = get_db_connection()
            lock_conn.autocommit = True
            lc = lock_conn.cursor()
            lc.execute("SELECT pg_try_advisory_lock(80301040)")
            if lc.fetchone()[0]:
                try:
                    if configured():
                        _own_loop_once()
                        _items_loop_once()
                finally:
                    lc.execute("SELECT pg_advisory_unlock(80301040)")
        except Exception as e:
            print("⚠️ xero own quotes loop:", e)
        finally:
            if lock_conn:
                try:
                    lock_conn.close()
                except Exception:
                    pass
        time.sleep(OWN_LOOP_SECONDS)


def start():
    if not getattr(threading, "_phixtra_xero_own_quotes_started", False):
        threading._phixtra_xero_own_quotes_started = True  # type: ignore[attr-defined]
        threading.Thread(target=_own_loop, daemon=True).start()
