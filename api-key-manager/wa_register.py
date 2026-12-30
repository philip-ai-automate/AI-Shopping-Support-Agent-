"""
wa_register.py: switches a newly connected WhatsApp number on with Meta (30 Dec 2026).
Approved mock-up: https://claude.ai/artifact/24r6UUWR9HdsTmK8LsDfEf

After a business connects a number, Meta keeps it "PENDING" until PhiXtra registers it:
POST /{phone_number_id}/register with a 6-digit PIN (the number's two-step verification PIN).
  start()   after connecting: shows "Switching your number on" and registers it in the background
  switch_on the button / PIN box on Channels › WhatsApp
  tick()    every minute (wa_health.tick): tries again when Meta didn't answer
Numbers kept on the WhatsApp Business phone app are never registered here, nor numbers already on.
The PIN is stored encrypted. Meta allows 10 tries per number in 72 hours; MAX_TRIES stays below that.
wa_health.check() reads row() to say what a number that is not on yet needs.
"""
import json
import re
import secrets
import threading
from datetime import datetime, timedelta, timezone

import requests
from flask import Blueprint, flash, jsonify, redirect, request, url_for

import data_crypto
import wa_health as WH
from db import insert_audit_log
from feature_access import team_feature

wa_register_bp = Blueprint("wa_register", __name__)

WINDOW = timedelta(hours=72)
MAX_TRIES = 8
RETRY_MIN = (2, 10, 60, 360, 1440)          # minutes to the next try by itself
PIN_CODES = {133005, 131031}
PIN_LIMIT_CODES = {133008, 133009}
_ready = False


def _now():
    return datetime.now(timezone.utc)


def ensure_tables():
    global _ready
    if _ready:
        return
    conn, cur = WH._db()
    try:
        cur.execute("SET lock_timeout = '3s'")
        cur.execute("""CREATE TABLE IF NOT EXISTS wa_number_register (
            phone_number_id VARCHAR(40) PRIMARY KEY,
            tenant_id INTEGER NOT NULL,
            state VARCHAR(10) NOT NULL DEFAULT 'going',
            note VARCHAR(20),
            pin_enc TEXT,
            tries JSONB NOT NULL DEFAULT '[]'::jsonb,
            next_try TIMESTAMPTZ,
            busy_at TIMESTAMPTZ,
            last_error TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        conn.commit()
        _ready = True
    finally:
        cur.close(); conn.close()


def row(phone_number_id):
    ensure_tables()
    conn, cur = WH._db()
    try:
        cur.execute("SELECT * FROM wa_number_register WHERE phone_number_id=%s", (phone_number_id,))
        return cur.fetchone()
    finally:
        cur.close(); conn.close()


def _set(pid, **kw):
    conn, cur = WH._db()
    try:
        cur.execute("UPDATE wa_number_register SET updated_at=NOW(), " + ", ".join(f"{k}=%s" for k in kw)
                    + " WHERE phone_number_id=%s", (*kw.values(), pid))
        conn.commit()
    finally:
        cur.close(); conn.close()


def _recent(tries) -> list:
    return sorted(t for t in (datetime.fromisoformat(x) for x in tries or []) if t > _now() - WINDOW)


def health_kind(phone_number_id) -> tuple:
    """(wa_health kind, Meta's words) for a number Meta says is not on yet."""
    r = row(phone_number_id)
    if not r:
        return "reg_start", ""
    if r["state"] == "done":                # Meta needs a moment after it says yes; later it was switched off again
        return ("reg_going" if r["updated_at"] > _now() - timedelta(minutes=10) else "reg_start"), ""
    return {"pin": "reg_pin", "used": "reg_used", "wait": "reg_wait"}.get(r["state"], "reg_going"), r["last_error"] or ""


def _number(tenant_id, pid):
    return next((n for n in WH.numbers(int(tenant_id)) if n["phone_number_id"] == str(pid)), None)


def _show(n, kind, words=""):
    """The screens show this step now, without asking Meta."""
    WH.check_and_save(n, "switching the number on", {"kind": kind, "details": {"access": True}, "meta_words": words})


def _begin(n):
    ensure_tables()
    conn, cur = WH._db()
    try:
        cur.execute("""INSERT INTO wa_number_register (phone_number_id, tenant_id) VALUES (%s,%s)
                       ON CONFLICT (phone_number_id) DO UPDATE SET state='going', note=NULL, next_try=NULL, updated_at=NOW(),
                         pin_enc=CASE WHEN wa_number_register.tenant_id=EXCLUDED.tenant_id THEN wa_number_register.pin_enc END,
                         tenant_id=EXCLUDED.tenant_id""", (n["phone_number_id"], n["tenant_id"]))
        conn.commit()
    finally:
        cur.close(); conn.close()


def _is_on(n):
    """True: already on, or kept on the phone app. False: not on. None: Meta didn't answer."""
    ph = WH._get(n["phone_number_id"], n["access_token"], "status,platform_type,is_on_biz_app")
    if "error" in ph:
        return None
    return bool(ph.get("is_on_biz_app") or (ph.get("status") or "").upper() not in ("PENDING", ""))


def _go(n, pin=None):
    threading.Thread(target=_safe, args=(n, pin), daemon=True).start()


def _safe(n, pin=None):
    try:
        run(n, pin)
    except Exception as e:
        print(f"⚠️ wa_register {n['tenant_id']} {n['phone_number_id']}:", e)
        try:
            _set(n["phone_number_id"], state="wait", busy_at=None, next_try=_now() + timedelta(minutes=10))
        except Exception as e2:
            print("⚠️ wa_register save:", e2)


def start(tenant_id, phone_number_id) -> bool:
    """Right after connecting. True when the number is being switched on now. Never raises."""
    try:
        n = _number(tenant_id, phone_number_id)
        if not n or _is_on(n):
            return False
        _begin(n)
        _show(n, "reg_going")
        _go(n)
        return True
    except Exception as e:
        print(f"⚠️ wa_register start {tenant_id} {phone_number_id}:", e)
        return False


def _claim(pid) -> dict | None:
    conn, cur = WH._db()
    try:
        cur.execute("""UPDATE wa_number_register SET busy_at=NOW(), updated_at=NOW() WHERE phone_number_id=%s
                         AND (busy_at IS NULL OR busy_at < NOW() - INTERVAL '3 minutes') RETURNING *""", (pid,))
        r = cur.fetchone()
        conn.commit()
        return r
    finally:
        cur.close(); conn.close()


def run(n, pin=None):
    """One try. pin = typed by the business; without it PhiXtra uses the stored one or makes one."""
    pid = n["phone_number_id"]
    r = _claim(pid)
    if not r:
        return
    if _is_on(n):
        _set(pid, state="done", note=None, busy_at=None, next_try=None, last_error=None)
        WH.check_and_save(n, "switching the number on")
        return
    tries = _recent(r["tries"])
    if len(tries) >= MAX_TRIES:
        keep = r["state"] if r["state"] in ("pin", "used") else "wait"
        _set(pid, state=keep, busy_at=None, next_try=(tries[0] + WINDOW + timedelta(minutes=5)) if keep == "wait" else None)
        _show(n, health_kind(pid)[0], r["last_error"] or "")
        return
    use = pin or data_crypto.dec(r["pin_enc"] or "") or f"{secrets.randbelow(900000) + 100000}"
    tries.append(_now())
    # Saved before asking: if Meta says yes and the answer is lost, the PIN is still known.
    _set(pid, tries=json.dumps([t.isoformat() for t in tries]), **({} if pin else {"pin_enc": data_crypto.enc(use)}))
    try:
        resp = requests.post(f"{WH.GRAPH}/{pid}/register", headers={"Authorization": f"Bearer {n['access_token']}"},
                             json={"messaging_product": "whatsapp", "pin": use}, timeout=40)
        d = resp.json()
        d = d if isinstance(d, dict) else {}
    except Exception as e:
        d = {"error": {"code": -1, "message": type(e).__name__}}
    if d.get("success"):
        _set(pid, state="done", note=None, busy_at=None, next_try=None, last_error=None, pin_enc=data_crypto.enc(use))
        print(f"✅ wa_register {n['tenant_id']} {pid}: switched on")
        insert_audit_log(action="wa_number_switched_on", tenant_id=n["tenant_id"], details={"phone_number_id": pid})
        WH.check_and_save(n, "switching the number on")
        return
    state, note, after, words = _read_error(d.get("error") or {}, bool(pin), len(tries))
    kw = {"state": state, "note": note, "busy_at": None, "last_error": words[:300],
          "next_try": _now() + timedelta(minutes=after) if after else None}
    if state == "wait" and pin:
        kw["pin_enc"] = data_crypto.enc(use)              # the next try uses the PIN they typed
    if state == "pin" and not pin:
        kw["pin_enc"] = None                              # Meta refused ours: the number has its own PIN
    _set(pid, **kw)
    print(f"⚠️ wa_register {n['tenant_id']} {pid}: {state} {words[:200]}")
    _show(n, health_kind(pid)[0], words[:300])


def _read_error(e: dict, typed: bool, n_tries: int) -> tuple:
    """(state, note, minutes to the next try by itself, Meta's words)"""
    code, sub = e.get("code"), e.get("error_subcode")
    words = e.get("error_user_msg") or (e.get("error_data") or {}).get("details") or e.get("message") or ""
    low = f"{e.get('message') or ''} {words}".lower()
    if sub == 2388001 or "existing whatsapp account" in low:
        return "used", None, 0, words
    if code in PIN_LIMIT_CODES:
        return "pin", "many", 0, words
    if code == 133005 or (code in PIN_CODES and "pin" in low):
        return "pin", "wrong" if typed else None, 0, words
    after = RETRY_MIN[min(n_tries, len(RETRY_MIN)) - 1]
    return "wait", None, max(after, 1440 if code == 133016 else 6 if code == 133015 else 0), f"{code}: {words}"


def tick():
    """Every minute: numbers whose next try is due, or whose try was cut off (portal restart)."""
    ensure_tables()
    conn, cur = WH._db()
    try:
        cur.execute("""SELECT r.phone_number_id, r.tenant_id, r.state FROM wa_number_register r
                         LEFT JOIN wa_health h ON h.phone_number_id = r.phone_number_id
                        WHERE (r.state='wait' AND r.next_try <= NOW())
                           OR (r.state='going' AND r.updated_at < NOW() - INTERVAL '3 minutes')
                           OR (r.state='done' AND h.kind='reg_going' AND h.checked_at < NOW() - INTERVAL '1 minute')
                        ORDER BY r.updated_at LIMIT 10""")
        due = cur.fetchall() or []
    finally:
        cur.close(); conn.close()
    for r in due:
        n = _number(r["tenant_id"], r["phone_number_id"])
        if n:                                             # disconnected numbers are left alone
            if r["state"] == "done":
                WH.check_and_save(n, "switching the number on")
            else:
                _safe(n)


# ── The WhatsApp page ───────────────────────────────────────────────────────

def _tenant() -> int:
    from portal_routes import _customer_id, _get_customer
    return int(_get_customer(_customer_id())["tenant_id"])


@wa_register_bp.route("/whatsapp/switch-on", methods=["POST"])
@team_feature("wa.connect_manage")
def switch_on():
    from portal_routes import _require_login, _require_team_permission
    r = _require_login() or _require_team_permission("wa.connect_manage")
    if r:
        return r
    back = redirect(url_for("portal.whatsapp_connect") + "#wa-health")
    n = _number(_tenant(), (request.form.get("phone_number_id") or "").strip())
    if not n:
        flash("This number is not connected any more. Connect it again.", "warning")
        return back
    pin = None
    if "pin" in request.form:
        pin = re.sub(r"\s", "", request.form.get("pin") or "")
        if not re.fullmatch(r"[0-9]{6}", pin):
            flash("The PIN has 6 digits. Check it and try again.", "warning")
            return back
    old = row(n["phone_number_id"])
    tries = _recent(old["tries"]) if old else []
    if len(tries) >= MAX_TRIES:
        flash("Meta allows only a few tries for a number. You can try again after "
              f"{WH.uk_day_time(tries[0] + WINDOW)} (UK time).", "warning")
        return back
    if old and old["busy_at"] and old["busy_at"] > _now() - timedelta(minutes=3):
        return back                                       # pressed twice
    _begin(n)
    _show(n, "reg_going")
    _go(n, pin)
    return back


@wa_register_bp.route("/whatsapp/switch-on/state")
@team_feature("wa.connect_view")
def switch_on_state():
    from portal_routes import _require_login, _team_member_has_permission
    if _require_login() or not _team_member_has_permission("wa.connect_view"):
        return jsonify(kind=""), 403
    pid = (request.args.get("id") or "").strip()
    return jsonify(kind=next((h["kind"] for h in WH.for_tenant(_tenant()) if h["phone_number_id"] == pid), ""))
