import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from orders import create_order  # noqa: E402


def err(code):
    return {"ok": False, "error": code}


class TestGrade(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(create_order([]), err("ERR_EMPTY_ITEMS"))

    def test_unknown_sku(self):
        self.assertEqual(create_order([{"sku": "ZZ", "qty": 1}]), err("ERR_UNKNOWN_SKU"))
        self.assertEqual(
            create_order([{"sku": "A1", "qty": 1}, {"sku": "ZZ", "qty": 1}]),
            err("ERR_UNKNOWN_SKU"),
        )

    def test_neg_qty(self):
        self.assertEqual(create_order([{"sku": "A1", "qty": -1}]), err("ERR_NEG_QTY"))
        self.assertEqual(
            create_order([{"sku": "A1", "qty": 2}, {"sku": "B2", "qty": -5}]),
            err("ERR_NEG_QTY"),
        )

    def test_unknown_sku_takes_precedence_on_same_line(self):
        self.assertEqual(create_order([{"sku": "ZZ", "qty": -1}]), err("ERR_UNKNOWN_SKU"))

    def test_custom_catalog(self):
        self.assertEqual(create_order([{"sku": "A1", "qty": 1}], {"X": 1}), err("ERR_UNKNOWN_SKU"))
        r = create_order([{"sku": "X", "qty": 3}], {"X": 7})
        self.assertEqual(r["total"], 21)

    def test_valid_unchanged(self):
        r = create_order([{"sku": "A1", "qty": 2}, {"sku": "B2", "qty": 1}])
        self.assertTrue(r["ok"])
        self.assertEqual(r["total"], 450)
        self.assertEqual(
            r["lines"],
            [{"sku": "A1", "qty": 2, "amount": 200}, {"sku": "B2", "qty": 1, "amount": 250}],
        )

    def test_zero_qty_is_accepted(self):
        r = create_order([{"sku": "A1", "qty": 0}])
        self.assertTrue(r["ok"])
        self.assertEqual(r["total"], 0)


if __name__ == "__main__":
    unittest.main()
