"""WO-22 单轨本体事件日志、自然键、防环/防重叠与清库重放测试。"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from sqlalchemy import text

from shangmao.config import template_dir
from shangmao.instance import events_log_path, init_instance
from shangmao.ontology.event_log import (
    OntologyEvent,
    export_snapshot,
    load_events,
    rebuild_projection,
    record_and_apply,
)
from shangmao.ontology.keys import (
    canonical_customer_key,
    customer_natural_key,
    dim_node_key,
    doc_line_key,
    pack_key,
    party_key,
    source_sku_key,
)
from shangmao.ontology.pack_resolver import check_catalog_conflicts, migrate_catalog_to_events

pytestmark = pytest.mark.unit


def test_natural_keys_and_instance_init(tmp_path: Path) -> None:
    nk1, q1 = customer_natural_key("erp-a", "00037", "兴旺便利店")
    nk2, q2 = customer_natural_key("erp-a", "", "散客")
    assert (nk1, q1) == ("cust:erp-a:00037", "external_code")
    assert (nk2, q2) == ("cust:erp-a:name:散客", "name_fallback")
    assert pack_key("TEA-500", "箱", "瓶", "12.00") == "pack:TEA-500:箱:瓶:12"
    assert doc_line_key("sales_order", "erp-a", "S-1", "2") == "line:sales_order:erp-a:S-1:2"

    inst = tmp_path / "inst"
    init_instance(inst)
    assert (inst / "ontology").is_dir()
    assert (inst / "ontology" / "exports").is_dir()
    # 社区元本体不复制到企业实例目录
    assert not (inst / "ontology" / "core_v1.yaml").exists()


def test_event_log_append_rebuild_and_export(seed, tmp_path: Path) -> None:
    t = seed.tenant_id
    log = events_log_path(tmp_path)
    with seed.session() as s, s.begin():
        pk = pack_key("TEA-500", "箱", "瓶", 12)
        mk = f"{source_sku_key('erp-a', '00037', '箱')}:-infinity"
        events = [
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_PARTY",
                actor="owner",
                evidence_ref="供应商档案",
                payload={
                    "party_key": party_key("manufacturer", "QH"),
                    "party_code": "QH",
                    "name": "青禾饮料厂",
                    "party_kind": "manufacturer",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="CONFIRM_PACK",
                actor="owner",
                evidence_ref="包装单 P-1",
                payload={
                    "pack_key": pk,
                    "canonical_sku": "TEA-500",
                    "unit_name": "箱",
                    "base_unit": "瓶",
                    "units_per_trade": "12",
                    "gtin": "0690000000011",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="CONFIRM_SOURCE_SKU_MAP",
                actor="owner",
                evidence_ref="货号确认",
                payload={
                    "map_key": mk,
                    "source_system": "erp-a",
                    "source_sku": "00037",
                    "source_unit": "箱",
                    "canonical_sku": "TEA-500",
                    "pack_key": pk,
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="MERGE_ENTITY",
                actor="owner",
                evidence_ref="合并单 M-1",
                payload={
                    "entity_type": "customer",
                    "member_key": "cust:erp-a:C01",
                    "canonical_key": canonical_customer_key("XINGWANG"),
                    "is_survivor": True,
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_ALIAS",
                actor="owner",
                evidence_ref="简称表",
                payload={
                    "entity_type": "product",
                    "entity_key": "sku:TEA-500",
                    "alias_text": "青禾小绿瓶",
                    "scope": "company",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION",
                actor="owner",
                evidence_ref="组织架构",
                payload={"dim_key": "route", "name": "业务线路", "target_entity_type": "customer"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                actor="owner",
                evidence_ref="组织架构",
                payload={"dim_key": "route", "code": "EAST", "name": "城东线"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                actor="owner",
                evidence_ref="线路表",
                payload={
                    "entity_type": "customer",
                    "entity_key": canonical_customer_key("XINGWANG"),
                    "dim_key": "route",
                    "node_key": dim_node_key("route", "EAST"),
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="SET_ENTITY_ATTR",
                actor="owner",
                evidence_ref="拜访记录",
                payload={
                    "entity_type": "customer",
                    "entity_key": canonical_customer_key("XINGWANG"),
                    "attr_key": "cooler_count",
                    "value_type": "number",
                    "value": 2,
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="DEFINE_CONCEPT_PARAM",
                actor="owner",
                evidence_ref="老板确认",
                payload={
                    "concept_key": "store_lifecycle",
                    "param_key": "d_active",
                    "param_value": 21,
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="ENABLE_SCENARIO",
                actor="owner",
                evidence_ref="老板启用",
                payload={
                    "template_id": "route_weekly",
                    "title": "城东线周报",
                    "params": {"dim": "route"},
                },
            ),
        ]
        for ev in events:
            record_and_apply(s, log, ev)

        # 清空全部投影并从 events.jsonl 重放，必须 100% 恢复
        rebuilt = rebuild_projection(s, t, load_events(log, tenant_id=t))
        assert rebuilt == len(events)
        assert (
            s.scalar(
                text("SELECT units_per_trade FROM ont_product_packs WHERE tenant_id = :t"),
                {"t": t},
            )
            == 12
        )
        assert (
            s.scalar(
                text(
                    "SELECT value_num FROM ont_entity_attributes"
                    " WHERE tenant_id = :t AND attr_key = 'cooler_count'"
                ),
                {"t": t},
            )
            == 2
        )
        # 首次绑定未给日期，valid_from 默认 -infinity
        vf_str = s.scalar(
            text("SELECT valid_from::text FROM ont_entity_dimension_bindings WHERE tenant_id = :t"),
            {"t": t},
        )
        assert vf_str == "-infinity"

        exported = export_snapshot(s, t, tmp_path / "exports")
        assert len(exported) == 19
        parties_doc = yaml.safe_load((tmp_path / "exports/ont_parties.yaml").read_text())
        assert parties_doc["rows"][0]["name"] == "青禾饮料厂"


def test_dimension_cycle_interval_overlap_and_gtin_conflict(seed, tmp_path: Path) -> None:
    t = seed.tenant_id
    log = events_log_path(tmp_path)
    with seed.session() as s, s.begin():
        record_and_apply(
            s,
            log,
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION",
                actor="owner",
                payload={"dim_key": "zone", "name": "战区", "target_entity_type": "customer"},
            ),
        )
        record_and_apply(
            s,
            log,
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                actor="owner",
                payload={"dim_key": "zone", "code": "A", "name": "A区"},
            ),
        )
        record_and_apply(
            s,
            log,
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                actor="owner",
                payload={
                    "dim_key": "zone",
                    "code": "B",
                    "name": "B区",
                    "parent_node_key": dim_node_key("zone", "A"),
                },
            ),
        )
        with pytest.raises(ValueError, match="循环引用"):
            record_and_apply(
                s,
                log,
                OntologyEvent(
                    tenant_id=t,
                    event_type="UPSERT_DIMENSION_NODE",
                    actor="owner",
                    payload={
                        "dim_key": "zone",
                        "code": "A",
                        "name": "A区",
                        "parent_node_key": dim_node_key("zone", "B"),
                    },
                ),
            )

        # GTIN 冲突拒收
        pk1 = pack_key("SKU-1", "箱", "瓶", 12)
        pk2 = pack_key("SKU-1", "箱", "瓶", 24)
        record_and_apply(
            s,
            log,
            OntologyEvent(
                tenant_id=t,
                event_type="CONFIRM_PACK",
                actor="owner",
                payload={
                    "pack_key": pk1,
                    "canonical_sku": "SKU-1",
                    "unit_name": "箱",
                    "base_unit": "瓶",
                    "units_per_trade": "12",
                    "gtin": "6901234567890",
                },
            ),
        )
        with pytest.raises(ValueError, match=r"条码 .* 对应商品或箱规冲突"):
            record_and_apply(
                s,
                log,
                OntologyEvent(
                    tenant_id=t,
                    event_type="CONFIRM_PACK",
                    actor="owner",
                    payload={
                        "pack_key": pk2,
                        "canonical_sku": "SKU-1",
                        "unit_name": "箱",
                        "base_unit": "瓶",
                        "units_per_trade": "24",
                        "gtin": "6901234567890",
                    },
                ),
            )

        # 来源货号有效区间重叠拒收
        record_and_apply(
            s,
            log,
            OntologyEvent(
                tenant_id=t,
                event_type="CONFIRM_SOURCE_SKU_MAP",
                actor="owner",
                payload={
                    "source_system": "erp-a",
                    "source_sku": "001",
                    "source_unit": "箱",
                    "canonical_sku": "SKU-1",
                    "pack_key": pk1,
                    "valid_from": "2026-10-01",
                    "valid_to": "2026-10-31",
                },
            ),
        )
        with pytest.raises(ValueError, match="有效区间重叠"):
            record_and_apply(
                s,
                log,
                OntologyEvent(
                    tenant_id=t,
                    event_type="CONFIRM_SOURCE_SKU_MAP",
                    actor="owner",
                    payload={
                        "source_system": "erp-a",
                        "source_sku": "001",
                        "source_unit": "箱",
                        "canonical_sku": "SKU-2",
                        "pack_key": pk1,
                        "valid_from": "2026-10-20",
                        "valid_to": "2026-11-30",
                    },
                ),
            )


def test_old_catalog_migration_and_conflict_guard(seed, tmp_path: Path) -> None:
    t = seed.tenant_id
    raw = yaml.safe_load((template_dir() / "customers/_template/erp_mapping.yaml").read_text())
    raw["catalog"] = [
        {
            "source_sku": "001",
            "sku": "TEA-01",
            "unit": "箱",
            "base_unit": "瓶",
            "units_per_trade": 12,
            "barcode": "0000001",
            "evidence": "旧包装单",
        }
    ]
    mapping_file = tmp_path / "mapping.yaml"
    mapping_file.write_text(yaml.safe_dump(raw, allow_unicode=True))
    log = events_log_path(tmp_path)

    with seed.session() as s, s.begin():
        res = migrate_catalog_to_events(
            s, mapping_file, log, tenant_id=t, source_system="erp-a", actor="owner"
        )
        assert res == {"packs": 1, "source_maps": 1}
        assert len(load_events(log, tenant_id=t)) == 2

        # 若旧 catalog 后续被改成与本体日志不一致的箱规，lint 冲突检查必报错
        raw["catalog"][0]["units_per_trade"] = 24
        mapping_file.write_text(yaml.safe_dump(raw, allow_unicode=True))
        from shangmao.ingest.source_reader import load_mapping

        conflicts = check_catalog_conflicts(s, t, "erp-a", load_mapping(mapping_file).catalog)
        assert len(conflicts) == 1
        assert "冲突" in conflicts[0]
