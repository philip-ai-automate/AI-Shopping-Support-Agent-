"""Admin > Settings > Fact check, and the questions on a business's own setup page (26 Dec 2026).
Approved mock-up: https://claude.ai/artifact/CsmPk8xGuMd4eonyYmnJrm. Only staff ticked for
"Fact check" in Settings > Team can open it (View) or change the rules (Modify); the owner always can."""
import os

import requests
from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for

import fact_problems as FP
import fact_rules as R

fact_check_bp = Blueprint("fact_check", __name__)
LISTS = {
    "no": {"name": "Ways of saying no", "tip": "Sentences that tell a buyer something isn\u2019t offered",
           "what": "When a reply says this, the check searches the business\u2019s product list again before it is sent.",
           "c1": "Words", "c2": "What the check does", "does": "Searches the product list again", "ph": "e.g. we don\u2019t really do those"},
    "promise": {"name": "Promises", "tip": "Words that promise something for the business",
                "what": "A reply can only say this when the business\u2019s own information says it too.",
                "c1": "Words", "c2": "What it promises", "ph": "e.g. guaranteed", "options": R.ABOUT},
    "proof": {"name": "Where the proof is", "tip": "Which information proves a claim",
              "what": "When a reply uses these words, the check reads the information that can prove it.",
              "c1": "Words in the reply", "c2": "Look in", "ph": "e.g. courier", "options": R.PLACES},
    "fine": {"name": "Always fine", "tip": "Sentences the check must never stop",
             "what": "The check never stops these sentences. Prices are always checked.",
             "c1": "Sentence", "c2": "What the check does", "does": "Lets it through", "ph": "e.g. How many do you need?"},
}
LANGS = ["English", "French", "Spanish", "Portuguese", "Arabic", "German", "Italian", "Dutch", "Polish", "Turkish", "Chinese", "Other"]


def _gate(action="view"):
    from portal_admin_routes import _require_admin
    return _require_admin("fact_check", action)


def _me():
    from portal_admin_routes import _admin_user, _is_owner
    from flask import session
    own = _is_owner()
    return {"name": _admin_user(), "owner": own,
            "edit": own or bool((session.get("portal_admin_permissions") or {}).get("fact_check", {}).get("modify"))}


def _audit(action, details):
    try:
        from portal_admin_routes import insert_audit_log
        insert_audit_log(admin_username=_me()["name"], action=action, details=details)
    except Exception as e:
        print("\u26a0\ufe0f fact check audit:", e)


@fact_check_bp.route("/admin/settings/fact-check")
def shared():
    r = _gate()
    if r:
        return r
    return render_template("portal/admin_fact_check.html", tab="shared", me=_me(), list=FP.shared(), n=FP.asked_count(), days=FP.DAYS,
                           least=FP.MIN_BUSINESSES)


@fact_check_bp.route("/admin/settings/fact-check/rules", methods=["GET", "POST"])
def rules():
    r = _gate("modify" if request.method == "POST" else "view")
    if r:
        return r
    kind = (request.values.get("list") or "no")
    kind = kind if kind in LISTS else "no"
    if request.method == "POST":
        act = request.form.get("action")
        try:
            if act == "add":
                rid = R.add(kind, request.form.get("words"), request.form.get("target") or "", request.form.get("language"), _me()["name"])
                _audit("fact_rule_added", {"rule_id": rid, "list": kind})
                flash("Added for every business. It is used within a minute.", "success")
                return redirect(url_for("fact_check.rules", list=kind))
            rid = int(request.form.get("id") or 0)
            if act == "remove" and R.remove(rid, _me()["name"]):
                _audit("fact_rule_removed", {"rule_id": rid, "list": kind})
                return redirect(url_for("fact_check.rules", list=kind, removed=rid))
            if act == "undo" and R.put_back(rid):
                _audit("fact_rule_put_back", {"rule_id": rid, "list": kind})
        except ValueError as e:
            flash(str(e), "danger")
            return redirect(url_for("fact_check.rules", list=kind, add=1, words=(request.form.get("words") or "")[:300]))
        return redirect(url_for("fact_check.rules", list=kind))
    gone = None
    if (request.args.get("removed") or "").isdigit():
        gone = (R._rows("SELECT id, words FROM fact_rules WHERE id=%s AND removed_at IS NOT NULL", (int(request.args["removed"]),)) or [None])[0]
    return render_template("portal/admin_fact_check.html", tab="rules", me=_me(), lists=LISTS, kind=kind, cat=LISTS[kind],
                           rows=[x for x in R.rules(fresh=True) if x["kind"] == kind], langs=LANGS, gone=gone)


@fact_check_bp.route("/admin/settings/fact-check/test", methods=["GET", "POST"])
def test():
    r = _gate()
    if r:
        return r
    names = R._rows("SELECT id, name FROM tenants WHERE COALESCE(name,'')<>'' AND name NOT LIKE 'Deleted account%%' ORDER BY lower(name)")
    tid, text, res = request.form.get("tenant_id") or "", (request.form.get("text") or "")[:4000], None
    if request.method == "POST":
        if not tid.isdigit() or not any(x["id"] == int(tid) for x in names):
            flash("Choose a business first.", "danger")
        elif not text.strip():
            flash("Paste a reply first.", "danger")
        else:
            try:
                a = requests.post(os.getenv("AI_BACKEND_URL", "http://127.0.0.1:8000").rstrip("/") + "/guardrail/test-reply", timeout=30,
                                  headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")},
                                  json={"tenant_id": int(tid), "text": text})
                a.raise_for_status()
                res = a.json()["sentences"]
            except Exception as e:
                print("\u26a0\ufe0f fact check test:", e)
                flash("The check didn\u2019t answer. Try again.", "danger")
    return render_template("portal/admin_fact_check.html", tab="test", me=_me(), names=names, tid=tid, text=text, res=res,
                           stopped=sum(not x["ok"] for x in res or []))


@fact_check_bp.route("/ai-agent/about-your-business/buyers-asked/<int:qid>", methods=["POST"])
def buyers_asked(qid: int):
    from guardrail_inbox_routes import _can_edit_about, _ctx
    customer, tenant_id, actor, r = _ctx()
    if r:
        return jsonify({"ok": False, "error": "Please sign in again."}), 401
    if not _can_edit_about():
        return jsonify({"ok": False, "error": "You don\u2019t have permission to change this page. Ask the account owner."}), 403
    d = request.get_json(silent=True) or {}
    try:
        out = FP.undo(tenant_id, qid, actor["label"]) if d.get("undo") else FP.answer(tenant_id, qid, str(d.get("value") or "")[:1200], actor["label"])
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    from portal_routes import _store_info_actor, insert_audit_log
    insert_audit_log(admin_username=_store_info_actor(customer)["audit_username"],
                     action="buyers_asked_undone" if d.get("undo") else "buyers_asked_answered", tenant_id=tenant_id, details={"question_id": qid})
    return jsonify({"ok": True, **out})
