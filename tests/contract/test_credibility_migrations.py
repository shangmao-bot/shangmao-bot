"""经营可信度迁移。只运行于 conftest 管理的独立测试库。"""

from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

pytestmark = pytest.mark.contract
ROOT = Path(__file__).resolve().parents[2]
NET = "0043_action_net_sales"
COUNTS = "0043b_action_document_counts"


@pytest.fixture(scope="module")
def migration_engine(admin_engine):
    """不能在其他用例的库里降级。即使升回 head，已删除的版本记录也无法恢复。"""
    name = f"smb_mig_{uuid4().hex[:16]}"
    target = admin_engine.url.set(database=name)
    engine = create_engine(target)
    with admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as maintenance:
        maintenance.execute(text(f'CREATE DATABASE "{name}"'))
        try:
            with engine.begin() as conn:
                if conn.scalar(text("SELECT 1 FROM pg_available_extensions WHERE name='vector'")):
                    conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
                conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
                conn.execute(text(f'GRANT CONNECT, TEMP ON DATABASE "{name}" TO smb_app'))
                conn.execute(text("GRANT USAGE ON SCHEMA public TO smb_app,smb_staff,smb_sales"))
            with pytest.MonkeyPatch.context() as env:
                env.setenv("SMB_TEST_DB", name)
                env.setenv(
                    "SMB_MIGRATION_DATABASE_URL", target.render_as_string(hide_password=False)
                )
                command.upgrade(_config(), "head")
                with engine.connect() as db:
                    assert db.scalar(text("SELECT current_database()")) == name
                    assert (
                        db.scalar(text("SELECT version_num FROM alembic_version"))
                        == "0046_wo72_wave3_return_cost_and_daily_rollup"
                    )
                yield engine
        finally:
            engine.dispose()
            maintenance.execute(text(f'DROP DATABASE "{name}"'))


def _config():
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    return cfg


def _function_state(engine):
    with engine.connect() as db:
        rows = db.execute(
            text("""
            SELECT proname, oid, proowner, proacl, prosecdef,
                   has_function_privilege('smb_staff',oid,'EXECUTE'),
                   has_function_privilege('smb_sales',oid,'EXECUTE'),
                   pg_get_functiondef(oid)
            FROM pg_proc
            WHERE pronamespace = 'public'::regnamespace AND proname IN
                ('fn_action_net_sales','fn_verify_action_evidence_in_db')
        """)
        ).all()
    assert len(rows) == 2
    net, guard = sorted(rows)
    assert net[4:7] == (False, True, True)
    assert guard[4:7] == (True, False, False)
    return net, guard


def test_0043_and_0043b_reversible(migration_engine):
    admin_engine = migration_engine
    cfg = _config()
    try:
        command.downgrade(cfg, "0042_wo58_distill_lean_foundation")
        base = _function_state(admin_engine)
        for revision, changed in ((NET, 0), (COUNTS, 1)):
            command.upgrade(cfg, revision)
            after = _function_state(admin_engine)
            assert after[1 - changed] == base[1 - changed]
            assert after[changed][:-1] == base[changed][:-1]
            assert after[changed][-1] != base[changed][-1]
            command.downgrade(cfg, "-1")
            assert _function_state(admin_engine) == base
            command.upgrade(cfg, revision)
            assert _function_state(admin_engine) == after
            base = after
    finally:
        command.upgrade(cfg, "head")


def _columns(db, table):
    return set(
        db.scalars(
            text("""
        SELECT attname FROM pg_attribute
        WHERE attrelid=to_regclass(:t) AND attnum>0 AND NOT attisdropped
            AND has_column_privilege('smb_sales',attrelid,attnum,'SELECT')
    """),
            {"t": table},
        )
    )


def test_0044_reversible_and_no_new_sales_columns(migration_engine):
    admin_engine = migration_engine
    cfg = _config()
    try:
        command.downgrade(cfg, COUNTS)
        with admin_engine.connect() as db:
            inv = _columns(db, "std_inventory_snapshots")
            assert "expiry_lots" not in inv
        for revision in ("0044_snapshot_editions", COUNTS, "0044_snapshot_editions"):
            if revision == COUNTS:
                command.downgrade(cfg, revision)
            else:
                command.upgrade(cfg, revision)
            with admin_engine.connect() as db:
                assert db.scalar(text("SELECT version_num FROM alembic_version")) == revision
                assert _columns(db, "std_ar_snapshots") == {
                    "snapshot_id",
                    "snapshot_date",
                    "customer_id",
                    "balance_cents",
                    "synced_at",
                    "tenant_id",
                }
                assert not _columns(db, "std_ap_snapshots")
                assert _columns(db, "std_inventory_snapshots") == inv
                assert (
                    db.scalar(
                        text("""SELECT permissive FROM pg_policies WHERE
                  tablename='std_ar_snapshots' AND policyname='rls_std_ar_snapshots_finance_staff'
                """)
                    )
                    == "RESTRICTIVE"
                )
                if revision == COUNTS:
                    assert db.scalar(text("SELECT to_regclass('snapshot_editions')")) is None
                else:
                    assert not _columns(db, "snapshot_editions")
                    assert db.scalar(
                        text("""SELECT relforcerowsecurity AND relrowsecurity
                        FROM pg_class WHERE oid='snapshot_editions'::regclass""")
                    )
                    for domain in ("ar", "ap", "inventory"):
                        assert (
                            db.scalar(
                                text("""SELECT column_default FROM information_schema.columns
                          WHERE table_schema='public' AND table_name=:table
                            AND column_name='snapshot_scope'"""),
                                {"table": f"std_{domain}_snapshots"},
                            )
                            == "'unknown'::text"
                        )
    finally:
        command.upgrade(cfg, "head")


def test_demo_reseed_after_previous_schema_migration(migration_engine):
    from sqlalchemy.orm import Session

    from shangmao.demo import DEMO_TENANT, seed_demo

    cfg = _config()
    with Session(migration_engine) as s, s.begin():
        seed_demo(s)
    try:
        command.downgrade(cfg, "0039_wo54_audit_remediation")
    finally:
        command.upgrade(cfg, "head")

    def read_back():
        with Session(migration_engine) as s, s.begin():
            seed_demo(s)
            return s.execute(
                text("""
                SELECT domain, snapshot_scope, SUM(member_count)
                FROM snapshot_editions WHERE tenant_id=:t
                GROUP BY domain, snapshot_scope ORDER BY domain
            """),
                {"t": DEMO_TENANT},
            ).all()

    first = read_back()
    assert [(row[0], row[1]) for row in first] == [
        ("ap", "full"),
        ("ar", "full"),
        ("inventory", "full"),
    ]
    assert all(row[2] > 0 for row in first)
    assert read_back() == first


def test_0044_legacy_upgrade_recovers_after_new_full_and_keeps_multisource_isolation(
    migration_engine,
):
    from datetime import date, datetime

    from sqlalchemy.orm import Session

    from shangmao.db.session import rls_session
    from shangmao.finance.working_capital import query_working_capital_report
    from shangmao.ingest.standard_package import StandardPackage
    from shangmao.ingest.tabular_importer import import_package
    from shangmao.reconcile.snapshots import balance_snapshot, customer_ar, overdue_customers

    cfg = _config()
    app_url = migration_engine.url.set(username="smb_app", password="smb_app_local_dev")
    app_eng = create_engine(app_url)
    t = f"t-leg0044-{uuid4().hex[:8]}"
    try:
        command.downgrade(cfg, "0042_wo58_distill_lean_foundation")
        with Session(migration_engine) as s, s.begin():
            bid = s.scalar(
                text(
                    "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name,"
                    " batch_hash) VALUES (:t, '2026-11-28T18:00:00+08:00', 'zhoupu-erp',"
                    " :h) RETURNING batch_id"
                ),
                {"t": t, "h": f"leg-{t}"},
            )
            c1 = s.scalar(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role,"
                    " source_system) VALUES (:t, 'C1', '甲', 'terminal', 'zhoupu-erp')"
                    " RETURNING customer_id"
                ),
                {"t": t},
            )
            c2 = s.scalar(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role,"
                    " source_system) VALUES (:t, 'C2', '乙', 'terminal', 'zhoupu-erp')"
                    " RETURNING customer_id"
                ),
                {"t": t},
            )
            w1 = s.scalar(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '主仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": t},
            )
            p1 = s.scalar(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category,"
                    " unit_cost_cents) VALUES (:t, 'SKU-OLD', '旧品', '饮品', 200)"
                    " RETURNING product_id"
                ),
                {"t": t},
            )
            s.execute(
                text(
                    "INSERT INTO std_ar_snapshots (tenant_id, snapshot_date, customer_id,"
                    " balance_cents, snapshot_scope, overdue_1_30_cents, overdue_31_60_cents,"
                    " overdue_61_plus_cents, overdue_unknown_cents, overdue_source)"
                    " VALUES (:t, '2026-11-28', :c1, 20000, 'full', 0, 0, 0, 0, 'erp_native'),"
                    " (:t, '2026-11-28', :c2, 700000, 'full', 700000, 0, 0, 0, 'erp_native')"
                ),
                {"t": t, "c1": c1, "c2": c2},
            )
            s.execute(
                text(
                    "INSERT INTO std_ap_snapshots (tenant_id, snapshot_date, snapshot_scope,"
                    " supplier_code, supplier_name, balance_cents, batch_id)"
                    " VALUES (:t, '2026-11-28', 'full', 'S1', '甲厂', 20000, :b),"
                    " (:t, '2026-11-28', 'full', 'S2', '乙厂', 700000, :b)"
                ),
                {"t": t, "b": bid},
            )
            s.execute(
                text(
                    "INSERT INTO std_inventory_snapshots (tenant_id, snapshot_date, warehouse_id,"
                    " product_id, on_hand, available, unit_cost_cents)"
                    " VALUES (:t, '2026-11-28', :w, :p, 50, 50, 200)"
                ),
                {"t": t, "w": w1, "p": p1},
            )

        command.upgrade(cfg, "head")

        # 升级后未导新 full 前：旧快照保持 unknown、乙仍逾期锁定
        with rls_session(t, "boss-1", "boss", engine=app_eng, read_only=True) as s:
            assert balance_snapshot(s, t, date(2026, 11, 28), "ar").current is None
            assert balance_snapshot(s, t, date(2026, 11, 28), "ap").current is None
            assert c2 in overdue_customers(s, t, date(2026, 11, 28))

        # 新来源 partial 不得解除旧 unknown 或旧逾期锁
        partial_pkg = StandardPackage(
            tenant_id=t,
            batch_hash=f"zp-partial-{t}",
            data_cutoff_at="2026-11-29T14:00:00+08:00",
            exporter_name="zhoupu-erp",
            source_system="zhoupu-erp",
            tables={
                "customers": [{"external_code": "C1", "name": "甲", "customer_role": "terminal"}],
                "ar_snapshots": [
                    {
                        "snapshot_date": "2026-11-29",
                        "customer_name": "甲",
                        "customer_code": "C1",
                        "balance": "150.00",
                        "snapshot_scope": "partial",
                    }
                ],
            },
        )
        with Session(migration_engine) as s, s.begin():
            import_package(s, partial_pkg)
        with rls_session(t, "boss-1", "boss", engine=app_eng, read_only=True) as s:
            assert balance_snapshot(s, t, date(2026, 11, 29), "ar").current is None
            assert c2 in overdue_customers(s, t, date(2026, 11, 29))

        # 新来源 zhoupu-erp 显式 full（100 元）：恢复全司完整余额、旧 legacy 退场
        full_pkg = StandardPackage(
            tenant_id=t,
            batch_hash=f"zp-full-{t}",
            data_cutoff_at="2026-11-30T14:00:00+08:00",
            exporter_name="zhoupu-erp",
            source_system="zhoupu-erp",
            tables={
                "customers": [{"external_code": "C1", "name": "甲", "customer_role": "terminal"}],
                "products": [
                    {"sku": "SKU-NEW", "name": "新品", "base_category": "饮品", "unit_cost": "2.00"}
                ],
                "ar_snapshots": [
                    {
                        "snapshot_date": "2026-11-30",
                        "customer_name": "甲",
                        "customer_code": "C1",
                        "balance": "100.00",
                        "snapshot_scope": "full",
                    }
                ],
                "ap_snapshots": [
                    {
                        "snapshot_date": "2026-11-30",
                        "supplier_code": "S1",
                        "supplier_name": "甲厂",
                        "balance": "100.00",
                        "snapshot_scope": "full",
                    }
                ],
                "inventory_snapshots": [
                    {
                        "snapshot_date": "2026-11-30",
                        "warehouse_name": "主仓",
                        "sku": "SKU-NEW",
                        "on_hand": "30",
                        "available": "30",
                        "unit_cost": "2.00",
                        "snapshot_scope": "full",
                    }
                ],
            },
        )
        with Session(migration_engine) as s, s.begin():
            import_package(s, full_pkg)

        with rls_session(t, "boss-1", "boss", engine=app_eng, read_only=True) as s:
            # 历史回看与早于截点的回看仍保留旧状态
            assert balance_snapshot(s, t, date(2026, 11, 29), "ar").current is None
            assert (
                balance_snapshot(
                    s,
                    t,
                    date(2026, 11, 30),
                    "ar",
                    known_at=datetime.fromisoformat("2026-11-30T12:00:00+08:00"),
                ).current
                is None
            )
            assert c2 in overdue_customers(s, t, date(2026, 11, 29))
            # 当日及不限截日均正确恢复
            ar_30 = balance_snapshot(s, t, date(2026, 11, 30), "ar")
            ap_30 = balance_snapshot(s, t, date(2026, 11, 30), "ap")
            assert (ar_30.scope, ar_30.current, ar_30.full_value) == ("full", 10000, 10000)
            assert (ap_30.scope, ap_30.current, ap_30.full_value) == ("full", 10000, 10000)
            assert balance_snapshot(s, t, None, "ar").current == 10000
            assert balance_snapshot(s, t, None, "ap").current == 10000
            assert overdue_customers(s, t, date(2026, 11, 30)) == set()
            assert customer_ar(s, t, [c2], date(2026, 11, 30)) is None
            wc = query_working_capital_report(s, t, date(2026, 11, 30), role="boss")
            assert wc["ar_aging"]["ar_net_balance_cents"] == 10000
            assert wc["ar_aging"]["row_count"] == 1
            assert wc["ap_maturity"]["ap_net_balance_cents"] == 10000
            assert wc["ap_maturity"]["row_count"] == 1
            old_inv_retired = s.scalar(
                text(
                    "SELECT retired_on FROM std_inventory_snapshots"
                    " WHERE tenant_id=:t AND product_id=:p"
                ),
                {"t": t, "p": p1},
            )
            assert old_inv_retired == date(2026, 11, 30)

        # 多来源账套隔离：第二来源 lakala 局部快照阻断全司完整，显式 full 后两源并行相加互不淘汰
        lkl_partial = StandardPackage(
            tenant_id=t,
            batch_hash=f"lkl-partial-{t}",
            data_cutoff_at="2026-11-30T15:00:00+08:00",
            exporter_name="lakala-yunzhanggui",
            source_system="lakala-yunzhanggui",
            tables={
                "customers": [{"external_code": "L1", "name": "丙", "customer_role": "terminal"}],
                "ar_snapshots": [
                    {
                        "snapshot_date": "2026-11-30",
                        "customer_name": "丙",
                        "customer_code": "L1",
                        "balance": "200.00",
                        "snapshot_scope": "partial",
                    }
                ],
            },
        )
        with Session(migration_engine) as s, s.begin():
            import_package(s, lkl_partial)
        with rls_session(t, "boss-1", "boss", engine=app_eng, read_only=True) as s:
            ar_mix = balance_snapshot(s, t, date(2026, 11, 30), "ar")
            assert ar_mix.current is None
            assert ar_mix.scope == "partial"

        lkl_full = StandardPackage(
            tenant_id=t,
            batch_hash=f"lkl-full-{t}",
            data_cutoff_at="2026-11-30T16:00:00+08:00",
            exporter_name="lakala-yunzhanggui",
            source_system="lakala-yunzhanggui",
            tables={
                "customers": [{"external_code": "L1", "name": "丙", "customer_role": "terminal"}],
                "ar_snapshots": [
                    {
                        "snapshot_date": "2026-11-30",
                        "customer_name": "丙",
                        "customer_code": "L1",
                        "balance": "50.00",
                        "snapshot_scope": "full",
                    }
                ],
            },
        )
        with Session(migration_engine) as s, s.begin():
            import_package(s, lkl_full)
        with rls_session(t, "boss-1", "boss", engine=app_eng, read_only=True) as s:
            ar_both = balance_snapshot(s, t, date(2026, 11, 30), "ar")
            assert (ar_both.scope, ar_both.current, ar_both.full_value) == ("full", 15000, 15000)
            assert customer_ar(s, t, [c1], date(2026, 11, 30))["bal"] == 10000
    finally:
        app_eng.dispose()
        command.upgrade(cfg, "head")


def test_0045_reversible_and_cost_state_hidden_from_sales(migration_engine):
    """WO-71 0045 可逆，且 std_sales_order_lines.cost_state 绝不授权给 smb_sales。"""
    admin_engine = migration_engine
    cfg = _config()
    try:
        command.downgrade(cfg, "0044_snapshot_editions")
        with admin_engine.connect() as db:
            assert (
                db.scalar(text("SELECT version_num FROM alembic_version"))
                == "0044_snapshot_editions"
            )
            assert "cost_state" not in _columns(db, "std_sales_order_lines")
            assert db.scalar(text("SELECT to_regclass('v_link_fulfillment')")) is not None
        command.upgrade(cfg, "0045_wo71_qty_precision_and_cost_state")
        with admin_engine.connect() as db:
            assert (
                db.scalar(text("SELECT version_num FROM alembic_version"))
                == "0045_wo71_qty_precision_and_cost_state"
            )
            # cost_state 是成本状态字段，绝不授予 smb_sales SELECT
            assert "cost_state" not in _columns(db, "std_sales_order_lines")
            assert (
                tuple(
                    db.execute(
                        text(
                            "SELECT numeric_precision, numeric_scale"
                            " FROM information_schema.columns"
                            " WHERE table_schema='public' AND table_name='std_return_lines'"
                            "   AND column_name='trade_qty'"
                        )
                    ).one()
                )
                == (18, 6)
            )
            assert db.scalar(text("SELECT to_regclass('v_link_fulfillment')")) is not None
    finally:
        command.upgrade(cfg, "head")


def test_0046_reversible_and_rollup_sales_isolation(migration_engine):
    """WO-72 0046 可逆；std_return_lines.erp_cost_amount_cents 与日汇总成本列绝不授权 smb_sales。"""
    admin_engine = migration_engine
    cfg = _config()
    try:
        command.downgrade(cfg, "0045_wo71_qty_precision_and_cost_state")
        with admin_engine.connect() as db:
            assert (
                db.scalar(text("SELECT version_num FROM alembic_version"))
                == "0045_wo71_qty_precision_and_cost_state"
            )
            assert db.scalar(text("SELECT to_regclass('rpt_daily_product_sales')")) is None
            assert db.scalar(text("SELECT to_regclass('rpt_daily_store_sales')")) is None
            assert db.scalar(text("SELECT to_regclass('rpt_rollup_dirty_marks')")) is None
            assert db.scalar(text("SELECT to_regclass('rpt_rollup_state')")) is None
        command.upgrade(cfg, "0046_wo72_wave3_return_cost_and_daily_rollup")
        with admin_engine.connect() as db:
            assert (
                db.scalar(text("SELECT version_num FROM alembic_version"))
                == "0046_wo72_wave3_return_cost_and_daily_rollup"
            )
            assert "erp_cost_amount_cents" not in _columns(db, "std_return_lines")
            # 商品日汇总表跨全司聚合，严禁向 smb_sales 授予任何列权限
            assert _columns(db, "rpt_daily_product_sales") == set()
            sales_rollup_cols = _columns(db, "rpt_daily_store_sales")
            assert {
                "tenant_id",
                "business_date",
                "customer_id",
                "route_name_key",
                "gross_sales_dec",
                "return_amount_dec",
                "net_sales_dec",
                "sale_order_count",
            }.issubset(sales_rollup_cols)
            for forbidden in (
                "gp1_dec",
                "covered_sales_dec",
                "confirmed_cost_dec",
                "missing_cost_rev_dec",
                "covered_cost_rows",
                "missing_cost_rows",
            ):
                assert forbidden not in sales_rollup_cols
            for tbl in (
                "rpt_daily_store_sales",
                "rpt_daily_product_sales",
                "rpt_rollup_dirty_marks",
                "rpt_rollup_state",
            ):
                assert db.scalar(
                    text(
                        "SELECT relforcerowsecurity AND relrowsecurity"
                        " FROM pg_class WHERE oid = to_regclass(:t)"
                    ),
                    {"t": tbl},
                )
            # 确认 0046 头部 std_sales_orders 仍保留 UNIQUE (tenant_id, doc_no) 约束（关闭 P1-8）
            uniq_defs = db.scalars(
                text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
                    " WHERE conrelid = 'public.std_sales_orders'::regclass AND contype = 'u'"
                )
            ).all()
            assert any("UNIQUE (tenant_id, doc_no)" in str(u) for u in uniq_defs)
    finally:
        command.upgrade(cfg, "head")
