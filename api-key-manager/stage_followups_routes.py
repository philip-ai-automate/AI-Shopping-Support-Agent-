"""
stage_followups_routes.py — CRM › Pipeline Settings › Automatic follow-ups ›
How your AI Agent writes follow-ups (8 Dec 2026, approved mock-up
https://claude.ai/artifact/WaucrJbDvUV47FJm8tGnr4 screen 2).

One page: the business's writing guide for each stage, and a preview of what
its AI Agent would write for three sample customers. Saving needs
crm.pipeline_settings_edit; viewing and the preview need
crm.pipeline_settings_view. The preview never sends anything.
"""
import time

from flask import Blueprint, jsonify, redirect, render_template, request, url_for

import stage_followups as SF
from feature_access import team_feature
from portal_routes import (
    _current_actor, _customer_id, _get_customer, _inject_granted_features, _require_login,
    _require_plan_sub_feature, _require_team_permission, _team_member_has_permission,
)

VIEW, EDIT = "crm.pipeline_settings_view", "crm.pipeline_settings_edit"
PREVIEWS_PER_MINUTE = 20

sfu_bp = Blueprint("sfu", __name__)
sfu_bp.context_processor(_inject_granted_features)
_preview_times = {}


def _guard(key: str):
    r = _require_login()
    if r:
        return None, None, r
    r = _require_team_permission(key)
    if r:
        return None, None, r
    customer = _get_customer(_customer_id())
    r = _require_plan_sub_feature(customer, VIEW, "Pipeline Settings")
    if r:
        return None, None, r
    return customer, int(customer["tenant_id"]), None


def _json_guard(key: str):
    customer, tid, r = _guard(key)
    if r:
        return None, None, (jsonify({"ok": False, "error": "You don't have access to this."}), 403)
    return customer, tid, None


def _sender(customer) -> str:
    label = (_current_actor(customer) or {}).get("label") or customer.get("first_name") or ""
    return label.split()[0] if label else ""


@sfu_bp.route("/sales-pipeline/settings/follow-up-guides")
@team_feature(VIEW)
def guides_page():
    customer, tid, r = _guard(VIEW)
    if r:
        return r
    s = SF.settings(tid)
    names = SF.stage_names(tid)
    gs = SF.guides(tid, s)
    stage = request.args.get("stage") or "lead"
    if stage not in gs:
        stage = "lead"
    stages = [{"key": st, "name": names[st], "on": s["stages"][st]["on"], "days": s["stages"][st]["days"],
               "when": SF.STAGE_WHEN[st]} for st in SF.STAGES if st not in SF.REMIND_ONLY]
    try:
        about_url = url_for("about.page")
    except Exception:
        about_url = "/ai-agent/about-your-business"
    return render_template(
        "portal/followup_guides.html", customer=customer, s=s, names=names, stage=stage, stages=stages,
        guides=gs, can_edit=_team_member_has_permission(EDIT), sender=_sender(customer),
        business=SF.business_info(tid)["name"], about_url=about_url, max_note=SF.MAX_NOTE,
    )


@sfu_bp.route("/sales-pipeline/settings/follow-up-guides/<stage>/save", methods=["POST"])
@team_feature(EDIT)
def guide_save(stage):
    customer, tid, r = _json_guard(EDIT)
    if r:
        return r
    if stage not in SF.STAGES or stage in SF.REMIND_ONLY:
        return jsonify({"ok": False, "error": "Unknown stage."}), 400
    g = SF.save_guide(tid, stage, request.get_json(silent=True) or {}, _current_actor(customer)["label"])
    return jsonify({"ok": True, "guide": g})


# ── Follow-ups › To approve (part 2, 8 Dec 2026, mock-up screen 3) ───────────
# Approve, edit, reject with a reason, write again, approve several, undo.
# Nothing is sent here: approved follow-ups go out at their own time (part 3).
# Every decision is saved to the customer's timeline.

import sfu_engine as SE  # noqa: E402
import staff_activity    # noqa: E402

FU_VIEW = "leads.page"


def _fu_guard():
    r = _require_login()
    if r or not _team_member_has_permission(FU_VIEW):
        return None, None, None, (jsonify({"ok": False, "error": "You don't have access to this."}), 403)
    customer = _get_customer(_customer_id())
    if _require_plan_sub_feature(customer, FU_VIEW, "Leads"):
        return None, None, None, (jsonify({"ok": False, "error": "Your plan doesn't include this."}), 403)
    from flask import session
    actor = _current_actor(customer) or {}
    return customer, int(customer["tenant_id"]), {"label": actor.get("label") or "", "key": actor.get("key") or "",
                                                  "owner": not session.get("team_member_id")}, None


def _may_decide(tid: int, item: dict, me: dict) -> bool:
    from portal_routes import _lead_visible
    if not _lead_visible(tid, item["lead_id"]):
        return False
    return SE.can_decide(item, SF.settings(tid)["approver"], me["key"], me["owner"])


def _timeline(tid: int, item: dict, action: str, words: str):
    try:
        staff_activity.log(action, tid, lead_id=item["lead_id"], detail=words[:500])
    except Exception as e:
        print("⚠️ sfu timeline:", e)


def _one(item_id: int, action: str):
    customer, tid, me, err = _fu_guard()
    if err:
        return err
    item = SE.get(tid, item_id)
    if not item:
        return jsonify({"ok": False, "error": "That follow-up is no longer there."}), 404
    if item["kind"] == "hand":
        return jsonify({"ok": False, "error": "This customer is waiting for your team: reply, or mark it handled."}), 409
    if not _may_decide(tid, item, me):
        return jsonify({"ok": False, "error": "Only the person who approves this deal's follow-ups can do this."}), 403
    data = request.get_json(silent=True) or {}
    reason = (data.get("reason") or "").strip()
    if action == "reject" and reason not in SE.REJECT_REASONS:
        reason = reason[:200] or "No reason given"
    ok, msg = SE.decide(tid, item_id, action, me["label"], me["key"],
                        subject=data.get("subject") if action == "approve" else None,
                        body=data.get("body") if action == "approve" and data.get("body") is not None else None,
                        reason=reason)
    if not ok:
        return jsonify({"ok": False, "error": msg}), 409
    step = f"{item['step_words']} ({item['stage_name']}, {item['channel_label']})"
    words = {"approve": f"Approved the AI Agent's {step}",
             "reject": f"Rejected the AI Agent's {step}: {reason.lower()}",
             "skip": f"Skipped the {step}",
             "done": f"Done: {step}" + (f": {reason}" if reason else ""),
             "later": f"Moved the {step} to tomorrow"}[action]
    _timeline(tid, item, {"approve": "followup_approved", "reject": "followup_rejected"}.get(action, "followup_done"), words)
    return jsonify({"ok": True})


@sfu_bp.route("/follow-ups/ai/<int:item_id>/<action>", methods=["POST"])
@team_feature(FU_VIEW)
def fu_decide(item_id: int, action: str):
    if action not in ("approve", "reject", "skip", "done", "later"):
        return jsonify({"ok": False, "error": "Unknown action."}), 404
    return _one(item_id, action)


@sfu_bp.route("/follow-ups/ai/<int:item_id>/handled", methods=["POST"])
@team_feature(FU_VIEW)
def fu_handled(item_id: int):
    """Board 12: Mark handled (dealt with another way, e.g. by phone). The
    deal's salesperson, the owner, or anyone for deals nobody has."""
    customer, tid, me, err = _fu_guard()
    if err:
        return err
    item = SE.get(tid, item_id)
    if not item or item["kind"] != "hand":
        return jsonify({"ok": False, "error": "This hand-over is no longer open."}), 404
    from portal_routes import _lead_visible
    lead_key = item.get("lead_key") or ""
    if not _lead_visible(tid, item["lead_id"]) or not (me["owner"] or not lead_key or lead_key == me["key"]):
        return jsonify({"ok": False, "error": "Only the person this customer belongs to, or the owner, can do this."}), 403
    import sfu_handover as HO
    ok, msg = HO.mark_handled(tid, item_id, me["label"], me["key"])
    return jsonify({"ok": ok, "message" if ok else "error": msg}), (200 if ok else 409)


@sfu_bp.route("/follow-ups/moved/<int:move_id>/undo", methods=["POST"])
@team_feature(FU_VIEW)
def fu_move_undo(move_id: int):
    """Board 13: Undo a move your AI Agent made (back to the step they were on).
    The customer's person, the owner, or anyone for customers nobody has."""
    customer, tid, me, err = _fu_guard()
    if err:
        return err
    import sfu_moves
    m = next((x for x in sfu_moves.recent(tid, days=90) if x["id"] == move_id), None)
    if not m:
        return jsonify({"ok": False, "error": "Nothing to undo."}), 404
    from portal_routes import _lead_visible
    key = m.get("assigned_key") or ""
    if not _lead_visible(tid, m["lead_id"]) or not (me["owner"] or not key or key == me["key"]):
        return jsonify({"ok": False, "error": "Only the person this customer belongs to, or the owner, can do this."}), 403
    ok, msg = sfu_moves.undo(tid, move_id, me["label"], me["key"])
    return jsonify({"ok": ok, "message" if ok else "error": msg or "Back on the step it was on. Follow-ups start again."}), \
        (200 if ok else 409)


@sfu_bp.route("/follow-ups/ai/approve-many", methods=["POST"])
@team_feature(FU_VIEW)
def fu_approve_many():
    customer, tid, me, err = _fu_guard()
    if err:
        return err
    ids = [int(i) for i in ((request.get_json(silent=True) or {}).get("ids") or []) if str(i).isdigit()][:100]
    done, skipped = [], 0
    for i in ids:
        item = SE.get(tid, i)
        if not item or item["kind"] != "ai" or not _may_decide(tid, item, me):
            skipped += 1
            continue
        ok, _ = SE.decide(tid, i, "approve", me["label"], me["key"])
        if ok:
            done.append(i)
            _timeline(tid, item, "followup_approved",
                      f"Approved the AI Agent's {item['step_words']} ({item['stage_name']}, {item['channel_label']})")
        else:
            skipped += 1
    return jsonify({"ok": True, "ids": done, "skipped": skipped})


@sfu_bp.route("/follow-ups/ai/undo", methods=["POST"])
@team_feature(FU_VIEW)
def fu_undo():
    customer, tid, me, err = _fu_guard()
    if err:
        return err
    ids = [int(i) for i in ((request.get_json(silent=True) or {}).get("ids") or []) if str(i).isdigit()][:100]
    mine = []
    for i in ids:
        item = SE.get(tid, i)
        if item and _may_decide(tid, item, me):
            mine.append(i)
    n = SE.undo(tid, mine, me["key"])
    if not n:
        return jsonify({"ok": False, "error": f"Too late to undo: it can only be undone within {SE.UNDO_MINUTES} minutes, "
                                              "before it is sent."}), 409
    for i in mine:
        item = SE.get(tid, i)
        if item:
            _timeline(tid, item, "followup_done", f"Undid the decision on the {item['step_words']} ({item['stage_name']})")
    return jsonify({"ok": True, "n": n})


@sfu_bp.route("/follow-ups/ai/<int:item_id>/rewrite", methods=["POST"])
@team_feature(FU_VIEW)
def fu_rewrite(item_id: int):
    customer, tid, me, err = _fu_guard()
    if err:
        return err
    item = SE.get(tid, item_id)
    if not item or not _may_decide(tid, item, me):
        return jsonify({"ok": False, "error": "You can't change this follow-up."}), 403
    key = (tid, "rw")
    now = time.time()
    times = [t for t in _preview_times.get(key, []) if now - t < 60]
    if len(times) >= PREVIEWS_PER_MINUTE:
        return jsonify({"ok": False, "error": "Please wait a minute before writing more."}), 429
    _preview_times[key] = times + [now]
    ok, msg = SE.rewrite(tid, item_id)
    if not ok:
        return jsonify({"ok": False, "error": msg}), 409
    item = SE.get(tid, item_id)
    return jsonify({"ok": True, "subject": item["subject"], "body": item["body"], "used": SE.facts_for(tid, item),
                    "rewrites_left": SE.MAX_REWRITES - int(item["rewrites"])})


# ── Part 3 (8 Dec 2026): sending ─────────────────────────────────────────────
# Email signature (Settings › Channels › Email › Signature, mock-up screen 6),
# (WhatsApp templates and "Send on Messenger" removed 9 Dec 2026, board 11.)

import sfu_send as SS  # noqa: E402
from feature_access import any_team_member  # noqa: E402


def _sig_people(customer, me: dict) -> list:
    """Whose signature this person may set: their own; the owner (or anyone who
    may edit Pipeline Settings) also everyone's and the business's."""
    from portal_routes import _lead_assignees
    tid = int(customer["tenant_id"])
    boss = me["owner"] or _team_member_has_permission(EDIT)
    people = []
    for p in _lead_assignees(tid, customer):
        if boss or p["key"] == me["key"]:
            name, mail = SS._person_email_simple(tid, p["key"])
            people.append({"key": p["key"], "label": p["display"] + (" (you)" if p["key"] == me["key"] else ""),
                           "email": mail})
    if boss:
        from portal_routes import _get_email_sender
        snd = _get_email_sender(tid) or {}
        people.append({"key": "business", "label": "Business address", "email": snd.get("from_email") or ""})
    return people


def _sig_guard():
    r = _require_login()
    if r:
        return None, None, None, r
    customer = _get_customer(_customer_id())
    from flask import session
    actor = _current_actor(customer) or {}
    me = {"label": actor.get("label") or "", "key": actor.get("key") or "", "owner": not session.get("team_member_id")}
    return customer, int(customer["tenant_id"]), me, None


@sfu_bp.route("/channels/email/signature", methods=["GET", "POST"])
@any_team_member
def signature_page():
    customer, tid, me, r = _sig_guard()
    if r:
        return r
    from flask import flash
    people = _sig_people(customer, me)
    keys = [p["key"] for p in people]
    asked = request.values.get("who") or me["key"]
    if request.method == "POST" and asked not in keys:
        flash("You can only change your own signature.", "danger")
        return redirect(url_for("sfu.signature_page"))
    who = asked if asked in keys else (me["key"] if me["key"] in keys else (keys[0] if keys else me["key"]))
    boss = me["owner"] or _team_member_has_permission(EDIT)
    if request.method == "POST":
        if boss and request.form.get("sig_mode") in dict(SF.SIG_MODES):
            SS.set_sig_mode(tid, request.form.get("sig_mode"), me["label"])
        f = request.files.get("image")
        data = f.read(SS.SIG_MAX_BYTES + 1) if f and f.filename else None
        ok, words = SS.save_signature(tid, who, request.form.get("kind") or "none", me["label"], image=data,
                                      width=request.form.get("width"), link=request.form.get("link"),
                                      html=request.form.get("html") if request.form.get("kind") == "html" else None,
                                      keep_image=request.form.get("remove_image") != "1")
        flash(words, "success" if ok else "danger")
        return redirect(url_for("sfu.signature_page", who=who))
    sig = SS.signature(tid, who)
    return render_template("portal/email_signature.html", customer=customer, people=people, who=who, sig=sig,
                           sig_mode=SS.sig_mode(tid), sig_modes=SF.SIG_MODES, boss=boss,
                           widths=SS.SIG_WIDTHS, max_html=SS.SIG_MAX_HTML,
                           business=SF.business_info(tid).get("name") or "",
                           sender=next((p["label"].replace(" (you)", "") for p in people if p["key"] == who), ""))


@sfu_bp.route("/channels/email/signature/image")
@any_team_member
def signature_image():
    customer, tid, me, r = _sig_guard()
    if r:
        return r
    who = request.args.get("who") or me["key"]
    if who not in [p["key"] for p in _sig_people(customer, me)]:
        return ("", 404)
    sig = SS.signature(tid, who)
    if not sig.get("image"):
        return ("", 404)
    from flask import Response
    return Response(sig["image"], mimetype=sig.get("mime") or "image/png",
                    headers={"Cache-Control": "private, max-age=60", "X-Content-Type-Options": "nosniff"})


@sfu_bp.route("/channels/email/signature/test", methods=["POST"])
@any_team_member
def signature_test():
    """Send me a test: an example follow-up with this signature, to me."""
    customer, tid, me, r = _sig_guard()
    if r:
        return jsonify({"ok": False, "error": "Please log in again."}), 403
    who = (request.get_json(silent=True) or {}).get("who") or me["key"]
    if who not in [p["key"] for p in _sig_people(customer, me)]:
        return jsonify({"ok": False, "error": "You can only test your own signature."}), 403
    _, my_email = SS._person_email_simple(tid, me["key"])
    if not my_email:
        return jsonify({"ok": False, "error": "Your login has no email address to send the test to."}), 400
    key = (tid, "sigtest")
    now = time.time()
    times = [t for t in _preview_times.get(key, []) if now - t < 60]
    if len(times) >= 3:
        return jsonify({"ok": False, "error": "Please wait a minute before sending another test."}), 429
    _preview_times[key] = times + [now]
    from portal_routes import _get_email_sender
    import zeptomail_api
    snd = _get_email_sender(tid)
    if not snd:
        return jsonify({"ok": False, "error": "No email sending address is set up for this business yet."}), 400
    biz = SF.business_info(tid).get("name") or ""
    html, inline = SS.sig_block(SS.signature(tid, who))
    text = ("Hi Daniel,\n\nThanks for your enquiry about 50 ergonomic office chairs. You mentioned delivery to "
            "Manchester by the end of March, and we can do that.\n\nWould you like the price and availability, or is "
            "there anything I can answer?\n\n(This is a test of your email signature. Daniel is an example customer.)")
    ok, err = zeptomail_api.send_email(snd["token"], snd["from_email"], snd.get("from_name") or biz, my_email, "",
                                       "Test: your follow-up email signature", SS.email_html(text, html),
                                       inline_images=inline)
    return (jsonify({"ok": True, "message": f"Test sent to {my_email}."}) if ok else
            (jsonify({"ok": False, "error": f"The test couldn't be sent: {err}"}), 502))


# ── Part 4 (8 Dec 2026): follow-ups in the Inbox (mock-up screen 4) ──────────
# A sent follow-up in the chat says which one it was and who approved it.

@sfu_bp.app_context_processor
def _sfu_inbox_helpers():
    def _tid():
        try:
            c = _get_customer(_customer_id())
            return int(c["tenant_id"]) if c else None
        except Exception:
            return None

    def sfu_caption(prefix, msg_id):
        try:
            tid = _tid()
            return SE.caption(tid, f"{prefix}:{int(msg_id)}") if tid else None
        except Exception as e:
            print("⚠️ sfu caption:", e)
            return None

    return {"sfu_caption": sfu_caption}


# ── Daily follow-up list (8 Dec 2026, mock-up screen 7) ──────────────────────
# "Read and approve" / "Send" / "Call" on the list open this page: the whole
# follow-up the AI Agent wrote, exactly as the customer will get it, with
# Approve and send, Edit, Don't send and Next. Nothing is approved from the
# email or the phone notification itself.

def _my_list_urls(tid: int, me: dict) -> list:
    import datetime as _d
    import followup_list as FL
    from team_performance import tz_for
    conn, cur = FL._db()
    try:
        everyone = FL.people(cur, tid)
    finally:
        cur.close(); conn.close()
    person = next((p for p in everyone if p["key"] == me["key"]), None)
    if not person and me["owner"]:
        person = next((p for p in everyone if p["kind"] == "owner"), None)
    if not person:
        return []
    owner_key = next((p["key"] for p in everyone if p["kind"] == "owner"), "")
    lst = FL.build(tid, person, everyone, FL.rows_by_person(tid, owner_key, _d.datetime.now(tz_for(tid)).date()))
    return [(r["url"], r["who"]) for r in lst["rows"] + lst["team"]]


@sfu_bp.route("/follow-ups/ai/<int:item_id>/read")
@team_feature(FU_VIEW)
def fu_read(item_id: int):
    customer, tid, me, err = _fu_guard()
    if err:
        return redirect(url_for("portal.follow_ups_page"))
    item = SE.get(tid, item_id)
    from portal_routes import _lead_visible
    if not item or not _lead_visible(tid, item["lead_id"]):
        return render_template("portal/follow_up_read.html", item=None, customer=customer)
    import datetime as _d
    from team_performance import tz_for
    tz = tz_for(tid)
    conn, cur = SS._db()
    try:
        lead = SS._lead(cur, tid, item["lead_id"]) or {}
        from_name, from_email, reply_to = "", "", ""
        if item["channel"] == "email" and lead:
            # Exactly the address it will go from (the same rule as sending).
            r = SS.email_from(cur, tid, lead, item.get("to_addr"))
            from_name, from_email, reply_to = r.get("name") or "", r.get("email") or "", r.get("reply_to") or ""
    finally:
        cur.close(); conn.close()
    sig_html = ""
    if item["channel"] == "email":
        sig = SS.signature_for(tid, item.get("lead_key") or "")
        sig_html, _imgs = SS.sig_block(sig, url_for("sfu.signature_image", who=sig.get("owner_key") or "business")
                                       if sig.get("kind") == "image" else None)
    urls = _my_list_urls(tid, me)
    here = f"/follow-ups/ai/{item_id}/read"
    pos = next((i for i, (u, _w) in enumerate(urls) if u == here), None)
    nxt = urls[pos + 1] if pos is not None and pos + 1 < len(urls) else None
    since = (item.get("created_at") or _d.datetime.now(_d.timezone.utc)).astimezone(tz)
    today = _d.datetime.now(tz).date()
    late = since.date() < today
    since_words = ("Today" if not late else "Waiting since yesterday" if since.date() == today - _d.timedelta(days=1)
                   else "Waiting since " + since.strftime("%a %-d %b"))
    return render_template("portal/follow_up_read.html", item=item, lead=lead, customer=customer,
                           from_name=from_name, from_email=from_email, reply_to=reply_to, sig_html=sig_html,
                           pos=(pos + 1) if pos is not None else None, total=len(urls), nxt=nxt,
                           since_words=since_words, late=late,
                           may=_may_decide(tid, item, me), is_open=item["status"] in ("waiting", "todo"))


@sfu_bp.route("/follow-ups/ai/<int:item_id>/talk")
@team_feature(FU_VIEW)
def fu_talk(item_id):
    """The last messages with this customer, shown beside the follow-up (26 Dec 2026)."""
    customer, tid, me, err = _fu_guard()
    if err:
        return err
    from portal_routes import _lead_visible
    it = SE.get(tid, item_id)
    if not it or not _lead_visible(tid, it["lead_id"]):
        return jsonify({"ok": False, "error": "This follow-up is no longer there."}), 404
    import sfu_send
    conn, cur = SE._db()
    try:
        lead = sfu_send._lead(cur, tid, it["lead_id"])
        sit = SE.situation(cur, tid, lead) if lead else {"convo": []}
        conn.commit()
    finally:
        cur.close(); conn.close()
    return jsonify({"ok": True, "talk": [{"in": m["by"] == "customer", "text": (m["text"] or "")[:400]}
                                         for m in sit["convo"] if m.get("text") and m["by"] != "team_note"][-4:]})
