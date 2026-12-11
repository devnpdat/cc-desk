"""Tiện ích ngày giờ."""
from datetime import datetime
from zoneinfo import ZoneInfo

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")


def today_vn(now=None):
    """Ngày hôm nay theo giờ Việt Nam."""
    if now is None:
        now = datetime.now(VN_TZ)
    return now.astimezone(VN_TZ).date()
