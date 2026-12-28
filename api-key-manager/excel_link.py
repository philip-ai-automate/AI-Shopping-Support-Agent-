"""
excel_link.py — Excel on OneDrive and SharePoint (21 Dec 2026). Routes: excel_routes.py.
Page: templates/portal/excel.html.

Approved by the owner 21 Dec 2026 (mock-up 5Xj4GV3MvuMeXY2zo87kau), HubSpot layout:
  · For businesses on Microsoft 365 that keep their products and prices in an Excel
    sheet. PhiXtra reads the sheet where it is, so a change in Excel reaches the AI
    Agent by itself, with nothing to upload.
  · Connect once for the whole business with a Microsoft 365 work account (PhiXtra's
    Microsoft Entra app, shared with Outlook, Bookings and Business Central; Outlook
    stays as it is: Microsoft only asks to allow file access).
  · The person chooses the ONE file PhiXtra uses, from every Excel file they can
    open (own OneDrive + shared from SharePoint and Teams). Only that file is read
    (owner's decision 21 Dec 2026).
  · Every column and heading comes in as it is in the sheet (27 Dec 2026, sheet_columns.py).
    PhiXtra finds the product name and the price by itself; the business can change them.
  · When Microsoft ends the sign-in, the products and prices last read stay in use until
    someone signs in again (27 Dec 2026, sheet_notices.py tells the business).
  · "Are your products and prices in this Excel sheet?" Yes → the rows are the
    products, other products switched off and kept (product_hold). Read again every
    5 minutes (only when the file changed) plus Sync products now with a bar.
  · PhiXtra only reads the file. It never changes, moves or deletes it.

Products: source_ref 'xl:<hash of the product name>'. Product names are unique per
business, so a name already used (another row, or another product) gets " (row N)".
"""
import io
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import psycopg2.extras
import requests

import data_crypto
import outlook_mail as M
import sheet_columns
from db import get_db_connection

GRAPH = "https://graph.microsoft.com/v1.0"
SCOPES = "openid email profile offline_access User.Read Files.Read.All"
TIMEOUT = 30
ITEMS_EVERY = timedelta(minutes=5)
LOOP_SECONDS = 120
PREFIX = "xl:"
# Every column comes in with its own heading (27 Dec 2026, sheet_columns.py); these two say which column is which.
FIELDS = [("name", "Product name", False), ("price", "Price you quote", False)]
MAX_ROWS = 10000
READER = 5          # raise when cells are read differently: every sheet is then read once more by itself
MAX_BYTES = 25 * 1024 * 1024
LOCK_LOOP, LOCK_SYNC = 80301090, 80301091          # own numbers: 80301070/71 are customer_sync's (27 Dec 2026)


class XLError(Exception):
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
        cur.execute("""CREATE TABLE IF NOT EXISTS excel_links (
                           tenant_id     INTEGER PRIMARY KEY,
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
        _ready = True
    except Exception as e:
        conn.rollback()
        print("⚠️ excel tables:", e)
    finally:
        cur.close(); conn.close()


# ── sign-in ─────────────────────────────────────────────────────────────────

def auth_url(state: str) -> str:
    return M.auth_url(state, SCOPES)


def admin_consent_url() -> str:
    from urllib.parse import urlencode
    return f"{M.AUTHORITY}/v2.0/adminconsent?" + urlencode({
        "client_id": M.client_id(), "redirect_uri": M.REDIRECT_URI, "state": "adminconsent",
        "scope": "https://graph.microsoft.com/Files.Read.All https://graph.microsoft.com/User.Read offline_access"})


def _as_xl(e) -> XLError:
    x = XLError(e.code, str(e).replace("Connect the mailbox again", "Reconnect Excel"))
    x.reasons = getattr(e, "reasons", [])
    return x


def exchange_code(code: str) -> dict:
    try:
        return M.exchange_code(code, SCOPES)
    except M.GraphError as e:
        raise _as_xl(e)


def save_link(tenant_id: int, tok: dict, by_label: str):
    ensure_tables()
    try:
        who = M.me(tok["access_token"])
    except Exception:
        who = {}
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO excel_links (tenant_id, ms_user, access_enc, refresh_enc, expires_at, status,
                              last_error, connected_by, connected_at, updated_at)
                       VALUES (%s,%s,%s,%s,%s,'active',NULL,%s,NOW(),NOW())
                       ON CONFLICT (tenant_id) DO UPDATE SET ms_user=EXCLUDED.ms_user, access_enc=EXCLUDED.access_enc,
                              refresh_enc=EXCLUDED.refresh_enc, expires_at=EXCLUDED.expires_at, status='active',
                              last_error=NULL, connected_by=EXCLUDED.connected_by, connected_at=NOW(), updated_at=NOW(),
                              settings=excel_links.settings - ARRAY['ended_at','ended_told','last_problem','last_problem_at']""",
                    (int(tenant_id), (who.get("email") or who.get("name") or "")[:200],
                     data_crypto.enc(tok["access_token"]), data_crypto.enc(tok.get("refresh_token") or ""),
                     tok["expires_at"], (by_label or "")[:200]))
        conn.commit()
    finally:
        cur.close(); conn.close()


def link_for(tenant_id: int):
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM excel_links WHERE tenant_id=%s", (int(tenant_id),))
        return cur.fetchone()
    finally:
        cur.close(); conn.close()


def used_link(tenant_id: int):
    """A file is chosen, and the sign-in works or has only ended: its products stay in use."""
    link = link_for(tenant_id)
    return link if link and link["status"] in ("active", "reconnect") and (link.get("settings") or {}).get("item_id") else None


def _ended(link: dict, codes=()):
    """Microsoft ended the sign-in: why, and since when."""
    import sheet_notices
    _mark(link["tenant_id"], "reconnect", sheet_notices.why_microsoft(codes, link.get("connected_by")))
    if link.get("status") != "reconnect":
        save_settings(link["tenant_id"], {"ended_at": _now_iso()})


def active_link(tenant_id: int):
    """Connected AND a file chosen."""
    link = link_for(tenant_id)
    return link if link and link["status"] == "active" and (link.get("settings") or {}).get("item_id") else None


def save_settings(tenant_id: int, s: dict):
    conn, cur = _db()
    try:
        cur.execute("UPDATE excel_links SET settings = settings || %s, updated_at=NOW() WHERE tenant_id=%s",
                    (psycopg2.extras.Json(s), int(tenant_id)))
        conn.commit()
    finally:
        cur.close(); conn.close()


def _mark(tenant_id: int, status: str, err: str = None):
    conn, cur = _db()
    try:
        cur.execute("UPDATE excel_links SET status=%s, last_error=%s, updated_at=NOW() WHERE tenant_id=%s",
                    (status, (err or "")[:500] or None, int(tenant_id)))
        conn.commit()
    finally:
        cur.close(); conn.close()


def disconnect(tenant_id: int):
    link = link_for(tenant_id)
    if not link:
        return
    conn, cur = _db()
    try:
        cur.execute("""UPDATE excel_links SET status='disconnected', access_enc=NULL, refresh_enc=NULL, updated_at=NOW(),
                              settings = '{}'::jsonb WHERE tenant_id=%s""", (int(tenant_id),))
        conn.commit()
    finally:
        cur.close(); conn.close()
    if (link.get("settings") or {}).get("products_from") == "excel":
        try:
            remove_items(tenant_id)
            import product_hold
            product_hold.release(tenant_id)
        except Exception as e:
            print("⚠️ excel disconnect products:", e)


# ── calls ───────────────────────────────────────────────────────────────────

_refresh_lock = threading.Lock()


def _access(link: dict, again: bool = False) -> str:
    """again = Microsoft refused the token we have: get a new one (or learn why there is none)."""
    if not again and link.get("expires_at") and link["expires_at"] > datetime.now(timezone.utc) + timedelta(seconds=60):
        return data_crypto.dec(link["access_enc"] or "")
    with _refresh_lock:
        fresh = link_for(link["tenant_id"])
        if fresh and not (again and fresh.get("access_enc") == link.get("access_enc")) and fresh.get("expires_at") and fresh["expires_at"] > datetime.now(timezone.utc) + timedelta(seconds=60):
            return data_crypto.dec(fresh["access_enc"] or "")
        try:
            tok = M.refresh(data_crypto.dec((fresh or {}).get("refresh_enc") or ""), SCOPES)
        except M.GraphError as e:
            if e.code in ("reconnect", "consent"):
                _ended(fresh or link, getattr(e, "reasons", None) or ([65001] if e.code == "consent" else []))
            raise _as_xl(e)
        conn, cur = _db()
        try:
            cur.execute("""UPDATE excel_links SET access_enc=%s, refresh_enc=COALESCE(NULLIF(%s,''), refresh_enc),
                                  expires_at=%s, status='active', last_error=NULL, updated_at=NOW() WHERE tenant_id=%s""",
                        (data_crypto.enc(tok["access_token"]),
                         data_crypto.enc(tok["refresh_token"]) if tok.get("refresh_token") else "",
                         tok["expires_at"], link["tenant_id"]))
            conn.commit()
        finally:
            cur.close(); conn.close()
        return tok["access_token"]


def _req(link, method: str, path: str, params=None, body=None, raw=False, again=False):
    access = _access(link, again)
    if not access:
        raise XLError("config", "PhiXtra couldn't read its Microsoft sign-in. Please connect Excel again.")
    try:
        r = requests.request(method, path if path.startswith("http") else GRAPH + path, params=params, json=body,
                             timeout=TIMEOUT, headers={"Authorization": f"Bearer {access}", "Accept": "application/json"})
    except requests.RequestException:
        raise XLError("temporary", "Microsoft didn't answer. Please try again in a minute.")
    if r.status_code == 401:
        if not again:
            return _req(link_for(link["tenant_id"]) or link, method, path, params, body, raw, again=True)
        _ended(link)
        raise XLError("reconnect", "PhiXtra no longer has access to your files. Please reconnect Excel.")
    if r.status_code == 403:
        raise XLError("permission", "Your Microsoft account can't open this file. Ask the file's owner to share it with you, "
                                    "or choose another file.")
    if r.status_code == 404:
        raise XLError("missing", "The Excel file wasn't found. It may have been moved, renamed in another place or deleted. "
                                 "Choose your file again.")
    if r.status_code == 429:
        raise XLError("temporary", "Microsoft is busy (too many requests). Please try again in a minute.")
    if r.status_code >= 300:
        raise XLError("temporary", f"Microsoft answered with an error ({r.status_code}). Please try again.")
    if raw:
        return r
    return r.json() if r.content else {}


def _row_file(res: dict) -> dict:
    p = res.get("parentReference") or {}
    where = (p.get("path") or "").split("root:")[-1].strip("/").replace("/", " › ")
    return {"drive_id": p.get("driveId") or "", "item_id": res.get("id") or "", "name": res.get("name") or "",
            "web_url": res.get("webUrl") or "", "modified": (res.get("lastModifiedDateTime") or "")[:19],
            "where": where or (p.get("name") or "")}


FILES_PAGE = 10


def find_files(link, term: str = "", page: int = 1) -> tuple:
    """Excel files the person can open: own OneDrive and shared (SharePoint, Teams).
    With a term: files whose name has every word typed, the start of a word is enough ("pric" finds Price list).
    One page of FILES_PAGE files → (files, is there a next page)."""
    start, more = (max(1, page) - 1) * FILES_PAGE, False
    words = re.findall(r"\w+", (term or "")[:80])[:6]
    term = " ".join(words)
    in_name = lambda f: all(w.lower() in f["name"].lower() for w in words)     # noqa: E731
    find = " AND ".join([f"filename:{w}*" for w in words] + ["filetype:xlsx"])
    out = []
    try:
        d = _req(link, "POST", "/search/query", body={"requests": [{
            "entityTypes": ["driveItem"], "query": {"queryString": find},
            "from": start, "size": FILES_PAGE}]})
        for v in d.get("value") or []:
            for c in v.get("hitsContainers") or []:
                more = more or bool(c.get("moreResultsAvailable"))
                for h in c.get("hits") or []:
                    f = _row_file(h.get("resource") or {})
                    if f["item_id"] and f["drive_id"] and f["name"].lower().endswith(".xlsx") and in_name(f):
                        out.append(f)
    except XLError as e:
        if e.code in ("reconnect", "config"):
            raise
        print("⚠️ excel search:", e)
    if not out:
        # Own OneDrive only, when Microsoft Search isn't available for the account.
        q = (term or ".xlsx").replace("'", "''")
        d = _req(link, "GET", f"/me/drive/root/search(q='{q}')", params={"$top": 200})
        out = [_row_file(i) for i in d.get("value") or [] if (i.get("name") or "").lower().endswith(".xlsx")]
        out = [f for f in out if in_name(f)]
        more, out = len(out) > start + FILES_PAGE, out[start:start + FILES_PAGE]
    seen, uniq = set(), []
    for f in out:
        if f["item_id"] not in seen:
            seen.add(f["item_id"]); uniq.append(f)
    return uniq, more


def file_info(link, drive_id: str, item_id: str) -> dict:
    d = _req(link, "GET", f"/drives/{drive_id}/items/{item_id}",
             params={"$select": "id,name,webUrl,lastModifiedDateTime,cTag,eTag,size,parentReference,file"})
    f = _row_file(d)
    f.update(ctag=d.get("cTag") or d.get("eTag") or "", size=int(d.get("size") or 0))
    return f


def _download(link, drive_id: str, item_id: str) -> bytes:
    r = _req(link, "GET", f"/drives/{drive_id}/items/{item_id}/content", raw=True)
    if len(r.content) > MAX_BYTES:
        raise XLError("bad", "The Excel file is bigger than 25 MB. Keep the products in a smaller file.")
    return r.content


def _cell(v) -> str:
    """One cell as text. Numbers keep Excel's own 15 digits (24 Dec 2026: %g kept
    only 6, so 12345.67 became 12345.7)."""
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d" if not (v.hour or v.minute or v.second) else "%Y-%m-%d %H:%M")
    return (("%.15g" % v) if isinstance(v, float) else str(v)).strip()


def read_book(data: bytes) -> dict:
    """{sheet name: [rows as lists of text]} (first MAX_ROWS rows of each sheet)."""
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        raise XLError("bad", "PhiXtra couldn't open this file as an Excel workbook (.xlsx).")
    out = {}
    try:
        for ws in wb.worksheets:
            rows = []
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i >= MAX_ROWS + 3:
                    break
                rows.append([_cell(v) for v in row])
            while rows and not any(rows[-1]):
                rows.pop()
            out[ws.title] = rows
    finally:
        wb.close()
    return out


# ── products ────────────────────────────────────────────────────────────────

def products_in_excel(tenant_id: int) -> bool:
    link = used_link(tenant_id)
    s = (link or {}).get("settings") or {}
    return bool(link and s.get("products_from") == "excel" and (s.get("column_map") or {}).get("name"))


def _price(v: str):
    """One reader for every product list (23 Dec 2026): None = Price on request."""
    import price_list_read
    return price_list_read.read_price(v)


def _stock(v: str):
    t = (v or "").strip().lower()
    if not t:
        return None
    if t in ("yes", "y", "in stock", "available", "true"):
        return None                                   # in stock, no count
    if t in ("no", "n", "out of stock", "sold out", "false", "0"):
        return 0
    try:
        return max(0, int(float(t.replace(",", ""))))
    except ValueError:
        return None


def _row_to_product(rec: dict, cmap: dict, currency: str) -> dict:
    g = lambda k: (rec.get(cmap.get(k) or "") or "").strip() if cmap.get(k) else ""
    price = _price(g("price"))
    stock = _stock(g("stock"))
    img = ""
    try:
        import product_photos as PP
        items = PP.parse_cell(g("image_url"))
        img = items[0][2] if items else ""
    except Exception:
        img = g("image_url").split()[0] if g("image_url") else ""
    return {"name": g("name")[:240], "description": g("description"), "price": round(price, 4) if price else 0,
            "price_on_request": not price, "currency": currency or None, "is_active": True,
            "category": g("category")[:100] or None,
            "stock_quantity": stock if stock is not None else 999, "is_service": False,
            "image_url": img[:1000] if img.startswith("https://") else None}


SYNC_RUNNING = ("starting", "reading", "saving", "learning")


def _sync_set(tenant_id: int, **kw):
    conn, cur = _db()
    try:
        cur.execute("""UPDATE excel_links SET settings = jsonb_set(settings, '{sync}',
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
    if not products_in_excel(tenant_id) or sync_status(tenant_id).get("stage") in SYNC_RUNNING:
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
                raise XLError("temporary", "PhiXtra was busy reading your Excel sheet. Please try again in a minute.")
            if got.get("skipped"):
                _sync_set(tenant_id, stage="error", finished_at=_now_iso(),
                          error="Excel products are switched off in your Excel settings.")
        except XLError as e:
            note_problem(tenant_id, e)
            _sync_set(tenant_id, stage="error", finished_at=_now_iso(), error=str(e))
        except Exception as e:
            print(f"⚠️ excel sync {tenant_id}:", e)
            _sync_set(tenant_id, stage="error", finished_at=_now_iso(),
                      error="Something went wrong while syncing. Please try again; if it happens again, tell PhiXtra support.")
    threading.Thread(target=run, daemon=True).start()
    return True


APP = {"prefix": PREFIX, "table": "excel_links", "lock": LOCK_SYNC, "reader": READER}


def book_of(link) -> dict:
    s = link.get("settings") or {}
    return read_book(_download(link, s["drive_id"], s["item_id"]))


def sync_items(tenant_id: int, progress: bool = False, force: bool = False) -> dict:
    """Read the chosen sheet into the business's products (only when the file changed, unless forced)."""
    tenant_id = int(tenant_id)
    if not products_in_excel(tenant_id):
        return {"skipped": True}
    link = active_link(tenant_id)
    if not link:
        raise XLError("reconnect", "Your Excel sheet needs reconnecting. Please reconnect Excel.")
    s = link.get("settings") or {}
    if not s.get("setup_done"):                           # "Which price do you quote?" isn't answered yet
        return {"skipped": True}
    info = file_info(link, s["drive_id"], s["item_id"])
    if not force and s.get("reader") == READER and info["ctag"] and info["ctag"] == s.get("ctag"):
        now = _now_iso()                                  # checked: nothing changed
        save_settings(tenant_id, {"items_synced_at": now, "read_ok_at": now, "last_problem": None})
        return {"unchanged": True}
    if progress:
        _sync_set(tenant_id, stage="reading", read=0, total=None)
    try:
        got = sheet_columns.follow(book_of(link), s, "Excel settings", MAX_ROWS)
    except sheet_columns.SheetProblem as e:
        raise XLError("bad", str(e))
    n = len(got["recs"])
    if progress:
        _sync_set(tenant_id, stage="saving", read=n, total=n, saved=0)
    res = sheet_columns.save(APP, tenant_id, got, info, (lambda k: _sync_set(tenant_id, saved=k)) if progress else None)
    if res.get("busy"):
        return res
    if progress:
        _sync_set(tenant_id, stage="learning", saved=n)
    sheet_columns.after(tenant_id)
    if progress:
        _sync_set(tenant_id, stage="done", finished_at=_now_iso(), result=res, error=None)
    return res


def note_problem(tenant_id: int, e):
    """The sheet couldn't be read. The products stay as they were. Shown on the Dashboard and the Excel page."""
    if e.code == "reconnect":
        return                                            # _ended() said why
    s = (link_for(tenant_id) or {}).get("settings") or {}
    save_settings(tenant_id, {"items_synced_at": _now_iso(), "last_problem": str(e), "last_problem_code": e.code,
                              "last_problem_at": (s.get("last_problem_at") if s.get("last_problem") else None) or _now_iso()})


def remove_items(tenant_id: int) -> int:
    conn, cur = _db()
    try:
        import photo_enquiries as _pe
        _pe.drop_sheet_details(cur, tenant_id, PREFIX)
        sheet_columns.drop(cur, tenant_id, PREFIX)
        cur.execute("DELETE FROM products WHERE tenant_id=%s AND source_ref LIKE 'xl:%%'", (int(tenant_id),))
        n = cur.rowcount
        conn.commit()
    finally:
        cur.close(); conn.close()
    try:
        import own_products_ai
        own_products_ai.sync(int(tenant_id))
    except Exception as e:
        print(f"⚠️ excel products removed → AI {tenant_id}:", e)
    return n


def stop_products(tenant_id: int):
    """Another connected app became the product source: Excel's stop."""
    link = link_for(tenant_id)
    if link and (link.get("settings") or {}).get("products_from") == "excel":
        save_settings(tenant_id, {"products_from": ""})
        remove_items(tenant_id)


def _items_once():
    conn, cur = _db()
    try:
        cur.execute("""SELECT tenant_id FROM excel_links WHERE status='active' AND settings->>'products_from'='excel'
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
        except XLError as e:
            note_problem(tid, e)
            print(f"⚠️ excel products {tid}:", e)
        except Exception as e:
            print(f"⚠️ excel products {tid}:", e)


def _loop():
    time.sleep(60)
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
                    import sheet_notices
                    sheet_notices.email_once("xl:")
                finally:
                    lc.execute("SELECT pg_advisory_unlock(%s)", (LOCK_LOOP,))
        except Exception as e:
            print("⚠️ excel loop:", e)
        finally:
            if lock_conn:
                try:
                    lock_conn.close()
                except Exception:
                    pass
        time.sleep(LOOP_SECONDS)


def start():
    if not getattr(threading, "_phixtra_excel_started", False):
        threading._phixtra_excel_started = True  # type: ignore[attr-defined]
        threading.Thread(target=_loop, daemon=True).start()
