"""ZK1-04 / ZK1-05 契约测试：账本时钟分离、相对日期移动、逐维重置与未知对象澄清。"""

from __future__ import annotations

import secrets
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api import ai_advisor
from shangmao.api.app import create_app
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from tests.zk1_fixtures import seed_s1_two_stores_two_months, seed_s2_products

pytestmark = pytest.mark.contract


def test_zk1_04_t03_four_followups_from_august_ceiling_cross_year_and_timestamps(
    seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-04-link-secret-00000000000000")
    pwd = secrets.token_urlsafe(16)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    tid = f"{seed.tenant_id}-zk104"
    tid_xy = f"{seed.tenant_id}-zk104xy"
    with seed.session() as db, db.begin():
        s1 = seed_s1_two_stores_two_months(db, tid)
        bid = int(
            db.scalar(
                text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t LIMIT 1"),
                {"t": tid},
            )
        )
        prod_id = int(
            db.scalar(
                text(
                    "SELECT product_id FROM std_products WHERE tenant_id = :t AND sku = 'SKU-WATER'"
                ),
                {"t": tid},
            )
        )
        # 为松林超市补一笔 7 月已确认销售（150.00 元），用于核验从 8 月“再往前一个月”落在 7 月
        oid_jul = int(
            db.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, order_status, batch_id)"
                    " VALUES (:t, 'SO-SL-07', '2026-07-15', now(), :c, :c, 'confirmed', :b)"
                    " RETURNING order_id"
                ),
                {"t": tid, "c": s1["songlin_id"], "b": bid},
            ).scalar_one()
        )
        db.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, cost_amount_cents)"
                " VALUES (:t, :o, :p, '箱', 15, 1000, '箱', 15, 9000)"
            ),
            {"t": tid, "o": oid_jul, "p": prod_id},
        )
        db.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " SELECT :t, :b, dom, d::date, 'complete', 'zk1-s1-jul'"
                " FROM unnest(ARRAY['sales_lines', 'returns']) AS dom"
                " CROSS JOIN generate_series('2026-07-01'::date, '2026-07-31'::date, '1 day') AS d"
                " ON CONFLICT DO NOTHING"
            ),
            {"t": tid, "b": bid},
        )

        # 跨年与部分月滞后账本（最新销售截至 2026-01-15，另有 2025-12 销售 420.00 元）
        import_package(
            db,
            StandardPackage(
                tenant_id=tid_xy,
                batch_hash=f"zk104-xy-{tid_xy}",
                data_cutoff_at="2026-01-15T23:59:59+08:00",
                exporter_name="zk104-xy",
                source_system="zk1-erp",
                tables={
                    "customers": [
                        {"external_code": "XY-1", "name": "北辰超市", "customer_role": "terminal"}
                    ],
                    "products": [
                        {
                            "sku": "SKU-XY",
                            "name": "跨年纯奶",
                            "base_category": "乳品",
                            "unit_cost": "20.00",
                        }
                    ],
                    "sales_orders": [
                        {
                            "doc_no": "SO-XY-2512",
                            "business_date": "2025-12-20",
                            "customer_name": "北辰超市",
                        },
                        {
                            "doc_no": "SO-XY-2601",
                            "business_date": "2026-01-15",
                            "customer_name": "北辰超市",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-XY-2512",
                            "sku": "SKU-XY",
                            "trade_unit": "箱",
                            "trade_qty": "14",
                            "trade_unit_price": "30.00",
                            "base_unit": "箱",
                            "base_qty": "14",
                            "cost_amount": "280.00",
                        },
                        {
                            "doc_no": "SO-XY-2601",
                            "sku": "SKU-XY",
                            "trade_unit": "箱",
                            "trade_qty": "10",
                            "trade_unit_price": "30.00",
                            "base_unit": "箱",
                            "base_qty": "10",
                            "cost_amount": "200.00",
                        },
                    ],
                    "returns": [],
                },
            ),
        )
        bid_xy = int(
            db.scalar(
                text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t LIMIT 1"),
                {"t": tid_xy},
            )
        )
        db.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " SELECT :t, :b, dom, d::date, 'complete', 'zk104-xy'"
                " FROM unnest(ARRAY['sales_lines', 'returns']) AS dom"
                " CROSS JOIN generate_series('2025-12-01'::date, '2026-01-15'::date, '1 day') AS d"
                " ON CONFLICT DO NOTHING"
            ),
            {"t": tid_xy, "b": bid_xy},
        )

    def _ask(
        client: TestClient,
        message: str,
        *,
        prev: dict[str, Any] | None = None,
        prev_ts: int | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ai_advisor.reset_advisor_rate_limits()
        body: dict[str, Any] = {
            "message": message,
            "advisor_channel": "local",
            "allow_llm_polish": False,
        }
        if prev is not None:
            body["prev_intent"] = prev["intent"]
            body["prev_scope"] = prev["query_scope"]
            body["prev_turn_ts"] = int(time.time()) if prev_ts is None else prev_ts
        r = client.post(
            "/api/workbench/advisor/chat",
            params={"local": 1, **(params or {})},
            auth=("boss-1", pwd),
            headers={"X-SMB-CSRF": "1"},
            json=body,
        )
        assert r.status_code == 200, r.text
        return r.json()

    top_sep = {
        "period_start": "2026-09-01",
        "period_end": "2026-10-01",
        "as_of_date": "2026-09-30",
    }
    with TestClient(create_app(local_identity=(tid, "boss-1", "boss"))) as client:
        # 首问：松林超市 8 月结果 == 200.00 元
        first_aug = _ask(client, "松林超市8月净销售额是多少？", params=top_sep)
        assert first_aug["query_scope"]["period_start"] == "2026-08-01"
        assert first_aug["query_scope"]["period_end"] == "2026-09-01"
        assert first_aug["query_scope"]["as_of_date"] == "2026-08-31"
        assert "200.00" in first_aug["reply"]
        assert "2026-08-01 ~ 2026-08-31" in first_aug["reply"]
        assert "2026-09-01" not in first_aug["reply"]  # 严禁将半开右端点当实际末日展示
        songlin_key = first_aug["query_scope"]["store_key"]
        assert songlin_key

        # 从同一首问分别追问 4 种相对/日历日期：
        # 1) “那本月呢” -> 9 月（松林 300.00 元），绝不误停在 8 月
        f_this_month = _ask(client, "那本月呢", prev=first_aug, params=top_sep)
        assert f_this_month["query_scope"]["store_key"] == songlin_key
        assert f_this_month["query_scope"]["period_start"] == "2026-09-01"
        assert f_this_month["query_scope"]["period_end"] == "2026-10-01"
        assert f_this_month["query_scope"]["as_of_date"] == "2026-09-30"
        assert "300.00" in f_this_month["reply"]
        assert "2026-09-01 ~ 2026-09-30" in f_this_month["reply"]
        assert "2026-10-01" not in f_this_month["reply"]

        # 2) “那今天呢” -> 2026-09-30（按本轮账本时钟，绝不误当成 8 月 31 日）
        f_today = _ask(client, "那今天呢", prev=first_aug, params=top_sep)
        assert f_today["query_scope"]["store_key"] == songlin_key
        assert f_today["query_scope"]["period_start"] == "2026-09-30"
        assert f_today["query_scope"]["period_end"] == "2026-10-01"
        assert f_today["query_scope"]["as_of_date"] == "2026-09-30"

        # 3) “那 9 月呢” -> 9 月（松林 300.00 元）
        f_sep = _ask(client, "那 9 月呢", prev=first_aug, params=top_sep)
        assert f_sep["query_scope"]["store_key"] == songlin_key
        assert f_sep["query_scope"]["period_start"] == "2026-09-01"
        assert f_sep["query_scope"]["period_end"] == "2026-10-01"
        assert "300.00" in f_sep["reply"]

        # 4) “再往前一个月” -> 相对上一轮 8 月移动到 7 月（松林 150.00 元）
        f_prev_m = _ask(client, "再往前一个月", prev=first_aug, params=top_sep)
        assert f_prev_m["query_scope"]["store_key"] == songlin_key
        assert f_prev_m["query_scope"]["period_start"] == "2026-07-01"
        assert f_prev_m["query_scope"]["period_end"] == "2026-08-01"
        assert f_prev_m["query_scope"]["as_of_date"] == "2026-07-31"
        assert "150.00" in f_prev_m["reply"]
        assert "2026-07-01 ~ 2026-07-31" in f_prev_m["reply"]

        # 5) 顶部显式锁定历史截止日为 8 月 31 日时，严禁穿透上界查到 9 月
        locked_aug = {
            "period_start": "2026-08-01",
            "period_end": "2026-09-01",
            "as_of_date": "2026-08-31",
        }
        blocked_sep = _ask(client, "那 9 月呢", prev=first_aug, params=locked_aug)
        assert not blocked_sep["metrics"]
        assert "2026-08-31" in blocked_sep["reply"]

        bounded_cur = _ask(client, "那本月呢", prev=first_aug, params=locked_aug)
        assert bounded_cur["query_scope"]["period_end"] == "2026-09-01"
        assert bounded_cur["query_scope"]["as_of_date"] == "2026-08-31"
        assert "300.00" not in bounded_cur["reply"]

        # 6) 无数据历史月（2026-06）：如实披露无已同步销售与退货记录，绝不伪造 0
        no_data = _ask(client, "2026年6月净销售额是多少？", params=top_sep)
        assert not no_data["metrics"]
        assert "尚未同步" in no_data["reply"]

        # 7) 10 分钟过期（605s）与未来时间戳（+45s）均不继承松林门店，回全公司 9 月 900.00 元
        now_i = int(time.time())
        for bad_ts in (now_i - 605, now_i + 45):
            r_uninh = _ask(client, "那本月呢", prev=first_aug, prev_ts=bad_ts, params=top_sep)
            assert r_uninh["query_scope"]["store_key"] is None
            assert "900.00" in r_uninh["reply"]

        # 8) 复杂不支持日期仍保持清晰提示
        unsup = _ask(client, "去年上半年净销售额是多少？", params=top_sep)
        assert not unsup["metrics"]
        assert "顶部选择" in unsup["reply"]

    # 9) 跨年（2026-01 -> 再往前一个月 -> 2025-12）与部分月账本截数（2026-01-01 ~ 2026-01-15）
    with TestClient(create_app(local_identity=(tid_xy, "boss-1", "boss"))) as xy_client:
        jan_turn = _ask(xy_client, "北辰超市本月净销售额是多少？")
        assert jan_turn["query_scope"]["period_start"] == "2026-01-01"
        assert jan_turn["query_scope"]["period_end"] == "2026-01-16"
        assert "2026-01-01 ~ 2026-01-15" in jan_turn["reply"]
        assert "300.00" in jan_turn["reply"]

        dec_turn = _ask(xy_client, "再往前一个月", prev=jan_turn)
        assert dec_turn["query_scope"]["period_start"] == "2025-12-01"
        assert dec_turn["query_scope"]["period_end"] == "2026-01-01"
        assert "2025-12-01 ~ 2025-12-31" in dec_turn["reply"]
        assert "420.00" in dec_turn["reply"]


def test_zk1_05_t02_t20_per_dimension_reset_unknown_combinations_and_rls_reparse(
    seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-05-link-secret-00000000000000")
    pwd = secrets.token_urlsafe(16)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    tid = f"{seed.tenant_id}-zk105"
    with seed.session() as db, db.begin():
        seed_s2_products(db, tid)
        bid = int(
            db.scalar(
                text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t LIMIT 1"),
                {"t": tid},
            )
        )
        # 额外加入纯数字编码零动销商品 9090，以及 rep-a 仅负责春风超市、rep-b 负责秋月便利的片区绑定
        db.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category, unit_cost_cents)"
                " VALUES (:t, '9090', '山楂气泡水', '饮料', 800)"
            ),
            {"t": tid},
        )
        cust_rows = (
            db.execute(
                text("SELECT external_code, customer_id FROM std_customers WHERE tenant_id = :t"),
                {"t": tid},
            )
            .mappings()
            .all()
        )
        by_code = {str(r["external_code"]): int(r["customer_id"]) for r in cust_rows}
        db.execute(
            text(
                "INSERT INTO std_assignments"
                " (tenant_id, customer_id, rep_user_id, valid_from,"
                "  assignment_source, import_batch_id)"
                " VALUES"
                " (:t, :ca, 'rep-a', '2026-01-01', 'erp_master', :b),"
                " (:t, :cb, 'rep-b', '2026-01-01', 'erp_master', :b)"
            ),
            {"t": tid, "ca": by_code["S2-A"], "cb": by_code["S2-B"], "b": bid},
        )
        qiuyue_ck = str(
            db.scalar(
                text(
                    "SELECT canonical_key FROM v_canonical_customers"
                    " WHERE tenant_id = :t AND customer_id = :cid"
                ),
                {"t": tid, "cid": by_code["S2-B"]},
            )
        )

    top_sep = {
        "local": 1,
        "period_start": "2026-09-01",
        "period_end": "2026-10-01",
        "as_of_date": "2026-09-30",
    }

    def _ask(
        client: TestClient,
        user: str,
        message: str,
        *,
        prev: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ai_advisor.reset_advisor_rate_limits()
        body: dict[str, Any] = {
            "message": message,
            "advisor_channel": "local",
            "allow_llm_polish": False,
        }
        if prev is not None:
            body["prev_intent"] = prev["intent"]
            body["prev_scope"] = prev["query_scope"]
            body["prev_turn_ts"] = int(time.time())
        r = client.post(
            "/api/workbench/advisor/chat",
            params=top_sep,
            auth=(user, pwd),
            headers={"X-SMB-CSRF": "1"},
            json=body,
        )
        assert r.status_code == 200, r.text
        return r.json()

    with TestClient(create_app(local_identity=(tid, "boss-1", "boss"))) as boss_c:
        # 1) 单品 vs “在所有门店”逐维重置：两者均应为清润绿茶 2,222.00 元，绝不冲成全盘 8,888.00 元
        r_tea = _ask(boss_c, "boss-1", "清润绿茶净销售额是多少？")
        assert r_tea["query_scope"]["sku"] == "GT-2026"
        assert r_tea["query_scope"]["store_key"] is None
        assert "2,222.00" in r_tea["reply"]
        assert "8,888.00" not in r_tea["reply"]

        r_tea_all_stores = _ask(boss_c, "boss-1", "清润绿茶在所有门店的净销售额是多少？")
        assert r_tea_all_stores["query_scope"]["sku"] == "GT-2026"
        assert r_tea_all_stores["query_scope"]["store_key"] is None
        assert "2,222.00" in r_tea_all_stores["reply"]
        assert "8,888.00" not in r_tea_all_stores["reply"]

        # 1b) 春风超市+绿茶（1,111.00） -> 追问“那在所有门店呢”仅清门店留商品（2,222.00）
        r_cf_tea = _ask(boss_c, "boss-1", "春风超市清润绿茶的净销售额是多少？")
        assert r_cf_tea["query_scope"]["sku"] == "GT-2026"
        assert r_cf_tea["query_scope"]["store_key"] is not None
        assert "1,111.00" in r_cf_tea["reply"]

        r_drop_store_only = _ask(boss_c, "boss-1", "那在所有门店呢？", prev=r_cf_tea)
        assert r_drop_store_only["query_scope"]["sku"] == "GT-2026"
        assert r_drop_store_only["query_scope"]["store_key"] is None
        assert "2,222.00" in r_drop_store_only["reply"]

        # 1c) 从春风超市+清润绿茶追问“春风超市所有商品的净销售额”仅清商品保留门店 -> 7,777.00 元
        r_drop_prod_only = _ask(
            boss_c, "boss-1", "春风超市所有商品的净销售额是多少？", prev=r_cf_tea
        )
        assert r_drop_prod_only["query_scope"]["sku"] is None
        assert r_drop_prod_only["query_scope"]["category"] is None
        assert r_drop_prod_only["query_scope"]["store_key"] == r_cf_tea["query_scope"]["store_key"]
        assert "7,777.00" in r_drop_prod_only["reply"]

        # 2) 独立全公司重置追问“那全公司呢”：清空商品与门店，回到 8,888.00 元
        r_all_co = _ask(boss_c, "boss-1", "那全公司呢？", prev=r_tea)
        assert r_all_co["query_scope"]["sku"] is None
        assert r_all_co["query_scope"]["store_key"] is None
        assert "8,888.00" in r_all_co["reply"]

        # 3) 有效门店 + 未知商品 -> 必须主动澄清缺失商品，严禁返回春风超市总额 7,777.00 元
        for q_bad_prod in (
            "春风超市的白桃乌龙净销售额是多少？",
            "春风超市的白桃乌龙这个月卖了多少？",
            "春风超市 SKU-UNKNOWN 的净销售额是多少？",
        ):
            r_bp = _ask(boss_c, "boss-1", q_bad_prod)
            assert not r_bp["metrics"], (q_bad_prod, r_bp)
            assert "7,777.00" not in r_bp["reply"]

        # 4) 有效商品 + 未知门店 -> 必须主动澄清缺失门店，严禁返回全公司绿茶 2,222.00 元
        r_bs = _ask(boss_c, "boss-1", "西桥超市的清润绿茶净销售额是多少？")
        assert not r_bs["metrics"], r_bs
        assert "西桥超市" in r_bs["reply"]
        assert "2,222.00" not in r_bs["reply"]

        # 5) 旧有效范围 + 新未知商品追问 -> 必须澄清，严禁沿用旧门店直接给总额
        r_cf = _ask(boss_c, "boss-1", "春风超市的净销售额是多少？")
        assert "7,777.00" in r_cf["reply"]
        r_inh_unknown = _ask(boss_c, "boss-1", "那白桃乌龙的净销售额呢？", prev=r_cf)
        assert not r_inh_unknown["metrics"], r_inh_unknown
        assert "白桃乌龙" in r_inh_unknown["reply"]
        assert "7,777.00" not in r_inh_unknown["reply"]

        # 6) 包含年份、数字编码（9090）与大小写 SKU（gt-2026）分别准确命中
        r_lower_sku = _ask(boss_c, "boss-1", "2026年9月 gt-2026 的净销售额是多少？")
        assert r_lower_sku["query_scope"]["sku"] == "GT-2026"
        assert "2,222.00" in r_lower_sku["reply"]

        r_num_sku = _ask(boss_c, "boss-1", "商品编码 9090 的净销售额是多少？")
        assert r_num_sku["query_scope"]["sku"] == "9090"
        assert "0.00" in r_num_sku["reply"]

    # 7) 越线业务员（rep-a）：直接问秋月便利或伪造继承秋月便利的 prev_scope 均被拦截且零候选泄露
    with TestClient(create_app(local_identity=(tid, "rep-a", "sales"))) as sales_c:
        r_cross_direct = _ask(sales_c, "rep-a", "秋月便利的净销售额是多少？")
        assert not r_cross_direct["metrics"]
        assert "1,111.00" not in r_cross_direct["reply"]

        forged_prev = {
            "intent": "overview",
            "query_scope": {
                "period_start": "2026-09-01",
                "period_end": "2026-10-01",
                "as_of_date": "2026-09-30",
                "store_key": qiuyue_ck,
                "sku": None,
                "category": None,
            },
        }
        r_cross_inh = _ask(sales_c, "rep-a", "那本月呢？", prev=forged_prev)
        assert not r_cross_inh["metrics"]
        assert "1,111.00" not in r_cross_inh["reply"]
        assert "秋月便利" not in r_cross_inh["reply"]
