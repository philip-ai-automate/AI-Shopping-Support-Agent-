"""
bc_link.py — Microsoft Dynamics 365 Business Central integration (21 Dec 2026).
Routes: bc_routes.py. Page: templates/portal/businesscentral.html.

Approved by the owner 21 Dec 2026 (mock-up 3HKYFMLMfNgchTC2pQfDCi), built in the
HubSpot layout and working like Xero (Business Central is an ERP):
  · Connect once for the whole business with a Microsoft work account (PhiXtra's
    Microsoft Entra app, the same one as Outlook and Bookings; the business's
    Microsoft admin approves it once). Then choose environment + company.
  · "Are your products and prices in Business Central?" Yes → every BC item is a
    product (unit price, category, stock, picture), read again every 5 minutes,
    plus Sync products now with a bar. Other products are switched off and kept
    (product_hold), one connected app's products at a time.
  · "Where do you make your quotes?"
      In PhiXtra → when the quotation is sent it goes into BC as a sales quote for
        the buyer's customer (found by email or name, or made new). BC works out
        the tax from its own setup. "Which quote PDF does the buyer get?": BC's
        quote PDF (the sales quote is made first and its PDF sent) or PhiXtra's
        (the sales quote is made after sending).
      In Business Central → the salesperson types the BC quote number at Quote
        sent; PhiXtra follows it and marks the request Won when the quote is
        Accepted or becomes an order.
  · When the buyer says yes and the salesperson confirms (or presses Won), the
    BC sales quote straight away becomes a sales order (Make order), which BC
    leaves unreleased: nothing is released until the team approves it in BC.
  · Lines that aren't BC items (delivery, other charges) use the G/L account
    chosen in "Account for other lines".
  · PhiXtra only creates customers, sales quotes and orders; it never deletes
    anything in Business Central.

API: Business Central API v2.0 (learn.microsoft.com), delegated scope
Financials.ReadWrite.All. Settings in .env: MS_CLIENT_ID, MS_CLIENT_SECRET
(shared with outlook_mail.py).
"""
import base64
import hashlib
import json
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote as _urlq, urlencode

import psycopg2.extras
import requests

import data_crypto
import outlook_mail as M
import quote_requests as qr
from db import get_db_connection

API = "https://api.businesscentral.dynamics.com"
SCOPES = "openid email profile offline_access https://api.businesscentral.dynamics.com/Financials.ReadWrite.All"
TIMEOUT = 30
ITEMS_EVERY = timedelta(minutes=5)
LOOP_SECONDS = 120
PREFIX = "bc:"
SOFTWARE_KEY = "businesscentral"
LOCK_LOOP, LOCK_SYNC = 80301060, 80301061


class BCError(Exception):
    """code: reconnect · consent · config · temporary · permission · missing · bad."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def configured() -> bool:
    return M.configured() and not M.secret_expired()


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
        cur.execute("SET lock_timeout = '5s'")
        cur.execute("""CREATE TABLE IF NOT EXISTS bc_links (
                           tenant_id     INTEGER PRIMARY KEY,
                           aad_tenant    VARCHAR(64),
                           ms_user       VARCHAR(200),
                           access_enc    TEXT,
                           refresh_enc   TEXT,
                           expires_at    TIMESTAMPTZ,
                           status        VARCHAR(20) NOT NULL DEFAULT 'active',
                           last_error    TEXT,
                           settings      JSONB NOT NULL DEFAULT '{}'::jsonb,
                           connected_by  VARCHAR(200),
                           connected_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        conn.commit()
        qr.ensure_tables()
        cur.execute("SET lock_timeout = '5s'")
        cur.execute("ALTER TABLE quote_requests ADD COLUMN IF NOT EXISTS bc_quote JSONB")
        conn.commit()
        _ready = True
    except Exception as e:
        conn.rollback()
        print("⚠️ bc tables:", e)
    finally:
        cur.close(); conn.close()


# ── sign-in (PhiXtra's Microsoft Entra app, shared callback in mailbox_routes) ──

def auth_url(state: str) -> str:
    return M.auth_url(state, SCOPES)


def admin_consent_url() -> str:
    """Link the business's Microsoft admin opens once to approve PhiXtra."""
    return f"{M.AUTHORITY}/v2.0/adminconsent?" + urlencode({
        "client_id": M.client_id(), "redirect_uri": M.REDIRECT_URI, "state": "adminconsent",
        "scope": "https://api.businesscentral.dynamics.com/Financials.ReadWrite.All offline_access"})


def _as_bc(e: "M.GraphError") -> BCError:
    return BCError(e.code, str(e).replace("Connect the mailbox again", "Connect Business Central again"))


def exchange_code(code: str) -> dict:
    try:
        return M.exchange_code(code, SCOPES)
    except M.GraphError as e:
        raise _as_bc(e)


def who_signed_in(tok: dict) -> dict:
    """name, email and Microsoft tenant id from the sign-in's id_token (shown only)."""
    try:
        part = (tok.get("id_token") or "").split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except Exception:
        claims = {}
    return {"name": claims.get("name") or "", "email": claims.get("preferred_username") or claims.get("email") or "",
            "tid": claims.get("tid") or ""}


def save_link(tenant_id: int, tok: dict, by_label: str):
    ensure_tables()
    who = who_signed_in(tok)
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO bc_links (tenant_id, aad_tenant, ms_user, access_enc, refresh_enc, expires_at,
                              status, last_error, connected_by, connected_at, updated_at)
                       VALUES (%s,%s,%s,%s,%s,%s,'active',NULL,%s,NOW(),NOW())
                       ON CONFLICT (tenant_id) DO UPDATE SET ms_user=EXCLUDED.ms_user, access_enc=EXCLUDED.access_enc,
                              refresh_enc=EXCLUDED.refresh_enc, expires_at=EXCLUDED.expires_at, status='active',
                              last_error=NULL, connected_by=EXCLUDED.connected_by, connected_at=NOW(), updated_at=NOW(),
                              settings = CASE WHEN bc_links.aad_tenant IS DISTINCT FROM EXCLUDED.aad_tenant
                                              THEN '{}'::jsonb ELSE bc_links.settings END,
                              aad_tenant=EXCLUDED.aad_tenant""",
                    (int(tenant_id), who["tid"][:64], (who["email"] or who["name"])[:200],
                     data_crypto.enc(tok["access_token"]), data_crypto.enc(tok.get("refresh_token") or ""),
                     tok["expires_at"], (by_label or "")[:200]))
        conn.commit()
    finally:
        cur.close(); conn.close()


def link_for(tenant_id: int):
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM bc_links WHERE tenant_id=%s", (int(tenant_id),))
        return cur.fetchone()
    finally:
        cur.close(); conn.close()


def active_link(tenant_id: int):
    """Connected AND a company chosen (nothing works before that)."""
    link = link_for(tenant_id)
    return link if link and link["status"] == "active" and (link.get("settings") or {}).get("company_id") else None


def save_settings(tenant_id: int, s: dict):
    conn, cur = _db()
    try:
        cur.execute("UPDATE bc_links SET settings = settings || %s, updated_at=NOW() WHERE tenant_id=%s",
                    (psycopg2.extras.Json(s), int(tenant_id)))
        conn.commit()
    finally:
        cur.close(); conn.close()


def _mark(tenant_id: int, status: str, err: str = None):
    conn, cur = _db()
    try:
        cur.execute("UPDATE bc_links SET status=%s, last_error=%s, updated_at=NOW() WHERE tenant_id=%s",
                    (status, (err or "")[:500] or None, int(tenant_id)))
        conn.commit()
    finally:
        cur.close(); conn.close()


def disconnect(tenant_id: int):
    """PhiXtra forgets the sign-in. Customers, quotes and orders in BC stay there."""
    link = link_for(tenant_id)
    if not link:
        return
    conn, cur = _db()
    try:
        cur.execute("""UPDATE bc_links SET status='disconnected', access_enc=NULL, refresh_enc=NULL, updated_at=NOW(),
                              settings = COALESCE(settings, '{}'::jsonb) - 'items_synced_at' - 'items_count' - 'sync'
                        WHERE tenant_id=%s""", (int(tenant_id),))
        conn.commit()
    finally:
        cur.close(); conn.close()
    if (link.get("settings") or {}).get("products_from") == "bc":
        try:
            remove_items(tenant_id)
        except Exception as e:
            print("⚠️ bc disconnect items:", e)
        try:
            import product_hold
            product_hold.release(tenant_id)
        except Exception as e:
            print("⚠️ bc disconnect kept products:", e)


# ── calls ───────────────────────────────────────────────────────────────────

_refresh_lock = threading.Lock()


def _access(link: dict) -> str:
    if link.get("expires_at") and link["expires_at"] > datetime.now(timezone.utc) + timedelta(seconds=60):
        return data_crypto.dec(link["access_enc"] or "")
    with _refresh_lock:
        fresh = link_for(link["tenant_id"])
        if fresh and fresh.get("expires_at") and fresh["expires_at"] > datetime.now(timezone.utc) + timedelta(seconds=60):
            return data_crypto.dec(fresh["access_enc"] or "")
        try:
            tok = M.refresh(data_crypto.dec((fresh or {}).get("refresh_enc") or ""), SCOPES)
        except M.GraphError as e:
            if e.code in ("reconnect", "consent"):
                _mark(link["tenant_id"], "reconnect", str(e))
            raise _as_bc(e)
        conn, cur = _db()
        try:
            cur.execute("""UPDATE bc_links SET access_enc=%s, refresh_enc=COALESCE(NULLIF(%s,''), refresh_enc),
                                  expires_at=%s, status='active', last_error=NULL, updated_at=NOW() WHERE tenant_id=%s""",
                        (data_crypto.enc(tok["access_token"]),
                         data_crypto.enc(tok["refresh_token"]) if tok.get("refresh_token") else "",
                         tok["expires_at"], link["tenant_id"]))
            conn.commit()
        finally:
            cur.close(); conn.close()
        return tok["access_token"]


def _raw(link: dict, method: str, url: str, params: dict = None, body=None, accept="application/json",
         etag: str = None) -> requests.Response:
    access = _access(link)
    if not access:
        raise BCError("config", "PhiXtra couldn't read its Business Central sign-in. Please connect Business Central again.")
    headers = {"Authorization": f"Bearer {access}", "Accept": accept}
    if etag:
        headers["If-Match"] = etag
    try:
        r = requests.request(method, url, params=params, json=body, timeout=TIMEOUT, headers=headers)
    except requests.RequestException:
        raise BCError("temporary", "Business Central didn't answer. Please try again in a minute.")
    if r.status_code == 401:
        _mark(link["tenant_id"], "reconnect", "Business Central access was removed")
        raise BCError("reconnect", "PhiXtra no longer has access to your Business Central. Please connect Business Central again.")
    if r.status_code == 403:
        raise BCError("permission", "Your Business Central sign-in isn't allowed to do this. Ask your Business Central "
                                    "admin for access to items, customers and sales quotes.")
    if r.status_code == 429:
        raise BCError("temporary", "Business Central is busy (too many requests). Please try again in a minute.")
    if r.status_code == 404:
        raise BCError("missing", "Not found in Business Central.")
    if r.status_code in (400, 409, 412, 422):
        try:
            msg = ((r.json().get("error") or {}).get("message") or "")
        except ValueError:
            msg = ""
        raise BCError("bad", "Business Central didn't accept it: " + (msg or "invalid data")[:300])
    if r.status_code >= 300:
        raise BCError("temporary", f"Business Central answered with an error ({r.status_code}). Please try again.")
    return r


def _env(link) -> str:
    return (link.get("settings") or {}).get("environment") or "Production"


def _base(link, env: str = None) -> str:
    return f"{API}/v2.0/{_urlq(env or _env(link), safe='')}/api/v2.0"


def _co(link) -> str:
    return _base(link) + f"/companies({(link.get('settings') or {}).get('company_id')})"


def _call(link, method: str, path: str, params: dict = None, body=None, etag: str = None) -> dict:
    r = _raw(link, method, path if path.startswith("http") else _co(link) + path, params, body, etag=etag)
    return r.json() if r.content and r.headers.get("content-type", "").startswith("application/json") else {}


def _all(link, path: str, params: dict = None, pages: int = 50, on_page=None) -> list:
    out, url, p = [], (path if path.startswith("http") else _co(link) + path), params
    for _ in range(pages):
        d = _call(link, "GET", url, params=p)
        out += d.get("value") or []
        if on_page:
            on_page(len(out))
        url, p = d.get("@odata.nextLink"), None
        if not url:
            break
    return out


def _q(v: str) -> str:
    """A value inside an OData filter string."""
    return "'" + (v or "").replace("'", "''") + "'"


def environments(link) -> list:
    """Names of the BC environments the person can open. Production first."""
    names = []
    try:
        d = _call(link, "GET", f"{API}/environments/v1.1")
        names = [e.get("name") for e in d.get("value") or [] if e.get("name")]
    except BCError as e:
        print("⚠️ bc environments:", e)
    if not names:
        names = ["Production", "Sandbox"]
    return sorted(set(names), key=lambda n: (n.lower() != "production", n.lower()))


def companies(link, env: str = None) -> list:
    """[{id, name}] in an environment."""
    d = _call(link, "GET", _base(link, env) + "/companies")
    return [{"id": c["id"], "name": c.get("displayName") or c.get("name") or c["id"]} for c in d.get("value") or []]


def company_currency(link) -> str:
    """The company's own currency (LCY), from Company information."""
    try:
        d = _call(link, "GET", "/companyInformation")
        row = (d.get("value") or [d])[0]
        return (row.get("currencyCode") or "").upper()
    except BCError as e:
        print("⚠️ bc company currency:", e)
        return ""


def accounts(link) -> list:
    """G/L accounts a sales line can use: posting, direct posting, not blocked. Income first."""
    rows = _all(link, "/accounts")
    out = [{"number": a.get("number") or "", "name": a.get("displayName") or "", "category": a.get("category") or ""}
           for a in rows if a.get("accountType") == "Posting" and not a.get("blocked")
           and a.get("directPosting") is not False]
    out.sort(key=lambda a: (a["category"] != "Income", a["number"]))
    return out


def open_url(link) -> str:
    s = link.get("settings") or {}
    if not link.get("aad_tenant"):
        return "https://businesscentral.dynamics.com/"
    url = f"https://businesscentral.dynamics.com/{link['aad_tenant']}/{_urlq(_env(link), safe='')}"
    return url + (("?company=" + _urlq(s["company_name"], safe="")) if s.get("company_name") else "")


# ── products: Business Central items ────────────────────────────────────────

def products_in_bc(tenant_id: int) -> bool:
    link = active_link(tenant_id)
    return bool(link and (link.get("settings") or {}).get("products_from") == "bc")


def _item_row(it: dict, lcy: str) -> dict:
    price = it.get("unitPrice")
    no_price = price in (None, "") or float(price or 0) == 0
    number = (it.get("number") or "").strip()
    stock = it.get("inventory")
    service = it.get("type") == "Service"
    return {
        "name": ((it.get("displayName") or "").strip() or number or "Item")[:255],
        "description": ((f"Item no.: {number}\n" if number else "") + (it.get("displayName2") or "")).strip(),
        "price": round(float(price), 4) if not no_price else 0,
        "price_on_request": no_price,
        "currency": lcy or None,
        "is_active": not it.get("blocked"),
        "category": (it.get("itemCategoryCode") or "")[:100] or None,
        "stock_quantity": int(float(stock)) if (stock is not None and it.get("type") == "Inventory") else 0,
        "is_service": service,
    }


SYNC_RUNNING = ("starting", "reading", "saving", "learning")


def _sync_set(tenant_id: int, **kw):
    conn, cur = _db()
    try:
        cur.execute("""UPDATE bc_links SET settings = jsonb_set(settings, '{sync}',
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
        try:
            if (datetime.now(timezone.utc) - datetime.fromisoformat(st.get("started_at"))).total_seconds() > 1800:
                st.update(stage="error", error="The sync stopped before it finished. Please press Sync products now again.")
        except Exception:
            pass
    return st


def start_sync(tenant_id: int) -> bool:
    tenant_id = int(tenant_id)
    if not products_in_bc(tenant_id) or sync_status(tenant_id).get("stage") in SYNC_RUNNING:
        return False
    _sync_set(tenant_id, stage="starting", read=0, total=None, saved=0, started_at=_now_iso(),
              finished_at=None, result=None, error=None)

    def run():
        try:
            for _ in range(24):
                got = sync_items(tenant_id, progress=True)
                if not got.get("busy"):
                    break
                time.sleep(5)
            else:
                raise BCError("temporary", "PhiXtra was busy reading your Business Central items. Please try again in a minute.")
            if got.get("skipped"):
                _sync_set(tenant_id, stage="error", finished_at=_now_iso(),
                          error="Business Central items are switched off in your Business Central settings.")
        except BCError as e:
            _sync_set(tenant_id, stage="error", finished_at=_now_iso(), error=str(e))
            _read_problem(tenant_id, e)
        except Exception as e:
            print(f"⚠️ bc sync {tenant_id}:", e)
            _read_problem(tenant_id, e)
            _sync_set(tenant_id, stage="error", finished_at=_now_iso(),
                      error="Something went wrong while syncing. Please try again; if it happens again, tell PhiXtra support.")
    threading.Thread(target=run, daemon=True).start()
    return True


def _picture(link, tenant_id: int, item_id: str):
    """The item's picture saved on PhiXtra's disk (BC pictures need a sign-in to open).
    Returns its link, or None when the item has no picture."""
    import product_photos as PP
    try:
        pic = _call(link, "GET", f"/items({item_id})/picture")
        if not pic or not int(pic.get("width") or 0):
            return None
        src = pic.get("pictureContent@odata.mediaReadLink") or (_co(link) + f"/items({item_id})/picture/pictureContent")
        r = _raw(link, "GET", src, accept="*/*")
        big, thumb, _w, _h = PP._shrink(r.content)
    except (BCError, ValueError) as e:
        print(f"⚠️ bc picture {item_id}:", e)
        return None
    fid = hashlib.md5(f"bc:{tenant_id}:{item_id}".encode()).hexdigest()
    folder = os.path.join(PP.MEDIA_DIR, str(int(tenant_id)))
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, f"{fid}.jpg"), "wb") as f:
        f.write(big)
    with open(os.path.join(folder, f"{fid}_t.jpg"), "wb") as f:
        f.write(thumb)
    return f"{PP.BASE_URL}{PP.MEDIA_URL}/{int(tenant_id)}/{fid}.jpg"


def sync_items(tenant_id: int, progress: bool = False) -> dict:
    """Read the business's BC items into its products."""
    tenant_id = int(tenant_id)
    if not products_in_bc(tenant_id):
        return {"skipped": True}
    link = active_link(tenant_id)
    s = link.get("settings") or {}
    lcy = (s.get("lcy") or "").upper()
    if progress:
        _sync_set(tenant_id, stage="reading", read=0, total=None)
    items = [i for i in _all(link, "/items", on_page=(lambda n: _sync_set(tenant_id, read=n)) if progress else None)
             if i.get("id")]
    if progress:
        _sync_set(tenant_id, stage="saving", read=len(items), total=len(items), saved=0)
    conn, cur = _db()
    try:
        cur.execute("SELECT pg_try_advisory_xact_lock(%s, %s) AS ok", (LOCK_SYNC, tenant_id))
        if not cur.fetchone()["ok"]:
            conn.rollback()
            return {"skipped": True, "busy": True}
        cur.execute("""SELECT id::text AS id, source_ref, name, description, price, price_on_request, currency, is_active,
                              category, stock_quantity, is_service, image_url, attributes
                         FROM products WHERE tenant_id=%s AND source_ref LIKE 'bc:%%'""", (tenant_id,))
        have = {r["source_ref"]: r for r in cur.fetchall()}
        added = changed = 0
        seen = set()
        for n, it in enumerate(items, 1):
            if progress and n % 20 == 0:
                _sync_set(tenant_id, saved=n)
            ref = PREFIX + str(it["id"])
            seen.add(ref)
            want = _item_row(it, lcy)
            old = have.get(ref)
            try:
                old_attrs = json.loads((old or {}).get("attributes") or "{}")
            except (TypeError, ValueError):
                old_attrs = {}
            modified = it.get("lastModifiedDateTime") or ""
            want["image_url"] = (old or {}).get("image_url")
            if not old or old_attrs.get("bc_modified") != modified:
                want["image_url"] = _picture(link, tenant_id, it["id"]) or None
            want["attributes"] = json.dumps({"bc_number": it.get("number") or "", "bc_modified": modified,
                                             "bc_unit": it.get("baseUnitOfMeasureCode") or "",
                                             "bc_counted": it.get("type") == "Inventory"}, sort_keys=True)
            cols = list(want.keys())
            if not old:
                cur.execute(f"""INSERT INTO products (tenant_id, {', '.join(cols)}, source_ref)
                                VALUES (%s, {', '.join(['%s'] * len(cols))}, %s)""",
                            [tenant_id] + [want[c] for c in cols] + [ref])
                added += 1
            elif any((float(old[k] or 0) != float(v or 0)) if k == "price" else (old[k] != v) for k, v in want.items()):
                cur.execute(f"""UPDATE products SET {', '.join(c + '=%s' for c in cols)}, updated_at=NOW()
                                 WHERE id::text=%s""", [want[c] for c in cols] + [old["id"]])
                changed += 1
        gone = [r["id"] for ref, r in have.items() if ref not in seen and r["is_active"]]
        if gone:
            # Deleted in BC: off the AI, kept so a quote that used it still makes sense.
            cur.execute("UPDATE products SET is_active=FALSE, updated_at=NOW() WHERE id::text = ANY(%s)", (gone,))
        cur.execute("UPDATE bc_links SET settings = settings || %s WHERE tenant_id=%s",
                    (psycopg2.extras.Json({"items_synced_at": _now_iso(), "items_count": len(items)}), tenant_id))
        conn.commit()
    finally:
        cur.close(); conn.close()
    if progress:
        _sync_set(tenant_id, stage="learning", saved=len(items))
    try:
        import own_products_ai
        own_products_ai.sync(tenant_id)
    except Exception as e:
        print(f"⚠️ bc products → AI {tenant_id}:", e)
    res = {"added": added, "changed": changed, "removed": len(gone), "total": len(items)}
    if progress:
        _sync_set(tenant_id, stage="done", finished_at=_now_iso(), result=res, error=None)
    return res


def remove_items(tenant_id: int) -> int:
    """No longer using BC for products: the BC copies go."""
    conn, cur = _db()
    try:
        cur.execute("DELETE FROM products WHERE tenant_id=%s AND source_ref LIKE 'bc:%%'", (int(tenant_id),))
        n = cur.rowcount
        conn.commit()
    finally:
        cur.close(); conn.close()
    try:
        import own_products_ai
        own_products_ai.sync(int(tenant_id))
    except Exception as e:
        print(f"⚠️ bc products removed → AI {tenant_id}:", e)
    return n


def stop_products(tenant_id: int):
    """Another connected app (Xero, HubSpot) became the product source: BC's stop."""
    link = link_for(tenant_id)
    if link and (link.get("settings") or {}).get("products_from") == "bc":
        save_settings(tenant_id, {"products_from": ""})
        remove_items(tenant_id)


def recent_count(tenant_id: int) -> int:
    conn, cur = _db()
    try:
        cur.execute("SELECT COUNT(*) AS n FROM products WHERE tenant_id=%s AND is_active AND source_ref LIKE 'bc:%%'",
                    (int(tenant_id),))
        return int(cur.fetchone()["n"])
    finally:
        cur.close(); conn.close()


# ── quotes made in PhiXtra → BC sales quote ─────────────────────────────────

def quotes_to_bc(tenant_id: int) -> bool:
    try:
        return qr.settings(tenant_id).get("maker") == "phixtra" and active_link(tenant_id) is not None
    except Exception:
        return False


def bc_pdf(tenant_id: int) -> bool:
    """The buyer gets BC's quote PDF (chosen in settings)."""
    link = active_link(tenant_id)
    return bool(link and quotes_to_bc(tenant_id) and (link.get("settings") or {}).get("pdf") == "bc")


def _bc_quote(tenant_id: int, request_id: int) -> dict:
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT bc_quote FROM quote_requests WHERE id=%s AND tenant_id=%s", (request_id, tenant_id))
        r = cur.fetchone()
    finally:
        cur.close(); conn.close()
    return dict(r["bc_quote"]) if r and r.get("bc_quote") else {}


def _record(tenant_id: int, request_id: int, view: dict, what: str, actor: dict):
    conn, cur = _db()
    try:
        cur.execute("UPDATE quote_requests SET bc_quote=%s WHERE id=%s", (psycopg2.extras.Json(view), request_id))
        if what:
            qr._event(cur, request_id, what[:500], (actor or {}).get("label") or "")
        conn.commit()
    finally:
        cur.close(); conn.close()


def _find_or_add_customer(link, req: dict) -> tuple:
    email = (req.get("buyer_email") or "").strip().lower()
    name = (req.get("buyer_company") or req.get("buyer_name") or "").strip()
    if email:
        got = _call(link, "GET", "/customers", params={"$filter": f"email eq {_q(email)}", "$top": 5}).get("value") or []
        if got:
            return got[0]["id"], "found by email"
    if name:
        got = _call(link, "GET", "/customers", params={"$filter": f"displayName eq {_q(name[:100])}", "$top": 5}).get("value") or []
        if got:
            return got[0]["id"], "found by name"
    body = {k: v for k, v in {"displayName": (name or email or "Buyer")[:100], "email": email[:80],
                               "phoneNumber": (req.get("buyer_phone") or "").strip()[:30]}.items() if v}
    c = _call(link, "POST", "/customers", body=body)
    return c["id"], "added"


def _item_id(tenant_id: int, product_id: str):
    conn, cur = _db()
    try:
        cur.execute("SELECT source_ref FROM products WHERE tenant_id=%s AND id::text=%s", (tenant_id, str(product_id)))
        r = cur.fetchone()
    except Exception:
        conn.rollback()
        r = None
    finally:
        cur.close(); conn.close()
    ref = (r or {}).get("source_ref") or ""
    return ref[len(PREFIX):] if ref.startswith(PREFIX) else None


def _number(q: dict) -> str:
    return q["number"] + (f" v{q['version']}" if (q.get("version") or 1) > 1 else "")


def _make_quote(tenant_id: int, q: dict, req: dict, link: dict) -> dict:
    """The PhiXtra quotation as a BC sales quote with its lines. Returns the view."""
    import quote_quotes as qq
    d = q.get("data") or {}
    s = link.get("settings") or {}
    acct = (s.get("account_number") or "").strip()
    num = _number(q)
    lines = []
    for ln in d.get("lines") or []:
        if ln.get("price") is None or not ln.get("qty") or ln.get("option") == "B":
            continue
        desc = ((ln.get("name") or "Item") + (f" ({ln['code']})" if ln.get("code") else ""))
        item = _item_id(tenant_id, ln.get("product_id")) if ln.get("product_id") else None
        li = {"quantity": float(ln["qty"]), "unitPrice": round(float(ln["price"]), 4)}
        if item:
            li.update(lineType="Item", itemId=item)
        else:
            li.update(lineType="Account", lineObjectNumber=acct, description=desc[:100])
        if float(ln.get("disc") or 0):
            li["discountPercent"] = round(float(ln["disc"]), 2)
        lines.append(li)
    for c in d.get("charges") or []:
        if float(c.get("price") or 0):
            lines.append({"lineType": "Account", "lineObjectNumber": acct, "description": (c.get("name") or "Charge")[:100],
                          "quantity": float(c.get("qty") or 1), "unitPrice": round(float(c["price"]), 4)})
    if not lines:
        raise BCError("bad", "The quotation has no priced lines to put in Business Central.")
    if any(li["lineType"] == "Account" for li in lines) and not acct:
        raise BCError("config", "Choose the Account for other lines in your Business Central settings first "
                                "(some lines aren't Business Central items).")
    try:
        expect = float(qq.to_doc(tenant_id, q, qq.qd.get(tenant_id), req)["total"])
    except Exception as e:
        print("⚠️ bc expected total:", e)
        expect = None
    customer_id, how = _find_or_add_customer(link, req)
    body = {"customerId": customer_id, "externalDocumentNumber": num[:35], "documentDate": date.today().isoformat()}
    if d.get("valid_until"):
        body["validUntilDate"] = d["valid_until"][:10]
    cur_code = (q.get("currency") or req.get("quote_currency") or "").upper()
    if cur_code and cur_code != (s.get("lcy") or "").upper():
        body["currencyCode"] = cur_code
    bq = _call(link, "POST", "/salesQuotes", body=body)
    for li in lines:
        _call(link, "POST", f"/salesQuotes({bq['id']})/salesQuoteLines", body=li)
    bq = _call(link, "GET", f"/salesQuotes({bq['id']})")
    view = {"source": "phixtra", "quote_id": bq["id"], "quote_number": bq.get("number") or "", "number": num,
            "quotation_id": q["id"], "customer_id": customer_id, "customer": how,
            "total": bq.get("totalAmountIncludingTax"), "phixtra_total": expect,
            "at": _now_iso()}
    if expect is not None and bq.get("totalAmountIncludingTax") is not None \
            and abs(float(bq["totalAmountIncludingTax"]) - expect) > 0.05:
        view["total_differs"] = True
    return view


def quote_pdf(link, quote_id: str) -> bytes:
    """Business Central's PDF of the sales quote (its own layout and numbering)."""
    doc = _call(link, "GET", f"/salesQuotes({quote_id})/pdfDocument")
    row = (doc.get("value") or [doc])[0] if doc else {}
    src = row.get("pdfDocumentContent@odata.mediaReadLink") or (_co(link) + f"/salesQuotes({quote_id})/pdfDocument/pdfDocumentContent")
    r = _raw(link, "GET", src, accept="*/*")
    if not r.content.startswith(b"%PDF"):
        raise BCError("temporary", "Business Central didn't give the quote PDF. Please try again.")
    return r.content


def prepare_quotation(tenant_id: int, q: dict, req: dict, actor: dict) -> tuple:
    """BC PDF chosen: before sending, make the sales quote (or reuse the one made for
    this quotation version) and get its PDF. (ok, {"pdf", "view"} | problem)."""
    link = active_link(tenant_id)
    if not link:
        return False, "Business Central isn't connected, so its quote PDF can't be made. Connect it again under Integrations."
    prev = _bc_quote(tenant_id, req["id"])
    try:
        if prev.get("source") == "phixtra" and prev.get("quotation_id") == q["id"] and prev.get("quote_id"):
            view = prev
        else:
            view = _make_quote(tenant_id, q, req, link)
            _record(tenant_id, req["id"], dict(view, pending=True), "", actor)   # a retry reuses this sales quote
        pdf = quote_pdf(link, view["quote_id"])
    except BCError as e:
        return False, str(e) + " Nothing was sent."
    return True, {"pdf": pdf, "view": view}


def finish_quotation(tenant_id: int, request_id: int, view: dict, via: str, actor: dict) -> str:
    view = dict(view)
    view.pop("pending", None)
    diff = " Business Central's total differs from PhiXtra's: check the tax in Business Central." if view.get("total_differs") else ""
    _record(tenant_id, request_id, view,
            f"Business Central sales quote {view.get('quote_number')} (customer {view.get('customer')}) made from "
            f"quotation {view.get('number')} and sent by {'WhatsApp' if via == 'whatsapp' else 'email'} as "
            f"Business Central's PDF.{diff}", actor)
    return f" It's sales quote {view.get('quote_number')} in Business Central." + diff


def push_quotation(tenant_id: int, q: dict, req: dict, actor: dict) -> str:
    """PhiXtra PDF chosen: the buyer has the quotation, now it goes into BC."""
    link = active_link(tenant_id)
    if not link:
        return ""
    prev = _bc_quote(tenant_id, req["id"])
    if prev.get("source") == "phixtra" and prev.get("quotation_id") == q["id"] and prev.get("quote_id") and not prev.get("pending"):
        return ""
    try:
        view = _make_quote(tenant_id, q, req, link)
    except BCError as e:
        _record(tenant_id, req["id"], dict(prev, error=str(e)[:300]),
                f"Quotation {_number(q)} wasn't put in Business Central: {e}", actor)
        return f" Business Central wasn't updated ({e})"
    diff = " Business Central's total differs from PhiXtra's: check the tax in Business Central." if view.get("total_differs") else ""
    _record(tenant_id, req["id"], view,
            f"Quotation {view['number']} put in Business Central as sales quote {view.get('quote_number')} "
            f"(customer {view.get('customer')}).{diff}", actor)
    return f" It's sales quote {view.get('quote_number')} in Business Central." + diff


def _shop_sends_orders(tenant_id: int, link: dict) -> bool:
    try:
        import xero_link as _X
        return _X._has_shop(tenant_id) and (link.get("settings") or {}).get("shop_sends_orders") == "yes"
    except Exception:
        return False


def on_won(tenant_id: int, request_id: int, actor: dict) -> str:
    """The customer accepted a quotation PhiXtra put in Business Central. 22 Dec 2026 (user):
    no sales order. A BC sales quote's status can't be changed from outside (read-only in
    Business Central's API), so the team is asked to mark it accepted there. Returns a note."""
    o = _bc_quote(tenant_id, request_id)
    if o.get("source") != "phixtra" or not o.get("quote_id") or o.get("won_noted"):
        return ""
    _record(tenant_id, request_id, dict(o, won_noted=True),
            f"The customer accepted: mark sales quote {o.get('quote_number') or ''} accepted in Business Central "
            "if you track it there".replace("  ", " "), actor)
    return (f" Mark sales quote {o.get('quote_number') or ''} accepted in Business Central if you track it there: "
            "PhiXtra can't change it there.").replace("  ", " ")


def quotes_this_month(tenant_id: int) -> int:
    conn, cur = _db()
    try:
        cur.execute("""SELECT COUNT(*) AS n FROM quote_requests WHERE tenant_id=%s AND bc_quote->>'source'='phixtra'
                         AND bc_quote ? 'quote_id' AND NOT (bc_quote ? 'pending')
                         AND (bc_quote->>'at')::timestamptz >= date_trunc('month', NOW())""", (int(tenant_id),))
        return int(cur.fetchone()["n"])
    except Exception:
        conn.rollback()
        return 0
    finally:
        cur.close(); conn.close()


# ── quotes made in Business Central → PhiXtra follows them ─────────────────

def follows_own_quotes(tenant_id: int) -> bool:
    try:
        s = qr.settings(tenant_id)
    except Exception:
        return False
    return s.get("maker") == "own" and s.get("software") == SOFTWARE_KEY and active_link(tenant_id) is not None


def link_own_quote(tenant_id: int, request_id: int, number: str, value, actor: dict) -> tuple:
    """Quote sent, quote made in BC: find it by its BC number. (ok, view, note)."""
    link = active_link(tenant_id)
    if not link:
        return False, None, "Business Central isn't connected. Connect it again under Settings › Integrations."
    number = (number or "").strip()
    try:
        got = _call(link, "GET", "/salesQuotes", params={"$filter": f"number eq {_q(number)}", "$top": 1}).get("value") or []
    except BCError as e:
        return False, None, str(e) + " Nothing was saved."
    if not got:
        return False, None, f"Sales quote {number} wasn't found in your Business Central. Check the number. Nothing was saved."
    bq = got[0]
    view = {"source": "businesscentral", "quote_id": bq["id"], "quote_number": bq.get("number") or number,
            "number": number, "customer_id": bq.get("customerId"), "ext": bq.get("externalDocumentNumber") or "",
            "total": bq.get("totalAmountIncludingTax"), "by": (actor or {}).get("label") or "", "at": _now_iso()}
    return True, view, ""


def save_own(tenant_id: int, request_id: int, view: dict, actor: dict):
    _record(tenant_id, request_id, view, f"Following Business Central sales quote {view.get('quote_number')}", actor)


def _follow_once():
    conn, cur = _db()
    try:
        cur.execute("""SELECT r.id, r.tenant_id, r.bc_quote FROM quote_requests r
                         JOIN bc_links l ON l.tenant_id = r.tenant_id AND l.status = 'active'
                        WHERE r.status = 'quote_sent' AND r.bc_quote->>'source' IN ('businesscentral', 'phixtra')
                          AND r.bc_quote->>'quote_id' IS NOT NULL""")
        rows = cur.fetchall()
    finally:
        cur.close(); conn.close()
    for r in rows:
        try:
            link = active_link(r["tenant_id"])
            if not link:
                continue
            o = dict(r["bc_quote"])
            won_why = ""
            try:
                bq = _call(link, "GET", f"/salesQuotes({o['quote_id']})")
                if (bq.get("status") or "").strip() == "Accepted":
                    won_why = f"Sales quote {o.get('quote_number')} is Accepted in Business Central"
            except BCError as e:
                if e.code != "missing":
                    raise
                # The quote is gone: made into an order, or deleted. An order is matched only
                # by the quote's own external document number and customer.
                so = []
                if o.get("ext") and o.get("customer_id"):
                    so = _call(link, "GET", "/salesOrders", params={
                        "$filter": f"externalDocumentNumber eq {_q(o['ext'])} and customerId eq {o['customer_id']}",
                        "$top": 1}).get("value") or []
                if so:
                    won_why = f"Sales quote {o.get('quote_number')} became sales order {so[0].get('number')} in Business Central"
                elif not o.get("gone_noted"):
                    _record(r["tenant_id"], r["id"], dict(o, gone_noted=True),
                            f"Sales quote {o.get('quote_number')} is no longer in Business Central (made into an order "
                            "or deleted). Mark it Won here if the buyer said yes.", {"label": "Business Central"})
            if won_why:
                ok, msg, won_lead = qr.mark_won(r["tenant_id"], r["id"], None,
                                                {"key": SOFTWARE_KEY, "label": "Business Central"}, won_why,
                                                heard={"words": won_why})
                if ok and won_lead:
                    try:
                        from portal_routes import _on_lead_won, _stamp_campaign_converted
                        _stamp_campaign_converted(won_lead)
                        _on_lead_won(r["tenant_id"], won_lead)
                    except Exception as e:
                        print("⚠️ bc won hooks:", e)
        except Exception as e:
            print(f"⚠️ bc follow {r['id']}:", e)


def _read_problem(tenant_id: int, e: Exception):
    """A read that failed, kept for Business Central sync status (28 Dec 2026): the last five."""
    try:
        text = str(e) if isinstance(e, BCError) else "PhiXtra couldn’t read your Business Central items."
        old = ((link_for(tenant_id) or {}).get("settings") or {}).get("read_errors") or []
        save_settings(tenant_id, {"read_errors": (old + [{"at": _now_iso(), "text": text[:300]}])[-5:]})
    except Exception as x:
        print(f"⚠️ bc read problem {tenant_id}:", x)


def _items_once():
    conn, cur = _db()
    try:
        cur.execute("""SELECT tenant_id FROM bc_links WHERE status='active' AND settings->>'products_from'='bc'
                          AND (settings->>'items_synced_at' IS NULL
                               OR (settings->>'items_synced_at')::timestamptz < NOW() - %s)""", (ITEMS_EVERY,))
        tids = [r["tenant_id"] for r in cur.fetchall()]
    finally:
        cur.close(); conn.close()
    for tid in tids:
        if sync_status(tid).get("stage") in SYNC_RUNNING:
            continue
        try:
            sync_items(tid)
        except Exception as e:
            print(f"⚠️ bc products {tid}:", e)
            _read_problem(tid, e)


def _loop():
    time.sleep(55)
    while True:
        lock_conn = None
        try:
            ensure_tables()
            lock_conn = get_db_connection()
            lock_conn.autocommit = True
            lc = lock_conn.cursor()
            lc.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_LOOP,))
            if lc.fetchone()[0]:
                try:
                    if configured():
                        _items_once()
                        _follow_once()
                finally:
                    lc.execute("SELECT pg_advisory_unlock(%s)", (LOCK_LOOP,))
        except Exception as e:
            print("⚠️ bc loop:", e)
        finally:
            if lock_conn:
                try:
                    lock_conn.close()
                except Exception:
                    pass
        time.sleep(LOOP_SECONDS)


def start():
    if not getattr(threading, "_phixtra_bc_started", False):
        threading._phixtra_bc_started = True  # type: ignore[attr-defined]
        threading.Thread(target=_loop, daemon=True).start()
