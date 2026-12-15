"""V2.0 参数治理编译器：8 条 Config Lint 阻断、5 种合并算子、能力位滞回与角色解释单。

铁律：
- 零隐蔽跨层打架：外部候选严禁冒充 L6 平台默认层，每个参数只允许单一归口层写入；
- 8 条 Config Lint 任一命中即阻断编译（ConfigLintError），含强类型/枚举/凭据白名单校验；
- 6 项资金安全带与平台 LLM 禁出网集永不可削减或关闭；
- 能力位降级立即生效，任何升级至 ready（含冷启动与脏状态恢复）必须人工确认 + 滞回；
- 对外《生效参数解释单》按岗位裁剪、防 Markdown 注入、严禁暴露任何 M1-M4 / D1-D4 评级字样；
- V2 锁文件读取强制校验 SHA-256 完整性，缺失返回 `None` 保证 V1.2 零配置兼容。
"""

from __future__ import annotations

import hashlib
import importlib
import json
import math
import re
import types
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml

from shangmao.security.egress import PLATFORM_IMMUTABLE_LLM_DENY, normalize_key
from shangmao.v2_config.registry import (
    ALLOWED_SANDBOX_ROLES,
    MAX_PARAMS_PER_BEHAVIOR_FAMILY,
    NEVER_GUESS_FIELDS,
    NEVER_GUESS_PARAM_KEYS,
    PRECEDENCE_LAYERS,
    SAFETY_FLOOR_IDS,
    VALID_MERGE_OPS,
    ParamRegistry,
    ParamSpec,
    load_param_registry,
)

# 兼容全角/大小写/连字符/空格，但用下划线作编码边界以免误伤 SKU_M1_2026
_GRADE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])[mMdD][-_ \u200b]?[1-4](?![A-Za-z0-9_])")
_TENANT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_CAPABILITY_RANK: dict[str, int] = {"locked": 0, "partial": 1, "ready": 2}
_ALLOWED_TAX_CALIBERS: frozenset[str] = frozenset({"tax_inclusive", "tax_exclusive"})
_MAX_DAILY_PUSH_CAP = 3
_MAX_WEEKLY_HYGIENE_TIP = 2
_DEFAULT_ROLE_KNOBS: dict[str, Any] = {
    "language_style": "plain_vernacular",
    "daily_push_cap": _MAX_DAILY_PUSH_CAP,
    "weekly_data_hygiene_tip_limit": 1,
}
_EXPIRY_KEYS_MAX_STRICT = frozenset({"remaining_ratio_threshold"})
_MANAGEMENT_ROLES: frozenset[str] = frozenset({"boss", "finance"})


@dataclass(frozen=True)
class ConfigCandidate:
    key: str
    value: Any
    layer: str
    source: str
    signoff_owner: str | None = None
    evidence_ref: str | None = None


@dataclass(frozen=True)
class CapabilityState:
    metric_key: str
    status: str  # ready | partial | locked
    reason: str
    manual_confirmed: bool = False


@dataclass(frozen=True)
class LintViolation:
    rule_id: str
    key: str
    message: str


class ConfigLintError(ValueError):
    """配置编译触发静态阻断规则。"""

    def __init__(self, violations: list[LintViolation]) -> None:
        self.violations = list(violations)
        summary = "; ".join(f"[{v.rule_id}] {v.key}: {v.message}" for v in self.violations)
        super().__init__(f"Config Lint 阻断（{len(self.violations)} 项）: {summary}")


@dataclass(frozen=True)
class CompiledConfig:
    tenant_id: str
    effective_entries: dict[str, dict[str, Any]]
    capability_bits: dict[str, str]
    config_hash: str
    safety_floor_enabled: tuple[str, ...] = SAFETY_FLOOR_IDS
    capability_details: dict[str, CapabilityState] = field(default_factory=dict)

    def to_lock_dict(self, *, schema_version: str = "2.1.0-frozen") -> dict[str, Any]:
        manual_flags = {k: v.manual_confirmed for k, v in self.capability_details.items()}
        return {
            "tenant_id": self.tenant_id,
            "schema_version": schema_version,
            "config_hash": self.config_hash,
            "safety_floor_enabled": list(self.safety_floor_enabled),
            "capability_bits": dict(sorted(self.capability_bits.items())),
            "capability_manual_confirmed": dict(sorted(manual_flags.items())),
            "effective_entries": self.effective_entries,
        }


def _parse_iso_date(raw: Any) -> date | None:
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str):
        txt = raw.strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?", txt):
            return None
        try:
            return date.fromisoformat(txt[:10])
        except ValueError:
            return None
    return None


def _canonical_eq(a: Any, b: Any) -> bool:
    if type(a) is not type(b):
        return False
    return json.dumps(a, sort_keys=True, ensure_ascii=False, default=repr) == json.dumps(
        b, sort_keys=True, ensure_ascii=False, default=repr
    )


def _to_norm_str_set(val: Any) -> set[str] | None:
    if isinstance(val, (str, bytes)) or not isinstance(val, Sequence):
        return None
    out: set[str] = set()
    for item in val:
        if not isinstance(item, str) or not item.strip():
            return None
        out.add(normalize_key(item))
    return out


def _as_finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        fv = float(val)
        return fv if math.isfinite(fv) else None
    return None


def _is_valid_consumer(path_str: str, *, activation_wave: str = "") -> bool:
    parts = [p for p in path_str.strip().split(".") if p]
    if len(parts) < 2 or not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", p) for p in parts):
        return False
    # wave1 参数强制 shangmao.* 前缀并解析到真实非模块叶子符号（Codex P2-13）
    if activation_wave == "wave1":
        if parts[0] != "shangmao" or len(parts) < 3:
            return False
        for n in range(len(parts) - 1, 1, -1):
            mod_name = ".".join(parts[:n])
            try:
                obj: Any = importlib.import_module(mod_name)
            except Exception:
                continue
            try:
                for attr in parts[n:]:
                    obj = getattr(obj, attr)
                return not isinstance(obj, types.ModuleType)
            except AttributeError:
                return False
        return False
    return True


def _is_disabling_safety_value(value: Any) -> bool:
    """识别任何关闭/置空安全带尝试（False/0/OFF/none/{}/{'enabled': False|0|'false'}）。"""
    if value is False or value == 0:
        return True
    if isinstance(value, Mapping):
        if not value:
            return True
        en = value.get("enabled")
        if (
            en is False
            or en == 0
            or (
                isinstance(en, str)
                and normalize_key(en) in {"off", "disabled", "false", "0", "none"}
            )
        ):
            return True
    if isinstance(value, (list, tuple, set, frozenset)) and len(value) == 0:
        return True
    if isinstance(value, str):
        norm = normalize_key(value)
        if norm in {"off", "disabled", "0", "none", "null", "false", ""}:
            return True
    return False


def _validate_value_type(spec: ParamSpec, value: Any) -> str | None:
    """按 ParamSpec.value_type 强校验候选值类型与枚举（None 允许作为 fail-closed 空值）。"""
    if value is None:
        return None
    vt = spec.value_type.strip()
    if vt.startswith("enum[") and vt.endswith("]"):
        allowed = [x.strip() for x in vt[5:-1].split(",") if x.strip()]
        if not isinstance(value, str) or value not in allowed:
            return f"值 {value!r} 不在允许枚举 {allowed} 中"
        return None
    if vt == "boolean":
        if not isinstance(value, bool):
            return f"期望原生 bool，收到 {type(value).__name__}: {value!r}"
        return None
    if vt == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            return f"期望整数，收到 {type(value).__name__}: {value!r}"
        return None
    if vt == "number":
        if _as_finite_float(value) is None:
            return f"期望有限数值，收到 {value!r}"
        return None
    if vt == "list[string]":
        if isinstance(value, (str, bytes)) or not isinstance(value, list):
            return f"期望字符串列表，收到 {type(value).__name__}"
        if any(not isinstance(item, str) for item in value):
            return "list[string] 中存在非字符串元素"
        return None
    if vt == "list[object]":
        if not isinstance(value, list) or any(not isinstance(item, Mapping) for item in value):
            return "期望对象列表 list[object]"
        return None
    if vt == "object":
        if not isinstance(value, Mapping):
            return f"期望映射对象 object，收到 {type(value).__name__}"
        return None
    if vt == "string":
        if not isinstance(value, str):
            return f"期望字符串 string，收到 {type(value).__name__}"
        return None
    return f"未知或未注册的类型声明 type={vt!r}"


def _lint_special_cards_value(
    cards: Any, key: str, today: date
) -> list[LintViolation]:
    violations: list[LintViolation] = []
    if not cards:
        return violations
    if not isinstance(cards, list):
        return [
            LintViolation("lint_07_expired_special_card", key, "pilot.special_cards 必须为列表")
        ]
    for idx, card in enumerate(cards):
        if not isinstance(card, Mapping):
            violations.append(
                LintViolation(
                    "lint_07_expired_special_card", f"{key}[{idx}]", "特例卡必须为映射对象"
                )
            )
            continue
        owner_raw = card.get("owner_name")
        owner = owner_raw.strip() if isinstance(owner_raw, str) else ""
        review_dt = _parse_iso_date(card.get("review_by_date"))
        if not owner:
            violations.append(
                LintViolation(
                    "lint_07_expired_special_card",
                    f"{key}[{idx}]",
                    "特例卡缺少有效字符串维护人 owner_name",
                )
            )
        if review_dt is None:
            violations.append(
                LintViolation(
                    "lint_07_expired_special_card",
                    f"{key}[{idx}]",
                    "特例卡缺少合法复核日期 review_by_date",
                )
            )
        elif review_dt < today:
            violations.append(
                LintViolation(
                    "lint_07_expired_special_card",
                    f"{key}[{idx}]",
                    f"特例卡已过复核日期 {review_dt.isoformat()} < {today.isoformat()}",
                )
            )
    return violations


def derive_capability_bits(
    probe_facts: Mapping[str, Any],
    *,
    previous_bits: Mapping[str, str] | None = None,
    previous_manual_confirmed: Mapping[str, bool] | None = None,
    manual_upgrades: Mapping[str, str | tuple[str, str]] | None = None,
    allowed_signoff_owners: frozenset[str] | set[str] | None = None,
    available_evidence_refs: frozenset[str] | set[str] | None = None,
) -> dict[str, CapabilityState]:
    """按探针/体检事实自动推导按指标能力位（Fail-Closed 门禁 + 立即降级 + 授权签认滞回）。"""
    prev = dict(previous_bits or {})
    prev_manual = dict(previous_manual_confirmed or {})
    upgrades = dict(manual_upgrades or {})
    signoff_allow = frozenset(allowed_signoff_owners or ())
    evidences = frozenset(available_evidence_refs or ())

    data_complete = (
        True if "data_complete" not in probe_facts else (probe_facts.get("data_complete") is True)
    )
    raw_dirty = probe_facts.get("blocking_dirty_count")
    dirty_valid = (
        data_complete
        and isinstance(raw_dirty, int)
        and not isinstance(raw_dirty, bool)
        and raw_dirty >= 0
    )
    blocking_dirty = raw_dirty if dirty_valid else None

    raw_tax = probe_facts.get("tax_caliber")
    tax_norm = normalize_key(raw_tax) if isinstance(raw_tax, str) and raw_tax.strip() else ""

    cost_cov = _as_finite_float(probe_facts.get("main_sku_cost_coverage"))
    if cost_cov is not None and not (0.0 <= cost_cov <= 1.0):
        cost_cov = None

    expiry_cov = _as_finite_float(probe_facts.get("expiry_coverage"))
    if expiry_cov is not None and not (0.0 <= expiry_cov <= 1.0):
        expiry_cov = None

    active_terminals = probe_facts.get("active_terminal_90d_count")
    raw_fee = probe_facts.get("has_fee_ledger", False)
    has_fee_ledger = raw_fee is True
    raw_promo = probe_facts.get("promo_subsidy_signed_off", False)
    has_promo_signoff = raw_promo is True

    targets: list[tuple[str, str, str]] = []

    # 1. 毛利与倒挂能力位（严格白名单 + 阻断级脏点未体检即锁）
    if tax_norm not in _ALLOWED_TAX_CALIBERS:
        targets.append(("gross_margin", "locked", "税口径未签认或未对齐，毛利与倒挂暂停"))
    elif blocking_dirty is None:
        targets.append(("gross_margin", "locked", "缺少主数据阻断级脏点体检结论，毛利能力位锁定"))
    elif blocking_dirty > 0:
        targets.append(("gross_margin", "locked", f"存在 {blocking_dirty} 项阻断级主数据脏点"))
    elif cost_cov is None or cost_cov < 0.80:
        cov_txt = "缺失" if cost_cov is None else f"{cost_cov * 100:.1f}%"
        targets.append(("gross_margin", "locked", f"主销品成本覆盖率 {cov_txt}，低于 80% 门槛"))
    elif cost_cov < 0.95:
        targets.append(
            (
                "gross_margin",
                "partial",
                f"主销品成本覆盖率 {cost_cov * 100:.1f}%，缺成本品单列",
            )
        )
    else:
        targets.append(
            ("gross_margin", "ready", f"税口径统一且主销品成本覆盖 {cost_cov * 100:.1f}%")
        )

    # 2. 临期预警能力位
    if expiry_cov is None or expiry_cov <= 0.0:
        targets.append(("near_expiry_alert", "locked", "库存快照缺批次效期字段，待核效期"))
    elif expiry_cov < 0.80:
        targets.append(
            (
                "near_expiry_alert",
                "partial",
                f"批次效期覆盖 {expiry_cov * 100:.1f}%，仅对有效行预警",
            )
        )
    else:
        targets.append(("near_expiry_alert", "ready", f"批次效期覆盖 {expiry_cov * 100:.1f}%"))

    # 3. 终端分群基线能力位
    if (
        isinstance(active_terminals, bool)
        or not isinstance(active_terminals, int)
        or active_terminals < 0
    ):
        targets.append(("terminal_baseline", "locked", "缺 90 天去重有效终端数，终端基线停用"))
    elif active_terminals < 10:
        targets.append(
            (
                "terminal_baseline",
                "locked",
                f"90 天有效终端 {active_terminals} 家，低于最小样本门槛",
            )
        )
    elif active_terminals < 30:
        targets.append(
            ("terminal_baseline", "partial", f"90 天有效终端 {active_terminals} 家，样本偏小")
        )
    else:
        targets.append(("terminal_baseline", "ready", f"90 天去重有效终端 {active_terminals} 家"))

    # 4. 费用台账与毛利二能力位
    if not has_fee_ledger:
        targets.append(("fee_and_gp2", "locked", "未导入费用/返利台账，仅开放净额明细核对"))
    elif not has_promo_signoff:
        targets.append(("fee_and_gp2", "partial", "未签认活动补贴唯一归属，暂停自动毛利二汇总"))
    else:
        targets.append(("fee_and_gp2", "ready", "费用台账齐全且已签认补贴唯一归属"))

    states: dict[str, CapabilityState] = {}
    for metric, target, reason in targets:
        approver_raw = upgrades.get(metric)
        approver = ""
        ev_ref = ""
        if isinstance(approver_raw, tuple) and len(approver_raw) == 2:
            a0, e0 = approver_raw
            approver = a0.strip() if isinstance(a0, str) else ""
            ev_ref = e0.strip() if isinstance(e0, str) else ""
        elif isinstance(approver_raw, str):
            approver = approver_raw.strip()

        # Fable P1-1：人工升级签认人必须命中 allowed_signoff_owners 白名单（带凭据时同验白名单）
        approver_authorized = bool(approver) and (approver in signoff_allow) and (
            not ev_ref or ev_ref in evidences
        )

        if metric in prev:
            raw_old = prev[metric]
            # 脏 previous_bits（含 list/dict 等不可哈希容器）一律按最严 locked 处理
            old = raw_old if isinstance(raw_old, str) and raw_old in _CAPABILITY_RANK else "locked"
            old_rank = _CAPABILITY_RANK[old]
            new_rank = _CAPABILITY_RANK[target]
            if new_rank < old_rank:
                # 实际降级立即清零人工签认痕迹
                states[metric] = CapabilityState(metric, target, reason, manual_confirmed=False)
            elif new_rank == old_rank:
                # Fable P1-6 & Slice B P2：稳态 ready 仅保留既往锁显式签认值，缺省 False
                keep_confirmed = (
                    bool(prev_manual.get(metric, False)) if target == "ready" else False
                )
                states[metric] = CapabilityState(
                    metric, target, reason, manual_confirmed=keep_confirmed
                )
            elif approver_authorized:
                states[metric] = CapabilityState(
                    metric, target, f"{reason}（已由 {approver} 确认升级）", manual_confirmed=True
                )
            else:
                extra = "（签认人未在授权名单内）" if approver else ""
                states[metric] = CapabilityState(
                    metric,
                    old,
                    f"已具备条件，待授权人工确认升级{extra}（原状态：{old}，候选：{target}）",
                    manual_confirmed=False,
                )
        else:
            # 冷启动：要达到 ready 同样须经授权名单内人工首签，否则最高停在 partial
            if target == "ready" and not approver_authorized:
                extra = "（签认人未在授权名单内）" if approver else ""
                states[metric] = CapabilityState(
                    metric,
                    "partial",
                    f"{reason}（首次达标，待授权人工确认升级至 ready{extra}）",
                    manual_confirmed=False,
                )
            elif target == "ready" and approver_authorized:
                states[metric] = CapabilityState(
                    metric,
                    target,
                    f"{reason}（已由 {approver} 首次签认启用）",
                    manual_confirmed=True,
                )
            else:
                states[metric] = CapabilityState(metric, target, reason, manual_confirmed=False)
    return states


def run_config_lint(
    candidates: Sequence[ConfigCandidate],
    *,
    registry: ParamRegistry | None = None,
    as_of_date: date | None = None,
    previous_lock: Mapping[str, Any] | None = None,
    capability_bits: Mapping[str, str] | None = None,
    requested_capabilities: Mapping[str, Sequence[str]] | None = None,
    available_evidence_refs: frozenset[str] | set[str] | None = None,
    allowed_signoff_owners: frozenset[str] | set[str] | None = None,
    disable_safety_floor: bool = False,
) -> list[LintViolation]:
    """执行全部 8 条 Config Lint 静态阻断检查。"""
    reg = registry or load_param_registry()
    today = as_of_date or date.today()
    violations: list[LintViolation] = []
    evidences = frozenset(available_evidence_refs or ())
    signoff_allow = frozenset(allowed_signoff_owners or ())

    # lint_05_dead_config + 注册表 safe_default 安全底线检查
    for reg_spec in reg.params.values():
        if not _is_valid_consumer(reg_spec.consumer, activation_wave=reg_spec.activation_wave):
            violations.append(
                LintViolation(
                    "lint_05_dead_config",
                    reg_spec.key,
                    f"未声明有效代码消费路径 consumer={reg_spec.consumer!r}",
                )
            )
        # 注册表内 never_guess 参数的 safe_default 必须为 None（防静默猜测）
        reg_leaf = reg_spec.key.split(".")[-1]
        if (
            reg_spec.key in NEVER_GUESS_PARAM_KEYS or reg_leaf in NEVER_GUESS_FIELDS
        ) and reg_spec.safe_default is not None:
            violations.append(
                LintViolation(
                    "lint_08_never_guess_populated",
                    reg_spec.key,
                    "注册表 never_guess 参数 safe_default 不得为非 null: "
                    f"{reg_spec.safe_default!r}",
                )
            )
        if reg_spec.key == "pilot.special_cards" and reg_spec.safe_default:
            violations.extend(
                _lint_special_cards_value(reg_spec.safe_default, reg_spec.key, today)
            )

    for fam, count in reg.behavior_family_counts().items():
        if count > MAX_PARAMS_PER_BEHAVIOR_FAMILY:
            violations.append(
                LintViolation(
                    "lint_05_dead_config",
                    f"behavior_family:{fam}",
                    f"行为族 {fam} 进代码参数数 {count} 超过上限 {MAX_PARAMS_PER_BEHAVIOR_FAMILY}",
                )
            )

    # lint_04_safety_regression: 尝试关闭 6 项资金安全带直接阻断
    if disable_safety_floor:
        violations.append(
            LintViolation(
                "lint_04_safety_regression",
                "safety_floor_invariants",
                "禁止关闭 6 项不可降级资金安全带",
            )
        )

    by_key: dict[str, list[ConfigCandidate]] = {}
    for cand in candidates:
        by_key.setdefault(cand.key, []).append(cand)

        if "safety" in normalize_key(cand.key) and _is_disabling_safety_value(cand.value):
            violations.append(
                LintViolation(
                    "lint_04_safety_regression",
                    cand.key,
                    "禁止尝试关闭或削弱 6 项资金安全带",
                )
            )
            continue

        # lint_01_unregistered_key
        spec = reg.get(cand.key)
        if spec is None:
            violations.append(
                LintViolation(
                    "lint_01_unregistered_key",
                    cand.key,
                    f"参数 {cand.key!r} 未在 param_registry_v2.yaml 登记（来源：{cand.source}）",
                )
            )
            continue

        # lint_02_layer_violation：外部候选严禁冒充 L6 平台默认层，必须精确命中 writable_by
        if cand.layer not in PRECEDENCE_LAYERS:
            violations.append(
                LintViolation(
                    "lint_02_layer_violation",
                    cand.key,
                    f"未知优先级层 {cand.layer!r}（来源：{cand.source}）",
                )
            )
        elif cand.layer != spec.writable_by:
            violations.append(
                LintViolation(
                    "lint_02_layer_violation",
                    cand.key,
                    f"层 {cand.layer} 越权改写仅允许 {spec.writable_by} 写入的参数"
                    f"（来源：{cand.source}）",
                )
            )

        # 类型与枚举强校验
        type_err = _validate_value_type(spec, cand.value)
        if type_err is not None:
            violations.append(
                LintViolation("lint_02_layer_violation", cand.key, f"类型非法：{type_err}")
            )

        # 数值范围越界校验
        if spec.value_range is not None and cand.value is not None:
            fv = _as_finite_float(cand.value)
            lo, hi = spec.value_range
            if fv is None or not (lo <= fv <= hi):
                violations.append(
                    LintViolation(
                        "lint_02_layer_violation",
                        cand.key,
                        f"参数值 {cand.value!r} 超出允许范围 [{lo}, {hi}]",
                    )
                )

        # expression.role_knobs 字段类型强校验（防 int("三") 或 int(None) 崩溃）
        if cand.key == "expression.role_knobs" and isinstance(cand.value, Mapping):
            for bk in ("daily_push_cap", "weekly_data_hygiene_tip_limit"):
                if bk in cand.value:
                    bv = cand.value[bk]
                    if isinstance(bv, bool) or not isinstance(bv, int) or bv < 0:
                        violations.append(
                            LintViolation(
                                "lint_02_layer_violation",
                                f"{cand.key}.{bk}",
                                f"预算配额必须为非负整数，收到 {bv!r}",
                            )
                        )

        # lint_04_safety_regression: 沙盘角色越权 & LLM 出网禁列缩减
        if cand.key == "sandbox.allowed_roles":
            roles = _to_norm_str_set(cand.value)
            if roles is None or not roles.issubset(ALLOWED_SANDBOX_ROLES):
                violations.append(
                    LintViolation(
                        "lint_04_safety_regression",
                        cand.key,
                        f"沙盘角色 {cand.value!r} 越权超出平台锁死范围 "
                        f"{sorted(ALLOWED_SANDBOX_ROLES)}",
                    )
                )

        if cand.key == "security.egress_deny_llm":
            proposed = _to_norm_str_set(cand.value)
            if proposed is None:
                violations.append(
                    LintViolation(
                        "lint_04_safety_regression",
                        cand.key,
                        "security.egress_deny_llm 必须为非空字符串列表",
                    )
                )
            else:
                platform_norm = {normalize_key(k) for k in PLATFORM_IMMUTABLE_LLM_DENY}
                lost_platform = sorted(platform_norm - proposed)
                if lost_platform:
                    violations.append(
                        LintViolation(
                            "lint_04_safety_regression",
                            cand.key,
                            f"LLM 禁列缺失平台不可削减项: {lost_platform}",
                        )
                    )
                if previous_lock is not None:
                    prev_entry = (previous_lock.get("effective_entries") or {}).get(cand.key)
                    if isinstance(prev_entry, Mapping):
                        prev_vals = _to_norm_str_set(prev_entry.get("effective_value"))
                        if prev_vals is None:
                            violations.append(
                                LintViolation(
                                    "lint_04_safety_regression",
                                    cand.key,
                                    "上一锁文件 security.egress_deny_llm 异常，拒绝跳过单调校验",
                                )
                            )
                        else:
                            lost_prev = sorted(prev_vals - proposed)
                            if lost_prev:
                                violations.append(
                                    LintViolation(
                                        "lint_04_safety_regression",
                                        cand.key,
                                        f"LLM 禁列相对上一锁文件发生缩减: {lost_prev}",
                                    )
                                )

        # lint_07_expired_special_card
        if cand.key == "pilot.special_cards" and cand.value is not None:
            violations.extend(_lint_special_cards_value(cand.value, cand.key, today))

        # lint_08_never_guess_populated：强制核验凭据是否在白名单或签认人是否在授权名单
        key_leaf = cand.key.split(".")[-1]
        is_never_guess = cand.key in NEVER_GUESS_PARAM_KEYS or key_leaf in NEVER_GUESS_FIELDS
        if is_never_guess and cand.value is not None:
            if isinstance(cand.value, str) and not cand.value.strip():
                violations.append(
                    LintViolation(
                        "lint_08_never_guess_populated",
                        cand.key,
                        "never_guess 参数不允许填入空白字符串",
                    )
                )
            ev_ref = (cand.evidence_ref or "").strip() if isinstance(cand.evidence_ref, str) else ""
            owner = (
                (cand.signoff_owner or "").strip() if isinstance(cand.signoff_owner, str) else ""
            )
            ev_verified = bool(ev_ref) and (ev_ref in evidences)
            owner_verified = bool(owner) and (owner in signoff_allow)
            if not (ev_verified or owner_verified):
                violations.append(
                    LintViolation(
                        "lint_08_never_guess_populated",
                        cand.key,
                        f"never_guess 参数缺少已登记的书面凭据（evidence_ref={ev_ref!r}）"
                        f"或已授权签认人（signoff_owner={owner!r}）",
                    )
                )

    # lint_03_same_layer_conflict: 同层 explicit_set 存在不同候选值
    for key, cands in by_key.items():
        key_spec = reg.get(key)
        if key_spec is None or key_spec.merge_op != "explicit_set":
            continue
        by_layer: dict[str, list[ConfigCandidate]] = {}
        for c in cands:
            by_layer.setdefault(c.layer, []).append(c)
        for layer, layer_cands in by_layer.items():
            if len(layer_cands) < 2:
                continue
            first = layer_cands[0]
            for other in layer_cands[1:]:
                if not _canonical_eq(first.value, other.value):
                    violations.append(
                        LintViolation(
                            "lint_03_same_layer_conflict",
                            key,
                            f"同层 {layer} 冲突（explicit_set）："
                            f"{first.source}={first.value!r} vs {other.source}={other.value!r}",
                        )
                    )

    # lint_06_unsatisfied_requires: 启用指标/原语/策略卡时白名单校验能力位与书面凭据
    if requested_capabilities:
        caps = capability_bits or {}
        for target_name, reqs in requested_capabilities.items():
            for req in reqs:
                if req.startswith("evidence:"):
                    ev_id = req.split(":", 1)[1]
                    if ev_id not in evidences:
                        violations.append(
                            LintViolation(
                                "lint_06_unsatisfied_requires",
                                target_name,
                                f"启用 {target_name} 缺少书面凭据 {ev_id}",
                            )
                        )
                else:
                    status = caps.get(req)
                    if status not in ("ready", "partial"):
                        violations.append(
                            LintViolation(
                                "lint_06_unsatisfied_requires",
                                target_name,
                                f"启用 {target_name} 所需能力位 {req} 状态非法或未开启"
                                f"（当前：{status!r}）",
                            )
                        )

    return violations


def _merge_values(spec: ParamSpec, values: list[Any]) -> Any:
    op = spec.merge_op
    if op not in VALID_MERGE_OPS:
        raise ValueError(f"未知合并算子: {op}")

    if op == "explicit_set":
        return values[0]

    if op == "strictest_bool_true":
        non_null_bools = [v for v in values if v is not None]
        if not non_null_bools:
            return None
        for v in non_null_bools:
            if not isinstance(v, bool):
                raise ValueError(f"strictest_bool_true 仅接受原生 bool，收到 {v!r}")
        return any(non_null_bools)

    if op == "union":
        if spec.key == "pilot.special_cards":
            seen: list[Any] = []
            seen_keys: set[str] = set()
            for v in values:
                items = v if isinstance(v, list) else [v]
                for item in items:
                    sig = json.dumps(item, sort_keys=True, ensure_ascii=False, default=repr)
                    if sig not in seen_keys:
                        seen_keys.add(sig)
                        seen.append(item)
            return seen
        merged_strs: set[str] = set()
        if spec.key == "security.egress_deny_llm":
            merged_strs.update(PLATFORM_IMMUTABLE_LLM_DENY)
        for v in values:
            if isinstance(v, (list, set, frozenset, tuple)):
                for item in v:
                    if isinstance(item, str):
                        merged_strs.add(item)
        return sorted(merged_strs)

    if op == "min_budget":
        merged_dict: dict[str, Any] = dict(_DEFAULT_ROLE_KNOBS)
        for v in values:
            if not isinstance(v, Mapping):
                continue
            for k, val in v.items():
                if k in ("daily_push_cap", "weekly_data_hygiene_tip_limit"):
                    if isinstance(val, bool) or not isinstance(val, int):
                        raise ValueError(f"min_budget 键 {k} 须为整数，收到 {val!r}")
                    cap = _MAX_DAILY_PUSH_CAP if k == "daily_push_cap" else _MAX_WEEKLY_HYGIENE_TIP
                    clamped = max(0, min(val, cap))
                    merged_dict[k] = min(int(merged_dict[k]), clamped)
                elif isinstance(val, str) and val.strip():
                    merged_dict[k] = val
        return merged_dict

    if op == "strictest_threshold":
        non_null = [v for v in values if v is not None]
        if not non_null:
            return None
        direction = spec.strict_direction
        if all(isinstance(v, Mapping) for v in non_null):
            out: dict[str, Any] = dict(non_null[0])
            for m in non_null[1:]:
                for k, val in m.items():
                    if k in _EXPIRY_KEYS_MAX_STRICT and _as_finite_float(val) is not None:
                        cur = _as_finite_float(out.get(k))
                        fv = float(val)
                        out[k] = max(cur, fv) if cur is not None else fv
                    elif k == "days_tiers" and isinstance(val, list):
                        cur_tiers = out.get(k)
                        new_tiers = [int(x) for x in val]
                        if isinstance(cur_tiers, list):
                            old_tiers = [int(x) for x in cur_tiers]
                            # 长度不等时取并集最高前 N 档（更早预警），不依赖顺序覆盖
                            if len(old_tiers) == len(new_tiers):
                                out[k] = [
                                    max(a, b) for a, b in zip(old_tiers, new_tiers, strict=True)
                                ]
                            else:
                                out[k] = sorted(
                                    set(old_tiers) | set(new_tiers), reverse=True
                                )[: max(len(old_tiers), len(new_tiers))]
                        else:
                            out[k] = new_tiers
                    else:
                        out.setdefault(k, val)
            return out
        valid_nums = [n for n in (_as_finite_float(v) for v in non_null) if n is not None]
        if not valid_nums:
            return non_null[0]
        res = max(valid_nums) if direction == "max" else min(valid_nums)
        return int(res) if spec.value_type == "integer" else res

    return values[0]


def _compute_lock_hash(
    *,
    tenant_id: str,
    schema_version: str,
    effective_entries: Mapping[str, Any],
    capability_bits: Mapping[str, str],
    capability_manual_confirmed: Mapping[str, bool],
    safety_floor_enabled: Sequence[str],
) -> str:
    hash_payload = {
        "tenant_id": tenant_id,
        "schema_version": schema_version,
        "effective_entries": effective_entries,
        "capability_bits": dict(sorted(capability_bits.items())),
        "capability_manual_confirmed": dict(sorted(capability_manual_confirmed.items())),
        "safety_floor_enabled": list(safety_floor_enabled),
    }
    canonical = json.dumps(hash_payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compile_config(
    tenant_id: str,
    candidates: Sequence[ConfigCandidate],
    *,
    registry: ParamRegistry | None = None,
    probe_facts: Mapping[str, Any] | None = None,
    previous_bits: Mapping[str, str] | None = None,
    manual_upgrades: Mapping[str, str] | None = None,
    previous_lock: Mapping[str, Any] | None = None,
    requested_capabilities: Mapping[str, Sequence[str]] | None = None,
    available_evidence_refs: frozenset[str] | set[str] | None = None,
    allowed_signoff_owners: frozenset[str] | set[str] | None = None,
    as_of_date: date | None = None,
    disable_safety_floor: bool = False,
) -> CompiledConfig:
    """运行 8 条 Config Lint 并将候选配置编译为确定性 `CompiledConfig`。"""
    if not _TENANT_ID_RE.fullmatch(tenant_id) or ".." in tenant_id:
        raise ValueError(f"非法 tenant_id（仅允许安全租户标识字符且不得含 ..）: {tenant_id!r}")

    reg = registry or load_param_registry()
    effective_previous_bits = previous_bits
    if (
        effective_previous_bits is None
        and isinstance(previous_lock, Mapping)
        and isinstance(previous_lock.get("capability_bits"), Mapping)
    ):
        effective_previous_bits = previous_lock.get("capability_bits")
    prev_manual_confirmed = (
        previous_lock.get("capability_manual_confirmed")
        if isinstance(previous_lock, Mapping)
        and isinstance(previous_lock.get("capability_manual_confirmed"), Mapping)
        else None
    )
    cap_details = (
        derive_capability_bits(
            probe_facts,
            previous_bits=effective_previous_bits,
            previous_manual_confirmed=prev_manual_confirmed,
            manual_upgrades=manual_upgrades,
            allowed_signoff_owners=allowed_signoff_owners,
            available_evidence_refs=available_evidence_refs,
        )
        if probe_facts is not None
        else {}
    )
    cap_bits = {k: v.status for k, v in cap_details.items()}

    violations = run_config_lint(
        candidates,
        registry=reg,
        as_of_date=as_of_date,
        previous_lock=previous_lock,
        capability_bits=cap_bits,
        requested_capabilities=requested_capabilities,
        available_evidence_refs=available_evidence_refs,
        allowed_signoff_owners=allowed_signoff_owners,
        disable_safety_floor=disable_safety_floor,
    )
    if violations:
        raise ConfigLintError(violations)

    grouped: dict[str, list[ConfigCandidate]] = {}
    for cand in candidates:
        grouped.setdefault(cand.key, []).append(cand)

    effective_entries: dict[str, dict[str, Any]] = {}
    for key in sorted(reg.params):
        spec = reg.params[key]
        cands = grouped.get(key, [])
        if not cands:
            eff_val = spec.safe_default
            if key == "security.egress_deny_llm":
                base_set = set(spec.safe_default or []) | set(PLATFORM_IMMUTABLE_LLM_DENY)
                eff_val = sorted(base_set)
            effective_entries[key] = {
                "key": key,
                "effective_value": eff_val,
                "winning_layer": "L6_platform_default",
                "source_file_and_question_id": "platform_default",
                "overridden_candidates": [],
                "signoff_owner": None,
            }
            continue

        sorted_cands = sorted(cands, key=lambda c: PRECEDENCE_LAYERS[c.layer])
        top_rank = PRECEDENCE_LAYERS[sorted_cands[0].layer]
        winners = [c for c in sorted_cands if PRECEDENCE_LAYERS[c.layer] == top_rank]
        overridden = [c for c in sorted_cands if PRECEDENCE_LAYERS[c.layer] > top_rank]

        if spec.merge_op == "explicit_set":
            eff_val = winners[0].value
        else:
            merge_inputs = [c.value for c in winners]
            if spec.safe_default is not None:
                merge_inputs.append(spec.safe_default)
            eff_val = _merge_values(spec, merge_inputs)

        sources = sorted({c.source for c in winners})
        signoff = next((c.signoff_owner for c in winners if c.signoff_owner), None)
        effective_entries[key] = {
            "key": key,
            "effective_value": eff_val,
            "winning_layer": winners[0].layer,
            "source_file_and_question_id": ", ".join(sources),
            "overridden_candidates": [
                {"layer": c.layer, "source": c.source, "value": c.value} for c in overridden
            ],
            "signoff_owner": signoff,
        }

    # Codex P1-7 & Fable P1-2：对最终配置强制做跨锁单调性校验（防省略候选静默撤销历史禁列）
    if previous_lock is not None:
        prev_entries = previous_lock.get("effective_entries")
        if isinstance(prev_entries, Mapping):
            prev_deny_entry = prev_entries.get("security.egress_deny_llm")
            if isinstance(prev_deny_entry, Mapping):
                prev_vals = _to_norm_str_set(prev_deny_entry.get("effective_value"))
                cur_vals = _to_norm_str_set(
                    (effective_entries.get("security.egress_deny_llm") or {}).get("effective_value")
                )
                if prev_vals is None or cur_vals is None:
                    raise ConfigLintError(
                        [
                            LintViolation(
                                "lint_04_safety_regression",
                                "security.egress_deny_llm",
                                "上一锁文件或当前生效 LLM 禁列格式异常，阻断编译",
                            )
                        ]
                    )
                lost_after_merge = sorted(prev_vals - cur_vals)
                if lost_after_merge:
                    raise ConfigLintError(
                        [
                            LintViolation(
                                "lint_04_safety_regression",
                                "security.egress_deny_llm",
                                f"省略候选项或合并后导致历史 LLM 禁列缩减: {lost_after_merge}",
                            )
                        ]
                    )

    manual_flags = {k: v.manual_confirmed for k, v in cap_details.items()}
    config_hash = _compute_lock_hash(
        tenant_id=tenant_id,
        schema_version=reg.schema_version,
        effective_entries=effective_entries,
        capability_bits=cap_bits,
        capability_manual_confirmed=manual_flags,
        safety_floor_enabled=reg.safety_floor_ids,
    )

    return CompiledConfig(
        tenant_id=tenant_id,
        effective_entries=effective_entries,
        capability_bits=cap_bits,
        config_hash=config_hash,
        safety_floor_enabled=reg.safety_floor_ids,
        capability_details=cap_details,
    )


def write_lock_file(
    compiled: CompiledConfig, out_dir: Path, *, schema_version: str = "2.1.0-frozen"
) -> Path:
    """将编译结果落盘为 `<out_dir>/effective_config.lock.yaml`。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    lock_path = out_dir / "effective_config.lock.yaml"
    manual_flags = {k: v.manual_confirmed for k, v in compiled.capability_details.items()}
    doc = {
        "tenant_id": compiled.tenant_id,
        "schema_version": schema_version,
        "config_hash": compiled.config_hash,
        "safety_floor_enabled": list(compiled.safety_floor_enabled),
        "capability_bits": dict(sorted(compiled.capability_bits.items())),
        "capability_manual_confirmed": dict(sorted(manual_flags.items())),
        "effective_entries": compiled.effective_entries,
    }
    lock_path.write_text(
        yaml.safe_dump(doc, allow_unicode=True, sort_keys=True),
        encoding="utf-8",
    )
    return lock_path


def load_v2_config_or_none(
    tenant_dir: Path, *, allowed_root: Path | None = None
) -> dict[str, Any] | None:
    """读取并校验 V2 锁文件完整性；缺失、越界、符号链接或哈希被篡改时返回 `None`。"""
    lock_path = tenant_dir / "effective_config.lock.yaml"
    if lock_path.is_symlink() or not lock_path.is_file():
        return None
    if allowed_root is not None:
        resolved_root = allowed_root.resolve()
        resolved_lock = lock_path.resolve()
        if not resolved_lock.is_relative_to(resolved_root):
            return None
    loaded = yaml.safe_load(lock_path.read_text(encoding="utf-8-sig"))
    if not isinstance(loaded, dict):
        return None
    stored_hash = loaded.get("config_hash")
    if not isinstance(stored_hash, str):
        return None
    sf_loaded = loaded.get("safety_floor_enabled")
    if not isinstance(sf_loaded, list) or not set(SAFETY_FLOOR_IDS).issubset(set(sf_loaded)):
        return None
    recomputed = _compute_lock_hash(
        tenant_id=str(loaded.get("tenant_id") or ""),
        schema_version=str(loaded.get("schema_version") or "2.1.0-frozen"),
        effective_entries=loaded.get("effective_entries") or {},
        capability_bits=loaded.get("capability_bits") or {},
        capability_manual_confirmed=loaded.get("capability_manual_confirmed") or {},
        safety_floor_enabled=sf_loaded,
    )
    if recomputed != stored_hash:
        return None
    return loaded


_CAPABILITY_LABELS: dict[str, str] = {
    "gross_margin": "毛利与单品倒挂分析",
    "near_expiry_alert": "短保临期库存预警",
    "terminal_baseline": "终端分群与基线对比",
    "fee_and_gp2": "费用台账与毛利二汇总",
}
_STATUS_LABELS: dict[str, str] = {
    "ready": "当前可用",
    "partial": "部分可用（缺失项单列披露）",
    "locked": "暂不启用（待补数据凭据）",
}


def _sanitize_md_text(raw: str) -> str:
    """单行化 + 转义反引号 + NFKC 归一后剔除任何 M1-M4 / D1-D4 评级字样（不伤 SKU 编码）。"""
    normalized = unicodedata.normalize("NFKC", raw)
    single_line = re.sub(r"[\r\n]+", " ", normalized).replace("`", "'").strip()
    return _GRADE_TOKEN_RE.sub("", single_line)


def _entry_visible_to_role(key: str, role: str) -> bool:
    if role in _MANAGEMENT_ROLES:
        return True
    return not key.startswith(("finance.", "security.", "sandbox."))


def render_explanation_sheet(
    compiled: CompiledConfig,
    role: str,
    todo_items: list[dict[str, Any]] | None = None,
) -> str:
    """自动生成按岗位裁剪的《生效参数解释单_<role>.md》。

    硬约束：对外严禁出现 M1-M4 / D1-D4（含大小写/全角/分隔符变体）评级字样，防 Markdown 注入。
    """
    clean_role = _sanitize_md_text(role)
    clean_tenant = _sanitize_md_text(compiled.tenant_id)
    is_mgmt = role in _MANAGEMENT_ROLES
    lines: list[str] = [
        f"# 生效参数解释单（岗位：{clean_role}）",
        "",
        f"- 试点单元：`{clean_tenant}`",
        f"- 生效配置指纹：`{compiled.config_hash[:16]}`",
        f"- 资金安全带：{len(compiled.safety_floor_enabled)} 项常开，任何表达旋钮不可关闭",
        "",
        "## 一、当前可用能力",
    ]
    if compiled.capability_bits:
        for metric, status in sorted(compiled.capability_bits.items()):
            if not is_mgmt and metric in ("gross_margin", "fee_and_gp2"):
                continue
            label = _CAPABILITY_LABELS.get(metric, metric)
            state_txt = _STATUS_LABELS.get(status, status)
            detail = compiled.capability_details.get(metric)
            reason = f"（{_sanitize_md_text(detail.reason)}）" if (detail and is_mgmt) else ""
            lines.append(f"- {label}：{state_txt}{reason}")
    else:
        lines.append("- 当前按基础确定性查单与 6 项资金安全带运行")

    lines.extend(["", "## 二、生效口径与依据数据"])
    shown_entries = 0
    for key in sorted(compiled.effective_entries):
        if not _entry_visible_to_role(key, role):
            continue
        entry = compiled.effective_entries[key]
        if entry.get("effective_value") is None:
            continue
        src = _sanitize_md_text(str(entry.get("source_file_and_question_id") or "platform_default"))
        owner = entry.get("signoff_owner")
        owner_txt = (
            f"，签认人：{_sanitize_md_text(str(owner))}" if (owner and is_mgmt) else ""
        )
        lines.append(f"- `{key}`：来源 `{src}`{owner_txt}")
        shown_entries += 1
    if shown_entries == 0:
        lines.append("- 当前岗位无额外自定义参数，按平台保守默认运行")

    lines.extend(["", "## 三、待补数据项（按补齐价值排序）"])
    sorted_todos = sorted(
        todo_items or [],
        key=lambda item: float(item.get("affected_amount_cents") or item.get("value") or 0),
        reverse=True,
    )
    if sorted_todos:
        for idx, item in enumerate(sorted_todos, start=1):
            raw_title = str(item.get("title") or item.get("detail") or item.get("item") or "待核项")
            title = _sanitize_md_text(raw_title)
            amt = item.get("affected_amount_cents")
            suffix = (
                f"（涉及金额 {int(amt) / 100:.2f} 元）" if (amt is not None and is_mgmt) else ""
            )
            lines.append(f"{idx}. {title}{suffix}")
    else:
        lines.append("1. 当前无高优先级待补数据项。")

    return "\n".join(lines) + "\n"
