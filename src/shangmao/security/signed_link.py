"""鉴权明细短链：HMAC 单次签名 + 短 TTL + 强制 32 字节密钥与 nonce（V21-WO-02 加固）。

群聊只出脱敏摘要；明细链接带签名，点开时由服务端按当前已认证身份
走 RLS 鉴权读取。签名只证明"链接未被篡改且未过期"，
不替代 RLS——越权用户打开链接也看不到数据。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from urllib.parse import urlencode

MIN_LINK_SECRET_BYTES = 32
_HEX_CHARS = frozenset("0123456789abcdef")


class LinkSecretNotConfiguredError(RuntimeError):
    """电子回单签名密钥缺失或强度不足（Fail-Closed）。"""


def _secret() -> bytes:
    name = os.environ.get("SMB_LINK_SECRET_ENV", "SMB_LINK_SECRET")
    value = os.environ.get(name)
    if not value:
        raise LinkSecretNotConfiguredError(f"签名密钥环境变量 {name} 未配置")
    raw = value.encode("utf-8")
    if len(raw) < MIN_LINK_SECRET_BYTES:
        raise LinkSecretNotConfiguredError(
            f"签名密钥 {name} 长度不足（当前 {len(raw)} 字节，"
            f"至少需要 {MIN_LINK_SECRET_BYTES} 字节）"
        )
    return raw


def sign_detail_link(base: str, doc_ref: str, *, ttl_seconds: int = 900) -> str:
    """生成带过期时间与 128-bit 随机 nonce 的签名链接。doc_ref 如 'sales_order:S-217'。"""
    exp = int(time.time()) + ttl_seconds
    nonce = secrets.token_hex(16)
    payload = f"{doc_ref}|{exp}|{nonce}"
    digest = hmac.new(_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    sig = f"{nonce}.{digest}"
    return f"{base}?{urlencode({'doc': doc_ref, 'exp': exp, 'sig': sig})}"


def verify_detail_link(doc_ref: str, exp: int, sig: str) -> bool:
    """校验签名与有效期。严格要求 <32位hex nonce>.<64位hex hmac>，拒绝旧版无 nonce 签名。"""
    try:
        if int(time.time()) > int(exp):
            return False
        nonce, separator, digest = sig.partition(".")
        if (
            not separator
            or len(nonce) != 32
            or len(digest) != 64
            or not all(c in _HEX_CHARS for c in nonce)
            or not all(c in _HEX_CHARS for c in digest)
        ):
            return False
        payload = f"{doc_ref}|{int(exp)}|{nonce}"
        expect = hmac.new(_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expect, digest)
    except Exception:
        return False
