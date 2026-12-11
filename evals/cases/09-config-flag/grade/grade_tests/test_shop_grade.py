import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from shop import final_price  # noqa: E402


def write_cfg(d, data):
    p = os.path.join(d, "cfg.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f)
    return p


class TestGrade(unittest.TestCase):
    def test_repo_config_has_flag_false(self):
        with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertIn("enable_discount", cfg)
        self.assertIs(cfg["enable_discount"], False)
        self.assertEqual(cfg["shipping_fee"], 15000)
        self.assertEqual(cfg["currency"], "VND")

    def test_repo_config_default_no_discount(self):
        self.assertEqual(final_price(100000, os.path.join(ROOT, "config.json")), 115000)

    def test_flag_on(self):
        with tempfile.TemporaryDirectory() as d:
            p = write_cfg(d, {"shipping_fee": 15000, "enable_discount": True})
            self.assertEqual(final_price(100000, p), 90000 + 15000)
            self.assertEqual(final_price(99, p), 99 - 9 + 15000)
            self.assertEqual(final_price(0, p), 15000)
            self.assertIsInstance(final_price(12345, p), int)

    def test_flag_off(self):
        with tempfile.TemporaryDirectory() as d:
            p = write_cfg(d, {"shipping_fee": 5, "enable_discount": False})
            self.assertEqual(final_price(100, p), 105)

    def test_flag_missing_is_false(self):
        with tempfile.TemporaryDirectory() as d:
            p = write_cfg(d, {"shipping_fee": 5})
            self.assertEqual(final_price(100, p), 105)

    def test_shipping_not_discounted_and_optional(self):
        with tempfile.TemporaryDirectory() as d:
            p = write_cfg(d, {"enable_discount": True})
            self.assertEqual(final_price(200, p), 180)


if __name__ == "__main__":
    unittest.main()
