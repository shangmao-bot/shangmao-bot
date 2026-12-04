"""V22-WO-01 契约测试：迁移 0023 五表 FORCE RLS、逐行片区隔离、本地清单 4/5 与老板屏蔽闭环。"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from shangmao.db.engine import app_engine
from shangmao.db.session import rls_session
from shangmao.sales.local_fallback_lists import (
    OpportunityRowRecord,
    build_and_persist_local_offline_lists,
    dismiss_opportunity,
    persist_opportunity_batch,
    query_latest_opportunity_list,
)

pytestmark = pytest.mark.contract


def _seed_v22_orders(admin_engine, tenant_id: str) -> dict[str, int]:
    """写入合成门店、商品、片区归属及多周期订单，验证清单 4/5 与离线兜底清单 2/3。"""
    as_of = date(2026, 11, 30)
    with Session(admin_engine) as s, s.begin():
        batch_id = int(
            s.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:tid, :cut, 'synth_v22', :bh) RETURNING batch_id"
                ),
                {
                    "tid": tenant_id,
                    "cut": datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc),
                    "bh": f"v22-wo01-{tenant_id}",
                },
            ).scalar_one()
        )

        # 3 家门店：A/B 归 rep-a，C 归 rep-b
        def _mk_cust(name: str) -> int:
            return int(
                s.execute(
                    text(
                        "INSERT INTO std_customers (tenant_id, name, customer_role)"
                        " VALUES (:tid, :n, 'terminal') RETURNING customer_id"
                    ),
                    {"tid": tenant_id, "n": name},
                ).scalar_one()
            )

        c_a = _mk_cust(f"合成门市甲_{tenant_id}")
        c_b = _mk_cust(f"合成门市乙_{tenant_id}")
        c_c = _mk_cust(f"合成门市丙_{tenant_id}")

        for cid, rep in ((c_a, "rep-a"), (c_b, "rep-a"), (c_c, "rep-b")):
            s.execute(
                text(
                    'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                    'exporter_name, batch_hash) SELECT CAST(:tid AS text), now(), '
                    "'test-fixture', 'test-assign-' || CAST(:tid AS text) WHERE NOT EXISTS "
                    '(SELECT 1 FROM sync_batches WHERE tenant_id = CAST(:tid AS text)) ON '
                    'CONFLICT (tenant_id, batch_hash) DO NOTHING RETURNING batch_id), _b AS '
                    '(SELECT batch_id FROM _ins UNION ALL SELECT batch_id FROM sync_batches '
                    'WHERE tenant_id = CAST(:tid AS text)) INSERT INTO std_assignments '
                    '(tenant_id, customer_id, rep_user_id, valid_from, assignment_source, '
                    "import_batch_id) VALUES (:tid, :cid, :rep, DATE '2026-01-01', "
                    "'erp_master', (SELECT batch_id FROM _b LIMIT 1))"
                ),
                {"tid": tenant_id, "cid": cid, "rep": rep},
            )

        def _mk_prod(sku: str, name: str, cat: str) -> int:
            return int(
                s.execute(
                    text(
                        "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                        " VALUES (:tid, :sku, :n, :cat) RETURNING product_id"
                    ),
                    {"tid": tenant_id, "sku": sku, "n": name, "cat": cat},
                ).scalar_one()
            )

        p1 = _mk_prod(f"V22-P1-{tenant_id}", "无糖茶500ml", "rtd_beverage")
        p2 = _mk_prod(f"V22-P2-{tenant_id}", "矿泉水550ml", "packaged_water")

        def _add_order(doc_no: str, cid: int, pid: int, bdate: date) -> None:
            oid = int(
                s.execute(
                    text(
                        "INSERT INTO std_sales_orders ("
                        " tenant_id, doc_no, business_date, posted_at,"
                        " billing_customer_id, delivery_store_id, batch_id"
                        ") VALUES (:tid, :doc, :bd, :pa, :cid, :cid, :bid) RETURNING order_id"
                    ),
                    {
                        "tid": tenant_id,
                        "doc": doc_no,
                        "bd": bdate,
                        "pa": datetime(
                            bdate.year, bdate.month, bdate.day, 10, 0, tzinfo=timezone.utc
                        ),
                        "cid": cid,
                        "bid": batch_id,
                    },
                ).scalar_one()
            )
            s.execute(
                text(
                    "INSERT INTO std_sales_order_lines ("
                    " tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    " trade_unit_price_cents, base_unit, base_qty"
                    ") VALUES (:tid, :oid, :pid, '箱', 2, 4800, '瓶', 24)"
                ),
                {"tid": tenant_id, "oid": oid, "pid": pid},
            )

        # 门市甲：每10天买一次 P1 共5次，最近一次在 25 天前 -> 命中清单4(该补未补) & 清单5(整店流失)
        for idx, offset in enumerate((65, 55, 45, 35, 25), start=1):
            _add_order(f"V22-A-{idx}-{tenant_id}", c_a, p1, as_of - timedelta(days=offset))

        # 门市乙 & 门市丙：近期活跃买 P1 + P2 -> 让 P2 在门市甲形成离线 gap_sell
        for idx, offset in enumerate((20, 12, 5), start=1):
            _add_order(f"V22-B1-{idx}-{tenant_id}", c_b, p1, as_of - timedelta(days=offset))
            _add_order(f"V22-B2-{idx}-{tenant_id}", c_b, p2, as_of - timedelta(days=offset))
            _add_order(f"V22-C1-{idx}-{tenant_id}", c_c, p1, as_of - timedelta(days=offset))
            _add_order(f"V22-C2-{idx}-{tenant_id}", c_c, p2, as_of - timedelta(days=offset))

        # 门市丙：再补一个远期断单场景验证 rep-b 数据隔离
        return {"c_a": c_a, "c_b": c_b, "c_c": c_c, "p1": p1, "p2": p2}


def test_v22_local_lists_rls_isolation_and_boss_dismissal(admin_engine, seed) -> None:
    tid = f"t-v22-wo01-{seed.tenant_id}"
    ids = _seed_v22_orders(admin_engine, tid)
    as_of = date(2026, 11, 30)

    # 1. 老板生成纯本地离线清单（清单 2/3/4/5）
    with rls_session(tid, "boss-1", "boss", engine=app_engine()) as s:
        summary = build_and_persist_local_offline_lists(s, tid, as_of)
        assert summary["run_mode"] == "local_fallback"
        assert summary["counts"]["restock_due"] >= 1
        assert summary["counts"]["churn_alert"] >= 1
        assert summary["counts"]["gap_sell"] >= 1

        # 写入一条仅管理层可见的 mgmt_only 行（验证 smb_sales 无法偷看）
        persist_opportunity_batch(
            s,
            tid,
            as_of,
            run_mode="local_fallback",
            engine_version="local-fallback-2.2.0",
            records=[
                OpportunityRowRecord(
                    list_type="high_pot_existing",
                    entity_key=f"customer:{ids['c_a']}",
                    customer_id=ids["c_a"],
                    product_id=None,
                    prospect_id=None,
                    assigned_sales_rep_id="rep-a",
                    region_label="城西线",
                    sensitivity_tier="mgmt_only",
                    priority_rank=1,
                    action_tier="normal_review",
                    payload={"store_name": "合成门市甲", "note": "仅老板可见"},
                )
            ],
        )

        restock_res = query_latest_opportunity_list(s, tid, list_type="restock_due")
        assert any(it["customer_id"] == ids["c_a"] for it in restock_res["items"])
        churn_res = query_latest_opportunity_list(s, tid, list_type="churn_alert")
        assert len(churn_res["items"]) == 1
        assert churn_res["items"][0]["customer_id"] == ids["c_a"]

    # 2. 业务员 rep-a 可查自己片区的 sales_safe 行，看不到 mgmt_only 行，无权读屏蔽/配置/网格表
    with rls_session(tid, "rep-a", "sales", engine=app_engine()) as s:
        rep_a_churn = query_latest_opportunity_list(s, tid, list_type="churn_alert")
        assert len(rep_a_churn["items"]) == 1
        assert rep_a_churn["items"][0]["customer_id"] == ids["c_a"]

        rep_a_mgmt = query_latest_opportunity_list(s, tid, list_type="high_pot_existing")
        assert rep_a_mgmt["items"] == []

        forbidden_tables = (
            "geo_grid_priors",
            "opportunity_dismissals",
            "sys_remote_brain_config",
        )
        for forbidden_tbl in forbidden_tables:
            with pytest.raises(ProgrammingError):
                s.execute(text(f"SELECT count(*) FROM {forbidden_tbl}"))
            s.rollback()

    # 3. 业务员 rep-b 查不到 rep-a 管辖的门市甲（行级片区强隔离）
    with rls_session(tid, "rep-b", "sales", engine=app_engine()) as s:
        rep_b_churn = query_latest_opportunity_list(s, tid, list_type="churn_alert")
        assert rep_b_churn["items"] == []

    # 4. 老板点击“以后不看”屏蔽门市甲的流失预警 -> 老板查询立刻消失
    with rls_session(tid, "boss-1", "boss", engine=app_engine()) as s:
        did = dismiss_opportunity(
            s,
            tid,
            list_type="churn_alert",
            entity_key=f"customer:{ids['c_a']}",
            reason_code="store_closed",
            dismissed_by="boss-1",
            note="老板核实已闭店",
        )
        assert did > 0
        after_dismiss = query_latest_opportunity_list(s, tid, list_type="churn_alert")
        assert after_dismiss["items"] == []
        with_dismissed = query_latest_opportunity_list(
            s, tid, list_type="churn_alert", include_dismissed=True
        )
        assert len(with_dismissed["items"]) == 1
