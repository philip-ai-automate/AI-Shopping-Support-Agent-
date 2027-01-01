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
SHARED_ASK = ("Ask only for what is missing, all together as a list on email, one short question per reply on other channels, in "
              "the customer's language. Never ask for something they have already given.")
SHARED_NEED = ("You can't go ahead without the product, the quantity and the delivery place. If the customer doesn't know another "
               "detail, such as the date, record it as not given and go ahead. On chat, ask in this order: product, quantity, "
               "delivery place, where to send it, date. On email, if they answer only part of your message, ask once more for "
               "the rest.")
SHARED_MORE = [
    "Include everything they mention for the quotation, such as a delivery term, currency, document, certificate, sample or "
    "payment term. Answer it if it is in the business's information.",
    "If the customer sends a sketch, a technical drawing or a file you can't read, say politely that you can't work from it "
    "and ask them to type the products and quantities they need.",
]
WHERE_TO_SEND = [
    "If you don't have the customer's email, ask for it as one of the missing details, and say it is for sending the quotation.",
    "If they don't want to give an email: on WhatsApp, carry on, because it can come here. On any other chat, ask once for a "
    "phone or WhatsApp number instead. If they give neither, set needs_handoff to true so the team can agree another way with "
    "them, and don't say the quotation is being prepared.",
]
# Email (1 Jan 2027): we already have the address they write from.
WHERE_TO_SEND_EMAIL = [
    "This is an email conversation: the quotation goes to the address they write from, unless they give another one. Never ask "
    "for their email address, and never ask where to send the quotation.",
]


def _rfq_lines():
    import rfq_note
    lines = [l[2:] for l in rfq_note.GENERAL.strip().split("\n")[1:] if l.startswith("- ")]

    def g(start):
        m = [l for l in lines if l.startswith(start)]
        if len(m) != 1:
            raise ValueError("rfq_note.GENERAL line not found: " + start)
        return m[0]
    return g


def listed_lines() -> list:
    """Block 4's lines (lead_qualify_ai), word for word; "(board 14, 9 Dec 2026)" taken
    out (a design reference) and the shared line moved to FOR EVERY QUOTATION REQUEST."""
    return [
        "When the customer asks for prices or a quotation for specific products, make sure you know, for each "
        "product, which one and any option, and how many they need; then where it must be delivered and by when.",
        "Never promise a date for the order or its delivery.",
        "You may give list prices exactly as listed, but never offer a discount, a final price, a delivery cost or "
        "a delivery date of your own: those come in the quotation from the sales team.",
    ]


def mto_lines() -> list:
    g = _rfq_lines()
    return [
        g("When a customer asks for a made-to-order product"),
        g("Ask for the details in the order given"),
        g("Ask for each detail only as the product note says"),
        g("Use what the customer already told you"),
        g("Never ask the same question again"),
        g("If the customer sends a photo"),
        g("You collect the details yourself"),
        g("Never work out a price for a made-to-order product"),
        g("In the same reply in which you get the last must-have detail"),
        g("When the customer asks the price of a different quantity"),
        g("If the business's own rules say something different"),
    ]


def ready_line(when: str) -> str:
    """What the buyer is told (26 Dec 2026): the true time from the business's approval time
    and working hours (quote_time.py). Staff approve every quotation."""
    return ("Once you have what you need, tell them, in their language, that you are preparing "
            "their quotation" + (f" and they'll have it {when}. Say this time exactly as it is written here; never "
                                 "give another time, never say it has been sent" if when else ""
                                 ) + ". This is not a hand-over: keep needs_handoff false.")


def build(listed: dict, mto_names: list, when: str = "", email: bool = False) -> dict:
    """listed = None (no listed-products part) or {"after": ""|text}; when = "within an hour";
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
    out += ["", "FOR EVERY QUOTATION REQUEST", "- " + SHARED_ASK, "- " + SHARED_NEED, "- " + ready_line(when)]
    out += ["- " + l for l in SHARED_MORE]
    out += ["", "WHERE TO SEND IT"] + ["- " + l for l in (WHERE_TO_SEND_EMAIL if email else WHERE_TO_SEND)]
    listed_text = ""
    if show_listed:
        sec = ["", "LISTED PRODUCTS (Image to Quotation)"] + ["- " + l for l in listed_lines()]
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


# Something they want quoted has no price (26 Dec 2026, user): never made up, never a hand-over. PhiXtra asks the
# business by itself (quote_questions.py) and the whole quotation waits. Goes last, after the reply rules.
NO_PRICE = """

QUOTATION REQUESTS WITH SOMETHING THAT HAS NO PRICE (set by PhiXtra; for these it overrides every rule above):
- This is when the customer wants a quotation, or wants to order, and one of the things they want has "Price: on request" or no price, or isn't on the list but could fit what this business does (an extra such as a logo counts too).
- Never give or guess a price for it, never refuse it, and don't hand over because of it: keep needs_handoff false.
- First ask for what is still missing for the quotation as usual, in the same way as above.
- When nothing else is missing, tell the customer, in their own language: that you have the other things they asked for (only if there are any), that you need to verify <that thing> with the team first, and ask them to give you a little time. Say you will come back to them.
- In that case never say the quotation is being prepared and give no time for it.
- Say this once. If the customer writes again before the answer is there, answer what they ask and say you are still verifying it. If they say it is urgent, or ask about it a second time, set needs_handoff to true so the team is reminded."""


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
        import quote_time
        import ask_email
        email = ask_email._skip(str(session_id)) and not str(session_id).startswith("cw-")
        return build(listed, names, quote_time.when(int(tenant_id)), email=email)
    except Exception as e:
        print("⚠️ quote_process:", e)
        return empty
