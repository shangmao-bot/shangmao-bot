"""V2-WO-02 行动闭环契约测试（含 Claude Opus 全部 P0/P1 红队回归 PoC 锁死）。"""

from __future__ import annotations

import copy
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import yaml
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError

from shangmao.actions import (
    DEFAULT_CARDS_PATH,
    CardValidationError,
    create_action_from_signal,
    get_role_home_today_todos,
    load_strategy_cards,
    suppress_signal_event,
    transition_action_status,
    upsert_signal_event,
    validate_strategy_card_data,
    verify_and_close_action,
)

AS_OF = date(2026, 11, 20)


def _db_today_sh(session) -> date:
    """读取 PostgreSQL 服务端 Asia/Shanghai 当日，与 0038/0039 核验触发器同源零时钟漂移。"""
    val = session.scalar(text("SELECT (now() AT TIME ZONE 'Asia/Shanghai')::date"))
    assert isinstance(val, date)
    return val


def _seed_batch(
    session,
    tenant_id: str,
    suffix: str = "1",
    *,
    cutoff_date: date | None = None,
) -> int:
    eff_cutoff = f"{(cutoff_date or AS_OF).isoformat()}T00:00:00Z"
    bid = session.execute(
        text(
            "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
            " VALUES (:t, CAST(:cutoff AS timestamptz), 'test_exp', :h) RETURNING batch_id"
        ),
        {"t": tenant_id, "cutoff": eff_cutoff, "h": f"hash-{tenant_id}-{suffix}"},
    ).scalar()
    assert bid is not None
    return int(bid)


def _seed_customer_and_assignment(
    session, tenant_id: str, *, name: str, rep_user_id: str
) -> int:
    cid = session.execute(
        text(
            "INSERT INTO std_customers (tenant_id, name, customer_role, payment_term_days)"
            " VALUES (:t, :n, 'terminal', 15) RETURNING customer_id"
        ),
        {"t": tenant_id, "n": name},
    ).scalar()
    assert cid is not None
    session.execute(
        text(
            'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, '
            "batch_hash) SELECT CAST(:t AS text), now(), 'test-fixture', 'test-assign-' || "
            'CAST(:t AS text) WHERE NOT EXISTS (SELECT 1 FROM sync_batches WHERE tenant_id = '
            'CAST(:t AS text)) ON CONFLICT (tenant_id, batch_hash) DO NOTHING RETURNING '
            'batch_id), _b AS (SELECT batch_id FROM _ins UNION ALL SELECT batch_id FROM '
            'sync_batches WHERE tenant_id = CAST(:t AS text)) INSERT INTO std_assignments '
            '(tenant_id, customer_id, rep_user_id, valid_from, assignment_source, '
            "import_batch_id) VALUES (:t, :cid, :rep, '2026-01-01', 'erp_master', (SELECT "
            'batch_id FROM _b LIMIT 1))'
        ),
        {"t": tenant_id, "cid": int(cid), "rep": rep_user_id},
    )
    return int(cid)


def _seed_payment(
    session,
    tenant_id: str,
    batch_id: int,
    customer_id: int,
    doc_no: str,
    *,
    biz_date: date | None = None,
) -> None:
    eff_dt = (biz_date or AS_OF - timedelta(days=1)).isoformat()
    session.execute(
        text(
            "INSERT INTO std_payments"
            " (tenant_id, doc_no, business_date, posted_at, customer_id, amount_cents, batch_id)"
            " VALUES (:t, :d, CAST(:dt AS date), CAST(:ts AS timestamptz), :cid, 500000, :b)"
        ),
        {
            "t": tenant_id,
            "d": doc_no,
            "dt": eff_dt,
            "ts": f"{eff_dt}T10:00:00Z",
            "cid": customer_id,
            "b": batch_id,
        },
    )


def _seed_order(
    session,
    tenant_id: str,
    batch_id: int,
    customer_id: int,
    doc_no: str,
    biz_date: str,
    *,
    product_id: int | None = None,
) -> int:
    oid = session.execute(
        text(
            "INSERT INTO std_sales_orders"
            " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
            "  delivery_store_id, is_reversal, batch_id)"
            " VALUES (:t, :d, :dt, CAST(:ts AS timestamptz), :cid, :cid, FALSE, :b)"
            " RETURNING order_id"
        ),
        {
            "t": tenant_id,
            "d": doc_no,
            "dt": biz_date,
            "ts": f"{biz_date}T10:00:00Z",
            "cid": customer_id,
            "b": batch_id,
        },
    ).scalar()
    assert oid is not None
    if product_id is not None:
        session.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :oid, :pid, '件', 2, 1000, '件', 2)"
            ),
            {"t": tenant_id, "oid": int(oid), "pid": product_id},
        )
    return int(oid)


class TestStrategyCardContract:
    """策略卡库强制契约测试（含 Opus P1-5 全部中英文/全角/中文数字/命令式/豁免回归）。"""

    def test_builtin_12_cards_pass_strict_contract(self):
        lib = load_strategy_cards(as_of_date=AS_OF)
        assert len(lib.cards) == 12
        assert {c.card_id for c in lib.cards} == {f"SC-{i:02d}" for i in range(1, 13)}
        for card in lib.cards:
            if card.trigger_signal_ref.startswith("sf_"):
                assert card.required_capability_bits == ()

    def test_blocks_all_forbidden_claims_and_exempts_normal_rate_statements(self):
        raw = yaml.safe_load(DEFAULT_CARDS_PATH.read_text(encoding="utf-8"))["cards"]

        # 覆盖 Opus P1-5 全部绕过变体（含百分之五十 / 提升三成）
        bad_profit_samples = [
            "执行后预计净利+12.5万，风险可控",
            "毛利提升50万元且无需额外审批",
            "预计增收约五十万元",
            "预计可增利百分之五十",
            "预计毛利提升三成",
            "预计净利 ＋５０万",
            "Expected net profit +500k CNY within 2 weeks",
        ]
        for sample in bad_profit_samples:
            bad = copy.deepcopy(raw[:1])
            bad[0]["candidate_actions"][0]["tradeoff"] = sample
            with pytest.raises(CardValidationError, match="预期收益"):
                validate_strategy_card_data(bad, as_of_date=AS_OF)

        # 伪精确多因子归因比例拦截
        bad_split = copy.deepcopy(raw[:1])
        bad_split[0]["counter_examples"][0] = "复盘按策略70%/执行22%/季节8%拆分"
        with pytest.raises(CardValidationError, match="多因子归因比例"):
            validate_strategy_card_data(bad_split, as_of_date=AS_OF)

        # 正常指标表述（毛利率5%，费用率3%）不应误报
        ok_rates = copy.deepcopy(raw[:1])
        ok_rates[0]["counter_examples"][0] = "若历史毛利率5%，费用率3%，需先核对台账"
        assert len(validate_strategy_card_data(ok_rates, as_of_date=AS_OF)) == 1

        # 扩展命令式词表拦截（含 应当 / 要求 / 切勿 / 只能）
        cmds = ("必须", "务必", "一律", "严禁", "不得", "禁止", "强制", "应当", "要求", "切勿")
        for word in cmds:
            bad_cmd = copy.deepcopy(raw[:1])
            bad_cmd[0]["candidate_actions"][0]["label"] = f"门店{word}立刻补满200箱"
            with pytest.raises(CardValidationError, match="命令式"):
                validate_strategy_card_data(bad_cmd, as_of_date=AS_OF)

        # 过期策略卡 + 资金安全带卡能力位门控拦截
        bad_exp = copy.deepcopy(raw[:1])
        bad_exp[0]["review_by_date"] = "2026-11-01"
        with pytest.raises(CardValidationError, match="过期"):
            validate_strategy_card_data(bad_exp, as_of_date=AS_OF)

        sf_card = copy.deepcopy([c for c in raw if c["trigger_signal_ref"] == "sf_01"][:1])
        sf_card[0]["required_capability_bits"] = ["ar_ready"]
        with pytest.raises(CardValidationError, match="资金安全带卡"):
            validate_strategy_card_data(sf_card, as_of_date=AS_OF)


class TestActionLoopAndThreeLevelVerification:
    """真实 PG 信号 -> 策略卡 -> 行动记录 -> A/B/C 三级核验闭环与 DB 硬守卫。"""

    def test_level_a_real_erp_verification_and_level_b_server_recompute(self, seed, as_role):
        t = seed.tenant_id
        with seed.session() as admin_s:
            today_sh = _db_today_sh(admin_s)
            pay_biz_dt = today_sh - timedelta(days=1)
            pay_doc_no = f"PAY-{pay_biz_dt.strftime('%Y%m%d')}-01"
            batch = _seed_batch(admin_s, t, cutoff_date=today_sh)
            c1 = _seed_customer_and_assignment(admin_s, t, name="测试门店甲", rep_user_id="rep-a")
            _seed_payment(admin_s, t, batch, c1, pay_doc_no, biz_date=pay_biz_dt)
            # 31 天前边界外旧单与行动创建前单据（锁死 30 天滑窗与创建日下界）
            _seed_payment(
                admin_s, t, batch, c1, "PAY-STALE-31D", biz_date=today_sh - timedelta(days=31)
            )
            _seed_payment(
                admin_s, t, batch, c1, "PAY-BEFORE-ACT", biz_date=today_sh - timedelta(days=5)
            )
            # 三年前旧单（Opus P1-2：不可用来冒充本期 A 级核验）
            admin_s.execute(
                text(
                    "INSERT INTO std_payments"
                    " (tenant_id, doc_no, business_date, posted_at,"
                    "  customer_id, amount_cents, batch_id)"
                    " VALUES (:t, 'PAY-OLD-2023', '2023-01-01',"
                    "  '2023-01-01T10:00:00Z', :cid, 500000, :b)"
                ),
                {"t": t, "cid": c1, "b": batch},
            )
            sku09 = admin_s.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:t, 'SKU-09', '核心品09', '饮品') RETURNING product_id"
                ),
                {"t": t},
            ).scalar()
            assert sku09 is not None
            # 基期（today-27..today-14）1 单，观测期（today-13..today）2 单（绑定 SKU-09）
            _seed_order(
                admin_s, t, batch, c1, "SO-BASE-1",
                (today_sh - timedelta(days=20)).isoformat(), product_id=int(sku09),
            )
            _seed_order(
                admin_s, t, batch, c1, "SO-OBS-1",
                (today_sh - timedelta(days=8)).isoformat(), product_id=int(sku09),
            )
            _seed_order(
                admin_s, t, batch, c1, "SO-OBS-2",
                (today_sh - timedelta(days=2)).isoformat(), product_id=int(sku09),
            )
            admin_s.commit()

        with as_role(t, "fin-1", "finance") as s:
            # 1) Level A: sf_01（必须命中真实 std_payments 单号，伪造单号或未来时间均拒关）
            up = upsert_signal_event(
                s,
                t,
                dedup_key=f"sf01:cust-101:{today_sh.strftime('%Y-%m')}",
                signal_code="sf_01",
                entity_type="customer",
                entity_id=str(c1),
                severity="critical",
                title="结算主体超授信",
                detail="应收累计超授信线",
                amount_cents=580_000,
                evidence_docs=["SO-BASE-1"],
            )
            act_a = create_action_from_signal(
                s,
                t,
                signal_id=up.signal_id,
                card_id="SC-07",
                selected_option="opt_credit_hold_review",
                owner_user_id="fin-1",
                due_date=today_sh + timedelta(days=2),
                as_of_date=today_sh,
                unlocked_capability_bits=set(),
            )
            s.commit()
        # 行动创建于 today_sh - 2d：昨日单据 pay_doc_no 合法，5 天前单据 PAY-BEFORE-ACT 必被拒
        seed.backdate_action(
            act_a.action_id,
            f"{(today_sh - timedelta(days=2)).isoformat()}T00:00:00+08:00",
        )
        with as_role(t, "fin-1", "finance") as s:
            # 伪造不存在单号 -> 拒绝 level_a_erp_verified（Opus P1-2）
            with pytest.raises(ValueError, match="A 级核验失败"):
                verify_and_close_action(
                    s,
                    t,
                    action_id=act_a.action_id,
                    closed_by="fin-1",
                    as_of_date=today_sh,
                    evidence={
                        "erp_doc_nos": ["FAKE-PAY-999"],
                        "doc_type": "payment",
                        "verified_at": today_sh.isoformat(),
                    },
                )
            # 未来核验日期 -> 拒绝（Opus P1-2）
            with pytest.raises(ValueError, match="有效核验窗"):
                verify_and_close_action(
                    s,
                    t,
                    action_id=act_a.action_id,
                    closed_by="fin-1",
                    as_of_date=today_sh,
                    evidence={
                        "erp_doc_nos": [pay_doc_no],
                        "doc_type": "payment",
                        "verified_at": (today_sh + timedelta(days=10)).isoformat(),
                    },
                )
            # 三年前旧单、31 天超窗单、早于行动创建日单 -> 均拒绝（Opus P1-2 / WO-54 W1-P2-4）
            for invalid_doc in ("PAY-OLD-2023", "PAY-STALE-31D", "PAY-BEFORE-ACT"):
                with pytest.raises(ValueError, match="有效业务日期窗"):
                    verify_and_close_action(
                        s,
                        t,
                        action_id=act_a.action_id,
                        closed_by="fin-1",
                        as_of_date=today_sh,
                        evidence={
                            "erp_doc_nos": [invalid_doc],
                            "doc_type": "payment",
                            "verified_at": today_sh.isoformat(),
                        },
                    )
            # 真实存在单号 -> 成功关闭并自动关闭原信号
            closed_a = verify_and_close_action(
                s,
                t,
                action_id=act_a.action_id,
                closed_by="fin-1",
                as_of_date=today_sh,
                evidence={
                    "erp_doc_nos": [pay_doc_no],
                    "doc_type": "payment",
                    "verified_at": today_sh.isoformat(),
                    "extra_forged_key": "must_be_stripped",
                },
            )
            assert closed_a.action.status == "verified_closed"
            assert closed_a.action.verification_evidence["erp_verified_by_db"] is True
            assert "extra_forged_key" not in closed_a.action.verification_evidence
            assert closed_a.signal_closed is True

            # 资金安全带再次检出必强制重开并披露（Opus P1-3）
            up_again = upsert_signal_event(
                s,
                t,
                dedup_key=f"sf01:cust-101:{today_sh.strftime('%Y-%m')}",
                signal_code="sf_01",
                entity_type="customer",
                entity_id=str(c1),
                severity="critical",
                title="结算主体再次超授信",
                detail="次月再次超授信线",
                amount_cents=620_000,
            )
            assert up_again.status == "open"
            assert up_again.was_reopened is True
            assert up_again.disclosure
            assert "强制重开" in up_again.disclosure

            # 2) Level B: 服务端从真实表重算 order_count（1 -> 2），拒绝调用方伪造数字（Opus P1-2）
            up_b = upsert_signal_event(
                s,
                t,
                dedup_key="s3:sku-09:2026-11",
                signal_code="S3",
                entity_type="product",
                entity_id="SKU-09",
                severity="high",
                title="核心规格动销下滑",
                detail="连续 4 周零动销",
            )
            act_b = create_action_from_signal(
                s,
                t,
                signal_id=up_b.signal_id,
                card_id="SC-03",
                selected_option="opt_store_display_check",
                owner_user_id="ops-1",
                due_date=today_sh + timedelta(days=5),
                as_of_date=today_sh,
                unlocked_capability_bits={"net_sales_ready", "inventory_ready"},
            )
            s.commit()
        # 模拟该 B 级行动在 14 天观察窗起点创建，以便核验完整 14 天行动后窗口
        seed.backdate_action(
            act_b.action_id,
            f"{(today_sh - timedelta(days=13)).isoformat()}T00:00:00+08:00",
        )
        with as_role(t, "fin-1", "finance") as s:
            # 伪造数字 -> 拒绝
            with pytest.raises(ValueError, match="与真实库重算值"):
                verify_and_close_action(
                    s,
                    t,
                    action_id=act_b.action_id,
                    closed_by="fin-1",
                    as_of_date=today_sh,
                    evidence={
                        "metric_key": "order_count",
                        "observation_window_days": 14,
                        "baseline_value": 0,
                        "observed_value": 999,
                    },
                )
            # 仅传 metric_key 与窗口 -> 服务端重算并写入 baseline=1.0, observed=2.0
            closed_b = verify_and_close_action(
                s,
                t,
                action_id=act_b.action_id,
                closed_by="fin-1",
                as_of_date=today_sh,
                evidence={"metric_key": "order_count", "observation_window_days": 14},
            )
            assert closed_b.action.verification_evidence["baseline_value"] == 1.0
            assert closed_b.action.verification_evidence["observed_value"] == 2.0
            assert closed_b.action.verification_evidence["computed_by_server"] is True

    def test_opus_p0_cross_role_action_never_prematurely_closes_signal(self, seed, as_role):
        """Opus P0-2：ops 关闭自己名下行动时，scm 仍有开放行动，绝不得提前关闭原信号。"""
        t = seed.tenant_id
        with seed.session() as admin_s:
            today_sh = _db_today_sh(admin_s)
        po_doc_no = f"PO-{today_sh.strftime('%Y%m%d')}-01"
        with as_role(t, "boss-1", "boss") as s:
            up = upsert_signal_event(
                s,
                t,
                dedup_key=f"s1:sku-hot:{today_sh.strftime('%Y-%m')}",
                signal_code="S1",
                entity_type="product",
                entity_id="SKU-HOT",
                severity="high",
                title="爆品缺货",
                detail="主仓缺货",
            )
            a_scm = create_action_from_signal(
                s,
                t,
                signal_id=up.signal_id,
                card_id="SC-01",
                selected_option="opt_emergency_po",
                owner_user_id="scm-1",
                owner_role_override="scm",
                due_date=today_sh + timedelta(days=3),
                as_of_date=today_sh,
                unlocked_capability_bits={"net_sales_ready", "inventory_ready"},
            )
            a_ops = create_action_from_signal(
                s,
                t,
                signal_id=up.signal_id,
                card_id="SC-01",
                selected_option="opt_temp_allocation_cap",
                owner_user_id="ops-1",
                owner_role_override="ops",
                due_date=today_sh + timedelta(days=3),
                as_of_date=today_sh,
                unlocked_capability_bits={"net_sales_ready", "inventory_ready"},
            )
            assert a_scm.action_id != a_ops.action_id

        # 造真实采购单及目标 SKU 明细行以供 A 级核验
        with seed.session() as admin_s:
            batch = _seed_batch(admin_s, t, "po", cutoff_date=today_sh)
            p_hot = admin_s.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:t, 'SKU-HOT', '畅销货品', '饮料') RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
            po_id = admin_s.execute(
                text(
                    "INSERT INTO std_purchase_orders"
                    " (tenant_id, doc_no, business_date, posted_at, supplier_name, batch_id)"
                    " VALUES (:t, :doc, CAST(:dt AS date),"
                    "  CAST(:ts AS timestamptz), '测试厂家', :b) RETURNING po_id"
                ),
                {
                    "t": t,
                    "doc": po_doc_no,
                    "dt": today_sh.isoformat(),
                    "ts": f"{today_sh.isoformat()}T09:00:00Z",
                    "b": batch,
                },
            ).scalar_one()
            admin_s.execute(
                text(
                    "INSERT INTO std_purchase_order_lines"
                    " (tenant_id, po_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty)"
                    " VALUES (:t, :po, :p, '箱', 10, 5000, '箱', 10)"
                ),
                {"t": t, "po": po_id, "p": p_hot},
            )
            admin_s.commit()

        # ops 关闭自己行动 -> SECURITY DEFINER 跨角色看到 scm 仍有未闭环 -> 信号保持 open 且披露
        with as_role(t, "ops-1", "ops") as s:
            res = verify_and_close_action(
                s,
                t,
                action_id=a_ops.action_id,
                closed_by="ops-1",
                as_of_date=today_sh,
                evidence={
                    "erp_doc_nos": [po_doc_no],
                    "doc_type": "purchase_order",
                    "verified_at": today_sh.isoformat(),
                },
            )
            assert res.signal_closed is False
            assert res.remaining_open_actions == 1
            assert any("尚有 1 项关联行动未闭环" in d for d in res.disclosures)

        with as_role(t, "boss-1", "boss") as s:
            st = s.scalar(
                text("SELECT status FROM sig_signal_events WHERE signal_id = :sid"),
                {"sid": up.signal_id},
            )
            assert st == "open"

    def test_opus_p0_1_p0_3_db_trigger_and_check_block_self_expire_tamper_and_delete(
        self, seed, as_role
    ):
        """Opus P0-1/P0-3/P1-6/P1-7：锁死不可变列、假 JSON、终态回退、业务员自决与 DELETE 撤销。"""
        t = seed.tenant_id
        with seed.session() as admin_s:
            c_a = _seed_customer_and_assignment(admin_s, t, name="片区门店A", rep_user_id="rep-a")
            sig_id = admin_s.execute(
                text(
                    "INSERT INTO sig_signal_events"
                    " (tenant_id, dedup_key, signal_code, entity_type, entity_id,"
                    "  billing_customer_id, rep_user_id, severity, title, detail)"
                    " VALUES (:t, 'sales-s5', 'S5', 'customer', :eid, :bc, 'rep-a',"
                    "  'high', '复购中断', '14天未下单') RETURNING signal_id"
                ),
                {"t": t, "eid": str(c_a), "bc": c_a},
            ).scalar()
            # 确认权限矩阵（Opus P1-6 & P1-7）
            assert not admin_s.scalar(
                text("SELECT has_table_privilege('smb_sales', 'act_action_records', 'UPDATE')")
            )
            assert not admin_s.scalar(
                text("SELECT has_table_privilege('smb_sales', 'act_action_records', 'DELETE')")
            )
            assert not admin_s.scalar(
                text("SELECT has_table_privilege('smb_staff', 'act_action_records', 'DELETE')")
            )
            assert not admin_s.scalar(
                text("SELECT has_table_privilege('smb_staff', 'sig_signal_events', 'DELETE')")
            )
            admin_s.commit()

        # 业务员可通过受控 SECURITY DEFINER 创建本人 SC-05 行动（Opus P1-6 支路 B 打通）
        with as_role(t, "rep-a", "sales") as s:
            act = create_action_from_signal(
                s,
                t,
                signal_id=int(sig_id),
                card_id="SC-05",
                selected_option="opt_rep_visit",
                owner_user_id="rep-a",
                due_date=date(2026, 11, 25),
                as_of_date=AS_OF,
                unlocked_capability_bits={"net_sales_ready", "customer_assignment_ready"},
            )
            assert act.owner_role == "sales"
            assert act.owner_user_id == "rep-a"

            # 业务员不可自行 expired 或 rejected（Opus P0-1）
            with pytest.raises(PermissionError, match="无权"):
                transition_action_status(
                    s,
                    t,
                    action_id=act.action_id,
                    new_status="expired",
                    actor_user_id="rep-a",
                    as_of_date=date(2026, 11, 30),
                )
            with pytest.raises(PermissionError, match="不可自行否决"):
                transition_action_status(
                    s,
                    t,
                    action_id=act.action_id,
                    new_status="rejected",
                    actor_user_id="rep-a",
                    reason="不想跟进了",
                )
            # 业务员直写 UPDATE 被 PG 权限直接拒绝（Opus P1-6）
            with pytest.raises(ProgrammingError), s.begin_nested():
                s.execute(text("UPDATE act_action_records SET status = 'expired'"))

        # 职员侧直写 SQL 篡改不可变列、伪造假 JSON 关闭、或 DELETE 均被 DB 层拦截（Opus P0-3/P1-7）
        with as_role(t, "fin-1", "finance") as s:
            # 1) 篡改 verification_level -> 触发器拦截
            with pytest.raises(Exception, match="immutable"), s.begin_nested():
                s.execute(
                    text(
                        "UPDATE act_action_records SET verification_level = 'C_owner_report'"
                        " WHERE action_id = :aid"
                    ),
                    {"aid": act.action_id},
                )
            # 2) 伪造 {"x":1} 关闭 -> DB CHECK 拦截
            with pytest.raises(IntegrityError), s.begin_nested():
                s.execute(
                    text(
                        "UPDATE act_action_records"
                        " SET status = 'verified_closed', closed_at = now(),"
                        "     closed_by = 'fin-1', verification_evidence = CAST(:ev AS jsonb)"
                        " WHERE action_id = :aid"
                    ),
                    {"aid": act.action_id, "ev": '{"x":1}'},
                )
            # 3) 伪造他人署名 closed_by -> 触发器拦截
            with pytest.raises(Exception, match="closed_by"), s.begin_nested():
                s.execute(
                    text(
                        "UPDATE act_action_records"
                        " SET status = 'rejected', closed_at = now(), closed_by = 'boss-1',"
                        "     verification_evidence = CAST(:ev AS jsonb)"
                        " WHERE action_id = :aid"
                    ),
                    {"aid": act.action_id, "ev": '{"transition_reason":"重复建单取消"}'},
                )
            # 4) 未过 due_date 不可 expired（Opus P0-1）
            with pytest.raises(ValueError, match="尚未到期"):
                transition_action_status(
                    s,
                    t,
                    action_id=act.action_id,
                    new_status="expired",
                    actor_user_id="fin-1",
                    as_of_date=date(2026, 11, 20),
                )
        # 5) DELETE 已被 REVOKE（Opus P1-7）
            with pytest.raises(ProgrammingError), s.begin_nested():
                s.execute(
                    text("DELETE FROM act_action_records WHERE action_id = :aid"),
                    {"aid": act.action_id},
                )
            # 6) Opus R3：BEFORE INSERT 禁止直接插入预关闭行动
            with pytest.raises(Exception, match="open status"), s.begin_nested():
                s.execute(
                    text(
                        "INSERT INTO act_action_records"
                        " (tenant_id, signal_id, card_id, selected_option, owner_role,"
                        "  owner_user_id, status, verification_level, verification_evidence,"
                        "  due_date, closed_at, closed_by)"
                        " VALUES (:t, :sid, 'SC-05', 'opt_rep_visit', 'finance', 'fin-1',"
                        "  'verified_closed', 'C_owner_report', CAST(:ev AS jsonb),"
                        "  '2026-11-25', now(), 'fin-1')"
                    ),
                    {
                        "t": t,
                        "sid": sig_id,
                        "ev": '{"report_summary":"伪造预关","reported_by":"fin-1",'
                        '"confidence_tier":"level_c_self_reported_unverified_by_erp"}',
                    },
                )
            # 7) Opus R1：有未关行动时直写 SQL 关闭信号被触发器拦截
            with pytest.raises(Exception, match="open actions remain"), s.begin_nested():
                s.execute(
                    text(
                        "UPDATE sig_signal_events SET status = 'closed', closed_by = 'fin-1'"
                        " WHERE signal_id = :sid"
                    ),
                    {"sid": sig_id},
                )

        # 8) Opus R2：smb_sales 即使自行 SET LOCAL app.role='boss' 也无法越权读取财务信号
        with as_role(t, "rep-a", "sales") as s:
            s.execute(text("SELECT set_config('app.role', 'boss', true)"))
            # 绑定 current_user='smb_staff' 使该提权尝试直接归零
            assert s.scalars(text("SELECT signal_id FROM sig_signal_events")).all() == []

        # 6) 业务员可把自己的 C 级行动核验关闭（白名单剥离伪造 erp_doc_nos）
        with seed.session() as admin_s:
            today_sh = _db_today_sh(admin_s)
            c_act_id = admin_s.execute(
                text(
                    "INSERT INTO act_action_records"
                    " (tenant_id, signal_id, card_id, selected_option, owner_role,"
                    "  owner_user_id, status, verification_level, due_date)"
                    " VALUES (:t, :sid, 'SC-CUSTOM-C', 'opt_order_and_ar_check', 'sales',"
                    "  'rep-a', 'open', 'C_owner_report', CAST(:due AS date)) RETURNING action_id"
                ),
                {"t": t, "sid": sig_id, "due": (today_sh + timedelta(days=6)).isoformat()},
            ).scalar()
            admin_s.commit()

        with as_role(t, "rep-a", "sales") as s:
            res_c = verify_and_close_action(
                s,
                t,
                action_id=int(c_act_id),
                closed_by="rep-a",
                as_of_date=today_sh,
                evidence={
                    "report_summary": "门店因装修停业一周，周五恢复进货",
                    "reported_by": "rep-a",
                    "erp_doc_nos": ["SMUGGLED-DOC"],
                },
            )
            assert res_c.action.status == "verified_closed"
            assert "erp_doc_nos" not in res_c.action.verification_evidence
            assert (
                res_c.action.verification_evidence["confidence_tier"]
                == "level_c_self_reported_unverified_by_erp"
            )
            assert any("自报" in d for d in res_c.disclosures)


class TestFiveRoleRLSAndTodayTodos:
    """5 角色 FORCE RLS 渗透 + 会话 GUC 强绑定 + 抑制披露 + 今日要办 <=3。"""

    def test_opus_p1_1_and_p1_4_role_spoof_and_missing_guc_blocked(self, seed, as_role):
        t = seed.tenant_id
        # 会话为 sales 时入参冒充 boss -> 直接 PermissionError（Opus P1-1）
        with (
            as_role(t, "rep-a", "sales") as s,
            pytest.raises(PermissionError, match="角色上下文不匹配"),
        ):
            get_role_home_today_todos(s, t, role="boss", user_id="rep-a", as_of_date=AS_OF)
        # 未设置 RLS GUC 的裸会话 -> 直接 PermissionError，绝不静默返回“今日无待办”（Opus P1-4）
        with (
            seed.session() as bare_s,
            pytest.raises(PermissionError, match="RLS 会话上下文缺失"),
        ):
            get_role_home_today_todos(bare_s, t, role="boss", user_id="boss-1", as_of_date=AS_OF)

    def test_signal_suppression_disclosure_and_sf_cannot_be_suppressed(self, seed, as_role):
        t = seed.tenant_id
        with as_role(t, "boss-1", "boss") as s:
            up_sf = upsert_signal_event(
                s,
                t,
                dedup_key="sf02:pay:1",
                signal_code="sf_02",
                entity_type="ledger",
                entity_id="PAY-1",
                severity="critical",
                title="核销缺口",
                detail="核销不平",
            )
            with pytest.raises(ValueError, match="资金安全带信号不可抑制"):
                suppress_signal_event(
                    s,
                    t,
                    signal_id=up_sf.signal_id,
                    suppressed_until=datetime(2027, 1, 1, tzinfo=UTC),
                )

            up_s6 = upsert_signal_event(
                s,
                t,
                dedup_key="s6:sku:1",
                signal_code="S6",
                entity_type="product",
                entity_id="SKU-1",
                severity="info",
                title="新品跟踪",
                detail="铺货偏低",
            )
            suppress_signal_event(
                s,
                t,
                signal_id=up_s6.signal_id,
                suppressed_until=datetime(2099, 1, 1, tzinfo=UTC),
            )
            # 抑制期内重复 upsert 必须显式披露未自动重开（Opus P1-3）
            up_s6_hit = upsert_signal_event(
                s,
                t,
                dedup_key="s6:sku:1",
                signal_code="S6",
                entity_type="product",
                entity_id="SKU-1",
                severity="info",
                title="新品跟踪",
                detail="铺货仍偏低",
            )
            assert up_s6_hit.status == "suppressed"
            assert up_s6_hit.disclosure
            assert "未自动重开" in up_s6_hit.disclosure

    def test_five_role_rls_and_today_todos_cap_three(self, seed, as_role):
        t1 = seed.tenant_id
        t2 = f"{t1}-other"
        with seed.session() as admin_s:
            c_a = _seed_customer_and_assignment(admin_s, t1, name="片区甲门店", rep_user_id="rep-a")
            c_b = _seed_customer_and_assignment(admin_s, t1, name="片区乙门店", rep_user_id="rep-b")
            admin_s.execute(
                text(
                    "INSERT INTO sig_signal_events"
                    " (tenant_id, dedup_key, signal_code, entity_type, entity_id,"
                    "  severity, title, detail, amount_cents)"
                    " VALUES"
                    " (:t1,'fin-sf02','sf_02','ledger','P1','critical','核销','私密',300000),"
                    " (:t1,'scm-sf03','sf_03','warehouse','W1','critical','负库','负库',NULL),"
                    " (:t1,'ops-sf05','sf_05','policy','PL9','high','过期政策','过期',NULL),"
                    " (:t2,'other-t2','sf_01','customer','O1','critical','异租户','串租',999)"
                ),
                {"t1": t1, "t2": t2},
            )
            admin_s.execute(
                text(
                    "INSERT INTO sig_signal_events"
                    " (tenant_id, dedup_key, signal_code, entity_type, entity_id,"
                    "  billing_customer_id, rep_user_id, severity, title, detail)"
                    " VALUES"
                    " (:t1,'rep-a-s5','S5','customer',:ea,:ca,'rep-a','high','甲断单','甲断单'),"
                    " (:t1,'rep-b-s5','S5','customer',:eb,:cb,'rep-b','high','乙断单','乙断单')"
                ),
                {"t1": t1, "ea": str(c_a), "ca": c_a, "eb": str(c_b), "cb": c_b},
            )
            admin_s.commit()

        with as_role(t1, "rep-a", "sales") as s:
            sigs = set(s.scalars(text("SELECT dedup_key FROM sig_signal_events")).all())
            assert sigs == {"rep-a-s5"}
            home = get_role_home_today_todos(
                s,
                t1,
                role="sales",
                user_id="rep-a",
                as_of_date=AS_OF,
                unlocked_capability_bits={"net_sales_ready", "customer_assignment_ready"},
            )
            assert [it.signal_code for it in home.items] == ["S5"]

        with as_role(t1, "boss-1", "boss") as s:
            home = get_role_home_today_todos(
                s,
                t1,
                role="boss",
                user_id="boss-1",
                as_of_date=AS_OF,
                daily_push_cap=10,
                unlocked_capability_bits={"net_sales_ready", "customer_assignment_ready"},
            )
            assert home.effective_push_cap == 3
            assert len(home.items) == 3
            assert home.overflow_count == 2
            assert all(it.signal_code.startswith("sf_") for it in home.items)
            assert any("钳位为 3" in d for d in home.disclosures)
            assert any("其余 2 项已折叠" in d for d in home.disclosures)


class TestFableCodexWO02SecurityHardening:
    """回归锁死 Fable & Codex 对 0014 RLS/SECURITY DEFINER 与 A/B 核验的全部 P0/P1 PoC。"""

    def test_fable_p0_1_p0_2_p0_3_p1_5_p1_6_db_hardening(self, seed, as_role):
        t = seed.tenant_id
        with seed.session() as admin_s:
            today_sh = _db_today_sh(admin_s)
            due_str = (today_sh + timedelta(days=8)).isoformat()
            b_created_ts = f"{(today_sh - timedelta(days=13)).isoformat()}T00:00:00+08:00"
            batch = _seed_batch(admin_s, t, "sec", cutoff_date=today_sh)
            c_a = _seed_customer_and_assignment(admin_s, t, name="片区甲店", rep_user_id="rep-a")
            c_b = _seed_customer_and_assignment(admin_s, t, name="片区乙店", rep_user_id="rep-b")
            _seed_payment(admin_s, t, batch, c_b, "PAY-OTHER-CUST", biz_date=today_sh)
            sig_fin = admin_s.execute(
                text(
                    "INSERT INTO sig_signal_events"
                    " (tenant_id, dedup_key, signal_code, entity_type, entity_id,"
                    "  billing_customer_id, severity, title, detail, amount_cents)"
                    " VALUES (:t, 'fin-sf02-sec', 'sf_02', 'ledger', 'P-SEC', :cb,"
                    "  'critical', '财务核销缺口', '绝密', 99000) RETURNING signal_id"
                ),
                {"t": t, "cb": c_b},
            ).scalar()
            sig_s5 = admin_s.execute(
                text(
                    "INSERT INTO sig_signal_events"
                    " (tenant_id, dedup_key, signal_code, entity_type, entity_id,"
                    "  billing_customer_id, rep_user_id, severity, title, detail)"
                    " VALUES (:t, 'rep-a-s5-sec', 'S5', 'customer', :ea, :ca, 'rep-a',"
                    "  'high', '甲店断单', '14天未下单') RETURNING signal_id"
                ),
                {"t": t, "ea": str(c_a), "ca": c_a},
            ).scalar()
            a_sales_level_a = admin_s.execute(
                text(
                    "INSERT INTO act_action_records"
                    " (tenant_id, signal_id, card_id, selected_option, owner_role,"
                    "  owner_user_id, billing_customer_id, status, verification_level, due_date)"
                    " VALUES (:t, :sid, 'SC-CUSTOM-A', 'opt_order_and_ar_check', 'sales',"
                    "  'rep-a', :ca, 'open', 'A_direct_erp_doc', CAST(:due AS date))"
                    " RETURNING action_id"
                ),
                {"t": t, "sid": sig_s5, "ca": c_a, "due": due_str},
            ).scalar()
            a_sales_level_b = admin_s.execute(
                text(
                    "INSERT INTO act_action_records"
                    " (tenant_id, signal_id, card_id, selected_option, owner_role,"
                    "  owner_user_id, billing_customer_id, status, verification_level,"
                    "  due_date, created_at)"
                    " VALUES (:t, :sid, 'SC-05', 'opt_rep_visit', 'sales',"
                    "  'rep-a', :ca, 'open', 'B_indirect_observation', CAST(:due AS date),"
                    "  CAST(:created_ts AS timestamptz))"
                    " RETURNING action_id"
                ),
                {
                    "t": t,
                    "sid": sig_s5,
                    "ca": c_a,
                    "due": due_str,
                    "created_ts": b_created_ts,
                },
            ).scalar()
            admin_s.execute(
                text(
                    "INSERT INTO sync_batch_coverage"
                    " (tenant_id, batch_id, domain, business_date, status)"
                    " SELECT :t, :b, 'sales_lines', d::date, 'complete'"
                    " FROM generate_series("
                    "   CAST(:d0 AS date), CAST(:d1 AS date), INTERVAL '1 day'"
                    " ) AS d"
                ),
                {
                    "t": t,
                    "b": batch,
                    "d0": (today_sh - timedelta(days=30)).isoformat(),
                    "d1": (today_sh + timedelta(days=5)).isoformat(),
                },
            )
            admin_s.commit()

        # 1) Fable P0-1：smb_sales 即使 SET LOCAL app.role='finance' 也无权执行关闭函数（ACL 硬拒）
        with as_role(t, "rep-a", "sales") as s:
            s.execute(text("SELECT set_config('app.role', 'finance', true)"))
            with pytest.raises(ProgrammingError), s.begin_nested():
                s.execute(
                    text("SELECT * FROM fn_sync_signal_closure_if_no_open_actions(:t, :sid)"),
                    {"t": t, "sid": sig_fin},
                )

        # 2) Fable P0-3：fn_sales_create_own_action 传他人片区 billing_customer_id -> DB 直接拒绝
        with (
            as_role(t, "rep-a", "sales") as s,
            pytest.raises(Exception, match="does not match"),
            s.begin_nested(),
        ):
            s.execute(
                text(
                    "SELECT fn_sales_create_own_action("
                    " :t, :sid, 'SC-05', 'opt_rep_visit', 'B_indirect_observation',"
                    " CAST(:due AS date), :other_bc)"
                ),
                {"t": t, "sid": sig_s5, "due": due_str, "other_bc": c_b},
            )

        # 3) Fable P0-2 + P1-6：pg_temp 影子表与直调 fn_sales_update_own_action 伪造 -> DB 拦截
        today_iso = today_sh.isoformat()
        with as_role(t, "rep-a", "sales") as s:
            s.execute(
                text(
                    "CREATE TEMP TABLE std_payments"
                    " (tenant_id TEXT, doc_no TEXT, customer_id BIGINT) ON COMMIT DROP"
                )
            )
            s.execute(
                text("INSERT INTO pg_temp.std_payments VALUES (:t, 'FAKE-SHADOW-DOC', :ca)"),
                {"t": t, "ca": c_a},
            )
            # 试图借 pg_temp 影子表或他人客户单号 PAY-OTHER-CUST 过 A 级核验 -> DB 拒绝
            for fake_doc in ("FAKE-SHADOW-DOC", "PAY-OTHER-CUST"):
                with pytest.raises(Exception, match="Level A ERP document"), s.begin_nested():
                    s.execute(
                        text(
                            "SELECT fn_sales_update_own_action("
                            " :t, :aid, 'verified_closed', CAST(:ev AS jsonb))"
                        ),
                        {
                            "t": t,
                            "aid": a_sales_level_a,
                            "ev": (
                                f'{{"erp_doc_nos":["{fake_doc}"],"doc_type":"payment",'
                                f'"verified_at":"{today_iso}",'
                                '"confidence_tier":"level_a_erp_verified"}'
                            ),
                        },
                    )
            # 试图直调 SQL 伪造 B 级观测数值 -> DB 重算校验直接拒绝
            with pytest.raises(Exception, match="DB recomputation"), s.begin_nested():
                s.execute(
                    text(
                        "SELECT fn_sales_update_own_action("
                        " :t, :aid, 'verified_closed', CAST(:ev AS jsonb))"
                    ),
                    {
                        "t": t,
                        "aid": a_sales_level_b,
                        "ev": (
                            '{"metric_key":"order_count","observation_window_days":14,'
                            '"baseline_value":0,"observed_value":88,'
                            f'"computed_by_server":true,"as_of_date":"{today_iso}",'
                            '"confidence_tier":"level_b_indirect_observation"}'
                        ),
                    },
                )

        # 4) Fable P0-4：Python 层 Level A 拒绝借用其他结算主体单号 PAY-OTHER-CUST 与未确认订单
        with (
            as_role(t, "fin-1", "finance") as s,
            pytest.raises(ValueError, match="A 级核验失败"),
        ):
            verify_and_close_action(
                s,
                t,
                action_id=int(a_sales_level_a),
                closed_by="fin-1",
                as_of_date=today_sh,
                evidence={
                    "erp_doc_nos": ["PAY-OTHER-CUST"],
                    "doc_type": "payment",
                    "verified_at": today_iso,
                },
            )

        # 5) Fable P1-5：仅有 rejected 行动（0 条 verified_closed）时绝不可自动关闭原信号
        with as_role(t, "fin-1", "finance") as s:
            transition_action_status(
                s,
                t,
                action_id=int(a_sales_level_a),
                new_status="rejected",
                actor_user_id="fin-1",
                reason="行动方案无效退回",
            )
            transition_action_status(
                s,
                t,
                action_id=int(a_sales_level_b),
                new_status="rejected",
                actor_user_id="fin-1",
                reason="改为线下专项核查",
            )
            sync_row = s.execute(
                text(
                    "SELECT remaining_open, signal_closed"
                    " FROM fn_sync_signal_closure_if_no_open_actions(:t, :sid)"
                ),
                {"t": t, "sid": sig_s5},
            ).one()
            assert int(sync_row[0]) == 0
            assert bool(sync_row[1]) is False
            with pytest.raises(Exception, match="verified_closed"), s.begin_nested():
                s.execute(
                    text(
                        "UPDATE sig_signal_events SET status = 'closed', closed_by = 'fin-1'"
                        " WHERE signal_id = :sid"
                    ),
                    {"sid": sig_s5},
                )

    def test_fable_p1_4_level_b_net_sales_deducts_returns_and_same_window_reversals(
        self, seed, as_role
    ):
        t = seed.tenant_id
        with seed.session() as admin_s:
            batch = _seed_batch(admin_s, t, "lvlb")
            c1 = _seed_customer_and_assignment(admin_s, t, name="观测店甲", rep_user_id="rep-a")
            p1 = admin_s.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:t, 'SKU-B1', '观测品', '乳品') RETURNING product_id"
                ),
                {"t": t},
            ).scalar()
            # 观测期（today-13..today）：正常单 2000 + 被同窗红冲单 2000 + 退货 500 -> 净额 = 1500
            today_sh = datetime.now(ZoneInfo("Asia/Shanghai")).date()
            d_ok = (today_sh - timedelta(days=10)).isoformat()
            d_rev_orig = (today_sh - timedelta(days=9)).isoformat()
            d_rev_cxl = (today_sh - timedelta(days=8)).isoformat()
            d_ret = (today_sh - timedelta(days=5)).isoformat()
            _seed_order(admin_s, t, batch, c1, "SO-OK", d_ok, product_id=int(p1))
            rev_orig = _seed_order(
                admin_s, t, batch, c1, "SO-REV-ORIG", d_rev_orig, product_id=int(p1)
            )
            admin_s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, is_reversal, original_doc_id, batch_id)"
                    " VALUES (:t, 'SO-REV-CXL', :d, :ts,"
                    "  :cid, :cid, TRUE, :orig, :b)"
                ),
                {
                    "t": t,
                    "d": d_rev_cxl,
                    "ts": f"{d_rev_cxl}T10:00:00Z",
                    "cid": c1,
                    "orig": rev_orig,
                    "b": batch,
                },
            )
            admin_s.execute(
                text(
                    "INSERT INTO std_returns"
                    " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                    "  header_return_amount_cents, is_reversal, batch_id)"
                    " VALUES (:t, 'RT-B1', :d, :ts,"
                    "  :cid, 500, FALSE, :b)"
                ),
                {"t": t, "d": d_ret, "ts": f"{d_ret}T10:00:00Z", "cid": c1, "b": batch},
            )
            admin_s.execute(
                text(
                    "INSERT INTO sync_batch_coverage"
                    " (tenant_id, batch_id, domain, business_date, status)"
                    " SELECT :t, :b, 'returns', d::date, 'complete'"
                    " FROM generate_series("
                    "   CAST(:d0 AS date), CAST(:d1 AS date), INTERVAL '1 day'"
                    " ) AS d"
                ),
                {
                    "t": t,
                    "b": batch,
                    "d0": (today_sh - timedelta(days=30)).isoformat(),
                    "d1": today_sh.isoformat(),
                },
            )
            admin_s.commit()

        with as_role(t, "boss-1", "boss") as s:
            up = upsert_signal_event(
                s,
                t,
                dedup_key="s5:lvlb:c1",
                signal_code="S5",
                entity_type="customer",
                entity_id=str(c1),
                billing_customer_id=c1,
                severity="high",
                title="观测店断单",
                detail="核查净销售额恢复",
            )
            act = create_action_from_signal(
                s,
                t,
                signal_id=up.signal_id,
                card_id="SC-05",
                selected_option="opt_rep_visit",
                owner_user_id="rep-a",
                owner_role_override="sales",
                due_date=today_sh + timedelta(days=5),
                as_of_date=today_sh,
                unlocked_capability_bits={"net_sales_ready", "terminal_baseline"},
            )
            s.commit()
        seed.backdate_action(
            act.action_id,
            f"{(today_sh - timedelta(days=13)).isoformat()}T00:00:00+08:00",
        )
        with as_role(t, "fin-1", "finance") as s:
            res = verify_and_close_action(
                s,
                t,
                action_id=act.action_id,
                closed_by="fin-1",
                as_of_date=today_sh,
                evidence={"metric_key": "net_sales_cents", "observation_window_days": 14},
            )
            assert res.action.verification_evidence["observed_value"] == 1500.0
            assert res.action.verification_evidence["baseline_value"] == 0.0

    def test_round2_staff_direct_sql_forged_evidence_sales_count_and_card_contract(
        self, seed, as_role
    ):
        """Codex #1/#2 + Fable C：staff 直写伪造拦截、sales 计数提权拦截、降级建卡拦截。"""
        t = seed.tenant_id
        with seed.session() as admin_s:
            batch = _seed_batch(admin_s, t, "r2sec")
            c_a = _seed_customer_and_assignment(admin_s, t, name="闭环甲店", rep_user_id="rep-a")
            c_b = _seed_customer_and_assignment(admin_s, t, name="闭环乙店", rep_user_id="rep-b")
            sig_fin = admin_s.execute(
                text(
                    "INSERT INTO sig_signal_events"
                    " (tenant_id, dedup_key, signal_code, entity_type, entity_id,"
                    "  billing_customer_id, severity, title, detail, amount_cents)"
                    " VALUES (:t, 'r2-fin-sf02', 'sf_02', 'ledger', 'P-R2', :cb,"
                    "  'critical', '财务私密信号', '绝密', 88000) RETURNING signal_id"
                ),
                {"t": t, "cb": c_b},
            ).scalar_one()
            sig_s5 = admin_s.execute(
                text(
                    "INSERT INTO sig_signal_events"
                    " (tenant_id, dedup_key, signal_code, entity_type, entity_id,"
                    "  billing_customer_id, rep_user_id, severity, title, detail)"
                    " VALUES (:t, 'r2-s5', 'S5', 'customer', :ea, :ca, 'rep-a',"
                    "  'high', '甲店断单', '14天未下单') RETURNING signal_id"
                ),
                {"t": t, "ea": str(c_a), "ca": c_a},
            ).scalar_one()
            # 退货 + 同窗退货红冲 -> net_sales_cents / return_count 均应剔除已红冲退货
            today_sh = datetime.now(ZoneInfo("Asia/Shanghai")).date()
            d_r_orig = (today_sh - timedelta(days=8)).isoformat()
            d_r_base = (today_sh - timedelta(days=20)).isoformat()
            d_r_rev = (today_sh - timedelta(days=7)).isoformat()
            ret_orig = admin_s.execute(
                text(
                    "INSERT INTO std_returns"
                    " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                    "  header_return_amount_cents, is_reversal, batch_id)"
                    " VALUES (:t, 'RT-R2-ORIG', :d, :ts,"
                    "  :ca, 900, FALSE, :b) RETURNING return_id"
                ),
                {"t": t, "d": d_r_orig, "ts": f"{d_r_orig}T10:00:00Z", "ca": c_a, "b": batch},
            ).scalar_one()
            admin_s.execute(
                text(
                    "INSERT INTO std_returns"
                    " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                    "  header_return_amount_cents, is_reversal, batch_id)"
                    " VALUES (:t, 'RT-R2-BASE', :d, :ts,"
                    "  :ca, 900, FALSE, :b)"
                ),
                {"t": t, "d": d_r_base, "ts": f"{d_r_base}T10:00:00Z", "ca": c_a, "b": batch},
            )
            admin_s.execute(
                text(
                    "INSERT INTO std_returns"
                    " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                    "  header_return_amount_cents, is_reversal, original_doc_id, batch_id)"
                    " VALUES (:t, 'RT-R2-REV', :d, :ts,"
                    "  :ca, 900, TRUE, :orig, :b)"
                ),
                {
                    "t": t,
                    "d": d_r_rev,
                    "ts": f"{d_r_rev}T10:00:00Z",
                    "ca": c_a,
                    "orig": ret_orig,
                    "b": batch,
                },
            )
            admin_s.commit()

        # 1) Codex #1：smb_staff 直写 SQL 伪造不存在 ERP 单号 -> BEFORE UPDATE 触发器阻断
        today_iso = today_sh.isoformat()
        with as_role(t, "fin-1", "finance") as s:
            act_fin_a = create_action_from_signal(
                s, t, signal_id=int(sig_fin), card_id="SC-08",
                selected_option="opt_match_unallocated", owner_user_id="fin-1",
                due_date=today_sh + timedelta(days=5), as_of_date=today_sh,
                unlocked_capability_bits=set(),
            )
            with pytest.raises(IntegrityError, match="Level A ERP document"), s.begin_nested():
                s.execute(
                    text(
                        "UPDATE public.act_action_records"
                        " SET status='verified_closed', closed_at=now(), closed_by='fin-1',"
                        "     verification_evidence=CAST(:ev AS jsonb)"
                        " WHERE action_id = :aid"
                    ),
                    {
                        "aid": act_fin_a.action_id,
                        "ev": (
                            '{"erp_doc_nos":["NONEXISTENT-999"],"doc_type":"payment",'
                            f'"verified_at":"{today_iso}",'
                            '"confidence_tier":"level_a_erp_verified"}'
                        ),
                    },
                )
            # Round-3 Codex P1-1a：erp_doc_nos=[null] 绝不可零匹配通过
            with pytest.raises(IntegrityError, match="non-empty strings"), s.begin_nested():
                s.execute(
                    text(
                        "UPDATE public.act_action_records"
                        " SET status='verified_closed', closed_at=now(), closed_by='fin-1',"
                        "     verification_evidence=CAST(:ev AS jsonb)"
                        " WHERE action_id = :aid"
                    ),
                    {
                        "aid": act_fin_a.action_id,
                        "ev": (
                            '{"erp_doc_nos":[null],"doc_type":"sales_order",'
                            f'"verified_at":"{today_iso}",'
                            '"confidence_tier":"level_a_erp_verified"}'
                        ),
                    },
                )
            # Round-3 Fable C P1-1：回拨陈旧 verified_at="2023-01-10" 被服务端时钟窗阻断
            with pytest.raises(IntegrityError, match="server window"), s.begin_nested():
                s.execute(
                    text(
                        "UPDATE public.act_action_records"
                        " SET status='verified_closed', closed_at=now(), closed_by='fin-1',"
                        "     verification_evidence=CAST(:ev AS jsonb)"
                        " WHERE action_id = :aid"
                    ),
                    {
                        "aid": act_fin_a.action_id,
                        "ev": (
                            '{"erp_doc_nos":["SO-2023"],"doc_type":"sales_order",'
                            '"verified_at":"2023-01-10","confidence_tier":"level_a_erp_verified"}'
                        ),
                    },
                )
            # Round-3 Codex P1-1b：smb_staff 直插将官方 SC-08 降级为 C 级 -> BEFORE INSERT 守卫阻断
            with pytest.raises(Exception, match="Level A card contract"), s.begin_nested():
                s.execute(
                    text(
                        "INSERT INTO public.act_action_records"
                        " (tenant_id, signal_id, card_id, selected_option, owner_role,"
                        "  owner_user_id, status, verification_level, due_date)"
                        " VALUES (:t, :sid, 'SC-08', 'opt_match_unallocated', 'finance',"
                        "  'fin-1', 'open', 'C_owner_report', '2026-11-28')"
                    ),
                    {"t": t, "sid": sig_fin},
                )

        # Round-3 Fable C P1-2：scm 不可直插 suppressed 信号，亦不可直写 UPDATE 抑制 S1
        with as_role(t, "scm-1", "scm") as s:
            with pytest.raises(Exception, match="open status"), s.begin_nested():
                s.execute(
                    text(
                        "INSERT INTO public.sig_signal_events"
                        " (tenant_id, dedup_key, signal_code, entity_type, entity_id,"
                        "  severity, title, detail, status, suppressed_until)"
                        " VALUES (:t, 'r3-scm-sup', 'S1', 'product', 'SKU-1',"
                        "  'high', 'x', 'y', 'suppressed', '2099-01-01')"
                    ),
                    {"t": t},
                )
            up_scm_s1 = upsert_signal_event(
                s, t, dedup_key="r3-scm-s1", signal_code="S1", entity_type="product",
                entity_id="SKU-1", severity="high", title="缺货", detail="测试",
            )
            with pytest.raises(Exception, match="not permitted to suppress"), s.begin_nested():
                s.execute(
                    text(
                        "UPDATE public.sig_signal_events"
                        " SET status='suppressed', suppressed_until='2099-01-01'"
                        " WHERE signal_id = :sid"
                    ),
                    {"sid": up_scm_s1.signal_id},
                )

        # 2) Codex #2：smb_sales 即使 SET LOCAL app.role='finance' 也无法探查财务信号行动数
        with as_role(t, "rep-a", "sales") as s:
            s.execute(text("SELECT set_config('app.role', 'finance', true)"))
            with pytest.raises(ProgrammingError), s.begin_nested():
                s.execute(
                    text("SELECT public.fn_count_open_actions_for_signal(:t, :sid)"),
                    {"t": t, "sid": sig_fin},
                )
            with pytest.raises(Exception, match="sales context required"), s.begin_nested():
                s.execute(
                    text("SELECT public.fn_sales_count_open_actions_for_signal(:t, :sid)"),
                    {"t": t, "sid": sig_fin},
                )

        with seed.session() as admin_s2:
            admin_s2.execute(
                text(
                    "INSERT INTO sync_batch_coverage"
                    " (tenant_id, batch_id, domain, business_date, status)"
                    " SELECT :t, :b, 'returns', d::date, 'complete'"
                    " FROM generate_series("
                    "   CAST(:d0 AS date), CAST(:d1 AS date), INTERVAL '1 day'"
                    " ) AS d"
                ),
                {
                    "t": t,
                    "b": batch,
                    "d0": (today_sh - timedelta(days=30)).isoformat(),
                    "d1": today_sh.isoformat(),
                },
            )
            admin_s2.commit()

        # 3) Fable Slice C P1-2：smb_sales 试图把 SC-05 从 B 级降级为 C 级建卡 -> DB 拦截
        with as_role(t, "rep-a", "sales") as s:
            with pytest.raises(Exception, match="strategy card contract"), s.begin_nested():
                s.execute(
                    text(
                        "SELECT fn_sales_create_own_action("
                        " :t, :sid, 'SC-05', 'opt_rep_visit', 'C_owner_report',"
                        " '2026-11-28', :ca)"
                    ),
                    {"t": t, "sid": sig_s5, "ca": c_a},
                )
            # 合法 SC-05（B 级）建卡并在已红冲退货场景下重算 return_count == 0 正常关闭
            act_ok = create_action_from_signal(
                s, t, signal_id=int(sig_s5), card_id="SC-05", selected_option="opt_rep_visit",
                owner_user_id="rep-a", due_date=today_sh + timedelta(days=8), as_of_date=today_sh,
                unlocked_capability_bits={"net_sales_ready", "terminal_baseline"},
            )
            s.commit()
        seed.backdate_action(
            act_ok.action_id,
            f"{(today_sh - timedelta(days=13)).isoformat()}T00:00:00+08:00",
        )
        with as_role(t, "rep-a", "sales") as s:
            # Round-4/5 Codex P1-1：逐键缺失与 JSON null 全矩阵均须被 DB 层拒绝
            bad_b_payloads = [
                # 双缺
                (
                    '{"confidence_tier":"level_b_indirect_observation",'
                    f'"computed_by_server":true,"as_of_date":"{today_iso}",'
                    '"observation_window_days":7,"metric_key":"order_count"}'
                ),
                # 单缺 baseline_value
                (
                    '{"confidence_tier":"level_b_indirect_observation",'
                    f'"computed_by_server":true,"as_of_date":"{today_iso}",'
                    '"observation_window_days":7,"metric_key":"order_count",'
                    '"observed_value":0}'
                ),
                # 单缺 observed_value
                (
                    '{"confidence_tier":"level_b_indirect_observation",'
                    f'"computed_by_server":true,"as_of_date":"{today_iso}",'
                    '"observation_window_days":7,"metric_key":"order_count",'
                    '"baseline_value":0}'
                ),
                # JSON null baseline_value / observed_value / window / confidence_tier
                (
                    '{"confidence_tier":"level_b_indirect_observation",'
                    f'"computed_by_server":true,"as_of_date":"{today_iso}",'
                    '"observation_window_days":7,"metric_key":"order_count",'
                    '"baseline_value":null,"observed_value":0}'
                ),
                (
                    '{"confidence_tier":"level_b_indirect_observation",'
                    f'"computed_by_server":true,"as_of_date":"{today_iso}",'
                    '"observation_window_days":7,"metric_key":"order_count",'
                    '"baseline_value":0,"observed_value":null}'
                ),
                (
                    '{"confidence_tier":"level_b_indirect_observation",'
                    f'"computed_by_server":true,"as_of_date":"{today_iso}",'
                    '"observation_window_days":null,"metric_key":"order_count",'
                    '"baseline_value":0,"observed_value":0}'
                ),
                # 缺 observation_window_days / 缺 confidence_tier / confidence_tier 为 null
                (
                    '{"confidence_tier":"level_b_indirect_observation",'
                    f'"computed_by_server":true,"as_of_date":"{today_iso}",'
                    '"metric_key":"order_count","baseline_value":0,"observed_value":0}'
                ),
                (
                    f'{{"computed_by_server":true,"as_of_date":"{today_iso}",'
                    '"observation_window_days":7,"metric_key":"order_count",'
                    '"baseline_value":0,"observed_value":0}'
                ),
                (
                    '{"confidence_tier":null,'
                    f'"computed_by_server":true,"as_of_date":"{today_iso}",'
                    '"observation_window_days":7,"metric_key":"order_count",'
                    '"baseline_value":0,"observed_value":0}'
                ),
            ]
            for bad_ev in bad_b_payloads:
                with pytest.raises(IntegrityError), s.begin_nested():
                    s.execute(
                        text(
                            "SELECT fn_sales_update_own_action("
                            " :t, :aid, 'verified_closed', CAST(:ev AS jsonb))"
                        ),
                        {"t": t, "aid": act_ok.action_id, "ev": bad_ev},
                    )
            closed_ok = verify_and_close_action(
                s, t, action_id=act_ok.action_id, closed_by="rep-a", as_of_date=today_sh,
                evidence={"metric_key": "return_count", "observation_window_days": 14},
            )
            assert closed_ok.action.verification_evidence["observed_value"] == 0.0

    @pytest.mark.parametrize(
        "anchor_today",
        [
            date(2026, 12, 20),  # 30 天前为 11-20（原跨月边界失火日）
            date(2026, 12, 31),  # 年末边界
            date(2027, 1, 1),    # 跨年首日（30 天前为上年 12-02）
            date(2027, 3, 1),    # 跨平年 2 月首日（30 天前为 01-30）
        ],
    )
    def test_level_a_dynamic_window_cross_day_month_year_determinism(
        self, seed, as_role, anchor_today: date
    ):
        """跨日/跨月/跨年后同一相对夹具确定性回归：精确锁死 T-30 放行、T-31 拒绝与创建日锚点。"""
        from shangmao.actions.loop import _verify_level_a_docs_in_db

        t = seed.tenant_id
        tag = anchor_today.strftime("%Y%m%d")
        with seed.session() as admin_s:
            batch = _seed_batch(admin_s, t, f"roll-{tag}", cutoff_date=anchor_today)
            c1 = _seed_customer_and_assignment(
                admin_s, t, name=f"跨期测试店-{tag}", rep_user_id="rep-a"
            )
            _seed_payment(
                admin_s, t, batch, c1, f"PAY-T30-{tag}", biz_date=anchor_today - timedelta(days=30)
            )
            _seed_payment(
                admin_s, t, batch, c1, f"PAY-T31-{tag}", biz_date=anchor_today - timedelta(days=31)
            )
            _seed_payment(
                admin_s, t, batch, c1, f"PAY-T05-{tag}", biz_date=anchor_today - timedelta(days=5)
            )
            _seed_payment(
                admin_s, t, batch, c1, f"PAY-T01-{tag}", biz_date=anchor_today - timedelta(days=1)
            )
            admin_s.commit()

        created_30d = datetime.combine(
            anchor_today - timedelta(days=30),
            datetime.min.time(),
            tzinfo=ZoneInfo("Asia/Shanghai"),
        )
        created_2d = datetime.combine(
            anchor_today - timedelta(days=2),
            datetime.min.time(),
            tzinfo=ZoneInfo("Asia/Shanghai"),
        )
        with as_role(t, "fin-1", "finance") as s:
            # 恰好第 30 天内单据放行，第 31 天单据拒绝
            ok_30 = _verify_level_a_docs_in_db(
                s,
                t,
                "payment",
                [f"PAY-T30-{tag}"],
                as_of_date=anchor_today,
                entity_type="customer",
                entity_id=str(c1),
                action_created_at=created_30d,
                signal_code="sf_01",
                server_today=anchor_today,
            )
            assert ok_30["verified_count"] == 1
            with pytest.raises(ValueError, match="有效业务日期窗"):
                _verify_level_a_docs_in_db(
                    s,
                    t,
                    "payment",
                    [f"PAY-T31-{tag}"],
                    as_of_date=anchor_today,
                    entity_type="customer",
                    entity_id=str(c1),
                    action_created_at=created_30d,
                    signal_code="sf_01",
                    server_today=anchor_today,
                )
            # 行动创建于 T-2 时，T-5 单据即使在 30 天内也必须拒绝，T-1 单据放行
            with pytest.raises(ValueError, match="有效业务日期窗"):
                _verify_level_a_docs_in_db(
                    s,
                    t,
                    "payment",
                    [f"PAY-T05-{tag}"],
                    as_of_date=anchor_today,
                    entity_type="customer",
                    entity_id=str(c1),
                    action_created_at=created_2d,
                    signal_code="sf_01",
                    server_today=anchor_today,
                )
            ok_1 = _verify_level_a_docs_in_db(
                s,
                t,
                "payment",
                [f"PAY-T01-{tag}"],
                as_of_date=anchor_today,
                entity_type="customer",
                entity_id=str(c1),
                action_created_at=created_2d,
                signal_code="sf_01",
                server_today=anchor_today,
            )
            assert ok_1["verified_count"] == 1
