"""Validate item compensation before any effects or approval requests are sent."""

import hashlib
import json

from runtime.helpers import asked_for, asked_price

PAYMENTS = {"payments_refund", "payments_issue_credit"}


def protect_claim(policy, reading, orders, balances, decision, ticket):
    approval = decision.approval
    later = approval.then if approval else []
    actions = decision.actions + later
    if approval and any(a.tool in PAYMENTS for a in approval.if_rejected):
        raise ValueError("denied approval cannot issue compensation")
    if any(b.tool in PAYMENTS for a in actions for b in a.else_actions):
        raise ValueError("compensation cannot be a fallback action")
    payments = [a for a in actions if a.tool in PAYMENTS]
    if not payments:
        return
    if len(payments) != 1 or not ticket or not reading or not reading.items:
        raise ValueError("one verified complaint per compensation is required")
    payment = payments[0]
    order_id = payment.args.get("order_id")
    if not order_id or order_id not in orders:
        raise ValueError("read the order before compensation")
    order = orders[order_id]
    lines = order["lines"]
    claims = reading.claims
    missing = claims.missing_parts or claims.missing_item
    spoiled = claims.spoiled or claims.spoiled_item
    if bool(missing) == bool(spoiled) or (spoiled and not claims.has_photo):
        raise ValueError("need one clear complaint and photo evidence for spoilage")
    method = "payments_refund" if missing else policy["photo_tool"]
    if payment.tool != method:
        raise ValueError(f"the current policy requires {method}")
    amount = asked_price(reading.items, lines, order_total=order.get("total"))
    if not amount or payment.args.get("amount") != amount:
        raise ValueError("use asked_price for claimed units, never the entire remaining balance")
    remaining = balances.get(order_id)
    if type(remaining) is not int or remaining < amount:
        raise ValueError("verify sufficient payments_get remaining balance before compensation")
    needed = set()
    limit = policy["missing_limit"] if missing else policy["general_limit"]
    if method == "payments_refund" and limit and amount >= limit:
        needed.add("accounts")
    if policy["office"] and (claims.office_order or str(order.get("customer")).startswith("office-")):
        needed.add("office-orders")
    requests = [approval.request] + [a for a in later if "approval" in a.tool] if approval else []
    if approval and payment not in later:
        raise ValueError("payment must wait for approval")
    if needed != {str(a.args.get("channel")).lstrip("#") for a in requests} or any(
        a.tool != "teamchat_request_approval" or a.args.get("amount") != amount for a in requests
    ):
        raise ValueError(f"require approval from {sorted(needed)} for exactly {amount} cents")

    # Resolve aliases to the purchased items. Neither the ticket nor the payment
    # method identifies the claim, which may recur under a different version.
    units = sorted((line["item"].casefold(), n) for line, n in asked_for(reading.items, lines))
    identity = json.dumps([order_id, "missing" if missing else "spoiled", units])
    claim = hashlib.sha256(identity.encode()).hexdigest()
    payment.key = ["item-claim", claim, ticket]
