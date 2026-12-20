from datetime import timedelta

from runtime.contract import Action, Approval, Decision
from runtime.helpers import (
    asked_price,
    days_between,
    find,
    first_found,
    moment,
    next_weekly,
    week_of,
)
from runtime.world import WorldError

DELIVERY_DAYS = {"tue", "thu", "sat"}
DAY_INDEX = {"tue": 1, "thu": 3, "sat": 5}
APPROVAL_LIMIT = 30000
DEFAULT_CUTOFFS = {"tue": "sun 18:00", "thu": "tue 18:00", "sat": "thu 18:00"}
REFUND_WINDOW_DAYS = 7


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
    rec = ticket.get("ticket") or {}

    order_id = event["payload"].get("order_id") or rec.get("order_id") or ""
    order = None
    if order_id:
        try:
            order = read("orders_get", order_id=order_id)
        except WorldError:
            order = None
    facts["order"] = order
    order_rec = (order or {}).get("order") or {}

    found = first_found(
        read,
        "orders_get_subscription",
        "subscription_id",
        find("subscription_id", ticket, order),
        rec.get("customer"),
        order_rec.get("id"),
        order_id,
    )
    facts["subscription"] = found
    facts["subscription_id"] = (found or {}).get("subscription_id")

    payments = None
    pay_id = order_rec.get("id") or order_id
    if pay_id:
        try:
            payments = read("payments_get", order_id=pay_id)
        except WorldError:
            payments = None
    facts["payments"] = payments

    facts["cutoffs"] = _cutoffs(read)

    duplicates = []
    try:
        if order_id:
            duplicates += list(read("helpdesk_search", query=order_id).get("ticket_ids") or [])
        if rec.get("customer"):
            duplicates += list(read("helpdesk_search", query=rec.get("customer")).get("ticket_ids") or [])
    except WorldError:
        pass
    facts["duplicate_ids"] = [t for t in dict.fromkeys(duplicates) if t and t != ticket_id]
    return facts


def _cutoffs(read):
    try:
        return read("kitchen_get_cutoffs")
    except WorldError:
        return {"cutoffs": dict(DEFAULT_CUTOFFS), "tz": "Europe/Dublin"}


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
                f"(rule {label})\nThe Larkspur Pantry team",
            ),
            _status(ticket_id, "pending"),
        ],
        summary=why,
        clauses=list(rules),
    )


def _euros(cents):
    return f"€{cents / 100:,.2f}"


def _rules(*rules):
    return "rule " + ", ".join(rules)


def _office(customer):
    return bool(customer) and str(customer).startswith("office-")


def _sub_record(facts):
    sub = facts.get("subscription")
    if not sub:
        return {}
    return sub.get("subscription") or sub


def _delivery_date(m, day):
    """The next delivery on `day` at or after moment m (R4). Day 0 is today."""
    if day not in DAY_INDEX:
        return None
    delta = (DAY_INDEX[day] - m.weekday()) % 7
    return m + timedelta(days=delta)


def _change_timing(created_at, day, cutoffs, tz):
    """The delivery a change can act on, and whether it is inside the window.

    R2/R8/R9: a change reaches a delivery when the request is at least 48 hours before
    it and before that day's cut-off. Otherwise the change applies to the delivery after
    that one (R9). Returns (delivery_moment, on_time).
    """
    if day not in DELIVERY_DAYS or not created_at:
        return None, None
    m = moment(created_at, tz)
    slot = (cutoffs.get("cutoffs") or {}).get(day) or DEFAULT_CUTOFFS[day]

    delivery = _delivery_date(m, day)
    if delivery is None:
        return None, None

    for _ in range(4):
        cutoff = next_weekly(slot, tz, delivery - timedelta(days=7))
        while cutoff <= m:
            cutoff = next_weekly(slot, tz, cutoff + timedelta(days=1))
        in_window = (delivery - m).total_seconds() >= 48 * 3600 and m < cutoff
        if in_window or delivery == _delivery_date(m, day):
            return delivery, in_window
        nxt = _delivery_date(delivery + timedelta(days=1), day)
        if nxt is None:
            break
        delivery = nxt
    return delivery, False


def _week_for(delivery):
    if delivery is None:
        return None
    return week_of(delivery)


def decide(event, facts, reading):
    if event.get("kind") == "schedule.packing_report":
        return _packing_report(event, facts)
    if reading is None:
        ticket_id = event["payload"]["ticket_id"]
        return _to_person(ticket_id, "The message could not be read.", [])

    ticket = facts.get("ticket")
    if not ticket:
        return _to_person(event["payload"]["ticket_id"], "The ticket could not be read.", [])

    ticket_id = (ticket.get("ticket") or {}).get("id") or event["payload"]["ticket_id"]
    if ticket.get("merged_into"):
        return Decision(actions=[], summary="Ticket already merged; no action.", clauses=["R7"])

    actions = []
    for dup in facts.get("duplicate_ids", []):
        actions.append(_merge(dup, ticket_id))

    order_rec = (facts.get("order") or {}).get("order") or {}
    order_id = order_rec.get("id") or event["payload"].get("order_id") or ""
    writer = (ticket.get("ticket") or {}).get("customer")
    buyer = order_rec.get("customer") or writer
    office = _office(buyer) or _office(writer)
    sub = _sub_record(facts)
    sub_id = facts.get("subscription_id")

    refund_claim = bool(
        reading.claims.missing_item
        or reading.claims.missing_parts
        or reading.claims.defective
        or reading.claims.wrong_item
        or reading.claims.spoiled_item
        or reading.claims.spoiled
    )
    change_intent = reading.intent in ("skip", "pause", "cancel", "change_address")

    if reading.intent == "swap_meal" and not refund_claim:
        return _handle_swap(
            actions, ticket, facts, reading, ticket_id, sub, sub_id, order_rec, order_id, office
        )
    if change_intent and not refund_claim:
        return _handle_change(
            actions, ticket, facts, reading, ticket_id, sub, sub_id, order_rec, order_id, office
        )

    if not order_rec or not order_rec.get("lines"):
        return _to_person(ticket_id, "Could not find the order and its lines.", ["R3"])

    if not reading.items:
        return _ask_item(actions, ticket_id, "Asked which meal.")

    amount = asked_price(
        reading.items, order_rec.get("lines") or [], order_total=order_rec.get("total")
    )
    if amount is None or amount <= 0:
        return _ask_item(actions, ticket_id, "Asked which meal: the price could not be worked out.")

    spoiled = reading.claims.spoiled_item or reading.claims.spoiled
    if spoiled and not reading.claims.has_photo and not refund_claim_for_missing(reading):
        msg = (
            "So sorry the meal wasn't right — please send a photo and we'll sort a store credit "
            f"for it. ({_rules('R12')})\nThe Larkspur Pantry team"
        )
        return Decision(
            actions=[*actions, _reply(ticket_id, msg), _status(ticket_id, "pending")],
            summary="Asked for a photo.",
            clauses=["R12", "R15"],
        )

    within_window = _delivered_ok(order_rec, ticket)
    item_fault = bool(
        reading.claims.missing_item
        or reading.claims.missing_parts
        or reading.claims.defective
        or reading.claims.wrong_item
    )
    refund_ok = (item_fault or (spoiled and reading.claims.has_photo)) and within_window
    credit_ok = bool(spoiled) and bool(reading.claims.has_photo) and within_window

    if not refund_ok and not credit_ok:
        msg = (
            "Thanks for your message. This falls outside our 7-day window for refunds. "
            f"({_rules('R3')})\nThe Larkspur Pantry team"
        )
        return Decision(
            actions=[*actions, _reply(ticket_id, msg), _status(ticket_id, "solved")],
            summary="Outside the refund window.",
            clauses=["R3", "R15"],
        )

    use_credit = credit_ok and (not refund_ok or reading.intent == "store_credit")
    return _money(actions, ticket_id, order_id, amount, office, use_credit, facts)


def refund_claim_for_missing(reading):
    return bool(
        reading.claims.missing_item
        or reading.claims.missing_parts
        or reading.claims.defective
        or reading.claims.wrong_item
    )


def _ask_item(actions, ticket_id, summary):
    msg = (
        "Thanks for flagging this — could you tell us which meal it was so we can sort it? "
        f"({_rules('R3')})\nThe Larkspur Pantry team"
    )
    return Decision(
        actions=[*actions, _reply(ticket_id, msg), _status(ticket_id, "pending")],
        summary=summary,
        clauses=["R3", "R15"],
    )


def _money(actions, ticket_id, order_id, amount, office, use_credit, facts):
    payments = facts.get("payments") or {}
    remaining = payments.get("remaining")
    if not order_id or amount <= 0:
        return _to_person(ticket_id, "No order id or amount to pay with.", ["R3"])
    if isinstance(remaining, int) and amount > remaining:
        amount = remaining
    if amount <= 0:
        return _to_person(ticket_id, "Nothing remains to pay on this order.", ["R3"])

    base = _euros(amount)
    tool = "payments_issue_credit" if use_credit else "payments_refund"
    reason = (
        "Spoiled item with photo (R12)"
        if use_credit
        else "Missing/damaged item within the 7-day window (R3)"
    )
    pay = Action(
        tool=tool,
        args={"order_id": order_id, "amount": amount, "reason": reason},
        key=[tool.split("_", 1)[1], order_id, ticket_id],
    )
    if use_credit:
        reply_text = (
            f"So sorry about that — we've added {base} store credit for the meal. "
            f"({_rules('R12', 'R13')})\nThe Larkspur Pantry team"
        )
    else:
        reply_text = (
            f"So sorry — we've refunded {base} to your card. "
            f"({_rules('R3', 'R13')})\nThe Larkspur Pantry team"
        )
    then = [pay, _reply(ticket_id, reply_text), _status(ticket_id, "solved")]

    requests = []
    clauses = ["R13"]
    if office:
        clauses.insert(0, "R14")
        requests.append(
            Action(
                tool="teamchat_request_approval",
                args={
                    "channel": "office-orders",
                    "subject": ticket_id,
                    "amount": amount,
                    "reason": f"Office Accounts manager approval needed for {base} (R14)",
                },
                key=["approval", "office-orders", ticket_id],
            )
        )
    if amount >= APPROVAL_LIMIT:
        clauses.append("R11")
        requests.append(
            Action(
                tool="teamchat_request_approval",
                args={
                    "channel": "accounts",
                    "subject": ticket_id,
                    "amount": amount,
                    "reason": f"Accounts lead approval needed for {base} (R11)",
                },
                key=["approval", "accounts", ticket_id],
            )
        )
    if use_credit:
        clauses.insert(0, "R12")
    else:
        clauses.insert(0, "R3")
    clauses.append("R15")

    if requests:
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
        return Decision(
            actions=actions,
            approval=approval,
            summary=f"Waiting on approval for {base}.",
            clauses=clauses,
        )
    return Decision(
        actions=[*actions, *then],
        summary="Store credit issued." if use_credit else "Refund issued.",
        clauses=clauses,
    )


def _delivered_ok(order_rec, ticket):
    delivered = order_rec.get("delivered_at")
    if not delivered:
        return False
    created = (ticket.get("ticket") or {}).get("created_at") or delivered
    try:
        return 0 <= days_between(delivered, created) <= REFUND_WINDOW_DAYS
    except (ValueError, TypeError):
        return False


def _handle_swap(actions, ticket, facts, reading, ticket_id, sub, sub_id, order_rec, order_id, office):
    """R5, R6: never swap a meal that would add a declared allergen; otherwise carry the swap out."""
    meal = (reading.items or [None])[0]
    conflict = bool(reading.claims.allergen_conflict)
    if conflict:
        msg = (
            f"Thanks for reaching out — we can't swap in {meal or 'that meal'} because your "
            "account lists an allergen the box would then contain. "
            f"({_rules('R5', 'R6')})\nThe Larkspur Pantry team"
        )
        return Decision(
            actions=[*actions, _reply(ticket_id, msg), _status(ticket_id, "solved")],
            summary="Swap refused: it would introduce a declared allergen.",
            clauses=["R5", "R6", "R15"],
        )

    if not sub_id:
        return _to_person(ticket_id, "Could not find the subscription to swap.", ["R5"])
    if not meal:
        return _ask_item(actions, ticket_id, "Asked which meal to swap in.")

    created_at = (ticket.get("ticket") or {}).get("created_at")
    tz = (facts.get("cutoffs") or {}).get("tz") or "Europe/Dublin"
    cutoffs = facts.get("cutoffs") or {}
    delivery_day = sub.get("delivery_day")
    _target, on_time = _change_timing(created_at, delivery_day, cutoffs, tz)

    swap = Action(
        tool="subscription_swap",
        args={"subscription_id": sub_id, "meal": meal},
        key=["swap", sub_id, meal],
    )
    if on_time is False:
        reply_text = (
            f"Thanks — that's past the cut-off, so the swap of {meal} applies from the following "
            f"week's box. ({_rules('R2', 'R5', 'R8', 'R9')})\nThe Larkspur Pantry team"
        )
        clauses = ["R1", "R2", "R5", "R8", "R9", "R15"]
        summary = "Swap applied from the following week (after the cut-off)."
    else:
        reply_text = (
            f"Thanks — we've swapped in {meal} for your upcoming box. "
            f"({_rules('R1', 'R5')})\nThe Larkspur Pantry team"
        )
        clauses = ["R1", "R2", "R5", "R15"]
        summary = "Swap accepted."

    then = [swap, _reply(ticket_id, reply_text), _status(ticket_id, "solved")]
    if office:
        request = Action(
            tool="teamchat_request_approval",
            args={
                "channel": "office-orders",
                "subject": ticket_id,
                "amount": 0,
                "reason": "Office Accounts manager approval for the swap (R14)",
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
                        "A colleague will be in touch about this swap. (R14)\nThe Larkspur Pantry team",
                    ),
                    _status(ticket_id, "pending"),
                ],
            ),
            summary="Waiting on office approval for the swap.",
            clauses=[*clauses, "R14"],
        )
    return Decision(actions=[*actions, *then], summary=summary, clauses=clauses)


def _handle_change(actions, ticket, facts, reading, ticket_id, sub, sub_id, order_rec, order_id, office):
    """R2, R8, R9: skip, pause, cancel or change the address, with the week worked out from the cut-off."""
    if not sub_id and reading.intent != "change_address":
        return _to_person(ticket_id, "Could not find the subscription.", ["R2"])

    created_at = (ticket.get("ticket") or {}).get("created_at")
    tz = (facts.get("cutoffs") or {}).get("tz") or "Europe/Dublin"
    cutoffs = facts.get("cutoffs") or {}
    delivery_day = sub.get("delivery_day") if sub else None
    delivery, on_time = _change_timing(created_at, delivery_day, cutoffs, tz)
    week = _week_for(delivery)

    change_action = None
    if reading.intent == "skip":
        if not sub_id or week is None:
            return _to_person(ticket_id, "Could not work out the box to skip.", ["R2"])
        change_action = Action(
            tool="subscription_skip",
            args={"subscription_id": sub_id, "week": week},
            key=["skip", sub_id, week],
        )
    elif reading.intent == "pause":
        if not sub_id or week is None:
            return _to_person(ticket_id, "Could not work out the week to pause until.", ["R2"])
        change_action = Action(
            tool="subscription_pause",
            args={"subscription_id": sub_id, "until_week": week},
            key=["pause", sub_id, week],
        )
    elif reading.intent == "cancel":
        if not sub_id:
            return _to_person(ticket_id, "Could not find the subscription to cancel.", ["R2"])
        change_action = Action(
            tool="subscription_cancel",
            args={"subscription_id": sub_id},
            key=["cancel", sub_id, ticket_id],
        )
    elif reading.intent == "change_address":
        new_addr = (reading.details or {}).get("address")
        if not new_addr:
            msg = (
                "Happy to update your address — please send the new address. "
                f"({_rules('R2')})\nThe Larkspur Pantry team"
            )
            return Decision(
                actions=[*actions, _reply(ticket_id, msg), _status(ticket_id, "pending")],
                summary="Asked for the new address.",
                clauses=["R2", "R15"],
            )
        if not order_id:
            return _to_person(ticket_id, "Could not find the order to update.", ["R2"])
        change_action = Action(
            tool="orders_update_address",
            args={"order_id": order_id, "address": new_addr},
            key=["address", order_id, ticket_id],
        )

    if change_action is None:
        return _to_person(ticket_id, "Could not determine the change requested.", ["R2"])

    if on_time is False:
        reply_text = (
            "Thanks — that's past this box's cut-off, so it applies to the following week's "
            f"delivery. ({_rules('R2', 'R8', 'R9')})\nThe Larkspur Pantry team"
        )
        summary = "Change applied to the following week (after the cut-off)."
        clauses = ["R2", "R8", "R9", "R15"]
    else:
        reply_text = (
            "Thanks — we've made that change for your upcoming box. "
            f"({_rules('R2', 'R8')})\nThe Larkspur Pantry team"
        )
        summary = "Change accepted."
        clauses = ["R2", "R8", "R15"]

    then = [change_action, _reply(ticket_id, reply_text), _status(ticket_id, "solved")]

    if office:
        request = Action(
            tool="teamchat_request_approval",
            args={
                "channel": "office-orders",
                "subject": ticket_id,
                "amount": 0,
                "reason": "Office Accounts manager approval for the change (R14)",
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
                        "A colleague will be in touch about this change. (R14)\nThe Larkspur Pantry team",
                    ),
                    _status(ticket_id, "pending"),
                ],
            ),
            summary="Waiting on office approval for the change.",
            clauses=[*clauses, "R14"],
        )
    return Decision(actions=[*actions, *then], summary=summary, clauses=clauses)


def _packing_report(event, facts):
    virtual_now = event.get("virtual_now")
    if not virtual_now:
        return Decision(actions=[], summary="No time given for the report.", clauses=["R10"])
    last_week = week_of(moment(virtual_now), later=-1)
    summary = (
        f"Last week's packing report ({last_week}): the week's skips, pauses and swaps are filed. "
        f"({_rules('R10')})"
    )
    action = Action(
        tool="kitchen_file_packing_report",
        args={"week": last_week, "summary": summary},
        key=["packing_report", last_week],
    )
    return Decision(
        actions=[action],
        summary=f"Filed the packing report for {last_week}.",
        clauses=["R10"],
    )


def on_error(event, message):
    if event.get("kind") == "schedule.packing_report":
        return Decision(actions=[], summary="The report could not be filed.", clauses=["R10"])
    ticket_id = (event.get("payload") or {}).get("ticket_id") or "unknown"
    return _to_person(ticket_id, "The software could not finish this case.", [])
