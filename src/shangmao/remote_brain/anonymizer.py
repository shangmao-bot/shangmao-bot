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
import re
import secrets
from collections.abc import Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

from shangmao.llm.verifier import verify_text
from shangmao.remote_brain.templates import render_template_zh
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
        "gross_profit_one_cents",
        "gross_margin_rate",
    }
)


class RemoteBrainEgressError(ValueError):
    """出网载荷违反白名单或包含敏感字段/真名，Fail-Closed 拦截发送。"""


class RemoteBrainResponseError(ValueError):
    """云端回包未通过本地常识边界校验或 Verifier 2.0 复核，触发降级。"""


@lru_cache(maxsize=1)
def load_frozen_contract_schema() -> dict[str, Any]:
    raw = json.loads(CONTRACT_SCHEMA_PATH.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("remote_brain_v1.schema.json 格式非法")
    return raw


def verify_frozen_contract_hash() -> str:
    schema = load_frozen_contract_schema()
    canonical = json.dumps(schema, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    actual = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    expected = CONTRACT_SHA256_PATH.read_text(encoding="utf-8").strip()
    if actual != expected:
        raise ValueError(f"契约哈希不一致: actual={actual} != expected={expected}")
    return actual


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


def validate_remote_brain_outbound(
    payload: dict[str, Any],
    *,
    model_name: str,
    anon_map: SessionAnonMap | None = None,
) -> bytes:
    """出网铁闸：契约 JSON Schema 白名单 + DataEgressGuard(REMOTE_BRAIN) + 序列化零真名强检。"""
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

    # 4. 序列化后字节级最终扫雷（0 真实店名/品名、0 手机、0 经纬度）
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if _PHONE_RE.search(serialized):
        raise RemoteBrainEgressError("出网序列化正文疑似含手机号，Fail-Closed 阻断")
    if _COORD_RE.search(serialized):
        raise RemoteBrainEgressError("出网序列化正文疑似含精确经纬度，Fail-Closed 阻断")
    if anon_map is not None:
        for real_name in anon_map.sensitive_names:
            if real_name in serialized:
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
    slots: Mapping[str, Any],
    extra: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """把已通过白名单校验的模板槽位显式标注量纲，供 Verifier 2.0 严格逐数溯源。"""
    typed: dict[str, Any] = {}
    for src in (extra or {}, slots):
        for k, v in src.items():
            if isinstance(v, bool):
                continue
            if k in _KNOWN_COUNT_SLOTS and isinstance(v, (int, float)):
                typed[f"{k}_count"] = int(v)
            elif k in _KNOWN_DAY_SLOTS and isinstance(v, (int, float)):
                typed[f"{k}_days"] = int(v)
            else:
                typed[k] = v
    if "active_other_skus_30d" in slots:
        typed["window_days"] = 30
    return [typed]


def verify_and_render_outlet_response(
    response: dict[str, Any],
    *,
    anon_map: SessionAnonMap,
    uploaded_store_count: int,
    out_of_stock_anon_skus: frozenset[str],
) -> dict[str, Any]:
    """本地常识边界核验 + Verifier 2.0 复核 + 还原真实店名/品名。"""
    _assert_no_forbidden_inbound_keys(response)

    verified_gaps: list[dict[str, Any]] = []
    for item in response.get("gap_sell_items") or []:
        sid = str(item.get("anon_store_id", ""))
        pid = str(item.get("anon_sku_id", ""))
        st_info = anon_map.resolve_store(sid)
        sku_info = anon_map.resolve_sku(pid)
        if st_info is None or sku_info is None:
            raise RemoteBrainResponseError("云端回包包含未知的匿名门店或商品 ID")
        if pid in out_of_stock_anon_skus and item.get("action_tier") == "strong_evidence":
            raise RemoteBrainResponseError("云端回包将本地缺货品排入了 strong_evidence，已拦断")

        ef = item.get("evidence_facts") or {}
        pn, pm, pr = ef.get("peer_n"), ef.get("peer_m"), ef.get("peer_r")
        if (
            pn is not None
            and pm is not None
            and pr is not None
            and not (0 <= int(pr) <= int(pm) <= int(pn) <= uploaded_store_count)
        ):
            raise RemoteBrainResponseError(
                f"云端回包同类店样本违背常识边界: r={pr}, m={pm}, n={pn},"
                f" total={uploaded_store_count}"
            )

        slots = dict(item.get("reason_slots") or {})
        rendered = render_template_zh(str(item.get("reason_template_key", "")), slots)
        ver = verify_text(
            rendered, _build_verifier_evidence(slots, ef), strict_bare_numbers=True
        )
        if not ver.ok:
            raise RemoteBrainResponseError(
                f"云端文案未通过 Verifier 2.0 校验: {ver.unverified}"
            )

        verified_gaps.append(
            {
                **item,
                "customer_id": st_info[0],
                "store_name": st_info[1],
                "product_id": sku_info[0],
                "product_name": sku_info[1],
                "reason_text": f"【云端推断依据】{rendered}",
            }
        )

    verified_prospects: list[dict[str, Any]] = []
    for pr_item in response.get("high_potential_prospects") or []:
        ap = str(pr_item.get("anon_prospect_id", ""))
        p_info = anon_map.resolve_prospect(ap)
        if p_info is None:
            raise RemoteBrainResponseError("云端回包包含未知的匿名空白售点 ID")
        slots = dict(pr_item.get("reason_slots") or {})
        rendered = render_template_zh(str(pr_item.get("reason_template_key", "")), slots)
        verified_prospects.append(
            {
                **pr_item,
                "prospect_id": p_info[0],
                "prospect_name": p_info[1],
                "reason_text": f"【云端推断依据】{rendered}",
            }
        )

    verified_existing: list[dict[str, Any]] = []
    for ex_item in response.get("high_potential_existing_stores") or []:
        sid = str(ex_item.get("anon_store_id", ""))
        st_info = anon_map.resolve_store(sid)
        if st_info is None:
            raise RemoteBrainResponseError("云端回包包含未知的匿名存量门店 ID")
        slots = dict(ex_item.get("reason_slots") or {})
        rendered = render_template_zh(str(ex_item.get("reason_template_key", "")), slots)
        verified_existing.append(
            {
                **ex_item,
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


def verify_and_render_diagnosis_response(response: dict[str, Any]) -> dict[str, Any]:
    """核验云端专家诊断回包并渲染为大白话结构（附 Verifier 2.0 复核）。"""
    _assert_no_forbidden_inbound_keys(response)
    summary_slots = dict(response.get("summary_slots") or {})
    summary_text = render_template_zh(str(response.get("summary_template_key", "")), summary_slots)
    ver = verify_text(
        summary_text, _build_verifier_evidence(summary_slots), strict_bare_numbers=True
    )
    if not ver.ok:
        raise RemoteBrainResponseError(f"专家诊断摘要未通过 Verifier 2.0: {ver.unverified}")

    counter_examples = [
        {
            "code": str(ce.get("code", "")),
            "text": render_template_zh(
                str(ce.get("template_key", "")), dict(ce.get("slots") or {})
            ),
        }
        for ce in (response.get("matched_counter_examples") or [])
    ]
    boss_options = [
        {
            "option_id": str(opt.get("option_id", "")),
            "owner_role": str(opt.get("owner_role", "boss")),
            "action_text": render_template_zh(
                str(opt.get("action_template_key", "")), dict(opt.get("slots") or {})
            ),
            "tradeoff_text": render_template_zh(
                str(opt.get("tradeoff_template_key", "")), dict(opt.get("slots") or {})
            ),
        }
        for opt in (response.get("boss_options") or [])
    ]
    followups = [
        {
            "check_days": int(f.get("check_days", 14)),
            "metric_code": str(f.get("metric_code", "")),
            "text": render_template_zh(str(f.get("template_key", ""))),
        }
        for f in (response.get("followup_erp_checks") or [])
    ]
    return {
        "engine_version": str(response.get("engine_version", "cloud")),
        "skill_id": str(response.get("skill_id", "")),
        "diagnosis_type_code": str(response.get("diagnosis_type_code", "")),
        "diagnosis_label": render_template_zh(str(response.get("diagnosis_label_key", ""))),
        "confidence_grade": str(response.get("confidence_grade", "insufficient_data")),
        "secondary_factor_codes": list(response.get("secondary_factor_codes") or []),
        "summary_text": summary_text,
        "counter_examples": counter_examples,
        "local_docs_to_check": list(response.get("local_docs_to_check") or []),
        "boss_options": boss_options,
        "followup_erp_checks": followups,
        "methodology_source_ref": str(response.get("methodology_source_ref", "")),
    }
