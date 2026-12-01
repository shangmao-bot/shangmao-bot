"""只读导出端点白名单。

任何请求在发出前必须过 guard_request：
- 非 GET 方法一律拒绝（POST/PUT/PATCH/DELETE 等写操作零放行）；
- URL 路径不在白名单前缀内一律拒绝；
- 命中写操作关键词路径（新增/修改/审核/提交语义）一律拒绝——
  即使将来有人误把它们加进白名单，这一层仍然拦得住。

白名单按"方法 + 路径前缀"声明，路径参数（单据号、日期）不参与匹配。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse


class WriteOperationBlocked(PermissionError):
    """试图发出写请求时抛出。这是安全拦截，不是可恢复错误。"""


class EndpointNotWhitelisted(PermissionError):
    """端点不在只读白名单内。"""


# 写操作关键词：出现在路径里即拒绝，优先级高于白名单。
# 覆盖拉卡拉类 B2B 后台常见的新增/修改/审核/提交/删除语义。
_WRITE_KEYWORDS = re.compile(
    r"(create|add|save|update|modify|edit|delete|remove|audit|approve|submit"
    r"|confirm|post|push|upload|import|sync|write|exec|action"
    r"|新增|添加|修改|编辑|删除|审核|审批|提交|确认|上传|导入|同步)",
    re.IGNORECASE,
)

_READ_PREFIX = re.compile(
    r"^(get|list|query|search|find|fetch|export|report|detail)", re.IGNORECASE
)


@dataclass(frozen=True)
class WhitelistEntry:
    """一条只读端点声明。path_prefix 必须以只读动词开头。"""

    path_prefix: str
    description: str

    def __post_init__(self) -> None:
        if not self.path_prefix.startswith("/"):
            raise ValueError("path_prefix 必须以 / 开头")
        if _WRITE_KEYWORDS.search(self.path_prefix):
            raise ValueError(f"白名单端点含写操作关键词，拒绝登记: {self.path_prefix}")
        tail = self.path_prefix.strip("/").split("/", 1)[-1]
        if not _READ_PREFIX.match(tail):
            raise ValueError(f"白名单端点须以只读动词开头(get/list/query/...): {self.path_prefix}")


class WhitelistGuard:
    """请求守门员：先登记白名单，再逐请求放行。"""

    def __init__(self, entries: list[WhitelistEntry]) -> None:
        if not entries:
            raise ValueError("白名单不能为空：没有显式登记的端点就一个都不许碰")
        self._entries = tuple(entries)

    @property
    def entries(self) -> tuple[WhitelistEntry, ...]:
        return self._entries

    def guard(self, method: str, url: str) -> str:
        """校验一个请求。通过时返回规范化路径，否则抛权限错误。"""
        if method.upper() != "GET":
            raise WriteOperationBlocked(f"只读导出严禁非 GET 方法: {method.upper()}")
        path = urlparse(url).path or "/"
        if _WRITE_KEYWORDS.search(path):
            raise WriteOperationBlocked(f"路径含写操作关键词，硬拦截: {path}")
        for entry in self._entries:
            if path == entry.path_prefix or path.startswith(entry.path_prefix.rstrip("/") + "/"):
                return path
        raise EndpointNotWhitelisted(f"端点不在只读白名单内: {path}")


def default_guard() -> WhitelistGuard:
    """骨架默认白名单：仅示意，真实端点必须等 WO-08 探针实测后逐个登记。"""
    return WhitelistGuard(
        [
            WhitelistEntry("/api/report/list", "报表列表查询"),
            WhitelistEntry("/api/report/detail", "报表明细查询"),
        ]
    )
