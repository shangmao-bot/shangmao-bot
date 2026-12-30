"""舟谱/拉卡拉适配器私有解析与补充表的合成边界单测（不改生产代码）。"""

from __future__ import annotations

import csv
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from shangmao.connectors.adapters import TabularReadResult
from shangmao.connectors.adapters._lakala_supplements import (
    load_lakala_ar_ap_snapshots,
    load_lakala_handover_deliveries,
    load_lakala_promotions_and_assignments,
    load_lakala_stores_and_reps,
)
from shangmao.connectors.adapters._zhoupu_parsers import (
    _check_return_footer_totals,
    _collapse_3tier_qty,
    _extract_period_end_date,
    _extract_preamble_end_date,
    _extract_preamble_warehouse,
    _inspect_return_preamble,
    _parse_3tier_group,
    _parse_zhoupu_3tier_conv,
    _parse_zhoupu_conv_factor,
    _pick_zp,
    _pick_zp_opt,
    _record_empty_tail_notice,
)
from shangmao.connectors.adapters._zhoupu_supplements import load_zhoupu_supplemental_tables

pytestmark = pytest.mark.unit

_RETURN_HEADERS = ["单据编号", "客户", "单据日期", "订单金额"]


def test_3tier_conv_parses_piece_bag_kg() -> None:
    big, mid = _parse_zhoupu_3tier_conv("1件=20袋=5kg")
    assert big == Decimal("5")
    assert mid == Decimal("0.25")


def test_3tier_conv_scales_non_unit_left_hand() -> None:
    big, mid = _parse_zhoupu_3tier_conv("2箱=24瓶=288瓶")
    assert big == Decimal("144")
    assert mid == Decimal("12")


def test_3tier_conv_rejects_incomplete_or_invalid() -> None:
    assert _parse_zhoupu_3tier_conv("1箱=12瓶") == (None, None)
    assert _parse_zhoupu_3tier_conv("0件=12瓶=12瓶") == (None, None)
    assert _parse_zhoupu_3tier_conv("1件=12瓶=abc") == (None, None)
    assert _parse_zhoupu_3tier_conv("1件=12瓶=-3") == (None, None)
    assert _parse_zhoupu_3tier_conv(None) == (None, None)
    assert _parse_zhoupu_3tier_conv("   ") == (None, None)


def test_conv_factor_accepts_pure_positive_or_unit_equation() -> None:
    assert _parse_zhoupu_conv_factor("12") == Decimal("12")
    assert _parse_zhoupu_conv_factor(" 1箱=12瓶 ") == Decimal("12")
    assert _parse_zhoupu_conv_factor("1.5") == Decimal("1.5")


def test_conv_factor_rejects_zero_negative_and_ambiguous() -> None:
    assert _parse_zhoupu_conv_factor("0") is None
    assert _parse_zhoupu_conv_factor("-5") is None
    assert _parse_zhoupu_conv_factor("2箱=24瓶") is None
    assert _parse_zhoupu_conv_factor("1箱=0瓶") is None
    assert _parse_zhoupu_conv_factor("abc") is None
    assert _parse_zhoupu_conv_factor(None) is None
    assert _parse_zhoupu_conv_factor("") is None


def test_3tier_group_reads_full_width_and_ascii_paren_columns() -> None:
    full = {"实物库存（小）": "3", "实物库存（中）": "2", "实物库存（大）": "1"}
    big, mid, small, has_any, has_bad = _parse_3tier_group(full, "实物库存")
    assert (big, mid, small) == (Decimal("1"), Decimal("2"), Decimal("3"))
    assert has_any is True
    assert has_bad is False

    ascii_rec = {"实物库存(小)": "7", "实物库存(中)": "0", "实物库存(大)": "0"}
    big2, mid2, small2, has_any2, has_bad2 = _parse_3tier_group(ascii_rec, "实物库存")
    assert (big2, mid2, small2) == (Decimal("0"), Decimal("0"), Decimal("7"))
    assert has_any2 is True
    assert has_bad2 is False


def test_3tier_group_flags_bad_and_empty_inputs() -> None:
    bad = _parse_3tier_group({"实物库存(小)": "abc"}, "实物库存")
    assert bad[3] is False
    assert bad[4] is True

    empty = _parse_3tier_group({}, "实物库存")
    assert empty == (None, None, None, False, False)


def test_collapse_3tier_qty_suspends_big_without_factor() -> None:
    qty, pending = _collapse_3tier_qty(
        Decimal("2"), None, Decimal("5"), has_any=True, big_factor=None, mid_factor=None
    )
    assert qty is None
    assert pending is True


def test_collapse_3tier_qty_sums_with_verified_factors() -> None:
    qty, pending = _collapse_3tier_qty(
        Decimal("2"),
        Decimal("3"),
        Decimal("5"),
        has_any=True,
        big_factor=Decimal("5"),
        mid_factor=Decimal("0.25"),
    )
    assert qty == Decimal("15.75")
    assert pending is False


def test_collapse_3tier_qty_small_only_and_zero_states() -> None:
    assert _collapse_3tier_qty(None, None, Decimal("9"), has_any=True, big_factor=None, mid_factor=None) == (Decimal("9"), False)  # noqa: E501
    assert _collapse_3tier_qty(Decimal(0), Decimal(0), Decimal(0), has_any=True, big_factor=None, mid_factor=None) == (Decimal(0), False)  # noqa: E501
    assert _collapse_3tier_qty(None, None, None, has_any=False, big_factor=None, mid_factor=None) == (None, False)  # noqa: E501


def test_pick_zp_and_opt_distinguish_explicit_zero_from_missing() -> None:
    assert _pick_zp({"a": None, "b": " x "}, ("a", "b")) == ("x", "b")
    assert _pick_zp({}, ("a",)) == ("", "")
    assert _pick_zp_opt({"a": 0}, ("a",)) == "0"
    assert _pick_zp_opt({"a": None, "b": ""}, ("a", "b")) is None


def test_period_end_date_skips_export_row_and_takes_max() -> None:
    preamble = [["导出时间：2026-12-31 10:00:00"], ["单据日期:2026-11-01 至 2026-11-30"]]
    assert _extract_period_end_date(preamble) == "2026-11-30"


def test_period_end_date_falls_back_and_handles_invalid_dates() -> None:
    assert _extract_period_end_date([["导出日期：2026-12-31"]]) == "2026-12-31"
    assert _extract_period_end_date([["日期：2026-13-45"]]) is None
    assert _extract_period_end_date([]) is None


def test_preamble_warehouse_filters_all_keyword() -> None:
    assert _extract_preamble_warehouse([["仓库：A仓"]]) == "A仓"
    assert _extract_preamble_warehouse([["仓库", "总仓"]]) == "总仓"
    assert _extract_preamble_warehouse([["仓库：全部"]]) == "全仓汇总"
    assert _extract_preamble_warehouse([["仓库："]]) == "全仓汇总"
    assert _extract_preamble_warehouse([]) == "全仓汇总"


def test_preamble_end_date_parses_range_and_narrows_partial_days() -> None:
    assert _extract_preamble_end_date([["日期：2026-11-01 至 2026-11-30"]]) == "2026-11-30"
    assert _extract_preamble_end_date([["日期：2026-11-01 至 2026-11-30 12:00"]]) == "2026-11-29"
    assert _extract_preamble_end_date([["日期：2026-11-01 08:00 至 2026-11-01"]]) == "2026-11-01"
    assert _extract_preamble_end_date([["导出时间：2026/13/45"]]) is None


def test_inspect_return_preamble_accepts_full_period_unfiltered() -> None:
    preamble = [
        ["退货订单"],
        ["导出时间：2026-12-01 09:00:00"],
        ["单据日期:2026-11-01 至 2026-11-30"],
        ["客户:全部"],
    ]
    ranges, col, reason = _inspect_return_preamble(preamble, _RETURN_HEADERS)
    assert ranges == [("2026-11-01", "2026-11-30")]
    assert col == "单据日期"
    assert reason is None


def test_inspect_return_preamble_accepts_label_value_row_pairs() -> None:
    preamble = [["单据日期", "客户"], ["2026-11-01 至 2026-11-30", "全部"]]
    ranges, col, reason = _inspect_return_preamble(preamble, _RETURN_HEADERS)
    assert ranges == [("2026-11-01", "2026-11-30")]
    assert col == "单据日期"
    assert reason is None


def test_inspect_return_preamble_empty_rows_pass_through() -> None:
    assert _inspect_return_preamble([], _RETURN_HEADERS) == ([], None, None)
    assert _inspect_return_preamble([["", "  "]], _RETURN_HEADERS) == ([], None, None)


@pytest.mark.parametrize(
    ("preamble", "fragment"),
    [
        ([["客户:某某超市"]], "筛选条件"),
        ([["品牌:某品牌"]], "筛选条件"),
        ([["自定义标签:x"]], "未识别筛选标签"),
        ([["单据日期:2026-11"]], "无法确定完整区间"),
        ([["单据日期", ""], ["2026-11-01 至 2026-11-30", "全部"]], "无标签取值"),
        ([["某某未知文本"]], "未识别筛选文本"),
    ],
)
def test_inspect_return_preamble_rejects_filtered_or_unknown(
    preamble: list[list[str]], fragment: str
) -> None:
    ranges, col, reason = _inspect_return_preamble(preamble, _RETURN_HEADERS)
    assert ranges == []
    assert col is None
    assert reason is not None
    assert fragment in reason


def test_inspect_return_preamble_rejects_date_column_mismatch_and_conflict() -> None:
    ranges, col, reason = _inspect_return_preamble(
        [["单据日期:2026-11-01 至 2026-11-30"]], ["单据编号", "客户", "订单金额"]
    )
    assert ranges == []
    assert col is None
    assert reason is not None
    assert "与表内日期列不一致" in reason

    both_headers = ["单据编号", "单据日期", "审核日期"]
    conflict = [["单据日期:2026-11-01 至 2026-11-30"], ["审核日期:2026-11-01 至 2026-11-30"]]
    _, _, conflict_reason = _inspect_return_preamble(conflict, both_headers)
    assert conflict_reason is not None
    assert "口径冲突" in conflict_reason


def test_return_footer_totals_accepts_matching_and_absent_footer() -> None:
    records = [{"订单金额": "10.00"}, {"订单金额": "20.50"}]
    ok = TabularReadResult(
        file="r.csv", status="ok", records=records, footer_totals={"订单金额": "30.50"}
    )
    assert _check_return_footer_totals(ok) is None
    no_footer = TabularReadResult(file="r.csv", status="ok", records=records)
    assert _check_return_footer_totals(no_footer) is None
    unparseable = TabularReadResult(
        file="r.csv", status="ok", records=records, footer_totals={"订单金额": "N/A"}
    )
    assert _check_return_footer_totals(unparseable) is None


def test_return_footer_totals_rejects_mismatch_and_bad_detail() -> None:
    mismatch = TabularReadResult(
        file="r.csv",
        status="ok",
        records=[{"订单金额": "10.00"}],
        footer_totals={"订单金额": "9.99"},
    )
    mismatch_reason = _check_return_footer_totals(mismatch)
    assert mismatch_reason is not None
    assert "不一致" in mismatch_reason

    bad = TabularReadResult(
        file="r.csv", status="ok", records=[{"订单金额": "abc"}], footer_totals={"订单金额": "0"}
    )
    bad_reason = _check_return_footer_totals(bad)
    assert bad_reason is not None
    assert "无法解析金额" in bad_reason


def test_record_empty_tail_notice_appends_warning_and_diagnostic() -> None:
    warnings: list[str] = []
    diagnostics: list[dict[str, object]] = []
    res = TabularReadResult(file="退单.csv", status="ok", truncated_empty_tail=True)
    _record_empty_tail_notice(res, role="退单", warnings=warnings, diagnostics=diagnostics)
    assert len(warnings) == 1
    assert len(diagnostics) == 1
    assert diagnostics[0]["status"] == "warning"


def test_record_empty_tail_notice_is_noop_without_truncation() -> None:
    warnings: list[str] = []
    diagnostics: list[dict[str, object]] = []
    res = TabularReadResult(file="退单.csv", status="ok")
    _record_empty_tail_notice(res, role="退单", warnings=warnings, diagnostics=diagnostics)
    assert warnings == []
    assert diagnostics == []


_SUPPLEMENT_CATEGORIES = {
    "expiry": "expiry_tab_files",
    "ar": "ar_tab_files",
    "ap": "ap_tab_files",
    "po": "po_tab_files",
    "delivery": "delivery_tab_files",
    "customer_master": "customer_master_files",
    "profit_loss": "profit_loss_tab_files",
    "fee": "fee_tab_files",
    "cashflow": "cashflow_tab_files",
    "stock_count": "stock_count_hdr_files",
    "dispatch": "dispatch_hdr_files",
    "transfer": "transfer_summary_files",
}


def _write_csv(path: Path, rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerows(rows)


def _run_supplements(
    tmp_path: Path,
    tables: list[tuple[str, str, list[list[str]]]],
    *,
    products: dict[str, dict[str, Any]] | None = None,
    inventory_snapshots: list[dict[str, Any]] | None = None,
    confirmed_dates: set[str] | None = None,
    ap_enabled: bool = True,
) -> SimpleNamespace:
    grouped: dict[str, list[Path]] = {cat: [] for cat in _SUPPLEMENT_CATEGORIES}
    for cat, name, rows in tables:
        path = tmp_path / name
        _write_csv(path, rows)
        grouped[cat].append(path)
    out = SimpleNamespace(
        products=products if products is not None else {},
        warehouses={},
        customers={},
        inventory_snapshots=inventory_snapshots if inventory_snapshots is not None else [],
        inventory_moves=[],
        ar_snapshots=[],
        ap_snapshots=[] if ap_enabled else None,
        purchase_orders={},
        purchase_order_lines=[],
        assignments=[],
        fee_items=[],
        payments=[],
        bank_receipts=[],
        extra_raw_docs=[],
        files_read_meta=[],
        warnings=[],
        diagnostics=[],
    )
    out.expiry_enriched = load_zhoupu_supplemental_tables(
        products=out.products,
        product_conv_map={},
        warehouses=out.warehouses,
        customers=out.customers,
        inventory_snapshots=out.inventory_snapshots,
        inventory_moves=out.inventory_moves,
        ar_snapshots=out.ar_snapshots,
        ap_snapshots=out.ap_snapshots,
        purchase_orders=out.purchase_orders,
        purchase_order_lines=out.purchase_order_lines,
        assignments=out.assignments,
        fee_items=out.fee_items,
        payments=out.payments,
        bank_receipts=out.bank_receipts,
        extra_raw_docs=out.extra_raw_docs,
        stock_cost_acc={},
        confirmed_dates=confirmed_dates if confirmed_dates is not None else set(),
        files_read_meta=out.files_read_meta,
        warnings=out.warnings,
        diagnostics=out.diagnostics,
        **{
            _SUPPLEMENT_CATEGORIES[cat]: paths
            for cat, paths in grouped.items()
            if _SUPPLEMENT_CATEGORIES[cat] != "ap_tab_files" or ap_enabled
        },
    )
    return out


def _diag_sources(out: SimpleNamespace) -> list[str]:
    return [str(d["source"]) for d in out.diagnostics]


_AR_HDR = ["结算单位", "期末余额"]


def test_supplements_ar_table_with_filename_date_and_negatives(tmp_path: Path) -> None:
    out = _run_supplements(
        tmp_path,
        [("ar", "应收款汇总表20261130.csv", [_AR_HDR, ["甲店", "1000.50"], ["乙店", "-200"]])],
    )
    assert len(out.ar_snapshots) == 2
    assert out.ar_snapshots[0]["snapshot_date"] == "2026-11-30"
    assert out.ar_snapshots[0]["balance"] == "1000.50"
    assert out.ar_snapshots[1]["balance"] == "-200.00"
    assert "应收款汇总表" in _diag_sources(out)


def test_supplements_ar_duplicate_customer_same_date_kept_once(tmp_path: Path) -> None:
    out = _run_supplements(
        tmp_path,
        [("ar", "应收款汇总表20261130.csv", [_AR_HDR, ["甲店", "100"], ["甲店", "250"]])],
    )
    assert len(out.ar_snapshots) == 1
    assert out.ar_snapshots[0]["balance"] == "100.00"
    assert all(row["snapshot_scope"] == "unknown" for row in out.ar_snapshots)


def test_supplements_ar_bad_balance_is_skipped_with_warning(tmp_path: Path) -> None:
    out = _run_supplements(
        tmp_path,
        [("ar", "应收款汇总表20261130.csv", [_AR_HDR, ["甲店", "abc"], ["乙店", "12"]])],
    )
    assert len(out.ar_snapshots) == 1
    assert any("非法余额" in w for w in out.warnings)
    assert out.ar_snapshots[0]["snapshot_scope"] == "unknown"


def test_supplements_ar_missing_date_falls_back_to_file_mtime(tmp_path: Path) -> None:
    out = _run_supplements(tmp_path, [("ar", "应收款.csv", [_AR_HDR, ["甲店", "10"]])])
    assert len(out.ar_snapshots) == 1
    assert len(str(out.ar_snapshots[0]["snapshot_date"])) == 10
    assert any("缺少抬头/文件名截止日期" in w for w in out.warnings)


def test_supplements_ar_missing_header_and_empty_table_are_ignored(tmp_path: Path) -> None:
    out = _run_supplements(
        tmp_path,
        [
            ("ar", "坏表.csv", [["无关列", "另一列"], ["x", "y"]]),
            ("ar", "空表20261130.csv", [_AR_HDR]),
        ],
    )
    assert out.ar_snapshots == []
    assert any("未能识别表头" in w for w in out.warnings)
    assert "应收款汇总表" not in _diag_sources(out)


_AP_HDR = ["供应商", "期末余额"]


def test_supplements_ap_table_parses_and_dedups_suppliers(tmp_path: Path) -> None:
    out = _run_supplements(
        tmp_path,
        [("ap", "应付款汇总表_2026-11-30.csv", [_AP_HDR, ["某厂", "5000"], ["某厂", "6000"]])],
    )
    assert len(out.ap_snapshots) == 1
    assert out.ap_snapshots[0]["balance"] == "5000.00"
    assert out.ap_snapshots[0]["snapshot_date"] == "2026-11-30"


def test_supplements_ap_missing_date_is_rejected_fail_closed(tmp_path: Path) -> None:
    out = _run_supplements(tmp_path, [("ap", "应付款汇总表.csv", [_AP_HDR, ["某厂", "5000"]])])
    assert out.ap_snapshots == []
    assert any("缺少明确财务截止日期" in w for w in out.warnings)


def test_supplements_ap_bad_amount_is_quarantined(tmp_path: Path) -> None:
    out = _run_supplements(
        tmp_path,
        [("ap", "应付款汇总表_2026-11-30.csv", [_AP_HDR, ["某厂", "x1"], ["乙厂", "30"]])],
    )
    assert len(out.ap_snapshots) == 1
    assert any("非法金额格式" in w for w in out.warnings)
    assert out.ap_snapshots[0]["snapshot_scope"] == "unknown"


def test_supplements_ap_disabled_container_skips_ap_files(tmp_path: Path) -> None:
    out = _run_supplements(
        tmp_path,
        [("ap", "应付款汇总表_2026-11-30.csv", [_AP_HDR, ["某厂", "5000"]])],
        ap_enabled=False,
    )
    assert out.ap_snapshots is None
    assert "供应商应付款汇总表" not in _diag_sources(out)


_EXPIRY_HDR = ["商品名称", "仓库", "到期日期", "预警库存数量"]


def test_supplements_expiry_enriches_existing_snapshot_in_damaged_warehouse(
    tmp_path: Path,
) -> None:
    snaps = [
        {
            "snapshot_date": "2026-11-30",
            "warehouse_name": "残次仓",
            "sku": "6900000000001",
            "on_hand": "10",
        }
    ]
    out = _run_supplements(
        tmp_path,
        [
            (
                "expiry",
                "临期库存明细20261130.csv",
                [
                    ["日期：2026-11-01 至 2026-11-30"],
                    _EXPIRY_HDR,
                    ["合成品A", "残次仓", "2026-12-15", "4"],
                    ["合成品A", "残次仓", "2027-01-01", "6"],
                ],
            )
        ],
        inventory_snapshots=snaps,
        products={"6900000000001": {"sku": "6900000000001", "name": "合成品A"}},
    )
    assert out.expiry_enriched == 1
    assert snaps[0]["expiry_date"] == "2026-12-15"
    assert snaps[0]["expiry_lots"][0]["expiry_date"] == "2026-12-15"
    assert snaps[0]["expiry_lots"][0]["unit_cost_cents"] is None
    assert len(snaps[0]["expiry_lots"]) == 2


def test_supplements_expiry_without_stock_creates_snapshot_and_over_lot_warns(
    tmp_path: Path,
) -> None:
    over = [{"snapshot_date": "2026-11-30", "warehouse_name": "A仓", "sku": "B", "on_hand": "1"}]
    out = _run_supplements(
        tmp_path,
        [("expiry", "临期20261130.csv", [_EXPIRY_HDR, ["品甲", "A仓", "bad-date", "1"]])],
        inventory_snapshots=over,
    )
    assert out.expiry_enriched == 0
    assert "临期库存明细" not in _diag_sources(out)

    over2 = [
        {"snapshot_date": "2026-11-30", "warehouse_name": "A仓", "sku": "品甲", "on_hand": "1"}
    ]
    out2 = _run_supplements(
        tmp_path,
        [("expiry", "临期20261130.csv", [_EXPIRY_HDR, ["品甲", "A仓", "2026-12-15", "5"]])],
        inventory_snapshots=over2,
    )
    assert any("批次合计超过结存" in w for w in out2.warnings)
    assert over2[0]["expiry_lots"] == [{"expiry_date": None, "on_hand": "1"}]

    out3 = _run_supplements(
        tmp_path,
        [("expiry", "临期20261130.csv", [_EXPIRY_HDR, ["品甲", "A仓", "2026-12-15", "5"]])],
    )
    assert len(out3.inventory_snapshots) == 1
    assert out3.inventory_snapshots[0]["on_hand"] == "5"
    assert out3.inventory_snapshots[0]["expiry_date"] == "2026-12-15"
    assert out3.warehouses["A仓"]["name"] == "A仓"


_PO_HDR = [
    "单据",
    "商品名称",
    "供应商",
    "单据时间",
    "采购入库数量",
    "采购入库金额",
    "订单状态",
    "成本价",
]


def test_supplements_po_confirmed_multi_line_and_unit_cost_backfill(tmp_path: Path) -> None:
    out = _run_supplements(
        tmp_path,
        [
            (
                "po",
                "采购.csv",
                [
                    _PO_HDR,
                    ["CG001", "品甲", "某厂", "2026-11-20 10:00:00", "10", "100", "", "10"],
                    ["CG001", "品乙", "某厂", "2026-11-20", "2", "50", "", "25"],
                    ["CG002", "品甲", "某厂", "2026-11-21", "1", "7", "已审核", "7"],
                ],
            )
        ],
    )
    assert len(out.purchase_orders) == 2
    assert out.purchase_orders["CG001"]["po_status"] == "confirmed"
    assert [ln["line_no"] for ln in out.purchase_order_lines if ln["doc_no"] == "CG001"] == [
        "PO-1",
        "PO-2",
    ]
    line = out.purchase_order_lines[0]
    assert line["trade_unit_price"] == "10.00"
    assert line["trade_qty"] == "10"
    assert Decimal(line["trade_qty"]) * Decimal(line["trade_unit_price"]) == Decimal("100.00")
    assert out.products["品甲"]["unit_cost"] == "10.00"


def test_supplements_po_void_and_unconfirmed_go_to_raw_docs(tmp_path: Path) -> None:
    out = _run_supplements(
        tmp_path,
        [
            (
                "po",
                "采购.csv",
                [
                    _PO_HDR,
                    ["CG001", "品甲", "某厂", "2026-11-20 10:00:00", "10", "100", "已作废"],
                ],
            )
        ],
    )
    assert out.purchase_orders == {}
    kinds = [kind for kind, _ in out.extra_raw_docs]
    assert "purchase_cancelled" in kinds
    assert any("未计入已确认采购" in w for w in out.warnings)
    assert "采购订货明细" not in _diag_sources(out)


def test_supplements_po_half_cent_mismatch_collapses_to_single_trade_unit(
    tmp_path: Path,
) -> None:
    out = _run_supplements(
        tmp_path,
        [("po", "采购.csv", [_PO_HDR, ["CG001", "品甲", "某厂", "2026-11-20", "3", "10", "", ""]])],
    )
    line = out.purchase_order_lines[0]
    assert line["trade_qty"] == "1"
    assert line["trade_unit_price"] == "10.00"
    assert line["base_qty"] == "3"
    assert line["trade_unit"].startswith("采购(")


_DELIVERY_HDR = ["出库单号", "源订单号", "订单类型", "状态"]


def test_supplements_delivery_header_keeps_only_live_sales_docs(tmp_path: Path) -> None:
    out = _run_supplements(
        tmp_path,
        [
            (
                "delivery",
                "出库单.csv",
                [
                    _DELIVERY_HDR,
                    ["CK001", "SO001", "销售订单", "已出库"],
                    ["CK002", "TZ001", "调拨", "已出库"],
                    ["CK003", "SO003", "销售订单", "已取消"],
                ],
            )
        ],
    )
    assert [doc["doc_no"] for _, doc in out.extra_raw_docs] == ["CK001"]
    assert out.extra_raw_docs[0][0] == "zhoupu_delivery_header"
    diag = next(d for d in out.diagnostics if d["source"] == "出库单（单头）")
    assert diag["status"] == "partial_grain"


_CM_HDR = ["客户名称", "专属员工", "片区", "渠道", "老板姓名", "手机号", "详细地址"]


def test_supplements_customer_master_strips_private_columns_and_dedups(
    tmp_path: Path,
) -> None:
    out = _run_supplements(
        tmp_path,
        [
            (
                "customer_master",
                "客户档案.csv",
                [
                    _CM_HDR,
                    ["甲店", "张三,李四", "东区", "餐饮", "王某", "13800000000", "某路1号"],
                    ["甲店", "张三", "东区", "餐饮", "王某", "13800000000", "某路1号"],
                    ["乙店", "王五", "东区", "餐饮", "赵某", "13900000000", "某路2号"],
                ],
            )
        ],
        confirmed_dates={"2026-11-01"},
    )
    assert [(a["customer_name"], a["rep_user_id"]) for a in out.assignments] == [
        ("甲店", "张三"),
        ("甲店", "李四"),
        ("乙店", "王五"),
    ]
    assert out.assignments[0]["valid_from"] == "2026-11-01"
    assert out.assignments[0]["assignment_source"] == "erp_master"
    assert all("customer_code" not in a for a in out.assignments)
    assert all(set(a) == set(out.assignments[0]) for a in out.assignments)


def test_supplements_customer_master_skips_disabled_and_blank_reps(tmp_path: Path) -> None:
    out = _run_supplements(
        tmp_path,
        [
            (
                "customer_master",
                "客户档案.csv",
                [
                    ["客户名称", "专属员工", "状态"],
                    ["甲店", "张三", "已停用"],
                    ["乙店", "-", "正常"],
                    ["丙店", "李四", "正常"],
                ],
            )
        ],
    )
    assert [a["customer_name"] for a in out.assignments] == ["丙店"]


_PL_HDR = ["商品名称", "盈亏类型", "盈亏数量（小）"]


def test_supplements_profit_loss_builds_adjust_moves_with_virtual_warehouse(
    tmp_path: Path,
) -> None:
    out = _run_supplements(
        tmp_path,
        [
            (
                "profit_loss",
                "盈亏.csv",
                [
                    ["仓库：全部"],
                    _PL_HDR,
                    ["品甲", "盘亏", "3"],
                    ["品乙", "盘盈", "2"],
                    ["合计", "盘亏", "9"],
                ],
            )
        ],
        confirmed_dates={"2026-11-30"},
    )
    assert len(out.inventory_moves) == 2
    loss, gain = out.inventory_moves
    assert loss["move_kind"] == "adjust"
    assert loss["from_warehouse"] == "全仓汇总"
    assert loss["to_warehouse"] is None
    assert loss["base_qty"] == "3"
    assert gain["to_warehouse"] == "全仓汇总"
    assert gain["from_warehouse"] is None
    assert loss["business_date"] == "2026-11-30"
    assert out.warehouses["全仓汇总"]["warehouse_type"] == "virtual"
    assert out.warehouses["全仓汇总"]["is_sellable"] is False


_FEE_HDR = ["单据类型", "费用类别", "费用金额(元)"]


def test_supplements_fee_summary_skips_total_and_zero_rows(tmp_path: Path) -> None:
    out = _run_supplements(
        tmp_path,
        [
            (
                "fee",
                "费用.csv",
                [
                    ["日期：2026-11-01 至 2026-11-30"],
                    _FEE_HDR,
                    ["费用单", "陈列费", "¥1200"],
                    ["费用单", "其他", "0"],
                    ["合计", "合计", "1200"],
                ],
            )
        ],
    )
    assert len(out.fee_items) == 1
    assert out.fee_items[0]["amount"] == "1200.00"
    assert out.fee_items[0]["business_date"] == "2026-11-30"
    assert out.fee_items[0]["doc_no"] == "ZP-FEE-2026-11-30"
    assert out.fee_items[0]["charge_type"] == "费用单 · 陈列费"


_CF_HDR = ["账户名称", "单据编号", "单据类型", "收入", "结算单位"]


def test_supplements_cashflow_payments_and_bank_receipts_dedup(tmp_path: Path) -> None:
    rows = [
        _CF_HDR,
        ["网银账户", "SK2611280001", "收款单", "500", "甲店"],
        ["网银账户", "SK2611280001", "收款单", "500", "甲店"],
        ["微信", "SK2611290002", "收款单", "300", "乙店"],
        ["现金", "Q001", "期初余额", "999", ""],
        ["现金", "Q002", "收款单", "800", "丙店"],
    ]
    out = _run_supplements(tmp_path, [("cashflow", "收支.csv", rows)])
    assert [p["doc_no"] for p in out.payments] == ["SK2611280001", "SK2611290002", "Q002"]
    assert out.payments[0]["business_date"] == "2026-11-28"
    assert out.payments[0]["amount"] == "500.00"
    assert [b["doc_no"] for b in out.bank_receipts] == ["BR-SK2611280001", "BR-SK2611290002"]
    assert out.bank_receipts[0]["amount"] == "500.00"


def test_supplements_cashflow_voided_doc_is_skipped(tmp_path: Path) -> None:
    rows = [[*_CF_HDR, "状态"], ["银行", "SK2611280009", "收款单", "100", "甲店", "已作废"]]
    out = _run_supplements(tmp_path, [("cashflow", "收支.csv", rows)])
    assert out.payments == []
    assert out.bank_receipts == []
    assert "账户收支明细" not in _diag_sources(out)


def test_supplements_header_only_docs_go_to_raw_evidence(tmp_path: Path) -> None:
    tables = [
        (
            "stock_count",
            "盘点.csv",
            [["盘点盈亏单编号", "仓库", "状态"], ["PD001", "A仓", "已审核"]],
        ),
        ("dispatch", "配送.csv", [["配送单号", "源订单号", "状态"], ["PS001", "SO001", "已签收"]]),
        ("transfer", "调拨.csv", [["商品名称", "条形码", "入库数量"], ["品甲", "X1", "5"]]),
    ]
    out = _run_supplements(tmp_path, tables)
    assert [kind for kind, _ in out.extra_raw_docs] == [
        "zhoupu_stock_count_header",
        "zhoupu_dispatch_header",
        "zhoupu_transfer_summary",
    ]
    assert out.extra_raw_docs[2][1]["sku"] == "X1"
    partial = [d for d in out.diagnostics if d["status"] == "partial_grain"]
    assert len(partial) == 3


def test_supplements_no_files_returns_zero_without_diagnostics(tmp_path: Path) -> None:
    out = _run_supplements(tmp_path, [])
    assert out.expiry_enriched == 0
    assert out.diagnostics == []
    assert out.warnings == []
    assert out.files_read_meta == []


_STORE_CSV_HDR = ["store_id", "store_name", "area", "salesperson", "status", "联系电话", "地址"]


def _stores(
    tmp_path: Path,
    *,
    csv_rows: list[list[str]] | None = None,
    jsonl_lines: list[str] | None = None,
) -> SimpleNamespace:
    out = SimpleNamespace(customers={}, rep_links=[], area_map={}, meta=[], diags=[])
    csv_files: list[Path] = []
    jsonl_files: list[Path] = []
    if csv_rows is not None:
        p = tmp_path / "stores.csv"
        _write_csv(p, csv_rows)
        csv_files.append(p)
    if jsonl_lines is not None:
        p2 = tmp_path / "stores_20261130.jsonl"
        p2.write_text("\n".join(jsonl_lines) + "\n", encoding="utf-8")
        jsonl_files.append(p2)
    out.result = load_lakala_stores_and_reps(
        std_store_csv_files=csv_files,
        jsonl_store_files=jsonl_files,
        customers=out.customers,
        rep_links_from_stores=out.rep_links,
        store_area_map=out.area_map,
        files_read_meta=out.meta,
        diagnostics=out.diags,
    )
    return out


def test_lakala_stores_csv_merges_reps_and_strips_private_columns(tmp_path: Path) -> None:
    out = _stores(
        tmp_path,
        csv_rows=[
            _STORE_CSV_HDR,
            ["S1", "甲店", "东区", "张三,李四", "正常", "13800000000", "某路1号"],
            ["S2", "乙店", "西区", "已停用", "停用", "13900000000", "某路2号"],
            ["S3", "", "西区", "王五", "正常", "", ""],
        ],
    )
    assert out.result is None
    assert list(out.customers) == ["code:S1"]
    assert out.customers["code:S1"]["name"] == "甲店"
    assert out.rep_links == [("code:S1", "张三"), ("code:S1", "李四")]
    assert out.area_map == {"code:S1": "东区"}
    assert set(out.customers["code:S1"]) <= {
        "external_code",
        "name",
        "customer_role",
        "aliases",
        "key_quality",
        "_master_named",
    }
    assert any(d["source"] == "拉卡拉门店档案（已脱敏）" for d in out.diags)


def test_lakala_stores_csv_takes_priority_over_jsonl(tmp_path: Path) -> None:
    out = _stores(
        tmp_path,
        csv_rows=[_STORE_CSV_HDR, ["S1", "甲店", "", "", "正常", "", ""]],
        jsonl_lines=['{"id": "J1", "name": "JSON店", "status": "正常"}'],
    )
    assert out.result is None
    assert list(out.customers) == ["code:S1"]
    assert any(d["source"] == "拉卡拉门店档案去重" for d in out.diags)


def test_lakala_stores_jsonl_skips_deleted_and_blank_rows(tmp_path: Path) -> None:
    lines = [
        "",
        '{"id": "J1", "code": "C1", "name": "甲店", "areaName": "南区", '
        '"staffName1": "赵六、钱七", "staffName2": "孙八", "status": "正常"}',
        '{"id": "J2", "name": "乙店", "status": "正常", "isDeleted": true}',
        '{"id": "J3", "name": "丙店", "status": "已删除"}',
        '{"id": "J4", "name": "", "status": "正常"}',
    ]
    out = _stores(tmp_path, jsonl_lines=lines)
    assert out.result is None
    assert list(out.customers) == ["code:J1"]
    assert out.rep_links == [("code:J1", "赵六"), ("code:J1", "钱七"), ("code:J1", "孙八")]
    assert out.area_map == {"code:J1": "南区"}
    meta = out.meta[0]
    assert meta["grain"] == "customer_master_jsonl"
    assert meta["raw_row_count"] == 4
    assert meta["status"] == "ok"


@pytest.mark.parametrize(
    "bad_line",
    ['{"id": "J1", "name": ', "[1, 2, 3]"],
)
def test_lakala_stores_jsonl_malformed_fails_closed(tmp_path: Path, bad_line: str) -> None:
    out = _stores(tmp_path, jsonl_lines=[bad_line])
    assert out.result is not None
    assert out.result.package is None
    assert len(out.result.pre_errors) == 1
    assert "解析失败" in out.result.pre_errors[0]


def test_lakala_stores_csv_missing_header_fails_closed(tmp_path: Path) -> None:
    out = _stores(tmp_path, csv_rows=[["foo", "bar"], ["x", "y"]])
    assert out.result is not None
    assert out.result.package is None
    assert any("未找到有效表头" in e for e in out.result.pre_errors)
    assert out.customers == {}


def test_lakala_stores_no_files_returns_none_without_diagnostics(tmp_path: Path) -> None:
    out = _stores(tmp_path)
    assert out.result is None
    assert out.diags == []
    assert out.meta == []


def _promo(
    tmp_path: Path,
    *,
    csv_rows: list[list[str]] | None = None,
    jsonl_lines: list[str] | None = None,
    customers: dict[str, dict[str, Any]] | None = None,
    rep_links: list[tuple[str, str]] | None = None,
    order_dates: set[str] | None = None,
    inv_dates: set[str] | None = None,
) -> SimpleNamespace:
    out = SimpleNamespace(
        raw_docs=[],
        assignments=[],
        meta=[],
        warnings=[],
        diags=[],
        customers=customers if customers is not None else {},
        rep_links=rep_links if rep_links is not None else [],
    )
    csv_files: list[Path] = []
    jsonl_files: list[Path] = []
    if csv_rows is not None:
        p = tmp_path / "promotions.csv"
        _write_csv(p, csv_rows)
        csv_files.append(p)
    if jsonl_lines is not None:
        p2 = tmp_path / "promotions_20261130.jsonl"
        p2.write_text("\n".join(jsonl_lines) + "\n", encoding="utf-8")
        jsonl_files.append(p2)
    out.loaded = load_lakala_promotions_and_assignments(
        std_promo_csv_files=csv_files,
        jsonl_promo_files=jsonl_files,
        customers=out.customers,
        rep_links_from_stores=out.rep_links,
        order_dates=order_dates if order_dates is not None else set(),
        inv_dates=inv_dates if inv_dates is not None else set(),
        assignments=out.assignments,
        extra_raw_docs=out.raw_docs,
        files_read_meta=out.meta,
        warnings=out.warnings,
        diagnostics=out.diags,
    )
    return out


_PROMO_HDR = ["promotion_id", "name", "type", "status", "valid_time", "expire_time", "备注"]


def test_lakala_promo_csv_keeps_only_whitelisted_fields(tmp_path: Path) -> None:
    out = _promo(
        tmp_path,
        csv_rows=[
            _PROMO_HDR,
            ["P1", "周末特惠", "满减", "进行中", "2026-11-01", "2026-11-30", "内部备注"],
        ],
    )
    assert out.loaded == 1
    kind, doc = out.raw_docs[0]
    assert kind == "lakala_promotion"
    assert doc["name"] == "周末特惠"
    assert doc["expire_time"] == "2026-11-30"
    assert "备注" not in doc
    assert any(d["source"] == "拉卡拉促销政策（只读留痕）" for d in out.diags)


def test_lakala_promo_csv_missing_header_warns_and_skips(tmp_path: Path) -> None:
    out = _promo(tmp_path, csv_rows=[["x", "y"], ["1", "2"]])
    assert out.loaded == 0
    assert out.raw_docs == []
    assert len(out.warnings) == 1
    assert "未能识别" in out.warnings[0]


def test_lakala_promo_jsonl_maps_camel_case_and_tolerates_bad_json(tmp_path: Path) -> None:
    good = (
        '{"id": "P9", "shopId": "SHOP1", "name": "限时抢购", "type": 1, "status": 2, '
        '"validTime": "2026-11-01T00:00:00Z", "expireTime": "2026-11-15T00:00:00Z"}'
    )
    out = _promo(tmp_path, jsonl_lines=[good, '{"id": "P10", '])
    assert out.loaded == 1
    assert out.raw_docs[0][1]["shop_id"] == "SHOP1"
    assert out.raw_docs[0][1]["type"] == "1"
    assert any("解析异常" in w for w in out.warnings)
    assert out.meta == []


def test_lakala_assignments_dedup_and_use_earliest_business_date(tmp_path: Path) -> None:
    customers = {
        "code:S1": {
            "external_code": "S1",
            "name": "甲店",
            "customer_role": "terminal",
            "aliases": [],
        },
        "name:乙店": {
            "external_code": "乙店",
            "name": "乙店",
            "customer_role": "terminal",
            "aliases": [],
            "key_quality": "name_fallback",
        },
    }
    rep_links = [("code:S1", "张三"), ("code:S1", "张三"), ("name:乙店", "李四")]
    out = _promo(
        tmp_path,
        customers=customers,
        rep_links=rep_links,
        order_dates={"2026-11-05", "2026-11-20"},
        inv_dates={"2026-11-03"},
    )
    assert out.loaded == 0
    assert [(a["customer_name"], a["rep_user_id"]) for a in out.assignments] == [
        ("甲店", "张三"),
        ("乙店", "李四"),
    ]
    assert out.assignments[0]["valid_from"] == "2026-11-03"
    assert out.assignments[0]["customer_code"] == "S1"
    assert "customer_code" not in out.assignments[1]
    assert all(a["assignment_source"] == "erp_master" for a in out.assignments)
    assert any(d["source"] == "门店-业务员管辖归属" for d in out.diags)


def test_lakala_assignments_without_dates_default_to_today(tmp_path: Path) -> None:
    customers = {"code:S1": {"external_code": "S1", "name": "甲店", "aliases": []}}
    year_before = str(datetime.now(UTC).year)
    out = _promo(tmp_path, customers=customers, rep_links=[("code:S1", "张三")])
    year_after = str(datetime.now(UTC).year)
    valid_from = str(out.assignments[0]["valid_from"])
    assert len(valid_from) == 10
    assert valid_from[4:5] == "-"
    assert valid_from[:4] in {year_before, year_after}


_HANDOVER_HDR = [
    "交接单号",
    "来源订单号",
    "来源行标识",
    "货号",
    "实发件数",
    "出库日期",
    "仓库名称",
    "司机电话",
]


def _handover(
    tmp_path: Path, rows: list[list[str]] | None
) -> tuple[SimpleNamespace, tuple[Any, ...]]:
    out = SimpleNamespace(
        warehouses={}, hdr={}, lines=[], meta=[], diags=[], result=None, missing=None, details=None
    )
    files: list[Path] = []
    if rows is not None:
        p = tmp_path / "交接单.csv"
        _write_csv(p, rows)
        files.append(p)
    missing, details, result = load_lakala_handover_deliveries(
        handover_files=files,
        warehouses=out.warehouses,
        deliveries_hdr=out.hdr,
        delivery_lines=out.lines,
        files_read_meta=out.meta,
        diagnostics=out.diags,
    )
    out.missing = missing
    out.details = details
    out.result = result
    return out, (missing, details, result)


def test_lakala_handover_builds_headers_lines_and_strips_pii(tmp_path: Path) -> None:
    out, ret = _handover(
        tmp_path,
        [
            _HANDOVER_HDR,
            ["JJ001", "SO001", "L1", "SKU1", "12", "2026-11-20", "A仓", "13800000000"],
            ["JJ001", "SO001", "L2", "SKU2", "3", "2026-11-20", "A仓", ""],
            ["JJ002", "SO002", "L1", "SKU3", "5", "20261121", "", ""],
        ],
    )
    assert ret[2] is None
    assert ret[0] == 0
    assert out.hdr["JJ001"]["business_date"] == "2026-11-20"
    assert out.hdr["JJ001"]["posted_at"] == "2026-11-20T12:00:00+08:00"
    assert out.hdr["JJ001"]["warehouse_name"] == "A仓"
    assert out.hdr["JJ002"]["business_date"] == "2026-11-21"
    assert out.hdr["JJ002"]["warehouse_name"] is None
    assert [ln["line_no"] for ln in out.lines] == ["L1", "L2", "L1"]
    assert out.lines[0]["base_qty"] == "12"
    assert out.lines[0]["order_line_no"] == "L1"
    assert out.lines[0]["signed_base_qty"] is None
    assert "司机电话" not in out.lines[0]
    assert out.warehouses["A仓"]["name"] == "A仓"
    diag = next(d for d in out.diags if d["source"] == "仓库另附交接单")
    assert diag["status"] == "partial_grain"
    assert "1 张缺仓库字段" in diag["detail"]


def test_lakala_handover_missing_or_bad_qty_and_bad_date_are_skipped(tmp_path: Path) -> None:
    out, ret = _handover(
        tmp_path,
        [
            _HANDOVER_HDR,
            ["JJ003", "", "", "SKU9", "", "2026-11-20", "A仓", ""],
            ["JJ004", "", "", "SKU8", "abc", "2026-11-20", "A仓", ""],
            ["JJ005", "", "", "SKU7", "2", "not-a-date", "A仓", ""],
            ["", "", "", "SKU6", "2", "2026-11-20", "A仓", ""],
        ],
    )
    assert ret[2] is None
    assert ret[0] == 2
    assert ret[1] == ["JJ003/SKU9", "JJ004/SKU8"]
    assert out.hdr == {}
    assert out.lines == []
    assert out.diags[0]["status"] == "missing_table"


def test_lakala_handover_same_doc_date_conflict_fails_closed(tmp_path: Path) -> None:
    out, ret = _handover(
        tmp_path,
        [
            _HANDOVER_HDR,
            ["JJ010", "SO001", "L1", "SKU1", "1", "2026-11-20", "A仓", ""],
            ["JJ010", "SO002", "L1", "SKU1", "1", "2026-11-21", "A仓", ""],
        ],
    )
    assert ret[2] is not None
    assert ret[2].package is None
    assert any("不同出库日期冲突" in e for e in ret[2].pre_errors)
    assert len(out.lines) == 1


def test_lakala_handover_conflicting_source_orders_clear_link(tmp_path: Path) -> None:
    out, ret = _handover(
        tmp_path,
        [
            _HANDOVER_HDR,
            ["JJ011", "SO001", "L1", "SKU1", "1", "2026-11-20", "A仓", ""],
            ["JJ011", "SO002", "L2", "SKU2", "1", "2026-11-20", "A仓", ""],
            ["JJ011", "", "", "SKU3", "1", "2026-11-20", "A仓", ""],
        ],
    )
    assert ret[2] is None
    assert len(out.lines) == 3
    assert out.lines[2]["line_no"] == "3"
    assert out.hdr["JJ011"]["sales_order_doc"] is None
    assert out.diags[0]["status"] == "ok"


def test_lakala_handover_missing_header_fails_closed_and_no_file_is_missing_table(
    tmp_path: Path,
) -> None:
    out, ret = _handover(tmp_path, [["foo", "bar"], ["x", "y"]])
    assert ret[2] is not None
    assert ret[2].package is None
    assert any("未找到有效业务表头" in e for e in ret[2].pre_errors)
    assert out.lines == []

    out2, ret2 = _handover(tmp_path, None)
    assert ret2 == (0, [], None)
    assert out2.diags[0]["status"] == "missing_table"


_LK_AR_HDR = ["customer_name", "balance", "snapshot_date", "bucket_0_30", "overdue_1_30"]


def _ar_ap(
    tmp_path: Path,
    *,
    ar_rows: list[list[str]] | None = None,
    ar_name: str = "应收20261130.csv",
    ap_rows: list[list[str]] | None = None,
    ap_name: str = "应付_2026-11-30.csv",
) -> SimpleNamespace:
    out = SimpleNamespace(customers={}, ar=[], ap=[], meta=[], diags=[], result=None)
    ar_files: list[Path] = []
    ap_files: list[Path] = []
    if ar_rows is not None:
        p = tmp_path / ar_name
        _write_csv(p, ar_rows)
        ar_files.append(p)
    if ap_rows is not None:
        p2 = tmp_path / ap_name
        _write_csv(p2, ap_rows)
        ap_files.append(p2)
    out.result = load_lakala_ar_ap_snapshots(
        ar_files=ar_files,
        ap_files=ap_files,
        customers=out.customers,
        ar_snapshots=out.ar,
        ap_snapshots=out.ap,
        files_read_meta=out.meta,
        diagnostics=out.diags,
    )
    return out


def test_lakala_ar_ap_nominal_flow_uses_row_date_then_filename_date(tmp_path: Path) -> None:
    out = _ar_ap(
        tmp_path,
        ar_rows=[
            _LK_AR_HDR,
            ["甲店", "¥1000.50", "2026-11-30", "600", "10"],
            ["乙店", "200", "2026-11-30T16:30:00Z", "", ""],
        ],
        ap_rows=[["supplier_name", "balance"], ["某厂", "5000"], ["乙厂", "-300"]],
    )
    assert out.result is None
    assert len(out.ar) == 2
    assert out.ar[0]["balance"] == "1000.50"
    assert out.ar[0]["bucket_0_30"] == "600.00"
    assert out.ar[0]["overdue_1_30"] == "10.00"
    assert out.ar[0]["snapshot_scope"] == "unknown"
    assert out.ar[1]["snapshot_date"] == "2026-12-01"
    assert len(out.ap) == 2
    assert out.ap[0]["snapshot_date"] == "2026-11-30"
    assert out.ap[1]["balance"] == "-300.00"
    assert [d["source"] for d in out.diags] == ["拉卡拉客户应收账龄表", "拉卡拉供应商应付到期表"]
    assert "4700.00" in out.diags[1]["detail"]


def test_lakala_ar_missing_balance_marks_scope_unknown_not_error(tmp_path: Path) -> None:
    out = _ar_ap(tmp_path, ar_rows=[_LK_AR_HDR, ["甲店", "100", "2026-11-30", "", ""]])
    out.ar[0]["snapshot_scope"] = "full"
    out2 = _ar_ap(
        tmp_path,
        ar_rows=[_LK_AR_HDR, ["甲店", "100", "2026-11-30", "", ""], ["乙店", "", "", "", ""]],
    )
    assert out2.result is None
    assert len(out2.ar) == 1
    assert out2.ar[0]["snapshot_scope"] == "unknown"
    assert out.ar[0]["snapshot_scope"] == "full"


def test_lakala_ap_missing_supplier_marks_scope_unknown_not_error(tmp_path: Path) -> None:
    out = _ar_ap(
        tmp_path,
        ap_rows=[["supplier_name", "balance"], ["某厂", "5000"], ["", "100"]],
    )
    assert out.result is None
    assert len(out.ap) == 1
    assert out.ap[0]["snapshot_scope"] == "unknown"


@pytest.mark.parametrize(
    ("row", "fragment"),
    [
        (["甲店", "abc", "2026-11-30", "", ""], "甲店"),
        (["甲店", "100", "2026-11-30", "abc", ""], "bucket_0_30"),
        (["甲店", "100", "2026-11-30", "-5", ""], "bucket_0_30"),
    ],
)
def test_lakala_ar_bad_rows_fail_closed(
    tmp_path: Path, row: list[str], fragment: str
) -> None:
    out = _ar_ap(tmp_path, ar_rows=[_LK_AR_HDR, ["乙店", "100", "2026-11-30", "", ""], row])
    assert out.result is not None
    assert out.result.package is None
    assert len(out.result.pre_errors) == 1
    assert "Fail-Closed" in out.result.pre_errors[0]
    assert fragment in out.result.pre_errors[0]
    assert len(out.ar) == 1


def test_lakala_ar_duplicate_same_day_customer_and_missing_date_fail_closed(
    tmp_path: Path,
) -> None:
    dup = _ar_ap(
        tmp_path,
        ar_rows=[
            _LK_AR_HDR,
            ["甲店", "100", "2026-11-30", "", ""],
            ["甲店", "200", "20261130", "", ""],
        ],
    )
    assert dup.result is not None
    assert "同日重复客户" in dup.result.pre_errors[0]

    nodate = _ar_ap(
        tmp_path,
        ar_rows=[_LK_AR_HDR, ["甲店", "100", "", "", ""]],
        ar_name="应收.csv",
    )
    assert nodate.result is not None
    assert "缺截止日期" in nodate.result.pre_errors[0]
    assert nodate.ar == []


def test_lakala_ap_bad_amount_and_duplicate_supplier_fail_closed(tmp_path: Path) -> None:
    bad = _ar_ap(tmp_path, ap_rows=[["supplier_name", "balance"], ["某厂", "x1"]])
    assert bad.result is not None
    assert "Fail-Closed" in bad.result.pre_errors[0]
    assert bad.ap == []

    dup = _ar_ap(
        tmp_path,
        ap_rows=[["supplier_name", "balance"], ["某厂", "100"], ["某厂", "200"]],
    )
    assert dup.result is not None
    assert "同日重复供应商" in dup.result.pre_errors[0]
    assert len(dup.ap) == 1


def test_lakala_ar_ap_missing_headers_fail_closed(tmp_path: Path) -> None:
    out = _ar_ap(tmp_path, ar_rows=[["foo", "bar"], ["x", "y"]])
    assert out.result is not None
    assert any("未找到有效业务表头" in e for e in out.result.pre_errors)
    assert out.ar == []

    out2 = _ar_ap(tmp_path, ap_rows=[["foo", "bar"], ["x", "y"]])
    assert out2.result is not None
    assert any("未找到有效业务表头" in e for e in out2.result.pre_errors)
    assert out2.ap == []


def test_lakala_ar_ap_no_files_returns_none_without_diagnostics(tmp_path: Path) -> None:
    out = _ar_ap(tmp_path)
    assert out.result is None
    assert out.diags == []
    assert out.meta == []
