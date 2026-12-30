"""V2.1.8 契约测试：新增库存盈亏与费用回单积木、零误报待核与未登录跳转守卫。"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import ViewerContext, contains_sensitive_keys
from shangmao.api.cockpit_queries import CockpitFilters
from shangmao.connectors.adapters.zhoupu import load_zhoupu_package
from shangmao.connectors.manifest import load_manifest
from shangmao.db.session import rls_session
from shangmao.ingest.tabular_importer import import_package
from shangmao.modules.catalog import DATASET_CATALOG, project_dataset
from shangmao.modules.compiler import catalog_metadata_for_role
from shangmao.modules.envelope_cache import EnvelopeCache


def _write_csv(path: Path, rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows(rows)


def _zhoupu_manifest() -> Any:
    root = Path(__file__).resolve().parents[2]
    return load_manifest(root / "configs" / "connectors" / "zhoupu-erp" / "manifest.yaml")


def test_v218_new_blocks_rbac_and_zero_false_pending(
    admin_engine: Any,
    app_engine: Any,
    tmp_path: Path,
) -> None:
    """校验新增 2 块积木的数据准确性、RBAC 隔离以及财务/履约积木零误报待核。"""
    tid = f"t_v218_{uuid4().hex[:6]}"
    d = tmp_path / "zp_v218"
    d.mkdir()

    _write_csv(
        d / "商品档案.csv",
        [
            ["商品名称", "类别", "小单位", "大单位", "单位换算", "小单位条码", "进价(大单位)"],
            ["合成大豆油5L", "粮油", "桶", "箱", "1箱=4桶", "690000000201", "200.00"],
        ],
    )
    _write_csv(
        d / "品牌销售明细.csv",
        [
            [
                "商品名称", "类别", "条码", "客户名称", "仓库",
                "结算数量", "结算价", "结算金额", "订单编号", "结算单编号",
                "订单时间", "结算时间", "业务属性",
            ],
            [
                "合成大豆油5L", "粮油", "690000000201", "合成商超乙", "总仓",
                "10", "65.00", "650.00", "XD2611300009", "XSJS2611300009",
                "2026-11-30 09:00:00", "2026-11-30 10:00:00", "常规销售",
            ],
            [
                "合成大豆油5L", "粮油", "690000000201", "合成商超乙", "总仓",
                "-1", "65.00", "-65.00", "TD2611300010", "THJS2611300010",
                "2026-11-30 11:00:00", "2026-11-30 11:30:00", "常规退货",
            ],
        ],
    )
    _write_csv(
        d / "销售结算明细.csv",
        [
            ["单据编号", "单据类型", "商品名称", "结算数量", "结算价", "结算金额", "成本金额"],
            ["XSJS2611300009", "销售结算单", "合成大豆油5L", "10", "65.00", "650.00", "500.00"],
        ],
    )
    _write_csv(
        d / "应收款汇总表_20261130.csv",
        [
            ["统计时间：2026-11-01 ~ 2026-11-30"],
            ["客户名称", "期末余额", "snapshot_scope"],
            ["合成商超乙", "350.00", "full"],
        ],
    )
    _write_csv(
        d / "盈亏汇总表_202611.csv",
        [
            ["盈亏汇总表"],
            ["统计时间：2026-11-01 ~ 2026-11-30", "仓库：全部"],
            ["商品名称", "条形码", "盈亏类型", "盈亏数量（小）", "盈亏金额"],
            ["合成大豆油5L", "690000000201", "盘盈", "3", "150.00"],
            ["合成大豆油5L", "690000000201", "盘亏", "-1", "-50.00"],
        ],
    )
    _write_csv(
        d / "费用单汇总表_202611.csv",
        [
            ["费用单汇总表"],
            ["统计时间：2026-11-01 ~ 2026-11-30"],
            ["单据类型", "费用类别", "费用金额(元)"],
            ["客户费用单", "大店冲差", "¥25.65"],
        ],
    )
    _write_csv(
        d / "账户收支明细_202611.csv",
        [
            ["账户名称", "单据编号", "单据类型", "单据状态", "收入", "支出", "结算单位"],
            ["浦发银行对公户", "SK2611300009", "收款单", "已审核", "500.00", "0.00", "合成商超乙"],
        ],
    )

    res = load_zhoupu_package(d, tenant_id=tid, manifest=_zhoupu_manifest())
    assert res.package is not None
    with Session(admin_engine) as s, s.begin():
        import_package(s, res.package)

    flt = CockpitFilters(
        period_start="2026-11-30",
        period_end="2026-12-01",
        as_of_date="2026-11-30",
    )

    # 1. boss 视角：新 2 块积木全部 ready，且财务/应收不再误报 partial 或待核，漏斗干净标锁
    with rls_session(tid, "boss-1", "boss", engine=app_engine) as s:
        boss = ViewerContext(tenant_id=tid, user_id="boss-1", role="boss", is_demo=False)
        meta = {
            m["dataset_id"]: m
            for m in catalog_metadata_for_role("boss", session=s, viewer=boss)
        }
        assert meta["fulfillment.inventory_moves"]["ready"] is True
        assert meta["expenses.fee_and_bank_summary"]["ready"] is True
        assert meta["team.order_taker_ranking"]["title"] == "业务员片区与业绩排行"

        cache = EnvelopeCache(s, boss, flt)
        _, mv_raw, mv_tbl, mv_avail = project_dataset(
            cache, DATASET_CATALOG["fulfillment.inventory_moves"], "data_table", {"limit": 10}
        )
        assert mv_avail.status == "ready"
        assert mv_tbl.kind == "data_table"
        assert len(mv_tbl.rows) == 2
        assert mv_raw["rows"][0]["product_display"] == "合成大豆油5L"

        _, _, mv_kpi, mv_k_avail = project_dataset(
            cache, DATASET_CATALOG["fulfillment.inventory_moves"], "kpi_strip", {}
        )
        assert mv_k_avail.status == "ready"
        assert all(not it.pending for it in mv_kpi.items)

        _, exp_raw, exp_kpi, exp_avail = project_dataset(
            cache, DATASET_CATALOG["expenses.fee_and_bank_summary"], "kpi_strip", {}
        )
        assert exp_avail.status == "ready"
        assert exp_raw["total_fee_cents"] == 2565
        assert exp_raw["bank_receipts_total_cents"] == 50000
        assert all(not it.pending for it in exp_kpi.items)

        _, _, fin_kpi, fin_avail = project_dataset(
            cache, DATASET_CATALOG["finance.margin_waterfall"], "kpi_strip", {}
        )
        assert fin_avail.status == "ready"
        assert all(not it.pending for it in fin_kpi.items), fin_kpi.items

        _, _, ar_hbar, ar_avail = project_dataset(
            cache, DATASET_CATALOG["finance.ar_top_balances"], "hbar", {"limit": 10}
        )
        assert ar_avail.status == "ready"
        assert len(ar_hbar.rows) == 1

        _, _, gap_pl, gap_avail = project_dataset(
            cache, DATASET_CATALOG["fulfillment.gap_funnel"], "kpi_strip", {}
        )
        assert gap_avail.status == "locked"
        assert gap_pl.kind == "locked"

    # 2. ops 可读库存盈亏积木且零敏感键泄露，但严禁读取费用回单积木；sales 均禁止
    with rls_session(tid, "ops-1", "ops", engine=app_engine) as s:
        ops = ViewerContext(tenant_id=tid, user_id="ops-1", role="ops", is_demo=False)
        c_ops = EnvelopeCache(s, ops, flt)
        _, ops_raw, ops_pl, _ = project_dataset(
            c_ops, DATASET_CATALOG["fulfillment.inventory_moves"], "data_table", {"limit": 10}
        )
        assert contains_sensitive_keys(ops_raw, "ops") == []
        assert contains_sensitive_keys(ops_pl.model_dump(), "ops") == []
        with pytest.raises(PermissionError):
            project_dataset(
                c_ops, DATASET_CATALOG["expenses.fee_and_bank_summary"], "kpi_strip", {}
            )

    with rls_session(tid, "sales-1", "sales", engine=app_engine) as s:
        sales = ViewerContext(tenant_id=tid, user_id="sales-1", role="sales", is_demo=False)
        c_sales = EnvelopeCache(s, sales, flt)
        with pytest.raises(PermissionError):
            project_dataset(
                c_sales, DATASET_CATALOG["fulfillment.inventory_moves"], "data_table", {"limit": 10}
            )


def test_v218_frontend_builder_scroll_and_unauth_redirect_guard() -> None:
    """前端静态契约校验：预览自动滚动、清理部分口径待核、未登录自动跳登录页。"""
    static_dir = (
        Path(__file__).resolve().parents[2] / "src" / "shangmao" / "api" / "static" / "cockpit"
    )
    mb_src = (static_dir / "module_builder.js").read_text(encoding="utf-8")
    mr_src = (static_dir / "module_renderer.js").read_text(encoding="utf-8")
    app_src = (static_dir / "app.js").read_text(encoding="utf-8")

    assert "scrollToPreview" in mb_src
    assert "scrollIntoView" in mb_src
    assert "部分口径待核" not in mr_src
    assert "redirectToLoginIfUnauth" in app_src
