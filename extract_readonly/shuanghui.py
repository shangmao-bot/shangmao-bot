"""双汇云商授权会话只读取数。计划默认离线，执行只点报表查询和翻页。"""

from __future__ import annotations

import argparse
import calendar
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlparse

HOME = Path(__file__).resolve().parent
TYPES = (
    "brand",
    "product",
    "fees",
    "sales",
    "summary",
    "stock",
    "applications",
    "support",
    "pool",
    "movements",
    "purchases",
    "collections",
    "clearing",
)
DEFAULT = TYPES[: TYPES.index("movements")]


def month_span(value: str) -> tuple[date, date]:
    if not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", value):
        raise ValueError("月份格式应为 YYYY-MM")
    first = date.fromisoformat(value + "-01")
    return first, first.replace(day=calendar.monthrange(first.year, first.month)[1])


def plan(months: list[str], types: list[str]) -> list[tuple[str, str, str]]:
    if not months or not types or any(r not in TYPES for r in types):
        raise ValueError("缺少月份或报表类型未知")
    if len(set(months)) != len(months) or len(set(types)) != len(types):
        raise ValueError("重复月份或报表")
    jobs = []
    for month in months:
        start, end = month_span(month)
        for report in types:
            right = end
            while right >= start:
                left = max(start, right - timedelta(days=6)) if report == "sales" else start
                jobs.append((report, left.isoformat(), right.isoformat()))
                right = left - timedelta(days=1)
    return jobs


def make_directory(directory: Path) -> Path:
    """一批一目录，禁止覆写与写入仓库。"""
    path = directory.resolve()
    if path.is_relative_to(HOME.parent) or any((p / ".git").exists() for p in path.parents):
        raise ValueError("请使用代码仓之外的本机受保护目录")
    path.mkdir(parents=True, mode=0o700, exist_ok=False)
    return path


def ego_source(config: dict) -> str:
    driver = (HOME / "shuanghui_ego.mjs").read_text("utf-8")
    page = (HOME / "shuanghui_browser.js").read_text("utf-8")
    return driver.replace("/*__REPORT_CODE__*/", page).replace(
        "/*__CONFIG__*/null", json.dumps(config, ensure_ascii=True)
    )


def run_ego(config: dict) -> None:
    exe = shutil.which("ego-browser")
    if not exe:
        raise ValueError("找不到 ego-browser。请确认正常浏览器与 CLI 已安装")
    # 输出只允许本轮的日期、类型、行数与文件指纹。浏览器标题或错误上下文不转储。
    proc = subprocess.Popen(
        [exe, "nodejs"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    out, err = proc.communicate(ego_source(config).encode())
    if proc.returncode:
        safe = re.search(r"SHYS ([\u4e00-\u9fff， ]+)", (err + out).decode(errors="replace"))
        raise ValueError(safe.group(1) if safe else "取数中止，请检查授权窗口和报表权限")
    receipts = []
    for line in (out + b"\n" + err).decode(errors="replace").splitlines():
        if line.startswith("EGO_SHYS_RECEIPT:"):
            receipts.append(json.loads(line.split(":", 1)[1]))
    if len(receipts) != len(config["plan"]):
        raise ValueError("浏览器回执笔数不符")
    for receipt, job in zip(receipts, config["plan"], strict=True):
        path = Path(config["directory"]) / ("_".join(job) + ".json")
        if tuple(receipt[k] for k in ("report", "start", "end")) != tuple(job):
            raise ValueError("回执顺序或报表不符")
        if receipt.get("sha256") != hashlib.sha256(path.read_bytes()).hexdigest():
            raise ValueError("本地文件指纹不符")


def run_edge(config: dict) -> None:
    # Windows 可选。使用系统 Edge 的临时浏览器上下文，登录完全由用户完成。
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise ValueError("需预装 playwright 及 Microsoft Edge") from None
    source = (HOME / "shuanghui_browser.js").read_text("utf-8")
    scope = hashlib.sha256(
        json.dumps(
            [config["company"], config["affiliate"]], ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=False)
        ctx = browser.new_context(accept_downloads=False)
        ctx.new_page()
        try:
            input("请自行在新窗口打开可信的双汇入口并完成登录，只留目标账套，再按回车。")
            if len(ctx.pages) != 1:
                raise ValueError("请只保留目标窗口")
            page = ctx.pages[0]
            if urlparse(page.url).scheme != "https" and not config["existingHttp"]:
                raise ValueError("未允许使用现有 HTTP 会话")
            for report, start, end in config["plan"]:
                args = {k: config[k] for k in ("company", "affiliate")}
                args.update(report=report, start=start, end=end)
                data = page.evaluate("(" + source.strip() + ")", args)
                data["scope"] = scope
                path = Path(config["directory"]) / f"{report}_{start}_{end}.json"
                with path.open("x", encoding="utf-8") as stream:
                    json.dump(data, stream, ensure_ascii=False, separators=(",", ":"))
                    stream.flush()
                    os.fsync(stream.fileno())
        finally:
            browser.close()


def seal(path: Path, jobs: list[tuple[str, str, str]]) -> None:
    inventory = {}
    scope = None
    for job in jobs:
        name = "_".join(job) + ".json"
        raw = (path / name).read_bytes()
        doc = json.loads(raw)
        if not scope:
            scope = doc["scope"]
        if not re.fullmatch(r"[0-9a-f]{64}", scope) or doc["scope"] != scope:
            raise ValueError("不同账套禁止混批")
        if tuple(doc[k] for k in ("report", "start", "end")) != tuple(job):
            raise ValueError("取数回执不匹配")
        if doc["total"] != len(doc["rows"]) or doc["schema"] != "shys-projection-v1":
            raise ValueError("取数行数或版本不符")
        inventory[name] = hashlib.sha256(raw).hexdigest()
    with (path / "receipt.json").open("x", encoding="utf-8") as f:
        json.dump({"scope": scope, "files": inventory}, f, indent=2)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--months", nargs="+", required=True)
    parser.add_argument("--reports", nargs="+", choices=TYPES, default=list(DEFAULT))
    parser.add_argument("--out", type=Path)
    parser.add_argument("--browser", choices=("ego", "edge"), default="ego")
    parser.add_argument("--space")
    parser.add_argument("--tab")
    parser.add_argument("--with-linked", action="store_true", help="另核验联户的完整名称")
    parser.add_argument("--existing-http", action="store_true", help="仅限已授权原 HTTP 会话")
    parser.add_argument("--execute", action="store_true", help="不传本参数时只打印取数计划")
    args = parser.parse_args()
    jobs = plan(args.months, args.reports)
    if not args.execute:
        print(json.dumps(jobs, ensure_ascii=False))
        return
    if args.out is None:
        parser.error("执行需要新的 --out 目录")
    if args.browser == "ego" and (not args.space or not re.fullmatch(r"p[1-9]\d*", args.tab or "")):
        parser.error("需指定已获授权的 Ego 空间 --space 及 --tab pN")
    if any(month_span(m)[0] > date.today() for m in args.months):
        parser.error("不可查询未来月份")
    if any(month_span(m)[1] >= date.today() for m in args.months):
        print("警告：进行中的月份不是结账口径，禁止与已结账月份混作实绩。")
    company = input("当前账套完整名称（不输入账号或密码） ").strip()
    affiliate = input("同账套内获准的关联户全称 ").strip() if args.with_linked else ""
    if not company or company == affiliate or (args.with_linked and not affiliate):
        parser.error("账套标识不完整或重复")
    path = make_directory(args.out)
    config = {
        "company": company,
        "affiliate": affiliate,
        "directory": str(path),
        "space": args.space,
        "tab": args.tab,
        "plan": jobs,
        "existingHttp": args.existing_http,
    }
    (run_ego if args.browser == "ego" else run_edge)(config)
    seal(path, jobs)
    print(f"完成 {len(jobs)} 个只读批次，尚需对账。")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, FileExistsError) as exc:
        sys.exit("停止：" + ("目录已存在" if isinstance(exc, FileExistsError) else str(exc)))
    except Exception:
        sys.exit("取数未完成，请检查账套、浏览器和输出目录。无完整回执的批次不可入账。")
