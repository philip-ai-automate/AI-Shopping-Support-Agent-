"""
quote_requests.py — Quotations › Requests (Intelligent RFQ, Step 1 Phase 1,
30 Oct 2026). Approved design v5 https://claude.ai/artifact/1cF1TzQiVMfM3wNCv43mZJ
(user: "group in phases to start building").

PhiXtra never makes the quotation. A request is what the buyer asked for;
the salesperson makes the quotation in the business's own software (Xero,
QuickBooks, Sage, Excel …), sends it, and clicks "Quote sent" here so
PhiXtra can follow up and record Won or Lost.

  to_quote   → waiting for the salesperson (clock running)
  quote_sent → with the buyer (deal on the Sales Pipeline at Proposal sent)
  won        → buyer said yes (deal Won)
  lost       → buyer said no (deal Lost) or not quoted (reason kept)

Phase 1: requests typed in by the team, the handover page, Copy lines /
Download Excel, Quote sent, Won / Lost, alerts when a request is close to or
past its time. Phase 2 adds requests the AI makes from email / WhatsApp /
chat; Phase 3 the AI reading the buyer's answer; Phase 4 the website list.

Same plan rule as AI Lead Qualification (B2B plan + PhiXtra's own account).
"""
import io

import json
import re
import threading
import time
from datetime import date, datetime, timedelta, time as dtime

import psycopg2.extras

from db import get_db_connection
import quote_time

STATUSES = [("to_quote", "To quote"), ("quote_sent", "Quote sent"), ("won", "Won"), ("lost", "Lost")]
STATUS_WORDS = dict(STATUSES)
CHANNELS = [("manual", "Typed in"), ("email", "Email"), ("whatsapp", "WhatsApp"), ("chat", "Website chat"),
            ("messenger", "Messenger"),
            ("website", "Website quote list"), ("phone", "Phone call")]
CHANNEL_WORDS = dict(CHANNELS)
SENT_BY = [("email", "Email"), ("whatsapp", "WhatsApp"), ("software", "From our quoting software"),
           ("post", "Post or by hand"), ("other", "Other"), ("chat", "Website chat")]
SENT_BY_WORDS = dict(SENT_BY)
SOFTWARE = [("xero", "Xero"), ("quickbooks", "QuickBooks"), ("sage", "Sage"), ("zoho", "Zoho Books"),
            ("hubspot", "HubSpot"), ("businesscentral", "Business Central"),
            ("excel", "Excel or Word"), ("other", "Other")]
TARGETS = [("30m", "30 minutes"), ("1h", "1 hour"), ("2h", "2 hours"), ("4h", "4 hours"),
           ("same_day", "The same working day"), ("next_day", "By the end of the next working day")]
TARGET_HOURS = {"30m": 0.5, "1h": 1, "2h": 2, "4h": 4}
# Not quoting a request (it never reached the buyer as a quotation).
NOT_QUOTED_REASONS = [("Out of stock", "You can\u2019t get it in time."), ("We don\u2019t offer it", "It isn\u2019t one of your products or services."),
                      ("Order too small", "Below what you quote for."), ("Can\u2019t deliver there", "Outside where you deliver."),
                      ("Buyer stopped answering", "They didn\u2019t give the details."), ("Duplicate request", "You already have it."),
                      ("Something else", "Write it below.")]
# After a quotation (26 Dec 2026, mock-up VZKJdNtoNSPKM3gGzSdVKB, screen request-close).
LOST_REASONS = [("Price too high", "The buyer found it too expensive."), ("Bought elsewhere", "They chose another supplier."),
                ("No longer needed", "The job changed or stopped."), ("We can\u2019t supply it", "You don\u2019t offer it or can\u2019t deliver in time."),
                ("Something else", "Write it below.")]
MAX_LINES = 1000
STAGE_AFTER_PROPOSAL = ("proposal_sent", "negotiating")
ACTIVE = ("to_quote", "quote_sent")
MAX_PDF = 10 * 1024 * 1024

DEFAULTS = {
    "target": "1h",             # saved before 26 Dec 2026; used until an approval time is saved
    # RFQ Agent merge (26 Dec 2026): how long the team needs to approve, in minutes of working
    # time (None = not set yet), and who is asked first and second (person keys).
    "approve_mins": None, "approve_first": "", "approve_backup": "",
    "setup_done": False, "setup_step": 1,      # Set up quotations (quote_setup.py)
    # The buyer can't say which one they need (one choice for every product, 26 Dec 2026):
    # "wait" | "both"; "" = not chosen here yet, the choice saved per category still counts.
    "if_unknown": "",
    "work_start": "08:00", "work_end": "18:00",
    "software": "",
    "alert_new": True,          # tell the salesperson when a request is handed to them
    # How the business makes quotations (Part A, 31 Oct 2026): "own" software
    # (Copy lines / Download Excel + Quote sent) or "phixtra" (PhiXtra quotations).
    # Core flow (user design 22 Dec 2026, mock-up H14dz3wnaAN2PN7JL73Qc9): your AI Agent
    # drafts every quotation, staff approve, your AI Agent sends. No manual "own
    # software" path any more, so this is always "phixtra".
    "maker": "phixtra",
    # Where your AI Agent prepares the draft: "phixtra" or "hubspot" (HubSpot connected).
    "draft_in": "phixtra",
    "draft_in_chosen": False,    # the business picked it itself; until then PhiXtra is used (29 Dec 2026)
    # Phase 4: "Add to quote" + quote list on the business's website.
    "website_on": False,
    "website_prices": "list_estimate",   # list_estimate | estimate | none
    # Online quotations (Step 5, 2026-11-10): starting values only, each
    # business switches them in Quotation settings › Online quotations.
    "online_link": True,         # send a private link to view the quotation online
    "online_accept": True,       # the buyer can accept or decline on that page
    "online_open_alert": True,   # email the salesperson the first time the buyer opens it
    # AI Agent quotation draft (2026-11-10): starting value only, each business
    # switches it in Quotation settings › General.
    "ai_draft": True,
}
WEBSITE_PRICES = [("list_estimate", "List prices and an estimate"), ("estimate", "An estimate only"),
                  ("none", "No prices (\"Price on your quotation\")")]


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
        # Everything already there (the usual case): no DDL at all, so a page
        # never waits for a table lock behind someone else's open transaction.
        cur.execute("""SELECT to_regclass('quote_request_events') IS NOT NULL AND to_regclass('quote_settings') IS NOT NULL
                              AND to_regclass('idx_quote_requests_source') IS NOT NULL
                              AND (SELECT count(*) FROM information_schema.columns WHERE table_schema='public'
                                    AND table_name='quote_requests'
                                    AND column_name IN ('first_quote_at','source_key','edited','ai_answer',
                                                        'rfq','rfq_summary','rfq_missing','extras')) = 8 AS ok""")
        if cur.fetchone()["ok"]:
            _tables_ok = True
            return
        cur.execute("SET lock_timeout = '5s'")
        cur.execute("""CREATE TABLE IF NOT EXISTS quote_requests (
                           id             BIGSERIAL PRIMARY KEY,
                           tenant_id      INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                           ref_no         INTEGER NOT NULL,
                           lead_id        INTEGER,
                           status         VARCHAR(12) NOT NULL DEFAULT 'to_quote',
                           channel        VARCHAR(12) NOT NULL DEFAULT 'manual',
                           buyer_company  VARCHAR(300),
                           buyer_name     VARCHAR(200),
                           buyer_email    VARCHAR(255),
                           buyer_phone    VARCHAR(40),
                           buyer_country  VARCHAR(2),
                           deliver_to     VARCHAR(300),
                           needed_by      DATE,
                           notes          TEXT,
                           buyer_words    TEXT,
                           lines          JSONB NOT NULL DEFAULT '[]'::jsonb,
                           estimate       NUMERIC(14,2),
                           currency       VARCHAR(3),
                           assigned_key   VARCHAR(64),
                           assigned_to    VARCHAR(200),
                           due_at         TIMESTAMPTZ,
                           quote_value    NUMERIC(14,2),
                           quote_currency VARCHAR(3),
                           quote_valid_until DATE,
                           quote_number   VARCHAR(60),
                           quote_sent_via VARCHAR(12),
                           quote_sent_at  TIMESTAMPTZ,
                           first_quote_at TIMESTAMPTZ,
                           quote_sent_by  VARCHAR(200),
                           quote_pdf      BYTEA,
                           quote_pdf_name VARCHAR(200),
                           close_reason   VARCHAR(300),
                           closed_at      TIMESTAMPTZ,
                           closed_by      VARCHAR(200),
                           created_by     VARCHAR(200),
                           created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           UNIQUE (tenant_id, ref_no))""")
        cur.execute("ALTER TABLE quote_requests ADD COLUMN IF NOT EXISTS first_quote_at TIMESTAMPTZ")
        # Phase 2: what the AI read it from (one request per email / chat) and
        # whether a person has changed it since (then the AI never overwrites it).
        cur.execute("ALTER TABLE quote_requests ADD COLUMN IF NOT EXISTS source_key VARCHAR(200)")
        cur.execute("ALTER TABLE quote_requests ADD COLUMN IF NOT EXISTS edited BOOLEAN NOT NULL DEFAULT FALSE")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_quote_requests_source ON quote_requests (tenant_id, source_key)")
        # Phase 3: the AI's last decision on the buyer's answer (for Undo).
        cur.execute("ALTER TABLE quote_requests ADD COLUMN IF NOT EXISTS ai_answer JSONB")
        # Autonomous RFQ Agent (17 Dec 2026, rfq_agent.py): made-to-order requests.
        cur.execute("ALTER TABLE quote_requests ADD COLUMN IF NOT EXISTS rfq BOOLEAN NOT NULL DEFAULT FALSE")
        cur.execute("ALTER TABLE quote_requests ADD COLUMN IF NOT EXISTS rfq_summary VARCHAR(300)")
        cur.execute("ALTER TABLE quote_requests ADD COLUMN IF NOT EXISTS rfq_missing JSONB")
        # Delivery term, currency, documents, certificates, sample, payment terms, earlier price (31 Dec 2026, quote_extras.py)
        cur.execute("ALTER TABLE quote_requests ADD COLUMN IF NOT EXISTS extras JSONB")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_quote_requests_tenant ON quote_requests (tenant_id, status, created_at DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_quote_requests_lead ON quote_requests (lead_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_quote_requests_due ON quote_requests (due_at) WHERE status='to_quote'")
        cur.execute("""CREATE TABLE IF NOT EXISTS quote_request_events (
                           id          BIGSERIAL PRIMARY KEY,
                           request_id  BIGINT NOT NULL REFERENCES quote_requests(id) ON DELETE CASCADE,
                           what        TEXT NOT NULL,
                           by_label    VARCHAR(200),
                           created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_quote_request_events ON quote_request_events (request_id, created_at)")
        cur.execute("""CREATE TABLE IF NOT EXISTS quote_settings (
                           tenant_id  INTEGER PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
                           settings   JSONB NOT NULL DEFAULT '{}'::jsonb,
                           updated_by VARCHAR(200),
                           updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        conn.commit()
        _tables_ok = True
    except Exception as e:
        conn.rollback()
        print("⚠️ quote_requests tables:", e)
    finally:
        cur.close(); conn.close()


def allowed(tenant_id) -> bool:
    """Quotations is its own plan tick, "quotes.page" (25 Nov 2026,
    plan_catalog.py). It used to borrow AI Lead Qualification; on the switch-over
    every plan that had that tick was given this one, so nobody lost access.
    The platform business (PhiXtra) always has it."""
    if not tenant_id:
        return False
    try:
        import accounts_core
        if accounts_core.is_platform_tenant(tenant_id):
            return True
    except Exception:
        pass
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("""SELECT 1 FROM tenants t JOIN plan_feature_grants g ON g.plan_id = t.plan_id
                        WHERE t.id = %s AND g.feature_key = 'quotes.page' LIMIT 1""", (int(tenant_id),))
        if cur.fetchone() is not None:
            return True
    finally:
        cur.close(); conn.close()
    # The Quotes & RFQ add-on (6 Dec 2026) grants it on any paid plan.
    import plan_set
    return "quotes.page" in plan_set.addon_feature_keys(tenant_id)


# ── settings ────────────────────────────────────────────────────────────────

_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _clean_settings(raw: dict) -> dict:
    s = dict(DEFAULTS)
    raw = raw or {}
    if raw.get("target") in dict(TARGETS):
        s["target"] = raw["target"]
    try:
        m = int(float(raw.get("approve_mins") or 0))
    except (TypeError, ValueError):
        m = 0
    s["approve_mins"] = m if quote_time.MIN_MINS <= m <= quote_time.MAX_MINS else None
    s["setup_step"] = raw["setup_step"] if raw.get("setup_step") in (1, 2, 3, 4) else 1
    for k in ("approve_first", "approve_backup"):
        s[k] = str(raw.get(k) or "") if re.match(r"^(team|owner):\d+$", str(raw.get(k) or "")) else ""
    for k in ("work_start", "work_end"):
        if isinstance(raw.get(k), str) and _HHMM.match(raw[k].strip()):
            s[k] = raw[k].strip()
    if s["work_end"] <= s["work_start"]:
        s["work_start"], s["work_end"] = DEFAULTS["work_start"], DEFAULTS["work_end"]
    if raw.get("software") in dict(SOFTWARE) or raw.get("software") == "":
        s["software"] = raw["software"]
    # maker stays "phixtra" whatever was saved before 22 Dec 2026 (see DEFAULTS).
    if raw.get("draft_in") in ("phixtra", "hubspot", "xero"):
        s["draft_in"] = raw["draft_in"]
        # Saved before 29 Dec 2026 has no mark, so it counts as chosen.
        s["draft_in_chosen"] = raw["draft_in"] != "phixtra" or raw.get("draft_in_chosen", True) is True
    if raw.get("if_unknown") in ("wait", "both"):
        s["if_unknown"] = raw["if_unknown"]
    if raw.get("website_prices") in dict(WEBSITE_PRICES):
        s["website_prices"] = raw["website_prices"]
    for k in ("alert_new", "website_on", "online_link", "online_accept", "online_open_alert",
              "ai_draft", "setup_done"):
        if k in raw:
            v = raw[k]
            s[k] = v is True or v in ("1", "true", "on")
    s["ai_draft"] = True        # core flow 22 Dec 2026: your AI Agent always prepares the draft
    return s


def settings(tenant_id) -> dict:
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT settings FROM quote_settings WHERE tenant_id=%s", (int(tenant_id),))
        r = cur.fetchone()
    finally:
        cur.close(); conn.close()
    s = _clean_settings((r or {}).get("settings") or {})
    s["_tenant"] = int(tenant_id)          # for due_at (the working hours come from Set up your AI Agent)
    return s


def save_settings(tenant_id, raw: dict, by_label: str = "") -> dict:
    s = _clean_settings(raw)
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO quote_settings (tenant_id, settings, updated_by, updated_at)
                       VALUES (%s,%s,%s,NOW())
                       ON CONFLICT (tenant_id) DO UPDATE SET settings=EXCLUDED.settings,
                              updated_by=EXCLUDED.updated_by, updated_at=NOW()""",
                    (int(tenant_id), psycopg2.extras.Json(s), (by_label or "")[:200]))
        conn.commit()
    finally:
        cur.close(); conn.close()
    return s


def set_software(tenant_id, software: str, maker: str = None, only_if_empty: bool = False,
                 by_label: str = "") -> dict:
    """Quotations › Settings is the ONE place for "where quotes are made" (maker)
    and "which software" (software) (27 Nov 2026). Connecting Xero / QuickBooks /
    Sage fills the software in, and the Xero page's "Where do you make your
    quotes?" writes the maker here, so background jobs read a single answer.
    only_if_empty: fill the software only when none is chosen yet (opening an
    integration page for a connection made before 27 Nov 2026)."""
    s = settings(tenant_id)
    new = dict(s)
    if software in dict(SOFTWARE) and not (only_if_empty and s.get("software")):
        new["software"] = software
    if maker in ("own", "phixtra"):
        new["maker"] = maker
    if new == s:
        return s
    return save_settings(tenant_id, new, by_label)


# ── the clock ───────────────────────────────────────────────────────────────

def _hm(v: str) -> dtime:
    h, m = v.split(":")
    return dtime(int(h), int(m))


def due_at(created: datetime, s: dict, tz=None) -> datetime:
    """When the quotation should be with the buyer: the approval time, counted in the
    working hours from Set up your AI Agent (quote_time.py, 26 Dec 2026)."""
    r = quote_time.rules(s["_tenant"]) if s.get("_tenant") else quote_time.from_settings(s)
    return quote_time.due(r, created)


def time_left(r: dict, now: datetime) -> dict:
    """{"text", "tone"} for the clock: ok / soon / late (to_quote only)."""
    if r.get("status") != "to_quote" or not r.get("due_at"):
        return {"text": "", "tone": ""}
    secs = (r["due_at"] - now).total_seconds()
    if secs > 10 * 3600:
        # Far off (e.g. asked at night): say when, not how long.
        d = r["due_at"].astimezone(now.tzinfo)
        when = d.strftime("%H:%M") if d.date() == now.date() else d.strftime("%a %H:%M")
        return {"text": f"by {when}", "tone": "ok"}
    mins = int(abs(secs) // 60)
    if mins < 60:
        txt = f"{mins} min"
    elif mins < 48 * 60:
        txt = f"{mins // 60} h {mins % 60:02d} min" if mins < 10 * 60 else f"{mins // 60} h"
    else:
        txt = f"{mins // (24 * 60)} days"
    if secs < 0:
        return {"text": f"Overdue {txt}", "tone": "late"}
    return {"text": txt, "tone": "soon" if secs <= 15 * 60 else "ok"}


# ── lines ───────────────────────────────────────────────────────────────────

def _num(v, lo=0, hi=1e12):
    try:
        x = float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    if x != x or x < lo or x > hi:
        return None
    return round(x, 2)


def clean_lines(raw, products: dict) -> list:
    """[{product_id, name, qty, unit, price, note}] from the form. A line
    with a product from the list takes its name and list price from it; a
    free-text line (not on the list) keeps what was typed, price unknown."""
    out = []
    for ln in raw or []:
        if not isinstance(ln, dict):
            continue
        pid, _, vid = str(ln.get("product_id") or "").strip()[:80].partition("#")      # "product#option"
        pid = pid[:36] or None
        p = products.get(pid) if pid else None
        name = re.sub(r"\s+", " ", str(ln.get("name") or "")).strip()[:300]
        if p:
            name = p["name"]
        elif pid:
            pid = None
        qty = _num(ln.get("qty"), 0, 1e9)
        if not name and qty is None:
            continue
        if not name:
            continue
        price = list_price(p, qty)
        out.append({**tier_amount(p, qty), "product_id": pid, "name": name, "qty": qty,
                    "unit": re.sub(r"\s+", " ", str(ln.get("unit") or "")).strip()[:40],
                    "price": price,
                    "note": re.sub(r"\s+", " ", str(ln.get("note") or "")).strip()[:300]})
        if p and p.get("options"):
            import store_options as SO
            out[-1] = SO.on_request_line(out[-1], p, SO.by_id(p, vid or ln.get("variant_id")))
        if len(out) >= MAX_LINES:
            break
    return out


PHOTO_KEYS = ("fit", "n", "what", "based_on", "option", "missing", "enquiry_id", "photos", "options")


def _line_id(ln: dict) -> str:
    if ln.get("product_id") and ln.get("variant_id"):
        return f"{ln['product_id']}#{ln['variant_id']}"      # one option of a store product
    return ln.get("product_id") or (ln.get("name") or "").strip().lower()


def keep_photo_keys(old_lines: list, new_lines: list) -> list:
    """Staff edited the lines: a line still the same product (or the same
    typed words) keeps what the customer's photos said about it (phase 5).
    A line changed to another product is the team's own choice: no photo facts."""
    pool = [x for x in old_lines if x.get("fit")]
    said = {_line_id(x): x["qty_said"] for x in old_lines if x.get("qty_said")}
    out = []
    for ln in new_lines:
        ln = dict(ln)
        hit = next((x for x in pool if (ln.get("product_id") and x.get("product_id") == ln.get("product_id"))
                    or (not ln.get("product_id") and not x.get("product_id")
                        and (x.get("name") or "").strip().lower() == (ln.get("name") or "").strip().lower())), None)
        if hit:
            pool.remove(hit)
            ln.update({k: hit[k] for k in PHOTO_KEYS if k in hit})
        elif str(ln.get("note") or "").startswith(("Based on:", "Team to confirm", "On hold:", "Not found in the range",
                                                    "None of the options fits", "Option A:", "Option B:", "Quote both:")):
            ln["note"] = ""     # a photo note no longer true for this line (the team changed it)
        if _line_id(ln) in said:
            ln["qty_said"] = said[_line_id(ln)]
        out.append(ln)
    return out


def tier_amount(p, qty) -> dict:
    """{"amount": ..} for a quantity whose HubSpot price isn't one price each (several tiers, or a fixed price)."""
    if not p or not p.get("tiers") or list_price(p, qty) is not None:
        return {}
    import price_tiers
    ps = price_tiers.parts(p["tiers"], qty)
    return {"amount": round(sum(round(x["price"] * (1 if x["fixed"] else x["qty"]), 2) for x in ps), 2)} if ps else {}


def list_price(p, qty=None):
    """The price for a unit on the business's list, or None (on request, not on the list). With
    HubSpot price tiers it depends on the quantity (25 Dec 2026)."""
    if not p:
        return None
    if p.get("tiers"):
        import price_tiers
        return price_tiers.unit_price(p["tiers"], qty)
    return float(p["price"]) if p.get("price") is not None and not p.get("price_on_request") else None


def estimate(lines: list):
    tot, any_price = 0.0, False
    for ln in lines:
        if ln.get("option") == "B" or ln.get("fit") == "held":
            continue        # photo enquiries: the alternative / items on hold aren't in the value
        if ln.get("price") is not None and ln.get("qty") is not None:
            tot += ln["price"] * ln["qty"]
            any_price = True
        elif ln.get("amount") is not None:
            tot += ln["amount"]
            any_price = True
    return round(tot, 2) if any_price else None


def in_own_currency(tenant_id: int, r: dict) -> None:
    """A HubSpot price in another currency (29 Dec 2026): on a quotation it is the converted price the
    AI Agent tells the customer (same rate, same rounding). No rate known: price on request, never the
    other currency's number as if it were this one. r["src_price"] = HubSpot's own price(s)."""
    import selling_currency
    mine = selling_currency.tenant_currency(tenant_id)
    if not r.get("currency") or not mine or r["currency"].upper() == mine.upper():
        return
    to = lambda v: selling_currency.convert_for_tenant(tenant_id, v, r["currency"])   # noqa: E731
    r["src_price"] = {"p": None if r.get("price") is None else str(float(r["price"])), "t": r.get("tiers"), "cur": r["currency"]}
    if r.get("price") is not None and not r.get("price_on_request"):
        c = to(r["price"])
        r.update({"price": c["amount"]} if c else {"price_on_request": True})
    if r.get("tiers"):
        ts = [[a, b, to(p)] for a, b, p in r["tiers"]["tiers"]]
        r["tiers"] = (dict(r["tiers"], tiers=[[a, b, format(c["amount"], "f")] for a, b, c in ts])
                      if all(c for _a, _b, c in ts) else None)
    r["currency"] = mine


def products_for(tenant_id: int, ids=None) -> dict:
    """The business's products for quotations: My Products, plus the
    products its website sends (WordPress plugin sync, 31 Oct 2026), which
    live only in the AI's index. A website sends in stock yes/no, not a count."""
    conn, cur = _db()
    try:
        # Products in Xero (M5, 27 Nov 2026): only the Xero items are offered, with
        # their Xero item code as the SKU (the same products the AI Agent uses).
        # HubSpot (19 Dec 2026): the same for HubSpot products (one connected app at a time).
        import hubspot_link as _H
        ext = _H.product_prefix(cur, tenant_id)
        xero_mode = bool(ext)
        cols = """id, name, price, currency, stock_quantity, reserved_quantity, category, is_service, price_on_request,
                  source_ref, attributes"""
        if ids is not None:
            ids = [i for i in ids if i]
            if not ids:
                return {}
            cur.execute(f"SELECT {cols} FROM products WHERE tenant_id=%s AND id = ANY(%s)", (tenant_id, ids))
        else:
            cur.execute(f"""SELECT {cols} FROM products WHERE tenant_id=%s AND is_active
                              AND {_H.product_filter_sql(ext).format(a='')}
                            ORDER BY lower(name) LIMIT 5000""", (tenant_id,))
        out = {}
        for r in cur.fetchall():
            r = dict(r)
            ref, attrs = r.pop("source_ref") or "", r.pop("attributes") or ""
            if ref.startswith("hubspot:"):
                import price_tiers
                r["tiers"] = price_tiers.of({"attributes": attrs})
                in_own_currency(tenant_id, r)
            sku = ""
            if not ref:                             # added by hand: its own SKU and order-size prices (26 Dec 2026)
                import price_tiers, product_hand
                r["tiers"], sku = price_tiers.of({"attributes": attrs}), product_hand.sku({"attributes": attrs})
            if ref.startswith("hubspot:"):
                try:
                    sku = json.loads(attrs or "{}").get("hubspot_sku") or ""
                except (TypeError, ValueError):
                    pass
                r["stock_quantity"] = None          # HubSpot keeps no stock count: available
                r["not_counted"] = True
                r["in_stock"] = True
            elif ref.startswith(("xl:", "gs:")):    # Excel, Google Sheets (27 Dec 2026): SKU, prices by quantity, VAT
                import price_tiers
                import selling_currency
                import sheet_columns
                r["tiers"] = price_tiers.of({"attributes": attrs})
                r["vat"], r["vat_name"] = sheet_columns.vat_of({"attributes": attrs})
                try:
                    sku = json.loads(attrs or "{}").get("sku") or ""
                except (TypeError, ValueError):
                    pass
                mine = selling_currency.tenant_currency(tenant_id)
                if r.get("currency") and mine and r["currency"].upper() != mine.upper():
                    r.update(tiers=None, price_on_request=True)      # a price in another currency is never put on as if it were this one
            elif ref.startswith("bc:"):             # Business Central item number (21 Dec 2026)
                try:
                    sku = json.loads(attrs or "{}").get("bc_number") or ""
                except (TypeError, ValueError):
                    pass
            elif ref.startswith("xero:"):
                import selling_currency
                import sheet_columns
                r["vat"], r["vat_name"] = sheet_columns.vat_of({"attributes": attrs})      # the item's own rate (28 Dec 2026)
                mine = selling_currency.tenant_currency(tenant_id)
                if r.get("currency") and mine and r["currency"].upper() != mine.upper():
                    r["price_on_request"] = True         # as for a sheet: never put on as if it were this currency
                try:
                    a = json.loads(attrs or "{}")
                    sku = a.get("xero_code") or ""
                    if not a.get("tracked"):
                        r["stock_quantity"] = None      # Xero keeps no count: available
                        r["in_stock"] = True
                except (TypeError, ValueError):
                    pass
            out[r["id"]] = dict(r, sku=sku)
        if xero_mode and ids is None:
            return out          # website products aren't used while Xero is the source
        # Website products. 'man-' and 'xls-' rows are copies of My Products / an uploaded list.
        import store_options as SO
        sql = """SELECT id, title, sku, price_min, price_max, options, option_of, currency, in_stock, categories_text FROM documents
                  WHERE tenant_id=%s AND type='product' AND id NOT LIKE 'man-%%' AND id NOT LIKE 'xls-%%'
                    AND COALESCE(title, '') <> ''"""
        if ids is not None:
            cur.execute(sql + " AND (id = ANY(%s) OR option_of->>'id' = ANY(%s))", (tenant_id, ids, ids))
        else:
            cur.execute(sql + " ORDER BY lower(title) LIMIT 5000", (tenant_id,))
        for d in cur.fetchall():
            if d["id"] in out:
                continue
            out[d["id"]] = SO.on_product({"id": d["id"], "name": d["title"], "price": d["price_min"],
                                     "currency": d["currency"] or None, "stock_quantity": None,
                                     "reserved_quantity": 0, "in_stock": d["in_stock"],
                                     "category": (d["categories_text"] or "").split(",")[0].strip() or None,
                                     "is_service": False, "price_on_request": d["price_min"] is None,
                                     "sku": d["sku"] or "", "from_website": True, "option_of": d["option_of"]},
                                     d["options"], d["price_min"], d["price_max"])
        return SO.together(out, ids)
    finally:
        cur.close(); conn.close()


def stock_of(p, vid=None):
    """What's free to sell: a number, 0 when a website says out of stock,
    or None when it isn't counted (services, website products in stock, HubSpot products)."""
    if not p or p.get("is_service") or p.get("not_counted"):
        return None
    if p.get("from_website"):
        if vid and p.get("options"):                    # the option chosen, not the whole product
            import store_options as SO
            p = SO.by_id(p, vid) or p
        return None if p.get("in_stock") is not False else 0
    return int((p.get("stock_quantity") or 0) - (p.get("reserved_quantity") or 0))


# ── reading ─────────────────────────────────────────────────────────────────

_LIST_COLS = """id, tenant_id, ref_no, lead_id, status, channel, buyer_company, buyer_name, buyer_email, buyer_phone,
                buyer_country, deliver_to, needed_by, notes, buyer_words, lines, estimate, currency, assigned_key,
                assigned_to, due_at, quote_value, quote_currency, quote_valid_until, quote_number, quote_sent_via,
                quote_sent_at, first_quote_at, quote_sent_by, quote_pdf_name, (quote_pdf IS NOT NULL) AS has_pdf, close_reason,
                closed_at, closed_by, created_by, created_at, updated_at, ai_answer, rfq, rfq_summary, rfq_missing, extras"""


# Autonomous RFQ Agent (17 Dec 2026): while must-have details are missing the
# AI Agent is still collecting them; the request is on RFQ Agent › Requests only.
COLLECTING_NOT = "NOT (rfq AND status='to_quote' AND COALESCE(jsonb_array_length(rfq_missing), 0) > 0)"


def ref(r) -> str:
    return f"R-{r['ref_no']}"


def list_requests(tenant_id: int, status: str = "to_quote", scope_key: str = None, q: str = "",
                  limit: int = 500, closed_since=None) -> list:
    ensure_tables()
    where, params = ["tenant_id=%s"], [tenant_id]
    if status in STATUS_WORDS:
        where.append("status=%s"); params.append(status)
    if status == "to_quote":
        where.append(COLLECTING_NOT)
    if closed_since is not None:
        where.append("closed_at >= %s"); params.append(closed_since)
    if scope_key:
        where.append("assigned_key=%s"); params.append(scope_key)
    q = (q or "").strip()
    if q:
        like = f"%{q.lower()}%"
        # A number matches the START of the request or quote number: "103"
        # finds R-1030 … R-1035 (user 22 Dec 2026).
        m = re.fullmatch(r"(?i)\s*[qr]?\s*-?\s*(\d{1,9})\s*", q)
        num = (m.group(1) + "%") if m else "-"
        where.append("""(lower(COALESCE(buyer_company,'')) LIKE %s OR lower(COALESCE(buyer_name,'')) LIKE %s
                          OR lower(COALESCE(buyer_email,'')) LIKE %s OR lower(COALESCE(quote_number,'')) LIKE %s
                          OR ref_no::text LIKE %s
                          OR regexp_replace(COALESCE(quote_number,''), '\\D', '', 'g') LIKE %s)""")
        params += [like, like, like, like, num, num]
    order = ("due_at ASC NULLS LAST, id" if status == "to_quote"
             else "COALESCE(closed_at, created_at) DESC, id DESC" if status in ("won", "lost")
             else "COALESCE(quote_sent_at, created_at) DESC, id DESC")
    conn, cur = _db()
    try:
        cur.execute(f"SELECT {_LIST_COLS} FROM quote_requests WHERE {' AND '.join(where)} ORDER BY {order} LIMIT %s",
                    params + [limit])
        return cur.fetchall()
    finally:
        cur.close(); conn.close()


def counts(tenant_id: int, scope_key: str = None) -> dict:
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute(f"""SELECT status, COUNT(*) AS n FROM quote_requests WHERE tenant_id=%s AND {COLLECTING_NOT}
                          AND (%s::text IS NULL OR assigned_key=%s) GROUP BY status""", (tenant_id, scope_key, scope_key))
        c = {r["status"]: r["n"] for r in cur.fetchall()}
        return {k: c.get(k, 0) for k, _ in STATUSES}
    finally:
        cur.close(); conn.close()








def kpis(tenant_id: int, since: datetime, scope_key: str = None) -> dict:
    """This month's numbers for the top of the Requests page."""
    conn, cur = _db()
    try:
        cur.execute("""
            SELECT COUNT(*) AS requests,
                   COUNT(*) FILTER (WHERE first_quote_at IS NOT NULL) AS quoted,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM first_quote_at - created_at))
                       FILTER (WHERE first_quote_at IS NOT NULL) AS median_secs,
                   COUNT(*) FILTER (WHERE first_quote_at IS NOT NULL AND due_at IS NOT NULL AND first_quote_at <= due_at) AS on_time,
                   COUNT(*) FILTER (WHERE status='won') AS won
              FROM quote_requests WHERE tenant_id=%s AND created_at >= %s
               AND (%s::text IS NULL OR assigned_key=%s)""", (tenant_id, since, scope_key, scope_key))
        k = dict(cur.fetchone() or {})
        cur.execute("""SELECT channel, COUNT(*) AS n FROM quote_requests WHERE tenant_id=%s AND created_at >= %s
                          AND (%s::text IS NULL OR assigned_key=%s) GROUP BY channel ORDER BY n DESC""",
                    (tenant_id, since, scope_key, scope_key))
        k["by_channel"] = [(CHANNEL_WORDS.get(r["channel"], r["channel"]), r["n"]) for r in cur.fetchall()]
        # Quotes with buyers now (not period-bound), in the business's currency.
        cur.execute("""SELECT COUNT(*) AS n,
                              COALESCE(SUM(fx_to_selling(quote_value, quote_currency, tenant_id)), 0) AS v
                         FROM quote_requests WHERE tenant_id=%s AND status='quote_sent'
                          AND (%s::text IS NULL OR assigned_key=%s)""", (tenant_id, scope_key, scope_key))
        w = cur.fetchone()
        k["with_buyers_n"], k["with_buyers_v"] = w["n"], float(w["v"] or 0)
        return k
    finally:
        cur.close(); conn.close()


def sync_from_deals(tenant_id: int):
    """A deal marked Won or Lost on the Sales Pipeline (not from here) closes
    its request with a quotation out the same way."""
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""UPDATE quote_requests q SET status = CASE WHEN l.outcome='won' THEN 'won' ELSE 'lost' END,
                              close_reason = CASE WHEN l.outcome='won' THEN 'Won on the Sales Pipeline'
                                                  ELSE left('Lost: ' || COALESCE(l.dropped_reason, 'on the Sales Pipeline'), 300) END,
                              closed_at = NOW(), closed_by = 'Sales Pipeline', updated_at = NOW()
                         FROM merchant_pipeline_leads l
                        WHERE q.tenant_id=%s AND q.status='quote_sent' AND l.id=q.lead_id AND l.outcome IN ('won','lost')
                        RETURNING q.id, q.status""", (tenant_id,))
        for row in cur.fetchall():
            _event(cur, row["id"], "Marked " + ("Won" if row["status"] == "won" else "Lost") + " on the Sales Pipeline",
                   "Sales Pipeline")
        conn.commit()
    except Exception as e:
        conn.rollback()
        print("⚠️ quote_requests sync:", e)
    finally:
        cur.close(); conn.close()


def get(tenant_id: int, request_id: int, scope_key: str = None):
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute(f"SELECT {_LIST_COLS} FROM quote_requests WHERE id=%s AND tenant_id=%s"
                    + (" AND assigned_key=%s" if scope_key else ""),
                    [request_id, tenant_id] + ([scope_key] if scope_key else []))
        return cur.fetchone()
    finally:
        cur.close(); conn.close()


def events(request_id: int) -> list:
    conn, cur = _db()
    try:
        cur.execute("""SELECT what, by_label, created_at FROM quote_request_events WHERE request_id=%s
                        ORDER BY created_at DESC, id DESC LIMIT 100""", (request_id,))
        return cur.fetchall()
    finally:
        cur.close(); conn.close()


def pdf(tenant_id: int, request_id: int, scope_key: str = None):
    conn, cur = _db()
    try:
        cur.execute("SELECT quote_pdf, quote_pdf_name FROM quote_requests WHERE id=%s AND tenant_id=%s"
                    + (" AND assigned_key=%s" if scope_key else ""),
                    [request_id, tenant_id] + ([scope_key] if scope_key else []))
        r = cur.fetchone()
        return (bytes(r["quote_pdf"]), r["quote_pdf_name"]) if r and r["quote_pdf"] is not None else (None, None)
    finally:
        cur.close(); conn.close()


def open_for_lead(tenant_id: int, lead_id: int) -> list:
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, ref_no, status, quote_value, quote_currency, estimate, currency, created_at
                         FROM quote_requests WHERE tenant_id=%s AND lead_id=%s ORDER BY created_at DESC LIMIT 20""",
                    (tenant_id, lead_id))
        return cur.fetchall()
    finally:
        cur.close(); conn.close()


# ── writing ─────────────────────────────────────────────────────────────────

def _event_once(cur, request_id, what, by_label):
    """The same note twice in a row is written once (a chat is re-read at every pause)."""
    cur.execute("SELECT what FROM quote_request_events WHERE request_id=%s ORDER BY id DESC LIMIT 1", (request_id,))
    last = cur.fetchone()
    if not last or last["what"] != what[:2000]:
        _event(cur, request_id, what, by_label)


def _event(cur, request_id, what, by_label):
    cur.execute("INSERT INTO quote_request_events (request_id, what, by_label) VALUES (%s,%s,%s)",
                (request_id, what[:2000], (by_label or "")[:200]))


_tl = threading.local()


def _logs_moves(fn):
    """Deal moves made from Quotations count like Sales Pipeline moves: Team
    performance (quotes sent, won, lost) and the lead's follow-ups. Logged
    after the change is saved; a person's moves only (the AI has no session)."""
    import functools

    @functools.wraps(fn)
    def run(*a, **k):
        outer = getattr(_tl, "moves", None) is not None
        if not outer:
            _tl.moves = []
        try:
            res = fn(*a, **k)
        except Exception:
            if not outer:
                _tl.moves = None
            raise
        if not outer:
            moves, _tl.moves = _tl.moves, None
            ok = res[0] if isinstance(res, tuple) else bool(res)
            if ok and moves:
                try:
                    import staff_activity
                    for lead_id, frm, to, notes in moves:
                        staff_activity.log_stage_change(lead_id, frm, to, notes)
                except Exception as e:
                    print("⚠️ quote_requests activity log:", e)
        return res
    return run


def _history(cur, lead_id, from_stage, to_stage, by_label, notes):
    if getattr(_tl, "moves", None) is not None and from_stage != to_stage:
        _tl.moves.append((lead_id, from_stage, to_stage, notes))
    cur.execute("""INSERT INTO merchant_pipeline_stage_history (lead_id, from_stage, to_stage, changed_by, notes)
                   VALUES (%s,%s,%s,%s,%s)""", (lead_id, from_stage, to_stage, (by_label or "")[:200], (notes or "")[:2000]))


def _lead(cur, tenant_id, lead_id):
    cur.execute("""SELECT id, tenant_id, customer_name, contact_person, email, phone, whatsapp_number, addr_country,
                          stage, outcome, dropped_at, is_opportunity, company_id, assigned_key, assigned_to,
                          deal_value, currency
                     FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s""", (lead_id, tenant_id))
    return cur.fetchone()


def _has_active(cur, lead_id) -> bool:
    cur.execute("SELECT 1 FROM quote_requests WHERE lead_id=%s AND status IN ('to_quote','quote_sent') LIMIT 1", (lead_id,))
    return cur.fetchone() is not None


def _ensure_lead(cur, tenant_id: int, d: dict, by_label: str, like: dict = None, force_new: bool = False) -> int:
    """The buyer's open lead (same email or number), else a new one. A lead
    that already has a request in progress keeps it: a second request is a
    separate deal (its own value, Won or Lost), joined to the same company."""
    import lead_qualify as _lq
    phones = _lq._norm_phones([d.get("buyer_phone")] if d.get("buyer_phone") else [], d.get("buyer_country"))
    lead = None
    if not force_new:
        m = _lq.find_buyer(cur, tenant_id, [d.get("buyer_email")] if d.get("buyer_email") else [],
                           phones or ([d["buyer_phone"]] if d.get("buyer_phone") else []), d.get("buyer_company"))
        lead = m.get("lead")
        if lead and lead.get("dropped_at") is None and not lead.get("outcome") and not _has_active(cur, lead["id"]):
            return lead["id"]
        like = lead or m.get("company_lead")
    name = d.get("buyer_company") or d.get("buyer_name") or d.get("buyer_email") or d.get("buyer_phone") or "Quote request"
    # 28 Nov 2026: the buyer's number is also the deal's WhatsApp number when it
    # came in on WhatsApp or WhatsApp shows it (a chat or a WhatsApp contact),
    # so the deal's Conversations box, follow-ups and WhatsApp sends find it.
    wa = None
    try:
        import auto_followups as _af
        wa = _af._proven_whatsapp(cur, tenant_id, phones or [d.get("buyer_phone")], d.get("buyer_country")) or None
        if not wa and d.get("channel") == "whatsapp" and phones:
            wa = _af.digits(phones[0]) or None
    except Exception as e:
        print("⚠️ quote request deal WhatsApp number:", e)
    cur.execute("""INSERT INTO merchant_pipeline_leads
                     (tenant_id, customer_name, contact_person, email, phone, whatsapp_number, addr_country, stage, source,
                      company_id, product_interest, currency)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,'new_lead','quote_request',%s,%s,%s) RETURNING id""",
                (tenant_id, name[:300], d.get("buyer_name"), d.get("buyer_email"),
                 phones[0] if phones else d.get("buyer_phone"), wa,
                 d.get("buyer_country"), (like or {}).get("company_id"),
                 ", ".join(ln["name"] for ln in d["lines"])[:500] or None, d.get("currency")))
    lead_id = cur.fetchone()["id"]
    _history(cur, lead_id, None, "new_lead", by_label, "Created from a quote request")
    return lead_id


def _make_opportunity(cur, lead: dict, by_label: str, why: str):
    """A buyer who gets a quotation is a real opportunity: on the Sales Pipeline."""
    if lead.get("is_opportunity"):
        return
    company_id = lead.get("company_id")
    name = (lead.get("customer_name") or "").strip()
    if not company_id and name and not name.startswith("+") and "@" not in name:
        cur.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (lead["tenant_id"], name.lower()))
        cur.execute("SELECT id FROM crm_companies WHERE tenant_id=%s AND lower(name)=lower(%s)", (lead["tenant_id"], name))
        row = cur.fetchone()
        if row:
            company_id = row["id"]
        else:
            cur.execute("INSERT INTO crm_companies (tenant_id, name, added_by_key) VALUES (%s,%s,%s) RETURNING id",
                        (lead["tenant_id"], name[:200], "quote"))
            company_id = cur.fetchone()["id"]
    import merchant_pipeline as _mp
    cur.execute(f"""UPDATE merchant_pipeline_leads SET is_opportunity=TRUE, opportunity_at=NOW(), updated_at=NOW(),
                          {_mp.TO_QUOTE_REQUESTED_SQL},
                          company_id=COALESCE(company_id,%s) WHERE id=%s AND NOT is_opportunity""",
                (company_id, lead["id"]))
    if cur.rowcount:
        _history(cur, lead["id"], lead["stage"], "opportunity", by_label, why)
        lead["is_opportunity"] = True
        new_stage = _mp.open_stage(lead["stage"])
        if new_stage != lead["stage"]:
            _history(cur, lead["id"], lead["stage"], new_stage, by_label, "Moved by itself: " + (why or "quote requested"))
            lead["stage"] = new_stage


def _to_quote_requested(cur, lead: dict, by_label: str, why: str):
    """Enquiry to order (9 Dec 2026): a quote request moves a Lead, or a Due
    again customer, to Quote requested by itself. Further steps never move back."""
    if not lead or lead.get("outcome") or lead.get("dropped_at"):
        return
    if not lead.get("is_opportunity"):
        _make_opportunity(cur, lead, by_label, why)
        return
    if lead.get("stage") in ("new_lead", "contacted", "due_again"):
        cur.execute("UPDATE merchant_pipeline_leads SET stage='qualified', updated_at=NOW() WHERE id=%s", (lead["id"],))
        _history(cur, lead["id"], lead["stage"], "qualified", by_label, "Moved by itself: " + why)
        lead["stage"] = "qualified"


@_logs_moves
def create(tenant_id: int, d: dict, actor: dict, s: dict, tz) -> dict:
    """d: buyer_company, buyer_name, buyer_email, buyer_phone, buyer_country,
    deliver_to, needed_by (date), notes, buyer_words, lines (clean), channel,
    lead_id (optional), assigned_key/assigned_to, currency."""
    ensure_tables()
    d = dict(d, buyer_phone=intl_phone(d.get("buyer_phone"), d.get("buyer_country")))
    conn, cur = _db()
    try:
        cur.execute("SELECT pg_advisory_xact_lock(80301031, %s)", (tenant_id,))
        lead_id = d.get("lead_id")
        if d.get("source_key") and not d.get("parallel"):
            # The AI: another read (e.g. an email and a WhatsApp at the same
            # moment) may have made this buyer's request a moment ago.
            cur.execute("""SELECT id FROM quote_requests WHERE tenant_id=%s AND status IN ('to_quote','quote_sent')
                             AND (source_key=%s OR lead_id=%s) ORDER BY id DESC LIMIT 1""",
                        (tenant_id, d["source_key"], lead_id))
            dup = cur.fetchone()
            if dup:
                conn.commit()
                return dict(get(tenant_id, dup["id"]), _existing=True)
        if lead_id:
            given = _lead(cur, tenant_id, lead_id)
            if not given or given.get("outcome") or given.get("dropped_at"):
                lead_id = None          # a closed deal: this is a new requirement
            elif _has_active(cur, lead_id):
                lead_id = _ensure_lead(cur, tenant_id, d, actor["label"], like=given, force_new=True)
        if not lead_id:
            lead_id = _ensure_lead(cur, tenant_id, d, actor["label"])
        lead = _lead(cur, tenant_id, lead_id)
        if not d.get("assigned_key") and lead and lead.get("assigned_key"):
            d["assigned_key"], d["assigned_to"] = lead["assigned_key"], lead["assigned_to"]
        if lead and not lead.get("assigned_key") and d.get("assigned_key"):
            cur.execute("""UPDATE merchant_pipeline_leads SET assigned_key=%s, assigned_to=%s
                           WHERE id=%s AND assigned_key IS NULL""", (d["assigned_key"], d["assigned_to"], lead_id))
        cur.execute("SELECT COALESCE(MAX(ref_no), 1000) + 1 AS n FROM quote_requests WHERE tenant_id=%s", (tenant_id,))
        ref_no = cur.fetchone()["n"]
        now = datetime.now(tz)
        cur.execute("""INSERT INTO quote_requests
                         (tenant_id, ref_no, lead_id, status, channel, buyer_company, buyer_name, buyer_email,
                          buyer_phone, buyer_country, deliver_to, needed_by, notes, buyer_words, lines, estimate,
                          currency, assigned_key, assigned_to, due_at, created_by, source_key,
                          rfq, rfq_summary, rfq_missing, extras)
                       VALUES (%s,%s,%s,'to_quote',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       RETURNING id""",
                    (tenant_id, ref_no, lead_id, d.get("channel") or "manual", d.get("buyer_company"),
                     d.get("buyer_name"), d.get("buyer_email"), d.get("buyer_phone"), d.get("buyer_country"),
                     d.get("deliver_to"), d.get("needed_by"), d.get("notes"), d.get("buyer_words"),
                     psycopg2.extras.Json(d["lines"]), estimate(d["lines"]), d.get("currency"),
                     d.get("assigned_key"), d.get("assigned_to"),
                     None if d.get("rfq_missing") else due_at(now, s, tz), actor["label"],
                     d.get("source_key"), bool(d.get("rfq")), d.get("rfq_summary"),
                     psycopg2.extras.Json(d["rfq_missing"]) if d.get("rfq") else None,
                     psycopg2.extras.Json(d["extras"]) if d.get("extras") else None))
        rid = cur.fetchone()["id"]
        _event(cur, rid, f"Request created ({CHANNEL_WORDS.get(d.get('channel') or 'manual')})"
                         + (f", for {d['assigned_to']}" if d.get("assigned_to") else ""), actor["label"])
        _history(cur, lead_id, (lead or {}).get("stage"), (lead or {}).get("stage") or "new_lead", actor["label"],
                 f"Quote request R-{ref_no}: {len(d['lines'])} line(s)")
        cur.execute("UPDATE merchant_pipeline_leads SET updated_at=NOW() WHERE id=%s", (lead_id,))
        _to_quote_requested(cur, lead, actor["label"], f"quote request R-{ref_no}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close(); conn.close()
    r = get(tenant_id, rid)
    import customer_sync as CS                   # archived, inactive or blocked in the business's app: on hold, with its own email
    if not CS.look(tenant_id, r) and s.get("alert_new") and r.get("assigned_key") != actor["key"] and not r.get("rfq_missing"):
        _alert(tenant_id, r, "rfq_ready" if r.get("rfq") else "new")     # nobody assigned → the account owner
    # 22 Dec 2026: the old "team makes the quote in Xero" draft is gone; with "Quote prepared
    # in Xero" your AI Agent's draft goes to Xero from quote_ai_send.after_draft.
    return r


def intl_phone(phone, country=None):
    """The buyer's number as +<country><number> (28 Nov 2026): typed as 0706…
    with Country Nigeria it's kept as +234706…, the form WhatsApp uses, so the
    24-hour check, the Inbox and the deal all find the same buyer. A number that
    can't be read is kept as typed."""
    if not phone:
        return phone
    try:
        import lead_qualify as _lq
        got = _lq._norm_phones([phone], country)
        return got[0] if got else phone
    except Exception:
        return phone


def update_details(tenant_id: int, request_id: int, d: dict, actor: dict) -> bool:
    d = dict(d, buyer_phone=intl_phone(d.get("buyer_phone"), d.get("buyer_country")))
    conn, cur = _db()
    try:
        cur.execute("SELECT lines FROM quote_requests WHERE id=%s AND tenant_id=%s FOR UPDATE", (request_id, tenant_id))
        old = cur.fetchone()
        d["lines"] = keep_photo_keys((old or {}).get("lines") or [], d["lines"])
        cur.execute("""UPDATE quote_requests SET buyer_company=%s, buyer_name=%s, buyer_email=%s, buyer_phone=%s,
                              buyer_country=%s, deliver_to=%s, needed_by=%s, notes=%s, lines=%s, estimate=%s,
                              assigned_key=%s, assigned_to=%s, edited=TRUE, updated_at=NOW()
                        WHERE id=%s AND tenant_id=%s""",
                    (d.get("buyer_company"), d.get("buyer_name"), d.get("buyer_email"), d.get("buyer_phone"),
                     d.get("buyer_country"), d.get("deliver_to"), d.get("needed_by"), d.get("notes"),
                     psycopg2.extras.Json(d["lines"]), estimate(d["lines"]), d.get("assigned_key"),
                     d.get("assigned_to"), request_id, tenant_id))
        ok = cur.rowcount == 1
        if ok:
            _event(cur, request_id, "Request details changed", actor["label"])
        conn.commit()
        return ok
    finally:
        cur.close(); conn.close()


@_logs_moves
def mark_sent(tenant_id: int, request_id: int, f: dict, actor: dict) -> tuple:
    """f: value, currency, valid_until (date|None), number, via, pdf (bytes|None), pdf_name."""
    # Quotes made in Xero (Milestone 3, wired here 27 Nov 2026): the number typed
    # at Quote sent is looked up in the connected Xero and checked against the
    # buyer BEFORE anything is saved, then kept on the request so the 2-minute
    # job can follow it. Only when Quotations › Settings says the business
    # quotes in Xero; PhiXtra-made quotations (quote_quotes.py) never come here.
    xq, xero_note = None, ""
    try:
        import xero_link as _X
        follows = _X.follows_own_quotes(tenant_id)
    except Exception as e:
        print("⚠️ mark_sent xero check:", e)
        follows = False
    if follows and f.get("xero_quote"):
        # Already read from Xero by the status job (a draft the team sent from Xero).
        xq = f["xero_quote"]
    elif follows:
        with_status = get(tenant_id, request_id)
        if with_status and with_status.get("status") == "won":
            return False, "This request is already Won."
        if not (f.get("number") or "").strip():
            return False, "Type the Xero quote number (for example QU-0042). Nothing was saved."
        ok, xq, xero_note = _X.link_own_quote(tenant_id, request_id, f["number"], f.get("value"), actor)
        if not ok:
            return False, xero_note
    # HubSpot (19 Dec 2026): quotes made in HubSpot. The number typed is looked up
    # in HubSpot first; PhiXtra then follows its deal and marks the request Won.
    hsq = None
    try:
        import hubspot_link as _H
        hs_follows = not follows and _H.follows_own_quotes(tenant_id)
    except Exception as e:
        print("⚠️ mark_sent hubspot check:", e)
        hs_follows = False
    if hs_follows:
        if not (f.get("number") or "").strip():
            return False, "Type the HubSpot quote number. Nothing was saved."
        ok, hsq, hs_note = _H.link_own_quote(tenant_id, request_id, f["number"], f.get("value"), actor)
        if not ok:
            return False, hs_note
        xero_note = (xero_note or "") + (hs_note or "")
    # Business Central (21 Dec 2026): quotes made in BC, found by their BC number,
    # then followed until Accepted or made into an order.
    bcq = None
    try:
        import bc_link as _B
        bc_follows = not follows and not hs_follows and _B.follows_own_quotes(tenant_id)
    except Exception as e:
        print("⚠️ mark_sent business central check:", e)
        bc_follows = False
    if bc_follows:
        if not (f.get("number") or "").strip():
            return False, "Type the Business Central sales quote number. Nothing was saved."
        ok, bcq, bc_note = _B.link_own_quote(tenant_id, request_id, f["number"], f.get("value"), actor)
        if not ok:
            return False, bc_note
    conn, cur = _db()
    try:
        cur.execute(f"SELECT {_LIST_COLS} FROM quote_requests WHERE id=%s AND tenant_id=%s FOR UPDATE",
                    (request_id, tenant_id))
        r = cur.fetchone()
        if not r:
            return False, "Request not found."
        again = r["status"] != "to_quote"
        if r["status"] == "won":
            return False, "This request is already Won."
        sets = ["status='quote_sent'", "quote_value=%s", "quote_currency=%s", "quote_valid_until=%s",
                "quote_number=%s", "quote_sent_via=%s", "quote_sent_at=NOW()", "quote_sent_by=%s",
                "first_quote_at=COALESCE(first_quote_at, NOW())",
                "close_reason=NULL", "closed_at=NULL", "closed_by=NULL", "updated_at=NOW()"]
        vals = [f["value"], f["currency"], f.get("valid_until"), f.get("number"), f.get("via"), actor["label"]]
        if f.get("pdf"):
            sets += ["quote_pdf=%s", "quote_pdf_name=%s"]
            vals += [psycopg2.Binary(f["pdf"]), f.get("pdf_name") or "quotation.pdf"]
        cur.execute(f"UPDATE quote_requests SET {', '.join(sets)} WHERE id=%s", vals + [request_id])
        sym = f["currency"]
        what = (f"{'New quote sent' if again else 'Quote sent'}: {money(f['value'], sym)}"
                + (f", {f['number']}" if f.get("number") else "")
                + (f", valid until {f['valid_until'].strftime('%d %b %Y')}" if f.get("valid_until") else "")
                + (f", by {SENT_BY_WORDS.get(f.get('via'), '')}" if f.get("via") else ""))
        _event(cur, request_id, what, actor["label"])
        if hsq:
            cur.execute("UPDATE quote_requests SET hubspot_quote=%s WHERE id=%s",
                        (psycopg2.extras.Json(hsq), request_id))
            _event(cur, request_id, f"Found quote {f['number']} in HubSpot: PhiXtra follows its deal and marks this "
                   "Won when the deal is Closed won in HubSpot.", actor["label"])
        if bcq:
            cur.execute("UPDATE quote_requests SET bc_quote=%s WHERE id=%s", (psycopg2.extras.Json(bcq), request_id))
            _event(cur, request_id, f"Found sales quote {f['number']} in Business Central: PhiXtra follows it and marks "
                   "this Won when it is Accepted or made into an order there.", actor["label"])
        if xq:
            _X._save_own(cur, request_id, xq)
            if not xq.get("unlinked") and (not f.get("xero_quote") or f.get("linked_on_form")):
                _event(cur, request_id, f"Found quote {f['number']} in Xero for this buyer: PhiXtra follows it "
                       "and marks the deal Won or Lost when it is answered in Xero.", actor["label"])
        lead = _lead(cur, tenant_id, r["lead_id"]) if r["lead_id"] else None
        if lead:
            lead = dict(lead)
            if lead.get("outcome") in ("lost", "dropped", "not_a_fit"):
                cur.execute("""UPDATE merchant_pipeline_leads SET dropped_at=NULL, dropped_reason=NULL, outcome=NULL
                               WHERE id=%s""", (lead["id"],))
                _history(cur, lead["id"], lead["outcome"], lead["stage"], actor["label"],
                         f"Reopened: a quotation was sent (R-{r['ref_no']})")
                lead["outcome"] = None
            if not lead.get("outcome"):
                _make_opportunity(cur, lead, actor["label"], f"Quotation sent (R-{r['ref_no']})")
                notes = f"Quotation {f.get('number') or ''} for request R-{r['ref_no']}".replace("  ", " ")
                if f.get("valid_until"):
                    notes += f", valid until {f['valid_until'].strftime('%d %b %Y')}"
                # A new quote never moves a deal backwards (Negotiating stays Negotiating).
                later = lead["stage"] in STAGE_AFTER_PROPOSAL
                new_stage = lead["stage"] if later else "proposal_sent"
                cur.execute("""UPDATE merchant_pipeline_leads SET stage=%s, proposal_date=COALESCE(proposal_date, CURRENT_DATE),
                                      deal_value=%s, currency=%s, proposal_notes=%s, updated_at=NOW() WHERE id=%s""",
                            (new_stage, f["value"], f["currency"], notes[:1000], lead["id"]))
                if lead["stage"] != new_stage:
                    _history(cur, lead["id"], lead["stage"], new_stage, actor["label"], notes)
                elif again:
                    _history(cur, lead["id"], lead["stage"], new_stage, actor["label"], "New " + notes[0].lower() + notes[1:])
        conn.commit()
        done = (f"{'New quote' if again else 'Quote'} for R-{r['ref_no']} recorded. "
                f"It is on the Pipeline at {__import__('merchant_pipeline').get_effective_stage_labels(tenant_id).get('proposal_sent', 'Quote sent')}.")
        if xq and not xq.get("unlinked"):
            done += f" PhiXtra found quote {f['number']} in Xero and will follow it."
            if xq.get("total_differs"):
                done += " Xero's total differs from the total you typed: check which one is right."
        return True, done + (" " + xero_note if xero_note else "")
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close(); conn.close()


@_logs_moves
def mark_won(tenant_id: int, request_id: int, value, actor: dict, note: str = "", heard: dict = None) -> tuple:
    conn, cur = _db()
    try:
        cur.execute("SELECT id, ref_no, status, lead_id, quote_value, quote_currency, currency FROM quote_requests "
                    "WHERE id=%s AND tenant_id=%s FOR UPDATE", (request_id, tenant_id))
        r = cur.fetchone()
        if not r:
            return False, "Request not found.", None
        if r["status"] == "won":
            return False, "Already Won.", None
        if r["status"] != "quote_sent":
            return False, "Click Quote sent first: a request is won once the buyer accepts a quotation.", None
        val = value if value is not None else r["quote_value"]
        cur.execute("""UPDATE quote_requests SET status='won', quote_value=%s, closed_at=NOW(), closed_by=%s,
                              close_reason=%s, updated_at=NOW() WHERE id=%s""",
                    (val, actor["label"], (note or "")[:300] or None, request_id))
        _event(cur, request_id, f"Won: {money(val, r['quote_currency'])}" + (f". {note}" if note else ""), actor["label"])
        lead_id = None
        lead = _lead(cur, tenant_id, r["lead_id"]) if r["lead_id"] else None
        if lead and not lead.get("outcome"):
            cur.execute("""UPDATE merchant_pipeline_leads SET stage='won', outcome='won', won_date=CURRENT_DATE,
                                  deal_value=%s, currency=COALESCE(%s, currency), updated_at=NOW() WHERE id=%s""",
                        (val, r["quote_currency"], lead["id"]))
            _history(cur, lead["id"], lead["stage"], "won", actor["label"], f"Quotation accepted (R-{r['ref_no']})")
            lead_id = lead["id"]
            try:
                import lead_followups
                lead_followups.on_close(cur, lead["id"])
            except Exception as e:
                print("⚠️ quote_requests won follow-up close:", e)
        conn.commit()
        done = (True, f"R-{r['ref_no']} Won.", lead_id)
    finally:
        cur.close(); conn.close()
    # 22 Dec 2026 (user, mock-up 2N1NNUbnfUHWbrX1tjjrQA): every way the yes comes (the AI read
    # it, online, in the app, a person pressed Won) marks the quote accepted in the business's
    # app and tells the business. No sales orders, no invoices: the business completes it.
    apps = []
    akey = (actor or {}).get("key")
    if akey is not None:          # not when Xero itself said Accepted
        try:
            import xero_link as _X
            ok_x, msg_x = _X.accept_in_xero(tenant_id, request_id, actor)
            if msg_x:
                done = (True, done[1] + " " + msg_x, lead_id)
                apps.append(msg_x)
        except Exception as e:
            print(f"⚠️ mark_won xero accept {request_id}:", e)
    # HubSpot (19 Dec 2026): a quotation PhiXtra put in HubSpot → its deal Closed won there too.
    if akey != "hubspot":
        try:
            import hubspot_link as _H
            msg_h = _H.on_won(tenant_id, request_id, actor)
            if msg_h:
                done = (True, done[1] + msg_h, lead_id)
                apps.append(msg_h.strip())
        except Exception as e:
            print(f"⚠️ mark_won hubspot {request_id}:", e)
    # Business Central: its sales quote can't be marked accepted from outside (read-only
    # status), so the team is asked to do it there. No sales order (22 Dec 2026).
    if akey != "businesscentral":
        try:
            import bc_link as _B
            msg_b = _B.on_won(tenant_id, request_id, actor)
            if msg_b:
                done = (True, done[1] + msg_b, lead_id)
                apps.append(msg_b.strip())
        except Exception as e:
            print(f"⚠️ mark_won business central {request_id}:", e)
    try:
        tell_won(tenant_id, request_id, actor, note, heard, apps)
    except Exception as e:
        print(f"⚠️ mark_won tell the business {request_id}:", e)
    return done


APP_WORDS = {None: "in Xero", "hubspot": "in HubSpot", "businesscentral": "in Business Central",
             "buyer_online": "online"}


def tell_won(tenant_id: int, request_id: int, actor: dict, note: str = "", heard: dict = None, apps: list = None):
    """The customer accepted: app alert + email to the salesperson on the request (or the
    owner when nobody is assigned), as the online acceptance email. Once per request.
    Not sent to the person who pressed Won themselves."""
    import auto_followups as _af
    heard = heard or {}
    r = get(tenant_id, request_id) or {}
    if not r:
        return
    akey = (actor or {}).get("key")
    to = r.get("assigned_key") or "owner"
    if akey and akey not in ("ai", "buyer_online", "hubspot", "businesscentral") and (
            akey == r.get("assigned_key") or (to == "owner" and str(akey).startswith("owner:"))):
        return                     # they pressed Won themselves
    buyer = r.get("buyer_company") or r.get("buyer_name") or "The customer"
    num = r.get("quote_number") or f"R-{r['ref_no']}"
    val = money(r.get("quote_value"), r.get("quote_currency"))
    if akey == "ai":
        v = (heard.get("via") or "").strip()
        v = {"whatsapp": "WhatsApp", "email": "email", "messenger": "Messenger"}.get(v.lower(), v)
        how = f"by {v} reply" if v else "in their reply"
    elif akey in APP_WORDS:
        how = APP_WORDS[akey]
    else:
        how = f"(marked Won by {(actor or {}).get('label') or 'your team'})"
    words = (heard.get("words") or "").strip()
    po = (heard.get("po") or r.get("quote_po") or "").strip()
    if akey == "ai" and words:
        first = f"{buyer} accepted quotation {num} ({val}) {how}: “{words}”"
    else:
        extra = words or (note or "").strip()
        first = f"{buyer} accepted quotation {num} ({val}) {how}." + (f" {extra.rstrip('.')}." if extra else "")
    lines = [first]
    if po and po not in first:
        lines.append(f"Their order number: {po}.")
    lines.append("The deal is marked Won in PhiXtra." + "".join(" " + a.rstrip(".") + "." for a in (apps or []) if a))
    lines.append("Next steps are with your team: create the invoice or follow your own process to complete it.")
    lines.append("If this is wrong, open the request and press Undo.")
    subject = f"Won: {buyer} accepted quotation {num}"
    url = f"{_af.PORTAL}/quotations/requests/{request_id}"
    conn, cur = _db()
    try:
        sent = _af.notify(cur, tenant_id, to, f"won:{request_id}", subject, lines, lead_id=r.get("lead_id"), link=url)
        conn.commit()
    finally:
        cur.close(); conn.close()
    try:
        import quote_approval as _qa
        keys = [r["assigned_key"]] if r.get("assigned_key") else [f"owner:{tenant_id}"]
        _qa._push(tenant_id, keys, f"Won: {buyer} accepted {num}",
                  f"{val} · {how}" + (f" · their order number {po}" if po else ""), url, f"won-{request_id}")
    except Exception as e:
        print(f"⚠️ tell_won app alert {request_id}:", e)
    print(f"   [WON] tenant={tenant_id} R-{r.get('ref_no')} told {to} (email sent: {sent})")


@_logs_moves
def close(tenant_id: int, request_id: int, reason: str, actor: dict) -> tuple:
    """Lost (after a quote: the deal is Lost too) or Not quoted (before one:
    the deal is left as it is, the salesperson decides about the lead)."""
    conn, cur = _db()
    try:
        cur.execute("SELECT id, ref_no, status, lead_id FROM quote_requests WHERE id=%s AND tenant_id=%s FOR UPDATE",
                    (request_id, tenant_id))
        r = cur.fetchone()
        if not r:
            return False, "Request not found."
        if r["status"] in ("won", "lost"):
            return False, f"Already {STATUS_WORDS[r['status']]}."
        quoted = r["status"] == "quote_sent"
        word = "Lost" if quoted else "Not quoted"
        cur.execute("""UPDATE quote_requests SET status='lost', close_reason=%s, closed_at=NOW(), closed_by=%s,
                              updated_at=NOW() WHERE id=%s""", (f"{word}: {reason}"[:300], actor["label"], request_id))
        _event(cur, request_id, f"{word}: {reason}", actor["label"])
        if quoted and r["lead_id"]:
            lead = _lead(cur, tenant_id, r["lead_id"])
            if lead and not lead.get("outcome") and lead.get("is_opportunity"):
                cur.execute("""UPDATE merchant_pipeline_leads SET dropped_at=NOW(), dropped_reason=%s, outcome='lost',
                                      updated_at=NOW() WHERE id=%s""", (reason[:300], lead["id"]))
                _history(cur, lead["id"], lead["stage"], "lost", actor["label"], f"{reason} (R-{r['ref_no']})")
                try:
                    import lead_followups
                    lead_followups.on_close(cur, lead["id"])
                except Exception as e:
                    print("⚠️ quote_requests follow-up close:", e)
        conn.commit()
        done = f"R-{r['ref_no']} closed: {word}."
    finally:
        cur.close(); conn.close()
    if quoted:                 # its HubSpot deal is Closed lost too (23 Dec 2026)
        try:
            import hubspot_link as _H
            done += _H.on_lost(tenant_id, request_id, reason, actor)
        except Exception as e:
            print(f"⚠️ close hubspot {request_id}:", e)
        if (actor or {}).get("label") != "Xero":       # its Xero quote is Declined too (28 Dec 2026)
            try:
                import xero_link as _X
                done += _X.on_lost(tenant_id, request_id, actor)
            except Exception as e:
                print(f"⚠️ close xero {request_id}:", e)
    return True, done


def _apps_back(tenant_id: int, request_id: int, actor: dict) -> str:
    """Undo / Reopen reaches the HubSpot deal and the Xero quote."""
    out = ""
    for mod in ("hubspot_link", "xero_link"):
        try:
            out += __import__(mod).on_back(tenant_id, request_id, actor)
        except Exception as e:
            print(f"⚠️ {mod} back {request_id}:", e)
    return out


def _hold_closed(cur, request_id: int, word: str):
    """What HubSpot or Xero still says ("won" / "lost") must not mark it again."""
    import hubspot_link as _H
    import xero_link as _X
    _H.hold_closed(cur, request_id, word)
    _X.hold_closed(cur, request_id, word)


@_logs_moves
def reopen(tenant_id: int, request_id: int, actor: dict, tz, s: dict) -> tuple:
    """Lost / Not quoted → back where it was. A Lost deal set by this
    request goes back on the Sales Pipeline too."""
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, ref_no, status, lead_id, quote_sent_at, close_reason FROM quote_requests
                        WHERE id=%s AND tenant_id=%s FOR UPDATE""", (request_id, tenant_id))
        r = cur.fetchone()
        if not r or r["status"] != "lost":
            return False, "Only a Lost or Not quoted request can be reopened."
        back = "quote_sent" if r["quote_sent_at"] else "to_quote"
        cur.execute("""UPDATE quote_requests SET status=%s, close_reason=NULL, closed_at=NULL, closed_by=NULL,
                              due_at=CASE WHEN %s='to_quote' THEN %s ELSE due_at END, updated_at=NOW() WHERE id=%s""",
                    (back, back, due_at(datetime.now(tz), s, tz), request_id))
        _event(cur, request_id, f"Reopened (was {r['close_reason'] or 'closed'})", actor["label"])
        if back == "quote_sent" and r["lead_id"]:
            lead = _lead(cur, tenant_id, r["lead_id"])
            if lead and lead.get("outcome") == "lost":
                cur.execute("""UPDATE merchant_pipeline_leads SET dropped_at=NULL, dropped_reason=NULL, outcome=NULL,
                                      updated_at=NOW() WHERE id=%s""", (lead["id"],))
                _history(cur, lead["id"], "lost", lead["stage"], actor["label"], f"Reopened with request R-{r['ref_no']}")
        if back == "quote_sent":
            _hold_closed(cur, request_id, "lost")
        conn.commit()
        done = f"R-{r['ref_no']} reopened: {STATUS_WORDS[back]}."
    finally:
        cur.close(); conn.close()
    return True, done + (_apps_back(tenant_id, request_id, actor) if back == "quote_sent" else "")


# ── money, files ────────────────────────────────────────────────────────────

def money(v, code=None) -> str:
    """'£6,430.00' — quotes keep pennies (staff screens elsewhere round)."""
    if v is None:
        return "—"
    try:
        import selling_currency
        prefix = selling_currency.currency_label((code or "GBP").upper())["prefix"]
    except Exception:
        prefix = (code or "") + " "
    return f"{prefix}{float(v):,.2f}"


def unit_money(v, code=None) -> str:
    """'£0.045' — a unit price keeps every decimal the business set (25 Dec 2026)."""
    if v is None:
        return "—"
    import selling_currency
    return selling_currency.currency_label((code or "GBP").upper())["prefix"] + selling_currency.unit_digits(v)


def _unit_text(v) -> str:
    import selling_currency
    return selling_currency.unit_digits(v).replace(",", "")


def lines_text(r: dict) -> str:
    """Copy lines: one line per product, tab between columns, so it pastes
    into a spreadsheet or reads cleanly in an email."""
    rows = ["Product\tQuantity\tUnit\tList price\tNote"]
    for ln in r.get("lines") or []:
        q = ln.get("qty")
        rows.append("\t".join([ln.get("name") or "", ("%g" % q) if q is not None else "", ln.get("unit") or "",
                               _unit_text(ln["price"]) if ln.get("price") is not None else "", ln.get("note") or ""]))
    return "\n".join(rows)


def lines_xlsx(r: dict, business: str = "") -> bytes:
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = f"R-{r['ref_no']}"[:31]
    bold = Font(bold=True)
    info = [("Request", f"R-{r['ref_no']}"), ("Business", business), ("Buyer", r.get("buyer_company") or ""),
            ("Contact", r.get("buyer_name") or ""), ("Email", r.get("buyer_email") or ""),
            ("Phone", r.get("buyer_phone") or ""), ("Deliver to", r.get("deliver_to") or ""),
            ("Needed by", r["needed_by"].strftime("%d %b %Y") if r.get("needed_by") else ""),
            ("Notes", r.get("notes") or "")]
    def text(row, col, v):
        # Typed / buyer text is never run as a spreadsheet formula.
        c = ws.cell(row=row, column=col, value=v)
        if isinstance(v, str) and v[:1] in ("=", "+", "-", "@"):
            c.data_type = "s"
        return c
    for i, (k, v) in enumerate(info, start=1):
        ws.cell(row=i, column=1, value=k).font = bold
        text(i, 2, v)
    start = len(info) + 2
    head = ["Product", "Quantity", "Unit", f"List price ({r.get('currency') or ''})".replace(" ()", ""),
            "Line total", "Note"]
    fill = PatternFill("solid", fgColor="E8EEF8")
    for c, h in enumerate(head, start=1):
        cell = ws.cell(row=start, column=c, value=h)
        cell.font, cell.fill = bold, fill
    for i, ln in enumerate(r.get("lines") or [], start=start + 1):
        text(i, 1, ln.get("name"))
        ws.cell(row=i, column=2, value=ln.get("qty"))
        text(i, 3, ln.get("unit") or None)
        ws.cell(row=i, column=4, value=ln.get("price"))
        if ln.get("price") is not None and ln.get("qty") is not None:
            ws.cell(row=i, column=5, value=f"=B{i}*D{i}")
        text(i, 6, ln.get("note") or None)
        for c in (4, 5):
            ws.cell(row=i, column=c).number_format = "#,##0.00"
    for col, w in zip("ABCDEF", (44, 11, 12, 16, 14, 40)):
        ws.column_dimensions[col].width = w
    ws.cell(row=1, column=2).alignment = Alignment(horizontal="left")
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# ── requests the AI makes (Phase 2) ─────────────────────────────────────────

AI_ACTOR = {"key": "ai", "label": "AI"}
AI_CHANNEL = {"email": "email", "reply": "email", "whatsapp": "whatsapp", "web": "chat", "messenger": "messenger"}
QUOTE_INTENTS = ("full_rfq", "price_request")
_STOP = {"the", "a", "an", "of", "for", "and", "with", "in", "x", "pcs", "pc", "piece", "pieces", "box", "boxes",
         "case", "cases", "pack", "packs", "unit", "units", "please", "price"}


def _tokens(name: str) -> set:
    """Words that identify a product: "1,400ml" = "1400ml", "cups" = "cup"."""
    text = re.sub(r"(\d),(\d)", r"\1\2", (name or "").lower())
    out = set()
    for t in re.findall(r"[a-z0-9]+", text):
        if len(t) > 3 and t.endswith("s") and not t.endswith("ss") and not t[-2].isdigit():
            t = t[:-1]
        if t not in _STOP:
            out.add(t)
    return out


def match_product(name: str, products: dict):
    """The product on the business's list this line is, or None. Exact name
    first; otherwise clearly the closest by its words (numbers like 12oz
    must agree, so 8oz never becomes 12oz)."""
    low = (name or "").strip().lower()
    for p in products.values():
        if p["name"].strip().lower() == low:
            return p
    want = _tokens(name)
    if not want:
        return None
    scored = []
    for p in products.values():
        have = _tokens(p["name"])
        if not have:
            continue
        nums_w = {t for t in want if any(ch.isdigit() for ch in t)}
        nums_h = {t for t in have if any(ch.isdigit() for ch in t)}
        if nums_w and nums_h and not (nums_w & nums_h):
            continue
        asked = want
        if p.get("options"):       # the words that only say which option don't count against the product
            import store_options as SO
            asked = (want - (_tokens(" ".join(SO.words(p))) - have)) or want
        sc = len(asked & have) / len(asked | have)
        if want <= have:
            sc = max(sc, 0.6)
        scored.append((sc, p))
    scored.sort(key=lambda x: -x[0])
    if not scored or scored[0][0] < 0.5:
        return None
    if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.15:
        return None          # two products just as likely: let the salesperson pick
    return scored[0][1]


# ── products set to Inactive in HubSpot (25 Dec 2026) ───────────────────────
# Your AI Agent tells the customer they aren't available and offers active ones. They never reach a
# request or a quotation, and are never taken for a similar product ("60 mm" is not the 50 mm one).

def unavailable_products(tenant_id: int, lead_id: int = None) -> list:
    """The inactive HubSpot products while HubSpot is where the products come from. One already on this
    buyer's open request (it was active then) is left out: that request stays as it is."""
    import hubspot_link as _H
    conn, cur = _db()
    try:
        if _H.product_prefix(cur, tenant_id) != "hubspot:":
            conn.commit()
            return []
        cur.execute("""SELECT id::text AS id, name, attributes FROM products WHERE tenant_id=%s AND NOT is_active
                          AND source_ref LIKE 'hubspot:%%' AND attributes LIKE '%%"inactive": true%%'""", (tenant_id,))
        rows = cur.fetchall()
        on = {str(ln.get("product_id")) for q in _open_requests(cur, tenant_id, lead_id) for ln in q["lines"]} if rows and lead_id else set()
        conn.commit()
        return [{"name": x["name"], "sku": json.loads(x["attributes"] or "{}").get("hubspot_sku") or ""}
                for x in rows if x["id"] not in on]
    finally:
        cur.close(); conn.close()


def _closeness(name: str, p: dict) -> float:
    """2 = its name or SKU, else 0 to 1 by the words; every number asked for must be in the name."""
    low = (name or "").strip().lower()
    if low and low in (p["name"].strip().lower(), (p.get("sku") or "").strip().lower()):
        return 2.0
    want, have = _tokens(name), _tokens(p["name"])
    if not want or not have:
        return 0.0
    nw, nh = ({t for t in x if any(ch.isdigit() for ch in t)} for x in (want, have))
    if nw and nh and not nw <= nh:
        return 0.0
    return max(len(want & have) / len(want | have), 0.6 if want <= have else 0)


def is_unavailable(name: str, products: dict, off: list) -> bool:
    """What was asked for is an inactive product: it fits one better than every active product."""
    best = max((_closeness(name, p) for p in off), default=0.0)
    return best >= 0.5 and best > max((_closeness(name, p) for p in products.values()), default=0.0)


def lines_from_items(items: list, products: dict) -> list:
    out = []
    for it in items or []:
        p = match_product(it.get("product"), products)
        out.append({**tier_amount(p, it.get("qty")), "product_id": p["id"] if p else None, "name": p["name"] if p else it.get("product"),
                    "qty": it.get("qty"), "unit": (it.get("unit") or "")[:40],
                    "price": list_price(p, it.get("qty")),
                    "note": (it.get("note") or "")[:300]})
        if p and p.get("options"):
            import store_options as SO
            out[-1] = SO.on_request_line(out[-1], p, SO.pick(p, it.get("product"), it.get("note"), chosen=it.get("option")))
        if len(out) >= MAX_LINES:
            break
    return out


# ── the customer changes how many they want (25 Dec 2026) ───────────────────
# Clear: the request and the quotation follow by themselves with the business's prices for the new
# quantity (a draft is updated; a sent quotation gets a new version), then staff approve. Not clear:
# your AI Agent asks the customer. Nothing is sent without approval.

def _open_requests(cur, tenant_id: int, lead_id: int) -> list:
    cur.execute(f"""SELECT {_LIST_COLS}, edited FROM quote_requests WHERE tenant_id=%s AND lead_id=%s
                      AND status IN ('to_quote','quote_sent') ORDER BY id DESC LIMIT 10""", (tenant_id, lead_id))
    return cur.fetchall()


def items_for_lead(tenant_id: int, lead_id: int) -> list:
    """["600 × Flat washer M12"] this buyer has asked prices for, for the AI's reading."""
    if not lead_id or not allowed(tenant_id):
        return []
    ensure_tables()
    import customer_apps
    import hubspot_link
    conn, cur = _db()
    try:
        if not customer_apps.all_apps() and (hubspot_link.product_prefix(cur, tenant_id) or "").rstrip(":") not in customer_apps.APPS:
            return []                            # released for HubSpot first (26 Dec 2026)
        return [f"{('%g × ' % ln['qty']) if ln.get('qty') is not None else ''}{ln.get('name')}"
                for q in _open_requests(cur, tenant_id, lead_id) for ln in q["lines"] if ln.get("fit") != "held"][:60]
    finally:
        cur.close(); conn.close()


def read_qty_changes(tenant_id: int, lead_id: int, r: dict, source_key: str = ""):
    """The reading's quantity changes against what the buyer asked for: {"req", "sure": [..], "unsure": [..]}
    or None. Each: {"i": line numbers, "name", "old", "qty", "words"}. A change already dealt with is left out."""
    if not r.get("qty_changes") or not lead_id or not allowed(tenant_id):
        return None
    conn, cur = _db()
    try:
        reqs = _open_requests(cur, tenant_id, lead_id)
    finally:
        cur.close(); conn.close()
    out, photo = {}, photo_counts(tenant_id, source_key)
    for c in r["qty_changes"]:
        w = " ".join(c["words"].lower().split())
        if any(w == t or (" " in w and w in t) or (" " in t and t in w) for t in photo["words"]):
            continue                          # the photo step already counted these words
        want = c["product"].strip().lower()
        want = re.sub(r"^[\d.,]+(e\+\d+)? × ", "", want)
        hits = [(q, i) for q in reqs for i, ln in enumerate(q["lines"])
                if (ln.get("name") or "").strip().lower() == want and ln.get("fit") != "held"]
        if not hits or want in photo["asking"]:
            continue
        q, i = hits[0]
        ln = q["lines"][i]
        said = f"{c['qty'] or 0:g}|{c['words'].lower()}"[:200]
        if any(x["lines"][n].get("qty_said") == said for x, n in hits) or (c["qty"] is not None and len(hits) == 1 and ln.get("qty") == c["qty"]):
            continue
        at = [i]
        if ln.get("option"):       # Option A and B from a photo are one item
            at = [n for n, x in enumerate(q["lines"]) if x.get("option") and x.get("n") == ln.get("n")]
        o = out.setdefault(q["id"], {"req": q, "sure": [], "unsure": []})
        o["sure" if c["sure"] and len(hits) == 1 else "unsure"].append(
            {"i": at, "name": ln["name"], "old": ln.get("qty"), "qty": c["qty"], "words": c["words"], "said": said})
    return next(iter(out.values()), None)


def _qty_event(tenant_id: int, request_id: int, what: str):
    conn, cur = _db()
    try:
        _event(cur, request_id, what, AI_ACTOR["label"])
        conn.commit()
    finally:
        cur.close(); conn.close()


def apply_qty_changes(tenant_id: int, lead_id: int, channel: str, r: dict, qc: dict, source_key: str = "") -> dict:
    """→ {"changed": n, "asked": .., "done": True when nothing is left to read from this message}."""
    req, products = qc["req"], products_for(tenant_id)
    via = CHANNEL_WORDS.get(AI_CHANNEL.get(channel), channel).lower()
    out = {"id": req["id"], "ref": f"R-{req['ref_no']}", "changed": 0}
    # The same message's own list of products says the same quantities as here.
    now = {c["name"].lower(): (c["qty"] if s else c["old"]) for s, k in ((True, "sure"), (False, "unsure")) for c in qc[k]}
    for it in r.get("items") or []:
        p = match_product(it.get("product"), products)
        n = (p["name"] if p else str(it.get("product") or "")).strip().lower()
        if n in now:
            it["qty"] = now[n]
    sent = req["status"] == "quote_sent"
    lines = [dict(ln) for ln in req["lines"]]
    for c in qc["sure"] + qc["unsure"]:
        for i in c["i"]:
            lines[i]["qty_said"] = c["said"]
    for c in qc["sure"]:
        for i in c["i"]:
            ln = lines[i]
            ln["qty"] = c["qty"]
            if ln.get("mto"):
                import rfq_agent
                rfq_agent.apply_to_lines(tenant_id, [ln], [{"details": ln.get("details") or {}}])
            elif products.get(ln.get("product_id")):
                if products[ln["product_id"]].get("options"):
                    continue              # an option's price is the same for every quantity
                ln["price"] = list_price(products[ln["product_id"]], c["qty"])
                ln.pop("amount", None)
                ln.update(tier_amount(products[ln["product_id"]], c["qty"]))
    conn, cur = _db()
    try:
        cur.execute("""UPDATE quote_requests SET lines=%s, estimate=%s, updated_at=NOW()
                        WHERE id=%s AND tenant_id=%s AND lines=%s""",
                    (psycopg2.extras.Json(lines), estimate(lines), req["id"], tenant_id, psycopg2.extras.Json(req["lines"])))
        if not cur.rowcount:
            conn.rollback()
            raise RuntimeError(f"request {req['id']} changed at the same moment")
        for c in qc["sure"]:
            _event(cur, req["id"], f"The customer changed the quantity ({via}): {c['name']}, "
                                   + (f"{c['old']:g} to " if c["old"] is not None else "") + f"{c['qty']:g}. "
                                   f"Their words: {c['words']}", AI_ACTOR["label"])
        conn.commit()
    finally:
        cur.close(); conn.close()
    if qc["sure"]:
        out["changed"] = len(qc["sure"])
        if sent:       # as any change asked after the quotation: back to To quote, and the salesperson is told
            told = "; ".join(f"{c['name']}: {c['qty']:g}" + (f" instead of {c['old']:g}" if c["old"] is not None else "")
                             for c in qc["sure"])
            on_answer(tenant_id, lead_id, channel, dict(r, quote_answer="change", confidence=1.0,
                      quote_detail=r.get("quote_detail") or told, _request_id=req["id"],
                      _redraft=_made_here(tenant_id, req["id"])), source_key)
            r["quote_answer"] = None
        out["quotation"] = _qty_to_quote(tenant_id, req["id"], [_line_id(lines[i]) for c in qc["sure"] for i in c["i"]])
    for c in qc["unsure"][:1]:
        twin = [x for x in qc["unsure"] if x["words"] == c["words"]]      # "300 instead", of which product?
        n = (f"{c['qty']:g}" + (f" instead of {c['old']:g}" if c["old"] is not None else "")) if c["qty"] and c["qty"] != c["old"] else ""
        try:
            import sfu_engine as _se
            out["asked"] = _se.ask_customer(
                tenant_id, lead_id,
                (f"Just to confirm, which would you like {c['qty']:g} of: " if c["qty"] else
                 "Just to confirm, which quantity would you like to change: ")
                + ", ".join(x["name"] for x in twin[:-1]) + f" or {twin[-1]['name']}?" if len(twin) > 1 else
                f"Just to confirm, {n} of the {c['name']}?" if n else
                f"Just to confirm, how many of the {c['name']} would you like in total?",
                f"how many {' / '.join(x['name'] for x in twin)} do they want? Their words: {c['words']}")
        except Exception as e:
            print(f"⚠️ quantity question {req['id']}:", e)
            out["asked"] = "error"
        ok = out["asked"] in ("asked", "already asking")
        _qty_event(tenant_id, req["id"], f"The customer may want another quantity of {' or '.join(x['name'] for x in twin)} "
                   f"({via}): {c['words'].rstrip('.')}. "
                   + ("Your AI Agent wasn't sure, so it wrote a short question to confirm (Follow-ups › To approve)." if ok else
                      "It isn't clear how many, and your AI Agent has no way to ask them. Please check the conversation."))
        if not ok:
            _answer_alert(tenant_id, req, "qty_unclear", c["words"], via, source_key)
    # Someone edited this request: the rest of the message is only noted, as before; and only
    # products already on it means there is nothing more to read.
    have = {(ln.get("name") or "").strip().lower() for ln in lines}
    names = [(match_product(it.get("product"), products) or {}).get("name") or str(it.get("product") or "") for it in r.get("items") or []]
    out["done"] = not r.get("quote_answer") and not r.get("new_requirement") and all(n.strip().lower() in have for n in names)
    return out


def _made_here(tenant_id: int, request_id: int) -> bool:
    import quote_quotes as _qq
    return _qq.is_on(tenant_id) and bool(_qq.for_request(tenant_id, request_id))


def _qty_to_quote(tenant_id: int, request_id: int, keys: list) -> dict:
    """The quotation follows the request's new quantities, then goes up for approval. Never raises."""
    try:
        import quote_quotes as _qq
        if not _made_here(tenant_id, request_id):
            return {}
        res = _qq.change_quantities(tenant_id, request_id, keys, AUTO_ACTOR)
        if res.get("changed"):
            import quote_ai_send as _qas
            _qas.after_draft(tenant_id, res["qid"], get(tenant_id, request_id))
        return res
    except Exception as e:
        print(f"⚠️ new quantity → quotation request={request_id}:", e)
        try:
            _qty_event(tenant_id, request_id, "Your AI Agent couldn't put the new quantity on the quotation. Please change it there.")
        except Exception:
            pass
        return {"error": str(e)[:100]}


def _options_kept(old: list, new: list) -> tuple:
    """(lines, those whose option the buyer has now chosen or changed). A chat read again without the option
    keeps the option chosen before."""
    out, chosen = [], []
    one = lambda ls, pid: [x for x in ls if x.get("product_id") == pid]   # noqa: E731
    for ln in new:
        pid = ln.get("product_id")
        was = one(old, pid) if pid and (ln.get("option_needed") or ln.get("variant_id")) and len(one(new, pid)) == 1 else []
        if len(was) == 1:
            if ln.get("option_needed") and was[0].get("variant_id"):
                ln = {**{k: v for k, v in ln.items() if k != "option_needed"},
                      **{k: was[0].get(k) for k in ("name", "variant_id", "price")}}
            elif ln.get("variant_id") and ln["variant_id"] != was[0].get("variant_id"):
                chosen.append(ln)
        out.append(ln)
    return out, chosen


def _option_to_quote(tenant_id: int, request_id: int, lines: list):
    """The buyer said which option they want: the draft quotation gets it and goes up for approval again. Never raises."""
    try:
        import quote_quotes as _qq
        if not _made_here(tenant_id, request_id):
            return
        qid = _qq.choose_options(tenant_id, request_id, lines, AUTO_ACTOR)
        if qid:
            import quote_ai_send as _qas
            _qas.after_draft(tenant_id, qid, get(tenant_id, request_id))
    except Exception as e:
        print(f"⚠️ option → quotation request={request_id}:", e)


def _photo_lines_to_quote(tenant_id: int, request_id: int, lines: list, sent: bool):
    """User 22 Dec 2026: items the customer settles later reach the quotation by
    themselves. Still a draft: added to it (the approver sees the whole quote).
    Already sent: your AI Agent makes a new version with them and asks for
    approval; once approved it sends it. Never raises."""
    try:
        import quote_quotes as _qq
        res = _qq.add_photo_lines(tenant_id, request_id, lines, AUTO_ACTOR, new_version=sent)
        if res.get("qid") and res.get("changed"):
            import quote_ai_send as _qas
            q = _qq.get(tenant_id, res["qid"])
            st = ((q.get("data") or {}).get("approval") or {}).get("status")
            if res.get("new_version") or st not in ("asked",):
                _qas.after_draft(tenant_id, res["qid"], get(tenant_id, request_id))
            elif settings(tenant_id).get("draft_in") == "hubspot":
                import hubspot_link as _H        # already waiting for approval: only the HubSpot draft follows
                if _H.active_link(tenant_id):
                    _H.push_quotation(tenant_id, q, get(tenant_id, request_id), _qas.ACTOR, draft=True)
            elif settings(tenant_id).get("draft_in") == "xero":
                import xero_link as _X           # the same for the draft quote in Xero
                if _X.sends_xero_quote(tenant_id):
                    _X.push_draft(tenant_id, q, get(tenant_id, request_id), _qas.ACTOR)
    except Exception as e:
        print(f"⚠️ photo lines → quotation request={request_id}:", e)


def photo_rows(lines_in: list, products: dict) -> list:
    """Request lines from what was settled in a photo set (photo_fit.quote_lines)."""
    lines = []
    for ln in lines_in[:MAX_LINES]:
        p = None if ln.get("free") else match_product(ln.get("product"), products)
        qty = _num(ln.get("qty"), 0, 1e9)
        row = {**tier_amount(p, qty), "product_id": p["id"] if p else None, "name": (p["name"] if p else str(ln.get("product") or ""))[:300],
               "qty": qty, "unit": "",
               "price": list_price(p, qty),
               "note": str(ln.get("note") or "")[:300]}
        if p and p.get("options"):
            import store_options as SO
            row = SO.on_request_line(row, p, SO.pick(p, ln.get("product"), ln.get("based_on") or ln.get("note")))
        # phase 5: the photo facts each line carries (pills, fit check, the quotation's "Based on")
        if ln.get("fit") in FIT_WORDS:
            row["fit"] = ln["fit"]
            for k in ("n", "what", "based_on", "option", "missing", "enquiry_id", "list_line", "line_no"):
                if ln.get(k) not in (None, ""):
                    row[k] = ln[k] if k in ("n", "enquiry_id", "line_no") else str(ln[k])[:300]
            for k in ("qty_before", "qty_add"):
                if _num(ln.get(k), 0, 1e9):
                    row[k] = _num(ln[k], 0, 1e9)
            if ln.get("photos"):
                row["photos"] = [int(x) for x in ln["photos"] if str(x).isdigit()][:10]
            if ln.get("options"):
                row["options"] = [{"id": str(o.get("id") or "")[:80], "name": str(o.get("name") or "")[:300],
                                   "price": str(o.get("price") or "")[:40],
                                   "details": {str(k)[:60]: str(v)[:80] for k, v in (o.get("details") or {}).items()}}
                                  for o in ln["options"] if isinstance(o, dict)]
        lines.append(row)
    return lines


def from_photos(tenant_id: int, lead_id: int, channel: str, lines_in: list, source_key: str,
                previous_keys: list = None):
    """Image to Quotation phase 4 (13 Dec 2026): the items settled from the
    customer's photos become lines of the customer's quote request, each
    with its "Based on" in the note. lines_in: [{product, qty, note, free}];
    previous_keys: the keys of the lines this photo set put in before
    (replaced, not doubled). Returns {"id", "ref", "action", "keys"} or None."""
    if not allowed(tenant_id) or not lines_in:
        return None
    ensure_tables()
    lines = photo_rows(lines_in, products_for(tenant_id))
    key = lambda ln: ln.get("product_id") or (ln.get("name") or "").strip().lower()   # noqa: E731
    gone = set(previous_keys or [])
    keys = [key(ln) for ln in lines]
    conn, cur = _db()
    try:
        cur.execute("SELECT pg_advisory_xact_lock(80301031, %s)", (tenant_id,))
        cur.execute(f"""SELECT {_LIST_COLS}, edited FROM quote_requests WHERE tenant_id=%s
                          AND (source_key=%s OR lead_id=%s) AND status IN ('to_quote','quote_sent')
                        ORDER BY (source_key=%s) DESC, id DESC LIMIT 1""", (tenant_id, source_key, lead_id, source_key))
        act_r = cur.fetchone()
        if act_r:
            ref = f"R-{act_r['ref_no']}"
            sent = act_r["status"] != "to_quote"
            if not sent and act_r["edited"]:
                _event_once(cur, act_r["id"], "The customer settled more items from their photos; not changed, because "
                            "someone edited this request. Check the conversation.", AI_ACTOR["label"])
                conn.commit()
                return {"id": act_r["id"], "ref": ref, "action": "kept", "keys": None}
            new_keys = {key(ln) for ln in lines}
            kept = [ln for ln in act_r["lines"] if not (key(ln) in new_keys and any(_same_item(ln, x) for x in lines))
                    and not (key(ln) in gone and ln.get("fit"))]
            # a quantity the customer changed later is not put back by the photo's own number (25 Dec 2026)
            later = {_line_id(x): x for x in act_r["lines"] if x.get("qty_said")}
            for x in kept:
                x.pop("qty_was", None)
            for ln in lines:
                was = [x for x in act_r["lines"] if _same_item(x, ln) and x.get("fit") in (None, "", "confirmed")]
                if len(was) == 1 and was[0].get("qty") and ln.get("qty") and was[0]["qty"] != ln["qty"]:
                    ln["qty_was"] = was[0]["qty"]        # so the quotation's line follows, unless your team changed it
                if ln.get("qty_before") and was and was[0].get("enquiry_id") != ln.get("enquiry_id"):
                    continue                  # more, or instead of, what was there: already worked out
                if key(ln) in later:
                    ln.update(qty=later[key(ln)]["qty"], qty_said=later[key(ln)]["qty_said"], price=later[key(ln)].get("price"))
                    ln.pop("amount", None)
                    if later[key(ln)].get("amount") is not None:
                        ln["amount"] = later[key(ln)]["amount"]
            merged = (kept + lines)[:MAX_LINES]
            if merged == act_r["lines"]:
                conn.commit()
                return {"id": act_r["id"], "ref": ref, "action": "same", "keys": keys}
            cur.execute("UPDATE quote_requests SET lines=%s, estimate=%s, updated_at=NOW() WHERE id=%s",
                        (psycopg2.extras.Json(merged), estimate(merged), act_r["id"]))
            _event(cur, act_r["id"], f"Updated from the customer's photos: {len(lines)} line(s)", AI_ACTOR["label"])
            conn.commit()
            _photo_lines_to_quote(tenant_id, act_r["id"], merged, sent)
            return {"id": act_r["id"], "ref": ref, "action": "updated", "keys": keys}
        cur.execute("""SELECT customer_name, contact_person, email, phone, whatsapp_number, addr_country,
                              assigned_key, assigned_to FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s""",
                    (lead_id, tenant_id))
        L = cur.fetchone()
        conn.commit()
    finally:
        cur.close(); conn.close()
    if not L:
        return None
    company = L["customer_name"] if L["customer_name"] and not L["customer_name"].startswith("+") and "@" not in L["customer_name"] else None
    phone = ("+" + L["whatsapp_number"].lstrip("+")) if L.get("whatsapp_number") else L.get("phone")
    try:
        import selling_currency
        cur_code = selling_currency.tenant_currency(tenant_id)
    except Exception:
        cur_code = None
    from team_performance import tz_for
    d = {"lead_id": lead_id, "buyer_company": company, "buyer_name": L["contact_person"],
         "buyer_email": L["email"], "buyer_phone": phone, "buyer_country": L["addr_country"],
         "deliver_to": None, "needed_by": None, "notes": "Made from the customer's photos.", "buyer_words": None,
         "lines": lines, "channel": PHOTO_CHANNEL.get(channel, "email"), "assigned_key": L["assigned_key"],
         "assigned_to": L["assigned_to"], "currency": cur_code, "source_key": source_key}
    req = create(tenant_id, d, AI_ACTOR, settings(tenant_id), tz_for(tenant_id))
    if req.get("_existing"):
        return {"id": req["id"], "ref": f"R-{req['ref_no']}", "action": "same", "keys": None}
    print(f"   [QUOTE] tenant={tenant_id} lead={lead_id} → R-{req['ref_no']} ({len(lines)} lines, photos)")
    auto_draft(tenant_id, req["id"])
    return {"id": req["id"], "ref": f"R-{req['ref_no']}", "action": "created", "keys": keys}


PHOTO_CHANNEL = {"whatsapp": "whatsapp", "messenger": "messenger", "email": "email", "webchat": "chat"}
# The fit of a line from the customer's photos (phase 5): pill words + tooltips
FIT_WORDS = {
    "confirmed": ("Confirmed", "p-ok", "Matched from a label in the customer's photo or the customer's own words."),
    "team": ("Team to confirm", "p-warn", "Your AI Agent couldn't tell which product fits. Check the photo and pick the "
                                         "right one in the box above before sending the quotation."),
    "held": ("On hold", "p-grey", "Waiting for the customer to check a detail. It stays off the quotation until they do."),
    "option": ("Option", "p-grey", "The customer couldn't confirm a detail, so both options are quoted. The total counts "
                                   "Option A; Option B is shown as the alternative."),
    "not_found": ("Not found", "p-warn", "Not in your products and services. Decide what to quote, or remove the line."),
}


def team_to_confirm(lines: list) -> list:
    """Lines from the customer's photos still waiting for the team to pick the product."""
    return [ln for ln in lines or [] if ln.get("fit") == "team"]


def photo_pick(tenant_id: int, request_id: int, index: int, option_id, actor: dict, n=None, enquiry_id=None) -> tuple:
    """Fit check (phase 5): the team picks which product fits a line from the
    customer's photos ("This one fits"), or says none of them does. Saved on
    the request and the customer's timeline; the draft quotation follows; your
    AI Agent writes the customer a one-line message to approve
    (Follow-ups › To approve). Returns (ok, message)."""
    conn, cur = _db()
    try:
        cur.execute("SELECT pg_advisory_xact_lock(80301031, %s)", (tenant_id,))
        cur.execute(f"SELECT {_LIST_COLS} FROM quote_requests WHERE id=%s AND tenant_id=%s FOR UPDATE",
                    (request_id, tenant_id))
        r = cur.fetchone()
        if not r or r["status"] != "to_quote":
            return False, "This request can't be changed now."
        lines = [dict(x) for x in r["lines"]]
        if not (0 <= index < len(lines)) or lines[index].get("fit") != "team" \
                or (n is not None and str(lines[index].get("n")) != str(n)) \
                or (enquiry_id is not None and str(lines[index].get("enquiry_id")) != str(enquiry_id)):
            return False, "That item was already checked or the request changed. Refresh the page."
        old = lines[index]
        who = actor.get("label") or "the team"
        n = old.get("n")
        first = (who.split()[0] if who and who not in ("the team",) else "")
        if not first or first.lower() in ("team", "owner", "admin", "the", "staff"):
            first = "our team"
        opt = None
        if option_id:
            opt = next((o for o in old.get("options") or [] if o.get("id") == option_id), None)
            if not opt:
                return False, "That product isn't one of the options."
            p = match_product(opt["name"], products_for(tenant_id))
            based = f"checked by {first} from your photo"
            lines[index] = dict(old, product_id=p["id"] if p else None, name=(p["name"] if p else opt["name"])[:300],
                                price=list_price(p, old.get("qty")), amount=tier_amount(p, old.get("qty")).get("amount"),
                                fit="confirmed", based_on=based, note="Based on: " + based)
            if p and p.get("options"):
                import store_options as SO
                lines[index] = SO.on_request_line(lines[index], p, SO.pick(p, opt["name"], " ".join(
                    str(v) for v in (opt.get("details") or {}).values())))
            lines[index].pop("options", None)
            what = f"Fit checked for item {n} from the photos: {lines[index]['name']}"
        else:
            lines[index] = dict(old, fit="not_found",
                                note=f"None of the options fits (checked by {who}). Not on your list: decide what to quote.")
            lines[index].pop("options", None)
            what = f"Fit checked for item {n} from the photos: none of the options fits"
        cur.execute("UPDATE quote_requests SET lines=%s, estimate=%s, updated_at=NOW() WHERE id=%s",
                    (psycopg2.extras.Json(lines), estimate(lines), request_id))
        _event(cur, request_id, what, who)
        lead = _lead(cur, tenant_id, r["lead_id"]) if r.get("lead_id") else None
        if lead:
            _history(cur, lead["id"], lead.get("stage"), lead.get("stage"), who, f"R-{r['ref_no']}: {what}")
        conn.commit()
    finally:
        cur.close(); conn.close()
    try:        # the photo set remembers the decision, so a later settle keeps it (review fix)
        import photo_intake as _pi
        _pi.fit_decided(tenant_id, old.get("enquiry_id"), n, lines[index] if option_id else None,
                        opt if option_id else None, who)
    except Exception as e:
        print(f"⚠️ photo_pick photo set R{request_id}:", e)
    try:        # the draft quotation, if there is one, gets the same line
        import quote_quotes as _qq
        _qq.replace_line(tenant_id, request_id, old["name"], lines[index])
    except Exception as e:
        print(f"⚠️ photo_pick draft quotation R{request_id}:", e)
    if not option_id:
        return True, "Saved. The line stays on the request as not on your list."
    told = ""
    if lead:
        try:     # A (approved 13 Dec): the customer is told, in a message the team approves
            import sfu_engine as _se
            pr = lines[index].get("price")
            txt = (f"The team checked your photo: item {n} is the {lines[index]['name']}"
                   + (f" ({money(pr, r.get('currency'))})" if pr is not None else "") + ".")
            told = _se.ask_customer(tenant_id, lead["id"], txt, f"the team checked which product fits item {n} of their photos")
        except Exception as e:
            print(f"⚠️ photo_pick message R{request_id}:", e)
    if told == "asked":
        return True, "Saved. Your AI Agent wrote the customer a short message: approve it in Follow-ups › To approve."
    if told == "already asking":
        return True, ("Saved. Your AI Agent already has a message for this customer waiting in Follow-ups › To approve, "
                      "so it didn't write another.")
    return True, ("Saved. Your AI Agent couldn't message the customer about it right now (no open chat or connected "
                  "email for them), so tell them when you send the quotation.")


def _parse_day(v):
    try:
        return datetime.strptime(str(v)[:10], "%Y-%m-%d").date() if v else None
    except ValueError:
        return None


def _photo_convs(source_key: str) -> list:
    """This chat's names in photo_intake."""
    sess = (source_key or "").partition(":")[2] if (source_key or "").startswith("chat:") else ""
    if not sess:
        return []
    if sess.startswith("wa-meta-"):
        return ["wa:" + sess[8:].replace("-", ":", 1)]
    if sess.startswith("fb-"):
        return ["fb:" + sess[3:].replace("-", ":", 1)]
    return ["wc:" + sess]


def photo_counts(tenant_id: int, source_key: str) -> dict:
    """{"words": the messages whose quantity the photo step already counted, "asking": the products your AI Agent is
    asking "more or instead?" about}, so no quantity is counted twice (29 Dec 2026)."""
    out, keys = {"words": [], "asking": set()}, _photo_convs(source_key)
    if not keys:
        return out
    conn, cur = _db()
    try:
        cur.execute("""SELECT fit FROM photo_enquiries WHERE tenant_id=%s AND conv_key = ANY(%s) AND fit IS NOT NULL
                          AND created_at > NOW() - INTERVAL '7 days'""", (tenant_id, keys))
        for r in cur.fetchall():
            for it in (r["fit"] or {}).get("items") or []:
                out["words"] += [" ".join(str(t).lower().split()) for t in it.get("qty_texts") or [] if t]
                if it.get("more_or") and it.get("product"):
                    out["asking"].add(str(it["product"].get("name") or "").strip().lower())
    except Exception as e:
        conn.rollback()
        print(f"⚠️ quote photo counts tenant={tenant_id}:", e)
    finally:
        cur.close(); conn.close()
    return out


def _same_item(a: dict, b: dict) -> bool:
    """The same product, and the same option of it (or one of the two doesn't say which option yet)."""
    if a.get("product_id") or b.get("product_id"):
        return a.get("product_id") == b.get("product_id") and (
            not a.get("variant_id") or not b.get("variant_id") or a["variant_id"] == b["variant_id"])
    return (a.get("name") or "").strip().lower() == (b.get("name") or "").strip().lower()


def _keep_photo_facts(new: list, old: list, asking: set) -> list:
    """Lines read from the words, with what the customer's photos settled: a photo line stays the photo's line (its
    "Based on"), and only its quantity follows the words. Not when the words' number is the part that was added, or
    while your AI Agent is still asking "more or instead?"."""
    out = []
    for ln in new:
        was = next((x for x in old if _same_item(x, ln)), None)
        if was and (was.get("name") or "").strip().lower() in asking:
            out.append(was)
        elif was and was.get("fit") == "confirmed":
            q = ln.get("qty")
            if not q or q == was.get("qty") or q == was.get("qty_add"):
                out.append(was)
            else:
                drop = ("qty_add", "qty_before", "amount")
                out.append({**{k: v for k, v in was.items() if k not in drop},
                            **{k: ln[k] for k in ("qty", "price", "amount") if ln.get(k) is not None}})
        else:
            out.append(ln)
    return out


def photos_open(tenant_id: int, source_key: str) -> bool:
    """Is your AI Agent still asking this customer about photos sent in this chat?"""
    keys = _photo_convs(source_key)
    if not keys:
        return False
    conn, cur = _db()
    try:
        cur.execute("""SELECT 1 FROM photo_enquiries WHERE tenant_id=%s AND conv_key = ANY(%s)
                          AND (status='open' OR fit_status='asking') AND created_at > NOW() - INTERVAL '2 days' LIMIT 1""",
                    (tenant_id, keys))
        return bool(cur.fetchone())
    except Exception as e:
        conn.rollback()
        print(f"⚠️ quote photos open tenant={tenant_id}:", e)
        return False
    finally:
        cur.close(); conn.close()


def from_ai(tenant_id: int, lead_id: int, channel: str, r: dict, source_key: str, buyer_words: str = ""):
    """After the AI read an enquiry: a request for the products the buyer
    asked prices for. Returns {"id", "ref", "action"} or None."""
    if r.get("intent") not in QUOTE_INTENTS or not r.get("items") or not allowed(tenant_id):
        return None
    ensure_tables()
    products = products_for(tenant_id)
    if not products:
        return None     # no product list (e.g. PhiXtra's own plans): the AI takes no quote requests
    off = unavailable_products(tenant_id, lead_id)
    if off:
        r = dict(r, items=[it for it in r["items"] if not is_unavailable(it.get("product"), products, off)])
    # A product that became unavailable, or that the customer already swapped or left out, stays as settled.
    import quote_unavailable
    import quote_questions
    items, kept = quote_unavailable.keep(tenant_id, lead_id, quote_questions.keep_out(tenant_id, lead_id, r["items"]), products,
                                         bool(r.get("new_requirement")), source_key)
    lines = lines_from_items(items, products)
    if any(not ln.get("product_id") for ln in lines) and photos_open(tenant_id, source_key):
        # The questions about the photos come first: "the bolt in the photo" is not a line of its own (29 Dec 2026).
        pairs = [(it, ln) for it, ln in zip(items, lines) if ln.get("product_id")]
        items, lines = [p[0] for p in pairs], [p[1] for p in pairs]
    have = {ln.get("product_id") for ln in lines}
    kept = [dict(ln) for ln in kept if ln["product_id"] not in have]
    if not lines and not kept:
        return None
    # Autonomous RFQ Agent (17 Dec 2026): made-to-order lines carry the details
    # the customer gave and what is still missing; no list price.
    is_rfq = False
    try:
        import rfq_agent
        if rfq_agent.allowed(tenant_id):
            is_rfq = rfq_agent.apply_to_lines(tenant_id, lines, items)
    except Exception as e:
        print("⚠️ rfq lines:", e)
    is_rfq, lines = is_rfq or any(ln.get("mto") for ln in kept), kept + lines
    rfq_summary = (r.get("rfq_summary") or None) if is_rfq else None
    deliver_to = r.get("deliver_to") or r.get("delivery_country")
    needed_by = _parse_day(r.get("needed_by")) or _parse_day(r.get("deadline_date"))
    words = (buyer_words or "").strip() or None
    conn, cur = _db()
    try:
        cur.execute("SELECT pg_advisory_xact_lock(80301031, %s)", (tenant_id,))
        # 1. The same chat read again: the request it already made follows the conversation.
        cur.execute(f"""SELECT {_LIST_COLS}, edited FROM quote_requests WHERE tenant_id=%s AND source_key=%s
                         ORDER BY id DESC LIMIT 1""", (tenant_id, source_key))
        same = cur.fetchone()
        if same and not (source_key or "").startswith("chat:"):
            # An email / reply is read once; reading it again changes nothing.
            conn.commit()
            return {"id": same["id"], "ref": f"R-{same['ref_no']}", "action": "same"}
        if (source_key or "").startswith("chat:") and not (same and same["status"] in ACTIVE):
            # A WhatsApp chat is one conversation per number, forever: a new
            # order comes in the same chat. Lines of this buyer's recently
            # closed requests (from any channel) that the AI still sees in the
            # conversation are left out, so a Won order is never asked again.
            # The same buyer may be on more than one lead (a closed deal, then a new one): by email / number.
            cur.execute("""SELECT x.id FROM merchant_pipeline_leads l JOIN merchant_pipeline_leads x ON x.tenant_id = l.tenant_id
                            WHERE l.id=%s AND l.tenant_id=%s AND (x.id = l.id
                               OR (COALESCE(l.email,'') <> '' AND lower(x.email) = lower(l.email))
                               OR (length(regexp_replace(COALESCE(l.whatsapp_number, l.phone, ''), '\\D', '', 'g')) >= 7 AND
                                   right(regexp_replace(COALESCE(l.whatsapp_number, l.phone, ''), '\\D', '', 'g'), 9) IN
                                   (right(regexp_replace(COALESCE(x.whatsapp_number,''), '\\D', '', 'g'), 9),
                                    right(regexp_replace(COALESCE(x.phone,''), '\\D', '', 'g'), 9))))
                            LIMIT 50""", (lead_id, tenant_id))
            same_buyer = [row["id"] for row in cur.fetchall()] or [lead_id]
            cur.execute("""SELECT id, ref_no, lines FROM quote_requests WHERE tenant_id=%s AND status IN ('won','lost')
                             AND (lead_id = ANY(%s) OR source_key=%s) AND COALESCE(closed_at, updated_at) > NOW() - INTERVAL '30 days'
                            ORDER BY id DESC LIMIT 5""", (tenant_id, same_buyer, source_key))
            closed = cur.fetchall()
            old = {(k, ln.get("qty")) for c in closed for ln in c["lines"]
                   for k in {_line_id(ln), ln.get("product_id") or (ln.get("name") or "").lower()}}
            # another option of the same store product is a new order (26 Dec 2026)
            import store_options as SO
            lines = [ln for ln in lines if (_line_id(ln), ln.get("qty")) not in old and (SO.own_number(ln), ln.get("qty")) not in old]
            if not lines:
                conn.commit()
                c0 = closed[0] if closed else same
                return {"id": c0["id"], "ref": f"R-{c0['ref_no']}", "action": "same"} if c0 else None
            if same and same["status"] in ("won", "lost"):
                same = None
        if same and same["status"] == "to_quote":
            if same["edited"]:
                _event_once(cur, same["id"], "The buyer wrote more in the chat; not changed, because someone edited "
                                             "this request. Check the chat.", AI_ACTOR["label"])
                conn.commit()
                return {"id": same["id"], "ref": f"R-{same['ref_no']}", "action": "kept"}
            import store_options as SO
            lines, chosen = _options_kept(same["lines"], SO.as_saved(lines, same["lines"], products))
            said = {_line_id(x): x["qty_said"] for x in same["lines"] if x.get("qty_said")}
            for ln in lines:
                if _line_id(ln) in said:
                    ln["qty_said"] = said[_line_id(ln)]
            # Items settled from the customer's photos stay, also when this reading of the words leaves them out (29 Dec 2026).
            lines = _keep_photo_facts(lines, same["lines"], photo_counts(tenant_id, source_key)["asking"])
            now_ids = {_line_id(ln) for ln in lines} | {ln.get("product_id") for ln in lines if ln.get("product_id")}
            lines = (lines + [x for x in same["lines"] if x.get("photos") and _line_id(x) not in now_ids
                              and x.get("product_id") not in now_ids])[:MAX_LINES]
            if same["lines"] == lines and (same["deliver_to"] or None) == deliver_to and same["needed_by"] == needed_by:
                conn.commit()
                return {"id": same["id"], "ref": f"R-{same['ref_no']}", "action": "same"}
            was_collecting = bool(same.get("rfq") and same.get("rfq_missing"))
            rfq_now = is_rfq or bool(same.get("rfq"))
            cur.execute("""UPDATE quote_requests SET lines=%s, estimate=%s, deliver_to=COALESCE(%s, deliver_to),
                                  needed_by=COALESCE(%s, needed_by), buyer_words=COALESCE(%s, buyer_words), updated_at=NOW(),
                                  rfq=%s, rfq_summary=COALESCE(%s, rfq_summary), rfq_missing=%s
                            WHERE id=%s""", (psycopg2.extras.Json(lines), estimate(lines), deliver_to, needed_by,
                                             words, rfq_now, rfq_summary,
                                             psycopg2.extras.Json(_rfq_missing(lines)) if rfq_now else None, same["id"]))
            _event_once(cur, same["id"], f"Updated from the chat: {len(lines)} line(s)", AI_ACTOR["label"])
            conn.commit()
            if rfq_now:
                import rfq_agent
                rfq_agent.after_change(tenant_id, same["id"], was_collecting)
            else:      # the draft follows a new quantity too (25 Dec 2026)
                was = {_line_id(x): x.get("qty") for x in same["lines"]}
                for ln in chosen:            # a new option and a new quantity in one go
                    was[_line_id(ln)] = next(x.get("qty") for x in same["lines"] if x.get("product_id") == ln["product_id"])
                keys = [_line_id(ln) for ln in lines if ln.get("qty") and was.get(_line_id(ln)) not in (None, ln["qty"])]
                if keys:
                    _qty_to_quote(tenant_id, same["id"], keys)
                if chosen:
                    _option_to_quote(tenant_id, same["id"], chosen)
            return {"id": same["id"], "ref": f"R-{same['ref_no']}", "action": "updated"}
        # 2. The buyer already has a request in progress.
        cur.execute(f"""SELECT {_LIST_COLS}, edited FROM quote_requests WHERE tenant_id=%s AND lead_id=%s
                          AND status IN ('to_quote','quote_sent') ORDER BY id DESC LIMIT 1""", (tenant_id, lead_id))
        act_r = cur.fetchone()
        if act_r and not r.get("new_requirement"):
            if act_r["status"] == "to_quote":
                # the option they hadn't chosen yet (26 Dec 2026)
                chosen = []
                for x in act_r["lines"]:
                    mine = [ln for ln in lines if ln.get("variant_id") and ln["product_id"] == x.get("product_id")]
                    if x.get("option_needed") and len(mine) == 1 and not act_r["edited"]:
                        x.pop("option_needed")
                        x.update({k: mine[0][k] for k in ("name", "variant_id", "price")})
                        chosen.append(x)
                if chosen:
                    cur.execute("UPDATE quote_requests SET lines=%s, estimate=%s, updated_at=NOW() WHERE id=%s",
                                (psycopg2.extras.Json(act_r["lines"]), estimate(act_r["lines"]), act_r["id"]))
                    _event(cur, act_r["id"], "The buyer chose: " + ", ".join(x["name"] for x in chosen), AI_ACTOR["label"])
                have = {(ln.get("product_id") or ln["name"].lower()) for ln in act_r["lines"]}
                add = [ln for ln in lines if (ln.get("product_id") or ln["name"].lower()) not in have]
                was_collecting = bool(act_r.get("rfq") and act_r.get("rfq_missing"))
                rfq_now = bool(act_r.get("rfq")) or any(ln.get("mto") for ln in add)
                if add:
                    merged = (act_r["lines"] + add)[:MAX_LINES]
                    cur.execute("""UPDATE quote_requests SET lines=%s, estimate=%s, deliver_to=COALESCE(deliver_to, %s),
                                          needed_by=COALESCE(needed_by, %s), updated_at=NOW(),
                                          rfq=%s, rfq_summary=COALESCE(rfq_summary, %s), rfq_missing=%s WHERE id=%s""",
                                (psycopg2.extras.Json(merged), estimate(merged), deliver_to, needed_by,
                                 rfq_now, rfq_summary, psycopg2.extras.Json(_rfq_missing(merged)) if rfq_now else None,
                                 act_r["id"]))
                    _event(cur, act_r["id"], "The buyer asked for more by " + CHANNEL_WORDS.get(AI_CHANNEL.get(channel), channel).lower()
                           + ": " + ", ".join(ln["name"] for ln in add)[:500], AI_ACTOR["label"])
                else:
                    _event_once(cur, act_r["id"], "The buyer wrote again about this request by "
                           + CHANNEL_WORDS.get(AI_CHANNEL.get(channel), channel).lower(), AI_ACTOR["label"])
                conn.commit()
                if add and rfq_now:
                    import rfq_agent
                    rfq_agent.after_change(tenant_id, act_r["id"], was_collecting)
                if chosen:
                    _option_to_quote(tenant_id, act_r["id"], chosen)
                return {"id": act_r["id"], "ref": f"R-{act_r['ref_no']}", "action": "added" if add else "noted"}
            _event_once(cur, act_r["id"], "The buyer wrote again about prices after the quote was sent ("
                   + CHANNEL_WORDS.get(AI_CHANNEL.get(channel), channel).lower() + "). Check the conversation.",
                   AI_ACTOR["label"])
            conn.commit()
            return {"id": act_r["id"], "ref": f"R-{act_r['ref_no']}", "action": "noted"}
        cur.execute("""SELECT customer_name, contact_person, email, phone, whatsapp_number, addr_country,
                              assigned_key, assigned_to FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s""",
                    (lead_id, tenant_id))
        L = cur.fetchone()
        conn.commit()
    finally:
        cur.close(); conn.close()
    if not L:
        return None
    company = L["customer_name"] if L["customer_name"] and not L["customer_name"].startswith("+") and "@" not in L["customer_name"] else None
    phone = ("+" + L["whatsapp_number"].lstrip("+")) if L.get("whatsapp_number") else L.get("phone")
    try:
        import selling_currency
        cur_code = selling_currency.tenant_currency(tenant_id)
    except Exception:
        cur_code = None
    from team_performance import tz_for
    d = {"lead_id": lead_id, "buyer_company": company or r.get("company"), "buyer_name": L["contact_person"] or r.get("contact_person"),
         "buyer_email": L["email"], "buyer_phone": phone, "buyer_country": L["addr_country"],
         "deliver_to": deliver_to, "needed_by": needed_by, "notes": None, "buyer_words": words, "lines": lines,
         "channel": AI_CHANNEL.get(channel, "email"), "assigned_key": L["assigned_key"], "assigned_to": L["assigned_to"],
         "currency": cur_code, "source_key": source_key, "parallel": bool(r.get("new_requirement")),
         "rfq": is_rfq, "rfq_summary": rfq_summary, "rfq_missing": _rfq_missing(lines) if is_rfq else [], "extras": r.get("quote_extras") or None}
    req = create(tenant_id, d, AI_ACTOR, settings(tenant_id), tz_for(tenant_id))
    if req.get("_existing"):
        return {"id": req["id"], "ref": f"R-{req['ref_no']}", "action": "same"}
    print(f"   [QUOTE] tenant={tenant_id} lead={lead_id} → R-{req['ref_no']} ({len(lines)} lines, {channel})"
          + (" RFQ" + (" collecting" if req.get("rfq_missing") else " ready") if is_rfq else ""))
    if not req.get("rfq_missing"):
        auto_draft(tenant_id, req["id"])
    return {"id": req["id"], "ref": f"R-{req['ref_no']}", "action": "created"}


AUTO_ACTOR = {"key": "ai", "label": "Your AI Agent"}


def _rfq_missing(lines: list) -> list:
    try:
        import rfq_agent
        return rfq_agent.rfq_missing(lines)
    except Exception:
        return []


def auto_draft(tenant_id: int, request_id: int, alert: bool = True):
    """Board 14 (9 Dec 2026): your AI Agent prepares the draft quotation as soon
    as the quote is asked for (businesses making quotations "In PhiXtra").
    Prices only from the product list or the customer's last accepted quote;
    a missing price stays empty and blocks sending. Nothing is sent: it waits
    in Follow-ups › To approve. Returns the quotation id or None. Never raises."""
    try:
        import quote_quotes as _qq
        if not _qq.is_on(tenant_id) or _qq.for_request(tenant_id, request_id):
            return None
        req = get(tenant_id, request_id)
        if not req or req["status"] != "to_quote":
            return None
        import customer_sync as CS
        if CS.look(tenant_id, req):
            return None                          # on hold: drafted when the business restores the customer (CS.resume)
        qid = _qq.start(tenant_id, req, AUTO_ACTOR)
        conn, cur = _db()
        try:
            cur.execute("""UPDATE quotations SET data = data || '{"auto_ai": true}'::jsonb WHERE id=%s AND tenant_id=%s""",
                        (qid, tenant_id))
            conn.commit()
        finally:
            cur.close(); conn.close()
        try:
            import quote_ai_draft as _qad
            _qad.prepare(tenant_id, qid, req)
        except Exception as e:
            print(f"⚠️ auto draft prepare {qid}:", e)
        try:
            import quote_ai_send as _qas
            _qas.after_draft(tenant_id, qid, req, alert=alert)
        except Exception as e:
            print(f"⚠️ auto draft approval {qid}:", e)
        return qid
    except Exception as e:
        print(f"⚠️ auto draft request {request_id}:", e)
        return None


# ── after the quote (Phase 3) ───────────────────────────────────────────────

ANSWER_WORDS = {"accept": "accepted the quotation", "change": "asked for a change",
                "decline": "declined the quotation", "question": "asked about the quotation"}
SURE = 0.7      # below this the AI asks a person (Check these) instead of deciding


def context_for_lead(tenant_id: int, lead_id: int):
    """What the AI is told about this buyer's quotation, or None."""
    if not lead_id or not allowed(tenant_id):
        return None
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT ref_no, quote_number, quote_value, quote_currency, quote_valid_until, quote_sent_at, lines
                         FROM quote_requests WHERE tenant_id=%s AND lead_id=%s AND status='quote_sent'
                        ORDER BY quote_sent_at DESC LIMIT 1""", (tenant_id, lead_id))
        q = cur.fetchone()
    finally:
        cur.close(); conn.close()
    if not q:
        return None
    items = ", ".join(f"{('%g ' % ln['qty']) if ln.get('qty') is not None else ''}{ln.get('name')}" for ln in q["lines"][:12])
    return (f"quotation {q['quote_number'] or 'R-%s' % q['ref_no']} for {money(q['quote_value'], q['quote_currency'])}"
            f", sent {q['quote_sent_at'].strftime('%d %b %Y')}"
            + (f", valid until {q['quote_valid_until'].strftime('%d %b %Y')}" if q.get("quote_valid_until") else "")
            + f" ({items})")


def summary_for_lead(tenant_id: int, lead_id: int):
    """The latest quote sent to this buyer, for an AI Agent follow-up (board 10,
    8 Dec 2026): {"words": for the AI Agent, "summary": a short summary built
    only from the quote itself, for the buyer to forward}. None when none."""
    if not lead_id or not allowed(tenant_id):
        return None
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT ref_no, quote_number, quote_value, quote_currency, quote_valid_until, quote_sent_at, lines
                         FROM quote_requests WHERE tenant_id=%s AND lead_id=%s AND status='quote_sent'
                        ORDER BY quote_sent_at DESC LIMIT 1""", (tenant_id, lead_id))
        q = cur.fetchone()
    finally:
        cur.close(); conn.close()
    if not q:
        return None
    lines = [ln for ln in (q["lines"] or []) if ln.get("name")][:12]
    items = [(("%g × " % ln["qty"]) if ln.get("qty") is not None else "") + str(ln["name"]) for ln in lines]
    total = money(q["quote_value"], q["quote_currency"]) if q.get("quote_value") is not None else ""
    valid = q["quote_valid_until"].strftime("%-d %B %Y") if q.get("quote_valid_until") else ""
    parts = [", ".join(items)] if items else []
    if total:
        parts.append(f"{total} total")
    if valid:
        parts.append(f"quote valid until {valid}")
    return {"words": context_for_lead(tenant_id, lead_id) or "", "summary": " · ".join(parts)}


def _active_for_lead(cur, tenant_id, lead_id, status="quote_sent"):
    cur.execute(f"""SELECT {_LIST_COLS} FROM quote_requests WHERE tenant_id=%s AND lead_id=%s AND status=%s
                     ORDER BY id DESC LIMIT 1""", (tenant_id, lead_id, status))
    return cur.fetchone()


def on_answer(tenant_id: int, lead_id: int, channel: str, r: dict, source_key: str = ""):
    """The buyer answered their quotation. Accept → Won, decline → Lost,
    change → back to To quote, question → the salesperson is told. Not
    sure → Check these. Returns {"id", "ref", "action"} or None."""
    ans = r.get("quote_answer")
    if ans not in ANSWER_WORDS or not lead_id or not allowed(tenant_id):
        return None
    conn, cur = _db()
    try:
        q = _active_for_lead(cur, tenant_id, lead_id)
        if q and r.get("_request_id") and q["id"] != r["_request_id"]:     # a quantity change names its own request
            cur.execute(f"SELECT {_LIST_COLS} FROM quote_requests WHERE id=%s AND tenant_id=%s AND status='quote_sent'",
                        (r["_request_id"], tenant_id))
            q = cur.fetchone()
        if not q:
            return None
        lead = _lead(cur, tenant_id, lead_id)
    finally:
        cur.close(); conn.close()
    detail = (r.get("quote_detail") or r.get("reason") or "").strip()[:300]
    by = ANSWER_WORDS[ans]
    via = CHANNEL_WORDS.get(AI_CHANNEL.get(channel), channel).lower()
    conf = r.get("confidence")
    out = {"id": q["id"], "ref": f"R-{q['ref_no']}"}
    sure = conf is not None and conf >= SURE
    # Board 13 (9 Dec 2026): a clear yes moves a quote PhiXtra follows in Xero to
    # Won in PhiXtra only (mark_won never touches Xero for the AI); an unclear
    # one is asked about below. The old "salesperson confirms" step is gone.
    if ans in ("accept", "decline") and not sure:
        # Never Won or Lost on a guess. Board 13 (9 Dec 2026): your AI Agent asks
        # the customer to confirm (a message your team approves), never Check these.
        num = q.get("quote_number") or f"R-{q['ref_no']}"
        try:
            import sfu_engine as _se
            asked = _se.ask_customer(tenant_id, lead_id, f"Just to confirm, shall we go ahead with quote {num}?",
                                     f"did they accept quote {num}? Their words: {detail or 'see the conversation'}")
        except Exception as e:
            print(f"⚠️ quote answer ask {q['id']}:", e)
            asked = "error"
        conn, cur = _db()
        try:
            _event_once(cur, q["id"], f"The customer may have {by} ({via}): {detail}. Your AI Agent wasn't sure, so it "
                                      "wrote a short question to confirm (Follow-ups › To approve).", AI_ACTOR["label"])
            conn.commit()
        finally:
            cur.close(); conn.close()
        return {**out, "action": "asked" if asked in ("asked", "already asking") else "unsure"}
    before = {"status": q["status"], "lead_stage": (lead or {}).get("stage"), "lead_outcome": (lead or {}).get("outcome"),
              "at": datetime.utcnow().isoformat(timespec="seconds"), "answer": ans, "detail": detail, "via": via,
              "po": r.get("quote_po")}
    if ans == "accept":
        note = (f"Their order number {r['quote_po']}" if r.get("quote_po") else "") or detail
        ok, _msg, won_lead = mark_won(tenant_id, q["id"], None, AI_ACTOR, note[:300],
                                      heard={"via": via, "words": detail, "po": r.get("quote_po") or ""})
        if not ok:
            return None
        if won_lead:
            try:
                from portal_routes import _on_lead_won, _stamp_campaign_converted
                _stamp_campaign_converted(won_lead)
                _on_lead_won(tenant_id, won_lead)
            except Exception as e:
                print("⚠️ quote_requests won hooks:", e)
    elif ans == "decline":
        ok, _msg = close(tenant_id, q["id"], ("Declined: " + detail) if detail else "Declined by the buyer", AI_ACTOR)
        if not ok:
            return None
    conn, cur = _db()
    try:
        if ans == "change":
            from team_performance import tz_for
            tz = tz_for(tenant_id)
            line = f"Change asked {datetime.now(tz).strftime('%d %b')} ({via}): {detail or 'see the conversation'}"
            cur.execute("""UPDATE quote_requests SET status='to_quote', due_at=%s, updated_at=NOW(),
                                  notes=CASE WHEN notes IS NULL OR notes='' THEN %s ELSE notes || E'\n' || %s END
                            WHERE id=%s AND status='quote_sent'""",
                        (due_at(datetime.now(tz), settings(tenant_id), tz), line, line, q["id"]))
            if not cur.rowcount:
                conn.rollback()
                return None
            _event(cur, q["id"], f"The buyer asked for a change ({via}): {detail}. Back to To quote.", AI_ACTOR["label"])
        elif ans == "question":
            _event_once(cur, q["id"], f"The buyer asked about the quotation ({via}): {detail}", AI_ACTOR["label"])
        else:
            _event(cur, q["id"], f"Read by the AI: the buyer {by} ({via})" + (f": {detail}" if detail else "")
                   + ". Undo on this page if that's wrong.", AI_ACTOR["label"])
        if ans != "question":
            cur.execute("UPDATE quote_requests SET ai_answer=%s WHERE id=%s", (psycopg2.extras.Json(before), q["id"]))
        conn.commit()
    finally:
        cur.close(); conn.close()
    _answer_alert(tenant_id, q, "change_drafted" if ans == "change" and r.get("_redraft") else ans, detail, via, source_key,
                  po=r.get("quote_po"))
    return {**out, "action": ans}


def _answer_alert(tenant_id, q, ans, detail, via, source_key, po=None):
    import auto_followups as _af
    import hashlib
    buyer = q.get("buyer_company") or q.get("buyer_name") or "The buyer"
    val = money(q.get("quote_value"), q.get("quote_currency"))
    num = q.get("quote_number") or f"R-{q['ref_no']}"
    subject, lines = {
        "accept": (f"Won: {buyer} accepted {num}",
                   [f"{buyer} accepted quotation {num} ({val}) by {via}." + (f" Their order number: {po}." if po else ""),
                    "The deal is marked Won. Raise the order in your own software as usual.",
                    "If the AI got this wrong, open the request and press Undo."]),
        "decline": (f"Lost: {buyer} declined {num}",
                    [f"{buyer} declined quotation {num} ({val}) by {via}: {detail or 'no reason given'}.",
                     "The deal is marked Lost and its follow-ups have stopped.",
                     "If the AI got this wrong, open the request and press Undo."]),
        "change": (f"{buyer} wants a change to {num}",
                   [f"{buyer} asked for a change to quotation {num} by {via}: {detail or 'see the conversation'}.",
                    "The request is back in To quote. Send a new quotation, then click Quote sent."]),
        "change_drafted": (f"{buyer} wants a change to {num}",
                           [f"{buyer} asked for a change to quotation {num} by {via}: {detail or 'see the conversation'}.",
                            "Your AI Agent is putting the new quantity on a new version of the quotation. Check it and approve it.",
                            "If they asked for anything else too, change it there before you approve."]),
        "qty_unclear": (f"{buyer} may want another quantity",
                        [f"{buyer} wrote by {via}: {detail}.",
                         "It isn't clear how many they want, and your AI Agent has no way to ask them. Please check the conversation."]),
        "question": (f"{buyer} asked about {num}",
                     [f"{buyer} asked about quotation {num} by {via}: {detail or 'see the conversation'}.",
                      "The AI doesn't discuss prices or terms: please reply to them."]),
        "confirm": (f"{buyer} said yes to {num}: please confirm",
                    [f"{buyer} replied about quotation {num} ({val}) by {via}: {detail or 'see the conversation'}."
                     + (f" Their order number: {po}." if po else ""),
                     "Nothing is marked yet. Open the request and press Confirm: the quote becomes Accepted in Xero "
                     "and the deal Won."]),
        "unsure": (f"Check this: {buyer} replied about {num}",
                   [f"{buyer} replied about quotation {num} by {via}: {detail or 'see the conversation'}.",
                    "The AI wasn't sure whether they accepted or declined, so nothing was changed.",
                    "It's in Leads › Check these."]),
    }[ans]
    key = hashlib.sha1(f"{source_key}|{ans}|{detail}".encode()).hexdigest()[:12]
    conn, cur = _db()
    try:
        _af.notify(cur, tenant_id, q.get("assigned_key") or "owner", f"quote_ans:{q['id']}:{key}", subject, lines,
                   lead_id=q.get("lead_id"), link=f"{_af.PORTAL}/quotations/requests/{q['id']}")
        conn.commit()
    except Exception as e:
        print(f"⚠️ quote_requests answer alert {q['id']}:", e)
    finally:
        cur.close(); conn.close()


@_logs_moves
def undo_ai(tenant_id: int, request_id: int, actor: dict) -> tuple:
    """Put the request (and its deal) back as they were before the AI read the answer."""
    conn, cur = _db()
    try:
        cur.execute(f"SELECT {_LIST_COLS} FROM quote_requests WHERE id=%s AND tenant_id=%s FOR UPDATE",
                    (request_id, tenant_id))
        q = cur.fetchone()
        a = (q or {}).get("ai_answer") or {}
        if not q or not a or a.get("undone"):
            return False, "Nothing to undo."
        if a["answer"] == "accept" and q["status"] != "won" or a["answer"] == "decline" and q["status"] != "lost" \
                or a["answer"] == "change" and q["status"] != "to_quote":
            return False, "Someone has changed this request since, so there's nothing to undo."
        cur.execute("""UPDATE quote_requests SET status='quote_sent', closed_at=NULL, closed_by=NULL, close_reason=NULL,
                              ai_answer = ai_answer || '{"undone": true}'::jsonb, updated_at=NOW() WHERE id=%s""",
                    (request_id,))
        if q.get("lead_id") and a["answer"] in ("accept", "decline"):
            lead = _lead(cur, tenant_id, q["lead_id"])
            if lead and lead.get("outcome") in ("won", "lost"):
                cur.execute("""UPDATE merchant_pipeline_leads SET outcome=%s, stage=%s, won_date=NULL, dropped_at=NULL,
                                      dropped_reason=NULL, updated_at=NOW() WHERE id=%s""",
                            (a.get("lead_outcome"), a.get("lead_stage") or "proposal_sent", lead["id"]))
                note = f"Undo: the AI had marked this {lead['outcome'].capitalize()} (R-{q['ref_no']})"
                if lead["outcome"] == "lost":
                    _history(cur, lead["id"], "lost", a.get("lead_stage") or "proposal_sent", actor["label"], note)
                else:
                    # Undoing a Won is not a new quote: history only, no Team performance count.
                    cur.execute("""INSERT INTO merchant_pipeline_stage_history (lead_id, from_stage, to_stage, changed_by, notes)
                                   VALUES (%s,'won',%s,%s,%s)""", (lead["id"], a.get("lead_stage") or "proposal_sent",
                                                                  actor["label"][:200], note))
        if a.get("via") == "team":
            _event(cur, request_id, "Undo: it was marked accepted by your team. Back to Sent.", actor["label"])
        elif a.get("via") == "online":
            _event(cur, request_id, f"Undo: the buyer's online answer ({ANSWER_WORDS[a['answer']]}) was undone. "
                                    "Back to Quote sent.", actor["label"])
        else:
            _event(cur, request_id, f"Undo: the AI's reading ({ANSWER_WORDS[a['answer']]}) was wrong. Back to Quote sent.",
                   actor["label"])
        closed = {"accept": "won", "decline": "lost"}.get(a["answer"])
        if closed:             # HubSpot still says so: it must not mark it again (23 Dec 2026)
            _hold_closed(cur, request_id, closed)
        conn.commit()
        done = f"Undone: R-{q['ref_no']} is back to Quote sent."
    finally:
        cur.close(); conn.close()
    return True, done + (_apps_back(tenant_id, request_id, actor) if closed else "")


def extend(tenant_id: int, request_id: int, new_date, actor: dict) -> tuple:
    conn, cur = _db()
    try:
        cur.execute("""UPDATE quote_requests SET quote_valid_until=%s, updated_at=NOW()
                        WHERE id=%s AND tenant_id=%s AND status='quote_sent' RETURNING ref_no""",
                    (new_date, request_id, tenant_id))
        r = cur.fetchone()
        if not r:
            return False, "Only a quote with the buyer can be extended."
        _event(cur, request_id, f"Valid until changed to {new_date.strftime('%d %b %Y')}", actor["label"])
        conn.commit()
        return True, f"R-{r['ref_no']} now valid until {new_date.strftime('%d %b %Y')}. Tell the buyer."
    finally:
        cur.close(); conn.close()


def _seq_exists(tenant_id, seq_id) -> bool:
    conn, cur = _db()
    try:
        cur.execute("SELECT 1 FROM email_sequences WHERE id=%s AND tenant_id=%s", (seq_id, tenant_id))
        return bool(cur.fetchone())
    finally:
        cur.close(); conn.close()


def _expiry_once():
    """Before a quote expires: remind the salesperson, on the business's own
    number of days (its "quote is about to run out" follow-up rule; 3 for a
    new business, never hard-coded, 2026-11-10). When that rule is switched
    on, the rule does the reminding or the follow-up instead, so nobody gets
    it twice. On the day after: ask them to extend it or close it as Lost
    (PhiXtra never extends a price by itself)."""
    import auto_followups as _af
    import quote_reminders as _QM      # 26 Dec 2026: Follow-up settings hold the switch and the days
    import stage_followups as _SF
    from team_performance import tz_for
    _QM.ensure_tables()
    conn, cur = _db()
    try:
        # Only quotes due a message today: expired in the last week, or about
        # the business's own number of days from expiry (±1 for time zones;
        # the exact day is checked below in the business's zone).
        cur.execute(f"""SELECT {_LIST_COLS} FROM quote_requests q WHERE q.status='quote_sent' AND q.quote_valid_until IS NOT NULL
                          AND (q.quote_valid_until BETWEEN CURRENT_DATE - 8 AND CURRENT_DATE
                               OR abs((q.quote_valid_until - CURRENT_DATE) - COALESCE(
                                    (SELECT (m.data->>'warn_days')::int FROM quote_reminders m WHERE m.tenant_id=q.tenant_id),
                                    (SELECT r.days FROM followup_rules r WHERE r.tenant_id=q.tenant_id
                                        AND r.trigger='quote_expiring' ORDER BY r.enabled DESC, r.position, r.id LIMIT 1),
                                    3)) <= 1)
                        ORDER BY q.quote_valid_until, q.id LIMIT 5000""")
        rows = cur.fetchall()
    finally:
        cur.close(); conn.close()
    before = {}   # tenant_id → (days, rule switched on AND able to act)
    def _before(tid):
        if tid not in before:
            r = _af.quote_rule(tid, "quote_expiring")
            # The rules only run for a business without follow-up settings of its own (run_rules).
            works = bool(r and r.get("enabled")) and not _SF.settings(tid)["saved"]
            if works and r.get("do_what") != "remind":
                works = bool(r.get("sequence_id")) and _seq_exists(tid, r["sequence_id"])
            s = _QM.settings(tid)
            before[tid] = (s["warn_days"] if s["warn_on"] else -1, works)
        return before[tid]

    def _rule_covers(q):
        """The rule only acts on quotes with an open deal; others still get the email."""
        if not q.get("lead_id"):
            return False
        c2, k2 = _db()
        try:
            k2.execute(f"""SELECT 1 FROM merchant_pipeline_leads l JOIN tenants tn ON tn.id=l.tenant_id
                            WHERE l.id=%s AND l.tenant_id=%s AND NOT COALESCE(tn.is_training, FALSE)
                              AND {_af._open_deal_sql()}""", (q["lead_id"], q["tenant_id"]))
            return bool(k2.fetchone())
        finally:
            k2.close(); c2.close()

    for q in rows:
        try:
            if not allowed(q["tenant_id"]):
                continue
            today = datetime.now(tz_for(q["tenant_id"])).date()
            left = (q["quote_valid_until"] - today).days
            days_before, rule_on = _before(q["tenant_id"])
            buyer = q.get("buyer_company") or q.get("buyer_name") or "the buyer"
            num = q.get("quote_number") or f"R-{q['ref_no']}"
            link = f"{_af.PORTAL}/quotations/requests/{q['id']}"
            vu = q["quote_valid_until"]
            if left == days_before and left >= 0 and not (rule_on and _rule_covers(q)):
                ref = f"quote_exp2:{q['id']}:{vu}"
                subj = (f"{num} for {buyer} expires today" if left == 0 else
                        f"{num} for {buyer} expires in {left} day{'s' if left != 1 else ''}")
                lines = [f"Your quotation {num} to {buyer} ({money(q['quote_value'], q['quote_currency'])}) is valid until "
                         f"{vu.strftime('%A %d %B')}, with no answer yet.", "A call now often decides it."]
            elif left < 0:
                ref, subj = f"quote_expired:{q['id']}:{vu}", f"{num} for {buyer} has expired: extend or close?"
                lines = [f"Your quotation {num} to {buyer} expired on {vu.strftime('%d %B')} with no answer.",
                         "Open the request to extend it or close it as Lost. PhiXtra never extends a price by itself."]
            else:
                continue
            conn, cur = _db()
            try:
                if _af.notify(cur, q["tenant_id"], q.get("assigned_key") or "owner", ref, subj, lines,
                              lead_id=q.get("lead_id"), link=link) and left < 0:
                    _event_once(cur, q["id"], f"Expired on {vu.strftime('%d %b %Y')}: the salesperson was asked to extend "
                                         "or close it", "PhiXtra")
                conn.commit()
            finally:
                cur.close(); conn.close()
        except Exception as e:
            print(f"⚠️ quote_requests expiry {q['id']}:", e)


# ── alerts ──────────────────────────────────────────────────────────────────

def _alert(tenant_id: int, r: dict, kind: str) -> bool:
    import auto_followups as _af
    who_buyer = r.get("buyer_company") or r.get("buyer_name") or "A buyer"
    link = f"{_af.PORTAL}/rfq-agent/requests/{r['id']}"
    n = len(r.get("lines") or [])
    if kind == "new":
        ref_key, who = f"quote_new:{r['id']}", (r.get("assigned_key") or "owner")
        subject = f"Quote request R-{r['ref_no']} for you: {who_buyer}"
        lines = [f"{who_buyer} asked for a quotation: {n} product{'s' if n != 1 else ''}"
                 + (f", by {CHANNEL_WORDS.get(r.get('channel'), r.get('channel')).lower()}." if r.get("channel") != "manual" else "."),
                 # Core flow (22 Dec 2026): no manual quoting any more.
                 "Your AI Agent drafts the quotation. Once someone who can approve quotations approves it, "
                 "your AI Agent sends it to the buyer straight away."]
    elif kind == "rfq_ready":
        ref_key, who = f"quote_new:{r['id']}", (r.get("assigned_key") or "owner")
        _priced = bool(r.get("lines")) and all(ln.get("price_by") == "rules" for ln in r.get("lines") or [] if ln.get("mto"))
        subject = (f"RFQ R-{r['ref_no']} priced from your order sizes and extras, ready for approval: {who_buyer}" if _priced
                   else f"RFQ R-{r['ref_no']} ready for your price: {who_buyer}")
        lines = [f"Your AI Agent collected every detail {who_buyer} must give"
                 + (f" for {r['rfq_summary']}" if r.get("rfq_summary") else "") + ".",
                 ("The draft quotation is priced from your order sizes and extras. A manager approves it before it is sent."
                  if _priced else "Open the draft quotation, type the price, and a manager approves it before it is sent.")]
    conn, cur = _db()
    try:
        _af.notify(cur, tenant_id, who, ref_key, subject, lines, lead_id=r.get("lead_id"), link=link)
        conn.commit()
        return True
    except Exception as e:
        print(f"⚠️ quote_requests alert {kind} {r.get('id')}:", e)
        return False
    finally:
        cur.close(); conn.close()


def _loop():
    time.sleep(60)
    while True:
        lock_conn = None
        try:
            ensure_tables()
            lock_conn = get_db_connection()
            lock_conn.autocommit = True
            lc = lock_conn.cursor()
            lc.execute("SELECT pg_try_advisory_lock(80301032)")
            if lc.fetchone()[0]:
                try:
                    _expiry_once()
                finally:
                    lc.execute("SELECT pg_advisory_unlock(80301032)")
        except Exception as e:
            print("⚠️ quote_requests loop:", e)
        finally:
            if lock_conn:
                try:
                    lock_conn.close()
                except Exception:
                    pass
        time.sleep(120)


def start():
    if not getattr(threading, "_phixtra_quote_requests_started", False):
        threading._phixtra_quote_requests_started = True  # type: ignore[attr-defined]
        threading.Thread(target=_loop, daemon=True).start()


# ── Quotations › Overview (2026-11-10) ─────────────────────────────────────
# One page for owners and managers. Every business, every website platform
# (or none). Period figures use [since, until); "now" figures (pipeline,
# needs attention, buyers waiting) are never period-bound.

# What the AI writes in a request's history when the buyer answers a sent
# quotation (see read_answer): "asked about" and "may have" need a person.
_REPLY_EVENTS = ("The buyer asked about the quotation%", "The buyer may have%")






def to_regclass_ok(cur, name: str) -> bool:
    cur.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (name,))
    return bool(cur.fetchone()["ok"])




# ── One Sales Pipeline (2026-11-10) ─────────────────────────────────────────
# After a quotation is sent the deal is followed on the Sales Pipeline. Each
# deal gets one quote status from its latest quote request.
DEAL_QUOTE_STATUSES = [
    ("none", "No quotation"), ("to_quote", "To quote"), ("approval", "Waiting for approval"),
    ("sent_unopened", "Sent, not opened"), ("sent_opened", "Sent, opened"), ("replied", "Customer replied"),
    ("expired", "Expired"), ("accepted", "Accepted"), ("declined", "Declined"),
]
DEAL_QUOTE_WORDS = dict(DEAL_QUOTE_STATUSES)
# colour group for the badge: q (blue) a (amber) s (purple) w (green) l (red)
DEAL_QUOTE_TONE = {"to_quote": "q", "approval": "a", "sent_unopened": "s", "sent_opened": "s",
                   "replied": "a", "expired": "l", "accepted": "w", "declined": "l"}


def sync_for_lead(lead_id: int):
    """Right after a deal is marked Won or Lost on the Sales Pipeline: close its
    sent quotation the same way (the page-load sync below catches the rest)."""
    try:
        conn, cur = _db()
    except Exception:
        return
    try:
        cur.execute("SELECT tenant_id FROM merchant_pipeline_leads WHERE id=%s AND outcome IN ('won','lost')", (lead_id,))
        r = cur.fetchone()
    finally:
        cur.close(); conn.close()
    if r:
        sync_from_deals(r["tenant_id"])


def deal_quotes(tenant_id: int, lead_ids=None, today=None) -> dict:
    """{lead_id: {...}} for deals with a quote request: the LATEST request per
    deal, its status key/word/tone (DEAL_QUOTE_STATUSES), quotation number,
    value, valid until, opens, who approval was asked of. lead_ids=None = all."""
    if not allowed(tenant_id):
        return {}
    ensure_tables()
    today = today or date.today()
    conn, cur = _db()
    try:
        cur.execute(f"""SELECT DISTINCT ON (r.lead_id) r.lead_id, r.id, r.ref_no, r.status, r.quote_number,
                               r.quote_value, r.quote_currency, r.quote_valid_until, r.quote_sent_at, r.due_at,
                               r.close_reason, r.closed_at, r.lines, r.created_at
                          FROM quote_requests r
                         WHERE r.tenant_id=%s AND r.lead_id IS NOT NULL
                           {"AND r.lead_id = ANY(%s)" if lead_ids is not None else ""}
                         ORDER BY r.lead_id, r.id DESC""",
                    [tenant_id] + ([list(lead_ids)] if lead_ids is not None else []))
        rows = cur.fetchall()
        if not rows:
            return {}
        ids = [r["id"] for r in rows]
        asked = {}
        if to_regclass_ok(cur, "quotations"):
            cur.execute("""SELECT DISTINCT ON (request_id) request_id, number, version, status, data->'approval' AS a
                             FROM quotations WHERE tenant_id=%s AND request_id = ANY(%s)
                            ORDER BY request_id, version DESC, id DESC""", (tenant_id, ids))
            for q in cur.fetchall():
                a = q["a"] or {}
                if q["status"] == "draft" and a.get("status") == "asked":
                    asked[q["request_id"]] = {"number": q["number"] + (f" v{q['version']}" if (q["version"] or 1) > 1 else ""),
                                              "asked_at": a.get("asked_at"),
                                              "to": ", ".join(w.get("label", "") for w in (a.get("approvers") or [])[:2])}
        cur.execute("""SELECT DISTINCT r.id FROM quote_requests r JOIN quote_request_events e ON e.request_id=r.id
                        WHERE r.id = ANY(%s) AND r.status='quote_sent' AND e.by_label IN (%s, 'Buyer (online)')
                          AND (e.what LIKE %s OR e.what LIKE %s)
                          AND e.created_at >= COALESCE(r.quote_sent_at, r.created_at)""",
                    (ids, AI_ACTOR["label"], *_REPLY_EVENTS))
        replied = {r["id"] for r in cur.fetchall()}
    finally:
        cur.close(); conn.close()
    try:
        import quote_online as _qon
        opens = _qon.opens_for(tenant_id, ids)
    except Exception:
        opens = {}
    out = {}
    for r in rows:
        o = opens.get(r["id"]) or {}
        if r["status"] == "to_quote":
            key = "approval" if r["id"] in asked else "to_quote"
        elif r["status"] == "quote_sent":
            if r["quote_valid_until"] and r["quote_valid_until"] < today:
                key = "expired"
            elif r["id"] in replied:
                key = "replied"
            elif o.get("open_count"):
                key = "sent_opened"
            else:
                key = "sent_unopened"
        elif r["status"] == "won":
            key = "accepted"
        else:
            key = "declined" if r["quote_sent_at"] else "none"
        out[r["lead_id"]] = {**r, "key": key, "word": DEAL_QUOTE_WORDS[key], "tone": DEAL_QUOTE_TONE.get(key, ""),
                             "ref": f"R-{r['ref_no']}", "open_count": o.get("open_count") or 0,
                             "last_opened_at": o.get("last_opened_at"), "asked": asked.get(r["id"]),
                             "n_lines": len(r["lines"] or [])}
    return out


def deal_quote_tiles(tenant_id: int, since, scope_key: str = None, today=None) -> dict:
    """Four figures for the top of the Sales Pipeline."""
    today = today or date.today()
    conn, cur = _db()
    try:
        cur.execute("""SELECT
              COUNT(*) FILTER (WHERE quote_sent_at >= %s) AS sent_month,
              COUNT(*) FILTER (WHERE status='quote_sent') AS waiting_n,
              COALESCE(SUM(fx_to_selling(quote_value, quote_currency, tenant_id)) FILTER (WHERE status='quote_sent'), 0) AS waiting_v,
              COUNT(*) FILTER (WHERE status='won' AND closed_at >= %s) AS won_month,
              COUNT(*) FILTER (WHERE status='lost' AND quote_sent_at IS NOT NULL AND closed_at >= %s) AS lost_month
            FROM quote_requests WHERE tenant_id=%s AND (%s::text IS NULL OR assigned_key=%s)""",
                    (since, since, since, tenant_id, scope_key, scope_key))
        t = dict(cur.fetchone() or {})
    finally:
        cur.close(); conn.close()
    closed = (t.get("won_month") or 0) + (t.get("lost_month") or 0)
    t["win_rate"] = round(100 * t["won_month"] / closed) if closed else None
    t["waiting_v"] = float(t.get("waiting_v") or 0)
    dq = deal_quotes(tenant_id, today=today)
    t["opened_no_reply"] = sum(1 for v in dq.values() if v["key"] == "sent_opened")
    return t
