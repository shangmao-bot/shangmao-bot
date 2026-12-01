"""WO-39 单元测试：适配器统一文件收集去重与《财务批次对账签收单》渲染。"""

from __future__ import annotations

from pathlib import Path

from shangmao.connectors.adapters import (
    collect_unique_files,
    render_finance_signoff_markdown,
)


def test_wo39_collect_unique_files_deduplicates_overlapping_globs(tmp_path: Path) -> None:
    (tmp_path / "访销退单.csv").write_text("a\n", encoding="utf-8")
    (tmp_path / "团队日报与拜访.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "访销退单.csv").write_text("b\n", encoding="utf-8")

    got_ret = collect_unique_files(tmp_path, ("*访销退单*.csv", "*退单*.csv"))
    assert [p.name for p in got_ret] == ["访销退单.csv"]

    got_visit = collect_unique_files(tmp_path, ("*拜访*.json", "*日报*.json"))
    assert [p.name for p in got_visit] == ["团队日报与拜访.json"]


def test_wo39_render_finance_signoff_markdown_reconciled_and_pending() -> None:
    pending_report = {
        "connector_id": "generic-l1-erp",
        "tenant_id": "t-1",
        "dry_run": False,
        "generated_at": "2026-10-15T10:00:00+00:00",
        "contract_status": "passed_with_quarantine",
        "quarantine_summary": {"quarantined_rows": 1, "batch_id": 1},
        "reconciliation_receipt": {
            "vendor": "generic-l1-erp",
            "account_name": "合成商户",
            "business_date_range": {"min_date": "2026-10-15", "max_date": "2026-10-15"},
            "data_cutoff_at": "2026-10-15T10:00:00+00:00",
            "files_read": [
                {
                    "file": "sales_order_lines.csv",
                    "sheet_name": None,
                    "grain": "sales_order_line",
                    "raw_row_count": 2,
                    "status": "ok",
                }
            ],
            "source_totals": {
                "integrity_status": "integrity_unverified",
                "control_sales_amount_yuan": "80.00",
            },
            "coverage_and_gaps": {"missing_pages": [], "missing_tables": []},
            "db_reconciliation": {
                "batch_id": 1,
                "status": "duplicate_batch_skipped_with_pending_quarantine",
                "skipped_as_duplicate": True,
                "expected_rows_per_table": {"sales_order_lines": 2},
                "raw_rows_per_table": {"sales_order_lines": 2},
                "loaded_rows_per_table": {"sales_order_lines": 1},
                "quarantined_rows_per_table": {"sales_order_lines": 1},
                "pending_quarantined_rows": 1,
                "variance_per_table": {"sales_order_lines": 1},
                "unexplained_variance_per_table": {"sales_order_lines": 0},
                "variance_rows": 1,
                "reconciled": False,
            },
        },
    }
    md_pending = render_finance_signoff_markdown(pending_report)
    assert "# 财务批次对账签收单" in md_pending
    assert "未核平（含 1 行待核挂起" in md_pending
    assert "`sales_order_lines` | 2 | 2 | 1 | 1 | 1 | 0" in md_pending

    ok_report = {
        "connector_id": "lakala-yunzhanggui",
        "tenant_id": "t-2",
        "dry_run": False,
        "generated_at": "2026-10-12T10:00:00+00:00",
        "contract_status": "passed",
        "quarantine_summary": {"quarantined_rows": 0, "batch_id": 2},
        "reconciliation_receipt": {
            "vendor": "拉卡拉",
            "account_name": "拉卡拉测试",
            "source_totals": {
                "integrity_status": "verified",
                "official_control_total": 12.0,
                "official_control_check": {"status": "matched", "matched": True},
            },
            "coverage_and_gaps": {"missing_pages": [], "missing_tables": []},
            "db_reconciliation": {
                "batch_id": 2,
                "status": "reconciled",
                "skipped_as_duplicate": False,
                "expected_rows_per_table": {"sales_orders": 1, "deliveries": 1},
                "raw_rows_per_table": {"sales_orders": 1, "deliveries": 1},
                "loaded_rows_per_table": {"sales_orders": 1, "deliveries": 1},
                "quarantined_rows_per_table": {},
                "pending_quarantined_rows": 0,
                "variance_per_table": {"sales_orders": 0, "deliveries": 0},
                "unexplained_variance_per_table": {"sales_orders": 0, "deliveries": 0},
                "variance_rows": 0,
                "reconciled": True,
            },
        },
    }
    md_ok = render_finance_signoff_markdown(ok_report)
    assert "已核平（零差额、零待核挂起" in md_ok
