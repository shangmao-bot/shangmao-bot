"""真实 API 按问题范围取数，复查问句与手选口径、追问及脱敏方向。"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from shangmao.api import ai_advisor, cloud_advisor
from shangmao.api.app import create_app
from shangmao.api.cockpit_schemas import AdvisorChatResponse
from shangmao.demo import seed_demo

pytestmark = pytest.mark.contract


def test_advisor_scope_and_signals_match_ledger(seed, monkeypatch) -> None:
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo49-test-only-0000000000000000")
    with seed.session() as session, session.begin():
        seed_demo(session)
    ai_advisor.reset_advisor_rate_limits()
    with TestClient(create_app()) as client:
        def ask(question, previous=None, *, filters=None, previous_scope=True):
            params = {
                "demo": 1, "period_start": "2026-09-01", "period_end": "2026-10-01",
                "as_of_date": "2026-09-30",
                **(filters or {}),
            }
            body = {"message": question, "advisor_channel": "local", "allow_llm_polish": False}
            if previous:
                body.update(prev_intent=previous["intent"], prev_turn_ts=int(time.time()) - 5)
                if previous_scope:
                    body["prev_scope"] = previous["query_scope"]
            res = client.post(
                "/api/workbench/advisor/chat", params=params,
                headers={"X-SMB-CSRF": "1"}, json=body,
            )
            assert res.status_code == 200, res.text
            return res.json()

        # 单问净销不执行公司雷达，不伪报零预警。主动要经营全貌仍返回预警。
        with monkeypatch.context() as patch:
            def unexpected_radar(*args, **kwargs):
                pytest.fail("单问净销不应触发风险诊断")

            patch.setattr(ai_advisor, "query_alert_radar", unexpected_radar)
            simple = ask("本期净销售额是多少？")
            assert "489,148.26" in simple["reply"]
            assert not any("预警" in item["label"] for item in simple["metrics"])
        summary = ask("这段时间生意怎么样？销售额、订单和铺货情况如何？")
        assert any(item["label"] == "待处理预警" for item in summary["metrics"])
        ai_advisor.reset_advisor_rate_limits()

        # K11 / U08：半开日期区间和筛选取数均与顶部手选一致。
        for day, amount in ((1, "16,206.80"), (2, "15,556.80")):
            actual = ask(f"9月{day}日净销售是多少")
            daykey = f"2026-09-{day:02}"
            manual = ask("净销售是多少", filters={
                "period_start": daykey, "period_end": f"2026-09-{day+1:02}", "as_of_date": daykey,
            })
            assert actual["reply"] == manual["reply"]
            assert amount in actual["reply"]
            assert actual["query_scope"] == manual["query_scope"]
        assert ask("昨天卖了多少")["query_scope"]["period_start"] == "2026-09-29"
        assert ask("上周卖了多少")["query_scope"]["period_start"] == "2026-09-21"
        # WO-57 B1.3：显式单区间（9月1日到2日）直接查账（16,206.80 + 15,556.80 = 31,763.60）
        rng_12 = ask("9月1日到2日净销售是多少")
        assert rng_12["query_scope"]["period_start"] == "2026-09-01"
        assert rng_12["query_scope"]["period_end"] == "2026-09-03"
        assert rng_12["query_scope"]["as_of_date"] == "2026-09-02"
        assert "31,763.60" in rng_12["reply"]
        assert not ask("去年上半年净销售是多少")["metrics"]
        assert not ask("2月31日净销售是多少")["metrics"]
        ai_advisor.reset_advisor_rate_limits()
        assert not ask("10月净销售是多少")["metrics"]
        assert not ask("2026-10-01净销售是多少")["metrics"]
        article = ask("临期库存怎么处理？请查新经销公司知识库，给出文章及出处。")
        assert "没有检索" in article["reply"]
        assert "出处" in article["reply"]
        assert not article["metrics"]
        assert not article["judgment_context"]
        for prompt in ("10月份的净销售额是多少", "10月为什么不赚钱"):
            missing = ask(prompt, filters={
                "period_start": "2026-10-01", "period_end": "2026-11-01",
                "as_of_date": "2026-10-31",
            })
            assert "尚未同步" in missing["reply"]
            assert all(word not in missing["reply"] for word in ("0 单", "0 家", "毛利", "风险"))
            assert not any(missing[key] for key in (
                "metrics", "bullets", "suggestions", "actions", "doc_refs", "judgment_context"
            ))
        ai_advisor.reset_advisor_rate_limits()
        sku = ask("DM-DRY-01净销售额是多少")
        assert sku["query_scope"]["sku"] == "DM-DRY-01"
        assert sku["metrics"] == ask("净销售额是多少", filters={"sku": "DM-DRY-01"})["metrics"]
        manual = ask("净销售额是多少？", filters={"category": "乳品"})
        named = ask("乳品净销售额是多少？")
        assert "69,740.60" in named["reply"]
        assert named["metrics"] == manual["metrics"]
        assert "待处理风险" not in named["reply"]
        assert all("预警" not in row["label"] for row in named["metrics"])
        assert not named["actions"]
        assert not named["doc_refs"]
        assert not named["judgment_context"]
        assert not any("风险" in row["label"] for row in named["suggestions"])
        prior = ask("那上个月呢", named)
        assert prior["query_scope"]["category"] == "乳品"
        assert prior["query_scope"]["period_start"] == "2026-08-01"
        assert named["query_scope"]["category"] == "乳品"
        assert ask("继续", named)["metrics"] == manual["metrics"]
        unsupported = ask("9 月哪家门店退货金额最多？")
        assert "暂不支持" in unsupported["reply"]
        assert not unsupported["metrics"]

        ai_advisor.reset_advisor_rate_limits()
        # K09 / K10：不靠前端声明授权，旧客户端没有上下文就先澄清。
        first = ask("城南·盛华连锁超市 DM-DRY-01 为什么不拿货？")
        follow = ask("继续", first)
        assert "盛华连锁超市" in follow["reply"]
        assert first["query_scope"]["sku"] == "DM-DRY-01"
        assert follow["query_scope"] == first["query_scope"]
        assert all(it["kind"] != "company_fact" for it in first["judgment_context"])
        assert "请补充" in ask("继续", first, previous_scope=False)["reply"]
        stock = ask("为什么缺货", first)
        assert stock["intent"] == "inventory_expiry"
        assert "盛华连锁超市" in stock["reply"]
        assert "仓库库存" in stock["reply"]
        assert stock["query_scope"] == first["query_scope"]
        assert not stock["metrics"]
        assert not stock["judgment_context"]
        assert ask("为什么不赚钱", first)["intent"] == "business_health_diagnosis"
        first["query_scope"]["store_key"] = "not-a-real-store"
        assert "没有可见门店" in ask("继续", first)["reply"]
        assert "没有可见门店" in ask("为什么缺货", first)["reply"]

        # K01 / K02：历史无应收快照时不出比例，没有可比数字时不投票。
        partial = ask("9月1日为什么不赚钱")
        assert any("毛利环比待核" in m["sub"] for m in partial["metrics"])
        assert all("月度毛利三因子" not in b for b in partial["bullets"])
        old = ask("上个月为什么不赚钱")
        assert "应收欠款占本期净销" not in old["reply"]
        assert any("缺少有效应收快照" in b for b in old["bullets"])
        for draft in (follow, ask("为什么不赚钱", filters={
            "period_start": "2025-09-01", "period_end": "2025-10-01", "as_of_date": "2025-09-30",
        })):
            for mode in ("standard", "expert"):
                packet, _, facts, entities = cloud_advisor.build_cloud_signal_bundle(
                    local_draft=AdvisorChatResponse.model_validate(draft),
                    viewer_role="boss", mode=mode,
                )
                assert packet["business_posture"] == "unknown"
                assert not packet["signal_facts"]
                assert not facts
                assert not entities
    ai_advisor.reset_advisor_rate_limits()
