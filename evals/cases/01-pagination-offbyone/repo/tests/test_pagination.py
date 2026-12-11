import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pagination import paginate  # noqa: E402


class TestPaginate(unittest.TestCase):
    def test_exact_multiple(self):
        r = paginate(list(range(9)), 2, 3)
        self.assertEqual(r["items"], [3, 4, 5])
        self.assertEqual(r["total_pages"], 3)

    def test_bad_args(self):
        with self.assertRaises(ValueError):
            paginate([1], 0, 3)


if __name__ == "__main__":
    unittest.main()
