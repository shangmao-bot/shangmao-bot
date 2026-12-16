"""远端云端大脑签名 HTTP 客户端（Ed25519 + gzip + X25519 异步解密 + 复用既有零外传总闸）。

严格遵循：
- 直接复用既有 SMB_ZERO_EGRESS 环境变量与 V2 pure_on_premise_template_only 锁，绝不另造平行开关；
  is_zero_egress_locked 是全仓统一的 Fail-Closed 零外传门禁（云端大脑、MCP 等出网出口共用）；
- 云端大脑地址在激活、落库与每次真实出网前均经 validate_cloud_base_url 校验，拦截 SSRF 与明文 http；
- Ed25519 私钥仅存本机 0o600 文件，不落明文数据库；
- 每次出网先过 validate_remote_brain_outbound 白名单脱敏铁闸。
"""

from __future__ import annotations

import base64
import contextlib
import gzip
import hashlib
import json
import math
import os
import re
import secrets
import socket
import stat
import time
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from shangmao import __version__ as SHANGMAO_VERSION
from shangmao.remote_brain.anonymizer import (
    RemoteBrainResponseError,
    SessionAnonMap,
    validate_remote_brain_outbound,
)
from shangmao.security.egress import (
    is_global_zero_egress_enabled,
)
from shangmao.security.egress import (
    is_zero_egress_locked as is_zero_egress_locked,
)

_GZIP_THRESHOLD_BYTES = 4096
_SYNC_STORE_LIMIT = 300
_INSECURE_CLOUD_URL_ENV = "SMB_ALLOW_INSECURE_CLOUD_URL"
_REMOTE_BRAIN_ALLOWED_HOSTS_ENV = "SMB_REMOTE_BRAIN_ALLOWED_HOSTS"
_ADVISOR_ALLOWED_HOSTS_ENV = "SMB_ADVISOR_ALLOWED_HOSTS"
_IPAddress = IPv4Address | IPv6Address
_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_NUMERIC_HOST_RE = re.compile(
    r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)(?:\.(?:0[xX][0-9a-fA-F]+|[0-9]+))*$"
)
_CLOUD_METADATA_HOSTS: frozenset[str] = frozenset(
    {"metadata", "metadata.google.internal", "instance-data"}
)
_LOCAL_HOST_SUFFIXES: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
    ".lan",
    ".corp",
    ".intranet",
    ".private",
)
_CGNAT_V4 = IPv4Network("100.64.0.0/10")
_NAT64_WELL_KNOWN_V6 = IPv6Network("64:ff9b::/96")
_MAX_HOST_NAME_LEN = 253


class RemoteBrainOfflineError(RuntimeError):
    """命中零外传总闸、未激活、地址非法或云端不可达时抛出，由上层无缝降级为纯本地离线清单。"""


class RemoteBrainUrlError(ValueError):
    """云端大脑地址未通过 SSRF 与明文传输防护校验。"""


def _env_flag_enabled(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


_is_global_zero_egress_enabled = is_global_zero_egress_enabled


def _is_public_unicast(ip: _IPAddress) -> bool:
    """仅公网全局单播地址放行；IPv4 映射 / 6to4 / Teredo / NAT64 内嵌地址递归校验。"""
    if isinstance(ip, IPv6Address):
        embedded = ip.ipv4_mapped if ip.ipv4_mapped is not None else ip.sixtofour
        if embedded is not None:
            return _is_public_unicast(embedded)
        if ip.teredo is not None:
            return all(_is_public_unicast(part) for part in ip.teredo)
        if ip in _NAT64_WELL_KNOWN_V6:
            return _is_public_unicast(IPv4Address(int(ip) & 0xFFFFFFFF))
        if ip.is_site_local:
            return False
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return False
    return isinstance(ip, IPv6Address) or ip not in _CGNAT_V4


def _ip_allowed(ip: _IPAddress, *, insecure_dev: bool) -> bool:
    """公网地址恒放行；测试/本地开发模式额外放行回环与内网，但云元数据链路本地网段任何模式都禁止。"""
    if _is_public_unicast(ip):
        return True
    if not insecure_dev:
        return False
    effective = ip.ipv4_mapped if isinstance(ip, IPv6Address) and ip.ipv4_mapped is not None else ip
    return not effective.is_link_local


def _validate_cloud_host(host: str, ip: _IPAddress | None, *, insecure_dev: bool) -> None:
    if ip is not None:
        if not _ip_allowed(ip, insecure_dev=insecure_dev):
            raise RemoteBrainUrlError(f"云端智脑地址禁止指向本机、内网或云元数据主机：{host}")
        return
    if _NUMERIC_HOST_RE.fullmatch(host):
        raise RemoteBrainUrlError(
            "云端智脑地址禁止使用非标准 IP 写法（十进制整数、十六进制或缩写 IPv4），"
            "请使用标准点分十进制 IPv4 或方括号 IPv6"
        )
    labels = host.split(".")
    if len(host) > _MAX_HOST_NAME_LEN or not all(
        _HOST_LABEL_RE.fullmatch(label) for label in labels
    ):
        raise RemoteBrainUrlError(
            f"云端智脑主机名非法：{host!r}（须为公网域名、标准点分十进制 IPv4 或方括号 IPv6）"
        )
    if host in _CLOUD_METADATA_HOSTS:
        raise RemoteBrainUrlError(f"云端智脑地址禁止指向云元数据主机：{host}")
    if not insecure_dev and (
        len(labels) < 2 or host == "localhost" or host.endswith(_LOCAL_HOST_SUFFIXES)
    ):
        raise RemoteBrainUrlError(f"云端智脑地址禁止指向本机或内网域名：{host}")


def _resolve_host_addresses(host: str, port: int) -> list[_IPAddress]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise RemoteBrainUrlError(f"云端智脑域名 {host} 无法解析，已按 Fail-Closed 拒绝") from exc
    addresses: list[_IPAddress] = []
    for info in infos:
        try:
            addresses.append(ip_address(info[4][0]))
        except ValueError as exc:
            raise RemoteBrainUrlError(
                f"云端智脑域名 {host} 解析结果非法，已按 Fail-Closed 拒绝"
            ) from exc
    if not addresses:
        raise RemoteBrainUrlError(f"云端智脑域名 {host} 未解析到任何地址，已按 Fail-Closed 拒绝")
    return addresses


def get_allowed_remote_brain_hosts() -> tuple[str, ...]:
    """读取远端智脑允许域名白名单：优先 SMB_REMOTE_BRAIN_ALLOWED_HOSTS，
    否则共享 SMB_ADVISOR_ALLOWED_HOSTS。"""
    raw = os.environ.get(_REMOTE_BRAIN_ALLOWED_HOSTS_ENV, "").strip()
    if not raw:
        raw = os.environ.get(_ADVISOR_ALLOWED_HOSTS_ENV, "").strip()
    if not raw:
        return ()
    return tuple(h.strip().lower().rstrip(".") for h in raw.split(",") if h.strip())


def validate_remote_brain_key_path(
    key_file_ref: str | Path,
    *,
    config_dir: Path | None = None,
) -> Path:
    """校验本地 Ed25519 私钥路径：禁空值、控制符、`..` 穿越与符号链接；
    传入 config_dir 时强制收口于该目录内。"""
    raw = str(key_file_ref or "").strip()
    if not raw:
        raise RemoteBrainUrlError("云端智脑私钥路径不能为空")
    if "\x00" in raw or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise RemoteBrainUrlError("云端智脑私钥路径不得包含控制字符")
    p = Path(raw)
    if ".." in p.parts:
        raise RemoteBrainUrlError("云端智脑私钥路径禁止包含上级目录穿越（..）")
    if p.is_symlink():
        raise RemoteBrainUrlError("云端智脑私钥路径禁止为符号链接")
    if config_dir is not None:
        base_resolved = config_dir.resolve()
        probe = p if p.is_absolute() else (base_resolved / p)
        resolved = probe.resolve()
        try:
            resolved.relative_to(base_resolved)
        except ValueError as exc:
            raise RemoteBrainUrlError(
                "云端智脑私钥路径越界：必须位于当前实例配置目录内"
            ) from exc
        # 仅检查 config_dir 内部各级目录/文件不得为符号链接（兼容 macOS /var -> /private/var）
        for anchor in (config_dir, base_resolved):
            try:
                inner_rel = probe.relative_to(anchor)
            except ValueError:
                continue
            walk = anchor
            for part in inner_rel.parts:
                walk = walk / part
                if walk.is_symlink():
                    raise RemoteBrainUrlError("云端智脑私钥路径祖先目录禁止包含符号链接")
            break
        return resolved
    return p


class _RemoteBrainPinnedTransport(httpx.BaseTransport):
    """独立 DNS 固定 IP + 原始 SNI/Host + 禁 3xx 重定向传输层（Z-P1-15，零反向依赖 api）。"""

    def __init__(
        self,
        *,
        pinned_ip: str,
        original_host: str,
        original_port: int,
        inner_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._pinned_ip = pinned_ip
        self._original_host = original_host.strip().lower()
        self._original_port = int(original_port)
        self._inner = inner_transport or httpx.HTTPTransport(retries=0)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        req_host = (request.url.host or "").strip().lower()
        req_port = request.url.port or (443 if request.url.scheme == "https" else 80)
        if req_host != self._original_host or req_port != self._original_port:
            raise RemoteBrainOfflineError("远端智脑请求目标与已校验固定主机不符，已拦截")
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
            raise RemoteBrainOfflineError("安全策略禁止远端智脑接口 3xx 重定向跳转")
        return resp

    def close(self) -> None:
        self._inner.close()


def _validate_and_resolve_cloud_url(
    url: str,
    *,
    allow_insecure_dev: bool | None = None,
    resolve_dns: bool = False,
    allowed_hosts: tuple[str, ...] | None = None,
) -> tuple[str, str | None, str, int]:
    """校验云端大脑地址并可选解析固定公网 IP，返回 (normalized_url, pinned_ip, host, port)。"""
    insecure_dev = allow_insecure_dev is True or _env_flag_enabled(_INSECURE_CLOUD_URL_ENV)
    normalized = (url or "").strip().rstrip("/")
    if not normalized:
        raise RemoteBrainUrlError("云端智脑地址不能为空")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in normalized):
        raise RemoteBrainUrlError("云端智脑地址不得包含空白或控制字符")
    try:
        parsed = urlsplit(normalized)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise RemoteBrainUrlError("云端智脑地址格式非法") from exc

    if scheme not in ({"http", "https"} if insecure_dev else {"https"}):
        hint = (
            "仅支持 http:// 或 https://"
            if insecure_dev
            else "必须使用 https://（禁止明文 http 及其它协议）"
        )
        raise RemoteBrainUrlError(f"云端智脑地址{hint}")
    if not host:
        raise RemoteBrainUrlError("云端智脑地址缺少主机名")
    if "@" in parsed.netloc:
        raise RemoteBrainUrlError("云端智脑地址禁止携带用户名或密码")
    if "?" in normalized or "#" in normalized:
        raise RemoteBrainUrlError("云端智脑地址禁止携带查询串或片段")
    if port is not None and not 1 <= port <= 65535:
        raise RemoteBrainUrlError("云端智脑地址端口非法，须为 1~65535")

    eff_port = int(port or (80 if scheme == "http" else 443))
    eff_host = host.strip().lower()
    try:
        ip: _IPAddress | None = ip_address(eff_host)
    except ValueError:
        ip = None
    _validate_cloud_host(eff_host, ip, insecure_dev=insecure_dev)

    eff_allowed = (
        tuple(h.strip().lower() for h in allowed_hosts if h.strip())
        if allowed_hosts is not None
        else get_allowed_remote_brain_hosts()
    )
    if eff_allowed and not insecure_dev and eff_host not in eff_allowed:
        raise RemoteBrainUrlError(
            f"云端智脑主机 {eff_host} 不在允许白名单内，已按 Fail-Closed 拒绝"
        )

    pinned_ip: str | None = None
    if resolve_dns:
        if ip is not None:
            pinned_ip = str(ip)
        else:
            resolved_ips = _resolve_host_addresses(eff_host, eff_port)
            for resolved in resolved_ips:
                if not _ip_allowed(resolved, insecure_dev=insecure_dev):
                    raise RemoteBrainUrlError(
                        f"云端智脑域名 {eff_host} 解析到本机、内网或云元数据地址，"
                        "已按 Fail-Closed 拒绝"
                    )
            chosen = next(
                (addr for addr in resolved_ips if isinstance(addr, IPv4Address)),
                resolved_ips[0],
            )
            pinned_ip = str(chosen)
    return normalized, pinned_ip, eff_host, eff_port


def validate_cloud_base_url(
    url: str,
    *,
    allow_insecure_dev: bool | None = None,
    resolve_dns: bool = False,
    allowed_hosts: tuple[str, ...] | None = None,
) -> str:
    """校验并规范化云端大脑地址，拦截 SSRF、域名白名单越界与明文 http 传输。"""
    normalized, _, _, _ = _validate_and_resolve_cloud_url(
        url,
        allow_insecure_dev=allow_insecure_dev,
        resolve_dns=resolve_dns,
        allowed_hosts=allowed_hosts,
    )
    return normalized


def _read_ed25519_private_key_secure(key_path: Path) -> Ed25519PrivateKey:
    """使用 O_NOFOLLOW + fstat 读取常规私钥文件并在需要时收紧为 0o600。"""
    if key_path.is_symlink():
        raise RemoteBrainOfflineError("本地认证私钥路径禁止为符号链接")
    try:
        o_rdonly = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(key_path), o_rdonly)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise RemoteBrainOfflineError("本地认证私钥路径必须为常规文件")
            if os.name != "nt" and (stat.S_IMODE(st.st_mode) & 0o077) != 0:
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "rb") as fobj:
                fd = -1
                raw = fobj.read()
        finally:
            if fd != -1:
                os.close(fd)
        return Ed25519PrivateKey.from_private_bytes(raw)
    except RemoteBrainOfflineError:
        raise
    except Exception as exc:
        raise RemoteBrainOfflineError(
            f"本地认证私钥读取或解析失败（{type(exc).__name__}）"
        ) from None


def ensure_local_ed25519_keypair(key_path: Path) -> tuple[Ed25519PrivateKey, str, str]:
    """读取或原子生成 0o600 本机持久化 Ed25519 密钥对，返回 (privkey, pubkey_b64, fingerprint)。"""
    if key_path.is_symlink():
        raise RemoteBrainOfflineError("本地认证私钥路径禁止为符号链接")
    key_path.parent.mkdir(parents=True, exist_ok=True)
    if key_path.exists():
        priv = _read_ed25519_private_key_secure(key_path)
    else:
        priv = Ed25519PrivateKey.generate()
        raw = priv.private_bytes(
            encoding=Encoding.Raw,
            format=PrivateFormat.Raw,
            encryption_algorithm=NoEncryption(),
        )
        o_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        tmp_path = key_path.with_name(f".{key_path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        fd = os.open(str(tmp_path), o_flags, 0o600)
        try:
            try:
                os.write(fd, raw)
                if os.name != "nt":
                    os.fchmod(fd, 0o600)
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                os.link(tmp_path, key_path)
            except FileExistsError:
                priv = _read_ed25519_private_key_secure(key_path)
            except OSError:
                if key_path.exists() or key_path.is_symlink():
                    priv = _read_ed25519_private_key_secure(key_path)
                else:
                    os.replace(tmp_path, key_path)
        finally:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
    pub_raw = priv.public_key().public_bytes(encoding=Encoding.Raw, format=PublicFormat.Raw)
    pub_b64 = base64.b64encode(pub_raw).decode("ascii")
    fingerprint = hashlib.sha256(pub_raw).hexdigest()[:16]
    return priv, pub_b64, fingerprint


def sign_canonical_request(
    privkey: Ed25519PrivateKey,
    *,
    method: str,
    path: str,
    raw_body: bytes,
    timestamp: int,
    nonce: str,
) -> str:
    body_sha = hashlib.sha256(raw_body).hexdigest()
    msg = f"{timestamp}\n{method.upper()}\n{path}\n{body_sha}\n{nonce}".encode()
    return base64.b64encode(privkey.sign(msg)).decode("ascii")


def _decrypt_x25519_envelope(
    envelope: Any, client_x25519_priv: X25519PrivateKey
) -> dict[str, Any]:
    if not isinstance(envelope, dict):
        raise RemoteBrainResponseError("异步加密回包信封格式非法")
    try:
        server_pub_bytes = base64.b64decode(
            str(envelope["ephemeral_server_pubkey_b64"]), validate=True
        )
        nonce = base64.b64decode(str(envelope["nonce_b64"]), validate=True)
        ciphertext = base64.b64decode(str(envelope["ciphertext_b64"]), validate=True)
        server_pub = X25519PublicKey.from_public_bytes(server_pub_bytes)
        shared = client_x25519_priv.exchange(server_pub)
        aes_key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=None,
            info=b"shangmao-brain-cloud-job-v1",
        ).derive(shared)
        plaintext = AESGCM(aes_key).decrypt(nonce, ciphertext, server_pub_bytes)
        parsed = json.loads(plaintext.decode("utf-8"))
    except Exception as exc:
        raise RemoteBrainResponseError(
            f"异步加密回包解密或解析失败: {type(exc).__name__}"
        ) from None
    if not isinstance(parsed, dict):
        raise RemoteBrainResponseError("异步加密回包解密结果非法")
    return parsed


@dataclass(frozen=True)
class RemoteBrainCredentials:
    base_url: str
    instance_id: str
    key_path: Path


class RemoteBrainClient:
    """面向 RemoteBrainContract v1 的安全客户端（同步 / 加密异步 / 诊断 / 能力发现）。"""

    def __init__(
        self,
        *,
        tenant_id: str,
        config_dir: Path | None = None,
        credentials: RemoteBrainCredentials | None = None,
        http_client: httpx.Client | None = None,
        timeout_seconds: float = 20.0,
        async_poll_timeout_seconds: float | None = None,
    ) -> None:
        self._tenant_id = tenant_id
        self._config_dir = config_dir
        self._creds = credentials
        self._external_client = http_client
        self._timeout = timeout_seconds
        if async_poll_timeout_seconds is None:
            raw_pt = os.environ.get("SMB_REMOTE_BRAIN_POLL_TIMEOUT_SECONDS", "").strip()
            try:
                parsed_pt = float(raw_pt) if raw_pt else 30.0
                async_poll_timeout_seconds = parsed_pt if math.isfinite(parsed_pt) else 30.0
            except ValueError:
                async_poll_timeout_seconds = 30.0
        eff_pt = float(async_poll_timeout_seconds)
        self._async_poll_timeout = min(300.0, max(0.5, eff_pt if math.isfinite(eff_pt) else 30.0))

    @staticmethod
    def _parse_json_dict(resp: httpx.Response, label: str) -> dict[str, Any]:
        try:
            data = resp.json()
        except Exception:
            raise RemoteBrainResponseError(f"{label}返回非 JSON 响应") from None
        if not isinstance(data, dict):
            raise RemoteBrainResponseError(f"{label}返回结构非 JSON 对象")
        return dict(data)

    def _assert_egress_allowed(self) -> None:
        locked, reason = is_zero_egress_locked(self._tenant_id, self._config_dir)
        if locked:
            raise RemoteBrainOfflineError(reason)

    def _validated_target(self, base_url: str) -> tuple[str, str | None, str, int]:
        """出网前校验云端地址并固定解析 IP；仅真实出网（未注入 http_client）时强制 DNS 解析。"""
        try:
            return _validate_and_resolve_cloud_url(
                base_url, resolve_dns=self._external_client is None
            )
        except RemoteBrainUrlError as exc:
            raise RemoteBrainOfflineError(str(exc)) from exc

    def _validated_base_url(self, base_url: str) -> str:
        normalized, _, _, _ = self._validated_target(base_url)
        return normalized

    def _send(
        self,
        method: str,
        path: str,
        raw_body: bytes,
        *,
        signed: bool = True,
        extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        self._assert_egress_allowed()
        if self._creds is None or not self._creds.base_url:
            raise RemoteBrainOfflineError("尚未配置或激活云端智脑地址")
        base, pinned_ip, orig_host, orig_port = self._validated_target(self._creds.base_url)
        url = f"{base}{path}"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if extra_headers:
            headers.update(extra_headers)
        if signed:
            if not self._creds.instance_id:
                raise RemoteBrainOfflineError("尚未完成社区激活，缺少 instance_id")
            try:
                safe_key = validate_remote_brain_key_path(
                    self._creds.key_path, config_dir=self._config_dir
                )
            except RemoteBrainUrlError as exc:
                raise RemoteBrainOfflineError(str(exc)) from exc
            priv, _, _ = ensure_local_ed25519_keypair(safe_key)
            ts = int(time.time())
            nonce = secrets.token_hex(8)
            sig = sign_canonical_request(
                priv,
                method=method,
                path=path,
                raw_body=raw_body,
                timestamp=ts,
                nonce=nonce,
            )
            headers["X-SMB-Instance-Id"] = self._creds.instance_id
            headers["X-SMB-Timestamp"] = str(ts)
            headers["X-SMB-Nonce"] = nonce
            headers["X-SMB-Signature"] = sig

        try:
            if self._external_client is not None:
                return self._external_client.request(
                    method, url, content=raw_body, headers=headers, timeout=self._timeout
                )
            pinned_transport = (
                _RemoteBrainPinnedTransport(
                    pinned_ip=pinned_ip,
                    original_host=orig_host,
                    original_port=orig_port,
                )
                if pinned_ip is not None
                else None
            )
            with httpx.Client(
                timeout=self._timeout,
                follow_redirects=False,
                trust_env=False,
                transport=pinned_transport,
            ) as cli:
                return cli.request(method, url, content=raw_body, headers=headers)
        except RemoteBrainOfflineError:
            raise
        except Exception as exc:
            raise RemoteBrainOfflineError(f"云端智脑不可达，已自动回退本地模式: {exc}") from None

    def activate(
        self,
        *,
        base_url: str,
        activation_code: str,
        key_path: Path,
        instance_label: str = "dealer",
    ) -> dict[str, Any]:
        self._assert_egress_allowed()
        normalized_url = self._validated_base_url(base_url)
        try:
            safe_key = validate_remote_brain_key_path(key_path, config_dir=self._config_dir)
        except RemoteBrainUrlError as exc:
            raise RemoteBrainOfflineError(str(exc)) from exc
        _, pub_b64, fingerprint = ensure_local_ed25519_keypair(safe_key)
        payload = {
            "contract_version": "1.0",
            "activation_code": activation_code,
            "client_ed25519_pubkey_b64": pub_b64,
            "client_version": SHANGMAO_VERSION,
            "instance_label": instance_label,
        }
        raw = validate_remote_brain_outbound(payload, model_name="ActivateRequest")
        self._creds = RemoteBrainCredentials(
            base_url=normalized_url, instance_id="", key_path=key_path
        )
        resp = self._send("POST", "/v1/auth/activate", raw, signed=False)
        if resp.status_code != 200:
            raise RemoteBrainOfflineError(f"激活失败 (HTTP {resp.status_code})")
        data = self._parse_json_dict(resp, "云端激活")
        inst_id = str(data.get("instance_id") or "").strip()
        if not inst_id:
            raise RemoteBrainResponseError("云端激活缺少 instance_id")
        data["pubkey_fingerprint"] = fingerprint
        self._creds = RemoteBrainCredentials(
            base_url=normalized_url,
            instance_id=inst_id,
            key_path=key_path,
        )
        return data

    def get_capabilities(self) -> dict[str, Any]:
        resp = self._send("GET", "/v1/brain/capabilities", b"", signed=True)
        if resp.status_code != 200:
            raise RemoteBrainOfflineError(f"获取云端能力失败 (HTTP {resp.status_code})")
        return self._parse_json_dict(resp, "获取云端能力")

    def score_outlets(
        self,
        payload: dict[str, Any],
        *,
        anon_map: SessionAnonMap,
        force_async_encrypted: bool = False,
    ) -> dict[str, Any]:
        stores_count = len(payload.get("stores") or [])
        use_async = force_async_encrypted or stores_count > _SYNC_STORE_LIMIT

        if not use_async:
            raw = validate_remote_brain_outbound(
                payload, model_name="OutletScoringRequest", anon_map=anon_map
            )
            extra: dict[str, str] = {}
            wire_body = raw
            if len(raw) >= _GZIP_THRESHOLD_BYTES:
                wire_body = gzip.compress(raw)
                extra["Content-Encoding"] = "gzip"
            resp = self._send("POST", "/v1/brain/outlet-scoring", wire_body, extra_headers=extra)
            if resp.status_code != 200:
                raise RemoteBrainOfflineError(f"云端售点重算失败 (HTTP {resp.status_code})")
            return self._parse_json_dict(resp, "云端售点重算")

        # 大盘异步模式：临时生成 X25519 密钥对，云端内存队列仅保存密文
        ephemeral_priv = X25519PrivateKey.generate()
        ephemeral_pub_b64 = base64.b64encode(
            ephemeral_priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        ).decode("ascii")
        job_payload = {**payload, "result_encryption_pubkey_b64": ephemeral_pub_b64}
        raw = validate_remote_brain_outbound(
            job_payload, model_name="OutletScoringJobRequest", anon_map=anon_map
        )
        wire_body = gzip.compress(raw)
        submit = self._send(
            "POST",
            "/v1/brain/outlet-scoring/jobs",
            wire_body,
            extra_headers={"Content-Encoding": "gzip"},
        )
        if submit.status_code != 202:
            raise RemoteBrainOfflineError(f"提交异步售点作业失败 (HTTP {submit.status_code})")
        sdata = self._parse_json_dict(submit, "提交异步售点作业")
        job_id = str(sdata.get("job_id") or "").strip()
        if not job_id:
            raise RemoteBrainResponseError("异步售点作业缺少 job_id")

        deadline = time.monotonic() + self._async_poll_timeout
        backoff = 0.05 if self._external_client is not None else 0.2
        max_sleep = 0.05 if self._external_client is not None else 2.0
        while True:
            poll = self._send("GET", f"/v1/brain/outlet-scoring/jobs/{job_id}", b"")
            if poll.status_code != 200:
                raise RemoteBrainOfflineError(f"拉取异步作业结果失败 (HTTP {poll.status_code})")
            pdata = self._parse_json_dict(poll, "拉取异步作业结果")
            st = str(pdata.get("status") or "")
            if st == "completed":
                if pdata.get("encrypted_result") is not None:
                    return _decrypt_x25519_envelope(pdata["encrypted_result"], ephemeral_priv)
                if pdata.get("result") is not None:
                    raise RemoteBrainResponseError(
                        "异步售点作业强制要求 X25519 密文回包（encrypted_result），"
                        "拒绝明文 result 降级"
                    )
                raise RemoteBrainOfflineError("异步作业回包缺少加密结果体")
            if st == "failed":
                raise RemoteBrainOfflineError("异步售点作业在云端执行失败")
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            time.sleep(min(backoff, rem))
            backoff = min(max_sleep, backoff * 1.6)
        raise RemoteBrainOfflineError("异步售点作业轮询超时")

    def diagnose_expert(
        self,
        payload: dict[str, Any],
        *,
        anon_map: SessionAnonMap,
    ) -> dict[str, Any]:
        raw = validate_remote_brain_outbound(
            payload, model_name="ExpertDiagnosisRequest", anon_map=anon_map
        )
        resp = self._send("POST", "/v1/brain/expert-diagnosis", raw)
        if resp.status_code == 403:
            raise PermissionError("当前岗位无权调用该专家诊断")
        if resp.status_code != 200:
            raise RemoteBrainOfflineError(f"云端专家诊断失败 (HTTP {resp.status_code})")
        return self._parse_json_dict(resp, "云端专家诊断")
