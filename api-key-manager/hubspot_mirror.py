"""
hubspot_mirror.py — HubSpot products copied into PhiXtra and kept up to date (25 Dec 2026).

Build step 1 of the owner's design (25 Dec 2026): "Connect and mirror products. OAuth,
structure, import, journal and nightly check. Done when a price edited in HubSpot shows
in Phixtra without anyone acting." Edits flow one way, from HubSpot to PhiXtra.

  1. copy_structure   every product field, with its label, type and options
  2. subscribe        HubSpot's change feed (webhooks journal) for this account's products,
                      BEFORE the import, so no edit is missed. No field list is given:
                      HubSpot then reports every field, new ones too (tested 25 Dec 2026)
  3. full_check       compares ids and modified dates and reads what differs. With nothing
                      stored yet it is the import. Also: nightly, "Sync now", and once a few
                      minutes after the first import, because a new subscription takes a
                      short time to start (approved by the owner 25 Dec 2026)
  4. read_feed        one reader for all businesses, each event routed by portalId
  5. project          the copied products become the business's products in PhiXtra, using
                      the fields confirmed in "Match your fields"

A changed product is read again in full instead of applying the event's values, so it
doesn't matter if an event arrives twice or late.
"""
import concurrent.futures
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import psycopg2.extras
import requests

import crm_mirror as M
import hubspot_link as H
import price_tiers as T
from db import get_db_connection

OBJ = "products"
OBJ_ID = "0-7"
PEOPLE_IDS = ("0-1", "0-2")                      # contacts, companies
V = "2026-09"
JOURNAL = f"/webhooks-journal/journal/{V}"
SUBS = f"/webhooks-journal/subscriptions/{V}"
FEED_SCOPES = ("developer.webhooks_journal.read developer.webhooks_journal.subscriptions.read "
               "developer.webhooks_journal.subscriptions.write")
FEED_EVERY = 4                                   # seconds between reads of the change feed
STRUCTURE_EVERY = timedelta(minutes=15)
EXTRA_CHECK_AFTER = timedelta(minutes=5)
FEED_KEEPS = timedelta(days=3)                   # HubSpot keeps three days: longer away = full import
RETRY_AFTER = timedelta(minutes=5)
NIGHT_HOURS = (1, 2, 3, 4)                       # UTC


def _now():
    return datetime.now(timezone.utc)


def _iso(t=None):
    return (t or _now()).isoformat(timespec="seconds")


def _when(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")) if s else None
    except ValueError:
        return None


def _call(link, method, path, params=None, body=None):
    """H._call, waiting and trying again when HubSpot is busy or doesn't answer."""
    for n in range(5):
        try:
            return H._call(link, method, path, params=params, body=body)
        except H.HubSpotError as e:
            if e.code != "temporary" or n == 4:
                raise
            time.sleep(2 * (n + 1))


# ── the change feed's own sign-in (the app's, not a business's) ─────────────

_feed_tok = {"t": None, "until": 0}


def _feed_call(method, path, body=None):
    for again in (False, True):
        if not _feed_tok["t"] or _feed_tok["until"] < time.time() or again:
            r = requests.post(H.API + f"/oauth/{V}/token", timeout=H.TIMEOUT, data={
                "grant_type": "client_credentials", "client_id": H.client_id(), "client_secret": H._secret(),
                "scope": FEED_SCOPES})
            if r.status_code >= 300:
                raise H.HubSpotError("temporary", f"HubSpot's change feed refused PhiXtra ({r.status_code}).")
            d = r.json()
            _feed_tok.update(t=d["access_token"], until=time.time() + int(d.get("expires_in") or 1800) - 120)
        r = requests.request(method, H.API + path, json=body, timeout=H.TIMEOUT,
                             headers={"Authorization": "Bearer " + _feed_tok["t"], "Accept": "application/json"})
        if r.status_code != 401:
            break
    return r


def subscribe(link) -> bool:
    """One subscription per HubSpot account for products, contacts and companies. True if one was made now."""
    r = _feed_call("GET", SUBS)
    if r.status_code >= 300:
        raise H.HubSpotError("temporary", f"HubSpot's change feed answered with an error ({r.status_code}).")
    have = {s.get("objectTypeId") for s in r.json().get("results") or []
            if int(s.get("portalId") or 0) == int(link["account_id"]) and s.get("subscriptionType") == "OBJECT" and not s.get("properties")}
    made = False
    for obj in (OBJ_ID, *PEOPLE_IDS):            # people: customer details from HubSpot (26 Dec 2026, customer_sync.py)
        if obj in have:
            continue
        r = _feed_call("POST", SUBS, {"objectTypeId": obj, "subscriptionType": "OBJECT", "portalId": int(link["account_id"]),
                                      "actions": ["CREATE", "UPDATE", "DELETE", "RESTORE", "MERGE"]})
        if r.status_code >= 300:
            raise H.HubSpotError("temporary", f"HubSpot's change feed didn't accept the subscription ({r.status_code}).")
        made = True
    return made


def follow(link) -> bool:
    """subscribe, on its own: when HubSpot refuses, the products are still read, and it is tried
    again every few minutes until it works. True if the subscription was made or changed now."""
    tid = link["tenant_id"]
    try:
        made = subscribe(link)
    except Exception as e:
        print(f"⚠️ hubspot subscription {tid}:", e)
        M.set_state(tid, link, feed_problem=_iso())
        M.note_error(_plain_error(e), tid)
        return False
    if made or M.mark(tid, "feed_problem"):      # changes made meanwhile were not in the feed
        M.set_state(tid, link, feed_problem=None, extra_check_at=_iso(_now() + EXTRA_CHECK_AFTER))
    return made


def unsubscribe(link):
    """The business disconnected: stop following its account, unless another business here uses it too."""
    with M.db(system=True) as (_, cur):
        cur.execute("""SELECT 1 FROM connections WHERE provider='hubspot' AND account_id=%s AND tenant_id<>%s
                          AND status='active' LIMIT 1""", (link["account_id"], link["tenant_id"]))
        if cur.fetchone():
            return
    r = _feed_call("GET", SUBS)
    for s in (r.json().get("results") or []) if r.status_code < 300 else []:
        if int(s.get("portalId") or 0) == int(link["account_id"]):
            _feed_call("DELETE", f"{SUBS}/{s['id']}")


# ── structure ───────────────────────────────────────────────────────────────

def copy_structure(link) -> dict:
    d = _call(link, "GET", f"/crm/properties/{V}/{OBJ}")
    defs = [{"name": p["name"], "label": p.get("label") or p["name"], "type": p.get("type") or "",
             "field_type": p.get("fieldType") or "", "group": p.get("groupName") or "",
             "options": [{"label": o.get("label"), "value": o.get("value")} for o in p.get("options") or []],
             "custom": not p.get("hubspotDefined"), "hidden": bool(p.get("hidden")), "order": p.get("displayOrder")}
            for p in d.get("results") or [] if p.get("name") and not p.get("archived")]
    if not defs:
        raise H.HubSpotError("temporary", "HubSpot didn't send your product fields. PhiXtra will try again.")
    diff = M.save_structure(link["tenant_id"], OBJ, "Product", "Products", defs, link)
    M.set_state(link["tenant_id"], link, structure_at=_iso())
    return diff


# ── records ─────────────────────────────────────────────────────────────────

def _read(link, ids: list, names: list) -> dict:
    d = _call(link, "POST", f"/crm/objects/{V}/{OBJ}/batch/read",
              body={"properties": names, "inputs": [{"id": i} for i in ids]})
    return {str(p["id"]): p for p in d.get("results") or [] if p.get("id") and not p.get("archived")}


def _fetch_and_save(link, ids: list, names: list) -> list:
    """Read these products in full and store them; ones HubSpot no longer has are marked deleted."""
    tid, done = link["tenant_id"], []
    for i in range(0, len(ids), 100):
        part = ids[i:i + 100]
        read_at = M.clock(tid)
        got = _read(link, part, names)
        done += M.save_records(tid, OBJ, [
            {"id": x, "data": got[x].get("properties") or {}, "modified_at": got[x].get("updatedAt")} if x in got
            else {"id": x, "deleted": True} for x in part], read_at, link)
        yield done


def full_check(link, everything: bool = False, progress=None) -> dict:
    """Compare HubSpot's product ids and modified dates with the copy and repair every difference."""
    tid = link["tenant_id"]
    check, all_ = M.mark(tid, "needs_check"), M.mark(tid, "needs_all")
    everything = everything or bool(all_)
    names = [f["name"] for f in M.fields(tid, OBJ)]
    started = M.clock(tid)
    have = M.known(tid, OBJ)
    seen, need, after = set(), [], None
    while True:                                  # the list, not search: search stops at 10,000
        params = {"limit": 100, "properties": "hs_lastmodifieddate", "archived": "false"}
        if after:
            params["after"] = after
        d = _call(link, "GET", f"/crm/objects/{V}/{OBJ}", params=params)
        for p in d.get("results") or []:
            i = str(p["id"])
            if i in seen:
                continue
            seen.add(i)
            old = have.get(i)
            if everything or not old or old[1] or old[0] != _when(p.get("updatedAt")):
                need.append(i)
        after = ((d.get("paging") or {}).get("next") or {}).get("after")
        if progress:
            progress(stage="reading", read=len(seen))
        if not after:
            break
    changed = []
    for changed in _fetch_and_save(link, need, names):
        if progress:
            progress(stage="saving", read=len(seen), total=len(need), saved=len(changed))
    gone = [i for i, (_, deleted) in have.items() if not deleted and i not in seen]
    removed = M.save_records(tid, OBJ, [{"id": i, "deleted": True} for i in gone], started, link)
    # The copy is complete; its products are still to be brought into the business's products.
    M.set_state(tid, link, full_check_at=_iso(), checked_at=_iso(), needs_project=M.new_mark(),
                last_repair={"at": _iso(), "changed": len(changed), "removed": len(removed)})
    M.done(tid, "needs_check", check, link)       # a change that failed during this check keeps its own mark
    M.done(tid, "needs_all", all_, link)
    return {"total": len(seen), "changed": changed, "removed": removed}


# ── Match your fields ───────────────────────────────────────────────────────

# (key, what PhiXtra needs, must be chosen, tooltip, words to look for in the business's own fields)
NEEDS = [
    ("name", "Product name", True, "The product name customers see on the quotation", ()),
    ("sku", "SKU", False, "The product code. The best way to find the exact product", ()),
    ("price", "Unit price", True, "The price your AI Agent quotes. Check this one carefully", ()),
    ("description", "Description", False, "Helps your AI Agent find the right product", ()),
    ("cost", "Cost", False, "Shown to your staff only. Never sent to customers", ()),
    ("image", "Product image", False, "Used to match customer photos to your products", ()),
    ("size", "Size", False, "For example thread, length or diameter", ("size", "thread", "diameter", "dimension", "dimensions", "length")),
    ("colour", "Colour", False, "The field that holds the product's colour", ("colour", "color")),
    ("material", "Material", False, "What the product is made of", ("material",)),
    ("finish", "Finish", False, "For example a coating", ("finish", "coating")),
    ("unit", "Unit", False, "How the product is counted, for example each, box or metre", ("unit", "uom")),
]
STANDARD = {"name": "name", "sku": "hs_sku", "price": "price", "description": "description",
            "cost": "hs_cost_of_goods_sold", "image": "hs_images"}
DETAILS = ("size", "colour", "material", "finish", "unit")


def field_choices(tenant_id: int, key: str, fs: list) -> list:
    """The HubSpot fields that can be chosen for a line."""
    if key in ("price", "cost"):
        ok = lambda f: f["type"] == "number"
    elif key == "image":
        ok = lambda f: f["type"] == "string"
    else:
        ok = lambda f: f["type"] in ("string", "enumeration", "number")
    return [f for f in fs if ok(f) and (f["is_custom"] or not f["is_hidden"] or f["name"] == STANDARD.get(key))]


def suggest_map(tenant_id: int, settings: dict, fs: list) -> dict:
    """PhiXtra's suggestion. Only clear matches: anything else stays empty for the admin to choose."""
    names = {f["name"] for f in fs}
    out = {k: v for k, v in STANDARD.items() if v in names}
    old = "hs_price_" + (settings.get("price_currency") or "").lower()
    if len(old) == 12 and old in names:
        out["price"] = old
    used = set(out.values())
    for key, _, _, _, words in NEEDS:
        if not words:
            continue
        hits = [f for f in fs if f["is_custom"] and f["name"] not in used
                and set(re.findall(r"[a-z]+", (f["label"] or "").lower())) & set(words)
                and f["type"] in ("string", "enumeration", "number")]
        if len(hits) == 1:
            out[key] = hits[0]["name"]
            used.add(hits[0]["name"])
    return out


def clean_map(tenant_id: int, form, fs: list) -> tuple:
    """(map, problem) from the admin's choices."""
    out = {}
    for key, label, must, _, _ in NEEDS:
        v = (form.get("map_" + key) or "").strip()
        if v and v in {f["name"] for f in field_choices(tenant_id, key, fs)}:
            out[key] = v
        elif must:
            return None, f"Please choose the HubSpot field for {label}."
    return out, ""


def _map_problem(fmap: dict, fs: list) -> str:
    names = {f["name"] for f in fs}
    lost = [label for key, label, must, _, _ in NEEDS if must and fmap.get(key) not in names]
    return ("The HubSpot field you chose for " + " and ".join(lost) + " is no longer in HubSpot. "
            "Please choose it again in Match your fields.") if lost else ""


# ── the copied products become the business's products ───────────────────────

def _shown(f: dict, v) -> str:
    """A value as people see it in HubSpot (an option's label, not its code)."""
    v = "" if v is None else str(v).strip()
    if v and f.get("type") == "enumeration":
        labels = {str(o.get("value")): o.get("label") for o in f.get("options") or []}
        return ", ".join(str(labels.get(x) or x) for x in v.split(";") if x)
    return v


# HubSpot's own record keeping (ids, dates, who made it), and the raw price tiers (shown as prices): not a field
# the business filled in.
_RECORD = re.compile(r"^(createdate|hubspot_.*|hs_(createdate|lastmodifieddate|object_.*|created_by.*|updated_by.*|merged_object_ids"
                     r"|rich_text_description|tier_.*|all_.*|unique_.*|user_ids.*|read_only|was_imported))$")
_MONEY = re.compile(r"\b(?:prices?|costs?|margins?|mark-?up|profit)\b|^(?:trade|wholesale)$", re.I)
# HubSpot's own fields that describe the product to a buyer
_DESCRIBE = ("hs_product_type", "hs_product_classification", "recurringbillingfrequency", "hs_recurring_billing_period", "hs_url")


def shown_fields(fs: list, fmap: dict) -> list:
    """Every product field the business sees in HubSpot, its own first (27 Dec 2026, the owner's design:
    "Everything else appears as the business built it")."""
    used = set(fmap.values())
    return [f for f in fs if not _RECORD.match(f["name"]) and (not f["is_hidden"] or f["name"] in used)]


def ai_fields(fs: list, fmap: dict) -> list:
    """The fields nobody matched that your AI Agent reads too: the business's own ones and those that describe
    the product. Never a cost, a margin or another price."""
    used = set(fmap.values())
    return [f for f in shown_fields(fs, fmap) if f["name"] not in used and (f["is_custom"] or f["name"] in _DESCRIBE)
            and not _MONEY.search(f["label"] or "")]


def _plain(v: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", v or "")).strip()


def product_row(rec: dict, fmap: dict, by_name: dict, currency: str) -> dict:
    data = rec["data"] or {}
    val = lambda k: _shown(by_name.get(fmap.get(k), {}), data.get(fmap.get(k))) if fmap.get(k) else ""
    try:
        price = Decimal(str(data[fmap["price"]]).strip()) if data.get(fmap["price"]) not in (None, "") else None
        price = price if price is None or price.is_finite() else None
    except (ArithmeticError, ValueError):
        price = None
    m = re.fullmatch(r"hs_price_([a-z]{3})", fmap["price"])
    code = (m.group(1).upper() if m else currency) or ""
    tiers = None
    if (data.get("hs_pricing_model") or "flat").lower() != "flat":
        price = None                    # tiered: its price depends on the quantity, so no single price is shown
        tiers = T.read(data, code, currency)
    sku = val("sku")
    details = [(by_name[fmap[k]]["label"], val(k)) for k in DETAILS if fmap.get(k) in by_name and val(k)]
    more_facts = []
    for f in ai_fields(list(by_name.values()), fmap):
        v = _plain(_shown(f, data.get(f["name"])))
        if v and f["label"].lower() not in {a.lower() for a, _ in details + more_facts}:
            # A short value of the business's own is compared with photos and lists too, like the matched ones.
            (details if f["is_custom"] and len(v) <= 200 else more_facts).append((f["label"], v[:1000]))
    img = val("image").split(";")[0].strip()
    lines = ([f"SKU: {sku}"] if sku else []) + [f"{a}: {b}" for a, b in details + more_facts] + ([val("description")] if val("description") else [])
    inactive = not rec["deleted"] and (data.get("hs_status") or "active").lower() == "inactive"
    more = {**({"tiers": tiers} if tiers else {}), **({"inactive": True} if inactive else {})}
    return {
        "name": (val("name") or sku or "Product")[:255],
        "description": "\n".join(lines).strip(),
        "price": price if price is not None else 0,       # exactly as in HubSpot, every decimal
        "price_on_request": price is None,
        "currency": code or None,
        "is_active": not rec["deleted"] and not inactive,
        "image_url": img[:1000] if img.startswith("https://") else None,
        "attributes": json.dumps({"hubspot_sku": sku, "details": dict(details), **more}, sort_keys=True),
    }


def costs_for(tenant_id: int, currency: str):
    """{product id: its cost in HubSpot} for the staff's margin on the quotation page (25 Dec 2026). None = no
    margin to show: the products don't come from HubSpot, or no Cost field is matched. HubSpot keeps one unit
    cost, in the account's own currency, so a quotation in another currency gets {} (never a wrong margin).
    Read straight from the copied records: the cost is not kept with the product, so your AI Agent, the
    website and the buyer never get it."""
    with M.db(tenant_id) as (_, cur):
        cur.execute("SELECT settings FROM connections WHERE tenant_id=%s AND provider='hubspot' AND status='active'", (int(tenant_id),))
        s = (cur.fetchone() or {}).get("settings") or {}
        field = (s.get("field_map") or {}).get("cost")
        if s.get("products_from") != "hubspot" or not field:
            return None
        if (s.get("company_currency") or "") != (currency or "").upper():
            return {}
        cur.execute("""SELECT p.id::text AS id, r.data->>%s AS cost FROM products p
                         JOIN records r ON r.tenant_id=p.tenant_id AND r.object_type=%s AND p.source_ref='hubspot:' || r.external_id
                        WHERE p.tenant_id=%s AND p.source_ref LIKE 'hubspot:%%' AND NOT r.deleted""", (field, OBJ, int(tenant_id)))
        out = {}
        for x in cur.fetchall():
            try:
                v = Decimal((x["cost"] or "").strip())
                if v.is_finite() and v >= 0:
                    out[x["id"]] = float(v)
            except ArithmeticError:
                pass
        return out


def _names(cur, tenant_id: int, todo: list) -> dict:
    """{ref: name}. PhiXtra keeps each product name once per business, HubSpot doesn't: the second
    product gets its SKU after the name, or a number when it has none (owner's decision, 25 Dec 2026).
    todo = [(ref, wanted name, sku, row id or None, name now or None, deleted)]"""
    mine = {t[3] for t in todo if t[3]}
    cur.execute("SELECT id::text AS id, name FROM products WHERE tenant_id=%s", (tenant_id,))
    taken = {r["name"] for r in cur.fetchall() if r["id"] not in mine}
    out = {}
    # Products still in HubSpot choose first, then the one that has the plain name already.
    for ref, want, sku, _, now, deleted in sorted(todo, key=lambda t: (t[5], t[1] != t[4], len(t[0]), t[0])):
        ends = ([""] + ([f" ({sku})"] if sku and sku != want else []))
        n, name = 1, None
        while name is None or name in taken:
            end = ends.pop(0) if ends else f" ({(n := n + 1)})"
            name = want[:255 - len(end)] + end
        taken.add(name)
        out[ref] = name
    return out


def _save_products(cur, tenant_id: int, s: dict, fs: list, ids=None) -> dict:
    """Write the copied records into the products table. The caller holds the lock and saves."""
    fmap, by_name = s["field_map"], {f["name"]: f for f in fs}
    changed = removed = 0
    new, new_photo = [], []
    sql = "SELECT external_id, data, deleted FROM records WHERE tenant_id=%s AND object_type=%s"
    cur.execute(sql + (" AND external_id = ANY(%s)" if ids is not None else ""),
                (tenant_id, OBJ) + ((list(ids),) if ids is not None else ()))
    recs = cur.fetchall()
    cur.execute("""SELECT id::text AS id, source_ref, name, description, price, price_on_request, currency, is_active,
                          image_url, attributes FROM products WHERE tenant_id=%s AND source_ref LIKE 'hubspot:%%'""",
                (tenant_id,))
    have = {r["source_ref"]: r for r in cur.fetchall()}
    rows = {"hubspot:" + r["external_id"]: (r, product_row(r, fmap, by_name, s.get("company_currency") or ""))
            for r in recs if not r["deleted"] or "hubspot:" + r["external_id"] in have}
    if ids is not None:                           # a deleted product gives its name to a new one with the same name
        wanted = {w["name"] for r, w in rows.values() if not r["deleted"]}
        old = [ref[8:] for ref, o in have.items() if ref not in rows and not o["is_active"] and o["name"] in wanted]
        if old:
            cur.execute(sql + " AND external_id = ANY(%s) AND deleted", (tenant_id, OBJ, old))
            for r in cur.fetchall():
                rows["hubspot:" + r["external_id"]] = (r, product_row(r, fmap, by_name, ""))
    names = _names(cur, tenant_id, [
        (ref, have[ref]["name"] if r["deleted"] else w["name"], json.loads(w["attributes"])["hubspot_sku"],
         (have.get(ref) or {}).get("id"), (have.get(ref) or {}).get("name"), r["deleted"]) for ref, (r, w) in rows.items()])
    # Two products that swap names: the names are let go first.
    given = {names[ref] for ref in rows if (have.get(ref) or {}).get("name") != names[ref]}
    for ref in rows:
        o = have.get(ref)
        if o and o["name"] in given and names[ref] != o["name"]:
            cur.execute("UPDATE products SET name=%s WHERE id::text=%s", ("~" + o["id"], o["id"]))
    for ref, (r, want) in rows.items():
        old, want["name"] = have.get(ref), names[ref]
        if not old:
            new.append((tenant_id, want["name"], want["description"], want["price"], want["price_on_request"],
                        want["currency"], want["is_active"], want["image_url"], want["attributes"], ref))
        elif r["deleted"]:
            # Off the AI, kept so a quote that used it still makes sense. Deleted is not "inactive": it is no longer sold.
            if old["is_active"] or old["name"] != want["name"] or '"inactive"' in (old["attributes"] or ""):
                cur.execute("UPDATE products SET name=%s, is_active=FALSE, attributes=%s, updated_at=NOW() WHERE id::text=%s",
                            (want["name"], want["attributes"], old["id"]))
                removed += bool(old["is_active"])
        elif any((Decimal(old[k] or 0) != Decimal(v)) if k == "price" else (old[k] != v) for k, v in want.items()):
            cur.execute("""UPDATE products SET name=%s, description=%s, price=%s, price_on_request=%s, currency=%s,
                                  is_active=%s, image_url=%s, attributes=%s, updated_at=NOW() WHERE id::text=%s""",
                        (want["name"], want["description"], want["price"], want["price_on_request"], want["currency"],
                         want["is_active"], want["image_url"], want["attributes"], old["id"]))
            if want["currency"]:
                # The table empties the currency when only the price changes (a price typed by hand is in
                # the business's own currency). This price is in HubSpot's, so it is written again.
                cur.execute("UPDATE products SET currency=%s WHERE id::text=%s AND currency IS DISTINCT FROM %s",
                            (want["currency"], old["id"], want["currency"]))
            changed += 1
            if old["image_url"] != want["image_url"]:
                new_photo.append(f"man-{tenant_id}-{old['id']}")
    psycopg2.extras.execute_batch(cur, """
        INSERT INTO products (tenant_id, name, description, price, price_on_request, currency,
                              stock_quantity, is_active, image_url, attributes, source_ref, is_service)
        VALUES (%s,%s,%s,%s,%s,%s,0,%s,%s,%s,%s,FALSE)""", new, page_size=200)
    added = len(new)
    if ids is None:
        lost = [o["id"] for ref, o in have.items() if ref not in rows
                and (o["is_active"] or '"inactive"' in (o["attributes"] or ""))]
        if lost:
            cur.execute("""UPDATE products SET is_active=FALSE, attributes=(COALESCE(NULLIF(attributes, ''), '{}')::jsonb - 'inactive')::text,
                                  updated_at=NOW() WHERE id::text = ANY(%s)""", (lost,))
            removed += len(lost)
    _save_details(cur, tenant_id, {ref: w for ref, (r, w) in rows.items() if not r["deleted"]})
    cur.execute("SELECT COUNT(*) AS n FROM records WHERE tenant_id=%s AND object_type=%s AND NOT deleted", (tenant_id, OBJ))
    n = cur.fetchone()["n"]
    cur.execute("UPDATE connections SET settings = settings || %s WHERE tenant_id=%s",
                (psycopg2.extras.Json({"items_synced_at": _iso(), "items_count": n}), tenant_id))
    return {"added": added, "changed": changed, "removed": removed, "total": n, "photos": new_photo}


def _save_details(cur, tenant_id: int, wanted: dict):
    """The SKU and the details matched in Setup go straight into the list that photo and list matching
    reads (step 2, item 1, 25 Dec 2026): exactly as in HubSpot, nothing read or guessed by the AI.
    wanted = {source_ref: product_row}. A value a person typed in PhiXtra is never replaced."""
    if not wanted:
        return
    import photo_enquiries as PE
    cur.execute("SELECT id::text AS id, source_ref FROM products WHERE tenant_id=%s AND source_ref = ANY(%s)",
                (tenant_id, list(wanted)))
    keys = {f"p:{r['id']}": r["source_ref"] for r in cur.fetchall()}
    cur.execute("""SELECT product_key, name, value, source, updated_by FROM product_fit_details
                    WHERE tenant_id=%s AND product_key = ANY(%s)""", (tenant_id, list(keys)))
    have = {}
    for r in cur.fetchall():
        have.setdefault(r["product_key"], {})[r["name"].lower()] = r
    put, gone = [], []
    for key, ref in keys.items():
        a, now = json.loads(wanted[ref]["attributes"]), have.get(key, {})
        want = {}
        for n, v in ([("SKU", a["hubspot_sku"])] if a["hubspot_sku"] else []) + list(a["details"].items()):
            want.setdefault(n.lower(), (n, v))
        for i, (low, (n, v)) in enumerate(list(want.items())[:PE.MAX_DETAILS]):
            o = now.get(low)
            if not o or (o["source"] != "typed" and (o["value"], o["name"], o["updated_by"]) != (v, n, PE.HUBSPOT)):
                put.append((tenant_id, key, n, v, i, PE.HUBSPOT))
        gone += [(tenant_id, key, o["name"]) for low, o in now.items()
                 if low not in want and o["updated_by"] == PE.HUBSPOT and o["source"] != "typed"]
    psycopg2.extras.execute_batch(cur, """DELETE FROM product_fit_details WHERE tenant_id=%s AND product_key=%s AND name=%s
                                             AND source <> 'typed'""", gone, page_size=500)
    psycopg2.extras.execute_batch(cur, """
        INSERT INTO product_fit_details (tenant_id, product_key, name, value, source, position, updated_by)
        VALUES (%s, %s, %s, %s, 'app', %s, %s)
        ON CONFLICT (tenant_id, product_key, lower(name)) DO UPDATE
           SET name=EXCLUDED.name, value=EXCLUDED.value, source='app', position=EXCLUDED.position,
               updated_by=EXCLUDED.updated_by, updated_at=NOW()
         WHERE product_fit_details.source <> 'typed'""", put, page_size=500)


def _to_ai(tenant_id: int, photos=()):
    """The products as your AI Agent reads them. own_products_ai repairs a failure by itself (every 5 minutes)."""
    try:
        import own_products_ai
        own_products_ai.sync(tenant_id)
        if photos:                                # a new photo is learned again for matching
            with M.db(tenant_id) as (_, cur):
                cur.execute("UPDATE documents SET image_embedding=NULL WHERE tenant_id=%s AND id = ANY(%s)",
                            (tenant_id, list(photos)))
    except Exception as e:
        print(f"⚠️ hubspot products → AI {tenant_id}:", e)


def _know_currency(tenant_id: int, s: dict):
    """A price without its currency would be shown in the wrong one, so nothing is saved until it is known."""
    if s.get("company_currency") or re.fullmatch(r"hs_price_[a-z]{3}", (s.get("field_map") or {}).get("price") or ""):
        return
    if not H.learn_account(tenant_id):
        raise H.HubSpotError("temporary", "HubSpot didn't say which currency your prices are in. PhiXtra is trying again.")


def _open(cur, tenant_id: int, link) -> dict:
    """One change to the business's products at a time, for the connection it was started for."""
    cur.execute("SELECT pg_advisory_xact_lock(80301051, %s)", (tenant_id,))
    M._still_connected(cur, tenant_id, link, change=True)
    cur.execute("SELECT settings, sync_state FROM connections WHERE tenant_id=%s", (tenant_id,))
    return cur.fetchone()


def _to_drafts(tenant_id: int):
    """Quotations still waiting follow the new prices. A failure is repaired when the
    quotation is opened, saved or approved: each of them does the same check."""
    try:
        import quote_quotes
        quote_quotes.follow_prices(tenant_id)
    except Exception as e:
        print(f"⚠️ hubspot prices to waiting quotations {tenant_id}:", e)


def project(tenant_id: int, ids=None) -> dict:
    """Bring the copy (all of it, or these products) into the business's products."""
    tenant_id = int(tenant_id)
    link = H.active_link(tenant_id)
    s = (link or {}).get("settings") or {}
    was = M.mark(tenant_id, "needs_project") if link and ids is None else ""
    if link and ids is None and s.get("go_live_waiting") and (link.get("sync_state") or {}).get("full_check_at"):
        w = s["go_live_waiting"]                  # confirmed while the first import was still running
        return go_live(tenant_id, w["field_map"], w["who"])
    if not link or s.get("products_from") != "hubspot" or not s.get("field_map"):
        M.done(tenant_id, "needs_project", was, link)
        return {"skipped": True}
    _know_currency(tenant_id, s)
    fs = M.fields(tenant_id, OBJ)
    try:
        with M.db(tenant_id) as (_, cur):
            row = _open(cur, tenant_id, link)     # the fields as they are now, not as when this began
            s = row["settings"] or {}
            if s.get("products_from") != "hubspot":
                return {"skipped": True}
            problem = _map_problem(s["field_map"], fs)
            if ((row["sync_state"] or {}).get("map_problem") or "") != problem:
                cur.execute("UPDATE connections SET sync_state = sync_state || %s WHERE tenant_id=%s",
                            (psycopg2.extras.Json({"map_problem": problem or None}), tenant_id))
            # With a problem, the last good products are kept instead of losing their prices.
            got = {"skipped": True, "problem": problem} if problem else _save_products(cur, tenant_id, s, fs, ids)
    except M.Ended:
        return {"skipped": True, "ended": True}
    if not problem and (ids is None or got["added"] or got["changed"] or got["removed"]):
        _to_ai(tenant_id, got.pop("photos"))
        _to_drafts(tenant_id)
    M.done(tenant_id, "needs_project", was, link)
    return got


# ── the last check when staff approve a quotation (25 Dec 2026) ──────────────

LAST_CHECK_SECONDS = 10          # the owner's rule: no answer by then, and the approved quotation is still sent


def ask_now(tenant_id: int, product_ids: list) -> bool:
    """Read these products straight from HubSpot and bring any change into PhiXtra. False = HubSpot didn't
    answer in time (or refused): PhiXtra's own copy stands."""
    tenant_id = int(tenant_id)
    link = H.active_link(tenant_id)
    s = (link or {}).get("settings") or {}
    if s.get("products_from") != "hubspot" or not s.get("field_map"):
        return False
    with M.db(tenant_id) as (_, cur):
        cur.execute("""SELECT substr(source_ref, 9) AS x FROM products WHERE tenant_id=%s AND id::text = ANY(%s)
                          AND source_ref LIKE 'hubspot:%%'""", (tenant_id, list(product_ids)))
        ids = [r["x"] for r in cur.fetchall()]
    if not ids:
        return True
    names = [f["name"] for f in M.fields(tenant_id, OBJ)]
    read_at, until, got, box = M.clock(tenant_id), time.monotonic() + LAST_CHECK_SECONDS, {}, {}

    def read():
        try:
            for i in range(0, len(ids), 100):
                while True:
                    try:
                        d = H._call(link, "POST", f"/crm/objects/{V}/{OBJ}/batch/read",
                                    body={"properties": names, "inputs": [{"id": x} for x in ids[i:i + 100]]})
                        if any(e.get("category") != "OBJECT_NOT_FOUND" for e in d.get("errors") or []):
                            raise H.HubSpotError("temporary", "HubSpot couldn't read some products.")
                        break                     # not found = deleted in HubSpot
                    except H.HubSpotError as e:
                        if e.code != "temporary" or time.monotonic() + 1 >= until:
                            raise
                        time.sleep(1)
                got.update({str(p["id"]): p for p in d.get("results") or [] if p.get("id") and not p.get("archived")})
            box["ok"] = True
        except Exception as e:
            box["error"] = e

    t = threading.Thread(target=read, daemon=True, name="hubspot-last-check")
    t.start()
    t.join(max(0, until - time.monotonic()))
    if not box.get("ok"):
        print(f"⚠️ hubspot last check {tenant_id}: {box.get('error') or 'no answer in time'}")
        return False
    have = M.known(tenant_id, OBJ)
    rows = [{"id": x, "data": got[x].get("properties") or {}, "modified_at": got[x].get("updatedAt")} if x in got
            else {"id": x, "deleted": True} for x in ids]
    rows = [x for x in rows if x["id"] not in have or have[x["id"]] != (_when(x.get("modified_at")) if x["id"] in got
                                                                       else have[x["id"]][0], bool(x.get("deleted")))]
    if rows:
        M.save_records(tenant_id, OBJ, rows, read_at, link)
        project(tenant_id, [x["id"] for x in rows])
    return True


# ── one piece of work at a time for each business ───────────────────────────

class _Busy(Exception):
    pass


class _only_one:
    """Holds the business's sync lock (across both portal workers)."""
    def __init__(self, tenant_id):
        self.tid = int(tenant_id)

    def __enter__(self):
        self.conn = get_db_connection()
        self.conn.autocommit = True
        self.cur = self.conn.cursor()
        self.cur.execute("SELECT pg_try_advisory_lock(80301061, %s)", (self.tid,))
        if not self.cur.fetchone()[0]:
            self.conn.close()
            raise _Busy()

    def __exit__(self, *a):
        self.conn.close()                         # closing the connection lets the lock go


def sync(tenant_id: int, progress=None, everything: bool = False) -> dict:
    """Structure → subscription → products → PhiXtra's products."""
    with _only_one(tenant_id):
        link = H.active_link(tenant_id)
        if not link:
            return {"skipped": True}
        try:
            first = not (link.get("sync_state") or {}).get("full_check_at")
            H.learn_account(tenant_id)
            copy_structure(link)
            follow(link)
            got = full_check(link, everything=everything or first, progress=progress)
            if first:                             # the feed takes a short time to start
                M.set_state(tenant_id, link, extra_check_at=_iso(_now() + EXTRA_CHECK_AFTER))
            if progress:
                progress(stage="learning")
            res = project(tenant_id)              # if this fails, needs_project keeps it to be done again
        except M.Ended:
            return {"skipped": True, "ended": True}
        if res.get("ended"):
            return res
        M.clear_errors(tenant_id)
        H.save_settings(tenant_id, {"items_synced_at": _iso(), "items_count": got["total"]})
        return {"total": got["total"], "added": res.get("added", 0), "changed": res.get("changed", 0),
                "removed": res.get("removed", 0), "live": not res.get("skipped"), "problem": res.get("problem")}


def go_live(tenant_id: int, fmap: dict, who: str) -> dict:
    """The fields are confirmed: they are used straight away on the copy PhiXtra already has, without
    asking HubSpot for the products. Fields and products are saved together, or neither is (25 Dec 2026)."""
    tenant_id = int(tenant_id)
    link = H.active_link(tenant_id)
    if not link:
        raise H.HubSpotError("reconnect", "HubSpot isn't connected. Please connect HubSpot again.")
    m = re.fullmatch(r"hs_price_([a-z]{3})", fmap["price"])
    new = {"field_map": fmap, "field_map_by": who, "field_map_at": _iso(),
           "price_currency": m.group(1).upper() if m else "", "products_from": "hubspot"}
    fs = M.fields(tenant_id, OBJ)
    problem = _map_problem(fmap, fs)
    if problem:
        raise H.HubSpotError("bad", problem)
    was = M.mark(tenant_id, "needs_project")
    _know_currency(tenant_id, {**(link.get("settings") or {}), **new})
    import product_hold
    product_hold.ensure()
    try:
        with M.db(tenant_id) as (_, cur):
            row = _open(cur, tenant_id, link)
            s = row["settings"] or {}
            if not (row["sync_state"] or {}).get("full_check_at"):    # the first import is still running
                cur.execute("UPDATE connections SET settings = settings || %s, sync_state = sync_state || %s WHERE tenant_id=%s",
                            (psycopg2.extras.Json({"go_live_waiting": {"field_map": fmap, "who": who}}),
                             psycopg2.extras.Json({"needs_project": M.new_mark()}), tenant_id))
                return {"waiting": True}
            before = s.get("products_from") == "hubspot"
            s = {**s, **new}
            cur.execute("""UPDATE connections SET settings = (settings || %s) - 'go_live_waiting',
                                  sync_state = sync_state - 'map_problem', updated_at=NOW() WHERE tenant_id=%s""",
                        (psycopg2.extras.Json(new), tenant_id))
            if not before:                        # one place for products: the others are switched off but kept
                product_hold.hold(tenant_id, "hubspot", cur)
            got = _save_products(cur, tenant_id, s, fs)
    except M.Ended:
        raise H.HubSpotError("temporary", "The HubSpot connection changed. Please try again.")
    if not before and _stop_others(tenant_id):
        try:
            project(tenant_id)                    # names the other app's products had are free now
        except Exception as e:
            print(f"⚠️ hubspot go live names {tenant_id}:", e)
    _to_ai(tenant_id, got.pop("photos"))
    _to_drafts(tenant_id)
    M.done(tenant_id, "needs_project", was, link)
    return got


def _stop_others(tenant_id: int) -> bool:
    """One connected app's products at a time (21 Dec 2026). True if one of them was in use."""
    import bc_link, excel_link, gsheets_link, xero_link
    any_ = False
    for name, X, how in (("xero", xero_link, None), ("bc", bc_link, bc_link.stop_products),
                         ("excel", excel_link, excel_link.stop_products), ("gsheets", gsheets_link, gsheets_link.stop_products)):
        try:
            x = X.link_for(tenant_id)
            if not x or (x.get("settings") or {}).get("products_from") != name:
                continue
            any_ = True
            if how:
                how(tenant_id)
            else:
                X.save_settings(tenant_id, {"products_from": ""})
                X.remove_items(tenant_id)
        except Exception as e:
            print(f"⚠️ hubspot go live stop {name} products:", e)
    return any_


# ── following changes ───────────────────────────────────────────────────────

def _plain_error(e) -> str:
    """The problem in words for the sync status page."""
    code = getattr(e, "code", "")
    if code == "reconnect":
        return REFUSED
    if code == "permission":
        return str(e)[:300]
    if code == "temporary" or isinstance(e, requests.RequestException):
        return "HubSpot didn't answer. PhiXtra is trying again."
    return "Some changes couldn't be saved. PhiXtra is trying again."


REFUSED = "HubSpot refused PhiXtra's sign-in."


def _apply(tenant_id: int, events: list):
    """One business's events from the feed. Anything that fails is repaired by a full check."""
    link = H.active_link(tenant_id)
    events = [e for e in events if link and int(e.get("portalId") or 0) == int(link["account_id"] or 0)]
    if not events:                                # disconnected, or another account since this was read
        return
    try:
        names = [f["name"] for f in M.fields(tenant_id, OBJ)]
        if not names:
            return                                # the first import is still to come and reads everything
        last = {}
        for e in sorted(events, key=lambda e: str(e.get("occurredAt") or "")):
            last[str(e["objectId"])] = e.get("action")
        gone = [i for i, a in last.items() if a == "DELETE"]
        rest = [i for i, a in last.items() if a != "DELETE"]
        M.save_records(tenant_id, OBJ, [{"id": i, "deleted": True} for i in gone], M.clock(tenant_id), link)
        for _ in _fetch_and_save(link, rest, names):
            pass
        project(tenant_id, list(last))
        M.set_state(tenant_id, link, last_change_at=_iso())
    except M.Ended:
        pass
    except Exception as e:
        print(f"⚠️ hubspot changes {tenant_id}:", e)
        try:
            M.set_state(tenant_id, link, needs_check=M.new_mark(), error=str(e)[:300], error_at=_iso())
            M.note_error(_plain_error(e), tenant_id)
        except Exception as e2:
            print(f"⚠️ hubspot changes {tenant_id} not noted:", e2)


# Two pools, so a large import never holds up other businesses' changes.
_feed_pool = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="hubspot-feed")
_work_pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="hubspot-work")


def _feed_state(**kw):
    with M.db(system=True) as (_, cur):
        if kw:
            cur.execute("""INSERT INTO connector_state (provider, feed_pos, read_at, error)
                           VALUES ('hubspot', %(feed_pos)s, NOW(), NULL)
                           ON CONFLICT (provider) DO UPDATE SET feed_pos=EXCLUDED.feed_pos, read_at=NOW(), error=NULL""", kw)
            return kw
        cur.execute("SELECT feed_pos, read_at FROM connector_state WHERE provider='hubspot'")
        return dict(cur.fetchone() or {})


def _by_account() -> dict:
    with M.db(system=True) as (_, cur):
        cur.execute("SELECT tenant_id, account_id FROM connections WHERE provider='hubspot' AND status='active' AND account_id IS NOT NULL")
        out = {}
        for r in cur.fetchall():
            out.setdefault(int(r["account_id"]), []).append(r["tenant_id"])
        return out


def _all_need_check():
    with M.db(system=True) as (_, cur):
        cur.execute("UPDATE connections SET sync_state = sync_state || %s WHERE provider='hubspot' AND status='active'",
                    (psycopg2.extras.Json({"needs_check": M.new_mark()}),))


def read_feed() -> int:
    """Everything new in HubSpot's change feed. Returns how many product events were used."""
    accounts = _by_account()
    if not accounts:
        return 0
    st = _feed_state()
    pos, used = st.get("feed_pos"), 0
    if pos and st.get("read_at") and _now() - st["read_at"] > FEED_KEEPS:
        pos = None                                # away longer than HubSpot keeps changes
        _all_need_check()
    for _ in range(500):
        r = _feed_call("GET", f"{JOURNAL}/offset/{pos}/next" if pos else f"{JOURNAL}/earliest")
        if r.status_code == 204:
            break
        if r.status_code in (400, 404) and pos:   # HubSpot no longer knows this place in the feed
            pos = None
            _all_need_check()
            continue
        if r.status_code >= 300:
            raise H.HubSpotError("temporary", f"HubSpot's change feed answered with an error ({r.status_code}).")
        d = r.json()
        f = requests.get(d["url"], timeout=H.TIMEOUT)
        f.raise_for_status()
        todo, people = {}, {}
        for e in f.json().get("journalEvents") or []:
            if e.get("type") == "crmObject" and e.get("objectTypeId") in PEOPLE_IDS and accounts.get(int(e.get("portalId") or 0)):
                people.setdefault(int(e["portalId"]), []).append(e)
            if e.get("type") == "crmObject" and e.get("objectTypeId") == OBJ_ID and e.get("objectId"):
                for tid in accounts.get(int(e.get("portalId") or 0), []):
                    todo.setdefault(tid, []).append(e)
                    used += 1
        for acc, evs in people.items():
            import customer_sync as CS
            CS.tell("hubspot", acc, [i for e in evs for i in CS.hubspot_ids(e)])
        concurrent.futures.wait([_feed_pool.submit(_apply, tid, ev) for tid, ev in todo.items()])
        pos = d["currentOffset"]
        _feed_state(feed_pos=pos)                 # only now: an interrupted file is read again
    _feed_state(feed_pos=pos)
    return used


_checked = {"at": 0}


def _note_checked():
    """The feed was read: every connected account with nothing left to do is up to date as of now (kept once a minute)."""
    if time.time() - _checked["at"] < 60:
        return
    _checked["at"] = time.time()
    with M.db(system=True) as (_, cur):
        cur.execute("""UPDATE connections SET sync_state = sync_state || %s
                              || CASE WHEN sync_state->>'error' IS NULL THEN '{"errors": []}'::jsonb ELSE '{}'::jsonb END,
                              settings = settings || CASE WHEN settings->>'products_from'='hubspot' THEN %s ELSE '{}'::jsonb END
                        WHERE tenant_id IN (SELECT tenant_id FROM connections
                                             WHERE provider='hubspot' AND status='active' AND sync_state->>'full_check_at' IS NOT NULL
                                               AND """ + M._NOTHING_PENDING + """
                                               FOR UPDATE SKIP LOCKED)""",    # one business's long save holds up nobody else
                    (psycopg2.extras.Json({"checked_at": _iso()}), psycopg2.extras.Json({"items_synced_at": _iso()})))


# ── what is due ─────────────────────────────────────────────────────────────

def _due(st: dict) -> str:
    now = _now()
    err = _when(st.get("error_at"))
    if err and now - err < RETRY_AFTER and st.get("error"):
        return ""
    full = _when(st.get("full_check_at"))
    extra = _when(st.get("extra_check_at"))
    if not full or st.get("needs_check") or (extra and now >= extra):
        return "full"
    if st.get("needs_all"):
        return "structure"
    if st.get("needs_project"):
        return "project"
    if now - full > timedelta(hours=26) or (now.hour in NIGHT_HOURS and now - full > timedelta(hours=12)):
        return "full"
    feed = _when(st.get("feed_problem"))
    if feed and now - feed > RETRY_AFTER:
        return "structure"
    at = _when(st.get("structure_at"))
    return "structure" if not at or now - at > STRUCTURE_EVERY else ""


def _work(tenant_id: int, what: str):
    try:
        if what == "full":
            extra = M.state(tenant_id).get("extra_check_at")
            sync(tenant_id)
            if extra and _now() >= _when(extra):
                M.done(tenant_id, "extra_check_at", extra)       # done, only after it worked
            return
        if what == "project":
            project(tenant_id)
            M.clear_errors(tenant_id)
            return
        with _only_one(tenant_id):
            link = H.active_link(tenant_id)
            if not link:
                return
            copy_structure(link)
            follow(link)
            if M.mark(tenant_id, "needs_all"):
                full_check(link)                  # fill in the new field on every product
            if M.mark(tenant_id, "needs_project"):
                project(tenant_id)
            M.clear_errors(tenant_id)
    except (_Busy, M.Ended):
        pass
    except Exception as e:
        print(f"⚠️ hubspot sync {tenant_id}:", e)
        M.set_state(tenant_id, error=str(e)[:300], error_at=_iso())
        M.note_error(_plain_error(e), tenant_id)


_running = {}


def _schedule():
    with M.db(system=True) as (_, cur):
        cur.execute("""SELECT tenant_id, settings, sync_state FROM connections WHERE provider='hubspot' AND status='active'""")
        rows = cur.fetchall()
    for r in rows:
        tid, s = r["tenant_id"], r["settings"] or {}
        if _running.get(tid) and not _running[tid].done():
            continue
        if s.get("products_from") == "hubspot" and not s.get("field_map"):
            # Connected before "Match your fields" existed: same fields as before, so nothing stops.
            fmap = {k: v for k, v in STANDARD.items() if k != "cost"}
            if s.get("price_currency"):
                fmap["price"] = "hs_price_" + s["price_currency"].lower()
            H.save_settings(tid, {"field_map": fmap})
        what = _due(r["sync_state"] or {})
        if what:
            _running[tid] = _work_pool.submit(_work, tid, what)


def _loop():
    time.sleep(20)
    while True:
        conn = None
        try:
            M.ensure_tables()
            conn = get_db_connection()
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute("SELECT pg_try_advisory_lock(80301062)")
            if cur.fetchone()[0] and H.configured():
                last = 0
                while True:                       # this worker is the one reader for all businesses
                    cur.execute("SELECT 1")       # still holding the lock?
                    try:
                        read_feed()
                        _note_checked()
                    except Exception as e:
                        print("⚠️ hubspot change feed:", e)
                        M.note_error(_plain_error(e))
                        time.sleep(15)
                    if time.time() - last > 30:
                        last = time.time()
                        _schedule()
                    time.sleep(FEED_EVERY)
        except Exception as e:
            print("⚠️ hubspot mirror loop:", e)
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
        time.sleep(30)


def start():
    if os.getenv("HUBSPOT_MIRROR", "on") != "off" and not getattr(threading, "_phixtra_hubspot_mirror", False):
        threading._phixtra_hubspot_mirror = True  # type: ignore[attr-defined]
        threading.Thread(target=_loop, daemon=True).start()
