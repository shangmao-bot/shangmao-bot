"""受控语义查询层：白名单模板 + 口语实体消歧 + 口径回显。"""

from shangmao.semantic.entity_resolver import (
    Ambiguous,
    NotFound,
    Resolved,
    resolve_customer,
)
from shangmao.semantic.footnote import caliber_footnote
from shangmao.semantic.registry import REGISTRY, QueryTemplate, run_query

__all__ = [
    "REGISTRY",
    "Ambiguous",
    "NotFound",
    "QueryTemplate",
    "Resolved",
    "caliber_footnote",
    "resolve_customer",
    "run_query",
]
