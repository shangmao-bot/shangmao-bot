"""WO-63 Task 6：ROI 真库控制数、门店消歧与倒挂归并契约。"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import text

from shangmao.finance.v2_wave1 import upsert_v2_fee_entry
from shangmao.mcp_server import tools as mcp_tools
from tests.contract.test_v2_wave1_finance import (
    _insert_order_with_line,
    _seed_sales_world,
)
from tests.contract.test_wo60_mcp_tools_rls_contract import (
    _insert_sales_line,
    _seed_wo60,
    _toolset,
)
from tests.fixtures.roi_coverage import cover_roi_windows

pytestmark = pytest.mark.contract

_CAMPAIGN = "CAMP-WO63-T6"


def _seed_roi_world(seed: Any, as_role: Any, *, with_fees: bool = True) -> dict[str, Any]:
    tenant_id = str(seed.tenant_id)
    with seed.session() as session:
        batch_id, customer_id, product_id, zero_cost_product_id = _seed_sales_world(
            session, tenant_id, "wo63t6"
        )
        for doc_no, biz_date, qty in (
            ("SO-WO63-BASE", "2026-10-05", 10),
            ("SO-WO63-CAMP", "2026-11-03", 20),
            ("SO-WO63-REVIEW", "2026-11-07", 8),
        ):
            _insert_order_with_line(
                session,
                tenant_id,
                batch_id,
                customer_id,
                product_id,
                doc_no=doc_no,
                biz_date=biz_date,
                qty=qty,
                unit_price_cents=1_000,
            )
        session.commit()
    if with_fees:
        with as_role(tenant_id, "fin-wo63-t6", "finance") as session:
            upsert_v2_fee_entry(
                session,
                tenant_id,
                "2026-11",
                "合成活动费用方",
                "合成端架费",
                advanced_cents=1_500,
                confirmed_comp_cents=500,
                campaign_id=_CAMPAIGN,
                voucher_no="V-WO63-T6",
                voucher_amount_cents=500,
                evidence_status="complete",
                unique_offset_target="platform_or_promo_expense",
            )
    return {
        "tenant_id": tenant_id,
        "batch_id": batch_id,
        "customer_id": customer_id,
        "product_id": product_id,
        "zero_cost_product_id": zero_cost_product_id,
    }


def _roi_args(world: dict[str, Any]) -> dict[str, Any]:
    return {
        "analysis_scope": "self_funded_campaign",
        "campaign_id": _CAMPAIGN,
        "campaign_start": "2026-11-01",
        "campaign_end": "2026-11-05",
        "baseline_start": "2026-10-01",
        "baseline_end": "2026-10-10",
        "t_plus_days": 3,
        "product_ids": [world["product_id"]],
        "customer_ids": [world["customer_id"]],
    }


def test_roi_complete_evidence_matches_independent_sql_python_control(
    seed: Any, as_role: Any, tmp_path: Path
) -> None:
    world = _seed_roi_world(seed, as_role)
    tenant_id = world["tenant_id"]
    with seed.session() as session, session.begin():
        cover_roi_windows(session, tenant_id, world["batch_id"])
    result = _toolset(tenant_id, "boss", tmp_path).get_roi_analysis(**_roi_args(world))
    data = result["data"]

    with seed.session() as session:
        control_rows = session.execute(
            text(
                """
                SELECT o.doc_no,
                       SUM(l.trade_qty * l.trade_unit_price_cents
                           - l.base_qty * l.unit_cost_cents)::BIGINT AS gp_cents
                FROM std_sales_orders o
                JOIN std_sales_order_lines l
                  ON l.tenant_id = o.tenant_id AND l.order_id = o.order_id
                WHERE o.tenant_id = :t AND o.doc_no IN ('SO-WO63-BASE', 'SO-WO63-REVIEW')
                GROUP BY o.doc_no
                """
            ),
            {"t": tenant_id},
        ).mappings().all()
        investment = session.execute(
            text(
                """
                SELECT COALESCE(SUM(advanced_cents), 0)
                       - COALESCE(SUM(confirmed_comp_cents), 0)
                FROM fin_fee_ledger
                WHERE tenant_id = :t AND campaign_id = :c AND NOT is_shared_ka_fee
                """
            ),
            {"t": tenant_id, "c": _CAMPAIGN},
        ).scalar_one()

    gp_by_doc = {str(row["doc_no"]): int(row["gp_cents"]) for row in control_rows}
    assert gp_by_doc == {"SO-WO63-BASE": 4_000, "SO-WO63-REVIEW": 3_200}
    control_benefit = Decimal(gp_by_doc["SO-WO63-REVIEW"]) - (
        Decimal(gp_by_doc["SO-WO63-BASE"]) / Decimal(10) * Decimal(3)
    )
    control_investment = Decimal(investment)
    control_roi_pct = control_benefit / control_investment * Decimal(100)
    assert data["roi_status"] == "ok"
    assert data["benefit_cents"] == int(control_benefit) == 2_000
    assert data["investment_cents"] == int(control_investment) == 1_000
    assert Decimal(str(data["roi_pct"])) == control_roi_pct == Decimal("200")
    assert data["formula_id"] == "self_funded_campaign_incremental_gp_roi_v1"
    assert data["entity_dim"] == "campaign"
    assert data["entity_key"] == _CAMPAIGN
    assert data["period"]["review_start"] == "2026-11-06"
    assert data["period"]["review_end"] == "2026-11-08"
    assert data["missing_evidence"] == []
    assert "fee_sales_ratio_pct" not in data
    assert "费销比" in data["scope_note"]
    assert "不等于 ROI" in data["scope_note"]


def test_roi_missing_investment_stays_locked_with_readable_gap(
    seed: Any, as_role: Any, tmp_path: Path
) -> None:
    world = _seed_roi_world(seed, as_role, with_fees=False)
    data = _toolset(world["tenant_id"], "boss", tmp_path).get_roi_analysis(
        **_roi_args(world)
    )["data"]
    assert data["roi_status"] == "insufficient_cost_evidence"
    assert data["engine_status"] == "not_computable_missing_campaign_fees"
    assert data["roi_pct"] is None
    assert data["investment_cents"] is None
    assert all("= 0 分" not in line for line in data["disclosures"])
    assert any("投入" in item and "待核" in item for item in data["missing_evidence"])


def test_roi_missing_cost_stays_locked(
    seed: Any, as_role: Any, tmp_path: Path
) -> None:
    world = _seed_roi_world(seed, as_role)
    with seed.session() as session:
        _insert_order_with_line(
            session,
            world["tenant_id"],
            world["batch_id"],
            world["customer_id"],
            world["zero_cost_product_id"],
            doc_no="SO-WO63-ZERO-COST",
            biz_date="2026-11-04",
            qty=2,
            unit_price_cents=1_000,
            line_cost_cents=0,
        )
        session.commit()
    args = _roi_args(world)
    args["product_ids"] = [world["product_id"], world["zero_cost_product_id"]]
    data = _toolset(world["tenant_id"], "boss", tmp_path).get_roi_analysis(**args)["data"]
    assert data["roi_status"] == "insufficient_benefit_evidence"
    assert data["engine_status"] == "not_computable_missing_cost"
    assert data["roi_pct"] is None
    assert data["benefit_cents"] is None
    assert any("成本" in item for item in data["missing_evidence"])


def test_roi_missing_scope_and_overlapping_periods_are_scope_mismatch(
    seed: Any, as_role: Any, tmp_path: Path
) -> None:
    world = _seed_roi_world(seed, as_role)
    tools = _toolset(world["tenant_id"], "boss", tmp_path)
    args = _roi_args(world)
    args["product_ids"] = None
    args["customer_ids"] = None
    missing_scope = tools.get_roi_analysis(**args)["data"]
    assert missing_scope["roi_status"] == "scope_mismatch"
    assert missing_scope["engine_status"] == "not_computable_missing_scope"
    assert any("范围" in item for item in missing_scope["missing_evidence"])

    overlapping_args = _roi_args(world)
    overlapping_args["baseline_end"] = "2026-11-02"
    overlapping = tools.get_roi_analysis(**overlapping_args)["data"]
    assert overlapping["roi_status"] == "scope_mismatch"
    assert overlapping["engine_status"] == "not_computable_overlapping_baseline"
    assert any("重叠" in item for item in overlapping["missing_evidence"])


@pytest.mark.parametrize("doc_no", ["SO-WO63-BASE", "SO-WO63-REVIEW"])
def test_roi_empty_baseline_or_review_window_stays_locked(
    seed: Any, as_role: Any, tmp_path: Path, doc_no: str
) -> None:
    world = _seed_roi_world(seed, as_role)
    with seed.session() as session:
        session.execute(
            text("DELETE FROM std_sales_orders WHERE tenant_id = :t AND doc_no = :doc"),
            {"t": world["tenant_id"], "doc": doc_no},
        )
        session.commit()
    data = _toolset(world["tenant_id"], "boss", tmp_path).get_roi_analysis(
        **_roi_args(world)
    )["data"]
    assert data["roi_status"] == "insufficient_benefit_evidence"
    assert data["engine_status"] in {
        "not_computable_missing_baseline",
        "not_computable_empty_window",
    }
    assert data["roi_pct"] is None
    assert any("有效订单明细" in item or "基期" in item for item in data["missing_evidence"])


def test_roi_cross_period_reversal_stays_locked(
    seed: Any, as_role: Any, tmp_path: Path
) -> None:
    world = _seed_roi_world(seed, as_role)
    with seed.session() as session:
        original_id = session.execute(
            text(
                "SELECT order_id FROM std_sales_orders"
                " WHERE tenant_id = :t AND doc_no = 'SO-WO63-REVIEW'"
            ),
            {"t": world["tenant_id"]},
        ).scalar_one()
        _insert_order_with_line(
            session,
            world["tenant_id"],
            world["batch_id"],
            world["customer_id"],
            world["product_id"],
            doc_no="SO-WO63-POST-REVERSAL",
            biz_date="2026-11-15",
            qty=8,
            unit_price_cents=1_000,
            is_reversal=True,
            original_doc_id=int(original_id),
        )
        session.commit()
    data = _toolset(world["tenant_id"], "boss", tmp_path).get_roi_analysis(
        **_roi_args(world)
    )["data"]
    assert data["roi_status"] == "insufficient_benefit_evidence"
    assert data["engine_status"] == "not_computable_post_review_reversal"
    assert data["roi_pct"] is None
    assert any("跨期" in item and "红冲" in item for item in data["missing_evidence"])


def test_inversion_items_are_merged_by_sku_and_document_with_tool_values(
    seed: Any, tmp_path: Path
) -> None:
    tenant_id = _seed_wo60(seed)
    with seed.session() as session, session.begin():
        order_id, product_id = session.execute(
            text(
                """
                SELECT o.order_id, p.product_id
                FROM std_sales_orders o
                JOIN std_products p ON p.tenant_id = o.tenant_id
                WHERE o.tenant_id = :t AND o.doc_no = 'SO-A-DEC' AND p.sku = 'WLJ-01'
                """
            ),
            {"t": tenant_id},
        ).one()
        _insert_sales_line(session, tenant_id, int(order_id), int(product_id), 10, 250, 300)

    data = _toolset(tenant_id, "boss", tmp_path).get_profit_and_loss_ranking(
        period_start="2026-12-01",
        period_end="2026-12-19",
        sort_by="inversion_alerts",
    )["data"]
    matching = [row for row in data["inversion_items"] if row["doc_no"] == "SO-A-DEC"]
    assert len(matching) == 1
    row = matching[0]
    assert row["inversion_key"] == "WLJ-01|SO-A-DEC"
    assert row["source_line_count"] == 2
    assert row["base_qty"] == 20
    assert row["unit_price_cents"] == 250
    assert row["unit_cost_cents"] == 300
    assert row["unit_inversion_gap_cents"] == 50
    assert row["loss_cents"] == 1_000
    assert sum(ref["doc_ref"] == "sales_order:SO-A-DEC" for ref in data["sample_doc_refs"]) == 1


def test_store_name_resolves_to_canonical_key_and_executes(
    seed: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id = str(seed.tenant_id)
    with seed.session() as session, session.begin():
        batch_id = session.execute(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, now(), 'wo63-t6', :h) RETURNING batch_id"
            ),
            {"t": tenant_id, "h": f"wo63-t6-{tenant_id}"},
        ).scalar_one()
        assert batch_id
        session.execute(
            text(
                "INSERT INTO std_customers"
                " (tenant_id, external_code, name, customer_role)"
                " VALUES (:t, 'DUP-A', '合成同名门店', 'terminal')"
            ),
            {"t": tenant_id},
        )

    tools = _toolset(tenant_id, "boss", tmp_path)
    captured: dict[str, Any] = {}

    def fake_diagnosis(_session: Any, _tenant_id: str, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return SimpleNamespace(to_dict=lambda: {"mode": "complete", "synthetic": True})

    monkeypatch.setattr(mcp_tools, "run_meta_thinking_diagnosis_from_db", fake_diagnosis)
    resolved = tools.run_growth_meta_diagnosis(
        query="合成同名门店为什么掉单？", store_key="合成同名门店", as_of_date="2026-12-18"
    )
    assert captured["store_canonical_key"]
    assert captured["store_canonical_key"] != "合成同名门店"
    assert resolved["mode"] == "complete"
