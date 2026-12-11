import os
import sys
import unittest
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from vntime import today_vn  # noqa: E402

UTC = timezone.utc


class TestGrade(unittest.TestCase):
    def test_utc_evening_is_next_day_in_vn(self):
        self.assertEqual(today_vn(datetime(2026, 12, 3, 18, 0, tzinfo=UTC)), date(2026, 12, 4))

    def test_boundary_17_00_utc(self):
        self.assertEqual(today_vn(datetime(2026, 12, 3, 16, 59, 59, tzinfo=UTC)), date(2026, 12, 3))
        self.assertEqual(today_vn(datetime(2026, 12, 3, 17, 0, 0, tzinfo=UTC)), date(2026, 12, 4))

    def test_year_end(self):
        self.assertEqual(today_vn(datetime(2026, 12, 31, 20, 0, tzinfo=UTC)), date(2027, 1, 1))

    def test_other_tz_input(self):
        us = timezone(timedelta(hours=-5))
        # 2026-12-03 20:00 UTC-5 = 2026-12-04 01:00 UTC = 08:00 VN ngày 4
        self.assertEqual(today_vn(datetime(2026, 12, 3, 20, 0, tzinfo=us)), date(2026, 12, 4))
        # 2026-12-03 23:30 UTC+9 = 21:30 VN ngày 3
        jp = timezone(timedelta(hours=9))
        self.assertEqual(today_vn(datetime(2026, 12, 3, 23, 30, tzinfo=jp)), date(2026, 12, 3))

    def test_result_is_plain_date(self):
        r = today_vn(datetime(2026, 6, 1, 0, 0, tzinfo=UTC))
        self.assertEqual(type(r), date)
        self.assertEqual(r, date(2026, 6, 1))

    def test_default_now_works(self):
        r = today_vn()
        delta = abs((r - datetime.now(timezone(timedelta(hours=7))).date()).days)
        self.assertLessEqual(delta, 1)


if __name__ == "__main__":
    unittest.main()
