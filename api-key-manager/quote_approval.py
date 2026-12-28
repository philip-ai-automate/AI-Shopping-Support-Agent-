"""
quote_approval.py — a person's OK before a quotation is sent.

RFQ Agent merge (26 Dec 2026, mock-up VZKJdNtoNSPKM3gGzSdVKB): EVERY quotation, standard
or made to order, is approved by the business's staff. The old rules (total above an
amount, discount, new buyer) and "your AI Agent sends made-to-order quotations by
itself" are gone.

The business sets how long approval takes and a first and a backup approver
(RFQ Agent › Quotation settings › Approval). Alerts, app and email, counted in working
hours: straight away to the first approver; at half the time a reminder to them; at
three quarters also the backup; when the time is up everyone who can approve.

People who can approve (owner, or a role with "quotes.approve") approve by sending.
The approval lives on the quotation (data["approval"]) with a fingerprint of its lines
and charges: any change to a price, quantity, line or discount removes it.
"""
import hashlib
import json
from datetime import datetime, timezone

import psycopg2.extras

from db import get_db_connection
import quote_requests as qr



def _db():
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def fingerprint(d: dict) -> str:
    """What an approval covers: products, quantities, prices, discounts, charges."""
    lines = [(ln.get("product_id") or "", ln.get("name") or "", float(ln.get("qty") or 0),
              None if ln.get("price") is None else round(float(ln["price"]), 10), float(ln.get("disc") or 0))
             for ln in d.get("lines") or []]
    charges = [(c.get("name") or "", float(c.get("qty") or 0), round(float(c.get("price") or 0), 10))
               for c in d.get("charges") or []]
    # the tax rate changes the total that was approved
    tax_rate = round(float((d.get("tax") or {}).get("rate") or 0), 4)
    own = [ln.get("vat") for ln in d.get("lines") or []] if (d.get("tax") or {}).get("by") == "sheet" else []
    return hashlib.sha256(json.dumps([lines, charges, tax_rate] + ([own] if len(set(own)) > 1 else []), sort_keys=True).encode()).hexdigest()[:24]


WHY = "every quotation is approved by your team"


def reasons(tenant_id: int, q: dict, req: dict) -> list:
    """Why this quotation needs approval: always the same since 26 Dec 2026."""
    return [WHY]


def state(q: dict) -> dict:
    """The approval as it stands now: {} or {status: asked|approved|sent_back, ...}.
    An approval whose lines changed since is reported as {} (it no longer counts)."""
    a = (q.get("data") or {}).get("approval") or {}
    if a.get("status") == "approved" and a.get("fp") != fingerprint(q.get("data") or {}):
        return {"status": "changed", **{k: a.get(k) for k in ("by_label", "at")}}
    return a


def blocks_send(tenant_id: int, q: dict, req: dict, can_approve: bool) -> list:
    """Reasons that still stop sending: rules apply, the sender can't approve,
    and the quotation isn't approved as it is now."""
    if can_approve:
        return []
    why = reasons(tenant_id, q, req)
    if not why:
        return []
    return [] if state(q).get("status") == "approved" else why


def _save(tenant_id: int, qid: int, approval, only_if_asked: bool = False):
    """only_if_asked: change it only while it is still waiting, so two
    approvers (or an approver and a Withdraw) can't overwrite each other."""
    cond = " AND data->'approval'->>'status' = 'asked'" if only_if_asked else ""
    conn, cur = _db()
    try:
        if approval is None:
            cur.execute("""UPDATE quotations SET data = data - 'approval', updated_at=NOW()
                            WHERE id=%s AND tenant_id=%s AND status='draft'""" + cond, (qid, tenant_id))
        else:
            cur.execute("""UPDATE quotations SET data = jsonb_set(data, '{approval}', %s::jsonb), updated_at=NOW()
                            WHERE id=%s AND tenant_id=%s AND status='draft'""" + cond,
                        (json.dumps(approval), qid, tenant_id))
        ok = cur.rowcount == 1
        conn.commit()
        return ok
    finally:
        cur.close(); conn.close()


def _event(req_id, what, by):
    conn, cur = _db()
    try:
        qr._event(cur, req_id, what, by)
        conn.commit()
    finally:
        cur.close(); conn.close()


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── who approves ────────────────────────────────────────────────────────────

def _perms(cur, tenant_id, role_id) -> dict:
    if not role_id:
        return {}
    cur.execute("SELECT permissions FROM tenant_roles WHERE id=%s AND tenant_id=%s", (role_id, tenant_id))
    r = cur.fetchone()
    return _parse_perms((r or {}).get("permissions"))


def _parse_perms(p) -> dict:
    p = p or {}
    if isinstance(p, str):
        try:
            p = json.loads(p)
        except ValueError:
            p = {}
    return p


def everyone(tenant_id: int) -> list:
    """[{key, label, email}] everyone who can approve: the account owner first, then the
    people whose role has "quotes.approve"."""
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, first_name, last_name, COALESCE(handoff_notify_email, email) AS email
                         FROM customers WHERE tenant_id=%s ORDER BY id LIMIT 1""", (tenant_id,))
        o = cur.fetchone()
        out = [{"key": f"owner:{o['id']}", "email": o["email"],
                "label": " ".join(x for x in (o["first_name"], o["last_name"]) if x) or "Account owner"}] if o else []
        cur.execute("""SELECT m.id, m.name, m.email, r.permissions FROM team_members m
                         LEFT JOIN tenant_roles r ON r.id = m.role_id AND r.tenant_id = m.tenant_id
                        WHERE m.tenant_id=%s AND m.is_active ORDER BY lower(m.name)""", (tenant_id,))
        return out + [{"key": f"team:{m['id']}", "label": m["name"], "email": m["email"]}
                      for m in cur.fetchall() if _parse_perms(m["permissions"]).get("quotes.approve")]
    finally:
        cur.close(); conn.close()


def approvers(tenant_id: int, asker_member_id=None) -> list:
    """Who is asked first: the first approver chosen in Quotation settings › Approval. None
    chosen (or they left): the asker's line manager when they can approve, else everyone
    with "quotes.approve", else the account owner."""
    ev = [w for w in everyone(tenant_id) if w["key"] != f"team:{asker_member_id}"]
    by = {w["key"]: w for w in ev}
    first = qr.settings(tenant_id).get("approve_first")
    if first in by:
        return [by[first]]
    if asker_member_id:
        conn, cur = _db()
        try:
            cur.execute("SELECT line_manager_id AS m FROM team_members WHERE id=%s AND tenant_id=%s", (asker_member_id, tenant_id))
            lm = f"team:{(cur.fetchone() or {}).get('m')}"
        finally:
            cur.close(); conn.close()
        if lm in by:
            return [by[lm]]
    return [w for w in ev if w["key"].startswith("team:")] or ev


STEPS = ((0.5, "first"), (0.75, "backup"), (1.0, "all"))


def ladder(tenant_id: int, asked: datetime) -> dict:
    """{"due_at", "steps": [{"at", "to"}]} from the approval time and working hours now."""
    import quote_time as QT
    r = QT.rules(tenant_id)
    due = QT.due(r, asked)
    if r["legacy"]:                      # an old "by the end of the day" time: split the way there
        at = lambda f: asked + (due - asked) * f
    else:
        at = lambda f: QT.add(asked, r["mins"] * f, r["week"], r["tz"])
    iso = lambda t: t.astimezone(timezone.utc).isoformat(timespec="seconds")
    return {"due_at": iso(due), "steps": [{"at": iso(at(f)), "to": to} for f, to in STEPS]}


def is_approver_key(tenant_id: int, key: str, approval: dict) -> bool:
    return key in [a.get("key") for a in approval.get("approvers") or []]


# ── actions ─────────────────────────────────────────────────────────────────

def ask(tenant_id: int, q: dict, req: dict, actor: dict, member_id=None, portal_url: str = "",
        alert: bool = True) -> tuple:
    import quote_quotes as qq
    if q["status"] != "draft":
        return False, "Only a draft can be sent for approval."
    why = reasons(tenant_id, q, req)
    if not why:
        return False, "This quotation doesn't need approval. You can send it."
    if state(q).get("status") == "asked":
        return False, "Approval has already been asked."
    who = approvers(tenant_id, member_id)
    if not who:
        return False, "Nobody can approve quotations yet. Ask the account owner."
    a = {"status": "asked", "reasons": why, "asked_by": actor.get("label") or "", "asked_key": actor.get("key") or "",
         "asked_at": _now(), "approvers": [{"key": w["key"], "label": w["label"]} for w in who],
         "fp": fingerprint(q.get("data") or {}), **ladder(tenant_id, datetime.now(timezone.utc))}
    if not _save(tenant_id, q["id"], a):
        return False, "This quotation can't be changed now."
    _event(req["id"], "Approval asked: " + ", ".join(w["label"] for w in who), actor.get("label") or "")
    conn, cur = _db()                    # one clock: the request shows the approval's own time
    try:
        cur.execute("UPDATE quote_requests SET due_at=%s WHERE id=%s AND tenant_id=%s AND status='to_quote'",
                    (a["due_at"], req["id"], tenant_id))
        conn.commit()
    finally:
        cur.close(); conn.close()
    if alert:
        _alert(tenant_id, q, req, who, actor, why, portal_url)
    names = ", ".join(w["label"] for w in who)
    return True, f"Asked {names} for approval."


def withdraw(tenant_id: int, q: dict, req: dict, actor: dict) -> tuple:
    if state(q).get("status") != "asked":
        return False, "There is no request to withdraw."
    if not _save(tenant_id, q["id"], None, only_if_asked=True):
        return False, "This request was already answered."
    _event(req["id"], "Approval request withdrawn", actor.get("label") or "")
    return True, "Request withdrawn. You can edit the quotation again."


def decide(tenant_id: int, q: dict, req: dict, actor: dict, approve: bool, note: str = "") -> tuple:
    a = state(q)
    if a.get("status") != "asked":
        return False, "There is nothing waiting for approval."
    note = (note or "").strip()[:500]
    if not approve and not note:
        return False, "Write a short note so they know what to change."
    if approve and a.get("fp") != fingerprint(q.get("data") or {}):
        return False, "The quotation changed after approval was asked. It needs asking again."
    a = dict(a)
    a.update({"status": "approved" if approve else "sent_back", "by_label": actor.get("label") or "",
              "by_key": actor.get("key") or "", "at": _now(), "note": note,
              "fp": fingerprint(q.get("data") or {})})
    if not _save(tenant_id, q["id"], a, only_if_asked=True):
        return False, "This request was already answered or withdrawn."
    _event(req["id"], ("Approved by " if approve else "Sent back by ") + (actor.get("label") or "")
           + ("" if approve else f": {note}"), actor.get("label") or "")
    _tell_asker(tenant_id, q, req, a)
    return True, "Approved. They can send it now." if approve else "Sent back with your note."


def approve_now(tenant_id: int, q: dict, req: dict, actor: dict) -> bool:
    """Core flow (22 Dec 2026): "Approve · AI Agent sends it now". The approver's click
    approves the quotation exactly as it is now, including any change they just made
    (user: no second approval). Asked or not, the approval is recorded."""
    a = dict(state(q) or {})
    if a.get("status") == "approved" and a.get("fp") == fingerprint(q.get("data") or {}) \
            and a.get("by_key") == (actor.get("key") or ""):
        return True
    a.update({"status": "approved", "by_label": actor.get("label") or "", "by_key": actor.get("key") or "",
              "at": _now(), "note": "", "fp": fingerprint(q.get("data") or {})})
    a.setdefault("reasons", reasons(tenant_id, q, req))
    ok = _save(tenant_id, q["id"], a)
    if ok:
        _event(req["id"], "Approved by " + (actor.get("label") or ""), actor.get("label") or "")
    return ok


def waiting_count(tenant_id: int, key: str) -> int:
    """Quotations waiting for this person's approval."""
    conn, cur = _db()
    try:
        cur.execute("""SELECT COUNT(*) AS n FROM quotations WHERE tenant_id=%s AND status='draft'
                         AND data->'approval'->>'status' = 'asked'
                         AND data->'approval'->'approvers' @> %s::jsonb""",
                    (tenant_id, json.dumps([{"key": key}])))
        return int(cur.fetchone()["n"] or 0)
    finally:
        cur.close(); conn.close()


def waiting_list(tenant_id: int, key: str) -> list:
    """[{qid, number, buyer, asked_by, reasons}] waiting for this person."""
    conn, cur = _db()
    try:
        cur.execute("""SELECT q.id, q.number, q.version, q.data->'approval' AS a,
                              COALESCE(r.buyer_company, r.buyer_name, '') AS buyer
                         FROM quotations q JOIN quote_requests r ON r.id = q.request_id AND r.tenant_id = q.tenant_id
                        WHERE q.tenant_id=%s AND q.status='draft' AND q.data->'approval'->>'status' = 'asked'
                          AND q.data->'approval'->'approvers' @> %s::jsonb
                        ORDER BY q.updated_at""", (tenant_id, json.dumps([{"key": key}])))
        return [{"qid": r["id"], "number": r["number"] + (f" v{r['version']}" if (r["version"] or 1) > 1 else ""),
                 "buyer": r["buyer"], "asked_by": (r["a"] or {}).get("asked_by") or "",
                 "reasons": (r["a"] or {}).get("reasons") or []} for r in cur.fetchall()]
    finally:
        cur.close(); conn.close()


def waiting_requests(tenant_id: int, key: str) -> set:
    conn, cur = _db()
    try:
        cur.execute("""SELECT request_id FROM quotations WHERE tenant_id=%s AND status='draft'
                         AND data->'approval'->>'status' = 'asked'
                         AND data->'approval'->'approvers' @> %s::jsonb""",
                    (tenant_id, json.dumps([{"key": key}])))
        return {r["request_id"] for r in cur.fetchall()}
    finally:
        cur.close(); conn.close()


# ── emails ──────────────────────────────────────────────────────────────────

def _mail(to, subject, lines, link, button):
    import html as _h
    from portal_utils import send_email
    body = "".join(f"<p>{_h.escape(l)}</p>" for l in lines)
    if link:
        body += (f'<p><a href="{_h.escape(link)}" style="background:#0B1D40;color:#fff;padding:10px 16px;'
                 f'border-radius:10px;text-decoration:none;display:inline-block">{_h.escape(button)}</a></p>')
    html = f'<div style="font-family:Arial,sans-serif;max-width:560px;color:#101828">{body}</div>'
    try:
        return send_email(to, subject, html, text_body="\n\n".join(lines + ([link] if link else [])))
    except Exception as e:
        print("⚠️ approval email:", e)
        return False


def _push(tenant_id: int, keys, title: str, body: str, url: str, tag: str, wait: bool = False) -> None:
    """App alerts (26 Nov 2026, Android app plan boards 12 and 14): to these
    people's phones through the WhatsApp gateway, which holds the push key.
    In the background, so a slow gateway never holds up the page."""
    mids = [int(k[5:]) for k in keys if k and k.startswith("team:") and k[5:].isdigit()]
    owner = any(k and k.startswith("owner:") for k in keys)
    if not mids and not owner:
        return

    def _go():
        try:
            import os, requests
            requests.post(os.getenv("WA_GATEWAY_INTERNAL_URL", "http://127.0.0.1:8001") + "/internal/push-send",
                          json={"tenant_id": int(tenant_id), "team_member_ids": mids, "include_owner": owner,
                                "title": title[:120], "body": body[:180], "url": url, "tag": tag},
                          headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")},
                          timeout=15)
        except Exception as e:
            print("⚠️ approval app alert:", e)
    if wait:          # the minute job ends right after, so send before it does
        _go()
        return
    import threading
    threading.Thread(target=_go, daemon=True).start()


def _alert(tenant_id, q, req, who, actor, why, portal_url):
    import quote_quotes as qq
    import quote_design as qd
    total = qr.money(qq.to_doc(tenant_id, q, qd.get(tenant_id), req)["total"], q.get("currency"))
    num = qq.full_number(q)
    buyer = req.get("buyer_company") or req.get("buyer_name") or "a buyer"
    link = f"{portal_url}/quotations/q/{q['id']}" if portal_url else ""
    if (actor or {}).get("key") == "ai":
        # Core flow (22 Dec 2026, mock-up H14dz3wnaAN2PN7JL73Qc9): your AI Agent drafted it.
        try:
            import quote_ai_send as _qas
            dest = _qas.channel_for(tenant_id, req).get("label") or ""
        except Exception:
            dest = ""
        for w in who:
            if not w.get("email"):
                continue
            first = (w["label"] or "").split(" ")[0]
            _mail(w["email"], f"Quote for {buyer} is ready to approve ({total})",
                  [f"Hi {first}," if first else "Hello,",
                   f"Your AI Agent has drafted quotation {num} for {buyer}: {total}.",
                   ("Approve it and your AI Agent sends it to " + dest + " straight away.") if dest
                   else "Approve it and your AI Agent sends it to the buyer straight away."],
                  link, "Review and approve")
        _push(tenant_id, [w.get("key") for w in who], "Quote ready for your approval",
              f"{num} · {buyer} · {total} · drafted by your AI Agent",
              f"/quotations/q/{q['id']}", f"quote-approval-{q['id']}")
        return
    for w in who:
        if not w.get("email"):
            continue
        first = (w["label"] or "").split(" ")[0]
        _mail(w["email"], f"{num} needs your approval",
              [f"Hi {first}," if first else "Hello,",
               f"{actor.get('label') or 'A salesperson'} asks you to approve quotation {num} for {buyer} ({total})."],
              link, "Open the quotation")
    _push(tenant_id, [w.get("key") for w in who], f"Quote {num} needs your approval",
          f"{buyer} · {total} · from {actor.get('label') or 'a salesperson'}.",
          f"/quotations/q/{q['id']}", f"quote-approval-{q['id']}")


def _tell_asker(tenant_id, q, req, a):
    key = a.get("asked_key") or ""
    if key == "ai":
        return          # your AI Agent asked: it sends the quotation itself (quote_ai_send)
    conn, cur = _db()
    try:
        email = None
        if key.startswith("team:"):
            cur.execute("SELECT email FROM team_members WHERE id=%s AND tenant_id=%s", (int(key[5:]), tenant_id))
            email = (cur.fetchone() or {}).get("email")
        elif key.startswith("owner:"):
            cur.execute("SELECT email FROM customers WHERE id=%s AND tenant_id=%s", (int(key[6:]), tenant_id))
            email = (cur.fetchone() or {}).get("email")
    finally:
        cur.close(); conn.close()
    import quote_quotes as qq
    import auto_followups as _af
    num = qq.full_number(q)
    # App alert to the salesperson who asked (26 Nov 2026, board 14).
    try:
        import quote_design as qd
        total = qr.money(qq.to_doc(tenant_id, q, qd.get(tenant_id), req)["total"], q.get("currency"))
    except Exception:
        total = ""
    buyer = req.get("buyer_company") or req.get("buyer_name") or "Your buyer"
    if a["status"] == "approved":
        _push(tenant_id, [key], f"{num} approved by {a['by_label']}",
              f"{buyer}{' · ' + total if total else ''} · ready to send.",
              f"/quotations/q/{q['id']}", f"quote-approval-{q['id']}")
    else:
        _push(tenant_id, [key], f"{num} sent back by {a['by_label']}", f"“{a.get('note') or ''}”",
              f"/quotations/q/{q['id']}", f"quote-approval-{q['id']}")
    if not email:
        return
    if a["status"] == "approved":
        _mail(email, f"{num} is approved", [f"{a['by_label']} approved quotation {num}. You can send it now."],
              f"{_af.PORTAL}/quotations/q/{q['id']}", "Open the quotation")
    else:
        _mail(email, f"{num} was sent back", [f"{a['by_label']} sent quotation {num} back:", f"“{a.get('note')}”",
                                               "Make the change, then ask again."],
              f"{_af.PORTAL}/quotations/q/{q['id']}", "Open the quotation")


# ── alerts while it waits (26 Dec 2026) ─────────────────────────────────────

def shift(cur, request_id: int, by) -> None:
    """The request was on hold for `by` (a timedelta): the approval's alerts move with it."""
    cur.execute("""SELECT id, data->'approval' AS a FROM quotations
                    WHERE request_id=%s AND status='draft' AND data->'approval'->>'status'='asked' FOR UPDATE""", (request_id,))
    for r in cur.fetchall():
        a = r["a"]
        if not a.get("steps"):
            continue
        mv = lambda t: (datetime.fromisoformat(t) + by).isoformat(timespec="seconds")
        a["due_at"] = mv(a["due_at"])
        for s in a["steps"]:
            s["at"] = mv(s["at"])
        cur.execute("UPDATE quotations SET data = jsonb_set(data, '{approval}', %s::jsonb) WHERE id=%s", (json.dumps(a), r["id"]))


def _step_people(tenant_id: int, a: dict, to: str) -> list:
    ev = everyone(tenant_id)
    if to == "all":
        return ev
    keys = [w.get("key") for w in a.get("approvers") or []]
    if to == "backup":
        keys.append(qr.settings(tenant_id).get("approve_backup"))
    return [w for w in ev if w["key"] in keys]


def remind_tick() -> int:
    """Every minute (am_reply_alerts.py): the alerts of the quotations still waiting, by app
    and email. Each step once; when several are due at once only the latest goes."""
    import quote_quotes as qq
    import auto_followups as _af
    import customer_sync as CS
    CS.ensure()                                  # no alert while the quotation is on hold
    conn, cur = _db()
    try:
        cur.execute("""SELECT q.id, q.tenant_id, q.data->'approval' AS a FROM quotations q
                        WHERE q.status='draft' AND q.data->'approval'->>'status' = 'asked'
                          AND """ + CS.NOT_HELD.format(r="q.request_id") + """
                          AND (q.data->'approval'->>'asked_at')::timestamptz > NOW() - INTERVAL '21 days'
                          AND jsonb_array_length(COALESCE(q.data->'approval'->'steps', '[]'::jsonb)) > 0
                        ORDER BY q.id LIMIT 500""")
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        cur.close(); conn.close()
    now, sent = datetime.now(timezone.utc), 0
    for d in rows:
        a = d["a"]
        due = [s for s in a["steps"] if datetime.fromisoformat(s["at"]) <= now]
        if not due:
            continue
        step, left = due[-1], a["steps"][len(due):]
        try:
            people = _step_people(d["tenant_id"], a, step["to"])
        except Exception as e:
            print(f"⚠️ approval alert quotation {d['id']}: {e}")
            continue
        have = [w.get("key") for w in a.get("approvers") or []]
        asked_now = (a.get("approvers") or []) + [{"key": w["key"], "label": w["label"]} for w in people if w["key"] not in have]
        conn, cur = _db()
        try:
            # mark first (only while still waiting), so a slow send never repeats
            cur.execute("""UPDATE quotations
                              SET data = jsonb_set(jsonb_set(data, '{approval,steps}', %s::jsonb), '{approval,approvers}', %s::jsonb)
                            WHERE id=%s AND tenant_id=%s AND status='draft'
                              AND data->'approval'->>'status' = 'asked' AND data->'approval'->'steps' = %s::jsonb
                        RETURNING *""", (json.dumps(left), json.dumps(asked_now), d["id"], d["tenant_id"], json.dumps(a["steps"])))
            q = cur.fetchone()
            conn.commit()
            if not q:
                continue
            q = dict(q)
            cur.execute("SELECT * FROM quote_requests WHERE id=%s", (q["request_id"],))
            req = dict(cur.fetchone() or {})
        finally:
            cur.close(); conn.close()
        try:
            import quote_design as qd
            import quote_time as QT
            num = qq.full_number(q)
            buyer = req.get("buyer_company") or req.get("buyer_name") or "a buyer"
            total = qr.money(qq.to_doc(d["tenant_id"], q, qd.get(d["tenant_id"]), req)["total"], q.get("currency"))
            tz = QT.rules(d["tenant_id"])["tz"]
            by = datetime.fromisoformat(a["due_at"]).astimezone(tz)
            if step["to"] == "all":
                title = f"Quote {num} is late: please approve it now"
                line = f"Quotation {num} for {buyer} ({total}) was due at {QT.clock(by)} and nobody has approved it yet."
            else:
                title = f"Reminder: {num} needs your approval by {QT.clock(by)}"
                line = f"Quotation {num} for {buyer} ({total}) is waiting. The buyer was told they'll have it by {QT.clock(by)}."
            _push(d["tenant_id"], [w["key"] for w in people], title, f"{buyer} · {total}. The buyer is waiting.",
                  f"/quotations/q/{q['id']}", f"quote-approval-{q['id']}", wait=True)
            for w in people:
                if w.get("email"):
                    _mail(w["email"], title, [line], f"{_af.PORTAL}/quotations/q/{q['id']}", "Review and approve")
            sent += 1
        except Exception as e:
            print(f"⚠️ approval alert quotation {d['id']}: {e}")
    return sent
