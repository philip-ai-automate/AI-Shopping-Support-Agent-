"""
google_login.py — Sign up and log in with Google (21 Dec 2026). Routes: google_login_routes.py.

Approved by the owner 21 Dec 2026 (mock-up U3C2VqgSHKDxjag1ah3vDL), Google only
(Microsoft and Apple later):
  · "Sign up with Google" above today's sign-up form, "Log in with Google" on Log in.
    Hidden inside the iPhone and Android apps (Google blocks sign-in in apps' own screens).
  · Google confirms the email, so no email code and no password: a short "Finish your
    sign-up" step (business name, based, website optional, how heard), then the same
    account, trial, welcome email and Dashboard as today's sign-up.
  · An email that already has a PhiXtra login (owner OR team member): a Gmail address
    is connected straight away (Google owns that mailbox; owner 21 Dec); a company
    address is asked for the PhiXtra password once (or an email code when there is
    none). The person is emailed either way. Never "email in use".
  · Team members log in with Google too (decision 21 Dec); role and access unchanged.
  · Settings › Security: Sign-in methods (Google + Password). Admin: Signed up with.

Google Cloud project "PhiXtra" (896643794286), its own web client "PhiXtra sign-up":
GOOGLE_LOGIN_CLIENT_ID / GOOGLE_LOGIN_CLIENT_SECRET; scopes openid email profile only.
Identities are matched by Google's account id (sub), never by email alone.
A Google-only owner's password_hash is NO_PASSWORD ("!google"): bcrypt can never match it,
so no password logs in until the owner sets one (Settings › Security → reset link).

22 Dec 2026: Microsoft too (mock-up Vvjtsb2RAafe7u7cyPvgVd, owner "work and personal
accounts, approved"). Its own Entra app "PhiXtra sign-up" (MS_LOGIN_CLIENT_ID /
MS_LOGIN_CLIENT_SECRET), authority "common" (work, school and personal accounts), scopes
openid email profile. Identity = provider 'microsoft', subject "<tid>:<oid>".
Email used: work/school accounts → preferred_username (the sign-in name, whose domain the
company has had to prove to Microsoft), never the free-text "email" field a company's IT
can set to anything; personal accounts → their Microsoft account email.
An existing PhiXtra email: personal outlook.com / hotmail / live / msn addresses connect
straight away (Microsoft owns the mailbox, like Gmail); other addresses ask the PhiXtra
password once. The same login_identities table and NO_PASSWORD marker for every provider.
"""
import base64
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import psycopg2.extras
import requests

from db import get_db_connection

AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
ISSUERS = ("https://accounts.google.com", "accounts.google.com")
SCOPES = "openid email profile"
NO_PASSWORD = "!google"
TIMEOUT = 20

PROVIDERS = {"google": "Google", "microsoft": "Microsoft"}

MS_BASE = "https://login.microsoftonline.com/common/oauth2/v2.0"
MS_CONSUMER_TENANT = "9188040d-6c67-4c5b-b112-36a304b66dad"   # personal Microsoft accounts
MS_MAILBOX_DOMAINS = ("outlook.com", "hotmail.com", "live.com", "msn.com", "passport.com",
                      "outlook.co.uk", "hotmail.co.uk", "live.co.uk")


class GLError(Exception):
    pass


def client_id() -> str:
    return os.getenv("GOOGLE_LOGIN_CLIENT_ID", "").strip()


def _secret() -> str:
    return os.getenv("GOOGLE_LOGIN_CLIENT_SECRET", "").strip()


def ms_client_id() -> str:
    return os.getenv("MS_LOGIN_CLIENT_ID", "").strip()


def _ms_secret() -> str:
    return os.getenv("MS_LOGIN_CLIENT_SECRET", "").strip()


def configured(provider: str = "google") -> bool:
    if provider == "microsoft":
        return bool(ms_client_id() and _ms_secret())
    return bool(client_id() and _secret())


def redirect_uri(provider: str = "google") -> str:
    base = (os.getenv("PORTAL_BASE_URL") or "https://portal.phixtra.com").rstrip("/")
    return base + ("/login/microsoft/callback" if provider == "microsoft" else "/login/google/callback")


def has_password(pw_hash) -> bool:
    return bool(pw_hash) and str(pw_hash).startswith("$2")


def _db():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


_ready = False


def ensure_tables():
    global _ready
    if _ready:
        return
    conn, cur = _db()
    try:
        cur.execute("SET lock_timeout = '5s'")
        cur.execute("""CREATE TABLE IF NOT EXISTS login_identities (
                           id              SERIAL PRIMARY KEY,
                           provider        VARCHAR(20)  NOT NULL,
                           subject         VARCHAR(255) NOT NULL,
                           email           VARCHAR(255),
                           customer_id     INTEGER,
                           team_member_id  INTEGER,
                           made_account    BOOLEAN NOT NULL DEFAULT FALSE,
                           created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                           last_login_at   TIMESTAMPTZ,
                           UNIQUE (provider, subject))""")
        cur.execute("CREATE INDEX IF NOT EXISTS login_identities_cust ON login_identities (customer_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS login_identities_tm ON login_identities (team_member_id)")
        conn.commit()
        _ready = True
    except Exception as e:
        conn.rollback()
        print("⚠️ login identities table:", e)
    finally:
        cur.close(); conn.close()


# ── Google ──────────────────────────────────────────────────────────────────

def auth_url(state: str, nonce: str, login_hint: str = "") -> str:
    q = {"client_id": client_id(), "redirect_uri": redirect_uri(), "response_type": "code", "scope": SCOPES,
         "state": state, "nonce": nonce, "prompt": "select_account"}
    if login_hint:
        q["login_hint"] = login_hint
    return AUTH + "?" + urlencode(q)


def _claims(id_token: str) -> dict:
    """The ID token came straight from Google's token endpoint over TLS, so its
    payload is trusted as-is (OpenID Connect core 3.1.3.7); its fields are checked."""
    try:
        part = id_token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except Exception:
        raise GLError("Google's answer couldn't be read. Please try again.")


def person_from_code(code: str, nonce: str) -> dict:
    """{sub, email, first, last, name} of the Google account that signed in."""
    try:
        r = requests.post(TOKEN, timeout=TIMEOUT, data={
            "code": code, "client_id": client_id(), "client_secret": _secret(),
            "redirect_uri": redirect_uri(), "grant_type": "authorization_code"})
    except requests.RequestException:
        raise GLError("Google didn't answer. Please try again in a minute.")
    d = r.json() if r.content else {}
    if r.status_code >= 300 or not d.get("id_token"):
        raise GLError("Google sign-in didn't finish. Please try again.")
    c = _claims(d["id_token"])
    now = datetime.now(timezone.utc).timestamp()
    if c.get("iss") not in ISSUERS or c.get("aud") != client_id() or float(c.get("exp") or 0) < now - 60:
        raise GLError("Google sign-in didn't finish. Please try again.")
    if not nonce or c.get("nonce") != nonce:
        raise GLError("That Google sign-in had expired. Please try again.")
    email = (c.get("email") or "").strip().lower()
    if not email or c.get("email_verified") not in (True, "true"):
        raise GLError("Google hasn't confirmed this account's email address, so it can't be used here. "
                      "Please use another Google account, or sign up with your email.")
    first = (c.get("given_name") or "").strip()
    last = (c.get("family_name") or "").strip()
    name = (c.get("name") or f"{first} {last}").strip()
    if not first and name:
        first, _, last = name.partition(" ")
    return {"sub": str(c["sub"]), "email": email, "first": first[:100] or email.split("@")[0][:100],
            "last": last[:100], "name": name[:200], "picture": c.get("picture") or ""}


# ── Microsoft ───────────────────────────────────────────────────────────────

def ms_auth_url(state: str, nonce: str) -> str:
    return MS_BASE + "/authorize?" + urlencode({
        "client_id": ms_client_id(), "redirect_uri": redirect_uri("microsoft"), "response_type": "code",
        "response_mode": "query", "scope": SCOPES, "state": state, "nonce": nonce, "prompt": "select_account"})


def ms_person_from_code(code: str, nonce: str) -> dict:
    """{sub, email, first, last, name, personal} of the Microsoft account that signed in."""
    try:
        r = requests.post(MS_BASE + "/token", timeout=TIMEOUT, data={
            "code": code, "client_id": ms_client_id(), "client_secret": _ms_secret(),
            "redirect_uri": redirect_uri("microsoft"), "grant_type": "authorization_code", "scope": SCOPES})
    except requests.RequestException:
        raise GLError("Microsoft didn't answer. Please try again in a minute.")
    d = r.json() if r.content else {}
    if r.status_code >= 300 or not d.get("id_token"):
        print("⚠️ microsoft sign-in token:", r.status_code, (d.get("error") or ""), (d.get("error_description") or "")[:200])
        raise GLError("Microsoft sign-in didn't finish. Please try again.")
    try:
        c = _claims(d["id_token"])
    except GLError:
        raise GLError("Microsoft's answer couldn't be read. Please try again.")
    now = datetime.now(timezone.utc).timestamp()
    tid, oid = str(c.get("tid") or ""), str(c.get("oid") or "")
    if (not tid or not oid or c.get("aud") != ms_client_id()
            or c.get("iss") != f"https://login.microsoftonline.com/{tid}/v2.0"
            or float(c.get("exp") or 0) < now - 60):
        raise GLError("Microsoft sign-in didn't finish. Please try again.")
    if not nonce or c.get("nonce") != nonce:
        raise GLError("That Microsoft sign-in had expired. Please try again.")
    personal = tid == MS_CONSUMER_TENANT
    raw = (c.get("email") or c.get("preferred_username") or "") if personal else (c.get("preferred_username") or "")
    email = raw.strip().lower()
    if "@" not in email or " " in email:
        raise GLError("Microsoft didn't give an email address for this account, so it can't be used here. "
                      "Please use another account, or sign up with your email.")
    name = (c.get("name") or "").strip()
    first, last = (c.get("given_name") or "").strip(), (c.get("family_name") or "").strip()
    if not first and name:
        first, _, last = name.partition(" ")
    return {"sub": f"{tid}:{oid}", "email": email, "first": first[:100] or email.split("@")[0][:100],
            "last": last.strip()[:100], "name": (name or f"{first} {last}").strip()[:200], "personal": personal}


# ── identities ──────────────────────────────────────────────────────────────

def identity(sub: str, provider: str = "google"):
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM login_identities WHERE provider=%s AND subject=%s", (provider, str(sub)))
        return cur.fetchone()
    finally:
        cur.close(); conn.close()


def identity_for(customer_id=None, team_member_id=None, provider: str = "google"):
    ensure_tables()
    conn, cur = _db()
    try:
        if team_member_id:
            cur.execute("SELECT * FROM login_identities WHERE provider=%s AND team_member_id=%s",
                        (provider, int(team_member_id)))
        else:
            cur.execute("""SELECT * FROM login_identities WHERE provider=%s AND customer_id=%s
                             AND team_member_id IS NULL""", (provider, int(customer_id)))
        return cur.fetchone()
    finally:
        cur.close(); conn.close()


def connect(person: dict, customer_id=None, team_member_id=None, made_account=False, provider: str = "google"):
    """One account per provider per person; a provider account belongs to one person."""
    ensure_tables()
    conn, cur = _db()
    try:
        if team_member_id:
            cur.execute("DELETE FROM login_identities WHERE provider=%s AND team_member_id=%s", (provider, int(team_member_id)))
        else:
            cur.execute("""DELETE FROM login_identities WHERE provider=%s AND customer_id=%s
                             AND team_member_id IS NULL""", (provider, int(customer_id)))
        cur.execute("DELETE FROM login_identities WHERE provider=%s AND subject=%s", (provider, person["sub"]))
        cur.execute("""INSERT INTO login_identities (provider, subject, email, customer_id, team_member_id, made_account,
                              last_login_at) VALUES (%s, %s, %s, %s, %s, %s, NOW())""",
                    (provider, person["sub"], person["email"], None if team_member_id else int(customer_id),
                     int(team_member_id) if team_member_id else None, bool(made_account)))
        conn.commit()
    finally:
        cur.close(); conn.close()


def touch(identity_id: int):
    conn, cur = _db()
    try:
        cur.execute("UPDATE login_identities SET last_login_at=NOW() WHERE id=%s", (int(identity_id),))
        conn.commit()
    finally:
        cur.close(); conn.close()


def remove(customer_id=None, team_member_id=None, provider: str = "google") -> int:
    ensure_tables()
    conn, cur = _db()
    try:
        if team_member_id:
            cur.execute("DELETE FROM login_identities WHERE provider=%s AND team_member_id=%s", (provider, int(team_member_id)))
        else:
            cur.execute("""DELETE FROM login_identities WHERE provider=%s AND customer_id=%s
                             AND team_member_id IS NULL""", (provider, int(customer_id)))
        n = cur.rowcount
        conn.commit()
        return n
    finally:
        cur.close(); conn.close()


def made_with(customer_ids) -> dict:
    """{customer id: 'google' | 'microsoft'} for owners whose account was made with a sign-up button."""
    ids = [int(i) for i in customer_ids if i]
    if not ids:
        return {}
    ensure_tables()
    conn, cur = _db()
    try:
        cur.execute("""SELECT customer_id, provider FROM login_identities WHERE made_account
                         AND customer_id = ANY(%s)""", (ids,))
        return {r["customer_id"]: r["provider"] for r in cur.fetchall()}
    finally:
        cur.close(); conn.close()


def made_with_google(customer_ids) -> set:
    """Owners (customer ids) whose account was made with "Sign up with Google"."""
    return {c for c, p in made_with(customer_ids).items() if p == "google"}


def identities_for(customer_id=None, team_member_id=None) -> dict:
    """{provider: identity row} connected to this owner or team member."""
    ensure_tables()
    conn, cur = _db()
    try:
        if team_member_id:
            cur.execute("SELECT * FROM login_identities WHERE team_member_id=%s", (int(team_member_id),))
        else:
            cur.execute("SELECT * FROM login_identities WHERE customer_id=%s AND team_member_id IS NULL", (int(customer_id),))
        return {r["provider"]: r for r in cur.fetchall()}
    finally:
        cur.close(); conn.close()


# ── who has this email ──────────────────────────────────────────────────────

def login_for_email(email: str):
    """('owner', customers row) or ('staff', team_members row) or (None, None),
    the same order today's Log in uses."""
    conn, cur = _db()
    try:
        cur.execute("SELECT * FROM customers WHERE lower(email)=lower(%s) ORDER BY email_verified DESC, id DESC LIMIT 1",
                    (email,))
        c = cur.fetchone()
        if c:
            return "owner", c
        cur.execute("SELECT * FROM team_members WHERE lower(email)=lower(%s) AND is_active=TRUE ORDER BY id LIMIT 1",
                    (email,))
        tm = cur.fetchone()
        return ("staff", tm) if tm else (None, None)
    finally:
        cur.close(); conn.close()


GOOGLE_MAILBOX_DOMAINS = ("gmail.com", "googlemail.com")


def google_owns_mailbox(email: str) -> bool:
    """Gmail addresses: Google runs the mailbox itself, so its confirmation proves the
    person owns it (21 Dec 2026, owner: no password step for these). Company addresses
    can have a Google account made on them by someone who once had the mailbox."""
    return (email or "").strip().lower().rsplit("@", 1)[-1] in GOOGLE_MAILBOX_DOMAINS


def provider_owns_mailbox(provider: str, person: dict) -> bool:
    """The provider runs this mailbox itself, so its sign-in proves the person owns it:
    Gmail (21 Dec) and personal Microsoft outlook.com / hotmail / live / msn (22 Dec)."""
    email = person.get("email") or ""
    if provider == "microsoft":
        return bool(person.get("personal")) and email.rsplit("@", 1)[-1] in MS_MAILBOX_DOMAINS
    return google_owns_mailbox(email)


def new_code() -> str:
    return f"{secrets.randbelow(1000000):06d}"


def code_expires() -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
