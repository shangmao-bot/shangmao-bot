"""WO-58 Track A 无损转译与跨轨数据契约单元测试。"""

from __future__ import annotations

import csv
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from shangmao.auth.viewer import COST_VISIBLE_ROLES, contains_sensitive_keys
from shangmao.connectors.adapters.dealer_bundle import build_standard_package_from_dealer_bundle
from shangmao.distill.contracts import (
    DistillHealthCheckItem,
    DistillHealthGateResult,
    ProductQuadrantPoint,
    RepAntiGamingSummary,
    StoreTriageRow,
    VisitCardItem,
)


def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def _sale(doc_no: str, store_id: str, store_name: str, **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "order_id": doc_no,
        "line_no": "1",
        "order_date": "2026-12-01",
        "store_id": store_id,
        "store_name": store_name,
        "sku_id": "SKU-1",
        "sku_name": "合成饮品",
        "category": "饮品",
        "quantity": "1",
        "amount": "10",
        "unit_price": "10",
        "cost_price": "8",
        "cost_amount": "8",
        "unit_basis": "箱",
    }
    row.update(extra)
    return row


def test_dealer_bundle_preserves_category_promo_and_return_kind(tmp_path: Path) -> None:
    long_category = "  烟酒店" + "业态" * 40
    _write_csv(
        tmp_path / "stores.csv",
        [
            {
                "store_id": "C-1",
                "store_name": "古城烟酒铺",
                "store_type": long_category,
                "area": "高原古城片区",
                "salesperson": "rep-1",
            },
            {"store_id": "C-2", "store_name": "环海餐馆", "store_type": ""},
        ],
    )
    _write_csv(
        tmp_path / "sales.csv",
        [
            _sale("SO-1", "C-1", "古城烟酒铺", business_attr="cX"),
            _sale("SO-2", "C-1", "古城烟酒铺", is_promo="true"),
            _sale("SO-3", "C-2", "环海餐馆", store_group="  餐饮门店  "),
            _sale("RG-1", "C-1", "古城烟酒铺", quantity="-1", amount="-10"),
            _sale(
                "RR-1",
                "C-1",
                "古城烟酒铺",
                quantity="0",
                amount="-3",
                bill_from="季度返利折扣",
            ),
            _sale("RP-1", "C-1", "古城烟酒铺", quantity="1", amount="-2"),
            _sale("RR-2", "C-1", "古城烟酒铺", quantity="0", amount="-1", bill_type="4"),
            _sale("RM-1", "C-1", "古城烟酒铺", quantity="-1", amount="-10", line_no="1"),
            _sale(
                "RM-1",
                "C-1",
                "古城烟酒铺",
                quantity="0",
                amount="-2",
                bill_from="季度返利折扣",
                line_no="2",
            ),
        ],
    )

    converted = build_standard_package_from_dealer_bundle(
        tmp_path, tenant_id="t-unit", source_system="neutral_erp"
    )
    tables = converted.package.tables
    customers = {row["external_code"]: row for row in tables["customers"]}
    assert customers["C-1"]["erp_category_raw"] == long_category.strip()[:64]
    assert customers["C-1"]["customer_role"] == "terminal"
    assert customers["C-2"]["erp_category_raw"] == "餐饮门店"

    promo_by_doc = {row["doc_no"]: row.get("is_promo_line", False)
                    for row in tables["sales_order_lines"]}
    assert promo_by_doc == {"SO-1": True, "SO-2": True, "SO-3": False}
    kinds = {row["doc_no"]: row["return_kind"] for row in tables["returns"]}
    assert kinds == {
        "RET-RG-1": "goods_return",
        "RET-RR-1": "rebate_discount",
        "RET-RP-1": "price_adjust",
        "RET-RR-2": "rebate_discount",
        "RET-RM-1": "goods_return",
    }
    assert "检测到混合退货折让单据，已按实物退货优先归类" in converted.disclosures


def test_distill_contracts_physically_remove_financial_keys() -> None:
    check = DistillHealthCheckItem(
        check_code="cost_coverage",
        status="pass",
        title="合成体检",
        detail="仅测试字段裁剪",
        metrics={"line_coverage": 1.0, "cost_cents": 800},
    )
    instances = [
        check,
        DistillHealthGateResult(
            tenant_id="t-unit",
            period_start=date(2026, 12, 1),
            period_end=date(2026, 12, 31),
            cost_trust_tier="book_verified",
            attribution_granularity="rep",
            checks=[check],
        ),
        ProductQuadrantPoint(
            product_id=1,
            sku="SKU-1",
            product_name="合成饮品",
            quadrant="star_pillar",
            monthly_sales_amount_cents=1000,
            gross_profit_cents=200,
            gross_margin=0.2,
        ),
        StoreTriageRow(
            customer_id=1,
            store_name="古城烟酒铺",
            triage_kind="peer_gap",
            at_risk_amount_cents=1000,
        ),
        VisitCardItem(
            customer_id=1,
            store_name="古城烟酒铺",
            card_kind="peer_gap",
            action_code="check_gap",
            basis_text="同群门店有进货记录",
            opening_pitch="最近这款周转怎么样？",
            expires_at=datetime(2026, 12, 31, tzinfo=timezone.utc),
        ),
        RepAntiGamingSummary(rep_user_id="rep-1", business_date=date(2026, 12, 1)),
    ]
    for instance in instances:
        public_payload = instance.to_dict(include_financial=False)
        assert contains_sensitive_keys(public_payload, "ops") == []
        assert contains_sensitive_keys(public_payload, "sales") == []

    financial = instances[2].to_dict(include_financial=True)
    assert financial["gross_profit_cents"] == 200
    assert "gross_profit_cents" not in instances[2].to_dict(include_financial=False)
    assert "at_risk_amount_cents" not in instances[3].to_dict(include_financial=False)
    assert frozenset({"boss", "finance", "admin"}) == COST_VISIBLE_ROLES
