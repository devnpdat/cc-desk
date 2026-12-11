"""Giỏ hàng."""
from pricing import calculate_total


def cart_total(items, discount=0):
    return calculate_total([i["price"] * i["qty"] for i in items], discount)
