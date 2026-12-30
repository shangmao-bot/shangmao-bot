"""Phase 4 通用入库层与跨模块端到端 PG16 契约测试（ING-01, ING-07, ING-08, ING-12, ING-19）。"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import text

from shangmao.config import template_dir
from shangmao.connectors.adapters.lakala import load_lakala_package
from shangmao.connectors.manifest import load_manifest
from shangmao.ingest.source_reader import SourceMapping, load_mapping, read_package
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import (
    ImportRejected,
    _detect_backfill_diffs,
    import_package,
)
from shangmao.reconcile.freeze import freeze_period
from shangmao.reconcile.metrics import net_sales_cents

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_pkg(
    tenant_id: str, batch_hash: str, tables: dict, *, coverage: list | None = None
) -> StandardPackage:
    return StandardPackage(
        tenant_id=tenant_id,
        batch_hash=batch_hash,
        data_cutoff_at="2026-01-31T23:59:59+08:00",
        exporter_name="p4-contract",
        tables=tables,
        coverage=coverage or [],
    )


def test_ing01_reimport_pending_upgrade_line_update_append_and_freeze(
    seed, tmp_path: Path
) -> None:
    t = seed.tenant_id
    base_tables = {
        "customers": [{"name": "甲店", "external_code": "C1", "customer_role": "terminal"}],
        "products": [
            {"sku": "SKU-1", "name": "可乐", "base_category": "饮品"},
            {"sku": "SKU-2", "name": "雪碧", "base_category": "饮品"},
        ],
    }
    pkg1 = _make_pkg(
        t,
        "p4-ing01-b1",
        {
            **base_tables,
            "sales_orders": [
                {
                    "doc_no": "XS-101",
                    "business_date": "2026-01-05",
                    "customer_name": "甲店",
                    "order_status": "pending_confirmation",
                }
            ],
            "sales_order_lines": [
                {
                    "doc_no": "XS-101",
                    "line_no": "1",
                    "sku": "SKU-1",
                    "trade_unit": "箱",
                    "trade_qty": "1",
                    "trade_unit_price": "50.00",
                    "base_unit": "箱",
                    "base_qty": "1",
                }
            ],
        },
    )
    with seed.session() as s, s.begin():
        import_package(s, pkg1)
        assert net_sales_cents(s, t, "2026-01-01", "2026-01-31") == 0

    # 再导转正为 confirmed + 改价(50->60) + 追加第2行(SKU-2=40)
    pkg2 = _make_pkg(
        t,
        "p4-ing01-b2",
        {
            **base_tables,
            "sales_orders": [
                {
                    "doc_no": "XS-101",
                    "business_date": "2026-01-05",
                    "customer_name": "甲店",
                    "order_status": "confirmed",
                }
            ],
            "sales_order_lines": [
                {
                    "doc_no": "XS-101",
                    "line_no": "1",
                    "sku": "SKU-1",
                    "trade_unit": "箱",
                    "trade_qty": "1",
                    "trade_unit_price": "60.00",
                    "base_unit": "箱",
                    "base_qty": "1",
                },
                {
                    "doc_no": "XS-101",
                    "line_no": "2",
                    "sku": "SKU-2",
                    "trade_unit": "箱",
                    "trade_qty": "1",
                    "trade_unit_price": "40.00",
                    "base_unit": "箱",
                    "base_qty": "1",
                },
            ],
        },
        coverage=[
            {
                "domain": domain,
                "business_date": f"2026-01-{day:02d}",
                "status": "complete",
                "reason": "verified",
            }
            for domain in ("sales_lines", "returns")
            for day in range(1, 32)
        ],
    )
    with seed.session() as s, s.begin():
        import_package(s, pkg2)
        assert net_sales_cents(s, t, "2026-01-01", "2026-01-31") == 10000
        # _detect_backfill_diffs 按行对比不误报第 1 行与第 2 行混比较
        diffs = _detect_backfill_diffs(
            s,
            t,
            "sales_order_lines",
            [
                {
                    "doc_no": "XS-101",
                    "line_no": "1",
                    "sku": "SKU-1",
                    "trade_qty": "1",
                    "trade_unit_price": "60.00",
                    "base_qty": "1",
                },
                {
                    "doc_no": "XS-101",
                    "line_no": "2",
                    "sku": "SKU-2",
                    "trade_qty": "1",
                    "trade_unit_price": "40.00",
                    "base_qty": "1",
                },
            ],
            "doc_no",
        )
        assert diffs == []

    # 冻结期间禁止改行
    with seed.session() as s, s.begin():
        freeze_period(
            s,
            t,
            "net_sales",
            "2026-01",
            "2026-01-01",
            "2026-02-01",
            "2026-01-31T23:59:59+08:00",
        )
    pkg3 = _make_pkg(
        t,
        "p4-ing01-b3",
        {
            **base_tables,
            "sales_orders": [
                {
                    "doc_no": "XS-101",
                    "business_date": "2026-01-05",
                    "customer_name": "甲店",
                    "order_status": "confirmed",
                }
            ],
            "sales_order_lines": [
                {
                    "doc_no": "XS-101",
                    "line_no": "1",
                    "sku": "SKU-1",
                    "trade_unit": "箱",
                    "trade_qty": "1",
                    "trade_unit_price": "99.00",
                    "base_unit": "箱",
                    "base_qty": "1",
                }
            ],
        },
    )
    with pytest.raises(ImportRejected, match="已结账冻结"), seed.session() as s, s.begin():
        import_package(s, pkg3, allow_confirmed_update=True)

    # 多行无显式 line_no（file_ordinal）confirmed 订单：
    # 1) allow_confirmed_update=False：更新与追加均对称拒绝，diff 仅报第2行
    # 2) allow_confirmed_update=True（含 import_existing_bundle）：正确落库并留痕
    import csv as _csv

    from shangmao.connectors.auto_fetch import import_existing_bundle
    from shangmao.ingest.tabular_importer import _pack_subcent_price

    # ING-12: 负单价厘级守恒保留符号
    assert _pack_subcent_price("箱", Decimal("3"), "-1.234") == ("结算(箱)", Decimal("1"), -370)
    assert _pack_subcent_price("箱", Decimal("-3"), "-1.234") == ("结算(箱)", Decimal("-1"), -370)

    bundle_cols = [
        "order_id",
        "order_date",
        "store_id",
        "store_name",
        "sku_id",
        "sku_name",
        "quantity",
        "unit_price",
        "amount",
    ]
    bundle_cf1 = tmp_path / "cf1_b1"
    bundle_cf1.mkdir(parents=True, exist_ok=True)
    with (bundle_cf1 / "sales.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        w = _csv.writer(fh)
        w.writerow(bundle_cols)
        w.writerow(["CF-1", "2026-02-05", "S1", "甲店", "SKU-1", "可乐", "1", "200.00", "200.00"])
        w.writerow(["CF-1", "2026-02-05", "S1", "甲店", "SKU-2", "雪碧", "1", "300.00", "300.00"])

    with seed.session() as s:
        res_cf1 = import_existing_bundle(
            bundle_cf1, system="zksr_b2b", tenant_id=t, session=s, allow_blocked=True
        )
        assert res_cf1.ok is True
        assert net_sales_cents(s, t, "2026-02-01", "2026-02-28") == 50000

    bundle_cf2 = tmp_path / "cf1_b2"
    bundle_cf2.mkdir(parents=True, exist_ok=True)
    with (bundle_cf2 / "sales.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        w = _csv.writer(fh)
        w.writerow(bundle_cols)
        w.writerow(["CF-1", "2026-02-05", "S1", "甲店", "SKU-1", "可乐", "1", "200.00", "200.00"])
        w.writerow(["CF-1", "2026-02-05", "S1", "甲店", "SKU-2", "雪碧", "1", "400.00", "400.00"])
        w.writerow(["CF-1", "2026-02-05", "S1", "甲店", "SKU-1", "可乐", "1", "50.00", "50.00"])

    from shangmao.connectors.adapters.dealer_bundle import (
        build_standard_package_from_dealer_bundle,
    )

    conv_cf2 = build_standard_package_from_dealer_bundle(
        bundle_cf2, tenant_id=t, source_system="zksr_b2b", allow_blocked=True
    )
    with seed.session() as s, s.begin():
        sum_no_upd = import_package(s, conv_cf2.package, allow_confirmed_update=False)
        # 仅第 2 行变化，第 1 行不误报；第 3 行追加也与更新对称拦截
        assert any("CF-1#2" in d for d in sum_no_upd.backfill_diffs)
        assert not any("CF-1#1" in d for d in sum_no_upd.backfill_diffs)
        assert net_sales_cents(s, t, "2026-02-01", "2026-02-28") == 50000

    # 用新 batch_hash 经生产入口 import_existing_bundle(..., allow_confirmed_update=True) 回补落地
    (bundle_cf2 / "extra_note.txt").write_text("apply", encoding="utf-8")
    bundle_cf2_apply = tmp_path / "cf1_b2_apply"
    bundle_cf2_apply.mkdir(parents=True, exist_ok=True)
    ts_upd = "2026-02-05 10:00:01"
    with (bundle_cf2_apply / "sales.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        w = _csv.writer(fh)
        w.writerow([*bundle_cols, "submit_time"])
        w.writerow(
            ["CF-1", "2026-02-05", "S1", "甲店", "SKU-1", "可乐", "1", "200.00", "200.00", ts_upd]
        )
        w.writerow(
            ["CF-1", "2026-02-05", "S1", "甲店", "SKU-2", "雪碧", "1", "400.00", "400.00", ts_upd]
        )
        w.writerow(
            ["CF-1", "2026-02-05", "S1", "甲店", "SKU-1", "可乐", "1", "50.00", "50.00", ts_upd]
        )

    with seed.session() as s:
        res_apply = import_existing_bundle(
            bundle_cf2_apply,
            system="zksr_b2b",
            tenant_id=t,
            session=s,
            allow_blocked=True,
            allow_confirmed_update=True,
        )
        assert res_apply.ok is True
        assert net_sales_cents(s, t, "2026-02-01", "2026-02-28") == 65000
        corr_at = s.execute(
            text(
                "SELECT corrected_at FROM std_sales_orders"
                " WHERE tenant_id = :t AND doc_no = 'CF-1'"
            ),
            {"t": t},
        ).scalar()
        assert corr_at is not None
        audit_cnt = s.execute(
            text(
                "SELECT COUNT(*) FROM raw_documents"
                " WHERE tenant_id = :t AND doc_type = 'order_reimport_update'"
            ),
            {"t": t},
        ).scalar()
        assert int(audit_cnt or 0) >= 1

    # 已确认单头金额 header_order_amount 仅在 allow_confirmed_update=True 时更新
    pkg_hdr_1 = _make_pkg(
        t,
        "p4-ing01-hdr-1",
        {
            **base_tables,
            "sales_orders": [
                {
                    "doc_no": "HDR-1",
                    "business_date": "2026-02-10",
                    "customer_name": "甲店",
                    "order_status": "confirmed",
                    "header_order_amount": "100.00",
                }
            ],
            "sales_order_lines": [
                {
                    "doc_no": "HDR-1",
                    "line_no": "1",
                    "sku": "SKU-1",
                    "trade_unit": "箱",
                    "trade_qty": "1",
                    "trade_unit_price": "100.00",
                    "base_unit": "箱",
                    "base_qty": "1",
                }
            ],
        },
    )
    pkg_hdr_2 = _make_pkg(
        t,
        "p4-ing01-hdr-2",
        {
            **base_tables,
            "sales_orders": [
                {
                    "doc_no": "HDR-1",
                    "business_date": "2026-02-10",
                    "customer_name": "甲店",
                    "order_status": "confirmed",
                    "header_order_amount": "120.00",
                }
            ],
            "sales_order_lines": [
                {
                    "doc_no": "HDR-1",
                    "line_no": "1",
                    "sku": "SKU-1",
                    "trade_unit": "箱",
                    "trade_qty": "1",
                    "trade_unit_price": "120.00",
                    "base_unit": "箱",
                    "base_qty": "1",
                }
            ],
        },
    )
    with seed.session() as s, s.begin():
        import_package(s, pkg_hdr_1)
        import_package(s, pkg_hdr_2, allow_confirmed_update=True)
        hdr_amt_upd = s.execute(
            text(
                "SELECT header_order_amount_cents FROM std_sales_orders"
                " WHERE tenant_id = :t AND doc_no = 'HDR-1'"
            ),
            {"t": t},
        ).scalar()
        assert hdr_amt_upd == 12000


def test_ing07_ing08_ing12_ing19_db_invariants(seed, tmp_path: Path) -> None:
    t = seed.tenant_id

    # ING-07: 字符串 "否"/"false"/"0" 不得转成 True
    pkg_bool = _make_pkg(
        t,
        "p4-ing07",
        {
            "customers": [{"name": "甲店", "external_code": "C1", "customer_role": "terminal"}],
            "products": [{"sku": "SKU-1", "name": "可乐", "base_category": "饮品"}],
            "sales_orders": [
                {
                    "doc_no": "SO-B1",
                    "business_date": "2026-01-05",
                    "customer_name": "甲店",
                    "is_reversal": "否",
                }
            ],
            "sales_order_lines": [
                {
                    "doc_no": "SO-B1",
                    "line_no": "1",
                    "sku": "SKU-1",
                    "trade_unit": "件",
                    "trade_qty": "10",
                    "trade_unit_price": "0.125",
                    "base_unit": "件",
                    "base_qty": "10",
                    "is_free_gift": "否",
                },
                {
                    "doc_no": "SO-B1",
                    "line_no": "2",
                    "sku": "SKU-1",
                    "trade_unit": "颗",
                    "trade_qty": "2400",
                    "trade_unit_price": "0.125",
                    "base_unit": "颗",
                    "base_qty": "2400",
                    "is_free_gift": "false",
                },
            ],
        },
    )
    with seed.session() as s, s.begin():
        import_package(s, pkg_bool)
        # Line1: 10*0.125=1.25 (125分), Line2: 2400*0.125=300.00 (30000分) -> ING-12 0分误差
        assert net_sales_cents(s, t, "2026-01-01", "2026-01-31") == 30125

    # ING-07 非法布尔报错
    pkg_bad_bool = _make_pkg(
        t,
        "p4-ing07-bad",
        {
            "customers": [{"name": "甲店", "external_code": "C1", "customer_role": "terminal"}],
            "products": [{"sku": "SKU-1", "name": "可乐", "base_category": "饮品"}],
            "sales_orders": [
                {
                    "doc_no": "SO-B2",
                    "business_date": "2026-01-05",
                    "customer_name": "甲店",
                    "is_reversal": "也许",
                }
            ],
        },
    )
    with pytest.raises(ImportRejected, match="布尔"), seed.session() as s, s.begin():
        import_package(s, pkg_bad_bool)

    # ING-08: 舟谱/拉卡拉 0 量调差行合法入账，物理单位缺 base_qty 仍拦截
    pkg_adj_ok = _make_pkg(
        t,
        "p4-ing08-adj-ok",
        {
            "customers": [{"name": "甲店", "external_code": "C1", "customer_role": "terminal"}],
            "products": [{"sku": "SKU-1", "name": "可乐", "base_category": "饮品"}],
            "sales_orders": [
                {"doc_no": "SO-ADJ-ZP", "business_date": "2026-03-05", "customer_name": "甲店"}
            ],
            "sales_order_lines": [
                {
                    "doc_no": "SO-ADJ-ZP",
                    "line_no": "1",
                    "sku": "SKU-1",
                    "trade_unit": "项",
                    "trade_qty": "1",
                    "trade_unit_price": "15.00",
                    "base_unit": "瓶",
                    "base_qty": "0",
                },
                {
                    "doc_no": "SO-ADJ-ZP",
                    "line_no": "2",
                    "sku": "SKU-1",
                    "trade_unit": "整行(箱)",
                    "trade_qty": "1",
                    "trade_unit_price": "8.00",
                    "base_unit": "箱",
                    "base_qty": "0",
                },
            ],
        },
    )
    with seed.session() as s, s.begin():
        import_package(s, pkg_adj_ok)
        assert net_sales_cents(s, t, "2026-03-01", "2026-03-31") == 2300

    # ING-08: 数量符号相反 或 物理单位 trade_qty!=0 但 base_qty==0 必须阻断
    for bad_row in (
        {"trade_qty": "-2", "base_qty": "2"},
        {"trade_qty": "2", "base_qty": "0"},
        {"trade_qty": "1", "base_qty": "0"},
    ):
        pkg_q = _make_pkg(
            t,
            f"p4-ing08-{bad_row['trade_qty']}",
            {
                "customers": [{"name": "甲店", "external_code": "C1", "customer_role": "terminal"}],
                "products": [{"sku": "SKU-1", "name": "可乐", "base_category": "饮品"}],
                "sales_orders": [
                    {"doc_no": "SO-Q1", "business_date": "2026-01-05", "customer_name": "甲店"}
                ],
                "sales_order_lines": [
                    {
                        "doc_no": "SO-Q1",
                        "line_no": "1",
                        "sku": "SKU-1",
                        "trade_unit": "件",
                        "trade_unit_price": "10.00",
                        "base_unit": "件",
                        **bad_row,
                    }
                ],
            },
        )
        with pytest.raises(ImportRejected), seed.session() as s, s.begin():
            import_package(s, pkg_q)

    # ING-19: 同名异码客户消歧 + RETURNING 真实计数 + 商品改名/改品类 + 科学计数法拦截
    pkg_dup_c = _make_pkg(
        t,
        "p4-ing19",
        {
            "customers": [
                {"name": "同名超市", "external_code": "C001", "customer_role": "terminal"},
                {"name": "同名超市", "external_code": "C003", "customer_role": "terminal"},
            ],
            "products": [{"sku": "SKU-1", "name": "可乐升级版", "base_category": "碳酸饮料"}],
        },
    )
    with seed.session() as s, s.begin():
        sm = import_package(s, pkg_dup_c)
        assert sm.rows_per_table["customers"] == 2
        names = {
            r[0]
            for r in s.execute(
                text("SELECT name FROM std_customers WHERE tenant_id = :t"), {"t": t}
            ).all()
        }
        assert "同名超市" in names
        assert "同名超市（C003）" in names
        pname, pcat = s.execute(
            text(
                "SELECT name, base_category FROM std_products"
                " WHERE tenant_id = :t AND sku = 'SKU-1'"
            ),
            {"t": t},
        ).one()
        assert pname == "可乐升级版"
        assert pcat == "碳酸饮料"

    # ING-19: 适配器兜底分类（日配饮品/日配商品/日配食品）不得覆盖已精修品名/品类
    pkg_fallback_cat = _make_pkg(
        t,
        "p4-ing19-fallback",
        {
            "products": [
                {"sku": "SKU-1", "name": "可乐升级版", "base_category": "日配饮品"},
                {"sku": "SKU-1", "name": "可乐升级版", "base_category": "日配商品"},
            ]
        },
    )
    with seed.session() as s, s.begin():
        import_package(s, pkg_fallback_cat)
        pcat_after = s.execute(
            text(
                "SELECT base_category FROM std_products"
                " WHERE tenant_id = :t AND sku = 'SKU-1'"
            ),
            {"t": t},
        ).scalar()
        assert pcat_after == "碳酸饮料"

    mapping = load_mapping(template_dir() / "customers/_template/erp_mapping.yaml")
    mapping = SourceMapping({"products": mapping["products"]}, [])
    (tmp_path / "products.csv").write_text(
        "商品编码,名称,品类\n6.90123E+12,碰撞商品,饮品\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="科学计数法"):
        read_package(tmp_path, mapping, t, [])


def test_ing02_lakala_fetcher_to_adapter_e2e_db(seed, tmp_path: Path) -> None:
    """拉卡拉抓取器 normalize_sales/inventory/stores 输出经 lakala_adapter 落 PG16 无误判。"""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "lkl_e2e_ing02", REPO_ROOT / "fetchers/lakala/lakala_auto_refresh.py"
    )
    assert spec is not None
    assert spec.loader is not None
    lkl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lkl)

    import csv as _csv

    def _dump(p: Path, cols: list[str], rows: list[dict]) -> None:
        with p.open("w", encoding="utf-8-sig", newline="") as fh:
            w = _csv.DictWriter(fh, fieldnames=cols)
            w.writeheader()
            w.writerows(rows)

    sales_rows = lkl.normalize_sales(
        [
            {
                "id": "O1",
                "dataNumber": "LKL-OK",
                "creationTime": "2026-10-05 10:00:00",
                "orderStatus": 5,
                "shopId": "S1",
                "customerId": "C1",
                "customerName": "正常门店",
                "salesOrderItems": [
                    {
                        "id": "1",
                        "skuId": "SK1",
                        "skuCode": "SKU-OK",
                        "skuName": "苏打水",
                        "salesUnit": "箱",
                        "unitChangeRatio": 12,
                        "quantity": 1,
                        "actualUnitPrice": 12000,
                        "actualTotalPrice": 12000,
                        "refundAmount": 0,
                        "refundedQuantity": 0,
                    }
                ],
            },
            {
                "id": "O2",
                "dataNumber": "LKL-CANC",
                "creationTime": "2026-10-05 11:00:00",
                "orderStatus": 8,
                "shopId": "S1",
                "customerId": "C1",
                "customerName": "正常门店",
                "salesOrderItems": [
                    {
                        "id": "2",
                        "skuId": "SK1",
                        "skuCode": "SKU-OK",
                        "skuName": "苏打水",
                        "salesUnit": "箱",
                        "unitChangeRatio": 12,
                        "quantity": 10,
                        "actualUnitPrice": 12000,
                        "actualTotalPrice": 120000,
                        "refundAmount": 0,
                        "refundedQuantity": 0,
                    }
                ],
            },
        ]
    )
    inv_rows = lkl.normalize_inventory(
        [
            {
                "skuId": "SK1",
                "skuCode": "SKU-OK",
                "skuName": "苏打水",
                "qty": 120,
                "amount": 600,
                "usableQty": 120,
                "unReviewQty": 0,
                "x14": "2026-09-20",
                "expirationDays": 365,
                "warehouseName": "总仓",
            }
        ]
    )
    store_rows = lkl.normalize_stores(
        [
            {"id": "C1", "name": "正常门店", "code": "C1", "status": "正常"},
            {"id": "C2", "name": "已停用老店", "code": "C2", "status": "停用"},
        ]
    )
    _dump(tmp_path / "sales.csv", lkl.SALES_COLUMNS, sales_rows)
    _dump(tmp_path / "inventory.csv", lkl.INVENTORY_COLUMNS, inv_rows)
    _dump(tmp_path / "stores.csv", lkl.STORES_COLUMNS, store_rows)

    lk_m = load_manifest(REPO_ROOT / "configs/connectors/lakala-yunzhanggui/manifest.yaml")
    res = load_lakala_package(tmp_path, tenant_id=seed.tenant_id, manifest=lk_m)
    assert res.package is not None
    with seed.session() as s, s.begin():
        import_package(s, res.package)
        assert net_sales_cents(s, seed.tenant_id, "2026-10-01", "2026-10-31") == 12000
        custs = {
            r[0]
            for r in s.execute(
                text("SELECT name FROM std_customers WHERE tenant_id = :t"), {"t": seed.tenant_id}
            ).all()
        }
        assert "正常门店" in custs
        assert "已停用老店" not in custs
        bqty, exp = s.execute(
            text(
                "SELECT (SELECT base_qty FROM std_sales_order_lines WHERE tenant_id = :t LIMIT 1),"
                " (SELECT expiry_date FROM std_inventory_snapshots WHERE tenant_id = :t LIMIT 1)"
            ),
            {"t": seed.tenant_id},
        ).one()
        assert Decimal(str(bqty)) == Decimal("12")
        assert str(exp) == "2027-09-20"


def test_ing14_dealer_bundle_pending_and_amount_only_pg16(seed, tmp_path: Path) -> None:
    """dealer_bundle 负调账(amount_only)与缺额退货(pending)真实落 PG16 不撞 CHECK/ING-08。"""
    import csv as _csv

    from shangmao.connectors.adapters.dealer_bundle import (
        build_standard_package_from_dealer_bundle,
    )

    with (tmp_path / "sales.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        w = _csv.writer(fh)
        w.writerow(
            [
                "order_id",
                "order_date",
                "store_id",
                "store_name",
                "sku_id",
                "sku_name",
                "quantity",
                "unit_price",
                "amount",
                "return_quantity",
                "return_amount",
            ]
        )
        w.writerow(
            ["O-1", "2026-01-05", "S1", "甲店", "SKU-1", "可乐", "10", "10.00", "100.00", "", ""]
        )
        # 负调账（qty>0, amount<0 -> amount_only return_line）
        w.writerow(
            ["O-ADJ", "2026-01-05", "S1", "甲店", "SKU-1", "可乐", "1", "", "(20.00)", "", ""]
        )
        # 行内退货有量无额 -> return_status='pending'
        w.writerow(
            ["O-PEND", "2026-01-06", "S1", "甲店", "SKU-1", "可乐", "5", "10.00", "50.00", "2", ""]
        )
        # 纯金额费用/补差销售行（trade_unit='项', base_qty=0）
        w.writerow(
            ["O-FEE", "2026-01-06", "S1", "甲店", "SKU-FEE", "配送补差", "", "", "10.00", "", ""]
        )
        # 纯金额退货行（多 SKU 整单售后模式）-> refund_kind='amount_only'
        w.writerow(["O-AMTONLY", "2026-01-06", "S1", "甲店", "", "", "", "", "", "", "15.00"])

    res = build_standard_package_from_dealer_bundle(
        tmp_path, tenant_id=seed.tenant_id, source_system="zksr_b2b"
    )
    with seed.session() as s, s.begin():
        import_package(s, res.package)
        # 确认净销 = (100 + 50 + 10) - (20 + 15) = 125.00（pending 退货 O-PEND 不扣减净销）
        assert net_sales_cents(s, seed.tenant_id, "2026-01-01", "2026-01-31") == 12500
        statuses = dict(
            s.execute(
                text(
                    "SELECT doc_no, return_status FROM std_returns WHERE tenant_id = :t"
                ),
                {"t": seed.tenant_id},
            ).all()
        )
        assert statuses["RET-O-ADJ"] == "confirmed"
        assert statuses["RET-O-AMTONLY"] == "confirmed"
        assert statuses["RET-O-PEND"] == "pending"
