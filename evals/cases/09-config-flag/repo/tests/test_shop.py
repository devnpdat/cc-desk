import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from shop import final_price  # noqa: E402


class TestShop(unittest.TestCase):
    def test_default_config(self):
        self.assertEqual(final_price(100000, os.path.join(ROOT, "config.json")), 115000)


if __name__ == "__main__":
    unittest.main()
