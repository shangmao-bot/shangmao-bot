"""V2.1.5 契约测试：调差拆分、三档换算、客户专属员工管辖与 V2 毛利瀑布解锁。"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.connectors.adapters.zhoupu import load_zhoupu_package
from shangmao.connectors.manifest import load_manifest
from shangmao.db.session import rls_session
from shangmao.ingest.tabular_importer import import_package
from shangmao.semantic.gross_margin_waterfall import compute_gross_margin_waterfall_db


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(headers)
        w.writerows(rows)


def _zhoupu_manifest() -> Any:
    root = Path(__file__).resolve().parents[2]
    return load_manifest(root / "configs" / "connectors" / "zhoupu-erp" / "manifest.yaml")


def test_zhoupu_v215_adjustments_3tier_assignments_and_v2_waterfall(
    admin_engine: Any,
    app_engine: Any,
    tmp_path: Path,
) -> None:
    """端到端校验：含调差/赠品/三档库存/客户档案导入后，V2 毛利瀑布可计算且管辖生效。"""
    tid = f"t_v215_{uuid4().hex[:6]}"
    d1 = tmp_path / "b1"
    d1.mkdir()

    # 1. 商品档案：含三档等式换算 1件=20袋=5kg -> big_factor=5, mid_factor=0.25
    _write_csv(
        d1 / "商品档案.csv",
        ["商品名称", "类别", "小单位", "大单位", "单位换算", "小单位条码", "进价(大单位)"],
        [["合成散称品", "速冻", "kg", "件", "1件=20袋=5kg", "SKU-3T", "100.00"]],
    )
    # 2. 客户档案：含专属员工及应被严格忽略的敏感隐私列
    _write_csv(
        d1 / "客户档案.csv",
        [
            "客户唯一序号", "客户名称", "老板名称", "老板电话", "客户地址",
            "片区", "渠道", "门店状态", "专属员工",
        ],
        [
            [
                "1884.0", "合成门店甲", "某老板", "13900001111", "合成地址1号",
                "北区", "超市", "正常", "业务员甲",
            ]
        ],
    )
    # 3. 品牌销售明细（覆盖 10-01 与 11-01 两日 + 调差 + 赠品 + 常规退货）
    _write_csv(
        d1 / "品牌销售明细.csv",
        [
            "商品名称", "类别", "条码", "客户名称", "仓库",
            "结算数量", "结算价", "结算金额", "订单编号", "结算单编号",
            "订单时间", "结算时间", "业务属性",
        ],
        [
            [
                "合成散称品", "速冻", "SKU-3T", "合成门店甲", "总仓",
                "10", "30.00", "300.00", "XD-10", "XSJS-10",
                "2026-10-01 09:00:00", "2026-10-01 10:00:00", "常规销售",
            ],
            [
                "合成散称品", "速冻", "SKU-3T", "合成门店甲", "总仓",
                "-1", "30.00", "-30.00", "XD-10R", "XSJS-10R",
                "2026-10-01 11:00:00", "2026-10-01 11:30:00", "常规退货",
            ],
            [
                "合成散称品", "速冻", "SKU-3T", "合成门店甲", "总仓",
                "12", "32.00", "384.00", "XD-11", "XSJS-11",
                "2026-11-01 09:00:00", "2026-11-01 10:00:00", "常规销售",
            ],
            [
                "合成散称品", "速冻", "SKU-3T", "合成门店甲", "总仓",
                "1", "-20.00", "-20.00", "XD-11A", "XSJS-11A",
                "2026-11-01 12:00:00", "2026-11-01 12:05:00", "调差",
            ],
            [
                "合成散称品", "速冻", "SKU-3T", "合成门店甲", "总仓",
                "1", "-32.00", "-32.00", "TD261101E", "THJS261101E",
                "2026-11-01 12:30:00", "2026-11-01 12:35:00", "",
            ],
            [
                "合成散称品", "速冻", "SKU-3T", "合成门店甲", "总仓",
                "1", "0.00", "0.00", "XD-11G", "XSJS-11G",
                "2026-11-01 13:00:00", "2026-11-01 13:05:00", "促销赠品",
            ],
        ],
    )
    # 4. 销售结算明细（提供官方逐行记账成本，含赠品成本 20.00）
    _write_csv(
        d1 / "销售结算明细.csv",
        ["单据编号", "单据类型", "商品名称", "结算数量", "结算价", "结算金额", "成本金额"],
        [
            ["XSJS-10", "销售结算单", "合成散称品", "10", "30.00", "300.00", "200.00"],
            ["XSJS-11", "销售结算单", "合成散称品", "12", "32.00", "384.00", "240.00"],
            ["XSJS-11G", "销售结算单", "合成散称品", "1", "0.00", "0.00", "20.00"],
        ],
    )
    # 5. 库存查询（大/中/小三档混装：2件 + 4袋 + 1kg = 2*5 + 4*0.25 + 1 = 12 kg）
    _write_csv(
        d1 / "库存查询.csv",
        [
            "商品名称", "条形码", "类别", "仓库",
            "实物库存（大）", "实物库存（中）", "实物库存（小）",
            "可售库存（大）", "可售库存（中）", "可售库存（小）",
            "实物成本金额",
        ],
        [["合成散称品", "SKU-3T", "速冻", "总仓", "2", "4", "1", "2", "4", "1", "240.00"]],
    )

    res = load_zhoupu_package(d1, tenant_id=tid, manifest=_zhoupu_manifest())
    assert res.pre_errors == []
    assert res.package is not None
    t = res.package.tables

    # 三档库存精准折算为 12 kg（不再落入 multiunit_pending）
    assert len(t["inventory_snapshots"]) == 1
    assert t["inventory_snapshots"][0]["on_hand"] == "12"
    # 客户管辖表已提取，且 Excel 浮点客户序号已规范化为纯文本、未泄露手机号
    assert len(t["assignments"]) == 1
    assert t["assignments"][0]["rep_user_id"] == "业务员甲"
    assert all(not str(c.get("external_code", "")).endswith(".0") for c in t["customers"])
    assert "13900001111" not in str(t["customers"])
    assert "13900001111" not in str(t["assignments"])
    # 调差负金额行拆入 return_lines (amount_only, base_qty=0)，销售行零负单价
    assert all(float(ln["trade_unit_price"]) >= 0 for ln in t["sales_order_lines"])
    adj_rets = [r for r in t["return_lines"] if r.get("refund_kind") == "amount_only"]
    assert len(adj_rets) == 1
    assert adj_rets[0]["trade_unit_price"] == "20.00"

    with Session(admin_engine) as s, s.begin():
        import_package(s, res.package)
        # 幂等复导不产生重复归属行
        res.package.batch_hash = f"repeat-{tid}"
        import_package(s, res.package)
        assign_cnt = s.scalar(
            text("SELECT COUNT(*) FROM std_assignments WHERE tenant_id = :t"),
            {"t": tid},
        )
        assert assign_cnt == 1

    # 两笔独立实物退货无原单行成本。财务净额仍可核对，三因子归因须锁定。
    with rls_session(tid, "boss_test", "boss", engine=app_engine) as rs:
        wf = compute_gross_margin_waterfall_db(
            rs,
            tid,
            baseline_period=("2026-10-01", "2026-10-01"),
            current_period=("2026-11-01", "2026-11-01"),
        )
        from shangmao.reconcile.metrics import net_sales_cents

        assert net_sales_cents(rs, tid, "2026-10-01", "2026-10-02") == 27000
        assert net_sales_cents(rs, tid, "2026-11-01", "2026-11-02") == 33200
    assert not wf.computable
    assert wf.status == "locked_insufficient_cost_coverage"
    assert wf.invalid_line_count == 0
    assert wf.excluded_missing_cost_disclosure.baseline_excluded_sales_cents == 3000
    assert wf.excluded_missing_cost_disclosure.current_excluded_sales_cents == 3200
