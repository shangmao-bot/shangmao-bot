"""商贸Bot 知识库双向脱敏回流 Phase 1 单元测试（纯本地无 PG 依赖）。"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from shangmao.api.cockpit_auth import contains_sensitive_sales_keys
from shangmao.diagnosis.flywheel_store import export_desensitized_kb_sync_pack_db
from shangmao.diagnosis.kb_feedback_v3 import (
    check_kb_feedback_export_gate,
    derive_instance_pseudo_id,
    export_v3_feedback_pack_db,
    load_locked_feedback_taxonomy,
    make_salted_ref,
    preview_v3_feedback_pack_db,
    resolve_instance_secret,
    scan_export_text_fail_closed,
    validate_and_build_v3_pack,
)
from shangmao.v2_config import ConfigCandidate, compile_config, write_lock_file

_SECRET = "unit_test_secret_key_0123456789abcdef"


def _write_tenant_lock(config_dir: Path, tenant_id: str, mode: str) -> None:
    compiled = compile_config(
        tenant_id,
        [
            ConfigCandidate(
                "security.deployment_mode",
                mode,
                "L1_security_and_safety_floor",
                "unit_test",
                signoff_owner="boss-1",
                evidence_ref="EV-01",
            )
        ],
        available_evidence_refs={"EV-01"},
        allowed_signoff_owners={"boss-1"},
    )
    write_lock_file(compiled, config_dir / "customers" / tenant_id)


def _sample_item(
    *, title: str = "多品牌商内勤集中代录单排雷", erp: str | None = None
) -> dict[str, Any]:
    if erp is not None:
        core = {
            "category_l1_code": None,
            "channel_l1_code": None,
            "scale_band_coarse": "large",
            "ontology_layer": "org",
            "city_tier_3band": None,
            "erp_family": erp,
        }
    else:
        core = {
            "category_l1_code": "soft_drinks",
            "channel_l1_code": "traditional_trade_network",
            "scale_band_coarse": "large",
            "ontology_layer": "org",
            "city_tier_3band": "tier_1_and_new1",
            "erp_family": None,
        }
    return {
        "export_core": core,
        "ontology_meta": {
            "strategy_domain": "org_incentive",
            "knowledge_form": "pathology_case",
            "mechanism_chain_tags": ["clerk_centralized_entry", "nominal_vs_actor_drift"],
            "primary_roles": ["dealer_boss", "sales_rep"],
            "observed_quarter": "2026-Q4",
            "source_month": "2026-12",
        },
        "payload": {
            "title": title,
            "symptom": "后台制单账号集中在少数节点，与主档归属交叉比对产生大面积虚假漂移告警。",
            "mechanism": "外勤报单与内勤集中制单属正常分工，先设豁免再查真外勤漂移。",
            "condition_valid": "适用：存在集中制单且未强制移动端直开单的流通商。",
            "condition_counter": "反例：全员强制车销端现场开单团队仍属真实串区风险。",
            "tool_proposal_ref": make_salted_ref("smb:tool:", _SECRET, "clerk_tool_v1"),
        },
    }


def test_export_gate_fail_closed_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SMB_KB_FEEDBACK_ENABLED", raising=False)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    with pytest.raises(PermissionError, match="SMB_KB_FEEDBACK_ENABLED"):
        check_kb_feedback_export_gate("t1", config_dir=tmp_path)

    monkeypatch.setenv("SMB_KB_FEEDBACK_ENABLED", "1")
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    with pytest.raises(PermissionError, match="SMB_ZERO_EGRESS"):
        check_kb_feedback_export_gate("t1", config_dir=tmp_path)

    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    missing_dir = tmp_path / "missing"
    with pytest.raises(PermissionError, match="Fail-Closed"):
        check_kb_feedback_export_gate("t1", config_dir=missing_dir)

    # P1-3: 目录存在但缺租户 effective_config.lock.yaml 必须 Fail-Closed 拦截
    with pytest.raises(PermissionError, match="策略锁文件"):
        check_kb_feedback_export_gate("t1", config_dir=tmp_path)

    # 锁定为 pure_on_premise_template_only 必须拦截
    _write_tenant_lock(tmp_path, "t1", "pure_on_premise_template_only")
    with pytest.raises(PermissionError, match="pure_on_premise_template_only"):
        check_kb_feedback_export_gate("t1", config_dir=tmp_path)

    # P0-1: 旧 kb-sync-pack 通道同样受完整门禁阻断
    mock_session = MagicMock()
    with pytest.raises(PermissionError, match="pure_on_premise_template_only"):
        export_desensitized_kb_sync_pack_db(
            mock_session, "t1", role="boss", mark_exported=False, config_dir=tmp_path
        )

    # 显式解锁后允许通过门禁
    _write_tenant_lock(tmp_path, "t2", "local_db_masked_domestic_api")
    check_kb_feedback_export_gate("t2", config_dir=tmp_path)


def test_taxonomy_sha256_lock_rejects_tamper(tmp_path: Path) -> None:
    _, expected = load_locked_feedback_taxonomy()
    assert len(expected) == 64

    src_yaml = (
        Path(__file__).resolve().parents[2]
        / "configs_v2"
        / "specs"
        / "ontology_feedback_taxonomy_v1.yaml"
    )
    (tmp_path / "ontology_feedback_taxonomy_v1.yaml").write_bytes(
        src_yaml.read_bytes() + b"\n# tampered\n"
    )
    (tmp_path / "ontology_feedback_taxonomy_v1.sha256").write_text(
        expected + "\n", encoding="utf-8"
    )
    with pytest.raises(PermissionError, match="哈希锁失配"):
        load_locked_feedback_taxonomy(tmp_path)


def test_master_dictionary_and_numeric_scrub_blocks_leaks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    terms = ["宏远烟酒商行", "王小强", "SKU-9088"]
    assert "master_entity_leak" in scan_export_text_fail_closed(
        "宏远烟酒商行出现大量退货", master_terms=terms
    )
    assert "master_entity_leak" in scan_export_text_fail_closed(
        "业务员王小强名下客户掉单", master_terms=terms
    )
    assert "numeric_or_currency_forbidden" in scan_export_text_fail_closed(
        "返点百分之三点五或底价42.5元引发倒挂", master_terms=terms
    )
    assert "numeric_or_currency_forbidden" in scan_export_text_fail_closed(
        "超过三十家门店同时退货", master_terms=terms
    )
    # P2-1: 全角数字与无单位中文数字大数
    assert "numeric_or_currency_forbidden" in scan_export_text_fail_closed(
        "单批压货高达４２箱仍未消化", master_terms=terms
    )
    assert "numeric_or_currency_forbidden" in scan_export_text_fail_closed(
        "覆盖区域内三千多家网点同时补货", master_terms=terms
    )
    assert "forbidden_client_tcand_code" in scan_export_text_fail_closed(
        "建议启用 T-cand-8001 规则", master_terms=terms
    )
    assert "pii_or_path_detected" in scan_export_text_fail_closed(
        "联系 13812345678 核对", master_terms=terms
    )

    # P2-4: 短 SMB_INSTANCE_SECRET 禁止静默回落
    monkeypatch.setenv("SMB_INSTANCE_SECRET", "short")
    with pytest.raises(ValueError, match="16"):
        resolve_instance_secret()


def test_validate_and_build_v3_pack_rules() -> None:
    pack = validate_and_build_v3_pack(
        instance_secret=_SECRET,
        raw_items=[_sample_item()],
        master_terms=["宏远商贸"],
    )
    assert pack["wire_payload_version"] == "3.0.0"
    assert pack["instance_pseudo_id"] == derive_instance_pseudo_id(_SECRET)
    assert pack["auto_applied"] is False
    assert pack["items"][0]["record_id"].startswith("smb:mech:")
    assert contains_sensitive_sales_keys(pack) == []

    # 治理卡允许单独携带 erp_family
    gov_pack = validate_and_build_v3_pack(
        instance_secret=_SECRET,
        raw_items=[_sample_item(erp="zhoupu")],
        master_terms=[],
    )
    assert gov_pack["items"][0]["export_core"]["erp_family"] == "zhoupu"

    # erp_family 与品类混带必须拦截
    bad_erp = _sample_item()
    bad_erp["export_core"]["erp_family"] = "zhoupu"
    with pytest.raises(ValueError, match="erp_family 仅限"):
        validate_and_build_v3_pack(instance_secret=_SECRET, raw_items=[bad_erp])

    # 非闭集标签拦截
    bad_tag = _sample_item()
    bad_tag["ontology_meta"]["mechanism_chain_tags"] = ["free_text_tag"]
    with pytest.raises(ValueError, match="24 项闭集"):
        validate_and_build_v3_pack(instance_secret=_SECRET, raw_items=[bad_tag])

    # 重复标签拦截（P2-6）
    dup_tag = _sample_item()
    dup_tag["ontology_meta"]["mechanism_chain_tags"] = [
        "clerk_centralized_entry",
        "clerk_centralized_entry",
    ]
    with pytest.raises(ValueError, match="重复"):
        validate_and_build_v3_pack(instance_secret=_SECRET, raw_items=[dup_tag])

    # 超过 50 条拦截
    too_many = [_sample_item(title=f"机理样本_{i}") for i in range(51)]
    with pytest.raises(ValueError, match="50"):
        validate_and_build_v3_pack(instance_secret=_SECRET, raw_items=too_many)

    # 客户端自编 T-cand-* 拦截
    bad_tool = _sample_item()
    bad_tool["payload"]["tool_proposal_ref"] = "T-cand-8001"
    with pytest.raises(ValueError, match="tool_proposal_ref"):
        validate_and_build_v3_pack(instance_secret=_SECRET, raw_items=[bad_tool])


def test_preview_and_export_requires_matching_hash_and_writes_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SMB_KB_FEEDBACK_ENABLED", "1")
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    _write_tenant_lock(tmp_path, "t1", "local_db_masked_domestic_api")

    mock_session = MagicMock()
    mock_session.execute.return_value.all.return_value = []
    mock_session.execute.return_value.mappings.return_value.all.return_value = []
    mock_session.execute.return_value.mappings.return_value.first.return_value = None

    preview = preview_v3_feedback_pack_db(
        mock_session,
        "t1",
        role="boss",
        config_dir=tmp_path,
        instance_secret=_SECRET,
        explicit_items=[_sample_item()],
    )
    pv_sha = preview["preview_sha256"]
    assert len(pv_sha) == 64

    with pytest.raises(ValueError, match="preview_sha256"):
        export_v3_feedback_pack_db(
            mock_session,
            "t1",
            role="boss",
            actor_id="boss-1",
            config_dir=tmp_path,
            instance_secret=_SECRET,
            preview_sha256="0" * 64,
            explicit_items=[_sample_item()],
        )

    res = export_v3_feedback_pack_db(
        mock_session,
        "t1",
        role="boss",
        actor_id="boss-1",
        config_dir=tmp_path,
        instance_secret=_SECRET,
        preview_sha256=pv_sha,
        explicit_items=[_sample_item()],
    )
    expected_eid = f"kbexp_{hashlib.sha256(f't1|{pv_sha}'.encode('utf-8')).hexdigest()[:20]}"
    assert res["pack_sha256"] == pv_sha
    assert res["export_id"] == expected_eid
    assert res["idempotent_replay"] is False
    # P1-1: 不同租户对相同内容生成不同 export_id
    other_eid = f"kbexp_{hashlib.sha256(f't2|{pv_sha}'.encode('utf-8')).hexdigest()[:20]}"
    assert expected_eid != other_eid

    # P1-2: explicit_items=None 时同 preview_sha256 重试走幂等重放
    mock_session.execute.return_value.mappings.return_value.first.return_value = {
        "export_id": expected_eid,
        "pack_sha256": pv_sha,
        "approved_by": "boss-1",
        "approved_role": "boss",
        "exported_item_count": 1,
    }
    replay = export_v3_feedback_pack_db(
        mock_session,
        "t1",
        role="boss",
        actor_id="boss-1",
        config_dir=tmp_path,
        instance_secret=_SECRET,
        preview_sha256=pv_sha,
        explicit_items=None,
    )
    assert replay["idempotent_replay"] is True
    assert replay["export_id"] == expected_eid

    executed_sqls = [str(call.args[0]) for call in mock_session.execute.call_args_list]
    assert any("INSERT INTO diag_kb_export_approvals" in sql for sql in executed_sqls)
