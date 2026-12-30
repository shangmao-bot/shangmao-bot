"""V2.1.10 契约测试：拉卡拉标准化 CSV / 原始 JSONL 原生适配、退款守恒与多批次库存聚合。"""

from __future__ import annotations

import csv
import json
import shutil
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import yaml
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import (
    CockpitFilters,
    query_bootstrap,
    query_efficiency,
    query_overview,
    query_products,
)
from shangmao.api.cockpit_queries_l23 import query_finance, query_procurement
from shangmao.connectors.adapters import write_connector_confirmation
from shangmao.connectors.adapters.lakala import load_lakala_package
from shangmao.connectors.manifest import load_manifest
from shangmao.connectors.runner import run_file_import_connector
from shangmao.db.session import rls_session
from shangmao.semantic.gross_margin_waterfall import compute_gross_margin_waterfall_db

pytestmark = pytest.mark.contract
REPO_ROOT = Path(__file__).resolve().parents[2]


def _write_csv(path: Path, rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows(rows)


def _prepare_lakala_instance(tmp_path: Path, name: str = "inst_lkl") -> tuple[Path, Path]:
    inst_dir = tmp_path / name
    inst_dir.mkdir(parents=True, exist_ok=True)
    src_cfg = REPO_ROOT / "configs" / "connectors" / "lakala-yunzhanggui"
    conn_dir = inst_dir / "lakala-yunzhanggui"
    shutil.copytree(src_cfg, conn_dir)
    mpath = conn_dir / "manifest.yaml"
    raw = yaml.safe_load(mpath.read_text(encoding="utf-8"))
    for out in raw.get("outputs", []):
        if out.get("amount_unit") not in (None, "none"):
            out["amount_unit_verified"] = True
            out["amount_unit_evidence"] = "v2.1.10 合成契约测试核实人民币元口径"
    mpath.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    write_connector_confirmation(
        inst_dir,
        "lakala-yunzhanggui",
        {
            "amount_unit_verified": True,
            "amount_unit_evidence": "v2.1.10 合成契约测试核实人民币元口径",
        },
    )
    return inst_dir, mpath


def test_v2110_lakala_standardized_csv_e2e_zero_pending_and_v2_waterfall(
    admin_engine: Any, tmp_path: Path
) -> None:
    """标准化 CSV：取消单隔离、内嵌退款守恒、大小单位成本折算、多批次库存、脱敏与 V2 瀑布解锁。"""
    tid = f"t_v2110_csv_{uuid4().hex[:6]}"
    inst_dir, mpath = _prepare_lakala_instance(tmp_path, "inst_csv")
    src = tmp_path / "lakala_csv_src"
    src.mkdir()

    pii_phone = "13800138999"
    pii_addr = "合成隐私测试路999号院"
    pii_note = "严禁落库私密备注XYZ"

    # 1) stores.csv：含 status=1 正常店、status=2 次级活跃店（不可丢弃）、已停用店（应过滤）及隐私列
    _write_csv(
        src / "stores.csv",
        [
            [
                "store_id",
                "store_name",
                "customer_code",
                "area",
                "store_type",
                "tier",
                "salesperson",
                "staff_phone",
                "contact_phone",
                "address",
                "status",
                "monthly_target",
            ],
            [
                "ST-101",
                "城北便利甲店",
                "C101",
                "城北区",
                "便利店",
                "A",
                "业务员甲",
                pii_phone,
                pii_phone,
                pii_addr,
                "1",
                "5000",
            ],
            [
                "ST-102",
                "城南超市乙店",
                "C102",
                "城南区",
                "超市",
                "B",
                "业务员乙",
                pii_phone,
                pii_phone,
                pii_addr,
                "2",
                "3000",
            ],
            [
                "ST-999",
                "已闭店测试门店",
                "C999",
                "城西区",
                "便利店",
                "C",
                "业务员丙",
                pii_phone,
                pii_phone,
                pii_addr,
                "已停用",
                "0",
            ],
        ],
    )

    # 2) sales.csv：覆盖两期连续日期（2026-09-29..30 与 2026-10-01..02）以测试 V2 L1 毛利瀑布
    sales_header = [
        "order_id",
        "order_line_id",
        "order_date",
        "store_id",
        "store_name",
        "sku_id",
        "sku_name",
        "category",
        "brand",
        "quantity",
        "unit_price",
        "cost_price",
        "amount",
        "cost_amount",
        "gross_profit",
        "display_unit_price",
        "display_amount",
        "net_unit_price",
        "net_amount",
        "discount_amount",
        "line_refund_amount",
        "line_refund_quantity",
        "order_status_code",
        "shop_id",
        "sku_code",
        "sale_unit",
        "unit_conversion",
        "salesman_name",
        "area_name",
        "order_note",
        "contact_name",
        "contact_tel",
    ]
    _write_csv(
        src / "sales.csv",
        [
            sales_header,
            # 基期 2026-09-29：大单位箱销(conv=12) + 4位成本(60.1234/箱 -> 5.01/瓶)
            # + 不可整除分摊折后金额(qty=3, amount=220.00 -> 0分误差整行价)
            [
                "SO-901",
                "L-901-1",
                "2026-09-29",
                "ST-101",
                "城北便利甲店",
                "ID-A",
                "合成苏打水箱装",
                "饮品",
                "合成牌",
                "3",
                "73.3333",
                "60.1234",
                "220.00",
                "180.3702",
                "39.6298",
                "75.00",
                "225.00",
                "73.3333",
                "220.00",
                "5.00",
                "0.00",
                "0",
                "5",
                "SH1",
                "SKU-BOX",
                "箱",
                "12",
                "业务员甲",
                "城北区",
                pii_note,
                "张三隐私",
                pii_phone,
            ],
            # 基期 2026-09-30：正常小单位销售
            [
                "SO-902",
                "L-902-1",
                "2026-09-30",
                "ST-102",
                "城南超市乙店",
                "ID-B",
                "合成坚果小包",
                "零食",
                "合成牌",
                "10",
                "12.00",
                "8.5040",
                "120.00",
                "85.04",
                "34.96",
                "12.00",
                "120.00",
                "12.00",
                "120.00",
                "0.00",
                "0.00",
                "0",
                "5",
                "SH1",
                "SKU-SNK",
                "包",
                "1",
                "业务员乙",
                "城南区",
                pii_note,
                "李四隐私",
                pii_phone,
            ],
            # 当期 2026-10-01：行内退货退款(qty_and_amount)：下单5包退2包40元，净60元 -> 退前100元
            [
                "SO-1001",
                "L-1001-1",
                "2026-10-01",
                "ST-101",
                "城北便利甲店",
                "ID-B",
                "合成坚果小包",
                "零食",
                "合成牌",
                "5",
                "20.00",
                "8.5000",
                "60.00",
                "42.50",
                "17.50",
                "20.00",
                "100.00",
                "20.00",
                "60.00",
                "0.00",
                "40.00",
                "2",
                "5",
                "SH1",
                "SKU-SNK",
                "包",
                "1",
                "业务员甲",
                "城北区",
                pii_note,
                "张三隐私",
                pii_phone,
            ],
            # 当期 2026-10-01：仅退款不退货(amount_only)：下单2箱，仅退5元，实净135元 -> 退前=140元
            [
                "SO-1001",
                "L-1001-2",
                "2026-10-01",
                "ST-101",
                "城北便利甲店",
                "ID-A",
                "合成苏打水箱装",
                "饮品",
                "合成牌",
                "2",
                "70.00",
                "60.0000",
                "135.00",
                "120.00",
                "15.00",
                "70.00",
                "140.00",
                "67.50",
                "135.00",
                "0.00",
                "5.00",
                "0",
                "5",
                "SH1",
                "SKU-BOX",
                "箱",
                "12",
                "业务员甲",
                "城北区",
                pii_note,
                "张三隐私",
                pii_phone,
            ],
            # 当期 2026-10-01：status=8 取消单（display=99, refund=99, amount=0）必须剔除
            [
                "SO-CANCEL-8",
                "L-CAN-1",
                "2026-10-01",
                "ST-102",
                "城南超市乙店",
                "ID-B",
                "合成坚果小包",
                "零食",
                "合成牌",
                "5",
                "19.80",
                "8.5000",
                "0.00",
                "42.50",
                "-42.50",
                "19.80",
                "99.00",
                "0.00",
                "0.00",
                "0.00",
                "99.00",
                "5",
                "8",
                "SH1",
                "SKU-SNK",
                "包",
                "1",
                "业务员乙",
                "城南区",
                pii_note,
                "王五隐私",
                pii_phone,
            ],
            # 当期 2026-10-02：正常销售 + 免费赠品行
            [
                "SO-1002",
                "L-1002-1",
                "2026-10-02",
                "ST-102",
                "城南超市乙店",
                "ID-B",
                "合成坚果小包",
                "零食",
                "合成牌",
                "8",
                "15.00",
                "8.5000",
                "120.00",
                "68.00",
                "52.00",
                "15.00",
                "120.00",
                "15.00",
                "120.00",
                "0.00",
                "0.00",
                "0",
                "5",
                "SH1",
                "SKU-SNK",
                "包",
                "1",
                "业务员乙",
                "城南区",
                pii_note,
                "李四隐私",
                pii_phone,
            ],
            [
                "SO-1002",
                "L-1002-GIFT",
                "2026-10-02",
                "ST-102",
                "城南超市乙店",
                "ID-B",
                "合成坚果小包",
                "零食",
                "合成牌",
                "1",
                "0.00",
                "0.0000",
                "0.00",
                "0.00",
                "0.00",
                "0.00",
                "0.00",
                "0.00",
                "0.00",
                "0.00",
                "0.00",
                "0",
                "5",
                "SH1",
                "SKU-SNK",
                "包",
                "1",
                "业务员乙",
                "城南区",
                pii_note,
                "李四隐私",
                pii_phone,
            ],
        ],
    )

    # 3) inventory.csv：多批次聚合(SKU-BOX 2批次) + YYYYMMDD 效期 + "0" 脏效期 + 仅库存品
    _write_csv(
        src / "inventory.csv",
        [
            [
                "sku_id",
                "source_record_id",
                "sku_name",
                "category",
                "brand",
                "quantity",
                "unit_cost",
                "total_value",
                "usable_quantity",
                "occupied_quantity",
                "sku_code",
                "warehouse",
                "batch_no",
                "expiry_date",
                "stocktake_at",
            ],
            # SKU-BOX 批次 1：100 瓶 @ 4.80 = 480.00，效期 20261215
            [
                "ID-A",
                "INV-1",
                "合成苏打水箱装",
                "饮品",
                "合成牌",
                "100",
                "4.8000",
                "480.00",
                "90",
                "10",
                "SKU-BOX",
                "合成总仓",
                "B01",
                "20261215",
                "",
            ],
            # SKU-BOX 批次 2：50 瓶 @ 5.40 = 270.00，效期 20261020（更早 -> 聚合后取 2026-10-20）
            # 合并后：on_hand=150, available=140, allocated=10, weighted unit_cost = 750/150 = 5.00
            [
                "ID-A",
                "INV-2",
                "合成苏打水箱装",
                "饮品",
                "合成牌",
                "50",
                "5.4000",
                "270.00",
                "50",
                "0",
                "SKU-BOX",
                "合成总仓",
                "B02",
                "20261020",
                "",
            ],
            # 仅库存商品 SKU-ONLY：脏效期 "0" -> NULL，4位成本 3.3340 -> 3.33
            [
                "ID-C",
                "INV-3",
                "仅库存礼盒",
                "礼盒",
                "合成牌",
                "10",
                "3.3340",
                "33.34",
                "10",
                "0",
                "SKU-ONLY",
                "合成总仓",
                "B03",
                "0",
                "",
            ],
            # 局部缺成本在库商品 SKU-NOCOST：确保有成本品项仍正常汇总估值（不得误降为 None）
            [
                "ID-D",
                "INV-4",
                "缺成本赠品装",
                "赠品",
                "合成牌",
                "5",
                "0",
                "0",
                "5",
                "0",
                "SKU-NOCOST",
                "合成总仓",
                "B04",
                "",
                "",
            ],
        ],
    )

    # 4) promotions.csv
    _write_csv(
        src / "promotions.csv",
        [
            [
                "promotion_id",
                "shop_id",
                "name",
                "type",
                "status",
                "valid_time",
                "expire_time",
                "rule_summary",
                "flash_price_cents",
                "original_price_cents",
            ],
            [
                "PM-1",
                "SH1",
                "秋季满减",
                "discount",
                "1",
                "2026-10-01",
                "2026-10-31",
                "满100减5",
                "",
                "",
            ],
        ],
    )

    # 首次实导入
    with Session(admin_engine) as s:
        res1 = run_file_import_connector(
            mpath,
            source_dir=src,
            tenant_id=tid,
            dry_run=False,
            session=s,
            instance_dir=inst_dir,
        )
        s.commit()
    rep1 = res1.to_dict()
    assert rep1["contract_status"] == "passed", rep1
    assert rep1["blocking_errors"] == []
    rcpt = rep1["contract_report"]["reconciliation_receipt"]
    assert rcpt["db_reconciliation"]["row_count_reconciled"] is True
    assert rcpt["db_reconciliation"]["variance_rows"] == 0
    assert rcpt["db_reconciliation"]["pending_quarantined_rows"] == 0

    # 验证来源金额控制数完全守恒：
    # 活跃退前总销 = 220 + 120 + 100 + 140 + 120 + 0 = 700.00
    # 活跃退款总额 = 40 + 5 = 45.00（不含取消单 99.00！）
    # 活跃净销总额 = 700 - 45 = 655.00 == 220 + 120 + 60 + 135 + 120
    st = rcpt["source_totals"]
    assert st["control_sales_amount_yuan"] == "700.00"
    assert st["control_refund_amount_yuan"] == "45.00"
    assert st["control_net_amount_yuan"] == "655.00"
    assert st["cancelled_orders"] == 1
    assert st["inventory_snapshots"] == 3
    assert st["assignments"] == 2
    assert rcpt["ingestion_breakdown"]["inventory_multi_lot_merged_rows"] == 1
    assert rcpt["ingestion_breakdown"]["inventory_expiry_dates_parsed"] == 2

    # 原样复导：全表（含 raw_documents）严格 0 增行幂等
    with Session(admin_engine) as s:
        raw_before = int(
            s.scalar(text("SELECT COUNT(*) FROM raw_documents WHERE tenant_id = :t"), {"t": tid})
            or 0
        )
        res2 = run_file_import_connector(
            mpath,
            source_dir=src,
            tenant_id=tid,
            dry_run=False,
            session=s,
            instance_dir=inst_dir,
        )
        s.commit()
    assert res2.to_dict()["contract_status"] == "passed"
    with Session(admin_engine) as s:
        raw_after = int(
            s.scalar(text("SELECT COUNT(*) FROM raw_documents WHERE tenant_id = :t"), {"t": tid})
            or 0
        )
        assert raw_after == raw_before, f"复导后 raw_documents 增行: {raw_before} -> {raw_after}"

        # 严查隐私零泄露：手机号、地址、私密备注在 raw_documents 与 std_customers 中出现次数必须为 0
        for secret in (pii_phone, pii_addr, pii_note, "张三隐私"):
            raw_hits = int(
                s.scalar(
                    text(
                        "SELECT COUNT(*) FROM raw_documents"
                        " WHERE tenant_id = :t AND payload::text LIKE :pat"
                    ),
                    {"t": tid, "pat": f"%{secret}%"},
                )
                or 0
            )
            assert raw_hits == 0, f"raw_documents 泄露隐私字段: {secret}"

        # 验证库存多批次聚合、效期解析与最小单位加权进价
        inv_rows = s.execute(
            text(
                "SELECT p.sku, p.unit_cost_cents, s.on_hand, s.allocated, s.available,"
                "       s.expiry_date, s.snapshot_date"
                " FROM std_inventory_snapshots s"
                " JOIN std_products p ON p.product_id = s.product_id"
                " WHERE s.tenant_id = :t ORDER BY p.sku"
            ),
            {"t": tid},
        ).all()
        inv_by_sku = {r[0]: r for r in inv_rows}
        assert set(inv_by_sku) == {"SKU-BOX", "SKU-ONLY", "SKU-NOCOST"}
        # SKU-BOX: 150 瓶，可用 140，占用 10，加权成本 500 分(5.00元)，最早效期 2026-10-20
        assert inv_by_sku["SKU-BOX"][1] == 500
        assert Decimal(str(inv_by_sku["SKU-BOX"][2])) == Decimal("150")
        assert Decimal(str(inv_by_sku["SKU-BOX"][3])) == Decimal("10")
        assert Decimal(str(inv_by_sku["SKU-BOX"][4])) == Decimal("140")
        assert str(inv_by_sku["SKU-BOX"][5]) == "2026-10-20"
        assert str(inv_by_sku["SKU-BOX"][6]) == "2026-10-02"
        # SKU-ONLY: 脏效期 "0" 已清洗为 NULL，4位成本进位 333 分(3.33元)
        assert inv_by_sku["SKU-ONLY"][1] == 333
        assert inv_by_sku["SKU-ONLY"][5] is None
        # SKU-NOCOST: 0 成本不伪造进价，保持 NULL
        assert inv_by_sku["SKU-NOCOST"][1] is None

        # 验证已停用门店被过滤、status=2 门店保留
        cust_names = {
            r[0]
            for r in s.execute(
                text("SELECT name FROM std_customers WHERE tenant_id = :t"), {"t": tid}
            ).all()
        }
        assert cust_names == {"城北便利甲店", "城南超市乙店"}

        # 验证全域覆盖（returns + sales_lines + cost）全 4 日 complete
        cov_cnt = int(
            s.scalar(
                text(
                    "SELECT COUNT(*) FROM sync_batch_coverage"
                    " WHERE tenant_id = :t AND status = 'complete'"
                    "   AND domain IN ('returns', 'sales_lines', 'cost')"
                ),
                {"t": tid},
            )
            or 0
        )
        assert cov_cnt == 12

    # 验证驾驶舱全部核心视角按实际证据披露成本覆盖
    viewer = ViewerContext(tenant_id=tid, user_id="boss_t", role="boss", is_demo=False)
    flt_oct = CockpitFilters(
        period_start="2026-10-01",
        period_end="2026-10-03",
        as_of_date="2026-10-02",
    )
    with rls_session(tid, user_id="boss_t", role="boss") as s:
        boot = query_bootstrap(s, viewer)
        tab_status = {t.id: t.status for t in boot.tabs}
        assert tab_status["overview"] == "ready"
        assert tab_status["weekly"] == "ready"
        assert tab_status["operations"] == "ready"
        assert tab_status["products"] == "ready"
        assert tab_status["efficiency"] == "ready"

        ov = query_overview(s, viewer, flt_oct)
        kpi = ov.data["kpi"]
        assert kpi["return_coverage_status"] == "complete"
        # 2026-10 退前 = 100 + 140 + 120 = 360.00，退货 = 45.00，净销 = 315.00
        assert kpi["gross_sales_cents"] == 36000
        assert kpi["returns_cents"] == 4500
        assert kpi["net_sales_cents"] == 31500
        assert kpi["gross_profit_one_cents"] is not None
        assert kpi["gross_margin_one_pct"] is not None

        pr = query_products(s, viewer, flt_oct)
        assert pr.availability.status == "ready"
        assert len(pr.data["sku_items"]) >= 2

        ef = query_efficiency(s, viewer, flt_oct)
        assert ef.availability.status == "ready"
        assert ef.data["team_kpi"]["team_net_sales_cents"] == 31500
        assert ef.data["team_kpi"]["active_rep_count"] == 2

        proc = query_procurement(s, viewer, flt_oct)
        assert proc.data["blocks"]["stock_ready"] is True
        # 库存估值优先按快照精确账面价值汇总：750.00 + 33.34 = 78334 分
        # （存在 1 缺成本品项仍正常汇总，绝不归 None）
        assert proc.data["kpi"]["inventory_value_cents"] == 78334
        assert proc.data["kpi"]["missing_cost_skus"] == 1
        assert proc.data["kpi"]["stock_chart_uses_qty"] is False
        assert proc.data["kpi"]["near_expiry"] >= 1

        fin = query_finance(s, viewer, flt_oct)
        assert fin.data["kpi"]["gross_profit_one_cents"] is not None

        # 免费赠品只有主档进价，销售明细未提供有效成本。核对净销，暂停毛利归因。
        wf = compute_gross_margin_waterfall_db(
            s,
            tid,
            baseline_period=("2026-09-29", "2026-09-30"),
            current_period=("2026-10-01", "2026-10-02"),
        )
        assert not wf.computable
        assert wf.status == "locked_zero_price_missing_cost"
        assert wf.excluded_missing_cost_disclosure.zero_price_missing_cost_line_count == 1
        assert wf.current_sales_cents == 31500
        assert wf.baseline_sales_cents == 34000


def test_v2110_lakala_raw_jsonl_streaming_and_csv_precedence(tmp_path: Path) -> None:
    """原始 JSONL 流式解析（退后净额还原、totalCost 进价、x14 效期与脱敏）及 CSV 优先去重。"""
    manifest = load_manifest(REPO_ROOT / "configs/connectors/lakala-yunzhanggui/manifest.yaml")
    src = tmp_path / "raw_jsonl"
    src.mkdir()

    # 1) stores_20261028.jsonl
    (src / "stores_20261028.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "id": "C-1",
                        "code": "SC001",
                        "name": "东区副食店",
                        "areaName": "东区片区",
                        "staffName1": "赵业务",
                        "mobile": "13999998888",
                        "staffTel1": "13999997777",
                        "status": 1,
                        "isDeleted": False,
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "id": "C-2",
                        "code": "SC002",
                        "name": "已删门店",
                        "status": 1,
                        "isDeleted": True,
                    },
                    ensure_ascii=False,
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # 2) sales_orders_20261028.jsonl：含 1 张取消单 + 1 张含退货退款/大单位换算/成本的活跃单
    (src / "sales_orders_20261028.jsonl").write_text(
        "\n".join(
            [
                # 取消单（orderStatus=8 + canceledTime）：严禁计入销售或扣减退款
                json.dumps(
                    {
                        "shopId": "S1",
                        "dataNumber": "J-CANCEL",
                        "creationTime": "2026-10-27 09:00:00",
                        "canceledTime": "2026-10-27 09:10:00",
                        "orderStatus": 8,
                        "customerId": "C-1",
                        "customerName": "东区副食店",
                        "actualTotalPrice": 0,
                        "recipientPhone": "13911112222",
                        "salesOrderItems": [
                            {
                                "id": "IT-C1",
                                "skuCode": "SKU-J1",
                                "skuName": "JSONL商品箱",
                                "quantity": 2,
                                "actualUnitPrice": 6000,
                                "actualTotalPrice": 0,
                                "refundAmount": 12000,
                                "refundedQuantity": 2,
                                "salesUnit": "箱",
                                "unitChangeRatio": 12,
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                # 活跃单：下单 5 箱，退 2 箱(refundAmount=7800分)，退后实净 actualTotalPrice=11250分
                # -> 退前 = 11250 + 7800 = 19050 分 (190.50 元)，退货 = 78.00 元，净销 = 112.50 元！
                # totalCost=18000分(180元)，5箱*12=60最小单位 -> unit_cost=3.00元/最小单位
                json.dumps(
                    {
                        "shopId": "S1",
                        "dataNumber": "J-ACT-1",
                        "creationTime": "2026-10-27 10:30:00",
                        "canceledTime": None,
                        "orderStatus": 5,
                        "customerId": "C-1",
                        "customerName": "东区副食店",
                        "staff1Name": "赵业务",
                        "actualTotalPrice": 11250,
                        "recipientPhone": "13911112222",
                        "driverPhone": "13933334444",
                        "customerRemark": "严禁落库备注",
                        "salesOrderItems": [
                            {
                                "id": "IT-A1",
                                "skuCode": "SKU-J1",
                                "skuName": "JSONL商品箱",
                                "quantity": 5,
                                "actualUnitPrice": 3750,
                                "actualTotalPrice": 11250,
                                "totalCost": 18000,
                                "refundAmount": 7800,
                                "refundedQuantity": 2,
                                "salesUnit": "箱",
                                "mainUnit": "瓶",
                                "unitChangeRatio": 12,
                                "isGift": False,
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # 3) inventory_20261028.jsonl：多批次 + amount（元）+ x14 效期（含 8位 YYYYMMDD 与 "0"）
    (src / "inventory_20261028.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "warehouseName": "总仓",
                        "skuCode": "SKU-J1",
                        "skuName": "JSONL商品箱",
                        "qty": 40,
                        "usableQty": 35,
                        "amount": 116.0,
                        "x14": "20261201",
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "warehouseName": "总仓",
                        "skuCode": "SKU-J1",
                        "skuName": "JSONL商品箱",
                        "qty": 60,
                        "usableQty": 60,
                        "amount": 184.0,
                        "x14": "20261110",
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "warehouseName": "总仓",
                        "skuCode": "SKU-J2",
                        "skuName": "无有效效期品",
                        "qty": 20,
                        "usableQty": 20,
                        "amount": 50.0,
                        "x14": "0",
                    },
                    ensure_ascii=False,
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    res = load_lakala_package(src, tenant_id="t_v2110_jsonl", manifest=manifest)
    assert res.package is not None, res.pre_errors
    pkg = res.package
    st = res.reconciliation_receipt["source_totals"]
    assert st["source_mode"] == "raw_jsonl"
    assert st["cancelled_orders"] == 1
    assert st["control_sales_amount_yuan"] == "190.50"
    assert st["control_refund_amount_yuan"] == "78.00"
    assert st["control_net_amount_yuan"] == "112.50"

    assert len(pkg.tables["sales_orders"]) == 1
    assert pkg.tables["sales_orders"][0]["route_name"] == "东区片区"
    sol = pkg.tables["sales_order_lines"][0]
    assert sol["base_qty"] == "60"
    assert sol["base_unit"] == "瓶"
    assert sol["unit_cost"] == "3.00"

    snaps = {r["sku"]: r for r in pkg.tables["inventory_snapshots"]}
    assert snaps["SKU-J1"]["snapshot_date"] == "2026-10-28"
    assert snaps["SKU-J1"]["on_hand"] == "100"
    assert snaps["SKU-J1"]["available"] == "95"
    assert snaps["SKU-J1"]["allocated"] == "5"
    assert snaps["SKU-J1"]["expiry_date"] == "2026-11-10"
    assert "expiry_date" not in snaps["SKU-J2"]

    prods = {p["sku"]: p for p in pkg.tables["products"]}
    assert prods["SKU-J1"]["unit_cost"] == "3.00"
    assert prods["SKU-J2"]["unit_cost"] == "2.50"

    # PII 严查：打包序列化文本中不得包含手机号或备注
    dumped = json.dumps(
        {"tables": pkg.tables, "extra": pkg.extra_raw_docs}, ensure_ascii=False
    )
    for secret in ("13999998888", "13999997777", "13911112222", "13933334444", "严禁落库备注"):
        assert secret not in dumped

    # 4) 验证同目录同时存在 CSV 与 JSONL 时优先 CSV 且不重复计入
    _write_csv(
        src / "sales.csv",
        [
            [
                "order_id",
                "order_line_id",
                "order_date",
                "store_id",
                "store_name",
                "sku_code",
                "sku_name",
                "category",
                "quantity",
                "amount",
                "line_refund_amount",
                "line_refund_quantity",
                "cost_price",
                "order_status_code",
            ],
            [
                "CSV-ONLY-1",
                "CL-1",
                "2026-10-27",
                "C-1",
                "东区副食店",
                "SKU-J1",
                "JSONL商品箱",
                "饮品",
                "1",
                "50.00",
                "0.00",
                "0",
                "30.00",
                "5",
            ],
        ],
    )
    res_mixed = load_lakala_package(src, tenant_id="t_v2110_mixed", manifest=manifest)
    assert res_mixed.package is not None
    assert res_mixed.reconciliation_receipt["source_totals"]["source_mode"] == "standardized_csv"
    assert len(res_mixed.package.tables["sales_orders"]) == 1
    assert res_mixed.package.tables["sales_orders"][0]["doc_no"] == "CSV-ONLY-1"


def test_v2111_csv_utf8_multibyte_char_split_across_64k_boundary(tmp_path: Path) -> None:
    """超过 64KB 的 UTF-8 中文 CSV 在第 65536 字节恰好切在 3 字节汉字中间时不得误报解码失败。"""
    manifest = load_manifest(REPO_ROOT / "configs/connectors/lakala-yunzhanggui/manifest.yaml")
    src = tmp_path / "split_utf8"
    src.mkdir()
    inv_path = src / "inventory.csv"
    header = (
        "sku_code,sku_name,warehouse,quantity,usable_quantity,"
        "unit_cost,total_value,expiry_date\n"
    )
    buf = bytearray(header.encode("utf-8-sig"))
    # 填充 ASCII 前缀使下一行汉字恰好跨过 65536 字节边界（第 65535 字节为汉字首字节）
    idx = 0
    while len(buf) < 65490:
        idx += 1
        line = f"S{idx:05d},ITEM{idx:05d},W1,10,10,2.00,20.00,20261231\n"
        buf.extend(line.encode("utf-8"))
    pad_len = max(0, 65535 - len(buf) - len("S99999,"))
    split_line = f"S99999,{'A' * pad_len}中文跨界商品,主仓,5,5,4.00,20.00,20261115\n"
    buf.extend(split_line.encode("utf-8"))
    assert len(buf) > 65536
    inv_path.write_bytes(bytes(buf))

    res = load_lakala_package(src, tenant_id="t_v2111_utf8", manifest=manifest)
    assert res.package is not None, res.pre_errors
    assert res.pre_errors == []
    prods = {p["sku"]: p for p in res.package.tables["products"]}
    assert "中文跨界商品" in prods["S99999"]["name"]


def test_v2111_cross_batch_customer_rename_name_collision_safe(
    admin_engine: Any, tmp_path: Path
) -> None:
    """跨批次门店更名且目标名称已被另一客户编码占用时，追加别名而不触发 UniqueViolation 崩溃。"""
    tid = f"t_v2111_rename_{uuid4().hex[:6]}"
    inst_dir, mpath = _prepare_lakala_instance(tmp_path, "inst_rename")

    # 批次 1：EXT-1 为新店名「甲店新名」，EXT-2 恰好占用了「甲店旧名」
    src1 = tmp_path / "batch1"
    src1.mkdir()
    _write_csv(
        src1 / "sales.csv",
        [
            [
                "order_id",
                "order_line_id",
                "order_date",
                "store_id",
                "store_name",
                "sku_code",
                "sku_name",
                "category",
                "quantity",
                "amount",
                "line_refund_amount",
                "line_refund_quantity",
                "cost_price",
                "order_status_code",
            ],
            [
                "B1-1",
                "L1",
                "2026-09-10",
                "EXT-1",
                "甲店新名",
                "SKU-R1",
                "测试品",
                "饮品",
                "1",
                "10.00",
                "0.00",
                "0",
                "6.00",
                "5",
            ],
            [
                "B1-2",
                "L2",
                "2026-09-10",
                "EXT-2",
                "甲店旧名",
                "SKU-R1",
                "测试品",
                "饮品",
                "1",
                "10.00",
                "0.00",
                "0",
                "6.00",
                "5",
            ],
        ],
    )
    # 批次 2（回补上月）：EXT-1 历史上曾叫「甲店旧名」
    src2 = tmp_path / "batch2"
    src2.mkdir()
    _write_csv(
        src2 / "sales.csv",
        [
            [
                "order_id",
                "order_line_id",
                "order_date",
                "store_id",
                "store_name",
                "sku_code",
                "sku_name",
                "category",
                "quantity",
                "amount",
                "line_refund_amount",
                "line_refund_quantity",
                "cost_price",
                "order_status_code",
            ],
            [
                "B2-1",
                "L3",
                "2026-08-10",
                "EXT-1",
                "甲店旧名",
                "SKU-R1",
                "测试品",
                "饮品",
                "2",
                "20.00",
                "0.00",
                "0",
                "6.00",
                "5",
            ],
        ],
    )
    with Session(admin_engine) as s:
        r1 = run_file_import_connector(
            mpath, source_dir=src1, tenant_id=tid, dry_run=False, session=s, instance_dir=inst_dir
        )
        s.commit()
        assert r1.to_dict()["contract_status"] == "passed"
        r2 = run_file_import_connector(
            mpath, source_dir=src2, tenant_id=tid, dry_run=False, session=s, instance_dir=inst_dir
        )
        s.commit()
        assert r2.to_dict()["contract_status"] == "passed"
        aliases = s.scalar(
            text(
                "SELECT aliases FROM std_customers"
                " WHERE tenant_id = :t AND external_code = 'EXT-1'"
            ),
            {"t": tid},
        )
        assert "甲店旧名" in list(aliases or [])


