"""WO-55 PostgreSQL 合同测试：0040 迁移可逆性、FORCE RLS 渗透、三态勾稽、四分量守恒与端到端。"""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import Session

from shangmao.api.ai_advisor import build_advisor_draft
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries_core import resolve_filters
from shangmao.api.cockpit_queries_l23 import query_finance
from shangmao.demo import DEMO_AS_OF, DEMO_TENANT, seed_demo
from shangmao.finance.working_capital import query_working_capital_report
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.mcp_server.tools import ShangmaoMcpToolset

pytestmark = pytest.mark.contract
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_pkg(
    tenant_id: str,
    batch_hash: str,
    *,
    ar_rows: list[dict[str, object]],
    ap_rows: list[dict[str, object]] | None = None,
    inv_rows: list[dict[str, object]] | None = None,
    customers: list[dict[str, object]] | None = None,
    assignments: list[dict[str, object]] | None = None,
) -> StandardPackage:
    tables: dict[str, list[dict[str, object]]] = {}
    if customers:
        tables["customers"] = customers
    if assignments:
        tables["assignments"] = assignments
    if inv_rows:
        tables["products"] = [
            {"sku": "SKU-A", "name": "冰红茶箱", "base_category": "饮料"},
            {"sku": "SKU-B", "name": "苏打水箱", "base_category": "饮料"},
        ]
        tables["warehouses"] = [
            {"name": "一号主仓", "warehouse_type": "main"},
            {"name": "残次隔离仓", "warehouse_type": "damaged"},
            {"name": "虚拟在途仓", "warehouse_type": "virtual"},
        ]
        tables["inventory_snapshots"] = inv_rows
    if ar_rows:
        tables["ar_snapshots"] = ar_rows
    if ap_rows:
        tables["ap_snapshots"] = ap_rows
    return StandardPackage(
        tenant_id=tenant_id,
        batch_hash=batch_hash,
        data_cutoff_at="2026-10-15T20:00:00+08:00",
        exporter_name="wo55-test",
        tables=tables,
    )


def test_0040_migration_upgrade_downgrade_reupgrade(admin_engine) -> None:
    """0040 严格可逆：降级到 0039 再降到 0038 再升回 head，FORCE RLS 与授权全部还原。"""
    cfg = Config(str(_REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_REPO_ROOT / "migrations"))

    def _has_ap(eng) -> bool:
        with Session(eng) as s:
            return bool(
                s.scalar(
                    text(
                        "SELECT 1 FROM pg_tables"
                        " WHERE schemaname='public' AND tablename='std_ap_snapshots'"
                    )
                )
            )

    assert _has_ap(admin_engine) is True
    try:
        command.downgrade(cfg, "0039_wo54_audit_remediation")
        assert _has_ap(admin_engine) is False
        command.downgrade(cfg, "0038_audit_remediation")
        assert _has_ap(admin_engine) is False
    finally:
        command.upgrade(cfg, "head")

    assert _has_ap(admin_engine) is True
    with Session(admin_engine) as s:
        rls_row = s.execute(
            text(
                "SELECT relrowsecurity, relforcerowsecurity"
                " FROM pg_class WHERE relname = 'std_ap_snapshots'"
            )
        ).one()
        assert bool(rls_row[0]) is True and bool(rls_row[1]) is True
        assert not s.scalar(
            text("SELECT has_table_privilege('smb_sales', 'std_ap_snapshots', 'SELECT')")
        )
        assert not s.scalar(
            text(
                "SELECT has_column_privilege('smb_sales', 'std_ar_snapshots',"
                " 'bucket_0_30_cents', 'SELECT')"
            )
        )
        assert s.scalar(
            text(
                "SELECT has_column_privilege('smb_sales', 'std_ar_snapshots',"
                " 'balance_cents', 'SELECT')"
            )
        )


def test_wo55_pg_rls_penetration_and_raw_documents_ap_isolation(
    admin_engine, as_role, seed
) -> None:
    """验证 6 角色 + 跨租户 + raw_documents 旁路阻断：sales/ops/scm 均无法读 AP 数据。"""
    t1 = seed.tenant_id
    t2 = f"{seed.tenant_id}-other"
    pkg1 = _make_pkg(
        t1,
        f"wo55-rls-{t1}",
        customers=[
            {"external_code": "C1", "name": "甲店", "customer_role": "terminal"},
            {"external_code": "C2", "name": "乙店", "customer_role": "terminal"},
        ],
        assignments=[
            {"customer_name": "甲店", "rep_user_id": "rep-1", "valid_from": "2026-01-01"},
            {"customer_name": "乙店", "rep_user_id": "rep-2", "valid_from": "2026-01-01"},
        ],
        ar_rows=[
            {
                "snapshot_date": "2026-10-15",
                "customer_name": "甲店",
                "balance": "1000.00",
                "bucket_0_30": "700.00",
                "bucket_31_60": "300.00",
                "bucket_61_90": "0.00",
                "bucket_91_plus": "0.00",
                "bucket_unknown": "0.00",
                "credit_balance": "0.00",
            }
        ],
        ap_rows=[
            {
                "snapshot_date": "2026-10-15",
                "supplier_code": "SUP-1",
                "supplier_name": "甲供应商",
                "balance": "5000.00",
                "payable": "6000.00",
                "prepayment": "1000.00",
                "overdue": "500.00",
                "due_7d": "1500.00",
                "due_30d": "2500.00",
                "due_later": "1500.00",
                "due_unknown": "0.00",
            }
        ],
    )
    pkg2 = _make_pkg(
        t2,
        f"wo55-rls-{t2}",
        ar_rows=[],
        ap_rows=[
            {
                "snapshot_date": "2026-10-15",
                "supplier_code": "SUP-2",
                "supplier_name": "乙供应商",
                "balance": "9999.00",
            }
        ],
    )
    with Session(admin_engine) as sa, sa.begin():
        import_package(sa, pkg1)
        import_package(sa, pkg2)

    # 1) smb_sales：无法查 std_ap_snapshots，无法查 std_ar_snapshots 账龄新列
    with as_role(t1, "rep-1", "sales") as s_sales:
        with pytest.raises(ProgrammingError):
            s_sales.execute(text("SELECT * FROM std_ap_snapshots"))
        s_sales.rollback()
        with pytest.raises(ProgrammingError):
            s_sales.execute(text("SELECT bucket_0_30_cents FROM std_ar_snapshots"))
        s_sales.rollback()
        with pytest.raises(PermissionError):
            query_working_capital_report(s_sales, t1, "2026-10-15", role="sales")

    # 2) ops / scm：PG RLS 令 std_ap_snapshots 与 raw_documents(ap_snapshots) 均返回 0 行
    for non_fin_role in ("ops", "scm"):
        with as_role(t1, f"{non_fin_role}-1", non_fin_role) as s_nf:
            ap_cnt = s_nf.scalar(text("SELECT COUNT(*) FROM std_ap_snapshots"))
            raw_ap_cnt = s_nf.scalar(
                text("SELECT COUNT(*) FROM raw_documents WHERE doc_type = 'ap_snapshots'")
            )
            assert int(ap_cnt or 0) == 0
            assert int(raw_ap_cnt or 0) == 0
            with pytest.raises(PermissionError):
                query_working_capital_report(s_nf, t1, "2026-10-15", role=non_fin_role)

    # 3) boss/finance：仅见本租户 AP，跨租户彻底隔离
    with as_role(t1, "fin-1", "finance") as s_fin:
        sup_codes = s_fin.scalars(text("SELECT supplier_code FROM std_ap_snapshots")).all()
        assert sup_codes == ["SUP-1"]


def test_wo55_financial_truth_three_state_conservation_and_idempotency(
    admin_engine, as_role, seed
) -> None:
    """全面检验：双毛额AP、无复活AR、同日覆写清陈旧账龄、负库存/缺成本三态、多人共享入池与四分量守恒。"""
    t = seed.tenant_id

    # 第 1 天全量快照：客户 C3 欠款 500，第 2 天全量快照中 C3 已结清消失 -> 严禁复活
    day1 = _make_pkg(
        t,
        f"wo55-day1-{t}",
        customers=[
            {"external_code": "C1", "name": "单责超市", "customer_role": "terminal"},
            {"external_code": "C2", "name": "共享大卖场", "customer_role": "terminal"},
            {"external_code": "C3", "name": "已结清老店", "customer_role": "terminal"},
            {"external_code": "C4", "name": "无归属散店", "customer_role": "terminal"},
        ],
        assignments=[
            {
                "customer_name": "单责超市",
                "rep_user_id": "rep-A",
                "valid_from": "2026-01-01",
                "assignment_source": "erp_master",
            },
            {
                "customer_name": "共享大卖场",
                "rep_user_id": "rep-A",
                "valid_from": "2026-01-01",
                "assignment_source": "erp_master",
            },
            {
                "customer_name": "共享大卖场",
                "rep_user_id": "rep-B",
                "valid_from": "2026-01-01",
                "assignment_source": "erp_master",
            },
        ],
        ar_rows=[
            {
                "snapshot_date": "2026-10-14",
                "snapshot_scope": "full",
                "customer_name": "已结清老店",
                "balance": "500.00",
                "bucket_0_30": "500.00",
                "bucket_31_60": "0.00",
                "bucket_61_90": "0.00",
                "bucket_91_plus": "0.00",
                "bucket_unknown": "0.00",
                "credit_balance": "0.00",
            }
        ],
    )
    day2 = _make_pkg(
        t,
        f"wo55-day2-{t}",
        inv_rows=[
            {
                "snapshot_date": "2026-10-15",
                "snapshot_scope": "full",
                "warehouse_name": "一号主仓",
                "sku": "SKU-A",
                "on_hand": "100",
                "available": "90",
                "expiry_date": "2027-01-01",
                "book_value": "5000.00",
                "unit_cost": "50.00",
                "cost_source": "snapshot_total",
            },
            {
                "snapshot_date": "2026-10-15",
                "snapshot_scope": "full",
                "warehouse_name": "残次隔离仓",
                "sku": "SKU-B",
                "on_hand": "10",
                "available": "0",
                "expiry_date": "2026-10-01",
                "book_value": "400.00",
                "unit_cost": "40.00",
                "cost_source": "snapshot_total",
            },
            {
                "snapshot_date": "2026-10-15",
                "snapshot_scope": "full",
                "warehouse_name": "虚拟在途仓",
                "sku": "SKU-A",
                "on_hand": "50",
                "available": "50",
                "book_value": "2500.00",
                "unit_cost": "50.00",
                "cost_source": "snapshot_total",
            },
        ],
        ar_rows=[
            {
                "snapshot_date": "2026-10-15",
                "snapshot_scope": "full",
                "customer_name": "单责超市",
                "balance": "3000.00",
                "bucket_0_30": "1500.00",
                "bucket_31_60": "500.00",
                "bucket_61_90": "500.00",
                "bucket_91_plus": "500.00",
                "bucket_unknown": "0.00",
                "credit_balance": "0.00",
                "overdue_1_30": "500.00",
                "overdue_31_60": "500.00",
                "overdue_61_plus": "0.00",
                "overdue_unknown": "0.00",
            },
            {
                "snapshot_date": "2026-10-15",
                "snapshot_scope": "full",
                "customer_name": "共享大卖场",
                "balance": "2000.00",
                "bucket_0_30": "2200.00",
                "bucket_31_60": "0.00",
                "bucket_61_90": "0.00",
                "bucket_91_plus": "0.00",
                "bucket_unknown": "0.00",
                "credit_balance": "200.00",
                "overdue_1_30": "0.00",
                "overdue_31_60": "0.00",
                "overdue_61_plus": "0.00",
                "overdue_unknown": "0.00",
            },
            {
                "snapshot_date": "2026-10-15",
                "snapshot_scope": "full",
                "customer_name": "无归属散店",
                "balance": "1000.00",
                "bucket_0_30": "1000.00",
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
                # 同一供应商既有应付 10000 又有预付 2000 -> 净额 8000，五档之和必须等于 10000
                "snapshot_date": "2026-10-15",
                "snapshot_scope": "full",
                "supplier_code": "SUP-MIX",
                "supplier_name": "星河饮品",
                "brand_code": "饮料",
                "balance": "8000.00",
                "payable": "10000.00",
                "prepayment": "2000.00",
                "overdue": "1000.00",
                "due_7d": "3000.00",
                "due_30d": "4000.00",
                "due_later": "2000.00",
                "due_unknown": "0.00",
            }
        ],
    )

    with Session(admin_engine) as sa, sa.begin():
        import_package(sa, day1)
        sum1 = import_package(sa, day2)
        # 原样复导全库严格零增行幂等
        sum_dup = import_package(sa, day2)
        assert sum_dup.skipped_as_duplicate is True
        assert sum_dup.batch_id == sum1.batch_id

    with as_role(t, "boss-1", "boss") as s:
        rep = query_working_capital_report(s, t, "2026-10-15", role="boss")
        wc = rep["working_capital"]
        ar = rep["ar_aging"]
        ap = rep["ap_maturity"]
        inv = rep["inventory_capital"]

        # 1) C3 已结清老店绝不复活（AR 总额 = 3000 + 2000 + 1000 = 6000 元 = 600000 分）
        assert ar["ar_net_balance_cents"] == 600_000
        assert ar["aging_status"] == "ready"
        assert ar["natural_aging"]["credit_balance_cents"] == 20_000
        assert ar["natural_aging"]["reconciled_net_cents"] == 600_000

        # 2) AP 独立毛额与五档勾稽（payable=10000, prepayment=2000, balance=8000）
        assert ap["payable_total_cents"] == 1_000_000
        assert ap["prepayment_total_cents"] == 200_000
        assert ap["ap_net_balance_cents"] == 800_000
        assert ap["maturity"]["payable_reconciled_cents"] == 1_000_000

        # 3) 库存占资：主仓 5000 + 残次仓 400 = 5400 元；虚拟仓 2500 已排除且披露，绝不重计死货
        assert inv["inventory_total_cents"] == 540_000
        assert inv["sellable_main_value_cents"] == 500_000
        assert inv["damaged_or_unsellable_value_cents"] == 40_000
        assert inv["virtual_warehouse_row_count"] == 1

        # 4) 净经营资金占用 = 5400 + 6000 + 2000 - 10000 = 3400 元 = 340000 分
        assert wc["status"] == "ready"
        assert wc["working_capital_cents"] == 340_000

        # 5) 四分量独立守恒 + 多人共享门店入池防双计
        assert rep["conservation_check"]["all_ok"] is True
        rep_rows = {r["unit_key"]: r for r in rep["unit_breakdowns"]["rep"]}
        assert rep_rows["rep:rep-A"]["ar_net_balance_cents"] == 300_000
        assert rep_rows["__pool__:multi_rep"]["ar_net_balance_cents"] == 200_000
        assert rep_rows["__pool__:unassigned_rep"]["ar_net_balance_cents"] == 100_000

        # 6) 纯财务包（无销售单）下 /api/workbench/finance 不应 locked，而应 partial 开放
        viewer = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
        flt = resolve_filters(s, viewer, as_of_date="2026-10-15")
        fin_env = query_finance(s, viewer, flt)
        assert fin_env.availability.status == "partial"
        assert fin_env.data["kpi"]["working_capital_cents"] == 340_000

    # 7) 同日仅覆盖余额不带账龄 -> 旧账龄必须被清空并标 missing（防静默陈旧错账）
    day2_bal_only = _make_pkg(
        t,
        f"wo55-day2-balonly-{t}",
        ar_rows=[
            {
                "snapshot_date": "2026-10-15",
                "customer_name": "单责超市",
                "balance": "2800.00",
            }
        ],
    )
    with Session(admin_engine) as sa, sa.begin():
        import_package(sa, day2_bal_only)

    with as_role(t, "boss-1", "boss") as s:
        rep2 = query_working_capital_report(s, t, "2026-10-15", role="boss")
        assert rep2["ar_aging"]["ar_net_balance_cents"] == 580_000
        assert rep2["ar_aging"]["aging_status"] == "partial"
        assert rep2["ar_aging"]["natural_aging"] is None
        assert rep2["ar_aging"]["pending_aging_row_count"] == 1

    # 8) DB CHECK 强守门：违反 payable - prepayment = balance 直接被 PG 拒绝
    with Session(admin_engine) as sa:
        with pytest.raises(IntegrityError):
            sa.execute(
                text(
                    "INSERT INTO std_ap_snapshots"
                    " (tenant_id, snapshot_date, supplier_code, supplier_name,"
                    "  balance_cents, payable_cents, prepayment_cents, maturity_source)"
                    " VALUES (:t, '2026-10-16', 'BAD-1', '冲突供应商', 500, 1000, 200, 'missing')"
                ),
                {"t": t},
            )
            sa.commit()
        sa.rollback()


def test_wo55_demo_e2e_finance_advisor_and_mcp_parity(admin_engine, as_role) -> None:
    """演示账套端到端：seed_demo 资金占用完整就绪，AI 参谋与 MCP 与驾驶舱逐分一致。"""
    with Session(admin_engine) as sa, sa.begin():
        seed_demo(sa)

    with as_role(DEMO_TENANT, "boss-demo", "boss") as s:
        viewer = ViewerContext(
            tenant_id=DEMO_TENANT, user_id="boss-demo", role="boss", is_demo=True
        )
        flt = resolve_filters(s, viewer, as_of_date=DEMO_AS_OF.isoformat())
        fin = query_finance(s, viewer, flt)
        wc_rep = fin.data["working_capital_report"]
        assert wc_rep["working_capital"]["status"] == "ready"
        assert wc_rep["conservation_check"]["all_ok"] is True
        assert wc_rep["ar_aging"]["aging_status"] == "ready"
        assert wc_rep["ap_maturity"]["maturity_status"] == "ready"

        # AI 参谋纯本地直答资金占用与账龄（验证 polish_ctx.eligible is False，绝不外发 LLM）
        adv_res, polish_ctx = build_advisor_draft(
            s,
            viewer,
            flt,
            message="公司现在经营资金占用、91天以上应收账龄和本周到期应付各是多少？",
        )
        assert adv_res.intent == "working_capital"
        assert adv_res.engine_mode != "permission_denied"
        assert polish_ctx.eligible is False
        assert "经营资金占用" in adv_res.reply

    # sales 与 ops 在 AI 参谋问资金占用必须被拦截
    for deny_role in ("sales", "ops"):
        with as_role(DEMO_TENANT, f"{deny_role}-demo", deny_role) as s_d:
            v_d = ViewerContext(
                tenant_id=DEMO_TENANT, user_id=f"{deny_role}-demo", role=deny_role, is_demo=True
            )
            flt_d = resolve_filters(s_d, v_d, as_of_date=DEMO_AS_OF.isoformat())
            res_d, _ = build_advisor_draft(
                s_d,
                v_d,
                flt_d,
                message="帮我看一下经营资金占用和应付账款到期节奏",
            )
            assert res_d.engine_mode == "permission_denied"

    # MCP 工具集与驾驶舱逐分一致，非财务岗位硬拦截
    boss_v = ViewerContext(tenant_id=DEMO_TENANT, user_id="boss-demo", role="boss", is_demo=True)
    toolset = ShangmaoMcpToolset(lambda: boss_v, engine=admin_engine)
    mcp_res = toolset.get_working_capital_and_aging(as_of_date=DEMO_AS_OF.isoformat())
    assert (
        mcp_res["working_capital"]["working_capital_cents"]
        == wc_rep["working_capital"]["working_capital_cents"]
    )

    ops_v = ViewerContext(tenant_id=DEMO_TENANT, user_id="ops-demo", role="ops", is_demo=True)
    ops_ts = ShangmaoMcpToolset(lambda: ops_v, engine=admin_engine)
    with pytest.raises(PermissionError, match="403"):
        ops_ts.get_working_capital_and_aging(as_of_date=DEMO_AS_OF.isoformat())
