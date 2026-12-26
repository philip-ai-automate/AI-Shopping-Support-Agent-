"""customer_sync_routes.py: what the pages need to show details from a connected app as read-only
(26 Dec 2026, customer_sync.py). Used by the contact, deal and company edit windows."""
from flask import Blueprint, g

import customer_sync as CS

customer_sync_bp = Blueprint("customer_sync", __name__)


def _tenant():
    from portal_routes import _customer_id, _get_customer
    if "_cs_tenant" not in g:
        cid = _customer_id()
        g._cs_tenant = int(_get_customer(cid)["tenant_id"]) if cid else 0
    return g._cs_tenant


def app_lock(contact_id):
    """{app, locked, url, ro, label} for a deal's contact, or None when its details are PhiXtra's own."""
    try:
        if not contact_id or not _tenant():
            return None
        if "_cs_locks" not in g:
            g._cs_locks = CS.lock_rows(_tenant())
        return g._cs_locks.get(int(contact_id))
    except Exception as e:
        print("⚠️ app_lock:", e)
        return None


def app_lock_company(company_id):
    try:
        return CS.company_lock(_tenant(), int(company_id)) if company_id and _tenant() else None
    except Exception as e:
        print("⚠️ app_lock_company:", e)
        return None


def quote_hold(request_id):
    try:
        return CS.hold(_tenant(), int(request_id)) if request_id and _tenant() else None
    except Exception as e:
        print("⚠️ quote_hold:", e)
        return None


@customer_sync_bp.app_context_processor
def _inject():
    return {"app_lock": app_lock, "app_lock_company": app_lock_company, "quote_hold": quote_hold}
