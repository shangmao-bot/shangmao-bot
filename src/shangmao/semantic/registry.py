"""白名单参数化查询注册表。

铁律：
- 关闭一切自由 SQL。模型只能"选模板 + 填参数"，SQL 文本是注册表里的常量；
- 参数一律走绑定变量，绝不拼字符串——提示词注入改不了查询结构；
- 所有查询在 rls_session 内执行，权限由 PostgreSQL FORCE RLS 强制执行；
- 有效期类数据（政策）在 SQL 层硬过滤 valid_from <= today <= valid_to。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.actions.loop import get_role_home_today_todos
from shangmao.inventory.expiry_clearance_estimator import evaluate_expiry_clearance
from shangmao.money import round_cents_decimal
from shangmao.ontology.primitives import ambiguous_sales_line_count
from shangmao.reconcile.master_dirty_checks import DirtyFinding, scan_master_dirty_db
from shangmao.reconcile.metrics import net_sales_cents, return_coverage_for_period
from shangmao.reconcile.safety_floor import SafetyFloorAlert, evaluate_safety_floor
from shangmao.sandbox_whatif.engine import WhatIfLevers, run_historical_whatif_sandbox
from shangmao.sandbox_whatif.guard import SANDBOX_ALLOWED_ROLES
from shangmao.semantic.gross_margin_waterfall import (
    VALID_SPLIT_DIMENSIONS,
    compute_gross_margin_waterfall_db,
    render_waterfall_summary,
)
from shangmao.v2_runtime import (
    sanitize_safety_floor_for_role,
    sanitize_sales_todo_text,
)

if TYPE_CHECKING:
    from shangmao.v2_runtime import V2RuntimeContext

_PARAM = re.compile(r"^[a-z][a-z0-9_]*$")


@dataclass(frozen=True)
class QueryTemplate:
    """一条强类型参数化模板。params 声明允许传入的参数名全集。"""

    name: str
    description: str
    sql: str
    params: frozenset[str]
    caliber: str  # 口径注脚用：这个数是什么口径


def _tpl(name: str, desc: str, sql: str, params: tuple[str, ...], caliber: str) -> QueryTemplate:
    for p in params:
        if not _PARAM.fullmatch(p):
            raise ValueError(f"非法参数名: {p}")
    return QueryTemplate(name, desc, sql, frozenset(params), caliber)


REGISTRY: dict[str, QueryTemplate] = {t.name: t for t in [
    _tpl(
        "recent_orders",
        "查某客户最近订单与规格",
        """
SELECT o.doc_no, o.business_date, p.sku, p.name AS product_name,
       l.trade_unit, l.trade_qty, l.trade_unit_price_cents
FROM std_sales_orders o
JOIN std_sales_order_lines l ON l.order_id = o.order_id
JOIN std_products p ON p.product_id = l.product_id
WHERE o.tenant_id = current_setting('app.tenant_id', true)
  AND (o.billing_customer_id = :customer_id OR o.delivery_store_id = :customer_id)
ORDER BY o.business_date DESC, o.order_id DESC
LIMIT :limit
""",
        ("customer_id", "limit"),
        "订单原单（含税成交价）",
    ),
    _tpl(
        "route_daily_orders",
        "某业务员当日线路订单",
        """
SELECT o.doc_no, c.name AS customer_name, o.business_date,
       SUM(l.trade_qty * l.trade_unit_price_cents) AS amount_cents
FROM std_sales_orders o
JOIN std_customers c ON c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
JOIN std_sales_order_lines l ON l.order_id = o.order_id
JOIN std_assignments a ON a.tenant_id = o.tenant_id
  AND a.customer_id = c.customer_id AND a.valid_to IS NULL
WHERE o.tenant_id = current_setting('app.tenant_id', true)
  AND a.rep_user_id = :rep_user_id
  AND o.business_date = :day
GROUP BY o.doc_no, c.name, o.business_date
ORDER BY o.doc_no
""",
        ("rep_user_id", "day"),
        "当日订单（按业务日）",
    ),
    _tpl(
        "warehouse_stock",
        "仓配可售库存占用与最新结存（过滤残次/不可售仓）",
        """
SELECT s.warehouse_name, s.warehouse_type, s.is_sellable, s.sku, s.product_name,
       s.on_hand, s.allocated, s.available, s.expiry_date
FROM (
    SELECT DISTINCT ON (s.warehouse_id, s.product_id)
           w.name AS warehouse_name, w.warehouse_type, w.is_sellable,
           p.sku, p.name AS product_name,
           s.on_hand, s.allocated, s.available, s.expiry_date
    FROM std_inventory_snapshots s
    JOIN std_warehouses w ON w.warehouse_id = s.warehouse_id AND w.tenant_id = s.tenant_id
    JOIN std_products p ON p.product_id = s.product_id AND p.tenant_id = s.tenant_id
    WHERE s.tenant_id = current_setting('app.tenant_id', true)
      AND w.is_sellable = TRUE
      AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
    ORDER BY s.warehouse_id, s.product_id, s.snapshot_date DESC, s.snapshot_id DESC
) s
ORDER BY s.warehouse_name, s.sku
""",
        ("sku",),
        "最新可售仓库存快照（仓内/占用/可售）",
    ),
    _tpl(
        "customer_ar_detail",
        "客户应收余额与未清原单构成",
        """
SELECT o.doc_no, o.business_date,
       SUM((CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
           * l.trade_qty * l.trade_unit_price_cents) AS order_cents,
       COALESCE(pa.paid_cents, 0) AS allocated_cents
FROM std_sales_orders o
JOIN std_sales_order_lines l ON l.order_id = o.order_id
LEFT JOIN (
    SELECT order_id, SUM(amount_cents) AS paid_cents
    FROM std_payment_allocations GROUP BY order_id
) pa ON pa.order_id = o.order_id
WHERE o.tenant_id = current_setting('app.tenant_id', true)
  AND o.billing_customer_id = :customer_id
  AND o.order_status IN ('confirmed', 'header_only')
  AND NOT l.is_free_gift
GROUP BY o.order_id, o.doc_no, o.business_date, pa.paid_cents
ORDER BY o.business_date DESC
""",
        ("customer_id",),
        "应收原单构成（已确认订单净额 - 已核销收款，含红冲负向且排除赠品）",
    ),
    _tpl(
        "period_net_sales",
        "报表口径净销售额汇总（销售-退货，赠品不计，红冲负向）",
        "",
        ("period_start", "period_end", "customer_roles"),
        "净销售额（销售-退货，赠品不计，红冲负向）",
    ),
    _tpl(
        "order_line_fulfillment",
        "订单行履约：订/出/签/短缺/回仓（按行，可追溯原单）",
        """
SELECT o.doc_no, l.line_id, p.sku, p.name AS product_name,
       l.trade_unit, l.trade_qty AS ordered_trade_qty,
       l.base_unit, COALESCE(l.ordered_base_qty, l.base_qty) AS ordered_base_qty,
       l.base_qty AS billed_base_qty,
       COALESCE(d.delivered_base, 0) AS delivered_base_qty,
       d.signed_base AS signed_base_qty,
       CASE WHEN d.signed_base IS NOT NULL
            THEN COALESCE(d.delivered_base, 0) - d.signed_base END AS shortage_base_qty,
       COALESCE(r.returned_base, 0) AS returned_base_qty,
       r.received_base AS received_return_base_qty,
       CASE WHEN d.delivered_lines_cnt > 0
             AND (r.return_lines_cnt = 0 OR r.unverified_return_cnt = 0)
            THEN COALESCE(d.delivered_base, 0) - COALESCE(r.received_base, 0)
       END AS net_base_qty
FROM std_sales_order_lines l
JOIN std_sales_orders o ON o.order_id = l.order_id
JOIN std_products p ON p.product_id = l.product_id
LEFT JOIN (
    SELECT dl.source_line_id,
           COUNT(*) AS delivered_lines_cnt,
           SUM((CASE WHEN d0.is_reversal THEN -1 ELSE 1 END) * dl.base_qty) AS delivered_base,
           CASE WHEN COUNT(dl.signed_base_qty) = COUNT(*)
                THEN SUM((CASE WHEN d0.is_reversal THEN -1 ELSE 1 END) * dl.signed_base_qty)
           END AS signed_base
    FROM std_delivery_lines dl
    JOIN std_deliveries d0 ON d0.delivery_id = dl.delivery_id
    WHERE d0.tenant_id = current_setting('app.tenant_id', true)
    GROUP BY dl.source_line_id
) d ON d.source_line_id = l.line_id
LEFT JOIN (
    WITH ret_dedup AS (
        SELECT rl.source_line_id,
               rt.is_reversal,
               rl.base_qty,
               rl.received_base_qty,
               m.move_qty,
               ROW_NUMBER() OVER (
                   PARTITION BY rt.return_id, rp.sku
                   ORDER BY rl.line_id
               ) AS sku_rn
        FROM std_return_lines rl
        JOIN std_returns rt ON rt.return_id = rl.return_id
        JOIN std_products rp ON rp.product_id = rl.product_id
        LEFT JOIN (
            SELECT tenant_id, source_doc_no, sku, SUM(base_qty) AS move_qty
            FROM std_inventory_moves
            WHERE move_kind = 'sale_return'
            GROUP BY tenant_id, source_doc_no, sku
        ) m ON m.tenant_id = rt.tenant_id AND m.source_doc_no = rt.doc_no AND m.sku = rp.sku
        WHERE rt.tenant_id = current_setting('app.tenant_id', true)
          AND rt.return_status = 'confirmed'
    )
    SELECT rd.source_line_id,
           COUNT(*) AS return_lines_cnt,
           SUM((CASE WHEN rd.is_reversal THEN -1 ELSE 1 END) * rd.base_qty) AS returned_base,
           SUM(CASE WHEN rd.received_base_qty IS NOT NULL THEN
                    (CASE WHEN rd.is_reversal THEN -1 ELSE 1 END) * rd.received_base_qty
                    WHEN rd.move_qty IS NOT NULL AND rd.sku_rn = 1 THEN
                    (CASE WHEN rd.is_reversal THEN -1 ELSE 1 END) * rd.move_qty
                    ELSE 0 END) AS received_base,
           SUM(CASE WHEN rd.received_base_qty IS NULL AND rd.move_qty IS NULL THEN 1 ELSE 0 END)
             AS unverified_return_cnt
    FROM ret_dedup rd
    GROUP BY rd.source_line_id
) r ON r.source_line_id = l.line_id
WHERE o.tenant_id = current_setting('app.tenant_id', true)
  AND o.order_status IN ('confirmed', 'header_only')
  AND o.doc_no = :doc_no
ORDER BY l.line_id
""",
        ("doc_no",),
        "订单行履约（订/出/签/短缺/回仓，按基础单位）",
    ),
    _tpl(
        "active_policies",
        "当前有效政策（SQL 层硬过滤有效期）",
        """
SELECT policy_id, name, valid_from, valid_to, details
FROM std_policies
WHERE tenant_id = current_setting('app.tenant_id', true)
  AND valid_from <= :today AND valid_to >= :today
ORDER BY valid_to
""",
        ("today",),
        "有效政策（valid_from <= 今日 <= valid_to）",
    ),
    _tpl(
        "v2_today_actions",
        "岗位首页今日待办（行动+信号，按 daily_push_cap 硬上限）",
        "",
        ("as_of_date", "daily_push_cap"),
        "今日岗位待办（确定性分发，sales 绝不含金额/成本敏感键）",
    ),
    _tpl(
        "v2_gross_margin_waterfall",
        "L1 严格保守三因子毛利瀑布（仅老板/财务/管理员，含成本/毛利）",
        "",
        ("baseline_period", "current_period", "split_dimension"),
        "三因子毛利瀑布（确定性分发，永不发往外部 LLM）",
    ),
    _tpl(
        "v2_safety_floor",
        "六项不可降级资金安全带（业务员无权查询）",
        "",
        ("as_of_date",),
        "资金安全带告警（确定性分发，sales 无权）",
    ),
    _tpl(
        "v2_master_dirty_scan",
        "八类主数据高频脏点体检（业务员无权查询）",
        "",
        ("as_of_date",),
        "主数据脏点体检（确定性分发，sales 无权）",
    ),
    _tpl(
        "v2_expiry_clearance",
        "临期占比分档与清库回收测算（残次仓隔离，ops/scm 隐藏成本，sales 无权）",
        "",
        ("as_of_date",),
        "临期分级清库（确定性分发，永不发往外部 LLM）",
    ),
    _tpl(
        "v2_whatif_sandbox",
        "历史账套 What-If 只读试算沙盘（仅 boss/finance，强带试算标识，零写入）",
        "",
        ("period", "price_change_bps", "free_gift_ratio", "extra_promo_fee_cents"),
        "历史账套 What-If 只读沙盘（三档敏感度矩阵，永不发往外部 LLM）",
    ),
]}


_V2_TODAY_ACTIONS_MAX_CAP = 3
_V2_ALLOWED_WATERFALL_ROLES: frozenset[str] = frozenset({"boss", "finance", "admin"})


def _read_session_gucs(session: Session) -> tuple[str, str, str]:
    """从当前 RLS 会话读取租户/用户/岗位 GUC（均非空才可信）。"""
    row = session.execute(
        text(
            "SELECT current_setting('app.tenant_id', true),"
            "       current_setting('app.user_id', true),"
            "       current_setting('app.role', true)"
        )
    ).one()
    return (
        str(row[0] or "").strip(),
        str(row[1] or "").strip(),
        str(row[2] or "").strip(),
    )


def _resolve_as_of_date(value: Any) -> date:
    """把 as_of_date 归一为精确 date；None 缺省为今日，字符串走 ISO 解析。"""
    if value is None:
        return date.today()
    if isinstance(value, datetime):
        raise ValueError("as_of_date 必须为 date 或 ISO 字符串，不能为 datetime")
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError as exc:
            raise ValueError(f"as_of_date 非法 ISO 日期: {value!r}") from exc
    raise ValueError(f"as_of_date 必须为 date 或 ISO 字符串，收到 {type(value).__name__}")


def _dirty_finding_dict(finding: DirtyFinding) -> dict[str, Any]:
    return {
        "check_id": finding.check_id,
        "severity": finding.severity.value,
        "entity_type": finding.entity_type,
        "entity_key": finding.entity_key,
        "detail": finding.detail,
        "affected_amount_cents": finding.affected_amount_cents,
        "remediation_action": finding.remediation_action,
    }


def _safety_alert_dict(alert: SafetyFloorAlert) -> dict[str, Any]:
    return {
        "invariant_id": alert.invariant_id,
        "severity": alert.severity,
        "delivery_channel": alert.delivery_channel,
        "title": alert.title,
        "detail": alert.detail,
        "amount_cents": alert.amount_cents,
        "evidence_docs": list(alert.evidence_docs),
        "missing_data_disclosure": alert.missing_data_disclosure,
    }


class UnknownTemplate(KeyError):
    """模型请求了注册表之外的查询。"""


def pending_confirmation_totals(
    session: Session,
    tenant: str,
    start: str,
    end: str,
    customer_roles: list[str] | None = None,
) -> tuple[int, int | None]:
    """白名单问数与晚报共用。无行可用单头，非赠行缺价时整期金额待核。"""
    row = session.execute(
        text("""
            WITH pending AS (
                SELECT o.order_id, (CASE WHEN o.is_reversal THEN -1 ELSE 1 END) *
                       CASE WHEN BOOL_OR(l.trade_unit_price_cents = 0) THEN NULL
                            ELSE COALESCE(SUM(l.trade_qty * l.trade_unit_price_cents),
                                          o.header_order_amount_cents) END AS amt
                  FROM std_sales_orders o
                  JOIN std_customers bill ON bill.customer_id = o.billing_customer_id
                  LEFT JOIN std_sales_order_lines l
                    ON l.order_id = o.order_id AND NOT l.is_free_gift
                 WHERE o.tenant_id = :t AND o.order_status = 'pending_confirmation'
                   AND o.business_date >= CAST(:ps AS date) AND o.business_date < CAST(:pe AS date)
                   AND (CAST(:roles AS text[]) IS NULL
                        OR bill.customer_role = ANY(CAST(:roles AS text[])))
                 GROUP BY o.order_id
            )
            SELECT COUNT(*) AS cnt, COUNT(amt) AS priced, SUM(amt) AS total FROM pending
        """),
        {"t": tenant, "ps": start, "pe": end, "roles": customer_roles},
    ).one()
    return row.cnt, round_cents_decimal(row.total or 0) if row.priced == row.cnt else None


def run_query(
    session: Session,
    template_name: str,
    params: dict[str, Any],
    *,
    v2_runtime: V2RuntimeContext | None = None,
) -> list[dict[str, Any]]:
    """执行白名单查询。模板不存在、参数越界一律拒绝。"""
    try:
        tpl = REGISTRY[template_name]
    except KeyError as e:
        raise UnknownTemplate(f"未注册的查询模板: {template_name}") from e
    unknown = set(params) - tpl.params
    if unknown:
        raise ValueError(f"模板 {template_name} 不接受参数: {sorted(unknown)}")
    bound = {k: v for k, v in params.items() if k in tpl.params}
    if template_name == "period_net_sales":
        tenant = session.scalar(text("SELECT current_setting('app.tenant_id', true)"))
        roles_param = (
            list(bound["customer_roles"]) if bound.get("customer_roles") is not None else None
        )
        ret_cov = return_coverage_for_period(
            session, str(tenant), bound["period_start"], bound["period_end"]
        )
        hdr_only_row = session.execute(
            text(
                """
                SELECT COUNT(*) AS cnt,
                       COUNT(*) FILTER (WHERE o.header_order_amount_cents IS NULL) AS miss_amt_cnt,
                       COALESCE(SUM(o.header_order_amount_cents), 0) AS hdr_amt_dec
                FROM std_sales_orders o
                JOIN std_customers bill ON bill.customer_id = o.billing_customer_id
                WHERE o.tenant_id = :t
                  AND o.order_status = 'header_only'
                  AND o.business_date >= CAST(:ps AS date)
                  AND o.business_date < CAST(:pe AS date)
                  AND NOT EXISTS (
                      SELECT 1 FROM std_sales_order_lines l WHERE l.order_id = o.order_id
                  )
                  AND (CAST(:roles AS text[]) IS NULL
                       OR bill.customer_role = ANY(CAST(:roles AS text[])))
                """
            ),
            {
                "t": tenant,
                "ps": bound["period_start"],
                "pe": bound["period_end"],
                "roles": roles_param,
            },
        ).mappings().one()
        hdr_only_cnt = int(hdr_only_row["cnt"] or 0)
        hdr_miss_amt_cnt = int(hdr_only_row["miss_amt_cnt"] or 0)
        hdr_only_amt_cents: int | None = (
            round_cents_decimal(Decimal(str(hdr_only_row["hdr_amt_dec"] or 0)))
            if hdr_only_cnt > 0 and hdr_miss_amt_cnt == 0
            else None
        )
        pend_cnt, pend_cents = pending_confirmation_totals(
            session, str(tenant), bound["period_start"], bound["period_end"], roles_param
        )
        pending_fields = (
            {
                "pending_confirmation_order_count": pend_cnt,
                "pending_confirmation_amount_cents": pend_cents,
            }
            if pend_cnt else {}
        )
        if not ret_cov["complete"] or hdr_only_cnt > 0:
            gross_row = session.execute(
                text(
                    """
                    SELECT COALESCE(SUM(
                        (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                        * l.trade_qty * l.trade_unit_price_cents
                    ), 0) AS gross_dec,
                    COUNT(DISTINCT o.order_id) AS line_order_cnt
                    FROM std_sales_orders o
                    JOIN std_sales_order_lines l ON l.order_id = o.order_id
                    JOIN std_customers bill ON bill.customer_id = o.billing_customer_id
                    WHERE o.tenant_id = :t
                      AND o.business_date >= CAST(:ps AS date)
                      AND o.business_date < CAST(:pe AS date)
                      AND o.order_status IN ('confirmed', 'header_only')
                      AND NOT l.is_free_gift
                      AND (CAST(:roles AS text[]) IS NULL
                           OR bill.customer_role = ANY(CAST(:roles AS text[])))
                    """
                ),
                {
                    "t": tenant,
                    "ps": bound["period_start"],
                    "pe": bound["period_end"],
                    "roles": roles_param,
                },
            ).mappings().one()
            line_order_cnt = int(gross_row["line_order_cnt"] or 0)
            gross_cents: int | None = (
                None
                if (hdr_only_cnt > 0 and line_order_cnt == 0)
                or (ret_cov.get("sales_missing") and not pend_cnt)
                else round_cents_decimal(Decimal(str(gross_row["gross_dec"] or 0)))
            )
            reason = (
                "当前仅导入订单单头，缺商品明细行，退前已确认销售与净销售额均待核"
                if hdr_only_cnt > 0 and line_order_cnt == 0
                else ret_cov["note"]
            )
            out_row: dict[str, Any] = {
                "net_sales_cents": None,
                "gross_sales_cents": gross_cents,
                "status": "待核",
                "reason": reason,
                "missing_dates": ret_cov["missing_dates"],
            }
            amb_cnt = ambiguous_sales_line_count(
                session, str(tenant), bound["period_start"], bound["period_end"],
                customer_roles=roles_param,
            )
            if hdr_only_cnt > 0:
                out_row["header_only_order_count"] = hdr_only_cnt
                out_row["header_only_amount_cents"] = hdr_only_amt_cents
                out_row["header_only_missing_amount_count"] = hdr_miss_amt_cnt
            out_row.update(pending_fields)
            if ret_cov.get("sales_missing"):
                out_row["sales_missing"] = True
            if amb_cnt > 0:
                out_row["ambiguous_line_count"] = amb_cnt
            return [out_row]
        amount = net_sales_cents(session, tenant, bound["period_start"], bound["period_end"],
                                 customer_roles=bound.get("customer_roles"))
        return [{"net_sales_cents": amount, **pending_fields}]
    if template_name == "v2_today_actions":
        tenant, user_id, role = _read_session_gucs(session)
        if not tenant or not user_id or not role:
            raise PermissionError(
                "RLS 会话上下文缺失（app.tenant_id / app.user_id / app.role 均须非空）"
            )
        raw_cap = bound.get("daily_push_cap")
        cap = _V2_TODAY_ACTIONS_MAX_CAP if raw_cap is None else raw_cap
        if isinstance(cap, bool) or not isinstance(cap, int):
            raise ValueError("daily_push_cap 必须为整数")
        cap = min(max(cap, 1), _V2_TODAY_ACTIONS_MAX_CAP)
        eff_day = _resolve_as_of_date(bound.get("as_of_date"))
        todo_report = get_role_home_today_todos(
            session,
            tenant,
            role=role,
            user_id=user_id,
            as_of_date=eff_day,
            daily_push_cap=cap,
        )
        out: list[dict[str, Any]] = []
        for item in todo_report.items:
            row: dict[str, Any] = {
                "item_kind": item.item_kind,
                "ref_id": item.ref_id,
                "signal_code": item.signal_code,
                "severity": item.severity,
                "title": (
                    sanitize_sales_todo_text(item.title) if role == "sales" else item.title
                ),
                "due_date": item.due_date.isoformat() if item.due_date else None,
                "is_overdue": item.is_overdue,
                "card_id": item.card_id,
                "verification_level": item.verification_level,
                "evidence_docs": list(item.evidence_docs),
            }
            # 铁律：sales 绝不附带金额（也不含成本/毛利/应收敏感键），仅非 sales 附带 amount_cents
            if role != "sales":
                row["amount_cents"] = item.amount_cents
            out.append(row)
        return out
    if template_name == "v2_gross_margin_waterfall":
        tenant, _user, role = _read_session_gucs(session)
        if not tenant or not role:
            raise PermissionError("RLS 会话上下文缺失（app.tenant_id / app.role 均须非空）")
        if role not in _V2_ALLOWED_WATERFALL_ROLES:
            raise PermissionError("仅老板/财务/管理员可查询毛利归因瀑布")
        baseline_period: Any = bound.get("baseline_period")
        current_period: Any = bound.get("current_period")
        split_dimension: Any = bound.get("split_dimension") or "brand_x_channel"
        if not isinstance(split_dimension, str) or split_dimension not in VALID_SPLIT_DIMENSIONS:
            raise ValueError(
                f"split_dimension 必须为合法固定切分维度 {sorted(VALID_SPLIT_DIMENSIONS)} 之一"
            )
        waterfall_report = compute_gross_margin_waterfall_db(
            session,
            tenant,
            baseline_period=baseline_period,
            current_period=current_period,
            split_dimension=split_dimension,
        )
        payload = waterfall_report.to_internal_payload()
        payload["summary_text"] = render_waterfall_summary(waterfall_report)
        return [payload]
    if template_name == "v2_safety_floor":
        tenant, _user, role = _read_session_gucs(session)
        if not tenant:
            raise PermissionError("RLS 会话上下文缺失（app.tenant_id 非空）")
        if role not in ("boss", "finance", "ops", "scm", "admin"):
            raise PermissionError("业务员或未授权角色无权查询公司资金安全带")
        eff_day = _resolve_as_of_date(bound.get("as_of_date"))
        raw_safety = evaluate_safety_floor(session, tenant, as_of_date=eff_day)
        safety_report = sanitize_safety_floor_for_role(raw_safety, role)
        return [
            {
                "alert_count": len(safety_report.alerts),
                "all_checks_verified": len(safety_report.disclosures) == 0,
                "alerts": [_safety_alert_dict(a) for a in safety_report.alerts],
                "disclosures": list(safety_report.disclosures),
                "cannot_be_disabled": safety_report.cannot_be_disabled,
            }
        ]
    if template_name == "v2_master_dirty_scan":
        tenant, _user, role = _read_session_gucs(session)
        if not tenant:
            raise PermissionError("RLS 会话上下文缺失（app.tenant_id 非空）")
        if role not in ("boss", "finance", "ops", "scm", "admin"):
            raise PermissionError("业务员或未授权角色无权查询主数据脏点体检")
        eff_day = _resolve_as_of_date(bound.get("as_of_date"))
        dirty_report = scan_master_dirty_db(session, tenant, as_of_date=eff_day)
        return [
            {
                "blocking_count": dirty_report.blocking_count,
                "data_complete": dirty_report.data_complete,
                "finding_count": len(dirty_report.findings),
                "todo_ranked": [_dirty_finding_dict(f) for f in dirty_report.todo_ranked],
                "findings": [_dirty_finding_dict(f) for f in dirty_report.findings],
                "disclosures": list(dirty_report.disclosures),
            }
        ]
    if template_name == "v2_expiry_clearance":
        tenant, _user, role = _read_session_gucs(session)
        if not tenant:
            raise PermissionError("RLS 会话上下文缺失（app.tenant_id 非空）")
        if role not in ("boss", "finance", "ops", "scm", "admin"):
            raise PermissionError("业务员或未授权角色无权查询临期分级清库")
        eff_day = _resolve_as_of_date(bound.get("as_of_date"))
        exp_rep = evaluate_expiry_clearance(
            session,
            tenant,
            as_of_date=eff_day,
            rule=(v2_runtime.expiry_tier_rule if v2_runtime is not None else None),
            discount_assumptions=(
                v2_runtime.clearance_discount_assumptions if v2_runtime is not None else None
            ),
        )
        return [
            {
                "as_of_date": exp_rep.as_of_date.isoformat(),
                "viewer_role": exp_rep.viewer_role,
                "sellable_batch_count": len(exp_rep.sellable_near_expiry),
                "damaged_isolated_count": len(exp_rep.damaged_isolated_batches),
                "tier_counts": dict(exp_rep.tier_counts),
                "total_known_book_cost_cents": exp_rep.total_known_book_cost_cents,
                "total_estimated_recovery_cents": exp_rep.total_estimated_recovery_cents,
                "disclosures": list(exp_rep.disclosures),
            }
        ]
    if template_name == "v2_whatif_sandbox":
        tenant, _user, role = _read_session_gucs(session)
        if not tenant or not role:
            raise PermissionError("RLS 会话上下文缺失（app.tenant_id / app.role 均须非空）")
        if role not in SANDBOX_ALLOWED_ROLES:
            raise PermissionError(
                f"历史账套 What-If 沙盘仅限 boss/finance，拒绝角色 {role!r}"
            )
        period_val = str(bound.get("period") or "").strip()
        raw_pbps = bound.get("price_change_bps")
        raw_promo = bound.get("extra_promo_fee_cents")
        if isinstance(raw_pbps, bool) or isinstance(raw_promo, bool):
            raise ValueError("price_change_bps 与 extra_promo_fee_cents 禁止传入 bool")
        try:
            p_bps = int(raw_pbps) if raw_pbps is not None else 0
            promo_c = int(raw_promo) if raw_promo is not None else 0
            g_raw = bound.get("free_gift_ratio")
            if isinstance(g_raw, bool):
                raise ValueError("free_gift_ratio 禁止传入 bool")
            g_ratio = Decimal(str(g_raw)) if g_raw is not None else Decimal("0")
            if not g_ratio.is_finite():
                raise ValueError("free_gift_ratio 不能为 NaN 或 Inf")
        except (ValueError, TypeError, InvalidOperation) as exc:
            raise ValueError(f"What-If 试算参数非法: {exc}") from exc
        wf_rep = run_historical_whatif_sandbox(
            session,
            tenant,
            period=period_val,
            levers=WhatIfLevers(
                price_change_bps=p_bps,
                free_gift_ratio=g_ratio,
                extra_promo_fee_cents=promo_c,
            ),
            max_missing_cost_ratio=(
                v2_runtime.missing_cost_sales_ratio_max
                if v2_runtime is not None
                else Decimal("0.05")
            ),
        )
        return [
            {
                "is_simulation": wf_rep.is_simulation,
                "simulation_banner": wf_rep.simulation_banner,
                "period": wf_rep.period,
                "status": wf_rep.status,
                "computable": wf_rep.computable,
                "baseline_sales_cents": wf_rep.baseline_sales_cents,
                "baseline_gross_margin_cents": wf_rep.baseline_gross_margin_cents,
                "scenarios": [
                    {
                        "scenario_id": sc.scenario_id,
                        "scenario_label": sc.scenario_label,
                        "volume_change_bps": sc.volume_change_bps,
                        "simulated_sales_cents": sc.simulated_sales_cents,
                        "simulated_net_margin_cents": sc.simulated_net_margin_cents,
                        "delta_margin_vs_baseline_cents": sc.delta_margin_vs_baseline_cents,
                    }
                    for sc in wf_rep.scenarios
                ],
                "summary_text": wf_rep.summary_text,
                "verifier_ok": wf_rep.verifier_ok,
                "disclosures": list(wf_rep.disclosures),
            }
        ]
    rows = session.execute(text(tpl.sql), bound).mappings().all()
    return [dict(r) for r in rows]


def today() -> str:
    return date.today().isoformat()
