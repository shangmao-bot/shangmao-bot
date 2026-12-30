"""WO-35 全口径一致性、最小单表起步与 UTF-8 公开包端到端测试。

覆盖：
1. 舟谱安阳三君全视角一致（总览/财务/商品/运营/离线问数不报 int(None)/晚报分清已确认与待确认）；
2. 匿名同批两天混合售后（第1天真零 14 元，第2天缺售后 -> 当日与两天净销均待核，退前 28）；
3. 舟谱同单同 SKU 不同结算单（30 + 20 = 50，复导幂等）与同文件缺行号/结算单号待核披露；
4. 舟谱销售 30 + 已结款访销退单 9 -> 销退 9 / 净销 21（单品页标待核），及待审核退单标待核；
5. 勤策待审批 40 元附商品行保持 pending_confirmation，及 101 张单头各 10 元汇总 101 单 / 1,010 元；
6. 三厂商最小单表接入（舟谱纯库存、勤策纯发货单、勤策纯月报、拉卡拉云收银库存+出库+官方汇总）；
7. scripts/build_public_tree.py --zip 中文路径 UTF-8 标志位 (0x800) 与跨平台解压无乱码。
"""

from __future__ import annotations

import base64
import csv
import html
import json
import re
import subprocess
import sys
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from shangmao.api.app import create_app
from shangmao.connectors.runner import run_file_import_connector
from shangmao.reconcile.metrics import net_sales_cents
from shangmao.sales.briefing import build_evening_summary, format_evening_text
from shangmao.scheduler.jobs import on_sync_completed
from shangmao.semantic.answer import answer_question

pytestmark = pytest.mark.e2e

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _auth(user: str, password: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_csv(path: Path, headers: list[str], rows: list[list[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(headers)
        w.writerows(rows)


def _configure_connector(inst_dir: Path, connector_id: str) -> Path:
    subprocess.run(
        [
            sys.executable,
            "-m",
            "shangmao.cli",
            "--config-dir",
            str(inst_dir),
            "connectors",
            "configure",
            connector_id,
            "--verify-unit",
            "WO35测试核对原单金额单位已确认",
        ],
        check=True,
    )
    return inst_dir / "connectors" / connector_id / "manifest.yaml"


def _run_conn(
    admin_engine: Any,
    manifest: Path,
    src: Path,
    tenant_id: str,
    *,
    dry_run: bool = False,
) -> Any:
    with Session(admin_engine) as s, s.begin():
        return run_file_import_connector(
            manifest, source_dir=src, tenant_id=tenant_id, dry_run=dry_run, session=s
        )


def _zp_rec(
    day: str,
    doc: str,
    sku: str,
    planned: int,
    confirmed: int,
    unit_price: float,
    *,
    returned: int | None = None,
    state: str = "财务确认",
    cust: str = "安阳三君终端店",
    wh: str = "安阳主仓",
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "originStr": doc,
        "orderId": doc,
        "submitTime": f"{day} 10:00:00",
        "orderState": state,
        "consumerId": "C001",
        "consumerName": cust,
        "goodsId": sku,
        "goodsName": f"合成商品-{sku}",
        "specifications": "每瓶",
        "planBaseQuantity": planned,
        "planAmount": f"{planned * unit_price:.2f}",
        "financeSalesBaseQuantity": confirmed,
        "financeSalesAmount": f"{confirmed * unit_price:.2f}",
        "baseSalesPrice": f"{unit_price:.2f}",
        "warehouseName": wh,
    }
    if returned is not None:
        rec["financeReturnAmount"] = f"{returned * unit_price:.2f}"
        rec["financeReturnBaseQuantity"] = returned
    return rec


def test_anyang_all_surfaces_consistent_and_two_day_mixed_batch(
    admin_engine, as_role, monkeypatch, tmp_path: Path
) -> None:
    """安阳三君总览/财务/商品/运营/问数/晚报一致，且同批两天混合售后逐日判定。"""
    t_ay = f"t-wo35-ay-{tmp_path.name}"
    t_mix = f"t-wo35-mix-{tmp_path.name}"
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo35-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo35-secret-synthetic-32bytes-test-k")

    m_ay = _configure_connector(tmp_path / "inst_ay", "zhoupu-erp")
    b1 = tmp_path / "ay_b1"
    _write_json(
        b1 / "销售明细查询_第1页.json",
        {
            "records": [
                _zp_rec("2026-10-05", "ZP-101", "0007", 3, 3, 8.5),
                _zp_rec("2026-10-05", "ZP-P01", "0007", 2, 0, 8.5, state="待财务确认"),
            ]
        },
    )
    assert _run_conn(admin_engine, m_ay, b1, t_ay).report.allows_business_conclusions()

    # 首批晚报（10-05）：1 单已确认 + 1 单待确认，25.50 为退前销售、净销待核
    with as_role(t_ay, "boss", "boss") as s:
        ev1 = build_evening_summary(s, t_ay, date(2026, 10, 5), cutoff_at="2026-10-05 21:00")
        assert ev1.order_count == 1
        assert ev1.pending_confirmation_order_count == 1
        assert ev1.pending_confirmation_amount_cents == 1700
        assert ev1.gross_sales_cents == 2550
        assert ev1.net_sales_cents is None
        ev1_text = format_evening_text(ev1)
        assert "1 单已确认、1 单待确认" in ev1_text
        assert "25.50 元" in ev1_text
        assert "净销售额待核" in ev1_text
        job_res = on_sync_completed(s, t_ay, date(2026, 10, 5), cutoff_at="2026-10-05 21:00")
        assert "净销售额待核" in job_res["text"]

    # 第二批（10-12）：42.50，两批合计退前 68.00
    b2 = tmp_path / "ay_b2"
    _write_json(
        b2 / "销售明细查询_第1页.json",
        {"records": [_zp_rec("2026-10-12", "ZP-202", "0007", 5, 5, 8.5)]},
    )
    assert _run_conn(admin_engine, m_ay, b2, t_ay).report.allows_business_conclusions()

    # 离线问数不能报 TypeError: int(None)，必须说出缺失日期与退前 68.00
    with as_role(t_ay, "boss", "boss") as s:
        ans = answer_question(
            s,
            template_name="period_net_sales",
            params={"period_start": "2026-10-05", "period_end": "2026-10-13"},
            footnote_obj="安阳三君",
            footnote_caliber="净销售额",
            footnote_period="2026-10-05~2026-10-12",
            cutoff_at="2026-10-12 21:00",
        )
        assert "待核" in ans.text
        assert "2026-10-05" in ans.text
        assert "2026-10-12" in ans.text
        assert "68.00" in ans.text

    # 驾驶舱 4 个视角统一验证
    app_ay = create_app(local_identity=(t_ay, "boss", "boss"))
    hdrs = _auth("boss", "wo35-pass")
    with TestClient(app_ay) as c:
        qs = "period_start=2026-10-05&period_end=2026-10-13"
        ov = c.get(f"/api/workbench/overview?{qs}", headers=hdrs).json()["data"]
        fin = c.get(f"/api/workbench/finance?{qs}", headers=hdrs).json()["data"]
        prod = c.get(f"/api/workbench/products?{qs}", headers=hdrs).json()["data"]
        ops = c.get(f"/api/workbench/operations?{qs}", headers=hdrs).json()["data"]

        assert ov["kpi"]["gross_sales_cents"] == 6800
        assert ov["kpi"]["net_sales_cents"] is None
        assert fin["kpi"]["gross_sales_cents"] == 6800
        assert fin["kpi"]["net_sales_cents"] is None
        assert prod["kpi"]["top3_concentration_pct"] is None
        assert prod["kpi"]["a_count"] == 0
        assert prod["pareto"] == []
        assert prod["sku_items"][0]["net_sales_cents"] is None
        assert prod["sku_items"][0]["share_pct"] is None
        assert prod["sku_items"][0]["abc_class"] == "待核"
        assert ops["kpi"]["daily_avg_net_sales_cents"] is None
        assert all(d["net_sales_cents"] is None for d in ops["daily_series"])
        assert ops["store_quadrant"]["x_median"] is None
        assert ops["store_quadrant"]["items"][0]["net_sales_cents"] is None

    # 同批两天混合：第 1 天 14 元显式零退货，第 2 天 14 元缺售后
    m_mix = _configure_connector(tmp_path / "inst_mix", "zhoupu-erp")
    mix_dir = tmp_path / "mix_batch"
    _write_json(
        mix_dir / "销售明细查询_第1页.json",
        {
            "records": [
                _zp_rec("2026-10-10", "MX-1", "S1", 2, 2, 7.0, returned=0, cust="匿名混批店"),
                _zp_rec("2026-10-11", "MX-2", "S1", 2, 2, 7.0, returned=None, cust="匿名混批店"),
            ]
        },
    )
    assert _run_conn(admin_engine, m_mix, mix_dir, t_mix).report.allows_business_conclusions()

    app_mix = create_app(local_identity=(t_mix, "boss", "boss"))
    with TestClient(app_mix) as c:
        ov1 = c.get(
            "/api/workbench/overview?period_start=2026-10-10&period_end=2026-10-11",
            headers=hdrs,
        ).json()["data"]
        assert ov1["kpi"]["net_sales_cents"] == 1400
        ov2 = c.get(
            "/api/workbench/overview?period_start=2026-10-11&period_end=2026-10-12",
            headers=hdrs,
        ).json()["data"]
        assert ov2["kpi"]["net_sales_cents"] is None
        ov_both = c.get(
            "/api/workbench/overview?period_start=2026-10-10&period_end=2026-10-12",
            headers=hdrs,
        ).json()["data"]
        assert ov_both["kpi"]["gross_sales_cents"] == 2800
        assert ov_both["kpi"]["net_sales_cents"] is None
        ops_both = c.get(
            "/api/workbench/operations?period_start=2026-10-10&period_end=2026-10-12",
            headers=hdrs,
        ).json()["data"]
        by_day = {d["date"]: d for d in ops_both["daily_series"]}
        assert by_day["2026-10-10"]["net_sales_cents"] == 1400
        assert by_day["2026-10-11"]["net_sales_cents"] is None


def test_zhoupu_two_settlements_ambiguous_and_return_headers(
    admin_engine, as_role, monkeypatch, tmp_path: Path
) -> None:
    """舟谱多结算单（30+20=50）、同文件缺行号待核披露、已结款退单（30-9=21）与待审核标待核。"""
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo35-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo35-secret-synthetic-32bytes-test-k")
    hdrs = _auth("boss", "wo35-pass")

    sales_cols = [
        "商品", "类别", "条码", "客户", "仓库",
        "结算数量", "结算价", "结算金额", "退货数量",
        "订单编号", "结算单号", "订单时间",
    ]

    # 1) 同单同 SKU 不同结算单（30 + 20 = 50）+ 原样复导仍 50
    t_s = f"t-wo35-settle-{tmp_path.name}"
    m_s = _configure_connector(tmp_path / "inst_s", "zhoupu-erp")
    s_dir = tmp_path / "two_settle"
    _write_csv(
        s_dir / "品牌销售明细.csv",
        sales_cols,
        [
            ["合成茶", "饮料", "SYN-B1", "合成店A", "合成仓", "3", "10", "30", "0",
             "ZX-001", "J-01", "2026-10-10 09:00:00"],
            ["合成茶", "饮料", "SYN-B1", "合成店A", "合成仓", "2", "10", "20", "0",
             "ZX-001", "J-02", "2026-10-10 09:00:00"],
        ],
    )
    assert _run_conn(admin_engine, m_s, s_dir, t_s).report.allows_business_conclusions()
    assert _run_conn(admin_engine, m_s, s_dir, t_s).import_summary.skipped_as_duplicate is True
    with as_role(t_s, "boss", "boss") as s:
        assert net_sales_cents(s, t_s, "2026-10-10", "2026-10-11") == 5000

    # 2) 同文件缺 lineNo 且缺结算单号的重复行 -> 列入待核诊断，不静默吞数
    t_amb = f"t-wo35-amb-{tmp_path.name}"
    m_amb = _configure_connector(tmp_path / "inst_amb", "zhoupu-erp")
    amb_dir = tmp_path / "amb_same_file"
    _write_csv(
        amb_dir / "品牌销售明细.csv",
        ["商品", "类别", "条码", "客户", "仓库", "结算数量", "结算价", "结算金额", "订单编号",
         "订单时间"],
        [
            ["合成茶", "饮料", "SYN-B1", "合成店A", "合成仓", "3", "10", "30", "ZX-9",
             "2026-10-10 09:00:00"],
            ["合成茶", "饮料", "SYN-B1", "合成店A", "合成仓", "2", "10", "20", "ZX-9",
             "2026-10-10 09:00:00"],
        ],
    )
    res_amb = _run_conn(admin_engine, m_amb, amb_dir, t_amb)
    assert any(d["status"] == "ambiguous_rows" for d in res_amb.report.source_diagnostics)

    # 3) 销售 30 + 已结款访销退单 9 -> 销退 900、净销 2100（商品页单品归属标待核）
    t_ret = f"t-wo35-ret-{tmp_path.name}"
    m_ret = _configure_connector(tmp_path / "inst_ret", "zhoupu-erp")
    ret_dir = tmp_path / "ret_confirmed"
    _write_csv(
        ret_dir / "品牌销售明细.csv",
        ["商品", "类别", "条码", "客户", "仓库", "结算数量", "结算价", "结算金额",
         "订单编号", "结算单号", "订单时间"],
        [["合成茶", "饮料", "SYN-B1", "合成终端甲", "合成仓", "3", "10", "30",
          "ZX-001", "J-01", "2026-10-10 09:00:00"]],
    )
    _write_csv(
        ret_dir / "访销退单.csv",
        ["单据编号", "客户", "仓库", "状态", "订单金额", "签收金额", "入库金额",
         "已结款", "未结款", "审核时间"],
        [["RT-1", "合成终端甲", "合成仓", "已结款", "9", "9", "9", "9", "0",
          "2026-10-10 15:00:00"]],
    )
    assert _run_conn(admin_engine, m_ret, ret_dir, t_ret).report.allows_business_conclusions()
    app_ret = create_app(local_identity=(t_ret, "boss", "boss"))
    with TestClient(app_ret) as c:
        ov_r = c.get(
            "/api/workbench/overview?period_start=2026-10-10&period_end=2026-10-11",
            headers=hdrs,
        ).json()["data"]
        assert ov_r["kpi"]["gross_sales_cents"] == 3000
        assert ov_r["kpi"]["returns_cents"] == 900
        assert ov_r["kpi"]["net_sales_cents"] == 2100
        prod_r = c.get(
            "/api/workbench/products?period_start=2026-10-10&period_end=2026-10-11",
            headers=hdrs,
        ).json()["data"]
        assert prod_r["sku_items"][0]["abc_class"] == "待核"
        assert prod_r["sku_items"][0]["net_sales_cents"] is None

    # 4) 待审核退单 -> 必须待核，绝不显示销退 0
    t_pret = f"t-wo35-pret-{tmp_path.name}"
    m_pret = _configure_connector(tmp_path / "inst_pret", "zhoupu-erp")
    pret_dir = tmp_path / "ret_pending"
    _write_csv(
        pret_dir / "品牌销售明细.csv",
        ["商品", "类别", "条码", "客户", "仓库", "结算数量", "结算价", "结算金额",
         "订单编号", "结算单号", "订单时间"],
        [["合成茶", "饮料", "SYN-B1", "合成终端甲", "合成仓", "3", "10", "30",
          "ZX-001", "J-01", "2026-10-10 09:00:00"]],
    )
    _write_csv(
        pret_dir / "访销退单.csv",
        ["单据编号", "客户", "仓库", "状态", "订单金额", "已结款", "未结款", "审核时间"],
        [["RT-2", "合成终端甲", "合成仓", "待审核", "9", "0", "9", "2026-10-10 15:00:00"]],
    )
    assert _run_conn(admin_engine, m_pret, pret_dir, t_pret).report.allows_business_conclusions()
    app_pret = create_app(local_identity=(t_pret, "boss", "boss"))
    with TestClient(app_pret) as c:
        ov_p = c.get(
            "/api/workbench/overview?period_start=2026-10-10&period_end=2026-10-11",
            headers=hdrs,
        ).json()["data"]
        assert ov_p["kpi"]["returns_cents"] is None
        assert ov_p["kpi"]["net_sales_cents"] is None


def test_qince_pending_with_lines_and_101_orders_aggregation(
    admin_engine, monkeypatch, tmp_path: Path
) -> None:
    """勤策待审批 40 元附商品行不得算成交；101 张单头各 10 元首页合计 101 单 / 1,010.00 元。"""
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo35-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo35-secret-synthetic-32bytes-test-k")
    hdrs = _auth("boss", "wo35-pass")

    # 1) 待审批 40 元 + 商品行
    t_pend = f"t-wo35-qcp-{tmp_path.name}"
    m_q = _configure_connector(tmp_path / "inst_qp", "qince-sfa")
    pdir = tmp_path / "qc_pend"
    _write_csv(
        pdir / "直营订单明细.csv",
        ["订单号", "客户", "订单状态", "下单时间", "应支付金额"],
        [["QC-1", "合成客户乙", "待审批", "2026-10-10 09:00:00", "40"]],
    )
    _write_csv(
        pdir / "直营订单商品行.csv",
        ["订单号", "行号", "商品编码", "商品名称", "数量", "单价"],
        [["QC-1", "1", "SYN-02", "合成商品乙", "4", "10"]],
    )
    assert _run_conn(admin_engine, m_q, pdir, t_pend).report.allows_business_conclusions()
    app_p = create_app(local_identity=(t_pend, "boss", "boss"))
    with TestClient(app_p) as c:
        ov = c.get(
            "/api/workbench/overview?period_start=2026-10-10&period_end=2026-10-11",
            headers=hdrs,
        ).json()["data"]
        assert ov["kpi"]["gross_sales_cents"] == 0
        assert ov["kpi"]["valid_order_count"] == 0
        assert ov["kpi"]["pending_confirmation_order_count"] == 1
        assert ov["kpi"]["pending_confirmation_amount_cents"] == 4000
        home = c.get("/", headers=hdrs).text
        assert "40.00 元（待财务确认）" in home
        m_link = re.search(r"href='(/d\?doc=sales_order(?::|%3A)QC-1[^']*)'", home)
        assert m_link is not None
        det = c.get(html.unescape(m_link.group(1)), headers=hdrs).json()["detail"]
        assert det["amount_cents"] == 4000
        assert det["order_status"] == "pending_confirmation"

    # 2) 101 张单头各 10 元
    t_101 = f"t-wo35-qc101-{tmp_path.name}"
    m_101 = _configure_connector(tmp_path / "inst_q101", "qince-sfa")
    d101 = tmp_path / "qc_101"
    rows_101 = [
        [f"Q-{i:03d}", f"门店-{i % 10}", "已审核", "2026-10-10 10:00:00", "10"]
        for i in range(1, 102)
    ]
    _write_csv(
        d101 / "直营订单明细.csv",
        ["订单号", "客户", "订单状态", "下单时间", "订货金额（元）"],
        rows_101,
    )
    assert _run_conn(admin_engine, m_101, d101, t_101).report.allows_business_conclusions()
    app_101 = create_app(local_identity=(t_101, "boss", "boss"))
    with TestClient(app_101) as c:
        ov101 = c.get(
            "/api/workbench/overview?period_start=2026-10-10&period_end=2026-10-11",
            headers=hdrs,
        ).json()["data"]
        assert ov101["kpi"]["header_order_count"] == 101
        assert ov101["kpi"]["header_order_amount_cents"] == 101000
        assert len(ov101["header_orders"]) == 100
        assert ov101["header_orders_truncated"] is True


def test_minimal_single_report_onboarding_all_three_vendors(
    admin_engine, monkeypatch, tmp_path: Path
) -> None:
    """三厂商最小单表接入：舟谱纯库存、勤策纯发货单、勤策纯月报、拉卡拉纯云收银。"""
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo35-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo35-secret-synthetic-32bytes-test-k")
    hdrs = _auth("boss", "wo35-pass")

    # 1) 舟谱纯库存
    t_zp_stk = f"t-wo35-zpstk-{tmp_path.name}"
    m_zp = _configure_connector(tmp_path / "inst_zp_stk", "zhoupu-erp")
    zp_dir = tmp_path / "zp_stock_only"
    _write_csv(
        zp_dir / "库存查询.csv",
        ["商品编码", "商品名称", "仓库", "实物库存", "占用库存", "可售库存", "快照日期"],
        [["SKU-1", "纯库存青茶", "主仓A", "50", "5", "45", "2026-10-10"]],
    )
    rep_zp = _run_conn(admin_engine, m_zp, zp_dir, t_zp_stk)
    assert rep_zp.report.allows_business_conclusions(), rep_zp.report.blocking_errors
    with TestClient(create_app(local_identity=(t_zp_stk, "boss", "boss"))) as c:
        ov = c.get("/api/workbench/overview", headers=hdrs).json()["data"]
        assert ov["mode"] == "partial_scope"
        assert ov["kpi"]["stock_row_count"] == 1
        assert ov["stock_items"][0]["on_hand"] == 50.0
        assert ov["stock_items"][0]["available"] == 45.0

    # 2) 勤策纯发货单（缺 SKU 不拆商品行）
    t_qc_ship = f"t-wo35-qcship-{tmp_path.name}"
    m_qc1 = _configure_connector(tmp_path / "inst_qc_ship", "qince-sfa")
    qc_ship_dir = tmp_path / "qc_ship_only"
    _write_csv(
        qc_ship_dir / "发货单明细.csv",
        ["发货单号", "订单号", "客户", "发货单状态", "发货日期", "发货金额"],
        [["FW-1", "QC-2", "合成客户乙", "已发货", "2026-10-10", "45"]],
    )
    rep_qc1 = _run_conn(admin_engine, m_qc1, qc_ship_dir, t_qc_ship)
    assert rep_qc1.report.allows_business_conclusions(), rep_qc1.report.blocking_errors
    assert "raw:qince_delivery_header" in rep_qc1.report.allowed_downstream_scope
    with TestClient(create_app(local_identity=(t_qc_ship, "boss", "boss"))) as c:
        ov = c.get("/api/workbench/overview", headers=hdrs).json()["data"]
        assert ov["mode"] == "partial_scope"
        assert ov["kpi"]["delivery_header_count"] == 1
        assert ov["delivery_headers"][0]["发货单号"] == "FW-1"

    # 3) 勤策纯月报（不拆逐笔）
    t_qc_mon = f"t-wo35-qcmon-{tmp_path.name}"
    m_qc2 = _configure_connector(tmp_path / "inst_qc_mon", "qince-sfa")
    qc_mon_dir = tmp_path / "qc_mon_only"
    _write_csv(
        qc_mon_dir / "员工月报.csv",
        ["月份", "业务员", "销售金额"],
        [["2026-10", "业务员甲", "1200.00"]],
    )
    rep_qc2 = _run_conn(admin_engine, m_qc2, qc_mon_dir, t_qc_mon)
    assert rep_qc2.report.allows_business_conclusions()
    with TestClient(create_app(local_identity=(t_qc_mon, "boss", "boss"))) as c:
        ov = c.get("/api/workbench/overview", headers=hdrs).json()["data"]
        assert ov["mode"] == "partial_scope"
        assert ov["kpi"]["monthly_report_count"] == 1

    # 4) 拉卡拉纯云收银（商品列表 + 出库明细 + 官方销售汇总）
    t_lk_pos = f"t-wo35-lkpos-{tmp_path.name}"
    m_lk = _configure_connector(tmp_path / "inst_lk_pos", "lakala-yunzhanggui")
    lk_pos_dir = tmp_path / "lk_pos_only"
    _write_csv(
        lk_pos_dir / "商品列表.csv",
        ["商品名", "条码", "单位", "总库存", "仓库库存", "货架库存"],
        [["合成商品丙", "SYN-03", "件", "20", "15", "5"]],
    )
    _write_csv(
        lk_pos_dir / "出库明细.csv",
        ["出库单号", "商品条码", "商品名称", "仓库", "出库数量/重量", "创建时间"],
        [["OUT-1", "SYN-03", "合成商品丙", "合成仓", "2", "2026-10-10"]],
    )
    _write_csv(
        lk_pos_dir / "销售汇总.csv",
        ["日期", "实收金额"],
        [["2026-10-10", "88.00"]],
    )
    rep_lk = _run_conn(admin_engine, m_lk, lk_pos_dir, t_lk_pos)
    assert rep_lk.report.allows_business_conclusions(), rep_lk.report.blocking_errors
    with TestClient(create_app(local_identity=(t_lk_pos, "boss", "boss"))) as c:
        ov = c.get("/api/workbench/overview", headers=hdrs).json()["data"]
        assert ov["mode"] == "partial_scope"
        assert ov["kpi"]["pos_stock_count"] == 1
        assert ov["kpi"]["pos_outbound_count"] == 1
        assert ov["kpi"]["sales_summary_count"] == 1


@pytest.mark.skipif(
    not (
        (_REPO_ROOT / "scripts" / "build_public_tree.py").is_file()
        and (_REPO_ROOT / ".git").exists()
    ),
    reason="仅在含 build_public_tree.py 的内部发版仓运行",
)
def test_build_public_tree_utf8_zip_chinese_paths(tmp_path: Path) -> None:
    """build_public_tree --zip 为中文路径设置 0x800 UTF-8 标志且默认解压无乱码。"""
    dest = tmp_path / "public_tree"
    zip_out = tmp_path / "商贸Bot-测试包.zip"
    subprocess.run(
        [
            sys.executable,
            str(_REPO_ROOT / "scripts" / "build_public_tree.py"),
            str(dest),
            "--zip",
            str(zip_out),
            "--ref",
            "HEAD",
        ],
        check=True,
    )
    assert zip_out.is_file()
    with zipfile.ZipFile(zip_out, "r") as zf:
        non_ascii = [i for i in zf.infolist() if not i.filename.isascii()]
        assert non_ascii, "应包含中文文档路径用于测试跨平台解压"
        for info in non_ascii:
            assert info.flag_bits & 0x800, f"缺少 UTF-8 标志位: {info.filename}"
        extract_dir = tmp_path / "py_extracted"
        zf.extractall(extract_dir)
        assert (extract_dir / "07_开源社区版开发规划_AI接入与经销商工作台_V0.1.md").is_file()
        assert (extract_dir / "经营事实与取数口径_V0.1.md").is_file()
