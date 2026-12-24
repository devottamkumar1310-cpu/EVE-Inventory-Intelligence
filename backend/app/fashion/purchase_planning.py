"""Deterministic, conservative inventory budget allocation and PO transitions."""
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from math import isfinite


def cents(amount, rounding=ROUND_CEILING):
    return int((Decimal(str(amount)) * 100).to_integral_value(rounding=rounding))


def allocate_budget(candidates, budget):
    """Greedy contribution-per-cost allocation, not an exact integer optimum.

    Inputs are mutually comparable amounts in the workspace accounting currency.
    Unknown or nonpositive costs/margins are not guessed. Allocate at most the
    proposed replenishment amount, deducting confirmed open inbound units.
    """
    remaining = cents(budget, ROUND_FLOOR)
    if remaining < 0:
        raise ValueError("Budget cannot be negative")
    ranked, excluded = [], []
    for item in candidates:
        cost, price = item.get("unit_cost"), item.get("selling_price")
        need = max(0, item["suggested_qty"] - item.get("inbound_qty", 0))
        if not need:
            continue
        if cost is None or price is None or not isfinite(cost) or not isfinite(price) or cost <= 0 or price <= cost:
            excluded.append({"sku": item["sku"], "reason": "Missing cost/price or nonpositive gross contribution"})
            continue
        unit_cents = cents(cost)
        margin = max(0, cents(price, ROUND_FLOOR) - unit_cents)
        if not margin:
            excluded.append({"sku": item["sku"], "reason": "Contribution rounds to zero"})
            continue
        ranked.append((Decimal(margin) / Decimal(unit_cents), str(item["sku"]), item, need, unit_cents, margin))
    ranked.sort(key=lambda x: (-x[0], x[1]))
    rows = []
    for _, _, item, need, cost, margin in ranked:
        quantity = min(need, remaining // cost)
        remaining -= quantity * cost
        rows.append({**item, "net_need": need, "quantity": quantity,
                     "purchase_outlay": quantity * cost / 100,
                     "potential_gross_contribution": quantity * margin / 100,
                     "unfunded_qty": need - quantity})
    return {"budget": cents(budget, ROUND_FLOOR) / 100, "spent": (cents(budget, ROUND_FLOOR) - remaining) / 100,
            "remaining": remaining / 100, "lines": rows, "excluded": excluded,
            "method": "Greedy gross contribution per currency unit; assumes sell-through, not guaranteed revenue."}


def change_order(status, lines, action, receipts=None):
    """A receipt is an absolute cumulative quantity, making retries idempotent."""
    result = [dict(line) for line in lines]
    if action == "ordered" and status == "draft":
        return "ordered", result
    if action == "cancel" and status in ("draft", "ordered") and not any(line["received_qty"] for line in result):
        return "cancelled", result
    if action == "receive" and status in ("ordered", "partial", "received"):
        if not receipts:
            raise ValueError("Enter cumulative received quantities")
        by_id = {line["product_id"]: line for line in result}
        for pid, total in receipts.items():
            if pid not in by_id:
                raise ValueError("Unknown purchase order line")
            line = by_id[pid]
            if total < line["received_qty"] or total > line["quantity"]:
                raise ValueError("Receipt must be between previous receipt and ordered quantity")
            line["received_qty"] = total
        if all(line["received_qty"] == line["quantity"] for line in result):
            return "received", result
        if any(line["received_qty"] > 0 for line in result):
            return "partial", result
        return "ordered", result
    if action == "ordered" and status == "ordered":
        return status, result
    if action == "cancel" and status == "cancelled":
        return status, result
    raise ValueError("Invalid purchase order transition")


def clearance_scenario(stock, unit_cost, selling_price, discount_percent, sellthrough_percent):
    """A what-if, not a predicted recovery. Unknown input never becomes fake money."""
    units = int(stock * sellthrough_percent / 100)
    if selling_price is None or not isfinite(selling_price) or selling_price <= 0:
        return {"units": units, "remaining_units": stock - units, "clearance_price": None,
                "gross_proceeds": None, "gross_contribution": None}
    price_cents = cents(Decimal(str(selling_price)) * (100 - Decimal(str(discount_percent))) / 100, ROUND_FLOOR)
    proceeds = units * price_cents
    cost_cents = cents(unit_cost) if unit_cost is not None and isfinite(unit_cost) and unit_cost > 0 else None
    return {"units": units, "remaining_units": stock - units, "clearance_price": price_cents / 100,
            "gross_proceeds": proceeds / 100,
            "gross_contribution": (proceeds - units * cost_cents) / 100 if cost_cents is not None else None}
