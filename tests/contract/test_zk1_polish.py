"""ZK1-13 契约测试：通过允许旧润色的 auto 真实路径验证替身调用与断言绑定（T05, T06, T12）。"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api import ai_advisor
from shangmao.api.app import create_app
from shangmao.api.cockpit_assets import COCKPIT_BUILD_HEADER, get_cockpit_build_hash
from shangmao.auth.service import create_user_account
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package

pytestmark = pytest.mark.contract


class _HttpPolishSpyGateway:
    def __init__(self) -> None:
        self.next_reply = ""
        self.calls = 0
        self.outbound_prompts: list[str] = []

    def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> str:
        self.calls += 1
        self.outbound_prompts.append("\n".join(m.get("content", "") for m in messages))
        return self.next_reply


def _seed_polish_tenant(
    session: Session, tenant_id: str, *, aug_yuan: str, sep_yuan: str, pwd: str
) -> str:
    uname = f"zk1_13_boss_{uuid.uuid4().hex[:8]}"
    create_user_account(
        session,
        tenant_id=tenant_id,
        username=uname,
        display_name="ZK13老板",
        password=pwd,
        role="boss",
    )
    import_package(
        session,
        StandardPackage(
            tenant_id=tenant_id,
            batch_hash=f"zk1-13-{tenant_id}",
            data_cutoff_at="2026-09-30T23:59:59+08:00",
            exporter_name="zk1-13",
            source_system="zk1-erp",
            tables={
                "customers": [
                    {"external_code": "C-P1", "name": "松林超市", "customer_role": "terminal"},
                ],
                "products": [
                    {
                        "sku": "SKU-P1",
                        "name": "山泉矿泉水",
                        "base_category": "饮用水",
                        "unit_cost": "6.00",
                    },
                ],
                "sales_orders": [
                    {
                        "doc_no": "SO-P-08",
                        "business_date": "2026-08-15",
                        "customer_name": "松林超市",
                    },
                    {
                        "doc_no": "SO-P-09",
                        "business_date": "2026-09-30",
                        "customer_name": "松林超市",
                    },
                ],
                "sales_order_lines": [
                    {
                        "doc_no": "SO-P-08",
                        "sku": "SKU-P1",
                        "trade_unit": "箱",
                        "trade_qty": "1",
                        "trade_unit_price": aug_yuan,
                        "base_unit": "箱",
                        "base_qty": "1",
                        "cost_amount": "400.00",
                    },
                    {
                        "doc_no": "SO-P-09",
                        "sku": "SKU-P1",
                        "trade_unit": "箱",
                        "trade_qty": "1",
                        "trade_unit_price": sep_yuan,
                        "base_unit": "箱",
                        "base_qty": "1",
                        "cost_amount": "500.00",
                    },
                ],
                "returns": [],
            },
        ),
    )
    bid = int(
        session.scalar(
            text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t LIMIT 1"),
            {"t": tenant_id},
        )
    )
    session.execute(
        text(
            "INSERT INTO sync_batch_coverage"
            " (tenant_id, batch_id, domain, business_date, status, reason)"
            " SELECT :t, :b, dom, d::date, 'complete', 'zk1-13'"
            " FROM unnest(ARRAY['sales_lines', 'returns']) AS dom"
            " CROSS JOIN generate_series('2026-08-01'::date, '2026-09-30'::date, '1 day') AS d"
            " ON CONFLICT DO NOTHING"
        ),
        {"t": tenant_id, "b": bid},
    )
    return uname


def test_zk1_13_auto_polish_http_end_to_end_invokes_spy_and_enforces_claim_bindings(
    admin_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """允许旧润色的 auto 正式登录路径：断言 spy 必被调用，拒收调换/无据归因，放行少卖 200 元。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-13-link-secret-00000000000000")
    pwd = "Zk1PolishPass2026!"

    spy = _HttpPolishSpyGateway()
    monkeypatch.setattr(
        ai_advisor.LLMGateway,
        "from_settings",
        classmethod(lambda cls, **kw: spy),
    )

    tid_up = f"t_zk113_up_{uuid.uuid4().hex[:8]}"
    tid_down = f"t_zk113_dn_{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db, db.begin():
        user_up = _seed_polish_tenant(
            db, tid_up, aug_yuan="7000.00", sep_yuan="9800.00", pwd=pwd
        )
        user_dn = _seed_polish_tenant(
            db, tid_down, aug_yuan="1000.00", sep_yuan="800.00", pwd=pwd
        )

    hdrs = {"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: get_cockpit_build_hash()}
    ai_advisor.reset_advisor_rate_limits()

    app = create_app()
    with TestClient(app) as client_up:
        r_login = client_up.post(
            "/api/auth/login",
            json={"username": user_up, "password": pwd},
            headers=hdrs,
        )
        assert r_login.status_code == 200, r_login.text

        # 1) 模拟候选调换本期与上期（本期 7,000，比上期 9,800 多卖 2,800，增长 40%）
        spy.next_reply = (
            "这段时间（2026-09-01 ~ 2026-09-30）本期净销 ¥7,000.00，"
            "比上期 ¥9,800.00 多卖 ¥2,800.00，环比增长 40.0%；"
            "一线现场事实 0 条，还有 4 项待确认。"
        )
        r1 = client_up.post(
            "/api/workbench/advisor/chat"
            "?period_start=2026-09-01&period_end=2026-10-01&as_of_date=2026-09-30",
            json={
                "message": "这段时间相比上期为什么涨跌？",
                "advisor_channel": "auto",
                "allow_llm_polish": True,
            },
            headers=hdrs,
        )
        assert r1.status_code == 200, r1.text
        d1 = r1.json()
        assert spy.calls == 1, "必须真正走过旧润色网关调用，严禁空通过"
        # 验证私有事实映射字段绝未塞入外发给模型的 prompt
        assert "period_role" not in spy.outbound_prompts[-1]
        assert "fact_bindings" not in spy.outbound_prompts[-1]
        assert "松林超市" not in spy.outbound_prompts[-1]
        assert d1["engine_mode"] == "deterministic"
        assert "实际卖了 ¥9,800.00" in d1["reply"]

    ai_advisor.reset_advisor_rate_limits()
    with TestClient(app) as client_dn:
        r_login2 = client_dn.post(
            "/api/auth/login",
            json={"username": user_dn, "password": pwd},
            headers=hdrs,
        )
        assert r_login2.status_code == 200, r_login2.text

        m_uc = re.search(r'"unverified_cause_count":\s*(\d+)', spy.outbound_prompts[-1])
        uc_cnt = int(m_uc.group(1)) if m_uc else 4
        _ = json.loads  # keep import clean

        # 2) 无现场事实追加“已确认竞品大促” -> 拒收，回退 deterministic
        spy.next_reply = (
            "2026-09-01 ~ 2026-09-30 净销 ¥800.00，比上期 ¥1,000.00 少卖 200 元"
            f"（环比下降 20.0%）；已确认竞品大促抢走客流，现场事实 0 条、待确认 {uc_cnt} 项。"
        )
        r2 = client_dn.post(
            "/api/workbench/advisor/chat"
            "?period_start=2026-09-01&period_end=2026-10-01&as_of_date=2026-09-30",
            json={
                "message": "这段时间相比上期为什么涨跌？",
                "advisor_channel": "auto",
                "allow_llm_polish": True,
            },
            headers=hdrs,
        )
        assert r2.status_code == 200, r2.text
        d2 = r2.json()
        assert spy.calls == 2
        assert d2["engine_mode"] == "deterministic"
        assert "已确认竞品大促" not in d2["reply"]

        # 3) 合法表述“少卖 200 元” + “竞品活动仍需核实” -> 通过，返回 llm_verified
        m_uc2 = re.search(r'"unverified_cause_count":\s*(\d+)', spy.outbound_prompts[-1])
        uc_cnt2 = int(m_uc2.group(1)) if m_uc2 else uc_cnt
        spy.next_reply = (
            "2026-09-01 ~ 2026-09-30 本期净销售 ¥800.00，比上期 ¥1,000.00 少卖 200 元"
            f"（环比下降 20.0%）；目前一线现场事实 0 条，"
            f"竞品活动仍需核实（还有 {uc_cnt2} 项待确认）。"
        )
        r3 = client_dn.post(
            "/api/workbench/advisor/chat"
            "?period_start=2026-09-01&period_end=2026-10-01&as_of_date=2026-09-30",
            json={
                "message": "这段时间相比上期为什么涨跌？",
                "advisor_channel": "auto",
                "allow_llm_polish": True,
            },
            headers=hdrs,
        )
        assert r3.status_code == 200, r3.text
        d3 = r3.json()
        assert spy.calls == 3
        assert d3["engine_mode"] == "llm_verified"
        assert "少卖 200 元" in d3["reply"]
        assert "竞品活动仍需核实" in d3["reply"]
