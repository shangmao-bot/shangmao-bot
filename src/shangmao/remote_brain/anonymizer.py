"""远端大脑会话级匿名映射、契约白名单出网强检与本地常识/Verifier 2.0 复核（V22-WO-03）。

严格落实审计整改要点：
1. 出网走契约 JSON Schema 白名单（additionalProperties=false）+ DataEgressGuard(REMOTE_BRAIN)；
2. 序列化后的真实 HTTP Body 二次扫描：0 真实店名/品名、0 手机、0 经纬度、0 成本/毛利率/_cents；
3. 云端回包本地常识核验（匿名 ID 归属本次映射、0<=r<=m<=N<=上传店数、缺货不得强推、零金额）
   并经 Verifier 2.0 校验渲染文案。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from shangmao.llm.verifier import verify_text
from shangmao.remote_brain.templates import render_template_zh, template_static_day_literals
from shangmao.security.egress import (
    PLATFORM_DERIVED_COST_KEYS,
    PLATFORM_IMMUTABLE_LLM_DENY,
    REMOTE_BRAIN_EXTRA_DENY,
    DataEgressGuard,
    EgressContext,
    EgressPolicy,
    normalize_key,
)

_CONTRACTS_DIR = Path(__file__).resolve().parent / "contracts"
CONTRACT_SCHEMA_PATH = _CONTRACTS_DIR / "remote_brain_v1.schema.json"
CONTRACT_SHA256_PATH = _CONTRACTS_DIR / "remote_brain_v1.sha256"

_PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[\s\-]?)?1[3-9]\d[\s\-]?\d{4}[\s\-]?\d{4}(?!\d)")
_COORD_RE = re.compile(
    r"(?:1[0-3]\d\.\d{4,}\s*[,，\s]\s*[1-5]\d\.\d{4,}|[1-5]\d\.\d{4,}\s*[,，\s]\s*1[0-3]\d\.\d{4,})"
)
_FORBIDDEN_OUTBOUND_KEYS: frozenset[str] = frozenset(
    normalize_key(k)
    for k in (
        PLATFORM_IMMUTABLE_LLM_DENY
        | set(PLATFORM_DERIVED_COST_KEYS)
        | REMOTE_BRAIN_EXTRA_DENY
    )
)
_FORBIDDEN_INBOUND_KEYS: frozenset[str] = frozenset(
    {
        "w_loc_score",
        "w_loc_weight",
        "w_loc_matrix",
        "affinity_matrix",
        "formula_weights",
        "unit_cost_cents",
        "cost_amount_cents",
        "book_value_cents",
        "gross_profit_one_cents",
        "gross_margin_rate",
    }
)


class RemoteBrainEgressError(ValueError):
    """出网载荷违反白名单或包含敏感字段/真名，Fail-Closed 拦截发送。"""


class RemoteBrainResponseError(ValueError):
    """云端回包未通过本地常识边界校验或 Verifier 2.0 复核，触发降级。"""


_FROZEN_SCHEMA_CACHE: dict[str, Any] | None = None
_FROZEN_SCHEMA_CACHE_KEY: tuple[str, str] | None = None


def _clear_frozen_contract_schema_cache() -> None:
    global _FROZEN_SCHEMA_CACHE, _FROZEN_SCHEMA_CACHE_KEY
    _FROZEN_SCHEMA_CACHE = None
    _FROZEN_SCHEMA_CACHE_KEY = None


def _load_and_verify_frozen_contract() -> tuple[dict[str, Any], str]:
    """读取并按冻结契约 SHA-256 强校验；缺失/篡改一律抛 RemoteBrainEgressError 阻断出网。"""
    global _FROZEN_SCHEMA_CACHE, _FROZEN_SCHEMA_CACHE_KEY
    try:
        raw_text = CONTRACT_SCHEMA_PATH.read_text(encoding="utf-8")
    except Exception as exc:
        raise RemoteBrainEgressError("冻结契约 schema 文件缺失或不可读") from exc
    try:
        expected = CONTRACT_SHA256_PATH.read_text(encoding="utf-8").strip()
    except Exception as exc:
        raise RemoteBrainEgressError("冻结契约 SHA-256 校验文件缺失或不可读") from exc
    if not expected:
        raise RemoteBrainEgressError("冻结契约 SHA-256 校验文件为空")
    try:
        schema = json.loads(raw_text)
    except Exception as exc:
        raise RemoteBrainEgressError("remote_brain_v1.schema.json 格式非法") from exc
    if not isinstance(schema, dict):
        raise RemoteBrainEgressError("remote_brain_v1.schema.json 格式非法")
    canonical = json.dumps(schema, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    actual = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if actual != expected:
        raise RemoteBrainEgressError(f"冻结契约哈希不一致: actual={actual} != expected={expected}")
    cache_key = (raw_text, expected)
    if cache_key == _FROZEN_SCHEMA_CACHE_KEY and _FROZEN_SCHEMA_CACHE is not None:
        return _FROZEN_SCHEMA_CACHE, actual
    _FROZEN_SCHEMA_CACHE = schema
    _FROZEN_SCHEMA_CACHE_KEY = cache_key
    return schema, actual


def load_frozen_contract_schema() -> dict[str, Any]:
    schema, _actual = _load_and_verify_frozen_contract()
    return schema


def verify_frozen_contract_hash() -> str:
    _schema, actual = _load_and_verify_frozen_contract()
    return actual


# 兼容既有测试/调用方对旧 lru_cache 接口的 cache_clear 清理
load_frozen_contract_schema.cache_clear = _clear_frozen_contract_schema_cache  # type: ignore[attr-defined]


class SessionAnonMap:
    """单次会话随机匿名映射表（仅驻内存，跨请求不复用，严禁落盘或落日志）。"""

    def __init__(self) -> None:
        self._store_to_anon: dict[int, str] = {}
        self._anon_to_store: dict[str, tuple[int, str]] = {}
        self._sku_to_anon: dict[int, str] = {}
        self._anon_to_sku: dict[str, tuple[int, str]] = {}
        self._grid_to_anon: dict[str, str] = {}
        self._anon_to_grid: dict[str, str] = {}
        self._prospect_to_anon: dict[str, str] = {}
        self._anon_to_prospect: dict[str, tuple[str, str]] = {}
        self._brand_to_anon: dict[str, str] = {}
        self._sensitive_names: set[str] = set()

    def register_store(self, customer_id: int, real_name: str) -> str:
        if customer_id in self._store_to_anon:
            return self._store_to_anon[customer_id]
        anon = f"S_{secrets.token_hex(4)}"
        self._store_to_anon[customer_id] = anon
        self._anon_to_store[anon] = (customer_id, real_name)
        if len(real_name.strip()) >= 2:
            self._sensitive_names.add(real_name.strip())
        return anon

    def register_sku(self, product_id: int, real_name: str) -> str:
        if product_id in self._sku_to_anon:
            return self._sku_to_anon[product_id]
        anon = f"P_{secrets.token_hex(4)}"
        self._sku_to_anon[product_id] = anon
        self._anon_to_sku[anon] = (product_id, real_name)
        if len(real_name.strip()) >= 2:
            self._sensitive_names.add(real_name.strip())
        return anon

    def register_grid(self, grid_key: str) -> str:
        if grid_key in self._grid_to_anon:
            return self._grid_to_anon[grid_key]
        anon = f"G_{secrets.token_hex(4)}"
        self._grid_to_anon[grid_key] = anon
        self._anon_to_grid[anon] = grid_key
        return anon

    def register_prospect(self, prospect_id: str, real_name: str) -> str:
        if prospect_id in self._prospect_to_anon:
            return self._prospect_to_anon[prospect_id]
        anon = f"PR_{secrets.token_hex(4)}"
        self._prospect_to_anon[prospect_id] = anon
        self._anon_to_prospect[anon] = (prospect_id, real_name)
        if len(real_name.strip()) >= 2:
            self._sensitive_names.add(real_name.strip())
        return anon

    def register_brand(self, brand_key: str) -> str:
        if brand_key in self._brand_to_anon:
            return self._brand_to_anon[brand_key]
        anon = f"B_{secrets.token_hex(3)}"
        self._brand_to_anon[brand_key] = anon
        return anon

    def resolve_store(self, anon_id: str) -> tuple[int, str] | None:
        return self._anon_to_store.get(anon_id)

    def resolve_sku(self, anon_id: str) -> tuple[int, str] | None:
        return self._anon_to_sku.get(anon_id)

    def resolve_prospect(self, anon_id: str) -> tuple[str, str] | None:
        return self._anon_to_prospect.get(anon_id)

    @property
    def sensitive_names(self) -> frozenset[str]:
        return frozenset(self._sensitive_names)

    @property
    def registered_anon_ids(self) -> frozenset[str]:
        return frozenset(
            {
                *self._anon_to_store.keys(),
                *self._anon_to_sku.keys(),
                *self._anon_to_grid.keys(),
                *self._anon_to_prospect.keys(),
                *self._brand_to_anon.values(),
            }
        )


def _resolve_ref(schema: dict[str, Any], root_defs: dict[str, Any]) -> dict[str, Any]:
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        key = ref.split("/", 2)[-1]
        target = root_defs.get(key)
        if isinstance(target, dict):
            return target
    return schema


def _validate_against_schema_node(
    obj: Any, schema: dict[str, Any], root_defs: dict[str, Any], path: str
) -> None:
    node = _resolve_ref(schema, root_defs)
    if "anyOf" in node:
        for branch in node["anyOf"]:
            try:
                _validate_against_schema_node(obj, branch, root_defs, path)
                return
            except RemoteBrainEgressError:
                continue
        raise RemoteBrainEgressError(f"{path}: 不符合契约 anyOf 任一允许类型")

    expected_type = node.get("type")
    if expected_type == "null":
        if obj is not None:
            raise RemoteBrainEgressError(f"{path}: 预期 null")
        return
    if expected_type == "object":
        if not isinstance(obj, Mapping):
            raise RemoteBrainEgressError(f"{path}: 预期对象")
        props = node.get("properties")
        if isinstance(props, dict):
            allowed_keys = set(props.keys())
            for req_k in node.get("required") or ():
                if req_k not in obj:
                    raise RemoteBrainEgressError(f"{path}: 缺少必填键 {req_k}")
            for k, v in obj.items():
                if not isinstance(k, str):
                    raise RemoteBrainEgressError(f"{path}: 含非字符串键")
                if node.get("additionalProperties") is False and k not in allowed_keys:
                    raise RemoteBrainEgressError(
                        f"{path}.{k}: 未在契约白名单声明，Fail-Closed 拒发"
                    )
                if k in props:
                    _validate_against_schema_node(v, props[k], root_defs, f"{path}.{k}")
        elif isinstance(node.get("additionalProperties"), dict):
            val_schema = node["additionalProperties"]
            for k, v in obj.items():
                _validate_against_schema_node(v, val_schema, root_defs, f"{path}.{k}")
    elif expected_type == "array":
        if not isinstance(obj, Sequence) or isinstance(obj, (str, bytes)):
            raise RemoteBrainEgressError(f"{path}: 预期数组")
        item_schema = node.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(obj):
                _validate_against_schema_node(item, item_schema, root_defs, f"{path}[{idx}]")
    elif expected_type == "string":
        if not isinstance(obj, str):
            raise RemoteBrainEgressError(f"{path}: 预期字符串")
        enum_vals = node.get("enum")
        if isinstance(enum_vals, list) and obj not in enum_vals:
            raise RemoteBrainEgressError(f"{path}: 枚举值非法 {obj!r}")
        pat = node.get("pattern")
        if isinstance(pat, str) and not re.search(pat, obj):
            raise RemoteBrainEgressError(f"{path}: 不符合匿名ID/格式正则")


def _walk_forbidden_outbound(obj: Any, path: str) -> None:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise RemoteBrainEgressError(f"{path}: 含非字符串键")
            nk = normalize_key(k)
            if nk in _FORBIDDEN_OUTBOUND_KEYS or nk.endswith("_cents"):
                raise RemoteBrainEgressError(f"{path}.{k}: 命中不可出网敏感字段")
            _walk_forbidden_outbound(v, f"{path}.{k}")
    elif isinstance(obj, Sequence) and not isinstance(obj, (str, bytes)):
        for i, item in enumerate(obj):
            _walk_forbidden_outbound(item, f"{path}[{i}]")


_ISO_DATE_VAL_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_X25519_PUB_B64_RE = re.compile(r"^[A-Za-z0-9+/]{43}=$")
_SAFE_SCOPE_VALS = frozenset({"SC_TENANT"})


def _collect_string_values(
    obj: Any,
    schema: dict[str, Any],
    root_defs: dict[str, Any],
    anon_ids: frozenset[str],
    free_strs: list[str],
    prop_name: str = "",
) -> None:
    """递归收集出网 JSON 的自由文本与动态键名，跳过声明键名/日期/公钥/固定枚举误判。"""
    node = _resolve_ref(schema, root_defs)
    if "anyOf" in node:
        for branch in node["anyOf"]:
            try:
                _validate_against_schema_node(obj, branch, root_defs, "$")
                _collect_string_values(
                    obj, branch, root_defs, anon_ids, free_strs, prop_name
                )
                return
            except RemoteBrainEgressError:
                continue
        return
    if isinstance(obj, Mapping):
        props = node.get("properties")
        extra_schema = node.get("additionalProperties")
        for k, v in obj.items():
            is_declared_prop = isinstance(props, dict) and k in props
            if (
                isinstance(k, str)
                and not is_declared_prop
                and not _ISO_DATE_VAL_RE.fullmatch(k)
                and k not in anon_ids
                and k not in _SAFE_SCOPE_VALS
            ):
                free_strs.append(k)
            sub_schema = (
                props[k]
                if isinstance(props, dict) and k in props
                else (extra_schema if isinstance(extra_schema, dict) else {})
            )
            sub_prop = k if is_declared_prop else ""
            _collect_string_values(v, sub_schema, root_defs, anon_ids, free_strs, sub_prop)
    elif isinstance(obj, Sequence) and not isinstance(obj, (str, bytes)):
        raw_item_schema = node.get("items")
        item_schema: dict[str, Any] = raw_item_schema if isinstance(raw_item_schema, dict) else {}
        for item in obj:
            _collect_string_values(item, item_schema, root_defs, anon_ids, free_strs)
    elif isinstance(obj, str):
        if "enum" in node or "const" in node:
            return
        if _ISO_DATE_VAL_RE.fullmatch(obj) or obj in anon_ids or obj in _SAFE_SCOPE_VALS:
            return
        if prop_name == "result_encryption_pubkey_b64" and _X25519_PUB_B64_RE.fullmatch(obj):
            return
        free_strs.append(obj)


def validate_remote_brain_outbound(
    payload: dict[str, Any],
    *,
    model_name: str,
    anon_map: SessionAnonMap | None = None,
) -> bytes:
    """出网铁闸：契约 JSON Schema 白名单 + DataEgressGuard(REMOTE_BRAIN) + 序列化零真名强检。"""
    # 0. 冻结契约 SHA-256 运行时强制接电，哈希不一致或 .sha256 缺失即 Fail-Closed 阻断出网
    verify_frozen_contract_hash()
    # 1. 递归禁列检查
    _walk_forbidden_outbound(payload, "$")

    # 2. DataEgressGuard(REMOTE_BRAIN) 检查（不能有任意字段被剥离或掩码）
    strict_policy = EgressPolicy(deny_fields=dict.fromkeys(EgressContext, frozenset()))
    guard = DataEgressGuard(strict_policy)
    eg_res = guard.filter(payload, EgressContext.REMOTE_BRAIN)
    if eg_res.stripped_fields:
        raise RemoteBrainEgressError(
            f"DataEgressGuard(REMOTE_BRAIN) 拦截了敏感字段: {eg_res.stripped_fields[:5]}"
        )
    if eg_res.masked_text_fields:
        raise RemoteBrainEgressError(
            f"DataEgressGuard(REMOTE_BRAIN) 发现文本含未脱敏敏感串: {eg_res.masked_text_fields[:5]}"
        )

    # 3. 契约 JSON Schema 白名单校验（additionalProperties: false）
    bundle = load_frozen_contract_schema()
    model_schema = bundle["models"].get(model_name)
    if not isinstance(model_schema, dict):
        raise RemoteBrainEgressError(f"未知契约模型: {model_name}")
    root_defs = model_schema.get("$defs") or {}
    _validate_against_schema_node(payload, model_schema, root_defs, "$")

    # 4. 序列化全量扫雷（含键名/自由文本：0 真实店名/品名、0 手机、0 经纬度）
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if _PHONE_RE.search(serialized):
        raise RemoteBrainEgressError("出网序列化正文疑似含手机号，Fail-Closed 阻断")
    if _COORD_RE.search(serialized):
        raise RemoteBrainEgressError("出网序列化正文疑似含精确经纬度，Fail-Closed 阻断")
    anon_ids = anon_map.registered_anon_ids if anon_map is not None else frozenset()
    free_strs: list[str] = []
    _collect_string_values(payload, model_schema, root_defs, anon_ids, free_strs)
    if anon_map is not None and free_strs:
        for real_name in anon_map.sensitive_names:
            if any(real_name in fv for fv in free_strs):
                raise RemoteBrainEgressError(
                    "出网序列化正文包含未匿名化的本地真实实体名，Fail-Closed 阻断"
                )
    return serialized.encode("utf-8")


def _assert_no_forbidden_inbound_keys(obj: Any, path: str = "$") -> None:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, str):
                kl = k.lower()
                if kl in _FORBIDDEN_INBOUND_KEYS or kl.endswith("_cents"):
                    raise RemoteBrainResponseError(f"云端回包出现禁止字段: {path}.{k}")
            _assert_no_forbidden_inbound_keys(v, f"{path}.{k}")
    elif isinstance(obj, Sequence) and not isinstance(obj, (str, bytes)):
        for i, item in enumerate(obj):
            _assert_no_forbidden_inbound_keys(item, f"{path}[{i}]")


_KNOWN_COUNT_SLOTS: frozenset[str] = frozenset(
    {
        "peer_n",
        "peer_m",
        "peer_r",
        "sku_width_gap",
        "nearby_peer_count",
        "valid_factor_count",
        "order_count_history",
        "active_other_skus_30d",
        "safety_floor_count",
        "unclaimed_promo_expiring_count",
        "expiry_risk_sku_count",
        "l1_count",
        "l2_count",
        "l3_count",
        "negative_margin_sku_count",
    }
)
_KNOWN_DAY_SLOTS: frozenset[str] = frozenset({"days_since_last", "median_cycle_days"})


def _build_verifier_evidence(
    trusted_facts: Mapping[str, Any],
    *,
    template_key: str = "",
) -> list[dict[str, Any]]:
    """仅用可信证据事实 + 本地静态模板固定天数构造 Verifier 2.0 证据，严禁拿云端 slots 自证。"""
    typed: dict[str, Any] = {}
    for k, v in trusted_facts.items():
        if isinstance(v, bool) or v is None:
            continue
        if k in _KNOWN_COUNT_SLOTS and isinstance(v, (int, float)):
            typed[f"{k}_count"] = int(v)
        elif k in _KNOWN_DAY_SLOTS and isinstance(v, (int, float)):
            typed[f"{k}_days"] = int(v)
        else:
            typed[k] = v
    for idx, static_day in enumerate(template_static_day_literals(template_key)):
        typed[f"_tpl_static_day_{idx}_days"] = static_day
    return [typed]


_ALLOWED_ENUM_SLOT_VALUES: dict[str, frozenset[str]] = {
    "trade_area_code": frozenset(
        {
            "C1_RESIDENTIAL",
            "C2_OFFICE",
            "C3_SCHOOL",
            "C4_INDUSTRIAL",
            "C5_HOSPITAL",
            "C6_TRANSPORT",
            "C7_DINING_LEISURE",
            "C8_MIXED",
            "UNKNOWN",
        }
    ),
    "distance_band": frozenset(
        {"le_300m", "300_800m", "800_1500m", "1500_3000m", "gt_3000m", "unknown"}
    ),
    "seg_level": frozenset({"L0", "L1", "L2", "L3", "L4"}),
    "ar_overdue_bucket": frozenset({"none", "1_30d", "31_60d", "gt_60d", "unknown"}),
    "missing_cost_ratio_band": frozenset(
        {"none", "low_lt_10pct", "mid_10_30pct", "high_gt_30pct", "all_missing", "unknown"}
    ),
    "recent_return_rate_band": frozenset(
        {"none", "low_lt_2pct", "mid_2_5pct", "high_5_10pct", "severe_gt_10pct", "unknown"}
    ),
    "price_change_band": frozenset(
        {"down", "stable", "up_lt_5pct", "up_ge_5pct", "unknown"}
    ),
    "seasonal_tag": frozenset(
        {
            "normal",
            "school_holiday",
            "off_season",
            "post_festival_digest",
            "renovation_suspected",
            "peak_season",
        }
    ),
    "margin_band": frozenset({"negative", "below_floor", "normal", "unknown"}),
    "margin_trend_band": frozenset(
        {"sharp_drop", "mild_drop", "stable", "improved", "unknown"}
    ),
    "gap_type": frozenset(
        {"category_missing", "hero_sku_missing", "flavor_pack_gap", "substitute_present"}
    ),
}

_ENUM_SLOT_ZH: dict[str, dict[str, str]] = {
    "trade_area_code": {
        "C1_RESIDENTIAL": "成熟居住区",
        "C2_OFFICE": "写字楼商务区",
        "C3_SCHOOL": "学校校园商圈",
        "C4_INDUSTRIAL": "产业园区周边",
        "C5_HOSPITAL": "医院医疗周边",
        "C6_TRANSPORT": "交通枢纽商圈",
        "C7_DINING_LEISURE": "餐饮休闲区",
        "C8_MIXED": "综合混合商圈",
        "UNKNOWN": "待实地核实商圈",
    },
    "distance_band": {
        "le_300m": "300米以内",
        "300_800m": "300至800米",
        "800_1500m": "800至1500米",
        "1500_3000m": "1.5至3公里",
        "gt_3000m": "3公里以上",
        "unknown": "距离待核",
    },
    "ar_overdue_bucket": {
        "none": "无超期欠款",
        "1_30d": "1至30天",
        "31_60d": "31至60天",
        "gt_60d": "超过60天",
        "unknown": "账龄待核",
    },
    "missing_cost_ratio_band": {
        "none": "无缺成本",
        "low_lt_10pct": "偏低（10%以内）",
        "mid_10_30pct": "中等（10%~30%）",
        "high_gt_30pct": "偏高（30%以上）",
        "all_missing": "全部缺成本",
        "unknown": "成本完整度待核",
    },
    "recent_return_rate_band": {
        "none": "无异常退货",
        "low_lt_2pct": "偏低（2%以内）",
        "mid_2_5pct": "中等（2%~5%）",
        "high_5_10pct": "偏高（5%~10%）",
        "severe_gt_10pct": "严重偏高（10%以上）",
        "unknown": "退货率待核",
    },
    "price_change_band": {
        "down": "价格下调",
        "stable": "基本稳定",
        "up_lt_5pct": "小幅上调（5%以内）",
        "up_ge_5pct": "明显上调（5%及以上）",
        "unknown": "价盘变动待核",
    },
    "seasonal_tag": {
        "normal": "常规经营期",
        "school_holiday": "寒暑假/节假调整期",
        "off_season": "淡季期",
        "post_festival_digest": "节后消化期",
        "renovation_suspected": "疑似装修或停业调整",
        "peak_season": "旺季备货期",
    },
    "margin_band": {
        "negative": "负毛利亏损",
        "below_floor": "低于保本警戒线",
        "normal": "常规区间",
        "unknown": "毛利水平待核",
    },
    "margin_trend_band": {
        "sharp_drop": "明显下滑",
        "mild_drop": "温和回落",
        "stable": "基本平稳",
        "improved": "环比改善",
        "unknown": "走势待核",
    },
    "gap_type": {
        "category_missing": "品类缺失",
        "hero_sku_missing": "核心大单品缺失",
        "flavor_pack_gap": "规格口味缺口",
        "substitute_present": "已有同类替代品",
    },
}


def _render_and_verify_template(
    template_key: str,
    slots: Mapping[str, Any],
    *,
    trusted_facts: Mapping[str, Any],
    label: str,
) -> str:
    """严格按白名单模板渲染并经 Verifier 2.0 对照可信事实核验，拒绝未知模板键与未佐证数字。"""
    slot_dict = dict(slots)
    verify_slots = dict(slot_dict)
    display_slots = dict(slot_dict)
    for enum_key, allowed_vals in _ALLOWED_ENUM_SLOT_VALUES.items():
        if enum_key in slot_dict and slot_dict[enum_key] is not None:
            raw_val = str(slot_dict[enum_key])
            if raw_val not in allowed_vals:
                raise RemoteBrainResponseError(
                    f"{label}枚举槽位非法: {enum_key}={raw_val!r}"
                )
            if enum_key in trusted_facts and trusted_facts[enum_key] is not None:
                local_val = str(trusted_facts[enum_key])
                if raw_val != local_val:
                    raise RemoteBrainResponseError(
                        f"{label}枚举槽位与本地事实不一致: {enum_key}="
                        f"{raw_val!r} != local={local_val!r}"
                    )
            verify_slots[enum_key] = f"[{enum_key.upper()}]"
            zh_map = _ENUM_SLOT_ZH.get(enum_key)
            if zh_map and raw_val in zh_map:
                display_slots[enum_key] = zh_map[raw_val]
    try:
        rendered_for_verify = render_template_zh(template_key, verify_slots)
        rendered = render_template_zh(template_key, display_slots)
    except ValueError as exc:
        raise RemoteBrainResponseError(f"{label}模板校验失败: {exc}") from None
    ver = verify_text(
        rendered_for_verify,
        _build_verifier_evidence(trusted_facts, template_key=template_key),
        strict_bare_numbers=True,
    )
    if not ver.ok:
        raise RemoteBrainResponseError(f"{label}未通过 Verifier 2.0 校验: {ver.unverified}")
    return rendered


def _as_dict(val: Any, label: str) -> dict[str, Any]:
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise RemoteBrainResponseError(f"{label}必须为 JSON 对象")
    return dict(val)


def _as_dict_list(val: Any, label: str) -> list[dict[str, Any]]:
    if val is None:
        return []
    if not isinstance(val, list) or any(not isinstance(it, dict) for it in val):
        raise RemoteBrainResponseError(f"{label}列表结构非法")
    return list(val)


def _as_str_list(val: Any, label: str) -> list[str]:
    if val is None:
        return []
    if not isinstance(val, list) or any(not isinstance(it, str) for it in val):
        raise RemoteBrainResponseError(f"{label}字符串列表结构非法")
    return list(val)


def _as_int(val: Any, label: str) -> int:
    if isinstance(val, bool) or val is None:
        raise RemoteBrainResponseError(f"{label}缺少有效整数")
    if isinstance(val, float) and not math.isfinite(val):
        raise RemoteBrainResponseError(f"{label}整数格式非法: {val!r}")
    try:
        return int(val)
    except (TypeError, ValueError, OverflowError):
        raise RemoteBrainResponseError(f"{label}整数格式非法: {val!r}") from None


def _extract_local_outlet_truth_index(
    local_payload: dict[str, Any] | None,
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
]:
    """从本地上送脱敏载荷提取权威门店/空白售点/商品真值映射，供云端售点回包硬校验。"""
    if not isinstance(local_payload, dict):
        return {}, {}, {}
    grids_by_anon: dict[str, dict[str, Any]] = {}
    for g in local_payload.get("grids") or []:
        if isinstance(g, dict) and g.get("anon_grid_id"):
            grids_by_anon[str(g["anon_grid_id"])] = g

    def _merge_grid(ent: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k in (
            "format_code",
            "chain_signal",
            "has_cooler",
            "has_freezer",
            "credit_blocked",
            "nearest_distance_band",
        ):
            if k in ent and ent[k] is not None:
                out[k] = ent[k]
                if k == "nearest_distance_band":
                    out["distance_band"] = ent[k]
        bp = ent.get("business_proxy")
        if isinstance(bp, dict):
            for bk in ("open_status", "rating_band", "cost_band"):
                if bk in bp and bp[bk] is not None:
                    out[bk] = bp[bk]
        ag = ent.get("anon_grid_id")
        if ag and str(ag) in grids_by_anon:
            g = grids_by_anon[str(ag)]
            for gk in ("trade_area_code", "poi_density_band", "region_tier"):
                if gk in g and g[gk] is not None:
                    out[gk] = g[gk]
        return out

    stores_truth: dict[str, dict[str, Any]] = {}
    for st in local_payload.get("stores") or []:
        if isinstance(st, dict) and st.get("anon_store_id"):
            stores_truth[str(st["anon_store_id"])] = _merge_grid(st)

    prospects_truth: dict[str, dict[str, Any]] = {}
    for pr in local_payload.get("prospects") or []:
        if isinstance(pr, dict) and pr.get("anon_prospect_id"):
            prospects_truth[str(pr["anon_prospect_id"])] = _merge_grid(pr)

    skus_truth: dict[str, dict[str, Any]] = {}
    for sk in local_payload.get("products") or []:
        if isinstance(sk, dict) and sk.get("anon_sku_id"):
            skus_truth[str(sk["anon_sku_id"])] = {
                k: sk[k]
                for k in ("category_code", "stock_status", "price_band")
                if k in sk and sk[k] is not None
            }
    return stores_truth, prospects_truth, skus_truth


def _assert_matches_local_truth(
    cloud_map: dict[str, Any],
    local_truth: dict[str, Any],
    *,
    label: str,
) -> None:
    """云端回包中的枚举/属性字段凡与本地上送真值重叠者，必须逐项严格一致，严禁自圆其说篡改。"""
    for k, local_val in local_truth.items():
        if k not in cloud_map or cloud_map[k] is None:
            continue
        cloud_val = cloud_map[k]
        if isinstance(local_val, bool):
            if not isinstance(cloud_val, bool) or cloud_val != local_val:
                raise RemoteBrainResponseError(
                    f"{label} 字段 {k} 与本地真值不一致: cloud={cloud_val!r} != local={local_val!r}"
                )
        elif str(cloud_val).strip() != str(local_val).strip():
            raise RemoteBrainResponseError(
                f"{label} 字段 {k} 与本地真值不一致: cloud={cloud_val!r} != local={local_val!r}"
            )


def verify_and_render_outlet_response(
    response: dict[str, Any],
    *,
    anon_map: SessionAnonMap,
    uploaded_store_count: int,
    out_of_stock_anon_skus: frozenset[str],
    local_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """本地常识边界核验 + 本地真值枚举强一致 + Verifier 2.0 复核 + 还原真实店名/品名。"""
    if not isinstance(response, dict):
        raise RemoteBrainResponseError("云端售点回包非 JSON 对象")
    _assert_no_forbidden_inbound_keys(response)
    stores_truth, prospects_truth, skus_truth = _extract_local_outlet_truth_index(local_payload)

    verified_gaps: list[dict[str, Any]] = []
    for item in _as_dict_list(response.get("gap_sell_items"), "gap_sell_items"):
        sid = str(item.get("anon_store_id", ""))
        pid = str(item.get("anon_sku_id", ""))
        st_info = anon_map.resolve_store(sid)
        sku_info = anon_map.resolve_sku(pid)
        if st_info is None or sku_info is None:
            raise RemoteBrainResponseError("云端回包包含未知的匿名门店或商品 ID")
        act_tier = str(item.get("action_tier") or "").strip()
        if not act_tier:
            raise RemoteBrainResponseError("云端回包缺少 action_tier")
        if pid in out_of_stock_anon_skus and act_tier == "strong_evidence":
            raise RemoteBrainResponseError("云端回包将本地缺货品排入了 strong_evidence，已拦断")

        ef = _as_dict(item.get("evidence_facts"), "evidence_facts")
        pn, pm, pr = ef.get("peer_n"), ef.get("peer_m"), ef.get("peer_r")
        if pn is not None and pm is not None and pr is not None:
            ipn, ipm, ipr = _as_int(pn, "peer_n"), _as_int(pm, "peer_m"), _as_int(pr, "peer_r")
            if not (0 <= ipr <= ipm <= ipn <= uploaded_store_count):
                raise RemoteBrainResponseError(
                    f"云端回包同类店样本违背常识边界: r={pr}, m={pm}, n={pn},"
                    f" total={uploaded_store_count}"
                )

        slots = _as_dict(item.get("reason_slots"), "reason_slots")
        local_gap_truth = {**stores_truth.get(sid, {}), **skus_truth.get(pid, {})}
        if local_gap_truth:
            _assert_matches_local_truth(
                ef, local_gap_truth, label="云端缺货/该卖未卖 evidence_facts"
            )
            _assert_matches_local_truth(
                slots, local_gap_truth, label="云端缺货/该卖未卖 reason_slots"
            )
        trusted_gap = {**ef, **local_gap_truth}
        tpl_key = str(item.get("reason_template_key", ""))
        rendered = _render_and_verify_template(
            tpl_key, slots, trusted_facts=trusted_gap, label="云端缺货/该卖未卖文案"
        )

        pr_rank = _as_int(item.get("priority_rank"), "priority_rank")
        if pr_rank < 1:
            raise RemoteBrainResponseError("云端回包 priority_rank 非法")

        verified_gaps.append(
            {
                **item,
                "priority_rank": pr_rank,
                "action_tier": act_tier,
                "customer_id": st_info[0],
                "store_name": st_info[1],
                "product_id": sku_info[0],
                "product_name": sku_info[1],
                "reason_text": f"【云端推断依据】{rendered}",
            }
        )

    verified_prospects: list[dict[str, Any]] = []
    for pr_item in _as_dict_list(
        response.get("high_potential_prospects"), "high_potential_prospects"
    ):
        ap = str(pr_item.get("anon_prospect_id", ""))
        p_info = anon_map.resolve_prospect(ap)
        if p_info is None:
            raise RemoteBrainResponseError("云端回包包含未知的匿名空白售点 ID")
        pr_ef = _as_dict(pr_item.get("evidence_facts"), "high_potential_prospects.evidence_facts")
        slots = _as_dict(pr_item.get("reason_slots"), "high_potential_prospects.reason_slots")
        local_pr_truth = prospects_truth.get(ap, {})
        if local_pr_truth:
            _assert_matches_local_truth(
                pr_ef, local_pr_truth, label="云端空白高潜 evidence_facts"
            )
            _assert_matches_local_truth(
                slots, local_pr_truth, label="云端空白高潜 reason_slots"
            )
        nearby_cnt = pr_ef.get("nearby_peer_count", slots.get("nearby_peer_count"))
        if nearby_cnt is not None:
            nc_i = _as_int(nearby_cnt, "nearby_peer_count")
            if not (0 <= nc_i <= uploaded_store_count):
                raise RemoteBrainResponseError(
                    f"云端空白售点邻近老店数越界: nearby={nearby_cnt}, total={uploaded_store_count}"
                )
        valid_fc = pr_ef.get("valid_factor_count", slots.get("valid_factor_count"))
        if valid_fc is not None:
            vfc_i = _as_int(valid_fc, "valid_factor_count")
            if not (0 <= vfc_i <= 20):
                raise RemoteBrainResponseError(f"云端空白售点有效维度数越界: {valid_fc}")
        rank_fmt = _as_int(pr_item.get("rank_in_format"), "rank_in_format")
        tier_val = str(pr_item.get("tier") or "").strip()
        if not tier_val:
            raise RemoteBrainResponseError("云端空白高潜缺少 tier")
        trusted_pr = {**pr_ef, **local_pr_truth}
        if "nearby_peer_count" not in trusted_pr and nearby_cnt is not None:
            trusted_pr["nearby_peer_count"] = _as_int(nearby_cnt, "nearby_peer_count")
        if "valid_factor_count" not in trusted_pr and valid_fc is not None:
            trusted_pr["valid_factor_count"] = _as_int(valid_fc, "valid_factor_count")
        rendered = _render_and_verify_template(
            str(pr_item.get("reason_template_key", "")),
            slots,
            trusted_facts=trusted_pr,
            label="云端空白高潜文案",
        )
        verified_prospects.append(
            {
                **pr_item,
                "rank_in_format": rank_fmt,
                "tier": tier_val,
                "prospect_id": p_info[0],
                "prospect_name": p_info[1],
                "reason_text": f"【云端推断依据】{rendered}",
            }
        )

    verified_existing: list[dict[str, Any]] = []
    for ex_item in _as_dict_list(
        response.get("high_potential_existing_stores"), "high_potential_existing_stores"
    ):
        sid = str(ex_item.get("anon_store_id", ""))
        st_info = anon_map.resolve_store(sid)
        if st_info is None:
            raise RemoteBrainResponseError("云端回包包含未知的匿名存量门店 ID")
        ex_ef = _as_dict(
            ex_item.get("evidence_facts"), "high_potential_existing_stores.evidence_facts"
        )
        slots = _as_dict(
            ex_item.get("reason_slots"), "high_potential_existing_stores.reason_slots"
        )
        local_ex_truth = stores_truth.get(sid, {})
        if local_ex_truth:
            _assert_matches_local_truth(
                ex_ef, local_ex_truth, label="云端老店深挖 evidence_facts"
            )
            _assert_matches_local_truth(
                slots, local_ex_truth, label="云端老店深挖 reason_slots"
            )
        ex_pn = ex_ef.get("peer_n", slots.get("peer_n"))
        if ex_pn is not None:
            pn_i = _as_int(ex_pn, "peer_n")
            if not (0 <= pn_i <= uploaded_store_count):
                raise RemoteBrainResponseError(
                    f"云端存量深挖同类店样本越界: peer_n={ex_pn}, total={uploaded_store_count}"
                )
        sku_gap = ex_ef.get("sku_width_gap", slots.get("sku_width_gap"))
        if sku_gap is not None:
            sg_i = _as_int(sku_gap, "sku_width_gap")
            if not (0 <= sg_i <= 10000):
                raise RemoteBrainResponseError(f"云端存量深挖品项缺口越界: sku_width_gap={sku_gap}")
        rank_fmt = _as_int(ex_item.get("rank_in_format"), "rank_in_format")
        tier_val = str(ex_item.get("tier") or "").strip()
        if not tier_val:
            raise RemoteBrainResponseError("云端存量深挖缺少 tier")
        trusted_ex = {**ex_ef, **local_ex_truth}
        if "peer_n" not in trusted_ex and ex_pn is not None:
            trusted_ex["peer_n"] = _as_int(ex_pn, "peer_n")
        if "sku_width_gap" not in trusted_ex and sku_gap is not None:
            trusted_ex["sku_width_gap"] = _as_int(sku_gap, "sku_width_gap")
        rendered = _render_and_verify_template(
            str(ex_item.get("reason_template_key", "")),
            slots,
            trusted_facts=trusted_ex,
            label="云端老店深挖文案",
        )
        verified_existing.append(
            {
                **ex_item,
                "rank_in_format": rank_fmt,
                "tier": tier_val,
                "customer_id": st_info[0],
                "store_name": st_info[1],
                "reason_text": f"【云端推断依据】{rendered}",
            }
        )

    return {
        "engine_version": str(response.get("engine_version", "cloud")),
        "as_of_date": str(response.get("as_of_date", "")),
        "degraded_flags": list(response.get("degraded_flags") or []),
        "store_classifications": list(response.get("store_classifications") or []),
        "high_potential_prospects": verified_prospects,
        "high_potential_existing_stores": verified_existing,
        "gap_sell_items": verified_gaps,
    }


_LOCAL_RISK_COUNT_KEYS: tuple[str, ...] = (
    "safety_floor_count",
    "unclaimed_promo_expiring_count",
    "expiry_risk_sku_count",
    "l1_count",
    "l2_count",
    "l3_count",
    "negative_margin_sku_count",
)


def _local_evidence_indicates_risk(trusted_facts: Mapping[str, Any]) -> bool:
    ar_bucket = trusted_facts.get("ar_overdue_bucket")
    if ar_bucket is not None and str(ar_bucket).strip().lower() not in {"", "none"}:
        return True
    for key in _LOCAL_RISK_COUNT_KEYS:
        val = trusted_facts.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            return True
    sf_codes = trusted_facts.get("safety_floor_codes")
    if isinstance(sf_codes, (list, tuple, set, frozenset)) and len(sf_codes) > 0:
        return True
    inv_counts = trusted_facts.get("inversion_tier_counts")
    if isinstance(inv_counts, Mapping) and any(
        isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
        for v in inv_counts.values()
    ):
        return True
    if str(trusted_facts.get("margin_band") or "").strip().lower() in {
        "negative",
        "below_floor",
    }:
        return True
    if str(trusted_facts.get("margin_trend_band") or "").strip().lower() in {
        "sharp_drop",
        "mild_drop",
    }:
        return True
    if str(trusted_facts.get("recent_return_rate_band") or "").strip().lower() in {
        "high_5_10pct",
        "severe_gt_10pct",
    }:
        return True
    return trusted_facts.get("unallocated_receipt_flag") is True


def _is_healthy_label_or_template(key: str) -> bool:
    k = (key or "").strip().lower()
    return (
        "_healthy" in k
        or k.endswith("_no_risk")
        or "_no_risk" in k
        or k == "opt_keep_routine_monitor_act"
    )


def _has_active_safety_floor(trusted_facts: Mapping[str, Any]) -> bool:
    sf_cnt = trusted_facts.get("safety_floor_count")
    if isinstance(sf_cnt, (int, float)) and not isinstance(sf_cnt, bool) and sf_cnt > 0:
        return True
    sf_codes = trusted_facts.get("safety_floor_codes")
    return isinstance(sf_codes, (list, tuple, set, frozenset)) and len(sf_codes) > 0


def _has_ar_return_or_price_anomaly(trusted_facts: Mapping[str, Any]) -> bool:
    ar_bucket = str(trusted_facts.get("ar_overdue_bucket") or "").strip().lower()
    if ar_bucket and ar_bucket not in {"none", "0", "0d", "normal", "no_overdue", "unknown"}:
        return True
    if trusted_facts.get("credit_lock_flag") is True:
        return True
    if trusted_facts.get("unallocated_receipt_flag") is True:
        return True
    ret_band = str(trusted_facts.get("recent_return_rate_band") or "").strip().lower()
    if ret_band in {"high_5_10pct", "severe_gt_10pct", "elevated", "high", "severe"}:
        return True
    if trusted_facts.get("return_anomaly_flag") is True:
        return True
    price_band = str(trusted_facts.get("price_change_band") or "").strip().lower()
    return price_band in {
        "price_up",
        "price_down",
        "up",
        "down",
        "hike",
        "cut",
        "drop",
        "rise",
        "volatile",
        "abnormal",
    }


def _validate_diagnosis_keys_against_local_evidence(
    response: Mapping[str, Any],
    trusted_base: Mapping[str, Any],
) -> None:
    """按模板语义对照本地事实拦截健康掩盖与矛盾归因（不依赖 _healthy 后缀）。"""
    label_key = str(response.get("diagnosis_label_key") or "").strip()
    summary_key = str(response.get("summary_template_key") or "").strip()
    has_risk = _local_evidence_indicates_risk(trusted_base)
    has_sf = _has_active_safety_floor(trusted_base)
    has_ar_ret_price = _has_ar_return_or_price_anomaly(trusted_base)

    if has_risk:
        for key_field, key_val in (
            ("diagnosis_label_key", label_key),
            ("summary_template_key", summary_key),
        ):
            if _is_healthy_label_or_template(key_val):
                raise RemoteBrainResponseError(
                    f"云端诊断尝试用健康标签/模板掩盖本地风险事实: {key_field}={key_val!r}"
                )
        raw_opts = response.get("boss_options")
        if isinstance(raw_opts, list):
            for opt in raw_opts:
                if isinstance(opt, Mapping):
                    act_key = str(opt.get("action_template_key") or "").strip()
                    if _is_healthy_label_or_template(act_key):
                        raise RemoteBrainResponseError(
                            "云端诊断在本地存在风险事实时不得建议无需干预: "
                            f"action_template_key={act_key!r}"
                        )

    if has_ar_ret_price and (
        label_key == "diag_label_churn_competitor_or_relation"
        or summary_key == "diag_summary_churn_competitor"
    ):
        raise RemoteBrainResponseError(
            "云端诊断宣称账务/售后/价盘无明显异常，与本地账龄/退货/价盘风险事实矛盾: "
            f"label={label_key!r}, summary={summary_key!r}"
        )

    if has_sf and summary_key == "diag_summary_bleed_margin_drift":
        raise RemoteBrainResponseError(
            "云端诊断选用“暂未触发紧急安全带”模板，与本地已触发资金安全带红线事实矛盾: "
            f"summary_template_key={summary_key!r}"
        )


def verify_and_render_diagnosis_response(
    response: dict[str, Any],
    *,
    local_evidence: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """核验云端专家诊断回包并渲染为大白话结构（全字段对照本地事实做 Verifier 2.0 复核）。"""
    if not isinstance(response, dict):
        raise RemoteBrainResponseError("云端专家诊断回包非 JSON 对象")
    _assert_no_forbidden_inbound_keys(response)
    summary_slots = _as_dict(response.get("summary_slots"), "summary_slots")
    # 若调用方传入了本地上送事实，则强制以本地事实为准（禁止云端 slots 自证）；
    # 兼容未传 local_evidence 的旧单元测试调用时退回显式 evidence_facts 或摘要槽位。
    raw_ev_facts = response.get("evidence_facts")
    trusted_base: Mapping[str, Any] = (
        dict(local_evidence)
        if local_evidence is not None
        else (
            _as_dict(raw_ev_facts, "evidence_facts")
            if raw_ev_facts is not None
            else summary_slots
        )
    )
    _validate_diagnosis_keys_against_local_evidence(response, trusted_base)
    summary_text = _render_and_verify_template(
        str(response.get("summary_template_key", "")),
        summary_slots,
        trusted_facts=trusted_base,
        label="专家诊断摘要",
    )

    counter_examples = [
        {
            "code": str(ce.get("code", "")),
            "text": _render_and_verify_template(
                str(ce.get("template_key", "")),
                _as_dict(ce.get("slots"), "matched_counter_examples.slots"),
                trusted_facts=trusted_base,
                label="专家诊断反例核查",
            ),
        }
        for ce in _as_dict_list(
            response.get("matched_counter_examples"), "matched_counter_examples"
        )
    ]
    boss_options = [
        {
            "option_id": str(opt.get("option_id", "")),
            "owner_role": str(opt.get("owner_role", "boss")),
            "action_text": _render_and_verify_template(
                str(opt.get("action_template_key", "")),
                _as_dict(opt.get("slots"), "boss_options.slots"),
                trusted_facts=trusted_base,
                label="专家诊断建议动作",
            ),
            "tradeoff_text": _render_and_verify_template(
                str(opt.get("tradeoff_template_key", "")),
                _as_dict(opt.get("slots"), "boss_options.slots"),
                trusted_facts=trusted_base,
                label="专家诊断建议权衡",
            ),
        }
        for opt in _as_dict_list(response.get("boss_options"), "boss_options")
    ]
    followups = [
        {
            "check_days": _as_int(f.get("check_days", 14), "followup_erp_checks.check_days"),
            "metric_code": str(f.get("metric_code", "")),
            "text": _render_and_verify_template(
                str(f.get("template_key", "")),
                {},
                trusted_facts=trusted_base,
                label="专家诊断复查建议",
            ),
        }
        for f in _as_dict_list(response.get("followup_erp_checks"), "followup_erp_checks")
    ]
    diagnosis_label = _render_and_verify_template(
        str(response.get("diagnosis_label_key", "")),
        {},
        trusted_facts=trusted_base,
        label="专家诊断标题",
    )
    return {
        "engine_version": str(response.get("engine_version", "cloud")),
        "skill_id": str(response.get("skill_id", "")),
        "diagnosis_type_code": str(response.get("diagnosis_type_code", "")),
        "diagnosis_label": diagnosis_label,
        "confidence_grade": str(response.get("confidence_grade", "insufficient_data")),
        "secondary_factor_codes": _as_str_list(
            response.get("secondary_factor_codes"), "secondary_factor_codes"
        ),
        "summary_text": summary_text,
        "counter_examples": counter_examples,
        "local_docs_to_check": _as_str_list(
            response.get("local_docs_to_check"), "local_docs_to_check"
        ),
        "boss_options": boss_options,
        "followup_erp_checks": followups,
        "methodology_source_ref": str(response.get("methodology_source_ref", "")),
    }
