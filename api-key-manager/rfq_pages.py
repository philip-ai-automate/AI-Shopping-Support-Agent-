"""RFQ Agent pages for one request and its quotation (26 Dec 2026, mock-up VZKJdNtoNSPKM3gGzSdVKB):
what the buyer wrote, the lines, the versions and what happens next, ready for the templates."""
import quote_requests as qr


def _db():
    from db import get_db_connection
    import psycopg2.extras
    c = get_db_connection()
    return c, c.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


CHANNEL = {"website": "Website", "manual": "By hand", "phone": "Phone"}


def channel(r: dict) -> str:
    return CHANNEL.get(r.get("channel")) or qr.CHANNEL_WORDS.get(r.get("channel"), r.get("channel") or "")


def buyer(r: dict) -> str:
    return r.get("buyer_company") or r.get("buyer_name") or "the buyer"


def first(r: dict) -> str:
    import quote_questions as QN
    return QN._first(r) or "The buyer"


def short(d, now) -> str:
    """"Today, 9:15am", "Mon, 2:20pm", "Mon 28 Dec, 9:30am"."""
    if not d:
        return ""
    import quote_time as QT
    d = d.astimezone(now.tzinfo)
    n = (now.date() - d.date()).days
    return ("Today" if n == 0 else "Yesterday" if n == 1 else d.strftime("%a") if 1 < n < 7 else d.strftime("%a %-d %b")) + ", " + QT.clock(d)


def long_day(d, now) -> str:
    if not d:
        return ""
    d = d.astimezone(now.tzinfo) if hasattr(d, "astimezone") else d
    return d.strftime("%A %-d %B")


def talk(tenant_id: int, req: dict, limit: int = 8, until=None) -> dict:
    """{"rows": [{"in", "text"}], "inbox": link or ""}: the end of the conversation with this buyer."""
    import quote_unavailable as UN
    from urllib.parse import quote
    out = {"rows": [], "inbox": ""}
    conn, cur = _db()
    try:
        lead, sit, sessions = UN._customer(cur, tenant_id, req)
        if lead:
            rows = [m for m in sit["convo"] if m.get("text") and m["by"] != "team_note" and (until is None or m["at"] <= until)]
            out["rows"] = [{"in": m["by"] == "customer", "text": " ".join(m["text"].split())[:500]} for m in rows[-limit:]]
            cur.execute("SELECT id FROM email_threads WHERE tenant_id=%s AND lead_id=%s ORDER BY id DESC LIMIT 1", (tenant_id, lead["id"]))
            em = cur.fetchone()
            web = next((s for s in reversed(sessions) if not s.startswith(("wa-", "em-"))), None)
            key = (sit["phone"] if req.get("channel") == "whatsapp" else f"em:{em['id']}" if req.get("channel") == "email" and em
                   else (web if web.startswith("fb-") else "web:" + web) if web else "")
            if key and (out["rows"] or req.get("channel") == "email"):
                out["inbox"] = "/inbox?phone=" + quote(key, safe=":")
        conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"⚠️ rfq_pages talk {req.get('id')}:", e)
    finally:
        cur.close(); conn.close()
    if not out["rows"] and (req.get("buyer_words") or "").strip():
        out["rows"] = [{"in": True, "text": req["buyer_words"].strip()[:1200]}]
    return out


def images(tenant_id: int, lines: list) -> dict:
    """{product_id: picture}."""
    import re
    ids = list({str(x.get("product_id")) for x in lines or [] if re.fullmatch(r"[0-9a-fA-F-]{36}", str(x.get("product_id") or ""))})
    if not ids:
        return {}
    conn, cur = _db()
    try:
        cur.execute("SELECT id, image_url FROM products WHERE tenant_id=%s AND id = ANY(%s) AND COALESCE(image_url,'') <> ''", (tenant_id, ids))
        return {x["id"]: x["image_url"] for x in cur.fetchall()}
    except Exception as e:
        conn.rollback()
        print("⚠️ rfq_pages images:", e)
        return {}
    finally:
        cur.close(); conn.close()


def table(tenant_id: int, doc: dict, data: dict, costs: dict = None) -> dict:
    """The lines and totals of a quotation, as the pages show them. costs: {product id: cost}, only on a page for staff."""
    pics, cur, src = images(tenant_id, data.get("lines")), doc["currency"], data.get("lines") or []
    rows = []
    for i, ln in enumerate(doc["lines"]):
        s = src[i] if i < len(src) else {}
        under = ". ".join(x for x in [ln.get("code") or "", (s.get("note") or "").strip().rstrip("."), "Made to order" if s.get("mto") else ""] if x)
        no = s.get("price") in (None, "")
        rows.append({"name": ln["name"], "under": under, "img": pics.get(str(s.get("product_id") or "")),
                     "qty": (f"{float(ln['qty']):,.10g}" if ln.get("qty") not in (None, "") else "–") + (f" {ln['unit']}" if ln.get("unit") else ""),
                     "price": "No price" if no else qr.unit_money(ln["price"], cur) + (f"<br><span class=\"x-sub\">{float(ln['disc']):g}% off</span>" if ln.get("disc") else ""),
                     "total": "" if no else qr.money(ln["amount"], cur)})
    for c in doc["charges"]:
        q = float(c.get("qty") or 1)
        rows.append({"name": c.get("name") or "Charge", "under": "", "img": None, "qty": f"{q:g}",
                     "price": qr.unit_money(c.get("price") or 0, cur), "total": qr.money(c.get("amount", (c.get("price") or 0) * q), cur)})
    net = doc["total"] - (doc.get("tax_amount") or 0)
    tot = ([("Products and charges" if doc["charges"] else "Products", qr.money(net, cur), "")] if doc.get("tax_amount") else [])
    if doc.get("tax_amount"):
        tot += [(t["label"], qr.money(t["amount"], cur), "") for t in doc["taxes"]]
    tot.append(("Total", qr.money(doc["total"], cur), "x-b"))
    if costs:
        cost = [costs.get(str(ln.get("product_id") or "")) for ln in src]
        for row, c in zip(rows, cost):
            row["cost"] = "–" if c is None else qr.unit_money(c, cur)
        if doc["lines"] and None not in cost and len(cost) == len(doc["lines"]):       # never a margin with a cost missing
            sold = sum(float(ln["amount"] or 0) for ln in doc["lines"])
            m = sold - sum(c * float(ln.get("qty") or 0) for c, ln in zip(cost, src))
            tot.append(("Your margin (staff only)", qr.money(m, cur) + (f", {m / sold * 100:.1f}%" if sold else ""), ""))
    return {"rows": rows, "tot": tot, "costs": bool(costs)}


def checked(tenant_id: int, q: dict, chk: list, source: dict) -> str:
    """What your AI Agent checked, or '' while something needs a look."""
    if any(lv != "ok" for lv, _ in chk):
        return ""
    src = "your products" if source["hand"] else source["name"]
    ls = q["data"].get("lines") or []
    same = all(ln.get("list_price") is not None and ln.get("price") is not None
               and round(float(ln["price"]), 4) == round(float(ln["list_price"]), 4) for ln in ls)
    return (f"All prices match {src}. " if same and ls else "Every line has a price. ") + "Everything the buyer asked for is on it."


def needs(r: dict) -> list:
    """Collecting: [(detail, answer or None)] of what must be known before a quotation."""
    miss, out = r.get("rfq_missing") or [], []
    many = len(r.get("lines") or []) > 1
    for ln in r.get("lines") or []:
        out.append(("Product", ln.get("name") or ""))
        for k, v in (ln.get("details") or {}).items():
            out.append((k, v))
        for m in miss:
            if m.get("product") == ln.get("name") and m["name"].lower() not in ("quantity",) and m["name"] not in (ln.get("details") or {}):
                out.append((m["name"], None))
        if ln.get("option_needed"):
            out.append(("Option", None))
        out.append(("Quantity", f"{ln['qty']:,.10g}" + (f" {ln['unit']}" if ln.get("unit") else "") if ln.get("qty") is not None else None))
    if r.get("deliver_to"):
        out.append(("Delivery address", r["deliver_to"]))
    return out if out or many else []


def next_follow_up(tenant_id: int, lead_id) -> dict:
    """The follow-up waiting for this customer, if there is one."""
    if not lead_id:
        return {}
    conn, cur = _db()
    try:
        cur.execute("""SELECT status, kind FROM sfu_items WHERE tenant_id=%s AND lead_id=%s AND status IN ('waiting','approved','todo')
                        ORDER BY id DESC LIMIT 1""", (tenant_id, lead_id))
        return dict(cur.fetchone() or {})
    except Exception:
        conn.rollback()
        return {}
    finally:
        cur.close(); conn.close()


def sent_words(q: dict) -> str:
    """The message that went with the quotation (kept from 26 Dec 2026)."""
    import data_crypto
    t = (q.get("data") or {}).get("sent_text_enc")
    try:
        return data_crypto.dec(t) or "" if t else ""
    except Exception:
        return ""


def changed_lines(old: dict, new: dict, cur) -> list:
    """What changed from the version the buyer has: [{name, before, now}]."""
    def key(ln):
        return (str(ln.get("product_id") or ""), str(ln.get("variant_id") or ""), "" if ln.get("product_id") else (ln.get("name") or "").lower())

    def words(ln):
        if not ln:
            return "Not on it"
        p, n = ln.get("price"), ln.get("qty") or 0
        tot = f" for {qr.money(float(p) * float(n) * (1 - float(ln.get('disc') or 0) / 100), cur)}" if p not in (None, "") else ", no price yet"
        return f"{float(n):,.10g}{tot}"
    a, b = {key(x): x for x in old.get("lines") or []}, {key(x): x for x in new.get("lines") or []}
    out = [{"name": (b.get(k) or a.get(k))["name"], "before": words(a.get(k)), "now": words(b.get(k)) if k in b else "Taken off", "pid": k[0]}
           for k in list(b) + [k for k in a if k not in b] if words(a.get(k)) != words(b.get(k))]
    ca = {c.get("name"): c.get("price") for c in old.get("charges") or []}
    cb = {c.get("name"): c.get("price") for c in new.get("charges") or []}
    for n in list(cb) + [n for n in ca if n not in cb]:
        if ca.get(n) != cb.get(n):
            out.append({"name": n or "Charge", "before": qr.money(ca[n], cur) if ca.get(n) is not None else "Not on it",
                        "now": qr.money(cb[n], cur) if cb.get(n) is not None else "Taken off", "pid": ""})
    if (old.get("valid_until") or "") != (new.get("valid_until") or ""):
        from datetime import datetime
        f = lambda s: datetime.strptime(s, "%Y-%m-%d").strftime("%-d %B") if s else "–"      # noqa: E731
        out.append({"name": "Valid until", "before": f(old.get("valid_until")), "now": f(new.get("valid_until")), "pid": ""})
    return out
