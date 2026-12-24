import unittest
from app.fashion.purchase_planning import allocate_budget, change_order, clearance_scenario


def candidate(sku, cost, price, need, inbound=0):
    return {"sku": sku, "unit_cost": cost, "selling_price": price,
            "suggested_qty": need, "inbound_qty": inbound}


class PurchasingTests(unittest.TestCase):
    def test_budget_and_margin_priority(self):
        result = allocate_budget([candidate("a", 10, 20, 5), candidate("b", 5, 20, 4)], 35)
        self.assertEqual([(r["sku"], r["quantity"]) for r in result["lines"]], [("b", 4), ("a", 1)])
        self.assertEqual(result["spent"], 30)
        self.assertEqual(result["remaining"], 5)

    def test_missing_cost_or_no_margin_excluded(self):
        result = allocate_budget([candidate("a", 0, 20, 5), candidate("b", 10, 9, 4)], 100)
        self.assertEqual(len(result["excluded"]), 2)
        self.assertEqual(result["spent"], 0)

    def test_reserved_purchase_orders_reduce_need(self):
        result = allocate_budget([candidate("a", 10, 20, 5, 3)], 100)
        self.assertEqual(result["lines"][0]["quantity"], 2)
        self.assertEqual(allocate_budget([candidate("a", 10, 20, 5, 6)], 100)["lines"], [])

    def test_rounding_never_exceeds_cap(self):
        result = allocate_budget([candidate("a", 0.333, 2, 10)], 1)
        self.assertEqual(result["lines"][0]["quantity"], 2)
        self.assertEqual(result["spent"], .68)

    def test_clearance_is_scenario_and_handles_unknown_cost(self):
        result = clearance_scenario(100, 20, 40, 25, 50)
        self.assertEqual(result["units"], 50)
        self.assertEqual(result["gross_proceeds"], 1500)
        self.assertEqual(result["gross_contribution"], 500)
        self.assertIsNone(clearance_scenario(100, 0, 40, 25, 50)["gross_contribution"])
        self.assertIsNone(clearance_scenario(100, 20, 0, 25, 50)["gross_proceeds"])

    def test_order_lifecycle(self):
        lines = [{"product_id": "a", "quantity": 5, "received_qty": 0}]
        status, lines = change_order("draft", lines, "ordered")
        self.assertEqual(status, "ordered")
        status, lines = change_order(status, lines, "receive", {"a": 2})
        self.assertEqual(status, "partial")
        status, repeated = change_order(status, lines, "receive", {"a": 2})
        self.assertEqual(repeated, lines)
        status, lines = change_order(status, lines, "receive", {"a": 5})
        self.assertEqual(status, "received")
        self.assertEqual(lines[0]["received_qty"], 5)

    def test_invalid_receipts_cancel_and_unknown_product(self):
        lines = [{"product_id": "a", "quantity": 5, "received_qty": 2}]
        for receipts in ({"a": 6}, {"a": 1}, {"b": 1}):
            with self.assertRaises(ValueError):
                change_order("partial", lines, "receive", receipts)
        with self.assertRaises(ValueError):
            change_order("partial", lines, "cancel")
        with self.assertRaises(ValueError):
            change_order("draft", lines, "receive", {"a": 3})

if __name__ == "__main__":
    unittest.main()
