"""回归测试：啄客AI 专家诊断质量深度审计双仓联合修复（P0/P1 全链路锁死）。

覆盖：
1. P0-1：老板问「目前公司经营主要问题出在哪、为什么不赚钱」必归 business_health_diagnosis，
   且 router 复杂专家判定与作答意图完全对齐（不误落窄毛利表，也不误伤纯毛利瀑布/老店/临期）；
2. P0-4 & 原因 2：脱敏信号包绝不把净销售标为 revenue_yoy、绝不把毛利额重复标为 gross_margin_rate；
   负向风险指标（销退率/逾期率/流失率）上升必判为经营恶化（declining），严禁误判 growing/stable；
   匿名实体槽位（CAT_*/STORE_*）安全外发零原名零金额；回填去重防病句；
3. P1-1 / P1-2 / P0-5：保留本机高含金量账本核验 bullets、接通云端 followups 多轮聚焦芯片、
   本地复检或岗位复检回退时诚实披露；
4. P0-6：同账期不同聚焦问题生成互异 signal_hash，杜绝串缓存。
"""

from __future__ import annotations

import base64
import json
import os
from datetime import UTC, datetime

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from shangmao.api import advisor_router, ai_advisor, cloud_advisor
from shangmao.api.cockpit_schemas import AdvisorChatResponse, AdvisorMetric, AdvisorSignal

pytestmark = pytest.mark.unit


def _make_boss_health_draft() -> AdvisorChatResponse:
    return AdvisorChatResponse(
        intent="business_health_diagnosis",
        intent_label="公司经营全盘体检",
        engine_mode="deterministic",
        role="boss",
        role_label="老板全局",
        role_ontology_id="boss",
        role_title="老板全局参谋",
        reply="本机已完成多维经营体检，查出 4 处主要经营症结。",
        metrics=[
            AdvisorMetric(
                label="本期净销售（环比）",
                value="52.18万",
                sub="环比 -8.3%",
                tone="bad",
            ),
            AdvisorMetric(
                label="销退率",
                value="14.4%",
                sub="销退 8.77万",
                signal=AdvisorSignal(code="return_rate", denominator="gross_sales", delta=10),
                tone="bad",
            ),
            AdvisorMetric(
                label="前台毛利率",
                value="14.8%",
                sub="毛利一 9.02万 · 按退货前口径、未扣销退",
                signal=AdvisorSignal(
                    code="gross_margin_rate", denominator="covered_sales", delta=-2,
                    entity=("CAT", "华东碳酸饮料线"),
                ),
                tone="warn",
            ),
            AdvisorMetric(
                label="逾期应收占比",
                signal=AdvisorSignal(
                    code="ar_overdue_ratio", denominator="receivables", delta=4,
                    entity=("STORE", "城东大润发连锁店"),
                ),
                value="42.5%",
                sub="应收余额 22.18万",
                tone="warn",
            ),
            AdvisorMetric(
                label="沉默/流失门店占比",
                signal=AdvisorSignal(code="store_churn_rate", denominator="stores", delta=5),
                value="31.5%",
                sub="沉默 18 · 流失风险 12（活跃 65 家）",
                tone="bad",
            ),
        ],
        bullets=[
            (
                "【销退与毛利口径核对】本期销退 ¥87,700.00（销退率 14.4%），"
                "前台毛利一按退货前口径核算。"
            ),
            "分部毛利偏低【华东碳酸饮料线】：净销 18.20万，毛利一 1.65万（9.1%）。",
            "重点欠款客户【城东大润发连锁店】：欠款 ¥68,500.00（截至 2026-12-08）。",
        ],
        disclosure="全盘经营体检（2026-11-01 ~ 2026-12-01）",
    )


def _encrypt_v1(pub_b64: str, clear_obj: dict, job_id: str) -> dict[str, str]:
    srv_priv = X25519PrivateKey.generate()
    c_pub = X25519PublicKey.from_public_bytes(base64.b64decode(pub_b64))
    key = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=cloud_advisor.HKDF_INFO
    ).derive(srv_priv.exchange(c_pub))
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(
        nonce,
        json.dumps(clear_obj, ensure_ascii=False).encode("utf-8"),
        f"zhuoke-v1:{job_id}".encode(),
    )
    return {
        "ephemeral_server_pubkey_b64": base64.b64encode(
            srv_priv.public_key().public_bytes_raw()
        ).decode("ascii"),
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
    }


def test_boss_holistic_profit_diagnosis_intent_and_router_upgrade() -> None:
    boss_q = "给我诊断一下，目前公司经营，主要的问题出在哪里，为什么不赚钱"
    assert ai_advisor.classify_advisor_intent(boss_q) == "business_health_diagnosis"

    # 即使旧调用方传入了窄意图 margin_waterfall，router 复杂专家判定也必须自动升级为全盘体检
    rt = advisor_router.route_advisor_message(
        boss_q,
        intent="margin_waterfall",
        cloud_sensitive_signal_waiver=True,
        explicit_channel="cloud_expert",
    )
    assert rt.decision == "confirm_expert"
    assert rt.effective_intent == "business_health_diagnosis"

    # 窄域专业问题仍精准落原意图，不误伤
    assert ai_advisor.classify_advisor_intent("毛利三因子瀑布怎么拆解？") == "margin_waterfall"
    assert (
        ai_advisor.classify_advisor_intent("这段时间赚了多少毛利、毛利率怎么样？对比上月差在哪？")
        == "margin_waterfall"
    )
    assert (
        ai_advisor.classify_advisor_intent("帮我查查最近停购的老店，是不是业务员不敢供货？")
        == "growth_meta_diagnosis"
    )
    assert ai_advisor.classify_advisor_intent("帮我诊断一下仓库临期积压风险") == "inventory_expiry"


def test_signal_bundle_accuracy_negative_risk_posture_and_entity_slots() -> None:
    draft = _make_boss_health_draft()
    packet, x_priv, fact_map, entity_map = cloud_advisor.build_cloud_signal_bundle(
        local_draft=draft,
        viewer_role="boss",
        mode="expert",
        followup_focus="sku_drilldown",
    )

    wire = json.dumps(packet, ensure_ascii=False)
    # 严守零泄密红线：真名、金额、人民币符号绝不出网
    assert "华东碳酸饮料线" not in wire
    assert "城东大润发连锁店" not in wire
    assert "52.18" not in wire
    assert "¥" not in wire
    assert "￥" not in wire

    assert packet["business_posture"] == "declining"
    assert packet["followup_focus"] == "sku_drilldown"
    facts_by_code = {f["metric_code"]: f for f in packet["signal_facts"]}
    assert "revenue_yoy" not in facts_by_code
    assert facts_by_code["revenue_mom"]["direction"] == "down"
    assert facts_by_code["return_rate"]["direction"] == "up"
    assert facts_by_code["return_rate"]["magnitude_band"] == "extreme"
    assert facts_by_code["gross_margin_rate"]["direction"] == "down"
    assert facts_by_code["ar_overdue_ratio"]["direction"] == "up"
    assert facts_by_code["store_churn_rate"]["direction"] == "up"

    # 匿名品类/客户槽位已真实建立且绑定在 local_entity_map
    assert any(k.startswith("CAT_") for k in entity_map)
    assert any(k.startswith("STORE_") for k in entity_map)
    assert "华东碳酸饮料线" in entity_map.values()
    assert "城东大润发连锁店" in entity_map.values()

    # 即使针对纯毛利页 3 张静态卡（含净销售 52.18万 / 毛利一 9.02万 / 前台毛利率 14.8%），
    # 也不再把净销售标成 revenue_yoy、不再把毛利一重复标成 gross_margin_rate、不拼双份金额
    margin_draft = AdvisorChatResponse(
        intent="margin_waterfall",
        intent_label="赚了多少毛利、差在哪",
        engine_mode="deterministic",
        role="boss",
        role_label="老板全局",
        reply="测试",
        metrics=[
            AdvisorMetric(label="本期净销售", value="52.18万", sub="¥521,817.16", tone="neutral"),
            AdvisorMetric(label="已核毛利一", value="9.02万", sub="¥90,180.41", tone="good"),
            AdvisorMetric(
                label="前台毛利率", value="14.8%", sub="按退货前含成本销售核算", tone="warn"
            ),
            AdvisorMetric(label="销退率", value="14.4%", sub="销退 8.77万", tone="bad"),
        ],
    )
    m_pkt, _, m_facts, _ = cloud_advisor.build_cloud_signal_bundle(
        local_draft=margin_draft, viewer_role="boss", mode="expert"
    )
    m_codes = [f["metric_code"] for f in m_pkt["signal_facts"]]
    assert "revenue_yoy" not in m_codes
    assert m_codes.count("gross_margin_rate") == 1
    assert "return_rate" in m_codes
    # 绝对水平和卡片颜色无法证明环比方向。
    assert m_pkt["business_posture"] == "unknown"
    assert all(f["direction"] == "neutral" for f in m_pkt["signal_facts"])
    # 纯金额卡去重后不再出现 "52.18万，¥521,817.16" 冗余双写
    assert all("52.18万" not in v for v in m_facts.values())
    assert cloud_advisor._format_clean_local_fact(margin_draft.metrics[0]) == "本期净销售 52.18万"

    # 验证回填去重防病句 + 保留本机核验明细 + 接通云端 followups
    cat_tok = next(k for k in entity_map if k.startswith("CAT_"))
    ctx = cloud_advisor._LocalJobContext(
        tenant_id="t_diag",
        owner_user_id="u_boss",
        job_token_hash="b" * 64,
        cloud_job_id="zkjob_diag_001",
        mode="expert",
        x25519_priv=x_priv,
        packet=packet,
        local_fact_map=fact_map,
        local_entity_map=entity_map,
        local_draft=draft,
        viewer_role="boss",
        expires_at_epoch=datetime.now(UTC).timestamp() + 300,
    )
    cloud_clear = {
        "mode_executed": "expert",
        "actual_tier": "expert",
        "settled_credits": 50,
        "model_tier": "claude_sonnet_4_6",
        "reply": {
            "headline": "高销退与薄毛利叠加老店流失正在吞噬真实利润",
            "diagnosis_claims": [
                {
                    "fact_slot": "F1",
                    "stated_direction": "down",
                    "statement": "营收环比 {{F1}} 下滑明显，规模端持续承压。",
                },
                {
                    "fact_slot": "F2",
                    "stated_direction": "up",
                    "statement": "销退率 {{F2}} 处于高位，直接侵蚀账面盈利。",
                },
            ],
            "root_causes": [f"结合 {{{{{cat_tok}}}}} 毛利结构偏薄与高退货联动，真利润被严重稀释。"],
            "action_plan": [
                {
                    "priority": "high",
                    "action": f"立即复核 {{{{{cat_tok}}}}} 退货原因并冻结低毛利大额赊销。",
                    "expected_effect": "快速止血并稳住净贡献。",
                }
            ],
            "risk_warnings": ["当前费用台账口径需同步核对。"],
            "followups": [
                {"label": "逐一排查拖累毛利的核心品项", "followup_focus": "sku_drilldown"},
                {"label": "锁定重点沉默老店回访名单", "followup_focus": "store_drilldown"},
            ],
        },
        "signed_method_constants": {},
        "citations_summary": {
            "law_count": 2,
            "expert_labels": ["资深渠道专家"],
            "skill_applied": True,
            "skill_display_name": "真利润诊断法",
        },
    }
    resp = cloud_advisor._decrypt_and_assemble_reply(
        ctx=ctx,
        envelope=_encrypt_v1(packet["client_x25519_pubkey_b64"], cloud_clear, "zkjob_diag_001"),
        credits_charged=50,
        balance_credits=1950,
    )
    assert resp.engine_mode == "cloud_expert_verified"
    # 病句去重：严禁再出现 "营收同比 本期净销售" 或 "销退率 销退率"
    assert "营收同比 本期净销售" not in resp.reply
    assert "销退率 销退率" not in resp.reply
    assert "本期净销售（环比） 52.18万" in resp.reply
    # 匿名实体已正确回填真名
    assert any("华东碳酸饮料线" in b for b in resp.bullets)
    # 本机真实账本核验 bullets 被保留，而非被云端覆盖丢弃
    assert any("销退与毛利口径核对" in b for b in resp.bullets)
    assert any("城东大润发连锁店" in b for b in resp.bullets)
    # 云端 followups 已接通至可点击建议芯片
    assert resp.suggestions[0].followup_focus == "sku_drilldown"
    assert resp.suggestions[1].followup_focus == "store_drilldown"


def test_signal_hash_separates_different_questions_and_followup_focus() -> None:
    draft = _make_boss_health_draft()
    q1 = "给我诊断一下，目前公司经营，主要的问题出在哪里，为什么不赚钱"
    q2 = "重点看看哪些门店在流失，怎么挽回老店？"
    q3 = "下一步该怎么止损整改，先办哪几件事？"

    h1 = cloud_advisor.compute_canonical_signal_hash(
        local_draft=draft,
        period_start="2026-11-01",
        period_end="2026-12-01",
        as_of_date="2026-12-08",
        followup_focus=cloud_advisor.infer_followup_focus(q1),
        question_focus=cloud_advisor.compute_question_focus_signature(q1, draft.intent),
    )
    h2 = cloud_advisor.compute_canonical_signal_hash(
        local_draft=draft,
        period_start="2026-11-01",
        period_end="2026-12-01",
        as_of_date="2026-12-08",
        followup_focus=cloud_advisor.infer_followup_focus(q2),
        question_focus=cloud_advisor.compute_question_focus_signature(q2, draft.intent),
    )
    h3 = cloud_advisor.compute_canonical_signal_hash(
        local_draft=draft,
        period_start="2026-11-01",
        period_end="2026-12-01",
        as_of_date="2026-12-08",
        followup_focus=cloud_advisor.infer_followup_focus(q3),
        question_focus=cloud_advisor.compute_question_focus_signature(q3, draft.intent),
    )
    assert len({h1, h2, h3}) == 3


def test_static_risk_prioritizes_topic_without_inventing_trend() -> None:
    draft = _make_boss_health_draft()
    draft.metrics = [AdvisorMetric(
        label="沉默/流失门店占比", value="35%", tone="neutral",
        signal=AdvisorSignal(code="store_churn_rate", denominator="stores", high_risk=True),
    )]
    packet, _, _, _ = cloud_advisor.build_cloud_signal_bundle(
        local_draft=draft, viewer_role="boss", mode="expert",
    )
    assert packet["signal_facts"][0]["direction"] == "neutral"
    assert packet["business_posture"] == "unknown"
    assert packet["topic_codes"][0] == "store_churn"
