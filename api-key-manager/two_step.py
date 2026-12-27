"""Two-step login for businesses (27 Dec 2026, mock-up 9B45z7J1isaJVJhB83apad).

After the password, a 6-digit code from an authenticator app (TOTP, the same maths as
admin_2fa) or by email, or one of 10 one-time recovery codes. Each person turns it on for
their own login: kind 'owner' = customers.id, kind 'staff' = team_members.id. The owner can
require it for all staff. "Trust this device" skips the code for 30 days in that browser.
Logging in with Google or Microsoft doesn't ask for a code.

Off switch: portal_settings 'two_step_enabled' = 'off' → nobody is asked and the settings
are hidden; nothing saved is lost. No row = on.
"""
import hashlib
import hmac
import json
import secrets
import time

import data_crypto
from admin_2fa import match_step, new_recovery_codes, new_secret, qr_svg  # noqa: F401 (used by the routes)
from db import get_db_connection

TRUST_DAYS = 30
CODE_MIN = 10
CODE_TRIES = 5
PENDING_MIN = 10
MAX_FAILS_ANYWHERE = 20      # wrong codes for one person in 15 minutes, from all places together
SCOPE = "portal2fa"          # login_guard scope
KINDS = ("owner", "staff")

_ready = False


class _db:
    """with _db() as cur: commits, or rolls back on an error; always closes."""
    def __enter__(self):
        global _ready
        self.conn = get_db_connection()
        self.cur = self.conn.cursor()
        if not _ready:
            ensure(self.cur)
            self.conn.commit()
            _ready = True
        return self.cur

    def __exit__(self, et, ev, tb):
        try:
            self.conn.rollback() if et else self.conn.commit()
        finally:
            self.cur.close(); self.conn.close()
        return False


def ensure(cur):
    cur.execute("SELECT pg_advisory_xact_lock(20261227)")   # two workers starting together
    cur.execute("""CREATE TABLE IF NOT EXISTS two_step_logins (
                       kind VARCHAR(5) NOT NULL,
                       person_id INTEGER NOT NULL,
                       tenant_id INTEGER NOT NULL,
                       method VARCHAR(5) NOT NULL,
                       app_secret TEXT,
                       last_step BIGINT,
                       recovery_codes JSONB NOT NULL DEFAULT '[]',
                       turned_on_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                       PRIMARY KEY (kind, person_id))""")
    cur.execute("""CREATE TABLE IF NOT EXISTS two_step_codes (
                       kind VARCHAR(5) NOT NULL,
                       person_id INTEGER NOT NULL,
                       tenant_id INTEGER NOT NULL,
                       code_hash VARCHAR(64) NOT NULL,
                       sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                       expires_at TIMESTAMPTZ NOT NULL,
                       tries INTEGER NOT NULL DEFAULT 0,
                       PRIMARY KEY (kind, person_id))""")
    cur.execute("""CREATE TABLE IF NOT EXISTS two_step_trusted (
                       id BIGSERIAL PRIMARY KEY,
                       kind VARCHAR(5) NOT NULL,
                       person_id INTEGER NOT NULL,
                       tenant_id INTEGER NOT NULL,
                       token_hash VARCHAR(64) NOT NULL UNIQUE,
                       created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                       expires_at TIMESTAMPTZ NOT NULL)""")
    cur.execute("CREATE INDEX IF NOT EXISTS two_step_trusted_person ON two_step_trusted (kind, person_id)")
    cur.execute("""CREATE TABLE IF NOT EXISTS two_step_rules (
                       tenant_id INTEGER PRIMARY KEY,
                       staff_required BOOLEAN NOT NULL DEFAULT FALSE,
                       changed_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")


def _sha(s) -> str:
    return hashlib.sha256(str(s or "").encode()).hexdigest()


def _enabled(cur) -> bool:
    cur.execute("SELECT setting_value FROM portal_settings WHERE setting_key='two_step_enabled' LIMIT 1")
    r = cur.fetchone()
    return not (r and (r[0] or "").strip().lower() == "off")


def enabled() -> bool:
    with _db() as cur:
        return _enabled(cur)


# ── one person ──────────────────────────────────────────────────────────────

def get(kind: str, pid: int) -> dict:
    """{} when two-step login is off for this person."""
    with _db() as cur:
        return _get(cur, kind, pid)


def card(kind, pid):
    """What the Settings card shows, in one database connection. None = hidden (off switch)."""
    with _db() as cur:
        if not _enabled(cur):
            return None
        st = _get(cur, kind, pid)
        must = False
        if kind == "staff":
            cur.execute("""SELECT r.staff_required FROM two_step_rules r JOIN team_members m ON m.tenant_id=r.tenant_id
                            WHERE m.id=%s""", (int(pid),))
            must = bool((cur.fetchone() or (False,))[0])
    return {"on": bool(st), **st, "required": must}


def _get(cur, kind, pid) -> dict:
    cur.execute("""SELECT l.method, l.app_secret, l.last_step, l.recovery_codes, l.turned_on_at,
                          (SELECT COUNT(*) FROM two_step_trusted t WHERE t.kind=l.kind
                              AND t.person_id=l.person_id AND t.expires_at > NOW())
                     FROM two_step_logins l WHERE l.kind=%s AND l.person_id=%s""", (kind, int(pid)))
    r = cur.fetchone()
    if not r:
        return {}
    codes = r[3] if isinstance(r[3], list) else json.loads(r[3] or "[]")
    return {"method": r[0], "app_secret": r[1], "last_step": r[2], "codes_left": len(codes),
            "since": r[4], "trusted": int(r[5])}


def turn_on(kind, pid, tenant_id, method, secret=None, step=None) -> list:
    """Turn on, or change where the codes come from. Returns the 10 new recovery codes (shown once).
    Trusted devices are forgotten: a change often means a lost phone."""
    if kind not in KINDS or method not in ("app", "email") or (method == "app" and not secret):
        raise ValueError("two_step.turn_on")
    plain, hashed = new_recovery_codes()
    with _db() as cur:
        cur.execute("""INSERT INTO two_step_logins (kind, person_id, tenant_id, method, app_secret, last_step, recovery_codes)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (kind, person_id) DO UPDATE SET tenant_id=EXCLUDED.tenant_id,
                              method=EXCLUDED.method, app_secret=EXCLUDED.app_secret, last_step=EXCLUDED.last_step,
                              recovery_codes=EXCLUDED.recovery_codes, turned_on_at=NOW()""",
                    (kind, int(pid), int(tenant_id), method, data_crypto.enc(secret) if method == "app" else None,
                     step, json.dumps(hashed)))
        cur.execute("DELETE FROM two_step_trusted WHERE kind=%s AND person_id=%s", (kind, int(pid)))
    return plain


def turn_off(kind, pid) -> bool:
    """Also the owner's / PhiXtra's 'Reset two-step login'. True if it was on."""
    with _db() as cur:
        cur.execute("DELETE FROM two_step_logins WHERE kind=%s AND person_id=%s", (kind, int(pid)))
        was = cur.rowcount > 0
        cur.execute("DELETE FROM two_step_trusted WHERE kind=%s AND person_id=%s", (kind, int(pid)))
        cur.execute("DELETE FROM two_step_codes WHERE kind=%s AND person_id=%s", (kind, int(pid)))
    return was


def renew_recovery_codes(kind, pid) -> list:
    plain, hashed = new_recovery_codes()
    with _db() as cur:
        cur.execute("UPDATE two_step_logins SET recovery_codes=%s WHERE kind=%s AND person_id=%s",
                    (json.dumps(hashed), kind, int(pid)))
    return plain


# ── checking codes (each works once, also when two requests arrive together) ─

def check_app_code(kind, pid, code) -> bool:
    st = get(kind, pid)
    step = match_step(data_crypto.dec(st["app_secret"]), code) if st.get("app_secret") else None
    if step is None:
        return False
    with _db() as cur:
        cur.execute("""UPDATE two_step_logins SET last_step=%s WHERE kind=%s AND person_id=%s
                          AND COALESCE(last_step, 0) < %s""", (step, kind, int(pid), step))
        return cur.rowcount == 1


def check_recovery_code(kind, pid, code) -> bool:
    c = "".join(ch for ch in (code or "").upper() if ch.isalnum())
    if len(c) != 8:
        return False
    h = _sha(c[:4] + "-" + c[4:])
    with _db() as cur:
        cur.execute("""UPDATE two_step_logins SET recovery_codes = recovery_codes - %s::text
                        WHERE kind=%s AND person_id=%s AND jsonb_exists(recovery_codes, %s)""", (h, kind, int(pid), h))
        return cur.rowcount == 1


def _code_hash(kind, pid, code) -> str:
    return _sha(f"{kind}:{int(pid)}:{code}")


def check_email_code(kind, pid, code) -> bool:
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    if len(code) != 6:
        return False
    with _db() as cur:
        cur.execute("""UPDATE two_step_codes SET tries=tries+1 WHERE kind=%s AND person_id=%s
                          AND expires_at > NOW() AND tries < %s RETURNING code_hash""", (kind, int(pid), CODE_TRIES))
        r = cur.fetchone()
        if not r or not hmac.compare_digest(r[0], _code_hash(kind, pid, code)):
            return False
        cur.execute("DELETE FROM two_step_codes WHERE kind=%s AND person_id=%s", (kind, int(pid)))
        return cur.rowcount == 1


def send_email_code(kind, pid, tenant_id, email, first="", logging_in=True):
    """(ok, message). One code at a time, at most one email a minute."""
    code = f"{secrets.randbelow(1000000):06d}"
    with _db() as cur:
        cur.execute("""INSERT INTO two_step_codes (kind, person_id, tenant_id, code_hash, expires_at)
                       VALUES (%s,%s,%s,%s, NOW() + make_interval(mins => %s))
                       ON CONFLICT (kind, person_id) DO UPDATE SET code_hash=EXCLUDED.code_hash, sent_at=NOW(),
                              expires_at=EXCLUDED.expires_at, tries=0
                        WHERE two_step_codes.sent_at < NOW() - INTERVAL '60 seconds'""",
                    (kind, int(pid), int(tenant_id), _code_hash(kind, pid, code), CODE_MIN))
        fresh = cur.rowcount == 1
    if not fresh:
        return True, "We've just sent you a code. Please wait a minute before asking for another."
    import html as _h
    from portal_routes import _PORTAL_BASE_URL
    from portal_utils import send_email
    what = "login code" if logging_in else "code"
    if kind == "owner":
        tail = "Change it now." if logging_in else "Change your password now."
        button = (f'<p style="margin:0 0 6px"><a href="{_PORTAL_BASE_URL}/forgot" style="background:#ffffff;color:#0B1D40;'
                  'border:1px solid #CDD5E1;padding:10px 16px;border-radius:9px;text-decoration:none;display:inline-block;'
                  'font-weight:700;font-size:14px">Change password</a></p>')
    else:
        tail, button = "Ask whoever manages your team to reset your password.", ""
    warn = (f"If you didn't try to log in, someone may know your password. {tail}" if logging_in
            else f"If you didn't ask for this code, someone may be using your login. {tail}")
    ok = send_email(email, f"Your PhiXtra {what}",
                    f"""<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#F6F8FB"><tr><td align="center" style="padding:24px 12px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;background:#ffffff;border:1px solid #CFD8E5;font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.6;color:#1B2536">
<tr><td bgcolor="#0B1D40" style="background:#0B1D40;background-image:linear-gradient(100deg,#0B1D40,#1F4FD1);padding:20px 28px"><table role="presentation" cellpadding="0" cellspacing="0"><tr><td bgcolor="#ffffff" style="background:#ffffff;border-radius:9px;padding:9px 14px"><img src="{_PORTAL_BASE_URL}/static/portal/phixtra-logo-trim.png" alt="PhiXtra" width="92" height="22" style="display:block;height:22px;width:92px;border:0;font-weight:700;color:#0B1D40"></td></tr></table></td></tr>
<tr><td style="padding:28px 28px 22px"><p style="margin:0 0 14px">Hi {_h.escape(first or 'there')},</p>
<p style="margin:0 0 16px">{'Use this code to finish logging in to PhiXtra.' if logging_in else 'Use this code to confirm it’s you.'}</p>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td align="center" bgcolor="#EDF3FF" style="background:#EDF3FF;border:1px solid #C6D7FB;border-radius:10px;padding:18px"><div style="font:700 34px/1.2 Menlo,Consolas,'Courier New',monospace;letter-spacing:7px;color:#1F4FD1">{code[:3]} {code[3:]}</div><div style="font-size:13px;color:#566176;padding-top:4px">Works for {CODE_MIN} minutes</div></td></tr></table>
<div style="border-top:1px solid #CFD8E5;margin:20px 0 16px;font-size:0;line-height:0">&nbsp;</div>
<p style="margin:0 0 14px">{warn}</p>{button}</td></tr>
<tr><td bgcolor="#F0F5FF" style="background:#F0F5FF;border-top:1px solid #CFD8E5;padding:14px 28px;font-size:13px;color:#566176">PhiXtra &middot; support@phixtra.com</td></tr></table></td></tr></table>""",
                    text_body=f"Your PhiXtra {what} is {code}. It works for {CODE_MIN} minutes. {warn}")
    if not ok:
        with _db() as cur:                      # let them try again straight away
            cur.execute("DELETE FROM two_step_codes WHERE kind=%s AND person_id=%s", (kind, int(pid)))
        return False, "The email could not be sent. Please try again."
    return True, f"We emailed a 6-digit code to {email}. It works for {CODE_MIN} minutes."


def too_many_wrong(ident) -> bool:
    """The usual 5-wrong pause for one place, plus a limit for all places together."""
    import login_guard
    if login_guard.paused(SCOPE, ident):
        return True
    with _db() as cur:
        cur.execute("""SELECT COUNT(*) FROM login_failures WHERE scope=%s AND ident=%s
                          AND at > NOW() - INTERVAL '15 minutes'""", (SCOPE, ident))
        return cur.fetchone()[0] >= MAX_FAILS_ANYWHERE


# ── trusted devices ─────────────────────────────────────────────────────────

def cookie_name(kind, pid) -> str:
    """One cookie per person, so people sharing a computer don't undo each other's."""
    return f"phx_trust_{kind[0]}{int(pid)}"


def trust(kind, pid, tenant_id) -> str:
    token = secrets.token_urlsafe(32)
    with _db() as cur:
        cur.execute("""INSERT INTO two_step_trusted (kind, person_id, tenant_id, token_hash, expires_at)
                       VALUES (%s,%s,%s,%s, NOW() + make_interval(days => %s))""",
                    (kind, int(pid), int(tenant_id), _sha(token), TRUST_DAYS))
        cur.execute("DELETE FROM two_step_trusted WHERE expires_at < NOW()")
    return token


def is_trusted(kind, pid, token) -> bool:
    if not token:
        return False
    with _db() as cur:
        cur.execute("""SELECT 1 FROM two_step_trusted WHERE kind=%s AND person_id=%s AND token_hash=%s
                          AND expires_at > NOW()""", (kind, int(pid), _sha(token)))
        return cur.fetchone() is not None


def forget_devices(kind, pid):
    with _db() as cur:
        cur.execute("DELETE FROM two_step_trusted WHERE kind=%s AND person_id=%s", (kind, int(pid)))


# ── the whole team ──────────────────────────────────────────────────────────

def staff_required(tenant_id) -> bool:
    with _db() as cur:
        cur.execute("SELECT staff_required FROM two_step_rules WHERE tenant_id=%s", (int(tenant_id),))
        r = cur.fetchone()
    return bool(r and r[0])


def set_staff_required(tenant_id, on: bool):
    with _db() as cur:
        cur.execute("""INSERT INTO two_step_rules (tenant_id, staff_required) VALUES (%s,%s)
                       ON CONFLICT (tenant_id) DO UPDATE SET staff_required=EXCLUDED.staff_required, changed_at=NOW()""",
                    (int(tenant_id), bool(on)))


def team_state(tenant_id) -> dict:
    """{'required': bool, 'on': {('staff', 5), ('owner', 9), …}} for the Team page. None = off switch."""
    with _db() as cur:
        if not _enabled(cur):
            return None
        cur.execute("SELECT staff_required FROM two_step_rules WHERE tenant_id=%s", (int(tenant_id),))
        must = bool((cur.fetchone() or (False,))[0])
        cur.execute("SELECT kind, person_id FROM two_step_logins WHERE tenant_id=%s", (int(tenant_id),))
        on = {(k, i) for k, i in cur.fetchall()}
    return {"required": must, "on": on}


def fresh(p, minutes=PENDING_MIN) -> bool:
    try:
        return bool(p) and 0 <= time.time() - float(p.get("at", 0)) < minutes * 60
    except Exception:
        return False
