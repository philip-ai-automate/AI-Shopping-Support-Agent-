"""
gsheets_link.py — Google Sheets (21 Dec 2026). Routes: gsheets_routes.py. Page: templates/portal/gsheets.html.

Approved by the owner 21 Dec 2026 (mock-up 88yfncQRqwnwVH9EbaLazx), the Excel page's twin
for businesses on Google Workspace:
  · Connect once for the whole business with a Google account (Google Cloud project
    "PhiXtra", web client "PhiXtra portal"; settings GOOGLE_SHEETS_CLIENT_ID / _SECRET,
    GOOGLE_PICKER_API_KEY, GOOGLE_PROJECT_NUMBER).
  · The person picks the ONE sheet in Google's own file window (Google Picker). PhiXtra
    asks only for drive.file: access to the files picked with PhiXtra, nothing else
    (non-sensitive at Google; reading the whole Drive is "restricted" and not used).
  · Tab, row with column names, which column is which (the same six fields as Excel),
    "Are your products and prices in this Google Sheet?" with products switched off
    and kept, Sync products now, read again every 5 minutes (only when it changed).
  · PhiXtra only reads the sheet. It never changes, moves or deletes it.

Reading: Google gives the sheet as an .xlsx download (Drive export), read with
excel_link's reader, so columns, prices, stock, duplicate names (" (row N)") and
deleted rows (stop being offered) work exactly as for Excel.
Products: source_ref 'gs:<hash of the product name>'.
"""
import hashlib
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import psycopg2.extras
import requests

import data_crypto
import gsheets_reader as XL
from db import get_db_connection

AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
REVOKE = "https://oauth2.googleapis.com/revoke"
USERINFO = "https://openidconnect.googleapis.com/v1/userinfo"
DRIVE = "https://www.googleapis.com/drive/v3"
SCOPES = "openid https://www.googleapis.com/auth/userinfo.email https://www.googleapis.com/auth/drive.file"
SHEET_MIME = "application/vnd.google-apps.spreadsheet"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
TIMEOUT = 30
ITEMS_EVERY = timedelta(minutes=5)
LOOP_SECONDS = 120
PREFIX = "gs:"
FIELDS = XL.FIELDS
LOCK_LOOP, LOCK_SYNC = 80301080, 80301081
SYNC_RUNNING = XL.SYNC_RUNNING


class GSError(Exception):
    """code: reconnect · config · temporary · permission · missing · bad."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def client_id() -> str:
    return os.getenv("GOOGLE_SHEETS_CLIENT_ID", "").strip()


def _secret() -> str:
    return os.getenv("GOOGLE_SHEETS_CLIENT_SECRET", "").strip()


def picker_key() -> str:
    return os.getenv("GOOGLE_PICKER_API_KEY", "").strip()


def project_number() -> str:
    return os.getenv("GOOGLE_PROJECT_NUMBER", "").strip() or client_id().split("-")[0]


def redirect_uri() -> str:
    base = (os.getenv("PORTAL_BASE_URL") or "https://portal.phixtra.com").rstrip("/")
    return base + "/integrations/google-sheets/callback"


def configured() -> bool:
    return bool(client_id() and _secret() and picker_key())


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
        cur.execute("""CREATE TABLE IF NOT EXISTS gsheet_links (
                           tenant_id     INTEGER PRIMARY KEY,
                           google_user   VARCHAR(200),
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
        _ready = True
    except Exception as e:
        conn.rollback()
        print("⚠️ google sheets tables:", e)
    finally:
        cur.close(); conn.close()


# ── sign-in ─────────────────────────────────────────────────────────────────

def auth_url(state: str) -> str:
    return AUTH + "?" + urlencode({
        "client_id": client_id(), "redirect_uri": redirect_uri(), "response_type": "code",
        "scope": SCOPES, "access_type": "offline", "prompt": "consent", "include_granted_scopes": "true",
        "state": state})


def _token(fields: dict) -> dict:
    try:
        r = requests.post(TOKEN, timeout=TIMEOUT, data=dict(fields, client_id=client_id(), client_secret=_secret()))
    except requests.RequestException:
        raise GSError("temporary", "Google didn't answer. Please try again in a minute.")
    d = r.json() if r.content else {}
    if r.status_code >= 300 or not d.get("access_token"):
        err = d.get("error") or ""
        if err == "invalid_grant":
            raise GSError("reconnect", "Google sign-in has expired or was removed. Please connect Google Sheets again.")
        if err in ("invalid_client", "unauthorized_client"):
            raise GSError("config", "PhiXtra's Google connection isn't set up correctly. Please tell PhiXtra support.")
        raise GSError("temporary", "Google didn't connect: " + (d.get("error_description") or err or str(r.status_code))[:200])
    d["expires_at"] = datetime.now(timezone.utc) + timedelta(seconds=int(d.get("expires_in") or 3600))
    return d


def exchange_code(code: str) -> dict:
    return _token({"code": code, "grant_type": "authorization_code", "redirect_uri": redirect_uri()})


def save_link(tenant_id: int, tok: dict, by_label: str):
    ensure_tables()
    who = ""
    try:
        r = requests.get(USERINFO, timeout=TIMEOUT, headers={"Authorization": f"Bearer {tok['access_token']}"})
        who = (r.json() or {}).get("email") or ""
    except Exception:
        pass
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO gsheet_links (tenant_id, google_user, access_enc, refresh_enc, expires_at, status,
                              last_error, connected_by, connected_at, updated_at)
                       VALUES (%s,%s,%s,%s,%s,'active',NULL,%s,NOW(),NOW())
                       ON CONFLICT (tenant_id) DO UPDATE SET google_user=EXCLUDED.google_user, access_enc=EXCLUDED.access_enc,
                              refresh_enc=COALESCE(NULLIF(EXCLUDED.refresh_enc, ''), gsheet_links.refresh_enc),
                              expires_at=EXCLUDED.expires_at, status='active', last_error=NULL,
                              connected_by=EXCLUDED.connected_by, connected_at=NOW(), updated_at=NOW()""",
                    (int(tenant_id), who[:200], data_crypto.enc(tok["access_token"]),
                     data_crypto.enc(tok["refresh_token"]) if tok.get("refresh_token") else "",
                     tok["expires_at"], (by_label or "")[:200]))
        conn.commit()
    finally:
        cur.close(); conn.close()


def link_for(tenant_id: int):
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM gsheet_links WHERE tenant_id=%s", (int(tenant_id),))
        return cur.fetchone()
    finally:
        cur.close(); conn.close()


def active_link(tenant_id: int):
    """Connected AND a sheet picked."""
    link = link_for(tenant_id)
    return link if link and link["status"] == "active" and (link.get("settings") or {}).get("file_id") else None


def save_settings(tenant_id: int, s: dict):
    conn, cur = _db()
    try:
        cur.execute("UPDATE gsheet_links SET settings = settings || %s, updated_at=NOW() WHERE tenant_id=%s",
                    (psycopg2.extras.Json(s), int(tenant_id)))
        conn.commit()
    finally:
        cur.close(); conn.close()


def _mark(tenant_id: int, status: str, err: str = None):
    conn, cur = _db()
    try:
        cur.execute("UPDATE gsheet_links SET status=%s, last_error=%s, updated_at=NOW() WHERE tenant_id=%s",
                    (status, (err or "")[:500] or None, int(tenant_id)))
        conn.commit()
    finally:
        cur.close(); conn.close()


def disconnect(tenant_id: int):
    link = link_for(tenant_id)
    if not link:
        return
    try:                                                  # give PhiXtra's access back to the person
        tok = data_crypto.dec(link.get("refresh_enc") or "") or data_crypto.dec(link.get("access_enc") or "")
        if tok:
            requests.post(REVOKE, data={"token": tok}, timeout=10)
    except Exception as e:
        print("⚠️ google sheets revoke:", e)
    conn, cur = _db()
    try:
        cur.execute("""UPDATE gsheet_links SET status='disconnected', access_enc=NULL, refresh_enc=NULL, updated_at=NOW(),
                              settings = COALESCE(settings, '{}'::jsonb) - 'items_synced_at' - 'items_count' - 'sync' - 'ctag'
                        WHERE tenant_id=%s""", (int(tenant_id),))
        conn.commit()
    finally:
        cur.close(); conn.close()
    if (link.get("settings") or {}).get("products_from") == "gsheets":
        try:
            remove_items(tenant_id)
            import product_hold
            product_hold.release(tenant_id)
        except Exception as e:
            print("⚠️ google sheets disconnect products:", e)


# ── calls ───────────────────────────────────────────────────────────────────

_refresh_lock = threading.Lock()


def access_token(link: dict) -> str:
    if link.get("expires_at") and link["expires_at"] > datetime.now(timezone.utc) + timedelta(seconds=60):
        return data_crypto.dec(link["access_enc"] or "")
    with _refresh_lock:
        fresh = link_for(link["tenant_id"])
        if fresh and fresh.get("expires_at") and fresh["expires_at"] > datetime.now(timezone.utc) + timedelta(seconds=60):
            return data_crypto.dec(fresh["access_enc"] or "")
        rt = data_crypto.dec((fresh or {}).get("refresh_enc") or "")
        if not rt:
            _mark(link["tenant_id"], "reconnect", "Google sign-in expired")
            raise GSError("reconnect", "Google sign-in has expired. Please connect Google Sheets again.")
        try:
            tok = _token({"refresh_token": rt, "grant_type": "refresh_token"})
        except GSError as e:
            if e.code == "reconnect":
                _mark(link["tenant_id"], "reconnect", str(e))
            raise
        conn, cur = _db()
        try:
            cur.execute("""UPDATE gsheet_links SET access_enc=%s, expires_at=%s, status='active', last_error=NULL, updated_at=NOW()
                            WHERE tenant_id=%s""", (data_crypto.enc(tok["access_token"]), tok["expires_at"], link["tenant_id"]))
            conn.commit()
        finally:
            cur.close(); conn.close()
        return tok["access_token"]


def _req(link, path: str, params=None, raw=False):
    access = access_token(link)
    try:
        r = requests.get(DRIVE + path, params=params, timeout=TIMEOUT, headers={"Authorization": f"Bearer {access}"})
    except requests.RequestException:
        raise GSError("temporary", "Google didn't answer. Please try again in a minute.")
    if r.status_code == 401:
        _mark(link["tenant_id"], "reconnect", "Google access was removed")
        raise GSError("reconnect", "PhiXtra no longer has access to your sheet. Please connect Google Sheets again.")
    if r.status_code == 403:
        txt = r.text[:400]
        if "exportSizeLimitExceeded" in txt:
            raise GSError("bad", "The Google Sheet is too big for Google to send (over 10 MB). Keep the products in a smaller sheet.")
        if "rateLimit" in txt or "userRateLimit" in txt:
            raise GSError("temporary", "Google is busy (too many requests). Please try again in a minute.")
        raise GSError("permission", "PhiXtra can't open this sheet any more. Pick it again with Change sheet.")
    if r.status_code == 404:
        raise GSError("missing", "The Google Sheet wasn't found. It may have been deleted, or access was removed. Pick your sheet again.")
    if r.status_code == 429:
        raise GSError("temporary", "Google is busy (too many requests). Please try again in a minute.")
    if r.status_code >= 300:
        raise GSError("temporary", f"Google answered with an error ({r.status_code}). Please try again.")
    return r if raw else (r.json() if r.content else {})


def file_info(link, file_id: str) -> dict:
    d = _req(link, f"/files/{file_id}", params={"fields": "id,name,mimeType,webViewLink,modifiedTime,version,trashed",
                                                "supportsAllDrives": "true"})
    if d.get("trashed"):
        raise GSError("missing", "The Google Sheet is in the bin. Restore it in Google Drive, or pick another sheet.")
    return {"file_id": d.get("id") or file_id, "name": d.get("name") or "", "mime": d.get("mimeType") or "",
            "web_url": d.get("webViewLink") or "", "modified": (d.get("modifiedTime") or "")[:19],
            "ctag": str(d.get("version") or d.get("modifiedTime") or "")}


def download(link, file_id: str) -> bytes:
    r = _req(link, f"/files/{file_id}/export", params={"mimeType": XLSX_MIME}, raw=True)
    return r.content


def read_book(link, file_id: str) -> dict:
    try:
        return XL.read_book(download(link, file_id))
    except XL.XLError as e:
        raise GSError(e.code, str(e).replace("Excel workbook (.xlsx)", "Google Sheet"))


# ── products ────────────────────────────────────────────────────────────────

def products_in_gsheets(tenant_id: int) -> bool:
    link = active_link(tenant_id)
    s = (link or {}).get("settings") or {}
    return bool(link and s.get("products_from") == "gsheets" and (s.get("column_map") or {}).get("name"))


def _sync_set(tenant_id: int, **kw):
    conn, cur = _db()
    try:
        cur.execute("""UPDATE gsheet_links SET settings = jsonb_set(settings, '{sync}',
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
    if not products_in_gsheets(tenant_id) or sync_status(tenant_id).get("stage") in SYNC_RUNNING:
        return False
    _sync_set(tenant_id, stage="starting", read=0, total=None, saved=0, started_at=_now_iso(),
              finished_at=None, result=None, error=None)

    def run():
        try:
            for _ in range(24):
                got = sync_items(tenant_id, progress=True, force=True)
                if not got.get("busy"):
                    break
                time.sleep(5)
            else:
                raise GSError("temporary", "PhiXtra was busy reading your Google Sheet. Please try again in a minute.")
            if got.get("skipped"):
                _sync_set(tenant_id, stage="error", finished_at=_now_iso(),
                          error="Google Sheets products are switched off in your sheet settings.")
        except GSError as e:
            _sync_set(tenant_id, stage="error", finished_at=_now_iso(), error=str(e))
        except Exception as e:
            print(f"⚠️ google sheets sync {tenant_id}:", e)
            _sync_set(tenant_id, stage="error", finished_at=_now_iso(),
                      error="Something went wrong while syncing. Please try again; if it happens again, tell PhiXtra support.")
    threading.Thread(target=run, daemon=True).start()
    return True


def sync_items(tenant_id: int, progress: bool = False, force: bool = False) -> dict:
    """Read the picked sheet into the business's products (only when it changed, unless forced)."""
    tenant_id = int(tenant_id)
    if not products_in_gsheets(tenant_id):
        return {"skipped": True}
    link = active_link(tenant_id)
    s = link.get("settings") or {}
    info = file_info(link, s["file_id"])
    if not force and info["ctag"] and info["ctag"] == s.get("ctag"):
        save_settings(tenant_id, {"items_synced_at": _now_iso()})       # checked: nothing changed
        return {"unchanged": True}
    if progress:
        _sync_set(tenant_id, stage="reading", read=0, total=None)
    book = read_book(link, s["file_id"])
    rows = book.get(s.get("sheet") or "")
    if rows is None:
        raise GSError("bad", f"The tab \u201c{s.get('sheet')}\u201d isn't in the sheet any more. Choose the tab again in Sheet settings.")
    recs = XL.records(rows, int(s.get("header_row") or 1))
    cmap = s.get("column_map") or {}
    try:
        import selling_currency
        currency = selling_currency.tenant_currency(tenant_id) or ""
    except Exception:
        currency = ""
    if progress:
        _sync_set(tenant_id, stage="saving", read=len(recs), total=len(recs), saved=0)
    conn, cur = _db()
    try:
        cur.execute("SELECT pg_try_advisory_xact_lock(%s, %s) AS ok", (LOCK_SYNC, tenant_id))
        if not cur.fetchone()["ok"]:
            conn.rollback()
            return {"skipped": True, "busy": True}
        cur.execute("""SELECT id::text AS id, source_ref, name, description, price, price_on_request, currency, is_active,
                              category, stock_quantity, is_service, image_url
                         FROM products WHERE tenant_id=%s AND source_ref LIKE 'gs:%%'""", (tenant_id,))
        have = {r["source_ref"]: r for r in cur.fetchall()}
        cur.execute("SELECT lower(name) AS n FROM products WHERE tenant_id=%s AND COALESCE(source_ref,'') NOT LIKE 'gs:%%'",
                    (tenant_id,))
        taken = {r["n"] for r in cur.fetchall()}            # names other products already use
        added = changed = renamed = 0
        seen = set()
        for n, rec in enumerate(recs, 1):
            if progress and n % 50 == 0:
                _sync_set(tenant_id, saved=n)
            want = XL._row_to_product(rec, cmap, currency)
            if not want["name"]:
                continue
            base = want["name"].lower()
            ref = PREFIX + hashlib.sha1(base.encode()).hexdigest()[:20]
            if ref in seen or base in taken:
                want["name"] = f"{want['name']} (row {rec['__row']})"[:255]
                ref = PREFIX + hashlib.sha1(want["name"].lower().encode()).hexdigest()[:20]
                renamed += 1
                if ref in seen:
                    continue
            seen.add(ref)
            old = have.get(ref)
            cols = list(want.keys())
            if not old:
                cur.execute(f"""INSERT INTO products (tenant_id, {', '.join(cols)}, source_ref)
                                VALUES (%s, {', '.join(['%s'] * len(cols))}, %s)""",
                            [tenant_id] + [want[c] for c in cols] + [ref])
                added += 1
            elif any((float(old[k] or 0) != float(v or 0)) if k == "price" else (old[k] != v) for k, v in want.items()):
                cur.execute(f"UPDATE products SET {', '.join(c + '=%s' for c in cols)}, updated_at=NOW() WHERE id::text=%s",
                            [want[c] for c in cols] + [old["id"]])
                changed += 1
        gone = [r["id"] for ref, r in have.items() if ref not in seen and r["is_active"]]
        if gone:
            # Row deleted in the sheet: stops being offered; kept so a quote that used it still makes sense.
            cur.execute("UPDATE products SET is_active=FALSE, updated_at=NOW() WHERE id::text = ANY(%s)", (gone,))
        cur.execute("UPDATE gsheet_links SET settings = (settings - 'last_problem') || %s WHERE tenant_id=%s",
                    (psycopg2.extras.Json({"items_synced_at": _now_iso(), "items_count": len(seen),
                                           "ctag": info["ctag"], "file_name": info["name"], "web_url": info["web_url"],
                                           "renamed": renamed}), tenant_id))
        conn.commit()
    finally:
        cur.close(); conn.close()
    if progress:
        _sync_set(tenant_id, stage="learning", saved=len(recs))
    try:
        import own_products_ai
        own_products_ai.sync(tenant_id)
    except Exception as e:
        print(f"⚠️ google sheets products → AI {tenant_id}:", e)
    res = {"added": added, "changed": changed, "removed": len(gone), "total": len(seen), "renamed": renamed}
    if progress:
        _sync_set(tenant_id, stage="done", finished_at=_now_iso(), result=res, error=None)
    return res


def remove_items(tenant_id: int) -> int:
    conn, cur = _db()
    try:
        cur.execute("DELETE FROM products WHERE tenant_id=%s AND source_ref LIKE 'gs:%%'", (int(tenant_id),))
        n = cur.rowcount
        conn.commit()
    finally:
        cur.close(); conn.close()
    try:
        import own_products_ai
        own_products_ai.sync(int(tenant_id))
    except Exception as e:
        print(f"⚠️ google sheets products removed → AI {tenant_id}:", e)
    return n


def stop_products(tenant_id: int):
    """Another connected app became the product source: Google Sheets' stop."""
    link = link_for(tenant_id)
    if link and (link.get("settings") or {}).get("products_from") == "gsheets":
        save_settings(tenant_id, {"products_from": ""})
        remove_items(tenant_id)


def _items_once():
    conn, cur = _db()
    try:
        cur.execute("""SELECT tenant_id FROM gsheet_links WHERE status='active' AND settings->>'products_from'='gsheets'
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
        except GSError as e:
            save_settings(tid, {"items_synced_at": _now_iso(), "last_problem": str(e)})
            print(f"⚠️ google sheets products {tid}:", e)
        except Exception as e:
            print(f"⚠️ google sheets products {tid}:", e)


def _loop():
    time.sleep(75)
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
                finally:
                    lc.execute("SELECT pg_advisory_unlock(%s)", (LOCK_LOOP,))
        except Exception as e:
            print("⚠️ google sheets loop:", e)
        finally:
            if lock_conn:
                try:
                    lock_conn.close()
                except Exception:
                    pass
        time.sleep(LOOP_SECONDS)


def start():
    if not getattr(threading, "_phixtra_gsheets_started", False):
        threading._phixtra_gsheets_started = True  # type: ignore[attr-defined]
        threading.Thread(target=_loop, daemon=True).start()
