"""本机已授权网页只读表头与行数核验工具（独立于主应用，默认只校验不触网）。"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

PROBE_SCRIPT = Path(__file__).resolve().parent / "browser_view_probe.mjs"

ALLOWED_VENDOR_HOSTS: dict[str, tuple[str, ...]] = {
    "舟谱": ("portal.zhoupudata.com",),
    "勤策": ("cloud.region2.qince.com",),
    "拉卡拉": ("yxd.lakala.com", "xls.lakala.com"),
}

ALLOWLISTED_RECEIPT_KEYS = frozenset(
    {
        "recordedAt",
        "method",
        "spaceId",
        "rawRowsSaved",
        "observations",
        "skipped",
    }
)

VALID_PROBE_STATUSES = frozenset(
    {
        "ok",
        "zero_rows_filtered",
        "no_permission",
        "unauthorized",
        "missing_table",
        "wrong_space",
        "space_ended",
        "account_unverified",
        "account_mismatch",
    }
)


def classify_probe_status(observation: dict[str, Any]) -> str:
    """将探针结果规范归类为九态（含 account_unverified/account_mismatch）。"""
    diag = str(observation.get("diagnosticStatus") or "").strip()
    if diag in VALID_PROBE_STATUSES:
        return diag
    rows = observation.get("renderedPageRows")
    if rows is None:
        return "missing_table"
    return "ok" if int(rows) > 0 else "zero_rows_filtered"


def run_browser_probe(
    receipt_path: Path | None,
    *,
    space_id: int | None = None,
    list_spaces: bool = False,
    vendor: str | None = None,
    tab: str | None = None,
    account: str | None = None,
    skip_vendors: list[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """调用本机 ego-browser 对指定或可用已授权页面执行只读表头和行数统计，不抓取业务行或密码。"""
    if dry_run:
        return {
            "dry_run": True,
            "receipt_path": str(receipt_path) if receipt_path else None,
            "probe_script": str(PROBE_SCRIPT),
            "allowed_hosts": ALLOWED_VENDOR_HOSTS,
            "space_id": space_id,
            "list_spaces": list_spaces,
            "vendor": vendor,
            "tab": tab,
            "account": account,
            "skip_vendors": list(skip_vendors or []),
        }

    binary = shutil.which("ego-browser") or str(Path.home() / ".local" / "bin" / "ego-browser")
    if not Path(binary).exists() and not shutil.which("ego-browser"):
        raise FileNotFoundError("未找到 ego-browser，可执行前请先启动本机授权浏览器")

    receipt_str = ""
    if receipt_path is not None:
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        if receipt_path.exists():
            receipt_path.unlink()
        receipt_str = str(receipt_path)

    header = (
        f"const EGO_RECEIPT = {json.dumps(receipt_str, ensure_ascii=False)};\n"
        f"const LIST_SPACES = {json.dumps(bool(list_spaces))};\n"
        f"const TARGET_SPACE_ID = {json.dumps(space_id)};\n"
        f"const TARGET_VENDOR = {json.dumps(vendor, ensure_ascii=False)};\n"
        f"const TARGET_TAB = {json.dumps(tab, ensure_ascii=False)};\n"
        f"const EXPECTED_ACCOUNT = {json.dumps(account, ensure_ascii=False)};\n"
        f"const SKIP_VENDORS = {json.dumps(list(skip_vendors or []), ensure_ascii=False)};\n"
    )
    script = header + PROBE_SCRIPT.read_text(encoding="utf-8")
    proc = subprocess.run(
        [binary, "nodejs"],
        input=script,
        text=True,
        capture_output=True,
        timeout=45,
        check=False,
    )
    if list_spaces and receipt_path is None:
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        for line in combined.splitlines():
            if "EGO_SPACES_JSON:" in line:
                return dict(json.loads(line.split("EGO_SPACES_JSON:", 1)[1]))
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"未能读取浏览器空间列表: {detail}")

    if proc.returncode != 0 or receipt_path is None or not receipt_path.is_file():
        detail = (proc.stdout or proc.stderr or "").strip()
        raise RuntimeError(
            f"只读浏览器核验未生成回执（请确认 --space 或先在浏览器完成授权）: {detail}"
        )
    os.chmod(receipt_path, 0o600)
    data = json.loads(receipt_path.read_text(encoding="utf-8"))
    if data.get("rawRowsSaved") is not False:
        raise ValueError("安全校验失败：回执不得保存原始业务行")
    return dict(data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="本机已授权网页只读表头核验（支持选空间/页签/账套，不存业务行）"
    )
    parser.add_argument("--receipt", type=Path, default=None, help="输出带时间戳回执 JSON 路径")
    parser.add_argument(
        "--space", type=int, default=None, help="指定 ego-browser 空间编号（--list-spaces 查看）"
    )
    parser.add_argument(
        "--list-spaces",
        action="store_true",
        help="列出当前本机浏览器空间及可读页签（不抢占空间）",
    )
    parser.add_argument(
        "--vendor", default=None, help="只探测指定系统（zhoupu/qince/lakala 或中文名）"
    )
    parser.add_argument("--tab", default=None, help="只探测指定页签索引或标题/URL 子串")
    parser.add_argument("--account", default=None, help="期望核对的网页企业/账套显示名")
    parser.add_argument(
        "--skip-vendor",
        action="append",
        default=[],
        help="需跳过的系统名称",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="只检查探针脚本、参数与域名白名单，不调用浏览器"
    )
    args = parser.parse_args(argv)
    if not args.list_spaces and args.receipt is None:
        parser.error("非 --list-spaces 模式必须传 --receipt <路径>")
    try:
        res = run_browser_probe(
            args.receipt,
            space_id=args.space,
            list_spaces=args.list_spaces,
            vendor=args.vendor,
            tab=args.tab,
            account=args.account,
            skip_vendors=args.skip_vendor,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        print(f"FAIL  {exc}", file=sys.stderr)
        return 2
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
