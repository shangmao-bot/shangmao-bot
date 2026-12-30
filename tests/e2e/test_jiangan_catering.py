"""江岸餐饮全链路 E2E（V1.2 §7.3，WO-06 放行门禁）。

链路：总部会谈(录音卡) -> 个人库 -> 5 秒确认入公司档 ->
J-17 关联 S-217 第 2 行且不误挂码头常规单 ->
分次出库与破损退货净出 1 箱 -> 双身份查询权限隔离。
全部合成数据。
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.knowledge.confirmation import confirm_matter, create_matter, reject_matter
from shangmao.knowledge.order_linker import link_matter_to_orders
from shangmao.knowledge.personal_kb import add_record, list_own_records

pytestmark = pytest.mark.e2e

BOSS = "boss-1"
REP_QIAOXI = "rep-qiaoxi"
REP_MATOU = "rep-matou"


@pytest.fixture
def jiangan(seed):
    """造数：客户/商品/S-217(两行,第2行带J-17)/码头常规单 S-300/归属/出库与破损退货。"""
    tenant = seed.tenant_id
    pkg = StandardPackage(
        tenant_id=tenant,
        batch_hash="jiangan-erp",
        data_cutoff_at="2026-11-24T23:59:59+08:00",
        exporter_name="golden",
        tables={
            "customers": [
                {"external_code": "JA-HQ", "name": "江岸餐饮总部", "customer_role": "chain_hq"},
                {"external_code": "JA-QX", "name": "江岸餐饮桥西店", "customer_role": "terminal",
                 "aliases": ["桥西店"]},
                {"external_code": "JA-MT", "name": "江岸餐饮码头店", "customer_role": "terminal",
                 "aliases": ["码头店"]},
            ],
            "products": [{"sku": "NAI-12", "name": "纯牛奶12盒", "base_category": "乳品",
                          "unit_cost": "80.00"}],
            "sales_orders": [
                {"doc_no": "S-217", "business_date": "2026-11-20",
                 "customer_name": "江岸餐饮桥西店"},
                {"doc_no": "S-300", "business_date": "2026-11-20",
                 "customer_name": "江岸餐饮码头店"},
            ],
            "sales_order_lines": [
                {"doc_no": "S-217", "sku": "NAI-12", "trade_unit": "箱", "trade_qty": "5",
                 "trade_unit_price": "100.00", "base_unit": "盒", "base_qty": "60"},
                {"doc_no": "S-217", "sku": "NAI-12", "trade_unit": "箱", "trade_qty": "2",
                 "trade_unit_price": "100.00", "base_unit": "盒", "base_qty": "24",
                 "source_ref": "J-17"},
                {"doc_no": "S-300", "sku": "NAI-12", "trade_unit": "箱", "trade_qty": "3",
                 "trade_unit_price": "100.00", "base_unit": "盒", "base_qty": "36"},
            ],
            "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
            # 分次出库：S-217 第 2 行（2 箱 = 24 盒）分两次各出 1 箱
            "deliveries": [
                {"doc_no": "D-501", "business_date": "2026-11-21", "warehouse_name": "主仓",
                 "sales_order_doc": "S-217"},
                {"doc_no": "D-502", "business_date": "2026-11-22", "warehouse_name": "主仓",
                 "sales_order_doc": "S-217"},
            ],
            "delivery_lines": [
                {"doc_no": "D-501", "sku": "NAI-12", "base_qty": "12",
                 "order_doc_no": "S-217", "line_trade_qty": "2"},
                {"doc_no": "D-502", "sku": "NAI-12", "base_qty": "12",
                 "order_doc_no": "S-217", "line_trade_qty": "2"},
            ],
            # 破损退货 1 箱，挂回 S-217 第 2 行
            "returns": [{"doc_no": "R-901", "business_date": "2026-11-22",
                         "customer_name": "江岸餐饮桥西店"}],
            "return_lines": [{"doc_no": "R-901", "sku": "NAI-12", "trade_unit": "箱",
                              "trade_qty": "1", "trade_unit_price": "100.00",
                              "base_unit": "盒", "base_qty": "12",
                              "received_base_qty": "12",
                              "order_doc_no": "S-217", "line_trade_qty": "2"}],
        },
    )
    with seed.session() as s:
        import_package(s, pkg)
        # 归属：桥西归 rep-qiaoxi，码头归 rep-matou
        for cname, rep in (("江岸餐饮桥西店", REP_QIAOXI), ("江岸餐饮码头店", REP_MATOU)):
            cid = s.execute(
                text("SELECT customer_id FROM std_customers WHERE tenant_id = :t AND name = :n"),
                {"t": tenant, "n": cname},
            ).scalar()
            s.execute(
                text('WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                     'exporter_name, batch_hash) SELECT CAST(:t AS text), now(), '
                     "'test-fixture', 'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS "
                     '(SELECT 1 FROM sync_batches WHERE tenant_id = CAST(:t AS text)) ON '
                     'CONFLICT (tenant_id, batch_hash) DO NOTHING RETURNING batch_id), _b AS '
                     '(SELECT batch_id FROM _ins UNION ALL SELECT batch_id FROM sync_batches '
                     'WHERE tenant_id = CAST(:t AS text)) INSERT INTO std_assignments '
                     '(tenant_id, customer_id, rep_user_id, valid_from, assignment_source, '
                     "import_batch_id) VALUES (:t, :c, :r, '2026-01-01', 'erp_master', (SELECT "
                     'batch_id FROM _b LIMIT 1))'),
                {"t": tenant, "c": cid, "r": rep},
            )
        s.commit()
    return tenant


class TestJianganFullChain:
    def test_full_chain(self, jiangan, as_role, seed):
        tenant = jiangan

        # ── 1. 录音卡转译自动入个人库（免手工）+ 口述兜底走同一管道 ──
        with as_role(tenant, BOSS, "boss") as s:
            rec1 = add_record(
                s, tenant, BOSS, source="badge_mcp",
                content="与江岸餐饮总部会谈纪要：桥西店已签收 J-17 采购单的纯牛奶12盒，"
                        "码头店的货先留前台。",
                recorded_at="2026-11-21T14:30:00+08:00",
                idempotency_key="badge-20261121-ja-001",
                speaker_label="老板", consent_status="consented",
            )
            rec2 = add_record(
                s, tenant, BOSS, source="voice_memo",
                content="周五提醒：桥西店 J-17 那批纯牛奶12盒做回访。",
                recorded_at="2026-11-21T18:05:00+08:00",
                idempotency_key="memo-20261121-ja-002",
            )
            assert not rec1.duplicated
            assert not rec2.duplicated
            # 幂等：同一条录音重传不产生重复
            dup = add_record(
                s, tenant, BOSS, source="badge_mcp",
                content="与江岸餐饮总部会谈纪要：桥西店已签收 J-17 采购单的纯牛奶12盒，"
                        "码头店的货先留前台。",
                recorded_at="2026-11-21T14:30:00+08:00",
                idempotency_key="badge-20261121-ja-001",
            )
            assert dup.duplicated
            assert dup.record_id == rec1.record_id
            own = list_own_records(s, tenant, BOSS)
            assert len(own) == 2

        # ── 2. 个人库锁死本人：另一个老板账号也穿不透 ──
        with as_role(tenant, "boss-2", "boss") as s:
            assert list_own_records(s, tenant, BOSS) == []

        # ── 3. 5 秒确认卡：事项晋级公司档；拒绝的不进 ──
        with seed.session() as s:
            cid_qx = s.execute(
                text("SELECT customer_id FROM std_customers"
                     " WHERE tenant_id = :t AND name = '江岸餐饮桥西店'"),
                {"t": tenant},
            ).scalar()
            s.commit()
        with as_role(tenant, BOSS, "boss") as s:
            matter_ok = create_matter(
                s, tenant, cid_qx,
                matter_text="桥西店已签收 J-17 采购单的纯牛奶12盒",
                source_record_id=rec1.record_id, created_by=BOSS, speaker_role="老板",
            )
            matter_no = create_matter(
                s, tenant, cid_qx,
                matter_text="老板随口一句：码头想试试新品（未决定）",
                source_record_id=rec1.record_id, created_by=BOSS, speaker_role="老板",
            )
            fact_id = confirm_matter(s, matter_ok, confirmed_by=BOSS)
            reject_matter(s, matter_no, rejected_by=BOSS)
            facts = s.execute(
                text("SELECT fact_text FROM kb_company_customer_facts WHERE tenant_id = :t"),
                {"t": tenant},
            ).all()
            assert len(facts) == 1
            assert "J-17" in facts[0][0]
            assert fact_id > 0

        # ── 4. 保守订单关联：J-17 -> S-217 第 2 行；码头常规单不被误挂 ──
        with seed.session() as s:
            line2 = s.execute(
                text("SELECT l.line_id FROM std_sales_order_lines l"
                     " JOIN std_sales_orders o ON o.order_id = l.order_id"
                     " WHERE o.tenant_id = :t AND o.doc_no = 'S-217' AND l.trade_qty = 2"),
                {"t": tenant},
            ).scalar()
            s.commit()
        with as_role(tenant, BOSS, "boss") as s:
            outcome = link_matter_to_orders(
                s, tenant, matter_ok, "桥西店已签收 J-17 采购单的纯牛奶12盒", cid_qx,
                matter_date=__import__("datetime").date(2026, 11, 21),
            )
            assert outcome.confirmed == [line2]
            assert outcome.candidates == []
            # 防重复计数：重复关联不翻倍
            again = link_matter_to_orders(
                s, tenant, matter_ok, "桥西店已签收 J-17 采购单的纯牛奶12盒", cid_qx,
                matter_date=__import__("datetime").date(2026, 11, 21),
            )
            cnt = s.execute(
                text("SELECT count(*) FROM kb_matter_order_links WHERE matter_id = :m"),
                {"m": matter_ok},
            ).scalar()
            assert cnt == 1
            assert again.confirmed == [line2]
            # 确认没有挂到码头常规单 S-300
            linked = s.execute(
                text("SELECT o.doc_no FROM kb_matter_order_links k"
                     " JOIN std_sales_order_lines l ON l.line_id = k.erp_order_line_id"
                     " JOIN std_sales_orders o ON o.order_id = l.order_id"
                     " WHERE k.matter_id = :m"),
                {"m": matter_ok},
            ).all()
            assert [r[0] for r in linked] == ["S-217"]

        # ── 5. 分次出库与破损退货：由正常查询入口直接回答履约 ──
        from shangmao.semantic.registry import run_query

        with as_role(tenant, BOSS, "boss") as s:
            rows = run_query(s, "order_line_fulfillment", {"doc_no": "S-217"})
            line2 = next(r for r in rows if float(r["ordered_trade_qty"]) == 2)
            # 手算：订 2 箱(24 盒) -> 出 24 盒 -> 退 12 盒 -> 净出 12 盒 = 1 箱
            assert float(line2["delivered_base_qty"]) == 24
            assert float(line2["returned_base_qty"]) == 12
            assert float(line2["net_base_qty"]) == 12
            assert line2["line_id"] is not None  # 可指向 S-217 第 2 行
            # 码头常规单无出库凭据，净出待核且不被混入桥西单据
            mt = run_query(s, "order_line_fulfillment", {"doc_no": "S-300"})
            assert float(mt[0]["delivered_base_qty"]) == 0
            assert mt[0]["net_base_qty"] is None

        # ── 6. 双身份查询权限隔离 ──
        # 桥西业务员：能看桥西公司档事实；个人库对非本人行不可见（RLS 行级过滤）
        with as_role(tenant, REP_QIAOXI, "sales") as s:
            facts = s.execute(
                text("SELECT fact_text FROM kb_company_customer_facts WHERE tenant_id = :t"),
                {"t": tenant},
            ).all()
            assert len(facts) == 1
            personal_rows = s.execute(
                text("SELECT count(*) FROM kb_personal_records")).scalar()
            assert personal_rows == 0  # 老板的个人记录一行也透不出来
        # 码头业务员：看不到桥西的客户档（片区隔离）
        with as_role(tenant, REP_MATOU, "sales") as s:
            facts = s.execute(
                text("SELECT count(*) FROM kb_company_customer_facts WHERE tenant_id = :t"),
                {"t": tenant},
            ).scalar()
            assert facts == 0
        # 业务员周五提醒不可见（个人库）；老板本人可见
        with as_role(tenant, BOSS, "boss") as s:
            own = list_own_records(s, tenant, BOSS)
            assert any("周五提醒" in r["content_text"] for r in own)
