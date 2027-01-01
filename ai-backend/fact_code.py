"""fact_code.py - the parts of the fact check that are 100% code (26 Dec 2026, approved: seven parts).

  sentences_ok   each price belongs to the product beside it; "not on our list" is searched again;
                 a correct earlier price is never taken back; promises need proof
  second         the second check: a sentence the small AI check doubts is looked up in everything the
                 business wrote. Proved, or on the "Always fine" list -> it stays
  proof_text     only the information the small AI check needs for this reply
  page_part      the part of a website page that is about the question
Every problem has a key, so Admin can count the same problem across businesses. Uses no AI.
"""
import difflib
import html
import os
import re

import fact_rules as R

_TOK = re.compile(r"\d+(?:[./,]\d+)*|[^\W\d_]+")
_NEG = re.compile(r"n't\b|\b(?:not|no|never|cannot|unable|without|neither|nor|pas|sans|nunca|jamais|n\u00e3o|nicht|kein\w*)\b", re.I)
_FILL = {"unfortunately", "sorry", "afraid", "however", "currently", "moment", "though", "anything", "called", "item", "items",
         "product", "products", "range", "list", "our", "those", "these", "that", "this", "really", "right", "now", "but", "it", "them",
         "supply", "offer", "stock", "have", "aren", "isn", "don", "doesn", "is", "are", "t", "s", "we", "ll", "ve"}
_NOT_A_PRODUCT = re.compile(r"\b(?:price[sd]?|stock|size|sizes|information|details?|date|delivery|discounts?|refunds?|returns?|answer|written|"
                            r"precio|prix|livraison|entrega)\b", re.I)
_BACK = re.compile(r"\b(?:earlier|previous(?:ly)?|before|last message|i (?:said|gave|quoted|told))\b[^.!?\n]{0,80}\b(?:wrong|mistake|incorrect|error|not right|"
                   r"not correct)\b|\b(?:wrong|mistake|incorrect|error|correction)\b[^.!?\n]{0,80}\b(?:earlier|previous(?:ly)?|before|i (?:said|gave|quoted|told)|price)\b"
                   r"|\b(?:erreur|tromp\u00e9|error|equivoqu\u00e9|engano|errado)\b[^.!?\n]{0,60}\b(?:prix|precio|pre\u00e7o)\b", re.I)


def lean() -> bool:
    """Less text per call (GUARD_LEAN=off puts back the full text)."""
    return (os.getenv("GUARD_LEAN") or "on").strip().lower() not in ("0", "off", "false", "no")


def toks(text: str) -> list:
    out = []
    for w in _TOK.findall(html.unescape(text or "").lower()):
        out.append(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") and w.isalpha() else w)
    return out


def sentences(text: str) -> list:
    out = []
    for line in re.split(r"\n+", text or ""):
        out += [s.strip() for s in re.split(r"(?<=[.!?\u061f\u3002])\s+(?=[^\s\d]|\d)", line) if s.strip(" -*\u2022")]
    return out


def _stems(text: str) -> set:
    return {w[:5] for w in toks(text) if w.isalpha() and len(w) >= 4}


def _nums(text: str) -> set:
    import guardrail as G
    return G._numbers(text)


# -- which product is a price beside ----------------------------------------------

def _named(sentence: str, products: list) -> list:
    """[(position, product)] whose whole name is in the sentence; the fullest name wins."""
    st = toks(sentence)
    have, got = set(st), []
    for d in products:
        t = set(toks(d.get("title")))
        if t and any(x.isalpha() for x in t) and t <= have:
            got.append((t, d))
    got = [(t, d) for t, d in got if not any(t < o for o, _ in got)]
    out = []
    for t, d in got:
        body = [m for m in _TOK.finditer(html.unescape(sentence).lower())]
        pos = [m.end() for m in body if (toks(m.group(0)) or [""])[0] in t]
        out.append((pos[min(len(t), len(pos)) - 1], frozenset(t), d))
    return out


def _amounts(sentence: str) -> list:
    import guardrail as G
    out = []
    for m in G._MONEY.finditer(html.unescape(sentence)):
        v = G._num(m.group("a") or m.group("b") or m.group("c"))
        if v is not None and not m.group("k"):
            out.append((m.start(), round(v, 2), m.group(0).strip()))
    return out


def _own_price(value: float, names: frozenset, facts) -> bool:
    """The amount is this product's: its price, its price range, or written with it."""
    for d in facts.products:
        if frozenset(toks(d.get("title"))) != names:
            continue
        lo, hi = d.get("price_min"), d.get("price_max")
        lo, hi = float(lo) if lo is not None else None, float(hi) if hi is not None else None
        if value in {round(x, 2) for x in (lo, hi) if x is not None} or (lo is not None and hi is not None and lo <= value <= hi):
            return True
        if value in _nums(html.unescape(d.get("content") or "")):
            return True
    words = {w for w in names if w.isalpha() and len(w) >= 3}
    for src in ("about", "instruction", "website"):
        for line in html.unescape(facts.source_text(src)).split("\n"):
            if value in _nums(line) and (not words or len(words & set(toks(line))) * 2 >= len(words)):
                return True
    return False


def pairs(text: str, facts) -> list:
    """[(sentence, amount text, value, product name tokens, product)] for amounts beside a named product."""
    out = []
    for s in sentences(text):
        am = _amounts(s)
        named = _named(s, facts.products) if am else []
        if not named:
            continue
        for at, v, shown in am:
            before = [n for n in named if n[0] <= at]
            p = max(before, key=lambda n: n[0])[0] if before else min(named, key=lambda n: n[0])[0]
            same = [n for n in named if n[0] == p]
            if len({n[1] for n in same}) == 1:      # two names end at the same word: not clear, left to the AI check
                out.append((s, shown, v, same[0][1], same[0][2]))
    return out


# -- the sentences ------------------------------------------------------------------

def _p(quote, why, key):
    return {"quote": (quote or "")[:300], "why": why, "key": key}


def on_list(name: str, facts, tenant_id: int = 0) -> list:
    """Products whose name, brand or code has every word of `name`."""
    want = {w for w in toks(R.in_own_words(tenant_id, name) if tenant_id else name) if w not in _FILL}
    if not want or not any(w.isalpha() and len(w) >= 3 for w in want):
        return []
    return [d for d in facts.products if d.get("type") not in ("product_inactive", "product_off", "product_held")
            and d.get("in_stock") is not False
            and want <= set(toks(f"{d.get('title') or ''} {d.get('brand') or ''} {d.get('sku') or ''}"))]


def sentences_ok(reply: str, facts, customer_text: str = "", history: list = None, statuses: list = None, tenant_id: int = 0) -> list:
    import guardrail as G
    out, said = [], G._numbers(customer_text)
    for s, shown, v, names, d in pairs(reply, facts):
        if v in said or _own_price(v, names, facts):
            continue
        other = next((o for o in facts.products if v in {round(float(o[k]), 2) for k in ("price_min", "price_max") if o.get(k) is not None}), None)
        if other:
            out.append(_p(s, f"{shown} is the price of {other.get('title')}, not of {d.get('title')}.", "price_other"))
    no = [v for r in R.of("no") for v in R.variants(r["words"])]
    gone = {G._norm(x.get("name")) for x in statuses or [] if x.get("status") in ("inactive", "out_of_stock", "photo_unmatched")}
    proof = None
    for s in sentences(reply):
        n = R.norm(s)
        hit = next((x for x in sorted(no, key=len, reverse=True) if R.has(n, x)), None)
        if hit and not _NOT_A_PRODUCT.search(n.replace(hit, " ")):
            st = set(toks(s))
            names = [x["name"] for x in statuses or [] if x.get("kind") == "item" and G._norm(x["name"]) not in gone
                     and x.get("status") != "outside" and set(toks(x["name"])) - _FILL and (set(toks(x["name"])) - _FILL) <= st]
            rest = " ".join(w for w in toks(n.replace(hit, " ")) if w not in _FILL and w not in _chat_words())
            for name in names or ([rest] if rest and not gone else []):
                if tenant_id:
                    facts.add_products(G.lookup_products(tenant_id, [R.in_own_words(tenant_id, name)]))
                got = on_list(name, facts, tenant_id)
                if got:
                    many = f"{len(got)} products on the list fit this" if len(got) > 1 else f"{got[0].get('title')} is on the list"
                    out.append(_p(s, f"{many}: " + "; ".join(str(d.get("title")) for d in got[:5]) + "." if len(got) > 1 else many + ".", "said_no"))
                    break
        if s.rstrip().endswith(("?", "\u061f")) or _NEG.search(n) or hit:
            continue
        for r in R.of("promise"):
            w = next((x for x in R.variants(r["words"]) if R.has(n, x)), None)
            if not w or re.search(r"\byou(?:'d| would)? (?:need|needed|want|like|asked|said|mentioned)\b", n):
                continue
            if proof is None:
                proof = R.norm(html.unescape(facts.all_text()))
            about = r["target"] or "other"
            alike = [x for o in R.of("promise") if (o["target"] or "other") == about and (about != "other" or o["id"] == r["id"]) for x in R.variants(o["words"])]
            if not any(R.has(proof, x) for x in alike):
                out.append(_p(s, f"Nothing this business wrote says \u201c{w}\u201d.", "promise:" + about))
                break
    if history and _BACK.search(reply or ""):
        earlier = [p for h in history if isinstance(h, dict) and h.get("role") == "assistant" for p in pairs(str(h.get("content") or ""), facts)]
        right = {p[3]: p for p in earlier if _own_price(p[2], p[3], facts)}
        for s in sentences(reply):
            if _BACK.search(s) and right and not s.rstrip().endswith(("?", "\u061f")):
                named = {n[1] for n in _named(s, facts.products)}
                k = next((x for x in named if x in right), None) or (next(iter(right)) if not named and len(right) == 1 else None)
                if k:
                    out.append(_p(s, f"The earlier price was right: {right[k][4].get('title')} is {right[k][1]}.", "taken_back"))
    return out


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


def _chat_words() -> set:
    return _CHAT


# -- always fine, and the second check ------------------------------------------------

def always_fine(sentence: str) -> bool:
    n = R.norm(sentence).strip(" .!?")
    for r in R.of("fine"):
        f = R.norm(r["words"]).strip(" .!?")
        if f and R.has(n, f) and len(toks(f)) >= 0.6 * len(toks(n)) and _nums(n) <= _nums(f):
            return True
    return False


def _sentence_of(quote: str, reply: str) -> str:
    q = R.norm(quote).strip(" .\"'")
    ss = sentences(reply)
    hit = [s for s in ss if q and (q in R.norm(s) or R.norm(s).strip(" .") in q)]
    if hit:
        return " ".join(hit)
    best = max(ss, key=lambda s: difflib.SequenceMatcher(None, q, R.norm(s)).ratio(), default="")
    return best if best and difflib.SequenceMatcher(None, q, R.norm(best)).ratio() >= 0.75 else quote


def proved(sentence: str, facts) -> bool:
    """The business wrote this itself: one passage has its numbers and nearly all of its words."""
    import guardrail as G
    if G.quote_found(sentence, facts.all_text()) and len(toks(sentence)) >= 4:
        return True
    want, nums, neg = _stems(sentence), _nums(sentence), bool(_NEG.search(sentence))
    if len(want) < 3:
        return False
    for p in _passages(facts):
        if nums <= _nums(p) and bool(_NEG.search(p)) == neg and len(want & _stems(p)) >= 0.8 * len(want):
            return True
    return False


def _passages(facts) -> list:
    out = []
    for d in facts.products:
        import guardrail as G
        out.append(html.unescape(G._doc_text(d)).replace("\n", " "))
    for src in ("about", "instruction"):
        out += pieces(facts.source_text(src))
    for d in facts.website:
        out += pieces(d.get("content") or "")
    return out


def second(problems: list, reply: str, facts) -> list:
    """The problems that stay. AI doubts: looked up in everything the business wrote.
    Code problems: only the Always fine list lets them through (never a price)."""
    keep = []
    for p in problems:
        key, s = p.get("key") or "", _sentence_of(p.get("quote") or "", reply)
        if key not in ("amount", "currency", "price_other") and always_fine(s):
            continue
        if key in ("ai:2", "ai:3", "ai:0") and proved(s, facts):
            continue
        if key == "ai:2":           # a price: right when every amount beside a product is its own
            pr = [x for x in pairs(s, facts)]
            if pr and len(pr) == len(_amounts(s)) and all(_own_price(x[2], x[3], facts) for x in pr) and re.search(r"\b(?:price|cost)", p.get("why") or "", re.I) \
                    and not re.search(r"\b\d+\s*(?:hour|day|week|month)|%", s):
                continue
        keep.append(p)
    return keep


def still_there(problems: list, second_reply: str) -> list:
    """Doubted sentences that are still in the rewritten reply."""
    ss = [R.norm(s).strip(" .") for s in sentences(second_reply)]
    whole, out = R.norm(second_reply), []
    figures = lambda t: sorted(re.findall(r"\d+(?:[.,]\d+)*", t))
    for p in problems:
        if not (p.get("key") or "").startswith("ai:"):
            continue                 # code problems are found again by the code itself
        q = R.norm(p.get("quote")).strip(" .\"'")
        if len(q) >= 8 and (q in whole or any(figures(q) == figures(s)      # another price = another sentence (29 Dec 2026)
                                            and difflib.SequenceMatcher(None, q, s).ratio() >= 0.88 for s in ss)):
            out.append(_p(p.get("quote"), "Still in the second draft. " + (p.get("why") or ""), p.get("key")))
    return out


# -- only the information that is needed ------------------------------------------------

def pieces(text: str, size: int = 420) -> list:
    """Short passages, cut between sentences."""
    out, cur = [], ""
    for s in sentences(html.unescape(text or "")):
        if cur and len(cur) + len(s) > size:
            out.append(cur)
            cur = ""
        cur = (cur + " " + s).strip()
    return out + ([cur] if cur else [])


def _lang(text: str) -> str:
    try:
        import reply_language
        return reply_language.detect((text or "")[:1500]) or "en"
    except Exception:
        return "en"


def other_language(a: str, b: str) -> bool:
    """True when two texts don't share their small everyday words (works for any language)."""
    if _lang(a) != _lang(b):
        return True
    small = lambda t: {w for w in _TOK.findall((t or "").lower()) if w.isalpha() and len(w) <= 4}
    x, y = small(a), small(b)
    return len(x) >= 4 and len(y) >= 8 and len(x & y) < 0.15 * len(x)


def _best(text: str, about: str, room: int) -> str:
    """The passages about this, in their own order. In another language: from the start, twice the room."""
    text = html.unescape(text or "").strip()
    if len(text) <= room:
        return text
    if other_language(about, text):
        return text[:room * 2]
    want, nums = _stems(about), {n for n in _nums(about) if n > 1}
    ps = pieces(text)
    score = [len(want & _stems(p)) + 2 * bool(nums & _nums(p)) for p in ps]
    if not any(score):
        return text[:room]
    rank = sorted(range(len(ps)), key=lambda i: (-score[i], i))
    use, left = [], room
    for i in rank:
        if len(ps[i]) <= left:
            use.append(i)
            left -= len(ps[i])
    return " \u2026 ".join(ps[i] for i in sorted(use)) if use else text[:room]


def page_part(doc: dict, message: str, room: int = 900) -> str:
    return _best(doc.get("content") or "", message, room)


KEEP_WHOLE = ("PRICE FROM THE PRICE RULES", "PRODUCT NOTE", "SENDING THE QUOTATION", "ADDED FOR THE RFQ AGENT", "MADE-TO-ORDER PRODUCTS")


def pages_needed(asked: bool, relevant: set, statuses: list, docs: list, understood: bool = True) -> tuple:
    """(the website pages this reply needs, True when it isn't sure). Picked by the understand step;
    the business's own corrections always stay. Not sure = every page, but only the passages about it."""
    import guardrail as G
    own = [d for d in docs if "-fix-" in str(d.get("id") or "") or d.get("type") in ("product_off", "product_inactive")]
    if not lean() or not understood:
        return docs, False
    if not asked:
        return own, False
    quotes = [s.get("quote") for s in statuses or [] if s.get("source") == "website" and s.get("quote")]
    pick = [d for d in docs if d in own or d.get("id") in (relevant or set())
            or any(G.quote_found(x, d.get("content") or "") for x in quotes)]
    if [d for d in pick if d not in own]:
        return pick, False
    if statuses and all(s.get("status") == "offered" for s in statuses):
        return own, False
    return docs, True


def proof_facts(reply: str, message: str, facts, statuses: list):
    """A smaller Facts: the products and passages this reply is about."""
    import guardrail as G
    about = " ".join([reply or "", (message or "")[:1500]] + [str(s.get("quote") or "") for s in statuses or []])
    have, nums = set(toks(about)), {v for _, v, _ in _amounts(reply)}
    quoted = {G._norm(s.get("quote")) for s in statuses or [] if s.get("source") == "list"}
    prods = []
    for d in facts.products:
        t = [w for w in toks(d.get("title")) if len(w) > 1 or w.isdigit()]
        price = {round(float(d[k]), 2) for k in ("price_min", "price_max") if d.get(k) is not None}
        share = sum(w in have for w in t) / max(1, len(t))
        if share >= 0.6 or (price & nums and share >= 0.3) or G._norm(d.get("title")) in quoted or d.get("type") == "product_inactive" and share >= 0.5:
            prods.append(d)
    prods = prods or facts.products[:12]
    reply_n, places = R.norm(reply), set()
    for r in R.of("proof"):
        if any(R.has(reply_n, v) for v in R.variants(r["words"])):
            places.add(r["target"])
    words = {p: [v for r in R.of("proof") if r["target"] == p for v in R.variants(r["words"])] for p in places}
    site = []
    for d in facts.website:
        named = any(R.has(R.norm(d.get("title")), v) for p in places for v in words[p])
        part = _best(d.get("content") or "", about, 1400 if named else 500)
        if named or len(_stems(part) & _stems(reply)) >= 2 or _nums(reply) & {n for n in _nums(part) if n > 1} or other_language(reply, part):
            site.append({**d, "content": part})
    ins = facts.instruction or ""
    small = G.Facts(_best(facts.about, about, 2500), ins if any(k in ins for k in KEEP_WHOLE) else _best(ins, about, 2500),
                    prods + site, facts.currency, getattr(facts, "tenant_id", 0))
    for k in ("on_hold", "verify_ok", "passed", "stock_out"):
        if getattr(facts, k, False):
            setattr(small, k, True)
    return small
