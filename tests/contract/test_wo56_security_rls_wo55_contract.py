"""WO-56 契约与 PG 对抗回归测试：0041 RLS 迁移、跨岗位脏点/临期脱敏、WO-55 六项完整性与安全收口。

覆盖审计项：
- Z-P0-02: 0041 迁移可逆性（head -> 0040 -> head）+ ops/scm PG RLS 阻断 AR 表与原始留痕
- Z-P0-01: ops/scm 经 DB/MCP/V2/AI 均不得见到客户销售与应收金额，scm 亦不得见到客户名
- Z-P2-01: /api/v2/health/expiry-clearance 对 ops 彻底剥离成本禁现键
- Z-P1-01 / Z-P1-02 / Z-P1-07 / Z-P1-08 / Z-P2-02 / Z-P2-03: WO-55 六项数据完整性与维度归属
- Z-P1-09: Sanitizer 实体占位符夹带金额与跨字段金额拆分脱敏
- Z-P1-13: Webhook 投递失败日志落库与查询零 token 泄漏
- Z-P1-14: 返利评估统一品牌键（cat:/tag:/ont: 与原名一致）及未命中品牌 brand_not_found
- Z-P1-15: save_remote_brain_config 白名单共享与 key_file_ref 越界拦截
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import Session

from shangmao.api.ai_advisor import build_advisor_draft
from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import ViewerContext, contains_sensitive_keys
from shangmao.api.cockpit_queries import resolve_filters
from shangmao.connectors.contract import StandardPackage
from shangmao.finance.rebate_tier_tracker import (
    BrandRebateProtocol,
    RebateTierStep,
    evaluate_brand_rebate_tiers_db,
)
from shangmao.finance.working_capital import query_working_capital_report
from shangmao.im.webhooks import (
    GroupBriefContent,
    create_webhook_subscription,
    deliver_webhook_brief,
    list_webhook_delivery_logs,
)
from shangmao.ingest.tabular_importer import ImportRejected, import_package
from shangmao.mcp_server.tools import ShangmaoMcpToolset
from shangmao.modules.sanitizer import sanitize_prompt_texts
from shangmao.reconcile.master_dirty_checks import scan_master_dirty_db
from shangmao.remote_brain.bridge import save_remote_brain_config
from shangmao.remote_brain.client import RemoteBrainUrlError

_ROOT = Path(__file__).resolve().parents[2]


def _make_pkg(
    tenant_id: str,
    batch_key: str,
    *,
    customers: list[dict[str, Any]] | None = None,
    products: list[dict[str, Any]] | None = None,
    warehouses: list[dict[str, Any]] | None = None,
    assignments: list[dict[str, Any]] | None = None,
    sales_orders: list[dict[str, Any]] | None = None,
    sales_order_lines: list[dict[str, Any]] | None = None,
    inv_rows: list[dict[str, Any]] | None = None,
    ar_rows: list[dict[str, Any]] | None = None,
    ap_rows: list[dict[str, Any]] | None = None,
) -> StandardPackage:
    tables: dict[str, list[dict[str, Any]]] = {}
    if customers:
        tables["customers"] = customers
    if products:
        tables["products"] = products
    if warehouses:
        tables["warehouses"] = warehouses
    if assignments:
        tables["assignments"] = assignments
    if sales_orders:
        tables["sales_orders"] = sales_orders
    if sales_order_lines:
        tables["sales_order_lines"] = sales_order_lines
    if inv_rows:
        tables["inventory_snapshots"] = inv_rows
    if ar_rows:
        tables["ar_snapshots"] = ar_rows
    if ap_rows:
        tables["ap_snapshots"] = ap_rows
    return StandardPackage(
        tenant_id=tenant_id,
        batch_hash=batch_key,
        data_cutoff_at="2026-12-15T20:00:00+08:00",
        exporter_name="wo56_test",
        tables=tables,
    )


def test_0041_migration_reversibility_and_rls_policies(admin_engine) -> None:
    """0041 严格可逆（head -> 0040 -> head），且不破坏 0040 的 AP 策略。"""
    cfg = Config(str(_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_ROOT / "migrations"))

    command.downgrade(cfg, "0040_ar_aging_ap_working_capital")
    with Session(admin_engine) as s:
        pol_ar = s.scalar(
            text(
                "SELECT COUNT(*) FROM pg_policies"
                " WHERE schemaname = 'public'"
                "   AND policyname IN ("
                "     'rls_std_ar_snapshots_finance_staff',"
                "     'rls_raw_documents_ar_finance_only'"
                "   )"
            )
        )
        pol_ap = s.scalar(
            text(
                "SELECT COUNT(*) FROM pg_policies"
                " WHERE schemaname = 'public'"
                "   AND policyname = 'rls_raw_documents_ap_finance_only'"
            )
        )
        ck_cnt = s.scalar(
            text(
                "SELECT COUNT(*) FROM pg_constraint"
                " WHERE conname = 'ck_std_ar_snapshots_overdue_complete'"
            )
        )
        assert int(pol_ar or 0) == 0
        assert int(pol_ap or 0) == 1
        assert int(ck_cnt or 0) == 0

    command.upgrade(cfg, "head")
    with Session(admin_engine) as s:
        pol_ar = s.scalar(
            text(
                "SELECT COUNT(*) FROM pg_policies"
                " WHERE schemaname = 'public'"
                "   AND policyname IN ("
                "     'rls_std_ar_snapshots_finance_staff',"
                "     'rls_raw_documents_ar_finance_only'"
                "   )"
            )
        )
        ck_cnt = s.scalar(
            text(
                "SELECT COUNT(*) FROM pg_constraint"
                " WHERE conname = 'ck_std_ar_snapshots_overdue_complete'"
            )
        )
        assert int(pol_ar or 0) == 2
        assert int(ck_cnt or 0) == 1


def test_zp0_02_pg_force_rls_blocks_ops_scm_from_ar_and_raw_ar(
    admin_engine, as_role, seed
) -> None:
    """Z-P0-02: ops/scm 在 PG RLS 层对 std_ar_snapshots 与 raw ar 留痕均见 0 行。"""
    t = seed.tenant_id
    pkg = _make_pkg(
        t,
        f"wo56-rls-ar-{t}",
        customers=[{"external_code": "C-E1", "name": "东区好店", "customer_role": "terminal"}],
        assignments=[
            {
                "customer_name": "东区好店",
                "rep_user_id": "rep-a",
                "valid_from": "2026-01-01",
                "assignment_source": "erp_master",
            }
        ],
        ar_rows=[
            {
                "snapshot_date": "2026-12-15",
                "customer_name": "东区好店",
                "balance": "1000.00",
                "bucket_0_30": "600.00",
                "bucket_31_60": "200.00",
                "bucket_61_90": "100.00",
                "bucket_91_plus": "100.00",
                "bucket_unknown": "0.00",
                "credit_balance": "0.00",
                "overdue_1_30": "100.00",
                "overdue_31_60": "0.00",
                "overdue_61_plus": "0.00",
                "overdue_unknown": "0.00",
            }
        ],
    )
    with Session(admin_engine) as sa, sa.begin():
        import_package(sa, pkg)

    for role in ("ops", "scm"):
        with as_role(t, f"{role}-1", role) as s:
            ar_cnt = s.scalar(text("SELECT COUNT(*) FROM std_ar_snapshots"))
            raw_ar_cnt = s.scalar(
                text("SELECT COUNT(*) FROM raw_documents WHERE doc_type = 'ar_snapshots'")
            )
            assert int(ar_cnt or 0) == 0, f"{role} 不应直读 std_ar_snapshots"
            assert int(raw_ar_cnt or 0) == 0, f"{role} 不应直读 raw_documents(ar_snapshots)"

    # finance / boss 正常可见
    for fin_role in ("boss", "finance"):
        with as_role(t, f"{fin_role}-1", fin_role) as s:
            assert int(s.scalar(text("SELECT COUNT(*) FROM std_ar_snapshots")) or 0) == 1
            assert (
                int(
                    s.scalar(
                        text("SELECT COUNT(*) FROM raw_documents WHERE doc_type = 'ar_snapshots'")
                    )
                    or 0
                )
                == 1
            )

    # sales 仍仅见本人片区基础 balance_cents，查新列被 PG 拒绝
    with as_role(t, "rep-a", "sales") as s_sales:
        sales_bal = s_sales.scalar(text("SELECT balance_cents FROM std_ar_snapshots"))
        assert int(sales_bal or 0) == 100_000
        with pytest.raises(ProgrammingError):
            s_sales.execute(text("SELECT bucket_0_30_cents FROM std_ar_snapshots"))
        s_sales.rollback()


def test_zp0_01_and_zp2_01_dirty_checks_and_v2_expiry_cross_role_isolation(
    admin_engine, as_role, seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Z-P0-01 & Z-P2-01: ops/scm 在 DB/AI/MCP/V2 均零金额泄漏；V2 临期对 ops 剥离成本键。"""
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "Wo56TestPass!2026")
    t = seed.tenant_id
    pkg = _make_pkg(
        t,
        f"wo56-dirty-exp-{t}",
        customers=[
            {"external_code": "C-ORPH", "name": "离职遗留大客户", "customer_role": "terminal"}
        ],
        products=[
            {
                "sku": "SKU-YOG",
                "name": "低温发酵酸奶",
                "base_category": "乳品",
                "unit_cost": "49.00",
            }
        ],
        warehouses=[{"name": "一号主仓", "warehouse_type": "main", "is_sellable": True}],
        assignments=[
            {
                "customer_name": "离职遗留大客户",
                "rep_user_id": "rep-gone",
                "valid_from": "2026-01-01",
                "valid_to": "2026-06-30",
                "assignment_source": "erp_master",
            }
        ],
        sales_orders=[
            {
                "doc_no": "SO-ORPH-1",
                "business_date": "2026-12-10",
                "customer_name": "离职遗留大客户",
            }
        ],
        sales_order_lines=[
            {
                "doc_no": "SO-ORPH-1",
                "line_no": "1",
                "sku": "SKU-YOG",
                "trade_unit": "箱",
                "base_unit": "箱",
                "trade_qty": "10",
                "base_qty": "10",
                "trade_unit_price": "42.00",
                "unit_cost": "32.00",
            }
        ],
        inv_rows=[
            {
                "snapshot_date": "2026-12-15",
                "warehouse_name": "一号主仓",
                "sku": "SKU-YOG",
                "on_hand": "20",
                "available": "20",
                "expiry_date": "2026-12-29",
                "unit_cost": "49.00",
                "book_value": "980.00",
                "cost_source": "snapshot_total",
            }
        ],
        ar_rows=[
            {
                "snapshot_date": "2026-12-15",
                "customer_name": "离职遗留大客户",
                "balance": "880.00",
                "bucket_0_30": "880.00",
                "bucket_31_60": "0.00",
                "bucket_61_90": "0.00",
                "bucket_91_plus": "0.00",
                "bucket_unknown": "0.00",
                "credit_balance": "0.00",
                "overdue_1_30": "0.00",
                "overdue_31_60": "0.00",
                "overdue_61_plus": "0.00",
                "overdue_unknown": "0.00",
            }
        ],
    )
    with Session(admin_engine) as sa, sa.begin():
        import_package(sa, pkg)

    # 1) DB + AI Advisor (ops / scm)
    for role in ("ops", "scm"):
        viewer = ViewerContext(tenant_id=t, user_id=f"{role}-1", role=role, is_demo=False)
        with as_role(t, f"{role}-1", role) as s:
            dirty = scan_master_dirty_db(s, t, as_of_date=date(2026, 12, 15))
            assert any(
                f.check_id == "md_05_terminated_rep_orphan_customer" for f in dirty.findings
            )
            for f in (*dirty.findings, *dirty.todo_ranked):
                assert f.affected_amount_cents == 0
                for bad in ("近期销售", "应收", "42000", "88000", "¥420", "¥880", "cents"):
                    assert bad not in f.detail
                if role == "scm":
                    assert "离职遗留大客户" not in f.detail
                    assert "离职遗留大客户" not in f.entity_key

            flt = resolve_filters(
                s,
                viewer,
                period_start="2026-12-01",
                period_end="2026-12-16",
                as_of_date="2026-12-15",
            )
            adv, _ = build_advisor_draft(
                s, viewer, flt, message="做一次资金安全带和账本体检"
            )
            joined_adv = adv.reply + "\n" + "\n".join(adv.bullets)
            for bad in ("近期销售", "应收", "420.00", "880.00", "42000", "88000"):
                assert bad not in joined_adv, f"{role} AI 泄漏 {bad!r}: {joined_adv}"
            if role == "scm":
                assert "离职遗留大客户" not in joined_adv

        # 2) MCP 工具 get_safety_floor_and_dirty_check
        tk = ShangmaoMcpToolset(
            lambda v=viewer: v,
            config_dir=tmp_path,
        )
        mcp_out = tk.get_safety_floor_and_dirty_check(as_of_date="2026-12-15")
        mcp_findings = mcp_out["master_dirty"]["findings"]
        assert mcp_findings
        for item in mcp_findings:
            assert item["affected_amount_cents"] == 0
            for bad in ("近期销售", "应收", "42000", "88000", "cents"):
                assert bad not in item["detail"]
            if role == "scm":
                assert "离职遗留大客户" not in item["detail"]

        # 3) V2 HTTP /api/v2/health/master-dirty + /api/v2/health/expiry-clearance
        app = create_app(config_dir=tmp_path, local_identity=(t, f"{role}-1", role))
        client = TestClient(app)
        auth = (f"{role}-1", "Wo56TestPass!2026")
        r_dirty = client.get("/api/v2/health/master-dirty?as_of_date=2026-12-15", auth=auth)
        assert r_dirty.status_code == 200, r_dirty.text
        for item in r_dirty.json()["findings"]:
            assert item["affected_amount_cents"] == 0
            for bad in ("近期销售", "应收", "42000", "88000", "cents"):
                assert bad not in item["detail"]
            if role == "scm":
                assert "离职遗留大客户" not in item["detail"]

        r_exp = client.get("/api/v2/health/expiry-clearance?as_of_date=2026-12-15", auth=auth)
        assert r_exp.status_code == 200, r_exp.text
        exp_body = r_exp.json()
        assert contains_sensitive_keys(exp_body, role) == [], (
            f"{role} /api/v2/health/expiry-clearance 存在禁现键: "
            f"{contains_sensitive_keys(exp_body, role)}"
        )


def test_wo55_six_integrity_fixes_contract(admin_engine, as_role, seed) -> None:
    """Z-P1-01/02/07/08 & Z-P2-02/03 全量真库回归。"""
    t = seed.tenant_id

    # Z-P2-02: 空租户守恒校验严禁假绿
    with as_role(t, "boss-1", "boss") as s:
        empty_rep = query_working_capital_report(s, t, "2026-12-15", role="boss")
        assert empty_rep["working_capital"]["status"] == "pending_verification"
        assert empty_rep["conservation_check"]["all_ok"] is False
        assert empty_rep["conservation_check"]["inventory_ok"] is False
        assert empty_rep["conservation_check"]["ar_store_ok"] is False
        assert empty_rep["conservation_check"]["ap_net_ok"] is False

    # 造数：12-15 快照（酸奶 12-29 到期未过期，苏打 12-10 已过期；未来 12-20 生效业务员；
    # legacy_unknown 业务员；渠道/经营单元 canonical_key 绑定且 valid_to=12-15 含当日）
    pkg = _make_pkg(
        t,
        f"wo56-wc-main-{t}",
        customers=[
            {"external_code": "C-E1", "name": "东区好店", "customer_role": "terminal"},
            {"external_code": "C-W1", "name": "西区大客户", "customer_role": "terminal"},
        ],
        products=[
            {
                "sku": "SKU-YOG",
                "name": "低温发酵酸奶",
                "base_category": "乳品",
                "unit_cost": "49.00",
            },
            {
                "sku": "SKU-SOD",
                "name": "冰爽苏打水",
                "base_category": "饮品",
                "unit_cost": "28.00",
            },
        ],
        warehouses=[{"name": "一号主仓", "warehouse_type": "main", "is_sellable": True}],
        assignments=[
            {
                "customer_name": "东区好店",
                "rep_user_id": "rep-a",
                "valid_from": "2026-01-01",
                "assignment_source": "erp_master",
            },
            {
                # 未来生效（12-20 > 12-15 快照日）：即使 as_of=12-31 也不得污染 12-15 归属
                "customer_name": "东区好店",
                "rep_user_id": "rep-b",
                "valid_from": "2026-12-20",
                "assignment_source": "erp_master",
            },
            {
                # 未验证 legacy_unknown 归属：不得被 active_reps 计入造成多人共享误判
                "customer_name": "东区好店",
                "rep_user_id": "rep-legacy",
                "valid_from": "2026-01-01",
                "assignment_source": "legacy_unknown",
            },
            {
                "customer_name": "西区大客户",
                "rep_user_id": "rep-b",
                "valid_from": "2026-01-01",
                "assignment_source": "erp_master",
            },
        ],
        inv_rows=[
            {
                "snapshot_date": "2026-12-15",
                "snapshot_scope": "full",
                "warehouse_name": "一号主仓",
                "sku": "SKU-YOG",
                "on_hand": "20",
                "available": "20",
                "expiry_date": "2026-12-29",
                "unit_cost": "49.00",
                "book_value": "980.00",
                "cost_source": "snapshot_total",
            },
            {
                "snapshot_date": "2026-12-15",
                "snapshot_scope": "full",
                "warehouse_name": "一号主仓",
                "sku": "SKU-SOD",
                "on_hand": "5",
                "available": "5",
                "expiry_date": "2026-12-10",
                "unit_cost": "28.00",
                "book_value": "140.00",
                "cost_source": "snapshot_total",
            },
        ],
        ar_rows=[
            {
                "snapshot_date": "2026-12-15",
                "snapshot_scope": "full",
                "customer_name": "东区好店",
                "balance": "1500.00",
                "bucket_0_30": "1500.00",
                "bucket_31_60": "0.00",
                "bucket_61_90": "0.00",
                "bucket_91_plus": "0.00",
                "bucket_unknown": "0.00",
                "credit_balance": "0.00",
                "overdue_1_30": "0.00",
                "overdue_31_60": "0.00",
                "overdue_61_plus": "0.00",
                "overdue_unknown": "0.00",
            },
            {
                "snapshot_date": "2026-12-15",
                "snapshot_scope": "full",
                "customer_name": "西区大客户",
                "balance": "2800.00",
                "bucket_0_30": "2800.00",
                "bucket_31_60": "0.00",
                "bucket_61_90": "0.00",
                "bucket_91_plus": "0.00",
                "bucket_unknown": "0.00",
                "credit_balance": "0.00",
                "overdue_1_30": "0.00",
                "overdue_31_60": "0.00",
                "overdue_61_plus": "0.00",
                "overdue_unknown": "0.00",
            },
        ],
        ap_rows=[
            {
                "snapshot_date": "2026-12-15",
                "snapshot_scope": "full",
                "supplier_code": "SUP-1",
                "supplier_name": "星河饮品",
                "balance": "1000.00",
                "payable": "1000.00",
                "prepayment": "0.00",
                "overdue": "0.00",
                "due_7d": "500.00",
                "due_30d": "500.00",
                "due_later": "0.00",
                "due_unknown": "0.00",
            }
        ],
    )
    with Session(admin_engine) as sa, sa.begin():
        import_package(sa, pkg)
        canon_e1 = sa.scalar(
            text(
                "SELECT canonical_key FROM v_canonical_customers"
                " WHERE tenant_id = :t AND name = '东区好店'"
            ),
            {"t": t},
        )
        assert canon_e1 is not None
        sa.execute(
            text(
                "INSERT INTO ont_dimensions (tenant_id, dim_key, name, target_entity_type)"
                " VALUES (:t, 'channel', '渠道', 'customer'),"
                "        (:t, 'business_unit', '经营单元', 'customer')"
                " ON CONFLICT (tenant_id, dim_key) DO NOTHING"
            ),
            {"t": t},
        )
        sa.execute(
            text(
                "INSERT INTO ont_dimension_nodes (tenant_id, dim_key, node_key, code, name)"
                " VALUES (:t, 'channel', 'ch:ka', 'KA', 'KA商超'),"
                "        (:t, 'business_unit', 'bu:east', 'EAST', '华东大区')"
            ),
            {"t": t},
        )
        sa.execute(
            text(
                "INSERT INTO ont_entity_dimension_bindings"
                " (tenant_id, binding_key, entity_type, entity_key, dim_key, node_key,"
                "  valid_from, valid_to)"
                " VALUES (:t, 'bk-ch-e1', 'customer', :ek, 'channel', 'ch:ka',"
                "         '2026-01-01', '2026-12-15'),"
                "        (:t, 'bk-bu-e1', 'customer', :ek, 'business_unit', 'bu:east',"
                "         '2026-01-01', '2026-12-15')"
            ),
            {"t": t, "ek": canon_e1},
        )

    # Z-P1-01 / Z-P1-02 / Z-P1-08：以未来月末 as_of=2026-12-31 查询
    with as_role(t, "boss-1", "boss") as s:
        rep = query_working_capital_report(s, t, "2026-12-31", role="boss")
        inv = rep["inventory_capital"]
        assert inv["sellable_main_value_cents"] == 98_000, "12-29 到期酸奶不应被未来 12-31 判过期"
        assert inv["expired_in_sellable_value_cents"] == 14_000
        assert any("2026-12-15" in d for d in inv["disclosures"])

        rep_map = {r["unit_key"]: r for r in rep["unit_breakdowns"]["rep"]}
        assert "__pool__:multi_rep" not in rep_map, (
            "12-20 未来归属与 legacy_unknown 不得造成多人共享"
        )
        assert rep_map["rep:rep-a"]["ar_net_balance_cents"] == 150_000
        assert rep_map["rep:rep-b"]["ar_net_balance_cents"] == 280_000

        ch_map = {r["unit_key"]: r for r in rep["unit_breakdowns"]["channel"]}
        assert "ch:KA商超" in ch_map, f"渠道绑定应命中 KA商超，实际: {list(ch_map)}"
        assert ch_map["ch:KA商超"]["ar_net_balance_cents"] == 150_000

        unit_map = {r["unit_key"]: r for r in rep["unit_breakdowns"]["unit"]}
        assert "unit:bu:华东大区" in unit_map
        assert unit_map["unit:bu:华东大区"]["ar_net_balance_cents"] == 150_000
        assert rep["conservation_check"]["all_ok"] is True

    # Z-P1-07: 仅填 overdue_1_30（其余 3 列省略）-> 导入器标 conflict，聚合绝不 ready
    partial_ov_pkg = _make_pkg(
        t,
        f"wo56-partial-ov-{t}",
        ar_rows=[
            {
                "snapshot_date": "2026-12-16",
                "customer_name": "东区好店",
                "balance": "100.00",
                "bucket_0_30": "100.00",
                "bucket_31_60": "0.00",
                "bucket_61_90": "0.00",
                "bucket_91_plus": "0.00",
                "bucket_unknown": "0.00",
                "credit_balance": "0.00",
                "overdue_1_30": "50.00",
            }
        ],
    )
    with Session(admin_engine) as sa, sa.begin():
        import_package(sa, partial_ov_pkg)
    with as_role(t, "boss-1", "boss") as s:
        ov_src = s.scalar(
            text(
                "SELECT overdue_source FROM std_ar_snapshots"
                " WHERE tenant_id = :t AND snapshot_date = '2026-12-16'"
            ),
            {"t": t},
        )
        assert ov_src == "conflict"
        rep_ov = query_working_capital_report(s, t, "2026-12-16", role="boss")
        assert rep_ov["ar_aging"]["overdue_status"] == "conflict"
        assert rep_ov["ar_aging"]["contract_overdue"] is None
        assert rep_ov["ar_aging"]["conflict_overdue_row_count"] == 1

    # DB CHECK 拦截直接写入残缺 erp_native 逾期行
    with Session(admin_engine) as sa:
        cid_e1 = sa.scalar(
            text(
                "SELECT customer_id FROM std_customers"
                " WHERE tenant_id = :t AND name = '东区好店'"
            ),
            {"t": t},
        )
        with pytest.raises(IntegrityError):
            sa.execute(
                text(
                    "INSERT INTO std_ar_snapshots"
                    " (tenant_id, snapshot_date, customer_id, balance_cents,"
                    "  overdue_1_30_cents, aging_source, overdue_source)"
                    " VALUES (:t, '2026-12-17', :cid, 10000, 5000, 'missing', 'erp_native')"
                ),
                {"t": t, "cid": cid_e1},
            )
            sa.commit()
        sa.rollback()

    # Z-P2-03: 同批混用 full/partial 被导入器拒收；跨批同日混用时不漏客户且标 partial_scope
    mixed_batch_pkg = _make_pkg(
        t,
        f"wo56-mixed-batch-{t}",
        ar_rows=[
            {
                "snapshot_date": "2026-12-18",
                "customer_name": "东区好店",
                "balance": "1000.00",
                "snapshot_scope": "full",
            },
            {
                "snapshot_date": "2026-12-18",
                "customer_name": "西区大客户",
                "balance": "500.00",
                "snapshot_scope": "partial",
            },
        ],
    )
    with Session(admin_engine) as sa, pytest.raises(ImportRejected, match="混用了 full 与 partial"):
        import_package(sa, mixed_batch_pkg)
        sa.rollback()

    # 模拟两批分别写入同日 full + partial
    pkg_f = _make_pkg(
        t,
        f"wo56-mix-f-{t}",
        ar_rows=[
            {
                "snapshot_date": "2026-12-19",
                "customer_name": "东区好店",
                "balance": "1000.00",
                "snapshot_scope": "full",
            }
        ],
    )
    pkg_p = _make_pkg(
        t,
        f"wo56-mix-p-{t}",
        ar_rows=[
            {
                "snapshot_date": "2026-12-19",
                "customer_name": "西区大客户",
                "balance": "500.00",
                "snapshot_scope": "partial",
            }
        ],
    )
    with Session(admin_engine) as sa, sa.begin():
        import_package(sa, pkg_f)
        import_package(sa, pkg_p)
    with as_role(t, "boss-1", "boss") as s:
        rep_mix = query_working_capital_report(s, t, "2026-12-19", role="boss")
        ar_mix = rep_mix["ar_aging"]
        assert ar_mix["snapshot_scope"] == "mixed"
        assert ar_mix["balance_status"] == "partial_scope"
        assert ar_mix["row_count"] == 2
        assert ar_mix["ar_net_balance_cents"] == 150_000
        assert any("full 与 partial" in d for d in ar_mix["disclosures"])
        assert rep_mix["conservation_check"]["ar_store_ok"] is False


def test_zp1_09_zp1_13_zp1_14_zp1_15_pg_contract(
    admin_engine, as_role, seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Z-P1-09 脱敏 + Z-P1-13 Webhook 日志 + Z-P1-14 品牌键统一 + Z-P1-15 落库校验。"""
    t = seed.tenant_id
    pkg = _make_pkg(
        t,
        f"wo56-sec-reb-{t}",
        customers=[{"external_code": "C-1", "name": "东区好店", "customer_role": "terminal"}],
        products=[
            {
                "sku": "SKU-CANARY",
                "name": "金丝雀绝密特供牛奶",
                "base_category": "饮品",
                "unit_cost": "32.80",
            },
            {
                "sku": "SKU-ONT",
                "name": "清润矿泉水",
                "base_category": "水饮",
                "unit_cost": "10.00",
            },
        ],
        sales_orders=[
            {"doc_no": "SO-R1", "business_date": "2026-12-10", "customer_name": "东区好店"}
        ],
        sales_order_lines=[
            {
                "doc_no": "SO-R1",
                "line_no": "1",
                "sku": "SKU-CANARY",
                "trade_unit": "箱",
                "base_unit": "箱",
                "trade_qty": "10",
                "base_qty": "10",
                "trade_unit_price": "155.40",
                "unit_cost": "32.80",
            },
            {
                "doc_no": "SO-R1",
                "line_no": "2",
                "sku": "SKU-ONT",
                "trade_unit": "箱",
                "base_unit": "箱",
                "trade_qty": "5",
                "base_qty": "5",
                "trade_unit_price": "40.00",
                "unit_cost": "10.00",
            },
        ],
    )
    with Session(admin_engine) as sa, sa.begin():
        import_package(sa, pkg)
        sa.execute(
            text(
                "INSERT INTO ont_dimensions (tenant_id, dim_key, name, target_entity_type)"
                " VALUES (:t, 'brand', '品牌', 'product')"
                " ON CONFLICT (tenant_id, dim_key) DO NOTHING"
            ),
            {"t": t},
        )
        sa.execute(
            text(
                "INSERT INTO ont_dimension_nodes (tenant_id, dim_key, node_key, code, name)"
                " VALUES (:t, 'brand', 'br:qingrun', 'QINGRUN', '清润品牌')"
            ),
            {"t": t},
        )
        sa.execute(
            text(
                "INSERT INTO ont_entity_dimension_bindings"
                " (tenant_id, binding_key, entity_type, entity_key, dim_key, node_key, valid_from)"
                " VALUES (:t, 'bk-br-ont', 'product', 'sku:SKU-ONT', 'brand', 'br:qingrun',"
                "         '2026-01-01')"
            ),
            {"t": t},
        )

    boss = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
    with as_role(t, "boss-1", "boss") as s:
        # 1) Z-P1-09: 实体占位符夹带金额 & 跨字段金额拆分
        r1, sum1 = sanitize_prompt_texts(s, boss, ["进价是金丝雀绝密特供牛奶32.8"])
        assert "金丝雀绝密特供牛奶" not in r1[0]
        assert "32.8" not in r1[0]
        assert sum1.entities_masked >= 1 and sum1.patterns_masked >= 1

        r2, sum2 = sanitize_prompt_texts(s, boss, ["进价是", "32.8"])
        assert "32.8" not in r2[1]
        assert sum2.patterns_masked >= 1

        r3, sum3 = sanitize_prompt_texts(s, boss, ["进价是", "金丝雀绝密特供牛奶", "32.8"])
        assert "金丝雀绝密特供牛奶" not in r3[1]
        assert "32.8" not in r3[2]
        assert sum3.entities_masked >= 1 and sum3.patterns_masked >= 1

        # 2) Z-P1-14: cat:饮品与饮品同口径；ont:QINGRUN命中；未命中标 brand_not_found
        p_cat = BrandRebateProtocol(
            brand="cat:饮品",
            period="2026-12",
            written_protocol_ref="PROTO-1",
            valid_from=date(2026, 12, 1),
            valid_to=date(2026, 12, 31),
            protocol_basis="erp_net_sales",
            tiers=(RebateTierStep(10_000_000, Decimal("0.02")),),
        )
        p_bare = BrandRebateProtocol(
            brand="饮品",
            period="2026-12",
            written_protocol_ref="PROTO-2",
            valid_from=date(2026, 12, 1),
            valid_to=date(2026, 12, 31),
            protocol_basis="erp_net_sales",
            tiers=(RebateTierStep(10_000_000, Decimal("0.02")),),
        )
        p_ont = BrandRebateProtocol(
            brand="ont:QINGRUN",
            period="2026-12",
            written_protocol_ref="PROTO-3",
            valid_from=date(2026, 12, 1),
            valid_to=date(2026, 12, 31),
            protocol_basis="erp_net_sales",
            tiers=(RebateTierStep(10_000_000, Decimal("0.02")),),
        )
        p_missing = BrandRebateProtocol(
            brand="cat:不存在的品类",
            period="2026-12",
            written_protocol_ref="PROTO-4",
            valid_from=date(2026, 12, 1),
            valid_to=date(2026, 12, 31),
            protocol_basis="erp_net_sales",
            tiers=(RebateTierStep(10_000_000, Decimal("0.02")),),
        )
        reb_out = {
            r.brand: r
            for r in evaluate_brand_rebate_tiers_db(
                s, t, protocols=[p_cat, p_bare, p_ont, p_missing], as_of_date=date(2026, 12, 15)
            )
        }
        assert reb_out["cat:饮品"].achieved_cents == 155_400
        assert reb_out["饮品"].achieved_cents == 155_400
        assert reb_out["ont:QINGRUN"].achieved_cents == 20_000
        assert reb_out["cat:不存在的品类"].enabled is False
        assert reb_out["cat:不存在的品类"].status == "brand_not_found"

        # 3) Z-P1-13: Webhook 投递异常日志零 token 落库与零 token 回显
        secret_url = "https://open.feishu.cn/open-apis/bot/v2/hook/feishutoken99999"
        sub = create_webhook_subscription(
            s,
            tenant_id=t,
            name="飞书高管群",
            channel="feishu_webhook",
            webhook_url=secret_url,
            audience_level="executive",
            created_by="boss-1",
        )
        brief = GroupBriefContent(
            title="晨报",
            report_kind="morning",
            report_date="2026-12-15",
            audience_level="executive",
            highlights=("净销售 ¥1,554.00",),
            footnote="测试",
            pc_url="https://cockpit.example.com",
            mobile_url="https://cockpit.example.com/m",
            structured_metrics={"net_sales_cents": 155_400},
        )

        def _fail_connect(_req: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError(f"connect failed url={secret_url}")

        with httpx.Client(transport=httpx.MockTransport(_fail_connect)) as mock_cli:
            outcome = deliver_webhook_brief(
                s,
                sub,
                brief,
                http_client=mock_cli,
                max_retries=1,
                backoff_seconds=0,
            )
        assert outcome.status == "failed"
        assert "feishutoken99999" not in outcome.error_message
        raw_db_err = s.scalar(
            text(
                "SELECT error_message FROM im_webhook_delivery_logs"
                " WHERE delivery_id = :did"
            ),
            {"did": outcome.delivery_id},
        )
        assert raw_db_err is not None and "feishutoken99999" not in str(raw_db_err)
        logs = list_webhook_delivery_logs(s, tenant_id=t, limit=10)
        assert logs and "feishutoken99999" not in logs[0]["error_message"]

        # 4) Z-P1-15: save_remote_brain_config 遵循 SMB_ADVISOR_ALLOWED_HOSTS 与 key_file_ref 边界
        monkeypatch.delenv("SMB_REMOTE_BRAIN_ALLOWED_HOSTS", raising=False)
        monkeypatch.setenv("SMB_ADVISOR_ALLOWED_HOSTS", "advisor.example.com")
        with pytest.raises(RemoteBrainUrlError, match="白名单"):
            save_remote_brain_config(
                s,
                t,
                cloud_base_url="https://brain.example.com",
                instance_id="inst_x",
                pubkey_fingerprint="0" * 16,
                key_file_ref=str(tmp_path / "keys" / "k.key"),
                is_enabled=True,
                updated_by="boss-1",
                config_dir=tmp_path,
            )
        with pytest.raises(RemoteBrainUrlError, match="越界"):
            save_remote_brain_config(
                s,
                t,
                cloud_base_url="https://advisor.example.com",
                instance_id="inst_x",
                pubkey_fingerprint="0" * 16,
                key_file_ref="/etc/passwd",
                is_enabled=True,
                updated_by="boss-1",
                config_dir=tmp_path,
            )
