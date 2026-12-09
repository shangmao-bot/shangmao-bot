"""导入器单测：数字解析 Fail-Closed、幂等重导、回补窗口差异。"""

from __future__ import annotations

import pytest

from shangmao.ingest.standard_package import PackageContractError, StandardPackage
from shangmao.ingest.tabular_importer import (
    ImportRejected,
    import_package,
    parse_cents,
    parse_qty,
)

pytestmark = pytest.mark.unit


class TestNumberParsing:
    def test_thousands_separator(self):
        assert parse_cents("1,234.56") == 123456

    def test_plain_decimal(self):
        assert parse_cents("0.01") == 1
        assert parse_cents("99.995") == 10000  # 99.995 元 -> 9999.5 分，ROUND_HALF_UP -> 10000

    def test_percent_rejected_in_qty(self):
        with pytest.raises(ImportRejected):
            parse_qty("12.5%")

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), "NaN", "Infinity"])
    def test_nan_inf_rejected(self, bad):
        with pytest.raises(ImportRejected):
            parse_cents(bad)

    def test_garbage_rejected(self):
        with pytest.raises(ImportRejected):
            parse_cents("一百块")


def _pkg(tenant: str, batch_hash: str, amount: str = "100.00") -> StandardPackage:
    return StandardPackage(
        tenant_id=tenant,
        batch_hash=batch_hash,
        data_cutoff_at="2026-11-24T23:59:59+08:00",
        exporter_name="test",
        tables={
            "customers": [{"external_code": "C1", "name": "客户甲", "customer_role": "terminal"}],
            "products": [{"sku": "A", "name": "商品A", "base_category": "乳品"}],
            "sales_orders": [{"doc_no": "S-1", "business_date": "2026-11-02",
                              "customer_name": "客户甲"}],
            "sales_order_lines": [{"doc_no": "S-1", "sku": "A", "trade_unit": "箱",
                                   "trade_qty": "1", "trade_unit_price": amount,
                                   "base_unit": "瓶", "base_qty": "12"}],
        },
    )


class TestIdempotency:
    def test_same_batch_hash_reimport_skipped(self, seed):
        with seed.session() as s:
            first = import_package(s, _pkg(seed.tenant_id, "h-1"))
            s.commit()
        with seed.session() as s:
            second = import_package(s, _pkg(seed.tenant_id, "h-1"))
            s.commit()
        assert second.skipped_as_duplicate
        assert second.batch_id == first.batch_id
        with seed.session() as s:
            cnt = s.execute(
                __import__("sqlalchemy").text(
                    "SELECT count(*) FROM std_sales_orders WHERE tenant_id = :t"
                ),
                {"t": seed.tenant_id},
            ).scalar()
            assert cnt == 1

    def test_backfill_window_diff_detected(self, seed):
        with seed.session() as s:
            import_package(s, _pkg(seed.tenant_id, "h-2", "100.00"))
            s.commit()
        changed = _pkg(seed.tenant_id, "h-3", "120.00")
        with seed.session() as s:
            summary = import_package(s, changed)
            s.commit()
        assert any("S-1" in d for d in summary.backfill_diffs)


class TestContract:
    def test_unknown_table_rejected(self, seed):
        pkg = _pkg(seed.tenant_id, "h-9")
        pkg.tables["hack_table"] = [{"a": 1}]
        with seed.session() as s, pytest.raises(PackageContractError):
            import_package(s, pkg)

    def test_missing_required_column_rejected(self, seed):
        pkg = _pkg(seed.tenant_id, "h-10")
        pkg.tables["customers"] = [{"external_code": "C1", "name": "缺角色"}]  # type: ignore[list-item]
        with seed.session() as s, pytest.raises(PackageContractError):
            import_package(s, pkg)

    def test_nan_in_line_rejects_whole_package(self, seed):
        pkg = _pkg(seed.tenant_id, "h-11")
        pkg.tables["sales_order_lines"][0]["trade_unit_price"] = float("nan")  # type: ignore[index]
        with seed.session() as s, pytest.raises(ImportRejected):
            import_package(s, pkg)

    def test_duplicate_header_in_same_batch_rejected(self, seed):
        pkg = _pkg(seed.tenant_id, "h-dup-hdr")
        pkg.tables["warehouses"] = [{"name": "主仓", "warehouse_type": "main"}]
        pkg.tables["deliveries"] = [
            {"doc_no": "CK-101", "business_date": "2026-11-02", "warehouse_name": "主仓"},
            {"doc_no": "CK-101", "business_date": "2026-11-02", "warehouse_name": "主仓"},
        ]
        pkg.tables["delivery_lines"] = [
            {"doc_no": "CK-101", "line_no": "1", "sku": "A", "base_qty": "8"},
            {"doc_no": "CK-101", "line_no": "2", "sku": "A", "base_qty": "4"},
        ]
        with seed.session() as s, pytest.raises(ImportRejected, match="CK-101"):
            import_package(s, pkg)


class TestEmptyHeaderRepair:
    def test_empty_delivery_header_repaired_without_losing_trace_or_doubling(self, seed):
        from sqlalchemy import text

        t = seed.tenant_id
        # 1. 模拟历史缺陷留下的“有单头无明细”旧批次
        header_only = StandardPackage(
            tenant_id=t,
            batch_hash="h-empty-hdr-1",
            data_cutoff_at="2026-11-24T23:59:59+08:00",
            exporter_name="test",
            tables={
                "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                "deliveries": [
                    {"doc_no": "CK-101", "business_date": "2026-10-05", "warehouse_name": "主仓"}
                ],
                "delivery_lines": [],
            },
        )
        with seed.session() as s, s.begin():
            s1 = import_package(s, header_only)
            assert s1.batch_id > 0

        # 2. 导入纠正批次：同单号带 2 条明细 -> 补录成功、保留原批次、写纠正留痕
        repair_pkg = StandardPackage(
            tenant_id=t,
            batch_hash="h-repair-2",
            data_cutoff_at="2026-11-24T23:59:59+08:00",
            exporter_name="test",
            tables={
                "products": [
                    {"sku": "0008", "name": "清茶", "base_category": "茶"},
                    {"sku": "0062", "name": "米饼", "base_category": "零食"},
                ],
                "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                "deliveries": [
                    {"doc_no": "CK-101", "business_date": "2026-10-05", "warehouse_name": "主仓"}
                ],
                "delivery_lines": [
                    {"doc_no": "CK-101", "line_no": "1", "sku": "0008", "base_qty": "8"},
                    {"doc_no": "CK-101", "line_no": "2", "sku": "0062", "base_qty": "4"},
                ],
            },
        )
        with seed.session() as s, s.begin():
            s2 = import_package(s, repair_pkg)
            assert len(s2.repaired_docs) == 1
            assert s2.repaired_docs[0]["doc_no"] == "CK-101"
            assert s2.repaired_docs[0]["prior_batch_id"] == s1.batch_id
            assert s2.repaired_docs[0]["repaired_line_count"] == 2

            # 3. 再次以新 hash 重导，绝不翻倍
            repair_pkg.batch_hash = "h-repair-3-new-hash"
            s3 = import_package(s, repair_pkg)
            assert s3.repaired_docs == []

            total_qty = s.scalar(
                text(
                    "SELECT SUM(dl.base_qty) FROM std_delivery_lines dl"
                    " JOIN std_deliveries d ON d.delivery_id = dl.delivery_id"
                    " WHERE d.tenant_id = :t AND d.doc_no = 'CK-101'"
                ),
                {"t": t},
            )
            corrected_at = s.scalar(
                text(
                    "SELECT corrected_at FROM std_deliveries"
                    " WHERE tenant_id = :t AND doc_no = 'CK-101'"
                ),
                {"t": t},
            )
            corr_raw = s.scalar(
                text(
                    "SELECT COUNT(*) FROM raw_documents"
                    " WHERE tenant_id = :t AND doc_type = 'batch_correction'"
                    "   AND payload->>'doc_no' = 'CK-101'"
                ),
                {"t": t},
            )
            assert total_qty == 12
            assert corrected_at is not None
            assert corr_raw == 1
