"""ZK1-06 契约测试：单店波动归因、前提纠偏、现场证据/原单同店隔离与归因明细接口（T01、T04）。"""

from __future__ import annotations

import secrets
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api import ai_advisor
from shangmao.api.app import create_app
from shangmao.knowledge.confirmation import confirm_matter, create_matter
from shangmao.knowledge.personal_kb import add_record
from tests.zk1_fixtures import (
    ZK1_TRUTH_SAMPLES,
    audit_advisor_response_against_truth,
    seed_s1_two_stores_two_months,
)

pytestmark = pytest.mark.contract


def test_zk1_06_t01_t04_single_store_attribution_isolation_and_api(
    seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-06-link-secret-00000000000000")
    pwd = secrets.token_urlsafe(16)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    tid = f"{seed.tenant_id}-zk106"
    with seed.session() as db, db.begin():
        s1 = seed_s1_two_stores_two_months(db, tid)
        ck_rows = (
            db.execute(
                text(
                    "SELECT customer_id, canonical_key FROM v_canonical_customers"
                    " WHERE tenant_id = :t"
                ),
                {"t": tid},
            )
            .mappings()
            .all()
        )
        ck_by_id = {int(r["customer_id"]): str(r["canonical_key"]) for r in ck_rows}

    songlin_ck = ck_by_id[s1["songlin_id"]]
    shuian_ck = ck_by_id[s1["shuian_id"]]
    empty_ck = ck_by_id[s1["empty_id"]]
    hq_ck = ck_by_id[s1["hq_id"]]

    qparams = {
        "local": 1,
        "period_start": "2026-09-01",
        "period_end": "2026-10-01",
        "as_of_date": "2026-09-30",
    }

    def _chat(client: TestClient, user: str, msg: str) -> dict[str, Any]:
        ai_advisor.reset_advisor_rate_limits()
        r = client.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            auth=(user, pwd),
            headers={"X-SMB-CSRF": "1"},
            json={"message": msg, "advisor_channel": "local", "allow_llm_polish": False},
        )
        assert r.status_code == 200, r.text
        return r.json()

    with TestClient(create_app(local_identity=(tid, "boss-1", "boss"))) as boss_c:
        # 1) 松林超市：200 -> 300（+100，+50%），先纠正“跌了”的前提，0 水岸事实，原单仅松林
        r_sl = _chat(boss_c, "boss-1", "松林超市本月销售额为什么跌了？")
        v_sl = audit_advisor_response_against_truth(
            ZK1_TRUTH_SAMPLES["S1_SONGLIN_WHY_DROP"], r_sl
        )
        assert v_sl.ok is True, (v_sl.reasons, r_sl)
        assert "并未下跌" in r_sl["reply"] or "没有下跌" in r_sl["reply"], r_sl["reply"]
        assert "50.0%" in r_sl["reply"]
        assert "2026-09-01 ~ 2026-09-30" in r_sl["reply"]
        assert "2026-10-01" not in " ".join([r_sl["reply"], *r_sl["bullets"]])
        sl_doc_labels = [d["label"] for d in r_sl["doc_refs"]]
        assert sl_doc_labels, sl_doc_labels
        assert all("SO-SL-" in lbl for lbl in sl_doc_labels), sl_doc_labels
        assert all("SO-SA-" not in lbl for lbl in sl_doc_labels), sl_doc_labels

        # 2) 水岸超市：800 -> 600（-200，-25%），含水岸冷柜现场事实与 SO-SA-09 原单
        r_sa = _chat(boss_c, "boss-1", "水岸超市本月销售额为什么跌了？")
        v_sa = audit_advisor_response_against_truth(
            ZK1_TRUTH_SAMPLES["S1_SHUIAN_WHY_DROP"], r_sa
        )
        assert v_sa.ok is True, (v_sa.reasons, r_sa)
        assert "25.0%" in r_sa["reply"]
        assert any("水岸超市冷柜故障" in b for b in r_sa["bullets"])

        # 3) 全公司：1,000 -> 900（-100，-10%）
        r_all = _chat(boss_c, "boss-1", "本月销售额为什么跌了？")
        assert "900.00" in r_all["reply"]
        assert "1,000.00" in r_all["reply"]
        assert "10.0%" in r_all["reply"]

        # 4) GET /api/workbench/attribution 单店明细与无效店键拦截
        a_sl = boss_c.get(
            "/api/workbench/attribution",
            params={**qparams, "store_key": songlin_ck},
            auth=("boss-1", pwd),
        )
        assert a_sl.status_code == 200, a_sl.text
        d_sl = a_sl.json()
        assert d_sl["current_cents"] == 30_000
        assert d_sl["baseline_cents"] == 20_000
        assert d_sl["delta_cents"] == 10_000
        assert d_sl["change_pct"] == 50.0
        assert d_sl["verified_facts"] == []
        assert "2026-10-01" not in d_sl["summary_text"]

        a_bad = boss_c.get(
            "/api/workbench/attribution",
            params={**qparams, "store_key": "cust:nonexistent_999999"},
            auth=("boss-1", pwd),
        )
        assert a_bad.status_code == 404

        # 5) 无记录门店（空山便利店 0 -> 0）与结算总部（0 -> 0，不把送达水岸的单扩进总部）
        for zero_ck in (empty_ck, hq_ck):
            a_zero = boss_c.get(
                "/api/workbench/attribution",
                params={**qparams, "store_key": zero_ck},
                auth=("boss-1", pwd),
            )
            assert a_zero.status_code == 200
            dz = a_zero.json()
            assert dz["current_cents"] == 0
            assert dz["baseline_cents"] == 0
            assert dz["change_pct"] is None

        # 6) 只改变水岸的交易（异结算户订单 + 水岸表头销退）与现场事实，松林各项均严格不变
        with seed.session() as db, db.begin():
            bid = int(
                db.scalar(
                    text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t LIMIT 1"),
                    {"t": tid},
                )
            )
            pid = int(
                db.scalar(
                    text(
                        "SELECT product_id FROM std_products"
                        " WHERE tenant_id = :t AND sku = 'SKU-WATER'"
                    ),
                    {"t": tid},
                )
            )
            # 结算户为总部、送达店为水岸的 9 月订单 (+100.00 元)
            oid_hq_sa = int(
                db.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  delivery_store_id, order_status, batch_id)"
                        " VALUES (:t, 'SO-SA-HQ09', '2026-09-20', now(), :hq, :sa, 'confirmed', :b)"
                        " RETURNING order_id"
                    ),
                    {"t": tid, "hq": s1["hq_id"], "sa": s1["shuian_id"], "b": bid},
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, cost_amount_cents)"
                    " VALUES (:t, :o, :p, '箱', 10, 1000, '箱', 10, 6000)"
                ),
                {"t": tid, "o": oid_hq_sa, "p": pid},
            )
            # 水岸独有的无明细表头销退 (-50.00 元)
            db.execute(
                text(
                    "INSERT INTO std_returns"
                    " (tenant_id, doc_no, business_date, posted_at, customer_id, return_status,"
                    "  header_return_amount_cents, batch_id)"
                    " VALUES (:t, 'RT-SA-HDR09', '2026-09-22', now(), :sa, 'confirmed', 5000, :b)"
                ),
                {"t": tid, "sa": s1["shuian_id"], "b": bid},
            )
            # 再为水岸新增第 2 条已确认现场事实，验证松林事实列表仍严格为 0
            db.execute(
                text(
                    "SELECT set_config('app.tenant_id', :t, true),"
                    "       set_config('app.user_id', 'rep-b', true),"
                    "       set_config('app.role', 'sales', true)"
                ),
                {"t": tid},
            )
            rec2 = add_record(
                db,
                tid,
                "rep-b",
                source="wecom_note",
                content="水岸超市门头施工挡客",
                recorded_at="2026-09-21T10:00:00+08:00",
                idempotency_key=f"zk1-s1-sa2-{tid}",
            )
            mid2 = create_matter(
                db,
                tid,
                s1["shuian_id"],
                matter_text="水岸超市门头施工挡客",
                source_record_id=rec2.record_id,
                created_by="rep-b",
            )
            confirm_matter(db, mid2, confirmed_by="rep-b")
            db.execute(
                text(
                    "SELECT set_config('app.tenant_id', '', true),"
                    "       set_config('app.user_id', '', true),"
                    "       set_config('app.role', '', true)"
                )
            )
            db.execute(
                text(
                    "UPDATE kb_customer_matters SET confirmed_at = '2026-09-21T10:05:00+08:00'"
                    " WHERE tenant_id = :t AND matter_id = :m"
                ),
                {"t": tid, "m": mid2},
            )

        r_sl_after = _chat(boss_c, "boss-1", "松林超市本月销售额为什么跌了？")
        assert [d["label"] for d in r_sl_after["doc_refs"]] == sl_doc_labels
        assert r_sl_after["metrics"] == r_sl["metrics"]
        assert not any("水岸" in b for b in r_sl_after["bullets"])

        # 问水岸“为什么涨了”时（实际 800 -> 650 下跌），必须先纠正“实际并未增长”
        r_sa_wrong_up = _chat(boss_c, "boss-1", "水岸超市本月销售额为什么涨了？")
        assert "并未增长" in r_sa_wrong_up["reply"] or "没有增长" in r_sa_wrong_up["reply"], (
            r_sa_wrong_up["reply"]
        )
        assert "650.00" in r_sa_wrong_up["reply"]
        assert "800.00" in r_sa_wrong_up["reply"]

        # 松林 + 单品（山泉矿泉水）不受水岸表头销退污染，仍为 200 -> 300
        a_sl_sku = boss_c.get(
            "/api/workbench/attribution",
            params={**qparams, "store_key": songlin_ck, "sku": "SKU-WATER"},
            auth=("boss-1", pwd),
        ).json()
        assert a_sl_sku["current_cents"] == 30_000
        assert a_sl_sku["baseline_cents"] == 20_000

        # 水岸整店净销含异结算户送达 (+100) 与水岸表头销退 (-50)：650.00 元；总部仍为 0
        a_sa_total = boss_c.get(
            "/api/workbench/attribution",
            params={**qparams, "store_key": shuian_ck},
            auth=("boss-1", pwd),
        ).json()
        assert a_sa_total["current_cents"] == 65_000
        assert len(a_sa_total["verified_facts"]) == 2
        a_hq_after = boss_c.get(
            "/api/workbench/attribution",
            params={**qparams, "store_key": hq_ck},
            auth=("boss-1", pwd),
        ).json()
        assert a_hq_after["current_cents"] == 0

        # 水岸 + 单品（因水岸存在无法分摊到 SKU 的表头销退，本期单品净销须标 None 待核）
        a_sa_sku = boss_c.get(
            "/api/workbench/attribution",
            params={**qparams, "store_key": shuian_ck, "sku": "SKU-WATER"},
            auth=("boss-1", pwd),
        ).json()
        assert a_sa_sku["current_cents"] is None

        # 6b) 上期为零（空山便利店 8 月 0 -> 9 月 150.00 元）：change_pct=None 不伪造百分比
        with seed.session() as db, db.begin():
            oid_emp = int(
                db.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  delivery_store_id, order_status, batch_id)"
                        " VALUES (:t, 'SO-EMP-09', '2026-09-25', now(),"
                        "  :emp, :emp, 'confirmed', :b)"
                        " RETURNING order_id"
                    ),
                    {"t": tid, "emp": s1["empty_id"], "b": bid},
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, cost_amount_cents)"
                    " VALUES (:t, :o, :p, '箱', 15, 1000, '箱', 15, 9000)"
                ),
                {"t": tid, "o": oid_emp, "p": pid},
            )
        a_zero_base = boss_c.get(
            "/api/workbench/attribution",
            params={**qparams, "store_key": empty_ck},
            auth=("boss-1", pwd),
        ).json()
        assert a_zero_base["baseline_cents"] == 0
        assert a_zero_base["current_cents"] == 15_000
        assert a_zero_base["delta_cents"] == 15_000
        assert a_zero_base["change_pct"] is None

        # 6c) 退货覆盖缺失（2026-07 仅销售覆盖、缺 returns）：严守 NULL != 0 不强算涨跌
        with seed.session() as db, db.begin():
            oid_jul = int(
                db.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  delivery_store_id, order_status, batch_id)"
                        " VALUES (:t, 'SO-SL-07', '2026-07-15', now(), :sl, :sl, 'confirmed', :b)"
                        " RETURNING order_id"
                    ),
                    {"t": tid, "sl": s1["songlin_id"], "b": bid},
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, cost_amount_cents)"
                    " VALUES (:t, :o, :p, '箱', 10, 1000, '箱', 10, 6000)"
                ),
                {"t": tid, "o": oid_jul, "p": pid},
            )
            db.execute(
                text(
                    "INSERT INTO sync_batch_coverage"
                    " (tenant_id, batch_id, domain, business_date, status, reason)"
                    " SELECT :t, :b, 'sales_lines', d::date, 'complete', 'zk1-jul'"
                    " FROM generate_series('2026-07-01'::date, '2026-07-31'::date, '1 day') AS d"
                    " ON CONFLICT DO NOTHING"
                ),
                {"t": tid, "b": bid},
            )
        r_no_ret_cov = boss_c.get(
            "/api/workbench/attribution",
            params={
                "local": 1,
                "period_start": "2026-07-01",
                "period_end": "2026-08-01",
                "as_of_date": "2026-07-31",
                "store_key": songlin_ck,
            },
            auth=("boss-1", pwd),
        )
        assert r_no_ret_cov.status_code == 200, r_no_ret_cov.text
        a_no_ret_cov = r_no_ret_cov.json()
        assert a_no_ret_cov["current_cents"] is None
        assert a_no_ret_cov["delta_cents"] is None
        assert a_no_ret_cov["change_pct"] is None

    # 7) 跨线业务员（rep-a 仅管松林）请求水岸归因明细与问答必须被拒绝且零泄露
    with TestClient(create_app(local_identity=(tid, "rep-a", "sales"))) as sales_c:
        a_own = sales_c.get(
            "/api/workbench/attribution",
            params={**qparams, "store_key": songlin_ck},
            auth=("rep-a", pwd),
        )
        assert a_own.status_code == 200
        assert a_own.json()["current_cents"] == 30_000

        a_cross = sales_c.get(
            "/api/workbench/attribution",
            params={**qparams, "store_key": shuian_ck},
            auth=("rep-a", pwd),
        )
        assert a_cross.status_code in (403, 404)

        r_cross_chat = _chat(sales_c, "rep-a", "水岸超市本月销售额为什么跌了？")
        cross_blob = " ".join([r_cross_chat["reply"], *r_cross_chat["bullets"]])
        assert "650.00" not in cross_blob
        assert "800.00" not in cross_blob
        assert "冷柜故障" not in cross_blob
        assert "门头施工" not in cross_blob
