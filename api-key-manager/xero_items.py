"""
xero_items.py — the business's Xero items in PhiXtra (28 Dec 2026, mock-up MY8rtCtiDfTMQiZ4pwYbD6): Xero follows the
HubSpot steps. Connect → the items are read at once → checked once → "Confirm and go live" → every change followed.

Xero has no item webhooks, so all items are read again every few minutes (one call). They are kept as Xero gave them in
xero_items; products are written from that copy, and only while Xero is where the products live. The purchase price stays
in the copy: your AI Agent, the website and the buyer never get it.
"""
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import psycopg2.extras

import xero_link as X
from xero_link import XeroError

# Xero's free plan allows 1,000 requests a day for each business (28 Dec 2026): items every 5 minutes 288, quotes waiting
# for an answer every 5 minutes 288 (xero_link), customers every 10 minutes 144 (customer_sync), these lists 12 = 732.
EVERY = timedelta(minutes=4, seconds=30)        # looked at every minute: a change is here within about 5
LISTS_EVERY = timedelta(hours=6)                # tax rates, accounts and the organisation's currency
LAST_CHECK_SECONDS = 10                         # as for HubSpot: no answer by then, and the approved quotation is still sent
RUNNING = ("starting", "reading", "saving", "learning")
_ready = False


def ensure():
    global _ready
    if _ready:
        return
    X.ensure_tables()
    conn, cur = X._db()
    try:
        cur.execute("""CREATE TABLE IF NOT EXISTS xero_items (
                           tenant_id  INTEGER NOT NULL,
                           item_id    TEXT NOT NULL,
                           data       JSONB NOT NULL,
                           deleted    BOOLEAN NOT NULL DEFAULT FALSE,
                           updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           PRIMARY KEY (tenant_id, item_id))""")
        conn.commit()
        _ready = True
    finally:
        cur.close(); conn.close()


def _now():
    return datetime.now(timezone.utc)


def _iso(t=None):
    return (t or _now()).isoformat(timespec="milliseconds")


def _t(v):
    try:
        return datetime.fromisoformat(v) if v else None
    except (TypeError, ValueError):
        return None


def _set(tenant_id: int, **kw):
    """Into the connection's settings; a None value takes the key out."""
    conn, cur = X._db()
    try:
        cur.execute("""UPDATE xero_links SET settings = (COALESCE(settings, '{}'::jsonb) || %s) - %s::text[] WHERE tenant_id=%s""",
                    (psycopg2.extras.Json({k: v for k, v in kw.items() if v is not None}),
                     [k for k, v in kw.items() if v is None], int(tenant_id)))
        conn.commit()
    finally:
        cur.close(); conn.close()


def _problem(tenant_id: int, e: Exception):
    """A read that failed, for Xero sync status: the last five. A read that works clears them."""
    try:
        text = str(e) if isinstance(e, XeroError) else "PhiXtra couldn\u2019t read your Xero items."
        old = ((X.link_for(tenant_id) or {}).get("settings") or {}).get("read_errors") or []
        _set(tenant_id, read_errors=(old + [{"at": _iso(), "text": text[:300]}])[-5:])
    except Exception as x:
        print(f"⚠️ xero read problem {tenant_id}:", x)


# ── reading ─────────────────────────────────────────────────────────────────

def _lists(link: dict) -> dict:
    """{currency, rates: {type: {name, rate}}, accounts: {code: name}} when they are due, else {}."""
    s = link.get("settings") or {}
    at = _t(s.get("lists_at"))
    if at and _now() - at < LISTS_EVERY and s.get("rates") is not None:
        return {}
    try:
        org = (X._call(link, "GET", "/Organisation", settings_read=True).get("Organisations") or [{}])[0]
        rates = X._call(link, "GET", "/TaxRates", settings_read=True).get("TaxRates") or []
        accounts = X._call(link, "GET", "/Accounts", settings_read=True).get("Accounts") or []
    except XeroError as e:
        if s.get("rates") is not None or e.code == "permission":
            return {}                             # the ones known before stand (or an old connection can't read them)
        raise                                     # without the currency a price could be shown in the wrong one
    return {"lists_at": _iso(), "currency": (org.get("BaseCurrency") or "").upper(),
            "rates": {r["TaxType"]: {"name": r.get("Name") or r["TaxType"], "rate": float(r.get("EffectiveRate") or 0)}
                      for r in rates if r.get("TaxType")},
            "accounts": {a["Code"]: a.get("Name") or "" for a in accounts if a.get("Code")}}


def _tax_name(rates: dict) -> str:
    """What the tax is called where this organisation is: VAT, GST or Tax."""
    names = " ".join(r["name"] for r in (rates or {}).values()).upper()
    return next((w for w in ("VAT", "GST") if re.search(rf"\b{w}\b", names)), "Tax" if rates else "VAT")


def _row(it: dict, s: dict) -> dict:
    """One Xero item as a row of products."""
    sd, code = it.get("SalesDetails") or {}, (it.get("Code") or "").strip()
    try:
        price = Decimal(str(sd["UnitPrice"])) if sd.get("UnitPrice") not in (None, "") else None
    except ArithmeticError:
        price = None
    tracked, a = bool(it.get("IsTrackedAsInventory")), {"xero_code": code}
    rate = (s.get("rates") or {}).get(sd.get("TaxType") or "")
    if rate:
        a.update(vat=rate["rate"], vat_name=_tax_name(s["rates"]))
    a["tracked"] = tracked
    return {"name": ((it.get("Name") or "").strip() or code or "Item")[:255],
            "description": ((f"Item code: {code}\n" if code else "") + (it.get("Description") or "").strip()).strip(),
            "price": price if price is not None else 0, "price_on_request": price is None,
            "currency": s.get("currency") or None,
            "stock_quantity": max(0, int(float(it.get("QuantityOnHand") or 0))) if tracked else 0,
            "is_active": it.get("IsSold") is not False,
            "attributes": json.dumps(a, sort_keys=True)}


def _save_products(cur, tenant_id: int, s: dict) -> dict:
    """Write the copy into products. The caller holds the connection's row and saves."""
    import hubspot_mirror as HM
    cur.execute("SELECT item_id, data, deleted FROM xero_items WHERE tenant_id=%s", (tenant_id,))
    recs = {"xero:" + r["item_id"]: r for r in cur.fetchall()}
    cur.execute("""SELECT id::text AS id, source_ref, name, description, price, price_on_request, currency, stock_quantity,
                          is_active, attributes FROM products WHERE tenant_id=%s AND source_ref LIKE 'xero:%%'""", (tenant_id,))
    have = {r["source_ref"]: r for r in cur.fetchall()}
    rows = {ref: (r["deleted"], _row(r["data"], s)) for ref, r in recs.items() if not r["deleted"] or ref in have}
    # PhiXtra keeps each name once per business, Xero doesn't: the second one gets its item code after the name.
    names = HM._names(cur, tenant_id, [
        (ref, have[ref]["name"] if gone else w["name"], json.loads(w["attributes"])["xero_code"],
         (have.get(ref) or {}).get("id"), (have.get(ref) or {}).get("name"), gone) for ref, (gone, w) in rows.items()])
    given = {names[ref] for ref in rows if (have.get(ref) or {}).get("name") != names[ref]}
    for ref in rows:                              # two items that swap names: the names are let go first
        o = have.get(ref)
        if o and o["name"] in given and names[ref] != o["name"]:
            cur.execute("UPDATE products SET name=%s WHERE id::text=%s", ("~" + o["id"], o["id"]))
    cols = ("name", "description", "price", "price_on_request", "currency", "stock_quantity", "is_active", "attributes")
    new, changed, removed = [], 0, 0
    for ref, (gone, want) in rows.items():
        old, want["name"] = have.get(ref), names[ref]
        if not old:
            new.append([tenant_id] + [want[c] for c in cols] + [ref])
        elif gone:                                # off the AI, kept so a quotation that used it still makes sense
            if old["is_active"] or old["name"] != want["name"]:
                cur.execute("UPDATE products SET name=%s, is_active=FALSE, updated_at=NOW() WHERE id::text=%s", (want["name"], old["id"]))
                removed += bool(old["is_active"])
        elif any(Decimal(old[c] or 0) != Decimal(want[c]) if c == "price" else old[c] != want[c] for c in cols):
            cur.execute(f"UPDATE products SET {', '.join(c + '=%s' for c in cols)}, updated_at=NOW() WHERE id::text=%s",
                        [want[c] for c in cols] + [old["id"]])
            if want["currency"]:                  # the table empties the currency when only the price changes
                cur.execute("UPDATE products SET currency=%s WHERE id::text=%s AND currency IS DISTINCT FROM %s",
                            (want["currency"], old["id"], want["currency"]))
            changed += 1
    psycopg2.extras.execute_batch(cur, f"""INSERT INTO products (tenant_id, {', '.join(cols)}, source_ref, is_service)
                                           VALUES (%s{',%s' * len(cols)},%s,FALSE)""", new, page_size=200)
    lost = [o["id"] for ref, o in have.items() if ref not in rows and o["is_active"]]
    if lost:
        cur.execute("UPDATE products SET is_active=FALSE, updated_at=NOW() WHERE id::text = ANY(%s)", (lost,))
    return {"added": len(new), "changed": changed, "removed": removed + len(lost)}


def _locked(cur, tenant_id: int, link: dict):
    """The connection's row, held until the save is done, if it is still the one this was started for."""
    cur.execute("SELECT * FROM xero_links WHERE tenant_id=%s FOR UPDATE", (tenant_id,))
    now = cur.fetchone()
    same = now and now["status"] == "active" and all(now[k] == link[k] for k in ("xero_tenant_id", "connected_at"))
    return now if same else None


def read(tenant_id: int, progress: bool = False) -> dict:
    """Read every item from Xero into the copy, and into products when Xero is where they live."""
    ensure()
    tenant_id = int(tenant_id)
    link = X.link_for(tenant_id)
    if not link or link["status"] != "active" or not link.get("xero_tenant_id"):
        return {"skipped": True}
    if progress:
        X._sync_set(tenant_id, stage="reading", read=0, total=None)
    began = _iso()
    more = _lists(link)
    try:
        d = X._call(link, "GET", "/Items", settings_read=True)
    except XeroError as e:
        if e.code == "permission":                # access removed in Xero, or only the permission for items missing?
            X._call(link, "GET", "/Contacts", params={"page": 1, "pageSize": 1})        # removed: marks it for reconnecting
        raise
    if not isinstance(d.get("Items"), list):
        raise XeroError("temporary", "Xero didn't give your items just now. PhiXtra is trying again.")
    items = [it for it in d["Items"] if it.get("ItemID")]
    if progress:
        X._sync_set(tenant_id, stage="saving", read=len(items), total=len(items), saved=0)
    conn, cur = X._db()
    try:
        row = _locked(cur, tenant_id, link)
        if not row:
            conn.rollback()
            return {"skipped": True, "ended": True}
        s = {**(row["settings"] or {}), **more}
        if (s.get("items_read_at") or "") > began:        # a later read is saved already
            conn.rollback()
            return {"total": s.get("items_count") or 0, "added": 0, "changed": 0, "removed": 0}
        psycopg2.extras.execute_values(cur, """INSERT INTO xero_items (tenant_id, item_id, data) VALUES %s
            ON CONFLICT (tenant_id, item_id) DO UPDATE SET data=EXCLUDED.data, deleted=FALSE, updated_at=NOW()
             WHERE xero_items.data IS DISTINCT FROM EXCLUDED.data OR xero_items.deleted""",
            [(tenant_id, i, psycopg2.extras.Json(it)) for i, it in {it["ItemID"]: it for it in items}.items()], page_size=200)
        cur.execute("UPDATE xero_items SET deleted=TRUE, updated_at=NOW() WHERE tenant_id=%s AND NOT deleted AND NOT item_id = ANY(%s)",
                    (tenant_id, [it["ItemID"] for it in items]))
        live = s.get("products_from") == "xero"
        got = _save_products(cur, tenant_id, s) if live else {"added": 0, "changed": 0, "removed": 0}
        n = sum(1 for it in items if it.get("IsSold") is not False)
        cur.execute("UPDATE xero_links SET settings = (settings || %s) - 'read_errors' WHERE tenant_id=%s",
                    (psycopg2.extras.Json({**more, "items_synced_at": _iso(), "items_read_at": began, "items_count": n}), tenant_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close(); conn.close()
    return {**got, "total": n, "live": live}


def after(tenant_id: int):
    """The products as your AI Agent reads them, and the quotations still waiting."""
    try:
        import own_products_ai
        own_products_ai.sync(tenant_id)
    except Exception as e:
        print(f"⚠️ xero items → AI {tenant_id}:", e)
    try:
        import quote_quotes
        quote_quotes.follow_prices(tenant_id)
    except Exception as e:
        print(f"⚠️ xero prices to waiting quotations {tenant_id}:", e)


def sync(tenant_id: int, progress: bool = False) -> dict:
    try:
        got = read(tenant_id, progress)
    except Exception as e:
        _problem(tenant_id, e)
        raise
    if not got.get("skipped") and got.get("live") and (progress or got["added"] or got["changed"] or got["removed"]):
        if progress:
            X._sync_set(tenant_id, stage="learning", saved=got["total"])
        after(tenant_id)
    return got


def start(tenant_id: int) -> bool:
    """Sync now, with progress, in the background. False = one is running already."""
    tenant_id = int(tenant_id)
    link = X.link_for(tenant_id)
    if not link or link["status"] != "active" or X.sync_status(tenant_id).get("stage") in RUNNING:
        return False
    X._sync_set(tenant_id, stage="starting", read=0, total=None, saved=0, started_at=X._now_iso(), finished_at=None, result=None, error=None)
    s = link.get("settings") or {}

    def run():
        try:
            if s.get("products_from") == "xero" and not s.get("items_synced_at"):
                after(tenant_id)                  # another organisation: your AI Agent lets go of the old items first
            for _ in range(3):
                got = sync(tenant_id, progress=True)
                if not got.get("ended"):          # connected again or another organisation meanwhile: read that one
                    break
            if got.get("skipped"):
                X._sync_set(tenant_id, stage="error", finished_at=X._now_iso(), error="The Xero connection changed. Please press Sync now again.")
            else:
                X._sync_set(tenant_id, stage="done", finished_at=X._now_iso(), result={k: got[k] for k in ("added", "changed", "removed", "total")}, error=None)
        except Exception as e:
            if not isinstance(e, XeroError):
                print(f"⚠️ xero sync {tenant_id}:", e)
            X._sync_set(tenant_id, stage="error", finished_at=X._now_iso(), error=str(e) if isinstance(e, XeroError) else
                        "Something went wrong while syncing. Please try again; if it happens again, tell PhiXtra support.")
    threading.Thread(target=run, daemon=True).start()
    return True


def due() -> list:
    """Businesses whose items are to be read now: while Xero is where the products live, or a first read that isn't done."""
    conn, cur = X._db()
    try:
        cur.execute("""SELECT tenant_id FROM xero_links WHERE status='active' AND xero_tenant_id IS NOT NULL
                          AND ((settings->>'items_synced_at' IS NULL AND
                                (settings->'read_errors'->-1->>'at' IS NULL
                                 OR (settings->'read_errors'->-1->>'at')::timestamptz < NOW() - INTERVAL '10 minutes'))
                               OR (settings->>'products_from'='xero' AND (settings->>'items_synced_at')::timestamptz < NOW() - %s
                                   AND (settings->'read_errors'->-1->>'at' IS NULL
                                        OR (settings->'read_errors'->-1->>'at')::timestamptz < NOW() - %s)))""", (EVERY, EVERY))
        return [r["tenant_id"] for r in cur.fetchall()]
    finally:
        cur.close(); conn.close()


# ── go live ─────────────────────────────────────────────────────────────────

def go_live(tenant_id: int, who: str) -> dict:
    """The items are checked: they become the business's products. All of it is saved together, or nothing is."""
    import product_hold
    ensure()
    product_hold.ensure()
    tenant_id = int(tenant_id)
    link = X.link_for(tenant_id)
    if not link or link["status"] != "active":
        raise XeroError("reconnect", "Xero isn't connected. Please connect Xero again.")
    conn, cur = X._db()
    try:
        row = _locked(cur, tenant_id, link)
        s = dict((row or {}).get("settings") or {})
        if not row or not s.get("items_synced_at"):
            raise XeroError("temporary", "PhiXtra is still reading your Xero items. Please press the button again in a minute.")
        was = s.get("products_from") == "xero"
        new = {"products_from": "xero", "items_ok_at": _iso(), "items_ok_by": who[:200]}
        cur.execute("UPDATE xero_links SET settings = settings || %s, updated_at=NOW() WHERE tenant_id=%s", (psycopg2.extras.Json(new), tenant_id))
        if not was:
            product_hold.hold(tenant_id, "xero", cur)     # one place for products: the others are switched off but kept
        got = _save_products(cur, tenant_id, {**s, **new})
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close(); conn.close()
    if not was and _stop_others(tenant_id):
        _again(tenant_id, link)                           # names the other app's products had are free now
    after(tenant_id)
    return got


def _again(tenant_id: int, link: dict):
    conn, cur = X._db()
    try:
        row = _locked(cur, tenant_id, link)
        if row and (row["settings"] or {}).get("products_from") == "xero":
            _save_products(cur, tenant_id, row["settings"])
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"⚠️ xero go live names {tenant_id}:", e)
    finally:
        cur.close(); conn.close()


def _stop_others(tenant_id: int) -> bool:
    """One connected app's products at a time. True if another one was in use. The products kept stay kept."""
    any_ = False
    for mod, key in (("hubspot_link", "hubspot"), ("bc_link", "bc"), ("excel_link", "excel"), ("gsheets_link", "gsheets")):
        try:
            M = __import__(mod)
            x = M.link_for(tenant_id)
            if not x or (x.get("settings") or {}).get("products_from") != key:
                continue
            any_ = True
            if key == "hubspot":                  # its own stop also brings the kept products back
                M.save_settings(tenant_id, {"products_from": ""})
                M.remove_items(tenant_id)
            else:
                M.stop_products(tenant_id)
        except Exception as e:
            print(f"⚠️ xero go live stop {key} products:", e)
    return any_


# ── the last check when staff approve a quotation ───────────────────────────

def ask_now(tenant_id: int, product_ids: list) -> bool:
    """Read the items straight from Xero if one of these products is a Xero item. False = Xero didn't answer in time
    (or refused): the prices last read stand."""
    tenant_id = int(tenant_id)
    if not X.products_in_xero(tenant_id):
        return False
    conn, cur = X._db()
    try:
        cur.execute("SELECT 1 FROM products WHERE tenant_id=%s AND id::text = ANY(%s) AND source_ref LIKE 'xero:%%' LIMIT 1",
                    (tenant_id, [str(i) for i in product_ids]))
        if not cur.fetchone():
            return True
    finally:
        cur.close(); conn.close()
    done, box, until = threading.Event(), {}, time.monotonic() + LAST_CHECK_SECONDS

    def work():
        got = {}
        try:
            while True:
                try:
                    got = read(tenant_id)
                    break
                except XeroError as e:
                    if e.code != "temporary" or time.monotonic() + 1.5 >= until:
                        raise
                    time.sleep(1.5)
            box["ok"] = not got.get("skipped")
        except Exception as e:
            print(f"⚠️ xero last check {tenant_id}:", e)
        finally:
            done.set()
        if got.get("added") or got.get("changed") or got.get("removed"):
            after(tenant_id)

    threading.Thread(target=work, daemon=True, name="xero-last-check").start()
    done.wait(LAST_CHECK_SECONDS)
    return bool(box.get("ok"))


# ── what staff see, and what goes on a Xero quote ───────────────────────────

def _q(sql: str, args: tuple) -> list:
    ensure()
    conn, cur = X._db()
    try:
        cur.execute(sql, args)
        return cur.fetchall()
    finally:
        cur.close(); conn.close()


def of_products(tenant_id: int, product_ids: list) -> dict:
    """{product id: its Xero item}, for lines of a quotation."""
    ids = [str(i) for i in product_ids if i]
    return {r["id"]: r["data"] for r in _q("""SELECT p.id::text AS id, x.data FROM products p
              JOIN xero_items x ON x.tenant_id=p.tenant_id AND p.source_ref='xero:' || x.item_id
             WHERE p.tenant_id=%s AND p.id::text = ANY(%s) AND NOT x.deleted""", (int(tenant_id), ids))} if ids else {}


def costs_for(tenant_id: int, currency: str):
    """{product id: its purchase price in Xero} for staff only. None = the products aren't Xero's."""
    if not X.products_in_xero(tenant_id):
        return None
    s = (X.link_for(tenant_id) or {}).get("settings") or {}
    if not s.get("currency") or s["currency"] != (currency or "").upper():
        return {}                                         # another currency: never a wrong margin
    out = {}
    for r in _q("""SELECT p.id::text AS id, x.data->'PurchaseDetails'->>'UnitPrice' AS cost FROM products p
                     JOIN xero_items x ON x.tenant_id=p.tenant_id AND p.source_ref='xero:' || x.item_id
                    WHERE p.tenant_id=%s AND NOT x.deleted""", (int(tenant_id),)):
        try:
            if r["cost"] not in (None, "") and Decimal(r["cost"]) >= 0:
                out[r["id"]] = float(r["cost"])
        except ArithmeticError:
            pass
    return out


def _money(v, s: dict) -> str:
    import quote_requests as qr
    try:
        return "" if v in (None, "") else qr.unit_money(v, s["currency"]) if s.get("currency") else f"{float(v):g}"
    except (ArithmeticError, ValueError, TypeError):
        return ""


def _rate(it: dict, s: dict) -> str:
    t = (it.get("SalesDetails") or {}).get("TaxType") or ""
    r = (s.get("rates") or {}).get(t)
    if not r:
        return ""
    return r["name"] if re.search(rf"(?<![\d.]){r['rate']:g}\s*%", r["name"]) or not r["rate"] else f"{r['rate']:g}% ({r['name']})"


def _account(it: dict, s: dict) -> str:
    c = (it.get("SalesDetails") or {}).get("AccountCode") or ""
    n = (s.get("accounts") or {}).get(c)
    return f"{c} · {n}" if n else c


def _qty(it: dict) -> str:
    return f"{float(it.get('QuantityOnHand') or 0):,.10g}" if it.get("IsTrackedAsInventory") else "Not tracked"


STAFF = "Your staff see it. Customers are never told it."


def _cells(it: dict, s: dict) -> list:
    """[(heading, value, tip)] with Xero's own words, everything but the name and the sales price."""
    return [("Item code", it.get("Code") or "", "Read from Xero."),
            ("Purchase price", _money((it.get("PurchaseDetails") or {}).get("UnitPrice"), s), STAFF),
            ("Quantity on hand", _qty(it), "Read from Xero for tracked items."),
            ("Sales account", _account(it, s), "Goes with the item on every Xero quote."),
            ("Sales tax rate", _rate(it, s), "Goes with the item on every Xero quote."),
            ("Sales description", (it.get("Description") or "").strip(), "Your AI Agent matches buyers\u2019 requests against this.")]


def table(tenant_id: int, products: list):
    """My Products & Services with Xero's own column names (see product_app.hubspot_list)."""
    s = (X.link_for(tenant_id) or {}).get("settings") or {}
    items = of_products(tenant_id, [p["id"] for p in products])
    if products and not items:
        return None                                       # connected before 28 Dec 2026 and not read again yet
    show = ("Item code", "Purchase price", "Quantity on hand", "Sales tax rate", "Sales description")
    tips = {h: t for h, _v, t in _cells({}, s)}
    return {"cols": [{"label": "Item name", "tip": "The item name in Xero.", "kind": "name"},
                     {"label": "Sales price", "tip": "The price your AI Agent quotes from.", "kind": "price"}]
            + [{"label": h, "tip": "Read from Xero." if h.startswith("Sales") else tips[h], "kind": ""} for h in show],
            "rows": {str(p["id"]): ["", ""] + ([v for h, v, _t in _cells(items[str(p["id"])], s) if h in show]
                                               if str(p["id"]) in items else [""] * len(show)) for p in products}}


def product_fields(tenant_id: int, product: dict) -> tuple:
    """([(heading, value, tip)], sales description) of one product."""
    it = of_products(tenant_id, [product["id"]]).get(str(product["id"]))
    if not it:
        return [], None
    s = (X.link_for(tenant_id) or {}).get("settings") or {}
    c = _cells(it, s)
    return ([("Item name", (it.get("Name") or "").strip() or product["name"], "Read from Xero."), c[0],
             ("Status", "Active" if product.get("is_active") else "Inactive", "An inactive item is never quoted.")]
            + [(h, v, t if h != "Quantity on hand" else "Read from Xero.") for h, v, t in c[1:-1]], c[-1][1])


def check(tenant_id: int, link) -> dict:
    """The Xero page: where the products live, and "Check your items" with the first item as the example."""
    if not link or link["status"] != "active":
        return {}
    s = link.get("settings") or {}
    ready = bool(s.get("items_synced_at"))
    out = {"live": s.get("products_from") == "xero", "ready": ready, "confirmed": bool(s.get("items_ok_at")) or s.get("products_from") == "xero",
           "count": int(s.get("items_count") or 0), "lines": [], "ago": ""}
    if not ready:
        return out
    import conn_status
    out["ago"] = conn_status.ago(conn_status._mins(s["items_synced_at"])).lower()
    # the first item that fills most fields, so there is something to see on every line
    rows = _q("""SELECT data FROM xero_items WHERE tenant_id=%s AND NOT deleted AND data->>'IsSold' IS DISTINCT FROM 'false'
                  ORDER BY (data->'SalesDetails'->>'UnitPrice' IS NULL), (COALESCE(data->>'Description','')=''),
                           (data->'PurchaseDetails'->>'UnitPrice' IS NULL), data->>'Code' LIMIT 1""", (int(tenant_id),))
    it = rows[0]["data"] if rows else {}
    c = {h: v for h, v, _t in _cells(it, s)} if it else {}
    acct = ", ".join(x for x in (c.get("Sales account"), c.get("Sales tax rate")) if x)
    out["lines"] = [
        ("Product name", "Item name", (it.get("Name") or it.get("Code") or "").strip(), "The product name customers see on the quotation"),
        ("SKU", "Item code", c.get("Item code", ""), "The product code. The best way to find the exact product"),
        ("Unit price", "Sales price", _money((it.get("SalesDetails") or {}).get("UnitPrice"), s) or ("Price on request" if it else ""), "The price your AI Agent quotes"),
        ("Description", "Sales description", c.get("Sales description", ""), "Helps your AI Agent find the right product"),
        ("Cost", "Purchase price", c.get("Purchase price", ""), "Shown to your staff only. Never sent to customers"),
        ("Stock", "Quantity on hand", c.get("Quantity on hand", ""), "Only for items you track in Xero. Other items count as available"),
        ("Account and tax", "Sales account, sales tax rate", acct, "Go with the item on every Xero quote")]
    return out


def forget(cur, tenant_id: int):
    """Disconnected, or another organisation: the copy goes."""
    cur.execute("SELECT to_regclass('xero_items') IS NOT NULL AS ok")
    if cur.fetchone()["ok"]:
        cur.execute("DELETE FROM xero_items WHERE tenant_id=%s", (int(tenant_id),))


# ── a buyer found by phone number ───────────────────────────────────────────

_phones = {}                      # (business, organisation) → (time, {number: {contact ids}})


def _digits(v) -> str:
    return re.sub(r"\D", "", str(v or "")).lstrip("0")


def contact_by_phone(link: dict, phones: list):
    """The one active Xero contact with this phone number, or None. Xero can't search by number, so its contacts are
    read (kept 10 minutes). Two different contacts with the number = None, never a guess."""
    want = {d for d in (_digits(p) for p in phones or []) if len(d) >= 9}
    if not want:
        return None
    key = (link["tenant_id"], link["xero_tenant_id"])
    hit = _phones.get(key)
    if not hit or time.time() - hit[0] > 600:
        book = {}
        for page in range(1, 21):
            got = X._call(link, "GET", "/Contacts", params={"page": page, "pageSize": 1000}).get("Contacts") or []
            if not got:
                break
            for c in got:
                for p in c.get("Phones") or []:
                    n = _digits(p.get("PhoneAreaCode")) + re.sub(r"\D", "", str(p.get("PhoneNumber") or ""))
                    n = _digits(n if not p.get("PhoneCountryCode") else _digits(p["PhoneCountryCode"]) + n.lstrip("0"))
                    if len(n) >= 9 and (c.get("ContactStatus") or "ACTIVE") == "ACTIVE":
                        book.setdefault(n, set()).add(c["ContactID"])
        hit = _phones[key] = (time.time(), book)
    ids = {i for n, who in hit[1].items() if any(n == w or n.endswith(w) or w.endswith(n) for w in want) for i in who}
    return ids.pop() if len(ids) == 1 else None
