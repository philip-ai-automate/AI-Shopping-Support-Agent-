"""
quote_quotes.py — PhiXtra quotations, Part B (31 Oct 2026): making a
quotation from a request and sending it. Mock-up
https://claude.ai/artifact/PKhjF22chVUgXF9mFNaomK sections 3 and 5
(user: "start b").

For businesses whose Quotation settings say "In PhiXtra". "Make quotation"
on a request fills a draft from the request and the product list; the
salesperson sets every price; PhiXtra checks it (never sets a price), makes
the PDF in the business's design (quote_design) and sends it by email (from
PhiXtra's mail service in the business's name, replies to the salesperson)
or WhatsApp (a document, inside the buyer's 24-hour window). Sending records
"Quote sent" on the request by itself, so follow-ups and the AI reading the
buyer's answer (Phase 3) carry on as before. The quotation is English; the
covering message is in the buyer's language.
"""
import html as _html
import json
import re
from datetime import date, datetime, timedelta

import psycopg2.extras

from db import get_db_connection
import data_crypto   # message words encrypted at rest (10 Nov 2026)
import quote_design as qd
import selling_currency
import quote_requests as qr

MAX_LINES = 1000
TAX_DEFAULT = {"name": "VAT", "rate": 0, "reason": ""}


def _db():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


_tables_ok = False


def ensure_tables():
    global _tables_ok
    if _tables_ok:
        return
    conn, cur = _db()
    try:
        cur.execute("SELECT to_regclass('quotations') IS NOT NULL AS ok")
        if not cur.fetchone()["ok"]:
            cur.execute("SET lock_timeout = '5s'")
            cur.execute("""CREATE TABLE IF NOT EXISTS quotations (
                               id           BIGSERIAL PRIMARY KEY,
                               tenant_id    INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                               request_id   BIGINT REFERENCES quote_requests(id) ON DELETE SET NULL,
                               number       VARCHAR(40) NOT NULL,
                               version      INTEGER NOT NULL DEFAULT 1,
                               status       VARCHAR(12) NOT NULL DEFAULT 'draft',
                               data         JSONB NOT NULL DEFAULT '{}'::jsonb,
                               total        NUMERIC(14,2),
                               currency     VARCHAR(3),
                               valid_until  DATE,
                               pdf          BYTEA,
                               sent_at      TIMESTAMPTZ,
                               sent_via     VARCHAR(12),
                               sent_to      VARCHAR(255),
                               sent_by      VARCHAR(200),
                               created_by   VARCHAR(200),
                               created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                               updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                               UNIQUE (tenant_id, number, version))""")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_quotations_request ON quotations (request_id, version DESC)")
            conn.commit()
        # Part C: the order made in Products & Orders when the quotation is won.
        cur.execute("""SELECT 1 FROM information_schema.columns
                        WHERE table_name='quotations' AND column_name='order_id'""")
        if not cur.fetchone():
            cur.execute("SET lock_timeout = '5s'")
            cur.execute("ALTER TABLE quotations ADD COLUMN IF NOT EXISTS order_id VARCHAR(36)")
            conn.commit()
        # The language the quotation was sent in (2026-11-12): quote follow-ups use it.
        cur.execute("""SELECT 1 FROM information_schema.columns
                        WHERE table_name='quotations' AND column_name='sent_lang'""")
        if not cur.fetchone():
            cur.execute("SET lock_timeout = '5s'")
            cur.execute("ALTER TABLE quotations ADD COLUMN IF NOT EXISTS sent_lang VARCHAR(5)")
            conn.commit()
        _tables_ok = True
    except Exception as e:
        conn.rollback()
        print("⚠️ quotations tables:", e)
    finally:
        cur.close(); conn.close()


def is_on(tenant_id: int) -> bool:
    return qr.allowed(tenant_id) and qr.settings(tenant_id).get("maker") == "phixtra"


# ── numbers ─────────────────────────────────────────────────────────────────

def _take_number(cur, tenant_id: int) -> str:
    """The next quotation number, never reused (a deleted draft leaves a gap)."""
    qd.ensure_tables()
    cur.execute("SELECT settings FROM quote_design WHERE tenant_id=%s FOR UPDATE", (tenant_id,))
    r = cur.fetchone()
    s = qd.clean(r["settings"] if r else {})
    n = int(s["next_number"])
    num = qd.number_text(s, n, date.today().year)
    while True:     # someone may have typed a "next number" already used
        cur.execute("SELECT 1 FROM quotations WHERE tenant_id=%s AND number=%s LIMIT 1", (tenant_id, num))
        if not cur.fetchone():
            break
        n += 1
        num = qd.number_text(s, n, date.today().year)
    s["next_number"] = n + 1
    if r:
        cur.execute("UPDATE quote_design SET settings=%s, updated_at=NOW() WHERE tenant_id=%s",
                    (psycopg2.extras.Json(s), tenant_id))
    else:
        cur.execute("INSERT INTO quote_design (tenant_id, settings) VALUES (%s,%s)", (tenant_id, psycopg2.extras.Json(s)))
    return num


# ── the draft ───────────────────────────────────────────────────────────────

def _person(cur, tenant_id: int, key: str, label: str) -> dict:
    """The salesperson as shown on the quotation: name, email, phone."""
    out = {"name": label or "", "email": "", "phone": ""}
    key = key or ""
    if key.startswith("team:") and key[5:].isdigit():
        cur.execute("""SELECT first_name, last_name, name, email, alert_phone FROM team_members
                        WHERE id=%s AND tenant_id=%s""", (int(key[5:]), tenant_id))
        t = cur.fetchone()
        if t:
            out = {"name": (f"{t['first_name'] or ''} {t['last_name'] or ''}").strip() or t["name"],
                   "email": t["email"] or "", "phone": t["alert_phone"] or ""}
    elif key.startswith("owner:") and key[6:].isdigit():
        cur.execute("SELECT first_name, last_name, email FROM customers WHERE id=%s AND tenant_id=%s",
                    (int(key[6:]), tenant_id))
        c = cur.fetchone()
        if c:
            out = {"name": (f"{c['first_name'] or ''} {c['last_name'] or ''}").strip() or label or "",
                   "email": c["email"] or "", "phone": ""}
    return out


def for_request(tenant_id: int, request_id: int) -> list:
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, number, version, status, total, currency, valid_until, sent_at, sent_via, created_at, updated_at
                         FROM quotations WHERE tenant_id=%s AND request_id=%s ORDER BY version DESC, id DESC""",
                    (tenant_id, request_id))
        return cur.fetchall()
    finally:
        cur.close(); conn.close()


def get(tenant_id: int, qid: int):
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, tenant_id, request_id, number, version, status, data, total, currency, valid_until,
                              sent_at, sent_via, sent_to, sent_by, created_by, created_at, updated_at,
                              (pdf IS NOT NULL) AS has_pdf
                         FROM quotations WHERE id=%s AND tenant_id=%s""", (qid, tenant_id))
        return cur.fetchone()
    finally:
        cur.close(); conn.close()


def first_data(cur, tenant_id: int, req: dict, s: dict, actor: dict, valid_until: date = None) -> dict:
    """The contents of a request's first quotation. Saves nothing (also used by agent_test.py)."""
    products = qr.products_for(tenant_id, [ln.get("product_id") for ln in req["lines"]])
    lines, waiting = [], []
    for ln in req["lines"]:
        if ln.get("fit") == "held":
            # phase 5 (C): an item the customer is still checking stays off the quotation
            waiting.append(f"Item {ln.get('n')} ({ln.get('what') or 'an item'}): we'll add this once you "
                           f"confirm the {(ln.get('missing') or 'detail').lower()}.")
            continue
        p = products.get(ln.get("product_id"))
        if ln.get("mto"):
            # Autonomous RFQ Agent (17 Dec 2026): made to the customer's details;
            # no list price, the team types it (Part 1).
            import rfq_agent as _rfq
            # Part 2: the price from the product's price rules, when it has them
            rp = ln.get("price") if ln.get("price_by") == "rules" else None
            lines.append({"product_id": ln.get("product_id"), "name": ln["name"], "code": (p or {}).get("sku") or "",
                          "qty": ln.get("qty") or 0, "unit": ln.get("unit") or "", "list_price": rp,
                          "price": rp, "disc": 0, "note": _rfq.details_text(ln) or (ln.get("note") or ""),
                          "mto": True, "details": ln.get("details") or {},
                          **({"price_by": "rules"} if rp is not None else {})})
            continue
        lines += priced(dict({"product_id": ln.get("product_id"), "name": ln["name"], "code": (p or {}).get("sku") or "",
                      "qty": ln.get("qty") or 0, "unit": ln.get("unit") or "", "list_price": None, "price": None,
                      "variant_id": ln.get("variant_id"),
                      "disc": 0, "note": quotation_note(ln)}, **photo_keys(ln)), p)
    cur.execute("""SELECT data->'tax' AS tax FROM quotations WHERE tenant_id=%s AND status='sent'
                    ORDER BY sent_at DESC LIMIT 1""", (tenant_id,))
    last = cur.fetchone()
    import rfq_agent as _rfq
    data = {"lines": lines, "charges": _rfq.rules_charges(req["lines"]), "tax": dict((last or {}).get("tax") or TAX_DEFAULT, by="last"),
            "valid_until": (valid_until or date.today() + timedelta(days=s["valid_days"])).isoformat(),
            "deliver_place": req.get("deliver_to") or "", "deliver_terms": "",
            "note": "\n".join(waiting), "plan": [], "prepared_by": _person(cur, tenant_id, req.get("assigned_key"),
                                                           req.get("assigned_to") or actor["label"])}
    _told = _rfq.rules_told(req["lines"])
    if _told is not None:
        data["rules_total"] = _told     # what the price rules gave (the chat price on Growth and Scale)
    return data


def start(tenant_id: int, req: dict, actor: dict, valid_until: date = None) -> int:
    """The request's draft quotation (made now from the request if there is none).
    valid_until: the new date when an extension makes the new version."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT pg_advisory_xact_lock(80301033, %s)", (tenant_id,))
        cur.execute("""SELECT id FROM quotations WHERE tenant_id=%s AND request_id=%s AND status='draft'
                        ORDER BY id DESC LIMIT 1""", (tenant_id, req["id"]))
        r = cur.fetchone()
        if r:
            if valid_until:
                cur.execute("""UPDATE quotations SET data = jsonb_set(data, '{valid_until}', to_jsonb(%s::text)),
                                      valid_until=%s, updated_at=NOW() WHERE id=%s""",
                            (valid_until.isoformat(), valid_until, r["id"]))
            conn.commit()
            return r["id"]
        cur.execute("""SELECT number, version, data, currency FROM quotations WHERE tenant_id=%s AND request_id=%s
                        ORDER BY version DESC LIMIT 1""", (tenant_id, req["id"]))
        prev = cur.fetchone()
        s = qd.get(tenant_id)
        if prev:
            # A new version of the quotation already sent: same number, its lines.
            number, version, data = prev["number"], prev["version"] + 1, dict(prev["data"])
            # The AI Agent's draft belongs to the version it made (review 10 Nov 2026):
            # a new version starts without its message, marks or "start again" copy.
            data.pop("ai_draft", None)
            data.pop("approval", None)   # a new version needs its own approval
            data.pop("price_changes", None)
            for k in ("reminders", "ai_sent", "sent_text_enc"):      # they belong to the version that was sent
                data.pop(k, None)
            for ln in data.get("lines") or []:
                for k in ("ai", "ai_suggest", "ai_suggest_why"):
                    ln.pop(k, None)
            for row in (data.get("charges") or []) + (data.get("plan") or []):
                row.pop("ai", None)
            for x in data.get("qa") or []:
                x["ai"] = False
            data["valid_until"] = (valid_until or date.today() + timedelta(days=s["valid_days"])).isoformat()
        else:
            number, version = _take_number(cur, tenant_id), 1
            data = first_data(cur, tenant_id, req, s, actor, valid_until)
        currency = req.get("currency")
        if not prev:
            # Shopify Part 5: a recognised trade customer's own site prices.
            currency = apply_shopify(tenant_id, data, req) or currency
        settle_tax(data)
        cur.execute("""INSERT INTO quotations (tenant_id, request_id, number, version, status, data, currency,
                                               valid_until, created_by)
                       VALUES (%s,%s,%s,%s,'draft',%s,%s,%s,%s) RETURNING id""",
                    (tenant_id, req["id"], number, version, psycopg2.extras.Json(data),
                     currency if not prev else (prev.get("currency") or req.get("currency")),
                     data["valid_until"], actor["label"]))
        qid = cur.fetchone()["id"]
        qr._event(cur, req["id"], f"Quotation {number}{' v%d' % version if version > 1 else ''} started", actor["label"])
        conn.commit()
    finally:
        cur.close(); conn.close()
    try:
        follow_prices(tenant_id, qid)       # a new version starts from the prices sent before
    except Exception as e:
        print(f"⚠️ quotation {qid} HubSpot prices:", e)
    return qid


def quotation_note(ln: dict) -> str:
    """What the customer may see under a line (phase 5). A line from the
    customer's photos shows only its "Based on" words; the team's own notes
    (team to confirm, not found, on hold) never reach the quotation."""
    if not ln.get("fit"):
        return "" if photo_note(ln.get("note")) else (ln.get("note") or "")
    if ln["fit"] == "confirmed" and ln.get("based_on"):
        return "Based on: " + ln["based_on"]
    if ln["fit"] == "option" and ln.get("option") == "B":
        return "Alternative to Option A, not in the total. Please confirm which one before ordering"
    if ln["fit"] == "option":
        return f"Please confirm the {ln.get('missing') or 'option'} before ordering"
    return ""


PHOTO_NOTE_START = ("Based on:", "Team to confirm", "On hold:", "Not found in the range", "None of the options fits",
                    "Option A:", "Option B:", "Quote both:")


def settle_tax(d: dict):
    """The quotation's tax from the VAT column of the business's sheet (27 Dec 2026). A line's "vat" is its product's
    rate. tax "by": "sheet" = from those rates, "last" = as on the last quotation sent; gone once staff type a rate,
    which then holds for every line. The rate for charges, and for a line without one, is the highest."""
    t = d.get("tax") or {}
    if t.get("by") not in ("sheet", "last"):
        return
    rates = [ln["vat"] for ln in d.get("lines") or [] if ln.get("vat") is not None]
    if rates:
        name = next((ln.get("vat_name") for ln in d["lines"] if ln.get("vat") is not None), "") or "VAT"
        d["tax"] = {"name": name, "rate": max(rates), "reason": t.get("reason") or "" if t["by"] == "sheet" else "", "by": "sheet"}
    elif t["by"] == "sheet":
        d["tax"] = dict(t, by="last")


def line_vat(d: dict, ln: dict):
    """This line's own rate, or None (the quotation's rate)."""
    return ln.get("vat") if (d.get("tax") or {}).get("by") == "sheet" else None


def _put_vat(ln: dict, p) -> bool:
    """The product's VAT rate on its line. True = it changed."""
    import sheet_columns
    v, name = (p["vat"], p.get("vat_name")) if "vat" in p else sheet_columns.vat_of(p)
    was = ln.get("vat")
    if v is None:
        ln.pop("vat", None); ln.pop("vat_name", None)
    else:
        ln.update(vat=v, vat_name=name or "VAT")
    return was != v


def _fill_vat(tenant_id: int, d: dict):
    """The lines as the editor sent them get their products' rates."""
    ids = list({str(x["product_id"]) for x in d.get("lines") or [] if x.get("product_id")})
    ps = qr.products_for(tenant_id, ids) if ids and (d.get("tax") or {}).get("by") else {}
    for ln in d.get("lines") or []:
        if ln.get("product_id") in ps:
            _put_vat(ln, ps[ln["product_id"]])


def priced(ln: dict, p) -> list:
    """The line(s) with the business's price (_priced), and the VAT rate of a product from a sheet."""
    out = _priced(ln, p)
    if p:
        for x in out:
            _put_vat(x, p)
    return out


def _priced(ln: dict, p) -> list:
    """A new quotation line with the business's price. HubSpot price tiers (25 Dec 2026): the price is
    the one for the quantity; graduated becomes one line for each tier the quantity reaches.
    Stairstep (one fixed price for the whole range) is one line: the quantity in its name, 1 × the price."""
    if ln.get("fixed"):          # a line that was a fixed price before: back to what was asked for
        ln = dict(ln, qty=ln["fixed"].get("qty"), unit=ln["fixed"].get("unit") or "")
    ln = {k: v for k, v in ln.items() if k not in ("fixed", "tier")}
    if (p or {}).get("options"):      # a store product with options (26 Dec 2026)
        import store_options
        return [store_options.on_quote_line(ln, p)]
    t = (p or {}).get("tiers")
    if t and t["model"] == "stairstep":
        import price_tiers
        ps = price_tiers.parts(t, ln.get("qty"))
        if ps:
            q, unit = ps[0]["qty"], ln.get("unit") or ""
            n = f"{int(q):,}" if q == int(q) else f"{q:,}"
            return [dict(ln, name=f"{ln['name']}, {n}" + (f" {unit}" if unit else ""), qty=1, unit="",
                         list_price=ps[0]["price"], price=ps[0]["price"], fixed={"qty": q, "unit": unit})]
    if t and t["model"] == "graduated":
        import price_tiers
        ps = price_tiers.parts(t, ln.get("qty"))
        if len(ps) > 1:
            return [dict(ln, qty=x["qty"], list_price=x["price"], price=x["price"], **({"tier": x["i"]} if x["i"] else {}))
                    for x in ps]
    price = qr.list_price(p, ln.get("qty"))
    return [dict(ln, list_price=price, price=price)]


def photo_note(note) -> bool:
    """A note written for the team from the customer's photos (never for the customer)."""
    return str(note or "").startswith(PHOTO_NOTE_START)


def photo_keys(ln: dict) -> dict:
    """The photo facts a quotation line keeps (Option A / B, which item)."""
    out = {}
    if ln.get("fit") in ("confirmed", "option", "team", "not_found"):
        out["fit"] = ln["fit"]
        if ln.get("option") in ("A", "B") and ln["fit"] == "option":
            out["option"] = ln["option"]
        if str(ln.get("n") or "").isdigit():
            out["photo_n"] = int(ln["n"])
            if str(ln.get("enquiry_id") or "").isdigit():
                out["photo_set"] = int(ln["enquiry_id"])     # each set of photos numbers its items from 1
    return out


def replace_line(tenant_id: int, request_id: int, old_name: str, new: dict) -> bool:
    """The team checked which product fits (phase 5): the draft quotation's line
    for that item becomes the chosen product."""
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, request_id, number, version, data, currency, sent_at, created_at FROM quotations
                        WHERE tenant_id=%s AND request_id=%s AND status='draft'
                        ORDER BY id DESC LIMIT 1 FOR UPDATE""", (tenant_id, request_id))
        q = cur.fetchone()
        if not q:
            conn.commit()
            return False
        d = dict(q["data"])
        hit = False
        for i, ln in enumerate(d.get("lines") or []):
            if not ln.get("product_id") and (ln.get("name") == old_name or (
                    ln.get("fit") == "team" and new.get("n") is not None and ln.get("photo_n") == new.get("n"))):
                p = qr.products_for(tenant_id, [new.get("product_id")]).get(new.get("product_id")) if new.get("product_id") else None
                d["lines"][i:i + 1] = priced(
                    dict({k: v for k, v in ln.items() if k not in ("ai", "ai_suggest", "ai_suggest_why")},
                         product_id=new.get("product_id"), name=new["name"], code=(p or {}).get("sku") or "",
                         variant_id=new.get("variant_id"), note=quotation_note(new), **photo_keys(new)), p)
                hit = True
                break
        if hit:
            total = to_doc(tenant_id, {**q, "data": d}, qd.get(tenant_id), req={})["total"]
            cur.execute("UPDATE quotations SET data=%s, total=%s, updated_at=NOW() WHERE id=%s",
                        (psycopg2.extras.Json(d), total, q["id"]))
        conn.commit()
        return hit
    finally:
        cur.close(); conn.close()


def _new_quantity(d: dict, req_lines: list, products: dict) -> tuple:
    """(data, [names changed], [names that couldn't be], [names whose typed price was replaced]): the lines of
    these request lines at their new quantity. A price a person typed stays, except where one price can't be
    carried over (a fixed price for a range, or one price per tier): then it's the business's own price."""
    import rfq_agent
    d = json.loads(json.dumps(d))
    done, missed, replaced = [], [], []
    num = lambda v: None if v in (None, "") else round(float(v), 10)   # noqa: E731
    for rl in req_lines:
        pid, nm = rl.get("product_id"), (rl.get("name") or "").strip().lower()
        olds = [x for x in d.get("lines") or [] if (x.get("product_id") == pid if pid else
                                                    not x.get("product_id") and (x.get("name") or "").strip().lower() == nm)]
        if rl.get("variant_id") and any(x.get("variant_id") == rl["variant_id"] for x in olds):
            olds = [x for x in olds if x.get("variant_id") == rl["variant_id"]]
        if not olds or (len(olds) > 1 and not any(x.get("tier") for x in olds)):
            missed.append(rl["name"])
            continue
        o, p = olds[0], products.get(pid)
        if rl.get("mto"):
            rp = rl.get("price") if rl.get("price_by") == "rules" else None
            news = [{**{k: v for k, v in o.items() if k not in ("price_by", "ai")}, "qty": rl["qty"], "list_price": rp, "price": rp,
                     **({"price_by": "rules"} if rp is not None else {})}]
        elif not p or o.get("variant_id") or p.get("options"):
            news = [dict(o, qty=rl["qty"])]              # Shopify variants: refreshed after this
        else:
            typed = any(num(x.get("price")) != num(x.get("list_price")) for x in olds)
            base = {k: v for k, v in o.items() if k not in ("ai", "qty_fixed", "fixed", "tier")}
            if o.get("fixed"):
                base.update(name=p["name"], unit=o["fixed"].get("unit") or "")
            news = priced(dict(base, qty=rl["qty"]), p)
            if typed and len(olds) == 1 and len(news) == 1 and not o.get("fixed") and not news[0].get("fixed"):
                news[0]["price"] = o.get("price")
                if o.get("ai"):
                    news[0]["ai"] = o["ai"]
            elif typed:
                replaced.append(rl["name"])
        at = next(i for i, x in enumerate(d["lines"]) if x is o)
        d["lines"] = [x for x in d["lines"] if not any(x is y for y in olds)]
        d["lines"][at:at] = news
        done.append(rl["name"])
    return d, done, missed, replaced


def choose_options(tenant_id: int, request_id: int, req_lines: list, actor: dict):
    """The buyer said which option of a store product they want: its line on the draft gets that option's price
    and code, and the earlier approval no longer counts. Returns the draft's id when it changed."""
    products = qr.products_for(tenant_id, [ln["product_id"] for ln in req_lines])
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, request_id, number, version, data, currency, sent_at, created_at FROM quotations
                        WHERE tenant_id=%s AND request_id=%s AND status='draft' ORDER BY id DESC LIMIT 1 FOR UPDATE""",
                    (tenant_id, request_id))
        q = cur.fetchone()
        d, done = json.loads(json.dumps(q["data"])) if q else {}, []
        for rl in req_lines:
            mine = [i for i, x in enumerate(d.get("lines") or []) if x.get("product_id") == rl["product_id"]]
            if len(mine) != 1 or d["lines"][mine[0]].get("variant_id") == rl["variant_id"]:
                continue
            o = {k: v for k, v in d["lines"][mine[0]].items() if k != "ai"}
            if (o.get("shopify") or {}).get("store") or not o.get("shopify"):
                new = priced(dict(o, variant_id=rl["variant_id"]), products.get(rl["product_id"]))[0]
            else:
                new = dict(o, variant_id=rl["variant_id"], price=None)      # the company's own Shopify prices: read again below
            d["lines"][mine[0]] = new
            done.append(rl["name"])
        if done:
            d.pop("approval", None)
            d.pop("ai_draft", None)      # its message was written without the option
            total = to_doc(tenant_id, {**q, "data": d}, qd.get(tenant_id), req={})["total"]
            cur.execute("UPDATE quotations SET data=%s, total=%s, updated_at=NOW() WHERE id=%s", (psycopg2.extras.Json(d), total, q["id"]))
            qr._event(cur, request_id, "Your AI Agent put the option the buyer chose on the draft quotation: " + ", ".join(done), actor["label"])
        conn.commit()
    finally:
        cur.close(); conn.close()
    if done and (d.get("shopify_site") or {}).get("location_id"):
        refresh_shopify(tenant_id, q["id"])
    return q["id"] if done else None


def change_quantities(tenant_id: int, request_id: int, keys: list, actor: dict) -> dict:
    """The customer changed how many they want (25 Dec 2026). The draft quotation gets the request's new
    quantity; when the quotation was already sent, a new version does. The earlier approval no longer
    counts (the caller asks again). Returns {qid, changed, new_version}."""
    req = qr.get(tenant_id, request_id)
    rows = [ln for ln in req["lines"] if qr._line_id(ln) in keys and ln.get("qty")]
    products = qr.products_for(tenant_id, [ln.get("product_id") for ln in rows if ln.get("product_id")])
    has_draft = next((x for x in for_request(tenant_id, request_id) if x["status"] == "draft"), None)
    if not has_draft:
        last = for_request(tenant_id, request_id)[0]
        if not _new_quantity(get(tenant_id, last["id"])["data"], rows, products)[1]:
            qr._qty_event(tenant_id, request_id, "Your AI Agent couldn't find " + ", ".join(ln["name"] for ln in rows)
                          + " on the quotation, so no new version was made. Please make it.")
            return {"qid": None, "changed": False, "new_version": False}
    qid = has_draft["id"] if has_draft else start(tenant_id, req, actor)
    conn, cur = _db()
    try:
        cur.execute("SELECT id, request_id, number, version, data, currency, sent_at, created_at FROM quotations "
                    "WHERE id=%s AND status='draft' FOR UPDATE", (qid,))
        q = cur.fetchone()
        if not q:
            conn.commit()
            return {"qid": None, "changed": False, "new_version": False}
        d, done, missed, replaced = _new_quantity(q["data"], rows, products)
        if done:
            if any(ln.get("mto") for ln in rows):
                import rfq_agent
                d["charges"] = [c for c in d.get("charges") or [] if not c.get("rules")] + rfq_agent.rules_charges(req["lines"])
                told = rfq_agent.rules_told(req["lines"])
                d.pop("rules_total", None)
                if told is not None:
                    d["rules_total"] = told
            d.pop("approval", None)
            d.pop("ai_draft", None)      # its message may name the old total: the standard one is used
            total = to_doc(tenant_id, {**q, "data": d}, qd.get(tenant_id), req={})["total"]
            cur.execute("UPDATE quotations SET data=%s, total=%s, updated_at=NOW() WHERE id=%s", (psycopg2.extras.Json(d), total, qid))
            qr._event(cur, request_id, "Your AI Agent " + ("updated the draft quotation" if has_draft else
                      f"made version {q['version']} of the quotation") + " with the new quantity: " + ", ".join(done), actor["label"])
        for names, words in ((missed, "couldn't find one clear line on the quotation for {}. Please change the quantity there."),
                             (replaced, "put your own list price back on {}, because the price typed before was for the old quantity.")):
            if names:
                qr._event(cur, request_id, "Your AI Agent " + words.format(", ".join(names)), actor["label"])
        conn.commit()
    finally:
        cur.close(); conn.close()
    if done and (d.get("shopify_site") or {}).get("location_id"):
        refresh_shopify(tenant_id, qid)        # their own Shopify price for the new quantity
    return {"qid": qid, "changed": bool(done), "new_version": not has_draft}


# ── the price changes in HubSpot while a quotation is waiting (25 Dec 2026) ──
# The draft gets the new price straight away and the page says so. Nobody has to accept it (27 Dec 2026, owner:
# the business already decided the price in HubSpot). A price staff typed (or one this buyer accepted before)
# stays: then the page only says that HubSpot's price changed. Sent quotations are never touched.
# data["hs_prices"]      {product id: its HubSpot price(s) when the lines were last priced}
# data["price_changes"]  [{"pid", "name", "qty", "was", "now", "kind": new | own | none}]

def _n10(v):
    return None if v in (None, "") else round(float(v), 10)


def _price_words(lines: list, cur) -> str:
    if any(_n10(x.get("list_price")) is None for x in lines):
        return ""
    m = lambda x: qr.unit_money(x["list_price"], cur)   # noqa: E731
    if len(lines) > 1:
        return ", ".join(f"{float(x.get('qty') or 0):g} at {m(x)}" for x in lines)
    return m(lines[0])


# Where prices come from by themselves: HubSpot (25 Dec 2026), Excel and Google Sheets (27 Dec 2026), Xero (28 Dec 2026).
FOLLOWS = {"hubspot:": "HubSpot", "xero:": "Xero", "xl:": "your Excel sheet", "gs:": "your Google Sheet"}


def _new_prices(d: dict, products: dict, cur, src: str = "HubSpot") -> bool:
    """Bring the lines of a draft's data to the prices in products (src = where they come from). True = a price changed."""
    seen, notes, moved = dict(d.get("hs_prices") or {}), list(d.get("price_changes") or []), False
    for pid, p in products.items():
        mine = [x for x in d.get("lines") or [] if x.get("product_id") == pid and not x.get("mto") and not x.get("variant_id")]
        if not mine or (p.get("currency") and cur and p["currency"].upper() != cur.upper()):
            continue
        t = p.get("tiers")
        now = {"p": None if p.get("price_on_request") or p.get("price") is None else str(_n10(p["price"])), "t": t}
        if p.get("src_price"):      # converted (29 Dec 2026): only a new price in HubSpot counts, not the day's rate
            now = {"p": None if p.get("price_on_request") else p["src_price"]["p"], "t": p["src_price"]["t"], "cur": p["src_price"]["cur"]}
        old, seen[pid] = seen.get(pid), now
        if old == now:
            continue
        for unit in ([mine] if any(x.get("tier") for x in mine) else [[x] for x in mine]):
            o = unit[0]
            if not old:            # not known what the price was then: only the lines can tell
                if all(_n10(x.get("list_price")) is None for x in unit):
                    continue
                if t and t["model"] == "graduated" and all(
                        (x.get("tier") or 0) < len(t["tiers"]) and _n10(x.get("list_price")) == _n10(t["tiers"][x.get("tier") or 0][2])
                        for x in unit):
                    continue
            qty = o["fixed"].get("qty") if o.get("fixed") else sum(float(x.get("qty") or 0) for x in unit)
            base = {k: v for k, v in o.items() if k not in ("tier", "fixed", "ai", "qty_fixed")}
            if o.get("fixed"):
                base.update(name=p["name"], unit=o["fixed"].get("unit") or "")
            new = priced(dict(base, qty=qty), p)
            shape = lambda ls: [(_n10(x.get("qty")), bool(x.get("fixed"))) for x in ls]   # noqa: E731
            same = shape(new) == shape(unit)
            if same and [_n10(x["list_price"]) for x in new] == [_n10(x.get("list_price")) for x in unit]:
                continue           # this quantity's price is the same
            was, words = _price_words(unit, cur), _price_words(new, cur)
            typed = any(_n10(x.get("price")) != _n10(x.get("list_price")) for x in unit)
            own = typed or (not same and len({_n10(x.get("disc")) or 0 for x in unit}) > 1)
            if same:
                for x, y in zip(unit, new):
                    if not own:
                        x["price"] = y["price"]
                    elif isinstance((x.get("ai") or {}).get("price"), dict):
                        x["ai"]["price"]["was"] = y["list_price"]
                    x["list_price"] = y["list_price"]
            elif not own:
                at = next(i for i, x in enumerate(d["lines"]) if x is o)
                d["lines"] = [x for x in d["lines"] if not any(x is y for y in unit)]
                d["lines"][at:at] = new
            moved = True
            key = (pid, _n10(qty))
            before = next((e for e in notes if (e["pid"], _n10(e["qty"])) == key), None)
            notes = [e for e in notes if e is not before]
            was = before["was"] if before else was
            if was != words:       # back at the price it had: nothing to say
                notes.append({"pid": pid, "name": p["name"], "qty": _n10(qty), "was": was, "now": words, "tiered": bool(t),
                              "kind": "own" if own else "new" if words else "none", "src": src})
    d["hs_prices"], d["price_changes"] = {k: v for k, v in seen.items() if any(x.get("product_id") == k for x in d.get("lines") or [])}, notes
    if not notes:
        d.pop("price_changes")
    return moved


def follow_prices(tenant_id: int, qid: int = None) -> int:
    """The waiting drafts (or this one) get the price of now in HubSpot or in the sheet. Returns how many changed."""
    import hubspot_link as _H
    import price_tiers
    conn, cur = _db()
    n, changed = 0, []
    try:
        ext = _H.product_prefix(cur, tenant_id)
        if ext not in FOLLOWS:
            conn.commit()
            return 0
        cur.execute("SELECT id FROM quotations WHERE tenant_id=%s AND status='draft'" + (" AND id=%s" if qid else ""),
                    (tenant_id,) + ((qid,) if qid else ()))
        for one in [x["id"] for x in cur.fetchall()]:
            cur.execute("""SELECT id, request_id, number, version, data, currency, sent_at, created_at FROM quotations
                            WHERE id=%s AND status='draft' FOR UPDATE""", (one,))
            q = cur.fetchone()
            ids = list({x["product_id"] for x in (q or {"data": {}})["data"].get("lines") or [] if x.get("product_id")})
            if ids:
                cur.execute("""SELECT id::text AS id, name, price, currency, price_on_request, attributes FROM products
                                WHERE tenant_id=%s AND id::text = ANY(%s) AND is_active AND source_ref LIKE %s""",
                            (tenant_id, ids, ext + "%"))
                ps = {x["id"]: {**x, "tiers": price_tiers.of(x)} for x in cur.fetchall()}
                d = json.loads(json.dumps(q["data"]))
                moved = _new_prices(d, ps, q["currency"], FOLLOWS[ext])
                if (d.get("tax") or {}).get("by") and ext in ("xl:", "gs:", "xero:"):       # the VAT rate in the sheet (27 Dec 2026) or of the Xero item
                    moved = any([_put_vat(x, ps[x["product_id"]]) for x in d["lines"] if x.get("product_id") in ps]) or moved
                if moved:
                    if (d.get("ai_draft") or {}).get("cover"):
                        d["ai_draft"]["cover"] = None        # it may name the old total: the standard message is used
                    total = to_doc(tenant_id, {**q, "data": d}, qd.get(tenant_id), req={})["total"]
                    cur.execute("UPDATE quotations SET data=%s, total=%s, updated_at=NOW() WHERE id=%s",
                                (psycopg2.extras.Json(d), total, one))
                    n += 1
                    changed.append(one)
                elif d != q["data"]:
                    cur.execute("UPDATE quotations SET data=%s WHERE id=%s", (psycopg2.extras.Json(d), one))
            conn.commit()
        return n
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close(); conn.close()
        if changed:
            _H.draft_saved(tenant_id, changed)      # the draft quotes in HubSpot show the new price too (26 Dec 2026)
            import xero_link as _X
            _X.draft_saved(tenant_id, changed)      # and the ones in Xero (28 Dec 2026)


def _src(tenant_id: int) -> str:
    """The app or sheet the prices come from, for a sentence."""
    import hubspot_link as _H
    conn, cur = _db()
    try:
        return FOLLOWS.get(_H.product_prefix(cur, tenant_id) or "", "your sheet")
    finally:
        cur.close(); conn.close()


def not_available(tenant_id: int, q: dict) -> list:
    """[(name, "is now Inactive in HubSpot")]: products on this quotation that are no longer available, wherever
    the business's products come from (quote_unavailable.py)."""
    import quote_unavailable
    return [(g["name"], g["words"]) for g in quote_unavailable.gone(tenant_id, (q.get("data") or {}).get("lines"))]


def last_check(tenant_id: int, qid: int) -> str:
    """Staff pressed Approve (25 Dec 2026): HubSpot is asked once more for the products on this quotation.
    "" = it may go, also when HubSpot doesn't answer (staff already approved it); else why it wasn't sent."""
    q = get(tenant_id, qid)
    if not q or q["status"] != "draft":
        return ""
    if q.get("request_id"):                      # the customer too (26 Dec 2026): archived or blocked there since = on hold
        import customer_sync as CS
        if CS.look(tenant_id, qr.get(tenant_id, q["request_id"]) or {"id": q["request_id"]}):
            return "Not sent: " + (CS.hold(tenant_id, q["request_id"]) or {}).get("text", "the quotation is on hold.")
    ids = list({x["product_id"] for x in q["data"].get("lines") or [] if x.get("product_id")})
    try:
        import hubspot_mirror
        if ids:
            hubspot_mirror.ask_now(tenant_id, ids)
            import sheet_columns
            sheet_columns.ask_now(tenant_id, ids)
            import xero_items
            xero_items.ask_now(tenant_id, ids)
    except Exception as e:
        print(f"⚠️ quotation {qid} last price check:", e)
    amounts = lambda x: [(_n10(ln.get("qty")), _n10(ln.get("price")), _n10(ln.get("disc")), line_vat(x["data"], ln)) for ln in x["data"].get("lines") or []]   # noqa: E731
    follow_prices(tenant_id, qid)
    seen, q = amounts(q), get(tenant_id, qid)
    off = not_available(tenant_id, q)
    if off:
        return "Not sent: " + "; ".join(f"{n} {w}" for n, w in off) + "."
    if amounts(q) != seen:                       # changed in these seconds: staff approved another total
        src = next((e.get("src") for e in price_changes(q) if e.get("src")), None) or _src(tenant_id)
        what = ("price", "price") if [a[:3] for a in amounts(q)] != [a[:3] for a in seen] else ("VAT rate", "total")
        return f"Not sent: a {what[0]} changed in {src} just now. The quotation has the new {what[1]}. Check it and approve again."
    return ""


def price_changes(q: dict) -> list:
    """The price changes to show on a draft. kind "new": the quotation has the new price already; "own": staff
    typed their own price on the line, which stays; "none": HubSpot has no price now."""
    if q.get("status") != "draft":
        return []
    out = []
    for e in (q.get("data") or {}).get("price_changes") or []:
        ls = [x for x in q["data"].get("lines") or [] if x.get("product_id") == e["pid"] and not x.get("mto")]
        if ls:
            listed = any(_n10(x.get("price")) == _n10(x.get("list_price")) for x in ls)
            out.append(dict(e, kind="own" if e["kind"] in ("new", "none") and not listed else e["kind"]))
    return out


HELD_WORDS = "we'll add this once you confirm the"


def _photo_quote_line(ln: dict, products: dict) -> list:
    """A quote request line from the customer's photos as quotation line(s) (as start() makes them)."""
    p = products.get(ln.get("product_id"))
    return priced(dict({"product_id": ln.get("product_id"), "name": ln["name"], "code": (p or {}).get("sku") or "",
                 "qty": ln.get("qty") or 0, "unit": ln.get("unit") or "", "list_price": None, "price": None,
                 "variant_id": ln.get("variant_id"), "disc": 0, "note": quotation_note(ln)}, **photo_keys(ln)), p)


def _this_photo(ln: dict, req_lines: list):
    """Is a quotation line this photo item? By its set of photos and its number in it. A quotation from before
    29 Dec 2026 has no set on its lines: then the number, unless another set has an item with that number."""
    n, s = str(ln.get("n") or ""), str(ln.get("enquiry_id") or "")
    twins = any(str(r.get("n") or "") == n and str(r.get("enquiry_id") or "") != s for r in req_lines if r.get("fit"))

    def of(x):
        if not n.isdigit() or str(x.get("photo_n") or "") != n:
            return False
        if x.get("photo_set") and s:
            return str(x["photo_set"]) == s
        return not twins or qr._same_item(x, ln)
    return of


def _apply_photo_lines(d: dict, req_lines: list, products: dict) -> dict:
    """The quotation data with the photo items as the request now has them: an item
    the customer settled replaces what stood for it (its Option A/B lines), an item
    still on hold stays off with its "we'll add this" line, and that line goes once
    the item is on the quotation. Lines the team added are kept."""
    d = json.loads(json.dumps(d))
    lines = list(d.get("lines") or [])
    held = {}
    settled_n = {int(x["n"]) for x in req_lines if str(x.get("n") or "").isdigit() and x.get("fit") not in (None, "held")}
    for ln in req_lines:
        n = int(ln["n"]) if str(ln.get("n") or "").isdigit() else None
        if ln.get("fit") == "held":
            if n is not None and n not in settled_n:
                held[n] = f"Item {n} ({ln.get('what') or 'an item'}): {HELD_WORDS} {(ln.get('missing') or 'detail').lower()}."
            continue
        if not ln.get("fit") or ln.get("mto"):
            continue                          # not from the photos: the draft already has it as made
        news = _photo_quote_line(ln, products)
        new = news[0]
        of = _this_photo(ln, req_lines)
        if n is not None and not new.get("option") and not any(of(x) for x in lines):
            # The same product is already there, from the customer's words or an earlier photo: that line is used,
            # not a second one (29 Dec 2026, Q-1004).
            there = [x for x in lines if qr._same_item(x, ln) and not x.get("option")]
            if there and (len(there) == 1 or any(x.get("tier") for x in there)) and sum(
                    1 for r in req_lines if qr._same_item(r, ln)) == 1:
                for x in there:
                    x.update(photo_keys(ln), note=x.get("note") or new.get("note") or "")
        mine = [x for x in lines if of(x)]
        if ln.get("qty_was") and mine and round(sum(float(x.get("qty") or 0) for x in mine), 6) == round(float(ln["qty_was"]), 6):
            d["lines"] = lines                 # the request's new total, unless your team changed the quantity
            d = _new_quantity(d, [ln], products)[0]
            lines = list(d["lines"])
        if n is not None and new.get("option"):   # Option A / B: both lines stand for one item
            same = lambda x: of(x) and x.get("option") in (new["option"], None)   # noqa: E731
        elif n is not None:                   # one photo item = its own line(s), even if two items are one product
            same = of
        else:
            same = lambda x: ((x.get("product_id") and x.get("product_id") == new.get("product_id"))   # noqa: E731
                              or (not x.get("product_id") and (x.get("name") or "").strip().lower() == new["name"].strip().lower()))
        old = [x for x in lines if same(x)]
        if ((len(old) == 1 or any(x.get("tier") for x in old))          # tier: one product on its price tiers' lines
                and all(x.get("product_id") == new.get("product_id") for x in old)
                and (old[0].get("option") or "") == (new.get("option") or "")):
            continue                          # already there: keep the approver's own changes (qty, price, discount)
        if not new.get("option") and n is not None:
            old += [x for x in lines if of(x) and x.get("option") and x not in old]   # its A/B lines go
            same_n = same
            same = lambda x: same_n(x) or (of(x) and x.get("option"))   # noqa: E731
        first = lines.index(old[0]) if old else len(lines)
        lines = [x for x in lines if not same(x)]
        at = min(first, len(lines))
        lines[at:at] = news
    d["lines"] = lines
    note = [x for x in str(d.get("note") or "").split("\n")
            if not (HELD_WORDS in x and re.match(r"Item (\d+) \(", x) and int(re.match(r"Item (\d+) \(", x).group(1)) not in held)]
    for n, words in held.items():
        if not any(x.startswith(f"Item {n} (") and HELD_WORDS in x for x in note):
            note.append(words)
    d["note"] = "\n".join(x for x in note if x.strip())
    return d


def add_photo_lines(tenant_id: int, request_id: int, req_lines: list, actor: dict, new_version: bool = False) -> dict:
    """The customer settled more items from their photos after the draft was made
    (user 22 Dec 2026): the draft quotation gets them at once. new_version: the
    quotation was already sent, so a new version is made with them (it then goes
    up for approval and your AI Agent sends it). Returns {qid, changed, new_version}."""
    products = qr.products_for(tenant_id, [ln.get("product_id") for ln in req_lines if ln.get("product_id")])
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, data FROM quotations WHERE tenant_id=%s AND request_id=%s AND status='draft'
                        ORDER BY id DESC LIMIT 1""", (tenant_id, request_id))
        q = cur.fetchone()
        if not q and new_version:
            cur.execute("""SELECT data FROM quotations WHERE tenant_id=%s AND request_id=%s AND status='sent'
                            ORDER BY version DESC LIMIT 1""", (tenant_id, request_id))
            last = cur.fetchone()
            if not last or _apply_photo_lines(last["data"], req_lines, products) == json.loads(json.dumps(last["data"])):
                conn.commit()
                return {"qid": None, "changed": False, "new_version": False}
        conn.commit()
    finally:
        cur.close(); conn.close()
    made = False
    if not q:
        if not new_version:
            return {"qid": None, "changed": False, "new_version": False}
        req = qr.get(tenant_id, request_id)
        qid = start(tenant_id, req, actor)
        made = True
    else:
        qid = q["id"]
    conn, cur = _db()
    try:
        cur.execute("SELECT id, request_id, number, version, data, currency, sent_at, created_at FROM quotations "
                    "WHERE id=%s AND status='draft' FOR UPDATE", (qid,))
        q = cur.fetchone()
        if not q:
            conn.commit()
            return {"qid": None, "changed": False, "new_version": False}
        d = _apply_photo_lines(q["data"], req_lines, products)
        changed = d != json.loads(json.dumps(q["data"]))
        if changed:
            total = to_doc(tenant_id, {**q, "data": d}, qd.get(tenant_id), req={})["total"]
            cur.execute("UPDATE quotations SET data=%s, total=%s, updated_at=NOW() WHERE id=%s",
                        (psycopg2.extras.Json(d), total, qid))
            qr._event(cur, request_id, ("Your AI Agent made a new version of the quotation with the items the customer "
                                        "confirmed from their photos" if made else
                                        "Your AI Agent added the items the customer confirmed from their photos to the "
                                        "draft quotation"), actor["label"])
        conn.commit()
        return {"qid": qid, "changed": changed or made, "new_version": made}
    finally:
        cur.close(); conn.close()


def _num(v, lo=0.0, hi=1e12):
    try:
        x = float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return round(x, 10) if lo <= x <= hi else None


def _why(v) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()[:200]


def _keep_ai_line(src: dict, dst: dict):
    """AI Agent marks on a line survive a save until the salesperson changes
    that value (the editor drops the mark then)."""
    ai = src.get("ai") if isinstance(src.get("ai"), dict) else {}
    pr = ai.get("price") if isinstance(ai.get("price"), dict) else None
    if pr and dst.get("price") is not None:
        dst["ai"] = {"price": {"was": _num(pr.get("was")), "why": _why(pr.get("why"))}}
    sug = src.get("ai_suggest")
    if isinstance(sug, list) and not dst.get("product_id"):
        dst["ai_suggest"] = [{"product_id": str(x.get("product_id") or "")[:36], "name": _why(x.get("name")),
                              "price": _num(x.get("price")), "sku": _why(x.get("sku"))[:40]}
                             for x in sug[:3] if isinstance(x, dict) and x.get("product_id")]
        dst["ai_suggest_why"] = _why(src.get("ai_suggest_why"))


def clean_form(raw: dict) -> dict:
    """The editor's JSON → saved data. Prices are left empty (None) when
    not typed: the checks then say so; nothing is guessed."""
    out = {"lines": [], "charges": [], "plan": []}
    for ln in (raw.get("lines") or [])[:MAX_LINES]:
        if not isinstance(ln, dict):
            continue
        name = re.sub(r"\s+", " ", str(ln.get("name") or "")).strip()[:300]
        if not name:
            continue
        out["lines"].append({"product_id": (str(ln.get("product_id") or "")[:36] or None), "name": name,
                             "code": re.sub(r"\s+", " ", str(ln.get("code") or "")).strip()[:40],
                             "qty": _num(ln.get("qty"), 0, 1e9) or 0,
                             "unit": re.sub(r"\s+", " ", str(ln.get("unit") or "")).strip()[:40],
                             "list_price": _num(ln.get("list_price")),
                             "price": _num(ln.get("price")) if str(ln.get("price") or "").strip() != "" else None,
                             "disc": _num(ln.get("disc"), 0, 100) or 0,
                             "note": re.sub(r"\s+", " ", str(ln.get("note") or "")).strip()[:200],
                             "variant_id": re.sub(r"\D", "", str(ln.get("variant_id") or ""))[:30] or None,
                             "qty_fixed": re.sub(r"\s+", " ", str(ln.get("qty_fixed") or "")).strip()[:200]})
        _keep_ai_line(ln, out["lines"][-1])
        out["lines"][-1].update(photo_keys(ln))
        if out["lines"][-1]["product_id"] and str(ln.get("tier") or "").isdigit():
            out["lines"][-1]["tier"] = int(ln["tier"])      # which of its price tiers this line is
        if out["lines"][-1]["product_id"] and isinstance(ln.get("fixed"), dict) and _num(ln["fixed"].get("qty"), 0, 1e9):
            out["lines"][-1]["fixed"] = {"qty": _num(ln["fixed"]["qty"], 0, 1e9),     # one fixed price for this many
                                         "unit": re.sub(r"\s+", " ", str(ln["fixed"].get("unit") or "")).strip()[:40]}
        if ln.get("mto") is True:
            # RFQ Agent (17 Dec 2026): the customer's details stay on the line (and in its longer note)
            det = ln.get("details") if isinstance(ln.get("details"), dict) else {}
            out["lines"][-1]["mto"] = True
            if ln.get("price_by") == "rules":
                out["lines"][-1]["price_by"] = "rules"     # Part 2: priced from the price rules
            out["lines"][-1]["details"] = {re.sub(r"\s+", " ", str(k)).strip()[:80]: re.sub(r"\s+", " ", str(v)).strip()[:300]
                                           for k, v in list(det.items())[:25] if str(k).strip() and str(v).strip()}
            out["lines"][-1]["note"] = re.sub(r"\s+", " ", str(ln.get("note") or "")).strip()[:600]
        if str(ln.get("photo_n") or "").isdigit() and int(ln["photo_n"]) < 100:
            out["lines"][-1]["photo_n"] = int(ln["photo_n"])
            if str(ln.get("photo_set") or "").isdigit():
                out["lines"][-1]["photo_set"] = int(ln["photo_set"])
        else:
            out["lines"][-1].pop("photo_n", None)
    for c in (raw.get("charges") or [])[:20]:
        if not isinstance(c, dict):
            continue
        name = re.sub(r"\s+", " ", str(c.get("name") or "")).strip()[:120]
        price = _num(c.get("price"))
        if name and price is not None:
            out["charges"].append({"name": name, "qty": _num(c.get("qty"), 0, 1e6) or 1, "price": price})
            if c.get("rules") is True:
                out["charges"][-1]["rules"] = True        # from the price rules (follows the customer's changes)
            if isinstance(c.get("ai"), dict):
                out["charges"][-1]["ai"] = {"why": _why(c["ai"].get("why"))}
    for st in (raw.get("plan") or [])[:6]:
        if isinstance(st, dict) and (st.get("date") or st.get("text")):
            out["plan"].append({"date": str(st.get("date") or "").strip()[:40], "text": str(st.get("text") or "").strip()[:200]})
            if isinstance(st.get("ai"), dict):
                out["plan"][-1]["ai"] = {"why": _why(st["ai"].get("why"))}
    t = raw.get("tax") if isinstance(raw.get("tax"), dict) else {}
    out["tax"] = {"name": re.sub(r"\s+", " ", str(t.get("name") or "VAT")).strip()[:20] or "VAT",
                  "rate": _num(t.get("rate"), 0, 100) or 0,
                  "reason": re.sub(r"\s+", " ", str(t.get("reason") or "")).strip()[:120],
                  **({"by": t["by"]} if t.get("by") in ("sheet", "last") else {})}
    try:
        vu = datetime.strptime(str(raw.get("valid_until") or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        vu = date.today() + timedelta(days=14)
    out["valid_until"] = vu.isoformat()
    for k, n in (("deliver_place", 200), ("deliver_terms", 200)):
        out[k] = re.sub(r"\s+", " ", str(raw.get(k) or "")).strip()[:n]
    out["note"] = str(raw.get("note") or "").strip()[:1500]
    # The buyer's questions and their answers (AI Agent draft, 10 Nov 2026).
    qa = []
    for item in (raw.get("qa") or [])[:8]:
        if isinstance(item, dict) and str(item.get("q") or "").strip():
            qa.append({"q": re.sub(r"\s+", " ", str(item["q"])).strip()[:200],
                       "a": str(item.get("a") or "").strip()[:500], "ai": bool(item.get("ai"))})
    if qa:
        out["qa"] = qa
    out["payment_terms"] = re.sub(r"\s+", " ", str(raw.get("payment_terms") or "")).strip()[:300]
    return out


def save(tenant_id: int, qid: int, raw: dict, actor: dict) -> tuple:
    q = get(tenant_id, qid)
    if not q:
        return False, "Quotation not found."
    if q["status"] != "draft":
        return False, "This quotation has been sent and can't be changed. Make a new version instead."
    d = clean_form(raw)
    d["prepared_by"] = q["data"].get("prepared_by") or {}
    if q["data"].get("ai_draft"):
        d["ai_draft"] = q["data"]["ai_draft"]
    if q["data"].get("approval"):
        # kept: its fingerprint shows whether the approval still covers the quotation
        d["approval"] = q["data"]["approval"]
    if q["data"].get("rules_total") is not None:
        d["rules_total"] = q["data"]["rules_total"]   # what the price rules gave (the chat price)
    if q["data"].get("price_changes"):
        d["price_changes"] = q["data"]["price_changes"]
    # The HubSpot prices this page was opened with: when they changed since, follow_prices sees it.
    hs = raw.get("hs_prices") if isinstance(raw.get("hs_prices"), dict) else q["data"].get("hs_prices")
    if hs:
        d["hs_prices"] = hs
    keep_shopify(q["data"], d)
    _fill_new_store_lines(tenant_id, d)
    _fill_new_shopify_lines(tenant_id, q, d)
    _fill_vat(tenant_id, d)
    doc = to_doc(tenant_id, {**q, "data": d}, qd.get(tenant_id))
    conn, cur = _db()
    try:
        cur.execute("""UPDATE quotations SET data=%s, total=%s, valid_until=%s, updated_at=NOW()
                        WHERE id=%s AND status='draft'""",
                    (psycopg2.extras.Json(d), doc["total"], d["valid_until"], qid))
        conn.commit()
    finally:
        cur.close(); conn.close()
    follow_prices(tenant_id, qid)
    return True, "Saved."


def delete_draft(tenant_id: int, qid: int, actor: dict) -> tuple:
    conn, cur = _db()
    try:
        cur.execute("DELETE FROM quotations WHERE id=%s AND tenant_id=%s AND status='draft' RETURNING request_id, number",
                    (qid, tenant_id))
        r = cur.fetchone()
        if r and r["request_id"]:
            qr._event(cur, r["request_id"], f"Draft quotation {r['number']} deleted", actor["label"])
        conn.commit()
        return (True, "Draft deleted. Its number isn't used again.") if r else (False, "Only a draft can be deleted.")
    finally:
        cur.close(); conn.close()


def latest_sent(tenant_id: int, request_id: int):
    """The quotation the buyer has now (the last one sent), or None."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, number, version, total, currency, valid_until, order_id FROM quotations
                        WHERE tenant_id=%s AND request_id=%s AND status='sent' ORDER BY version DESC LIMIT 1""",
                    (tenant_id, request_id))
        return cur.fetchone()
    finally:
        cur.close(); conn.close()


def _line_key(ln) -> str:
    return (ln.get("product_id") or (ln.get("name") or "").strip().lower()) + (f"#{ln['tier']}" if ln.get("tier") else "")


def changes_from_last(tenant_id: int, q: dict) -> dict:
    """For a new version: what each line was on the version before it, so
    the editor can mark what changed. {"label": "v1", "lines": {key: {...}}}"""
    if q["version"] <= 1 or not q.get("request_id"):
        return {}
    conn, cur = _db()
    try:
        cur.execute("""SELECT version, data FROM quotations WHERE tenant_id=%s AND request_id=%s
                          AND version < %s AND status IN ('sent','superseded') ORDER BY version DESC LIMIT 1""",
                    (tenant_id, q["request_id"], q["version"]))
        r = cur.fetchone()
    finally:
        cur.close(); conn.close()
    if not r:
        return {}
    return {"label": "v%d" % r["version"] if r["version"] > 1 else "v1",
            "lines": {_line_key(ln): {"qty": ln.get("qty"), "price": ln.get("price"), "disc": ln.get("disc") or 0}
                      for ln in r["data"].get("lines") or []}}


def make_order(tenant_id: int, request_id: int, actor: dict) -> tuple:
    """Won → the order in Products & Orders, with the quotation's exact lines.
    (ok, message, order_id). One order per quotation: a second click opens it.
    Stock isn't touched, the same as every other order."""
    req = qr.get(tenant_id, request_id)
    if not req or req["status"] != "won":
        return False, "Mark the request Won first.", None
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT * FROM quotations WHERE tenant_id=%s AND request_id=%s AND status='sent'
                        ORDER BY version DESC LIMIT 1 FOR UPDATE""", (tenant_id, request_id))
        q = cur.fetchone()
        if not q:
            conn.commit()
            return False, "There's no quotation made in PhiXtra on this request.", None
        if q["order_id"]:
            cur.execute("SELECT id FROM orders WHERE id=%s AND tenant_id=%s", (q["order_id"], tenant_id))
            if cur.fetchone():
                conn.commit()
                return True, "", q["order_id"]
        s = qd.get(tenant_id)
        doc = to_doc(tenant_id, q, s, req)
        items = []      # (product_id, name, qty, unit price, amount)
        for src, ln in zip(q["data"]["lines"], doc["lines"]):
            if src.get("option") == "B":
                continue    # photo enquiries: Option B was the alternative, not in the total
            if src.get("option") == "A":
                ln = dict(ln, name=line_name(src))
            qty = float(ln["qty"] or 0)
            unit = selling_currency.exact_sum(float(ln["price"]) * (1 - float(ln.get("disc") or 0) / 100))
            u = (ln.get("unit") or "").strip()
            if qty == int(qty):
                name = ln["name"] + (f" ({u})" if u and u.lower() not in ln["name"].lower() else "")
                items.append((src.get("product_id"), name, int(qty), unit, ln["amount"]))
            else:           # orders count whole items: 2.5 hours goes as one line "…, 2.5 hours"
                items.append((src.get("product_id"), f"{ln['name']}, {qty:g} {u}".strip(), 1, ln["amount"], ln["amount"]))
        for c in doc["charges"]:
            cq = float(c.get("qty") or 1)
            items.append((None, c["name"], int(cq) if cq == int(cq) else 1,
                          float(c["price"]) if cq == int(cq) else c["amount"], c["amount"]))
        if doc["tax_amount"]:
            items.append((None, doc["tax"]["label"], 1, doc["tax_amount"], doc["tax_amount"]))
        cur.execute("""INSERT INTO order_reference_seq (tenant_id, last_seq) VALUES (%s, 1)
                       ON CONFLICT (tenant_id) DO UPDATE SET last_seq = order_reference_seq.last_seq + 1
                       RETURNING last_seq""", (tenant_id,))
        reference = "PHX-%06d" % cur.fetchone()["last_seq"]
        buyer = " · ".join(x for x in (req.get("buyer_company"), req.get("buyer_name")) if x)
        notes = [f"From quotation {full_number(q)} (request R-{req['ref_no']})"]
        if req.get("close_reason"):
            notes.append(f"Buyer: {req['close_reason']}")
        if req.get("buyer_email"):
            notes.append(f"Email: {req['buyer_email']}")
        if doc["deposit"]:
            notes.append(f"Deposit asked: {qr.money(doc['deposit'], doc['currency'])}")
        cur.execute("""INSERT INTO orders (tenant_id, reference, customer_phone, customer_name, delivery_address,
                                           delivery_fee, total_amount, status, payment_method, notes, currency)
                       VALUES (%s,%s,%s,%s,%s,0,%s,'PAYMENT_PENDING','bank_transfer',%s,%s) RETURNING id""",
                    (tenant_id, reference, re.sub(r"\D", "", req.get("buyer_phone") or "")[:25], buyer[:255] or None,
                     " · ".join(x for x in (doc["deliver"]["place"], doc["deliver"]["terms"]) if x) or None,
                     doc["total"], " · ".join(notes), doc["currency"]))
        order_id = cur.fetchone()["id"]
        for pid, name, qty, unit, sub in items:
            cur.execute("""INSERT INTO order_items (order_id, product_id, product_name, quantity, unit_price, subtotal)
                           VALUES (%s,%s,%s,%s,%s,%s)""", (order_id, pid, name[:255], qty, unit, sub))
        cur.execute("UPDATE quotations SET order_id=%s, updated_at=NOW() WHERE id=%s", (order_id, q["id"]))
        qr._event(cur, request_id, f"Order {reference} made in Products & Orders from {full_number(q)}", actor["label"])
        conn.commit()
        return True, f"Order {reference} made from {full_number(q)}.", order_id
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close(); conn.close()


def order_quotation(tenant_id: int, order_id: str):
    """The quotation an order was made from (number, version, request_id), or None."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, number, version, request_id FROM quotations
                        WHERE tenant_id=%s AND order_id=%s LIMIT 1""", (tenant_id, order_id))
        return cur.fetchone()
    finally:
        cur.close(); conn.close()


# ── the document ────────────────────────────────────────────────────────────

def full_number(q) -> str:
    return q["number"] + (f" v{q['version']}" if q["version"] > 1 else "")


def to_doc(tenant_id: int, q: dict, s: dict, req: dict = None) -> dict:
    """The quotation as the document template wants it (with totals)."""
    d = q["data"]
    if q.get("status") != "sent":
        settle_tax(d)
    if req is None and q.get("request_id"):
        req = qr.get(tenant_id, q["request_id"])
    req = req or {}
    tax = d.get("tax") or TAX_DEFAULT
    rate = float(tax.get("rate") or 0)
    created = q.get("sent_at") or q.get("created_at") or datetime.now()
    doc = {"number": full_number(q), "date": created.date() if hasattr(created, "date") else date.today(),
           "valid_until": datetime.strptime(d["valid_until"], "%Y-%m-%d").date(),
           "ref": f"R-{req['ref_no']}" if req.get("ref_no") else "",
           "buyer": {"company": req.get("buyer_company") or "", "name": req.get("buyer_name") or "", "role": "",
                     "email": req.get("buyer_email") or req.get("buyer_phone") or ""},
           "deliver": {"place": d.get("deliver_place") or "", "terms": d.get("deliver_terms") or ""},
           "prepared_by": d.get("prepared_by") or {},
           "lines": [{"code": ln.get("code") or "", "name": (f"Option {ln['option']}: " if ln.get("option") in ("A", "B") else "")
                      + line_name(ln), "pack": "", "qty": ln["qty"], "option": ln.get("option") or "",
                      "unit": ln.get("unit") or "", "price": ln["price"] or 0, "disc": ln.get("disc") or 0, "vat": line_vat(d, ln),
                      "note": ln.get("note") or ("Discount" if ln.get("disc") else "")} for ln in d["lines"]],
           "charges": [dict(c) for c in d.get("charges") or []],
           "tax": {"rate": rate, "name": tax.get("name") or "VAT", "label": f"{tax.get('name') or 'VAT'} {('%g' % rate)}%", "reason": tax.get("reason") or ""},
           "note": note_text(d), "plan": d.get("plan") or [], "currency": q.get("currency") or "GBP"}
    return qd.totals(doc, s)


def note_text(d: dict) -> str:
    """The note on the quotation: answers to the buyer's questions, then the
    salesperson's own note."""
    parts = [f"{x['q']} {x['a']}".strip() for x in (d.get("qa") or []) if (x.get("a") or "").strip()]
    if (d.get("note") or "").strip():
        parts.append(d["note"].strip())
    return "\n".join(parts)


def ai_marks(d: dict) -> list:
    """What the AI Agent filled in that is still in the draft (not undone or
    changed): [(kind, target, why)] for the editor's panel."""
    out = []
    for ln in d.get("lines") or []:
        pr = (ln.get("ai") or {}).get("price")
        if pr:
            out.append(("price", ln["name"], pr.get("why") or ""))
    for c in d.get("charges") or []:
        if c.get("ai"):
            out.append(("charge", c["name"], c["ai"].get("why") or ""))
    if any(st.get("ai") for st in d.get("plan") or []):
        out.append(("plan", "Delivery plan", next(st["ai"].get("why") for st in d["plan"] if st.get("ai")) or ""))
    for x in d.get("qa") or []:
        if x.get("ai") and x.get("a"):
            out.append(("answer", x["q"], "Answered from what PhiXtra knows"))
    return out


_STOP = {"the", "a", "an", "of", "for", "and", "with", "in", "on", "to", "some", "pcs", "pc", "units", "unit", "x"}


def _words(text: str) -> set:
    """Plain words for matching a buyer's typed line to quotation lines
    (lower case, simple plurals folded: boards/boxes/batteries)."""
    out = set()
    for w in re.findall(r"[a-z0-9]+", (text or "").lower()):
        if w in _STOP or w.isdigit():
            continue
        if len(w) > 4 and w.endswith("ies"):
            w = w[:-3] + "y"
        elif len(w) > 4 and w.endswith(("ses", "xes", "ches", "shes")):
            w = w[:-2]
        elif len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.add(w)
    return out


STOCK_BLOCK = "More than you have in stock: "   # prefix of the stock warning


def stock_short(tenant_id: int, q: dict) -> list:
    """Lines asking for more than is free to sell (23 Nov 2026, user: a
    quotation "shouldn't be sent if the interested quantity exceeds what is
    in stock"; it warns clearly but never blocks). Uncounted
    products (services, website products in stock) never count as short."""
    lines = (q.get("data") or {}).get("lines") or []
    products = qr.products_for(tenant_id, [ln.get("product_id") for ln in lines])
    short = []
    for ln in lines:
        p = products.get(ln.get("product_id"))
        stock = qr.stock_of(p, ln.get("variant_id"))
        if stock is not None and (ln.get("qty") or 0) > stock:
            short.append(f"{ln['name']} ({'%g' % (ln.get('qty') or 0)} on the quotation, out of stock on your website)"
                         if p.get("from_website") else
                         f"{ln['name']} ({'%g' % (ln.get('qty') or 0)} on the quotation, {max(stock, 0)} in stock)")
    return short


def stock_warning(chk: list) -> str:
    """The stock line from checks(), shown as a big banner on the quotation
    screen only. It never blocks sending: restock may come before shipping
    (user, 23 Nov 2026). Empty when stock is fine."""
    return next((t for lvl, t in chk if t.startswith(STOCK_BLOCK)), "")


def _asked_key(ln: dict, asked: dict) -> str:
    """The request line a quotation line answers. A store product's option is part of it, unless the buyer
    didn't say which one (staff chose it)."""
    k = qr._line_id(ln)
    pid = ln.get("product_id")
    if k in asked or not pid:
        return k
    same = [a for a in asked if a == pid or a.startswith(f"{pid}#")]
    return same[0] if len(same) == 1 else pid if not ln.get("variant_id") else k


def _too_few(tenant_id: int, d: dict) -> dict:
    """{line name: smallest order} of the lines without a price because fewer are asked for than the business takes."""
    ls = [ln for ln in d.get("lines") or [] if ln.get("price") in (None, "") and ln.get("product_id")]
    ps = qr.products_for(tenant_id, [ln["product_id"] for ln in ls]) if ls else {}
    first = lambda ln: ((ps.get(ln["product_id"]) or {}).get("tiers") or {"tiers": [[1]]})["tiers"][0][0]     # noqa: E731
    return {ln["name"]: first(ln) for ln in ls if 0 < float(ln.get("qty") or 0) < first(ln)}


def checks(tenant_id: int, q: dict, req: dict) -> list:
    """What to look at before sending: [(level ok|warn|bad, text)]. Rules,
    not the AI's guesses: nothing here ever changes a price."""
    d = q["data"]
    out = []
    if req.get("id") and q.get("status") == "draft":
        import customer_sync as CS
        h = CS.hold(tenant_id, req["id"])
        if h:
            out.append(("bad", h["text"]))
    # No longer available (25 Dec 2026): on the quotation it blocks; only on the request it isn't asked for any more.
    import quote_unavailable as _un
    gone = _un.gone(tenant_id, (d.get("lines") or []) + (req.get("lines") or []))
    on = {str(ln.get("product_id")) for ln in d.get("lines") or []}
    off = {g["pid"] for g in gone if g["pid"] not in on}
    if len(gone) > len(off):
        out.append(("bad", "No longer available: " + ", ".join(g["name"] for g in gone if g["pid"] in on)))
    asked = {}
    for ln in req.get("lines") or []:
        if ln.get("fit") in ("held", "team") or str(ln.get("product_id")) in off:
            continue        # phase 5: on hold stays off the quotation; team-to-confirm has its own check below
        asked[qr._line_id(ln)] = (ln["name"], ln.get("qty"), bool(ln.get("product_id")))
    have = {}
    for ln in d["lines"]:
        k = _asked_key(ln, asked)
        if ln.get("fixed"):          # one fixed price: how many it is for, not the 1
            ln = dict(ln, qty=ln["fixed"].get("qty"))
        # Graduated price tiers: one product on several lines, so their quantities belong together.
        have[k] = dict(ln, qty=(have[k].get("qty") or 0) + (ln.get("qty") or 0)) if k in have and ln.get("tier") else ln
    # A requested product (picked from the list) that's missing blocks sending.
    # A typed line in the buyer's own words ("snowboards") only warns: the
    # quotation may cover it with the real products (5 Nov 2026).
    missing = [n for k, (n, _, linked) in asked.items() if k not in have and linked]
    changed = [f"{n} ({'%g' % (have[k]['qty'] or 0)} instead of {'%g' % qty})" for k, (n, qty, _) in asked.items()
               if k in have and qty is not None and float(have[k]["qty"] or 0) != float(qty)]
    typed = []
    for k, (n, qty, linked) in asked.items():
        if k in have or linked:
            continue
        # The buyer's words match quotation lines ("snowboards" -> "The Complete
        # Snowboard", every variant): covered; compare the total quantity.
        want = _words(n)
        hits = [ln for ln in d["lines"] if want and want <= _words(line_name(ln))]
        if not hits:
            typed.append("\u201c" + n + ((" \u00d7 %g" % qty) if qty else "") + "\u201d")
            continue
        total = sum(float(ln.get("qty") or 0) for ln in hits)
        if qty is not None and total != float(qty):
            changed.append(f"{n} ({'%g' % total} instead of {'%g' % qty})")
    if missing:
        out.append(("bad", "Not on the quotation but the buyer asked for: " + ", ".join(missing)))
    if typed:
        out.append(("warn", "The buyer asked for " + ", ".join(typed) + ". Check the quotation covers it"))
    if not missing and not typed and not changed:
        out.append(("ok", "Every product the buyer asked for is on it, same quantities"))
    other = [f"{n} (the quotation has {_variant(have[k])['title']})" for k, (n, _, _) in asked.items()
             if "#" in k and k in have and _variant(have[k]) and k != qr._line_id(have[k])]
    if other:
        out.append(("warn", "Another option than the buyer asked for: " + "; ".join(other)))
    if changed:
        out.append(("warn", "Quantity changed from the request: " + "; ".join(changed)))
    unpriced = [ln["name"] for ln in d["lines"] if ln.get("price") in (None, "")
                and not (ln.get("ai_suggest") and not ln.get("product_id"))]   # "Choose a product" covers those
    few = _too_few(tenant_id, d) if unpriced and q.get("status") == "draft" else {}
    if few:
        out.append(("bad", "Below the smallest order: " + ", ".join(f"{n} ({a:,} or more)" for n, a in few.items())))
        unpriced = [n for n in unpriced if n not in few]
    novat = [ln["name"] for ln in d["lines"] if ln.get("vat") is None and ln.get("product_id")] if (d.get("tax") or {}).get("by") == "sheet" else []
    if novat and q.get("status") == "draft":
        out.append(("warn", f"No VAT rate in {_src(tenant_id)} for {', '.join(novat)}: {d['tax']['rate']:g}% is used"))
    if few and not unpriced:
        pass
    else:
        out.append(("bad", "No price yet: " + ", ".join(unpriced)) if unpriced else ("ok", "Every line has a price"))
    zero = [ln["name"] for ln in d["lines"] if ln.get("price") == 0]
    if zero:
        out.append(("warn", "Price is 0: " + ", ".join(zero)))
    below = [ln["name"] for ln in d["lines"] if ln.get("list_price") and ln.get("price") is not None
             and ln["price"] * (1 - (ln.get("disc") or 0) / 100) < ln["list_price"] * 0.7]
    if below:
        out.append(("warn", "More than 30% below your list price: " + ", ".join(below)))
    if any((ln.get("qty") or 0) <= 0 for ln in d["lines"]):
        out.append(("bad", "A line has no quantity"))
    if not d["lines"]:
        out.append(("bad", "The quotation has no products"))
    short = stock_short(tenant_id, q)
    if short:
        out.append(("warn", STOCK_BLOCK + "; ".join(short)))
    out += shopify_checks(d)
    words = (req.get("buyer_words") or "") + "\n" + (req.get("notes") or "")
    unanswered = [x["q"] for x in d.get("qa") or [] if not (x.get("a") or "").strip()]
    if unanswered:
        out.append(("bad", "Answer the buyer's question: " + "; ".join("\u201c" + u + "\u201d" for u in unanswered)))
    elif "?" in words and not d.get("note") and not d.get("qa"):
        out.append(("warn", "The buyer asked a question in their request. Answer it in the note"))
    undated = [st.get("text") or "" for st in d.get("plan") or [] if st.get("ai") and not (st.get("date") or "").strip()]
    if undated:
        out.append(("bad", "Delivery plan: add the date for " + "; ".join(u[:60] for u in undated)))
    team = qr.team_to_confirm(req.get("lines"))
    if team:
        out.append(("bad", "Check which product fits first (on the request): "
                    + ", ".join(f"item {ln.get('n')} in the photos ({ln.get('what') or 'an item'})" for ln in team)))
    choose = [ln["name"] for ln in d["lines"] if ln.get("ai_suggest") and not ln.get("product_id")]
    if choose:
        out.append(("bad", "Choose a product for " + ", ".join("\u201c" + c + "\u201d" for c in choose)))
    try:
        vu = datetime.strptime(d["valid_until"], "%Y-%m-%d").date()
        if vu < date.today():
            out.append(("bad", "'Valid until' is in the past"))
        if req.get("needed_by") and vu > req["needed_by"]:
            out.append(("warn", f"Valid until is after the date the buyer needs it ({req['needed_by'].strftime('%d %b')})"))
    except ValueError:
        out.append(("bad", "'Valid until' isn't a date"))
    if not qd.ready(tenant_id):
        out.append(("bad", "Finish Quotation design first (business address, payment terms, bank details)"))
    return out


def can_send(chk: list) -> bool:
    return not any(level == "bad" for level, _ in chk)


def _design(tenant_id: int, q: dict) -> dict:
    """The business's design, with this quotation's own payment terms
    (Shopify Part 5: from the trade customer's site) when it has them."""
    s = dict(qd.get(tenant_id))
    if (q.get("data") or {}).get("payment_terms"):
        s["payment_terms"] = q["data"]["payment_terms"]
    return s


def render(tenant_id: int, q: dict, screen=True, req=None) -> str:
    s = _design(tenant_id, q)
    return qd.render_html(tenant_id, s, to_doc(tenant_id, q, s, req), screen=screen)


def make_pdf(tenant_id: int, q: dict, req=None) -> bytes:
    s = _design(tenant_id, q)
    doc = to_doc(tenant_id, q, s, req)
    prof = qd.profile(tenant_id)
    return qd.render_pdf(qd.render_html(tenant_id, s, doc, screen=False), s.get("footer") or prof["name"], doc["number"])


def pdf_name(tenant_id: int, q: dict) -> str:
    biz = re.sub(r"[^A-Za-z0-9 &-]+", "", qd.profile(tenant_id)["name"]).strip()[:40]
    return f"{full_number(q)} {biz}.pdf".strip()


def stored_pdf(tenant_id: int, qid: int):
    conn, cur = _db()
    try:
        cur.execute("SELECT pdf FROM quotations WHERE id=%s AND tenant_id=%s", (qid, tenant_id))
        r = cur.fetchone()
        return bytes(r["pdf"]) if r and r["pdf"] is not None else None
    finally:
        cur.close(); conn.close()


# ── the covering message (buyer's language) ─────────────────────────────────

_WORDS = {
    "fr": {"bonjour", "merci", "je", "vous", "nous", "pour", "avec", "les", "des", "une", "votre", "prix", "devis",
           "livraison", "commande", "il", "faut", "combien", "s'il", "plaît"},
    "es": {"hola", "gracias", "por", "favor", "usted", "para", "con", "los", "las", "una", "precio", "necesito",
           "quiero", "presupuesto", "pedido", "envío", "cuánto", "buenos", "días"},
    "pt": {"olá", "obrigado", "obrigada", "você", "para", "com", "os", "uma", "preço", "preciso", "quero",
           "orçamento", "entrega", "pedido", "bom", "dia", "quanto", "prazo"},
    "de": {"guten", "tag", "danke", "bitte", "wir", "sie", "ihr", "ihre", "und", "für", "mit", "die", "der",
           "das", "angebot", "anfrage", "lieferung", "preis", "brauchen", "möglich", "grüßen", "stück", "kartons"},
}


def detect_lang(text: str) -> str:
    t = (text or "").lower()
    if not t.strip():
        return "en"
    letters = [c for c in t if c.isalpha()]
    if letters and sum(1 for c in letters if "؀" <= c <= "ۿ") / len(letters) > 0.3:
        return "ar"
    words = re.findall(r"[a-zà-ÿßäöü']+", t)
    if not words:
        return "en"
    scores = {k: sum(1 for w in words if w in v) for k, v in _WORDS.items()}
    if re.search(r"[äöüß]", t):
        scores["de"] += 2
    if re.search(r"[ãõ]|ção", t):
        scores["pt"] += 2
    if re.search(r"[ñ¿¡]", t):
        scores["es"] += 2
    if re.search(r"[èêëàâçùûœ]", t):
        scores["fr"] += 1
    best = max(scores, key=scores.get)
    return best if scores[best] >= 2 and scores[best] >= 0.15 * len(words) else "en"


LANGS = [("en", "English"), ("fr", "French"), ("es", "Spanish"), ("pt", "Portuguese"), ("de", "German"), ("ar", "Arabic")]
COVER = {
    "en": ("Quotation {number} · {biz}",
           "Hello {name},\n\nPlease find attached our quotation {number} for your request, valid until {valid}.\n\n"
           "To accept, just reply with your order number. Any questions, I'm happy to help.\n\nKind regards,\n{sender}\n{biz}"),
    "fr": ("Devis {number} · {biz}",
           "Bonjour {name},\n\nVeuillez trouver ci-joint notre devis {number} pour votre demande, valable jusqu'au {valid}.\n\n"
           "Pour l'accepter, répondez simplement avec votre numéro de commande. Je reste à votre disposition pour toute question.\n\n"
           "Cordialement,\n{sender}\n{biz}"),
    "es": ("Presupuesto {number} · {biz}",
           "Hola {name}:\n\nAdjuntamos nuestro presupuesto {number} para su solicitud, válido hasta el {valid}.\n\n"
           "Para aceptarlo, responda con su número de pedido. Quedo a su disposición para cualquier pregunta.\n\n"
           "Saludos cordiales,\n{sender}\n{biz}"),
    "pt": ("Orçamento {number} · {biz}",
           "Olá {name},\n\nSegue em anexo o nosso orçamento {number} para o seu pedido, válido até {valid}.\n\n"
           "Para aceitar, basta responder com o número da sua encomenda. Estou à disposição para qualquer dúvida.\n\n"
           "Com os melhores cumprimentos,\n{sender}\n{biz}"),
    "de": ("Angebot {number} · {biz}",
           "Guten Tag {name},\n\nanbei erhalten Sie unser Angebot {number} zu Ihrer Anfrage, gültig bis {valid}.\n\n"
           "Zur Bestellung antworten Sie einfach mit Ihrer Bestellnummer. Bei Fragen helfe ich Ihnen gern.\n\n"
           "Mit freundlichen Grüßen\n{sender}\n{biz}"),
    "ar": ("عرض السعر {number} · {biz}",
           "مرحبًا {name}،\n\nتجدون مرفقًا عرض السعر {number} لطلبكم، وهو ساري حتى {valid}.\n\n"
           "للموافقة، يكفي الرد برقم طلبكم. يسعدني الإجابة عن أي سؤال.\n\nمع أطيب التحيات،\n{sender}\n{biz}"),
}


def cover(lang: str, q: dict, req: dict, tenant_id: int, link: str = None) -> tuple:
    lang = lang if lang in COVER else "en"
    subj, body = COVER[lang]
    if link:
        # Online quotations (2026-11-10): the accept paragraph carries the link.
        import quote_online
        parts = body.split("\n\n")
        if len(parts) >= 4:
            parts[2] = quote_online.cover_paragraph(tenant_id, lang, link)
            body = "\n\n".join(parts)
    vu = datetime.strptime(q["data"]["valid_until"], "%Y-%m-%d").date()
    vals = {"number": full_number(q), "biz": qd.profile(tenant_id)["name"],
            "name": (req.get("buyer_name") or "").split()[0] if req.get("buyer_name") else "",
            "valid": vu.strftime("%d.%m.%Y") if lang in ("de", "fr", "es", "pt") else vu.strftime("%d %B %Y").lstrip("0"),
            "sender": (q["data"].get("prepared_by") or {}).get("name") or ""}
    text = body.format(**vals).replace(" ,", ",").replace("Hello ,", "Hello,").replace("Bonjour ,", "Bonjour,")
    text = text.replace("Hola :", "Hola:").replace("Olá ,", "Olá,").replace("Guten Tag ,", "Guten Tag,")
    return subj.format(**vals), text


def ai_cover(q: dict, tenant_id: int, link: str = None):
    """The AI Agent's covering message (AI Agent draft, 10 Nov 2026), with the
    online-quotation paragraph and the salesperson's name added here, so the
    AI Agent never writes a link or signs for anyone. None when there is none."""
    c = ((q.get("data") or {}).get("ai_draft") or {}).get("cover")
    if not c or not c.get("body"):
        return None
    lang = c.get("lang") if c.get("lang") in COVER else "en"
    parts = [c["body"].strip()]
    if link:
        import quote_online
        parts.append(quote_online.cover_paragraph(tenant_id, lang, link))
    sender = ((q.get("data") or {}).get("prepared_by") or {}).get("name") or ""
    parts.append("\n".join(x for x in (sender, qd.profile(tenant_id)["name"]) if x))
    subj = c.get("subject") or cover(lang, q, {}, tenant_id)[0]
    return {"lang": lang, "subject": subj, "body": "\n\n".join(parts)}


# ── sending ─────────────────────────────────────────────────────────────────

def wa_ready(tenant_id: int, phone: str) -> tuple:
    """(True, number row) when a WhatsApp document can go now, else (False, why)."""
    import auto_followups as af
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) < 7:
        return False, "No WhatsApp number for this buyer."
    conn, cur = _db()
    try:
        if not af.window_open(cur, tenant_id, digits):
            return False, ("The buyer hasn't written on WhatsApp in the last 24 hours, so WhatsApp only allows an "
                           "approved template. Send it by email instead.")
        num = af.sending_number(cur, tenant_id, af.get_settings(tenant_id, cur), digits)
        if not num:
            return False, "No WhatsApp number is connected."
        return True, num
    finally:
        cur.close(); conn.close()


def send(tenant_id: int, qid: int, via: str, to: str, subject: str, message: str, actor: dict, checked: bool = False) -> tuple:
    """Make the PDF, send it, mark the quotation sent and the request Quote sent.
    checked = the last HubSpot check was just done."""
    if not checked:
        why = last_check(tenant_id, qid)
        if why:
            return False, why
    q = get(tenant_id, qid)
    if not q or q["status"] != "draft":
        return False, "Only a draft quotation can be sent."
    req = qr.get(tenant_id, q["request_id"]) if q["request_id"] else None
    if not req:
        return False, "The request for this quotation is gone."
    chk = checks(tenant_id, q, req)
    if not can_send(chk):
        return False, "Fix the red items before sending: " + "; ".join(t for lvl, t in chk if lvl == "bad")
    message = (message or "").strip()[:4000]
    if not message:
        return False, "Write a short covering message."
    if not _claim(qid):
        return False, "This quotation is being sent already."
    try:
        ok, why = _send(tenant_id, q, req, via, to, subject, message, actor)
    except Exception as e:
        print(f"⚠️ quotation send {qid}:", e)
        ok, why = False, "Something went wrong sending it. Please try again."
    if not ok:
        _release(qid)
    return ok, why


def _claim(qid: int) -> bool:
    """Mark the draft 'sending' so a second click can't send it twice. One
    left 'sending' by a crash is free again after 5 minutes."""
    conn, cur = _db()
    try:
        cur.execute("""UPDATE quotations SET status='sending', updated_at=NOW() WHERE id=%s
                         AND (status='draft' OR (status='sending' AND updated_at < NOW() - INTERVAL '5 minutes'))""",
                    (qid,))
        conn.commit()
        return cur.rowcount == 1
    finally:
        cur.close(); conn.close()


def _release(qid: int):
    conn, cur = _db()
    try:
        cur.execute("UPDATE quotations SET status='draft', updated_at=NOW() WHERE id=%s AND status='sending'", (qid,))
        conn.commit()
    finally:
        cur.close(); conn.close()


def _send(tenant_id, q, req, via, to, subject, message, actor) -> tuple:
    qid = q["id"]
    # "Quote prepared in Xero": the buyer gets the quotation as a Xero quote: Xero's own PDF (its Xero branding), marked Sent
    # in Xero once the buyer has it, then followed there.
    xero = None
    try:
        import xero_link as _X
        # "Quote prepared in PhiXtra": sent first, then added to Xero, as for HubSpot (28 Dec 2026).
        if _X.sends_xero_quote(tenant_id):
            if via == "whatsapp":
                ok_wa, why_wa = wa_ready(tenant_id, to)
                if not ok_wa:
                    return False, why_wa          # before anything is made in Xero
            ok_x, xero = _X.prepare_quotation(tenant_id, q, req, actor)
            if not ok_x:
                return False, xero

    except Exception as e:
        print(f"⚠️ quotation via Xero {qid}:", e)
        return False, "Couldn't make the quotation in Xero just now. Nothing was sent. Please try again."
    # Business Central (21 Dec 2026): "Business Central's quote PDF" chosen → the sales
    # quote is made first and the buyer gets Business Central's own PDF.
    bcx = None
    try:
        import bc_link as _B
        if not xero and _B.bc_pdf(tenant_id):
            if via == "whatsapp":
                ok_wa, why_wa = wa_ready(tenant_id, to)
                if not ok_wa:
                    return False, why_wa          # before anything is made in Business Central
            ok_b, bcx = _B.prepare_quotation(tenant_id, q, req, actor)
            if not ok_b:
                return False, bcx
    except Exception as e:
        print(f"⚠️ quotation via Business Central {qid}:", e)
        return False, "Couldn't make the quotation in Business Central just now. Nothing was sent. Please try again."
    # 22 Dec 2026 (user): "Quote prepared in HubSpot" → the buyer gets the HubSpot quote:
    # its PDF and its HubSpot page in place of PhiXtra's online link.
    hsq = None
    try:
        import hubspot_link as _H
        # A Xero copy (products from Xero) doesn't stop it: only Xero's own PDF does (22 Dec 2026).
        if not (xero and xero.get("pdf")) and not bcx and _H.sends_hubspot_quote(tenant_id):
            if via == "whatsapp":
                ok_wa, why_wa = wa_ready(tenant_id, to)
                if not ok_wa:
                    return False, why_wa          # before anything is published in HubSpot
            ok_h, hsq = _H.prepare_quotation(tenant_id, q, req, actor)
            if not ok_h:
                return False, hsq
            message = _hubspot_link_in(tenant_id, q, message, hsq["link"])
    except Exception as e:
        print(f"⚠️ quotation via HubSpot {qid}:", e)
        return False, "Couldn't make the HubSpot quote just now. Nothing was sent. Please try again."
    try:
        pdf = xero["pdf"] if xero and xero.get("pdf") else (bcx["pdf"] if bcx else (hsq["pdf"] if hsq else make_pdf(tenant_id, q, req)))
    except Exception as e:
        print(f"⚠️ quotation PDF {qid}:", e)
        return False, "The PDF couldn't be made just now. Please try again in a minute."
    fname = pdf_name(tenant_id, q)
    doc = to_doc(tenant_id, q, qd.get(tenant_id), req)
    person = q["data"].get("prepared_by") or {}
    biz = qd.profile(tenant_id)["name"]
    if via == "email":
        to = (to or "").strip().lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", to):
            return False, "That email address doesn't look right."
        from portal_utils import send_email_with_attachment
        s = qd.get(tenant_id)
        reply = person.get("email") or s.get("email") or None
        body_html = ('<div style="font-family:Arial,sans-serif;font-size:14px;line-height:1.6;color:#17212E;white-space:pre-line">'
                     + _html.escape(message) + "</div>")
        ok = send_email_with_attachment(to, (subject or "").strip()[:200] or f"Quotation {full_number(q)}", body_html,
                                        pdf, fname, "application/pdf", text_body=message,
                                        from_name=(f"{person.get('name')} at {biz}" if person.get("name") else biz),
                                        reply_to=reply, cc_email=reply)
        if not ok:
            return False, "The email couldn't be sent just now. Please try again."
    elif via == "whatsapp":
        ok_wa, num = wa_ready(tenant_id, to)
        if not ok_wa:
            return False, num
        ok, why = _send_wa_document(tenant_id, num, re.sub(r"\D", "", to), pdf, fname, message, actor)
        if not ok:
            return False, why
        to = re.sub(r"\D", "", to)
    elif via == "chat":
        # Core flow (22 Dec 2026): your AI Agent puts the quotation in the buyer's website chat
        # (message with the online link) when that is the only way to reach them.
        import rfq_ai_send as _ras
        ok_c, why_c = _ras._post_chat(tenant_id, to, message, label=biz)
        if not ok_c:
            return False, f"The website chat didn't take the message ({why_c})."
    else:
        return False, "Choose email or WhatsApp."
    conn, cur = _db()
    try:
        cur.execute("""UPDATE quotations SET status='sent', pdf=%s, total=%s, sent_at=NOW(), sent_via=%s, sent_to=%s,
                              sent_by=%s, updated_at=NOW() WHERE id=%s AND status='sending'""",
                    (psycopg2.Binary(pdf), doc["total"], via, to[:255], actor["label"][:200], qid))
        cur.execute("UPDATE quotations SET data = data || %s WHERE id=%s",       # shown on its Sent page (26 Dec 2026)
                    (psycopg2.extras.Json({"sent_text_enc": data_crypto.enc(message or "")}), qid))
        import quote_reminders as _QM      # approving a quotation covers its reminders (26 Dec 2026)
        _QM.cover(cur, tenant_id, qid)
        if q["version"] > 1:
            cur.execute("""UPDATE quotations SET status='superseded', updated_at=NOW()
                            WHERE tenant_id=%s AND request_id=%s AND status='sent' AND id<>%s""",
                        (tenant_id, q["request_id"], qid))
        conn.commit()
    finally:
        cur.close(); conn.close()
    ok, msg = qr.mark_sent(tenant_id, q["request_id"], {
        "value": doc["total"], "currency": doc["currency"], "valid_until": doc["valid_until"],
        "number": full_number(q), "via": via, "pdf": pdf, "pdf_name": fname}, actor)
    xnote = ""
    if xero:
        try:
            import xero_link as _X
            xnote = _X.finish_quotation(tenant_id, q["request_id"], xero["view"], via, actor) or ""
            xnote = f" It's quote {xero['view'].get('quote_number')} in Xero." + xnote
        except Exception as e:
            print(f"⚠️ quotation via Xero finish {qid}:", e)
            xnote = " The buyer has it, but Xero wasn't updated: mark the quote Sent in Xero."
    x_products = bool(xero)
    if not xero:
        try:
            import xero_link as _X
            if _X.quotes_via_xero(tenant_id):
                x_products = _X.products_in_xero(tenant_id)
                xnote = _X.push_sent(tenant_id, q, req, actor)
        except Exception as e:
            print(f"⚠️ quotation to Xero {qid}:", e)
            xnote = " Xero wasn't updated just now."
    # HubSpot (19 Dec 2026): the sent quotation goes onto the buyer's deal in HubSpot.
    try:
        import hubspot_link as _H
        if hsq:
            xnote += f" It's HubSpot quote {hsq.get('number') or ''} on the buyer's deal.".replace("  ", " ")
        elif _H.quotes_to_hubspot(tenant_id):
            xnote += _H.push_quotation(tenant_id, q, req, actor) or ""
    except Exception as e:
        print(f"⚠️ quotation to HubSpot {qid}:", e)
        xnote += " HubSpot wasn't updated just now."
    # Business Central (21 Dec 2026): the sent quotation is a BC sales quote.
    try:
        import bc_link as _B
        if bcx:
            xnote += _B.finish_quotation(tenant_id, q["request_id"], bcx["view"], via, actor) or ""
        elif not x_products and _B.quotes_to_bc(tenant_id):
            xnote += _B.push_quotation(tenant_id, q, req, actor) or ""
    except Exception as e:
        print(f"⚠️ quotation to Business Central {qid}:", e)
        xnote += " Business Central wasn't updated just now."
    return True, (f"Quotation {full_number(q)} sent by {({'email': 'email', 'chat': 'website chat'}).get(via, 'WhatsApp')}. "
                  + (msg if ok else "") + xnote)


def _hubspot_link_in(tenant_id: int, q: dict, message: str, hs_link: str) -> str:
    """The covering message points to the HubSpot quote page, not PhiXtra's online link."""
    try:
        import quote_online as qon
        own = qon.link_for_quotation(tenant_id, q)
    except Exception:
        own = None
    if own and own in message:
        return message.replace(own, hs_link)
    return (message.rstrip() + "\n\nView your quotation: " + hs_link) if hs_link not in message else message


def _send_wa_document(tenant_id, num, phone, pdf, fname, caption, actor) -> tuple:
    """Upload the PDF to Meta, send it as a document with the message as its
    caption, and show it in the Inbox like any message the team sends."""
    import requests as _req
    import auto_followups as af
    headers = {"Authorization": f"Bearer {num['access_token']}"}
    try:
        up = _req.post(f"{af.GRAPH}/{num['phone_number_id']}/media", headers=headers,
                       data={"messaging_product": "whatsapp", "type": "application/pdf"},
                       files={"file": (fname, pdf, "application/pdf")}, timeout=30)
        media_id = up.json().get("id") if up.status_code == 200 else None
        if not media_id:
            print(f"⚠️ quotation WA upload {up.status_code} {up.text[:300]}")
            return False, "WhatsApp didn't accept the PDF. Send it by email instead."
        r = _req.post(f"{af.GRAPH}/{num['phone_number_id']}/messages", headers=headers, timeout=20,
                      json={"messaging_product": "whatsapp", "recipient_type": "individual", "to": phone,
                            "type": "document", "document": {"id": media_id, "filename": fname,
                                                             "caption": caption[:1024]}})
        if r.status_code != 200:
            print(f"⚠️ quotation WA send {r.status_code} {r.text[:300]}")
            return False, "WhatsApp didn't accept the message. Send it by email instead."
        meta_id = (r.json().get("messages") or [{}])[0].get("id")
    except Exception as e:
        print("⚠️ quotation WA:", e)
        return False, "Couldn't reach WhatsApp just now. Please try again."
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO wa_message_log (tenant_id, phone_number_id, customer_phone, direction, content,
                           message_type, meta_message_id, sent_by_label)
                       VALUES (%s,%s,%s,'outbound',%s,'agent_reply',%s,%s)""",
                    (tenant_id, num["phone_number_id"], phone, data_crypto.enc(f"📄 {fname}\n\n{caption}"), meta_id, actor["label"][:200]))
        conn.commit()
    except Exception as e:
        conn.rollback()
        print("⚠️ quotation WA log:", e)
    finally:
        cur.close(); conn.close()
    return True, ""


# ── Shopify Part 5 (3 Nov 2026): a trade customer's own Shopify prices ────
# Plan https://claude.ai/artifact/Ev9UoRU1XMbjZ4zGKoZEbX. PhiXtra fills the
# site's catalogue / volume price and checks the site's rules; the
# salesperson can still change every price.

def _variant(ln: dict):
    sh = ln.get("shopify") or {}
    return next((v for v in sh.get("variants") or [] if v["id"] == ln.get("variant_id")), None)


def line_name(ln: dict) -> str:
    v = _variant(ln)
    if v and v.get("title") and v["title"] != "Default Title" and len((ln.get("shopify") or {}).get("variants") or []) > 1:
        return f"{ln['name']} \u2014 {v['title']}"
    return ln["name"]


def apply_shopify(tenant_id: int, data: dict, req: dict):
    """Fill a draft from the trade customer's site in Shopify. Returns the
    site's currency, or None (not a recognised trade customer / no site yet /
    Shopify not reachable: lines keep what they have)."""
    if not req.get("lead_id"):
        return None
    try:
        import shopify_b2b, shopify_prices as sp
        card = shopify_b2b.lead_card(tenant_id, req["lead_id"])
    except Exception as e:
        print("⚠️ quotation Shopify trade card:", e)
        return None
    if not card:
        data.pop("shopify_site", None)
        return None
    loc = card.get("location")
    if not loc:
        data["shopify_site"] = {"company": card["company"], "needs_site": True}
        return None
    prices = sp.site_prices(tenant_id, loc["location_id"], [ln.get("product_id") for ln in data["lines"]])
    if not prices and any(sp.is_shopify_product(ln.get("product_id")) for ln in data["lines"]):
        data["shopify_site"] = {"company": card["company"], "name": loc["name"], "location_id": loc["location_id"],
                                "unreachable": True}
        return None
    currency = next((p["currency"] for p in prices.values() if p.get("currency")), None)
    data["shopify_site"] = {"company": card["company"], "name": loc["name"], "location_id": loc["location_id"],
                            "payment_terms": loc.get("payment_terms") or "", "currency": currency}
    if loc.get("payment_terms") and not data.get("payment_terms"):
        data["payment_terms"] = loc["payment_terms"]
    for ln in data["lines"]:
        info = prices.get(ln.get("product_id"))
        if not info:
            continue
        vs = sp.real_variants(info)
        old_auto = ln.get("auto_price")
        ln["shopify"] = {"published": info["published"], "variants": vs}
        if ln.get("variant_id") not in [v["id"] for v in vs]:
            ln["variant_id"] = vs[0]["id"] if len(vs) == 1 else None
        v = _variant(ln)
        if not v:
            ln.pop("auto_price", None); ln.pop("price_src", None)
            continue
        _fix_rule_qty(ln, card.get("company") or "")
        p, brk = sp.unit_price(v, ln.get("qty"))
        if v.get("sku"):
            ln["code"] = v["sku"]
        if p is not None and (ln.get("price") is None or ln.get("price") == old_auto
                              or (old_auto is None and ln.get("price") == ln.get("list_price"))):
            ln["price"] = p
        ln["auto_price"] = p
        ln["price_src"] = f"volume price from {brk}" if brk else "catalogue price"
    return currency


def _fix_rule_qty(ln: dict, company: str):
    """Shopify Part 5: a quantity Shopify would refuse is changed to the
    nearest allowed one, with the reason shown under the line."""
    v = _variant(ln)
    if not v:
        return
    import shopify_prices as sp
    new, why = sp.fix_qty(v, ln.get("qty"), company)
    if why:
        ln["qty"] = float(new); ln["qty_fixed"] = why
    elif not ln.get("qty_fixed"):
        ln.pop("qty_fixed", None)


def _fill_new_store_lines(tenant_id: int, d: dict):
    """A store product with options that staff added to the draft: its options to choose from."""
    new = [ln for ln in d.get("lines") or [] if ln.get("product_id") and not ln.get("shopify") and not ln.get("mto")]
    products = qr.products_for(tenant_id, [ln["product_id"] for ln in new]) if new else {}
    for ln in new:
        p = products.get(ln["product_id"])
        if (p or {}).get("options"):
            typed = ln.get("price")
            ln.update(priced(ln, p)[0])
            if typed is not None:
                ln["price"] = typed


def _fill_new_shopify_lines(tenant_id: int, q: dict, d: dict):
    """A Shopify product added to the draft after it was made has no variants
    or account prices yet: read them now (same as Refresh Shopify prices)."""
    site = d.get("shopify_site") or {}
    if not site.get("location_id") or site.get("needs_site"):
        return
    try:
        import shopify_prices as sp
    except Exception:
        return
    if not any(sp.is_shopify_product(ln.get("product_id")) and (ln.get("shopify") or {"store": True}).get("store") for ln in d.get("lines") or []):
        return
    req = qr.get(tenant_id, q["request_id"]) if q.get("request_id") else None
    try:
        apply_shopify(tenant_id, d, req or {})
    except Exception as e:
        print("⚠️ quotation new Shopify lines:", e)


def keep_shopify(old: dict, new: dict):
    """On save: the Shopify facts come from PhiXtra's last read, never from
    the browser; the chosen variant must be one of the product's variants."""
    if old.get("shopify_site"):
        new["shopify_site"] = old["shopify_site"]
    olds = {}
    for ln in old.get("lines") or []:
        if ln.get("shopify") and ln.get("product_id"):
            olds.setdefault(ln["product_id"], ln)
    for ln in new["lines"]:
        o = olds.get(ln.get("product_id"))
        if not o:
            ln.pop("variant_id", None)
            continue
        if o["shopify"].get("store"):
            import store_options
            store_options.keep_on_save(ln, o)
            continue
        ln["shopify"] = o["shopify"]
        ids = [v["id"] for v in o["shopify"].get("variants") or []]
        if ln.get("variant_id") not in ids:
            ln["variant_id"] = o.get("variant_id") if o.get("variant_id") in ids else (ids[0] if len(ids) == 1 else None)
        v = _variant(ln)
        if v:
            import shopify_prices as sp
            _fix_rule_qty(ln, (new.get("shopify_site") or {}).get("company") or "")
            p, brk = sp.unit_price(v, ln.get("qty"))
            # The price still is the list price or PhiXtra's last fill: use
            # the buyer's own Shopify price (a price the salesperson typed stays).
            if p is not None and (ln.get("price") is None or ln.get("price") == ln.get("list_price")
                                  or (o.get("auto_price") is not None and ln.get("price") == o.get("auto_price"))):
                ln["price"] = p
            ln["auto_price"] = p
            ln["price_src"] = f"volume price from {brk}" if brk else "catalogue price"


def refresh_shopify(tenant_id: int, qid: int) -> tuple:
    """'Refresh Shopify prices' on a draft."""
    q = get(tenant_id, qid)
    if not q or q["status"] != "draft":
        return False, "Only a draft can be refreshed."
    req = qr.get(tenant_id, q["request_id"]) if q.get("request_id") else None
    d = dict(q["data"])
    currency = apply_shopify(tenant_id, d, req or {})
    site = d.get("shopify_site") or {}
    if site.get("needs_site"):
        return False, f"Choose which {site['company']} site this is for on the request page first."
    if site.get("unreachable"):
        return False, "Shopify couldn't be reached just now. Please try again in a minute."
    if not site:
        return False, "This buyer isn't one of your Shopify trade customers."
    doc = to_doc(tenant_id, {**q, "data": d}, qd.get(tenant_id))
    conn, cur = _db()
    try:
        cur.execute("""UPDATE quotations SET data=%s, total=%s, currency=COALESCE(%s, currency), updated_at=NOW()
                        WHERE id=%s AND status='draft'""",
                    (psycopg2.extras.Json(d), doc["total"], currency, qid))
        conn.commit()
    finally:
        cur.close(); conn.close()
    return True, f"Prices refreshed from Shopify for {site['company']} ({site['name']})."


def rule_blocked(d: dict) -> bool:
    """A quantity Shopify would refuse is still on the draft."""
    import shopify_prices as sp
    return any(_variant(ln) and sp.rule_problems(_variant(ln), ln.get("qty")) for ln in d.get("lines") or [])


def shopify_checks(d: dict) -> list:
    import shopify_prices as sp
    out = []
    site = d.get("shopify_site") or {}
    if site.get("needs_site"):
        out.append(("warn", f"Choose which {site['company']} site this is for (on the request page), "
                            "then press Refresh Shopify prices to use their own prices"))
        return out
    if site.get("unreachable"):
        out.append(("warn", "Shopify couldn't be reached for this buyer's own prices. Press Refresh Shopify prices"))
    novar, rules, notcat, differ, missed = [], [], [], [], []
    noopt = [ln["name"] for ln in d.get("lines") or [] if (ln.get("shopify") or {}).get("store") and not _variant(ln)]
    if noopt:
        out.append(("bad", "Choose the option for: " + ", ".join(noopt)))
    for ln in d.get("lines") or []:
        sh = ln.get("shopify")
        if not sh or sh.get("store"):
            continue
        if not sh.get("published", True):
            notcat.append(ln["name"])
        v = _variant(ln)
        if not v:
            if len(sh.get("variants") or []) > 1:
                novar.append(ln["name"])
            continue
        probs = sp.rule_problems(v, ln.get("qty"))
        if probs:
            rules.append(f"{line_name(ln)}: " + ", ".join(probs))
        auto = ln.get("auto_price")
        price = ln.get("price")
        if auto is not None and price is not None and abs(float(price) - float(auto)) > 0.004:
            differ.append(f"{line_name(ln)} ({'%g' % price} here, {'%g' % auto} in Shopify)")
        best, _ = sp.unit_price(v, ln.get("qty"))
        if best is not None and price is not None and auto is not None and best < float(price) - 0.004 \
                and abs(float(price) - float(auto)) > 0.004 and best == auto:
            pass  # already reported as a price difference
        elif best is not None and price is not None and best < float(price) - 0.004 and auto is not None and best < auto:
            missed.append(line_name(ln))
    if novar:
        out.append(("bad", "Choose the variant for: " + ", ".join(novar)))
    if rules:
        out.append(("bad", f"Fix the quantities for {site.get('company', 'the buyer')}'s Shopify rules first "
                           "(press Fix quantities): " + "; ".join(rules)))
    if notcat:
        out.append(("warn", f"Not in {site.get('company', 'the buyer')}'s Shopify catalogue: " + ", ".join(notcat)))
    if differ:
        out.append(("warn", f"Different from {site.get('company', 'the buyer')}'s Shopify price (they see their own price "
                            "when they log in): " + "; ".join(differ)))
    if missed:
        out.append(("warn", "A cheaper volume price applies at this quantity for: " + ", ".join(missed)))
    if site and not (novar or rules or notcat or differ or missed) and any((ln.get("shopify") or {"store": 1}).get("store") is None for ln in d.get("lines") or []):
        out.append(("ok", f"Prices and quantities match {site['company']}'s Shopify account ({site.get('name')})"))
    return out
