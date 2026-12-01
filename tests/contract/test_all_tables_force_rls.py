"""V21-WO-03 契约守门测试：全表 FORCE RLS、smb_app NOINHERIT、IM 绑定隔离与 9 表复合索引。"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import Session

from shangmao.db.engine import app_engine
from shangmao.db.session import system_session
from shangmao.im.notes import IdentityUnknown, resolve_identity

pytestmark = pytest.mark.contract

_EXPECTED_0018_INDEXES: tuple[str, ...] = (
    "ix_std_delivery_lines_tenant_deliv",
    "ix_std_delivery_lines_tenant_prod",
    "ix_std_po_lines_tenant_po",
    "ix_std_po_lines_tenant_prod",
    "ix_std_inv_moves_tenant_date_sku",
    "ix_std_settlements_tenant_date",
    "ix_std_settlement_lines_tenant_src",
    "ix_std_bank_receipts_tenant_settle",
    "ix_std_bank_receipts_tenant_date",
    "ix_std_stock_counts_tenant_date",
    "ix_std_policies_tenant_valid",
    "ix_std_sales_orders_tenant_bill_cust",
    "ix_std_sales_orders_tenant_deliv_store",
)


def test_every_public_business_table_has_force_rls_and_policy(admin_engine) -> None:
    """自动扫描 pg_tables 全部业务表：缺 ENABLE/FORCE RLS 或策略数为 0 直接红灯。"""
    with Session(admin_engine) as s:
        rows = s.execute(
            text(
                """
                SELECT c.relname,
                       c.relrowsecurity,
                       c.relforcerowsecurity,
                       (
                           SELECT count(*)
                           FROM pg_policies p
                           WHERE p.schemaname = 'public' AND p.tablename = c.relname
                       ) AS policy_count
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public'
                  AND c.relkind IN ('r', 'p')
                  AND c.relname <> 'alembic_version'
                ORDER BY c.relname
                """
            )
        ).all()

    assert len(rows) >= 60, f"预期扫描到全部核心业务表，实际仅 {len(rows)} 张"
    missing_rls = [r[0] for r in rows if not r[1]]
    missing_force = [r[0] for r in rows if not r[2]]
    missing_policy = [r[0] for r in rows if int(r[3]) < 1]
    assert not missing_rls, f"以下表未启用 ENABLE ROW LEVEL SECURITY: {missing_rls}"
    assert not missing_force, f"以下表未启用 FORCE ROW LEVEL SECURITY: {missing_force}"
    assert not missing_policy, f"以下表缺少 RLS 策略: {missing_policy}"


def test_smb_app_is_noinherit_and_cannot_query_business_tables_directly(admin_engine) -> None:
    """smb_app 必须为 NOINHERIT，未 SET LOCAL ROLE 切角色前直查业务表直接权限拒绝。"""
    with Session(admin_engine) as s:
        rolinherit = s.execute(
            text("SELECT rolinherit FROM pg_roles WHERE rolname = 'smb_app'")
        ).scalar_one()
        memberships = s.execute(
            text(
                "SELECT r.rolname, am.inherit_option, am.set_option"
                " FROM pg_auth_members am"
                " JOIN pg_roles r ON r.oid = am.roleid"
                " JOIN pg_roles m ON m.oid = am.member"
                " WHERE m.rolname = 'smb_app'"
            )
        ).all()
    assert rolinherit is False
    assert memberships, "smb_app 应具备 smb_staff / smb_sales 成员关系"
    for role_name, inherit_opt, set_opt in memberships:
        assert inherit_opt is False, f"{role_name} 对 smb_app 仍开启 inherit_option"
        assert set_opt is True, f"{role_name} 对 smb_app 缺少 set_option"

    # 裸 smb_app 连接（未切 smb_staff / smb_sales）直查业务表一律被 PostgreSQL 内核拒绝
    for tbl in ("std_sales_orders", "std_customers", "im_user_bindings"):
        with Session(app_engine()) as raw_s:
            with pytest.raises(ProgrammingError):
                raw_s.execute(text(f"SELECT count(*) FROM {tbl}"))
            raw_s.rollback()


def test_im_user_bindings_no_using_true_and_multi_tenant_isolation(
    admin_engine, as_role, seed
) -> None:
    """im_user_bindings 撤销 USING(true)，支持 corp_id 隔离，并由受限 SECURITY DEFINER 函数解析。"""
    tenant_a = f"{seed.tenant_id}-a"
    tenant_b = f"{seed.tenant_id}-b"
    ext_uid = f"ext-{seed.tenant_id}"

    with Session(admin_engine) as s, s.begin():
        # 校验不再存在 rls_im_bindings_read（USING true）策略
        pols = s.scalars(
            text(
                "SELECT policyname FROM pg_policies"
                " WHERE schemaname = 'public' AND tablename = 'im_user_bindings'"
            )
        ).all()
        assert "rls_im_bindings_read" not in pols

        s.execute(
            text(
                "INSERT INTO im_user_bindings"
                " (tenant_id, channel, corp_id, external_user_id, user_id, role)"
                " VALUES (:ta, 'wecom_app', 'corp-a', :ext, 'boss-a', 'boss'),"
                "        (:tb, 'wecom_app', 'corp-b', :ext, 'boss-b', 'boss'),"
                "        (:ta, 'wecom_app', '', :ext_def, 'fin-a', 'finance')"
            ),
            {"ta": tenant_a, "tb": tenant_b, "ext": ext_uid, "ext_def": f"def-{seed.tenant_id}"},
        )

    # 1) 同 channel + 同 corp_id + 同 external_user_id 跨租户重复绑定被唯一约束硬拦
    with Session(admin_engine) as s:
        with pytest.raises(IntegrityError):
            s.execute(
                text(
                    "INSERT INTO im_user_bindings"
                    " (tenant_id, channel, corp_id, external_user_id, user_id, role)"
                    " VALUES (:tb, 'wecom_app', '', :ext_def, 'evil-b', 'boss')"
                ),
                {"tb": tenant_b, "ext_def": f"def-{seed.tenant_id}"},
            )
            s.commit()
        s.rollback()

    # 2) system_session（无 app.tenant_id）直查 im_user_bindings 得到 0 行（不再全表可读）
    with system_session(engine=app_engine()) as sys_s:
        direct_cnt = sys_s.execute(text("SELECT count(*) FROM im_user_bindings")).scalar_one()
        assert direct_cnt == 0
        # 经由受限 SECURITY DEFINER 函数可精确按 corp_id 解析
        assert resolve_identity(sys_s, "wecom_app", ext_uid, corp_id="corp-a") == (
            tenant_a,
            "boss-a",
            "boss",
        )
        assert resolve_identity(sys_s, "wecom_app", ext_uid, corp_id="corp-b") == (
            tenant_b,
            "boss-b",
            "boss",
        )
        assert resolve_identity(sys_s, "wecom_app", f"def-{seed.tenant_id}") == (
            tenant_a,
            "fin-a",
            "finance",
        )
        with pytest.raises(IdentityUnknown):
            resolve_identity(sys_s, "wecom_app", ext_uid, corp_id="corp-missing")

    # 3) tenant_a 职员仅能看到本租户绑定，看不到 tenant_b
    with as_role(tenant_a, "boss-a", "boss") as sa:
        seen_tenants = set(
            sa.scalars(text("SELECT tenant_id FROM im_user_bindings")).all()
        )
        assert seen_tenants == {tenant_a}

    # 4) smb_sales 对 im_user_bindings 与 fn_resolve_im_binding 均零权限
    with as_role(tenant_a, "rep-1", "sales") as ss:
        with pytest.raises(ProgrammingError):
            ss.execute(text("SELECT * FROM im_user_bindings"))
        ss.rollback()
    with as_role(tenant_a, "rep-1", "sales") as ss:
        with pytest.raises(ProgrammingError):
            ss.execute(
                text("SELECT * FROM fn_resolve_im_binding('wecom_app', :e, 'corp-a')"),
                {"e": ext_uid},
            )
        ss.rollback()


def test_0018_high_frequency_composite_indexes_exist(admin_engine) -> None:
    """确认 0018 为 9 张高频表补齐的 13 个 tenant_id 复合索引全部就位。"""
    with Session(admin_engine) as s:
        existing = set(
            s.scalars(
                text(
                    "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
                )
            ).all()
        )
    missing = [idx for idx in _EXPECTED_0018_INDEXES if idx not in existing]
    assert not missing, f"缺少 0018 高频复合索引: {missing}"
