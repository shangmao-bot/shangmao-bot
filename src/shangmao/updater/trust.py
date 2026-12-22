"""Ed25519 数字签名校验与受信任公钥库（Fail-Closed，V21-WO-07）。

说明：
- 公开版仅依赖本模块执行只读验签，不内置任何私钥；
- 内置官方发布公钥（对应离线冷存签发私钥 `official-v21-2026`，私钥绝不入库）；
- 支持通过环境变量 SMB_EXTRA_TRUSTED_PUBKEY 扩展企业私有看板源公钥（支持单把 base64 或
  `key_id:base64` 逗号分隔列表），所有验签失败一律 Fail-Closed 拒绝。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from typing import Any, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

# 官方默认发布公钥（32 字节原始 Ed25519 公钥的 Base64 编码；私钥绝不入库）
OFFICIAL_DEFAULT_KEY_ID = "official-v21-2026"
# 官方专家会员订阅票据专用验签公钥（仅公开验签公钥，私钥离线冷存绝不入库）
OFFICIAL_MEMBERSHIP_KEY_ID = "zkm-member-2026"
OFFICIAL_TRUSTED_PUBKEYS: dict[str, str] = {
    OFFICIAL_DEFAULT_KEY_ID: "XCIPhLRmKVq0mF0OXZkzgzA7OQ0PK99V/fIQVbv3H2k=",
    # 新经销云端专家智囊团渠道清单验签公钥（仅公开验签公钥，私钥离线保管）
    "xjx-ext-bundle-2026": "uKqYfVdRgXeYOM5JfmAxVXs5ryNIXG804Wrb2DZWWmg=",
    OFFICIAL_MEMBERSHIP_KEY_ID: "w1szyLiU8USql5EBb2LTKSbuSE1EH3Gg1M6a/F5dzRc=",
}

KeyPurpose = Literal[
    "board_pack", "channel_manifest", "membership_ticket", "cognition_bundle"
]

# 内置官方公钥的用途白名单：不同信任根按用途物理隔离，避免跨用途混签/越权验签
OFFICIAL_KEY_PURPOSES: dict[str, frozenset[str]] = {
    OFFICIAL_DEFAULT_KEY_ID: frozenset({"board_pack", "channel_manifest"}),
    "xjx-ext-bundle-2026": frozenset({"cognition_bundle", "channel_manifest"}),
    OFFICIAL_MEMBERSHIP_KEY_ID: frozenset({"membership_ticket"}),
}


class SignatureVerificationError(ValueError):
    """Ed25519 签名校验或公钥配置异常（Fail-Closed）。"""


def canonical_json_bytes(payload: Any) -> bytes:
    """将 JSON 对象归一化为确定性 UTF-8 字节串，供签名与验签共用。"""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _decode_raw_key(raw_b64: str, *, expected_len: int, label: str) -> bytes:
    cleaned = (raw_b64 or "").strip()
    if not cleaned:
        raise SignatureVerificationError(f"{label}不能为空")
    try:
        raw = base64.b64decode(cleaned.encode("ascii"), validate=True)
    except Exception as exc:
        raise SignatureVerificationError(f"{label} Base64 格式非法：{exc}") from None
    if len(raw) != expected_len:
        raise SignatureVerificationError(
            f"{label}长度非法（期望 {expected_len} 字节，实际 {len(raw)} 字节）"
        )
    return raw


def parse_extra_trusted_pubkeys(raw_env: str | None = None) -> dict[str, str]:
    """解析 SMB_EXTRA_TRUSTED_PUBKEY 环境变量中的附加受信任公钥。

    支持两种格式（逗号分隔）：
    - `custom-key-1:<base64_32B_pubkey>`
    - `<base64_32B_pubkey>`（自动分配 `extra-0` / `extra-1` 标识）
    """
    source = os.getenv("SMB_EXTRA_TRUSTED_PUBKEY", "") if raw_env is None else raw_env
    out: dict[str, str] = {}
    idx = 0
    for item in (source or "").split(","):
        token = item.strip()
        if not token:
            continue
        if ":" in token:
            key_id, _, b64 = token.partition(":")
            key_id = key_id.strip()
            b64 = b64.strip()
        else:
            key_id = f"extra-{idx}"
            b64 = token
            idx += 1
        if not key_id:
            continue
        # 严格校验公钥合法性，防止误填静默忽略
        _decode_raw_key(b64, expected_len=32, label=f"附加公钥({key_id})")
        out[key_id] = b64
    return out


def _official_keys_for_purpose(purpose: KeyPurpose | None) -> dict[str, str]:
    if purpose is None:
        # 显式白名单：默认用途仅放行非会员类官方公钥，防敏感根外溢
        default_purposes = frozenset({"board_pack", "channel_manifest", "cognition_bundle"})
        return {
            kid: b64
            for kid, b64 in OFFICIAL_TRUSTED_PUBKEYS.items()
            if OFFICIAL_KEY_PURPOSES.get(kid, frozenset()) & default_purposes
        }
    return {
        kid: b64
        for kid, b64 in OFFICIAL_TRUSTED_PUBKEYS.items()
        if purpose in OFFICIAL_KEY_PURPOSES.get(kid, frozenset())
    }


def resolve_trusted_pubkeys(
    extra_pubkeys: dict[str, str] | None = None,
    *,
    purpose: KeyPurpose | None = None,
    allow_extra_env: bool = True,
) -> dict[str, str]:
    """按用途解析受信任公钥（物理隔离，严禁覆写官方内置 key_id）。

    铁律：`purpose == "membership_ticket"` 时强制忽略 `SMB_EXTRA_TRUSTED_PUBKEY` 与
    `extra_pubkeys`，只返回官方会员票据专用公钥，彻底封堵自签 `zkm1` 票据。
    """
    merged = _official_keys_for_purpose(purpose)
    if purpose == "membership_ticket":
        return merged
    if allow_extra_env:
        for kid, b64 in parse_extra_trusted_pubkeys().items():
            if kid in OFFICIAL_TRUSTED_PUBKEYS:
                if b64.strip() != OFFICIAL_TRUSTED_PUBKEYS[kid]:
                    raise SignatureVerificationError(
                        f"禁止通过环境变量覆写官方内置签名公钥标识：{kid}"
                    )
                # 不得借同值登记绕过用途隔离，把非本用途官方公钥重新放回信任集合
                continue
            merged[kid] = b64.strip()
    if extra_pubkeys:
        for kid, b64 in extra_pubkeys.items():
            cleaned_kid = (kid or "").strip()
            if cleaned_kid and b64:
                cleaned_b64 = b64.strip()
                _decode_raw_key(cleaned_b64, expected_len=32, label=f"源公钥({cleaned_kid})")
                if cleaned_kid in OFFICIAL_TRUSTED_PUBKEYS:
                    if cleaned_b64 != OFFICIAL_TRUSTED_PUBKEYS[cleaned_kid]:
                        raise SignatureVerificationError(
                            f"禁止通过外部更新源覆写官方内置签名公钥标识：{cleaned_kid}"
                        )
                    continue
                merged[cleaned_kid] = cleaned_b64
    return merged


def verify_ed25519_signature(
    payload_bytes: bytes,
    signature_b64: str,
    *,
    key_id: str,
    extra_pubkeys: dict[str, str] | None = None,
    purpose: KeyPurpose | None = None,
    allow_extra_env: bool = True,
) -> str:
    """校验 payload_bytes 的 Ed25519 签名；验签通过返回命中公钥 ID，失败一律抛异常。"""
    cleaned_kid = (key_id or "").strip()
    if not cleaned_kid:
        raise SignatureVerificationError("缺少签名公钥标识（key_id）")
    trusted = resolve_trusted_pubkeys(
        extra_pubkeys, purpose=purpose, allow_extra_env=allow_extra_env
    )
    pub_b64 = trusted.get(cleaned_kid)
    if not pub_b64:
        raise SignatureVerificationError(
            f"未知或不受信任的签名公钥标识：{cleaned_kid}（如需信任企业私有源，"
            "请通过 SMB_EXTRA_TRUSTED_PUBKEY 或更新源配置显式登记公钥）"
        )
    pub_raw = _decode_raw_key(pub_b64, expected_len=32, label=f"受信任公钥({cleaned_kid})")
    sig_raw = _decode_raw_key(signature_b64, expected_len=64, label="Ed25519 签名")
    try:
        pub = Ed25519PublicKey.from_public_bytes(pub_raw)
        pub.verify(sig_raw, payload_bytes)
    except (InvalidSignature, ValueError):
        raise SignatureVerificationError(
            f"Ed25519 签名校验失败（key_id={cleaned_kid}），已拒绝加载以防篡改"
        ) from None
    return cleaned_kid


def generate_ed25519_keypair() -> tuple[str, str]:
    """生成一对 Ed25519 原始密钥，返回 (private_key_b64, public_key_b64)。"""
    priv = Ed25519PrivateKey.generate()
    priv_raw = priv.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    pub_raw = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return (
        base64.b64encode(priv_raw).decode("ascii"),
        base64.b64encode(pub_raw).decode("ascii"),
    )


def sign_ed25519(payload_bytes: bytes, private_key_b64: str) -> str:
    """使用 32 字节 Ed25519 原始私钥签名，返回 64 字节 Base64 签名。"""
    priv_raw = _decode_raw_key(private_key_b64, expected_len=32, label="Ed25519 私钥")
    priv = Ed25519PrivateKey.from_private_bytes(priv_raw)
    sig = priv.sign(payload_bytes)
    return base64.b64encode(sig).decode("ascii")
