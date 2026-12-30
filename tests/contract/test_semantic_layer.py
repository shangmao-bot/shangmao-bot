"""WO-05 放行门禁：查单/歧义反问/过期政策拦截/防注入/裸数字校验。"""

from __future__ import annotations

from typing import ClassVar

import pytest
from sqlalchemy import text

from shangmao.llm.verifier import verify_text
from shangmao.semantic.entity_resolver import Ambiguous, NotFound, Resolved, resolve_customer
from shangmao.semantic.footnote import caliber_footnote
from shangmao.semantic.registry import UnknownTemplate, run_query

pytestmark = pytest.mark.contract


def _seed(session, tenant: str) -> dict[str, int]:
    session.execute(
        text("INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
             " VALUES (:t, now(), 'seed', :h)"),
        {"t": tenant, "h": f"sem-{tenant}"},
    )
    batch = session.scalar(text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t"),
                           {"t": tenant})
    customers = [
        ("江岸餐饮总部", "chain_hq", ["江岸"]),
        ("江岸餐饮桥西店", "terminal", ["桥西店", "桥西那家"]),
        ("江畔食堂", "terminal", ["江畔"]),
    ]
    ids: dict[str, int] = {}
    for name, role, aliases in customers:
        cid = session.execute(
            text("INSERT INTO std_customers (tenant_id, name, customer_role, aliases)"
                 " VALUES (:t, :n, :r, :a) RETURNING customer_id"),
            {"t": tenant, "n": name, "r": role, "a": aliases},
        ).scalar()
        ids[name] = int(cid)
    session.execute(
        text("INSERT INTO std_products (tenant_id, sku, name, base_category)"
             " VALUES (:t, 'P1', '测试奶', '乳品')"),
        {"t": tenant},
    )
    pid = session.scalar(text("SELECT product_id FROM std_products WHERE tenant_id = :t"),
                         {"t": tenant})
    session.execute(
        text("INSERT INTO std_sales_orders"
             " (tenant_id, doc_no, business_date, posted_at, billing_customer_id, batch_id)"
             " VALUES (:t, 'S-217', '2026-11-20', now(), :c, :b)"),
        {"t": tenant, "c": ids["江岸餐饮桥西店"], "b": batch},
    )
    oid = session.scalar(
        text("SELECT order_id FROM std_sales_orders WHERE tenant_id = :t AND doc_no = 'S-217'"),
        {"t": tenant},
    )
    session.execute(
        text("INSERT INTO std_sales_order_lines"
             " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
             "  trade_unit_price_cents, base_unit, base_qty)"
             " VALUES (:t, :o, :p, '箱', 2, 10000, '瓶', 24)"),
        {"t": tenant, "o": oid, "p": pid},
    )
    session.execute(
        text("INSERT INTO std_policies (tenant_id, name, valid_from, valid_to) VALUES"
             " (:t, '双十一搭赠', '2026-11-01', '2026-11-11'),"
             " (:t, '全年陈列协议', '2026-01-01', '2026-12-31')"),
        {"t": tenant},
    )
    return ids


@pytest.fixture
def seeded(seed):
    with seed.session() as s:
        ids = _seed(s, seed.tenant_id)
        s.commit()
    return seed.tenant_id, ids


@pytest.fixture(params=["trgm_alive", "trgm_blind"])
def fuzzy_env(request):
    """两种 pg_trgm 环境（WO-49 回归，覆盖中文两种 locale 行为）：
    - trgm_alive：默认相似度阈值，UTF-8 locale 下 fuzzy 层可用；
    - trgm_blind：把阈值提到 1.0 使 fuzzy 层必然空手，
      等效模拟 PG16 --locale=C 下中文产不出 trigram、只剩包含子串层的环境。
    断言在两种环境下必须一致，保证消歧结果不依赖 locale。"""
    return request.param


def _make_trgm_blind(session) -> None:
    """当前事务内把 pg_trgm 相似度阈值提到 1.0，fuzzy 层即失效。"""
    session.execute(text("SELECT set_config('pg_trgm.similarity_threshold', '1', true)"))


class TestResolver:
    def test_exact_name_resolves(self, as_role, seeded):
        tenant, ids = seeded
        with as_role(tenant, "boss-1", "boss") as s:
            r = resolve_customer(s, tenant, "江岸餐饮桥西店")
            assert isinstance(r, Resolved)
            assert r.customer_id == ids["江岸餐饮桥西店"]

    def test_alias_resolves(self, as_role, seeded):
        tenant, ids = seeded
        with as_role(tenant, "boss-1", "boss") as s:
            r = resolve_customer(s, tenant, "桥西那家")
            assert isinstance(r, Resolved)
            assert r.via == "alias"
            assert r.customer_id == ids["江岸餐饮桥西店"]

    def test_ambiguous_forces_reask(self, as_role, seeded, fuzzy_env):
        tenant, ids = seeded
        with as_role(tenant, "boss-1", "boss") as s:
            if fuzzy_env == "trgm_blind":
                _make_trgm_blind(s)
            # "江岸" 是总部精确别名 -> 保留直接认定，不反问
            r1 = resolve_customer(s, tenant, "江岸")
            assert isinstance(r1, Resolved)
            assert r1.customer_id == ids["江岸餐饮总部"]
            # 真正的歧义：两家店都以"江岸餐饮"开头，
            # 不能因总部短别名"江岸"被"江岸餐饮"包含就按短别名直接认总部
            r2 = resolve_customer(s, tenant, "江岸餐饮")
            assert isinstance(r2, Ambiguous)
            names = [n for _, n, _ in r2.candidates]
            assert "江岸餐饮总部" in names
            assert "江岸餐饮桥西店" in names

    def test_full_name_in_sentence_beats_short_alias(self, as_role, seeded, fuzzy_env):
        """完整句中含完整店名 -> 优先认定该店，不因短别名同时出现而反问或认错店。"""
        tenant, ids = seeded
        with as_role(tenant, "boss-1", "boss") as s:
            if fuzzy_env == "trgm_blind":
                _make_trgm_blind(s)
            r = resolve_customer(s, tenant, "帮我查江岸餐饮桥西店的对账单")
            assert isinstance(r, Resolved)
            assert r.customer_id == ids["江岸餐饮桥西店"]

    def test_too_short_partial_never_pins_store(self, as_role, seeded, fuzzy_env):
        """过短口述（单字）不得凭别名包含/店名前缀直接认定任何门店。"""
        tenant, _ = seeded
        with as_role(tenant, "boss-1", "boss") as s:
            if fuzzy_env == "trgm_blind":
                _make_trgm_blind(s)
            assert isinstance(resolve_customer(s, tenant, "江"), NotFound)

    def test_not_found(self, as_role, seeded):
        tenant, _ = seeded
        with as_role(tenant, "boss-1", "boss") as s:
            assert isinstance(resolve_customer(s, tenant, "完全不存在的店"), NotFound)


class TestRegistryQueries:
    def test_recent_orders_through_whitelist(self, as_role, seeded):
        tenant, ids = seeded
        with as_role(tenant, "boss-1", "boss") as s:
            rows = run_query(s, "recent_orders",
                             {"customer_id": ids["江岸餐饮桥西店"], "limit": 5})
            assert len(rows) == 1
            assert rows[0]["doc_no"] == "S-217"
            assert rows[0]["trade_unit_price_cents"] == 10000

    def test_expired_policy_blocked_by_sql(self, as_role, seeded):
        tenant, _ = seeded
        with as_role(tenant, "boss-1", "boss") as s:
            rows = run_query(s, "active_policies", {"today": "2026-11-25"})
            names = [r["name"] for r in rows]
            assert "全年陈列协议" in names
            assert "双十一搭赠" not in names  # 11-11 已过期，SQL 硬过滤

    def test_unknown_template_rejected(self, as_role, seeded):
        tenant, _ = seeded
        with as_role(tenant, "boss-1", "boss") as s, pytest.raises(UnknownTemplate):
            run_query(s, "drop_all_tables", {})

    def test_extra_params_rejected(self, as_role, seeded):
        tenant, _ = seeded
        with as_role(tenant, "boss-1", "boss") as s, pytest.raises(ValueError, match="不接受参数"):
            run_query(s, "recent_orders",
                      {"customer_id": 1, "limit": 5, "sql_tail": "; DROP TABLE std_customers"})


class TestPromptInjection:
    def test_injection_string_is_plain_value(self, as_role, seeded):
        tenant, _ = seeded
        with as_role(tenant, "boss-1", "boss") as s:
            # 注入串作为普通查询值，不改变查询结构，只能查不到
            rows = run_query(s, "warehouse_stock", {"sku": "x' OR '1'='1"})
            assert rows == []
            # 表还在
            cnt = s.execute(text("SELECT count(*) FROM std_customers")).scalar()
            assert cnt == 3


class TestVerifier:
    TOOL: ClassVar = [
        {"doc_no": "S-217", "amount_cents": 20000, "trade_qty": 2, "business_date": "2026-11-20"}
    ]

    def test_sourced_numbers_pass(self):
        out = verify_text("S-217 共 2 箱，金额 200.00 元，下单日 2026-11-20。", self.TOOL)
        assert out.ok, out.unverified

    def test_cents_have_one_yuan_value(self):
        result = [{"amount_cents": 100}]
        assert verify_text("金额 1 元", result).ok
        assert not verify_text("金额 100 元", result).ok

    def test_fabricated_money_blocked(self):
        out = verify_text("这单大概 350.00 元。", self.TOOL)
        assert not out.ok
        assert any("金额" in u for u in out.unverified)

    def test_fabricated_qty_blocked(self):
        out = verify_text("客户订了 5 箱。", self.TOOL)
        assert not out.ok
        assert any("数量" in u for u in out.unverified)

    def test_fabricated_date_blocked(self):
        out = verify_text("这笔是 11月25日 的订单。", self.TOOL)
        assert not out.ok
        assert any("日期" in u for u in out.unverified)

    def test_cn_date_form_matches_source(self):
        out = verify_text("下单日是 11月20日。", self.TOOL)
        assert out.ok, out.unverified


class TestFootnote:
    def test_footnote_format(self):
        fn = caliber_footnote("江岸餐饮桥西店", "净销售额", "2026-11", "2026-11-24 18:00")
        assert fn == "[江岸餐饮桥西店 | 净销售额 | 2026-11 | 截数 2026-11-24 18:00]"

    def test_missing_part_rejected(self):
        with pytest.raises(ValueError, match="口径回显缺 口径"):
            caliber_footnote("江岸", "", "2026-11", "2026-11-24")
