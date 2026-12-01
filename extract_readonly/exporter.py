"""只读导出执行器（骨架）。

流程：guard 校验 -> GET -> 脱敏字段 -> 单向落盘 CSV/JSON。
dry-run 模式不发任何网络请求，只打印将要请求的端点清单。

凭据纪律：base_url 与鉴权头只从环境变量名引用；本模块永不打印、永不落盘凭据值。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

if __package__:
    from .whitelist import WhitelistGuard, default_guard
else:  # 允许 `python extract_readonly/exporter.py` 直接跑
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from whitelist import WhitelistGuard, default_guard


@dataclass(frozen=True)
class ExportTask:
    """一次只读导出：白名单内的一个查询端点 + 查询参数。"""

    path: str
    params: dict[str, str] = field(default_factory=dict)
    out_name: str = "export"


def build_url(base_url: str, task: ExportTask) -> str:
    query = urlencode(task.params)
    return f"{base_url.rstrip('/')}{task.path}" + (f"?{query}" if query else "")


def mask_record(record: dict[str, object], deny_fields: set[str]) -> dict[str, object]:
    """出盘前剥离敏感字段。deny_fields 命中即剔除，不做可逆变形。"""
    return {k: v for k, v in record.items() if k not in deny_fields}


def run_export(
    base_url: str,
    tasks: list[ExportTask],
    out_dir: Path,
    *,
    guard: WhitelistGuard | None = None,
    dry_run: bool = True,
) -> int:
    """执行导出。dry_run=True（默认）不发请求，返回 0 表示端点全部通过白名单。"""
    guard = guard or default_guard()
    planned: list[str] = []
    for task in tasks:
        url = build_url(base_url, task)
        path = guard.guard("GET", url)  # 拦截即抛异常，进程失败，绝不放行
        planned.append(path)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    manifest = {
        "created_at": stamp,
        "dry_run": dry_run,
        "endpoints": planned,
        "credential_ref": "env-only (值不落盘)",
    }

    if dry_run:
        print("[dry-run] 以下端点全部通过白名单，真实执行时将逐一 GET：")
        for p in planned:
            print(f"  GET {p}")
        print("[dry-run] 未发送任何网络请求，未触碰任何生产系统。")
        return 0

    # 真实执行留给 WO-08 探针实测之后：此处刻意不实现网络发送，
    # 防止骨架阶段被误用于生产。
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"manifest_{stamp}.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    raise NotImplementedError(
        "骨架阶段不实现真实网络导出；待 WO-08 三探针实测签收后再启用"
    )


def _csv_demo_write(out_dir: Path, rows: list[dict[str, object]], name: str) -> Path:
    """脱敏 CSV 落盘工具（供将来真实导出复用，当前仅供测试）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / name
    with target.open("w", newline="", encoding="utf-8") as fh:
        if rows:
            writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读导出骨架（默认 dry-run，不触碰生产）")
    parser.add_argument("--base-url", default=os.environ.get("SMB_ERP_BASE_URL", ""))
    parser.add_argument("--out-dir", type=Path, default=Path("private/snapshots"))
    parser.add_argument("--real", action="store_true", help="真实执行（骨架阶段禁用）")
    args = parser.parse_args(argv)

    if not args.base_url:
        # dry-run 也允许无 base_url：端点校验不依赖主机名
        args.base_url = "https://example.invalid"
    tasks = [ExportTask(path=e.path_prefix, out_name="demo") for e in default_guard().entries]
    return run_export(args.base_url, tasks, args.out_dir, dry_run=not args.real)


if __name__ == "__main__":
    raise SystemExit(main())
