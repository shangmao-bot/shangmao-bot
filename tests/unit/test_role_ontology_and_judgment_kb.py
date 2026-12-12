"""单元门禁：角色本体 YAML 强校验、视角切换、价值判断冲突检核与纯 DOM 安全。"""

from __future__ import annotations

import re
import shutil
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from shangmao.knowledge.judgment_kb import (
    JudgmentRule,
    adapt_external_law_card_payload,
    evaluate_judgment_conflicts,
)
from shangmao.knowledge.v2_insight_cards import InsightCardValidationError
from shangmao.roles.ontology import (
    PRIMARY_ROLE_IDS,
    RoleOntologyError,
    get_role_ontology,
    list_visible_role_ontologies,
    load_all_role_ontologies,
    load_role_ontology_file,
    resolve_effective_role_lens,
)

pytestmark = pytest.mark.unit
_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_bundled_role_ontologies_load_and_validate() -> None:
    all_roles = load_all_role_ontologies()
    for rid in PRIMARY_ROLE_IDS:
        assert rid in all_roles
        assert all_roles[rid].tier == "primary"
    assert {"boss", "finance", "sales", "ops", "scm"}.issubset(all_roles.keys())

    # admin 映射至 boss 本体
    assert get_role_ontology("admin").role_id == "boss"
    assert get_role_ontology("sales").sensitivity_clearance.value == "public"
    assert get_role_ontology("finance").sensitivity_clearance.value == "fin_cost"

    # 可见角色过滤：老板见全部，业务员仅见自身
    assert len(list_visible_role_ontologies("boss")) == 5
    assert [r.role_id for r in list_visible_role_ontologies("boss", primary_only=True)] == [
        "boss",
        "finance",
        "sales",
    ]
    assert [r.role_id for r in list_visible_role_ontologies("sales")] == ["sales"]


def test_role_ontology_rejects_privilege_escalation_and_dup_keys(tmp_path: Path) -> None:
    # 1) sales 试图在 YAML 里给自己提权到 fin_cost -> Fail-Closed
    bad_yaml = tmp_path / "sales.yaml"
    bad_yaml.write_text(
        """
schema_version: "1.0.0"
role_id: sales
title: 越权销售
tier: primary
stance: 测试
sensitivity_clearance: fin_cost
mandate:
  owns_decisions: ["测试"]
  forbidden_actions: ["测试"]
  escalation_triggers: ["测试"]
allowed_intents: ["overview"]
denied_intents: []
diagnosis_skills: []
judgment_domains: ["product_role"]
insight_signal_codes: []
memory_sources: ["company_judgment_kb"]
starter_focus_prompts: ["测试"]
""",
        encoding="utf-8",
    )
    with pytest.raises(RoleOntologyError, match="越权声明敏感度"):
        load_role_ontology_file(bad_yaml)

    # 2) sales 试图声明财务意图 -> Fail-Closed
    bad_intent = tmp_path / "sales_intent.yaml"
    bad_intent.write_text(
        bad_yaml.read_text(encoding="utf-8")
        .replace("sensitivity_clearance: fin_cost", "sensitivity_clearance: public")
        .replace(
            'allowed_intents: ["overview"]',
            'allowed_intents: ["overview", "margin_waterfall"]',
        ),
        encoding="utf-8",
    )
    with pytest.raises(RoleOntologyError, match="禁止声明敏感意图"):
        load_role_ontology_file(bad_intent)

    # 3) YAML 重复键 -> Fail-Closed
    dup_yaml = tmp_path / "dup.yaml"
    dup_yaml.write_text(
        bad_yaml.read_text(encoding="utf-8").replace(
            "sensitivity_clearance: fin_cost",
            "sensitivity_clearance: public\nsensitivity_clearance: public",
        ),
        encoding="utf-8",
    )
    with pytest.raises(RoleOntologyError, match="重复键"):
        load_role_ontology_file(dup_yaml)

    # 4) sales 文案夹带进价敏感词 -> Fail-Closed
    leak_yaml = tmp_path / "leak.yaml"
    leak_yaml.write_text(
        bad_yaml.read_text(encoding="utf-8")
        .replace("sensitivity_clearance: fin_cost", "sensitivity_clearance: public")
        .replace("stance: 测试", "stance: 查看单位成本和进价"),
        encoding="utf-8",
    )
    with pytest.raises(RoleOntologyError, match="敏感词隔离防线"):
        load_role_ontology_file(leak_yaml)


def test_resolve_effective_role_lens_is_downward_only() -> None:
    assert resolve_effective_role_lens("boss", None) == ("boss", False)
    assert resolve_effective_role_lens("boss", "finance") == ("finance", True)
    assert resolve_effective_role_lens("boss", "sales") == ("sales", True)
    assert resolve_effective_role_lens("admin", "sales") == ("sales", True)
    assert resolve_effective_role_lens("sales", "sales") == ("sales", False)

    for low_role in ("sales", "ops", "scm", "finance"):
        with pytest.raises(PermissionError):
            resolve_effective_role_lens(low_role, "boss")
    with pytest.raises(PermissionError):
        resolve_effective_role_lens("sales", "finance")


def test_evaluate_judgment_conflicts_deterministic_three_state() -> None:
    rule_margin = JudgmentRule(
        rule_id=1,
        tenant_id="t1",
        rule_code="FIN-FLOOR",
        domain="boss_redline",
        authority_level="company_rule",
        title="毛利率底线",
        rule_statement="不低于15%",
        scope_type="company",
        scope_value="*",
        visibility_tier="fin_cost",
        allowed_roles=("boss", "finance"),
        target_intents=("margin_waterfall",),
        params={"floor_margin_pct": 15.0, "zero_inversion_redline": True},
        counter_example="",
        source_origin="boss_manual",
        source_ref="",
        status="active",
        valid_from="2026-01-01",
        valid_to=None,
        review_by_date=None,
        signed_off_by="boss",
        signed_off_role="boss",
        rule_version=1,
        updated_at="2026-01-01T00:00:00Z",
    )

    # 低于底线 + 存在倒挂 -> 双冲突
    f_bad = evaluate_judgment_conflicts(
        [rule_margin],
        gross_margin_pct=Decimal("12.40"),
        active_inversion_count=2,
    )
    assert [x.status for x in f_bad] == ["conflict", "conflict"]

    # 高于底线 + 零倒挂 -> 双合规
    f_ok = evaluate_judgment_conflicts(
        [rule_margin],
        gross_margin_pct=Decimal("18.50"),
        active_inversion_count=0,
    )
    assert [x.status for x in f_ok] == ["compliant", "compliant"]

    # 缺毛利实数（NULL != 0） -> pending_data
    f_null = evaluate_judgment_conflicts([rule_margin], gross_margin_pct=None)
    assert len(f_null) == 2
    assert f_null[1].status == "pending_data"
    assert "倒挂" in f_null[1].summary
    assert f_null[0].status == "pending_data"
    assert "待核" in f_null[0].summary


def test_external_law_card_adapter_seam_validates_and_blocks_restricted_sources() -> None:
    reg = {
        "XJX-LIC-2026-LAW-001": {
            "source_kind": "ar_card",
            "licensor": "xjx_experience_ontology_public",
            "valid_until": "2027-12-31",
        }
    }
    valid_card = {
        "law_id": "XJX-LAW-CHANNEL-STUFFING",
        "source_kind": "ar_card",
        "license_ref": "XJX-LIC-2026-LAW-001",
        "source_ref": "ar_card://channel_stuffing_vs_sellthrough_law",
        "title": "压货冲量与终端真实动销背离核查规律",
        "proposition": (
            "月末集中放量但终端补货频次未同步抬升时，"
            "优先核查压货透支与次月退货抬头风险。"
        ),
        "preconditions": ["存在集中冲量采购或期末大单出货记录"],
        "failure_boundaries": ["重大节庆前正常的旺季前置备货周期需结合往年同期对照"],
        "signal_codes": ["action_loop", "store_churn_diagnostics"],
        "allowed_roles": ["boss", "finance", "ops"],
        "freshness_status": "evergreen_verified",
    }
    falsified_card = {
        **valid_card,
        "law_id": "XJX-LAW-OLD-FALSIFIED",
        "freshness_status": "falsified",
    }

    lib = adapt_external_law_card_payload(
        [valid_card, falsified_card],
        license_registry=reg,
        as_of_date=date(2026, 12, 4),
    )
    assert len(lib.cards) == 1
    assert lib.cards[0].item_id == "XJX-LAW-CHANNEL-STUFFING"
    assert lib.cards[0].card_kind == "framing_only"
    assert lib.cards[0].is_fact_override is False

    # 夹带受限访谈来源 gn_ -> 必须 Fail-Closed 阻断
    restricted_card = {
        **valid_card,
        "law_id": "XJX-LAW-LEAK",
        "source_ref": "ar_card://gn_restricted_interview_001",
    }
    with pytest.raises(InsightCardValidationError):
        adapt_external_law_card_payload(
            [restricted_card],
            license_registry=reg,
            as_of_date=date(2026, 12, 4),
        )


def test_v2_judgment_kb_frontend_pure_dom_and_syntax() -> None:
    jkb_js = _REPO_ROOT / "src/shangmao/api/static/v2/v2_judgment_kb.js"
    advisor_js = _REPO_ROOT / "src/shangmao/api/static/cockpit/ai_advisor.js"
    v2_html = (_REPO_ROOT / "src/shangmao/api/static/v2/index.html").read_text(encoding="utf-8")

    assert 'id="panel-judgment_kb"' in v2_html
    assert "/static/v2/v2_judgment_kb.js" in v2_html

    forbidden_dom = (r"\.innerHTML\s*=", r"\.outerHTML\s*=", r"insertAdjacentHTML")
    emoji_re = re.compile(r"[\U0001F300-\U0001F6FF\U0001F900-\U0001FAFF\u2600-\u26FF\u2700-\u27BF]")
    for p in (jkb_js, advisor_js):
        txt = p.read_text(encoding="utf-8")
        for pat in forbidden_dom:
            assert not re.search(pat, txt), f"{p.name} 违规使用不安全 DOM API: {pat}"
        assert not emoji_re.search(txt), f"{p.name} 包含禁止的系统 Emoji"

    node = shutil.which("node")
    if node:
        for p in (jkb_js, advisor_js, _REPO_ROOT / "src/shangmao/api/static/v2/v2_app.js"):
            res = subprocess.run([node, "--check", str(p)], capture_output=True, text=True)
            assert res.returncode == 0, f"{p.name} JS 语法错误:\n{res.stderr}"
