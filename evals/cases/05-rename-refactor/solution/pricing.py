"""Tính tổng tiền."""
import warnings


def calculate_total(prices, discount=0):
    """Tổng giá trừ giảm giá (số nguyên đồng), không âm."""
    total = sum(prices) - discount
    return max(total, 0)


def calc(prices, discount=0):
    """Tên cũ, giữ để tương thích."""
    warnings.warn("calc() đã đổi tên thành calculate_total()", DeprecationWarning, stacklevel=2)
    return calculate_total(prices, discount)
