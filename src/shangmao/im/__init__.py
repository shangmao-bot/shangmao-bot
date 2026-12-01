"""抽象 IMGateway + 企微适配器 + 消息幂等去重。"""

from shangmao.im.gateway import (
    IMGateway,
    InboundMessage,
    InMemoryAdapter,
    MessageReceipt,
    dedup_check,
)

__all__ = ["IMGateway", "InMemoryAdapter", "InboundMessage", "MessageReceipt", "dedup_check"]
