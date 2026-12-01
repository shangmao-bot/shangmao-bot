"""企微自建应用适配器（骨架：真验签，发送端点待 WO-08 实测后启用）。

验签：企微回调在 URL 上带 msg_signature/timestamp/nonce，
签名 = sha1(sort(token, timestamp, nonce, encrypt_msg))。token 只从环境变量来。
"""

from __future__ import annotations

import hashlib
import hmac
import os
from typing import Any


class WeComAppAdapter:
    """自建应用适配器。发送走网络（骨架期禁用）；验签离线可用。"""

    def __init__(self, *, token_env: str = "SMB_WECOM_TOKEN") -> None:
        self._token_env = token_env

    def verify_callback(
        self, msg_signature: str, timestamp: str, nonce: str, encrypt_msg: str
    ) -> bool:
        token = os.environ.get(self._token_env, "")
        if not token:
            return False  # fail-closed：未配置 token 时一切回调拒收
        items = sorted([token, timestamp, nonce, encrypt_msg])
        digest = hashlib.sha1("".join(items).encode("utf-8")).hexdigest()
        return hmac.compare_digest(digest.encode(), msg_signature.encode())

    def send_text(self, tenant_id: str, to_user: str, text: str) -> None:
        raise NotImplementedError("真实企微发送待 WO-08 探针签收后启用")

    def send_card(self, tenant_id: str, to_user: str, card: dict[str, Any]) -> None:
        raise NotImplementedError("真实企微发送待 WO-08 探针签收后启用")
