"""
Shared constants and helpers for the merchant-facing Sales Pipeline CRM.
Used by portal_routes.py. Deliberately separate from lead_pipeline.py
(the PhiXtra-onboarding pipeline used by ambassadors/sales managers) —
this tracks a merchant's own customers/deals, with its own dedicated
merchant_pipeline_leads / merchant_pipeline_stage_history tables.

2026-09-09 redesign (see project_sales_pipeline_leads_redesign memory):
stage MEANINGS and the 6 default stage names are fixed and shared by every
business — what a business CAN change is the wording (pipeline_stage_labels)
and, separately, the Lead Score tier wording (lead_score_labels). Multiple
pipelines was considered and deliberately shelved — one pipeline per
business, same as before.
"""
import psycopg2.extras
from db import get_db_connection

# ── Active stages (Enquiry to order, 9 Dec 2026) ────────────────────────────
# One flow for every business: Lead → Quote requested → Quote sent → Won →
# Due again. "Lead" is not a stage key: it is every open record that is not
# yet an opportunity (is_opportunity = FALSE), shown as the first step of the
# Pipeline. The opportunity stages reuse the old keys so follow-up settings,
# reports and history keep working: qualified = Quote requested,
# proposal_sent = Quote sent. 'negotiating' was merged into proposal_sent and
# 'new_lead'/'contacted' now only describe a Lead (kept for old history rows).
STAGE_ORDER = [
    "qualified", "proposal_sent", "won", "due_again",
]
LEAD_STEP = "lead"
# Stages an opportunity may never sit at any more: moved to the nearest step.
RETIRED_STAGES = {"new_lead": "qualified", "contacted": "qualified", "negotiating": "proposal_sent"}

STAGE_LABELS = {
    "lead":          "Lead",
    "qualified":     "Quote requested",
    "proposal_sent": "Quote sent",
    "won":           "Won",
    "due_again":     "Due again",
    # old keys, only for history written before 9 Dec 2026
    "new_lead":      "Lead",
    "contacted":     "Contacted",
    "negotiating":   "Quote sent",
}

STAGE_DESCRIPTIONS = {
    "lead":          "A new enquiry. Your AI Agent answers, asks its questions and scores the customer.",
    "qualified":     "The customer asked for prices on your products or services.",
    "proposal_sent": "A quote, proposal or checkout link was sent. A new version of the quotation stays here.",
    "won":           "The customer accepted the quote, or the order arrived.",
    "due_again":     "A past customer is due to order again, going by their usual time between orders.",
}

# Renamable in Pipeline Settings, in this order.
RENAMABLE_STAGES = ["lead", "qualified", "proposal_sent", "won", "due_again"]

# ── Outcomes — a Lead LEAVES the active list into exactly one of these ──────
# 'won' is also in STAGE_ORDER above (it's both the last active step and an
# outcome). 'lost' and 'dropped' are never in STAGE_ORDER — they're recorded
# via merchant_pipeline_leads.outcome + dropped_at/dropped_reason, alongside
# whichever active stage the lead was at when it closed (see
# sales_pipeline_close() in portal_routes.py).
OUTCOME_LABELS = {
    "won":     "Won",
    "lost":    "Lost",
    "dropped": "Dropped",
    # 2026-09-21 Lead → Opportunity redesign: a Lead-level outcome, recorded
    # BEFORE a Lead ever becomes an Opportunity/enters the Sales Pipeline —
    # distinct from 'lost' above, which is a Pipeline-level outcome recorded
    # AFTER qualification. Same dropped_at/dropped_reason/outcome columns,
    # just a different value, so Leads and Sales Pipeline can filter on the
    # same field without colliding.
    "not_a_fit": "Not a Fit",
    # Not a real outcome (doesn't set dropped_at) — only used as the to_stage
    # value logged to merchant_pipeline_stage_history when a Lead is
    # qualified, so the History tab has a real word for that entry.
    "opportunity": "Became an Opportunity",
    "due_again": "Due again",
}
OUTCOME_DESCRIPTIONS = {
    "won":     "The customer accepted.",
    "lost":    "We pursued the opportunity, but the customer chose another supplier.",
    "dropped": "We decided not to pursue this lead.",
    "not_a_fit": "Reviewed and decided this Lead isn't a genuine sales opportunity — it never entered the Sales Pipeline.",
}

# Default reason choices for the outcomes that require one. Not yet
# business-editable (flagged as a later idea, same as multiple pipelines) —
# "Other" always included so nothing is ever a forced mismatch.
LOST_REASONS = [
    "Price too high", "Customer chose a competitor", "Budget unavailable",
    "No longer interested", "Other",
]
# Dropped is no longer offered (2026-10-15): staff choose Not a Fit ("we're
# stopping") or Lost ("they said no"). Kept only so old Dropped records still
# read correctly.
DROPPED_REASONS = [
    "No response", "Invalid lead", "Wrong contact", "Duplicate", "Other",
]
# One list for Not a Fit everywhere — Leads, lead page, call box and the
# Sales Pipeline menu (absorbed Dropped's "Wrong contact" / "Invalid lead").
NOT_A_FIT_REASONS = [
    "Not our target customer", "Too small", "Doesn't use or need this type of service",
    "No budget", "Wrong product or service fit", "Unresponsive", "Wrong contact",
    "Invalid lead", "Duplicate", "Other",
]
# Reason picked for the user when a call is logged as "Doesn't need us" (2026-10-15).
NOT_NEEDED_REASON = "Doesn't use or need this type of service"

# ── Lead Score tier wording (scoring itself — colors, thresholds, the 0-100
# math — is fixed; see _pipeline_scored_from_sql in portal_routes.py) ───────
SCORE_TIER_DEFAULTS = {"hot": "Hot", "warm": "Warm", "cold": "Cold"}


_NEXT = {"qualified": "proposal_sent", "proposal_sent": "won", "due_again": "qualified",
         "new_lead": "qualified", "contacted": "qualified", "negotiating": "won"}


def next_stage(current: str) -> str | None:
    """The step after this one. Won is the end; Due again goes back to Quote requested."""
    return _NEXT.get(current)


_RANK = {"lead": 0, "new_lead": 0, "contacted": 0, "due_again": 0, "qualified": 1,
         "proposal_sent": 2, "negotiating": 2, "won": 3}


def rank(stage: str) -> int:
    """How far along the flow a stage is (for "only move forward" checks)."""
    return _RANK.get(stage, 0)


# Set when a lead becomes an opportunity, or a Due again customer asks again.
TO_QUOTE_REQUESTED_SQL = ("stage = CASE WHEN stage IN ('new_lead','contacted','due_again') "
                          "THEN 'qualified' ELSE stage END")


def open_stage(stage: str) -> str:
    """Where an opportunity sits in the new flow (retired keys moved on)."""
    return RETIRED_STAGES.get(stage, stage)


def get_effective_stage_labels(tenant_id: int) -> dict:
    """STAGE_LABELS (+ OUTCOME_LABELS) with this tenant's custom wording
    (tenants.pipeline_stage_labels) laid on top — a missing/blank key just
    falls back to the default, so an empty '{}' (every business starts here)
    means 'using every default name.'"""
    labels = dict(STAGE_LABELS)
    labels.update(OUTCOME_LABELS)  # lost/dropped join the renameable set too
    try:
        conn = get_db_connection()
        cur  = conn.cursor()
        cur.execute("SELECT pipeline_stage_labels FROM tenants WHERE id=%s", (tenant_id,))
        row = cur.fetchone()
        cur.close(); conn.close()
        overrides = (row[0] if row else None) or {}
        for key, val in overrides.items():
            if key in labels and (val or "").strip():
                labels[key] = val.strip()
    except Exception as e:
        print("⚠️ get_effective_stage_labels error:", e)
    return labels


def get_effective_score_labels(tenant_id: int) -> dict:
    """SCORE_TIER_DEFAULTS with this tenant's custom wording
    (tenants.lead_score_labels) laid on top. Same fallback rule as stage labels."""
    labels = dict(SCORE_TIER_DEFAULTS)
    try:
        conn = get_db_connection()
        cur  = conn.cursor()
        cur.execute("SELECT lead_score_labels FROM tenants WHERE id=%s", (tenant_id,))
        row = cur.fetchone()
        cur.close(); conn.close()
        overrides = (row[0] if row else None) or {}
        for key, val in overrides.items():
            if key in labels and (val or "").strip():
                labels[key] = val.strip()
    except Exception as e:
        print("⚠️ get_effective_score_labels error:", e)
    return labels


def record_stage_change(lead_id: int, from_stage: str | None, to_stage: str,
                         changed_by: str, notes: str | None = None) -> None:
    # The real person behind the move (callers pass the OWNER's name even
    # when a staff member did it), plus a Team performance record.
    import staff_activity
    changed_by = staff_activity.current_name(changed_by)
    conn = get_db_connection()
    cur  = conn.cursor()
    cur.execute("""
        INSERT INTO merchant_pipeline_stage_history (lead_id, from_stage, to_stage, changed_by, notes)
        VALUES (%s, %s, %s, %s, %s)
    """, (lead_id, from_stage, to_stage, changed_by, notes))
    conn.commit()
    cur.close(); conn.close()
    staff_activity.log_stage_change(lead_id, from_stage, to_stage, notes)
    # One Sales Pipeline (2026-11-10): Won / Lost here also closes the deal's
    # sent quotation (and so stops its quote follow-ups) straight away.
    if to_stage in ("won", "lost"):
        try:
            import quote_requests as _qr
            _qr.sync_for_lead(lead_id)
        except Exception as e:
            print("⚠️ quote sync after stage change:", e)


def get_stage_history(lead_id: int) -> list[dict]:
    conn = get_db_connection()
    cur  = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("""
        SELECT from_stage, to_stage, changed_by, notes, created_at
        FROM merchant_pipeline_stage_history WHERE lead_id=%s ORDER BY created_at DESC
    """, (lead_id,))
    rows = cur.fetchall()
    cur.close(); conn.close()
    return [dict(r) for r in rows]


def migrate_flow_stages():
    """Enquiry to order (9 Dec 2026): opportunities at a retired stage move to
    the nearest new step (Negotiating → Quote sent; an opportunity still at
    New Opportunity / Contacted → Quote requested). Leads keep their stage.
    Nothing is deleted; open ones get a history line. No-op once done."""
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SET LOCAL lock_timeout = '3s'")
        cur.execute("""INSERT INTO merchant_pipeline_stage_history (lead_id, from_stage, to_stage, changed_by, notes)
                       SELECT id, stage, CASE WHEN stage='negotiating' THEN 'proposal_sent' ELSE 'qualified' END,
                              'PhiXtra', 'Moved to the nearest step of the new sales flow'
                         FROM merchant_pipeline_leads
                        WHERE outcome IS NULL AND dropped_at IS NULL
                          AND (stage='negotiating' OR (is_opportunity AND stage IN ('new_lead','contacted')))""")
        moved = cur.rowcount
        cur.execute("UPDATE merchant_pipeline_leads SET stage='proposal_sent' WHERE stage='negotiating'")
        n1 = cur.rowcount
        cur.execute("""UPDATE merchant_pipeline_leads SET stage='qualified'
                        WHERE is_opportunity AND stage IN ('new_lead','contacted')""")
        n2 = cur.rowcount
        # Follow-ups still waiting at a retired stage keep going at the new
        # step (a draft waiting for approval is not thrown away). A Lead's
        # reminder-only items ('new_lead') are left to stop by themselves.
        cur.execute("""UPDATE sfu_items i SET stage = CASE WHEN i.stage='negotiating' THEN 'proposal_sent' ELSE 'qualified' END
                         FROM merchant_pipeline_leads l
                        WHERE l.id = i.lead_id AND l.is_opportunity AND i.status IN ('waiting','todo','approved')
                          AND (i.stage='negotiating' OR (i.stage='contacted'))""")
        n3 = cur.rowcount
        # Old follow-up rules on Negotiating now watch Quote sent; where the
        # business already has the same rule there, the Negotiating one is
        # switched off (kept, not deleted).
        cur.execute("""UPDATE followup_rules r SET enabled = FALSE, updated_at = NOW()
                        WHERE r.stage = 'negotiating' AND r.enabled AND EXISTS (
                              SELECT 1 FROM followup_rules o WHERE o.tenant_id = r.tenant_id AND o.stage = 'proposal_sent'
                                 AND o.trigger = r.trigger AND o.id <> r.id)""")
        cur.execute("""UPDATE followup_rules r SET stage = 'proposal_sent', updated_at = NOW()
                        WHERE r.stage = 'negotiating' AND NOT EXISTS (
                              SELECT 1 FROM followup_rules o WHERE o.tenant_id = r.tenant_id AND o.stage = 'proposal_sent'
                                 AND o.trigger = r.trigger AND o.id <> r.id)""")
        n4 = cur.rowcount
        conn.commit()
        if n3 or n4:
            print(f"✅ flow stages: {n3} waiting follow-ups and {n4} follow-up rules moved to the new steps")
        if n1 or n2:
            print(f"✅ flow stages: {n1} Negotiating → Quote sent, {n2} → Quote requested ({moved} open)")
    except Exception as e:
        conn.rollback()
        print("⚠️  flow stages migration error:", e)
    finally:
        cur.close(); conn.close()
