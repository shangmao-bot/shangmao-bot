"""WO-58 五连数据体检：只读确定性 SQL，不用缺失值冒充可信成本。"""

from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.distill.contracts import DistillHealthCheckItem, DistillHealthGateResult

_SALES_HEALTH_SQL = """
SELECT
    COUNT(*) AS sale_line_count,
    COUNT(*) FILTER (
        WHERE NOT l.is_free_gift AND l.trade_qty > 0
            AND ROUND(l.trade_qty * l.trade_unit_price_cents) > 0
    ) AS paid_line_count,
    COUNT(*) FILTER (
        WHERE NOT l.is_free_gift AND l.trade_qty > 0
            AND ROUND(l.trade_qty * l.trade_unit_price_cents) > 0
          AND COALESCE(
              NULLIF(l.cost_amount_cents, 0),
              ROUND(l.base_qty * NULLIF(l.unit_cost_cents, 0))
          ) > 0
    ) AS costed_paid_line_count,
    COALESCE(SUM(ROUND(l.trade_qty * l.trade_unit_price_cents)) FILTER (
        WHERE NOT l.is_free_gift AND l.trade_qty > 0
            AND ROUND(l.trade_qty * l.trade_unit_price_cents) > 0
    ), 0) AS paid_amount,
    COALESCE(SUM(ROUND(l.trade_qty * l.trade_unit_price_cents)) FILTER (
        WHERE NOT l.is_free_gift AND l.trade_qty > 0
            AND ROUND(l.trade_qty * l.trade_unit_price_cents) > 0
          AND COALESCE(
              NULLIF(l.cost_amount_cents, 0),
              ROUND(l.base_qty * NULLIF(l.unit_cost_cents, 0))
          ) > 0
    ), 0) AS costed_paid_amount,
    COUNT(*) FILTER (
        WHERE l.is_free_gift OR (l.trade_qty > 0 AND l.trade_unit_price_cents = 0)
    ) AS gift_line_count
FROM std_sales_order_lines l
JOIN std_sales_orders o
  ON o.tenant_id = l.tenant_id AND o.order_id = l.order_id
WHERE l.tenant_id = :tenant_id
  AND o.business_date BETWEEN :period_start AND :period_end
  AND o.order_status = 'confirmed'
  AND NOT o.is_reversal
"""

_REP_HEALTH_SQL = """
SELECT
    COUNT(*) AS field_order_count,
    COUNT(*) FILTER (
        WHERE EXISTS (
            SELECT 1 FROM std_assignments a
            WHERE a.tenant_id = o.tenant_id
              AND a.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
              AND a.rep_user_id = act.salesman_ref
              AND a.assignment_source IN ('erp_master', 'admin_grant')
              AND a.valid_from <= o.business_date
              AND (a.valid_to IS NULL OR a.valid_to >= o.business_date)
        )
    ) AS valid_assigned_order_count
FROM std_sales_orders o
JOIN std_sales_order_actors act
  ON act.tenant_id = o.tenant_id AND act.order_id = o.order_id
WHERE o.tenant_id = :tenant_id
  AND o.business_date BETWEEN :period_start AND :period_end
  AND o.order_status = 'confirmed'
  AND NOT o.is_reversal
  AND btrim(act.salesman_ref) <> ''
"""

_CUSTOMER_HEALTH_SQL = """
SELECT
    COUNT(*) FILTER (WHERE customer_role IN ('sub_distributor', 'chain_hq'))
        AS nonterminal_customer_count,
    COUNT(*) FILTER (
        WHERE customer_role = 'sub_distributor'
    ) AS sub_distributor_count,
    COUNT(*) FILTER (
        WHERE customer_role = 'chain_hq'
    ) AS chain_hq_count,
    COUNT(*) FILTER (
        WHERE erp_category_raw LIKE '%烟%'
    ) AS tobacco_store_count,
    COUNT(*) FILTER (
        WHERE customer_role = 'terminal' AND NULLIF(btrim(erp_category_raw), '') IS NULL
    ) AS uncategorized_terminal_count
FROM std_customers
WHERE tenant_id = :tenant_id
"""

_RETURN_HEALTH_SQL = """
SELECT
    COUNT(*) AS return_count,
    COUNT(*) FILTER (WHERE return_kind = 'goods_return') AS goods_return_count,
    COUNT(*) FILTER (WHERE return_kind = 'rebate_discount') AS rebate_discount_count,
    COUNT(*) FILTER (WHERE return_kind = 'price_adjust') AS price_adjust_count
FROM std_returns
WHERE tenant_id = :tenant_id
  AND business_date BETWEEN :period_start AND :period_end
  AND return_status = 'confirmed'
  AND NOT is_reversal
"""

_AREA_HEALTH_SQL = """
SELECT
    COUNT(*) AS config_count,
    COUNT(*) FILTER (WHERE NULLIF(btrim(county_adcode), '') IS NULL)
        AS missing_county_count,
    COUNT(*) FILTER (
        WHERE county_adcode IS NOT NULL AND county_adcode !~ '^[0-9]{6}$'
    ) AS invalid_county_count,
    COUNT(*) FILTER (WHERE NOT weather_temp_weight_locked) AS unlocked_weight_count
FROM distill_area_context_configs
WHERE tenant_id = :tenant_id
"""


def _integer(value: Any) -> int:
    return int(value or 0)


def _ratio(numerator: int, denominator: int) -> float:
    return round(numerator / denominator, 6) if denominator > 0 else 0.0


def run_distill_health_gate(
    session: Session,
    tenant_id: str,
    *,
    period_start: date,
    period_end: date,
    include_financial: bool = True,
) -> DistillHealthGateResult:
    """执行成本、归属、客户分群、退货性质与片区配置五项只读体检。"""
    if not tenant_id.strip():
        raise ValueError("tenant_id 不能为空")
    if period_start > period_end:
        raise ValueError("period_start 不得晚于 period_end")
    params = {"tenant_id": tenant_id, "period_start": period_start, "period_end": period_end}

    sales = session.execute(text(_SALES_HEALTH_SQL), params).mappings().one()
    returns = session.execute(text(_RETURN_HEALTH_SQL), params).mappings().one()
    paid_lines = _integer(sales["paid_line_count"])
    costed_lines = _integer(sales["costed_paid_line_count"])
    paid_amount = _integer(sales["paid_amount"])
    costed_amount = _integer(sales["costed_paid_amount"])
    line_coverage = _ratio(costed_lines, paid_lines)
    amount_coverage = _ratio(costed_amount, paid_amount)
    sale_lines = _integer(sales["sale_line_count"])
    return_count = _integer(returns["return_count"])
    gift_lines = _integer(sales["gift_line_count"])
    rebate_count = _integer(returns["rebate_discount_count"])
    special_ratio = _ratio(gift_lines + rebate_count, sale_lines + return_count)
    if paid_lines == 0 or line_coverage < 0.90 or amount_coverage < 0.95:
        cost_tier = "cost_unreliable_disabled"
        cost_status = "fail"
        cost_detail = "成本覆盖不足，毛利轴已禁用，不以零成本补缺口"
    elif special_ratio > 0.15:
        cost_tier = "book_only_rebate_caveat"
        cost_status = "warn"
        cost_detail = "成本覆盖达标，但零价赠品或返利折让偏高，仅采信账面口径并保留警示"
    else:
        cost_tier = "book_verified"
        cost_status = "pass"
        cost_detail = "成本行与成交金额覆盖均达标"
    cost_check = DistillHealthCheckItem(
        check_code="cost_coverage",
        status=cost_status,
        title="成本与特殊行体检",
        detail=cost_detail,
        metrics={
            "paid_line_count": paid_lines,
            "costed_paid_line_count": costed_lines,
            "cost_line_coverage": line_coverage,
            "amount_coverage": amount_coverage,
            "gift_line_count": gift_lines,
            "rebate_discount_count": rebate_count,
            "special_line_ratio": special_ratio,
        },
    )

    rep = session.execute(text(_REP_HEALTH_SQL), params).mappings().one()
    field_orders = _integer(rep["field_order_count"])
    valid_orders = _integer(rep["valid_assigned_order_count"])
    rep_rate = _ratio(valid_orders, field_orders)
    granularity = "rep" if field_orders > 0 and rep_rate >= 0.50 else "area"
    rep_check = DistillHealthCheckItem(
        check_code="rep_assignment",
        status="pass" if granularity == "rep" else "warn",
        title="外勤归属体检",
        detail=(
            "有效归属率达标，可按业务员下钻"
            if granularity == "rep"
            else "有效归属不足一半，已自动降级为片区口径"
        ),
        metrics={
            "field_order_count": field_orders,
            "valid_assigned_order_count": valid_orders,
            "valid_assignment_rate": rep_rate,
            "attribution_granularity": granularity,
        },
    )

    customers = session.execute(text(_CUSTOMER_HEALTH_SQL), params).mappings().one()
    nonterminal_count = _integer(customers["nonterminal_customer_count"])
    tobacco_count = _integer(customers["tobacco_store_count"])
    uncategorized_count = _integer(customers["uncategorized_terminal_count"])
    customer_check = DistillHealthCheckItem(
        check_code="customer_peer_groups",
        status="warn" if uncategorized_count else "pass",
        title="客户同群识别",
        detail="非终端客户独立剥离，烟酒店独立同群；缺原始业态的终端需补录",
        metrics={
            "nonterminal_customer_count": nonterminal_count,
            "sub_distributor_count": _integer(customers["sub_distributor_count"]),
            "chain_hq_count": _integer(customers["chain_hq_count"]),
            "tobacco_store_count": tobacco_count,
            "uncategorized_terminal_count": uncategorized_count,
        },
    )

    return_check = DistillHealthCheckItem(
        check_code="return_kind_split",
        status="pass",
        title="退货性质拆分",
        detail="真实商品退货、返利折让与调差单已按单头性质分别统计",
        metrics={
            "confirmed_return_count": return_count,
            "goods_return_count": _integer(returns["goods_return_count"]),
            "rebate_discount_count": rebate_count,
            "price_adjust_count": _integer(returns["price_adjust_count"]),
        },
    )

    area = session.execute(text(_AREA_HEALTH_SQL), params).mappings().one()
    config_count = _integer(area["config_count"])
    missing_county = _integer(area["missing_county_count"])
    invalid_county = _integer(area["invalid_county_count"])
    unlocked_weight = _integer(area["unlocked_weight_count"])
    area_ok = (
        config_count > 0
        and missing_county == 0
        and invalid_county == 0
        and unlocked_weight == 0
    )
    area_check = DistillHealthCheckItem(
        check_code="area_context_config",
        status="pass" if area_ok else "warn",
        title="片区情境配置",
        detail=(
            "片区已绑定有效区县代码，气温权重保持锁定"
            if area_ok
            else "片区配置或区县代码不完整；排噪保持保守口径"
        ),
        metrics={
            "config_count": config_count,
            "missing_county_count": missing_county,
            "invalid_county_count": invalid_county,
            "unlocked_weight_count": unlocked_weight,
        },
    )

    checks = [cost_check, rep_check, customer_check, return_check, area_check]
    if any(check.status == "fail" for check in checks):
        overall_status = "fail"
    elif any(check.status == "warn" for check in checks):
        overall_status = "warn"
    else:
        overall_status = "pass"
    result = DistillHealthGateResult(
        tenant_id=tenant_id,
        period_start=period_start,
        period_end=period_end,
        cost_trust_tier=cost_tier,
        attribution_granularity=granularity,
        checks=checks,
        overall_status=overall_status,
    )
    # 返回数据类供内部使用；对外序列化走 to_dict(include_financial=...)。
    # 成本体检 metrics 只含比率与计数，脱敏序列化会物理剔除敏感金额键。
    return result
