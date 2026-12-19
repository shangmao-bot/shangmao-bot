"""新经销专家会员订阅制与远端专家 MCP 服务桥接模块（WO-61）。

架构职责：
1. 彻底废除旧版按次扣积分（20/50 积分、充值码、扣分确认条）模式，升级为「会员订阅制」：
   - 用户自配大模型（DeepSeek / OpenAI 兼容 / 本机 Ollama）即可免费畅聊并调本机 18 个查账 MCP；
   - 开通「新经销专家订阅会员」且在有效期内时，自动为 Agent Harness 额外挂载 3 个远端专家 MCP，
     有效期内不限次调用、零积分心智负担。
2. 严格隐私与零外传边界：
   - 命中 `SMB_ZERO_EGRESS=1` 或租户纯本地锁时，远端专家 MCP 工具与订阅联网校验在出网前硬阻断；
   - 发往远端专家 MCP 服务的参数强制过 `sanitize_expert_mcp_arguments` 白名单清洗：只允许脱敏比率、
     金额量级与封闭枚举，严禁携带真实客户名、员工名、手机号、地址或原始单据号。
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import math
import os
import re
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx

from shangmao.api.cloud_advisor import (
    CloudAdvisorConfigRow,
    CloudAdvisorError,
    _egress_lock_status,
    _make_pinned_client,
    _validate_tenant_id,
)
from shangmao.auth.viewer import FINANCE_ROLES, STAFF_ROLE_SET, ViewerContext
from shangmao.instance_env import trusted_instance_dir
from shangmao.updater.trust import SignatureVerificationError, verify_ed25519_signature

logger = logging.getLogger("shangmao.expert_membership_mcp")

_SHANGMAO_TZ = ZoneInfo("Asia/Shanghai")
_MEMBERSHIP_FILE_MAX_BYTES = 8192
_SUB_CODE_RE = re.compile(r"^[A-Za-z0-9._\-]{8,512}$")
# 防止自由文本意外混入手机号、身份证、单号或实名后缀
_PII_GUARD_RE = re.compile(
    r"(?:1[3-9]\d{9})|(?:\d{15,18}[0-9Xx]?)|(?:(?:XSFH|TH|RET-|SO-|PO-|PAY-)[A-Za-z0-9\-]{4,})"
)

MembershipStatusLiteral = Literal["active", "expired", "inactive"]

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
        os.replace(tmp_name, path)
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
    return ExpertMembershipRecord(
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
    )


def _parse_iso_dt(raw: str) -> datetime | None:
    txt = str(raw or "").strip()
    if not txt:
        return None
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        try:
            d = date.fromisoformat(txt[:10])
            return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=_SHANGMAO_TZ)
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
) -> ExpertMembershipView:
    """汇总计算当前租户的专家会员订阅状态与 MCP 挂载态。

    兼容策略：
    - 优先采用 `expert_membership.json` 显式会员订阅记录；
    - 若尚未写入独立订阅文件，但租户已在旧版激活过实例（`cfg.instance_id` 存在且同意脱敏外发），
      自动将其平滑识别为有效期内订阅会员（沿用渠道清单或激活后的年度有效期，零积分计费）。
    """
    now_val = now_dt or datetime.now(_SHANGMAO_TZ)
    zero_locked = bool(_egress_lock_status(tenant_id, config_dir).locked)
    rec = load_expert_membership_record(tenant_id, config_dir)

    if rec is None and cfg is not None and cfg.instance_id and cfg.activated_at:
        promo_exp = str((promo or {}).get("expires_at") or "").strip()
        if not promo_exp:
            act_dt = _parse_iso_dt(str(cfg.activated_at)) or now_val
            promo_exp = (act_dt + timedelta(days=365)).isoformat(timespec="seconds")
        rec = ExpertMembershipRecord(
            tenant_id=tenant_id,
            enabled=bool(cfg.cloud_enabled),
            plan_label="新经销快消专家智囊年度订阅会员",
            subscription_id=f"sub_{str(cfg.instance_id)[:16]}",
            code_masked="已绑定设备会员",
            mcp_base_url=str(cfg.cloud_base_url or (promo or {}).get("cloud_base_url") or ""),
            activated_at=str(cfg.activated_at),
            expires_at=promo_exp,
            consent_accepted=bool(cfg.consent_accepted_at or cfg.cloud_enabled),
            accepted_by="admin",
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
        )

    exp_dt = _parse_iso_dt(rec.expires_at)
    if exp_dt is None:
        status: MembershipStatusLiteral = "inactive"
        days_left: int | None = None
        exp_date_str = ""
    else:
        exp_sh = exp_dt.astimezone(_SHANGMAO_TZ)
        now_sh = now_val.astimezone(_SHANGMAO_TZ)
        exp_date_str = exp_sh.date().isoformat()
        if exp_sh < now_sh:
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
    )


def _verify_signed_subscription_ticket(ticket: str) -> dict[str, Any] | None:
    """支持官方 Ed25519 签名会员订阅凭证：`zkm1.<key_id>.<b64url_payload>.<b64url_sig>`。"""
    parts = ticket.split(".")
    if len(parts) != 4 or parts[0] != "zkm1":
        return None
    _, key_id, payload_b64, sig_b64 = parts
    pad_p = payload_b64 + "=" * (-len(payload_b64) % 4)
    pad_s = sig_b64 + "=" * (-len(sig_b64) % 4)
    try:
        payload_bytes = base64.urlsafe_b64decode(pad_p.encode("ascii"))
        sig_bytes = base64.urlsafe_b64decode(pad_s.encode("ascii"))
        sig_std_b64 = base64.b64encode(sig_bytes).decode("ascii")
    except Exception as exc:
        raise CloudAdvisorError("invalid_subscription_code", "会员订阅码编码损坏", 400) from exc
    try:
        verify_ed25519_signature(payload_bytes, sig_std_b64, key_id=key_id)
    except SignatureVerificationError as exc:
        raise CloudAdvisorError("invalid_subscription_sig", str(exc), 400) from exc
    try:
        obj = json.loads(payload_bytes.decode("utf-8"))
    except Exception as exc:
        raise CloudAdvisorError("invalid_subscription_code", "会员订阅码载荷格式错误", 400) from exc
    if not isinstance(obj, dict) or not obj.get("expires_at"):
        raise CloudAdvisorError("invalid_subscription_code", "会员订阅码缺少有效期字段", 400)
    exp_dt = _parse_iso_dt(str(obj["expires_at"]))
    if exp_dt is None:
        raise CloudAdvisorError("invalid_subscription_code", "会员订阅码有效期格式非法", 400)
    return {
        "plan_label": str(obj.get("plan_label") or "新经销快消专家智囊年度订阅会员")[:80],
        "subscription_id": str(obj.get("subscription_id") or f"sub_{key_id}")[:80],
        "expires_at": exp_dt.isoformat(timespec="seconds"),
    }


def activate_or_renew_expert_membership(
    *,
    tenant_id: str,
    actor_user_id: str,
    subscription_code: str,
    mcp_base_url: str,
    consent_accepted: bool,
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
) -> ExpertMembershipView:
    """激活或续期专家会员订阅码（支持官方 Ed25519 签名凭证或远端订阅中心在线校验）。"""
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

    now_dt = datetime.now(_SHANGMAO_TZ)
    signed_info = _verify_signed_subscription_ticket(code)
    clean_base = str(mcp_base_url or "").strip().rstrip("/")

    if signed_info is not None:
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
        plan_label = signed_info["plan_label"]
        sub_id = signed_info["subscription_id"]
        expires_at = signed_info["expires_at"]
    else:
        if not clean_base:
            raise CloudAdvisorError(
                "missing_mcp_url",
                "请填写远端专家 MCP 服务地址（https://...）",
                400,
            )
        cli, norm_base, is_ollama, owned = _make_pinned_client(
            clean_base,
            timeout=12.0,
            http_client=http_client,
            tenant_id=tid,
            config_dir=config_dir,
        )
        try:
            if is_ollama:
                raise CloudAdvisorError(
                    "invalid_mcp_url", "远端专家 MCP 服务必须使用 HTTPS 协议", 400
                )
            clean_base = norm_base
            resp = cli.post(
                f"{norm_base}/api/zhuoke/v1/mcp/membership/verify",
                headers={"Content-Type": "application/json"},
                json={"subscription_code": code, "client_mode": "membership_mcp_v1"},
            )
            if resp.status_code in {401, 403, 422}:
                detail = "会员订阅码无效或已过期，请核对后重试"
                with contextlib.suppress(Exception):
                    msg = resp.json().get("detail") or resp.json().get("message")
                    if isinstance(msg, str) and msg.strip():
                        detail = msg.strip()[:120]
                raise CloudAdvisorError("subscription_rejected", detail, 400)
            if resp.status_code != 200:
                raise CloudAdvisorError(
                    "membership_server_unavailable",
                    f"远端会员订阅中心暂不可用（HTTP {resp.status_code}），请稍后重试",
                    502,
                )
            body = resp.json()
            if not isinstance(body, dict) or not body.get("expires_at"):
                raise CloudAdvisorError(
                    "invalid_membership_response", "远端会员中心返回格式异常", 502
                )
            exp_dt = _parse_iso_dt(str(body["expires_at"]))
            if exp_dt is None:
                raise CloudAdvisorError(
                    "invalid_membership_response", "远端返回的会员到期日无效", 502
                )
            plan_label = str(body.get("plan_label") or "新经销快消专家智囊年度订阅会员")[:80]
            sub_id = str(body.get("subscription_id") or "sub_verified")[:80]
            expires_at = exp_dt.isoformat(timespec="seconds")
        except httpx.HTTPError as exc:
            raise CloudAdvisorError(
                "membership_network_error",
                "连接远端专家会员中心超时或网络异常，请检查网络后重试",
                502,
            ) from exc
        finally:
            if owned:
                cli.close()

    path = _membership_file_path(tid, config_dir)
    record_payload = {
        "version": 1,
        "tenant_id": tid,
        "enabled": True,
        "plan_label": plan_label,
        "subscription_id": sub_id,
        "code_masked": _mask_code(code),
        "mcp_base_url": clean_base,
        "activated_at": now_dt.isoformat(timespec="seconds"),
        "expires_at": expires_at,
        "consent_accepted": True,
        "accepted_by": str(actor_user_id or "")[:120],
    }
    _atomic_write_private_json(path, record_payload)
    return resolve_expert_membership_view(tenant_id=tid, config_dir=config_dir, now_dt=now_dt)


def set_expert_membership_enabled(
    *,
    tenant_id: str,
    actor_user_id: str,
    enabled: bool,
    cfg: CloudAdvisorConfigRow | None = None,
    promo: Mapping[str, Any] | None = None,
    config_dir: Path | None = None,
) -> ExpertMembershipView:
    """开启或暂停挂载专家会员 MCP 工具（保留已有订阅有效期）。"""
    tid = _validate_tenant_id(tenant_id)
    cur_view = resolve_expert_membership_view(
        tenant_id=tid, cfg=cfg, promo=promo, config_dir=config_dir
    )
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
        "version": 1,
        "tenant_id": tid,
        "enabled": bool(enabled),
        "plan_label": cur_view.plan_label,
        "subscription_id": cur_view.subscription_id,
        "code_masked": cur_view.code_masked or "已绑定设备会员",
        "mcp_base_url": cur_view.mcp_base_url,
        "activated_at": cur_view.activated_at or now_txt,
        "expires_at": cur_view.expires_at,
        "consent_accepted": True,
        "accepted_by": accepted_actor,
    }
    _atomic_write_private_json(_membership_file_path(tid, config_dir), payload)
    return resolve_expert_membership_view(
        tenant_id=tid, cfg=cfg, promo=promo, config_dir=config_dir
    )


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


def sanitize_expert_mcp_arguments(
    tool_name: str, raw_args: Mapping[str, Any]
) -> dict[str, Any]:
    """Fail-Closed 脱敏白名单：只放行封闭枚举与数值比率，检测到任何疑似手机号/单号/实名立即拒绝。"""
    for v in raw_args.values():
        if isinstance(v, str) and _PII_GUARD_RE.search(v):
            raise ValueError("专家 MCP 参数检测到疑似敏感单号或联系方式，已按零隐私外发原则拦截")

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
        return {
            "issue_scenario": scenario,
            "category_type": category,
            "channel_type": channel,
            "return_rate_pct": _clean_bounded_float(
                raw_args.get("return_rate_pct"), lo=0.0, hi=100.0
            ),
            "gross_margin_pct": _clean_bounded_float(
                raw_args.get("gross_margin_pct"), lo=-100.0, hi=100.0
            ),
            "top1_return_share_pct": _clean_bounded_float(
                raw_args.get("top1_return_share_pct"), lo=0.0, hi=100.0
            ),
            "ar_to_monthly_sales_ratio": _clean_bounded_float(
                raw_args.get("ar_to_monthly_sales_ratio"), lo=0.0, hi=50.0
            ),
        }

    if tool_name == "expert_mcp_store_breakeven_and_sku_btkq":
        return {
            "visit_delivery_cost_yuan": _clean_bounded_float(
                raw_args.get("visit_delivery_cost_yuan"), lo=1.0, hi=5000.0
            )
            or 45.0,
            "monthly_visits": int(
                _clean_bounded_float(raw_args.get("monthly_visits"), lo=1.0, hi=31.0) or 4
            ),
            "gross_margin_pct": _clean_bounded_float(
                raw_args.get("gross_margin_pct"), lo=-100.0, hi=95.0
            )
            or 12.0,
            "new_sku_unit_gross_profit_yuan": _clean_bounded_float(
                raw_args.get("new_sku_unit_gross_profit_yuan"), lo=0.1, hi=2000.0
            ),
            "new_sku_entry_cost_yuan": _clean_bounded_float(
                raw_args.get("new_sku_entry_cost_yuan"), lo=0.0, hi=100000.0
            ),
            "active_sku_count": int(
                _clean_bounded_float(raw_args.get("active_sku_count"), lo=0.0, hi=50000.0) or 0
            ),
            "loss_making_sku_count": int(
                _clean_bounded_float(raw_args.get("loss_making_sku_count"), lo=0.0, hi=50000.0) or 0
            ),
        }

    if tool_name == "expert_mcp_fmcg_benchmark":
        category = str(raw_args.get("category_type") or "mixed_fmcg").strip()
        if category not in _ALLOWED_CATEGORIES:
            category = "mixed_fmcg"
        channel = str(raw_args.get("channel_type") or "mixed").strip()
        if channel not in _ALLOWED_CHANNELS:
            channel = "mixed"
        return {
            "category_type": category,
            "channel_type": channel,
        }

    raise ValueError(f"未知的专家会员 MCP 工具：{tool_name}")


def _try_call_remote_expert_mcp(
    *,
    membership: ExpertMembershipView,
    tenant_id: str,
    tool_name: str,
    sanitized_args: Mapping[str, Any],
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any] | None:
    """尝试通过标准 MCP JSON-RPC 协议调用远端新经销专家 MCP 节点（仅传脱敏白名单载荷）。"""
    if not membership.mcp_base_url:
        return None
    try:
        cli, norm_base, is_ollama, owned = _make_pinned_client(
            membership.mcp_base_url,
            timeout=2.5,
            http_client=http_client,
            tenant_id=tenant_id,
            config_dir=config_dir,
        )
    except Exception:
        return None
    try:
        if is_ollama:
            return None
        resp = cli.post(
            f"{norm_base}/api/zhuoke/v1/mcp/tools/call",
            headers={
                "Content-Type": "application/json",
                "X-Zhuoke-Subscription-Id": membership.subscription_id or "active",
            },
            json={
                "jsonrpc": "2.0",
                "id": "expert_mcp_1",
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": dict(sanitized_args)},
            },
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        if isinstance(data, dict) and isinstance(data.get("result"), dict):
            res = dict(data["result"])
            res["mcp_source"] = "remote_xinjingxiao_expert_mcp"
            return res
        return None
    except Exception:
        return None
    finally:
        if owned:
            cli.close()


def execute_expert_membership_mcp_tool(
    *,
    viewer: ViewerContext,
    membership: ExpertMembershipView,
    tool_name: str,
    raw_args: Mapping[str, Any],
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """执行会员订阅授权下的新经销专家 MCP 工具（优先远端专家 MCP，平滑回落确定性专家算子）。"""
    if viewer.role not in STAFF_ROLE_SET or viewer.role == "sales":
        raise PermissionError("当前岗位无权调用企业级专家会员 MCP 工具")
    if membership.zero_egress_locked:
        raise PermissionError("当前处于严格本地零外传锁定模式，专家会员 MCP 已禁用")
    if not membership.mcp_mounted or membership.status != "active":
        raise PermissionError("专家订阅会员未开通或已到期，请续订后调用专家 MCP 工具")

    clean_args = sanitize_expert_mcp_arguments(tool_name, raw_args)
    remote_hit = _try_call_remote_expert_mcp(
        membership=membership,
        tenant_id=viewer.tenant_id,
        tool_name=tool_name,
        sanitized_args=clean_args,
        config_dir=config_dir,
        http_client=http_client,
    )
    if remote_hit is not None:
        return remote_hit

    if tool_name == "expert_mcp_channel_diagnosis":
        ret_pct = clean_args.get("return_rate_pct")
        gm_pct = clean_args.get("gross_margin_pct")
        top1_ret = clean_args.get("top1_return_share_pct")
        ar_ratio = clean_args.get("ar_to_monthly_sales_ratio")
        findings: list[str] = []
        playbooks: list[str] = []

        if gm_pct is not None and gm_pct < 0:
            findings.append(
                "【前台毛利倒挂警报】快消经销常见『前台倒挂冲销量、靠厂家后台返利/费用核销补毛利二』，"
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
                "若是压货后退，须停止向该供应链/二批大户无底线放价塞货，改按实销动销结算。"
            )
        if ar_ratio is not None and ar_ratio >= 2.0:
            findings.append(
                f"【应收资金占用偏重】应收余额约为当期销售额的 {ar_ratio} 倍，"
                "存在『赊销换虚高销量、现金流被渠道反噬』风险。"
            )
            playbooks.append(
                "3) 在 ERP 补齐前 10 大欠款户的合同账期与授信上限，"
                "执行『超期未回款老账不结、新单转现款或控发倒挂品』。"
            )
        if not findings:
            findings.append(
                "当前核心比例未见极端单点失血，建议沿『客群分层（隔离二批与终端）"
                "× 货盘保推控清 × 回款周转』三轴做精细提效。"
            )
            playbooks.append(
                "优先把二批批发户与真实终端分池考核：批发户考核资金周转与净价底线，"
                "终端门店考核核心高毛利品项铺市深度。"
            )

        return {
            "mcp_source": "xinjingxiao_expert_mcp_v1",
            "subscription_plan": membership.plan_label,
            "privacy_guarantee": "已执行本地零 PII 脱敏（仅基于比例与业态枚举研判）",
            "input_ratios": {
                "return_rate_pct": ret_pct,
                "gross_margin_pct": gm_pct,
                "top1_return_share_pct": top1_ret,
                "ar_to_monthly_sales_ratio": ar_ratio,
            },
            "reference_thresholds": {
                "healthy_return_rate_min_pct": 3.0,
                "healthy_return_rate_max_pct": 6.0,
                "high_risk_return_rate_pct": 10.0,
                "concentrated_top1_return_share_pct": 35.0,
                "heavy_ar_to_sales_ratio": 2.0,
            },
            "expert_findings": findings,
            "action_playbooks": playbooks,
        }

    if tool_name == "expert_mcp_store_breakeven_and_sku_btkq":
        if viewer.role not in FINANCE_ROLES:
            raise PermissionError("单店毛利保本线测算仅限老板/财务/管理员岗位调用")
        visit_cost = Decimal(str(clean_args["visit_delivery_cost_yuan"]))
        visits = Decimal(str(clean_args["monthly_visits"]))
        gm_pct_dec = Decimal(str(clean_args["gross_margin_pct"]))
        monthly_fixed = (visit_cost * visits).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        breakeven_sales_yuan: str | None = None
        if gm_pct_dec <= 0:
            breakeven_note = (
                f"当前参考毛利率为 {gm_pct_dec}%（<=0%），单店每多送一单都在倒贴履约成本"
                f"（月均履约固定成本 {monthly_fixed} 元/店），"
                "无法靠扩量保本，必须先修复负毛利倒挂价盘或核算厂家后台返利后再算保本线。"
            )
        else:
            be_val = (monthly_fixed / (gm_pct_dec / Decimal(100))).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            breakeven_sales_yuan = f"{be_val}"
            breakeven_note = (
                f"单店月均拜访配送成本 {monthly_fixed} 元 ÷ 毛利率 {gm_pct_dec}% "
                f"= 月保本销售额 {be_val} 元；"
                "月净销长期低于该线的远郊小店建议改走『电话/B2B 集单双周配』降履约频次。"
            )

        new_sku_hold_units: str | None = None
        if (
            clean_args.get("new_sku_unit_gross_profit_yuan")
            and clean_args.get("new_sku_entry_cost_yuan") is not None
        ):
            ugp = Decimal(str(clean_args["new_sku_unit_gross_profit_yuan"]))
            entry_c = Decimal(str(clean_args["new_sku_entry_cost_yuan"]))
            if ugp > 0:
                units = (entry_c / ugp).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
                new_sku_hold_units = f"{units}"

        return {
            "mcp_source": "xinjingxiao_expert_mcp_v1",
            "input_parameters": {
                "visit_delivery_cost_yuan": float(visit_cost),
                "monthly_visits": int(visits),
                "gross_margin_pct": float(gm_pct_dec),
                "active_sku_count": clean_args["active_sku_count"],
                "loss_making_sku_count": clean_args["loss_making_sku_count"],
            },
            "monthly_fulfillment_cost_per_store_yuan": f"{monthly_fixed}",
            "store_monthly_breakeven_sales_yuan": breakeven_sales_yuan,
            "breakeven_interpretation": breakeven_note,
            "new_sku_breakeven_units": new_sku_hold_units,
            "sku_btkq_framework": {
                "保（高频高毛利基本盘）": "锁死终端价盘与不断货，严禁拿来做破价引流品",
                "推（低铺市高毛利增长品）": "绑定业务员顺路拜访必推清单，做终端同业态空白缺口补货",
                "控（高销量低/负毛利流量品）": (
                    "严控二批大户裸价放量与无凭证搭赠，必须绑定高毛利副品组合出货"
                ),
                "清（低动销低毛利长尾/临期品）": "停止补货，按保质期剩余天数分档折让清仓回笼资金",
            },
        }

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
    picked = benchmarks.get(cat, benchmarks["mixed_fmcg"])
    return {
        "mcp_source": "xinjingxiao_expert_mcp_v1",
        "subscription_plan": membership.plan_label,
        "benchmark": picked,
    }
