"""Host 请求头白名单校验中间件（防 DNS Rebinding / Host Header Injection，V21-WO-04/06）。"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import sys
from collections.abc import Awaitable, Callable, Iterable, Mapping, MutableMapping
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from shangmao.auth.network_info import load_remote_access_config, resolve_remote_config_path
from shangmao.security.startup_guard import is_loopback_host

ASGIApp = Callable[
    [
        MutableMapping[str, Any],
        Callable[[], Awaitable[MutableMapping[str, Any]]],
        Callable[[MutableMapping[str, Any]], Awaitable[None]],
    ],
    Awaitable[None],
]

_HOST_CHAR_RE = re.compile(r"^[a-z0-9.\-:\[\]]+$")

PROXY_FORWARD_HEADERS: tuple[str, ...] = (
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-forwarded-port",
    "x-forwarded-server",
    "x-real-ip",
    "cf-connecting-ip",
    "cf-ray",
    "cf-visitor",
    "true-client-ip",
    "forwarded",
    "via",
)


def has_proxy_forward_headers(headers: Mapping[str, str]) -> bool:
    """判断请求头中是否携带任何反向代理/隧道转发标识。"""
    lower_keys = {k.lower() for k in headers}
    return any(hdr in lower_keys for hdr in PROXY_FORWARD_HEADERS)


def is_direct_loopback_request(request: Any) -> bool:
    """判断请求是否为未经过反代/隧道转发的纯本机回环直连。

    同时校验：
    1. 未携带任何反代/隧道转发头（含 X-Forwarded-* / CF-* / X-Real-IP / Forwarded / Via 等）；
    2. 底层 TCP 对端地址严格为回环地址（仅 test/pytest 环境豁免 TestClient 的 testclient）；
    3. HTTP Host 及若存在的 Origin / Referer 主机名均严格为回环地址（阻断无头 Nginx/frp/ssh -R
       带公网域名 Host 或跨站来源访问本机受限入口）。
    """
    headers = request.headers
    if has_proxy_forward_headers(headers):
        return False
    in_test = (
        os.getenv("SMB_ENVIRONMENT", "").strip().lower() == "test"
        or "pytest" in sys.modules
    )
    client = getattr(request, "client", None)
    peer = (client.host if client else "") or ""
    if not peer or peer == "testclient":
        if not in_test:
            return False
    elif not is_loopback_host(peer):
        return False

    raw_host = headers.get("host", "")
    norm_host = normalize_hostname(raw_host)
    if norm_host is None:
        return False
    if norm_host == "testserver":
        if not in_test:
            return False
    elif not is_loopback_host(norm_host):
        return False

    for hdr_name in ("origin", "referer"):
        raw_url = (headers.get(hdr_name) or "").strip()
        if not raw_url:
            continue
        parsed = urlparse(raw_url)
        url_host = (parsed.hostname or "").strip().lower()
        if not url_host:
            return False
        if url_host == "testserver":
            if not in_test:
                return False
        elif not is_loopback_host(url_host):
            return False
    return True


def normalize_hostname(raw_host: str) -> str | None:
    """解析并归一化 Host 头（去除端口，校验合法主机名/IP），非法返回 None。"""
    cleaned = (raw_host or "").strip().lower()
    if not cleaned or len(cleaned) > 255:
        return None
    if not _HOST_CHAR_RE.fullmatch(cleaned):
        return None
    # IPv6 字面量，如 [::1]:8000
    if cleaned.startswith("["):
        end = cleaned.find("]")
        if end < 0:
            return None
        host_part = cleaned[1:end]
        rest = cleaned[end + 1 :]
        if rest and (not rest.startswith(":") or not rest[1:].isdigit()):
            return None
        try:
            return str(ipaddress.ip_address(host_part))
        except ValueError:
            return None

    # IPv4 或域名，可选 :port
    if cleaned.count(":") > 1:
        return None
    host_part, sep, port_part = cleaned.partition(":")
    if sep and (not port_part.isdigit() or not (1 <= int(port_part) <= 65535)):
        return None
    if not host_part or host_part.startswith(".") or host_part.endswith(".") or ".." in host_part:
        return None
    return host_part


def parse_allowed_hosts(explicit: Iterable[str] | None = None) -> set[str]:
    """合并显式参数、SMB_ALLOWED_HOSTS 与 SMB_PUBLIC_BASE_URL 中的合法主机名白名单。"""
    hosts: set[str] = set()
    sources: list[str] = []
    if explicit:
        sources.extend(explicit)
    env_raw = (os.getenv("SMB_ALLOWED_HOSTS") or "").strip()
    if env_raw:
        sources.extend(item.strip() for item in env_raw.split(",") if item.strip())
    pub_url = (os.getenv("SMB_PUBLIC_BASE_URL") or "").strip()
    if pub_url:
        parsed = urlparse(pub_url)
        if parsed.hostname:
            sources.append(parsed.hostname)
    for item in sources:
        if item == "*":
            continue
        if item.startswith("*.") and len(item) > 2:
            norm_sub = normalize_hostname(item[2:])
            if norm_sub:
                hosts.add(f"*.{norm_sub}")
            continue
        norm = normalize_hostname(item)
        if norm:
            hosts.add(norm)
    return hosts


def is_host_allowed(raw_host: str, *, allowed_hosts: set[str] | None) -> bool:
    """校验单个 Host 头；若配置了白名单则必须命中白名单，否则仅拒绝格式畸形 Host。"""
    norm = normalize_hostname(raw_host)
    if norm is None:
        return False
    if not allowed_hosts:
        return True
    if norm in allowed_hosts:
        return True
    # 支持通配子域（如 *.example.com）
    for pattern in allowed_hosts:
        if pattern.startswith("*.") and len(pattern) > 2:
            suffix = pattern[1:]
            if norm.endswith(suffix) and len(norm) > len(suffix):
                return True
    return False


class HostGuardMiddleware:
    """原生 ASGI Host 白名单中间件（防 DNS Rebinding 攻击）。"""

    def __init__(
        self,
        app: ASGIApp,
        *,
        allowed_hosts: Iterable[str] | None = None,
        config_dir: Path | None = None,
    ) -> None:
        self.app = app
        self._explicit = tuple(allowed_hosts) if allowed_hosts is not None else None
        self._config_dir = config_dir
        self._remote_cache_key: tuple[Path, int] | None = None
        self._remote_cached_host: str | None = None

    def _cached_remote_public_host(self) -> str | None:
        """按文件 mtime_ns 缓存外网 HTTPS 域名，避免高并发静态资源请求每次同步读盘。"""
        cfg_path = resolve_remote_config_path(self._config_dir)
        try:
            mtime_ns = cfg_path.stat().st_mtime_ns
        except OSError:
            self._remote_cache_key = None
            self._remote_cached_host = None
            return None
        key = (cfg_path, mtime_ns)
        if self._remote_cache_key == key:
            return self._remote_cached_host
        remote_cfg = load_remote_access_config(self._config_dir)
        host: str | None = None
        if remote_cfg.public_base_url:
            parsed_pub = urlparse(remote_cfg.public_base_url)
            if parsed_pub.hostname:
                host = parsed_pub.hostname.lower()
        self._remote_cache_key = key
        self._remote_cached_host = host
        return host

    async def __call__(
        self,
        scope: MutableMapping[str, Any],
        receive: Callable[[], Awaitable[MutableMapping[str, Any]]],
        send: Callable[[MutableMapping[str, Any]], Awaitable[None]],
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        host_values = [
            v.decode("latin-1", errors="ignore")
            for k, v in (scope.get("headers") or ())
            if k.lower() == b"host"
        ]
        # 拒绝缺失或多 Host 头（HTTP 请求走私常见手法）
        if len(host_values) != 1:
            await self._reject(send, status=400, detail="Host 请求头缺失或重复")
            return

        configured = parse_allowed_hosts(self._explicit)
        # 默认始终启用最小回环白名单（防本机模式下任意恶意网页经 DNS Rebinding 抢注 /setup）
        configured.update({"127.0.0.1", "localhost", "::1"})
        if (
            self._explicit is None
            and (
                os.getenv("SMB_ENVIRONMENT", "").strip().lower() == "test"
                or "pytest" in sys.modules
            )
        ):
            configured.add("testserver")
        pub_host = self._cached_remote_public_host()
        if pub_host:
            configured.add(pub_host)

        if not is_host_allowed(host_values[0], allowed_hosts=configured):
            await self._reject(
                send,
                status=400,
                detail="请求 Host 不在允许白名单内（已阻断潜在 DNS Rebinding）",
            )
            return

        await self.app(scope, receive, send)

    @staticmethod
    async def _reject(
        send: Callable[[MutableMapping[str, Any]], Awaitable[None]],
        *,
        status: int,
        detail: str,
    ) -> None:
        body = json.dumps({"detail": detail}, ensure_ascii=False).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"cache-control", b"no-store"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})
