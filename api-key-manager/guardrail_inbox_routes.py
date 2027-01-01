"""Guardrail in the Inbox (10 Dec 2026, decisions 7 + 8).

Approved design: https://claude.ai/artifact/9kfjt3Kt4vx5E7jPy6VK8w

7  A chat your AI Agent handed over opens with the details it gathered (item,
   quantity, place, when, the exact question) and a reply it wrote with a gap
   (___) for the one fact only the business knows. The team fills the gap and
   sends, in the existing reply box.
8  "Your AI Agent can use this answer for all customers" (user, 23 Dec 2026):
   the staff member decides. Ticked: the answer is saved as written in Common
   questions and used from the next message. Not ticked: nothing is saved. No
   AI check and no second approval; an Undo button takes a wrong one back.
"""
import json
import os

import psycopg2.extras
from flask import Blueprint, jsonify, request

from db import get_db_connection

guardrail_inbox_bp = Blueprint("guardrail_inbox", __name__)
EDIT_KEYS = ("store.info_edit", "ai.instructions_edit")
_prev_ok = False


def _ensure(cur):
    cur.execute("SET lock_timeout = '3s'")
    cur.execute("""CREATE TABLE IF NOT EXISTS faq_suggestions (
        id BIGSERIAL PRIMARY KEY, tenant_id INT NOT NULL, question TEXT NOT NULL, answer TEXT NOT NULL,
        suggested_by TEXT, chat_key TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        status TEXT NOT NULL DEFAULT 'pending', decided_by TEXT, decided_at TIMESTAMPTZ)""")
    global _prev_ok
    if not _prev_ok:      # the answer this one replaced, for Undo (23 Dec 2026)
        cur.execute("ALTER TABLE faq_suggestions ADD COLUMN IF NOT EXISTS prev_answer TEXT")
        cur.connection.commit()
        _prev_ok = True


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
    return jsonify({"id": ho["id"], "reason": ho["reason"], "details": ho["details"], "gap_reply": ho["gap_reply"]})


def _change_faq(tenant_id: int, change, actor_label: str):
    """Change the Common questions list: change(list) → (new list, result). The
    profile row is locked, so two people saving at once never lose an answer."""
    import about_business as AB
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT pg_advisory_xact_lock(23122026, %s)", (int(tenant_id),))
        cur.execute("SELECT data FROM ai_business_profile WHERE tenant_id=%s FOR UPDATE", (tenant_id,))
        row = cur.fetchone()
        p = AB._clean(dict(row["data"]) if row and isinstance(row["data"], dict) else {})
        faqs, result = change(list(p.get("faqs") or []))
        cur.close()
        if faqs is not None:
            p["faqs"] = faqs
            AB.save(conn, tenant_id, p, actor_label[:200], first_time=False, keep_old=True)
            if not faqs:      # keep_old leaves every empty section alone, so only this one is cleared here
                c2 = conn.cursor()
                c2.execute("DELETE FROM documents WHERE id=%s AND tenant_id=%s", (f"store_info-{int(tenant_id)}-faqs", int(tenant_id)))
                conn.commit(); c2.close()
            try:
                from portal_routes import _kick_reembed
                _kick_reembed()
            except Exception as e:
                print("⚠️ saved answer re-index:", e)
        else:
            conn.rollback()
        return result
    finally:
        conn.close()


def _same(a, b) -> bool:
    return (a or "").strip().lower() == (b or "").strip().lower()


def add_faq(tenant_id: int, question: str, answer: str, actor_label: str) -> str | None:
    """Save an answer; returns the answer it replaced (None = the question is new)."""
    import about_business as AB
    q, a = question.strip()[:AB.LIMITS["q"]], answer.strip()[:AB.LIMITS["a"]]

    def change(faqs):
        prev = next((f.get("a") for f in faqs if _same(f.get("q"), q)), None)
        return [f for f in faqs if not _same(f.get("q"), q)] + [{"q": q, "a": a}], prev
    return _change_faq(tenant_id, change, actor_label)


@guardrail_inbox_bp.route("/inbox/api/save-answer", methods=["POST"])
def inbox_save_answer():
    """The staff member ticked "Your AI Agent can use this answer for all
    customers": saved as written, straight away. They decide and answer for it."""
    customer, tenant_id, actor, r = _ctx()
    if r:
        return jsonify({"ok": False}), 401
    from portal_routes import _store_info_actor, _team_member_has_permission, insert_audit_log
    if not _team_member_has_permission("inbox.reply"):
        return jsonify({"ok": False, "error": "You can't reply in the Inbox."}), 403
    import about_business as AB
    q = (request.form.get("question") or "").strip()[:AB.LIMITS["q"]]
    a = (request.form.get("answer") or "").strip()[:AB.LIMITS["a"]]
    if not q or not a:
        return jsonify({"ok": False, "error": "A question and an answer are needed."}), 400
    prev = add_faq(tenant_id, q, a, actor["label"])
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        _ensure(cur)
        cur.execute("""INSERT INTO faq_suggestions (tenant_id, question, answer, suggested_by, chat_key, status, prev_answer)
                       VALUES (%s,%s,%s,%s,%s,'saved',%s) RETURNING id""",
                    (tenant_id, q, a, actor["label"][:200], (request.form.get("key") or "")[:200], prev))
        sid = cur.fetchone()[0]
        conn.commit()
        cur.close()
    finally:
        conn.close()
    insert_audit_log(admin_username=_store_info_actor(customer)["audit_username"], action="inbox_answer_saved_for_all",
                     tenant_id=tenant_id, details={"answer_id": sid})
    return jsonify({"ok": True, "saved": True, "id": sid})


@guardrail_inbox_bp.route("/inbox/api/undo-answer", methods=["POST"])
def inbox_undo_answer():
    """Undo: your AI Agent stops using a saved answer. The answer it replaced, if
    any, comes back. An answer changed since on the setup page is left alone."""
    customer, tenant_id, actor, r = _ctx()
    if r:
        return jsonify({"ok": False}), 401
    from portal_routes import _store_info_actor, _team_member_has_permission, insert_audit_log
    if not _team_member_has_permission("inbox.reply"):
        return jsonify({"ok": False, "error": "You can't reply in the Inbox."}), 403
    sid = request.form.get("id") or ""
    if not sid.isdigit():
        return jsonify({"ok": False, "error": "That answer wasn't found."}), 400
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        _ensure(cur)
        cur.execute("""SELECT question, answer, prev_answer FROM faq_suggestions
                        WHERE id=%s AND tenant_id=%s AND status IN ('saved','learned')""", (int(sid), tenant_id))
        row = cur.fetchone()
        conn.commit()
        if not row:
            return jsonify({"ok": False, "error": "This answer was already undone."}), 404

        def change(faqs):
            cur_a = next((f.get("a") for f in faqs if _same(f.get("q"), row["question"])), None)
            if cur_a is None:
                return None, "gone"
            if (cur_a or "").strip() != (row["answer"] or "").strip():
                return None, "changed"
            if row["prev_answer"]:
                return [{"q": f["q"], "a": row["prev_answer"]} if _same(f.get("q"), row["question"]) else f for f in faqs], "restored"
            return [f for f in faqs if not _same(f.get("q"), row["question"])], "removed"
        result = _change_faq(tenant_id, change, actor["label"])
        cur.execute("UPDATE faq_suggestions SET status='undone', decided_by=%s, decided_at=NOW() WHERE id=%s AND tenant_id=%s",
                    (actor["label"][:200], int(sid), tenant_id))
        conn.commit()
        cur.close()
    finally:
        conn.close()
    insert_audit_log(admin_username=_store_info_actor(customer)["audit_username"], action="inbox_answer_undone",
                     tenant_id=tenant_id, details={"answer_id": int(sid), "result": result})
    return jsonify({"ok": True, "result": result})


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
                "del": "Where the business delivers: only the names of the places or areas, separated by commas",
                "pay_other": "Ways customers can pay (never payment terms such as days to pay or deposits)",
                # 11 Dec 2026 (Set up your AI Agent): more drafted from the website.
                "addr": "The business's address (street, town, postcode)",
                # payment_terms is never drafted (user, 23 Dec 2026): each business types its own.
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


@guardrail_inbox_bp.route("/inbox/api/learned")
def inbox_learned():
    """The note above the reply box: the saved answer from this chat, with Undo."""
    customer, tenant_id, actor, r = _ctx()
    if r:
        return jsonify({}), 401
    key = (request.args.get("key") or "")[:200]
    conn = get_db_connection()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        _ensure(cur)
        conn.commit()
        cur.execute("""SELECT id, question, answer FROM faq_suggestions
                        WHERE tenant_id=%s AND chat_key=%s AND status IN ('saved','learned') ORDER BY id DESC LIMIT 1""", (tenant_id, key))
        row = cur.fetchone()
        if row:      # edited or removed since on Set up your AI Agent → no longer this answer
            cur.execute("SELECT data->'faqs' AS faqs FROM ai_business_profile WHERE tenant_id=%s", (tenant_id,))
            faqs = (cur.fetchone() or {}).get("faqs") or []
            if not any(_same(f.get("q"), row["question"]) and (f.get("a") or "").strip() == (row["answer"] or "").strip()
                       for f in faqs if isinstance(f, dict)):
                row = None
        return jsonify(dict(row) if row else {})
    except Exception as e:
        conn.rollback()
        print("⚠️ learned note:", e)
        return jsonify({})
    finally:
        conn.close()
