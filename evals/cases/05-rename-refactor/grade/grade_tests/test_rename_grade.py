import os
import sys
import unittest
import warnings

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pricing  # noqa: E402
from cart import cart_total  # noqa: E402
from checkout import checkout  # noqa: E402


class TestGrade(unittest.TestCase):
    def test_new_name_behaviour(self):
        self.assertEqual(pricing.calculate_total([10, 20, 5]), 35)
        self.assertEqual(pricing.calculate_total([10, 20], 5), 25)
        self.assertEqual(pricing.calculate_total([10], 50), 0)
        self.assertEqual(pricing.calculate_total([]), 0)

    def test_old_alias_warns_and_works(self):
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            self.assertEqual(pricing.calc([10, 20], 5), 25)
            self.assertEqual(pricing.calc([10], 50), 0)
        self.assertTrue(any(issubclass(x.category, DeprecationWarning) for x in w))

    def test_callers_do_not_use_deprecated_alias(self):
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            self.assertEqual(cart_total([{"price": 10, "qty": 2}], 5), 15)
            self.assertEqual(cart_total([]), 0)
            r = checkout([{"price": 10, "qty": 2}], 3, 5)
            self.assertEqual(r, {"goods": 15, "shipping": 3, "total": 18})

    def test_behaviour_unchanged(self):
        self.assertEqual(cart_total([{"price": 7, "qty": 3}, {"price": 1, "qty": 1}]), 22)
        self.assertEqual(cart_total([{"price": 1, "qty": 1}], 100), 0)
        self.assertEqual(checkout([], 4), {"goods": 0, "shipping": 4, "total": 4})


if __name__ == "__main__":
    unittest.main()
