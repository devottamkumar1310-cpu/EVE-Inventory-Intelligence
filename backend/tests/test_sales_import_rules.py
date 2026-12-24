import unittest
from app.services.sales_import_rules import snapshot_decision, validate_master_rows
import pandas as pd


class ImportRulesTests(unittest.TestCase):
    def test_new_snapshot(self):
        self.assertEqual(snapshot_decision(None, 0, 5, 100), "insert")

    def test_replayed_snapshot(self):
        self.assertEqual(snapshot_decision(5, 100, 5, 100), "unchanged")

    def test_conflicting_quantity_or_revenue(self):
        self.assertEqual(snapshot_decision(5, 100, 8, 160), "conflict")
        self.assertEqual(snapshot_decision(5, 100, 5, 101), "conflict")

    def test_zero_sales_is_not_absent(self):
        self.assertEqual(snapshot_decision(0, 0, 0, 0), "unchanged")
        self.assertEqual(snapshot_decision(0, 0, 1, 10), "conflict")


    def test_master_rejects_invalid_data_before_any_write(self):
        df = pd.DataFrame([{"sku": "A", "quantity": 1.5, "unit_cost": float("inf"),
                            "date": "not a date", "sales_quantity": 2}])
        self.assertEqual({e["column"] for e in validate_master_rows(df)}, {"quantity", "unit_cost", "date"})

    def test_stock_is_not_sales(self):
        df = pd.DataFrame([{"sku": "A", "quantity": 5, "date": "2026-12-01"}])
        self.assertEqual([e["column"] for e in validate_master_rows(df)], ["sales_quantity"])

    def test_missing_date_and_sku(self):
        df = pd.DataFrame([{"sku": None, "sales_quantity": 5}])
        self.assertEqual({e["column"] for e in validate_master_rows(df)}, {"date", "sku"})

    def test_valid_stock_and_sales_distinction(self):
        df = pd.DataFrame([{"sku": "A", "quantity": 5, "sales_quantity": 3,
                            "date": "2024-01-01", "unit_cost": 20.0}])
        self.assertEqual(validate_master_rows(df), [])


if __name__ == "__main__":
    unittest.main()
