import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from vntime import today_vn  # noqa: E402


class TestVnTime(unittest.TestCase):
    def test_returns_date(self):
        self.assertTrue(hasattr(today_vn(), "year"))


if __name__ == "__main__":
    unittest.main()
