import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cart import cart_total  # noqa: E402
from checkout import checkout  # noqa: E402


class TestBasic(unittest.TestCase):
    def test_cart(self):
        self.assertEqual(cart_total([{"price": 10, "qty": 2}], 5), 15)

    def test_checkout(self):
        r = checkout([{"price": 10, "qty": 2}], 3)
        self.assertEqual(r, {"goods": 20, "shipping": 3, "total": 23})


if __name__ == "__main__":
    unittest.main()
