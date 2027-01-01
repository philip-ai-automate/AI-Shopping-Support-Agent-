"""AI Agent > Test your AI Agent (28 Dec 2026). Logic: agent_test.py. Open to whoever can open Set up your AI Agent."""
import re

from flask import Blueprint, Response, jsonify, render_template, request

import agent_test as AT
from about_business_routes import VIEW_KEYS, _ai_off_by_plan, _db, _guard
from feature_access import team_feature

agent_test_bp = Blueprint("agent_test", __name__)
MAX_FILE = 15 * 1024 * 1024


@agent_test_bp.context_processor
def _menu_plan():
    from portal_routes import _inject_granted_features
    return _inject_granted_features()


def _off(tenant_id: int) -> str:
    import about_business as AB
    conn, cur = _db()
    try:
        info = AB.business_info(cur, tenant_id)
    finally:
        cur.close(); conn.close()
    if not _ai_off_by_plan(info):
        return ""
    return ("Your AI Agent is switched off. Switch it on to test it." if info.get("ai_enabled") is False
            else "Your plan doesn't include the AI Agent yet. Start your free trial or choose a plan to test it.")


def _call(src):
    """(tenant_id, channel, sid, None) or (.., error response) for the page's own requests."""
    _c, tenant_id, err = _guard(edit=False)
    if err:
        return None, None, None, (jsonify({"ok": False, "error": "Please reload the page and log in again."}), 401)
    ch, sid = (src.get("ch") or ""), re.sub(r"[^a-z0-9]", "", (src.get("sid") or "").lower())[:16]
    if ch not in AT.CHANNELS or len(sid) < 8:
        return None, None, None, (jsonify({"ok": False, "error": "Please reload the page."}), 400)
    return tenant_id, ch, sid, None


@agent_test_bp.route("/ai-agent/test", methods=["GET"])
@team_feature(*VIEW_KEYS)
def page():
    customer, tenant_id, err = _guard(edit=False)
    if err:
        return err
    import photo_intake
    import quote_design as qd
    name = qd.profile(tenant_id)["name"] or "Your business"
    return render_template("portal/agent_test.html", customer=customer, biz=name, initials=qd._initials(name), off=_off(tenant_id),
                           photos=photo_intake.on_for(tenant_id), max_photos=photo_intake.settings()["max_photos"],
                           file_types=__import__("customer_files").picker(tenant_id))


@agent_test_bp.route("/ai-agent/test/send", methods=["POST"])
@team_feature(*VIEW_KEYS)
def send():
    tenant_id, ch, sid, err = _call(request.form)
    if err:
        return err
    off = _off(tenant_id)
    if off:
        return jsonify({"ok": False, "error": off})
    files = []
    for f in request.files.getlist("files")[:12]:
        data = f.read(MAX_FILE + 1)
        if len(data) > MAX_FILE:
            return jsonify({"ok": False, "error": f"{f.filename} is too big. Photos and files can be up to 15 MB."})
        if data:
            files.append((f.filename or "photo.jpg", data))
    text = (request.form.get("message") or "").strip()
    if not text and not files:
        return jsonify({"ok": False, "error": "Type a message or add a photo first."})
    return jsonify(AT.ask(tenant_id, ch, sid, text, files, request.form.get("subject") or ""))


@agent_test_bp.route("/ai-agent/test/quote", methods=["POST"])
@team_feature(*VIEW_KEYS)
def quote():
    tenant_id, ch, sid, err = _call(request.get_json(silent=True) or {})
    if err:
        return err
    try:
        return jsonify(dict(AT.quote(tenant_id, ch, sid), ok=True))
    except Exception as e:
        print(f"⚠️ agent_test quote tenant={tenant_id}: {str(e)[:300]}")
        return jsonify({"ok": False, "error": "The quotation couldn't be made just now. Send another message to try again."})


@agent_test_bp.route("/ai-agent/test/approve", methods=["POST"])
@team_feature(*VIEW_KEYS)
def approve():
    d = request.get_json(silent=True) or {}
    tenant_id, ch, sid, err = _call(d)
    if err:
        return err
    if not str(d.get("id") or "").isdigit():
        return jsonify({"ok": False, "error": "This test quotation is gone. Start the test again."}), 400
    return jsonify(AT.approve(tenant_id, ch, sid, int(d["id"]), request.url_root.rstrip("/")))


def _row(qid):
    _c, tenant_id, err = _guard(edit=False)
    if err:
        return None, None, err
    row = AT.get(tenant_id, qid)
    return tenant_id, row, None if row else (render_template("portal/agent_test_doc.html", row=None), 404)


@agent_test_bp.route("/ai-agent/test/quotation/<int:qid>", methods=["GET"])
@team_feature(*VIEW_KEYS)
def document(qid):
    _t, row, err = _row(qid)
    return err or render_template("portal/agent_test_doc.html", row=row)


@agent_test_bp.route("/ai-agent/test/quotation/<int:qid>/view", methods=["GET"])
@team_feature(*VIEW_KEYS)
def view(qid):
    tenant_id, row, err = _row(qid)
    if err:
        return err
    return Response(AT.html(tenant_id, row), headers={"X-Frame-Options": "SAMEORIGIN", "Cache-Control": "private, no-store"})


@agent_test_bp.route("/ai-agent/test/quotation/<int:qid>.pdf", methods=["GET"])
@team_feature(*VIEW_KEYS)
def pdf(qid):
    tenant_id, row, err = _row(qid)
    if err:
        return err
    return Response(AT.pdf(tenant_id, row), mimetype="application/pdf",
                    headers={"Content-Disposition": 'inline; filename="test-quotation.pdf"', "Cache-Control": "private, no-store"})
