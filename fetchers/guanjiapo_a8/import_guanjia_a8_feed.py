#!/usr/bin/env python3
"""管家婆 A8 内网数据包归一化导入器（支持 --dry-run，防 Zip 炸弹与符号链接穿越）。"""
from __future__ import annotations

import sys as _smb_sys
from pathlib import Path as _smb_Path

_smb_shared = _smb_Path(__file__).resolve().parent.parent / "_shared"
if _smb_shared.is_dir() and str(_smb_shared) not in _smb_sys.path:
    _smb_sys.path.insert(0, str(_smb_shared))

import argparse
import csv
import json
import os
import shutil
import stat
import sys
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

from readonly_guard import write_secure_json

DATA_DIR = Path(os.environ.get("DEALER_DATA_DIR", "~/.dealer-data")).expanduser()
RAW_DIR = DATA_DIR / "raw" / "guanjia_a8"
REQUIRED_FILES = ("sales.csv", "inventory.csv", "stores.csv")
MAX_ZIP_FILES = 5000
MAX_ZIP_UNCOMPRESSED_BYTES = 500 * 1024 * 1024  # 500 MB 解压上限（防 Zip 炸弹）


def fail(message: str) -> None:
    print(f"导入失败：{message}", file=sys.stderr)
    sys.exit(1)


def find_feed_root(root: Path) -> Path:
    candidates = []
    for path in [root, *root.rglob("*")]:
        if not path.is_dir():
            continue
        if all((path / name).is_file() for name in REQUIRED_FILES):
            candidates.append(path)
    if not candidates:
        fail("没有找到 sales.csv / inventory.csv / stores.csv，请确认传入的是有效的管家婆 A8 数据包（.zip 或已解压目录）")
    candidates.sort(key=lambda item: (item / "manifest.json").exists(), reverse=True)
    return candidates[0]


def validate_csv(path: Path) -> int:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            fail(f"{path.name} 没有表头")
        return sum(1 for _ in reader)


def safe_extract_zip(archive: zipfile.ZipFile, target_dir: Path) -> None:
    """安全流式解压：拦截路径穿越、符号链接及超限解压炸弹。"""
    infos = archive.infolist()
    if len(infos) > MAX_ZIP_FILES:
        fail(f"zip 内文件数超过上限（{len(infos)} > {MAX_ZIP_FILES}）")

    target_root = target_dir.resolve()
    total_written = 0

    for member in infos:
        mode = member.external_attr >> 16
        if stat.S_ISLNK(mode):
            fail(f"安全拦截：zip 内包含不允许的符号链接：{member.filename}")
        if member.file_size > MAX_ZIP_UNCOMPRESSED_BYTES:
            fail(f"安全拦截：zip 单文件解压体积超限：{member.filename}")

        member_target = (target_dir / member.filename).resolve()
        if target_root != member_target and target_root not in member_target.parents:
            fail(f"zip 内路径不安全：{member.filename}")

        if member.is_dir():
            member_target.mkdir(parents=True, exist_ok=True)
            continue

        member_target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(member, "r") as src, member_target.open("wb") as dst:
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                total_written += len(chunk)
                if total_written > MAX_ZIP_UNCOMPRESSED_BYTES:
                    fail(
                        f"安全拦截：zip 解压总大小超过 {MAX_ZIP_UNCOMPRESSED_BYTES // (1024 * 1024)}MB 上限"
                    )
                dst.write(chunk)


def backup_existing(target: Path, stamp: str) -> None:
    if not target.exists():
        return
    backup = target.with_name(f"{target.name}.bak.{stamp}")
    shutil.copy2(target, backup)


def import_feed(source: Path, *, out_dir: Path | None = None, dry_run: bool = False) -> None:
    if not source.exists():
        fail(f"文件不存在：{source}")
    data_dir = (out_dir or DATA_DIR).expanduser()
    raw_dir = data_dir / "raw" / "guanjia_a8"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    with tempfile.TemporaryDirectory(prefix="guanjia_a8_feed_") as tmp:
        tmpdir = Path(tmp)
        if source.is_dir():
            extract_root = source
        elif source.suffix.lower() == ".zip":
            try:
                with zipfile.ZipFile(source) as archive:
                    safe_extract_zip(archive, tmpdir)
            except zipfile.BadZipFile as exc:
                fail(f"zip 损坏或格式不对：{exc}")
            extract_root = tmpdir
        else:
            fail("只支持 .zip 数据包或已解压目录")

        feed_root = find_feed_root(extract_root)
        manifest_path = feed_root / "manifest.json"
        manifest = {}
        if manifest_path.exists():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            except json.JSONDecodeError as exc:
                fail(f"manifest.json 不是合法 JSON：{exc}")
            pkg_type = str(manifest.get("package_type") or "")
            if pkg_type and pkg_type not in {"guanjia_a8_lobster_feed", "guanjia_a8_feed"}:
                fail(f"manifest.json 不是受支持的管家婆 A8 数据包类型：{pkg_type}")

        counts = {name: validate_csv(feed_root / name) for name in REQUIRED_FILES}
        if dry_run:
            print("管家婆 A8 数据包预检通过（dry-run 未写入产物目录）")
            print(f"sales.csv: {counts['sales.csv']} 行")
            print(f"inventory.csv: {counts['inventory.csv']} 行")
            print(f"stores.csv: {counts['stores.csv']} 行")
            return

        data_dir.mkdir(parents=True, exist_ok=True)
        raw_dir.mkdir(parents=True, exist_ok=True)
        for name in REQUIRED_FILES:
            target = data_dir / name
            backup_existing(target, stamp)
            shutil.copy2(feed_root / name, target)

        raw_target = raw_dir / stamp
        raw_target.mkdir(parents=True, exist_ok=True)
        if source.is_file():
            shutil.copy2(source, raw_target / source.name)
        else:
            shutil.copytree(source, raw_target / "feed", dirs_exist_ok=True)
        if (feed_root / "raw").exists():
            shutil.copytree(feed_root / "raw", raw_target / "raw", dirs_exist_ok=True)
        if manifest_path.exists():
            shutil.copy2(manifest_path, raw_target / "manifest.json")

    if os.environ.get("SMB_SKIP_CONFIG_WRITE") != "1":
        config_path = data_dir / "config.json"
        config = {}
        if config_path.exists():
            try:
                config = json.loads(config_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                config = {}
        config["data_source"] = "file"
        config["guanjia_a8_last_imported_at"] = datetime.now().isoformat(timespec="seconds")
        if manifest:
            config["guanjia_a8"] = {
                "account_name": manifest.get("account_name", ""),
                "account_code": manifest.get("account_code", ""),
                "date_range": manifest.get("date_range", {}),
                "feed_version": manifest.get("version", ""),
            }
        write_secure_json(config_path, config)

    print("管家婆 A8 数据包导入完成")
    print(f"sales.csv: {counts['sales.csv']} 行")
    print(f"inventory.csv: {counts['inventory.csv']} 行")
    print(f"stores.csv: {counts['stores.csv']} 行")
    print(f"数据目录：{data_dir}")


def main() -> None:
    parser = argparse.ArgumentParser(description="导入管家婆 A8 数据包（支持 --dry-run 与安全解压校验）")
    parser.add_argument("--file", required=True, help="管家婆 A8 数据包 .zip 或已解压目录")
    parser.add_argument("--out-dir", default="", help="输出目录（默认读 DEALER_DATA_DIR）")
    parser.add_argument("--dry-run", action="store_true", help="仅校验数据包结构与安全规则，不写入目录")
    args = parser.parse_args()
    out_dir = Path(args.out_dir).expanduser() if args.out_dir else None
    import_feed(Path(args.file).expanduser(), out_dir=out_dir, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
