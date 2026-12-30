"""Wave 1 三本体底座契约守门测试（严格落实 Claude 四轮对抗评审全部硬条款）。

覆盖清单：
1. 5 张新增表表级权限矩阵（PG has_table_privilege 实测：FORCE RLS、REVOKE DELETE、
   ont_events REVOKE UPDATE、smb_sales 零权表隔离）；
2. std_assignments 全程零 DEFAULT（漏传抛 NotNullViolation）与三态证明 CHECK 约束、
   legacy_unknown 对业务员 RLS 不可见 + preview_assignment_backfill dry-run 报告；
3. fn_is_process_exception_active() 业务员跨片区防枚举契约测试（Claude R4 终审必带项）；
4. 多线程并发向同租户写入非交换事件压测（seq 零空洞、prev_hash 100% 连贯）；
5. 清空重放 rebuild_from_pg_events 确定性 md5(array_agg(... ORDER BY ...)) 字节级一致
   （含 GRANT/REVOKE_REP_SCOPE、RETIRE_ORG_UNIT、path_keys 级联重算、EXPIRE_EXCEPTION，
    且绝不触碰 erp_master/legacy_unknown 行）；
6. 组织树与 rep 维度/别名/属性对 smb_sales 仅限本人路径隔离，以及 ontology lint 悬挂引用检核。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import Session

from shangmao.knowledge.judgment_kb import upsert_judgment_rule
from shangmao.ontology.event_log import OntologyEvent
from shangmao.ontology.event_store import (
    append_and_apply_event,
    export_events_jsonl,
    preview_assignment_backfill,
    rebuild_from_pg_events,
    sync_role_ontologies_to_pg,
    verify_event_chain,
)
from shangmao.ontology.lint import lint_ontology
from tests.fixture_helpers import ensure_test_batch

pytestmark = pytest.mark.contract


def test_five_new_tables_privileges_and_force_rls_matrix(admin_engine) -> None:
    """用 PG has_table_privilege 逐表验真 5 张新表的权限与防篡改红线。"""
    new_tables = (
        "std_sales_order_actors",
        "ont_event_heads",
        "ont_events",
        "ont_role_registry",
        "ont_process_exceptions",
    )
    sales_zero_tables = {
        "std_sales_order_actors",
        "ont_event_heads",
        "ont_events",
        "ont_process_exceptions",
    }

    with Session(admin_engine) as s:
        for tbl in new_tables:
            # 1) 强制 FORCE RLS 且零 USING(true) 策略
            rls_row = s.execute(
                text(
                    "SELECT relrowsecurity, relforcerowsecurity"
                    " FROM pg_class c"
                    " JOIN pg_namespace n ON n.oid = c.relnamespace"
                    " WHERE n.nspname = 'public' AND c.relname = :tbl"
                ),
                {"tbl": tbl},
            ).one()
            assert rls_row[0] is True, f"{tbl} 缺少 FORCE RLS"
            assert rls_row[1] is True, f"{tbl} 缺少 FORCE RLS"

            quals = s.scalars(
                text(
                    "SELECT COALESCE(qual, '') FROM pg_policies"
                    " WHERE schemaname = 'public' AND tablename = :tbl"
                ),
                {"tbl": tbl},
            ).all()
            assert quals, f"{tbl} 缺少 RLS 策略"
            for q in quals:
                assert q.strip().lower() != "true", f"{tbl} 禁止 USING(true) 策略"

            # 2) 全角色 REVOKE DELETE（抵消 10_roles.sql 默认授权）
            for role in ("smb_app", "smb_staff", "smb_sales"):
                can_del = bool(
                    s.execute(
                        text("SELECT has_table_privilege(:r, :t, 'DELETE')"),
                        {"r": role, "t": f"public.{tbl}"},
                    ).scalar_one()
                )
                assert can_del is False, f"{role} 不得拥有 {tbl} 的 DELETE 权限"

            # 3) ont_events 额外 REVOKE UPDATE
            if tbl == "ont_events":
                for role in ("smb_app", "smb_staff", "smb_sales"):
                    can_upd = bool(
                        s.execute(
                            text("SELECT has_table_privilege(:r, :t, 'UPDATE')"),
                            {"r": role, "t": f"public.{tbl}"},
                        ).scalar_one()
                    )
                    assert can_upd is False, f"{role} 不得拥有 ont_events 的 UPDATE 权限"

            # 4) smb_sales 零权表严格零权限；ont_role_registry 仅 SELECT
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                has_p = bool(
                    s.execute(
                        text("SELECT has_table_privilege('smb_sales', :t, :p)"),
                        {"t": f"public.{tbl}", "p": priv},
                    ).scalar_one()
                )
                if tbl in sales_zero_tables:
                    assert has_p is False, f"smb_sales 不得拥有 {tbl} 的 {priv} 权限"
                elif tbl == "ont_role_registry":
                    expected = priv == "SELECT"
                    assert has_p is expected, f"smb_sales 在 ont_role_registry 的 {priv} 权限异常"


def test_std_assignments_zero_default_and_three_way_proof_check(
    admin_engine, as_role, seed
) -> None:
    """验证 std_assignments 无 DEFAULT、三态硬约束、legacy_unknown 隔离与 dry-run 预检。"""
    t = seed.tenant_id
    with Session(admin_engine) as s:
        # 1) 校验列默认值为 NULL（全程不设 DEFAULT）
        col_default = s.execute(
            text(
                "SELECT column_default FROM information_schema.columns"
                " WHERE table_schema = 'public'"
                "   AND table_name = 'std_assignments'"
                "   AND column_name = 'assignment_source'"
            )
        ).scalar_one()
        assert col_default is None, f"assignment_source 严禁设 DEFAULT，实际={col_default!r}"

        bid = ensure_test_batch(s, t)
        cid_ok = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'C-OK', '正规主档店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        cid_leg = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'C-LEG', '存量未知店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        s.commit()

        # 2) 漏传 assignment_source 直接在 PG 内核抛 NotNullViolation (IntegrityError)
        with pytest.raises(IntegrityError):
            s.execute(
                text(
                    "INSERT INTO std_assignments (tenant_id, customer_id, rep_user_id, valid_from)"
                    " VALUES (:t, :c, 'rep-1', '2026-01-01')"
                ),
                {"t": t, "c": cid_ok},
            )
        s.rollback()

        # 3) 伪造 erp_master 但缺 import_batch_id 被三态 CHECK 拦截
        with pytest.raises(IntegrityError):
            s.execute(
                text(
                    "INSERT INTO std_assignments"
                    " (tenant_id, customer_id, rep_user_id, valid_from,"
                    "  assignment_source, import_batch_id)"
                    " VALUES (:t, :c, 'rep-1', '2026-01-01', 'erp_master', NULL)"
                ),
                {"t": t, "c": cid_ok},
            )
        s.rollback()

        # 4) 伪造 admin_grant 但缺 grant_event_id 被三态 CHECK 拦截
        with pytest.raises(IntegrityError):
            s.execute(
                text(
                    "INSERT INTO std_assignments"
                    " (tenant_id, customer_id, rep_user_id, valid_from,"
                    "  assignment_source, grant_event_id)"
                    " VALUES (:t, :c, 'rep-1', '2026-01-01', 'admin_grant', NULL)"
                ),
                {"t": t, "c": cid_ok},
            )
        s.rollback()

        # 5) 写入一条 erp_master 与一条 legacy_unknown，验证订单与归属在 smb_sales 下的差异
        s.execute(
            text(
                "INSERT INTO std_assignments"
                " (tenant_id, customer_id, rep_user_id, valid_from,"
                "  assignment_source, import_batch_id)"
                " VALUES (:t, :c_ok, 'rep-1', '2026-01-01', 'erp_master', :bid),"
                "        (:t, :c_leg, 'rep-1', '2026-01-01', 'legacy_unknown', NULL)"
            ),
            {"t": t, "c_ok": cid_ok, "c_leg": cid_leg, "bid": bid},
        )
        for dn, cid in (("SO-OK-1", cid_ok), ("SO-LEG-1", cid_leg)):
            s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id, batch_id)"
                    " VALUES (:t, :dn, '2026-03-01', now(), :cid, :bid)"
                ),
                {"t": t, "dn": dn, "cid": cid, "bid": bid},
            )
        s.commit()

    # 业务员只能看到 erp_master 的订单，legacy_unknown 被严格拦截
    with as_role(t, "rep-1", "sales") as s:
        seen_docs = set(
            s.scalars(text("SELECT doc_no FROM std_sales_orders WHERE tenant_id = :t"), {"t": t})
        )
        assert seen_docs == {"SO-OK-1"}

    # 管理岗 dry-run 预检准确报出受影响的 legacy_unknown 明细
    with as_role(t, "boss-1", "boss") as s:
        preview = preview_assignment_backfill(s, t)
        assert preview["legacy_unknown_active_count"] == 1
        assert preview["safe_to_flip_rls"] is False
        assert preview["impacted_reps"] == ["rep-1"]
        assert preview["impacted_rows"][0]["customer_name"] == "存量未知店"


def test_fn_is_process_exception_active_blocks_sales_cross_rep_enumeration(
    admin_engine, as_role, seed
) -> None:
    """Claude 第 4 轮终审必带契约测试：smb_sales 查非本人客户生效白名单一律返回 FALSE。"""
    t = seed.tenant_id
    t_other = f"{t}-other"
    with Session(admin_engine) as s:
        bid = ensure_test_batch(s, t)
        cid_a = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'C-REP-A', 'A区重点店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        cid_b = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'C-REP-B', 'B区重点店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO std_assignments"
                " (tenant_id, customer_id, rep_user_id, valid_from,"
                "  assignment_source, import_batch_id)"
                " VALUES (:t, :ca, 'rep-a', '2026-01-01', 'erp_master', :bid),"
                "        (:t, :cb, 'rep-b', '2026-01-01', 'erp_master', :bid)"
            ),
            {"t": t, "ca": cid_a, "cb": cid_b, "bid": bid},
        )
        s.commit()

    # 老板通过单轨事件为 A 店、B 店与总仓分别签认生效白名单
    with as_role(t, "boss-1", "boss") as s:
        for exc_id, stype, sval in (
            (f"exc-a-{t}", "customer", str(cid_a)),
            (f"exc-b-{t}", "customer", str(cid_b)),
            (f"exc-wh-{t}", "warehouse", "总仓"),
            (f"exc-co-{t}", "company", "*"),
        ):
            append_and_apply_event(
                s,
                OntologyEvent(
                    tenant_id=t,
                    event_type="UPSERT_PROCESS_EXCEPTION",
                    occurred_at="2026-03-01T10:00:00+08:00",
                    actor="boss-1",
                    evidence_ref="boss_signoff",
                    payload={
                        "exception_id": exc_id,
                        "process_code": "free_gift_threshold",
                        "scope_type": stype,
                        "scope_value": sval,
                        "reason": "老板首日特例白名单",
                        "valid_from": "2026-03-01",
                        "review_by_date": "2026-12-31",
                    },
                ),
            )
        s.commit()

    # 1) 老板全量可查
    with as_role(t, "boss-1", "boss") as s:
        for stype, sval in (
            ("customer", str(cid_a)),
            ("customer", str(cid_b)),
            ("warehouse", "总仓"),
        ):
            ok = s.execute(
                text(
                    "SELECT fn_is_process_exception_active("
                    " :t, 'free_gift_threshold', :st, :sv, DATE '2026-06-01')"
                ),
                {"t": t, "st": stype, "sv": sval},
            ).scalar_one()
            assert ok is True

    # 2) rep-a（smb_sales）：
    #    - 无法直查 ont_process_exceptions 表；
    #    - 查本人归属的 cid_a 返回 TRUE；
    #    - 查非本人归属但确实有生效白名单的 cid_b 必须返回 FALSE（防枚举探测）；
    #    - 查 warehouse 范围返回 FALSE；
    #    - 查其他租户返回 FALSE。
    with as_role(t, "rep-a", "sales") as s, pytest.raises(ProgrammingError):
        s.execute(text("SELECT count(*) FROM ont_process_exceptions"))

    with as_role(t, "rep-a", "sales") as s:
        own_ok = s.execute(
            text(
                "SELECT fn_is_process_exception_active("
                " :t, 'free_gift_threshold', 'customer', :sv, DATE '2026-06-01')"
            ),
            {"t": t, "sv": str(cid_a)},
        ).scalar_one()
        assert own_ok is True

        peer_ok = s.execute(
            text(
                "SELECT fn_is_process_exception_active("
                " :t, 'free_gift_threshold', 'customer', :sv, DATE '2026-06-01')"
            ),
            {"t": t, "sv": str(cid_b)},
        ).scalar_one()
        assert peer_ok is False, "越权探测同事客户白名单必须返回 FALSE"

        wh_ok = s.execute(
            text(
                "SELECT fn_is_process_exception_active("
                " :t, 'free_gift_threshold', 'warehouse', '总仓', DATE '2026-06-01')"
            ),
            {"t": t},
        ).scalar_one()
        assert wh_ok is False

        cross_t = s.execute(
            text(
                "SELECT fn_is_process_exception_active("
                " :t_other, 'free_gift_threshold', 'company', '*', DATE '2026-06-01')"
            ),
            {"t_other": t_other},
        ).scalar_one()
        assert cross_t is False


def test_concurrent_non_commutative_pg_events_zero_holes_and_intact_hash_chain(
    app_engine, as_role, seed
) -> None:
    """多线程并发向同一租户追加非交换事件，验证 seq 零空洞且 prev_hash 100% 连贯。"""
    t = seed.tenant_id

    # 先创建维度骨架
    with as_role(t, "boss-1", "boss") as s:
        append_and_apply_event(
            s,
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION",
                occurred_at="2026-03-01T08:00:00+00:00",
                actor="boss-1",
                payload={"dim_key": "org_unit", "name": "组织片区", "target_entity_type": "rep"},
            ),
        )
        s.commit()

    def _worker(idx: int) -> list[int]:
        seqs: list[int] = []
        code = f"UNIT_{idx}"
        nk = f"dim:org_unit:{code}"
        # 每个线程执行非交换序列：UPSERT -> RETIRE -> UPSERT
        events = [
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                occurred_at=f"2026-03-01T09:{idx:02d}:01+00:00",
                actor=f"worker-{idx}",
                payload={"dim_key": "org_unit", "code": code, "name": f"片区{idx}"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="RETIRE_ORG_UNIT",
                occurred_at=f"2026-03-01T09:{idx:02d}:02+00:00",
                actor=f"worker-{idx}",
                payload={"dim_key": "org_unit", "node_key": nk, "close_date": "2026-03-01"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                occurred_at=f"2026-03-01T09:{idx:02d}:03+00:00",
                actor=f"worker-{idx}",
                payload={"dim_key": "org_unit", "code": code, "name": f"片区{idx}-重启"},
            ),
        ]
        for ev in events:
            with as_role(t, "boss-1", "boss") as s:
                stored = append_and_apply_event(s, ev)
                s.commit()
                seqs.append(stored.seq)
        return seqs

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_worker, range(6)))

    flat_seqs = sorted(seq for sub in results for seq in sub)
    # 1 条前置维度事件 + 6 * 3 = 19 条事件，严格无空洞 2..19
    assert flat_seqs == list(range(2, 20))

    with as_role(t, "boss-1", "boss") as s:
        ok, errs = verify_event_chain(s, t)
        assert ok is True, f"事件链校验失败: {errs}"
        # 所有重启节点最终状态均未退役且名称为重启态
        rows = s.execute(
            text(
                "SELECT code, name, retired_at, path_keys"
                " FROM ont_dimension_nodes"
                " WHERE tenant_id = :t AND dim_key = 'org_unit'"
                " ORDER BY code"
            ),
            {"t": t},
        ).all()
        assert len(rows) == 6
        for idx, r in enumerate(rows):
            assert r[1] == f"片区{idx}-重启"
            assert r[2] is None
            assert list(r[3]) == [f"dim:org_unit:UNIT_{idx}"]


def test_pg_rebuild_deterministic_md5_parity_and_partial_admin_grant_replay(
    admin_engine, as_role, seed, tmp_path
) -> None:
    """清空重放前后带显式 ORDER BY 的 md5 100% 相等，且绝不碰 erp_master/legacy_unknown。"""
    t = seed.tenant_id
    with Session(admin_engine) as s:
        bid = ensure_test_batch(s, t)
        cid_erp = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'C-ERP', '主档老店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        cid_grant = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'C-GR', '划转新店', 'terminal') RETURNING customer_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        # 预置 erp_master 与 legacy_unknown（rebuild 严禁触碰这两行）
        s.execute(
            text(
                "INSERT INTO std_assignments"
                " (tenant_id, customer_id, rep_user_id, valid_from,"
                "  assignment_source, import_batch_id)"
                " VALUES (:t, :c_erp, 'rep-erp', '2026-01-01', 'erp_master', :bid),"
                "        (:t, :c_gr, 'rep-leg', '2026-01-01', 'legacy_unknown', NULL)"
            ),
            {"t": t, "c_erp": cid_erp, "c_gr": cid_grant, "bid": bid},
        )
        s.commit()

    # 依次写入复合生命周期事件
    with as_role(t, "boss-1", "boss") as s:
        sync_role_ontologies_to_pg(
            s, t, actor="boss-1", occurred_at="2026-03-01T08:00:00+00:00"
        )
        grant_ev = OntologyEvent(
            event_id=f"ev-grant-{t}",
            tenant_id=t,
            event_type="GRANT_REP_SCOPE",
            occurred_at="2026-03-02T09:00:00+00:00",
            actor="boss-1",
            evidence_ref="card3_confirm",
            payload={
                "customer_id": cid_grant,
                "rep_user_id": "rep-new",
                "valid_from": "2026-03-02",
            },
        )
        exc_ev = OntologyEvent(
            event_id=f"ev-exc-{t}",
            tenant_id=t,
            event_type="UPSERT_PROCESS_EXCEPTION",
            occurred_at="2026-03-02T10:00:00+00:00",
            actor="boss-1",
            evidence_ref="card2_signoff",
            payload={
                "exception_id": f"exc-life-{t}",
                "process_code": "large_order_credit",
                "scope_type": "customer",
                "scope_value": str(cid_grant),
                "reason": "老板特批大客户",
                "valid_from": "2026-03-02",
                "review_by_date": "2026-03-15",
            },
        )
        events_seq = [
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION",
                occurred_at="2026-03-01T08:05:00+00:00",
                actor="boss-1",
                payload={"dim_key": "org_unit", "name": "组织树", "target_entity_type": "rep"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                occurred_at="2026-03-01T08:06:00+00:00",
                actor="boss-1",
                payload={"dim_key": "org_unit", "code": "HQ", "name": "总部"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                occurred_at="2026-03-01T08:07:00+00:00",
                actor="boss-1",
                payload={
                    "dim_key": "org_unit",
                    "code": "EAST",
                    "name": "东区",
                    "parent_node_key": "dim:org_unit:HQ",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                occurred_at="2026-03-01T08:08:00+00:00",
                actor="boss-1",
                payload={
                    "dim_key": "org_unit",
                    "code": "TEAM1",
                    "name": "一组",
                    "parent_node_key": "dim:org_unit:EAST",
                },
            ),
            # 改挂 EAST 直接到根，验证后代 TEAM1 path_keys 同事务级联重算
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                occurred_at="2026-03-01T08:09:00+00:00",
                actor="boss-1",
                payload={
                    "dim_key": "org_unit",
                    "code": "EAST",
                    "name": "东区独立部",
                    "parent_node_key": None,
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                occurred_at="2026-03-01T08:10:00+00:00",
                actor="boss-1",
                payload={
                    "entity_type": "rep",
                    "entity_key": "rep:rep-new",
                    "dim_key": "org_unit",
                    "node_code": "TEAM1",
                    "valid_from": "2026-03-01",
                },
            ),
            grant_ev,
            exc_ev,
            # 定时巡检发 EXPIRE_EXCEPTION 事件（不直写表）
            OntologyEvent(
                tenant_id=t,
                event_type="EXPIRE_EXCEPTION",
                occurred_at="2026-03-16T01:00:00+00:00",
                actor="scheduler:patrol",
                payload={"exception_id": f"exc-life-{t}"},
            ),
            # 成对撤回管理员授出的视野（闭合 valid_to）
            OntologyEvent(
                tenant_id=t,
                event_type="REVOKE_REP_SCOPE",
                occurred_at="2026-03-20T12:00:00+00:00",
                actor="boss-1",
                payload={"grant_event_id": grant_ev.event_id, "valid_to": "2026-03-20"},
            ),
        ]
        for ev in events_seq:
            append_and_apply_event(s, ev)

        # 验证父节点有未退役子节点时 RETIRE_ORG_UNIT 被拦截
        with pytest.raises(ValueError, match="未退役子节点"), s.begin_nested():
            append_and_apply_event(
                s,
                OntologyEvent(
                    tenant_id=t,
                    event_type="RETIRE_ORG_UNIT",
                    occurred_at="2026-03-21T08:00:00+00:00",
                    actor="boss-1",
                    payload={"dim_key": "org_unit", "code": "EAST"},
                ),
            )

        # 退役叶子节点 TEAM1 成功并自动闭合挂靠成员 valid_to
        append_and_apply_event(
            s,
            OntologyEvent(
                tenant_id=t,
                event_type="RETIRE_ORG_UNIT",
                occurred_at="2026-03-21T09:00:00+00:00",
                actor="boss-1",
                payload={"dim_key": "org_unit", "code": "TEAM1", "close_date": "2026-03-21"},
            ),
        )
        # 验证单向导出 events.jsonl（同事务内读取后提交）
        exported = export_events_jsonl(s, t, tmp_path / "events.jsonl")
        assert exported >= 15
        s.commit()

    def _snapshot_hashes(sess: Session) -> dict[str, str]:
        queries = {
            "dim_nodes": (
                "SELECT md5(COALESCE(array_agg("
                "  node_key || '|' || name || '|' || COALESCE(parent_node_key, '') || '|'"
                "  || depth::text || '|' || array_to_string(path_keys, ',') || '|'"
                "  || COALESCE(retired_at::text, '')"
                "  ORDER BY node_key"
                ")::text, '')) FROM ont_dimension_nodes WHERE tenant_id = :t"
            ),
            "dim_bindings": (
                "SELECT md5(COALESCE(array_agg("
                "  binding_key || '|' || node_key || '|' || valid_from::text || '|'"
                "  || COALESCE(valid_to::text, '') || '|' || confirmed_at::text"
                "  ORDER BY binding_key"
                ")::text, '')) FROM ont_entity_dimension_bindings WHERE tenant_id = :t"
            ),
            "exceptions": (
                "SELECT md5(COALESCE(array_agg("
                "  exception_id || '|' || process_code || '|' || scope_type || '|' || scope_value"
                "  || '|' || status || '|' || source_event_id || '|' || updated_at::text"
                "  ORDER BY exception_id"
                ")::text, '')) FROM ont_process_exceptions WHERE tenant_id = :t"
            ),
            "roles": (
                "SELECT md5(COALESCE(array_agg("
                "  role_id || '|' || version || '|' || yaml_sha256 || '|' || source_event_id"
                "  || '|' || updated_at::text"
                "  ORDER BY role_id"
                ")::text, '')) FROM ont_role_registry WHERE tenant_id = :t"
            ),
            "assignments": (
                "SELECT md5(COALESCE(array_agg("
                "  customer_id::text || '|' || rep_user_id || '|' || valid_from::text || '|'"
                "  || COALESCE(valid_to::text, '') || '|' || assignment_source || '|'"
                "  || COALESCE(import_batch_id::text, '') || '|'"
                "  || COALESCE(grant_event_id, '')"
                "  ORDER BY assignment_source, customer_id, rep_user_id, valid_from"
                ")::text, '')) FROM std_assignments WHERE tenant_id = :t"
            ),
        }
        return {k: str(sess.execute(text(q), {"t": t}).scalar_one()) for k, q in queries.items()}

    with Session(admin_engine) as s:
        before = _snapshot_hashes(s)
        # 验证 TEAM1 级联重算后的 path_keys 与关闭态
        team1_path = s.execute(
            text(
                "SELECT path_keys FROM ont_dimension_nodes"
                " WHERE tenant_id = :t AND node_key = 'dim:org_unit:TEAM1'"
            ),
            {"t": t},
        ).scalar_one()
        assert list(team1_path) == ["dim:org_unit:EAST", "dim:org_unit:TEAM1"]

        replayed = rebuild_from_pg_events(s, t)
        s.commit()
        assert replayed >= 15

        after = _snapshot_hashes(s)
        assert after == before, f"rebuild 确定性哈希不一致: before={before}, after={after}"

        # 再次显式断言 erp_master 与 legacy_unknown 未被删改
        preserved = s.execute(
            text(
                "SELECT assignment_source, COUNT(*) FROM std_assignments"
                " WHERE tenant_id = :t GROUP BY assignment_source ORDER BY assignment_source"
            ),
            {"t": t},
        ).all()
        assert {str(r[0]): int(r[1]) for r in preserved} == {
            "admin_grant": 1,
            "erp_master": 1,
            "legacy_unknown": 1,
        }


def test_org_unit_rep_isolation_and_lint_dangling_source_ref(
    as_role, seed
) -> None:
    """验证业务员组织路径隔离、本人 rep 隔离，以及 ontology lint 悬挂 source_ref 告警。"""
    t = seed.tenant_id
    with as_role(t, "boss-1", "boss") as s:
        exc_ev = OntologyEvent(
            event_id=f"ev-exc-ref-{t}",
            tenant_id=t,
            event_type="UPSERT_PROCESS_EXCEPTION",
            occurred_at="2026-03-01T10:00:00+00:00",
            actor="boss-1",
            payload={
                "exception_id": f"exc-ref-{t}",
                "process_code": "gift_rule",
                "scope_type": "company",
                "scope_value": "*",
                "valid_from": "2026-03-01",
                "review_by_date": "2026-04-01",
            },
        )
        for ev in (
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION",
                occurred_at="2026-03-01T08:00:00+00:00",
                actor="boss-1",
                payload={"dim_key": "org_unit", "name": "组织片区", "target_entity_type": "rep"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                occurred_at="2026-03-01T08:01:00+00:00",
                actor="boss-1",
                payload={"dim_key": "org_unit", "code": "HQ", "name": "总部"},
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                occurred_at="2026-03-01T08:02:00+00:00",
                actor="boss-1",
                payload={
                    "dim_key": "org_unit",
                    "code": "EAST",
                    "name": "东区",
                    "parent_node_key": "dim:org_unit:HQ",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_DIMENSION_NODE",
                occurred_at="2026-03-01T08:03:00+00:00",
                actor="boss-1",
                payload={
                    "dim_key": "org_unit",
                    "code": "WEST",
                    "name": "西区",
                    "parent_node_key": "dim:org_unit:HQ",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                occurred_at="2026-03-01T08:04:00+00:00",
                actor="boss-1",
                payload={
                    "entity_type": "rep",
                    "entity_key": "rep:rep-east",
                    "dim_key": "org_unit",
                    "node_code": "EAST",
                    "valid_from": "2026-03-01",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="BIND_DIMENSION",
                occurred_at="2026-03-01T08:05:00+00:00",
                actor="boss-1",
                payload={
                    "entity_type": "rep",
                    "entity_key": "rep:rep-west",
                    "dim_key": "org_unit",
                    "node_code": "WEST",
                    "valid_from": "2026-03-01",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_ALIAS",
                occurred_at="2026-03-01T08:06:00+00:00",
                actor="boss-1",
                payload={
                    "entity_type": "rep",
                    "entity_key": "rep:rep-east",
                    "alias_text": "0231",
                },
            ),
            OntologyEvent(
                tenant_id=t,
                event_type="UPSERT_ALIAS",
                occurred_at="2026-03-01T08:07:00+00:00",
                actor="boss-1",
                payload={
                    "entity_type": "rep",
                    "entity_key": "rep:rep-west",
                    "alias_text": "0232",
                },
            ),
            exc_ev,
        ):
            append_and_apply_event(s, ev)

        # 建立引用该白名单事件的判断库规则，然后撤销该白名单，触发 lint 悬挂引用告警
        upsert_judgment_rule(
            s,
            tenant_id=t,
            actor_user_id="boss-1",
            actor_role="boss",
            rule_code="GIFT_REF_TEST",
            domain="boss_redline",
            title="赠品白名单引用规则",
            rule_statement="本规则引用历史特例白名单，如白名单撤销需复核。",
            visibility_tier="staff",
            allowed_roles=["boss", "ops"],
            source_ref=f"ont_event:{exc_ev.event_id}",
        )
        append_and_apply_event(
            s,
            OntologyEvent(
                tenant_id=t,
                event_type="REVOKE_EXCEPTION",
                occurred_at="2026-03-05T10:00:00+00:00",
                actor="boss-1",
                payload={"exception_id": f"exc-ref-{t}"},
            ),
        )
        lrep = lint_ontology(s, t, role="boss")
        assert not lrep.ok
        assert any("GIFT_REF_TEST" in e and "revoked" in e for e in lrep.errors)
        s.commit()

    # rep-east 只能看见 HQ + EAST，看不到 WEST，也看不到 rep-west 的别名与绑定
    with as_role(t, "rep-east", "sales") as s:
        vis_nodes = set(
            s.scalars(
                text(
                    "SELECT code FROM ont_dimension_nodes"
                    " WHERE tenant_id = :t AND dim_key = 'org_unit'"
                ),
                {"t": t},
            )
        )
        assert vis_nodes == {"HQ", "EAST"}

        vis_aliases = set(
            s.scalars(
                text(
                    "SELECT alias_text FROM ont_entity_aliases"
                    " WHERE tenant_id = :t AND entity_type = 'rep'"
                ),
                {"t": t},
            )
        )
        assert vis_aliases == {"0231"}

        vis_binds = set(
            s.scalars(
                text(
                    "SELECT entity_key FROM ont_entity_dimension_bindings"
                    " WHERE tenant_id = :t AND entity_type = 'rep'"
                ),
                {"t": t},
            )
        )
        assert vis_binds == {"rep:rep-east"}
