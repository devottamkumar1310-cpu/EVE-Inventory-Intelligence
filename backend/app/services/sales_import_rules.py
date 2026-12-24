"""Classify incoming daily aggregates without guessing transaction identity."""


def snapshot_decision(existing_qty, existing_revenue, incoming_qty, incoming_revenue):
    if existing_qty is None:
        return "insert"
    if existing_qty == incoming_qty and abs(existing_revenue - incoming_revenue) <= 0.01:
        return "unchanged"
    return "conflict"
