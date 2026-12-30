"""ZK1-09（及后续 ZK1-10）契约测试：阻止单店/局部与全公司应收混算（T11）。"""

from __future__ import annotations

import json
import secrets
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api import ai_advisor, cloud_advisor
from shangmao.api.app import create_app
from shangmao.api.cockpit_schemas import AdvisorChatResponse

pytestmark = pytest.mark.contract


def _seed_s6_finance_ledger(db: Any, tid: str) -> dict[str, Any]:
    """写入 S6 合成财务账本（2026-09）：
    - 松林超市（送达店，结算户为宏达集团总部）：毛销 1,000.00 元，销退 100.00 元，净销 900.00 元；
      毛销成本 800.00 元，销退回冲成本 80.00 元 -> 已冲回毛利一 180.00 元，毛利率 20.0%。
    - 全公司应收快照（2026-09-30）：水岸超市 2,000.00 元 + 宏达集团总部 2,500.00 元 = 4,500.00 元
      （若错误除以松林单店净销 900.00 元，会算出荒谬的 500.0%！）。
    """
    bid = int(
        db.execute(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, '2026-09-30T23:59:59+08:00', 'zk1-s6', :bh)"
                " RETURNING batch_id"
            ),
            {"t": tid, "bh": f"zk1-s6-{tid}"},
        ).scalar_one()
    )
    c_sl = int(
        db.execute(
            text(
                "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                " VALUES (:t, 'S6-SL', '松林超市', 'terminal') RETURNING customer_id"
            ),
            {"t": tid},
        ).scalar_one()
    )
    c_sa = int(
        db.execute(
            text(
                "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                " VALUES (:t, 'S6-SA', '水岸超市', 'terminal') RETURNING customer_id"
            ),
            {"t": tid},
        ).scalar_one()
    )
    c_hq = int(
        db.execute(
            text(
                "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                " VALUES (:t, 'S6-HQ', '宏达连锁结算总部', 'chain_hq') RETURNING customer_id"
            ),
            {"t": tid},
        ).scalar_one()
    )
    db.execute(
        text(
            "INSERT INTO std_assignments"
            " (tenant_id, customer_id, rep_user_id, valid_from,"
            "  assignment_source, import_batch_id)"
            " VALUES"
            " (:t, :sl, 'rep-a', '2026-01-01', 'erp_master', :b),"
            " (:t, :sa, 'rep-b', '2026-01-01', 'erp_master', :b)"
        ),
        {"t": tid, "sl": c_sl, "sa": c_sa, "b": bid},
    )
    p_tea = int(
        db.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category, unit_cost_cents)"
                " VALUES (:t, 'GT-S6', '清润绿茶', '饮料', 8000) RETURNING product_id"
            ),
            {"t": tid},
        ).scalar_one()
    )
    # 9 月销售单：集团总部结算、送达松林超市，10 箱 × 100.00 = 1,000.00 元，成本 800.00 元
    oid_sl = int(
        db.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  delivery_store_id, order_status, batch_id)"
                " VALUES (:t, 'SO-S6-SL09', '2026-09-30', now(), :hq, :sl, 'confirmed', :b)"
                " RETURNING order_id"
            ),
            {"t": tid, "hq": c_hq, "sl": c_sl, "b": bid},
        ).scalar_one()
    )
    line_sl = int(
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, cost_amount_cents)"
                " VALUES (:t, :o, :p, '箱', 10, 10000, '箱', 10, 80000)"
                " RETURNING line_id"
            ),
            {"t": tid, "o": oid_sl, "p": p_tea},
        ).scalar_one()
    )
    # 9 月退货单：松林退 1 箱 × 100.00 = 100.00 元，关联原单行回冲成本 80.00 元
    rid_sl = int(
        db.execute(
            text(
                "INSERT INTO std_returns"
                " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                "  return_status, batch_id)"
                " VALUES (:t, 'RT-S6-SL09', '2026-09-30', now(), :sl, 'confirmed', :b)"
                " RETURNING return_id"
            ),
            {"t": tid, "sl": c_sl, "b": bid},
        ).scalar_one()
    )
    db.execute(
        text(
            "INSERT INTO std_return_lines"
            " (tenant_id, return_id, product_id, source_order_id, source_line_id,"
            "  trade_unit, trade_qty, trade_unit_price_cents, base_unit, base_qty)"
            " VALUES (:t, :r, :p, :o, :sl_line, '箱', 1, 10000, '箱', 1)"
        ),
        {"t": tid, "r": rid_sl, "p": p_tea, "o": oid_sl, "sl_line": line_sl},
    )
    # 水岸超市另有一笔 9 月销售 2,100.00 元（使全公司净销 = 900 + 2,100 = 3,000.00 元）
    oid_sa = int(
        db.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  delivery_store_id, order_status, batch_id)"
                " VALUES (:t, 'SO-S6-SA09', '2026-09-25', now(), :sa, :sa, 'confirmed', :b)"
                " RETURNING order_id"
            ),
            {"t": tid, "sa": c_sa, "b": bid},
        ).scalar_one()
    )
    db.execute(
        text(
            "INSERT INTO std_sales_order_lines"
            " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
            "  trade_unit_price_cents, base_unit, base_qty, cost_amount_cents)"
            " VALUES (:t, :o, :p, '箱', 21, 10000, '箱', 21, 168000)"
        ),
        {"t": tid, "o": oid_sa, "p": p_tea},
    )
    # 全公司应收快照（4,500.00 元 = 水岸 2,000 + 集团总部 2,500；松林门店本身无独立 AR 映射行）
    db.execute(
        text(
            "INSERT INTO std_ar_snapshots"
            " (tenant_id, snapshot_date, customer_id, balance_cents, snapshot_scope)"
            " VALUES"
            " (:t, '2026-09-30', :sa, 200000, 'full'),"
            " (:t, '2026-09-30', :hq, 250000, 'full')"
        ),
        {"t": tid, "sa": c_sa, "hq": c_hq},
    )
    # 一笔未核销到具体旧单的先付新单收款（缺 std_payment_allocations）
    db.execute(
        text(
            "INSERT INTO std_payments"
            " (tenant_id, doc_no, business_date, posted_at, customer_id, amount_cents, batch_id)"
            " VALUES (:t, 'PAY-S6-01', '2026-09-28', now(), :hq, 50000, :b)"
        ),
        {"t": tid, "hq": c_hq, "b": bid},
    )
    db.execute(
        text(
            "INSERT INTO sync_batch_coverage"
            " (tenant_id, batch_id, domain, business_date, status, reason)"
            " SELECT :t, :b, dom, d::date, 'complete', 'zk1-s6'"
            " FROM unnest(ARRAY['sales_lines', 'returns']) AS dom"
            " CROSS JOIN generate_series('2026-08-01'::date, '2026-09-30'::date, '1 day') AS d"
            " ON CONFLICT DO NOTHING"
        ),
        {"t": tid, "b": bid},
    )
    ck_rows = (
        db.execute(
            text(
                "SELECT customer_id, canonical_key FROM v_canonical_customers WHERE tenant_id = :t"
            ),
            {"t": tid},
        )
        .mappings()
        .all()
    )
    ck_by_id = {int(r["customer_id"]): str(r["canonical_key"]) for r in ck_rows}
    return {
        "batch_id": bid,
        "c_sl": c_sl,
        "c_sa": c_sa,
        "c_hq": c_hq,
        "p_tea": p_tea,
        "oid_sl": oid_sl,
        "line_sl": line_sl,
        "songlin_ck": ck_by_id[c_sl],
        "shuian_ck": ck_by_id[c_sa],
    }


def test_zk1_09_t11_block_company_ar_in_scoped_views_while_keeping_company_finance(
    seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-09-link-secret-00000000000000")
    pwd = secrets.token_urlsafe(16)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    tid = f"{seed.tenant_id}-zk109"
    with seed.session() as db, db.begin():
        s6 = _seed_s6_finance_ledger(db, tid)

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

    with TestClient(create_app(local_identity=(tid, "fin-1", "finance"))) as fin_c:
        # 1) S6 单店体检（松林净销 900，全盘应收 4,500）：禁出现 500%、应收症结或外发应收信号
        r_store_bh = _chat(fin_c, "fin-1", "松林超市本月为什么不赚钱，帮我做个门店体检")
        store_blob = json.dumps(r_store_bh, ensure_ascii=False)
        assert "900.00" in store_blob
        assert "500.0%" not in store_blob, store_blob
        assert "500%" not in store_blob, store_blob
        assert "4,500.00" not in store_blob, store_blob
        assert "4500" not in store_blob, store_blob
        assert "应收欠款占比" not in store_blob, store_blob
        assert "应收欠款占本期净销" not in store_blob, store_blob
        assert "重点欠款客户" not in store_blob, store_blob
        assert "水岸超市" not in store_blob, store_blob
        assert "宏达连锁结算总部" not in store_blob, store_blob

        pkt, _, _, _ = cloud_advisor.build_cloud_signal_bundle(
            local_draft=AdvisorChatResponse.model_validate(r_store_bh),
            viewer_role="finance",
            mode="expert",
            protocol_version="2",
        )
        sig_codes = [f["metric_code"] for f in pkt["signal_facts"]]
        assert "ar_overdue_ratio" not in sig_codes, sig_codes

        # 单品 / 品类局部体检同样不混入全盘应收比率
        r_sku_bh = _chat(
            fin_c,
            "fin-1",
            "清润绿茶本月经营体检，有什么问题？",
            extra_params={"sku": "GT-S6"},
        )
        sku_blob = json.dumps(r_sku_bh, ensure_ascii=False)
        assert "应收欠款占比" not in sku_blob, sku_blob
        assert "重点欠款客户" not in sku_blob, sku_blob

        # 单品费用/应收问答：不把全公司 4,500.00 冒充单品欠款
        r_sku_exp = _chat(fin_c, "fin-1", "清润绿茶现在应收欠款是多少？")
        assert "4,500.00" not in r_sku_exp["reply"], r_sku_exp["reply"]

        # 2) 保留单店应收直接查询现有边界（集团结算/先付新单/缺映射时不声称单店精确欠款或逾期）
        r_store_ar = _chat(fin_c, "fin-1", "松林超市现在欠款和逾期多少？")
        assert "不支持按单个门店" in r_store_ar["reply"], r_store_ar["reply"]
        assert "4,500.00" not in r_store_ar["reply"]
        assert "2,500.00" not in r_store_ar["reply"]

        # 3) 历史截数（2026-08-31 早于 2026-09-30 应收快照）：全盘体检也不编造应收占比或逾期
        r_aug_bh = _chat(
            fin_c,
            "fin-1",
            "给我诊断一下公司经营主要问题出在哪里",
            extra_params={
                "period_start": "2026-08-01",
                "period_end": "2026-09-01",
                "as_of_date": "2026-08-31",
            },
        )
        aug_blob = json.dumps(r_aug_bh, ensure_ascii=False)
        assert "应收欠款占本期净销" not in aug_blob

        # 4) 财务查全公司原有同口径结果保持一致（全盘净销 3,000，全盘应收 4,500 -> 150.0%）
        r_co_bh_1 = _chat(fin_c, "fin-1", "给我诊断一下目前公司经营主要的问题出在哪里")
        co_blob_1 = json.dumps(r_co_bh_1, ensure_ascii=False)
        assert "4,500.00" in co_blob_1, co_blob_1
        assert "150.0%" in co_blob_1, co_blob_1
        r_co_ar_1 = _chat(fin_c, "fin-1", "现在全公司客户应收欠款合计是多少？")
        assert "4,500.00" in r_co_ar_1["reply"], r_co_ar_1["reply"]

        # 5) 只改变全盘应收（4,500 -> 9,000），单店判断一字不变，全盘同步更新为 9,000（300.0%）
        with seed.session() as db, db.begin():
            db.execute(
                text(
                    "UPDATE std_ar_snapshots SET balance_cents = 700000"
                    " WHERE tenant_id = :t AND customer_id = :hq"
                ),
                {"t": tid, "hq": s6["c_hq"]},
            )

        r_store_bh_after = _chat(fin_c, "fin-1", "松林超市本月为什么不赚钱，帮我做个门店体检")
        assert r_store_bh_after["reply"] == r_store_bh["reply"]
        assert r_store_bh_after["metrics"] == r_store_bh["metrics"]
        assert r_store_bh_after["bullets"] == r_store_bh["bullets"]

        r_co_bh_2 = _chat(fin_c, "fin-1", "给我诊断一下目前公司经营主要的问题出在哪里")
        co_blob_2 = json.dumps(r_co_bh_2, ensure_ascii=False)
        assert "9,000.00" in co_blob_2, co_blob_2
        assert "300.0%" in co_blob_2, co_blob_2


def test_zk1_10_t12_gp1_return_reversal_evidence_across_chat_health_and_edge_cases(
    seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-10-link-secret-00000000000000")
    pwd = secrets.token_urlsafe(16)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    tid = f"{seed.tenant_id}-zk110"
    with seed.session() as db, db.begin():
        s6 = _seed_s6_finance_ledger(db, tid)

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

    with TestClient(create_app(local_identity=(tid, "fin-1", "finance"))) as fin_c:
        # 1) S6 核心手算真值（松林超市）：毛销 1,000、销退 100、净销 900、毛利一 180、毛利率 20.0%
        r_mw = _chat(fin_c, "fin-1", "松林超市本月赚了多少毛利、毛利率怎么样？")
        r_bh = _chat(fin_c, "fin-1", "松林超市本月为什么不赚钱，帮我做个门店体检")
        for label_tag, resp in (("margin_waterfall", r_mw), ("business_health", r_bh)):
            blob = json.dumps(resp, ensure_ascii=False)
            assert "900.00" in blob, (label_tag, blob)
            assert "180.00" in blob, (label_tag, blob)
            assert "20.0%" in blob, (label_tag, blob)
            for forbidden in (
                "未扣销退",
                "尚未扣减退货",
                "按退货前",
                "低于账面毛利",
                "比账面毛利更薄",
            ):
                assert forbidden not in blob, (label_tag, forbidden, blob)

        # 2) 零退货（水岸超市：毛销 2,100、销退 0、成本 1,680 -> 毛利一 420、毛利率 20.0%）
        r_zero_ret = _chat(fin_c, "fin-1", "水岸超市本月赚了多少毛利、毛利率怎么样？")
        z_blob = json.dumps(r_zero_ret, ensure_ascii=False)
        assert "2,100.00" in z_blob
        assert "420.00" in z_blob
        assert "20.0%" in z_blob

        # 3) 1% 销退率阈值前后（0.8% 与 1.2% 已关联原单回冲）：均如实报已冲回毛利，不翻转报错
        tid_1pct = f"{seed.tenant_id}-zk110pct"
        with seed.session() as db, db.begin():
            b1 = int(
                db.execute(
                    text(
                        "INSERT INTO sync_batches"
                        " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                        " VALUES (:t, '2026-09-30T23:59:59+08:00', 'zk1-10p', :bh)"
                        " RETURNING batch_id"
                    ),
                    {"t": tid_1pct, "bh": f"zk1-10p-{tid_1pct}"},
                ).scalar_one()
            )
            c1 = int(
                db.execute(
                    text(
                        "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                        " VALUES (:t, 'C-1P', '百货中心店', 'terminal') RETURNING customer_id"
                    ),
                    {"t": tid_1pct},
                ).scalar_one()
            )
            p1 = int(
                db.execute(
                    text(
                        "INSERT INTO std_products"
                        " (tenant_id, sku, name, base_category, unit_cost_cents)"
                        " VALUES (:t, 'SKU-1P', '精酿啤酒', '酒水', 8000) RETURNING product_id"
                    ),
                    {"t": tid_1pct},
                ).scalar_one()
            )
            o1 = int(
                db.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  delivery_store_id, order_status, batch_id)"
                        " VALUES (:t, 'SO-1P', '2026-09-30', now(), :c, :c, 'confirmed', :b)"
                        " RETURNING order_id"
                    ),
                    {"t": tid_1pct, "c": c1, "b": b1},
                ).scalar_one()
            )
            # 100 箱 × 100.00 = 10,000.00 元，成本 8,000.00 元
            l1 = int(
                db.execute(
                    text(
                        "INSERT INTO std_sales_order_lines"
                        " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                        "  trade_unit_price_cents, base_unit, base_qty, cost_amount_cents)"
                        " VALUES (:t, :o, :p, '箱', 100, 10000, '箱', 100, 800000)"
                        " RETURNING line_id"
                    ),
                    {"t": tid_1pct, "o": o1, "p": p1},
                ).scalar_one()
            )
            # 先退 0.8 箱 = 80.00 元（销退率 0.8% < 1%）：净销 9,920.00，毛利一 1,984.00（20.0%）
            rt1 = int(
                db.execute(
                    text(
                        "INSERT INTO std_returns"
                        " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                        "  return_status, batch_id)"
                        " VALUES (:t, 'RT-08P', '2026-09-25', now(), :c, 'confirmed', :b)"
                        " RETURNING return_id"
                    ),
                    {"t": tid_1pct, "c": c1, "b": b1},
                ).scalar_one()
            )
            rl1 = int(
                db.execute(
                    text(
                        "INSERT INTO std_return_lines"
                        " (tenant_id, return_id, product_id, source_order_id, source_line_id,"
                        "  trade_unit, trade_qty, trade_unit_price_cents, base_unit, base_qty)"
                        " VALUES (:t, :r, :p, :o, :l, '箱', 0.8, 10000, '箱', 0.8)"
                        " RETURNING line_id"
                    ),
                    {"t": tid_1pct, "r": rt1, "p": p1, "o": o1, "l": l1},
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO sync_batch_coverage"
                    " (tenant_id, batch_id, domain, business_date, status, reason)"
                    " SELECT :t, :b, dom, d::date, 'complete', 'zk1-10p'"
                    " FROM unnest(ARRAY['sales_lines', 'returns']) AS dom"
                    " CROSS JOIN generate_series("
                    "   '2026-09-01'::date, '2026-09-30'::date, '1 day'"
                    " ) AS d"
                    " ON CONFLICT DO NOTHING"
                ),
                {"t": tid_1pct, "b": b1},
            )

        with TestClient(create_app(local_identity=(tid_1pct, "fin-1", "finance"))) as c_1p:
            r_08 = _chat(c_1p, "fin-1", "本月赚了多少毛利、毛利率怎么样？")
            b_08 = json.dumps(r_08, ensure_ascii=False)
            assert "9,920.00" in b_08
            assert "1,984.00" in b_08
            assert "20.0%" in b_08
            assert "未扣销退" not in b_08

            # 调至 1.2 箱 = 120.00 元（销退率 1.2% > 1%）：净销 9,880.00，毛利一 1,976.00（20.0%）
            with seed.session() as db, db.begin():
                db.execute(
                    text(
                        "UPDATE std_return_lines SET trade_qty = 1.2, base_qty = 1.2"
                        " WHERE tenant_id = :t AND line_id = :rl"
                    ),
                    {"t": tid_1pct, "rl": rl1},
                )
            r_12 = _chat(c_1p, "fin-1", "本月赚了多少毛利、毛利率怎么样？")
            b_12 = json.dumps(r_12, ensure_ascii=False)
            assert "9,880.00" in b_12
            assert "1,976.00" in b_12
            assert "20.0%" in b_12
            assert "未扣销退" not in b_12
            assert "按退货前" not in b_12

            # 4) 部分缺成本（新增无成本品销售 500 元）：净销 10,380，分母 9,880，毛利一 1,976
            with seed.session() as db, db.begin():
                p_nocost = int(
                    db.execute(
                        text(
                            "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                            " VALUES (:t, 'SKU-NC', '无进价新品', '酒水') RETURNING product_id"
                        ),
                        {"t": tid_1pct},
                    ).scalar_one()
                )
                db.execute(
                    text(
                        "INSERT INTO std_sales_order_lines"
                        " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                        "  trade_unit_price_cents, base_unit, base_qty)"
                        " VALUES (:t, :o, :p, '箱', 5, 10000, '箱', 5)"
                    ),
                    {"t": tid_1pct, "o": o1, "p": p_nocost},
                )
            r_part = _chat(c_1p, "fin-1", "本月赚了多少毛利、毛利率怎么样？")
            b_part = json.dumps(r_part, ensure_ascii=False)
            assert "10,380.00" in b_part
            assert "1,976.00" in b_part
            assert "20.0%" in b_part
            assert "500.00" in b_part
            assert "未扣销退" not in b_part

            # 5) 销退缺原单关联（无 source_line_id 的退货 200 元）：须提示缺原单未回冲成本
            with seed.session() as db, db.begin():
                rt_unlinked = int(
                    db.execute(
                        text(
                            "INSERT INTO std_returns"
                            " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                            "  return_status, batch_id)"
                            " VALUES (:t, 'RT-NOLINK', '2026-09-27', now(), :c, 'confirmed', :b)"
                            " RETURNING return_id"
                        ),
                        {"t": tid_1pct, "c": c1, "b": b1},
                    ).scalar_one()
                )
                db.execute(
                    text(
                        "INSERT INTO std_return_lines"
                        " (tenant_id, return_id, product_id,"
                        "  trade_unit, trade_qty, trade_unit_price_cents, base_unit, base_qty)"
                        " VALUES (:t, :r, :p, '箱', 2, 10000, '箱', 2)"
                    ),
                    {"t": tid_1pct, "r": rt_unlinked, "p": p1},
                )
            r_unlink = _chat(c_1p, "fin-1", "本月赚了多少毛利、毛利率怎么样？")
            b_unlink = json.dumps(r_unlink, ensure_ascii=False)
            assert "10,180.00" in b_unlink
            assert "200.00" in b_unlink
            assert ("缺原单" in b_unlink or "未回冲" in b_unlink)

        # 6) 超额退货与红冲恢复（原单 10 箱，累计退 12 箱 > 10 箱转待核；红冲后恢复 180 / 20%）
        with seed.session() as db, db.begin():
            rt_over = int(
                db.execute(
                    text(
                        "INSERT INTO std_returns"
                        " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                        "  return_status, batch_id)"
                        " VALUES (:t, 'RT-S6-OVER', '2026-09-30', now(), :sl, 'confirmed', :b)"
                        " RETURNING return_id"
                    ),
                    {"t": tid, "sl": s6["c_sl"], "b": s6["batch_id"]},
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO std_return_lines"
                    " (tenant_id, return_id, product_id, source_order_id, source_line_id,"
                    "  trade_unit, trade_qty, trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :r, :p, :o, :l, '箱', 11, 10000, '箱', 11)"
                ),
                {
                    "t": tid,
                    "r": rt_over,
                    "p": s6["p_tea"],
                    "o": s6["oid_sl"],
                    "l": s6["line_sl"],
                },
            )
        r_over = _chat(fin_c, "fin-1", "松林超市本月赚了多少毛利、毛利率怎么样？")
        assert "待核" in r_over["reply"], r_over["reply"]
        fin_over = fin_c.get(
            "/api/workbench/finance",
            params={**qparams},
            auth=("fin-1", pwd),
        ).json()["data"]["kpi"]
        assert fin_over["unreversed_return_rows"] >= 1

        # 红冲掉超额的 11 箱退货 -> 松林超市净退回落至 1 箱，恢复净销 900、毛利一 180、毛利率 20.0%
        with seed.session() as db, db.begin():
            rt_rev = int(
                db.execute(
                    text(
                        "INSERT INTO std_returns"
                        " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                        "  is_reversal, original_doc_id, return_status, batch_id)"
                        " VALUES (:t, 'RT-S6-OVER-REV', '2026-09-30', now(), :sl,"
                        "  TRUE, :orig, 'confirmed', :b)"
                        " RETURNING return_id"
                    ),
                    {
                        "t": tid,
                        "sl": s6["c_sl"],
                        "orig": rt_over,
                        "b": s6["batch_id"],
                    },
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO std_return_lines"
                    " (tenant_id, return_id, product_id, source_order_id, source_line_id,"
                    "  trade_unit, trade_qty, trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :r, :p, :o, :l, '箱', 11, 10000, '箱', 11)"
                ),
                {
                    "t": tid,
                    "r": rt_rev,
                    "p": s6["p_tea"],
                    "o": s6["oid_sl"],
                    "l": s6["line_sl"],
                },
            )
        r_recovered = _chat(fin_c, "fin-1", "松林超市本月赚了多少毛利、毛利率怎么样？")
        rec_blob = json.dumps(r_recovered, ensure_ascii=False)
        assert "900.00" in rec_blob
        assert "180.00" in rec_blob
        assert "20.0%" in rec_blob
        assert "未扣销退" not in rec_blob
