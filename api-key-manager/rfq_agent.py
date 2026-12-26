"""
rfq_agent.py — Autonomous RFQ Agent, Part 1 (17 Dec 2026).

Approved mock-up https://claude.ai/artifact/KGhwmtLT6CWbeWwUtAeazC.
Side menu "RFQ Agent" (page heading "Autonomous RFQ Agent"), all paid plans
(plan tick "rfq.page").

A product in My Products & Services (added here or from a connected app) can be
switched to MADE TO ORDER. It then keeps, in PhiXtra only (product_mto), the
details the AI Agent must collect from the customer. The AI Agent replies
automatically, collects those details (reading photos / sketches too), and when
every must-have detail is there the request goes to the team, the AI Agent
drafts the quotation, a team member types the price (Part 1) and a manager
approves it before it is sent (decided 17 Dec 2026: always a manager, plus the
usual Quotation settings › Approvals rules).

Part 2 (17 Dec 2026, rfq_price.py): price rules (RFQ Agent › Price rules), Try it,
and on Growth and Scale the price in the chat straight away; the draft quotation
gets the same figures. Excel price table: not built (format not decided).

The quote request (quote_requests) carries:
  rfq          TRUE for a request with at least one made-to-order line
  rfq_summary  "Interested in": a short summary of the whole request (AI)
  rfq_missing  must-have details still missing, [{"product", "name"}]; while
               any is missing the AI Agent is still working: no clock, no alert
and each made-to-order line {"mto": true, "details": {name: value}, "mto_missing": [...]}.
"""
import json
import re
from datetime import datetime, timezone

import psycopg2.extras

from db import get_db_connection

# Detail types (board 1b). key → (label, how the AI Agent asks / checks)
TYPES = [
    ("list", "Choice from a list"),
    ("number", "Number with a unit"),
    ("size", "Size"),
    ("split", "Quantity split"),
    ("text", "Text"),
    ("file", "Photo or file"),
    ("date", "Date"),
    ("place", "Delivery place"),
]
TYPE_WORDS = dict(TYPES)
UNITS = ["mm", "cm", "inches", "metres"]
MEASURES = [("wh", "Width × height"), ("lwh", "Length × width × height"), ("dh", "Diameter × height")]
MEASURE_WORDS = dict(MEASURES)
# Full address first and by default (17 Dec 2026, user: not every country uses postcodes)
PLACE_ASK = [("address", "Full address"), ("town", "Town or city"), ("postcode", "Postcode")]
PLACE_WORDS = dict(PLACE_ASK)
MAX_DETAILS = 25
MAX_OPTIONS = 40
PLAN_KEY = "rfq.page"

_tables_ok = False


def _db():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def ensure_tables():
    global _tables_ok
    if _tables_ok:
        return
    conn, cur = _db()
    try:
        cur.execute("""SELECT to_regclass('product_mto') IS NOT NULL
                              AND (SELECT count(*) FROM information_schema.columns WHERE table_schema='public'
                                    AND table_name='quote_requests'
                                    AND column_name IN ('rfq','rfq_summary','rfq_missing')) = 3
                              AND EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='public'
                                    AND table_name='product_mto' AND column_name='rules') AS ok""")
        if cur.fetchone()["ok"]:
            _tables_ok = True
            return
        cur.execute("SET lock_timeout = '5s'")
        cur.execute("""CREATE TABLE IF NOT EXISTS product_mto (
                           tenant_id   INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                           product_id  VARCHAR(64) NOT NULL,
                           details     JSONB NOT NULL DEFAULT '[]'::jsonb,
                           min_qty     NUMERIC(14,2),
                           lead_days   INTEGER,
                           price_method VARCHAR(12) NOT NULL DEFAULT 'team',
                           updated_by  VARCHAR(200),
                           updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           PRIMARY KEY (tenant_id, product_id))""")
        # Part 2: the product's price rules (rfq_price.py)
        cur.execute("ALTER TABLE product_mto ADD COLUMN IF NOT EXISTS rules JSONB NOT NULL DEFAULT '{}'::jsonb")
        cur.execute("ALTER TABLE quote_requests ADD COLUMN IF NOT EXISTS rfq BOOLEAN NOT NULL DEFAULT FALSE")
        cur.execute("ALTER TABLE quote_requests ADD COLUMN IF NOT EXISTS rfq_summary VARCHAR(300)")
        cur.execute("ALTER TABLE quote_requests ADD COLUMN IF NOT EXISTS rfq_missing JSONB")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_quote_requests_rfq ON quote_requests (tenant_id, created_at DESC) WHERE rfq")
        conn.commit()
        _tables_ok = True
    except Exception as e:
        conn.rollback()
        print("⚠️ rfq_agent tables:", e)
    finally:
        cur.close(); conn.close()


# ── plan ────────────────────────────────────────────────────────────────────

def allowed(tenant_id) -> bool:
    """RFQ Agent: the plan tick rfq.page (all paid plans), and Quotations,
    which carries the request, the draft and the approval. PhiXtra always."""
    if not tenant_id:
        return False
    try:
        import accounts_core
        if accounts_core.is_platform_tenant(tenant_id):
            return True
    except Exception:
        pass
    import quote_requests as qr
    if not qr.allowed(tenant_id):
        return False
    conn, cur = _db()
    try:
        cur.execute("""SELECT 1 FROM tenants t JOIN plan_feature_grants g ON g.plan_id = t.plan_id
                        WHERE t.id = %s AND g.feature_key = %s LIMIT 1""", (int(tenant_id), PLAN_KEY))
        return cur.fetchone() is not None
    finally:
        cur.close(); conn.close()


# ── made-to-order details (board 1b) ────────────────────────────────────────

def _txt(v, n=200) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()[:n]


def _num(v, lo=0.0, hi=1e9):
    try:
        x = float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return x if lo <= x <= hi else None


def clean_detail(d: dict):
    """One detail as the editor sends it → the stored form, or None."""
    if not isinstance(d, dict):
        return None
    name = _txt(d.get("name"), 80)
    kind = d.get("type") if d.get("type") in TYPE_WORDS else "text"
    if not name:
        return None
    out = {"name": name, "type": kind, "must": bool(d.get("must")), "hint": _txt(d.get("hint"), 300)}
    if kind in ("list", "number", "size", "file", "text") and d.get("price"):
        out["price"] = True      # "Changes the price": can be used in the price rules (Part 2)
    if kind == "list":
        opts, seen = [], set()
        for o in d.get("options") or []:
            o = _txt(o, 80)
            if o and o.lower() not in seen:
                seen.add(o.lower()); opts.append(o)
        out["options"] = opts[:MAX_OPTIONS]
        out["multi"] = bool(d.get("multi"))
    elif kind == "number":
        out["unit"] = _txt(d.get("unit"), 20)
        out["min"], out["max"] = _num(d.get("min")), _num(d.get("max"))
    elif kind == "size":
        out["measure"] = d.get("measure") if d.get("measure") in MEASURE_WORDS else "wh"
        out["unit"] = d.get("unit") if d.get("unit") in UNITS else "cm"
        out["min"], out["max"] = _num(d.get("min")), _num(d.get("max"))
        out["from_photo"] = bool(d.get("from_photo"))
    elif kind == "split":
        out["by"] = _txt(d.get("by"), 60)
        out["min_total"] = _num(d.get("min_total"))
    elif kind == "text":
        n = _num(d.get("max_len"), 1, 2000)
        out["max_len"] = int(n) if n else None
    elif kind == "file":
        out["what"] = _txt(d.get("what"), 160)
    elif kind == "place":
        out["ask"] = d.get("ask") if d.get("ask") in PLACE_WORDS else "address"
    return out


def summary(d: dict) -> str:
    """The one line under each detail card (board 1b)."""
    k = d.get("type")
    g = lambda x: ("%g" % x) if isinstance(x, (int, float)) else ""
    if k == "list":
        o = d.get("options") or []
        s = ", ".join(o[:4]) + (f" + {len(o) - 4} more" if len(o) > 4 else "")
        return (s or "No choices yet") + (" · more than one allowed" if d.get("multi") else "")
    if k == "number":
        rng = f"{g(d.get('min'))}–{g(d.get('max'))}" if d.get("min") is not None and d.get("max") is not None else ""
        return " ".join(x for x in ("Number", rng, d.get("unit") or "") if x)
    if k == "size":
        rng = f" · {g(d.get('min'))}–{g(d.get('max'))} {d.get('unit')}" if d.get("min") is not None and d.get("max") is not None else ""
        return MEASURE_WORDS.get(d.get("measure"), "Size") + f" in {d.get('unit')}" + rng + (
            " · read from a photo or sketch" if d.get("from_photo") else "")
    if k == "split":
        return "Quantity split by " + (d.get("by") or "choice") + (
            f" · at least {g(d.get('min_total'))} in all" if d.get("min_total") else "")
    if k == "text":
        return "Text" + (f" · up to {d['max_len']} characters" if d.get("max_len") else "")
    if k == "file":
        return "Photo or file" + (": " + d["what"] if d.get("what") else "")
    if k == "date":
        return "Date · checked against your lead time"
    if k == "place":
        return "Delivery place · " + PLACE_WORDS.get(d.get("ask"), "Full address").lower()
    return ""


def get(tenant_id: int, product_id: str):
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM product_mto WHERE tenant_id=%s AND product_id=%s", (tenant_id, str(product_id)))
        r = cur.fetchone()
        return dict(r) if r else None
    finally:
        cur.close(); conn.close()


def all_for(tenant_id: int, ids=None) -> dict:
    """{product_id: mto row} for this business (only active products)."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT m.*, p.name FROM product_mto m JOIN products p ON p.id::text = m.product_id
                                                              AND p.tenant_id = m.tenant_id
                        WHERE m.tenant_id=%s AND COALESCE(p.is_active, TRUE)
                          AND (%s::text[] IS NULL OR m.product_id = ANY(%s::text[]))""",
                    (tenant_id, [str(i) for i in ids] if ids is not None else None,
                     [str(i) for i in ids] if ids is not None else None))
        return {r["product_id"]: dict(r) for r in cur.fetchall()}
    except Exception as e:
        conn.rollback()
        print("⚠️ rfq_agent.all_for:", e)
        return {}
    finally:
        cur.close(); conn.close()


def save_from_form(tenant_id: int, product_id: str, form, by_label: str) -> None:
    """Product form (add / edit): the "This is made to order" box and its
    section. Ticked → saved; unticked → removed. Never raises."""
    try:
        if not allowed(tenant_id):
            return
        ensure_tables()
        # 21 Dec 2026: the product form's "What is it?" choice (kind=mto) or the box on a connected-app product.
        on = form.get("made_to_order") == "1" or form.get("kind") == "mto"
        conn, cur = _db()
        try:
            if not on:
                cur.execute("DELETE FROM product_mto WHERE tenant_id=%s AND product_id=%s", (tenant_id, str(product_id)))
                conn.commit()
                return
            try:
                raw = json.loads(form.get("mto_details") or "[]")
            except (TypeError, ValueError):
                raw = []
            details = [x for x in (clean_detail(d) for d in (raw if isinstance(raw, list) else [])) if x][:MAX_DETAILS]
            min_qty = _num(form.get("mto_min_qty"), 0, 1e9)
            lead = _num(form.get("mto_lead_days"), 0, 365)
            import rfq_price as RP
            method = "rules" if form.get("mto_price_method") == "rules" and RP.instant_allowed(tenant_id) else "team"
            cur.execute("""INSERT INTO product_mto (tenant_id, product_id, details, min_qty, lead_days, price_method,
                                                    updated_by, updated_at)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,NOW())
                           ON CONFLICT (tenant_id, product_id) DO UPDATE SET details=EXCLUDED.details,
                                  min_qty=EXCLUDED.min_qty, lead_days=EXCLUDED.lead_days,
                                  price_method=EXCLUDED.price_method,
                                  updated_by=EXCLUDED.updated_by, updated_at=NOW()""",
                        (tenant_id, str(product_id), psycopg2.extras.Json(details), min_qty,
                         int(lead) if lead is not None else None, method, by_label[:200]))
            # a rule whose detail was removed, or no longer "Changes the price", goes
            cur.execute("SELECT rules FROM product_mto WHERE tenant_id=%s AND product_id=%s", (tenant_id, str(product_id)))
            old = (cur.fetchone() or {}).get("rules") or {}
            if old:
                cur.execute("UPDATE product_mto SET rules=%s WHERE tenant_id=%s AND product_id=%s",
                            (psycopg2.extras.Json(RP.clean_rules(old, details)), tenant_id, str(product_id)))
            conn.commit()
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print("⚠️ rfq_agent.save_from_form:", e)


def set_switch(tenant_id: int, product_id: str, on: bool, by_label: str) -> bool:
    """The Made to order switch on My Products & Services (board 1a). Switching
    off keeps nothing; switching on starts with no details (Set up opens the form)."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT 1 FROM products WHERE tenant_id=%s AND id::text=%s", (tenant_id, str(product_id)))
        if not cur.fetchone():
            return False
        if on:
            cur.execute("""INSERT INTO product_mto (tenant_id, product_id, updated_by) VALUES (%s,%s,%s)
                           ON CONFLICT (tenant_id, product_id) DO NOTHING""", (tenant_id, str(product_id), by_label[:200]))
        else:
            cur.execute("DELETE FROM product_mto WHERE tenant_id=%s AND product_id=%s", (tenant_id, str(product_id)))
        conn.commit()
        return True
    finally:
        cur.close(); conn.close()


def save_rules(tenant_id: int, product_id: str, raw: dict, by_label: str) -> dict:
    """RFQ Agent › Price rules: Save. → the stored rules."""
    import rfq_price as RP
    ensure_tables()
    m = get(tenant_id, product_id)
    if not m:
        raise ValueError("This product is not made to order.")
    rules = RP.clean_rules(raw, m.get("details") or [])
    conn, cur = _db()
    try:
        cur.execute("""UPDATE product_mto SET rules=%s, updated_by=%s, updated_at=NOW()
                        WHERE tenant_id=%s AND product_id=%s""",
                    (psycopg2.extras.Json(rules), by_label[:200], tenant_id, str(product_id)))
        conn.commit()
    finally:
        cur.close(); conn.close()
    return rules


def rules_price(tenant_id: int, m: dict, ln: dict) -> dict:
    """The price rules' figures for one request line, or {} when the product's
    price is typed by the team (or the plan has no price rules)."""
    import rfq_price as RP
    if not RP.uses_rules(m) or not RP.instant_allowed(tenant_id):
        return {}
    det = m.get("details") or []
    ans = ln.get("details") or {}
    return RP.work_out(m.get("name") or ln.get("name") or "", det, m.get("rules") or {}, ln.get("qty"), ans,
                       RP.place_answer(det, ans))


# ── what the AI reading a conversation is told (lead_qualify.read) ──────────

def read_brief(tenant_id: int) -> str:
    """Extra lines for the prompt that reads a conversation: which products are
    made to order and the details to fill in for each. '' when none."""
    try:
        if not allowed(tenant_id):
            return ""
        mto = all_for(tenant_id)
    except Exception:
        return ""
    if not mto:
        return ""
    rows = []
    for m in list(mto.values())[:40]:
        names = [d["name"] + (f" (a size in {d.get('unit') or 'cm'}: record the measurement, e.g. \"14 {d.get('unit') or 'cm'}\", "
                              "worked out from a model or item they name, with that name in brackets)" if d.get("type") == "size"
                              else f" (a number in {d['unit']})" if d.get("type") == "number" and d.get("unit") else "")
                 for d in (m.get("details") or [])]
        rows.append(f'- "{m["name"]}": details {json.dumps(names)}')
    return ("\nMADE-TO-ORDER PRODUCTS (made to the customer's own size or design; there is no fixed price):\n"
            + "\n".join(rows) +
            "\nFor these, add an item when the buyer wants one made or quoted, even without asking for a price, "
            "and give \"details\": {detail name (without the words in brackets): the buyer's answer in English, short} for each listed detail they "
            "gave in the WHOLE conversation (a size the AI Agent worked out from a model they named, or read from "
            "their photo and told them, counts unless they corrected it). Leave a detail out when it is not known. Also give \"rfq_summary\": what the whole "
            "request is about in 2 to 6 words (e.g. \"Leather laptop bags\"), or null. A buyer who wants a "
            "made-to-order product made has intent \"price_request\" (or \"full_rfq\" when they give everything).\n")


# ── request lines (quote_requests.from_ai) ──────────────────────────────────

def details_text(ln: dict) -> str:
    """The details on one line, for the quotation and the team: "Leather: Full-grain · …"."""
    det = ln.get("details") or {}
    order = [k for k in (ln.get("detail_order") or []) if k in det] + \
            [k for k in det if k not in (ln.get("detail_order") or [])]
    return " · ".join(f"{k}: {det[k]}" for k in order if det.get(k))[:600]


def apply_to_lines(tenant_id: int, lines: list, items: list) -> bool:
    """Made-to-order lines: the details the customer gave, the must-haves
    still missing on each line (ln["mto_missing"]) and the price: from the
    product's price rules once nothing is missing (Part 2), else none (the team
    types it). Changes lines in place; True when any line is made to order."""
    pids = [ln.get("product_id") for ln in lines if ln.get("product_id")]
    mto = all_for(tenant_id, pids) if pids else {}
    any_mto = False
    for ln, it in zip(lines, items):
        m = mto.get(str(ln.get("product_id") or ""))
        if not m:
            continue
        any_mto = True
        given = {str(k).lower(): v for k, v in ((it or {}).get("details") or {}).items()}
        det, miss = {}, []
        for d in m.get("details") or []:
            v = given.get(d["name"].lower())
            if v:
                det[d["name"]] = v
            elif d.get("must"):
                miss.append(d["name"])
        if not ln.get("qty"):
            miss.append("Quantity")
        elif m.get("min_qty") and float(ln["qty"]) < float(m["min_qty"]):
            ln["note"] = (f"Below your minimum quantity of {'%g' % float(m['min_qty'])}. " + (ln.get("note") or ""))[:300]
        ln.update({"mto": True, "details": det, "detail_order": [d["name"] for d in m.get("details") or []],
                   "mto_missing": miss, "price": None})
        for k in ("price_by", "rules_charges", "rules_total", "rules_why", "rules_delivery_team"):
            ln.pop(k, None)
        if not miss:
            res = rules_price(tenant_id, m, ln)
            if res.get("ok"):
                ln.update({"price": res["each"], "price_by": "rules", "rules_charges": res["charges"],
                           "rules_total": res["total"], "rules_delivery_team": res["delivery_team"]})
            elif res:
                ln["rules_why"] = res.get("why")
    return any_mto


def rules_charges(lines: list) -> list:
    """The quotation charges (one-offs, delivery) the price rules give, over all lines."""
    out = []
    for ln in lines or []:
        for c in ln.get("rules_charges") or []:
            out.append({"name": c["name"], "qty": 1, "price": c["price"], "rules": True})
    return out


def rules_told(lines: list):
    """The total PhiXtra worked out from the price rules for these lines (what
    the customer was told in the chat), or None when any line is not from the rules."""
    mto = [ln for ln in lines or [] if ln.get("mto")]
    if not mto or any(ln.get("price_by") != "rules" for ln in mto) or len(mto) != len(lines or []):
        return None
    return round(sum(float(ln.get("rules_total") or 0) for ln in mto), 2)


def rfq_missing(lines: list) -> list:
    """[{"product", "name"}] must-have details still missing, over all lines."""
    return [{"product": ln.get("name"), "name": n} for ln in lines or [] if ln.get("mto")
            for n in ln.get("mto_missing") or []]


def missing_text(missing) -> str:
    return ", ".join(sorted({m["name"].lower() for m in (missing or [])}))


def after_change(tenant_id: int, request_id: int, was_collecting: bool) -> None:
    """After the AI Agent changed an RFQ request from the conversation.
    Just complete → the clock starts, the salesperson is told, the AI Agent
    drafts the quotation. Already drafted → the draft follows the customer's
    new details (decided 17 Dec 2026: customer change → redo draft, the
    earlier approval is removed). Never raises."""
    try:
        import quote_requests as qr
        import quote_quotes as qq
        from team_performance import tz_for
        req = qr.get(tenant_id, request_id)
        if not req or req["status"] != "to_quote" or not req.get("rfq"):
            return
        if req.get("rfq_missing"):
            return
        if was_collecting:
            tz = tz_for(tenant_id)
            s = qr.settings(tenant_id)
            conn, cur = _db()
            try:
                cur.execute("UPDATE quote_requests SET due_at=%s WHERE id=%s",
                            (qr.due_at(datetime.now(tz), s, tz), request_id))
                _priced = all(ln.get("price_by") == "rules" for ln in req.get("lines") or [] if ln.get("mto"))
                qr._event(cur, request_id, "Your AI Agent has every detail it must ask: "
                          + ("priced from your price rules" if _priced else "ready for the price"),
                          qr.AUTO_ACTOR["label"])
                conn.commit()
            finally:
                cur.close(); conn.close()
            req = qr.get(tenant_id, request_id)
            if s.get("alert_new"):
                qr._alert(tenant_id, req, "rfq_ready")
            qr.auto_draft(tenant_id, request_id)
            return
        drafts = [q for q in qq.for_request(tenant_id, request_id) if q.get("status") == "draft"]
        if drafts:
            refresh_draft(tenant_id, drafts[0]["id"], req)
    except Exception as e:
        print(f"⚠️ rfq_agent.after_change request={request_id}:", e)


def refresh_draft(tenant_id: int, qid: int, req: dict) -> None:
    """The draft's lines follow the request: a line for the same product with
    the same details and quantity keeps the price the team typed; any other
    line starts with no price. The approval is removed."""
    conn, cur = _db()
    try:
        cur.execute("SELECT data FROM quotations WHERE id=%s AND tenant_id=%s AND status='draft' FOR UPDATE",
                    (qid, tenant_id))
        row = cur.fetchone()
        if not row:
            conn.rollback()
            return
        d = dict(row["data"] or {})
        old = d.get("lines") or []
        key = lambda ln: (ln.get("product_id") or (ln.get("name") or "").lower(),
                          json.dumps(ln.get("details") or {}, sort_keys=True), float(ln.get("qty") or 0))
        kept = {key(ln): ln for ln in old}
        new_lines = []
        import quote_quotes as _qq
        import quote_requests as _qr
        listed = _qr.products_for(tenant_id, [ln.get("product_id") for ln in req.get("lines") or [] if ln.get("product_id")])
        for ln in req.get("lines") or []:
            k = key(ln)
            if (listed.get(ln.get("product_id")) or {}).get("tiers") and not ln.get("mto"):
                # HubSpot price tiers (25 Dec 2026): one product can be on several lines, or on one fixed price
                mine = [x for x in old if x.get("product_id") == ln["product_id"]]
                have = sum(float((x.get("fixed") or x).get("qty") or 0) for x in mine)
                new_lines += mine if mine and have == float(ln.get("qty") or 0) else (
                    _qq._new_quantity({"lines": mine}, [ln], listed)[0]["lines"] if mine and ln.get("qty") else
                    _qq._photo_quote_line(ln, listed))
                continue
            if k in kept:
                new_lines.append(kept[k])
                continue
            base = next((x for x in old if (x.get("product_id") or "") == (ln.get("product_id") or "")
                         and x.get("name") == ln.get("name")), {})
            rp = ln.get("price") if ln.get("price_by") == "rules" else None
            new_lines.append({"product_id": ln.get("product_id"), "name": ln["name"], "code": base.get("code") or "",
                              "qty": ln.get("qty") or 0, "unit": ln.get("unit") or "", "list_price": rp,
                              "price": rp, "disc": 0, "note": details_text(ln) or (ln.get("note") or ""),
                              "mto": bool(ln.get("mto")), "details": ln.get("details") or {},
                              **({"price_by": "rules"} if rp is not None else {})})
        # the price rules' charges follow too; charges the team added stay
        new_charges = [c for c in d.get("charges") or [] if not c.get("rules")] + rules_charges(req.get("lines"))
        changed = [json.dumps(x, sort_keys=True, default=str) for x in new_lines + new_charges] != \
                  [json.dumps(x, sort_keys=True, default=str) for x in old + (d.get("charges") or [])]
        if not changed:
            conn.rollback()
            return
        d["lines"] = new_lines
        d["charges"] = new_charges
        told = rules_told(req.get("lines"))
        if told is not None:
            d["rules_total"] = told
        else:
            d.pop("rules_total", None)
        had_approval = bool(d.pop("approval", None))
        cur.execute("UPDATE quotations SET data=%s, updated_at=NOW() WHERE id=%s",
                    (psycopg2.extras.Json(d), qid))
        import quote_requests as qr
        qr._event(cur, req["id"], "The customer changed the details in the conversation: your AI Agent updated the "
                                  "draft quotation" + (" and the approval was removed" if had_approval else ""),
                  qr.AUTO_ACTOR["label"])
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"⚠️ rfq_agent.refresh_draft {qid}:", e)
    finally:
        cur.close(); conn.close()


# ── what the chat reply is told (ai-backend reads the same tables) ──────────
# The AI service has its own copy of the instruction text: ai-backend/rfq_note.py.


# ── Requests page (board 1) ─────────────────────────────────────────────────

GROUPS = [("all", "All"), ("team", "Needs your team"), ("ai", "AI Agent working"),
          ("sent", "Quotation sent"), ("won", "Won")]
GROUP_WORDS = dict(GROUPS)


def _group_sql(g: str) -> str:
    return {
        "team": "r.status='to_quote' AND COALESCE(jsonb_array_length(r.rfq_missing), 0) = 0",
        "ai": "r.status='to_quote' AND COALESCE(jsonb_array_length(r.rfq_missing), 0) > 0",
        "sent": "r.status='quote_sent'",
        "won": "r.status='won'",
    }.get(g, "r.status <> 'lost'")


def requests(tenant_id: int, group: str = "all", q: str = "", scope_key: str = None, limit: int = 300) -> list:
    """RFQ requests for the Requests page, newest first, with their draft quotation."""
    import quote_requests as qr
    qr.ensure_tables(); ensure_tables()
    conn, cur = _db()
    try:
        args = [tenant_id]
        where = ["r.tenant_id=%s", "r.rfq", _group_sql(group)]
        if scope_key:
            where.append("r.assigned_key=%s"); args.append(scope_key)
        if q:
            # A number matches the START of the request or quotation number:
            # "103" finds R-1030 … R-1035 and Q-103x (user 22 Dec 2026).
            m = re.fullmatch(r"(?i)\s*[qr]?\s*-?\s*(\d{1,9})\s*", q)
            num = (m.group(1) + "%") if m else "-"
            where.append("""(r.rfq_summary ILIKE %s OR r.buyer_company ILIKE %s OR r.buyer_name ILIKE %s
                             OR r.ref_no::text LIKE %s OR r.lines::text ILIKE %s
                             OR EXISTS (SELECT 1 FROM quotations qn WHERE qn.request_id = r.id
                                        AND regexp_replace(qn.number, '\\D', '', 'g') LIKE %s))""")
            like = f"%{q}%"
            args += [like, like, like, num, like, num]
        args.append(limit)
        cur.execute(f"""SELECT r.id, r.ref_no, r.status, r.channel, r.buyer_company, r.buyer_name, r.lines, r.currency,
                               r.rfq_summary, r.rfq_missing, r.assigned_to, r.assigned_key, r.created_at, r.updated_at,
                               r.quote_sent_at, r.quote_value, r.quote_currency, r.quote_valid_until, r.closed_at,
                               q.id AS qid, q.data AS qdata, q.currency AS qcurrency, q.number AS qnumber,
                               q.status AS qstatus,
                               (SELECT max(created_at) FROM quote_request_events e WHERE e.request_id = r.id) AS last_event
                          FROM quote_requests r
                          LEFT JOIN LATERAL (SELECT id, data, currency, number, status FROM quotations
                                              WHERE tenant_id = r.tenant_id AND request_id = r.id
                                              ORDER BY version DESC, id DESC LIMIT 1) q ON TRUE
                         WHERE {' AND '.join(where)}
                         ORDER BY r.created_at DESC LIMIT %s""", args)
        rows = [dict(x) for x in cur.fetchall()]
    finally:
        cur.close(); conn.close()
    for r in rows:
        r["group"] = row_group(r)
        r["draft"] = popup(r)
    return rows


def row_group(r: dict) -> str:
    if r["status"] == "won":
        return "won"
    if r["status"] == "quote_sent":
        return "sent"
    if r["status"] == "to_quote" and r.get("rfq_missing"):
        return "ai"
    return "team"


def popup(r: dict) -> dict:
    """The draft quotation shown on hover over the RFQ number: its lines and
    charges (the draft's when there is one, else the request's)."""
    d = r.get("qdata") or {}
    lines = d.get("lines") if d.get("lines") is not None else (r.get("lines") or [])
    out, total, priced_all = [], 0.0, True
    for ln in lines:
        qty, price = ln.get("qty"), ln.get("price")
        net = None
        if qty is not None and price is not None:
            net = float(price) * float(qty) * (1 - float(ln.get("disc") or 0) / 100)
            total += net
        else:
            priced_all = False
        out.append({"name": ln.get("name"), "qty": qty, "price": price, "net": net,
                    "details": (ln.get("note") or details_text(ln)) if r.get("qdata") else (details_text(ln) or ln.get("note") or "")})
    charges = []
    for c in d.get("charges") or []:
        try:
            net = float(c.get("price") or 0) * float(c.get("qty") or 1)
        except (TypeError, ValueError):
            net = 0.0
        total += net
        charges.append({"name": c.get("name"), "qty": c.get("qty") or 1, "price": c.get("price"), "net": net})
    tot = round(total, 2) if (priced_all and out) else None
    # Who priced it (board 1): "rules" = worked out by PhiXtra from the price rules and
    # not changed since; "team" = typed or changed by a team member.
    by = None
    if tot is not None:
        mto = [ln for ln in lines if ln.get("mto")]
        told = d.get("rules_total")
        by = "rules" if (mto and all(ln.get("price_by") == "rules" for ln in mto)
                         and (told is None or abs(float(told) - tot) < 0.005)) else "team"
    return {"lines": out, "charges": charges, "total": tot, "by": by,
            "currency": r.get("qcurrency") or r.get("currency"), "number": r.get("qnumber")}


def counts(tenant_id: int, scope_key: str = None) -> dict:
    ensure_tables()
    conn, cur = _db()
    try:
        args = [tenant_id] + ([scope_key] if scope_key else [])
        cur.execute(f"""SELECT
                COUNT(*) FILTER (WHERE status <> 'lost') AS all,
                COUNT(*) FILTER (WHERE {_group_sql('team').replace('r.', '')}) AS team,
                COUNT(*) FILTER (WHERE {_group_sql('ai').replace('r.', '')}) AS ai,
                COUNT(*) FILTER (WHERE status='quote_sent') AS sent,
                COUNT(*) FILTER (WHERE status='won') AS won
              FROM quote_requests WHERE tenant_id=%s AND rfq {'AND assigned_key=%s' if scope_key else ''}""", args)
        return dict(cur.fetchone())
    finally:
        cur.close(); conn.close()


def kpis(tenant_id: int, since, scope_key: str = None) -> dict:
    """The 4 tiles: requests this month, needs your team, quotations sent this
    month, won this month (value)."""
    ensure_tables()
    conn, cur = _db()
    try:
        sc = "AND assigned_key=%s" if scope_key else ""
        a = [scope_key] if scope_key else []
        cur.execute(f"""SELECT
                COUNT(*) FILTER (WHERE created_at >= %s) AS new,
                COUNT(*) FILTER (WHERE status='to_quote' AND COALESCE(jsonb_array_length(rfq_missing),0)=0) AS team,
                COUNT(*) FILTER (WHERE first_quote_at >= %s) AS sent,
                COUNT(*) FILTER (WHERE status='won' AND closed_at >= %s) AS won,
                -- Part 2: priced in the chat from the price rules / priced by the team (this month)
                COUNT(*) FILTER (WHERE created_at >= %s AND lines @> '[{{"price_by": "rules"}}]'::jsonb) AS by_rules,
                COUNT(*) FILTER (WHERE created_at >= %s AND COALESCE(jsonb_array_length(rfq_missing),0)=0
                                   AND NOT lines @> '[{{"price_by": "rules"}}]'::jsonb) AS by_team,
                COALESCE(SUM(quote_value) FILTER (WHERE status='won' AND closed_at >= %s), 0) AS won_value
              FROM quote_requests WHERE tenant_id=%s AND rfq {sc}""", [since, since, since, since, since, since, tenant_id] + a)
        return dict(cur.fetchone())
    finally:
        cur.close(); conn.close()


def has_products(tenant_id: int) -> bool:
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT 1 FROM product_mto WHERE tenant_id=%s LIMIT 1", (tenant_id,))
        return cur.fetchone() is not None
    finally:
        cur.close(); conn.close()


def now():
    return datetime.now(timezone.utc)


def median_quote_secs(tenant_id: int, since, scope_key: str = None):
    """Median time from the request to the quotation reaching the customer, this month."""
    conn, cur = _db()
    try:
        cur.execute(f"""SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM first_quote_at - created_at)) AS s
                          FROM quote_requests WHERE tenant_id=%s AND rfq AND first_quote_at >= %s
                          {'AND assigned_key=%s' if scope_key else ''}""",
                    [tenant_id, since] + ([scope_key] if scope_key else []))
        v = cur.fetchone()["s"]
        return float(v) if v is not None else None
    finally:
        cur.close(); conn.close()
