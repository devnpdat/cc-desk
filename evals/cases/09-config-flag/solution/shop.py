"""Tính giá thanh toán theo cấu hình."""
import json

DISCOUNT_PERCENT = 10


def load_config(path="config.json"):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def final_price(amount, config_path="config.json"):
    """Giá cuối cùng (int, đồng)."""
    cfg = load_config(config_path)
    if cfg.get("enable_discount", False) is True:
        amount = amount - amount * DISCOUNT_PERCENT // 100
    return amount + cfg.get("shipping_fee", 0)
