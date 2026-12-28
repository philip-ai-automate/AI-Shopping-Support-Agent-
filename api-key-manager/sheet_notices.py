"""
sheet_notices.py: a connected Excel sheet or Google Sheet needs the business (27 Dec 2026, mock-up 6Cv8UCiw46CUCxm8w3g82C).

Owner: when Microsoft or Google ends the sign-in, your AI Agent keeps the last known prices, and the business is told
why: Notifications on the Dashboard, a bar on the other pages, one email. A sheet that can't be read any more
(a column taken out, the file deleted) shows on the Dashboard too. Each one goes away by itself once it is fixed.
"""
import html
import os
from datetime import datetime, timedelta, timezone

import psycopg2.extras

from db import get_db_connection

APPS = {"xl:": {"mod": "excel_link", "table": "excel_links", "key": "excel", "app": "Excel", "sheet": "Excel sheet", "page": "excel.page",
                "path": "/integrations/excel", "connect": "excel.connect", "settings": "Excel settings"},
        "gs:": {"mod": "gsheets_link", "table": "gsheet_links", "key": "gsheets", "app": "Google Sheets", "sheet": "Google Sheet",
                "page": "gsheets.page", "path": "/integrations/google-sheets", "connect": "gsheets.connect", "settings": "Sheet settings"}}
STILL_BAD = timedelta(hours=1)          # Microsoft or Google not answering is only shown after this long


def _of(name) -> str:
    name = (name or "").strip()
    return "the" if not name or name in ("Owner", "Team member") else name + ("’" if name.endswith("s") else "’s")


def why_microsoft(codes=(), by: str = "") -> str:
    """Microsoft's own code, in plain words (AADSTS codes, Microsoft Entra documentation)."""
    who, codes = _of(by), set(codes or ())
    if codes & {50173, 50132, 50133, 50089}:
        return f"Microsoft ended the sign-in because {who} password was changed or your IT admin reset the sign-in."
    if codes & {50076, 50079, 50074, 50072, 50078}:
        return f"Microsoft wants an extra sign-in check (a code or an approval on the phone) for {who} account."
    if codes & {65001, 90094, 90008}:
        return "Your IT admin needs to approve PhiXtra for your company again."
    if codes & {700082, 700084, 70043, 70008}:
        return "Microsoft’s sign-in reached its time limit, so someone has to sign in again."
    if codes & {50057, 50034, 50053}:
        return f"Microsoft has closed or blocked {who} account. Someone else who can open the file can sign in instead."
    if any(53000 <= c < 53010 for c in codes):
        return "Your company’s Microsoft security rules ended the sign-in."
    return f"Microsoft no longer accepts the sign-in. {who[:1].upper() + who[1:]} password may have been changed, or your IT admin may have ended it."


def why_google(by: str = "") -> str:
    who = _of(by)
    acct = "the Google account" if who == "the" else f"{who} Google account"
    return ("Google no longer accepts the sign-in. PhiXtra’s access may have been removed in " + acct
            + ", or your company’s Google settings ended it.")


def _when(tenant_id: int, iso: str) -> str:
    if not iso:
        return ""
    try:
        import team_performance as TP
        d = datetime.fromisoformat(iso).astimezone(TP.tz_for(tenant_id))
        return f"{d.day} {d:%b, %H:%M}"
    except Exception as e:
        print("⚠️ sheet_notices time:", e)
        return ""


def _one(tenant_id: int, prefix: str, link: dict):
    a, s = APPS[prefix], link.get("settings") or {}
    if link["status"] not in ("active", "reconnect") or s.get("products_from") != a["key"]:
        return None
    at = _when(tenant_id, s.get("read_ok_at"))
    base = {"prefix": prefix, "app": a["app"], "sheet": a["sheet"], "page": a["page"], "path": a["path"], "at": at, "level": "Warning",
            "file": s.get("file_name") or a["sheet"], "count": s.get("items_count") or 0}
    still = f"Your AI Agent is still using the prices from {at}." if at else ""
    if link["status"] == "reconnect":
        why = link.get("last_error") or (why_google(link.get("connected_by")) if prefix == "gs:" else why_microsoft((), link.get("connected_by")))
        return {**base, "kind": "reconnect", "why": why, "still": still, "since": s.get("ended_at") or "",
                "title": f"Your {a['sheet']} needs reconnecting", "button": f"Reconnect {a['app']}",
                "tip": f"Opens your {a['app']} page, where you sign in again.",
                "text": " ".join(x for x in (why, still, "Changes in the sheet won’t arrive until you reconnect.") if x)}
    if s.get("last_problem"):
        try:
            for_long = datetime.now(timezone.utc) - datetime.fromisoformat(s.get("last_problem_at")) > STILL_BAD
        except (TypeError, ValueError):
            for_long = True
        if s.get("last_problem_code") == "temporary" and not for_long:
            return None
        return {**base, "kind": "problem", "why": s["last_problem"], "still": still, "since": s.get("last_problem_at") or "",
                "title": f"PhiXtra can’t read your {a['sheet']}", "button": f"Open {a['settings']}",
                "tip": f"Opens your {a['app']} page.",
                "text": " ".join(x for x in (s["last_problem"], still) if x)}
    return None


def _rows_note(link: dict, prefix: str):
    """Rows of the sheet PhiXtra couldn't use as they are: the same SKU twice, a price that isn't a price."""
    a, s = APPS[prefix], link.get("settings") or {}
    ps, n = s.get("row_problems") or [], s.get("row_problems_n") or 0
    if link["status"] != "active" or s.get("products_from") != a["key"] or not ps:
        return None
    some = " ".join(f"Row {p['row']}, {p['name']}: {p['text']}" for p in ps[:2])
    return {"prefix": "", "app": a["app"], "sheet": a["sheet"], "page": a["page"], "path": a["path"], "at": "", "level": "Warning", "kind": "rows",
            "file": s.get("file_name") or a["sheet"], "count": n, "why": "", "still": "", "since": s.get("read_ok_at") or "",
            "title": f"{n} row{'s' if n != 1 else ''} in your {a['sheet']} need{'s' if n == 1 else ''} a look", "button": "See the row" + ("s" if n != 1 else ""),
            "tip": f"Opens your {a['app']} page with the rows to correct in your sheet.", "text": some + (f" And {n - 2} more." if n > 2 else "")}


def notices(tenant_id: int) -> list:
    out = []
    for prefix, a in APPS.items():
        try:
            link = __import__(a["mod"]).link_for(tenant_id)
            n = _one(int(tenant_id), prefix, link) if link else None
            if n:
                out.append(n)
            rows = _rows_note(link, prefix) if link else None
            if rows:
                out.append(rows)
        except Exception as e:
            print(f"⚠️ sheet_notices {tenant_id} {prefix}:", e)
    return out


def for_quotation(tenant_id: int, data: dict):
    """The notice for a waiting quotation with products of a sheet that needs reconnecting: check the prices."""
    ns = {n["prefix"]: n for n in notices(tenant_id) if n["kind"] == "reconnect"}
    ids = [str(x["product_id"]) for x in (data or {}).get("lines") or [] if x.get("product_id")]
    if not ns or not ids:
        return None
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT DISTINCT left(source_ref, 3) FROM products WHERE tenant_id=%s AND id::text = ANY(%s)", (int(tenant_id), ids))
        return next((ns[r[0]] for r in cur.fetchall() if r[0] in ns), None)
    finally:
        cur.close(); conn.close()


# ── the email, once each time a sign-in ends ────────────────────────────────

def _people(cur, tenant_id: int, s: dict) -> list:
    """[(email, first name)]: the account owner, and the person who connected the sheet."""
    cur.execute("SELECT email, first_name FROM customers WHERE tenant_id=%s AND email IS NOT NULL ORDER BY id LIMIT 1", (tenant_id,))
    out = [(r["email"], r["first_name"]) for r in cur.fetchall()]
    kind, _, num = (s.get("by_key") or "").partition(":")
    if kind == "team" and num.isdigit():
        cur.execute("SELECT email, name FROM team_members WHERE id=%s AND tenant_id=%s AND is_active", (int(num), tenant_id))
        out += [(r["email"], (r["name"] or "").split(" ")[0]) for r in cur.fetchall()]
    seen = set()
    return [(e, n) for e, n in out if e and not (e.lower() in seen or seen.add(e.lower()))]


def email_body(n: dict, first: str) -> tuple:
    e = html.escape
    url = (os.getenv("PORTAL_BASE_URL") or "https://portal.phixtra.com").rstrip("/") + n["path"]
    still = (f"Your AI Agent is still using the prices from <b>{e(n['at'])}</b>. " if n["at"] else "")
    p = '<p style="margin:0 0 14px">'
    body = (f'<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.55;color:#101828;max-width:560px">'
            f"{p}Hi {e(first or 'there')},</p>{p}PhiXtra can’t read <b>{e(n['file'])}</b> any more.</p>{p}<b>Why:</b> {e(n['why'])}</p>"
            f"{p}{still}Changes you make in the sheet won’t arrive until you reconnect.</p>"
            f'<p style="margin:20px 0"><a href="{e(url)}" style="background:#0B1D40;color:#fff;text-decoration:none;font-weight:700;padding:12px 20px;'
            f'border-radius:8px;display:inline-block">{e(n["button"])}</a></p>'
            f'<p style="margin:0;color:#475467;font-size:13px">It takes one sign-in. Your file is remembered.</p></div>')
    text = (f"Hi {first or 'there'},\n\nPhiXtra can't read {n['file']} any more.\n\nWhy: {n['why']}\n\n"
            + (f"Your AI Agent is still using the prices from {n['at']}. " if n["at"] else "")
            + f"Changes you make in the sheet won't arrive until you reconnect.\n\n{n['button']}: {url}\n\nIt takes one sign-in. Your file is remembered.")
    return n["title"], body, text


def email_once(prefix: str):
    """Every sheet whose sign-in has ended and nobody was emailed about yet."""
    a = APPS[prefix]
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        # Marked first: an email that can't be sent is never sent over and over.
        cur.execute(f"""UPDATE {a['table']} SET settings = settings || jsonb_build_object('ended_told', settings->>'ended_at')
                         WHERE status='reconnect' AND settings->>'products_from'=%s AND settings->>'ended_at' IS NOT NULL
                           AND settings->>'ended_told' IS DISTINCT FROM settings->>'ended_at' RETURNING *""", (a["key"],))
        links = cur.fetchall()
        conn.commit()
        for link in links:
            n = _one(link["tenant_id"], prefix, link)
            if not n:
                continue
            from portal_utils import send_email
            for to, first in _people(cur, link["tenant_id"], link.get("settings") or {}):
                subject, body, text = email_body(n, first)
                print(f"   [SHEET] tenant={link['tenant_id']} {prefix} reconnect email sent={send_email(to, subject, body, text)}")
        conn.commit()
    except Exception as e:
        conn.rollback()
        print("⚠️ sheet_notices email:", e)
    finally:
        cur.close(); conn.close()


def register(app, tenant_of):
    """sheet_notes() for the templates: the logged-in business's notices, read once per page."""
    from flask import g

    @app.context_processor
    def _ctx():
        def sheet_notes():
            if not hasattr(g, "_sheet_notes"):
                tid = tenant_of()
                g._sheet_notes = notices(tid) if tid else []
            return g._sheet_notes
        return {"sheet_notes": sheet_notes}
