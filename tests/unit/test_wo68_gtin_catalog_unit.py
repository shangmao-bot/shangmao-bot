"""WO-68 本地只读快消 69 码标品主数据词典单元测试（纯合成 SQLite 夹具，零宿主机文件依赖）。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from shangmao.api.cockpit_auth import contains_sensitive_sales_keys
from shangmao.ontology.gtin_catalog import (
    CATALOG_DEFAULT_FILENAME,
    ENV_GTIN_CATALOG_PATH,
    enrich_product_row_with_gtin_record,
    inspect_gtin_catalog,
    lookup_gtin,
    lookup_gtin_batch,
    merge_gtin_attr_tags,
    normalize_gtin,
    search_gtin_catalog,
)


def _build_synthetic_gtin_catalog(db_path: Path) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    try:
        con.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE gtin_master (
                gtin               TEXT PRIMARY KEY,
                canonical_name     TEXT NOT NULL,
                brand              TEXT,
                brand_source       TEXT NOT NULL,
                category_l1        TEXT NOT NULL,
                category_l2        TEXT NOT NULL,
                category_l3        TEXT NOT NULL,
                spec_raw           TEXT,
                net_value          REAL,
                net_unit           TEXT,
                pack_count         INTEGER,
                pack_level         TEXT NOT NULL,
                unit_name          TEXT,
                spu_cluster_id     TEXT NOT NULL,
                confidence         TEXT NOT NULL,
                has_minor_noise    INTEGER NOT NULL DEFAULT 0,
                source_flags       TEXT NOT NULL,
                sighting_provinces INTEGER NOT NULL DEFAULT 0,
                national_tier      TEXT NOT NULL,
                seasonality_tag    TEXT NOT NULL,
                store_size_tier    TEXT NOT NULL
            );
            CREATE TABLE spu_clusters (
                spu_cluster_id TEXT PRIMARY KEY,
                canonical_name TEXT NOT NULL,
                brand          TEXT,
                category_l1    TEXT NOT NULL,
                category_l2    TEXT NOT NULL,
                category_l3    TEXT NOT NULL,
                spec_raw       TEXT,
                pack_level     TEXT NOT NULL,
                gtin_count     INTEGER NOT NULL,
                primary_gtin   TEXT NOT NULL
            );
            CREATE TABLE gtin_aliases (
                gtin         TEXT NOT NULL,
                alias_name   TEXT NOT NULL,
                alias_source TEXT NOT NULL,
                PRIMARY KEY (gtin, alias_name)
            );
            CREATE TABLE gtin_conflicts (
                gtin            TEXT PRIMARY KEY,
                conflict_type   TEXT NOT NULL,
                dominant_name   TEXT NOT NULL,
                dominant_share  REAL NOT NULL,
                candidate_count INTEGER NOT NULL,
                candidates_json TEXT NOT NULL,
                source_flags    TEXT NOT NULL
            );
            """
        )
        con.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?)",
            [
                ("schema_version", "fmcg_gtin_master_v2"),
                ("built_at_utc", "2026-12-25T11:44:22Z"),
            ],
        )
        con.executemany(
            "INSERT INTO gtin_master VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "6922255451427",
                    "农夫山泉 饮用天然水 550ml/瓶",
                    "农夫山泉",
                    "verified_seed",
                    "饮品",
                    "饮用水",
                    "天然水",
                    "550ml/瓶",
                    550.0,
                    "ml",
                    1,
                    "single",
                    "瓶",
                    "spu_nf_550_single",
                    "high",
                    0,
                    "internal_seed",
                    31,
                    "national_core",
                    "summer_peak",
                    "small_must",
                ),
                (
                    "6922255451434",
                    "【整箱】农夫山泉 饮用天然水 550ml*24瓶/箱",
                    "农夫山泉",
                    "verified_seed",
                    "饮品",
                    "饮用水",
                    "天然水",
                    "550ml*24瓶",
                    550.0,
                    "ml",
                    24,
                    "case",
                    "箱",
                    "spu_nf_550_case",
                    "high",
                    0,
                    "internal_seed",
                    29,
                    "national_core",
                    "summer_peak",
                    "medium_core",
                ),
            ],
        )
        con.execute(
            "INSERT INTO spu_clusters VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "spu_nf_550_single",
                "农夫山泉 饮用天然水 550ml/瓶",
                "农夫山泉",
                "饮品",
                "饮用水",
                "天然水",
                "550ml/瓶",
                "single",
                1,
                "6922255451427",
            ),
        )
        con.execute(
            "INSERT INTO gtin_aliases VALUES (?,?,?)",
            ("6922255451427", "农夫红瓶矿泉水550毫升", "alias_clean"),
        )
        con.execute(
            "INSERT INTO gtin_conflicts VALUES (?,?,?,?,?,?,?)",
            (
                "6900000000588",
                "pack_level_mismatch",
                "纯牛奶 250ml*24盒/箱",
                0.6667,
                2,
                json.dumps(
                    [
                        {
                            "name": "纯牛奶 250ml*24盒/箱",
                            "l1": "乳品",
                            "pack_level": "case",
                            "spec_raw": "250ml*24盒/箱",
                            "pack_count": 24,
                            "origin": "internal_raw_tag",
                        },
                        {
                            "name": "纯牛奶 250ml/盒",
                            "l1": "乳品",
                            "pack_level": "single",
                            "spec_raw": "250ml/盒",
                            "pack_count": 1,
                            "origin": "internal_raw_tag",
                        },
                    ],
                    ensure_ascii=False,
                ),
                "internal_conflict_tag",
            ),
        )
        con.commit()
    finally:
        con.close()
    return db_path


def test_normalize_gtin_accepts_standard_barcodes_and_rejects_internal_skus() -> None:
    assert normalize_gtin(" 6922255451427 ") == "6922255451427"
    assert normalize_gtin("69012345") == "69012345"
    assert normalize_gtin("06922255451427") == "06922255451427"
    assert normalize_gtin("SKU-6922255451427") is None
    assert normalize_gtin("1234567") is None
    assert normalize_gtin("") is None
    assert normalize_gtin(None) is None


def test_pytest_default_isolates_host_home_and_supports_explicit_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ENV_GTIN_CATALOG_PATH, raising=False)
    monkeypatch.delenv("SMB_CONFIG_DIR", raising=False)
    monkeypatch.delenv("SHANGMAO_HOME", raising=False)

    isolated = inspect_gtin_catalog()
    assert isolated.installed is False
    assert isolated.fallback_reason == "pytest_isolated_no_explicit_config_dir"

    inst_dir = tmp_path / "instance"
    _build_synthetic_gtin_catalog(inst_dir / "catalog" / CATALOG_DEFAULT_FILENAME)
    st = inspect_gtin_catalog(inst_dir)
    assert st.installed is True
    assert st.schema_version == "fmcg_gtin_master_v2"
    assert st.master_count == 2
    assert st.spu_cluster_count == 1
    assert st.alias_count == 1
    assert st.conflict_count == 1
    assert not contains_sensitive_sales_keys(st.to_public_dict())


def test_symlink_and_invalid_magic_are_rejected_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_db = _build_synthetic_gtin_catalog(tmp_path / "real_dir" / CATALOG_DEFAULT_FILENAME)
    sym_db = tmp_path / "sym.sqlite"
    sym_db.symlink_to(real_db)

    st_sym = inspect_gtin_catalog(catalog_path=sym_db)
    assert st_sym.installed is False
    assert st_sym.fallback_reason == "catalog_symlink_forbidden"

    # 父目录为符号链接同样必须 Fail-Closed 拦截（WO68-P1-03）
    sym_parent = tmp_path / "sym_parent"
    sym_parent.symlink_to(tmp_path / "real_dir")
    st_parent_sym = inspect_gtin_catalog(catalog_path=sym_parent / CATALOG_DEFAULT_FILENAME)
    assert st_parent_sym.installed is False
    assert st_parent_sym.fallback_reason == "catalog_symlink_forbidden"

    # 文件名包含 # / ? / % 等 URI 特殊字符时必须经 RFC 8089 编码安全只读打开，绝不注入参数
    special_db = _build_synthetic_gtin_catalog(
        tmp_path / "special" / "cat#frag?mode=rwc%20.sqlite"
    )
    st_special = inspect_gtin_catalog(catalog_path=special_db)
    assert st_special.installed is True
    assert st_special.master_count == 2
    hit_special = lookup_gtin("6922255451427", catalog_path=special_db)
    assert hit_special.status == "matched"

    bad_db = tmp_path / "not_sqlite.sqlite"
    bad_db.write_bytes(b"NOT A SQLITE DATABASE FILE HEADER")
    st_bad = inspect_gtin_catalog(catalog_path=bad_db)
    assert st_bad.installed is False
    assert st_bad.fallback_reason == "catalog_magic_invalid"

    monkeypatch.setenv(ENV_GTIN_CATALOG_PATH, "off")
    st_off = inspect_gtin_catalog(tmp_path)
    assert st_off.installed is False
    assert st_off.fallback_reason == "disabled_by_env"


def test_lookup_search_and_conflict_stripping_are_role_safe(tmp_path: Path) -> None:
    db_file = _build_synthetic_gtin_catalog(tmp_path / "catalog" / CATALOG_DEFAULT_FILENAME)

    hit = lookup_gtin("6922255451427", catalog_path=db_file)
    assert hit.status == "matched"
    assert hit.record is not None
    hit_dict = hit.to_dict()
    assert hit_dict["record"]["standard_category"] == "饮品/饮用水"
    assert "source_flags" not in hit_dict["record"]
    assert "brand_source" not in hit_dict["record"]
    assert not contains_sensitive_sales_keys(hit_dict)

    cf = lookup_gtin("6900000000588", catalog_path=db_file)
    assert cf.status == "conflict"
    assert cf.conflict is not None
    cf_dict = cf.to_dict()
    assert cf_dict["conflict"]["conflict_type"] == "pack_level_mismatch"
    assert all("origin" not in c for c in cf_dict["conflict"]["candidates"])
    assert not contains_sensitive_sales_keys(cf_dict)

    miss = lookup_gtin("6999999999999", catalog_path=db_file)
    assert miss.status == "not_found"

    batch = lookup_gtin_batch(
        ["6922255451427", "6900000000588", "6999999999999", "BAD-SKU"],
        catalog_path=db_file,
    )
    assert batch["6922255451427"].status == "matched"
    assert batch["6900000000588"].status == "conflict"
    assert batch["6999999999999"].status == "not_found"
    assert batch["BAD-SKU"].status == "invalid_gtin"

    alias_search = search_gtin_catalog("农夫红瓶", catalog_path=db_file)
    assert alias_search["installed"] is True
    assert len(alias_search["items"]) == 1
    assert alias_search["items"][0]["gtin"] == "6922255451427"
    assert not contains_sensitive_sales_keys(alias_search)

    # 空查询串仍必须如实报告词典 installed 状态（WO68-P2-02）
    empty_mounted = search_gtin_catalog("", catalog_path=db_file)
    assert empty_mounted["installed"] is True
    assert empty_mounted["items"] == []
    empty_missing = search_gtin_catalog("", catalog_path=tmp_path / "missing.sqlite")
    assert empty_missing["installed"] is False


def test_merge_gtin_attr_tags_preserves_domain_tags_and_avoids_duplicate_brand(
    tmp_path: Path,
) -> None:
    db_file = _build_synthetic_gtin_catalog(tmp_path / "catalog" / CATALOG_DEFAULT_FILENAME)
    matched = lookup_gtin("6922255451427", catalog_path=db_file)

    merged = merge_gtin_attr_tags(
        ["shelf_life:180", "cold_chain", "brand:商户自标品牌"],
        ["promo_whitelist"],
        matched,
    )
    assert "shelf_life:180" in merged
    assert "cold_chain" in merged
    assert "promo_whitelist" in merged
    assert "brand:商户自标品牌" in merged
    assert "brand:农夫山泉" not in merged
    assert "gtin:6922255451427" in merged


def test_enrich_product_row_respects_merchant_data_and_skips_conflicts(tmp_path: Path) -> None:
    db_file = _build_synthetic_gtin_catalog(tmp_path / "catalog" / CATALOG_DEFAULT_FILENAME)
    matched = lookup_gtin("6922255451427", catalog_path=db_file)
    conflict = lookup_gtin("6900000000588", catalog_path=db_file)

    sparse_row = {
        "sku": "6922255451427",
        "name": "6922255451427",
        "base_category": "未分类",
        "attr_tags": ["existing_tag"],
        "unit_cost": "1.20",
    }
    enriched = enrich_product_row_with_gtin_record(sparse_row, matched)
    assert enriched["name"] == "农夫山泉 饮用天然水 550ml/瓶"
    assert enriched["base_category"] == "饮品/饮用水"
    assert enriched["unit_cost"] == "1.20"
    assert "existing_tag" in enriched["attr_tags"]
    assert "brand:农夫山泉" in enriched["attr_tags"]

    custom_row = {
        "sku": "6922255451427",
        "name": "商户自定简称-农夫小瓶",
        "base_category": "包装水专营",
        "attr_tags": [],
    }
    preserved = enrich_product_row_with_gtin_record(custom_row, matched)
    assert preserved["name"] == "商户自定简称-农夫小瓶"
    assert preserved["base_category"] == "包装水专营"

    conflict_row = {
        "sku": "6900000000588",
        "name": "6900000000588",
        "base_category": "未分类",
    }
    untouched = enrich_product_row_with_gtin_record(conflict_row, conflict)
    assert untouched == conflict_row
