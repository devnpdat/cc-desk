import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from orders import create_order  # noqa: E402


class TestOrders(unittest.TestCase):
    def test_ok(self):
        r = create_order([{"sku": "A1", "qty": 2}, {"sku": "C3", "qty": 1}])
        self.assertTrue(r["ok"])
        self.assertEqual(r["total"], 240)

    def test_empty(self):
        self.assertEqual(create_order([]), {"ok": False, "error": "ERR_EMPTY_ITEMS"})


if __name__ == "__main__":
    unittest.main()
