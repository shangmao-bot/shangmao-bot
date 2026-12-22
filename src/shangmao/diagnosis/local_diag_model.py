"""可选端侧增长诊断小模型侧车适配层（WO-65，纯本地零外传 + 100% 静默规则回退）。

严格遵守商贸Bot核心不变量：
1. **模型永不算账（不变量 #1）**：仅接收白名单无量纲比率/计数特征，仅输出封闭枚举 JSON 标签，
   拒绝自由文本中的原始金额，不参与任何金额计算，只读零写回；
2. **开源/闭源隔离，公仓零权重（不变量 #10）**：`.gguf` 权重仅从实例目录
   `~/.shangmao/models/<bundle_id>/`（或 `SMB_LOCAL_DIAG_MODEL_DIR`）加载，强制校验
   `manifest.json`、禁止符号链接、校验 GGUF 魔数头、SHA-256 及 `PROMPT_SPEC_SHA256`；
   缺包、校验失败或推理超时自动 100% 回退确定性规则（或 `INSUFFICIENT_DATA`）；
3. **严格仅限本机回环（零外传）**：仅允许连接 `127.0.0.1` / `localhost` / `[::1]`，
   禁止路径与查询串拼接，子进程启用随机 `LLAMA_API_KEY` 环境变量鉴权与显式 `-np 1 -c 2048`；
4. **严格三态与强制岗位脱敏**：缺失/`bool`/`NaN`/`Inf` 绝不当 `0`；关键特征全缺返回
   `INSUFFICIENT_DATA`；`diagnose_one(viewer_role=...)` 默认最严格岗位 `"sales"`，
   非 `COST_VISIBLE_ROLES` 在推理前即剥离成本特征并在输出端全任务脱敏；
5. **零反向依赖 `shangmao.api`**：通过架构棘轮门禁。
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import socket
import stat
import subprocess
import tempfile
import threading
import time
from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Literal
from urllib.parse import urlparse

import httpx

from shangmao.auth.viewer import COST_VISIBLE_ROLES

logger = logging.getLogger(__name__)

TaskType = Literal["store_churn_diag", "sku_quadrant_diag", "order_margin_anomaly_diag"]

# Exact canonical mirror of `09_zhuoke_diag_model_project/src/zhuoke_diag/prompt_spec.py`
PROMPT_SPEC_VERSION = "3.1.0"
MAX_GENERATION_TOKENS = 280

STORE_VERDICTS: tuple[str, ...] = (
    "ACTIVE_HEALTHY",
    "FALSE_CHURN_POST_STOCKING",
    "EARLY_DRIFT_WARNING",
    "TRUE_CHURN_HIGH_RISK",
)
STORE_ACTIONS: tuple[str, ...] = (
    "MAINTAIN_AND_CROSS_SELL",
    "HOLD_WAIT_DIGESTION_NO_DISTURB",
    "ASSORTMENT_GAP_AND_PRICE_CHECK",
    "ONSITE_VISIT_COMPETITOR_CHECK",
)
SKU_QUADRANTS: tuple[str, ...] = (
    "PROTECT_STAR",
    "PUSH_POTENTIAL",
    "CONTROL_TRAFFIC",
    "CUT_DEADSTOCK",
)
SKU_ACTIONS: tuple[str, ...] = (
    "PROTECT_STOCK_AND_DISPLAY",
    "EXPAND_STORE_DISTRIBUTION",
    "CONTROL_PRICE_AND_BUNDLE_HIGH_MARGIN",
    "CLEARANCE_OR_DELIST_SKU",
)
ORDER_ANOMALY_TYPES: tuple[str, ...] = (
    "NORMAL_HEALTHY_ORDER",
    "PROMO_SUBSIDY_NEGATIVE_MARGIN",
    "HIGH_RETURN_REVERSAL_ANOMALY",
    "DELIVERY_COST_NEGATIVE_MARGIN",
    "SIGN_DIFF_RETURN_ANOMALY",
)
ORDER_ANOMALY_ACTIONS: tuple[str, ...] = (
    "NO_INTERVENTION_NORMAL",
    "AUDIT_PROMO_CAP_AND_PRICE_FLOOR",
    "CHECK_RETURN_ROOT_CAUSE_AND_QUALITY",
    "SET_MIN_ORDER_THRESHOLD_OR_ROUTE_BATCH",
)
# Synthetic enums emitted ONLY by post-inference role masking or insufficient-data exit
ROLE_MASKED_SYNTHETIC_ENUMS: frozenset[str] = frozenset(
    {
        "INSUFFICIENT_DATA",
        "COLLECT_MISSING_DATA_FIRST",
        "RESTRICTED_MARGIN_SIGNAL",
        "CONTACT_FINANCE_OR_BOSS",
        "CONTROL_PRICE_AND_PROTECT_VOLUME",
    }
)

ALLOWED_FEATURES_BY_TASK: dict[str, tuple[str, ...]] = {
    "store_churn_diag": (
        "t0_order_freq",
        "avg_reorder_interval_days",
        "days_since_last_order",
        "silence_to_interval_ratio",
        "last_order_to_median_ratio",
        "return_to_sales_ratio",
        "t0_second_half_vs_first_half_trend",
        "salesman_order_share",
        "self_order_share",
        "store_tier_code",
        "store_type_code",
        "promo_cost_to_sales_ratio",
        "negative_gp_line_ratio",
    ),
    "sku_quadrant_diag": (
        "sales_to_median_sku_ratio",
        "gross_margin_rate",
        "days_since_last_sale_t0",
        "days_of_stock_snapshot",
        "negative_gp_line_ratio",
        "promo_cost_to_sales_ratio",
        "return_to_sales_ratio",
        "active_store_count_t0",
    ),
    "order_margin_anomaly_diag": (
        "order_size_to_median_ratio",
        "order_line_count",
        "gross_margin_rate",
        "return_to_sales_ratio",
        "promo_cost_to_sales_ratio",
        "negative_gp_line_share",
        "delivery_cost_to_gp_ratio",
        "sign_diff_to_sales_ratio",
    ),
}

SYSTEM_PROMPTS_V3: dict[str, str] = {
    "store_churn_diag": (
        "你是啄客AI商贸增长诊断引擎V3（多城时间切分回测校准，null表示数据源无此列绝不当0）。"
        "根据脱敏门店补货节奏与渠道特征，输出唯一合法JSON，必须包含："
        f"verdict（四选一：{' | '.join(STORE_VERDICTS)}）、"
        f"recommended_action（四选一：{' | '.join(STORE_ACTIONS)}）、"
        "reason_codes（字符串数组，可为空）、"
        "diagnosis_reason（25~60字）、lowest_cost_check（20~50字最低成本验证动作）。"
    ),
    "sku_quadrant_diag": (
        "你是啄客AI货盘保推控清诊断引擎V3（多城时间切分回测校准，null表示数据源无此列绝不当0）。"
        "根据脱敏SKU动销、毛利与库龄特征，输出唯一合法JSON，必须包含："
        f"sku_quadrant（四选一：{' | '.join(SKU_QUADRANTS)}）、"
        f"recommended_action（四选一：{' | '.join(SKU_ACTIONS)}）、"
        "reason_codes（字符串数组，可为空）、"
        "diagnosis_reason（25~60字）、lowest_cost_check（20~50字最低成本验证动作）。"
    ),
    "order_margin_anomaly_diag": (
        "你是啄客AI订单毛利与异常诊断引擎（基于多城真实账本特征校准）。"
        "根据脱敏订单比率特征（null表示该ERP无此字段，绝不当作0），输出唯一合法JSON，必须包含："
        f"anomaly_type（五选一：{' | '.join(ORDER_ANOMALY_TYPES)}）、"
        f"recommended_action（四选一：{' | '.join(ORDER_ANOMALY_ACTIONS)}）、"
        "diagnosis_reason（25~60字）、lowest_cost_check（20~50字最低成本验证动作）。"
    ),
}

CANONICAL_LABEL_ACTION: dict[str, str] = {
    "ACTIVE_HEALTHY": "MAINTAIN_AND_CROSS_SELL",
    "FALSE_CHURN_POST_STOCKING": "HOLD_WAIT_DIGESTION_NO_DISTURB",
    "EARLY_DRIFT_WARNING": "ASSORTMENT_GAP_AND_PRICE_CHECK",
    "TRUE_CHURN_HIGH_RISK": "ONSITE_VISIT_COMPETITOR_CHECK",
    "PROTECT_STAR": "PROTECT_STOCK_AND_DISPLAY",
    "PUSH_POTENTIAL": "EXPAND_STORE_DISTRIBUTION",
    "CONTROL_TRAFFIC": "CONTROL_PRICE_AND_BUNDLE_HIGH_MARGIN",
    "CUT_DEADSTOCK": "CLEARANCE_OR_DELIST_SKU",
    "NORMAL_HEALTHY_ORDER": "NO_INTERVENTION_NORMAL",
    "PROMO_SUBSIDY_NEGATIVE_MARGIN": "AUDIT_PROMO_CAP_AND_PRICE_FLOOR",
    "HIGH_RETURN_REVERSAL_ANOMALY": "CHECK_RETURN_ROOT_CAUSE_AND_QUALITY",
    "DELIVERY_COST_NEGATIVE_MARGIN": "SET_MIN_ORDER_THRESHOLD_OR_ROUTE_BATCH",
    "SIGN_DIFF_RETURN_ANOMALY": "CHECK_RETURN_ROOT_CAUSE_AND_QUALITY",
}


def _compute_prompt_spec_sha256() -> str:
    blob = json.dumps(
        {
            "version": PROMPT_SPEC_VERSION,
            "v3": SYSTEM_PROMPTS_V3,
            "allowed_features": ALLOWED_FEATURES_BY_TASK,
            "label_action": CANONICAL_LABEL_ACTION,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


PROMPT_SPEC_SHA256 = _compute_prompt_spec_sha256()

ALLOWED_REASON_CODES: frozenset[str] = frozenset(
    {
        "seasonal_swing_false_churn",
        "post_stocking_digestion_lag",
        "self_order_low_visit_gap",
        "delivery_cost_negative_margin",
        "sign_diff_return_anomaly",
        "promo_subsidy_negative_margin",
        "high_return_reversal_anomaly",
        "near_expiry_clearance_pressure",
        "long_tail_deadstock_risk",
    }
)
ALLOWED_REASON_CODES_BY_TASK: dict[str, frozenset[str]] = {
    "store_churn_diag": frozenset(
        {
            "seasonal_swing_false_churn",
            "post_stocking_digestion_lag",
            "self_order_low_visit_gap",
            "high_return_reversal_anomaly",
            "promo_subsidy_negative_margin",
        }
    ),
    "sku_quadrant_diag": frozenset(
        {
            "long_tail_deadstock_risk",
            "near_expiry_clearance_pressure",
            "promo_subsidy_negative_margin",
            "high_return_reversal_anomaly",
        }
    ),
    "order_margin_anomaly_diag": frozenset(
        {
            "delivery_cost_negative_margin",
            "sign_diff_return_anomaly",
            "promo_subsidy_negative_margin",
            "high_return_reversal_anomaly",
        }
    ),
}

_COST_FEATURE_KEYS: frozenset[str] = frozenset(
    {
        "gross_margin_rate",
        "promo_cost_to_sales_ratio",
        "negative_gp_line_ratio",
        "negative_gp_line_share",
        "delivery_cost_to_gp_ratio",
    }
)
_STRING_ENUM_FEATURE_KEYS: frozenset[str] = frozenset({"store_tier_code", "store_type_code"})
_COST_SENSITIVE_REASON_CODES: frozenset[str] = frozenset(
    {
        "delivery_cost_negative_margin",
        "promo_subsidy_negative_margin",
    }
)
_COST_TEXT_RE = re.compile(
    r"(毛利|促销|成本|补贴|倒挂|返利|进价|折让|亏本|亏损|盈利|利润|费用|价格|价差|折扣|让利|加价)"
)
_MONEY_OR_URL_RE = re.compile(
    r"(?:(?:¥|￥|\$|人民币)\s*\d+|\d+(?:\.\d+)?\s*(?:元|块钱|万元|亿元)|https?://)",
    re.IGNORECASE,
)
_PII_VAL_RE = re.compile(
    r"(?:1[3-9]\d{9}|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|\d{17}[\dXx])"
)
_SAFE_SHORT_ENUM_RE = re.compile(r"^[\w\u4e00-\u9fff\-./]{1,32}$")
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_DEFAULT_MAX_TEXT_LEN = 120
_SHA_CACHE: dict[tuple[str, int, int, int, int], str] = {}
_SHA_CACHE_LOCK = threading.Lock()
_TABULAR_RUNNER_CACHE: dict[tuple[str, int, int, int, int, str], _PureTabularV31Runner] = {}
_TABULAR_RUNNER_LOCK = threading.Lock()
_SAFE_META_STR_RE = re.compile(r"^[\w\u4e00-\u9fff\-./()（）·\s]{0,32}$")

_VERDICT_LABELS_ZH_SAFE: dict[str, str] = {
    "ACTIVE_HEALTHY": "补货节奏平稳",
    "FALSE_CHURN_POST_STOCKING": "大单备货消化期（假流失）",
    "EARLY_DRIFT_WARNING": "早期复购衰减预警",
    "TRUE_CHURN_HIGH_RISK": "高危真流失预警",
    "PROTECT_STAR": "保·核心动销主品",
    "PUSH_POTENTIAL": "推·高潜拓店单品",
    "CONTROL_TRAFFIC": "控·引流走量单品",
    "CUT_DEADSTOCK": "清·滞销长尾单品",
    "NORMAL_HEALTHY_ORDER": "正常健康订单",
    "HIGH_RETURN_REVERSAL_ANOMALY": "高退货冲销异常",
    "SIGN_DIFF_RETURN_ANOMALY": "签收差异退货异常",
    "RESTRICTED_MARGIN_SIGNAL": "受限财务信号（需管理岗核查）",
    "INSUFFICIENT_DATA": "样本不足待补齐",
}
_VERDICT_LABELS_ZH_COST: dict[str, str] = {
    "PROMO_SUBSIDY_NEGATIVE_MARGIN": "促销折让致负毛利异常",
    "DELIVERY_COST_NEGATIVE_MARGIN": "小单履约致负毛利异常",
}


def verdict_label_zh_for_role(label: str, *, viewer_role: str = "sales") -> str:
    """按岗位返回无金额/无越权财务字眼的诊断标签中文名。"""
    if viewer_role in COST_VISIBLE_ROLES and label in _VERDICT_LABELS_ZH_COST:
        return _VERDICT_LABELS_ZH_COST[label]
    return _VERDICT_LABELS_ZH_SAFE.get(label, label)


@dataclass(frozen=True)
class LocalDiagModelBundle:
    """已校验哈希与契约的本机模型包描述（支持 GGUF 与 V3.1 纯 JSON 表模型）。"""

    bundle_dir: Path
    model_id: str
    model_version: str
    schema_version: str
    prompt_spec_sha256: str
    gguf_path: Path | None
    quantization: str
    sha256: str
    bytes_size: int
    min_ram_gb: float
    deployment_scope: str = "production"
    bundle_format: str = "zhuoke-diag-bundle.v1"
    tabular_json_path: Path | None = None


@dataclass(frozen=True)
class LocalDiagLabelResult:
    """单条结构化诊断打标结果（严格封闭枚举 + 显式来源与回退原因）。"""

    task_type: TaskType
    label: str
    recommended_action: str
    reason_codes: tuple[str, ...] = ()
    diagnosis_reason: str = ""
    lowest_cost_check: str = ""
    source: Literal[
        "local_model", "local_model_shadow", "deterministic_fallback", "insufficient_data"
    ] = "deterministic_fallback"
    model_version: str = ""
    fallback_reason: str | None = None
    latency_ms: float = 0.0
    read_only: Literal[True] = True
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        label_key = _label_field_for_task(self.task_type)
        return {
            "task_type": self.task_type,
            label_key: self.label,
            "recommended_action": self.recommended_action,
            "reason_codes": list(self.reason_codes),
            "diagnosis_reason": self.diagnosis_reason,
            "lowest_cost_check": self.lowest_cost_check,
            "source": self.source,
            "model_version": self.model_version,
            "fallback_reason": self.fallback_reason,
            "latency_ms": round(self.latency_ms, 2),
            "read_only": self.read_only,
        }


def _as_real_float(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        try:
            f = float(val)
        except OverflowError:
            return None
        return f if math.isfinite(f) else None
    return None


def _is_real_num(val: Any) -> bool:
    return _as_real_float(val) is not None


def _label_field_for_task(task_type: TaskType) -> str:
    if task_type == "store_churn_diag":
        return "verdict"
    if task_type == "sku_quadrant_diag":
        return "sku_quadrant"
    return "anomaly_type"


def _allowed_enums_for_task(task_type: TaskType) -> tuple[frozenset[str], frozenset[str]]:
    if task_type == "store_churn_diag":
        return frozenset(STORE_VERDICTS), frozenset(STORE_ACTIONS)
    if task_type == "sku_quadrant_diag":
        return frozenset(SKU_QUADRANTS), frozenset(SKU_ACTIONS)
    return frozenset(ORDER_ANOMALY_TYPES), frozenset(ORDER_ANOMALY_ACTIONS)


def _sha256_file_uncached(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256_file_cached(path: Path) -> str:
    st = path.stat()
    ck = (str(path), st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)
    with _SHA_CACHE_LOCK:
        hit = _SHA_CACHE.get(ck)
        if hit is not None:
            return hit
    digest = _sha256_file_uncached(path)
    with _SHA_CACHE_LOCK:
        _SHA_CACHE[ck] = digest
    return digest


def _verify_gguf_magic(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size < 64:
        return False
    with path.open("rb") as f:
        return f.read(4) == b"GGUF"


def _assert_loopback_url(endpoint_url: str) -> str:
    parsed = urlparse(endpoint_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"端侧诊断模型仅允许 http/https 本机回环协议: {parsed.scheme!r}")
    host = (parsed.hostname or "").strip().lower()
    if host not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"安全拦截：端侧诊断模型禁止连接非本机回环地址 {host!r}"
            f"（仅允许 {sorted(_LOOPBACK_HOSTS)}）"
        )
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("端侧诊断模型端点禁止携带子路径、查询串或片段")
    return f"{parsed.scheme}://{parsed.netloc}"


def _sanitize_feature_payload(
    features: Mapping[str, Any],
    *,
    task_type: TaskType | None = None,
) -> dict[str, Any]:
    """严格白名单校验：拦截未知/PII/金额键、bool/NaN/Inf、过长或含注入字符的字符串。"""
    allowed_set = (
        frozenset(ALLOWED_FEATURES_BY_TASK[task_type])
        if task_type is not None
        else frozenset().union(*ALLOWED_FEATURES_BY_TASK.values())
    )
    clean: dict[str, Any] = {}
    for k, v in features.items():
        ks = str(k)
        if len(ks) > 64 or ks not in allowed_set:
            raise ValueError(f"端侧诊断输入禁止包含非白名单/实名/PII/金额字段: {ks!r}")
        if v is None:
            clean[ks] = None
        elif ks in _STRING_ENUM_FEATURE_KEYS:
            if not isinstance(v, str) or _PII_VAL_RE.search(v) or not _SAFE_SHORT_ENUM_RE.match(v):
                raise ValueError(f"端侧诊断枚举字段 {ks!r} 含非法字符或疑似 PII，已拒绝")
            clean[ks] = v
        elif _is_real_num(v):
            clean[ks] = float(v) if isinstance(v, float) else int(v)
        elif isinstance(v, float) and not math.isfinite(v):
            clean[ks] = None
        else:
            raise ValueError(f"端侧诊断字段 {ks!r} 类型非法（禁止 bool/自由文本），已拒绝")
    return clean


_ALLOWED_BUNDLE_FILENAMES: frozenset[str] = frozenset(
    {"manifest.json", "train_manifest.json", "tabular_risk_v3_1.json", "readme.md"}
)
_PICKLE_SERIALIZATION_SUFFIXES: frozenset[str] = frozenset(
    {".pkl", ".pickle", ".dill", ".joblib", ".pt", ".pth", ".ckpt", ".mar"}
)
_MAX_TABULAR_JSON_BYTES = 16 * 1024 * 1024
_STORE_SUPPORTING_KEYS: tuple[str, ...] = (
    "t0_order_freq",
    "avg_reorder_interval_days",
    "days_since_last_order",
    "last_order_to_median_ratio",
    "return_to_sales_ratio",
    "t0_second_half_vs_first_half_trend",
    "salesman_order_share",
    "self_order_share",
)


def _check_bundle_dir_allowlist(bdir: Path) -> str | None:
    """Case-insensitive allowlist — blocks `.PKL`, `.Pickle`, `.dill`, `.pt`, subdirs & symlinks."""
    if bdir.is_symlink():
        return "bundle_dir_symlink_forbidden"
    for entry in bdir.iterdir():
        if entry.is_symlink():
            if entry.name.lower().endswith(".gguf"):
                return "gguf_symlink_forbidden"
            return "tabular_symlink_forbidden"
        if not entry.is_file():
            return "unsafe_subdirectory_forbidden"
        nl = entry.name.lower()
        if nl in _ALLOWED_BUNDLE_FILENAMES or nl.endswith(".gguf"):
            continue
        if Path(nl).suffix in _PICKLE_SERIALIZATION_SUFFIXES:
            return "unsafe_pickle_artifact_forbidden"
        return "unallowlisted_bundle_artifact_forbidden"
    return None


def _read_verified_regular_file_once(
    path: Path,
    *,
    expected_sha256: str,
    max_bytes: int = _MAX_TABULAR_JSON_BYTES,
) -> bytes:
    """Atomic O_NOFOLLOW|O_NONBLOCK regular-file read with mandatory SHA-256 check (zero TOCTOU)."""
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("Refusing to load symlink V3.1 tabular JSON path")
    dev_unverified = os.environ.get("SMB_DEV_ALLOW_UNVERIFIED_GGUF") == "1"
    if len(expected_sha256) != 64 and not dev_unverified:
        raise ValueError("V3.1 tabular JSON requires 64-hex SHA-256 verification")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Refusing to load non-regular V3.1 tabular JSON path")
        if st.st_size <= 0 or st.st_size > max_bytes:
            raise ValueError(f"Tabular JSON size {st.st_size} outside allowed bounds")
        chunks: list[bytes] = []
        rem = st.st_size + 1
        while rem > 0:
            buf = os.read(fd, min(1024 * 1024, rem))
            if not buf:
                break
            chunks.append(buf)
            rem -= len(buf)
        raw = b"".join(chunks)
        if len(raw) == 0 or len(raw) > max_bytes:
            raise ValueError("Tabular JSON size invalid during read")
    finally:
        os.close(fd)
    if expected_sha256 and not hmac.compare_digest(
        hashlib.sha256(raw).hexdigest(), expected_sha256.strip().lower()
    ):
        raise ValueError("V3.1 tabular JSON SHA-256 changed before load")
    return raw


def _parse_version_key(name: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", name)
    return tuple(int(x) for x in nums) if nums else (0,)


def resolve_local_diag_bundle(
    config_dir: Path | None = None,
    *,
    preferred_quant: str = "q4_k_m",
    verify_sha256: bool = True,
    require_prompt_spec_match: bool = True,
    allow_quant_fallback: bool = False,
    allow_shadow_rc: bool = False,
    bundle_dir_override: Path | None = None,
) -> tuple[LocalDiagModelBundle | None, str | None]:
    """定位并校验本机模型包；未通过晋升门禁的 shadow_rc_only 包默认严禁加载至生产路径。"""
    if not verify_sha256 and os.environ.get("SMB_DEV_ALLOW_UNVERIFIED_GGUF") != "1":
        return None, "sha256_verification_required"
    shadow_permitted = allow_shadow_rc or (os.environ.get("SMB_LOCAL_DIAG_SHADOW") == "1")

    try:
        raw_candidates: list[Path] = []
        if bundle_dir_override is not None:
            raw_ov = bundle_dir_override.expanduser()
            if raw_ov.is_symlink():
                return None, "bundle_dir_symlink_forbidden"
            raw_candidates.append(raw_ov)
        env_dir = (os.environ.get("SMB_LOCAL_DIAG_MODEL_DIR") or "").strip()
        if env_dir:
            raw_env = Path(env_dir).expanduser()
            if raw_env.is_symlink():
                return None, "bundle_dir_symlink_forbidden"
            raw_candidates.append(raw_env)
        if config_dir is not None:
            raw_cfg = config_dir.expanduser()
            if raw_cfg.is_symlink():
                return None, "bundle_dir_symlink_forbidden"
            raw_models_root = raw_cfg / "models"
            if raw_models_root.is_symlink():
                return None, "bundle_dir_symlink_forbidden"
            if raw_models_root.is_dir():
                subs: list[Path] = []
                for sub in raw_models_root.glob("zhuoke-diag-*"):
                    if sub.is_symlink():
                        return None, "bundle_dir_symlink_forbidden"
                    if sub.is_dir():
                        subs.append(sub)
                subs.sort(key=lambda p: _parse_version_key(p.name), reverse=True)
                raw_candidates.extend(subs)

        for raw_bdir in raw_candidates:
            if raw_bdir.is_symlink():
                return None, "bundle_dir_symlink_forbidden"
            bdir = raw_bdir.resolve()
            manifest_p = bdir / "manifest.json"
            if not manifest_p.is_file() or manifest_p.is_symlink():
                continue
            manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict):
                return None, "manifest_json_invalid"
            b_fmt = str(manifest.get("bundle_format") or "")
            if b_fmt not in ("zhuoke-diag-bundle.v1", "zhuoke-diag-v3.1-hybrid"):
                return None, "manifest_format_mismatch"
            man_prompt_sha = str(manifest.get("prompt_spec_sha256") or "").strip()
            if require_prompt_spec_match and man_prompt_sha != PROMPT_SPEC_SHA256:
                return None, "manifest_prompt_spec_mismatch"

            # Hard production promotion gate enforcement (Round 2 Part A P0-1!)
            scope = str(manifest.get("deployment_scope") or "").strip()
            eval_sum = manifest.get("eval_summary")
            promoted = isinstance(eval_sum, dict) and (eval_sum.get("promote_v3") is True)
            eval_sha = (
                str(eval_sum.get("eval_report_sha256") or "").strip().lower()
                if isinstance(eval_sum, dict)
                else ""
            )
            is_prod_ok = (scope == "production") and promoted and (len(eval_sha) == 64)
            if not is_prod_ok and not shadow_permitted:
                return None, "bundle_not_promoted_for_production"
            eff_scope = "production" if is_prod_ok else "shadow_rc_only"

            allow_err = _check_bundle_dir_allowlist(bdir)
            if allow_err is not None:
                return None, allow_err

            if b_fmt == "zhuoke-diag-v3.1-hybrid":
                tab_meta = manifest.get("tabular_artifact")
                if not isinstance(tab_meta, dict):
                    return None, "manifest_missing_tabular_artifact"
                t_rel = str(tab_meta.get("file") or "").strip()
                if not t_rel or Path(t_rel).name != t_rel or t_rel in (".", ".."):
                    return None, "manifest_unsafe_filename"
                raw_tab = bdir / t_rel
                if raw_tab.is_symlink():
                    return None, "tabular_symlink_forbidden"
                tab_p = raw_tab.resolve()
                if tab_p.parent != bdir.resolve() or not tab_p.is_file():
                    return None, "tabular_file_missing"
                exp_t_bytes = int(tab_meta.get("bytes") or 0)
                act_t_bytes = tab_p.stat().st_size
                if (
                    exp_t_bytes <= 0
                    or act_t_bytes > _MAX_TABULAR_JSON_BYTES
                    or act_t_bytes != exp_t_bytes
                ):
                    return None, "tabular_size_mismatch"
                exp_t_sha = str(tab_meta.get("sha256") or "").strip().lower()
                if verify_sha256:
                    if len(exp_t_sha) != 64:
                        return None, "manifest_missing_sha256"
                    if _sha256_file_cached(tab_p) != exp_t_sha:
                        return None, "tabular_sha256_mismatch"
                return (
                    LocalDiagModelBundle(
                        bundle_dir=bdir,
                        model_id=str(manifest.get("model_id") or "zhuoke-diag-v3.1-hybrid"),
                        model_version=str(manifest.get("model_version") or "v3.1.0"),
                        schema_version=str(manifest.get("schema_version") or PROMPT_SPEC_VERSION),
                        prompt_spec_sha256=man_prompt_sha,
                        gguf_path=None,
                        quantization="pure_json_v3_1",
                        sha256=exp_t_sha,
                        bytes_size=act_t_bytes,
                        min_ram_gb=0.01,
                        deployment_scope=eff_scope,
                        bundle_format=b_fmt,
                        tabular_json_path=tab_p,
                    ),
                    None,
                )

            variants = manifest.get("variants")
            if not isinstance(variants, list) or not variants:
                return None, "manifest_no_variants"

            chosen = None
            for v in variants:
                if (
                    isinstance(v, dict)
                    and str(v.get("quantization", "")).lower() == preferred_quant.lower()
                ):
                    chosen = v
                    break
            if chosen is None and allow_quant_fallback and isinstance(variants[0], dict):
                chosen = variants[0]
            if chosen is None:
                return None, "preferred_quant_not_found"

            rel_name = str(chosen.get("file") or "").strip()
            if not rel_name or "/" in rel_name or "\\" in rel_name or ".." in rel_name:
                return None, "manifest_unsafe_filename"
            raw_gguf = bdir / rel_name
            if raw_gguf.is_symlink():
                return None, "gguf_symlink_forbidden"
            gguf_p = raw_gguf.resolve()
            if gguf_p.parent != bdir.resolve() or not gguf_p.is_file():
                return None, "gguf_file_missing"
            if not _verify_gguf_magic(gguf_p):
                return None, "gguf_magic_invalid"

            exp_bytes = int(chosen.get("bytes") or 0)
            act_bytes = gguf_p.stat().st_size
            if exp_bytes <= 0 or act_bytes != exp_bytes:
                return None, "gguf_size_mismatch"

            exp_sha = str(chosen.get("sha256") or "").strip().lower()
            if verify_sha256:
                if len(exp_sha) != 64:
                    return None, "manifest_missing_sha256"
                if _sha256_file_cached(gguf_p) != exp_sha:
                    return None, "gguf_sha256_mismatch"

            return (
                LocalDiagModelBundle(
                    bundle_dir=bdir,
                    model_id=str(manifest.get("model_id") or "zhuoke-growth-diag-3b"),
                    model_version=str(manifest.get("model_version") or "unknown"),
                    schema_version=str(manifest.get("schema_version") or PROMPT_SPEC_VERSION),
                    prompt_spec_sha256=man_prompt_sha,
                    gguf_path=gguf_p,
                    quantization=str(chosen.get("quantization") or "unknown"),
                    sha256=exp_sha,
                    bytes_size=act_bytes,
                    min_ram_gb=float(chosen.get("min_ram_gb") or 3.5),
                    deployment_scope=eff_scope,
                ),
                None,
            )
        return None, "model_bundle_not_installed"
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
        logger.warning("local_diag_bundle resolve failed safely: %s", type(exc).__name__)
        return None, f"manifest_invalid:{type(exc).__name__}"


def _extract_json_obj(raw: str) -> dict[str, Any] | None:
    text = str(raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        pass
    m = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if m:
        try:
            parsed = json.loads(m.group(0))
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None
    return None


def _build_prompt(
    task_type: TaskType,
    region_archetype: str,
    city_tier_3band: str,
    features: Mapping[str, Any],
    category_l1: str = "",
) -> str:
    allowed = ALLOWED_FEATURES_BY_TASK[task_type]
    filtered = {
        k: (
            None
            if (isinstance(features.get(k), float) and not math.isfinite(features[k]))
            else features.get(k)
        )
        for k in sorted(allowed)
    }
    feat_json = json.dumps(filtered, ensure_ascii=False, sort_keys=True, allow_nan=False)
    sys_p = SYSTEM_PROMPTS_V3[task_type]
    if task_type == "store_churn_diag":
        usr_p = (
            f"区域线级：{region_archetype} ({city_tier_3band})\n"
            f"门店T0特征快照：{feat_json}\n"
            "请输出增长诊断JSON："
        )
    elif task_type == "sku_quadrant_diag":
        usr_p = (
            f"区域线级：{region_archetype} ({city_tier_3band}) | 一级品类：{category_l1}\n"
            f"SKU T0特征快照：{feat_json}\n"
            "请输出保推控清诊断JSON："
        )
    else:
        usr_p = (
            f"区域线级：{region_archetype} ({city_tier_3band}) | 一级品类：{category_l1}\n"
            f"订单脱敏特征快照：{feat_json}\n"
            "请输出订单异常诊断JSON："
        )
    return f"{sys_p}\n\n{usr_p}"


def _sanitize_meta_text(val: str, field_name: str) -> str:
    s = str(val or "").strip()
    if not _SAFE_META_STR_RE.match(s) or _PII_VAL_RE.search(s) or "\n" in s or "\r" in s:
        raise ValueError(f"端侧诊断元字段 {field_name!r} 含非法字符或疑似 PII，已拒绝")
    return s


def _has_sufficient_features(task_type: TaskType, features: Mapping[str, Any]) -> bool:
    if task_type == "store_churn_diag":
        mu_r = _as_real_float(features.get("silence_to_interval_ratio"))
        if mu_r is None:
            return False
        if mu_r >= 2.0:
            return True
        return any(_as_real_float(features.get(k)) is not None for k in _STORE_SUPPORTING_KEYS)
    if task_type == "sku_quadrant_diag":
        gap = _as_real_float(features.get("days_since_last_sale_t0"))
        sr = _as_real_float(features.get("sales_to_median_sku_ratio"))
        gm = _as_real_float(features.get("gross_margin_rate"))
        return (gap is not None and gap >= 30) or (
            gap is not None and sr is not None and gm is not None
        )
    # order_margin_anomaly_diag: aligned strictly 1:1 with deterministic_fallback_label!
    sdiff = _as_real_float(features.get("sign_diff_to_sales_ratio"))
    deliv_r = _as_real_float(features.get("delivery_cost_to_gp_ratio"))
    ret_r = _as_real_float(features.get("return_to_sales_ratio"))
    promo_r = _as_real_float(features.get("promo_cost_to_sales_ratio"))
    gm_v = _as_real_float(features.get("gross_margin_rate"))
    return bool(
        (sdiff is not None and ret_r is not None and sdiff >= 0.05 and ret_r >= 0.05)
        or (deliv_r is not None and deliv_r > 1.0)
        or (ret_r is not None and ret_r >= 0.20)
        or (promo_r is not None and gm_v is not None and promo_r >= 0.08 and gm_v < 0.02)
        or (gm_v is not None and ret_r is not None and gm_v >= 0.06 and ret_r < 0.05)
    )


def _insufficient_data_result(
    task_type: TaskType,
    fallback_reason: str,
    *,
    features: Mapping[str, Any] | None = None,
) -> LocalDiagLabelResult:
    if (
        task_type == "order_margin_anomaly_diag"
        and features is not None
        and _as_real_float(features.get("gross_margin_rate")) is not None
        and _as_real_float(features.get("return_to_sales_ratio")) is not None
    ):
        rsn = "已核订单毛利或退货率处于临界灰区未触发规则，严禁臆断正常，转人工复核原单。"
        chk = "调取原单明细与退货签收记录交财务人工复核确认。"
        eff_reason = (
            "inconclusive_gray_zone_ratios"
            if fallback_reason == "insufficient_key_features"
            else fallback_reason
        )
    else:
        rsn = "关键核算比率特征缺失，严守三态原则绝不当零或正常处理。"
        chk = "先核查数据源字段覆盖度，补齐核心指标后再执行诊断。"
        eff_reason = fallback_reason
    return LocalDiagLabelResult(
        task_type=task_type,
        label="INSUFFICIENT_DATA",
        recommended_action="COLLECT_MISSING_DATA_FIRST",
        diagnosis_reason=rsn,
        lowest_cost_check=chk,
        source="insufficient_data",
        fallback_reason=eff_reason,
    )


def deterministic_fallback_label(
    task_type: TaskType,
    features: Mapping[str, Any],
    *,
    fallback_reason: str = "model_unavailable",
) -> LocalDiagLabelResult:
    """无模型或异常时的确定性规则回退（严格三态 NULL != 0，叙事满足 25..60 / 20..50 字）。"""
    if task_type == "store_churn_diag":
        mu_r = _as_real_float(features.get("silence_to_interval_ratio"))
        lo_r = _as_real_float(features.get("last_order_to_median_ratio"))
        ret_r = _as_real_float(features.get("return_to_sales_ratio"))
        if mu_r is None or (
            mu_r < 2.0
            and not any(_as_real_float(features.get(k)) is not None for k in _STORE_SUPPORTING_KEYS)
        ):
            return _insufficient_data_result(task_type, fallback_reason, features=features)
        reasons: list[str] = []
        if lo_r is not None and mu_r >= 1.4 and lo_r >= 1.45:
            reasons.append("post_stocking_digestion_lag")
            return LocalDiagLabelResult(
                task_type=task_type,
                label="FALSE_CHURN_POST_STOCKING",
                recommended_action="HOLD_WAIT_DIGESTION_NO_DISTURB",
                reason_codes=tuple(reasons),
                diagnosis_reason="末单批量显著偏大后静默期拉长，确定性规则回退判定为疑似消化期假流失。",
                lowest_cost_check="暂缓催单避免过度压货，到期前电话确认终端存货消化进度。",
                fallback_reason=fallback_reason,
            )
        if mu_r >= 2.0:
            if ret_r is not None and ret_r >= 0.15:
                reasons.append("high_return_reversal_anomaly")
            stock_note = "末单囤货信息待核" if lo_r is None else "未见大额囤货缓冲"
            return LocalDiagLabelResult(
                task_type=task_type,
                label="TRUE_CHURN_HIGH_RISK",
                recommended_action="ONSITE_VISIT_COMPETITOR_CHECK",
                reason_codes=tuple(reasons),
                diagnosis_reason=f"静默期超两倍周期且{stock_note}，确定性规则回退标记为高危流失风险。",
                lowest_cost_check="24小时内安排业务员上门核查排面、竞品切货及售后未结单。",
                fallback_reason=fallback_reason,
            )
        if mu_r >= 1.3:
            return LocalDiagLabelResult(
                task_type=task_type,
                label="EARLY_DRIFT_WARNING",
                recommended_action="ASSORTMENT_GAP_AND_PRICE_CHECK",
                diagnosis_reason="订货静默间隔较常态轻度拉长，确定性规则回退提示早期补货衰减预警。",
                lowest_cost_check="对照近期拿货单抽查断采主品缺口与业务员拜访覆盖记录。",
                fallback_reason=fallback_reason,
            )
        return LocalDiagLabelResult(
            task_type=task_type,
            label="ACTIVE_HEALTHY",
            recommended_action="MAINTAIN_AND_CROSS_SELL",
            diagnosis_reason="门店补货静默比处于常态区间，确定性规则回退判定为健康活跃状态。",
            lowest_cost_check="维持既有拜访与配送节奏，结合同商圈畅销缺口推进试铺。",
            fallback_reason=fallback_reason,
        )

    if task_type == "sku_quadrant_diag":
        gap = _as_real_float(features.get("days_since_last_sale_t0"))
        sr = _as_real_float(features.get("sales_to_median_sku_ratio"))
        gm = _as_real_float(features.get("gross_margin_rate"))
        promo_r_sk = _as_real_float(features.get("promo_cost_to_sales_ratio"))
        ret_r_sk = _as_real_float(features.get("return_to_sales_ratio"))
        sku_reasons: list[str] = []
        if gap is not None and gap >= 30:
            sku_reasons.append("long_tail_deadstock_risk")
            if promo_r_sk is not None and promo_r_sk >= 0.08:
                sku_reasons.append("promo_subsidy_negative_margin")
            if ret_r_sk is not None and ret_r_sk >= 0.15:
                sku_reasons.append("high_return_reversal_anomaly")
            return LocalDiagLabelResult(
                task_type=task_type,
                label="CUT_DEADSTOCK",
                recommended_action="CLEARANCE_OR_DELIST_SKU",
                reason_codes=tuple(dict.fromkeys(sku_reasons)),
                diagnosis_reason="期内连续30天以上无动销出货，长尾滞销占仓特征明确，纳入淘汰清理象限。",
                lowest_cost_check="核对库房可售余量与剩余效期，制定搭赠清库或停采方案。",
                fallback_reason=fallback_reason,
            )
        if gap is None or sr is None or gm is None:
            return _insufficient_data_result(task_type, fallback_reason, features=features)
        if promo_r_sk is not None and promo_r_sk >= 0.08:
            sku_reasons.append("promo_subsidy_negative_margin")
        if ret_r_sk is not None and ret_r_sk >= 0.15:
            sku_reasons.append("high_return_reversal_anomaly")
        rc_tup = tuple(dict.fromkeys(sku_reasons))
        if sr >= 1.5 and gm >= 0.14:
            return LocalDiagLabelResult(
                task_type=task_type,
                label="PROTECT_STAR",
                recommended_action="PROTECT_STOCK_AND_DISPLAY",
                reason_codes=rc_tup,
                diagnosis_reason="动销体量与毛利结构双高，属渠道核心支柱大单品，需重点守护不断货。",
                lowest_cost_check="锁定安全库存水位与重点店黄金陈列面，严防旺季断档。",
                fallback_reason=fallback_reason,
            )
        if sr < 1.5 and gm >= 0.18:
            return LocalDiagLabelResult(
                task_type=task_type,
                label="PUSH_POTENTIAL",
                recommended_action="EXPAND_STORE_DISTRIBUTION",
                reason_codes=rc_tup,
                diagnosis_reason="单品利润空间充足但当前动销体量与铺市率偏低，具备高潜扩铺放大价值。",
                lowest_cost_check="借同业态标杆店话术向空白网点小批试铺并跟踪首月复购。",
                fallback_reason=fallback_reason,
            )
        return LocalDiagLabelResult(
            task_type=task_type,
            label="CONTROL_TRAFFIC",
            recommended_action="CONTROL_PRICE_AND_BUNDLE_HIGH_MARGIN",
            reason_codes=rc_tup,
            diagnosis_reason="承担基础走量或毛利空间偏薄，需严控折让失血并通过组合搭配改善收益。",
            lowest_cost_check="收紧特价赠品审批底线，绑定高毛利潜力品组合打包出货。",
            fallback_reason=fallback_reason,
        )

    sdiff = _as_real_float(features.get("sign_diff_to_sales_ratio"))
    deliv_r = _as_real_float(features.get("delivery_cost_to_gp_ratio"))
    ret_r = _as_real_float(features.get("return_to_sales_ratio"))
    promo_r = _as_real_float(features.get("promo_cost_to_sales_ratio"))
    gm_v = _as_real_float(features.get("gross_margin_rate"))
    if sdiff is not None and ret_r is not None and sdiff >= 0.05 and ret_r >= 0.05:
        return LocalDiagLabelResult(
            task_type=task_type,
            label="SIGN_DIFF_RETURN_ANOMALY",
            recommended_action="CHECK_RETURN_ROOT_CAUSE_AND_QUALITY",
            reason_codes=("sign_diff_return_anomaly",),
            diagnosis_reason="签收差异率与退货占比同步异常偏高，存在装车漏发、途损或终端拒收风险。",
            lowest_cost_check="调取司机签收回执联与库房拣货复核记录，定位责任环节。",
            fallback_reason=fallback_reason,
        )
    if deliv_r is not None and deliv_r > 1.0:
        return LocalDiagLabelResult(
            task_type=task_type,
            label="DELIVERY_COST_NEGATIVE_MARGIN",
            recommended_action="SET_MIN_ORDER_THRESHOLD_OR_ROUTE_BATCH",
            reason_codes=("delivery_cost_negative_margin",),
            diagnosis_reason="履约配送成本已击穿整单毛利，属典型碎单或远线单笔配送亏损订单。",
            lowest_cost_check="复核该线路最低起送门槛，引导终端凑单或并入顺路波次合单。",
            fallback_reason=fallback_reason,
        )
    if ret_r is not None and ret_r >= 0.20:
        return LocalDiagLabelResult(
            task_type=task_type,
            label="HIGH_RETURN_REVERSAL_ANOMALY",
            recommended_action="CHECK_RETURN_ROOT_CAUSE_AND_QUALITY",
            reason_codes=("high_return_reversal_anomaly",),
            diagnosis_reason="整单退货冲红比例达到高位警戒线，疑似月末压货次月回流或临期集中退回。",
            lowest_cost_check="回查原单提报时间与退货入库原因码，区分破损与压货回流。",
            fallback_reason=fallback_reason,
        )
    if promo_r is not None and gm_v is not None and promo_r >= 0.08 and gm_v < 0.02:
        return LocalDiagLabelResult(
            task_type=task_type,
            label="PROMO_SUBSIDY_NEGATIVE_MARGIN",
            recommended_action="AUDIT_PROMO_CAP_AND_PRICE_FLOOR",
            reason_codes=("promo_subsidy_negative_margin",),
            diagnosis_reason="促销搭赠折让占比过高导致整单净毛利跌近盈亏线以下，存在过度补贴倒挂。",
            lowest_cost_check="核对随单搭赠审批上限与厂家后返凭证，封堵无返利裸补。",
            fallback_reason=fallback_reason,
        )
    if gm_v is not None and ret_r is not None and gm_v >= 0.06 and ret_r < 0.05:
        return LocalDiagLabelResult(
            task_type=task_type,
            label="NORMAL_HEALTHY_ORDER",
            recommended_action="NO_INTERVENTION_NORMAL",
            diagnosis_reason="已核订单毛利结构与退货冲红比率均处于健康常态区间，无异常失血信号。",
            lowest_cost_check="保持常规履约配送与期末对账节奏，无需额外人工干预处理。",
            fallback_reason=fallback_reason,
        )
    return _insufficient_data_result(task_type, fallback_reason, features=features)


_CANNED_NARRATIVES_BY_LABEL: dict[str, tuple[str, str]] = {
    "ACTIVE_HEALTHY": (
        "门店补货节奏与复购处于安全基线内，整体补货状态健康活跃。",
        "维持既有拜访与配送节奏，结合同商圈畅销缺口推进试铺。",
    ),
    "FALSE_CHURN_POST_STOCKING": (
        "末单批量显著高于常态中位，当前静默拉长符合大单备货后的库存消化期特征。",
        "暂缓催单避免过度压货，预计消化期末电话确认余量即可。",
    ),
    "EARLY_DRIFT_WARNING": (
        "门店补货节奏或动销斜率出现走弱信号，需及时跟进阻断早期流失。",
        "对照近两期拿货单排查断采主品缺口，优先电话或顺访纠偏。",
    ),
    "TRUE_CHURN_HIGH_RISK": (
        "静默期显著超两倍常态周期且停采风险高企，高危流失信号明确。",
        "24小时内上门核查冰柜排面、竞品切货与未结售后单。",
    ),
    "PROTECT_STAR": (
        "动销体量与毛利结构双高，属渠道核心支柱大单品，需重点守护不断货。",
        "锁定安全库存水位与重点店黄金陈列面，严防旺季断档。",
    ),
    "PUSH_POTENTIAL": (
        "单品利润空间充足但当前动销体量与铺市率偏低，具备高潜扩铺放大价值。",
        "借同业态标杆店话术向空白网点小批试铺并跟踪首月复购。",
    ),
    "CONTROL_TRAFFIC": (
        "承担基础走量或毛利空间偏薄，需严控折让失血并通过组合搭配改善收益。",
        "收紧特价赠品审批底线，绑定高毛利潜力品组合打包出货。",
    ),
    "CUT_DEADSTOCK": (
        "期内连续30天以上无动销出货，长尾滞销占仓特征明确，纳入淘汰清理象限。",
        "核对库房可售余量与剩余效期，制定搭赠清库或停采方案。",
    ),
    "NORMAL_HEALTHY_ORDER": (
        "已核订单毛利结构与退货冲红比率均处于健康常态区间，无异常失血信号。",
        "保持常规履约配送与期末对账节奏，无需额外人工干预处理。",
    ),
    "PROMO_SUBSIDY_NEGATIVE_MARGIN": (
        "促销搭赠折让占比过高导致整单净毛利跌近盈亏线以下，存在过度补贴倒挂。",
        "核对随单搭赠审批上限与厂家后返凭证，封堵无返利裸补。",
    ),
    "HIGH_RETURN_REVERSAL_ANOMALY": (
        "整单退货冲红比例达到高位警戒线，疑似月末压货次月回流或临期集中退回。",
        "回查原单提报时间与退货入库原因码，区分破损与压货回流。",
    ),
    "DELIVERY_COST_NEGATIVE_MARGIN": (
        "履约配送成本已击穿整单毛利，属典型碎单或远线单笔配送亏损订单。",
        "复核该线路最低起送门槛，引导终端凑单或并入顺路波次合单。",
    ),
    "SIGN_DIFF_RETURN_ANOMALY": (
        "签收差异率与退货占比同步异常偏高，存在装车漏发、途损或终端拒收风险。",
        "调取司机签收回执联与库房拣货复核记录，定位责任环节。",
    ),
}


def _ensure_narrative_bounds(label: str, reason: str, check: str) -> tuple[str, str]:
    canned_r, canned_c = _CANNED_NARRATIVES_BY_LABEL.get(
        label,
        (
            "模型已完成结构化特征诊断，请按建议动作执行终端核查与跟进。",
            "对照近期业务流水与终端陈列记录完成现场或电话复核。",
        ),
    )
    eff_r = reason if (25 <= len(reason) <= 60) else canned_r
    eff_c = check if (20 <= len(check) <= 50) else canned_c
    return eff_r, eff_c


def _apply_role_mask_result(
    result: LocalDiagLabelResult,
    *,
    viewer_role: str,
) -> LocalDiagLabelResult:
    if viewer_role in COST_VISIBLE_ROLES:
        return result
    filtered_reasons = tuple(
        rc for rc in result.reason_codes if rc not in _COST_SENSITIVE_REASON_CODES
    )
    label = result.label
    action = result.recommended_action
    reason = result.diagnosis_reason
    check = result.lowest_cost_check

    if result.task_type == "order_margin_anomaly_diag" and label in (
        "PROMO_SUBSIDY_NEGATIVE_MARGIN",
        "DELIVERY_COST_NEGATIVE_MARGIN",
    ):
        label = "RESTRICTED_MARGIN_SIGNAL"
        action = "CONTACT_FINANCE_OR_BOSS"
        reason = "该订单含成本与毛利敏感异常信号，当前业务岗位无权查看财务明细。"
        check = "请将该单号转交财务或老板在管理视角下复核原单核算明细。"
    elif result.task_type == "sku_quadrant_diag" and label != "INSUFFICIENT_DATA":
        if action == "CONTROL_PRICE_AND_BUNDLE_HIGH_MARGIN":
            action = "CONTROL_PRICE_AND_PROTECT_VOLUME"
        reason = "货盘动销分层执行建议已生成（敏感财务比率已按当前岗位权限隐藏）。"
        if _COST_TEXT_RE.search(check):
            check = "按动销节奏做好终端核心排面巡检、库存水位与剩余效期跟进。"
    if _COST_TEXT_RE.search(reason):
        reason = "门店补货节奏与动销风险预警已生成（敏感财务细节已按岗位权限隐藏）。"
    if _COST_TEXT_RE.search(check):
        check = "核查终端在售品项缺口、陈列排面与近期业务员拜访覆盖记录。"

    return LocalDiagLabelResult(
        task_type=result.task_type,
        label=label,
        recommended_action=action,
        reason_codes=filtered_reasons,
        diagnosis_reason=reason,
        lowest_cost_check=check,
        source=result.source,
        model_version=result.model_version,
        fallback_reason=result.fallback_reason,
        latency_ms=result.latency_ms,
        read_only=True,
        extra=dict(result.extra),
    )


def strip_sensitive_diag_fields(
    result: LocalDiagLabelResult,
    *,
    viewer_role: str = "sales",
) -> dict[str, Any]:
    """岗位脱敏出口：非 COST_VISIBLE_ROLES 全任务剥离成本/毛利/促销字段与文本。"""
    return _apply_role_mask_result(result, viewer_role=viewer_role).to_dict()


_V31_DRIVER_ZH: dict[str, tuple[str, str]] = {
    "t0_order_freq": ("期内高频复购", "累计下单偏少"),
    "active_span_days": ("长期稳定在网", "在网跨度偏短"),
    "freq_per_30d": ("月均高频复购", "月均频次稀疏"),
    "avg_reorder_interval_days": ("补货周期紧凑", "补货间隔偏长"),
    "days_since_last_order": ("近期刚有补货", "末单静默拉长"),
    "silence_to_interval_ratio": ("静默比常态", "静默比拉长"),
    "last_order_to_median_ratio": ("末单量稳健", "末单量异动"),
    "return_to_sales_ratio": ("退货率极低", "退货率偏高"),
    "t0_h2_vs_h1_sales_ratio": ("后半程走强", "后半程走弱"),
    "salesman_order_share": ("拜访跟单稳", "拜访覆盖弱"),
    "self_order_share": ("自主补货稳", "纯自助缺拜访"),
    "promo_cost_to_sales_ratio": ("促销折让温和", "促销补贴偏高"),
    "negative_gp_line_ratio": ("毛利结构健康", "负毛利行偏高"),
    "sku_breadth_per_30d": ("品项宽度充足", "进货品项偏窄"),
    "sku_breadth_h2_to_h1_ratio": ("在售品项扩充", "进货品项收缩"),
    "cat_breadth_t0_total": ("跨品类粘性强", "单品类易被切"),
    "cat_breadth_h2_to_h1_ratio": ("品类覆盖稳定", "采购品类萎缩"),
    "top3_anchor_sku_retained_share_h2": ("核心主品稳固", "核心主品断采"),
    "last_gap_to_earlier_median_ratio": ("补货间隔平稳", "补货间隔加速拉长"),
    "last2_orders_to_median_ratio": ("近两单量稳定", "近两单量缩水"),
    "order_amt_cv": ("单均金额平稳", "单均金额剧烈波动"),
    "salesman_share_h2_minus_h1": ("后半程拜访增强", "后半程跟单下滑"),
    "late14d_ret_ratio_delta": ("近期退货平稳", "近期退货抬头"),
    "store_h2_vs_h1_rel_city_median": ("走势优于同城", "走势弱于同城"),
}

_MAX_TREES_PER_TARGET = 1000
_MAX_NODES_PER_TREE = 64
_MAX_TREE_DEPTH = 32


def _require_finite_v31(val: Any, ctx: str) -> float:
    f = _as_real_float(val)
    if f is None:
        raise ValueError(f"Non-finite or invalid float in {ctx}: {val!r}")
    return f


def _validate_sorted_knots_v31(raw_list: Any, ctx: str) -> list[float]:
    if not isinstance(raw_list, list) or len(raw_list) < 5 or len(raw_list) > 5000:
        raise ValueError(f"Invalid knots length in {ctx}")
    out = [_require_finite_v31(x, ctx) for x in raw_list]
    for idx in range(1, len(out)):
        if out[idx] < out[idx - 1]:
            raise ValueError(f"Unsorted knots in {ctx} at index {idx}")
    return out


def _validate_target_spec_v31(tspec: Any, n_features: int, ctx: str) -> None:
    if not isinstance(tspec, Mapping):
        raise ValueError(f"Missing target spec dict in {ctx}")
    w_lr = _require_finite_v31(tspec.get("blend_lr_weight", 0.5), f"{ctx}.blend_lr_weight")
    if not (0.0 <= w_lr <= 1.0):
        raise ValueError(f"blend_lr_weight out of [0, 1] in {ctx}: {w_lr}")
    lr = tspec.get("logreg")
    if not isinstance(lr, Mapping):
        raise ValueError(f"Missing logreg dict in {ctx}")
    _require_finite_v31(lr.get("intercept"), f"{ctx}.logreg.intercept")
    for arr_k in ("impute_median", "scaler_mean", "scaler_scale", "coef"):
        arr = lr.get(arr_k)
        if not isinstance(arr, list) or len(arr) != n_features:
            raise ValueError(f"{ctx}.logreg.{arr_k} length != {n_features}")
        for x in arr:
            _require_finite_v31(x, f"{ctx}.logreg.{arr_k}")
    gb = tspec.get("gbdt")
    if not isinstance(gb, Mapping):
        raise ValueError(f"Missing gbdt dict in {ctx}")
    _require_finite_v31(gb.get("baseline_prediction"), f"{ctx}.gbdt.baseline")
    trees = gb.get("trees")
    if not isinstance(trees, list) or not (1 <= len(trees) <= _MAX_TREES_PER_TARGET):
        raise ValueError(f"Invalid trees count in {ctx}.gbdt")
    for t_i, tree in enumerate(trees):
        if not isinstance(tree, list) or not (1 <= len(tree) <= _MAX_NODES_PER_TREE):
            raise ValueError(f"Invalid node count in {ctx}.gbdt.trees[{t_i}]")
        n_nodes = len(tree)
        for n_i, nd in enumerate(tree):
            if not isinstance(nd, Mapping) or not isinstance(nd.get("is_leaf"), bool):
                raise ValueError(f"Malformed node {ctx}.gbdt.trees[{t_i}][{n_i}]")
            _require_finite_v31(nd.get("value"), f"{ctx}.tree[{t_i}][{n_i}].value")
            if not nd["is_leaf"]:
                feat = nd.get("feature")
                left = nd.get("left")
                right = nd.get("right")
                m_left = nd.get("missing_go_to_left")
                if (
                    not isinstance(feat, int)
                    or isinstance(feat, bool)
                    or not (0 <= feat < n_features)
                    or not isinstance(left, int)
                    or isinstance(left, bool)
                    or not (0 <= left < n_nodes)
                    or not isinstance(right, int)
                    or isinstance(right, bool)
                    or not (0 <= right < n_nodes)
                    or left == n_i
                    or right == n_i
                    or not isinstance(m_left, bool)
                ):
                    raise ValueError(f"Out-of-bounds/invalid split node {ctx}.tree[{t_i}][{n_i}]")
                _require_finite_v31(
                    nd.get("num_threshold"), f"{ctx}.tree[{t_i}][{n_i}].num_threshold"
                )
        visited: set[int] = set()
        leaf_count = 0
        stack: list[tuple[int, int, frozenset[int]]] = [(0, 0, frozenset({0}))]
        while stack:
            cur, depth, ancestors = stack.pop()
            if depth > _MAX_TREE_DEPTH:
                raise ValueError(f"Tree depth > {_MAX_TREE_DEPTH} in {ctx}.tree[{t_i}]")
            visited.add(cur)
            cur_nd = tree[cur]
            if cur_nd["is_leaf"]:
                leaf_count += 1
                continue
            for child in (int(cur_nd["left"]), int(cur_nd["right"])):
                if child in ancestors or child in visited:
                    raise ValueError(
                        f"Cycle or shared-node DAG detected in {ctx}.tree[{t_i}] -> node {child}"
                    )
                stack.append((child, depth + 1, ancestors | {child}))
        if leaf_count == 0 or len(visited) != n_nodes:
            raise ValueError(f"Unreachable nodes or zero leaves in {ctx}.tree[{t_i}]")


def _sigmoid_safe(x: float) -> float:
    if x >= 35.0:
        return 1.0
    if x <= -35.0:
        return 0.0
    return 1.0 / (1.0 + math.exp(-x))


def _midpoint_ecdf(knots: Sequence[float], val: float) -> float:
    n = len(knots)
    if n == 0:
        return 0.5
    lo = bisect_left(knots, val)
    hi = bisect_right(knots, val)
    return round((lo + 0.5 * (hi - lo)) / float(n), 8)


class _PureTabularV31Runner:
    """零依赖、零 pickle 的 V3.1 纯 JSON 轻量三层推理内核（< 0.1 ms，与训练侧位级对齐）。

    安全不变量：
    - 加载期完整校验 JSON 结构（升序分位结、向量维度对齐、树节点/特征下标越界与自环防护）；
    - 非 `COST_VISIBLE_ROLES`（如 `sales`）强制路由至纯动销子头 `sales9` / `legacy6`，
      从物理上杜绝利用结论翻转反推毛利率/促销费率的侧信道（Margin-Oracle Prevention）；
    - 非门店任务（SKU / 订单）走 Layer 1 确定性规则，如实标注 `source="deterministic_fallback"`。
    """

    def __init__(self, doc: Mapping[str, Any]) -> None:
        if not isinstance(doc, Mapping) or doc.get("schema_version") != "zhuoke-tabular-risk.v3.1":
            sv = doc.get("schema_version") if isinstance(doc, Mapping) else None
            raise ValueError(f"Unsupported tabular schema_version: {sv!r}")
        raw_th = doc.get("thresholds")
        if not isinstance(raw_th, Mapping):
            raise ValueError("Missing thresholds dict in V3.1 tabular spec")
        self.thresholds: dict[str, float] = {}
        for req_th in ("tau_drop", "tau_true_churn", "tau_false_churn_stop"):
            val = _require_finite_v31(raw_th.get(req_th), f"thresholds.{req_th}")
            if not (0.0 < val < 1.0):
                raise ValueError(f"Threshold {req_th} out of (0, 1): {val}")
            self.thresholds[req_th] = val
        if self.thresholds["tau_true_churn"] > self.thresholds["tau_false_churn_stop"]:
            raise ValueError(
                "Invalid threshold ordering: tau_true_churn must be <= tau_false_churn_stop"
            )

        raw_ref = doc.get("reference_knots")
        if not isinstance(raw_ref, Mapping) or not raw_ref:
            raise ValueError("Missing reference_knots in V3.1 tabular spec")
        self.ref_knots: dict[str, list[float]] = {
            str(k): _validate_sorted_knots_v31(v, f"reference_knots.{k}")
            for k, v in raw_ref.items()
        }

        self.ctx_knots: dict[str, dict[str, list[float]]] = {}
        raw_ctx = doc.get("contextual_knots") or {}
        if not isinstance(raw_ctx, Mapping):
            raise ValueError("Invalid contextual_knots root in V3.1 tabular spec")
        for ck, fmap in raw_ctx.items():
            if not isinstance(fmap, Mapping):
                raise ValueError(f"Invalid contextual_knots[{ck!r}]")
            self.ctx_knots[str(ck)] = {
                str(fk): _validate_sorted_knots_v31(fv, f"contextual_knots[{ck!r}].{fk}")
                for fk, fv in fmap.items()
            }

        raw_heads = doc.get("heads")
        if not isinstance(raw_heads, Mapping):
            raise ValueError("Missing heads dict in V3.1 tabular spec")
        self.heads: dict[str, dict[str, Any]] = {}
        for req in ("full22", "canonical11", "sales9", "legacy6"):
            if req not in raw_heads or not isinstance(raw_heads[req], Mapping):
                if req == "full22":
                    continue
                raise ValueError(f"Missing required V3.1 sub-head: {req}")
            hdoc = dict(raw_heads[req])
            fnames = hdoc.get("feature_names")
            if (
                not isinstance(fnames, list)
                or not fnames
                or not all(isinstance(x, str) and x for x in fnames)
            ):
                raise ValueError(f"Invalid feature_names in head {req}")
            unmapped = [f for f in fnames if f not in _V31_DRIVER_ZH]
            if unmapped:
                raise ValueError(f"Head {req} contains unmapped driver feature(s): {unmapped}")
            if req in ("sales9", "legacy6") and (set(fnames) & _COST_FEATURE_KEYS):
                raise ValueError(
                    f"Margin-oracle defense violation: non-cost head {req} contains cost features!"
                )
            _validate_target_spec_v31(
                hdoc.get("drop_or_stop"), len(fnames), f"heads.{req}.drop_or_stop"
            )
            _validate_target_spec_v31(
                hdoc.get("silent_stop"), len(fnames), f"heads.{req}.silent_stop"
            )
            self.heads[req] = hdoc

    def _knots_for(self, col: str, region: str, tier: str) -> list[float] | None:
        if region and region in self.ctx_knots and col in self.ctx_knots[region]:
            return self.ctx_knots[region][col]
        if tier and tier in self.ctx_knots and col in self.ctx_knots[tier]:
            return self.ctx_knots[tier][col]
        return self.ref_knots.get(col)

    @staticmethod
    def _eval_target(
        spec: Mapping[str, Any], pvec: Sequence[float | None]
    ) -> tuple[float, list[float]]:
        lr_s = spec["logreg"]
        meds = lr_s["impute_median"]
        means = lr_s["scaler_mean"]
        scales = lr_s["scaler_scale"]
        coefs = lr_s["coef"]
        if len(pvec) != len(coefs):
            raise ValueError(f"pvec length {len(pvec)} != coef length {len(coefs)}")
        logit = float(lr_s["intercept"])
        contribs: list[float] = []
        for idx, rv in enumerate(pvec):
            xv = float(meds[idx]) if rv is None else float(rv)
            sc = float(scales[idx]) if float(scales[idx]) != 0.0 else 1.0
            c = float(coefs[idx]) * ((xv - float(means[idx])) / sc)
            contribs.append(c)
            logit += c
        p_lr = _sigmoid_safe(logit)

        gb_s = spec["gbdt"]
        raw = float(gb_s["baseline_prediction"])
        n_feats = len(pvec)
        for tree in gb_s["trees"]:
            nd_i = 0
            steps = 0
            n_nodes = len(tree)
            while not tree[nd_i]["is_leaf"]:
                steps += 1
                if steps > 32:
                    raise RuntimeError("Corrupted tree exceeded max_steps=32")
                nd = tree[nd_i]
                f_idx = int(nd["feature"])
                if f_idx < 0 or f_idx >= n_feats:
                    raise IndexError(f"Tree feature index {f_idx} out of [0, {n_feats})")
                fv = pvec[f_idx]
                if fv is None or math.isnan(fv):
                    nxt = int(nd["left"]) if nd["missing_go_to_left"] else int(nd["right"])
                elif fv <= float(nd["num_threshold"]):
                    nxt = int(nd["left"])
                else:
                    nxt = int(nd["right"])
                if nxt < 0 or nxt >= n_nodes:
                    raise IndexError(f"Tree child index {nxt} out of [0, {n_nodes})")
                nd_i = nxt
            raw += float(tree[nd_i]["value"])
        p_gb = _sigmoid_safe(raw)
        w_lr = float(spec.get("blend_lr_weight", 0.5))
        return (w_lr * p_lr + (1.0 - w_lr) * p_gb), contribs

    def infer_three_layer(
        self,
        task_type: TaskType,
        clean_feats: Mapping[str, Any],
        *,
        cost_visible: bool,
        region_archetype: str,
        city_tier_3band: str,
        model_version: str,
        shadow_mode: bool,
        t0_monotonic: float,
    ) -> LocalDiagLabelResult:
        if task_type != "store_churn_diag":
            fb = deterministic_fallback_label(
                task_type, clean_feats, fallback_reason="v3_1_layer1_deterministic_rule"
            )
            return LocalDiagLabelResult(
                task_type=task_type,
                label=fb.label,
                recommended_action=fb.recommended_action,
                reason_codes=fb.reason_codes,
                diagnosis_reason=fb.diagnosis_reason,
                lowest_cost_check=fb.lowest_cost_check,
                source=fb.source,
                model_version="",
                fallback_reason=fb.fallback_reason,
                latency_ms=(time.monotonic() - t0_monotonic) * 1000.0,
            )

        enr: dict[str, float] = {}
        for k, v in clean_feats.items():
            fv = _as_real_float(v)
            if fv is not None:
                enr[k] = fv
        mu_r = enr.get("silence_to_interval_ratio")
        if mu_r is None:
            raise ValueError("silence_to_interval_ratio is required for store_churn_diag")

        if "t0_second_half_vs_first_half_trend" in enr:
            enr["t0_h2_vs_h1_sales_ratio"] = min(5.0, enr["t0_second_half_vs_first_half_trend"])
        if (
            "t0_order_freq" in enr
            and "avg_reorder_interval_days" in enr
            and "days_since_last_order" in enr
            and enr["t0_order_freq"] >= 1.0
        ):
            enr["active_span_days"] = (enr["t0_order_freq"] - 1.0) * max(
                1.0, enr["avg_reorder_interval_days"]
            ) + max(0.0, enr["days_since_last_order"])

        has_cost = cost_visible and any(
            k in enr for k in ("promo_cost_to_sales_ratio", "negative_gp_line_ratio")
        )
        has_v3_nc = any(
            k in enr
            for k in ("t0_h2_vs_h1_sales_ratio", "salesman_order_share", "self_order_share")
        )
        hname = "canonical11" if has_cost else ("sales9" if has_v3_nc else "legacy6")
        hspec = self.heads[hname]
        cols: list[str] = list(hspec["feature_names"])
        pvec: list[float | None] = []
        for col in cols:
            val = enr.get(col)
            knots = (
                self._knots_for(col, region_archetype, city_tier_3band) if val is not None else None
            )
            pvec.append(
                _midpoint_ecdf(knots, val) if (val is not None and knots is not None) else None
            )

        pd_raw, contribs = self._eval_target(hspec["drop_or_stop"], pvec)
        ps_raw, _ = self._eval_target(hspec["silent_stop"], pvec)
        pd = round(pd_raw, 6)
        ps = round(ps_raw, 6)

        lo_r = enr.get("last_order_to_median_ratio")
        ret_r = enr.get("return_to_sales_ratio")
        trend = enr.get("t0_second_half_vs_first_half_trend")
        if trend is None:
            trend = enr.get("t0_h2_vs_h1_sales_ratio")
        sm_sh = enr.get("salesman_order_share")
        promo_r = enr.get("promo_cost_to_sales_ratio") if cost_visible else None

        tau_drop = self.thresholds["tau_drop"]
        tau_tc = self.thresholds["tau_true_churn"]
        tau_fc = self.thresholds["tau_false_churn_stop"]

        if mu_r >= 2.0:
            if lo_r is not None and lo_r >= 1.45 and ps < tau_fc:
                verdict = "FALSE_CHURN_POST_STOCKING"
            elif ps >= tau_tc:
                verdict = "TRUE_CHURN_HIGH_RISK"
            elif pd >= tau_drop:
                verdict = "EARLY_DRIFT_WARNING"
            else:
                verdict = "ACTIVE_HEALTHY"
        elif mu_r >= 1.4 and lo_r is not None and lo_r >= 1.45:
            verdict = "EARLY_DRIFT_WARNING" if ps >= tau_fc else "FALSE_CHURN_POST_STOCKING"
        else:
            verdict = "EARLY_DRIFT_WARNING" if pd >= tau_drop else "ACTIVE_HEALTHY"

        reasons: list[str] = []
        if verdict == "FALSE_CHURN_POST_STOCKING":
            reasons.append("post_stocking_digestion_lag")
        if trend is not None and trend < 0.80 and verdict == "EARLY_DRIFT_WARNING":
            reasons.append("seasonal_swing_false_churn")
        if (
            sm_sh is not None
            and sm_sh < 0.25
            and verdict in ("EARLY_DRIFT_WARNING", "TRUE_CHURN_HIGH_RISK")
        ):
            reasons.append("self_order_low_visit_gap")
        if ret_r is not None and ret_r >= 0.15:
            reasons.append("high_return_reversal_anomaly")
        if cost_visible and promo_r is not None and promo_r >= 0.08:
            reasons.append("promo_subsidy_negative_margin")

        pos_d: list[tuple[float, str]] = []
        neg_d: list[tuple[float, str]] = []
        for col, cv, pv in zip(cols, contribs, pvec, strict=True):
            if pv is None or (not cost_visible and col in _COST_FEATURE_KEYS):
                continue
            g_zh, r_zh = _V31_DRIVER_ZH.get(col, (col, col))
            if cv > 0.04:
                pos_d.append((cv, r_zh))
            elif cv < -0.04:
                neg_d.append((-cv, g_zh))
        pos_d.sort(key=lambda x: -x[0])
        neg_d.sort(key=lambda x: -x[0])
        pos_tags = tuple(dict.fromkeys(lbl for _, lbl in pos_d))[:2]
        neg_tags = tuple(dict.fromkeys(lbl for _, lbl in neg_d))[:2]
        p_txt = "、".join(pos_tags) if pos_tags else "补货频次与动销斜率走弱"
        n_txt = "、".join(neg_tags) if neg_tags else "补货节奏与复购平稳"

        if verdict == "TRUE_CHURN_HIGH_RISK":
            if lo_r is None:
                stock_clause = "末单囤货信息待核"
            elif lo_r >= 1.45:
                stock_clause = "虽末单偏大但停采概率高企"
            else:
                stock_clause = "无大单囤货缓冲"
            rsn = f"静默比超2倍且{stock_clause}，叠加{p_txt}，高危流失风险显著。"
            chk = "24小时内上门核查冰柜排面、竞品切货与未结售后单。"
        elif verdict == "FALSE_CHURN_POST_STOCKING":
            rsn = "末单批量显著高于常态中位，当前静默拉长符合大单备货后的库存消化期特征。"
            chk = "暂缓催单避免过度压货，预计消化期末电话确认余量即可。"
        elif verdict == "EARLY_DRIFT_WARNING":
            if mu_r >= 2.0:
                rsn = f"静默期已越2倍线但未达硬停采阈值，叠加{p_txt}，列入衰减预警。"
            else:
                rsn = f"静默期尚未达2倍线，但城内分位风险层识别到{p_txt}，呈早期衰减。"
            chk = "对照近两期拿货单排查断采主品缺口，优先电话或顺访纠偏。"
        else:
            if mu_r >= 2.0:
                rsn = f"虽静默期暂越2倍线，但门店{n_txt}且停采风险低于阈值，暂维持健康观察。"
            else:
                rsn = f"门店{n_txt}，城内分位流失风险处于安全基线内，整体补货状态健康活跃。"
            chk = "维持既有拜访与配送节奏，结合同商圈畅销缺口推进试铺。"

        return LocalDiagLabelResult(
            task_type=task_type,
            label=verdict,
            recommended_action=CANONICAL_LABEL_ACTION[verdict],
            reason_codes=tuple(dict.fromkeys(reasons)),
            diagnosis_reason=rsn,
            lowest_cost_check=chk,
            source="local_model_shadow" if shadow_mode else "local_model",
            model_version=model_version,
            fallback_reason=None,
            latency_ms=(time.monotonic() - t0_monotonic) * 1000.0,
        )


def _load_cached_tabular_runner(tab_path: Path, *, expected_sha256: str) -> _PureTabularV31Runner:
    """进程内线程安全热缓存：复用已通过 SHA-256 与树拓扑校验的 V3.1 Runner（文件变更即刻失效）。"""
    if tab_path.is_symlink():
        raise ValueError(f"Symlink file blocked: {tab_path}")
    st = os.stat(tab_path, follow_symlinks=False)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Not a regular file: {tab_path}")
    cache_key = (
        str(tab_path),
        int(st.st_ino),
        int(st.st_ctime_ns),
        int(st.st_mtime_ns),
        int(st.st_size),
        expected_sha256.lower(),
    )
    with _TABULAR_RUNNER_LOCK:
        cached = _TABULAR_RUNNER_CACHE.get(cache_key)
    if cached is not None:
        return cached
    raw_tab = _read_verified_regular_file_once(tab_path, expected_sha256=expected_sha256)
    tab_doc = json.loads(raw_tab.decode("utf-8"))
    if not isinstance(tab_doc, dict):
        raise ValueError("V3.1 tabular JSON root must be a JSON object")
    runner = _PureTabularV31Runner(tab_doc)
    with _TABULAR_RUNNER_LOCK:
        if len(_TABULAR_RUNNER_CACHE) >= 8:
            _TABULAR_RUNNER_CACHE.clear()
        _TABULAR_RUNNER_CACHE[cache_key] = runner
    return runner


class LocalDiagModelClient:
    """本机回环 `llama-server` 或 V3.1 纯 JSON 轻量诊断客户端（并发保护+熔断+岗位脱敏）。"""

    def __init__(
        self,
        endpoint_url: str | None = None,
        *,
        model_version: str = "",
        api_key: str = "",
        bundle: LocalDiagModelBundle | None = None,
        shadow_mode: bool = False,
        timeout_seconds: float = 10.0,
        max_concurrency: int = 2,
    ) -> None:
        self.endpoint_url: str | None = _assert_loopback_url(endpoint_url) if endpoint_url else None
        self.model_version = model_version or (bundle.model_version if bundle else "")
        self._api_key = api_key
        bundle_forces_shadow = bundle is not None and bundle.deployment_scope != "production"
        self.shadow_mode = bool(shadow_mode or bundle_forces_shadow)
        self.timeout_seconds = max(0.5, float(timeout_seconds))
        self._sem = threading.BoundedSemaphore(max(1, int(max_concurrency)))
        self._tabular_runner: _PureTabularV31Runner | None = None
        if bundle is not None and bundle.tabular_json_path is not None:
            self._tabular_runner = _load_cached_tabular_runner(
                bundle.tabular_json_path,
                expected_sha256=bundle.sha256,
            )

    def diagnose_one(
        self,
        task_type: TaskType,
        features: Mapping[str, Any],
        *,
        viewer_role: str = "sales",
        region_archetype: str = "通用分销样本",
        city_tier_3band: str = "tier_3_and_below",
        category_l1: str = "",
    ) -> LocalDiagLabelResult:
        clean_feats = _sanitize_feature_payload(features, task_type=task_type)
        clean_region = _sanitize_meta_text(region_archetype, "region_archetype")
        clean_tier = _sanitize_meta_text(city_tier_3band, "city_tier_3band")
        clean_cat = _sanitize_meta_text(category_l1, "category_l1")
        # Mandatory pre-inference cost stripping for non-cost roles (never even sent to prompt!)
        if viewer_role not in COST_VISIBLE_ROLES:
            for ck in _COST_FEATURE_KEYS:
                if ck in clean_feats:
                    clean_feats[ck] = None

        if not _has_sufficient_features(task_type, clean_feats):
            return _apply_role_mask_result(
                _insufficient_data_result(
                    task_type, "insufficient_key_features", features=clean_feats
                ),
                viewer_role=viewer_role,
            )

        if self._tabular_runner is not None:
            t0_tab = time.monotonic()
            try:
                tab_res = self._tabular_runner.infer_three_layer(
                    task_type,
                    clean_feats,
                    cost_visible=(viewer_role in COST_VISIBLE_ROLES),
                    region_archetype=clean_region,
                    city_tier_3band=clean_tier,
                    model_version=self.model_version or "v3.1.0",
                    shadow_mode=self.shadow_mode,
                    t0_monotonic=t0_tab,
                )
                return _apply_role_mask_result(tab_res, viewer_role=viewer_role)
            except Exception as exc:
                logger.warning(
                    "local_diag_model V3.1 tabular fallback on %s: %s",
                    task_type,
                    type(exc).__name__,
                )
                return _apply_role_mask_result(
                    deterministic_fallback_label(
                        task_type,
                        clean_feats,
                        fallback_reason=f"tabular_error:{type(exc).__name__}",
                    ),
                    viewer_role=viewer_role,
                )

        if not self.endpoint_url:
            return _apply_role_mask_result(
                deterministic_fallback_label(
                    task_type, clean_feats, fallback_reason="endpoint_not_configured"
                ),
                viewer_role=viewer_role,
            )

        t0 = time.monotonic()
        prompt = _build_prompt(
            task_type, clean_region, clean_tier, clean_feats, category_l1=clean_cat
        )
        acquired = self._sem.acquire(timeout=min(self.timeout_seconds, 2.0))
        if not acquired:
            return _apply_role_mask_result(
                deterministic_fallback_label(
                    task_type, clean_feats, fallback_reason="concurrency_limit_reached"
                ),
                viewer_role=viewer_role,
            )
        try:
            headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
            body = {
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.0,
                "repeat_penalty": 1.0,
                "seed": 42,
                "max_tokens": MAX_GENERATION_TOKENS,
                "stream": False,
            }
            with httpx.Client(timeout=self.timeout_seconds, trust_env=False) as client:
                resp = client.post(
                    f"{self.endpoint_url}/v1/chat/completions", json=body, headers=headers
                )
            if resp.status_code != 200:
                res = deterministic_fallback_label(
                    task_type, clean_feats, fallback_reason=f"http_{resp.status_code}"
                )
                return _apply_role_mask_result(res, viewer_role=viewer_role)

            data = resp.json()
            content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
            obj = _extract_json_obj(str(content))
            if obj is None:
                res = deterministic_fallback_label(
                    task_type, clean_feats, fallback_reason="invalid_json_output"
                )
                return _apply_role_mask_result(res, viewer_role=viewer_role)

            lkey = _label_field_for_task(task_type)
            allowed_labels, allowed_actions = _allowed_enums_for_task(task_type)
            pred_label = str(obj.get(lkey) or "").strip()
            pred_action = str(obj.get("recommended_action") or "").strip()
            if pred_label not in allowed_labels or pred_action not in allowed_actions:
                res = deterministic_fallback_label(
                    task_type, clean_feats, fallback_reason="out_of_enum_output"
                )
                return _apply_role_mask_result(res, viewer_role=viewer_role)
            if CANONICAL_LABEL_ACTION.get(pred_label) != pred_action:
                res = deterministic_fallback_label(
                    task_type, clean_feats, fallback_reason="inconsistent_label_action"
                )
                return _apply_role_mask_result(res, viewer_role=viewer_role)

            raw_reason = str(obj.get("diagnosis_reason") or "").strip()
            raw_check = str(obj.get("lowest_cost_check") or "").strip()
            if _MONEY_OR_URL_RE.search(raw_reason) or _MONEY_OR_URL_RE.search(raw_check):
                res = deterministic_fallback_label(
                    task_type, clean_feats, fallback_reason="model_money_or_url_blocked"
                )
                return _apply_role_mask_result(res, viewer_role=viewer_role)
            reason_txt, check_txt = _ensure_narrative_bounds(pred_label, raw_reason, raw_check)

            task_allowed_rc = ALLOWED_REASON_CODES_BY_TASK[task_type]
            raw_reasons = obj.get("reason_codes")
            reason_codes: tuple[str, ...] = ()
            if isinstance(raw_reasons, list):
                reason_codes = tuple(
                    dict.fromkeys(str(rc) for rc in raw_reasons if str(rc) in task_allowed_rc)
                )

            raw_res = LocalDiagLabelResult(
                task_type=task_type,
                label=pred_label,
                recommended_action=pred_action,
                reason_codes=reason_codes,
                diagnosis_reason=reason_txt,
                lowest_cost_check=check_txt,
                source="local_model_shadow" if self.shadow_mode else "local_model",
                model_version=self.model_version,
                fallback_reason=None,
                latency_ms=(time.monotonic() - t0) * 1000.0,
            )
            return _apply_role_mask_result(raw_res, viewer_role=viewer_role)
        except httpx.TimeoutException:
            return _apply_role_mask_result(
                deterministic_fallback_label(
                    task_type, clean_feats, fallback_reason="inference_timeout"
                ),
                viewer_role=viewer_role,
            )
        except Exception as exc:
            logger.warning("local_diag_model fallback on %s: %s", task_type, type(exc).__name__)
            return _apply_role_mask_result(
                deterministic_fallback_label(
                    task_type,
                    clean_feats,
                    fallback_reason=f"client_error:{type(exc).__name__}",
                ),
                viewer_role=viewer_role,
            )
        finally:
            self._sem.release()


def _pick_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class LocalLlamaServerRunner:
    """按需拉起并托管本机 `llama-server` 仅回环子进程（带随机 api-key 与 TOCTOU 复核）。"""

    def __init__(
        self,
        llama_server_bin: Path,
        bundle: LocalDiagModelBundle,
        *,
        ctx_size: int = 2048,
        threads: int = 4,
        parallel: int = 1,
    ) -> None:
        self.llama_server_bin = llama_server_bin
        self.bundle = bundle
        self.ctx_size = int(ctx_size)
        self.threads = int(threads)
        self.parallel = max(1, int(parallel))
        self.port: int = _pick_free_loopback_port()
        self.api_key: str = secrets.token_urlsafe(24)
        self._proc: subprocess.Popen[bytes] | None = None
        self._stderr_file: IO[bytes] | None = None
        self._atexit_registered = False

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _stderr_tail(self) -> str:
        if self._stderr_file is None:
            return ""
        with contextlib.suppress(Exception):
            self._stderr_file.flush()
            self._stderr_file.seek(0)
            return self._stderr_file.read()[-1024:].decode("utf-8", errors="replace").strip()
        return ""

    def start(self, *, ready_timeout_s: float = 45.0) -> None:
        if self._proc is not None and self._proc.poll() is None:
            raise RuntimeError("LocalLlamaServerRunner is already running")
        gguf_path = self.bundle.gguf_path
        if gguf_path is None:
            raise ValueError(
                "Bundle has no GGUF file for llama-server (pure-JSON V3.1 bundle runs in-process)"
            )
        if not self.llama_server_bin.is_file():
            raise FileNotFoundError(f"Missing llama-server binary: {self.llama_server_bin}")
        # Re-verify GGUF symlink & UNCACHED SHA right before exec to minimize TOCTOU window
        if gguf_path.is_symlink():
            raise ValueError("Refusing to launch symlink GGUF path")
        if self.bundle.sha256 and _sha256_file_uncached(gguf_path) != self.bundle.sha256:
            raise ValueError("GGUF SHA-256 changed before llama-server launch")

        # Pass random API key via LLAMA_API_KEY env var (never visible in `ps` argv!)
        cmd = [
            str(self.llama_server_bin),
            "-m",
            str(gguf_path),
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            "-c",
            str(self.ctx_size),
            "-np",
            str(self.parallel),
            "-t",
            str(self.threads),
            "--no-webui",
        ]
        _allowed_env_keys = (
            "PATH",
            "HOME",
            "TMPDIR",
            "USER",
            "LANG",
            "LC_ALL",
            "DYLD_FALLBACK_LIBRARY_PATH",
            "LD_LIBRARY_PATH",
        )
        child_env = {k: os.environ[k] for k in _allowed_env_keys if k in os.environ}
        child_env["LLAMA_API_KEY"] = self.api_key
        self._stderr_file = tempfile.TemporaryFile()  # noqa: SIM115
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=self._stderr_file,
                stdin=subprocess.DEVNULL,
                env=child_env,
            )
            if not self._atexit_registered:
                atexit.register(self.stop)
                self._atexit_registered = True
            headers = {"Authorization": f"Bearer {self.api_key}"}
            deadline = time.monotonic() + ready_timeout_s
            while time.monotonic() < deadline:
                if self._proc.poll() is not None:
                    tail = self._stderr_tail()
                    raise RuntimeError(
                        f"llama-server exited early (code={self._proc.returncode}): {tail}"
                    )
                try:
                    with httpx.Client(timeout=1.5, trust_env=False) as client:
                        r = client.get(f"{self.base_url}/health", headers=headers)
                        if r.status_code == 200 and self._proc.poll() is None:
                            return
                except Exception:
                    pass
                time.sleep(0.5)
            raise TimeoutError(f"llama-server failed to become ready in {ready_timeout_s}s")
        except Exception:
            self.stop()
            raise

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=8.0)
            except Exception:
                with contextlib.suppress(Exception):
                    proc.kill()
                    proc.wait(timeout=5.0)
        if self._stderr_file is not None:
            with contextlib.suppress(Exception):
                self._stderr_file.close()
            self._stderr_file = None

    def __enter__(self) -> LocalLlamaServerRunner:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()


def load_local_diag_client(
    config_dir: Path | None = None,
    *,
    allow_shadow_rc: bool = False,
) -> tuple[LocalDiagModelClient, LocalDiagModelBundle | None, str | None]:
    """零配置加载端侧诊断客户端（自动探测 `SMB_CONFIG_DIR` / `SHANGMAO_HOME` / `~/.shangmao`）。

    - 已装 V3.1 纯 JSON 生产包（`zhuoke-diag-v3.1-hybrid`）时直接进程内亚毫秒热缓存加载；
    - `pytest` 环境未显式传 `config_dir` 或环境变量时，自动与开发者本机 `~/.shangmao` 隔离；
    - 未装包或无端点 GGUF 包时自动返回 100% 确定性规则回退客户端，永不抛错阻断业务。
    """
    eff_cfg = config_dir
    if eff_cfg is None:
        env_model_dir = (os.environ.get("SMB_LOCAL_DIAG_MODEL_DIR") or "").strip()
        env_cfg = (os.environ.get("SMB_CONFIG_DIR") or "").strip()
        env_home = (os.environ.get("SHANGMAO_HOME") or "").strip()
        if env_cfg:
            eff_cfg = Path(env_cfg).expanduser()
        elif env_home:
            eff_cfg = Path(env_home).expanduser()
        elif env_model_dir:
            eff_cfg = Path.home() / ".shangmao"
        elif "PYTEST_CURRENT_TEST" in os.environ:
            return LocalDiagModelClient(None), None, "pytest_isolated_no_explicit_config_dir"
        else:
            eff_cfg = Path.home() / ".shangmao"
    bundle, reason = resolve_local_diag_bundle(eff_cfg, allow_shadow_rc=allow_shadow_rc)
    if bundle is not None and bundle.tabular_json_path is not None:
        try:
            return LocalDiagModelClient(None, bundle=bundle), bundle, None
        except Exception as exc:
            logger.warning("load_local_diag_client V3.1 init fallback: %s", type(exc).__name__)
            return LocalDiagModelClient(None), None, f"tabular_init_failed:{type(exc).__name__}"
    return LocalDiagModelClient(None, bundle=bundle), bundle, reason


__all__ = [
    "ALLOWED_FEATURES_BY_TASK",
    "ALLOWED_REASON_CODES",
    "CANONICAL_LABEL_ACTION",
    "ORDER_ANOMALY_ACTIONS",
    "ORDER_ANOMALY_TYPES",
    "PROMPT_SPEC_SHA256",
    "PROMPT_SPEC_VERSION",
    "ROLE_MASKED_SYNTHETIC_ENUMS",
    "SKU_ACTIONS",
    "SKU_QUADRANTS",
    "STORE_ACTIONS",
    "STORE_VERDICTS",
    "LocalDiagLabelResult",
    "LocalDiagModelBundle",
    "LocalDiagModelClient",
    "LocalLlamaServerRunner",
    "deterministic_fallback_label",
    "load_local_diag_client",
    "resolve_local_diag_bundle",
    "strip_sensitive_diag_fields",
    "verdict_label_zh_for_role",
]
