"""WO-42 端到端测试：实测 DB 计数、Savepoint 失败零残留、来源完整性合龙与三态驾驶舱。"""

from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import ViewerContext, contains_sensitive_sales_keys
from shangmao.api.cockpit_queries import (
    CockpitFilters,
    _compute_period_summary,
    query_bootstrap,
    query_overview,
    query_products,
)
from shangmao.api.cockpit_queries_l23 import (
    query_expenses_roi,
    query_finance,
    query_fulfillment,
)
from shangmao.connectors.contract import ContractReport
from shangmao.connectors.runner import (
    _finalize_import,
    refresh_batch_reconciliation_receipt,
    run_file_import_connector,
)
from shangmao.ingest import tabular_importer
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.reconcile.metrics import net_sales_cents, return_coverage_for_period

pytestmark = pytest.mark.e2e


def _write_csv(path: Path, headers: list[str], rows: list[list[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(headers)
        w.writerows(rows)


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _configure(inst: Path, connector_id: str) -> Path:
    subprocess.run(
        [
            sys.executable,
            "-m",
            "shangmao.cli",
            "--config-dir",
            str(inst),
            "connectors",
            "configure",
            connector_id,
            "--account",
            "WO42测试账套",
            "--verify-unit",
            "WO42核对单位",
        ],
        check=True,
    )
    return inst / "connectors" / connector_id / "manifest.yaml"


# ─────────────────────────────────────────────────────────────────────────────
# 1. 42.1 实测 DB 计数不变量（跨批跳过单头/库存 UPSERT/ON CONFLICT DO NOTHING）
# ─────────────────────────────────────────────────────────────────────────────


def test_wo42_real_db_counts_catch_cross_batch_skip_and_upsert(
    admin_engine, tmp_path: Path
) -> None:
    tenant = f"t-wo42-dbcnt-{tmp_path.name}"
    base_tables = {
        "customers": [{"external_code": "C1", "name": "东门小店", "customer_role": "terminal"}],
        "products": [{"sku": "SKU-1", "name": "青茶", "base_category": "饮品"}],
        "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
        "sales_orders": [
            {"doc_no": "SO-1", "business_date": "2026-10-10", "customer_name": "东门小店"}
        ],
        "sales_order_lines": [
            {
                "doc_no": "SO-1",
                "line_no": "1",
                "sku": "SKU-1",
                "trade_unit": "件",
                "trade_qty": "2",
                "trade_unit_price": "10.00",
                "base_unit": "件",
                "base_qty": "2",
            }
        ],
        "inventory_snapshots": [
            {
                "snapshot_date": "2026-10-10",
                "warehouse_name": "主仓",
                "sku": "SKU-1",
                "on_hand": "10",
            }
        ],
        "payments": [
            {
                "doc_no": "PAY-1",
                "business_date": "2026-10-10",
                "customer_name": "东门小店",
                "amount": "20.00",
            }
        ],
        "returns": [],
    }
    pkg1 = StandardPackage(
        tenant_id=tenant,
        batch_hash="wo42-batch-1",
        data_cutoff_at="2026-10-10T10:00:00Z",
        exporter_name="generic-l1-erp",
        tables=base_tables,
        extra_raw_docs=[("note", {"rev": 1})],
    )
    # Batch 2: 不同 batch_hash，携带相同 SO-1（带新行2）与同键库存 UPSERT 和重复付款
    pkg2 = StandardPackage(
        tenant_id=tenant,
        batch_hash="wo42-batch-2",
        data_cutoff_at="2026-10-10T11:00:00Z",
        exporter_name="generic-l1-erp",
        tables={
            **base_tables,
            "sales_order_lines": [
                {
                    "doc_no": "SO-1",
                    "line_no": "2",
                    "sku": "SKU-1",
                    "trade_unit": "件",
                    "trade_qty": "5",
                    "trade_unit_price": "10.00",
                    "base_unit": "件",
                    "base_qty": "5",
                }
            ],
            "inventory_snapshots": [
                {
                    "snapshot_date": "2026-10-10",
                    "warehouse_name": "主仓",
                    "sku": "SKU-1",
                    "on_hand": "15",
                }
            ],
        },
        extra_raw_docs=[("note", {"rev": 2})],
    )

    rep1 = ContractReport(
        connector_id="generic-l1-erp",
        mode="file_import",
        tenant_id=tenant,
        dry_run=False,
        generated_at="2026-10-10T10:00:00Z",
        contract_status="passed",
        reconciliation_receipt={
            "source_totals": {
                "unique_headers": 1,
                "integrity_status": "verified",
                "official_control_total": "20.00",
                "official_control_check": {"status": "matched", "matched": True},
            },
            "db_reconciliation": {},
        },
    )
    rep2 = ContractReport(
        connector_id="generic-l1-erp",
        mode="file_import",
        tenant_id=tenant,
        dry_run=False,
        generated_at="2026-10-10T11:00:00Z",
        contract_status="passed",
        reconciliation_receipt={
            "source_totals": {
                "unique_headers": 1,
                "integrity_status": "verified",
                "official_control_total": "50.00",
                "official_control_check": {"status": "matched", "matched": True},
            },
            "db_reconciliation": {},
        },
    )
    with Session(admin_engine) as s:
        res1 = _finalize_import(
            rep1,
            pkg1,
            dry_run=False,
            quarantine_unresolved=True,
            fallback_catalog=None,
            session=s,
            skipped_subtotals={},
        )
        res2 = _finalize_import(
            rep2,
            pkg2,
            dry_run=False,
            quarantine_unresolved=True,
            fallback_catalog=None,
            session=s,
            skipped_subtotals={},
        )
        s.commit()

    recon1 = res1.report.reconciliation_receipt["db_reconciliation"]
    assert recon1["reconciled"] is True
    assert recon1["loaded_rows_per_table"]["sales_orders"] == 1
    assert recon1["loaded_rows_per_table"]["sales_order_lines"] == 1
    assert recon1["loaded_rows_per_table"]["inventory_snapshots"] == 1

    # Batch 2 跨批跳过单头丢弃行 2、库存 UPSERT 合并、付款 DO NOTHING -> 绝不可伪报 reconciled=True
    recon2 = res2.report.reconciliation_receipt["db_reconciliation"]
    assert recon2["reconciled"] is False
    assert recon2["status"] == "variance_detected"
    assert recon2["loaded_rows_per_table"]["sales_orders"] == 0
    assert recon2["loaded_rows_per_table"]["sales_order_lines"] == 0
    assert recon2["loaded_rows_per_table"]["inventory_snapshots"] == 0
    assert recon2["skipped_existing_rows_per_table"]["sales_orders"] == 1
    assert recon2["skipped_existing_rows_per_table"]["sales_order_lines"] == 1
    assert recon2["skipped_existing_rows_per_table"]["inventory_snapshots"] == 1
    assert recon2["skipped_existing_rows_per_table"]["payments"] == 1


# ─────────────────────────────────────────────────────────────────────────────
# 2. 42.3 Savepoint 失败注入零残留 & 非领域异常不吞没
# ─────────────────────────────────────────────────────────────────────────────


def test_wo42_savepoint_failure_injection_zero_residue(
    admin_engine, monkeypatch, tmp_path: Path
) -> None:
    tenant = f"t-wo42-sp-{tmp_path.name}"
    pkg = StandardPackage(
        tenant_id=tenant,
        batch_hash="wo42-fail-inject",
        data_cutoff_at="2026-10-10T10:00:00Z",
        exporter_name="generic-l1-erp",
        tables={
            "customers": [{"external_code": "C1", "name": "东门小店", "customer_role": "terminal"}],
            "products": [{"sku": "SKU-1", "name": "青茶", "base_category": "饮品"}],
            "sales_orders": [
                {"doc_no": "SO-FAIL", "business_date": "2026-10-10", "customer_name": "东门小店"}
            ],
            "sales_order_lines": [
                {
                    "doc_no": "SO-FAIL",
                    "line_no": "1",
                    "sku": "SKU-1",
                    "trade_unit": "件",
                    "trade_qty": "2",
                    "trade_unit_price": "10.00",
                    "base_unit": "件",
                    "base_qty": "2",
                }
            ],
            "returns": [],
        },
    )

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("injected mid-import failure after raw_documents insert")

    monkeypatch.setattr(tabular_importer, "_map_to_std", _boom)

    report = ContractReport(
        connector_id="generic-l1-erp",
        mode="file_import",
        tenant_id=tenant,
        dry_run=False,
        generated_at="2026-10-10T10:00:00Z",
        contract_status="passed",
        reconciliation_receipt={"source_totals": {"unique_headers": 1}, "db_reconciliation": {}},
    )
    with Session(admin_engine) as s:
        with pytest.raises(RuntimeError, match="injected mid-import failure"):
            _finalize_import(
                report,
                pkg,
                dry_run=False,
                quarantine_unresolved=True,
                fallback_catalog=None,
                session=s,
                skipped_subtotals={},
            )
        # 即使外层继续 commit，Savepoint 回滚后必须零残留！
        s.commit()

    with Session(admin_engine) as s:
        counts = s.execute(
            text(
                "SELECT"
                " (SELECT COUNT(*) FROM sync_batches WHERE tenant_id=:t),"
                " (SELECT COUNT(*) FROM raw_documents WHERE tenant_id=:t),"
                " (SELECT COUNT(*) FROM std_sales_orders WHERE tenant_id=:t),"
                " (SELECT COUNT(*) FROM std_sales_order_lines WHERE tenant_id=:t),"
                " (SELECT COUNT(*) FROM ingest_quarantine_rows WHERE tenant_id=:t)"
            ),
            {"t": tenant},
        ).one()
        assert tuple(int(x) for x in counts) == (0, 0, 0, 0, 0)


# ─────────────────────────────────────────────────────────────────────────────
# 3. 42.5 全行挂起三态、缺表三态、无 coverage 校验、商品页作用域与 RLS 一致性
# ─────────────────────────────────────────────────────────────────────────────


def test_wo42_full_quarantine_and_missing_tables_and_coverage_three_state(
    seed, as_role, monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SMB_LINK_SECRET", "wo42-secret-synthetic-32bytes-test-k")
    t = seed.tenant_id
    inst = tmp_path / "inst"
    manifest = _configure(inst, "generic-l1-erp")
    src = tmp_path / "src_all_q"
    _write_csv(
        src / "customers.csv", ["客户编码", "名称", "客户类型"], [["C1", "终端甲", "terminal"]]
    )
    _write_csv(src / "products.csv", ["商品编码", "名称", "品类"], [["SKU-OK", "青茶", "饮品"]])
    _write_csv(src / "warehouses.csv", ["名称", "仓库类型"], [["主仓", "main"]])
    _write_csv(
        src / "sales_orders.csv",
        ["单据号", "业务日期", "客户名称", "线路"],
        [["SO-Q1", "2026-10-12", "终端甲", "城东线"]],
    )
    _write_csv(
        src / "sales_order_lines.csv",
        ["单据号", "行号", "商品编码", "交易单位", "交易数量", "成交单价", "基础单位", "基础数量"],
        [["SO-Q1", "1", "SKU-UNKNOWN", "瓶", "3", "10.00", "瓶", "3"]],
    )
    _write_csv(
        src / "inventory_snapshots.csv",
        ["快照日期", "仓库名称", "商品编码", "现存数量"],
        [["2026-10-12", "主仓", "SKU-OK", "10"]],
    )

    with seed.session() as s:
        res = run_file_import_connector(
            manifest,
            source_dir=src,
            tenant_id=t,
            quarantine_unresolved=True,
            session=s,
            instance_dir=inst,
        )
        assert res.report.contract_status == "passed_with_quarantine"
        cid = s.scalar(text("SELECT customer_id FROM std_customers WHERE tenant_id=:t"), {"t": t})
        s.execute(
            text(
                'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                "exporter_name, batch_hash) SELECT CAST(:t AS text), now(), 'test-fixture', "
                "'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS (SELECT 1 FROM "
                'sync_batches WHERE tenant_id = CAST(:t AS text)) ON CONFLICT (tenant_id, '
                'batch_hash) DO NOTHING RETURNING batch_id), _b AS (SELECT batch_id FROM _ins '
                'UNION ALL SELECT batch_id FROM sync_batches WHERE tenant_id = CAST(:t AS '
                'text)) INSERT INTO std_assignments (tenant_id, customer_id, rep_user_id, '
                "valid_from, assignment_source, import_batch_id) VALUES (:t, :cid, 'rep-1', "
                "'2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1))"
            ),
            {"t": t, "cid": cid},
        )
        # 同步造一条仅结算单（无费用表/无返利台账）和仅盘点单（无订货行）检验费用与履约三态
        assert res.import_summary is not None
        bid = res.import_summary.batch_id
        s.execute(
            text(
                "INSERT INTO std_settlements"
                " (tenant_id, source_system, batch_id, doc_no, business_date, counterparty)"
                " VALUES (:t, 'generic', :b, 'ST-ONLY', '2026-10-12', '平台')"
            ),
            {"t": t, "b": bid},
        )
        s.execute(
            text(
                "INSERT INTO std_stock_counts"
                " (tenant_id, source_system, batch_id, doc_no, business_date, warehouse_name)"
                " VALUES (:t, 'generic', :b, 'SC-ONLY', '2026-10-12', '主仓')"
            ),
            {"t": t, "b": bid},
        )
        s.commit()

    f = CockpitFilters(period_start="2026-10-01", period_end="2026-11-01", as_of_date="2026-10-31")
    boss = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
    sales_v = ViewerContext(tenant_id=t, user_id="rep-1", role="sales", is_demo=False)

    with as_role(t, "boss-1", "boss") as s:
        boot = query_bootstrap(s, boss)
        tabs_by_id = {tb.id: tb.status for tb in boot.tabs}
        assert tabs_by_id["overview"] == "partial"
        assert tabs_by_id["finance"] == "partial"

        ov = query_overview(s, boss, f)
        assert ov.availability.status == "partial"
        assert ov.data["kpi"]["gross_sales_cents"] is None
        assert ov.data["kpi"]["net_sales_cents"] is None
        assert ov.data["kpi"]["gross_profit_one_cents"] is None
        assert ov.data["kpi"]["cost_coverage_status"] == "none"

        fin = query_finance(s, boss, f)
        assert fin.availability.status == "partial"
        assert fin.data["kpi"]["gross_sales_cents"] is None
        assert fin.data["kpi"]["gross_profit_one_cents"] is None
        assert fin.data["kpi"]["cost_coverage_status"] == "none"
        assert all(step.get("pending") is True for step in fin.data["waterfall"])

        # 费用页缺 std_fee_items 与 fin_fee_ledger 时必须为 None（绝不报 0）
        exp = query_expenses_roi(s, boss, f)
        assert exp.data["kpi"]["total_fee_cents"] is None
        assert exp.data["kpi"]["unallocated_fee_cents"] is None
        assert exp.data["kpi"]["confirmed_comp_cents"] is None
        assert exp.data["kpi"]["advanced_cents"] is None

        # 履约页缺订货明细行时 ordered_base_qty 为 None 且 funnel[0].pending 为 True
        ful = query_fulfillment(s, boss, f)
        assert ful.data["kpi"]["ordered_base_qty"] is None
        assert ful.data["funnel"][0]["pending"] is True

    # sales 角色在全行挂起模式下同样严禁泄露敏感挂起键
    with as_role(t, "rep-1", "sales") as s:
        s_ov = query_overview(s, sales_v, f)
        assert s_ov.availability.status == "partial"
        assert s_ov.data["kpi"]["gross_sales_cents"] is None
        assert contains_sensitive_sales_keys(s_ov.model_dump()) == []


def test_wo42_metrics_unverified_coverage_sales_rls_and_product_scope_and_gp1_rounding(
    seed, as_role
) -> None:
    t = seed.tenant_id
    with seed.session() as s:
        # 1) 不带 returns / coverage 的包 -> return_coverage_for_period 返回 complete=False
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash="wo42-nocov",
                data_cutoff_at="2026-10-12T10:00:00Z",
                exporter_name="generic-l1-erp",
                tables={
                    "customers": [
                        {
                            "external_code": "HQ",
                            "name": "连锁总部",
                            "customer_role": "chain_hq",
                        },
                        {"external_code": "ST-E", "name": "东区店", "customer_role": "terminal"},
                        {"external_code": "ST-W", "name": "西区店", "customer_role": "terminal"},
                    ],
                    "products": [
                        {
                            "sku": "SKU-R",
                            "name": "拆零茶",
                            "base_category": "饮品",
                            "unit_cost": "0.01",
                        }
                    ],
                    "sales_orders": [
                        {
                            "doc_no": "SO-E",
                            "business_date": "2026-10-12",
                            "customer_name": "连锁总部",
                            "delivery_store_name": "东区店",
                        },
                        {
                            "doc_no": "SO-W",
                            "business_date": "2026-10-12",
                            "customer_name": "西区店",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-E",
                            "line_no": "1",
                            "sku": "SKU-R",
                            "trade_unit": "瓶",
                            "trade_qty": "0.5",
                            "trade_unit_price": "0.03",  # 1.5 分 -> round 2 分
                            "base_unit": "瓶",
                            "base_qty": "0.5",  # 0.5 分 -> round 1 分；gp1 = 1.0 分 -> round 1 分
                        },
                        {
                            "doc_no": "SO-E",
                            "line_no": "2",
                            "sku": "SKU-R",
                            "trade_unit": "瓶",
                            "trade_qty": "0.5",
                            "trade_unit_price": "0.03",  # 累计 sales=3.0 分, cost=1.0 分
                            "base_unit": "瓶",
                            "base_qty": "0.5",
                        },
                        {
                            "doc_no": "SO-W",
                            "line_no": "1",
                            "sku": "SKU-R",
                            "trade_unit": "瓶",
                            "trade_qty": "1",
                            "trade_unit_price": "10.00",
                            "base_unit": "瓶",
                            "base_qty": "1",
                        },
                    ],
                },
            ),
        )
        cov_unver = return_coverage_for_period(s, t, "2026-10-01", "2026-11-01")
        assert cov_unver["complete"] is False
        assert cov_unver["status"] == "unverified"
        assert cov_unver["missing_dates"] == ["2026-10-12"]

        # 补登 coverage complete + 给西区店插未分配单头退单 + rep-e 仅负责东区店（不含总部）
        bid = s.scalar(text("SELECT MAX(batch_id) FROM sync_batches WHERE tenant_id=:t"), {"t": t})
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " VALUES (:t, :b, 'returns', '2026-10-12', 'complete', '核验完备')"
            ),
            {"t": t, "b": bid},
        )
        c_e = s.scalar(
            text(
                "SELECT customer_id FROM std_customers WHERE tenant_id=:t AND external_code='ST-E'"
            ),
            {"t": t},
        )
        c_w = s.scalar(
            text(
                "SELECT customer_id FROM std_customers WHERE tenant_id=:t AND external_code='ST-W'"
            ),
            {"t": t},
        )
        s.execute(
            text(
                'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                "exporter_name, batch_hash) SELECT CAST(:t AS text), now(), 'test-fixture', "
                "'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS (SELECT 1 FROM "
                'sync_batches WHERE tenant_id = CAST(:t AS text)) ON CONFLICT (tenant_id, '
                'batch_hash) DO NOTHING RETURNING batch_id), _b AS (SELECT batch_id FROM _ins '
                'UNION ALL SELECT batch_id FROM sync_batches WHERE tenant_id = CAST(:t AS '
                'text)) INSERT INTO std_assignments (tenant_id, customer_id, rep_user_id, '
                "valid_from, assignment_source, import_batch_id) VALUES (:t, :ce, 'rep-e', "
                "'2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1))"
            ),
            {"t": t, "ce": c_e},
        )
        s.execute(
            text(
                "INSERT INTO std_returns"
                " (tenant_id, source_system, batch_id, doc_no, business_date, posted_at,"
                "  customer_id, return_status, header_return_amount_cents)"
                " VALUES (:t, 'generic', :b, 'RET-W', '2026-10-12',"
                "  '2026-10-12T12:00:00+08:00', :cw, 'confirmed', 200)"
            ),
            {"t": t, "b": bid, "cw": c_w},
        )
        # 造一条触发四舍五入尾差记录（sales=0.4->0, cost=0.6->1, gp1=-0.2->0 => 0-1=-1 != 0）
        s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, source_system, batch_id, doc_no, business_date, posted_at,"
                "  billing_customer_id)"
                " VALUES (:t, 'generic', :b, 'SO-RND', '2026-10-13',"
                "  '2026-10-13T12:00:00+08:00', :cw)"
            ),
            {"t": t, "b": bid, "cw": c_w},
        )
        oid_rnd = s.scalar(
            text("SELECT order_id FROM std_sales_orders WHERE tenant_id=:t AND doc_no='SO-RND'"),
            {"t": t},
        )
        pid = s.scalar(
            text("SELECT product_id FROM std_products WHERE tenant_id=:t AND sku='SKU-R'"),
            {"t": t},
        )
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                " VALUES (:t, :oid, :pid, '瓶', 0.4, 1, '瓶', 0.6, 1)"
            ),
            {"t": t, "oid": oid_rnd, "pid": pid},
        )
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " VALUES (:t, :b, 'returns', '2026-10-13', 'complete', '核验完备')"
            ),
            {"t": t, "b": bid},
        )
        s.commit()

    # A) sales 角色（rep-e，仅分东区店，不分连锁总部）：
    #    1. metrics.net_sales_cents 与 cockpit summary 均保留 SO-E（3 分），不丢弃总部开票单
    #    2. query_products 复用 _unallocated_header_return_scope：西区退单不影响 rep-e 商品页
    rep_v = ViewerContext(tenant_id=t, user_id="rep-e", role="sales", is_demo=False)
    f_12 = CockpitFilters(
        period_start="2026-10-12", period_end="2026-10-13", as_of_date="2026-10-12"
    )
    with as_role(t, "rep-e", "sales") as s:
        assert net_sales_cents(s, t, "2026-10-12", "2026-10-13") == 3
        summ = _compute_period_summary(s, rep_v, f_12)
        assert summ["net_sales_cents"] == 3
        prod_rep = query_products(s, rep_v, f_12)
        assert prod_rep.data["sku_items"][0]["net_sales_cents"] == 3

    # B) boss 角色看 10-13（sales=0.4->0, cost=0.6->1, gp1=-0.2->0 => 0-1=-1 != 0）：
    #    严禁篡改 confirmed_cost_cents（保持 1 分），显式披露 gp1_rounding_diff_cents=-1！
    boss_v = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
    f_13 = CockpitFilters(
        period_start="2026-10-13", period_end="2026-10-14", as_of_date="2026-10-13"
    )
    with as_role(t, "boss-1", "boss") as s:
        summ_13 = _compute_period_summary(s, boss_v, f_13)
        assert summ_13["covered_sales_cents"] == 0
        assert summ_13["confirmed_cost_cents"] == 1
        assert summ_13["gross_profit_one_cents"] == 0
        assert summ_13["gp1_rounding_diff_cents"] == -1


def test_wo42_cross_batch_empty_header_repair_and_duplicate_skip_persistence(
    admin_engine, tmp_path: Path
) -> None:
    """独立终审 P1 回归：跨批空单头补行时 A/B 两批实测归属准确，且复导保留 skipped_existing。"""
    t = f"t-wo42-rep-{tmp_path.name}"
    base_dims = {
        "customers": [{"external_code": "C1", "name": "甲店", "customer_role": "terminal"}],
        "products": [{"sku": "SKU-1", "name": "青茶", "base_category": "饮品"}],
        "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
    }
    pkg_a = StandardPackage(
        tenant_id=t,
        batch_hash=f"h-a-{tmp_path.name}",
        data_cutoff_at="2026-10-10T10:00:00+08:00",
        exporter_name="test-a",
        tables={
            **base_dims,
            "sales_orders": [
                {
                    "doc_no": "SO-EMPTY",
                    "business_date": "2026-10-10",
                    "customer_name": "甲店",
                    "order_status": "header_only",
                }
            ],
            "sales_order_lines": [],
        },
    )
    pkg_b = StandardPackage(
        tenant_id=t,
        batch_hash=f"h-b-{tmp_path.name}",
        data_cutoff_at="2026-10-10T11:00:00+08:00",
        exporter_name="test-b",
        tables={
            **base_dims,
            "sales_orders": [
                {"doc_no": "SO-EMPTY", "business_date": "2026-10-10", "customer_name": "甲店"}
            ],
            "sales_order_lines": [
                {
                    "doc_no": "SO-EMPTY",
                    "line_no": "1",
                    "sku": "SKU-1",
                    "trade_unit": "箱",
                    "trade_qty": "1",
                    "trade_unit_price": "10.00",
                    "base_unit": "箱",
                    "base_qty": "1",
                },
                {
                    "doc_no": "SO-EMPTY",
                    "line_no": "2",
                    "sku": "SKU-1",
                    "trade_unit": "箱",
                    "trade_qty": "2",
                    "trade_unit_price": "10.00",
                    "base_unit": "箱",
                    "base_qty": "2",
                },
            ],
        },
    )

    def _mk_rep(ctrl: str) -> ContractReport:
        return ContractReport(
            connector_id="generic-l1-erp",
            mode="file_import",
            tenant_id=t,
            dry_run=False,
            generated_at="2026-10-10T10:00:00Z",
            contract_status="passed",
            reconciliation_receipt={
                "source_totals": {
                    "unique_headers": 1,
                    "integrity_status": "verified",
                    "official_control_total": ctrl,
                    "official_control_check": {"status": "matched", "matched": True},
                },
                "db_reconciliation": {},
            },
        )

    with Session(admin_engine) as s:
        r_a = _finalize_import(
            _mk_rep("0.00"),
            pkg_a,
            dry_run=False,
            quarantine_unresolved=True,
            fallback_catalog=None,
            session=s,
            skipped_subtotals={},
        )
        assert r_a.import_summary is not None
        bid_a = r_a.import_summary.batch_id

        r_b1 = _finalize_import(
            _mk_rep("30.00"),
            pkg_b,
            dry_run=False,
            quarantine_unresolved=True,
            fallback_catalog=None,
            session=s,
            skipped_subtotals={},
        )
        assert r_b1.import_summary is not None
        bid_b = r_b1.import_summary.batch_id
        s.commit()

        # Batch B 实测归集到自己补入的 2 行明细，并记录跳过旧单头 skipped_existing == 1
        rec_b1 = r_b1.report.reconciliation_receipt["db_reconciliation"]
        assert rec_b1["db_rows_per_table"]["sales_order_lines"] == 2
        assert rec_b1["skipped_existing_rows_per_table"]["sales_orders"] == 1

        # 刷新 Batch A：A 绝不靠 B 补入的 2 行明细凑数，A 自己归属明细仍为 0
        ref_a = refresh_batch_reconciliation_receipt(s, t, bid_a)
        assert ref_a is not None
        assert ref_a["db_reconciliation"]["db_rows_per_table"]["sales_order_lines"] == 0

        # 重复重导 Batch B：保留首次导入持久化下来的 skipped_existing_rows_per_table
        r_b2 = _finalize_import(
            _mk_rep("30.00"),
            pkg_b,
            dry_run=False,
            quarantine_unresolved=True,
            fallback_catalog=None,
            session=s,
            skipped_subtotals={},
        )
        rec_b2 = r_b2.report.reconciliation_receipt["db_reconciliation"]
        assert rec_b2["skipped_as_duplicate"] is True
        assert rec_b2["db_rows_per_table"]["sales_order_lines"] == 2
        assert rec_b2["skipped_existing_rows_per_table"]["sales_orders"] == 1
        assert bid_b == rec_b2["batch_id"]
        s.commit()
