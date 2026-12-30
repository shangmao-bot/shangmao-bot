"""ZK1-08 契约测试：区分库存未知、真实零、多批次聚合、异仓/残次隔离与角色成本边界（T10）。"""

from __future__ import annotations

import json
import secrets
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api import ai_advisor
from shangmao.api.app import create_app

pytestmark = pytest.mark.contract


def _seed_base_master(db: Any, tid: str) -> dict[str, int]:
    bid = int(
        db.execute(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, '2026-09-30T23:59:59+08:00', 'zk1-08', :bh)"
                " RETURNING batch_id"
            ),
            {"t": tid, "bh": f"zk1-08-{tid}"},
        ).scalar_one()
    )
    cid = int(
        db.execute(
            text(
                "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                " VALUES (:t, 'C-INV-1', '松林超市', 'terminal') RETURNING customer_id"
            ),
            {"t": tid},
        ).scalar_one()
    )
    db.execute(
        text(
            "INSERT INTO std_assignments"
            " (tenant_id, customer_id, rep_user_id, valid_from,"
            "  assignment_source, import_batch_id)"
            " VALUES (:t, :c, 'rep-a', '2026-01-01', 'erp_master', :b)"
        ),
        {"t": tid, "c": cid, "b": bid},
    )
    wh_main = int(
        db.execute(
            text(
                "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                " VALUES (:t, '一号主仓', 'main', TRUE) RETURNING warehouse_id"
            ),
            {"t": tid},
        ).scalar_one()
    )
    wh_sub = int(
        db.execute(
            text(
                "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                " VALUES (:t, '二号分仓', 'main', TRUE) RETURNING warehouse_id"
            ),
            {"t": tid},
        ).scalar_one()
    )
    wh_dmg = int(
        db.execute(
            text(
                "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                " VALUES (:t, '残次隔离仓', 'damaged', FALSE) RETURNING warehouse_id"
            ),
            {"t": tid},
        ).scalar_one()
    )
    p_tea = int(
        db.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category, unit_cost_cents)"
                " VALUES (:t, 'GT-2026', '清润绿茶', '饮料', 1000) RETURNING product_id"
            ),
            {"t": tid},
        ).scalar_one()
    )
    p_juice = int(
        db.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category, unit_cost_cents)"
                " VALUES (:t, 'OJ-2026', '鲜橙果汁', '饮料', 1500) RETURNING product_id"
            ),
            {"t": tid},
        ).scalar_one()
    )
    p_exp = int(
        db.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category, unit_cost_cents)"
                " VALUES (:t, 'MK-2026', '纯牛奶', '乳品', 2000) RETURNING product_id"
            ),
            {"t": tid},
        ).scalar_one()
    )
    # 写入 9 月完整销售与退货覆盖，使周转天数依赖就绪
    oid = int(
        db.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  delivery_store_id, order_status, batch_id)"
                " VALUES (:t, 'SO-INV-01', '2026-09-30', now(), :c, :c, 'confirmed', :b)"
                " RETURNING order_id"
            ),
            {"t": tid, "c": cid, "b": bid},
        ).scalar_one()
    )
    db.execute(
        text(
            "INSERT INTO std_sales_order_lines"
            " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
            "  trade_unit_price_cents, base_unit, base_qty, cost_amount_cents)"
            " VALUES"
            " (:t, :o, :pt, '箱', 30, 1500, '箱', 30, 30000),"
            " (:t, :o, :pj, '箱', 30, 2000, '箱', 30, 45000)"
        ),
        {"t": tid, "o": oid, "pt": p_tea, "pj": p_juice},
    )
    db.execute(
        text(
            "INSERT INTO sync_batch_coverage"
            " (tenant_id, batch_id, domain, business_date, status, reason)"
            " SELECT :t, :b, dom, d::date, 'complete', 'zk1-08'"
            " FROM unnest(ARRAY['sales_lines', 'returns']) AS dom"
            " CROSS JOIN generate_series('2026-09-01'::date, '2026-09-30'::date, '1 day') AS d"
            " ON CONFLICT DO NOTHING"
        ),
        {"t": tid, "b": bid},
    )
    return {
        "batch_id": bid,
        "cust_id": cid,
        "wh_main": wh_main,
        "wh_sub": wh_sub,
        "wh_dmg": wh_dmg,
        "p_tea": p_tea,
        "p_juice": p_juice,
        "p_exp": p_exp,
    }


def test_zk1_08_t10_inventory_unknown_vs_zero_sku_batch_isolation_and_roles(
    seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-08-link-secret-00000000000000")
    pwd = secrets.token_urlsafe(16)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    tid = f"{seed.tenant_id}-zk108"
    with seed.session() as db, db.begin():
        ids = _seed_base_master(db, tid)

    qparams = {
        "local": 1,
        "period_start": "2026-09-01",
        "period_end": "2026-10-01",
        "as_of_date": "2026-09-30",
    }

    def _chat(
        client: TestClient,
        user: str,
        msg: str,
        *,
        extra_params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ai_advisor.reset_advisor_rate_limits()
        r = client.post(
            "/api/workbench/advisor/chat",
            params={**qparams, **(extra_params or {})},
            auth=(user, pwd),
            headers={"X-SMB-CSRF": "1"},
            json={"message": msg, "advisor_channel": "local", "allow_llm_polish": False},
        )
        assert r.status_code == 200, r.text
        return r.json()

    with TestClient(create_app(local_identity=(tid, "boss-1", "boss"))) as boss_c:
        # 1a) 既无库存快照也无采购单：绝不能报“快过期风险 0 项 / 缺货风险 0 项”
        r_missing_both = _chat(boss_c, "boss-1", "仓库里有哪些快过期和缺货的货？")
        blob_mb = " ".join([r_missing_both["reply"], *r_missing_both["bullets"]])
        assert "待核" in r_missing_both["reply"]
        assert "快过期风险 0 项" not in blob_mb, blob_mb
        assert "缺货风险 0 项" not in blob_mb, blob_mb

        # 1b) 有采购订单、但缺库存快照（分开试验）：库存指标仍须标待核不报 0，采购单如实展示 1 单
        with seed.session() as db, db.begin():
            poid = int(
                db.execute(
                    text(
                        "INSERT INTO std_purchase_orders"
                        " (tenant_id, doc_no, business_date, posted_at, supplier_name,"
                        "  po_status, batch_id)"
                        " VALUES (:t, 'PO-0901', '2026-09-05', now(), '源头茶厂', 'confirmed', :b)"
                        " RETURNING po_id"
                    ),
                    {"t": tid, "b": ids["batch_id"]},
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO std_purchase_order_lines"
                    " (tenant_id, po_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :po, :pt, '箱', 50, 1000, '箱', 50)"
                ),
                {"t": tid, "po": poid, "pt": ids["p_tea"]},
            )

        r_po_only = _chat(boss_c, "boss-1", "仓库里有哪些快过期和缺货的货？")
        blob_po = " ".join([r_po_only["reply"], *r_po_only["bullets"]])
        assert "待核" in r_po_only["reply"]
        assert "快过期风险 0 项" not in blob_po, blob_po
        assert "1 单" in blob_po, blob_po

        # 2) 导入库存快照但删除采购订单（分开试验“有快照、缺采购单” + 真实零临期）
        with seed.session() as db, db.begin():
            db.execute(
                text("DELETE FROM std_purchase_order_lines WHERE tenant_id = :t"), {"t": tid}
            )
            db.execute(text("DELETE FROM std_purchase_orders WHERE tenant_id = :t"), {"t": tid})
            # 清润绿茶：主仓 40 箱，效期 2027-06-30（健康、0 临期）
            db.execute(
                text(
                    "INSERT INTO std_inventory_snapshots"
                    " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, allocated,"
                    "  available, expiry_date, book_value_cents, unit_cost_cents, cost_source)"
                    " VALUES (:t, '2026-09-30', :w, :p, 40, 0, 40, '2027-06-30',"
                    "  40000, 1000, 'snapshot_total')"
                ),
                {"t": tid, "w": ids["wh_main"], "p": ids["p_tea"]},
            )

        # 完整覆盖且没有临期：可以诚实报 0 项临期，且注明采购订单未导入（不报采购 0 单）
        r_true_zero = _chat(boss_c, "boss-1", "仓库里有哪些快过期的货？")
        blob_tz = " ".join([r_true_zero["reply"], *r_true_zero["bullets"]])
        assert "快过期风险 0 项" in r_true_zero["reply"]
        assert "采购" in blob_tz
        assert ("尚未导入" in blob_tz or "未导入" in blob_tz)

        # 3) S5 商品隔离 + 多批次聚合 + 异仓/过期品/残次隔离仓各自口径
        with seed.session() as db, db.begin():
            # 鲜橙果汁：一号主仓 2 批真临期（12 箱 2026-10-08 + 18 箱 2026-10-20，合计 2 批 30 箱）
            juice_lots = json.dumps(
                [
                    {
                        "on_hand": "12",
                        "available": "12",
                        "expiry_date": "2026-10-08",
                        "unit_cost_cents": 1500,
                    },
                    {
                        "on_hand": "18",
                        "available": "18",
                        "expiry_date": "2026-10-20",
                        "unit_cost_cents": 1500,
                    },
                ]
            )
            db.execute(
                text(
                    "INSERT INTO std_inventory_snapshots"
                    " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, allocated,"
                    "  available, expiry_date, expiry_lots, book_value_cents, unit_cost_cents,"
                    "  cost_source)"
                    " VALUES (:t, '2026-09-30', :w, :p, 30, 0, 30, '2026-10-08',"
                    "  CAST(:lots AS jsonb), 45000, 1500, 'snapshot_total')"
                ),
                {"t": tid, "w": ids["wh_main"], "p": ids["p_juice"], "lots": juice_lots},
            )
            # 二号分仓：鲜橙果汁还有 1 批临期（5 箱 2026-10-15）
            db.execute(
                text(
                    "INSERT INTO std_inventory_snapshots"
                    " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, allocated,"
                    "  available, expiry_date, book_value_cents, unit_cost_cents, cost_source)"
                    " VALUES (:t, '2026-09-30', :w, :p, 5, 0, 5, '2026-10-15',"
                    "  7500, 1500, 'snapshot_total')"
                ),
                {"t": tid, "w": ids["wh_sub"], "p": ids["p_juice"]},
            )
            # 纯牛奶：一号主仓整批已过期（2026-09-10，8 箱 -> 过期死货，绝不能混入可售临期批次！）
            db.execute(
                text(
                    "INSERT INTO std_inventory_snapshots"
                    " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, allocated,"
                    "  available, expiry_date, book_value_cents, unit_cost_cents, cost_source)"
                    " VALUES (:t, '2026-09-30', :w, :p, 8, 0, 8, '2026-09-10',"
                    "  16000, 2000, 'snapshot_total')"
                ),
                {"t": tid, "w": ids["wh_main"], "p": ids["p_exp"]},
            )
            # 残次隔离仓：清润绿茶 6 箱（2026-10-05），物理隔离不混入可售临期
            db.execute(
                text(
                    "INSERT INTO std_inventory_snapshots"
                    " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, allocated,"
                    "  available, expiry_date, book_value_cents, unit_cost_cents, cost_source)"
                    " VALUES (:t, '2026-09-30', :w, :p, 6, 0, 6, '2026-10-05',"
                    "  6000, 1000, 'snapshot_total')"
                ),
                {"t": tid, "w": ids["wh_dmg"], "p": ids["p_tea"]},
            )

        # S5 核心断言：问清润绿茶临期 -> 不出现果汁/牛奶，不出现“可售临期批次 1/2/3 批”
        r_tea = _chat(boss_c, "boss-1", "清润绿茶现在有快过期的临期库存吗？")
        tea_blob = " ".join(
            [
                r_tea["reply"],
                *r_tea["bullets"],
                *[f"{m['label']}:{m['value']}:{m['sub']}" for m in r_tea["metrics"]],
            ]
        )
        assert "鲜橙果汁" not in tea_blob, tea_blob
        assert "纯牛奶" not in tea_blob, tea_blob
        assert "快过期风险 0 项" in r_tea["reply"], r_tea["reply"]
        assert "可售临期批次 0 批" in tea_blob, tea_blob

        # 问鲜橙果汁（一号主仓筛选）：命中 2 批、合计 30（不含二号分仓 5 箱与纯牛奶死货）
        r_juice_wh1 = _chat(
            boss_c,
            "boss-1",
            "鲜橙果汁有哪些快过期的临期库存？",
            extra_params={"warehouse": "一号主仓"},
        )
        j1_blob = " ".join(
            [
                r_juice_wh1["reply"],
                *r_juice_wh1["bullets"],
                *[f"{m['label']}:{m['value']}:{m['sub']}" for m in r_juice_wh1["metrics"]],
            ]
        )
        assert "2 批" in j1_blob, j1_blob
        assert "30" in j1_blob, j1_blob
        assert "二号分仓" not in j1_blob, j1_blob
        assert "纯牛奶" not in j1_blob, j1_blob

        # 问鲜橙果汁（全仓）：主仓 2 批(30) + 分仓 1 批(5) = 3 批、合计 35
        r_juice_all = _chat(boss_c, "boss-1", "鲜橙果汁有哪些快过期的临期库存？")
        ja_blob = " ".join(
            [
                r_juice_all["reply"],
                *r_juice_all["bullets"],
                *[f"{m['label']}:{m['value']}:{m['sub']}" for m in r_juice_all["metrics"]],
            ]
        )
        assert "3 批" in ja_blob, ja_blob
        assert "35" in ja_blob, ja_blob

        # 问纯牛奶（仅已过期死货 1 批）：不混入“可售临期批次”或输出“剩 -20 天”
        r_milk = _chat(boss_c, "boss-1", "纯牛奶的临期和过期库存情况怎么样？")
        mk_blob = " ".join(
            [
                r_milk["reply"],
                *r_milk["bullets"],
                *[f"{m['label']}:{m['value']}:{m['sub']}" for m in r_milk["metrics"]],
            ]
        )
        assert "已过期死货 1 批" in r_milk["reply"], r_milk["reply"]
        assert "可售临期批次 0 批" in mk_blob, mk_blob
        assert "剩 -" not in mk_blob, mk_blob

        # 4) 未支持的单店库存粒度：问“松林超市有多少快过期的库存？”须说明仓库维度不支持门店拆分
        r_store_inv = _chat(boss_c, "boss-1", "松林超市有多少快过期的临期库存？")
        assert "仓库" in r_store_inv["reply"], r_store_inv["reply"]
        assert (
            "不支持" in r_store_inv["reply"] or "待核" in r_store_inv["reply"]
        ), r_store_inv["reply"]
        assert "鲜橙果汁" not in " ".join([r_store_inv["reply"], *r_store_inv["bullets"]])

        # 5) 经营体检与库存卡口径相符（全仓：快过期 2 项 SKU×仓、已过期死货 1 批）
        r_health = _chat(boss_c, "boss-1", "帮我做个本月全盘经营健康体检")
        h_blob = " ".join(
            [
                r_health["reply"],
                *r_health["bullets"],
                *[f"{m['label']}:{m['value']}:{m['sub']}" for m in r_health["metrics"]],
            ]
        )
        assert "临期 2 项" in h_blob, h_blob
        assert "死货 1 批" in h_blob, h_blob

    # 6) 角色成本字段硬隔离：ops 与 sales 查临期库存绝不返回成本金额、在库估值或利润推断
    with TestClient(create_app(local_identity=(tid, "ops-1", "ops"))) as ops_c:
        r_ops = _chat(ops_c, "ops-1", "鲜橙果汁有哪些快过期的临期库存？")
        ops_blob = json.dumps(r_ops, ensure_ascii=False)
        assert "账面成本" not in ops_blob
        assert "在库总估值" not in ops_blob
        assert "450.00" not in ops_blob
        assert "525.00" not in ops_blob
        assert "3 批" in ops_blob

    with TestClient(create_app(local_identity=(tid, "rep-a", "sales"))) as sales_c:
        r_sales = _chat(sales_c, "rep-a", "清润绿茶可卖库存怎么样？")
        sales_blob = json.dumps(r_sales, ensure_ascii=False)
        assert "鲜橙果汁" not in sales_blob
        assert "纯牛奶" not in sales_blob
        assert "成本" not in sales_blob
        assert "400.00" not in sales_blob
