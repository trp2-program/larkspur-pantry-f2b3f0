import re

from runtime.contract import Action, Approval, Decision
from runtime.helpers import (
    asked_price,
    days_between,
    find,
    first_found,
    moment,
    next_weekly,
    usd,
    week_of,
)
from runtime.world import WorldError

DELIVERY_DAYS = {"tue", "thu", "sat"}
APPROVAL_LIMIT = 30000


def customer_text(event, read):
    if event.get("kind") != "ticket.created":
        return None
    try:
        ticket = read("helpdesk_get_ticket", ticket_id=event["payload"]["ticket_id"])
    except WorldError:
        return None
    return ticket.get("text")


def fetch(event, reading, read):
    facts = {}
    if event.get("kind") == "schedule.packing_report":
        facts["cutoffs"] = _cutoffs(read)
        return facts
    if event.get("kind") != "ticket.created":
        return facts

    ticket_id = event["payload"]["ticket_id"]
    try:
        ticket = read("helpdesk_get_ticket", ticket_id=ticket_id)
    except WorldError:
        return facts
    facts["ticket"] = ticket

    order_id = event["payload"].get("order_id") or ticket.get("ticket", {}).get("order_id") or ""
    order = None
    if order_id:
        try:
            order = read("orders_get", order_id=order_id)
        except WorldError:
            order = None
    facts["order"] = order

    subscription = None
    if order is not None:
        found = first_found(
            read,
            "orders_get_subscription",
            "subscription_id",
            find("subscription_id", ticket, order),
            ticket.get("ticket", {}).get("customer"),
            order.get("order", {}).get("id"),
            order_id,
        )
        subscription = found
    facts["subscription"] = subscription
    facts["subscription_id"] = (subscription or {}).get("subscription_id")

    payments = None
    if order is not None:
        try:
            payments = read("payments_get", order_id=order.get("order", {}).get("id") or order_id)
        except WorldError:
            payments = None
    facts["payments"] = payments

    facts["cutoffs"] = _cutoffs(read)

    duplicates = []
    try:
        if order_id:
            duplicates += list(read("helpdesk_search", query=order_id).get("ticket_ids") or [])
        customer = ticket.get("ticket", {}).get("customer")
        if customer:
            duplicates += list(read("helpdesk_search", query=customer).get("ticket_ids") or [])
    except WorldError:
        pass
    facts["duplicate_ids"] = [t for t in dict.fromkeys(duplicates) if t and t != ticket_id]
    return facts


def _cutoffs(read):
    try:
        return read("kitchen_get_cutoffs")
    except WorldError:
        return {
            "cutoffs": {"tue": "sun 18:00", "thu": "tue 18:00", "sat": "thu 18:00"},
            "tz": "Europe/Dublin",
        }


def _reply(ticket_id, text):
    return Action(
        tool="helpdesk_reply",
        args={"ticket_id": ticket_id, "text": text},
        key=["reply", ticket_id],
    )


def _status(ticket_id, status):
    return Action(
        tool="helpdesk_set_status",
        args={"ticket_id": ticket_id, "status": status},
        key=["status", ticket_id, status],
    )


def _merge(duplicate_id, into_id):
    return Action(
        tool="helpdesk_merge",
        args={"ticket_id": duplicate_id, "into_ticket_id": into_id},
        key=["merge", duplicate_id, into_id],
    )


def _to_person(ticket_id, why, rules):
    label = ", ".join(rules) if rules else "R15"
    return Decision(
        actions=[
            _reply(
                ticket_id,
                "We're passing this to a colleague who will be in touch. "
                f"({label})\nThe Larkspur Pantry team",
            ),
            _status(ticket_id, "pending"),
        ],
        summary=why,
        clauses=list(rules),
    )


def _delivery_date(created_at, day, tz):
    m = moment(created_at, tz)
    target = {"tue": 1, "thu": 3, "sat": 5}[day]
    delta = (target - m.weekday()) % 7
    return m + timedelta(days=delta)


def _change_timing(created_at, day, cutoffs, tz):
    """Return (on_time: bool, delivery_local). R2, R8, R9."""
    if day not in DELIVERY_DAYS:
        return False, None
    delivery = _delivery_date(created_at, day, tz)
    created = moment(created_at, tz)
    hours_before = (delivery - created).total_seconds() / 3600.0
    at_least_48 = hours_before >= 48
    slot = (
        (cutoffs.get("cutoffs") or {}).get(day)
        or {"tue": "sun 18:00", "thu": "tue 18:00", "sat": "thu 18:00"}[day]
    )
    cutoff = next_weekly(slot, tz, delivery - timedelta(days=7))
    if cutoff < delivery:
        cutoff = next_weekly(slot, tz, cutoff)
    before_cutoff = created < cutoff
    return (at_least_48 and before_cutoff), delivery


def _amount(reading, order):
    lines = order.get("lines") or []
    return asked_price(reading.items, lines, order_total=order.get("total"))


def _euros(cents):
    return f"€{cents / 100:,.2f}"


def _office(customer):
    return bool(customer) and str(customer).startswith("office-")


def decide(event, facts, reading):
    if event.get("kind") == "schedule.packing_report":
        return _packing_report(event, facts)
    if reading is None:
        ticket_id = event["payload"]["ticket_id"]
        return _to_person(ticket_id, "The message could not be read.", [])

    ticket = facts.get("ticket")
    order = facts.get("order")
    if not ticket:
        return _to_person(event["payload"]["ticket_id"], "The ticket could not be read.", [])

    ticket_id = ticket.get("ticket", {}).get("id") or event["payload"]["ticket_id"]
    if ticket.get("merged_into"):
        return Decision(actions=[], summary="Ticket already merged; no action.", clauses=["R7"])

    actions = []
    for dup in facts.get("duplicate_ids", []):
        actions.append(_merge(dup, ticket_id))

    order_rec = (order or {}).get("order") if order else None
    order_id = (order_rec or {}).get("id") or ""
    customer_writer = ticket.get("ticket", {}).get("customer")
    customer_order = (order_rec or {}).get("customer")
    office = _office(customer_order) or _office(customer_writer)

    refund_claim = (
        reading.claims.missing_item
        or reading.claims.missing_parts
        or reading.claims.defective
        or reading.claims.wrong_item
        or reading.claims.spoiled_item
        or reading.claims.spoiled
    )

    swap_intent = reading.intent == "swap_meal"
    change_intent = reading.intent in (
        "skip",
        "pause",
        "cancel",
        "change_address",
        "swap_meal",
    )

    # --- swap with allergen (R5, R6) ---
    if swap_intent and _allergen_conflict(facts, reading):
        msg = (
            "Thanks for reaching out — we can't make that swap because the meal contains "
            "an allergen listed on your account. "
            f"({_rules('R5', 'R6')})\nThe Larkspur Pantry team"
        )
        return Decision(
            actions=[*actions, _reply(ticket_id, msg), _status(ticket_id, "solved")],
            summary="Swap refused: would introduce a declared allergen.",
            clauses=["R5", "R6", "R15"],
        )
    if change_intent and not refund_claim:
        return _handle_change(
            actions, ticket, facts, reading, ticket_id, order_rec, order_id, customer_writer, office
        )

    # --- refunds / credits need the item and amount ---
    if order_rec is None or not order_rec.get("lines"):
        return _to_person(ticket_id, "Could not find the order and its lines.", ["R3"])

    if not reading.items:
        msg = (
            "Thanks for flagging this — could you tell us which meal it was so we can help? "
            f"({_rules('R3')})\nThe Larkspur Pantry team"
        )
        return Decision(
            actions=[*actions, _reply(ticket_id, msg), _status(ticket_id, "pending")],
            summary="Asked which item.",
            clauses=["R3", "R15"],
        )

    amount = _amount(reading, order_rec)
    if amount is None or amount <= 0:
        msg = (
            "Thanks for flagging this — could you tell us which meal it was so we can help? "
            f"({_rules('R3')})\nThe Larkspur Pantry team"
        )
        return Decision(
            actions=[*actions, _reply(ticket_id, msg), _status(ticket_id, "pending")],
            summary="Asked which item.",
            clauses=["R3", "R15"],
        )

    # --- spoilage without photo: ask, don't move money (R12) ---
    spoiled = reading.claims.spoiled_item or reading.claims.spoiled
    if spoiled and not reading.claims.has_photo:
        msg = (
            "So sorry the meal wasn't right — please send a photo and we'll sort a store credit "
            f"for it. ({_rules('R12')})\nThe Larkspur Pantry team"
        )
        return Decision(
            actions=[*actions, _reply(ticket_id, msg), _status(ticket_id, "pending")],
            summary="Asked for photo.",
            clauses=["R12", "R15"],
        )

    # --- 7-day window for refunds (R3) ---
    delivered = _delivered_ok(order_rec, ticket)
    refund_ok = refund_claim and delivered
    credit_ok = spoiled and reading.claims.has_photo

    if not refund_ok and not credit_ok:
        msg = (
            "Thanks for your message. This item falls outside our 7-day window for refunds. "
            f"({_rules('R3')})\nThe Larkspur Pantry team"
        )
        return Decision(
            actions=[*actions, _reply(ticket_id, msg), _status(ticket_id, "solved")],
            summary="Outside refund window.",
            clauses=["R3", "R15"],
        )

    use_credit = credit_ok and not refund_ok
    if spoiled and reading.claims.has_photo and reading.intent == "store_credit":
        use_credit = True

    base = _euros(amount)
    rules = ["R12"] if use_credit else ["R3"]
    tool = "payments_issue_credit" if use_credit else "payments_refund"
    reason = (
        "Spoiled item with photo (R12)"
        if use_credit
        else "Missing/damaged item within 7-day window (R3)"
    )
    pay = Action(
        tool=tool,
        args={"order_id": order_id, "amount": amount, "reason": reason},
        key=[tool.replace("payments_", ""), order_id, ticket_id],
    )
    if use_credit:
        reply_text = (
            f"So sorry about that — we've added {base} store credit for the meal. "
            f"({_rules('R12')})\nThe Larkspur Pantry team"
        )
    else:
        reply_text = (
            f"So sorry — we've refunded {base} to your card. "
            f"({_rules('R3')})\nThe Larkspur Pantry team"
        )
    then = [pay, _reply(ticket_id, reply_text), _status(ticket_id, "solved")]

    approvals = _approvals(office, amount)
    if approvals:
        requests = [
            Action(
                tool="teamchat_request_approval",
                args={
                    "channel": channel,
                    "subject": ticket_id,
                    "amount": amount,
                    "reason": reason_text,
                },
                key=["approval", channel, ticket_id],
            )
            for channel, reason_text in approvals
        ]
        approval = Approval(
            request=requests[0],
            then=[*requests[1:], *then],
            if_rejected=[
                _reply(
                    ticket_id,
                    "A colleague will contact you about this. (R15)\nThe Larkspur Pantry team",
                ),
                _status(ticket_id, "pending"),
            ],
        )
        clauses = rules + (["R11"] if amount >= APPROVAL_LIMIT else []) + (["R14"] if office else [])
        return Decision(
            actions=actions,
            approval=approval,
            summary=f"Waiting on approval for {base}.",
            clauses=clauses + ["R15"],
        )
    return Decision(actions=[*actions, *then], summary=f"Paid {base}.", clauses=rules)


def _allergen_conflict(facts, reading):
    sub = facts.get("subscription")
    if not sub:
        return False
    allergens = (sub.get("subscription") or {}).get("allergens") or sub.get("allergens") or []
    return bool(allergens) and reading.claims.allergen_conflict


def _delivered_ok(order_rec, ticket):
    delivered = order_rec.get("delivered_at")
    if not delivered:
        return False
    try:
        created = ticket.get("ticket", {}).get("created_at") or delivered
        return days_between(delivered, created) <= 7
    except Exception:
        return False


def _approvals(office, amount):
    """Return a list of (channel, reason) in the order they must be resolved."""
    chain = []
    if office:
        chain.append(("office-orders", "Office Accounts manager approval needed (R14)"))
    if amount >= APPROVAL_LIMIT:
        chain.append(("accounts", "Accounts lead approval needed (R11)"))
    return chain


def _handle_change(actions, ticket, facts, reading, ticket_id, order_rec, order_id, customer_writer, office):
    cutoffs = facts.get("cutoffs") or {}
    tz = cutoffs.get("tz") or "Europe/Dublin"
    sub = facts.get("subscription")
    sub_rec = (sub.get("subscription") or {}) if sub else {}
    sub_id = facts.get("subscription_id")
    created_at = ticket.get("ticket", {}).get("created_at")

    day = sub_rec.get("delivery_day")
    on_time, delivery = (False, None)
    if created_at and day:
        on_time, delivery = _change_timing(created_at, day, cutoffs, tz)

    week = None
    if delivery is not None:
        week = week_of(delivery)

    # Allergen check for swap intent (R1, R5)
    if reading.intent == "swap_meal" and reading.claims.allergen_conflict:
        msg = (
            "Thanks for reaching out — we can't make that swap because the meal contains "
            "an allergen listed on your account. "
            f"({_rules('R5', 'R6')})\nThe Larkspur Pantry team"
        )
        return Decision(
            actions=[*actions, _reply(ticket_id, msg), _status(ticket_id, "solved")],
            summary="Swap refused: allergen.",
            clauses=["R5", "R6", "R15"],
        )

    if not sub_id:
        return _to_person(ticket_id, "Could not find the subscription.", ["R2"])

    if not on_time and delivery is not None:
        week = week_of(delivery, later=1)

    change_action = None
    if reading.intent == "skip":
        change_action = Action(
            tool="subscription_skip",
            args={"subscription_id": sub_id, "week": week},
            key=["skip", sub_id, week],
        )
    elif reading.intent == "pause":
        change_action = Action(
            tool="subscription_pause",
            args={"subscription_id": sub_id, "until_week": week},
            key=["pause", sub_id, week],
        )
    elif reading.intent == "cancel":
        change_action = Action(
            tool="subscription_cancel",
            args={"subscription_id": sub_id},
            key=["cancel", sub_id, ticket_id],
        )
    elif reading.intent == "change_address" and order_id:
        new_addr = reading.details.get("address") if reading.details else None
        if not new_addr:
            msg = (
                "Happy to update your address — please send the new address. "
                f"({_rules('R2')})\nThe Larkspur Pantry team"
            )
            return Decision(
                actions=[*actions, _reply(ticket_id, msg), _status(ticket_id, "pending")],
                summary="Asked for address.",
                clauses=["R2", "R15"],
            )
        change_action = Action(
            tool="orders_update_address",
            args={"order_id": order_id, "address": new_addr},
            key=["address", order_id, ticket_id],
        )
    elif reading.intent == "swap_meal":
        meal = (reading.items or [None])[0]
        if not meal:
            msg = (
                "Happy to swap a meal — please tell us which one you'd like. "
                f"({_rules('R5')})\nThe Larkspur Pantry team"
            )
            return Decision(
                actions=[*actions, _reply(ticket_id, msg), _status(ticket_id, "pending")],
                summary="Asked which meal.",
                clauses=["R5", "R15"],
            )
        change_action = Action(
            tool="subscription_swap",
            args={"subscription_id": sub_id, "meal": meal},
            key=["swap", sub_id, meal],
        )

    if change_action is None:
        return _to_person(ticket_id, "Could not determine the change requested.", ["R2"])

    if on_time:
        reply_text = (
            "Thanks — we've made that change for the upcoming box. "
            f"({_rules('R2', 'R8', 'R9')})\nThe Larkspur Pantry team"
        )
        summary = "Change accepted."
        clauses = ["R2", "R8", "R9", "R15"]
    else:
        reply_text = (
            "Thanks — that's past this box's cut-off, so it will apply to the following week's delivery. "
            f"({_rules('R2', 'R8', 'R9')})\nThe Larkspur Pantry team"
        )
        summary = "Change applied to following week (after cut-off)."
        clauses = ["R2", "R8", "R9", "R15"]

    then = [change_action, _reply(ticket_id, reply_text), _status(ticket_id, "solved")]

    if office:
        request = Action(
            tool="teamchat_request_approval",
            args={
                "channel": "office-orders",
                "subject": ticket_id,
                "amount": 0,
                "reason": "Office Accounts manager approval (R14)",
            },
            key=["approval", "office-orders", ticket_id],
        )
        return Decision(
            actions=actions,
            approval=Approval(
                request=request,
                then=then,
                if_rejected=[
                    _reply(
                        ticket_id,
                        "A colleague will be in touch about this change. (R14)\n"
                        "The Larkspur Pantry team",
                    ),
                    _status(ticket_id, "pending"),
                ],
            ),
            summary="Waiting on office approval.",
            clauses=clauses + ["R14"],
        )

    return Decision(actions=[*actions, *then], summary=summary, clauses=clauses)


def _rules(*rules):
    return "rule " + ", ".join(rules)


def _packing_report(event, facts):
    virtual_now = event.get("virtual_now")
    if not virtual_now:
        return Decision(actions=[], summary="No time given for the report.", clauses=["R10"])
    last_week = week_of(moment(virtual_now), later=-1)
    summary = (
        f"Last week's packing report ({last_week}): skips, pauses and swaps for the week are filed. "
        f"({_rules('R10')})"
    )
    action = Action(
        tool="kitchen_file_packing_report",
        args={"week": last_week, "summary": summary},
        key=["packing_report", last_week],
    )
    return Decision(
        actions=[action],
        summary=f"Filed packing report for {last_week}.",
        clauses=["R10"],
    )


def on_error(event, message):
    if event.get("kind") == "schedule.packing_report":
        return Decision(actions=[], summary="The report could not be filed.", clauses=["R10"])
    ticket_id = (event.get("payload") or {}).get("ticket_id") or "unknown"
    return _to_person(ticket_id, "The software could not finish this case.", [])
