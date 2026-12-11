"""Tính VAT và tổng hoá đơn (VND, không có số lẻ)."""
from decimal import Decimal, ROUND_HALF_UP


def vat_amount(subtotal, rate):
    """VAT = subtotal * rate, làm tròn về số nguyên đồng."""
    r = rate if isinstance(rate, Decimal) else Decimal(str(rate))
    v = (Decimal(subtotal) * r).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return int(v)


def invoice_total(lines, rate):
    """lines: list (đơn_giá_nguyên, số_lượng). Trả (subtotal, vat, total)."""
    subtotal = sum(price * qty for price, qty in lines)
    vat = vat_amount(subtotal, rate)
    return subtotal, vat, subtotal + vat
