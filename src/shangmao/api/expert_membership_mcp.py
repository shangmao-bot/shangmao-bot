"""新经销专家会员订阅制与远端专家 MCP 服务桥接模块（WO-61）。

架构职责：
1. 彻底废除旧版按次扣积分（20/50 积分、充值码、扣分确认条）模式，升级为「会员订阅制」：
   - 用户自配大模型（DeepSeek / OpenAI 兼容 / 本机 Ollama）即可免费畅聊并调本机 22 个查账 MCP；
   - 开通「新经销专家订阅会员」且在有效期内时，自动为 Agent Harness 额外挂载 3 个远端专家 MCP，
     有效期内不限次调用、零积分心智负担。
2. 严格隐私与零外传边界：
   - 命中 `SMB_ZERO_EGRESS=1` 或租户纯本地锁时，远端专家 MCP 工具与订阅联网校验在出网前硬阻断；
   - 发往远端专家 MCP 服务的参数强制过 `sanitize_expert_mcp_arguments` 白名单清洗：只放行服务端
     已解析指标、封闭枚举与显式 Decimal 情景假设，严禁携带真实客户名、员工名、手机号、
     地址或原始单据号。
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import math
import os
import re
import secrets
import stat
import tempfile
import time
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

try:
    import msvcrt as _msvcrt
except ImportError:
    _msvcrt = None  # type: ignore[assignment]

from shangmao.api.advisor_request_context import (
    _AdvisorRequestContext,
    _http_cancellation_scope,
    _RequestCancelled,
    _RequestDeadline,
)
from shangmao.api.cloud_advisor import (
    CloudAdvisorConfigRow,
    CloudAdvisorError,
    _ed25519_key_path,
    _egress_lock_status,
    _make_pinned_client,
    _validate_tenant_id,
    load_advisor_channel_promo,
)
from shangmao.auth.viewer import (
    FINANCE_ROLES,
    STAFF_ROLE_SET,
    ViewerContext,
    contains_sensitive_keys,
)
from shangmao.instance_env import trusted_instance_dir
from shangmao.remote_brain.client import (
    ensure_local_ed25519_keypair,
    sign_canonical_request,
)
from shangmao.roles.ontology import ROLE_FORBIDDEN_TEXT_PATTERNS, normalize_for_forbidden_scan
from shangmao.updater.trust import (
    SignatureVerificationError,
    canonical_json_bytes,
    verify_ed25519_signature,
)

logger = logging.getLogger("shangmao.expert_membership_mcp")

_SHANGMAO_TZ = ZoneInfo("Asia/Shanghai")
_MEMBERSHIP_FILE_MAX_BYTES = 8192
_SUB_CODE_RE = re.compile(r"^[A-Za-z0-9._\-]{8,2048}$")
# 防止自由文本意外混入手机号、身份证、单号或实名后缀（不区分大小写，配合 NFKC 与去分隔符扫描）
_PII_GUARD_RE = re.compile(
    r"(?:(?<!\d)1[3-9]\d{9}(?!\d))|(?:(?<!\d)\d{15,18}[0-9Xx]?(?!\d))"
    r"|(?:(?<![A-Za-z0-9])(?:XSFH|XSDD|TH|RET-|SO-|PO-|PAY-)[A-Za-z0-9\-]{4,})"
    r"|(?:[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})",
    re.IGNORECASE,
)
_ZERO_WIDTH_RE = re.compile(r"[\u00ad\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_DIGIT_SEP_RE = re.compile(r"(?<=\d)[\s\-_.\u2014]+(?=\d)")
_SAFE_INSUFFICIENT_FIELD_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SANITIZE_MAX_DEPTH = 8
_CLOCK_ROLLBACK_TOLERANCE_SECONDS = 300
_CLOCK_HWM_ADVANCE_WRITE_SECONDS = 60
_CLOCK_HWM_FILE_PREFIX = "clock_hwm_"

MembershipStatusLiteral = Literal["active", "expired", "inactive", "invalid"]

EXPERT_MCP_CATALOG: tuple[dict[str, str], ...] = (
    {
        "name": "expert_mcp_channel_diagnosis",
        "label": "快消渠道专家深度诊断 MCP",
        "description": (
            "新经销十年快消渠道诊断框架：基于脱敏销退率、毛利率、倒挂占比与客群集中度，"
            "输出止血优先级、渠道价盘修复与客群分层处方（仅传脱敏比率）。"
        ),
    },
    {
        "name": "expert_mcp_store_breakeven_and_sku_btkq",
        "label": "单店保本与货盘保推控清 MCP",
        "description": (
            "新经销渠道盈利算子：精确核算单店月保本销售额（拜访配送成本÷毛利率）、"
            "新品入店持平销量，以及 SKU「保、推、控、清」四象限瘦身动作。"
        ),
    },
    {
        "name": "expert_mcp_fmcg_benchmark",
        "label": "快消同行健康水位对标 MCP",
        "description": (
            "对标同品类/同渠道快消经销商的销退率、前台+后台双层毛利结构、"
            "应收周转与临期折让行业健康水位区间。"
        ),
    },
)


@dataclass(frozen=True)
class ExpertMembershipRecord:
    """租户级专家会员订阅落盘记录（0o600 原子存储）。"""

    tenant_id: str = ""
    enabled: bool = True
    plan_label: str = ""
    subscription_id: str = ""
    code_masked: str = ""
    mcp_base_url: str = ""
    activated_at: str = ""
    expires_at: str = ""
    consent_accepted: bool = False
    accepted_by: str = ""
    ticket_fingerprint: str = ""
    not_before: str = ""
    activation_source: str = ""
    bound_instance_id: str = ""
    clock_hwm_at: str = ""


@dataclass(frozen=True)
class ExpertMembershipView:
    """对外返回与 Harness 挂载判定的会员订阅生效视图。"""

    status: MembershipStatusLiteral
    enabled: bool
    mcp_mounted: bool
    plan_label: str
    subscription_id: str
    code_masked: str
    mcp_base_url: str
    activated_at: str
    expires_at: str
    expires_date: str
    days_remaining: int | None
    consent_accepted: bool
    zero_egress_locked: bool
    tools: list[dict[str, str]]
    activation_source: str = ""
    status_reason: str = ""

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "enabled": self.enabled,
            "mcp_mounted": self.mcp_mounted,
            "plan_label": self.plan_label,
            "subscription_id": self.subscription_id,
            "code_masked": self.code_masked,
            "mcp_base_url": self.mcp_base_url,
            "activated_at": self.activated_at,
            "expires_at": self.expires_at,
            "expires_date": self.expires_date,
            "days_remaining": self.days_remaining,
            "consent_accepted": self.consent_accepted,
            "zero_egress_locked": self.zero_egress_locked,
            "tools": list(self.tools),
            "activation_source": self.activation_source,
            "status_reason": self.status_reason,
        }


def _membership_file_path(tenant_id: str, config_dir: Path | None = None) -> Path:
    tid = _validate_tenant_id(tenant_id)
    base_dir = trusted_instance_dir(config_dir)
    if base_dir.is_symlink():
        raise CloudAdvisorError("unsafe_config_dir", "实例目录不得为符号链接", 500)
    byok_dir = base_dir / "byok"
    if byok_dir.is_symlink():
        raise CloudAdvisorError("unsafe_byok_dir", "配置子目录不得为符号链接", 500)
    target = byok_dir / f"{tid}_expert_membership.json"
    if target.is_symlink():
        raise CloudAdvisorError("unsafe_membership_file", "会员订阅配置文件不得为符号链接", 500)
    return target


def _atomic_write_private_json(path: Path, payload: Mapping[str, Any]) -> None:
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(parent, 0o700)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".expert_sub_", suffix=".tmp", dir=str(parent))
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp_name, path)
                break
            except PermissionError:
                if os.name != "nt" or attempt >= 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def load_expert_membership_record(
    tenant_id: str, config_dir: Path | None = None
) -> ExpertMembershipRecord | None:
    """读取本机落盘的专家会员订阅记录；不存在或损坏时安全返回 None。"""
    try:
        path = _membership_file_path(tenant_id, config_dir)
    except CloudAdvisorError:
        return None
    if not path.exists():
        return None
    try:
        st = os.lstat(path)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_size <= 0
            or st.st_size > _MEMBERSHIP_FILE_MAX_BYTES
        ):
            return None
        if os.name != "nt" and (st.st_uid != os.getuid() or (st.st_mode & 0o077) != 0):
            logger.warning("专家会员订阅文件权限非 0600，按未激活处理")
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or str(data.get("tenant_id") or "") != str(tenant_id):
        return None
    record = ExpertMembershipRecord(
        tenant_id=str(tenant_id),
        enabled=bool(data.get("enabled", True)),
        plan_label=str(data.get("plan_label") or "")[:80],
        subscription_id=str(data.get("subscription_id") or "")[:80],
        code_masked=str(data.get("code_masked") or "")[:32],
        mcp_base_url=str(data.get("mcp_base_url") or "")[:240],
        activated_at=str(data.get("activated_at") or "")[:40],
        expires_at=str(data.get("expires_at") or "")[:40],
        consent_accepted=bool(data.get("consent_accepted", False)),
        accepted_by=str(data.get("accepted_by") or "")[:120],
        ticket_fingerprint=str(data.get("ticket_fingerprint") or "")[:64],
        not_before=str(data.get("not_before") or "")[:40],
        activation_source=str(data.get("activation_source") or "")[:40],
        bound_instance_id=str(data.get("bound_instance_id") or "")[:120],
        clock_hwm_at=str(data.get("clock_hwm_at") or "")[:40],
    )
    if not re.fullmatch(r"[0-9a-f]{64}", record.ticket_fingerprint) or (
        record.activation_source not in {"subscription", "legacy_migration", "remote_whitelist"}
    ):
        return None
    return record


def _parse_iso_dt(raw: str) -> datetime | None:
    txt = str(raw or "").strip()
    if not txt:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", txt):
        try:
            d = date.fromisoformat(txt)
            return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=_SHANGMAO_TZ)
        except ValueError:
            return None
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_SHANGMAO_TZ)
    return dt


def _mask_code(code: str) -> str:
    clean = str(code or "").strip()
    if len(clean) <= 6:
        return "****"
    return f"{clean[:4]}****{clean[-4:]}"


def resolve_expert_membership_view(
    *,
    tenant_id: str,
    cfg: CloudAdvisorConfigRow | None = None,
    promo: Mapping[str, Any] | None = None,
    config_dir: Path | None = None,
    now_dt: datetime | None = None,
    _update_clock_hwm: bool = True,
    _already_locked: bool = False,
) -> ExpertMembershipView:
    """汇总显式订阅记录的生效状态；旧实例必须另行提供签名迁移权益。"""
    now_val = _normalize_aware_dt(now_dt or datetime.now(_SHANGMAO_TZ))
    zero_locked = bool(_egress_lock_status(tenant_id, config_dir).locked)
    rec = load_expert_membership_record(tenant_id, config_dir)

    # 先校验实例绑定失配，保证跨实例复制记录优先返回显式 subscription_instance_mismatch
    instance_mismatch_reason = ""
    if rec is not None and cfg is not None:
        cfg_inst = str(cfg.instance_id or "")
        if rec.bound_instance_id and rec.bound_instance_id != cfg_inst:
            instance_mismatch_reason = "subscription_instance_mismatch"
        elif (
            not rec.bound_instance_id
            and rec.activation_source == "legacy_migration"
            and cfg_inst
        ):
            instance_mismatch_reason = "signed_migration_required"

    if not instance_mismatch_reason:
        try:
            _enforce_clock_hwm(
                tenant_id,
                config_dir,
                now_val,
                rec=rec,
                update=rec is not None and _update_clock_hwm,
                already_locked=_already_locked,
            )
        except _ClockStateError as exc:
            return _clock_rollback_view(
                rec=rec,
                cfg=cfg,
                promo=promo,
                zero_locked=zero_locked,
                status_reason=exc.reason,
            )

    if rec is None or not rec.expires_at or not rec.consent_accepted:
        return ExpertMembershipView(
            status="inactive",
            enabled=False,
            mcp_mounted=False,
            plan_label="新经销快消专家智囊订阅会员",
            subscription_id="",
            code_masked="",
            mcp_base_url=str(
                (rec.mcp_base_url if rec else "")
                or (cfg.cloud_base_url if cfg else "")
                or ((promo or {}).get("cloud_base_url") or "")
            ),
            activated_at="",
            expires_at="",
            expires_date="",
            days_remaining=None,
            consent_accepted=False,
            zero_egress_locked=zero_locked,
            tools=list(EXPERT_MCP_CATALOG),
            activation_source="",
            status_reason=(
                "signed_migration_required"
                if rec is None and cfg is not None and cfg.instance_id and cfg.activated_at
                else "membership_required"
            ),
        )

    exp_dt = _parse_iso_dt(rec.expires_at)
    not_before_dt = _parse_iso_dt(rec.not_before)
    now_sh = now_val.astimezone(_SHANGMAO_TZ)
    status: MembershipStatusLiteral
    days_left: int | None
    status_reason = ""
    if cfg is not None:
        cfg_inst = str(cfg.instance_id or "")
        if rec.bound_instance_id and rec.bound_instance_id != cfg_inst:
            status_reason = "subscription_instance_mismatch"
        elif (
            not rec.bound_instance_id
            and rec.activation_source == "legacy_migration"
            and cfg_inst
        ):
            status_reason = "signed_migration_required"
    if status_reason:
        status = "inactive"
        days_left = None
        exp_date_str = exp_dt.astimezone(_SHANGMAO_TZ).date().isoformat() if exp_dt else ""
    elif not_before_dt is None:
        status = "inactive"
        status_reason = "invalid_not_before"
        days_left = None
        exp_date_str = exp_dt.astimezone(_SHANGMAO_TZ).date().isoformat() if exp_dt else ""
    elif now_sh < not_before_dt.astimezone(_SHANGMAO_TZ):
        status = "inactive"
        status_reason = "not_yet_valid"
        days_left = None
        exp_date_str = exp_dt.astimezone(_SHANGMAO_TZ).date().isoformat() if exp_dt else ""
    elif exp_dt is None:
        status = "inactive"
        days_left = None
        exp_date_str = ""
    else:
        exp_sh = exp_dt.astimezone(_SHANGMAO_TZ)
        exp_date_str = exp_sh.date().isoformat()
        if exp_sh <= now_sh:
            status = "expired"
            days_left = 0
        else:
            status = "active"
            days_left = max(0, (exp_sh.date() - now_sh.date()).days)

    mcp_mounted = bool(status == "active" and rec.enabled and not zero_locked)
    return ExpertMembershipView(
        status=status,
        enabled=bool(rec.enabled),
        mcp_mounted=mcp_mounted,
        plan_label=rec.plan_label or "新经销快消专家智囊年度订阅会员",
        subscription_id=rec.subscription_id,
        code_masked=rec.code_masked,
        mcp_base_url=rec.mcp_base_url,
        activated_at=rec.activated_at,
        expires_at=rec.expires_at,
        expires_date=exp_date_str,
        days_remaining=days_left,
        consent_accepted=rec.consent_accepted,
        zero_egress_locked=zero_locked,
        tools=list(EXPERT_MCP_CATALOG),
        activation_source=rec.activation_source,
        status_reason=status_reason or ("active" if status == "active" else status),
    )


_SUBSCRIPTION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{2,79}$")
_EXPERT_PRODUCT_SCOPE = "expert_membership_mcp"


def _verify_signed_subscription_ticket(ticket: str) -> dict[str, Any] | None:
    """校验 `zkm1` 签名、唯一订阅 ID、产品、有效期与租户/实例绑定。"""
    parts = ticket.split(".")
    if len(parts) != 4 or parts[0] != "zkm1":
        return None
    _, key_id, payload_b64, sig_b64 = parts
    pad_p = payload_b64 + "=" * (-len(payload_b64) % 4)
    pad_s = sig_b64 + "=" * (-len(sig_b64) % 4)
    try:
        payload_bytes = base64.urlsafe_b64decode(pad_p.encode("ascii"))
        sig_bytes = base64.urlsafe_b64decode(pad_s.encode("ascii"))
        canonical_p = base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")
        canonical_s = base64.urlsafe_b64encode(sig_bytes).decode("ascii").rstrip("=")
        if canonical_p != payload_b64 or canonical_s != sig_b64:
            raise ValueError("non-canonical base64url padding/bits")
        sig_std_b64 = base64.b64encode(sig_bytes).decode("ascii")
    except Exception as exc:
        raise CloudAdvisorError("invalid_subscription_code", "会员订阅码编码损坏", 400) from exc
    try:
        verify_ed25519_signature(
            payload_bytes,
            sig_std_b64,
            key_id=key_id,
            purpose="membership_ticket",
            allow_extra_env=False,
        )
    except SignatureVerificationError as exc:
        raise CloudAdvisorError("invalid_subscription_sig", str(exc), 400) from exc
    try:
        obj = json.loads(payload_bytes.decode("utf-8"))
    except Exception as exc:
        raise CloudAdvisorError("invalid_subscription_code", "会员订阅码载荷格式错误", 400) from exc
    if not isinstance(obj, dict):
        raise CloudAdvisorError("invalid_subscription_code", "会员订阅码载荷格式错误", 400)
    subscription_id = str(obj.get("subscription_id") or "").strip()
    not_before_raw = obj.get("not_before")
    expires_raw = obj.get("expires_at")
    ticket_type = str(obj.get("ticket_type") or "subscription").strip()
    tenant_id = str(obj.get("tenant_id") or "").strip()
    instance_id = str(obj.get("instance_id") or "").strip()
    if (
        not _SUBSCRIPTION_ID_RE.fullmatch(subscription_id)
        or not isinstance(not_before_raw, str)
        or not isinstance(expires_raw, str)
        or ticket_type not in {"subscription", "legacy_migration"}
        or not (tenant_id or instance_id)
    ):
        raise CloudAdvisorError(
            "invalid_subscription_code", "会员订阅码缺少唯一订阅、有效期或绑定字段", 400
        )
    not_before = _parse_iso_dt(not_before_raw)
    expires_at = _parse_iso_dt(expires_raw)
    if not_before is None or expires_at is None or expires_at <= not_before:
        raise CloudAdvisorError("invalid_subscription_code", "会员订阅码有效期格式非法", 400)
    product_scope = obj.get("product_scope")
    if isinstance(product_scope, str):
        products = {product_scope.strip()}
    elif isinstance(product_scope, list) and all(isinstance(item, str) for item in product_scope):
        products = {item.strip() for item in product_scope}
    else:
        products = set()
    if products != {_EXPERT_PRODUCT_SCOPE}:
        raise CloudAdvisorError(
            "invalid_subscription_product", "会员订阅码产品范围不适用于专家会员 MCP", 400
        )
    return {
        "plan_label": str(obj.get("plan_label") or "新经销快消专家智囊年度订阅会员")[:80],
        "subscription_id": subscription_id,
        "not_before": not_before.isoformat(timespec="seconds"),
        "expires_at": expires_at.isoformat(timespec="seconds"),
        "tenant_id": tenant_id,
        "instance_id": instance_id,
        "ticket_type": ticket_type,
        "canonical_fingerprint": hashlib.sha256(
            f"zkm1.{key_id}.".encode() + payload_bytes + b"." + sig_bytes
        ).hexdigest(),
    }


def _ticket_fingerprint(code: str, signed_info: Mapping[str, Any] | None = None) -> str:
    if signed_info is not None and isinstance(signed_info.get("canonical_fingerprint"), str):
        return str(signed_info["canonical_fingerprint"])
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _trusted_membership_verify_hosts(
    tenant_id: str,
    cfg: CloudAdvisorConfigRow | None,
    config_dir: Path | None,
    extra_hosts: Sequence[str] = (),
    *,
    allow_promo_network: bool = True,
) -> frozenset[str]:
    hosts: set[str] = set()
    for raw_host in extra_hosts:
        h = str(raw_host or "").strip().lower()
        if h:
            hosts.add(h)
    if cfg is not None and cfg.cloud_base_url:
        parsed_cfg = urlsplit(str(cfg.cloud_base_url).strip())
        if parsed_cfg.hostname:
            hosts.add(parsed_cfg.hostname.lower())
    if allow_promo_network:
        with contextlib.suppress(Exception):
            promo = load_advisor_channel_promo(tenant_id=tenant_id, config_dir=config_dir)
            promo_base = str(promo.get("cloud_base_url") or "").strip()
            if promo_base:
                parsed_promo = urlsplit(promo_base)
                if parsed_promo.hostname:
                    hosts.add(parsed_promo.hostname.lower())
            allowed = promo.get("allowed_hosts")
            if isinstance(allowed, (list, tuple, set, frozenset)):
                for item in allowed:
                    h = str(item or "").strip().lower()
                    if h:
                        hosts.add(h)
    return frozenset(hosts)


def _tenant_membership_lock(
    tenant_id: str,
    config_dir: Path | None,
    request_context: _AdvisorRequestContext | None = None,
) -> Any:
    directory = _redemption_dir(tenant_id, config_dir)
    if directory.is_symlink():
        raise CloudAdvisorError("unsafe_membership_file", "会员核销目录不得为符号链接", 500)
    directory.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(directory, 0o700)
    tenant_hash = hashlib.sha256(f"tenant:{tenant_id}".encode()).hexdigest()
    return _lock_subscription_file(
        directory / f"tenant_{tenant_hash}.lock", request_context=request_context
    )


def _redemption_dir(tenant_id: str, config_dir: Path | None) -> Path:
    return _membership_file_path(tenant_id, config_dir).parent / "expert_membership_redemptions"


def _read_redemption(path: Path) -> dict[str, Any] | None:
    try:
        if path.is_symlink() or path.stat().st_size > _MEMBERSHIP_FILE_MAX_BYTES:
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


class _ClockStateError(Exception):
    """本机单调时钟高水位文件缺失受损或检测到时钟回拨（Fail-Closed）。"""

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        super().__init__(message or reason)


def _normalize_aware_dt(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=_SHANGMAO_TZ)
    return value


def _clock_hwm_path(tenant_id: str, config_dir: Path | None) -> Path:
    tenant_hash = hashlib.sha256(f"tenant:{tenant_id}".encode()).hexdigest()[:24]
    return _redemption_dir(tenant_id, config_dir) / f"{_CLOCK_HWM_FILE_PREFIX}{tenant_hash}.json"


def _read_clock_hwm(path: Path, *, expected_tenant_id: str) -> datetime | None:
    """读取租户级高水位 UTC 时间；符号链接/权属异常/损坏/跨租户篡改一律抛错 Fail-Closed。"""
    if path.parent.is_symlink() or path.is_symlink():
        raise _ClockStateError("clock_state_unavailable", "clock_hwm_unsafe_path")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _ClockStateError("clock_state_unavailable", "clock_hwm_stat_failed") from exc
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_size <= 0
        or st.st_size > _MEMBERSHIP_FILE_MAX_BYTES
    ):
        raise _ClockStateError("clock_state_unavailable", "clock_hwm_invalid_file")
    if os.name != "nt" and (st.st_uid != os.getuid() or (st.st_mode & 0o077) != 0):
        raise _ClockStateError("clock_state_unavailable", "clock_hwm_unsafe_perms")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise _ClockStateError("clock_state_unavailable", "clock_hwm_corrupt") from exc
    if not isinstance(data, dict):
        raise _ClockStateError("clock_state_unavailable", "clock_hwm_corrupt")
    if str(data.get("tenant_id") or "") != str(expected_tenant_id):
        raise _ClockStateError("clock_state_unavailable", "clock_hwm_tenant_mismatch")
    raw_ts = data.get("high_water_utc")
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise _ClockStateError("clock_state_unavailable", "clock_hwm_corrupt")
    try:
        parsed = datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise _ClockStateError("clock_state_unavailable", "clock_hwm_corrupt") from exc
    if parsed.tzinfo is None:
        raise _ClockStateError("clock_state_unavailable", "clock_hwm_corrupt")
    return parsed.astimezone(timezone.utc)


def _write_clock_hwm(tenant_id: str, path: Path, now_utc: datetime) -> None:
    """原子临时文件 + fsync + os.replace 写入 0o600 租户级高水位时钟；拒绝符号链接。"""
    if path.parent.is_symlink() or path.is_symlink():
        raise _ClockStateError("clock_state_unavailable", "clock_hwm_unsafe_path")
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(parent, 0o700)
    payload = {
        "version": 1,
        "tenant_id": tenant_id,
        "high_water_utc": now_utc.astimezone(timezone.utc).isoformat(),
    }
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".clock_hwm_", suffix=".tmp", dir=str(parent))
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        if path.is_symlink():
            raise _ClockStateError("clock_state_unavailable", "clock_hwm_unsafe_path")
        for attempt in range(5):
            try:
                os.replace(tmp_name, path)
                break
            except PermissionError:
                if os.name != "nt" or attempt >= 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _sync_record_clock_hwm(
    tenant_id: str, config_dir: Path | None, hwm_utc: datetime
) -> None:
    """在已持租户锁前提下，将会员记录内冗余高水位原子推进（防删单文件绕过）。"""
    path = _membership_file_path(tenant_id, config_dir)
    if not path.is_file() or path.is_symlink():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(data, dict) or str(data.get("tenant_id") or "") != str(tenant_id):
        return
    data["clock_hwm_at"] = hwm_utc.astimezone(timezone.utc).isoformat()
    _atomic_write_private_json(path, data)


def _enforce_clock_hwm(
    tenant_id: str,
    config_dir: Path | None,
    now_val: datetime,
    *,
    rec: ExpertMembershipRecord | None = None,
    update: bool,
    already_locked: bool = False,
) -> datetime:
    """租户锁内校验系统时钟未回拨；双份高水位防删除绕过，正常前进时原子单调推进。"""
    now_utc = _normalize_aware_dt(now_val).astimezone(timezone.utc)
    path = _clock_hwm_path(tenant_id, config_dir)
    # N-2：无会员记录且只读探测且高水位文件不存在时，避免创建目录或争抢排他锁产生写副作用
    if rec is None and not update and not path.exists() and not path.is_symlink():
        if path.parent.is_symlink():
            raise _ClockStateError("clock_state_unavailable", "clock_hwm_unsafe_path")
        return now_utc
    lock_handle: Any = None
    try:
        if not already_locked:
            lock_handle = _tenant_membership_lock(tenant_id, config_dir)
        file_hwm = _read_clock_hwm(path, expected_tenant_id=tenant_id)

        rec_hwm_utc: datetime | None = None
        seed_candidates: list[datetime] = []
        if rec is not None:
            if rec.clock_hwm_at:
                parsed_rec_hwm = _parse_iso_dt(rec.clock_hwm_at)
                if parsed_rec_hwm is None:
                    raise _ClockStateError("clock_state_unavailable", "record_clock_hwm_corrupt")
                rec_hwm_utc = parsed_rec_hwm.astimezone(timezone.utc)
                seed_candidates.append(rec_hwm_utc)
                # 会员记录已有高水位但独立高水位文件被删除：按篡改/删除 Fail-Closed，绝不重置！
                if file_hwm is None:
                    raise _ClockStateError(
                        "clock_state_unavailable", "clock_hwm_missing_for_active_record"
                    )
            for raw_dt in (rec.activated_at, rec.not_before):
                parsed_seed = _parse_iso_dt(raw_dt)
                if parsed_seed is not None:
                    seed_candidates.append(parsed_seed.astimezone(timezone.utc))

        hwm_candidates: list[datetime] = list(seed_candidates)
        if file_hwm is not None:
            hwm_candidates.append(file_hwm)
        effective_hwm = max(hwm_candidates) if hwm_candidates else None

        if effective_hwm is not None and now_utc < effective_hwm - timedelta(
            seconds=_CLOCK_ROLLBACK_TOLERANCE_SECONDS
        ):
            raise _ClockStateError("clock_rollback", "clock_rollback")

        next_hwm = max(effective_hwm, now_utc) if effective_hwm is not None else now_utc
        if update:
            need_file_write = (
                file_hwm is None
                or next_hwm > file_hwm + timedelta(seconds=_CLOCK_HWM_ADVANCE_WRITE_SECONDS)
            )
            if need_file_write:
                try:
                    _write_clock_hwm(tenant_id, path, next_hwm)
                except _ClockStateError:
                    raise
                except Exception as exc:
                    raise _ClockStateError(
                        "clock_state_unavailable", "clock_hwm_write_failed"
                    ) from exc
            need_rec_write = rec is not None and (
                rec_hwm_utc is None
                or next_hwm > rec_hwm_utc + timedelta(seconds=_CLOCK_HWM_ADVANCE_WRITE_SECONDS)
            )
            if need_rec_write:
                try:
                    _sync_record_clock_hwm(tenant_id, config_dir, next_hwm)
                except Exception as exc:
                    raise _ClockStateError(
                        "clock_state_unavailable", "record_clock_hwm_write_failed"
                    ) from exc
        return next_hwm
    except _ClockStateError:
        raise
    except Exception as exc:
        raise _ClockStateError("clock_state_unavailable", "clock_hwm_unavailable") from exc
    finally:
        if lock_handle is not None:
            with contextlib.suppress(Exception):
                lock_handle.close()


def _clock_rollback_view(
    *,
    rec: ExpertMembershipRecord | None,
    cfg: CloudAdvisorConfigRow | None,
    promo: Mapping[str, Any] | None,
    zero_locked: bool,
    status_reason: str = "clock_rollback",
) -> ExpertMembershipView:
    exp_dt = _parse_iso_dt(rec.expires_at) if rec else None
    return ExpertMembershipView(
        status="invalid",
        enabled=False,
        mcp_mounted=False,
        plan_label=(rec.plan_label if rec and rec.plan_label else "新经销快消专家智囊订阅会员"),
        subscription_id=rec.subscription_id if rec else "",
        code_masked=rec.code_masked if rec else "",
        mcp_base_url=str(
            (rec.mcp_base_url if rec else "")
            or (cfg.cloud_base_url if cfg else "")
            or ((promo or {}).get("cloud_base_url") or "")
        ),
        activated_at=rec.activated_at if rec else "",
        expires_at=rec.expires_at if rec else "",
        expires_date=exp_dt.astimezone(_SHANGMAO_TZ).date().isoformat() if exp_dt else "",
        days_remaining=None,
        consent_accepted=bool(rec.consent_accepted) if rec else False,
        zero_egress_locked=zero_locked,
        tools=list(EXPERT_MCP_CATALOG),
        activation_source=rec.activation_source if rec else "",
        status_reason=status_reason or "clock_rollback",
    )


@dataclass
class _RedemptionGuard:
    record: ExpertMembershipRecord | None
    lock_handle: Any
    closed: bool = False

    def close(self) -> None:
        if self.closed:
            return
        try:
            if os.name == "nt":
                if _msvcrt is None:
                    raise RuntimeError("Windows 文件锁不可用")
                self.lock_handle.seek(0)
                locking = _msvcrt.locking  # type: ignore[attr-defined]
                locking(self.lock_handle.fileno(), _msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
            else:
                import fcntl

                fcntl.flock(self.lock_handle.fileno(), fcntl.LOCK_UN)
        finally:
            self.lock_handle.close()
            self.closed = True


_SUBSCRIPTION_LOCK_TIMEOUT_SECONDS = 10.0


def _lock_subscription_file(
    path: Path, request_context: _AdvisorRequestContext | None = None
) -> Any:
    if path.is_symlink():
        raise CloudAdvisorError("unsafe_membership_file", "会员核销锁不得为符号链接", 500)
    handle: Any = None
    try:
        if os.name == "nt":
            if _msvcrt is None:
                raise CloudAdvisorError(
                    "membership_lock_unavailable", "Windows 文件锁不可用", 500
                )
            handle = path.open("a+b")
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            deadline = time.monotonic() + _SUBSCRIPTION_LOCK_TIMEOUT_SECONDS
            while True:
                if request_context is not None:
                    request_context.check()
                try:
                    handle.seek(0)
                    locking = _msvcrt.locking  # type: ignore[attr-defined]
                    locking(handle.fileno(), _msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
                    return handle
                except OSError:
                    if time.monotonic() >= deadline:
                        raise CloudAdvisorError(
                            "membership_lock_timeout", "会员核销锁等待超时，请稍后重试", 503
                        ) from None
                    time.sleep(0.02)
        import fcntl

        handle = path.open("a+", encoding="utf-8")
        deadline = time.monotonic() + _SUBSCRIPTION_LOCK_TIMEOUT_SECONDS
        while True:
            if request_context is not None:
                request_context.check()
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return handle
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CloudAdvisorError(
                        "membership_lock_timeout", "会员核销锁等待超时，请稍后重试", 503
                    ) from None
                time.sleep(min(0.02, remaining))
    except BaseException:
        if handle is not None:
            with contextlib.suppress(OSError):
                handle.close()
        raise


def _claim_subscription_redemption(
    *,
    tenant_id: str,
    subscription_id: str,
    fingerprint: str,
    expires_at: str,
    not_before: str,
    activation_source: str,
    bound_instance_id: str,
    config_dir: Path | None,
    request_context: _AdvisorRequestContext | None = None,
) -> _RedemptionGuard:
    directory = _redemption_dir(tenant_id, config_dir)
    if directory.is_symlink():
        raise CloudAdvisorError("unsafe_membership_file", "会员核销目录不得为符号链接", 500)
    directory.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(directory, 0o700)
    lock_name = hashlib.sha256(subscription_id.encode("utf-8")).hexdigest()
    lock_handle = _lock_subscription_file(
        directory / f"{lock_name}.lock", request_context=request_context
    )
    try:
        for existing_path in directory.glob("*.json"):
            existing = _read_redemption(existing_path)
            if existing is None:
                continue
            other_tenant = str(existing.get("tenant_id") or "")
            if other_tenant and other_tenant != tenant_id and (
                existing_path.stem == fingerprint
                or str(existing.get("subscription_id") or "") == subscription_id
            ):
                raise CloudAdvisorError(
                    "subscription_replay", "会员订阅票或订阅 ID 已在其他租户核销", 400
                )
        current = load_expert_membership_record(tenant_id, config_dir)
        if current is not None and current.ticket_fingerprint == fingerprint:
            if current.bound_instance_id and current.bound_instance_id != bound_instance_id:
                raise CloudAdvisorError(
                    "subscription_instance_mismatch", "会员订阅票实例绑定不符", 400
                )
            return _RedemptionGuard(current, lock_handle)
        marker = directory / f"{fingerprint}.json"
        if marker.exists():
            raise CloudAdvisorError("subscription_replay", "会员订阅票已核销，不能重复激活", 400)
        if current is not None:
            old_expiry = _parse_iso_dt(current.expires_at)
            new_expiry = _parse_iso_dt(expires_at)
            if old_expiry is not None and new_expiry is not None and new_expiry < old_expiry:
                raise CloudAdvisorError(
                    "invalid_subscription_code", "续期不得缩短当前会员有效期", 400
                )
        payload = {
            "version": 1,
            "tenant_id": tenant_id,
            "subscription_id": subscription_id,
            "ticket_fingerprint": fingerprint,
            "not_before": not_before,
            "expires_at": expires_at,
            "activation_source": activation_source,
            "bound_instance_id": bound_instance_id,
        }
        try:
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise CloudAdvisorError(
                "subscription_replay", "会员订阅票已核销，不能重复激活", 400
            ) from exc
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        return _RedemptionGuard(None, lock_handle)
    except BaseException:
        with contextlib.suppress(Exception):
            _RedemptionGuard(None, lock_handle).close()
        raise


def _discard_subscription_redemption(
    tenant_id: str, fingerprint: str, config_dir: Path | None
) -> None:
    with contextlib.suppress(OSError):
        (_redemption_dir(tenant_id, config_dir) / f"{fingerprint}.json").unlink()


def activate_or_renew_expert_membership(
    *,
    tenant_id: str,
    actor_user_id: str,
    subscription_code: str,
    mcp_base_url: str,
    consent_accepted: bool,
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    cfg: CloudAdvisorConfigRow | None = None,
    now_dt: datetime | None = None,
    request_context: _AdvisorRequestContext | None = None,
    require_trusted_verify_host: bool = False,
    trusted_verify_hosts: Sequence[str] = (),
) -> ExpertMembershipView:
    """激活或续期会员；同票幂等，跨租户重放拒绝，旧实例只收签名迁移票。"""
    tid = _validate_tenant_id(tenant_id)
    if not consent_accepted:
        raise CloudAdvisorError(
            "consent_required",
            "开通专家会员 MCP 前须勾选同意仅向专家 MCP 发送脱敏经营比例特征",
            400,
        )
    code = str(subscription_code or "").strip()
    if not code or not _SUB_CODE_RE.fullmatch(code):
        raise CloudAdvisorError("invalid_subscription_code", "请输入有效的专家会员订阅码", 400)

    lock_st = _egress_lock_status(tid, config_dir)
    if lock_st.locked:
        raise CloudAdvisorError(
            "zero_egress_blocked",
            lock_st.reason or "当前处于严格本地零外传锁定模式，禁止连接远端专家 MCP",
            403,
        )

    now_val = _normalize_aware_dt(now_dt or datetime.now(_SHANGMAO_TZ))
    signed_info = _verify_signed_subscription_ticket(code)
    clean_base = str(mcp_base_url or "").strip().rstrip("/")
    fingerprint = _ticket_fingerprint(code, signed_info)
    tenant_lock = _tenant_membership_lock(tid, config_dir, request_context=request_context)
    try:
        existing_rec = load_expert_membership_record(tid, config_dir)
        try:
            checked_hwm_utc = _enforce_clock_hwm(
                tid,
                config_dir,
                now_val,
                rec=existing_rec,
                update=False,
                already_locked=True,
            )
        except _ClockStateError as exc:
            msg = (
                "检测到本机系统时钟回拨，会员票据已暂停，请校准系统时间后重试"
                if exc.reason == "clock_rollback"
                else "本机单调时钟状态异常或缺失，会员票据已按安全策略暂停"
            )
            raise CloudAdvisorError(exc.reason, msg, 400) from None
        legacy_activation = bool(
            cfg is not None
            and cfg.instance_id
            and cfg.activated_at
            and existing_rec is None
        )
        claimed = False
        redemption_guard: _RedemptionGuard | None = None
        if signed_info is not None:
            not_before = _parse_iso_dt(signed_info["not_before"])
            exp_dt = _parse_iso_dt(signed_info["expires_at"])
            if not_before is not None and now_val.astimezone(_SHANGMAO_TZ) < not_before.astimezone(
                _SHANGMAO_TZ
            ):
                raise CloudAdvisorError(
                    "subscription_not_yet_valid", "会员订阅票尚未生效", 400
                )
            if exp_dt is not None and now_val.astimezone(_SHANGMAO_TZ) >= exp_dt.astimezone(
                _SHANGMAO_TZ
            ):
                raise CloudAdvisorError("subscription_expired", "会员订阅票已过期", 400)
            plan_label = signed_info["plan_label"]
            sub_id = signed_info["subscription_id"]
            expires_at = signed_info["expires_at"]
            not_before_txt = signed_info["not_before"]
            activation_source = signed_info["ticket_type"]
            bound_instance_id = signed_info["instance_id"] or (
                str(cfg.instance_id) if (cfg is not None and cfg.instance_id) else ""
            )
            if signed_info["instance_id"] and (
                cfg is None or signed_info["instance_id"] != cfg.instance_id
            ):
                raise CloudAdvisorError(
                    "subscription_instance_mismatch", "会员订阅票实例绑定不符", 400
                )
            redemption_guard = _claim_subscription_redemption(
                tenant_id=tid,
                subscription_id=sub_id,
                fingerprint=fingerprint,
                expires_at=expires_at,
                not_before=not_before_txt,
                activation_source=activation_source,
                bound_instance_id=bound_instance_id,
                config_dir=config_dir,
                request_context=request_context,
            )
            if redemption_guard.record is not None:
                redemption_guard.close()
                return resolve_expert_membership_view(
                    tenant_id=tid,
                    cfg=cfg,
                    config_dir=config_dir,
                    now_dt=now_val,
                    _already_locked=True,
                )
            claimed = True
            try:
                if signed_info["tenant_id"] and signed_info["tenant_id"] != tid:
                    raise CloudAdvisorError(
                        "subscription_tenant_mismatch", "会员订阅票租户绑定不符", 400
                    )
                if legacy_activation and activation_source != "legacy_migration":
                    raise CloudAdvisorError(
                        "signed_migration_required", "旧实例须使用显式签名迁移权益票", 400
                    )
                if clean_base:
                    cli, norm_base, _, owned = _make_pinned_client(
                        clean_base,
                        timeout=10.0,
                        http_client=http_client,
                        tenant_id=tid,
                        config_dir=config_dir,
                    )
                    if owned:
                        cli.close()
                    clean_base = norm_base
            except BaseException:
                _discard_subscription_redemption(tid, fingerprint, config_dir)
                redemption_guard.close()
                raise
        else:
            if not clean_base:
                raise CloudAdvisorError(
                    "missing_mcp_url",
                    "请填写远端专家 MCP 服务地址（https://...）",
                    400,
                )
            trusted_hosts = _trusted_membership_verify_hosts(
                tid, cfg, config_dir, trusted_verify_hosts
            )
            target_host = (urlsplit(clean_base).hostname or "").strip().lower()
            if require_trusted_verify_host and (
                not target_host or target_host not in trusted_hosts
            ):
                raise CloudAdvisorError(
                    "untrusted_membership_host",
                    "非签名会员订阅码仅允许通过官方认证订阅中心核验，或请直接使用 zkm1 签名会员票",
                    403,
                )
            pin_kwargs: dict[str, Any] = {
                "timeout": 12.0,
                "http_client": http_client,
                "tenant_id": tid,
                "config_dir": config_dir,
            }
            if require_trusted_verify_host and trusted_hosts:
                pin_kwargs["allowed_hosts"] = tuple(sorted(trusted_hosts))
            cli, norm_base, is_ollama, owned = _make_pinned_client(
                clean_base,
                **pin_kwargs,
            )
            try:
                if is_ollama:
                    raise CloudAdvisorError(
                        "invalid_mcp_url", "远端专家 MCP 服务必须使用 HTTPS 协议", 400
                    )
                clean_base = norm_base
                with _http_cancellation_scope(
                    request_context, cli, owned_client=owned
                ), cli.stream(
                    "POST",
                    f"{norm_base}/api/zhuoke/v1/mcp/membership/verify",
                    headers={
                        "Content-Type": "application/json",
                        "Accept-Encoding": "identity",
                    },
                    json={"subscription_code": code, "client_mode": "membership_mcp_v1"},
                ) as resp:
                    status_code = resp.status_code
                    chunks: list[bytes] = []
                    total_bytes = 0
                    for chunk in resp.iter_bytes():
                        if request_context is not None:
                            request_context.check()
                        total_bytes += len(chunk)
                        if total_bytes > _REMOTE_RESPONSE_MAX_BYTES:
                            raise CloudAdvisorError(
                                "invalid_membership_response",
                                "远端会员中心响应体积异常，已安全阻断",
                                502,
                            )
                        chunks.append(chunk)
                    raw_body = b"".join(chunks)
                if status_code in {401, 403, 422}:
                    detail = "会员订阅码无效或已过期，请核对后重试"
                    with contextlib.suppress(Exception):
                        parsed_err = json.loads(raw_body.decode("utf-8"))
                        msg = parsed_err.get("detail") or parsed_err.get("message")
                        if isinstance(msg, str) and msg.strip():
                            detail = msg.strip()[:120]
                    raise CloudAdvisorError("subscription_rejected", detail, 400)
                if status_code != 200:
                    raise CloudAdvisorError(
                        "membership_server_unavailable",
                        f"远端会员订阅中心暂不可用（HTTP {status_code}），请稍后重试",
                        502,
                    )
                try:
                    body = json.loads(raw_body.decode("utf-8")) if raw_body else None
                except ValueError as exc:
                    raise CloudAdvisorError(
                        "invalid_membership_response", "远端会员中心返回格式异常", 502
                    ) from exc
                if not isinstance(body, dict) or not body.get("expires_at"):
                    raise CloudAdvisorError(
                        "invalid_membership_response", "远端会员中心返回格式异常", 502
                    )
                exp_dt = _parse_iso_dt(str(body["expires_at"]))
                sub_id = str(body.get("subscription_id") or "").strip()
                if exp_dt is None or not _SUBSCRIPTION_ID_RE.fullmatch(sub_id):
                    raise CloudAdvisorError(
                        "invalid_membership_response", "远端返回的会员有效期或订阅 ID 无效", 502
                    )
                if now_val.astimezone(_SHANGMAO_TZ) >= exp_dt.astimezone(_SHANGMAO_TZ):
                    raise CloudAdvisorError("subscription_expired", "会员订阅票已过期", 400)
                plan_label = str(body.get("plan_label") or "新经销快消专家智囊年度订阅会员")[:80]
                expires_at = exp_dt.isoformat(timespec="seconds")
                not_before_raw = body.get("not_before")
                not_before = _parse_iso_dt(str(not_before_raw)) if not_before_raw else now_val
                if not_before is None:
                    raise CloudAdvisorError(
                        "invalid_membership_response", "远端返回的会员生效时间无效", 502
                    )
                if now_val.astimezone(_SHANGMAO_TZ) < not_before.astimezone(_SHANGMAO_TZ):
                    raise CloudAdvisorError(
                        "subscription_not_yet_valid", "会员订阅票尚未生效", 400
                    )
                not_before_txt = not_before.isoformat(timespec="seconds")
                activation_source = "remote_whitelist"
                remote_tenant = str(body.get("tenant_id") or "").strip()
                remote_instance = str(body.get("instance_id") or "").strip()
                if remote_tenant and remote_tenant != tid:
                    raise CloudAdvisorError(
                        "subscription_tenant_mismatch", "远端会员租户绑定不符", 400
                    )
                if remote_instance and (cfg is None or remote_instance != cfg.instance_id):
                    raise CloudAdvisorError(
                        "subscription_instance_mismatch", "远端会员实例绑定不符", 400
                    )
                if legacy_activation:
                    eligible = bool(
                        body.get("legacy_migration_eligible") is True
                        or body.get("whitelist_eligible") is True
                        or body.get("ticket_type") == "legacy_migration"
                    )
                    if not eligible or not (remote_tenant or remote_instance):
                        raise CloudAdvisorError(
                            "signed_migration_required",
                            "旧实例须由远端返回显式迁移/白名单资格及租户或实例绑定",
                            400,
                        )
                    activation_source = "legacy_migration"
                bound_instance_id = remote_instance or (
                    str(cfg.instance_id) if (cfg is not None and cfg.instance_id) else ""
                )
            except httpx.HTTPError as exc:
                raise CloudAdvisorError(
                    "membership_network_error",
                    "连接远端专家会员中心超时或网络异常，请检查网络后重试",
                    502,
                ) from exc
            finally:
                if owned:
                    cli.close()
            redemption_guard = _claim_subscription_redemption(
                tenant_id=tid,
                subscription_id=sub_id,
                fingerprint=fingerprint,
                expires_at=expires_at,
                not_before=not_before_txt,
                activation_source=activation_source,
                bound_instance_id=bound_instance_id,
                config_dir=config_dir,
                request_context=request_context,
            )
            if redemption_guard.record is not None:
                redemption_guard.close()
                return resolve_expert_membership_view(
                    tenant_id=tid,
                    cfg=cfg,
                    config_dir=config_dir,
                    now_dt=now_val,
                    _already_locked=True,
                )
            claimed = True

        record_payload = {
            "version": 2,
            "tenant_id": tid,
            "enabled": True,
            "plan_label": plan_label,
            "subscription_id": sub_id,
            "code_masked": "签名票已核验" if signed_info is not None else "远端白名单已核验",
            "mcp_base_url": clean_base,
            "activated_at": now_val.isoformat(timespec="seconds"),
            "not_before": not_before_txt,
            "expires_at": expires_at,
            "consent_accepted": True,
            "accepted_by": str(actor_user_id or "")[:120],
            "ticket_fingerprint": fingerprint,
            "activation_source": activation_source,
            "bound_instance_id": bound_instance_id,
            "clock_hwm_at": checked_hwm_utc.astimezone(timezone.utc).isoformat(),
        }
        try:
            final_hwm_utc = _enforce_clock_hwm(
                tid,
                config_dir,
                now_val,
                rec=existing_rec,
                update=True,
                already_locked=True,
            )
            record_payload["clock_hwm_at"] = final_hwm_utc.astimezone(timezone.utc).isoformat()
            _atomic_write_private_json(_membership_file_path(tid, config_dir), record_payload)
        except _ClockStateError as exc:
            if claimed:
                _discard_subscription_redemption(tid, fingerprint, config_dir)
            if redemption_guard is not None:
                redemption_guard.close()
            msg = (
                "检测到本机系统时钟回拨，会员票据已暂停，请校准系统时间后重试"
                if exc.reason == "clock_rollback"
                else "本机单调时钟状态异常或缺失，会员票据已按安全策略暂停"
            )
            raise CloudAdvisorError(exc.reason, msg, 400) from None
        except BaseException:
            if claimed:
                _discard_subscription_redemption(tid, fingerprint, config_dir)
            if redemption_guard is not None:
                redemption_guard.close()
            raise
        if redemption_guard is not None:
            redemption_guard.close()
        return resolve_expert_membership_view(
            tenant_id=tid,
            cfg=cfg,
            config_dir=config_dir,
            now_dt=now_val,
            _already_locked=True,
        )
    finally:
        with contextlib.suppress(Exception):
            tenant_lock.close()


def set_expert_membership_enabled(
    *,
    tenant_id: str,
    actor_user_id: str,
    enabled: bool,
    cfg: CloudAdvisorConfigRow | None = None,
    promo: Mapping[str, Any] | None = None,
    config_dir: Path | None = None,
    request_context: _AdvisorRequestContext | None = None,
    now_dt: datetime | None = None,
) -> ExpertMembershipView:
    """开启或暂停挂载专家会员 MCP 工具（保留已有订阅有效期，加租户锁防并发丢票）。"""
    tid = _validate_tenant_id(tenant_id)
    tenant_lock = _tenant_membership_lock(tid, config_dir, request_context=request_context)
    try:
        cur_view = resolve_expert_membership_view(
            tenant_id=tid,
            cfg=cfg,
            promo=promo,
            config_dir=config_dir,
            now_dt=now_dt,
            _update_clock_hwm=False,
            _already_locked=True,
        )
        if cur_view.status == "invalid":
            reason = cur_view.status_reason or "clock_rollback"
            msg = (
                "检测到本机系统时钟回拨，会员票据已暂停，请校准系统时间后重试"
                if reason == "clock_rollback"
                else "本机单调时钟状态异常或缺失，会员票据已按安全策略暂停"
            )
            raise CloudAdvisorError(reason, msg, 400)
        if cur_view.status == "inactive":
            raise CloudAdvisorError(
                "membership_inactive", "尚未开通专家订阅会员，请先输入会员订阅码激活", 400
            )
        rec = load_expert_membership_record(tid, config_dir)
        now_txt = datetime.now(_SHANGMAO_TZ).isoformat(timespec="seconds")
        accepted_actor = (
            rec.accepted_by if rec and rec.accepted_by else str(actor_user_id or "")[:120]
        )
        payload = {
            "version": 2,
            "tenant_id": tid,
            "enabled": bool(enabled),
            "plan_label": cur_view.plan_label,
            "subscription_id": cur_view.subscription_id,
            "code_masked": cur_view.code_masked or "订阅权益已核验",
            "mcp_base_url": cur_view.mcp_base_url,
            "activated_at": cur_view.activated_at or now_txt,
            "not_before": rec.not_before if rec is not None else "",
            "expires_at": cur_view.expires_at,
            "consent_accepted": True,
            "accepted_by": accepted_actor,
            "ticket_fingerprint": rec.ticket_fingerprint if rec is not None else "",
            "activation_source": cur_view.activation_source,
            "bound_instance_id": rec.bound_instance_id if rec is not None else "",
            "clock_hwm_at": rec.clock_hwm_at if rec is not None else "",
        }
        _atomic_write_private_json(_membership_file_path(tid, config_dir), payload)
        return resolve_expert_membership_view(
            tenant_id=tid,
            cfg=cfg,
            promo=promo,
            config_dir=config_dir,
            now_dt=now_dt,
            _update_clock_hwm=False,
            _already_locked=True,
        )
    finally:
        with contextlib.suppress(Exception):
            tenant_lock.close()


# ==============================================================================
# 二、严格零 PII 脱敏参数校验与三大专家 MCP 工具执行器
# ==============================================================================

_ALLOWED_ISSUE_SCENARIOS: frozenset[str] = frozenset(
    {
        "high_return_rate",
        "negative_gross_margin",
        "price_inversion",
        "key_account_churn",
        "ar_overdue_pressure",
        "wholesale_cannibalization",
        "slow_moving_expiry",
        "general_health_check",
    }
)
_ALLOWED_CATEGORIES: frozenset[str] = frozenset(
    {"beverage", "personal_care", "snacks", "grain_oil", "dairy", "alcohol", "mixed_fmcg"}
)
_ALLOWED_CHANNELS: frozenset[str] = frozenset(
    {"traditional_gt", "modern_mt", "wholesale_b2b", "community_group", "convenience", "mixed"}
)


def _clean_bounded_float(val: Any, *, lo: float, hi: float) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or f < lo or f > hi:
        return None
    return round(f, 2)


class ExpertArgumentResolutionError(ValueError):
    def __init__(
        self, code: str, message: str, *, missing_fields: Sequence[str] = ()
    ) -> None:
        super().__init__(message)
        self.code = code
        self.missing_fields = tuple(missing_fields)


def _decimal_value(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except Exception:
        return None
    return result if result.is_finite() else None


def compute_ar_to_monthly_sales_ratio(
    ar_balance_cents: Any,
    monthly_net_sales_cents: Any,
    *,
    period_start: str,
    period_end: str,
    as_of_date: str,
    coverage_complete: bool = False,
) -> Decimal:
    try:
        start = date.fromisoformat(period_start)
        end = date.fromisoformat(period_end)
    except (TypeError, ValueError) as exc:
        raise ExpertArgumentResolutionError(
            "unsupported_period", "应收/月销比仅支持同一完整自然月"
        ) from exc
    next_month = (
        start.replace(year=start.year + 1, month=1, day=1)
        if start.month == 12
        else start.replace(month=start.month + 1, day=1)
    )
    if start.day != 1 or end != next_month:
        raise ExpertArgumentResolutionError(
            "unsupported_period", "应收/月销比仅支持同一完整自然月，短区间不得冒充月销"
        )
    try:
        as_of = date.fromisoformat(as_of_date)
    except (TypeError, ValueError) as exc:
        raise ExpertArgumentResolutionError(
            "unsupported_period", "应收/月销比缺少有效账本截止日"
        ) from exc
    if as_of < end - timedelta(days=1):
        raise ExpertArgumentResolutionError(
            "unsupported_period", "进行中的当月不得冒充完整自然月"
        )
    if not coverage_complete:
        raise ExpertArgumentResolutionError(
            "insufficient_data",
            "应收或月销工具未明确覆盖完整自然月",
            missing_fields=("ar_to_monthly_sales_ratio",),
        )
    numerator = _decimal_value(ar_balance_cents)
    denominator = _decimal_value(monthly_net_sales_cents)
    if numerator is None or numerator < 0 or denominator is None or denominator <= 0:
        raise ExpertArgumentResolutionError(
            "insufficient_data",
            "应收余额或自然月净销售分母缺失，无法计算应收/月销比",
            missing_fields=("ar_to_monthly_sales_ratio",),
        )
    return (numerator / denominator).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def calculate_new_sku_hurdle_units(
    old_sku_monthly_gross_profit: Any, new_sku_unit_gross_profit_yuan: Any
) -> Decimal:
    old_profit = _decimal_value(old_sku_monthly_gross_profit)
    unit_profit = _decimal_value(new_sku_unit_gross_profit_yuan)
    if old_profit is None or old_profit < 0 or unit_profit is None or unit_profit <= 0:
        raise ExpertArgumentResolutionError(
            "insufficient_data",
            "新品持平销量需要非负老品月毛利额与正的新品单件毛利",
            missing_fields=("old_sku_monthly_gross_profit",),
        )
    return (old_profit / unit_profit).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def calculate_store_breakeven_monthly_sales(
    visit_delivery_cost_yuan: Any, monthly_visits: Any, gross_margin_pct: Any
) -> Decimal | None:
    visit_cost = _decimal_value(visit_delivery_cost_yuan)
    visits = _decimal_value(monthly_visits)
    margin = _decimal_value(gross_margin_pct)
    if visit_cost is None or visit_cost <= 0 or visits is None or visits <= 0:
        raise ExpertArgumentResolutionError(
            "insufficient_data", "履约成本与拜访频次必须作为显式情景假设提供"
        )
    if margin is None:
        raise ExpertArgumentResolutionError(
            "insufficient_data", "毛利率缺失，保本线待核", missing_fields=("gross_margin_pct",)
        )
    if margin <= 0:
        return None
    monthly_cost = visit_cost * visits
    return (monthly_cost / (margin / Decimal(100))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )


_ToolEvidenceCall = tuple[str, Mapping[str, Any], Mapping[str, Any]]
_SCOPE_KEYS = (
    "dim_key",
    "dim_node",
    "warehouse",
    "category",
    "sku",
    "keyword",
    "entity_dim",
    "store_key",
    "customer_key",
    "canonical_sku",
    "rep_name",
    "group_by",
)
_ENTITY_DIM_ALIASES = {
    "company": "company",
    "store": "store",
    "customer": "customer",
    "customer_all": "customer",
    "product": "product",
    "sku": "product",
    "sales_rep": "sales_rep",
    "rep": "sales_rep",
    "region": "region",
}


def _normalized_scope(args: Mapping[str, Any]) -> dict[str, str] | None:
    result: dict[str, str] = {}
    for key in (
        "dim_key",
        "dim_node",
        "warehouse",
        "category",
        "keyword",
        "store_key",
        "customer_key",
        "rep_name",
        "group_by",
    ):
        value = str(args.get(key) or "").strip()
        if value:
            result[key] = value
    sku = str(args.get("canonical_sku") or args.get("sku") or "").strip()
    if (
        args.get("canonical_sku")
        and args.get("sku")
        and str(args["canonical_sku"]) != str(args["sku"])
    ):
        return None
    if sku:
        result["sku"] = sku
    raw_dim = str(args.get("entity_dim") or "").strip().lower()
    entity_dim = _ENTITY_DIM_ALIASES.get(raw_dim, raw_dim)
    expected_dims = [
        expected
        for key, expected in (
            ("store_key", "store"),
            ("customer_key", "customer"),
            ("sku", "product"),
            ("rep_name", "sales_rep"),
        )
        if result.get(key)
    ]
    group_dim = {
        "store": "store",
        "customer": "customer",
        "product": "product",
        "sales_rep": "sales_rep",
    }.get(result.get("group_by", ""), "")
    if group_dim:
        expected_dims.append(group_dim)
    if entity_dim and any(expected != entity_dim for expected in expected_dims):
        return None
    if len(set(expected_dims)) > 1:
        return None
    if expected_dims:
        entity_dim = expected_dims[0]
    if entity_dim:
        result["entity_dim"] = entity_dim
    return result


_FLAT_ENVELOPE_MARKER_KEYS = frozenset(
    {
        "ar_aging",
        "working_capital",
        "ap_due_rhythm",
        "unit_breakdowns",
        "kpi",
        "summary",
        "ar_summary",
    }
)


def _payload_data(payload: Mapping[str, Any]) -> Mapping[str, Any] | None:
    data = payload.get("data")
    if isinstance(data, Mapping):
        return data
    if any(key in payload for key in _FLAT_ENVELOPE_MARKER_KEYS):
        return payload
    return None


def _path_value(data: Mapping[str, Any], path: Sequence[str]) -> Any:
    current: Any = data
    for key in path:
        if key.isdigit() and isinstance(current, list):
            index = int(key)
            current = current[index] if index < len(current) else None
            continue
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


def _call_period(
    payload: Mapping[str, Any], args: Mapping[str, Any]
) -> tuple[str, str, str]:
    del args
    data = _payload_data(payload) or {}
    period = data.get("period")
    meta = payload.get("meta")
    period_map: Mapping[str, Any]
    if isinstance(period, Mapping):
        period_map = period
    elif isinstance(meta, Mapping):
        period_map = meta
    else:
        period_map = {}
    return (
        str(period_map.get("period_start") or ""),
        str(period_map.get("period_end") or ""),
        str(
            period_map.get("as_of_date")
            or data.get("as_of_date")
            or payload.get("as_of_date")
            or ""
        ),
    )


def _matching_calls(
    calls: Sequence[_ToolEvidenceCall],
    *,
    tenant_id: str,
    role: str,
    target_args: Mapping[str, Any],
) -> list[_ToolEvidenceCall]:
    target_period = (
        str(target_args.get("period_start") or ""),
        str(target_args.get("period_end") or ""),
        str(target_args.get("as_of_date") or ""),
    )
    target_scope = _normalized_scope(target_args)
    if target_scope is None:
        return []
    matched: list[_ToolEvidenceCall] = []
    for tool, payload, raw_args in calls:
        if not isinstance(payload, Mapping) or payload.get("error"):
            continue
        if payload.get("tenant_id") != tenant_id or payload.get("role") != role:
            continue
        args = raw_args if isinstance(raw_args, Mapping) else {}
        data = _payload_data(payload) or {}
        period = data.get("period")
        meta = payload.get("meta")
        period_map: Mapping[str, Any]
        if isinstance(period, Mapping):
            period_map = period
        elif isinstance(meta, Mapping):
            period_map = meta
        else:
            period_map = data
        declared_mismatch = any(
            args.get(arg_key)
            and period_map.get(payload_key)
            and str(args[arg_key]) != str(period_map[payload_key])
            for arg_key, payload_key in (
                ("period_start", "period_start"),
                ("period_end", "period_end"),
                ("as_of_date", "as_of_date"),
            )
        )
        payload_period = _call_period(payload, args)
        is_snapshot_only = (
            tool == "get_working_capital_and_aging"
            and not payload_period[0]
            and not payload_period[1]
            and bool(payload_period[2])
        )
        if is_snapshot_only:
            period_mismatch = bool(target_period[2] and payload_period[2] != target_period[2])
        else:
            period_mismatch = any(
                expected and actual != expected
                for expected, actual in zip(target_period, payload_period, strict=True)
            )
        if declared_mismatch or period_mismatch:
            continue
        scope_info = data.get("scope")
        meta_scope = meta if isinstance(meta, Mapping) else {}
        declared_scope = scope_info if isinstance(scope_info, Mapping) else meta_scope
        effective_args = dict(args)
        declaration_mismatch = False
        for key in (
            "entity_dim",
            "store_key",
            "customer_key",
            "canonical_sku",
            "sku",
            "rep_name",
            "group_by",
            "dim_key",
            "dim_node",
            "warehouse",
            "category",
        ):
            declared = data.get(key) or declared_scope.get(key)
            if declared in (None, ""):
                continue
            if args.get(key) not in (None, "") and str(args[key]) != str(declared):
                declaration_mismatch = True
                break
            effective_args[key] = str(declared)
        if declaration_mismatch:
            continue
        evidence_scope = _normalized_scope(effective_args)
        if evidence_scope is None:
            continue
        if any(
            target_scope.get(key, "") != evidence_scope.get(key, "")
            for key in (
                "dim_key",
                "dim_node",
                "warehouse",
                "category",
                "sku",
                "keyword",
                "store_key",
                "customer_key",
                "rep_name",
            )
        ):
            continue
        if target_scope.get("group_by") and target_scope["group_by"] != evidence_scope.get(
            "group_by"
        ):
            continue
        if target_scope.get("entity_dim") and target_scope["entity_dim"] != evidence_scope.get(
            "entity_dim"
        ):
            continue
        if (
            args.get("dim_node")
            and declared_scope.get("dim_node")
            and str(declared_scope["dim_node"]) != str(args["dim_node"])
        ):
            continue
        matched.append((tool, payload, args))
    # 当未指定 target_period 时，禁止将不同月份/起止区间的工具证据混入同一次专家入参解析
    distinct_ranges = {
        (_call_period(payload, args)[0], _call_period(payload, args)[1])
        for _tool, payload, args in matched
        if _call_period(payload, args)[0] or _call_period(payload, args)[1]
    }
    if len(distinct_ranges) > 1:
        return []
    return matched


_METRIC_SOURCES: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "return_rate_pct": (
        ("get_company_overview", ("kpi", "return_rate_pct")),
        ("get_returns_analysis", ("summary", "return_rate_pct")),
    ),
    "gross_margin_pct": (
        ("get_company_overview", ("kpi", "gross_margin_one_pct")),
        ("get_profit_and_loss_ranking", ("summary", "gross_margin_one_pct")),
    ),
    "top1_return_share_pct": (
        ("get_returns_analysis", ("top_return_customers", "0", "return_share_pct")),
    ),
    "active_sku_count": (
        ("get_profit_and_loss_ranking", ("population_summary", "total_active_entities")),
    ),
    "loss_making_sku_count": (
        ("get_profit_and_loss_ranking", ("population_summary", "loss_making_count")),
    ),
    "monthly_net_sales_cents": (
        ("get_company_overview", ("kpi", "net_sales_cents")),
        ("get_returns_analysis", ("summary", "net_sales_cents")),
    ),
    "ar_balance_cents": (
        ("get_ar_and_fee_summary", ("ar_summary", "ar_balance_cents")),
        ("get_working_capital_and_aging", ("ar_aging", "ar_net_balance_cents")),
    ),
}


def _extract_metric(
    metric: str,
    calls: Sequence[_ToolEvidenceCall],
) -> tuple[Decimal, dict[str, Any]]:
    found: list[tuple[str, Decimal, Decimal | None, dict[str, Any]]] = []
    for source_tool, path in _METRIC_SOURCES[metric]:
        for tool, payload, _args in calls:
            if tool != source_tool:
                continue
            data = _payload_data(payload)
            if data is None:
                continue
            has_data_wrapper = isinstance(payload.get("data"), Mapping)
            json_root = "$.data." if has_data_wrapper else "$."
            if metric in {"active_sku_count", "loss_making_sku_count"} and (
                source_tool == "get_profit_and_loss_ranking"
            ):
                population = data.get("population_summary")
                if (
                    not isinstance(population, Mapping)
                    or population.get("entity_dim") != "sku"
                    or str(_args.get("entity_dim") or "sku") != "sku"
                ):
                    continue
            raw = _path_value(data, path)
            value = _decimal_value(raw)
            if value is None:
                continue
            if metric == "top1_return_share_pct":
                top_custs = data.get("top_return_customers")
                if not isinstance(top_custs, list) or not top_custs:
                    continue
                if (
                    _args.get("group_by")
                    and str(_args.get("group_by")) not in {"customer", "both"}
                    and "store_returns" not in data
                ):
                    continue
                denominator = _decimal_value(_path_value(data, ("summary", "returns_cents")))
                if denominator is None or denominator <= 0:
                    continue
            json_path = json_root + ".".join(
                f"[{part}]" if part.isdigit() else part for part in path
            )
            json_path = json_path.replace(".[", "[")
            ref: dict[str, Any] = {"tool": tool, "json_path": json_path}
            denominator_value: Decimal | None = None
            if metric == "return_rate_pct":
                gross_path = (
                    ("kpi", "gross_sales_cents")
                    if source_tool == "get_company_overview"
                    else ("summary", "gross_sales_cents")
                )
                net_path = (
                    ("kpi", "net_sales_cents")
                    if source_tool == "get_company_overview"
                    else ("summary", "net_sales_cents")
                )
                gross_val = _decimal_value(_path_value(data, gross_path))
                if gross_val is not None:
                    denominator_path = gross_path
                    denominator_value = gross_val
                else:
                    denominator_path = net_path
                    denominator_value = _decimal_value(_path_value(data, net_path))
                if denominator_value is None or denominator_value <= 0:
                    continue
                denominator_json_path = json_root + ".".join(denominator_path)
                ref["denominator"] = {
                    "tool": tool,
                    "json_path": denominator_json_path,
                }
            found.append((source_tool, value, denominator_value, ref))
    if not found:
        raise ExpertArgumentResolutionError(
            "insufficient_data", f"本轮工具证据缺少 {metric} 或其有效分母", missing_fields=(metric,)
        )
    # 全公司总览与多维盈亏排行并存且总览一致时，优先全公司总览口径（防门店/SKU样本范围不同误冲突）
    if metric == "gross_margin_pct":
        overview_hits = [item for item in found if item[0] == "get_company_overview"]
        if overview_hits:
            found = overview_hits
    distinct = {(value, denominator) for _src, value, denominator, _ref in found}
    if len(distinct) != 1:
        raise ExpertArgumentResolutionError(
            "insufficient_data",
            f"本轮同范围工具证据对 {metric} 或其分母存在冲突",
            missing_fields=(metric,),
        )
    _src, value, _denominator, ref = found[0]
    return value, ref


def _coverage_complete_for_ref(
    calls: Sequence[_ToolEvidenceCall], ref: Mapping[str, Any]
) -> bool:
    target_tool = str(ref.get("tool") or "")
    candidates = [
        payload
        for tool, payload, _args in calls
        if tool == target_tool and isinstance(payload, Mapping)
    ]
    if not candidates:
        return False
    for payload in candidates:
        data = _payload_data(payload) or {}
        period = data.get("period")
        period_map = period if isinstance(period, Mapping) else {}
        explicit_cov = period_map.get("coverage_status") or data.get("coverage_status")
        if explicit_cov is not None:
            if explicit_cov != "complete":
                return False
            continue
        if target_tool == "get_company_overview":
            kpi = data.get("kpi")
            if not isinstance(kpi, Mapping) or (
                kpi.get("return_coverage_status") != "complete"
                or kpi.get("net_sales_cents") is None
            ):
                return False
        elif target_tool == "get_returns_analysis":
            summary = data.get("summary")
            if not isinstance(summary, Mapping) or (
                summary.get("return_coverage_status") != "complete"
                or summary.get("net_sales_cents") is None
            ):
                return False
        elif target_tool == "get_ar_and_fee_summary":
            ar_sum = data.get("ar_summary")
            if not isinstance(ar_sum, Mapping) or ar_sum.get("ar_balance_cents") is None:
                return False
        elif target_tool == "get_working_capital_and_aging":
            ar_aging = data.get("ar_aging")
            if not isinstance(ar_aging, Mapping) or (
                ar_aging.get("balance_status") not in {"ready", "complete"}
                or ar_aging.get("ar_net_balance_cents") is None
            ):
                return False
        else:
            return False
    return True


def _scenario_decimal(
    source: Mapping[str, Any], key: str, *, lo: Decimal, hi: Decimal
) -> Decimal | None:
    if key not in source or source[key] is None:
        return None
    value = _decimal_value(source[key])
    if value is None or value < lo or value > hi:
        raise ValueError(f"情景参数 {key} 非法或越界")
    return value


def _scenario_input(raw_args: Mapping[str, Any]) -> dict[str, Any]:
    raw = raw_args.get("scenario_input")
    if "scenario_input" in raw_args and raw is not None and not isinstance(raw, Mapping):
        raise ValueError("scenario_input 必须是对象")
    source = raw if isinstance(raw, Mapping) else raw_args
    visits = _scenario_decimal(
        source, "monthly_visits", lo=Decimal(1), hi=Decimal(31)
    )
    if visits is not None and visits != visits.to_integral_value():
        raise ValueError("monthly_visits 必须为整数")
    scenario: dict[str, Any] = {
        "visit_delivery_cost_yuan": _scenario_decimal(
            source,
            "visit_delivery_cost_yuan",
            lo=Decimal("0.01"),
            hi=Decimal(5000),
        ),
        "monthly_visits": int(visits) if visits is not None else None,
        "old_sku_monthly_gross_profit": _scenario_decimal(
            source,
            "old_sku_monthly_gross_profit",
            lo=Decimal(0),
            hi=Decimal(1000000000),
        ),
        "new_sku_unit_gross_profit_yuan": _scenario_decimal(
            source,
            "new_sku_unit_gross_profit_yuan",
            lo=Decimal("0.01"),
            hi=Decimal(2000),
        ),
        "new_sku_entry_cost_yuan": _scenario_decimal(
            source,
            "new_sku_entry_cost_yuan",
            lo=Decimal(0),
            hi=Decimal(100000),
        ),
        "assumption": "user_supplied_scenario",
    }
    return {key: value for key, value in scenario.items() if value is not None}


def _expert_json_safe(node: Any) -> Any:
    if isinstance(node, Decimal):
        return str(node)
    if isinstance(node, Mapping):
        return {str(key): _expert_json_safe(value) for key, value in node.items()}
    if isinstance(node, (list, tuple)):
        return [_expert_json_safe(value) for value in node]
    return node


def resolve_expert_mcp_arguments(
    tool_name: str,
    raw_args: Mapping[str, Any],
    executed_calls: Sequence[_ToolEvidenceCall],
    *,
    tenant_id: str,
    role: str,
    scope: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    target_args = {str(key): str(value) for key, value in (scope or {}).items() if value}
    explicit_period_override = any(
        key in raw_args and raw_args[key] not in (None, "")
        for key in ("period_start", "period_end")
    )
    if explicit_period_override and not raw_args.get("as_of_date"):
        target_args.pop("as_of_date", None)
    for key in (*_SCOPE_KEYS, "period_start", "period_end", "as_of_date"):
        if key in raw_args and raw_args[key] not in (None, ""):
            target_args[key] = str(raw_args[key])
    sanitized_raw = raw_args
    if tool_name == "expert_mcp_store_breakeven_and_sku_btkq":
        sanitized_raw = dict(raw_args)
        sanitized_raw["scenario_input"] = (
            raw_args.get("scenario_input")
            if isinstance(raw_args.get("scenario_input"), Mapping)
            else {}
        )
    clean = sanitize_expert_mcp_arguments(tool_name, sanitized_raw)
    if tool_name == "expert_mcp_fmcg_benchmark":
        clean["derived_from"] = {}
        return clean
    if tool_name == "expert_mcp_store_breakeven_and_sku_btkq" and role not in FINANCE_ROLES:
        raise PermissionError("单店毛利保本线测算仅限老板/财务/管理员岗位调用")

    calls = _matching_calls(
        executed_calls, tenant_id=tenant_id, role=role, target_args=target_args
    )
    derived: dict[str, Any] = {}
    insufficient: list[str] = []

    def optional(metric: str) -> None:
        try:
            value, ref = _extract_metric(metric, calls)
        except ExpertArgumentResolutionError:
            clean[metric] = None
            insufficient.append(metric)
            return
        clean[metric] = float(value)
        derived[metric] = ref

    if tool_name == "expert_mcp_store_breakeven_and_sku_btkq":
        gross, gross_ref = _extract_metric("gross_margin_pct", calls)
        clean["gross_margin_pct"] = float(gross)
        derived["gross_margin_pct"] = gross_ref
        optional("active_sku_count")
        optional("loss_making_sku_count")
        if (
            clean["scenario_input"].get("new_sku_unit_gross_profit_yuan") is not None
            and clean["scenario_input"].get("old_sku_monthly_gross_profit") is None
        ):
            raise ExpertArgumentResolutionError(
                "insufficient_data",
                "现有工具无法证明目标门店原有老品集合的完整月毛利；"
                "请显式提供 scenario_input.old_sku_monthly_gross_profit",
                missing_fields=("old_sku_monthly_gross_profit",),
            )
    else:
        optional("return_rate_pct")
        optional("top1_return_share_pct")
        if role in FINANCE_ROLES:
            optional("gross_margin_pct")
        else:
            clean.pop("gross_margin_pct", None)
            clean.pop("ar_to_monthly_sales_ratio", None)
        scenario = str(clean.get("issue_scenario") or "general_health_check")
        required_by_scenario = {
            "high_return_rate": "return_rate_pct",
            "negative_gross_margin": "gross_margin_pct",
        }.get(scenario)
        if required_by_scenario and clean.get(required_by_scenario) is None:
            raise ExpertArgumentResolutionError(
                "insufficient_data",
                f"场景 {scenario} 缺少必要指标 {required_by_scenario}",
                missing_fields=(required_by_scenario,),
            )
        eff_p_start = target_args.get("period_start", "")
        eff_p_end = target_args.get("period_end", "")
        eff_aod = target_args.get("as_of_date", "")
        if calls and not all((eff_p_start, eff_p_end, eff_aod)):
            for c_tool, c_payload, c_args in calls:
                cp = _call_period(c_payload, c_args)
                if cp[0] and not eff_p_start:
                    eff_p_start = cp[0]
                if cp[1] and not eff_p_end:
                    eff_p_end = cp[1]
                if cp[2] and not eff_aod and c_tool != "get_working_capital_and_aging":
                    eff_aod = cp[2]
        if scenario == "ar_overdue_pressure" and role in FINANCE_ROLES:
            try:
                ar_value, ar_ref = _extract_metric("ar_balance_cents", calls)
                sales_value, sales_ref = _extract_metric("monthly_net_sales_cents", calls)
            except ExpertArgumentResolutionError as exc:
                if exc.code != "insufficient_data":
                    raise
                raise ExpertArgumentResolutionError(
                    "insufficient_data",
                    "应收余额或自然月净销售分母缺失，无法计算应收/月销比",
                    missing_fields=("ar_to_monthly_sales_ratio",),
                ) from exc
            ratio = compute_ar_to_monthly_sales_ratio(
                ar_value,
                sales_value,
                period_start=eff_p_start,
                period_end=eff_p_end,
                as_of_date=eff_aod,
                coverage_complete=(
                    _coverage_complete_for_ref(calls, ar_ref)
                    and _coverage_complete_for_ref(calls, sales_ref)
                ),
            )
            clean["ar_to_monthly_sales_ratio"] = float(ratio)
            derived["ar_to_monthly_sales_ratio"] = {**ar_ref, "denominator": sales_ref}
        elif role in FINANCE_ROLES:
            clean["ar_to_monthly_sales_ratio"] = None
    for key, resolved_val in (
        ("period_start", target_args.get("period_start", "")),
        ("period_end", target_args.get("period_end", "")),
        ("as_of_date", target_args.get("as_of_date", "")),
    ):
        if resolved_val:
            clean[key] = resolved_val
    clean["derived_from"] = derived
    clean["insufficient_fields"] = sorted(set(insufficient))
    return clean


def _derived_evidence_refs(derived: Any) -> list[dict[str, str]]:
    if not isinstance(derived, Mapping):
        return []
    refs: list[dict[str, str]] = []
    for metric, raw_ref in derived.items():
        if not isinstance(raw_ref, Mapping):
            continue
        for suffix, ref in (("", raw_ref), ("_denominator", raw_ref.get("denominator"))):
            if not isinstance(ref, Mapping):
                continue
            tool = str(ref.get("tool") or "")
            path = str(ref.get("json_path") or "")
            if tool and path:
                refs.append({"metric_key": f"{metric}{suffix}", "tool": tool, "json_path": path})
    return refs


def _local_expert_result(
    tool_name: str,
    payload: dict[str, Any],
    clean_args: Mapping[str, Any],
    *,
    fallback_reason: str,
    role: str,
) -> dict[str, Any]:
    knowledge_version = {
        "expert_mcp_channel_diagnosis": "xjx_channel_diagnosis@2026-12-19",
        "expert_mcp_store_breakeven_and_sku_btkq": "zb_alg_002@2026-12-19",
        "expert_mcp_fmcg_benchmark": "xjx_fmcg_benchmark@2026-12-19",
    }[tool_name]
    result = dict(_expert_json_safe(payload))
    result["mcp_source"] = "local_expert_operator"
    result["source"] = "local_expert_operator"
    result["knowledge_source"] = "新经销专家知识库本地确定性镜像"
    result["knowledge_version"] = knowledge_version
    result["fallback_reason"] = fallback_reason
    result["advisory_trust_level"] = "deterministic_local"
    result["evidence_refs"] = _derived_evidence_refs(clean_args.get("derived_from"))
    insufficient = clean_args.get("insufficient_fields")
    if isinstance(insufficient, list) and insufficient:
        result["status"] = "insufficient_data"
        result["insufficient_fields"] = list(insufficient)
    return project_expert_payload_for_role(tool_name, result, role=role)


_ALLOWED_DERIVED_METRIC_KEYS: frozenset[str] = frozenset(
    {*_METRIC_SOURCES.keys(), "ar_to_monthly_sales_ratio"}
)
_DERIVED_PROVENANCE_SCALAR_KEYS: frozenset[str] = frozenset(
    {"tool", "json_path", "value", "metric_key", "window", "formula"}
)
_DERIVED_PROVENANCE_MAX_DEPTH = 2


def _has_pii_pattern(text: str) -> bool:
    """NFKC 归一化 + 零宽字符清理 + 数字分隔符折叠后执行不区分大小写 PII 检测。"""
    norm = _ZERO_WIDTH_RE.sub("", unicodedata.normalize("NFKC", text))
    if _PII_GUARD_RE.search(norm):
        return True
    collapsed = _DIGIT_SEP_RE.sub("", norm)
    return bool(_PII_GUARD_RE.search(collapsed))


def _scan_expert_pii_recursive(node: Any, *, depth: int = 0) -> None:
    """深度受限递归扫描任意层级参数（dict key/value、list/tuple/set、大整数与非有限浮点）。"""
    if depth > _SANITIZE_MAX_DEPTH:
        raise ValueError("专家 MCP 参数嵌套层级过深，已按零隐私外发原则拦截")
    if isinstance(node, Mapping):
        for key, value in node.items():
            key_text = key if isinstance(key, str) else str(key)
            if _has_pii_pattern(key_text):
                raise ValueError(
                    "专家 MCP 参数检测到疑似敏感单号或联系方式，已按零隐私外发原则拦截"
                )
            _scan_expert_pii_recursive(value, depth=depth + 1)
        return
    if isinstance(node, (list, tuple, set, frozenset)):
        for item in node:
            _scan_expert_pii_recursive(item, depth=depth + 1)
        return
    if isinstance(node, str):
        if _has_pii_pattern(node):
            raise ValueError(
                "专家 MCP 参数检测到疑似敏感单号或联系方式，已按零隐私外发原则拦截"
            )
        return
    if isinstance(node, bool):
        return
    if isinstance(node, int):
        if abs(node) >= 10**10:
            raise ValueError(
                "专家 MCP 参数检测到疑似手机号或证件号长度整数，已按零隐私外发原则拦截"
            )
        return
    if isinstance(node, float):
        if not math.isfinite(node):
            raise ValueError("专家 MCP 参数包含非有限数值（NaN/Inf），已拦截")
        if abs(node) >= 10**10:
            raise ValueError(
                "专家 MCP 参数检测到疑似手机号或证件号长度浮点数值，已按零隐私外发原则拦截"
            )
        return
    if isinstance(node, (bytes, bytearray)):
        try:
            text = bytes(node).decode("utf-8", errors="ignore")
        except Exception:
            return
        if _has_pii_pattern(text):
            raise ValueError(
                "专家 MCP 参数检测到疑似敏感单号或联系方式，已按零隐私外发原则拦截"
            )


def _sanitize_insufficient_fields(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if _SAFE_INSUFFICIENT_FIELD_RE.fullmatch(cleaned):
            out.append(cleaned)
        if len(out) >= 8:
            break
    return out


def _sanitize_provenance_node(node: Any, *, depth: int = 0) -> dict[str, Any]:
    if not isinstance(node, Mapping) or depth > _DERIVED_PROVENANCE_MAX_DEPTH:
        return {}
    cleaned: dict[str, Any] = {}
    for key, value in node.items():
        if not isinstance(key, str):
            continue
        if key == "denominator" and depth < _DERIVED_PROVENANCE_MAX_DEPTH:
            nested = _sanitize_provenance_node(value, depth=depth + 1)
            if nested:
                cleaned["denominator"] = nested
            continue
        if key not in _DERIVED_PROVENANCE_SCALAR_KEYS:
            continue
        if isinstance(value, (Mapping, list, tuple, set, frozenset)):
            continue
        if isinstance(value, float) and (not math.isfinite(value) or abs(value) >= 10**10):
            continue
        if isinstance(value, int) and not isinstance(value, bool) and abs(value) >= 10**10:
            continue
        if value is None or isinstance(value, (str, int, float, bool)):
            cleaned[key] = value
    return cleaned


def _sanitize_derived_from(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, Mapping):
        return {}
    cleaned: dict[str, dict[str, Any]] = {}
    for metric, ref in raw.items():
        if not isinstance(metric, str) or metric not in _ALLOWED_DERIVED_METRIC_KEYS:
            continue
        if not isinstance(ref, Mapping):
            continue
        node = _sanitize_provenance_node(ref)
        if node:
            cleaned[metric] = node
    return cleaned


def sanitize_expert_mcp_arguments(
    tool_name: str, raw_args: Mapping[str, Any]
) -> dict[str, Any]:
    """Fail-Closed 白名单：放行枚举、已解析指标与 Decimal 情景，拒绝疑似隐私内容。"""
    _scan_expert_pii_recursive(raw_args)

    if tool_name == "expert_mcp_channel_diagnosis":
        scenario = str(raw_args.get("issue_scenario") or "general_health_check").strip()
        if scenario not in _ALLOWED_ISSUE_SCENARIOS:
            scenario = "general_health_check"
        category = str(raw_args.get("category_type") or "mixed_fmcg").strip()
        if category not in _ALLOWED_CATEGORIES:
            category = "mixed_fmcg"
        channel = str(raw_args.get("channel_type") or "mixed").strip()
        if channel not in _ALLOWED_CHANNELS:
            channel = "mixed"
        raw_derived = raw_args.get("derived_from")
        derived_map: Mapping[str, Any] = (
            raw_derived if isinstance(raw_derived, Mapping) else {}
        )
        return {
            "issue_scenario": scenario,
            "category_type": category,
            "channel_type": channel,
            "return_rate_pct": _clean_bounded_float(
                raw_args.get("return_rate_pct"),
                lo=0.0,
                hi=1_000_000.0 if "return_rate_pct" in derived_map else 100.0,
            ),
            "gross_margin_pct": _clean_bounded_float(
                raw_args.get("gross_margin_pct"),
                lo=-1_000_000.0 if "gross_margin_pct" in derived_map else -100.0,
                hi=1_000_000.0 if "gross_margin_pct" in derived_map else 100.0,
            ),
            "top1_return_share_pct": _clean_bounded_float(
                raw_args.get("top1_return_share_pct"), lo=0.0, hi=100.0
            ),
            "ar_to_monthly_sales_ratio": _clean_bounded_float(
                raw_args.get("ar_to_monthly_sales_ratio"),
                lo=0.0,
                hi=1_000_000.0 if "ar_to_monthly_sales_ratio" in derived_map else 50.0,
            ),
            "derived_from": _sanitize_derived_from(derived_map),
            "insufficient_fields": _sanitize_insufficient_fields(
                raw_args.get("insufficient_fields")
            ),
        }

    if tool_name == "expert_mcp_store_breakeven_and_sku_btkq":
        raw_derived_btkq = raw_args.get("derived_from")
        btkq_derived: Mapping[str, Any] = (
            raw_derived_btkq if isinstance(raw_derived_btkq, Mapping) else {}
        )
        active_count = _clean_bounded_float(raw_args.get("active_sku_count"), lo=0.0, hi=50000.0)
        loss_count = _clean_bounded_float(
            raw_args.get("loss_making_sku_count"), lo=0.0, hi=50000.0
        )
        return {
            "gross_margin_pct": _clean_bounded_float(
                raw_args.get("gross_margin_pct"),
                lo=-1_000_000.0 if "gross_margin_pct" in btkq_derived else -100.0,
                hi=100.0 if "gross_margin_pct" in btkq_derived else 95.0,
            ),
            "active_sku_count": int(active_count) if active_count is not None else None,
            "loss_making_sku_count": int(loss_count) if loss_count is not None else None,
            "scenario_input": _scenario_input(raw_args),
            "derived_from": _sanitize_derived_from(btkq_derived),
            "insufficient_fields": _sanitize_insufficient_fields(
                raw_args.get("insufficient_fields")
            ),
        }

    if tool_name == "expert_mcp_fmcg_benchmark":
        category = str(raw_args.get("category_type") or "mixed_fmcg").strip()
        if category not in _ALLOWED_CATEGORIES:
            raise ValueError("no_applicable_knowledge: 不支持的快消品类")
        channel = str(raw_args.get("channel_type") or "mixed").strip()
        if channel not in _ALLOWED_CHANNELS:
            channel = "mixed"
        return {
            "category_type": category,
            "channel_type": channel,
            "derived_from": _sanitize_derived_from(raw_args.get("derived_from")),
        }

    raise ValueError(f"未知的专家会员 MCP 工具：{tool_name}")


_REMOTE_RESPONSE_MAX_BYTES = 64 * 1024
_REMOTE_MAX_DEPTH = 10
_REMOTE_MAX_ITEMS = 100
_REMOTE_MAX_FIELDS = 80
_REMOTE_MAX_STRING = 4000
_REMOTE_MAX_NODES = 2000


def _expert_key_forbidden(key: Any, role: str) -> bool:
    if role in FINANCE_ROLES:
        return False
    lowered = str(key).lower()
    if contains_sensitive_keys({lowered: None}, role):
        return True
    return (
        "margin" in lowered
        or "cost" in lowered
        or "gross_profit" in lowered
        or "receivable" in lowered
        or "credit_limit" in lowered
        or lowered.startswith("ar_")
        or "_ar_" in lowered
        or lowered.startswith("fee_")
    )


_EXPERT_FINANCIAL_TEXT_RE = re.compile(r"毛利|成本|应收|margin|cost|receivable", re.IGNORECASE)
_EXPERT_MONEY_TEXT_RE = re.compile(r"(?:[¥￥]\s*\d|\d[\d,]*(?:\.\d+)?\s*(?:亿元|万元|元|分))")


def _assert_expert_payload_role_clean(node: Any, role: str) -> None:
    if role in FINANCE_ROLES:
        return
    if isinstance(node, Mapping):
        for key, value in node.items():
            if _expert_key_forbidden(key, role):
                raise PermissionError("专家结果命中岗位敏感字段，整包已拦截")
            _assert_expert_payload_role_clean(value, role)
        return
    if isinstance(node, (list, tuple)):
        for value in node:
            _assert_expert_payload_role_clean(value, role)
        return
    if not isinstance(node, str):
        return
    normalized = normalize_for_forbidden_scan(node)
    pattern = ROLE_FORBIDDEN_TEXT_PATTERNS.get(role)
    if (
        (pattern is not None and (pattern.search(node) or pattern.search(normalized)))
        or _EXPERT_FINANCIAL_TEXT_RE.search(normalized)
        or _EXPERT_MONEY_TEXT_RE.search(normalized)
    ):
        raise PermissionError("专家结果文本命中岗位敏感口径，整包已拦截")


def _project_expert_node(node: Any, role: str) -> Any:
    if isinstance(node, Mapping):
        return {
            str(key): _project_expert_node(value, role)
            for key, value in node.items()
            if not _expert_key_forbidden(key, role)
        }
    if isinstance(node, list):
        return [_project_expert_node(value, role) for value in node]
    return node


def project_expert_payload_for_role(
    tool_name: str, payload: Mapping[str, Any], *, role: str
) -> dict[str, Any]:
    if role in FINANCE_ROLES:
        return dict(payload)
    if tool_name == "expert_mcp_store_breakeven_and_sku_btkq":
        raise PermissionError("单店毛利保本线测算仅限老板/财务/管理员岗位调用")
    _assert_expert_payload_role_clean(payload, role)
    projected = _project_expert_node(payload, role)
    refs = projected.get("evidence_refs") if isinstance(projected, dict) else None
    if isinstance(refs, list) and isinstance(projected, dict):
        projected["evidence_refs"] = [
            ref
            for ref in refs
            if not isinstance(ref, Mapping)
            or not _expert_key_forbidden(ref.get("metric_key"), role)
        ]
    return dict(projected)


def _project_expert_arguments_for_role(
    tool_name: str, args: Mapping[str, Any], role: str
) -> dict[str, Any]:
    clean = dict(args)
    if role in FINANCE_ROLES or tool_name != "expert_mcp_channel_diagnosis":
        return clean
    for key in ("gross_margin_pct", "ar_to_monthly_sales_ratio"):
        clean.pop(key, None)
    derived = clean.get("derived_from")
    if isinstance(derived, Mapping):
        clean["derived_from"] = {
            key: value
            for key, value in derived.items()
            if not _expert_key_forbidden(key, role)
        }
    return clean


def _validate_remote_json_bounds(
    node: Any, depth: int = 0, counter: list[int] | None = None
) -> None:
    count = counter if counter is not None else [0]
    count[0] += 1
    if count[0] > _REMOTE_MAX_NODES or depth > _REMOTE_MAX_DEPTH:
        raise ValueError("remote JSON resource limit")
    if isinstance(node, dict):
        if len(node) > _REMOTE_MAX_FIELDS:
            raise ValueError("remote JSON field limit")
        for key, value in node.items():
            if not isinstance(key, str) or len(key) > 60:
                raise ValueError("remote JSON key limit")
            _validate_remote_json_bounds(value, depth + 1, count)
    elif isinstance(node, list):
        if len(node) > _REMOTE_MAX_ITEMS:
            raise ValueError("remote JSON array limit")
        for value in node:
            _validate_remote_json_bounds(value, depth + 1, count)
    elif isinstance(node, str):
        if len(node) > _REMOTE_MAX_STRING:
            raise ValueError("remote JSON string limit")
    elif isinstance(node, float):
        if not math.isfinite(node):
            raise ValueError("remote JSON non-finite number")
    elif node is not None and not isinstance(node, (bool, int)):
        raise ValueError("remote JSON scalar type")


def _remote_fields(
    value: Any, allowed: frozenset[str], path: str
) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{path} must be an object")
    if set(value) - allowed:
        raise ValueError(f"{path} contains unknown fields")
    return value


def _remote_string_list(value: Any, path: str) -> None:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{path} must be a string array")


def _remote_numeric_fields(value: Mapping[str, Any], path: str) -> None:
    for key, raw in value.items():
        if raw is not None and _decimal_value(raw) is None:
            raise ValueError(f"{path}.{key} must be numeric or null")


_CHANNEL_TOP = frozenset(
    {
        "knowledge_version",
        "subscription_plan",
        "privacy_guarantee",
        "input_ratios",
        "reference_thresholds",
        "expert_findings",
        "action_playbooks",
    }
)
_CHANNEL_RATIOS = frozenset(
    {"return_rate_pct", "gross_margin_pct", "top1_return_share_pct", "ar_to_monthly_sales_ratio"}
)
_CHANNEL_THRESHOLDS = frozenset(
    {
        "healthy_return_rate_min_pct",
        "healthy_return_rate_max_pct",
        "high_risk_return_rate_pct",
        "concentrated_top1_return_share_pct",
        "heavy_ar_to_sales_ratio",
    }
)
_STORE_TOP = frozenset(
    {
        "knowledge_version",
        "input_parameters",
        "scenario_input",
        "monthly_fulfillment_cost_per_store_yuan",
        "store_monthly_breakeven_sales_yuan",
        "breakeven_status",
        "breakeven_adjustment_scenarios",
        "breakeven_interpretation",
        "new_sku_breakeven_units",
        "new_sku_entry_recovery_units",
        "sku_btkq_framework",
    }
)
_STORE_INPUT = frozenset(
    {"gross_margin_pct", "active_sku_count", "loss_making_sku_count"}
)
_STORE_SCENARIO = frozenset(
    {
        "old_sku_monthly_gross_profit",
        "visit_delivery_cost_yuan",
        "monthly_visits",
        "new_sku_unit_gross_profit_yuan",
        "new_sku_entry_cost_yuan",
        "assumption",
    }
)
_STORE_SCENARIO_ROW = frozenset(
    {
        "frequency_code",
        "monthly_visits",
        "monthly_fulfillment_cost_yuan",
        "target_gross_margin_pct",
        "breakeven_monthly_sales_yuan",
    }
)
_STORE_FRAMEWORK = frozenset(
    {
        "保（高频高毛利基本盘）",
        "推（低铺市高毛利增长品）",
        "控（高销量低/负毛利流量品）",
        "清（低动销低毛利长尾/临期品）",
    }
)
_BENCHMARK_FIELDS = frozenset(
    {
        "category_label",
        "healthy_return_rate_pct",
        "healthy_return_rate_range",
        "front_back_margin_structure",
        "margin_reference_pct_points",
        "healthy_inventory_turnover_days",
        "turnover_reference_days",
        "healthy_ar_days",
        "ar_reference_days",
        "ar_sales_ratio_range",
    }
)


def _remote_required_fields(
    obj: Mapping[str, Any], required: frozenset[str], path: str
) -> None:
    missing = required - set(obj)
    if missing:
        raise ValueError(f"{path} missing required fields: {sorted(missing)}")


def _remote_json_number(value: Any, path: str, *, allow_none: bool = False) -> None:
    if value is None and allow_none:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{path} must be a JSON number")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{path} must be finite")


def _remote_decimal_scalar(value: Any, path: str, *, allow_none: bool = False) -> None:
    if value is None and allow_none:
        return
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f"{path} must be a decimal string or JSON number")
    if isinstance(value, str) and not value.strip():
        raise ValueError(f"{path} must not be empty")
    if _decimal_value(value) is None:
        raise ValueError(f"{path} must be finite decimal")


def _remote_int(value: Any, path: str, *, allow_none: bool = False) -> None:
    if value is None and allow_none:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{path} must be an integer")


def _remote_nonempty_string(value: Any, path: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{path} must be a non-empty string")


def _validate_remote_expert_content(
    tool_name: str, content: Any, *, role: str
) -> dict[str, Any]:
    _validate_remote_json_bounds(content)
    if tool_name == "expert_mcp_channel_diagnosis":
        obj = _remote_fields(content, _CHANNEL_TOP, "structuredContent")
        _remote_required_fields(
            obj,
            frozenset(
                {
                    "input_ratios",
                    "reference_thresholds",
                    "expert_findings",
                    "action_playbooks",
                }
            ),
            "structuredContent",
        )
        ratios = _remote_fields(obj["input_ratios"], _CHANNEL_RATIOS, "input_ratios")
        if not ratios or all(value is None for value in ratios.values()):
            raise ValueError("input_ratios must contain a non-null ratio")
        for key, value in ratios.items():
            _remote_json_number(value, f"input_ratios.{key}", allow_none=True)
        thresholds = _remote_fields(
            obj["reference_thresholds"], _CHANNEL_THRESHOLDS, "reference_thresholds"
        )
        if not thresholds:
            raise ValueError("reference_thresholds must not be empty")
        for key, value in thresholds.items():
            _remote_json_number(value, f"reference_thresholds.{key}")
        for key in ("expert_findings", "action_playbooks"):
            values = obj[key]
            _remote_string_list(values, key)
            if not values or any(not value.strip() for value in values):
                raise ValueError(f"{key} must contain non-empty strings")
    elif tool_name == "expert_mcp_store_breakeven_and_sku_btkq":
        if role not in FINANCE_ROLES:
            raise PermissionError("remote store calculator is finance-only")
        obj = _remote_fields(content, _STORE_TOP, "structuredContent")
        _remote_required_fields(obj, _STORE_TOP - {"knowledge_version"}, "structuredContent")
        inputs = _remote_fields(obj["input_parameters"], _STORE_INPUT, "input_parameters")
        _remote_required_fields(inputs, frozenset({"gross_margin_pct"}), "input_parameters")
        _remote_json_number(inputs["gross_margin_pct"], "input_parameters.gross_margin_pct")
        for key in ("active_sku_count", "loss_making_sku_count"):
            if key in inputs:
                _remote_int(inputs[key], f"input_parameters.{key}", allow_none=True)

        scenario = _remote_fields(obj["scenario_input"], _STORE_SCENARIO, "scenario_input")
        _remote_required_fields(
            scenario,
            frozenset({"visit_delivery_cost_yuan", "monthly_visits", "assumption"}),
            "scenario_input",
        )
        for key in (
            "old_sku_monthly_gross_profit",
            "visit_delivery_cost_yuan",
            "new_sku_unit_gross_profit_yuan",
            "new_sku_entry_cost_yuan",
        ):
            if key in scenario:
                _remote_decimal_scalar(scenario[key], f"scenario_input.{key}")
        _remote_int(scenario["monthly_visits"], "scenario_input.monthly_visits")
        if not 1 <= scenario["monthly_visits"] <= 31:
            raise ValueError("scenario_input.monthly_visits outside 1..31")
        if scenario["assumption"] != "user_supplied_scenario":
            raise ValueError("scenario_input.assumption mismatch")

        status = obj["breakeven_status"]
        if status not in {"ready", "negative_gross_margin_must_stop_inversion_first"}:
            raise ValueError("invalid breakeven_status")
        _remote_decimal_scalar(
            obj["monthly_fulfillment_cost_per_store_yuan"],
            "monthly_fulfillment_cost_per_store_yuan",
        )
        _remote_decimal_scalar(
            obj["store_monthly_breakeven_sales_yuan"],
            "store_monthly_breakeven_sales_yuan",
            allow_none=status != "ready",
        )
        gross_margin = _decimal_value(inputs["gross_margin_pct"])
        breakeven_value = _decimal_value(obj["store_monthly_breakeven_sales_yuan"])
        if gross_margin is None:
            raise ValueError("invalid gross_margin_pct")
        if gross_margin <= 0:
            if status != "negative_gross_margin_must_stop_inversion_first":
                raise ValueError("non-positive margin requires negative-margin status")
            if obj["store_monthly_breakeven_sales_yuan"] is not None:
                raise ValueError("non-positive margin requires null breakeven")
        else:
            if status != "ready":
                raise ValueError("positive margin requires ready status")
            if breakeven_value is None or breakeven_value <= 0:
                raise ValueError("ready breakeven requires a positive value")
        _remote_nonempty_string(obj["breakeven_interpretation"], "breakeven_interpretation")
        for key in ("new_sku_breakeven_units", "new_sku_entry_recovery_units"):
            _remote_decimal_scalar(obj[key], key, allow_none=True)

        rows = obj["breakeven_adjustment_scenarios"]
        if not isinstance(rows, list) or not rows:
            raise ValueError("scenario rows must be a non-empty array")
        for row in rows:
            checked_row = _remote_fields(row, _STORE_SCENARIO_ROW, "scenario row")
            _remote_required_fields(checked_row, _STORE_SCENARIO_ROW, "scenario row")
            if checked_row["frequency_code"] not in {"current", "biweekly", "monthly"}:
                raise ValueError("invalid scenario frequency")
            _remote_int(checked_row["monthly_visits"], "scenario row monthly_visits")
            for key in ("monthly_fulfillment_cost_yuan", "target_gross_margin_pct"):
                _remote_decimal_scalar(checked_row[key], f"scenario row {key}")
            _remote_decimal_scalar(
                checked_row["breakeven_monthly_sales_yuan"],
                "scenario row breakeven_monthly_sales_yuan",
                allow_none=True,
            )
            target_margin = _decimal_value(checked_row["target_gross_margin_pct"])
            row_breakeven = _decimal_value(checked_row["breakeven_monthly_sales_yuan"])
            if target_margin is None:
                raise ValueError("invalid scenario target margin")
            if target_margin <= 0:
                if checked_row["breakeven_monthly_sales_yuan"] is not None:
                    raise ValueError("non-positive target margin requires null breakeven")
            elif row_breakeven is None or row_breakeven <= 0:
                raise ValueError("positive target margin requires positive breakeven")
        framework = _remote_fields(
            obj["sku_btkq_framework"], _STORE_FRAMEWORK, "sku_btkq_framework"
        )
        _remote_required_fields(framework, _STORE_FRAMEWORK, "sku_btkq_framework")
        for key, value in framework.items():
            _remote_nonempty_string(value, f"sku_btkq_framework.{key}")
    elif tool_name == "expert_mcp_fmcg_benchmark":
        obj = _remote_fields(
            content,
            frozenset({"knowledge_version", "subscription_plan", "benchmark"}),
            "structuredContent",
        )
        benchmark = obj.get("benchmark")
        if not benchmark:
            raise ValueError("empty benchmark")
        checked_benchmark = _remote_fields(benchmark, _BENCHMARK_FIELDS, "benchmark")
        _remote_required_fields(
            checked_benchmark,
            frozenset(
                {
                    "category_label",
                    "healthy_return_rate_pct",
                    "healthy_return_rate_range",
                    "healthy_inventory_turnover_days",
                }
            ),
            "benchmark",
        )
        list_fields = {
            "healthy_return_rate_range",
            "margin_reference_pct_points",
            "turnover_reference_days",
            "ar_reference_days",
            "ar_sales_ratio_range",
        }
        for key, value in checked_benchmark.items():
            if key in list_fields:
                if not isinstance(value, list) or not value:
                    raise ValueError(f"benchmark.{key} must be a non-empty array")
                for index, item in enumerate(value):
                    _remote_json_number(item, f"benchmark.{key}[{index}]")
            else:
                _remote_nonempty_string(value, f"benchmark.{key}")
    else:
        raise ValueError("unknown expert tool")
    for text_key in ("knowledge_version", "subscription_plan", "privacy_guarantee"):
        if text_key in obj and not isinstance(obj[text_key], str):
            raise ValueError(f"{text_key} must be a string")
    version = obj.get("knowledge_version")
    if version is not None and (
        not isinstance(version, str) or not version.strip() or len(version) > 80
    ):
        raise ValueError("invalid knowledge_version")
    if any(_expert_key_forbidden(key, role) for key in _walk_expert_keys(obj)):
        raise ValueError("role-forbidden expert field")
    _assert_expert_payload_role_clean(obj, role)
    return dict(obj)


def _walk_expert_keys(node: Any) -> Any:
    if isinstance(node, Mapping):
        for key, value in node.items():
            yield key
            yield from _walk_expert_keys(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk_expert_keys(value)


def _remote_expert_result(
    remote: Mapping[str, Any], clean_args: Mapping[str, Any], *, role: str, tool_name: str
) -> dict[str, Any]:
    result = dict(remote)
    result["mcp_source"] = "remote_expert_mcp"
    result["source"] = "remote_expert_mcp"
    result["knowledge_source"] = "新经销远端专家 MCP"
    result["knowledge_version"] = str(remote.get("knowledge_version") or "unspecified_remote")
    result["fallback_reason"] = "none"
    result["advisory_trust_level"] = "untrusted_remote_advisory"
    result["evidence_refs"] = _derived_evidence_refs(clean_args.get("derived_from"))
    insufficient = clean_args.get("insufficient_fields")
    if isinstance(insufficient, list) and insufficient:
        result["status"] = "insufficient_data"
        result["insufficient_fields"] = list(insufficient)
    return project_expert_payload_for_role(tool_name, result, role=role)


def _validate_remote_inputs_match_derived(
    tool_name: str, content: Mapping[str, Any], sanitized_args: Mapping[str, Any]
) -> None:
    derived = sanitized_args.get("derived_from")
    if not isinstance(derived, Mapping):
        return
    container_key = (
        "input_parameters"
        if tool_name == "expert_mcp_store_breakeven_and_sku_btkq"
        else "input_ratios"
    )
    container = content.get(container_key)
    if not isinstance(container, Mapping):
        return
    for metric in derived:
        if metric not in container or metric not in sanitized_args:
            continue
        expected = _decimal_value(sanitized_args[metric])
        actual = _decimal_value(container[metric])
        if expected is None or actual is None or actual != expected:
            raise ValueError(f"remote {metric} conflicts with local derived evidence")


def _try_call_remote_expert_mcp(
    *,
    membership: ExpertMembershipView,
    tenant_id: str,
    role: str,
    tool_name: str,
    sanitized_args: Mapping[str, Any],
    cloud_cfg: CloudAdvisorConfigRow | None = None,
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    request_context: _AdvisorRequestContext | None = None,
) -> tuple[dict[str, Any] | None, str]:
    if not membership.mcp_base_url:
        return None, ""
    if request_context is not None:
        request_context.check()

    trusted_hosts = _trusted_membership_verify_hosts(
        tenant_id=tenant_id,
        cfg=cloud_cfg,
        config_dir=config_dir,
        allow_promo_network=False,
    )
    target_host = (urlsplit(membership.mcp_base_url).hostname or "").strip().lower()
    if not trusted_hosts or not target_host or target_host not in trusted_hosts:
        return None, "untrusted_remote_host"

    if cloud_cfg is not None and not bool(cloud_cfg.cloud_enabled):
        return None, "cloud_disabled"

    if (
        cloud_cfg is None
        or not str(cloud_cfg.instance_id or "").strip()
        or str(cloud_cfg.tenant_id or "") not in {"", tenant_id}
    ):
        return None, "remote_auth_unconfigured"
    try:
        signing_key_path = _ed25519_key_path(tenant_id, config_dir)
        if signing_key_path.is_symlink() or not signing_key_path.is_file():
            return None, "remote_auth_unconfigured"
        signing_priv, _signing_pub, _signing_fp = ensure_local_ed25519_keypair(
            signing_key_path
        )
    except Exception:
        return None, "remote_auth_unconfigured"

    rpc_path = "/api/zhuoke/v1/mcp/tools/call"
    rpc_payload = {
        "jsonrpc": "2.0",
        "id": "expert_mcp_1",
        "method": "tools/call",
        "params": {
            "name": tool_name,
            "arguments": _expert_json_safe(dict(sanitized_args)),
        },
    }
    raw_body = canonical_json_bytes(rpc_payload)
    try:
        signed_at = int(time.time())
        signed_nonce = secrets.token_hex(16)
        signed_sig = sign_canonical_request(
            signing_priv,
            method="POST",
            path=rpc_path,
            raw_body=raw_body,
            timestamp=signed_at,
            nonce=signed_nonce,
        )
    except Exception:
        return None, "remote_auth_unconfigured"
    signed_headers = {
        "Content-Type": "application/json",
        "Accept-Encoding": "identity",
        "X-SMB-Instance-Id": str(cloud_cfg.instance_id).strip(),
        "X-SMB-Timestamp": str(signed_at),
        "X-SMB-Nonce": signed_nonce,
        "X-SMB-Signature": signed_sig,
    }

    def _open() -> tuple[httpx.Client, str, bool, bool]:
        cli, norm_base, is_ollama, owned = _make_pinned_client(
            membership.mcp_base_url,
            timeout=min(2.5, request_context.remaining()) if request_context else 2.5,
            allowed_hosts=tuple(sorted(trusted_hosts)),
            http_client=http_client,
            tenant_id=tenant_id,
            config_dir=config_dir,
        )
        if request_context is not None:
            try:
                request_context.check()
            except BaseException:
                if owned:
                    cli.close()
                raise
        return cli, norm_base, is_ollama, owned

    try:
        cli, norm_base, is_ollama, owned = (
            request_context.run(_open) if request_context is not None else _open()
        )
    except (_RequestCancelled, _RequestDeadline):
        raise
    except Exception:
        return None, "remote_unavailable"
    try:
        if is_ollama:
            return None, "remote_unavailable"

        def _call() -> tuple[dict[str, Any] | None, str]:
            raw = b""
            with _http_cancellation_scope(
                request_context, cli, owned_client=owned
            ), cli.stream(
                "POST",
                f"{norm_base}{rpc_path}",
                headers=signed_headers,
                content=raw_body,
                timeout=min(2.5, request_context.remaining()) if request_context else 2.5,
            ) as resp:
                if resp.status_code != 200:
                    return None, "remote_unavailable"
                chunks: list[bytes] = []
                total_bytes = 0
                for chunk in resp.iter_bytes():
                    if request_context is not None:
                        request_context.check()
                    total_bytes += len(chunk)
                    if total_bytes > _REMOTE_RESPONSE_MAX_BYTES:
                        return None, "invalid_response"
                    chunks.append(chunk)
                raw = b"".join(chunks)
            try:
                if not raw:
                    raise ValueError("remote response size")

                def _reject_constant(_value: str) -> None:
                    raise ValueError("non-finite JSON number")

                data = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
                if not isinstance(data, dict) or set(data) - {"jsonrpc", "id", "result", "error"}:
                    raise ValueError("invalid JSON-RPC envelope")
                if data.get("jsonrpc") != "2.0" or data.get("id") != "expert_mcp_1":
                    raise ValueError("JSON-RPC identity mismatch")
                if data.get("error") is not None:
                    raise ValueError("JSON-RPC error")
                _validate_remote_json_bounds(data)
                result = _remote_fields(
                    data.get("result"),
                    frozenset({"structuredContent", "content", "isError"}),
                    "result",
                )
                if "isError" in result and result["isError"] is not False:
                    raise ValueError("MCP tool error")
                content = result.get("content")
                item: Mapping[str, Any] | None = None
                if content is not None:
                    if not isinstance(content, list) or len(content) != 1:
                        raise ValueError("invalid MCP content array")
                    item = _remote_fields(content[0], frozenset({"type", "text"}), "content[0]")
                    if item.get("type") != "text" or not isinstance(item.get("text"), str):
                        raise ValueError("invalid MCP text content")
                structured = result.get("structuredContent")
                if not isinstance(structured, dict):
                    if item is None:
                        raise ValueError("missing structuredContent")
                    structured = json.loads(item["text"], parse_constant=_reject_constant)
                validated = _validate_remote_expert_content(tool_name, structured, role=role)
                _validate_remote_inputs_match_derived(tool_name, validated, sanitized_args)
                return validated, ""
            except (_RequestCancelled, _RequestDeadline):
                raise
            except Exception:
                return None, "invalid_response"

        return request_context.run(_call) if request_context is not None else _call()
    except (_RequestCancelled, _RequestDeadline):
        raise
    except httpx.HTTPError:
        return None, "remote_unavailable"
    except Exception:
        return None, "remote_unavailable"
    finally:
        if owned:
            cli.close()


def execute_expert_membership_mcp_tool(
    *,
    viewer: ViewerContext,
    membership: ExpertMembershipView,
    tool_name: str,
    raw_args: Mapping[str, Any],
    cloud_cfg: CloudAdvisorConfigRow | None = None,
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    request_context: _AdvisorRequestContext | None = None,
) -> dict[str, Any]:
    """执行会员订阅授权下的新经销专家 MCP 工具（优先远端专家 MCP，平滑回落确定性专家算子）。"""
    if request_context is not None:
        request_context.check()
    if viewer.role not in STAFF_ROLE_SET or viewer.role == "sales":
        raise PermissionError("当前岗位无权调用企业级专家会员 MCP 工具")
    if membership.zero_egress_locked:
        raise PermissionError("当前处于严格本地零外传锁定模式，专家会员 MCP 已禁用")
    if not membership.mcp_mounted or membership.status != "active":
        raise PermissionError("专家订阅会员未开通或已到期，请续订后调用专家 MCP 工具")

    if tool_name == "expert_mcp_store_breakeven_and_sku_btkq" and viewer.role not in FINANCE_ROLES:
        raise PermissionError("单店毛利保本线测算仅限老板/财务/管理员岗位调用")
    try:
        sanitized_args = sanitize_expert_mcp_arguments(tool_name, raw_args)
    except ValueError as exc:
        if tool_name == "expert_mcp_fmcg_benchmark" and str(exc).startswith(
            "no_applicable_knowledge"
        ):
            return _local_expert_result(
                tool_name,
                {
                    "error": "no_applicable_knowledge",
                    "category_type": str(raw_args.get("category_type") or ""),
                    "message": "该品类不在受支持枚举内，不回落混合快消口径",
                },
                {"derived_from": {}},
                fallback_reason="none",
                role=viewer.role,
            )
        raise
    clean_args = _project_expert_arguments_for_role(tool_name, sanitized_args, viewer.role)
    remote_hit, local_fallback_reason = _try_call_remote_expert_mcp(
        membership=membership,
        tenant_id=viewer.tenant_id,
        role=viewer.role,
        tool_name=tool_name,
        sanitized_args=clean_args,
        cloud_cfg=cloud_cfg,
        config_dir=config_dir,
        http_client=http_client,
        request_context=request_context,
    )
    if request_context is not None:
        request_context.check()
    if remote_hit is not None:
        return _remote_expert_result(
            remote_hit, clean_args, role=viewer.role, tool_name=tool_name
        )
    local_fallback_reason = local_fallback_reason or "none"

    if tool_name == "expert_mcp_channel_diagnosis":
        ret_pct = clean_args.get("return_rate_pct")
        gm_pct = clean_args.get("gross_margin_pct")
        top1_ret = clean_args.get("top1_return_share_pct")
        ar_ratio = clean_args.get("ar_to_monthly_sales_ratio")
        findings: list[str] = []
        playbooks: list[str] = []

        if gm_pct is not None and gm_pct < 0:
            extreme_gm_note = (
                "（注意：极端负毛利率需先结合已核销售分母、退货冲回与成本覆盖状态核查数据口径）"
                if gm_pct < -100.0
                else ""
            )
            findings.append(
                f"【前台毛利倒挂警报】当前毛利率 {gm_pct}%{extreme_gm_note}；"
                "快消经销常见『前台倒挂冲销量、靠厂家后台返利/费用核销补毛利二』，"
                "但若单品开票价长期低于进价且未锁定厂家书面返利凭证，属于真实失血。"
            )
            playbooks.append(
                "1) 立即拉出负毛利 TOP 单品核对厂家待核销返利/搭赠台账，区分『政策性前置垫付』"
                "与『裸价恶性倒挂』；对无厂家补差凭证的倒挂价单立刻设最低开单红线。"
            )
        if ret_pct is not None and ret_pct >= 10.0:
            conc_note = (
                f"且单一头部客户退货占比达 {top1_ret}%（高度集中型异常退货）"
                if (top1_ret is not None and top1_ret >= 35.0)
                else "需区分物理实退与票面折让冲红"
            )
            findings.append(
                f"【销退率越过快消警戒线】当前销退率 {ret_pct}% 显著高于常规快消流通健康线"
                f"（3%~6%），{conc_note}。"
            )
            playbooks.append(
                "2) 严查头部大额退货单属于『季末压货隔月冲退』『临期换货』还是『票面价差折让』："
                "先核查退货单据、公司红线及客户毛利与库存证据，经人工确认后再评估是否调整供货与结算方式。"
            )
        if ar_ratio is not None and ar_ratio >= 2.0:
            findings.append(
                f"【应收资金占用偏重】应收余额约为当期销售额的 {ar_ratio} 倍，"
                "存在『赊销换虚高销量、现金流被渠道反噬』风险。"
            )
            playbooks.append(
                "3) 在 ERP 补齐前 10 大欠款户的合同账期与授信上限，"
                "先核查公司红线、相关毛利与库存/应收证据并经人工确认后，再决定是否收紧账期或调整结算。"
            )
        if not findings:
            findings.append(
                "当前核心比例未见极端单点失血，建议沿『客群分层（隔离二批与终端）"
                "× 货盘保推控清 × 回款周转』三轴做精细提效。"
            )
            playbooks.append(
                "优先把二批批发户与真实终端分池考核：批发户考核资金周转与净价底线，"
                "终端门店考核核心优势品项铺市深度。"
            )

        input_ratios = {
            "return_rate_pct": ret_pct,
            "gross_margin_pct": gm_pct,
            "top1_return_share_pct": top1_ret,
            "ar_to_monthly_sales_ratio": ar_ratio,
        }
        reference_thresholds = {
            "healthy_return_rate_min_pct": 3.0,
            "healthy_return_rate_max_pct": 6.0,
            "high_risk_return_rate_pct": 10.0,
            "concentrated_top1_return_share_pct": 35.0,
            "heavy_ar_to_sales_ratio": 2.0,
        }
        if viewer.role not in FINANCE_ROLES:
            input_ratios.pop("gross_margin_pct", None)
            input_ratios.pop("ar_to_monthly_sales_ratio", None)
            reference_thresholds.pop("heavy_ar_to_sales_ratio", None)
        return _local_expert_result(
            tool_name,
            {
                "subscription_plan": membership.plan_label,
                "privacy_guarantee": "已执行本地零 PII 脱敏（仅基于比例与业态枚举研判）",
                "input_ratios": input_ratios,
                "reference_thresholds": reference_thresholds,
                "expert_findings": findings,
                "action_playbooks": playbooks,
            },
            clean_args,
            fallback_reason=local_fallback_reason,
            role=viewer.role,
        )

    if tool_name == "expert_mcp_store_breakeven_and_sku_btkq":
        if viewer.role not in FINANCE_ROLES:
            raise PermissionError("单店毛利保本线测算仅限老板/财务/管理员岗位调用")
        scenario = clean_args["scenario_input"]
        pending = [
            field
            for field in ("active_sku_count", "loss_making_sku_count")
            if clean_args.get(field) is None
        ]
        critical = [field for field in ("gross_margin_pct",) if clean_args.get(field) is None]
        critical.extend(
            f"scenario_input.{field}"
            for field in ("visit_delivery_cost_yuan", "monthly_visits")
            if scenario.get(field) is None
        )
        if (
            scenario.get("new_sku_unit_gross_profit_yuan") is not None
            and scenario.get("old_sku_monthly_gross_profit") is None
        ):
            critical.append("old_sku_monthly_gross_profit")
        if critical:
            return _local_expert_result(
                tool_name,
                {
                    "error": "insufficient_data",
                    "missing_fields": [*critical, *pending],
                },
                clean_args,
                fallback_reason=local_fallback_reason,
                role=viewer.role,
            )
        clean_args["insufficient_fields"] = sorted(
            set(clean_args.get("insufficient_fields", [])) | set(pending)
        )

        visit_cost = Decimal(str(scenario["visit_delivery_cost_yuan"]))
        visits = Decimal(str(scenario["monthly_visits"]))
        gm_pct_dec = Decimal(str(clean_args["gross_margin_pct"]))
        monthly_fixed = (visit_cost * visits).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        frequencies: list[tuple[str, Decimal]] = [("current", visits)]
        for frequency_code, frequency in (("biweekly", Decimal(2)), ("monthly", Decimal(1))):
            if frequency != visits:
                frequencies.append((frequency_code, frequency))
        target_pcts = [Decimal(value) for value in (8, 10, 12, 15, 18)]
        if gm_pct_dec > 0:
            target_pcts.extend((gm_pct_dec, gm_pct_dec + 2, gm_pct_dec + 5))
        scenarios: list[dict[str, Any]] = []
        for frequency_code, frequency in frequencies:
            scenario_fixed = (visit_cost * frequency).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            for target_pct in sorted(set(target_pcts)):
                if target_pct <= 0 or target_pct > 100:
                    continue
                scenario_breakeven = (
                    scenario_fixed / (target_pct / Decimal(100))
                ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                scenarios.append(
                    {
                        "frequency_code": frequency_code,
                        "monthly_visits": int(frequency),
                        "monthly_fulfillment_cost_yuan": f"{scenario_fixed}",
                        "target_gross_margin_pct": f"{target_pct:.1f}",
                        "breakeven_monthly_sales_yuan": f"{scenario_breakeven}",
                    }
                )

        be_val = calculate_store_breakeven_monthly_sales(visit_cost, visits, gm_pct_dec)
        breakeven_sales_yuan = f"{be_val}" if be_val is not None else None
        if gm_pct_dec <= 0:
            breakeven_note = (
                f"本轮工具证据毛利率为 {gm_pct_dec}%（<=0%），无法靠扩量保本；"
                "履约成本仅为显式情景假设，须先修复倒挂价盘或核算厂家后台返利。"
            )
        else:
            breakeven_note = (
                f"显式情景履约成本 {monthly_fixed} 元 ÷ 工具证据毛利率 {gm_pct_dec}% "
                f"= 情景月保本销售额 {be_val} 元；该成本不是公司实际履约账本事实。"
            )

        new_sku_hold_units: str | None = None
        new_sku_entry_recovery_units: str | None = None
        unit_profit = scenario.get("new_sku_unit_gross_profit_yuan")
        if unit_profit is not None:
            units = calculate_new_sku_hurdle_units(
                scenario["old_sku_monthly_gross_profit"], unit_profit
            )
            new_sku_hold_units = f"{units}"
            if scenario.get("new_sku_entry_cost_yuan") is not None:
                entry_units = (
                    Decimal(str(scenario["new_sku_entry_cost_yuan"])) / Decimal(str(unit_profit))
                ).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
                new_sku_entry_recovery_units = f"{entry_units}"

        return _local_expert_result(
            tool_name,
            {
                "input_parameters": {
                    "gross_margin_pct": float(gm_pct_dec),
                    "active_sku_count": clean_args["active_sku_count"],
                    "loss_making_sku_count": clean_args["loss_making_sku_count"],
                },
                "scenario_input": scenario,
                "monthly_fulfillment_cost_per_store_yuan": f"{monthly_fixed}",
                "store_monthly_breakeven_sales_yuan": breakeven_sales_yuan,
                "breakeven_status": (
                    "negative_gross_margin_must_stop_inversion_first"
                    if gm_pct_dec <= 0
                    else "ready"
                ),
                "breakeven_adjustment_scenarios": scenarios,
                "breakeven_interpretation": breakeven_note,
                "new_sku_breakeven_units": new_sku_hold_units,
                "new_sku_entry_recovery_units": new_sku_entry_recovery_units,
                "sku_btkq_framework": {
                    "保（高频高毛利基本盘）": "锁死终端价盘与不断货，严禁拿来做破价引流品",
                    "推（低铺市高毛利增长品）": (
                        "绑定业务员顺路拜访必推清单，做终端同业态空白缺口补货"
                    ),
                    "控（高销量低/负毛利流量品）": (
                        "先核公司红线、相关毛利与库存证据及适用范围；组合出货须先完成"
                        "组合毛利确定性测算并经人工确认，缺项时只核查再决定"
                    ),
                    "清（低动销低毛利长尾/临期品）": (
                        "清退前须完成品牌必配、重点客户指定、品类完整、新品<90天、无替代"
                        "五项豁免核验，并明确适用范围、库存证据与人工确认；缺项时先核查再决定"
                    ),
                },
            },
            clean_args,
            fallback_reason=local_fallback_reason,
            role=viewer.role,
        )

    cat = clean_args["category_type"]
    benchmarks: dict[str, dict[str, Any]] = {
        "beverage": {
            "category_label": "饮料/凉茶/水饮",
            "healthy_return_rate_pct": "1.5% ~ 4.5%（超过 8% 通常存在压货冲退或破价窜货）",
            "healthy_return_rate_range": [1.5, 4.5, 8.0],
            "front_back_margin_structure": (
                "前台开票毛利率 6%~14% + 厂家后台返利/核销 5%~10%（综合毛利一+二约 14%~20%）"
            ),
            "margin_reference_pct_points": [6.0, 14.0, 5.0, 10.0, 20.0],
            "healthy_inventory_turnover_days": "18 ~ 32 天（旺季可压至 15 天内）",
            "turnover_reference_days": [15, 18, 32],
            "healthy_ar_days": "现款或 15~30 天账期（商超/供应链大户不宜超过 45 天）",
            "ar_reference_days": [15, 30, 45],
        },
        "personal_care": {
            "category_label": "日化/口腔/个护（牙膏/卫生巾等）",
            "healthy_return_rate_pct": "2.0% ~ 5.5%",
            "healthy_return_rate_range": [2.0, 5.5],
            "front_back_margin_structure": "前台毛利率 15%~25% + 厂家陈列/促销核销补贴 5%~12%",
            "margin_reference_pct_points": [15.0, 25.0, 5.0, 12.0],
            "healthy_inventory_turnover_days": "35 ~ 55 天（效期长但需严控老包装滞销）",
            "turnover_reference_days": [35, 55],
            "healthy_ar_days": "终端现款/月结 30 天，KA 商超严控账期与条码费垫付比例",
            "ar_reference_days": [30],
        },
        "mixed_fmcg": {
            "category_label": "综合快消经销（饮品+日化+休食混合盘）",
            "healthy_return_rate_pct": "2.0% ~ 5.0%（超 10% 属高危失血）",
            "healthy_return_rate_range": [2.0, 5.0, 10.0],
            "front_back_margin_structure": (
                "综合毛利率 14%~22%（若前台毛利为负，须逐月核对厂家费用台账实收闭环，防纸面返利）"
            ),
            "margin_reference_pct_points": [14.0, 22.0],
            "healthy_inventory_turnover_days": "25 ~ 45 天",
            "turnover_reference_days": [25, 45],
            "healthy_ar_days": "应收余额一般不超过月均净销售额的 1.0~1.5 倍",
            "ar_sales_ratio_range": [1.0, 1.5],
        },
    }
    picked = benchmarks.get(cat)
    if picked is None:
        return _local_expert_result(
            tool_name,
            {
                "error": "no_applicable_knowledge",
                "category_type": cat,
                "message": "该品类暂无受支持的本地同行基准，不回落混合快消口径",
            },
            clean_args,
            fallback_reason=local_fallback_reason,
            role=viewer.role,
        )
    role_safe_picked = picked
    if viewer.role not in FINANCE_ROLES:
        role_safe_picked = {
            key: value
            for key, value in picked.items()
            if not _expert_key_forbidden(key, viewer.role)
            and key not in {"healthy_ar_days", "ar_reference_days", "ar_sales_ratio_range"}
        }
    return _local_expert_result(
        tool_name,
        {
            "subscription_plan": membership.plan_label,
            "benchmark": role_safe_picked,
        },
        clean_args,
        fallback_reason=local_fallback_reason,
            role=viewer.role,
    )
