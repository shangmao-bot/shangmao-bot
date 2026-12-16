"""企微自建应用适配器（验签 + AES-256-CBC 回调解密 + corp_id 校验）。

验签：企微回调在 URL 上带 msg_signature/timestamp/nonce，
签名 = sha1(sort(token, timestamp, nonce, encrypt_msg))。token 只从环境变量来。
解密：按企微官方 AES-256-CBC（32 字节 PKCS#7 填充、16 字节随机前缀 + 4 字节大端长度 +
明文 XML/JSON + corp_id）离线解密，严格比对 corp_id，禁止 XML 外部实体注入。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import struct
from typing import Any
from xml.etree import ElementTree as ET

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_XML_FORBIDDEN_RE = re.compile(r"<!(?:DOCTYPE|ENTITY)", re.IGNORECASE)


def decrypt_wecom_callback(
    encrypt_msg: str,
    *,
    encoding_aes_key: str,
    corp_id: str,
) -> dict[str, str]:
    """按企微自建应用规范解密 encrypt_msg 并提取 msg_id/from_user/text/corp_id。"""
    key_b64 = str(encoding_aes_key or "").strip()
    expected_corp = str(corp_id or "").strip()
    if len(key_b64) != 43 or not expected_corp:
        raise ValueError("企微解密配置不完整（需 43 位 EncodingAESKey 与非空 corp_id）")
    aes_key = base64.b64decode(key_b64 + "=")
    if len(aes_key) != 32:
        raise ValueError("EncodingAESKey 长度无效")
    ciphertext = base64.b64decode(str(encrypt_msg or "").strip())
    if not ciphertext or len(ciphertext) % 16 != 0:
        raise ValueError("企微回调密文长度无效")

    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(aes_key[:16]))
    dec = cipher.decryptor()
    padded = dec.update(ciphertext) + dec.finalize()
    pad_len = padded[-1]
    if pad_len < 1 or pad_len > 32 or pad_len > len(padded):
        raise ValueError("企微回调 PKCS#7 填充无效")
    if padded[-pad_len:] != bytes([pad_len]) * pad_len:
        raise ValueError("企微回调填充校验失败")
    plain = padded[:-pad_len]
    if len(plain) < 20:
        raise ValueError("企微回调明文长度不足")
    msg_len = struct.unpack("!I", plain[16:20])[0]
    if 20 + msg_len > len(plain):
        raise ValueError("企微回调消息长度越界")
    raw_msg = plain[20 : 20 + msg_len].decode("utf-8")
    trailing_corp = plain[20 + msg_len :].decode("utf-8")
    if not hmac.compare_digest(trailing_corp.encode("utf-8"), expected_corp.encode("utf-8")):
        raise ValueError("企微回调 corp_id 不匹配")

    stripped = raw_msg.strip()
    if stripped.startswith("{"):
        payload = json.loads(stripped)
        if not isinstance(payload, dict):
            raise ValueError("企微回调 JSON 结构无效")
        return {
            "msg_id": str(payload.get("msg_id") or payload.get("MsgId") or "").strip(),
            "from_user": str(payload.get("from_user") or payload.get("FromUserName") or "").strip(),
            "text": str(payload.get("text") or payload.get("Content") or ""),
            "corp_id": str(payload.get("corp_id") or expected_corp).strip(),
        }

    if _XML_FORBIDDEN_RE.search(stripped):
        raise ValueError("企微回调 XML 含禁止声明")
    root = ET.fromstring(stripped)
    return {
        "msg_id": (root.findtext("MsgId") or "").strip(),
        "from_user": (root.findtext("FromUserName") or "").strip(),
        "text": root.findtext("Content") or "",
        "corp_id": expected_corp,
    }


class WeComAppAdapter:
    """自建应用适配器。发送走网络（骨架期禁用）；验签与解密离线可用。"""

    def __init__(
        self,
        *,
        token_env: str = "SMB_WECOM_TOKEN",
        aes_key_env: str = "SMB_WECOM_ENCODING_AES_KEY",
        corp_id_env: str = "SMB_WECOM_CORP_ID",
    ) -> None:
        self._token_env = token_env
        self._aes_key_env = aes_key_env
        self._corp_id_env = corp_id_env

    def verify_callback(
        self, msg_signature: str, timestamp: str, nonce: str, encrypt_msg: str
    ) -> bool:
        token = os.environ.get(self._token_env, "")
        if not token:
            return False  # fail-closed：未配置 token 时一切回调拒收
        items = sorted([token, timestamp, nonce, encrypt_msg])
        digest = hashlib.sha1("".join(items).encode("utf-8")).hexdigest()
        return hmac.compare_digest(digest.encode(), msg_signature.encode())

    def decode_from_env(self, encrypt_msg: str) -> dict[str, str] | None:
        """若环境已配置 EncodingAESKey 与 CorpID 则真解密，否则返回 None（fail-closed）。"""
        aes_key = os.environ.get(self._aes_key_env, "").strip()
        corp_id = os.environ.get(self._corp_id_env, "").strip()
        if not aes_key or not corp_id:
            return None
        return decrypt_wecom_callback(encrypt_msg, encoding_aes_key=aes_key, corp_id=corp_id)

    def send_text(self, tenant_id: str, to_user: str, text: str) -> None:
        raise NotImplementedError("真实企微发送待 WO-08 探针签收后启用")

    def send_card(self, tenant_id: str, to_user: str, card: dict[str, Any]) -> None:
        raise NotImplementedError("真实企微发送待 WO-08 探针签收后启用")
