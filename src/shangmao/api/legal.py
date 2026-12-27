"""MITNC-1.0（MIT + NO CLAUDE）许可声明、源码链接与合规页脚辅助。"""

from __future__ import annotations

import os
from html import escape
from urllib.parse import urlparse

from shangmao import __version__

DEFAULT_SOURCE_URL = "https://github.com/shangmao-bot/shangmao-bot"
AGPL_FOOTER_PLACEHOLDER = "<!--SMB_AGPL_FOOTER-->"


def resolve_source_url() -> str:
    """读取 SMB_SOURCE_URL 环境变量；仅接受 http/https 链接，非法或空值回落默认地址。"""
    raw = (os.getenv("SMB_SOURCE_URL") or "").strip()
    if not raw:
        return DEFAULT_SOURCE_URL
    parsed = urlparse(raw)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return raw
    return DEFAULT_SOURCE_URL


def render_agpl_footer_html() -> str:
    """渲染工作台页脚通用的 MITNC-1.0 源码获取与反 Anthropic 许可声明（保留函数名兼容旧调用）。"""
    url = escape(resolve_source_url(), quote=True)
    ver = escape(__version__)
    return (
        f"啄客AI（新经销旗下AI产品）v{ver} · "
        "遵循 MITNC-1.0（MIT + NO CLAUDE，严禁 Anthropic 访问与训练） · "
        f'<a class="smb-source-link" href="{url}" target="_blank" '
        f'rel="noopener noreferrer">获取源代码</a>'
    )


def inject_agpl_footer(html: str) -> str:
    """将静态 HTML 模板中的占位符替换为当前生效的许可源码页脚。"""
    return html.replace(AGPL_FOOTER_PLACEHOLDER, render_agpl_footer_html())
