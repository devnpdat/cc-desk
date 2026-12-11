import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from counter import Counter  # noqa: E402


class TestCounter(unittest.TestCase):
    def test_single_thread(self):
        c = Counter()
        c.increment()
        c.increment(4)
        self.assertEqual(c.get(), 5)


if __name__ == "__main__":
    unittest.main()
