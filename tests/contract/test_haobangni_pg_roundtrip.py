"""好帮你 D 系列（haobangni）端到端 PostgreSQL 契约测试。

验证完整闭环：
本地合成好帮你后端 → `run_auto_fetch("好帮你")` 自动登录/拉取 8 表 → `dealer_bundle` 无损转译
→ 写入真实 PostgreSQL（含 FORCE RLS、AP 守恒 CHECK、全库零增量幂等复导）
→ 点亮经营驾驶舱总览 / 财务 / 采购 / 费用与经营资金占用。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters, query_overview
from shangmao.api.cockpit_queries_l23 import (
    query_expenses_roi,
    query_finance,
    query_procurement,
)
from shangmao.connectors.auto_fetch import AutoFetchCredentials, run_auto_fetch
from shangmao.db.session import owner_session, rls_session
from shangmao.finance.working_capital import compute_ap_maturity, compute_ar_aging
from tests.unit.test_haobangni_fetcher import REPO_ROOT, _make_mock_hbn_server

pytestmark = pytest.mark.contract


def test_haobangni_auto_fetch_pg_roundtrip_idempotent_and_cockpit_unlock(
    seed, tmp_path: Path
) -> None:
    t = seed.tenant_id
    server, base_url, _state = _make_mock_hbn_server()
    try:
        out_dir = tmp_path / "hbn_pg_out"
        home_dir = tmp_path / "hbn_home"
        creds = AutoFetchCredentials(
            host=base_url,
            account="demo_boss",
            password="Secret#2026",
        )

        # 第 1 次完整自动拉取 + 入库 PostgreSQL
        with owner_session() as db:
            res1 = run_auto_fetch(
                "好帮你D系列",
                tenant_id=t,
                home_dir=home_dir,
                creds=creds,
                session=db,
                start_date="2026-12-11",
                end_date="2026-12-12",
                out_dir=out_dir,
                import_to_db=True,
                repo_root=REPO_ROOT,
            )
        assert res1.ok is True, res1.message
        assert res1.skipped_as_duplicate is False
        assert res1.batch_id is not None

        # 第 2 次相同窗口重放：严格零增行幂等
        with owner_session() as db:
            res2 = run_auto_fetch(
                "haobangni",
                tenant_id=t,
                home_dir=home_dir,
                creds=creds,
                session=db,
                start_date="2026-12-11",
                end_date="2026-12-12",
                out_dir=out_dir,
                import_to_db=True,
                repo_root=REPO_ROOT,
            )
        assert res2.ok is True, res2.message
        assert res2.skipped_as_duplicate is True

        # 验证数据库内核心金额、AP 守恒（payable=1000, prepayment=200, balance=800）与 RLS 隔离
        with rls_session(t, "boss-user", "boss") as s:
            ap_row = s.execute(
                text(
                    "SELECT balance_cents, payable_cents, prepayment_cents, maturity_source "
                    "FROM std_ap_snapshots WHERE tenant_id = :t AND supplier_code = 'S001'"
                ),
                {"t": t},
            ).mappings().one()
            assert ap_row["balance_cents"] == 80000
            assert ap_row["payable_cents"] == 100000
            assert ap_row["prepayment_cents"] == 20000
            assert ap_row["maturity_source"] == "missing"

            viewer = ViewerContext(
                tenant_id=t,
                user_id="boss-user",
                role="boss",
                display_name="老板",
                is_demo=False,
            )
            today_iso = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
            filters = CockpitFilters(
                period_start="2026-12-11",
                period_end="2026-12-13",
                as_of_date=today_iso,
            )
            ov = query_overview(s, viewer, filters)
            assert ov.data["kpi"]["gross_sales_cents"] == 20_000
            assert ov.data["kpi"]["returns_cents"] == 2_500
            assert ov.data["kpi"]["net_sales_cents"] == 17_500

            fin = query_finance(s, viewer, filters)
            assert fin.data["kpi"]["ar_balance_cents"] == 19_500
            assert fin.data["kpi"]["payment_total_cents"] == 8_000

            proc = query_procurement(s, viewer, filters)
            assert proc.availability.status == "ready"
            assert proc.data["kpi"]["total_po_amount_cents"] == 33_600
            assert proc.data["kpi"]["pending_available"] == 0

            exp = query_expenses_roi(s, viewer, filters)
            assert exp.availability.status != "locked"
            assert exp.data["kpi"]["total_fee_cents"] == 3_500

            # 第 9 表盘盈盘亏（std_inventory_moves）：1 盘盈 + 1 盘亏
            move_rows = s.execute(
                text(
                    "SELECT move_kind, base_qty, from_warehouse, to_warehouse "
                    "FROM std_inventory_moves WHERE tenant_id = :t ORDER BY base_qty DESC"
                ),
                {"t": t},
            ).mappings().all()
            assert len(move_rows) == 2
            assert move_rows[0]["move_kind"] == "adjust"
            assert move_rows[0]["to_warehouse"] == "一号主仓"
            assert move_rows[0]["from_warehouse"] is None
            assert move_rows[1]["from_warehouse"] == "一号主仓"
            assert move_rows[1]["to_warehouse"] is None

        # 业务员角色物理零权限隔离 AP（PostgreSQL 表级 REVOKE + FORCE RLS 验证）
        with (
            rls_session(t, "业务员甲", "sales") as s_sales,
            pytest.raises(ProgrammingError),
        ):
            s_sales.execute(
                text("SELECT COUNT(*) FROM std_ap_snapshots WHERE tenant_id = :t"),
                {"t": t},
            ).scalar()
    finally:
        server.shutdown()
        server.server_close()


def test_haobangni_pg_ar_aging_overdue_and_ap_maturity_ready(
    seed, tmp_path: Path
) -> None:
    """验证启用逐单 AR/AP 接口后，PostgreSQL 内自然账龄、合同逾期与应付五档到期全部 ready。"""
    t = seed.tenant_id
    server, base_url, _state = _make_mock_hbn_server(
        enable_ar_bills=True,
        enable_ap_bills=True,
        include_zero_normal_supplier=True,
    )
    try:
        out_dir = tmp_path / "hbn_pg_wc_out"
        home_dir = tmp_path / "hbn_pg_wc_home"
        creds = AutoFetchCredentials(
            host=base_url,
            account="demo_boss",
            password="Secret#2026",
        )
        with owner_session() as db:
            res = run_auto_fetch(
                "haobangni",
                tenant_id=t,
                home_dir=home_dir,
                creds=creds,
                session=db,
                start_date="2026-12-11",
                end_date="2026-12-12",
                out_dir=out_dir,
                import_to_db=True,
                repo_root=REPO_ROOT,
            )
        assert res.ok is True, res.message

        today_iso = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
        with rls_session(t, "boss-user", "boss") as s:
            ar_wc = compute_ar_aging(s, t, today_iso, role="boss")
            assert ar_wc["aging_status"] == "ready"
            assert ar_wc["overdue_status"] == "ready"
            assert ar_wc["natural_aging"]["bucket_0_30_cents"] == 10_000
            assert ar_wc["natural_aging"]["bucket_31_60_cents"] == 9_500
            assert ar_wc["contract_overdue"]["overdue_1_30_cents"] == 9_500
            assert ar_wc["contract_overdue"]["overdue_total_cents"] == 9_500

            ap_wc = compute_ap_maturity(s, t, today_iso, role="boss")
            assert ap_wc["gross_status"] == "ready"
            assert ap_wc["maturity_status"] == "ready"
            # S001 (300/200/300/200) + S002 (400/0/0/0) -> overdue=700, 7d=200, 30d=300, later=200
            assert ap_wc["maturity"]["overdue_cents"] == 70_000
            assert ap_wc["maturity"]["due_7d_cents"] == 20_000
            assert ap_wc["maturity"]["due_30d_cents"] == 30_000
            assert ap_wc["maturity"]["due_later_cents"] == 20_000
    finally:
        server.shutdown()
        server.server_close()
