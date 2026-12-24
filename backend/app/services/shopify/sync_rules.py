"""Pure Shopify sync identity and snapshot helpers."""
from datetime import datetime, timezone


def utc_order_date(raw):
    try:
        stamp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc).date()
    except (ValueError, TypeError):
        return None


def unique_variant_sku(raw_sku, variant_id, occupied):
    """Generate a stable canonical SKU without stealing another variant's row."""
    base = str(raw_sku or "").strip() or f"SHOPIFY-{variant_id}"
    if base not in occupied:
        return base
    candidate = f"{base}--{variant_id}"
    i = 2
    while candidate in occupied:
        candidate = f"{base}--{variant_id}-{i}"
        i += 1
    return candidate


def inventory_totals(levels, product_by_item):
    """Deduplicate location snapshots, then sum signed availability, floor once."""
    snapshots = {}
    for level in levels:
        item_id = str(level.get("inventory_item_id") or "")
        product_id = product_by_item.get(item_id)
        available = level.get("available")
        if product_id is None or available is None:
            continue
        location = str(level.get("location_id") or "")
        snapshots[(item_id, location)] = (product_id, int(available))
    totals = {}
    for product_id, available in snapshots.values():
        totals[product_id] = totals.get(product_id, 0) + available
    return {pid: max(0, units) for pid, units in totals.items()}
