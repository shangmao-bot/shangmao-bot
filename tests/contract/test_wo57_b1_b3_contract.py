"""WO-57 批次 B1 + B3 端到端契约与对抗回归测试（真实 PostgreSQL 16 + RLS）。

覆盖：
- B1.1 & B1.2：进行中自然月有效截数日不越至未来月末（停购天数/临期剩余天数/运营日均全对，
  停购附最后购货日与排序口径，临期附批号/到期日/最近库存快照日）；历史完整月不截短且新月零销售披露（Z-P2-09）；
- B1.3：显式起止日期区间（如“2026年11月1日到11月10日”“2026-11-01~2026-11-10”）直接查账，
  反转起止/多期混合仍澄清；归因披露绝不打印右开日期；
- B1.4（Z-P1-03/04/05）：warehouse 销售域拒答、working_capital 单店零泄他店（西区秘密店）、
  finance 局部筛选披露公司级口径、alerts/safety_floor/business_health_diagnosis 局部筛选不串全公司；
- B1.5（Z-P1-10/06）：跨轮切店清旧 SKU、全公司重置清 dim/warehouse；
  restricted_scope 绝不清空权威公司红线 + brand 作用域规则命中；
- B3.4：切换财务视角选 BYOK 或显式 BYOK 未启用时绝不暗换系统 LLMGateway，并明确披露原因。
"""

from __future__ import annotations

import secrets
import time
import uuid
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api import ai_advisor
from shangmao.api.advisor_knowledge import hydrate_advisor_knowledge
from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries_core import resolve_filters
from shangmao.api.cockpit_queries_ops import query_operations
from shangmao.db.session import rls_session
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.knowledge.judgment_kb import upsert_judgment_rule
from shangmao.llm.gateway import LLMGateway

pytestmark = pytest.mark.contract


def _seed_ongoing_month_tenant(db: Session, tenant_id: str) -> dict[str, Any]:
    """造一个包含进行中当前自然月交易、停购老店、14 天后到期酸奶批次的账套。"""
    today_sh = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    # 若恰逢月初 1 号仍取当天作为同步截数日；否则取昨天以便同时验证“不越今天且不越数据覆盖”
    eff_cutoff = today_sh - timedelta(days=1) if today_sh.day >= 2 else today_sh
    churn_order_day = eff_cutoff - timedelta(days=35)
    yogurt_expiry = eff_cutoff + timedelta(days=14)
    month_start = eff_cutoff.replace(day=1)

    import_package(
        db,
        StandardPackage(
            tenant_id=tenant_id,
            batch_hash=f"wo57-cur-{tenant_id}",
            data_cutoff_at=f"{eff_cutoff.isoformat()}T23:59:59+08:00",
            exporter_name="wo57-test",
            source_system="wo57-erp",
            tables={
                "customers": [
                    {
                        "external_code": "C-ACT",
                        "name": "旺角生鲜店",
                        "customer_role": "terminal",
                    },
                    {
                        "external_code": "C-STOP",
                        "name": "南山老字号超市",
                        "customer_role": "terminal",
                    },
                ],
                "products": [
                    {
                        "sku": "SKU-YOGURT",
                        "name": "低温鲜酸奶",
                        "base_category": "乳品",
                        "unit_cost": "40.00",
                    },
                    {
                        "sku": "SKU-TEA",
                        "name": "清润绿茶",
                        "base_category": "饮料",
                        "unit_cost": "20.00",
                    },
                ],
                "warehouses": [
                    {
                        "code": "WH-MAIN",
                        "name": "一号主仓",
                        "warehouse_type": "main",
                        "is_sellable": True,
                    }
                ],
                "sales_orders": [
                    {
                        "doc_no": "SO-CUR-01",
                        "business_date": eff_cutoff.isoformat(),
                        "customer_name": "旺角生鲜店",
                    },
                    {
                        "doc_no": "SO-STOP-01",
                        "business_date": churn_order_day.isoformat(),
                        "customer_name": "南山老字号超市",
                    },
                ],
                "sales_order_lines": [
                    {
                        "doc_no": "SO-CUR-01",
                        "sku": "SKU-TEA",
                        "trade_unit": "箱",
                        "trade_qty": "10",
                        "trade_unit_price": "30.00",
                        "base_unit": "箱",
                        "base_qty": "10",
                        "cost_amount": "200.00",
                    },
                    {
                        "doc_no": "SO-STOP-01",
                        "sku": "SKU-TEA",
                        "trade_unit": "箱",
                        "trade_qty": "50",
                        "trade_unit_price": "30.00",
                        "base_unit": "箱",
                        "base_qty": "50",
                        "cost_amount": "1000.00",
                    },
                ],
                "returns": [],
                "inventory_snapshots": [
                    {
                        "snapshot_date": eff_cutoff.isoformat(),
                        "warehouse_name": "一号主仓",
                        "sku": "SKU-YOGURT",
                        "on_hand": "20",
                        "allocated": "0",
                        "available": "20",
                        "expiry_date": yogurt_expiry.isoformat(),
                        "expiry_lots": [
                            {
                                "batch_no": "LOT-YOG-1229",
                                "expiry_date": yogurt_expiry.isoformat(),
                                "on_hand": "20",
                                "available": "20",
                                "unit_cost_cents": 4000,
                            }
                        ],
                    }
                ],
            },
        ),
    )
    bid = int(
        db.scalar(
            text(
                "SELECT batch_id FROM sync_batches WHERE tenant_id = :t"
                " ORDER BY batch_id DESC LIMIT 1"
            ),
            {"t": tenant_id},
        )
    )
    db.execute(
        text(
            "INSERT INTO sync_batch_coverage"
            " (tenant_id, batch_id, domain, business_date, status, reason)"
            " SELECT :t, :b, dom, d::date, 'complete', 'wo57-cur'"
            " FROM unnest(ARRAY['sales_lines', 'returns']) AS dom"
            " CROSS JOIN generate_series(:ms, :ec, '1 day') AS d"
            " ON CONFLICT DO NOTHING"
        ),
        {"t": tenant_id, "b": bid, "ms": month_start, "ec": eff_cutoff},
    )
    return {
        "today_sh": today_sh,
        "eff_cutoff": eff_cutoff,
        "month_start": month_start,
        "churn_order_day": churn_order_day,
        "yogurt_expiry": yogurt_expiry,
    }


def test_b11_b12_ongoing_month_cutoff_churn_and_expiry_evidence(
    admin_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B1.1 + B1.2：进行中自然月不越未来月末；停购与临期证据字段齐全。"""
    pwd = f"Wo57!{secrets.token_urlsafe(12)}"
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    tid = f"t_wo57_cur_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db, db.begin():
        info = _seed_ongoing_month_tenant(db, tid)

    eff_cutoff: date = info["eff_cutoff"]
    month_start: date = info["month_start"]
    churn_day: date = info["churn_order_day"]
    yogurt_exp: date = info["yogurt_expiry"]

    viewer = ViewerContext(tenant_id=tid, user_id="boss-wo57", role="boss", is_demo=False)
    with rls_session(tid, "boss-wo57", "boss", engine=admin_engine) as s:
        flt = resolve_filters(s, viewer)
        # 若今天不是当月最后一天，默认 as_of_date 绝不落在未来月末
        next_m = (month_start + timedelta(days=32)).replace(day=1)
        month_end = next_m - timedelta(days=1)
        if info["today_sh"] < month_end:
            assert flt.as_of_date == eff_cutoff.isoformat()
            assert flt.period_end == (eff_cutoff + timedelta(days=1)).isoformat()
            assert flt.as_of_date != month_end.isoformat()

        ops_env = query_operations(s, viewer, flt)
        elapsed_days = (eff_cutoff - month_start).days + 1
        # 本期净销 300.00 元（30,000 分），日均必须按已过天数算，而不是按全月 30/31 天摊薄
        expected_daily = round(30_000 / elapsed_days)
        assert abs(int(ops_env.data["kpi"]["daily_avg_net_sales_cents"]) - expected_daily) <= 1

    with TestClient(
        create_app(local_identity=(tid, "boss-wo57", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli:
        cli.auth = ("boss-wo57", pwd)

        # 停购问题：附最后购货日、截至日、精确 35 天未下单及排序门槛口径说明
        ai_advisor.reset_advisor_rate_limits()
        r_churn = cli.post(
            "/api/workbench/advisor/chat",
            params={"local": 1},
            json={
                "message": "哪些大客户停购了？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_churn.status_code == 200, r_churn.text
        d_churn = r_churn.json()
        joined_churn = d_churn["reply"] + "\n" + "\n".join(d_churn["bullets"])
        assert "南山老字号超市" in joined_churn
        assert f"最后购货 {churn_day.isoformat()}" in joined_churn
        assert f"截至 {eff_cutoff.isoformat()} 已 35 天未下单" in joined_churn
        assert "无固定大客户门槛" in joined_churn

        # 临期问题：14 天后到期酸奶必须归为可售临期（非过期死货），带批号、到期日、快照日
        ai_advisor.reset_advisor_rate_limits()
        r_exp = cli.post(
            "/api/workbench/advisor/chat",
            params={"local": 1},
            json={
                "message": "有哪些临期库存和过期死货？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_exp.status_code == 200, r_exp.text
        d_exp = r_exp.json()
        joined_exp = d_exp["reply"] + "\n" + "\n".join(d_exp["bullets"])
        assert "低温鲜酸奶" in joined_exp
        assert "批号 LOT-YOG-1229" in joined_exp
        assert f"到期日 {yogurt_exp.isoformat()}" in joined_exp
        assert f"最近库存快照日 {eff_cutoff.isoformat()}" in joined_exp
        assert "剩 14 天" in joined_exp
        assert "已过期死货 0 批" in joined_exp


def test_b13_b14_b15_b34_ranges_scopes_knowledge_and_channel_isolation(
    admin_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """覆盖 B1.1(新月零销售披露)、B1.3、B1.4(Z-P1-03/04/05)、B1.5(Z-P1-06/10) 与 B3.4 通道隔离。"""
    pwd = f"Wo57!{secrets.token_urlsafe(12)}"
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)

    tid = f"t_wo57_full_{uuid.uuid4().hex[:8]}"
    # 使用两个月前的历史完整月，验证历史完整月不被截短 + 新月零销售默认回退披露（Z-P2-09）
    today_sh = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    hist_end = today_sh.replace(day=1) - timedelta(days=1)
    hist_start = hist_end.replace(day=1)
    hist_ym = hist_start.strftime("%Y-%m")
    hist_d05 = hist_start + timedelta(days=4)
    hist_d15 = hist_start + timedelta(days=14)
    hist_d10 = hist_start + timedelta(days=9)

    with Session(admin_engine) as db, db.begin():
        import_package(
            db,
            StandardPackage(
                tenant_id=tid,
                batch_hash=f"wo57-hist-{tid}",
                data_cutoff_at=f"{hist_end.isoformat()}T23:59:59+08:00",
                exporter_name="wo57-hist",
                source_system="wo57-erp",
                tables={
                    "customers": [
                        {
                            "external_code": "C-E1",
                            "name": "东区好店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "C-W9",
                            "name": "西区秘密店",
                            "customer_role": "terminal",
                        },
                    ],
                    "products": [
                        {
                            "sku": "SKU-GREEN",
                            "name": "清润绿茶",
                            "base_category": "茶饮",
                            "unit_cost": "10.00",
                            "attr_tags": ["brand:青禾品牌"],
                        },
                        {
                            "sku": "SKU-COLA",
                            "name": "劲爽可乐",
                            "base_category": "碳酸",
                            "unit_cost": "12.00",
                        },
                    ],
                    "warehouses": [
                        {
                            "code": "WH-1",
                            "name": "一号主仓",
                            "warehouse_type": "main",
                            "is_sellable": True,
                        }
                    ],
                    "sales_orders": [
                        {
                            "doc_no": "SO-H-01",
                            "business_date": hist_d05.isoformat(),
                            "customer_name": "东区好店",
                        },
                        {
                            "doc_no": "SO-H-02",
                            "business_date": hist_d15.isoformat(),
                            "customer_name": "东区好店",
                        },
                        {
                            "doc_no": "SO-H-03",
                            "business_date": hist_d15.isoformat(),
                            "customer_name": "西区秘密店",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-H-01",
                            "sku": "SKU-GREEN",
                            "trade_unit": "箱",
                            "trade_qty": "10",
                            "trade_unit_price": "20.00",
                            "base_unit": "箱",
                            "base_qty": "10",
                            "cost_amount": "100.00",
                        },
                        {
                            "doc_no": "SO-H-02",
                            "sku": "SKU-COLA",
                            "trade_unit": "箱",
                            "trade_qty": "15",
                            "trade_unit_price": "20.00",
                            "base_unit": "箱",
                            "base_qty": "15",
                            "cost_amount": "180.00",
                        },
                        {
                            "doc_no": "SO-H-03",
                            "sku": "SKU-GREEN",
                            "trade_unit": "箱",
                            "trade_qty": "25",
                            "trade_unit_price": "20.00",
                            "base_unit": "箱",
                            "base_qty": "25",
                            "cost_amount": "250.00",
                        },
                    ],
                    "returns": [],
                    "inventory_snapshots": [
                        {
                            "snapshot_date": hist_end.isoformat(),
                            "warehouse_name": "一号主仓",
                            "sku": "SKU-GREEN",
                            "on_hand": "40",
                            "allocated": "0",
                            "available": "40",
                            "expiry_date": (hist_end + timedelta(days=20)).isoformat(),
                            "book_value_cents": 40_000,
                            "unit_cost_cents": 1000,
                            "cost_source": "snapshot_total",
                        }
                    ],
                    "ar_snapshots": [
                        {
                            "snapshot_date": hist_end.isoformat(),
                            "customer_name": "东区好店",
                            "balance": "500.00",
                            "bucket_0_30": "500.00",
                            "bucket_31_60": "0.00",
                            "bucket_61_90": "0.00",
                            "bucket_91_plus": "0.00",
                            "bucket_unknown": "0.00",
                            "credit_balance": "0.00",
                            "aging_source": "erp_native",
                        },
                        {
                            "snapshot_date": hist_end.isoformat(),
                            "customer_name": "西区秘密店",
                            "balance": "9000.00",
                            "bucket_0_30": "0.00",
                            "bucket_31_60": "0.00",
                            "bucket_61_90": "0.00",
                            "bucket_91_plus": "9000.00",
                            "bucket_unknown": "0.00",
                            "credit_balance": "0.00",
                            "aging_source": "erp_native",
                        },
                    ],
                },
            ),
        )
        bid = int(
            db.scalar(
                text(
                    "SELECT batch_id FROM sync_batches WHERE tenant_id = :t"
                    " ORDER BY batch_id DESC LIMIT 1"
                ),
                {"t": tid},
            )
        )
        db.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " SELECT :t, :b, dom, d::date, 'complete', 'wo57-hist'"
                " FROM unnest(ARRAY['sales_lines', 'returns']) AS dom"
                " CROSS JOIN generate_series(:hs, :he, '1 day') AS d"
                " ON CONFLICT DO NOTHING"
            ),
            {"t": tid, "b": bid, "hs": hist_start, "he": hist_end},
        )
        # 写入路线维度节点并绑定东区好店 -> route_east，用于验证“全公司呢”清除 dim_node
        db.execute(
            text(
                "INSERT INTO ont_dimensions (tenant_id, dim_key, name, target_entity_type)"
                " VALUES (:t, 'route', '销售片区', 'customer')"
                " ON CONFLICT (tenant_id, dim_key) DO NOTHING"
            ),
            {"t": tid},
        )
        db.execute(
            text(
                "INSERT INTO ont_dimension_nodes (tenant_id, dim_key, node_key, code, name)"
                " VALUES (:t, 'route', 'route_east', 'route_east', '东区片区')"
                " ON CONFLICT DO NOTHING"
            ),
            {"t": tid},
        )
        east_ek = str(
            db.scalar(
                text(
                    "SELECT canonical_key FROM v_canonical_customers"
                    " WHERE tenant_id = :t AND name = '东区好店' LIMIT 1"
                ),
                {"t": tid},
            )
        )
        db.execute(
            text(
                "INSERT INTO ont_entity_dimension_bindings"
                " (tenant_id, binding_key, entity_type, entity_key, dim_key, node_key,"
                "  valid_from, valid_to)"
                " VALUES (:t, 'bk-rt-east', 'customer', :ek, 'route', 'route_east', :vf, NULL)"
            ),
            {"t": tid, "ek": east_ek, "vf": hist_start - timedelta(days=30)},
        )

    # 写入 1 条公司权威红线 + 1 条 brand 级规则（验证 Z-P1-06）
    with rls_session(tid, "boss-wo57", "boss", engine=admin_engine) as s:
        upsert_judgment_rule(
            s,
            tid,
            actor_user_id="boss-wo57",
            actor_role="boss",
            rule_code="REDLINE_NO_EXTEND_AR",
            domain="boss_redline",
            authority_level="safety_floor",
            title="严禁私自延长赊销账期",
            rule_statement="任何门店未经老板书面签认不得延长赊销账期。",
            scope_type="company",
            scope_value="*",
            visibility_tier="public",
            valid_from=hist_start - timedelta(days=30),
        )
        upsert_judgment_rule(
            s,
            tid,
            actor_user_id="boss-wo57",
            actor_role="boss",
            rule_code="BRAND_QINGHE_PROTECT",
            domain="product_role",
            authority_level="company_rule",
            title="青禾品牌控价保护",
            rule_statement="青禾品牌主力饮品不得低于指导价出货。",
            scope_type="brand",
            scope_value="青禾品牌",
            visibility_tier="public",
            valid_from=hist_start - timedelta(days=30),
        )

        # 验证 Z-P1-06：restricted_scope / 仅仓库切片不清空权威公司红线；SKU 命中 brand 规则
        hyd_restricted = hydrate_advisor_knowledge(
            s,
            tenant_id=tid,
            role="boss",
            intent="overview",
            as_of_date=hist_end,
            engine_mode="deterministic",
            warehouse="一号主仓",
            restricted_scope=True,
        )
        assert hyd_restricted.items == ()
        assert any(
            it.source_ref == "judgment_rule:REDLINE_NO_EXTEND_AR"
            for it in hyd_restricted.authoritative_company_rules
        )

        hyd_brand = hydrate_advisor_knowledge(
            s,
            tenant_id=tid,
            role="boss",
            intent="overview",
            as_of_date=hist_end,
            engine_mode="deterministic",
            sku_id="SKU-GREEN",
            restricted_scope=True,
        )
        assert any(it.source_ref == "judgment_rule:BRAND_QINGHE_PROTECT" for it in hyd_brand.items)
        assert any(
            it.source_ref == "judgment_rule:REDLINE_NO_EXTEND_AR"
            for it in hyd_brand.authoritative_company_rules
        )

        # 验证 B1.1 历史完整月不被截短且带新月零销售回退披露（Z-P2-09）
        flt_hist = resolve_filters(
            s, ViewerContext(tenant_id=tid, user_id="boss-wo57", role="boss", is_demo=False)
        )
        assert flt_hist.period_start == hist_start.isoformat()
        assert flt_hist.as_of_date == hist_end.isoformat()
        assert flt_hist.default_period_fallback_note is not None
        assert hist_ym in flt_hist.default_period_fallback_note

    # 监控 LLMGateway.chat 调用次数，确保 B3.4 零暗换系统 Gateway
    gw_calls: list[Any] = []

    def _forbid_gateway_chat(self: Any, *args: Any, **kwargs: Any) -> str:
        gw_calls.append((args, kwargs))
        return "不应被调用"

    monkeypatch.setattr(LLMGateway, "chat", _forbid_gateway_chat)
    monkeypatch.setattr(
        LLMGateway,
        "from_settings",
        classmethod(lambda cls, **_kw: cls.__new__(cls)),
    )

    with TestClient(
        create_app(local_identity=(tid, "boss-wo57", "boss")),
        headers={"X-SMB-CSRF": "1"},
    ) as cli:
        cli.auth = ("boss-wo57", pwd)
        top_hist = {
            "local": 1,
            "period_start": hist_start.isoformat(),
            "period_end": (hist_end + timedelta(days=1)).isoformat(),
            "as_of_date": hist_end.isoformat(),
        }

        def _chat(
            msg: str,
            *,
            params: dict[str, Any] | None = None,
            channel: str = "local",
            allow_polish: bool = False,
            prev: dict[str, Any] | None = None,
            intent: str | None = None,
            role_lens: str | None = None,
        ) -> dict[str, Any]:
            ai_advisor.reset_advisor_rate_limits()
            body: dict[str, Any] = {
                "message": msg,
                "advisor_channel": channel,
                "allow_llm_polish": allow_polish,
            }
            if intent is not None:
                body["intent"] = intent
            if role_lens is not None:
                body["role_lens"] = role_lens
            if prev is not None:
                body["prev_intent"] = prev["intent"]
                body["prev_scope"] = prev["query_scope"]
                body["prev_turn_ts"] = int(time.time()) - 1
            r = cli.post(
                "/api/workbench/advisor/chat",
                params=(params if params is not None else top_hist),
                json=body,
            )
            assert r.status_code == 200, r.text
            return r.json()

        # 1) B1.1 (Z-P2-09)：无参调用 overview 返回历史月并披露当前新月无销售
        r_ov = cli.get("/api/workbench/overview", params={"local": 1})
        assert r_ov.status_code == 200
        assert "尚无已确认销售记录" in r_ov.json()["disclosure"]["caliber_note"]

        # 2) B1.3：显式起止日期区间直接查账（1~10日仅含 SO-H-01 = ¥200.00）
        q_cn_range = (
            f"{hist_start.year}年{hist_start.month}月1日到"
            f"{hist_start.month}月10日的净销售额和退货额是多少？"
        )
        d_rng = _chat(q_cn_range)
        assert d_rng["query_scope"]["period_start"] == hist_start.isoformat()
        assert d_rng["query_scope"]["period_end"] == (hist_d10 + timedelta(days=1)).isoformat()
        assert d_rng["query_scope"]["as_of_date"] == hist_d10.isoformat()
        assert "200.00" in d_rng["reply"]
        assert "请在顶部选择" not in d_rng["reply"]

        q_iso_range = f"{hist_start.isoformat()}~{hist_d10.isoformat()} 的销售额是多少？"
        d_iso = _chat(q_iso_range)
        assert d_iso["query_scope"]["as_of_date"] == hist_d10.isoformat()
        assert "200.00" in d_iso["reply"]

        # 反转起止日期澄清
        d_rev = _chat(f"{hist_start.month}月10日到{hist_start.month}月1日卖了多少？")
        assert "顺序有误" in d_rev["reply"]

        # Q14 归因披露绝不打印右开日期 (hist_d10 + 1)
        d_attr = _chat(
            f"{hist_start.isoformat()}~{hist_d10.isoformat()} 销售额为什么波动？",
            intent="attribution",
        )
        right_open_s = (hist_d10 + timedelta(days=1)).isoformat()
        assert f"{hist_start.isoformat()} ~ {hist_d10.isoformat()}" in d_attr["disclosure"]
        assert right_open_s not in d_attr["disclosure"]

        # 3) B1.4 (Z-P1-04)：warehouse 在销售/资金/预警域拒答，不返全公司数字
        for wh_intent in (
            "overview",
            "margin_waterfall",
            "working_capital",
            "alerts",
            "safety_floor",
        ):
            d_wh = _chat(
                "查一下情况",
                params={**top_hist, "warehouse": "一号主仓"},
                intent=wh_intent,
            )
            assert not d_wh["metrics"], (wh_intent, d_wh)
            assert "暂不支持按仓库" in d_wh["reply"]
            assert "1,000.00" not in d_wh["reply"]

        # warehouse 在 inventory_expiry 正常放行
        d_wh_inv = _chat(
            "看看库存和临期",
            params={**top_hist, "warehouse": "一号主仓"},
            intent="inventory_expiry",
        )
        assert d_wh_inv["metrics"]
        assert "清润绿茶" in (d_wh_inv["reply"] + "\n" + "\n".join(d_wh_inv["bullets"]))

        # 4) B1.4 (Z-P1-03)：working_capital 单店查东区好店绝不泄露“西区秘密店”
        d_wc_east = _chat("东区好店的应收账龄和资金占用怎么样？", intent="working_capital")
        wc_east_txt = d_wc_east["reply"] + "\n" + "\n".join(d_wc_east["bullets"])
        assert "东区好店" in wc_east_txt
        assert "500.00" in wc_east_txt
        assert "西区秘密店" not in wc_east_txt
        assert "9,000.00" not in wc_east_txt

        # working_capital 按 SKU 筛选明确拒答且不泄他店
        d_wc_sku = _chat("清润绿茶的资金占用是多少？", intent="working_capital")
        assert "暂不支持按商品" in d_wc_sku["reply"]
        assert "西区秘密店" not in (d_wc_sku["reply"] + "\n" + "\n".join(d_wc_sku["bullets"]))

        # /api/workbench/finance 带局部筛选时明确披露 working_capital 为公司级口径
        r_fin_sc = cli.get("/api/workbench/finance", params={**top_hist, "sku": "SKU-GREEN"})
        assert r_fin_sc.status_code == 200
        fin_data = r_fin_sc.json()["data"]
        assert fin_data["working_capital_report"]["scope_applied"] is False
        assert "未按当前" in fin_data["working_capital_scope_note"]

        # 5) B1.4 (Z-P1-05)：alerts / safety_floor 按 SKU 明确拒答；health 局部体检不混全盘预警
        d_al_sku = _chat("清润绿茶有什么预警？", intent="alerts")
        assert not d_al_sku["metrics"]
        assert "暂不支持" in d_al_sku["reply"]

        d_sf_sku = _chat("清润绿茶资金安全带怎么样？", intent="safety_floor")
        assert not d_sf_sku["metrics"]
        assert "暂不支持" in d_sf_sku["reply"]

        d_bh_sku = _chat("给清润绿茶做个经营体检", intent="business_health_diagnosis")
        assert "西区秘密店" not in (d_bh_sku["reply"] + "\n" + "\n".join(d_bh_sku["bullets"]))
        assert any("未混入当前局部体检" in b for b in d_bh_sku["bullets"])

        # 6) B1.5 (Z-P1-10)：先问清润绿茶再追问“东区好店呢？”清空旧 SKU（返整店 500）
        t1_green = _chat("清润绿茶的净销售额是多少？")
        assert t1_green["query_scope"]["sku"] == "SKU-GREEN"
        assert "700.00" in t1_green["reply"]

        t2_east = _chat("东区好店呢？", prev=t1_green)
        assert t2_east["query_scope"]["store_key"] is not None
        assert t2_east["query_scope"]["sku"] is None
        assert "500.00" in t2_east["reply"]

        # 带 dim_key=route&dim_node=route_east 问“那全公司呢？”清空 dim，返全公司 1,000.00
        t_all = _chat(
            "那全公司呢？",
            params={**top_hist, "dim_key": "route", "dim_node": "route_east"},
        )
        assert "1,000.00" in t_all["reply"]

        # 7) B3.4：切换财务视角选 byok 且 allow_llm_polish=True 时，严禁暗换系统 LLMGateway
        gw_calls.clear()
        d_f0 = _chat(
            "本月销售情况怎么样？",
            params=top_hist,
            channel="byok",
            allow_polish=True,
            role_lens="finance",
        )
        assert len(gw_calls) == 0
        assert d_f0["engine_mode"] == "deterministic"
        assert "切换视角预演模式下暂不调用自配大模型" in d_f0["disclosure"]

        # 显式选择 byok（未配置 BYOK）且 allow_llm_polish=True 时，同样严禁暗换系统 LLMGateway
        d_byok_off = _chat(
            "本月销售情况怎么样？",
            channel="byok",
            allow_polish=True,
        )
        assert len(gw_calls) == 0
        assert d_byok_off["engine_mode"] == "deterministic"
