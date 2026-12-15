"""受控 HTTPS 拉取器：严格 HTTPS、官方白名单窄 Fake-IP 例外与流式上限（V21-WO-07/08）。

安全边界：
1. 强制 https:// 且禁止非 443 端口、禁止 URL 含凭据、禁止本机回环与 .local；
2. 非官方自定义更新源严格执行公网 DNS 校验，拒绝所有私网/回环/云元数据/Fake-IP；
3. 仅对硬编码官方更新域名（github.com / *.githubusercontent.com / gitee.com / xinjingxiao.com）：
   - 允许代理 TUN 常见 Fake-IP（198.18.0.0/15，前提是全部解析结果均落在该网段）；
   - 允许显式代理 SMB_UPDATE_HTTPS_PROXY（默认 trust_env=False），且每跳重定向复验白名单；
4. 所有其他非公网网段（127/8、10/8、172.16/12、192.168/16、169.254/16、100.64/10、::1）
   一律硬拦截。
"""

from __future__ import annotations

import ipaddress
import os
import socket
from urllib.parse import urljoin, urlparse

import httpx

from shangmao.security.egress import is_global_zero_egress_enabled

MAX_MANIFEST_BYTES = 1 * 1024 * 1024  # 1 MiB
MAX_REDIRECT_HOPS = 5
MAX_SOURCE_URL_LENGTH = 512
MAX_REDIRECT_URL_LENGTH = 4096
DEFAULT_HTTP_TIMEOUT_SECONDS = 12.0

# 硬编码官方更新域名白名单（仅这些域名可享受 TUN Fake-IP 198.18.0.0/15 例外与显式更新代理）
OFFICIAL_UPDATE_HOSTS: frozenset[str] = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "releases.githubusercontent.com",
        "codeload.github.com",
        "gitee.com",
        "xinjingxiao.com",
        "www.xinjingxiao.com",
    }
)

_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


class UnsafeSourceUrlError(ValueError):
    """更新源 URL 不符合严格 HTTPS 或公网安全策略。"""


class RemoteFetchError(ValueError):
    """远端 HTTPS 拉取、SSRF DNS 拦截或体积超限异常。"""


def is_official_update_host(hostname: str) -> bool:
    return (hostname or "").strip().lower() in OFFICIAL_UPDATE_HOSTS


def validate_https_source_url(
    raw_url: str,
    *,
    allow_empty: bool = False,
    max_length: int = MAX_SOURCE_URL_LENGTH,
) -> str:
    """校验更新源 URL：必须为严格 https://（443 端口）、无凭据片段且非内网/回环地址。"""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise UnsafeSourceUrlError("更新源地址不能为空")
    if len(cleaned) > max_length:
        raise UnsafeSourceUrlError("更新源地址过长")
    try:
        parsed = urlparse(cleaned)
        port = parsed.port
    except ValueError:
        raise UnsafeSourceUrlError("更新源地址端口或主机格式非法") from None
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise UnsafeSourceUrlError("更新源与下载地址必须使用 https:// 加密协议")
    if parsed.username or parsed.password:
        raise UnsafeSourceUrlError("更新源地址不得包含用户名或密码")
    if port not in (None, 443):
        raise UnsafeSourceUrlError(
            f"安全拦截：更新源仅允许标准 HTTPS 443 端口（拒绝端口 {port}）"
        )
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


def _validate_proxy_url(raw_proxy: str) -> str:
    cleaned = raw_proxy.strip()
    try:
        parsed = urlparse(cleaned)
        parsed.port  # noqa: B018 - 显式触发非法端口 ValueError
    except ValueError:
        raise UnsafeSourceUrlError(
            "SMB_UPDATE_HTTPS_PROXY 格式非法（代理端口或主机格式错误）"
        ) from None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise RemoteFetchError(
            "SMB_UPDATE_HTTPS_PROXY 格式非法（必须为 http:// 或 https:// 代理地址）"
        )
    return cleaned


def _is_fake_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return isinstance(addr, ipaddress.IPv4Address) and addr in _FAKE_IP_NET


def _is_strictly_public(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NET:
        return False
    return bool(
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_unspecified
        and not addr.is_reserved
    )


def _assert_global_dns(hostname: str, port: int) -> str:
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise RemoteFetchError(f"更新源域名解析失败（{hostname}）：{exc}") from None
    if not infos:
        raise RemoteFetchError(f"更新源域名 {hostname} 未解析到可用地址")

    addrs: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        ip_str = str(info[4][0])
        addrs.append(ipaddress.ip_address(ip_str))

    ipv4_first = next((str(a) for a in addrs if isinstance(a, ipaddress.IPv4Address)), None)
    preferred_ip = ipv4_first or str(addrs[0])

    # 窄网段例外：仅官方白名单域名且全部解析结果均为 TUN Fake-IP (198.18.0.0/15) 时放行
    if is_official_update_host(hostname) and all(_is_fake_ip(a) for a in addrs):
        return preferred_ip

    for addr in addrs:
        if not _is_strictly_public(addr):
            if _is_fake_ip(addr):
                raise RemoteFetchError(
                    f"安全拦截：非官方域名 {hostname} 解析到代理虚地址（{addr}），已阻断 SSRF。"
                    "如为官方更新请确认域名或改用官方国内镜像源。"
                )
            raise RemoteFetchError(
                f"安全拦截：域名 {hostname} 解析到了非公网地址（{addr}），已阻断下载以防 SSRF"
            )
    return preferred_ip


class _PinnedHopTransport(httpx.BaseTransport):
    """逐跳固定已校验 IP + 强制原始 Host/SNI，消除检查/连接之间的 DNS Rebinding TOCTOU。"""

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


def safe_https_fetch_bytes(
    url: str,
    *,
    max_bytes: int,
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    http_client: httpx.Client | None = None,
) -> bytes:
    """安全拉取远端 HTTPS 资源：强制 HTTPS、逐跳 SSRF DNS 检查、窄 Fake-IP 例外与体积上限。"""
    if is_global_zero_egress_enabled():
        raise RemoteFetchError("全局零外传开关 SMB_ZERO_EGRESS 已开启，禁止拉取远端更新资源")
    current_url = validate_https_source_url(url)
    owns_client = http_client is None

    try:
        first_parsed = urlparse(current_url)
        first_port = first_parsed.port or 443
    except ValueError:
        raise UnsafeSourceUrlError("更新源地址端口或主机格式非法") from None
    first_host = (first_parsed.hostname or "").lower()
    raw_proxy = (os.getenv("SMB_UPDATE_HTTPS_PROXY") or "").strip()
    use_proxy_url: str | None = None
    if owns_client and raw_proxy:
        if is_official_update_host(first_host):
            use_proxy_url = _validate_proxy_url(raw_proxy)
        else:
            # 非官方更新源绝不走代理，严格走本地直连 + 公网 DNS 校验
            use_proxy_url = None

    first_pinned_ip: str | None = None
    if owns_client and use_proxy_url is None:
        first_pinned_ip = _assert_global_dns(first_host, first_port)

    shared_client: httpx.Client | None = None
    if http_client is not None:
        shared_client = http_client
    elif use_proxy_url is not None:
        shared_client = httpx.Client(
            timeout=timeout_seconds,
            follow_redirects=False,
            verify=True,
            trust_env=False,
            proxy=use_proxy_url,
        )

    try:
        for hop in range(MAX_REDIRECT_HOPS + 1):
            try:
                parsed = urlparse(current_url)
                port = parsed.port or 443
            except ValueError:
                raise UnsafeSourceUrlError("更新源地址端口或主机格式非法") from None
            host = (parsed.hostname or "").lower()
            hop_client: httpx.Client | None = None
            if owns_client:
                if use_proxy_url is not None:
                    if not is_official_update_host(host):
                        raise RemoteFetchError(
                            f"安全拦截：受控更新代理禁止重定向到非官方域名（{host}）"
                        )
                    active_client = shared_client
                    assert active_client is not None
                else:
                    hop_ip = first_pinned_ip if hop == 0 else _assert_global_dns(host, port)
                    assert hop_ip is not None
                    hop_client = httpx.Client(
                        timeout=timeout_seconds,
                        follow_redirects=False,
                        verify=True,
                        trust_env=False,
                        transport=_PinnedHopTransport(
                            pinned_ip=hop_ip,
                            original_host=host,
                            original_port=port,
                        ),
                    )
                    active_client = hop_client
            else:
                assert shared_client is not None
                active_client = shared_client

            try:
                with active_client.stream("GET", current_url) as resp:
                    if resp.status_code in {301, 302, 303, 307, 308}:
                        loc = resp.headers.get("Location", "").strip()
                        if not loc:
                            raise RemoteFetchError("更新源返回重定向但缺少 Location 头")
                        next_url = urljoin(current_url, loc)
                        current_url = validate_https_source_url(
                            next_url, max_length=MAX_REDIRECT_URL_LENGTH
                        )
                        continue
                    if resp.status_code != 200:
                        raise RemoteFetchError(f"拉取更新源失败（HTTP {resp.status_code}）")

                    buf = bytearray()
                    for chunk in resp.iter_bytes(65536):
                        buf.extend(chunk)
                        if len(buf) > max_bytes:
                            raise RemoteFetchError(f"远端文件体积超过安全上限（{max_bytes} 字节）")
                    return bytes(buf)
            except httpx.HTTPError as exc:
                raise RemoteFetchError(f"连接更新源失败：{exc}") from None
            finally:
                if hop_client is not None:
                    hop_client.close()
        raise RemoteFetchError("更新源重定向次数超过安全上限")
    finally:
        if owns_client and shared_client is not None:
            shared_client.close()
