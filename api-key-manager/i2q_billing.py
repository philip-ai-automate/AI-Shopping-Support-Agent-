"""
i2q_billing.py — Image to Quotation allowance and extras (approved 14 Dec 2026).

* Every paid plan includes a monthly number of Image to Quotation enquiries
  (plans.i2q_allowance: Starter 20, Growth 60, Scale 150; older plans get
  their tier's number). Free has none. Editable in Admin › Plans.
* One enquiry counts when your AI Agent drafts the quotation from a set of
  photos (photo_enquiries.counted_at). Included ones reset on the 1st of the
  month and don't carry over.
* Above the allowance each enquiry uses one prepaid extra (tenants.extra_i2q,
  bought in packs on Buy Credits; price per extra in billing_extras
  'i2q_extra': £0.80 / $1.00 / ₦1,000). Extras never expire.
* When the allowance and extras are all used, your AI Agent keeps replying on
  every channel; only photo reading stops: a NEW set of photos goes to the
  team unread (photo_enquiries.unread_quota) and the customer gets the
  approved wording. A set already in progress always finishes.
* Owner alerts (email + app, never WhatsApp): 75 / 85 / 90 % of the
  allowance, 100 % when everything is used, and at most one reminder a day
  while photos go unread.
* Not yet: extras on the Shopify bill (Shopify-billed businesses use packs
  only when they can pay outside Shopify; to build with the Shopify app).
"""
import os
import threading
import time
from datetime import date, datetime, timezone

import psycopg2.extras

from db import get_db_connection

EXTRA_KEY = "i2q_extra"
EXTRA_PRICE_SEED = (0.80, 1.00, 1000)               # £, $, ₦ per extra enquiry
PACKS_SEED = (                                       # name, enquiries, pence, ₦, sort
    ("100 Image to Quotation enquiries", 100, 8000, 100000, 11),
    ("500 Image to Quotation enquiries", 500, 32000, 400000, 12),
)
TIER_ALLOWANCE = (
    (20, ("one_starter", "starter", "web_startup", "startup_dual", "b2b_starter")),
    (60, ("one_growth", "growth", "web_business", "business_dual", "b2b")),
    (150, ("one_scale", "pro", "web_enterprise", "enterprise_dual", "b2b_scale", "custom")),
)
LEVELS = (75, 85, 90)
UNREAD_LABEL = "Photos not read: Image to Quotation allowance used"
_LOCK = 70121401
_EVERY = 10 * 60
REMIND_HOUR = 8          # the daily reminder goes from 08:00 (server time)


def ensure(cur) -> None:
    """Columns, the extra price and the packs. Runs inside plan_set.ensure_tables."""
    cur.execute("ALTER TABLE plans ADD COLUMN IF NOT EXISTS i2q_allowance INTEGER NOT NULL DEFAULT 0")
    for col, typ in (("extra_i2q", "INTEGER NOT NULL DEFAULT 0"), ("i2q_alert_month", "DATE"),
                     ("i2q_alert_sent", "VARCHAR(40) NOT NULL DEFAULT ''"),
                     ("i2q_reminded_at", "TIMESTAMPTZ")):
        cur.execute(f"ALTER TABLE tenants ADD COLUMN IF NOT EXISTS {col} {typ}")
    cur.execute("SELECT to_regclass('photo_enquiries')")
    if cur.fetchone()[0]:
        cur.execute("ALTER TABLE photo_enquiries ADD COLUMN IF NOT EXISTS counted_at TIMESTAMPTZ")
        cur.execute("ALTER TABLE photo_enquiries ADD COLUMN IF NOT EXISTS unread_quota BOOLEAN NOT NULL DEFAULT FALSE")
        cur.execute("""CREATE INDEX IF NOT EXISTS idx_photo_enq_counted
                           ON photo_enquiries (tenant_id, counted_at) WHERE counted_at IS NOT NULL""")
    cur.execute("""SELECT pg_get_constraintdef(oid) FROM pg_constraint
                    WHERE conname='credit_packages_package_type_check'""")
    ck = cur.fetchone()
    if ck and "'i2q'" not in ck[0]:
        cur.execute("ALTER TABLE credit_packages DROP CONSTRAINT credit_packages_package_type_check")
        cur.execute("""ALTER TABLE credit_packages ADD CONSTRAINT credit_packages_package_type_check
                       CHECK (package_type IN ('topup', 'subscription', 'design_topup', 'ai_messages', 'i2q'))""")
    cur.execute("SELECT 1 FROM plan_seed_seen WHERE slug='i2q_allowance_20261214'")
    if not cur.fetchone():
        cur.execute("INSERT INTO plan_seed_seen (slug) VALUES ('i2q_allowance_20261214') ON CONFLICT DO NOTHING")
        for n, slugs in TIER_ALLOWANCE:
            cur.execute("UPDATE plans SET i2q_allowance=%s WHERE slug = ANY(%s)", (n, list(slugs)))
        cur.execute("""INSERT INTO billing_extras (key, name, price_gbp, price_usd, price_ngn)
                       VALUES (%s, 'Extra Image to Quotation enquiry', %s, %s, %s) ON CONFLICT DO NOTHING""",
                    (EXTRA_KEY,) + EXTRA_PRICE_SEED)
        for name, n, pence, ngn, sort in PACKS_SEED:
            cur.execute("""INSERT INTO credit_packages (name, credits, price_pence, price_ngn, currency,
                               vat_rate, is_active, sort_order, package_type)
                           SELECT %s, %s, %s, %s, 'GBP', 0, TRUE, %s, 'i2q'
                            WHERE NOT EXISTS (SELECT 1 FROM credit_packages WHERE package_type='i2q' AND credits=%s)""",
                        (name, n, pence, ngn, sort, n))


# ── usage ────────────────────────────────────────────────────────────────────

def _usage(cur, tenant_id: int) -> dict:
    cur.execute("""SELECT COALESCE(p.i2q_allowance, 0) AS allowance, COALESCE(p.feat_visual_match, FALSE) AS on_plan,
                          COALESCE(t.extra_i2q, 0) AS extra
                     FROM tenants t LEFT JOIN plans p ON p.id = t.plan_id WHERE t.id=%s""", (int(tenant_id),))
    r = cur.fetchone()
    if not r:
        return {"allowance": 0, "used": 0, "extra": 0, "left": 0, "pct": 0, "on_plan": False}
    allowance, extra, on_plan = int(r[0]), int(r[2]), bool(r[1])
    cur.execute("""SELECT count(*) FROM photo_enquiries
                    WHERE tenant_id=%s AND counted_at >= date_trunc('month', NOW())""", (int(tenant_id),))
    used = int(cur.fetchone()[0])
    left = max(0, allowance - used) + extra
    pct = int(used * 100 / allowance) if allowance else 0
    return {"allowance": allowance, "used": used, "extra": extra, "left": left, "pct": pct, "on_plan": on_plan}


def usage(tenant_id) -> dict:
    """{allowance, used (this month), extra, left, pct, on_plan}. Never raises."""
    try:
        conn = get_db_connection(); cur = conn.cursor()
        try:
            return _usage(cur, tenant_id)
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print("⚠️ i2q_billing.usage:", e)
        return {"allowance": 0, "used": 0, "extra": 0, "left": 1, "pct": 0, "on_plan": False}


def can_start(tenant_id) -> bool:
    """A NEW set of photos is read only while enquiries are left."""
    return usage(tenant_id)["left"] > 0


def count(enquiry_id) -> None:
    """Your AI Agent drafted the quotation from this set: it counts once. Above
    the allowance it uses one extra. Never raises."""
    try:
        conn = get_db_connection(); cur = conn.cursor()
        try:
            cur.execute("""UPDATE photo_enquiries SET counted_at=NOW()
                            WHERE id=%s AND counted_at IS NULL AND NOT unread_quota RETURNING tenant_id""",
                        (int(enquiry_id),))
            row = cur.fetchone()
            if not row:
                conn.commit()
                return
            tid = int(row[0])
            u = _usage(cur, tid)
            if u["used"] > u["allowance"]:
                cur.execute("UPDATE tenants SET extra_i2q = GREATEST(COALESCE(extra_i2q, 0) - 1, 0) WHERE id=%s",
                            (tid,))
            conn.commit()
        finally:
            cur.close(); conn.close()
        check_alerts(tid)
    except Exception as e:
        print("⚠️ i2q_billing.count:", e)


def add_extra(cur, tenant_id: int, n: int) -> None:
    """A pack was paid (inside the purchase's own transaction): the extras are
    added and the "used up" alert can come again."""
    cur.execute("""UPDATE tenants SET extra_i2q = COALESCE(extra_i2q, 0) + %s,
                          i2q_alert_sent = COALESCE(array_to_string(array_remove(
                              string_to_array(NULLIF(i2q_alert_sent, ''), ','), '100'), ','), '')
                    WHERE id=%s""", (int(n), int(tenant_id)))


# ── what the customer and the team see when photos aren't read ───────────────

CUSTOMER_WORDS = ("Thanks for the photos. I've passed them to our team, who will prepare your quotation "
                  "and get back to you shortly.")


def unread_note(enq: dict, channel_words: str = None) -> str:
    n = int((enq or {}).get("photo_count") or 0)
    return ("[System note: The customer has sent " + (f"{n} photo{'' if n == 1 else 's'}" if n else "photos")
            + (f" on {channel_words}" if channel_words else "") + ". They go to the team, who will prepare the "
            "quotation. Don't describe, guess or ask about what is in the photos. Reply in one or two short "
            "sentences, in the customer's language, along these lines: " + repr(CUSTOMER_WORDS)
            + " Never mention allowances, limits, plans or billing. If they also asked something else, answer "
            "that as usual.]")


# ── owner alerts: email + app, never WhatsApp ────────────────────────────────

def _send(tenant_id: int, ref: str, subject: str, lines: list) -> None:
    try:
        import auto_followups as AF
        conn = get_db_connection(); cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        try:
            AF.notify(cur, int(tenant_id), "owner", ref, subject, lines, link=f"{AF.PORTAL}/billing#i2q")
            conn.commit()
        finally:
            cur.close(); conn.close()
    except Exception as e:
        print("⚠️ i2q_billing alert email:", e)
    try:
        import requests
        requests.post(os.getenv("WA_GATEWAY_INTERNAL_URL", "http://127.0.0.1:8001") + "/internal/push-send",
                      json={"tenant_id": int(tenant_id), "team_member_ids": [], "include_owner": True,
                            "title": subject[:120], "body": " ".join(lines)[:180], "url": "/billing#i2q",
                            "tag": "phixtra-i2q"},
                      headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")}, timeout=15)
    except Exception as e:
        print("⚠️ i2q_billing alert push:", e)


def wording(kind: str, u: dict, n_unread: int = 0) -> tuple:
    """(subject, lines) of each alert."""
    if kind == "100":
        return ("Your Image to Quotation enquiries are used up",
                ["Your Image to Quotation enquiries for this month are used up. Photos from customers now go to "
                 "your team unread. Top up to switch it back on."])
    if kind == "unread":
        return (f"{n_unread} customer{'s' if n_unread != 1 else ''}' photos were not read",
                [f"Since the last reminder, {n_unread} customer{'s' if n_unread != 1 else ''} sent photos that "
                 "your AI Agent didn't read, because this month's Image to Quotation enquiries are used up. "
                 "They are in your Inbox, marked \"" + UNREAD_LABEL + "\".",
                 "Top up to switch it back on."])
    return (f"You've used {kind}% of your Image to Quotation enquiries",
            [f"{u['used']} of {u['allowance']} Image to Quotation enquiries used this month.",
             "When they are used up, photos from customers go to your team unread. You can top up any time "
             "on Buy Credits."])


def check_alerts(tenant_id) -> None:
    """After a count: the highest level reached and not yet sent this month."""
    try:
        month = date.today().replace(day=1)
        conn = get_db_connection(); cur = conn.cursor()
        try:
            u = _usage(cur, tenant_id)
            cur.execute("SELECT i2q_alert_month, i2q_alert_sent FROM tenants WHERE id=%s", (int(tenant_id),))
            r = cur.fetchone() or (None, "")
            sent = set(filter(None, (r[1] or "").split(","))) if r[0] == month else set()
            due = None
            if u["allowance"] and u["left"] == 0 and "100" not in sent:
                due = "100"
            else:
                for lvl in reversed(LEVELS):
                    if u["allowance"] and u["used"] * 100 >= lvl * u["allowance"] and str(lvl) not in sent:
                        due = str(lvl)
                        break
            if not due:
                if r[0] != month:
                    cur.execute("UPDATE tenants SET i2q_alert_month=%s, i2q_alert_sent='' WHERE id=%s",
                                (month, int(tenant_id)))
                    conn.commit()
                return
            for lvl in LEVELS:      # lower levels are passed too: never sent late
                if u["allowance"] and u["used"] * 100 >= lvl * u["allowance"]:
                    sent.add(str(lvl))
            sent.add(due)
            cur.execute("UPDATE tenants SET i2q_alert_month=%s, i2q_alert_sent=%s WHERE id=%s",
                        (month, ",".join(sorted(sent)), int(tenant_id)))
            conn.commit()
        finally:
            cur.close(); conn.close()
        subject, lines = wording(due, u)
        _send(tenant_id, f"i2q:{month:%Y-%m}:{due}:{int(time.time())}", subject, lines)
    except Exception as e:
        print("⚠️ i2q_billing.check_alerts:", e)


def unread_started(tenant_id) -> None:
    """A new set went to the team unread: the 100 % alert if not sent yet."""
    check_alerts(tenant_id)


def remind_once() -> int:
    """At most one reminder a day while photos go unread (from REMIND_HOUR)."""
    if datetime.now().hour < REMIND_HOUR:
        return 0
    sent = 0
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute("""SELECT t.id, count(e.id) FROM tenants t
                         JOIN photo_enquiries e ON e.tenant_id = t.id AND e.unread_quota
                          AND e.created_at > COALESCE(t.i2q_reminded_at, '-infinity'::timestamptz)
                        WHERE t.i2q_reminded_at IS NULL OR t.i2q_reminded_at::date < CURRENT_DATE
                        GROUP BY t.id""")
        rows = cur.fetchall()
    finally:
        cur.close(); conn.close()
    for tid, n in rows:
        conn = get_db_connection(); cur = conn.cursor()
        try:
            cur.execute("UPDATE tenants SET i2q_reminded_at=NOW() WHERE id=%s", (tid,))
            conn.commit()
        finally:
            cur.close(); conn.close()
        subject, lines = wording("unread", {}, int(n))
        _send(tid, f"i2q_unread:{date.today():%Y-%m-%d}", subject, lines)
        sent += 1
    return sent


def _loop():
    time.sleep(150)
    while True:
        conn = None
        try:
            conn = get_db_connection(); conn.autocommit = True; cur = conn.cursor()
            cur.execute("SELECT pg_try_advisory_lock(%s)", (_LOCK,))
            if cur.fetchone()[0]:
                try:
                    n = remind_once()
                    if n:
                        print(f"📣 i2q_billing: {n} unread-photos reminder(s) sent")
                finally:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (_LOCK,))
            cur.close()
        except Exception as e:
            print("⚠️ i2q_billing loop:", e)
        finally:
            try:
                if conn:
                    conn.close()
            except Exception:
                pass
        time.sleep(_EVERY)


_started = False


def start():
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_loop, daemon=True, name="i2q_billing").start()
