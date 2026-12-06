"""0030 知识库回流导出签认表真 PostgreSQL FORCE RLS、Append-Only 与端到端主档脱敏实测。"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, ProgrammingError

from shangmao.diagnosis.kb_feedback_v3 import (
    collect_tenant_master_terms_db,
    export_v3_feedback_pack_db,
    make_salted_ref,
    preview_v3_feedback_pack_db,
)
from shangmao.v2_config import ConfigCandidate, compile_config, write_lock_file
from tests.conftest import RoleSession

_PG_SECRET = "pg_contract_test_secret_0123456789"


def _write_unlocked_cfg(config_dir: Path, tenant_id: str) -> None:
    compiled = compile_config(
        tenant_id,
        [
            ConfigCandidate(
                "security.deployment_mode",
                "local_db_masked_domestic_api",
                "L1_security_and_safety_floor",
                "pg_contract_test",
                signoff_owner="boss-u1",
                evidence_ref="EV-PG-01",
            )
        ],
        available_evidence_refs={"EV-PG-01"},
        allowed_signoff_owners={"boss-u1"},
    )
    write_lock_file(compiled, config_dir / "customers" / tenant_id)


def test_0030_export_approvals_force_rls_and_append_only(
    admin_engine: Engine,
    as_role: RoleSession,
) -> None:
    tenant_id = f"t_pg_{uuid.uuid4().hex[:8]}"
    other_tenant = f"{tenant_id}_other"
    pack_sha = "a" * 64
    eid_t1 = f"kbexp_{'1' * 20}"
    eid_t2 = f"kbexp_{'2' * 20}"
    tax_sha = "b" * 64

    with admin_engine.begin() as conn:
        rls_row = conn.execute(
            text(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                "WHERE relname = 'diag_kb_export_approvals'"
            )
        ).first()
        assert rls_row == (True, True)

    # 1. boss 可在本租户写入并查询签认记录，且 CHECK 约束阻断篡改 preview_sha256
    with as_role(tenant_id, "boss-u1", "boss") as session:
        with pytest.raises(IntegrityError), session.begin_nested():
            session.execute(
                text(
                    """
                    INSERT INTO diag_kb_export_approvals (
                        export_id, tenant_id, instance_pseudo_id, wire_payload_version,
                        taxonomy_sha256, pack_sha256, preview_sha256,
                        approved_by, approved_role, exported_item_count
                    ) VALUES (
                        :eid, :t, 'smb_inst_0123456789abcdef', '3.0.0',
                        :tsha, :psha, :bad_pv, 'boss-u1', 'boss', 1
                    )
                    """
                ),
                {
                    "eid": eid_t1,
                    "t": tenant_id,
                    "tsha": tax_sha,
                    "psha": pack_sha,
                    "bad_pv": "c" * 64,
                },
            )

        session.execute(
            text(
                """
                INSERT INTO diag_kb_export_approvals (
                    export_id, tenant_id, instance_pseudo_id, wire_payload_version,
                    taxonomy_sha256, pack_sha256, preview_sha256,
                    approved_by, approved_role, exported_item_count
                ) VALUES (
                    :eid, :t, 'smb_inst_0123456789abcdef', '3.0.0',
                    :tsha, :psha, :psha, 'boss-u1', 'boss', 1
                )
                """
            ),
            {"eid": eid_t1, "t": tenant_id, "tsha": tax_sha, "psha": pack_sha},
        )
        rows = (
            session.execute(text("SELECT export_id FROM diag_kb_export_approvals")).scalars().all()
        )
        assert rows == [eid_t1]

        # 2. append-only 物理封堵：UPDATE / DELETE / TRUNCATE 必须全部报权限拒绝
        for stmt in (
            text("UPDATE diag_kb_export_approvals SET exported_item_count = 99"),
            text("DELETE FROM diag_kb_export_approvals"),
            text("TRUNCATE diag_kb_export_approvals"),
        ):
            with pytest.raises(ProgrammingError), session.begin_nested():
                session.execute(stmt)

    # 3. 跨租户隔离：另一租户 boss 写入自己的记录但绝对看不到 tenant_id 的记录
    with as_role(other_tenant, "boss-u2", "boss") as session:
        other_rows = (
            session.execute(text("SELECT export_id FROM diag_kb_export_approvals")).scalars().all()
        )
        assert other_rows == []
        session.execute(
            text(
                """
                INSERT INTO diag_kb_export_approvals (
                    export_id, tenant_id, instance_pseudo_id, wire_payload_version,
                    taxonomy_sha256, pack_sha256, preview_sha256,
                    approved_by, approved_role, exported_item_count
                ) VALUES (
                    :eid, :t, 'smb_inst_fedcba9876543210', '3.0.0',
                    :tsha, :psha, :psha, 'boss-u2', 'boss', 1
                )
                """
            ),
            {"eid": eid_t2, "t": other_tenant, "tsha": tax_sha, "psha": pack_sha},
        )

    # 4. 非老板/非管理员角色（finance）既不可读也不可写
    with as_role(tenant_id, "fin-u1", "finance") as session:
        fin_rows = (
            session.execute(text("SELECT export_id FROM diag_kb_export_approvals")).scalars().all()
        )
        assert fin_rows == []
        with pytest.raises(ProgrammingError), session.begin_nested():
            session.execute(
                text(
                    """
                    INSERT INTO diag_kb_export_approvals (
                        export_id, tenant_id, instance_pseudo_id, wire_payload_version,
                        taxonomy_sha256, pack_sha256, preview_sha256,
                        approved_by, approved_role, exported_item_count
                    ) VALUES (
                        :eid, :t, 'smb_inst_0123456789abcdef', '3.0.0',
                        :tsha, :psha, :psha, 'fin-u1', 'finance', 1
                    )
                    """
                ),
                {"eid": f"kbexp_{'3' * 20}", "t": tenant_id, "tsha": tax_sha, "psha": "d" * 64},
            )

    # 5. smb_sales 业务员无表权限，SELECT 一律拒绝
    with (
        as_role(tenant_id, "sales-u1", "sales") as session,
        pytest.raises(ProgrammingError),
        session.begin_nested(),
    ):
        session.execute(text("SELECT export_id FROM diag_kb_export_approvals"))


def test_0030_live_pg_master_terms_preview_export_and_idempotent_replay(
    admin_engine: Engine,
    as_role: RoleSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SMB_KB_FEEDBACK_ENABLED", "1")
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tid = f"t-pg-{uuid.uuid4().hex[:8]}"
    _write_unlocked_cfg(tmp_path, tid)
    proposal_id = f"prop_{uuid.uuid4().hex[:10]}"

    spec = {
        "export_core": {
            "category_l1_code": "soft_drinks",
            "channel_l1_code": "traditional_trade_network",
            "scale_band_coarse": "large",
            "ontology_layer": "org",
            "city_tier_3band": "tier_1_and_new1",
            "erp_family": None,
        },
        "ontology_meta": {
            "strategy_domain": "org_incentive",
            "knowledge_form": "pathology_case",
            "mechanism_chain_tags": ["clerk_centralized_entry"],
            "primary_roles": ["dealer_boss", "sales_rep"],
            "observed_quarter": "2026-Q4",
            "source_month": "2026-12",
        },
        "payload": {
            "title": "集中制单误判排雷真库验证",
            "symptom": "后台制单集中于少数内勤节点引发漂移误判。",
            "mechanism": "拆分制单人后对实际业务员对齐归属即可恢复准确判断。",
            "condition_valid": "存在集中制单岗的综合流通商。",
            "condition_counter": "全员车销直接手机开单的团队除外。",
            "tool_proposal_ref": make_salted_ref("smb:tool:", _PG_SECRET, "pg_tool_1"),
        },
    }

    with admin_engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO diag_learning_proposals (
                    tenant_id, proposal_id, proposal_kind, skill_id,
                    source_version, target_version, title, plain_summary,
                    payload_json, status
                ) VALUES (
                    :t, :pid, 'candidate_case_pack', 'skill_org_1',
                    'v1', 'v2', '集中制单误判排雷真库验证', '脱敏抽象',
                    CAST(:pj AS jsonb), 'promoted_with_rollback_anchor'
                )
                """
            ),
            {"t": tid, "pid": proposal_id, "pj": json.dumps({"v3_export_spec": spec})},
        )
        conn.execute(
            text(
                """
                INSERT INTO ont_parties (
                    tenant_id, party_key, party_code, name, party_kind
                ) VALUES (:t, 'party_sup_1', 'SUP01', '华东某饮料厂', 'supplier')
                """
            ),
            {"t": tid},
        )

    # 在真实 smb_app -> smb_staff RLS 会话下实跑主档 SQL + 预览 + 正式导出
    with as_role(tid, "boss-u1", "boss") as session:
        terms = collect_tenant_master_terms_db(session, tid)
        assert "华东某饮料厂" in terms
        assert "SUP01" in terms

        preview = preview_v3_feedback_pack_db(
            session,
            tid,
            role="boss",
            config_dir=tmp_path,
            instance_secret=_PG_SECRET,
        )
        pv_sha = str(preview["preview_sha256"])
        assert preview["proposal_ids"] == [proposal_id]

        exported = export_v3_feedback_pack_db(
            session,
            tid,
            role="boss",
            actor_id="boss-u1",
            config_dir=tmp_path,
            instance_secret=_PG_SECRET,
            preview_sha256=pv_sha,
        )
        assert exported["idempotent_replay"] is False
        assert exported["marked_proposal_count"] == 1
        exported_at = session.execute(
            text(
                "SELECT kb_exported_at FROM diag_learning_proposals "
                "WHERE tenant_id = :t AND proposal_id = :pid"
            ),
            {"t": tid, "pid": proposal_id},
        ).scalar_one()
        assert exported_at is not None

    # 断网重试幂等回放（新事务中再次提交相同 preview_sha256）
    with as_role(tid, "boss-u1", "boss") as session:
        replay = export_v3_feedback_pack_db(
            session,
            tid,
            role="boss",
            actor_id="boss-u1",
            config_dir=tmp_path,
            instance_secret=_PG_SECRET,
            preview_sha256=pv_sha,
        )
        assert replay["idempotent_replay"] is True
        assert replay["export_id"] == exported["export_id"]
