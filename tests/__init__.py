"""Chạy test không bao giờ gửi thông báo đẩy thật về điện thoại."""
import os

os.environ.setdefault("CCDESK_NO_PUSH", "1")
