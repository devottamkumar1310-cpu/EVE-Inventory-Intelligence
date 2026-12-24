"""Deterministic inventory estimates; no AI or external services required."""
from collections import defaultdict
from datetime import date, timedelta
from math import ceil, isfinite, sqrt
from statistics import pstdev


def daily_series_by_product(rows, as_of: date, window_days: int = 90):
    """Aggregate net units per product/day, then fill missing completed days.

    Start at the first observed record within the window, not before it.
    Missing dates after that first record are assumed to be zero net sales;
    incomplete imports and historical stockouts can still bias observed demand.
    """
    if window_days < 1:
        raise ValueError("window_days must be positive")
    start = as_of - timedelta(days=window_days)
    grouped = defaultdict(lambda: defaultdict(float))
    for product_id, day, quantity in rows:
        if start <= day < as_of and quantity is not None:
            grouped[product_id][day] += float(quantity)
    result = {}
    for product_id, days in grouped.items():
        first = min(days)
        result[product_id] = [
            max(0.0, days.get(first + timedelta(days=i), 0.0))
            for i in range((as_of - first).days)
        ]
    return result


def velocity(series):
    return {
        "avg": sum(series) / len(series) if series else 0.0,
        "std_dev": pstdev(series) if len(series) > 1 else 0.0,
    }


def replenishment(daily_demand, std_dev, lead_days, stock, buffer_days=5, service_level_factor=1.65):
    """Order up to lead-time coverage plus five days and statistical safety stock.

    No fabricated MOQ, purchase setup cost, or inbound purchase orders.
    """
    demand = max(0.0, daily_demand or 0.0)
    lead = max(0, lead_days or 0)
    stock = max(0, stock or 0)
    safety = ceil(max(0.0, service_level_factor) * max(0.0, std_dev or 0.0) * sqrt(lead)) if demand else 0
    point = ceil(demand * lead + safety)
    target = ceil(demand * (lead + buffer_days) + safety)
    quantity = max(0, target - stock) if demand > 0 and stock <= point else 0
    return safety, point, quantity


def positive_money(value):
    return float(value) if value is not None and isfinite(value) and value > 0 else None


def financial_exposure(daily_demand, lead_days, stock, unit_cost, selling_price):
    """Gross revenue exposure until earliest estimated delivery, not revenue saved."""
    stock = max(0, stock or 0)
    gap = max(0.0, max(0.0, daily_demand or 0) * max(0, lead_days or 0) - stock)
    cost, price = positive_money(unit_cost), positive_money(selling_price)
    return {
        "unmet_units": gap,
        "revenue_at_risk": round(gap * price, 2) if price is not None else None,
        "margin_at_risk": round(gap * max(0.0, price - cost), 2) if price is not None and cost is not None else None,
        "working_capital_locked": round(stock * cost, 2) if cost is not None else None,
    }
