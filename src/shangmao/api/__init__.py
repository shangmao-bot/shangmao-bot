"""FastAPI 路由：企微回调、鉴权明细页、导入与健康检查。

采用延迟导出 create_app，避免子模块（如 cockpit_schemas）被 CLI/更新器独立导入时触发
modules.spec <-> api.app <-> modules.catalog 循环依赖。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from shangmao.api.app import create_app

__all__ = ["create_app"]


def __getattr__(name: str) -> Any:
    if name == "create_app":
        from shangmao.api.app import create_app

        return create_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
