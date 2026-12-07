"""Shared read-only HTTP guard, atomic 0600 JSON writer, and secret redaction helpers.

All ERP fetchers in `fetchers/` import these helpers to enforce:
1. Strict read-only guard before capturing or replaying HTTP requests to ERP backends;
2. Safe URL / host validation (blocking file://, javascript://, and cloud metadata IPs);
3. Atomic 0600 (O_NOFOLLOW) credential/session file persistence;
4. Deterministic secret redaction before printing error messages or logs.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets as _secrets
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qs, unquote, urlparse

BLOCKED_HTTP_METHODS = frozenset({"PUT", "PATCH", "DELETE"})
ALLOWED_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "POST"})

# Path / action verbs that indicate write/mutation operations on an ERP backend.
WRITE_VERB_TOKENS = frozenset(
    {
        "create",
        "add",
        "insert",
        "save",
        "update",
        "edit",
        "modify",
        "delete",
        "remove",
        "del",
        "audit",
        "approve",
        "reject",
        "submit",
        "cancel",
        "void",
        "settle",
        "pay",
        "refund",
        "transfer",
        "write",
        "upload",
        "send",
        "revoke",
        "reset",
        "destroy",
        "drop",
        "commit",
        "confirm",
        "saveorupdate",
        "batchsave",
        "batchupdate",
        "batchdelete",
    }
)

# Explicit safe read-only / auth tokens that may appear inside ERP read endpoints.
READONLY_SAFE_TOKENS = frozenset(
    {
        "query",
        "search",
        "list",
        "page",
        "get",
        "fetch",
        "read",
        "report",
        "export",
        "detail",
        "summary",
        "login",
        "auth",
        "reloginin",
        "checkauthcode",
        "validclouduser",
        "currentuser",
    }
)

_METADATA_HOSTS = frozenset(
    {
        "169.254.169.254",
        "169.254.170.2",
        "100.100.100.200",
        "metadata.google.internal",
        "metadata",
    }
)

_CAMEL_SPLIT_RE = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")


class ReadOnlyGuardError(RuntimeError):
    """Raised when a URL, host, or HTTP request violates read-only or SSRF safety rules."""


def _tokenize_identifier(text: str) -> list[str]:
    spaced = _CAMEL_SPLIT_RE.sub(r"\1_\2", text or "")
    return [tok for tok in _TOKEN_SPLIT_RE.split(spaced.lower()) if tok]


def validate_http_url(
    url: str,
    *,
    allowed_hosts: Iterable[str] | None = None,
    allow_http: bool = False,
) -> str:
    """Validate an ERP target URL against SSRF, dangerous schemes, and metadata IPs."""
    raw = (url or "").strip()
    if not raw:
        raise ReadOnlyGuardError("ERP URL 不能为空")
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("https", "http"):
        raise ReadOnlyGuardError(f"不允许的 URL 协议: {scheme or '(empty)'}（仅允许 https/http）")
    if scheme == "http" and not allow_http:
        raise ReadOnlyGuardError(f"出于传输安全要求，拒绝非 HTTPS 地址: {raw}")

    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ReadOnlyGuardError(f"URL 缺少有效主机名: {raw}")
    if host in _METADATA_HOSTS:
        raise ReadOnlyGuardError(f"安全拦截：禁止访问云元数据地址 {host}")
    try:
        ip = ipaddress.ip_address(host)
        ip_checks = [ip]
        if isinstance(ip, ipaddress.IPv6Address):
            if ip.ipv4_mapped is not None:
                ip_checks.append(ip.ipv4_mapped)
            if ip.sixtofour is not None:
                ip_checks.append(ip.sixtofour)
            if ip.teredo is not None:
                ip_checks.append(ip.teredo[1])
            # 拦截 IPv6 NAT64 (64:ff9b::/96 与 64:ff9b:1::/48) 包装的内网/元数据 IPv4
            if ip in ipaddress.ip_network("64:ff9b::/96") or ip in ipaddress.ip_network(
                "64:ff9b:1::/48"
            ):
                embedded_v4 = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
                ip_checks.append(embedded_v4)
        cgnat_net = ipaddress.ip_network("100.64.0.0/10")
        for check_ip in ip_checks:
            if (
                check_ip.is_link_local
                or check_ip.is_multicast
                or check_ip.is_unspecified
                or check_ip.is_reserved
                or (isinstance(check_ip, ipaddress.IPv4Address) and check_ip in cgnat_net)
            ):
                raise ReadOnlyGuardError(f"安全拦截：禁止访问受限网段地址 {host}")
    except ValueError:
        pass

    if allowed_hosts is not None:
        normalized_allowed = [h.strip().lower() for h in allowed_hosts if h and h.strip()]
        if normalized_allowed:
            matched = any(
                host == allowed or host.endswith(f".{allowed}") for allowed in normalized_allowed
            )
            if not matched:
                raise ReadOnlyGuardError(
                    f"安全拦截：目标域名 {host} 不在允许的 ERP 域名白名单内"
                )
    return raw


def is_readonly_request(
    url: str,
    method: str = "GET",
    *,
    allowed_hosts: Iterable[str] | None = None,
    allow_http: bool = False,
) -> tuple[bool, str]:
    """Return (allowed, reason) indicating whether an HTTP request is strictly read-only."""
    try:
        validate_http_url(url, allowed_hosts=allowed_hosts, allow_http=allow_http)
    except ReadOnlyGuardError as exc:
        return False, str(exc)

    verb = (method or "GET").strip().upper()
    if verb in BLOCKED_HTTP_METHODS or verb not in ALLOWED_HTTP_METHODS:
        return False, f"只读守卫拦截写方法 HTTP {verb}"

    parsed = urlparse(url)
    # 先迭代 URL 解码（拦截 /%64elete 或双重编码绕过），再拆词检查路径与全部查询参数
    decoded_path = parsed.path
    for _ in range(3):
        nxt = unquote(decoded_path)
        if nxt == decoded_path:
            break
        decoded_path = nxt
    tokens: list[str] = []
    raw_segments: list[str] = []
    for seg in decoded_path.split("/"):
        if seg:
            raw_segments.append(seg.lower())
            tokens.extend(_tokenize_identifier(seg))
    qs = parse_qs(parsed.query)
    for _param_name, vals in qs.items():
        for val in vals:
            dec_val = val
            for _ in range(3):
                nxt_v = unquote(dec_val)
                if nxt_v == dec_val:
                    break
                dec_val = nxt_v
            tokens.extend(_tokenize_identifier(dec_val))

    # 只要路径或参数命中任何写操作关键词（含小写复合前缀/后缀，如 saveorder / orderdelete）即拦截
    hit = next((tok for tok in tokens if tok in WRITE_VERB_TOKENS), None)
    if not hit:
        _compound_verbs = (
            "delete", "remove", "destroy", "truncate", "drop",
            "insert", "create", "update", "modify", "save",
            "submit", "approve", "audit", "cancel", "void", "write",
        )
        for seg_low in raw_segments:
            for verb_kw in _compound_verbs:
                if (
                    (seg_low.startswith(verb_kw) or seg_low.endswith(verb_kw))
                    and len(seg_low) > len(verb_kw)
                    and seg_low not in ("created", "updated", "deleted", "saved", "readonly")
                ):
                    hit = f"{verb_kw}({seg_low})"
                    break
            if hit:
                break
    if hit:
        return False, f"只读守卫拦截疑似写操作接口关键词 '{hit}'"

    return True, "ok"


def assert_readonly_request(
    url: str,
    method: str = "GET",
    *,
    allowed_hosts: Iterable[str] | None = None,
    allow_http: bool = False,
) -> None:
    """Raise ReadOnlyGuardError if the request is not provably read-only and host-safe."""
    ok, reason = is_readonly_request(
        url,
        method,
        allowed_hosts=allowed_hosts,
        allow_http=allow_http,
    )
    if not ok:
        raise ReadOnlyGuardError(f"{reason}（URL={url}）")


def write_secure_json(path: str | Path, payload: Any) -> None:
    """Atomically write JSON with 0600 permissions and O_NOFOLLOW protection."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent, 0o700)
    except OSError:
        pass
    if target.is_symlink():
        raise ReadOnlyGuardError(f"安全拦截：拒绝向符号链接写入凭据文件 {target}")

    tmp = target.with_name(f".{target.name}.{_secrets.token_hex(6)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def redact_secrets(text: str, secrets_list: Iterable[str]) -> str:
    """Replace any non-empty secret values in text with '***REDACTED***'."""
    out = str(text or "")
    for secret in secrets_list:
        s = str(secret or "")
        if len(s) >= 3:
            out = out.replace(s, "***REDACTED***")
    # Also redact Bearer tokens or JWT-like 3-segment strings if accidentally present.
    out = re.sub(
        r"Bearer\s+[A-Za-z0-9._\-]{16,}",
        "Bearer ***REDACTED***",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(
        r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}",
        "***JWT_REDACTED***",
        out,
    )
    return out
