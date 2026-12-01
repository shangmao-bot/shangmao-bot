"""受控 HTTPS 拉取器：严格 HTTPS、逐跳 DNS 公网防 SSRF、流式体积上限（V21-WO-07/08）。"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urljoin, urlparse

import httpx

MAX_MANIFEST_BYTES = 1 * 1024 * 1024  # 1 MiB
MAX_REDIRECT_HOPS = 3
DEFAULT_HTTP_TIMEOUT_SECONDS = 12.0


class UnsafeSourceUrlError(ValueError):
    """更新源 URL 不符合严格 HTTPS 或公网安全策略。"""


class RemoteFetchError(ValueError):
    """远端 HTTPS 拉取、SSRF DNS 拦截或体积超限异常。"""


def validate_https_source_url(raw_url: str, *, allow_empty: bool = False) -> str:
    """校验更新源 URL：必须为严格 https://，无凭据片段且非内网/回环地址。"""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise UnsafeSourceUrlError("更新源地址不能为空")
    if len(cleaned) > 512:
        raise UnsafeSourceUrlError("更新源地址过长")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise UnsafeSourceUrlError("更新源与下载地址必须使用 https:// 加密协议")
    if parsed.username or parsed.password:
        raise UnsafeSourceUrlError("更新源地址不得包含用户名或密码")
    host = parsed.hostname.lower()
    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"):
        raise UnsafeSourceUrlError("安全拦截：更新源禁止指向本机回环或 .local 地址")
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        addr = None
    if addr is not None and not addr.is_global:
        raise UnsafeSourceUrlError(f"安全拦截：更新源禁止指向非公网 IP（{host}）")
    return cleaned


def _assert_global_dns(hostname: str, port: int) -> None:
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise RemoteFetchError(f"更新源域名解析失败（{hostname}）：{exc}") from None
    if not infos:
        raise RemoteFetchError(f"更新源域名 {hostname} 未解析到可用地址")
    for info in infos:
        ip_str = str(info[4][0])
        addr = ipaddress.ip_address(ip_str)
        if not addr.is_global:
            raise RemoteFetchError(
                f"安全拦截：域名 {hostname} 解析到了非公网地址（{ip_str}），已阻断下载以防 SSRF"
            )


def safe_https_fetch_bytes(
    url: str,
    *,
    max_bytes: int,
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    http_client: httpx.Client | None = None,
) -> bytes:
    """安全拉取远端 HTTPS 资源：强制 HTTPS、逐跳 SSRF DNS 检查、严格流式体积上限。"""
    current_url = validate_https_source_url(url)
    owns_client = http_client is None
    if owns_client:
        first_parsed = urlparse(current_url)
        _assert_global_dns(first_parsed.hostname or "", first_parsed.port or 443)
    client = (
        http_client
        if http_client is not None
        else httpx.Client(
            timeout=timeout_seconds,
            follow_redirects=False,
            verify=True,
            trust_env=False,
        )
    )
    try:
        for hop in range(MAX_REDIRECT_HOPS + 1):
            parsed = urlparse(current_url)
            host = parsed.hostname or ""
            port = parsed.port or 443
            if owns_client and hop > 0:
                _assert_global_dns(host, port)

            with client.stream("GET", current_url) as resp:
                if resp.status_code in {301, 302, 303, 307, 308}:
                    loc = resp.headers.get("Location", "").strip()
                    if not loc:
                        raise RemoteFetchError("更新源返回重定向但缺少 Location 头")
                    next_url = urljoin(current_url, loc)
                    current_url = validate_https_source_url(next_url)
                    continue
                if resp.status_code != 200:
                    raise RemoteFetchError(f"拉取更新源失败（HTTP {resp.status_code}）")

                buf = bytearray()
                for chunk in resp.iter_bytes(65536):
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise RemoteFetchError(f"远端文件体积超过安全上限（{max_bytes} 字节）")
                return bytes(buf)
        raise RemoteFetchError("更新源重定向次数超过安全上限")
    finally:
        if owns_client:
            client.close()
