"""
conn_status.py: one connection status design for every connected thing (28 Dec 2026, mock-up 9wGtUbJNk7XxjiddC47SDW).

The HubSpot sync status design: is it working, when was it last checked, how many, what went wrong, one button.
  · Its own page (the connection's page with ?status=1, so the same permission and plan check): Excel, Google Sheets,
    Business Central, WhatsApp, Email, Messenger, Website chat box, Outlook, Microsoft Bookings, Buffer.
  · On top of the page: WooCommerce Sync, Shopify Store, Sync Website, Payment Gateways, and in the admin portal
    WhatsApp Diagnostics and Backups & Restore.
Every problem shown here is on the Dashboard too (notes()). Paystack is left as it was: not read here.

Reading a status never calls another company. The checks that do run once a day (start()), or when someone presses
Check now: Messenger, Buffer, WooCommerce and the website chat box had none. What they found is in conn_checks.
"""
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import psycopg2.extras
from flask import Blueprint, flash, g, redirect, render_template, request, session, url_for

from db import get_db_connection
from feature_access import team_feature

conn_status_bp = Blueprint("conn_status", __name__)

LOCK_LOOP = 2026122801
LOOP_SECONDS = 600
DAY = 1440

BLUE, AMBER, RED, NAVY = ("#1746C7", "#7CF5B5"), ("#9A4B00", "#FFD479"), ("#A3202B", "#FFB3B3"), ("#0B1D40", "#FF9C82")
LOOK = {"ok": BLUE, "first": BLUE, "late": AMBER, "old": RED, "off": NAVY}

# key: (page, name on the page, mark, colour, tint, ink, status page title)
KINDS = {
    "excel": ("excel.page", "Excel", "XL", "#107C41", "#E3F5EA", "#0B5A2D", "Excel sync status"),
    "gsheets": ("gsheets.page", "Google Sheets", "GS", "#188038", "#E4F5E8", "#0F5A27", "Google Sheets sync status"),
    "bc": ("bc.page", "Business Central", "BC", "#008575", "#DDF5F1", "#05564C", "Business Central sync status"),
    "xero": ("xero.page", "Xero", "x", "#13B5EA", "#E0F5FD", "#075985", "Xero sync status"),
    "woo": ("portal.woo_sync", "WooCommerce", "Wo", "#7F54B3", "#EFE8F8", "#4E2F78", ""),
    "shopify": ("portal.shopify_store", "Shopify", "S", "#5E8E3E", "#EAF4E2", "#3A5E22", ""),
    "website": ("portal.store_info_website_sync", "Your website", "www", "#0E7490", "#DFF3F8", "#0B4A5C", ""),
    "whatsapp": ("portal.whatsapp_connect", "WhatsApp", "WA", "#128C4A", "#E0F6E8", "#0B5A30", "WhatsApp status"),
    "email": ("email_channel.page", "Microsoft 365", "@", "#0F6CBD", "#E1EFFA", "#0A4377", "Email status"),
    "messenger": ("facebook.messenger_connect", "Messenger", "f", "#0866FF", "#E2ECFF", "#0A3C94", "Messenger status"),
    "chatbox": ("portal.settings_chatbox", "Your website", "www", "#0E7490", "#DFF3F8", "#0B4A5C", "Website chat box status"),
    "outlook": ("mailbox.page", "Outlook", "O", "#0F6CBD", "#E1EFFA", "#0A4377", "Outlook mailbox status"),
    "bookings": ("bookings.page", "Bookings", "MB", "#0B7A75", "#DFF4F3", "#07504D", "Microsoft Bookings status"),
    "buffer": ("buffer.connect", "Buffer", "B", "#2C4BFF", "#E5E9FF", "#1B2F9E", "Buffer status"),
    "payments": ("portal.payment_settings", "Flutterwave", "F", "#0A7D4F", "#E0F5EB", "#07512F", ""),
    "meta": ("portal_admin.wa_diagnostics", "Meta", "M", "#0866FF", "#E2ECFF", "#0A3C94", ""),
    "backups": ("portal_admin.backups", "Server", "DB", "#475467", "#EAEDF2", "#344054", ""),
}
BACK = {"excel": "Excel", "gsheets": "Google Sheets", "bc": "Business Central", "xero": "Xero", "whatsapp": "WhatsApp", "email": "Email",
        "messenger": "Messenger", "chatbox": "Website", "outlook": "Microsoft 365 (Outlook)",
        "bookings": "Microsoft Bookings", "buffer": "Buffer"}

# The three parts of the time bar: (first limit, second limit) in minutes, and what each part means.
_MIN = (15, 60, ("Under 15 min", "Works normally"), ("15 to 60 min", "Keeps working and tries again"))
PRICES = _MIN + (("Over 60 min", "Prices may be out of date"),)
MESSAGES = _MIN + (("Over 60 min", "New ones may be late"),)
DAILY = (DAY, 2 * DAY, ("Under 1 day", "Checked on time"), ("1 to 2 days", "Late, and trying again"),
         ("Over 2 days", "Status may be out of date"))
STORE = (DAY, 2 * DAY, ("Under 1 day", "Works normally"), ("1 to 2 days", "Late, and checking again"),
         ("Over 2 days", "Prices may be out of date"))
SEEN = (DAY, 7 * DAY, ("Under 1 day", "Works normally"), ("1 to 7 days", "Few visitors, or switched off"),
        ("Over 7 days", "Probably switched off"))
PAID = (DAY, 2 * DAY, ("Under 1 day", "Works normally"), ("1 to 2 days", "Quiet. Were there any payments?"),
        ("Over 2 days", "Check your gateway’s settings"))
NIGHTLY = (26 * 60, 50 * 60, ("Under 1 day", "On time"), ("1 to 2 days", "A nightly backup was missed"),
           ("Over 2 days", "Newest work isn’t protected"))


# ── small helpers ───────────────────────────────────────────────────────────

def _db():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def _rows(sql, args=()):
    conn, cur = _db()
    try:
        cur.execute(sql, args)
        return cur.fetchall() or []
    finally:
        cur.close(); conn.close()


def _now():
    return datetime.now(timezone.utc)


def _t(v):
    """A time from the database or a saved text, always with its zone."""
    if not v:
        return None
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    return v if v.tzinfo else v.replace(tzinfo=timezone.utc)


def _mins(v):
    v = _t(v)
    return None if v is None else max(0, int((_now() - v).total_seconds() // 60))


def ago(mins) -> str:
    if mins is None:
        return "Not yet"
    if mins < 1:
        return "Just now"
    if mins < 60:
        return f"{mins} minute{'s' if mins != 1 else ''} ago"
    if mins < DAY:
        h, m = divmod(mins, 60)
        return f"{h} hour{'s' if h != 1 else ''}" + (f" {m} minute{'s' if m != 1 else ''}" if m and h < 3 else "") + " ago"
    d = mins // DAY
    return f"{d} day{'s' if d != 1 else ''} ago"


def _zone(tenant_id):
    from zoneinfo import ZoneInfo
    try:
        import staff_activity
        return ZoneInfo(staff_activity.tenant_tz_name(int(tenant_id)))
    except Exception:
        return ZoneInfo("Europe/London")


def when(v, tz) -> str:
    """Today, 11:20 or 27 Dec, 11:20, in the business's own time."""
    v = _t(v)
    if not v:
        return ""
    v = v.astimezone(tz)
    return ("Today" if v.date() == _now().astimezone(tz).date() else f"{v.day} {v:%b}") + f", {v:%H:%M}"


def _plural(n, one, many=None):
    return f"{n:,} {one if n == 1 else (many or one + 's')}"


def _part(mins, scale):
    if mins is None:
        return None, None
    a, b = scale[0], scale[1]
    one, two = 100 / 3.6, 160 / 3.6                       # the parts are 1 : 1.6 : 1 wide
    pin = mins / a * one if mins < a else (one + (mins - a) / (b - a) * two if mins <= b
                                           else one + two + min((mins - b) / (b * 2), 1) * one)
    return (0 if mins < a else 1 if mins <= b else 2), round(min(max(pin, 3), 97), 1)


def btn(label, tip, url="", fields=None, new=False, need=None):
    """A link, or a form when fields is given. need = the permission a team member must have."""
    return {"label": label, "tip": tip, "url": url, "post": fields is not None, "fields": fields or {}, "new": new, "need": need}


def _make(kind, state, label, title, text, button, at, scale, count, count_word, errors=(), tz=None, lab="Last synced",
          right="PhiXtra", table=None, note=None, level=None, extra=()):
    page, name, mark, colour, tint, ink, h1 = KINDS[kind]
    mins = _mins(at)
    part, pin = _part(mins, scale)
    errs = [{"at": when(e[0], tz) or e[0] or "", "text": e[1]} for e in errors if e and e[1]]
    bad = state in ("late", "old", "off")
    return {"kind": kind, "page": page, "name": name, "mark": mark, "tile": colour, "tint": tint, "ink": ink, "h1": h1,
            "back": BACK.get(kind, ""), "state": state, "label": label, "title": title, "text": text, "button": button,
            "colour": LOOK[state][0], "dot": LOOK[state][1], "ago": ago(mins), "part": part, "pin": pin,
            "keys": [{"b": b, "t": t} for b, t in scale[2:]], "count": count, "count_word": count_word, "errors": errs,
            "lab": lab, "right": right, "table": table, "problem": bad,
            "busy": False, "level": level or ("Critical" if state == "off" else "Warning"), "note": note or title, "extra": list(extra)}


def _age_state(mins, scale):
    if mins is None:
        return "first"
    return "ok" if mins < scale[0] else ("late" if mins <= scale[1] else "old")


def _url(endpoint, **kw):
    try:
        return url_for(endpoint, **kw)
    except Exception as e:
        print(f"⚠️ conn_status url {endpoint}:", e)
        return ""


def _read_again(kind, tip, endpoint, label="Sync now"):
    return btn(label, tip, _url(endpoint), {"conn_status": kind})


# ── what the daily checks found ─────────────────────────────────────────────

_ready = False


def ensure_tables():
    global _ready
    if _ready:
        return
    conn, cur = _db()
    try:
        cur.execute("SELECT to_regclass('conn_checks') IS NOT NULL AS ok")
        if not cur.fetchone()["ok"]:
            cur.execute("SET lock_timeout = '3s'")
            cur.execute("""CREATE TABLE IF NOT EXISTS conn_checks (
                               tenant_id  INTEGER NOT NULL,
                               kind       TEXT NOT NULL,
                               ref        TEXT NOT NULL DEFAULT '',
                               ok_at      TIMESTAMPTZ,
                               checked_at TIMESTAMPTZ,
                               error      TEXT,
                               reconnect  BOOLEAN NOT NULL DEFAULT FALSE,
                               errors     JSONB NOT NULL DEFAULT '[]'::jsonb,
                               started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                               PRIMARY KEY (tenant_id, kind, ref))""")
            conn.commit()
        _ready = True
    except Exception as e:
        conn.rollback()
        print("⚠️ conn_status tables:", e)
    finally:
        cur.close(); conn.close()


def save_check(tenant_id, kind, ref="", error=None, reconnect=False):
    """One check done: worked (error None), or what went wrong. The last five problems are kept."""
    ensure_tables()
    conn, cur = _db()
    try:
        if error is None:
            cur.execute("""INSERT INTO conn_checks (tenant_id, kind, ref, ok_at, checked_at) VALUES (%s,%s,%s,NOW(),NOW())
                           ON CONFLICT (tenant_id, kind, ref) DO UPDATE SET ok_at=NOW(), checked_at=NOW(), error=NULL,
                                 reconnect=FALSE, errors='[]'::jsonb""", (int(tenant_id), kind, str(ref)))
        else:
            one = psycopg2.extras.Json([{"at": _now().isoformat(timespec="seconds"), "text": str(error)[:300]}])
            cur.execute("""INSERT INTO conn_checks (tenant_id, kind, ref, checked_at, error, reconnect, errors)
                           VALUES (%s,%s,%s,NOW(),%s,%s,%s)
                           ON CONFLICT (tenant_id, kind, ref) DO UPDATE SET checked_at=NOW(), error=EXCLUDED.error,
                                 reconnect=EXCLUDED.reconnect,
                                 errors=(SELECT COALESCE(jsonb_agg(x.v ORDER BY x.o), '[]'::jsonb) FROM (
                                           SELECT v, o FROM jsonb_array_elements(EXCLUDED.errors || conn_checks.errors)
                                                  WITH ORDINALITY AS t(v, o) ORDER BY o LIMIT 5) x)""",
                        (int(tenant_id), kind, str(ref), str(error)[:300], bool(reconnect), one))
        conn.commit()
    finally:
        cur.close(); conn.close()


def _checks(tenant_id, kind) -> dict:
    ensure_tables()
    return {r["ref"]: r for r in _rows("SELECT * FROM conn_checks WHERE tenant_id=%s AND kind=%s", (int(tenant_id), kind))}


def _check_errors(row):
    return [(e.get("at"), e.get("text")) for e in (row or {}).get("errors") or []]


# ── products and prices ─────────────────────────────────────────────────────

def _busy(v, sync):
    """Being read this minute: the button waits."""
    v["busy"] = (sync or {}).get("stage") in ("starting", "reading", "saving", "learning")
    return v


def _sheet(tenant_id, kind):
    import sheet_notices as SN
    prefix, mod, start, readnow = {"excel": ("xl:", "excel_link", "excel.connect", "excel.read_now"),
                                   "gsheets": ("gs:", "gsheets_link", "gsheets.connect", "gsheets.read_now")}[kind]
    a = SN.APPS[prefix]
    link = __import__(mod).link_for(tenant_id)
    s = (link or {}).get("settings") or {}
    if not hasattr(__import__(mod), "used_link"):          # the first Google Sheets version keeps its times under another name
        s = dict(s, read_ok_at=None if s.get("last_problem") else s.get("items_synced_at"))
    if not link or link["status"] not in ("active", "reconnect") or s.get("products_from") != a["key"] or not s.get("setup_done"):
        return None
    tz, name, n = _zone(tenant_id), KINDS[kind][1], int(s.get("items_count") or 0)
    at, maker = s.get("read_ok_at"), "Microsoft" if kind == "excel" else "Google"
    word = f"Product{'s' if n != 1 else ''} from {name}"
    keep = f"Your AI Agent still uses the {_plural(n, 'product')} and prices from {when(at, tz)}." if at else ""
    note = SN._one(int(tenant_id), prefix, link)
    if link["status"] == "reconnect":
        why = (note or {}).get("why") or link.get("last_error") or f"{maker} no longer accepts the sign-in."
        return _make(kind, "off", "Not connected", f"Reconnect {name} to carry on",
                     f"{maker} no longer accepts the sign-in. {keep} Changes in the sheet won’t arrive until you reconnect.".replace("  ", " "),
                     btn("Reconnect", f"Sign in to {maker} again", _url(start)), at, PRICES, n, word,
                     [(s.get("ended_at") or link.get("updated_at"), why)], tz)
    sync = btn("Sync now", "PhiXtra reads your sheet by itself. Press this to read it now.", _url(readnow), {"conn_status": kind})
    if note:                                               # can't be read: a column taken out, the file deleted ...
        return _make(kind, "old", "Not up to date", f"PhiXtra can’t read your {a['sheet']}", keep or note["text"],
                     btn(f"Open {a['settings']}", f"Opens your {name} page", _url(a["page"])), at, PRICES, n, word,
                     [(note.get("since"), note["why"])], tz)
    mins = _mins(at)
    state = _age_state(mins, PRICES)
    errs = [(s.get("last_problem_at"), s["last_problem"])] if s.get("last_problem") else []
    if state == "first":
        return _make(kind, "first", "Reading", "PhiXtra is reading your products",
                     "This is the first time, so it can take a few minutes. You can leave this page.", None, at, PRICES, n, word, errs, tz)
    if state == "ok":
        return _make(kind, "ok", "Up to date", "Your products are up to date",
                     f"PhiXtra reads every change you make in {s.get('file_name') or 'your sheet'} by itself.", sync, at, PRICES, n, word, errs, tz)
    return _late(kind, state, name, sync, at, n, word, errs, tz)


def stock_notice(tenant_id, data):
    """Quotation page (31 Dec 2026): products whose stock comes from an app that hasn't been read for a while →
    the sentence for the team, or "". Only products with a stock count there; the quotation itself is not stopped."""
    ids = [str(x["product_id"]) for x in (data or {}).get("lines") or [] if x.get("product_id") and not x.get("mto")]
    if not ids:
        return ""
    apps = set()
    for r in _rows("SELECT source_ref, stock_quantity, is_service, attributes FROM products WHERE tenant_id=%s AND id::text = ANY(%s)",
                   (int(tenant_id), ids)):
        ref, attrs = r["source_ref"] or "", r["attributes"] or ""
        if r["is_service"]:
            continue
        if ref.startswith(("xl:", "gs:")) and r["stock_quantity"] != 999:      # 999 = the sheet has no stock count
            apps.add("excel" if ref.startswith("xl:") else "gsheets")
        elif ref.startswith("bc:") and '"bc_counted": true' in attrs:
            apps.add("bc")
        elif ref.startswith("xero:") and '"tracked": true' in attrs:
            apps.add("xero")
    if any(re.match(r"^product-", i) for i in ids):
        apps.add("woo")
    for kind in ("excel", "gsheets", "bc", "xero", "woo"):
        if kind not in apps:
            continue
        v = _sheet(tenant_id, kind) if kind in ("excel", "gsheets") else {"bc": _bc, "xero": _xero, "woo": _woo}[kind](tenant_id)
        if v and v["state"] in ("old", "off"):
            name = {"excel": "Your Excel sheet", "gsheets": "Your Google Sheet", "woo": "Your WooCommerce store"}.get(kind, v["name"])
            if v["ago"] == "Not yet":
                return f"{name} hasn’t been read yet, so the stock may have changed."
            return f"{name} was last read {v['ago'].lower()}, so the stock may have changed."
    return ""


def _late(kind, state, name, button, at, n, word, errs, tz):
    if state == "late":
        return _make(kind, "late", "Delayed", f"{name} is taking longer than usual",
                     "PhiXtra keeps working and is trying again. You don’t need to do anything.", button, at, PRICES, n, word, errs, tz)
    return _make(kind, "old", "Not up to date", "PhiXtra couldn’t check your prices for over an hour",
                 f"PhiXtra is trying again by itself. Until {name} answers, check the prices on a quotation before you approve it.",
                 button, at, PRICES, n, word, errs, tz, note=f"PhiXtra couldn’t check your {name} prices for over an hour")


def _bc(tenant_id):
    import bc_link as B
    link = B.link_for(tenant_id)
    s = (link or {}).get("settings") or {}
    if not link or link["status"] not in ("active", "reconnect") or s.get("products_from") != "bc":
        return None
    tz, n, at = _zone(tenant_id), int(s.get("items_count") or 0), s.get("items_synced_at")
    word = f"Item{'s' if n != 1 else ''} from Business Central"
    if link["status"] == "reconnect":
        return _make("bc", "off", "Not connected", "Reconnect Business Central to carry on",
                     "PhiXtra no longer has access to your Business Central. Sign in to Microsoft again.",
                     btn("Reconnect", "Sign in to Microsoft again", _url("bc.connect")), at, PRICES, n, word,
                     [(link.get("updated_at"), link.get("last_error") or "Microsoft no longer accepts the sign-in.")], tz)
    errs = [(e.get("at"), e.get("text")) for e in reversed(s.get("read_errors") or [])
            if not at or (_t(e.get("at")) or _now()) > _t(at)]            # solved by a later read: gone
    button = _read_again("bc", "PhiXtra follows Business Central by itself. Press this to check everything now.", "bc.read_now")
    state = _age_state(_mins(at), PRICES)
    if state == "first" and errs:
        return _make("bc", "late", "Not finished", "The first read of your products didn’t finish",
                     "PhiXtra keeps trying by itself. You can also press Sync now.", button, at, PRICES, n, word, errs, tz,
                     note="The first read of your Business Central products didn’t finish")
    if state == "first":
        return _make("bc", "first", "Reading", "PhiXtra is reading your products",
                     "This is the first time, so it can take a few minutes. You can leave this page.", None, at, PRICES, n, word, errs, tz)
    if state == "ok":
        return _make("bc", "ok", "Up to date", "Your products are up to date",
                     "PhiXtra follows every change you make in Business Central by itself.", button, at, PRICES, n, word, errs, tz)
    return _late("bc", state, "Business Central", button, at, n, word, errs, tz)


def _xero(tenant_id):
    import xero_link as X
    link = X.link_for(tenant_id)
    s = (link or {}).get("settings") or {}
    if not link or link["status"] not in ("active", "reconnect") or (link["status"] == "active" and s.get("products_from") != "xero"):
        return None
    tz, n, at = _zone(tenant_id), int(s.get("items_count") or 0), s.get("items_synced_at")
    word = f"Item{'s' if n != 1 else ''} from Xero"
    if link["status"] == "reconnect":
        since = link.get("updated_at")
        return _make("xero", "off", "Not connected", "Reconnect Xero to carry on",
                     f"PhiXtra no longer has access to your Xero since {when(since, tz).replace('Today', 'today')}. New prices and items don’t come in until you sign in again.",
                     btn("Reconnect", "Sign in to Xero again", _url("xero.connect")), at, PRICES, n, word,
                     [(since, "Xero ended PhiXtra’s access. Sign in to Xero again.")], tz, note="Xero is not connected")
    errs = [(e.get("at"), e.get("text")) for e in reversed(s.get("read_errors") or [])]      # a read that works clears them
    button = _read_again("xero", "PhiXtra follows Xero by itself. Press this to check everything now.", "xero.read_now")
    state = _age_state(_mins(at), PRICES)
    if state == "first":
        return _make("xero", "late" if errs else "first", "Not finished" if errs else "Reading",
                     "The first read of your items didn’t finish" if errs else "PhiXtra is reading your items",
                     "PhiXtra keeps trying by itself. You can also press Sync now." if errs else
                     "This is the first time, so it can take a few minutes. You can leave this page.",
                     button if errs else None, at, PRICES, n, word, errs, tz)
    if state == "ok":
        return _make("xero", "ok", "Up to date", "Your products are up to date",
                     "PhiXtra follows every change you make in Xero by itself.", button, at, PRICES, n, word, errs, tz)
    return _late("xero", state, "Xero", button, at, n, word, errs, tz)


def _woo(tenant_id):
    import woo_orders as WO
    shop = WO.shop_for(tenant_id)
    if not shop:
        return None
    tz, c = _zone(tenant_id), _checks(tenant_id, "woo").get("")
    n = _rows("""SELECT count(*) AS n FROM documents WHERE tenant_id=%s AND type='product' AND id NOT LIKE 'xls-%%'
                    AND id NOT LIKE 'site-%%' AND id NOT LIKE 'man-%%'""", (int(tenant_id),))[0]["n"]
    at = max([x for x in (_t(shop.get("last_seen")), _t((c or {}).get("ok_at"))) if x], default=None)
    mins = _mins(at)
    word, errs = f"Product{'s' if n != 1 else ''} from WooCommerce", _check_errors(c)
    state = _age_state(mins, STORE)
    # Quiet for a day: PhiXtra asks the store itself. No answer = a problem.
    err = (c or {}).get("error")
    if err and _t(shop.get("last_seen")) and _t(c["checked_at"]) and _t(shop["last_seen"]) > _t(c["checked_at"]):
        err, errs = None, []                               # the store has checked in since: solved
    if state == "late" and not err:
        state = "ok"
    elif state == "ok" and err:
        state = "late"
    kw = dict(tz=tz, lab="Store last checked in")
    if state in ("ok", "first"):
        return _make("woo", "ok", "Up to date", "Your products are up to date", "Your store sends every change to PhiXtra by itself.",
                     btn("Check now", "Asks your store if everything is connected", _url("conn_status.check_woo"), {}), at, STORE, n, word, errs, **kw)
    if err and "didn’t let" in err and mins is not None and mins < 7 * DAY:    # can't tell, so not a problem yet
        v = _make("woo", "late", "Not checked", "Your store doesn’t let PhiXtra look", "Open your WordPress dashboard once and the "
                  "PhiXtra AI Sales Agent plugin checks in by itself.", btn("Check again", "Asks your store again",
                  _url("conn_status.check_woo"), {}), at, STORE, n, word, errs, **kw)
        return dict(v, problem=False)
    return _make("woo", state, "Not up to date" if state == "old" else "Delayed",
                 "Your store has stopped checking in" if state == "old" else "Your store didn’t answer",
                 "The PhiXtra AI Sales Agent plugin may be switched off or out of date. Check it in WordPress › Plugins.",
                 btn("Check again", "Asks your store again", _url("conn_status.check_woo"), {}), at, STORE, n, word, errs,
                 note="Your WooCommerce store has stopped checking in" if state == "old" else "Your WooCommerce store didn’t answer", **kw)


def _shopify(tenant_id):
    import shopify_app
    import shopify_orders
    row = shopify_orders.shop_for(tenant_id)
    if not row:
        return None
    p, tz = shopify_app._products_state(row), _zone(tenant_id)
    n, at, errs, extra = int(p.get("count") or 0), row.get("sync_last_at"), [], []
    word = f"Product{'s' if n != 1 else ''} from Shopify"
    again = btn("Read products again", "Reads every product in your store now", _url("portal.shopify_store_read_again"),
                {"what": "products"}, need="ecom.shopify_store_sync")
    if (p.get("pages") or {}).get("protected"):
        t = "Your store is password-protected, so its pages can’t be read yet. PhiXtra tries again automatically."
        errs.append(("Now", t))
        extra.append(("Your Shopify store pages can’t be read", t))
    if row.get("b2b_status") == "error" and row.get("b2b_error"):
        t = "The last read of your Shopify companies and buyers didn’t finish. Press Read buyers again."
        errs.append(("Now", t))
        extra.append(("Your Shopify buyers weren’t read", t))
    kw = dict(tz=tz, lab="Products last read", extra=extra)
    if p["status"] == "error":
        done, total = p.get("done") or 0, p.get("total")
        errs.insert(0, (row.get("updated_at") or row.get("sync_started_at"),
                        f"The product read stopped at {done:,} of {total:,}." if total else "The product read stopped before it finished."))
        return _make("shopify", "late", "Not finished", "The last product read didn’t finish",
                     "Your AI Agent still has the products from the read before. Read them again to bring in the rest.",
                     again, at, STORE, n, word, errs, note="The last Shopify product read didn’t finish", **kw)
    if p["status"] == "list_in_use":
        return _make("shopify", "late", "Not read", "Your AI Agent uses another product list",
                     "Your products come from Add products from Excel. Remove that list to use your Shopify products.",
                     None, at, STORE, n, word, errs, note="Your Shopify products aren’t used", **kw)
    if p["status"] != "done":
        return _make("shopify", "first", "Reading", "PhiXtra is reading your products",
                     f"{p['done']:,} of {p['total']:,} read so far. You can leave this page." if p.get("total") else "You can leave this page.",
                     None, at, STORE, n, word, errs, **kw)
    v = _make("shopify", "ok", "Up to date", "Your products are up to date",
              "Changes you make in Shopify reach your AI Agent by themselves.", again, at, STORE, n, word, errs, **kw)
    if v["part"]:                                          # changes arrive by themselves, so an old full read is not late
        v["part"], v["pin"] = None, None
    return v


def _website(tenant_id):
    r = _rows("SELECT * FROM website_sources WHERE tenant_id=%s", (int(tenant_id),))
    w = r[0] if r else None
    if not w or w["status"] in ("connected", None) or w.get("created_by") == "shopify_app":
        return None
    tz, now = _zone(tenant_id), _now()
    last, nxt = _t(w.get("last_read_at")), _t(w.get("next_read_at"))
    n = _rows("SELECT count(*) AS n FROM website_pages WHERE tenant_id=%s AND status='read'", (int(tenant_id),))[0]["n"]
    days = {"daily": 1, "weekly": 7, "monthly": 30}.get(w.get("frequency"))
    every = {"daily": "every day", "weekly": "every week", "monthly": "every month"}.get(w.get("frequency"))
    due = (days or 3650) * DAY + 120                       # two hours for the read itself
    scale = (due, due + DAY, ("Before the next read", "On time"), ("Up to 1 day late", "Trying again"),
             ("Over 1 day late", "Pages may be out of date"))
    word = f"Page{'s' if n != 1 else ''} read"
    sync = btn("Sync now", "Reads your website now", _url("portal.store_info_website_sync"), {"action": "sync_now"}, need="store.info_edit")
    kw = dict(tz=tz, lab="Last read")
    if w["status"] in ("pending", "reading"):
        return _make("website", "first", "Reading", "PhiXtra is reading your website", "You can leave this page; the read carries on.",
                     None, last, scale, n, word, **kw)
    if w["status"] == "error":
        why = w.get("status_detail") or "PhiXtra couldn’t read your website."
        low = why.lower()
        blocked = any(x in low for x in ("firewall", "blocked", "cloudflare", "robots", "403"))
        used = f"Your AI Agent still uses the {_plural(n, 'page')} it read before. " if n else ""
        return _make("website", "off", "Can’t read", "Your website is blocking your AI Agent" if blocked else "PhiXtra couldn’t read your website",
                     used + ("Ask whoever looks after your website to let it in, then try again." if blocked else "PhiXtra tries again by itself."),
                     btn("How to let it in", "Shows the address and name to allow", _url("portal.store_info_website_connect")) if blocked else sync,
                     last, scale, n, word, [(w.get("finished_at"), why)], level="Warning",
                     note="Your website is blocking your AI Agent" if blocked else "PhiXtra couldn’t read your website", **kw)
    mins = _mins(last)
    if days and nxt and nxt < now - timedelta(hours=2) and mins is not None and mins >= due:
        return _make("website", "late", "Late", "The next read of your website is late", "PhiXtra is trying again by itself.", sync,
                     last, scale, n, word, **kw)
    if not n:
        return _make("website", "late", "No pages", "PhiXtra found no pages to read on your website",
                     "Your AI Agent has nothing from your website yet. Check the website address, then press Sync now.", sync,
                     last, scale, n, word, note="PhiXtra found no pages to read on your website", **kw)
    text = (f"PhiXtra reads your pages again {every}." + (f" The next read is on {nxt.astimezone(tz).day} {nxt.astimezone(tz):%B}." if nxt else "")
            if every and nxt else "Press Sync now whenever your website changes.")
    return _make("website", "ok", "Up to date", "Your AI Agent knows your website", text, sync, last, scale, n, word, **kw)


# ── channels ────────────────────────────────────────────────────────────────

def _whatsapp(tenant_id):
    import wa_health as WH
    nums = _rows("""SELECT phone_number_id, display_phone_number, label, token_expires_at FROM wa_tenants
                     WHERE tenant_id=%s AND active AND COALESCE(phone_number_id,'') <> '' ORDER BY id""", (int(tenant_id),))
    if not nums:
        return None
    tz = _zone(tenant_id)
    health = {h["phone_number_id"]: h for h in WH.for_tenant(int(tenant_id))}
    last = {r["phone_number_id"]: r["t"] for r in _rows(
        """SELECT phone_number_id, max(created_at) AS t FROM wa_message_log WHERE tenant_id=%s AND direction='inbound'
              AND NOT COALESCE(is_historical, FALSE) GROUP BY 1""", (int(tenant_id),))}
    asked = _checks(tenant_id, "whatsapp")                 # the last check Meta answered
    rows, errs, bad, warn, ats, extra, going = [], [], [], [], [], [], []
    for x in nums:
        h, num = health.get(x["phone_number_id"]) or {}, x["display_phone_number"] or x["phone_number_id"]
        exp, known = _t(x.get("token_expires_at")), h.get("state") in ("green", "yellow", "red", "blue")
        if exp and exp < _now() and known and not h.get("check_error") and _t(h.get("checked_at")) and _t(h["checked_at"]) > exp:
            exp = None                                     # Meta still accepted it after that date
        ok_at = h.get("checked_at") if not h.get("check_error") else (asked.get(x["phone_number_id"]) or {}).get("ok_at")
        if ok_at:
            ats.append(_t(ok_at))
        q = (h.get("details") or {}).get("quality") or ""
        word, ok = ("Working", True) if known else ("Not checked yet", True)
        if h.get("state") in ("red", "yellow"):
            word, ok = h["label"], False
            (bad if h["state"] == "red" else warn).append((num, h))
            errs.append((h["since"], f"{num}: {h['head']}."))
        elif h.get("state") == "blue":
            word, ok = h["label"], False
            going.append((num, h))
        elif exp and exp < _now():
            word, ok = "Sign-in ended", False
            bad.append((num, {"kind": "disconnected", "head": "The Meta sign-in has ended", "text": "Connect WhatsApp again to carry on.", "since": exp}))
            errs.append((exp, f"{num}: the Meta sign-in ended."))
        elif exp and exp < _now() + timedelta(days=14):
            t = f"The Meta sign-in for {num} ends on {exp.astimezone(tz).day} {exp.astimezone(tz):%b}. Connect it again before then."
            errs.append(("Now", t))
            extra.append(("Your WhatsApp sign-in ends soon", t))
        if h.get("check_error"):
            errs.append((h.get("checked_at"), f"{num}: Meta didn’t answer the last check."))
        rows.append([{"b": num, "s": x.get("label") or ""}, {"t": q.capitalize() if q and q != "UNKNOWN" else "Not rated yet"},
                     {"t": when(last.get(x["phone_number_id"]), tz) or "None yet"}, {"pill": word, "ok": ok}])
    table = {"title": "Your numbers", "tip": "Every WhatsApp number you connected.",
             "cols": [("Number", "The number customers message."), ("Message quality", "Meta’s rating: Green, Yellow or Red."),
                      ("Last message in", "The last customer message received."), ("Status", "What Meta said at the last check.")], "rows": rows}
    at, good = (min(ats) if ats else None), len(nums) - len(bad) - len(going) - sum(1 for _, h in warn if h["kind"] in WH.NOT_ON)
    count = good if good == len(nums) else f"{good} of {len(nums)}"
    kw = dict(tz=tz, lab="Checked with Meta", table=table, extra=extra)
    word = f"Number{'s' if len(nums) != 1 else ''} working"
    now_b = btn("Check now", "Asks Meta now", _url("conn_status.check_whatsapp"), {})
    if bad:
        num, h = bad[0]
        gone = h["kind"] in ("lost_access", "disconnected")
        b = (btn("Connect WhatsApp again", "Opens the WhatsApp page, where you connect again", _url("portal.whatsapp_connect") + "#wa-health")
             if gone else btn("Show me what to do", "Opens the WhatsApp page with the steps", _url("portal.whatsapp_connect") + "#wa-health"))
        return _make("whatsapp", "off" if gone else "old", "Not connected" if gone else h.get("label", "Needs you"),
                     h["head"], (f"{num}: " if len(nums) > 1 else "") + h["text"], b, at, DAILY, count, word, errs, level="Critical", **kw)
    if warn:
        num, h = min(warn, key=lambda x: x[1]["kind"] not in WH.SETUP)
        if h["kind"] in WH.SETUP:                         # a new number to switch on, or a payment method to add
            do = "Enter PIN" if h["kind"] == "reg_pin" else "Show me what to do"
            return dict(_make("whatsapp", "late", h["label"], h["head"], (f"{num}: " if len(nums) > 1 else "") + h["text"],
                              btn(do, "Opens the WhatsApp page with the steps", _url("portal.whatsapp_connect") + "#wa-health"),
                              at, DAILY, count, word, errs, **kw), direct=True, do=do)
        return _make("whatsapp", "late", h["label"], h["head"], (f"{num}: " if len(nums) > 1 else "") + h["text"],
                     btn("What to change", "Opens the WhatsApp page with the steps", _url("portal.whatsapp_connect") + "#wa-health"),
                     at, DAILY, count, word, errs, **kw)
    if going:
        num, h = going[0]
        return dict(_make("whatsapp", "late" if h["kind"] == "reg_wait" else "first", h["label"], h["head"],
                          (f"{num}: " if len(nums) > 1 else "") + h["text"], now_b, at, DAILY, count, word, errs, **kw), direct=True)
    state = _age_state(_mins(at), DAILY)
    if state == "first" and any(h.get("check_error") for h in health.values()):
        state = "late"
    if state in ("late", "old"):
        return _make("whatsapp", state, "Late", "PhiXtra couldn’t check your WhatsApp with Meta",
                     "PhiXtra is trying again by itself. Your messages may still work.", now_b, at, DAILY, count, word, errs, **kw)
    if state == "first":
        return _make("whatsapp", "first", "Not checked yet", "Your WhatsApp is connected", "PhiXtra checks with Meta every day. Press Check now to check it now.",
                     now_b, at, DAILY, len(nums), f"Number{'s' if len(nums) != 1 else ''} connected", errs, **kw)
    return _make("whatsapp", "ok", "Working", "Your WhatsApp is working",
                 "Customers can reach you. PhiXtra checks with Meta every day and tells you if anything changes.",
                 now_b, at, DAILY, count, word, errs, **kw)


def _email(tenant_id):
    import email_channel as E
    chs = [c for c in E.channels(int(tenant_id)) if c["status"] != "disconnected"]
    if not chs:
        return None
    full = {r["id"]: r for r in _rows("SELECT id, last_checked_at, last_error, updated_at FROM email_channels WHERE tenant_id=%s", (int(tenant_id),))}
    tz, rows, errs, out, ats = _zone(tenant_id), [], [], [], []
    for c in chs:
        f = full.get(c["id"]) or {}
        off = c["status"] != "active"
        mins = _mins(f.get("last_checked_at"))
        rows.append([{"b": c["email"]}, {"t": c.get("connected_by") or ""},
                     {"pill": "Signed out" if off else ("Working" if mins is None or mins < 15 else "Delayed"), "ok": not off and (mins is None or mins < 15)}])
        if off:
            out.append(c["email"])
            errs.append((f.get("updated_at"), f"Microsoft signed {c['email']} out, for example after a password change."))
        elif f.get("last_error"):
            errs.append((f.get("updated_at"), f"{c['email']}: {f['last_error']}"))
        if f.get("last_checked_at"):
            ats.append(_t(f["last_checked_at"]))
    table = {"title": "Connected emails", "tip": "PhiXtra reads only the emails connected here.",
             "cols": [("Email", "The address customers write to."), ("Used by", "Who connected it."), ("Status", "Working, or needs connecting again.")],
             "rows": rows}
    at, n = (min(ats) if ats else None), len(chs)
    kw = dict(tz=tz, lab="Last checked", table=table)
    if out:
        return _make("email", "off", "Not connected", "Customer emails have stopped arriving",
                     f"Microsoft has signed {' and '.join(out)} out. Nothing is lost: emails that arrived meanwhile come in once you reconnect.",
                     btn("Reconnect", "Opens the Email page, where you sign in to Microsoft again", _url("email_channel.page")),
                     at, MESSAGES, f"{n - len(out)} of {n}", f"Email{'s' if n != 1 else ''} working", errs, **kw)
    state = _age_state(_mins(at), MESSAGES)
    word = f"Email{'s' if n != 1 else ''} connected"
    now_b = btn("Check now", "Looks for new emails now", _url("conn_status.check_email"), {})
    if state in ("late", "old"):
        return _make("email", state, "Delayed", "Customer emails may be late",
                     "Microsoft 365 is taking longer than usual. PhiXtra keeps working and is trying again.", now_b, at, MESSAGES, n, word, errs, **kw)
    return _make("email", state, "Working" if state == "ok" else "Starting", "Customer emails are arriving",
                 "New emails come into your Inbox by themselves.", now_b, at, MESSAGES, n, word, errs, **kw)


def _messenger(tenant_id):
    pages = _rows("SELECT page_id, page_name, subscribed, connected_at FROM fb_pages WHERE tenant_id=%s AND active ORDER BY connected_at", (int(tenant_id),))
    if not pages:
        return None
    tz, checks = _zone(tenant_id), _checks(tenant_id, "messenger")
    try:
        last = {r["page_id"]: r["t"] for r in _rows("""SELECT page_id, max(created_at) AS t FROM fb_message_log
                                                        WHERE tenant_id=%s AND direction='inbound' GROUP BY 1""", (int(tenant_id),))}
    except Exception as e:
        print("⚠️ conn_status messenger log:", e)
        last = {}
    rows, errs, off, slow, ats = [], [], [], [], []
    for p in pages:
        c, name = checks.get(p["page_id"]) or {}, p["page_name"] or "Your Facebook Page"
        ended = bool(c.get("reconnect")) or not p["subscribed"]
        ok_at = _t(c.get("ok_at")) or _t(p["connected_at"])
        ats.append(ok_at)
        if ended:
            off.append(name)
            errs += _check_errors(c) or [(p["connected_at"], f"{name}: Facebook didn’t switch on new enquiries for this Page.")]
        elif c.get("error"):
            slow.append(name)
            errs += _check_errors(c)
        rows.append([{"b": name}, {"t": when(last.get(p["page_id"]), tz) or "None yet"},
                     {"pill": "Not receiving" if ended else "Receiving enquiries", "ok": not ended}])
    table = {"title": "Connected Pages", "tip": "Every Facebook Page you connected.",
             "cols": [("Page", "The Facebook Page customers message."), ("Last enquiry", "The last customer message received."),
                      ("Status", "Whether new enquiries reach your Inbox.")], "rows": rows}
    ats = [a for a in ats if a]
    at, n = (min(ats) if ats else None), len(pages)
    kw = dict(tz=tz, table=table)
    if off:
        return _make("messenger", "off", "Not connected", "Reconnect Messenger to carry on",
                     f"PhiXtra no longer has access to your {' and '.join(off)} Page{'s' if len(off) > 1 else ''}. "
                     "New enquiries don’t arrive in your Inbox until you connect again.",
                     btn("Reconnect", "Opens the Messenger page, where you sign in to Facebook again", _url("facebook.messenger_connect")),
                     at, DAILY, f"{n - len(off)} of {n}", f"Page{'s' if n != 1 else ''} working", errs, lab="Last successful check", **kw)
    state = _age_state(_mins(at), DAILY)
    word = f"Page{'s' if n != 1 else ''} connected"
    now_b = btn("Check now", "Asks Facebook now", _url("conn_status.check_messenger"), {})
    if state in ("late", "old") and slow:
        return _make("messenger", state, "Late", "PhiXtra couldn’t check Messenger with Facebook",
                     "PhiXtra is trying again by itself. Your enquiries may still arrive.", now_b, at, DAILY, n, word, errs,
                     lab="Last successful check", **kw)
    return _make("messenger", "ok", "Working", "Your Messenger enquiries are arriving", "New enquiries come into your Inbox by themselves.",
                 now_b, at, DAILY, n, word, errs, lab="Checked with Facebook", **kw)


def _chatbox(tenant_id):
    r = _rows("SELECT domain, website_platform, chatbox_seen_at FROM tenants WHERE id=%s", (int(tenant_id),))
    t = r[0] if r else {}
    c, tz = _checks(tenant_id, "chatbox").get("") or {}, _zone(tenant_id)
    shop = None
    try:
        import shopify_orders
        shop = shopify_orders.shop_for(tenant_id)
    except Exception as e:
        print("⚠️ conn_status chat box shop:", e)
    if shop:
        c = {}                                             # Shopify tells us itself; older checks don't count
    at = _t(shop.get("chat_seen_at")) if shop else (_t(c.get("ok_at")) if t.get("chatbox_seen_at") else None)
    if not at and not (t.get("chatbox_seen_at") and not shop):
        return None                                        # never put on the website: a set-up step, not a problem
    # Before 28 Dec 2026 only the first time was saved: the week counts from the first check.
    base = at or _t(c.get("started_at")) or _now()
    n = _rows("""SELECT count(DISTINCT session_id) AS n FROM chat_messages WHERE tenant_id=%s AND role='user'
                    AND created_at > NOW() - INTERVAL '7 days'""", (int(tenant_id),))[0]["n"]
    word, mins = f"Chat{'s' if n != 1 else ''} this week", _mins(base)
    kw = dict(tz=tz, lab="Last seen on your website")
    site = (t.get("domain") or "your website") if not shop else shop["shop"]
    now_b = None if shop else btn("Check now", "Looks for the chat box on your website", _url("conn_status.check_chatbox"), {})
    if (not at or mins > DAY) and mins <= SEEN[1] and c.get("error"):   # no visitor for a day, and not on the home page either
        v = _make("chatbox", "late", "Not found", "We couldn’t find your chat box on your home page",
                  "It may have been removed when your website changed. PhiXtra looks again by itself.",
                  btn("Check again", "Looks for the chat box on your website", _url("conn_status.check_chatbox"), {}),
                  at, SEEN, n, word, _check_errors(c), **kw)
    elif mins > SEEN[1]:
        errs = _check_errors(c) or [("Now", f"The chat box wasn’t seen on {site} for over 7 days.")]
        v = _make("chatbox", "old", "Not seen", "We can’t see your chat box on your website",
                  "Visitors can’t write to your AI Agent there. It may have been removed when your website changed.",
                  btn("Put it back", "Shows the steps for your website", _url("portal.settings_chatbox")), base, SEEN, n, word, errs,
                  level="Critical", **kw)
    else:
        v = _make("chatbox", "ok", "On", "Your chat box is on your website", "Visitors can write to your AI Agent day and night.",
                  now_b, at, SEEN, n, word, _check_errors(c) if mins > DAY else (), **kw)
    if not at:
        v["ago"], v["part"], v["pin"] = "Not checked yet", None, None
    return v


# ── other connections ───────────────────────────────────────────────────────

def _outlook(tenant_id, owner_key=None):
    if not owner_key:
        return None
    r = _rows("SELECT * FROM mailbox_connections WHERE tenant_id=%s AND owner_key=%s AND provider='microsoft'", (int(tenant_id), owner_key))
    m = r[0] if r else None
    if not m or m["status"] == "disconnected":
        return None
    tz, n, at = _zone(tenant_id), int(m.get("replies_found") or 0), m.get("last_checked_at")
    word, kw = f"Repl{'y' if n == 1 else 'ies'} found", dict(tz=tz, lab="Last checked")
    if m["status"] != "active":
        return _make("outlook", "off", "Not connected", "Reconnect Outlook to carry on",
                     f"Microsoft no longer accepts the sign-in for {m['email']}. New replies don’t show on your leads until you sign in again.",
                     btn("Reconnect", "Sign in to Microsoft again", _url("mailbox.connect")), at, MESSAGES, n, word,
                     [(m.get("updated_at") or at, m.get("last_error") or "Microsoft no longer accepts the sign-in.")], **kw)
    return _ms(m, "outlook", at, n, word, "Replies to your emails are being followed",
               "Replies from customers show on the lead or deal by themselves.", "New replies may be late",
               _read_again("outlook", "Looks for new replies now", "mailbox.check_now", "Check now"), kw)


def _ms(m, kind, at, n, word, title, text, late_title, button, kw):
    """Outlook and Bookings: read every minute; a failed read also says why."""
    state = _age_state(_mins(at), MESSAGES)
    errs = [(at, m["last_error"])] if m.get("last_error") else []
    if m.get("last_error") or state in ("late", "old"):
        return _make(kind, "old" if state == "old" else "late", "Delayed", late_title,
                     m.get("last_error") or "Microsoft is taking longer than usual. PhiXtra keeps working and is trying again.",
                     button, at, MESSAGES, n, word, errs, **kw)
    return _make(kind, state, "Working" if state == "ok" else "Starting", title, text, button, at, MESSAGES, n, word, errs, **kw)


def _bookings(tenant_id):
    r = _rows("SELECT * FROM booking_connections WHERE tenant_id=%s", (int(tenant_id),))
    b = r[0] if r else None
    if not b or b["status"] in ("disconnected", "choose"):
        return None
    ap = _rows("""SELECT a.start_at, a.customer_name, a.status, a.moved_from, l.customer_name AS lead_name
                    FROM booking_appointments a LEFT JOIN merchant_pipeline_leads l ON l.id=a.lead_id
                   WHERE a.tenant_id=%s AND a.status='booked' AND a.start_at > NOW() ORDER BY a.start_at LIMIT 200""", (int(tenant_id),))
    tz, n, at = _zone(tenant_id), len(ap), b.get("last_checked_at")
    table = {"title": "Upcoming demos", "tip": "Demos people booked on your Bookings page.",
             "cols": [("Demo", "When it is."), ("Booked by", "Who booked it."), ("Lead", "The lead it was matched to."), ("Status", "Booked, or moved to another time.")],
             "rows": [[{"b": f"{a['start_at'].astimezone(tz):%a} {a['start_at'].astimezone(tz).day} {a['start_at'].astimezone(tz):%b, %H:%M}"},
                       {"t": a["customer_name"] or ""}, {"t": a["lead_name"] or ""}, {"t": "Moved" if a.get("moved_from") else "Booked"}] for a in ap[:20]]} if ap else None
    word, kw = f"Upcoming demo{'s' if n != 1 else ''}", dict(tz=tz, lab="Last checked", table=table)
    if b["status"] != "active":
        why = b.get("last_error") or "Microsoft no longer accepts the sign-in."
        if "IT admin" in why:
            return _make("bookings", "off", "Not connected", "Your IT admin needs to approve PhiXtra",
                         "New demos don’t show on your leads until your IT admin approves PhiXtra once. Send them the link, then press Connect again.",
                         btn("Get the link for IT", "Opens the Bookings page with the approval link", _url("bookings.page")),
                         at, MESSAGES, n, word, [(b.get("updated_at"), why)], **kw)
        return _make("bookings", "off", "Not connected", "Reconnect Microsoft Bookings to carry on",
                     "New demos don’t show on your leads until you sign in to Microsoft again.",
                     btn("Reconnect", "Opens the Bookings page, where you sign in again", _url("bookings.page")),
                     at, MESSAGES, n, word, [(b.get("updated_at"), why)], **kw)
    return _ms(b, "bookings", at, n, word, "Your demos are up to date",
               f"Demos people book on {b.get('business_name') or 'your Bookings page'} show on their lead by themselves.",
               "New demos may be late", _read_again("bookings", "Looks for new demos now", "bookings.check_now", "Check now"), kw)


def _buffer(tenant_id):
    import buffer_accounts as BA
    owner = BA.tenant_owner(tenant_id)
    a = BA.get_account(owner)
    if not a:
        return None
    chans, tz = BA.list_channels(owner), _zone(tenant_id)
    c = _checks(tenant_id, "buffer").get("") or {}
    off = a["status"] == "needs_attention"
    gone = [x for x in chans if x.get("is_disconnected") and x.get("enabled")]
    table = {"title": "Your social accounts", "tip": "The accounts inside your Buffer that PhiXtra can post to.",
             "cols": [("Account", "The account in Buffer."), ("Network", "Where its posts appear."), ("Status", "Whether posts can go out.")],
             "rows": [[{"b": x["title"]}, {"t": x["label"]},
                       {"pill": "Stopped" if off else ("Disconnected" if x.get("is_disconnected") else ("Working" if x["enabled"] else "Switched off")),
                        "ok": not off and not x.get("is_disconnected")}] for x in chans]} if chans else None
    n = len(chans)
    word, kw = f"Social account{'s' if n != 1 else ''}", dict(tz=tz, table=table)
    at = (_t(c.get("ok_at")) or _t(a["connected_at"])) if off else max([x for x in (_t(a["last_checked_at"]), _t(c.get("ok_at"))) if x], default=None)
    if off:
        return _make("buffer", "off", "Not connected", "Buffer stopped accepting your key",
                     "Planned posts may not go out until this is fixed. Create a new key in Buffer and paste it here.",
                     btn("Replace key", "Opens the Buffer page, where you paste your new key", _url("buffer.connect")), at, DAILY, n, word,
                     [(a["last_checked_at"], a.get("last_error") or "Buffer no longer accepts the saved key.")], lab="Last successful check", **kw)
    now_b = btn("Check now", "Asks Buffer now", _url("buffer.refresh"), {"conn_status": "buffer"}, need="channels.connect_buffer_manage")
    if gone:
        names = " and ".join(x["title"] for x in gone[:3])
        return _make("buffer", "late", "Needs you", f"{names} {'is' if len(gone) == 1 else 'are'} disconnected in Buffer",
                     "Posts to it can’t go out. Connect it again in Buffer, then press Check now.", now_b, at, DAILY, n, word,
                     [("Now", f"{x['label']} · {x['title']} is disconnected in Buffer.") for x in gone], lab="Checked with Buffer", **kw)
    state = _age_state(_mins(at), DAILY)
    if state in ("late", "old") and c.get("error"):
        return _make("buffer", state, "Late", "PhiXtra couldn’t check Buffer", "PhiXtra is trying again by itself.", now_b, at, DAILY, n, word,
                     _check_errors(c), lab="Checked with Buffer", **kw)
    return _make("buffer", "ok", "Working", "Your posts can go out", "Posts you write on Social Media go out through Buffer.", now_b, at, DAILY,
                 n, word, _check_errors(c), lab="Checked with Buffer", **kw)


def _payments(tenant_id):
    r = _rows("SELECT * FROM payment_gateways WHERE tenant_id=%s AND gateway='flutterwave' AND is_active", (int(tenant_id),))
    if not r:
        return None
    f, tz = r[0], _zone(tenant_id)
    at, mins = _t(f.get("last_webhook_at")), _mins(f.get("last_webhook_at"))
    kw = dict(tz=tz, lab="Last payment message from Flutterwave")
    n = _rows("SELECT count(*) AS n FROM payment_gateways WHERE tenant_id=%s AND is_active", (int(tenant_id),))[0]["n"]
    word = f"Gateway{'s' if n != 1 else ''} connected"
    copy = dict(btn("Copy my PhiXtra address", "Copies the address to paste in Flutterwave"),
                clip="https://portal.phixtra.com/billing/flutterwave-order-webhook")
    if mins is None and (_mins(f.get("created_at")) or 0) < PAID[1]:
        return _make("payments", "first", "Waiting", "Flutterwave is connected",
                     "The first payment message shows here when a customer pays.", copy, at, PAID, n, word, **kw)
    if mins is None:
        return _make("payments", "late", "Waiting", "No payment message from Flutterwave yet",
                     "Save your PhiXtra address in your Flutterwave dashboard, so payments are confirmed by themselves.", copy, at, PAID, n, word, **kw)
    if mins <= PAID[1]:
        return _make("payments", "ok", "Working", "Payments are being confirmed", "When a customer pays, Flutterwave tells PhiXtra by itself.",
                     btn("Check now", "Checks that your saved Flutterwave key still works", _url("conn_status.check_payments"), {}), at, PAID, n, word, **kw)
    return _make("payments", "late", "Quiet", f"Nothing from Flutterwave for {mins // DAY} days",
                 "If customers paid in that time, check that your PhiXtra address is saved in your Flutterwave dashboard.", copy, at, PAID, n, word,
                 [(at, "The last payment message from Flutterwave arrived.")], **kw)


# ── the admin portal ────────────────────────────────────────────────────────

def admin_whatsapp(tenants: list) -> dict | None:
    """On top of WhatsApp Diagnostics: every active number."""
    from zoneinfo import ZoneInfo
    import wa_health as WH
    WH.ensure_tables()
    tz, act = ZoneInfo("Europe/London"), [t for t in tenants if t.get("active") and t.get("tenant_status") != "cancelled"]
    if not act:
        return None
    h = {r["phone_number_id"]: r for r in _rows("SELECT * FROM wa_health")}
    bad, errs, ats = [], [], []
    for t in act:
        x = h.get(t["phone_number_id"])
        if x and x["checked_at"] and not x["check_error"]:
            ats.append(_t(x["checked_at"]))
        name = f"{t['business_name']}: {t.get('display_phone_number') or t['phone_number_id']}"
        if x and x["state"] in ("red", "yellow"):
            bad.append((x["state"] == "red", t, x))
            errs.append((x["since"], f"{name}, {WH.PHRASE.get(x['kind'], '')}."))
        elif t.get("token_status") == "expired":
            bad.append((True, t, {"kind": "lost_access"}))
            errs.append((t["token_expires_at"], f"{name}, the Meta sign-in ended."))
        elif x and x["check_error"]:
            errs.append((x["checked_at"], f"{name}, Meta didn’t answer the last check."))
    bad.sort(key=lambda b: not b[0])
    at, n, kw = (min(ats) if ats else None), len(act), dict(tz=tz, lab="Checked with Meta")
    now_b = btn("Check all now", "Asks Meta about every number", _url("portal_admin.wa_diagnostics_check"), {})
    word = f"Number{'s' if n != 1 else ''} working"
    if bad:
        _r, t, x = bad[0]
        one = len(bad) == 1
        return _make("meta", "old" if any(b[0] for b in bad) else "late", "Needs attention",
                     f"{len(bad)} number{'' if one else 's'} need{'s' if one else ''} attention",
                     f"{t['business_name']}: WhatsApp {WH.PHRASE.get(x['kind'], 'has a problem')}." + ("" if one else f" And {len(bad) - 1} more below."),
                     btn("Open the business", f"Opens {t['business_name']}", _url("portal_admin.am_account", tenant_id=t["tenant_id"])),
                     at, DAILY, f"{n - sum(1 for b in bad if b[0])} of {n}", word, errs, **kw)
    state = _age_state(_mins(at), DAILY)
    if state in ("late", "old"):
        return _make("meta", state, "Late", "The daily check with Meta is late", "PhiXtra checks every number with Meta each day.", now_b, at, DAILY, n, word, errs, **kw)
    if state == "first":
        return _make("meta", "first", "Not checked yet", "No number has been checked yet", "PhiXtra checks every number with Meta each day.", now_b, at,
                     DAILY, n, f"Number{'s' if n != 1 else ''} connected", errs, **kw)
    return _make("meta", "ok", "Working", "Every number is working", "PhiXtra checks every number with Meta each day.", now_b, at, DAILY, n, word, errs, **kw)


def admin_backups(v: dict = None) -> dict:
    from zoneinfo import ZoneInfo
    import backups_status as BS
    v, tz = v or BS.view(), ZoneInfo("Europe/London")
    last, n = v.get("last"), len(v["snaps"])
    at = (last or {}).get("time")
    nxt = f"{v['next']:%H:%M}" if v.get("next") else ""
    run = (None if v.get("running") or v["requested"]["backup"]
           else btn("Back up now", "Starts a backup now. It takes about 4 minutes.", _url("portal_admin.backups_run"), {"kind": "backup"}))
    word, kw = f"Backup{'s' if n != 1 else ''} kept", dict(tz=tz, lab="Last backup", right="Backups")
    if v.get("running"):
        return _make("backups", "first", "Running", "A backup is running now" if v["running"]["kind"] == "backup" else "The monthly test is running now",
                     "It takes about 4 minutes. You can leave this page.", None, at, NIGHTLY, n, word, **kw)
    if v["last_ok"] is not False and not last:
        return _make("backups", "old", "None yet", "There is no backup yet", f"The next one is at {nxt}.", run, at, NIGHTLY, n, word, level="Critical", **kw)
    if v["last_ok"] is False:
        return _make("backups", "old", "Failed", "The last backup didn’t finish",
                     (f"The newest backup is from {when(at, tz)}. " if at else "") + f"Start one now, or wait for the next at {nxt}.",
                     run, at, NIGHTLY, n, word, [(v["last_finished"], v["last_msg"] or "The backup stopped before it finished.")], level="Critical", **kw)
    if v["stale"]:
        return _make("backups", "old", "Late", "Last night’s backup is missing", f"The newest backup is from {when(at, tz)}. Start one now, or wait for the next at {nxt}.",
                     run, at, NIGHTLY, n, word, level="Critical", **kw)
    return _make("backups", "ok", "Up to date", "The last backup worked", f"A full backup of the server runs every night. The next one is at {nxt}.",
                 run, at, NIGHTLY, n, word, **kw)


# ── one status, the page, the Dashboard ─────────────────────────────────────

def _reading(kind, mod, make):
    def f(tenant_id):
        v = make(tenant_id)
        return _busy(v, __import__(mod).sync_status(tenant_id)) if v and v["state"] != "off" else v
    return f


VIEWS = {"excel": _reading("excel", "excel_link", lambda t: _sheet(t, "excel")),
         "gsheets": _reading("gsheets", "gsheets_link", lambda t: _sheet(t, "gsheets")), "bc": _reading("bc", "bc_link", _bc),
         "xero": _reading("xero", "xero_link", _xero), "woo": _woo, "shopify": _shopify,
         "website": _website, "whatsapp": _whatsapp, "email": _email, "messenger": _messenger, "chatbox": _chatbox,
         "bookings": _bookings, "buffer": _buffer, "payments": _payments}


def _me():
    try:
        from portal_routes import _current_actor
        return _current_actor()["key"]
    except Exception as e:
        print("⚠️ conn_status person:", e)
        return None


def view(tenant_id, kind):
    """The status of one connection, or None when it isn't in use. Never breaks the page."""
    try:
        return _outlook(tenant_id, _me()) if kind == "outlook" else VIEWS[kind](tenant_id)
    except Exception as e:
        print(f"⚠️ conn_status {kind} {tenant_id}:", e)
        return None


def page(customer, tenant_id, kind):
    """The connection's own status page (?status=1 on its page)."""
    v = view(int(tenant_id), kind)
    if not v:
        return redirect(url_for(KINDS[kind][0]))
    if request.args.get("part"):
        return render_template("portal/_conn_status.html", v=v)
    return render_template("portal/conn_status.html", customer=customer, v=v)


def _hubspot_note(tenant_id):
    import hubspot_link as H
    import hubspot_routes as HR
    link = H.link_for(tenant_id)
    if not link or link["status"] not in ("active", "reconnect") or (
            link["status"] == "active" and (link.get("settings") or {}).get("products_from") != "hubspot"):
        return None
    v = HR.sync_view(tenant_id, link)
    if v["state"] in ("ok", "first") or (v["state"] == "late" and v["part"] == 0):    # a change being saved this minute
        return None
    return _note("hubspot.sync_page" if link["status"] == "active" else "hubspot.page", v["title"], v["text"],
                 "Critical" if v["state"] == "reconnect" else "Warning", "Open HubSpot", "Opens your HubSpot page.")


def _note(page, title, text, level="Warning", button="Show me", tip="Opens the page with this problem.", args=None):
    return {"page": page, "title": title, "text": text, "level": level, "button": button, "tip": tip, "args": args or {}, "kind": "status", "prefix": ""}


def _other_apps(tenant_id):
    """QuickBooks and Sage: a sign-in that ended."""
    out = []
    for mod, name, pg in (("qbo_link", "QuickBooks", "qbo.page"), ("sage_link", "Sage", "sage.page")):
        try:
            link = __import__(mod).link_for(tenant_id)
            if link and link["status"] not in ("active", "disconnected"):
                out.append(_note(pg, f"Reconnect {name} to carry on", link.get("last_error") or f"{name} no longer accepts the sign-in.",
                                 "Critical", f"Reconnect {name}", f"Opens your {name} page, where you sign in again."))
        except Exception as e:
            print(f"⚠️ conn_status {name} {tenant_id}:", e)
    return out


_HAVE = """SELECT EXISTS(SELECT 1 FROM excel_links WHERE tenant_id=%(t)s AND status<>'disconnected') AS excel,
    EXISTS(SELECT 1 FROM gsheet_links WHERE tenant_id=%(t)s AND status<>'disconnected') AS gsheets,
    EXISTS(SELECT 1 FROM bc_links WHERE tenant_id=%(t)s AND status<>'disconnected') AS bc,
    EXISTS(SELECT 1 FROM xero_links WHERE tenant_id=%(t)s AND status<>'disconnected') AS xero,
    EXISTS(SELECT 1 FROM woo_shops WHERE tenant_id=%(t)s) AS woo,
    EXISTS(SELECT 1 FROM shopify_shops WHERE tenant_id=%(t)s AND uninstalled_at IS NULL) AS shopify,
    EXISTS(SELECT 1 FROM website_sources WHERE tenant_id=%(t)s) AS website,
    EXISTS(SELECT 1 FROM wa_tenants WHERE tenant_id=%(t)s AND active) AS whatsapp,
    EXISTS(SELECT 1 FROM email_channels WHERE tenant_id=%(t)s AND status<>'disconnected') AS email,
    EXISTS(SELECT 1 FROM fb_pages WHERE tenant_id=%(t)s AND active) AS messenger,
    EXISTS(SELECT 1 FROM tenants WHERE id=%(t)s AND chatbox_seen_at IS NOT NULL) AS chatbox,
    EXISTS(SELECT 1 FROM mailbox_connections WHERE tenant_id=%(t)s AND status<>'disconnected') AS outlook,
    EXISTS(SELECT 1 FROM booking_connections WHERE tenant_id=%(t)s AND status<>'disconnected') AS bookings,
    EXISTS(SELECT 1 FROM buffer_accounts WHERE tenant_id=%(t)s) AS buffer,
    EXISTS(SELECT 1 FROM payment_gateways WHERE tenant_id=%(t)s AND is_active) AS payments"""


def _in_use(tenant_id) -> set:
    """Which connections this business has, in one question, so the Dashboard stays quick. Pages a business can't open are left out."""
    import portal_routes as PR
    try:
        got = {k for k, on in _rows(_HAVE, {"t": tenant_id})[0].items() if on}
        if "shopify" in got:
            got.add("chatbox")
    except Exception as e:
        print("⚠️ conn_status in use:", e)
        got = set(VIEWS) | {"outlook"}
    if not PR.marketing_tools_on(tenant_id):
        got.discard("buffer")
    if "portal.payment_settings" in PR.B2C_HIDDEN_ENDPOINTS:
        got.discard("payments")
    return got


def notes(tenant_id) -> list:
    """Every problem for Notifications on the Dashboard, the most urgent first."""
    import sheet_notices as SN
    tenant_id, out = int(tenant_id), []
    sheets = SN.notices(tenant_id)
    have = {n["prefix"] for n in sheets if n["prefix"]}
    use = _in_use(tenant_id)
    for kind in [k for k in list(VIEWS) + ["outlook"] if k in use]:
        if {"excel": "xl:", "gsheets": "gs:"}.get(kind) in have:
            continue                                       # its own notice is there already
        v = view(tenant_id, kind)
        if not v:
            continue
        own = {"status": 1} if v["h1"] else {}
        name = v["back"] or {"woo": "WooCommerce Sync", "shopify": "Shopify Store", "website": "Sync Website", "payments": "Payment Gateways"}.get(kind, "")
        if v["problem"]:
            out.append(_note(v["page"], v["note"], v["text"], v["level"], v.get("do") or "Show me", f"Opens {name}.", {} if v.get("direct") else own))
        out += [_note(v["page"], a, b, "Warning", "Show me", f"Opens {name}.", own) for a, b in v["extra"]]
    try:
        h = _hubspot_note(tenant_id)
        out += [h] if h else []
    except Exception as e:
        print(f"⚠️ conn_status hubspot {tenant_id}:", e)
    try:
        import hubspot_link as H
        if H.template_missing(tenant_id):
            out.append(_note("portal.quotes_settings", "Choose your HubSpot quote template",
                             "Quotations are prepared in HubSpot, but no template is chosen, so they can’t be sent yet.",
                             "Warning", "Choose template", "Opens Quotation settings, where you choose it."))
    except Exception as e:
        print(f"⚠️ conn_status hubspot template {tenant_id}:", e)
    out += _other_apps(tenant_id) + [dict(n, args={}) for n in sheets]
    return sorted(out, key=lambda n: n["level"] != "Critical")


def register(app, tenant_of):
    @app.context_processor
    def _ctx():
        def conn_notes():
            if not hasattr(g, "_conn_notes"):
                tid = tenant_of()
                try:
                    g._conn_notes = notes(tid) if tid else []
                except Exception as e:                     # the Dashboard always opens
                    print(f"⚠️ conn_status notes {tid}:", e)
                    g._conn_notes = []
            return g._conn_notes

        def conn_view(kind):
            tid = tenant_of()
            return view(tid, kind) if tid else None

        def staff_can(key):
            from portal_routes import _team_member_has_permission
            return _team_member_has_permission(key)
        return {"conn_notes": conn_notes, "conn_view": conn_view, "staff_can": staff_can}

    @app.after_request
    def _back(resp):
        """A button on a status page that uses the connection's own Check now / Sync now comes back to the status page."""
        kind = request.form.get("conn_status") if request.method == "POST" and resp.status_code in (302, 303) else None
        if kind in KINDS and KINDS[kind][6]:
            home = url_for(KINDS[kind][0])
            if (resp.headers.get("Location") or "").split("#")[0].split("?")[0] == home:
                resp.headers["Location"] = url_for(KINDS[kind][0], status=1)
        return resp


# ── Check now, and the daily checks ─────────────────────────────────────────

def ask_messenger(tenant_id=None) -> int:
    """Facebook, for each connected Page: does PhiXtra still have access, and do new enquiries still come here?"""
    import requests
    from portal_facebook_routes import _GRAPH
    app_id = (os.getenv("META_APP_ID") or "").strip()

    def one_messenger(p):
        if not tenant_id and not _due(p["tenant_id"], "messenger", p["page_id"]):
            return False
        name = p["page_name"] or "Your Facebook Page"
        try:
            r = requests.get(f"{_GRAPH}/{p['page_id']}/subscribed_apps", params={"fields": "id,subscribed_fields"},
                             headers={"Authorization": f"Bearer {p['access_token']}"}, timeout=12)
            j = r.json() if r.content else {}
            err = j.get("error") or {}
            mine = [d for d in j.get("data") or [] if (not app_id or str(d.get("id")) == app_id)
                    and "messages" in (d.get("subscribed_fields") or ["messages"])]      # another app on the Page doesn't count
            if r.status_code == 200 and mine:
                save_check(p["tenant_id"], "messenger", p["page_id"])
            elif r.status_code == 200:
                save_check(p["tenant_id"], "messenger", p["page_id"], f"{name}: Facebook no longer sends new enquiries to PhiXtra.", True)
            elif err.get("code") in (190, 10, 200, 100):
                save_check(p["tenant_id"], "messenger", p["page_id"], f"{name}: Facebook no longer accepts the sign-in.", True)
            else:
                save_check(p["tenant_id"], "messenger", p["page_id"], f"{name}: Facebook didn’t answer. PhiXtra is trying again.")
        except requests.RequestException:
            save_check(p["tenant_id"], "messenger", p["page_id"], f"{name}: Facebook didn’t answer. PhiXtra is trying again.")
        return True
    return _each(_rows("SELECT tenant_id, page_id, page_name, access_token FROM fb_pages WHERE active" + (" AND tenant_id=%s" if tenant_id else ""),
                   (int(tenant_id),) if tenant_id else ()), one_messenger)


def ask_woo(tenant_id=None) -> int:
    """The store's own list of the plugin's addresses: there when the plugin is on. Read only, nothing is sent."""
    import requests
    import woo_orders as WO
    WO.ensure_tables()

    def one_woo(s):
        if not tenant_id and ((_mins(s["last_seen"]) or 0) < 20 * 60 or not _due(s["tenant_id"], "woo")):
            return False
        try:
            if not WO._safe_route(s["route"]):
                raise ValueError("address")
            r = requests.get(s["route"].replace("/create-order", ""), timeout=15, allow_redirects=False,
                             headers={"User-Agent": "Mozilla/5.0 (compatible; PhiXtra/1.0)"})
            if r.status_code == 200 and "phixtra/v1" in r.text[:200000].replace("\\/", "/"):
                save_check(s["tenant_id"], "woo")
            elif r.status_code == 404:
                save_check(s["tenant_id"], "woo", "", "Your store answered, but the PhiXtra AI Sales Agent plugin isn’t switched on.")
            else:
                save_check(s["tenant_id"], "woo", "", f"Your store didn’t let PhiXtra check the plugin (answer {r.status_code}).")
        except (requests.RequestException, ValueError):
            save_check(s["tenant_id"], "woo", "", "Your store didn’t answer.")
        return True
    return _each(_rows("SELECT tenant_id, route, last_seen FROM woo_shops" + (" WHERE tenant_id=%s" if tenant_id else ""), (int(tenant_id),) if tenant_id else ()), one_woo)


def ask_chatbox(tenant_id=None) -> int:
    """Not seen by a visitor for a day: PhiXtra looks at the home page. Shopify tells us itself."""
    from portal_routes import _chatbox_on_site

    def one_chatbox(t):
        if not tenant_id:
            c = _checks(t["id"], "chatbox").get("") or {}
            if (c.get("ok_at") and _mins(c["ok_at"]) < DAY) or not _due(t["id"], "chatbox"):
                return False
        found, why = _chatbox_on_site(t["domain"])
        save_check(t["id"], "chatbox", "", None if found else f"{t['domain']}: {why}")
        return True
    return _each(_rows("""SELECT t.id, t.domain FROM tenants t WHERE t.chatbox_seen_at IS NOT NULL AND COALESCE(t.domain,'') <> ''
                         AND t.status IN ('active','pending') AND NOT EXISTS (SELECT 1 FROM shopify_shops s WHERE s.tenant_id=t.id AND s.uninstalled_at IS NULL)"""
                   + (" AND t.id=%s" if tenant_id else ""), (int(tenant_id),) if tenant_id else ()), one_chatbox)


def ask_buffer(tenant_id=None) -> int:
    import buffer_accounts as BA

    def one_buffer(a):
        if not tenant_id and ((a["last_checked_at"] and _mins(a["last_checked_at"]) < 20 * 60) or not _due(a["tenant_id"], "buffer")):
            return False
        try:
            BA.refresh_channels(a["owner_key"])
            save_check(a["tenant_id"], "buffer")
        except Exception as e:
            print(f"⚠️ conn_status buffer {a['tenant_id']}:", e)
            save_check(a["tenant_id"], "buffer", "", "Buffer didn’t answer. PhiXtra is trying again.")
        return True
    return _each(_rows("SELECT owner_key, tenant_id, last_checked_at FROM buffer_accounts WHERE tenant_id IS NOT NULL AND status='ok'"
                   + (" AND tenant_id=%s" if tenant_id else ""), (int(tenant_id),) if tenant_id else ()), one_buffer)


def _each(rows, one) -> int:
    """One business that can't be checked never stops the others."""
    n = 0
    for r in rows:
        try:
            n += 1 if one(r) else 0
        except Exception as e:
            print(f"⚠️ conn_status {one.__name__} {r.get('tenant_id') or r.get('id')}:", e)
    return n


def _due(tenant_id, kind, ref="") -> bool:
    """Once a day; after a problem, every two hours."""
    c = _checks(tenant_id, kind).get(str(ref))
    return not c or not c["checked_at"] or _mins(c["checked_at"]) >= (120 if c["error"] else 20 * 60)


def _loop():
    time.sleep(90)
    while True:
        lock = None
        try:
            ensure_tables()
            lock = get_db_connection()
            lock.autocommit = True
            lc = lock.cursor()
            lc.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_LOOP,))
            if lc.fetchone()[0]:
                try:
                    for f in (ask_messenger, ask_woo, ask_buffer, ask_chatbox):
                        try:
                            f()
                        except Exception as e:
                            print(f"⚠️ conn_status {f.__name__}:", e)
                finally:
                    lc.execute("SELECT pg_advisory_unlock(%s)", (LOCK_LOOP,))
        except Exception as e:
            print("⚠️ conn_status loop:", e)
        finally:
            if lock:
                try:
                    lock.close()
                except Exception:
                    pass
        time.sleep(LOOP_SECONDS)


def start():
    if not getattr(threading, "_phixtra_conn_status_started", False):
        threading._phixtra_conn_status_started = True  # type: ignore[attr-defined]
        threading.Thread(target=_loop, daemon=True).start()


def _checked(key, kind, work):
    """Check now: the page's own permission, one check every 20 seconds, then back to the status."""
    from portal_routes import _customer_id, _get_customer, _require_login, _require_team_permission
    r = _require_login() or _require_team_permission(key)
    if r:
        return r
    tid = int(_get_customer(_customer_id())["tenant_id"])
    if not view(tid, kind):                                # not connected (any more)
        return redirect(url_for(KINDS[kind][0]))
    back = redirect(url_for(KINDS[kind][0], **({"status": 1} if KINDS[kind][6] and not request.form.get("on_page") else {})))
    last = session.get("conn_status_at") or {}
    if time.time() - float(last.get(kind) or 0) < 20:
        flash("Checked just now.", "success")
        return back
    session["conn_status_at"] = dict(last, **{kind: time.time()})
    try:
        problem = work(tid)
        if not problem:                                    # never "working" above a page that says it isn't
            v = view(tid, kind)
            problem = v["title"] + "." if v and v["problem"] else ""
    except Exception as e:
        print(f"⚠️ conn_status check {kind} {tid}:", e)
        problem = "The check didn’t finish. Please try again in a minute."
    flash(problem or "Checked just now. Everything is working.", "warning" if problem else "success")
    return back


def _said(kind, ask):
    def work(tid):
        if not ask(tid):
            return "PhiXtra couldn’t check this. " + ("Add your website address in Store Information first." if kind == "chatbox" else "Please try again in a minute.")
        errs = [c["error"] for c in _checks(tid, kind).values() if c["error"]]
        return " ".join(errs)
    return work


@conn_status_bp.route("/connection-status/whatsapp/check", methods=["POST"])
@team_feature("wa.connect_view")
def check_whatsapp():
    def work(tid):
        import wa_health as WH
        if not WH.check_all(tid, "check now"):
            return "This number can’t be checked with Meta."
        v = view(tid, "whatsapp")
        return v["title"] + "." if v and v["problem"] else ""
    return _checked("wa.connect_view", "whatsapp", work)


@conn_status_bp.route("/connection-status/email/check", methods=["POST"])
@team_feature("channels.email_view")
def check_email():
    def work(tid):
        import email_channel as E
        return " ".join(r.get("error") or "" for r in [E.check(c["id"]) for c in E.channels(tid) if c["status"] == "active"] if not r.get("ok")).strip()
    return _checked("channels.email_view", "email", work)


@conn_status_bp.route("/connection-status/messenger/check", methods=["POST"])
@team_feature("channels.connect_messenger")
def check_messenger():
    return _checked("channels.connect_messenger", "messenger", _said("messenger", ask_messenger))


@conn_status_bp.route("/connection-status/website-chat-box/check", methods=["POST"])
@team_feature("store.info")
def check_chatbox():
    return _checked("store.info", "chatbox", _said("chatbox", ask_chatbox))


@conn_status_bp.route("/connection-status/woocommerce/check", methods=["POST"])
@team_feature("ecom.woo_sync_view")
def check_woo():
    return _checked("ecom.woo_sync_view", "woo", _said("woo", ask_woo))


@conn_status_bp.route("/connection-status/payments/check", methods=["POST"])
@team_feature("billing.payment_gateways_view")
def check_payments():
    def work(tid):
        import requests
        from portal_routes import _decrypt_key
        r = _rows("SELECT secret_key_enc FROM payment_gateways WHERE tenant_id=%s AND gateway='flutterwave' AND is_active", (tid,))
        if not r:
            return "Flutterwave isn’t connected."
        a = requests.get("https://api.flutterwave.com/v3/balances", headers={"Authorization": f"Bearer {_decrypt_key(r[0]['secret_key_enc'])}"}, timeout=12)
        return "" if a.status_code == 200 else ("Flutterwave no longer accepts your saved key. Paste a new one below." if a.status_code in (401, 403)
                                                else "Flutterwave didn’t answer. Please try again in a minute.")
    return _checked("billing.payment_gateways_view", "payments", work)
