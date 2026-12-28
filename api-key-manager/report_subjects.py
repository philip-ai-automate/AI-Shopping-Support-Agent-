"""More report subjects (Reports & Dashboards, phase R5 — 19 Nov 2026).

Registered into report_builder.SUBJECTS when report_builder is imported.
Each subject reads real stored fields only. "gate" names a condition the
routes check per business (report_builder_routes._allowed):
  inbox   — owner, or staff whose role has "See all chats"
  manager — owner, or staff whose role has "See all leads"
  orders  — the business has Products & Orders orders, or a connected shop
  shop    — a connected Shopify / WooCommerce shop, or chat discount codes given
  carts   — WooCommerce cart recovery events recorded

Scope: "leads" runs through the viewer's own-records rule (portal_routes._ls_exec);
"own" keeps staff without "See all leads" to rows whose `own` column is them;
"none" is business-wide (only reached through a gate when it matters).
Message words are never read (encrypted at rest).
"""
import report_builder as RB
from report_builder import _col

RB.LABEL_MAPS.update({
    "lm_chan": {"whatsapp": "WhatsApp", "website": "Website chat", "facebook": "Facebook Messenger", "email": "Email"},
    "lm_calltype": {"logged": "Logged call", "whatsapp": "WhatsApp call"},
    "lm_callres": {"answered": "Answered", "no_answer": "No answer", "busy": "Busy", "wrong_number": "Wrong number",
                   "not_needed": "Not needed", "completed": "Completed", "missed": "Missed",
                   "out_of_hours": "Out of hours", "rejected": "Rejected", "failed": "Failed"},
    "lm_dir": {"inbound": "Incoming", "outbound": "Outgoing"},
    "lm_campch": {"whatsapp": "WhatsApp", "email": "Email"},
    "lm_campst": {"sent": "Sent", "delivered": "Delivered", "read": "Read", "replied": "Replied",
                  "interested": "Interested", "not_interested": "Not interested", "opportunity": "Opportunity",
                  "converted": "Converted", "failed": "Failed", "bounced": "Bounced", "suppressed": "Not sent (opted out)"},
    "lm_seqst": {"active": "Active", "sending": "Sending", "finished": "Finished", "stopped": "Stopped"},
    "lm_fust": {"done": "Done", "cancelled": "Cancelled", "overdue": "Overdue", "today": "Due today", "upcoming": "Upcoming",
                 "waiting": "Waiting for approval", "todo": "To do", "approved": "Approved", "sent": "Sent",
                 "rejected": "Rejected", "skipped": "Skipped", "stopped": "Stopped"},
    "lm_ordst": {"INTENT_CAPTURED": "Started", "PAYMENT_PENDING": "Awaiting payment", "RECEIPT_RECEIVED": "Receipt received",
                 "PAYMENT_VERIFIED": "Paid", "PROCESSING": "Processing", "DISPATCHED": "Dispatched",
                 "DELIVERED": "Delivered", "CANCELLED": "Cancelled"},
    "lm_cart": {"add_to_cart": "Added to cart", "exit_intent": "Tried to leave", "page_idle": "Stopped on the page",
                "recovery_popup_shown": "Reminder shown", "recovery_popup_clicked": "Reminder clicked",
                "recovery_popup_closed": "Reminder closed"},
    "lm_dckind": {"percentage": "Percent off", "fixed_amount": "Amount off", "free_shipping": "Free delivery"},
    "lm_plan": {"paid": "Paid plan", "trial": "Free trial", "whatsapp": "WhatsApp sign-up"},
    # 10 Dec 2026 follow-up reports
    "lm_fuby": {"ai": "Your AI Agent", "team": "Your team"},
    "lm_fukind": {"message": "Follow-up message", "question": "Question to the customer", "call": "Call to make",
                  "reminder": "Reminder", "task": "Follow-up date your team set"},
    "lm_fuch": {"email": "Email", "whatsapp": "WhatsApp", "messenger": "Messenger", "instagram": "Instagram",
                "phone": "Phone call", "phone_call": "Phone call", "call": "Phone call", "web": "Website chat",
                "website": "Website chat"},
    "lm_funext": {"won": "Won", "lost": "Lost", "dropped": "Dropped", "not_a_fit": "Not a Fit",
                  "moved": "Moved to another step", "replied": "Replied, same step", "nothing": "No change yet"},
    "lm_chfirst": {"website": "Website chat", "whatsapp": "WhatsApp", "email": "Email", "messenger": "Messenger",
                   "instagram": "Instagram", "quote_form": "Quote request form", "manual": "Added by your team",
                   "import": "Imported list", "none": "Not recorded"},
    "lm_pxsrc": {"enquiry": "Enquiry", "quote": "Quote request", "order": "Online order"},
})


def _subject(key, **kw):
    groups = kw.pop("groups")
    cols = {c["key"]: c for _, cs in groups for c in cs}
    for k in kw.pop("group_too", ()):
        cols[k]["group"] = True
    for k in kw.pop("no_group", ()):
        cols[k]["group"] = False
    RB.SUBJECTS[key] = dict({"b2b": False, "fixed": None, "extras": [], "scope": "none", "cur": None},
                            groups=groups, columns=cols, **kw)
    RB.SUBJECT_ORDER.append(key)


# ── Contacts & companies ─────────────────────────────────────────────────────
def _contacts_from(t, joins):
    sql = ["wa_contacts c", "LEFT JOIN crm_companies co ON co.id = c.company_id"]
    if "cd" in joins:
        sql.append(f"""LEFT JOIN (SELECT wa_contact_id,
                        COUNT(*) FILTER (WHERE COALESCE(outcome, '') NOT IN ('won','lost','dropped','not_a_fit')) AS open_n,
                        COUNT(*) FILTER (WHERE outcome = 'won') AS won_n,
                        SUM(fx_to_selling(deal_value, currency, tenant_id)) FILTER (WHERE outcome = 'won') AS won_v
                   FROM merchant_pipeline_leads WHERE tenant_id = {int(t)} AND wa_contact_id IS NOT NULL
                  GROUP BY wa_contact_id) cd ON cd.wa_contact_id = c.id""")
    return "\n".join(sql)


_subject(
    "contacts", label="Contacts & companies", noun="contacts", id="c.id", tenant="c.tenant_id",
    from_=None, scope="leads", member="caddedby",
    groups=[
        ("Contact", [
            _col("cname", "Name", "c.display_name"),
            _col("cperson", "Contact person", "c.contact_person"),
            _col("cphone", "Phone", "c.phone"),
            _col("cwa", "WhatsApp number", "c.whatsapp_number"),
            _col("cemail", "Email", "c.email"),
            _col("cstatus", "Contact status", "c.status", "contact_status"),
            _col("csource", "How they were added", "c.source", "title"),
            _col("ctags", "Tags", "array_to_string(c.tags, ', ')"),
            _col("ccity", "City", "c.addr_city"),
            _col("ccountry", "Country", "c.addr_country", "country"),
            _col("ccategory", "Business category", "c.business_category"),
            _col("cemployees", "Number of employees", "c.employees"),
            _col("cadded", "Added on", "c.created_at::date", "date"),
            _col("caddedby", "Added by", "c.added_by_key", "assigned"),
            _col("cwaout", "WhatsApp opted out", "COALESCE(c.opted_out, FALSE)", "yesno"),
            _col("cemailout", "Email opted out", "COALESCE(c.email_opted_out, FALSE)", "yesno"),
        ]),
        ("Company", [
            _col("coname", "Company", "co.name"),
            _col("cowebsite", "Company website", "co.website"),
            _col("cocountry", "Company country", "co.addr_country", "country"),
        ]),
        ("Deals", [
            _col("copen", "Open deals", "COALESCE(cd.open_n, 0)", "int", ["cd"]),
            _col("cwon", "Won deals", "COALESCE(cd.won_n, 0)", "int", ["cd"]),
            _col("cwonv", "Won value", "COALESCE(cd.won_v, 0)", "money", ["cd"]),
        ]),
    ],
    group_too=("coname", "ccategory", "cemployees", "ccity"),
    no_group=("cname", "cperson", "cphone", "cwa", "cemail", "ctags", "cowebsite"),
    measures=[("count", "Number of contacts", None, "int"),
              ("sum_wonv", "Sum of Won value", "SUM(COALESCE(cd.won_v, 0))", "money")],
    dates=[("cadded", "Added on", "c.created_at::date")], date_default="cadded",
    default_cols=["cname", "coname", "cphone", "cemail", "cstatus", "ccountry", "cadded"],
    default_sort=("cadded", "desc"), hint="Every contact and the company they belong to.",
)
RB.SUBJECTS["contacts"]["from"] = _contacts_from
# Won value needs its join even as a measure.
RB.SUBJECTS["contacts"]["measure_joins"] = {"sum_wonv": ["cd"]}


# ── Conversations (WhatsApp, website chat, Facebook) ─────────────────────────
def _conv_from(t, joins):
    t = int(t)
    return f"""(
  SELECT 'whatsapp'::text AS ch, w.tenant_id, w.customer_phone::text AS who,
         MIN(w.created_at) AS first_at, MAX(w.created_at) AS last_at,
         COUNT(*) FILTER (WHERE w.direction = 'inbound') AS n_in,
         COUNT(*) FILTER (WHERE w.direction = 'outbound') AS n_out,
         COUNT(*) FILTER (WHERE w.direction = 'outbound' AND COALESCE(w.sent_by_label, '') <> '') AS n_staff,
         (array_agg(w.direction ORDER BY w.created_at DESC))[1] = 'inbound' AS waiting,
         MIN(w.created_at) FILTER (WHERE w.direction = 'outbound') AS first_out,
         EXISTS (SELECT 1 FROM wa_handoff_state h WHERE h.tenant_id = {t} AND h.customer_phone = w.customer_phone) AS handed
    FROM wa_message_log w WHERE w.tenant_id = {t} AND NOT COALESCE(w.is_historical, FALSE)
   GROUP BY w.tenant_id, w.customer_phone
  UNION ALL
  SELECT 'website', m.tenant_id, m.session_id::text,
         MIN(m.created_at), MAX(m.created_at),
         COUNT(*) FILTER (WHERE m.role = 'user'), COUNT(*) FILTER (WHERE m.role = 'assistant')
           + COALESCE((SELECT COUNT(*) FROM web_chat_replies r WHERE r.tenant_id = {t} AND r.session_id = m.session_id), 0),
         COALESCE((SELECT COUNT(*) FROM web_chat_replies r WHERE r.tenant_id = {t} AND r.session_id = m.session_id), 0),
         (array_agg(m.role ORDER BY m.created_at DESC))[1] = 'user',
         MIN(m.created_at) FILTER (WHERE m.role = 'assistant'),
         EXISTS (SELECT 1 FROM handoff_requests h WHERE h.tenant_id = {t} AND h.session_id = m.session_id)
    FROM chat_messages m WHERE m.tenant_id = {t} AND m.session_id !~ '^playground-ab[0-9]+-(wa|wb|ms|em)-'
   GROUP BY m.tenant_id, m.session_id
  UNION ALL
  SELECT 'facebook', f.tenant_id, f.psid,
         MIN(f.created_at), MAX(f.created_at),
         COUNT(*) FILTER (WHERE f.direction = 'inbound'), COUNT(*) FILTER (WHERE f.direction = 'outbound'),
         COUNT(*) FILTER (WHERE f.direction = 'outbound' AND COALESCE(f.sent_by_label, '') <> ''),
         (array_agg(f.direction ORDER BY f.created_at DESC))[1] = 'inbound',
         MIN(f.created_at) FILTER (WHERE f.direction = 'outbound'), FALSE
    FROM fb_message_log f WHERE f.tenant_id = {t}
   GROUP BY f.tenant_id, f.psid{_email_conv(t)}
) cv"""


_EMAIL_OK = None


def _email_conv(t) -> str:
    """Email threads (Channels › Email, 6 Dec 2026) counted like every other channel
    (Custom Dashboards Phase 2: all channels count the same)."""
    global _EMAIL_OK
    if _EMAIL_OK is None:
        try:
            from db import get_db_connection
            conn = get_db_connection()
            try:
                cur = conn.cursor()
                cur.execute("SELECT to_regclass('email_threads') IS NOT NULL AND to_regclass('email_messages') IS NOT NULL")
                found = bool(cur.fetchone()[0])
                if not found:
                    return ""          # checked again next time (the tables may be made later)
                _EMAIL_OK = True
            finally:
                conn.close()
        except Exception as e:
            print("⚠️ conversations (email):", e)
            return ""
    if not _EMAIL_OK:
        return ""
    return f"""
  UNION ALL
  SELECT 'email', et.tenant_id, COALESCE(NULLIF(et.customer_name, ''), et.customer_email)::text,
         MIN(em.created_at), MAX(em.created_at),
         COUNT(*) FILTER (WHERE em.direction = 'in'),
         COUNT(*) FILTER (WHERE em.direction = 'out' AND em.status = 'sent'),
         COUNT(*) FILTER (WHERE em.direction = 'out' AND em.status = 'sent' AND em.author IN ('staff', 'outlook')),
         BOOL_OR(et.needs_reply),
         MIN(COALESCE(em.sent_at, em.created_at)) FILTER (WHERE em.direction = 'out' AND em.status = 'sent'),
         BOOL_OR(et.ai_stopped)
    FROM email_threads et JOIN email_messages em ON em.thread_id = et.id
   WHERE et.tenant_id = {int(t)}
   GROUP BY et.tenant_id, et.id"""


_subject(
    "conversations", label="Conversations", noun="conversations", id="cv.who", tenant="cv.tenant_id",
    gate="inbox",
    groups=[("Conversation", [
        _col("vch", "Channel", "cv.ch", "lm_chan"),
        _col("vwho", "Customer (number or chat)", "cv.who"),
        _col("vstart", "Started on", "cv.first_at::date", "date"),
        _col("vlast", "Last message on", "cv.last_at::date", "date"),
        _col("vin", "Messages from the customer", "cv.n_in", "int"),
        _col("vout", "Replies sent", "cv.n_out", "int"),
        _col("vstaff", "Replies by staff", "cv.n_staff", "int"),
        _col("vai", "Answered by AI Agent only", "(cv.n_staff = 0 AND NOT cv.handed)", "yesno"),
        _col("vaiok", "Your AI Agent answered on its own", "(cv.n_out > 0 AND cv.n_staff = 0 AND NOT cv.handed)", "yesno"),
        # A WhatsApp chat the buyer then ordered after (orders keep only a phone number).
        _col("vorder", "Ordered after this chat",
             "(cv.ch = 'whatsapp' AND EXISTS (SELECT 1 FROM orders o WHERE o.tenant_id = cv.tenant_id "
             "AND o.created_at >= cv.first_at AND RIGHT(regexp_replace(o.customer_phone, '\\D', '', 'g'), 9) = "
             "RIGHT(regexp_replace(cv.who, '\\D', '', 'g'), 9)))", "yesno"),
        _col("vhanded", "Handed to staff", "cv.handed", "yesno"),
        _col("vwait", "Waiting for our reply", "cv.waiting", "yesno"),
        _col("vfirst", "First reply (minutes)",
             "CASE WHEN cv.first_out IS NOT NULL THEN GREATEST(0, EXTRACT(EPOCH FROM cv.first_out - cv.first_at) / 60) END", "int"),
    ])],
    measures=[("count", "Number of conversations", None, "int"),
              ("avg_first", "Average first reply (minutes)",
               "AVG(GREATEST(0, EXTRACT(EPOCH FROM cv.first_out - cv.first_at) / 60))", "int"),
              ("sum_in", "Messages from customers", "SUM(cv.n_in)", "int")],
    extras=[("Handed to staff", "COUNT(*) FILTER (WHERE cv.handed)", "int"),
            ("Waiting for our reply", "COUNT(*) FILTER (WHERE cv.waiting)", "int")],
    dates=[("vstart", "Started on", "cv.first_at::date"), ("vlast", "Last message on", "cv.last_at::date")],
    date_default="vstart", default_cols=["vch", "vwho", "vstart", "vlast", "vin", "vout", "vhanded", "vwait"],
    default_sort=("vlast", "desc"), hint="WhatsApp, website chat, Email and Facebook conversations — who answered, who is waiting.",
    no_group=("vwho",),
)
RB.SUBJECTS["conversations"]["from"] = _conv_from


# ── Calls (logged calls + WhatsApp calls) ────────────────────────────────────
def _calls_from(t, joins):
    t = int(t)
    return f"""(
  SELECT 'logged'::text AS kind, lc.tenant_id, lc.id::text AS cid, lc.created_at, lc.outcome::text AS res,
         'outbound'::text AS dir, lc.actor_key::text AS who_key, COALESCE(lc.minutes, 0) * 60 AS secs,
         l.customer_name::text AS customer
    FROM lead_calls lc LEFT JOIN merchant_pipeline_leads l ON l.id = lc.lead_id
   WHERE lc.tenant_id = {t}
  UNION ALL
  SELECT 'whatsapp', wc.tenant_id, 'w' || wc.id, wc.created_at, wc.status::text, wc.direction::text,
         COALESCE(wc.answered_by_key, wc.started_by_key, wc.callback_by_key)::text, COALESCE(wc.duration, 0),
         COALESCE(wc.customer_name, wc.customer_phone)::text
    FROM wa_calls wc WHERE wc.tenant_id = {t}
) k"""


_subject(
    "calls", label="Calls", noun="calls", id="k.cid", tenant="k.tenant_id", scope="own", own="k.who_key",
    member="kwho",
    groups=[("Call", [
        _col("ktype", "Type", "k.kind", "lm_calltype"),
        _col("kdir", "Direction", "k.dir", "lm_dir"),
        _col("kres", "Result", "k.res", "lm_callres"),
        _col("kwho", "Team member", "k.who_key", "assigned"),
        _col("kcust", "Customer", "k.customer"),
        _col("kdate", "Date", "k.created_at::date", "date"),
        _col("kmin", "Minutes", "ROUND(k.secs / 60.0)", "int"),
    ])],
    measures=[("count", "Number of calls", None, "int"),
              ("sum_min", "Total minutes", "SUM(k.secs) / 60.0", "int"),
              ("avg_min", "Average minutes", "AVG(k.secs) / 60.0", "int")],
    extras=[("Answered", "COUNT(*) FILTER (WHERE k.res IN ('answered','completed'))", "int"),
            ("Missed", "COUNT(*) FILTER (WHERE k.res IN ('missed','no_answer','out_of_hours','busy'))", "int")],
    dates=[("kdate", "Date", "k.created_at::date")], date_default="kdate",
    default_cols=["kdate", "ktype", "kdir", "kres", "kwho", "kcust", "kmin"], default_sort=("kdate", "desc"),
    hint="Calls logged on deals and WhatsApp calls — answered, missed, minutes.", no_group=("kcust",),
)
RB.SUBJECTS["calls"]["from"] = _calls_from


# ── Campaign messages (WhatsApp + email) ─────────────────────────────────────
def _camp_from(t, joins):
    t = int(t)
    return f"""(
  SELECT 'whatsapp'::text AS ch, r.tenant_id, 'w' || r.id AS rid, wc.name::text AS camp, r.phone::text AS who,
         r.status::text AS st, r.sent_at, NULL::timestamptz AS opened_at, NULL::timestamptz AS clicked_at,
         r.replied_at, (r.pipeline_lead_id IS NOT NULL) AS lead_made
    FROM wa_campaign_recipients r JOIN wa_campaigns wc ON wc.id = r.campaign_id
   WHERE r.tenant_id = {t}
  UNION ALL
  SELECT 'email', r.tenant_id, 'e' || r.id, ec.name::text, r.email::text, r.status::text, r.sent_at, r.opened_at,
         r.clicked_at, r.replied_at, FALSE
    FROM email_campaign_recipients r JOIN email_campaigns ec ON ec.id = r.campaign_id
   WHERE r.tenant_id = {t}
) cm"""


_subject(
    "campaigns", label="Campaign messages", noun="messages", id="cm.rid", tenant="cm.tenant_id", gate="manager",
    groups=[("Campaign message", [
        _col("mch", "Channel", "cm.ch", "lm_campch"),
        _col("mcamp", "Campaign", "cm.camp"),
        _col("mwho", "Sent to", "cm.who"),
        _col("mst", "Status", "cm.st", "lm_campst"),
        _col("msent", "Sent on", "cm.sent_at::date", "date"),
        _col("mopened", "Opened (email)", "(cm.opened_at IS NOT NULL)", "yesno"),
        _col("mopenedon", "Opened on", "cm.opened_at::date", "date"),
        _col("mclicked", "Clicked (email)", "(cm.clicked_at IS NOT NULL)", "yesno"),
        _col("mreplied", "Replied", "(cm.replied_at IS NOT NULL)", "yesno"),
        _col("mrepliedon", "Replied on", "cm.replied_at::date", "date"),
        _col("mlead", "Became a lead", "cm.lead_made", "yesno"),
    ])],
    group_too=("mcamp",), no_group=("mwho",),
    measures=[("count", "Number of messages", None, "int")],
    extras=[("Opened", "COUNT(*) FILTER (WHERE cm.opened_at IS NOT NULL)", "int"),
            ("Replied", "COUNT(*) FILTER (WHERE cm.replied_at IS NOT NULL)", "int"),
            ("Reply rate", "100.0 * COUNT(*) FILTER (WHERE cm.replied_at IS NOT NULL) / NULLIF(COUNT(*), 0)", "pct")],
    dates=[("msent", "Sent on", "cm.sent_at::date")], date_default="msent",
    default_cols=["mcamp", "mch", "mwho", "mst", "msent", "mreplied"], default_sort=("msent", "desc"),
    hint="Every WhatsApp and email campaign message — delivered, opened, replied.",
)
RB.SUBJECTS["campaigns"]["from"] = _camp_from


# ── Email sequences ──────────────────────────────────────────────────────────
_subject(
    "sequences", label="Email sequences", noun="people", id="sp.id", tenant="sp.tenant_id", gate="manager",
    groups=[("Person in a sequence", [
        _col("sseq", "Sequence", "sq.name"),
        _col("semail", "Email", "sp.email"),
        _col("sst", "Status", "sp.status", "lm_seqst"),
        _col("ssteps", "Emails sent", "COALESCE(sp.steps_sent, 0)", "int"),
        _col("sadded", "Added on", "sp.added_at::date", "date"),
        _col("saddedby", "Added by", "sp.added_by", "person"),
        _col("slast", "Last email on", "sp.last_sent_at::date", "date"),
        _col("snext", "Next email due", "sp.next_due_at::date", "date"),
        _col("sstop", "Stopped because", "sp.stop_reason"),
    ])],
    group_too=("sseq", "sstop"), no_group=("semail",),
    measures=[("count", "Number of people", None, "int"),
              ("avg_steps", "Average emails sent", "AVG(COALESCE(sp.steps_sent, 0))", "int")],
    extras=[("Finished", "COUNT(*) FILTER (WHERE sp.status = 'finished')", "int"),
            ("Stopped", "COUNT(*) FILTER (WHERE sp.status = 'stopped')", "int")],
    dates=[("sadded", "Added on", "sp.added_at::date"), ("slast", "Last email on", "sp.last_sent_at::date")],
    date_default="sadded", default_cols=["sseq", "semail", "sst", "ssteps", "sadded", "slast"],
    default_sort=("sadded", "desc"), hint="Who is in which email sequence, how far they got and why they stopped.",
)
RB.SUBJECTS["sequences"]["from"] = lambda t, joins: "email_sequence_people sp JOIN email_sequences sq ON sq.id = sp.sequence_id"


# ── Follow-ups & tasks ───────────────────────────────────────────────────────
# 10 Dec 2026 (approved mock-up 4ekZuV5JynEDrZmkxoC9bp): the follow-ups your AI Agent
# writes (sfu_items) join the follow-up dates your team sets (lead_followups).
# "Written by" tells them apart. Message words are never read.
_FU = ("CASE WHEN f.done_at IS NOT NULL THEN 'done' WHEN f.cancelled_at IS NOT NULL THEN 'cancelled' "
       "WHEN f.due_date < CURRENT_DATE THEN 'overdue' WHEN f.due_date = CURRENT_DATE THEN 'today' ELSE 'upcoming' END")
_SFU_KINDS = "('ai','call','remind')"


def _fu_rows(t):
    """One row per follow-up: your team's dates, then your AI Agent's follow-ups."""
    team = f"""SELECT f.id::text AS id, f.tenant_id, f.lead_id, 'team'::text AS wby, 'task'::text AS kind,
                      NULL::text AS stage, NULL::int AS num, f.channel AS chan, {_FU} AS st,
                      f.due_date AS due_on, f.created_at AS written_at, NULL::timestamptz AS sent_at,
                      f.set_by_name AS set_by, COALESCE(f.auto, FALSE) AS auto, f.done_at, f.done_by_name AS done_by,
                      f.done_action AS done_how, COALESCE(f.reschedule_count, 0) AS moved, f.cancelled_at,
                      NULL::text AS approved_by, FALSE AS edited, NULL::text AS reject_reason,
                      NULL::timestamptz AS replied_at
                 FROM lead_followups f WHERE f.tenant_id = {int(t)}"""
    if not RB.table_exists("sfu_items"):
        return team
    _rep = "s.replied_at" if "sfu_items.replied_at" in RB._schema()["cols"] else "NULL::timestamptz"
    ai = f"""SELECT 'a' || s.id, s.tenant_id, s.lead_id, 'ai', CASE WHEN s.kind = 'ai' AND s.step = -3 THEN 'question'
                           WHEN s.kind = 'ai' THEN 'message' WHEN s.kind = 'call' THEN 'call' ELSE 'reminder' END,
                    s.stage, CASE WHEN s.step >= 0 THEN s.step + 1 END, s.channel,
                    CASE s.status WHEN 'waiting' THEN 'waiting' WHEN 'todo' THEN 'todo' WHEN 'approved' THEN 'approved'
                                  WHEN 'sent' THEN 'sent' WHEN 'rejected' THEN 'rejected' WHEN 'skipped' THEN 'skipped'
                                  WHEN 'done' THEN 'done' ELSE 'stopped' END,
                    COALESCE(s.send_at, s.created_at)::date, s.created_at, s.sent_at,
                    'Your AI Agent', TRUE, CASE WHEN s.status = 'done' THEN s.decided_at END,
                    CASE WHEN s.status = 'done' THEN s.decided_by END, NULL, 0, NULL,
                    CASE WHEN s.status IN ('approved','sent') THEN s.decided_by END, COALESCE(s.edited, FALSE),
                    CASE WHEN s.status = 'rejected' THEN s.reject_reason END, {_rep}
               FROM sfu_items s WHERE s.tenant_id = {int(t)} AND s.kind IN {_SFU_KINDS}"""
    return team + "\nUNION ALL\n" + ai


def _fu_from(t, joins):
    sql = f"({_fu_rows(t)}) f JOIN merchant_pipeline_leads l ON l.id = f.lead_id"
    if "tier" in joins:
        sql += "\n" + RB._tier_join(t)
        sql += "\nLEFT JOIN sfu_temp ftmp ON ftmp.tenant_id = l.tenant_id AND ftmp.lead_id = l.id" if RB.table_exists("sfu_temp") else ""
    return sql


_FU_TIER = "COALESCE(ftmp.tier, tr.tier)" if RB.table_exists("sfu_temp") else "tr.tier"
_FU_NEXT = ("CASE WHEN l.outcome IN ('won','lost','dropped','not_a_fit') THEN l.outcome "
            "WHEN f.stage IS NOT NULL AND l.stage IS DISTINCT FROM f.stage THEN 'moved' "
            "WHEN f.replied_at IS NOT NULL THEN 'replied' ELSE 'nothing' END")
_FU_DAYS = "ROUND((EXTRACT(EPOCH FROM (f.replied_at - f.sent_at)) / 86400.0)::numeric, 1)"
_subject(
    "followups", label="Follow-ups & tasks", noun="follow-ups", id="f.id", tenant="f.tenant_id", scope="leads",
    member="fassigned", cur="l.currency",
    groups=[("Follow-up", [
        _col("fby", "Written by", "f.wby", "lm_fuby"),
        _col("fkind", "Kind", "f.kind", "lm_fukind"),
        _col("fstep", "Step", "f.stage", "stage"),
        _col("fnum", "Follow-up number", "f.num", "int"),
        RB._flags({"key": "ftier", "label": "Hot, Warm or Cold", "expr": _FU_TIER, "fmt": "lm_tier", "joins": ("tier",)}),
        _col("fchannel", "Channel", "f.chan", "lm_fuch"),
        _col("fstatus", "Status", "f.st", "lm_fust"),
        _col("fappr", "Approved by", "f.approved_by", "person"),
        _col("fedited", "Edited before sending", "f.edited", "yesno"),
        _col("frej", "Reason rejected", "f.reject_reason"),
        _col("fdue", "Due on", "f.due_on", "date"),
        _col("fset", "Written on", "f.written_at::date", "date"),
        _col("fsent", "Sent on", "f.sent_at::date", "date"),
        _col("freplied", "Replied", "(f.replied_at IS NOT NULL)", "yesno"),
        _col("frdays", "Days to reply", _FU_DAYS, "dec1"),
        _col("fnext", "What happened next", _FU_NEXT, "lm_funext"),
        _col("fauto", "Set automatically", "f.auto", "yesno"),
        _col("fsetby", "Set by", "f.set_by", "person"),
        _col("fdone", "Done on", "f.done_at::date", "date"),
        _col("fdoneby", "Done by", "f.done_by", "person"),
        _col("fdonehow", "What was done", "f.done_how", "title"),
        _col("fmoved", "Times moved", "f.moved", "int"),
        _col("fontime", "Done on time", "(f.done_at IS NOT NULL AND f.done_at::date <= f.due_on)", "yesno"),
        _col("flate", "Days late", "CASE WHEN f.st = 'overdue' THEN CURRENT_DATE - f.due_on END", "int"),
    ]), ("Customer", [
        _col("fcust", "Customer", "l.customer_name"),
        _col("fassigned", "The person it belongs to", "l.assigned_key", "assigned"),
        _col("fstage", "Step now", "l.stage", "stage"),
    ])],
    no_group=("fcust", "frej", "frdays"), group_too=("fnum",),
    measures=[("count", "Number of follow-ups", None, "int"),
              ("reply_rate", "Reply rate",
               "100.0 * COUNT(*) FILTER (WHERE f.replied_at IS NOT NULL) / NULLIF(COUNT(*) FILTER (WHERE f.st = 'sent'), 0)", "pct"),
              ("avg_rdays", "Average days to reply", f"AVG({_FU_DAYS})", "dec1"),
              ("n_edited", "Edited before sending", "COUNT(*) FILTER (WHERE f.edited)", "int"),
              ("n_rejected", "Rejected", "COUNT(*) FILTER (WHERE f.st = 'rejected')", "int"),
              ("avg_moved", "Average times moved", "AVG(f.moved)", "int")],
    extras=[("Sent", "COUNT(*) FILTER (WHERE f.st = 'sent')", "int"),
            ("Replied", "COUNT(*) FILTER (WHERE f.replied_at IS NOT NULL)", "int"),
            ("Reply rate", "100.0 * COUNT(*) FILTER (WHERE f.replied_at IS NOT NULL) / NULLIF(COUNT(*) FILTER (WHERE f.st = 'sent'), 0)", "pct"),
            ("Done", "COUNT(*) FILTER (WHERE f.st = 'done')", "int"),
            ("Overdue", "COUNT(*) FILTER (WHERE f.st = 'overdue')", "int")],
    dates=[("fdue", "Due on", "f.due_on"), ("fset", "Written on", "f.written_at::date"),
           ("fsent", "Sent on", "f.sent_at::date"), ("fdone", "Done on", "f.done_at::date")],
    date_default="fdue", default_cols=["fdue", "fby", "fstatus", "fcust", "fassigned", "fchannel", "fstep"],
    default_sort=("fdue", "asc"),
    hint="Follow-ups written by your AI Agent or set by your team: approved, sent, replied, done or overdue.",
)
RB.SUBJECTS["followups"]["from"] = _fu_from


# ── Channels ─────────────────────────────────────────────────────────────────
# 10 Dec 2026: each channel side by side, from first message to won. A customer
# counts under the channel they first came in on (a customer who moved from
# Messenger to email stays under Messenger).
_CH = ("CASE WHEN l.source IN ('website','webchat','web_chat','web','chat') THEN 'website' "
       "WHEN l.source = 'whatsapp' THEN 'whatsapp' WHEN l.source = 'email' THEN 'email' "
       "WHEN l.source IN ('messenger','facebook') THEN 'messenger' WHEN l.source = 'instagram' THEN 'instagram' "
       "WHEN l.source = 'quote_request' THEN 'quote_form' WHEN l.source = 'import' OR l.import_id IS NOT NULL THEN 'import' "
       "WHEN l.source = 'manual' THEN 'manual' ELSE 'none' END")
_CH_HAND = ("(EXISTS (SELECT 1 FROM wa_handoff_state h WHERE h.tenant_id = l.tenant_id AND l.whatsapp_number <> '' "
            "AND regexp_replace(h.customer_phone, '\\D', '', 'g') = regexp_replace(l.whatsapp_number, '\\D', '', 'g')) "
            "OR EXISTS (SELECT 1 FROM handoff_requests r WHERE r.tenant_id = l.tenant_id AND COALESCE(l.email, '') <> '' "
            "AND lower(r.visitor_email) = lower(l.email)))")


def _ch_from(t, joins):
    sql = "merchant_pipeline_leads l"
    if "cfu" in joins and RB.table_exists("sfu_items"):
        sql += f"""
LEFT JOIN (SELECT lead_id, COUNT(*) FILTER (WHERE status = 'sent') AS sent_n,
                  COUNT(*) FILTER (WHERE replied_at IS NOT NULL) AS replied_n
             FROM sfu_items WHERE tenant_id = {int(t)} AND kind = 'ai' GROUP BY lead_id) cfu ON cfu.lead_id = l.id"""
    elif "cfu" in joins:
        sql += "\nLEFT JOIN (SELECT NULL::int AS lead_id, 0 AS sent_n, 0 AS replied_n) cfu ON FALSE"
    return sql


_subject(
    "channels", label="Channels", noun="customers", id="l.id", tenant="l.tenant_id", scope="leads",
    member="hassigned", cur="l.currency",
    groups=[("Channel", [
        _col("hch", "Channel they came in on", _CH, "lm_chfirst"),
        _col("hhand", "Handed to your team", _CH_HAND, "yesno"),
        _col("hfus", "Follow-ups sent", "COALESCE(cfu.sent_n, 0)", "int", joins=("cfu",)),
        _col("hrep", "Replied to a follow-up", "(COALESCE(cfu.replied_n, 0) > 0)", "yesno", joins=("cfu",)),
        _col("hopp", "Became an opportunity", "(l.is_opportunity OR l.outcome = 'won')", "yesno"),
        _col("hwon", "Won", "(l.outcome = 'won')", "yesno"),
    ]), ("Customer", [
        _col("hcust", "Customer", "l.customer_name"),
        _col("hassigned", "The person it belongs to", "l.assigned_key", "assigned"),
        _col("hstage", "Step now", "l.stage", "stage"),
        _col("hcreated", "First came in on", "l.created_at::date", "date"),
    ])],
    group_too=("hch",), no_group=("hcust", "hfus"),
    measures=[("count", "New enquiries", None, "int"),
              ("n_opp", "Opportunities", "COUNT(*) FILTER (WHERE l.is_opportunity OR l.outcome = 'won')", "int"),
              ("n_won", "Won", "COUNT(*) FILTER (WHERE l.outcome = 'won')", "int")],
    extras=[("AI Agent alone", f"COUNT(*) FILTER (WHERE NOT {_CH_HAND})", "int"),
            ("To your team", f"COUNT(*) FILTER (WHERE {_CH_HAND})", "int"),
            ("Follow-ups sent", "COALESCE(SUM(cfu.sent_n), 0)", "int"),
            ("Replied", "COALESCE(SUM(cfu.replied_n), 0)", "int"),
            ("Reply rate", "100.0 * SUM(cfu.replied_n) / NULLIF(SUM(cfu.sent_n), 0)", "pct"),
            ("Opportunities", "COUNT(*) FILTER (WHERE l.is_opportunity OR l.outcome = 'won')", "int"),
            ("Won", "COUNT(*) FILTER (WHERE l.outcome = 'won')", "int")],
    always_joins=("cfu",),
    dates=[("hcreated", "First came in on", "l.created_at::date")], date_default="hcreated",
    default_cols=["hcust", "hch", "hhand", "hfus", "hopp", "hwon", "hcreated"], default_sort=("hcreated", "desc"),
    hint="Website chat, WhatsApp, Messenger, Instagram and email side by side: enquiries, follow-ups, opportunities, won.",
)
RB.SUBJECTS["channels"]["from"] = _ch_from


# ── Team activity ────────────────────────────────────────────────────────────
_subject(
    "activity", label="Team activity", noun="actions", id="a.id", tenant="a.tenant_id", scope="own", own="a.actor_key",
    member="awho",
    groups=[("Action", [
        _col("awho", "Team member", "a.actor_key", "assigned"),
        _col("aact", "Action", "a.action", "action"),
        _col("adate", "Date", "a.created_at::date", "date"),
        _col("aqty", "How many", "COALESCE(a.qty, 1)", "int"),
        _col("aauto", "Done automatically", "COALESCE(a.auto, FALSE)", "yesno"),
        _col("areply", "Message to a customer", "(a.action IN ('wa_sent','messenger_sent','webchat_sent','email_sent'))", "yesno"),
        _col("acust", "Customer", "l.customer_name"),
    ])],
    group_too=("aact",), no_group=("acust",),
    measures=[("count", "Number of actions", None, "int"), ("sum_qty", "Total (how many)", "SUM(COALESCE(a.qty, 1))", "int")],
    dates=[("adate", "Date", "a.created_at::date")], date_default="adate",
    default_cols=["adate", "awho", "aact", "acust", "aqty"], default_sort=("adate", "desc"),
    hint="What each team member did — calls, messages, emails, stage moves.",
)
RB.SUBJECTS["activity"]["from"] = lambda t, joins: "staff_activity a LEFT JOIN merchant_pipeline_leads l ON l.id = a.lead_id"


# ── AI Agent usage ───────────────────────────────────────────────────────────
_subject(
    "ai", label="AI Agent usage", noun="AI Agent replies", id="u.id", tenant="u.tenant_id", gate="manager",
    groups=[("AI Agent reply", [
        _col("udate", "Date", "u.created_at::date", "date"),
        _col("usite", "Website", "u.website"),
        _col("uplan", "Plan", "u.key_type", "lm_plan"),
        _col("utok", "Words used (tokens)", "COALESCE(u.used_tokens, 0)", "int"),
        _col("uconv", "Conversation", "u.session_id"),
    ])],
    group_too=("usite",), no_group=("uconv",),
    measures=[("count", "Number of AI Agent replies", None, "int"),
              ("sum_tok", "Tokens used", "SUM(COALESCE(u.used_tokens, 0))", "int")],
    extras=[("Conversations", "COUNT(DISTINCT u.session_id)", "int")],
    dates=[("udate", "Date", "u.created_at::date")], date_default="udate",
    default_cols=["udate", "usite", "uplan", "utok"], default_sort=("udate", "desc"),
    hint="How much the AI Agent answered, by day and website.",
)
RB.SUBJECTS["ai"]["from"] = lambda t, joins: "usage_events u"


# ── Orders (Products & Orders) and products sold ─────────────────────────────
_OTOT = "fx_to_selling(o.total_amount, o.currency, o.tenant_id)"
_subject(
    "orders", label="Orders", noun="orders", id="o.id", tenant="o.tenant_id", gate="orders", cur="o.currency",
    groups=[("Order", [
        _col("oref", "Order number", "o.reference"),
        _col("ocust", "Customer", "o.customer_name"),
        _col("ophone", "Phone", "o.customer_phone"),
        _col("ost", "Status", "o.status", "lm_ordst"),
        _col("opay", "Payment method", "o.payment_method", "title"),
        _col("otot", "Order total", _OTOT, "money"),
        _col("opaid", "Amount paid", "fx_to_selling(o.amount_paid, o.currency, o.tenant_id)", "money"),
        _col("ofee", "Delivery fee", "fx_to_selling(o.delivery_fee, o.currency, o.tenant_id)", "money"),
        _col("ocur", "Currency", "o.currency"),
        _col("odate", "Ordered on", "o.created_at::date", "date"),
        # Orders from chats (Custom Dashboards Phase 2): the buyer messaged the business on WhatsApp
        # before ordering. Orders keep only a phone number, so other channels can't be matched.
        _col("ochat", "Ordered after a WhatsApp chat",
             "EXISTS (SELECT 1 FROM wa_message_log w WHERE w.tenant_id = o.tenant_id AND w.direction = 'inbound' "
             "AND w.created_at <= o.created_at AND RIGHT(regexp_replace(w.customer_phone, '\\D', '', 'g'), 9) = "
             "RIGHT(regexp_replace(o.customer_phone, '\\D', '', 'g'), 9))", "yesno"),
        # An order made from a won quotation (Products & Orders) — its sale is already the won deal.
        _col("ofromquote", "Made from a quotation",
             "EXISTS (SELECT 1 FROM quotations qq WHERE qq.order_id = o.id)", "yesno"),
        _col("opaidon", "Paid on", "o.paid_at::date", "date"),
        _col("odisp", "Dispatched on", "o.dispatched_at::date", "date"),
        _col("odeliv", "Delivered on", "o.delivered_at::date", "date"),
        _col("ocourier", "Courier", "o.courier"),
        _col("oitems", "Number of items", "(SELECT COALESCE(SUM(i.quantity), 0) FROM order_items i WHERE i.order_id = o.id)", "int"),
    ])],
    group_too=("ocourier", "ocur"), no_group=("oref", "ocust", "ophone"),
    measures=[("count", "Number of orders", None, "int"), ("sum_tot", "Sum of Order total", f"SUM({_OTOT})", "money"),
              ("avg_tot", "Average order", f"AVG({_OTOT})", "money")],
    extras=[("Paid", "COUNT(*) FILTER (WHERE o.paid_at IS NOT NULL)", "int"),
            ("Paid value", f"COALESCE(SUM({_OTOT}) FILTER (WHERE o.paid_at IS NOT NULL), 0)", "money")],
    dates=[("odate", "Ordered on", "o.created_at::date"), ("opaidon", "Paid on", "o.paid_at::date")],
    date_default="odate", default_cols=["oref", "ocust", "ost", "otot", "odate", "opaidon"], default_sort=("odate", "desc"),
    hint="Orders in Products & Orders — status, totals, paid and delivered.",
)
RB.SUBJECTS["orders"]["from"] = lambda t, joins: "orders o"

# 10 Dec 2026 (approved mock-up): "Products & services" — what is asked for in
# enquiries, what is on your quotes and what is ordered online, so a service
# business sees its services too. One row per line: an online order line, a
# quote line, or an enquiry's "Product interest" when it has no quote yet.
def _px_rows(t):
    t = int(t)
    parts = []
    if RB.table_exists("quote_requests"):
        parts.append(f"""SELECT 'q' || qr.id || '-' || x.n AS id, qr.tenant_id, NULLIF(trim(x.e->>'name'), '') AS name,
                    'quote'::text AS src, CASE WHEN (x.e->>'qty') ~ '^[0-9.]+$' THEN (x.e->>'qty')::numeric END AS qty,
                    CASE WHEN (x.e->>'price') ~ '^[0-9.]+$' THEN (x.e->>'price')::numeric END AS price,
                    COALESCE(qr.quote_currency, qr.currency) AS cur, qr.created_at AS at,
                    (qr.first_quote_at IS NOT NULL OR qr.status IN ('quote_sent','won','lost')) AS quoted,
                    (qr.status = 'won') AS won, qr.lead_id, NULL::text AS ref
               FROM quote_requests qr CROSS JOIN LATERAL jsonb_array_elements(COALESCE(qr.lines, '[]'::jsonb)) WITH ORDINALITY x(e, n)
              WHERE qr.tenant_id = {t} AND COALESCE(qr.status, '') <> 'deleted'""")
    if RB.table_exists("orders") and RB.table_exists("order_items"):
        parts.append(f"""SELECT 'o' || i.id, o.tenant_id, i.product_name, 'order', i.quantity, i.unit_price, o.currency,
                    o.created_at, FALSE, TRUE, NULL::int, o.reference
               FROM order_items i JOIN orders o ON o.id = i.order_id
              WHERE o.tenant_id = {t} AND o.status <> 'CANCELLED'""")
    noq = ("AND NOT EXISTS (SELECT 1 FROM quote_requests r WHERE r.lead_id = l.id)"
           if RB.table_exists("quote_requests") else "")
    parts.append(f"""SELECT 'l' || l.id, l.tenant_id, trim(l.product_interest), 'enquiry', NULL::numeric, NULL::numeric,
                l.currency, l.created_at, FALSE, (l.outcome = 'won'), l.id, NULL
           FROM merchant_pipeline_leads l
          WHERE l.tenant_id = {t} AND COALESCE(trim(l.product_interest), '') <> '' {noq}""")
    return "\nUNION ALL\n".join(parts)


_subject(
    "products", label="Products & services", noun="products and services", id="px.id", tenant="px.tenant_id",
    cur="px.cur",
    groups=[("Product or service", [
        _col("pname", "Product or service", "px.name"),
        _col("psrc", "Where it came from", "px.src", "lm_pxsrc"),
        _col("pquoted", "On a quote", "px.quoted", "yesno"),
        _col("pwon", "Won or ordered", "px.won", "yesno"),
        _col("pqty", "Quantity", "COALESCE(px.qty, 0)", "int"),
        _col("pprice", "Unit price", "fx_to_selling(px.price, px.cur, px.tenant_id)", "money"),
        _col("psub", "Line total", "fx_to_selling(px.price * COALESCE(px.qty, 1), px.cur, px.tenant_id)", "money"),
        _col("pdate", "Date", "px.at::date", "date"),
        _col("pref", "Order number", "px.ref"),
    ])],
    group_too=("pname",), no_group=("pref",),
    measures=[("count", "Times asked for", None, "int"),
              ("n_quoted", "Times quoted", "COUNT(*) FILTER (WHERE px.quoted)", "int"),
              ("n_won", "Times won or ordered", "COUNT(*) FILTER (WHERE px.won)", "int"),
              ("sum_qty", "Quantity", "SUM(COALESCE(px.qty, 0))", "int"),
              ("sum_sub", "Value won or ordered",
               "SUM(fx_to_selling(px.price * COALESCE(px.qty, 1), px.cur, px.tenant_id)) FILTER (WHERE px.won)", "money")],
    extras=[("On a quote", "COUNT(*) FILTER (WHERE px.quoted)", "int"),
            ("Won or ordered", "COUNT(*) FILTER (WHERE px.won)", "int")],
    dates=[("pdate", "Date", "px.at::date")], date_default="pdate",
    default_cols=["pname", "psrc", "pquoted", "pwon", "pqty", "psub", "pdate"], default_sort=("pdate", "desc"),
    hint="Which products and services are asked for, quoted and ordered most.",
)
RB.SUBJECTS["products"]["from"] = lambda t, joins: f"({_px_rows(t)}) px"


# ── Discount codes given in chats ────────────────────────────────────────────
_subject(
    "discounts", label="Discount codes", noun="codes", id="d.id", tenant="d.tenant_id", gate="shop",
    groups=[("Discount code", [
        _col("dcode", "Code", "d.code"),
        _col("dkind", "Kind", "d.kind", "lm_dckind"),
        _col("dval", "Value", "d.value", "int"),
        _col("dby", "Given by", "COALESCE(d.given_by_name, d.given_by)", "person"),
        _col("ddate", "Given on", "d.created_at::date", "date"),
        _col("dends", "Ends on", "d.ends_at::date", "date"),
        _col("dused", "Used in an order", "(d.used_at IS NOT NULL)", "yesno"),
        _col("dusedon", "Used on", "d.used_at::date", "date"),
        _col("dplat", "Shop", "d.platform", "title"),
        _col("dst", "Status", "d.status", "title"),
        _col("demail", "Customer email", "d.buyer_email"),
    ])],
    no_group=("dcode", "demail"),
    measures=[("count", "Number of codes", None, "int")],
    extras=[("Used", "COUNT(*) FILTER (WHERE d.used_at IS NOT NULL)", "int"),
            ("Use rate", "100.0 * COUNT(*) FILTER (WHERE d.used_at IS NOT NULL) / NULLIF(COUNT(*), 0)", "pct")],
    dates=[("ddate", "Given on", "d.created_at::date"), ("dusedon", "Used on", "d.used_at::date")], date_default="ddate",
    default_cols=["dcode", "dkind", "dval", "dby", "ddate", "dused"], default_sort=("ddate", "desc"),
    hint="Discount codes given in chats and whether customers used them.",
)
RB.SUBJECTS["discounts"]["from"] = lambda t, joins: "chat_discount_codes d"


# ── Cart recovery (WooCommerce) ──────────────────────────────────────────────
_subject(
    "carts", label="Cart recovery", noun="cart events", id="e.id", tenant="e.tenant_id", gate="carts",
    groups=[("Cart event", [
        _col("eev", "What happened", "e.event_type", "lm_cart"),
        _col("eval", "Cart value", "e.cart_value", "money"),
        _col("eemail", "Customer email", "e.customer_email"),
        _col("epage", "Page", "e.page_url"),
        _col("edate", "Date", "e.created_at::date", "date"),
        _col("esess", "Visit", "e.session_id"),
    ])],
    no_group=("eemail", "esess"), group_too=("epage",),
    measures=[("count", "Number of events", None, "int"), ("sum_val", "Sum of Cart value", "SUM(COALESCE(e.cart_value, 0))", "money")],
    extras=[("Visits", "COUNT(DISTINCT e.session_id)", "int")],
    dates=[("edate", "Date", "e.created_at::date")], date_default="edate",
    default_cols=["edate", "eev", "eval", "eemail", "epage"], default_sort=("edate", "desc"),
    hint="WooCommerce carts left behind and the reminders shown.",
)
RB.SUBJECTS["carts"]["from"] = lambda t, joins: "cart_events e"

for _k in list(RB.SUBJECTS):
    RB.SUBJECTS[_k].pop("from_", None)

# Tables each subject reads; a subject is only offered when they all exist.
NEEDS = {
    "quotes": ["quote_requests"], "contacts": ["wa_contacts", "crm_companies"],
    "conversations": ["wa_message_log", "chat_messages", "fb_message_log", "wa_handoff_state", "handoff_requests",
                      "web_chat_replies"],
    "calls": ["lead_calls", "wa_calls"], "campaigns": ["wa_campaign_recipients", "wa_campaigns",
                                                       "email_campaign_recipients", "email_campaigns"],
    "sequences": ["email_sequence_people", "email_sequences"], "followups": ["lead_followups", "merchant_pipeline_leads"], "channels": ["merchant_pipeline_leads"],
    "activity": ["staff_activity"], "ai": ["usage_events"], "orders": ["orders", "order_items"],
    "products": ["merchant_pipeline_leads"], "discounts": ["chat_discount_codes"], "carts": ["cart_events"],
}


# ── Ready-made reports (R5) ──────────────────────────────────────────────────
# Opened in the builder unsaved; "Save report" keeps a copy of your own.
# set: b2b (quotes plan), b2c (shop / orders), both. A report only shows when
# the business may use its subject. Left out until the data exists: chat-to-order funnel and who made the sale
# (shop orders tied to chats), products asked about but not bought, questions
# the AI Agent couldn't answer.
RB.READY = [
    {"key": "quotes_wonlost", "set": "b2b", "label": "Quotes won and lost", "desc": "Every quote by its outcome",
     "cfg": {"subject": "quotes", "g1": "qstatus", "view": "summary", "chart": "pie", "period": "this_quarter"}},
    {"key": "quotes_by_member", "set": "b2b", "label": "Quotes won by team member", "desc": "Won value per person",
     "cfg": {"subject": "quotes", "f": "qstatus|is|won", "g1": "qassigned", "m": "sum_qvalue", "view": "summary",
             "chart": "hbar", "period": "this_quarter", "datef": "qclosed"}},
    {"key": "quotes_waiting", "set": "b2b", "label": "Quotes waiting on the customer", "desc": "Sent, no answer yet — oldest first",
     "cfg": {"subject": "quotes", "f": "qstatus|is|quote_sent", "col": ["ref", "bcompany", "qassigned", "qvalue", "firstsent", "waiting", "opens"],
             "cols_set": "1", "sort": "waiting", "dir": "desc", "period": "all", "chart": "table"}},
    {"key": "quote_revenue", "set": "b2b", "label": "Revenue from won quotes",
     "desc": "Invoiced, paid, overdue — read from Xero, QuickBooks or Sage",
     "cfg": {"subject": "quotes", "f": "qstatus|is|won", "g1": "ivst", "m": "sum_ivamt", "view": "summary",
             "chart": "donut", "period": "this_quarter", "datef": "qclosed"}},
    {"key": "overdue_invoices", "set": "b2b", "label": "Overdue invoices from won quotes",
     "desc": "Read from Xero, QuickBooks or Sage — most overdue first",
     "cfg": {"subject": "quotes", "f": ["qstatus|is|won", "ivst|is|overdue"],
             "col": ["ref", "bcompany", "qassigned", "ivsys", "ivnum", "ivamt", "ivdue", "ivlate"], "cols_set": "1",
             "sort": "ivlate", "dir": "desc", "period": "all", "chart": "table"}},
    {"key": "quotes_pivot", "set": "b2b", "label": "Quotes by team member and month", "desc": "Quote value per person, each month in a column",
     "cfg": {"subject": "quotes", "g1": "qassigned", "g2": "requested@month", "m": "sum_qvalue", "view": "summary",
             "chart": "pivot", "period": "this_year"}},
    {"key": "deal_funnel", "set": "both", "label": "Deals by stage", "desc": "Deals at each stage of the Sales Pipeline",
     "cfg": {"subject": "deals", "g1": "stage", "view": "summary", "chart": "funnel", "period": "all"}},
    # Leads & CRM tab (21 Nov 2026, approved simple-reports mock-up Nbf3F8K2ShDdocrnpbrTGr) — every plan
    {"key": "new_leads", "set": "both", "label": "New leads", "desc": "Week by week, by where they came from",
     "cfg": {"subject": "leads", "g1": "created@week", "g2": "source", "view": "summary", "chart": "stacked",
             "period": "90", "datef": "created"}},
    {"key": "lead_tiers", "set": "both", "label": "Hot, warm and cold leads", "desc": "Open leads by buying intent",
     "cfg": {"subject": "leads", "f": "outcome|is|open_lead", "g1": "tier", "view": "summary", "chart": "pie",
             "period": "all"}},
    {"key": "deals_quiet", "set": "both", "label": "Deals gone quiet", "desc": "Open deals with no activity for 14 days or more",
     "cfg": {"subject": "deals", "f": ["outcome|is|open_deal", "quietdays|gte|14"],
             "col": ["customer", "company", "stage", "assigned", "value", "lastact", "quietdays"], "cols_set": "1",
             "sort": "quietdays", "dir": "desc", "period": "all", "chart": "table"}},
    {"key": "stage_days", "set": "both", "label": "Days in each stage", "desc": "Average days open deals have sat in their stage",
     "cfg": {"subject": "deals", "f": "outcome|is|open_deal", "g1": "stage", "m": "avg_daysstage", "view": "summary",
             "chart": "hbar", "period": "all"}},
    {"key": "open_deals_member", "set": "both", "label": "Open deals by team member", "desc": "Open deals and their value per person",
     "cfg": {"subject": "deals", "f": "outcome|is|open_deal", "g1": "assigned", "m": "sum_value", "view": "summary",
             "chart": "hbar", "period": "all"}},
    {"key": "deals_wonlost", "set": "both", "label": "Deals won and lost", "desc": "Won, lost and dropped deals",
     "cfg": {"subject": "deals", "f": "outcome|not|open_deal", "g1": "outcome", "view": "summary", "chart": "pie",
             "period": "this_quarter", "datef": "closed"}},
    {"key": "new_contacts", "set": "both", "label": "New contacts", "desc": "Month by month, and how they were added",
     "cfg": {"subject": "contacts", "g1": "cadded@month", "g2": "csource", "view": "summary", "chart": "stacked",
             "period": "this_year"}},
    {"key": "where_enquiries", "set": "both", "label": "Where enquiries come from", "desc": "Enquiries by where they came from",
     "cfg": {"subject": "leads", "g1": "source", "view": "summary", "chart": "pie", "period": "this_quarter"}},
    {"key": "not_a_fit", "set": "b2b", "label": "Not a fit", "desc": "Enquiries marked Not a fit, by reason",
     "cfg": {"subject": "leads", "f": "outcome|is|not_a_fit", "g1": "reason", "view": "summary", "chart": "hbar",
             "period": "this_quarter"}},
    {"key": "missed_replies", "set": "both", "label": "Missed and slow replies", "desc": "Chats waiting for a reply, by channel",
     "cfg": {"subject": "conversations", "f": "vwait|is|true", "g1": "vch", "m": "count", "view": "summary",
             "chart": "bar", "period": "30", "datef": "vlast"}},
    {"key": "handovers", "set": "both", "label": "AI Agent hand-overs", "desc": "Chats handed to staff, by channel",
     "cfg": {"subject": "conversations", "f": "vhanded|is|true", "g1": "vch", "view": "summary", "chart": "pie", "period": "30"}},
    {"key": "new_wa_customers", "set": "both", "label": "New WhatsApp customers",
     "desc": "People messaging you on WhatsApp for the first time, per week",
     "cfg": {"subject": "conversations", "f": "vch|is|whatsapp", "g1": "vstart@week", "view": "summary",
             "chart": "bar", "period": "90", "datef": "vstart"}},
    {"key": "first_reply", "set": "both", "label": "First reply time", "desc": "Average minutes to the first reply, by channel",
     "cfg": {"subject": "conversations", "g1": "vch", "m": "avg_first", "view": "summary", "chart": "bar", "period": "30"}},
    {"key": "calls", "set": "both", "label": "Calls", "desc": "Calls by result: answered, no answer, busy",
     "cfg": {"subject": "calls", "g1": "kres", "view": "summary", "chart": "pie", "period": "30"}},
    {"key": "campaigns", "set": "both", "label": "Email & WhatsApp campaigns", "desc": "Sent, opened and replied, per campaign",
     "cfg": {"subject": "campaigns", "g1": "mcamp", "view": "summary", "chart": "table", "period": "90"}},
    {"key": "sequences", "set": "both", "label": "Email sequences", "desc": "Who finished, who stopped",
     "cfg": {"subject": "sequences", "g1": "sseq", "g2": "sst", "view": "summary", "chart": "stacked", "period": "90"}},
    # 10 Dec 2026: follow-ups your AI Agent writes (approved mock-up 4ekZuV5JynEDrZmkxoC9bp)
    {"key": "fu_replies", "set": "both", "label": "Replies to follow-ups", "desc": "Follow-ups your AI Agent wrote, by step: sent and replied",
     "cfg": {"subject": "followups", "f": "fby|is|ai", "g1": "fstep", "view": "summary", "chart": "bar", "period": "30", "datef": "fset"}},
    {"key": "fu_step_replies", "set": "both", "label": "Reply rate by step", "desc": "Which step's follow-ups get the most replies",
     "cfg": {"subject": "followups", "f": "fby|is|ai", "g1": "fstep", "m": "reply_rate", "view": "summary", "chart": "hbar", "period": "90", "datef": "fset"}},
    {"key": "fu_tier_replies", "set": "both", "label": "Replies by Hot, Warm or Cold", "desc": "Reply rate for Hot, Warm and Cold customers",
     "cfg": {"subject": "followups", "f": "fby|is|ai", "g1": "ftier", "m": "reply_rate", "view": "summary", "chart": "bar", "period": "90", "datef": "fset"}},
    {"key": "fu_people", "set": "both", "label": "Approved, edited or rejected", "desc": "What each person did with the follow-ups your AI Agent wrote",
     "cfg": {"subject": "followups", "f": "fby|is|ai", "g1": "fassigned", "g2": "fstatus", "view": "summary", "chart": "stacked", "period": "30", "datef": "fset"}},
    {"key": "fu_moves", "set": "both", "label": "What happened next", "desc": "What happened after your AI Agent's follow-ups",
     "cfg": {"subject": "followups", "f": "fby|is|ai", "g1": "fnext", "view": "summary", "chart": "pie", "period": "30", "datef": "fset"}},
    {"key": "fu_waiting", "set": "both", "label": "Waiting to be approved", "desc": "Follow-ups your AI Agent wrote that no one has approved yet",
     "cfg": {"subject": "followups", "f": ["fby|is|ai", "fstatus|is|waiting"], "col": ["fset", "fcust", "fassigned", "fstep", "fnum", "fchannel"],
             "cols_set": "1", "sort": "fset", "dir": "asc", "period": "all", "chart": "table"}},
    {"key": "followups", "set": "both", "label": "Follow-ups by status", "desc": "Done, overdue and coming up",
     "cfg": {"subject": "followups", "g1": "fstatus", "view": "summary", "chart": "pie", "period": "30"}},
    {"key": "ch_enquiries", "set": "both", "label": "Enquiries by channel", "desc": "New enquiries per channel they came in on",
     "cfg": {"subject": "channels", "g1": "hch", "view": "summary", "chart": "table", "period": "30"}},
    {"key": "ch_opps", "set": "both", "label": "Opportunities by channel", "desc": "Opportunities and won per channel",
     "cfg": {"subject": "channels", "g1": "hch", "m": "n_opp", "view": "summary", "chart": "bar", "period": "90"}},
    {"key": "ch_ai_alone", "set": "both", "label": "AI Agent alone or to your team", "desc": "How much your AI Agent handled alone on each channel",
     "cfg": {"subject": "channels", "g1": "hch", "g2": "hhand", "view": "summary", "chart": "stacked", "period": "30"}},
    {"key": "ch_replies", "set": "both", "label": "Follow-up replies by channel", "desc": "Reply rate to follow-ups per channel",
     "cfg": {"subject": "channels", "f": "hfus|gte|1", "g1": "hch", "view": "summary", "chart": "table", "period": "90"}},
    {"key": "team_activity", "set": "both", "label": "Team activity", "desc": "What each person did",
     "cfg": {"subject": "activity", "g1": "awho", "m": "sum_qty", "view": "summary", "chart": "hbar", "period": "30"}},
    {"key": "ai_usage", "set": "both", "label": "AI Agent usage", "desc": "AI Agent replies per week",
     "cfg": {"subject": "ai", "g1": "udate@week", "view": "summary", "chart": "bar", "period": "90"}},
    {"key": "orders_week", "set": "b2c", "label": "Orders by week", "desc": "Number and value of orders",
     "cfg": {"subject": "orders", "g1": "odate@week", "m": "sum_tot", "view": "summary", "chart": "combo", "period": "90"}},
    {"key": "orders_status", "set": "b2c", "label": "Orders by status", "desc": "Awaiting payment, paid, dispatched, delivered",
     "cfg": {"subject": "orders", "g1": "ost", "view": "summary", "chart": "pie", "period": "90"}},
    {"key": "top_products", "set": "both", "label": "Top products and services", "desc": "Asked for, quoted and won or ordered, per product or service",
     "cfg": {"subject": "products", "g1": "pname", "view": "summary", "chart": "table", "period": "90"}},
    {"key": "discount_codes", "set": "b2c", "label": "Discount codes from chats", "desc": "Given vs used",
     "cfg": {"subject": "discounts", "g1": "dused", "view": "summary", "chart": "donut", "period": "90"}},
    {"key": "cart_recovery", "set": "b2c", "label": "Cart recovery", "desc": "Carts left, reminders shown and clicked",
     "cfg": {"subject": "carts", "g1": "eev", "view": "summary", "chart": "bar", "period": "30"}},
]
READY_BY_KEY = {r["key"]: r for r in RB.READY}


def ready_for(allowed: set, b2b: bool, b2c: bool) -> list:
    """The ready-made reports this business sees: its plan's set plus the shared ones."""
    sets = {"both"} | ({"b2b"} if b2b else set()) | ({"b2c"} if b2c else set())
    return [r for r in RB.READY if r["set"] in sets and r["cfg"]["subject"] in allowed]
