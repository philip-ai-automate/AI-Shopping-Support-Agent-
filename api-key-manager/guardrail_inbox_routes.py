"""Guardrail in the Inbox (10 Dec 2026, decisions 7 + 8).

Approved design: https://claude.ai/artifact/9kfjt3Kt4vx5E7jPy6VK8w

7  A chat your AI Agent handed over opens with the details it gathered (item,
   quantity, place, when, the exact question) and a reply it wrote with a gap
   (___) for the one fact only the business knows. The team fills the gap and
   sends, in the existing reply box.
8  "Save this answer for future customers": the answer goes into About your
   business › Common questions, so next time your AI Agent answers it itself.
   People who can change About your business save straight away; anyone
   else's answer waits for a one-tap OK from one of them (shown on About your
   business, with an alert to the owner).
"""
import json
import os
import threading

import psycopg2.extras
from flask import Blueprint, jsonify, request

from db import get_db_connection

guardrail_inbox_bp = Blueprint("guardrail_inbox", __name__)
EDIT_KEYS = ("store.info_edit", "ai.instructions_edit")


def _ensure(cur):
    cur.execute("SET lock_timeout = '3s'")
    cur.execute("""CREATE TABLE IF NOT EXISTS faq_suggestions (
        id BIGSERIAL PRIMARY KEY, tenant_id INT NOT NULL, question TEXT NOT NULL, answer TEXT NOT NULL,
        suggested_by TEXT, chat_key TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        status TEXT NOT NULL DEFAULT 'pending', decided_by TEXT, decided_at TIMESTAMPTZ)""")


def session_pattern(tenant_id: int, key: str):
    """Inbox chat key → (SQL operator, value) for the AI session id."""
    key = key or ""
    if key.startswith("em:"):
        return "=", f"em-{tenant_id}-{key[3:]}"
    if key.startswith("web:"):
        return "=", key[4:]
    if key.startswith("fb:"):
        parts = key.split(":")
        return "=", f"fb-{parts[1]}-{parts[2]}" if len(parts) >= 3 else key
    digits = "".join(c for c in key if c.isdigit())
    return "LIKE", f"wa-meta-%-{digits}" if digits else key


def _ctx():
    from portal_routes import _require_login, _get_customer, _customer_id, _current_actor
    r = _require_login()
    if r:
        return None, None, None, r
    customer = _get_customer(_customer_id())
    return customer, int(customer["tenant_id"]), _current_actor(customer), None


def _can_edit_about() -> bool:
    from portal_routes import _team_member_has_permission
    return any(_team_member_has_permission(k) for k in EDIT_KEYS)


def open_for_key(tenant_id: int, key: str) -> dict | None:
    op, val = session_pattern(tenant_id, key)
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(f"""SELECT id, reason, details, gap_reply_enc, created_at FROM guardrail_handover
                          WHERE tenant_id=%s AND session_id {op} %s AND status='open'
                          ORDER BY id DESC LIMIT 1""", (tenant_id, val))
        r = cur.fetchone()
        cur.close()
        if not r:
            return None
        import data_crypto
        d = r["details"] if isinstance(r["details"], dict) else json.loads(r["details"] or "{}")
        return {"id": r["id"], "reason": r["reason"], "details": d,
                "gap_reply": data_crypto.dec(r["gap_reply_enc"]) or ""}
    except Exception as e:
        conn.rollback()
        if "guardrail_handover" not in str(e):
            print("⚠️ guardrail hand-over read:", e)
        return None
    finally:
        conn.close()


def close_for_key(tenant_id: int, key: str) -> None:
    """Someone replied in the Inbox: the hand-over card is done."""
    op, val = session_pattern(tenant_id, key)
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute(f"""UPDATE guardrail_handover SET status='closed', closed_at=NOW()
                         WHERE tenant_id=%s AND session_id {op} %s AND status='open'""", (tenant_id, val))
        conn.commit()
        cur.close()
    except Exception:
        conn.rollback()
    finally:
        conn.close()


@guardrail_inbox_bp.route("/inbox/api/handover")
def inbox_handover():
    customer, tenant_id, actor, r = _ctx()
    if r:
        return jsonify({}), 401
    ho = open_for_key(tenant_id, request.args.get("key") or "")
    if not ho:
        return jsonify({})
    return jsonify({"id": ho["id"], "reason": ho["reason"], "details": ho["details"], "gap_reply": ho["gap_reply"],
                    "can_save": _can_edit_about()})


def add_faq(tenant_id: int, question: str, answer: str, actor_label: str) -> None:
    import about_business as AB
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT data FROM ai_business_profile WHERE tenant_id=%s", (tenant_id,))
        row = cur.fetchone()
        p = AB._clean(dict(row["data"]) if row and isinstance(row["data"], dict) else {})
        q, a = question.strip()[:AB.LIMITS["q"]], answer.strip()[:AB.LIMITS["a"]]
        p["faqs"] = [f for f in p.get("faqs") or [] if (f.get("q") or "").strip().lower() != q.lower()] + [{"q": q, "a": a}]
        cur.close()
        AB.save(conn, tenant_id, p, actor_label[:200], first_time=False, keep_old=True)
    finally:
        conn.close()


def _alert_owner(tenant_id: int, who: str, question: str) -> None:
    def _run():
        try:
            conn = get_db_connection()
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute("SELECT email FROM customers WHERE tenant_id=%s AND is_active ORDER BY id LIMIT 1", (tenant_id,))
            o = cur.fetchone()
            cur.close(); conn.close()
            portal = (os.getenv("PORTAL_BASE_URL") or "https://portal.phixtra.com").rstrip("/")
            url = "/ai-agent/about-your-business#sec-faq"
            title = "An answer is waiting for your OK"
            body = f"{who} wants to save an answer for future customers: \"{question[:120]}\". One tap to approve it."
            if o and o.get("email"):
                import html
                from portal_utils import send_email
                send_email(o["email"], title,
                           f"""<div style="font-family:Arial,Helvetica,sans-serif;color:#030C18;max-width:600px">
<p style="font-size:18px;font-weight:700;margin:0 0 8px">{html.escape(title)}</p><p>{html.escape(body)}</p>
<p><a href="{portal + url}" style="background:#0B1D40;color:#fff;padding:10px 16px;border-radius:8px;text-decoration:none">Check it in PhiXtra</a></p>
<p style="font-size:12.5px;color:#5D6673">Your AI Agent uses it only after it is approved.</p></div>""",
                           f"{title}\n\n{body}\n\n{portal + url}")
            import requests
            requests.post(os.getenv("WA_GATEWAY_INTERNAL_URL", "http://127.0.0.1:8001") + "/internal/push-send",
                          json={"tenant_id": int(tenant_id), "team_member_ids": [], "include_owner": True,
                                "title": title, "body": body[:180], "url": url, "tag": "faq-suggestion"},
                          headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")}, timeout=15)
        except Exception as e:
            print("⚠️ faq suggestion alert:", e)
    threading.Thread(target=_run, daemon=True).start()


@guardrail_inbox_bp.route("/inbox/api/save-answer", methods=["POST"])
def inbox_save_answer():
    customer, tenant_id, actor, r = _ctx()
    if r:
        return jsonify({"ok": False}), 401
    from portal_routes import _team_member_has_permission
    if not _team_member_has_permission("inbox.reply"):
        return jsonify({"ok": False, "error": "You can't reply in the Inbox."}), 403
    q = (request.form.get("question") or "").strip()
    a = (request.form.get("answer") or "").strip()
    if not q or not a:
        return jsonify({"ok": False, "error": "A question and an answer are needed."}), 400
    if _can_edit_about():
        add_faq(tenant_id, q, a, actor["label"])
        return jsonify({"ok": True, "saved": True})
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        _ensure(cur)
        cur.execute("""INSERT INTO faq_suggestions (tenant_id, question, answer, suggested_by, chat_key)
                       VALUES (%s,%s,%s,%s,%s)""", (tenant_id, q[:300], a[:1200], actor["label"][:200],
                                                    (request.form.get("key") or "")[:200]))
        conn.commit()
        cur.close()
    finally:
        conn.close()
    _alert_owner(tenant_id, actor["label"], q)
    return jsonify({"ok": True, "saved": False, "pending": True})


def pending_suggestions(tenant_id: int) -> list:
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        _ensure(cur)
        conn.commit()
        cur.execute("""SELECT id, question, answer, suggested_by, created_at FROM faq_suggestions
                        WHERE tenant_id=%s AND status='pending' ORDER BY id""", (tenant_id,))
        return [dict(x) for x in cur.fetchall()]
    except Exception as e:
        conn.rollback()
        print("⚠️ faq suggestions:", e)
        return []
    finally:
        conn.close()


@guardrail_inbox_bp.route("/ai-agent/about-your-business/faq-suggestion/<int:sid>", methods=["POST"])
def faq_suggestion_decide(sid: int):
    from flask import flash, redirect
    customer, tenant_id, actor, r = _ctx()
    if r:
        return r
    if not _can_edit_about():
        flash("You don't have permission to change this page. Ask the account owner.", "warning")
        return redirect("/ai-agent/about-your-business#sec-faq")
    action = request.form.get("action")
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""UPDATE faq_suggestions SET status=%s, decided_by=%s, decided_at=NOW()
                        WHERE id=%s AND tenant_id=%s AND status='pending' RETURNING question, answer""",
                    ("approved" if action == "approve" else "removed", actor["label"][:200], sid, tenant_id))
        row = cur.fetchone()
        conn.commit()
        cur.close()
    finally:
        conn.close()
    if row and action == "approve":
        add_faq(tenant_id, row["question"], row["answer"], actor["label"])
        flash("Saved. Your AI Agent now answers this itself.", "success")
    elif row:
        flash("Removed.", "success")
    return redirect("/ai-agent/about-your-business#sec-faq")


# ── About your business: drafts from the website (decision 6, 10 Dec 2026) ──
# Drafted once per website read and kept; shown in empty fields marked
# "Drafted from your website, please check"; used only after the owner saves.
DRAFT_FIELDS = {"what": "What the business does: what it makes, supplies or provides, and for whom",
                "dl": "Delivery: where it delivers, how long it takes and what it costs",
                "del": "Where the business delivers (places or areas)",
                "pay_other": "How customers can pay, and any payment terms",
                # 11 Dec 2026 (Set up your AI Agent): more drafted from the website.
                "addr": "The business's address (street, town, postcode)",
                "payment_terms": "Payment terms for business customers, e.g. 30 days from invoice",
                "lead": "Lead time: how long orders or work usually take",
                "moq": "Minimum order quantity or value",
                "rt": "Returns: what can be returned, within how long and how",
                "book": "How a customer books or asks for the service",
                "faqs": "Common questions",
                "hours": "Opening hours"}


@guardrail_inbox_bp.route("/ai-agent/about-your-business/draft", methods=["POST"])
def about_draft():
    customer, tenant_id, actor, r = _ctx()
    if r:
        return jsonify({}), 401
    if not _can_edit_about():
        return jsonify({"drafts": {}})
    want = [f for f in (request.form.get("fields") or "").split(",") if f in DRAFT_FIELDS]
    if not want:
        return jsonify({"drafts": {}})
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SET lock_timeout = '3s'")
        cur.execute("""CREATE TABLE IF NOT EXISTS about_drafts (tenant_id INT PRIMARY KEY, data JSONB NOT NULL,
                       asked TEXT NOT NULL DEFAULT '', made_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        conn.commit()
        cur.execute("""SELECT d.data, d.asked, d.made_at >= COALESCE(w.last_read_at, d.made_at) AS fresh
                         FROM about_drafts d LEFT JOIN website_sources w ON w.tenant_id = d.tenant_id
                        WHERE d.tenant_id=%s""", (tenant_id,))
        row = cur.fetchone()
        if row and row["fresh"] and set(want) <= set((row["asked"] or "").split(",")):
            data = row["data"] or {}
        else:
            import requests
            resp = requests.post(os.getenv("AI_BACKEND_URL", "http://127.0.0.1:8000").rstrip("/") + "/about/draft",
                                 json={"tenant_id": tenant_id, "fields": {k: DRAFT_FIELDS[k] for k in want}},
                                 headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")},
                                 timeout=90)
            out = resp.json() if resp.ok else {}
            if out.get("error") or not resp.ok:
                return jsonify({"drafts": {}})
            data = out.get("drafts") or {}
            cur.execute("""INSERT INTO about_drafts (tenant_id, data, asked, made_at) VALUES (%s,%s,%s,NOW())
                           ON CONFLICT (tenant_id) DO UPDATE SET data=EXCLUDED.data, asked=EXCLUDED.asked, made_at=NOW()""",
                        (tenant_id, json.dumps(data), ",".join(want)))
            conn.commit()
        return jsonify({"drafts": {k: v for k, v in data.items() if k in want and v}})
    except Exception as e:
        conn.rollback()
        print("⚠️ about draft:", e)
        return jsonify({"drafts": {}})
    finally:
        conn.close()


# ── Your AI Agent learns from the team's answers (11 Dec 2026) ───────────────
# Decided on Set up your AI Agent: automatic, no button needed. Only answers true
# for every customer are kept; one customer's price, order or details never are.
# When unsure, a draft waits on Set up your AI Agent › Common questions.
LEARN_LABEL = "Your AI Agent (from {who}'s answer)"


def _learn(tenant_id: int, question: str, answer: str, who: str, key: str) -> None:
    try:
        import requests
        resp = requests.post(os.getenv("AI_BACKEND_URL", "http://127.0.0.1:8000").rstrip("/") + "/about/learn",
                             json={"tenant_id": tenant_id, "question": question, "answer": answer},
                             headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")},
                             timeout=60)
        out = resp.json() if resp.ok else {}
        keep = out.get("keep")
        if keep not in ("yes", "unsure"):
            return
        label = LEARN_LABEL.format(who=who)[:200]
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            _ensure(cur)
            cur.execute("""INSERT INTO faq_suggestions (tenant_id, question, answer, suggested_by, chat_key, status)
                           VALUES (%s,%s,%s,%s,%s,%s)""",
                        (tenant_id, out["q"][:300], out["a"][:1200], label, (key or "")[:200],
                         "learned" if keep == "yes" else "pending"))
            conn.commit()
            cur.close()
        finally:
            conn.close()
        if keep == "yes":
            add_faq(tenant_id, out["q"], out["a"], label)
    except Exception as e:
        print("⚠️ learn from team answer:", e)


def _recently_closed(tenant_id: int, key: str) -> bool:
    op, val = session_pattern(tenant_id, key)
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute(f"""SELECT 1 FROM guardrail_handover WHERE tenant_id=%s AND session_id {op} %s
                          AND status='closed' AND closed_at > NOW() - INTERVAL '15 minutes' LIMIT 1""", (tenant_id, val))
        ok = cur.fetchone() is not None
        cur.close()
        return ok
    except Exception as e:
        conn.rollback()
        print("⚠️ learn: recently closed check:", e)
        return False
    finally:
        conn.close()


@guardrail_inbox_bp.route("/inbox/api/team-answered", methods=["POST"])
def inbox_team_answered():
    """The team answered a chat your AI Agent handed over (without ticking Save)."""
    customer, tenant_id, actor, r = _ctx()
    if r:
        return jsonify({"ok": False}), 401
    from portal_routes import _team_member_has_permission
    if not _team_member_has_permission("inbox.reply"):
        return jsonify({"ok": False}), 403
    q = (request.form.get("question") or "").strip()
    a = (request.form.get("answer") or "").strip()
    key = request.form.get("key") or ""
    # The team's reply closes the held chat at the same moment this arrives, so a
    # chat closed in the last 15 minutes still counts (11 Dec 2026).
    if not q or not a or not (open_for_key(tenant_id, key) or _recently_closed(tenant_id, key)):
        return jsonify({"ok": True, "learning": False})
    threading.Thread(target=_learn, args=(tenant_id, q, a, actor["label"], key), daemon=True).start()
    return jsonify({"ok": True, "learning": True})


@guardrail_inbox_bp.route("/inbox/api/learned")
def inbox_learned():
    """The note under a chat: what your AI Agent kept from the team's answer."""
    customer, tenant_id, actor, r = _ctx()
    if r:
        return jsonify({}), 401
    key = (request.args.get("key") or "")[:200]
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        _ensure(cur)
        conn.commit()
        cur.execute("""SELECT question, status FROM faq_suggestions
                        WHERE tenant_id=%s AND chat_key=%s AND suggested_by LIKE 'Your AI Agent (%%'
                          AND created_at > NOW() - INTERVAL '7 days' ORDER BY id DESC LIMIT 1""", (tenant_id, key))
        row = cur.fetchone()
        return jsonify({"question": row["question"], "status": row["status"]} if row else {})
    except Exception as e:
        conn.rollback()
        print("⚠️ learned note:", e)
        return jsonify({})
    finally:
        conn.close()
