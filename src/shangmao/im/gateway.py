"""IM 网关抽象与幂等。

- 回调签名校验在适配器层完成；身份 (tenant, user, role) 只来自服务端绑定表；
- im_message_dedup(msg_id) 幂等防重：同一消息重放只处理一次；
- 自由留言入档后必发 1 行轻量回执（支持回复"改XX店"或"撤回"）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class InboundMessage:
    tenant_id: str
    channel: str          # wecom_app / wecom_bot
    msg_id: str
    from_user: str        # 企微 UserId（服务端已认证）
    text: str
    timestamp: str


@dataclass
class MessageReceipt:
    """1 行轻量回执：入档结果 + 可纠错指令。"""

    receipt_id: int
    text: str
    corrections: list[str] = field(default_factory=list)  # ["改XX店", "撤回"]


class IMGateway(Protocol):
    """IM 适配器协议。首期实现企微自建应用；机器人兜底。"""

    def verify_callback(self, signature: str, timestamp: str, nonce: str, body: str) -> bool: ...
    def send_text(self, tenant_id: str, to_user: str, text: str) -> None: ...
    def send_card(self, tenant_id: str, to_user: str, card: dict[str, Any]) -> None: ...


def dedup_check(session: Session, tenant: str, channel: str, msg_id: str) -> bool:
    """登记消息。返回 True = 新消息（应处理）；False = 重放（直接丢弃）。"""
    row = session.execute(
        text(
            "INSERT INTO im_message_dedup (tenant_id, channel, msg_id)"
            " VALUES (:t, :c, :m) ON CONFLICT (tenant_id, channel, msg_id) DO NOTHING"
            " RETURNING dedup_id"
        ),
        {"t": tenant, "c": channel, "m": msg_id},
    ).scalar()
    return row is not None


def build_note_receipt(receipt_id: int, customer_name: str | None) -> MessageReceipt:
    """自由留言入档的 1 行回执。"""
    target = customer_name or "（待指认门店）"
    return MessageReceipt(
        receipt_id=receipt_id,
        text=f"已记到 {target}。回复「改XX店」更正，回复「撤回」撤销。",
        corrections=["改XX店", "撤回"],
    )


class InMemoryAdapter:
    """测试/开发用内存适配器：不发网络请求，记录全部外发消息。"""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def verify_callback(self, signature: str, timestamp: str, nonce: str, body: str) -> bool:
        return True

    def send_text(self, tenant_id: str, to_user: str, text: str) -> None:
        self.sent.append({"tenant_id": tenant_id, "to": to_user, "kind": "text", "text": text})

    def send_card(self, tenant_id: str, to_user: str, card: dict[str, Any]) -> None:
        self.sent.append({"tenant_id": tenant_id, "to": to_user, "kind": "card", "card": card})
