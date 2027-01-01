"""customer_identity.py: what the AI Agent may say about a customer's account (31 Dec 2026, instruction rewrite)

List prices only, for everyone. A special or account price is the business's to give, so it is handed over.
The one exception is a logged-in Shopify trade customer: Shopify signs who they are, and they see their own
Shopify prices (chat_visitor.py). A name, email or number that someone types never counts.
"""

LINE = ("\n\nTHIS CUSTOMER'S ACCOUNT: Don't share account prices, orders or account details, and don't say that "
        "an account exists. Give list prices and carry on with their request. If they ask for a special price, set "
        "needs_handoff to true. If they ask about an existing order, ask for the order number if it is missing and set "
        "needs_handoff to true.")


def line(tenant_id: int, visitor: dict = None) -> str:
    if visitor:
        import chat_visitor
        if chat_visitor.shopify_trade(int(tenant_id), chat_visitor.clean(visitor)):
            return ""
    return LINE
