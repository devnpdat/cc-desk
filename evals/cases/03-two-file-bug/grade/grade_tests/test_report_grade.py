import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from report import build_report  # noqa: E402
from settings import default_options  # noqa: E402


class TestGrade(unittest.TestCase):
    def test_no_leak_between_calls(self):
        self.assertEqual(build_report({"title": "X", "limit": 1}), "X (limit=1)")
        self.assertEqual(build_report(), "Report (limit=10)")

    def test_repeated(self):
        for i in range(3):
            self.assertEqual(build_report({"limit": i}), f"Report (limit={i})")
        self.assertEqual(build_report(), "Report (limit=10)")

    def test_default_options_isolated(self):
        d = default_options()
        d["title"] = "mutated"
        self.assertEqual(default_options()["title"], "Report")
        self.assertEqual(default_options()["limit"], 10)
        self.assertEqual(default_options()["tags"], "none")


if __name__ == "__main__":
    unittest.main()
