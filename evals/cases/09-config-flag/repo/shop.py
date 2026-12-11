"""Tính giá thanh toán theo cấu hình."""
import json


def load_config(path="config.json"):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def final_price(amount, config_path="config.json"):
    """Giá cuối cùng (int, đồng)."""
    cfg = load_config(config_path)
    return amount + cfg.get("shipping_fee", 0)
