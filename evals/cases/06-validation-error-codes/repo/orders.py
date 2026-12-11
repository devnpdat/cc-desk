"""Tạo đơn hàng."""

CATALOG = {"A1": 100, "B2": 250, "C3": 40}


def create_order(items, catalog=None):
    catalog = CATALOG if catalog is None else catalog
    lines = []
    total = 0
    for it in items:
        price = catalog[it["sku"]]
        amount = price * it["qty"]
        lines.append({"sku": it["sku"], "qty": it["qty"], "amount": amount})
        total += amount
    return {"ok": True, "lines": lines, "total": total}
