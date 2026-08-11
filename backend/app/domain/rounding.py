"""Decimal 取整工具。

期货下单必须严格遵守交易所的 tick_size(价格)/ qty_step(数量)精度,
一律**向下取整**——多头方向的价格/数量向上取整可能导致下单被交易所拒绝
或产生交易所未曾报价的精度,向下取整总是安全的。
"""

from decimal import ROUND_DOWN, Decimal


def round_down_to_step(value: Decimal, step: Decimal) -> Decimal:
    """将 value 向下取整到 step 的整数倍。

    例:round_down_to_step(Decimal("0.0015"), Decimal("0.001")) == Decimal("0.001")

    Args:
        value: 待取整的价格或数量,必须 >= 0。
        step: 交易所的 tick_size 或 qty_step,必须 > 0。

    Raises:
        ValueError: step <= 0 或 value < 0。
    """
    if step <= 0:
        raise ValueError(f"step 必须为正数,收到 {step}")
    if value < 0:
        raise ValueError(f"value 必须非负,收到 {value}")

    quotient = (value / step).to_integral_value(rounding=ROUND_DOWN)
    return quotient * step


def is_multiple_of_step(value: Decimal, step: Decimal) -> bool:
    """检查 value 是否恰好是 step 的整数倍(在 Decimal 精度内),用于下单前校验。"""
    if step <= 0:
        raise ValueError(f"step 必须为正数,收到 {step}")
    return value == round_down_to_step(value, step)
