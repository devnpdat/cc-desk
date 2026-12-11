"""Tạo đơn hàng."""

CATALOG = {"A1": 100, "B2": 250, "C3": 40}

ERR_EMPTY_ITEMS = "ERR_EMPTY_ITEMS"
ERR_NEG_QTY = "ERR_NEG_QTY"
ERR_UNKNOWN_SKU = "ERR_UNKNOWN_SKU"


def _fail(code):
    return {"ok": False, "error": code}


def create_order(items, catalog=None):
    catalog = CATALOG if catalog is None else catalog
    if not items:
        return _fail(ERR_EMPTY_ITEMS)
    for it in items:
        if it["sku"] not in catalog:
            return _fail(ERR_UNKNOWN_SKU)
        if it["qty"] < 0:
            return _fail(ERR_NEG_QTY)
    lines = []
    total = 0
    for it in items:
        amount = catalog[it["sku"]] * it["qty"]
        lines.append({"sku": it["sku"], "qty": it["qty"], "amount": amount})
        total += amount
    return {"ok": True, "lines": lines, "total": total}
