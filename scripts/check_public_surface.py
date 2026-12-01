"""Scan the files in a proposed public release. Output locations, never matched contents."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

# Store literal search rules as escapes so the checker can inspect its own source too.
RESTRICTED = (
    "\u5f15\u7528\u53d7\u9650",
    "\u8d75\u6ce2",
    "\u6ce2\u61cb",
    "\u6ee1\u5206\u4e07\u79d1",
    "\u6ee1\u5206DSCM",
    "\u676d\u5dde",
    "\u5f90\u5dde",
    "\u4e09\u4fca",
    "\u5c0f\u8c61\u638c\u67dc",
    "\u53cc\u9526",
    "\x2fUsers\x2f",
    "\x2fVolumes\x2f",
)
RESTRICTED_ICASE = (
    "\x7a\x68\x61\x6f\x62\x6f",
)
# 仅允许出现在指定公开文件中的已确认公开联系方式（其他文件仍按受限词严格拦截）
ALLOWED_EXACT_IN_FILE: dict[str, tuple[str, ...]] = {
    "SECURITY.md": ("\x7a\x68\x61\x6f\x62\x6f258@gmail.com",),
}
LOCAL_TOOLING = {".venv", ".mypy_cache", ".pytest_cache", ".ruff_cache", "__pycache__"}
PRIVATE_DIRS = {"private", "token_cache", "snapshots"}
AMOUNT_KEYS = ("amount", "cents", "revenue", "net_sales", "\u91d1\u989d", "\u51c0\u989d")


def report_has_amounts(value: object) -> bool:
    if isinstance(value, dict):
        return any(
            any(term in key.lower() for term in AMOUNT_KEYS) or report_has_amounts(item)
            for key, item in value.items()
        )
    return isinstance(value, list) and any(report_has_amounts(item) for item in value)


def _line_matches_restricted(
    line: str,
    terms: tuple[str, ...],
    icase_terms: tuple[str, ...],
    allowed_exact: tuple[str, ...] = (),
) -> bool:
    inspected = line
    for token in allowed_exact:
        inspected = inspected.replace(token, "")
    if any(term in inspected for term in terms):
        return True
    lowered = inspected.lower()
    return any(term in lowered for term in icase_terms)


def check(root: Path, extra_terms: list[str], *, strict_clean: bool = False) -> list[str]:
    findings: list[str] = []
    if not root.is_dir():
        return ["目录不存在"]
    terms = (*RESTRICTED, *extra_terms)
    icase_terms = tuple(t.lower() for t in RESTRICTED_ICASE)
    for directory, dirs, files in os.walk(root, followlinks=False):
        folder = Path(directory)
        for name in list(dirs):
            path = folder / name
            if name == ".git":
                dirs.remove(name)
            elif path.is_symlink() or name in PRIVATE_DIRS:
                findings.append(f"{path.relative_to(root)}：私有目录或符号链接")
                dirs.remove(name)
            elif name in LOCAL_TOOLING:
                if strict_clean:
                    findings.append(f"{path.relative_to(root)}：本地工具或缓存目录")
                dirs.remove(name)
        for name in sorted(files):
            path = folder / name
            relative = path.relative_to(root)
            if name == ".git":  # A linked worktree stores its Git metadata here.
                continue
            if (path.is_symlink() or name == ".env" or name.startswith(".env.")
                    or path.suffix.lower() in {".csv", ".xlsx", ".wav", ".m4a", ".mp3"}):
                findings.append(f"{relative}：发布包不接收此类本机资料")
                continue
            data = path.read_bytes()
            try:
                content = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                findings.append(f"{relative}：非 UTF-8 文件，公开前需单独确认")
                continue
            allowed_for_file = ALLOWED_EXACT_IN_FILE.get(relative.as_posix(), ())
            hits = [
                str(n)
                for n, line in enumerate(content.splitlines(), 1)
                if _line_matches_restricted(line, terms, icase_terms, allowed_for_file)
            ]
            if hits or _line_matches_restricted(str(relative), terms, icase_terms):
                findings.append(f"{relative}：受限文字，行 {','.join(hits) or '文件名'}")
            if "reports" in relative.parts and path.suffix.lower() == ".json":
                try:
                    has_amounts = report_has_amounts(json.loads(content))
                except ValueError:
                    findings.append(f"{relative}：报告 JSON 无法解析")
                else:
                    if has_amounts:
                        findings.append(f"{relative}：报告含经营金额字段")
    return sorted(findings)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, nargs="?", default=Path.cwd())
    parser.add_argument("--deny-term", action="append", default=[], help="额外的客户关键词")
    parser.add_argument(
        "--strict-clean",
        action="store_true",
        help="严格检查发布候选树，同时拦截 .venv 与各类本地缓存目录",
    )
    args = parser.parse_args()
    problems = check(args.root, args.deny_term, strict_clean=args.strict_clean)
    for problem in problems:
        print(problem)
    print(f"公开面扫描：{len(problems)} 项需处理")
    raise SystemExit(bool(problems))
