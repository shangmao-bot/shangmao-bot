"""WO-36 四项阻塞错数、Excel 多工作表识别、对账回执、跨期筛选与干跑预检端到端测试。"""

from __future__ import annotations

import base64
import csv
import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import text
from sqlalchemy.orm import Session

import shangmao
from shangmao.api.app import create_app
from shangmao.connectors.runner import run_file_import_connector
from shangmao.sales.briefing import build_evening_summary, format_evening_text
from shangmao.scheduler.jobs import on_sync_completed
from shangmao.semantic.answer import answer_question
from shangmao.semantic.registry import run_query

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


def _write_xlsx(path: Path, sheets: list[tuple[str, list[list[Any]]]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    first = True
    for sname, srows in sheets:
        ws = wb.active if first else wb.create_sheet(title=sname)
        if first:
            ws.title = sname
            first = False
        for row in srows:
            ws.append(row)
    wb.save(path)


def _configure_connector(
    inst_dir: Path, connector_id: str, *, account: str = "测试账套"
) -> Path:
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
            "--account",
            account,
            "--verify-unit",
            "WO36已核对样本单号与元分单位",
            "--period-rule",
            "按单据业务日期归属期间",
            "--status-rule",
            "财务确认/已结款生效，待审批/待核隔离",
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
    inst_dir: Path | None = None,
) -> Any:
    with Session(admin_engine) as s, s.begin():
        return run_file_import_connector(
            manifest,
            source_dir=src,
            tenant_id=tenant_id,
            dry_run=dry_run,
            session=s if not dry_run else None,
            instance_dir=inst_dir,
        )


def _db_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def test_wo36_b1_zhoupu_header_return_all_surfaces_and_sku_cat_filter(
    admin_engine, monkeypatch, tmp_path: Path
) -> None:
    """B1：舟谱销售 30 + 已结款无 SKU 退单 9 跨视角一致报退 9 净 21；SKU/品类筛选待核。"""
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo36-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo36-secret-synthetic-32bytes-test-k")
    hdrs = _auth("boss", "wo36-pass")

    tenant = f"t-wo36-b1-{tmp_path.name}"
    inst = tmp_path / "inst"
    manifest = _configure_connector(inst, "zhoupu-erp", account="B1合成账套")
    src = tmp_path / "src"
    _write_csv(
        src / "品牌销售明细.csv",
        [
            "商品",
            "类别",
            "条码",
            "客户",
            "仓库",
            "结算数量",
            "结算价",
            "结算金额",
            "订单编号",
            "结算单号",
            "订单时间",
        ],
        [
            [
                "合成茶",
                "饮料",
                "SYN-B1",
                "合成终端甲",
                "合成仓",
                "3",
                "10",
                "30",
                "ZX-001",
                "J-01",
                "2026-10-10 09:00:00",
            ]
        ],
    )
    _write_csv(
        src / "访销退单.csv",
        [
            "单据编号",
            "客户",
            "仓库",
            "状态",
            "订单金额",
            "签收金额",
            "入库金额",
            "已结款",
            "未结款",
            "审核时间",
        ],
        [
            [
                "RT-1",
                "合成终端甲",
                "合成仓",
                "已结款",
                "9",
                "9",
                "9",
                "9",
                "0",
                "2026-10-10 15:00:00",
            ]
        ],
    )
    run_b1 = _run_conn(admin_engine, manifest, src, tenant, inst_dir=inst)
    assert run_b1.report.allows_business_conclusions()

    app = create_app(local_identity=(tenant, "boss", "boss"))
    qs = "period_start=2026-10-10&period_end=2026-10-11"
    with TestClient(app) as c:
        ov = c.get(f"/api/workbench/overview?{qs}", headers=hdrs).json()["data"]
        fin = c.get(f"/api/workbench/finance?{qs}", headers=hdrs).json()["data"]
        wk = c.get(f"/api/workbench/weekly?{qs}", headers=hdrs).json()["data"]
        op = c.get(f"/api/workbench/operations?{qs}", headers=hdrs).json()["data"]
        pr = c.get(f"/api/workbench/products?{qs}", headers=hdrs).json()["data"]

        # 全公司无 SKU/品类筛选：全部入口均为 30 退前 / 9 销退 / 21 净销
        for blk in (ov["kpi"], fin["kpi"], wk["weeks"][0], wk["latest_week_kpi"]):
            assert blk["gross_sales_cents"] == 3000
            assert blk["returns_cents"] == 900
            assert blk["net_sales_cents"] == 2100
        assert wk["period_net_sales_cents"] == 2100
        assert wk["dimension_week_matrix"][0]["total_cents"] == 2100
        # 无法分摊到 SKU 的单头退单：SKU 周矩阵与商品页均待核
        assert wk["sku_week_matrix"][0]["total_cents"] is None
        assert wk["sku_week_matrix"][0]["values_cents"] == [None]
        assert pr["sku_items"][0]["gross_sales_cents"] == 3000
        assert pr["sku_items"][0]["net_sales_cents"] is None
        assert pr["sku_items"][0]["abc_class"] == "待核"
        # 运营当日与可归属客户均扣除 9 元报 21 元
        assert op["daily_series"][0]["gross_sales_cents"] == 3000
        assert op["daily_series"][0]["net_sales_cents"] == 2100
        assert op["store_quadrant"]["items"][0]["net_sales_cents"] == 2100

        # 按 SKU 与按品类筛选：保留退前 30，销退与净销统一标待核（绝不报退货 0 / 净销 30）
        for filt in ("&sku=SYN-B1", "&category=饮料"):
            ov_f = c.get(f"/api/workbench/overview?{qs}{filt}", headers=hdrs).json()["data"]
            fin_f = c.get(f"/api/workbench/finance?{qs}{filt}", headers=hdrs).json()["data"]
            wk_f = c.get(f"/api/workbench/weekly?{qs}{filt}", headers=hdrs).json()["data"]
            op_f = c.get(f"/api/workbench/operations?{qs}{filt}", headers=hdrs).json()["data"]
            for blk in (ov_f["kpi"], fin_f["kpi"], wk_f["weeks"][0], wk_f["latest_week_kpi"]):
                assert blk["gross_sales_cents"] == 3000
                assert blk["returns_cents"] is None
                assert blk["net_sales_cents"] is None
                assert blk["return_rate_pct"] is None
            assert wk_f["period_net_sales_cents"] is None
            assert op_f["daily_series"][0]["gross_sales_cents"] == 3000
            assert op_f["daily_series"][0]["net_sales_cents"] is None
            assert op_f["store_quadrant"]["items"][0]["net_sales_cents"] is None


def test_wo36_b2_zhoupu_stock_explicit_zero_vs_missing(
    admin_engine, monkeypatch, tmp_path: Path
) -> None:
    """B2：舟谱库存 8/8/0 端到端保留 0；正数 21/6/15 正确；缺可售列留 NULL 待核。"""
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo36-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo36-secret-synthetic-32bytes-test-k")
    hdrs = _auth("boss", "wo36-pass")

    tenant = f"t-wo36-b2-{tmp_path.name}"
    inst = tmp_path / "inst"
    manifest = _configure_connector(inst, "zhoupu-erp")
    src = tmp_path / "stock_src"
    stock_hdrs = ["商品名称", "商品编码", "仓库", "实物库存", "占用库存", "可售库存", "快照日期"]
    _write_xlsx(
        src / "库存查询.xlsx",
        [
            (
                "库存查询",
                [
                    stock_hdrs,
                    ["全占用商品", "0008", "合成主仓", "8", "8", "0", "2026-10-12"],
                    ["正常可售商品", "0009", "合成主仓", "21", "6", "15", "2026-10-12"],
                    ["缺可售列商品", "0010", "合成主仓", "10", "2", "", "2026-10-12"],
                ],
            )
        ],
    )
    res = _run_conn(admin_engine, manifest, src, tenant, inst_dir=inst)
    assert res.report.allows_business_conclusions()

    app = create_app(local_identity=(tenant, "boss", "boss"))
    with TestClient(app) as c:
        ov = c.get("/api/workbench/overview", headers=hdrs).json()["data"]
        assert ov["mode"] == "partial_scope"
        by_sku = {it["sku"]: it for it in ov["stock_items"]}
        assert by_sku["0008"]["on_hand"] == 8.0
        assert by_sku["0008"]["allocated"] == 8.0
        assert by_sku["0008"]["available"] == 0.0
        assert by_sku["0009"]["on_hand"] == 21.0
        assert by_sku["0009"]["allocated"] == 6.0
        assert by_sku["0009"]["available"] == 15.0
        assert by_sku["0010"]["on_hand"] == 10.0
        assert by_sku["0010"]["available"] is None


def test_wo36_b3_zhoupu_ambiguous_lines_order_independent(
    admin_engine, as_role, monkeypatch, tmp_path: Path
) -> None:
    """B3：同单同 SKU 无行号/结算号（30、20），任意调换顺序整组待核且四口一致。"""
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo36-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo36-secret-synthetic-32bytes-test-k")
    hdrs = _auth("boss", "wo36-pass")
    cols = [
        "商品",
        "类别",
        "条码",
        "客户",
        "仓库",
        "结算数量",
        "结算价",
        "结算金额",
        "订单编号",
        "订单时间",
    ]
    r30 = [
        "合成商品",
        "饮料",
        "SYN-B001",
        "合成终端甲",
        "合成仓",
        "3",
        "10",
        "30",
        "ZX-001",
        "2026-10-10 09:00:00",
    ]
    r20 = [
        "合成商品",
        "饮料",
        "SYN-B001",
        "合成终端甲",
        "合成仓",
        "2",
        "10",
        "20",
        "ZX-001",
        "2026-10-10 09:00:00",
    ]

    outcomes: list[dict[str, Any]] = []
    for tag, rows in [("30_20", [r30, r20]), ("20_30", [r20, r30]), ("30_30", [r30, r30])]:
        tenant = f"t-wo36-b3-{tag}-{tmp_path.name}"
        inst = tmp_path / f"inst_{tag}"
        manifest = _configure_connector(inst, "zhoupu-erp")
        src = tmp_path / f"src_{tag}"
        _write_csv(src / "品牌销售明细.csv", cols, rows)
        run_res = _run_conn(admin_engine, manifest, src, tenant, inst_dir=inst)
        assert run_res.report.allows_business_conclusions()
        rcpt_bk = run_res.report.reconciliation_receipt["ingestion_breakdown"]
        assert rcpt_bk["ambiguous_pending_rows"] == 2

        app = create_app(local_identity=(tenant, "boss", "boss"))
        qs = "period_start=2026-10-10&period_end=2026-10-11"
        with TestClient(app) as c:
            ov_env = c.get(f"/api/workbench/overview?{qs}", headers=hdrs).json()
            fin_env = c.get(f"/api/workbench/finance?{qs}", headers=hdrs).json()
            ov = ov_env["data"]
            fin = fin_env["data"]
            assert any("同单同品无行号记录 2 条" in a["title"] for a in ov["alerts"])
            same = c.get(
                f"/api/workbench/overview?{qs}&sku=SYN-B001&category=饮料", headers=hdrs
            ).json()["data"]
            assert any("同单同品无行号记录 2 条" in a["title"] for a in same["alerts"])
            for scope in (
                "period_start=2026-10-11&period_end=2026-10-12", f"{qs}&sku=OTHER",
                f"{qs}&category=其他", f"{qs}&dim_key=route&dim_node=other",
            ):
                other = c.get(f"/api/workbench/overview?{scope}", headers=hdrs).json()["data"]
                assert not any("同单同品无行号记录" in a["title"] for a in other["alerts"])
            boot = c.get("/api/workbench/bootstrap", headers=hdrs).json()
            assert boot is not None
        from shangmao.security.signed_link import sign_detail_link

        link = sign_detail_link("/d", "sales_order:ZX-001", ttl_seconds=120)
        with TestClient(app) as c:
            d_resp = c.get(link, headers=hdrs)
            assert d_resp.status_code == 200
            detail = d_resp.json()["detail"]

        with as_role(tenant, "boss", "boss") as s:
            ans = answer_question(
                s,
                template_name="period_net_sales",
                params={"period_start": "2026-10-10", "period_end": "2026-10-11"},
                footnote_obj="合成终端",
                footnote_caliber="期间净销售",
                footnote_period="2026-10-10~2026-10-11",
                cutoff_at="2026-10-11",
            )
            for scope_args in (
                {"period_start": "2026-10-11", "period_end": "2026-10-12"},
                {"period_start": "2026-10-10", "period_end": "2026-10-11",
                 "customer_roles": ["distributor"]},
            ):
                other_answer = answer_question(
                    s, template_name="period_net_sales", params=scope_args, footnote_obj="对照",
                    footnote_caliber="期间净销售", footnote_period="对照", cutoff_at="2026-10-12",
                )
                assert not other_answer.rows[0].get("ambiguous_line_count")
            outcomes.append(
                {
                    "ov_status": ov_env["availability"]["status"],
                    "fin_status": fin_env["availability"]["status"],
                    "ov_gross": ov["kpi"]["gross_sales_cents"],
                    "ov_net": ov["kpi"]["net_sales_cents"],
                    "ov_cost_status": ov["kpi"]["cost_coverage_status"],
                    "fin_gross": fin["kpi"]["gross_sales_cents"],
                    "fin_net": fin["kpi"]["net_sales_cents"],
                    "fin_cost_status": fin["kpi"]["cost_coverage_status"],
                    "detail_amt": detail["amount_cents"],
                    "detail_status": detail["amount_status"],
                    "detail_amb_len": len(detail.get("ambiguous_rows") or []),
                    "qa_text": ans.text,
                    "qa_gross": ans.rows[0]["gross_sales_cents"],
                    "qa_amb": ans.rows[0].get("ambiguous_line_count"),
                }
            )
    assert outcomes[0]["ov_status"] == "partial"
    assert outcomes[0]["fin_status"] == "partial"
    assert outcomes[0]["ov_gross"] is None
    assert outcomes[0]["ov_net"] is None
    assert outcomes[0]["ov_cost_status"] == "none"
    assert outcomes[0]["fin_gross"] is None
    assert outcomes[0]["fin_net"] is None
    assert outcomes[0]["fin_cost_status"] == "none"
    assert outcomes[0]["detail_amt"] is None
    assert outcomes[0]["detail_status"] == "ambiguous_pending"
    assert outcomes[0]["detail_amb_len"] == 2
    assert outcomes[0]["qa_gross"] == 0
    assert outcomes[0]["qa_amb"] == 2
    assert "待核" in outcomes[0]["qa_text"]
    assert outcomes[0] == outcomes[1]
    assert outcomes[1]["ov_gross"] is None
    assert outcomes[2]["ov_gross"] is None


def test_wo36_b4_qince_header_only_385_qa_and_evening_briefing(
    admin_engine, as_role, monkeypatch, tmp_path: Path
) -> None:
    """B4：勤策 3 单头 385 元无商品行时，问数与 10-05/10-12 晚报不得报退前已确认销售 0.00 元。"""
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo36-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo36-secret-synthetic-32bytes-test-k")
    hdrs = _auth("boss", "wo36-pass")

    tenant = f"t-wo36-b4-{tmp_path.name}"
    inst = tmp_path / "inst"
    manifest = _configure_connector(inst, "qince-sfa")
    b1 = tmp_path / "qc_b1"
    _write_csv(
        b1 / "直营订单单头.csv",
        ["订单号", "订单日期", "客户名称", "订货金额", "订单状态"],
        [
            ["Q-101", "2026-10-05", "勤策终端A", "160", "已审批"],
            ["Q-102", "2026-10-05", "勤策终端B", "90", "已审批"],
        ],
    )
    b2 = tmp_path / "qc_b2"
    _write_csv(
        b2 / "直营订单单头.csv",
        ["订单号", "订单日期", "客户名称", "订货金额", "订单状态"],
        [["Q-201", "2026-10-12", "勤策终端C", "135", "已审批"]],
    )
    res_b1 = _run_conn(admin_engine, manifest, b1, tenant, inst_dir=inst)
    res_b2 = _run_conn(admin_engine, manifest, b2, tenant, inst_dir=inst)
    assert res_b1.report.allows_business_conclusions()
    assert res_b2.report.allows_business_conclusions()

    app = create_app(local_identity=(tenant, "boss", "boss"))
    qs = "period_start=2026-10-01&period_end=2026-11-01"
    with TestClient(app) as c:
        ov = c.get(f"/api/workbench/overview?{qs}", headers=hdrs).json()["data"]
        assert ov["mode"] == "header_only"
        assert ov["kpi"]["header_order_amount_cents"] == 38500
        assert ov["kpi"]["gross_sales_cents"] is None

    with as_role(tenant, "boss", "boss") as s:
        q_rows = run_query(
            s,
            "period_net_sales",
            {"period_start": "2026-10-01", "period_end": "2026-11-01", "customer_roles": None},
        )
        assert q_rows[0]["gross_sales_cents"] is None
        assert q_rows[0]["net_sales_cents"] is None
        assert q_rows[0]["header_only_order_count"] == 3
        assert q_rows[0]["header_only_amount_cents"] == 38500

        ans = answer_question(
            s,
            template_name="period_net_sales",
            params={"period_start": "2026-10-01", "period_end": "2026-11-01"},
            footnote_obj="勤策门店",
            footnote_caliber="期间净销售",
            footnote_period="2026-10-01~2026-10-31",
            cutoff_at="2026-10-12 21:00",
        )
        assert "退前已确认销售待核" in ans.text
        assert "退前已确认销售 0.00 元" not in ans.text
        assert "385.00" in ans.text

        for day_obj, expected_amt in [
            (date(2026, 10, 5), "250.00"),
            (date(2026, 10, 12), "135.00"),
        ]:
            ev = build_evening_summary(s, tenant, day_obj, cutoff_at=f"{day_obj} 21:00")
            assert ev.gross_sales_cents is None
            assert ev.net_sales_cents is None
            txt = format_evening_text(ev)
            assert "退前已确认销售与净销售额均待核" in txt
            assert "退前已确认销售 0.00 元" not in txt
            assert expected_amt in txt
            job = on_sync_completed(s, tenant, day_obj, cutoff_at=f"{day_obj} 21:00")
            assert "退前已确认销售 0.00 元" not in job["text"]


def test_wo36_excel_coversheet_period_filter_dryrun_and_receipts(
    admin_engine, monkeypatch, tmp_path: Path
) -> None:
    """封面 Excel 第二页(XQ-0027)、跨期筛选、缺页对账、CK-101 干跑阻断与 1.2.0 对齐。"""
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo36-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo36-secret-synthetic-32bytes-test-k")
    hdrs = _auth("boss", "wo36-pass")

    import tomllib

    pyproject = tomllib.loads(
        (Path(__file__).resolve().parents[2] / "pyproject.toml").read_text(encoding="utf-8")
    )
    assert shangmao.__version__ == pyproject["project"]["version"]

    # 1) 勤策 封面 + 第二页 发货单明细 (XQ-0027, 147.60)
    t_qc = f"t-wo36-cover-{tmp_path.name}"
    inst_qc = tmp_path / "inst_qc"
    m_qc = _configure_connector(inst_qc, "qince-sfa")
    cov_src = tmp_path / "qc_cover"
    _write_xlsx(
        cov_src / "发货单明细.xlsx",
        [
            (
                "封面说明",
                [
                    ["导出说明", "内容"],
                    ["导出系统", "勤策SFA"],
                    ["注意事项", "请查看第二张业务明细页"],
                ],
            ),
            (
                "发货单明细",
                [
                    ["发货单号", "订单号", "发货日期", "客户", "发货单状态", "发货金额"],
                    ["XQ-0027", "ORD-027", "2026-10-15", "合成终端X", "已发货", "147.60"],
                ],
            ),
        ],
    )
    dry_res = _run_conn(admin_engine, m_qc, cov_src, t_qc, dry_run=True, inst_dir=inst_qc)
    imp_res = _run_conn(admin_engine, m_qc, cov_src, t_qc, dry_run=False, inst_dir=inst_qc)
    for r in (dry_res, imp_res):
        assert r.report.allows_business_conclusions()
        fmeta = r.report.reconciliation_receipt["files_read"][0]
        assert fmeta["sheet_name"] == "发货单明细"
        assert fmeta["skipped_cover_sheets"] == ["封面说明"]

    app_qc = create_app(local_identity=(t_qc, "boss", "boss"))
    with TestClient(app_qc) as c:
        oct_qs = "period_start=2026-10-01&period_end=2026-11-01"
        sep_qs = "period_start=2026-09-01&period_end=2026-10-01"
        ov_oct = c.get(f"/api/workbench/overview?{oct_qs}", headers=hdrs).json()["data"]
        assert len(ov_oct["delivery_headers"]) == 1
        assert ov_oct["delivery_headers"][0]["发货单号"] == "XQ-0027"
        assert str(ov_oct["delivery_headers"][0]["发货金额"]) == "147.60"
        # 2) 选 9 月不得回显 10 月发货单明细
        ov_sep = c.get(f"/api/workbench/overview?{sep_qs}", headers=hdrs).json()["data"]
        assert ov_sep["delivery_headers"] == []
        assert ov_sep["kpi"]["delivery_header_count"] == 0

    # 纯封面无有效业务列 -> 必须阻断
    bad_cover = tmp_path / "qc_bad_cover"
    _write_xlsx(bad_cover / "发货单明细.xlsx", [("封面说明", [["说明", "值"], ["系统", "勤策"]])])
    bad_res = _run_conn(
        admin_engine, m_qc, bad_cover, f"{t_qc}-bad", dry_run=True, inst_dir=inst_qc
    )
    assert not bad_res.report.allows_business_conclusions()
    assert bad_res.report.blocking_errors

    # 3) 舟谱缺第 2 页与 CLI 默认输出 + inventory 命令验证
    t_zp_gap = f"t-wo36-gap-{tmp_path.name}"
    inst_zp = tmp_path / "inst_zp"
    m_zp = _configure_connector(inst_zp, "zhoupu-erp", account="缺页测试账套")
    gap_dir = tmp_path / "zp_gap"
    _write_json(
        gap_dir / "销售明细查询_第1页.json",
        {
            "page": 1,
            "total_pages": 3,
            "records": [
                {
                    "orderId": "ZP-G1",
                    "submitTime": "2026-10-10 10:00:00",
                    "orderState": "财务确认",
                    "consumerId": "C1",
                    "consumerName": "客户A",
                    "goodsId": "SKU1",
                    "goodsName": "品1",
                    "specifications": "每件",
                    "financeSalesBaseQuantity": 1,
                    "baseSalesPrice": "10.00",
                }
            ],
        },
    )
    _write_json(
        gap_dir / "销售明细查询_第3页.json",
        {
            "page": 3,
            "total_pages": 3,
            "records": [
                {
                    "orderId": "ZP-G3",
                    "submitTime": "2026-10-10 11:00:00",
                    "orderState": "财务确认",
                    "consumerId": "C1",
                    "consumerName": "客户A",
                    "goodsId": "SKU1",
                    "goodsName": "品1",
                    "specifications": "每件",
                    "financeSalesBaseQuantity": 1,
                    "baseSalesPrice": "10.00",
                }
            ],
        },
    )
    inv_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "shangmao.cli",
            "--config-dir",
            str(inst_zp),
            "connectors",
            "inventory",
            "zhoupu-erp",
            "--dir",
            str(gap_dir),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
        env=_db_env(),
    )
    inv_json = json.loads(inv_proc.stdout)
    assert inv_json["missing_pages"] == [2]

    gap_res = _run_conn(admin_engine, m_zp, gap_dir, t_zp_gap, inst_dir=inst_zp)
    rcpt = gap_res.report.reconciliation_receipt
    assert rcpt["coverage_and_gaps"]["missing_pages"] == [2]
    assert rcpt["source_totals"]["integrity_status"] == "missing_page"

    # CLI 默认非 JSON 文本回执（复导）
    run_once = subprocess.run(
        [
            sys.executable,
            "-m",
            "shangmao.cli",
            "--config-dir",
            str(inst_zp),
            "connectors",
            "run",
            "zhoupu-erp",
            "--tenant",
            t_zp_gap,
            "--dir",
            str(gap_dir),
        ],
        capture_output=True,
        text=True,
        check=True,
        env=_db_env(),
    )
    assert "skipped_as_duplicate=True" in run_once.stdout
    assert "batch_id=" in run_once.stdout
    assert str(gap_dir.resolve()) in run_once.stdout

    # 4) 昆明 CK-101 重复单头 smb import --dry-run 必须 exit 2 且零写入；有效两行通过
    t_ck = f"t-wo36-ck-{tmp_path.name}"
    ck_map = tmp_path / "ck_mapping.yaml"
    ck_map.write_text(
        """tables:
  customers:
    file: customers.csv
    header_row: 1
    amount_unit: yuan
    columns:
      external_code: {source: 客户编码}
      name: {source: 客户名称}
      customer_role: {source: 客户类型}
  products:
    file: products.csv
    header_row: 1
    amount_unit: yuan
    columns:
      sku: {source: 货号}
      name: {source: 商品名称}
      base_category: {source: 品类}
  sales_orders:
    file: sales_orders.csv
    header_row: 1
    amount_unit: yuan
    columns:
      doc_no: {source: 单据号}
      business_date: {source: 业务日期}
      customer_name: {source: 客户名称}
  sales_order_lines:
    file: sales_order_lines.csv
    header_row: 1
    amount_unit: yuan
    columns:
      doc_no: {source: 单据号}
      sku: {source: 货号}
      trade_unit: {source: 交易单位}
      trade_qty: {source: 交易数量}
      trade_unit_price: {source: 成交单价, convert: amount}
      base_unit: {source: 基础单位}
      base_qty: {source: 基础数量}
      ordered_base_qty: {source: 订货数量}
""",
        encoding="utf-8",
    )
    ck_dir = tmp_path / "ck_dup"
    _write_csv(
        ck_dir / "customers.csv",
        ["客户编码", "客户名称", "客户类型"],
        [["C1", "终端1", "terminal"]],
    )
    _write_csv(
        ck_dir / "products.csv",
        ["货号", "商品名称", "品类"],
        [["SKU-1", "商品1", "饮料"]],
    )
    _write_csv(
        ck_dir / "sales_orders.csv",
        ["单据号", "业务日期", "客户名称"],
        [["CK-101", "2026-10-10", "终端1"], ["CK-101", "2026-10-10", "终端1"]],
    )
    _write_csv(
        ck_dir / "sales_order_lines.csv",
        ["单据号", "货号", "交易单位", "交易数量", "成交单价", "基础单位", "基础数量", "订货数量"],
        [
            ["CK-101", "SKU-1", "件", "8", "10.00", "件", "8", "8"],
            ["CK-101", "SKU-1", "件", "4", "10.00", "件", "4", "4"],
        ],
    )
    ck_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "shangmao.cli",
            "import",
            str(ck_dir),
            "--tenant",
            t_ck,
            "--mapping",
            str(ck_map),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
        env=_db_env(),
    )
    assert ck_proc.returncode == 2
    assert "CK-101" in ck_proc.stderr
    with Session(admin_engine) as s:
        cnt_batches = s.scalar(
            text("SELECT COUNT(*) FROM sync_batches WHERE tenant_id = :t"), {"t": t_ck}
        )
        assert int(cnt_batches or 0) == 0

    # 有效单头 + 8/4 两行干跑通过
    _write_csv(
        ck_dir / "sales_orders.csv",
        ["单据号", "业务日期", "客户名称"],
        [["CK-101", "2026-10-10", "终端1"]],
    )
    ck_ok = subprocess.run(
        [
            sys.executable,
            "-m",
            "shangmao.cli",
            "import",
            str(ck_dir),
            "--tenant",
            t_ck,
            "--mapping",
            str(ck_map),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
        env=_db_env(),
    )
    assert ck_ok.returncode == 0

    # 5) 多候选业务工作表阻断、三厂商首表正例及拉卡拉跨期退款调整披露
    multi_xlsx = tmp_path / "qc_multi"
    _write_xlsx(
        multi_xlsx / "发货单明细.xlsx",
        [
            (
                "SheetA",
                [
                    ["发货单号", "订单号", "发货日期", "客户", "发货单状态", "发货金额"],
                    ["FA-1", "O-1", "2026-10-10", "终端A", "已发货", "50.00"],
                ],
            ),
            (
                "SheetB",
                [
                    ["发货单号", "订单号", "发货日期", "客户", "发货单状态", "发货金额"],
                    ["FB-1", "O-2", "2026-10-10", "终端B", "已发货", "60.00"],
                ],
            ),
        ],
    )
    multi_res = _run_conn(
        admin_engine, m_qc, multi_xlsx, f"{t_qc}-multi", dry_run=True, inst_dir=inst_qc
    )
    assert not multi_res.report.allows_business_conclusions()
    assert any("多个可识别工作表" in e for e in multi_res.report.blocking_errors)

    # 拉卡拉 Sheet1 云收银正例 + B2B 跨期退款披露
    inst_lk = tmp_path / "inst_lk"
    m_lk = _configure_connector(inst_lk, "lakala-yunzhanggui", account="拉卡拉合成账套")
    lk_pos = tmp_path / "lk_pos_xlsx"
    _write_xlsx(
        lk_pos / "商品列表.xlsx",
        [
            (
                "商品库存",
                [["商品名", "条码", "仓库库存", "总库存"], ["可乐330ml", "6901", "30", "39"]],
            )
        ],
    )
    _write_xlsx(
        lk_pos / "出库明细.xlsx",
        [
            (
                "出库",
                [
                    ["出库单号", "出库类型", "创建时间", "商品名", "仓库", "出库数量/重量"],
                    ["CK-901", "调拨出库", "2026-10-15 10:00:00", "可乐330ml", "总仓", "4"],
                ],
            )
        ],
    )
    lk_pos_res = _run_conn(admin_engine, m_lk, lk_pos, f"t-lkpos-{tmp_path.name}", inst_dir=inst_lk)
    assert lk_pos_res.report.allows_business_conclusions()
    lk_b2b = tmp_path / "lk_cross_ret"
    _write_json(
        lk_b2b / "订单查询_第1页.json",
        {
            "orders": [
                {
                    "shopId": "S1",
                    "dataNumber": "LKL-901",
                    "creationTime": "2026-09-28 10:00:00",
                    "customerId": "C1",
                    "customerName": "拉卡拉客户甲",
                    "actualTotalPrice": 1000,
                    "salesOrderItems": [
                        {
                            "id": "i1",
                            "skuCode": "SKU-L1",
                            "skuName": "饮品L",
                            "salesUnit": "件",
                            "quantity": 1,
                            "actualUnitPrice": 1000,
                            "actualTotalPrice": 1000,
                            "refundedQuantity": 1,
                            "refundAmount": 1000,
                            "refundDate": "2026-10-02",
                        }
                    ],
                }
            ]
        },
    )
    lk_cross_res = _run_conn(
        admin_engine, m_lk, lk_b2b, f"t-lkcross-{tmp_path.name}", dry_run=True, inst_dir=inst_lk
    )
    assert lk_cross_res.report.allows_business_conclusions()
    cross_adj = lk_cross_res.report.reconciliation_receipt["coverage_and_gaps"][
        "cross_period_return_adjustments"
    ]
    assert len(cross_adj) == 1
    assert cross_adj[0]["order_date"] == "2026-09-28"
    assert cross_adj[0]["refund_date"] == "2026-10-02"

    # 6) smb init 后直接执行 connectors configure --overwrite 不得因同文件拷贝抛 SameFileError
    inst_init = tmp_path / "inst_after_init"
    r_init = subprocess.run(
        [sys.executable, "-m", "shangmao.cli", "--config-dir", str(inst_init), "init"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert r_init.returncode == 0
    r_cfg = subprocess.run(
        [
            sys.executable,
            "-m",
            "shangmao.cli",
            "--config-dir",
            str(inst_init),
            "connectors",
            "configure",
            "zhoupu-erp",
            "--account",
            "合成测试账套",
            "--verify-unit",
            "init后配置",
            "--overwrite",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(r_cfg.stdout)["ok"] is True
