import unittest
from datetime import date
from app.services.shopify.sync_rules import inventory_totals, unique_variant_sku, utc_order_date
from app.services.shopify_mapper import ShopifyProductMapper, ShopifyOrderMapper


class ShopifySyncRegressionTests(unittest.TestCase):
    def test_variant_identity_overrides_duplicate_raw_sku(self):
        order = {"created_at": "2026-12-20T00:00:00Z", "line_items": [
            {"id": 1, "variant_id": 10, "sku": "TEE", "quantity": 2, "price": "10"},
            {"id": 2, "variant_id": 11, "sku": "TEE", "quantity": 3, "price": "10"},
        ]}
        rows = ShopifyOrderMapper.map_order(order, {"TEE": "wrong"}, {"10": "a", "11": "b"})
        self.assertEqual([(r["product_id"], r["quantity"]) for r in rows], [("a", 2), ("b", 3)])

    def test_blank_sku_resolves_by_variant(self):
        order = {"created_at": "2026-12-20T00:00:00Z", "line_items": [
            {"id": 1, "variant_id": 10, "sku": None, "quantity": 2, "price": "10"},
        ]}
        self.assertEqual(ShopifyOrderMapper.map_order(order, {}, {"10": "a"})[0]["product_id"], "a")
        products = ShopifyProductMapper.map_product({"id": 1, "variants": [{"id": 2, "sku": None}]})
        self.assertEqual(products[0]["sku"], "1-2")

    def test_unknown_variant_is_not_attributed_to_other_sku(self):
        order = {"created_at": "2026-12-20T00:00:00Z", "line_items": [
            {"id": 1, "variant_id": 999, "sku": "TEE", "quantity": 2}
        ]}
        self.assertEqual(ShopifyOrderMapper.map_order(order, {"TEE": "a"}, {"10": "a"}), [])

    def test_refund_to_zero_is_visible_for_restatement(self):
        order = {"created_at": "2026-12-20T00:00:00Z", "financial_status": "refunded",
                 "line_items": [{"id": 1, "variant_id": 10, "quantity": 2, "price": "10"}]}
        rows = ShopifyOrderMapper.map_order(order, {}, {"10": "a"})
        self.assertEqual([(r["quantity"], r["revenue"]) for r in rows], [(0, 0)])

    def test_partial_refund(self):
        order = {"created_at": "2026-12-20T00:00:00Z", "line_items": [
            {"id": 1, "variant_id": 10, "quantity": 5, "price": "10"}
        ], "refunds": [{"refund_line_items": [{"line_item_id": "1", "quantity": 2}]}]}
        self.assertEqual(ShopifyOrderMapper.map_order(order, {}, {"10": "a"})[0]["quantity"], 3)

    def test_utc_date_and_bad_date(self):
        self.assertEqual(utc_order_date("2026-12-20T23:30:00-05:00"), date(2026, 12, 21))
        self.assertIsNone(utc_order_date("bad"))
        self.assertEqual(ShopifyOrderMapper.map_order({"created_at": "bad"}, {}), [])

    def test_sku_collision(self):
        self.assertEqual(unique_variant_sku("TEE", "10", {"TEE"}), "TEE--10")
        self.assertEqual(unique_variant_sku("TEE", "10", {"TEE", "TEE--10"}), "TEE--10-2")

    def test_multi_location_signed_stock_and_dedup(self):
        levels = [
            {"inventory_item_id": "1", "location_id": "a", "available": 7},
            {"inventory_item_id": "1", "location_id": "b", "available": -2},
            {"inventory_item_id": "1", "location_id": "a", "available": 10},
            {"inventory_item_id": "2", "location_id": "a", "available": None},
        ]
        self.assertEqual(inventory_totals(levels, {"1": "p", "2": "q"}), {"p": 8})

if __name__ == "__main__":
    unittest.main()
