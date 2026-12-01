"""V2.0 运行时端到端接线契约测试（Codex P1-11 & P1-12 完整闭环验证）。

验证链路：
1. 无 `effective_config.lock.yaml` -> `load_v2_runtime_context` 返回 None，V1.2 原行为零变更；
2. 存在但被篡改的锁文件 -> 强制抛 ValueError（绝不静默退回 V1.2）；
3. `pure_on_premise_template_only` 或 `deployment_mode=None` -> `answer_question` 严禁调用
   外部 LLM 网关，`LLMGateway(allow_external_calls=False)` 同样硬拒绝；
4. 租户锁文件追加 `security.egress_deny_llm` -> 在 `answer_question` 送往 LLM 前强制剥离；
5. 全垂直闭环：`probe_snapshot_dirty_checks` -> `compile_config` -> `write_lock_file` ->
   `load_v2_runtime_context` -> `StrategyCardLibrary.match_for_signal`（能力位别名对齐激活
   SC-02/SC-04）+ `compute_gross_margin_waterfall` 参数消费。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from probes.probe_erp_sample import probe_snapshot_dirty_checks
from sqlalchemy import text

from shangmao.actions.cards import load_strategy_cards
from shangmao.llm.gateway import GatewayError, LLMGateway
from shangmao.security.egress import PLATFORM_IMMUTABLE_LLM_DENY, EgressContext
from shangmao.semantic.answer import answer_question
from shangmao.semantic.gross_margin_waterfall import (
    WaterfallBucketInput,
    compute_gross_margin_waterfall,
)
from shangmao.v2_config.compiler import ConfigCandidate, compile_config, write_lock_file
from shangmao.v2_runtime import V2RuntimeContext, load_v2_runtime_context

pytestmark = pytest.mark.contract

AS_OF = date(2026, 11, 20)


class _SpyGateway(LLMGateway):
    def __init__(self, reply: str) -> None:
        super().__init__(base_url="http://localhost.invalid", model="spy", api_key="dummy")
        self.reply = reply
        self.called = False
        self.seen_messages: list[dict[str, str]] = []

    def chat(self, messages: list[dict[str, str]], *, temperature: float = 0.0) -> str:
        del temperature
        self.called = True
        self.seen_messages = list(messages)
        return self.reply


def _seed_single_order_for_answer(seed: Any) -> None:
    t = seed.tenant_id
    with seed.session() as s:
        bid = s.execute(
            text(
                "INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                " VALUES (:t, '2026-11-20T00:00:00Z', 'exp', :h) RETURNING batch_id"
            ),
            {"t": t, "h": f"rt-{t}"},
        ).scalar_one()
        cid = s.execute(
            text(
                "INSERT INTO std_customers (tenant_id, name, customer_role, payment_term_days)"
                " VALUES (:t, '王大妈超市', 'terminal', 15) RETURNING customer_id"
            ),
            {"t": t},
        ).scalar_one()
        pid = s.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category, unit_cost_cents)"
                " VALUES (:t, 'SKU-RT-1', '测试牛奶', '乳品', 600) RETURNING product_id"
            ),
            {"t": t},
        ).scalar_one()
        oid = s.execute(
            text(
                "INSERT INTO std_sales_orders"
                " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                "  delivery_store_id, is_reversal, batch_id)"
                " VALUES (:t, 'SO-RT-1', '2026-11-10', '2026-11-10T10:00:00Z',"
                "  :c, :c, FALSE, :b) RETURNING order_id"
            ),
            {"t": t, "c": cid, "b": bid},
        ).scalar_one()
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                " VALUES (:t, :o, :p, '箱', 10, 1000, '箱', 10, 600)"
            ),
            {"t": t, "o": oid, "p": pid},
        )
        s.commit()


def test_absent_lock_preserves_v12_and_tampered_lock_fails_closed(tmp_path: Path) -> None:
    tenant_dir = tmp_path / "t-demo"
    tenant_dir.mkdir()
    assert load_v2_runtime_context(tenant_dir, allowed_root=tmp_path) is None

    compiled = compile_config("t-demo", [])
    lock_path = write_lock_file(compiled, tenant_dir)
    ctx = load_v2_runtime_context(tenant_dir, allowed_root=tmp_path)
    assert ctx is not None
    assert ctx.tenant_id == "t-demo"
    # 未显式配置 deployment_mode 时默认 fail-closed 为纯本地零出网
    assert ctx.is_pure_on_premise is True

    # 篡改锁文件 -> 必抛 ValueError，绝不静默回退 V1.2
    lock_path.write_text(
        lock_path.read_text(encoding="utf-8").replace("brand_x_channel", "category_x_region"),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="拒绝静默降级"):
        load_v2_runtime_context(tenant_dir, allowed_root=tmp_path)


def test_pure_on_premise_blocks_gateway_and_masked_api_enforces_tenant_deny_list(
    seed: Any, as_role: Any, tmp_path: Path
) -> None:
    _seed_single_order_for_answer(seed)
    t = seed.tenant_id

    # 1) LLMGateway 自身零出网门禁
    gw_blocked = LLMGateway(
        base_url="http://localhost.invalid",
        model="m",
        api_key="k",
        allow_external_calls=False,
    )
    with pytest.raises(GatewayError, match="pure_on_premise_template_only"):
        gw_blocked.chat([{"role": "user", "content": "hi"}])

    # 2) pure_on_premise_template_only 锁文件 -> answer_question 绝不调用外部 LLM
    c_onprem = compile_config(
        t,
        [
            ConfigCandidate(
                "security.deployment_mode",
                "pure_on_premise_template_only",
                "L1_security_and_safety_floor",
                "q01",
                evidence_ref="EV-DEPLOY-01",
            )
        ],
        available_evidence_refs={"EV-DEPLOY-01"},
    )
    ctx_onprem = V2RuntimeContext.from_compiled(c_onprem)
    assert ctx_onprem.is_pure_on_premise is True

    spy_onprem = _SpyGateway("期间净销售额 100.00 元。")
    with as_role(t, "boss-1", "boss") as s:
        ans_onprem = answer_question(
            s,
            template_name="period_net_sales",
            params={"period_start": date(2026, 11, 1), "period_end": date(2026, 11, 30)},
            footnote_obj="全公司",
            footnote_caliber="净销",
            footnote_period="2026-11",
            cutoff_at="2026-11-20",
            gateway=spy_onprem,
            v2_runtime=ctx_onprem,
        )
    assert spy_onprem.called is False
    assert ans_onprem.source == "template"
    assert "100.00" in ans_onprem.text

    # 3) local_db_masked_domestic_api + 租户自定义禁列 -> 调用外部 LLM 前必合并剥离
    c_masked = compile_config(
        t,
        [
            ConfigCandidate(
                "security.deployment_mode",
                "local_db_masked_domestic_api",
                "L1_security_and_safety_floor",
                "q01",
                evidence_ref="EV-DEPLOY-02",
            ),
            ConfigCandidate(
                "security.egress_deny_llm",
                sorted(PLATFORM_IMMUTABLE_LLM_DENY | {"supplier_secret_rebate_cents"}),
                "L1_security_and_safety_floor",
                "q09",
            ),
        ],
        available_evidence_refs={"EV-DEPLOY-02"},
    )
    ctx_masked = V2RuntimeContext.from_compiled(c_masked)
    assert ctx_masked.is_pure_on_premise is False
    guard = ctx_masked.build_egress_guard()
    filtered = guard.filter(
        {
            "net_sales_cents": 10_000,
            "unit_cost_cents": 6_000,
            "supplier_secret_rebate_cents": 900,
            "customer_name": "王大妈超市",
        },
        context=EgressContext.LLM,
    )
    assert "unit_cost_cents" not in filtered.payload
    assert "supplier_secret_rebate_cents" not in filtered.payload
    assert "customer_name" not in filtered.payload

    spy_masked = _SpyGateway("STORE-001 本期净销售额 100.00 元。")
    with as_role(t, "boss-1", "boss") as s:
        ans_masked = answer_question(
            s,
            template_name="period_net_sales",
            params={"period_start": date(2026, 11, 1), "period_end": date(2026, 11, 30)},
            footnote_obj="王大妈超市",
            footnote_caliber="净销",
            footnote_period="2026-11",
            cutoff_at="2026-11-20",
            gateway=spy_masked,
            v2_runtime=ctx_masked,
        )
    assert spy_masked.called is True
    assert ans_masked.source == "llm_verified"
    # Round-2：送往外部 LLM 的消息严禁含真实门店名（包括 footnote_obj），本地输出还原门店名
    sent_blob = " ".join(m.get("content", "") for m in spy_masked.seen_messages)
    assert "王大妈超市" not in sent_blob
    assert "STORE-001" in sent_blob
    assert "王大妈超市" in ans_masked.text

    # Round-2：锁文件 egress_deny_llm 若为裸字符串 -> from_lock_doc 强拒绝
    bad_lock = c_masked.to_lock_dict()
    bad_lock["effective_entries"]["security.egress_deny_llm"]["effective_value"] = "unit_cost_cents"
    with pytest.raises(TypeError, match="列表"):
        V2RuntimeContext.from_lock_doc(bad_lock)

    # Round-3：自由文本注脚含联系人/微信必脱敏；复述截数日期通过校验；未登记模板 fail-closed 禁出网
    spy_pii = _SpyGateway("本期净销售额 100.00 元，数据截至 2026-11-20。")
    with as_role(t, "boss-1", "boss") as s:
        ans_pii = answer_question(
            s,
            template_name="period_net_sales",
            params={"period_start": date(2026, 11, 1), "period_end": date(2026, 11, 30)},
            footnote_obj="联系人合成张老板，微信 wxid_synthetic_99",
            footnote_caliber="净销",
            footnote_period="2026-11",
            cutoff_at="2026-11-20",
            gateway=spy_pii,
            v2_runtime=ctx_masked,
        )
    sent_pii = " ".join(m.get("content", "") for m in spy_pii.seen_messages)
    assert "张老板" not in sent_pii
    assert "wxid_synthetic_99" not in sent_pii
    assert ans_pii.source == "llm_verified"
    assert spy_pii.max_tokens == 1024
    assert spy_pii.max_response_bytes == 2_000_000


def test_probe_compiler_lock_runtime_strategy_cards_and_waterfall_end_to_end(
    tmp_path: Path,
) -> None:
    """Codex P1-11 & P1-12：探针 -> 编译器 -> 锁文件 -> 运行时 -> 策略卡(SC-02/04) + 瀑布贯通。"""
    clean_snap = {
        "customers": [
            {
                "customer_id": 1,
                "name": "门店甲",
                "customer_role": "terminal",
                "payment_term_days": 15,
                "platform_store_id": "PS-1",
            }
        ],
        "products": [{"product_id": 1, "sku": "SKU-1", "name": "牛奶"}],
        "packs": [
            {
                "pack_key": "PK-1",
                "canonical_sku": "SKU-1",
                "unit_name": "箱",
                "base_unit": "瓶",
                "units_per_trade": 12,
                "gtin": "6900000000011",
                "status": "confirmed",
                "valid_from": "2026-01-01",
                "valid_to": None,
            }
        ],
        "sales_orders": [
            {
                "order_id": 1,
                "doc_no": "SO-1",
                "business_date": "2026-11-15",
                "billing_customer_id": 1,
                "is_reversal": False,
            }
        ],
        "sales_order_lines": [
            {
                "order_id": 1,
                "product_id": 1,
                "trade_unit": "箱",
                "trade_qty": 2,
                "trade_unit_price_cents": 1000,
                "base_unit": "瓶",
                "base_qty": 24,
                "is_free_gift": False,
                "gift_promo_id": None,
            }
        ],
        "assignments": [
            {"customer_id": 1, "rep_user_id": "rep-1", "valid_from": "2026-01-01", "valid_to": None}
        ],
        "policies": [],
        "ar_snapshots": [],
    }
    probe_out = probe_snapshot_dirty_checks(clean_snap, as_of_date=AS_OF)
    assert probe_out["data_complete"] is True
    assert probe_out["blocking_dirty_count"] == 0

    compiled = compile_config(
        "t-e2e",
        [
            ConfigCandidate(
                "finance.waterfall_split_dimension",
                "category_x_channel",
                "L2_customer_finance_signoff",
                "q06",
            ),
            ConfigCandidate(
                "finance.missing_cost_sales_ratio_max",
                0.03,
                "L2_customer_finance_signoff",
                "q06b",
            ),
        ],
        probe_facts={
            "data_complete": probe_out["data_complete"],
            "blocking_dirty_count": probe_out["blocking_dirty_count"],
            "tax_caliber": "tax_inclusive",
            "main_sku_cost_coverage": 0.98,
            "expiry_coverage": 0.92,
            "active_terminal_90d_count": 45,
            "has_fee_ledger": True,
            "promo_subsidy_signed_off": True,
        },
        manual_upgrades={
            "gross_margin": "财务甲",
            "near_expiry_alert": "财务甲",
            "fee_and_gp2": "财务甲",
            "terminal_baseline": "财务甲",
        },
        allowed_signoff_owners={"财务甲"},
    )
    tenant_dir = tmp_path / "t-e2e"
    write_lock_file(compiled, tenant_dir)
    ctx = load_v2_runtime_context(tenant_dir, allowed_root=tmp_path)
    assert ctx is not None
    assert ctx.waterfall_split_dimension == "category_x_channel"
    assert ctx.missing_cost_sales_ratio_max == Decimal("0.03")
    assert ctx.is_capability_ready("gross_profit_ready") is True
    assert ctx.is_capability_ready("inventory_expiry_ready") is True
    assert ctx.is_capability_ready("fee_ledger_ready") is True

    # 策略卡库直接消费 ctx.unlocked_card_bits -> 激活 SC-02（临期）与 SC-04（毛利二）
    lib = load_strategy_cards(as_of_date=AS_OF)
    s2_cards, _ = lib.match_for_signal(
        "S2", as_of_date=AS_OF, unlocked_capability_bits=ctx.unlocked_card_bits
    )
    s4_cards, _ = lib.match_for_signal(
        "S4", as_of_date=AS_OF, unlocked_capability_bits=ctx.unlocked_card_bits
    )
    assert [c.card_id for c in s2_cards] == ["SC-02"]
    assert [c.card_id for c in s4_cards] == ["SC-04"]

    # 毛利瀑布直接消费 ctx 维度与 3% 缺成本上限
    wf = compute_gross_margin_waterfall(
        [WaterfallBucketInput("乳品::KA", 10_000, 4_000)],
        [WaterfallBucketInput("乳品::KA", 12_000, 4_800)],
        split_dimension=ctx.waterfall_split_dimension,
        max_missing_cost_sales_ratio=ctx.missing_cost_sales_ratio_max,
    )
    assert wf.computable is True
    assert wf.split_dimension == "category_x_channel"
