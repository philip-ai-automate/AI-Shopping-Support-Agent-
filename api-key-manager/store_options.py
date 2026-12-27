"""
store_options.py — WooCommerce and Shopify products with options (26 Dec 2026).

A store product can come in options (size, finish), each with its own price and code. phixtra-data-sync
saves them in documents.options: [{"id","title","sku","price","in_stock","values":[..]}].
A quotation uses the price of the option the buyer chose, never the product's lowest price. When it isn't
clear which option, the price stays empty and staff choose it before the quotation can be approved.
On a quotation line the options are kept like a Shopify company's variants (ln["shopify"], ln["variant_id"]),
with "store": True, so the same list on the quotation screen is used.
"""
import re

SEP = " \u2014 "
_UNITS = {"mm": "mm", "millimetre": "mm", "millimetres": "mm", "millimeter": "mm", "millimeters": "mm",
          "cm": "cm", "centimetre": "cm", "centimetres": "cm", "centimeter": "cm", "centimeters": "cm",
          "m": "m", "metre": "m", "metres": "m", "meter": "m", "meters": "m",
          "in": "in", "inch": "in", "inches": "in", "ft": "ft", "foot": "ft", "feet": "ft",
          "kg": "kg", "kgs": "kg", "kilo": "kg", "kilos": "kg", "g": "g", "gram": "g", "grams": "g",
          "l": "l", "litre": "l", "litres": "l", "liter": "l", "liters": "l", "ml": "ml", "oz": "oz", "lb": "lb", "lbs": "lb"}
_BY = {"x", "by", "\u00d7"}
_NOT = {"not", "no", "non", "without", "un", "except", "isn", "don", "never"}
_COUNT = {"pcs", "pc", "piece", "pieces", "unit", "units", "of", "off", "box", "boxes", "pack", "packs", "case", "cases", "roll", "rolls",
          "nos", "each", "pairs", "pair", "sets", "set", "bags", "bag", "pallets", "pallet"}
_WORD = re.compile(r"\d+\s+\d+/\d+|\d+/\d+|\d+(?:\.\d+)?|[^\W\d_]+|\u00d7", re.U)


def differ(options) -> bool:
    """More than one option, and they don't all cost the same."""
    return len(options or []) > 1 and len({None if o.get("price") is None else round(float(o["price"]), 4) for o in options}) > 1


def on_product(p: dict, options, price_min, price_max) -> dict:
    """The product as quotations use it: with options at different prices it has no price of its own."""
    opts = [o for o in options or [] if isinstance(o, dict) and o.get("id") and o.get("title")]
    if differ(opts):
        p.update(options=opts, price=None, price_on_request=True)
    elif price_min is not None and price_max is not None and float(price_max) > float(price_min) and not opts:
        p.update(price=None, price_on_request=True)      # several prices, but the store hasn't sent the options yet
    return p


class Products(dict):
    """Products by id. Options a shop sent as products of their own are put together as one product with options;
    a line saved with an option's own number still finds that option (.get, [] and in), the list shows it once."""
    alone = {}

    def get(self, k, default=None):
        return dict.get(self, k) or self.alone.get(k, default)

    def __missing__(self, k):
        return self.alone[k]

    def __contains__(self, k):
        return dict.__contains__(self, k) or k in self.alone


def together(products: dict, asked=None) -> Products:
    """Put the options of one WooCommerce product together ("option_of", from phixtra-data-sync).
    asked: the product numbers looked up; an option asked for by its own number is given as itself."""
    groups, out = {}, Products()
    for pid, p in products.items():
        if p.get("option_of"):
            groups.setdefault(p["option_of"]["id"], []).append(p)
    out.alone, done = {}, set()
    for pid, p in products.items():
        g = (p.get("option_of") or {}).get("id")
        if not g:
            if pid not in groups:           # the same product from before the shop's plugin was updated
                out[pid] = p
            continue
        if asked is not None and pid in asked:
            out[pid] = p
        out.alone[pid] = p
        if g in done:
            continue
        done.add(g)
        mine = sorted(groups[g], key=lambda x: int(re.sub(r"\D", "", x["id"]) or 0))
        whole = dict(mine[0], id=g, name=mine[0]["option_of"]["name"], sku="", price=None, price_on_request=True, option_of=None,
                     in_stock=any(x.get("in_stock") is not False for x in mine),
                     options=[{"id": x["id"].split("-", 1)[-1], "title": x["option_of"]["title"], "sku": x.get("sku") or "",
                               "price": float(x["price"]) if x.get("price") is not None else None,
                               "in_stock": x.get("in_stock") is not False, "values": x["option_of"].get("values") or [],
                               **({"unclear": True} if x["option_of"].get("unclear") else {})} for x in mine])
        if asked is not None:
            if g in asked:
                out[g] = whole
        elif len(mine) > 1:
            out[g] = whole
        else:                               # only one option left: it is the product
            out[pid] = p
            out.alone[g] = whole
    return out


def own_number(ln: dict):
    """The chosen option's own product number, for a shop that sends every option as a product of its own."""
    return f"product-{ln['variant_id']}" if ln.get("variant_id") and str(ln.get("product_id") or "").startswith("product-") else None


def as_saved(lines: list, saved: list, products) -> list:
    """An open request saved before the options were put together has the option's own number: the same option,
    read again from the chat, keeps that number, so the request and its quotation stay one line."""
    have = [str(x.get("product_id")) for x in saved or [] if x.get("product_id")]
    out = []
    for ln in lines:
        g, own = str(ln.get("product_id")), own_number(ln)
        if ln.get("option_needed"):         # read again without the option: the one already on the request
            mine = [i for i in have if ((products.get(i) or {}).get("option_of") or {}).get("id") == g]
            own = mine[0] if len(mine) == 1 else None
        p = products.get(own) if own in have and g not in have else None
        if p:
            ln = {k: v for k, v in ln.items() if k not in ("variant_id", "option_needed")}
            ln.update(product_id=p["id"], name=p["name"], price=float(p["price"]) if p.get("price") is not None else None)
        out.append(ln)
    return out


def by_id(p, vid):
    return next((o for o in (p or {}).get("options") or [] if vid and str(o["id"]) == str(vid)), None)


def _toks(text) -> list:
    t = re.sub(r"(?<=\d),(?=\d{3}\b)", "", str(text or "").lower()).replace('"', " in ").replace("\u201d", " in ")
    out = [re.sub(r"\s+", " ", w) for w in _WORD.findall(t)]
    return [_UNITS.get(w, w) if i and out[i - 1][0].isdigit() else w for i, w in enumerate(out)]


def _bare(toks: list) -> list:
    """[(word, its place, the unit after it)] without units, x and by."""
    out = []
    for i, w in enumerate(toks):
        num = i and toks[i - 1][0].isdigit()
        if w in _BY and num or (w in _UNITS.values() and num):
            continue
        nxt = toks[i + 1] if i + 1 < len(toks) else ""
        out.append((w, i, nxt if w[0].isdigit() and nxt in _UNITS.values() else ""))
    return out


def _places(value: str, text: list) -> list:
    """Where this option value is said in the text: lists of word places."""
    v, hits = _bare(_toks(value)), []
    t = _bare(text)
    for s in range(len(t) - len(v) + 1) if v else []:
        part = t[s:s + len(v)]
        if any(a[0] != b[0] or (a[2] and b[2] and a[2] != b[2]) for a, b in zip(v, part)):
            continue
        # the unit is often said once, after the last size: "200 x 150 mm"
        ua, ub = {a[2] for a in v if a[2]}, {b[2] for b in part if b[2]}
        if ua and ub and not ua & ub:
            continue
        at = [b[1] for b in part]
        if any(w in _NOT for w in text[max(0, at[0] - 2):at[0]]):
            continue
        # "50 pcs of M10", "50 M10 bolts": how many, not the 50 mm one
        after = text[at[0] + 1] if at[0] + 1 < len(text) else ""
        if len(v) == 1 and v[0][0][0].isdigit() and not part[0][2] and (
                after in _COUNT or (at[0] == 0 and after and after not in _BY)
                or (at[0] and text[at[0] - 1] in ("qty", "quantity"))):
            continue
        hits.append(at)
    return hits


def _said(o: dict, text: list) -> set:
    """The places in the text that say every value of this option, or an empty set."""
    used = set()
    if o.get("unclear"):
        return used
    for val in o.get("values") or [o["title"]]:
        at = _places(val, text)
        if not at:
            return set()
        for a in at:
            used |= set(a)
    # "M10 x 50" is not the 50 mm option of another size: numbers joined by x belong together
    for i, w in enumerate(text):
        if w in _BY and 0 < i < len(text) - 1:
            left = i - 1 if text[i - 1][0].isdigit() else i - 2 if i > 1 and text[i - 1] in _UNITS.values() else None
            if left is not None and text[left][0].isdigit() and text[i + 1][0].isdigit() and (left in used) != (i + 1 in used):
                return set()
    return used


def pick(p, *texts, chosen=None):
    """The one option these words say, or None (not said, or more than one fits). chosen: what is known to be
    the option itself (the other words may hold the product's own name, which an option can be called too)."""
    opts = (p or {}).get("options") or []
    if not opts:
        return None
    texts = (chosen,) + texts
    for i, t in enumerate(texts):
        low = re.sub(r"\s+", " ", str(t or "")).strip().lower()
        if i and low == re.sub(r"\s+", " ", p.get("name") or "").strip().lower():
            continue
        same = [o for o in opts if low and low in (o["title"].lower(), (o.get("sku") or "").lower())]
        if len(same) == 1:
            return same[0]
    text = _toks(" . ".join(str(t) for t in texts if t).replace(" . ", " | "))
    name = _toks(p.get("name"))
    n = len(name)
    for s in range(len(text) - n + 1) if n else []:      # the product's own name says nothing about the option
        if text[s:s + n] == name:
            text = text[:s] + ["|"] + text[s + n:]
            break
    # an option called just like the product is only taken when it is given as the option (above)
    fits = [(o, u) for o in opts if _toks(o["title"]) != name for u in [_said(o, text)] if u]
    # "extra large" also says "large": the option that uses more of the words is the one meant
    fits = [(o, u) for o, u in fits if not any(u < u2 for _, u2 in fits)]
    return fits[0][0] if len(fits) == 1 else None


def words(p) -> set:
    """Every word used in the product's options (for finding the product itself)."""
    return {w for o in (p or {}).get("options") or [] for v in o.get("values") or [o["title"]] for w in re.findall(r"[a-z0-9]+", v.lower())}


def on_request_line(ln: dict, p, option=None) -> dict:
    """A quote request line of a product with options: its option and that option's price, or none yet."""
    if not (p or {}).get("options"):
        return ln
    ln = {k: v for k, v in ln.items() if k not in ("variant_id", "option_needed", "amount")}
    if option:
        ln.update(name=(p["name"] + SEP + option["title"])[:300], variant_id=str(option["id"]), price=option.get("price"))
    else:
        ln.update(name=p["name"], price=None, option_needed=True)
    return ln


def on_quote_line(ln: dict, p) -> dict:
    """A quotation line of a product with options: the options to choose from, and the chosen one's price and code."""
    if not (p or {}).get("options"):
        return ln
    ln = dict(ln, name=p["name"])
    ln["shopify"] = {"store": True, "published": True,
                     "variants": [{"id": str(o["id"]), "title": o["title"], "sku": o.get("sku") or "", "price": o.get("price"),
                                   "min": None, "max": None, "step": None, "breaks": []} for o in p["options"]]}
    o = by_id(p, ln.get("variant_id"))
    ln["variant_id"] = str(o["id"]) if o else None
    price = o.get("price") if o else None
    ln.update(list_price=price, price=price, auto_price=price)
    ln["code"] = (o.get("sku") or "") if o else ""
    return ln


def keep_on_save(ln: dict, old: dict):
    """The page was saved: the options come from the quotation, never from the browser."""
    ln["shopify"] = old["shopify"]
    v = next((x for x in old["shopify"]["variants"] if x["id"] == str(ln.get("variant_id") or "")), None)
    now = ln.get("price")
    if not v:
        ln.update(variant_id=None, list_price=None, auto_price=None, code="")
        if now is not None and now == old.get("auto_price"):
            ln["price"] = None
        return
    if now is None or now in (ln.get("list_price"), old.get("auto_price")):
        ln["price"] = v["price"]
    ln.update(variant_id=v["id"], list_price=v["price"], auto_price=v["price"], code=v.get("sku") or "")


def for_reader(tenant_id: int, text: str) -> str:
    """For the AI that reads an enquiry: the options of the products it may be about. "" when there are none."""
    from db import get_db_connection
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("""SELECT title, options FROM documents WHERE tenant_id=%s AND type='product' AND price_max > price_min
                          AND jsonb_array_length(options) > 1
                       UNION ALL
                       SELECT MIN(option_of->>'name'), jsonb_agg(jsonb_build_object('title', option_of->>'title') ORDER BY length(id), id)
                         FROM documents WHERE tenant_id=%s AND type='product' AND option_of IS NOT NULL
                        GROUP BY option_of->>'id' HAVING COUNT(*) > 1
                        ORDER BY 1 LIMIT 5000""", (tenant_id, tenant_id))
        rows = cur.fetchall()
    finally:
        conn.rollback(); cur.close(); conn.close()
    want = set(re.findall(r"[^\W\d_]{3,}", (text or "").lower()))
    stem = lambda w: w[:-1] if w.endswith("s") and len(w) > 3 else w   # noqa: E731
    want = {stem(w) for w in want}
    hit = lambda r: len(want & {stem(w) for w in re.findall(r"[^\W\d_]{3,}", (r[0] or "").lower())})   # noqa: E731
    top = sorted(rows, key=lambda r: -hit(r))
    top = [r for r in top if hit(r)] or (top if len(top) <= 30 else [])
    out, used = [], 0                        # no fixed number (26 Dec 2026): as much as the AI can read, best matches first
    for t, opts in top:
        out.append(f"- {t}: " + " | ".join(o.get("title") or "" for o in (opts or [])))
        used += len(out[-1])
        if used > 40000:
            break
    return "\n".join(out)
