"""
quote_process.py — the quotation process in the AI Agent's instruction
(18 Dec 2026, user: "build the combined quotation process on DEV";
draft on review page PQtmCncS3P8JLRGhdUdJFY).

One part, "QUOTATION REQUESTS", where blocks 4 (QUOTE REQUESTS, lead_qualify_ai)
and 7 (ADDED FOR THE RFQ AGENT, rfq_note) were:
  - which rules to follow (listed or made-to-order product),
  - one shared line for every quotation request,
  - LISTED PRODUCTS (Image to Quotation): block 4's lines,
  - MADE-TO-ORDER PRODUCTS (RFQ Agent): block 7's lines, word for word except
    "at most two questions in one message" → one question per reply (user 18 Dec).
Each path is added only when it is added today (same gates). After the request
reached the team, the "THIS CUSTOMER'S QUOTATION" text replaces LISTED PRODUCTS,
as it replaced block 4. Block 15 (rfq_note.AFTER_RULES) stays after the reply rules.
"""

MTO_HEADING = "MADE-TO-ORDER PRODUCTS (RFQ Agent)"
SHARED_ASK = "Ask only for what is missing, one short question per reply, in the customer's language."


def _rfq_lines():
    import rfq_note
    lines = [l[2:] for l in rfq_note.GENERAL.strip().split("\n")[1:] if l.startswith("- ")]

    def g(start):
        m = [l for l in lines if l.startswith(start)]
        if len(m) != 1:
            raise ValueError("rfq_note.GENERAL line not found: " + start)
        return m[0]
    return g


def listed_lines(when: str) -> list:
    """Block 4's lines (lead_qualify_ai), word for word; "(board 14, 9 Dec 2026)" taken
    out (a design reference) and the shared line moved to FOR EVERY QUOTATION REQUEST."""
    return [
        "When the customer asks for prices or a quotation for specific products, make sure you know, for each "
        "product, how many they need; then where it must be delivered and by when; and, on website chat, the "
        "email address to send the quotation to (on WhatsApp it can come here).",
        "Always ask when they need it if they haven't said, and never promise a date for the order or its delivery.",
        "Once you have it, tell them their request has gone to the sales team and the quotation will be sent to "
        "them " + when + ".",
        "You may give list prices exactly as listed, but never offer a discount, a final price, a delivery cost or "
        "a delivery date of your own: those come in the quotation from the sales team.",
    ]


def mto_lines() -> list:
    g = _rfq_lines()
    return [
        g("When a customer asks for a made-to-order product"),
        "Ask for the details in the order given.",
        g("Ask for each detail only as the product note says"),
        g("Use what the customer already told you"),
        g("Never ask the same question again"),
        g("If the customer sends a photo or sketch"),
        g("You collect the details yourself"),
        g("Never work out a price for a made-to-order product"),
        g("In the same reply in which you get the last must-have detail"),
        g("When the customer asks the price of a different quantity"),
        g("If the business's own rules say something different"),
    ]


def build(listed: dict, mto_names: list) -> dict:
    """listed = None (no listed-products part) or {"when": ..., "after": ""|text};
    mto_names = the made-to-order product names (empty = no made-to-order part).
    Returns {"text", "listed_text", "mto_text"}: the whole part, and the bits that
    go with blocks 4 and 7 as evidence for the reply check."""
    import rfq_note
    after = (listed or {}).get("after") or ""
    show_listed = bool(listed) and not after
    if not show_listed and not mto_names:
        return {"text": after, "listed_text": after, "mto_text": ""}
    kinds = ("Image to Quotation and made-to-order products" if (listed and mto_names)
             else "made-to-order products" if mto_names else "Image to Quotation")
    out = ["", "", f"QUOTATION REQUESTS ({kinds}; set by PhiXtra):"]
    if mto_names:
        g = _rfq_lines()
        out += ["", "WHICH RULES TO FOLLOW"]
        if show_listed:
            out += ["- For a product in this business's product list, follow LISTED PRODUCTS below.",
                    "- For a product named in \"Made-to-order products of this business\" below, follow "
                    "MADE-TO-ORDER PRODUCTS below.",
                    "- When one request has both, follow each part for its own products, in the same chat."]
        out += ["- " + g("If you are not sure which product")]
    out += ["", "FOR EVERY QUOTATION REQUEST", "- " + SHARED_ASK]
    listed_text = ""
    if show_listed:
        sec = ["", "LISTED PRODUCTS (Image to Quotation)"] + ["- " + l for l in listed_lines(listed["when"])]
        out += sec
        listed_text = "\n".join(sec)
    mto_text = ""
    if mto_names:
        many = len(mto_names) > rfq_note.MAX_PRODUCTS_LISTED
        sec = ["", MTO_HEADING] + ["- " + l for l in mto_lines()]
        sec += ["Made-to-order products of this business" + (" (first 40)" if many else "") + ": "
                + " | ".join(mto_names[:rfq_note.MAX_PRODUCTS_LISTED]) + "."]
        out += sec
        mto_text = "\n".join(sec)
    text = "\n".join(out)
    if after:
        text += after          # after hand-over: in place of LISTED PRODUCTS, as it replaced block 4
        listed_text = after
    return {"text": text, "listed_text": listed_text, "mto_text": mto_text}


def for_chat(tenant_id: int, session_id: str) -> dict:
    """The part for this chat. Never raises (returns empty texts)."""
    empty = {"text": "", "listed_text": "", "mto_text": ""}
    try:
        listed = None
        if not str(session_id).startswith("cw-"):          # as block 4 today
            import lead_qualify_ai
            listed = lead_qualify_ai.quote_state(int(tenant_id), str(session_id))
        names = []
        try:
            import rfq_note
            names = [p["name"] for p in rfq_note._products(int(tenant_id))]
        except Exception as e:
            print("⚠️ quote_process rfq products:", e)
        return build(listed, names)
    except Exception as e:
        print("⚠️ quote_process:", e)
        return empty
