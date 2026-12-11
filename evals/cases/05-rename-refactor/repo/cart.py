"""Giỏ hàng."""
from pricing import calc


def cart_total(items, discount=0):
    return calc([i["price"] * i["qty"] for i in items], discount)
