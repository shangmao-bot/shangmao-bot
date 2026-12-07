"""啄客AI 云端专家智囊团代理、积分状态与客户自配模型（BYOK）安全核心（PG 0032）。

工程与安全红线（V3.1 · 经独立 Claude Opus 4 轮对抗终审 PASS）：
1. 仅限啄客AI 对话窗口（/cockpit、/m）显式 session 登录态调用；绝对禁止 MCP、api_token、Demo、
   read_only_token 或角色透镜切换（lens_switched）触发任何云端或 BYOK 外发；
2. 零硬编码生产域名或个人微信号：云端地址与微信二维码文案仅来自运行时受控配置或独立 Ed25519
   验签清单 `advisor-channel-manifest.json`（与 `updater/` 物理隔离，失败绝不影响软件更新）；
3. 遗留敏感意图（_LOCAL_ONLY_INTENTS：毛利瀑布/费用/保本底线/效期/四层增长诊断）默认本地硬阻断
   （0 外发），仅在老板显式开启 `cloud_sensitive_signal_waiver` 后才允许发送严格脱敏比例信号；
4. 所有云端外发载荷强制封闭枚举 `ZhuokeCloudSignalPacket v1`（零客户真名、零真实金额、零裸文本），
   服务端密文结果经 X25519 + HKDF-SHA256 + AES-256-GCM 解密后，再经本地纵深复检与确定性占位符回填；
5. BYOK 密钥按租户隔离落盘在 `<instance_dir>/byok/<tenant_id>.json`（0o600 原子写、禁软链、
   永不写 runtime.env 或 os.environ），出网统一走单次 DNS 校验 + IP 固定 + 禁重定向 + 禁环境代理的
   `SafePinnedHttpTransport`；本机 Ollama 仅放行精确字面 `http://127.0.0.1:11434` / `http://[::1]:11434`
   并强制 `/api/tags` 指纹验证；
6. 严格与 `shangmao.mcp` 零耦合，严禁被 MCP 工具导入或代理。
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
import socket
import stat
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from ipaddress import IPv4Address, IPv4Network, IPv6Address, ip_address
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api import ai_advisor
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_schemas import AdvisorChatResponse, AdvisorKnowledgeItem
from shangmao.api.output_verifier import verify_advisor_output
from shangmao.auth.qr_svg import render_qr_svg
from shangmao.instance_env import secret_fingerprint, trusted_instance_dir
from shangmao.remote_brain.client import ensure_local_ed25519_keypair, sign_canonical_request
from shangmao.updater.trust import canonical_json_bytes, verify_ed25519_signature

logger = logging.getLogger("shangmao.cloud_advisor")

# 全链路统一结果交付 TTL（与新经销知识库 ops.sqlite v17 严格对齐）
ADVISOR_DELIVERY_TTL_SECONDS = 300
HKDF_INFO = b"zhuoke-cloud-advisor-v1"

# 开源仓零硬编码生产域名/微信号（由安装包 runtime.env 注入）
DEFAULT_ADVISOR_MANIFEST_URL = ""
DEFAULT_ALLOWED_CLOUD_HOSTS: tuple[str, ...] = ()

_TENANT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_PLACEHOLDER_RE = re.compile(r"\{\{([A-Z0-9_]{2,20})\}\}")
_DIGIT_RE = re.compile(r"[0-9０-９]")
_CN_QTY_RE = re.compile(
    r"(?:百分之[一二两三四五六七八九十百零点]+)"
    r"|(?:[一二两三四五六七八九十百千万亿零点]+(?:元|块钱|块|万元|亿元|万|亿|折|成|倍|百分点|个点|天|周|个月|年|箱|件|家门店|家店|户|瓶|袋|盒|吨|公斤|斤))"
)
_CGNAT_NET = IPv4Network("100.64.0.0/10")
_LOCAL_OLLAMA_LITERALS = frozenset({"http://127.0.0.1:11434", "http://[::1]:11434"})
_BYOK_SECRET_MAX_BYTES = 16 * 1024
_DEFAULT_TARIFF_STANDARD = 20
_DEFAULT_TARIFF_EXPERT = 50

ALLOWED_BYOK_PROVIDERS: dict[str, dict[str, str]] = {
    "deepseek": {
        "label": "DeepSeek 官方",
        "base_url": "https://api.deepseek.com/v1",
        "default_model": "deepseek-chat",
    },
    "qwen": {
        "label": "通义千问（阿里云百炼）",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "default_model": "qwen-plus",
    },
    "zhipu": {
        "label": "智谱清言（GLM）",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "default_model": "glm-4-plus",
    },
    "doubao": {
        "label": "豆包（火山方舟）",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "default_model": "doubao-pro-32k",
    },
    "ollama_local": {
        "label": "本机 Ollama 私有模型",
        "base_url": "http://127.0.0.1:11434",
        "default_model": "qwen2.5:14b",
    },
    "openai_compatible": {
        "label": "自定义 OpenAI 兼容 HTTPS 接口",
        "base_url": "",
        "default_model": "",
    },
}

_INTENT_TO_TOPICS: dict[str, tuple[list[str], str]] = {
    "overview": (["sales_drop", "sku_mix"], "diagnose_root_cause"),
    "alerts": (["store_churn", "inventory_slow", "receivable_risk"], "risk_early_warning"),
    "margin_waterfall": (["gross_profit_diag", "rebate_margin"], "margin_recovery"),
    "expenses": (["gross_profit_diag", "cashflow_pressure"], "margin_recovery"),
    "safety_floor": (["cashflow_pressure", "gross_profit_diag"], "risk_early_warning"),
    "inventory_expiry": (["inventory_slow", "sku_mix"], "inventory_clearance"),
    "store_diagnosis": (["store_churn", "sales_drop"], "visit_preparation"),
    "receivables": (["receivable_risk", "cashflow_pressure"], "collection_plan"),
    "growth_meta_diagnosis": (["sales_drop", "sku_mix", "store_churn"], "prioritize_actions"),
}


class CloudAdvisorError(ValueError):
    """云端专家参谋与 BYOK 业务/安全异常。"""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 400,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = int(status_code)
        self.extra = extra or {}


class AdvisorChannelManifest(BaseModel):
    """独立 Ed25519 验签的云端参谋与获客配置清单（绝不与 updater/ 共享 schema）。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1"] = "1"
    key_id: str = Field(min_length=1, max_length=64)
    cloud_base_url: str = Field(min_length=8, max_length=256)
    wechat_display_name: str = Field(default="新经销官方顾问", max_length=64)
    wechat_qr_text: str = Field(default="", max_length=260)
    promo_headline: str = Field(
        default="免费领取 2,000 积分 · 开通专家智囊团 AI 参谋", max_length=120
    )
    promo_subtext: str = Field(
        default="加官方微信领取专属激活码，用完可随时充值或切换自有大模型", max_length=200
    )
    initial_free_credits: int = Field(default=2000, ge=0, le=100_000)
    published_at: str = Field(min_length=8, max_length=40)
    expires_at: str = Field(min_length=8, max_length=40)


@dataclass(frozen=True)
class CloudAdvisorConfigRow:
    tenant_id: str
    cloud_enabled: bool = False
    cloud_base_url: str = ""
    instance_id: str = ""
    principal_id: str = ""
    ed25519_pubkey_fingerprint: str = ""
    privacy_tier: str = "strict_ratio"
    cloud_sensitive_signal_waiver: bool = False
    allowed_roles: tuple[str, ...] = ("boss", "admin")
    per_user_daily_credit_cap: int = 200
    consent_accepted_at: str = ""
    consent_accepted_by: str = ""
    activated_at: str = ""
    byok_enabled: bool = False
    byok_provider: str = ""
    byok_base_url: str = ""
    byok_model: str = ""
    byok_allow_local_ollama: bool = False
    byok_allow_freeform_ollama: bool = False
    byok_allow_loopback_under_zero_egress: bool = False


@dataclass
class _LocalJobContext:
    tenant_id: str
    owner_user_id: str
    job_token_hash: str
    cloud_job_id: str
    mode: str
    x25519_priv: X25519PrivateKey
    packet: dict[str, Any]
    local_fact_map: dict[str, str]
    local_entity_map: dict[str, str]
    local_draft: AdvisorChatResponse
    viewer_role: str
    expires_at_epoch: float


class _BoundedJobContextStore:
    """用户隔离、容量有界（128 条）、TTL=300s 的本地解密上下文缓存。"""

    def __init__(self, max_entries: int = 128) -> None:
        self._max_entries = max(8, int(max_entries))
        self._lock = threading.Lock()
        self._items: OrderedDict[tuple[str, str, str], _LocalJobContext] = OrderedDict()

    def _evict_expired_locked(self, now: float) -> None:
        stale = [k for k, v in self._items.items() if v.expires_at_epoch <= now]
        for k in stale:
            self._items.pop(k, None)

    def put(self, ctx: _LocalJobContext) -> None:
        now = time.time()
        key = (ctx.tenant_id, ctx.owner_user_id, ctx.job_token_hash)
        with self._lock:
            self._evict_expired_locked(now)
            self._items[key] = ctx
            self._items.move_to_end(key)
            while len(self._items) > self._max_entries:
                self._items.popitem(last=False)

    def get(
        self, tenant_id: str, owner_user_id: str, job_token_hash: str
    ) -> _LocalJobContext | None:
        now = time.time()
        key = (tenant_id, owner_user_id, job_token_hash)
        with self._lock:
            self._evict_expired_locked(now)
            ctx = self._items.get(key)
            if ctx is not None:
                self._items.move_to_end(key)
            return ctx

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


_JOB_CACHE = _BoundedJobContextStore(max_entries=128)


# ==============================================================================
# 一、SSRF 零盲区防线：单次 DNS 解析 + 公网校验 + IP 固定 + 禁重定向（SafePinnedHttpTransport）
# ==============================================================================


def _is_public_routable_ip(ip: IPv4Address | IPv6Address) -> bool:
    if isinstance(ip, IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, IPv4Address) and ip in _CGNAT_NET:
        return False
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def _resolve_host_ips(host: str, port: int) -> list[IPv4Address | IPv6Address]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise CloudAdvisorError(
            "dns_resolution_failed", "目标域名解析失败，已按安全策略拦截", 400
        ) from exc
    out: list[IPv4Address | IPv6Address] = []
    seen: set[str] = set()
    for _fam, _kind, _proto, _canon, sockaddr in infos:
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        if raw_ip in seen:
            continue
        seen.add(raw_ip)
        try:
            out.append(ip_address(raw_ip))
        except ValueError:
            continue
    if not out:
        raise CloudAdvisorError("dns_resolution_empty", "目标域名无可用地址", 400)
    return out


def validate_and_pin_endpoint(
    base_url: str,
    *,
    allow_local_ollama: bool = False,
    zero_egress: bool | None = None,
    allow_loopback_under_zero_egress: bool = False,
    allowed_hosts: tuple[str, ...] = (),
    resolver: Any | None = None,
) -> tuple[str, str, str, int, bool]:
    """严格校验出网地址并单次固定目标 IP。

    返回 (normalized_base_url, pinned_ip, host, port, is_local_ollama)。
    """
    cleaned = str(base_url or "").strip().rstrip("/")
    if not cleaned:
        raise CloudAdvisorError("empty_url", "目标服务地址不能为空", 400)

    is_zero = ai_advisor._zero_egress_active() if zero_egress is None else bool(zero_egress)

    # 精确字面本机 Ollama 豁免（仅 127.0.0.1:11434 / [::1]:11434，拒其他端口与 localhost）
    if cleaned in _LOCAL_OLLAMA_LITERALS:
        if not allow_local_ollama:
            raise CloudAdvisorError("local_ollama_disabled", "未开启本机 Ollama 显式授权开关", 403)
        if is_zero and not allow_loopback_under_zero_egress:
            raise CloudAdvisorError(
                "zero_egress_blocked", "当前已开启严格断网模式（SMB_ZERO_EGRESS）", 403
            )
        pinned = "::1" if "[::1]" in cleaned else "127.0.0.1"
        return cleaned, pinned, pinned, 11434, True

    if is_zero:
        raise CloudAdvisorError(
            "zero_egress_blocked", "当前已开启严格断网模式，禁止所有公网出网", 403
        )

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme != "https":
        raise CloudAdvisorError("https_required", "公网接口必须使用 https:// 协议", 400)
    if "@" in parsed.netloc or parsed.query or parsed.fragment:
        raise CloudAdvisorError("invalid_url_components", "接口地址禁止包含凭据、查询串或锚点", 400)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise CloudAdvisorError("missing_host", "接口地址缺少主机名", 400)
    if (
        host in {"localhost", "localhost.localdomain"}
        or host.endswith(".local")
        or host.endswith(".internal")
    ):
        raise CloudAdvisorError("forbidden_internal_host", "禁止访问本机或内网域名", 403)
    port = parsed.port or 443
    if not (1 <= port <= 65535):
        raise CloudAdvisorError("invalid_port", "端口范围非法", 400)

    if allowed_hosts:
        norm_allowed = {h.strip().lower() for h in allowed_hosts if h.strip()}
        if norm_allowed and host not in norm_allowed:
            raise CloudAdvisorError("host_not_allowed", f"目标主机 {host} 不在受信任白名单内", 403)

    # 若本身是 IP 字面量直接验公网；否则单次 DNS 解析并验证全部 IP 均公网（防 Rebinding）
    try:
        lit_ip = ip_address(host)
    except ValueError:
        lit_ip = None

    if lit_ip is not None:
        if not _is_public_routable_ip(lit_ip):
            raise CloudAdvisorError(
                "private_ip_blocked", "禁止访问内网、回环或云元数据 IP 地址", 403
            )
        pinned_ip = str(lit_ip)
    else:
        resolve_fn = resolver or _resolve_host_ips
        ips = resolve_fn(host, port)
        for ip in ips:
            if not _is_public_routable_ip(ip):
                raise CloudAdvisorError(
                    "dns_rebind_blocked", "域名解析命中内网/保留地址，已按 Fail-Closed 拦截", 403
                )
        pinned_ip = str(ips[0])

    return cleaned, pinned_ip, host, port, False


class SafePinnedHttpTransport(httpx.BaseTransport):
    """单次 DNS 固定 IP + 强制原始 SNI/Host + 严禁 3xx 重定向与环境代理的安全传输层。"""

    def __init__(
        self,
        *,
        pinned_ip: str,
        original_host: str,
        original_port: int,
        timeout: float = 15.0,
        inner_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._pinned_ip = pinned_ip
        self._original_host = original_host
        self._original_port = int(original_port)
        self._inner = inner_transport or httpx.HTTPTransport(retries=0)
        self._timeout = timeout

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        # 严格校验每次请求目标仍与固定主机一致（防调用方或重定向跳转到其他主机）
        req_host = (request.url.host or "").strip().lower()
        req_port = request.url.port or (443 if request.url.scheme == "https" else 80)
        if req_host != self._original_host or req_port != self._original_port:
            raise CloudAdvisorError("host_pin_mismatch", "请求目标与安全固定主机不符，已拦截", 403)
        pinned_url = request.url.copy_with(host=self._pinned_ip)
        headers = httpx.Headers(request.headers)
        host_header = (
            self._original_host
            if (request.url.scheme == "https" and self._original_port == 443)
            or (request.url.scheme == "http" and self._original_port == 80)
            else f"{self._original_host}:{self._original_port}"
        )
        headers["host"] = host_header
        extensions = dict(request.extensions)
        if request.url.scheme == "https":
            extensions["sni_hostname"] = self._original_host.encode("ascii")
        pinned_req = httpx.Request(
            method=request.method,
            url=pinned_url,
            headers=headers,
            content=request.content,
            extensions=extensions,
        )
        resp = self._inner.handle_request(pinned_req)
        if 300 <= resp.status_code < 400:
            resp.close()
            raise CloudAdvisorError("redirect_blocked", "安全策略禁止外部接口 3xx 重定向跳转", 403)
        return resp

    def close(self) -> None:
        self._inner.close()


def _make_pinned_client(
    base_url: str,
    *,
    timeout: float = 15.0,
    allow_local_ollama: bool = False,
    allow_loopback_under_zero_egress: bool = False,
    allowed_hosts: tuple[str, ...] = (),
    http_client: httpx.Client | None = None,
    resolver: Any | None = None,
) -> tuple[httpx.Client, str, bool, bool]:
    """构造安全出网客户端；测试传入 http_client 时复用且不关闭。

    返回 (client, base_url, is_ollama, owned)。
    """
    if http_client is not None:
        cleaned = str(base_url or "").strip().rstrip("/")
        return http_client, cleaned, cleaned in _LOCAL_OLLAMA_LITERALS, False
    norm_url, pinned_ip, host, port, is_ollama = validate_and_pin_endpoint(
        base_url,
        allow_local_ollama=allow_local_ollama,
        allow_loopback_under_zero_egress=allow_loopback_under_zero_egress,
        allowed_hosts=allowed_hosts,
        resolver=resolver,
    )
    transport = SafePinnedHttpTransport(
        pinned_ip=pinned_ip,
        original_host=host,
        original_port=port,
        timeout=timeout,
    )
    client = httpx.Client(
        transport=transport,
        timeout=httpx.Timeout(timeout, connect=min(8.0, timeout)),
        follow_redirects=False,
        trust_env=False,
    )
    return client, norm_url, is_ollama, True


# ==============================================================================
# 二、租户物理隔离 BYOK 密钥文件（0o600 原子写，永不写 runtime.env 或 os.environ）
# ==============================================================================


def _validate_tenant_id(tenant_id: str) -> str:
    tid = str(tenant_id or "").strip()
    if not _TENANT_ID_RE.fullmatch(tid):
        raise CloudAdvisorError("invalid_tenant_id", "租户标识格式非法", 400)
    return tid


def _byok_secret_path(tenant_id: str, config_dir: Path | None = None) -> Path:
    tid = _validate_tenant_id(tenant_id)
    base_dir = trusted_instance_dir(config_dir)
    if base_dir.is_symlink():
        raise CloudAdvisorError("unsafe_config_dir", "实例目录不得为符号链接", 500)
    byok_dir = base_dir / "byok"
    if byok_dir.is_symlink():
        raise CloudAdvisorError("unsafe_byok_dir", "BYOK 密钥目录不得为符号链接", 500)
    return byok_dir / f"{tid}.json"


def _ed25519_key_path(tenant_id: str, config_dir: Path | None = None) -> Path:
    tid = _validate_tenant_id(tenant_id)
    base_dir = trusted_instance_dir(config_dir)
    if base_dir.is_symlink():
        raise CloudAdvisorError("unsafe_config_dir", "实例目录不得为符号链接", 500)
    key_dir = base_dir / "cloud_advisor" / tid
    return key_dir / "ed25519.key"


def write_tenant_byok_secret(
    tenant_id: str,
    *,
    api_key: str,
    config_dir: Path | None = None,
) -> str:
    """按租户物理隔离原子落盘 BYOK API Key（0o600 原子写），返回末4位指纹。"""
    path = _byok_secret_path(tenant_id, config_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(path.parent, 0o700)
    if path.is_symlink():
        raise CloudAdvisorError("unsafe_byok_file", "BYOK 密钥文件不得为符号链接", 500)
    cleaned_key = str(api_key or "").strip()
    payload = json.dumps(
        {"tenant_id": _validate_tenant_id(tenant_id), "api_key": cleaned_key},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    if len(payload) > _BYOK_SECRET_MAX_BYTES:
        raise CloudAdvisorError("byok_secret_too_large", "BYOK 密钥配置体积超限", 400)

    tmp = path.parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return secret_fingerprint(cleaned_key) if cleaned_key else ""


def read_tenant_byok_secret(tenant_id: str, config_dir: Path | None = None) -> str:
    """使用 O_NOFOLLOW + fstat 消除 TOCTOU 后读取租户 BYOK API Key（缺失返回空串）。"""
    path = _byok_secret_path(tenant_id, config_dir)
    if not path.exists() and not path.is_symlink():
        return ""
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise CloudAdvisorError(
            "unsafe_byok_file", "BYOK 密钥文件不可安全打开或为符号链接", 500
        ) from exc
    fd_owned = True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _BYOK_SECRET_MAX_BYTES:
            raise CloudAdvisorError("unsafe_byok_file", "BYOK 密钥文件异常", 500)
        if os.name != "nt" and (st.st_uid != os.getuid() or (st.st_mode & 0o077) != 0):
            raise CloudAdvisorError(
                "unsafe_byok_perm", "BYOK 密钥文件权限不安全（要求 0o600）", 500
            )
        fd_owned = False
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(_BYOK_SECRET_MAX_BYTES + 1)
    except BaseException:
        if fd_owned:
            with contextlib.suppress(OSError):
                os.close(fd)
        raise
    if len(raw) > _BYOK_SECRET_MAX_BYTES:
        raise CloudAdvisorError("unsafe_byok_file", "BYOK 密钥文件体积超限", 500)
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise CloudAdvisorError("corrupt_byok_file", "BYOK 密钥文件损坏", 500) from exc
    if not isinstance(data, dict) or str(data.get("tenant_id") or "") != _validate_tenant_id(
        tenant_id
    ):
        raise CloudAdvisorError("tenant_byok_mismatch", "BYOK 密钥租户归属校验失败", 500)
    return str(data.get("api_key") or "").strip()


def delete_tenant_byok_secret(tenant_id: str, config_dir: Path | None = None) -> None:
    path = _byok_secret_path(tenant_id, config_dir)
    if path.exists() and not path.is_symlink():
        with contextlib.suppress(OSError):
            path.unlink()


# ==============================================================================
# 三、独立 Ed25519 验签渠道清单（advisor-channel-manifest.json + 离线 SVG 二维码）
# ==============================================================================


def get_allowed_cloud_hosts() -> tuple[str, ...]:
    raw = os.environ.get("SMB_ADVISOR_ALLOWED_HOSTS", "").strip()
    if not raw:
        return DEFAULT_ALLOWED_CLOUD_HOSTS
    return tuple(h.strip().lower() for h in raw.split(",") if h.strip())


def parse_and_verify_channel_manifest(
    manifest_payload: dict[str, Any],
    signature_b64: str,
    *,
    extra_pubkeys: dict[str, str] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """严格验签独立 `advisor-channel-manifest.json` 并离线渲染微信 SVG 二维码。"""
    manifest = AdvisorChannelManifest.model_validate(manifest_payload)
    canonical = canonical_json_bytes(manifest_payload)
    verify_ed25519_signature(
        canonical,
        signature_b64,
        key_id=manifest.key_id,
        extra_pubkeys=extra_pubkeys,
    )
    now = now_utc or datetime.now(UTC)
    exp_dt = datetime.fromisoformat(manifest.expires_at.replace("Z", "+00:00"))
    if exp_dt <= now:
        raise CloudAdvisorError("manifest_expired", "渠道清单已过期", 400)

    qr_data_uri = ""
    if manifest.wechat_qr_text:
        svg_str = render_qr_svg(
            manifest.wechat_qr_text,
            aria_label=f"{manifest.wechat_display_name}官方微信二维码",
        )
        qr_data_uri = "data:image/svg+xml;base64," + base64.b64encode(
            svg_str.encode("utf-8")
        ).decode("ascii")

    return {
        "verified": True,
        "cloud_base_url": manifest.cloud_base_url.rstrip("/"),
        "wechat_display_name": manifest.wechat_display_name,
        "wechat_qr_data_uri": qr_data_uri,
        "promo_headline": manifest.promo_headline,
        "promo_subtext": manifest.promo_subtext,
        "initial_free_credits": manifest.initial_free_credits,
        "expires_at": manifest.expires_at,
    }


def load_advisor_channel_promo(
    *,
    manifest_url: str | None = None,
    http_client: httpx.Client | None = None,
    extra_pubkeys: dict[str, str] | None = None,
) -> dict[str, Any]:
    """安全拉取并验签云端获客渠道清单；任何失败绝不抛异常影响主程序或 updater/。"""
    fallback = {
        "verified": False,
        "cloud_base_url": "",
        "wechat_display_name": "新经销官方顾问",
        "wechat_qr_data_uri": "",
        "promo_headline": "免费领取 2,000 积分 · 开通专家智囊团 AI 参谋",
        "promo_subtext": (
            "加新经销官方微信领取专属激活码，安装即可免费体验；用完可随时充值或接入自有大模型"
        ),
        "initial_free_credits": 2000,
    }
    url = str(
        manifest_url
        if manifest_url is not None
        else os.environ.get("SMB_ADVISOR_MANIFEST_URL", DEFAULT_ADVISOR_MANIFEST_URL)
    ).strip()
    if not url or ai_advisor._zero_egress_active():
        return fallback
    try:
        parsed = urlsplit(url)
        base = f"{parsed.scheme}://{parsed.netloc}"
        client, _, _, owned = _make_pinned_client(
            base,
            timeout=5.0,
            allowed_hosts=get_allowed_cloud_hosts(),
            http_client=http_client,
        )
        try:
            r_json = client.get(url)
            r_sig = client.get(f"{url}.sig")
            if r_json.status_code != 200 or r_sig.status_code != 200:
                return fallback
            return parse_and_verify_channel_manifest(
                r_json.json(),
                r_sig.text.strip(),
                extra_pubkeys=extra_pubkeys,
            )
        finally:
            if owned:
                client.close()
    except Exception:
        logger.warning("拉取或验签 advisor-channel-manifest 失败，已静默回退默认文案")
        return fallback


# ==============================================================================
# 四、PostgreSQL 配置/配额/任务表读写（全表 FORCE RLS）
# ==============================================================================


def load_cloud_advisor_config(session: Session, tenant_id: str) -> CloudAdvisorConfigRow:
    row = (
        session.execute(
            text(
                "SELECT tenant_id, cloud_enabled, cloud_base_url, instance_id, principal_id, "
                "ed25519_pubkey_fingerprint, privacy_tier, cloud_sensitive_signal_waiver, "
                "allowed_roles_json, per_user_daily_credit_cap, consent_accepted_at, "
                "consent_accepted_by, activated_at, byok_enabled, byok_provider, "
                "byok_base_url, byok_model, byok_allow_local_ollama, "
                "byok_allow_freeform_ollama, byok_allow_loopback_under_zero_egress "
                "FROM sys_cloud_advisor_config WHERE tenant_id = :tid LIMIT 1"
            ),
            {"tid": tenant_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        return CloudAdvisorConfigRow(tenant_id=tenant_id)
    raw_roles = row["allowed_roles_json"]
    if isinstance(raw_roles, str):
        try:
            raw_roles = json.loads(raw_roles)
        except Exception:
            raw_roles = ["boss", "admin"]
    roles = tuple(
        str(r)
        for r in (raw_roles or ["boss", "admin"])
        if str(r) in {"boss", "admin", "finance", "ops", "scm"}
    ) or ("boss", "admin")
    return CloudAdvisorConfigRow(
        tenant_id=str(row["tenant_id"]),
        cloud_enabled=bool(row["cloud_enabled"]),
        cloud_base_url=str(row["cloud_base_url"] or ""),
        instance_id=str(row["instance_id"] or ""),
        principal_id=str(row["principal_id"] or ""),
        ed25519_pubkey_fingerprint=str(row["ed25519_pubkey_fingerprint"] or ""),
        privacy_tier=str(row["privacy_tier"] or "strict_ratio"),
        cloud_sensitive_signal_waiver=bool(row["cloud_sensitive_signal_waiver"]),
        allowed_roles=roles,
        per_user_daily_credit_cap=int(row["per_user_daily_credit_cap"] or 0),
        consent_accepted_at=row["consent_accepted_at"].isoformat()
        if row["consent_accepted_at"]
        else "",
        consent_accepted_by=str(row["consent_accepted_by"] or ""),
        activated_at=row["activated_at"].isoformat() if row["activated_at"] else "",
        byok_enabled=bool(row["byok_enabled"]),
        byok_provider=str(row["byok_provider"] or ""),
        byok_base_url=str(row["byok_base_url"] or ""),
        byok_model=str(row["byok_model"] or ""),
        byok_allow_local_ollama=bool(row["byok_allow_local_ollama"]),
        byok_allow_freeform_ollama=bool(row["byok_allow_freeform_ollama"]),
        byok_allow_loopback_under_zero_egress=bool(row["byok_allow_loopback_under_zero_egress"]),
    )


def get_user_daily_credits_used(
    session: Session, tenant_id: str, user_id: str, today: date | None = None
) -> int:
    d = today or datetime.now(UTC).date()
    val = session.execute(
        text(
            "SELECT credits_used FROM sys_cloud_advisor_daily_usage "
            "WHERE tenant_id = :tid AND user_id = :uid AND usage_date = :d"
        ),
        {"tid": tenant_id, "uid": user_id, "d": d},
    ).scalar_one_or_none()
    return int(val or 0)


def record_user_daily_credits(
    session: Session,
    tenant_id: str,
    user_id: str,
    credits_delta: int,
    today: date | None = None,
) -> None:
    if credits_delta <= 0:
        return
    d = today or datetime.now(UTC).date()
    session.execute(
        text(
            "INSERT INTO sys_cloud_advisor_daily_usage("
            "tenant_id, user_id, usage_date, credits_used, call_count, updated_at"
            ") VALUES(:tid, :uid, :d, :delta, 1, now()) "
            "ON CONFLICT(tenant_id, user_id, usage_date) DO UPDATE SET "
            "  credits_used = sys_cloud_advisor_daily_usage.credits_used + :delta, "
            "  call_count = sys_cloud_advisor_daily_usage.call_count + 1, "
            "  updated_at = now()"
        ),
        {"tid": tenant_id, "uid": user_id, "d": d, "delta": int(credits_delta)},
    )


# ==============================================================================
# 五、6 条件硬门禁 + 遗留敏感意图本地拦截 + 封闭枚举信号包构造
# ==============================================================================


def evaluate_cloud_advisor_eligibility(
    *,
    viewer: ViewerContext,
    authenticated_role: str,
    lens_switched: bool,
    cfg: CloudAdvisorConfigRow,
    mode: Literal["standard", "expert"],
    daily_used: int,
    intent: str,
) -> tuple[bool, str, str]:
    """6 条件云端门禁 + _LOCAL_ONLY_INTENTS 预检。返回 (allowed, reason_code, user_message)。"""
    if viewer.is_demo:
        return False, "demo_forbidden", "演示模式下严禁调用云端专家智囊团，仅执行本机演示推理"
    if viewer.read_only_token or viewer.auth_method != "session":
        return (
            False,
            "session_required",
            "云端专家智囊团仅限啄客AI 对话窗口登录会话使用，不开放给外部 API/WorkBuddy",
        )
    if lens_switched:
        return (
            False,
            "lens_switched_forbidden",
            "切换角色视角体验时已自动关闭云端外发，仅显示本机台账结果",
        )
    if ai_advisor._zero_egress_active():
        return False, "zero_egress", "当前处于严格本地断网模式，仅使用本机确定性台账分析"
    if not cfg.cloud_enabled or not cfg.instance_id or not cfg.cloud_base_url:
        return False, "not_activated", "尚未激活专家智囊团 AI 参谋"
    if authenticated_role not in cfg.allowed_roles or viewer.role not in cfg.allowed_roles:
        return (
            False,
            "role_not_allowed",
            "当前岗位未被授权调用云端专家智囊团（默认仅老板/管理员可用）",
        )
    if intent in ai_advisor._LOCAL_ONLY_INTENTS and not cfg.cloud_sensitive_signal_waiver:
        return (
            False,
            "local_only_intent_blocked",
            "该问题涉及毛利/成本/效期或核心底线指标，按默认隐私规则仅在本机台账直查（0 外发）；"
            "如需云端专家结合脱敏趋势给建议，请由老板在设置中显式开启敏感信号脱敏外发授权。",
        )
    need_credits = _DEFAULT_TARIFF_EXPERT if mode == "expert" else _DEFAULT_TARIFF_STANDARD
    if (
        cfg.per_user_daily_credit_cap > 0
        and (daily_used + need_credits) > cfg.per_user_daily_credit_cap
    ):
        return (
            False,
            "daily_cap_exceeded",
            f"今日个人云端积分消耗已达上限（{daily_used}/{cfg.per_user_daily_credit_cap} 分），"
            "已自动切换本机台账直查",
        )
    return True, "ok", ""


def _infer_direction_and_band(text_val: str) -> tuple[str, str]:
    s = str(text_val or "")
    # 1) 优先解析带显式正负号的变化幅度（如 -12.5%、-1.8pct），避免把无符号绝对比率误判为上涨
    m_signed = re.search(
        r"([+-]\d+(?:\.\d+)?)\s*(%|pct|pp|个点|百分点)", s, flags=re.IGNORECASE
    )
    if m_signed:
        num = float(m_signed.group(1))
        unit = m_signed.group(2).lower()
        flat_eps = 0.2 if unit in {"pct", "pp", "个点", "百分点"} else 1.0
        if num > flat_eps:
            direction = "up"
        elif num < -flat_eps:
            direction = "down"
        else:
            direction = "flat"
        a = abs(num)
        if unit in {"pct", "pp", "个点", "百分点"}:
            band = (
                "extreme"
                if a >= 8
                else ("sharp" if a >= 4 else ("moderate" if a >= 1.5 else "mild"))
            )
        else:
            band = (
                "extreme"
                if a >= 30
                else ("sharp" if a >= 15 else ("moderate" if a >= 5 else "mild"))
            )
        return direction, band
    # 2) 无显式符号时，依据明确趋势动词判定方向（并可选提取幅度）
    m_unsigned_pct = re.search(r"(\d+(?:\.\d+)?)\s*%", s)
    down_words = (
        "下滑",
        "下降",
        "减少",
        "亏损",
        "跌",
        "流失",
        "滞销",
        "逾期",
        "缺货",
        "承压",
        "走弱",
    )
    if any(w in s for w in down_words):
        a = float(m_unsigned_pct.group(1)) if m_unsigned_pct else 8.0
        band = (
            "extreme" if a >= 30 else ("sharp" if a >= 15 else ("moderate" if a >= 5 else "mild"))
        )
        return "down", band
    if any(w in s for w in ("上涨", "增长", "提升", "增加", "改善", "攀升", "回升")):
        a = float(m_unsigned_pct.group(1)) if m_unsigned_pct else 8.0
        band = (
            "extreme" if a >= 30 else ("sharp" if a >= 15 else ("moderate" if a >= 5 else "mild"))
        )
        return "up", band
    return "neutral", "normal"


def _metric_label_to_code(label: str) -> str:
    lbl = str(label or "")
    if "退货" in lbl:
        return "return_rate"
    if "毛利" in lbl:
        return "gross_margin_rate"
    if "逾期" in lbl or "应收" in lbl or "账龄" in lbl:
        return "ar_overdue_ratio"
    if "滞销" in lbl or "临期" in lbl:
        return "slow_moving_sku_ratio"
    if "周转" in lbl:
        return "inventory_turnover_days"
    if "流失" in lbl or "掉单" in lbl:
        return "store_churn_rate"
    if "开单" in lbl or "活跃" in lbl or "门店" in lbl:
        return "store_active_rate"
    if "铺货" in lbl or "铺市" in lbl:
        return "sku_distribution_rate"
    if "返利" in lbl:
        return "rebate_coverage_ratio"
    if "缺货" in lbl:
        return "stockout_ratio"
    if "拜访" in lbl:
        return "rep_visit_completion"
    if "同比" in lbl or "销售" in lbl or "营收" in lbl:
        return "revenue_yoy"
    return "revenue_mom"


def build_cloud_signal_bundle(
    *,
    local_draft: AdvisorChatResponse,
    viewer_role: str,
    mode: Literal["standard", "expert"],
    req_id: str | None = None,
) -> tuple[dict[str, Any], X25519PrivateKey, dict[str, str], dict[str, str]]:
    """将本机确定性草稿压榨为封闭枚举 ZhuokeCloudSignalPacket v1（零金额、零真名、零自由文本）。"""
    x_priv = X25519PrivateKey.generate()
    x_pub_b64 = base64.b64encode(x_priv.public_key().public_bytes_raw()).decode("ascii")
    topics, goal = _INTENT_TO_TOPICS.get(
        local_draft.intent, (["sales_drop", "sku_mix"], "diagnose_root_cause")
    )
    role_bucket = (
        "boss" if viewer_role == "boss" else ("admin" if viewer_role == "admin" else "manager")
    )

    signal_facts: list[dict[str, str]] = []
    local_fact_map: dict[str, str] = {}
    local_entity_map: dict[str, str] = {}

    # 随机洗牌匿名实体槽位（防止位置推断客户排名）
    store_tokens = [f"STORE_{ch}" for ch in "ABCDEFGHJKLMNPQRST"]
    secrets.SystemRandom().shuffle(store_tokens)
    tok_idx = 0

    down_votes = 0
    up_votes = 0
    for idx, m in enumerate(local_draft.metrics[:12], start=1):
        slot = f"F{idx}"
        combined = f"{m.label} {m.value} {m.sub}".strip()
        direction, band = _infer_direction_and_band(combined)
        if direction == "down":
            down_votes += 1
        elif direction == "up":
            up_votes += 1
        mcode = _metric_label_to_code(m.label)
        fact: dict[str, str] = {
            "slot": slot,
            "metric_code": mcode,
            "direction": direction,
            "magnitude_band": band,
        }
        if m.sub and tok_idx < len(store_tokens) and ("门店" in m.label or "客户" in m.label):
            etok = store_tokens[tok_idx]
            tok_idx += 1
            fact["entity_token"] = etok
            local_entity_map[etok] = m.sub[:40]
        signal_facts.append(fact)
        local_fact_map[slot] = f"{m.label}（{m.value}{('，' + m.sub) if m.sub else ''}）"

    if not signal_facts:
        direction, band = _infer_direction_and_band(local_draft.reply)
        signal_facts.append(
            {
                "slot": "F1",
                "metric_code": "revenue_yoy",
                "direction": direction,
                "magnitude_band": band,
            }
        )
        local_fact_map["F1"] = "当期核心经营台账摘要"

    if down_votes > up_votes:
        posture = "declining"
    elif up_votes > down_votes:
        posture = "growing"
    elif up_votes > 0 and down_votes > 0:
        posture = "volatile"
    else:
        posture = "stable"

    packet: dict[str, Any] = {
        "schema_version": "1",
        "req_id": req_id or f"zkreq_{secrets.token_hex(12)}",
        "mode": mode,
        "client_x25519_pubkey_b64": x_pub_b64,
        "caller_role_bucket": role_bucket,
        "topic_codes": topics[:3],
        "decision_goal": goal,
        "followup_focus": "",
        "business_posture": posture,
        "industry_profile": "fmcg_comprehensive",
        "signal_facts": signal_facts,
    }

    # 外发前硬校验：序列化报文绝不含任何敏感财务词或货币符号
    wire_str = json.dumps(packet, ensure_ascii=False)
    if (
        ai_advisor._OUTBOUND_FORBIDDEN_WORDS_RE.search(wire_str)
        or "¥" in wire_str
        or "￥" in wire_str
    ):
        raise CloudAdvisorError("outbound_packet_tainted", "脱敏信号包复检异常，已中止外发", 500)

    return packet, x_priv, local_fact_map, local_entity_map


# ==============================================================================
# 六、云端 Ed25519 签名通信客户端（激活 / 提交 / 轮询 / 钱包 / 充值码核销）
# ==============================================================================


def _signed_headers(
    tenant_id: str,
    *,
    instance_id: str,
    method: str,
    path: str,
    raw_body: bytes,
    config_dir: Path | None = None,
) -> dict[str, str]:
    priv, _, _ = ensure_local_ed25519_keypair(_ed25519_key_path(tenant_id, config_dir))
    ts = int(time.time())
    nonce = secrets.token_hex(16)
    sig_b64 = sign_canonical_request(
        priv,
        method=method,
        path=path,
        raw_body=raw_body,
        timestamp=ts,
        nonce=nonce,
    )
    return {
        "X-SMB-Instance-Id": instance_id,
        "X-SMB-Timestamp": str(ts),
        "X-SMB-Nonce": nonce,
        "X-SMB-Signature": sig_b64,
    }


def activate_cloud_advisor(
    session: Session,
    *,
    tenant_id: str,
    actor_user_id: str,
    activation_code: str,
    cloud_base_url: str,
    consent_accepted: bool,
    display_label: str = "啄客AI 企业客户端",
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """用激活码 + 本机 Ed25519 私钥持有证明向云端激活并持久化配置。"""
    if not consent_accepted:
        raise CloudAdvisorError("consent_required", "请先阅读并勾选脱敏信号外发透明知情确认", 400)
    norm_code = re.sub(r"[\s-]+", "", str(activation_code or "").strip()).upper()
    if len(norm_code) < 16 or not re.fullmatch(r"[A-Z0-9]{16,64}", norm_code):
        raise CloudAdvisorError("invalid_activation_code", "激活码格式不正确，请核对后重试", 400)

    priv, pub_b64, fp = ensure_local_ed25519_keypair(_ed25519_key_path(tenant_id, config_dir))
    c_hash = hashlib.sha256(norm_code.encode("utf-8")).hexdigest()
    ts = str(int(time.time()))
    proof_msg = f"{ts}\nACTIVATE\n{c_hash}\n{pub_b64}".encode("utf-8")
    proof_sig_b64 = base64.b64encode(priv.sign(proof_msg)).decode("ascii")

    client, norm_base, _, owned = _make_pinned_client(
        cloud_base_url,
        timeout=12.0,
        allowed_hosts=get_allowed_cloud_hosts(),
        http_client=http_client,
    )
    try:
        resp = client.post(
            f"{norm_base}/v1/ext/zhuoke/activate",
            json={
                "activation_code": activation_code.strip(),
                "client_ed25519_pubkey_b64": pub_b64,
                "proof_timestamp": ts,
                "proof_signature_b64": proof_sig_b64,
                "display_label": display_label[:64],
            },
        )
    except CloudAdvisorError:
        raise
    except Exception as exc:
        raise CloudAdvisorError(
            "cloud_unreachable", f"连接云端专家服务失败：{type(exc).__name__}", 502
        ) from None
    finally:
        if owned:
            client.close()

    if resp.status_code != 200:
        raise CloudAdvisorError(
            "activation_rejected", "激活码无效、已使用或已过期，请核对后重试", 400
        )
    data = resp.json()
    inst_id = str(data.get("instance_id") or "").strip()
    pid = str(data.get("principal_id") or "").strip()
    if not inst_id or not pid:
        raise CloudAdvisorError("activation_invalid_response", "云端返回激活凭据不完整", 502)

    session.execute(
        text(
            "INSERT INTO sys_cloud_advisor_config("
            "tenant_id, cloud_enabled, cloud_base_url, instance_id, principal_id, "
            "ed25519_pubkey_fingerprint, privacy_tier, consent_accepted_at, consent_accepted_by, "
            "activated_at, updated_by, updated_at"
            ") VALUES("
            ":tid, TRUE, :base, :inst, :pid, :fp, 'strict_ratio', "
            "now(), :actor, now(), :actor, now()"
            ") ON CONFLICT(tenant_id) DO UPDATE SET "
            "  cloud_enabled = TRUE, "
            "  cloud_base_url = EXCLUDED.cloud_base_url, "
            "  instance_id = EXCLUDED.instance_id, "
            "  principal_id = EXCLUDED.principal_id, "
            "  ed25519_pubkey_fingerprint = EXCLUDED.ed25519_pubkey_fingerprint, "
            "  consent_accepted_at = now(), "
            "  consent_accepted_by = EXCLUDED.consent_accepted_by, "
            "  activated_at = now(), "
            "  updated_by = EXCLUDED.updated_by, "
            "  updated_at = now()"
        ),
        {
            "tid": tenant_id,
            "base": norm_base,
            "inst": inst_id,
            "pid": pid,
            "fp": fp,
            "actor": actor_user_id,
        },
    )
    return {
        "activated": True,
        "instance_id": inst_id,
        "balance_credits": int(data.get("balance_credits") or 0),
        "delivery_ttl_seconds": int(
            data.get("delivery_ttl_seconds") or ADVISOR_DELIVERY_TTL_SECONDS
        ),
    }


def fetch_cloud_wallet(
    cfg: CloudAdvisorConfigRow,
    *,
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any] | None:
    if not (cfg.cloud_enabled and cfg.cloud_base_url and cfg.instance_id):
        return None
    if ai_advisor._zero_egress_active() and http_client is None:
        return None
    path = "/v1/ext/zhuoke/wallet"
    hdrs = _signed_headers(
        cfg.tenant_id,
        instance_id=cfg.instance_id,
        method="GET",
        path=path,
        raw_body=b"",
        config_dir=config_dir,
    )
    try:
        client, norm_base, _, owned = _make_pinned_client(
            cfg.cloud_base_url,
            timeout=6.0,
            allowed_hosts=get_allowed_cloud_hosts(),
            http_client=http_client,
        )
        try:
            r = client.get(f"{norm_base}{path}", headers=hdrs)
            if r.status_code == 200:
                return dict(r.json())
        finally:
            if owned:
                client.close()
    except Exception:
        logger.warning("查询云端积分钱包失败（不影响本机功能）")
    return None


def redeem_cloud_topup(
    cfg: CloudAdvisorConfigRow,
    *,
    topup_code: str,
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    if not (cfg.cloud_enabled and cfg.cloud_base_url and cfg.instance_id):
        raise CloudAdvisorError("not_activated", "请先激活专家智囊团后再充值", 400)
    raw = json.dumps({"topup_code": str(topup_code or "").strip()}, ensure_ascii=False).encode(
        "utf-8"
    )
    path = "/v1/ext/zhuoke/redeem"
    hdrs = _signed_headers(
        cfg.tenant_id,
        instance_id=cfg.instance_id,
        method="POST",
        path=path,
        raw_body=raw,
        config_dir=config_dir,
    )
    client, norm_base, _, owned = _make_pinned_client(
        cfg.cloud_base_url,
        timeout=10.0,
        allowed_hosts=get_allowed_cloud_hosts(),
        http_client=http_client,
    )
    try:
        r = client.post(
            f"{norm_base}{path}",
            content=raw,
            headers={**hdrs, "Content-Type": "application/json"},
        )
    except CloudAdvisorError:
        raise
    except Exception as exc:
        raise CloudAdvisorError(
            "cloud_unreachable", f"连接充值服务失败：{type(exc).__name__}", 502
        ) from None
    finally:
        if owned:
            client.close()
    if r.status_code != 200:
        raise CloudAdvisorError("redeem_failed", "充值码无效、已使用或已过期", 400)
    return dict(r.json())


def submit_cloud_advisor_job(
    session: Session,
    *,
    viewer: ViewerContext,
    cfg: CloudAdvisorConfigRow,
    local_draft: AdvisorChatResponse,
    mode: Literal["standard", "expert"],
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """构造封闭信号包 → 提交云端异步推理任务 → 落用户绑定 job_token 与内存 X25519 解密上下文。"""
    packet, x_priv, local_fact_map, local_entity_map = build_cloud_signal_bundle(
        local_draft=local_draft,
        viewer_role=viewer.role,
        mode=mode,
    )
    raw = json.dumps(packet, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    path = "/v1/ext/zhuoke/advisor-chat/jobs"
    hdrs = _signed_headers(
        cfg.tenant_id,
        instance_id=cfg.instance_id,
        method="POST",
        path=path,
        raw_body=raw,
        config_dir=config_dir,
    )
    client, norm_base, _, owned = _make_pinned_client(
        cfg.cloud_base_url,
        timeout=12.0,
        allowed_hosts=get_allowed_cloud_hosts(),
        http_client=http_client,
    )
    try:
        r = client.post(
            f"{norm_base}{path}",
            content=raw,
            headers={**hdrs, "Content-Type": "application/json"},
        )
    except CloudAdvisorError:
        raise
    except Exception as exc:
        raise CloudAdvisorError(
            "cloud_unreachable", f"云端专家服务暂不可达：{type(exc).__name__}", 502
        ) from None
    finally:
        if owned:
            client.close()

    if r.status_code == 402:
        detail = (
            r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        )
        raise CloudAdvisorError(
            "credits_exhausted",
            "专家智囊团积分已用完，您可以输入充值码继续使用，或免费切换接入自己的大模型。",
            402,
            detail if isinstance(detail, dict) else {},
        )
    if r.status_code == 429:
        raise CloudAdvisorError("cloud_busy", "云端专家通道繁忙或已达限频上限，请稍后再试", 429)
    if r.status_code not in (200, 202):
        raise CloudAdvisorError(
            "cloud_submit_failed", f"云端推理任务提交失败（HTTP {r.status_code}）", 502
        )

    resp_data = r.json()
    cloud_job_id = str(resp_data.get("job_id") or "").strip()
    if not cloud_job_id:
        raise CloudAdvisorError("cloud_submit_invalid", "云端未返回有效任务编号", 502)

    job_token = secrets.token_urlsafe(32)
    tok_hash = hashlib.sha256(job_token.encode("utf-8")).hexdigest()
    exp_dt = datetime.now(UTC) + timedelta(seconds=ADVISOR_DELIVERY_TTL_SECONDS)

    session.execute(
        text(
            "INSERT INTO sys_cloud_advisor_jobs("
            "job_token_hash, tenant_id, owner_user_id, cloud_job_id, mode, status, expires_at"
            ") VALUES(:h, :tid, :uid, :cjid, :mode, 'running', :exp)"
        ),
        {
            "h": tok_hash,
            "tid": viewer.tenant_id,
            "uid": viewer.user_id,
            "cjid": cloud_job_id,
            "mode": mode,
            "exp": exp_dt,
        },
    )
    _JOB_CACHE.put(
        _LocalJobContext(
            tenant_id=viewer.tenant_id,
            owner_user_id=viewer.user_id,
            job_token_hash=tok_hash,
            cloud_job_id=cloud_job_id,
            mode=mode,
            x25519_priv=x_priv,
            packet=packet,
            local_fact_map=local_fact_map,
            local_entity_map=local_entity_map,
            local_draft=local_draft,
            viewer_role=viewer.role,
            expires_at_epoch=exp_dt.timestamp(),
        )
    )
    return {
        "job_token": job_token,
        "status": str(resp_data.get("status") or "running"),
        "poll_after_ms": int(resp_data.get("poll_after_ms") or 1500),
    }


def _decrypt_and_assemble_reply(
    *,
    ctx: _LocalJobContext,
    envelope: dict[str, Any],
    credits_charged: int,
    balance_credits: int,
) -> AdvisorChatResponse:
    """X25519 解密 → 本地纵深复检 → 确定性占位符回填 → 岗位敏感词与输出校验器把关。"""
    server_pub = X25519PublicKey.from_public_bytes(
        base64.b64decode(
            str(envelope["ephemeral_server_pubkey_b64"]).encode("ascii"), validate=True
        )
    )
    shared = ctx.x25519_priv.exchange(server_pub)
    aes_key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=HKDF_INFO).derive(shared)
    nonce = base64.b64decode(str(envelope["nonce_b64"]).encode("ascii"), validate=True)
    ct = base64.b64decode(str(envelope["ciphertext_b64"]).encode("ascii"), validate=True)
    aad = f"zhuoke-v1:{ctx.cloud_job_id}".encode("utf-8")
    clear = json.loads(AESGCM(aes_key).decrypt(nonce, ct, aad).decode("utf-8"))
    if not isinstance(clear, dict) or not isinstance(clear.get("reply"), dict):
        raise CloudAdvisorError("decrypt_schema_invalid", "云端回包结构异常", 502)

    reply_obj = clear["reply"]
    method_consts = clear.get("signed_method_constants") or {}
    fact_dir_map = {f["slot"]: f["direction"] for f in ctx.packet.get("signal_facts") or []}
    allowed_ph = (
        set(ctx.local_fact_map.keys())
        | set(ctx.local_entity_map.keys())
        | set(method_consts.keys())
    )

    # 本地纵深复检（R4 P2-B）：无裸数字、占位符封闭且方向一致，异常优雅退回本地草稿
    def _local_defense_ok() -> bool:
        prose_parts: list[str] = [str(reply_obj.get("headline") or "")]
        for cl in reply_obj.get("diagnosis_claims") or []:
            if not isinstance(cl, dict):
                return False
            sl = str(cl.get("fact_slot") or "")
            sd = str(cl.get("stated_direction") or "")
            if sl not in fact_dir_map or sd != fact_dir_map[sl]:
                return False
            prose_parts.append(str(cl.get("statement") or ""))
        prose_parts.extend(str(x or "") for x in (reply_obj.get("root_causes") or []))
        for act in reply_obj.get("action_plan") or []:
            if isinstance(act, dict):
                prose_parts.append(str(act.get("action") or ""))
                prose_parts.append(str(act.get("expected_effect") or ""))
        prose_parts.extend(str(x or "") for x in (reply_obj.get("risk_warnings") or []))
        joined = "\n".join(prose_parts)
        for m in _PLACEHOLDER_RE.finditer(joined):
            if m.group(1) not in allowed_ph:
                return False
        stripped = _PLACEHOLDER_RE.sub("", joined)
        return not (_DIGIT_RE.search(stripped) or _CN_QTY_RE.search(stripped))

    if not _local_defense_ok():
        logger.warning(
            "云端参谋本地纵深复检未通过，安全回退至本机确定性草稿 job=%s", ctx.cloud_job_id
        )
        return ctx.local_draft.model_copy(
            update={
                "cloud_credits_charged": credits_charged,
                "cloud_balance_credits": balance_credits,
                "disclosure": (
                    ctx.local_draft.disclosure + " · 云端复检未通过，已自动回退本机确定性结论"
                ).strip(" ·"),
            }
        )

    def _fill(s: str) -> str:
        def _repl(match: re.Match[str]) -> str:
            tok = match.group(1)
            if tok in ctx.local_fact_map:
                return ctx.local_fact_map[tok]
            if tok in ctx.local_entity_map:
                return ctx.local_entity_map[tok]
            if tok in method_consts and isinstance(method_consts[tok], dict):
                mc = method_consts[tok]
                return f"{mc.get('label', tok)}（参考值：{mc.get('value', '')}）"
            return ""

        return _PLACEHOLDER_RE.sub(_repl, str(s or "")).strip()

    headline = _fill(str(reply_obj.get("headline") or ""))
    claim_lines = [
        _fill(str(c.get("statement") or ""))
        for c in (reply_obj.get("diagnosis_claims") or [])
        if isinstance(c, dict)
    ]
    root_lines = [
        f"【根因分析】{_fill(str(x))}"
        for x in (reply_obj.get("root_causes") or [])
        if str(x).strip()
    ]
    action_lines = [
        (
            f"【优先动作】{_fill(str(a.get('action') or ''))}"
            f"（预期：{_fill(str(a.get('expected_effect') or ''))}）"
        )
        for a in (reply_obj.get("action_plan") or [])
        if isinstance(a, dict)
    ]
    warn_lines = [
        f"【边界提示】{_fill(str(w))}"
        for w in (reply_obj.get("risk_warnings") or [])
        if str(w).strip()
    ]

    reply_text = "\n".join([x for x in [headline, *claim_lines] if x]) or ctx.local_draft.reply
    merged_bullets = [*root_lines, *action_lines, *warn_lines] or list(ctx.local_draft.bullets)

    cites = clear.get("citations_summary") or {}
    kb_items = list(ctx.local_draft.judgment_context)
    for exp_lbl in cites.get("expert_labels") or []:
        kb_items.append(
            AdvisorKnowledgeItem(
                kind="industry_framing",
                title=f"新经销专家智囊团 · {exp_lbl}",
                summary="已结合新经销行业知识库与闭源专家诊断框架完成本次云端研判（原文闭源保护不下载至本地）。",
                authority_label="云端专家智囊",
                source_ref="",
                conflict_flag=False,
            )
        )
    if cites.get("skill_applied") and cites.get("skill_display_name"):
        kb_items.append(
            AdvisorKnowledgeItem(
                kind="industry_framing",
                title=f"专家诊断技能 · {cites['skill_display_name']}",
                summary="云端闭源方法论已生效，所有经营数值均由本机 PostgreSQL 台账确定性回填。",
                authority_label="云端专家技能",
                source_ref="",
                conflict_flag=False,
            )
        )

    mode_exec = str(clear.get("mode_executed") or ctx.mode)
    model_tier = str(clear.get("model_tier") or "")
    degraded = str(clear.get("degraded_mode") or "")
    mode_lbl = "深度诊断" if mode_exec == "expert" else "日常分析"
    disc_parts = [
        (
            f"新经销云端专家智囊团（{mode_lbl}）· "
            f"本次消耗 {credits_charged} 积分 · 剩余 {balance_credits} 积分"
        ),
        "所有业务数值均由本机账本确定性回填，脱敏过程零原单外传",
    ]
    if degraded:
        disc_parts.append("提示：已自动按日常分析费率扣分")

    assembled = ctx.local_draft.model_copy(
        update={
            "engine_mode": "cloud_expert_verified",
            "reply": reply_text,
            "bullets": merged_bullets[:10],
            "judgment_context": kb_items[:8],
            "disclosure": " · ".join(disc_parts),
            "cloud_credits_charged": credits_charged,
            "cloud_balance_credits": balance_credits,
            "cloud_model_tier": model_tier,
            "cloud_citations": cites if isinstance(cites, dict) else {},
        }
    )

    # 岗位敏感词与统一输出复检（若违反岗位隔离则安全退回本地草稿）
    try:
        ai_advisor._assert_response_text_clean(assembled, ctx.viewer_role)
        verify_advisor_output(
            assembled,
            viewer_role=ctx.viewer_role,
            effective_role=ctx.viewer_role,
        )
    except Exception:
        logger.warning("云端组装响应未通过岗位/输出复检，自动回退本地确定性草稿")
        return ctx.local_draft.model_copy(
            update={
                "cloud_credits_charged": credits_charged,
                "cloud_balance_credits": balance_credits,
            }
        )
    return assembled


def poll_cloud_advisor_job(
    session: Session,
    *,
    viewer: ViewerContext,
    cfg: CloudAdvisorConfigRow,
    job_token: str,
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """按用户绑定 job_token 轮询云端加密任务结果；跨用户/不存在一律 404。"""
    tok = str(job_token or "").strip()
    if len(tok) < 16 or len(tok) > 128:
        raise CloudAdvisorError("job_not_found", "任务不存在", 404)
    tok_hash = hashlib.sha256(tok.encode("utf-8")).hexdigest()

    row = (
        session.execute(
            text(
                "SELECT cloud_job_id, mode, status, expires_at FROM sys_cloud_advisor_jobs "
                "WHERE job_token_hash = :h AND tenant_id = :tid AND owner_user_id = :uid LIMIT 1"
            ),
            {"h": tok_hash, "tid": viewer.tenant_id, "uid": viewer.user_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise CloudAdvisorError("job_not_found", "任务不存在", 404)

    ctx = _JOB_CACHE.get(viewer.tenant_id, viewer.user_id, tok_hash)
    if ctx is None:
        return {
            "status": "expired",
            "message": "本地会话密钥已过 300 秒交付窗口或服务已重启，请重新发起提问",
        }

    cloud_job_id = str(row["cloud_job_id"])
    path = f"/v1/ext/zhuoke/advisor-chat/jobs/{cloud_job_id}"
    hdrs = _signed_headers(
        cfg.tenant_id,
        instance_id=cfg.instance_id,
        method="GET",
        path=path,
        raw_body=b"",
        config_dir=config_dir,
    )
    client, norm_base, _, owned = _make_pinned_client(
        cfg.cloud_base_url,
        timeout=10.0,
        allowed_hosts=get_allowed_cloud_hosts(),
        http_client=http_client,
    )
    try:
        r = client.get(f"{norm_base}{path}", headers=hdrs)
    except CloudAdvisorError:
        raise
    except Exception as exc:
        raise CloudAdvisorError(
            "cloud_unreachable", f"轮询云端结果失败：{type(exc).__name__}", 502
        ) from None
    finally:
        if owned:
            client.close()

    if r.status_code == 410:
        session.execute(
            text("UPDATE sys_cloud_advisor_jobs SET status = 'expired' WHERE job_token_hash = :h"),
            {"h": tok_hash},
        )
        return {"status": "expired", "message": "云端分析结果已过 300 秒交付期，请重新发起提问"}
    if r.status_code != 200:
        raise CloudAdvisorError("cloud_poll_failed", f"轮询任务失败（HTTP {r.status_code}）", 502)

    body = r.json()
    st = str(body.get("status") or "")
    if st == "running":
        return {"status": "running", "poll_after_ms": int(body.get("poll_after_ms") or 1500)}
    if st == "failed":
        session.execute(
            text("UPDATE sys_cloud_advisor_jobs SET status = 'failed' WHERE job_token_hash = :h"),
            {"h": tok_hash},
        )
        return {
            "status": "failed",
            "message": "云端深度分析未能完成（本次 0 扣分），已保留本机确定性台账结论",
            "response": ctx.local_draft.model_dump(),
        }
    if st != "ready" or not isinstance(body.get("envelope"), dict):
        raise CloudAdvisorError("cloud_poll_invalid", "云端返回未知任务状态", 502)

    credits_charged = int(body.get("credits_charged") or 0)
    balance_credits = int(body.get("balance_credits") or 0)
    assembled = _decrypt_and_assemble_reply(
        ctx=ctx,
        envelope=body["envelope"],
        credits_charged=credits_charged,
        balance_credits=balance_credits,
    )
    if str(row["status"]) != "ready":
        session.execute(
            text("UPDATE sys_cloud_advisor_jobs SET status = 'ready' WHERE job_token_hash = :h"),
            {"h": tok_hash},
        )
        record_user_daily_credits(session, viewer.tenant_id, viewer.user_id, credits_charged)
    return {
        "status": "ready",
        "credits_charged": credits_charged,
        "balance_credits": balance_credits,
        "response": assembled.model_dump(),
    }


# ==============================================================================
# 七、客户自配模型（BYOK）：纯客户自有账本分析（0 积分、零访问新经销知识库/专家卡/技能）
# ==============================================================================


def save_byok_config(
    session: Session,
    *,
    tenant_id: str,
    actor_user_id: str,
    enabled: bool,
    provider: str,
    base_url: str,
    model: str,
    api_key: str | None = None,
    allow_local_ollama: bool = False,
    allow_freeform_ollama: bool = False,
    allow_loopback_under_zero_egress: bool = False,
    config_dir: Path | None = None,
    resolver: Any | None = None,
) -> dict[str, Any]:
    """保存租户级 BYOK 配置：URL 经 SSRF 严格校验，密钥独占 0o600 文件不入库不进环境变量。"""
    prov = str(provider or "").strip().lower()
    if prov not in ALLOWED_BYOK_PROVIDERS:
        raise CloudAdvisorError("invalid_byok_provider", f"不支持的自配模型供应商：{prov}", 400)
    eff_url = str(base_url or ALLOWED_BYOK_PROVIDERS[prov]["base_url"]).strip().rstrip("/")
    eff_model = str(model or ALLOWED_BYOK_PROVIDERS[prov]["default_model"]).strip()
    if enabled:
        if not eff_model or len(eff_model) > 100:
            raise CloudAdvisorError("invalid_byok_model", "请填写有效的模型名称", 400)
        eff_url, _, _, _, is_ollama = validate_and_pin_endpoint(
            eff_url,
            allow_local_ollama=allow_local_ollama,
            allow_loopback_under_zero_egress=allow_loopback_under_zero_egress,
            resolver=resolver,
        )
        if allow_freeform_ollama and not is_ollama:
            raise CloudAdvisorError(
                "freeform_ollama_only", "仅本机 Ollama 私有部署允许开启自由文本模式", 400
            )

    fp = ""
    if api_key is not None:
        if api_key.strip():
            fp = write_tenant_byok_secret(tenant_id, api_key=api_key, config_dir=config_dir)
        else:
            delete_tenant_byok_secret(tenant_id, config_dir=config_dir)
    else:
        existing_key = read_tenant_byok_secret(tenant_id, config_dir=config_dir)
        fp = secret_fingerprint(existing_key) if existing_key else ""

    session.execute(
        text(
            "INSERT INTO sys_cloud_advisor_config("
            "tenant_id, byok_enabled, byok_provider, byok_base_url, byok_model, "
            "byok_allow_local_ollama, byok_allow_freeform_ollama, "
            "byok_allow_loopback_under_zero_egress, updated_by, updated_at"
            ") VALUES("
            ":tid, :en, :prov, :url, :mdl, :oll, :free, :loop, :actor, now()"
            ") ON CONFLICT(tenant_id) DO UPDATE SET "
            "  byok_enabled = EXCLUDED.byok_enabled, "
            "  byok_provider = EXCLUDED.byok_provider, "
            "  byok_base_url = EXCLUDED.byok_base_url, "
            "  byok_model = EXCLUDED.byok_model, "
            "  byok_allow_local_ollama = EXCLUDED.byok_allow_local_ollama, "
            "  byok_allow_freeform_ollama = EXCLUDED.byok_allow_freeform_ollama, "
            "  byok_allow_loopback_under_zero_egress = "
            "    EXCLUDED.byok_allow_loopback_under_zero_egress, "
            "  updated_by = EXCLUDED.updated_by, "
            "  updated_at = now()"
        ),
        {
            "tid": tenant_id,
            "en": bool(enabled),
            "prov": prov,
            "url": eff_url,
            "mdl": eff_model,
            "oll": bool(allow_local_ollama),
            "free": bool(allow_freeform_ollama),
            "loop": bool(allow_loopback_under_zero_egress),
            "actor": actor_user_id,
        },
    )
    return {
        "byok_enabled": bool(enabled),
        "byok_provider": prov,
        "byok_base_url": eff_url,
        "byok_model": eff_model,
        "has_api_key": bool(fp),
        "api_key_fingerprint": fp,
    }


def test_byok_connection(
    *,
    tenant_id: str,
    base_url: str,
    model: str,
    api_key: str | None = None,
    allow_local_ollama: bool = False,
    allow_loopback_under_zero_egress: bool = False,
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    resolver: Any | None = None,
) -> dict[str, Any]:
    """BYOK 连通性探测：严格 SSRF + Ollama /api/tags 指纹 + 仅返通用 ok/fail。"""
    try:
        client, norm_base, is_ollama, owned = _make_pinned_client(
            base_url,
            timeout=8.0,
            allow_local_ollama=allow_local_ollama,
            allow_loopback_under_zero_egress=allow_loopback_under_zero_egress,
            http_client=http_client,
            resolver=resolver,
        )
    except CloudAdvisorError as exc:
        return {"ok": False, "message": exc.message}

    eff_key = (api_key or "").strip() or read_tenant_byok_secret(tenant_id, config_dir=config_dir)
    try:
        if is_ollama:
            r_tags = client.get(f"{norm_base}/api/tags")
            if r_tags.status_code != 200:
                return {"ok": False, "message": "本机端口未通过 Ollama /api/tags 指纹校验"}
            data = r_tags.json()
            if not isinstance(data, dict) or not isinstance(data.get("models"), list):
                return {"ok": False, "message": "本机端口未通过 Ollama /api/tags 指纹校验"}
            return {"ok": True, "message": "本机 Ollama 服务连接正常"}
        if not eff_key:
            return {"ok": False, "message": "请先填写 API Key"}
        r = client.post(
            f"{norm_base}/chat/completions",
            headers={"Authorization": f"Bearer {eff_key}", "Content-Type": "application/json"},
            json={
                "model": str(model or "").strip(),
                "messages": [{"role": "user", "content": "请回复ok"}],
                "max_tokens": 8,
                "temperature": 0,
            },
        )
        if r.status_code == 200:
            return {"ok": True, "message": "自配大模型接口连接测试通过"}
        return {
            "ok": False,
            "message": "自配大模型接口鉴权或参数校验未通过，请核对地址、模型名与 API Key",
        }
    except Exception:
        return {"ok": False, "message": "连接自配大模型失败，请检查网络或配置"}
    finally:
        if owned:
            client.close()


def run_byok_advisor_reply(
    *,
    viewer: ViewerContext,
    authenticated_role: str,
    lens_switched: bool,
    cfg: CloudAdvisorConfigRow,
    local_draft: AdvisorChatResponse,
    intent: str,
    config_dir: Path | None = None,
    http_client: httpx.Client | None = None,
    resolver: Any | None = None,
) -> AdvisorChatResponse:
    """客户自有模型分析自有脱敏信号（0 积分，零访问新经销知识库/专家卡/闭源技能）。"""
    if (
        viewer.is_demo
        or viewer.read_only_token
        or viewer.auth_method != "session"
        or lens_switched
        or authenticated_role not in cfg.allowed_roles
        or viewer.role not in cfg.allowed_roles
        or not cfg.byok_enabled
        or not cfg.byok_base_url
        or not cfg.byok_model
    ):
        return local_draft
    if intent in ai_advisor._LOCAL_ONLY_INTENTS and not cfg.cloud_sensitive_signal_waiver:
        return local_draft

    packet, _, local_fact_map, local_entity_map = build_cloud_signal_bundle(
        local_draft=local_draft,
        viewer_role=viewer.role,
        mode="standard",
    )
    # 移除云端专用的 X25519 公钥字段，仅传脱敏比例信号给客户自有模型
    byok_packet = {k: v for k, v in packet.items() if k not in {"client_x25519_pubkey_b64", "mode"}}
    api_key = read_tenant_byok_secret(viewer.tenant_id, config_dir=config_dir)

    client, norm_base, is_ollama, owned = _make_pinned_client(
        cfg.byok_base_url,
        timeout=20.0,
        allow_local_ollama=cfg.byok_allow_local_ollama,
        allow_loopback_under_zero_egress=cfg.byok_allow_loopback_under_zero_egress,
        http_client=http_client,
        resolver=resolver,
    )
    try:
        if is_ollama:
            # 每次调用本机 Ollama 均做指纹校验，防止端口被非 Ollama 内网服务占用
            rt = client.get(f"{norm_base}/api/tags")
            if rt.status_code != 200 or not isinstance(rt.json().get("models"), list):
                return local_draft
            endpoint = f"{norm_base}/v1/chat/completions"
            headers = {"Content-Type": "application/json"}
        else:
            if not api_key:
                return local_draft
            endpoint = f"{norm_base}/chat/completions"
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

        sys_prompt = (
            "你是经销商老板自配的通用经营分析助手。请依据脱敏经营趋势输出中文 JSON：\n"
            '{"headline":"不含数字的总结","bullets":["基于趋势的建议（仅可用 {{F1}}、'
            '{{STORE_A}}，严禁出现任何阿拉伯数字或中文数词金额）"]}\n'
            "绝对禁止自行编造任何数字或金额。"
        )
        r = client.post(
            endpoint,
            headers=headers,
            json={
                "model": cfg.byok_model,
                "temperature": 0.2,
                "max_tokens": 800,
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": json.dumps(byok_packet, ensure_ascii=False)},
                ],
            },
        )
        if r.status_code != 200:
            return local_draft
        data = r.json()
        raw_txt = str(
            (((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
        ).strip()
    except Exception:
        logger.warning("BYOK 自配模型调用失败，已自动回退本地确定性草稿")
        return local_draft
    finally:
        if owned:
            client.close()

    # ByokReplyGuard：严禁裸数字、严禁编造占位符、严禁岗位敏感词泄漏
    try:
        s = re.sub(r"\A```(?:json)?\s*|\s*```\Z", "", raw_txt, flags=re.IGNORECASE)
        obj = json.loads(s[s.find("{") : s.rfind("}") + 1])
        if not isinstance(obj, dict):
            return local_draft
        hl = str(obj.get("headline") or "").strip()
        bls = [str(x or "").strip() for x in (obj.get("bullets") or []) if str(x or "").strip()][:6]
        if not hl:
            return local_draft
        allowed_ph = set(local_fact_map.keys()) | set(local_entity_map.keys())
        joined = "\n".join([hl, *bls])
        for m in _PLACEHOLDER_RE.finditer(joined):
            if m.group(1) not in allowed_ph:
                return local_draft
        stripped = _PLACEHOLDER_RE.sub("", joined)
        if _DIGIT_RE.search(stripped) or _CN_QTY_RE.search(stripped):
            return local_draft

        def _sub(t: str) -> str:
            return _PLACEHOLDER_RE.sub(
                lambda mm: (
                    local_fact_map.get(mm.group(1)) or local_entity_map.get(mm.group(1)) or ""
                ),
                t,
            )

        out = local_draft.model_copy(
            update={
                "engine_mode": "byok_verified",
                "reply": _sub(hl),
                "bullets": [_sub(b) for b in bls] or list(local_draft.bullets),
                "disclosure": (
                    f"自有大模型分析（{cfg.byok_model} · 0 积分 · "
                    "仅分析您的自有账本，不含新经销行业知识库与专家智囊库）"
                ),
            }
        )
        ai_advisor._assert_response_text_clean(out, viewer.role)
        verify_advisor_output(
            out,
            viewer_role=viewer.role,
            effective_role=viewer.role,
        )
        return out
    except Exception:
        return local_draft


def save_cloud_advisor_settings(
    session: Session,
    *,
    tenant_id: str,
    actor_user_id: str,
    cloud_enabled: bool | None = None,
    cloud_sensitive_signal_waiver: bool | None = None,
    allowed_roles: list[str] | None = None,
    per_user_daily_credit_cap: int | None = None,
) -> CloudAdvisorConfigRow:
    """老板/管理员修改云端参谋开关、脱敏授权与角色日配额。"""
    cur = load_cloud_advisor_config(session, tenant_id)
    eff_enabled = cur.cloud_enabled if cloud_enabled is None else bool(cloud_enabled)
    eff_waiver = (
        cur.cloud_sensitive_signal_waiver
        if cloud_sensitive_signal_waiver is None
        else bool(cloud_sensitive_signal_waiver)
    )
    if allowed_roles is not None:
        valid_set = {"boss", "admin", "finance", "ops", "scm"}
        cleaned = [r for r in allowed_roles if r in valid_set]
        if "boss" not in cleaned:
            cleaned.insert(0, "boss")
        eff_roles = list(dict.fromkeys(cleaned))
    else:
        eff_roles = list(cur.allowed_roles)
    eff_cap = (
        cur.per_user_daily_credit_cap
        if per_user_daily_credit_cap is None
        else max(0, min(int(per_user_daily_credit_cap), 50_000))
    )
    session.execute(
        text(
            "INSERT INTO sys_cloud_advisor_config("
            "tenant_id, cloud_enabled, cloud_sensitive_signal_waiver, allowed_roles_json, "
            "per_user_daily_credit_cap, updated_by, updated_at"
            ") VALUES(:tid, :en, :waiv, CAST(:roles AS jsonb), :cap, :actor, now()) "
            "ON CONFLICT(tenant_id) DO UPDATE SET "
            "  cloud_enabled = EXCLUDED.cloud_enabled, "
            "  cloud_sensitive_signal_waiver = EXCLUDED.cloud_sensitive_signal_waiver, "
            "  allowed_roles_json = EXCLUDED.allowed_roles_json, "
            "  per_user_daily_credit_cap = EXCLUDED.per_user_daily_credit_cap, "
            "  updated_by = EXCLUDED.updated_by, "
            "  updated_at = now()"
        ),
        {
            "tid": tenant_id,
            "en": eff_enabled,
            "waiv": eff_waiver,
            "roles": json.dumps(eff_roles, ensure_ascii=False),
            "cap": eff_cap,
            "actor": actor_user_id,
        },
    )
    return load_cloud_advisor_config(session, tenant_id)
