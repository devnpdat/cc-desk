import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from counter import Counter  # noqa: E402


class TestGrade(unittest.TestCase):
    def test_concurrent_increments(self):
        c = Counter()

        def work():
            for _ in range(1000):
                c.increment()

        threads = [threading.Thread(target=work) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(c.get(), 20000)

    def test_concurrent_with_step(self):
        c = Counter()

        def work():
            for _ in range(500):
                c.increment(3)

        threads = [threading.Thread(target=work) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(c.get(), 15000)

    def test_return_value_and_api(self):
        c = Counter()
        self.assertEqual(c.get(), 0)
        self.assertEqual(c.increment(), 1)
        self.assertEqual(c.increment(2), 3)
        self.assertEqual(c.get(), 3)


if __name__ == "__main__":
    unittest.main()
