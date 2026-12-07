"""Phase 2 PostgreSQL 16 契约测试：预警雷达批量例外裁决与全仓过期死货探测。

覆盖：
1. `batch_active_process_exceptions()` 单 SQL 批量裁决：
   - 精确匹配 `(process_code, scope_type, scope_value)` 与公司级通配 `('company', '*')`；
   - 已过期/已撤销例外不命中；
   - 在低权限 `smb_sales` RLS 角色下经 `SECURITY DEFINER` 函数安全执行且零越权报错；
2. `_detect_expired_dead_stock()` 全 ERP 标准库存快照扩展：
   - 能识别非拉卡拉（舟谱/中科/珠航/易分销等）写入 `std_inventory_snapshots` 的已过期在库批次；
   - 若后续最新快照已清零或换新批（未过期），严禁误报幽灵死货；
   - 不可售残次仓（`is_sellable=FALSE`）不重复归入可售仓死货；
   - `ops` 角色（`can_scm_cost=False`）严禁泄露进价成本（`impact_cents` 为 `None`）。
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from shangmao.api.alert_radar import _detect_expired_dead_stock
from shangmao.auth.viewer import ViewerContext
from shangmao.ontology.threshold_resolver import batch_active_process_exceptions
from tests.conftest import RoleSession, Seed

pytestmark = pytest.mark.contract


def test_batch_active_process_exceptions_exact_wildcard_and_sales_rls(
    seed: Seed, as_role: RoleSession
) -> None:
    """批量例外裁决同时支持精确主体、公司级通配、失效过滤，并在 smb_sales 下安全执行。"""
    t = seed.tenant_id
    ev_id = f"ev-p2-{uuid.uuid4().hex[:10]}"
    now = datetime.now(timezone.utc)

    today = date.today()
    valid_from = (today - timedelta(days=5)).isoformat()
    review_by = (today + timedelta(days=30)).isoformat()
    old_from = (today - timedelta(days=60)).isoformat()
    old_to = (today - timedelta(days=10)).isoformat()

    with seed.session() as s:
        # 创建两家客户，仅将 CUST-VIP-1 归属给 u-sales，验证 sales 反跨片区枚举安全
        c_vip = s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role)"
                " VALUES (:t, 'VIP自有大店', 'terminal') RETURNING customer_id"
            ),
            {"t": t},
        ).scalar_one()
        c_other = s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role)"
                " VALUES (:t, '他人片区大店', 'terminal') RETURNING customer_id"
            ),
            {"t": t},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO ont_events"
                " (tenant_id, event_id, seq, event_type, occurred_at,"
                "  prev_hash, event_hash, payload, actor)"
                " VALUES (:t, :eid, 1, 'DEFINE_PROCESS_EXCEPTION', :now,"
                "  :zh, :eh, '{}'::jsonb, 'boss')"
            ),
            {"t": t, "eid": ev_id, "now": now, "zh": "0" * 64, "eh": "1" * 64},
        )
        s.execute(
            text(
                "INSERT INTO std_assignments"
                " (tenant_id, customer_id, rep_user_id, valid_from,"
                "  assignment_source, grant_event_id)"
                " VALUES (:t, :cid, 'u-sales', :vf, 'admin_grant', :eid)"
            ),
            {"t": t, "cid": c_vip, "vf": valid_from, "eid": ev_id},
        )
        # 1) 精确客户级有效例外（属于 u-sales 与他人片区各一条）
        for cid in (c_vip, c_other):
            s.execute(
                text(
                    "INSERT INTO ont_process_exceptions"
                    " (exception_id, tenant_id, process_code, scope_type, scope_value, reason,"
                    "  valid_from, review_by_date, status, source_event_id, updated_at)"
                    " VALUES (:xid, :t, 'alert_radar:core_customer_drop', 'customer', :sv,"
                    "  '季节性歇业免预警', :vf, :rb, 'active', :eid, :now)"
                ),
                {
                    "xid": f"exc-{uuid.uuid4().hex[:8]}",
                    "t": t,
                    "sv": str(cid),
                    "vf": valid_from,
                    "rb": review_by,
                    "eid": ev_id,
                    "now": now,
                },
            )
        # 2) 公司级通配有效例外
        s.execute(
            text(
                "INSERT INTO ont_process_exceptions"
                " (exception_id, tenant_id, process_code, scope_type, scope_value, reason,"
                "  valid_from, review_by_date, status, source_event_id, updated_at)"
                " VALUES (:xid, :t, 'alert_radar:near_expiry_unsellable', 'company', '*',"
                "  '全公司临期统一清仓期', :vf, :rb, 'active', :eid, :now)"
            ),
            {
                "xid": f"exc2-{uuid.uuid4().hex[:8]}",
                "t": t,
                "vf": valid_from,
                "rb": review_by,
                "eid": ev_id,
                "now": now,
            },
        )
        # 3) 已过期例外（不应命中）
        s.execute(
            text(
                "INSERT INTO ont_process_exceptions"
                " (exception_id, tenant_id, process_code, scope_type, scope_value, reason,"
                "  valid_from, review_by_date, status, source_event_id, updated_at)"
                " VALUES (:xid, :t, 'alert_radar:core_customer_drop', 'customer', 'CUST-OLD-2',"
                "  '已过期免预警', :of, :ot, 'active', :eid, :now)"
            ),
            {
                "xid": f"exc3-{uuid.uuid4().hex[:8]}",
                "t": t,
                "of": old_from,
                "ot": old_to,
                "eid": ev_id,
                "now": now,
            },
        )
        s.commit()

    targets = [
        ("alert_radar:core_customer_drop", "customer", str(c_vip)),
        ("alert_radar:core_customer_drop", "customer", str(c_other)),
        ("alert_radar:core_customer_drop", "customer", "CUST-OLD-2"),
        ("alert_radar:core_customer_drop", "customer", "CUST-NORMAL-3"),
        ("alert_radar:near_expiry_unsellable", "sku", "SKU-ANY-99"),
    ]

    # boss：全部在效精确客户 + 公司级通配均命中；过期与未配置不命中
    with as_role(t, "u-boss", "boss") as sess:
        ex_boss = batch_active_process_exceptions(sess, t, targets=targets, as_of_date=today)
        assert ("alert_radar:core_customer_drop", "customer", str(c_vip)) in ex_boss
        assert ("alert_radar:core_customer_drop", "customer", str(c_other)) in ex_boss
        assert ("alert_radar:near_expiry_unsellable", "sku", "SKU-ANY-99") in ex_boss
        assert ("alert_radar:core_customer_drop", "customer", "CUST-OLD-2") not in ex_boss
        assert ("alert_radar:core_customer_drop", "customer", "CUST-NORMAL-3") not in ex_boss

    # sales：经 SECURITY DEFINER 严格保片区反枚举——仅本人归属客户 + 公司通配命中，他人客户返回 False
    with as_role(t, "u-sales", "sales") as sess:
        ex_sales = batch_active_process_exceptions(sess, t, targets=targets, as_of_date=today)
        assert ("alert_radar:core_customer_drop", "customer", str(c_vip)) in ex_sales
        assert ("alert_radar:core_customer_drop", "customer", str(c_other)) not in ex_sales
        assert ("alert_radar:near_expiry_unsellable", "sku", "SKU-ANY-99") in ex_sales
        assert ("alert_radar:core_customer_drop", "customer", "CUST-OLD-2") not in ex_sales


def test_detect_expired_dead_stock_covers_std_snapshots_no_ghost_and_no_cost_leak(
    seed: Seed, as_role: RoleSession
) -> None:
    """标准库存快照过期死货探测：覆盖非拉卡拉仓、剔除已清零旧快照、且对 ops 零成本泄露。"""
    t = seed.tenant_id
    with seed.session() as s:
        wh_main = s.execute(
            text(
                "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                " VALUES (:t, '舟谱主仓', 'main', TRUE) RETURNING warehouse_id"
            ),
            {"t": t},
        ).scalar_one()
        wh_dmg = s.execute(
            text(
                "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                " VALUES (:t, '残次报损仓', 'damaged', FALSE) RETURNING warehouse_id"
            ),
            {"t": t},
        ).scalar_one()
        p_exp = s.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category, unit_cost_cents)"
                " VALUES (:t, 'ZP-EXP-01', '已过期饮料', '饮料', 4500) RETURNING product_id"
            ),
            {"t": t},
        ).scalar_one()
        p_cleared = s.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category, unit_cost_cents)"
                " VALUES (:t, 'ZP-CLR-02', '已清空旧批饮料', '饮料', 3000) RETURNING product_id"
            ),
            {"t": t},
        ).scalar_one()

        # 1) 舟谱主仓仍存在已过期批次（2026-09-10 到期，as_of=2026-09-25）
        s.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id,"
                "  on_hand, allocated, available, expiry_date)"
                " VALUES (:t, '2026-09-24', :w, :p, 12, 0, 12, '2026-09-10')"
            ),
            {"t": t, "w": wh_main, "p": p_exp},
        )
        # 2) p_cleared 早期快照已过期，但最新快照 2026-09-24 已清零 -> 严禁误报幽灵死货
        s.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id,"
                "  on_hand, allocated, available, expiry_date)"
                " VALUES (:t, '2026-09-05', :w, :p, 20, 0, 20, '2026-09-01'),"
                "        (:t, '2026-09-24', :w, :p, 0, 0, 0, NULL)"
            ),
            {"t": t, "w": wh_main, "p": p_cleared},
        )
        # 3) 残次仓（is_sellable=FALSE）的过期库存不重复进入可售仓死货告警
        s.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id,"
                "  on_hand, allocated, available, expiry_date)"
                " VALUES (:t, '2026-09-24', :w, :p, 5, 0, 0, '2026-08-01')"
            ),
            {"t": t, "w": wh_dmg, "p": p_exp},
        )
        s.commit()

    as_of = date(2026, 9, 25)

    # boss（可见成本）：命中「舟谱主仓」1 批 12 件，货值 12 * 4500 = 54000 分，不误报已清空或残次仓
    boss_viewer = ViewerContext(tenant_id=t, user_id="u-boss", role="boss", is_demo=False)
    with as_role(t, "u-boss", "boss") as sess:
        alerts_boss = _detect_expired_dead_stock(
            sess, boss_viewer, can_scm_cost=True, as_of=as_of
        )
    assert len(alerts_boss) == 1
    assert alerts_boss[0]["route_name"] == "舟谱主仓"
    assert alerts_boss[0]["impact_cents"] == 54000
    assert "1 批过期死货" in alerts_boss[0]["title"]
    assert "合计 12 件" in alerts_boss[0]["derivation_note"]

    # ops（不可见进价成本）：同样命中「舟谱主仓」，但严禁泄露成本金额
    ops_viewer = ViewerContext(tenant_id=t, user_id="u-ops", role="ops", is_demo=False)
    with as_role(t, "u-ops", "ops") as sess:
        alerts_ops = _detect_expired_dead_stock(
            sess, ops_viewer, can_scm_cost=False, as_of=as_of
        )
    assert len(alerts_ops) == 1
    assert alerts_ops[0]["route_name"] == "舟谱主仓"
    assert alerts_ops[0]["impact_cents"] is None

    # 同仓若已有拉卡拉过期批次，同仓另一 SKU 在 std_inventory_snapshots
    # 新过期时仍应合并告警（按 (仓, SKU) 细粒度去重）
    with seed.session() as s:
        bid = s.execute(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, now(), 'lakala-yunzhanggui', :bh) RETURNING batch_id"
            ),
            {"t": t, "bh": f"bh-{uuid.uuid4().hex[:10]}"},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO raw_documents"
                " (tenant_id, batch_id, doc_type, payload)"
                " VALUES (:t, :bid, 'lakala_expired_inventory_lot', CAST(:pl AS jsonb))"
            ),
            {
                "t": t,
                "bid": bid,
                "pl": (
                    '{"warehouse_name": "舟谱主仓", "sku": "LKL-OLD-99",'
                    ' "expired_qty": "3", "expired_value_yuan": "100.00"}'
                ),
            },
        )
        s.commit()

    with as_role(t, "u-boss", "boss") as sess:
        alerts_merged = _detect_expired_dead_stock(
            sess, boss_viewer, can_scm_cost=True, as_of=as_of
        )
    assert len(alerts_merged) == 1
    assert alerts_merged[0]["route_name"] == "舟谱主仓"
    # 10000 分（拉卡拉 LKL-OLD-99）+ 54000 分（标准快照 ZP-EXP-01）= 64000 分，2 批 15 件
    assert alerts_merged[0]["impact_cents"] == 64000
    assert "2 批过期死货" in alerts_merged[0]["title"]
    assert "合计 15 件" in alerts_merged[0]["derivation_note"]
