"""驾驶舱静态资产唯一构建清单、HTML 防缓存注入与分级 409 版本门禁（v1.6.6）。

设计原则（经四轮 Claude Opus 红队对抗 PASS 定稿）：
1. 电脑版 `/cockpit`、手机版 `/cockpit/m` 与后端校验共享同一份构建清单
   `static/cockpit/cockpit_assets_manifest.json` 的全局 `build_hash`；
2. 零内联脚本（严守 `script-src 'self'` CSP）：通过 `<meta name="smb-cockpit-build">` 传版本，
   并在 HTML 响应中给 `/static/cockpit/*.js` 与 `*.css` 注入 `?v=<build_hash>`；
3. 旧版缓存 JS 缺 `X-Cockpit-Build` 或版本不匹配时：
   - `/api/workbench/advisor/chat` 绝不调用云端扣分，直接降级本机 0 积分回答并提示刷新；
   - 云端写/管理接口返回 `409 Conflict`（`client_assets_stale`）；
   - 只读接口与已付费结果拉取 `/api/workbench/advisor/cloud/jobs/{token}` 永不返回 409。
"""

from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from shangmao import __version__

STATIC_COCKPIT_DIR = Path(__file__).resolve().parent / "static" / "cockpit"
MANIFEST_FILENAME = "cockpit_assets_manifest.json"
MANIFEST_PATH = STATIC_COCKPIT_DIR / MANIFEST_FILENAME

COCKPIT_BUILD_HEADER = "X-Cockpit-Build"
COCKPIT_BUILD_EXPECTED_HEADER = "X-Cockpit-Build-Expected"
COCKPIT_ASSETS_STALE_HEADER = "X-Cockpit-Assets-Stale"
COCKPIT_HTML_CACHE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
}

_ASSET_ATTR_RE = re.compile(
    r'(?P<attr>\b(?:src|href)\s*=\s*")'
    r'(?P<path>/static/(?:cockpit|v2|radar|auth)/[^"?#]+\.(?:js|css))'
    r'(?P<q>\?[^"]*)?"',
    flags=re.IGNORECASE,
)
_HEAD_CLOSE_RE = re.compile(r"</head>", flags=re.IGNORECASE)
_BUILD_META_RE = re.compile(
    r'<meta\s+name="smb-cockpit-build"\s+content="[^"]*"\s*/?>',
    flags=re.IGNORECASE,
)


def compute_cockpit_assets_manifest(static_dir: Path | None = None) -> dict[str, Any]:
    """按排序后的驾驶舱/V2/雷达静态 JS/CSS 文件内容确定性计算唯一构建哈希与文件清单。"""
    base = static_dir or STATIC_COCKPIT_DIR
    files: dict[str, str] = {}
    master = hashlib.sha256()
    master.update(f"version:{__version__}\n".encode())
    for p in sorted(base.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in {".js", ".css"}:
            continue
        rel = p.relative_to(base).as_posix()
        digest = hashlib.sha256(p.read_bytes()).hexdigest()[:16]
        files[rel] = digest
        master.update(f"{rel}:{digest}\n".encode())
    # 默认清单同步纳入同级 v2/ 与 radar/ 静态脚本，保证任一页面改动都触发全局 build_hash 刷新
    if static_dir is None or base.resolve() == STATIC_COCKPIT_DIR.resolve():
        static_root = base.parent
        for extra_sub in ("v2", "radar"):
            sub_dir = static_root / extra_sub
            if not sub_dir.is_dir():
                continue
            for p in sorted(sub_dir.rglob("*")):
                if not p.is_file() or p.suffix.lower() not in {".js", ".css"}:
                    continue
                rel = f"../{extra_sub}/{p.relative_to(sub_dir).as_posix()}"
                digest = hashlib.sha256(p.read_bytes()).hexdigest()[:16]
                files[rel] = digest
                master.update(f"{rel}:{digest}\n".encode())
    return {
        "schema_version": "1",
        "version": __version__,
        "build_hash": master.hexdigest()[:16],
        "files": files,
    }


def write_cockpit_assets_manifest(static_dir: Path | None = None) -> dict[str, Any]:
    """生成并原子落盘唯一构建清单文件，供打包与静态门禁使用。"""
    base = static_dir or STATIC_COCKPIT_DIR
    manifest = compute_cockpit_assets_manifest(static_dir)
    target = base / MANIFEST_FILENAME
    target.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    get_cockpit_build_hash.cache_clear()
    return manifest


@lru_cache(maxsize=1)
def get_cockpit_build_hash() -> str:
    """读取唯一构建清单的全局 `build_hash`（进程内缓存，电脑版/手机版/后端校验严格同源）。"""
    if MANIFEST_PATH.is_file():
        try:
            data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
            bh = str(data.get("build_hash") or "").strip()
            if bh and len(bh) >= 8 and all(c in "0123456789abcdef" for c in bh.lower()):
                return bh
        except Exception:
            pass
    return str(compute_cockpit_assets_manifest()["build_hash"])


def clear_cockpit_build_hash_cache() -> None:
    get_cockpit_build_hash.cache_clear()


def is_cockpit_build_current(header_value: str | None) -> bool:
    """校验前端上报的 `X-Cockpit-Build` 是否严格等于当前唯一构建哈希。"""
    raw = str(header_value or "").strip()
    if not raw:
        return False
    return raw == get_cockpit_build_hash()


def inject_cockpit_asset_versions(html: str, *, build_hash: str | None = None) -> str:
    """向 `/cockpit` 与 `/cockpit/m` HTML 注入版本 meta 标签与 `?v=` 缓存版本号。"""
    bh = str(build_hash or get_cockpit_build_hash()).strip()
    meta_tag = f'  <meta name="smb-cockpit-build" content="{bh}">'
    if _BUILD_META_RE.search(html):
        rendered = _BUILD_META_RE.sub(meta_tag.strip(), html, count=1)
    elif _HEAD_CLOSE_RE.search(html):
        rendered = _HEAD_CLOSE_RE.sub(f"{meta_tag}\n</head>", html, count=1)
    else:
        rendered = f"{meta_tag}\n{html}"

    def _replace_asset(match: re.Match[str]) -> str:
        attr = match.group("attr")
        path = match.group("path")
        return f'{attr}{path}?v={bh}"'

    return _ASSET_ATTR_RE.sub(_replace_asset, rendered)


def build_stale_assets_http_exception(*, expected_build: str | None = None) -> HTTPException:
    """构造云端写/管理接口的标准 409 版本过期异常（携带期望版本头，前端可安全防循环刷新）。"""
    exp = str(expected_build or get_cockpit_build_hash()).strip()
    return HTTPException(
        status_code=409,
        detail={
            "code": "client_assets_stale",
            "expected_build": exp,
            "message": "检测到页面版本已更新，请刷新页面后再继续操作",
        },
        headers={
            "Cache-Control": "no-store",
            COCKPIT_ASSETS_STALE_HEADER: "1",
            COCKPIT_BUILD_EXPECTED_HEADER: exp,
        },
    )
