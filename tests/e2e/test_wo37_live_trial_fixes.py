"""WO-37 联调缺陷回归测试：拉卡拉交接核平、重叠 glob 去重与分页总条数核验。"""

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

from shangmao.connectors.adapters import extract_page_info_from_files
from shangmao.connectors.contract import ContractReport
from shangmao.connectors.runner import _finalize_import, run_file_import_connector
from shangmao.ingest.standard_package import StandardPackage

pytestmark = pytest.mark.e2e


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_csv(path: Path, headers: list[str], rows: list[list[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(headers)
        w.writerows(rows)


def _configure(inst_dir: Path, connector_id: str, *, account: str = "WO37测试账套") -> Path:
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
            "WO37联调回归核对单位",
        ],
        check=True,
    )
    return inst_dir / "connectors" / connector_id / "manifest.yaml"


def test_wo37_lakala_handover_without_returns_reconciles_zero_variance(
    admin_engine, tmp_path: Path
) -> None:
    """拉卡拉 1 销售单 + 1 交接单 + 0 退单：source unique_headers=2 与 DB 核平且零差额。"""
    tenant = f"t-wo37-lk-{tmp_path.name}"
    inst = tmp_path / "inst_lk"
    manifest = _configure(inst, "lakala-yunzhanggui")
    src = tmp_path / "src_lk"
    _write_json(
        src / "_source_status.json",
        {
            "authorized": True,
            "account": "WO37测试账套",
            "official_control_total": {
                "sales_amount_yuan": "12.00",
                "refund_amount_yuan": "0.00",
            },
        },
    )
    _write_json(
        src / "订单查询_第1页.json",
        {
            "page": 1,
            "total_pages": 1,
            "total": 1,
            "orders": [
                {
                    "shopId": "S1",
                    "dataNumber": "L-901",
                    "creationTime": "2026-10-12 10:00:00",
                    "customerId": "C1",
                    "customerName": "拉卡拉测试店",
                    "actualTotalPrice": 1200,
                    "salesOrderItems": [
                        {
                            "id": "901a",
                            "skuCode": "SKU-901",
                            "skuName": "苏打水",
                            "salesUnit": "件",
                            "quantity": 1,
                            "actualUnitPrice": 1200,
                            "actualTotalPrice": 1200,
                            "refundedQuantity": 0,
                            "refundAmount": 0,
                        }
                    ],
                }
            ],
        },
    )
    _write_csv(
        src / "仓库另附_交接单.csv",
        ["交接单号", "来源订单号", "来源行标识", "货号", "实发件数", "出库日期", "仓库名称"],
        [["JH-901", "L-901", "901a", "SKU-901", "1", "2026-10-12", "中心仓"]],
    )

    with Session(admin_engine) as s:
        res = run_file_import_connector(
            manifest, source_dir=src, tenant_id=tenant, session=s, instance_dir=inst
        )
        s.commit()

    assert res.report.allows_business_conclusions()
    st = res.report.reconciliation_receipt["source_totals"]
    assert st["unique_headers"] == 2
    assert st["return_headers"] == 0
    assert st["delivery_headers"] == 1
    recon = res.report.reconciliation_receipt["db_reconciliation"]
    assert recon["status"] == "reconciled"
    assert recon["variance_rows"] == 0
    assert recon["reconciled"] is True
    assert recon["header_reconciliation"]["loaded"] == {
        "sales_orders": 1,
        "returns": 0,
        "deliveries": 1,
    }
    assert recon["header_reconciliation"]["loaded_total"] == 2

    with Session(admin_engine) as s:
        cnt = s.execute(
            text(
                "SELECT (SELECT COUNT(*) FROM std_sales_orders WHERE tenant_id=:t),"
                " (SELECT COUNT(*) FROM std_deliveries WHERE tenant_id=:t),"
                " (SELECT COUNT(*) FROM std_returns WHERE tenant_id=:t)"
            ),
            {"t": tenant},
        ).one()
        assert tuple(int(x) for x in cnt) == (1, 1, 0)


def test_wo37_reconciliation_flags_variance_when_headers_or_quarantine_differ(
    admin_engine, tmp_path: Path
) -> None:
    """source unique_headers 与入库单头不一致时标 variance_detected 且 reconciled=False。"""
    tenant = f"t-wo37-var-{tmp_path.name}"
    pkg = StandardPackage(
        tenant_id=tenant,
        batch_hash="wo37-variance-hash",
        data_cutoff_at="2026-10-12T10:00:00+08:00",
        exporter_name="lakala-yunzhanggui",
        source_system="lakala",
        tables={
            "customers": [{"external_code": "C1", "name": "店1", "customer_role": "terminal"}],
            "products": [{"sku": "SKU-1", "name": "品1", "base_category": "饮品"}],
            "sales_orders": [
                {"doc_no": "SO-1", "business_date": "2026-10-12", "customer_name": "店1"}
            ],
            "sales_order_lines": [
                {
                    "doc_no": "SO-1",
                    "line_no": "1",
                    "sku": "SKU-1",
                    "trade_unit": "件",
                    "trade_qty": "1",
                    "trade_unit_price": "10.00",
                    "base_unit": "件",
                    "base_qty": "1",
                }
            ],
        },
        coverage=[],
    )
    report = ContractReport(
        connector_id="lakala-yunzhanggui",
        mode="file_import",
        tenant_id=tenant,
        dry_run=False,
        generated_at="2026-10-12T10:00:00+00:00",
        contract_status="passed",
        reconciliation_receipt={
            "source_totals": {"unique_headers": 3},
            "db_reconciliation": {},
        },
    )
    with Session(admin_engine) as s:
        res = _finalize_import(
            report,
            pkg,
            dry_run=False,
            quarantine_unresolved=False,
            fallback_catalog=None,
            session=s,
            skipped_subtotals={},
        )
        s.rollback()
    recon = res.report.reconciliation_receipt["db_reconciliation"]
    assert recon["variance_rows"] == 2
    assert recon["reconciled"] is False
    assert recon["status"] == "variance_detected"


def test_wo37_adapter_globs_deduplicate_overlapping_filenames(admin_engine, tmp_path: Path) -> None:
    """舟谱访销退单.csv 与 勤策团队日报与拜访.json 不得因重叠 glob 被重复读取或翻倍计数。"""
    # 1) 舟谱 访销退单.csv 只计 1 次 9.00
    t_zp = f"t-wo37-zpglob-{tmp_path.name}"
    inst_zp = tmp_path / "inst_zp"
    m_zp = _configure(inst_zp, "zhoupu-erp")
    src_zp = tmp_path / "src_zp"
    _write_csv(
        src_zp / "品牌销售明细.csv",
        [
            "商品", "类别", "条码", "客户", "仓库", "结算数量",
            "结算价", "结算金额", "退货数量", "订单编号", "结算单号", "订单时间",
        ],
        [
            [
                "青茶", "饮品", "SKU-1", "店甲", "主仓", "3",
                "10", "30", "", "ZP-1", "JS-1", "2026-10-10 09:00:00",
            ]
        ],
    )
    _write_csv(
        src_zp / "访销退单.csv",
        [
            "单据编号", "客户", "仓库", "状态", "订单金额",
            "签收金额", "入库金额", "已结款", "未结款", "审核时间",
        ],
        [["RT-1", "店甲", "主仓", "已结款", "9", "9", "9", "9", "0", "2026-10-10 15:00:00"]],
    )
    with Session(admin_engine) as s:
        res_zp = run_file_import_connector(
            m_zp, source_dir=src_zp, tenant_id=t_zp, session=s, instance_dir=inst_zp
        )
        s.commit()
    zp_files = [f["file"] for f in res_zp.report.reconciliation_receipt["files_read"]]
    assert zp_files.count("访销退单.csv") == 1
    zp_st = res_zp.report.reconciliation_receipt["source_totals"]
    assert zp_st["control_return_amount_yuan"] == "9.00"
    assert res_zp.report.reconciliation_receipt["db_reconciliation"]["variance_rows"] == 0

    # 2) 勤策 团队日报与拜访.json 同时匹配 *拜访*.json 和 *日报*.json，只计 1 批日报
    t_qc = f"t-wo37-qcglob-{tmp_path.name}"
    inst_qc = tmp_path / "inst_qc"
    m_qc = _configure(inst_qc, "qince-sfa")
    src_qc = tmp_path / "src_qc"
    _write_json(
        src_qc / "团队日报与拜访.json",
        {
            "business_date": "2026-10-05",
            "daily": {"submitted": 3},
            "visits": {"rows": [{"temp_number": "V-1", "customer": "店A"}]},
        },
    )
    res_qc = run_file_import_connector(
        m_qc, source_dir=src_qc, tenant_id=t_qc, dry_run=True, instance_dir=inst_qc
    )
    qc_files = [f["file"] for f in res_qc.report.reconciliation_receipt["files_read"]]
    assert qc_files.count("团队日报与拜访.json") == 1
    assert res_qc.report.reconciliation_receipt["source_totals"]["daily_batches"] == 1
    assert res_qc.report.reconciliation_receipt["source_totals"]["visit_rows"] == 1


def test_wo37_pagination_distinguishes_total_records_from_total_pages(
    admin_engine, tmp_path: Path
) -> None:
    """current=1, total=2 且实含 2 条记录时核平无缺页；total=5 实读 2 条时显式标记未核平/缺页。"""
    p1 = tmp_path / "ok" / "销售明细查询_第1页.json"
    _write_json(p1, {"current": 1, "total": 2, "records": [{"id": 1}, {"id": 2}]})
    info_ok = extract_page_info_from_files(
        [p1], {p1.name: json.loads(p1.read_text(encoding="utf-8"))}
    )
    assert info_ok["missing_pages"] == []
    assert info_ok["actual_record_count"] == 2
    assert info_ok["page_count_reconciled"] == "ok"
    assert "无缺页" in str(info_ok["pagination_note"])

    p2 = tmp_path / "gap" / "销售明细查询_第1页.json"
    _write_json(p2, {"current": 1, "size": 2, "total": 5, "records": [{"id": 1}, {"id": 2}]})
    info_gap = extract_page_info_from_files(
        [p2], {p2.name: json.loads(p2.read_text(encoding="utf-8"))}
    )
    assert info_gap["missing_pages"] == [2, 3]
    assert info_gap["page_count_reconciled"] == "missing"

    # 端到端检查舟谱适配器在 current=1,total=2 下的回执
    inst = tmp_path / "inst"
    manifest = _configure(inst, "zhoupu-erp")
    src = tmp_path / "zp_cur"
    _write_json(
        src / "销售明细查询_第1页.json",
        {
            "current": 1,
            "total": 2,
            "records": [
                {
                    "orderId": "ZP-1",
                    "goodsId": "SKU-1",
                    "goodsName": "青茶",
                    "consumerId": "C1",
                    "consumerName": "店甲",
                    "submitTime": "2026-10-05 10:00:00",
                    "orderState": "财务确认",
                    "financeSalesBaseQuantity": 3,
                    "baseSalesPrice": 8.5,
                    "financeSalesAmount": 25.5,
                },
                {
                    "orderId": "ZP-P1",
                    "goodsId": "SKU-1",
                    "goodsName": "青茶",
                    "consumerId": "C1",
                    "consumerName": "店甲",
                    "submitTime": "2026-10-05 11:00:00",
                    "orderState": "待财务确认",
                    "planAmount": 17.0,
                    "financeSalesBaseQuantity": 0,
                    "financeSalesAmount": 0,
                },
            ],
        },
    )
    res = run_file_import_connector(
        manifest,
        source_dir=src,
        tenant_id=f"t-wo37-pg-{tmp_path.name}",
        dry_run=True,
        instance_dir=inst,
    )
    gaps = res.report.reconciliation_receipt["coverage_and_gaps"]
    assert gaps["missing_pages"] == []
    assert gaps["page_count_reconciled"] == "ok"
    assert "无缺页" in str(gaps["pagination_note"])
