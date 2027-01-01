"""handover_standard.py: the hand-over rules every business has (31 Dec 2026, owner).

Always on: a business can't switch them off, change or delete them (approved mock-up
HEFMCVBjLDEmfn4dPPDetP). They live here, not in the table handoff_rules, so nothing in the
database can turn them off. Old rows with the standard words stay in the table untouched
and are left out wherever rules are read (is_standard).

The same file is in api-key-manager and ai-backend: change both together.
"""
ALWAYS = [
    # key, short words on the page, the rule the AI Agent is given, type
    ("person", "Asks for a person", "The customer asks to speak to a person, or asks for a call", "visitor_initiated"),
    ("phone", "Gives a phone or WhatsApp number",
     "The customer gives their phone or WhatsApp number, except when it is given for a quotation", "visitor_initiated"),
    ("offers", "Asks about offers, discounts, a price match or a special price",
     "The customer asks about promotions, discount codes, special offers, a price match or a special price", "ai_initiated"),
    ("unhappy", "Is unhappy or complains", "The customer is unhappy, frustrated or makes a complaint", "ai_initiated"),
]

_OLD = {
    "visitor asks to speak to a human, agent, or real person",
    "visitor provides their phone number or whatsapp number",
    "visitor asks about promotions, discount codes, or special offers",
    "visitor expresses unhappiness, frustration, or makes a complaint",
    "visitor asks about a price match or price negotiation",      # part of the third rule since step 4
    "the customer asks about promotions, discount codes or special offers", "asks about offers or discounts",
}


def _norm(text) -> str:
    return " ".join(str(text or "").split()).strip(" .").lower()


_STANDARD = _OLD | {_norm(a[2]) for a in ALWAYS} | {_norm(a[1]) for a in ALWAYS}


def is_standard(text) -> bool:
    """True for a stored rule that is one of the four always-on rules in its standard words."""
    return _norm(text) in _STANDARD


def rules(rule_type: str = "") -> list:
    return [a[2] for a in ALWAYS if not rule_type or a[3] == rule_type]
