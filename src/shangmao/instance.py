"""企业实例的初始化、本体目录定位与模板版本记录。"""

import hashlib
import json
import shutil
from importlib.metadata import version
from pathlib import Path

from shangmao.config import template_dir


def template_digest() -> str:
    root = template_dir()
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.yaml")):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def ontology_dir(folder: Path) -> Path:
    """企业本地本体资产目录（跨版本升级保留）。"""
    return folder / "ontology"


def events_log_path(folder: Path) -> Path:
    """企业唯一真相源：追加式自然键事件日志路径。"""
    return ontology_dir(folder) / "events.jsonl"


def init_instance(folder: Path) -> None:
    if folder.resolve() == template_dir().resolve():
        raise ValueError("请选择企业实例目录，例如 smb init --config-dir ./shangmao-instance")
    folder.mkdir(parents=True, exist_ok=True)
    for template in template_dir().rglob("*.yaml"):
        relative = template.relative_to(template_dir())
        # 社区只读元本体（configs/ontology/）始终随代码版本升级，绝不复制到企业实例目录。
        if relative.parts[0] == "ontology":
            continue
        if relative.parts[:2] == ("customers", "_template"):
            relative = Path(*relative.parts[2:])
        target = folder / relative
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(template, target)
    for name in ("pages", "connectors", "ontology", "ontology/exports"):
        (folder / name).mkdir(parents=True, exist_ok=True)
    manifest = folder / "manifest.json"
    if not manifest.exists():
        manifest.write_text(
            json.dumps(
                {"version": version("shangmao-bot"), "template_hash": template_digest()}, indent=2
            )
            + "\n",
            encoding="utf-8",
        )
