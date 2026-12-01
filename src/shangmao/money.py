"""确定性整数分金额舍入工具（Decimal + ROUND_HALF_UP，消除 Python round()/float() ±1 分差异）。"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal


def round_cents_decimal(value: Decimal | int | str) -> int:
    """将精确金额（分，可含小数位）按四舍五入 ROUND_HALF_UP 规整为整数分。"""
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    return int(dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
