"""
product_search.py — finds EVERY product that fits (user, 24 + 26 Dec 2026: "search every product
detail, keep all that fit"; the AI Agent has no fixed number of products).

  find(...)      the business's products that fit a message, best first. No top-N.
  note(...)      what your AI Agent is told when too many fit to read at once: how many, and what
                 sets them apart, so it asks the customer instead of dropping any silently.
  chunks(...)    the products as text for the AI: full details while there is room, else one line each.
  filters(...)   brand only when it is one of the business's own brands; price only when the customer
                 clearly means money. Any other number (size, quantity, date) hides nothing.

The one ceiling is how much text the AI can read in one go: PRODUCT_READ_CHARS.
"""
import math
import os
import re
import time
from collections import Counter

import psycopg2.extras

READ_CHARS = int(os.getenv("PRODUCT_READ_CHARS", "30000"))      # product text the AI reads at once
LINE_CHARS = 100                                                # about one product on one line
EXAMPLES = 24                                                   # shown when too many fit; the note says so
ALSO = 30                                                       # sharing only some of the words: the note counts the rest
NEAR = float(os.getenv("PRODUCT_NEAR", "0.06"))                 # by meaning: this close to the closest one
FAR = float(os.getenv("PRODUCT_FAR", "0.62"))                   # by meaning: never further away than this

ASK = ("\n\n[WHEN SOMETHING ISN'T CLEAR] If a number or a detail in the customer's message could mean more than one "
       "thing (a price, a size, a quantity, a date) and the conversation doesn't make it clear, ask which one it is. "
       "On email, ask about everything unclear in one message; on other channels, ask one short question, and never assume. "
       "Carry on with the items that are clear. Every number they wrote is either clear or asked about, never passed over; never tell them something isn't offered because of your own guess "
       "at what they meant. If it is clear from their words, don't ask: a date "
       "without a year is the next one.")


# ── the customer's words ─────────────────────────────────────────────────────

# Everyday chat words: they never say which product.
_CHAT = set("""a about after again all also am an and any anyone are as asap ask at available away back be been before best
buy buying can cheap cheaper cheapest check confirm cost costs could customer date day days dear delivered deliver delivery
did do does each email enquiry for friday from get give go good got had has have hello help her here hey hi his how i if in
information interested is it its january february march april may june july august september october november december just
know least less let like list looking look made make many maximum me message minimum monday month months more morning much
must my name need needed needs new next no not now of offer ok okay on one or order ordering our out over per please
possible price prices pricing product products pieces pcs qty quantity quotation quote quotes range regards request require
required saturday see sell send ship shipping show site size sizes some something soon sorry stock sunday supplier supply
sure tell than thank thanks that the their them then there these they thing this those thursday time to today tomorrow
total tuesday type types under unit units until up urgent us use want wanted was we wednesday week weeks well were what
when where which who will with within work would year yes you your below above between around budget spend offers afternoon
evening offering stocked carry kind kinds sort sorts different other others really still using used got""".split())

_UNITS = {"inch", "bar", "psi", "ltr", "mtr"}          # like a number, these don't say which product (ranking only)
_NUM = r"\d+(?:[./]\d+)*"
_PART = re.compile(rf"{_NUM}|[^\W\d_]+")


def _clean(text: str) -> str:
    t = str(text or "").lower()
    for a, b in (("½", " 1/2"), ("¼", " 1/4"), ("¾", " 3/4"), ("×", "x"), ("–", "-"), ("—", " - "), ("’", "'")):
        t = t.replace(a, b)
    return re.sub(r"(?<=\d),(?=\d{3}\b)", "", t)


def segments(text: str) -> list:
    """One message can ask for several things: each part is searched on its own."""
    parts = re.split(r"[\n;•]+|,\s+|\s+(?:and|plus|&)\s+|(?<=[a-z)])\.\s+|[?!]\s*", _clean(text))
    return [p.strip() for p in parts if re.search(r"\w", p)]


_QTY = re.compile(r"^\W*\d[\d.,]*\s*(?:x|pcs?|pieces?|off|no|nos|units?|each)\b\.?\s*(?=\S)", re.I)


def _forms(text: str) -> set:
    """The words of a product as a customer may write them: valves/valve, 15 mm/15mm, M10x50/M10 x 50, BV-050/BV050."""
    out, prev, text = set(), None, _clean(text)
    text += " " + " ".join(re.findall(r"[^\W\d_]*\d+x\d+\w*", re.sub(r"(?<=\d)\s+x\s+(?=\d)", "x", text)))      # M10 x 50 = M10x50
    for chunk in re.findall(r"[^\s,()\[\]\"“”:;]+", text):
        chunk = chunk.strip(".-/'*+")
        parts = _PART.findall(chunk)
        if not parts:
            continue
        out |= {chunk, re.sub(r"[^a-z0-9./]", "", chunk)} | set(parts) | {w for w in re.split(r"(?<=\d)x(?=\d)", chunk) if w}
        if prev and len(parts) == 1:
            out.add(prev + parts[0])
        prev = parts[0] if len(parts) == 1 and parts[0][0].isdigit() else None
    return out | {w[:-1] for w in out if len(w) > 3 and w.endswith("s")}


def _groups(seg: str) -> list:
    """[(is a number, [alternatives]), …]: an alternative is a set of words that must all be there.
    "15 mm" also finds "15mm", "M10x50" also "M10 x 50", "25-40" both numbers."""
    out, prev = [], None
    for chunk in re.findall(r"[^\s,()\[\]\"“”:]+", seg):
        chunk = chunk.strip(".-/'*+").rstrip("'")
        parts = _PART.findall(chunk)
        if not parts:
            continue
        if len(parts) == 1:
            p = parts[0]
            if p[0].isdigit():
                out.append((True, [{p}, {"-" + p}])); prev = p
                continue
            if prev is not None and len(p) <= 4 and p not in _CHAT:      # 15 mm = 15mm
                out[-1][1].append({prev + p}); out.append((len(p) < 3 or p in _UNITS, [{p}, {prev + p}]))
            elif p not in _CHAT and len(p) > 1:
                out.append((len(p) < 3 or p in _UNITS, [{p}]))
            prev = None
            continue
        prev = None
        if all(p[0].isdigit() for p in parts):                   # 25-40
            out += [(True, [{p}, {"-" + p}]) for p in parts]
        elif re.fullmatch(rf"{_NUM}[^\W\d_]+", chunk):           # 15mm
            out += [(True, [{chunk}, {parts[0]}]), (True, [{chunk}, {parts[1]}])]
        elif not any(p[0].isdigit() for p in parts):             # press-fit
            out += [(False, [{p}]) for p in parts if p not in _CHAT and len(p) > 1]
        else:                                                    # PN25, M10x50, BV-050-BSP
            whole = re.sub(r"[^a-z0-9./]", "", chunk)
            by_x = [w for w in re.split(r"(?<=\d)x(?=\d)", whole) if w]
            out.append((False, [{whole}, set(by_x), {p for p in parts if p != "x"},
                                {p if i == 0 or not p[0].isdigit() else "-" + p for i, p in enumerate(parts)}]))
    return out


# ── money and brands ─────────────────────────────────────────────────────────

_CUR = r"(?:[£$€₦]|(?:gbp|usd|eur|ngn)\b)"
_AFTER = r"(?:£|\$|€|₦|gbp\b|usd\b|eur\b|ngn\b|pounds?\b(?!\s+(?:of|weight))|dollars?\b|euros?\b|naira\b|quid\b)"
_MONEY_WORD = r"(?:budget|price[ds]?|cost(?:s|ing)?|spend|pay|worth|cheaper)"
_LIMIT = (r"under|below|less than|cheaper than|up to|no more than|not more than|max(?:imum)?(?:\s+of)?|over|above|more than|at least|"
          r"starting (?:at|from)|from|between")
_AMOUNT = rf"{_CUR}?\s*\d[\d,]*(?:\.\d+)?\s*k?"


def money_only(text: str) -> str:
    """The parts of the message where the customer clearly means money, for the price filter ("" = none)."""
    q = _clean(text)
    out = []
    span = rf"(?:(?:{_LIMIT})\s+)?{_AMOUNT}(?:\s*(?:and|to|-)\s*{_AMOUNT})?"
    for m in re.finditer(span, q):
        s = m.group(0)
        after = q[m.end():]
        before = q[:m.start()]
        signed = re.search(_CUR, s) or re.match(rf"\s*{_AFTER}", after)
        cheaper = s.startswith("cheaper")
        said = cheaper or re.search(rf"\b{_MONEY_WORD}(?:\s+(?:is|are|of|range|limit|max|maximum|around|about|:))*\s*:?\s*$", before)
        limited = re.match(_LIMIT, s) or re.search(r"\d\s*k?\s*(?:and|to|-)\s*\D?\s*\d", s)
        if said and not cheaper and re.search(r"\b(?:price[ds]?|cost(?:s|ing)?)\b[^a-z]*(?:of\s*|for\s*)?$", said.group(0)) and not re.match(_LIMIT, s):
            said = None                                          # "the price of 25-40 mm clips": a size
        unit = re.match(r"\s*[a-z]", after) and not re.match(rf"\s*(?:{_AFTER}|each\b|per\b|a piece\b|or\b|and\b|for\b|in\b|max\b|total\b|please\b|if\b|with\b|but\b|excl|incl|plus\b|on\b|as\b)", after)
        if signed and limited:
            out.append(s)
        elif said and not unit:
            word = "" if cheaper else said.group(0)
            out.append(s if limited else ("up to " + s if "budget" in word or "spend" in word or "pay" in word else ""))
        elif signed and re.search(r"\b(?:budget|spend|pay)\b[^.?!\n]*$", before):
            out.append("up to " + s)
    # "k" and the amounts keep their sign, so the currency is still read from them
    signs = "".join(sorted({c for s in out for c in s if c in "£$€₦"}))
    names = {"gbp": "£", "pound": "£", "quid": "£", "usd": "$", "dollar": "$", "eur": "€", "ngn": "₦", "naira": "₦"}
    if out and not signs:
        signs = next((v for k, v in names.items() if re.search(rf"\d\s*k?\s*{k}|{k}\s*\d", q)), "")
        out = [re.sub(r"(\d[\d,.]*\s*k?)", signs + r"\1", s) if signs else re.sub(r"\b(?:gbp|usd|eur|ngn)\b", "", s) for s in out]
    return " . ".join(s.strip() for s in out if s.strip())


_BRANDS: dict = {}


def brands(cur, tenant_id: int) -> list:
    at, got = _BRANDS.get(tenant_id, (0, []))
    if time.time() - at > 120:
        cur.execute("""SELECT DISTINCT lower(trim(brand)) FROM documents WHERE tenant_id=%s AND type='product'
                          AND length(trim(coalesce(brand, ''))) > 1""", (int(tenant_id),))
        got = sorted((r[0] for r in cur.fetchall()), key=len, reverse=True)
        _BRANDS[tenant_id] = (time.time(), got)
    return got


def brand_asked(text: str, own: list) -> str:
    """The business's own brand the customer asks for ("by Pegler", "Pegler brand", "brand: Pegler"); "" = none."""
    q = " ".join(_clean(text).split())
    for b in own:
        e = re.escape(b)
        if re.search(rf"(?:\bbrand\s*(?:is|:|=)?\s*|\bby\s+|\bmade by\s+){e}(?!\w)|(?<!\w){e}\s+brand\b", q):
            return b
    return ""


def filters(cur, text: str, tenant_id: int) -> list:
    """[(what, sql, params)]: what = stock | price | brand."""
    import search as S
    out = []
    q = _clean(text)
    out.append(("stock", "in_stock = FALSE" if re.search(r"\bout[\s-]?of[\s-]?stock\b", q) else "in_stock = TRUE", []))
    money = money_only(text)
    if money:
        parts, params = S._parse_filters_sql(money, S._get_tenant_currency(tenant_id), tenant_id)
        for p in parts:
            n = p.count("%s")
            if "price_m" in p:
                out.append(("price", p, params[:n]))
            params = params[n:]
    b = brand_asked(text, brands(cur, tenant_id))
    if b:
        out.append(("brand", "lower(trim(brand)) = %s", [b]))
    return out


# ── the search ───────────────────────────────────────────────────────────────

_COLS = """id, title, content, url, sku, brand, price_min, price_max, in_stock, type, categories_text, site_url,
           tenant_id, image_url, COALESCE(currency, '') AS currency"""


def _lex(cur, words: set) -> dict:
    """Each word as the search index keeps it: valves → valv."""
    words = sorted(words)
    out = {}
    cur.execute("SELECT w, tsvector_to_array(to_tsvector('english', w)) FROM unnest(%s::text[]) w",
                ([w for w in words if not w.startswith("-") and not re.fullmatch(_NUM, w)],))
    for w, l in cur.fetchall():
        out[w] = l[0] if len(l) == 1 else (w if not l else None)
    for w in words:
        out.setdefault(w, w)
    return {k: v for k, v in out.items() if v}


def _match(cur, tenant_id, segs, where, params, share=False):
    """Every product that has the customer's words → [{id: score} per part], and the products by title words."""
    groups = [_groups(s) for s in segs]
    words = {w for g in groups for _n, alts in g for a in alts for w in a}
    if not words:
        return ([{} for _ in segs], [0.0 for _ in segs], {}) if share else [{} for _ in segs]
    lex = _lex(cur, words)
    cur.execute(f"""SELECT l, array_agg(d.id) FROM unnest(%s::text[]) l
                      JOIN documents d ON d.search_vector @@ (('''' || replace(l, '''', '''''') || '''')::tsquery)
                     WHERE d.tenant_id=%s AND d.type='product' AND {where} GROUP BY l""",
                [sorted(set(lex.values())), int(tenant_id)] + params)
    has = {l: set(ids) for l, ids in cur.fetchall()}
    ids = sorted({i for s in has.values() for i in s})
    titles = {}
    if ids:
        cur.execute("""SELECT id, tsvector_to_array(to_tsvector('english', concat_ws(' ', title, sku, brand, categories_text))),
                              regexp_replace(lower(coalesce(sku, '')), '[^a-z0-9]', '', 'g')
                         FROM documents WHERE tenant_id=%s AND id = ANY(%s)""", (int(tenant_id), ids))
        titles = {i: (set(l), s) for i, l, s in cur.fetchall()}
    # Worked out once, not again for every line of a long list (27 Dec 2026).
    in_title, by_sku, done = {l: {i for i in s if l in titles[i][0]} for l, s in has.items()}, {}, {}
    for i, (_l, sku) in titles.items():
        if len(sku) >= 4:
            by_sku.setdefault(sku, []).append(i)
    cur.execute(f"SELECT count(*) FROM documents d WHERE d.tenant_id=%s AND d.type='product' AND {where}", [int(tenant_id)] + params)
    total = max(1, cur.fetchone()[0])
    out, shares = [], []
    for seg, gs in zip(segs, groups):
        score, best, known = Counter(), Counter(), []
        had, bhad = score.get, best.get
        codes = {re.sub(r"[^a-z0-9]", "", c) for c in seg.split()} - {""}
        for num, alts in gs:
            key = frozenset(frozenset(a) for a in alts)
            if key not in done:
                named, any_ = set(), set()
                for a in alts:
                    ls = [lex.get(w) for w in a]
                    if not ls or not all(ls):
                        continue
                    any_ |= set.intersection(*[has.get(l, set()) for l in ls])
                    named |= set.intersection(*[in_title.get(l, set()) for l in ls])
                done[key] = (named, any_)
            named, any_ = done[key]
            if not any_:
                continue
            known.append((num, any_))
            w = min(1.4, max(0.8, math.log(1 + total / len(any_)))) * (0.5 if num else 1)
            less = 0.3 * w
            for i in any_:
                if i in named:
                    score[i] = had(i, 0) + w
                    best[i] = bhad(i, 0) + w
                else:
                    score[i] = had(i, 0) + less
        for code in codes:                                       # the exact code
            for i in by_sku.get(code, []):
                score[i] += 5; best[i] += 5
        if not any(not n for n, _a in gs) and not any(v >= 5 for v in best.values()):
            score = Counter()                                    # only numbers: they don't say which product
        elif score:
            top = max(best.values(), default=0) or max(score.values())
            score = Counter({i: s for i, s in score.items() if s >= 0.3 * top})
        whole = 0.0                                              # how many of the words the best product has
        if score:
            first = max(score, key=score.get)
            ws = [hits for num, hits in known if not num]
            whole = sum(first in h for h in ws) / len(ws) if ws else 0.0
        out.append(dict(score)); shares.append(whole)
    return (out, shares, titles) if share else out


def _near(cur, tenant_id, vec, where, params, least):
    """The products closest in meaning (any language). Every product is compared, not a sample."""
    if vec is None:
        return []
    lit = "[" + ",".join(str(x) for x in vec) + "]"
    cur.execute(f"""WITH d AS MATERIALIZED (SELECT id, embedding <=> %s::vector AS dist FROM documents d
                                            WHERE tenant_id=%s AND type='product' AND embedding IS NOT NULL AND {where})
                    SELECT id, dist FROM d ORDER BY dist, id""", [lit, int(tenant_id)] + params)
    rows = cur.fetchall()
    if not rows:
        return []
    line = min(FAR, rows[0][1] + NEAR)
    return [i for n, (i, d) in enumerate(rows) if d <= line or n < least]


def _spread(ids: list, n: int) -> list:
    return ids if len(ids) <= n else [ids[int(k * len(ids) / n)] for k in range(n)]


def find(tenant_id: int, text: str, vec=None, before: list = None, vec_before=None, least: int = 8, room: int = None,
         any_stock: bool = False) -> dict:
    """{"docs": the products, best first, "many": [{asked, count, differ}] = parts where too many fit to read,
    "left": products sharing some of the words that didn't fit in}. before: what the customer said just before, when
    your AI Agent had asked them something ("22 mm" answers "which size of valve?")."""
    import search as S
    room = room or max(1, READ_CHARS // LINE_CHARS)
    conn = S._get_pg_conn()
    try:
        cur = conn.cursor()
        keep = [k for k in filters(cur, text, tenant_id) if not (any_stock and k[0] == "stock")]
        plain = text
        if any(w == "price" for w, _s, _p in keep):              # the amount isn't a size to look for
            plain = re.sub(rf"(?:(?:{_LIMIT})\s+)?{_CUR}\s*\d[\d,.]*\s*k?(?:\s*(?:and|to|-)\s*{_CUR}?\s*\d[\d,.]*\s*k?)?", " ", _clean(text))
        segs = segments(plain) or [plain]
        # A list: each line is one thing, also with commas in it ("1/2 inch ball valve, PN16") (27 Dec 2026).
        rows = [x for x in plain.split("\n") if segments(x)]
        rows = [(x, segments(x)) for x in rows] if len(rows) > 1 else []
        room = max(room, len(rows))
        joined = [f"{_clean(b)} {plain}".replace("\n", " ") for b in (before or []) if (b or "").strip()]
        while True:
            where = " AND ".join(s for _w, s, _p in keep) or "TRUE"
            params = [p for _w, _s, ps in keep for p in ps]
            one = " ".join(segs) if len(segs) > 1 else ""        # "gate valves, stainless steel, 2 inch" is one product
            whole = [" ".join(ss) for _x, ss in rows]
            scored, shares, titles = _match(cur, tenant_id, joined + (whole or segs) + ([one] if one else []), where, params, share=True)
            if one:
                last = scored.pop()
                if shares[-1] >= 0.99:
                    segs, scored, whole = [one], scored[:len(joined)] + [last], []
            first = []                                           # list lines: their best product always has a place
            if whole:
                by_row = scored[len(joined):]
                again = [x for (_t, ss), w in zip(rows, shares[len(joined):]) if w < 0.99 and len(ss) > 1 for x in ss]
                segs = whole + again                             # a line that names several things: each on its own too
                scored = scored + (_match(cur, tenant_id, again, where, params) if again else [])
                first = [_exact(sc, x, titles) for (x, _ss), sc in zip(rows, by_row)]
            near = _near(cur, tenant_id, vec, where, params, least)
            if vec_before is not None:
                near = list(dict.fromkeys(_near(cur, tenant_id, vec_before, where, params, least) + near))
            drop = next((w for w in ("brand", "price") if any(k[0] == w for k in keep)), None)
            if any(scored) or near or not drop:
                break
            keep = [k for k in keep if k[0] != drop]             # a brand or a price never empties the list
        lists, many, also = [], [], []
        rank = {i: n for n, i in enumerate(near)}
        for seg, sc in zip(joined + segs, scored):
            if not sc:
                continue
            order = sorted(sc, key=lambda i: (-round(sc[i], 3), rank.get(i, 10 ** 6), i))
            top = [i for i in order if sc[i] >= 0.85 * sc[order[0]]]
            if len(top) > room:
                many.append({"asked": seg, "ids": top})
                order = _spread(top, EXAMPLES)
            else:                                                # all that fit, then the nearest of those sharing only some words
                part = order[len(top):]
                also += part[ALSO:]
                order = top + part[:ALSO]
            lists.append(order)
        if len(near) > room and not any(scored):
            many.append({"asked": plain, "ids": near, "about": True})
            near = _spread(near, EXAMPLES)
        elif any(scored):                                        # found by their words: meaning only adds a few
            also += near[ALSO:]
            near = near[:EXAMPLES if many else ALSO]
        lists.append(near)
        want = {i for l in lists for i in l}
        ids, k = list(dict.fromkeys(i for i in first if i))[:room], 0
        want |= set(ids)
        while len(ids) < min(room, len(want)):                   # each part of the message gets its share
            for l in lists:
                if k < len(l) and l[k] not in ids and len(ids) < room:
                    ids.append(l[k])
            k += 1
        docs = _load(conn, tenant_id, ids)
        # The answer to our own question narrows what came before: the last many wins
        told = ""                                                # the number it gave in its last question stays true
        if joined:
            was = _match(cur, tenant_id, [_clean(before[0]).replace("\n", " ")], where, params)[0]
            n = sum(1 for v in was.values() if v >= 0.85 * max(was.values()))
            if n > room:
                told = f"{n} of the business's products fit what the customer asked before (\"{before[0][:120].strip()}\")."
        if joined and many and any(scored[:len(joined)]) and not any(m["asked"] in joined for m in many):
            many = []
        seen, uniq = set(), []
        for m in many:
            m["count"] = len(m["ids"])
            if m["count"] not in seen:                           # only the ones that are kept are looked into
                seen.add(m["count"]); uniq.append(m)
                m["differ"] = _differ(cur, tenant_id, m["ids"], m["asked"])
            del m["ids"]
        cur.close()
        return {"docs": docs, "many": uniq, "told": told, "left": len(want | set(also)) - len(ids)}
    finally:
        conn.close()


def _exact(score: dict, line: str, titles: dict):
    """A list line's best product; among equals the one with no other number in its name (1/2 inch, not 1 1/2 inch), then
    the one with most of the line's words, everyday ones too ("check valve")."""
    if not score:
        return None
    top = max(score.values())
    said = _forms(_QTY.sub("", line) or line)
    other = lambda i: len({w.lstrip("-") for w in titles[i][0] if re.search(r"\d", w)} - said) if i in titles else 9     # noqa: E731
    return min((i for i, v in score.items() if v >= 0.9 * top), key=lambda i: (other(i), -len(said & titles[i][0]) if i in titles else 0, -round(score[i], 3), i))


def _load(conn, tenant_id, ids):
    if not ids:
        return []
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(f"SELECT {_COLS} FROM documents WHERE tenant_id=%s AND id = ANY(%s)", (int(tenant_id), ids))
    by = {r["id"]: dict(r) for r in cur.fetchall()}
    cur.close()
    return [by[i] for i in ids if i in by]


def _differ(cur, tenant_id, ids, asked) -> str:
    """What sets these products apart, from their own names, categories and prices."""
    import search as S
    cur.execute("SELECT title, categories_text, price_min, COALESCE(currency, '') FROM documents WHERE tenant_id=%s AND id = ANY(%s)",
                (int(tenant_id), ids))
    rows = cur.fetchall()
    said = {p for p in _PART.findall(_clean(asked))}
    said |= {s[:-1] for s in said if s.endswith("s")} | {s + "s" for s in said}
    words, cats, prices = Counter(), Counter(), []
    for t, c, p, code in rows:
        seen = set()
        for m in re.finditer(rf"{_NUM}\s*(?:mm|cm|m|inch|in|kg|g|l|ml|bar|v|w)\b|[^\W\d_]{{3,}}[\d]*|[a-z]+\d+", _clean(t)):
            w = re.sub(r"\s+", " ", m.group(0))
            if w not in said and w not in _CHAT:
                seen.add(w)
        words.update(seen)
        cats.update({x.strip() for x in (c or "").split(",") if x.strip()})
        if p and p > 0:
            prices.append((float(p), code))
    n = len(rows) or 1
    out = [f"{w} ({k})" for w, k in words.most_common(60) if 0.01 * n <= k <= 0.95 * n][:30]
    bits = ["words in their names: " + ", ".join(out)] if out else []
    if len(cats) > 1:
        bits.append("categories: " + ", ".join(f"{c} ({k})" for c, k in cats.most_common(20)))
    if prices and min(prices)[0] != max(prices)[0]:
        bits.append("prices from " + S._fmt_currency_val(*min(prices), tenant_id) + " to " + S._fmt_currency_val(*max(prices), tenant_id))
    return "; ".join(bits)


def note(found: dict) -> str:
    """For your AI Agent, only when something had to be left out."""
    out = []
    for m in found.get("many") or []:
        n = "Hundreds" if m.get("about") else m["count"]         # found by meaning: not an exact number
        out.append(f"PRODUCTS THAT FIT — {n} of the business's products fit what the customer asked for "
                   f"(\"{m['asked'][:160].strip()}\"). That is too many to show at once: the business data below has only examples of them. What "
                   f"sets them apart: {m['differ'] or 'see the examples'}. Tell the customer the business has these "
                   + ("" if m.get("about") else f"({n} of them) ") +
                   "and ask ONE short question that narrows it down best (the size, type or material), naming a few real "
                   "choices from this line. Once they answer, all of them are searched again. The business does offer this: never say it "
                   "isn't on the list, never present the examples as everything there is, and don't hand over.")
    if found.get("left") and not out:
        out.append(f"MORE PRODUCTS — {found['left']} more products share some of the customer's words and are not in the business data below. "
                   "If what they asked for isn't clearly there, ask for the size, type or product code; never say the "
                   "business doesn't have it.")
    if found.get("told"):
        out.append(f"SAID EARLIER — {found['told']} That number, and the types and sizes you named from them, were right: never "
                   "correct or take back what you said about them. The business data below is only what fits the customer's answer.")
    return ("\n\n[PRODUCT SEARCH]\n" + "\n".join(out)) if out else ""


def chunks(docs: list, tenant_id: int) -> list:
    """The products as the AI reads them: full details while there is room, else shorter ones for all of them."""
    import search as S
    full = int(os.getenv("RAG_CHUNK_MAX_CHARS", "900"))
    for size in (full, 400, 150, 60, 1):
        out = [S._format_doc(d, max_chars=size, tenant_id=tenant_id) for d in docs]
        if sum(map(len, out)) <= max(READ_CHARS, 12 * full) or size == 1:
            return out


def embed_many(texts: list) -> list:
    """One call for all the texts; None where it failed."""
    import search as S
    out = []
    for k in range(0, len(texts), 500):
        part = [(t or "").strip()[:2000] or "empty" for t in texts[k:k + 500]]
        try:
            r = S._get_openai_client().embeddings.create(model=os.getenv("OPENAI_EMBED_MODEL", "text-embedding-3-small"), input=part)
            out += [[float(x) for x in d.embedding] for d in r.data]
        except Exception as e:
            print("⚠️ product_search embeddings:", e)
            out += [None] * len(part)
    return out


def named_before(docs: list, history: list) -> set:
    """Ids of the products your AI Agent already named in this conversation: they stay in what it reads, so a price it gave
    is still there for the next question ("the same in 80")."""
    parts = lambda t: [p[:-1] if len(p) > 3 and p.endswith("s") else p for p in _PART.findall(_clean(t))]     # noqa: E731
    said = [set(parts(m.get("content"))) for m in history or [] if isinstance(m, dict) and m.get("role") == "assistant"]
    out = set()
    for d in docs or []:
        t = parts(d.get("title"))
        nums, words = {p for p in t if p[0].isdigit()}, {p for p in t if not p[0].isdigit() and len(p) > 2}
        if words and any(nums <= s and len(words & s) >= 0.6 * len(words) for s in said):
            out.add(d.get("id"))
    return out


EARLIER = ("\n\n[YOUR EARLIER MESSAGES] The products and prices in your earlier messages were checked against the business's list when "
           "you sent them. The business data for this message is only what fits this message: something from earlier not being in it "
           "doesn't make it wrong. Never correct, doubt or take back an earlier message unless the business data now says something different.")


def said_before(history: list) -> list:
    """What the customer said just before, when your AI Agent's last message asked something."""
    h = [m for m in history or [] if isinstance(m, dict) and m.get("role") in ("user", "assistant") and m.get("content")]
    if not h or h[-1]["role"] != "assistant" or not re.search(r"[?？؟;]\s*", str(h[-1]["content"])[-600:]):
        return []
    import search as S
    prev = [S._clean_search_query(str(m["content"]))[:400] for m in h if m["role"] == "user"][-2:]
    return [" ".join(prev)] if prev else []
