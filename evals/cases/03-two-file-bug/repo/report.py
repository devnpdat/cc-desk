"""Dựng tiêu đề báo cáo."""
from settings import default_options


def build_report(overrides=None):
    opts = default_options()
    if overrides:
        opts.update(overrides)
    return f"{opts['title']} (limit={opts['limit']})"
