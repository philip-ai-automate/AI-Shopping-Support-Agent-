"""
hubspot_link.py — HubSpot integration (19 Dec 2026). Routes: hubspot_routes.py.

Decided by the owner (16 Dec 2026, mock-up KH2EqZgmvVc4D6AQsWyhS6):
  · HubSpot is an INTEGRATION (Settings › Integrations), not a channel.
  · Products + prices: "Use my HubSpot products" yes/no and which currency's
    price. The HubSpot products then ARE the products (one source at a time),
    read again kept up to date by hubspot_mirror (25 Dec 2026). Rows show "From HubSpot".
  · "Where do you make your quotes?"
      In PhiXtra → when a PhiXtra quotation is SENT, PhiXtra finds or adds the
        buyer in HubSpot (contact, company, deal) and puts the quote with its
        lines on that deal. A HubSpot lead is made only then, and only when the
        account has the Leads object (else contact + deal only).
      In HubSpot → the salesperson types the HubSpot quote number at Quote
        sent; PhiXtra follows its deal and marks the request Won when the
        deal is Closed won in HubSpot.
  · Enquiries and leads otherwise stay in the PhiXtra CRM.

The app is a HubSpot developer-platform project (/root/phixtra-hubspot-app on
the live server): private distribution, OAuth. Settings in .env:
HUBSPOT_CLIENT_ID, HUBSPOT_CLIENT_SECRET, optional HUBSPOT_REDIRECT_URI.
"""
import contextlib
import hashlib
import json
import secrets
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote as _urlq, urlencode

import psycopg2.errors
import psycopg2.extras
import requests

import data_crypto
from db import get_db_connection
import crm_mirror as M
import quote_requests as qr

AUTH_URL = "https://app.hubspot.com/oauth/authorize"
API = "https://api.hubapi.com"
TIMEOUT = 25
# Must match the app's scopes (app-hsmeta.json). Leads are optional: not every
# HubSpot account has the Leads object.
REQUIRED_SCOPES = ["oauth", "crm.objects.products.read",
                   "crm.objects.line_items.read", "crm.objects.line_items.write",
                   "crm.objects.quotes.read", "crm.objects.quotes.write",
                   "crm.objects.contacts.read", "crm.objects.contacts.write",
                   "crm.objects.companies.read", "crm.objects.companies.write",
                   "crm.objects.deals.read", "crm.objects.deals.write"]
OPTIONAL_SCOPES = ["crm.objects.leads.read", "crm.objects.leads.write", "tax_rates.read"]
# Conditionally required in the app: approved with the rest, nothing to tick (HubSpot
# leaves optional ones for the person to choose). For the salesperson on the deal (23 Dec 2026).
ASKED_SCOPES = ["crm.objects.owners.read"]
REDIRECT_URI = os.getenv("HUBSPOT_REDIRECT_URI", "https://portal.phixtra.com/integrations/hubspot/callback")
LOOP_SECONDS = 120
# HubSpot's own association type for lead → its primary contact (needed when a lead is made).
LEAD_TO_PRIMARY_CONTACT = 578


class HubSpotError(Exception):
    """code: reconnect · config · temporary · permission · bad (HubSpot refused the data)."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def client_id() -> str:
    return os.getenv("HUBSPOT_CLIENT_ID", "").strip()


def _secret() -> str:
    return os.getenv("HUBSPOT_CLIENT_SECRET", "").strip()


def configured() -> bool:
    return bool(client_id() and _secret())


def _db(tenant_id=None, system: bool = False):
    """The connections table only shows the business named here (crm_mirror, 25 Dec 2026)."""
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    if tenant_id is not None or system:
        M.name_business(cur, tenant_id, system)
        conn.commit()
    return conn, cur


_ready = False


def ensure_tables():
    global _ready
    if _ready:
        return
    conn, cur = _db()
    try:
        M.ensure_tables()                        # the sign-in lives in "connections" since 25 Dec 2026
        qr.ensure_tables()
        cur.execute("SET lock_timeout = '5s'")
        cur.execute("ALTER TABLE quote_requests ADD COLUMN IF NOT EXISTS hubspot_quote JSONB")
        conn.commit()
        _ready = True
    except Exception as e:
        conn.rollback()
        print("⚠️ hubspot tables:", e)
    finally:
        cur.close(); conn.close()


# ── sign-in ─────────────────────────────────────────────────────────────────

def asked_scopes(tenant_id: int) -> list:
    """The staff list is asked for on a business's first connection. HubSpot refuses the
    whole sign-in when an account that approved PhiXtra before is asked for something new,
    so a business that connected without it is not asked: its deals just have no owner."""
    link = link_for(tenant_id)
    if link and "crm.objects.owners.read" not in (link.get("scopes") or []):
        return []
    return ASKED_SCOPES


def auth_url(state: str, tenant_id: int = None) -> str:
    return AUTH_URL + "?" + urlencode({"client_id": client_id(), "redirect_uri": REDIRECT_URI,
                                       "scope": " ".join(REQUIRED_SCOPES + (asked_scopes(tenant_id) if tenant_id else [])),
                                       "optional_scope": " ".join(OPTIONAL_SCOPES), "state": state})


def _token(fields: dict) -> dict:
    data = dict(fields, client_id=client_id(), client_secret=_secret())
    try:
        r = requests.post(API + "/oauth/v1/token", data=data, timeout=TIMEOUT,
                          headers={"Content-Type": "application/x-www-form-urlencoded"})
    except requests.RequestException:
        raise HubSpotError("temporary", "HubSpot didn't answer. Please try again in a minute.")
    if r.status_code in (400, 401):
        raise HubSpotError("reconnect", "HubSpot sign-in has expired. Please connect HubSpot again.")
    if r.status_code >= 300:
        raise HubSpotError("temporary", f"HubSpot answered with an error ({r.status_code}). Please try again.")
    tok = r.json()
    tok["expires_at"] = datetime.now(timezone.utc) + timedelta(seconds=int(tok.get("expires_in") or 1800))
    return tok


def exchange_code(code: str) -> dict:
    return _token({"grant_type": "authorization_code", "redirect_uri": REDIRECT_URI, "code": code})


def token_info(access: str) -> dict:
    """hub_id, hub_domain, scopes and the user who signed in."""
    try:
        r = requests.get(API + "/oauth/v1/access-tokens/" + _urlq(access, safe=""), timeout=TIMEOUT)
    except requests.RequestException:
        raise HubSpotError("temporary", "HubSpot didn't answer. Please try again in a minute.")
    if r.status_code >= 300:
        raise HubSpotError("temporary", f"HubSpot answered with an error ({r.status_code}). Please try again.")
    return r.json()


def save_link(tenant_id: int, tok: dict, info: dict, by_label: str):
    ensure_tables()
    was = link_for(tenant_id)
    new_account = bool(was and was.get("account_id") and int(was["account_id"]) != int(info.get("hub_id") or 0))
    conn, cur = _db(tenant_id)
    try:
        cur.execute("""INSERT INTO connections (tenant_id, provider, account_id, account_name, scopes, access_enc,
                              refresh_enc, expires_at, status, last_error, connected_by, connected_at, updated_at)
                       VALUES (%s,'hubspot',%s,%s,%s,%s,%s,%s,'active',NULL,%s,NOW(),NOW())
                       ON CONFLICT (tenant_id) DO UPDATE SET provider='hubspot', account_id=EXCLUDED.account_id,
                              account_name=EXCLUDED.account_name,
                              scopes=EXCLUDED.scopes, access_enc=EXCLUDED.access_enc, refresh_enc=EXCLUDED.refresh_enc,
                              expires_at=EXCLUDED.expires_at, status='active', last_error=NULL,
                              connected_by=EXCLUDED.connected_by, connected_at=NOW(), updated_at=NOW(),
                              sync_state = '{}'::jsonb,
                              settings = CASE WHEN connections.account_id IS DISTINCT FROM EXCLUDED.account_id
                                              THEN '{}'::jsonb ELSE connections.settings END""",
                    (int(tenant_id), info.get("hub_id"), (info.get("hub_domain") or "")[:200],
                     psycopg2.extras.Json(info.get("scopes") or []),
                     data_crypto.enc(tok["access_token"]), data_crypto.enc(tok.get("refresh_token") or ""),
                     tok["expires_at"], (by_label or "")[:200]))
        if new_account:                          # a different HubSpot account: nothing of the old one stays
            M._wipe(cur, tenant_id)
        conn.commit()
    finally:
        cur.close(); conn.close()
    if new_account:
        leave(was)
        _drop_old_row(tenant_id)
        remove_items(tenant_id)
        if (was.get("settings") or {}).get("products_from") == "hubspot":
            _release_kept(tenant_id)             # until the new account's fields are confirmed


def learn_account(tenant_id: int) -> str:
    """The account's own currency, asked until HubSpot has answered. '' = not known yet."""
    link = active_link(tenant_id)
    if not link:
        return ""
    known = (link.get("settings") or {}).get("company_currency")
    if known:
        return known
    acct = account_details(link)
    extra = {k: v for k, v in {"company_currency": (acct.get("companyCurrency") or "").upper(),
                               "ui_domain": acct.get("uiDomain") or ""}.items() if v}
    if extra:
        save_settings(tenant_id, extra)
    return extra.get("company_currency", "")


def link_for(tenant_id: int):
    ensure_tables()
    conn, cur = _db(tenant_id)
    try:
        cur.execute("""SELECT *, account_id AS hub_id, account_name AS hub_domain FROM connections
                        WHERE tenant_id=%s AND provider='hubspot'""", (int(tenant_id),))
        return cur.fetchone()
    finally:
        cur.close(); conn.close()


def active_link(tenant_id: int):
    link = link_for(tenant_id)
    return link if link and link["status"] == "active" else None


def has_leads(link: dict) -> bool:
    return "crm.objects.leads.write" in (link.get("scopes") or [])


def save_settings(tenant_id: int, s: dict):
    conn, cur = _db(tenant_id)
    try:
        cur.execute("UPDATE connections SET settings = settings || %s, updated_at=NOW() WHERE tenant_id=%s",
                    (psycopg2.extras.Json(s), int(tenant_id)))
        conn.commit()
    finally:
        cur.close(); conn.close()


def _refused(tenant_id: int, err: str, access: str = None, refresh_enc: str = None):
    """HubSpot refused this sign-in: ask the business to sign in again. Only while it is still the
    sign-in in use: a disconnected business stays disconnected and a newer sign-in stays in use."""
    conn, cur = _db(tenant_id)
    try:
        cur.execute("SELECT access_enc, refresh_enc FROM connections WHERE tenant_id=%s AND status <> 'disconnected' FOR UPDATE",
                    (int(tenant_id),))
        now = cur.fetchone()
        mine = bool(now) and (now["refresh_enc"] == refresh_enc if access is None
                              else data_crypto.dec(now["access_enc"] or "") == access)
        if mine:
            cur.execute("UPDATE connections SET status='reconnect', last_error=%s, updated_at=NOW() WHERE tenant_id=%s",
                        ((err or "")[:500] or None, int(tenant_id)))
        conn.commit()
    finally:
        cur.close(); conn.close()
    if mine:
        import hubspot_mirror as HM
        M.note_error(HM.REFUSED, tenant_id)


def leave(link: dict):
    """Tell HubSpot it is over: stop following the account and give up the access."""
    try:
        import hubspot_mirror as HM              # stop following its changes first
        HM.unsubscribe(link)
    except Exception as e:
        print("⚠️ hubspot disconnect change feed:", e)
    try:
        rt = data_crypto.dec(link.get("refresh_enc") or "")
        if rt:
            requests.delete(API + "/oauth/v1/refresh-tokens/" + _urlq(rt, safe=""), timeout=TIMEOUT)
    except Exception as e:
        print("⚠️ hubspot disconnect at HubSpot:", e)


def _drop_old_row(tenant_id: int):
    """The older table this connection was first kept in."""
    conn, cur = _db()
    try:
        cur.execute("SELECT to_regclass('hubspot_links') AS t")
        if cur.fetchone()["t"]:
            cur.execute("DELETE FROM hubspot_links WHERE tenant_id=%s", (int(tenant_id),))
        conn.commit()
    finally:
        cur.close(); conn.close()


def _release_kept(tenant_id: int):
    """The products switched off and kept for HubSpot are used again (21 Dec 2026)."""
    try:
        import product_hold
        product_hold.release(tenant_id)
    except Exception as e:
        print("⚠️ hubspot kept products:", e)


def disconnect(tenant_id: int):
    link = link_for(tenant_id)
    if not link:
        return
    leave(link)
    M.end_connection(tenant_id)                  # its access and PhiXtra's copy of its data are deleted
    _drop_old_row(tenant_id)
    try:
        remove_items(tenant_id)
    except Exception as e:
        print("⚠️ hubspot disconnect items:", e)
    if (link.get("settings") or {}).get("products_from") == "hubspot":
        _release_kept(tenant_id)                 # not when another app is where the products come from


# ── calls ───────────────────────────────────────────────────────────────────

def _access(link: dict) -> str:
    """A fresh access token (HubSpot tokens last 30 minutes)."""
    if link.get("expires_at") and link["expires_at"] > datetime.now(timezone.utc) + timedelta(seconds=60):
        return data_crypto.dec(link["access_enc"])
    tid = int(link["tenant_id"])
    conn, cur = _db(tid)
    try:
        # A lock in the database: the two portal workers never refresh at once (25 Dec 2026).
        cur.execute("SELECT pg_advisory_xact_lock(80301063, %s)", (tid,))
        cur.execute("SELECT access_enc, refresh_enc, expires_at FROM connections WHERE tenant_id=%s", (tid,))
        fresh = cur.fetchone() or {}
        if fresh.get("expires_at") and fresh["expires_at"] > datetime.now(timezone.utc) + timedelta(seconds=60):
            return data_crypto.dec(fresh["access_enc"])
        if not fresh.get("refresh_enc"):
            raise HubSpotError("reconnect", "HubSpot isn't connected. Please connect HubSpot again.")
        try:
            tok = _token({"grant_type": "refresh_token", "refresh_token": data_crypto.dec(fresh["refresh_enc"])})
        except HubSpotError as e:
            conn.rollback()
            if e.code == "reconnect":
                _refused(tid, str(e), refresh_enc=fresh["refresh_enc"])
            raise
        cur.execute("""UPDATE connections SET access_enc=%s, refresh_enc=COALESCE(NULLIF(%s,''), refresh_enc),
                              expires_at=%s, status='active', last_error=NULL, updated_at=NOW()
                        WHERE tenant_id=%s AND status <> 'disconnected' AND refresh_enc=%s""",
                    (data_crypto.enc(tok["access_token"]),
                     data_crypto.enc(tok["refresh_token"]) if tok.get("refresh_token") else "",
                     tok["expires_at"], tid, fresh["refresh_enc"]))
        kept = cur.rowcount
        conn.commit()
        if not kept:                             # disconnected, or signed in again, while HubSpot was answering
            raise HubSpotError("temporary", "The HubSpot connection changed. Please try again.")
        return tok["access_token"]
    finally:
        cur.close(); conn.close()


def _call(link: dict, method: str, path: str, params: dict = None, body=None) -> dict:
    access = _access(link)
    if not access:
        raise HubSpotError("config", "PhiXtra couldn't read its HubSpot sign-in. Please tell PhiXtra support.")
    try:
        r = requests.request(method, API + path, params=params, json=body, timeout=TIMEOUT,
                             headers={"Authorization": f"Bearer {access}", "Accept": "application/json"})
    except requests.RequestException:
        raise HubSpotError("temporary", "HubSpot didn't answer. Please try again in a minute.")
    if r.status_code == 401:
        _refused(link["tenant_id"], "HubSpot access was removed", access=access)
        raise HubSpotError("reconnect", "PhiXtra no longer has access to your HubSpot. Please connect HubSpot again.")
    if r.status_code == 403:
        raise HubSpotError("permission", "Your HubSpot connection doesn't allow this. Connect HubSpot again and allow it.")
    if r.status_code == 429:
        raise HubSpotError("temporary", "HubSpot is busy (too many requests). Please try again in a minute.")
    d = r.json() if r.content and r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code == 404:
        raise HubSpotError("missing", "Not found in HubSpot.")
    if r.status_code in (400, 409, 422):
        raise HubSpotError("bad", "HubSpot didn't accept it: " + str(d.get("message") or "invalid data")[:300])
    if r.status_code >= 300:
        raise HubSpotError("temporary", f"HubSpot answered with an error ({r.status_code}). Please try again.")
    return d


def _search(link, obj: str, prop: str, value: str, props: list) -> list:
    d = _call(link, "POST", f"/crm/v3/objects/{obj}/search", body={
        "filterGroups": [{"filters": [{"propertyName": prop, "operator": "EQ", "value": value}]}],
        "properties": props, "limit": 10})
    return d.get("results") or []


def _associate(link, frm: str, frm_id, to: str, to_id):
    """HubSpot's default association between two records."""
    _call(link, "PUT", f"/crm/v4/objects/{frm}/{frm_id}/associations/default/{to}/{to_id}")


def account_details(link: dict) -> dict:
    """companyCurrency, uiDomain … (one call, kept on the link's settings)."""
    try:
        return _call(link, "GET", "/account-info/v3/details")
    except HubSpotError as e:
        print("⚠️ hubspot account details:", e)
        return {}


def price_currencies(link: dict) -> list:
    """Currencies the HubSpot products have a price in (hs_price_<code> properties),
    the account currency first."""
    try:
        d = _call(link, "GET", "/crm/v3/properties/products")
        codes = sorted({p["name"][len("hs_price_"):].upper() for p in d.get("results") or []
                        if p.get("name", "").startswith("hs_price_") and len(p["name"]) == len("hs_price_") + 3})
    except HubSpotError as e:
        print("⚠️ hubspot price currencies:", e)
        codes = []
    main = ((link.get("settings") or {}).get("company_currency") or "").upper()
    if main and main not in codes:
        codes.insert(0, main)
    elif main:
        codes.remove(main); codes.insert(0, main)
    return codes


# ── products ────────────────────────────────────────────────────────────────

def products_in_hubspot(tenant_id: int) -> bool:
    link = link_for(tenant_id)
    return bool(link and link["status"] == "active" and (link.get("settings") or {}).get("products_from") == "hubspot")


# ── Sync with a progress bar (19 Dec 2026, user: "sync or import products with a
#    progress bar, in the HubSpot settings page"; the 5-minute read stays).
#    settings.sync = {stage: starting|reading|saving|learning|done|error, read, total,
#    saved, started_at, finished_at, result, error}. Only a sync started from the page
#    (Sync products now, or choosing "Yes, use my HubSpot products") writes it.
SYNC_RUNNING = ("starting", "reading", "saving", "learning")


def _sync_set(tenant_id: int, **kw):
    conn, cur = _db(tenant_id)
    try:
        cur.execute("""UPDATE connections SET settings = jsonb_set(settings, '{sync}',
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
    """Start a sync with progress in the background. False if one is already running."""
    tenant_id = int(tenant_id)
    if not active_link(tenant_id):
        return False
    if sync_status(tenant_id).get("stage") in SYNC_RUNNING:
        return False
    _sync_set(tenant_id, stage="starting", read=0, total=None, saved=0, started_at=_now_iso(),
              finished_at=None, result=None, error=None)

    def run():
        import hubspot_mirror as HM
        try:
            for _ in range(60):                 # another check may be running: wait up to 5 minutes
                try:
                    got = HM.sync(tenant_id, progress=lambda **kw: _sync_set(tenant_id, **kw))
                    if got.get("ended") and active_link(tenant_id):
                        continue                # signed in again meanwhile: start over for that sign-in
                    break
                except HM._Busy:
                    time.sleep(5)
            else:
                raise HubSpotError("temporary", "PhiXtra is still reading your HubSpot products. Please try again in a few minutes.")
            if got.get("skipped"):
                raise HubSpotError("reconnect", "HubSpot isn't connected. Please connect HubSpot again.")
            if got.get("problem"):
                raise HubSpotError("config", got["problem"])
            _sync_set(tenant_id, stage="done", finished_at=_now_iso(), result=got, error=None)
        except HubSpotError as e:
            _sync_set(tenant_id, stage="error", finished_at=_now_iso(), error=str(e))
        except Exception as e:
            print(f"⚠️ hubspot sync {tenant_id}:", e)
            _sync_set(tenant_id, stage="error", finished_at=_now_iso(),
                      error="Something went wrong while syncing. Please try again; if it happens again, tell PhiXtra support.")
    threading.Thread(target=run, daemon=True).start()
    return True


def sync_items(tenant_id: int) -> dict:
    """The products copied from HubSpot into the business's products (hubspot_mirror)."""
    import hubspot_mirror as HM
    return HM.project(tenant_id)


def remove_items(tenant_id: int) -> int:
    """No longer using HubSpot for products: the HubSpot copies go and the
    business's own products are used again."""
    conn, cur = _db()
    try:
        cur.execute("DELETE FROM products WHERE tenant_id=%s AND source_ref LIKE 'hubspot:%%'", (int(tenant_id),))
        n = cur.rowcount
        conn.commit()
    finally:
        cur.close(); conn.close()
    try:
        import own_products_ai
        own_products_ai.sync(int(tenant_id))
    except Exception as e:
        print(f"⚠️ hubspot products removed → AI {tenant_id}:", e)
    return n


def stop_products(tenant_id: int):
    """Another connected app (Xero, Business Central) became the product source: HubSpot's stop."""
    link = link_for(tenant_id)
    if link and (link.get("settings") or {}).get("products_from") == "hubspot":
        save_settings(tenant_id, {"products_from": ""})
        remove_items(tenant_id)
        try:
            import product_hold
            product_hold.release(tenant_id)
            import xero_link as _X               # Xero is the one source now: website pages stay off
            _X.stop_other_product_sources(tenant_id)
        except Exception as e:
            print("⚠️ hubspot stop products kept back:", e)


def product_prefix(cur, tenant_id: int):
    """'xero:' or 'hubspot:' when a connected app's products are the products, else None.
    Used by the AI's product list and the quotation product picker."""
    ensure_tables()
    try:
        import bc_link as _B                     # Business Central (21 Dec 2026)
        _B.ensure_tables()
    except Exception as e:
        print("⚠️ product_prefix bc tables:", e)
    try:
        import excel_link as _XL                 # Excel on OneDrive and SharePoint (21 Dec 2026)
        _XL.ensure_tables()
    except Exception as e:
        print("⚠️ product_prefix excel tables:", e)
    try:
        import gsheets_link as _GS               # Google Sheets (21 Dec 2026)
        _GS.ensure_tables()
    except Exception as e:
        print("⚠️ product_prefix google sheets tables:", e)
    try:
        M.name_business(cur, tenant_id)
        cur.execute("""SELECT 'xero:' AS p FROM xero_links WHERE tenant_id=%s AND status='active'
                         AND settings->>'products_from'='xero'
                       UNION ALL
                       SELECT 'hubspot:' FROM connections WHERE tenant_id=%s AND status='active' AND provider='hubspot'
                         AND settings->>'products_from'='hubspot'
                       UNION ALL
                       SELECT 'bc:' FROM bc_links WHERE tenant_id=%s AND status='active'
                         AND settings->>'products_from'='bc'
                       UNION ALL
                       SELECT 'xl:' FROM excel_links WHERE tenant_id=%s AND status IN ('active','reconnect')
                         AND settings->>'products_from'='excel' AND settings->>'item_id' IS NOT NULL
                       UNION ALL
                       SELECT 'gs:' FROM gsheet_links WHERE tenant_id=%s AND status IN ('active','reconnect')
                         AND settings->>'products_from'='gsheets' AND settings->>'file_id' IS NOT NULL
                       LIMIT 1""", (int(tenant_id), int(tenant_id), int(tenant_id), int(tenant_id), int(tenant_id)))
        r = cur.fetchone()
    except Exception:
        cur.connection.rollback()
        return None
    if not r:
        return None
    return r["p"] if isinstance(r, dict) else r[0]


def product_filter_sql(prefix) -> str:
    """WHERE part for products p (alias given as {a}): only the connected app's
    rows while it is the source; otherwise never any connected app's copies."""
    if prefix:
        return "COALESCE({a}source_ref, '') LIKE '" + prefix + "%%'"
    return ("COALESCE({a}source_ref, '') NOT LIKE 'xero:%%' AND COALESCE({a}source_ref, '') NOT LIKE 'hubspot:%%'"
            " AND COALESCE({a}source_ref, '') NOT LIKE 'bc:%%' AND COALESCE({a}source_ref, '') NOT LIKE 'xl:%%'"
            " AND COALESCE({a}source_ref, '') NOT LIKE 'gs:%%'")


# ── quotes made in PhiXtra → HubSpot when sent ──────────────────────────────

def quotes_to_hubspot(tenant_id: int) -> bool:
    try:
        return qr.settings(tenant_id).get("maker") == "phixtra" and active_link(tenant_id) is not None
    except Exception:
        return False


def _hs_quote(tenant_id: int, request_id: int) -> dict:
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT hubspot_quote FROM quote_requests WHERE id=%s AND tenant_id=%s", (request_id, tenant_id))
        r = cur.fetchone()
    finally:
        cur.close(); conn.close()
    return dict(r["hubspot_quote"]) if r and r.get("hubspot_quote") else {}


def _save_hs(cur, request_id: int, o: dict):
    cur.execute("UPDATE quote_requests SET hubspot_quote=%s WHERE id=%s", (psycopg2.extras.Json(o), request_id))


def _split_name(n: str):
    parts = (n or "").strip().split()
    if not parts:
        return "", ""
    return parts[0], " ".join(parts[1:])


def _find_or_add_contact(link, req: dict) -> tuple:
    """(HubSpot contact id, how). A customer PhiXtra already knows there is used as they are; a new one is added."""
    import customer_sync as CS                   # customers from the connected app (26 Dec 2026)
    known, _, _ = CS.known(link, req, "hubspot")
    if known:
        return known, "found"
    cid, how = _find_or_add_contact_there(link, req)
    CS.used(link, req, "hubspot", cid, how == "added")
    return cid, how


def _find_or_add_contact_there(link, req: dict) -> tuple:
    email = (req.get("buyer_email") or "").strip().lower()
    phone = (req.get("buyer_phone") or "").strip()
    if email:
        got = _search(link, "contacts", "email", email, ["email"])
        if got:
            return got[0]["id"], "found by email"
    if phone:
        got = _search(link, "contacts", "phone", phone, ["phone"])
        if got:
            return got[0]["id"], "found by phone"
    first, last = _split_name(req.get("buyer_name") or "")
    props = {k: v for k, v in {"email": email, "phone": phone, "firstname": first, "lastname": last,
                                "company": (req.get("buyer_company") or "").strip()}.items() if v}
    if not props:
        props = {"firstname": "Buyer"}
    c = _call(link, "POST", "/crm/v3/objects/contacts", body={"properties": props})
    return c["id"], "added"


def _find_or_add_company(link, req: dict):
    name = (req.get("buyer_company") or "").strip()
    if not name:
        return None, ""
    got = _search(link, "companies", "name", name, ["name"])
    if got:
        return got[0]["id"], "found"
    c = _call(link, "POST", "/crm/v3/objects/companies", body={"properties": {"name": name[:255]}})
    return c["id"], "added"


def deal_pipelines(link) -> list:
    """The account's deal pipelines in HubSpot's order:
    [{id, label, open: [{id, label}], closed: [{id, label, won}]}]."""
    d = _call(link, "GET", "/crm/v3/pipelines/deals")
    out = []
    for p in sorted(d.get("results") or [], key=lambda p: p.get("displayOrder") or 0):
        if p.get("archived"):
            continue
        row = {"id": p["id"], "label": p.get("label") or p["id"], "open": [], "closed": []}
        for st in sorted(p.get("stages") or [], key=lambda s: s.get("displayOrder") or 0):
            if st.get("archived"):
                continue
            m = st.get("metadata") or {}
            if str(m.get("isClosed")).lower() == "true":
                row["closed"].append({"id": st["id"], "label": st.get("label") or st["id"],
                                      "won": float(m.get("probability") or 0) >= 1})
            else:
                row["open"].append({"id": st["id"], "label": st.get("label") or st["id"]})
        out.append(row)
    return out


def _first_open_stage(link) -> tuple:
    """Where a new deal goes: the pipeline + stage chosen in HubSpot settings
    (Gap 1, 19 Dec 2026), else the first pipeline's first open stage."""
    pipes = deal_pipelines(link)
    if not pipes:
        raise HubSpotError("bad", "Your HubSpot has no deal pipeline.")
    st = link.get("settings") or {}
    for p in pipes:
        if p["id"] == st.get("deal_pipeline"):
            for s in p["open"]:
                if s["id"] == st.get("deal_stage"):
                    return p["id"], s["id"]
    for p in pipes:
        if p["open"]:
            return p["id"], p["open"][0]["id"]
    raise HubSpotError("bad", "Your HubSpot deal pipeline has no open stage.")


def _won_stage(link, pipeline_id: str):
    """The stage a won deal moves to: the one chosen in HubSpot settings when it
    is in the deal's pipeline, else that pipeline's Closed won stage."""
    want = (link.get("settings") or {}).get("won_stage")
    for p in deal_pipelines(link):
        if p["id"] != pipeline_id:
            continue
        for s in p["closed"]:
            if want and s["id"] == want and s["won"]:
                return s["id"]
        for s in p["closed"]:
            if s["won"]:
                return s["id"]
    return None


# ── tax (Gap 2, 19 Dec 2026) ───────────────────────────────────────────────
# The owner chose HubSpot's own tax rates on the quote lines; when that doesn't
# work, the tax goes on as its own line (e.g. "VAT 20%").

def tax_rates(link) -> list:
    """Active rates in the account's tax rate library: [{id, name, label, rate}]."""
    out, after = [], None
    for _ in range(10):
        params = {"limit": 100}
        if after:
            params["after"] = after
        d = _call(link, "GET", "/tax-rates/v1/tax-rates", params=params)
        rows = d if isinstance(d, list) else (d.get("results") or [])
        for r in rows:
            if r.get("active") is False or r.get("percentageRate") is None:
                continue
            out.append({"id": str(r["id"]), "name": r.get("name") or "", "label": r.get("label") or "",
                        "rate": float(r["percentageRate"])})
        after = (((d.get("paging") or {}).get("next") or {}).get("after")) if isinstance(d, dict) else None
        if not after:
            break
    return out


def _tax_rate_for(link, rate: float, name: str):
    """(HubSpot tax rate id or None, why not) for the quotation's tax."""
    try:
        rates = tax_rates(link)
    except HubSpotError as e:
        return None, f"PhiXtra couldn't read your HubSpot tax rates ({e})"
    same = [r for r in rates if abs(r["rate"] - rate) < 0.001]
    if not same:
        return None, f"your HubSpot tax rates have no {('%g' % rate)}% rate"
    n = (name or "").lower()
    same.sort(key=lambda r: 0 if n and (n in r["name"].lower() or n in r["label"].lower()) else 1)
    return same[0]["id"], ""


_quote_props = {}


def _quote_note_prop(link) -> str:
    """The quote property for PhiXtra's note: hs_comments when the account has
    it, else hs_cover_letter (documented). The quote stays a draft, so the buyer
    doesn't see it."""
    key = link.get("hub_id")
    if key not in _quote_props:
        try:
            d = _call(link, "GET", "/crm/v3/properties/quotes")
            names = {p.get("name") for p in d.get("results") or []}
            _quote_props[key] = "hs_comments" if "hs_comments" in names else "hs_cover_letter"
        except HubSpotError as e:
            print("⚠️ hubspot quote properties:", e)
            return "hs_cover_letter"
    return _quote_props[key]


@contextlib.contextmanager
def _one_at_a_time(request_id: int):
    """One writer at a time for a request's HubSpot quote, so a draft being updated and
    the same quotation being sent can't leave two quotes on the deal. Yields False when
    the other one is still busy after a minute."""
    conn = get_db_connection()
    try:
        conn.autocommit = True
        cur = conn.cursor()
        got = True
        try:
            cur.execute("SET lock_timeout='60s'")
            cur.execute("SELECT pg_advisory_lock(80301065, %s)", (int(request_id),))
        except psycopg2.errors.LockNotAvailable:
            got = False
        yield got
    finally:
        conn.close()                    # the lock goes with it


def _draft_sig(q: dict) -> str:
    """What the HubSpot draft shows of a quotation: the same = nothing to update there."""
    d = q.get("data") or {}
    return hashlib.sha1(json.dumps([
        [[ln.get(k) for k in ("name", "code", "qty", "price", "disc", "option", "product_id") + (("vat",) if ln.get("vat") is not None else ())] for ln in d.get("lines") or []],
        [[c.get(k) for k in ("name", "qty", "price")] for c in d.get("charges") or []],
        d.get("tax"), d.get("valid_until"), q.get("currency"), str(q.get("total"))],
        sort_keys=True, default=str).encode()).hexdigest()


def draft_saved(tenant_id: int, qids) -> None:
    """A draft changed (26 Dec 2026, user): staff saved it, or its HubSpot price moved. The
    AI Agent's draft quote in HubSpot follows it, in the background so nothing waits. Only
    with "Quote prepared in HubSpot" and only when HubSpot has this draft. Never raises."""
    qids = list(qids) if isinstance(qids, (list, tuple, set)) else [qids]

    def work():
        try:
            if qr.settings(tenant_id).get("draft_in") != "hubspot" or not active_link(tenant_id):
                return
        except Exception as e:
            print(f"⚠️ hubspot draft follows {tenant_id}:", e)
            return
        import quote_quotes as qq
        for qid in qids:                      # one after the other: a price can be on many drafts
            try:
                q = qq.get(tenant_id, qid)
                # is HubSpot behind? asked in push_quotation, once it is our turn: while another save is replacing
                # the draft there, it looks as if there is none, and this change would be missed (26 Dec 2026)
                if q and q["status"] == "draft" and q["request_id"]:
                    push_quotation(tenant_id, q, qr.get(tenant_id, q["request_id"]), qr.AUTO_ACTOR, draft=True, follow=True)
            except Exception as e:
                print(f"⚠️ hubspot draft follows {tenant_id}/{qid}:", e)
    if qids:
        threading.Thread(target=work, daemon=True).start()


def _draft_behind(tenant_id: int, q: dict) -> bool:
    """HubSpot has a draft of this quotation and it shows something else."""
    prev = _hs_quote(tenant_id, q["request_id"])
    if prev.get("quotation_id") != q["id"] or not (prev.get("draft") or prev.get("error")):
        return False
    return bool(prev.get("error")) or prev.get("sig") != _draft_sig(q)


def drop_draft(tenant_id: int, request_id: int, qid: int, actor: dict) -> None:
    with _one_at_a_time(request_id):
        _drop_draft(tenant_id, request_id, qid, actor)


def _drop_draft(tenant_id: int, request_id: int, qid: int, actor: dict) -> None:
    """The AI Agent's draft quote in HubSpot for this quotation is removed (the draft was
    deleted in PhiXtra, or the sent quotation replaces it). Never raises."""
    try:
        link = active_link(tenant_id)
        prev = _hs_quote(tenant_id, request_id)
        if not link or not prev.get("draft") or prev.get("quotation_id") != qid or not prev.get("quote_id"):
            return
        try:
            _call(link, "DELETE", f"/crm/v3/objects/quotes/{prev['quote_id']}")
        except HubSpotError as e:
            if e.code != "missing":
                raise
        view = dict(prev, quote_id=None, draft=False)
        _record(tenant_id, request_id, view, f"Draft quote {prev.get('number') or ''} removed from HubSpot".replace("  ", " "), actor)
    except Exception as e:
        print(f"⚠️ hubspot drop draft {tenant_id}/{qid}:", e)


# ── the deal's owner (23 Dec 2026, owner's OK: automatic, nothing for staff to do) ──

def _salesperson(tenant_id: int, key: str) -> tuple:
    """(email, full name) of the salesperson on the request."""
    kind, _, num = str(key or "").partition(":")
    if kind not in ("team", "owner") or not num.isdigit():
        return "", ""
    conn, cur = _db()
    try:
        if kind == "team":
            cur.execute("SELECT email, name FROM team_members WHERE id=%s AND tenant_id=%s", (int(num), int(tenant_id)))
        else:
            cur.execute("""SELECT email, concat_ws(' ', first_name, last_name) AS name FROM customers
                            WHERE id=%s AND tenant_id=%s""", (int(num), int(tenant_id)))
        m = cur.fetchone() or {}
        return (m.get("email") or "").strip().lower(), " ".join((m.get("name") or "").split()).lower()
    finally:
        cur.close(); conn.close()


def _owner_for(link: dict, key: str):
    """The HubSpot user who is this salesperson: same email address, else the same full
    name when exactly one user has it. None when not sure, or when the account's
    connection doesn't let PhiXtra see its users."""
    email, name = _salesperson(link["tenant_id"], key)
    if not email and not name:
        return None
    named, after = [], None
    for _ in range(20):
        d = _call(link, "GET", "/crm/v3/owners", params={"limit": 500, **({"after": after} if after else {})})
        for u in d.get("results") or []:
            if u.get("archived"):
                continue
            if email and (u.get("email") or "").strip().lower() == email:
                return str(u["id"])
            full = " ".join(f"{u.get('firstName') or ''} {u.get('lastName') or ''}".split()).lower()
            if name and " " in name and full == name:
                named.append(str(u["id"]))
        after = (((d.get("paging") or {}).get("next")) or {}).get("after")
        if not after:
            return named[0] if len(named) == 1 else None
    return None                                   # too many users to be sure of a name


def _set_deal_owner(link: dict, deal_id, key: str) -> bool:
    """Puts the salesperson on a deal that has no owner. An owner already chosen in
    HubSpot is never changed. Never raises: the quote doesn't wait for this."""
    if not key:
        return False
    try:
        path = f"/crm/v3/objects/deals/{deal_id}"
        now = _call(link, "GET", path, params={"properties": "hubspot_owner_id"}).get("properties") or {}
        if now.get("hubspot_owner_id"):
            return False
        who = _owner_for(link, key)
        if not who:
            return False
        _call(link, "PATCH", path, body={"properties": {"hubspot_owner_id": who}})
        return True
    except Exception as e:
        if getattr(e, "code", "") != "permission":        # connected before HubSpot was asked for this
            print(f"⚠️ hubspot deal owner {link.get('tenant_id')}/{deal_id}:", e)
        return False


# ── never a second deal (26 Dec 2026, user) ──────────────────────────────────
# Kept on the request's hubspot_quote while a quotation is being put in HubSpot, so a
# try that stopped halfway is carried on, not started again:
#   contact_id / company_id / deal_id   as soon as HubSpot has made each one
#   company_open / deal_open            made, but not joined to the others yet
#   deal_try      {name, at}: asked HubSpot for a deal, no answer about it yet
#   half_quote    a quote that was made but not finished: removed before a new one

def _keep(tenant_id: int, request_id: int, prev: dict, **kw) -> dict:
    conn, cur = _db()
    try:
        cur.execute("""UPDATE quote_requests SET hubspot_quote = COALESCE(hubspot_quote, '{}'::jsonb) || %s
                        WHERE id=%s AND tenant_id=%s""", (psycopg2.extras.Json(kw), request_id, tenant_id))
        conn.commit()
    finally:
        cur.close(); conn.close()
    return dict(prev, **kw)


def _find_tried_deal(link: dict, tried: dict):
    """The deal HubSpot made without PhiXtra hearing back, or None. HubSpot's search needs a
    moment to show a new deal, so right after the try it looks a few times."""
    at = datetime.fromisoformat(tried["at"])
    for n in range(4):
        d = _call(link, "POST", "/crm/v3/objects/deals/search", body={
            "filterGroups": [{"filters": [
                {"propertyName": "dealname", "operator": "EQ", "value": tried["name"]},
                {"propertyName": "createdate", "operator": "GTE", "value": str(int((at.timestamp() - 120) * 1000))}]}],
            "properties": ["dealname"], "limit": 10})
        for x in d.get("results") or []:
            if ((x.get("properties") or {}).get("dealname") or "").strip() == tried["name"].strip():
                return x["id"]
        if n == 3 or (datetime.now(timezone.utc) - at).total_seconds() > 60:
            return None
        time.sleep(5)


def _deal_now(link: dict, o: dict):
    """The id of the remembered deal as HubSpot has it now (26 Dec 2026, user): the same, or
    the deal it was merged into; None when it was deleted. An old id of a merged deal may
    still answer with the merged one; if not, the buyer's deals say what was merged into them."""
    old = str(o["deal_id"])
    try:
        return str(_call(link, "GET", f"/crm/v3/objects/deals/{old}", params={"properties": "dealname"}).get("id") or old)
    except HubSpotError as e:
        if e.code != "missing":
            raise
    return _merged_into(link, o)


def _merged_into(link: dict, o: dict):
    old = str(o["deal_id"])
    for kind, who in (("contacts", o.get("contact_id")), ("companies", o.get("company_id"))):
        if not who:
            continue
        try:
            d = _call(link, "GET", f"/crm/v4/objects/{kind}/{who}/associations/deals", params={"limit": 500})
        except HubSpotError as e:
            if e.code != "missing":
                raise
            continue
        ids = [str(x["toObjectId"]) for x in d.get("results") or [] if x.get("toObjectId")]
        for i in range(0, len(ids), 100):
            got = _call(link, "POST", "/crm/v3/objects/deals/batch/read", body={
                "properties": ["hs_merged_object_ids"], "inputs": [{"id": x} for x in ids[i:i + 100]]})
            for x in got.get("results") or []:
                if old in [m.strip() for m in str((x.get("properties") or {}).get("hs_merged_object_ids") or "").split(";")]:
                    return str(x["id"])
    return None


def _merge_noted(tenant_id: int, request_id: int, o: dict, deal_id: str) -> dict:
    """The deal was merged in HubSpot: PhiXtra carries on with the merged one."""
    o = _keep(tenant_id, request_id, o, deal_id=deal_id, deal_gone=None)
    conn, cur = _db()
    try:
        qr._event(cur, request_id, "The deal was merged with another one in HubSpot: PhiXtra now uses the merged deal", "HubSpot")
        conn.commit()
    finally:
        cur.close(); conn.close()
    return o


def _place_of(tenant_id: int, request_id: int, link: dict, o: dict) -> tuple:
    """(the kept details, pipeline, stage) of the deal, or of the deal it was merged into."""
    now = _deal_now(link, o)
    if now and now != str(o["deal_id"]):
        o = _merge_noted(tenant_id, request_id, o, now)
    return (o,) + _deal_place(link, o["deal_id"])


def _remove_quote(link: dict, quote_id) -> None:
    """HubSpot locks a published quote until it is a draft again, so that comes first.
    Already removed by hand in HubSpot: fine."""
    path = f"/crm/v3/objects/quotes/{quote_id}"
    try:
        _call(link, "PATCH", path, body={"properties": {"hs_status": "DRAFT"}})
        _call(link, "DELETE", path)
    except HubSpotError as e:
        if e.code != "missing":
            raise


def push_quotation(tenant_id: int, q: dict, req: dict, actor: dict, draft: bool = False, publish: str = "",
                   follow: bool = False) -> str:
    with _one_at_a_time(req["id"]) as mine:
        if draft:
            import quote_quotes as qq
            q = qq.get(tenant_id, q["id"]) if mine else None     # as it is now, not as it was before waiting
            if not q or q["status"] != "draft" or (follow and not _draft_behind(tenant_id, q)):
                return ""
        if not mine:
            return " HubSpot wasn't updated (it was still busy with this quotation)"
        return _push_quotation(tenant_id, q, req, actor, draft, publish)


def _push_quotation(tenant_id: int, q: dict, req: dict, actor: dict, draft: bool = False, publish: str = "") -> str:
    """The buyer has this PhiXtra quotation: put it in HubSpot. Returns a short
    note for the salesperson ("" when HubSpot isn't connected).
    draft=True (core flow, 22 Dec 2026, "Quote prepared in HubSpot"): your AI Agent's
    draft goes on the buyer's deal before approval; when the quotation is sent, that
    draft quote is replaced by the one the buyer got (lines may have changed)."""
    link = active_link(tenant_id)
    if not link:
        return ""
    import quote_quotes as qq
    d = q.get("data") or {}
    prev = _hs_quote(tenant_id, req["id"])
    if prev.get("draft") and prev.get("quote_id"):
        _drop_draft(tenant_id, req["id"], prev.get("quotation_id"), actor)
        prev = _hs_quote(tenant_id, req["id"])
        if draft and prev.get("draft"):          # HubSpot didn't remove the old one: never a second draft on the deal
            _record(tenant_id, req["id"], dict(prev, error="the draft there couldn't be replaced"),
                    f"The draft of quotation {q['number']} in HubSpot wasn't updated: HubSpot didn't answer", actor)
            return ""
    num = q["number"] + (f" v{q['version']}" if (q.get("version") or 1) > 1 else "")
    try:
        doc = qq.to_doc(tenant_id, q, qq.qd.get(tenant_id), req)
        total, currency = float(doc["total"]), (doc.get("currency") or "").upper()
        tax_amount, tax_label = float(doc.get("tax_amount") or 0), doc["tax"]["label"]
        tax_mixed = len(doc.get("taxes") or []) > 1
    except Exception as e:
        print("⚠️ hubspot quote total:", e)
        total, currency = None, (q.get("currency") or req.get("quote_currency") or "").upper()
        tax_amount, tax_label, tax_mixed = None, "", False
    tax = d.get("tax") or {}
    tax_rate = float(tax.get("rate") or 0)
    made = []
    try:
        import customer_sync as CS
        known, known_company, dead = CS.known(link, req, "hubspot")
        contact_id = prev.get("contact_id")
        if contact_id and ((known and known != str(contact_id)) or str(contact_id) in dead):
            contact_id = None                    # merged or deleted there since: the deal goes on the one there now
            prev = _keep(tenant_id, req["id"], prev, contact_id=None, company_open=bool(prev.get("company_id")),
                         deal_open=bool(prev.get("deal_id")) or prev.get("deal_open"))
        if known_company and not prev.get("company_id"):
            prev = _keep(tenant_id, req["id"], prev, company_id=known_company, company_open=True)
        if not contact_id:
            contact_id, how = _find_or_add_contact(link, req)
            prev = _keep(tenant_id, req["id"], prev, contact_id=contact_id)
            made.append(f"contact {how}")
        company_id = prev.get("company_id")
        if not company_id and req.get("buyer_company"):
            company_id, how = _find_or_add_company(link, req)
            if company_id:
                prev = _keep(tenant_id, req["id"], prev, company_id=company_id, company_open=True)
                made.append(f"company {how}")
        if prev.get("company_open"):
            _associate(link, "contacts", contact_id, "companies", company_id)
            prev = _keep(tenant_id, req["id"], prev, company_open=False)
        deal_id = prev.get("deal_id")
        if deal_id:
            now = _deal_now(link, prev)
            if not now:                          # deleted in HubSpot: a new deal, from its first stage
                prev = _keep(tenant_id, req["id"], prev, deal_id=None, deal_try=None, deal_gone=None,
                             **{k: None for k in _KEEP})
                made.append("new deal, because the old one was deleted in HubSpot")
            elif now != str(deal_id):
                prev = _merge_noted(tenant_id, req["id"], prev, now)
            deal_id = now
        if not deal_id and prev.get("deal_try"):
            deal_id = _find_tried_deal(link, prev["deal_try"])
            if deal_id:
                prev = _keep(tenant_id, req["id"], prev, source="phixtra", hub_id=link.get("hub_id"),
                             deal_id=deal_id, deal_open=True, deal_try=None)
                made.append("deal from the last try used")
        new_deal = not deal_id
        if new_deal:
            pipe, stage = _first_open_stage(link)
            title = (req.get("buyer_company") or req.get("buyer_name") or "Buyer").strip()
            props = {"dealname": f"{title} · {req.get('ref_no') or num}"[:255], "pipeline": pipe, "dealstage": stage}
            if total is not None:
                props["amount"] = str(round(total, 2))
            if currency:
                props["deal_currency_code"] = currency
            prev = _keep(tenant_id, req["id"], prev, deal_try={
                "name": props["dealname"], "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            try:
                deal = _call(link, "POST", "/crm/v3/objects/deals", body={"properties": props})
            except HubSpotError as e:
                if e.code != "bad" or "deal_currency_code" not in props:
                    raise
                props.pop("deal_currency_code")     # the account doesn't use that currency
                deal = _call(link, "POST", "/crm/v3/objects/deals", body={"properties": props})
            deal_id = deal["id"]
            prev = _keep(tenant_id, req["id"], prev, source="phixtra", hub_id=link.get("hub_id"),
                         deal_id=deal_id, deal_open=True, deal_try=None)
            if not any("old one was deleted" in x for x in made):
                made.append("deal added")
        if prev.get("deal_open"):
            _associate(link, "deals", deal_id, "contacts", contact_id)
            if company_id:
                _associate(link, "deals", deal_id, "companies", company_id)
            prev = _keep(tenant_id, req["id"], prev, deal_open=False)
        if not new_deal and total is not None:
            _call(link, "PATCH", f"/crm/v3/objects/deals/{deal_id}", body={"properties": {"amount": str(round(total, 2))}})
        if _set_deal_owner(link, deal_id, req.get("assigned_key")):
            made.append("salesperson added to the deal")
        lead_id = prev.get("lead_id")
        if not lead_id and not prev.get("lead_tried") and has_leads(link):
            try:
                lead = _call(link, "POST", "/crm/v3/objects/leads", body={
                    "properties": {"hs_lead_name": f"{(req.get('buyer_company') or req.get('buyer_name') or 'Buyer').strip()}"[:255]},
                    "associations": [{"to": {"id": contact_id}, "types": [
                        {"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": LEAD_TO_PRIMARY_CONTACT}]}]})
                lead_id = lead.get("id")
                prev = _keep(tenant_id, req["id"], prev, lead_id=lead_id, lead_tried=True)
                made.append("lead added")
            except HubSpotError as e:
                print(f"⚠️ hubspot lead {tenant_id}:", e)       # no Leads object: contact + deal only
        # The quote and its lines.
        valid = (d.get("valid_until") or "")[:10] or (date.today() + timedelta(days=30)).isoformat()
        # Gap 3 (19 Dec 2026): stays a DRAFT, named "Sent from PhiXtra" with the
        # PhiXtra number and a link to the PDF the buyer was sent.
        pdf_url = os.getenv("PORTAL_BASE_URL", "https://portal.phixtra.com").rstrip("/") + f"/quotations/q/{q['id']}.pdf"
        if publish:
            # 22 Dec 2026 (user): "Quote prepared in HubSpot" → the buyer gets the HubSpot quote.
            # The buyer sees the title and comments, so no PhiXtra note on it.
            qprops = {"hs_title": f"Quotation {num}"[:255], "hs_expiration_date": valid, "hs_status": "DRAFT"}
        elif draft:
            qprops = {"hs_title": f"Drafted by your AI Agent · Quotation {num}"[:255], "hs_expiration_date": valid,
                      "hs_status": "DRAFT",
                      _quote_note_prop(link): (f"Drafted by your AI Agent in PhiXtra on {date.today().strftime('%d %b %Y')}. "
                                               f"Waiting for approval in PhiXtra; once approved, your AI Agent sends it to the buyer. "
                                               f"Draft (PhiXtra sign-in): {pdf_url}")}
        else:
            pdf_note = f"PDF (PhiXtra sign-in): {pdf_url}"
            try:       # 25 Dec 2026 (user): staff who only use HubSpot open it without a sign-in
                import quote_online
                pdf_note = f"PDF: {quote_online.view_link(tenant_id, q['id'])}"
            except Exception as e:
                print(f"⚠️ hubspot quote view link {tenant_id}/{q['id']}:", e)
            qprops = {"hs_title": f"Sent from PhiXtra · Quotation {num}"[:255], "hs_expiration_date": valid,
                      "hs_status": "DRAFT",
                      _quote_note_prop(link): (f"Sent to the buyer from PhiXtra on {date.today().strftime('%d %b %Y')} "
                                               f"as quotation {num}. {pdf_note}")}
        if prev.get("half_quote"):               # the last try stopped after making it
            _remove_quote(link, prev["half_quote"])
            prev = _keep(tenant_id, req["id"], prev, half_quote=None)
        # HubSpot refused quotes without a language on 22 Dec 2026 ("hs_language" missing).
        qprops["hs_language"] = "en"
        if currency:
            qprops["hs_currency"] = currency
        try:
            hq = _call(link, "POST", "/crm/v3/objects/quotes", body={"properties": qprops})
        except HubSpotError as e:
            if e.code != "bad":
                raise
            for k in ("hs_comments", "hs_cover_letter"):
                qprops.pop(k, None)              # the note isn't essential: the quote is
            hq = _call(link, "POST", "/crm/v3/objects/quotes", body={"properties": qprops})
        quote_id = hq["id"]
        prev = _keep(tenant_id, req["id"], prev, half_quote=quote_id)
        _associate(link, "quotes", quote_id, "deals", deal_id)
        _associate(link, "quotes", quote_id, "contacts", contact_id)
        lines = []
        for ln in d.get("lines") or []:
            if ln.get("price") is None or not ln.get("qty"):
                continue
            if ln.get("option") == "B":
                continue          # the alternative: not in the quotation total either
            p = {"name": ((ln.get("name") or "Item") + (f" ({ln['code']})" if ln.get("code") else ""))[:255],
                 "quantity": str(float(ln["qty"])), "price": qr._unit_text(ln["price"])}
            if float(ln.get("disc") or 0):
                p["hs_discount_percentage"] = str(round(float(ln["disc"]), 2))
            ref = str(ln.get("product_id") or "")
            if ref:
                hp = _hubspot_product_id(tenant_id, ref)
                if hp:
                    p["hs_product_id"] = hp
            lines.append(p)
        for c in d.get("charges") or []:
            if float(c.get("price") or 0):
                lines.append({"name": (c.get("name") or "Charge")[:255], "quantity": str(float(c.get("qty") or 1)),
                              "price": qr._unit_text(c["price"])})
        # Tax: HubSpot's own tax rate on every line, else its own line.
        tax_id, tax_why, tax_note = None, "", ""
        if tax_rate and lines and tax_mixed:
            tax_why = "the products have different rates"
        elif tax_rate and lines:
            tax_id, tax_why = _tax_rate_for(link, tax_rate, tax.get("name") or "VAT")
        for i, p in enumerate(lines):
            if tax_id:
                p["hs_tax_rate_group_id"] = tax_id
            try:
                li = _call(link, "POST", "/crm/v3/objects/line_items", body={"properties": p})
            except HubSpotError as e:
                if not (tax_id and i == 0 and e.code == "bad"):
                    raise
                tax_id, tax_why = None, f"HubSpot didn't accept its tax rate on the lines ({e})"
                p.pop("hs_tax_rate_group_id", None)
                li = _call(link, "POST", "/crm/v3/objects/line_items", body={"properties": p})
            _associate(link, "line_items", li["id"], "quotes", quote_id)
        if tax_rate and lines:
            if tax_id:
                tax_note = f"tax as your HubSpot {('%g' % tax_rate)}% tax rate"
            elif tax_amount:
                li = _call(link, "POST", "/crm/v3/objects/line_items", body={"properties": {
                    "name": tax_label[:255], "quantity": "1", "price": str(round(tax_amount, 2))}})
                _associate(link, "line_items", li["id"], "quotes", quote_id)
                tax_note = f"tax as its own line because {tax_why}"
        if tax_note:
            made.append(tax_note)
        pub = {}
        if publish:
            try:
                pub = _publish(link, quote_id, deal_id, publish, currency)
            except HubSpotError:
                try:      # an unpublished quote is no use to anyone: don't leave it on the deal
                    _call(link, "DELETE", f"/crm/v3/objects/quotes/{quote_id}")
                except HubSpotError as e2:
                    print(f"⚠️ hubspot drop unpublished quote {quote_id}:", e2)
                raise
            made.append("published in HubSpot")
    except HubSpotError as e:
        _record(tenant_id, req["id"], dict(prev, error=str(e)[:300]),
                f"Quotation {num} wasn't put in HubSpot: {e}", actor)
        return f" HubSpot wasn't updated ({e})"
    view = {"source": "phixtra", "contact_id": contact_id, "company_id": company_id, "deal_id": deal_id,
            "lead_id": lead_id, "lead_tried": True, "quote_id": quote_id, "quotation_id": q["id"], "number": num,
            "hub_id": link.get("hub_id"), "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "draft": bool(draft), **({"sig": _draft_sig(q)} if draft or publish else {}), **{k: prev[k] for k in _KEEP if prev.get(k)}, **pub}
    _record(tenant_id, req["id"], view,
            (f"Your AI Agent made quotation {num} as a HubSpot quote on the buyer's deal and published it"
             if publish else
             f"Your AI Agent prepared quotation {num} in HubSpot as a draft quote on the buyer's deal"
             if draft else f"Quotation {num} put in HubSpot as a draft quote on the buyer's deal")
            + f" ({', '.join(made) or 'same deal'})",
            actor)
    return " It's on the buyer's deal in HubSpot."


def _account(link: dict) -> dict:
    """HubSpot account details: currencies and where the account's data is hosted."""
    try:
        return _call(link, "GET", "/account-info/v3/details")
    except HubSpotError as e:
        print(f"⚠️ hubspot account details {link.get('tenant_id')}:", e)
        return {}


def account_currencies(link: dict) -> list:
    a = _account(link)
    return [c for c in [a.get("companyCurrency")] + list(a.get("additionalCurrencies") or []) if c]


def _publish(link: dict, quote_id, deal_id, template_id: str, currency: str) -> dict:
    """Publish a quote (tested against a real HubSpot account 22 Dec 2026): template attached,
    deal in the quote's currency, hs_domain = one of the account's own domains (HubSpot's
    hs-sites address for the account's data centre) and a slug, then HubSpot makes its
    public page and its PDF a few seconds later."""
    _call(link, "PUT", f"/crm/v4/objects/quotes/{quote_id}/associations/default/quote_template/{template_id}")
    if currency:
        _call(link, "PATCH", f"/crm/v3/objects/deals/{deal_id}", body={"properties": {"deal_currency_code": currency}})
    hub = str(link.get("hub_id") or "")
    saved = (link.get("settings") or {}).get("quote_domain")
    tries = [saved] if saved else []
    for _try in (1, 2):           # a remembered address first; the account's own ones if it's refused
        if _try == 2:
            loc = _account(link).get("dataHostingLocation") or ""
            tries = [d for d in ([f"{hub}.hs-sites-{loc}.com"] if loc and loc != "na1" else []) + [f"{hub}.hs-sites.com"]
                     if d != saved]
        dom = _try_domains(link, quote_id, tries, saved)
        if dom:
            break
    else:
        raise HubSpotError("bad", "HubSpot didn't accept a web address for the quote")
    gp = {}
    for _ in range(15):           # HubSpot makes the page and the PDF a few seconds after publishing
        gp = (_call(link, "GET", f"/crm/v3/objects/quotes/{quote_id}", params={
            "properties": "hs_quote_link,hs_pdf_download_link,hs_quote_number,hs_status"}).get("properties") or {})
        if gp.get("hs_quote_link") and gp.get("hs_pdf_download_link"):
            break
        time.sleep(2)
    return {"published": True, "quote_link": gp.get("hs_quote_link") or "", "pdf_link": gp.get("hs_pdf_download_link") or "",
            "quote_number": gp.get("hs_quote_number") or ""}


def _try_domains(link: dict, quote_id, tries: list, saved) -> str:
    """Publish with the first address HubSpot accepts for this account; remembered for next time."""
    for dom in tries:
        try:
            _call(link, "PATCH", f"/crm/v3/objects/quotes/{quote_id}", body={"properties": {
                "hs_domain": dom, "hs_slug": "q-" + secrets.token_hex(8), "hs_status": "APPROVAL_NOT_NEEDED"}})
        except HubSpotError as e:
            if "hs_domain" in str(e):
                continue          # not this account's address: the next one
            raise
        if dom != saved:
            save_settings(link["tenant_id"], {"quote_domain": dom})
        return dom
    return ""


def quote_templates(link: dict, unknown=None):
    """The account's quote templates HubSpot can publish with (customizable ones).
    unknown: what to give back when HubSpot didn't answer (else an empty list)."""
    try:
        d = _call(link, "GET", "/crm/v3/objects/quote_template", params={"properties": "hs_name", "limit": 100})
    except HubSpotError as e:
        print(f"⚠️ hubspot quote templates {link.get('tenant_id')}:", e)
        return [] if unknown is None else unknown
    return [{"id": str(t["id"]), "name": (t.get("properties") or {}).get("hs_name") or f"Template {t['id']}"}
            for t in d.get("results") or []]


def template_choice(link: dict) -> dict:
    """The template list on Quotation settings and the HubSpot page: {"list", "saved", "failed"}.
    saved is "" when none is chosen, or the chosen one is no longer in HubSpot (29 Dec 2026)."""
    got = quote_templates(link, unknown=False)
    saved = str((link.get("settings") or {}).get("quote_template") or "")
    if got is False:
        return {"list": [{"id": saved, "name": "The template you chose"}] if saved else [], "saved": saved, "failed": True}
    return {"list": got, "saved": saved if any(t["id"] == saved for t in got) else "", "failed": False}


def template_missing(tenant_id: int) -> bool:
    """"Quote prepared in HubSpot" chosen, but no template: the quote can't be sent (Dashboard, 29 Dec 2026)."""
    link = active_link(tenant_id)
    return bool(link and qr.settings(tenant_id).get("draft_in") == "hubspot"
                and not (link.get("settings") or {}).get("quote_template"))


def sends_hubspot_quote(tenant_id: int) -> bool:
    """"Quote prepared in HubSpot" chosen: the buyer gets the HubSpot quote (22 Dec 2026)."""
    try:
        return qr.settings(tenant_id).get("draft_in") == "hubspot" and quotes_to_hubspot(tenant_id)
    except Exception:
        return False


def _unpublish(tenant_id: int, request_id: int, q: dict, link: dict, actor: dict) -> bool:
    """Take an out-of-date published quote off the deal. HubSpot locks a published quote until
    it is a draft again, so that comes first. False when HubSpot didn't do it."""
    with _one_at_a_time(request_id) as mine:
        prev = _hs_quote(tenant_id, request_id)
        if not mine or not prev.get("quote_id"):
            return False
        try:
            _remove_quote(link, prev["quote_id"])
        except HubSpotError as e:
            print(f"⚠️ hubspot old published quote {tenant_id}/{q['id']}:", e)
            return False
        view = {k: v for k, v in prev.items() if k not in ("published", "quote_link", "pdf_link", "quote_number", "sig")}
        _record(tenant_id, request_id, dict(view, quote_id=None, draft=False),
                f"The quotation changed, so the old HubSpot quote {prev.get('number') or q['number']} was removed", actor)
        return True


def prepare_quotation(tenant_id: int, q: dict, req: dict, actor: dict) -> tuple:
    """Before the buyer gets it: the approved quotation becomes a published HubSpot quote
    on the buyer's deal (or the one already published for this version is reused).
    (True, {"pdf", "link", "number"}) or (False, why). Nothing is sent when it fails."""
    link = active_link(tenant_id)
    if not link:
        return False, "HubSpot isn't connected, so the HubSpot quote can't be made. Connect HubSpot again under Integration. Nothing was sent."
    prev = _hs_quote(tenant_id, req["id"])
    if prev.get("published") and prev.get("quotation_id") == q["id"] and prev.get("quote_id") and prev.get("sig") != _draft_sig(q):
        # Published, not sent, then the quotation changed (26 Dec 2026): the buyer must not get the old one.
        if not _unpublish(tenant_id, req["id"], q, link, actor):
            return False, ("The quotation changed after HubSpot published it, and HubSpot didn't remove the old quote "
                           "just now. Nothing was sent. Please approve again in a minute.")
        prev = _hs_quote(tenant_id, req["id"])
    if prev.get("published") and prev.get("quotation_id") == q["id"] and prev.get("quote_id") and not prev.get("quote_link"):
        # Published, but HubSpot hadn't made its page and PDF yet: ask again, never make a second one.
        try:
            gp = (_call(link, "GET", f"/crm/v3/objects/quotes/{prev['quote_id']}", params={
                "properties": "hs_quote_link,hs_pdf_download_link,hs_quote_number"}).get("properties") or {})
        except HubSpotError as e:
            gp = {}
            print(f"⚠️ hubspot quote page {tenant_id}/{q['id']}:", e)
        if not gp.get("hs_quote_link"):
            return False, ("HubSpot is still making the quote's page and PDF. Nothing was sent. Press Approve again "
                           "in a minute.")
        prev = dict(prev, quote_link=gp.get("hs_quote_link") or "", pdf_link=gp.get("hs_pdf_download_link") or "",
                    quote_number=gp.get("hs_quote_number") or prev.get("quote_number") or "")
        conn, cur = _db()
        try:
            _save_hs(cur, req["id"], prev)
            conn.commit()
        finally:
            cur.close(); conn.close()
    if not (prev.get("published") and prev.get("quotation_id") == q["id"] and prev.get("quote_id")):
        try:
            import quote_quotes as qq
            cur_code = (qq.to_doc(tenant_id, q, qq.qd.get(tenant_id), req).get("currency") or "").upper()
        except Exception:
            cur_code = (q.get("currency") or req.get("quote_currency") or "").upper()
        have = account_currencies(link)
        if cur_code and have and cur_code not in have:
            return False, (f"This quotation is in {cur_code}, and your HubSpot only has {', '.join(have)}. Add {cur_code} "
                           "in HubSpot (Settings › Account defaults › Currency), then approve again. Nothing was sent.")
        tpl = str((link.get("settings") or {}).get("quote_template") or "")
        if not tpl:
            return False, ("Choose your HubSpot quote template under Integration › HubSpot, so HubSpot can publish "
                           "the quote. Nothing was sent.")
        push_quotation(tenant_id, q, req, actor, publish=tpl)
        prev = _hs_quote(tenant_id, req["id"])
        if not (prev.get("published") and prev.get("quotation_id") == q["id"]):
            why = (prev.get("error") or "HubSpot didn't publish the quote").rstrip(".")
            return False, f"{why}. Nothing was sent."
        if not prev.get("quote_link"):
            return False, ("HubSpot is still making the quote's page and PDF. Nothing was sent. Press Approve again "
                           "in a minute.")
    pdf = b""
    if prev.get("pdf_link"):
        try:
            r = requests.get(prev["pdf_link"], timeout=60)
            if r.status_code == 200 and r.content[:4] == b"%PDF":
                pdf = r.content
        except requests.RequestException as e:
            print(f"⚠️ hubspot quote pdf {tenant_id}/{q['id']}:", e)
    if not pdf:
        return False, "HubSpot didn't give the quote's PDF just now. Nothing was sent. Please try again."
    return True, {"pdf": pdf, "link": prev["quote_link"], "number": prev.get("quote_number") or ""}


def _hubspot_product_id(tenant_id: int, product_id: str):
    conn, cur = _db()
    try:
        cur.execute("SELECT source_ref FROM products WHERE tenant_id=%s AND id::text=%s", (tenant_id, product_id))
        r = cur.fetchone()
    except Exception:
        conn.rollback()
        r = None
    finally:
        cur.close(); conn.close()
    ref = (r or {}).get("source_ref") or ""
    return ref[len("hubspot:"):] if ref.startswith("hubspot:") else None


def _record(tenant_id: int, request_id: int, view: dict, what: str, actor: dict):
    conn, cur = _db()
    try:
        _save_hs(cur, request_id, view)
        qr._event(cur, request_id, what[:500], (actor or {}).get("label") or "")
        conn.commit()
    finally:
        cur.close(); conn.close()


def deal_url(link: dict, deal_id) -> str:
    dom = ((link.get("settings") or {}).get("ui_domain") or "app.hubspot.com")
    return f"https://{dom}/contacts/{link.get('hub_id')}/record/0-3/{deal_id}"


def on_won(tenant_id: int, request_id: int, actor: dict) -> str:
    """A quotation PhiXtra put in HubSpot was won in PhiXtra: the HubSpot deal
    moves to its pipeline's Closed won stage (mock-up: "When the buyer accepts,
    the HubSpot quote and deal are updated"). Returns a short note."""
    o = _hs_quote(tenant_id, request_id)
    if o.get("source") != "phixtra" or not o.get("deal_id"):
        return ""
    link = active_link(tenant_id)
    if not link:
        return ""
    try:
        o, pipe, stage = _place_of(tenant_id, request_id, link, o)
        won = _won_stage(link, pipe)
        if not won:
            return " The HubSpot deal wasn't moved: its pipeline has no Closed won stage."
        _call(link, "PATCH", f"/crm/v3/objects/deals/{o['deal_id']}", body={"properties": {"dealstage": won}})
    except HubSpotError as e:
        _record(tenant_id, request_id, o, f"The HubSpot deal wasn't marked Closed won: {e}", actor)
        return f" HubSpot wasn't updated ({e}): mark the deal Closed won in HubSpot."
    _record(tenant_id, request_id, _closed_view(link, o, stage, won, won_sent=True), "HubSpot deal moved to its won stage", actor)
    return " The deal is won in HubSpot too."


# ── Lost, Undo and Reopen reach the HubSpot deal too (23 Dec 2026, owner's OK) ──
# Kept on the request's hubspot_quote:
#   back_stage    the open stage the deal was in before PhiXtra closed it
#   closed_stage  the stage PhiXtra moved it to
#   ignore_closed "won" / "lost": undone in PhiXtra while the deal still says so in
#                 HubSpot. _follow_once doesn't act on it until the deal has left it.

_KEEP = ("back_stage", "closed_stage", "ignore_closed")


def _deal_place(link, deal_id) -> tuple:
    """(pipeline, stage) of the deal now."""
    p = _call(link, "GET", f"/crm/v3/objects/deals/{deal_id}", params={"properties": "pipeline,dealstage"}).get("properties") or {}
    return p.get("pipeline"), p.get("dealstage")


def _closed_view(link, o: dict, was: str, now: str, **kw) -> dict:
    won, lost = _won_stages(link)
    v = dict(o, closed_stage=now, **kw)
    if was and was not in won | lost:
        v["back_stage"] = was
    v.pop("ignore_closed", None)
    return v


def on_lost(tenant_id: int, request_id: int, reason: str, actor: dict) -> str:
    """A sent quotation is Lost in PhiXtra: its deal goes to the pipeline's Closed lost
    stage, with the reason. A deal already closed in HubSpot is left as it is."""
    o = _hs_quote(tenant_id, request_id)
    if o.get("source") != "phixtra" or not o.get("deal_id"):
        return ""
    link = active_link(tenant_id)
    if not link:
        return ""
    try:
        o, pipe, stage = _place_of(tenant_id, request_id, link, o)
        won, lost = _won_stages(link)
        if stage in lost:
            return ""
        if stage in won:
            return " The HubSpot deal wasn't moved: it is Closed won in HubSpot."
        to = next((s["id"] for p in deal_pipelines(link) if p["id"] == pipe for s in p["closed"] if not s["won"]), None)
        if not to:
            return " The HubSpot deal wasn't moved: its pipeline has no Closed lost stage."
        path = f"/crm/v3/objects/deals/{o['deal_id']}"
        try:
            _call(link, "PATCH", path, body={"properties": {"dealstage": to, "closed_lost_reason": (reason or "")[:500]}})
        except HubSpotError as e:
            if e.code != "bad":
                raise
            _call(link, "PATCH", path, body={"properties": {"dealstage": to}})   # the reason isn't essential
    except HubSpotError as e:
        _record(tenant_id, request_id, o, f"The HubSpot deal wasn't marked Closed lost: {e}", actor)
        return f" HubSpot wasn't updated ({e}): mark the deal Closed lost in HubSpot."
    _record(tenant_id, request_id, _closed_view(link, o, stage, to, lost_noted=True), "HubSpot deal moved to its lost stage", actor)
    return " The deal is lost in HubSpot too."


def hold_closed(cur, request_id: int, word: str):
    """Undo / Reopen, in the same save as the request going back to Quote sent: what
    HubSpot still says ("won" / "lost") doesn't count any more."""
    cur.execute("""UPDATE quote_requests SET hubspot_quote = hubspot_quote || jsonb_build_object('ignore_closed', %s::text)
                    WHERE id=%s AND hubspot_quote->>'deal_id' IS NOT NULL""", (word, request_id))


def on_back(tenant_id: int, request_id: int, actor: dict) -> str:
    """After Undo / Reopen: the deal goes back to the stage it was in before PhiXtra
    closed it. Never when someone has moved it in HubSpot since."""
    o = _hs_quote(tenant_id, request_id)
    if not o.get("deal_id") or not o.get("ignore_closed"):
        return ""
    ask = " The deal is still closed in HubSpot: move it back there."
    link = active_link(tenant_id)
    if not link:
        return ask if o.get("closed_stage") else ""
    try:
        o, _pipe, stage = _place_of(tenant_id, request_id, link, o)
        won, lost = _won_stages(link)
        if stage not in won | lost:
            conn, cur = _db()              # already open in HubSpot: nothing to move
            try:
                o.pop("ignore_closed", None)
                _save_hs(cur, request_id, o)
                conn.commit()
            finally:
                cur.close(); conn.close()
            return ""
        if stage != o.get("closed_stage") or not o.get("back_stage"):
            return ask
        props = {"dealstage": o["back_stage"]}
        path = f"/crm/v3/objects/deals/{o['deal_id']}"
        try:
            _call(link, "PATCH", path, body={"properties": dict(props, closed_lost_reason="") if stage in lost else props})
        except HubSpotError as e:
            if e.code != "bad" or stage not in lost:
                raise
            _call(link, "PATCH", path, body={"properties": props})
    except HubSpotError as e:
        _record(tenant_id, request_id, o, f"The HubSpot deal wasn't moved back: {e}", actor)
        return f" HubSpot wasn't updated ({e}): move the deal back there."
    for k in _KEEP + ("won_sent", "lost_noted"):
        o.pop(k, None)
    _record(tenant_id, request_id, o, "HubSpot deal moved back to its earlier stage", actor)
    return " The deal is back in its earlier stage in HubSpot too."


def recent_products(tenant_id: int, n: int = 5) -> list:
    conn, cur = _db()
    try:
        cur.execute("""SELECT name, price, currency, price_on_request, attributes FROM products
                        WHERE tenant_id=%s AND is_active AND source_ref LIKE 'hubspot:%%' ORDER BY lower(name) LIMIT %s""",
                    (int(tenant_id), n))
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        cur.close(); conn.close()
    for r in rows:
        try:
            r["sku"] = json.loads(r["attributes"] or "{}").get("hubspot_sku") or ""      # attributes: its prices by quantity
        except (TypeError, ValueError):
            r["sku"] = ""
    return rows


def quotes_this_month(tenant_id: int) -> dict:
    """How many PhiXtra quotations went into HubSpot this month, and the last one."""
    conn, cur = _db()
    try:
        cur.execute("""SELECT r.ref_no, r.buyer_company, r.buyer_name, r.hubspot_quote->>'number' AS number,
                              (r.hubspot_quote->>'at')::timestamptz AS at
                         FROM quote_requests r
                        WHERE r.tenant_id=%s AND r.hubspot_quote->>'source'='phixtra' AND r.hubspot_quote ? 'quote_id'
                          AND (r.hubspot_quote->>'at')::timestamptz >= date_trunc('month', NOW())
                        ORDER BY at DESC""", (int(tenant_id),))
        rows = cur.fetchall()
    except Exception:
        conn.rollback()
        rows = []
    finally:
        cur.close(); conn.close()
    return {"count": len(rows), "last": dict(rows[0]) if rows else None}


# ── quotes made in HubSpot → PhiXtra follows them ───────────────────────────

def follows_own_quotes(tenant_id: int) -> bool:
    try:
        s = qr.settings(tenant_id)
    except Exception:
        return False
    return s.get("maker") == "own" and s.get("software") == "hubspot" and active_link(tenant_id) is not None


def _find_quote(link, number: str):
    number = (number or "").strip()
    props = ["hs_title", "hs_quote_number", "hs_quote_amount", "hs_currency", "hs_status", "hs_expiration_date"]
    for prop in ("hs_quote_number", "hs_title"):
        try:
            got = _search(link, "quotes", prop, number, props)
        except HubSpotError as e:
            if e.code != "bad":
                raise
            got = []
        if got:
            return got[0]
    return None


def _deal_of_quote(link, quote_id):
    d = _call(link, "GET", f"/crm/v4/objects/quotes/{quote_id}/associations/deals")
    res = d.get("results") or []
    return str(res[0].get("toObjectId")) if res else None


def link_own_quote(tenant_id: int, request_id: int, number: str, value, actor: dict) -> tuple:
    """Quote sent, quote made in HubSpot: find it by number. (ok, view, note)."""
    link = active_link(tenant_id)
    if not link:
        return False, None, "HubSpot isn't connected. Connect it again under Settings › Integrations."
    try:
        hq = _find_quote(link, number)
        if not hq:
            return False, None, f"Quote {number} wasn't found in your HubSpot. Check the number. Nothing was saved."
        deal_id = _deal_of_quote(link, hq["id"])
    except HubSpotError as e:
        return False, None, str(e) + " Nothing was saved."
    pr = hq.get("properties") or {}
    view = {"source": "hubspot", "quote_id": hq["id"], "number": number.strip(), "title": pr.get("hs_title") or "",
            "amount": pr.get("hs_quote_amount"), "deal_id": deal_id, "hub_id": link.get("hub_id"),
            "by": (actor or {}).get("label") or "", "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    note = "" if deal_id else " This quote has no deal in HubSpot, so PhiXtra can't see when it's won."
    return True, view, note


_stage_cache = {}


def _won_stages(link) -> tuple:
    """(won stage ids, lost stage ids) across the account's deal pipelines, kept 10 minutes."""
    key = link["tenant_id"]
    hit = _stage_cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1], hit[2]
    d = _call(link, "GET", "/crm/v3/pipelines/deals")
    won, lost = set(), set()
    for p in d.get("results") or []:
        for s in p.get("stages") or []:
            m = s.get("metadata") or {}
            if str(m.get("isClosed")).lower() == "true":
                (won if float(m.get("probability") or 0) >= 1 else lost).add(s["id"])
    _stage_cache[key] = (time.time() + 600, won, lost)
    return won, lost


def _follow_once():
    conn, cur = _db(system=True)
    try:
        # Also the ones HubSpot itself closed as Lost in the last 30 days, in case the
        # deal is opened again there (23 Dec 2026).
        cur.execute("""SELECT r.id, r.tenant_id, r.status, r.hubspot_quote FROM quote_requests r
                         JOIN connections l ON l.tenant_id = r.tenant_id AND l.status = 'active' AND l.provider = 'hubspot'
                        WHERE (r.status = 'quote_sent' OR (r.status = 'lost' AND r.closed_by = 'HubSpot'
                                                           AND r.closed_at > NOW() - INTERVAL '30 days'))
                          AND r.hubspot_quote->>'source' IN ('hubspot', 'phixtra')
                          AND r.hubspot_quote->>'deal_id' IS NOT NULL""")
        rows = cur.fetchall()
    finally:
        cur.close(); conn.close()
    for r in rows:
        try:
            link = active_link(r["tenant_id"])
            if not link:
                continue
            o = dict(r["hubspot_quote"])
            ask = lambda: _call(link, "GET", f"/crm/v3/objects/deals/{o['deal_id']}",       # noqa: E731
                                params={"properties": "dealstage,closed_lost_reason"})
            try:
                deal = ask()
                now = str(deal.get("id") or o["deal_id"])
            except HubSpotError as e:
                if e.code != "missing" or o.get("deal_gone"):
                    raise
                now = _merged_into(link, o)      # looked for once; deleted ones aren't searched every round
                if not now:
                    _keep(r["tenant_id"], r["id"], o, deal_gone=True)
                    raise
            if now != str(o["deal_id"]):
                o = _merge_noted(r["tenant_id"], r["id"], o, now)
                deal = ask()
            stage = (deal.get("properties") or {}).get("dealstage")
            won, lost = _won_stages(link)
            who = {"key": "hubspot", "label": "HubSpot"}
            if r["status"] == "lost":
                if stage and stage not in lost:      # opened again (or won) in HubSpot
                    from team_performance import tz_for
                    qr.reopen(r["tenant_id"], r["id"], who, tz_for(r["tenant_id"]), qr.settings(r["tenant_id"]))
                continue                             # a Won is read on the next round
            held = o.get("ignore_closed")
            if held and stage in (won if held == "won" else lost):
                continue              # undone in PhiXtra: HubSpot still says so (23 Dec 2026)
            if held:                  # the deal has left that stage: follow it again
                o.pop("ignore_closed")
                c3, k3 = _db()
                try:
                    k3.execute("UPDATE quote_requests SET hubspot_quote = hubspot_quote - 'ignore_closed' WHERE id=%s", (r["id"],))
                    c3.commit()
                finally:
                    k3.close(); c3.close()
            if stage in won:
                ok, msg, won_lead = qr.mark_won(r["tenant_id"], r["id"], None, {"key": "hubspot", "label": "HubSpot"},
                                                f"Deal Closed won in HubSpot (quote {o.get('number')})",
                                                heard={"words": "The deal was set to Closed won in HubSpot"})
                if ok and won_lead:
                    try:
                        from portal_routes import _on_lead_won, _stamp_campaign_converted
                        _stamp_campaign_converted(won_lead)
                        _on_lead_won(r["tenant_id"], won_lead)
                    except Exception as e:
                        print("⚠️ hubspot won hooks:", e)
            elif stage in lost:                      # nobody has to mark it in both places
                why = " ".join(((deal.get("properties") or {}).get("closed_lost_reason") or "").split())[:250]
                qr.close(r["tenant_id"], r["id"], why or "Closed lost in HubSpot", who)
        except Exception as e:
            print(f"⚠️ hubspot follow {r['id']}:", e)


def _loop():
    time.sleep(50)
    while True:
        lock_conn = None
        try:
            ensure_tables()
            lock_conn = get_db_connection()
            lock_conn.autocommit = True
            lc = lock_conn.cursor()
            lc.execute("SELECT pg_try_advisory_lock(80301050)")
            if lc.fetchone()[0]:
                try:
                    if configured():
                        _follow_once()
                finally:
                    lc.execute("SELECT pg_advisory_unlock(80301050)")
        except Exception as e:
            print("⚠️ hubspot loop:", e)
        finally:
            if lock_conn:
                try:
                    lock_conn.close()
                except Exception:
                    pass
        time.sleep(LOOP_SECONDS)


def start():
    if not getattr(threading, "_phixtra_hubspot_started", False):
        threading._phixtra_hubspot_started = True  # type: ignore[attr-defined]
        threading.Thread(target=_loop, daemon=True).start()
        import hubspot_mirror
        hubspot_mirror.start()
