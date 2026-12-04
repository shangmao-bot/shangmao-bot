"""「按机制找连接」经营诊断 PostgreSQL + RLS + FastAPI + CLI 契约测试。

验证点：
1. 复用现有 PostgreSQL 表（std_customers / v_canonical_customers / std_products / std_deliveries /
   std_inventory_snapshots / ont_external_id_links / ont_product_source_maps / ont_product_packs /
   kb_company_customer_facts）按需只读取证，不新建表、不改生产权限；
2. 内核只读事务强锁（transaction_read_only=on），非只读事务直接 Fail-Closed 抛 PermissionError；
3. FORCE RLS 岗位隔离：sales 仅能诊断本人辖区门店（跨片区 404/LookupError），
   且返回载荷零成本/毛利/财务敏感键；
4. 跨表可靠标识对应：已登记外部映射正常对齐；未登记时即使店名/日期相近也绝不合并，
   单列 unmapped_records；
5. FastAPI /api/v2/diagnosis/{skills,mechanism,benchmark}（含 CSRF 与岗位门禁）
   及 CLI `smb v2 diagnose-{mechanism,benchmark}` 全链路跑通。
"""

from __future__ import annotations

import base64
import json
import sys
from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import contains_sensitive_keys
from shangmao.cli import main as cli_main
from shangmao.db.session import rls_session
from shangmao.diagnosis import diagnose_case_from_db, render_report_for_role
from shangmao.eval_v2.fluff_lint import lint_media_fluff
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.knowledge.confirmation import confirm_matter, create_matter
from shangmao.knowledge.personal_kb import add_record
from shangmao.llm.verifier import verify_text
from shangmao.ontology.attribution import tag_fact_products

pytestmark = pytest.mark.contract

_CSRF = {"X-SMB-CSRF": "1"}


def _basic_auth(user: str, password: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _seed_diagnosis_tenant(seed: Any) -> dict[str, str]:
    """造齐两家终端门店（分属两名业务员）、两种商品、发货单、仓库存、本体外部映射与已核现场事实。"""
    t = str(seed.tenant_id)
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"diag-{t}",
                data_cutoff_at="2026-11-17T23:59:59+08:00",
                exporter_name="erp-diag-test",
                source_system="erp_demo",
                tables={
                    "customers": [
                        {
                            "external_code": "ST-A",
                            "name": "桥南串吧A店",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-B",
                            "name": "桥北烤串B店",
                            "customer_role": "terminal",
                        },
                    ],
                    "products": [
                        {
                            "sku": "SKU-DY-520G",
                            "name": "大窑嘉宾 520ml 玻璃瓶",
                            "base_category": "碳酸饮料",
                            "unit_cost": "3.00",
                        },
                        {
                            "sku": "SKU-TEA-500P",
                            "name": "山泉冷泡乌龙茶 500ml PET瓶",
                            "base_category": "无糖茶饮",
                            "unit_cost": "2.50",
                        },
                    ],
                    "warehouses": [{"name": "中心主仓", "warehouse_type": "main"}],
                    "sales_orders": [
                        {
                            "doc_no": "SO-DIAG-01",
                            "business_date": "2026-11-08",
                            "customer_name": "桥南串吧A店",
                        },
                        {
                            "doc_no": "SO-DIAG-02",
                            "business_date": "2026-11-08",
                            "customer_name": "桥北烤串B店",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-DIAG-01",
                            "line_no": "1",
                            "sku": "SKU-DY-520G",
                            "trade_unit": "箱",
                            "trade_qty": "4",
                            "trade_unit_price": "48.00",
                            "base_unit": "瓶",
                            "base_qty": "48",
                            "unit_cost": "3.00",
                        },
                        {
                            "doc_no": "SO-DIAG-02",
                            "line_no": "1",
                            "sku": "SKU-TEA-500P",
                            "trade_unit": "箱",
                            "trade_qty": "3",
                            "trade_unit_price": "45.00",
                            "base_unit": "瓶",
                            "base_qty": "36",
                            "unit_cost": "2.50",
                        },
                    ],
                    "deliveries": [
                        {
                            "doc_no": "DLV-DIAG-01",
                            "business_date": "2026-11-09",
                            "warehouse_name": "中心主仓",
                            "sales_order_doc": "SO-DIAG-01",
                        },
                        {
                            "doc_no": "DLV-DIAG-02",
                            "business_date": "2026-11-09",
                            "warehouse_name": "中心主仓",
                            "sales_order_doc": "SO-DIAG-02",
                        },
                    ],
                    "delivery_lines": [
                        {
                            "doc_no": "DLV-DIAG-01",
                            "sku": "SKU-DY-520G",
                            "base_qty": "48",
                            "order_doc_no": "SO-DIAG-01",
                            "line_trade_qty": "4",
                        },
                        {
                            "doc_no": "DLV-DIAG-02",
                            "sku": "SKU-TEA-500P",
                            "base_qty": "36",
                            "order_doc_no": "SO-DIAG-02",
                            "line_trade_qty": "3",
                        },
                    ],
                    "inventory_snapshots": [
                        {
                            "snapshot_date": "2026-11-16",
                            "warehouse_name": "中心主仓",
                            "sku": "SKU-DY-520G",
                            "on_hand": "600",
                            "allocated": "0",
                            "available": "600",
                        },
                        {
                            "snapshot_date": "2026-11-16",
                            "warehouse_name": "中心主仓",
                            "sku": "SKU-TEA-500P",
                            "on_hand": "400",
                            "allocated": "0",
                            "available": "400",
                        },
                    ],
                },
            ),
        )

        # 查出两家门店 ID 并做片区分配（rep-1 管 A 店，rep-2 管 B 店）
        cid_a = int(
            s.execute(
                text(
                    "SELECT customer_id FROM std_customers"
                    " WHERE tenant_id = :t AND external_code = 'ST-A'"
                ),
                {"t": t},
            ).scalar_one()
        )
        cid_b = int(
            s.execute(
                text(
                    "SELECT customer_id FROM std_customers"
                    " WHERE tenant_id = :t AND external_code = 'ST-B'"
                ),
                {"t": t},
            ).scalar_one()
        )
        for cid, rep in ((cid_a, "rep-1"), (cid_b, "rep-2")):
            s.execute(
                text(
                    'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                    "exporter_name, batch_hash) SELECT CAST(:t AS text), now(), 'test-fixture',"
                    " 'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS (SELECT 1 FROM "
                    'sync_batches WHERE tenant_id = CAST(:t AS text)) ON CONFLICT (tenant_id, '
                    'batch_hash) DO NOTHING RETURNING batch_id), _b AS (SELECT batch_id FROM '
                    '_ins UNION ALL SELECT batch_id FROM sync_batches WHERE tenant_id = CAST(:t'
                    ' AS text)) INSERT INTO std_assignments (tenant_id, customer_id, '
                    'rep_user_id, valid_from, assignment_source, import_batch_id) VALUES (:t, '
                    ":c, :r, '2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1))"
                ),
                {"t": t, "c": cid, "r": rep},
            )

        # 为 A 店和 SKU-DY-520G 写入已确认跨系统可靠映射（外部ID/包装/来源映射）
        ck_a = str(
            s.execute(
                text(
                    "SELECT canonical_key FROM v_canonical_customers"
                    " WHERE tenant_id = :t AND customer_id = :c"
                ),
                {"t": t, "c": cid_a},
            ).scalar_one()
        )
        ck_b = str(
            s.execute(
                text(
                    "SELECT canonical_key FROM v_canonical_customers"
                    " WHERE tenant_id = :t AND customer_id = :c"
                ),
                {"t": t, "c": cid_b},
            ).scalar_one()
        )

        s.execute(
            text(
                """
                INSERT INTO ont_external_id_links
                  (tenant_id, link_key, entity_type, entity_key, external_system, external_id,
                   status, evidence_ref, confirmed_by)
                VALUES
                  (:t, 'ext-a-menu', 'customer', :ck_a, 'qr_menu_saas', 'MENU-ST-A',
                   'confirmed_by_instance', 'signed_store_binding_a', 'boss-1'),
                  (:t, 'ext-a-pos',  'customer', :ck_a, 'store_pos',    'POS-ST-A',
                   'confirmed_by_instance', 'signed_pos_binding_a',   'boss-1')
                """
            ),
            {"t": t, "ck_a": ck_a},
        )
        s.execute(
            text(
                """
                INSERT INTO ont_product_packs
                  (tenant_id, pack_key, canonical_sku, unit_name, base_unit, units_per_trade,
                   gtin, status, evidence_ref, confirmed_by)
                VALUES
                  (:t, 'pack:SKU-DY-520G:瓶:瓶:1', 'SKU-DY-520G', '瓶', '瓶', 1,
                   '6900000520001', 'confirmed', 'barcode_scan_dy', 'boss-1'),
                  (:t, 'pack:SKU-TEA-500P:瓶:瓶:1', 'SKU-TEA-500P', '瓶', '瓶', 1,
                   '6900000500881', 'confirmed', 'barcode_scan_tea', 'boss-1')
                """
            ),
            {"t": t},
        )
        s.execute(
            text(
                """
                INSERT INTO ont_product_source_maps
                  (tenant_id, map_key, source_system, source_sku, source_unit,
                   canonical_sku, pack_key, status, evidence_ref, confirmed_by)
                VALUES
                  (:t, 'map-dy-menu', 'qr_menu_saas', 'M-DY-520', '瓶',
                   'SKU-DY-520G', 'pack:SKU-DY-520G:瓶:瓶:1', 'confirmed', 'menu_map_dy', 'boss-1'),
                  (:t, 'map-dy-pos',  'store_pos',    'POS-DY-520', '瓶',
                   'SKU-DY-520G', 'pack:SKU-DY-520G:瓶:瓶:1', 'confirmed', 'pos_map_dy', 'boss-1')
                """
            ),
            {"t": t},
        )

        # 写入 A 店的已确认公司现场事实（复用 5 秒确认卡通道）
        s.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": t})
        s.execute(text("SELECT set_config('app.user_id', 'rep-1', true)"))
        rec = add_record(
            s,
            t,
            "rep-1",
            source="wecom_note",
            content="桥南串吧A店冰柜满排面陈列大窑520ml，扫码点单看不到该规格",
            recorded_at="2026-11-13T10:00:00+08:00",
            idempotency_key=f"diag-rec-{t}",
        )
        matter_id = create_matter(
            s,
            t,
            cid_a,
            matter_text="冰柜满排面但扫码点单页找不到该规格",
            source_record_id=rec.record_id,
            created_by="rep-1",
        )
        fact_id = confirm_matter(s, matter_id, confirmed_by="rep-1")
        s.execute(
            text(
                "UPDATE kb_company_customer_facts"
                " SET created_at = TIMESTAMPTZ '2026-11-13 10:05:00+08'"
                " WHERE tenant_id = :t AND fact_id = :fid"
            ),
            {"t": t, "fid": fact_id},
        )
        tag_fact_products(s, t, fact_id, ["SKU-DY-520G"])

    return {"tenant": t, "ck_a": ck_a, "ck_b": ck_b}


def test_db_readonly_guard_rls_and_ontology_mapping_contract(
    seed: Any, app_engine: Any
) -> None:
    info = _seed_diagnosis_tenant(seed)
    t = info["tenant"]
    ck_a = info["ck_a"]
    ck_b = info["ck_b"]

    terminal_obs_a: dict[str, list[dict[str, Any]]] = {
        "display_inventory": [
            {
                "source_table": "terminal_display_inventory_snapshot",
                "record_id": "DISP-DB-01",
                "business_date": "2026-11-13",
                "external_system": "store_pos",
                "external_store_id": "POS-ST-A",
                "source_sku": "POS-DY-520",
                "source_unit": "瓶",
                "on_hand_qty": "36",
                "display_visible": "good",
                "raw_material_ref": "visit_photo://sim/st_a_cooler.jpg",
            }
        ],
        "menu_availability": [
            {
                "source_table": "terminal_menu_status_snapshot",
                "record_id": "MENU-DB-01",
                "business_date": "2026-11-14",
                "external_system": "qr_menu_saas",
                "external_store_id": "MENU-ST-A",
                "source_sku": "M-DY-520",
                "source_unit": "瓶",
                "channel": "catering_qr_menu",
                "is_listed": True,
                "is_orderable": False,
                "menu_status_code": "sold_out_locked",
                "raw_material_ref": "menu_snapshot://qr_menu_saas/MENU-ST-A/2026-11-14",
            }
        ],
        "pos_sales": [
            {
                "source_table": "terminal_pos_sales",
                "record_id": "POS-20261116-91",
                "business_date": "2026-11-16",
                "external_system": "store_pos",
                "external_store_id": "POS-ST-A",
                "source_sku": "POS-DY-520",
                "source_unit": "瓶",
                "channel": "catering_qr_menu",
                "sold_qty": "0",
                "sales_cents": 0,
                "peer_baseline_qty": "18",
                "raw_material_ref": "pos_export://store_pos/POS-ST-A/20261110_20261117",
            }
        ],
    }

    # 1) 非只读事务必须 Fail-Closed 拒绝（防绕过只读边界）
    with (
        rls_session(t, "boss-1", "boss", engine=app_engine, read_only=False) as rw_sess,
        pytest.raises(PermissionError, match="transaction_read_only=on"),
    ):
        diagnose_case_from_db(
            rw_sess,
            t,
            case_id="DB-RW-BLOCK",
            store_canonical_key=ck_a,
            canonical_sku="SKU-DY-520G",
            channel="catering_qr_menu",
            window_start=date(2026, 11, 10),
            window_end=date(2026, 11, 17),
            role="boss",
            terminal_observations=terminal_obs_a,
        )

    # 2) 只读事务下：复用 PG 发货单、库存、本体映射与公司事实，精准命中「点得了」入口故障
    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as ro_sess:
        rep = diagnose_case_from_db(
            ro_sess,
            t,
            case_id="DB-CASE-A",
            store_canonical_key=ck_a,
            canonical_sku="SKU-DY-520G",
            channel="catering_qr_menu",
            window_start=date(2026, 11, 10),
            window_end=date(2026, 11, 17),
            role="boss",
            terminal_observations=terminal_obs_a,
            terminal_data_authenticity="simulated",
        )
    assert rep.current_judgment.fault_stage == "orderable"
    assert rep.priority_action.action_kind == "check_ordering_entry"
    ev_tables = {e.source_table for e in rep.case_evidence}
    assert {
        "std_deliveries",
        "std_inventory_snapshots",
        "kb_company_customer_facts",
        "terminal_display_inventory_snapshot",
        "terminal_menu_status_snapshot",
        "terminal_pos_sales",
    }.issubset(ev_tables)
    assert any(e.record_id == "DLV-DIAG-01" for e in rep.case_evidence)
    summary_txt = rep.render_verified_summary_text()
    v_facts = rep.to_verifier_facts()
    assert verify_text(summary_txt, [v_facts]).ok
    assert lint_media_fluff(summary_txt, tool_facts=v_facts).ok

    # 3) 仅查 ERP（无终端菜单/POS 快照）：诚实披露 erp_only_partial 并输出待核临时判断
    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as ro_sess:
        rep_erp_only = diagnose_case_from_db(
            ro_sess,
            t,
            case_id="DB-ERP-ONLY",
            store_canonical_key=ck_a,
            canonical_sku="SKU-DY-520G",
            channel="catering_qr_menu",
            window_start=date(2026, 11, 10),
            window_end=date(2026, 11, 17),
            role="boss",
        )
    assert rep_erp_only.data_authenticity == "erp_only_partial"
    assert rep_erp_only.current_judgment.status == "provisional_insufficient_data"
    assert rep_erp_only.priority_action.action_kind == "verify_missing_menu_or_mapping"
    assert rep_erp_only.aligned_metrics.erp_delivered_qty is not None
    assert rep_erp_only.aligned_metrics.menu_orderable is None
    assert rep_erp_only.aligned_metrics.pos_sold_qty is None

    # 4) B 店未登记 ont_external_id_links：即使传入店名相近记录也绝不强行合并，单列 unmapped_records
    fuzzy_obs_b: dict[str, list[dict[str, Any]]] = {
        "menu_availability": [
            {
                "source_table": "terminal_menu_status_snapshot",
                "record_id": "MENU-FUZZY-B",
                "business_date": "2026-11-14",
                "external_system": "qr_menu_saas",
                "external_store_id": "UNKNOWN-B-999",
                "raw_store_name": "桥北烤串B店",
                "source_sku": "M-TEA-FUZZY",
                "raw_sku_name": "山泉冷泡乌龙茶",
                "channel": "catering_qr_menu",
                "is_listed": True,
                "is_orderable": False,
                "raw_material_ref": "menu://fuzzy/b",
            }
        ]
    }
    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as ro_sess:
        rep_b = diagnose_case_from_db(
            ro_sess,
            t,
            case_id="DB-CASE-B-UNMAPPED",
            store_canonical_key=ck_b,
            canonical_sku="SKU-TEA-500P",
            channel="catering_qr_menu",
            window_start=date(2026, 11, 10),
            window_end=date(2026, 11, 17),
            role="boss",
            terminal_observations=fuzzy_obs_b,
            terminal_data_authenticity="simulated",
        )
    assert rep_b.current_judgment.fault_stage == "pending_verification"
    assert rep_b.aligned_metrics.menu_orderable is None
    assert len(rep_b.unmapped_records) == 1
    assert rep_b.unmapped_records[0].record_id == "MENU-FUZZY-B"

    # 5) FORCE RLS 隔离：rep-1(sales) 可诊断 A 店（零敏感键），查 B 店被 RLS 拦断
    with rls_session(t, "rep-1", "sales", engine=app_engine, read_only=True) as sales_sess:
        rep_sales_a = diagnose_case_from_db(
            sales_sess,
            t,
            case_id="DB-SALES-A",
            store_canonical_key=ck_a,
            canonical_sku="SKU-DY-520G",
            channel="catering_qr_menu",
            window_start=date(2026, 11, 10),
            window_end=date(2026, 11, 17),
            role="sales",
            terminal_observations=terminal_obs_a,
            terminal_data_authenticity="simulated",
        )
        sales_payload = render_report_for_role(rep_sales_a, "sales")
        assert contains_sensitive_keys(sales_payload, "sales") == []
        assert sales_payload["priority_action"]["action_kind"] == "check_ordering_entry"

        with pytest.raises(LookupError):
            diagnose_case_from_db(
                sales_sess,
                t,
                case_id="DB-SALES-B-BLOCKED",
                store_canonical_key=ck_b,
                canonical_sku="SKU-TEA-500P",
                channel="catering_qr_menu",
                window_start=date(2026, 11, 10),
                window_end=date(2026, 11, 17),
                role="sales",
            )


def test_v2_api_and_cli_wiring_for_mechanism_diagnosis(
    seed: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "pw-diag")
    info = _seed_diagnosis_tenant(seed)
    t = info["tenant"]
    ck_a = info["ck_a"]
    ck_b = info["ck_b"]

    boss_app = create_app(local_identity=(t, "boss-1", "boss"))
    sales_app = create_app(local_identity=(t, "rep-1", "sales"))
    boss_client = TestClient(boss_app)
    sales_client = TestClient(sales_app)
    boss_basic = _basic_auth("boss-1", "pw-diag")
    sales_basic = _basic_auth("rep-1", "pw-diag")
    boss_hdr = {**boss_basic, **_CSRF}
    sales_hdr = {**sales_basic, **_CSRF}

    # 1) GET /api/v2/diagnosis/skills
    r_skills = boss_client.get("/api/v2/diagnosis/skills", headers=boss_basic)
    assert r_skills.status_code == 200, r_skills.text
    skills_body = r_skills.json()
    assert skills_body["read_only"] is True
    assert skills_body["auto_writeback_allowed"] is False
    assert any(s["skill_id"] == "stocked_not_selling" for s in skills_body["skills"])

    # 2) POST /api/v2/diagnosis/mechanism 强制同源 CSRF
    req_body = {
        "case_id": "API-CASE-A",
        "store_canonical_key": ck_a,
        "canonical_sku": "SKU-DY-520G",
        "channel": "catering_qr_menu",
        "window_start": "2026-11-10",
        "window_end": "2026-11-17",
        "terminal_data_authenticity": "simulated",
        "terminal_observations": {
            "display_inventory": [
                {
                    "source_table": "terminal_display_inventory_snapshot",
                    "record_id": "DISP-API-01",
                    "business_date": "2026-11-13",
                    "external_system": "store_pos",
                    "external_store_id": "POS-ST-A",
                    "source_sku": "POS-DY-520",
                    "source_unit": "瓶",
                    "on_hand_qty": "36",
                    "display_visible": "good",
                    "raw_material_ref": "visit_photo://sim/api_a.jpg",
                }
            ],
            "menu_availability": [
                {
                    "source_table": "terminal_menu_status_snapshot",
                    "record_id": "MENU-API-01",
                    "business_date": "2026-11-14",
                    "external_system": "qr_menu_saas",
                    "external_store_id": "MENU-ST-A",
                    "source_sku": "M-DY-520",
                    "source_unit": "瓶",
                    "channel": "catering_qr_menu",
                    "is_listed": True,
                    "is_orderable": False,
                    "menu_status_code": "sold_out_locked",
                    "raw_material_ref": "menu_snapshot://sim/api_a",
                }
            ],
            "pos_sales": [
                {
                    "source_table": "terminal_pos_sales",
                    "record_id": "POS-20261116-88",
                    "business_date": "2026-11-16",
                    "external_system": "store_pos",
                    "external_store_id": "POS-ST-A",
                    "source_sku": "POS-DY-520",
                    "source_unit": "瓶",
                    "channel": "catering_qr_menu",
                    "sold_qty": "0",
                    "sales_cents": 0,
                    "peer_baseline_qty": "18",
                    "raw_material_ref": "pos_export://sim/api_a",
                }
            ],
        },
    }
    r_no_csrf = boss_client.post(
        "/api/v2/diagnosis/mechanism",
        headers=boss_basic,
        json=req_body,
    )
    assert r_no_csrf.status_code == 403

    r_ok = boss_client.post("/api/v2/diagnosis/mechanism", headers=boss_hdr, json=req_body)
    assert r_ok.status_code == 200, r_ok.text
    diag_data = r_ok.json()
    assert diag_data["read_only"] is True
    assert diag_data["auto_writeback_allowed"] is False
    assert diag_data["current_judgment"]["fault_stage"] == "orderable"
    assert diag_data["priority_action"]["action_kind"] == "check_ordering_entry"

    # 业务员 POST 自己的门店成功且无敏感键，POST 跨片区门店被 RLS 拦截返回 404
    r_sales_ok = sales_client.post("/api/v2/diagnosis/mechanism", headers=sales_hdr, json=req_body)
    assert r_sales_ok.status_code == 200, r_sales_ok.text
    assert contains_sensitive_keys(r_sales_ok.json(), "sales") == []

    req_other_store = {**req_body, "store_canonical_key": ck_b, "canonical_sku": "SKU-TEA-500P"}
    r_sales_404 = sales_client.post(
        "/api/v2/diagnosis/mechanism", headers=sales_hdr, json=req_other_store
    )
    assert r_sales_404.status_code == 404

    # 3) GET /api/v2/diagnosis/benchmark（管理岗 200，业务员 403）
    r_bm = boss_client.get("/api/v2/diagnosis/benchmark", headers=boss_basic)
    assert r_bm.status_code == 200, r_bm.text
    bm_json = r_bm.json()
    assert bm_json["data_authenticity"] == "simulated"
    assert bm_json["is_business_acceptance"] is False
    mech_row = next(a for a in bm_json["aggregates"] if a["method_name"] == "mechanism_diagnosis")
    assert mech_row["all_four_pass_hits"] == 6

    r_bm_sales = sales_client.get("/api/v2/diagnosis/benchmark", headers=sales_basic)
    assert r_bm_sales.status_code == 403

    # 4) CLI `smb v2 diagnose-mechanism`（样例模式 + 查库模式）与 `smb v2 diagnose-benchmark`
    monkeypatch.setattr(
        sys,
        "argv",
        ["smb", "v2", "diagnose-mechanism", "--case-id", "SIM-SNS-04", "--json"],
    )
    assert cli_main() == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["current_judgment"]["fault_stage"] == "orderable"
    assert cli_out["priority_action"]["action_kind"] == "check_ordering_entry"

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "smb",
            "v2",
            "diagnose-mechanism",
            "--tenant",
            t,
            "--store",
            ck_a,
            "--sku",
            "SKU-DY-520G",
            "--start",
            "2026-11-10",
            "--end",
            "2026-11-17",
            "--role",
            "boss",
            "--user",
            "boss-1",
            "--json",
        ],
    )
    assert cli_main() == 0
    db_cli_out = json.loads(capsys.readouterr().out)
    assert db_cli_out["data_authenticity"] == "erp_only_partial"
    assert db_cli_out["current_judgment"]["status"] == "provisional_insufficient_data"

    monkeypatch.setattr(sys, "argv", ["smb", "v2", "diagnose-benchmark", "--json"])
    assert cli_main() == 0
    bm_cli_out = json.loads(capsys.readouterr().out)
    assert bm_cli_out["aggregates"][0]["all_four_pass_hits"] == 6
