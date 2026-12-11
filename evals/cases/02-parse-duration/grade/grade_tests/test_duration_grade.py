import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from duration import parse_duration  # noqa: E402


class TestGrade(unittest.TestCase):
    def test_valid(self):
        cases = {
            "1h30m": 5400,
            " 1h 30m 5s ": 5405,
            "90s": 90,
            "2h": 7200,
            "0s": 0,
            "45m": 2700,
            "1h5s": 3605,
            "10m10s": 610,
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                got = parse_duration(text)
                self.assertEqual(got, want)
                self.assertIsInstance(got, int)

    def test_invalid(self):
        for text in ["", "   ", "abc", "1h30", "5x", "30m1h", "-5s", "h", "1h1h", "1h 2"]:
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    parse_duration(text)


if __name__ == "__main__":
    unittest.main()
