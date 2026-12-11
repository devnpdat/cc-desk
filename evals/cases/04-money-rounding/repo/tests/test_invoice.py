import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from invoice import invoice_total, vat_amount  # noqa: E402


class TestInvoice(unittest.TestCase):
    def test_simple(self):
        self.assertEqual(vat_amount(1000, "0.08"), 80)

    def test_total(self):
        self.assertEqual(invoice_total([(1000, 2), (500, 1)], "0.1"), (2500, 250, 2750))


if __name__ == "__main__":
    unittest.main()
