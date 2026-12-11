"""Tính tổng tiền."""


def calc(prices, discount=0):
    """Tổng giá trừ giảm giá (số nguyên đồng), không âm."""
    total = sum(prices) - discount
    return max(total, 0)
