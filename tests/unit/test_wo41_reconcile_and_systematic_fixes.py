"""WO-41 单元测试：超额分页阻断、三态退款控制数、JSON/CSV 分离去重与干跑契约拦截。"""

from __future__ import annotations

import json
from pathlib import Path

from shangmao.api.cockpit_queries import _pick_num_or_none
from shangmao.connectors.adapters import render_finance_signoff_markdown
from shangmao.connectors.adapters.lakala import load_lakala_package
from shangmao.connectors.adapters.qince import load_qince_package
from shangmao.connectors.adapters.zhoupu import load_zhoupu_package
from shangmao.connectors.contract import evaluate_contract
from shangmao.connectors.manifest import load_manifest
from shangmao.ingest.standard_package import StandardPackage

REPO_ROOT = Path(__file__).resolve().parents[2]


def _write_zp_json(path: Path, *, total: int, records: list[dict[str, object]]) -> None:
    path.write_text(
        json.dumps({"current": 1, "total": total, "records": records}, ensure_ascii=False),
        encoding="utf-8",
    )


def test_wo41_excess_pagination_blocked_across_all_three_vendors(tmp_path: Path) -> None:
    """三厂商实读唯一记录超出声明总数时一律 Fail-Closed 阻断，签收单严禁出现“已核平”。"""
    # 1. 舟谱：声明 2 条，实读 3 条（30 元 -> 60 元）
    zp_dir = tmp_path / "zp"
    zp_dir.mkdir()
    recs = [
        {
            "orderId": f"ZP-{idx}",
            "goodsId": "SKU-1",
            "goodsName": "汽水",
            "consumerName": "甲店",
            "submitTime": "2026-10-10 09:00:00",
            "financeSalesBaseQuantity": 1,
            "baseSalesPrice": 15,
            "financeSalesAmount": 15,
            "lineNo": "1",
        }
        for idx in (1, 2, 3)
    ]
    _write_zp_json(zp_dir / "销售明细查询_第1页.json", total=2, records=recs)
    zp_manifest = load_manifest(REPO_ROOT / "configs/connectors/zhoupu-erp/manifest.yaml")
    zp_res = load_zhoupu_package(zp_dir, tenant_id="t-zp-exc", manifest=zp_manifest)
    assert zp_res.package is None
    assert zp_res.pre_errors
    assert "超额阻断" in zp_res.pre_errors[0]
    assert zp_res.reconciliation_receipt["source_totals"]["integrity_status"] == "count_mismatch"
    assert zp_res.reconciliation_receipt["coverage_and_gaps"]["page_count_reconciled"] == "excess"
    report = evaluate_contract(
        None,
        manifest=zp_manifest,
        tenant_id="t-zp-exc",
        dry_run=False,
        pre_errors=zp_res.pre_errors,
        reconciliation_receipt=zp_res.reconciliation_receipt,
    )
    md = render_finance_signoff_markdown(report.to_dict())
    assert "已阻断" in md
    assert "已核平" not in md

    # 2. 拉卡拉：声明 1 单，实读 2 单
    lkl_dir = tmp_path / "lkl"
    lkl_dir.mkdir()
    b2b = {
        "total": 1,
        "page": 1,
        "orders": [
            {
                "id": f"O-{i}",
                "shopId": "S-1",
                "dataNumber": f"LKL-{i}",
                "customerId": "C-1",
                "customerName": "店1",
                "creationTime": "2026-10-10 10:00:00",
                "salesOrderItems": [
                    {
                        "id": "1",
                        "skuCode": "SKU-1",
                        "skuName": "汽水",
                        "salesUnit": "件",
                        "quantity": 1,
                        "actualUnitPrice": 1000,
                    }
                ],
            }
            for i in (1, 2)
        ],
    }
    (lkl_dir / "订单查询_p1.json").write_text(json.dumps(b2b, ensure_ascii=False), encoding="utf-8")
    lkl_manifest = load_manifest(REPO_ROOT / "configs/connectors/lakala-yunzhanggui/manifest.yaml")
    lkl_res = load_lakala_package(lkl_dir, tenant_id="t-lkl-exc", manifest=lkl_manifest)
    assert lkl_res.package is None
    assert lkl_res.reconciliation_receipt["source_totals"]["integrity_status"] == "count_mismatch"

    # 3. 勤策：声明 1 单，实读 2 单
    qc_dir = tmp_path / "qc"
    qc_dir.mkdir()
    qc_payload = {
        "total": 1,
        "page": 1,
        "headers": ["订单号", "订单日期", "客户", "订货金额", "状态"],
        "rows": [
            ["QC-1", "2026-10-10", "门甲", "100.00", "已确认"],
            ["QC-2", "2026-10-10", "门乙", "200.00", "已确认"],
        ],
    }
    (qc_dir / "直营订单_第1页.json").write_text(
        json.dumps(qc_payload, ensure_ascii=False), encoding="utf-8"
    )
    qc_manifest = load_manifest(REPO_ROOT / "configs/connectors/qince-sfa/manifest.yaml")
    qc_res = load_qince_package(qc_dir, tenant_id="t-qc-exc", manifest=qc_manifest)
    assert qc_res.package is None
    assert qc_res.reconciliation_receipt["source_totals"]["integrity_status"] == "count_mismatch"


def test_wo41_zhoupu_three_state_return_control_total_and_signoff(tmp_path: Path) -> None:
    """舟谱控制退货金额三态：自带 5 元->5.00；明确零->0.00；缺售后->None 且签收单写待核。"""
    zp_manifest = load_manifest(REPO_ROOT / "configs/connectors/zhoupu-erp/manifest.yaml")

    # A. 自带 5 元销退 + 纯金额退款分枝
    d_five = tmp_path / "five"
    d_five.mkdir()
    _write_zp_json(
        d_five / "销售明细查询_第1页.json",
        total=2,
        records=[
            {
                "orderId": "S-1",
                "goodsId": "SKU-1",
                "goodsName": "汽水",
                "consumerName": "合成店",
                "submitTime": "2026-10-05 10:00:00",
                "financeSalesBaseQuantity": 3,
                "baseSalesPrice": 10,
                "financeSalesAmount": 30,
                "financeReturnBaseQuantity": 1,
                "financeReturnAmount": 5,
                "lineNo": "1",
            },
            {
                "orderId": "S-2",
                "goodsId": "SKU-2",
                "goodsName": "纯退差价品",
                "consumerName": "合成店",
                "submitTime": "2026-10-05 10:05:00",
                "financeSalesBaseQuantity": 1,
                "baseSalesPrice": 20,
                "financeSalesAmount": 20,
                "financeReturnBaseQuantity": 0,
                "financeReturnAmount": 4,
                "lineNo": "1",
            },
        ],
    )
    res_five = load_zhoupu_package(d_five, tenant_id="t-five", manifest=zp_manifest)
    assert res_five.package is not None
    assert res_five.reconciliation_receipt["source_totals"]["control_sales_amount_yuan"] == "50.00"
    assert res_five.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] == "9.00"
    ret_lines = res_five.package.tables["return_lines"]
    amt_only = [ln for ln in ret_lines if ln.get("refund_kind") == "amount_only"]
    assert len(amt_only) == 1
    assert amt_only[0]["base_qty"] == "0"

    # B. 明确零销退
    d_zero = tmp_path / "zero"
    d_zero.mkdir()
    _write_zp_json(
        d_zero / "销售明细查询_第1页.json",
        total=1,
        records=[
            {
                "orderId": "S-1",
                "goodsId": "SKU-1",
                "goodsName": "汽水",
                "consumerName": "合成店",
                "submitTime": "2026-10-05 10:00:00",
                "financeSalesBaseQuantity": 3,
                "baseSalesPrice": 10,
                "financeSalesAmount": 30,
                "financeReturnBaseQuantity": 0,
                "financeReturnAmount": 0,
                "lineNo": "1",
            }
        ],
    )
    res_zero = load_zhoupu_package(d_zero, tenant_id="t-zero", manifest=zp_manifest)
    assert res_zero.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] == "0.00"

    # C. 未提供售后列或访销退单 -> None，签收单不能印“0.00”也不能印“已核平”
    d_miss = tmp_path / "miss"
    d_miss.mkdir()
    _write_zp_json(
        d_miss / "销售明细查询_第1页.json",
        total=1,
        records=[
            {
                "orderId": "S-1",
                "goodsId": "SKU-1",
                "goodsName": "汽水",
                "consumerName": "合成店",
                "submitTime": "2026-10-05 10:00:00",
                "financeSalesBaseQuantity": 3,
                "baseSalesPrice": 10,
                "financeSalesAmount": 30,
                "lineNo": "1",
            }
        ],
    )
    res_miss = load_zhoupu_package(d_miss, tenant_id="t-miss", manifest=zp_manifest)
    assert res_miss.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] is None
    mock_report = {
        "connector_id": "zhoupu-erp",
        "tenant_id": "t-miss",
        "dry_run": False,
        "contract_status": "passed",
        "reconciliation_receipt": {
            **res_miss.reconciliation_receipt,
            "db_reconciliation": {"batch_id": 1, "status": "reconciled", "reconciled": True},
        },
    }
    md_miss = render_finance_signoff_markdown(mock_report)
    assert "待核（缺售后资料或存在待核退单）" in md_miss
    assert "库表行数已核平（缺售后资料" in md_miss


def test_wo41_cross_format_json_plus_csv_dedup_no_false_missing_gap(tmp_path: Path) -> None:
    """舟谱与勤策同时提供完整 JSON 与重复 CSV 时，跨格式去重不扣减 JSON 分页计数。"""
    zp_dir = tmp_path / "zp_mix"
    zp_dir.mkdir()
    _write_zp_json(
        zp_dir / "销售明细查询_第1页.json",
        total=3,
        records=[
            {
                "orderId": f"O-{i}",
                "goodsId": "0007",
                "goodsName": "青茶",
                "consumerName": "甲店",
                "submitTime": "2026-10-10 09:00:00",
                "financeSalesBaseQuantity": 2,
                "baseSalesPrice": 10,
                "financeSalesAmount": 20,
                "lineNo": "1",
            }
            for i in ("A", "B", "C")
        ],
    )
    csv_lines = [
        "商品,商品编码,客户,结算数量,结算价,结算金额,订单编号,lineNo,订单时间",
        *[
            f"青茶,0007,甲店,2,10,20,O-{i},1,2026-10-10 09:00:00"
            for i in ("A", "B", "C")
        ],
    ]
    (zp_dir / "品牌销售明细.csv").write_text("\n".join(csv_lines) + "\n", encoding="utf-8")
    zp_manifest = load_manifest(REPO_ROOT / "configs/connectors/zhoupu-erp/manifest.yaml")
    zp_res = load_zhoupu_package(zp_dir, tenant_id="t-zp-mix", manifest=zp_manifest)
    assert zp_res.package is not None
    assert zp_res.reconciliation_receipt["coverage_and_gaps"]["page_count_reconciled"] == "ok"
    assert zp_res.reconciliation_receipt["ingestion_breakdown"]["pagination_deduped_rows"] == 0
    assert zp_res.reconciliation_receipt["ingestion_breakdown"]["cross_format_deduped_rows"] == 3
    assert zp_res.reconciliation_receipt["source_totals"]["control_sales_amount_yuan"] == "60.00"

    # 勤策同单不同内容应阻断；同内容 JSON + CSV 不误报缺数
    qc_dir = tmp_path / "qc_mix"
    qc_dir.mkdir()
    (qc_dir / "直营订单_第1页.json").write_text(
        json.dumps(
            {
                "total": 1,
                "page": 1,
                "headers": ["订单号", "订单日期", "客户", "订货金额", "状态"],
                "rows": [["QC-9", "2026-10-10", "甲店", "50.00", "已确认"]],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (qc_dir / "直营订单.csv").write_text(
        "订单号,订单日期,客户,订货金额,状态\nQC-9,2026-10-10,甲店,50.00,已确认\n",
        encoding="utf-8",
    )
    qc_manifest = load_manifest(REPO_ROOT / "configs/connectors/qince-sfa/manifest.yaml")
    qc_res = load_qince_package(qc_dir, tenant_id="t-qc-mix", manifest=qc_manifest)
    assert qc_res.package is not None
    assert qc_res.reconciliation_receipt["coverage_and_gaps"]["page_count_reconciled"] == "ok"
    assert qc_res.reconciliation_receipt["ingestion_breakdown"]["cross_format_deduped_rows"] == 1

    # 勤策同号冲突阻断
    (qc_dir / "直营订单.csv").write_text(
        "订单号,订单日期,客户,订货金额,状态\nQC-9,2026-10-10,甲店,99.00,已确认\n",
        encoding="utf-8",
    )
    qc_conflict = load_qince_package(qc_dir, tenant_id="t-qc-conf", manifest=qc_manifest)
    assert qc_conflict.package is None
    assert qc_conflict.pre_errors
    assert "冲突" in qc_conflict.pre_errors[0]


def test_wo41_dry_run_precheck_and_pick_num_safety() -> None:
    """dry-run 校验与 _pick_num_or_none 遇非数字或非有限数返回 None。"""
    assert _pick_num_or_none({"实物库存": "暂无"}, ("实物库存",)) is None
    assert _pick_num_or_none({"实物库存": "NaN"}, ("实物库存",)) is None
    assert _pick_num_or_none({"实物库存": "Infinity"}, ("实物库存",)) is None
    assert _pick_num_or_none({"实物库存": "1,234.5"}, ("实物库存",)) == 1234.5

    manifest = load_manifest(REPO_ROOT / "configs/connectors/generic-l1-erp/manifest.yaml")
    bad_pkg = StandardPackage(
        tenant_id="t-bad",
        batch_hash="bad-num",
        data_cutoff_at="2026-10-10T18:00:00+08:00",
        exporter_name="generic-l1-erp",
        source_system="generic-l1-erp",
        tables={
            "customers": [
                {"external_code": "C1", "name": "店1", "customer_role": "terminal"}
            ],
            "products": [{"sku": "S1", "name": "品1", "base_category": "饮品"}],
            "sales_orders": [
                {
                    "doc_no": "SO-1",
                    "business_date": "2026-10-10",
                    "posted_at": "2026-10-10T18:00:00+08:00",
                    "customer_name": "店1",
                }
            ],
            "sales_order_lines": [
                {
                    "doc_no": "SO-1",
                    "line_no": "1",
                    "sku": "S1",
                    "trade_unit": "箱",
                    "trade_qty": "abc",
                    "trade_unit_price": "10.00",
                    "base_unit": "箱",
                    "base_qty": "1",
                }
            ],
        },
    )
    rep = evaluate_contract(bad_pkg, manifest=manifest, tenant_id="t-bad", dry_run=True)
    assert rep.contract_status == "blocked"
    assert any("trade_qty" in e for e in rep.blocking_errors)


def test_wo41_unattributed_pending_return_and_string_total_and_qince_amt_norm(
    tmp_path: Path,
) -> None:
    """无日期待核退单严禁印已核平；字符串 total 与缺页+超额阻断；勤策 50==50.00。"""
    # 1. 仅访销退单目录，待审核且审核时间为空 -> 分流到 raw，但签收单仍须未核平
    ret_only = tmp_path / "zp_ret_pending"
    ret_only.mkdir()
    (ret_only / "访销退单.csv").write_text(
        "单据编号,客户,状态,退货金额,审核时间\nRT-PEND-1,甲店,待审核,12.00,\n",
        encoding="utf-8",
    )
    zp_manifest = load_manifest(REPO_ROOT / "configs/connectors/zhoupu-erp/manifest.yaml")
    res_ret = load_zhoupu_package(ret_only, tenant_id="t-ret-pend", manifest=zp_manifest)
    assert res_ret.package is not None
    ib = res_ret.reconciliation_receipt["ingestion_breakdown"]
    gaps = res_ret.reconciliation_receipt["coverage_and_gaps"]
    assert ib["pending_return_headers"] == 1
    assert gaps["has_unattributed_pending_return"] is True
    md_ret = render_finance_signoff_markdown(
        {
            "connector_id": "zhoupu-erp",
            "tenant_id": "t-ret-pend",
            "dry_run": False,
            "contract_status": "passed",
            "reconciliation_receipt": {
                **res_ret.reconciliation_receipt,
                "db_reconciliation": {"batch_id": 1, "status": "reconciled", "reconciled": True},
            },
        }
    )
    assert "未核平" in md_ret
    assert "已核平" not in md_ret
    assert "待核（缺售后资料或存在待核退单）" in md_ret

    # 2. total 为字符串 "2" 且缺第 2 页、仍超额 4 条 -> 仍须超额阻断
    zp_str = tmp_path / "zp_str_excess"
    zp_str.mkdir()
    for pno, ids in ((1, (1, 2)), (3, (3, 4))):
        (zp_str / f"销售明细查询_第{pno}页.json").write_text(
            json.dumps(
                {
                    "current": str(pno),
                    "total": "2",
                    "records": [
                        {
                            "orderId": f"S-{idx}",
                            "goodsId": "0007",
                            "goodsName": "青茶",
                            "consumerName": "甲店",
                            "submitTime": "2026-10-10 09:00:00",
                            "financeSalesBaseQuantity": 1,
                            "baseSalesPrice": 10,
                            "financeSalesAmount": 10,
                            "lineNo": "1",
                        }
                        for idx in ids
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    res_str = load_zhoupu_package(zp_str, tenant_id="t-str-exc", manifest=zp_manifest)
    assert res_str.package is None
    assert res_str.reconciliation_receipt["coverage_and_gaps"]["excess_record_count"] == 2
    assert res_str.reconciliation_receipt["source_totals"]["integrity_status"] == "count_mismatch"

    # 3. 勤策 JSON 50 与 CSV 50.00 跨格式金额归一化不误报冲突
    qc_norm = tmp_path / "qc_norm"
    qc_norm.mkdir()
    (qc_norm / "直营订单_第1页.json").write_text(
        json.dumps(
            {
                "total": "1",
                "page": "1",
                "headers": ["订单号", "订单日期", "客户", "订货金额", "状态"],
                "rows": [["QC-50", "2026-10-10", "甲店", 50, "已确认"]],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (qc_norm / "直营订单.csv").write_text(
        "订单号,订单日期,客户,订货金额,状态\nQC-50,2026-10-10,甲店,50.00,已确认\n",
        encoding="utf-8",
    )
    qc_manifest = load_manifest(REPO_ROOT / "configs/connectors/qince-sfa/manifest.yaml")
    res_qc = load_qince_package(qc_norm, tenant_id="t-qc-norm", manifest=qc_manifest)
    assert res_qc.package is not None
    assert res_qc.reconciliation_receipt["coverage_and_gaps"]["page_count_reconciled"] == "ok"
    assert res_qc.reconciliation_receipt["ingestion_breakdown"]["cross_format_deduped_rows"] == 1
