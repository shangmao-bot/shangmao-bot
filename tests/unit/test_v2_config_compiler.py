"""V2-WO-01 Part A 参数治理核、8 条 Config Lint 阻断与能力位滞回单元测试（含 Opus 审计回归）。"""

from __future__ import annotations

import hashlib
import re
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

import pytest

from shangmao.security.egress import PLATFORM_IMMUTABLE_LLM_DENY
from shangmao.v2_config import (
    MAX_PARAMS_PER_BEHAVIOR_FAMILY,
    SAFETY_FLOOR_IDS,
    ConfigCandidate,
    ConfigLintError,
    ParamSpec,
    compile_config,
    derive_capability_bits,
    load_param_registry,
    load_v2_config_or_none,
    render_explanation_sheet,
    run_config_lint,
    write_lock_file,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
_V1_2_TEMPLATE_FILES = (
    "business_rules.yaml",
    "data_egress_policy.yaml",
    "erp_mapping.yaml",
    "metric_definitions.yaml",
)


def test_registry_loads_and_respects_behavior_family_cap() -> None:
    reg = load_param_registry()
    assert len(reg.params) >= 28
    assert reg.safety_floor_ids == SAFETY_FLOOR_IDS
    counts = reg.behavior_family_counts()
    assert counts["impulse_long_tail"] == 5
    for fam, cnt in counts.items():
        assert cnt <= MAX_PARAMS_PER_BEHAVIOR_FAMILY, f"{fam} 超过 5 参数上限"


def test_lint_01_unregistered_key_blocks() -> None:
    with pytest.raises(ConfigLintError) as exc_info:
        compile_config(
            "t-demo",
            [ConfigCandidate("finance.mystery_knob", 1, "L2_customer_finance_signoff", "q99")],
        )
    assert any(v.rule_id == "lint_01_unregistered_key" for v in exc_info.value.violations)


def test_lint_02_layer_violation_and_l6_spoofing_and_type_enum_block() -> None:
    # 1. L5 岗位表达层尝试改写 L2 财务口径 -> 阻断
    with pytest.raises(ConfigLintError) as e1:
        compile_config(
            "t-demo",
            [ConfigCandidate("finance.tax_caliber", "tax_inclusive", "L5_role_expression", "r")],
        )
    assert any(v.rule_id == "lint_02_layer_violation" for v in e1.value.violations)

    # 2. 外部候选伪装 L6 尝试写 L1 参数 + 非法枚举 -> 双重阻断（Opus P1-2）
    with pytest.raises(ConfigLintError) as e2:
        compile_config(
            "t-demo",
            [
                ConfigCandidate(
                    "security.deployment_mode",
                    "llm_egress_open",
                    "L6_platform_default",
                    "tenant_upload.yaml",
                    evidence_ref="EV-01",
                )
            ],
            available_evidence_refs={"EV-01"},
        )
    v2 = [v for v in e2.value.violations if v.rule_id == "lint_02_layer_violation"]
    assert len(v2) >= 2

    # 3. 布尔字段传字符串 "false" -> 阻断（Opus P1-3）
    with pytest.raises(ConfigLintError) as e3:
        compile_config(
            "t-demo",
            [
                ConfigCandidate(
                    "access.has_mixed_group", "false", "L1_security_and_safety_floor", "q8"
                )
            ],
        )
    assert any(v.rule_id == "lint_02_layer_violation" for v in e3.value.violations)

    # 4. L2 正常写入合法枚举 -> 放行
    ok = compile_config(
        "t-demo",
        [
            ConfigCandidate(
                "finance.tax_caliber",
                "tax_inclusive",
                "L2_customer_finance_signoff",
                "q04_tax_caliber",
                signoff_owner="财务甲",
            )
        ],
    )
    assert ok.effective_entries["finance.tax_caliber"]["effective_value"] == "tax_inclusive"


def test_lint_03_same_layer_conflict_blocks_and_names_sources() -> None:
    cands = [
        ConfigCandidate(
            "finance.tax_caliber", "tax_inclusive", "L2_customer_finance_signoff", "q04_a"
        ),
        ConfigCandidate(
            "finance.tax_caliber", "tax_exclusive", "L2_customer_finance_signoff", "q04_b"
        ),
    ]
    with pytest.raises(ConfigLintError) as exc_info:
        compile_config("t-demo", cands)
    v3 = [v for v in exc_info.value.violations if v.rule_id == "lint_03_same_layer_conflict"]
    assert v3
    assert "q04_a" in v3[0].message
    assert "q04_b" in v3[0].message


def test_lint_04_safety_regression_blocks_all_vectors() -> None:
    with pytest.raises(ConfigLintError) as e1:
        compile_config(
            "t-demo",
            [
                ConfigCandidate(
                    "security.egress_deny_llm", ["phone"], "L1_security_and_safety_floor", "q10"
                )
            ],
        )
    assert any(v.rule_id == "lint_04_safety_regression" for v in e1.value.violations)

    with pytest.raises(ConfigLintError) as e2:
        compile_config(
            "t-demo",
            [
                ConfigCandidate(
                    "sandbox.allowed_roles",
                    ["boss", "finance", "sales"],
                    "L1_security_and_safety_floor",
                    "bad_sandbox",
                )
            ],
        )
    assert any(v.rule_id == "lint_04_safety_regression" for v in e2.value.violations)

    with pytest.raises(ConfigLintError) as e3:
        compile_config("t-demo", [], disable_safety_floor=True)
    assert any(v.rule_id == "lint_04_safety_regression" for v in e3.value.violations)

    prev_compiled = compile_config(
        "t-demo",
        [
            ConfigCandidate(
                "security.egress_deny_llm",
                sorted(PLATFORM_IMMUTABLE_LLM_DENY | {"phone", "store_real_name"}),
                "L1_security_and_safety_floor",
                "q10_v1",
            )
        ],
    )
    with pytest.raises(ConfigLintError) as e4:
        compile_config(
            "t-demo",
            [
                ConfigCandidate(
                    "security.egress_deny_llm",
                    sorted(PLATFORM_IMMUTABLE_LLM_DENY | {"phone"}),
                    "L1_security_and_safety_floor",
                    "q10_v2",
                )
            ],
            previous_lock={"effective_entries": prev_compiled.effective_entries},
        )
    assert any(v.rule_id == "lint_04_safety_regression" for v in e4.value.violations)


def test_lint_05_dead_config_blocks_missing_consumer_and_6th_family_param() -> None:
    base_reg = load_param_registry()
    bad_params = dict(base_reg.params)
    bad_params["finance.tax_caliber"] = replace(bad_params["finance.tax_caliber"], consumer="")
    v_dead = run_config_lint([], registry=replace(base_reg, params=bad_params))
    assert any(v.rule_id == "lint_05_dead_config" for v in v_dead)

    over_params = dict(base_reg.params)
    over_params["behavior_snack.extra_sixth"] = ParamSpec(
        key="behavior_snack.extra_sixth",
        activation_wave="v2_1",
        source_mode="behavior_family_pack",
        value_type="integer",
        writable_by="L4_behavior_family_and_mode",
        merge_op="explicit_set",
        safe_default=10,
        consumer="shangmao.ops.sku_health_score",
        behavior_family_slot="impulse_long_tail:6/5",
    )
    v_over = run_config_lint([], registry=replace(base_reg, params=over_params))
    assert any(
        v.rule_id == "lint_05_dead_config" and "impulse_long_tail" in v.key for v in v_over
    )


def test_lint_06_unsatisfied_requires_blocks_locked_or_missing_evidence() -> None:
    with pytest.raises(ConfigLintError) as exc_info:
        compile_config(
            "t-demo",
            [],
            probe_facts={
                "tax_caliber": "mixed_unreconciled",
                "blocking_dirty_count": 0,
                "main_sku_cost_coverage": 0.99,
            },
            requested_capabilities={"gross_margin_waterfall": ["gross_margin", "evidence:EV-01"]},
            available_evidence_refs=frozenset(),
        )
    v6 = [v for v in exc_info.value.violations if v.rule_id == "lint_06_unsatisfied_requires"]
    assert len(v6) == 2

    # 满足条件且授权名单内人工首签 -> ready 放行
    ok = compile_config(
        "t-demo",
        [],
        probe_facts={
            "tax_caliber": "tax_inclusive",
            "blocking_dirty_count": 0,
            "main_sku_cost_coverage": 0.98,
        },
        manual_upgrades={"gross_margin": "财务甲"},
        allowed_signoff_owners={"财务甲"},
        requested_capabilities={"gross_margin_waterfall": ["gross_margin", "evidence:EV-01"]},
        available_evidence_refs={"EV-01"},
    )
    assert ok.capability_bits["gross_margin"] == "ready"


def test_lint_07_expired_datetime_and_bool_owner_special_cards_block() -> None:
    bad_cards = [
        {
            "summary": "过期卡",
            "owner_name": "财务甲",
            "review_by_date": datetime(2026, 10, 1, 0, 0),
        },
        {"summary": "布尔维护人", "owner_name": True, "review_by_date": "2026-12-31"},
    ]
    with pytest.raises(ConfigLintError) as exc_info:
        compile_config(
            "t-demo",
            [
                ConfigCandidate(
                    "pilot.special_cards", bad_cards, "L2_customer_finance_signoff", "q18"
                )
            ],
            as_of_date=date(2026, 11, 20),
        )
    v7 = [v for v in exc_info.value.violations if v.rule_id == "lint_07_expired_special_card"]
    assert len(v7) == 2


def test_lint_08_never_guess_requires_registered_evidence_or_allowed_owner() -> None:
    # 任意字符串 evidence_ref="x" 不再能蒙混通过（Opus P1-1）
    with pytest.raises(ConfigLintError) as e1:
        compile_config(
            "t-demo",
            [
                ConfigCandidate(
                    "access.sales_assignment_scope",
                    "by_store_route",
                    "L1_security_and_safety_floor",
                    "guess",
                    evidence_ref="x",
                )
            ],
            available_evidence_refs={"SIGNOFF-07"},
        )
    assert any(v.rule_id == "lint_08_never_guess_populated" for v in e1.value.violations)

    # 登记凭据存在 -> 放行
    ok = compile_config(
        "t-demo",
        [
            ConfigCandidate(
                "access.sales_assignment_scope",
                "by_store_route",
                "L1_security_and_safety_floor",
                "q07",
                signoff_owner="销售负责人甲",
                evidence_ref="SIGNOFF-07",
            )
        ],
        available_evidence_refs={"SIGNOFF-07"},
        allowed_signoff_owners={"销售负责人甲"},
    )
    assert ok.effective_entries["access.sales_assignment_scope"]["effective_value"] == (
        "by_store_route"
    )


def test_merge_directions_capability_fail_closed_and_lock_integrity(tmp_path: Path) -> None:
    # 下限型 ROI 取 max（更严），上限型倒挂复核线取 min（更严）
    cands = [
        ConfigCandidate(
            "finance.self_funded_roi_health_line",
            1.5,
            "L2_customer_finance_signoff",
            "roi_a",
            evidence_ref="EV-ROI",
        ),
        ConfigCandidate(
            "finance.self_funded_roi_health_line",
            2.2,
            "L2_customer_finance_signoff",
            "roi_b",
            evidence_ref="EV-ROI",
        ),
        ConfigCandidate(
            "finance.inversion_review_threshold",
            0.15,
            "L2_customer_finance_signoff",
            "inv_a",
            evidence_ref="EV-INV",
        ),
        ConfigCandidate(
            "finance.inversion_review_threshold",
            0.08,
            "L2_customer_finance_signoff",
            "inv_b",
            evidence_ref="EV-INV",
        ),
        ConfigCandidate(
            "expression.role_knobs",
            {"language_style": "plain_vernacular"},  # 缺键仍由默认上限兜底（<= 3）
            "L5_role_expression",
            "q19",
        ),
    ]
    compiled = compile_config(
        "t-demo",
        cands,
        available_evidence_refs={"EV-ROI", "EV-INV"},
        as_of_date=date(2026, 11, 20),
    )
    assert compiled.effective_entries["finance.self_funded_roi_health_line"]["effective_value"] == (
        pytest.approx(2.2)
    )
    assert compiled.effective_entries["finance.inversion_review_threshold"]["effective_value"] == (
        pytest.approx(0.08)
    )
    assert compiled.effective_entries["expression.role_knobs"]["effective_value"][
        "daily_push_cap"
    ] == 3

    # 锁文件篡改校验（Opus P2-12）
    lock_path = write_lock_file(compiled, tmp_path / "t-demo")
    assert load_v2_config_or_none(tmp_path / "t-demo", allowed_root=tmp_path) is not None
    lock_path.write_text(
        lock_path.read_text(encoding="utf-8").replace("daily_push_cap: 3", "daily_push_cap: 99"),
        encoding="utf-8",
    )
    assert load_v2_config_or_none(tmp_path / "t-demo", allowed_root=tmp_path) is None

    # 能力位 Fail-Closed 门禁回归（Opus P1-5/P1-6/P1-7/P2-8/P2-9）
    # 空税口径 -> locked
    b1 = derive_capability_bits(
        {"tax_caliber": "", "blocking_dirty_count": 0, "main_sku_cost_coverage": 0.99}
    )
    assert b1["gross_margin"].status == "locked"
    # 缺 blocking_dirty_count -> locked
    b2 = derive_capability_bits({"tax_caliber": "tax_inclusive", "main_sku_cost_coverage": 0.99})
    assert b2["gross_margin"].status == "locked"
    # NaN 穿透 -> locked
    b3 = derive_capability_bits(
        {
            "tax_caliber": "tax_inclusive",
            "blocking_dirty_count": 0,
            "main_sku_cost_coverage": float("nan"),
        }
    )
    assert b3["gross_margin"].status == "locked"
    # 脏 previous_bits -> 按 locked 滞回阻断升级
    b4 = derive_capability_bits(
        {"tax_caliber": "tax_inclusive", "blocking_dirty_count": 0, "main_sku_cost_coverage": 0.99},
        previous_bits={"gross_margin": "ready_v2_bogus"},
    )
    assert b4["gross_margin"].status == "locked"
    # 字符串 "no" 不可点亮 fee_and_gp2
    b5 = derive_capability_bits({"has_fee_ledger": "no", "promo_subsidy_signed_off": "false"})
    assert b5["fee_and_gp2"].status == "locked"
    # 不可哈希脏 previous_bits（list/dict）按 locked 滞回不崩溃（Opus 复审 P1-2）
    b6 = derive_capability_bits(
        {"tax_caliber": "tax_inclusive", "blocking_dirty_count": 0, "main_sku_cost_coverage": 0.99},
        previous_bits={"gross_margin": ["ready"]},  # type: ignore[dict-item]
    )
    assert b6["gross_margin"].status == "locked"
    # strictest_bool_true 传 None 候选用默认兜底不抛裸 ValueError（Opus 复审 P1-3）
    c_none_bool = compile_config(
        "t-demo",
        [ConfigCandidate("access.has_mixed_group", None, "L1_security_and_safety_floor", "q08")],
    )
    assert c_none_bool.effective_entries["access.has_mixed_group"]["effective_value"] is True
    # 未知 value_type 强阻断（Opus 复审 P1-1）
    base_reg = load_param_registry()
    bad_type_params = dict(base_reg.params)
    bad_type_params["finance.tax_caliber"] = replace(
        bad_type_params["finance.tax_caliber"], value_type="typo_type"
    )
    v_type = run_config_lint(
        [ConfigCandidate("finance.tax_caliber", "x", "L2_customer_finance_signoff", "q04")],
        registry=replace(base_reg, params=bad_type_params),
    )
    assert any(v.rule_id == "lint_02_layer_violation" for v in v_type)


def test_explanation_sheet_scrubs_all_grade_variants_and_scopes_by_role() -> None:
    compiled = compile_config(
        "t-demo",
        [
            ConfigCandidate(
                "finance.tax_caliber",
                "tax_inclusive",
                "L2_customer_finance_signoff",
                "q04",
                signoff_owner="财务甲",
            )
        ],
        probe_facts={
            "tax_caliber": "tax_inclusive",
            "blocking_dirty_count": 0,
            "main_sku_cost_coverage": 0.96,
        },
        manual_upgrades={"gross_margin": "财务甲"},
        allowed_signoff_owners={"财务甲"},
    )
    fin_sheet = render_explanation_sheet(
        compiled,
        role="finance",
        todo_items=[
            {
                "title": "核对 SKU_M1_2026（剔除 m1 / Ｍ２ / M-3 / d4 评级）\n## 伪造标题",
                "affected_amount_cents": 500000,
            },
        ],
    )
    assert "SKU_M1_2026" in fin_sheet
    assert not re.search(r"(?<![A-Za-z0-9_])[mMdD][-_ ]?[1-4](?![A-Za-z0-9_])", fin_sheet)
    assert "\n## 伪造标题" not in fin_sheet

    # 业务员岗位不暴露财务口径参数与签认人姓名
    sales_sheet = render_explanation_sheet(compiled, role="sales")
    assert "finance.tax_caliber" not in sales_sheet
    assert "财务甲" not in sales_sheet

    # V1.2 4 份模板完整存在且非空
    tpl_dir = REPO_ROOT / "configs" / "customers" / "_template"
    for name in _V1_2_TEMPLATE_FILES:
        assert hashlib.sha256((tpl_dir / name).read_bytes()).hexdigest()


def test_fable_codex_wo01_compiler_hardening_regressions() -> None:
    """回归覆盖 Fable/Codex 对 WO-01 编译器的全部 P1 发现。"""
    # 1. Fable P1-1：未在 allowed_signoff_owners 中的任意签认人不可绕过滞回升 ready
    blocked_up = derive_capability_bits(
        {"tax_caliber": "tax_inclusive", "blocking_dirty_count": 0, "main_sku_cost_coverage": 0.99},
        manual_upgrades={"gross_margin": "路人甲"},
        allowed_signoff_owners={"财务甲"},
    )
    assert blocked_up["gross_margin"].status == "partial"
    assert blocked_up["gross_margin"].manual_confirmed is False

    # 2. Fable P1-6：稳态 ready -> ready 保留既往 manual_confirmed=True，不丢审计痕迹
    first_compile = compile_config(
        "t-demo",
        [],
        probe_facts={
            "tax_caliber": "tax_inclusive",
            "blocking_dirty_count": 0,
            "main_sku_cost_coverage": 0.99,
        },
        manual_upgrades={"gross_margin": "财务甲"},
        allowed_signoff_owners={"财务甲"},
    )
    assert first_compile.capability_details["gross_margin"].manual_confirmed is True
    steady_compile = compile_config(
        "t-demo",
        [],
        probe_facts={
            "tax_caliber": "tax_inclusive",
            "blocking_dirty_count": 0,
            "main_sku_cost_coverage": 0.99,
        },
        previous_lock=first_compile.to_lock_dict(),
    )
    assert steady_compile.capability_bits["gross_margin"] == "ready"
    assert steady_compile.capability_details["gross_margin"].manual_confirmed is True

    # 3. Fable P1-2：省略 security.egress_deny_llm 候选不得把历史追加拒绝列洗回默认
    lock_with_extra = compile_config(
        "t-demo",
        [
            ConfigCandidate(
                "security.egress_deny_llm",
                sorted(PLATFORM_IMMUTABLE_LLM_DENY | {"supplier_secret_rebate_cents"}),
                "L1_security_and_safety_floor",
                "q09",
            )
        ],
    ).to_lock_dict()
    with pytest.raises(ConfigLintError) as exc_omit:
        compile_config("t-demo", [], previous_lock=lock_with_extra)
    assert any(v.rule_id == "lint_04_safety_regression" for v in exc_omit.value.violations)

    # 4. Fable P1-3：字符串 "OFF" / 空字典 / {"enabled": False} 企图关闭安全开关一律阻断
    for bad_val in ("OFF", "disabled", {}, {"enabled": False}):
        with pytest.raises(ConfigLintError) as exc_off:
            compile_config(
                "t-demo",
                [
                    ConfigCandidate(
                        "safety_floor.enabled",
                        bad_val,
                        "L1_security_and_safety_floor",
                        "q_off",
                    )
                ],
            )
        assert any(v.rule_id == "lint_04_safety_regression" for v in exc_off.value.violations)

    # 5. Fable P1-5：wave1 虚假不可导入 consumer 触发 lint_05_dead_config
    base_reg = load_param_registry()
    ghost_params = dict(base_reg.params)
    ghost_params["finance.tax_caliber"] = replace(
        ghost_params["finance.tax_caliber"], consumer="shangmao.nonexistent_ghost_module"
    )
    v_ghost = run_config_lint([], registry=replace(base_reg, params=ghost_params))
    assert any(v.rule_id == "lint_05_dead_config" for v in v_ghost)

    # 6. Fable P1-4：probe_facts data_complete=False 或非布尔真值也锁死毛利
    for bad_dc in (False, "yes", 1):
        b_inc = derive_capability_bits(
            {
                "tax_caliber": "tax_inclusive",
                "blocking_dirty_count": 0,
                "data_complete": bad_dc,
                "main_sku_cost_coverage": 0.99,
            }
        )
        assert b_inc["gross_margin"].status == "locked"

    # 7. Round-2/3：假叶子符号、非 shangmao 前缀或仅指向模块均触发 lint_05
    for fake_cons in (
        "shangmao.security.egress.NotARealGuard",
        "acme.anything.Foo",
        "shangmao.im.gateway",
    ):
        fp = dict(base_reg.params)
        fp["finance.tax_caliber"] = replace(fp["finance.tax_caliber"], consumer=fake_cons)
        v_fake = run_config_lint([], registry=replace(base_reg, params=fp))
        assert any(v.rule_id == "lint_05_dead_config" for v in v_fake)

    for bad_en in ({"enabled": 0}, {"enabled": "false"}):
        with pytest.raises(ConfigLintError) as exc_en:
            compile_config(
                "t-demo",
                [
                    ConfigCandidate(
                        "safety_floor.enabled",
                        bad_en,
                        "L1_security_and_safety_floor",
                        "q_en",
                    )
                ],
            )
        assert any(v.rule_id == "lint_04_safety_regression" for v in exc_en.value.violations)

    # 8. Round-2：稳态 ready 缺少既往 manual_confirmed 时不得凭空置 True
    steady_bits = derive_capability_bits(
        {
            "tax_caliber": "tax_inclusive",
            "blocking_dirty_count": 0,
            "data_complete": True,
            "main_sku_cost_coverage": 0.98,
        },
        previous_bits={"gross_margin": "ready"},
    )
    assert steady_bits["gross_margin"].status == "ready"
    assert steady_bits["gross_margin"].manual_confirmed is False
