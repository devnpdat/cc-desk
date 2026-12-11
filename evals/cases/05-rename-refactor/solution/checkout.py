"""Thanh toán."""
import pricing


def checkout(items, shipping, discount=0):
    goods = pricing.calculate_total([i["price"] * i["qty"] for i in items], discount)
    return {"goods": goods, "shipping": shipping, "total": pricing.calculate_total([goods, shipping])}
