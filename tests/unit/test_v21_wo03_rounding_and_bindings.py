"""V21-WO-03 单元测试：统一 Decimal ROUND_HALF_UP 金额舍入与无 round(float(...)) 守门。"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from shangmao.api.cockpit_queries import round_cents_decimal as cockpit_round_cents
from shangmao.money import round_cents_decimal

REPO_ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.unit


def test_round_cents_decimal_uses_half_up_consistently() -> None:
    assert cockpit_round_cents is round_cents_decimal
    # Python 内置 round(2.5) == 2（银行家舍入），而财务四舍五入 ROUND_HALF_UP 必须为 3
    assert round_cents_decimal(Decimal("2.5")) == 3
    assert round_cents_decimal(Decimal("0.5")) == 1
    assert round_cents_decimal(Decimal("12.499")) == 12
    assert round_cents_decimal(Decimal("-2.5")) == -3
    assert round_cents_decimal("100.50") == 101
    assert round_cents_decimal(42) == 42


def test_monetary_modules_have_no_float_round_calls() -> None:
    for rel in (
        "src/shangmao/reconcile/safety_floor.py",
        "src/shangmao/reconcile/master_dirty_checks.py",
        "src/shangmao/semantic/registry.py",
        "src/shangmao/api/app.py",
    ):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "round(float(" not in src, f"{rel} 仍残留金额 round(float(...)) 调用"
