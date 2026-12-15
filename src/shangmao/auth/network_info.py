"""局域网本机 IP 发现、外网 HTTPS 入口持久化配置与防 SSRF 连通性自检（V21-WO-06）。"""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from shangmao.config import template_dir

_REMOTE_ACCESS_FILENAME = "remote_access.json"


@dataclass(frozen=True)
class RemoteAccessConfig:
    public_base_url: str
    source: str  # "env" | "saved" | "unset"
    config_path: str


_RFC1918_192 = ipaddress.ip_network("192.168.0.0/16")
_RFC1918_10 = ipaddress.ip_network("10.0.0.0/8")
_RFC1918_172 = ipaddress.ip_network("172.16.0.0/12")
_CGNAT_TAILSCALE = ipaddress.ip_network("100.64.0.0/10")
# RFC 2544 (198.18.0.0/15) 常被 Clash/Surge/Mihomo 等本机代理 TUN 虚拟网卡占用，
# 手机连公司 Wi-Fi 绝对无法访问，必须过滤避免主二维码失效。
_BENCHMARK_PROXY_TUN = ipaddress.ip_network("198.18.0.0/15")


def _lan_ipv4_priority(addr: ipaddress.IPv4Address) -> int | None:
    if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified:
        return None
    if addr in _BENCHMARK_PROXY_TUN:
        return None
    if addr in _RFC1918_192:
        return 0
    if addr in _RFC1918_10:
        return 1
    if addr in _RFC1918_172:
        return 2
    if addr in _CGNAT_TAILSCALE:
        return 3
    return None


def _is_lan_ipv4(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if not isinstance(addr, ipaddress.IPv4Address):
        return False
    return _lan_ipv4_priority(addr) is not None


def detect_lan_ipv4_addresses() -> list[str]:
    """探测本机局域网 IPv4 地址（不发出真实网络包，过滤代理虚拟网卡并优先公司 Wi-Fi 网段）。"""
    found: list[str] = []

    def _add(candidate: str) -> None:
        if _is_lan_ipv4(candidate) and candidate not in found:
            found.append(candidate)

    # 1) 优先向 RFC 1918 私网段查询 OS 路由表，避开代理 TUN 接管公网路由导致的假 IP
    for probe in ("192.168.1.1", "10.255.255.1", "172.16.0.1", "192.0.2.1"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect((probe, 80))
            _add(str(sock.getsockname()[0]))
        except OSError:
            pass
        finally:
            sock.close()

    # 2) 解析本机主机名关联的 IPv4 地址
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            _add(str(info[4][0]))
    except OSError:
        pass

    # Python Timsort 为稳定排序，同优先级网段自动保留探测顺序
    found.sort(
        key=lambda ip: (
            prio
            if (prio := _lan_ipv4_priority(ipaddress.IPv4Address(ip))) is not None
            else 99
        )
    )
    return found


def resolve_remote_config_path(config_dir: Path | None = None) -> Path:
    """定位外网访问配置文件路径，绝不写入包内只读 configs/ 模板目录。"""
    if config_dir is not None:
        resolved = config_dir.resolve()
        if resolved != template_dir().resolve():
            return resolved / _REMOTE_ACCESS_FILENAME
    env_home = (os.getenv("SHANGMAO_HOME") or "").strip()
    if env_home:
        return Path(env_home).expanduser() / _REMOTE_ACCESS_FILENAME
    return Path.home() / ".shangmao" / _REMOTE_ACCESS_FILENAME


_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")


def is_strictly_public_ip(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    """严格判定公网全局 IP：拒绝私网/回环/链路本地/保留/CGNAT(含阿里云IMDS)/IPv6 NAT64包装内网。"""
    candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [addr]
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            candidates.append(addr.ipv4_mapped)
        if addr.sixtofour is not None:
            candidates.append(addr.sixtofour)
        if addr.teredo is not None:
            candidates.append(addr.teredo[1])
        if addr in _NAT64_WELL_KNOWN or addr in _NAT64_LOCAL:
            candidates.append(ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF))
    for item in candidates:
        if (
            not item.is_global
            or item.is_private
            or item.is_loopback
            or item.is_link_local
            or item.is_multicast
            or item.is_reserved
            or item.is_unspecified
            or (isinstance(item, ipaddress.IPv4Address) and item in _CGNAT_NET)
        ):
            return False
    return True


def validate_public_base_url(raw_url: str) -> str:
    """校验外网手机访问域名：为空（清空）或严格 https:// 公网域名（禁止明文 HTTP 与内网）。"""
    cleaned = (raw_url or "").strip().rstrip("/")
    if not cleaned:
        return ""
    if len(cleaned) > 256:
        raise ValueError("外网访问地址过长（最多 256 字符）")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError("外网手机访问入口必须使用 https:// 加密地址，严禁暴露明文 HTTP 公网端口")
    if not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("外网访问地址格式不合法，请填写如 https://bot.example.com")
    if parsed.query or parsed.fragment:
        raise ValueError("外网访问地址仅填写协议与域名（可选端口），不要包含查询参数")
    if parsed.path not in {"", "/"}:
        raise ValueError("外网访问地址请填写根地址（如 https://bot.example.com），不要带子路径")
    host = parsed.hostname.lower()
    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"):
        raise ValueError("外网入口不能填写本机回环或 .local 地址；局域网访问请直接使用局域网扫码页")
    try:
        ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address | None = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is None:
        # 拦截十进制/缩写 IPv4（如 127.1、2130706433、0x7f000001），防止绕过字面 IP 检查
        try:
            packed = socket.inet_aton(host)
            ip_obj = ipaddress.IPv4Address(packed)
        except OSError:
            ip_obj = None
    if ip_obj is not None and not is_strictly_public_ip(ip_obj):
        raise ValueError("外网入口不能填写内网、CGNAT 或保留 IP 地址")
    port_part = f":{parsed.port}" if parsed.port and parsed.port != 443 else ""
    return f"https://{host}{port_part}"


def load_remote_access_config(config_dir: Path | None = None) -> RemoteAccessConfig:
    """读取外网 HTTPS 入口（优先实例保存的配置，其次 SMB_PUBLIC_BASE_URL 环境变量）。"""
    path = resolve_remote_config_path(config_dir)
    saved_url = ""
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            cand = str(raw.get("public_base_url") or "").strip()
            if cand:
                saved_url = validate_public_base_url(cand)
        except (OSError, ValueError, TypeError):
            saved_url = ""
    if saved_url:
        return RemoteAccessConfig(public_base_url=saved_url, source="saved", config_path=str(path))

    env_url = (os.getenv("SMB_PUBLIC_BASE_URL") or "").strip()
    if env_url:
        try:
            valid_env = validate_public_base_url(env_url)
            if valid_env:
                return RemoteAccessConfig(
                    public_base_url=valid_env, source="env", config_path=str(path)
                )
        except ValueError:
            pass
    return RemoteAccessConfig(public_base_url="", source="unset", config_path=str(path))


def save_remote_access_config(
    public_base_url: str,
    *,
    config_dir: Path | None = None,
) -> RemoteAccessConfig:
    """持久化保存或清空管理员配置的外网 HTTPS 入口。"""
    normalized = validate_public_base_url(public_base_url)
    path = resolve_remote_config_path(config_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"public_base_url": normalized}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return load_remote_access_config(config_dir)


def _assert_public_dns_target(hostname: str, port: int) -> str:
    """SSRF 阻断：解析目标域名全部 A/AAAA 记录，任何一条指向非公网段一律拒绝，返回固定公网 IP。"""
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"域名解析失败（{hostname}）：{exc}") from None
    if not infos:
        raise ValueError(f"域名 {hostname} 未解析到任何可用 IP")
    ipv4_first: str | None = None
    any_ip: str | None = None
    for info in infos:
        ip_str = str(info[4][0])
        addr = ipaddress.ip_address(ip_str)
        if not is_strictly_public_ip(addr):
            raise ValueError(
                f"安全拦截：域名 {hostname} 解析到了非公网地址（{ip_str}），"
                "已阻断连通性探测以防 SSRF"
            )
        if any_ip is None:
            any_ip = str(addr)
        if ipv4_first is None and isinstance(addr, ipaddress.IPv4Address):
            ipv4_first = str(addr)
    assert any_ip is not None
    return ipv4_first or any_ip


class _PinnedHttpsTransport(httpx.BaseTransport):
    """单次 DNS 固定 IP + 强制原始 Host/SNI 的安全传输层，彻底消除 DNS Rebinding TOCTOU。"""

    def __init__(self, *, pinned_ip: str, original_host: str, original_port: int) -> None:
        self._pinned_ip = pinned_ip
        self._original_host = original_host
        self._original_port = int(original_port)
        self._inner = httpx.HTTPTransport(verify=True, retries=0)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        pinned_url = request.url.copy_with(host=self._pinned_ip)
        headers = httpx.Headers(request.headers)
        headers["host"] = (
            self._original_host
            if self._original_port == 443
            else f"{self._original_host}:{self._original_port}"
        )
        extensions = dict(request.extensions)
        extensions["sni_hostname"] = self._original_host.encode("ascii")
        pinned_req = httpx.Request(
            method=request.method,
            url=pinned_url,
            headers=headers,
            content=request.content,
            extensions=extensions,
        )
        return self._inner.handle_request(pinned_req)

    def close(self) -> None:
        self._inner.close()


def check_remote_https_connectivity(
    public_base_url: str,
    *,
    timeout_seconds: float = 4.0,
    tenant_id: str | None = None,
    config_dir: Path | None = None,
) -> dict[str, Any]:
    """安全探测外网 HTTPS 入口的 /healthz 连通性（仅 HTTPS、禁重定向、防 SSRF）。"""
    from shangmao.security.egress import is_zero_egress_locked

    locked, reason = is_zero_egress_locked(tenant_id, config_dir)
    if locked:
        return {
            "ok": False,
            "status_code": None,
            "latency_ms": None,
            "message": f"零外传模式已锁定，已拒绝外网 HTTPS 连通性探测：{reason}",
            "warnings": ["已按零外传策略禁止任何外网探测请求。"],
        }
    normalized = validate_public_base_url(public_base_url)
    if not normalized:
        return {
            "ok": False,
            "status_code": None,
            "latency_ms": None,
            "message": "尚未配置外网 HTTPS 域名",
            "warnings": ["如需员工外出时用手机查看看板，请先按外网穿透手册配置 HTTPS 隧道。"],
        }

    parsed = urlparse(normalized)
    host = parsed.hostname or ""
    port = parsed.port or 443
    try:
        pinned_ip = _assert_public_dns_target(host, port)
    except ValueError as exc:
        return {
            "ok": False,
            "status_code": None,
            "latency_ms": None,
            "message": str(exc),
            "warnings": ["请确认外网域名已正确解析到 Cloudflare Tunnel / 公网 HTTPS 反代。"],
        }

    health_url = f"{normalized}/healthz"
    t0 = time.monotonic()
    transport = _PinnedHttpsTransport(
        pinned_ip=pinned_ip,
        original_host=host,
        original_port=port,
    )
    try:
        with httpx.Client(
            timeout=timeout_seconds,
            follow_redirects=False,
            verify=True,
            trust_env=False,
            transport=transport,
        ) as client:
            resp = client.get(health_url)
        latency_ms = int((time.monotonic() - t0) * 1000)
        ok = resp.status_code == 200 and resp.json().get("status") == "ok"
        warnings: list[str] = []
        if "strict-transport-security" not in {k.lower() for k in resp.headers}:
            warnings.append(
                "响应未包含 HSTS 安全头，请确认反向代理已透传 X-Forwarded-Proto: https。"
            )
        return {
            "ok": ok,
            "status_code": resp.status_code,
            "latency_ms": latency_ms,
            "message": (
                f"HTTPS 连通性检测通过（{latency_ms}ms），手机外网扫码可用。"
                if ok
                else f"已连上外网域名，但 /healthz 返回异常状态码 HTTP {resp.status_code}。"
            ),
            "warnings": warnings,
        }
    except Exception as exc:
        latency_ms = int((time.monotonic() - t0) * 1000)
        return {
            "ok": False,
            "status_code": None,
            "latency_ms": latency_ms,
            "message": f"外网 HTTPS 连通性检测失败：{exc}",
            "warnings": [
                "请检查 Cloudflare Tunnel / 反向代理是否正在运行并指向本机啄客AI端口。"
            ],
        }


def build_lan_allowed_hosts(
    *,
    config_dir: Path | None = None,
    extra_hosts: list[str] | None = None,
) -> list[str]:
    """收集局域网模式下默认允许的 Host 白名单（回环 + 局域网 IP + 主机名 + 外网 HTTPS 域名）。"""
    hosts: list[str] = ["127.0.0.1", "localhost", "::1"]
    for ip in detect_lan_ipv4_addresses():
        if ip not in hosts:
            hosts.append(ip)
    try:
        hname = socket.gethostname().strip().lower()
        if hname and hname not in hosts:
            hosts.append(hname)
    except OSError:
        pass
    remote_cfg = load_remote_access_config(config_dir)
    if remote_cfg.public_base_url:
        parsed = urlparse(remote_cfg.public_base_url)
        if parsed.hostname and parsed.hostname not in hosts:
            hosts.append(parsed.hostname)
    for item in extra_hosts or []:
        if item and item not in hosts:
            hosts.append(item)
    return hosts
