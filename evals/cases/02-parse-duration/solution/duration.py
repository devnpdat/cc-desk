"""Đổi chuỗi thời lượng sang giây."""
import re

_RE = re.compile(r"^\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?\s*$")


def parse_duration(text):
    m = _RE.match(text) if isinstance(text, str) else None
    if not m or not any(g is not None for g in m.groups()):
        raise ValueError(f"định dạng không hợp lệ: {text!r}")
    h, mi, s = (int(g) if g else 0 for g in m.groups())
    return h * 3600 + mi * 60 + s
