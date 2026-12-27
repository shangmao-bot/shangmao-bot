"""本地只读快消 69 码标品主数据词典侧车（WO-68，纯本地零外传 + 缺包 100% 静默回退）。

设计不变量：
1. **模型与词典永不算账（不变量 #1）**：仅提供条码到标准品名、品牌、三级品类、包装规格与
   全国铺市层级的只读映射，绝不携带或修改单价、进价、毛利、库存数量或金额字段；
2. **开源/闭源数据物理隔离（不变量 #10）**：词典 SQLite 仅从实例目录
   `~/.shangmao/catalog/fmcg_gtin_master_v2.sqlite`（或显式环境变量
   `SMB_GTIN_CATALOG_PATH`）以 `file:...?mode=ro` + `PRAGMA query_only=ON` 打开，
   公仓零 `.sqlite` 入仓，拒绝任何符号链接与非 SQLite 文件头；
3. **冲突显式暴露、绝不盲目合并（严格三态）**：命中 `gtin_conflicts`（同码多规/多品歧义）时
   显式返回 `status="conflict"`，导入富化链路对冲突条码保持原样待核，绝不静默覆盖客户商品主数据；
4. **全岗位安全与零反向依赖**：输出字典不含任何成本/毛利/返利敏感键，零反向依赖 `shangmao.api.*`。
"""

from __future__ import annotations

import errno
import json
import logging
import os
import re
import sqlite3
import stat
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)

CATALOG_DEFAULT_FILENAME = "fmcg_gtin_master_v2.sqlite"
ENV_GTIN_CATALOG_PATH = "SMB_GTIN_CATALOG_PATH"
_SQLITE_HEADER_MAGIC = b"SQLite format 3\x00"
_REQUIRED_TABLES: frozenset[str] = frozenset(
    {"meta", "gtin_master", "spu_clusters", "gtin_aliases", "gtin_conflicts"}
)
_GTIN_DIGITS_RE = re.compile(r"^\d{8}$|^\d{12,14}$")
_GENERIC_CATEGORIES: frozenset[str] = frozenset(
    {"", "未分类", "日配饮品", "日配商品", "日配食品"}
)
_DISABLED_ENV_VALUES: frozenset[str] = frozenset({"off", "none", "0", "false", "disabled"})
_OS_ROOT_SYMLINK_ALLOWLIST: frozenset[Path] = frozenset(
    {Path("/tmp"), Path("/var"), Path("/etc")}
)

LookupStatus = Literal[
    "matched",
    "conflict",
    "not_found",
    "invalid_gtin",
    "catalog_unavailable",
]


@dataclass(frozen=True)
class GtinCatalogStatus:
    installed: bool
    schema_version: str | None = None
    built_at_utc: str | None = None
    master_count: int = 0
    spu_cluster_count: int = 0
    alias_count: int = 0
    conflict_count: int = 0
    fallback_reason: str | None = None

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "read_only": True,
            "zero_cloud_egress": True,
            "installed": self.installed,
            "schema_version": self.schema_version,
            "built_at_utc": self.built_at_utc,
            "master_count": self.master_count,
            "spu_cluster_count": self.spu_cluster_count,
            "alias_count": self.alias_count,
            "conflict_count": self.conflict_count,
            "fallback_mode": "erp_raw_master_passthrough",
            "fallback_reason": self.fallback_reason,
        }


@dataclass(frozen=True)
class GtinMasterRecord:
    gtin: str
    canonical_name: str
    brand: str | None
    category_l1: str
    category_l2: str
    category_l3: str
    spec_raw: str | None
    net_value: float | None
    net_unit: str | None
    pack_count: int | None
    pack_level: str
    unit_name: str | None
    spu_cluster_id: str
    confidence: str
    national_tier: str
    seasonality_tag: str
    store_size_tier: str

    @property
    def standard_category(self) -> str:
        l1 = self.category_l1.strip()
        l2 = self.category_l2.strip()
        if l1 and l2 and l1 != l2:
            return f"{l1}/{l2}"
        return l1 or l2

    def to_dict(self) -> dict[str, Any]:
        return {
            "gtin": self.gtin,
            "canonical_name": self.canonical_name,
            "brand": self.brand,
            "category_l1": self.category_l1,
            "category_l2": self.category_l2,
            "category_l3": self.category_l3,
            "standard_category": self.standard_category,
            "spec_raw": self.spec_raw,
            "net_value": self.net_value,
            "net_unit": self.net_unit,
            "pack_count": self.pack_count,
            "pack_level": self.pack_level,
            "unit_name": self.unit_name,
            "spu_cluster_id": self.spu_cluster_id,
            "confidence": self.confidence,
            "national_tier": self.national_tier,
            "seasonality_tag": self.seasonality_tag,
            "store_size_tier": self.store_size_tier,
        }


@dataclass(frozen=True)
class GtinConflictRecord:
    gtin: str
    conflict_type: str
    dominant_name: str
    dominant_share: float
    candidate_count: int
    candidates: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "gtin": self.gtin,
            "conflict_type": self.conflict_type,
            "dominant_name": self.dominant_name,
            "dominant_share": self.dominant_share,
            "candidate_count": self.candidate_count,
            "candidates": [dict(c) for c in self.candidates],
        }


@dataclass(frozen=True)
class GtinLookupResult:
    gtin: str
    status: LookupStatus
    record: GtinMasterRecord | None = None
    conflict: GtinConflictRecord | None = None
    fallback_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "read_only": True,
            "gtin": self.gtin,
            "status": self.status,
            "record": self.record.to_dict() if self.record is not None else None,
            "conflict": self.conflict.to_dict() if self.conflict is not None else None,
            "fallback_reason": self.fallback_reason,
        }


_STATUS_CACHE_LOCK = threading.Lock()
_STATUS_CACHE: dict[tuple[str, int, int], GtinCatalogStatus] = {}


def normalize_gtin(raw: str | None) -> str | None:
    """校验并规范化标准商品条码（支持 8 位 EAN-8 与 12~14 位 UPC/EAN-13/GTIN-14 纯数字条码）。"""
    if raw is None:
        return None
    cleaned = str(raw).strip()
    if not cleaned or not _GTIN_DIGITS_RE.fullmatch(cleaned):
        return None
    return cleaned


def _has_forbidden_symlink(raw_path: Path) -> bool:
    """检查目标路径及非操作系统根别名的全部父目录是否包含符号链接。"""
    cur = raw_path
    seen: set[Path] = set()
    while cur not in seen:
        seen.add(cur)
        if cur not in _OS_ROOT_SYMLINK_ALLOWLIST and cur.is_symlink():
            return True
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return False


def _verify_regular_sqlite_file(raw_path: Path) -> tuple[Path | None, str | None]:
    expanded = raw_path.expanduser()
    if _has_forbidden_symlink(expanded):
        return None, "catalog_symlink_forbidden"

    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(str(expanded), flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, getattr(errno, "EMLINK", -1)):
            return None, "catalog_symlink_forbidden"
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return None, "catalog_not_installed"
        return None, "catalog_open_blocked"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "catalog_not_regular_file"
        if st.st_size < len(_SQLITE_HEADER_MAGIC):
            return None, "catalog_magic_invalid"
        hdr = os.read(fd, len(_SQLITE_HEADER_MAGIC))
        if hdr != _SQLITE_HEADER_MAGIC:
            return None, "catalog_magic_invalid"
        resolved = expanded.resolve()
        st_res = os.stat(str(resolved), follow_symlinks=False)
        if (st.st_dev, st.st_ino) != (st_res.st_dev, st_res.st_ino):
            return None, "catalog_toctou_mismatch"
    finally:
        os.close(fd)
    return resolved, None


def resolve_gtin_catalog_path(
    config_dir: Path | None = None,
    *,
    catalog_path: Path | None = None,
) -> tuple[Path | None, str | None]:
    """定位本地 69 码标品主数据词典 SQLite 文件；pytest 下默认与宿主机 `~/.shangmao` 隔离。"""
    try:
        if catalog_path is not None:
            return _verify_regular_sqlite_file(catalog_path)

        env_raw = (os.environ.get(ENV_GTIN_CATALOG_PATH) or "").strip()
        if env_raw:
            if env_raw.lower() in _DISABLED_ENV_VALUES:
                return None, "disabled_by_env"
            return _verify_regular_sqlite_file(Path(env_raw))

        eff_cfg = config_dir
        if eff_cfg is None:
            env_cfg = (os.environ.get("SMB_CONFIG_DIR") or "").strip()
            env_home = (os.environ.get("SHANGMAO_HOME") or "").strip()
            if env_cfg:
                eff_cfg = Path(env_cfg).expanduser()
            elif env_home:
                eff_cfg = Path(env_home).expanduser()
            elif "PYTEST_CURRENT_TEST" in os.environ:
                return None, "pytest_isolated_no_explicit_config_dir"
            else:
                eff_cfg = Path.home() / ".shangmao"

        raw_cfg = eff_cfg.expanduser()
        if raw_cfg.is_symlink():
            return None, "catalog_symlink_forbidden"
        raw_cat_dir = raw_cfg / "catalog"
        if raw_cat_dir.is_symlink():
            return None, "catalog_symlink_forbidden"
        return _verify_regular_sqlite_file(raw_cat_dir / CATALOG_DEFAULT_FILENAME)
    except OSError as exc:
        logger.warning("gtin_catalog path resolve failed safely: %s", type(exc).__name__)
        return None, f"catalog_io_error:{type(exc).__name__}"


def _open_ro_sqlite(resolved_path: Path) -> sqlite3.Connection:
    ro_uri = f"{resolved_path.as_uri()}?mode=ro"
    con = sqlite3.connect(ro_uri, uri=True, timeout=2.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only = ON")
    return con


def _row_to_master_record(row: sqlite3.Row) -> GtinMasterRecord:
    brand_raw = row["brand"]
    spec_raw = row["spec_raw"]
    unit_raw = row["unit_name"]
    net_unit_raw = row["net_unit"]
    return GtinMasterRecord(
        gtin=str(row["gtin"]),
        canonical_name=str(row["canonical_name"]),
        brand=str(brand_raw).strip() if brand_raw is not None and str(brand_raw).strip() else None,
        category_l1=str(row["category_l1"] or ""),
        category_l2=str(row["category_l2"] or ""),
        category_l3=str(row["category_l3"] or ""),
        spec_raw=str(spec_raw).strip() if spec_raw is not None and str(spec_raw).strip() else None,
        net_value=float(row["net_value"]) if row["net_value"] is not None else None,
        net_unit=(
            str(net_unit_raw).strip()
            if net_unit_raw is not None and str(net_unit_raw).strip()
            else None
        ),
        pack_count=int(row["pack_count"]) if row["pack_count"] is not None else None,
        pack_level=str(row["pack_level"] or "unknown"),
        unit_name=str(unit_raw).strip() if unit_raw is not None and str(unit_raw).strip() else None,
        spu_cluster_id=str(row["spu_cluster_id"] or ""),
        confidence=str(row["confidence"] or ""),
        national_tier=str(row["national_tier"] or "unknown"),
        seasonality_tag=str(row["seasonality_tag"] or "unknown"),
        store_size_tier=str(row["store_size_tier"] or "unknown"),
    )


def _row_to_conflict_record(row: sqlite3.Row) -> GtinConflictRecord:
    raw_json = str(row["candidates_json"] or "[]")
    sanitized_candidates: list[dict[str, Any]] = []
    try:
        parsed = json.loads(raw_json)
        if isinstance(parsed, list):
            for item in parsed[:8]:
                if isinstance(item, dict):
                    sanitized_candidates.append(
                        {
                            "name": str(item.get("name") or ""),
                            "category_l1": str(item.get("l1") or item.get("category_l1") or ""),
                            "pack_level": str(item.get("pack_level") or ""),
                            "spec_raw": item.get("spec_raw"),
                            "pack_count": item.get("pack_count"),
                        }
                    )
    except (TypeError, ValueError):
        sanitized_candidates = []
    return GtinConflictRecord(
        gtin=str(row["gtin"]),
        conflict_type=str(row["conflict_type"] or "ambiguous_gtin"),
        dominant_name=str(row["dominant_name"] or ""),
        dominant_share=float(row["dominant_share"] or 0.0),
        candidate_count=int(row["candidate_count"] or 0),
        candidates=tuple(sanitized_candidates),
    )


def inspect_gtin_catalog(
    config_dir: Path | None = None,
    *,
    catalog_path: Path | None = None,
) -> GtinCatalogStatus:
    """只读巡检本地 69 码标品词典挂载状态与核心表容量（基于文件元数据进程内缓存）。"""
    resolved, reason = resolve_gtin_catalog_path(config_dir, catalog_path=catalog_path)
    if resolved is None:
        return GtinCatalogStatus(installed=False, fallback_reason=reason)

    try:
        st = resolved.stat()
        cache_key = (str(resolved), st.st_mtime_ns, st.st_size)
    except OSError as exc:
        return GtinCatalogStatus(
            installed=False, fallback_reason=f"catalog_stat_failed:{type(exc).__name__}"
        )

    with _STATUS_CACHE_LOCK:
        cached = _STATUS_CACHE.get(cache_key)
        if cached is not None:
            return cached

    con: sqlite3.Connection | None = None
    try:
        con = _open_ro_sqlite(resolved)
        tables = {
            str(r[0])
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if not _REQUIRED_TABLES.issubset(tables):
            status = GtinCatalogStatus(
                installed=False, fallback_reason="catalog_schema_incomplete"
            )
        else:
            meta_map = {
                str(r["key"]): str(r["value"])
                for r in con.execute("SELECT key, value FROM meta").fetchall()
            }
            master_cnt = int(con.execute("SELECT COUNT(*) FROM gtin_master").fetchone()[0])
            spu_cnt = int(con.execute("SELECT COUNT(*) FROM spu_clusters").fetchone()[0])
            alias_cnt = int(con.execute("SELECT COUNT(*) FROM gtin_aliases").fetchone()[0])
            conflict_cnt = int(con.execute("SELECT COUNT(*) FROM gtin_conflicts").fetchone()[0])
            status = GtinCatalogStatus(
                installed=True,
                schema_version=meta_map.get("schema_version") or "fmcg_gtin_master_v2",
                built_at_utc=meta_map.get("built_at_utc"),
                master_count=master_cnt,
                spu_cluster_count=spu_cnt,
                alias_count=alias_cnt,
                conflict_count=conflict_cnt,
                fallback_reason=None,
            )
    except sqlite3.Error as exc:
        logger.warning("gtin_catalog sqlite inspect failed: %s", type(exc).__name__)
        status = GtinCatalogStatus(
            installed=False, fallback_reason=f"catalog_sqlite_error:{type(exc).__name__}"
        )
    finally:
        if con is not None:
            con.close()

    with _STATUS_CACHE_LOCK:
        if len(_STATUS_CACHE) >= 16:
            _STATUS_CACHE.clear()
        _STATUS_CACHE[cache_key] = status
    return status


def lookup_gtin(
    gtin: str,
    config_dir: Path | None = None,
    *,
    catalog_path: Path | None = None,
) -> GtinLookupResult:
    """按单条 69 码确定性查询标品主数据；命中冲突表时显式返回 `status='conflict'`。"""
    raw_txt = str(gtin or "").strip()
    norm = normalize_gtin(raw_txt)
    if norm is None:
        return GtinLookupResult(gtin=raw_txt, status="invalid_gtin")

    resolved, reason = resolve_gtin_catalog_path(config_dir, catalog_path=catalog_path)
    if resolved is None:
        return GtinLookupResult(
            gtin=norm, status="catalog_unavailable", fallback_reason=reason
        )

    con: sqlite3.Connection | None = None
    try:
        con = _open_ro_sqlite(resolved)
        m_row = con.execute(
            "SELECT gtin, canonical_name, brand, category_l1, category_l2, category_l3,"
            " spec_raw, net_value, net_unit, pack_count, pack_level, unit_name,"
            " spu_cluster_id, confidence, national_tier, seasonality_tag, store_size_tier"
            " FROM gtin_master WHERE gtin = ? LIMIT 1",
            (norm,),
        ).fetchone()
        if m_row is not None:
            return GtinLookupResult(
                gtin=norm,
                status="matched",
                record=_row_to_master_record(m_row),
            )
        c_row = con.execute(
            "SELECT gtin, conflict_type, dominant_name, dominant_share,"
            " candidate_count, candidates_json"
            " FROM gtin_conflicts WHERE gtin = ? LIMIT 1",
            (norm,),
        ).fetchone()
        if c_row is not None:
            return GtinLookupResult(
                gtin=norm,
                status="conflict",
                conflict=_row_to_conflict_record(c_row),
            )
        return GtinLookupResult(gtin=norm, status="not_found")
    except sqlite3.Error as exc:
        logger.warning("gtin_catalog lookup failed safely: %s", type(exc).__name__)
        return GtinLookupResult(
            gtin=norm,
            status="catalog_unavailable",
            fallback_reason=f"catalog_sqlite_error:{type(exc).__name__}",
        )
    finally:
        if con is not None:
            con.close()


def lookup_gtin_batch(
    gtins: Sequence[str],
    config_dir: Path | None = None,
    *,
    catalog_path: Path | None = None,
) -> dict[str, GtinLookupResult]:
    """批量只读查询多条商品条码（单连接分块查询，适用于 ERP 商品导入期低延迟确定性富化）。"""
    valid_norms: list[str] = []
    seen: set[str] = set()
    out: dict[str, GtinLookupResult] = {}
    for raw in gtins:
        raw_s = str(raw or "").strip()
        if not raw_s:
            continue
        norm = normalize_gtin(raw_s)
        if norm is None:
            out[raw_s] = GtinLookupResult(gtin=raw_s, status="invalid_gtin")
        elif norm not in seen:
            seen.add(norm)
            valid_norms.append(norm)

    if not valid_norms:
        return out

    resolved, reason = resolve_gtin_catalog_path(config_dir, catalog_path=catalog_path)
    if resolved is None:
        for norm in valid_norms:
            out[norm] = GtinLookupResult(
                gtin=norm, status="catalog_unavailable", fallback_reason=reason
            )
        return out

    con: sqlite3.Connection | None = None
    try:
        con = _open_ro_sqlite(resolved)
        chunk_size = 400
        for idx in range(0, len(valid_norms), chunk_size):
            chunk = valid_norms[idx : idx + chunk_size]
            ph = ",".join("?" for _ in chunk)
            matched_chunk: set[str] = set()
            for m_row in con.execute(
                f"SELECT gtin, canonical_name, brand, category_l1, category_l2, category_l3,"
                f" spec_raw, net_value, net_unit, pack_count, pack_level, unit_name,"
                f" spu_cluster_id, confidence, national_tier, seasonality_tag, store_size_tier"
                f" FROM gtin_master WHERE gtin IN ({ph})",
                chunk,
            ).fetchall():
                rec = _row_to_master_record(m_row)
                out[rec.gtin] = GtinLookupResult(
                    gtin=rec.gtin, status="matched", record=rec
                )
                matched_chunk.add(rec.gtin)

            remaining = [g for g in chunk if g not in matched_chunk]
            if remaining:
                ph_rem = ",".join("?" for _ in remaining)
                conflict_chunk: set[str] = set()
                for c_row in con.execute(
                    f"SELECT gtin, conflict_type, dominant_name, dominant_share,"
                    f" candidate_count, candidates_json"
                    f" FROM gtin_conflicts WHERE gtin IN ({ph_rem})",
                    remaining,
                ).fetchall():
                    crec = _row_to_conflict_record(c_row)
                    out[crec.gtin] = GtinLookupResult(
                        gtin=crec.gtin, status="conflict", conflict=crec
                    )
                    conflict_chunk.add(crec.gtin)
                for g in remaining:
                    if g not in conflict_chunk:
                        out[g] = GtinLookupResult(gtin=g, status="not_found")
        return out
    except sqlite3.Error as exc:
        logger.warning("gtin_catalog batch lookup failed safely: %s", type(exc).__name__)
        err_reason = f"catalog_sqlite_error:{type(exc).__name__}"
        for norm in valid_norms:
            out.setdefault(
                norm,
                GtinLookupResult(
                    gtin=norm, status="catalog_unavailable", fallback_reason=err_reason
                ),
            )
        return out
    finally:
        if con is not None:
            con.close()


def search_gtin_catalog(
    query: str,
    *,
    limit: int = 10,
    config_dir: Path | None = None,
    catalog_path: Path | None = None,
) -> dict[str, Any]:
    """按商品名称、别名或品牌只读检索标品词典（严控返回上限，不含任何价格/成本敏感列）。"""
    q = str(query or "").strip()
    cap = max(1, min(int(limit or 10), 50))
    resolved, reason = resolve_gtin_catalog_path(config_dir, catalog_path=catalog_path)
    if resolved is None:
        return {
            "read_only": True,
            "query": q,
            "installed": False,
            "fallback_reason": reason,
            "items": [],
        }
    if not q:
        return {
            "read_only": True,
            "query": "",
            "installed": True,
            "fallback_reason": None,
            "items": [],
        }

    norm = normalize_gtin(q)
    if norm is not None:
        single = lookup_gtin(norm, config_dir, catalog_path=resolved)
        items = [single.record.to_dict()] if single.record is not None else []
        return {
            "read_only": True,
            "query": q,
            "installed": True,
            "exact_gtin_status": single.status,
            "conflict": single.conflict.to_dict() if single.conflict is not None else None,
            "items": items,
        }

    con: sqlite3.Connection | None = None
    try:
        con = _open_ro_sqlite(resolved)
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        prefix_pat = f"{escaped}%"
        contains_pat = f"%{escaped}%"

        rows: list[sqlite3.Row] = list(
            con.execute(
                "SELECT gtin, canonical_name, brand, category_l1, category_l2, category_l3,"
                " spec_raw, net_value, net_unit, pack_count, pack_level, unit_name,"
                " spu_cluster_id, confidence, national_tier, seasonality_tag, store_size_tier"
                " FROM gtin_master"
                " WHERE brand = ? OR canonical_name LIKE ? ESCAPE '\\'"
                " ORDER BY sighting_provinces DESC, gtin ASC LIMIT ?",
                (q, prefix_pat, cap),
            ).fetchall()
        )
        seen_gtins = {str(r["gtin"]) for r in rows}

        if len(rows) < cap:
            rem = cap - len(rows)
            alias_rows = con.execute(
                "SELECT m.gtin, m.canonical_name, m.brand, m.category_l1, m.category_l2,"
                " m.category_l3, m.spec_raw, m.net_value, m.net_unit, m.pack_count,"
                " m.pack_level, m.unit_name, m.spu_cluster_id, m.confidence,"
                " m.national_tier, m.seasonality_tag, m.store_size_tier"
                " FROM gtin_aliases a JOIN gtin_master m ON m.gtin = a.gtin"
                " WHERE a.alias_name LIKE ? ESCAPE '\\'"
                " ORDER BY m.sighting_provinces DESC, m.gtin ASC LIMIT ?",
                (prefix_pat, cap),
            ).fetchall()
            for ar in alias_rows:
                g = str(ar["gtin"])
                if g not in seen_gtins:
                    seen_gtins.add(g)
                    rows.append(ar)
                    if len(rows) >= cap:
                        break

        if len(rows) < cap and len(q) >= 2:
            rem = cap - len(rows)
            sub_rows = con.execute(
                "SELECT gtin, canonical_name, brand, category_l1, category_l2, category_l3,"
                " spec_raw, net_value, net_unit, pack_count, pack_level, unit_name,"
                " spu_cluster_id, confidence, national_tier, seasonality_tag, store_size_tier"
                " FROM gtin_master"
                " WHERE canonical_name LIKE ? ESCAPE '\\'"
                " ORDER BY sighting_provinces DESC, gtin ASC LIMIT ?",
                (contains_pat, cap),
            ).fetchall()
            for sr in sub_rows:
                g = str(sr["gtin"])
                if g not in seen_gtins:
                    seen_gtins.add(g)
                    rows.append(sr)
                    if len(rows) >= cap:
                        break
                    rem -= 1
                    if rem <= 0:
                        break

        return {
            "read_only": True,
            "query": q,
            "installed": True,
            "items": [_row_to_master_record(r).to_dict() for r in rows[:cap]],
        }
    except sqlite3.Error as exc:
        logger.warning("gtin_catalog search failed safely: %s", type(exc).__name__)
        return {
            "read_only": True,
            "query": q,
            "installed": False,
            "fallback_reason": f"catalog_sqlite_error:{type(exc).__name__}",
            "items": [],
        }
    finally:
        if con is not None:
            con.close()


def merge_gtin_attr_tags(
    existing_tags: Sequence[str],
    incoming_tags: Sequence[str],
    lookup: GtinLookupResult | None,
) -> list[str]:
    """保序无损合并商品属性标签（保留保质期/冷链，商户显式品牌标签优先且不产生双品牌冲突）。"""
    incoming_clean = [str(t or "").strip() for t in incoming_tags if str(t or "").strip()]
    incoming_has_brand = any(
        t.lower().startswith("brand:") or t.startswith("品牌:") for t in incoming_clean
    )
    merged: list[str] = []
    seen: set[str] = set()
    for raw_tag in existing_tags:
        tag_s = str(raw_tag or "").strip()
        if not tag_s or tag_s in seen:
            continue
        if incoming_has_brand and (
            tag_s.lower().startswith("brand:") or tag_s.startswith("品牌:")
        ):
            continue
        seen.add(tag_s)
        merged.append(tag_s)
    for tag_s in incoming_clean:
        if tag_s not in seen:
            seen.add(tag_s)
            merged.append(tag_s)

    if lookup is None or lookup.status != "matched" or lookup.record is None:
        return merged

    rec = lookup.record
    has_gtin_prefix = any(t.lower().startswith("gtin:") for t in merged)
    has_brand_prefix = any(
        t.lower().startswith("brand:") or t.startswith("品牌:") for t in merged
    )
    has_cat3_prefix = any(
        t.lower().startswith("cat3:") or t.startswith("三级类目:") for t in merged
    )
    has_pack_prefix = any(
        t.lower().startswith("pack:") or t.startswith("包装层级:") for t in merged
    )

    candidate_tags: list[str] = []
    if not has_gtin_prefix:
        candidate_tags.append(f"gtin:{rec.gtin}")
    if rec.brand and not has_brand_prefix:
        candidate_tags.append(f"brand:{rec.brand}")
    if rec.category_l3 and not has_cat3_prefix:
        candidate_tags.append(f"cat3:{rec.category_l3}")
    if rec.pack_level and rec.pack_level != "unknown" and not has_pack_prefix:
        candidate_tags.append(f"pack:{rec.pack_level}")

    for ctag in candidate_tags:
        if ctag not in seen:
            seen.add(ctag)
            merged.append(ctag)
    return merged


def enrich_product_row_with_gtin_record(
    row: Mapping[str, Any],
    lookup: GtinLookupResult | None,
) -> dict[str, Any]:
    """用唯一命中的 69 码词典做非侵入式补全（不覆盖商户既有有效品名/分类，冲突码零改写）。"""
    out = dict(row)
    if lookup is None or lookup.status != "matched" or lookup.record is None:
        return out

    rec = lookup.record
    sku_str = str(out.get("sku") or "").strip()
    name_str = str(out.get("name") or "").strip()
    cat_str = str(out.get("base_category") or "").strip()

    if (not name_str or name_str == sku_str) and rec.canonical_name.strip():
        out["name"] = rec.canonical_name.strip()

    if cat_str in _GENERIC_CATEGORIES and rec.standard_category:
        out["base_category"] = rec.standard_category

    out["attr_tags"] = merge_gtin_attr_tags((), out.get("attr_tags") or (), lookup)
    return out


__all__ = [
    "CATALOG_DEFAULT_FILENAME",
    "ENV_GTIN_CATALOG_PATH",
    "GtinCatalogStatus",
    "GtinConflictRecord",
    "GtinLookupResult",
    "GtinMasterRecord",
    "enrich_product_row_with_gtin_record",
    "inspect_gtin_catalog",
    "lookup_gtin",
    "lookup_gtin_batch",
    "merge_gtin_attr_tags",
    "normalize_gtin",
    "resolve_gtin_catalog_path",
    "search_gtin_catalog",
]
