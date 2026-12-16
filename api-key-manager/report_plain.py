"""Plain words for reports (19 Nov 2026, approved mock-up EPpwZTeFt5iccD8SH155P1 screens 8–10).

The engine (report_builder.py) speaks in subjects, measures, groupings and
filters. People don't. This layer turns those into:
  * the "Create a report" wizard: What to count · Which … · Split it by · Time · Show it as
  * the sentence on a report, where each underlined part opens its choices:
      Show [the total quote value of] [won quotes], split by [team member], for [this quarter], [compared with the period before].
Nothing here reads data; it only describes settings.
"""
import report_builder as RB

# ── "Which …?" quick picks: (key, button label, words in the sentence, filters) ──
WHICH = {
    "quotes": [("all", "All quotes", "all quotes", []), ("won", "Won", "won quotes", ["qstatus|is|won"]),
               ("lost", "Lost", "lost quotes", ["qstatus|is|lost"]),
               ("waiting", "Waiting for an answer", "quotes waiting for an answer", ["qstatus|is|quote_sent"]),
               ("toquote", "Not quoted yet", "requests not quoted yet", ["qstatus|is|to_quote"])],
    "deals": [("all", "All opportunities", "all opportunities", []), ("won", "Won", "won opportunities", ["outcome|is|won"]),
              ("lost", "Lost", "lost opportunities", ["outcome|is|lost"]), ("open", "Still open", "open opportunities", ["outcome|is|open_deal"]),
              ("closed", "Won or lost", "won, lost and dropped opportunities", ["outcome|not|open_deal"])],
    "leads": [("all", "All enquiries", "all enquiries", []), ("deal", "Became an opportunity", "enquiries that became an opportunity", ["isdeal|is|Deal"]),
              ("notdeal", "Not an opportunity yet", "enquiries not an opportunity yet", ["isdeal|is|Lead"]),
              ("notafit", "Not a fit", "enquiries marked Not a fit", ["outcome|is|not_a_fit"]),
              ("open", "Still open", "open leads", ["outcome|is|open_lead"])],
    "contacts": [("all", "All contacts", "all contacts", []), ("customer", "Customers", "customers", ["cstatus|is|customer"]),
                 ("lead", "Leads", "contacts who are leads", ["cstatus|is|lead"]), ("prospect", "Prospects", "prospects", ["cstatus|is|prospect"])],
    "conversations": [("all", "All conversations", "all conversations", []),
                      ("waiting", "Waiting for our reply", "conversations waiting for our reply", ["vwait|is|true"]),
                      ("handed", "Handed to staff", "conversations handed to staff", ["vhanded|is|true"]),
                      ("ai", "AI Agent only", "conversations the AI Agent handled alone", ["vai|is|true"])],
    "calls": [("all", "All calls", "all calls", []), ("answered", "Answered", "answered calls", ["kres|is|answered"]),
              ("noanswer", "No answer", "calls with no answer", ["kres|is|no_answer"]),
              ("whatsapp", "WhatsApp calls", "WhatsApp calls", ["ktype|is|whatsapp"])],
    "campaigns": [("all", "All messages", "all campaign messages", []), ("replied", "Replied", "campaign messages that got a reply", ["mreplied|is|true"]),
                  ("email", "Email", "email campaign messages", ["mch|is|email"]), ("wa", "WhatsApp", "WhatsApp campaign messages", ["mch|is|whatsapp"])],
    "sequences": [("all", "Everyone", "everyone in email sequences", []), ("active", "Still active", "people still in a sequence", ["sst|is|active"]),
                  ("finished", "Finished", "people who finished a sequence", ["sst|is|finished"]),
                  ("stopped", "Stopped", "people who were stopped", ["sst|is|stopped"])],
    "followups": [("all", "All follow-ups", "all follow-ups", []),
                  ("ai", "Written by your AI Agent", "follow-ups your AI Agent wrote", ["fby|is|ai"]),
                  ("team", "Set by your team", "follow-up dates your team set", ["fby|is|team"]),
                  ("sent", "Sent", "follow-ups sent", ["fstatus|is|sent"]),
                  ("waiting", "Waiting for approval", "follow-ups waiting for approval", ["fstatus|is|waiting"]),
                  ("overdue", "Overdue", "overdue follow-ups", ["fstatus|is|overdue"]),
                  ("done", "Done", "follow-ups done", ["fstatus|is|done"]), ("upcoming", "Coming up", "follow-ups coming up", ["fstatus|is|upcoming"])],
    "channels": [("all", "Everything", "everything", []),
                 ("opp", "Became an opportunity", "customers who became an opportunity", ["hopp|is|true"]),
                 ("won", "Won", "won customers", ["hwon|is|true"])],
    "activity": [("all", "Everything", "every team action", []), ("manual", "Done by hand", "actions done by hand", ["aauto|is|false"])],
    "ai": [("all", "All replies", "AI Agent replies", [])],
    "orders": [("all", "All orders", "all orders", []), ("paid", "Paid", "paid orders", ["opaidon|set|"]),
               ("awaiting", "Awaiting payment", "orders awaiting payment", ["ost|is|PAYMENT_PENDING"]),
               ("delivered", "Delivered", "delivered orders", ["ost|is|DELIVERED"])],
    "products": [("all", "Everything", "products and services", []),
                 ("quoted", "On a quote", "products and services on a quote", ["pquoted|is|true"]),
                 ("won", "Won or ordered", "products and services won or ordered", ["pwon|is|true"])],
    "discounts": [("all", "All codes", "discount codes given", []), ("used", "Used", "codes used in an order", ["dused|is|true"]),
                  ("unused", "Not used", "codes not used", ["dused|is|false"])],
    "carts": [("all", "Everything", "cart events", []), ("shown", "Reminder shown", "reminders shown", ["eev|is|recovery_popup_shown"])],
}

# ── "Split it by" choices: (grouping, label, help) ──────────────────────────
SPLITS = {
    "quotes": [("qassigned", "Team member", "Who it's assigned to"), ("requested@month", "Month", "See the trend"),
               ("qstatus", "Status", "Won, lost, waiting"), ("qchannel", "Where it came from", "Email, WhatsApp, website chat…"),
               ("bcompany", "Customer company", "Your biggest customers"), ("bcountry", "Customer country", "Where they are"),
               ("ivst", "Invoice status", "Paid, awaiting payment, overdue")],
    "deals": [("assigned", "Team member", "The person it belongs to"), ("becamedeal@month", "Month", "See the trend"),
              ("stage", "Stage", "Where opportunities sit"), ("outcome", "Outcome", "Won, lost, open"),
              ("source", "Where the lead came from", "WhatsApp, imported list…"), ("reason", "Reason lost", "Why opportunities were lost")],
    "leads": [("source", "Where they came from", "WhatsApp, Instagram, imported…"), ("created@month", "Month", "See the trend"),
              ("assigned", "Team member", "Who it's assigned to"), ("channel", "First contacted by", "Email, phone, WhatsApp"),
              ("country", "Country", "Where they are"), ("isdeal", "Lead or opportunity", "How many became opportunities")],
    "contacts": [("cstatus", "Contact status", "Lead, prospect, customer"), ("csource", "How they were added", "WhatsApp, by hand, import"),
                 ("ccountry", "Country", "Where they are"), ("coname", "Company", "Contacts per company"),
                 ("cadded@month", "Month added", "See the trend"), ("caddedby", "Added by", "Who added them")],
    "conversations": [("vch", "Channel", "WhatsApp, website chat, Facebook"), ("vstart@week", "Week", "See the trend"),
                      ("vhanded", "Handed to staff", "Yes or no"), ("vwait", "Waiting for our reply", "Yes or no")],
    "calls": [("kwho", "Team member", "Who made or took the call"), ("kres", "Result", "Answered, no answer, busy…"),
              ("ktype", "Type", "Logged or WhatsApp call"), ("kdate@week", "Week", "See the trend")],
    "campaigns": [("mcamp", "Campaign", "Each campaign"), ("mch", "Channel", "Email or WhatsApp"), ("mst", "Status", "Delivered, read, replied…"),
                  ("msent@week", "Week", "See the trend")],
    "sequences": [("sseq", "Sequence", "Each sequence"), ("sst", "Status", "Active, finished, stopped")],
    "followups": [("fstep", "Step", "Lead, Quote sent, Due again"), ("fstatus", "Status", "Sent, waiting, done, overdue"),
                  ("fby", "Written by", "Your AI Agent or your team"), ("fassigned", "Team member", "The person it belongs to"),
                  ("ftier", "Hot, Warm or Cold", "How keen the customer is"), ("fnext", "What happened next", "Won, moved on, no change"),
                  ("fdue@week", "Week due", "See the workload"), ("fchannel", "Channel", "Email, WhatsApp, call")],
    "channels": [("hch", "Channel", "Website chat, WhatsApp, Messenger, Instagram, email"), ("hcreated@month", "Month", "See the trend"),
                 ("hassigned", "Team member", "The person it belongs to"), ("hhand", "Handed to your team", "AI Agent alone or not")],
    "activity": [("awho", "Team member", "Who did it"), ("aact", "Action", "Calls, messages, stage moves…"), ("adate@week", "Week", "See the trend")],
    "ai": [("udate@week", "Week", "See the trend"), ("usite", "Website", "Each website"), ("uplan", "Plan", "Paid or trial")],
    "orders": [("ost", "Status", "Paid, dispatched, delivered…"), ("odate@week", "Week", "See the trend"), ("opay", "Payment method", "How they paid")],
    "products": [("pname", "Product or service", "Each product or service"), ("psrc", "Where it came from", "Enquiry, quote request, online order"),
                 ("pdate@month", "Month", "See the trend")],
    "discounts": [("dused", "Used or not", "Did customers use them"), ("dkind", "Kind", "Percent, amount, free delivery"),
                  ("dby", "Given by", "AI Agent or a person"), ("ddate@month", "Month", "See the trend")],
    "carts": [("eev", "What happened", "Added to cart, tried to leave…"), ("edate@week", "Week", "See the trend")],
}

# ── The ready-made reports as plain questions (wizard step 1) ───────────────
QUESTIONS = {
    "quotes_wonlost": "Won, lost or still waiting?", "quotes_by_member": "Who wins the most quotes?",
    "quotes_waiting": "Which quotes are still waiting for an answer?", "quote_revenue": "How much have won quotes been paid?",
    "overdue_invoices": "Which invoices are overdue?", "quotes_pivot": "Quote value per person, month by month",
    "deal_funnel": "How many opportunities sit at each step?", "where_enquiries": "Where do our enquiries come from?",
    "not_a_fit": "Why are enquiries not a fit?", "missed_replies": "Which chats are waiting for our reply?",
    "handovers": "How often does the AI Agent hand over to staff?", "first_reply": "How fast do we first reply?",
    "calls": "How many calls get answered?", "campaigns": "Which campaigns got replies?", "sequences": "Who finished our email sequences?",
    "followups": "Are follow-ups done on time?", "team_activity": "What did each team member do?", "ai_usage": "How much did the AI Agent answer?",
    "orders_week": "How many orders do we get each week?", "orders_status": "Where are our orders up to?",
    "top_products": "Which products and services are asked for most?", "discount_codes": "Do customers use the discount codes you give?",
    "cart_recovery": "What happens to carts left behind?",
    "new_wa_customers": "How many new customers message us on WhatsApp?",
    "new_leads": "How many new leads did we get?", "lead_tiers": "How many leads are hot, warm or cold?",
    "deals_quiet": "Which opportunities have gone quiet?", "stage_days": "How long do opportunities sit in each step?",
    "open_deals_member": "Who has the most open opportunities?", "deals_wonlost": "How many opportunities did we win or lose?",
    "new_contacts": "How many new contacts did we add?",
    # 10 Dec 2026 follow-up reports
    "fu_replies": "Do customers reply to follow-ups?", "fu_step_replies": "Which step gets the most replies?",
    "fu_tier_replies": "Hot, Warm or Cold: who replies?", "fu_people": "What does each person approve, edit or reject?",
    "fu_moves": "What did your AI Agent move by itself?", "fu_waiting": "What is waiting to be approved?",
    "followups": "Which follow-ups are overdue?",
    "ch_enquiries": "Which channel brings the most enquiries?", "ch_opps": "Which channel brings the most opportunities?",
    "ch_ai_alone": "Where does your AI Agent handle most on its own?",
    "ch_replies": "Which channel's customers reply to follow-ups?",
}

# "What is it about?" (10 Dec 2026, approved mock-up 4ekZuV5JynEDrZmkxoC9bp): grouped cards.
SUBJECT_GROUPS = [
    ("Customers", "#1B64BE", "#EAF2FC", ["leads", "deals", "contacts"]),
    ("Quotes and follow-up", "#00796B", "#E6F4F1", ["quotes", "followups", "calls"]),
    ("Channels and conversations", "#5B3FD0", "#F0ECFC", ["channels", "conversations", "ai"]),
    ("Products, services and orders", "#8A5300", "#FBF1E3", ["products", "orders", "discounts", "carts"]),
    ("Your team", "#475467", "#EEF1F5", ["activity", "campaigns", "sequences"]),
]
SUBJECT_CARD = {
    "leads": ("list", "New enquiries, where they came from, Hot, Warm or Cold"),
    "deals": ("trend", "Open, won and lost, by step and person"),
    "contacts": ("person", "Everyone you have a record for"),
    "quotes": ("doc", "Sent, accepted, waiting for an answer, value"),
    "followups": ("clock", "Written by your AI Agent or set by your team, approved, replied"),
    "calls": ("phone", "Logged and WhatsApp calls, answered or not"),
    "channels": ("chan", "Website chat, WhatsApp, Messenger, Instagram and email side by side"),
    "conversations": ("chat", "Chats and emails on every channel"),
    "ai": ("bot", "What your AI Agent answered and handled alone"),
    "products": ("box", "Which products and services are asked for, quoted and ordered most"),
    "orders": ("bag", "Online orders: paid, dispatched, delivered"),
    "discounts": ("tag", "Codes used and what they were worth"),
    "carts": ("bag", "Carts left on your website and reminders shown"),
    "activity": ("team", "Calls, messages and step changes by each person"),
    "campaigns": ("chat", "Campaign messages sent, read and replied"),
    "sequences": ("doc", "Who is in which email sequence"),
}

# Reports home: the ready-made questions in topic tabs (approved mock-up screen 11)
TOPICS = [("sales", "Sales & quotes", ["quotes_by_member", "quotes_wonlost", "quotes_waiting", "quote_revenue",
                                        "overdue_invoices", "quotes_pivot"]),
          ("crm", "Leads & CRM", ["new_leads", "lead_tiers", "deal_funnel", "deals_quiet", "stage_days",
                                  "open_deals_member", "deals_wonlost", "new_contacts"]),
          ("followups", "Follow-ups", ["fu_replies", "fu_step_replies", "fu_tier_replies", "fu_people", "fu_moves",
                                       "fu_waiting", "followups"]),
          ("chats", "Enquiries & chats", ["where_enquiries", "missed_replies", "new_wa_customers", "handovers",
                                          "first_reply", "not_a_fit"]),
          ("channels", "Channels", ["ch_enquiries", "ch_opps", "ch_ai_alone", "ch_replies"]),
          ("team", "Team", ["team_activity", "calls"]),
          ("marketing", "Marketing", ["campaigns", "sequences", "ai_usage"]),
          ("shop", "Products, services and orders", ["top_products", "orders_week", "orders_status", "discount_codes", "cart_recovery"])]
CHART_ICON = {"bar": "▮▮", "hbar": "▬", "stacked": "▮▮", "line": "⟋", "area": "⟋", "combo": "▮⟋", "pie": "◔",
              "donut": "◔", "funnel": "▤", "number": "#", "heatmap": "▦", "pivot": "⊞", "table": "☰", "auto": "▮▮"}
CHART_WORD = {"bar": "Bar", "hbar": "Bar", "stacked": "Stacked bar", "line": "Line", "area": "Area", "combo": "Bar + line",
              "pie": "Pie", "donut": "Donut", "funnel": "Funnel", "number": "One number", "heatmap": "Heatmap",
              "pivot": "Pivot table", "table": "List", "auto": "Chart"}


def plain_sentence(cfg, tenant_id=None) -> str:
    """The report's sentence as plain text (Reports home list)."""
    subj = RB.SUBJECTS[cfg["subject"]]
    m = RB.measure_of(cfg)
    which, rest = which_of(cfg, tenant_id)
    s = measure_words(cfg["subject"], m) + " " + which[2]
    s = s[0].upper() + s[1:]
    if cfg["g1"]:
        s += ", split by " + split_words(cfg, cfg["g1"]) + (" and " + split_words(cfg, cfg["g2"]) if cfg["g2"] else "")
    s += ", " + period_words(cfg)
    if cfg.get("cmp") and cfg["period"] != "all":
        s += ", " + dict(COMPARE_WORDS)[cfg["cmp"]]
    if rest:
        s += f" ({len(rest)} condition{'s' if len(rest) > 1 else ''})"
    return s

PERIOD_WORDS = {"today": "today", "yesterday": "yesterday", "this_week": "this week", "last_week": "last week",
                "this_month": "this month", "last_month": "last month", "this_quarter": "this quarter",
                "last_quarter": "last quarter", "this_year": "this year", "last_year": "last year", "7": "the last 7 days",
                "30": "the last 30 days", "90": "the last 90 days", "all": "all time", "custom": "dates you pick"}
COMPARE_WORDS = [("prev", "compared with the period before"), ("year", "compared with the same time last year"),
                 ("", "with no comparison")]


def _noun(subj_key):
    return RB.SUBJECTS[subj_key]["noun"]


def measure_card(subj_key, m):
    """(label, help) for a What-to-count card."""
    key, label, sql, f = m
    if key == "count":
        return f"Number of {_noun(subj_key)}", "How many"
    if label.startswith("Sum of "):
        return "Total " + label[7:].lower(), "Adds them up"
    if label.startswith("Average "):
        return label[0] + label[1:].lower(), "The typical size"
    return label, ""


def measure_words(subj_key, m):
    """Words in the sentence before the 'which' part, e.g. 'the total quote value of'."""
    key, label, sql, f = m
    if key == "count":
        return "the number of"
    if label.startswith("Sum of "):
        return "the total " + label[7:].lower() + " of"
    if label.startswith("Average days"):
        return "the " + label.lower() + " for"
    if label.startswith("Average "):
        return "the average " + label[8:].lower() + " of"
    return "the " + label.lower() + " for"


# The business's own names for Won / Lost / Dropped / Not a Fit (CRM › Pipeline
# Settings › Stage names) are used in the quick picks and sentences (8 Dec 2026).
_OUTCOME_KEYS = ("won", "lost", "dropped", "not_a_fit")
_DEFAULT_OUTCOME = {"won": "Won", "lost": "Lost", "dropped": "Dropped", "not_a_fit": "Not a Fit"}


def own_outcomes(tenant_id) -> dict:
    """{outcome: name} for the outcomes this business has renamed (others left out)."""
    if not tenant_id:
        return {}
    try:
        import merchant_pipeline as _mp
        labels = _mp.get_effective_stage_labels(tenant_id)
    except Exception:
        return {}
    return {k: labels[k] for k in _OUTCOME_KEYS
            if (labels.get(k) or "").strip() and labels[k].strip() != _DEFAULT_OUTCOME[k]}


def which_options(subject, tenant_id=None) -> list:
    """WHICH[subject] with renamed outcomes in the button label and the sentence words."""
    opts = WHICH.get(subject, [])
    own = own_outcomes(tenant_id) if subject in ("deals", "leads") else {}
    if not own:
        return opts
    name = lambda k: own.get(k) or _DEFAULT_OUTCOME[k]
    noun = "opportunities" if subject == "deals" else "enquiries"
    out = []
    for o in opts:
        key = o[0]
        if key in ("won", "lost") and key in own:
            o = (key, own[key], f"{noun} marked {own[key]}", o[3])
        elif key == "notafit" and "not_a_fit" in own:
            o = (key, own["not_a_fit"], f"{noun} marked {own['not_a_fit']}", o[3])
        elif key == "closed" and subject == "deals" and own.keys() & {"won", "lost", "dropped"}:
            o = (key, f"{name('won')} or {name('lost')}",
                 f"opportunities marked {name('won')}, {name('lost')} or {name('dropped')}", o[3])
        out.append(o)
    return out


def which_of(cfg, tenant_id=None):
    """(which option, the other filters) — the quick pick the report's filters match."""
    opts = which_options(cfg["subject"], tenant_id)
    raw = [f"{f['key']}|{f['op']}|{f['val']}" for f in cfg["f"]]
    best = None
    for o in opts:
        if all(x in raw for x in o[3]) and (best is None or len(o[3]) > len(best[3])):
            best = o
    if best is None:
        best = ("all", "All", "all " + _noun(cfg["subject"]), [])
    rest = [f for f in cfg["f"] if f"{f['key']}|{f['op']}|{f['val']}" not in best[3]]
    return best, rest


def split_words(cfg, g):
    if not g:
        return "nothing"
    S = RB.SUBJECTS[cfg["subject"]]
    for k, label, _h in SPLITS.get(cfg["subject"], []):
        if k == g:
            return label.lower()
    col, _, bucket = g.partition("@")
    lab = S["columns"][col]["label"].lower()
    return (bucket + " (" + lab + ")") if bucket else lab


def period_words(cfg):
    if cfg["period"] == "custom" and cfg["date_from"]:
        return cfg["date_from"].strftime("%d %b %Y") + " to " + cfg["date_to"].strftime("%d %b %Y")
    rp = RB.roll_parts(cfg["period"])
    if rp:
        n, u = rp
        return f"the last {n} {RB.ROLL_UNIT[u][0 if n == 1 else 1]}"
    return PERIOD_WORDS.get(cfg["period"], cfg["period_label"].lower())


def split_choices(subj_key):
    """All groupings for 'And also split by' / more choices: [(value, label)]."""
    S = RB.SUBJECTS[subj_key]
    out = []
    for gname, cols in S["groups"]:
        for c in cols:
            if not c["group"]:
                continue
            if c["fmt"] == "date":
                for b, bl in RB.DATE_BUCKETS:
                    out.append((c["key"] + "@" + b, c["label"] + " " + bl))
            else:
                out.append((c["key"], c["label"]))
    return out


def wizard_spec(allowed: set, ctx, counts=None) -> dict:
    """Everything the wizard needs, per subject this business may use."""
    subjects = []
    group_of = {k: (g, c, t) for g, c, t, ks in SUBJECT_GROUPS for k in ks}
    for k in RB.SUBJECT_ORDER:
        if k not in allowed:
            continue
        S = RB.SUBJECTS[k]
        splits = [s for s in SPLITS.get(k, []) if RB._group_ok(S, s[0])]
        subjects.append({
            "key": k, "label": S["label"], "noun": S["noun"], "hint": S["hint"],
            "group": group_of.get(k, ("Your team", "#475467", "#EEF1F5"))[0],
            "icon": SUBJECT_CARD.get(k, ("list", ""))[0], "desc": SUBJECT_CARD.get(k, ("", S["hint"]))[1] or S["hint"],
            "count": (counts or {}).get(k),
            "measures": [{"key": m[0], "label": measure_card(k, m)[0], "help": measure_card(k, m)[1],
                          "words": measure_words(k, m), "additive": m[0] == "count" or m[0].startswith("sum")}
                         for m in S["measures"]],
            "which": [{"key": w[0], "label": w[1], "words": w[2], "f": w[3]}
                      for w in which_options(k, (ctx or {}).get("tenant_id"))],
            "splits": [{"key": s[0], "label": s[1], "help": s[2], "date": "@" in s[0]} for s in splits],
            "more_splits": [{"key": v, "label": l} for v, l in split_choices(k)],
            "dates": [{"key": d[0], "label": d[1]} for d in S["dates"]], "date_default": S["date_default"],
            "fields": [{"key": c["key"], "label": c["label"], "group": g, "type": c["filter"],
                        "options": RB.choice_options(k, c["key"], ctx) if c["filter"] == "choice" else []}
                       for g, cols in S["groups"] for c in cols if c["filter"]],
            "questions": [],
            "columns": [{"key": c["key"], "label": c["label"], "group": g} for g, cols in S["groups"] for c in cols],
            "default_cols": list(S["default_cols"]),
        })
    by = {s["key"]: s for s in subjects}
    for r in RB.READY:
        s = by.get(r["cfg"]["subject"])
        if s:
            s["questions"].append({"key": r["key"], "q": QUESTIONS.get(r["key"], r["label"]), "how": r["desc"],
                                   "label": r["label"], "cfg": r["cfg"]})
    order = {k: i for i, (_, _, _, ks) in enumerate(SUBJECT_GROUPS) for k in ks}
    pos = {k: j for _, _, _, ks in SUBJECT_GROUPS for j, k in enumerate(ks)}
    subjects.sort(key=lambda x: (order.get(x["key"], 9), pos.get(x["key"], 9)))
    groups = [{"name": g, "c": c, "t": t} for g, c, t, ks in SUBJECT_GROUPS if any(x["group"] == g for x in subjects)]
    return {"subjects": subjects, "groups": groups, "periods": [{"key": k, "label": PERIOD_WORDS[k].capitalize()} for k, l in RB.PERIODS if k != "custom"],
            "picker": RB.picker_presets(),
            "period_words": PERIOD_WORDS, "charts": [{"key": k, "label": l} for k, l in RB.CHARTS], "ops": RB.FILTER_OPS}
