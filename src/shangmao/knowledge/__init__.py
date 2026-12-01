"""三层知识与证据引擎：个人库 -> (5秒确认卡) -> 公司客户档案 -> 保守订单关联。"""

from shangmao.knowledge.confirmation import (
    confirm_matter,
    create_matter,
    reject_matter,
)
from shangmao.knowledge.order_linker import LinkOutcome, link_matter_to_orders
from shangmao.knowledge.personal_kb import add_record, list_own_records

__all__ = [
    "LinkOutcome",
    "add_record",
    "confirm_matter",
    "create_matter",
    "link_matter_to_orders",
    "list_own_records",
    "reject_matter",
]
