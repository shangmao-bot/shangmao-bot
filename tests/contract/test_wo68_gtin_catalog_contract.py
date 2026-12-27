"""WO-68 快消 69 码标品词典端到端契约测试（PG16 幂等入库富化 + V2 API 角色安全与静默回退）。"""

from __future__ import annotations

import base64
import json
import sqlite3
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine

from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import contains_sensitive_sales_keys
from shangmao.db.session import rls_session
from shangmao.ingest.source_reader import Pack
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.ontology.gtin_catalog import CATALOG_DEFAULT_FILENAME, ENV_GTIN_CATALOG_PATH


def _basic_auth_header(username: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def _write_v2_catalog_sqlite(db_path: Path) -> Path:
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
                ("built_at_utc", "2026-12-26T00:00:00Z"),
            ],
        )
        con.execute(
            "INSERT INTO gtin_master VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "6900000000359",
                "百岁山 饮用天然矿泉水 570ml*24瓶/箱",
                "百岁山",
                "verified_seed",
                "饮品",
                "饮用水",
                "天然矿泉水",
                "570ml*24瓶",
                570.0,
                "ml",
                24,
                "case",
                "箱",
                "spu_bss_570_24",
                "high",
                0,
                "seed",
                26,
                "national_core",
                "summer_peak",
                "medium_core",
            ),
        )
        con.execute(
            "INSERT INTO spu_clusters VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "spu_bss_570_24",
                "百岁山 饮用天然矿泉水 570ml*24瓶/箱",
                "百岁山",
                "饮品",
                "饮用水",
                "天然矿泉水",
                "570ml*24瓶",
                "case",
                1,
                "6900000000359",
            ),
        )
        con.execute(
            "INSERT INTO gtin_aliases VALUES (?,?,?)",
            ("6900000000359", "百岁山整箱570毫升", "alias_clean"),
        )
        con.execute(
            "INSERT INTO gtin_conflicts VALUES (?,?,?,?,?,?,?)",
            (
                "6900000000588",
                "pack_level_mismatch",
                "纯牛奶 250ml*24盒/箱",
                0.67,
                2,
                json.dumps(
                    [
                        {"name": "纯牛奶 250ml*24盒/箱", "l1": "乳品", "pack_level": "case"},
                        {"name": "纯牛奶 250ml/盒", "l1": "乳品", "pack_level": "single"},
                    ],
                    ensure_ascii=False,
                ),
                "seed_conflict",
            ),
        )
        con.commit()
    finally:
        con.close()
    return db_path


def test_tabular_import_gtin_enrichment_conflict_guard_and_zero_growth_idempotency(
    app_engine: Engine,
    seed: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = str(seed.tenant_id)  # type: ignore[attr-defined]

    cat_db = _write_v2_catalog_sqlite(tmp_path / "inst" / "catalog" / CATALOG_DEFAULT_FILENAME)
    monkeypatch.setenv(ENV_GTIN_CATALOG_PATH, str(cat_db))

    pkg = StandardPackage(
        tenant_id=tenant,
        batch_hash=f"wo68-{tenant}",
        data_cutoff_at="2026-12-26T00:00:00+08:00",
        exporter_name="erp-wo68-test",
        source_system="dealer_csv",
        tables={
            "products": [
                {
                    "sku": "6900000000359",
                    "name": "6900000000359",
                    "base_category": "未分类",
                    "unit_cost": "28.50",
                },
                {
                    "sku": "6900000000588",
                    "name": "6900000000588",
                    "base_category": "未分类",
                    "unit_cost": "45.00",
                },
                {
                    "sku": "SKU-CUSTOM-01",
                    "name": "自有定制礼盒",
                    "base_category": "节庆礼盒",
                    "unit_cost": "88.00",
                },
            ]
        },
    )

    with seed.session() as s, s.begin():  # type: ignore[attr-defined]
        s1 = import_package(s, pkg)
    assert s1.rows_per_table.get("products") == 3

    with rls_session(tenant, "u-admin", "admin", engine=app_engine, read_only=True) as session:
        rows = {
            str(r[0]): (str(r[1]), str(r[2]), list(r[3] or []))
            for r in session.execute(
                text(
                    "SELECT sku, name, base_category, attr_tags"
                    " FROM std_products WHERE tenant_id = :t"
                ),
                {"t": tenant},
            ).all()
        }

    assert rows["6900000000359"][0] == "百岁山 饮用天然矿泉水 570ml*24瓶/箱"
    assert rows["6900000000359"][1] == "饮品/饮用水"
    assert "brand:百岁山" in rows["6900000000359"][2]

    # 冲突条码绝不静默覆盖，原样保留待核
    assert rows["6900000000588"][0] == "6900000000588"
    assert rows["6900000000588"][1] == "未分类"

    # 商户既有有效品名与分类保持不变
    assert rows["SKU-CUSTOM-01"][0] == "自有定制礼盒"
    assert rows["SKU-CUSTOM-01"][1] == "节庆礼盒"

    # 1) 同 batch_hash 原样复导：批次幂等直接跳过且零增行
    with seed.session() as s, s.begin():  # type: ignore[attr-defined]
        s2 = import_package(s, pkg)
    assert s2.skipped_as_duplicate is True
    assert s2.rows_per_table.get("products", 0) == 0

    # 2) 新 batch_hash 同商品复导：行级 ON CONFLICT 严格零增行零脏改
    pkg_b2 = StandardPackage(
        tenant_id=tenant,
        batch_hash=f"wo68-b2-{tenant}",
        data_cutoff_at="2026-12-26T01:00:00+08:00",
        exporter_name="erp-wo68-test",
        source_system="dealer_csv",
        tables=pkg.tables,
    )
    with seed.session() as s, s.begin():  # type: ignore[attr-defined]
        s3 = import_package(s, pkg_b2)
    assert s3.rows_per_table.get("products", 0) == 0
    assert s3.skipped_existing_rows_per_table.get("products") == 3

    # 3) 增量单据同步合成的占位商品行（name==sku, base_category=='未分类', attr_tags=[]）
    #    绝不可覆盖商户已落库的自定义品名、分类及保质期/冷链/自标品牌标签（WO68-P1-01 & P1-02）
    pkg_merchant_master = StandardPackage(
        tenant_id=tenant,
        batch_hash=f"wo68-m1-{tenant}",
        data_cutoff_at="2026-12-26T02:00:00+08:00",
        exporter_name="erp-wo68-test",
        source_system="dealer_csv",
        tables={
            "products": [
                {
                    "sku": "6900000000359",
                    "name": "商户自定简称-百岁山箱装",
                    "base_category": "特通专供矿泉水",
                    "attr_tags": ["shelf_life:360", "cold_chain", "brand:商户自标百岁山"],
                    "unit_cost": "28.50",
                }
            ]
        },
    )
    with seed.session() as s, s.begin():  # type: ignore[attr-defined]
        import_package(s, pkg_merchant_master)

    pkg_incremental_stub = StandardPackage(
        tenant_id=tenant,
        batch_hash=f"wo68-inc1-{tenant}",
        data_cutoff_at="2026-12-26T03:00:00+08:00",
        exporter_name="erp-wo68-test",
        source_system="dealer_csv",
        tables={
            "products": [
                {
                    "sku": "6900000000359",
                    "name": "6900000000359",
                    "base_category": "未分类",
                    "attr_tags": [],
                }
            ]
        },
    )
    with seed.session() as s, s.begin():  # type: ignore[attr-defined]
        s_inc1 = import_package(s, pkg_incremental_stub)
    assert s_inc1.rows_per_table.get("products", 0) == 0
    assert s_inc1.skipped_existing_rows_per_table.get("products") == 1

    with rls_session(tenant, "u-admin", "admin", engine=app_engine, read_only=True) as session:
        m_row = session.execute(
            text(
                "SELECT name, base_category, attr_tags FROM std_products"
                " WHERE tenant_id = :t AND sku = '6900000000359'"
            ),
            {"t": tenant},
        ).one()
    assert str(m_row[0]) == "商户自定简称-百岁山箱装"
    assert str(m_row[1]) == "特通专供矿泉水"
    m_tags = list(m_row[2] or [])
    assert "shelf_life:360" in m_tags
    assert "cold_chain" in m_tags
    assert "brand:商户自标百岁山" in m_tags
    assert "brand:百岁山" not in m_tags
    assert "gtin:6900000000359" in m_tags

    # 4) fallback_catalog 唯一基本单位（units_per_trade == 1）条码可富化内部货号（WO68-P2-01）
    fb_cat = {
        "SRC-BSS-1": {
            "箱": Pack(
                source_sku="SRC-BSS-1",
                sku="SKU-INTERNAL-BSS",
                unit="箱",
                base_unit="箱",
                units_per_trade=Decimal("1"),
                barcode="6900000000359",
                evidence="pack_sheet:1",
            )
        }
    }
    pkg_fb = StandardPackage(
        tenant_id=tenant,
        batch_hash=f"wo68-fb-{tenant}",
        data_cutoff_at="2026-12-26T04:00:00+08:00",
        exporter_name="erp-wo68-test",
        source_system="dealer_csv",
        tables={
            "products": [
                {
                    "sku": "SKU-INTERNAL-BSS",
                    "name": "SKU-INTERNAL-BSS",
                    "base_category": "未分类",
                }
            ]
        },
    )
    with seed.session() as s, s.begin():  # type: ignore[attr-defined]
        import_package(s, pkg_fb, fallback_catalog=fb_cat)
    with rls_session(tenant, "u-admin", "admin", engine=app_engine, read_only=True) as session:
        fb_row = session.execute(
            text(
                "SELECT name, base_category FROM std_products"
                " WHERE tenant_id = :t AND sku = 'SKU-INTERNAL-BSS'"
            ),
            {"t": tenant},
        ).one()
    assert str(fb_row[0]) == "百岁山 饮用天然矿泉水 570ml*24瓶/箱"
    assert str(fb_row[1]) == "饮品/饮用水"


def test_v2_gtin_catalog_endpoints_role_safety_and_unmounted_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = f"t_wo68_api_{uuid.uuid4().hex[:8]}"
    local_pw = "wo68-local-pass-2026"
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", local_pw)
    monkeypatch.delenv(ENV_GTIN_CATALOG_PATH, raising=False)

    inst_with_cat = tmp_path / "inst_mounted"
    _write_v2_catalog_sqlite(inst_with_cat / "catalog" / CATALOG_DEFAULT_FILENAME)

    boss_hdr = _basic_auth_header("boss-01", local_pw)
    sales_hdr = _basic_auth_header("sales-01", local_pw)

    app_sales = create_app(
        config_dir=inst_with_cat,
        local_identity=(tenant, "sales-01", "sales"),
    )
    with TestClient(app_sales) as client:
        r_st = client.get("/api/v2/catalog/gtin-status", headers=sales_hdr)
        assert r_st.status_code == 200
        st_body = r_st.json()
        assert st_body["installed"] is True
        assert st_body["master_count"] == 1
        assert st_body["conflict_count"] == 1
        assert not contains_sensitive_sales_keys(st_body)

        r_hit = client.get("/api/v2/catalog/gtin/6900000000359", headers=sales_hdr)
        assert r_hit.status_code == 200
        hit_body = r_hit.json()
        assert hit_body["status"] == "matched"
        assert hit_body["record"]["brand"] == "百岁山"
        assert not contains_sensitive_sales_keys(hit_body)

        r_srch = client.get(
            "/api/v2/catalog/gtin-search",
            params={"q": "百岁山整箱"},
            headers=sales_hdr,
        )
        assert r_srch.status_code == 200
        srch_body = r_srch.json()
        assert len(srch_body["items"]) == 1
        assert not contains_sensitive_sales_keys(srch_body)

    app_boss = create_app(
        config_dir=inst_with_cat,
        local_identity=(tenant, "boss-01", "boss"),
    )
    with TestClient(app_boss) as client_boss:
        r_cf = client_boss.get("/api/v2/catalog/gtin/6900000000588", headers=boss_hdr)
        assert r_cf.status_code == 200
        assert r_cf.json()["status"] == "conflict"

    # 未挂载目录：100% 静默回退，零 500 报错
    inst_empty = tmp_path / "inst_empty"
    inst_empty.mkdir()
    app_empty = create_app(
        config_dir=inst_empty,
        local_identity=(tenant, "boss-01", "boss"),
    )
    with TestClient(app_empty) as client_fb:
        r_fb = client_fb.get("/api/v2/catalog/gtin-status", headers=boss_hdr)
        assert r_fb.status_code == 200
        assert r_fb.json()["installed"] is False
        assert r_fb.json()["fallback_reason"] == "catalog_not_installed"
