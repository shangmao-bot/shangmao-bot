"""V2.0 运行时适配层：把 `effective_config.lock.yaml` 接入 V1.2 入口，无锁时保持 V1.2 原行为。

核心安全不变量（Fail-Closed）：
1. 锁文件不存在 -> `load_v2_runtime_context` 返回 `None`，V1.2 主链路零侵入、零回归；
2. 锁文件存在但 SHA-256 完整性被篡改或路径越界 -> 立即抛出 `ValueError`，绝不静默降级；
3. `security.deployment_mode` 缺失（null）或为 `pure_on_premise_template_only` 时，
   `is_pure_on_premise=True`，强制拦截一切外部 LLM 出网调用（回落确定性模板）；
4. 无论调用方是否传入 `DataEgressGuard`，V2 运行时强制合并 `PLATFORM_IMMUTABLE_LLM_DENY`
   与租户锁文件 `security.egress_deny_llm`，在送往任何外部 LLM 前强力剥离敏感列与门店真名；
5. 统一打通 `CompiledConfig.capability_bits` -> `StrategyCardLibrary` 别名展开与
   `gross_margin_waterfall` 维度/缺成本 5% 硬顶参数消费。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from shangmao.actions.cards import expand_capability_bits, extract_unlocked_card_bits
from shangmao.inventory.expiry_clearance_estimator import (
    ClearanceDiscountAssumptions,
    ExpiryTierRule,
)
from shangmao.reconcile.safety_floor import SafetyFloorAlert, SafetyFloorReport
from shangmao.security.egress import (
    PLATFORM_IMMUTABLE_LLM_DENY,
    DataEgressGuard,
    EgressClass,
    EgressContext,
    EgressPolicy,
    FieldSpec,
    StorePseudonymizer,
    ToolOutputSchema,
    merge_egress_policy_union,
)
from shangmao.v2_config.compiler import CompiledConfig, load_v2_config_or_none

# 避免顶层导入 shangmao.semantic 引发 registry <-> v2_runtime 冷启动循环导入
_VALID_SPLIT_DIMENSIONS: frozenset[str] = frozenset(
    {"brand_x_channel", "category_x_channel", "category_x_region"}
)

# V2 LLM 白名单输出 Schema（接入 answer.py，未声明列一律 fail-closed 剥离，Fable Slice A P1-1）
V2_ANSWER_TOOL_SCHEMAS: dict[str, ToolOutputSchema] = {
    "period_net_sales": ToolOutputSchema(
        tool_name="period_net_sales",
        fields={
            "net_sales_cents": FieldSpec("net_sales_cents", EgressClass.PUBLIC_SAFE),
            "gross_sales_cents": FieldSpec("gross_sales_cents", EgressClass.PUBLIC_SAFE),
            "returns_cents": FieldSpec("returns_cents", EgressClass.PUBLIC_SAFE),
            "missing_dates": FieldSpec("missing_dates", EgressClass.PUBLIC_SAFE),
            "header_only_order_count": FieldSpec(
                "header_only_order_count", EgressClass.PUBLIC_SAFE
            ),
            "header_only_amount_cents": FieldSpec(
                "header_only_amount_cents", EgressClass.PUBLIC_SAFE
            ),
            "pending_confirmation_order_count": FieldSpec(
                "pending_confirmation_order_count", EgressClass.PUBLIC_SAFE
            ),
            "pending_confirmation_amount_cents": FieldSpec(
                "pending_confirmation_amount_cents", EgressClass.PUBLIC_SAFE
            ),
            "ambiguous_line_count": FieldSpec("ambiguous_line_count", EgressClass.PUBLIC_SAFE),
        },
    ),
    "warehouse_stock": ToolOutputSchema(
        tool_name="warehouse_stock",
        fields={
            "sku": FieldSpec("sku", EgressClass.PUBLIC_SAFE),
            "product_name": FieldSpec("product_name", EgressClass.PUBLIC_SAFE),
            "warehouse_name": FieldSpec("warehouse_name", EgressClass.PUBLIC_SAFE),
            "on_hand": FieldSpec("on_hand", EgressClass.PUBLIC_SAFE),
            "available": FieldSpec("available", EgressClass.PUBLIC_SAFE),
        },
    ),
    # 今日待办：仅放行非敏感元数据键，绝不放行 amount_cents（金额）或客户名/门店真名
    "v2_today_actions": ToolOutputSchema(
        tool_name="v2_today_actions",
        fields={
            "item_kind": FieldSpec("item_kind", EgressClass.PUBLIC_SAFE),
            "ref_id": FieldSpec("ref_id", EgressClass.PUBLIC_SAFE),
            "signal_code": FieldSpec("signal_code", EgressClass.PUBLIC_SAFE),
            "severity": FieldSpec("severity", EgressClass.PUBLIC_SAFE),
            "title": FieldSpec("title", EgressClass.PUBLIC_SAFE),
            "due_date": FieldSpec("due_date", EgressClass.PUBLIC_SAFE),
            "is_overdue": FieldSpec("is_overdue", EgressClass.PUBLIC_SAFE),
            "card_id": FieldSpec("card_id", EgressClass.PUBLIC_SAFE),
            "verification_level": FieldSpec("verification_level", EgressClass.PUBLIC_SAFE),
        },
    ),
    # 资金安全带：仅放行聚合计数与非敏感披露（绝不放行具体金额/成本/原单明细）
    "v2_safety_floor": ToolOutputSchema(
        tool_name="v2_safety_floor",
        fields={
            "alert_count": FieldSpec("alert_count", EgressClass.PUBLIC_SAFE),
            "all_checks_verified": FieldSpec("all_checks_verified", EgressClass.PUBLIC_SAFE),
            "disclosures": FieldSpec("disclosures", EgressClass.PUBLIC_SAFE),
        },
    ),
    # 刻意不将 v2_gross_margin_waterfall 与 v2_master_dirty_scan 加入本 Schema（Fail-Closed）：
    # 前者含成本/毛利/三因子金额，后者含全量脏客户/门店/金额明细，二者均属严禁出网敏感数据，
    # 必须永远走本地确定性模板渲染，绝不送往任何外部 LLM。未登记模板在 scrub 阶段即被剥离禁出网。
}
# 无论是否传入 v2_runtime，下列含成本/毛利/全量脏客户/沙盘试算模板均硬禁止进入外部 LLM 网关
V2_LOCAL_ONLY_TEMPLATES: frozenset[str] = frozenset(
    {
        "v2_gross_margin_waterfall",
        "v2_master_dirty_scan",
        "v2_expiry_clearance",
        "v2_whatif_sandbox",
    }
)

_FINANCE_FULL_ROLES: frozenset[str] = frozenset({"boss", "finance", "admin"})
_SAFETY_ALLOWED_CHANNELS_BY_ROLE: dict[str, frozenset[str]] = {
    "ops": frozenset({"ops_and_finance_private", "finance_and_ops_private"}),
    "scm": frozenset({"finance_and_scm_private", "finance_and_ops_private"}),
}
_COST_SENSITIVE_DETAIL_RE = re.compile(
    r"倒挂|成本|进价|亏损|毛利|unit_cost|cost|margin", re.IGNORECASE
)
_SALES_MONEY_TEXT_RE = re.compile(
    r"(?:(?:欠款|应收|授信|额度|金额|余额|成本|亏损|售价|回款|垫付|补贴)\s*[:：]?\s*)?"
    r"\d+(?:[,\d]*)(?:\.\d+)?\s*(?:cents|分|元|万元|万)",
    re.IGNORECASE,
)
SALES_SAFE_TODO_DETAIL = "请按已分配行动跟进门店回访与核验（应收金额、授信与财务明细由财务核定）。"


def sanitize_sales_todo_text(text: str) -> str:
    """清除面向业务员标题中的应收/授信/成本金额数字，防止正文绕过字段剥离（Codex P1-2）。"""
    return _SALES_MONEY_TEXT_RE.sub("[金额已按岗位隐藏]", text)


def sanitize_safety_floor_for_role(
    report: SafetyFloorReport, role: str
) -> SafetyFloorReport:
    """按岗位隐私与成本权限裁剪资金安全带报告（Codex P1-3）。

    - boss / finance / admin：完整可见全部 6 项安全带；
    - ops / scm：仅保留本岗允许通道的告警，且严禁暴露 sf_06 中的单位成本、售价与行亏损金额；
    - sales 或未知岗位：直接拒绝（PermissionError）。
    """
    if role in _FINANCE_FULL_ROLES:
        return report
    allowed_channels = _SAFETY_ALLOWED_CHANNELS_BY_ROLE.get(role)
    if allowed_channels is None:
        raise PermissionError(f"当前岗位（{role}）无权查看公司资金安全带")
    filtered: list[SafetyFloorAlert] = []
    redacted_any = False
    for alert in report.alerts:
        if alert.delivery_channel not in allowed_channels:
            redacted_any = True
            continue
        if (
            alert.invariant_id == "sf_06_verified_cost_inversion_and_near_expiry"
            and _COST_SENSITIVE_DETAIL_RE.search(alert.detail)
        ):
            redacted_any = True
            filtered.append(
                replace(
                    alert,
                    detail=(
                        "检测到疑似价格/成本倒挂风险（涉及单据已留痕，"
                        "具体售价、单位成本与行亏损金额仅对老板/财务可见）"
                    ),
                    amount_cents=None,
                )
            )
        else:
            filtered.append(replace(alert, amount_cents=None))
    disclosures = list(report.disclosures)
    if redacted_any:
        disclosures.append(
            f"已按岗位权限（{role}）过滤非本岗私密告警并隐藏单位成本与金额明细"
        )
    return replace(report, alerts=filtered, disclosures=disclosures)
_FOOTNOTE_SCHEMA = ToolOutputSchema(
    tool_name="caliber_footnote",
    fields={"footnote": FieldSpec("footnote", EgressClass.PUBLIC_SAFE)},
)


def scrub_rows_and_footnote_for_llm(
    template_name: str,
    rows: list[dict[str, Any]],
    footnote: str,
    guard: DataEgressGuard,
) -> tuple[list[dict[str, Any]], str, StorePseudonymizer, bool]:
    """统一走 DataEgressGuard 2.0 白名单 + 会话级门店伪名化；未登记模板 fail-closed 禁出网。"""
    pseudonymizer = StorePseudonymizer()
    schema = V2_ANSWER_TOOL_SCHEMAS.get(template_name)
    fn_res = guard.filter_llm_allowlist(
        {"footnote": footnote}, _FOOTNOTE_SCHEMA, pseudonymizer=pseudonymizer
    )
    safe_fn = str(fn_res.payload.get("footnote", ""))
    if schema is None:
        # Fail-closed：未声明 ToolOutputSchema 的模板绝不降级黑名单出网，仅本地模板渲染
        return [], safe_fn, pseudonymizer, False
    safe_rows = [
        guard.filter_llm_allowlist(r, schema, pseudonymizer=pseudonymizer).payload
        for r in rows
    ]
    return safe_rows, safe_fn, pseudonymizer, True

_EXTERNAL_LLM_ALLOWED_MODES: frozenset[str] = frozenset(
    {"local_db_masked_domestic_api", "dedicated_cloud_masked_domestic_api"}
)
_HARD_MAX_MISSING_COST_RATIO = Decimal("0.05")
_MAX_DAILY_PUSH_CAP = 3


def _entry_val(entries: Mapping[str, Any], key: str, default: Any = None) -> Any:
    entry = entries.get(key)
    if isinstance(entry, Mapping) and "effective_value" in entry:
        val = entry["effective_value"]
        return default if val is None else val
    return default


def _parse_ratio_clamped(raw: Any) -> Decimal:
    if raw is None or isinstance(raw, bool):
        return _HARD_MAX_MISSING_COST_RATIO
    try:
        dec = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return _HARD_MAX_MISSING_COST_RATIO
    if not dec.is_finite() or dec < Decimal("0"):
        return Decimal("0")
    return min(dec, _HARD_MAX_MISSING_COST_RATIO)


def _parse_optional_decimal_in_range(
    raw: Any, lo: Decimal, hi: Decimal, *, key_name: str
) -> Decimal | None:
    """Fail-Closed：缺省 None 返回 None；若锁文件显式填值但非法或越界，立即抛 ValueError。"""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"{key_name} 不能为 bool: {raw!r}")
    try:
        dec = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{key_name} 不是合法 Decimal: {raw!r}") from exc
    if not dec.is_finite() or dec < lo or dec > hi:
        raise ValueError(f"{key_name}={dec} 越出允许范围 [{lo}, {hi}]")
    return dec


def _extract_strict_entry(
    entries: Mapping[str, Any], key: str
) -> tuple[bool, Any, Mapping[str, Any] | None]:
    """Fail-Closed 提取锁条目：键不存在返回 (False, None, None)；信封残缺立即抛 ValueError。"""
    if key not in entries:
        return False, None, None
    entry = entries[key]
    if not isinstance(entry, Mapping) or "effective_value" not in entry:
        raise ValueError(f"{key} 锁条目结构非法，必须为含 effective_value 键的映射对象")
    return True, entry["effective_value"], entry


def _parse_expiry_tier_rule(raw: Any) -> ExpiryTierRule | None:
    """Fail-Closed：未配置返回 None；配置但格式非法/空对象/越界时立即报错，绝不静默回落默认。"""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError(f"inventory.expiry_tier_rule 必须为对象映射，收到 {type(raw).__name__}")
    allowed_keys = {"mode", "remaining_ratio_threshold", "days_tiers"}
    unknown = sorted(set(raw.keys()) - allowed_keys)
    if unknown:
        raise ValueError(f"inventory.expiry_tier_rule 含未识别字段 {unknown}")
    mode_raw = raw.get("mode")
    kwargs: dict[str, Any] = {}
    if mode_raw is not None:
        if not isinstance(mode_raw, str) or mode_raw.strip() not in {
            "remaining_shelf_life_ratio",
            "absolute_days_tiers",
        }:
            raise ValueError(f"inventory.expiry_tier_rule.mode 非法: {mode_raw!r}")
        kwargs["mode"] = mode_raw.strip()
    ratio = raw.get("remaining_ratio_threshold")
    tiers = raw.get("days_tiers")
    if mode_raw is None and ratio is None and tiers is None:
        raise ValueError("inventory.expiry_tier_rule 不能为空对象，须至少配置模式/比例/天数档位")
    if ratio is not None:
        if isinstance(ratio, bool):
            raise ValueError("inventory.expiry_tier_rule.remaining_ratio_threshold 不能为 bool")
        try:
            dec_r = ratio if isinstance(ratio, Decimal) else Decimal(str(ratio))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"非法 remaining_ratio_threshold: {ratio!r}") from exc
        if not dec_r.is_finite() or dec_r <= Decimal("0") or dec_r >= Decimal("1"):
            raise ValueError(
                f"remaining_ratio_threshold={dec_r} 必须为 (0, 1) 之间的有限小数"
            )
        kwargs["remaining_ratio_threshold"] = dec_r
    if tiers is not None:
        if not isinstance(tiers, (list, tuple)) or len(tiers) != 3 or any(
            isinstance(x, bool) or not isinstance(x, int) for x in tiers
        ):
            raise ValueError(f"inventory.expiry_tier_rule.days_tiers 必须为 3 个整数: {tiers!r}")
        t0, t1, t2 = int(tiers[0]), int(tiers[1]), int(tiers[2])
        if not (0 < t0 < t1 < t2):
            raise ValueError(
                f"inventory.expiry_tier_rule.days_tiers 必须为严格递增正整数: {tiers!r}"
            )
        kwargs["days_tiers"] = (t0, t1, t2)
    return ExpiryTierRule(**kwargs)


def _parse_clearance_assumptions(
    present: bool,
    val: Any,
    entry: Mapping[str, Any] | None,
) -> ClearanceDiscountAssumptions | None:
    """Fail-Closed：未配置或 effective_value 为 None 返回 None；非空但残缺/非法时立即报错。"""
    if not present or val is None:
        return None
    if not isinstance(val, Mapping):
        raise ValueError("inventory.clearance_discount_assumptions 必须为映射对象")
    owner_raw = val.get("signoff_owner")
    if owner_raw is None and entry is not None:
        owner_raw = entry.get("signoff_owner")
    ev_raw = val.get("evidence_ref")
    if ev_raw is None and entry is not None:
        ev_raw = entry.get("source_file_and_question_id")
    if not isinstance(owner_raw, str) or not owner_raw.strip():
        raise ValueError("inventory.clearance_discount_assumptions 缺少合法字符串 signoff_owner")
    if not isinstance(ev_raw, str) or not ev_raw.strip():
        raise ValueError("inventory.clearance_discount_assumptions 缺少合法字符串 evidence_ref")
    rates_raw = val.get("tier_recovery_rates")
    if not isinstance(rates_raw, Mapping) or not rates_raw:
        raise ValueError(
            "inventory.clearance_discount_assumptions 缺少非空 tier_recovery_rates"
        )
    rates: dict[str, Decimal] = {}
    for k, v in rates_raw.items():
        if isinstance(v, bool):
            raise ValueError(f"回收率 {k!r} 不能为 bool")
        try:
            dec_v = v if isinstance(v, Decimal) else Decimal(str(v))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"非法回收率 {k!r}={v!r}") from exc
        if not dec_v.is_finite() or dec_v < Decimal("0") or dec_v > Decimal("1"):
            raise ValueError(f"回收率 {k!r}={dec_v} 必须位于 [0, 1] 之间的有限小数")
        rates[str(k)] = dec_v
    return ClearanceDiscountAssumptions(
        signoff_owner=owner_raw.strip(),
        evidence_ref=ev_raw.strip(),
        tier_recovery_rates=rates,
    )


@dataclass(frozen=True)
class V2RuntimeContext:
    """不可变 V2 运行时上下文：驱动出网门禁、LLM 网关开关、策略卡能力位与毛利瀑布参数。"""

    tenant_id: str
    config_hash: str
    deployment_mode: str | None
    egress_deny_llm: frozenset[str]
    capability_bits: dict[str, str]
    unlocked_card_bits: frozenset[str]
    waterfall_split_dimension: str
    missing_cost_sales_ratio_max: Decimal
    daily_push_cap: int
    expiry_tier_rule: ExpiryTierRule | None = None
    clearance_discount_assumptions: ClearanceDiscountAssumptions | None = None
    inversion_review_threshold: Decimal | None = None
    rebate_tier_alert_gap_ratio: Decimal | None = None

    @property
    def is_pure_on_premise(self) -> bool:
        """Fail-Closed：未显式签认允许脱敏出网模式时，一律按纯本地零出网模板模式执行。"""
        return self.deployment_mode not in _EXTERNAL_LLM_ALLOWED_MODES

    def build_egress_guard(
        self,
        base_guard: DataEgressGuard | None = None,
    ) -> DataEgressGuard:
        """合并平台不可削减禁列、锁文件租户追加禁列与可选基础 guard 策略。"""
        base_policy = (
            base_guard.policy
            if base_guard is not None
            else EgressPolicy(deny_fields={EgressContext.LLM: PLATFORM_IMMUTABLE_LLM_DENY})
        )
        merged_policy = merge_egress_policy_union(
            base_policy,
            {EgressContext.LLM: self.egress_deny_llm},
        )
        return DataEgressGuard(merged_policy)

    def is_capability_ready(self, metric_key: str) -> bool:
        """判断目标能力位（支持 compiler 与策略卡双向别名）是否已处于 ready。"""
        if not isinstance(metric_key, str) or not metric_key.strip():
            return False
        return bool(expand_capability_bits([metric_key]) & self.unlocked_card_bits)

    @classmethod
    def from_lock_doc(cls, lock_doc: Mapping[str, Any]) -> V2RuntimeContext:
        tenant_id = str(lock_doc.get("tenant_id") or "").strip()
        config_hash = str(lock_doc.get("config_hash") or "").strip()
        if not tenant_id or not config_hash:
            raise ValueError("锁文件缺少合法 tenant_id 或 config_hash")

        entries_raw = lock_doc.get("effective_entries")
        entries: Mapping[str, Any] = entries_raw if isinstance(entries_raw, Mapping) else {}

        raw_mode = _entry_val(entries, "security.deployment_mode", None)
        deployment_mode = (
            str(raw_mode).strip() if isinstance(raw_mode, str) and raw_mode.strip() else None
        )

        raw_deny = _entry_val(entries, "security.egress_deny_llm", [])
        if not isinstance(raw_deny, (list, tuple, set, frozenset)):
            raise TypeError(
                f"security.egress_deny_llm 必须为字符串集合/列表，收到 {type(raw_deny).__name__}"
            )
        deny_set = set(PLATFORM_IMMUTABLE_LLM_DENY)
        for item in raw_deny:
            if not isinstance(item, str) or not item.strip():
                raise TypeError(f"security.egress_deny_llm 元素必须为非空字符串，收到 {item!r}")
            deny_set.add(item.strip())

        raw_bits = lock_doc.get("capability_bits")
        cap_bits: dict[str, str] = {}
        if isinstance(raw_bits, Mapping):
            for k, v in raw_bits.items():
                if isinstance(k, str) and isinstance(v, str):
                    cap_bits[k] = v

        raw_dim = _entry_val(entries, "finance.waterfall_split_dimension", "brand_x_channel")
        split_dim = (
            raw_dim
            if isinstance(raw_dim, str) and raw_dim in _VALID_SPLIT_DIMENSIONS
            else "brand_x_channel"
        )

        ratio_max = _parse_ratio_clamped(
            _entry_val(entries, "finance.missing_cost_sales_ratio_max", "0.05")
        )

        role_knobs = _entry_val(entries, "expression.role_knobs", {})
        raw_cap = (
            role_knobs.get("daily_push_cap", _MAX_DAILY_PUSH_CAP)
            if isinstance(role_knobs, Mapping)
            else _MAX_DAILY_PUSH_CAP
        )
        push_cap = (
            min(max(int(raw_cap), 1), _MAX_DAILY_PUSH_CAP)
            if isinstance(raw_cap, int) and not isinstance(raw_cap, bool)
            else _MAX_DAILY_PUSH_CAP
        )

        _, raw_expiry, _ = _extract_strict_entry(entries, "inventory.expiry_tier_rule")
        expiry_rule = _parse_expiry_tier_rule(raw_expiry)
        ca_present, ca_val, ca_entry = _extract_strict_entry(
            entries, "inventory.clearance_discount_assumptions"
        )
        clearance_assump = _parse_clearance_assumptions(ca_present, ca_val, ca_entry)
        _, raw_inv_thr, _ = _extract_strict_entry(entries, "finance.inversion_review_threshold")
        inv_thresh = _parse_optional_decimal_in_range(
            raw_inv_thr,
            Decimal("0.01"),
            Decimal("0.50"),
            key_name="finance.inversion_review_threshold",
        )
        _, raw_reb_gap, _ = _extract_strict_entry(entries, "finance.rebate_tier_alert_gap_ratio")
        rebate_gap = _parse_optional_decimal_in_range(
            raw_reb_gap,
            Decimal("0.01"),
            Decimal("0.25"),
            key_name="finance.rebate_tier_alert_gap_ratio",
        )

        return cls(
            tenant_id=tenant_id,
            config_hash=config_hash,
            deployment_mode=deployment_mode,
            egress_deny_llm=frozenset(deny_set),
            capability_bits=cap_bits,
            unlocked_card_bits=extract_unlocked_card_bits(cap_bits),
            waterfall_split_dimension=split_dim,
            missing_cost_sales_ratio_max=ratio_max,
            daily_push_cap=push_cap,
            expiry_tier_rule=expiry_rule,
            clearance_discount_assumptions=clearance_assump,
            inversion_review_threshold=inv_thresh,
            rebate_tier_alert_gap_ratio=rebate_gap,
        )

    @classmethod
    def from_compiled(cls, compiled: CompiledConfig) -> V2RuntimeContext:
        return cls.from_lock_doc(compiled.to_lock_dict())


def load_v2_runtime_context(
    tenant_dir: Path,
    *,
    allowed_root: Path,
    expected_tenant_id: str | None = None,
) -> V2RuntimeContext | None:
    """加载并验证租户 V2 锁文件；缺失返回 None，篡改/越界/租户不匹配直接阻断。"""
    root_resolved = allowed_root.resolve()
    try:
        dir_resolved = tenant_dir.resolve()
        dir_resolved.relative_to(root_resolved)
    except (OSError, ValueError) as exc:
        raise ValueError(f"租户配置目录越出允许根目录 {root_resolved}") from exc

    lock_path = dir_resolved / "effective_config.lock.yaml"
    if not lock_path.exists() and not lock_path.is_symlink():
        return None

    lock_doc = load_v2_config_or_none(dir_resolved, allowed_root=root_resolved)
    if lock_doc is None:
        raise ValueError(
            f"effective_config.lock.yaml 存在但完整性校验或路径围栏失败，拒绝静默降级: {lock_path}"
        )
    ctx = V2RuntimeContext.from_lock_doc(lock_doc)
    if expected_tenant_id is not None and ctx.tenant_id != expected_tenant_id:
        raise ValueError(
            f"锁文件 tenant_id={ctx.tenant_id!r} 与目标租户 {expected_tenant_id!r} 不匹配，拒绝加载"
        )
    return ctx
