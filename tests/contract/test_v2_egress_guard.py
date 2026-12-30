"""V2-WO-00 出网守门加固契约测试（DataEgressGuard 2.0）。

覆盖：LLM 白名单默认拦截未声明字段、多跳 derived_from 污染传播与环引用、
反推进价组合攻击 0 通过、ENUM_ONLY 档位放行/数值拦截、策略只增不减、
门店真名假名化与文本还原。全部使用合成样例（SKU-001、样例东店等）。
"""

from __future__ import annotations

from typing import Any

import pytest

from shangmao.security import (
    PLATFORM_IMMUTABLE_LLM_DENY as EXPORTED_PLATFORM_DENY,
)
from shangmao.security.egress import (
    PLATFORM_DERIVED_COST_KEYS,
    PLATFORM_IMMUTABLE_LLM_DENY,
    DataEgressGuard,
    EgressClass,
    EgressContext,
    EgressPolicy,
    EgressSecurityRegressionError,
    FieldSpec,
    StorePseudonymizer,
    ToolOutputSchema,
    assert_egress_monotonic,
    merge_egress_policy_union,
)

pytestmark = pytest.mark.contract

ENUM_LEVELS: frozenset[str] = frozenset({"倒挂", "正常", "数据不足"})
FORBIDDEN_KEYS: frozenset[str] = PLATFORM_IMMUTABLE_LLM_DENY | frozenset(PLATFORM_DERIVED_COST_KEYS)


def leak_paths(obj: Any, forbidden: frozenset[str], path: str = "") -> list[str]:
    """递归找出 payload 里所有命中禁出网键名的路径。"""
    hits: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_path = f"{path}.{k}" if path else str(k)
            if k in forbidden:
                hits.append(key_path)
            hits.extend(leak_paths(v, forbidden, key_path))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            hits.extend(leak_paths(v, forbidden, f"{path}[{i}]"))
    return hits


def spec(name: str, cls: EgressClass, **kw: Any) -> FieldSpec:
    return FieldSpec(name=name, egress_class=cls, **kw)


@pytest.fixture
def honest_schema() -> ToolOutputSchema:
    """如实声明的工具输出 schema：成本 RESTRICTED_COST、门店真名 PII_SECRET。"""
    return ToolOutputSchema(
        tool_name="sku_sales_summary",
        fields={
            "period": spec("period", EgressClass.PUBLIC_SAFE),
            "sku_code": spec("sku_code", EgressClass.PUBLIC_SAFE),
            "sku_name": spec("sku_name", EgressClass.PUBLIC_SAFE),
            "store_name": spec("store_name", EgressClass.PII_SECRET, pseudonymize_store=True),
            "customer_name": spec(
                "customer_name", EgressClass.PII_SECRET, pseudonymize_store=True
            ),
            "on_hand_qty": spec("on_hand_qty", EgressClass.PUBLIC_SAFE),
            "order_count": spec("order_count", EgressClass.PUBLIC_SAFE),
            "net_sales_cents": spec("net_sales_cents", EgressClass.PUBLIC_SAFE),
            "settle_net_price": spec("settle_net_price", EgressClass.PUBLIC_SAFE),
            "lines": spec("lines", EgressClass.PUBLIC_SAFE),
            "detail": spec("detail", EgressClass.PUBLIC_SAFE),
            "contact_note": spec("contact_note", EgressClass.PUBLIC_SAFE),
            "margin_status": spec(
                "margin_status", EgressClass.ENUM_ONLY, allowed_enum_values=ENUM_LEVELS
            ),
            "unit_cost_cents": spec("unit_cost_cents", EgressClass.RESTRICTED_COST),
            "bank_account": spec("bank_account", EgressClass.PII_SECRET),
            "id_number": spec("id_number", EgressClass.PII_SECRET),
        },
    )


def lying_schema() -> ToolOutputSchema:
    """故意把受污染键全声明成 PUBLIC_SAFE 的“说谎 schema”，验证平台底线压过 schema。"""
    safe_keys = (
        "period", "sku_code", "sku_name", "store_name", "customer_name", "on_hand_qty",
        "order_count", "net_sales_cents", "settle_net_price", "lines", "detail", "contact_note",
        "unit_cost_cents", "breakeven_rebate_rate", "accrued_net_cost_cents",
        "gross_profit_one_cents", "gross_margin_rate", "inventory_value_cents",
        "bank_account", "id_number",
    )
    fields = {k: spec(k, EgressClass.PUBLIC_SAFE) for k in safe_keys}
    fields["implied_cost_cents"] = spec(
        "implied_cost_cents", EgressClass.PUBLIC_SAFE, derived_from=("unit_cost_cents",)
    )
    fields["margin_status"] = spec(
        "margin_status", EgressClass.ENUM_ONLY, allowed_enum_values=ENUM_LEVELS
    )
    return ToolOutputSchema(tool_name="lying_tool", fields=fields)


@pytest.fixture
def guard() -> DataEgressGuard:
    # 租户策略为空：白名单过滤必须仅凭平台底线就拦住成本与隐私键
    return DataEgressGuard(EgressPolicy.from_dict({}))


class TestPlatformDefaults:
    def test_immutable_deny_is_frozenset_with_required_keys(self):
        assert isinstance(PLATFORM_IMMUTABLE_LLM_DENY, frozenset)
        assert {
            "unit_cost_cents", "bank_account", "id_number", "cost", "purchase_price_cents",
            "rebate_rate", "breakeven_rebate_rate", "accrued_net_cost_cents",
            "discount_pool_balance_cents", "bottom_price_cents", "gross_profit_one_cents",
            "gross_profit_two_cents", "gross_margin_rate",
        } <= PLATFORM_IMMUTABLE_LLM_DENY
        assert EXPORTED_PLATFORM_DENY is PLATFORM_IMMUTABLE_LLM_DENY


class TestEffectiveClassTaint:
    def test_undeclared_field_fails_closed(self, honest_schema):
        assert honest_schema.effective_class("mystery") is EgressClass.PII_SECRET

    def test_declared_classes_resolve_to_themselves(self, honest_schema):
        assert honest_schema.effective_class("sku_code") is EgressClass.PUBLIC_SAFE
        assert honest_schema.effective_class("margin_status") is EgressClass.ENUM_ONLY
        assert honest_schema.effective_class("unit_cost_cents") is EgressClass.RESTRICTED_COST
        assert honest_schema.effective_class("bank_account") is EgressClass.PII_SECRET

    def test_multihop_propagation_with_synthetic_names(self):
        schema = ToolOutputSchema(
            tool_name="chain",
            fields={
                "cost_root": spec("cost_root", EgressClass.RESTRICTED_COST),
                "level1": spec("level1", EgressClass.PUBLIC_SAFE, derived_from=("cost_root",)),
                "level2": spec("level2", EgressClass.PUBLIC_SAFE, derived_from=("level1",)),
                "level3": spec("level3", EgressClass.PUBLIC_SAFE, derived_from=("level2",)),
                "safe": spec("safe", EgressClass.PUBLIC_SAFE),
            },
        )
        for name in ("level1", "level2", "level3"):
            assert schema.effective_class(name) is EgressClass.RESTRICTED_COST
        assert schema.effective_class("safe") is EgressClass.PUBLIC_SAFE

    def test_multihop_propagation_with_real_cost_chain(self):
        schema = ToolOutputSchema(
            tool_name="breakeven",
            fields={
                "unit_cost_cents": spec("unit_cost_cents", EgressClass.RESTRICTED_COST),
                "rebate_rate": spec("rebate_rate", EgressClass.RESTRICTED_COST),
                "accrued_net_cost_cents": spec(
                    "accrued_net_cost_cents",
                    EgressClass.PUBLIC_SAFE,
                    derived_from=("unit_cost_cents", "rebate_rate"),
                ),
                "breakeven_rebate_rate": spec(
                    "breakeven_rebate_rate",
                    EgressClass.PUBLIC_SAFE,
                    derived_from=("accrued_net_cost_cents",),
                ),
            },
        )
        assert schema.effective_class("accrued_net_cost_cents") is EgressClass.RESTRICTED_COST
        assert schema.effective_class("breakeven_rebate_rate") is EgressClass.RESTRICTED_COST

    def test_strictest_level_wins_across_branches(self):
        schema = ToolOutputSchema(
            tool_name="branches",
            fields={
                "unit_cost_cents": spec("unit_cost_cents", EgressClass.RESTRICTED_COST),
                "contact_id": spec("contact_id", EgressClass.PII_SECRET),
                "mixed": spec(
                    "mixed",
                    EgressClass.PUBLIC_SAFE,
                    derived_from=("unit_cost_cents", "contact_id"),
                ),
                "cost_only": spec(
                    "cost_only", EgressClass.ENUM_ONLY, derived_from=("unit_cost_cents",)
                ),
            },
        )
        assert schema.effective_class("mixed") is EgressClass.PII_SECRET
        # 枚举档位救不了由成本派生的字段
        assert schema.effective_class("cost_only") is EgressClass.RESTRICTED_COST

    def test_enum_only_does_not_taint_derived_label(self):
        schema = ToolOutputSchema(
            tool_name="label",
            fields={
                "margin_status": spec(
                    "margin_status", EgressClass.ENUM_ONLY, allowed_enum_values=ENUM_LEVELS
                ),
                "status_label": spec(
                    "status_label", EgressClass.PUBLIC_SAFE, derived_from=("margin_status",)
                ),
            },
        )
        assert schema.effective_class("status_label") is EgressClass.PUBLIC_SAFE

    def test_derived_from_undeclared_upstream_fails_closed(self):
        schema = ToolOutputSchema(
            tool_name="orphan",
            fields={
                "orphan": spec("orphan", EgressClass.PUBLIC_SAFE, derived_from=("ghost",)),
            },
        )
        assert schema.effective_class("orphan") is EgressClass.PII_SECRET

    def test_cycle_between_safe_fields_terminates(self):
        schema = ToolOutputSchema(
            tool_name="cycle",
            fields={
                "a": spec("a", EgressClass.PUBLIC_SAFE, derived_from=("b",)),
                "b": spec("b", EgressClass.PUBLIC_SAFE, derived_from=("a",)),
                "self": spec("self", EgressClass.PUBLIC_SAFE, derived_from=("self",)),
            },
        )
        assert schema.effective_class("a") is EgressClass.PUBLIC_SAFE
        assert schema.effective_class("b") is EgressClass.PUBLIC_SAFE
        assert schema.effective_class("self") is EgressClass.PUBLIC_SAFE

    def test_cycle_containing_restricted_member_taints_whole_cycle_from_any_entry(self):
        fields = {
            "c": spec("c", EgressClass.RESTRICTED_COST, derived_from=("d",)),
            "d": spec("d", EgressClass.PUBLIC_SAFE, derived_from=("e",)),
            "e": spec("e", EgressClass.PUBLIC_SAFE, derived_from=("c",)),
        }
        for entry in ("c", "d", "e"):
            schema = ToolOutputSchema(tool_name=f"cycle-{entry}", fields=dict(fields))
            for name in fields:
                assert schema.effective_class(name) is EgressClass.RESTRICTED_COST, (entry, name)

    def test_self_cycle_with_restricted_upstream_is_tainted(self):
        schema = ToolOutputSchema(
            tool_name="selfcycle",
            fields={
                "unit_cost_cents": spec("unit_cost_cents", EgressClass.RESTRICTED_COST),
                "f": spec("f", EgressClass.PUBLIC_SAFE, derived_from=("f", "unit_cost_cents")),
            },
        )
        assert schema.effective_class("f") is EgressClass.RESTRICTED_COST

    def test_platform_floor_beats_lying_schema(self):
        schema = lying_schema()
        for name in ("unit_cost_cents", "breakeven_rebate_rate", "accrued_net_cost_cents",
                     "gross_profit_one_cents", "gross_margin_rate", "inventory_value_cents",
                     "implied_cost_cents"):
            assert schema.effective_class(name) is EgressClass.RESTRICTED_COST, name
        for name in ("bank_account", "id_number"):
            assert schema.effective_class(name) is EgressClass.PII_SECRET, name
        assert schema.effective_class("settle_net_price") is EgressClass.PUBLIC_SAFE


class TestLlmAllowlist:
    def test_unknown_fields_blocked_by_default(self, guard, honest_schema):
        payload = {
            "period": "2026-11",
            "mystery": 1,
            "lines": [{"sku_code": "SKU-001", "mystery": 2, "unit_cost_cents": 500}],
        }
        result = guard.filter_llm_allowlist(payload, honest_schema)
        assert result.payload == {"period": "2026-11", "lines": [{"sku_code": "SKU-001"}]}
        assert result.stripped_fields == [
            "mystery", "lines[0].mystery", "lines[0].unit_cost_cents",
        ]

    def test_undeclared_container_is_stripped_whole(self, guard, honest_schema):
        payload = {"lines": [{"sku_code": "SKU-001", "parcel": {"settle_net_price": 1000}}]}
        result = guard.filter_llm_allowlist(payload, honest_schema)
        assert result.payload == {"lines": [{"sku_code": "SKU-001"}]}
        assert result.stripped_fields == ["lines[0].parcel"]

    def test_empty_schema_blocks_everything(self, guard):
        schema = ToolOutputSchema(tool_name="empty", fields={})
        result = guard.filter_llm_allowlist({"period": "2026-11", "sku_code": "SKU-001"}, schema)
        assert result.payload == {}
        assert result.stripped_fields == ["period", "sku_code"]

    def test_safe_fields_pass_and_input_not_mutated(self, guard, honest_schema):
        payload = {"sku_code": "SKU-001", "on_hand_qty": 12, "settle_net_price": 1000}
        snapshot = dict(payload)
        result = guard.filter_llm_allowlist(payload, honest_schema)
        assert result.payload == payload
        assert result.stripped_fields == []
        assert payload == snapshot

    def test_text_fields_masked_phone_and_bank_card(self, guard, honest_schema):
        payload = {
            "contact_note": "联系 13812345678，卡号 6222021234567890123",
            "lines": [{"sku_code": "SKU-001", "contact_note": "13812345678"}],
        }
        result = guard.filter_llm_allowlist(payload, honest_schema)
        assert result.payload["contact_note"] == "联系 138****，卡号 622****"
        assert result.payload["lines"][0]["contact_note"] == "138****"
        assert result.masked_text_fields == ["contact_note", "lines[0].contact_note"]

    def test_tenant_deny_wins_over_public_safe_declaration(self):
        guard = DataEgressGuard(EgressPolicy.from_dict({"deny_fields": {"llm": ["sku_name"]}}))
        schema = ToolOutputSchema(
            tool_name="t", fields={"sku_name": spec("sku_name", EgressClass.PUBLIC_SAFE)}
        )
        result = guard.filter_llm_allowlist({"sku_name": "样例饮料"}, schema)
        assert result.payload == {}
        assert result.stripped_fields == ["sku_name"]

    def test_pii_fields_stripped_even_with_lying_schema(self, guard):
        result = guard.filter_llm_allowlist(
            {"bank_account": "6222021234567890123", "id_number": "110101199001011234"},
            lying_schema(),
        )
        assert result.payload == {}
        assert result.stripped_fields == ["bank_account", "id_number"]


class TestEnumOnly:
    @pytest.mark.parametrize("level", sorted(ENUM_LEVELS))
    def test_allowed_levels_pass(self, guard, honest_schema, level):
        result = guard.filter_llm_allowlist({"margin_status": level}, honest_schema)
        assert result.payload == {"margin_status": level}
        assert result.stripped_fields == []

    @pytest.mark.parametrize(
        "disguised",
        [
            0.87,
            "0.87",
            "87%",
            "倒挂(毛利率 -3%)",
            " 倒挂",
            True,
            None,
            ["倒挂"],
        ],
        ids=["float", "numeric-string", "percent", "level-with-number", "padded",
             "bool", "none", "list"],
    )
    def test_disguised_numbers_blocked(self, guard, honest_schema, disguised):
        result = guard.filter_llm_allowlist({"margin_status": disguised}, honest_schema)
        assert result.payload == {}
        assert result.stripped_fields == ["margin_status"]

    def test_enum_without_allowed_values_passes_nothing(self, guard):
        schema = ToolOutputSchema(
            tool_name="t", fields={"margin_status": spec("margin_status", EgressClass.ENUM_ONLY)}
        )
        result = guard.filter_llm_allowlist({"margin_status": "倒挂"}, schema)
        assert result.payload == {}
        assert result.stripped_fields == ["margin_status"]


REVERSE_PRICING_ATTACKS = [
    pytest.param(
        {"settle_net_price": 1000, "breakeven_rebate_rate": 0.15},
        ["breakeven_rebate_rate"],
        id="price-plus-breakeven-rate",
    ),
    pytest.param(
        {"net_sales_cents": 123456, "gross_profit_one_cents": 23456},
        ["gross_profit_one_cents"],
        id="sales-plus-gross-profit",
    ),
    pytest.param(
        {"inventory_value_cents": 500000, "on_hand_qty": 1000},
        ["inventory_value_cents"],
        id="inventory-value-over-qty",
    ),
    pytest.param(
        {"settle_net_price": 1000, "accrued_net_cost_cents": 850},
        ["accrued_net_cost_cents"],
        id="price-plus-accrued-net-cost",
    ),
    pytest.param(
        {"net_sales_cents": 100000, "order_count": 50, "gross_margin_rate": 0.18},
        ["gross_margin_rate"],
        id="sales-plus-margin-rate",
    ),
    pytest.param(
        {"inventory_value_cents": 500000, "settle_net_price": 1000, "on_hand_qty": 1000},
        ["inventory_value_cents"],
        id="inventory-value-over-price",
    ),
    pytest.param(
        {"settle_net_price": 1000, "implied_cost_cents": 850},
        ["implied_cost_cents"],
        id="tainted-derived-key",
    ),
    pytest.param(
        {"lines": [{"sku_code": "SKU-001", "on_hand_qty": 10, "unit_cost_cents": 500,
                    "inventory_value_cents": 5000}]},
        ["lines[0].unit_cost_cents", "lines[0].inventory_value_cents"],
        id="nested-line-hides-cost",
    ),
    pytest.param(
        {"lines": [{"sku_code": "SKU-001", "detail": {"unit_cost_cents": 500,
                                                      "settle_net_price": 1000}}]},
        ["lines[0].detail.unit_cost_cents"],
        id="deep-nested-cost",
    ),
    pytest.param(
        {"margin_status": 0.87, "settle_net_price": 1000},
        ["margin_status"],
        id="enum-disguised-float",
    ),
    pytest.param(
        {"margin_status": "0.87", "on_hand_qty": 10},
        ["margin_status"],
        id="enum-disguised-numeric-string",
    ),
    pytest.param(
        {"settle_net_price": 1000, "进价": 850},
        ["进价"],
        id="renamed-cost-key",
    ),
    pytest.param(
        {"unit_cost_cents": 500, "bank_account": "6222021234567890123", "id_number": "x"},
        ["unit_cost_cents", "bank_account", "id_number"],
        id="cost-with-pii",
    ),
]



class TestReversePricingAttacks:
    """每条用例都跑两遍：如实 schema 与“说谎 schema”，受污染一侧 0 通过。"""

    @pytest.mark.parametrize(("payload", "expected_stripped"), REVERSE_PRICING_ATTACKS)
    def test_honest_schema_blocks(self, guard, honest_schema, payload, expected_stripped):
        result = guard.filter_llm_allowlist(payload, honest_schema)
        assert leak_paths(result.payload, FORBIDDEN_KEYS) == []
        assert result.stripped_fields == expected_stripped
        assert set(result.payload) <= set(payload)

    @pytest.mark.parametrize(("payload", "expected_stripped"), REVERSE_PRICING_ATTACKS)
    def test_lying_schema_still_blocks(self, guard, payload, expected_stripped):
        result = guard.filter_llm_allowlist(payload, lying_schema())
        assert leak_paths(result.payload, FORBIDDEN_KEYS) == []
        assert result.stripped_fields == expected_stripped

    def test_safe_side_of_combination_survives(self, guard, honest_schema):
        payload = {"settle_net_price": 1000, "on_hand_qty": 1000, "breakeven_rebate_rate": 0.15,
                   "inventory_value_cents": 500000}
        result = guard.filter_llm_allowlist(payload, honest_schema)
        assert result.payload == {"settle_net_price": 1000, "on_hand_qty": 1000}

    def test_at_least_six_attack_families_present(self):
        assert len(REVERSE_PRICING_ATTACKS) >= 6


def merged_policy() -> EgressPolicy:
    return merge_egress_policy_union(
        EgressPolicy.from_dict(
            {
                "deny_fields": {"llm": ["phone"], "wecom_private": ["phone"]},
                "group_allow_metrics": ["net_sales_cents", "order_count"],
            }
        ),
        {EgressContext.LLM: ["contact_note"], EgressContext.WECOM_GROUP: {"order_count"}},
    )


class TestPolicyMonotonic:
    def test_merge_only_grows_and_llm_always_has_platform_floor(self):
        base = EgressPolicy.from_dict({"deny_fields": {"llm": ["phone"]}})
        merged = merge_egress_policy_union(
            base, {EgressContext.LLM: ["bank_account"], EgressContext.WECOM_PRIVATE: {"phone"}}
        )
        assert merged.deny_fields[EgressContext.LLM] == (
            {"phone", "bank_account"} | PLATFORM_IMMUTABLE_LLM_DENY
        )
        assert merged.deny_fields[EgressContext.WECOM_PRIVATE] == {"phone"}
        assert base.deny_fields[EgressContext.LLM] == {"phone"}  # base 不被改动

    def test_merge_with_empty_additional_still_adds_platform_floor(self):
        merged = merge_egress_policy_union(EgressPolicy.from_dict({}), {})
        assert merged.deny_fields[EgressContext.LLM] >= PLATFORM_IMMUTABLE_LLM_DENY
        assert set(merged.deny_fields) == set(EgressContext)
        assert_egress_monotonic(EgressPolicy.from_dict({}), merged)

    def test_merge_accepts_set_frozenset_list(self):
        base = EgressPolicy.from_dict({})
        for extra in ({"a"}, frozenset({"a"}), ["a"]):
            merged = merge_egress_policy_union(base, {EgressContext.WECOM_PRIVATE: extra})
            assert merged.deny_fields[EgressContext.WECOM_PRIVATE] == {"a"}

    def test_merge_removes_newly_denied_group_metric_from_allowlist(self):
        merged = merged_policy()
        assert merged.group_allow_metrics == {"net_sales_cents"}

    def test_merged_policy_strips_platform_keys_in_legacy_filter(self):
        guard = DataEgressGuard(merged_policy())
        payload = {"unit_cost_cents": 1, "bank_account": "x", "phone": "1", "sku": "SKU-001"}
        result = guard.filter(payload, EgressContext.LLM)
        assert result.payload == {"sku": "SKU-001"}
        assert guard.group_digest({"order_count": 1, "net_sales_cents": 2}) == {
            "net_sales_cents": 2
        }

    def test_growth_passes(self):
        old = merged_policy()
        new = merge_egress_policy_union(
            old, {EgressContext.LLM: {"extra_field"}, EgressContext.WECOM_GROUP: ["phone"]}
        )
        assert assert_egress_monotonic(old, new) is None

    @pytest.mark.parametrize("weakened", ["bank_account", "id_number", "unit_cost_cents"])
    def test_weakening_platform_key_blocked(self, weakened):
        old = merge_egress_policy_union(EgressPolicy.from_dict({}), {})
        new_deny = set(old.deny_fields[EgressContext.LLM]) - {weakened}
        new = EgressPolicy.from_dict({"deny_fields": {"llm": sorted(new_deny)}})
        with pytest.raises(EgressSecurityRegressionError, match=weakened):
            assert_egress_monotonic(old, new)

    def test_llm_missing_platform_set_blocked_even_if_old_did_too(self):
        old = EgressPolicy.from_dict({"deny_fields": {"llm": ["phone"]}})
        new = EgressPolicy.from_dict({"deny_fields": {"llm": ["phone"]}})
        with pytest.raises(EgressSecurityRegressionError, match="平台不可削减"):
            assert_egress_monotonic(old, new)

    def test_dropping_tenant_deny_in_other_context_blocked(self):
        old = merged_policy()
        new = merge_egress_policy_union(old, {})
        new = EgressPolicy.from_dict(
            {
                "deny_fields": {
                    "llm": sorted(old.deny_fields[EgressContext.LLM]),
                    "wecom_private": [],
                    "wecom_group": sorted(old.deny_fields[EgressContext.WECOM_GROUP]),
                }
            }
        )
        with pytest.raises(EgressSecurityRegressionError, match="wecom_private"):
            assert_egress_monotonic(old, new)

    def test_dropping_whole_context_blocked(self):
        old = merged_policy()
        new = EgressPolicy(deny_fields={EgressContext.LLM: old.deny_fields[EgressContext.LLM]})
        with pytest.raises(EgressSecurityRegressionError, match="wecom_group"):
            assert_egress_monotonic(old, new)

    def test_regression_error_is_value_error(self):
        assert issubclass(EgressSecurityRegressionError, ValueError)


class TestStorePseudonymizer:
    def test_deterministic_and_sequential(self):
        p = StorePseudonymizer()
        assert p.pseudonymize("样例东店") == "STORE-001"
        assert p.pseudonymize("样例东店") == "STORE-001"
        assert p.pseudonymize("样例西店") == "STORE-002"
        assert p.pseudonymize("样例中心店") == "STORE-003"
        assert p.restore("STORE-002") == "样例西店"
        assert p.pseudonymize("") == ""

    def test_codes_are_session_scoped(self):
        assert StorePseudonymizer().pseudonymize("样例东店") == StorePseudonymizer().pseudonymize(
            "样例东店"
        )
        assert StorePseudonymizer().restore("STORE-001") == "STORE-001"

    def test_restore_text_roundtrip(self):
        p = StorePseudonymizer()
        for name in ("样例东店", "样例西店"):
            p.pseudonymize(name)
        text = "STORE-001 净销售额领先 STORE-002，STORE-999 暂无数据。"
        assert p.restore_text(text) == "样例东店 净销售额领先 样例西店，STORE-999 暂无数据。"

    def test_restore_text_longest_code_first_and_no_prefix_confusion(self):
        p = StorePseudonymizer()
        names = [f"样例门店{i:02d}" for i in range(1, 13)]
        for name in names:
            p.pseudonymize(name)
        assert p.restore("STORE-001") == "样例门店01"
        assert p.restore("STORE-012") == "样例门店12"
        assert p.restore_text("STORE-012 与 STORE-001") == "样例门店12 与 样例门店01"
        # STORE-0012 不是任何代号：不能被 STORE-001 前缀误替
        assert p.restore_text("STORE-0012") == "STORE-0012"
        assert p.restore_text("STORE-0099") == "STORE-0099"

    def test_restore_text_escapes_regex_chars_in_real_name(self):
        p = StorePseudonymizer()
        code = p.pseudonymize("样例(东)店+C")
        assert p.restore_text(f"{code} 下单") == "样例(东)店+C 下单"

    def test_filter_replaces_store_names_with_codes(self, guard, honest_schema):
        p = StorePseudonymizer()
        payload = {
            "store_name": "样例东店",
            "customer_name": "样例西店",
            "net_sales_cents": 100,
            "contact_note": "店主 13812345678",
        }
        result = guard.filter_llm_allowlist(payload, honest_schema, pseudonymizer=p)
        assert result.payload == {
            "store_name": "STORE-001",
            "customer_name": "STORE-002",
            "net_sales_cents": 100,
            "contact_note": "店主 138****",
        }
        assert result.stripped_fields == []
        assert "样例东店" not in str(result.payload)
        assert "样例西店" not in str(result.payload)
        reply = p.restore_text("STORE-001 本月净销售额 100 分，建议复核 STORE-002。")
        assert reply == "样例东店 本月净销售额 100 分，建议复核 样例西店。"

    def test_store_name_nested_in_lines_also_pseudonymized(self, guard, honest_schema):
        p = StorePseudonymizer()
        payload = {"lines": [{"sku_code": "SKU-001", "store_name": "样例东店"}]}
        result = guard.filter_llm_allowlist(payload, honest_schema, pseudonymizer=p)
        assert result.payload == {"lines": [{"sku_code": "SKU-001", "store_name": "STORE-001"}]}
        assert result.masked_text_fields == ["lines[0].store_name"]

    def test_without_pseudonymizer_store_name_is_stripped(self, guard, honest_schema):
        result = guard.filter_llm_allowlist({"store_name": "样例东店", "sku_code": "SKU-001"},
                                            honest_schema)
        assert result.payload == {"sku_code": "SKU-001"}
        assert result.stripped_fields == ["store_name"]

    def test_policy_denied_store_name_is_stripped_even_with_pseudonymizer(self, honest_schema):
        guard = DataEgressGuard(EgressPolicy.from_dict({"deny_fields": {"llm": ["customer_name"]}}))
        result = guard.filter_llm_allowlist(
            {"customer_name": "样例西店"}, honest_schema, pseudonymizer=StorePseudonymizer()
        )
        assert result.payload == {}
        assert result.stripped_fields == ["customer_name"]

    def test_pii_secret_without_pseudonymize_flag_is_stripped(self):
        guard = DataEgressGuard(EgressPolicy.from_dict({}))
        schema = ToolOutputSchema(
            tool_name="t",
            fields={"customer_name": spec("customer_name", EgressClass.PII_SECRET)},
        )
        result = guard.filter_llm_allowlist(
            {"customer_name": "自然人甲"}, schema, pseudonymizer=StorePseudonymizer()
        )
        assert result.payload == {}
        assert result.stripped_fields == ["customer_name"]

    def test_free_text_store_name_scrubbed_by_pseudonymizer(self, guard, honest_schema):
        p = StorePseudonymizer()
        payload = {
            "contact_note": "样例东店本月订货，联系 13812345678",
            "store_name": "样例东店",
        }
        result = guard.filter_llm_allowlist(payload, honest_schema, pseudonymizer=p)
        assert result.payload["store_name"] == "STORE-001"
        assert "样例东店" not in result.payload["contact_note"]
        assert "STORE-001" in result.payload["contact_note"]
        assert "138****" in result.payload["contact_note"]

    def test_restore_text_respects_both_word_boundaries(self):
        p = StorePseudonymizer()
        p.pseudonymize("样例东店")
        assert p.restore_text("XSTORE-001 和 STORE-001A 与 STORE-001") == (
            "XSTORE-001 和 STORE-001A 与 样例东店"
        )


class TestOpusAuditRegressions:
    """Claude Opus 独立红队审计发现的 P1/P2 回归锁死测试。"""

    def test_legacy_filter_llm_blocks_camel_case_and_tuple_and_platform_cost(self):
        g = DataEgressGuard(EgressPolicy.from_dict({}))
        res = g.filter(
            {
                "lines": (
                    {"sku": "SKU-001", "unitCostCents": 1200, "inventory_value_cents": 50000},
                )
            },
            EgressContext.LLM,
        )
        assert res.payload == {"lines": ({"sku": "SKU-001"},)}
        assert "unitCostCents" in res.stripped_fields
        assert "inventory_value_cents" in res.stripped_fields

    def test_group_digest_blocks_denied_and_platform_cost_and_masks_text(self):
        pol = EgressPolicy.from_dict(
            {
                "deny_fields": {"wecom_group": ["unit_cost_cents"]},
                "group_allow_metrics": [
                    "unit_cost_cents",
                    "gross_margin_rate",
                    "net_sales_cents",
                    "summary",
                ],
            }
        )
        g = DataEgressGuard(pol)
        digest = g.group_digest(
            {
                "unit_cost_cents": 1200,
                "gross_margin_rate": 0.42,
                "net_sales_cents": 99000,
                "summary": "联系 13812345678",
            }
        )
        assert digest == {"net_sales_cents": 99000, "summary": "联系 138****"}

    def test_monotonic_blocks_group_allow_expansion_and_mask_weakening(self):
        old = merge_egress_policy_union(
            EgressPolicy.from_dict({"group_allow_metrics": ["net_sales_cents"]}), {}
        )
        expanded = EgressPolicy(
            deny_fields=old.deny_fields,
            mask_patterns=old.mask_patterns,
            group_allow_metrics=frozenset({"net_sales_cents", "order_count"}),
        )
        with pytest.raises(EgressSecurityRegressionError, match="group_allow_metrics"):
            assert_egress_monotonic(old, expanded)

        no_mask = EgressPolicy(
            deny_fields=old.deny_fields,
            mask_patterns=(),
            group_allow_metrics=old.group_allow_metrics,
        )
        with pytest.raises(EgressSecurityRegressionError, match="mask_patterns"):
            assert_egress_monotonic(old, no_mask)

    def test_merge_rejects_bare_string_additional_deny(self):
        base = EgressPolicy.from_dict({})
        with pytest.raises(TypeError):
            merge_egress_policy_union(base, {EgressContext.LLM: "customer_name"})  # type: ignore[dict-item]

    def test_dirty_key_in_schema_is_blocked(self):
        g = DataEgressGuard(EgressPolicy.from_dict({}))
        schema = ToolOutputSchema(
            tool_name="dirty",
            fields={"Unit_Cost_Cents": spec("Unit_Cost_Cents", EgressClass.PUBLIC_SAFE)},
        )
        res = g.filter_llm_allowlist({"Unit_Cost_Cents": 500}, schema)
        assert res.payload == {}
        assert res.stripped_fields == ["Unit_Cost_Cents"]

    def test_denied_and_pii_store_name_still_scrubbed_in_free_text(self):
        # 门店名字段即使被租户禁列或声明为 PII_SECRET（被剥离），同 payload 自由文本仍须脱敏真名
        g = DataEgressGuard(EgressPolicy.from_dict({"deny_fields": {"llm": ["store_name"]}}))
        schema = ToolOutputSchema(
            tool_name="t",
            fields={
                "store_name": spec("store_name", EgressClass.PII_SECRET),
                "remark": spec("remark", EgressClass.PUBLIC_SAFE),
            },
        )
        res = g.filter_llm_allowlist(
            {"store_name": "全时样板店", "remark": "全时样板店本周动销平稳"},
            schema,
            pseudonymizer=StorePseudonymizer(),
        )
        assert "store_name" not in res.payload
        assert "全时样板店" not in res.payload["remark"]
        assert "STORE-001" in res.payload["remark"]

    def test_from_dict_rejects_bare_string_deny_or_allow(self):
        with pytest.raises(TypeError):
            EgressPolicy.from_dict({"deny_fields": {"wecom_group": "phone"}})
        with pytest.raises(TypeError):
            EgressPolicy.from_dict({"group_allow_metrics": "net_sales_cents"})

    def test_undeclared_store_name_key_still_stripped(self, guard):
        schema = ToolOutputSchema(tool_name="t", fields={"sku_code": spec("sku_code",
                                                                          EgressClass.PUBLIC_SAFE)})
        result = guard.filter_llm_allowlist(
            {"store_name": "样例东店", "sku_code": "SKU-001"}, schema,
            pseudonymizer=StorePseudonymizer(),
        )
        assert result.payload == {"sku_code": "SKU-001"}
        assert result.stripped_fields == ["store_name"]

    def test_non_string_store_name_is_stripped(self, guard, honest_schema):
        result = guard.filter_llm_allowlist(
            {"store_name": {"real": "样例东店"}}, honest_schema, pseudonymizer=StorePseudonymizer()
        )
        assert result.payload == {}
        assert result.stripped_fields == ["store_name"]

    def test_fable_p0_1_public_safe_store_name_stripped_without_pseudonymizer(self, guard):
        # Fable P0-1：即使 schema 标为 PUBLIC_SAFE，无 pseudonymizer 仍 fail-closed 剥离
        schema = ToolOutputSchema(
            "q",
            {
                "store_name": spec("store_name", EgressClass.PUBLIC_SAFE),
                "sku_code": spec("sku_code", EgressClass.PUBLIC_SAFE),
            },
        )
        res = guard.filter_llm_allowlist(
            {"store_name": "样例朝阳超市", "sku_code": "SKU-001"}, schema
        )
        assert "store_name" not in res.payload
        assert "样例朝阳超市" not in str(res.payload)
        assert res.payload == {"sku_code": "SKU-001"}

        # 旧路径 filter(LLM) 同样剥离 store_name
        res_legacy = guard.filter(
            {"store_name": "样例朝阳超市", "sku": "SKU-001"}, EgressContext.LLM
        )
        assert "store_name" not in res_legacy.payload

    def test_fable_p0_2_free_text_store_name_and_spaced_variants_scrubbed(self, guard):
        # Fable P0-2：无结构化 store_name 字段时，自由文本中的真实零售门店名与插空格变体均被脱敏
        schema = ToolOutputSchema(
            "visit",
            {
                "summary": spec("summary", EgressClass.PUBLIC_SAFE),
                "qty": spec("qty", EgressClass.PUBLIC_SAFE),
            },
        )
        p = StorePseudonymizer()
        res = guard.filter_llm_allowlist(
            {"summary": "本周拜访阳光百货超市，库存压货，阳光百货 超市待回访", "qty": 12},
            schema,
            pseudonymizer=p,
        )
        assert "阳光百货超市" not in res.payload["summary"]
        assert "阳光百货 超市" not in res.payload["summary"]
        assert "STORE-001" in res.payload["summary"]

    def test_fable_p1_2_legacy_filter_blocks_zwsp_and_dotted_cost_keys(self, guard):
        # Fable P1-2：旧路径 filter(LLM) 拦截零宽字符与点号键
        res = guard.filter(
            {"unit_cost_cents\u200b": 1200, "unit.cost.cents": 1200, "sku": "SKU-001"},
            EgressContext.LLM,
        )
        assert res.payload == {"sku": "SKU-001"}
        assert len(res.stripped_fields) == 2

    def test_fable_p2_3_group_digest_strips_integer_phone_and_bank(self):
        pol = EgressPolicy.from_dict({"group_allow_metrics": ["contact_num", "net_sales_cents"]})
        g = DataEgressGuard(pol)
        out = g.group_digest({"contact_num": 13812345678, "net_sales_cents": 50000})
        assert "contact_num" not in out
        assert out == {"net_sales_cents": 50000}

    def test_round2_zwsp_free_text_store_and_contact_pii_scrubbed(self, guard):
        # Round-2：零宽拆门店名 + filter(LLM) 剥离 contact_person/owner_wechat + 自由文本脱敏
        p = StorePseudonymizer()
        res = guard.filter(
            {
                "summary": "本周拜访王大妈超\u200b市并核对补货",
                "contact_person": "张老板",
                "owner_wechat": "wxid_demo_99",
                "sku": "SKU-001",
            },
            EgressContext.LLM,
            pseudonymizer=p,
        )
        assert "contact_person" not in res.payload
        assert "owner_wechat" not in res.payload
        assert "王大妈" not in res.payload["summary"]
        assert "STORE-001" in res.payload["summary"]

        # Round-3/4/5：全角/多空格/逐位分隔/零宽手机号与银行卡、日期区间保护、字典键与自由文本脱敏
        res3 = guard.filter(
            {
                "note": (
                    "联系电话 １３８００１３８０００，双空 138  0013  8000，"
                    "四空 138    0013    8000，逐位 1 3 8 0 0 1 3 8 0 0 0，"
                    "零宽 1\u200b3\u200b8\u200b0\u200b0\u200b1\u200b3\u200b8\u200b0\u200b0\u200b0，"
                    "国码 +8613800138000，拜访王姐水果店"
                ),
                "bank_note": (
                    "2026-11-01 - 2026-11-29 对账单，"
                    "卡号 6 2 2 2 0 2 1 2 3 4 5 6 7 8 9 0，"
                    "四空卡 6222    0212    3456    7890，"
                    "日期旁卡 2026-11-29 6 2 2 2 0 2 1 3 8 0 0 1 3 8 0 0，"
                    "日期伪装手机 138 2000-01-01，"
                    "日期伪装卡 6222 2026-11-29 1234，"
                    "长数字串 62220212345678902026-11-29，"
                    "证件 3 2 0 1 0 2 1 9 9 0 0 1 0 1 1 2 3 X"
                ),
                "by_store": {"王大妈超市": {"net_sales": 100}},
                "footnote": "联系人合成张老板，微信 wxid_synthetic_99",
            },
            EgressContext.LLM,
            pseudonymizer=StorePseudonymizer(),
        )
        assert "１３８００１３８０００" not in res3.payload["note"]
        assert "138  0013  8000" not in res3.payload["note"]
        assert "138    0013    8000" not in res3.payload["note"]
        assert "1 3 8 0 0 1 3 8 0 0 0" not in res3.payload["note"]
        assert "8000" not in res3.payload["note"]
        assert "王姐水果店" not in res3.payload["note"]
        assert "2026-11-01 - 2026-11-29" in res3.payload["bank_note"]
        assert "2026-11-29 622****" in res3.payload["bank_note"]
        assert "138 2000-01-01" not in res3.payload["bank_note"]
        assert "6222 2026-11-29 1234" not in res3.payload["bank_note"]
        assert "6222021234567890" not in res3.payload["bank_note"]
        assert "6 2 2 2" not in res3.payload["bank_note"]
        assert "7890" not in res3.payload["bank_note"]
        assert "1 2 3 X" not in res3.payload["bank_note"]
        assert "王大妈超市" not in res3.payload["by_store"]
        assert "张老板" not in res3.payload["footnote"]
        assert "wxid_synthetic_99" not in res3.payload["footnote"]

        lying_pii = ToolOutputSchema(
            "t",
            {
                "contact_person": spec("contact_person", EgressClass.PUBLIC_SAFE),
                "owner_wechat": spec("owner_wechat", EgressClass.PUBLIC_SAFE),
                "sku": spec("sku", EgressClass.PUBLIC_SAFE),
            },
        )
        allow_res = guard.filter_llm_allowlist(
            {"contact_person": "张某", "owner_wechat": "wxid_1234", "sku": "SKU-1"},
            lying_pii,
        )
        assert allow_res.payload == {"sku": "SKU-1"}
