"""签名看板包（.smbpack.zip）与官方目录清单（packs-manifest.json）强类型 Schema（V21-WO-07）。

安全边界：
- 全模型 extra="forbid"，严禁未知扩展字段；
- ZIP 解压前逐项拦截路径遍历（Zip Slip）、符号链接、绝对路径、重名条目与超大解压体积（Zip Bomb）；
- 先校验 manifest.json 的 Ed25519 签名，再逐文件校验 SHA-256，绝不加载任何未登记或篡改文件。
"""

from __future__ import annotations

import hmac
import io
import json
import re
import stat
import zipfile
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from shangmao.modules.sensitivity import KNOWN_ROLES
from shangmao.modules.spec import MenuGroup
from shangmao.updater.trust import (
    SignatureVerificationError,
    canonical_json_bytes,
    sha256_hex,
    verify_ed25519_signature,
)

MAX_PACK_ZIP_BYTES = 5 * 1024 * 1024  # 5 MiB 压缩包上限
MAX_PACK_UNCOMPRESSED_BYTES = 10 * 1024 * 1024  # 10 MiB 解压后总字节上限
MAX_PACK_FILES = 64

_PACK_ID_RE = re.compile(r"^[a-z][a-z0-9-]{2,47}$")
_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-[0-9A-Za-z.-]+)?$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_REL_PATH_RE = re.compile(r"^(?:modules|strategy_cards|insight_cards)/[a-zA-Z0-9._-]{1,80}$")


class PackValidationError(ValueError):
    """看板包格式、路径安全、版本兼容或校验和异常。"""


def parse_semver(ver: str) -> tuple[int, int, int]:
    """解析主版本号三元组 (major, minor, patch) 供版本比较与兼容判断。"""
    m = _SEMVER_RE.fullmatch((ver or "").strip())
    if not m:
        raise PackValidationError(f"非法语义化版本号：{ver!r}")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def is_version_compatible(current_app_version: str, min_app_version: str) -> bool:
    """判断本机啄客AI版本是否满足看板包声明的最低引擎版本要求。"""
    return parse_semver(current_app_version) >= parse_semver(min_app_version)


def _check_safe_member_path(path: str, *, expected_prefix: str, expected_ext: str) -> str:
    cleaned = (path or "").strip()
    if (
        not cleaned
        or cleaned.startswith("/")
        or "\\" in cleaned
        or ".." in cleaned.split("/")
        or not _SAFE_REL_PATH_RE.fullmatch(cleaned)
    ):
        raise ValueError(f"非法包内文件路径：{path!r}")
    if not cleaned.startswith(expected_prefix) or not cleaned.endswith(expected_ext):
        raise ValueError(f"文件路径 {path!r} 必须位于 {expected_prefix} 且以 {expected_ext} 结尾")
    return cleaned


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PackModuleEntry(_StrictModel):
    module_key: str = Field(min_length=3, max_length=48)
    path: str = Field(min_length=10, max_length=120)
    requested_roles: list[str] = Field(min_length=1, max_length=6)
    menu_group: MenuGroup = "custom"
    pinned: bool = False
    sort_order: int = Field(default=100, ge=0, le=9999)

    @field_validator("module_key")
    @classmethod
    def _val_key(cls, v: str) -> str:
        if not _PACK_ID_RE.fullmatch(v):
            raise ValueError(f"非法模块键 module_key：{v!r}")
        return v

    @field_validator("path")
    @classmethod
    def _val_path(cls, v: str) -> str:
        return _check_safe_member_path(v, expected_prefix="modules/", expected_ext=".json")

    @field_validator("requested_roles")
    @classmethod
    def _val_roles(cls, v: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for r in v:
            if r not in KNOWN_ROLES:
                raise ValueError(f"不支持的目标岗位：{r!r}")
            if r not in seen:
                seen.add(r)
                out.append(r)
        return out


class PackManifest(_StrictModel):
    """看板包内 manifest.json 强类型规范。"""

    schema_version: Literal["1.0"] = "1.0"
    pack_id: str = Field(min_length=3, max_length=48)
    version: str = Field(min_length=5, max_length=32)
    title: str = Field(min_length=1, max_length=80)
    summary: str = Field(default="", max_length=300)
    changelog: str = Field(default="", max_length=1000)
    min_app_version: str = Field(default="1.0.0", min_length=5, max_length=32)
    key_id: str = Field(min_length=2, max_length=64)
    published_at: str = Field(min_length=10, max_length=40)
    modules: list[PackModuleEntry] = Field(min_length=1, max_length=10)
    strategy_cards: list[str] = Field(default_factory=list, max_length=16)
    insight_cards: list[str] = Field(default_factory=list, max_length=16)
    files_sha256: dict[str, str] = Field(min_length=1, max_length=64)

    @field_validator("pack_id")
    @classmethod
    def _val_pack_id(cls, v: str) -> str:
        if not _PACK_ID_RE.fullmatch(v):
            raise ValueError(f"非法看板包 ID：{v!r}")
        return v

    @field_validator("version", "min_app_version")
    @classmethod
    def _val_semver(cls, v: str) -> str:
        parse_semver(v)
        return v

    @field_validator("strategy_cards")
    @classmethod
    def _val_strategy_cards(cls, v: list[str]) -> list[str]:
        return [
            _check_safe_member_path(p, expected_prefix="strategy_cards/", expected_ext=".yaml")
            for p in v
        ]

    @field_validator("insight_cards")
    @classmethod
    def _val_insight_cards(cls, v: list[str]) -> list[str]:
        return [
            _check_safe_member_path(p, expected_prefix="insight_cards/", expected_ext=".yaml")
            for p in v
        ]

    @field_validator("files_sha256")
    @classmethod
    def _val_hashes(cls, v: dict[str, str]) -> dict[str, str]:
        for rel, digest in v.items():
            if not _SAFE_REL_PATH_RE.fullmatch(rel):
                raise ValueError(f"files_sha256 含非法路径：{rel!r}")
            if not _SHA256_RE.fullmatch(digest.lower()):
                raise ValueError(f"files_sha256({rel}) 不是合法 64 位 SHA-256 十六进制串")
        return {k: d.lower() for k, d in v.items()}

    def declared_file_paths(self) -> set[str]:
        paths = {m.path for m in self.modules}
        paths.update(self.strategy_cards)
        paths.update(self.insight_cards)
        return paths


class PackCatalogItem(_StrictModel):
    """官方/镜像清单 packs-manifest.json 中的单个看板包条目。"""

    pack_id: str = Field(min_length=3, max_length=48)
    version: str = Field(min_length=5, max_length=32)
    title: str = Field(min_length=1, max_length=80)
    summary: str = Field(default="", max_length=300)
    changelog: str = Field(default="", max_length=1000)
    min_app_version: str = Field(default="1.0.0", min_length=5, max_length=32)
    download_url: str = Field(min_length=12, max_length=512)
    mirror_download_url: str | None = Field(default=None, max_length=512)
    sha256: str = Field(min_length=64, max_length=64)
    size_bytes: int = Field(gt=0, le=MAX_PACK_ZIP_BYTES)
    roles_preview: list[str] = Field(default_factory=list, max_length=6)
    published_at: str = Field(default="", max_length=40)

    @field_validator("pack_id")
    @classmethod
    def _val_id(cls, v: str) -> str:
        if not _PACK_ID_RE.fullmatch(v):
            raise ValueError(f"非法 pack_id：{v!r}")
        return v

    @field_validator("version", "min_app_version")
    @classmethod
    def _val_ver(cls, v: str) -> str:
        parse_semver(v)
        return v

    @field_validator("download_url")
    @classmethod
    def _val_url(cls, v: str) -> str:
        if not v.startswith("https://"):
            raise ValueError("看板包下载地址必须使用 https://")
        return v

    @field_validator("mirror_download_url")
    @classmethod
    def _val_mirror(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        if not v.startswith("https://"):
            raise ValueError("看板包镜像下载地址必须使用 https://")
        return v

    @field_validator("sha256")
    @classmethod
    def _val_sha(cls, v: str) -> str:
        low = v.lower()
        if not _SHA256_RE.fullmatch(low):
            raise ValueError("sha256 必须为 64 位小写十六进制串")
        return low


class PacksCatalogManifest(_StrictModel):
    """官方/镜像清单 packs-manifest.json（带 Ed25519 整体签名）。"""

    schema_version: Literal["1.0"] = "1.0"
    generated_at: str = Field(min_length=10, max_length=40)
    key_id: str = Field(min_length=2, max_length=64)
    signature: str = Field(min_length=40, max_length=256)
    packs: list[PackCatalogItem] = Field(default_factory=list, max_length=100)

    def unsigned_payload_bytes(self) -> bytes:
        data = self.model_dump(mode="json")
        data.pop("signature", None)
        return canonical_json_bytes(data)


def verify_catalog_manifest(
    raw_bytes: bytes,
    *,
    extra_pubkeys: dict[str, str] | None = None,
) -> PacksCatalogManifest:
    """解析并验签 packs-manifest.json；任何签名或 Schema 异常一律 Fail-Closed 拒绝。"""
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
        catalog = PacksCatalogManifest.model_validate(parsed)
    except Exception as exc:
        raise PackValidationError(f"更新清单 packs-manifest.json 格式非法：{exc}") from None
    verify_ed25519_signature(
        catalog.unsigned_payload_bytes(),
        catalog.signature,
        key_id=catalog.key_id,
        extra_pubkeys=extra_pubkeys,
        purpose="board_pack",
    )
    return catalog


@dataclass(frozen=True)
class VerifiedBoardPack:
    """已通过 Zip 安全防护、Ed25519 签名与逐文件 SHA-256 校验的看板包内存解包结果。"""

    manifest: PackManifest
    manifest_bytes: bytes
    manifest_sig: str
    manifest_sha256: str
    signer_key_id: str
    files: dict[str, bytes]


def _is_safe_zip_member_name(name: str) -> bool:
    if not name or name.startswith("/") or name.startswith("\\") or "\\" in name:
        return False
    if "\x00" in name:
        return False
    parts = name.split("/")
    return not any(p in {"", ".", ".."} for p in parts)


def extract_verified_pack_zip(
    zip_bytes: bytes,
    *,
    expected_zip_sha256: str | None = None,
    extra_pubkeys: dict[str, str] | None = None,
    max_zip_bytes: int = MAX_PACK_ZIP_BYTES,
    max_uncompressed_bytes: int = MAX_PACK_UNCOMPRESSED_BYTES,
    max_files: int = MAX_PACK_FILES,
) -> VerifiedBoardPack:
    """安全校验并解包 .smbpack.zip（防 Zip Slip、防 Zip Bomb、Ed25519 验签、逐文件 SHA-256）。"""
    if len(zip_bytes) > max_zip_bytes:
        raise PackValidationError(
            f"看板包体积超出上限（{len(zip_bytes)} > {max_zip_bytes} 字节）"
        )
    if expected_zip_sha256:
        actual_zip_sha = sha256_hex(zip_bytes)
        if not hmac.compare_digest(actual_zip_sha, expected_zip_sha256.strip().lower()):
            raise PackValidationError("看板包整体 SHA-256 校验失败，文件可能已损坏或被篡改")

    try:
        zf_ctx = zipfile.ZipFile(io.BytesIO(zip_bytes), mode="r")
    except zipfile.BadZipFile:
        raise PackValidationError("文件不是有效的 ZIP 看板包") from None

    extracted: dict[str, bytes] = {}
    total_bytes = 0
    with zf_ctx as zf:
        infos = zf.infolist()
        if len(infos) > max_files:
            raise PackValidationError(f"看板包内文件数超过上限（{len(infos)} > {max_files}）")
        for info in infos:
            if info.is_dir():
                continue
            name = info.filename
            if not _is_safe_zip_member_name(name):
                raise PackValidationError(
                    f"安全拦截：看板包含非法路径条目（疑似 Zip Slip）：{name!r}"
                )
            # 拦截符号链接（Unix mode 0120000）
            unix_mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(unix_mode):
                raise PackValidationError(f"安全拦截：看板包禁止包含符号链接：{name!r}")
            if name in extracted:
                raise PackValidationError(f"看板包含重复文件条目：{name!r}")

            # 流式受限读取，防止声明 file_size 造假的 Zip Bomb 撑爆内存
            buf = bytearray()
            with zf.open(info, "r") as member_fp:
                while True:
                    chunk = member_fp.read(65536)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > max_uncompressed_bytes:
                        raise PackValidationError(
                            f"安全拦截：看板包解压总大小超过上限（{max_uncompressed_bytes} 字节）"
                        )
                    buf.extend(chunk)
            extracted[name] = bytes(buf)

    if "manifest.json" not in extracted or "manifest.sig" not in extracted:
        raise PackValidationError("看板包缺少必需的 manifest.json 或 manifest.sig")

    manifest_bytes = extracted["manifest.json"]
    manifest_sig = extracted["manifest.sig"].decode("utf-8", errors="strict").strip()

    try:
        manifest_obj = json.loads(manifest_bytes.decode("utf-8"))
        manifest = PackManifest.model_validate(manifest_obj)
    except Exception as exc:
        raise PackValidationError(f"manifest.json 规范校验失败：{exc}") from None

    # 1) 先验证 manifest.json 原始字节的 Ed25519 数字签名（Fail-Closed）
    try:
        signer_key_id = verify_ed25519_signature(
            manifest_bytes,
            manifest_sig,
            key_id=manifest.key_id,
            extra_pubkeys=extra_pubkeys,
            purpose="board_pack",
        )
    except SignatureVerificationError:
        raise

    # 2) 校验包内文件集合与 files_sha256 / 声明文件完全一致，不放过任何多出或缺失文件
    declared = manifest.declared_file_paths()
    hashed_keys = set(manifest.files_sha256.keys())
    if declared != hashed_keys:
        raise PackValidationError("manifest.json 声明文件列表与 files_sha256 哈希表不一致")

    payload_files = {
        k: v for k, v in extracted.items() if k not in {"manifest.json", "manifest.sig"}
    }
    if set(payload_files.keys()) != hashed_keys:
        extra = sorted(set(payload_files.keys()) - hashed_keys)
        missing = sorted(hashed_keys - set(payload_files.keys()))
        raise PackValidationError(
            f"看板包文件清单与签名哈希不匹配（缺失={missing}，未登记多余文件={extra}）"
        )

    for rel, expected_digest in manifest.files_sha256.items():
        actual_digest = sha256_hex(payload_files[rel])
        if not hmac.compare_digest(actual_digest, expected_digest):
            raise PackValidationError(f"包内文件 {rel} SHA-256 校验失败，已拒绝安装")

    # 校验 module_key 无重复
    mod_keys = [m.module_key for m in manifest.modules]
    if len(mod_keys) != len(set(mod_keys)):
        raise PackValidationError("manifest.json 包含重复的 module_key")

    return VerifiedBoardPack(
        manifest=manifest,
        manifest_bytes=manifest_bytes,
        manifest_sig=manifest_sig,
        manifest_sha256=sha256_hex(manifest_bytes),
        signer_key_id=signer_key_id,
        files=payload_files,
    )
