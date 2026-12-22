"""确定性整数分金额舍入工具（Decimal + ROUND_HALF_UP，消除 Python round()/float() ±1 分差异）。"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation


def round_cents_decimal(value: Decimal | int | str) -> int:
    """将精确金额（分，可含小数位）按四舍五入 ROUND_HALF_UP 规整为整数分。"""
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    return int(dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


class CumulativeCents:
    """按调用方的稳定顺序累计精确金额，分项只取相邻两次取整值之差。"""

    def __init__(self) -> None:
        self.exact = Decimal(0)
        self.cents = 0

    def add(self, amount: Decimal) -> int:
        previous = self.cents
        self.exact += amount
        self.cents = round_cents_decimal(self.exact)
        return self.cents - previous


def scenario_yuan_to_cents(value: Decimal | int | float | str) -> int:
    if isinstance(value, bool):
        raise ValueError("情景授信金额无效")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("情景授信金额无效") from exc
    if not dec.is_finite() or dec < 0 or dec > Decimal(10_000_000_000):
        raise ValueError("情景授信金额超出允许范围")
    return round_cents_decimal(dec * Decimal(100))
