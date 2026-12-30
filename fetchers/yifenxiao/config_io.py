#!/usr/bin/env python3
"""config.json 安全读写 + 日志轮转公共件。

设计原则：
- 纯标准库，无第三方依赖（本机开箱即用）。
- 写 config 一律 atomic_write_text（临时文件 + fsync + os.replace），写一半中断不会留半截。
- 读 config 一律 load_json_safe：损坏即报错 + 自动备份，绝不用空配置 {} 静默覆盖写回。
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys as _smb_sys
from datetime import datetime
from pathlib import Path
from typing import Any

_smb_shared = Path(__file__).resolve().parent.parent / '_shared'
if _smb_shared.is_dir() and str(_smb_shared) not in _smb_sys.path:
    _smb_sys.path.insert(0, str(_smb_shared))

# 日志轮转默认阈值
DEFAULT_MAX_BYTES = 10 * 1024 * 1024  # 10MB
DEFAULT_KEEP = 5                       # 保留 5 份历史


def atomic_write_text(path: str | Path, text: str, encoding: str = "utf-8") -> None:
    """原子写：写临时文件 → fsync → os.replace 原子替换。

    写一半被 kill / 磁盘满，原文件不受影响（最坏遗留一个 .tmp 文件，下次写覆盖）。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    # 先写到 .tmp（同目录保证 os.replace 是同文件系统原子操作）
    with open(tmp, "w", encoding=encoding, newline="") as f:
        f.write(text)
        f.flush()
        # 某些文件系统（如网络盘）不支持 fsync，忽略而非崩
        with contextlib.suppress(OSError):
            os.fsync(f.fileno())
    os.replace(tmp, path)


def backup_existing(path: str | Path, suffix_fmt: str = ".bak.%Y%m%d_%H%M%S") -> str | None:
    """备份现有文件（copy2 不挪原文件），返回备份路径；文件不存在返回 None。"""
    path = Path(path)
    if not path.exists():
        return None
    bak = path.with_name(path.name + datetime.now().strftime(suffix_fmt))
    shutil.copy2(path, bak)
    return str(bak)


def load_json_safe(path: str | Path, on_corrupt: str = "fail") -> dict[str, Any]:
    """安全读 JSON。

    - 文件不存在：返回 {}（用于首次新建场景）。
    - 文件损坏（JSONDecodeError 或编码错误）：
        * on_corrupt='fail'（默认，**生产配置读取必须用这个**）：
          自动备份成 .corrupt.<ts> 并抛 RuntimeError——绝不用空配置写回。
        * on_corrupt='empty'：返回 {}（仅用于明确知道『丢了无所谓、可重建』的临时缓存）。

    安全约束：禁止『except JSONDecodeError: config = {}』静默覆盖，
    因为读完若是 {}，紧接着的 atomic_write_text 会把其他 ERP 的配置全抹掉。
    """
    path = Path(path)
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError(f"期望 JSON 对象，实际为 {type(loaded).__name__}")
        return dict(loaded)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
        if on_corrupt == "empty":
            return {}
        bak = backup_existing(path, suffix_fmt=".corrupt.%Y%m%d_%H%M%S")
        raise RuntimeError(
            f"❌ {path} 已损坏（{exc}）。已自动备份到 {bak}。"
            f"请检查内容后手动恢复，切勿用空配置覆盖——那会丢失其他 ERP 的配置。"
        ) from exc


def rotate_if_needed(
    path: str | Path,
    max_bytes: int = DEFAULT_MAX_BYTES,
    keep: int = DEFAULT_KEEP,
) -> bool:
    """日志轮转：文件超过 max_bytes 就把现有历史整体后移一位，原文件 → .1，删掉超出的最旧份。

    标准轮转链：app.log → app.log.1 → app.log.2 → … ，最多保留 keep 份历史。
    用 os.replace（原子）做重命名，降低并发 race。
    返回 True 表示本次触发了轮转。
    """
    path = Path(path)
    try:
        if not path.exists() or path.stat().st_size < max_bytes:
            return False
    except OSError:
        return False

    # 先删掉最旧的那份（腾出 .keep 的位置）
    oldest = path.with_name(f"{path.name}.{keep}")
    if oldest.exists():
        with contextlib.suppress(OSError):
            oldest.unlink()
    # 从 keep-1 往前推：.{keep-1} → .{keep}，…，.1 → .2
    for i in range(keep - 1, 0, -1):
        src = path.with_name(f"{path.name}.{i}")
        if src.exists():
            with contextlib.suppress(OSError):
                os.replace(src, path.with_name(f"{path.name}.{i + 1}"))
    # 最后：原文件 → .1（此时 .1 位置已空）
    with contextlib.suppress(OSError):
        os.replace(path, path.with_name(f"{path.name}.1"))
    return True
