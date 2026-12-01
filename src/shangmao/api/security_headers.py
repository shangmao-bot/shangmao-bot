"""全局安全响应头与请求体大小上限 ASGI 中间件（V21-WO-02）。

采用原生 ASGI 中间件而非 BaseHTTPMiddleware，避免流式体缓冲异常，并同时校验
Content-Length 头与分块传输累计字节数，防止大包 DoS。
"""

from __future__ import annotations

import json
import os
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

DEFAULT_MAX_REQUEST_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB

# 零外链离线 CSP：严控脚本仅允许同源静态文件（无 unsafe-inline / unsafe-eval）
DEFAULT_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)

_HSTS_VALUE = b"max-age=31536000; includeSubDomains"

ASGIApp = Callable[
    [
        MutableMapping[str, Any],
        Callable[[], Awaitable[MutableMapping[str, Any]]],
        Callable[[MutableMapping[str, Any]], Awaitable[None]],
    ],
    Awaitable[None],
]


class _PayloadTooLargeError(Exception):
    """流式读取请求体超出 max_body_bytes 上限。"""


def resolve_max_body_bytes(explicit: int | None = None) -> int:
    if explicit is not None:
        return max(1024, int(explicit))
    raw = (os.getenv("SMB_MAX_REQUEST_BODY_BYTES") or "").strip()
    if not raw:
        return DEFAULT_MAX_REQUEST_BODY_BYTES
    try:
        parsed = int(raw)
    except ValueError:
        return DEFAULT_MAX_REQUEST_BODY_BYTES
    return max(1024, parsed)


def _is_https_request(scope: MutableMapping[str, Any]) -> bool:
    if str(scope.get("scheme") or "").lower() == "https":
        return True
    for k, v in scope.get("headers") or ():
        if k.lower() == b"x-forwarded-proto":
            first = v.decode("latin-1", errors="ignore").split(",", 1)[0].strip().lower()
            if first == "https":
                return True
    return False


def _inject_security_headers(
    raw_headers: list[tuple[bytes, bytes]],
    *,
    is_https: bool,
    csp: str,
) -> list[tuple[bytes, bytes]]:
    existing = {k.lower() for k, _ in raw_headers}
    headers = list(raw_headers)
    defaults: list[tuple[bytes, bytes]] = [
        (b"x-frame-options", b"DENY"),
        (b"x-content-type-options", b"nosniff"),
        (b"referrer-policy", b"same-origin"),
        (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
        (b"content-security-policy", csp.encode("ascii")),
    ]
    if is_https:
        defaults.append((b"strict-transport-security", _HSTS_VALUE))
    for key, val in defaults:
        if key not in existing:
            headers.append((key, val))
    return headers


class SecurityHeadersAndBodyLimitMiddleware:
    """为所有 HTTP 响应注入安全响应头，并对请求体施加字节上限。"""

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_body_bytes: int | None = None,
        csp: str = DEFAULT_CSP,
    ) -> None:
        self.app = app
        self._explicit_max_body = max_body_bytes
        self._csp = csp

    async def _send_413(
        self,
        send: Callable[[MutableMapping[str, Any]], Awaitable[None]],
        *,
        is_https: bool,
        limit: int,
    ) -> None:
        payload = json.dumps(
            {"detail": f"请求体超过大小上限（最大允许 {limit} 字节）"},
            ensure_ascii=False,
        ).encode("utf-8")
        headers = _inject_security_headers(
            [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(payload)).encode("ascii")),
                (b"cache-control", b"no-store"),
            ],
            is_https=is_https,
            csp=self._csp,
        )
        await send({"type": "http.response.start", "status": 413, "headers": headers})
        await send({"type": "http.response.body", "body": payload, "more_body": False})

    async def __call__(
        self,
        scope: MutableMapping[str, Any],
        receive: Callable[[], Awaitable[MutableMapping[str, Any]]],
        send: Callable[[MutableMapping[str, Any]], Awaitable[None]],
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        is_https = _is_https_request(scope)
        limit = resolve_max_body_bytes(self._explicit_max_body)

        # 1) 快速拒绝声明超过上限的 Content-Length
        for k, v in scope.get("headers") or ():
            if k.lower() == b"content-length":
                try:
                    declared = int(v.decode("ascii").strip())
                except ValueError:
                    declared = limit + 1
                if declared > limit or declared < 0:
                    await self._send_413(send, is_https=is_https, limit=limit)
                    return

        # 2) 流式请求体字节计数（防 chunked transfer 绕过 Content-Length）
        received_bytes = 0
        response_started = False

        async def limited_receive() -> MutableMapping[str, Any]:
            nonlocal received_bytes
            message = await receive()
            if message.get("type") == "http.request":
                chunk = message.get("body") or b""
                received_bytes += len(chunk)
                if received_bytes > limit:
                    raise _PayloadTooLargeError()
            return message

        async def wrapped_send(message: MutableMapping[str, Any]) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
                raw_headers = list(message.get("headers") or ())
                message = {
                    **message,
                    "headers": _inject_security_headers(
                        raw_headers, is_https=is_https, csp=self._csp
                    ),
                }
            await send(message)

        try:
            await self.app(scope, limited_receive, wrapped_send)
        except _PayloadTooLargeError:
            if not response_started:
                await self._send_413(send, is_https=is_https, limit=limit)
