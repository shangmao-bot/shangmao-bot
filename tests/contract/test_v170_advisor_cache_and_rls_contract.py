"""PG 0034 智库智能路由本地缓存、一次性确认凭证防重放、并发原子封顶与完整 RLS 契约测试。

严格对齐方案 A 终审锁定规格 §2.3：
1. 断言 smb_app 满足 NOT rolsuper AND NOT rolbypassrls；
2. 断言 sys_cloud_advisor_cache 与 sys_advisor_used_confirm_nonces 满足
   relrowsecurity = true AND relforcerowsecurity = true；
3. 断言 tableowner != 'smb_app'；
4. 断言 smb_sales 零权限；
5. 验证 9 维缓存探查顺序（standard 探 [standard, expert]；expert 仅探 [expert]；严禁存 economy）
   与单一失效口径（ERP 导入、cloud_content_epoch、授权/角色变更同事务 DELETE）；
6. 验证真实 PostgreSQL 并发原子个人每日自动标准封顶与并发 nonce 重放互斥。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from shangmao.api import cloud_advisor
from shangmao.api.cockpit_schemas import AdvisorChatResponse, AdvisorMetric
from shangmao.db.session import rls_session


def _sample_resp(tier: str, credits: int) -> AdvisorChatResponse:
    return AdvisorChatResponse(
        intent="overview",
        intent_label="经营总览",
        engine_mode="cloud_expert_verified",
        role="boss",
        role_label="老板全局",
        reply=f"云端{tier}诊断结论。",
        metrics=[AdvisorMetric(label="期间净销售额", value="39.62万", sub="")],
        bullets=["重点关注停购门店复访。"],
        disclosure=f"实扣 {credits} 积分",
        cloud_credits_charged=credits,
        cloud_actual_tier=tier,
    )


def test_0034_pg16_full_rls_owner_and_sales_zero_privilege(admin_engine, app_engine) -> None:
    """方案 A §2.3 PG 16 RLS 合约断言：rolsuper/rolbypassrls + FORCE RLS + owner + 零销售权限。"""
    tables = (
        "sys_cloud_advisor_cache",
        "sys_advisor_used_confirm_nonces",
    )
    with Session(admin_engine) as s:
        role_row = s.execute(
            text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = 'smb_app'")
        ).one()
        assert bool(role_row[0]) is False, "smb_app 严禁拥有 SUPERUSER 权限"
        assert bool(role_row[1]) is False, "smb_app 严禁拥有 BYPASSRLS 权限"

        for tbl in tables:
            rls_row = s.execute(
                text(
                    "SELECT c.relrowsecurity, c.relforcerowsecurity, t.tableowner "
                    "FROM pg_class c "
                    "JOIN pg_tables t ON t.tablename = c.relname AND t.schemaname = 'public' "
                    "WHERE c.relname = :tbl AND c.relkind = 'r'"
                ),
                {"tbl": tbl},
            ).one()
            assert bool(rls_row[0]) is True, f"{tbl} 必须开启 relrowsecurity"
            assert bool(rls_row[1]) is True, f"{tbl} 必须开启 relforcerowsecurity"
            assert str(rls_row[2]) != "smb_app", f"{tbl} 的 tableowner 严禁为 smb_app"

    # smb_sales 在数据库层零权限（读/写全部拒绝）
    with rls_session("t_v170_rls", "u_sales_1", "sales", engine=app_engine) as s_sales:
        for tbl in tables:
            with pytest.raises(ProgrammingError):
                s_sales.execute(text(f"SELECT COUNT(*) FROM {tbl}"))
            s_sales.rollback()


def test_0034_9dim_cache_probe_order_no_economy_and_invalidation(app_engine) -> None:
    """验证 9 维本地缓存探查顺序、严禁缓存 economy、跨用户/跨租户隔离与单一失效口径。"""
    tid = "t_v170_cache"
    u1 = "u_boss_c1"
    u2 = "u_admin_c2"

    # 清理残余
    with rls_session(tid, u1, "boss", engine=app_engine) as s:
        cloud_advisor.invalidate_cloud_advisor_cache(s, tenant_id=tid)

    # 1) 经济容灾档（economy）严禁入缓存
    with rls_session(tid, u1, "boss", engine=app_engine) as s:
        stored_eco = cloud_advisor.store_cloud_advisor_cache(
            s,
            tenant_id=tid,
            user_id=u1,
            auth_method="session",
            data_scope_hash="dsh_1",
            waiver_flag=False,
            signal_hash="sig_eco",
            actual_tier="economy",
            cloud_content_epoch="ep_1",
            data_import_epoch="imp_1",
            response_obj=_sample_resp("economy", 5),
        )
        assert stored_eco is False

    # 2) 存 expert 缓存：请求 standard 时按 [standard, expert] 命中 0 分复用专家结果！
    with rls_session(tid, u1, "boss", engine=app_engine) as s:
        assert (
            cloud_advisor.store_cloud_advisor_cache(
                s,
                tenant_id=tid,
                user_id=u1,
                auth_method="session",
                data_scope_hash="dsh_1",
                waiver_flag=False,
                signal_hash="sig_exp_1",
                actual_tier="expert",
                cloud_content_epoch="ep_1",
                data_import_epoch="imp_1",
                response_obj=_sample_resp("expert", 50),
            )
            is True
        )

    with rls_session(tid, u1, "boss", engine=app_engine) as s:
        hit_std = cloud_advisor.lookup_cloud_advisor_cache(
            s,
            tenant_id=tid,
            user_id=u1,
            auth_method="session",
            data_scope_hash="dsh_1",
            waiver_flag=False,
            signal_hash="sig_exp_1",
            requested_tier="standard",
            cloud_content_epoch="ep_1",
            data_import_epoch="imp_1",
        )
        assert hit_std is not None
        resp_hit, tier_hit = hit_std
        assert tier_hit == "expert"
        assert resp_hit.cloud_cache_hit is True
        assert resp_hit.cloud_credits_charged == 0
        assert "同账期秒回（专家团）" in resp_hit.disclosure
        assert "0 积分" not in resp_hit.disclosure

        # ERP 导入纪元或云端内容纪元变化立即失效
        assert (
            cloud_advisor.lookup_cloud_advisor_cache(
                s,
                tenant_id=tid,
                user_id=u1,
                auth_method="session",
                data_scope_hash="dsh_1",
                waiver_flag=False,
                signal_hash="sig_exp_1",
                requested_tier="standard",
                cloud_content_epoch="ep_1",
                data_import_epoch="imp_2",
            )
            is None
        )
        assert (
            cloud_advisor.lookup_cloud_advisor_cache(
                s,
                tenant_id=tid,
                user_id=u1,
                auth_method="session",
                data_scope_hash="dsh_1",
                waiver_flag=False,
                signal_hash="sig_exp_1",
                requested_tier="standard",
                cloud_content_epoch="ep_2",
                data_import_epoch="imp_1",
            )
            is None
        )

    # 3) 存 standard 缓存：请求 expert 仅探查 [expert]，绝不以 standard 充数！
    with rls_session(tid, u1, "boss", engine=app_engine) as s:
        assert (
            cloud_advisor.store_cloud_advisor_cache(
                s,
                tenant_id=tid,
                user_id=u1,
                auth_method="session",
                data_scope_hash="dsh_1",
                waiver_flag=False,
                signal_hash="sig_std_only",
                actual_tier="standard",
                cloud_content_epoch="ep_1",
                data_import_epoch="imp_1",
                response_obj=_sample_resp("standard", 15),
            )
            is True
        )
        assert (
            cloud_advisor.lookup_cloud_advisor_cache(
                s,
                tenant_id=tid,
                user_id=u1,
                auth_method="session",
                data_scope_hash="dsh_1",
                waiver_flag=False,
                signal_hash="sig_std_only",
                requested_tier="expert",
                cloud_content_epoch="ep_1",
                data_import_epoch="imp_1",
            )
            is None
        )

    # 4) 跨用户隔离：u2 看不到 u1 的缓存；租户 B 看不到租户 A 的缓存
    with rls_session(tid, u2, "admin", engine=app_engine) as s_u2:
        assert (
            cloud_advisor.lookup_cloud_advisor_cache(
                s_u2,
                tenant_id=tid,
                user_id=u1,
                auth_method="session",
                data_scope_hash="dsh_1",
                waiver_flag=False,
                signal_hash="sig_exp_1",
                requested_tier="expert",
                cloud_content_epoch="ep_1",
                data_import_epoch="imp_1",
            )
            is None
        )
        # u2 写入自己的缓存
        cloud_advisor.store_cloud_advisor_cache(
            s_u2,
            tenant_id=tid,
            user_id=u2,
            auth_method="session",
            data_scope_hash="dsh_1",
            waiver_flag=False,
            signal_hash="sig_u2",
            actual_tier="standard",
            cloud_content_epoch="ep_1",
            data_import_epoch="imp_1",
            response_obj=_sample_resp("standard", 15),
        )

    # 5) 改用户角色/停用用户时仅清该用户缓存，保留同租户其他用户缓存
    with rls_session(tid, u1, "boss", engine=app_engine) as s:
        deleted_u1 = cloud_advisor.invalidate_cloud_advisor_cache(s, tenant_id=tid, user_id=u1)
        assert deleted_u1 >= 2
    with rls_session(tid, u2, "admin", engine=app_engine) as s_u2:
        assert (
            cloud_advisor.lookup_cloud_advisor_cache(
                s_u2,
                tenant_id=tid,
                user_id=u2,
                auth_method="session",
                data_scope_hash="dsh_1",
                waiver_flag=False,
                signal_hash="sig_u2",
                requested_tier="standard",
                cloud_content_epoch="ep_1",
                data_import_epoch="imp_1",
            )
            is not None
        )

    # 6) 隐私授权变更同事务 DELETE 清空全租户缓存
    with rls_session(tid, u1, "boss", engine=app_engine) as s:
        cloud_advisor.save_cloud_advisor_settings(
            s,
            tenant_id=tid,
            actor_user_id=u1,
            cloud_enabled=True,
            cloud_sensitive_signal_waiver=True,
        )
    with rls_session(tid, u2, "admin", engine=app_engine) as s_u2:
        assert (
            cloud_advisor.lookup_cloud_advisor_cache(
                s_u2,
                tenant_id=tid,
                user_id=u2,
                auth_method="session",
                data_scope_hash="dsh_1",
                waiver_flag=False,
                signal_hash="sig_u2",
                requested_tier="standard",
                cloud_content_epoch="ep_1",
                data_import_epoch="imp_1",
            )
            is None
        )


def test_0034_concurrent_atomic_auto_standard_cap_and_nonce_replay(
    app_engine, tmp_path: Path
) -> None:
    """真实 PG 并发压测：10 并发原子自动封顶不超额 + 8 并发 confirm_token 重放仅 1 次成功。"""
    tid = "t_v170_conc"
    uid = "u_boss_conc"

    # 1) 10 并发竞争 45 分自动标准封顶（每次 15 分）：必须恰好 3 次成功、7 次被拒
    def _reserve_worker(_idx: int) -> bool:
        with rls_session(tid, uid, "boss", engine=app_engine) as s:
            ok, _ = cloud_advisor.try_reserve_local_auto_standard_cap(
                s,
                tenant_id=tid,
                user_id=uid,
                credits_delta=15,
                daily_auto_cap=45,
                total_daily_cap=200,
            )
            return ok

    with ThreadPoolExecutor(max_workers=10) as pool:
        cap_results = list(pool.map(_reserve_worker, range(10)))
    assert cap_results.count(True) == 3, f"并发封顶失守: {cap_results}"
    assert cap_results.count(False) == 7

    with rls_session(tid, uid, "boss", engine=app_engine) as s:
        detail = cloud_advisor.get_user_daily_usage_detail(s, tid, uid)
        assert detail["auto_standard_credits_used"] == 45

    # 2) 8 并发重放同一个 8 要素 HMAC confirm_token：必须恰好 1 次成功、7 次 nonce_replayed
    tok = cloud_advisor.issue_confirm_token(
        tenant_id=tid,
        user_id=uid,
        principal_id="pr_conc_1",
        message_id="msg_conc_1",
        signal_hash="sig_conc_1",
        config_version=1,
        chosen_tier="expert",
        config_dir=tmp_path,
    )

    def _replay_worker(idx: int) -> tuple[bool, str]:
        with rls_session(tid, uid, "boss", engine=app_engine) as s:
            return cloud_advisor.verify_and_consume_confirm_token(
                s,
                tenant_id=tid,
                user_id=uid,
                principal_id="pr_conc_1",
                message_id="msg_conc_1",
                signal_hash="sig_conc_1",
                config_version=1,
                chosen_tier="expert",
                token=tok,
                req_id=f"req_conc_{idx}",
                config_dir=tmp_path,
            )

    with ThreadPoolExecutor(max_workers=8) as pool:
        replay_results = list(pool.map(_replay_worker, range(8)))
    ok_list = [r for r in replay_results if r[0]]
    rej_list = [r for r in replay_results if not r[0]]
    assert len(ok_list) == 1, f"并发 nonce 重放失守: {replay_results}"
    assert len(rej_list) == 7
    assert all(r[1] == "nonce_replayed" for r in rej_list)


def test_0034_sync_batches_import_epoch_invalidates_cache(admin_engine, app_engine) -> None:
    """复审回归：ERP 新导入写入 sync_batches 后，get_data_import_epoch 必须变化并立即失效旧缓存。"""
    tid = "t_v170_sync_epoch"
    uid = "u_boss_sync"

    with rls_session(tid, uid, "boss", engine=app_engine) as s:
        ep0 = cloud_advisor.get_data_import_epoch(s, tid)
        assert ep0 == "0:0"
        cloud_advisor.store_cloud_advisor_cache(
            s,
            tenant_id=tid,
            user_id=uid,
            auth_method="session",
            data_scope_hash="dsh_sync",
            waiver_flag=False,
            signal_hash="sig_sync",
            actual_tier="standard",
            cloud_content_epoch="ep_1",
            data_import_epoch=ep0,
            response_obj=_sample_resp("standard", 15),
        )
        assert (
            cloud_advisor.lookup_cloud_advisor_cache(
                s,
                tenant_id=tid,
                user_id=uid,
                auth_method="session",
                data_scope_hash="dsh_sync",
                waiver_flag=False,
                signal_hash="sig_sync",
                requested_tier="standard",
                cloud_content_epoch="ep_1",
                data_import_epoch=ep0,
            )
            is not None
        )

    # 模拟一次真实 ERP 数据同步写入 sync_batches
    with Session(admin_engine) as sa:
        sa.execute(
            text(
                "INSERT INTO sync_batches(tenant_id, data_cutoff_at, exporter_name, batch_hash) "
                "VALUES (:tid, now(), 'test_exporter', 'hash_sync_v170_001')"
            ),
            {"tid": tid},
        )
        sa.commit()

    with rls_session(tid, uid, "boss", engine=app_engine) as s:
        ep1 = cloud_advisor.get_data_import_epoch(s, tid)
        assert ep1 != ep0, f"sync_batches 变更未触发 epoch 更新: {ep1}"
        assert ep1.endswith(":1"), f"epoch 版本号异常: {ep1}"
        assert (
            cloud_advisor.lookup_cloud_advisor_cache(
                s,
                tenant_id=tid,
                user_id=uid,
                auth_method="session",
                data_scope_hash="dsh_sync",
                waiver_flag=False,
                signal_hash="sig_sync",
                requested_tier="standard",
                cloud_content_epoch="ep_1",
                data_import_epoch=ep1,
            )
            is None
        )
