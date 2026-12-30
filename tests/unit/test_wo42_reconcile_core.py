"""WO-42 单元测试：三厂商语义对照矩阵、官方控制数真比较、四态分页、跨格式去重与入口三态。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from shangmao.api.cockpit_queries import median_quadrant
from shangmao.api.cockpit_schemas import DisclosureOut
from shangmao.connectors.adapters import (
    evaluate_official_control_total,
    extract_page_info_from_files,
    load_tabular_with_meta,
    render_finance_signoff_markdown,
)
from shangmao.connectors.adapters.lakala import load_lakala_package
from shangmao.connectors.adapters.qince import load_qince_package
from shangmao.connectors.adapters.zhoupu import load_zhoupu_package
from shangmao.connectors.manifest import load_manifest
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import (
    ImportRejected,
    parse_cents,
    parse_qty,
    precheck_package,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _write_json(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ─────────────────────────────────────────────────────────────────────────────
# 1. 官方控制总数确定性比对 + 四态分页 + _parse_int_field 防御（42.2）
# ─────────────────────────────────────────────────────────────────────────────


def test_wo42_official_control_total_deterministic_comparison() -> None:
    # 未提供 -> unverified
    r_none = evaluate_official_control_total(None, computed_sales_yuan="100.00")
    assert r_none["status"] == "unverified"
    assert r_none["matched"] is None

    # 严格相等（容差 0.00） -> matched
    r_ok = evaluate_official_control_total("100.00", computed_sales_yuan="100.00")
    assert r_ok["status"] == "matched"
    assert r_ok["matched"] is True

    # 差 1 分 -> mismatch（绝不允许容差放行）
    r_1c = evaluate_official_control_total("100.01", computed_sales_yuan="100.00")
    assert r_1c["status"] == "mismatch"
    assert r_1c["matched"] is False
    assert r_1c["comparisons"][0]["diff_yuan"] == "-0.01"

    # 字典多指标比对：销售一致但退货差 1 分 -> mismatch
    r_dict_bad = evaluate_official_control_total(
        {"sales_amount_yuan": "100.00", "return_amount_yuan": "5.01"},
        computed_sales_yuan="100.00",
        computed_return_yuan="5.00",
    )
    assert r_dict_bad["status"] == "mismatch"
    assert r_dict_bad["matched"] is False

    # 无系统实算控制数却给了官方数（如拉卡拉 POS-only）-> mismatch（绝不标 verified）
    r_no_comp = evaluate_official_control_total("100.00", computed_sales_yuan=None)
    assert r_no_comp["status"] == "mismatch"
    assert r_no_comp["matched"] is False


def test_wo42_pagination_four_states_thousand_sep_and_unicode_safety(tmp_path: Path) -> None:
    # 1) 千分位 "1,000" 正常解析，不再被当未声明
    p_k = tmp_path / "k" / "销售明细查询_第1页.json"
    info_k = extract_page_info_from_files(
        [p_k],
        {p_k.name: {"current": "1", "total": "1,000", "records": [{"id": 1}, {"id": 2}]}},
    )
    assert info_k["reported_total_count"] == 1000
    assert info_k["page_count_reconciled"] == "missing"

    # 2) Unicode 上标数字 "²" 不抛 ValueError，显式披露 unavailable
    p_u = tmp_path / "u" / "销售明细查询_第1页.json"
    info_u = extract_page_info_from_files(
        [p_u],
        {p_u.name: {"current": "1", "total": "²", "records": [{"id": 1}]}},
    )
    assert info_u["page_count_reconciled"] == "unavailable"
    assert info_u["unparseable_pagination_fields"]

    # 3) CSV-only 配合 declared_total_count 校验 ok / missing / excess 三态
    c1 = tmp_path / "csv" / "品牌销售明细.csv"
    assert (
        extract_page_info_from_files([c1], tabular_record_count=3, declared_total_count="3")[
            "page_count_reconciled"
        ]
        == "ok"
    )
    assert (
        extract_page_info_from_files([c1], tabular_record_count=2, declared_total_count="3")[
            "page_count_reconciled"
        ]
        == "missing"
    )
    exc = extract_page_info_from_files([c1], tabular_record_count=4, declared_total_count="3")
    assert exc["page_count_reconciled"] == "excess"
    assert exc["excess_record_count"] == 1


# ─────────────────────────────────────────────────────────────────────────────
# 2. 三厂商语义对照矩阵（缺价/缺量、显式 0、官方控制数、CSV-only、损坏文件）
# ─────────────────────────────────────────────────────────────────────────────


def test_wo42_three_vendor_semantic_matrix_missing_vs_zero_and_control_total(
    tmp_path: Path,
) -> None:
    zp_m = load_manifest(REPO_ROOT / "configs/connectors/zhoupu-erp/manifest.yaml")
    lk_m = load_manifest(REPO_ROOT / "configs/connectors/lakala-yunzhanggui/manifest.yaml")
    qc_m = load_manifest(REPO_ROOT / "configs/connectors/qince-sfa/manifest.yaml")

    # A. 缺单价/数量 -> 三厂商一律 Fail-Closed 阻断，严禁默认补 0 / "0.00"
    zp_miss = tmp_path / "zp_miss"
    _write_json(
        zp_miss / "销售明细查询_第1页.json",
        {
            "current": 1,
            "total": 1,
            "records": [
                {
                    "orderId": "ZP-M1",
                    "goodsId": "SKU-1",
                    "goodsName": "清茶",
                    "consumerName": "甲店",
                    "submitTime": "2026-10-10 09:00:00",
                    "orderState": "财务确认",
                    "financeSalesBaseQuantity": 2,
                    "lineNo": "1",
                }
            ],
        },
    )
    res_zp_miss = load_zhoupu_package(zp_miss, tenant_id="t-zp-m", manifest=zp_m)
    assert res_zp_miss.package is None
    assert res_zp_miss.reconciliation_receipt["source_totals"]["control_sales_amount_yuan"] is None
    assert (
        res_zp_miss.reconciliation_receipt["ingestion_breakdown"]["missing_price_or_qty_rows"] == 1
    )

    lk_miss = tmp_path / "lk_miss"
    _write_json(
        lk_miss / "订单查询_第1页.json",
        {
            "page": 1,
            "total": 1,
            "orders": [
                {
                    "shopId": "S1",
                    "dataNumber": "LK-M1",
                    "creationTime": "2026-10-10 10:00:00",
                    "customerId": "C1",
                    "customerName": "甲店",
                    "salesOrderItems": [
                        {"id": "1", "skuCode": "SKU-1", "skuName": "清茶", "quantity": 2}
                    ],
                }
            ],
        },
    )
    res_lk_miss = load_lakala_package(lk_miss, tenant_id="t-lk-m", manifest=lk_m)
    assert res_lk_miss.package is None
    assert res_lk_miss.reconciliation_receipt["source_totals"]["control_sales_amount_yuan"] is None
    assert (
        res_lk_miss.reconciliation_receipt["ingestion_breakdown"]["missing_price_or_qty_rows"] == 1
    )

    qc_miss = tmp_path / "qc_miss"
    qc_miss.mkdir()
    (qc_miss / "直营订单.csv").write_text(
        "订单号,订单日期,客户,订货金额,状态\nQC-M1,2026-10-10,甲店,20.00,已确认\n",
        encoding="utf-8",
    )
    (qc_miss / "直营订单商品行.csv").write_text(
        "订单号,商品编码,交易数量,成交单价\nQC-M1,SKU-1,2,\n",
        encoding="utf-8",
    )
    res_qc_miss = load_qince_package(qc_miss, tenant_id="t-qc-m", manifest=qc_m)
    assert res_qc_miss.package is None
    assert res_qc_miss.reconciliation_receipt["source_totals"]["control_sales_amount_yuan"] is None
    assert (
        res_qc_miss.reconciliation_receipt["ingestion_breakdown"]["missing_price_or_qty_rows"] == 1
    )

    # B. 显式 0 保留（含舟谱 "0" 防除零 & 拉卡拉交接单 0 件防静默丢弃）
    zp_zero = tmp_path / "zp_zero"
    zp_zero.mkdir()
    (zp_zero / "品牌销售明细.csv").write_text(
        "商品,商品编码,客户,结算数量,结算价,结算金额,退货数量,订单编号,lineNo,订单时间\n"
        "赠饮,SKU-Z,甲店,0,0.00,0,0,ZP-Z1,1,2026-10-10 09:00:00\n",
        encoding="utf-8",
    )
    res_zp_zero = load_zhoupu_package(zp_zero, tenant_id="t-zp-z", manifest=zp_m)
    assert res_zp_zero.package is not None
    assert res_zp_zero.package.tables["sales_order_lines"][0]["trade_qty"] == "0"
    assert res_zp_zero.package.tables["sales_order_lines"][0]["trade_unit_price"] == "0.00"

    # 舟谱 "0" 结算数量且缺结算价：绝不抛 ZeroDivisionError，按缺单价 Fail-Closed 阻断
    zp_div0 = tmp_path / "zp_div0"
    zp_div0.mkdir()
    (zp_div0 / "品牌销售明细.csv").write_text(
        "商品,商品编码,客户,结算数量,结算金额,订单编号,lineNo,订单时间\n"
        "赠饮,SKU-Z,甲店,0,0,ZP-D0,1,2026-10-10 09:00:00\n",
        encoding="utf-8",
    )
    res_zp_div0 = load_zhoupu_package(zp_div0, tenant_id="t-zp-d0", manifest=zp_m)
    assert res_zp_div0.package is None
    assert res_zp_div0.pre_errors

    lk_zero = tmp_path / "lk_zero"
    _write_json(
        lk_zero / "订单查询_第1页.json",
        {
            "page": 1,
            "total": 1,
            "orders": [
                {
                    "shopId": "S1",
                    "dataNumber": "LK-Z1",
                    "creationTime": "2026-10-10 10:00:00",
                    "customerId": "C1",
                    "customerName": "甲店",
                    "actualTotalPrice": 0,
                    "salesOrderItems": [
                        {
                            "id": "z1",
                            "skuCode": "SKU-Z",
                            "skuName": "清茶",
                            "quantity": 0,
                            "actualUnitPrice": 0,
                        }
                    ],
                }
            ],
        },
    )
    (lk_zero / "仓库另附_交接单.csv").write_text(
        "交接单号,来源订单号,来源行标识,货号,实发件数,出库日期,仓库名称\n"
        "JH-Z1,LK-Z1,z1,SKU-Z,0,2026-10-10,主仓\n",
        encoding="utf-8",
    )
    res_lk_zero = load_lakala_package(lk_zero, tenant_id="t-lk-z", manifest=lk_m)
    assert res_lk_zero.package is not None
    assert len(res_lk_zero.package.tables["delivery_lines"]) == 1
    assert res_lk_zero.package.tables["delivery_lines"][0]["base_qty"] == "0"

    qc_zero = tmp_path / "qc_zero"
    qc_zero.mkdir()
    (qc_zero / "直营订单.csv").write_text(
        "订单号,订单日期,客户,订货金额,状态\nQC-Z1,2026-10-10,甲店,0.00,已确认\n",
        encoding="utf-8",
    )
    (qc_zero / "直营订单商品行.csv").write_text(
        "订单号,商品编码,交易数量,成交单价\nQC-Z1,SKU-Z,0,0.00\n",
        encoding="utf-8",
    )
    res_qc_zero = load_qince_package(qc_zero, tenant_id="t-qc-z", manifest=qc_m)
    assert res_qc_zero.package is not None
    assert res_qc_zero.package.tables["sales_order_lines"][0]["trade_qty"] == "0"
    assert res_qc_zero.package.tables["sales_order_lines"][0]["trade_unit_price"] == "0.00"

    # C. 官方控制数差 1 分 -> 三厂商全部阻断；完全相等 -> verified
    _write_json(
        zp_zero / "_source_status.json", {"authorized": True, "official_control_total": "0.01"}
    )
    assert load_zhoupu_package(zp_zero, tenant_id="t-zp-bad", manifest=zp_m).package is None
    _write_json(
        zp_zero / "_source_status.json", {"authorized": True, "official_control_total": "0.00"}
    )
    zp_ver = load_zhoupu_package(zp_zero, tenant_id="t-zp-ok", manifest=zp_m)
    assert zp_ver.package is not None
    assert zp_ver.reconciliation_receipt["source_totals"]["integrity_status"] == "verified"

    _write_json(
        lk_zero / "_source_status.json", {"authorized": True, "official_control_total": "0.01"}
    )
    assert load_lakala_package(lk_zero, tenant_id="t-lk-bad", manifest=lk_m).package is None
    _write_json(
        lk_zero / "_source_status.json", {"authorized": True, "official_control_total": "0.00"}
    )
    lk_ver = load_lakala_package(lk_zero, tenant_id="t-lk-ok", manifest=lk_m)
    assert lk_ver.package is not None
    assert lk_ver.reconciliation_receipt["source_totals"]["integrity_status"] == "verified"

    # 勤策同时验证 expected_dates 缺日计算 + CSV-only 声明总条数校验
    _write_json(
        qc_zero / "_source_status.json",
        {
            "authorized": True,
            "official_control_total": "0.00",
            "declared_total_count": 2,
            "expected_dates": ["2026-10-10", "2026-10-11"],
        },
    )
    qc_gap = load_qince_package(qc_zero, tenant_id="t-qc-gap", manifest=qc_m)
    assert qc_gap.package is not None
    assert qc_gap.reconciliation_receipt["coverage_and_gaps"]["missing_dates_in_period"] == [
        "2026-10-11"
    ]
    assert qc_gap.reconciliation_receipt["coverage_and_gaps"]["page_count_reconciled"] == "missing"
    assert (
        qc_gap.reconciliation_receipt["source_totals"]["integrity_status"] == "incomplete_coverage"
    )

    # 拉卡拉 POS-only 附官方控制数绝不能标 verified
    lk_pos = tmp_path / "lk_pos"
    lk_pos.mkdir()
    (lk_pos / "商品列表.csv").write_text("商品名,条码,总库存\n清茶,0001,10\n", encoding="utf-8")
    _write_json(
        lk_pos / "_source_status.json", {"authorized": True, "official_control_total": "10.00"}
    )
    res_pos = load_lakala_package(lk_pos, tenant_id="t-lk-pos", manifest=lk_m)
    assert res_pos.package is None
    assert (
        res_pos.reconciliation_receipt["source_totals"]["integrity_status"]
        == "control_total_mismatch"
    )


# ─────────────────────────────────────────────────────────────────────────────
# 3. 舟谱跨格式行键/歧义组业务化 + 独立退单去重与行内退货重叠防线（42.4）
# ─────────────────────────────────────────────────────────────────────────────


def test_wo42_zhoupu_cross_format_key_and_ambiguity_propagation(tmp_path: Path) -> None:
    zp_m = load_manifest(REPO_ROOT / "configs/connectors/zhoupu-erp/manifest.yaml")

    # 1) JSON 带 lineNo 而同源 CSV 不带 lineNo/结算单号 -> 跨格式去重，绝不双计
    d1 = tmp_path / "mix_keyed_unkeyed"
    _write_json(
        d1 / "销售明细查询_第1页.json",
        {
            "current": 1,
            "total": 1,
            "records": [
                {
                    "orderId": "ZP-10",
                    "goodsId": "SKU-1",
                    "goodsName": "青茶",
                    "consumerName": "甲店",
                    "submitTime": "2026-10-10 09:00:00",
                    "financeSalesBaseQuantity": 3,
                    "baseSalesPrice": 10,
                    "financeSalesAmount": 30,
                    "financeReturnBaseQuantity": 0,
                    "financeReturnAmount": 0,
                    "lineNo": "L-1",
                }
            ],
        },
    )
    (d1 / "品牌销售明细.csv").write_text(
        "商品,商品编码,客户,结算数量,结算价,结算金额,退货数量,订单编号,订单时间\n"
        "青茶,SKU-1,甲店,3,10,30,,ZP-10,2026-10-10 09:00:00\n",
        encoding="utf-8",
    )
    r1 = load_zhoupu_package(d1, tenant_id="t-zp-1", manifest=zp_m)
    assert r1.package is not None
    assert len(r1.package.tables["sales_order_lines"]) == 1
    assert r1.reconciliation_receipt["source_totals"]["control_sales_amount_yuan"] == "30.00"
    assert r1.reconciliation_receipt["ingestion_breakdown"]["cross_format_deduped_rows"] == 1

    # 2) JSON 有 2 条无行号歧义行 + CSV 有 1 条无行号同单同品行 -> 歧义跨格式整组传播，全部待核
    d2 = tmp_path / "amb_propagate"
    _write_json(
        d2 / "销售明细查询_第1页.json",
        {
            "current": 1,
            "records": [
                {
                    "orderId": "ZP-20",
                    "goodsId": "SKU-1",
                    "goodsName": "青茶",
                    "consumerName": "甲店",
                    "submitTime": "2026-10-10 09:00:00",
                    "financeSalesBaseQuantity": 2,
                    "baseSalesPrice": 10,
                    "financeSalesAmount": 20,
                },
                {
                    "orderId": "ZP-20",
                    "goodsId": "SKU-1",
                    "goodsName": "青茶",
                    "consumerName": "甲店",
                    "submitTime": "2026-10-10 09:00:00",
                    "financeSalesBaseQuantity": 3,
                    "baseSalesPrice": 10,
                    "financeSalesAmount": 30,
                },
            ],
        },
    )
    (d2 / "品牌销售明细.csv").write_text(
        "商品,商品编码,客户,结算数量,结算价,结算金额,订单编号,订单时间\n"
        "青茶,SKU-1,甲店,2,10,20,ZP-20,2026-10-10 09:00:00\n",
        encoding="utf-8",
    )
    r2 = load_zhoupu_package(d2, tenant_id="t-zp-2", manifest=zp_m)
    assert r2.package is not None
    assert "sales_order_lines" not in r2.package.tables
    assert r2.reconciliation_receipt["ingestion_breakdown"]["ambiguous_pending_rows"] == 3


def test_wo42_zhoupu_standalone_return_dedup_conflict_and_inline_overlap(tmp_path: Path) -> None:
    zp_m = load_manifest(REPO_ROOT / "configs/connectors/zhoupu-erp/manifest.yaml")

    # 1) 独立退单跨 JSON+CSV 重复但内容一致 -> 仅计 1 次控制额
    d_dup = tmp_path / "ret_dup"
    _write_json(
        d_dup / "访销退单_第1页.json",
        {
            "records": [
                {
                    "单据编号": "RT-100",
                    "客户": "甲店",
                    "状态": "已结款",
                    "已结款": "12.00",
                    "未结款": "0",
                    "审核时间": "2026-10-10 15:00:00",
                }
            ]
        },
    )
    (d_dup / "访销退单.csv").write_text(
        "单据编号,客户,状态,已结款,未结款,审核时间\n"
        "RT-100,甲店,已结款,12.00,0,2026-10-10 15:00:00\n",
        encoding="utf-8",
    )
    r_dup = load_zhoupu_package(d_dup, tenant_id="t-rt-dup", manifest=zp_m)
    assert r_dup.package is not None
    assert r_dup.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] == "12.00"
    assert (
        r_dup.reconciliation_receipt["ingestion_breakdown"]["standalone_return_deduped_rows"] == 1
    )

    # 2) 独立退单同单号金额冲突 -> Fail-Closed 阻断
    (d_dup / "访销退单.csv").write_text(
        "单据编号,客户,状态,已结款,未结款,审核时间\n"
        "RT-100,甲店,已结款,15.00,0,2026-10-10 15:00:00\n",
        encoding="utf-8",
    )
    r_conf = load_zhoupu_package(d_dup, tenant_id="t-rt-conf", manifest=zp_m)
    assert r_conf.package is None
    assert any("冲突" in e for e in r_conf.pre_errors)

    # 3) 行内退货 + 独立退单关联同一原订单号：金额一致去重不双计，金额冲突阻断
    d_ov = tmp_path / "ret_overlap"
    _write_json(
        d_ov / "销售明细查询_第1页.json",
        {
            "current": 1,
            "total": 1,
            "records": [
                {
                    "orderId": "ZP-50",
                    "goodsId": "SKU-1",
                    "goodsName": "青茶",
                    "consumerName": "甲店",
                    "submitTime": "2026-10-10 09:00:00",
                    "financeSalesBaseQuantity": 2,
                    "baseSalesPrice": 10,
                    "financeSalesAmount": 20,
                    "financeReturnBaseQuantity": 1,
                    "financeReturnAmount": 5,
                    "lineNo": "1",
                }
            ],
        },
    )
    (d_ov / "访销退单.csv").write_text(
        "单据编号,原订单号,客户,状态,已结款,未结款,审核时间\n"
        "RT-50,ZP-50,甲店,已结款,5.00,0,2026-10-10 15:00:00\n",
        encoding="utf-8",
    )
    r_ov_ok = load_zhoupu_package(d_ov, tenant_id="t-rt-ov", manifest=zp_m)
    assert r_ov_ok.package is not None
    assert r_ov_ok.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] == "5.00"
    assert (
        r_ov_ok.reconciliation_receipt["ingestion_breakdown"][
            "inline_standalone_return_deduped_rows"
        ]
        == 1
    )

    (d_ov / "访销退单.csv").write_text(
        "单据编号,原订单号,客户,状态,已结款,未结款,审核时间\n"
        "RT-50,ZP-50,甲店,已结款,8.00,0,2026-10-10 15:00:00\n",
        encoding="utf-8",
    )
    r_ov_bad = load_zhoupu_package(d_ov, tenant_id="t-rt-ov-bad", manifest=zp_m)
    assert r_ov_bad.package is None
    assert any("冲突" in e for e in r_ov_bad.pre_errors)


# ─────────────────────────────────────────────────────────────────────────────
# 4. 损坏文件结构化阻断 + 通用映射重复行防线 + 三态工具单测（42.3 / 42.4 / 42.5）
# ─────────────────────────────────────────────────────────────────────────────


def test_wo42_corrupt_files_and_generic_duplicate_lines_and_three_state_helpers(
    tmp_path: Path,
) -> None:
    zp_m = load_manifest(REPO_ROOT / "configs/connectors/zhoupu-erp/manifest.yaml")
    bad_json_dir = tmp_path / "bad_json"
    bad_json_dir.mkdir()
    (bad_json_dir / "销售明细查询_第1页.json").write_text("{broken json", encoding="utf-8")
    r_bad_j = load_zhoupu_package(bad_json_dir, tenant_id="t-bad-j", manifest=zp_m)
    assert r_bad_j.package is None
    assert r_bad_j.pre_errors

    bad_xlsx = tmp_path / "broken.xlsx"
    bad_xlsx.write_bytes(b"not a valid zip xlsx payload")
    tab_res = load_tabular_with_meta(bad_xlsx, expected_header_sets=[("订单号", "客户")])
    assert tab_res.status == "error"
    assert tab_res.blocking_error

    # ING-19：parse_cents 与 parse_qty 均拒绝百分号 format（禁 '50%' 变 0.500）
    with pytest.raises(ImportRejected):
        parse_cents("10%", "trade_unit_price")
    with pytest.raises(ImportRejected):
        parse_qty("50%", "trade_qty")

    # 通用映射路线重复显式 (doc_no, line_no) 与无行号完全重复行均被 precheck_package 拦截
    pkg_dup_key = StandardPackage(
        tenant_id="t-dup",
        batch_hash="h-dup-key",
        data_cutoff_at="2026-10-10T10:00:00Z",
        exporter_name="generic-l1-erp",
        tables={
            "sales_order_lines": [
                {
                    "doc_no": "SO-1",
                    "line_no": "1",
                    "sku": "S1",
                    "trade_unit": "件",
                    "trade_qty": "1",
                    "trade_unit_price": "10.00",
                    "base_unit": "件",
                    "base_qty": "1",
                },
                {
                    "doc_no": "SO-1",
                    "line_no": "1",
                    "sku": "S1",
                    "trade_unit": "件",
                    "trade_qty": "2",
                    "trade_unit_price": "10.00",
                    "base_unit": "件",
                    "base_qty": "2",
                },
            ]
        },
    )
    with pytest.raises(ImportRejected, match="重复显式行号"):
        precheck_package(pkg_dup_key)

    pkg_dup_unkeyed = StandardPackage(
        tenant_id="t-dup",
        batch_hash="h-dup-unkeyed",
        data_cutoff_at="2026-10-10T10:00:00Z",
        exporter_name="generic-l1-erp",
        tables={
            "sales_order_lines": [
                {
                    "doc_no": "SO-1",
                    "sku": "S1",
                    "trade_unit": "件",
                    "trade_qty": "1",
                    "trade_unit_price": "10.00",
                    "base_unit": "件",
                    "base_qty": "1",
                },
                {
                    "doc_no": "SO-1",
                    "sku": "S1",
                    "trade_unit": "件",
                    "trade_qty": "1",
                    "trade_unit_price": "10.00",
                    "base_unit": "件",
                    "base_qty": "1",
                },
            ]
        },
    )
    with pytest.raises(ImportRejected, match="无显式行号的完全重复行"):
        precheck_package(pkg_dup_unkeyed)

    # median_quadrant 缺失坐标不按 0 参与中位数计算
    q_items, xm, ym = median_quadrant(
        [
            {"name": "A", "x": 100, "y": 10},
            {"name": "B", "x": 200, "y": 20},
            {"name": "C", "x": None, "y": 5},
        ],
        "x",
        "y",
    )
    assert xm == 150.0
    assert ym == 15.0
    assert {i["name"]: i["quadrant"] for i in q_items}["C"] == "待核"

    # DisclosureOut：管理岗保留 None，销售岗隐去敏感键
    d_staff = DisclosureOut(
        cutoff_at="2026-10-10",
        caliber_note="test",
        quarantine_pending_rows=2,
        quarantine_pending_amount_cents=None,
    )
    staff_dump = d_staff.model_dump()
    assert "quarantine_pending_amount_cents" in staff_dump
    assert staff_dump["quarantine_pending_amount_cents"] is None

    d_sales = DisclosureOut(
        cutoff_at="2026-10-10",
        caliber_note="test",
        quarantine_pending_rows=None,
        quarantine_pending_amount_cents=None,
    )
    d_sales._hide_quarantine = True
    sales_dump = d_sales.model_dump()
    assert "quarantine_pending_rows" not in sales_dump
    assert "quarantine_pending_amount_cents" not in sales_dump

    # integrity_unverified 签收单明确标注来源完整性未证实（不得印普通“已核平（零差额...）”）
    md_unv = render_finance_signoff_markdown(
        {
            "connector_id": "generic-l1-erp",
            "tenant_id": "t-unv",
            "dry_run": False,
            "contract_status": "passed",
            "reconciliation_receipt": {
                "source_totals": {
                    "integrity_status": "integrity_unverified",
                    "control_sales_amount_yuan": "100.00",
                    "control_return_amount_yuan": "0.00",
                },
                "db_reconciliation": {
                    "batch_id": 1,
                    "status": "rows_reconciled_source_unverified",
                    "row_count_reconciled": True,
                    "reconciled": False,
                    "variance_rows": 0,
                    "pending_quarantined_rows": 0,
                },
            },
        }
    )
    assert "行数已核平（来源完整性未证实" in md_unv
    assert "可供财务签收" not in md_unv


def test_wo42_audit_p1_fixes_integrity_mixed_pagination_and_adapters(tmp_path: Path) -> None:
    """独立终审 P1 回归：旧版无 official_control_check 不得核平、混合 JSON+CSV 超额阻断、
    舟谱异构行键/同文件结算单号歧义/无关联独立退单降级、拉卡拉显式0退款不改写、勤策跨单位缺基础量阻断与高精度单价保留。
    """
    from shangmao.connectors.adapters import is_source_integrity_ok
    from shangmao.connectors.runner import _compute_mapped_control_yuan, run_file_import_connector
    from shangmao.ingest.standard_package import StandardPackage
    from shangmao.ingest.tabular_importer import precheck_package

    # 1) 旧版仅带 official_control_total 却无 official_control_check 的 verified 回执
    #    必须判为 source_unverified
    legacy_receipt = {
        "source_totals": {
            "integrity_status": "verified",
            "official_control_total": "100.00",
        },
        "coverage_and_gaps": {"page_count_reconciled": "ok"},
        "ingestion_breakdown": {},
    }
    ok, reason = is_source_integrity_ok(legacy_receipt)
    assert ok is False
    assert reason == "source_unverified"

    # 2) JSON+CSV 混合包下 CSV 含额外记录时必须计入 actual_record_count 并触发 excess 阻断
    zp_m = load_manifest(REPO_ROOT / "configs/connectors/zhoupu-erp/manifest.yaml")
    d_mix_ex = tmp_path / "zp_mix_excess"
    _write_json(
        d_mix_ex / "销售明细查询_第1页.json",
        {
            "current": 1,
            "total": 1,
            "records": [
                {
                    "orderId": "ZP-M1",
                    "goodsId": "SKU-1",
                    "goodsName": "青茶",
                    "consumerName": "甲店",
                    "submitTime": "2026-10-10 09:00:00",
                    "financeSalesBaseQuantity": 2,
                    "baseSalesPrice": 10,
                    "financeSalesAmount": 20,
                    "lineNo": "1",
                }
            ],
        },
    )
    (d_mix_ex / "品牌销售明细.csv").write_text(
        "商品,商品编码,客户,结算数量,结算价,结算金额,订单编号,lineNo,订单时间\n"
        "青茶,SKU-1,甲店,2,10,20,ZP-M1,1,2026-10-10 09:00:00\n"
        "青茶,SKU-2,甲店,1,15,15,ZP-M2,1,2026-10-10 09:00:00\n",
        encoding="utf-8",
    )
    r_mix_ex = load_zhoupu_package(d_mix_ex, tenant_id="t-mix-ex", manifest=zp_m)
    assert r_mix_ex.package is None
    assert r_mix_ex.reconciliation_receipt["coverage_and_gaps"]["page_count_reconciled"] == "excess"

    # 3) 舟谱异构行键跨格式（JSON lineNo vs CSV 结算单号）：同内容去重不双计，异内容整组歧义不双计
    d_het = tmp_path / "zp_het"
    _write_json(
        d_het / "销售明细查询_第1页.json",
        {
            "current": 1,
            "total": 1,
            "records": [
                {
                    "orderId": "ZP-H1",
                    "goodsId": "SKU-1",
                    "goodsName": "青茶",
                    "consumerName": "甲店",
                    "submitTime": "2026-10-10 09:00:00",
                    "financeSalesBaseQuantity": 2,
                    "baseSalesPrice": 10,
                    "financeSalesAmount": 20,
                    "lineNo": "1",
                }
            ],
        },
    )
    (d_het / "品牌销售明细.csv").write_text(
        "商品,商品编码,客户,结算数量,结算价,结算金额,订单编号,结算单号,订单时间\n"
        "青茶,SKU-1,甲店,2,10,20,ZP-H1,JS001,2026-10-10 09:00:00\n",
        encoding="utf-8",
    )
    r_het = load_zhoupu_package(d_het, tenant_id="t-het", manifest=zp_m)
    assert r_het.package is not None
    assert len(r_het.package.tables["sales_order_lines"]) == 1
    assert r_het.reconciliation_receipt["source_totals"]["control_sales_amount_yuan"] == "20.00"
    assert r_het.reconciliation_receipt["ingestion_breakdown"]["cross_format_deduped_rows"] == 1

    # 3b) 舟谱同属 line 类异构行键：JSON lineNo=3 vs CSV 结算单号=S1+lineNo=3，
    #     以及 JSON id vs CSV lineNo 跨格式去重不双计
    d_het_line = tmp_path / "zp_het_line"
    _write_json(
        d_het_line / "销售明细查询_第1页.json",
        {
            "current": 1,
            "total": 2,
            "records": [
                {
                    "orderId": "ZP-HL1",
                    "goodsId": "SKU-1",
                    "goodsName": "青茶",
                    "consumerName": "甲店",
                    "submitTime": "2026-10-10 09:00:00",
                    "financeSalesBaseQuantity": 2,
                    "baseSalesPrice": 10,
                    "financeSalesAmount": 20,
                    "lineNo": "3",
                },
                {
                    "orderId": "ZP-HL2",
                    "goodsId": "SKU-2",
                    "goodsName": "红茶",
                    "consumerName": "甲店",
                    "submitTime": "2026-10-10 09:00:00",
                    "financeSalesBaseQuantity": 1,
                    "baseSalesPrice": 15,
                    "financeSalesAmount": 15,
                    "id": "API-9901",
                },
            ],
        },
    )
    (d_het_line / "品牌销售明细.csv").write_text(
        "商品,商品编码,客户,结算数量,结算价,结算金额,订单编号,结算单号,lineNo,订单时间\n"
        "青茶,SKU-1,甲店,2,10,20,ZP-HL1,S1,3,2026-10-10 09:00:00\n"
        "红茶,SKU-2,甲店,1,15,15,ZP-HL2,,1,2026-10-10 09:00:00\n",
        encoding="utf-8",
    )
    r_hl = load_zhoupu_package(d_het_line, tenant_id="t-hl", manifest=zp_m)
    assert r_hl.package is not None
    assert len(r_hl.package.tables["sales_order_lines"]) == 2
    assert r_hl.reconciliation_receipt["source_totals"]["control_sales_amount_yuan"] == "35.00"
    assert r_hl.reconciliation_receipt["ingestion_breakdown"]["cross_format_deduped_rows"] == 2
    assert r_hl.reconciliation_receipt["coverage_and_gaps"]["page_count_reconciled"] == "ok"

    # 4) 舟谱单 CSV 内同结算单号重复行不得静默去重，必须整组转待核
    d_same_settle = tmp_path / "zp_same_settle"
    d_same_settle.mkdir()
    (d_same_settle / "品牌销售明细.csv").write_text(
        "商品,商品编码,客户,结算数量,结算价,结算金额,订单编号,结算单号,订单时间\n"
        "青茶,SKU-1,甲店,2,10,20,ZP-S1,JS001,2026-10-10 09:00:00\n"
        "青茶,SKU-1,甲店,2,10,20,ZP-S1,JS001,2026-10-10 09:00:00\n",
        encoding="utf-8",
    )
    r_ss = load_zhoupu_package(d_same_settle, tenant_id="t-ss", manifest=zp_m)
    assert r_ss.package is not None
    assert len(r_ss.package.tables.get("sales_order_lines", [])) == 0
    assert r_ss.reconciliation_receipt["ingestion_breakdown"]["ambiguous_pending_rows"] == 2

    # 5) 舟谱同包存在行内退货时，无关联原订单号的独立退单 Fail-Closed 降级为 pending（不双计退货）
    d_unlinked = tmp_path / "zp_unlinked_ret"
    _write_json(
        d_unlinked / "销售明细查询_第1页.json",
        {
            "current": 1,
            "total": 1,
            "records": [
                {
                    "orderId": "ZP-U1",
                    "goodsId": "SKU-1",
                    "goodsName": "青茶",
                    "consumerName": "甲店",
                    "submitTime": "2026-10-10 09:00:00",
                    "financeSalesBaseQuantity": 2,
                    "baseSalesPrice": 10,
                    "financeSalesAmount": 20,
                    "financeReturnBaseQuantity": 1,
                    "financeReturnAmount": 10,
                    "lineNo": "1",
                }
            ],
        },
    )
    (d_unlinked / "访销退单.csv").write_text(
        "单据编号,客户,状态,已结款,未结款,审核时间\n"
        "TH-UNLINKED,甲店,已结款,10.00,0,2026-10-10 15:00:00\n",
        encoding="utf-8",
    )
    r_ul = load_zhoupu_package(d_unlinked, tenant_id="t-ul", manifest=zp_m)
    assert r_ul.package is not None
    assert r_ul.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] is None
    ret_by_doc = {r["doc_no"]: r for r in r_ul.package.tables.get("returns", [])}
    assert ret_by_doc["RET-ZP-U1"]["return_status"] == "confirmed"
    assert ret_by_doc["TH-UNLINKED"]["return_status"] == "pending"
    assert r_ul.reconciliation_receipt["ingestion_breakdown"]["unlinked_standalone_returns"] == 1
    assert r_ul.reconciliation_receipt["ingestion_breakdown"]["pending_return_headers"] == 1

    # 6) 拉卡拉 refundedQuantity=2, refundAmount=0（换货不退款）保持 0.00，不改写；
    #    缺失 refundAmount 必阻断
    lk_m = load_manifest(REPO_ROOT / "configs/connectors/lakala-yunzhanggui/manifest.yaml")
    d_lk0 = tmp_path / "lk_ref_zero"
    _write_json(
        d_lk0 / "订单查询_第1页.json",
        {
            "total": 1,
            "orders": [
                {
                    "dataNumber": "LK-EX0",
                    "creationTime": "2026-10-10 10:00:00",
                    "customerName": "甲店",
                    "actualTotalPrice": 2000,
                    "salesOrderItems": [
                        {
                            "id": "i1",
                            "skuCode": "SKU-1",
                            "skuName": "青茶",
                            "salesUnit": "箱",
                            "quantity": 2,
                            "actualUnitPrice": 1000,
                            "refundedQuantity": 2,
                            "refundAmount": 0,
                        }
                    ],
                }
            ],
        },
    )
    r_lk0 = load_lakala_package(d_lk0, tenant_id="t-lk0", manifest=lk_m)
    assert r_lk0.package is not None
    assert r_lk0.reconciliation_receipt["source_totals"]["control_refund_amount_yuan"] == "0.00"

    d_lk_miss = tmp_path / "lk_ref_miss"
    _write_json(
        d_lk_miss / "订单查询_第1页.json",
        {
            "total": 1,
            "orders": [
                {
                    "dataNumber": "LK-EXM",
                    "creationTime": "2026-10-10 10:00:00",
                    "customerName": "甲店",
                    "actualTotalPrice": 2000,
                    "salesOrderItems": [
                        {
                            "id": "i1",
                            "skuCode": "SKU-1",
                            "skuName": "青茶",
                            "salesUnit": "箱",
                            "quantity": 2,
                            "actualUnitPrice": 1000,
                            "refundedQuantity": 2,
                        }
                    ],
                }
            ],
        },
    )
    r_lkm = load_lakala_package(d_lk_miss, tenant_id="t-lkm", manifest=lk_m)
    assert r_lkm.package is None
    assert any("退款" in e for e in r_lkm.pre_errors)

    # 7) 勤策交易单位!=基础单位且缺基础数量必须阻断；4位小数单价保留源精度且控制额逐行舍入一致
    qc_m = load_manifest(REPO_ROOT / "configs/connectors/qince-sfa/manifest.yaml")
    d_qc_u = tmp_path / "qc_unit_miss"
    d_qc_u.mkdir()
    (d_qc_u / "直营订单.csv").write_text(
        "订单号,订单日期,客户,订货金额,状态\nQC-U1,2026-10-10,甲店,100.00,已确认\n",
        encoding="utf-8",
    )
    (d_qc_u / "直营订单商品行.csv").write_text(
        "订单号,行号,商品编码,商品名称,交易单位,基础单位,交易数量,基础数量,成交单价\n"
        "QC-U1,1,SKU-1,青茶,箱,瓶,10,,10.00\n",
        encoding="utf-8",
    )
    r_qcu = load_qince_package(d_qc_u, tenant_id="t-qcu", manifest=qc_m)
    assert r_qcu.package is None
    assert any("缺" in e for e in r_qcu.pre_errors)

    d_qc_p4 = tmp_path / "qc_p4"
    d_qc_p4.mkdir()
    (d_qc_p4 / "直营订单.csv").write_text(
        "订单号,订单日期,客户,订货金额,状态\nQC-P4,2026-10-10,甲店,59.00,已确认\n",
        encoding="utf-8",
    )
    (d_qc_p4 / "直营订单商品行.csv").write_text(
        "订单号,行号,商品编码,商品名称,交易单位,基础单位,交易数量,基础数量,成交单价\n"
        "QC-P4,1,SKU-1,青茶,瓶,瓶,24,24,2.4583\n",
        encoding="utf-8",
    )
    r_qcp4 = load_qince_package(d_qc_p4, tenant_id="t-qcp4", manifest=qc_m)
    assert r_qcp4.package is not None
    assert r_qcp4.package.tables["sales_order_lines"][0]["trade_unit_price"] == "2.4583"
    assert r_qcp4.reconciliation_receipt["source_totals"]["control_sales_amount_yuan"] == "59.00"

    # 7b) 勤策多单位导出（箱/瓶）且给出基础数量时，ordered_base_qty 取基础数量(240)
    #     而非交易单位订货数量(10)
    d_qc_mu = tmp_path / "qc_multi_unit"
    d_qc_mu.mkdir()
    (d_qc_mu / "直营订单.csv").write_text(
        "订单号,订单日期,客户,订货金额,状态\nQC-MU1,2026-10-10,甲店,100.00,已确认\n",
        encoding="utf-8",
    )
    (d_qc_mu / "直营订单商品行.csv").write_text(
        "订单号,行号,商品编码,商品名称,交易单位,基础单位,订货数量,基础数量,成交单价\n"
        "QC-MU1,1,SKU-1,青茶,箱,瓶,10,240,10.00\n",
        encoding="utf-8",
    )
    r_qcmu = load_qince_package(d_qc_mu, tenant_id="t-qcmu", manifest=qc_m)
    assert r_qcmu.package is not None
    assert r_qcmu.package.tables["sales_order_lines"][0]["trade_qty"] == "10"
    assert r_qcmu.package.tables["sales_order_lines"][0]["base_qty"] == "240"
    assert r_qcmu.package.tables["sales_order_lines"][0]["ordered_base_qty"] == "240"

    # 8) 通用映射控制额三态（is_free_gift="false" 不跳过，缺值返 None；
    #    有退单头无退货行返 None 非 0.00）
    assert (
        _compute_mapped_control_yuan(
            [{"trade_qty": "2", "trade_unit_price": "10.00", "is_free_gift": "false"}]
        )
        == "20.00"
    )
    assert _compute_mapped_control_yuan([{"trade_qty": "2", "trade_unit_price": None}]) is None
    d_hdr_ret = tmp_path / "mapped_hdr_ret"
    d_hdr_ret.mkdir()
    (d_hdr_ret / "customers.csv").write_text(
        "客户编码,名称,客户类型\nC1,甲店,terminal\n", encoding="utf-8"
    )
    (d_hdr_ret / "products.csv").write_text(
        "商品编码,名称,品类\nP1,青茶,饮品\n", encoding="utf-8"
    )
    (d_hdr_ret / "warehouses.csv").write_text("名称,仓库类型\n主仓,main\n", encoding="utf-8")
    (d_hdr_ret / "sales_orders.csv").write_text(
        "单据号,业务日期,客户名称,线路\nSO-1,2026-10-10,甲店,东区\n", encoding="utf-8"
    )
    (d_hdr_ret / "sales_order_lines.csv").write_text(
        "单据号,行号,商品编码,交易单位,交易数量,成交单价,基础单位,基础数量\n"
        "SO-1,1,P1,箱,1,10.00,箱,1\n",
        encoding="utf-8",
    )
    (d_hdr_ret / "returns.csv").write_text(
        "单据号,业务日期,客户名称\nRT-1,2026-10-10,甲店\n", encoding="utf-8"
    )
    m_gen = REPO_ROOT / "configs/connectors/generic-l1-erp/manifest.yaml"
    r_m = run_file_import_connector(m_gen, source_dir=d_hdr_ret, tenant_id="t-mhr", dry_run=True)
    assert (
        r_m.report.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] is None
    )

    # 9) precheck_package 对无行号 purchase_order_lines 安全指纹判定，无 KeyError 且可拦完全重复行
    po_pkg = StandardPackage(
        tenant_id="t-po",
        batch_hash="h-po",
        data_cutoff_at="2026-10-10T00:00:00+08:00",
        exporter_name="test",
        tables={
            "purchase_orders": [
                {"doc_no": "PO-1", "business_date": "2026-10-10", "supplier_name": "厂商甲"}
            ],
            "purchase_order_lines": [
                {
                    "doc_no": "PO-1",
                    "sku": "SKU-1",
                    "trade_unit": "箱",
                    "trade_qty": "5",
                    "trade_unit_price": "10.00",
                    "base_unit": "箱",
                    "base_qty": "5",
                },
                {
                    "doc_no": "PO-1",
                    "sku": "SKU-2",
                    "trade_unit": "箱",
                    "trade_qty": "3",
                    "trade_unit_price": "12.00",
                    "base_unit": "箱",
                    "base_qty": "3",
                },
            ],
        },
    )
    precheck_package(po_pkg)


def test_wo42_workbuddy_feedback_receipt_signoff_and_unsigned_list_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """联调反馈四项普遍性根治回归：
    1. 通用映射连接器统一走 build_reconciliation_receipt + read_connector_confirmation；
    2. 签收单第 5 节按实际挂起数/阻断状态动态渲染，挂起 >0 时绝不印 pending_quarantined_rows=0；
    3. 列表原单按需签发入口 make_detail_issuer_url 不含 sig= 且不依赖 SMB_LINK_SECRET。
    """
    from shangmao.api.cockpit_queries import make_detail_issuer_url
    from shangmao.connectors.adapters import write_connector_confirmation
    from shangmao.connectors.runner import run_file_import_connector

    # 1) 通用映射路径读取企业实例确认账套 + 提取业务日期范围与读取文件明细
    inst = tmp_path / "inst"
    inst.mkdir()
    write_connector_confirmation(
        inst,
        "generic-l1-erp",
        {
            "account_name": "匿名演练账套",
            "unit_evidence": "原表元",
            "period_rule": "订单业务日期列定义统计日期",
            "status_rule": "已确认入账",
        },
    )
    src = tmp_path / "gen_src"
    src.mkdir()
    (src / "customers.csv").write_text(
        "客户编码,名称,客户类型\nC1,甲店,terminal\n", encoding="utf-8"
    )
    (src / "products.csv").write_text(
        "商品编码,名称,品类\nP1,青茶,饮品\n", encoding="utf-8"
    )
    (src / "warehouses.csv").write_text("名称,仓库类型\n主仓,main\n", encoding="utf-8")
    (src / "sales_orders.csv").write_text(
        "单据号,业务日期,客户名称,线路\n000101,2026-10-15,甲店,东区\n", encoding="utf-8"
    )
    (src / "sales_order_lines.csv").write_text(
        "单据号,行号,商品编码,交易单位,交易数量,成交单价,基础单位,基础数量\n"
        "000101,1,P1,箱,2,120.00,箱,2\n",
        encoding="utf-8",
    )
    m_gen = REPO_ROOT / "configs/connectors/generic-l1-erp/manifest.yaml"
    res = run_file_import_connector(
        m_gen, source_dir=src, tenant_id="t-gen-meta", dry_run=True, instance_dir=inst
    )
    rcpt = res.report.reconciliation_receipt
    assert rcpt["account_name"] == "匿名演练账套"
    assert rcpt["business_date_range"]["min_date"] == "2026-10-15"
    assert rcpt["business_date_range"]["max_date"] == "2026-10-15"
    assert rcpt["business_confirmations"]["period_rule"] == "订单业务日期列定义统计日期"
    assert any(f["file"] == "sales_orders.csv" for f in rcpt["files_read"])

    md_dry = render_finance_signoff_markdown(res.report.to_dict())
    assert "匿名演练账套" in md_dry
    assert "mapped_file" not in md_dry
    assert "2026-10-15 .. 2026-10-15" in md_dry
    assert "预检不可签收" in md_dry
    assert "财务复核人 / 经办人签字" not in md_dry

    # 2) 挂起 2 行时第 5 节明确写 pending_quarantined_rows=2 与暂缓终签，绝不出现 =0
    md_q2 = render_finance_signoff_markdown(
        {
            "connector_id": "generic-l1-erp",
            "tenant_id": "wo42-d",
            "dry_run": False,
            "contract_status": "passed_with_quarantine",
            "reconciliation_receipt": {
                "account_name": "匿名演练账套",
                "business_date_range": {"min_date": "2026-10-15", "max_date": "2026-10-15"},
                "source_totals": {"integrity_status": "integrity_unverified"},
                "db_reconciliation": {
                    "batch_id": 5,
                    "status": "quarantine_pending",
                    "pending_quarantined_rows": 2,
                    "variance_rows": 2,
                    "unexplained_variance_rows": 0,
                    "reconciled": False,
                },
            },
        }
    )
    assert "待核暂缓终签" in md_q2
    assert "pending_quarantined_rows=2" in md_q2
    assert "pending_quarantined_rows=0" not in md_q2

    # 3) blocked 批次第 5 节禁止签收且不印签字线
    md_blk = render_finance_signoff_markdown(
        {
            "connector_id": "zhoupu-erp",
            "tenant_id": "wo42-a",
            "dry_run": False,
            "contract_status": "blocked",
            "blocking_errors": ["超额阻断"],
            "reconciliation_receipt": {"source_totals": {"integrity_status": "count_mismatch"}},
        }
    )
    assert "禁止签收" in md_blk
    assert "财务复核人 / 经办人签字" not in md_blk
    assert "pending_quarantined_rows=0" in md_blk

    # 4) 列表按需签发链接不含 sig= 且未设 SMB_LINK_SECRET 时亦可安全构造
    monkeypatch.delenv("SMB_LINK_SECRET", raising=False)
    u_prod = make_detail_issuer_url("sales_order:Q-101", is_demo=False)
    u_demo = make_detail_issuer_url("evidence:ST-01", is_demo=True)
    assert u_prod == "/api/workbench/detail-link?doc_ref=sales_order:Q-101"
    assert u_demo == "/api/workbench/detail-link?doc_ref=evidence:ST-01&demo=1"
    assert "sig=" not in u_prod
    assert "sig=" not in u_demo


def _make_a1_dimension_xlsx(path: Path, sheet_name: str, rows: list[list[object]]) -> None:
    """构造带 <dimension ref="A1"/> 畸形声明的合成 XLSX（模拟 Java EasyExcel/POI 官方导出）。"""
    import re as _re
    import zipfile

    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = sheet_name
    for r in rows:
        ws.append(r)
    raw_tmp = path.with_suffix(".raw.xlsx")
    wb.save(raw_tmp)
    wb.close()
    with zipfile.ZipFile(raw_tmp, "r") as zin, zipfile.ZipFile(path, "w") as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == "xl/worksheets/sheet1.xml":
                xml = data.decode("utf-8")
                xml = _re.sub(r'<dimension ref="[^"]*"\s*/>', '<dimension ref="A1"/>', xml)
                data = xml.encode("utf-8")
            zout.writestr(info, data)
    raw_tmp.unlink()


def test_wo42_2_zhoupu_real_xlsx_dimension_a1_and_schema_compat(tmp_path: Path) -> None:
    """WO-42.2：A1 维度截断修复、舟谱 20 列销售官表/尾行核平/纯金额行/作废退单及 24 列三档库存。"""
    from decimal import Decimal

    from shangmao.ingest.source_reader import file_rows
    from shangmao.ingest.tabular_importer import parse_cents, parse_qty

    zp_m = load_manifest(REPO_ROOT / "configs/connectors/zhoupu-erp/manifest.yaml")
    for o in zp_m.outputs:
        if o.amount_unit != "none":
            o.amount_unit_verified = True
            o.amount_unit_evidence = "synthetic-wo42-2"

    d = tmp_path / "zp_official"
    d.mkdir()

    # 1) 品牌销售明细（第 4 行表头、A1 维度、官方列名/拆行/纯金额行/尾行核平）
    sales_rows: list[list[object]] = [
        ["品牌销售明细"],
        ["筛选日期: 2026-10-01 ~ 2026-10-31"],
        [],
        [
            "商品名称", "品牌", "类别", "条码", "客户名称", "片区", "渠道", "业务员", "仓库",
            "结算数量", "结算价", "结算金额", "订单编号", "结算单编号", "订单时间", "结算时间",
            "业务属性", "标签", "整单备注", "明细备注",
        ],
        [
            "合成清茶", "清茶", "饮品", "6900000000011", "合成甲店", "城东片区",
            "便利店", "张测试", "主仓", 2, 50, 100.00, "XD-001", "JS-001",
            "2026-10-10 09:00:00", "2026-10-10 10:00:00", "常规销售", "", "", "",
        ],
        [
            "合成清茶", "清茶", "饮品", "6900000000011", "合成甲店", "城东片区",
            "便利店", "张测试", "主仓", 1, 0, 0.00, "XD-001", "JS-001",
            "2026-10-10 09:00:00", "2026-10-10 10:00:00", "赠品", "", "", "",
        ],
        [
            "合成清茶", "清茶", "饮品", "6900000000011", "合成甲店", "城东片区",
            "便利店", "张测试", "主仓", 3, 3.3333, 10.00, "XD-001", "JS-001",
            "2026-10-10 09:00:00", "2026-10-10 10:00:00", "常规销售", "", "", "拆批",
        ],
        [
            "合成调差项", "清茶", "饮品", "", "合成甲店", "城东片区",
            "便利店", "张测试", "主仓", "", "", -5.50, "XD-002", "JS-002",
            "2026-10-11 11:00:00", "2026-10-11 12:00:00", "折让", "", "", "",
        ],
        [
            "总计", "", "", "", "", "", "", "", "", 6, "", 104.50,
            "", "", "", "", "", "", "", "",
        ],
    ]
    sales_xlsx = d / "品牌销售明细_202610.xlsx"
    _make_a1_dimension_xlsx(sales_xlsx, "品牌销售明细", sales_rows)
    assert len(file_rows(sales_xlsx, None)) == len(sales_rows)

    # 2) 访销退单（第 5 行表头、A1 维度、带官表筛选区间与单据时间列及已作废零结款退单）
    ret_rows: list[list[object]] = [
        ["退货订单-访销"],
        ["导出时间:2026-10-31 23:59:00"],
        ["单据状态", "单据日期"],
        ["全部", "2026-10-01至2026-10-31"],
        [
            "单据编号", "单据时间", "客户", "业务员", "仓库", "状态",
            "订单金额", "签收金额", "入库金额", "已结款", "未结款", "审核时间",
        ],
        [
            "TH-001", "2026-10-12 08:30:00", "合成甲店", "张测试", "主仓", "已作废",
            35.00, 0.00, 0.00, 0.00, 0.00, "2026-10-12 09:00:00",
        ],
        ["总计", "", "", "", "", "", 35.00, 0.00, 0.00, 0.00, 0.00, ""],
    ]
    _make_a1_dimension_xlsx(d / "访销退单_202610.xlsx", "退货订单-访销", ret_rows)

    # 3) 24 列三档实时库存（1 条纯小单位、1 条显式 0 可售、1 条大+小混合单位）
    stock_headers: list[object] = [
        "商品名称", "规格", "条形码", "类别", "仓库",
        "实物库存（小）", "单位名称（小）", "实物库存（中）", "单位名称（中）",
        "实物库存（大）", "单位名称（大）", "实物成本金额",
        "可售库存（小）", "单位名称（小）", "可售库存（中）", "单位名称（中）",
        "可售库存（大）", "单位名称（大）",
        "占用库存（小）", "单位名称（小）", "占用库存（中）", "单位名称（中）",
        "占用库存（大）", "单位名称（大）",
    ]
    stock_rows: list[list[object]] = [
        ["实时库存报表"], [], [],
        stock_headers,
        [
            "合成清茶", "1*12", "6900000000011", "饮品", "主仓",
            15, "瓶", "", "", "", "", 30.0,
            15, "瓶", "", "", "", "", 0, "瓶", "", "", "", "",
        ],
        [
            "合成红茶", "1*12", "6900000000028", "饮品", "主仓",
            0, "瓶", "", "", "", "", 0.0,
            0, "瓶", "", "", "", "", 0, "瓶", "", "", "", "",
        ],
        [
            "合成绿茶", "1*12", "6900000000035", "饮品", "主仓",
            5, "瓶", "", "", 2, "箱", 58.0,
            5, "瓶", "", "", 2, "箱", 0, "瓶", "", "", 0, "箱",
        ],
        ["总计", "", "", "", "", "", "", "", "", "", "", 88.0, *([""] * 12)],
    ]
    _make_a1_dimension_xlsx(d / "库存查询_20261031.xlsx", "实时库存报表", stock_rows)

    res1 = load_zhoupu_package(d, tenant_id="t-zp-real", manifest=zp_m)
    assert res1.package is not None
    assert res1.reconciliation_receipt["source_totals"]["control_sales_amount_yuan"] == "104.50"
    assert res1.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] == "0.00"
    assert res1.reconciliation_receipt["ingestion_breakdown"]["ambiguous_pending_rows"] == 0
    assert res1.reconciliation_receipt["ingestion_breakdown"]["pure_amount_sales_lines"] == 1
    assert res1.reconciliation_receipt["ingestion_breakdown"]["multiunit_pending_stock_rows"] == 1
    assert len(res1.package.tables["inventory_snapshots"]) == 2
    assert all(c["status"] == "complete" for c in res1.package.coverage if c["domain"] == "returns")
    assert res1.package.tables["sales_orders"][0]["route_name"] == "城东片区"
    sql_cents = sum(
        parse_qty(ln["trade_qty"], "q") * Decimal(parse_cents(ln["trade_unit_price"], "p"))
        for ln in res1.package.tables["sales_order_lines"]
        if not ln.get("is_free_gift")
    )
    assert sql_cents == Decimal(10450)

    # B. 同目录附《商品档案》明确 1箱=12瓶 后：混合档库存精确折算为 2*12+5=29 瓶
    pm_rows: list[list[object]] = [
        ["商品档案"], [], [],
        [
            "商品唯一序号", "商品名称", "类别", "品牌", "小单位",
            "单位换算", "大单位换算", "小单位条码", "大单位", "大单位条码",
        ],
        ["1003", "合成绿茶", "饮品", "绿茶", "瓶", "", "1箱=12瓶", "6900000000035", "箱", ""],
    ]
    _make_a1_dimension_xlsx(d / "商品档案.xlsx", "商品档案", pm_rows)
    res2 = load_zhoupu_package(d, tenant_id="t-zp-real", manifest=zp_m)
    assert res2.package is not None
    assert res2.reconciliation_receipt["ingestion_breakdown"]["multiunit_pending_stock_rows"] == 0
    assert len(res2.package.tables["inventory_snapshots"]) == 3
    by_sku = {r["sku"]: r for r in res2.package.tables["inventory_snapshots"]}
    assert by_sku["6900000000035"]["on_hand"] == "29"
    assert by_sku["6900000000035"]["available"] == "29"
    assert by_sku["6900000000028"]["available"] == "0"

    # C. 对抗回归（Opus 5.5 P1-1 / P1-2 / P2-2 / P2-3）：
    # C1) P1-1：仅 10-12 单日作废退单且无筛选区间 -> 10-10/10-11 须保持 missing
    d_p1 = tmp_path / "zp_p1_adv"
    d_p1.mkdir()
    _make_a1_dimension_xlsx(d_p1 / "品牌销售明细_202610.xlsx", "品牌销售明细", sales_rows)
    ret_partial: list[list[object]] = [
        ["退货订单-访销"], [], [], [],
        [
            "单据编号", "客户", "业务员", "仓库", "状态",
            "订单金额", "签收金额", "入库金额", "已结款", "未结款", "审核时间",
        ],
        [
            "TH-001", "合成甲店", "张测试", "主仓", "已作废",
            35.00, 0.00, 0.00, 0.00, 0.00, "2026-10-12 09:00:00",
        ],
        ["总计", "", "", "", "", 35.00, 0.00, 0.00, 0.00, 0.00, ""],
    ]
    _make_a1_dimension_xlsx(d_p1 / "访销退单_202610.xlsx", "退货订单-访销", ret_partial)
    # C2) P1-2：仅大档有数（2箱）且无商品档案换算关系 -> 必须挂起 multiunit_pending，禁止当 2 瓶入账
    stock_big_only: list[list[object]] = [
        ["实时库存报表"], [], [],
        stock_headers,
        [
            "合成大箱茶", "1*12", "6900000000099", "饮品", "主仓",
            "", "瓶", "", "", 2, "箱", 48.0,
            "", "瓶", "", "", 2, "箱", "", "瓶", "", "", 0, "箱",
        ],
    ]
    _make_a1_dimension_xlsx(d_p1 / "库存查询_20261031.xlsx", "实时库存报表", stock_big_only)
    res_p1 = load_zhoupu_package(d_p1, tenant_id="t-zp-p1", manifest=zp_m)
    assert res_p1.package is not None
    cov_by_day = {
        c["business_date"]: c["status"]
        for c in res_p1.package.coverage
        if c["domain"] == "returns"
    }
    assert cov_by_day["2026-10-10"] == "missing"
    assert cov_by_day["2026-10-11"] == "missing"
    assert res_p1.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] is None
    assert res_p1.reconciliation_receipt["ingestion_breakdown"]["multiunit_pending_stock_rows"] == 1
    assert "inventory_snapshots" not in res_p1.package.tables

    # C3) P2-2：复制一条 0 元赠品行导致数量合计(7) != 尾行(6) -> 尾行校验失效，同单同品行降级待核
    d_dup_gift = tmp_path / "zp_dup_gift"
    d_dup_gift.mkdir()
    dup_gift_rows = [
        *sales_rows[:-1],
        sales_rows[5],  # 复制 1 条 0.00 赠品行，总金额仍是 104.50 但数量变 7 != 6
        sales_rows[-1],
    ]
    _make_a1_dimension_xlsx(d_dup_gift / "品牌销售明细_202610.xlsx", "品牌销售明细", dup_gift_rows)
    res_dup_gift = load_zhoupu_package(d_dup_gift, tenant_id="t-zp-dupg", manifest=zp_m)
    assert res_dup_gift.package is not None
    assert res_dup_gift.reconciliation_receipt["ingestion_breakdown"]["ambiguous_pending_rows"] > 0

    # C4) P2-3：普通销售行有单价但缺数量 -> 不得误当纯金额行，必须记入缺价缺量
    d_miss_qty = tmp_path / "zp_miss_qty"
    d_miss_qty.mkdir()
    miss_qty_rows: list[list[object]] = [
        *sales_rows[:4],
        [
            "合成清茶", "清茶", "饮品", "6900000000011", "合成甲店", "城东片区",
            "便利店", "张测试", "主仓", "", 10.00, 20.00, "XD-901", "JS-901",
            "2026-10-10 09:00:00", "2026-10-10 10:00:00", "常规销售", "", "", "",
        ],
    ]
    _make_a1_dimension_xlsx(d_miss_qty / "品牌销售明细_202610.xlsx", "品牌销售明细", miss_qty_rows)
    res_mq = load_zhoupu_package(d_miss_qty, tenant_id="t-zp-mq", manifest=zp_m)
    assert res_mq.package is None
    assert any("缺失或格式异常的单价/数量" in e for e in res_mq.pre_errors)

    # C5~C9) N-P1-1：退单表头带状态/仓库/客户筛选、未识别标签、或日期口径不一致 -> 拒认覆盖
    ret_base_hdr: list[object] = [
        "单据编号", "单据时间", "客户", "业务员", "仓库", "状态",
        "订单金额", "签收金额", "入库金额", "已结款", "未结款", "审核时间",
    ]
    ret_base_row: list[object] = [
        "TH-001", "2026-10-12 08:30:00", "合成甲店", "张测试", "主仓", "已作废",
        35.00, 0.00, 0.00, 0.00, 0.00, "2026-10-12 09:00:00",
    ]
    reject_cases: list[tuple[str, list[list[object]], list[object], list[object]]] = [
        (
            "status_voided",
            [["单据状态", "单据日期"], ["已作废", "2026-10-01至2026-10-31"]],
            ret_base_hdr,
            ret_base_row,
        ),
        (
            "status_settled",
            [["单据状态", "单据日期"], ["已结款", "2026-10-01至2026-10-31"]],
            ret_base_hdr,
            ret_base_row,
        ),
        (
            "warehouse_filtered",
            [["仓库", "单据日期"], ["主仓", "2026-10-01至2026-10-31"]],
            ret_base_hdr,
            ret_base_row,
        ),
        (
            "customer_filtered",
            [["客户", "单据日期"], ["合成甲店", "2026-10-01至2026-10-31"]],
            ret_base_hdr,
            ret_base_row,
        ),
        (
            "unknown_filter_label",
            [["自定义分组", "单据日期"], ["全部", "2026-10-01至2026-10-31"]],
            ret_base_hdr,
            ret_base_row,
        ),
        (
            "date_basis_mismatch",
            [["单据状态", "单据日期"], ["全部", "2026-10-01至2026-10-31"]],
            [
                "单据编号", "客户", "业务员", "仓库", "状态",
                "订单金额", "签收金额", "入库金额", "已结款", "未结款", "审核时间",
            ],
            [
                "TH-001", "合成甲店", "张测试", "主仓", "已作废",
                35.00, 0.00, 0.00, 0.00, 0.00, "2026-10-12 09:00:00",
            ],
        ),
    ]
    for case_name, flt_rows, hdr_row, data_row in reject_cases:
        dc = tmp_path / f"zp_ret_rej_{case_name}"
        dc.mkdir()
        _make_a1_dimension_xlsx(dc / "品牌销售明细_202610.xlsx", "品牌销售明细", sales_rows)
        case_ret: list[list[object]] = [
            ["退货订单-访销"],
            ["导出时间:2026-10-31 23:59:00"],
            *flt_rows,
            hdr_row,
            data_row,
        ]
        _make_a1_dimension_xlsx(dc / "访销退单_202610.xlsx", "退货订单-访销", case_ret)
        rc = load_zhoupu_package(dc, tenant_id=f"t-zp-{case_name}", manifest=zp_m)
        assert rc.package is not None, case_name
        rc_cov = {
            c["business_date"]: c["status"]
            for c in rc.package.coverage
            if c["domain"] == "returns"
        }
        assert rc_cov["2026-10-10"] == "missing", f"{case_name} should reject 10-10"
        assert rc_cov["2026-10-11"] == "missing", f"{case_name} should reject 10-11"
        assert rc.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] is None

    # C9b) Round 3 P2 回归：表头空格保位、错位防漂移、半截时分秒、伪标题/导出行与多文件拒认
    # 1) 中间空列（仓库=""）保持列对齐 -> 正常通过
    d_empty_mid = tmp_path / "zp_ret_empty_mid_ok"
    d_empty_mid.mkdir()
    _make_a1_dimension_xlsx(d_empty_mid / "品牌销售明细_202610.xlsx", "品牌销售明细", sales_rows)
    _make_a1_dimension_xlsx(
        d_empty_mid / "访销退单_202610.xlsx",
        "退货订单-访销",
        [
            ["退货订单-访销"],
            ["导出时间:2026-10-31 23:59:00"],
            ["单据状态", "仓库", "单据日期"],
            ["全部", "", "2026-10-01至2026-10-31"],
            ret_base_hdr,
            ret_base_row,
        ],
    )
    r_mid_ok = load_zhoupu_package(d_empty_mid, tenant_id="t-zp-midok", manifest=zp_m)
    assert r_mid_ok.package is not None
    assert r_mid_ok.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] == "0.00"

    # 2) ["审核日期", "单据日期"] 配 ["", "2026-10-01..31"] 且仅含审核时间 -> 不可错配成审核日期
    d_shift = tmp_path / "zp_ret_empty_shift"
    d_shift.mkdir()
    _make_a1_dimension_xlsx(d_shift / "品牌销售明细_202610.xlsx", "品牌销售明细", sales_rows)
    _make_a1_dimension_xlsx(
        d_shift / "访销退单_202610.xlsx",
        "退货订单-访销",
        [
            ["退货订单-访销"],
            ["导出时间:2026-10-31 23:59:00"],
            ["审核日期", "单据日期"],
            ["", "2026-10-01至2026-10-31"],
            [
                "单据编号", "客户", "业务员", "仓库", "状态",
                "订单金额", "签收金额", "入库金额", "已结款", "未结款", "审核时间",
            ],
            [
                "TH-001", "合成甲店", "张测试", "主仓", "已作废",
                35.00, 0.00, 0.00, 0.00, 0.00, "2026-10-12 09:00:00",
            ],
        ],
    )
    r_shift = load_zhoupu_package(d_shift, tenant_id="t-zp-shift", manifest=zp_m)
    assert r_shift.package is not None
    assert r_shift.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] is None

    # 3) 半截时分秒区间 2026-10-01 00:00:00至2026-10-11 12:00:00 -> 10-10 覆盖、10-11 排除(missing)
    ret_in_range_row: list[object] = [
        "TH-002", "2026-10-05 08:30:00", "合成甲店", "张测试", "主仓", "已作废",
        35.00, 0.00, 0.00, 0.00, 0.00, "2026-10-05 09:00:00",
    ]
    d_hms = tmp_path / "zp_ret_hms_shrink"
    d_hms.mkdir()
    _make_a1_dimension_xlsx(d_hms / "品牌销售明细_202610.xlsx", "品牌销售明细", sales_rows)
    _make_a1_dimension_xlsx(
        d_hms / "访销退单_202610.xlsx",
        "退货订单-访销",
        [
            ["退货订单-访销"],
            ["导出时间:2026-10-11 12:00:00"],
            ["单据状态", "单据日期"],
            ["全部", "2026-10-01 00:00:00至2026-10-11 12:00:00"],
            ret_base_hdr,
            ret_in_range_row,
        ],
    )
    r_hms = load_zhoupu_package(d_hms, tenant_id="t-zp-hms", manifest=zp_m)
    assert r_hms.package is not None
    hms_cov = {
        c["business_date"]: c["status"]
        for c in r_hms.package.coverage
        if c["domain"] == "returns"
    }
    assert hms_cov["2026-10-10"] == "complete"
    assert hms_cov["2026-10-11"] == "missing"

    # 3b) WO-42.6 P2-1/2/3/4：同文件多区间交集、越界记录拦截、尾行/分页拒认、空行截断入回执
    # (a) 同文件对同一列给两个区间 -> 取交集 10-01..10-10（10-10 覆盖、10-11 missing）
    d_inter = tmp_path / "zp_ret_multi_range_inter"
    d_inter.mkdir()
    _make_a1_dimension_xlsx(d_inter / "品牌销售明细_202610.xlsx", "品牌销售明细", sales_rows)
    _make_a1_dimension_xlsx(
        d_inter / "访销退单_202610.xlsx",
        "退货订单-访销",
        [
            ["退货订单-访销"],
            ["单据日期", "单据时间"],
            ["2026-10-01至2026-10-31", "2026-10-01至2026-10-10"],
            ret_base_hdr,
            ret_in_range_row,
        ],
    )
    r_inter = load_zhoupu_package(d_inter, tenant_id="t-zp-inter", manifest=zp_m)
    assert r_inter.package is not None
    inter_cov = {
        c["business_date"]: c["status"]
        for c in r_inter.package.coverage
        if c["domain"] == "returns"
    }
    assert inter_cov["2026-10-10"] == "complete"
    assert inter_cov["2026-10-11"] == "missing"

    # (b) 退单明细日期(10-12)超出表头声明区间(10-01..10-10) -> 整文件拒认覆盖
    d_oor = tmp_path / "zp_ret_out_of_range"
    d_oor.mkdir()
    _make_a1_dimension_xlsx(d_oor / "品牌销售明细_202610.xlsx", "品牌销售明细", sales_rows)
    _make_a1_dimension_xlsx(
        d_oor / "访销退单_202610.xlsx",
        "退货订单-访销",
        [
            ["退货订单-访销"],
            ["单据状态", "单据日期"],
            ["全部", "2026-10-01至2026-10-10"],
            ret_base_hdr,
            ret_base_row,  # 2026-10-12 越界
        ],
    )
    r_oor = load_zhoupu_package(d_oor, tenant_id="t-zp-oor", manifest=zp_m)
    assert r_oor.package is not None
    assert r_oor.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] is None

    # (c) 退单尾行总计(99.00)与明细合计(35.00)不平 -> 疑截断，拒认覆盖
    d_rfoot = tmp_path / "zp_ret_footer_mismatch"
    d_rfoot.mkdir()
    _make_a1_dimension_xlsx(d_rfoot / "品牌销售明细_202610.xlsx", "品牌销售明细", sales_rows)
    _make_a1_dimension_xlsx(
        d_rfoot / "访销退单_202610.xlsx",
        "退货订单-访销",
        [
            ["退货订单-访销"],
            ["单据状态", "单据日期"],
            ["全部", "2026-10-01至2026-10-31"],
            ret_base_hdr,
            ret_base_row,
            ["总计", "", "", "", "", "", 99.00, 0.00, 0.00, 0.00, 0.00, ""],
        ],
    )
    r_rfoot = load_zhoupu_package(d_rfoot, tenant_id="t-zp-rfoot", manifest=zp_m)
    assert r_rfoot.package is not None
    assert r_rfoot.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] is None

    # (d) 退单分页缺第 2 页 -> 拒认覆盖并进 diagnostics
    d_rpg = tmp_path / "zp_ret_missing_page"
    d_rpg.mkdir()
    _make_a1_dimension_xlsx(d_rpg / "品牌销售明细_202610.xlsx", "品牌销售明细", sales_rows)
    for pg_name in ("访销退单_第1页.xlsx", "访销退单_第3页.xlsx"):
        _make_a1_dimension_xlsx(
            d_rpg / pg_name,
            "退货订单-访销",
            [
                ["退货订单-访销"],
                ["单据状态", "单据日期"],
                ["全部", "2026-10-01至2026-10-31"],
                ret_base_hdr,
                ret_base_row,
            ],
        )
    r_rpg = load_zhoupu_package(d_rpg, tenant_id="t-zp-rpg", manifest=zp_m)
    assert r_rpg.package is not None
    assert r_rpg.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] is None
    assert any("分页完整性" in d["source"] for d in r_rpg.source_diagnostics)

    # (e) 空行截断标志写入 TabularReadResult 与 diagnostics
    from shangmao.connectors.adapters import TabularReadResult
    from shangmao.connectors.adapters.zhoupu import _record_empty_tail_notice

    w_buf: list[str] = []
    d_buf: list[dict[str, Any]] = []
    _record_empty_tail_notice(
        TabularReadResult(file="demo.xlsx", status="ok", truncated_empty_tail=True),
        role="品牌销售明细",
        warnings=w_buf,
        diagnostics=d_buf,
    )
    assert len(w_buf) == 1
    assert "连续空行超过 2000 行" in w_buf[0]
    assert len(d_buf) == 1
    assert d_buf[0]["status"] == "warning"

    # 4) 夹带筛选的伪标题/导出行、非法日期、单行无配对、多退单文件一洁一滤 -> 全拒认
    extra_rejects: list[tuple[str, list[list[object]]]] = [
        (
            "sneaky_title",
            [
                ["访销退单（仅已结款）"],
                ["导出时间:2026-10-31 23:59:00"],
                ["单据状态", "单据日期"],
                ["全部", "2026-10-01至2026-10-31"],
            ],
        ),
        (
            "sneaky_export_meta",
            [
                ["退货订单-访销"],
                ["导出时间:2026-10-31 23:59:00；状态:已作废"],
                ["单据状态", "单据日期"],
                ["全部", "2026-10-01至2026-10-31"],
            ],
        ),
        (
            "invalid_calendar_date",
            [
                ["退货订单-访销"],
                ["单据状态", "单据日期"],
                ["全部", "2026-02-30至2026-10-31"],
            ],
        ),
        (
            "unpaired_filter_row",
            [
                ["退货订单-访销"],
                ["单据状态", "仓库"],
            ],
        ),
    ]
    for ename, pre in extra_rejects:
        de = tmp_path / f"zp_ret_ex_{ename}"
        de.mkdir()
        _make_a1_dimension_xlsx(de / "品牌销售明细_202610.xlsx", "品牌销售明细", sales_rows)
        _make_a1_dimension_xlsx(
            de / "访销退单_202610.xlsx", "退货订单-访销", [*pre, ret_base_hdr, ret_base_row]
        )
        re_ = load_zhoupu_package(de, tenant_id=f"t-zp-{ename}", manifest=zp_m)
        assert re_.package is not None, ename
        assert re_.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] is None

    d_mix = tmp_path / "zp_ret_multifile_mix"
    d_mix.mkdir()
    _make_a1_dimension_xlsx(d_mix / "品牌销售明细_202610.xlsx", "品牌销售明细", sales_rows)
    _make_a1_dimension_xlsx(
        d_mix / "访销退单_202610.xlsx",
        "退货订单-访销",
        [
            ["退货订单-访销"],
            ["单据状态", "单据日期"],
            ["全部", "2026-10-01至2026-10-31"],
            ret_base_hdr,
            ret_base_row,
        ],
    )
    _make_a1_dimension_xlsx(
        d_mix / "访销退单_202611.xlsx",
        "退货订单-访销",
        [
            ["退货订单-访销"],
            ["仓库", "单据日期"],
            ["主仓", "2026-11-01至2026-11-30"],
            ret_base_hdr,
        ],
    )
    r_mix = load_zhoupu_package(d_mix, tenant_id="t-zp-mix", manifest=zp_m)
    assert r_mix.package is not None
    assert r_mix.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] is None

    # C10) P2-F：含中单位的三档商品缺大单位换算时，禁止把中单位「单位换算」误当大单位换算
    d_3tier = tmp_path / "zp_3tier_mid_guard"
    d_3tier.mkdir()
    _make_a1_dimension_xlsx(d_3tier / "品牌销售明细_202610.xlsx", "品牌销售明细", sales_rows)
    _make_a1_dimension_xlsx(d_3tier / "库存查询_20261031.xlsx", "实时库存报表", stock_big_only)
    pm_3tier: list[list[object]] = [
        ["商品档案"], [], [],
        [
            "商品唯一序号", "商品名称", "类别", "品牌", "小单位", "中单位",
            "单位换算", "大单位换算", "小单位条码", "大单位", "大单位条码",
        ],
        [
            "1099", "合成大箱茶", "饮品", "绿茶", "瓶", "提",
            "1提=4瓶", "", "6900000000099", "箱", "",
        ],
    ]
    _make_a1_dimension_xlsx(d_3tier / "商品档案.xlsx", "商品档案", pm_3tier)
    res_3t = load_zhoupu_package(d_3tier, tenant_id="t-zp-3tier", manifest=zp_m)
    assert res_3t.package is not None
    assert res_3t.reconciliation_receipt["ingestion_breakdown"]["multiunit_pending_stock_rows"] == 1
    assert "inventory_snapshots" not in res_3t.package.tables


def test_wo42_5_backfill_diff_bulk_sql_on_real_postgres(seed: Any) -> None:
    """P1-5 / P2-G 实库回归：DISTINCT ON + ANY(:keys) 下推 SQL 在真实 PG 准确检出回补变化。"""
    from shangmao.ingest.tabular_importer import import_package

    base_tables: dict[str, list[dict[str, Any]]] = {
        "customers": [
            {"external_code": "C-BF-1", "name": "合成回补甲店", "customer_role": "terminal"}
        ],
        "products": [
            {"sku": "SKU-BF-1", "name": "合成回补清茶", "base_category": "饮品"}
        ],
        "sales_orders": [
            {
                "doc_no": "SO-BF-001",
                "business_date": "2026-10-15",
                "customer_name": "合成回补甲店",
            }
        ],
        "sales_order_lines": [
            {
                "doc_no": "SO-BF-001",
                "line_no": "1",
                "sku": "SKU-BF-1",
                "trade_unit": "箱",
                "trade_qty": "2",
                "trade_unit_price": "100.00",
                "base_unit": "箱",
                "base_qty": "2",
            }
        ],
    }
    pkg1 = StandardPackage(
        tenant_id=seed.tenant_id,
        data_cutoff_at="2026-10-16T00:00:00+08:00",
        exporter_name="zhoupu-erp",
        batch_hash="bf-batch-hash-1",
        tables=base_tables,
        coverage=[{"domain": "returns", "business_date": "2026-10-15", "status": "complete"}],
    )
    updated_tables = {
        **base_tables,
        "sales_order_lines": [
            {**base_tables["sales_order_lines"][0], "trade_unit_price": "115.00"}
        ],
    }
    pkg2 = StandardPackage(
        tenant_id=seed.tenant_id,
        data_cutoff_at="2026-10-16T01:00:00+08:00",
        exporter_name="zhoupu-erp",
        batch_hash="bf-batch-hash-2",
        tables=updated_tables,
        coverage=[{"domain": "returns", "business_date": "2026-10-15", "status": "complete"}],
    )
    with seed.session() as s:
        r1 = import_package(s, pkg1)
        s.commit()
    assert not r1.skipped_as_duplicate
    assert not r1.backfill_diffs
    with seed.session() as s:
        r2 = import_package(s, pkg2)
        s.commit()
    assert not r2.skipped_as_duplicate
    assert any(
        "回补字段变化" in d and "SO-BF-001" in d and "trade_unit_price" in d
        for d in r2.backfill_diffs
    ), r2.backfill_diffs

    # 验证 0014 表达式复合索引已生效且查询计划可命中索引
    from sqlalchemy import text as sa_text

    with seed.session() as s:
        idx_names = {
            r[0]
            for r in s.execute(
                sa_text(
                    "SELECT indexname FROM pg_indexes"
                    " WHERE schemaname = 'public' AND tablename = 'raw_documents'"
                )
            ).all()
        }
        assert "ix_raw_documents_backfill_doc_no" in idx_names
        assert "ix_raw_documents_backfill_name" in idx_names
        s.execute(sa_text("SET LOCAL enable_seqscan = off"))
        s.execute(sa_text("SET LOCAL enable_sort = off"))
        plan = "\n".join(
            r[0]
            for r in s.execute(
                sa_text(
                    "EXPLAIN SELECT DISTINCT ON (payload->>'doc_no') payload->>'doc_no', payload"
                    " FROM raw_documents"
                    " WHERE tenant_id = :t AND doc_type = 'sales_order_lines'"
                    "   AND (payload->>'doc_no') IS NOT NULL"
                    "   AND (payload->>'doc_no') = ANY(:keys)"
                    " ORDER BY (payload->>'doc_no'), id DESC"
                ),
                {"t": seed.tenant_id, "keys": ["SO-BF-001"]},
            ).all()
        )
        assert "ix_raw_documents_backfill_doc_no" in plan, plan
