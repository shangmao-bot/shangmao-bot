"""TP-WO-01 契约测试：0033 目标与毛利三表 FORCE RLS、列级 GRANT、触发器守卫与跨岗隔离。"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.orm import Session

from shangmao.db.session import rls_session

pytestmark = pytest.mark.contract


def test_0033_privileges_and_force_rls_exact(admin_engine) -> None:
    """用 has_table_privilege / has_column_privilege 精确校验默认授权已清除。"""
    with Session(admin_engine) as s:
        for tbl in ("tgt_brand_plans", "tgt_rep_goals", "tgt_brand_decisions"):
            row = s.execute(
                text(
                    "SELECT relrowsecurity, relforcerowsecurity"
                    " FROM pg_class WHERE relname = :tbl AND relkind = 'r'"
                ),
                {"tbl": tbl},
            ).one()
            assert bool(row[0]) is True
            assert bool(row[1]) is True

            # smb_app 保持 NOINHERIT 零直授
            assert not s.scalar(
                text("SELECT has_table_privilege('smb_app', :tbl, 'SELECT')"), {"tbl": tbl}
            )
            # 全三表对 smb_staff / smb_sales 均严禁 DELETE
            assert not s.scalar(
                text("SELECT has_table_privilege('smb_staff', :tbl, 'DELETE')"), {"tbl": tbl}
            )
            assert not s.scalar(
                text("SELECT has_table_privilege('smb_sales', :tbl, 'DELETE')"), {"tbl": tbl}
            )

        # smb_sales 对 tgt_brand_plans 与 tgt_brand_decisions 零权限；对 tgt_rep_goals 仅 SELECT
        for tbl in ("tgt_brand_plans", "tgt_brand_decisions"):
            assert not s.scalar(
                text("SELECT has_table_privilege('smb_sales', :tbl, 'SELECT')"), {"tbl": tbl}
            )
            assert not s.scalar(
                text("SELECT has_table_privilege('smb_sales', :tbl, 'INSERT')"), {"tbl": tbl}
            )
        assert s.scalar(text("SELECT has_table_privilege('smb_sales', 'tgt_rep_goals', 'SELECT')"))
        assert not s.scalar(
            text("SELECT has_table_privilege('smb_sales', 'tgt_rep_goals', 'INSERT')")
        )
        assert not s.scalar(
            text("SELECT has_table_privilege('smb_sales', 'tgt_rep_goals', 'UPDATE')")
        )

        # tgt_brand_decisions 零 UPDATE 权限
        assert not s.scalar(
            text("SELECT has_table_privilege('smb_staff', 'tgt_brand_decisions', 'UPDATE')")
        )

        # tgt_brand_plans / tgt_rep_goals 仅列级 UPDATE (is_active, superseded_at)
        assert s.scalar(
            text(
                "SELECT has_column_privilege('smb_staff', 'tgt_brand_plans', 'is_active', 'UPDATE')"
            )
        )
        assert s.scalar(
            text(
                "SELECT has_column_privilege("
                "'smb_staff', 'tgt_brand_plans', 'superseded_at', 'UPDATE')"
            )
        )
        assert not s.scalar(
            text(
                "SELECT has_column_privilege("
                "'smb_staff', 'tgt_brand_plans', 'target_amount_cents', 'UPDATE')"
            )
        )
        assert not s.scalar(
            text(
                "SELECT has_column_privilege("
                "'smb_staff', 'tgt_brand_plans', 'std_front_gm_bps', 'UPDATE')"
            )
        )
        assert not s.scalar(
            text(
                "SELECT has_column_privilege("
                "'smb_staff', 'tgt_rep_goals', 'net_sales_target_cents', 'UPDATE')"
            )
        )


def test_0033_triggers_and_rls_version_immutability(app_engine) -> None:
    """实测触发器拦截直接插退场行/跳版本/回填时间戳、新接手财务可退场旧版、拍板禁改禁删。"""
    t_id = "t_0033_ver"
    with rls_session(t_id, "u_boss", "boss", engine=app_engine) as s:
        # 1) 直接插已退场行被 BEFORE INSERT 触发器拦截
        with pytest.raises(DBAPIError), s.begin_nested():
            s.execute(
                text(
                    "INSERT INTO tgt_brand_plans("
                    " tenant_id, period, brand_key, brand_display, version_no, is_active,"
                    " target_basis, target_amount_cents, std_front_gm_bps, std_source,"
                    " confirmed_by, superseded_at"
                    ") VALUES ("
                    " :t, '2026-09', 'tag:demo', '测试品牌', 1, FALSE,"
                    " 'net_sales', 100000, 1200, 'boss_confirmed', 'u_boss', now()"
                    ")"
                ),
                {"t": t_id},
            )

        # 2) 跳版本号插入（version_no=2 而无 v1）被触发器拦截
        with pytest.raises(DBAPIError), s.begin_nested():
            s.execute(
                text(
                    "INSERT INTO tgt_brand_plans("
                    " tenant_id, period, brand_key, brand_display, version_no,"
                    " target_basis, target_amount_cents, std_front_gm_bps, std_source,"
                    " confirmed_by"
                    ") VALUES ("
                    " :t, '2026-09', 'tag:demo', '测试品牌', 2,"
                    " 'net_sales', 100000, 1200, 'boss_confirmed', 'u_boss'"
                    ")"
                ),
                {"t": t_id},
            )

        # 3) 合法插入 v1，即使传入回填时间戳也被触发器强制覆盖为 now()
        row = s.execute(
            text(
                "INSERT INTO tgt_brand_plans("
                " tenant_id, period, brand_key, brand_display, version_no,"
                " target_basis, target_amount_cents, std_front_gm_bps, std_source,"
                " confirmed_by, confirmed_at"
                ") VALUES ("
                " :t, '2026-09', 'tag:demo', '测试品牌', 1,"
                " 'net_sales', 100000, 1200, 'boss_confirmed', 'u_boss',"
                " '2020-01-01T00:00:00+00:00'::timestamptz"
                ") RETURNING plan_id, confirmed_at"
            ),
            {"t": t_id},
        ).one()
        assert row[1].year >= 2026

        # 4) boss 改不动旧版本业务列（列级权限拒绝）
        with pytest.raises(ProgrammingError), s.begin_nested():
            s.execute(
                text(
                    "UPDATE tgt_brand_plans SET std_front_gm_bps = 1500 WHERE plan_id = :pid"
                ),
                {"pid": row[0]},
            )

    # 5) 另一位财务 u_fin 可合法退场 u_boss 的 v1 并写入 v2（确认 UPDATE 策略不绑原作者）
    with rls_session(t_id, "u_fin", "finance", engine=app_engine) as s_fin:
        upd = s_fin.execute(
            text(
                "UPDATE tgt_brand_plans SET is_active = FALSE, superseded_at = now()"
                " WHERE tenant_id = :t AND period = '2026-09' AND brand_key = 'tag:demo'"
                "   AND is_active = TRUE"
            ),
            {"t": t_id},
        )
        assert upd.rowcount == 1
        s_fin.execute(
            text(
                "INSERT INTO tgt_brand_plans("
                " tenant_id, period, brand_key, brand_display, version_no,"
                " target_basis, target_amount_cents, std_front_gm_bps, std_source,"
                " confirmed_by"
                ") VALUES ("
                " :t, '2026-09', 'tag:demo', '测试品牌', 2,"
                " 'net_sales', 120000, 1300, 'written_contract', 'u_fin'"
                ")"
            ),
            {"t": t_id},
        )

    # 6) ops 严禁写 tgt_brand_plans
    with rls_session(t_id, "u_ops", "ops", engine=app_engine) as s_ops:
        with pytest.raises(ProgrammingError):
            s_ops.execute(
                text(
                    "INSERT INTO tgt_brand_plans("
                    " tenant_id, period, brand_key, brand_display, version_no,"
                    " target_basis, target_amount_cents, std_front_gm_bps, std_source,"
                    " confirmed_by"
                    ") VALUES ("
                    " :t, '2026-09', 'tag:ops_bad', '越权品牌', 1,"
                    " 'net_sales', 100000, 1200, 'boss_confirmed', 'u_ops'"
                    ")"
                ),
                {"t": t_id},
            )
        s_ops.rollback()

    # 7) 拍板记录 boss 可追加，不可改、不可删，时间戳不可回填；finance 不可插
    with rls_session(t_id, "u_boss", "boss", engine=app_engine) as s_boss:
        drow = s_boss.execute(
            text(
                "INSERT INTO tgt_brand_decisions("
                " tenant_id, period, brand_key, decision, reason, snapshot_json,"
                " decided_by, decided_at"
                ") VALUES ("
                " :t, '2026-09', 'tag:demo', 'drop', '压库风险高', '{}'::jsonb,"
                " 'u_boss', '2020-01-01T00:00:00+00:00'::timestamptz"
                ") RETURNING decision_id, decided_at"
            ),
            {"t": t_id},
        ).one()
        assert drow[1].year >= 2026
        with pytest.raises(ProgrammingError), s_boss.begin_nested():
            s_boss.execute(
                text("DELETE FROM tgt_brand_decisions WHERE decision_id = :did"),
                {"did": drow[0]},
            )

    with rls_session(t_id, "u_fin", "finance", engine=app_engine) as s_fin:
        with pytest.raises(ProgrammingError):
            s_fin.execute(
                text(
                    "INSERT INTO tgt_brand_decisions("
                    " tenant_id, period, brand_key, decision, reason, snapshot_json, decided_by"
                    ") VALUES ("
                    " :t, '2026-09', 'tag:demo', 'push', '', '{}'::jsonb, 'u_fin'"
                    ")"
                ),
                {"t": t_id},
            )
        s_fin.rollback()


def test_0033_sales_isolation_and_multi_rep_all_brand_coexistence(app_engine) -> None:
    """实测两名业务员各自 __ALL__ 目标互不碰撞，且 sales 绝对读不到同事目标与品牌计划。"""
    t_id = "t_0033_sales"
    with rls_session(t_id, "u_ops", "ops", engine=app_engine) as s_ops:
        for rep_id, amt in (("rep-a", 500000), ("rep-b", 600000)):
            s_ops.execute(
                text(
                    "INSERT INTO tgt_rep_goals("
                    " tenant_id, period, rep_user_id, brand_key, version_no,"
                    " net_sales_target_cents, target_dist_stores, confirmed_by"
                    ") VALUES (:t, '2026-09', :rep, '__ALL__', 1, :amt, 20, 'u_ops')"
                ),
                {"t": t_id, "rep": rep_id, "amt": amt},
            )

    with rls_session(t_id, "rep-a", "sales", engine=app_engine) as s_a:
        rows = s_a.execute(
            text("SELECT rep_user_id, net_sales_target_cents FROM tgt_rep_goals")
        ).all()
        assert rows == [("rep-a", 500000)]

        # 严禁触碰 tgt_brand_plans / tgt_brand_decisions
        for tbl in ("tgt_brand_plans", "tgt_brand_decisions"):
            with pytest.raises(ProgrammingError), s_a.begin_nested():
                s_a.execute(text(f"SELECT COUNT(*) FROM {tbl}"))
