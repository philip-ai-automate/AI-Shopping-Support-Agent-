"""
sheet_columns.py: a connected sheet as the business built it (27 Dec 2026). Shared by excel_link.py and gsheets_link.py.

Owner, 27 Dec 2026: every column and heading comes in as it is in the sheet, nothing is mandatory or optional,
and the product table shows the business's own headings. PhiXtra works out which column is the product name and
which is the price; it asks one question ("Which price do you quote?") only when it can't tell.

  layout / pick     which tab, which row holds the headings, which column is the name, the price, ...
  follow            the sheet changed: a renamed column is followed; when it can't be, nothing is read and the
                    products stay as they were
  save              the rows → products, sheet_rows (every cell, for staff), product details (matching)
Costs, margins and prices other than the one quoted are for staff: they are only in sheet_rows, which your AI
Agent, the website and the buyer never read.
"""
import hashlib
import json
import re

import psycopg2.extras

from db import get_db_connection

SCAN = 20                     # rows looked at for the headings
MAX_AI_VALUE = 1000
_MONEY = re.compile(r"\b(?:prices?|pricing|costs?|costing|margins?|mark-?up|profits?|rrp|msrp|srp|retail|wholesale|trade"
                    r"|landed|purchase|buy(?:ing)?(?=\s+(?:rate|in\b)|$)|discounts?)\b", re.I)
_PRICE = re.compile(r"\b(?:prices?|rrp|msrp|srp|retail|wholesale|trade|rates?|amount)\b", re.I)
_NOT_PRICE = re.compile(r"\b(?:costs?|margins?|mark-?up|profits?|buy(?:ing)?|purchase|landed|total|value|vat|tax|date|updated|valid"
                        r"|changed|list name|code|currency|discounts?|break|group|band|type|per|unit of)\b", re.I)
_PER = re.compile(r"\bprices?\s+per\b", re.I)
_CODE = re.compile(r"\b(?:code|sku|part\s*(?:no|num|number|#)|item\s*(?:no|num|number|#|id)|product\s*(?:no|num|number|id)|ref|reference"
                   r"|article(?:\s*(?:no|number))?|barcode|ean|upc|gtin|model\s*(?:no|number))\b|^id$", re.I)
_STOCK = re.compile(r"^(?:in\s+)?stock(?:\s+(?:qty|quantity|level|on hand))?$|\bon hand\b|^(?:qty|quantity)(?:\s+(?:in stock|available|on hand))?$"
                    r"|^available(?:\s+(?:stock|qty|quantity))?$", re.I)
_IMAGE = re.compile(r"\b(?:images?|photos?|pictures?|pics?|img)\b", re.I)
_CATEGORY = re.compile(r"^(?:product\s+)?(?:category|group|type|range|department|family)$", re.I)
_NAMES = ("product name", "item name", "service name", "product", "products", "service", "services", "name", "title", "item",
          "items", "product description", "item description", "description", "model")
_NOT_NAME = re.compile(r"\b(?:code|sku|id|no|number|ref|type|category|group|range|image|photo|picture|url|link|supplier|brand|size|finish"
                       r"|colou?r|material|unit|stock|bin|location|notes?|date|customer|contact)\b", re.I)
# B2B price lists (27 Dec 2026): prices by quantity, smallest order, status, currency, VAT
_QTY = re.compile(r"\b(?:qty|quantity|quantities|min(?:imum)?|from|break|moq|units|pcs)\b", re.I)
_MAX = re.compile(r"\b(?:max(?:imum)?|to|up to|until)\b", re.I)
_TIER_PRICE = re.compile(r"\b(?:prices?|rates?|each|net)\b", re.I)
_TIER_NOT = re.compile(r"\b(?:costs?|margins?|mark-?up|profits?|buy(?:ing)?|purchase|landed|vat|tax|discounts?|total|date)\b|%", re.I)
_MOQ = re.compile(r"^(?:moq|min(?:imum)?\.?\s*order(?:\s*(?:qty|quantity))?|min(?:imum)?\.?\s*(?:qty|quantity)|smallest order)$", re.I)
_STATUS = re.compile(r"^(?:(?:product|item)\s+)?(?:status|state|availability)$|^(?:is\s+)?active\??$", re.I)
_CURRENCY = re.compile(r"^(?:price\s+)?(?:currency|ccy|curr)(?:\s+code)?$", re.I)
_VAT = re.compile(r"^(vat|gst|sales tax|tax)(?:\s*(?:rate|percent(?:age)?|%|\(%\)|code))*$|^(?:rate of )(vat|gst|tax)$", re.I)
_OFF = {"discontinued", "inactive", "obsolete", "archived", "withdrawn", "disabled", "deleted", "end of life", "eol", "not available",
        "no longer available", "unavailable", "deactivated", "off"}
_ON_REQUEST = re.compile(r"^(?:poa|p\.o\.a\.?|tbc|tba|call|(?:price\s+)?on\s+(?:request|application)|(?:please\s+)?(?:call|ask|enquire)(?:\s+us)?|"
                         r"request a quote|quote)$", re.I)
_SPAN = re.compile(r"(\d[\d,]*)\s*(?:-|–|—|to)\s*(\d[\d,]*)|(\d[\d,]*)\s*(?:\+|plus\b|or more\b|and (?:over|above|more|up)\b)|@\s*(\d[\d,]*)", re.I)
_ready = False


class SheetProblem(Exception):
    """The sheet can't be read the way it is now: the message says why and what to do."""


def ensure_tables():
    global _ready
    if _ready:
        return
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SET lock_timeout = '5s'")
        cur.execute("""CREATE TABLE IF NOT EXISTS sheet_rows (
                           tenant_id  INTEGER NOT NULL,
                           source_ref VARCHAR(120) NOT NULL,
                           data       JSONB NOT NULL DEFAULT '{}'::jsonb,
                           PRIMARY KEY (tenant_id, source_ref))""")
        conn.commit()
        _ready = True
    except Exception as e:
        conn.rollback()
        print("⚠️ sheet_rows table:", e)
    finally:
        cur.close(); conn.close()


# ── the sheet's own headings ────────────────────────────────────────────────

def _letter(i: int) -> str:
    out, i = "", i + 1
    while i:
        i, r = divmod(i - 1, 26)
        out = chr(65 + r) + out
    return out


def heads(rows: list, header_row: int) -> list:
    """The headings by position; "" for an empty column. Two columns with the same heading are kept apart
    ("Size", "Size (2)"); a column with values but no heading is called by its letter ("Column D")."""
    if header_row < 1 or len(rows) < header_row:
        return []
    top, below = rows[header_row - 1], rows[header_row:]
    width = max([len(top)] + [len(r) for r in below[:500]])
    out, used = [], set()
    for i in range(width):
        h = re.sub(r"\s+", " ", top[i] if i < len(top) else "").strip()[:200]
        if not h and any(len(r) > i and r[i] for r in below):
            h = f"Column {_letter(i)}"
        base, n = h, 1
        while h and h.lower() in used:
            n += 1
            h = f"{base} ({n})"
        used.add(h.lower())
        out.append(h)
    return out


def records(rows: list, header_row: int, limit: int) -> list:
    """Rows under the headings as {heading: text}; blank rows left out."""
    hs, out = heads(rows, header_row), []
    for n, row in enumerate(rows[header_row:], start=header_row + 1):
        rec = {h: (row[i] if i < len(row) else "") for i, h in enumerate(hs) if h}
        if any(rec.values()):
            rec["__row"] = n
            out.append(rec)
    return out[:limit]


def _number(v) -> bool:
    return bool(re.fullmatch(r"[^\w]*(?:[A-Z]{3}\s*)?-?[\d.,\s]+%?[^\w]*", v or "", re.I)) and any(c.isdigit() for c in v)


def layout(book: dict, sheet: str = "") -> tuple:
    """(tab, row with the headings): the row that looks most like headings, on the tab that looks most like
    a product list. Only the given tab when one is given."""
    best = None
    for order, (name, rows) in enumerate(book.items()):
        if sheet and name != sheet:
            continue
        for i, row in enumerate(rows[:SCAN]):
            cells = [c for c in row if c]
            words = [c for c in cells if not _number(c) and len(c) <= 60]
            if not words or len(words) < len(cells) * 0.7 or not any(any(r) for r in rows[i + 1:]):
                continue
            known = sum(bool(c.lower().strip() in _NAMES or _PRICE.search(c) or _CODE.search(c) or _STOCK.search(c) or _CATEGORY.search(c))
                        for c in words)
            under = rows[i + 1] if len(rows) > i + 1 else []
            score = (known * 5 + min(len(words), 12) + (2 if any(_number(c) for c in under) else 0), -order, -i)
            if best is None or score > best[0]:
                best = (score, name, i + 1)
    if best:
        return best[1], best[2]
    first = sheet if sheet in book else next((n for n, r in book.items() if any(any(x) for x in r)), next(iter(book), ""))
    return first, 1


# ── which column is which ───────────────────────────────────────────────────

def _values(recs: list, h: str) -> list:
    return [r.get(h) or "" for r in recs[:500] if r.get(h)]


def prices(hs: list, recs: list) -> list:
    """The columns that may hold the price the business quotes."""
    import price_list_read
    out = []
    for h in hs:
        if not h or not _PRICE.search(h) or (_NOT_PRICE.search(h) and not (_PER.search(h) and not re.search(r"cost|total|vat|buy", h, re.I))):
            continue
        vs = _values(recs, h)
        if any(price_list_read.read_price(v) for v in vs):
            out.append(h)
    return out


def numbers(hs: list, recs: list) -> list:
    """Columns of numbers: offered when no heading says "price"."""
    import price_list_read
    return [h for h in hs if h and not _STOCK.search(h) and not _CODE.search(h)
            and sum(bool(price_list_read.read_price(v)) for v in _values(recs, h)) * 2 > len(_values(recs, h)) > 0]


def _text_like(vs: list) -> bool:
    """Words, not codes: most values have letters and a space, or no digits."""
    good = sum(bool(re.search(r"[^\W\d_]{2}", v)) and (" " in v.strip() or not re.search(r"\d", v)) for v in vs)
    return bool(vs) and good * 2 >= len(vs)


# ── prices by quantity ──────────────────────────────────────────────────────

def _count(v):
    """A whole quantity, or None."""
    t = re.sub(r"\s*(?:\+|pcs|pc|units?|each)$", "", (v or "").strip().lower()).replace(",", "").strip()
    try:
        f = float(t)
    except ValueError:
        return None
    return int(f) if f == int(f) and 0 < f < 10 ** 9 else None


def tier_columns(hs: list, recs: list) -> list:
    """The columns that together are prices by quantity, smallest quantity first: [{"price", "qty", "max", "from", "to"}].
      "Tier 1 Min Qty" + "Tier 1 Unit Price", "Qty 1" + "Price 1", "Break 2 Qty" + "Break 2 Price"   (paired by number)
      "1-9", "Price 10-49", "50+", "100 or more", "Price @ 100"                                     (quantity in the heading)
    [] when the sheet has none. One pair alone is not a tier list."""
    import price_list_read
    priced = lambda h: any(price_list_read.read_price(v) for v in _values(recs, h))     # noqa: E731
    qty, top, price = {}, {}, {}
    for h in hs:
        nums = re.findall(r"(?<![\d.])\d+(?![\d.])", h or "")
        if len(nums) != 1 or _SPAN.search(h) or _TIER_NOT.search(h):
            continue
        n, isq = int(nums[0]), bool(_QTY.search(h))
        if _TIER_PRICE.search(h) and not isq or (_TIER_PRICE.search(h) and re.search(r"price", h, re.I) and not re.search(r"qty|quantity|min", h, re.I)):
            price.setdefault(n, h)
        elif _MAX.search(h) and (isq or re.search(r"tier|break|level|band", h, re.I)) and not re.search(r"\bmin", h, re.I):
            top.setdefault(n, h)
        elif isq:
            qty.setdefault(n, h)
    both = [n for n in sorted(price) if n in qty]
    if len(both) > 1 and any(priced(price[n]) for n in both) and any(_count(v) for n in both for v in _values(recs, qty[n])):
        return [{"price": price[n], "qty": qty[n], "max": top.get(n, ""), "from": None, "to": None} for n in both]
    out = []
    for h in hs:
        m = _SPAN.search(h or "")
        rest = re.sub(r"[^a-z ]", " ", (h[:m.start()] + " " + h[m.end():]).lower()) if m else "x"
        if not m or _TIER_NOT.search(h) or not (_TIER_PRICE.search(rest) or not re.sub(r"\b(?:qty|quantity|units?|pcs|pieces|off|gbp|usd|tier|break|band|order|orders|of|for)\b", "", rest).strip()):
            continue
        a, b = _count(m[1] or m[3] or m[4]), _count(m[2]) if m[2] else None
        if a is None and (m[1] or "").strip() == "0":
            a = 1
        if a and (b is None or b >= a) and not (1900 < a < 2100) and (priced(h) or not _values(recs, h)):
            out.append({"price": h, "qty": "", "max": "", "from": a, "to": b})
    out.sort(key=lambda t: t["from"])
    fine = len(out) > 1 and len({t["from"] for t in out}) == len(out) and any(priced(t["price"]) for t in out) \
        and all(x["to"] is None or x["to"] < y["from"] for x, y in zip(out, out[1:]))
    return out if fine else []


def tier_heads(tiers) -> set:
    return {t[k] for t in tiers or [] for k in ("price", "qty", "max") if t.get(k)}


def _exact(v) -> str:
    """The price as in the sheet, every decimal, as text."""
    from decimal import Decimal
    return format(Decimal(repr(float(v))).normalize(), "f")


def row_price(rec: dict, cmap: dict) -> tuple:
    """(price or None, tiers or None, what is wrong or "", is it on request) of one row. Nothing is ever guessed or made £0.00."""
    import price_list_read
    read = price_list_read.read_price
    cell = lambda h: (rec.get(h) or "").strip() if h else ""     # noqa: E731
    base, base_txt = None, cell(cmap.get("price"))
    if base_txt:
        base = read(base_txt)
        if not base:
            return None, None, f"“{cmap['price']}” says “{base_txt[:40]}”, which isn't a price", bool(_ON_REQUEST.match(base_txt))
    least = _count(cell(cmap.get("moq")))
    steps, on_request = [], False
    for t in cmap.get("tiers") or []:
        a, p = (cell(t["qty"]) if t["qty"] else t["from"]), cell(t["price"])
        if p in ("", "-", "–", "n/a", "N/A") and (not t["qty"] or a in ("", "-", "–", "n/a", "N/A")):
            continue                                   # this product doesn't have this one
        n, v = (_count(a) if t["qty"] else a), read(p) if p else None
        if not v:
            on_request = on_request or bool(_ON_REQUEST.match(p))
            return None, None, f"“{t['price']}” " + (f"says “{p[:40]}”, which isn't a price" if p else "is empty"), on_request
        if n is None:
            return None, None, f"“{t['qty']}” " + (f"says “{a[:40]}”, which isn't a quantity" if a else "is empty"), False
        if steps and n <= steps[-1][0]:
            return None, None, f"“{t['qty'] or t['price']}” ({n:,}) isn't higher than the quantity before it ({steps[-1][0]:,})", False
        end = _count(cell(t["max"])) if t["max"] else t["to"]
        steps.append([n, end, _exact(v)])
    if not steps:
        if base and least and least > 1:               # one price, and a smallest order
            return None, {"model": "volume", "tiers": [[least, None, _exact(base)]]}, "", False
        return base, None, "", False
    if base and steps[0][0] > 1:
        steps.insert(0, [1, None, _exact(base)])       # the normal price, below the first quantity price
    for x, y in zip(steps, steps[1:]):
        x[1] = y[0] - 1
    if least and least > steps[0][0]:                  # the smallest order the business takes
        steps = [x for x in steps if x[1] is None or x[1] >= least]
        if not steps:
            return None, None, f"“{cmap['moq']}” ({least:,}) is above every quantity with a price", False
        steps[0][0] = max(steps[0][0], least)
    return None, {"model": "volume", "tiers": steps}, "", False


def vat_rate(v):
    """"20%", "20" or 0.2 (how Excel keeps 20%) → 20.0; None when it isn't a rate."""
    t = (v or "").strip().lower()
    if re.match(r"^(?:zero|exempt|no vat|none|outside)", t):
        return 0.0
    m = re.match(r"^(\d+(?:[.,]\d+)?)\s*(%?)", t)
    if not m or re.search(r"[£$€]", t):
        return None
    f = float(m[1].replace(",", "."))
    f = round(f * 100 if not m[2] and 0 < f < 1 else f, 4)
    return f if f <= 100 else None


def currency_code(v: str) -> str:
    t = (v or "").strip().upper()
    return {"£": "GBP", "$": "USD", "US$": "USD", "STERLING": "GBP", "POUNDS": "GBP", "DOLLARS": "USD"}.get(t, t)


def is_off(heading: str, v: str) -> bool:
    t = re.sub(r"\s+", " ", (v or "").strip().lower())
    return t in _OFF or (bool(re.search(r"active", heading or "", re.I)) and t in ("no", "n", "false", "0"))


def key_column(hs: list, recs: list) -> str:
    """The column that names each product once (SKU, item code): rows are matched by it. "" when there is none."""
    for want in (r"\b(?:sku|item\s*(?:code|no|number)|product\s*(?:code|no|number|id)|part\s*(?:no|number)|code)\b", _CODE.pattern):
        for h in hs:
            if not h or not re.search(want, h, re.I) or not _CODE.search(h) or _MONEY.search(h):
                continue
            vs = [(r.get(h) or "").strip().lower() for r in recs]
            full = [v for v in vs if v]
            if len(full) >= 0.8 * len(vs) and len(set(full)) >= 0.9 * len(full):
                return h
    return ""


def name_column(hs: list, recs: list) -> str:
    low = {}
    for h in hs:
        if h:
            low.setdefault(re.sub(r"[^\w ]", "", h.lower()).strip(), h)
    exact = [low[n] for n in _NAMES if n in low and _values(recs, low[n])]
    for h in exact:
        if _text_like(_values(recs, h)):
            return h
    for h in hs:
        if h and re.search(r"\b(?:name|product|item|service|description|title)\b", h, re.I) and not _NOT_NAME.search(h) and _text_like(_values(recs, h)):
            return h
    if exact:
        return exact[0]
    best = ("", 0)
    for h in hs:
        vs = _values(recs, h) if h else []
        if not vs or _MONEY.search(h) or _IMAGE.search(h) or not _text_like(vs):
            continue
        score = len(set(vs)) / len(recs[:500]) * min(60, sum(map(len, vs)) / len(vs))
        if score > best[1]:
            best = (h, score)
    if best[0]:
        return best[0]
    return next((h for h in hs if h and _values(recs, h)), "")


def _rates(h: str, vs: list) -> bool:
    """The values are VAT rates, not amounts of money. A heading that doesn't say "rate" must hold a few usual rates."""
    got = [vat_rate(v) for v in vs]
    fine = [g for g in got if g is not None]
    if re.search(r"rate|percent|%", h, re.I):
        return len(fine) * 2 > len(vs)
    return bool(vs) and len(fine) == len(vs) and len(set(fine)) <= 3 and max(fine) <= 30


def extras(hs: list, recs: list, name: str, price: str) -> dict:
    """The columns PhiXtra uses for something of its own (stock, photo, category, code), when the sheet has them."""
    free = [h for h in hs if h and h not in (name, price)]
    first = lambda rx, ok=lambda h: True: next((h for h in free if rx.search(h) and ok(h)), "")     # noqa: E731
    return {"stock": first(_STOCK), "category": first(_CATEGORY), "code": first(_CODE),
            "image_url": first(_IMAGE, lambda h: any("http" in v.lower() for v in _values(recs, h))),
            "moq": first(_MOQ), "status": first(_STATUS), "currency": first(_CURRENCY),
            "vat": first(_VAT, lambda h: _rates(h, _values(recs, h)))}


def _single(hs: list, recs: list, name: str, tiers: list) -> list:
    """The price columns that aren't part of the prices by quantity. With prices by quantity they only matter
    when those don't start at the first unit (a normal price, then "10+", "50+")."""
    left = [h for h in prices(hs, recs) if h != name and h not in tier_heads(tiers)]
    if not tiers:
        return left
    t = tiers[0]
    starts = [t["from"]] if not t["qty"] else [_count(v) for v in _values(recs, t["qty"])]
    moq = any(h and _MOQ.search(h) for h in hs)
    return left if not moq and any(x and x > 1 for x in starts) else []


def pick(hs: list, recs: list) -> dict:
    """{"map": {...}, "ask": [columns]}. ask = several price columns and no quantities that explain them: the
    business says which one it quotes. Prices by quantity are never asked about."""
    name = name_column(hs, recs)
    tiers = tier_columns(hs, recs)
    ps = _single(hs, recs, name, tiers)
    price = ps[0] if len(ps) == 1 else ""
    ask = ps if len(ps) > 1 else ([h for h in numbers(hs, recs) if h != name] if not ps and not tiers else [])
    return {"map": {"name": name, "price": price, "tiers": tiers}, "ask": ask}


def follow(book: dict, s: dict, settings_name: str, limit: int) -> dict:
    """The sheet as it is now, read with the choices saved before. {"sheet", "row", "heads", "recs", "map"}.
    Raises SheetProblem when the name or the price can't be found any more."""
    sheet, row = s.get("sheet") or "", int(s.get("header_row") or 1)
    was, old = s.get("column_map") or {}, [c for c in s.get("columns") or []]
    if sheet not in book:
        if len(book) != 1:
            raise SheetProblem(f"“{sheet}” isn't in the file any more. Choose the sheet again in {settings_name}.")
        sheet = next(iter(book))                     # the only one: it was renamed
    rows = book[sheet]
    hs = heads(rows, row)
    if was.get("name") and was["name"] not in hs:     # rows added above the headings?
        found = layout(book, sheet)[1]
        if was["name"] in heads(rows, found):
            row, hs = found, heads(rows, found)
    recs = records(rows, row, limit)
    if not recs:
        raise SheetProblem(f"“{sheet}” has no rows under its headings now.")
    out, tiers = {}, tier_columns(hs, recs)
    broken = [t for t in was.get("tiers") or [] if t["price"] not in hs or (t["qty"] and t["qty"] not in hs)]
    for t in broken:                                  # half of a pair is gone: the other prices would be wrong
        half = [h for h in (t["price"], t["qty"]) if h and h in hs]
        if half and not any(half[0] in (x["price"], x["qty"]) for x in tiers):
            lost = t["price"] if half[0] == t["qty"] else t["qty"]
            raise SheetProblem(f"The column “{lost}” is no longer in your sheet, but “{half[0]}” is. Put it back, or take both out.")
    if was.get("tiers") and not tiers and not any(h for h in prices(hs, recs)):
        raise SheetProblem("The columns with your prices by quantity are no longer in your sheet. Put them back, "
                           f"or choose the price column in {settings_name}.")
    alone = lambda: _single(hs, recs, out.get("name"), tiers)     # noqa: E731
    for k, label in (("name", "product name"), ("price", "price you quote")):
        col = was.get(k) or ""
        if k == "price" and tiers and (col in tier_heads(tiers) or (col and col not in hs)):
            col = ""                                   # prices by quantity now: no single price
        if col in hs:
            out[k] = col
            continue
        if not col:                                    # it had no price column: one was added since
            more = alone() if k == "price" and (tiers or not s.get("no_price")) else []
            out[k] = more[0] if len(more) == 1 else ""
            continue
        i = old.index(col) if col in old else -1
        changed = [n for n in range(max(len(old), len(hs))) if (old[n] if n < len(old) else "") != (hs[n] if n < len(hs) else "")]
        if i >= 0 and changed == [i] and hs[i] and (k == "name" or hs[i] in prices(hs, recs)):
            out[k] = hs[i]                             # only this heading changed: the same column, renamed
            continue
        left = alone() if k == "price" else []
        if len(left) == 1:
            out[k] = left[0]
            continue
        raise SheetProblem(f"The column “{col}” is no longer in your sheet, so PhiXtra can't tell which column is the {label}. "
                           f"Put it back, or choose the column in {settings_name}.")
    out["tiers"] = tiers
    out.update(extras(hs, recs, out["name"], out["price"]))
    key = was.get("key")                               # once chosen it stays, also when a code is typed twice
    if key and key not in hs and key in old:
        i = old.index(key)
        changed = [n for n in range(max(len(old), len(hs))) if (old[n] if n < len(old) else "") != (hs[n] if n < len(hs) else "")]
        key = hs[i] if changed == [i] else ""
    out["key"] = key if key in hs and key else key_column(hs, recs)
    if out["key"]:
        out["code"] = out["key"]
    return {"sheet": sheet, "row": row, "heads": hs, "recs": recs, "map": out}


# ── one row ─────────────────────────────────────────────────────────────────

def facts(rec: dict, cmap: dict) -> list:
    """[(heading, value)] your AI Agent reads: every column except the name, the price, the stock count, the photo
    link, and any cost, margin or other price."""
    skip = {cmap.get(k) for k in ("name", "price", "stock", "image_url")} | tier_heads(cmap.get("tiers"))
    show = lambda h, v: f"{vat_rate(v):g}%" if h == cmap.get("vat") and vat_rate(v) is not None else v     # noqa: E731  (Excel keeps 20% as 0.2)
    return [(h, re.sub(r"\s+", " ", show(h, v)).strip()[:MAX_AI_VALUE]) for h, v in rec.items()
            if h != "__row" and v and v.lower() not in ("nan", "none", "-", "n/a") and h not in skip and not _MONEY.search(h)
            and not (_IMAGE.search(h) and "http" in v.lower())]


def product(rec: dict, cmap: dict, currency: str) -> tuple:
    """(the products row, what is wrong with its price or "", "price on request" typed on purpose)."""
    import excel_link as XL
    want = XL._row_to_product(rec, {**cmap, "price": ""}, currency)
    price, tiers, wrong, asked = row_price(rec, cmap)
    cur = currency_code(rec.get(cmap.get("currency") or "") or "")
    if cur and not wrong:
        import selling_currency
        if cur in selling_currency.currency_codes():
            want["currency"] = cur
        else:
            price, tiers, wrong = None, None, f"“{cmap['currency']}” says “{cur[:20]}”, a currency PhiXtra can't quote in"
    from decimal import Decimal
    want["price"] = Decimal(_exact(price)) if price else 0
    want["price_on_request"] = not price               # with prices by quantity there is no single price (as for HubSpot)
    code = (rec.get(cmap.get("code") or "") or "").strip()[:80]
    want["description"] = "\n".join(f"{h}: {v}" for h, v in facts(rec, cmap) if h.lower() != "category")     # own_products_ai adds that line
    more = {"sku": code} if code else {}
    if tiers:
        more["tiers"] = tiers
    vat = vat_rate(rec.get(cmap.get("vat") or "") or "")
    if cmap.get("vat"):
        m = _VAT.match(cmap["vat"])
        name = (m[1] or m[2]).upper() if m else "VAT"
        more.update(vat=vat, vat_name=name.capitalize() if name in ("TAX", "SALES TAX") else name)
    if is_off(cmap.get("status") or "", rec.get(cmap.get("status") or "") or ""):
        want["is_active"], more["inactive"] = False, True
    want["attributes"] = json.dumps(more, sort_keys=True) if more else "{}"
    return want, wrong, asked


def vat_of(p) -> tuple:
    """(VAT rate or None, its name) of a products row from a sheet with a VAT column."""
    a = (p or {}).get("attributes")
    if not a or '"vat"' not in a:
        return None, ""
    try:
        a = json.loads(a) if isinstance(a, str) else a
        return a.get("vat"), a.get("vat_name") or "VAT"
    except (TypeError, ValueError):
        return None, ""


# ── the products ────────────────────────────────────────────────────────────

def _rows(prefix: str, recs: list, cmap: dict, currency: str, taken: set) -> tuple:
    """([{"rec", "want", "wrong", "asked", "ref", "base"}], [what to report], how many names got something added).
    A row is the same product as before when its SKU is the same (its name when the sheet has no SKU)."""
    out, wrong, first, key = [], [], {}, cmap.get("key") or ""
    for rec in recs:
        want, bad, asked = product(rec, cmap, currency)
        code = (rec.get(key) or "").strip() if key else ""
        if not want["name"]:
            continue
        if code and code.lower() in first:
            wrong.append({"row": rec["__row"], "name": want["name"], "kept": False, "text":
                          f"{key} {code[:60]} is already on row {first[code.lower()]}. PhiXtra uses row {first[code.lower()]}."})
            continue
        if code:
            first[code.lower()] = rec["__row"]
        out.append({"rec": rec, "want": want, "wrong": bad, "asked": asked, "code": code, "base": want["name"]})
    times, used, n, done = {}, set(), 0, []
    for x in out:
        times[x["base"].lower()] = times.get(x["base"].lower(), 0) + 1
    for x in out:
        low, name = x["base"].lower(), x["base"]
        if low in taken or low in used or (x["code"] and times[low] > 1):     # names are kept apart: by the SKU, else the row
            name = f"{name} ({x['code'] or 'row ' + str(x['rec']['__row'])})"[:255]
            if name.lower() in used or name.lower() in taken:
                name = f"{name[:235]} (row {x['rec']['__row']})"
            n += 1
        used.add(name.lower())
        x["want"]["name"] = name
        x["ref"] = prefix + hashlib.sha1((("sku:" + x["code"]) if x["code"] else name).lower().encode()).hexdigest()[:20]
        done.append(x)
    return done, wrong, n


def save(app: dict, tenant_id: int, got: dict, info: dict, progress=None) -> dict:
    """The rows of the sheet become the business's products. app = {"prefix", "table", "lock", "reader"}."""
    ensure_tables()
    import photo_enquiries as PE
    prefix, recs, cmap = app["prefix"], got["recs"], got["map"]
    try:
        import selling_currency
        currency = selling_currency.tenant_currency(tenant_id) or ""
    except Exception:
        currency = ""
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute("SELECT pg_try_advisory_xact_lock(%s, %s) AS ok", (app["lock"], tenant_id))
        if not cur.fetchone()["ok"]:
            conn.rollback()
            return {"skipped": True, "busy": True}
        cur.execute("""SELECT id::text AS id, source_ref, name, description, price, price_on_request, currency, is_active,
                              category, stock_quantity, is_service, image_url, COALESCE(attributes, '{}') AS attributes
                         FROM products WHERE tenant_id=%s AND source_ref LIKE %s""", (tenant_id, prefix + "%"))
        have = {r["source_ref"]: r for r in cur.fetchall()}
        cur.execute("SELECT lower(name) AS n FROM products WHERE tenant_id=%s AND COALESCE(source_ref,'') NOT LIKE %s", (tenant_id, prefix + "%"))
        taken = {r["n"] for r in cur.fetchall()}            # names other products already use
        rows, wrong, renamed = _rows(prefix, recs, cmap, currency, taken)
        seen = {x["ref"] for x in rows}
        # The same product under another reference: matched by name before and by SKU now, or its SKU was changed.
        free = {}
        for ref, o in have.items():
            if ref not in seen:
                free.setdefault(o["name"].lower(), []).append(ref)
        for x in rows:
            was = free.get(x["want"]["name"].lower()) or free.get(x["base"].lower())
            if x["ref"] not in have and was:
                was.sort(key=lambda r: not have[r]["is_active"])
                old_ref = was.pop(0)
                have[x["ref"]] = dict(have.pop(old_ref), moved=True)
                cur.execute("DELETE FROM sheet_rows WHERE tenant_id=%s AND source_ref=%s", (tenant_id, old_ref))
        # A name is used once in the database: let go first of names that move to another product.
        mine = {have[x["ref"]]["id"]: x["want"]["name"] for x in rows if x["ref"] in have}
        wanted = {x["want"]["name"]: (have.get(x["ref"]) or {}).get("id") for x in rows}
        for ref, o in have.items():
            if o["name"] in wanted and wanted[o["name"]] != o["id"]:
                new = f"~{o['id']}" if o["id"] in mine else f"{o['name'][:200]} (removed {o['id'][:8]})"
                cur.execute("UPDATE products SET name=%s WHERE id::text=%s", (new, o["id"]))
                o["name"] = new
        added = changed = 0
        details, cells = {}, []
        for n, x in enumerate(rows, 1):
            if progress and n % 50 == 0:
                progress(n)
            rec, want, ref = x["rec"], x["want"], x["ref"]
            old, cols = have.get(ref), list(want.keys())
            if x["wrong"]:
                keep = old and (not old["price_on_request"] or '"tiers"' in old["attributes"])
                if keep:                                  # the price can't be read: the one before stays
                    now, was = json.loads(want["attributes"]), json.loads(old["attributes"] or "{}")
                    now.pop("tiers", None)
                    want.update(price=old["price"], price_on_request=old["price_on_request"], currency=old["currency"],
                                attributes=json.dumps({**now, **({"tiers": was["tiers"]} if was.get("tiers") else {})}, sort_keys=True))
                if keep or not x["asked"]:                # "POA" on a product that never had a price is a choice, not a mistake
                    wrong.append({"row": rec["__row"], "name": want["name"], "kept": bool(keep),
                                  "text": x["wrong"] + (". The price before it stays in use." if keep else ". It has no price yet.")})
            if not old:
                cur.execute(f"""INSERT INTO products (tenant_id, {', '.join(cols)}, source_ref)
                                VALUES (%s, {', '.join(['%s'] * len(cols))}, %s) RETURNING id::text AS id""",
                            [tenant_id] + [want[c] for c in cols] + [ref])
                pid = cur.fetchone()["id"]
                added += 1
            else:
                pid = old["id"]
                if old.get("moved") or any((float(old[k] or 0) != float(v or 0)) if k == "price" else (old[k] != v) for k, v in want.items()):
                    cur.execute(f"UPDATE products SET {', '.join(c + '=%s' for c in cols)}, source_ref=%s, updated_at=NOW() WHERE id::text=%s",
                                [want[c] for c in cols] + [ref, pid])
                    changed += 1
            details[pid] = {PE._clean(h, 60): PE._clean(v) for h, v in facts(rec, cmap) if len(v) <= 200 and PE._clean(h, 60)}
            cells.append((tenant_id, ref, json.dumps({h: v for h, v in rec.items() if h != "__row" and v})))
        PE.save_sheet_details(cur, tenant_id, details)
        psycopg2.extras.execute_values(cur, """INSERT INTO sheet_rows (tenant_id, source_ref, data) VALUES %s
            ON CONFLICT (tenant_id, source_ref) DO UPDATE SET data=EXCLUDED.data WHERE sheet_rows.data IS DISTINCT FROM EXCLUDED.data""",
                                       cells, page_size=1000)
        gone = [r["id"] for ref, r in have.items() if ref not in seen and (r["is_active"] or '"inactive"' in r["attributes"])]
        if gone:
            # Row deleted in the sheet: stops being offered; kept so a quote that used it still makes sense.
            cur.execute("""UPDATE products SET is_active=FALSE, attributes=(COALESCE(NULLIF(attributes, ''), '{}')::jsonb - 'inactive')::text,
                                  updated_at=NOW() WHERE id::text = ANY(%s)""", (gone,))
        wrong.sort(key=lambda w: w["row"])
        now = _now_iso()
        new = {"items_synced_at": now, "read_ok_at": now, "items_count": len(seen), "ctag": info["ctag"], "reader": app["reader"],
               "file_name": info["name"], "web_url": info["web_url"], "renamed": renamed, "sheet": got["sheet"],
               "header_row": got["row"], "columns": got["heads"], "column_map": cmap,
               "items_off": sum(not x["want"]["is_active"] for x in rows), "first": [x["ref"] for x in rows[:5]], "row_problems": wrong[:50], "row_problems_n": len(wrong)}
        if info.get("where"):
            new["where"] = info["where"]
        cur.execute(f"UPDATE {app['table']} SET settings = (settings - ARRAY['last_problem','last_problem_code','last_problem_at']) || %s "
                    "WHERE tenant_id=%s", (psycopg2.extras.Json(new), tenant_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close(); conn.close()
    return {"added": added, "changed": changed, "removed": len(gone), "total": len(seen), "renamed": renamed}


def after(tenant_id: int):
    """The new products reach your AI Agent, and quotations still waiting get the new prices."""
    try:
        import own_products_ai
        own_products_ai.sync(tenant_id)
    except Exception as e:
        print(f"⚠️ sheet products → AI {tenant_id}:", e)
    try:
        import quote_quotes
        quote_quotes.follow_prices(tenant_id)
    except Exception as e:
        print(f"⚠️ sheet prices to waiting quotations {tenant_id}:", e)


def drop(cur, tenant_id: int, prefix: str):
    ensure_tables()
    cur.execute("DELETE FROM sheet_rows WHERE tenant_id=%s AND source_ref LIKE %s", (int(tenant_id), prefix + "%"))


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── what staff see ──────────────────────────────────────────────────────────

APPS = {"xl:": ("excel_link", "excel_links"), "gs:": ("gsheets_link", "gsheet_links")}


def tip(h: str, cmap: dict) -> str:
    if h == cmap.get("name"):
        return "Your own column. Your AI Agent uses it as the product name."
    if h == cmap.get("price"):
        return "Your own column. Your AI Agent quotes this price."
    for t in cmap.get("tiers") or []:
        if h == t["price"]:
            return "Your own column. Your AI Agent quotes this price from the quantity in " + (f"“{t['qty']}”." if t["qty"] else "the heading.")
        if h == t["qty"]:
            return f"Your own column. From this quantity, “{t['price']}” is the price."
    own = {cmap.get("key"): "Each product is recognised by it, so you can rename a product or sort your sheet.",
           cmap.get("vat"): "Your quotations use this rate.", cmap.get("moq"): "A smaller quantity is not quoted.",
           cmap.get("currency"): "Your prices are quoted in this currency.",
           cmap.get("status"): "A product that is discontinued or inactive is never quoted."}
    if h in own:
        return "Your own column. " + own[h]
    if _MONEY.search(h):
        return "Your own column. Your staff see it. Customers are never told it."
    return "Your own column, as in your sheet."


def cells(tenant_id: int, refs: list) -> dict:
    ensure_tables()
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute("SELECT source_ref, data FROM sheet_rows WHERE tenant_id=%s AND source_ref = ANY(%s)", (int(tenant_id), list(refs)))
        return {r["source_ref"]: r["data"] for r in cur.fetchall()}
    finally:
        cur.close(); conn.close()


def _settings(tenant_id: int, prefix: str) -> dict:
    return (__import__(APPS[prefix][0]).link_for(tenant_id) or {}).get("settings") or {}


def table(tenant_id: int, prefix: str, products: list):
    """My Products & Services with the sheet's own headings, in the sheet's own order (see product_app.hubspot_list)."""
    s = _settings(tenant_id, prefix)
    cmap, hs = s.get("column_map") or {}, [h for h in s.get("columns") or [] if h]
    if not hs or cmap.get("name") not in hs:
        return None
    data = cells(tenant_id, [str(p.get("source_ref") or "") for p in products])
    kind = {cmap["name"]: "name", cmap.get("price"): "price"}
    return {"cols": [{"label": h, "tip": tip(h, cmap), "kind": kind.get(h, "")} for h in hs],
            "rows": {str(p["id"]): [(data.get(str(p.get("source_ref") or "")) or {}).get(h, "") for h in hs] for p in products}}


def product_fields(tenant_id: int, product_row: dict) -> list:
    """[(heading, value, tip)] of one product: every filled cell except the price, which has its own box."""
    ref = str(product_row["source_ref"])
    s = _settings(tenant_id, ref[:3])
    cmap, data = s.get("column_map") or {}, cells(tenant_id, [ref]).get(ref) or {}
    return [(h, data[h], tip(h, cmap)) for h in s.get("columns") or []
            if data.get(h) and h != cmap.get("price") and h not in tier_heads(cmap.get("tiers"))]


ASK_SECONDS = 12


def ask_now(tenant_id: int, product_ids: list) -> bool:
    """The sheet is read once more if one of these products comes from it and the file changed. False = it couldn't
    be read in time (or needs reconnecting): the prices last read stand."""
    import threading
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT DISTINCT left(source_ref, 3) FROM products WHERE tenant_id=%s AND id::text = ANY(%s)", (int(tenant_id), list(product_ids)))
        found = [p for (p,) in cur.fetchall() if p in APPS]
    finally:
        cur.close(); conn.close()
    ok = True
    for prefix in found:
        L, box = __import__(APPS[prefix][0]), {}

        def read(L=L, box=box):
            try:
                got = L.sync_items(tenant_id)
                box["ok"] = not (got.get("busy") or got.get("skipped"))
            except Exception as e:
                print(f"⚠️ sheet read before sending {tenant_id}:", e)
        t = threading.Thread(target=read, daemon=True, name="sheet-ask-now")
        t.start()
        t.join(ASK_SECONDS)
        ok = ok and bool(box.get("ok"))
    return ok
