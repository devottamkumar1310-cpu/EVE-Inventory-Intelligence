"""Offline regressions for deterministic inventory estimates."""
import unittest
from datetime import date, timedelta

from app.fashion.inventory_math import (
    daily_series_by_product, velocity, replenishment, financial_exposure,
)
from app.fashion.demand_forecast import calculate_replenishment_metrics


class InventoryMathTests(unittest.TestCase):
    def test_daily_sales_include_zero_days_and_aggregate_transactions(self):
        as_of = date(2026, 12, 24)
        rows = [
            ("a", as_of - timedelta(days=5), 4),
            ("a", as_of - timedelta(days=5), 6),
            ("a", as_of - timedelta(days=2), 5),
        ]
        series = daily_series_by_product(rows, as_of)["a"]
        self.assertEqual(series, [10, 0, 0, 5, 0])
        self.assertEqual(velocity(series)["avg"], 3)

    def test_returns_are_netted_and_floor_at_zero(self):
        as_of = date(2026, 12, 24)
        yesterday = as_of - timedelta(days=1)
        series = daily_series_by_product([
            ("a", yesterday, 5), ("a", yesterday, -8),
            ("b", yesterday, 3),
        ], as_of)
        self.assertEqual(series, {"a": [0], "b": [3]})

    def test_excludes_current_partial_day_and_outside_window(self):
        as_of = date(2026, 12, 24)
        series = daily_series_by_product([
            ("a", as_of - timedelta(days=91), 1000),
            ("a", as_of - timedelta(days=2), 4),
            ("a", as_of, 1000), ("a", as_of + timedelta(days=1), 1000),
        ], as_of)
        self.assertEqual(series["a"], [4, 0])

    def test_no_fabricated_history(self):
        self.assertEqual(daily_series_by_product([], date(2026, 12, 24)), {})
        self.assertEqual(velocity([]), {"avg": 0, "std_dev": 0})

    def test_no_purchase_without_demand(self):
        self.assertEqual(replenishment(0, 0, 14, 0), (0, 0, 0))
        self.assertEqual(calculate_replenishment_metrics(0, 0, 14, 0)["recommended_reorder_qty"], 0)

    def test_replenishment_subtracts_on_hand_and_no_invented_moq(self):
        self.assertEqual(replenishment(5, 0, 10, 20), (0, 50, 55))
        self.assertEqual(replenishment(.1, 0, 10, 0), (0, 1, 2))
        self.assertEqual(calculate_replenishment_metrics(5, 0, 10, 20)["recommended_reorder_qty"], 55)

    def test_no_order_when_above_reorder_point(self):
        self.assertEqual(replenishment(5, 0, 10, 51)[2], 0)

    def test_safety_stock_increases_with_variance(self):
        self.assertGreater(replenishment(5, 2, 10, 20)[0], 0)

    def test_exposure_only_counts_uncovered_demand(self):
        result = financial_exposure(5, 10, 20, 20, 40)
        self.assertEqual(result, {"unmet_units": 30, "revenue_at_risk": 1200,
                                  "margin_at_risk": 600, "working_capital_locked": 400})

    def test_no_exposure_when_stock_covers_lead_time(self):
        self.assertEqual(financial_exposure(5, 10, 50, 20, 40)["revenue_at_risk"], 0)

    def test_missing_financial_inputs_are_not_invented(self):
        result = financial_exposure(5, 10, 20, 0, 40)
        self.assertEqual(result["revenue_at_risk"], 1200)
        self.assertIsNone(result["margin_at_risk"])
        self.assertIsNone(result["working_capital_locked"])
        self.assertIsNone(financial_exposure(5, 10, 20, 20, 0)["revenue_at_risk"])

    def test_negative_margin_does_not_create_positive_margin_exposure(self):
        self.assertEqual(financial_exposure(5, 10, 0, 50, 40)["margin_at_risk"], 0)


if __name__ == "__main__":
    unittest.main()
