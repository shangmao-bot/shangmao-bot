"""WO-62 多维盈亏全集统计与领域 MCP 工具真实 PG 契约。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from shangmao.auth.viewer import contains_sensitive_keys
from tests.contract.test_wo60_mcp_tools_rls_contract import (
    _insert_order,
    _insert_sales_line,
    _seed_wo60,
    _toolset,
)

pytestmark = pytest.mark.contract

_PERIOD = {
    "period_start": "2026-12-01",
    "period_end": "2026-12-19",
    "as_of_date": "2026-12-18",
}


def _seed_store_loss_population(seed: Any) -> str:
    tenant_id = str(seed.tenant_id)
    with seed.session() as session, session.begin():
        batch_id = int(
            session.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, now(), 'wo62-contract', :hash) RETURNING batch_id"
                ),
                {"t": tenant_id, "hash": f"wo62-{tenant_id}"},
            ).scalar_one()
        )
        product_id = int(
            session.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:t, 'WO62-SKU', 'WO62 合成商品', '饮料') RETURNING product_id"
                ),
                {"t": tenant_id},
            ).scalar_one()
        )
        customers: list[tuple[str, int, int | None]] = []
        customers.extend((f"盈利终端{i}", 200, 100) for i in range(5))
        customers.extend((f"亏损终端{i}", 100, 200) for i in range(3))
        customers.append(("缺成本终端", 100, None))
        customers.extend((f"二批客户{i}", 200, 100) for i in range(2))
        for index, (name, price, cost) in enumerate(customers):
            role = "sub_distributor" if name.startswith("二批") else "terminal"
            customer_id = int(
                session.execute(
                    text(
                        "INSERT INTO std_customers"
                        " (tenant_id, external_code, name, customer_role)"
                        " VALUES (:t, :code, :name, :role) RETURNING customer_id"
                    ),
                    {
                        "t": tenant_id,
                        "code": f"WO62-{index:02d}",
                        "name": name,
                        "role": role,
                    },
                ).scalar_one()
            )
            order_id = _insert_order(
                session,
                tenant_id,
                batch_id,
                customer_id,
                f"WO62-SO-{index:02d}",
                "2026-12-10",
                "东线" if index % 2 == 0 else "西线",
            )
            _insert_sales_line(
                session, tenant_id, order_id, product_id, 10, price, cost
            )
        session.execute(
            text(
                """
                INSERT INTO sync_batch_coverage
                  (tenant_id, batch_id, domain, business_date, status, reason)
                SELECT :t, :bid, domain, day::date, 'complete', 'wo62 synthetic full coverage'
                FROM (VALUES ('sales_lines'), ('returns')) AS domains(domain)
                CROSS JOIN generate_series('2026-12-01'::date, '2026-12-18'::date, '1 day') day
                """
            ),
            {"t": tenant_id, "bid": batch_id},
        )
    return tenant_id


def test_store_loss_population_is_exact_and_pending_is_not_zero(
    seed: Any, tmp_path: Path
) -> None:
    tenant_id = _seed_store_loss_population(seed)
    tools = _toolset(tenant_id, "boss", tmp_path)
    result = tools.get_profit_and_loss_ranking(
        **_PERIOD,
        entity_dim="store",
        sort_by="highest_loss_cents",
        top_n=1,
    )["data"]
    summary = result["population_summary"]
    assert summary["entity_dim"] == "store"
    assert summary["total_active_entities"] == 9
    assert summary["cost_verified_entities"] == 8
    assert summary["loss_making_count"] == 3
    assert summary["profitable_count"] == 5
    assert summary["breakeven_zero_count"] == 0
    assert summary["pending_cost_only_count"] == 1
    assert summary["isolated_wholesale_count"] == 2
    expected_store_loss = -(10 * (200 - 100))
    assert summary["loss_making_total_gp1_cents"] == 3 * expected_store_loss
    assert len(result["items"]) == 1
    assert result["items"][0]["store_name"].startswith("亏损终端")
    assert result["items"][0]["gross_profit_one_cents"] == expected_store_loss

    all_customers = tools.get_profit_and_loss_ranking(
        **_PERIOD,
        entity_dim="customer_all",
        sort_by="highest_loss_cents",
        top_n=100,
    )["data"]
    assert all_customers["population_summary"]["total_active_entities"] == 11
    assert all_customers["population_summary"]["loss_making_count"] == 3
    assert {row["customer_type"] for row in all_customers["items"]} == {
        "terminal",
        "sub_distributor",
    }


def test_sku_inversion_gap_is_precomputed_from_integer_cents(
    seed: Any, tmp_path: Path
) -> None:
    tenant_id = _seed_wo60(seed)
    tools = _toolset(tenant_id, "boss", tmp_path)
    result = tools.get_profit_and_loss_ranking(**_PERIOD, sort_by="inversion_alerts")[
        "data"
    ]
    first = result["inversion_items"][0]
    assert first["unit_price_cents"] == 250
    assert first["unit_cost_cents"] == 300
    assert first["unit_inversion_gap_cents"] == 50
    assert result["population_summary"]["entity_dim"] == "sku"
    assert result["population_summary"]["total_active_entities"] >= 2


def test_region_dimension_uses_stable_customer_aggregation(
    seed: Any, tmp_path: Path
) -> None:
    tenant_id = _seed_store_loss_population(seed)
    tools = _toolset(tenant_id, "boss", tmp_path)
    result = tools.get_profit_and_loss_ranking(
        **_PERIOD,
        entity_dim="region",
        sort_by="highest_loss_cents",
        top_n=10,
    )["data"]
    assert result["population_summary"]["entity_dim"] == "region"
    assert result["population_summary"]["total_active_entities"] == 2
    assert {row["region_name"] for row in result["items"]} == {"东线", "西线"}
    assert result["population_summary"]["loss_making_count"] == 0
    assert result["population_summary"]["profitable_count"] == 0
    assert result["population_summary"]["breakeven_zero_count"] == 1
    assert result["population_summary"]["partial_cost_count"] == 1
    assert result["population_summary"]["pending_cost_only_count"] == 0
    assert result["population_summary"]["pending_count"] == 1


def test_distill_insights_returns_health_gaps_and_role_safe_counts(
    seed: Any, tmp_path: Path
) -> None:
    tenant_id = _seed_store_loss_population(seed)
    boss = _toolset(tenant_id, "boss", tmp_path)
    result = boss.get_distill_insights(**_PERIOD, focus="all", limit=5)["data"]
    assert result["focus"] == "all"
    assert result["health_gate"]["overall_status"] in {"pass", "warn", "fail"}
    assert result["population_summary"]["quadrant_total_count"] == 1
    assert result["population_summary"]["sub_distributor_count"] == 2
    assert result["population_summary"]["unverified_cost_sku_count"] == 1
    assert result["population_summary"]["loss_isolated_sku_count"] == 0
    assert len(result["quadrants"]) <= 5
    assert "peer_gaps" in result
    assert "store_triage" in result

    wholesale = boss.get_distill_insights(
        **_PERIOD, focus="wholesale_isolation", limit=5
    )["data"]
    assert wholesale["wholesale_isolation"]["sub_distributor_count"] == 2
    assert wholesale["quadrants"] == []

    ops = _toolset(tenant_id, "ops", tmp_path)
    ops_result = ops.get_distill_insights(**_PERIOD, focus="all")["data"]
    assert contains_sensitive_keys(ops_result, "ops") == []
    sales = _toolset(tenant_id, "sales", tmp_path)
    with pytest.raises(PermissionError, match="403"):
        sales.get_distill_insights(**_PERIOD)


def test_target_and_rebate_progress_is_role_scoped_and_honestly_unconfigured(
    seed: Any, tmp_path: Path
) -> None:
    tenant_id = _seed_store_loss_population(seed)
    for role in ("boss", "ops", "scm", "sales"):
        result = _toolset(tenant_id, role, tmp_path).get_target_and_rebate_progress(
            **_PERIOD
        )["data"]
        assert result["status"] == "unconfigured", role
        assert result["period"]["anchor_period"] == "2026-12"
        assert result["target_profit"]["anchor_period"] == "2026-12"
        assert contains_sensitive_keys(result, role) == [], role
        if role in {"ops", "scm", "sales"}:
            assert "gross_profit" not in str(result).lower()
            assert "rebate_status" not in str(result)
