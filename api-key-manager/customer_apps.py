"""
customer_apps.py: how customers are read from each connected app (26 Dec 2026).

One small reader per app, all with the same four functions, so customer_sync.py treats every
app alike. They only READ. Each reader gives a customer as:
  {id, state, company, person, phone, email, address{addr_*}, category, employees, url,
   company_id, merged_into, phones}
state: active, or what the app calls a customer who can't be used: deleted, archived (Xero),
inactive (QuickBooks, Sage), blocked (Business Central).

  link(tenant_id)          the working connection, or None
  account(link)            the account in the app: another account means other customers
  by_ids(link, ids)        {id: customer, or None when it no longer exists}
  changed(link, since)     customers changed after `since` (all of them when None)
  find(link, email, phones)   the customer for these details, or None
  by_name(link, company)   the customers with this company name (only to put a quotation on hold; not HubSpot)
"""
import os
import re
from datetime import datetime, timezone

import portal_address as _addr

NAMES = {"hubspot": "HubSpot", "xero": "Xero", "qbo": "QuickBooks", "sage": "Sage", "bc": "Business Central"}
COLOURS = {"hubspot": "#ff7a59", "xero": "#13b5ea", "qbo": "#2ca01c", "sage": "#00a65a", "bc": "#0b7a83"}
RECORD = {"hubspot": "contact and company", "xero": "contact", "qbo": "customer", "sage": "contact", "bc": "customer"}
_FIVE = ["company", "person", "phone", "email", "address"]
# The details that come from the app; the others stay PhiXtra's own.
FIELDS = {"hubspot": _FIVE + ["category", "employees"], "xero": _FIVE, "qbo": _FIVE, "sage": _FIVE,
          "bc": ["company", "phone", "email", "address"]}


def digits(v) -> str:
    d = re.sub(r"\D", "", str(v or ""))
    return d[2:] if d.startswith("00") else d


def _t(v, n=200) -> str:
    return " ".join(str(v or "").split())[:n]


def _address(street, city, region, postcode, country) -> dict:
    """The app's address in PhiXtra's five boxes. {} when the app has none."""
    iso = _addr.match_country(_t(country))
    a = {"addr_street": _t(street, 255), "addr_city": _t(city, 120),
         "addr_state": _addr.match_state(iso, _t(region)) or _t(region, 120),
         "addr_country": iso or "", "addr_postcode": _t(postcode, 20)}
    if country and not iso:                      # a country PhiXtra doesn't know by name: still shown
        a["addr_state"] = _t(", ".join(x for x in (a["addr_state"], _t(country)) if x), 120)
    return a if any(a.values()) else {}


def _rec(**k) -> dict:
    r = dict({"state": "active", "company": "", "person": "", "phone": "", "email": "", "address": {}, "category": "",
              "employees": "", "url": "", "company_id": None, "merged_into": None, "phones": []}, **k)
    r["id"] = str(r["id"])
    r["email"] = _t(r["email"]).lower()
    if r["company"] and r["company"].lower() == r["person"].lower():
        r["company"] = ""                        # a private person: the app's record name is the person
    r["phones"] = [d for d in {digits(p) for p in [r["phone"], *r["phones"]]} if len(d) >= 7]
    return r


def _pick(recs: list, email: str, phones: list):
    """The one customer for these details: by email, then by full phone number. Never by
    company name (26 Dec 2026, owner): someone else at that company is another customer.
    Active before removed; two different ones for the same phone number = none (never guessed)."""
    def best(rs, one=False):
        live = [r for r in rs if r["state"] == "active"] or rs
        return live[0] if live and (not one or len({r["id"] for r in live}) == 1) else None
    email, want = (email or "").strip().lower(), {digits(p) for p in phones or [] if len(digits(p)) >= 8}
    return ((email and best([r for r in recs if r["email"] == email]))
            or (want and best([r for r in recs if want & set(r["phones"])], one=True)) or None)


def _named(recs: list, company: str) -> list:
    """The ones with exactly this company name. A private person's record has no company name."""
    want = _t(company).lower()
    return [r for r in recs if want and r["company"].lower() == want and not r["merged_into"]]


def _chunks(ids, n):
    ids = [str(i) for i in dict.fromkeys(ids) if i]
    return [ids[i:i + n] for i in range(0, len(ids), n)]


# ── HubSpot ─────────────────────────────────────────────────────────────────

class hubspot:
    CONTACT = ["firstname", "lastname", "email", "phone", "mobilephone", "company", "associatedcompanyid", "address",
               "city", "state", "zip", "country"]
    COMPANY = ["name", "address", "address2", "city", "state", "zip", "country", "industry", "numberofemployees"]
    _industry = {}

    @staticmethod
    def link(tenant_id):
        import hubspot_link as H
        return H.active_link(tenant_id)

    @staticmethod
    def account(link):
        return str(link.get("hub_id") or link.get("account_id") or "")

    @classmethod
    def _industries(cls, link) -> dict:
        import hubspot_link as H
        key = cls.account(link)
        if key not in cls._industry:
            try:
                d = H._call(link, "GET", "/crm/v3/properties/companies/industry")
                cls._industry[key] = {o["value"]: o.get("label") or o["value"] for o in d.get("options") or []}
            except H.HubSpotError:
                return {}
        return cls._industry[key]

    @classmethod
    def _make(cls, link, rows: list) -> dict:
        import hubspot_link as H
        cos = {}
        for ids in _chunks([(r.get("properties") or {}).get("associatedcompanyid") for r in rows], 100):
            d = H._call(link, "POST", "/crm/v3/objects/companies/batch/read",
                        body={"properties": cls.COMPANY, "inputs": [{"id": i} for i in ids]})
            cos.update({str(c["id"]): c.get("properties") or {} for c in d.get("results") or []})
        dom, out = ((link.get("settings") or {}).get("ui_domain") or "app.hubspot.com"), {}
        for r in rows:
            p = r.get("properties") or {}
            cid = str(p.get("associatedcompanyid") or "")
            co = cos.get(cid)
            a = _address(" ".join(x for x in ((co or {}).get("address"), (co or {}).get("address2")) if x),
                         *[(co or {}).get(k) for k in ("city", "state", "zip", "country")]) \
                or _address(*[p.get(k) for k in ("address", "city", "state", "zip", "country")])
            ind = (co or {}).get("industry") or ""
            emp = str((co or {}).get("numberofemployees") or "")
            out[str(r["id"])] = _rec(
                id=r["id"], company=_t((co or {}).get("name") or p.get("company")),
                person=_t(f"{p.get('firstname') or ''} {p.get('lastname') or ''}"), email=p.get("email"),
                phone=_t(p.get("phone") or p.get("mobilephone"), 40), phones=[p.get("phone"), p.get("mobilephone")],
                address=a, category=_t(cls._industries(link).get(ind, ind.replace("_", " ").capitalize()) if ind else "", 120),
                employees=emp[:-2] if emp.endswith(".0") else emp[:40], company_id=cid if co else None,
                url=f"https://{dom}/contacts/{cls.account(link)}/record/0-1/{r['id']}")
        return out

    @classmethod
    def by_ids(cls, link, ids):
        import hubspot_link as H
        out, rows = {}, []
        for part in _chunks(ids, 100):
            d = H._call(link, "POST", "/crm/v3/objects/contacts/batch/read",
                        body={"properties": cls.CONTACT, "inputs": [{"id": i} for i in part]})
            got = {str(r["id"]): r for r in d.get("results") or []}
            for i in part:
                r = got.get(i)
                if not r:                        # deleted, or merged into another contact
                    try:
                        r = H._call(link, "GET", f"/crm/v3/objects/contacts/{i}", params={"properties": ",".join(cls.CONTACT)})
                    except H.HubSpotError as e:
                        if e.code != "missing":
                            raise
                        out[i] = None
                        continue
                rows.append((i, r))
        made = cls._make(link, [r for _, r in rows])
        for i, r in rows:
            rec = made[str(r["id"])]
            out[i] = dict(rec, merged_into=rec["id"]) if rec["id"] != i else rec
        return out

    @staticmethod
    def changed(link, since):
        return []                                # HubSpot's change feed says which contacts changed (hubspot_mirror.py)

    @classmethod
    def _search(cls, link, prop, values) -> list:
        import hubspot_link as H
        rows = []
        for part in _chunks(values, 90):
            rows += H._call(link, "POST", "/crm/v3/objects/contacts/search", body={
                "filterGroups": [{"filters": [{"propertyName": prop, "operator": "IN", "values": part}]}],
                "properties": cls.CONTACT, "limit": 100}).get("results") or []
        return rows

    @classmethod
    def find_many(cls, link, people: list) -> dict:
        """people: [{key, email, phones}] → {key: customer}, in as few searches as possible."""
        import hubspot_link as H
        rows = {str(r["id"]): r for r in cls._search(link, "email", [p["email"].lower() for p in people if p.get("email")])}
        nums = {digits(n) for p in people for n in p.get("phones") or [] if len(digits(n)) >= 8}
        if nums:
            for prop in ("phone", "mobilephone"):
                rows.update({str(r["id"]): r for r in cls._search(link, prop, [v for n in nums for v in ("+" + n, n)])})
            try:      # HubSpot's own searchable form: the number without its country code
                rows.update({str(r["id"]): r for r in cls._search(
                    link, "hs_searchable_calculated_phone_number", [n[k:] for n in nums for k in (1, 2, 3) if len(n[k:]) >= 7])})
            except H.HubSpotError as e:
                if e.code != "bad":
                    raise
        recs = list(cls._make(link, list(rows.values())).values()) if rows else []
        out = {p["key"]: _pick(recs, p.get("email"), p.get("phones")) for p in people}
        return {k: v for k, v in out.items() if v}

    @classmethod
    def find(cls, link, email, phones):
        return cls.find_many(link, [{"key": 1, "email": email or "", "phones": phones}]).get(1)


# ── Xero ────────────────────────────────────────────────────────────────────

class xero:
    @staticmethod
    def link(tenant_id):
        import xero_link as X
        k = X.link_for(tenant_id)
        return k if k and k["status"] == "active" and k.get("xero_tenant_id") else None

    @staticmethod
    def account(link):
        return str(link.get("xero_tenant_id") or "")

    @staticmethod
    def _make(c) -> dict:
        def num(p):
            n = " ".join(x for x in (p.get("PhoneAreaCode"), p.get("PhoneNumber")) if x)
            cc = digits(p.get("PhoneCountryCode"))
            return (f"+{cc} {n}" if cc and n else n).strip()
        ph = {p.get("PhoneType"): num(p) for p in c.get("Phones") or []}
        ad = {a.get("AddressType"): a for a in c.get("Addresses") or []}
        a = {}
        for k in ("STREET", "POBOX"):
            x = ad.get(k) or {}
            a = a or _address(", ".join(x[f"AddressLine{i}"] for i in (1, 2, 3, 4) if x.get(f"AddressLine{i}")),
                              x.get("City"), x.get("Region"), x.get("PostalCode"), x.get("Country"))
        st = (c.get("ContactStatus") or "ACTIVE").upper()
        return _rec(id=c["ContactID"], state="active" if st == "ACTIVE" else "archived", company=_t(c.get("Name")),
                    person=_t(f"{c.get('FirstName') or ''} {c.get('LastName') or ''}"), email=c.get("EmailAddress"),
                    phone=next((ph[k] for k in ("DEFAULT", "MOBILE", "DDI") if ph.get(k)), ""), phones=list(ph.values()),
                    address=a, merged_into=c.get("MergedToContactID") or None,
                    url=f"https://go.xero.com/Contacts/View/{c['ContactID']}")

    @classmethod
    def by_ids(cls, link, ids):
        import xero_link as X
        out = {}
        for part in _chunks(ids, 40):
            d = X._call(link, "GET", "/Contacts", params={"IDs": ",".join(part), "includeArchived": "true"})
            got = {c["ContactID"]: cls._make(c) for c in d.get("Contacts") or []}
            out.update({i: got.get(i) for i in part})
        return out

    @classmethod
    def changed(cls, link, since):
        import xero_link as X
        out = []
        for page in range(1, 501):
            d = X._call(link, "GET", "/Contacts", params={"page": page, "includeArchived": "true"}, since=since)
            rows = d.get("Contacts") or []
            out += [cls._make(c) for c in rows]
            if len(rows) < 100:
                break
        return out

    @classmethod
    def find(cls, link, email, phones):
        import xero_link as X
        recs = []
        if email:
            d = X._call(link, "GET", "/Contacts", params={
                "where": f'EmailAddress!=null&&EmailAddress.ToLower()=="{X._q(email.strip().lower())}"', "includeArchived": "true"})
            recs = [cls._make(c) for c in d.get("Contacts") or []]
        found = _pick(recs, email, phones)
        if not found:                             # then by phone number, as for HubSpot (28 Dec 2026)
            import xero_items
            cid = xero_items.contact_by_phone(link, phones)
            found = cls.by_ids(link, [cid]).get(cid) if cid else None
        return found

    @classmethod
    def by_name(cls, link, company):
        import xero_link as X
        d = X._call(link, "GET", "/Contacts", params={"where": f'Name.ToLower()=="{X._q(_t(company).lower())}"', "includeArchived": "true"})
        return _named([cls._make(c) for c in d.get("Contacts") or []], company)


# ── QuickBooks ──────────────────────────────────────────────────────────────

class qbo:
    ANY = " and Active in (true, false)"

    @staticmethod
    def link(tenant_id):
        import qbo_link as Q
        k = Q.link_for(tenant_id)
        return k if k and k["status"] == "active" and k.get("realm_id") else None

    @staticmethod
    def account(link):
        return str(link.get("realm_id") or "")

    @staticmethod
    def _make(c) -> dict:
        import qbo_link as Q
        off = c.get("Active") is False
        clean = lambda v: re.sub(r"\s*\(deleted\)\s*$", "", _t(v)) if off else _t(v)          # noqa: E731
        ph = [(c.get(k) or {}).get("FreeFormNumber") for k in ("PrimaryPhone", "Mobile", "AlternatePhone")]
        a = {}
        for k in ("BillAddr", "ShipAddr"):
            x = c.get(k) or {}
            a = a or _address(", ".join(x[f"Line{i}"] for i in (1, 2, 3) if x.get(f"Line{i}")), x.get("City"),
                              x.get("CountrySubDivisionCode"), x.get("PostalCode"), x.get("Country"))
        return _rec(id=c["Id"], state="inactive" if off else "active", company=clean(c.get("CompanyName") or c.get("DisplayName")),
                    person=_t(f"{c.get('GivenName') or ''} {c.get('FamilyName') or ''}"),
                    email=((c.get("PrimaryEmailAddr") or {}).get("Address") or "").split(",")[0],
                    phone=next((_t(p, 40) for p in ph if p), ""), phones=ph, address=a,
                    url=f"{Q.app_base()}/app/customerdetail?nameId={c['Id']}")

    @classmethod
    def _query(cls, link, where, any_=ANY) -> list:
        import qbo_link as Q
        out = []
        for start in range(1, 50001, 500):
            rows = Q._query(link, f"select * from Customer where {where}{any_} startposition {start} maxresults 500").get("Customer") or []
            out += [cls._make(c) for c in rows]
            if len(rows) < 500:
                break
        return out

    @classmethod
    def by_ids(cls, link, ids):
        out = {}
        for part in _chunks(ids, 40):
            got = {r["id"]: r for r in cls._query(link, "Id in (" + ", ".join(f"'{re.sub(r'[^0-9]', '', i)}'" for i in part) + ")")}
            out.update({i: got.get(i) for i in part})
        return out

    @classmethod
    def changed(cls, link, since):
        t = (since or datetime(2000, 1, 1, tzinfo=timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return cls._query(link, f"Metadata.LastUpdatedTime >= '{t}'")

    @classmethod
    def find(cls, link, email, phones):
        import qbo_link as Q
        recs = cls._query(link, f"PrimaryEmailAddr = '{Q._s(email)}'") if email else []
        return _pick(recs, email, phones)

    @classmethod
    def by_name(cls, link, company):
        import qbo_link as Q
        off = _named(cls._query(link, "Active = false", ""), company)      # compared here: capital letters don't matter
        if not off:
            return []
        n = Q._s(off[0]["company"][:100])
        return off + _named(cls._query(link, f"DisplayName = '{n}'", "") + cls._query(link, f"CompanyName = '{n}'", ""), company)


# ── Sage ────────────────────────────────────────────────────────────────────

class sage:
    @staticmethod
    def link(tenant_id):
        import sage_link as S
        k = S.link_for(tenant_id)
        return k if k and k["status"] == "active" and k.get("business_id") else None

    @staticmethod
    def account(link):
        return str(link.get("business_id") or "")

    @staticmethod
    def _make(c) -> dict:
        m, a = c.get("main_contact_person") or {}, c.get("main_address") or {}
        word = lambda v: str((v.get("id") if isinstance(v, dict) else v) or "").lower()          # noqa: E731
        state = ("deleted" if c.get("deleted_at") else
                 "inactive" if c.get("active") is False or c.get("is_active") is False or word(c.get("status")) == "inactive"
                 else "active")
        ctry = a.get("country") or {}
        return _rec(id=c["id"], state=state, company=_t(c.get("name") or c.get("displayed_as")), person=_t(m.get("name")),
                    email=c.get("email") or m.get("email"),
                    phone=_t(m.get("telephone") or m.get("mobile") or c.get("telephone") or c.get("mobile"), 40),
                    phones=[m.get("telephone"), m.get("mobile"), c.get("telephone"), c.get("mobile")],
                    address=_address(", ".join(x for x in (a.get("address_line_1"), a.get("address_line_2")) if x), a.get("city"),
                                     a.get("region"), a.get("postal_code"),
                                     (ctry.get("displayed_as") or ctry.get("id")) if isinstance(ctry, dict) else ctry),
                    url=next((k.get("href") for k in c.get("links") or [] if k.get("rel") == "alternate"
                              and str(k.get("href")).startswith("https://")), ""))

    @classmethod
    def by_ids(cls, link, ids):
        import sage_link as S
        out = {}
        for i in dict.fromkeys(str(x) for x in ids):
            try:
                out[i] = cls._make(S._call(link, "GET", f"/contacts/{re.sub(r'[^A-Za-z0-9-]', '', i)}"))
            except S.SageError as e:
                if e.code != "gone":
                    raise
                out[i] = None
        return out

    @classmethod
    def _list(cls, link, **params) -> list:
        import sage_link as S
        out = []
        for page in range(1, 251):
            rows = S._items(S._call(link, "GET", "/contacts", params=dict(
                params, contact_type_id="CUSTOMER", attributes="all", items_per_page=200, page=page)))
            out += [cls._make(c) for c in rows]
            if len(rows) < 200:
                break
        return out

    @classmethod
    def changed(cls, link, since):
        p = {"updated_or_created_since": since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")} if since else {}
        return cls._list(link, **p)

    @classmethod
    def find(cls, link, email, phones):
        return _pick(cls._list(link, search=email.strip()), email, phones) if email else None

    @classmethod
    def by_name(cls, link, company):
        return _named(cls._list(link, search=_t(company)), company)


# ── Business Central ────────────────────────────────────────────────────────

class bc:
    @staticmethod
    def link(tenant_id):
        import bc_link as B
        return B.active_link(tenant_id)

    @staticmethod
    def account(link):
        return str((link.get("settings") or {}).get("company_id") or "")

    @staticmethod
    def _make(link, c) -> dict:
        import bc_link as B
        from urllib.parse import quote
        blocked = _t(str(c.get("blocked") or "").replace("_x0020_", " "))
        base = B.open_url(link)
        return _rec(id=c["id"], state="blocked" if blocked else "active", company=_t(c.get("displayName")),
                    email=(c.get("email") or "").split(";")[0], phone=_t(c.get("phoneNumber"), 40),
                    address=_address(", ".join(x for x in (c.get("addressLine1"), c.get("addressLine2")) if x), c.get("city"),
                                     c.get("state"), c.get("postalCode"), c.get("country")),
                    url=base + ("&" if "?" in base else "?") + "page=21&filter=" + quote(f"'No.' IS '{c.get('number') or ''}'"))

    @classmethod
    def _query(cls, link, flt=None) -> list:
        import bc_link as B
        return [cls._make(link, c) for c in B._all(link, "/customers", {"$filter": flt} if flt else None, pages=500)]

    @classmethod
    def by_ids(cls, link, ids):
        out = {}
        for part in _chunks(ids, 15):
            ok = [i for i in part if re.fullmatch(r"[0-9a-fA-F-]{36}", i)]
            got = {r["id"].lower(): r for r in cls._query(link, " or ".join(f"id eq {i}" for i in ok))} if ok else {}
            out.update({i: got.get(i.lower()) for i in part})
        return out

    @classmethod
    def changed(cls, link, since):
        return cls._query(link, "lastModifiedDateTime gt " + since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                          if since else None)

    @classmethod
    def find(cls, link, email, phones):
        import bc_link as B
        return _pick(cls._query(link, f"email eq {B._q(email.strip()[:100])}"), email, phones) if email else None

    @classmethod
    def by_name(cls, link, company):
        import bc_link as B
        n = _t(company)[:100]
        try:                                     # capital letters don't matter
            recs = cls._query(link, f"tolower(displayName) eq {B._q(n.lower())}")
        except B.BCError as e:
            if e.code != "bad":
                raise
            recs = cls._query(link, " or ".join(f"displayName eq {B._q(v)}" for v in dict.fromkeys((n, n.title(), n.upper()))))
        return _named(recs, company)


def all_apps() -> bool:
    """Released for HubSpot first (26 Dec 2026, owner). CONNECTED_APPS=all in the server settings switches on the other
    apps here, and for every other place products come from (quote_unavailable.py, quote_requests.items_for_lead)."""
    return os.getenv("CONNECTED_APPS", RELEASED).strip().lower() == "all"


RELEASED = "hubspot,xero"                        # Xero: 28 Dec 2026, owner


def released(app: str) -> bool:
    return all_apps() or app in [x.strip() for x in os.getenv("CONNECTED_APPS", RELEASED).lower().split(",")]


APPS = {k: v for k, v in {"hubspot": hubspot, "xero": xero, "qbo": qbo, "sage": sage, "bc": bc}.items() if released(k)}
