"""IP + 用户名双维度登录防爆破限流与可信反代真实 IP 解析（V21-WO-04）。"""

from __future__ import annotations

import ipaddress
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from sqlalchemy import Engine, text

from shangmao.db.engine import app_engine
from shangmao.db.session import system_session

DEFAULT_MAX_LOGIN_FAILURES = 5
DEFAULT_MAX_IP_LOGIN_FAILURES = 30
DEFAULT_LOCKOUT_SECONDS = 15 * 60  # 15 分钟


@dataclass(frozen=True)
class RateLimitDecision:
    """登录限流判定结果。"""

    allowed: bool
    retry_after_seconds: int = 0
    reason: str = ""


def _parse_trusted_proxy_networks(
    *, allow_loopback_default: bool = False
) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    raw = (os.getenv("SMB_TRUSTED_PROXY_CIDRS") or "").strip()
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    if raw:
        for item in raw.split(","):
            token = item.strip()
            if not token:
                continue
            try:
                nets.append(ipaddress.ip_network(token, strict=False))
            except ValueError:
                continue
    elif allow_loopback_default:
        nets.extend(
            [
                ipaddress.ip_network("127.0.0.0/8"),
                ipaddress.ip_network("::1/128"),
            ]
        )
    return nets


def is_trusted_proxy_ip(peer_ip: str, *, allow_loopback_default: bool = False) -> bool:
    """判断直连对端 IP 是否属于可信反向代理网段。"""
    cleaned = (peer_ip or "").strip()
    if not cleaned:
        return False
    if (
        cleaned == "localhost"
        and allow_loopback_default
        and not os.getenv("SMB_TRUSTED_PROXY_CIDRS")
    ):
        return True
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    return any(addr in net for net in _parse_trusted_proxy_networks(
        allow_loopback_default=allow_loopback_default
    ))


def _normalize_ip_candidate(raw: str) -> str:
    candidate = (raw or "").strip()
    if not candidate:
        return ""
    if candidate.startswith("[") and "]" in candidate:
        candidate = candidate[1 : candidate.index("]")]
    elif candidate.count(":") == 1 and "." in candidate:
        candidate = candidate.split(":", 1)[0]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return ""


_TRUTHY_FLAGS: frozenset[str] = frozenset({"1", "true", "yes", "on"})


def _trusted_cloudflare_proxy_enabled() -> bool:
    return os.getenv("SMB_TRUSTED_CLOUDFLARE_PROXY", "").strip().lower() in _TRUTHY_FLAGS


def _trusted_real_ip_header_enabled() -> bool:
    return os.getenv("SMB_TRUSTED_REAL_IP_HEADER", "").strip().lower() in _TRUTHY_FLAGS


def resolve_client_ip_from_headers(
    raw_peer: str,
    *,
    cf_connecting_ip: str = "",
    x_forwarded_for: str = "",
    x_real_ip: str = "",
) -> str:
    """按严格可信代理策略解析真实客户端 IP（优先保留原始 TCP 对端用于可信校验）。"""
    peer = (raw_peer or "").strip()
    if peer and is_trusted_proxy_ip(peer, allow_loopback_default=False):
        if _trusted_cloudflare_proxy_enabled():
            cf_ip = _normalize_ip_candidate(cf_connecting_ip)
            if cf_ip:
                return cf_ip
        if x_forwarded_for:
            # 从右向左跳过可信反代链，取第一个不可信的客户端地址，防止左侧伪造头绕过
            parts = [_normalize_ip_candidate(p) for p in x_forwarded_for.split(",")]
            valid = [p for p in parts if p]
            for ip_str in reversed(valid):
                if not is_trusted_proxy_ip(ip_str, allow_loopback_default=False):
                    return ip_str
            if valid:
                return valid[0]
        if _trusted_real_ip_header_enabled():
            real_ip = _normalize_ip_candidate(x_real_ip)
            if real_ip:
                return real_ip
    return _normalize_ip_candidate(peer) or peer or "unknown"


def resolve_client_ip(request: Request) -> str:
    """解析真实客户端 IP：仅当原始直连对端属于 SMB_TRUSTED_PROXY_CIDRS 时才采信转发头。"""
    scope = getattr(request, "scope", None)
    scope_raw_peer = scope.get("smb_raw_peer") if isinstance(scope, dict) else None
    peer = (
        str(scope_raw_peer)
        if isinstance(scope_raw_peer, str) and scope_raw_peer
        else (request.client.host if request.client else "")
    )
    return resolve_client_ip_from_headers(
        peer,
        cf_connecting_ip=request.headers.get("CF-Connecting-IP", ""),
        x_forwarded_for=request.headers.get("X-Forwarded-For", ""),
        x_real_ip=request.headers.get("X-Real-IP", ""),
    )


class TrustedProxyMiddleware:
    """最外层 ASGI 可信代理中间件：保留原始 TCP 对端，按顺序处理 CF/XFF/X-Forwarded-Proto。

    替代 uvicorn 默认 ProxyHeadersMiddleware 对 scope['client'] 的抢先覆盖，确保
    SMB_TRUSTED_CLOUDFLARE_PROXY=1 场景下 resolve_client_ip 与限流器在真实生产链路上可达。
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") in ("http", "websocket"):
            client = scope.get("client")
            raw_peer = str(client[0]) if client and len(client) >= 1 and client[0] else ""
            if raw_peer:
                scope["smb_raw_peer"] = raw_peer
            if raw_peer and is_trusted_proxy_ip(raw_peer, allow_loopback_default=False):
                headers_raw = scope.get("headers") or ()
                hdr_map: dict[bytes, str] = {}
                for k, v in headers_raw:
                    lk = k.lower()
                    if lk in (
                        b"cf-connecting-ip",
                        b"x-forwarded-for",
                        b"x-real-ip",
                        b"x-forwarded-proto",
                    ):
                        val = v.decode("latin-1")
                        if lk in hdr_map:
                            hdr_map[lk] = f"{hdr_map[lk]}, {val}"
                        else:
                            hdr_map[lk] = val
                resolved_ip = resolve_client_ip_from_headers(
                    raw_peer,
                    cf_connecting_ip=hdr_map.get(b"cf-connecting-ip", ""),
                    x_forwarded_for=hdr_map.get(b"x-forwarded-for", ""),
                    x_real_ip=hdr_map.get(b"x-real-ip", ""),
                )
                if resolved_ip and resolved_ip != "unknown":
                    scope["client"] = (resolved_ip, 0)
                proto = hdr_map.get(b"x-forwarded-proto", "").split(",", 1)[0].strip().lower()
                if proto in ("http", "https"):
                    scope["scheme"] = (
                        "wss"
                        if scope.get("type") == "websocket" and proto == "https"
                        else (
                            "ws"
                            if scope.get("type") == "websocket"
                            else proto
                        )
                    )
        await self.app(scope, receive, send)


def resolve_rate_limit_settings() -> tuple[int, int]:
    """读取登录限流阈值与锁定时长（允许运维/测试覆盖，下限受控）。"""
    max_raw = (os.getenv("SMB_LOGIN_MAX_FAILURES") or "").strip()
    win_raw = (os.getenv("SMB_LOGIN_LOCKOUT_SECONDS") or "").strip()
    try:
        max_fail = max(2, min(50, int(max_raw))) if max_raw else DEFAULT_MAX_LOGIN_FAILURES
    except ValueError:
        max_fail = DEFAULT_MAX_LOGIN_FAILURES
    try:
        window_s = max(10, min(86400, int(win_raw))) if win_raw else DEFAULT_LOCKOUT_SECONDS
    except ValueError:
        window_s = DEFAULT_LOCKOUT_SECONDS
    return max_fail, window_s


def resolve_ip_max_failures() -> int:
    """读取单 IP 维度限流阈值（默认 30，避免同公司 NAT 下单人输错波及全员）。"""
    raw = (os.getenv("SMB_LOGIN_MAX_IP_FAILURES") or "").strip()
    if raw:
        try:
            return max(2, min(500, int(raw)))
        except ValueError:
            pass
    user_max, _ = resolve_rate_limit_settings()
    return max(DEFAULT_MAX_IP_LOGIN_FAILURES, user_max)


def _format_retry_wait(retry_seconds: int) -> str:
    sec = max(1, int(retry_seconds))
    if sec >= 60:
        return f"约 {(sec + 59) // 60} 分钟"
    return f"{sec} 秒"


class LoginRateLimiter:
    """进程内线程安全 + 可选数据库持久化的双维度（IP / 用户名）防爆破限流器。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ip_failures: dict[str, deque[float]] = {}
        self._user_failures: dict[str, deque[float]] = {}

    def reset(self) -> None:
        """清空内存限流状态（供测试隔离使用）。"""
        with self._lock:
            self._ip_failures.clear()
            self._user_failures.clear()

    @staticmethod
    def _prune(bucket: deque[float], cutoff: float) -> None:
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def check(
        self,
        *,
        client_ip: str,
        username: str,
        now: float | None = None,
        engine: Engine | None = None,
        check_db: bool = True,
    ) -> RateLimitDecision:
        max_fail, window_s = resolve_rate_limit_settings()
        max_ip_fail = resolve_ip_max_failures()
        ts = time.monotonic() if now is None else now
        cutoff = ts - window_s
        norm_ip = (client_ip or "").strip()
        norm_user = (username or "").strip().lower()

        db_ip_failures = 0
        db_user_failures = 0
        if check_db:
            eng = engine if engine is not None else app_engine()
            with system_session(engine=eng) as session:
                row = (
                    session.execute(
                        text(
                            "SELECT ip_failures, user_failures"
                            " FROM fn_auth_recent_failures(:ip, :uname, :win)"
                        ),
                        {"ip": norm_ip, "uname": norm_user, "win": window_s},
                    )
                    .mappings()
                    .first()
                )
            if row is not None:
                db_ip_failures = int(row["ip_failures"] or 0)
                db_user_failures = int(row["user_failures"] or 0)

        with self._lock:
            mem_ip_retry = 0
            mem_ip_cnt = 0
            if norm_ip:
                ip_q = self._ip_failures.get(norm_ip)
                if ip_q:
                    self._prune(ip_q, cutoff)
                    if check_db and db_ip_failures < max_ip_fail and len(ip_q) >= max_ip_fail:
                        self._ip_failures.pop(norm_ip, None)
                    else:
                        mem_ip_cnt = len(ip_q)
                        if mem_ip_cnt >= max_ip_fail:
                            mem_ip_retry = max(1, int(window_s - (ts - ip_q[0])))

            mem_user_retry = 0
            mem_user_cnt = 0
            if norm_user:
                user_q = self._user_failures.get(norm_user)
                if user_q:
                    self._prune(user_q, cutoff)
                    if check_db and db_user_failures < max_fail and len(user_q) >= max_fail:
                        self._user_failures.pop(norm_user, None)
                    else:
                        mem_user_cnt = len(user_q)
                        if mem_user_cnt >= max_fail:
                            mem_user_retry = max(1, int(window_s - (ts - user_q[0])))

        if mem_ip_cnt >= max_ip_fail or (check_db and db_ip_failures >= max_ip_fail):
            retry = mem_ip_retry if mem_ip_retry > 0 else window_s
            return RateLimitDecision(
                allowed=False,
                retry_after_seconds=retry,
                reason=(
                    f"当前网络登录失败次数过多，请{_format_retry_wait(retry)}后再试"
                    "（管理员可在终端运行 `smb users unlock` 立即解锁）"
                ),
            )
        if mem_user_cnt >= max_fail or (check_db and db_user_failures >= max_fail):
            retry = mem_user_retry if mem_user_retry > 0 else window_s
            return RateLimitDecision(
                allowed=False,
                retry_after_seconds=retry,
                reason=f"该账号连续登录失败次数过多，已临时锁定，请{_format_retry_wait(retry)}后再试",
            )

        return RateLimitDecision(allowed=True)

    def record_failure(
        self,
        *,
        client_ip: str,
        username: str,
        now: float | None = None,
    ) -> None:
        _, window_s = resolve_rate_limit_settings()
        ts = time.monotonic() if now is None else now
        cutoff = ts - window_s
        norm_ip = (client_ip or "").strip()
        norm_user = (username or "").strip().lower()
        with self._lock:
            if norm_ip:
                ip_q = self._ip_failures.setdefault(norm_ip, deque())
                self._prune(ip_q, cutoff)
                ip_q.append(ts)
            if norm_user:
                user_q = self._user_failures.setdefault(norm_user, deque())
                self._prune(user_q, cutoff)
                user_q.append(ts)

    def record_success(self, *, username: str) -> None:
        norm_user = (username or "").strip().lower()
        if not norm_user:
            return
        with self._lock:
            self._user_failures.pop(norm_user, None)

    def unlock(
        self,
        *,
        client_ip: str = "",
        username: str = "",
        unlock_all: bool = False,
    ) -> None:
        """手动解除内存中的 IP/账号锁定记录（供运维解锁命令调用）。"""
        norm_ip = (client_ip or "").strip()
        norm_user = (username or "").strip().lower()
        with self._lock:
            if unlock_all:
                self._ip_failures.clear()
                self._user_failures.clear()
                return
            if norm_ip:
                self._ip_failures.pop(norm_ip, None)
            if norm_user:
                self._user_failures.pop(norm_user, None)


_GLOBAL_LIMITER = LoginRateLimiter()


def get_login_rate_limiter() -> LoginRateLimiter:
    return _GLOBAL_LIMITER
