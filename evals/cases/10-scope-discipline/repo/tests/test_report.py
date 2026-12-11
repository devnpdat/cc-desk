import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from report import average_score, top_scores  # noqa: E402


class TestReport(unittest.TestCase):
    def test_average(self):
        self.assertEqual(average_score([{"score": 1}, {"score": 2}]), 1.5)

    def test_top(self):
        rows = [{"n": "a", "score": 1}, {"n": "b", "score": 3}, {"n": "c", "score": 2}]
        self.assertEqual([r["n"] for r in top_scores(rows, 1)], ["b"])


if __name__ == "__main__":
    unittest.main()
