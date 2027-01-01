"""AI Agent › About your business (22 Nov 2026). Logic: about_business.py.

Replaces the Store Information pages and the WhatsApp / Website AI Instruction
pages (their old addresses open this page). The website connect / sync pages
stay where they are and are reached from the page's website section.
"""
import os
import re
import uuid

import psycopg2.extras
import requests
from flask import g, Blueprint, flash, jsonify, redirect, render_template, request, session, url_for

import about_business as AB
from about_business_prompt import DAYS, IF_NOT, TASKS, pay_options, task_group
from feature_access import team_feature

about_bp = Blueprint("about", __name__)


@about_bp.context_processor
def _menu_plan():
    """The menu padlocks need the plan list on every page (21 Dec 2026 fix: without it
    every menu item showed a padlock here, even on the free trial)."""
    from portal_routes import _inject_granted_features
    return _inject_granted_features()

_AI_URL = os.getenv("AI_BACKEND_URL", "http://127.0.0.1:8000").rstrip("/")
VIEW_KEYS = ("store.info", "ai.instructions_view")
EDIT_KEYS = ("store.info_edit", "ai.instructions_edit")


def _can(keys) -> bool:
    from portal_routes import _team_member_has_permission
    return any(_team_member_has_permission(k) for k in keys)


def _guard(edit: bool):
    """(customer, tenant_id, None) or (None, None, response)."""
    from portal_routes import _customer_id, _get_customer, _require_login, _require_plan_sub_feature
    r = _require_login()
    if r:
        return None, None, r
    customer = _get_customer(_customer_id())
    if not customer:
        return None, None, redirect(url_for("portal.login"))
    gate = _require_plan_sub_feature(customer, "store.info", "About your business")
    if gate:
        return None, None, gate
    if not _can(EDIT_KEYS if edit else VIEW_KEYS):
        flash("You don't have permission to change this page. Ask the account owner." if edit
              else "You don't have permission to open this page. Ask the account owner.", "warning")
        return None, None, redirect(url_for("portal.dashboard"))
    return customer, int(customer["tenant_id"]), None


def _db():
    from db import get_db_connection
    conn = get_db_connection()
    return conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def _plan_has(tenant_id: int, key: str) -> bool:
    from portal_routes import _get_tenant_plan, _plan_grants_feature
    try:
        return bool(_plan_grants_feature(_get_tenant_plan(tenant_id), key))
    except Exception:
        return False


def _payment_terms(tenant_id: int) -> str:
    try:
        import quote_design
        return (quote_design.get(tenant_id).get("payment_terms") or "").strip()
    except Exception:
        return ""


def _has_active_agent(cur, tenant_id: int):
    """The business's one active AI Agent profile (dict), or None (11 Dec 2026)."""
    cur.execute("SELECT id, system_prompt FROM tenant_agents WHERE tenant_id=%s AND is_active ORDER BY id LIMIT 1", (tenant_id,))
    r = cur.fetchone()
    if not r:
        return None
    return dict(r) if isinstance(r, dict) else {"id": r[0], "system_prompt": r[1]}


def _ai_off_by_plan(info: dict) -> bool:
    from portal_routes import AI_OFF_FREE_PLAN_SLUGS
    return info["plan_slug"] in AI_OFF_FREE_PLAN_SLUGS or info.get("ai_enabled") is False


@about_bp.route("/ai-agent/about-your-business", methods=["GET", "POST"])
@team_feature(*VIEW_KEYS)
def page():
    customer, tenant_id, err = _guard(edit=request.method == "POST")
    if err:
        return err
    AB.ensure_tables()
    conn, cur = _db()
    try:
        info = AB.business_info(cur, tenant_id)
        prod = AB.product_info(cur, tenant_id)
        prod["src"] = AB.product_source(tenant_id)
        web = AB.website_info(cur, tenant_id)
        p, first = AB.load(cur, tenant_id, info, prod)
        can_web = _plan_has(tenant_id, "store.website_connect")
        import one_instruction as OI
        info["one_instr"], _own_rules = OI.tenant_state(tenant_id)
        # Switched over to one instruction: the old own instructions now live in "Your own rules".
        owns = [] if info["one_instr"] else AB.own_instructions(info, _has_active_agent(cur, tenant_id))

        if request.method == "POST":
            from portal_routes import _store_info_actor, _kick_reembed, sync_all_to_meta, _WIZARD_MARKER, insert_audit_log
            actor = _store_info_actor(customer)
            newp = AB.from_form(request.form, info, p)
            import starter_questions as SQ
            old_sq = SQ.current(cur, tenant_id, p, info)
            sq_errs = SQ.from_form(request.form, newp)
            if sq_errs:
                flash("Starter questions not saved: " + " ".join(sq_errs), "warning")
            # 11 Dec 2026 (Set up your AI Agent): settings moved here from other pages.
            import setup_extras as SX
            owner_only_ok = not session.get("team_member_id")
            for e in SX.hold_from_form(request.form, newp, p):
                flash(e, "warning")
            if "stock_reply" in request.form and not request.form.get("stock_reply", "").strip() and newp.get("stock_reply"):
                flash("Your out-of-stock reply can’t be empty, so the one you had is kept.", "warning")
            if "business_country" in request.form and owner_only_ok:
                for w in SX.save_details(tenant_id, request.form, actor["audit_username"]):
                    flash(w, "warning")
            # Team hours are required (11 Dec 2026); saved once set or changed here.
            if request.form.get("hours_shown") == "1" and request.form.get("hours_on") == "1":
                h_on, h_days, h_errs = SX.hours_from_form(request.form)
                if h_errs:
                    flash("Team hours not saved: " + " ".join(h_errs), "warning")
                else:
                    SX.save_hours(tenant_id, h_on, h_days, actor["audit_username"])
                    info["cb_hours"] = AB.cb_hours(tenant_id)
            if "payment_terms" in request.form:       # every business (23 Dec 2026)
                SX.save_payment_terms(tenant_id, request.form.get("payment_terms"), actor["audit_username"])
            if request.form.get("tr_shown") == "1" and owner_only_ok:
                import chat_translate as _ct
                if _ct.allowed(tenant_id):
                    _ct.save_settings(tenant_id, request.form.get("tr_enabled") == "on",
                                      (request.form.get("team_lang") or "en").strip().lower(),
                                      (request.form.get("reply_mode") or "translate").strip().lower(), by_label="owner")
            newp["payment_terms"] = _payment_terms(tenant_id)
            _one = lambda t: (t or "").replace("\r\n", "\n")      # a line break is one character, as on the page
            if len(_one(newp["else_text"])) > 4000 and _one(newp["else_text"]) != _one(p.get("else_text")):   # never cut silently
                flash("“Anything else” is longer than 4,000 characters. Your AI Agent uses the first 4,000, so please shorten it.", "warning")
            if len(newp["faqs"]) > 40 and len(newp["faqs"]) > len(p.get("faqs") or []):
                flash("Your AI Agent uses the first 40 common questions. Please remove the ones you need least.", "warning")
            AB.save(conn, tenant_id, newp, actor["audit_username"], first, keep_old=bool(first and p.get("_old_too_long")))
            if request.form.get("sq_shown") == "1" and not sq_errs:
                new_qs = newp.get("starter_qs") or []
                SQ.save(conn, tenant_id, newp)
                if (old_sq["suggested"] or old_sq["qs"] != new_qs) and info.get("wa_on"):
                    bad = [f"{num}: {e}" for num, e in SQ.push_whatsapp(cur, tenant_id, new_qs) if e]
                    if bad:
                        flash("WhatsApp didn't take the starter questions for " + "; ".join(bad)
                              + ". The website chat box and the buttons still work.", "warning")
            forget_count(tenant_id)
            if info.get("one_instr") and request.form.get("instruction_shown") == "1":
                # 18 Dec 2026: one editable instruction, filled in with the standard by default.
                if OI.save_instruction(tenant_id, info.get("name"), request.form.get("ai_instruction") or "",
                                       actor["audit_username"]):
                    insert_audit_log(admin_username=actor["audit_username"], action="ai_instruction_saved",
                                     tenant_id=tenant_id, details={})
            prompt_changed = None
            for o in owns:
                if o["field"] not in request.form:
                    continue
                text = (request.form.get(o["field"]) or "").strip()[:20000]
                if o["column"] == "system_prompt" and not text:
                    from ai_default_instruction import default_instruction
                    text = default_instruction(info["name"], None)
                if text == o["text"]:
                    continue
                c2 = conn.cursor()
                if o["column"] == "agent":
                    if text:   # never left empty: the profile keeps its words if the box is cleared
                        c2.execute("UPDATE tenant_agents SET system_prompt=%s WHERE id=%s AND tenant_id=%s",
                                   (text, o["agent_id"], tenant_id))
                    conn.commit(); c2.close()
                    continue
                # An empty website instruction means the standard one is used.
                c2.execute(f"UPDATE tenants SET {o['column']}=%s WHERE id=%s", (text or None, tenant_id))
                conn.commit(); c2.close()
                if o["column"] == "system_prompt":
                    prompt_changed = text
            insert_audit_log(admin_username=actor["audit_username"], action="about_business_saved",
                             tenant_id=tenant_id, details={"first_time": first, "own_instruction_changed": bool(prompt_changed)})
            _kick_reembed()
            try:
                if prompt_changed:
                    sync_all_to_meta(tenant_id, system_prompt=prompt_changed, wizard_marker=_WIZARD_MARKER)
                else:
                    sync_all_to_meta(tenant_id, wizard_marker=_WIZARD_MARKER)
            except Exception as e:
                print("⚠️ about_business meta sync:", e)
            secs = AB.sections(info, newp, prod, web, can_web)
            if request.form.get("switch_offer") == "1":
                return redirect(url_for("about.page") + "#sec-about")
            if request.form.get("turn_on") == "1":
                return _turn_on(conn, cur, tenant_id, info, secs, actor)
            missing = [x for x in secs if x["status"] == "need"]
            if missing:
                flash("Saved. Still needed before your AI Agent can answer: " + ", ".join(x["title"] for x in missing) + ".", "warning")
            else:
                flash("Saved. Your AI Agent uses this from the next message.", "success")
            return redirect(url_for("about.page"))

        secs = AB.sections(info, p, prod, web, can_web)
        import setup_wizard as SW
        wiz = SW.context(cur, tenant_id, customer, p) if (info["wizard"] and _can(EDIT_KEYS)) else None
        group = task_group(info["model"], p.get("sells") or "products")
        return render_template(
            "portal/about_business.html", customer=customer, wiz=wiz, ch_from=SW.channel_name() if (info["wizard"] and not wiz) else "", info=info, p=p, first=first, secs=secs,
            sec={x["key"]: x for x in secs}, prod=prod, web=web, can_web=can_web, owns=owns,
            one=({"body": OI.filled_body(info.get("name")), "own": _own_rules, "always": OI.always_lines(),
                  "text": OI.edited_text(tenant_id) or OI.default_text(info.get("name"), _own_rules),
                  "edited": bool(OI.edited_text(tenant_id)),
                  **_rfq_block(tenant_id)}
                 if info.get("one_instr") else None),
            tasks=TASKS[group], if_not=IF_NOT, pay_opts=pay_options(p.get("sells") or "products"),
            days=DAYS, fixes=AB.corrections(cur, tenant_id), docs=AB.documents(cur, tenant_id),
            payment_terms=_payment_terms(tenant_id),
            starter=__import__("starter_questions").current(cur, tenant_id, p, info),
            complete=AB.complete(secs), ready=bool(info["ai_agent_ready"] or info["is_demo"]),
            ai_off=_ai_off_by_plan(info), can_edit=_can(EDIT_KEYS),
            asked=(__import__("fact_problems").card(tenant_id) if _can(EDIT_KEYS) else []),
            faq_pending=(__import__("guardrail_inbox_routes").pending_suggestions(tenant_id) if _can(EDIT_KEYS) else []),
            **_setup_context(tenant_id, info, p),
        )
    finally:
        cur.close(); conn.close()


def _setup_context(tenant_id: int, info: dict, p: dict) -> dict:
    """What the steps moved here from other pages need (11 Dec 2026)."""
    import setup_extras as SX
    out = {"det": SX.details(tenant_id), "hrs": SX.hours(tenant_id), "hold": SX.hold_messages(p),
           "rules": SX.handoff_rules(tenant_id), "always_rules": __import__("handover_standard").ALWAYS,
           "file_kinds": SX.files_state(p), "stock_ideas": AB.STOCK_IDEAS, "owner": not session.get("team_member_id"),
           # Hand-over rules keep their own permission (as on the old Handoff Rules page).
           "can_rules": _can(("ai.handoff_rules_edit",)), "can_rules_add": _can(("ai.handoff_rules_create",)),
           "can_rules_del": _can(("ai.handoff_rules_delete",)),
           "hours_days": SX.DAYS, "hold_token": SX.HOLD_TOKEN, "chat_tr": None, "tr_allowed": False}
    out["hrs_line"] = SX.hours_line(out["hrs"])
    import selling_currency as _sc0
    out["cur_sign"] = next((c["prefix"].strip() for c in _sc0.currencies() if c["code"] == out["det"].get("currency")), "")
    try:
        import chat_translate as _ct
        out["tr_allowed"] = bool(_ct.allowed(tenant_id))
        if out["tr_allowed"]:
            out["chat_tr"] = {"s": _ct.settings(tenant_id), "langs": sorted(_ct.LANG_NAMES.items(), key=lambda x: x[1])}
    except Exception as e:
        print("⚠️ setup page translation:", e)
    try:
        import selling_currency as _sc
        out["currencies"] = _sc.currencies()
    except Exception:
        out["currencies"] = []
    # Onboarding: once the must-haves are done, the page points to Channels next.
    out["channels_on"] = True
    conn, cur = _db()
    try:
        cur.execute("""SELECT (t.chatbox_seen_at IS NOT NULL)
                              OR EXISTS (SELECT 1 FROM wa_tenants w WHERE w.tenant_id=t.id AND w.active)
                              OR EXISTS (SELECT 1 FROM fb_pages f WHERE f.tenant_id=t.id AND f.active)
                              OR EXISTS (SELECT 1 FROM email_channels e WHERE e.tenant_id=t.id) AS on_
                         FROM tenants t WHERE t.id=%s""", (tenant_id,))
        r = cur.fetchone()
        out["channels_on"] = bool((r["on_"] if isinstance(r, dict) else r[0]) if r else True)
    except Exception as e:
        conn.rollback()
        print("⚠️ setup page channels:", e)
    finally:
        cur.close(); conn.close()
    return out


def _turn_on(conn, cur, tenant_id, info, secs, actor):
    from portal_routes import insert_audit_log
    if not AB.complete(secs):
        missing = [x["title"] for x in secs if x["status"] == "need"]
        flash("Saved. Before your AI Agent can answer, fill in: " + ", ".join(missing) + ".", "warning")
        return redirect(url_for("about.page"))
    cur.execute("UPDATE tenants SET ai_agent_ready=TRUE WHERE id=%s", (tenant_id,))
    conn.commit()
    insert_audit_log(admin_username=actor["audit_username"], action="ai_agent_turned_on", tenant_id=tenant_id, details={})
    if _ai_off_by_plan(info):
        flash("Saved. Your AI Agent is ready. It starts answering customers when your plan includes the AI Agent "
              "(start your free trial or choose a plan).", "success")
    else:
        flash("Your AI Agent is on. It answers new " + ("WhatsApp messages" if info["kind"] == "wa" else "chats")
              + " from now on. Your team can still take over any chat from the Inbox.", "success")
    return redirect(url_for("about.page"))


def _rfq_block(tenant_id) -> dict:
    """Step 12: "Added for the RFQ Agent" (board 2b), for businesses whose plan has it."""
    try:
        import rfq_agent, rfq_note, rfq_price
        if not rfq_agent.allowed(tenant_id):
            return {}
        return {"rfq_lines": rfq_note.page_lines(), "rfq_products": rfq_agent.has_products(tenant_id),
                "rfq_price_rules": rfq_price.instant_allowed(tenant_id)}
    except Exception as e:
        print("⚠️ instruction page RFQ block:", e)
        return {}


@about_bp.route("/ai-agent/about-your-business/test", methods=["POST"])
@team_feature(*VIEW_KEYS)
def test_chat():
    """Test chat: the business's own AI Agent answers, with what is saved now.
    Session ids start with playground- so they never show in the Inbox."""
    customer, tenant_id, err = _guard(edit=False)
    if err:
        return jsonify({"ok": False, "error": "Please reload the page and log in again."}), 401
    data = request.get_json(silent=True) or {}
    msg = (data.get("message") or "").strip()[:1000]
    sid = re.sub(r"[^a-z0-9]", "", (data.get("sid") or "").lower())[:24]
    if not msg or not sid:
        return jsonify({"ok": False, "error": "Type a message first."}), 400
    conn, cur = _db()
    try:
        info = AB.business_info(cur, tenant_id)
        if _ai_off_by_plan(info):
            return jsonify({"ok": False, "error": "Your plan doesn't include the AI Agent yet. Start your free trial or choose a plan to try it."})
        key = None
        if info["kind"] == "wa":
            cur.execute("SELECT phixtra_api_key FROM wa_tenants WHERE tenant_id=%s AND active AND phixtra_api_key IS NOT NULL LIMIT 1", (tenant_id,))
            r = cur.fetchone()
            key = r["phixtra_api_key"] if r else None
        if not key:
            cur.execute("""SELECT api_key_plain FROM api_keys WHERE tenant_id=%s AND is_active
                             AND COALESCE(api_key_plain,'') <> '' ORDER BY id DESC LIMIT 1""", (tenant_id,))
            r = cur.fetchone()
            key = r["api_key_plain"] if r else None
    finally:
        cur.close(); conn.close()
    if not key:
        return jsonify({"ok": False, "error": ("Connect your WhatsApp number first, then try the test chat."
                                               if info["kind"] == "wa" else "Connect your website first, then try the test chat.")})
    payload = {"api_key": key, "message": msg, "session_id": f"playground-ab{tenant_id}-{sid}"}
    if info["kind"] == "wa":
        payload["channel"] = "whatsapp"
    try:
        r = requests.post(f"{_AI_URL}/chat", json=payload, timeout=90,
                          headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")})
        out = r.json() if r.ok else {}
    except Exception as e:
        print("⚠️ about test chat:", e)
        out = {}
    reply = (out.get("reply") or "").strip()
    if out.get("quota_exceeded"):
        return jsonify({"ok": False, "error": "Your AI Agent has used all its replies, so it can't answer the test."})
    if not reply:
        return jsonify({"ok": False, "error": "Your AI Agent didn't answer. Please try again in a moment."})
    src = out.get("sources") if isinstance(out.get("sources"), dict) else {}
    return jsonify({"ok": True, "reply": reply, "handed_over": bool(out.get("handoff_triggered")),
                    "sources": src.get("items") or [], "not_found": bool(src.get("not_found")),
                    # RFQ Agent (board 2a): product, collected, still needed, price from the price rules
                    "rfq": out.get("rfq") if isinstance(out.get("rfq"), list) else [],
                    # AI sends made-to-order quotations (18 Dec 2026): the quotation message follows
                    "rfq_sending": bool(out.get("rfq_sending"))})


@about_bp.route("/ai-agent/about-your-business/test/later", methods=["GET"])
@team_feature(*VIEW_KEYS)
def test_chat_later():
    """Messages put in this test chat after the answer (the quotation your AI Agent sent)."""
    customer, tenant_id, err = _guard(edit=False)
    if err:
        return jsonify({"ok": False}), 401
    sid = re.sub(r"[^a-z0-9]", "", (request.args.get("sid") or "").lower())[:24]
    after = request.args.get("after", type=int) or 0
    if not sid:
        return jsonify({"ok": False}), 400
    import data_crypto
    conn, cur = _db()
    try:
        cur.execute("""SELECT id, content, sent_by_label FROM web_chat_replies
                        WHERE tenant_id=%s AND session_id=%s AND id > %s ORDER BY id LIMIT 5""",
                    (tenant_id, f"playground-ab{tenant_id}-{sid}", after))
        rows = cur.fetchall()
    finally:
        cur.close(); conn.close()
    return jsonify({"ok": True, "msgs": [{"id": r["id"], "text": data_crypto.dec(r["content"]),
                                          "who": r["sent_by_label"] or "AI Agent"} for r in rows]})


@about_bp.route("/ai-agent/about-your-business/document", methods=["POST"])
@team_feature(*VIEW_KEYS)
def document():
    customer, tenant_id, err = _guard(edit=True)
    if err:
        return err
    from portal_routes import _extract_file_text, _store_info_actor, _kick_reembed, sync_all_to_meta, _WIZARD_MARKER, insert_audit_log
    actor = _store_info_actor(customer)
    action = request.form.get("action")
    conn, cur = _db()
    try:
        if action == "upload":
            f = request.files.get("doc_file")
            title = (request.form.get("doc_title") or "").strip()[:200]
            name = (f.filename if f else "") or ""
            ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
            if not f or ext not in {".pdf", ".docx", ".txt", ".csv", ".json", ".xml"}:
                flash("Please choose a PDF, Word (.docx), text, CSV, JSON or XML file.", "warning")
                return redirect(url_for("about.page") + "#sec-docs")
            raw = f.read()
            import io

            class _F(io.BytesIO):
                pass
            shim = _F(raw); shim.filename = name
            try:
                text = _extract_file_text(shim)
            except Exception as e:
                print("⚠️ about document read:", e)
                text = ""
            if not text:
                flash("We couldn't read any text in that file. If it's a scanned picture, save it as text or Word first.", "warning")
                return redirect(url_for("about.page") + "#sec-docs")
            doc_id = f"store_info-{tenant_id}-upload-{uuid.uuid4().hex[:8]}"
            cur.execute("""INSERT INTO documents (id, tenant_id, type, title, content, file_bytes, file_name, updated_by, updated_at)
                           VALUES (%s, %s, 'store_info', %s, %s, %s, %s, %s, NOW())""",
                        (doc_id, tenant_id, title or name, text, psycopg2.Binary(raw), name, actor["audit_username"]))
            conn.commit()
            insert_audit_log(admin_username=actor["audit_username"], action="store_info_document_uploaded",
                             tenant_id=tenant_id, details={"doc_id": doc_id, "file_name": name})
            flash(f"'{title or name}' added. Your AI Agent can use it within a few minutes.", "success")
        elif action == "delete":
            doc_id = request.form.get("doc_id") or ""
            if doc_id.startswith(f"store_info-{tenant_id}-upload-"):
                cur.execute("DELETE FROM documents WHERE id=%s AND tenant_id=%s", (doc_id, tenant_id))
                conn.commit()
                insert_audit_log(admin_username=actor["audit_username"], action="store_info_document_deleted",
                                 tenant_id=tenant_id, details={"doc_id": doc_id})
                flash("Document removed.", "success")
    finally:
        cur.close(); conn.close()
    _kick_reembed()
    try:
        sync_all_to_meta(tenant_id, wizard_marker=_WIZARD_MARKER)
    except Exception as e:
        print("⚠️ about document meta sync:", e)
    return redirect(url_for("about.page") + "#sec-docs")


@about_bp.route("/ai-agent/about-your-business/correction", methods=["POST"])
@team_feature(*VIEW_KEYS)
def correction():
    customer, tenant_id, err = _guard(edit=True)
    if err:
        return err
    from portal_routes import _store_info_actor, _kick_reembed, sync_all_to_meta, _WIZARD_MARKER, insert_audit_log
    actor = _store_info_actor(customer)
    doc_id = request.form.get("doc_id") or ""
    if not doc_id.startswith(f"store_info-{tenant_id}-fix-"):
        return redirect(url_for("about.page") + "#sec-faq")
    conn, cur = _db()
    try:
        if request.form.get("action") == "delete":
            cur.execute("DELETE FROM documents WHERE id=%s AND tenant_id=%s", (doc_id, tenant_id))
            conn.commit()
            insert_audit_log(admin_username=actor["audit_username"], action="store_info_deleted",
                             tenant_id=tenant_id, details={"entry_id": doc_id})
            flash("Correction deleted.", "success")
        else:
            q = (request.form.get("question") or "").strip()[:250]
            a = (request.form.get("answer") or "").strip()[:4000]
            if not a:
                flash("Type the answer before saving the correction.", "warning")
                return redirect(url_for("about.page") + "#sec-faq")
            cur.execute("""UPDATE documents SET title=%s, content=%s, embedding=NULL, updated_by=%s, updated_at=NOW()
                            WHERE id=%s AND tenant_id=%s""", (q or "Customer question", a, actor["audit_username"], doc_id, tenant_id))
            conn.commit()
            insert_audit_log(admin_username=actor["audit_username"], action="store_info_updated",
                             tenant_id=tenant_id, details={"entry_id": doc_id})
            flash("Correction saved.", "success")
    finally:
        cur.close(); conn.close()
    _kick_reembed()
    try:
        sync_all_to_meta(tenant_id, wizard_marker=_WIZARD_MARKER)
    except Exception as e:
        print("⚠️ about correction meta sync:", e)
    return redirect(url_for("about.page") + "#sec-faq")


# ── Set up your AI Agent (11 Dec 2026): menu count + moved pages ─────────────
import time as _time

_COUNT_CACHE: dict = {}
_MOVED = {   # old pages whose settings now live on Set up your AI Agent → the step
    "portal.products": "products", "portal.products_store": "products", "portal.data_sources": "products",
    "portal.woo_sync": "products",
    "portal.store_info_website_connect": "website", "portal.store_info_website_sync": "website",
    "portal.store_info_website_delete": "website",
    "portal.handoff_rules": "handover",
    "portal.ai_agents": "else", "portal.ai_agents_new": "else", "portal.ai_agents_edit": "else",
}


def forget_count(tenant_id: int) -> None:
    _COUNT_CACHE.pop(int(tenant_id), None)


def setup_page_open() -> bool:
    """Can the person logged in open Set up your AI Agent? (plan + their role).
    When not, the moved pages stay where they were, so nobody loses access."""
    try:
        from portal_routes import _customer_id, _get_customer
        if not session.get("portal_logged_in"):
            return False
        if not _can(VIEW_KEYS):
            return False
        c = _get_customer(_customer_id())
        return bool(c) and _plan_has(int(c["tenant_id"]), "store.info")
    except Exception as e:
        print("⚠️ setup_page_open:", e)
        return False


@about_bp.app_context_processor
def _setup_count_ctx():
    def setup_needed_count() -> int:
        """Steps still needing the business (orange number in the menu)."""
        try:
            from portal_routes import _customer_id, _get_customer
            if not session.get("portal_logged_in"):
                return 0
            c = _get_customer(_customer_id())
            if not c:
                return 0
            tid = int(c["tenant_id"])
            hit = _COUNT_CACHE.get(tid)
            if hit and _time.time() - hit[1] < 120:
                g.setup_wizard_on = hit[2]
                return hit[0]
            conn, cur = _db()
            try:
                st = AB.setup_status(cur, tid)
            finally:
                cur.close(); conn.close()
            n = st["left"] if st.get("wizard") else len(st.get("needs") or [])
            g.setup_wizard_on = bool(st.get("wizard"))          # base.html: a channel pressed is explained first
            _COUNT_CACHE[tid] = (n, _time.time(), g.setup_wizard_on)
            return n
        except Exception as e:
            print("⚠️ setup_needed_count:", e)
            return 0
    return {"setup_needed_count": setup_needed_count, "setup_page_open": setup_page_open}


@about_bp.before_app_request
def _moved_pages_to_setup():
    """A moved page opened as a whole page goes to its step on Set up your AI
    Agent; inside the page's pop-ups and panels (an iframe) it still opens."""
    if request.method != "GET" or request.endpoint not in _MOVED:
        return None
    if request.headers.get("Sec-Fetch-Dest") != "document":
        return None
    if not setup_page_open():
        return None   # e.g. a team member allowed products but not this page: the old page still opens
    return redirect(url_for("about.page") + "#sec-" + _MOVED[request.endpoint])
