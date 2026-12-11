import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from report import build_report  # noqa: E402


class TestReport(unittest.TestCase):
    def test_default(self):
        self.assertEqual(build_report(), "Report (limit=10)")

    def test_override_single_call(self):
        self.assertEqual(build_report({"title": "A"}), "A (limit=10)")


if __name__ == "__main__":
    unittest.main()
