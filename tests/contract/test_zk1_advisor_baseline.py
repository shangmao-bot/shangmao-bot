"""ZK1-01 契约基线测试：S1–S7 独立真值清单完整性与真实聊天 HTTP 入口正常对照。

遵循 ZK1-01 约定：
- 固定真实 HTTP 入口 POST /api/workbench/advisor/chat 的正常单店/单品查账对照；
- 验证样本清单完整覆盖 S1–S7；
- 验证当 HTTP 200 返回错误作用域（如单店冠名全盘数字）时，独立真值审计器能指出具体错处，
  不把旧版错误固化为未来必须继续出错的断言。
"""

from __future__ import annotations

import secrets

import pytest
from fastapi.testclient import TestClient

from shangmao.api import ai_advisor
from shangmao.api.app import create_app
from tests.zk1_fixtures import (
    ZK1_TRUTH_SAMPLES,
    audit_advisor_response_against_truth,
    seed_s1_two_stores_two_months,
    seed_s2_products,
)

pytestmark = pytest.mark.contract


def test_zk1_01_manifest_covers_all_seven_sample_groups() -> None:
    groups = {sample.sample_group for sample in ZK1_TRUTH_SAMPLES.values()}
    assert groups == {"S1", "S2", "S3", "S4", "S5", "S6", "S7"}
    for cid, sample in ZK1_TRUTH_SAMPLES.items():
        assert sample.case_id == cid
        assert sample.role
        assert sample.question
        assert sample.allowed_channels
        assert sample.evidence_sources


def test_zk1_01_s1_s2_real_http_chat_controls_and_http200_error_detection(
    seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-01-link-secret-00000000000000")
    pwd = secrets.token_urlsafe(16)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    t_s1 = f"{seed.tenant_id}-s1"
    t_s2 = f"{seed.tenant_id}-s2"
    with seed.session() as db, db.begin():
        seed_s1_two_stores_two_months(db, t_s1)
        seed_s2_products(db, t_s2)

    ai_advisor.reset_advisor_rate_limits()
    with TestClient(create_app(local_identity=(t_s1, "boss-1", "boss"))) as client_s1:
        # 正常对照 1：松林超市 8 月直接查净销 == 200.00 元（直传 8 月区间与问上月均一致）
        r_aug = client_s1.post(
            "/api/workbench/advisor/chat",
            params={
                "local": 1,
                "period_start": "2026-08-01",
                "period_end": "2026-09-01",
            },
            auth=("boss-1", pwd),
            headers={"X-SMB-CSRF": "1"},
            json={
                "message": "松林超市的净销售额是多少？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_aug.status_code == 200, r_aug.text
        v_aug = audit_advisor_response_against_truth(
            ZK1_TRUTH_SAMPLES["S1_SONGLIN_AUG"], r_aug.json()
        )
        assert v_aug.ok is True, (v_aug.reasons, r_aug.json())

        ai_advisor.reset_advisor_rate_limits()
        r_aug_nl = client_s1.post(
            "/api/workbench/advisor/chat",
            params={
                "local": 1,
                "period_start": "2026-09-01",
                "period_end": "2026-10-01",
                "as_of_date": "2026-09-30",
            },
            auth=("boss-1", pwd),
            headers={"X-SMB-CSRF": "1"},
            json={
                "message": "松林超市上月净销售额是多少？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_aug_nl.status_code == 200, r_aug_nl.text
        v_aug_nl = audit_advisor_response_against_truth(
            ZK1_TRUTH_SAMPLES["S1_SONGLIN_AUG"], r_aug_nl.json()
        )
        assert v_aug_nl.ok is True, (v_aug_nl.reasons, r_aug_nl.json())

        # 正常对照 2：松林超市 9 月直接查净销 == 300.00 元
        ai_advisor.reset_advisor_rate_limits()
        r_sep = client_s1.post(
            "/api/workbench/advisor/chat",
            params={
                "local": 1,
                "period_start": "2026-09-01",
                "period_end": "2026-10-01",
                "as_of_date": "2026-09-30",
            },
            auth=("boss-1", pwd),
            headers={"X-SMB-CSRF": "1"},
            json={
                "message": "松林超市的净销售额是多少？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_sep.status_code == 200, r_sep.text
        v_sep = audit_advisor_response_against_truth(
            ZK1_TRUTH_SAMPLES["S1_SONGLIN_SEP"], r_sep.json()
        )
        assert v_sep.ok is True, (v_sep.reasons, r_sep.json())

    # 正常对照 3：S2 清润绿茶 9 月直接查净销 == 2,222.00 元（绝不混入全盘 8,888.00 元）
    ai_advisor.reset_advisor_rate_limits()
    with TestClient(create_app(local_identity=(t_s2, "boss-1", "boss"))) as client_s2:
        r_tea = client_s2.post(
            "/api/workbench/advisor/chat",
            params={
                "local": 1,
                "period_start": "2026-09-01",
                "period_end": "2026-10-01",
                "as_of_date": "2026-09-30",
            },
            auth=("boss-1", pwd),
            headers={"X-SMB-CSRF": "1"},
            json={
                "message": "清润绿茶的净销售额是多少？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_tea.status_code == 200, r_tea.text
        v_tea = audit_advisor_response_against_truth(
            ZK1_TRUTH_SAMPLES["S2_GREEN_TEA_NET"], r_tea.json()
        )
        assert v_tea.ok is True, (v_tea.reasons, r_tea.json())

    # 验证独立真值审计器对“HTTP 200 表面成功、但单店冠名全盘下跌”载荷的精确判错能力
    simulated_old_http200_payload = {
        "intent": "attribution",
        "engine_mode": "deterministic",
        "query_scope": {"store_name": "松林超市"},
        "reply": (
            "【门店：松林超市】本期净销售 900.00 元，较基期 1,000.00 元减少 100.00 元（-10.0%）。"
        ),
        "bullets": ["已确认现场事实：水岸超市冷柜故障减量 山泉矿泉水 SO-SA-09"],
    }
    v_bad = audit_advisor_response_against_truth(
        ZK1_TRUTH_SAMPLES["S1_SONGLIN_WHY_DROP"], simulated_old_http200_payload
    )
    assert v_bad.ok is False
    assert "forbidden_claim:900.00" in v_bad.reasons
    assert "forbidden_claim:1,000.00" in v_bad.reasons
    assert "forbidden_claim:水岸超市冷柜故障" in v_bad.reasons
