"""V2.0 全链路实战验收发现缺陷的端到端回归测试（全合成数据，严格 RLS）。

覆盖 6 项在 61.6 万行脱敏多单位压测与四角色浏览器验收中定位并修复的真实缺陷：
1. 毛利三因子瀑布多单位（trade_qty != base_qty）按 base_qty × unit_cost_cents 核算且赠品不计收入；
2. 资金安全带 sf_06 检出多单位行级成本倒挂（不再错比箱价 vs 瓶成本漏报）；
3. 业务员（sales / smb_sales）对本人名下 B 级行动执行 net_sales_cents 核验结案零 500 崩溃；
4. 主数据体检 md_04 大量同名 SKU 时截断展示不撑爆前端表格；
5. 临期清库对 ops / scm 强制锁定 recovery_estimation_locked=True 消除状态侧信道；
6. /v2 工作台前端对 Config Lint 单数 disclosure、沙盘横幅去重、残次仓明细与倒挂/返利披露的渲染契约。
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import text

from shangmao.actions.loop import (
    create_action_from_signal,
    upsert_signal_event,
    verify_and_close_action,
)
from shangmao.inventory.expiry_clearance_estimator import (
    ClearanceDiscountAssumptions,
    evaluate_expiry_clearance,
)
from shangmao.reconcile.master_dirty_checks import scan_master_dirty_snapshot
from shangmao.reconcile.safety_floor import evaluate_safety_floor
from shangmao.semantic.gross_margin_waterfall import compute_gross_margin_waterfall_db
from shangmao.v2_runtime import sanitize_safety_floor_for_role


def _seed_batch(s: Any, tenant: str, tag: str) -> int:
    return int(
        s.execute(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash) "
                "VALUES (:t, '2026-11-30T00:00:00Z', 'reg-test', :h) RETURNING batch_id"
            ),
            {"t": tenant, "h": f"reg-{tenant}-{tag}"},
        ).scalar_one()
    )


def _seed_customer(s: Any, tenant: str, name: str, term: int = 30) -> int:
    return int(
        s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role, payment_term_days) "
                "VALUES (:t, :n, 'terminal', :term) RETURNING customer_id"
            ),
            {"t": tenant, "n": name, "term": term},
        ).scalar_one()
    )


def _seed_product(
    s: Any,
    tenant: str,
    sku: str,
    name: str,
    *,
    cost: int | None,
    cat: str = "饮料",
    tags: list[str] | None = None,
) -> int:
    return int(
        s.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category, channel_scope, "
                " attr_tags, unit_cost_cents) "
                "VALUES (:t, :sku, :n, :cat, 'ALL', :tags, :c) RETURNING product_id"
            ),
            {
                "t": tenant,
                "sku": sku,
                "n": name,
                "cat": cat,
                "tags": tags or [],
                "c": cost,
            },
        ).scalar_one()
    )


def _seed_order(s: Any, tenant: str, bid: int, cid: int, doc_no: str, bdate: str) -> int:
    return int(
        s.execute(
            text(
                "INSERT INTO std_sales_orders "
                "(tenant_id, doc_no, business_date, posted_at, billing_customer_id, "
                " delivery_store_id, batch_id, order_status) "
                "VALUES (:t, :dn, :bd, :pa, :c, :c, :b, 'confirmed') RETURNING order_id"
            ),
            {
                "t": tenant,
                "dn": doc_no,
                "bd": bdate,
                "pa": f"{bdate}T10:00:00Z",
                "c": cid,
                "b": bid,
            },
        ).scalar_one()
    )


def test_waterfall_multi_unit_base_qty_cost_and_gift_exclusion(seed: Any, as_role: Any) -> None:
    """箱销/瓶计成本多单位：毛利按 base_qty × unit_cost_cents 核算，赠品不计收入但计成本。"""
    t = seed.tenant_id
    with seed.session() as s:
        bid = _seed_batch(s, t, "wf-multi")
        cid = _seed_customer(s, t, "多单位门店甲")
        pid = _seed_product(s, t, "SKU-BOX-12", "12瓶箱装饮品", cost=900, tags=["brand:示例品牌"])
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage "
                "(tenant_id, batch_id, domain, business_date, status, reason) "
                "SELECT :t, :b, d.dom, gs::date, 'complete', 'reg' "
                "FROM generate_series('2026-09-01'::date, '2026-10-31'::date, "
                "     interval '1 day') AS gs "
                "CROSS JOIN (VALUES ('returns'), ('cost'), ('sales_lines')) AS d(dom)"
            ),
            {"t": t, "b": bid},
        )
        # 基期 2026-09：10箱(120瓶) @ 12000分/箱 -> 收入 120000；成本 120×900=108000；毛利 12000
        o1 = _seed_order(s, t, bid, cid, "SO-MU-09", "2026-09-10")
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines "
                "(tenant_id, order_id, product_id, trade_unit, trade_qty, "
                " trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift) "
                "VALUES (:t, :o, :p, '箱', 10, 12000, '瓶', 120, 900, FALSE)"
            ),
            {"t": t, "o": o1, "p": pid},
        )
        # 当期 2026-10：10箱正常卖 + 1箱赠品（即使标价 12000 也不计收入，成本 12×900=10800）
        # -> 当期净收入 120000，总成本 118800，当期毛利 1200
        o2 = _seed_order(s, t, bid, cid, "SO-MU-10", "2026-10-10")
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines "
                "(tenant_id, order_id, product_id, trade_unit, trade_qty, "
                " trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift) "
                "VALUES (:t, :o, :p, '箱', 10, 12000, '瓶', 120, 900, FALSE),"
                "       (:t, :o, :p, '箱', 1, 12000, '瓶', 12, 900, TRUE)"
            ),
            {"t": t, "o": o2, "p": pid},
        )
        s.commit()

    with as_role(t, "fin-reg", "finance") as s:
        rep = compute_gross_margin_waterfall_db(
            s, t, baseline_period="2026-09", current_period="2026-10"
        )
    assert rep.computable is True
    assert rep.baseline_sales_cents == 120_000
    assert rep.baseline_gross_margin_cents == 12_000
    assert rep.current_sales_cents == 120_000
    assert rep.current_gross_margin_cents == 1_200
    assert rep.delta_gross_margin_cents == -10_800
    assert (
        (rep.scale_effect_cents or 0)
        + (rep.mix_effect_cents or 0)
        + (rep.margin_rate_effect_cents or 0)
        == rep.delta_gross_margin_cents
    )


def test_safety_floor_sf06_detects_multi_unit_cost_inversion(seed: Any, as_role: Any) -> None:
    """sf_06 必须按整行收入 < base_qty × unit_cost_cents 检出多单位倒挂，且 ops 仍零成本泄露。"""
    t = seed.tenant_id
    with seed.session() as s:
        bid = _seed_batch(s, t, "sf06-multi")
        cid = _seed_customer(s, t, "倒挂门店乙")
        pid = _seed_product(s, t, "SKU-MU-INV", "多单位倒挂品", cost=200)
        oid = _seed_order(s, t, bid, cid, "SO-INV-MU", "2026-10-12")
        # 2箱 @ 1000分/箱 = 行收入 2000分；每箱6瓶 -> 12瓶 @ 200分/瓶 = 行成本 2400分 -> 亏损 400分
        # 注意：单箱价 1000 > 单瓶成本 200，旧实现会漏报
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines "
                "(tenant_id, order_id, product_id, trade_unit, trade_qty, "
                " trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift) "
                "VALUES (:t, :o, :p, '箱', 2, 1000, '瓶', 12, 200, FALSE)"
            ),
            {"t": t, "o": oid, "p": pid},
        )
        s.commit()

    with as_role(t, "fin-reg", "finance") as s:
        raw = evaluate_safety_floor(s, t, as_of_date=date(2026, 10, 31))
    sf06_inv = [
        a
        for a in raw.alerts
        if a.invariant_id == "sf_06_verified_cost_inversion_and_near_expiry" and "倒挂" in a.detail
    ]
    assert len(sf06_inv) == 1
    assert sf06_inv[0].amount_cents == 400
    assert "SO-INV-MU" in sf06_inv[0].evidence_docs

    ops_san = sanitize_safety_floor_for_role(raw, "ops")
    ops_sf06 = [
        a
        for a in ops_san.alerts
        if a.invariant_id == "sf_06_verified_cost_inversion_and_near_expiry"
    ]
    assert len(ops_sf06) == 1
    assert ops_sf06[0].amount_cents is None
    assert "2400" not in ops_sf06[0].detail
    assert "400" not in ops_sf06[0].detail


def test_sales_role_grade_b_net_sales_verify_close_no_privilege_error(
    seed: Any, as_role: Any
) -> None:
    """业务员（smb_sales）执行 B 级行动 net_sales_cents 核验结案不得报 InsufficientPrivilege。"""
    t = seed.tenant_id
    with seed.session() as s:
        today: date = s.scalar(text("SELECT CURRENT_DATE"))
        assert today is not None
        base_day = (today - timedelta(days=18)).isoformat()
        obs_day = (today - timedelta(days=3)).isoformat()
        bid = _seed_batch(s, t, "sales-b")
        cid = _seed_customer(s, t, "业务员片区门店")
        pid = _seed_product(s, t, "SKU-SB-1", "常销品", cost=500)
        s.execute(
            text(
                'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                "exporter_name, batch_hash) SELECT CAST(:t AS text), now(), 'test-fixture', "
                "'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS (SELECT 1 FROM "
                'sync_batches WHERE tenant_id = CAST(:t AS text)) ON CONFLICT (tenant_id, '
                'batch_hash) DO NOTHING RETURNING batch_id), _b AS (SELECT batch_id FROM _ins '
                'UNION ALL SELECT batch_id FROM sync_batches WHERE tenant_id = CAST(:t AS '
                'text)) INSERT INTO std_assignments (tenant_id, customer_id, rep_user_id, '
                "valid_from, assignment_source, import_batch_id) VALUES (:t, :c, 'rep-b-reg', "
                "'2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1))"
            ),
            {"t": t, "c": cid},
        )
        for doc_no, bdate, qty in (("SO-SB-BASE", base_day, 3), ("SO-SB-OBS", obs_day, 4)):
            oid = _seed_order(s, t, bid, cid, doc_no, bdate)
            s.execute(
                text(
                    "INSERT INTO std_sales_order_lines "
                    "(tenant_id, order_id, product_id, trade_unit, trade_qty, "
                    " trade_unit_price_cents, base_unit, base_qty, unit_cost_cents, is_free_gift) "
                    "VALUES (:t, :o, :p, '箱', :q, 1000, '箱', :q, 500, FALSE)"
                ),
                {"t": t, "o": oid, "p": pid, "q": qty},
            )
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status) "
                "SELECT :t, :b, 'returns', d::date, 'complete' "
                "FROM generate_series(:d1, :d2, INTERVAL '1 day') AS d"
            ),
            {"t": t, "b": bid, "d1": today - timedelta(days=30), "d2": today},
        )
        s.commit()

    with as_role(t, "boss-reg", "boss") as s:
        sig = upsert_signal_event(
            s,
            t,
            dedup_key="reg:sales:grade_b",
            signal_code="S5",
            entity_type="customer",
            entity_id=str(cid),
            severity="high",
            title="片区门店停购回访",
            detail="待回访核验",
            billing_customer_id=cid,
            rep_user_id="rep-b-reg",
        )
        act = create_action_from_signal(
            s,
            t,
            signal_id=sig.signal_id,
            card_id="SC-05",
            selected_option="opt_rep_visit",
            owner_user_id="rep-b-reg",
            due_date=today + timedelta(days=7),
            as_of_date=today,
            unlocked_capability_bits=("net_sales_ready", "customer_assignment_ready"),
            billing_customer_id=cid,
        )
    seed.backdate_action(
        act.action_id,
        f"{(today - timedelta(days=13)).isoformat()}T00:00:00+08:00",
    )

    with as_role(t, "rep-b-reg", "sales") as s:
        closed = verify_and_close_action(
            s,
            t,
            action_id=act.action_id,
            closed_by="rep-b-reg",
            evidence={"metric_key": "net_sales_cents", "observation_window_days": 14},
            as_of_date=today,
        )
    assert closed.action.status == "verified_closed"
    assert closed.action.verification_evidence["metric_key"] == "net_sales_cents"
    assert closed.action.verification_evidence["observed_value"] == 4000.0


def test_md04_truncates_large_sku_family_preview() -> None:
    """md_04 同名多规格超过 10 个 SKU 时必须截断展示，防止撑爆前端表格。"""
    products = [
        {"product_id": i, "sku": f"SKU-{i:04d}", "name": f"经典可乐 {i * 10}ml"}
        for i in range(1, 26)
    ]
    report = scan_master_dirty_snapshot({"products": products}, as_of_date=date(2026, 11, 30))
    md04 = [f for f in report.findings if f.check_id == "md_04_spec_family_unmerged"]
    assert len(md04) == 1
    assert "等共 25 个 SKU" in md04[0].detail
    assert len(md04[0].detail) < 300


def test_expiry_ops_scm_lock_recovery_flag_no_side_channel(seed: Any, as_role: Any) -> None:
    """即使财务已签认折扣假设且批次有正成本，ops/scm 也必须保持 recovery_estimation_locked=True。"""
    t = seed.tenant_id
    with seed.session() as s:
        wh = int(
            s.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable) "
                    "VALUES (:t, '主仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": t},
            ).scalar_one()
        )
        pid = _seed_product(s, t, "SKU-EXP-SC", "临期测试品", cost=1000)
        s.execute(
            text(
                "INSERT INTO std_inventory_snapshots "
                "(tenant_id, snapshot_date, warehouse_id, product_id, "
                " on_hand, allocated, available, expiry_date) "
                "VALUES (:t, '2026-11-20', :w, :p, 10, 0, 10, '2026-12-10')"
            ),
            {"t": t, "w": wh, "p": pid},
        )
        s.commit()

    assump = ClearanceDiscountAssumptions(
        signoff_owner="finance",
        evidence_ref="FIN-REG-01",
        tier_recovery_rates={"tier_30d": Decimal("0.60")},
    )
    for role in ("ops", "scm"):
        with as_role(t, f"{role}-reg", role) as s:
            rep = evaluate_expiry_clearance(
                s, t, as_of_date=date(2026, 11, 30), discount_assumptions=assump
            )
        assert len(rep.sellable_near_expiry) == 1
        b = rep.sellable_near_expiry[0]
        assert b.recovery_estimation_locked is True
        assert b.unit_cost_cents is None
        assert b.book_cost_cents is None
        assert b.estimated_recovery_cents is None


def test_v2_index_html_rendering_regression_guards() -> None:
    """静态检查 /v2 前端已修复 disclosure 兼容、沙盘横幅去重、残次仓明细与倒挂/返利披露。"""
    v2_dir = Path(__file__).resolve().parents[2] / "src" / "shangmao" / "api" / "static" / "v2"
    bundle = (
        (v2_dir / "index.html").read_text(encoding="utf-8")
        + "\n"
        + (v2_dir / "v2_app.js").read_text(encoding="utf-8")
    )
    assert "r.disclosure ? [r.disclosure] : []" in bundle
    assert "rawSummary.startsWith(banner)" in bundle
    assert "残次仓物理隔离批次" in bundle
    assert "三本账明细与剔除披露" in bundle
    assert "售价/行收入(元)" in bundle
