"""Thanh toán."""
import pricing


def checkout(items, shipping, discount=0):
    goods = pricing.calc([i["price"] * i["qty"] for i in items], discount)
    return {"goods": goods, "shipping": shipping, "total": pricing.calc([goods, shipping])}
