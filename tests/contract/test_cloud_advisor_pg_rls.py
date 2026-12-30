"""PG 0032 云端专家智囊团与 BYOK 三表 FORCE RLS 与跨用户 job_token 404 契约测试。"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from shangmao.api import cloud_advisor
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.db.session import rls_session


def test_0031_tables_have_force_rls_and_zero_sales_privilege(admin_engine, app_engine) -> None:
    tables = (
        "sys_cloud_advisor_config",
        "sys_cloud_advisor_jobs",
        "sys_cloud_advisor_daily_usage",
    )
    with Session(admin_engine) as s:
        for tbl in tables:
            row = s.execute(
                text(
                    "SELECT relrowsecurity, relforcerowsecurity "
                    "FROM pg_class WHERE relname = :tbl AND relkind = 'r'"
                ),
                {"tbl": tbl},
            ).one()
            assert bool(row[0]) is True, f"{tbl} 必须开启 ROW LEVEL SECURITY"
            assert bool(row[1]) is True, f"{tbl} 必须开启 FORCE ROW LEVEL SECURITY"

    # smb_sales 角色在数据库层零权限（绝不允许读/写任何云端配置、任务或用量表）
    with rls_session("t_rls_a", "u_sales_1", "sales", engine=app_engine) as s_sales:
        for tbl in tables:
            with pytest.raises(ProgrammingError):
                s_sales.execute(text(f"SELECT COUNT(*) FROM {tbl}"))
            s_sales.rollback()


def test_0031_cross_tenant_and_cross_user_job_token_isolation(app_engine) -> None:
    # 1) 租户 A 老板写入配置；租户 B 老板完全不可见
    with rls_session("t_iso_a", "u_boss_a", "boss", engine=app_engine) as s_a:
        cloud_advisor.save_cloud_advisor_settings(
            s_a,
            tenant_id="t_iso_a",
            actor_user_id="u_boss_a",
            cloud_enabled=True,
            cloud_sensitive_signal_waiver=True,
            per_user_daily_credit_cap=300,
        )
        cfg_a = cloud_advisor.load_cloud_advisor_config(s_a, "t_iso_a")
        assert cfg_a.cloud_enabled is True
        assert cfg_a.per_user_daily_credit_cap == 300

    with rls_session("t_iso_b", "u_boss_b", "boss", engine=app_engine) as s_b:
        cfg_cross = cloud_advisor.load_cloud_advisor_config(s_b, "t_iso_a")
        assert cfg_cross.cloud_enabled is False
        assert cfg_cross.per_user_daily_credit_cap == 200

    # 2) 非老板（finance）严禁改/写 sys_cloud_advisor_config（RLS UPDATE 0 行 + INSERT 抛异常）
    with rls_session("t_iso_a", "u_fin_a", "finance", engine=app_engine) as s_fin:
        upd = s_fin.execute(
            text(
                "UPDATE sys_cloud_advisor_config SET cloud_sensitive_signal_waiver = FALSE "
                "WHERE tenant_id = 't_iso_a'"
            )
        )
        assert upd.rowcount == 0
        with pytest.raises(ProgrammingError):
            s_fin.execute(
                text(
                    "INSERT INTO sys_cloud_advisor_config(tenant_id, cloud_enabled) "
                    "VALUES('t_iso_a_new', TRUE)"
                )
            )
        s_fin.rollback()

    # 3) 跨用户 job_token 隔离：用户 A 创建的 job_token，同租户用户 B 轮询必须 404！
    raw_tok = "tok_owner_user_a_secret_1234567890"
    tok_hash = hashlib.sha256(raw_tok.encode("utf-8")).hexdigest()
    exp = datetime.now(UTC) + timedelta(seconds=300)
    with rls_session("t_iso_a", "u_boss_a", "boss", engine=app_engine) as s_owner:
        s_owner.execute(
            text(
                "INSERT INTO sys_cloud_advisor_jobs("
                "job_token_hash, tenant_id, owner_user_id, cloud_job_id, mode, status, expires_at"
                ") VALUES(:h, 't_iso_a', 'u_boss_a', 'zkjob_cross_1', 'expert', 'running', :exp)"
            ),
            {"h": tok_hash, "exp": exp},
        )

    viewer_b = ViewerContext(
        tenant_id="t_iso_a",
        user_id="u_admin_b",
        role="admin",
        display_name="同租户另一管理员",
        is_demo=False,
        auth_method="session",
        read_only_token=False,
    )
    with rls_session("t_iso_a", "u_admin_b", "admin", engine=app_engine) as s_other:
        cfg = cloud_advisor.load_cloud_advisor_config(s_other, "t_iso_a")
        with pytest.raises(cloud_advisor.CloudAdvisorError) as exc_404:
            cloud_advisor.poll_cloud_advisor_job(
                s_other, viewer=viewer_b, cfg=cfg, job_token=raw_tok
            )
        assert exc_404.value.status_code == 404
