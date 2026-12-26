"""
price_tiers.py — a product whose price depends on the quantity (HubSpot step 2, item 3, 25 Dec 2026).

HubSpot has three kinds (its pricing model), and PhiXtra follows the one the business chose:
  volume      every unit is charged at the price of the tier the quantity reaches
  graduated   each part of the quantity is charged at the price of its own tier
  stairstep   one fixed price for the whole range
A tier is [first quantity, last quantity or None, price]. Prices are kept as text, exactly as in
HubSpot, every decimal. A quantity no tier covers has no price: nothing is ever made up.

ai-backend uses this same file (a link).
"""
import json
from decimal import Decimal

KINDS = ("volume", "graduated", "stairstep")


def _dec(v):
    try:
        d = Decimal(str(v).strip())
        return d if d.is_finite() else None
    except (ArithmeticError, ValueError):
        return None


def read(data: dict, currency: str = "", account_currency: str = ""):
    """HubSpot's own fields → {"model", "tiers"}, or None when they can't be used as they are.
    currency: the currency of the price the business matched. A tier price without a currency is
    in the account's own currency."""
    model = str((data or {}).get("hs_pricing_model") or "").strip().lower()
    if model not in KINDS:
        return None
    try:
        ranges = json.loads(data.get("hs_tier_ranges") or "[]")
        prices = json.loads(data.get("hs_tier_prices") or "[]", parse_float=str, parse_int=str)
        want, own = (currency or account_currency or "").upper(), (account_currency or "").upper()
        by_i = {}
        for p in prices:
            code = str(p.get("currency") or own).upper()
            if want and code and code != want:
                continue
            by_i[int(p["index"])] = _dec(p.get("price"))
        tiers, following = [], None
        for i, r in enumerate(ranges):
            a, b, price = int(r.get("start") or 0), r.get("end"), by_i.get(i)
            b = None if b in (None, "") else int(b)
            a = 1 if i == 0 and a == 0 else a                # HubSpot starts at 0; nobody orders none
            if price is None or price < 0 or (b is not None and b < a) or (i and a != following):
                return None
            tiers.append([a, b, format(price, "f")])
            if b is None:
                break
            following = b + 1
    except (TypeError, ValueError, KeyError, AttributeError):
        return None
    return {"model": model, "tiers": tiers} if tiers else None


def of(product):
    """The tiers of a products row (its attributes), or None."""
    t = (product or {}).get("tiers")
    if t:
        return t
    a = (product or {}).get("attributes")
    if not a or "tiers" not in a:
        return None
    try:
        return (json.loads(a) if isinstance(a, str) else a).get("tiers") or None
    except (TypeError, ValueError):
        return None


def _index(t: dict, q: Decimal):
    """The tier the quantity reaches; None when no tier covers it."""
    k = None
    for i, (a, b, _) in enumerate(t["tiers"]):
        if q >= a or (i == 0 and a == 1):
            k = i
    if k is None or q <= 0:
        return None
    b = t["tiers"][k][1]
    return None if b is not None and k == len(t["tiers"]) - 1 and q > b else k


def parts(t: dict, qty) -> list:
    """What the quantity costs: [{"i", "qty", "price", "from", "to", "fixed"}]. One part, except
    graduated, which has one for each tier reached. [] when no tier covers the quantity."""
    q = _dec(qty)
    k = _index(t, q) if t and q is not None else None
    if k is None:
        return []
    row = lambda i, n: {"i": i, "qty": float(n), "price": float(t["tiers"][i][2]), "from": t["tiers"][i][0],  # noqa: E731
                        "to": t["tiers"][i][1], "fixed": t["model"] == "stairstep"}
    if t["model"] != "graduated":
        return [row(k, q)]
    out, left = [], q
    for i in range(k + 1):
        a, b, _ = t["tiers"][i]
        n = left if i == k else min(left, Decimal(b - a + 1))
        if n > 0:
            out.append(row(i, n))
        left -= n
    return out


def unit_price(t: dict, qty):
    """The one price for a unit at this quantity, or None (not covered, several tiers, or a fixed price)."""
    ps = parts(t, qty)
    return ps[0]["price"] if len(ps) == 1 and not ps[0]["fixed"] else None


def span(a, b) -> str:
    return f"{a:,} or more" if b is None else (f"{a:,}" if a == b else f"{a:,} to {b:,}")


def facts(t: dict, money) -> str:
    """The product's prices in plain words, for the AI Agent."""
    each = "" if t["model"] == "stairstep" else " each"
    how = {"volume": "every unit is charged at the price of the tier the quantity reaches",
           "graduated": "each part of the quantity is charged at the price of its own tier",
           "stairstep": "one fixed price for the whole range, not a price for each unit"}[t["model"]]
    return ("Price by quantity (" + how + "): "
            + "; ".join(f"{span(a, b)}: {money(p)}{each}" for a, b, p in t["tiers"]))


def words(t: dict, qty, money) -> str:
    """The price for this quantity, without adding anything up: '£0.36 each', or for graduated
    '99 at £0.48 each, 400 at £0.42 each, 101 at £0.36 each'. '' when no tier covers it."""
    ps = parts(t, qty)
    if not ps:
        return ""
    if ps[0]["fixed"]:
        return f"{money(t['tiers'][ps[0]['i']][2])} in total, a fixed price for {span(ps[0]['from'], ps[0]['to'])}"
    if len(ps) == 1:
        return f"{money(t['tiers'][ps[0]['i']][2])} each"
    return ", ".join(f"{p['qty']:g} at {money(t['tiers'][p['i']][2])} each" for p in ps)
