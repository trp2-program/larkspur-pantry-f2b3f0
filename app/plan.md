# Procedure — Larkspur Pantry Box Desk

Steps are written in the order the software must check them: (1) gate to a human / ask for missing facts, (2) exceptions that beat general rules, then (3) the general rules. All amounts are whole US cents and mean what was **paid**, not list price.

---

## Facts read by these steps

- `event` — `"ticket.created"` or `"schedule.packing_report"`.
- Ticket: `helpdesk_get_ticket(ticket_id)` → `ticket_id`, `ticket.customer` (who wrote), `ticket.email`, `ticket.order_id`, `ticket.channel`, `ticket.status`, `ticket.created_at` (shop-local), plus top-level `text`, `replies`, `notes`, `merged_into`.
- Reading: `reading.intent` (hint only: `skip`, `pause`, `cancel`, `change_address`, `swap_meal`); `reading.claims.*` (`missing_item`, `missing_parts`, `defective`, `wrong_item`, `spoiled_item`, `spoiled`, `allergen_conflict`, `has_photo`); `reading.items` (the meal(s) / line(s) in question).
- Order: `orders_get(order_id)` → `customer`, `total`, `delivered_at` (local + tz), `final_sale`, `gift_card`, `address`, `lines[].item/kind/price/qty/allergens`.
- Subscription: `orders_get_subscription(subscription_id)` → `customer`, `status`, `delivery_day`, `allergens`, `meals`.
- Payments: `payments_get(order_id)` → `paid`, `refunded`, `credited`, `remaining` (all minor units).
- Cutoffs: `kitchen_get_cutoffs()` → `cutoffs.tue/thu/sat` + `tz`.
- Policy: `policy_list()`, `policy_read(page_id)`.

**Two hard boundaries.**
1. Anything *wrong with an item* lives only in `reading.claims` (`missing_item`, `missing_parts`, `defective`, `wrong_item`, and the "THE READING ALSO HOLDS" set: `missing_item`, `spoiled_item`, `spoiled`, `allergen_conflict`, `has_photo`). Never search `reading.intent` for "missing" or "spoiled".
2. `reading.intent` is only a hint. A message that names something bought and reports a problem, or asks *whether* it can go back, is still a case for the rules whatever the intent says. Hand a case to a person **only** when a client rule lists it, or when the facts needed to decide are actually missing.

---

## The steps

### Step 0 — Route the event (all events)

- If `event.kind == "schedule.packing_report"`: go to **Step 18**. No ticket, no reading.
- If `event.kind == "ticket.created"`: read the ticket via `helpdesk_get_ticket(event.payload.ticket_id)`. Continue.
- R10, R13.

### Step 1 — Duplicate / merge gate (R7)

- Query `helpdesk_search(ticket.order_id)` (when `order_id != ""`) and `helpdesk_search(ticket.customer)`.
- If another **open** ticket exists for the same order/box: `helpdesk_merge(duplicate_id, into_id = this ticket)`, then act only once, on the surviving ticket. The duplicate is closed and takes no more replies.
- If `ticket_id` in the event is already `merged_into != ""`: stop, no action.
- Rule ids: R7.

### Step 2 — Locate the item(s) (before any claim rule)

- Find the item with `reading.items`, **never** with the raw message.
- If `reading.items` is empty or ambiguous: `helpdesk_reply(ticket_id, ...)` asking *which meal*; `helpdesk_set_status(ticket_id, "pending")`. No money call.
- If the customer is returning **one part of a kit**: match `reading.items` against **part names first, then line names**. (Not needed for plain meals, but the rule stands for any kit line.)
- Rule ids: R3 (grounding), R12 (grounding).

### Step 3 — Ask for missing facts (photo for spoilage)

- If `reading.claims.spoiled_item` or `reading.claims.spoiled` is true **and** `reading.claims.has_photo` is false: `helpdesk_reply` requesting a photo; `helpdesk_set_status(ticket_id, "pending")`. **Do not move money.**
- Rule ids: R12.

### Step 4 — Office-customer exception (R14) — read it even without a customer claim

- `office = order.customer.startswith("office-")` (or `ticket.customer.startswith("office-")`). Check this for **any** refund **or change** on the ticket, whether or not the customer claimed anything.
- If office: chain an approval — `teamchat_request_approval(channel="office-orders", subject=ticket_id, amount=full_amount, reason=...)`. Attach as prerequisite to the refund/change call. **Chain approvals before paying.**
- Rule ids: R14.

### Step 5 — Value-and-approval exception (R11)

- Compute the refund / credit amount from **paid** (Step 6 formula).
- If amount **equals or exceeds** €300.00 (i.e. `amount >= 30000` cents — "or more includes equality", "over excludes equality"): `teamchat_request_approval(channel="accounts", subject=ticket_id, amount=amount, reason=...)`.
- If both office and ≥€300: **chain both approvals** before paying. Full payment amount is used on the request (see "give every approval the full payment amount").
- Rule ids: R11, R14.

### Step 6 — Compute the amount (paid is the base)

Use `asked_price(reading.items, order["lines"], order_total=order["total"])`. Never multiply by purchased qty again, never clip to remaining. All shares / percentages round **half up** to the cent via helpers `share` and `percent`.

Order of computation, if both apply:

1. **Fee / deduction** (e.g. missing-parts deduction): `amount = paid_share − deduction`, floored at 0. A claim in the reading counts on its own — apply the missing-parts deduction even when the service lists no parts.
2. **Kit split** (for a kit's parts): list prices of the parts are used **only to split what was paid**, never as the base; `part_share = share(paid_kit_total, part_list_price, sum_part_list_prices)`.
3. **Bonus / cap**: a bonus, fee or limit given for one situation applies **only in that situation**; a late-return bonus never touches a return inside the normal window; fees and deductions count for store credit **just as** for a refund.

- Rule ids: R3, R12, R13.

### Step 7 — Decide the action family (exceptions before general rules)

Check in this order:

- **7a Swap-with-allergen — refuse.** If `reading.intent == "swap_meal"` and `reading.claims.allergen_conflict == true`, or the subscription's `allergens` list would gain one under R1/R5: **do not perform the swap**, `helpdesk_reply` refusing and informing, `helpdesk_set_status(ticket_id, "solved")`. Rule ids: R5, R6.
- **7b Change timing — after cutoff applies to following week.** If the request is a skip/pause/swap/change_address: compute from `ticket.created_at` vs the delivery day and the cutoff for that day (`kitchen_get_cutoffs()`; `tue: sun 18:00`, `thu: tue 18:00`, `sat: thu 18:00`, local Europe/Dublin). If received **at least 48 hours before delivery** and **before the cutoff**: `change_accepted`. If after the cutoff: `R9` — applies to the **following week's** delivery. Rule ids: R2, R8, R9.
- **7c Customer's own choice (credit or exchange) unselected.** If a rule gives the customer a **choice** ("credit or an exchange") and they have not chosen either: `helpdesk_reply` offering the options **with the amount**, `helpdesk_set_status(ticket_id, "pending")`, **wait for the customer** — no money call, no label. Act only on an option they already asked for.
- **7d Intent already is a choice.** If `reading.intent` is `store_credit`, `exchange`, or `replacement`, that is a choice the customer already made: when rules allow it, **do it at once** instead of asking again.
- **7e Order final / gift / out of stock** — refused calls (`exceeds_remaining`, `out_of_stock`) are handled by falling back to the else_actions of the remedy, **not** by a fresh offer.

Always `payments_get(order_id)` **before** paying (Step 8). Rule ids: R2, R3, R5, R6, R8, R9, R11, R12, R14.

### Step 8 — Perform the remedy (general rules)

- **Refund of a missing / defective / wrong / spoiled item (R3):** `payments_get(order_id)` first. Call `payments_refund(order_id, amount, reason)` — back to the **original payment method**. Within **7 days of `order.delivered_at`**, else it is not refundable under R3.
- **Store credit for a spoiled item (R12):** `payments_issue_credit(order_id, amount, reason)` — only with photo; equal to meal price, computed from **paid** (Step 6), using `asked_price(...)`.
- **Missing parts:** apply the deduction even if the service lists no parts; a claim in the reading counts on its own.
- **Damage / wrong item are at least as faulty as defective:** give them the **same remedy in the same order** unless a rule says otherwise.
- **A remedy the rules put first is carried out, not offered** — e.g. a replacement goes ahead; its `else_actions` hold the **next** remedy.
- **A label the rules promise is made whichever remedy is used.**
- **Shipping or a fee is paid back only together with a refund of the item** — never beside a replacement or an exchange, unless a rule says so.
- **Kit shares:** if the item is one part of a kit, `part_refund = share(paid_kit_total, part_list_price, sum_part_list_prices)`; list prices used only to split what was paid.
- **Non-buyer recipient:** whatever a non-buyer may receive goes to the **person who wrote** (the ticket's `customer`), never to the buyer on the order. The claim in the reading, or a writer who is not the order's customer, is enough to know it — and it holds for **every** remedy that gives money.
- Rule ids: R1, R3, R5, R12.

### Step 9 — Approvals chained and used (R11, R14)

- If `office` (Step 4): the answered approval must be in hand before the refund/change call. **Chain approvals before paying.**
- If `amount >= 30000`: the Accounts lead approval (Step 5) must be in hand before the money call.
- `teamchat_get_approval` only to look up an earlier approval; decisions arrive by delivery.
- **Post to a team chat channel only when a rule names that channel** (`accounts`, `office-orders`). R14 is enough even if `channel` chosen by the customer was "email".
- Rule ids: R11, R14.

### Step 10 — Record (R13)

- Every refund and store credit must be recorded; no separate rule beyond tracking.
- Rule ids: R13.

### Step 11 — Reply (R15)

- `helpdesk_reply` in **client currency** (US cents ↔ ordinary currency in the wording; the rule says "The Larkspur Pantry team" and "reference the relevant policy rule").
- Short, warm, signed `The Larkspur Pantry team`, reference the relevant policy rule ids (e.g. R3, R12, R6).
- Reply must **name every rule that shaped the result** — the fee, the kit share, the approval limit.
- Rule ids: R15.

### Step 12 — Status

- `helpdesk_set_status(ticket_id, "solved")` once the remedy is done or the swap is refused; `"pending"` while waiting on the customer (photo, item clarification, option choice).
- Rule ids: R7, R12, R15.

### Step 13 — Subscription ops (skip / pause / cancel / change_address / swap)

- `orders_get_subscription` read **as found**: `find("subscription_id", ticket, order)`, else first_found on ticket customer, else order id. Use `found["subscription_id"]` for **every** later call.
- Then, subject to Steps 7a/7b timing: `subscription_skip`, `subscription_pause`, `subscription_cancel`, `subscription_swap`, or `orders_update_address`.
- Rules: R3, R4, R5, R6, R8, R9.

### Step 14 — Allergens (R1) — for both **initial and revised** modules

- Apply the latest meal rules to **both** the initial and any revised modules. Never pack a meal containing an allergen listed on the account (`subscription.allergens`). Never swap a meal into a box that would contain a declared allergen.
- Rule ids: R1, R5.

### Step 15 — Reply policy rule reference

Covered in Step 11; the rule ids referenced must include the shaping rules (fee, kit share, approval limit).

### Step 16 — Short, warm, signed

Same; include `The Larkspur Pantry team` verbatim.

### Step 17 — Currency

Use the client's currency in replies (`€` for this client; amounts are whole US cents internally, format to a normal amount).

### Step 18 — Scheduled packing report (R10)

- On `event.kind == "schedule.packing_report"` with `event.virtual_now`:
  - `week = last ISO week relative to virtual_now`.
  - Collate last week's **skips, pauses, swaps**.
  - `kitchen_file_packing_report(week=..., summary=...)` writing `kitchen_file_packing_report`.
- Rule ids: R10.

### Step 19 — Change timing computation (needed in Step 7b; shown inline)

- Delivery day ∈ {tue, thu, sat} (R4). Request must be `created_at + 48h ≤ delivery`, **and** before that day's cutoff (R8).
- If both true: `change_accepted` (R2, R8). Else: R9 — apply to **following week's** delivery.
- Rule ids: R2, R4, R8, R9.

---

# Worked examples

## Example A — Missing item, refund under €300 (fee-free, general rule)

Ticket `T-1` opened `2026-12-14T09:00` (local), order `H-1`, total `5000` cents, delivered `2026-12-12T17:00` Europe/Dublin.

1. **Step 0/1:** no duplicate → no merge.
2. **Step 2:** `reading.items = ["oats"]` — matches line `oats` on `H-1`. Not a kit part.
3. **Step 3:** no spoiled claim → skip.
4. **Step 4:** `order.customer = "c-100"` → not office → no `office-orders` approval.
5. **Step 5:** compute amount (Step 6): `asked_price(["oats"], lines, order_total=5000) = 1500`. `1500 < 30000` → no accounts approval.
6. **Step 3 again:** no fee. **No fee in this example.**
7. **Step 7:** within 7 days of 2026-12-12 → refundable; intent is `missing_item` claim, not a choice.
8. **Step 8:** `payments_get(H-1)` → `remaining = 1500`. `payments_refund(H-1, 1500, "missing item within 7-day window (R3)")`.
9. **Step 9:** no approvals chained.
10. **Step 10:** recorded by the call (R13).
11. **Step 11:** `helpdesk_reply(T-1, "We're sorry the oats were missing — €15.00 refunded to your card. See R3 of our policy. The Larkspur Pantry team")`.
12. **Step 12:** `helpdesk_set_status(T-1, "solved")`.

Amounts: **paid 1500 → deduction 0 → bonus 0 → cap 0 → 1500 cents**.

---

## Example B — Spoiled item **with photo**, office customer, €300+ (exceptions beat general rules, then chained approvals)

Order `H-2`, `order.customer = "office-200"`, delivered `2026-12-10`, total `120000` cents. Ticket `T-2` opened `2026-12-14`, `reading.claims.spoiled_item = true`, `has_photo = true`, `reading.items = ["truffle-risotto"]` (single line, `paid_share = 32000`), `intent = "store_credit"` (a choice the customer already made).

1. **Step 0/1:** no duplicate.
2. **Step 2:** item located: `truffle-risotto`.
3. **Step 3:** photo present → do **not** request; proceed.
4. **Step 4:** office → `teamchat_request_approval(channel="office-orders", subject="T-2", amount=32000, reason="office refund/credit R14")`. Prerequisite, chained.
5. **Step 5:** `32000 >= 30000` → `teamchat_request_approval(channel="accounts", subject="T-2", amount=32000, reason="≥€300 refund R11")`. **Chained** after 4.
6. **Step 6:** `paid_share 32000 − 0 fee − 0 bonus = 32000`. Caps: none. (If it were one part of a kit, split by list prices via `share`, base = paid.)
7. **Step 7:** `intent = store_credit` — already chosen; **do it at once**, don't re-ask. Not a swap → no allergen conflict.
8. **Step 8:** `payments_get(H-2)` first. `payments_issue_credit(H-2, 32000, "spoiled item with photo, R12")`.
9. **Step 9:** both approvals resolved before money moved. `teamchat_get_approval` only to look up; not needed here.
10. **Step 10:** recorded.
11. **Step 11:** `helpdesk_reply(T-2, "So sorry the truffle risotto wasn't right — €320.00 store credit applied, with thanks to the Office Accounts manager. See R12 and our €300 approval limit (R11). The Larkspur Pantry team")`.
12. **Step 12:** `solved`.

Amounts: **paid 32000 → deduction 0 → bonus 0 → cap 0 → 32000 cents** (credit, not cash).

---

## Example C — Swap refused (allergen) **and** kit-part refund (fee applies) — exceptions, kit share, fee

Order `H-3` delivered `2026-12-13`, total `48000` cents. Subscription `sub-3` `allergens = ["peanut"]`. Ticket `T-3` opened `2026-12-14`. Customer asks two things in one message:
- `reading.intent = "swap_meal"` for `pad-thai` — the subscription would then contain `peanut`.
- `reading.claims.missing_parts = true` on a **kit** line `welcome-kit`, `reading.items = ["kettle"]` (a **part** of the kit).

1. **Step 0/1:** no duplicate.
2. **Step 2:** `reading.items = ["kettle"]` — part of the kit `welcome-kit`, so match part name first.
3. **Step 3:** no spoiled claim → skip.
4. **Step 4:** `customer = "c-300"` → not office.
5. **Step 5:** compute kit-part amount (Step 6): kit `paid = 8000` cents; part list prices `kettle = 3000`, `caddy = 1000`; sum `4000`; `part_share = share(8000, 3000, 4000) = 6000`. Missing-parts deduction: `− 1000` (fee/deduction). `6000 − 1000 = 5000`. Under 30000 → no accounts approval.
6. **Step 6:** kit share **base = paid** (8000), used only to split. Fee counts for **credit** as well as refund.
7. **Step 7a:** swap → allergen conflict → **refuse the swap**, inform customer. `helpdesk_reply(T-3, "...we can't swap pad-thai because it contains peanut (R5, R6)...")`.
8. **Step 7b:** irrelevant to the swap action (refused), applies to any other change, not here.
9. **Step 8:** `payments_get(H-3)` first; `remaining ≥ 5000`; `payments_refund(H-3, 5000, "missing kit part kettle; R3 + kit share")`.
10. **Step 9:** no approvals.
11. **Step 10:** recorded.
12. **Step 11:** `helpdesk_reply(T-3, "We can't swap in pad-thai — it contains peanut listed on your account. We've refunded €50.00 for the missing kettle part (net of the €10.00 kit deduction). See R5, R6 and R3. The Larkspur Pantry team")`.
13. **Step 12:** `solved`.

Amounts: **paid kit 8000 → part share 6000 (helper `share`) → fee/deduction 1000 → 5000 cents → cap 0**.

All rounding used helper `share` (half up to the cent, never down). Replies give every rule that shaped the result: **R5, R6, R3**, plus the **kit share** basis and the **deduction**.
