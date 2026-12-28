"""
customer_sync.py: customer details come from the connected app (26 Dec 2026, approved mock-up
"Customers from your apps", HubSpot, Xero, QuickBooks, Sage and Business Central).

  1. A customer who contacted the business through PhiXtra and is also in the connected app: their
     details come from the app, are read-only in PhiXtra (a database trigger keeps them, whatever
     page or job tries to change them) and change when they change there. PhiXtra never changes
     them in the app. The WhatsApp number, labels and notes stay PhiXtra's own.
  2. Removed in the app: labelled with the app's own word; messages and quotations are kept.
  3. Deleted and back: a new customer again, added to the app again only when a quotation is drafted.
  4. Archived, inactive or blocked and asking for a quotation: the quotation is on hold and the
     business gets an email, until it restores the customer in its own app. PhiXtra never does.

The readers for each app are in customer_apps.py. Excel and Google Sheets hold products only.
"""
import hashlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import psycopg2
import psycopg2.extras

import customer_apps as A
from customer_apps import NAMES, digits
from db import get_db_connection

ACTOR = "Your AI Agent"
STATE_WORD = {"deleted": "Deleted", "archived": "Archived", "inactive": "Inactive", "blocked": "Blocked"}
RESTORE = {"archived": ("restore them", "Restored"), "inactive": ("make them active", "Made active"),
           "blocked": ("unblock them", "Unblocked"), "deleted": ("", "Restored")}
HOLD = ("archived", "inactive", "blocked")
FIELD_WORD = {"company": "Company name", "person": "Contact person", "phone": "Phone number", "email": "Email",
              "address": "Address", "category": "Business category", "employees": "Employees"}
ADDR = ("addr_street", "addr_city", "addr_state", "addr_country", "addr_postcode")
LOCK_LOOP, LOCK_ONE, LOCK_DDL, LOCK_ROUND = 80301070, 80301071, 80301072, 80301073
TICK, POLL, FULL, FULL_SLOW = 30, timedelta(minutes=5), timedelta(hours=1), timedelta(hours=6)
XERO_POLL, XERO_FULL = timedelta(minutes=10), timedelta(hours=24)   # Xero's free plan: 1,000 requests a day (28 Dec 2026)
_ready = False


def _now():
    return datetime.now(timezone.utc)


def _db():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


DDL = """
CREATE TABLE IF NOT EXISTS app_customers (
    contact_id     INTEGER PRIMARY KEY REFERENCES wa_contacts(id) ON DELETE CASCADE,
    tenant_id      INTEGER NOT NULL,
    provider       VARCHAR(20) NOT NULL,
    account_id     VARCHAR(100) NOT NULL,
    ext_id         VARCHAR(100) NOT NULL,
    company_ext_id VARCHAR(100),
    state          VARCHAR(20) NOT NULL DEFAULT 'active',
    connected      BOOLEAN NOT NULL DEFAULT TRUE,
    fields         TEXT[] NOT NULL DEFAULT '{}',
    data           JSONB NOT NULL DEFAULT '{}'::jsonb,
    url            TEXT,
    changed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    state_at       TIMESTAMPTZ NOT NULL DEFAULT NOW());
CREATE INDEX IF NOT EXISTS app_customers_ext ON app_customers (tenant_id, provider, ext_id);
CREATE TABLE IF NOT EXISTS app_customer_checks (
    contact_id INTEGER PRIMARY KEY REFERENCES wa_contacts(id) ON DELETE CASCADE,
    tenant_id  INTEGER NOT NULL, key VARCHAR(80) NOT NULL, checked_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
CREATE TABLE IF NOT EXISTS app_customer_sync (
    tenant_id INTEGER NOT NULL, provider VARCHAR(20) NOT NULL, account_id VARCHAR(100) NOT NULL,
    since TIMESTAMPTZ, full_at TIMESTAMPTZ, error TEXT, error_at TIMESTAMPTZ, PRIMARY KEY (tenant_id, provider));
CREATE TABLE IF NOT EXISTS app_customer_events (
    id BIGSERIAL PRIMARY KEY, tenant_id INTEGER NOT NULL,
    contact_id INTEGER NOT NULL REFERENCES wa_contacts(id) ON DELETE CASCADE,
    what TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
CREATE TABLE IF NOT EXISTS app_customer_before (
    id BIGSERIAL PRIMARY KEY, tenant_id INTEGER NOT NULL,
    contact_id INTEGER NOT NULL REFERENCES wa_contacts(id) ON DELETE CASCADE,
    provider VARCHAR(20) NOT NULL, details JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
CREATE INDEX IF NOT EXISTS app_customer_before_contact ON app_customer_before (contact_id, id);
CREATE INDEX IF NOT EXISTS app_customer_events_contact ON app_customer_events (contact_id, id);
CREATE TABLE IF NOT EXISTS quote_holds (
    request_id BIGINT PRIMARY KEY, tenant_id INTEGER NOT NULL,
    contact_id INTEGER NOT NULL REFERENCES wa_contacts(id) ON DELETE CASCADE,
    provider VARCHAR(20) NOT NULL, state VARCHAR(20) NOT NULL, times INTEGER NOT NULL DEFAULT 1,
    held_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), released_at TIMESTAMPTZ, resumed_at TIMESTAMPTZ);
ALTER TABLE quote_holds ADD COLUMN IF NOT EXISTS company JSONB;
CREATE INDEX IF NOT EXISTS quote_holds_open ON quote_holds (tenant_id) WHERE released_at IS NULL OR resumed_at IS NULL;
"""

# Read-only for every page, import and job alike: the app's details keep their value unless
# this file writes them (it says so with phixtra.app_sync, for its own transaction only).
_KEEP = """
    IF 'person' = ANY(f) THEN NEW.contact_person := OLD.contact_person; END IF;
    IF 'phone' = ANY(f) THEN NEW.phone := OLD.phone; END IF;
    IF 'email' = ANY(f) THEN NEW.email := OLD.email; END IF;
    IF 'address' = ANY(f) THEN NEW.addr_street := OLD.addr_street; NEW.addr_city := OLD.addr_city;
        NEW.addr_state := OLD.addr_state; NEW.addr_country := OLD.addr_country; NEW.addr_postcode := OLD.addr_postcode; END IF;
    IF 'category' = ANY(f) THEN NEW.business_category := OLD.business_category; END IF;
    IF 'employees' = ANY(f) THEN NEW.employees := OLD.employees; END IF;
    -- (a company that is being deleted must be let go, or the row would point to nothing)
    IF 'company' = ANY(f) THEN NEW.%s := OLD.%s;
        IF OLD.company_id IS NULL OR EXISTS (SELECT 1 FROM crm_companies WHERE id = OLD.company_id) THEN
            NEW.company_id := OLD.company_id; END IF; END IF;
    RETURN NEW;"""
_START = """CREATE OR REPLACE FUNCTION %s() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE f TEXT[];
BEGIN
    IF current_setting('phixtra.app_sync', true) = 'on' THEN RETURN NEW; END IF;
"""
FUNCS = (
    _START % "app_customer_keep_contact" + """
    SELECT fields INTO f FROM app_customers WHERE contact_id = OLD.id AND connected AND state <> 'new';
    IF f IS NULL THEN RETURN NEW; END IF;""" + _KEEP % ("display_name", "display_name") + "\nEND $$",
    _START % "app_customer_keep_lead" + """
    IF OLD.wa_contact_id IS NULL OR NEW.wa_contact_id IS DISTINCT FROM OLD.wa_contact_id THEN RETURN NEW; END IF;
    SELECT fields INTO f FROM app_customers WHERE contact_id = OLD.wa_contact_id AND connected AND state <> 'new';
    IF f IS NULL THEN RETURN NEW; END IF;""" + _KEEP % ("customer_name", "customer_name") + "\nEND $$",
    _START % "app_customer_keep_company" + """
    IF EXISTS (SELECT 1 FROM wa_contacts c JOIN app_customers a ON a.contact_id = c.id
                WHERE c.company_id = OLD.id AND a.connected AND a.state <> 'new' AND 'company' = ANY(a.fields)) THEN
        NEW.name := OLD.name; NEW.addr_street := OLD.addr_street; NEW.addr_city := OLD.addr_city;
        NEW.addr_state := OLD.addr_state; NEW.addr_country := OLD.addr_country; NEW.addr_postcode := OLD.addr_postcode;
    END IF;
    RETURN NEW;
END $$""")
TRIGGERS = (("app_customer_keep", "wa_contacts", "app_customer_keep_contact"),
            ("app_customer_keep", "merchant_pipeline_leads", "app_customer_keep_lead"),
            ("app_customer_keep", "crm_companies", "app_customer_keep_company"))


def ensure():
    global _ready
    if _ready:
        return
    conn, cur = _db()
    try:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_DDL,))
        cur.execute(DDL)
        for f in FUNCS:
            cur.execute(f)
        for name, table, func in TRIGGERS:
            cur.execute("SELECT 1 FROM pg_trigger WHERE tgname=%s AND tgrelid=%s::regclass", (name, table))
            if not cur.fetchone():
                cur.execute("SET LOCAL lock_timeout = '10s'")
                cur.execute(f"CREATE TRIGGER {name} BEFORE UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION {func}()")
        # One contact per phone number, except numbers that come from an app: two people may share one there.
        cur.execute("SELECT 1 FROM pg_constraint WHERE conname='wa_contacts_tenant_id_phone_key' AND conrelid='wa_contacts'::regclass")
        if cur.fetchone():
            cur.execute("SET LOCAL lock_timeout = '10s'")
            cur.execute("ALTER TABLE wa_contacts ADD COLUMN IF NOT EXISTS phone_from_app BOOLEAN NOT NULL DEFAULT FALSE")
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS wa_contacts_own_phone ON wa_contacts (tenant_id, phone) WHERE NOT phone_from_app")
            cur.execute("CREATE INDEX IF NOT EXISTS wa_contacts_phone ON wa_contacts (tenant_id, phone)")
            cur.execute("ALTER TABLE wa_contacts DROP CONSTRAINT wa_contacts_tenant_id_phone_key")
        conn.commit()
        _ready = True
    finally:
        cur.close(); conn.close()


# ── which app ───────────────────────────────────────────────────────────────

def provider(tenant_id: int):
    """(app, its connection) customers come from, or (None, None). With more than one connected: the app
    quotations are prepared in, then the app the products come from, then the order of A.APPS."""
    links = {}
    for p, a in A.APPS.items():
        try:
            k = a.link(tenant_id)
        except Exception as e:
            print(f"⚠️ customer sync {p} connection {tenant_id}:", e)
            continue
        if k:
            links[p] = k
    if not links:
        return None, None
    first = []
    if len(links) > 1:
        try:
            import quote_requests as qr
            first = [qr.settings(tenant_id).get("draft_in")]
        except Exception:
            pass
        first += [p for p, k in links.items() if (k.get("settings") or {}).get("products_from") == p]
    p = next((x for x in first if x in links), None) or next(iter(links))
    return p, links[p]


def row(cur, contact_id):
    cur.execute("SELECT * FROM app_customers WHERE contact_id=%s", (contact_id,))
    return cur.fetchone()


def _event(cur, tenant_id, contact_id, what):
    cur.execute("INSERT INTO app_customer_events (tenant_id, contact_id, what) VALUES (%s,%s,%s)",
                (tenant_id, contact_id, what[:1000]))


# ── the app's details → PhiXtra ─────────────────────────────────────────────

def _company_id(cur, tenant_id, contact, name, had) -> int:
    """PhiXtra's company with this name. A company renamed in the app is renamed here too, when everyone in it
    comes from the app; else the contact moves to a company of that name."""
    now = contact.get("company_id")
    if now:
        cur.execute("SELECT name FROM crm_companies WHERE id=%s", (now,))
        cur_name = (cur.fetchone() or {}).get("name") or ""
        if cur_name.strip().lower() == name.lower():
            if cur_name != name:
                cur.execute("UPDATE crm_companies SET name=%s, updated_at=NOW() WHERE id=%s", (name, now))
            return now
    cur.execute("SELECT id FROM crm_companies WHERE tenant_id=%s AND lower(trim(name))=lower(%s) ORDER BY id LIMIT 1", (tenant_id, name))
    r = cur.fetchone()
    if r:
        return r["id"]
    if now and had and had.lower() == cur_name.strip().lower():
        cur.execute("""SELECT 1 FROM wa_contacts c WHERE c.company_id=%s AND c.id<>%s AND NOT EXISTS
                         (SELECT 1 FROM app_customers a JOIN app_customers me ON me.contact_id=%s
                           WHERE a.contact_id=c.id AND a.company_ext_id=me.company_ext_id) LIMIT 1""", (now, contact["id"], contact["id"]))
        if not cur.fetchone():
            cur.execute("UPDATE crm_companies SET name=%s, updated_at=NOW() WHERE id=%s", (name, now))
            return now
    cur.execute("INSERT INTO crm_companies (tenant_id, name) VALUES (%s,%s) RETURNING id", (tenant_id, name))
    return cur.fetchone()["id"]


def _place(a: dict) -> str:
    import portal_address as P
    t = P.location_text(a, with_street=True) if any((a or {}).values()) else ""
    return " · ".join(x for x in (t, (a or {}).get("addr_postcode")) if x)


def _say(k, v) -> str:
    return (_place(v) if k == "address" else ("+" + v if k == "phone" and v.isdigit() and not v.startswith("0") else v)) or "none"


def _keep_before(cur, tenant_id, c, prov):
    """The contact's details as PhiXtra had them, kept before the app's take their place (26 Dec 2026, owner):
    the contact, their company and their deals."""
    own = ("contact_person", "phone", "email", "business_category", "employees", *ADDR)
    d = {"contact": {k: c.get(k) for k in ("display_name", "company_id", *own)}}
    cur.execute("SELECT id, name, " + ", ".join(ADDR) + " FROM crm_companies WHERE id=%s", (c.get("company_id"),))
    d["company"] = dict(cur.fetchone() or {})
    cur.execute("SELECT id, customer_name, company_id, " + ", ".join(own) + " FROM merchant_pipeline_leads WHERE wa_contact_id=%s AND tenant_id=%s ORDER BY id",
                (c["id"], tenant_id))
    d["deals"] = [dict(r) for r in cur.fetchall()]
    cur.execute("INSERT INTO app_customer_before (tenant_id, contact_id, provider, details) VALUES (%s,%s,%s,%s)",
                (tenant_id, c["id"], prov, psycopg2.extras.Json(d)))


def _write(cur, tenant_id, c, old, rec, fields) -> tuple:
    """Put the app's details on the contact, their company, open deals and waiting requests.
    old = what the app said last time. Returns (what is remembered, the Activity lines)."""
    lines, sets = [], {}
    new = {k: (digits(rec["phone"]) if k == "phone" else rec[k]) for k in fields}
    if "phone" in new and len(new["phone"]) < 7:
        new["phone"] = ""
    keep = lambda k: not new[k] and not old.get(k)                       # noqa: E731  never in the app: what PhiXtra has stays
    for k, col in (("person", "contact_person"), ("phone", "phone"), ("email", "email"), ("category", "business_category"),
                   ("employees", "employees")):
        if k in new and not keep(k):
            sets[col] = new[k] or None
    if "phone" in new and not keep("phone"):         # the app decides, also when two people there share a number (26 Dec 2026, owner)
        sets["phone_from_app"] = bool(new["phone"])
    if "company" in new and not keep("company"):
        sets["company_id"] = _company_id(cur, tenant_id, c, new["company"], old.get("company")) if new["company"] else None
    name = new.get("company") or new.get("person") or ""
    if name:
        sets["display_name"] = name
    co = sets.get("company_id", c.get("company_id"))
    addr = {f: (new["address"].get(f) or None) for f in ADDR} if "address" in new and not keep("address") else None
    if addr:
        sets.update(addr)
        if co:
            cur.execute("UPDATE crm_companies SET " + ", ".join(f"{f}=%s" for f in ADDR) + ", updated_at=NOW() WHERE id=%s",
                        [addr[f] for f in ADDR] + [co])
    sets = {k: v for k, v in sets.items() if v != c.get(k)}
    if sets:
        cur.execute("UPDATE wa_contacts SET " + ", ".join(f"{k}=%s" for k in sets) + ", updated_at=NOW() WHERE id=%s",
                    [*sets.values(), c["id"]])
    cols = {"company": ["company_id"], "person": ["contact_person"], "phone": ["phone"], "email": ["email"], "address": ADDR,
            "category": ["business_category"], "employees": ["employees"]}
    now = dict(c, **sets)
    lead = {col: now.get(col) for k in new if not keep(k) for col in cols[k]}      # only what the app has (or had)
    if name:
        lead["customer_name"] = name
    if lead:
        cur.execute("UPDATE merchant_pipeline_leads SET " + ", ".join(f"{k}=%s" for k in lead)
                    + " WHERE wa_contact_id=%s AND tenant_id=%s AND dropped_at IS NULL AND COALESCE(stage,'')<>'won' AND ("
                    + " OR ".join(f"{k} IS DISTINCT FROM %s" for k in lead) + ")", [*lead.values(), c["id"], tenant_id, *lead.values()])
    if old:
        for k in new:
            if new[k] != (old.get(k) or type(new[k])()):
                lines.append(f"{FIELD_WORD[k]} changed in %s: {_say(k, old.get(k) or type(new[k])())} is now {_say(k, new[k])}")
                col = {"company": "buyer_company", "person": "buyer_name", "email": "buyer_email"}.get(k)
                if col and new[k] and old.get(k):          # a waiting request that says the old one follows; anything else the customer gave stays
                    cur.execute(f"""UPDATE quote_requests SET {col}=%s, updated_at=NOW() WHERE tenant_id=%s AND status='to_quote'
                                       AND lower({col})=lower(%s) AND lead_id IN
                                         (SELECT id FROM merchant_pipeline_leads WHERE wa_contact_id=%s)""", (new[k], tenant_id, old[k], c["id"]))
    return dict(old, **new), lines


def apply(tenant_id: int, contact_id: int, prov: str, account: str, rec, ext_id: str = "", how: str = "", sure: bool = False) -> str:
    """What the app says about this customer now (rec None = no longer there). Returns the state.
    how = the Activity line for a customer PhiXtra has just added to the app; sure = a quotation was put on
    this customer there, so it is them."""
    ensure()
    conn, cur = _db()
    released, held = [], []
    try:
        cur.execute("SELECT set_config('phixtra.app_sync', 'on', true)")
        cur.execute("SELECT pg_advisory_xact_lock(%s, %s)", (LOCK_ONE, int(contact_id)))
        cur.execute("SELECT * FROM wa_contacts WHERE id=%s AND tenant_id=%s FOR UPDATE", (contact_id, tenant_id))
        c = cur.fetchone()
        if not c:
            return ""
        was = row(cur, contact_id)
        n = NAMES[prov]
        if was and was["provider"] != prov and was["connected"]:
            return was["state"]                  # they already come from another connected app
        same = was and was["provider"] == prov and was["account_id"] == account
        if rec and not sure and not (same and was["state"] != "new" and was["ext_id"] == str(ext_id or rec["id"])) \
                and (c["email"] or "").strip().lower() != (rec["email"] or "-"):
            cur.execute("""SELECT 1 FROM app_customers WHERE tenant_id=%s AND provider=%s AND account_id=%s AND ext_id=%s
                              AND contact_id<>%s AND connected AND state<>'new' LIMIT 1""", (tenant_id, prov, account, rec["id"], contact_id))
            if cur.fetchone():
                return was["state"] if was else ""      # only the phone number is the same, and that customer is someone else here
        if rec is None:
            if not same or was["state"] in ("deleted", "new") or (ext_id and was["ext_id"] != str(ext_id)):
                return was["state"] if was else ""
            state = "deleted"
        else:
            state = rec["state"]
        if state == "deleted" and not same:
            return ""                            # deleted there before PhiXtra knew them: a new customer
        before = was["state"] if same else ""
        if before == "new" and state == "deleted":
            return "new"                         # deleted, came back: a new customer until a quotation is drafted
        if state == "deleted":                   # the last details received stay, read-only
            cur.execute("UPDATE app_customers SET state='deleted', state_at=NOW(), changed_at=NOW(), url=NULL WHERE contact_id=%s", (contact_id,))
            lines = [f"Customer deleted in {n}. Messages and quotations kept in PhiXtra"]
        else:
            fields = list(A.FIELDS[prov])
            # a new link: first time, back after being deleted, or added again (a merge keeps its history)
            fresh = not same or before == "new" or (before == "deleted" and was["ext_id"] != rec["id"])
            vals = (tenant_id, prov, account, rec["id"], rec.get("company_id"), state, rec.get("url") or None)
            cur.execute("""INSERT INTO app_customers (contact_id, tenant_id, provider, account_id, ext_id, company_ext_id, state, url)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (contact_id) DO UPDATE SET provider=EXCLUDED.provider,
                               account_id=EXCLUDED.account_id, ext_id=EXCLUDED.ext_id, company_ext_id=EXCLUDED.company_ext_id,
                               url=EXCLUDED.url, connected=TRUE, state=EXCLUDED.state,
                               state_at=CASE WHEN app_customers.state<>EXCLUDED.state THEN NOW() ELSE app_customers.state_at END""",
                        (contact_id, *vals))
            if fresh:
                _keep_before(cur, tenant_id, c, prov)
            data, lines = _write(cur, tenant_id, c, {} if fresh else dict(was["data"] or {}), rec, fields)
            lines = [x % n for x in lines]
            cur.execute("UPDATE app_customers SET fields=%s, data=%s" + (", changed_at=NOW()" if lines or fresh or before != state else "")
                        + " WHERE contact_id=%s", (fields, psycopg2.extras.Json(data), contact_id))
            if fresh:
                lines = [how or f"Found in {n}. Their details now come from {n}"]
            if state in HOLD and before != state:
                lines.append(f"Customer {state} in {n}. Messages and quotations kept in PhiXtra")
            if state in HOLD:
                held = _hold(cur, tenant_id, contact_id, prov, state)
            elif before in HOLD or (before == "deleted" and not fresh):
                released = _release(cur, contact_id)
                lines.insert(0, f"{RESTORE[before][1]} in {n}. Details are up to date again" + _off_hold(released))
        if state == "deleted":
            released = _release(cur, contact_id)       # nothing left to restore: a new customer from here
            if released:
                lines.append(f"{_refs(released)} {'is' if len(released) == 1 else 'are'} no longer on hold")
        for x in lines:
            _event(cur, tenant_id, contact_id, x)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close(); conn.close()
    for h in held:
        _alert_hold(tenant_id, h)
    if released:
        threading.Thread(target=resume, args=(tenant_id,), daemon=True).start()
    return state


# ── on hold ─────────────────────────────────────────────────────────────────

def _refs(rs) -> str:
    return ", ".join(f"R-{r['ref_no']}" for r in rs)


def _off_hold(rs) -> str:
    return f" and {_refs(rs)} {'is' if len(rs) == 1 else 'are'} no longer on hold" if rs else ""


def _hold(cur, tenant_id, contact_id, prov, state) -> list:
    """Every waiting quotation request of this customer goes on hold. Returns the ones that weren't yet."""
    cur.execute("""SELECT r.id, r.ref_no, r.lead_id, r.assigned_key, r.buyer_company, r.buyer_name FROM quote_requests r
                     JOIN merchant_pipeline_leads l ON l.id=r.lead_id LEFT JOIN quote_holds h ON h.request_id=r.id
                    WHERE l.wa_contact_id=%s AND r.tenant_id=%s AND r.status='to_quote'
                      AND (h.request_id IS NULL OR h.released_at IS NOT NULL)""", (contact_id, tenant_id))
    out = []
    n = NAMES[prov]
    for r in cur.fetchall():
        cur.execute("""INSERT INTO quote_holds (request_id, tenant_id, contact_id, provider, state) VALUES (%s,%s,%s,%s,%s)
                       ON CONFLICT (request_id) DO UPDATE SET contact_id=EXCLUDED.contact_id, provider=EXCLUDED.provider,
                           state=EXCLUDED.state, held_at=NOW(), released_at=NULL, resumed_at=NULL, times=quote_holds.times+1, company=NULL
                       RETURNING times""", (r["id"], tenant_id, contact_id, prov, state))
        out.append(dict(r, provider=prov, state=state, times=cur.fetchone()["times"]))
        cur.execute("INSERT INTO quote_request_events (request_id, what, by_label) VALUES (%s,%s,%s)",
                    (r["id"], f"On hold: the customer is {state} in {n}. The quotation carries on once you {RESTORE[state][0]} in {n}", ACTOR))
        _event(cur, tenant_id, contact_id, f"R-{r['ref_no']} is on hold: customer {state} in {n}. Alert sent")
    return out


def _release(cur, contact_id, request_id=None) -> list:
    """The hold ends; the time the business was given starts again from where it stopped.
    request_id = one request that is on hold because of its company name; else the contact's own holds."""
    cur.execute("""UPDATE quote_holds h SET released_at=NOW() FROM quote_requests r
                    WHERE r.id=h.request_id AND h.contact_id=%s AND h.released_at IS NULL
                      AND CASE WHEN %s::bigint IS NULL THEN h.company IS NULL ELSE h.company IS NOT NULL AND h.request_id=%s END
                RETURNING r.id, r.ref_no, h.held_at""", (contact_id, request_id, request_id))
    rs = cur.fetchall()
    for r in rs:
        cur.execute("UPDATE quote_requests SET due_at = due_at + (NOW() - %s) WHERE id=%s AND due_at IS NOT NULL", (r["held_at"], r["id"]))
        import quote_approval
        quote_approval.shift(cur, r["id"], datetime.now(timezone.utc) - r["held_at"])
        cur.execute("INSERT INTO quote_request_events (request_id, what, by_label) VALUES (%s,'No longer on hold. The quotation carries on',%s)",
                    (r["id"], ACTOR))
    return rs


def _company_hold(tenant_id, cid, request, c, prov, acc, link):
    """Someone PhiXtra doesn't know in the app, whose company name is the name of a customer there who is archived,
    inactive or blocked (26 Dec 2026, owner): this request goes on hold. Their own details are not touched.
    An active customer with the same name, or no such customer (any more): not on hold."""
    app, name = A.APPS[prov], (request.get("buyer_company") or c["company"] or "").strip()
    recs = app.by_name(link, name) if name and hasattr(app, "by_name") else []
    off = [r for r in recs if r["state"] in HOLD]
    bad = off[0] if off and not any(r["state"] == "active" for r in recs) else None
    conn, cur = _db()
    alert = None
    try:
        cur.execute("SELECT id, ref_no, lead_id, assigned_key, buyer_company, buyer_name FROM quote_requests WHERE id=%s AND tenant_id=%s AND status='to_quote' FOR UPDATE",
                    (request.get("id"), tenant_id))
        r = cur.fetchone()
        cur.execute("SELECT 1 FROM quote_holds WHERE request_id=%s AND released_at IS NULL", (request.get("id"),))
        held = cur.fetchone() is not None
        if r and bad and not held:
            n, st = NAMES[prov], bad["state"]
            co = {"name": bad["company"], "ext_id": bad["id"], "account_id": acc, "url": bad["url"] or None}
            cur.execute("""INSERT INTO quote_holds (request_id, tenant_id, contact_id, provider, state, company) VALUES (%s,%s,%s,%s,%s,%s)
                           ON CONFLICT (request_id) DO UPDATE SET contact_id=EXCLUDED.contact_id, provider=EXCLUDED.provider,
                               state=EXCLUDED.state, company=EXCLUDED.company, held_at=NOW(), released_at=NULL, resumed_at=NULL,
                               times=quote_holds.times+1 RETURNING times""", (r["id"], tenant_id, cid, prov, st, psycopg2.extras.Json(co)))
            alert = dict(r, provider=prov, state=st, company=co, times=cur.fetchone()["times"])
            cur.execute("INSERT INTO quote_request_events (request_id, what, by_label) VALUES (%s,%s,%s)",
                        (r["id"], f"On hold: {co['name']} is {st} in {n}. The quotation carries on once you {RESTORE[st][0]} in {n}", ACTOR))
            _event(cur, tenant_id, cid, f"R-{r['ref_no']} is on hold: {co['name']} is {st} in {n}. Alert sent")
        elif held and not bad:
            _end_company_hold(cur, tenant_id, cid, request["id"])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close(); conn.close()
    if alert:
        _alert_hold(tenant_id, alert)


def _end_company_hold(cur, tenant_id, cid, request_id):
    for r in _release(cur, cid, request_id):
        _event(cur, tenant_id, cid, f"R-{r['ref_no']} is no longer on hold")


def _company_holds(tenant_id, on: dict):
    """Requests on hold because of their company name: did the business restore that customer, or disconnect the app?"""
    conn, cur = _db()
    try:
        cur.execute("SELECT request_id, contact_id, provider, company FROM quote_holds WHERE tenant_id=%s AND released_at IS NULL AND company IS NOT NULL", (tenant_id,))
        rows = cur.fetchall()
    finally:
        cur.close(); conn.close()
    for prov in {r["provider"] for r in rows}:
        mine, end = [r for r in rows if r["provider"] == prov], []
        try:
            here = [r for r in mine if on.get(prov) == r["company"]["account_id"]]
            end = [r for r in mine if r not in here]             # disconnected, or another account
            link = A.APPS[prov].link(tenant_id) if here else None
            got = A.APPS[prov].by_ids(link, [r["company"]["ext_id"] for r in here]) if link else {}
            end += [r for r in here if r["company"]["ext_id"] in got
                    and (got[r["company"]["ext_id"]] or {}).get("state") not in HOLD]
        except Exception as e:
            print(f"⚠️ customer sync company hold {prov} {tenant_id}:", e)
        if end:
            conn, cur = _db()
            try:
                for r in end:
                    _end_company_hold(cur, tenant_id, r["contact_id"], r["request_id"])
                conn.commit()
            finally:
                cur.close(); conn.close()


def _alert_hold(tenant_id, h):
    """One email per hold, to the person the request is assigned to, else the owner."""
    import auto_followups as af
    co = h.get("company") or {}
    who = co.get("name") or h.get("buyer_company") or h.get("buyer_name") or "A customer"
    n, do = NAMES[h["provider"]], RESTORE[h["state"]][0]
    conn, cur = _db()
    try:
        cur.execute("SELECT url FROM app_customers a JOIN quote_holds q ON q.contact_id=a.contact_id WHERE q.request_id=%s", (h["id"],))
        url = co.get("url") if co else (cur.fetchone() or {}).get("url")
        first = (f"{h.get('buyer_name') or 'Someone'} from {who} asked for a quotation, but {who} is {h['state']} in {n}." if co
                 else f"{who} asked for a quotation, but this customer is {h['state']} in {n}.")
        af.notify(cur, tenant_id, h.get("assigned_key") or "owner", f"quote_hold:{h['id']}:{h['times']}",
                  f"R-{h['ref_no']} is on hold: {who} is {h['state']} in {n}",
                  [first,
                   f"Quotation request R-{h['ref_no']} is on hold until you {do} in {n}. PhiXtra sees it by itself and the quotation carries on.",
                   *([f"Open the customer in {n}: {url}"] if url else [])],
                  lead_id=h.get("lead_id"), link=f"{af.PORTAL}/quotations/requests/{h['id']}")
        conn.commit()
    except Exception as e:
        print(f"⚠️ customer sync hold alert {h['id']}:", e)
    finally:
        cur.close(); conn.close()


NOT_HELD = "NOT EXISTS (SELECT 1 FROM quote_holds qh WHERE qh.request_id={r} AND qh.released_at IS NULL)"


def hold(tenant_id: int, request_id):
    """This request's hold for the pages and checks: {state, app, do, url, person, ref_no, text}, or None."""
    ensure()
    conn, cur = _db()
    try:
        cur.execute("""SELECT h.state, h.provider, h.company, a.url, r.ref_no, COALESCE(NULLIF(c.contact_person,''), NULLIF(c.display_name,''),
                              NULLIF(r.buyer_name,''), 'The customer') AS person
                         FROM quote_holds h JOIN quote_requests r ON r.id=h.request_id JOIN wa_contacts c ON c.id=h.contact_id
                         LEFT JOIN app_customers a ON a.contact_id=h.contact_id
                        WHERE h.request_id=%s AND h.tenant_id=%s AND h.released_at IS NULL AND r.status='to_quote'""", (request_id, tenant_id))
        return _hold_view(cur.fetchone())
    finally:
        cur.close(); conn.close()


def chat_held(tenant_id: int, session_id: str) -> bool:
    """This chat's customer can't be used in the app: the AI Agent doesn't send a quotation by itself."""
    ensure()
    import re
    m = re.search(r"(\d{7,15})$", session_id or "") if str(session_id).startswith("wa-") else None
    conn, cur = _db()
    try:
        cur.execute("""SELECT 1 FROM app_customers a JOIN wa_contacts c ON c.id=a.contact_id
                        WHERE a.tenant_id=%s AND a.connected AND a.state = ANY(%s) AND (c.whatsapp_number=%s OR c.id IN
                              (SELECT l.wa_contact_id FROM lead_qual_sources q JOIN merchant_pipeline_leads l ON l.id=q.lead_id
                                WHERE q.tenant_id=%s AND q.source_key=%s)) LIMIT 1""",
                    (tenant_id, list(HOLD), m.group(1) if m else None, tenant_id, "chat:" + str(session_id)))
        if cur.fetchone():
            return True
        cur.execute("""SELECT 1 FROM quote_holds h JOIN quote_requests r ON r.id=h.request_id AND r.status='to_quote'
                         JOIN wa_contacts c ON c.id=h.contact_id
                        WHERE h.tenant_id=%s AND h.released_at IS NULL AND h.company IS NOT NULL AND (c.whatsapp_number=%s OR r.lead_id IN
                              (SELECT q.lead_id FROM lead_qual_sources q WHERE q.tenant_id=%s AND q.source_key=%s)) LIMIT 1""",
                    (tenant_id, m.group(1) if m else None, tenant_id, "chat:" + str(session_id)))
        return cur.fetchone() is not None
    finally:
        cur.close(); conn.close()


def _hold_view(h):
    if not h:
        return None
    n, do = NAMES[h["provider"]], RESTORE[h["state"]][0]
    if h.get("company"):
        return dict(h, app=n, do=do, url=h["company"].get("url"), text=f"{h['company']['name']} is {h['state']} in {n}. Quotation request "
                                                                       f"R-{h['ref_no']} is on hold until you {do} in {n}.")
    return dict(h, app=n, do=do, text=f"This customer is {h['state']} in {n}. Quotation request R-{h['ref_no']} is on hold until you {do} in {n}.")


def resume(tenant_id: int) -> int:
    """Holds that ended: your AI Agent drafts the quotation, or asks for approval of the one already drafted."""
    ensure()
    done = 0
    while True:
        conn, cur = _db()
        try:
            cur.execute("""UPDATE quote_holds SET resumed_at=NOW() WHERE request_id=(SELECT request_id FROM quote_holds
                             WHERE tenant_id=%s AND released_at IS NOT NULL AND resumed_at IS NULL ORDER BY request_id LIMIT 1
                             FOR UPDATE SKIP LOCKED) RETURNING request_id""", (tenant_id,))
            r = cur.fetchone()
            conn.commit()
        finally:
            cur.close(); conn.close()
        if not r:
            return done
        done += 1
        try:
            import quote_quotes as qq
            import quote_requests as qr
            req = qr.get(tenant_id, r["request_id"])
            if not req or req["status"] != "to_quote" or req.get("rfq_missing"):
                continue
            q = qq.for_request(tenant_id, r["request_id"])
            if not q:
                qr.auto_draft(tenant_id, r["request_id"])
            else:
                q = qq.get(tenant_id, q[0]["id"])
                if q["status"] == "draft" and not (q.get("data") or {}).get("approval"):
                    import quote_ai_send as qs
                    qs.after_draft(tenant_id, q["id"], req)
        except Exception as e:
            print(f"⚠️ customer sync resume {r['request_id']}:", e)


# ── quotations ──────────────────────────────────────────────────────────────

def _contact_of(tenant_id, lead_id, make=False):
    if not lead_id:
        return None
    conn, cur = _db()
    try:
        cur.execute("SELECT wa_contact_id FROM merchant_pipeline_leads WHERE id=%s AND tenant_id=%s", (lead_id, tenant_id))
        cid = (cur.fetchone() or {}).get("wa_contact_id")
    finally:
        cur.close(); conn.close()
    if not cid and make:
        from portal_routes import _link_lead_to_contact_now
        cid = _link_lead_to_contact_now(tenant_id, lead_id)
    return cid


def _get(cid):
    conn, cur = _db()
    try:
        cur.execute("""SELECT c.id, c.email, c.phone, c.whatsapp_number, co.name AS company FROM wa_contacts c
                         LEFT JOIN crm_companies co ON co.id=c.company_id WHERE c.id=%s""", (cid,))
        c = cur.fetchone()
        return c, row(cur, cid)
    finally:
        cur.close(); conn.close()


def _back(tenant_id, cid):
    """A deleted customer wrote again: a new customer, whose details can be edited in PhiXtra again."""
    conn, cur = _db()
    try:
        cur.execute("""UPDATE app_customers SET state='new', fields='{}', data='{}', state_at=NOW(), changed_at=NOW()
                        WHERE contact_id=%s AND state='deleted' RETURNING provider""", (cid,))
        if cur.fetchone():
            _event(cur, tenant_id, cid, "Wrote again. Treated as a new customer")
        conn.commit()
    finally:
        cur.close(); conn.close()


def look(tenant_id: int, request: dict) -> bool:
    """A quotation is asked for, drafted or approved: ask the app about this customer now. True = on hold.
    When the app doesn't answer, what PhiXtra knows already counts. Never raises."""
    try:
        ensure()
        p, link = provider(tenant_id)
        cid = _contact_of(tenant_id, request.get("lead_id"), make=bool(p))
        if p and cid:
            try:
                _look(tenant_id, request, cid, p, link)
            except Exception as e:
                print(f"⚠️ customer sync look {tenant_id}/{request.get('id')}:", e)
                _, r = _get(cid)
                if r and r["connected"] and r["state"] in HOLD:       # a new request, and the app doesn't answer
                    _hold_now(tenant_id, cid, r)
        return hold(tenant_id, request["id"]) is not None
    except Exception as e:
        print(f"⚠️ customer sync {tenant_id}/{(request or {}).get('id')}:", e)
        return False


def _hold_now(tenant_id, cid, r):
    conn, cur = _db()
    try:
        held = _hold(cur, tenant_id, cid, r["provider"], r["state"])
        conn.commit()
    finally:
        cur.close(); conn.close()
    for h in held:
        _alert_hold(tenant_id, h)


def _look(tenant_id, request, cid, p, link):
    app, acc = A.APPS[p], A.APPS[p].account(link)
    c, r = _get(cid)
    if r and r["connected"] and r["provider"] != p:              # this customer comes from another connected app
        p, link = r["provider"], A.APPS[r["provider"]].link(tenant_id)
        if not link:
            return
        app, acc = A.APPS[p], A.APPS[p].account(link)
    if r and r["connected"] and r["account_id"] == acc and r["state"] != "new":
        _one(tenant_id, r, link)
        c, r = _get(cid)
        if r["state"] != "deleted":
            return
        cur_state_at = r["state_at"]
        if request.get("created_at") and request["created_at"] > cur_state_at:
            _back(tenant_id, cid)
    if not r or not r["connected"] or r["state"] in ("new", "deleted"):
        rec = app.find(link, c["email"] or request.get("buyer_email") or "", [c["phone"], c["whatsapp_number"]])
        if rec and rec["state"] != "deleted" and not (r and rec["id"] == r["ext_id"] and rec["state"] != "active"):
            apply(tenant_id, cid, p, acc, rec)
        else:
            _company_hold(tenant_id, cid, request, c, p, acc, link)


def _one(tenant_id, r, link):
    got = A.APPS[r["provider"]].by_ids(link, [r["ext_id"]]).get(r["ext_id"])
    if got and got.get("merged_into") and got["merged_into"] != got["id"]:
        got = A.APPS[r["provider"]].by_ids(link, [got["merged_into"]]).get(got["merged_into"]) or got
    apply(tenant_id, r["contact_id"], r["provider"], r["account_id"], got, ext_id=r["ext_id"])


def known(link: dict, req: dict, prov: str) -> tuple:
    """For the parts that put a quotation in the app: (this customer's id there or None, their company's id
    or None, the ids that no longer exist)."""
    try:
        ensure()
        cid = _contact_of(link["tenant_id"], (req or {}).get("lead_id"))
        r = _get(cid)[1] if cid else None
    except Exception as e:
        print("⚠️ customer sync known:", e)
        return None, None, set()
    if not r or r["provider"] != prov or r["account_id"] != A.APPS[prov].account(link):
        return None, None, set()
    if r["state"] in ("deleted", "new"):
        return None, None, {r["ext_id"]}
    return r["ext_id"], r["company_ext_id"], set()


def used(link: dict, req: dict, prov: str, ext_id: str, added: bool):
    """A quotation was put in the app for this customer, who was found there or added now: their details
    come from the app from here on. Never raises."""
    try:
        tid = link["tenant_id"]
        ensure()
        cid = _contact_of(tid, (req or {}).get("lead_id"), make=True)
        if not cid:
            return
        c, r = _get(cid)
        if r and r["connected"] and r["ext_id"] == str(ext_id) and r["state"] not in ("new", "deleted"):
            return
        n, how = NAMES[prov], ""
        if added:
            again = " again" if r and r["provider"] == prov and r["state"] in ("new", "deleted") else ""
            conn, cur = _db()
            try:
                cur.execute("SELECT number, status FROM quotations WHERE request_id=%s ORDER BY id DESC LIMIT 1", (req.get("id"),))
                q = cur.fetchone()
            finally:
                cur.close(); conn.close()
            how = ((f"Draft quotation {q['number']} generated. " if q["status"] == "draft" else f"Quotation {q['number']} sent. ") if q else "") \
                + f"Customer added to {n}{again}"
        rec = None
        try:
            rec = A.APPS[prov].by_ids(link, [ext_id]).get(str(ext_id))
        except Exception as e:
            print(f"⚠️ customer sync read {prov} {ext_id}:", e)
        if not added and not (rec and A._pick([rec], c["email"] or req.get("buyer_email") or "", [c["phone"], c["whatsapp_number"]])):
            return                               # found there by name only: the quotation goes on them, this contact's details stay
        if rec is None:                          # the app doesn't show it yet: remember who it is, the details follow
            rec = A._rec(id=ext_id)
        apply(tid, cid, prov, A.APPS[prov].account(link), rec, how=how, sure=True)
    except Exception as e:
        print(f"⚠️ customer sync used {prov}:", e)


def add_at_draft(tenant_id: int, req: dict):
    """The draft quotation is ready: a customer who isn't in the app yet is added there (only for the apps
    PhiXtra puts quotations in: HubSpot, Xero, Business Central). Never raises."""
    try:
        p, link = provider(tenant_id)
        if p == "hubspot":
            import hubspot_link as H
            if H.quotes_to_hubspot(tenant_id):
                H._find_or_add_contact(link, req)
        elif p == "xero":
            import xero_link as X
            if X.quotes_via_xero(tenant_id):
                X.find_or_create_contact(link, req)
        elif p == "bc":
            import bc_link as B
            if B.quotes_to_bc(tenant_id):
                B._find_or_add_customer(link, req)
    except Exception as e:
        print(f"⚠️ customer sync add at draft {tenant_id}/{(req or {}).get('id')}:", e)


# ── keeping up ──────────────────────────────────────────────────────────────

CAME = """(c.source IN ('whatsapp','web') OR EXISTS (SELECT 1 FROM merchant_pipeline_leads l WHERE l.wa_contact_id=c.id AND
          (EXISTS (SELECT 1 FROM quote_requests q WHERE q.lead_id=l.id) OR EXISTS (SELECT 1 FROM lead_qual_sources s WHERE s.lead_id=l.id))))"""


def _key(prov, acc, c) -> str:
    return prov + ":" + hashlib.sha1("|".join([acc, (c["email"] or "").lower(), c["phone"] or "", c["whatsapp_number"] or ""]).encode()).hexdigest()


def _unlinked(tenant_id) -> list:
    """Customers who contacted the business through PhiXtra and aren't tied to a customer in an app."""
    conn, cur = _db()
    try:
        cur.execute(f"""SELECT c.id, c.email, c.phone, c.whatsapp_number, k.key, k.checked_at FROM wa_contacts c
                         LEFT JOIN app_customers a ON a.contact_id=c.id LEFT JOIN app_customer_checks k ON k.contact_id=c.id
                        WHERE c.tenant_id=%s AND (a.contact_id IS NULL OR a.state='new' OR NOT a.connected)
                          AND COALESCE(c.email, c.phone, c.whatsapp_number, '') <> '' AND {CAME}
                        ORDER BY c.id DESC LIMIT 20000""", (tenant_id,))
        return cur.fetchall()
    finally:
        cur.close(); conn.close()


def _checked(tenant_id, prov, acc, cs):
    conn, cur = _db()
    try:
        psycopg2.extras.execute_values(cur, """INSERT INTO app_customer_checks (contact_id, tenant_id, key) VALUES %s
            ON CONFLICT (contact_id) DO UPDATE SET key=EXCLUDED.key, checked_at=NOW()""",
                                       [(c["id"], tenant_id, _key(prov, acc, c)) for c in cs])
        conn.commit()
    except psycopg2.errors.ForeignKeyViolation:
        conn.rollback()                          # a contact was deleted meanwhile: looked up again next time
    finally:
        cur.close(); conn.close()


def _find_new(tenant_id, prov, link, acc) -> int:
    """New customers, and ones whose email or number changed: are they in the app?"""
    old = _now() - timedelta(days=1)
    todo = [c for c in _unlinked(tenant_id) if c["key"] != _key(prov, acc, c) or (prov == "hubspot" and c["checked_at"] < old)]
    todo = todo[:40 if prov == "hubspot" else 10]
    if not todo:
        return 0
    app, n = A.APPS[prov], 0
    if prov == "hubspot":
        got = app.find_many(link, [{"key": c["id"], "email": c["email"] or "", "phones": [c["phone"], c["whatsapp_number"]]} for c in todo])
        _checked(tenant_id, prov, acc, todo)
    else:
        got = {}
        for c in todo:
            got[c["id"]] = app.find(link, c["email"] or "", [c["phone"], c["whatsapp_number"]])
            _checked(tenant_id, prov, acc, [c])
    for cid, rec in got.items():
        if rec and rec["state"] != "deleted":
            n += bool(apply(tenant_id, cid, prov, acc, rec))
    return n


def _rows(tenant_id, prov=None, ext=None, only=None) -> list:
    conn, cur = _db()
    try:
        cur.execute("""SELECT a.* FROM app_customers a WHERE a.tenant_id=%s AND a.connected"""
                    + (" AND a.provider=%s" if prov else "") + (" AND (a.ext_id = ANY(%s) OR a.company_ext_id = ANY(%s))" if ext else "")
                    + (" AND EXISTS (SELECT 1 FROM quote_holds h WHERE h.contact_id=a.contact_id AND h.released_at IS NULL)" if only == "held" else ""),
                    [tenant_id] + ([prov] if prov else []) + ([ext, ext] if ext else []))
        return cur.fetchall()
    finally:
        cur.close(); conn.close()


def refresh(tenant_id: int, prov: str, link: dict, rows: list) -> int:
    """Read these customers in the app now and keep PhiXtra the same."""
    app, acc, n = A.APPS[prov], A.APPS[prov].account(link), 0
    rows = [r for r in rows if r["account_id"] == acc]
    if not rows:
        return 0
    got = app.by_ids(link, [r["ext_id"] for r in rows])
    more = {r["merged_into"] for r in got.values() if r and r.get("merged_into")} - set(got)
    if more:
        got.update({k: v for k, v in app.by_ids(link, list(more)).items() if v})
    for r in rows:
        if r["ext_id"] not in got:
            continue
        rec = got[r["ext_id"]]
        if rec and rec.get("merged_into"):
            rec = got.get(rec["merged_into"]) or rec
        try:
            apply(tenant_id, r["contact_id"], prov, acc, rec, ext_id=r["ext_id"])
            n += 1
        except Exception as e:
            print(f"⚠️ customer sync {prov} {tenant_id}/{r['contact_id']}:", e)
    return n


def _changed(tenant_id, prov, link, acc, since) -> int:
    """Everything that changed in the app: customers PhiXtra knows are brought up to date, and customers who
    already wrote are recognised (the first time: against every customer in the app)."""
    app = A.APPS[prov]
    recs = app.changed(link, since)
    if not recs:
        return 0
    mine = {}
    for r in _rows(tenant_id, prov):
        mine.setdefault(r["ext_id"], []).append(r)
    todo = [r for x in recs for r in mine.get(x["id"], [])]
    n = refresh(tenant_id, prov, link, todo) if any(x.get("merged_into") for x in recs) else 0
    if not n:
        by = {x["id"]: x for x in recs}
        for r in todo:
            apply(tenant_id, r["contact_id"], prov, acc, by[r["ext_id"]], ext_id=r["ext_id"])
            n += 1
    mail, tel = {}, {}
    for x in recs:
        if x["state"] != "deleted" and not x.get("merged_into"):
            if x["email"]:
                mail.setdefault(x["email"], []).append(x)
            for d in x["phones"]:
                tel.setdefault(d, []).append(x)
    for c in _unlinked(tenant_id):
        nums = [c["phone"], c["whatsapp_number"]]
        near = {x["id"]: x for x in [*mail.get((c["email"] or "").strip().lower(), []), *[y for d in nums if d for y in tel.get(digits(d), [])]]}
        rec = A._pick(list(near.values()), c["email"], nums) if near else None
        if rec:
            n += bool(apply(tenant_id, c["id"], prov, acc, rec))
    return n


def _returned(tenant_id):
    """Deleted customers who wrote again since."""
    conn, cur = _db()
    try:
        cur.execute("""SELECT a.contact_id FROM app_customers a JOIN wa_contacts c ON c.id=a.contact_id
                        WHERE a.tenant_id=%s AND a.connected AND a.state='deleted' AND (
                          EXISTS (SELECT 1 FROM wa_message_log m WHERE m.tenant_id=a.tenant_id AND m.direction='inbound' AND m.created_at>a.state_at
                                     AND NULLIF(m.customer_phone,'') IN (c.whatsapp_number, c.phone))
                          OR EXISTS (SELECT 1 FROM merchant_pipeline_leads l JOIN lead_qual_sources s ON s.lead_id=l.id
                                       JOIN chat_messages m ON m.tenant_id=a.tenant_id AND 'chat:'||m.session_id=s.source_key
                                      WHERE l.wa_contact_id=c.id AND m.role='user' AND m.created_at>a.state_at)
                          OR EXISTS (SELECT 1 FROM email_replies e LEFT JOIN merchant_pipeline_leads l ON l.id=e.lead_id
                                      WHERE e.tenant_id=a.tenant_id AND e.received_at>a.state_at AND (e.contact_id=c.id OR l.wa_contact_id=c.id))
                          OR EXISTS (SELECT 1 FROM quote_requests q JOIN merchant_pipeline_leads l ON l.id=q.lead_id
                                      WHERE l.wa_contact_id=c.id AND q.created_at>a.state_at))""", (tenant_id,))
        ids = [r["contact_id"] for r in cur.fetchall()]
    finally:
        cur.close(); conn.close()
    for i in ids:
        _back(tenant_id, i)
    return len(ids)


def _state(tenant_id, prov, acc, **kw) -> dict:
    conn, cur = _db()
    try:
        cur.execute("""INSERT INTO app_customer_sync (tenant_id, provider, account_id) VALUES (%s,%s,%s)
                       ON CONFLICT (tenant_id, provider) DO UPDATE SET account_id=EXCLUDED.account_id,
                           since=CASE WHEN app_customer_sync.account_id=EXCLUDED.account_id THEN app_customer_sync.since END,
                           full_at=CASE WHEN app_customer_sync.account_id=EXCLUDED.account_id THEN app_customer_sync.full_at END
                       RETURNING *""", (tenant_id, prov, acc))
        s = dict(cur.fetchone())
        if kw:
            cur.execute("UPDATE app_customer_sync SET " + ", ".join(f"{k}=%s" for k in kw) + " WHERE tenant_id=%s AND provider=%s",
                        [*kw.values(), tenant_id, prov])
        conn.commit()
        return s
    finally:
        cur.close(); conn.close()


def connections(tenant_id: int) -> dict:
    """Details stay read-only while their app is connected (also while it only needs signing in again). Once it is
    disconnected, or another account is chosen, they are PhiXtra's own again and holds end."""
    on = {}
    for p, a in A.APPS.items():
        import importlib
        k = importlib.import_module({"hubspot": "hubspot_link", "xero": "xero_link", "qbo": "qbo_link", "sage": "sage_link", "bc": "bc_link"}[p]).link_for(tenant_id)
        if k and k["status"] != "disconnected":
            on[p] = a.account(k)
    conn, cur = _db()
    try:
        cur.execute("SELECT DISTINCT provider, account_id, connected FROM app_customers WHERE tenant_id=%s", (tenant_id,))
        n = 0
        for r in cur.fetchall():
            ok = on.get(r["provider"]) == r["account_id"]
            if ok == r["connected"]:
                continue
            cur.execute("""UPDATE app_customers a SET connected=%s WHERE tenant_id=%s AND provider=%s AND account_id=%s RETURNING contact_id""",
                        (ok, tenant_id, r["provider"], r["account_id"]))
            for x in cur.fetchall():
                n += 1
                if not ok:
                    _release(cur, x["contact_id"])
        conn.commit()
    finally:
        cur.close(); conn.close()
    return on


def sync(tenant_id: int) -> str:
    """One business, one round. Returns what was done, for the log and the tests."""
    ensure()
    on = connections(tenant_id)
    _company_holds(tenant_id, on)
    resume(tenant_id)
    if not on:
        return "not connected"
    _returned(tenant_id)
    did = []
    main, _ = provider(tenant_id)
    for prov in on:
        app = A.APPS[prov]
        link = app.link(tenant_id)
        if not link:
            continue                             # needs signing in again: nothing to read
        acc = app.account(link)
        s = _state(tenant_id, prov, acc)
        if s["error_at"] and _now() - s["error_at"] < timedelta(minutes=2):
            continue
        try:
            rows, start = _rows(tenant_id, prov), _now()
            held = [r for r in rows if r["state"] in HOLD and r["contact_id"] in {h["contact_id"] for h in _rows(tenant_id, prov, only="held")}]
            if held and prov != "xero":              # Xero lists them with what changed, archived and restored too
                refresh(tenant_id, prov, link, held)               # the business may just have restored them
            if prov != main and not rows:
                continue
            if prov != "hubspot" and (not s["since"] or start - s["since"] > (XERO_POLL if prov == "xero" else POLL)):
                n = _changed(tenant_id, prov, link, acc, s["since"] - timedelta(minutes=2) if s["since"] else None)
                if not s["since"] and prov == main:                 # just compared with every customer in the app
                    _checked(tenant_id, prov, acc, _unlinked(tenant_id)) if _unlinked(tenant_id) else None
                _state(tenant_id, prov, acc, since=start)
                did.append(f"{prov} changed {n}")
            if prov == main and _find_new(tenant_id, prov, link, acc):
                did.append(f"{prov} found")
            if not s["full_at"] or start - s["full_at"] > (XERO_FULL if prov == "xero" else FULL_SLOW if prov == "sage" or len(rows) > 1000 else FULL):
                did.append(f"{prov} full {refresh(tenant_id, prov, link, _rows(tenant_id, prov))}")
                _state(tenant_id, prov, acc, full_at=start)
            if s["error"]:
                _state(tenant_id, prov, acc, error=None, error_at=None)
        except Exception as e:
            print(f"⚠️ customer sync {prov} {tenant_id}:", e)
            _state(tenant_id, prov, acc, error=str(e)[:300], error_at=_now())
    return ", ".join(did)


def told(prov: str, account: str, ids: list):
    """The app itself said these customers changed (HubSpot's change feed, Xero and QuickBooks webhooks)."""
    ids = [str(i) for i in dict.fromkeys(ids) if i]
    if not ids or not account:
        return 0
    ensure()
    conn, cur = _db()
    try:
        cur.execute("""SELECT DISTINCT tenant_id FROM app_customers WHERE provider=%s AND account_id=%s AND connected
                          AND (ext_id = ANY(%s) OR company_ext_id = ANY(%s))""", (prov, str(account), ids, ids))
        tids = [r["tenant_id"] for r in cur.fetchall()]
    finally:
        cur.close(); conn.close()
    n = 0
    for t in tids:
        try:
            link = A.APPS[prov].link(t)
            if link:
                n += refresh(t, prov, link, _rows(t, prov, ext=ids))
        except Exception as e:
            print(f"⚠️ customer sync {prov} {t} told:", e)
    return n


def merged(prov: str, account: str, old_id: str, new_id: str):
    """QuickBooks: two customers became one. The old id would only look inactive."""
    ensure()
    conn, cur = _db()
    try:
        cur.execute("UPDATE app_customers SET ext_id=%s WHERE provider=%s AND account_id=%s AND ext_id=%s", (str(new_id), prov, str(account), str(old_id)))
        conn.commit()
    finally:
        cur.close(); conn.close()
    return told(prov, account, [new_id])


def hubspot_ids(event: dict) -> list:
    """Every contact or company id one event of HubSpot's change feed names (a merge names the old ones too)."""
    out = []

    def walk(k, v):
        if isinstance(v, dict):
            for a, b in v.items():
                walk(a, b)
        elif isinstance(v, list):
            for b in v:
                walk(k, b)
        elif "objectid" in str(k).lower() and str(v).isdigit():
            out.append(str(v))
    walk("", event)
    return out


_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="customer-sync")


def tell(prov, account, ids):
    """told(), without keeping the app or the change feed waiting."""
    _pool.submit(told, prov, account, ids)


def _tenants() -> list:
    import crm_mirror as M
    ids = set()
    with M.db(system=True) as (_, cur):
        cur.execute("SELECT tenant_id FROM connections WHERE status<>'disconnected' UNION SELECT tenant_id FROM app_customers WHERE connected")
        ids |= {r["tenant_id"] for r in cur.fetchall()}
        for t in ("xero_links", "qbo_links", "sage_links", "bc_links"):
            cur.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (t,))
            if cur.fetchone()["ok"]:
                cur.execute(f"SELECT tenant_id FROM {t} WHERE status<>'disconnected'")
                ids |= {r["tenant_id"] for r in cur.fetchall()}
    return sorted(ids)


_running = {}


def _round(t):
    lock = None
    try:
        lock = get_db_connection()               # one round per business at a time, whichever worker
        lock.autocommit = True
        c = lock.cursor()
        c.execute("SELECT pg_try_advisory_lock(%s, %s)", (LOCK_ROUND, t))
        if not c.fetchone()[0]:
            return
        did = sync(t)
        if did and did != "not connected" and not did.endswith(" 0"):
            print(f"   [CUSTOMER SYNC] tenant={t} {did}")
    except Exception as e:
        print(f"⚠️ customer sync {t}:", e)
    finally:
        if lock:
            lock.close()


def _loop():
    time.sleep(40)
    while True:
        conn = None
        try:
            ensure()
            conn = get_db_connection()
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_LOOP,))
            while cur.fetchone()[0]:             # this worker does it for all businesses
                for t in _tenants():
                    if not (_running.get(t) and not _running[t].done()):
                        _running[t] = _pool.submit(_round, t)
                time.sleep(TICK)
                cur.execute("SELECT true")       # still holding the lock?
        except Exception as e:
            print("⚠️ customer sync loop:", e)
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass
        time.sleep(TICK)


def start():
    import os
    if os.getenv("CUSTOMER_SYNC", "on") != "off" and not getattr(threading, "_phixtra_customer_sync", False):
        threading._phixtra_customer_sync = True  # type: ignore[attr-defined]
        threading.Thread(target=_loop, daemon=True).start()


# ── for the pages ───────────────────────────────────────────────────────────

def _view(r, prov_now=None, adds=False) -> dict:
    """How one customer's details look: the label, its tip and which details are read-only."""
    if r and r["connected"] and r["state"] != "new":
        n, w = NAMES[r["provider"]], STATE_WORD.get(r["state"])
        return {"app": n, "locked": list(r["fields"] or []), "state": r["state"], "colour": "#c81e1e" if w else A.COLOURS[r["provider"]],
                "label": f"{w} in {n}" if w else f"From {n}", "gone": bool(w), "url": r["url"] if r["state"] != "deleted" else None,
                "record": A.RECORD[r["provider"]], "at": r["changed_at"], "state_at": r["state_at"], "note": "",
                "ro": f"Read-only: the last detail received from {n}." if w else f"Read-only: change it in {n}.",
                "tip": (f"This customer is {w.lower()} in {n}. Their messages and quotations are kept in PhiXtra." if w else
                        f"These details come from {n}. When someone changes them there, they change here too.")}
    n = NAMES.get(prov_now)
    note = "" if not n or not adds else (
        f"Deleted in {n}, then wrote again: treated as a new customer. They are added to {n} again only when a quotation is drafted."
        if r and r["state"] == "new" and r["connected"] else f"New customer. They are added to {n} only when a quotation is drafted.")
    return {"app": "", "locked": [], "state": "", "colour": "", "label": "PhiXtra", "gone": False, "url": None, "record": "", "at": None,
            "note": note, "ro": "", "tip": f"This customer is not in {n} yet, so their details are kept in PhiXtra." if n else "Customer details are kept in PhiXtra."}


def any_app(tenant_id: int) -> bool:
    """Is any app connected (also one that only needs signing in again, and Excel or Google Sheets)? Without one,
    All Contacts has no "Details from" column (26 Dec 2026, owner)."""
    import importlib
    for m in ("hubspot_link", "xero_link", "qbo_link", "sage_link", "bc_link", "excel_link", "gsheets_link") if A.all_apps() else tuple(f"{p}_link" for p in A.APPS):
        try:
            k = importlib.import_module(m).link_for(tenant_id)
            if k and k["status"] != "disconnected":
                return True
        except Exception as e:
            print(f"⚠️ customer sync {m} {tenant_id}:", e)
    return False


def views(tenant_id: int, contact_ids: list) -> dict:
    """{contact id: _view} for a list of contacts."""
    ensure()
    p, _ = provider(tenant_id)
    adds = p in ("hubspot", "bc")                # is a new customer added there with the draft? (as in add_at_draft)
    if p == "xero":
        import xero_link as X
        adds = X.quotes_via_xero(tenant_id)
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM app_customers WHERE tenant_id=%s AND contact_id = ANY(%s)", (tenant_id, list(contact_ids) or [0]))
        rows = {r["contact_id"]: r for r in cur.fetchall()}
    finally:
        cur.close(); conn.close()
    return {i: _view(rows.get(i), p, adds) for i in contact_ids}


def page(tenant_id: int, contact_id: int) -> dict:
    """One contact's page: _view plus the holds and the Activity lines."""
    v = dict(views(tenant_id, [contact_id])[contact_id])
    conn, cur = _db()
    try:
        cur.execute("""SELECT h.state, h.provider, h.company, a.url, r.ref_no, r.id AS request_id, COALESCE(NULLIF(c.contact_person,''),
                              NULLIF(c.display_name,''), 'The customer') AS person
                         FROM quote_holds h JOIN quote_requests r ON r.id=h.request_id JOIN wa_contacts c ON c.id=h.contact_id
                         LEFT JOIN app_customers a ON a.contact_id=h.contact_id
                        WHERE h.contact_id=%s AND h.tenant_id=%s AND h.released_at IS NULL AND r.status='to_quote' ORDER BY r.id""", (contact_id, tenant_id))
        v["holds"] = [_hold_view(h) for h in cur.fetchall()]
        cur.execute("SELECT what, created_at FROM app_customer_events WHERE contact_id=%s AND tenant_id=%s ORDER BY id DESC LIMIT 100", (contact_id, tenant_id))
        v["events"] = cur.fetchall()
    finally:
        cur.close(); conn.close()
    return v


_LOCK = ("app", "locked", "url", "ro", "label", "tip", "record", "gone")


def lock_rows(tenant_id: int) -> dict:
    """{contact id: what is read-only in the windows that edit a deal of theirs}."""
    ensure()
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM app_customers WHERE tenant_id=%s AND connected AND state<>'new'", (tenant_id,))
        return {r["contact_id"]: {k: v for k, v in _view(r).items() if k in _LOCK} for r in cur.fetchall()}
    finally:
        cur.close(); conn.close()


def company_lock(tenant_id: int, company_id: int):
    """What is read-only on a company, or None: its name and address, when a customer in it comes from the app."""
    ensure()
    conn, cur = _db()
    try:
        cur.execute("""SELECT a.* FROM app_customers a JOIN wa_contacts c ON c.id=a.contact_id
                        WHERE c.company_id=%s AND c.tenant_id=%s AND a.connected AND a.state<>'new' AND 'company'=ANY(a.fields)
                        ORDER BY a.state='active' DESC, a.contact_id LIMIT 1""", (company_id, tenant_id))
        r = cur.fetchone()
    finally:
        cur.close(); conn.close()
    return dict({k: v for k, v in _view(r).items() if k in _LOCK}, locked=["company", "address"]) if r else None
