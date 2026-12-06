"""WO-45 契约与渗透测试：五岗位数据投影一致性、DB 层 RLS 防提权与迁移往返验证。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from psycopg.errors import InsufficientPrivilege
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, ProgrammingError

from shangmao.api.cockpit_auth import ViewerContext, contains_sensitive_keys
from shangmao.api.cockpit_queries import (
    query_efficiency,
    query_operations,
    query_overview,
    query_products,
    resolve_filters,
)
from shangmao.api.cockpit_queries_l23 import query_finance, query_procurement
from shangmao.db.session import rls_session
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.modules.catalog import DATASET_CATALOG, project_dataset
from shangmao.modules.compiler import (
    ModuleCompileError,
    compile_module_spec,
    execute_module_spec,
)
from shangmao.modules.envelope_cache import EnvelopeCache
from shangmao.modules.spec import LockedWidgetPayload, ModuleSpec
from shangmao.modules.store import (
    ModuleNotFoundError,
    QuotaExceededError,
    VersionConflictError,
    archive_module,
    create_draft_module,
    get_module_by_slug,
    list_module_revisions,
    list_visible_modules,
    publish_module,
    reorder_modules,
    rollback_module,
    update_module_spec,
)

pytestmark = pytest.mark.contract


def _seed_wo45_tenant(seed, tenant_suffix: str = "a") -> str:
    t = f"{seed.tenant_id}_{tenant_suffix}"
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"wo45-{t}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="zhoupu-test",
                source_system="zhoupu",
                tables={
                    "customers": [
                        {
                            "external_code": "C1",
                            "name": "北区阳光超市",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "C2",
                            "name": "南区旺客便利",
                            "customer_role": "terminal",
                        },
                    ],
                    "products": [
                        {
                            "sku": "SKU001",
                            "name": "伊利纯牛奶250ml",
                            "base_category": "常温奶",
                            "unit_cost": "30.00",
                        },
                        {
                            "sku": "SKU002",
                            "name": "君乐宝酸奶139g",
                            "base_category": "低温奶",
                            "unit_cost": "40.00",
                        },
                    ],
                    "warehouses": [
                        {"name": "一号主仓", "warehouse_type": "main"},
                    ],
                    "sales_orders": [
                        {
                            "doc_no": "SO-4501",
                            "business_date": "2026-10-05",
                            "customer_name": "北区阳光超市",
                            "route_name": "城北线",
                            "业务员": "张业务",
                        },
                        {
                            "doc_no": "SO-4502",
                            "business_date": "2026-10-12",
                            "customer_name": "南区旺客便利",
                            "route_name": "城南线",
                            "业务员": "李业务",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-4501",
                            "line_no": "1",
                            "sku": "SKU001",
                            "trade_qty": "20",
                            "trade_unit": "箱",
                            "trade_unit_price": "50.00",
                            "base_unit": "箱",
                            "base_qty": "20",
                            "unit_cost": "30.00",
                        },
                        {
                            "doc_no": "SO-4502",
                            "line_no": "1",
                            "sku": "SKU002",
                            "trade_qty": "10",
                            "trade_unit": "箱",
                            "trade_unit_price": "60.00",
                            "base_unit": "箱",
                            "base_qty": "10",
                            "unit_cost": "40.00",
                        },
                    ],
                    "returns": [
                        {
                            "doc_no": "RT-4501",
                            "business_date": "2026-10-12",
                            "customer_name": "南区旺客便利",
                            "original_order_doc_no": "SO-4502",
                        }
                    ],
                    "return_lines": [
                        {
                            "doc_no": "RT-4501",
                            "line_no": "1",
                            "sku": "SKU002",
                            "trade_qty": "1",
                            "trade_unit": "箱",
                            "trade_unit_price": "60.00",
                            "base_unit": "箱",
                            "base_qty": "1",
                        }
                    ],
                    "inventory_snapshots": [
                        {
                            "snapshot_date": "2026-10-31",
                            "warehouse_name": "一号主仓",
                            "sku": "SKU001",
                            "on_hand": "15",
                            "allocated": "0",
                            "available": "15",
                        },
                        {
                            "snapshot_date": "2026-10-31",
                            "warehouse_name": "一号主仓",
                            "sku": "SKU002",
                            "on_hand": "200",
                            "allocated": "0",
                            "available": "200",
                        },
                    ],
                    "ar_snapshots": [
                        {
                            "snapshot_date": "2026-10-31",
                            "customer_name": "北区阳光超市",
                            "balance": "1200.00",
                        }
                    ],
                },
            ),
        )
        # 仅给 sales-1 分配北区阳光超市（让 sales 视角能测试辖区隔离与口径）
        c1_id = s.scalar(
            text(
                "SELECT customer_id FROM std_customers"
                " WHERE tenant_id = :t AND name = '北区阳光超市'"
            ),
            {"t": t},
        )
        s.execute(
            text(
                'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                "exporter_name, batch_hash) SELECT CAST(:t AS text), now(), 'test-fixture', "
                "'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS (SELECT 1 FROM "
                'sync_batches WHERE tenant_id = CAST(:t AS text)) ON CONFLICT (tenant_id, '
                'batch_hash) DO NOTHING RETURNING batch_id), _b AS (SELECT batch_id FROM _ins '
                'UNION ALL SELECT batch_id FROM sync_batches WHERE tenant_id = CAST(:t AS '
                'text)) INSERT INTO std_assignments (tenant_id, customer_id, rep_user_id, '
                "valid_from, assignment_source, import_batch_id) VALUES (:t, :cid, 'sales-1', "
                "'2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1))"
            ),
            {"t": t, "cid": c1_id},
        )
    return t


def _sample_spec(widgets: list[dict[str, Any]], title: str = "巡检专题") -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "title": title,
        "subtitle": "自动测试专题",
        "icon": "layers",
        "menu_group": "custom",
        "sections": [{"id": "sec_main", "title": "核心内容", "widgets": widgets}],
    }


def test_wo45_role_dataset_matrix_parity_and_cache_memoization(seed) -> None:
    """闭环 P0-1 / P0-2 / P1-2：五岗位矩阵、0.00 数值一致、投影前扫雷与缓存单次查库。"""
    t = _seed_wo45_tenant(seed, "parity")
    role_users = [
        ("boss", "boss-1"),
        ("finance", "fin-1"),
        ("scm", "scm-1"),
        ("ops", "ops-1"),
        ("sales", "sales-1"),
    ]

    for role, uid in role_users:
        viewer = ViewerContext(tenant_id=t, user_id=uid, role=role, is_demo=False)
        with rls_session(t, uid, role, read_only=True, statement_timeout_ms=10000) as s:
            flt = resolve_filters(s, viewer)
            cache = EnvelopeCache(s, viewer, flt)

            # 1. 所有该岗位有权限的数据集，投影前原始结构必须 0 敏感键命中
            for ds_id, ds in DATASET_CATALOG.items():
                if not ds.role_permitted(role):
                    with pytest.raises(PermissionError):
                        project_dataset(cache, ds, ds.default_widget, {})
                    continue
                env, raw_proj, payload, _avail = project_dataset(cache, ds, ds.default_widget, {})
                assert contains_sensitive_keys(raw_proj, role) == [], (
                    f"{role} 读取 {ds_id} 泄漏敏感键"
                )
                assert contains_sensitive_keys(payload.model_dump(), role) == []
                if role == "sales":
                    # DisclosureOut 私有属性 _hide_quarantine 必须保持，不输出挂起字段
                    d_dump = env.disclosure.model_dump()
                    assert "quarantine_pending_rows" not in d_dump
                    assert "quarantine_pending_amount_cents" not in d_dump

            # 2. 与原生 query_* 逐字段 0.00 一致校验
            ov = query_overview(s, viewer, flt)
            _, ov_proj, _, _ = project_dataset(
                cache, DATASET_CATALOG["sales.kpi_summary"], "kpi_strip", {}
            )
            assert ov_proj["net_sales_cents"] == ov.data["kpi"]["net_sales_cents"]
            assert ov_proj["valid_order_count"] == ov.data["kpi"]["valid_order_count"]
            assert ov_proj["active_store_count"] == ov.data["kpi"]["active_store_count"]

            ops_env = query_operations(s, viewer, flt)
            _, quad_proj, _, _ = project_dataset(
                cache, DATASET_CATALOG["stores.quadrant"], "scatter_quadrant", {"limit": 50}
            )
            assert quad_proj["x_median"] == ops_env.data["store_quadrant"]["x_median"]
            assert quad_proj["y_median"] == ops_env.data["store_quadrant"]["y_median"]

            prod_env = query_products(s, viewer, flt)
            _, pareto_proj, _, _ = project_dataset(
                cache, DATASET_CATALOG["products.pareto_abc"], "pareto", {"limit": 15}
            )
            assert len(pareto_proj["rows"]) == len(prod_env.data["pareto"])
            if pareto_proj["rows"]:
                assert (
                    pareto_proj["rows"][0]["net_sales_cents"]
                    == prod_env.data["pareto"][0]["net_sales_cents"]
                )

            if role in {"boss", "finance"}:
                fin_env = query_finance(s, viewer, flt)
                _, fin_proj, _, _ = project_dataset(
                    cache, DATASET_CATALOG["finance.margin_waterfall"], "kpi_strip", {}
                )
                assert (
                    fin_proj["gross_profit_one_cents"]
                    == fin_env.data["kpi"]["gross_profit_one_cents"]
                )
                _, ar_proj, _, _ = project_dataset(
                    cache, DATASET_CATALOG["finance.ar_top_balances"], "hbar", {"limit": 20}
                )
                assert (
                    ar_proj["rows"][0]["balance_cents"]
                    == fin_env.data["ar_customers"][0]["balance_cents"]
                )

            if role in {"boss", "finance", "scm"}:
                proc_env = query_procurement(s, viewer, flt)
                _, val_proj, _, _ = project_dataset(
                    cache, DATASET_CATALOG["stock.valuation_summary"], "kpi_strip", {}
                )
                assert (
                    val_proj["inventory_value_cents"]
                    == proc_env.data["kpi"]["inventory_value_cents"]
                )

            if role != "sales":
                eff_env = query_efficiency(s, viewer, flt)
                _, team_proj, _, _ = project_dataset(
                    cache, DATASET_CATALOG["team.order_taker_ranking"], "hbar", {"limit": 20}
                )
                assert len(team_proj["rows"]) == len(eff_env.data["rep_rows"])

    # 3. 请求内缓存验证：同一模块 3 个均来自 operations 的 widget，只查一次库
    boss = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
    with rls_session(t, "boss-1", "boss", read_only=True) as s:
        flt = resolve_filters(s, boss)
        c2 = EnvelopeCache(s, boss, flt)
        project_dataset(c2, DATASET_CATALOG["sales.daily_trend"], "bar_line", {"limit": 15})
        project_dataset(c2, DATASET_CATALOG["stores.lifecycle_summary"], "donut", {})
        project_dataset(c2, DATASET_CATALOG["stores.quadrant"], "scatter_quadrant", {"limit": 20})
        assert c2.db_calls == 1


def test_wo45_db_rls_penetration_and_append_only_enforcement(seed) -> None:
    """闭环 P0-3 / P1-7：直接向 PostgreSQL 发起越权 SQL，验证库层 RLS 与 REVOKE 硬拦。"""
    t_a = _seed_wo45_tenant(seed, "rls_a")
    t_b = _seed_wo45_tenant(seed, "rls_b")

    boss_a = ViewerContext(tenant_id=t_a, user_id="boss-a", role="boss", is_demo=False)
    ops_a = ViewerContext(tenant_id=t_a, user_id="ops-a", role="ops", is_demo=False)
    sales_a = ViewerContext(tenant_id=t_a, user_id="sales-1", role="sales", is_demo=False)
    boss_b = ViewerContext(tenant_id=t_b, user_id="boss-b", role="boss", is_demo=False)

    pub_spec = _sample_spec(
        [
            {
                "id": "w_kpi",
                "widget_type": "kpi_strip",
                "title": "净销概况",
                "dataset_id": "sales.kpi_summary",
                "params": {},
            }
        ],
        title="全员销售看板",
    )

    # 1. boss_a 建草稿并发布给 ops + sales
    with rls_session(t_a, boss_a.user_id, "boss") as s:
        draft_boss, _ = create_draft_module(s, boss_a, pub_spec, source_prompt="老板建表")
        pub_boss, _ = publish_module(
            s,
            boss_a,
            draft_boss.slug,
            expected_version=1,
            visibility_scope="role_shared",
            allowed_roles=["boss", "ops", "sales"],
        )
        # 再留一条未发布草稿测试 sales 不可见
        boss_draft_only, _ = create_draft_module(s, boss_a, pub_spec, source_prompt="老板草稿")

    # 2. ops_a 建自己的私有草稿
    with rls_session(t_a, ops_a.user_id, "ops") as s:
        ops_draft, _ = create_draft_module(s, ops_a, pub_spec)

    # 3. 跨租户隔离：boss_b 看不到且改不动 t_a 的任何模块
    with rls_session(t_b, boss_b.user_id, "boss") as s:
        assert list_visible_modules(s, boss_b, include_archived=True) == []
        res = s.execute(
            text(
                "UPDATE cockpit_custom_modules"
                " SET title = 'hacked', spec_version = spec_version + 1"
                " WHERE module_id = :mid"
            ),
            {"mid": pub_boss.module_id},
        )
        assert res.rowcount == 0
        # 跨租户调用配额函数必须报错
        with pytest.raises(DBAPIError):
            s.execute(text("SELECT fn_count_tenant_custom_modules(:t)"), {"t": t_a})

    # 4. ops 提权攻击 1：试图直接 SQL 把自己私有草稿 UPDATE 成 role_shared 或 published -> RLS 拦截
    with pytest.raises(DBAPIError), rls_session(t_a, ops_a.user_id, "ops") as s:
        s.execute(
            text(
                "UPDATE cockpit_custom_modules"
                " SET visibility_scope = 'role_shared', allowed_roles = ARRAY['ops'],"
                "     status = 'published', spec_version = spec_version + 1"
                " WHERE tenant_id = :t AND module_id = :mid"
            ),
            {"t": t_a, "mid": ops_draft.module_id},
        )

    # 5. ops 越权攻击 2：试图直接 SQL UPDATE 老板已发布模块 -> 0 行命中（USING 拦截）
    with rls_session(t_a, ops_a.user_id, "ops") as s:
        r_ops_upd = s.execute(
            text(
                "UPDATE cockpit_custom_modules"
                " SET title = 'ops篡改', spec_version = spec_version + 1"
                " WHERE tenant_id = :t AND module_id = :mid"
            ),
            {"t": t_a, "mid": pub_boss.module_id},
        )
        assert r_ops_upd.rowcount == 0

    # 6. sales 只能看到已发布的 role_shared 模块，看不到草稿，且完全无权读版本表
    with rls_session(t_a, sales_a.user_id, "sales") as s:
        vis = list_visible_modules(s, sales_a, include_archived=True)
        vis_ids = {m.module_id for m in vis}
        assert pub_boss.module_id in vis_ids
        assert boss_draft_only.module_id not in vis_ids
        assert ops_draft.module_id not in vis_ids

    with (
        pytest.raises((ProgrammingError, InsufficientPrivilege)),
        rls_session(t_a, sales_a.user_id, "sales") as s,
    ):
        s.execute(text("SELECT * FROM cockpit_module_revisions")).all()

    # 列级授权验证（闭环 R2 P2-7）：sales 严禁读取 source_prompt 列
    with (
        pytest.raises((ProgrammingError, InsufficientPrivilege)),
        rls_session(t_a, sales_a.user_id, "sales") as s,
    ):
        s.execute(
            text("SELECT source_prompt FROM cockpit_custom_modules WHERE tenant_id = :t"),
            {"t": t_a},
        ).all()

    # 纵深验证（闭环 R2 P2-7）：ops 严禁向老板模块伪造版本快照
    with pytest.raises(DBAPIError), rls_session(t_a, ops_a.user_id, "ops") as s:
        s.execute(
            text(
                "INSERT INTO cockpit_module_revisions ("
                "  tenant_id, module_id, spec_version, action, status,"
                "  visibility_scope, allowed_roles, compiled_effective_roles,"
                "  spec_json, actor_user_id, actor_role"
                ") VALUES ("
                "  :t, :mid, 99, 'update', 'draft', 'private_owner',"
                "  ARRAY['ops'], ARRAY['ops'], '{}'::jsonb, :uid, 'ops'"
                ")"
            ),
            {"t": t_a, "mid": pub_boss.module_id, "uid": ops_a.user_id},
        )

    # 7. 只追加与禁止删除验证：即使是 boss 也无法 DELETE 主表、无法 UPDATE/DELETE 版本表
    with (
        pytest.raises((ProgrammingError, InsufficientPrivilege)),
        rls_session(t_a, boss_a.user_id, "boss") as s,
    ):
        s.execute(
            text("DELETE FROM cockpit_custom_modules WHERE tenant_id = :t AND module_id = :mid"),
            {"t": t_a, "mid": pub_boss.module_id},
        )

    with (
        pytest.raises((ProgrammingError, InsufficientPrivilege)),
        rls_session(t_a, boss_a.user_id, "boss") as s,
    ):
        s.execute(
            text(
                "UPDATE cockpit_module_revisions SET change_note = 'tampered' WHERE tenant_id = :t"
            ),
            {"t": t_a},
        )

    with (
        pytest.raises((ProgrammingError, InsufficientPrivilege)),
        rls_session(t_a, boss_a.user_id, "boss") as s,
    ):
        s.execute(text("DELETE FROM cockpit_module_revisions WHERE tenant_id = :t"), {"t": t_a})

    # 8. 触发器验证：禁止篡改 created_by 或跳过 spec_version
    with pytest.raises(DBAPIError), rls_session(t_a, boss_a.user_id, "boss") as s:
        s.execute(
            text(
                "UPDATE cockpit_custom_modules"
                " SET created_by = 'hacker', spec_version = spec_version + 1"
                " WHERE tenant_id = :t AND module_id = :mid"
            ),
            {"t": t_a, "mid": pub_boss.module_id},
        )

    with pytest.raises(DBAPIError), rls_session(t_a, boss_a.user_id, "boss") as s:
        s.execute(
            text(
                "UPDATE cockpit_custom_modules"
                " SET title = '跳版本', spec_version = spec_version + 5"
                " WHERE tenant_id = :t AND module_id = :mid"
            ),
            {"t": t_a, "mid": pub_boss.module_id},
        )


def test_wo45_store_lifecycle_optimistic_lock_rollback_and_runtime_recheck(seed) -> None:
    """闭环 P1-6 / P2-4：草稿→乐观锁→发布→下架→回滚重编译→运行时权限复核锁定。"""
    t = _seed_wo45_tenant(seed, "lifecycle")
    boss = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
    ops = ViewerContext(tenant_id=t, user_id="ops-1", role="ops", is_demo=False)
    sales = ViewerContext(tenant_id=t, user_id="sales-1", role="sales", is_demo=False)

    spec_v1 = _sample_spec(
        [
            {
                "id": "w_kpi",
                "widget_type": "kpi_strip",
                "title": "净销",
                "dataset_id": "sales.kpi_summary",
                "params": {},
            }
        ],
        title="第一版看板",
    )
    spec_v2 = _sample_spec(
        [
            {
                "id": "w_kpi",
                "widget_type": "kpi_strip",
                "title": "净销",
                "dataset_id": "sales.kpi_summary",
                "params": {},
            },
            {
                "id": "w_pareto",
                "widget_type": "pareto",
                "title": "热销品",
                "dataset_id": "products.pareto_abc",
                "params": {"limit": 10},
            },
        ],
        title="第二版看板",
    )

    with rls_session(t, boss.user_id, "boss") as s:
        d1, _ = create_draft_module(s, boss, spec_v1)
        assert d1.spec_version == 1
        assert d1.status == "draft"

        # 乐观锁版本冲突 -> VersionConflictError
        with pytest.raises(VersionConflictError):
            update_module_spec(s, boss, d1.slug, spec_v2, expected_version=99)

        d2, _ = update_module_spec(s, boss, d1.slug, spec_v2, expected_version=1)
        assert d2.spec_version == 2
        assert d2.title == "第二版看板"

        d3, _ = publish_module(
            s,
            boss,
            d2.slug,
            expected_version=2,
            visibility_scope="role_shared",
            allowed_roles=["boss", "ops", "sales"],
            pinned=True,
        )
        assert d3.spec_version == 3
        assert d3.status == "published"
        assert d3.pinned is True

        # 下架 -> 回滚到 v1 -> 重新发布
        d4 = archive_module(s, boss, d3.slug, expected_version=3, reason="暂休")
        assert d4.status == "archived"
        assert d4.spec_version == 4

        d5, _ = rollback_module(
            s, boss, d4.slug, target_version=1, expected_version=4, reason="恢复初版"
        )
        assert d5.spec_version == 5
        assert d5.status == "draft"
        assert d5.title == "第一版看板"

        revs = list_module_revisions(s, boss, d5.slug)
        assert [r.spec_version for r in revs] == [5, 4, 3, 2, 1]

        # 钉选上限测试（最多 2 个）
        m_a, _ = create_draft_module(s, boss, spec_v1)
        m_b, _ = create_draft_module(s, boss, spec_v1)
        m_c, _ = create_draft_module(s, boss, spec_v1)
        publish_module(
            s, boss, m_a.slug, expected_version=1, visibility_scope="private_owner", pinned=True
        )
        publish_module(
            s, boss, m_b.slug, expected_version=1, visibility_scope="private_owner", pinned=True
        )
        with pytest.raises(QuotaExceededError):
            publish_module(
                s, boss, m_c.slug, expected_version=1, visibility_scope="private_owner", pinned=True
            )
        publish_module(
            s, boss, m_c.slug, expected_version=1, visibility_scope="private_owner", pinned=False
        )
        with pytest.raises(QuotaExceededError):
            reorder_modules(s, boss, [(m_c.slug, 1, True)])

    # 不存在的 slug 统一抛 ModuleNotFoundError
    with pytest.raises(ModuleNotFoundError), rls_session(t, ops.user_id, "ops") as s:
        get_module_by_slug(s, ops, "nonexistent-abc123")

    # 运行时逐 widget 权限复核：向 sales/ops 传入含敏感数据集的 spec 必降级为 LockedWidgetPayload
    mixed_spec = ModuleSpec.model_validate(
        _sample_spec(
            [
                {
                    "id": "w_kpi",
                    "widget_type": "kpi_strip",
                    "title": "净销",
                    "dataset_id": "sales.kpi_summary",
                    "params": {},
                },
                {
                    "id": "w_val",
                    "widget_type": "kpi_strip",
                    "title": "库存估值",
                    "dataset_id": "stock.valuation_summary",
                    "params": {},
                },
                {
                    "id": "w_fin",
                    "widget_type": "waterfall",
                    "title": "毛利桥",
                    "dataset_id": "finance.margin_waterfall",
                    "params": {},
                },
            ]
        )
    )
    for role_viewer in (ops, sales):
        with rls_session(t, role_viewer.user_id, role_viewer.role, read_only=True) as s:
            flt = resolve_filters(s, role_viewer)
            env = execute_module_spec(s, role_viewer, flt, d3, mixed_spec)
            by_id = {w.widget_id: w for w in env.widgets}
            assert by_id["w_kpi"].availability.status != "locked"
            assert isinstance(by_id["w_val"].payload, LockedWidgetPayload)
            assert isinstance(by_id["w_fin"].payload, LockedWidgetPayload)
            assert contains_sensitive_keys(env.model_dump(), role_viewer.role) == []
    # 编译检查本身仍拒绝非法共享
    with pytest.raises(ModuleCompileError):
        compile_module_spec(
            mixed_spec,
            actor_role="boss",
            visibility_scope="role_shared",
            requested_roles=["boss", "ops"],
        )


def test_wo45_migration_upgrade_downgrade_upgrade_roundtrip() -> None:
    """闭环 P0-4：在独立临时数据库验证 m45_cockpit_modules 升级→回退1步→再升级往返通过。"""
    import os
    import subprocess

    from sqlalchemy import create_engine

    from shangmao.config import Settings

    tmp_db = "shangmao_test_m45_rt"
    base_url = Settings().migration_database_url
    admin_url = base_url.rsplit("/", 1)[0] + "/postgres"
    target_url = base_url.rsplit("/", 1)[0] + f"/{tmp_db}"
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f"DROP DATABASE IF EXISTS {tmp_db}"))
            conn.execute(text(f"CREATE DATABASE {tmp_db}"))
        tmp_engine = create_engine(target_url, isolation_level="AUTOCOMMIT")
        try:
            with tmp_engine.connect() as conn:
                conn.execute(
                    text(
                        "DO $$ BEGIN "
                        "IF EXISTS ("
                        "SELECT 1 FROM pg_available_extensions WHERE name = 'vector'"
                        ") THEN CREATE EXTENSION IF NOT EXISTS vector; END IF; END $$;"
                    )
                )
                conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
                conn.execute(text(f"GRANT CONNECT ON DATABASE {tmp_db} TO smb_app"))
        finally:
            tmp_engine.dispose()

        env = {**os.environ, "SMB_MIGRATION_DATABASE_URL": target_url}
        repo_root = Path(__file__).resolve().parents[2]
        for args in (
            ["uv", "run", "alembic", "upgrade", "head"],
            ["uv", "run", "alembic", "downgrade", "-1"],
            ["uv", "run", "alembic", "upgrade", "head"],
        ):
            r = subprocess.run(args, cwd=repo_root, env=env, capture_output=True, text=True)
            assert r.returncode == 0, f"{args} 失败:\n{r.stdout}\n{r.stderr}"
    finally:
        with admin_engine.connect() as conn:
            conn.execute(text(f"DROP DATABASE IF EXISTS {tmp_db}"))
        admin_engine.dispose()
