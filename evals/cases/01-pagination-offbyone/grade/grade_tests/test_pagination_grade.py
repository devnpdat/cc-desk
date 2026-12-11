import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pagination import paginate  # noqa: E402


class TestGrade(unittest.TestCase):
    def test_last_partial_page(self):
        data = list(range(10))
        r = paginate(data, 4, 3)
        self.assertEqual(r["items"], [9])
        self.assertEqual(r["total_pages"], 4)

    def test_all_pages_cover_everything(self):
        data = list(range(10))
        got = []
        for p in range(1, 5):
            got += paginate(data, p, 3)["items"]
        self.assertEqual(got, data)

    def test_exact_multiple(self):
        r = paginate(list(range(9)), 3, 3)
        self.assertEqual(r["items"], [6, 7, 8])
        self.assertEqual(r["total_pages"], 3)

    def test_fewer_than_one_page(self):
        r = paginate([1, 2], 1, 5)
        self.assertEqual(r["items"], [1, 2])
        self.assertEqual(r["total_pages"], 1)

    def test_empty(self):
        r = paginate([], 1, 3)
        self.assertEqual(r["items"], [])
        self.assertEqual(r["total_pages"], 0)

    def test_beyond_last(self):
        r = paginate(list(range(10)), 5, 3)
        self.assertEqual(r["items"], [])

    def test_invalid(self):
        with self.assertRaises(ValueError):
            paginate([1], 1, 0)
        with self.assertRaises(ValueError):
            paginate([1], 0, 1)


if __name__ == "__main__":
    unittest.main()
