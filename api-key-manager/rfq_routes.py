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


@rfq_bp.route("/rfq-agent/products")
@team_feature("leads.page")
def rfq_products():
    """Side menu RFQ Agent › Products: the one product place, Made to order filter."""
    customer, tenant_id, err = _guard()
    if err:
        return err
    return redirect(url_for("portal.products", mto="1" if RA.has_products(tenant_id) else None, tab="own"))


@rfq_bp.route("/rfq-agent/price-rules")
@team_feature("leads.page")
def price_rules():
    """Order-size prices and extras are on each product's own page since 26 Dec 2026 (product_hand.py)."""
    if request.args.get("product"):
        return redirect(url_for("portal.product_edit", product_id=request.args["product"]))
    return redirect(url_for("portal.products", tab="own"))


@rfq_bp.route("/rfq-agent/settings", methods=["GET", "POST"])
@team_feature("leads.page")
def rfq_settings():
    """One settings page for every quotation since 26 Dec 2026."""
    return redirect(url_for("portal.quotes_settings", tab="approval"))
