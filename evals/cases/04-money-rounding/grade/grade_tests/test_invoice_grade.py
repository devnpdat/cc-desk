import os
import sys
import unittest
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from invoice import invoice_total, vat_amount  # noqa: E402


class TestGrade(unittest.TestCase):
    def test_half_up_cases(self):
        cases = [
            (25, "0.1", 3),      # 2.5 -> 3
            (50, "0.01", 1),     # 0.5 -> 1
            (15, "0.1", 2),      # 1.5 -> 2
            (5, "0.1", 1),       # 0.5 -> 1
            (35, "0.1", 4),      # 3.5 -> 4
            (1005, "0.001", 1),  # 1.005 -> 1
            (1050, "0.08", 84),
            (0, "0.1", 0),
            (10, "0", 0),
        ]
        for sub, rate, want in cases:
            with self.subTest(sub=sub, rate=rate):
                got = vat_amount(sub, rate)
                self.assertEqual(got, want)
                self.assertIsInstance(got, int)

    def test_decimal_rate(self):
        self.assertEqual(vat_amount(25, Decimal("0.1")), 3)

    def test_large_amount_exact(self):
        # 123456789012 * 0.08 = 9876543120.96 -> 9876543121
        self.assertEqual(vat_amount(123456789012, "0.08"), 9876543121)
        # float mất chính xác ở đây: 999999999999 * 0.1 = 99999999999.9
        self.assertEqual(vat_amount(999999999999, "0.1"), 100000000000)

    def test_invoice_total(self):
        self.assertEqual(invoice_total([(25, 1)], "0.1"), (25, 3, 28))
        self.assertEqual(invoice_total([(10, 5), (5, 1)], "0.1"), (55, 6, 61))
        self.assertEqual(invoice_total([], "0.1"), (0, 0, 0))
        s, v, t = invoice_total([(7, 3)], "0.05")  # 21*0.05=1.05 -> 1
        self.assertEqual((s, v, t), (21, 1, 22))


if __name__ == "__main__":
    unittest.main()
