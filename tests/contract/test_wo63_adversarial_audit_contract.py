"""WO-63 Kimi 工作质量对抗性审计 PostgreSQL 真库与 HTTP 路由契约测试。"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api import (
    advisor_evidence as E,
)
from shangmao.api import (
    advisor_harness as H,
)
from shangmao.api import (
    ai_advisor,
    cockpit_routes,
)
from shangmao.api import (
    expert_membership_mcp as M,
)
from shangmao.api.app import create_app
from tests.contract.test_wo60_advisor_harness_contract import (
    CHAT_PATH,
    QPARAMS,
    _enable_harness,
    _headers,
    _install_harness_driver,
    _login,
)
from tests.contract.test_wo60_mcp_tools_rls_contract import _PERIOD, _seed_wo60, _toolset
from tests.contract.test_wo63_roi_query_contract import _roi_args, _seed_roi_world
from tests.contract.test_zk1_channel import _seed_channel_tenant

pytestmark = pytest.mark.contract


def test_real_pg_toolset_outputs_drive_expert_mcp_argument_binding_and_evidence(
    seed: Any, tmp_path: Path
) -> None:
    """消除 Ghost-Mock：用真实 PostgreSQL 工具原始输出验证专家参数回填与 EvidenceRegistry 注册。"""
    tenant_id = _seed_wo60(seed)
    boss = _toolset(tenant_id, "boss", tmp_path)

    full_dec = {
        "period_start": "2026-12-01",
        "period_end": "2027-01-01",
        "as_of_date": "2026-12-31",
    }
    overview = boss.get_company_overview(**full_dec)
    returns = boss.get_returns_analysis(**full_dec, group_by="both")
    wc = boss.get_working_capital_and_aging(as_of_date="2026-12-31", unit_dim="store")
    pnl_sku = boss.get_profit_and_loss_ranking(**full_dec, entity_dim="sku")
    mom = boss.compare_periods_or_entities(**full_dec, mode="period_mom")
    waterfall = boss.get_gross_margin_waterfall(
        baseline_period="2026-11", current_period="2026-12"
    )

    executed = [
        ("get_company_overview", overview, full_dec),
        ("get_returns_analysis", returns, {**full_dec, "group_by": "both"}),
        ("get_working_capital_and_aging", wc, {"as_of_date": "2026-12-31", "unit_dim": "store"}),
        ("get_profit_and_loss_ranking", pnl_sku, {**full_dec, "entity_dim": "sku"}),
    ]

    diag_args = M.resolve_expert_mcp_arguments(
        "expert_mcp_channel_diagnosis",
        {"issue_scenario": "ar_overdue_pressure"},
        executed,
        tenant_id=tenant_id,
        role="boss",
        scope=full_dec,
    )
    assert diag_args["return_rate_pct"] is not None
    assert diag_args["gross_margin_pct"] is not None
    assert diag_args["top1_return_share_pct"] is not None
    assert diag_args["ar_to_monthly_sales_ratio"] is not None
    assert set(diag_args["derived_from"]) >= {
        "return_rate_pct",
        "gross_margin_pct",
        "top1_return_share_pct",
        "ar_to_monthly_sales_ratio",
    }

    btkq_args = M.resolve_expert_mcp_arguments(
        "expert_mcp_store_breakeven_and_sku_btkq",
        {"scenario_input": {"visit_delivery_cost_yuan": 45, "monthly_visits": 4}},
        executed,
        tenant_id=tenant_id,
        role="boss",
        scope=full_dec,
    )
    assert btkq_args["gross_margin_pct"] is not None
    assert btkq_args["active_sku_count"] is not None
    assert btkq_args["loss_making_sku_count"] is not None

    # 真实瀑布图与 period_mom 对比在 EvidenceRegistry 中均能成功注册非零条目
    reg = E.EvidenceRegistry(
        tenant_id,
        "boss",
        "u-boss",
        full_dec["period_start"],
        full_dec["period_end"],
        full_dec["as_of_date"],
    )
    wf_count = reg.register_projection(
        "get_gross_margin_waterfall",
        H._format_tool_result_for_llm(waterfall),
        {"baseline_period": "2026-11", "current_period": "2026-12"},
    )
    mom_count = reg.register_projection(
        "compare_periods_or_entities",
        H._format_tool_result_for_llm(mom),
        {**full_dec, "mode": "period_mom"},
    )
    assert wf_count > 0
    assert mom_count > 0
    assert ("2026-11-01", "2026-12-01") in reg.baseline_periods


def test_real_pg_roi_missing_fees_enforces_null_not_zero_and_cost_status(
    seed: Any, as_role: Any, tmp_path: Path
) -> None:
    """真库缺活动费用凭证时：roi_status 为 insufficient_cost_evidence，投入为 None 而非 0。"""
    world = _seed_roi_world(seed, as_role, with_fees=False)
    boss = _toolset(world["tenant_id"], "boss", tmp_path)
    args = _roi_args(world)
    res = boss.get_roi_analysis(**args)
    data = res["data"]

    assert data["roi_status"] == "insufficient_cost_evidence"
    assert data["roi_pct"] is None
    assert data["investment_cents"] is None
    assert all("= 0 分" not in msg for msg in data["missing_evidence"])

    reg = E.EvidenceRegistry(world["tenant_id"], "boss", "u-boss")
    reg.register_projection(
        "get_roi_analysis",
        H._format_tool_result_for_llm(res),
        args,
    )
    assert all(entry.metric_key != "investment_cents" for entry in reg.entries)
    assert all(entry.metric_key != "investment_yuan" for entry in reg.entries)


def test_real_pg_store_returns_excludes_sub_distributor_and_growth_scenario_works(
    seed: Any, tmp_path: Path
) -> None:
    """真库门店退货榜严格剔除二批（sub_distributor），且四层增长诊断显式授信情景真实生效并按岗位隔离。"""
    tenant_id = _seed_wo60(seed)
    with seed.session() as session, session.begin():
        batch_id = session.execute(
            text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t LIMIT 1"),
            {"t": tenant_id},
        ).scalar_one()
        product_id = session.execute(
            text("SELECT product_id FROM std_products WHERE tenant_id = :t AND sku = 'WLJ-01'"),
            {"t": tenant_id},
        ).scalar_one()
        sub_cid = session.execute(
            text(
                """
                INSERT INTO std_customers
                  (tenant_id, external_code, name, customer_role)
                VALUES (:t, 'SUB-DIST-01', '城北二批商贸部', 'sub_distributor')
                RETURNING customer_id
                """
            ),
            {"t": tenant_id},
        ).scalar_one()
        ret_id = session.execute(
            text(
                """
                INSERT INTO std_returns
                  (tenant_id, doc_no, business_date, posted_at, customer_id,
                   batch_id, return_status)
                VALUES (:t, 'RET-SUB-01', '2026-12-15', now(), :cid, :bid, 'confirmed')
                RETURNING return_id
                """
            ),
            {"t": tenant_id, "cid": sub_cid, "bid": batch_id},
        ).scalar_one()
        session.execute(
            text(
                """
                INSERT INTO std_return_lines
                  (tenant_id, return_id, product_id, trade_unit, trade_qty,
                   trade_unit_price_cents, base_unit, base_qty)
                VALUES (:t, :rid, :pid, '罐', 20, 250, '罐', 20)
                """
            ),
            {"t": tenant_id, "rid": ret_id, "pid": product_id},
        )

    boss = _toolset(tenant_id, "boss", tmp_path)
    both = boss.get_returns_analysis(**_PERIOD, group_by="both")["data"]
    customer_names = [r["customer_name"] for r in both["top_return_customers"]]
    store_names = [r["store_name"] for r in both["top_return_stores"]]
    assert "城北二批商贸部" in customer_names
    assert "城北二批商贸部" not in store_names

    # 盈亏排行 customer_all 模式下，二批行不得写入伪造的 store_name
    pnl_all = boss.get_profit_and_loss_ranking(**_PERIOD, entity_dim="customer_all")["data"]
    for row in pnl_all["items"]:
        if row.get("customer_name") == "城北二批商贸部":
            assert "store_name" not in row

    # 四层增长诊断显式 scenario_credit_limit_yuan 真实传入诊断引擎，且进入 derived_scenario 证据域
    diag_boss = boss.run_growth_meta_diagnosis(
        query="赊销压货与回款风险排查",
        store_key="STORE-A",
        as_of_date="2026-12-18",
        scenario_credit_limit_yuan=50_000,
    )
    diag_body = diag_boss.get("data", diag_boss)
    assert diag_body["scenario_input"]["credit_limit_yuan"] == "50000"
    assert diag_body["scenario_input"]["credit_limit_cents"] == 5_000_000
    assert diag_body["credit_limit_source"] == "user_supplied_scenario"

    reg = E.EvidenceRegistry(tenant_id, "boss", "u-boss", default_as_of="2026-12-18")
    reg.register_projection(
        "run_growth_meta_diagnosis",
        H._format_tool_result_for_llm(diag_boss),
        {"query": "赊销压货", "as_of_date": "2026-12-18", "scenario_credit_limit_yuan": 50_000},
    )
    credit_entries = [e for e in reg.entries if "credit_limit" in e.metric_key]
    assert credit_entries
    assert all(e.evidence_domain == "derived_scenario" for e in credit_entries)

    sales = _toolset(tenant_id, "sales", tmp_path)
    diag_sales = sales.run_growth_meta_diagnosis(
        query="老店掉单排查",
        as_of_date="2026-12-18",
        scenario_credit_limit_yuan=50_000,
    )
    sales_body = diag_sales.get("data", diag_sales)
    assert "scenario_input" not in sales_body
    assert "credit_limit_source" not in sales_body


def test_http_membership_activate_blocks_untrusted_host_and_request_id_handles_role_and_429(
    admin_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP 会员激活阻断不可信核销主机；request_id 不将 503 临时故障缓存锁死 120 秒。"""
    tid = f"t_wo63_adv_{uuid.uuid4().hex[:8]}"
    info = _seed_channel_tenant(admin_engine, tid, cloud_enabled=False, byok_enabled=True)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    _enable_harness(tmp_path, tid, info["boss_user_id"])
    _install_harness_driver(monkeypatch, [])

    app = create_app(config_dir=tmp_path)
    hdrs = _headers()
    with TestClient(app) as cli:
        _login(cli, hdrs, info["boss_username"], info["password"])
        ai_advisor.reset_advisor_rate_limits()

        # 1. 非签名订阅码 + 攻击者自建 HTTPS 主机在路由层即返回 403 untrusted_membership_host
        act_resp = cli.post(
            "/api/workbench/advisor/membership/activate",
            headers=hdrs,
            json={
                "subscription_code": "UNSIGNED-SUB-2026-TEST",
                "mcp_base_url": "https://evil-attacker.example.com",
                "consent_accepted": True,
            },
        )
        assert act_resp.status_code == 403
        assert "官方认证订阅中心" in str(act_resp.json()["detail"])

        # 2. 首次 429 临时限流不得把同一 request_id 锁死 120s，重试应能重新执行成功
        calls = 0
        orig_slot = cockpit_routes.advisor_request_slot

        def _rate_limited_once(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ai_advisor.AdvisorRateLimitError(
                    "参谋并发繁忙，请稍后重试", retry_after_seconds=1
                )
            return orig_slot(*args, **kwargs)

        monkeypatch.setattr(cockpit_routes, "advisor_request_slot", _rate_limited_once)
        req_id = f"req-adv-{uuid.uuid4().hex}"
        r1 = cli.post(
            CHAT_PATH,
            params=QPARAMS,
            headers=hdrs,
            json={"message": "你好", "advisor_channel": "byok", "request_id": req_id},
        )
        assert r1.status_code == 429
        r2 = cli.post(
            CHAT_PATH,
            params=QPARAMS,
            headers=hdrs,
            json={"message": "你好", "advisor_channel": "byok", "request_id": req_id},
        )
        assert r2.status_code == 200
        assert calls == 2
        monkeypatch.setattr(cockpit_routes, "advisor_request_slot", orig_slot)
