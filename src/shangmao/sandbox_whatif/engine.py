"""V2-WO-08 历史账套 What-If 三档情景敏感度试算引擎（零写回 + Verifier 2.0 强校验）。

严格遵守 V2.0 规划 §6.2 与 AGENTS.md 红线：
1. 仅限 `boss` / `finance`（由 `sandbox_whatif.guard` 双重硬锁 + PG `transaction_read_only=on`）；
2. 严禁给出单点“伪预测”：价格调整、买赠比例、促销投入或提成变动必须同时输出
   「保守（conservative）/ 基准（base）/ 乐观（optimistic）」三档销量弹性情景矩阵；
3. 全部金额一律整数分（int）+ 精确 Decimal，零 float 算钱；缺有效成本行占比超 5% 立即锁定拒算；
4. 结果固定携带 `is_simulation=True` 与 `[沙盘试算｜未生效｜未写回系统]` 强标识，
   渲染文本经 `Verifier 2.0` (`verify_text`) 自检通过才允许返回。
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.llm.verifier import verify_text
from shangmao.reconcile.cost_evidence import COSTED_SALES_LINES_SQL
from shangmao.sandbox_whatif.guard import (
    SANDBOX_MANDATORY_BANNER,
    assert_transaction_read_only,
    require_sandbox_rls_readonly,
)

_MONTH_RE = re.compile(r"^\d{4}-(?:0[1-9]|1[0-2])$")
_HARD_MAX_MISSING_COST_RATIO = Decimal("0.05")


def _require_decimal(value: Decimal | int | str, name: str) -> Decimal:
    if isinstance(value, (bool, float)):
        raise ValueError(f"{name} 禁止 float/bool，请使用 Decimal 或 int")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{name} 不是合法 Decimal: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"{name} 不能为 NaN 或 Inf")
    return dec


def _round_cents(value: Decimal) -> int:
    if not value.is_finite():
        raise ValueError(f"金额 Decimal 非有限值: {value!r}")
    with localcontext() as ctx:
        ctx.prec = 28
        return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _fmt_yuan(cents: int) -> str:
    """精确整数分转元字符串（纯 Decimal 零 float 精度漂移）。"""
    with localcontext() as ctx:
        ctx.prec = 28
        val = (Decimal(cents) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return f"{val:.2f}"


@dataclass(frozen=True)
class WhatIfLevers:
    """沙盘调参杠杆（全整数基点/分/精确 Decimal，零 float）。"""

    price_change_bps: int = 0  # 如 -300 表示降价 3.00%，+200 表示涨价 2.00%
    free_gift_ratio: Decimal = Decimal("0")  # 如 0.10 表示买 10 赠 1（额外赠品成本占原成本 10%）
    extra_promo_fee_cents: int = 0  # 额外促销费用（整数分，>= 0）
    commission_delta_bps: int = 0  # 业务提成变动基点（相对于模拟净销售额）
    volume_grid_bps: tuple[int, int, int] = (-1000, 0, 1000)  # 保守 -10% / 基准 0% / 乐观 +10%

    def __post_init__(self) -> None:
        if (
            isinstance(self.price_change_bps, bool)
            or not isinstance(self.price_change_bps, int)
            or not (-5000 <= self.price_change_bps <= 5000)
        ):
            raise ValueError("price_change_bps 必须是 -5000..5000 之间的整数基点（±50%）")
        g_ratio = _require_decimal(self.free_gift_ratio, "free_gift_ratio")
        if g_ratio < Decimal("0") or g_ratio > Decimal("0.50"):
            raise ValueError("free_gift_ratio 必须位于 [0, 0.50] 之间")
        if (
            isinstance(self.extra_promo_fee_cents, bool)
            or not isinstance(self.extra_promo_fee_cents, int)
            or self.extra_promo_fee_cents < 0
        ):
            raise ValueError("extra_promo_fee_cents 必须是非负整数分")
        if (
            isinstance(self.commission_delta_bps, bool)
            or not isinstance(self.commission_delta_bps, int)
            or not (-2000 <= self.commission_delta_bps <= 2000)
        ):
            raise ValueError("commission_delta_bps 必须是 -2000..2000 之间的整数基点")
        if len(self.volume_grid_bps) != 3 or any(
            isinstance(v, bool) or not isinstance(v, int) or not (-5000 <= v <= 10000)
            for v in self.volume_grid_bps
        ):
            raise ValueError("volume_grid_bps 必须是 3 个 -5000..10000 之间的整数基点")
        v1, v2, v3 = self.volume_grid_bps
        if not (v1 < v2 < v3):
            raise ValueError(
                f"volume_grid_bps 必须严格递增（保守 < 基准 < 乐观），收到 {self.volume_grid_bps}"
            )


@dataclass(frozen=True)
class WhatIfScenarioRow:
    """三档情景敏感度矩阵中的单档试算结果。"""

    scenario_id: str  # "conservative" | "base" | "optimistic"
    scenario_label: str
    volume_change_bps: int
    simulated_sales_cents: int
    simulated_cost_cents: int
    simulated_gift_cost_cents: int
    simulated_extra_promo_fee_cents: int
    simulated_commission_delta_cents: int
    simulated_net_margin_cents: int
    delta_margin_vs_baseline_cents: int
    simulated_margin_rate: Decimal | None


@dataclass(frozen=True)
class WhatIfSandboxReport:
    """历史账套 What-If 试算报告（强带 is_simulation=True 与 Verifier 2.0 核验结果）。"""

    is_simulation: bool
    simulation_banner: str
    tenant_id: str
    period: str
    scope_label: str
    computable: bool
    status: str  # "simulated" | "locked_missing_cost" | "locked_empty_period"
    baseline_sales_cents: int
    baseline_cost_cents: int
    baseline_gross_margin_cents: int
    baseline_margin_rate: Decimal | None
    missing_cost_line_count: int
    missing_cost_sales_ratio: Decimal | None
    levers: WhatIfLevers
    scenarios: tuple[WhatIfScenarioRow, ...]
    summary_text: str
    verifier_ok: bool
    verifier_violations: tuple[dict[str, str], ...]
    disclosures: tuple[str, ...]

    def to_verifier_tool_payload(self) -> dict[str, Any]:
        """构造供 Verifier 2.0 溯源核验的结构化工具载荷（强制含 is_simulation=True）。"""
        return {
            "is_simulation": True,
            "simulation_banner": self.simulation_banner,
            "period": self.period,
            "baseline_sales_cents": self.baseline_sales_cents,
            "baseline_cost_cents": self.baseline_cost_cents,
            "baseline_gross_margin_cents": self.baseline_gross_margin_cents,
            "missing_cost_line_count": self.missing_cost_line_count,
            "scenarios": [
                {
                    "scenario_id": sc.scenario_id,
                    "simulated_sales_cents": sc.simulated_sales_cents,
                    "simulated_cost_cents": sc.simulated_cost_cents,
                    "simulated_net_margin_cents": sc.simulated_net_margin_cents,
                    "delta_margin_vs_baseline_cents": sc.delta_margin_vs_baseline_cents,
                }
                for sc in self.scenarios
            ],
        }


def render_whatif_summary(report: WhatIfSandboxReport) -> str:
    """生成带不可移除沙盘横幅的确定性摘要（全部金额纯 Decimal 渲染，100% 过 Verifier 2.0）。"""
    if not report.computable:
        if report.status == "locked_empty_period":
            return (
                f"{SANDBOX_MANDATORY_BANNER} 期间 {report.period} 试算已锁定"
                f"（状态 {report.status}，当期无有效正向净销售额或净成本），"
                "绝不在空基期或负基期上生成伪预测。"
            )
        return (
            f"{SANDBOX_MANDATORY_BANNER} 期间 {report.period} 试算已锁定"
            f"（状态 {report.status}，缺有效成本行 {report.missing_cost_line_count} 行），"
            "绝不基于缺成本数据做伪预测。"
        )
    parts = [
        f"{SANDBOX_MANDATORY_BANNER} 基于 {report.period} 历史只读快照（未写回任何业务表）：",
        f"基期净销售 {_fmt_yuan(report.baseline_sales_cents)} 元，"
        f"基期成本 {_fmt_yuan(report.baseline_cost_cents)} 元，"
        f"基期毛利 {_fmt_yuan(report.baseline_gross_margin_cents)} 元。",
    ]
    for sc in report.scenarios:
        parts.append(
            f"{sc.scenario_label}情景：试算净销售 {_fmt_yuan(sc.simulated_sales_cents)} 元，"
            f"试算净毛利 {_fmt_yuan(sc.simulated_net_margin_cents)} 元"
            f"（较基期变动 {_fmt_yuan(sc.delta_margin_vs_baseline_cents)} 元）。"
        )
    return " ".join(parts)


def run_whatif_simulation_pure(
    *,
    tenant_id: str,
    period: str,
    baseline_sales_cents: int,
    baseline_cost_cents: int,
    levers: WhatIfLevers,
    scope_label: str = "全账套可比有成本销售",
    missing_cost_line_count: int = 0,
    missing_cost_sales_ratio: Decimal | None = None,
    max_missing_cost_ratio: Decimal = _HARD_MAX_MISSING_COST_RATIO,
) -> WhatIfSandboxReport:
    """纯确定性三档情景敏感度计算，强制经 Verifier 2.0 校验试算标识与全部数字。"""
    if (
        isinstance(baseline_sales_cents, bool)
        or not isinstance(baseline_sales_cents, int)
        or baseline_sales_cents < 0
    ):
        raise ValueError("baseline_sales_cents 必须是非负整数分")
    if (
        isinstance(baseline_cost_cents, bool)
        or not isinstance(baseline_cost_cents, int)
        or baseline_cost_cents < 0
    ):
        raise ValueError("baseline_cost_cents 必须是非负整数分")

    disclosures: list[str] = [
        f"{SANDBOX_MANDATORY_BANNER} 本模块仅做历史快照只读敏感度试算，"
        "绝不修改数据库，不构成单点预测"
    ]
    base_margin = baseline_sales_cents - baseline_cost_cents
    with localcontext() as ctx:
        ctx.prec = 28
        base_rate = (
            (Decimal(base_margin) / Decimal(baseline_sales_cents)).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
            if (baseline_sales_cents > 0 and baseline_cost_cents > 0)
            else None
        )

    eff_max_ratio = min(max_missing_cost_ratio, _HARD_MAX_MISSING_COST_RATIO)
    missing_ratio_unknown = missing_cost_line_count > 0 and missing_cost_sales_ratio is None
    missing_cost_breached = bool(
        missing_ratio_unknown
        or (missing_cost_sales_ratio is not None and missing_cost_sales_ratio > eff_max_ratio)
        or (missing_cost_line_count > 0 and (baseline_sales_cents <= 0 or baseline_cost_cents <= 0))
    )
    if missing_cost_breached:
        reason_disc = (
            f"存在 {missing_cost_line_count} 行/张缺成本或零明细单据（含赠品/退货/无行确认单），"
            "按 Fail-Closed 原则试算已锁定"
            if (missing_ratio_unknown or baseline_sales_cents <= 0 or baseline_cost_cents <= 0)
            else f"历史期间缺有效成本销售额占比 {missing_cost_sales_ratio:.2%} > 上限 "
            f"{eff_max_ratio:.2%}，试算已锁定"
        )
        locked_rep = WhatIfSandboxReport(
            is_simulation=True,
            simulation_banner=SANDBOX_MANDATORY_BANNER,
            tenant_id=tenant_id,
            period=period,
            scope_label=scope_label,
            computable=False,
            status="locked_missing_cost",
            baseline_sales_cents=baseline_sales_cents,
            baseline_cost_cents=baseline_cost_cents,
            baseline_gross_margin_cents=base_margin,
            baseline_margin_rate=base_rate,
            missing_cost_line_count=missing_cost_line_count,
            missing_cost_sales_ratio=missing_cost_sales_ratio,
            levers=levers,
            scenarios=(),
            summary_text="",
            verifier_ok=True,
            verifier_violations=(),
            disclosures=(*disclosures, reason_disc),
        )
        summary = render_whatif_summary(locked_rep)
        v_res = verify_text(summary, [locked_rep.to_verifier_tool_payload()])
        return WhatIfSandboxReport(
            **{
                **locked_rep.__dict__,
                "summary_text": summary,
                "verifier_ok": v_res.ok,
                "verifier_violations": tuple(v_res.violations),
            }
        )

    if baseline_sales_cents <= 0 or baseline_cost_cents <= 0:
        empty_reason = (
            "所选历史期间净成本非正（退货成本大于或等于销售成本），无法计算真实毛利率，试算已锁定"
            if (baseline_sales_cents > 0 and baseline_cost_cents <= 0)
            else "所选历史期间无有效有成本销售额，试算已锁定"
        )
        locked_rep = WhatIfSandboxReport(
            is_simulation=True,
            simulation_banner=SANDBOX_MANDATORY_BANNER,
            tenant_id=tenant_id,
            period=period,
            scope_label=scope_label,
            computable=False,
            status="locked_empty_period",
            baseline_sales_cents=baseline_sales_cents,
            baseline_cost_cents=baseline_cost_cents,
            baseline_gross_margin_cents=base_margin,
            baseline_margin_rate=None,
            missing_cost_line_count=missing_cost_line_count,
            missing_cost_sales_ratio=missing_cost_sales_ratio,
            levers=levers,
            scenarios=(),
            summary_text="",
            verifier_ok=True,
            verifier_violations=(),
            disclosures=(*disclosures, empty_reason),
        )
        summary = render_whatif_summary(locked_rep)
        v_res = verify_text(summary, [locked_rep.to_verifier_tool_payload()])
        return WhatIfSandboxReport(
            **{
                **locked_rep.__dict__,
                "summary_text": summary,
                "verifier_ok": v_res.ok,
                "verifier_violations": tuple(v_res.violations),
            }
        )

    price_factor = Decimal("1") + Decimal(levers.price_change_bps) / Decimal("10000")
    comm_rate = Decimal(levers.commission_delta_bps) / Decimal("10000")
    grid_meta = (
        ("conservative", "保守", levers.volume_grid_bps[0]),
        ("base", "基准", levers.volume_grid_bps[1]),
        ("optimistic", "乐观", levers.volume_grid_bps[2]),
    )
    rows: list[WhatIfScenarioRow] = []
    with localcontext() as ctx:
        ctx.prec = 28
        for sid, slabel, vol_bps in grid_meta:
            vol_factor = Decimal("1") + Decimal(vol_bps) / Decimal("10000")
            sim_sales = _round_cents(Decimal(baseline_sales_cents) * vol_factor * price_factor)
            sim_base_cost = _round_cents(Decimal(baseline_cost_cents) * vol_factor)
            sim_gift_cost = _round_cents(Decimal(sim_base_cost) * levers.free_gift_ratio)
            sim_comm_delta = _round_cents(Decimal(sim_sales) * comm_rate)
            sim_net_margin = (
                sim_sales
                - sim_base_cost
                - sim_gift_cost
                - levers.extra_promo_fee_cents
                - sim_comm_delta
            )
            sim_rate = (
                (Decimal(sim_net_margin) / Decimal(sim_sales)).quantize(
                    Decimal("0.0001"), rounding=ROUND_HALF_UP
                )
                if sim_sales > 0
                else None
            )
            rows.append(
                WhatIfScenarioRow(
                    scenario_id=sid,
                    scenario_label=slabel,
                    volume_change_bps=vol_bps,
                    simulated_sales_cents=sim_sales,
                    simulated_cost_cents=sim_base_cost,
                    simulated_gift_cost_cents=sim_gift_cost,
                    simulated_extra_promo_fee_cents=levers.extra_promo_fee_cents,
                    simulated_commission_delta_cents=sim_comm_delta,
                    simulated_net_margin_cents=sim_net_margin,
                    delta_margin_vs_baseline_cents=sim_net_margin - base_margin,
                    simulated_margin_rate=sim_rate,
                )
            )

    if missing_cost_line_count > 0:
        disclosures.append(
            f"已剔除 {missing_cost_line_count} 行缺有效成本明细，仅对有可靠成本的可比销售行试算"
        )

    draft = WhatIfSandboxReport(
        is_simulation=True,
        simulation_banner=SANDBOX_MANDATORY_BANNER,
        tenant_id=tenant_id,
        period=period,
        scope_label=scope_label,
        computable=True,
        status="simulated",
        baseline_sales_cents=baseline_sales_cents,
        baseline_cost_cents=baseline_cost_cents,
        baseline_gross_margin_cents=base_margin,
        baseline_margin_rate=base_rate,
        missing_cost_line_count=missing_cost_line_count,
        missing_cost_sales_ratio=missing_cost_sales_ratio,
        levers=levers,
        scenarios=tuple(rows),
        summary_text="",
        verifier_ok=False,
        verifier_violations=(),
        disclosures=tuple(disclosures),
    )
    summary = render_whatif_summary(draft)
    v_res = verify_text(summary, [draft.to_verifier_tool_payload()])
    if not v_res.ok:
        # Fail-Closed：Verifier 2.0 校验不通过绝不输出未核验摘要与可计算状态
        return WhatIfSandboxReport(
            **{
                **draft.__dict__,
                "computable": False,
                "status": "blocked_verifier_failed",
                "scenarios": (),
                "summary_text": f"{SANDBOX_MANDATORY_BANNER} Verifier 2.0 校验未通过，已阻断输出。",
                "verifier_ok": False,
                "verifier_violations": tuple(v_res.violations),
                "disclosures": (
                    *draft.disclosures,
                    f"Verifier 2.0 拦截 {len(v_res.violations)} 项异常，已阻断沙盘试算输出",
                ),
            }
        )
    return WhatIfSandboxReport(
        **{
            **draft.__dict__,
            "summary_text": summary,
            "verifier_ok": True,
            "verifier_violations": (),
        }
    )


def run_historical_whatif_sandbox(
    session: Session,
    tenant_id: str,
    *,
    period: str,
    levers: WhatIfLevers,
    brand_or_category: str | None = None,
    max_missing_cost_ratio: Decimal = _HARD_MAX_MISSING_COST_RATIO,
) -> WhatIfSandboxReport:
    """在 PG 内核只读事务与 boss/finance L1 角色锁下，对历史月度净账套执行三档 What-If 试算。

    严格口径：仅纳入已确认（confirmed）且未被红冲的销售 − 已确认且未被红冲的退货（含原单成本冲回），
    并将赠品缺成本行及无原单成本的退货行一并计入缺成本完备性门禁（绝不静默虚增毛利）。
    """
    t_id, _role, _user = require_sandbox_rls_readonly(session, tenant_id)
    if not _MONTH_RE.fullmatch(period):
        raise ValueError(f"period 必须为严格 YYYY-MM 格式，收到 {period!r}")

    year, month = int(period[:4]), int(period[5:7])
    start_dt = date(year, month, 1)
    end_next_dt = date(year, month, calendar.monthrange(year, month)[1]) + timedelta(days=1)

    scope_sql = ""
    params: dict[str, Any] = {"t": t_id, "s": start_dt, "e_next": end_next_dt}
    scope_label = "全账套已确认净销售（扣退货，有可靠成本）"
    if brand_or_category is not None and brand_or_category.strip():
        clean_scope = brand_or_category.strip()
        clean_low = clean_scope.lower()
        scope_sql = (
            " AND (p.base_category = :cat"
            " OR EXISTS (SELECT 1 FROM unnest(COALESCE(p.attr_tags, ARRAY[]::text[])) AS tg"
            "            WHERE lower(tg) = ANY(CAST(:brand_tags AS text[]))))"
        )
        params["cat"] = clean_scope
        params["brand_tags"] = [
            clean_low,
            f"brand:{clean_low}",
            f"brand={clean_low}",
            f"品牌:{clean_low}",
            f"品牌={clean_low}",
            f"品牌：{clean_low}",
        ]
        scope_label = f"品类/品牌 {clean_scope}（已确认净销售，扣退货，有可靠成本）"

    # 1) 已确认有效销售（带符号逐行聚合：部分红冲按净额留存、全额红冲归零；
    #    行成本缺失回退主档成本；赠品/零价行缺成本锁定）
    sales_eff_cost = (
        "(CASE WHEN NULLIF(l.cost_amount_cents, 0) IS NOT NULL AND l.base_qty > 0"
        " THEN l.cost_amount_cents::numeric / l.base_qty"
        " ELSE NULLIF(l.unit_cost_cents, 0) END)"
    )
    sales_sign = "CASE WHEN COALESCE(o.is_reversal, FALSE) THEN -1 ELSE 1 END"
    sales_missing = f"({sales_eff_cost} IS NULL OR {sales_eff_cost} <= 0)"
    sales_row = session.execute(
        text(
            "SELECT "
            f"  COALESCE(SUM(CASE WHEN {sales_eff_cost} IS NOT NULL AND {sales_eff_cost} > 0 "
            "    AND COALESCE(l.is_free_gift, FALSE) = FALSE "
            f"    THEN {sales_sign} * (l.trade_qty * l.trade_unit_price_cents) ELSE 0 END), 0), "
            f"  COALESCE(SUM(CASE WHEN {sales_eff_cost} IS NOT NULL AND {sales_eff_cost} > 0 "
            f"    THEN {sales_sign} * (l.base_qty * {sales_eff_cost}) ELSE 0 END), 0), "
            f"  COALESCE(SUM(CASE WHEN {sales_missing} THEN 1 ELSE 0 END), 0), "
            f"  COALESCE(SUM(CASE WHEN {sales_missing} "
            "    AND (COALESCE(l.is_free_gift, FALSE) = TRUE "
            "         OR l.trade_unit_price_cents <= 0) THEN 1 ELSE 0 END), 0), "
            "  COALESCE(SUM(CASE WHEN COALESCE(l.is_free_gift, FALSE) = FALSE "
            "    AND l.trade_unit_price_cents > 0 "
            f"    AND {sales_missing} "
            "    THEN ABS(l.trade_qty * l.trade_unit_price_cents) ELSE 0 END), 0), "
            "  COALESCE(SUM(CASE WHEN COALESCE(l.is_free_gift, FALSE) = FALSE "
            f"    THEN {sales_sign} * (l.trade_qty * l.trade_unit_price_cents) ELSE 0 END), 0) "
            f"FROM {COSTED_SALES_LINES_SQL} l "
            "JOIN std_sales_orders o ON o.order_id = l.order_id AND o.tenant_id = :t "
            "LEFT JOIN std_products p ON p.product_id = l.product_id AND p.tenant_id = :t "
            "WHERE l.tenant_id = :t AND o.order_status = 'confirmed' "
            "  AND o.business_date >= :s AND o.business_date < :e_next "
            "  AND NOT (COALESCE(o.is_reversal, FALSE) = FALSE AND EXISTS ("
            "    SELECT 1 FROM std_sales_orders rev0 "
            "    WHERE rev0.tenant_id = o.tenant_id AND rev0.is_reversal = TRUE "
            "      AND rev0.order_status = 'confirmed' "
            "      AND rev0.original_doc_id = o.order_id "
            "      AND rev0.business_date >= :s AND rev0.business_date < :e_next "
            "      AND NOT EXISTS ("
            "        SELECT 1 FROM std_sales_order_lines x "
            "        WHERE x.order_id = rev0.order_id AND x.tenant_id = o.tenant_id"
            "      )"
            "  ))"
            f"{scope_sql}"
        ),
        params,
    ).one()

    # 2) 已确认有效客户退货（赠品退回收入计0、成本照常冲回；
    #    无原单成本凭据的退货统一置 NULL 进缺成本锁，严禁拿当前产品主档成本兜底）
    ret_eff_cost = (
        "CASE WHEN rl.source_line_id IS NOT NULL THEN "
        "(CASE WHEN NULLIF(src.cost_amount_cents, 0) IS NOT NULL AND src.base_qty > 0"
        " THEN src.cost_amount_cents::numeric / src.base_qty"
        " ELSE src.unit_cost_cents END) "
        "ELSE NULL END"
    )
    ret_sign = "CASE WHEN COALESCE(r.is_reversal, FALSE) THEN -1 ELSE 1 END"
    ret_missing = f"(({ret_eff_cost}) IS NULL OR ({ret_eff_cost}) <= 0)"
    ret_row = session.execute(
        text(
            "SELECT "
            f"  COALESCE(SUM(CASE WHEN ({ret_eff_cost}) IS NOT NULL AND ({ret_eff_cost}) > 0 "
            "    AND COALESCE(rl.is_free_gift, FALSE) = FALSE "
            f"    THEN {ret_sign} * (rl.trade_qty * rl.trade_unit_price_cents) ELSE 0 END), 0), "
            f"  COALESCE(SUM(CASE WHEN ({ret_eff_cost}) IS NOT NULL AND ({ret_eff_cost}) > 0 "
            f"    THEN {ret_sign} * (rl.base_qty * ({ret_eff_cost})) ELSE 0 END), 0), "
            f"  COALESCE(SUM(CASE WHEN {ret_missing} THEN 1 ELSE 0 END), 0) "
            "FROM std_return_lines rl "
            "JOIN std_returns r ON r.return_id = rl.return_id AND r.tenant_id = :t "
            f"LEFT JOIN {COSTED_SALES_LINES_SQL} src "
            "  ON src.line_id = rl.source_line_id AND src.tenant_id = :t "
            "LEFT JOIN std_products p ON p.product_id = rl.product_id AND p.tenant_id = :t "
            "WHERE rl.tenant_id = :t AND r.return_status = 'confirmed' "
            "  AND r.business_date >= :s AND r.business_date < :e_next "
            "  AND NOT (COALESCE(r.is_reversal, FALSE) = FALSE AND EXISTS ("
            "    SELECT 1 FROM std_returns rrev0 "
            "    WHERE rrev0.tenant_id = r.tenant_id AND rrev0.is_reversal = TRUE "
            "      AND rrev0.return_status = 'confirmed' "
            "      AND rrev0.original_doc_id = r.return_id "
            "      AND rrev0.business_date >= :s AND rrev0.business_date < :e_next "
            "      AND NOT EXISTS ("
            "        SELECT 1 FROM std_return_lines rx "
            "        WHERE rx.return_id = rrev0.return_id AND rx.tenant_id = r.tenant_id"
            "      )"
            "  ))"
            f"{scope_sql}"
        ),
        params,
    ).one()

    # 3) 完备性硬门禁：当期存在无明细头级退货、待核退货（pending）、仅单头销售（header_only），
    #    或跨期/未关联原单红冲（按 scope_sql 作用域隔离，避免 A 品牌跨期红冲误锁 B 品牌），
    #    无法核实真实净销售与成本冲回，必须触发 Fail-Closed 锁定！
    sales_rev_scope_clause = (
        " AND ("
        "   EXISTS ("
        "     SELECT 1 FROM std_sales_order_lines sl"
        "     JOIN std_products p ON p.product_id = sl.product_id AND p.tenant_id = :t"
        "     WHERE sl.tenant_id = :t"
        "       AND (sl.order_id = rev.order_id OR sl.order_id = rev.original_doc_id)"
        f"      {scope_sql}"
        "   )"
        "   OR ("
        "     NOT EXISTS ("
        "       SELECT 1 FROM std_sales_order_lines sx"
        "       WHERE sx.tenant_id = :t AND sx.order_id = rev.order_id"
        "     )"
        "     AND (rev.original_doc_id IS NULL OR NOT EXISTS ("
        "       SELECT 1 FROM std_sales_order_lines ox"
        "       WHERE ox.tenant_id = :t AND ox.order_id = rev.original_doc_id"
        "     ))"
        "   )"
        " )"
        if scope_sql
        else ""
    )
    ret_rev_scope_clause = (
        " AND ("
        "   EXISTS ("
        "     SELECT 1 FROM std_return_lines rsl"
        "     JOIN std_products p ON p.product_id = rsl.product_id AND p.tenant_id = :t"
        "     WHERE rsl.tenant_id = :t"
        "       AND (rsl.return_id = rrev.return_id OR rsl.return_id = rrev.original_doc_id)"
        f"      {scope_sql}"
        "   )"
        "   OR ("
        "     NOT EXISTS ("
        "       SELECT 1 FROM std_return_lines rsx"
        "       WHERE rsx.tenant_id = :t AND rsx.return_id = rrev.return_id"
        "     )"
        "     AND (rrev.original_doc_id IS NULL OR NOT EXISTS ("
        "       SELECT 1 FROM std_return_lines rox"
        "       WHERE rox.tenant_id = :t AND rox.return_id = rrev.original_doc_id"
        "     ))"
        "   )"
        " )"
        if scope_sql
        else ""
    )
    unlined_doc_row = session.execute(
        text(
            "SELECT "
            "  (SELECT COUNT(*) FROM std_returns r "
            "   WHERE r.tenant_id = :t "
            "     AND COALESCE(r.is_reversal, FALSE) = FALSE "
            "     AND r.business_date >= :s AND r.business_date < :e_next "
            "     AND NOT EXISTS ("
            "       SELECT 1 FROM std_returns rev "
            "       WHERE rev.tenant_id = :t AND rev.is_reversal = TRUE "
            "         AND rev.return_status = 'confirmed' "
            "         AND rev.original_doc_id = r.return_id "
            "         AND rev.business_date >= :s AND rev.business_date < :e_next"
            "     ) "
            "     AND (r.return_status = 'pending' "
            "          OR (r.return_status = 'confirmed' "
            "              AND NOT EXISTS ("
            "                SELECT 1 FROM std_return_lines rl "
            "                WHERE rl.tenant_id = :t AND rl.return_id = r.return_id"
            "              )))), "
            "  (SELECT COUNT(*) FROM std_sales_orders o "
            "   WHERE o.tenant_id = :t "
            "     AND COALESCE(o.is_reversal, FALSE) = FALSE "
            "     AND o.business_date >= :s AND o.business_date < :e_next "
            "     AND NOT EXISTS ("
            "       SELECT 1 FROM std_sales_orders orev "
            "       WHERE orev.tenant_id = :t AND orev.is_reversal = TRUE "
            "         AND orev.order_status = 'confirmed' "
            "         AND orev.original_doc_id = o.order_id "
            "         AND orev.business_date >= :s AND orev.business_date < :e_next"
            "     ) "
            "     AND (o.order_status = 'header_only' "
            "          OR (o.order_status = 'confirmed' "
            "              AND NOT EXISTS ("
            "                SELECT 1 FROM std_sales_order_lines sl0 "
            "                WHERE sl0.tenant_id = :t AND sl0.order_id = o.order_id"
            "              )))), "
            "  (SELECT COUNT(*) FROM std_sales_orders rev "
            "   LEFT JOIN std_sales_orders orig "
            "     ON orig.order_id = rev.original_doc_id AND orig.tenant_id = rev.tenant_id "
            "   WHERE rev.tenant_id = :t AND rev.is_reversal = TRUE "
            "     AND rev.order_status = 'confirmed' "
            "     AND ("
            "       (rev.business_date >= :s AND rev.business_date < :e_next "
            "        AND (orig.order_id IS NULL "
            "             OR orig.business_date < :s OR orig.business_date >= :e_next)) "
            "       OR (orig.order_id IS NOT NULL "
            "           AND orig.business_date >= :s AND orig.business_date < :e_next "
            "           AND (rev.business_date < :s OR rev.business_date >= :e_next))"
            "     )"
            f"    {sales_rev_scope_clause}) "
            "  + (SELECT COUNT(*) FROM std_returns rrev "
            "   LEFT JOIN std_returns rorig "
            "     ON rorig.return_id = rrev.original_doc_id AND rorig.tenant_id = rrev.tenant_id "
            "   WHERE rrev.tenant_id = :t AND rrev.is_reversal = TRUE "
            "     AND rrev.return_status = 'confirmed' "
            "     AND ("
            "       (rrev.business_date >= :s AND rrev.business_date < :e_next "
            "        AND (rorig.return_id IS NULL "
            "             OR rorig.business_date < :s OR rorig.business_date >= :e_next)) "
            "       OR (rorig.return_id IS NOT NULL "
            "           AND rorig.business_date >= :s AND rorig.business_date < :e_next "
            "           AND (rrev.business_date < :s OR rrev.business_date >= :e_next))"
            "     )"
            f"    {ret_rev_scope_clause})"
        ),
        params,
    ).one()

    assert_transaction_read_only(session)

    sales_valid = _round_cents(Decimal(str(sales_row[0] or 0)))
    cost_valid = _round_cents(Decimal(str(sales_row[1] or 0)))
    missing_sales_cnt = max(0, int(sales_row[2] or 0))
    missing_unpriced_cnt = max(0, int(sales_row[3] or 0))
    missing_sales_amt = max(0, _round_cents(Decimal(str(sales_row[4] or 0))))
    gross_sales_amt = max(0, _round_cents(Decimal(str(sales_row[5] or 0))))

    ret_sales = _round_cents(Decimal(str(ret_row[0] or 0)))
    ret_cost = _round_cents(Decimal(str(ret_row[1] or 0)))
    missing_ret_cost_cnt = max(0, int(ret_row[2] or 0))
    incomplete_ret_docs = int(unlined_doc_row[0] or 0)
    header_only_sales_docs = int(unlined_doc_row[1] or 0)
    cross_rev_docs = int(unlined_doc_row[2] or 0)

    raw_net_sales = sales_valid - ret_sales
    raw_net_cost = cost_valid - ret_cost
    # 严禁各自独立 max(0) 掩盖净成本<=0 或净销售<=0 异常：任一非正均锁定
    if raw_net_sales <= 0 or raw_net_cost <= 0:
        net_sales = max(0, raw_net_sales)
        net_cost = 0 if raw_net_cost <= 0 else max(0, raw_net_cost)
        if raw_net_sales <= 0:
            net_sales = 0
    else:
        net_sales = raw_net_sales
        net_cost = raw_net_cost
    total_missing_cnt = (
        missing_sales_cnt
        + missing_ret_cost_cnt
        + incomplete_ret_docs
        + header_only_sales_docs
        + cross_rev_docs
    )

    # 缺成本赠品/零价行、缺成本退货行、无明细头级单据或跨期红冲无法度量毛利扭曲，直接锁定
    if (
        missing_unpriced_cnt > 0
        or missing_ret_cost_cnt > 0
        or incomplete_ret_docs > 0
        or header_only_sales_docs > 0
        or cross_rev_docs > 0
    ):
        missing_ratio: Decimal | None = None
    elif gross_sales_amt > 0:
        missing_ratio = (Decimal(missing_sales_amt) / Decimal(gross_sales_amt)).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )
    else:
        missing_ratio = Decimal("0")

    return run_whatif_simulation_pure(
        tenant_id=t_id,
        period=period,
        baseline_sales_cents=net_sales,
        baseline_cost_cents=net_cost,
        levers=levers,
        scope_label=scope_label,
        missing_cost_line_count=total_missing_cnt,
        missing_cost_sales_ratio=missing_ratio,
        max_missing_cost_ratio=max_missing_cost_ratio,
    )
