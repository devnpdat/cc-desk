"""Tính VAT và tổng hoá đơn (VND, không có số lẻ)."""


def vat_amount(subtotal, rate):
    """VAT = subtotal * rate, làm tròn về số nguyên đồng."""
    return int(round(subtotal * float(rate)))


def invoice_total(lines, rate):
    """lines: list (đơn_giá_nguyên, số_lượng). Trả (subtotal, vat, total)."""
    subtotal = sum(price * qty for price, qty in lines)
    vat = vat_amount(subtotal, rate)
    return subtotal, vat, subtotal + vat
