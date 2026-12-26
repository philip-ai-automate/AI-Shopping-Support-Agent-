"""RFQ Agent pages (Autonomous RFQ Agent, Part 1, 17 Dec 2026). Logic: rfq_agent.py.

Side menu "RFQ Agent": Requests (this page) · Products (My Products & Services,
filtered to Made to order: products have one place, decided 17 Dec 2026).
"""
import json
from datetime import datetime

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for

import rfq_agent as RA
from feature_access import team_feature, public_route

rfq_bp = Blueprint("rfq", __name__)


@rfq_bp.context_processor
def _menu_plan():
    """The menu padlocks need the plan list on every page (21 Dec 2026 fix: without it
    every menu item showed a padlock here, even on the free trial)."""
    from portal_routes import _inject_granted_features
    return _inject_granted_features()


def _guard():
    """(customer, tenant_id, None) or (None, None, response)."""
    from portal_routes import _quotes_guard
    customer, tenant_id, err = _quotes_guard()
    if err:
        return None, None, err
    if not RA.allowed(tenant_id):
        flash("The Autonomous RFQ Agent is on every paid plan.", "warning")
        return None, None, redirect(url_for("portal.dashboard"))
    return customer, tenant_id, None


def _ago(t, now) -> str:
    if not t:
        return "—"
    s = (now - t).total_seconds()
    if s < 3600:
        return f"{max(1, int(s // 60))} min"
    if s < 86400:
        return f"{int(s // 3600)} h {int(s % 3600 // 60)} min"
    return f"{int(s // 86400)} days"


def _span(a, b) -> str:
    if not a or not b:
        return "—"
    s = max(0, (b - a).total_seconds())
    if s < 3600:
        return f"{max(1, int(s // 60))} min"
    if s < 86400:
        return f"{round(s / 3600, 1):g} h"
    return f"{round(s / 86400):g} days"


@rfq_bp.route("/rfq-agent/requests")
@team_feature("leads.page")
def rfq_requests():
    customer, tenant_id, err = _guard()
    if err:
        return err
    from portal_routes import _quotes_scope, _current_actor, _can_approve
    import quote_approval as QA
    import team_performance as TP
    scope = _quotes_scope(customer)
    group = request.args.get("group") if request.args.get("group") in RA.GROUP_WORDS else "all"
    q = (request.args.get("q") or "").strip()[:100]
    tz = TP.tz_for(tenant_id)
    now = TP.now_local(tz)
    rows = RA.requests(tenant_id, group, q, scope)
    me = _current_actor(customer)["key"]
    can_approve = _can_approve()
    to_approve = to_price = 0
    for r in rows:
        d = r.get("qdata") or {}
        a = QA.state({"data": d}) if r.get("qid") else {}
        unpriced = any(ln.get("price") is None for ln in d.get("lines") or []) if r.get("qid") else True
        r["approval"] = a.get("status")
        r["waiting_me"] = bool(a.get("status") == "asked" and me in [x.get("key") for x in a.get("approvers") or []])
        if r["group"] == "team":
            if a.get("status") == "asked":
                r["action"], r["detail"] = "Approve quotation", ("Waiting for your approval" if r["waiting_me"] else "Waiting for a manager")
                to_approve += 1
            elif unpriced:
                r["action"], r["detail"] = "Type the price", "Type the price"
                to_price += 1
            elif a.get("status") == "approved":
                r["action"], r["detail"] = "Send quotation", "Approved · ready to send"
            else:
                r["action"], r["detail"] = "Ask for approval", "Priced · needs a manager's approval"
        elif r["group"] == "ai":
            miss = RA.missing_text(r.get("rfq_missing"))
            r["detail"] = "Asking for the " + miss if miss else "Collecting the details"
        elif r["group"] == "sent":
            r["detail"] = "Sent " + (r["quote_sent_at"].astimezone(tz).strftime("%-d %b") if r.get("quote_sent_at") else "")
            if d.get("ai_sent") or r.get("quote_sent_by") == "Your AI Agent":
                r["detail"] += " · Sent by your AI Agent"      # RFQ Agent › Settings (18 Dec 2026)
        else:
            r["detail"] = "Accepted " + (r["closed_at"].astimezone(tz).strftime("%-d %b") if r.get("closed_at") else "")
        r["n_items"] = len(r["draft"]["lines"])
        r["n_charges"] = len(r["draft"]["charges"])
        r["waiting"] = _ago(r.get("updated_at"), now) if r["group"] == "team" else ""
        r["last"] = _ago(r.get("last_event") or r.get("updated_at"), now)
        r["to_win"] = _span(r.get("created_at"), r.get("closed_at"))
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    k = RA.kpis(tenant_id, month_start, scope)
    k["time_to_quote"] = RA.median_quote_secs(tenant_id, month_start, scope)
    c = RA.counts(tenant_id, scope)
    return render_template("portal/rfq_requests.html", rows=rows, group=group, q=q, counts=c, k=k,
                           groups=RA.GROUPS, to_approve=to_approve, to_price=to_price,
                           can_approve=can_approve, mto_count=len(RA.all_for(tenant_id)),
                           channel_words=__import__("quote_requests").CHANNEL_WORDS, ra=RA,
                           price_rules_ok=__import__("rfq_price").instant_allowed(tenant_id),
                           total_tip=('Total excluding VAT. "Price rules" = worked out by PhiXtra from your price rules. '
                                      '"Your team" = typed or changed by a team member.'))


@rfq_bp.route("/rfq-agent/products")
@team_feature("leads.page")
def rfq_products():
    """Side menu RFQ Agent › Products: the one product place, Made to order filter."""
    customer, tenant_id, err = _guard()
    if err:
        return err
    return redirect(url_for("portal.products", mto="1" if RA.has_products(tenant_id) else None, tab="own"))


@rfq_bp.route("/rfq-agent/products/<product_id>/switch", methods=["POST"])
@team_feature("ecom.products_edit")
def product_switch(product_id):
    from portal_routes import (_customer_id, _get_customer, _require_login, _require_team_permission,
                               _current_actor)
    r = _require_login() or _require_team_permission("ecom.products_edit")
    if r:
        return r
    customer = _get_customer(_customer_id())
    tenant_id = int(customer["tenant_id"])
    if not RA.allowed(tenant_id):
        return redirect(url_for("portal.products"))
    on = request.form.get("on") == "1"
    if RA.set_switch(tenant_id, product_id, on, _current_actor(customer)["label"]):
        if on:
            flash("Made to order is on. Now add what your AI Agent must ask.", "success")
            return redirect(url_for("portal.product_edit", product_id=product_id) + "#mtoSection")
        flash("Made to order is off for this product. Its details were removed.", "success")
    return redirect(request.referrer or url_for("portal.products"))


# ── Part 2: Price rules (board 2) ───────────────────────────────────────────

def _rules_guard():
    customer, tenant_id, err = _guard()
    if err:
        return None, None, err
    import rfq_price as RP
    if not RP.instant_allowed(tenant_id):
        flash("Price rules are on the Growth and Scale plans.", "warning")
        return None, None, redirect(url_for("rfq.rfq_requests"))
    return customer, tenant_id, None


def _try_fields(details: list) -> list:
    """The answers Try it asks for: the details marked "Changes the price"."""
    import rfq_price as RP
    out = []
    for d in RP.price_details(details):
        f = {"name": d["name"], "type": d["type"], "unit": d.get("unit") or ""}
        if d["type"] == "list":
            f["options"] = d.get("options") or []
        out.append(f)
    return out


@rfq_bp.route("/rfq-agent/price-rules", methods=["GET"])
@team_feature("leads.page")
def price_rules():
    customer, tenant_id, err = _rules_guard()
    if err:
        return err
    import rfq_price as RP
    mto = sorted(RA.all_for(tenant_id).values(), key=lambda m: (m.get("name") or "").lower())
    pid = request.args.get("product") or ""
    cur_m = next((m for m in mto if m["product_id"] == pid), None) or (mto[0] if mto else None)
    details = (cur_m or {}).get("details") or []
    rules = (cur_m or {}).get("rules") or {}
    view = {"bands": rules.get("bands") or [], "zones": rules.get("zones") or [],
            "extras": [{"cond": json.dumps(x["cond"]) if x["cond"].get("op") not in ("over", "under")
                        else json.dumps({"d": x["cond"]["d"], "op": x["cond"]["op"]}),
                        "v": x["cond"].get("v") if x["cond"].get("op") in ("over", "under") else None,
                        "price": x["price"]} for x in rules.get("extras") or []],
            "oneoffs": [{"label": o["label"], "cond": json.dumps(o["cond"]) if o["cond"].get("op") not in ("over", "under")
                         else json.dumps({"d": o["cond"]["d"], "op": o["cond"]["op"]}),
                         "v": o["cond"].get("v") if o["cond"].get("op") in ("over", "under") else None,
                         "price": o["price"]} for o in rules.get("oneoffs") or []]}
    return render_template("portal/rfq_price_rules.html", products=mto, m=cur_m, rules=view,
                           conds=RP.cond_choices(details), try_fields=_try_fields(details),
                           has_place=any(d.get("type") == "place" for d in details),
                           currency=RP.currency_for(tenant_id),
                           sym=__import__("selling_currency").currency_label(RP.currency_for(tenant_id))["prefix"])


def _rules_from_json(data, details):
    """Page rows → rules: an "over"/"under" condition carries the typed value."""
    raw = data.get("rules") or {}
    for key in ("extras", "oneoffs"):
        for x in raw.get(key) or []:
            if not isinstance(x, dict):
                continue
            c = x.get("cond")
            try:
                c = json.loads(c) if isinstance(c, str) and c != "always" else ({"op": "always"} if c == "always" else c)
            except ValueError:
                c = None
            if isinstance(c, dict) and c.get("op") in ("over", "under"):
                c["v"] = x.get("v")
            x["cond"] = c
    return raw


@rfq_bp.route("/rfq-agent/price-rules/<product_id>/save", methods=["POST"])
@team_feature("ecom.products_edit")
def price_rules_save(product_id):
    customer, tenant_id, err = _rules_guard()
    if err:
        return jsonify({"ok": False, "error": "Please reload the page."}), 403
    from portal_routes import _current_actor
    m = RA.get(tenant_id, product_id)
    if not m:
        return jsonify({"ok": False, "error": "This product is not made to order any more."}), 404
    data = request.get_json(silent=True) or {}
    try:
        rules = RA.save_rules(tenant_id, product_id, _rules_from_json(data, m.get("details") or []),
                              _current_actor(customer)["label"])
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    try:
        import own_products_ai
        own_products_ai.sync(tenant_id)
    except Exception as e:
        print("⚠️ price rules → product list:", e)
    import rfq_price as RP
    return jsonify({"ok": True, "count": RP.count(rules)})


@rfq_bp.route("/rfq-agent/price-rules/<product_id>/try", methods=["POST"])
@team_feature("leads.page")
def price_rules_try(product_id):
    """Try it: the unsaved rules and the typed answers → the price, worked out
    by the same code the chat and the quotation use."""
    customer, tenant_id, err = _rules_guard()
    if err:
        return jsonify({"ok": False}), 403
    import rfq_price as RP
    m = RA.get(tenant_id, product_id)
    if not m:
        return jsonify({"ok": False}), 404
    data = request.get_json(silent=True) or {}
    details = m.get("details") or []
    rules = RP.clean_rules(_rules_from_json(data, details), details)
    answers = {str(k)[:80]: str(v)[:200] for k, v in (data.get("answers") or {}).items()}
    zone = data.get("zone")
    zones = rules.get("zones") or []
    if zones:
        # Try it picks the zone itself: put that zone first with nothing else matching
        try:
            z = zones[int(zone)]
            rules["zones"] = [dict(z, covers="")]
        except (TypeError, ValueError, IndexError):
            pass
    name = (RA.all_for(tenant_id, [product_id]).get(str(product_id)) or {}).get("name") or ""
    res = RP.work_out(name, details, rules, data.get("qty"), answers, "x" if zones else None)
    cur = RP.currency_for(tenant_id)
    lines = [{"label": l["label"], "calc": l["calc"].replace(" × ", " × " + __import__("selling_currency").currency_label(cur)["prefix"]) if " × " in l["calc"] else l["calc"],
              "amount": RP.money(l["amount"], cur) if l["amount"] is not None else "Team adds"} for l in res["lines"]]
    return jsonify({"ok": res["ok"], "why": res["why"], "lines": lines,
                    "total": RP.money(res["total"], cur) if res["ok"] else "—",
                    "each": RP.money(res["each"], cur) if res["ok"] else "",
                    "team_delivery": res["delivery_team"],
                    "next": ({"qty": "%g" % res["next"]["qty"], "each": RP.money(res["next"]["each"], cur),
                              "total": RP.money(res["next"]["total"], cur)} if res.get("next") else None)})



# ── RFQ Agent › Settings (18 Dec 2026): your AI Agent sends made-to-order quotations ──

@rfq_bp.route("/rfq-agent/settings", methods=["GET", "POST"])
@team_feature("leads.page")
def rfq_settings():
    customer, tenant_id, err = _rules_guard()          # needs price rules (Growth and Scale)
    if err:
        return err
    import rfq_ai_send as AS
    if request.method == "POST":
        from portal_routes import _current_actor, _require_team_permission
        _p = _require_team_permission("leads.page")
        if _p:
            return _p
        on = request.form.get("approve") == "1"
        actor = _current_actor(customer)
        AS.save_approve(tenant_id, on, actor["label"])
        try:
            from portal_routes import _store_info_actor, insert_audit_log
            insert_audit_log(admin_username=_store_info_actor(customer)["audit_username"],
                             action="rfq_staff_approval_" + ("on" if on else "off"), tenant_id=tenant_id, details={})
        except Exception as e:
            print("⚠️ rfq settings audit:", e)
        flash("Saved. Made-to-order quotations now wait for your staff's approval before your AI Agent sends them." if on
              else "Saved. Your AI Agent sends made-to-order quotations itself when every check is met.", "success")
        return redirect(url_for("rfq.rfq_settings"))
    return render_template("portal/rfq_settings.html", s=AS.settings(tenant_id), customer=customer)


def _internal_ok():
    import os, hmac
    expected = os.getenv("PHIXTRA_INTERNAL_TOKEN", "")
    supplied = (request.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
    return bool(expected) and hmac.compare_digest(supplied, expected)


@rfq_bp.route("/internal/rfq/ai-send/check", methods=["POST"])
@public_route
def internal_rfq_ai_send_check():
    """From the AI service, before the AI Agent says it will send the quotation."""
    if not _internal_ok():
        return {"error": "unauthorised"}, 401
    d = request.get_json(silent=True) or {}
    import rfq_ai_send as AS
    try:
        ok, why = AS.precheck(int(d["tenant_id"]), str(d.get("session_id") or ""),
                              float(d.get("total") or 0), bool(d.get("team_lines")))
    except Exception as e:
        print("⚠️ rfq ai send check:", e)
        ok, why = False, "error"
    return {"ok": ok, "why": why}


@rfq_bp.route("/internal/rfq/ai-send/go", methods=["POST"])
@public_route
def internal_rfq_ai_send_go():
    """From the AI service: the buyer confirmed. Sends in the background."""
    if not _internal_ok():
        return {"error": "unauthorised"}, 401
    d = request.get_json(silent=True) or {}
    import rfq_ai_send as AS
    try:
        AS.send_later(int(d["tenant_id"]), str(d.get("session_id") or ""))
    except Exception as e:
        print("⚠️ rfq ai send go:", e)
        return {"ok": False}, 500
    return {"ok": True}, 202
