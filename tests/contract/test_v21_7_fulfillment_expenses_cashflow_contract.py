"""V2.1.7 契约测试：舟谱盈亏汇总、费用单、账户收支明细与 10 视角解锁。"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters, query_bootstrap
from shangmao.api.cockpit_queries_l23 import query_expenses_roi, query_fulfillment
from shangmao.connectors.adapters.zhoupu import load_zhoupu_package
from shangmao.connectors.contract import evaluate_contract
from shangmao.connectors.manifest import load_manifest
from shangmao.db.session import rls_session
from shangmao.ingest.tabular_importer import import_package


def _write_csv(path: Path, rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows(rows)


def _verified_zhoupu_manifest() -> Any:
    root = Path(__file__).resolve().parents[2]
    m = load_manifest(root / "configs" / "connectors" / "zhoupu-erp" / "manifest.yaml")
    verified_outputs = [
        o.model_copy(
            update={
                "amount_unit_verified": True if o.amount_unit != "none" else o.amount_unit_verified,
                "amount_unit_evidence": "test-verified" if o.amount_unit != "none" else None,
            }
        )
        for o in m.outputs
    ]
    return m.model_copy(update={"outputs": verified_outputs})


def test_zhoupu_v217_fulfillment_expenses_cashflow_and_unlock(
    admin_engine: Any,
    app_engine: Any,
    tmp_path: Path,
) -> None:
    """校验盈亏汇总、费用单、账户收支明细入湖，Fail-Closed 单头留存，并解锁 2 视角。"""
    tid = f"t_v217_{uuid4().hex[:6]}"
    d = tmp_path / "zp_v217"
    d.mkdir()

    # 1. 基础销售与商品档案
    _write_csv(
        d / "商品档案.csv",
        [
            ["商品名称", "类别", "小单位", "大单位", "单位换算", "小单位条码", "进价(大单位)"],
            ["合成食用油5L", "粮油", "桶", "箱", "1箱=4桶", "690000000101", "200.00"],
            ["合成调味酱", "调味", "瓶", "箱", "1箱=12瓶", "690000000102", "120.00"],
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
                "合成食用油5L", "粮油", "690000000101", "合成商超甲", "总仓",
                "20", "60.00", "1200.00", "XD2611100001", "XSJS2611100001",
                "2026-11-10 09:00:00", "2026-11-10 10:00:00", "常规销售",
            ],
        ],
    )

    # 2. 盈亏汇总表（带表前统计时间与导出时间，确保取 2026-11-30 而非 2026-12-01）
    _write_csv(
        d / "盈亏汇总表_202611.csv",
        [
            ["盈亏汇总表"],
            ["统计时间：2026-11-01 ~ 2026-11-30", "仓库：全部"],
            ["导出时间：2026-12-01 09:30:00"],
            ["商品名称", "条形码", "盈亏类型", "盈亏数量（小）", "盈亏金额"],
            ["合成食用油5L", "690000000101.0", "盘盈", "4", "200.00"],
            ["合成调味酱", "690000000102", "盘亏", "-2", "-20.00"],
            ["合计", "", "", "2", "180.00"],
        ],
    )

    # 3. 费用单汇总表
    _write_csv(
        d / "费用单汇总表_202611.csv",
        [
            ["费用单汇总表"],
            ["统计时间：2026-11-01 ~ 2026-11-30"],
            ["导出时间：2026-12-01 09:31:00"],
            ["单据类型", "费用类别", "费用金额(元)"],
            ["客户费用单", "大店冲差、补差、特价", "¥25.65"],
            ["合计", "", "¥25.65"],
        ],
    )

    # 4. 账户收支明细表（客户收款 + 银行入账 + 应忽略的期初/作废行）
    _write_csv(
        d / "账户收支明细_202611.csv",
        [
            ["账户收支明细"],
            ["统计时间：2026-11-01 ~ 2026-11-30"],
            ["账户名称", "单据编号", "单据类型", "单据状态", "收入", "支出", "结算单位"],
            ["现金账户", "QC-000", "期初余额", "已审核", "5000.00", "0.00", ""],
            ["现金账户", "SK2611120001", "收款单", "已审核", "1200.00", "0.00", "合成商超甲"],
            ["现金账户", "SK2611130002", "收款单", "已作废", "300.00", "0.00", "合成商超甲"],
            ["浦发银行对公户", "SK2611150003", "收款单", "已审核", "800.00", "0.00", "合成客户乙"],
            ["浦发银行对公户", "小计", "", "", "800.00", "0.00", ""],
        ],
    )

    # 5. 单头/汇总 Fail-Closed 凭据（盘点盈亏单、配送单、调拨汇总表）
    _write_csv(
        d / "盘点盈亏单_202611.csv",
        [
            ["盘点盈亏单编号", "单据时间", "仓库", "状态", "记账成本金额"],
            ["PDYK2611200001", "2026-11-20 18:00:00", "总仓", "已审核", "180.00"],
            ["PDYK2611210002", "2026-11-21 18:00:00", "总仓", "已作废", "0.00"],
        ],
    )
    _write_csv(
        d / "配送单_202611.csv",
        [
            ["配送单号", "源订单号", "仓库", "状态", "签收时间"],
            ["PS2611100001", "XD2611100001", "总仓", "已签收(全量)", "2026-11-10 15:00:00"],
            ["PS2611100002", "XD2611100002", "总仓", "已取消", ""],
        ],
    )
    _write_csv(
        d / "调拨汇总表_202611.csv",
        [
            ["商品名称", "条形码", "入库数量", "单位名称"],
            ["合成食用油5L", "690000000101", "8", "桶"],
            ["合计", "", "8", ""],
        ],
    )

    manifest = _verified_zhoupu_manifest()
    res = load_zhoupu_package(d, tenant_id=tid, manifest=manifest)
    cr = evaluate_contract(res.package, manifest=manifest, tenant_id=tid, dry_run=True)
    assert cr.contract_status == "passed", cr.blocking_errors
    assert cr.no_numeric_coercion_detected is True
    assert cr.row_counts["inventory_moves"] == 2
    assert cr.row_counts["fee_items"] == 1
    assert cr.row_counts["payments"] == 2
    assert cr.row_counts["bank_receipts"] == 1

    # 首次导入 + 幂等重复导入
    with Session(admin_engine) as s, s.begin():
        import_package(s, res.package)
        res.package.batch_hash = f"repeat-{tid}"
        import_package(s, res.package)

    # 数据库层精确校验
    with rls_session(tid, "boss-1", "boss", engine=app_engine) as s:
        mv_rows = (
            s.execute(
                text(
                    "SELECT business_date::text AS bd, move_kind, sku,"
                    " from_warehouse, to_warehouse, base_qty"
                    " FROM std_inventory_moves WHERE tenant_id = :t ORDER BY line_no"
                ),
                {"t": tid},
            )
            .mappings()
            .all()
        )
        assert len(mv_rows) == 2
        assert all(r["bd"] == "2026-11-30" for r in mv_rows)
        assert mv_rows[0]["sku"] == "690000000101"
        assert mv_rows[0]["to_warehouse"] == "全仓汇总"
        assert mv_rows[0]["from_warehouse"] is None
        assert mv_rows[1]["from_warehouse"] == "全仓汇总"
        assert mv_rows[1]["to_warehouse"] is None

        fee_rows = (
            s.execute(
                text(
                    "SELECT business_date::text AS bd, charge_type, amount_cents"
                    " FROM std_fee_items WHERE tenant_id = :t"
                ),
                {"t": tid},
            )
            .mappings()
            .all()
        )
        assert len(fee_rows) == 1
        assert fee_rows[0]["bd"] == "2026-11-30"
        assert fee_rows[0]["amount_cents"] == 2565

        pay_sum = (
            s.execute(
                text(
                    "SELECT COUNT(*) AS cnt, COALESCE(SUM(amount_cents), 0) AS amt"
                    " FROM std_payments WHERE tenant_id = :t"
                ),
                {"t": tid},
            )
            .mappings()
            .one()
        )
        assert int(pay_sum["cnt"]) == 2
        assert int(pay_sum["amt"]) == 200000

        br_sum = (
            s.execute(
                text(
                    "SELECT COUNT(*) AS cnt, COALESCE(SUM(amount_cents), 0) AS amt"
                    " FROM std_bank_receipts WHERE tenant_id = :t"
                ),
                {"t": tid},
            )
            .mappings()
            .one()
        )
        assert int(br_sum["cnt"]) == 1
        assert int(br_sum["amt"]) == 80000

        raw_counts = dict(
            s.execute(
                text(
                    "SELECT doc_type, COUNT(*) FROM raw_documents"
                    " WHERE tenant_id = :t"
                    "   AND doc_type IN ("
                    "     'zhoupu_stock_count_header',"
                    "     'zhoupu_dispatch_header',"
                    "     'zhoupu_transfer_summary'"
                    "   )"
                    " GROUP BY doc_type"
                ),
                {"t": tid},
            ).all()
        )
        assert raw_counts == {
            "zhoupu_stock_count_header": 2,
            "zhoupu_dispatch_header": 2,
            "zhoupu_transfer_summary": 2,
        }

        # 驾驶舱 bootstrap & 2 个视角解锁 + 聚合字段校验
        viewer = ViewerContext(tenant_id=tid, user_id="boss-1", role="boss", is_demo=False)
        boot = query_bootstrap(s, viewer)
        tab_status = {t.id: t.status for t in boot.tabs}
        assert tab_status["fulfillment"] != "locked"
        assert tab_status["expenses-roi"] != "locked"

        flt = CockpitFilters(
            period_start="2026-11-01",
            period_end="2026-12-01",
            as_of_date="2026-11-30",
        )
        ful = query_fulfillment(s, viewer, flt)
        assert ful.availability.status != "locked"
        assert ful.data["kpi"]["inventory_moves_count"] == 2
        assert ful.data["kpi"]["adjust_gain_count"] == 1
        assert ful.data["kpi"]["adjust_loss_count"] == 1
        assert ful.data["inventory_moves"][0]["product_name"] == "合成食用油5L"

        exp = query_expenses_roi(s, viewer, flt)
        assert exp.availability.status != "locked"
        assert exp.data["kpi"]["total_fee_cents"] == 2565
        assert exp.data["kpi"]["bank_receipts_count"] == 1
        assert exp.data["kpi"]["bank_receipts_total_cents"] == 80000
