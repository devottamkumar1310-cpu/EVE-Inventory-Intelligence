import unittest
from app.services.sales_import_rules import snapshot_decision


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


if __name__ == "__main__":
    unittest.main()
