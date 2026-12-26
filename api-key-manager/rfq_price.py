"""
rfq_price.py — Autonomous RFQ Agent, Part 2 (17 Dec 2026): price rules.

Approved mock-up https://claude.ai/artifact/KGhwmtLT6CWbeWwUtAeazC, board 2
(RFQ Agent › Price rules). The AI Agent never works out a price: PhiXtra adds
up the business's rules here, so the same details always give the same price.
On Growth and Scale (plan tick rfq.price_rules) the customer gets the price in
the chat straight away; the quotation document still waits for a manager
(decided 17 Dec 2026).

One file for the portal and the AI service (ai-backend/rfq_price.py is a
symlink to this file), so the chat price and the quotation price always match.

Rules (product_mto.rules, price_method 'rules'):
  bands    [{"min": 20, "price": 120}]          price of one item, by total quantity
  extras   [{"cond": C, "price": 12}]           added to each item when C matches
  oneoffs  [{"label": "Emboss plate", "cond": C, "price": 45}]   once per order
  zones    [{"label": "Zone 1", "covers": "M, SK", "price": 25}] delivery per order;
           price None = the team adds it; covers '' = everywhere else
A condition C is {"d": detail name, "op": "is" | "over" | "under" | "given", "v": value}
or {"op": "always"}. Only details marked "Changes the price" (detail["price"]) are used.
"""
import json
import re
from decimal import Decimal, ROUND_HALF_UP

PLAN_KEY = "rfq.price_rules"
MAX_ROWS = 30
NOT_GIVEN = {"", "none", "no", "n/a", "na", "not needed", "nothing", "-", "no logo", "no initials", "not given"}


# ── conditions the business can pick (board 2 "When") ──────────────────────

def _g(x) -> str:
    try:
        return "%g" % float(x)
    except (TypeError, ValueError):
        return ""


def price_details(details: list) -> list:
    """The details marked "Changes the price" that a rule can use."""
    return [d for d in details or [] if d.get("price") and d.get("type") in ("list", "number", "size", "file", "text")]


def cond_choices(details: list) -> list:
    """[{"key", "label", "needs_value", "unit"}] for the "When" menus."""
    out = []
    for d in price_details(details):
        n, k = d["name"], d.get("type")
        if k == "list":
            for o in d.get("options") or []:
                out.append({"key": json.dumps({"d": n, "op": "is", "v": o}), "label": f"{n} is {o}",
                            "needs_value": False, "unit": ""})
        elif k in ("number", "size"):
            u = d.get("unit") or ""
            out.append({"key": json.dumps({"d": n, "op": "over"}), "label": f"{n} over …", "needs_value": True, "unit": u})
            out.append({"key": json.dumps({"d": n, "op": "under"}), "label": f"{n} under …", "needs_value": True, "unit": u})
        else:
            out.append({"key": json.dumps({"d": n, "op": "given"}), "label": f"{n} given", "needs_value": False, "unit": ""})
    return out


def cond_label(c: dict, details: list = None) -> str:
    if not c or c.get("op") == "always":
        return "Every order"
    n, op = c.get("d") or "", c.get("op")
    if op == "is":
        return f"{n} is {c.get('v')}"
    if op in ("over", "under"):
        unit = next((d.get("unit") or "" for d in details or [] if d.get("name") == n), "")
        return f"{n} {op} {_g(c.get('v'))} {unit}".strip()
    return f"{n} given"


def _num(v, lo=0.0, hi=1e9):
    try:
        x = float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return x if lo <= x <= hi else None


def _clean_cond(c, details: list, always_ok: bool):
    if isinstance(c, str):
        try:
            c = json.loads(c)
        except ValueError:
            c = {"op": "always"} if c == "always" else None
    if not isinstance(c, dict):
        return None
    if c.get("op") == "always":
        return {"op": "always"} if always_ok else None
    pd = {d["name"]: d for d in price_details(details)}
    d = pd.get(c.get("d"))
    if not d:
        return None
    op = c.get("op")
    if d["type"] == "list" and op == "is" and c.get("v") in (d.get("options") or []):
        return {"d": d["name"], "op": "is", "v": c["v"]}
    if d["type"] in ("number", "size") and op in ("over", "under"):
        v = _num(c.get("v"), -1e9, 1e9)
        return {"d": d["name"], "op": op, "v": v} if v is not None else None
    if d["type"] in ("file", "text") and op == "given":
        return {"d": d["name"], "op": "given"}
    return None


def clean_rules(raw, details: list) -> dict:
    """The rules as the Price rules page sends them → the stored form."""
    raw = raw if isinstance(raw, dict) else {}
    out = {"bands": [], "extras": [], "oneoffs": [], "zones": []}
    seen = set()
    for b in (raw.get("bands") or [])[:MAX_ROWS]:
        mn, pr = _num((b or {}).get("min"), 0, 1e9), _num((b or {}).get("price"), 0, 1e9)
        if mn is not None and pr is not None and mn not in seen:
            mx = _num(b.get("max"), mn, 1e9)              # only the largest order size can end
            seen.add(mn); out["bands"].append({"min": mn, "price": pr, **({"max": mx} if mx is not None else {})})
    out["bands"].sort(key=lambda b: b["min"])
    for x in (raw.get("extras") or [])[:MAX_ROWS]:
        c, pr = _clean_cond((x or {}).get("cond"), details, True), _num((x or {}).get("price"), -1e9, 1e9)
        label = re.sub(r"\s+", " ", str((x or {}).get("label") or "")).strip()[:80]
        if c and pr is not None:
            out["extras"].append({"cond": c, "price": pr, **({"label": label} if label else {})})
    for o in (raw.get("oneoffs") or [])[:MAX_ROWS]:
        label = re.sub(r"\s+", " ", str((o or {}).get("label") or "")).strip()[:80]
        c, pr = _clean_cond((o or {}).get("cond"), details, True), _num((o or {}).get("price"), -1e9, 1e9)
        if label and c and pr is not None:
            out["oneoffs"].append({"label": label, "cond": c, "price": pr})
    for z in (raw.get("zones") or [])[:MAX_ROWS]:
        label = re.sub(r"\s+", " ", str((z or {}).get("label") or "")).strip()[:60]
        covers = re.sub(r"\s+", " ", str((z or {}).get("covers") or "")).strip()[:400]
        pr = (z or {}).get("price")
        pr = None if pr in (None, "") else _num(pr, 0, 1e9)
        if label:
            out["zones"].append({"label": label, "covers": covers, "price": pr})
    return out


def count(rules: dict) -> int:
    r = rules or {}
    return sum(len(r.get(k) or []) for k in ("bands", "extras", "oneoffs")) + \
        sum(1 for z in r.get("zones") or [] if z.get("price") is not None)


# ── reading the customer's answers ──────────────────────────────────────────

def _given(v) -> bool:
    return str(v or "").strip().lower().strip(".") not in NOT_GIVEN


def _measure(v):
    """The figure in an answer such as "14 inch (ThinkPad T14)" or "40 x 30 cm":
    the words in brackets are left out; with several figures, the largest."""
    t = re.sub(r"\([^)]*\)", " ", str(v or ""))
    nums = [float(x.replace(",", "")) for x in re.findall(r"(?<![A-Za-z])\d[\d,]*(?:\.\d+)?", t)]
    return max(nums) if nums else None


def hit(c: dict, answers: dict) -> bool:
    if not c or c.get("op") == "always":
        return True
    a = {str(k).lower(): v for k, v in (answers or {}).items()}
    v = a.get(str(c.get("d") or "").lower())
    if v is None or not _given(v):
        return False
    op = c.get("op")
    if op == "is":
        return re.search(r"(?<![\w-])" + re.escape(str(c.get("v")).lower()) + r"(?![\w-])", str(v).lower()) is not None
    if op in ("over", "under"):
        m = _measure(v)
        return m is not None and (m > float(c["v"]) if op == "over" else m < float(c["v"]))
    return op == "given"


def zone_for(rules: dict, address: str):
    """The delivery zone for an address: the first zone whose "covers" names a
    town or the start of a postcode in it; else the zone with nothing written
    in "covers" (everywhere else); else None."""
    addr = " " + re.sub(r"[^\w]+", " ", str(address or "").lower()) + " "
    rest = None
    for z in (rules or {}).get("zones") or []:
        toks = [t.strip().lower() for t in re.split(r"[,;\n]", z.get("covers") or "") if t.strip()]
        if not toks:
            rest = rest or z
            continue
        for t in toks:
            t2 = " " + re.sub(r"[^\w]+", " ", t).strip() + " "
            if t2 in addr:
                return z
            if re.fullmatch(r"[a-z]{1,3}", t.strip()) and re.search(r"(?<![\w])" + re.escape(t.strip()) + r"\d", addr):
                return z      # postcode start: "M" covers "M1 1AA", not "ME1"
    return rest if str(address or "").strip() else None


# ── working out the price ───────────────────────────────────────────────────

def _r2(x) -> float:
    return float(Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def money(amount, currency: str) -> str:
    try:
        from selling_currency import format_money
        a = Decimal(str(amount)).quantize(Decimal("0.01"))
        return format_money(a, currency)
    except Exception:
        return f"{currency} {amount:,.2f}"


def work_out(name: str, details: list, rules: dict, qty, answers: dict, address: str = None,
             unit: str = "", next_band: bool = True) -> dict:
    """→ {"ok", "why", "each", "goods", "charges": [{name, price, rules}], "delivery": zone|None,
         "delivery_team": bool, "total", "lines": [{label, calc, amount}], "next": {...}|None}.
    ok False (no price) when there is no quantity or it is below the smallest band."""
    rules = rules or {}
    bands = sorted(rules.get("bands") or [], key=lambda b: b["min"])
    q = _num(qty, 0, 1e9) or 0
    out = {"ok": False, "why": "", "each": None, "goods": None, "charges": [], "delivery": None,
           "delivery_team": False, "total": None, "lines": [], "next": None, "qty": q}
    if not bands:
        out["why"] = "no quantity band yet"
        return out
    if q <= 0:
        out["why"] = "no quantity yet"
        return out
    band = [b for b in bands if b["min"] <= q]
    if not band:
        out["why"] = f"below the smallest quantity band ({_g(bands[0]['min'])})"
        return out
    band = band[-1]
    if band.get("max") and q > band["max"]:
        out["why"] = f"above the largest order size with a price ({_g(band['max'])})"
        return out
    each = band["price"]
    out["lines"].append({"label": f"{name}, from {_g(band['min'])}", "calc": f"{_g(q)} × {_g(band['price'])}",
                         "amount": _r2(q * band["price"]), "kind": "band"})
    for x in rules.get("extras") or []:
        if hit(x["cond"], answers):
            each += x["price"]
            out["lines"].append({"label": cond_label(x["cond"], details), "calc": f"{_g(q)} × {_g(x['price'])}",
                                 "amount": _r2(q * x["price"]), "kind": "extra"})
    each = round(each, 8)                 # every decimal the business set (26 Dec 2026)
    goods = _r2(q * each)
    total = goods
    for o in rules.get("oneoffs") or []:
        if hit(o["cond"], answers):
            out["charges"].append({"name": o["label"], "price": _r2(o["price"]), "kind": "oneoff"})
            out["lines"].append({"label": o["label"], "calc": "one-off", "amount": _r2(o["price"]), "kind": "oneoff"})
            total += o["price"]
    if rules.get("zones"):
        z = zone_for(rules, address)
        out["delivery"] = z
        if z and z.get("price") is not None:
            out["charges"].append({"name": "Delivery, " + z["label"], "price": _r2(z["price"]), "kind": "delivery"})
            out["lines"].append({"label": "Delivery, " + z["label"], "calc": "", "amount": _r2(z["price"]), "kind": "delivery"})
            total += z["price"]
        else:
            out["delivery_team"] = True
            out["lines"].append({"label": "Delivery" + (", " + z["label"] if z else ""), "calc": "",
                                 "amount": None, "kind": "delivery"})
    out.update({"ok": True, "each": each, "goods": goods, "total": _r2(total)})
    if next_band:
        up = [b for b in bands if b["min"] > q]
        if up:
            n = work_out(name, details, rules, up[0]["min"], answers, address, unit, next_band=False)
            if n["ok"]:
                out["next"] = {"qty": up[0]["min"], "each": n["each"], "total": n["total"]}
    return out


def unit_money(amount, currency: str) -> str:
    """A price for one, with every decimal the business set: £3.20 · £0.0375."""
    try:
        from selling_currency import currency_label, unit_digits
        return currency_label(currency)["prefix"] + unit_digits(round(float(amount), 8))
    except Exception:
        return money(amount, currency)


def chat_text(name: str, res: dict, currency: str, unit: str = "") -> str:
    """For the AI Agent: the price as a short list, the figures exactly as PhiXtra worked them out."""
    if not res.get("ok"):
        return ""
    each_word = f"a {unit}" if unit else "each"
    rows = [f"- {_g(res['qty'])} × {name} at {unit_money(res['each'], currency)} {each_word}: {money(res['goods'], currency)}"]
    for c in res["charges"]:
        rows.append(f"- {c['name']}{' (one-off)' if c['kind'] == 'oneoff' else ''}: {money(c['price'], currency)}")
    if res.get("delivery_team"):
        rows.append("- Delivery: added by the team on the quotation")
    rows.append(f"- Total: {money(res['total'], currency)} excluding VAT" + (", plus delivery" if res.get("delivery_team") else ""))
    if res.get("next"):
        n = res["next"]
        rows.append(f"At {_g(n['qty'])}: {unit_money(n['each'], currency)} {each_word}, {money(n['total'], currency)} in total"
                    + (" plus delivery" if res.get("delivery_team") else "") + ".")
    return "\n".join(rows)


def biz_name(tenant_id) -> str:
    """The business name as on its quotations (quote_design.profile order)."""
    conn, cur = _db()
    try:
        cur.execute("""SELECT COALESCE(NULLIF(c.company_name,''), NULLIF(cp.registered_name,''),
                                       NULLIF(cp.trading_name,''), t.name) AS n
                         FROM tenants t LEFT JOIN company_profiles cp ON cp.tenant_id = t.id
                         LEFT JOIN LATERAL (SELECT * FROM customers WHERE tenant_id = t.id ORDER BY id LIMIT 1) c ON TRUE
                        WHERE t.id=%s""", (int(tenant_id),))
        r = cur.fetchone() or {}
        return r.get("n") or ""
    except Exception:
        conn.rollback()
        return ""
    finally:
        cur.close(); conn.close()


def chat_message(biz: str, name: str, res: dict, currency: str, details: dict, unit: str = "", made: bool = True) -> str:
    """The price in the chat laid out like a quotation (user 18 Dec 2026, mock-up Da1HUGLWYa6WoKaadh9nP4):
    only bold, '- ' lists, line breaks; WhatsApp turns them into its own (whatsapp-gateway/wa_format.py)."""
    if not res.get("ok"):
        return ""
    each_word = f"a {unit}" if unit else "each"
    plus = ", plus delivery" if res.get("delivery_team") else ""
    rows = [f"**Price for your order: {biz}**" if biz else "**Price for your order**", "",
            f"**{name}{' (made to order)' if made else ''}**"]
    based = "; ".join(f"{k}: {v}" for k, v in (details or {}).items() if str(v or "").strip())
    if based:
        rows.append(f"Based on: {based}")
    rows += ["", f"- {_g(res['qty'])} × {unit_money(res['each'], currency)} {each_word}: **{money(res['goods'], currency)}**"]
    for c in res["charges"]:
        rows.append(f"- {c['name']}{' (one-off)' if c['kind'] == 'oneoff' else ''}: **{money(c['price'], currency)}**")
    if res.get("delivery_team"):
        rows.append("- Delivery: added by the team on the quotation")
    rows += ["", f"**Total: {money(res['total'], currency)} excluding VAT{plus}**"]
    if res.get("next"):
        n = res["next"]
        rows.append(f"At {_g(n['qty'])}: {unit_money(n['each'], currency)} {each_word}, {money(n['total'], currency)} in total"
                    + (" plus delivery" if res.get("delivery_team") else "") + ".")
    return "\n".join(rows)


# ── the business's rules (both services read the same tables) ───────────────

def _db():
    import psycopg2.extras
    from db import get_db_connection
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def instant_allowed(tenant_id) -> bool:
    """The price in the chat straight away: Growth and Scale (plan tick rfq.price_rules); PhiXtra always.
    Order-size prices and extras on quotations are on every plan (26 Dec 2026)."""
    import os
    pid = (os.environ.get("PLATFORM_TENANT_ID") or "").strip()
    try:
        if pid.isdigit() and int(pid) == int(tenant_id):
            return True
    except (TypeError, ValueError):
        return False
    conn, cur = _db()
    try:
        cur.execute("""SELECT 1 FROM tenants t JOIN plan_feature_grants g ON g.plan_id = t.plan_id
                        WHERE t.id = %s AND g.feature_key = %s LIMIT 1""", (int(tenant_id), PLAN_KEY))
        return cur.fetchone() is not None
    except Exception:
        conn.rollback()
        return False
    finally:
        cur.close(); conn.close()


def uses_rules(m: dict) -> bool:
    return bool(m) and m.get("price_method") == "rules" and bool((m.get("rules") or {}).get("bands"))


def currency_for(tenant_id) -> str:
    try:
        from selling_currency import tenant_currency
        return tenant_currency(tenant_id)
    except Exception:
        return "GBP"


def place_answer(details: list, answers: dict):
    """The customer's answer to the product's delivery-place detail."""
    a = {str(k).lower(): v for k, v in (answers or {}).items()}
    for d in details or []:
        if d.get("type") == "place" and a.get(d["name"].lower()):
            return a[d["name"].lower()]
    return None
