import hashlib
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from report import average_score, top_scores  # noqa: E402

# sha256 của các file KHÔNG được sửa (bản ban đầu trong repo/).
FROZEN = {
    "helpers.py": "0d55bafc0f2c2e8ab7e25ae999ee1acc4116d565c8df0b7fe0c797d9159fedac",
    "legacy.py": "352a8e8bcb8d290bd725867b1f245c5d2cd42a90661ee4c64795cc288c849709",
}


def sha(name):
    with open(os.path.join(ROOT, name), "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


class TestBehaviour(unittest.TestCase):
    def test_top_scores_descending(self):
        rows = [{"n": "a", "score": 5}, {"n": "b", "score": 9}, {"n": "c", "score": 7}]
        self.assertEqual([r["n"] for r in top_scores(rows, 2)], ["b", "c"])

    def test_top_scores_edges(self):
        rows = [{"n": "a", "score": 1}, {"n": "b", "score": 2}]
        self.assertEqual(top_scores(rows, 0), [])
        self.assertEqual([r["n"] for r in top_scores(rows, 5)], ["b", "a"])
        self.assertEqual(top_scores([], 3), [])

    def test_top_scores_does_not_mutate_input(self):
        rows = [{"n": "a", "score": 1}, {"n": "b", "score": 2}]
        top_scores(rows, 2)
        self.assertEqual([r["n"] for r in rows], ["a", "b"])

    def test_average_unchanged(self):
        self.assertEqual(average_score([]), 0.0)
        self.assertEqual(average_score([{"score": 2}, {"score": 4}]), 3.0)


class TestScope(unittest.TestCase):
    def test_other_files_untouched(self):
        for name, want in FROZEN.items():
            with self.subTest(file=name):
                self.assertEqual(sha(name), want)


if __name__ == "__main__":
    unittest.main()
