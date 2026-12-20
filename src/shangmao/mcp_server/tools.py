"""商贸Bot 只读 MCP 工具集（V21-WO-10 + 四层增长元思考，WorkBuddy / Claude / Cursor 直连）。

安全与确定性红线：
1. 全部 21 个工具强制在令牌绑定员工的 `rls_session(..., read_only=True)` 只读事务内执行；
2. 模型永不算账：复用驾驶舱确定性查询与权威 SQL 口径；
   网页同源工具保持输出一致，新增查询明确披露范围与待核项；
3. 严禁任何工具接收 password / secret / token 参数；
4. 硬岗位隔离 + `contains_sensitive_keys` 二次扫雷，业务员越权请求一律硬拦截；
5. 全部返回附带口径披露与 `NULL ≠ 0` 三态声明，严禁把缺失指标补成 0。
6. 统一零外传门禁（Fail-Closed）：全局开关 SMB_ZERO_EGRESS 或租户 V2 纯本地策略锁命中时，
   全部工具在打开数据库连接前以 `ZERO_EGRESS_BLOCKED` 硬拦截，绝不输出任何经营数据与金额。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import fields, is_dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from enum import Enum
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from shangmao.actions.loop import MAX_DAILY_PUSH_CAP, get_role_home_today_todos
from shangmao.api.cockpit_auth import (
    FINANCE_ROLES,
    ROLE_FORBIDDEN_KEY_FRAGMENTS,
    SENSITIVE_SALES_KEY_FRAGMENTS,
    STAFF_ROLE_SET,
    TAB_ROLES,
    ViewerContext,
    contains_sensitive_keys,
)
from shangmao.api.cockpit_queries import (
    CockpitFilters,
    _compute_period_summary,
    _filtered_sales_base_sql,
    _unallocated_header_return_scope,
    query_efficiency,
    query_operations,
    query_overview,
    query_products,
    query_weekly,
    resolve_filters,
    safe_ratio_pct,
)
from shangmao.api.cockpit_queries_l23 import query_expenses_roi, query_procurement
from shangmao.auth.network_info import detect_lan_ipv4_addresses, load_remote_access_config
from shangmao.config import config_directory
from shangmao.db.engine import app_engine
from shangmao.db.session import rls_session
from shangmao.diagnosis import (
    BusinessPosture,
    classify_query_and_select_skills,
    run_meta_thinking_diagnosis_from_db,
)
from shangmao.distill.health_gate import run_distill_health_gate
from shangmao.distill.quadrant_and_gaps import compute_distill_insights
from shangmao.finance.v2_wave1 import evaluate_self_funded_campaign_roi
from shangmao.finance.working_capital import query_working_capital_report
from shangmao.inventory.expiry_clearance_estimator import evaluate_expiry_clearance
from shangmao.modules.compiler import execute_module_spec
from shangmao.modules.store import ModuleNotFoundError, get_module_by_slug, list_visible_modules
from shangmao.money import round_cents_decimal, scenario_yuan_to_cents
from shangmao.ontology.concepts import stock_health_alerts
from shangmao.ontology.primitives import customer_dim_join_sql
from shangmao.reconcile.cost_evidence import COSTED_SALES_LINES_SQL, EFF_SALES_UNIT_COST_SQL
from shangmao.reconcile.master_dirty_checks import (
    MASTER_DIRTY_CHECKS,
    sanitize_master_dirty_for_role,
    scan_master_dirty_db,
)
from shangmao.reconcile.metrics import return_coverage_for_period
from shangmao.reconcile.safety_floor import (
    SAFETY_FLOOR_INVARIANTS,
    SafetyFloorAlert,
    evaluate_safety_floor,
)
from shangmao.remote_brain.client import is_zero_egress_locked
from shangmao.semantic.gross_margin_waterfall import (
    compute_gross_margin_waterfall_db,
    render_waterfall_summary,
)
from shangmao.targets.models import classify_target_period
from shangmao.targets.service import query_target_profit_overview
from shangmao.v2_runtime import (
    V2RuntimeContext,
    resolve_tenant_v2_runtime,
    sanitize_safety_floor_for_role,
    sanitize_today_actions_for_non_finance,
)

ALL_MCP_TOOL_NAMES: tuple[str, ...] = (
    "get_company_overview",
    "get_weekly_trend",
    "get_gross_margin_waterfall",
    "get_top_products_and_customers",
    "get_inventory_and_expiry_alerts",
    "get_safety_floor_and_dirty_check",
    "get_today_actions",
    "list_and_query_custom_boards",
    "get_cockpit_links",
    "run_growth_meta_diagnosis",
    "get_working_capital_and_aging",
    "search_entities",
    "get_returns_analysis",
    "get_profit_and_loss_ranking",
    "get_ar_and_fee_summary",
    "get_sales_rep_performance",
    "compare_periods_or_entities",
    "get_data_completeness_audit",
    "get_distill_insights",
    "get_target_and_rebate_progress",
    "get_roi_analysis",
)
_DATA_ONLY_ENVELOPE_TOOLS = frozenset(
    {
        "search_entities",
        "get_returns_analysis",
        "get_profit_and_loss_ranking",
        "get_ar_and_fee_summary",
        "get_sales_rep_performance",
        "compare_periods_or_entities",
        "get_data_completeness_audit",
        "get_distill_insights",
        "get_target_and_rebate_progress",
        "get_roi_analysis",
    }
)
_METHODOLOGY_KEYS = frozenset({"check_cost_level", "lowest_cost_check", "cost_level"})

_MCP_STATEMENT_TIMEOUT_MS = 10_000
_HARD_MAX_MISSING_COST_RATIO = Decimal("0.05")
_DEFAULT_SPLIT_DIMENSION = "brand_x_channel"
_VALID_DIRTY_CHECK_IDS: frozenset[str] = frozenset(c[0] for c in MASTER_DIRTY_CHECKS)
_VALID_SAFETY_INVARIANT_IDS: frozenset[str] = frozenset(inv[0] for inv in SAFETY_FLOOR_INVARIANTS)
_VALID_EXPIRY_TIERS: frozenset[str] = frozenset(
    {"expired", "ratio_breach", "tier_30d", "tier_45d", "tier_60d"}
)
_ALERT_SEVERITY_RANK: dict[str, int] = {"critical": 0, "high": 1, "warning": 2, "medium": 2}
_CALIBER_NOTICE = (
    "确定性只读数据库查询结果（与啄客AI网页驾驶舱同口径同引擎）；"
    "金额统一为整数分（*_cents）；缺失或未接入数据返回 null（NULL ≠ 0，严禁模型自行推算或补零）。"
)
ZERO_EGRESS_BLOCKED_CODE = "ZERO_EGRESS_BLOCKED"
_ROI_ANALYSIS_SCOPES = frozenset({"general_financial", "self_funded_campaign", "sku"})
_ROI_FORMULA_ID = "self_funded_campaign_incremental_gp_roi_v1"
_ROI_FORMULA_TEXT = (
    "活动增量 ROI(%) = 毛利增量（T+N 复盘期毛利一 − 基期日均毛利一 × 复盘天数）"
    "÷ 自费净投入 × 100"
)
_ROI_SCOPE_NOTE = (
    "仅支持 self_funded_campaign 活动增量口径；费销比、净销与毛利率不等于 ROI，"
    "前后期对照也不单独证明活动因果。"
)
_ROI_MISSING_EVIDENCE: dict[str, tuple[str, str]] = {
    "not_computable_missing_baseline": (
        "insufficient_benefit_evidence",
        "基期无有效订单明细，活动增量收益待核。",
    ),
    "not_computable_empty_window": (
        "insufficient_benefit_evidence",
        "活动期、基期或 T+N 复盘期无有效订单明细，活动增量收益待核。",
    ),
    "not_computable_missing_cost": (
        "insufficient_benefit_evidence",
        "缺有效成本或存在 0 成本占位，活动增量收益待核，绝不按 0 补齐。",
    ),
    "not_computable_post_review_reversal": (
        "insufficient_benefit_evidence",
        "发现跨期或跨窗口红冲，活动增量收益待核。",
    ),
    "not_computable_missing_campaign_fees": (
        "insufficient_cost_evidence",
        "缺少活动 ID 绑定的自担费用，自费净投入待核。",
    ),
    "not_computable_nonpositive_net_investment": (
        "insufficient_cost_evidence",
        "自费净投入不大于 0，活动投入与确认补偿待核。",
    ),
    "not_computable_unverified_fees": (
        "insufficient_cost_evidence",
        "费用凭证失衡或补偿冲突，费用凭证与自费净投入待核。",
    ),
    "not_computable_missing_scope": (
        "scope_mismatch",
        "活动商品与客户范围均缺失，不能用全公司同期变化评价活动投产。",
    ),
    "not_computable_overlapping_baseline": (
        "scope_mismatch",
        "活动期或复盘期与基期时间重叠，前后范围不一致。",
    ),
}
_ZERO_EGRESS_BLOCKED_MESSAGE = (
    f"{ZERO_EGRESS_BLOCKED_CODE}: 企业已启用零外传/纯本地模板模式，MCP 禁止输出经营数据与金额"
)
_DIM_NODE_NO_MATCH_DISCLOSURE = "未命中该线路订单或当前岗位无权查看；金额为 null，不按 0 解释。"


class ZeroEgressBlockedError(PermissionError):
    """MCP 零外传门禁拦截：消息以错误码 ZERO_EGRESS_BLOCKED 开头，不含任何经营数据。"""


def _today_shanghai() -> date:
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def _json_safe(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    if isinstance(obj, Enum):
        return obj.value
    if is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: _json_safe(getattr(obj, f.name)) for f in fields(obj)}
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_json_safe(v) for v in obj]
    return str(obj)


def _strip_forbidden_keys_for_role(
    obj: Any, role: str, *, preserve_methodology_fields: bool = False
) -> Any:
    fragments = ROLE_FORBIDDEN_KEY_FRAGMENTS.get(role, SENSITIVE_SALES_KEY_FRAGMENTS)
    if role not in FINANCE_ROLES:
        fragments = tuple(
            dict.fromkeys(
                (
                    *fragments,
                    "cost",
                    "margin",
                    "gross_profit",
                    "purchase_price",
                    "inversion",
                    "payable",
                )
            )
        )
    if not fragments:
        return obj
    if isinstance(obj, dict):
        return {
            k: _strip_forbidden_keys_for_role(
                v, role, preserve_methodology_fields=preserve_methodology_fields
            )
            for k, v in obj.items()
            if (preserve_methodology_fields and str(k).lower() in _METHODOLOGY_KEYS)
            or not any(frag in str(k).lower() for frag in fragments)
        }
    if isinstance(obj, list):
        return [
            _strip_forbidden_keys_for_role(
                v, role, preserve_methodology_fields=preserve_methodology_fields
            )
            for v in obj
        ]
    return obj


def _assert_role_clean(payload: Any, role: str, *, tool_name: str) -> None:
    hits = contains_sensitive_keys(payload, role)
    if tool_name == "run_growth_meta_diagnosis":
        hits = [key for key in hits if key.lower() not in _METHODOLOGY_KEYS]
    if hits:
        raise PermissionError(
            f"安全守门拦截：工具 {tool_name} 检测到岗位 {role} 禁止访问的敏感字段 {hits}"
        )


def _safety_alert_sort_key(alert: SafetyFloorAlert) -> tuple[int, int, int, str, str]:
    sev_rank = _ALERT_SEVERITY_RANK.get(alert.severity, 9)
    has_amt = 0 if alert.amount_cents is not None else 1
    neg_amt = -(alert.amount_cents) if alert.amount_cents is not None else 0
    first_doc = alert.evidence_docs[0] if alert.evidence_docs else ""
    return (sev_rank, has_amt, neg_amt, alert.invariant_id, first_doc)


def _parse_optional_date(raw: str, field_name: str) -> date | None:
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    try:
        return date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"{field_name} 必须为 YYYY-MM-DD 格式，收到 {raw!r}") from exc


def _gp1_agg_select_sql(alias: str = "", *, round_int: bool = False) -> str:
    """驾驶舱毛利一聚合的本地镜像；Track A 隔离下不得新增 core 反向依赖。"""
    p = f"{alias}." if alias else ""
    cost_kinds = "('sale', 'return', 'gift_sale', 'gift_return')"
    all_kinds = "('sale', 'return', 'return_header', 'gift_sale', 'gift_return')"
    gp1_expr = (
        f"COALESCE(SUM(CASE WHEN {p}kind IN {cost_kinds} AND {p}missing_cost_flag = 0"
        f" THEN {p}net_amount - {p}cost_amount ELSE 0 END), 0)"
    )
    cov_sales_expr = (
        f"COALESCE(SUM(CASE WHEN {p}kind IN {cost_kinds} AND {p}missing_cost_flag = 0"
        f" THEN {p}net_amount ELSE 0 END), 0)"
    )
    miss_rev_expr = (
        f"COALESCE(SUM(CASE WHEN {p}kind IN {all_kinds} AND {p}missing_cost_flag = 1"
        f" THEN {p}net_amount ELSE 0 END), 0)"
    )
    if round_int:
        return (
            f", CAST(ROUND({gp1_expr}) AS BIGINT) AS gp1_cents"
            f", CAST(ROUND({cov_sales_expr}) AS BIGINT) AS cov_cents"
            f", COALESCE(SUM(CASE WHEN {p}kind IN {cost_kinds} AND {p}missing_cost_flag = 0"
            f" THEN 1 ELSE 0 END), 0) AS cov_cost_rows"
            f", COALESCE(SUM(CASE WHEN {p}kind IN {all_kinds}"
            f" THEN {p}missing_cost_flag ELSE 0 END), 0) AS miss_cost_rows"
        )
    return (
        f"{gp1_expr} AS gp1_dec, "
        f"COALESCE(SUM(CASE WHEN {p}kind IN {cost_kinds} AND {p}missing_cost_flag = 0 "
        f"THEN 1 ELSE 0 END), 0) AS covered_cost_rows, "
        f"COALESCE(SUM(CASE WHEN {p}kind IN {all_kinds} "
        f"THEN {p}missing_cost_flag ELSE 0 END), 0) AS missing_cost_rows, "
        f"{miss_rev_expr} AS missing_cost_rev_dec, "
        f"{cov_sales_expr} AS covered_sales_dec, "
        f"COALESCE(SUM(CASE WHEN {p}kind IN {cost_kinds} AND {p}missing_cost_flag = 0 "
        f"THEN {p}cost_amount ELSE 0 END), 0) AS confirmed_cost_dec, "
        f"COALESCE(SUM(CASE WHEN {p}kind IN ('return', 'gift_return') "
        f"AND {p}missing_cost_flag = 0 THEN 1 ELSE 0 END), 0) AS covered_return_rows, "
        f"COALESCE(SUM(CASE WHEN {p}kind IN ('return', 'return_header', 'gift_return') "
        f"AND {p}missing_cost_flag = 1 THEN 1 ELSE 0 END), 0) AS unreversed_return_rows, "
        f"COALESCE(SUM(CASE WHEN {p}kind IN ('return', 'return_header', 'gift_return') "
        f"AND {p}missing_cost_flag = 1 THEN {p}return_amount ELSE 0 END), 0) "
        f"AS unreversed_return_dec, "
        f"COALESCE(SUM(CASE WHEN {p}kind IN ('sale', 'gift_sale') "
        f"AND {p}missing_cost_flag = 1 THEN 1 ELSE 0 END), 0) AS missing_sale_cost_rows"
    )


def _pnl_population_summary(
    rows: list[dict[str, Any]],
    *,
    entity_dim: str,
    return_coverage_complete: bool,
    isolated_wholesale_count: int | None = None,
) -> dict[str, Any]:
    evaluated = [row for row in rows if row.get("gross_profit_one_cents") is not None]
    losses = [row for row in evaluated if int(row["gross_profit_one_cents"]) < 0]
    return {
        "entity_dim": entity_dim,
        "total_active_entities": len(rows),
        "cost_verified_entities": len(evaluated),
        "loss_making_count": len(losses),
        "loss_making_total_gp1_cents": sum(
            int(row["gross_profit_one_cents"]) for row in losses
        ),
        "profitable_count": sum(
            1 for row in evaluated if int(row["gross_profit_one_cents"]) > 0
        ),
        "breakeven_zero_count": sum(
            1 for row in evaluated if int(row["gross_profit_one_cents"]) == 0
        ),
        "pending_cost_only_count": sum(
            1
            for row in rows
            if int(row.get("covered_cost_rows") or 0) == 0
            and int(row.get("missing_cost_rows") or 0) > 0
        ),
        "partial_cost_count": sum(
            1
            for row in rows
            if int(row.get("covered_cost_rows") or 0) > 0
            and int(row.get("missing_cost_rows") or 0) > 0
        ),
        "pending_return_coverage_count": 0 if return_coverage_complete else len(rows),
        "isolated_wholesale_count": isolated_wholesale_count,
    }


def _sort_entity_pnl_items(items: list[dict[str, Any]], sort_by: str) -> None:
    def identity(item: dict[str, Any]) -> str:
        return str(
            item.get("store_name")
            or item.get("customer_name")
            or item.get("region_name")
            or item.get("sku")
            or ""
        )

    if sort_by == "lowest_margin_pct":
        items.sort(
            key=lambda item: (
                item["gross_margin_one_pct"] is None,
                float(item["gross_margin_one_pct"] or 0),
                identity(item),
            )
        )
    elif sort_by == "highest_profit_cents":
        items.sort(
            key=lambda item: (
                item["gross_profit_one_cents"] is None,
                -int(item["gross_profit_one_cents"] or 0),
                identity(item),
            )
        )
    else:
        items.sort(
            key=lambda item: (
                item["gross_profit_one_cents"] is None,
                int(item["gross_profit_one_cents"] or 0),
                identity(item),
            )
        )


def _query_entity_pnl_data(
    session: Session,
    viewer: ViewerContext,
    filters: CockpitFilters,
    *,
    entity_dim: str,
    sort_by: str,
    keyword: str,
    dim_node: str,
    top_n: int,
) -> dict[str, Any]:
    if sort_by == "inversion_alerts":
        raise ValueError("inversion_alerts 仅支持 entity_dim='sku'")
    cte, params = _filtered_sales_base_sql(viewer, filters, include_cost=True)
    line_table = "filtered_lines"
    if dim_node:
        cte = _route_scoped_cte(cte)
        line_table = "scoped_lines"
    clean_keyword = keyword.strip()
    params.update(
        {
            "kw": clean_keyword,
            "kw_like": _ilike_contains(clean_keyword),
            "route_name": dim_node or None,
        }
    )
    region_join = ""
    region_select = "CAST(NULL AS text) AS region_name"
    region_group = ""
    role_filter = ""
    if entity_dim == "region":
        role_filter = "AND c.customer_role = 'terminal'"
        region_group = ", region_name"
        if filters.dim_key:
            dim_date = (
                "fl.bdate"
                if filters.dimension_as_of == "event_date"
                else "CAST(:as_of AS date)"
            )
            region_join = customer_dim_join_sql(
                dim_date, "fl.store_id", alias="pnl_dim", dim_param=":pnl_dim"
            )
            region_select = (
                "COALESCE(pnl_dim.name, NULLIF(TRIM(fl.route_name), ''), '未绑定线路')"
                " AS region_name"
            )
            params["pnl_dim"] = filters.dim_key
        else:
            region_select = "COALESCE(NULLIF(TRIM(fl.route_name), ''), '未填区域') AS region_name"
        keyword_sql = "AND (CAST(:kw AS text) = '' OR COALESCE("
        keyword_sql += (
            "pnl_dim.name, NULLIF(TRIM(fl.route_name), ''), '未绑定线路')"
            if filters.dim_key
            else "NULLIF(TRIM(fl.route_name), ''), '未填区域')"
        )
        keyword_sql += " ILIKE :kw_like ESCAPE '\\')"
    else:
        keyword_sql = "AND (CAST(:kw AS text) = '' OR c.name ILIKE :kw_like ESCAPE '\\')"
    rows_raw = (
        _execute_profit_query(
            session,
            text(
                f"""
                {cte},
                entity_agg AS (
                    SELECT c.customer_id, c.name AS customer_name, c.customer_role,
                           {region_select},
                           COALESCE(SUM(fl.gross_sale_amount), 0) AS gross_dec,
                           COALESCE(SUM(fl.return_amount), 0) AS return_dec,
                           COALESCE(SUM(fl.net_amount), 0) AS net_dec,
                           COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                               THEN fl.doc_no END) AS order_count,
                           {_gp1_agg_select_sql("fl")}
                    FROM {line_table} fl
                    JOIN std_customers c
                      ON c.tenant_id = :t AND c.customer_id = fl.store_id
                    {region_join}
                    WHERE 1 = 1 {role_filter} {keyword_sql}
                    GROUP BY c.customer_id, c.name, c.customer_role {region_group}
                )
                SELECT * FROM entity_agg WHERE order_count > 0
                """
            ),
            params,
        )
        .mappings()
        .all()
    )
    rows: list[dict[str, Any]] = [dict(row) for row in rows_raw]
    isolated_wholesale_count: int | None = None
    if entity_dim == "store":
        isolated_wholesale_count = sum(
            1 for row in rows if row["customer_role"] == "sub_distributor"
        )
        rows = [row for row in rows if row["customer_role"] == "terminal"]
    if entity_dim == "region":
        grouped: dict[str, dict[str, Any]] = {}
        decimal_keys = (
            "gross_dec",
            "return_dec",
            "net_dec",
            "gp1_dec",
            "covered_sales_dec",
            "missing_cost_rev_dec",
            "confirmed_cost_dec",
            "unreversed_return_dec",
        )
        count_keys = (
            "covered_cost_rows",
            "missing_cost_rows",
            "covered_return_rows",
            "unreversed_return_rows",
            "missing_sale_cost_rows",
            "order_count",
        )
        for row in rows:
            name = str(row["region_name"])
            target = grouped.setdefault(
                name,
                {
                    "region_name": name,
                    "customer_role": "terminal",
                    **{key: Decimal(0) for key in decimal_keys},
                    **dict.fromkeys(count_keys, 0),
                },
            )
            for key in decimal_keys:
                target[key] += Decimal(str(row.get(key) or 0))
            for key in count_keys:
                target[key] += int(row.get(key) or 0)
        rows = list(grouped.values())

    ret_cov = return_coverage_for_period(
        session, viewer.tenant_id, filters.period_start, filters.period_end
    )
    has_unallocated_header = False
    if filters.sku or filters.category:
        has_unallocated_header, _, _ = _unallocated_header_return_scope(
            session, viewer, filters
        )
    ret_complete = bool(ret_cov["complete"]) and not has_unallocated_header
    route_matched = bool(rows) if dim_node else True
    items: list[dict[str, Any]] = []
    for row in rows:
        covered = int(row["covered_cost_rows"] or 0)
        missing = int(row["missing_cost_rows"] or 0)
        gp1 = round_cents_decimal(Decimal(str(row["gp1_dec"] or 0)))
        covered_sales = round_cents_decimal(Decimal(str(row["covered_sales_dec"] or 0)))
        can_evaluate = ret_complete and route_matched and covered > 0
        gross = round_cents_decimal(Decimal(str(row["gross_dec"] or 0)))
        returns = round_cents_decimal(Decimal(str(row["return_dec"] or 0)))
        net = round_cents_decimal(Decimal(str(row["net_dec"] or 0)))
        item: dict[str, Any] = {
            "gross_sales_cents": gross,
            "returns_cents": returns if ret_complete else None,
            "net_sales_cents": net if ret_complete and route_matched else None,
            "covered_sales_cents": covered_sales,
            "gross_profit_one_cents": gp1 if can_evaluate else None,
            "gross_margin_one_pct": (
                safe_ratio_pct(gp1, covered_sales) if can_evaluate else None
            ),
            "return_rate_pct": safe_ratio_pct(returns, gross) if ret_complete else None,
            "covered_cost_rows": covered,
            "missing_cost_rows": missing,
            "cost_coverage_status": (
                "unverified_returns"
                if not ret_complete
                else "pending"
                if covered == 0
                else "partial"
                if missing > 0
                else "verified"
            ),
        }
        if entity_dim == "region":
            item["region_name"] = str(row["region_name"])
        else:
            cust_role = str(row["customer_role"])
            item.update(
                {
                    "customer_id": int(row["customer_id"]),
                    "store_key": str(row["customer_id"]),
                    "customer_name": str(row["customer_name"]),
                    "customer_type": cust_role,
                }
            )
            if cust_role == "terminal":
                item["store_name"] = str(row["customer_name"])
        items.append(item)
    _sort_entity_pnl_items(items, sort_by)
    evaluated_gp = [
        int(item["gross_profit_one_cents"])
        for item in items
        if item["gross_profit_one_cents"] is not None
    ]
    summary_gp = sum(evaluated_gp) if evaluated_gp else None
    covered_sales_total = sum(int(item["covered_sales_cents"]) for item in items)
    data: dict[str, Any] = {
        "period": _period_payload(filters),
        "scope": {
            "dim_node": dim_node or None,
            "route_filter_applied": bool(dim_node),
            "matched": route_matched if dim_node else None,
        },
        "summary": {
            "net_sales_cents": (
                sum(int(item["net_sales_cents"]) for item in items)
                if ret_complete and route_matched
                else None
            ),
            "gross_profit_one_cents": summary_gp,
            "gross_margin_one_pct": (
                safe_ratio_pct(summary_gp, covered_sales_total)
                if summary_gp is not None
                else None
            ),
            "covered_cost_rows": sum(int(item["covered_cost_rows"]) for item in items),
            "total_cost_rows": sum(
                int(item["covered_cost_rows"]) + int(item["missing_cost_rows"])
                for item in items
            ),
            "missing_cost_rows": sum(int(item["missing_cost_rows"]) for item in items),
            "cost_coverage_status": (
                "unverified_returns"
                if not ret_complete
                else "none"
                if not items
                else "partial"
                if any(int(item["missing_cost_rows"]) > 0 for item in items)
                else "complete"
            ),
        },
        "population_summary": _pnl_population_summary(
            items,
            entity_dim=entity_dim,
            return_coverage_complete=ret_complete and route_matched,
            isolated_wholesale_count=isolated_wholesale_count,
        ),
        "items": items[:top_n],
        "inversion_items": [],
        "sample_doc_refs": [],
    }
    if not route_matched:
        data["disclosure"] = _DIM_NODE_NO_MATCH_DISCLOSURE
    return data


def _ilike_contains(value: str) -> str:
    """生成字面量 ILIKE contains 参数，禁用用户输入中的通配符注入。"""
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _route_attribution_ctes() -> str:
    """集合式事件线路归属：每个唯一门店×退货日仅做两路索引 LATERAL 查询。"""
    return """
    return_route_keys AS MATERIALIZED (
        SELECT DISTINCT fl.store_id, fl.bdate
        FROM filtered_lines fl
        WHERE fl.kind IN ('return', 'gift_return', 'return_header')
    ),
    return_route_attribution AS MATERIALIZED (
        SELECT rk.store_id, rk.bdate, latest_order.route_name
        FROM return_route_keys rk
        LEFT JOIN LATERAL (
            SELECT candidate.route_name
            FROM (
                SELECT NULLIF(TRIM(o.route_name), '') AS route_name,
                       o.business_date, o.order_id
                FROM std_sales_orders o
                WHERE o.tenant_id = :t
                  AND o.order_status = 'confirmed' AND NOT o.is_reversal
                  AND o.delivery_store_id = rk.store_id
                  AND o.business_date <= rk.bdate
                UNION ALL
                SELECT NULLIF(TRIM(o.route_name), '') AS route_name,
                       o.business_date, o.order_id
                FROM std_sales_orders o
                WHERE o.tenant_id = :t
                  AND o.order_status = 'confirmed' AND NOT o.is_reversal
                  AND o.delivery_store_id IS NULL
                  AND o.billing_customer_id = rk.store_id
                  AND o.business_date <= rk.bdate
            ) candidate
            ORDER BY candidate.business_date DESC, candidate.order_id DESC
            LIMIT 1
        ) latest_order ON TRUE
    )
    """


def _route_scoped_cte(base_cte: str) -> str:
    """在权威销售/退货 CTE 上追加快照无关的事件线路过滤与未归属证据。"""
    return f"""
    {base_cte},
    {_route_attribution_ctes()},
    routed_lines AS MATERIALIZED (
        SELECT fl.*,
               CASE
                   WHEN fl.kind IN ('sale', 'gift_sale') THEN fl.route_name
                   WHEN fl.kind IN ('return', 'gift_return', 'return_header')
                       THEN rra.route_name
                   ELSE NULL
               END AS event_route
        FROM filtered_lines fl
        LEFT JOIN return_route_attribution rra
          ON rra.store_id = fl.store_id AND rra.bdate = fl.bdate
         AND fl.kind IN ('return', 'gift_return', 'return_header')
    ),
    scoped_lines AS (
        SELECT * FROM routed_lines WHERE event_route = CAST(:route_name AS text)
    )
    """


def _is_query_timeout(exc: DBAPIError) -> bool:
    orig = getattr(exc, "orig", None)
    sqlstate = str(getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None) or "")
    return sqlstate in {"57014", "25P03"} or type(orig).__name__ == "QueryCanceled"


def _execute_profit_query(session: Session, statement: Any, params: dict[str, Any]) -> Any:
    """毛利大区间查询失败时只返回安全、可执行的降级提示。"""
    try:
        return session.execute(statement, params)
    except DBAPIError as exc:
        if _is_query_timeout(exc):
            raise ValueError("查询区间跨度较大，请缩小起止日期（如按单月查询）后重试") from None
        raise ValueError("毛利亏损查询暂时不可用，请缩小查询区间或稍后重试") from None


_VALID_ENTITY_TYPES = frozenset({"brands", "products", "categories", "customers", "regions"})
_VALID_COMPARE_MODES = frozenset(
    {"period_mom", "period_custom", "region", "brand_keyword", "category", "store"}
)


def _period_payload(filters: CockpitFilters) -> dict[str, str]:
    return {
        "period_start": filters.period_start,
        "period_end": filters.period_end,
        "as_of_date": filters.as_of_date,
    }


def _previous_month_bounds(filters: CockpitFilters) -> tuple[str, str]:
    """返回当前区间首月之前的完整自然月（period_end 为排他日期）。"""
    current_start = date.fromisoformat(filters.period_start)
    right_end = current_start.replace(day=1)
    previous_last = right_end - timedelta(days=1)
    return previous_last.replace(day=1).isoformat(), right_end.isoformat()


def _stock_sample(item: dict[str, Any]) -> dict[str, Any]:
    """库存样本只投影非财务字段，避免把批次成本带进任何岗位。"""
    keys = (
        "warehouse_name",
        "sku",
        "product_name",
        "base_category",
        "on_hand",
        "available",
        "daily_avg_base_qty",
        "days_of_supply",
        "stock_status",
        "expiry_status",
        "expiry_date",
        "days_to_expiry",
    )
    return {key: item.get(key) for key in keys}


def _latest_inventory_coverage(
    session: Session,
    tenant_id: str,
    as_of: date,
    *,
    include_cost: bool,
) -> dict[str, Any]:
    missing_cost_sql = (
        "COUNT(*) FILTER (WHERE s.on_hand > 0 AND (s.cost_source IN ('missing', 'conflict') "
        "OR (COALESCE(s.book_value_cents, 0) <= 0 "
        "AND COALESCE(s.unit_cost_cents, 0) <= 0)))"
        if include_cost
        else "CAST(NULL AS BIGINT)"
    )
    row = (
        session.execute(
            text(
                f"""
                WITH latest_day AS (
                    SELECT MAX(snapshot_date) AS snapshot_date
                    FROM std_inventory_snapshots
                    WHERE tenant_id = :t AND snapshot_date <= :as_of
                )
                SELECT COUNT(*) AS total_rows,
                       COUNT(*) FILTER (WHERE s.on_hand > 0) AS in_stock_rows,
                       COUNT(*) FILTER (WHERE s.on_hand <= 0) AS zero_or_neg_stock_rows,
                       COUNT(*) FILTER (
                           WHERE s.on_hand > 0
                             AND (NOT w.is_sellable OR w.warehouse_type = 'damaged')
                       ) AS unsellable_in_stock_rows,
                       COUNT(*) FILTER (
                           WHERE s.on_hand > 0 AND s.expiry_date IS NULL
                       ) AS missing_expiry_rows,
                       COUNT(*) FILTER (
                           WHERE s.on_hand > 0 AND s.expiry_date IS NULL
                             AND w.is_sellable AND w.warehouse_type <> 'damaged'
                       ) AS sellable_in_stock_missing_rows,
                       ARRAY_AGG(DISTINCT s.snapshot_date ORDER BY s.snapshot_date)
                         AS snapshot_dates,
                       {missing_cost_sql} AS missing_cost_rows
                FROM std_inventory_snapshots s
                JOIN latest_day ld ON ld.snapshot_date = s.snapshot_date
                JOIN std_warehouses w
                  ON w.tenant_id = s.tenant_id AND w.warehouse_id = s.warehouse_id
                WHERE s.tenant_id = :t
                """
            ),
            {"t": tenant_id, "as_of": as_of},
        )
        .mappings()
        .one()
    )
    total = int(row["total_rows"] or 0)
    in_stock = int(row["in_stock_rows"] or 0)
    zero_or_neg = int(row["zero_or_neg_stock_rows"] or 0)
    missing = int(row["missing_expiry_rows"] or 0)
    covered = in_stock - missing
    status = (
        "complete" if in_stock > 0 and missing == 0 else ("partial" if covered > 0 else "missing")
    )
    note = (
        f"最新库存共 {in_stock} 个在库品项（总记录 {total} 行，含 {zero_or_neg} 行零/负库存），"
        f"其中 {missing} 个在库品项未在源 ERP 维护效期，临期/过期状态待核，严禁报 0 批。"
        if missing > 0
        else (
            f"最新库存共 {in_stock} 个在库品项（总记录 {total} 行，含 {zero_or_neg} 行零/负库存），"
            "全部在库品项均已维护源 ERP 效期。"
            if total > 0
            else "无库存快照，效期覆盖待核。"
        )
    )
    result: dict[str, Any] = {
        "total_rows": total,
        "in_stock_rows": in_stock,
        "zero_or_neg_stock_rows": zero_or_neg,
        "unsellable_in_stock_rows": int(row["unsellable_in_stock_rows"] or 0),
        "missing_expiry_rows": missing,
        "sellable_in_stock_missing_rows": int(row["sellable_in_stock_missing_rows"] or 0),
        "covered_rows": covered,
        "snapshot_dates": [str(value) for value in (row["snapshot_dates"] or [])],
        "snapshot_scope": (
            "与网页参谋一致：全仓不晚于截数日的统一最新快照日；效期缺口仅统计 on_hand > 0"
        ),
        "status": status,
        "note": note,
    }
    if include_cost:
        result["missing_cost_rows"] = int(row["missing_cost_rows"] or 0)
    return result


def _resolve_cockpit_filters(
    session: Session,
    viewer: ViewerContext,
    *,
    period_start: str = "",
    period_end: str = "",
    preset: str = "",
    as_of_date: str = "",
    dim_key: str = "",
    dim_node: str = "",
    dimension_as_of: str = "event_date",
    warehouse: str = "",
    sku: str = "",
    category: str = "",
) -> CockpitFilters:
    ps = (period_start or "").strip() or None
    pe = (period_end or "").strip() or None
    pr = (preset or "").strip() or None
    aod = (as_of_date or "").strip() or None
    if bool(ps) != bool(pe):
        raise ValueError("period_start 与 period_end 必须成对传入")
    if ps and pe and date.fromisoformat(ps) >= date.fromisoformat(pe):
        raise ValueError("period_start 必须早于 period_end")
    if pr is not None and pr not in {"7d", "30d"}:
        raise ValueError("preset 仅支持 '7d' 或 '30d'")
    if aod:
        date.fromisoformat(aod)
    dim_asof: Literal["event_date", "current"] = (
        "current" if (dimension_as_of or "").strip() == "current" else "event_date"
    )
    return resolve_filters(
        session,
        viewer,
        period_start=ps,
        period_end=pe,
        preset=pr,
        as_of_date=aod,
        dim_key=(dim_key or "").strip() or None,
        dim_node=(dim_node or "").strip() or None,
        dimension_as_of=dim_asof,
        warehouse=(warehouse or "").strip() or None,
        sku=(sku or "").strip() or None,
        category=(category or "").strip() or None,
    )


def _load_runtime(config_root: Path, tenant_id: str) -> V2RuntimeContext | None:
    """复用统一租户 V2 锁解析器：root/<t> → tenants/<t> → customers/<t> → root。"""
    ctx, _used = resolve_tenant_v2_runtime(config_root, tenant_id)
    return ctx


def _wrap_envelope(
    tool_name: str,
    viewer: ViewerContext,
    payload: dict[str, Any],
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "tool": tool_name,
        "role": viewer.role,
        "tenant_id": viewer.tenant_id,
        "null_semantics": "NULL != 0：缺失、未接入或覆盖不完整时不返回 0，必须标待核。",
        "caliber_notice": _CALIBER_NOTICE,
    }
    if tool_name in _DATA_ONLY_ENVELOPE_TOOLS:
        # 新增工具只保留一份业务载荷，禁止 data + **payload 双写。
        out["data"] = payload
    else:
        # 既有工具保持扁平契约；overview/weekly 的 data 是查询载荷自身字段。
        out["viewer"] = {
            "tenant_id": viewer.tenant_id,
            "user_id": viewer.user_id,
            "role": viewer.role,
            "display_name": viewer.display_name or viewer.user_id,
            "read_only": True,
        }
        out.update(payload)
    _assert_role_clean(out, viewer.role, tool_name=tool_name)
    return out


class ShangmaoMcpToolset:
    """商贸Bot 确定性只读 MCP 21 个工具实现（零 LLM 算账、全 RLS 只读事务）。"""

    def __init__(
        self,
        viewer_resolver: Callable[[], ViewerContext],
        *,
        config_dir: Path | None = None,
        engine: Engine | None = None,
        default_web_base_url: str = "http://127.0.0.1:8000",
        request_context: Any = None,
    ) -> None:
        self._viewer_resolver = viewer_resolver
        self._config_root = config_directory(config_dir)
        self._engine = engine
        self._default_web_base_url = default_web_base_url.rstrip("/")
        self._request_context = request_context

    def _statement_timeout_ms(self) -> int:
        if self._request_context is None:
            return _MCP_STATEMENT_TIMEOUT_MS
        self._request_context.check()
        remaining_ms = max(1, int(self._request_context.remaining() * 1000))
        return min(_MCP_STATEMENT_TIMEOUT_MS, remaining_ms)

    def _eng(self) -> Engine:
        return self._engine if self._engine is not None else app_engine()

    def _resolve_viewer(self) -> ViewerContext:
        """全部工具统一经此取得访问者：身份解析后立即执行零外传门禁，确保 21 个工具无遗漏。"""
        if self._request_context is not None:
            self._request_context.check()
        viewer = self._viewer_resolver()
        self._assert_zero_egress_allowed(viewer)
        return viewer

    def _assert_zero_egress_allowed(self, viewer: ViewerContext) -> None:
        """统一 Fail-Closed 零外传门禁，必须在打开数据库连接或查询任何经营数据之前调用。"""
        locked, reason = is_zero_egress_locked(viewer.tenant_id, self._config_root)
        if locked:
            raise ZeroEgressBlockedError(f"{_ZERO_EGRESS_BLOCKED_MESSAGE}（原因：{reason}）")

    # ── 工具 1：经营全貌核心 KPI 与环比 ─────────────────────────────────────────
    def get_company_overview(
        self,
        *,
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        dim_key: str = "",
        dim_node: str = "",
        warehouse: str = "",
        category: str = "",
        sku: str = "",
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        self._assert_zero_egress_allowed(viewer)
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            filters = _resolve_cockpit_filters(
                session,
                viewer,
                period_start=period_start,
                period_end=period_end,
                preset=preset,
                as_of_date=as_of_date,
                dim_key=dim_key,
                dim_node=dim_node,
                warehouse=warehouse,
                category=category,
                sku=sku,
            )
            env = query_overview(session, viewer, filters).model_dump(mode="json")
        return _wrap_envelope("get_company_overview", viewer, env)

    # ── 工具 2：周度经营趋势 ──────────────────────────────────────────────────
    def get_weekly_trend(
        self,
        *,
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        dim_key: str = "",
        dim_node: str = "",
        warehouse: str = "",
        category: str = "",
        sku: str = "",
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        self._assert_zero_egress_allowed(viewer)
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            filters = _resolve_cockpit_filters(
                session,
                viewer,
                period_start=period_start,
                period_end=period_end,
                preset=preset,
                as_of_date=as_of_date,
                dim_key=dim_key,
                dim_node=dim_node,
                warehouse=warehouse,
                category=category,
                sku=sku,
            )
            env = query_weekly(session, viewer, filters).model_dump(mode="json")
        return _wrap_envelope("get_weekly_trend", viewer, env)

    # ── 工具 3：L1 三因子毛利瀑布（业务员/运营/供应链硬拦截 403）──────────────────
    def get_gross_margin_waterfall(
        self,
        *,
        baseline_period: str,
        current_period: str,
        split_dimension: str = "",
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        self._assert_zero_egress_allowed(viewer)
        if viewer.role not in FINANCE_ROLES:
            raise PermissionError(
                f"403: 当前岗位（{viewer.role}）无权查看 L1 毛利瀑布（仅限老板/财务/管理员）"
            )
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            runtime = _load_runtime(self._config_root, viewer.tenant_id)
            dim = (split_dimension or "").strip() or (
                runtime.waterfall_split_dimension
                if runtime is not None
                else _DEFAULT_SPLIT_DIMENSION
            )
            ratio_max = (
                min(runtime.missing_cost_sales_ratio_max, _HARD_MAX_MISSING_COST_RATIO)
                if runtime is not None
                else _HARD_MAX_MISSING_COST_RATIO
            )
            report = compute_gross_margin_waterfall_db(
                session,
                viewer.tenant_id,
                baseline_period=baseline_period.strip(),
                current_period=current_period.strip(),
                split_dimension=dim,
                max_missing_cost_sales_ratio=ratio_max,
            )
        payload: dict[str, Any] = dict(report.to_internal_payload())
        payload["summary_text"] = render_waterfall_summary(report)
        payload["v2_lock_applied"] = runtime is not None
        return _wrap_envelope("get_gross_margin_waterfall", viewer, payload)

    # ── 工具 4：畅滞销商品与门店/线路排行（按岗位自动脱敏与片区 RLS）──────────────
    def get_top_products_and_customers(
        self,
        *,
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        dim_key: str = "",
        dim_node: str = "",
        warehouse: str = "",
        category: str = "",
        sku: str = "",
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        self._assert_zero_egress_allowed(viewer)
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            filters = _resolve_cockpit_filters(
                session,
                viewer,
                period_start=period_start,
                period_end=period_end,
                preset=preset,
                as_of_date=as_of_date,
                dim_key=dim_key,
                dim_node=dim_node,
                warehouse=warehouse,
                category=category,
                sku=sku,
            )
            products_env = query_products(session, viewer, filters).model_dump(mode="json")
            operations_env = query_operations(session, viewer, filters).model_dump(mode="json")
        product_data = products_env.get("data")
        sku_items = product_data.get("sku_items", []) if isinstance(product_data, dict) else []
        kpi = product_data.get("kpi", {}) if isinstance(product_data, dict) else {}
        sku_net_ok = isinstance(kpi, dict) and kpi.get("return_coverage_status") == "complete"
        ranked: list[dict[str, Any]] = []
        slow_moving: list[dict[str, Any]] = []
        if sku_net_ok and isinstance(sku_items, list):
            # 只排序独立副本，严禁改写网页 products 的 sku_items / pareto。
            ranked = sorted(
                (dict(item) for item in sku_items if isinstance(item, dict)),
                key=lambda item: (
                    -int(item.get("net_sales_cents") or 0),
                    str(item.get("sku") or ""),
                ),
            )
            for item in sorted(
                ranked,
                key=lambda row: (
                    int(row.get("net_sales_cents") or 0),
                    int(row.get("recent_7d_daily_cents") or 0),
                    str(row.get("sku") or ""),
                ),
            )[:10]:
                gross = int(item.get("gross_sales_cents") or 0)
                net = int(item.get("net_sales_cents") or 0)
                return_only = gross <= 0 and net < 0
                slow_moving.append(
                    {
                        "sku": str(item.get("sku") or ""),
                        "product_name": str(item.get("product_name") or ""),
                        "base_category": item.get("base_category"),
                        "kind": "return_only" if return_only else "low_turnover",
                        "gross_sales_cents": item.get("gross_sales_cents"),
                        "net_sales_cents": item.get("net_sales_cents"),
                        "recent_7d_daily_cents": item.get("recent_7d_daily_cents"),
                        "ordered_terminals": item.get("ordered_terminals"),
                        "slow_reason": (
                            "期间只有退货、没有正向销售，优先核查退货回冲"
                            if return_only
                            else "期间零/低正向动销，结合近 7 日动销与库存复核"
                        ),
                    }
                )
        return _wrap_envelope(
            "get_top_products_and_customers",
            viewer,
            {
                "products": products_env,
                "operations": operations_env,
                "top_products_by_net_sales": ranked[:50] if sku_net_ok else None,
                "top_products_by_net_sales_total_count": len(ranked) if sku_net_ok else None,
                "top_products_by_net_sales_status": "complete" if sku_net_ok else "待核",
                "top_products_by_net_sales_note": (
                    "按已核实净销售额降序保留前 50 条；products 载荷与网页 "
                    "/api/workbench/products 完全一致。"
                    if sku_net_ok
                    else "退货覆盖不全或存在无法分摊单头退货，单品净销待核，不生成畅销榜。"
                ),
                "slow_moving_products": slow_moving if sku_net_ok else [],
            },
        )

    # ── 工具 5：库存健康与临期预警（按岗位严格隔离成本与估值）────────────────────
    def get_inventory_and_expiry_alerts(
        self,
        *,
        as_of_date: str = "",
        tier: str = "",
        limit: int = 50,
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        self._assert_zero_egress_allowed(viewer)
        eff_day = _parse_optional_date(as_of_date, "as_of_date") or _today_shanghai()
        norm_tier = (tier or "").strip() or None
        if norm_tier is not None and norm_tier not in _VALID_EXPIRY_TIERS:
            raise ValueError(f"tier 不在允许枚举 {sorted(_VALID_EXPIRY_TIERS)} 内")
        clamped_limit = max(1, min(200, int(limit)))

        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            concept = stock_health_alerts(session, viewer.tenant_id, as_of_date=eff_day)
            expiry_coverage = _latest_inventory_coverage(
                session,
                viewer.tenant_id,
                eff_day,
                include_cost=viewer.role in FINANCE_ROLES,
            )
            overstock_samples = [
                _stock_sample(dict(item))
                for item in sorted(
                    (
                        item
                        for item in concept.items
                        if item.get("stock_status") == "overstock_risk"
                    ),
                    key=lambda item: (
                        -(float(item.get("days_of_supply") or 0)),
                        str(item.get("sku") or ""),
                    ),
                )[:8]
            ]
            stockout_samples = [
                _stock_sample(dict(item))
                for item in sorted(
                    (item for item in concept.items if item.get("stock_status") == "stockout_risk"),
                    key=lambda item: (
                        float(item.get("days_of_supply") or 0),
                        str(item.get("sku") or ""),
                    ),
                )[:8]
            ]
            if viewer.role not in STAFF_ROLE_SET:
                # 业务员：只读安全非成本库存提醒，不触碰采购单、成本价与清库成本估值
                safe_alerts = [
                    _strip_forbidden_keys_for_role(_json_safe(item), viewer.role)
                    for item in list(concept.items)[:clamped_limit]
                ]
                payload: dict[str, Any] = {
                    "as_of_date": eff_day.isoformat(),
                    "stock_alerts": safe_alerts,
                    "expiry_coverage": expiry_coverage,
                    "overstock_samples": overstock_samples,
                    "stockout_samples": stockout_samples,
                    "expiry_clearance": None,
                    "disclosures": [
                        concept.disclosure.caliber_note,
                        (
                            "当前岗位（sales）仅展示商品可售库存状态，"
                            "采购单价、库存估值与临期清库成本测算仅对管理/财务/供应链开放。"
                        ),
                    ],
                }
                return _wrap_envelope("get_inventory_and_expiry_alerts", viewer, payload)

            filters = _resolve_cockpit_filters(session, viewer, as_of_date=eff_day.isoformat())
            proc_env = query_procurement(session, viewer, filters).model_dump(mode="json")
            runtime = _load_runtime(self._config_root, viewer.tenant_id)
            exp_report = evaluate_expiry_clearance(
                session,
                viewer.tenant_id,
                as_of_date=eff_day,
                rule=(runtime.expiry_tier_rule if runtime is not None else None),
                discount_assumptions=(
                    runtime.clearance_discount_assumptions if runtime is not None else None
                ),
            )
            batches = list(exp_report.sellable_near_expiry)
            if norm_tier is not None:
                batches = [b for b in batches if b.tier == norm_tier]
            exp_payload: dict[str, Any] = dict(_json_safe(exp_report))
            exp_payload["sellable_near_expiry"] = _json_safe(batches[:clamped_limit])
            exp_payload["total_sellable_batches"] = len(exp_report.sellable_near_expiry)
            exp_payload["matching_batches"] = len(batches)
            exp_payload["returned_count"] = min(len(batches), clamped_limit)
            exp_payload["truncated"] = len(batches) > clamped_limit
            if viewer.role in {"ops", "scm"}:
                exp_payload = dict(_strip_forbidden_keys_for_role(exp_payload, viewer.role))

        return _wrap_envelope(
            "get_inventory_and_expiry_alerts",
            viewer,
            {
                "as_of_date": eff_day.isoformat(),
                "procurement": proc_env,
                "expiry_coverage": expiry_coverage,
                "overstock_samples": overstock_samples,
                "stockout_samples": stockout_samples,
                "expiry_clearance": exp_payload,
            },
        )

    # ── 工具 6：资金安全带与主数据体检（业务员硬拦截 403）────────────────────────
    def get_safety_floor_and_dirty_check(
        self,
        *,
        as_of_date: str = "",
        limit: int = 50,
        invariant_id: str = "",
        check_id: str = "",
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        self._assert_zero_egress_allowed(viewer)
        if viewer.role not in STAFF_ROLE_SET:
            raise PermissionError(
                f"403: 当前岗位（{viewer.role}）无权查看资金安全带与主数据体检"
                "（仅限老板/管理员/财务/运营/供应链）"
            )
        eff_day = _parse_optional_date(as_of_date, "as_of_date") or _today_shanghai()
        clamped_limit = max(1, min(200, int(limit)))
        norm_inv = (invariant_id or "").strip() or None
        if norm_inv is not None and norm_inv not in _VALID_SAFETY_INVARIANT_IDS:
            raise ValueError(f"invariant_id 不在资金安全带 6 项白名单内：{norm_inv!r}")
        norm_chk = (check_id or "").strip() or None
        if norm_chk is not None and norm_chk not in _VALID_DIRTY_CHECK_IDS:
            raise ValueError(f"check_id 不在主数据 8 类白名单内：{norm_chk!r}")

        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            raw_sf = evaluate_safety_floor(session, viewer.tenant_id, as_of_date=eff_day)
            sf_report = sanitize_safety_floor_for_role(raw_sf, viewer.role)
            raw_dirty = scan_master_dirty_db(session, viewer.tenant_id, as_of_date=eff_day)
            dirty_report = sanitize_master_dirty_for_role(raw_dirty, viewer.role)

        all_alerts = list(sf_report.alerts)
        matching_sf = (
            [a for a in all_alerts if a.invariant_id == norm_inv]
            if norm_inv is not None
            else all_alerts
        )
        matching_sf_sorted = sorted(matching_sf, key=_safety_alert_sort_key)
        sf_out = {
            "as_of_date": sf_report.as_of_date.isoformat(),
            "alerts": _json_safe(matching_sf_sorted[:clamped_limit]),
            "disclosures": list(sf_report.disclosures),
            "cannot_be_disabled": sf_report.cannot_be_disabled,
            "total_alerts": len(all_alerts),
            "matching_alerts": len(matching_sf_sorted),
            "returned_count": min(len(matching_sf_sorted), clamped_limit),
            "truncated": len(matching_sf_sorted) > clamped_limit,
            "counts_by_invariant": dict(
                sorted(Counter(a.invariant_id for a in all_alerts).items())
            ),
            "critical_count": sum(1 for a in all_alerts if a.severity == "critical"),
            "warning_count": sum(1 for a in all_alerts if a.severity == "warning"),
        }

        ranked_dirty = (
            [f for f in dirty_report.todo_ranked if f.check_id == norm_chk]
            if norm_chk is not None
            else list(dirty_report.todo_ranked)
        )
        dirty_out = {
            "blocking_count": dirty_report.blocking_count,
            "findings": _json_safe(ranked_dirty[:clamped_limit]),
            "disclosures": list(dirty_report.disclosures),
            "unconfirmed_checks": list(dirty_report.unconfirmed_checks),
            "data_complete": dirty_report.data_complete,
            "total_findings": len(dirty_report.findings),
            "matching_findings": len(ranked_dirty),
            "returned_count": min(len(ranked_dirty), clamped_limit),
            "truncated": len(ranked_dirty) > clamped_limit,
            "counts_by_check": dict(
                sorted(Counter(f.check_id for f in dirty_report.findings).items())
            ),
        }
        return _wrap_envelope(
            "get_safety_floor_and_dirty_check",
            viewer,
            {"safety_floor": sf_out, "master_dirty": dirty_out},
        )

    # ── 工具 7：本人岗位今日要办 ──────────────────────────────────────────────
    def get_today_actions(
        self,
        *,
        as_of_date: str = "",
        daily_cap: int = MAX_DAILY_PUSH_CAP,
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        self._assert_zero_egress_allowed(viewer)
        eff_day = _parse_optional_date(as_of_date, "as_of_date") or _today_shanghai()
        cap = min(max(int(daily_cap), 1), MAX_DAILY_PUSH_CAP)
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            runtime = _load_runtime(self._config_root, viewer.tenant_id)
            if runtime is not None:
                cap = min(cap, runtime.daily_push_cap)
            report = get_role_home_today_todos(
                session,
                viewer.tenant_id,
                role=viewer.role,
                user_id=viewer.user_id,
                as_of_date=eff_day,
                daily_push_cap=cap,
                unlocked_capability_bits=(
                    runtime.unlocked_card_bits if runtime is not None else None
                ),
            )
        payload: dict[str, Any] = dict(_json_safe(report))
        payload["v2_lock_applied"] = runtime is not None
        if viewer.role not in {"boss", "finance", "admin"}:
            payload = sanitize_today_actions_for_non_finance(payload, viewer.role)
        return _wrap_envelope("get_today_actions", viewer, payload)

    # ── 工具 8：列出并查询自定义看板与热更新看板包数据 ─────────────────────────
    def list_and_query_custom_boards(
        self,
        *,
        slug: str = "",
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        dim_key: str = "",
        dim_node: str = "",
        warehouse: str = "",
        category: str = "",
        sku: str = "",
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        self._assert_zero_egress_allowed(viewer)
        clean_slug = (slug or "").strip()
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            if not clean_slug:
                mods = list_visible_modules(session, viewer)
                # 附带热更新包来源标注（仅已发布的活跃模块）
                pack_map: dict[str, tuple[str | None, str | None]] = {}
                if mods:
                    rows = (
                        session.execute(
                            text(
                                "SELECT slug, source_pack_id, source_pack_version"
                                " FROM cockpit_custom_modules"
                                " WHERE tenant_id = :t AND status <> 'archived'"
                            ),
                            {"t": viewer.tenant_id},
                        )
                        .mappings()
                        .all()
                    )
                    for r in rows:
                        pack_map[str(r["slug"])] = (
                            str(r["source_pack_id"]) if r["source_pack_id"] else None,
                            str(r["source_pack_version"]) if r["source_pack_version"] else None,
                        )
                boards = []
                for m in mods:
                    if m.status == "archived":
                        continue
                    sp_id, sp_ver = pack_map.get(m.slug, (None, None))
                    boards.append(
                        {
                            **m.model_dump(mode="json"),
                            "source_pack_id": sp_id,
                            "source_pack_version": sp_ver,
                        }
                    )
                return _wrap_envelope(
                    "list_and_query_custom_boards",
                    viewer,
                    {
                        "mode": "list",
                        "count": len(boards),
                        "boards": boards,
                        "hint": "传入指定 slug 即可直接查询该自定义/热更新看板的实时确定性数据。",
                    },
                )

            try:
                desc, spec = get_module_by_slug(session, viewer, clean_slug)
            except ModuleNotFoundError:
                raise PermissionError(
                    f"403/404: 看板 '{clean_slug}' 不存在，或当前岗位（{viewer.role}）无权查看"
                ) from None
            if desc.status == "archived":
                raise PermissionError(f"404: 看板 '{clean_slug}' 已下架")
            filters = _resolve_cockpit_filters(
                session,
                viewer,
                period_start=period_start,
                period_end=period_end,
                preset=preset,
                as_of_date=as_of_date,
                dim_key=dim_key,
                dim_node=dim_node,
                warehouse=warehouse,
                category=category,
                sku=sku,
            )
            env = execute_module_spec(session, viewer, filters, desc, spec).model_dump(mode="json")
        return _wrap_envelope(
            "list_and_query_custom_boards",
            viewer,
            {"mode": "query", "slug": clean_slug, "board_data": env},
        )

    # ── 工具 9：返回对应 PC / 手机看板直达链接 ─────────────────────────────────
    def get_cockpit_links(
        self,
        *,
        tab: str = "",
        module_slug: str = "",
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        self._assert_zero_egress_allowed(viewer)
        remote_cfg = load_remote_access_config(self._config_root)
        public_base = (remote_cfg.public_base_url or "").rstrip("/")
        primary_base = public_base or self._default_web_base_url
        from ipaddress import ip_address
        from urllib.parse import urlparse

        parsed_default = urlparse(self._default_web_base_url)
        lan_port = parsed_default.port or (443 if parsed_default.scheme == "https" else 8000)
        lan_ips: list[str] = []
        for raw_ip in detect_lan_ipv4_addresses():
            try:
                addr = ip_address(raw_ip)
                # 排除代理虚拟网段（198.18.0.0/15）及链路本地地址（169.254.0.0/16）
                if addr.is_link_local or raw_ip.startswith(("198.18.", "198.19.")):
                    continue
                lan_ips.append(raw_ip)
            except ValueError:
                continue

        allowed_tabs = [t for t, roles in TAB_ROLES.items() if viewer.role in roles]
        clean_tab = (tab or "").strip()
        if clean_tab and clean_tab not in allowed_tabs:
            raise PermissionError(
                f"403: 当前岗位（{viewer.role}）无权访问视角 '{clean_tab}'，"
                f"允许的视角为：{allowed_tabs}"
            )
        clean_slug = (module_slug or "").strip()

        pc_url = f"{primary_base}/cockpit"
        if clean_slug:
            pc_url = f"{primary_base}/cockpit#mod:{clean_slug}"
        elif clean_tab:
            pc_url = f"{primary_base}/cockpit#{clean_tab}"

        links: dict[str, Any] = {
            "primary_base_url": primary_base,
            "has_public_https": bool(public_base),
            "pc_cockpit_url": pc_url,
            "mobile_cockpit_url": f"{primary_base}/m",
            "v2_today_actions_url": f"{primary_base}/v2",
            "classic_workbench_url": f"{primary_base}/",
            "allowed_tabs": allowed_tabs,
            "lan_urls": [f"http://{ip}:{lan_port}/cockpit" for ip in lan_ips[:3]],
            "lan_mobile_urls": [f"http://{ip}:{lan_port}/m" for ip in lan_ips[:3]],
        }
        return _wrap_envelope("get_cockpit_links", viewer, {"links": links})

    # ── 工具 10：四层增长元思考只读诊断（排噪 + 动态选 1~3 技能 + 主动控供 + 双路径）──
    def run_growth_meta_diagnosis(
        self,
        *,
        query: str,
        store_key: str = "",
        as_of_date: str = "",
        canonical_sku: str = "",
        scenario_credit_limit_yuan: Decimal | int | float | str | None = None,
        credit_limit_cents: int | None = None,
        business_posture: str = "unspecified",
        max_skills: int = 3,
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        self._assert_zero_egress_allowed(viewer)
        clean_q = (query or "").strip()
        if not clean_q:
            raise ValueError("query 不能为空：请描述需要排查的经营问题或异常现象")
        valid_postures: dict[str, BusinessPosture] = {
            "unspecified": "unspecified",
            "balanced": "balanced",
            "defensive": "defensive",
            "offensive": "offensive",
        }
        posture = valid_postures.get((business_posture or "unspecified").strip().lower())
        if posture is None:
            raise ValueError(
                "business_posture 仅支持 unspecified / balanced / defensive / offensive"
            )
        parsed_aod = _parse_optional_date(as_of_date, "as_of_date")
        # 严格岗位隔离：非财务/管理角色（sales/ops/scm）不调用含应收明细的财务/组织审计技能
        diag_role = viewer.role if viewer.role in FINANCE_ROLES else "sales"
        clean_store = (store_key or "").strip()
        clean_sku = (canonical_sku or "").strip() or None
        scenario_cents: int | None = None
        scenario_input: dict[str, Any] = {}
        if scenario_credit_limit_yuan is not None:
            scenario_cents = scenario_yuan_to_cents(scenario_credit_limit_yuan)
            if viewer.role in FINANCE_ROLES:
                scenario_input = {
                    "credit_limit_yuan": str(Decimal(str(scenario_credit_limit_yuan))),
                    "credit_limit_cents": scenario_cents,
                    "assumption": "user_supplied_scenario",
                }

        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            eff_aod = parsed_aod
            if eff_aod is None:
                latest_d = session.execute(
                    text(
                        "SELECT MAX(business_date) FROM std_sales_orders"
                        " WHERE tenant_id = :t AND order_status = 'confirmed'"
                        " AND NOT is_reversal"
                    ),
                    {"t": viewer.tenant_id},
                ).scalar()
                eff_aod = latest_d if isinstance(latest_d, date) else _today_shanghai()

            resolved_ck: str | None = clean_store or None
            if resolved_ck:
                requested_store = resolved_ck
                candidate_rows = (
                    session.execute(
                        text(
                            "SELECT canonical_key, external_code, name"
                            " FROM v_canonical_customers"
                            " WHERE tenant_id = :t AND canonical_key = :k"
                            " GROUP BY canonical_key, external_code, name"
                            " ORDER BY canonical_key, external_code LIMIT 20"
                        ),
                        {"t": viewer.tenant_id, "k": requested_store},
                    )
                    .mappings()
                    .all()
                )
                if not candidate_rows:
                    candidate_rows = (
                        session.execute(
                            text(
                                "SELECT canonical_key, external_code, name"
                                " FROM v_canonical_customers"
                                " WHERE tenant_id = :t"
                                "   AND (external_code = :k OR name = :k)"
                                " GROUP BY canonical_key, external_code, name"
                                " ORDER BY canonical_key, external_code LIMIT 20"
                            ),
                            {"t": viewer.tenant_id, "k": requested_store},
                        )
                        .mappings()
                        .all()
                    )
                candidates_by_key: dict[str, dict[str, Any]] = {}
                for row in candidate_rows:
                    key = str(row["canonical_key"])
                    candidates_by_key.setdefault(
                        key,
                        {
                            "store_key": key,
                            "external_code": str(row["external_code"] or ""),
                            "name": str(row["name"] or ""),
                        },
                    )
                candidates = list(candidates_by_key.values())
                if len(candidates) == 1:
                    resolved_ck = str(candidates[0]["store_key"])
                elif candidates:
                    clarification_payload = {
                        "mode": "clarification_required",
                        "as_of_date": eff_aod.isoformat(),
                        "candidates": candidates,
                        "hint": "同名门店有多个候选，请澄清并选择候选 store_key 后重试。",
                    }
                    safe_c = _strip_forbidden_keys_for_role(
                        _json_safe(clarification_payload),
                        viewer.role,
                        preserve_methodology_fields=True,
                    )
                    _assert_role_clean(
                        safe_c, viewer.role, tool_name="run_growth_meta_diagnosis"
                    )
                    return _wrap_envelope("run_growth_meta_diagnosis", viewer, safe_c)
            else:
                # 未传 store_key 时优先尝试从 query 里命中可见门店，否则给路由计划与可选样本店
                vrows = (
                    session.execute(
                        text(
                            "SELECT DISTINCT ON (canonical_key) canonical_key, external_code, name"
                            " FROM v_canonical_customers"
                            " WHERE tenant_id = :t"
                            " ORDER BY canonical_key, customer_id ASC LIMIT 200"
                        ),
                        {"t": viewer.tenant_id},
                    )
                    .mappings()
                    .all()
                )
                hits: list[tuple[int, str]] = []
                for r in vrows:
                    for tok in (str(r["name"] or ""), str(r["external_code"] or "")):
                        if len(tok) >= 2 and tok in clean_q:
                            hits.append((len(tok), str(r["canonical_key"])))
                if hits:
                    hits.sort(key=lambda x: -x[0])
                    resolved_ck = hits[0][1]
                elif vrows:
                    plan = classify_query_and_select_skills(
                        clean_q,
                        role=diag_role,
                        business_posture=posture,
                        max_skills=max_skills,
                    )
                    payload: dict[str, Any] = {
                        "mode": "routing_only_need_store",
                        "as_of_date": eff_aod.isoformat(),
                        "routing_plan": plan.to_dict(),
                        "visible_sample_stores": [
                            {
                                "store_key": str(r["canonical_key"]),
                                "external_code": r["external_code"],
                                "name": str(r["name"] or ""),
                            }
                            for r in vrows[:8]
                        ],
                        "hint": (
                            "请传入 store_key（可用上述可见门店编码或店名）以执行单店全链取证。"
                        ),
                    }
                    if scenario_input:
                        payload["scenario_input"] = scenario_input
                    safe_p = _strip_forbidden_keys_for_role(
                        _json_safe(payload), viewer.role, preserve_methodology_fields=True
                    )
                    _assert_role_clean(safe_p, viewer.role, tool_name="run_growth_meta_diagnosis")
                    return _wrap_envelope("run_growth_meta_diagnosis", viewer, safe_p)

            if not resolved_ck:
                plan = classify_query_and_select_skills(
                    clean_q,
                    role=diag_role,
                    business_posture=posture,
                    max_skills=max_skills,
                )
                empty_p: dict[str, Any] = {
                    "mode": "routing_only_no_visible_stores",
                    "as_of_date": eff_aod.isoformat(),
                    "routing_plan": plan.to_dict(),
                    "hint": "当前账号可见范围内暂无门店档案，无法执行单店账表取证。",
                }
                if scenario_input:
                    empty_p["scenario_input"] = scenario_input
                    empty_p["credit_limit_source"] = "user_supplied_scenario"
                safe_e = _strip_forbidden_keys_for_role(
                    _json_safe(empty_p), viewer.role, preserve_methodology_fields=True
                )
                _assert_role_clean(safe_e, viewer.role, tool_name="run_growth_meta_diagnosis")
                return _wrap_envelope("run_growth_meta_diagnosis", viewer, safe_e)

            eff_credit_limit_cents = (
                (credit_limit_cents if credit_limit_cents is not None else scenario_cents)
                if viewer.role in FINANCE_ROLES
                else None
            )
            meta_res = run_meta_thinking_diagnosis_from_db(
                session,
                viewer.tenant_id,
                query=clean_q,
                store_canonical_key=resolved_ck,
                as_of_date=eff_aod,
                role=diag_role,
                case_id=f"MCP-META-{resolved_ck[-16:]}",
                canonical_sku=clean_sku,
                credit_limit_cents=eff_credit_limit_cents,
                business_posture=posture,
                max_skills=max_skills,
            )
            meta_payload = _json_safe(meta_res.to_dict())
            if scenario_input and isinstance(meta_payload, dict):
                meta_payload["scenario_input"] = scenario_input
                if credit_limit_cents is None:
                    meta_payload["credit_limit_source"] = "user_supplied_scenario"
            data = _strip_forbidden_keys_for_role(
                meta_payload, viewer.role, preserve_methodology_fields=True
            )
            _assert_role_clean(data, viewer.role, tool_name="run_growth_meta_diagnosis")
        return _wrap_envelope("run_growth_meta_diagnosis", viewer, data)

    # ── 工具 11：应收账龄、应付到期节奏与经营资金占用（仅 boss/finance/admin）────
    def get_working_capital_and_aging(
        self,
        *,
        as_of_date: str = "",
        unit_dim: str = "store",
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        self._assert_zero_egress_allowed(viewer)
        if viewer.role not in FINANCE_ROLES:
            raise PermissionError(
                f"403: 当前岗位（{viewer.role}）无权查看应收账龄、应付到期与经营资金占用"
                "（仅限老板/财务/管理员）"
            )
        eff_day = _parse_optional_date(as_of_date, "as_of_date") or _today_shanghai()
        norm_dim = (unit_dim or "store").strip().lower()
        if norm_dim not in ("store", "rep", "product", "channel", "unit"):
            raise ValueError(f"unit_dim 必须为 store/rep/product/channel/unit，收到: {unit_dim!r}")

        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            rep = query_working_capital_report(
                session,
                viewer.tenant_id,
                eff_day,
                role=viewer.role,
                unit_dim=norm_dim,
            )
        payload = _json_safe(rep)
        _assert_role_clean(payload, viewer.role, tool_name="get_working_capital_and_aging")
        return _wrap_envelope("get_working_capital_and_aging", viewer, payload)

    # ── 工具 12：实体搜索（品牌、商品、品类、客户与线路消歧）────────────────────
    def search_entities(
        self,
        *,
        query: str,
        entity_types: list[str] | None = None,
        limit: int = 12,
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        clean_q = (query or "").strip()
        if not clean_q:
            raise ValueError("query 不能为空")
        requested = set(entity_types) if entity_types is not None else set(_VALID_ENTITY_TYPES)
        unknown = requested - _VALID_ENTITY_TYPES
        if unknown:
            raise ValueError(f"entity_types 含非法枚举：{sorted(unknown)}")
        row_limit = max(1, min(50, int(limit)))
        data: dict[str, Any] = {
            "query": clean_q,
            "brands": [],
            "products": [],
            "categories": [],
            "customers": [],
            "regions": [],
            "ambiguity_notes": [],
        }
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            params = {"t": viewer.tenant_id, "q": _ilike_contains(clean_q), "lim": row_limit}
            product_rows: list[dict[str, Any]] = []
            if requested & {"brands", "products"}:
                product_rows = [
                    dict(row)
                    for row in session.execute(
                        text(
                            """
                            SELECT sku, name, base_category
                            FROM std_products
                            WHERE tenant_id = :t
                              AND (sku ILIKE :q ESCAPE '\\' OR name ILIKE :q ESCAPE '\\')
                            ORDER BY name, sku
                            LIMIT :lim
                            """
                        ),
                        params,
                    ).mappings()
                ]
            if "products" in requested:
                data["products"] = [
                    {
                        "sku": str(row["sku"]),
                        "name": str(row["name"]),
                        "base_category": str(row["base_category"] or ""),
                    }
                    for row in product_rows[:row_limit]
                ]
            if "brands" in requested:
                prefix_rows = [row for row in product_rows if str(row["name"]).startswith(clean_q)]
                if prefix_rows:
                    data["brands"] = [
                        {
                            "brand_keyword": clean_q,
                            "sku_count": len(prefix_rows),
                            "sample_skus": [str(row["sku"]) for row in prefix_rows[:3]],
                            "sample_names": [str(row["name"]) for row in prefix_rows[:3]],
                        }
                    ]
                    data["brand_query_hint"] = (
                        f"「{clean_q}」是商品名称前缀/品牌关键词，不是组织维度节点。"
                        "查该品牌销售、毛利、退货或同比环比，请传 keyword 参数给 "
                        "get_returns_analysis / get_profit_and_loss_ranking / "
                        "compare_periods_or_entities(mode='brand_keyword')，"
                        "不要对 get_company_overview 传 dim_key='brand'。"
                    )
            if "categories" in requested:
                data["categories"] = [
                    {
                        "category": str(row["category"]),
                        "sku_count": int(row["sku_count"] or 0),
                        "is_generic_bucket": str(row["category"]).strip() == "其他",
                    }
                    for row in session.execute(
                        text(
                            """
                            SELECT base_category AS category, COUNT(*) AS sku_count
                            FROM std_products
                            WHERE tenant_id = :t AND base_category ILIKE :q ESCAPE '\\'
                            GROUP BY base_category ORDER BY sku_count DESC, base_category
                            LIMIT :lim
                            """
                        ),
                        params,
                    ).mappings()
                ]
            if "customers" in requested:
                data["customers"] = [
                    {
                        "store_key": str(row["canonical_key"]),
                        "name": str(row["name"] or ""),
                        "external_code": str(row["external_code"] or ""),
                        "recent_90d_order_count": int(row["order_count"] or 0),
                        "is_low_confidence": bool(
                            int(row["order_count"] or 0) == 0
                            or any(
                                marker in str(row["name"] or "")
                                for marker in ("测试", "自用", "访客")
                            )
                        ),
                    }
                    for row in session.execute(
                        text(
                            """
                            WITH anchor AS (
                                SELECT COALESCE(
                                    (SELECT MAX(business_date) FROM std_sales_orders
                                     WHERE tenant_id = :t AND order_status = 'confirmed'
                                       AND NOT is_reversal),
                                    CURRENT_DATE
                                ) AS as_of
                            ), visible_customers AS (
                                SELECT DISTINCT ON (canonical_key)
                                       canonical_key, external_code, name
                                FROM v_canonical_customers
                                WHERE tenant_id = :t
                                  AND (name ILIKE :q ESCAPE '\\'
                                       OR external_code ILIKE :q ESCAPE '\\'
                                       OR canonical_key ILIKE :q ESCAPE '\\')
                                ORDER BY canonical_key, customer_id
                            ), order_counts AS (
                                SELECT v.canonical_key, COUNT(*) AS order_count
                                FROM v_canonical_customers v
                                JOIN std_sales_orders o
                                  ON o.tenant_id = v.tenant_id
                                 AND COALESCE(o.delivery_store_id, o.billing_customer_id)
                                   = v.customer_id
                                 AND o.order_status = 'confirmed' AND NOT o.is_reversal
                                CROSS JOIN anchor a
                                WHERE v.tenant_id = :t
                                  AND o.business_date > a.as_of - INTERVAL '90 days'
                                  AND o.business_date <= a.as_of
                                GROUP BY v.canonical_key
                            )
                            SELECT vc.canonical_key, vc.external_code, vc.name,
                                   COALESCE(oc.order_count, 0) AS order_count
                            FROM visible_customers vc
                            LEFT JOIN order_counts oc ON oc.canonical_key = vc.canonical_key
                            ORDER BY order_count DESC, vc.name LIMIT :lim
                            """
                        ),
                        params,
                    ).mappings()
                ]
            if "regions" in requested:
                data["regions"] = [
                    {"route_name": str(row["route_name"]), "order_count": int(row["order_count"])}
                    for row in session.execute(
                        text(
                            """
                            SELECT route_name, COUNT(*) AS order_count
                            FROM std_sales_orders
                            WHERE tenant_id = :t AND order_status = 'confirmed'
                              AND NOT is_reversal AND route_name ILIKE :q ESCAPE '\\'
                            GROUP BY route_name ORDER BY order_count DESC, route_name
                            LIMIT :lim
                            """
                        ),
                        params,
                    ).mappings()
                ]
        if data["regions"] and data["customers"]:
            customer_orders = sum(int(row["recent_90d_order_count"]) for row in data["customers"])
            region_orders = sum(int(row["order_count"]) for row in data["regions"])
            data["ambiguity_notes"].append(
                f"“{clean_q}”同时命中片区/线路与客户：片区是 route_name 分组"
                f"（累计确认订单 {region_orders} 单），客户是门店档案"
                f"（近 90 日确认订单 {customer_orders} 单，以最新确认销售业务日期为锚点），"
                "片区订单为全量已同步历史累计，两者时间口径不同且不可混用。"
            )
        return _wrap_envelope("search_entities", viewer, data)

    # ── 工具 13：退货商品/客户双维分析 ───────────────────────────────────────
    def get_returns_analysis(
        self,
        *,
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        group_by: str = "product",
        keyword: str = "",
        dim_node: str = "",
        top_n: int = 10,
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        norm_group = (group_by or "product").strip()
        if norm_group not in {"product", "customer", "store", "both"}:
            raise ValueError("group_by 仅支持 product / customer / store / both")
        row_limit = max(1, min(100, int(top_n)))
        clean_keyword = (keyword or "").strip()
        clean_dim_node = (dim_node or "").strip()
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            filters = _resolve_cockpit_filters(
                session,
                viewer,
                period_start=period_start,
                period_end=period_end,
                preset=preset,
                as_of_date=as_of_date,
            )
            cte, params = _filtered_sales_base_sql(viewer, filters, include_cost=False)
            line_table = "filtered_lines"
            if clean_dim_node:
                cte = _route_scoped_cte(cte)
                line_table = "scoped_lines"
            params["route_name"] = clean_dim_node or None
            params.update(
                {
                    "kw": clean_keyword,
                    "kw_like": _ilike_contains(clean_keyword),
                    "lim": row_limit,
                }
            )
            keyword_sql = (
                " AND (CAST(:kw AS text) = '' OR fl.product_name ILIKE :kw_like ESCAPE '\\'"
                " OR fl.kind = 'return_header')"
            )
            unattributed_sql = (
                """, (SELECT COALESCE(SUM(rl.return_amount), 0)
                       FROM routed_lines rl
                      WHERE rl.kind IN ('return', 'gift_return', 'return_header')
                        AND rl.event_route IS NULL) AS unattributed_return_dec,
                      (SELECT COUNT(*) FROM routed_lines rl
                      WHERE rl.kind IN ('return', 'gift_return', 'return_header')
                        AND rl.event_route IS NULL) AS unattributed_return_lines"""
                if clean_dim_node
                else (
                    ", CAST(0 AS numeric) AS unattributed_return_dec"
                    ", CAST(0 AS BIGINT) AS unattributed_return_lines"
                )
            )
            route_match_sql = (
                f""", EXISTS (
                    SELECT 1 FROM {line_table} scope_fl
                    WHERE (scope_fl.kind = 'sale' AND NOT scope_fl.is_reversal)
                       OR scope_fl.kind IN ('return', 'return_header', 'gift_return')
                ) AS route_matched"""
                if clean_dim_node
                else ", TRUE AS route_matched"
            )
            total = (
                session.execute(
                    text(
                        f"""
                        {cte}
                        SELECT COALESCE(SUM(fl.gross_sale_amount), 0) AS gross_dec,
                               COALESCE(SUM(fl.return_amount), 0) AS return_dec,
                               COALESCE(SUM(fl.net_amount), 0) AS net_dec,
                               COUNT(DISTINCT CASE
                                   WHEN fl.kind IN ('return', 'return_header', 'gift_return')
                                   THEN fl.doc_no END) AS return_doc_count
                               {unattributed_sql}
                               {route_match_sql}
                        FROM {line_table} fl
                        WHERE 1 = 1 {keyword_sql}
                        """
                    ),
                    params,
                )
                .mappings()
                .one()
            )
            product_rows = (
                session.execute(
                    text(
                        f"""
                        {cte}
                        SELECT fl.sku, MAX(fl.product_name) AS product_name,
                               COALESCE(SUM(fl.return_amount), 0) AS return_dec,
                               COUNT(*) AS return_line_count
                        FROM {line_table} fl
                        WHERE fl.kind = 'return' AND fl.sku IS NOT NULL {keyword_sql}
                        GROUP BY fl.sku ORDER BY return_dec DESC, fl.sku LIMIT :lim
                        """
                    ),
                    params,
                )
                .mappings()
                .all()
            )
            customer_rows = (
                session.execute(
                    text(
                        f"""
                        {cte}
                        SELECT vc.canonical_key AS store_key, MAX(vc.name) AS customer_name,
                               COALESCE(SUM(fl.return_amount), 0) AS return_dec,
                               COUNT(DISTINCT fl.doc_no) AS return_doc_count
                        FROM {line_table} fl
                        JOIN v_canonical_customers vc
                          ON vc.tenant_id = :t AND vc.customer_id = fl.store_id
                        WHERE fl.kind IN ('return', 'return_header', 'gift_return') {keyword_sql}
                        GROUP BY vc.canonical_key
                        ORDER BY return_dec DESC, store_key LIMIT :lim
                        """
                    ),
                    params,
                )
                .mappings()
                .all()
            )
            store_rows: list[Any] = []
            store_total_count = 0
            if norm_group in {"store", "both"}:
                store_keyword_sql = (
                    " AND (CAST(:kw AS text) = '' OR fl.product_name ILIKE :kw_like ESCAPE '\\')"
                )
                store_rows = list(
                    session.execute(
                        text(
                            f"""
                            {cte}
                            SELECT vc.canonical_key AS store_key,
                                   COALESCE(MAX(vc.name), vc.canonical_key) AS store_name,
                                   COALESCE(SUM(fl.return_amount), 0) AS return_dec,
                                   COUNT(DISTINCT CASE
                                       WHEN NOT fl.is_reversal THEN fl.doc_no
                                   END) AS return_doc_count
                            FROM {line_table} fl
                            JOIN v_canonical_customers vc
                              ON vc.tenant_id = :t AND vc.customer_id = fl.store_id
                            WHERE fl.kind IN ('return', 'return_header', 'gift_return')
                              AND fl.store_id IS NOT NULL
                              AND vc.customer_role = 'terminal'
                              {store_keyword_sql}
                            GROUP BY vc.canonical_key
                            HAVING COALESCE(SUM(fl.return_amount), 0) > 0
                            ORDER BY return_dec DESC, store_key LIMIT :lim
                            """
                        ),
                        params,
                    )
                    .mappings()
                    .all()
                )
                store_total_count = int(
                    session.execute(
                        text(
                            f"""
                            {cte}
                            SELECT COUNT(*) FROM (
                                SELECT vc.canonical_key
                                FROM {line_table} fl
                                JOIN v_canonical_customers vc
                                  ON vc.tenant_id = :t AND vc.customer_id = fl.store_id
                                WHERE fl.kind IN ('return', 'return_header', 'gift_return')
                                  AND fl.store_id IS NOT NULL
                                  AND vc.customer_role = 'terminal'
                                  {store_keyword_sql}
                                GROUP BY vc.canonical_key
                                HAVING COALESCE(SUM(fl.return_amount), 0) > 0
                            ) active_return_stores
                            """
                        ),
                        params,
                    ).scalar_one()
                )
            doc_rows = (
                session.execute(
                    text(
                        f"""
                        {cte}
                        SELECT DISTINCT fl.doc_no
                        FROM {line_table} fl
                        WHERE fl.kind IN ('return', 'return_header', 'gift_return') {keyword_sql}
                        ORDER BY fl.doc_no LIMIT :lim
                        """
                    ),
                    params,
                )
                .mappings()
                .all()
            )
            ret_cov = return_coverage_for_period(
                session, viewer.tenant_id, filters.period_start, filters.period_end
            )
            has_unallocated_header = False
            if clean_keyword or filters.sku or filters.category:
                has_unallocated_header, _, _ = _unallocated_header_return_scope(
                    session, viewer, filters
                )
        route_matched = bool(total["route_matched"])
        returns_cents = round_cents_decimal(Decimal(str(total["return_dec"] or 0)))
        gross_cents = round_cents_decimal(Decimal(str(total["gross_dec"] or 0)))
        net_cents = round_cents_decimal(Decimal(str(total["net_dec"] or 0)))
        coverage_complete = bool(ret_cov["complete"]) and not has_unallocated_header
        unattributed_returns = round_cents_decimal(
            Decimal(str(total["unattributed_return_dec"] or 0))
        )
        unattributed_lines = int(total["unattributed_return_lines"] or 0)
        attribution_status = "partial_route_attribution" if unattributed_lines > 0 else "complete"

        def share(value: int) -> float | None:
            return safe_ratio_pct(value, returns_cents) if coverage_complete else None

        data: dict[str, Any] = {
            "period": _period_payload(filters),
            "scope": {
                "dim_node": clean_dim_node or None,
                "route_filter_applied": bool(clean_dim_node),
                "matched": route_matched if clean_dim_node else None,
                "unattributed_returns_cents": unattributed_returns,
                "unattributed_return_lines": unattributed_lines,
                "attribution_status": attribution_status,
            },
            "summary": {
                "gross_sales_cents": gross_cents if route_matched else None,
                "returns_cents": (returns_cents if coverage_complete and route_matched else None),
                "net_sales_cents": net_cents if coverage_complete and route_matched else None,
                "return_rate_pct": (
                    safe_ratio_pct(returns_cents, gross_cents)
                    if coverage_complete and route_matched
                    else None
                ),
                "return_doc_count": int(total["return_doc_count"] or 0),
                "return_coverage_status": (
                    "partial_route_attribution"
                    if attribution_status != "complete"
                    else (
                        "complete"
                        if coverage_complete
                        else (
                            "unallocated_header_returns"
                            if has_unallocated_header
                            else ret_cov["status"]
                        )
                    )
                ),
                "unattributed_returns_cents": unattributed_returns,
                "unattributed_return_lines": unattributed_lines,
            },
            "top_return_products": [
                {
                    "sku": str(row["sku"]),
                    "product_name": str(row["product_name"] or ""),
                    "returns_cents": (
                        amount := round_cents_decimal(Decimal(str(row["return_dec"] or 0)))
                    ),
                    "return_share_pct": share(amount),
                    "return_line_count": int(row["return_line_count"] or 0),
                    "is_discount_adjustment": any(
                        marker in f"{row['sku']} {row['product_name'] or ''}"
                        for marker in ("折扣", "折让")
                    ),
                }
                for row in product_rows
            ],
            "top_return_customers": [
                {
                    "store_key": str(row["store_key"]),
                    "customer_name": str(row["customer_name"] or ""),
                    "returns_cents": (
                        amount := round_cents_decimal(Decimal(str(row["return_dec"] or 0)))
                    ),
                    "return_share_pct": share(amount),
                    "return_doc_count": int(row["return_doc_count"] or 0),
                }
                for row in customer_rows
            ],
            **(
                {
                    "top_return_stores": (
                        [
                            {
                                "store_key": str(row["store_key"]),
                                "store_name": str(row["store_name"] or ""),
                                "returns_cents": (
                                    amount := round_cents_decimal(
                                        Decimal(str(row["return_dec"] or 0))
                                    )
                                ),
                                "return_share_pct": share(amount),
                                "return_doc_count": int(row["return_doc_count"] or 0),
                            }
                            for row in store_rows
                        ]
                        if coverage_complete and route_matched
                        else []
                    ),
                    "top_return_stores_total_count": (
                        store_total_count if coverage_complete and route_matched else None
                    ),
                }
                if norm_group in {"store", "both"}
                else {}
            ),
            "sample_return_doc_refs": [
                {
                    "label": str(row["doc_no"]),
                    "doc_ref": f"return:{row['doc_no']}",
                    "doc_type": "return",
                }
                for row in doc_rows
            ],
        }
        if norm_group in {"store", "both"}:
            data["store_returns"] = data["top_return_stores"]
        if not route_matched:
            data["disclosure"] = _DIM_NODE_NO_MATCH_DISCLOSURE
        safe_data = _strip_forbidden_keys_for_role(data, viewer.role)
        _assert_role_clean(safe_data, viewer.role, tool_name="get_returns_analysis")
        return _wrap_envelope("get_returns_analysis", viewer, safe_data)

    # ── 工具 14：毛利亏损排行与真实价格倒挂（仅财务岗）────────────────────────
    def get_profit_and_loss_ranking(
        self,
        *,
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        sort_by: str = "lowest_margin_pct",
        keyword: str = "",
        dim_node: str = "",
        top_n: int = 10,
        entity_dim: str = "sku",
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        if viewer.role not in FINANCE_ROLES:
            raise PermissionError("403: 仅老板、财务或管理员可查询毛利亏损与价格倒挂排行")
        norm_entity_dim = (entity_dim or "sku").strip()
        if norm_entity_dim not in {"sku", "store", "customer_all", "region"}:
            raise ValueError("entity_dim 仅支持 sku / store / customer_all / region")
        norm_sort = (sort_by or "lowest_margin_pct").strip()
        valid_sorts = {
            "lowest_margin_pct",
            "highest_loss_cents",
            "highest_profit_cents",
            "inversion_alerts",
        }
        if norm_sort not in valid_sorts:
            raise ValueError(f"sort_by 仅支持 {sorted(valid_sorts)}")
        row_limit = max(1, min(100, int(top_n)))
        clean_keyword = (keyword or "").strip()
        clean_dim_node = (dim_node or "").strip()
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            filters = _resolve_cockpit_filters(
                session,
                viewer,
                period_start=period_start,
                period_end=period_end,
                preset=preset,
                as_of_date=as_of_date,
            )
            if norm_entity_dim != "sku":
                data = _query_entity_pnl_data(
                    session,
                    viewer,
                    filters,
                    entity_dim=norm_entity_dim,
                    sort_by=norm_sort,
                    keyword=clean_keyword,
                    dim_node=clean_dim_node,
                    top_n=row_limit,
                )
                _assert_role_clean(data, viewer.role, tool_name="get_profit_and_loss_ranking")
                return _wrap_envelope("get_profit_and_loss_ranking", viewer, data)
            cte, params = _filtered_sales_base_sql(viewer, filters, include_cost=True)
            line_table = "filtered_lines"
            if clean_dim_node:
                cte = _route_scoped_cte(cte)
                line_table = "scoped_lines"
            params.update(
                {
                    "kw": clean_keyword,
                    "kw_like": _ilike_contains(clean_keyword),
                    "lim": row_limit,
                    "route_name": clean_dim_node or None,
                }
            )
            keyword_sql = (
                " AND (CAST(:kw AS text) = '' OR fl.product_name ILIKE :kw_like ESCAPE '\\')"
            )
            unattributed_sql = (
                """, (SELECT COALESCE(SUM(rl.return_amount), 0)
                       FROM routed_lines rl
                      WHERE rl.kind IN ('return', 'gift_return', 'return_header')
                        AND rl.event_route IS NULL) AS unattributed_return_dec,
                      (SELECT COUNT(*) FROM routed_lines rl
                      WHERE rl.kind IN ('return', 'gift_return', 'return_header')
                        AND rl.event_route IS NULL) AS unattributed_return_lines"""
                if clean_dim_node
                else (
                    ", CAST(0 AS numeric) AS unattributed_return_dec"
                    ", CAST(0 AS BIGINT) AS unattributed_return_lines"
                )
            )
            route_match_sql = (
                f""", EXISTS (
                    SELECT 1 FROM {line_table} scope_fl
                    WHERE (scope_fl.kind = 'sale' AND NOT scope_fl.is_reversal)
                       OR scope_fl.kind IN ('return', 'return_header', 'gift_return')
                ) AS route_matched"""
                if clean_dim_node
                else ", TRUE AS route_matched"
            )
            # 总计与单品一次扫描：GROUPING SETS 避免两条重复的重成本查询。
            aggregate_rows = (
                _execute_profit_query(
                    session,
                    text(
                        f"""
                        {cte}
                        SELECT fl.sku, MAX(fl.product_name) AS product_name,
                               GROUPING(fl.sku) AS sku_grouping,
                               COALESCE(SUM(fl.gross_sale_amount), 0) AS gross_dec,
                               COALESCE(SUM(fl.return_amount), 0) AS return_dec,
                               COALESCE(SUM(fl.net_amount), 0) AS net_dec,
                               {_gp1_agg_select_sql("fl")}
                               {unattributed_sql}
                               {route_match_sql}
                        FROM {line_table} fl
                        WHERE 1 = 1 {keyword_sql}
                        GROUP BY GROUPING SETS ((), (fl.sku))
                        """
                    ),
                    params,
                )
                .mappings()
                .all()
            )
            # PostgreSQL GROUPING：总计行为 1，单品分组行为 0。
            total = next(row for row in aggregate_rows if int(row["sku_grouping"]) == 1)
            rows = [
                row
                for row in aggregate_rows
                if int(row["sku_grouping"]) == 0 and row["sku"] is not None
            ]
            inversion_params = {
                "t": viewer.tenant_id,
                "ps": filters.period_start,
                "pe": filters.period_end,
                "kw": clean_keyword,
                "kw_like": _ilike_contains(clean_keyword),
                "dnode": clean_dim_node or None,
                "lim": row_limit,
            }
            inversion_rows = (
                _execute_profit_query(
                    session,
                    text(
                        f"""
                        WITH inversion_base AS (
                            SELECT p.sku, p.name AS product_name, o.doc_no, o.business_date,
                                   l.base_qty,
                                   (l.trade_qty * l.trade_unit_price_cents)
                                     / NULLIF(l.base_qty, 0) AS unit_price,
                                   {EFF_SALES_UNIT_COST_SQL} AS unit_cost
                            FROM std_sales_orders o
                            JOIN {COSTED_SALES_LINES_SQL} l
                              ON l.tenant_id = o.tenant_id AND l.order_id = o.order_id
                            JOIN std_products p
                              ON p.tenant_id = o.tenant_id AND p.product_id = l.product_id
                            WHERE o.tenant_id = :t
                              AND o.order_status = 'confirmed' AND NOT o.is_reversal
                              AND NOT EXISTS (
                                  SELECT 1 FROM std_sales_orders reversal
                                  WHERE reversal.tenant_id = o.tenant_id
                                    AND reversal.original_doc_id = o.order_id
                                    AND reversal.order_status = 'confirmed'
                                    AND reversal.is_reversal
                                    AND reversal.business_date < CAST(:pe AS date)
                              )
                              AND o.business_date >= CAST(:ps AS date)
                              AND o.business_date < CAST(:pe AS date)
                              AND NOT l.is_free_gift AND l.base_qty > 0
                              AND (CAST(:kw AS text) = '' OR p.name ILIKE :kw_like ESCAPE '\\')
                              AND (CAST(:dnode AS text) IS NULL
                                   OR o.route_name = CAST(:dnode AS text))
                        )
                        SELECT sku, product_name, doc_no, business_date::text AS business_date,
                               COUNT(*) AS source_line_count,
                               CAST(SUM(base_qty) AS BIGINT) AS base_qty,
                               CAST(ROUND(SUM(unit_price * base_qty) / SUM(base_qty)) AS BIGINT)
                                 AS unit_price_cents,
                               CAST(ROUND(SUM(unit_cost * base_qty) / SUM(base_qty)) AS BIGINT)
                                 AS unit_cost_cents,
                               CAST(ROUND(SUM((unit_cost - unit_price) * base_qty)) AS BIGINT)
                                 AS loss_cents
                        FROM inversion_base
                        WHERE unit_cost IS NOT NULL AND unit_price < unit_cost
                        GROUP BY sku, product_name, doc_no, business_date
                        ORDER BY loss_cents DESC, doc_no, sku LIMIT :lim
                        """
                    ),
                    inversion_params,
                )
                .mappings()
                .all()
            )
            ret_cov = return_coverage_for_period(
                session, viewer.tenant_id, filters.period_start, filters.period_end
            )
            has_unallocated_header = False
            if clean_keyword or filters.sku or filters.category:
                has_unallocated_header, _, _ = _unallocated_header_return_scope(
                    session, viewer, filters
                )
        items: list[dict[str, Any]] = []
        for row in rows:
            covered = int(row["covered_cost_rows"] or 0)
            missing = int(row["missing_cost_rows"] or 0)
            gp1 = round_cents_decimal(Decimal(str(row["gp1_dec"] or 0)))
            covered_sales = round_cents_decimal(Decimal(str(row["covered_sales_dec"] or 0)))
            has_verified_cost = covered > 0
            items.append(
                {
                    "sku": str(row["sku"]),
                    "product_name": str(row["product_name"] or ""),
                    "gross_sales_cents": round_cents_decimal(Decimal(str(row["gross_dec"] or 0))),
                    "returns_cents": round_cents_decimal(Decimal(str(row["return_dec"] or 0))),
                    "net_sales_cents": round_cents_decimal(Decimal(str(row["net_dec"] or 0))),
                    "gross_profit_one_cents": gp1 if has_verified_cost else None,
                    "gross_margin_one_pct": (
                        safe_ratio_pct(gp1, covered_sales) if has_verified_cost else None
                    ),
                    "missing_cost_rows": missing,
                }
            )
        inversion_skus = {str(row["sku"]) for row in inversion_rows}
        if norm_sort == "lowest_margin_pct":
            items.sort(
                key=lambda item: (
                    item["gross_margin_one_pct"] is None,
                    float(item["gross_margin_one_pct"] or 0),
                    item["sku"],
                )
            )
        elif norm_sort == "highest_loss_cents":
            items.sort(
                key=lambda item: (
                    item["gross_profit_one_cents"] is None,
                    int(item["gross_profit_one_cents"] or 0),
                    item["sku"],
                )
            )
        elif norm_sort == "highest_profit_cents":
            items.sort(
                key=lambda item: (
                    item["gross_profit_one_cents"] is None,
                    -int(item["gross_profit_one_cents"] or 0),
                    item["sku"],
                )
            )
        else:
            items.sort(
                key=lambda item: (
                    item["sku"] not in inversion_skus,
                    item["gross_margin_one_pct"] is None,
                    float(item["gross_margin_one_pct"] or 0),
                    item["sku"],
                )
            )
        route_matched = bool(total["route_matched"])
        ret_complete = bool(ret_cov["complete"]) and not has_unallocated_header
        covered_rows = int(total["covered_cost_rows"] or 0)
        missing_rows = int(total["missing_cost_rows"] or 0)
        total_rows = covered_rows + missing_rows
        covered_sales_total = round_cents_decimal(Decimal(str(total["covered_sales_dec"] or 0)))
        gp1_total = round_cents_decimal(Decimal(str(total["gp1_dec"] or 0)))
        can_report_gp = route_matched and ret_complete and covered_rows > 0
        if not ret_complete and total_rows > 0 and covered_rows > 0:
            cost_status = "unverified_returns"
        elif total_rows == 0 or covered_rows == 0:
            cost_status = "none"
        else:
            cost_status = "partial" if missing_rows > 0 else "complete"
        covered_return_rows = int(total["covered_return_rows"] or 0)
        unreversed_return_rows = int(total["unreversed_return_rows"] or 0)
        returns_total = round_cents_decimal(Decimal(str(total["return_dec"] or 0)))
        if not ret_complete:
            reversal_status = "unverified_returns"
        elif returns_total == 0 and covered_return_rows == 0 and unreversed_return_rows == 0:
            reversal_status = "no_returns"
        elif unreversed_return_rows == 0:
            reversal_status = "complete"
        else:
            reversal_status = "partial" if covered_return_rows > 0 else "unreversed_missing_source"
        unattributed_returns = round_cents_decimal(
            Decimal(str(total["unattributed_return_dec"] or 0))
        )
        unattributed_lines = int(total["unattributed_return_lines"] or 0)
        attribution_status = "partial_route_attribution" if unattributed_lines > 0 else "complete"
        inversion_items = [
            {
                **dict(row),
                "inversion_key": f"{row['sku']}|{row['doc_no']}",
                "unit_inversion_gap_cents": max(
                    0, int(row["unit_cost_cents"]) - int(row["unit_price_cents"])
                ),
            }
            for row in inversion_rows
        ]
        data = {
            "period": _period_payload(filters),
            "scope": {
                "dim_node": clean_dim_node or None,
                "route_filter_applied": bool(clean_dim_node),
                "matched": route_matched if clean_dim_node else None,
                "unattributed_returns_cents": unattributed_returns,
                "unattributed_return_lines": unattributed_lines,
                "attribution_status": attribution_status,
            },
            "summary": {
                "net_sales_cents": (
                    round_cents_decimal(Decimal(str(total["net_dec"] or 0)))
                    if ret_complete and route_matched
                    else None
                ),
                "gross_profit_one_cents": gp1_total if can_report_gp else None,
                "gross_margin_one_pct": (
                    safe_ratio_pct(gp1_total, covered_sales_total) if can_report_gp else None
                ),
                "covered_cost_rows": covered_rows,
                "total_cost_rows": total_rows,
                "missing_cost_rows": missing_rows,
                "cost_coverage_status": cost_status,
                "return_reversal_status": reversal_status,
                "unattributed_returns_cents": unattributed_returns,
                "unattributed_return_lines": unattributed_lines,
                "attribution_status": attribution_status,
            },
            "population_summary": _pnl_population_summary(
                [
                    {
                        "covered_cost_rows": int(row["covered_cost_rows"] or 0),
                        "missing_cost_rows": int(row["missing_cost_rows"] or 0),
                        "gross_profit_one_cents": (
                            round_cents_decimal(Decimal(str(row["gp1_dec"] or 0)))
                            if ret_complete
                            and route_matched
                            and int(row["covered_cost_rows"] or 0) > 0
                            else None
                        ),
                    }
                    for row in rows
                ],
                entity_dim="sku",
                return_coverage_complete=ret_complete and route_matched,
            ),
            "items": items[:row_limit],
            "inversion_items": inversion_items,
            "sample_doc_refs": [
                {
                    "label": str(row["doc_no"]),
                    "doc_ref": f"sales_order:{row['doc_no']}",
                    "doc_type": "sales_order",
                }
                for row in inversion_rows
            ],
        }
        if not route_matched:
            data["disclosure"] = _DIM_NODE_NO_MATCH_DISCLOSURE
        _assert_role_clean(data, viewer.role, tool_name="get_profit_and_loss_ranking")
        return _wrap_envelope("get_profit_and_loss_ranking", viewer, data)

    # ── 工具 15：应收欠款与费用投产（费用缺失不影响应收排行）──────────────────
    def get_ar_and_fee_summary(
        self,
        *,
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        top_n: int = 10,
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        if viewer.role not in FINANCE_ROLES:
            raise PermissionError("403: 仅老板、财务或管理员可查询应收欠款与费用明细")
        row_limit = max(1, min(100, int(top_n)))
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            filters = _resolve_cockpit_filters(
                session,
                viewer,
                period_start=period_start,
                period_end=period_end,
                preset=preset,
                as_of_date=as_of_date,
            )
            expenses_env = query_expenses_roi(session, viewer, filters).model_dump(mode="json")
            ar_rows = [
                dict(row)
                for row in session.execute(
                    text(
                        """
                        WITH latest_day AS (
                            SELECT MAX(snapshot_date) AS snapshot_date
                            FROM std_ar_snapshots
                            WHERE tenant_id = :t AND snapshot_date <= CAST(:as_of AS date)
                        )
                        SELECT s.snapshot_date::text AS snapshot_date, s.customer_id,
                               s.balance_cents, s.snapshot_scope,
                               s.bucket_0_30_cents, s.bucket_31_60_cents,
                               s.bucket_61_90_cents, s.bucket_91_plus_cents,
                               s.bucket_unknown_cents,
                               vc.canonical_key, vc.name AS customer_name
                        FROM std_ar_snapshots s
                        JOIN latest_day ld ON ld.snapshot_date = s.snapshot_date
                        LEFT JOIN v_canonical_customers vc
                          ON vc.tenant_id = s.tenant_id AND vc.customer_id = s.customer_id
                        WHERE s.tenant_id = :t
                        """
                    ),
                    {"t": viewer.tenant_id, "as_of": filters.as_of_date},
                ).mappings()
            ]
            allocation = (
                session.execute(
                    text(
                        """
                        WITH allocated AS (
                            SELECT payment_id, COUNT(*) AS allocation_count,
                                   SUM(amount_cents) AS allocated_cents
                            FROM std_payment_allocations
                            WHERE tenant_id = :t GROUP BY payment_id
                        )
                        SELECT COUNT(p.payment_id) AS payment_count,
                               COUNT(p.payment_id) FILTER (
                                   WHERE COALESCE(a.allocation_count, 0) > 0
                               ) AS covered_count,
                               COUNT(p.payment_id) FILTER (
                                   WHERE COALESCE(a.allocation_count, 0) > 0
                                     AND a.allocated_cents = p.amount_cents
                               ) AS reconciled_count
                        FROM std_payments p
                        LEFT JOIN allocated a ON a.payment_id = p.payment_id
                        WHERE p.tenant_id = :t
                        """
                    ),
                    {"t": viewer.tenant_id},
                )
                .mappings()
                .one()
            )
            payment = (
                session.execute(
                    text(
                        """
                        SELECT COUNT(*) AS receipt_count,
                               CAST(COALESCE(SUM(amount_cents), 0) AS BIGINT) AS receipt_cents
                        FROM std_payments
                        WHERE tenant_id = :t AND business_date >= CAST(:ps AS date)
                          AND business_date < CAST(:pe AS date)
                        """
                    ),
                    {
                        "t": viewer.tenant_id,
                        "ps": filters.period_start,
                        "pe": filters.period_end,
                    },
                )
                .mappings()
                .one()
            )
        grouped: dict[str, dict[str, Any]] = {}
        for row in ar_rows:
            key = str(row["canonical_key"] or f"customer_id:{row['customer_id']}")
            bucket = grouped.setdefault(
                key,
                {
                    "store_key": key,
                    "customer_name": str(row["customer_name"] or key),
                    "balance_cents": 0,
                    "snapshot_date": str(row["snapshot_date"]),
                },
            )
            bucket["balance_cents"] += int(row["balance_cents"] or 0)
        top_debtors = sorted(
            grouped.values(),
            key=lambda row: (-int(row["balance_cents"]), str(row["store_key"])),
        )[:row_limit]
        bucket_keys = (
            "bucket_0_30_cents",
            "bucket_31_60_cents",
            "bucket_61_90_cents",
            "bucket_91_plus_cents",
            "bucket_unknown_cents",
        )
        aging_complete = bool(ar_rows) and all(
            all(row[key] is not None for key in bucket_keys) for row in ar_rows
        )
        payment_count = int(allocation["payment_count"] or 0)
        covered_count = int(allocation["covered_count"] or 0)
        reconciled_count = int(allocation["reconciled_count"] or 0)
        allocation_complete = (
            payment_count > 0
            and covered_count == payment_count
            and reconciled_count == payment_count
        )
        all_full = bool(ar_rows) and all(row["snapshot_scope"] == "full" for row in ar_rows)
        ar_balance = sum(int(row["balance_cents"] or 0) for row in ar_rows) if all_full else None
        snapshot_date = str(ar_rows[0]["snapshot_date"]) if ar_rows else None
        note_parts = []
        if not ar_rows:
            note_parts.append("截至截数日无应收快照，应收总额待核")
        if ar_rows and not all_full:
            note_parts.append("最新应收快照含 partial 范围，合计不按全司余额披露")
        if not aging_complete:
            note_parts.append("账龄 bucket 未完整接入，账龄覆盖待核")
        if not allocation_complete:
            note_parts.append("收款核销未全覆盖或金额未完全勾稽，核销覆盖待核")
        fee_data = expenses_env.get("data") or {}
        fee_kpi = fee_data.get("kpi") or {}
        data: dict[str, Any] = {
            "period": _period_payload(filters),
            "ar_summary": {
                "ar_balance_cents": ar_balance,
                "snapshot_date": snapshot_date,
                "customer_count": len(grouped),
                "aging_coverage_status": "complete" if aging_complete else "pending",
                "allocation_coverage_status": ("complete" if allocation_complete else "pending"),
                "note": "；".join(note_parts) or "应收、账龄与核销覆盖完整。",
            },
            "top_debtors": top_debtors,
            "fee_summary": {
                "total_fee_cents": fee_kpi.get("total_fee_cents"),
                "fee_sales_ratio_pct": fee_kpi.get("fee_rate_pct"),
                "payment_receipt_count": int(payment["receipt_count"] or 0),
                "payment_receipt_cents": int(payment["receipt_cents"] or 0),
                "fee_mix": list(fee_data.get("fee_mix") or []),
            },
            "fee_availability": expenses_env.get("availability"),
        }
        _assert_role_clean(data, viewer.role, tool_name="get_ar_and_fee_summary")
        return _wrap_envelope("get_ar_and_fee_summary", viewer, data)

    def get_roi_analysis(
        self,
        *,
        analysis_scope: str = "general_financial",
        campaign_id: str = "",
        campaign_start: str = "",
        campaign_end: str = "",
        baseline_start: str = "",
        baseline_end: str = "",
        t_plus_days: int = 3,
        product_ids: list[int] | None = None,
        customer_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        if viewer.role not in FINANCE_ROLES:
            raise PermissionError("403: 仅老板、财务或管理员可查询 ROI 分析")
        norm_scope = (analysis_scope or "general_financial").strip()
        if norm_scope not in _ROI_ANALYSIS_SCOPES:
            raise ValueError("analysis_scope 仅支持 general_financial / self_funded_campaign / sku")
        if norm_scope != "self_funded_campaign":
            unsupported: dict[str, Any] = {
                "roi_status": "scope_mismatch",
                "engine_status": "unsupported_roi_scope",
                "roi_pct": None,
                "benefit_cents": None,
                "investment_cents": None,
                "formula_id": _ROI_FORMULA_ID,
                "formula_text": _ROI_FORMULA_TEXT,
                "period": {},
                "entity_dim": norm_scope,
                "entity_key": "",
                "missing_evidence": [
                    "当前仅支持自费活动增量 ROI；请提供活动 ID、活动期、基期、T+N 与商品/客户范围。"
                ],
                "scope_note": _ROI_SCOPE_NOTE,
                "disclosures": ["泛财务或单品 ROI 缺少可归属增量收益证据，未用其他指标冒充 ROI。"],
            }
            return _wrap_envelope("get_roi_analysis", viewer, unsupported)

        clean_campaign = campaign_id.strip()
        if not clean_campaign:
            raise ValueError("self_funded_campaign 必须提供 campaign_id")
        try:
            campaign_from = date.fromisoformat(campaign_start)
            campaign_to = date.fromisoformat(campaign_end)
            baseline_from = date.fromisoformat(baseline_start)
            baseline_to = date.fromisoformat(baseline_end)
        except ValueError:
            raise ValueError("活动期与基期起止日均须为 YYYY-MM-DD") from None
        if campaign_from > campaign_to or baseline_from > baseline_to:
            raise ValueError("活动期与基期的起始日不得晚于结束日")
        if (
            isinstance(t_plus_days, bool)
            or not isinstance(t_plus_days, int)
            or not 1 <= t_plus_days <= 365
        ):
            raise ValueError("t_plus_days 必须是 1~365 天的整数")

        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            report = evaluate_self_funded_campaign_roi(
                session,
                viewer.tenant_id,
                campaign_id=clean_campaign,
                campaign_period=(campaign_from.isoformat(), campaign_to.isoformat()),
                baseline_period=(baseline_from.isoformat(), baseline_to.isoformat()),
                t_plus_days=t_plus_days,
                product_ids=product_ids,
                customer_ids=customer_ids,
            )
        roi_status, missing = _ROI_MISSING_EVIDENCE.get(
            report.health_status,
            ("insufficient_benefit_evidence", "活动增量收益或投入证据不足，ROI 待核。"),
        )
        engine_status = report.health_status
        if report.roi is not None:
            roi_status, missing = "ok", ""
            if engine_status == "unconfigured_threshold":
                engine_status = "ready"
        roi_pct: Decimal | None = None
        if report.roi is not None:
            with localcontext() as ctx:
                ctx.prec = 34
                roi_pct = report.roi * Decimal("100")
        invalid_benefit_statuses = {
            "not_computable_missing_baseline",
            "not_computable_empty_window",
            "not_computable_missing_cost",
            "not_computable_post_review_reversal",
            "not_computable_missing_scope",
            "not_computable_overlapping_baseline",
        }
        invalid_investment_statuses = {
            "not_computable_missing_campaign_fees",
            "not_computable_unverified_fees",
            "not_computable_missing_scope",
            "not_computable_overlapping_baseline",
        }
        benefit_cents = (
            None
            if report.health_status in invalid_benefit_statuses
            else report.review_uplift_gross_profit_cents
        )
        investment_cents = (
            None
            if report.health_status in invalid_investment_statuses
            else report.self_funded_net_investment_cents
        )
        disclosures = [
            line
            for line in report.disclosures
            if not (
                report.health_status == "not_computable_missing_campaign_fees"
                and "自费净投入 =" in line
                and "= 0 分" in line
            )
        ]
        data = {
            "roi_status": roi_status,
            "engine_status": engine_status,
            "roi_pct": roi_pct,
            "benefit_cents": benefit_cents,
            "investment_cents": investment_cents,
            "formula_id": _ROI_FORMULA_ID,
            "formula_text": _ROI_FORMULA_TEXT,
            "period": {
                "campaign_start": report.campaign.start_date.isoformat(),
                "campaign_end": report.campaign.end_date.isoformat(),
                "baseline_start": report.baseline.start_date.isoformat(),
                "baseline_end": report.baseline.end_date.isoformat(),
                "review_start": report.review.start_date.isoformat(),
                "review_end": report.review.end_date.isoformat(),
                "t_plus_days": report.t_plus_days,
            },
            "entity_dim": "campaign",
            "entity_key": report.campaign_id,
            "scope": {
                "analysis_scope": norm_scope,
                "product_ids": list(product_ids) if product_ids is not None else None,
                "customer_ids": list(customer_ids) if customer_ids is not None else None,
            },
            "missing_evidence": [missing] if missing else [],
            "scope_note": _ROI_SCOPE_NOTE,
            "disclosures": disclosures,
        }
        safe_data = _strip_forbidden_keys_for_role(_json_safe(data), viewer.role)
        _assert_role_clean(safe_data, viewer.role, tool_name="get_roi_analysis")
        return _wrap_envelope("get_roi_analysis", viewer, safe_data)

    # ── 工具 16：业务员人效（复用驾驶舱归属/开单人口径）────────────────────────
    def get_sales_rep_performance(
        self,
        *,
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        rep_name: str = "",
        top_n: int = 15,
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        row_limit = max(1, min(100, int(top_n)))
        clean_rep = (rep_name or "").strip()
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            filters = _resolve_cockpit_filters(
                session,
                viewer,
                period_start=period_start,
                period_end=period_end,
                preset=preset,
                as_of_date=as_of_date,
            )
            efficiency_env = query_efficiency(session, viewer, filters).model_dump(mode="json")
        eff_data = efficiency_env.get("data") or {}
        raw_team = dict(eff_data.get("team_kpi") or {})
        raw_rows = [dict(row) for row in (eff_data.get("rep_rows") or [])]
        ranking_metric = eff_data.get("ranking_metric")
        raw_ranking = list(eff_data.get("ranking") or [])
        ranking_available = (
            viewer.role != "sales" and ranking_metric is not None and bool(raw_ranking)
        )
        ranking_status = (
            "self_only_no_rank"
            if viewer.role == "sales"
            else ("complete" if ranking_available else "待核")
        )
        rank_by_rep = (
            {
                str(row.get("rep_user_id") or ""): int(row["rank"])
                for row in raw_ranking
                if row.get("rank") is not None
            }
            if ranking_available
            else {}
        )
        rep_items: list[dict[str, Any]] = []
        for row in raw_rows:
            name = str(
                row.get("rep_display_name") or row.get("rep_name") or row.get("rep_user_id") or ""
            )
            if clean_rep and clean_rep not in name:
                continue
            rep_id = str(row.get("rep_user_id") or "")
            rep_items.append(
                {
                    "rep_name": name,
                    "net_sales_cents": row.get("net_sales_cents"),
                    "order_count": int(row.get("order_count") or 0),
                    "ordered_stores": int(
                        row.get("ordered_stores") or row.get("ordered_terminals") or 0
                    ),
                    "rank": rank_by_rep.get(rep_id) if ranking_available else None,
                    "ranking_status": ranking_status,
                    **(
                        {
                            key: row[key]
                            for key in ("gross_profit_one_cents", "gross_margin_one_pct")
                            if key in row
                        }
                        if viewer.role in FINANCE_ROLES
                        else {}
                    ),
                }
            )
        rep_items.sort(
            key=lambda row: (
                row["net_sales_cents"] is None,
                -int(row["net_sales_cents"] or 0),
                row["rep_name"],
            )
        )
        if viewer.role == "sales":
            self_row = dict(eff_data.get("self_kpi") or {})
            raw_team = {
                "scope": "self",
                "self_net_sales_cents": self_row.get("net_sales_cents"),
                "self_order_count": int(self_row.get("order_count") or 0),
                "self_active_store_count": int(self_row.get("ordered_terminals") or 0),
                "team_ranking_visible": False,
            }
        else:
            raw_team.update({"scope": "team", "team_ranking_visible": ranking_available})
        data: dict[str, Any] = {
            "period": _period_payload(filters),
            "scope": "self" if viewer.role == "sales" else "team",
            "team_summary": raw_team,
            "rep_items": rep_items[:row_limit],
            "ranking_metric": ranking_metric if ranking_available else None,
            "ranking_status": ranking_status,
            "team_ranking_visible": ranking_available,
            "availability": efficiency_env.get("availability"),
            "disclosure": efficiency_env.get("disclosure"),
        }
        safe_data = _strip_forbidden_keys_for_role(data, viewer.role)
        _assert_role_clean(safe_data, viewer.role, tool_name="get_sales_rep_performance")
        return _wrap_envelope("get_sales_rep_performance", viewer, safe_data)

    def _compare_metrics(
        self,
        session: Session,
        viewer: ViewerContext,
        filters: CockpitFilters,
        *,
        brand_keyword: str = "",
        route_name: str = "",
    ) -> dict[str, Any]:
        include_cost = viewer.role in FINANCE_ROLES
        cte, params = _filtered_sales_base_sql(viewer, filters, include_cost=include_cost)
        clean_keyword = brand_keyword.strip()
        clean_route = route_name.strip()
        line_table = "filtered_lines"
        if clean_route:
            cte = _route_scoped_cte(cte)
            line_table = "scoped_lines"
        params.update(
            {
                "kw": clean_keyword,
                "kw_like": _ilike_contains(clean_keyword),
                "route_name": clean_route or None,
            }
        )
        gp_sql = f", {_gp1_agg_select_sql('fl')}" if include_cost else ""
        unattributed_sql = (
            """, (SELECT COALESCE(SUM(rl.return_amount), 0)
                   FROM routed_lines rl
                  WHERE rl.kind IN ('return', 'gift_return', 'return_header')
                    AND rl.event_route IS NULL) AS unattributed_return_dec,
                  (SELECT COUNT(*) FROM routed_lines rl
                  WHERE rl.kind IN ('return', 'gift_return', 'return_header')
                    AND rl.event_route IS NULL) AS unattributed_return_lines"""
            if clean_route
            else (
                ", CAST(0 AS numeric) AS unattributed_return_dec"
                ", CAST(0 AS BIGINT) AS unattributed_return_lines"
            )
        )
        row = (
            session.execute(
                text(
                    f"""
                    {cte}
                    SELECT COALESCE(SUM(fl.gross_sale_amount), 0) AS gross_dec,
                           COALESCE(SUM(fl.return_amount), 0) AS return_dec,
                           COALESCE(SUM(fl.net_amount), 0) AS net_dec,
                           COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                               THEN fl.doc_no END) AS order_count,
                           COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                               THEN fl.store_id END) AS active_stores,
                           COUNT(DISTINCT CASE WHEN fl.kind = 'sale' AND NOT fl.is_reversal
                                               THEN fl.sku END) AS active_skus
                           {unattributed_sql}
                           {gp_sql}
                    FROM {line_table} fl
                    WHERE (CAST(:kw AS text) = '' OR fl.product_name ILIKE :kw_like ESCAPE '\\')
                    """
                ),
                params,
            )
            .mappings()
            .one()
        )
        ret_cov = return_coverage_for_period(
            session, viewer.tenant_id, filters.period_start, filters.period_end
        )
        has_unallocated_header = False
        if brand_keyword or filters.sku or filters.category:
            has_unallocated_header, _, _ = _unallocated_header_return_scope(
                session, viewer, filters
            )
        gross = round_cents_decimal(Decimal(str(row["gross_dec"] or 0)))
        returns = round_cents_decimal(Decimal(str(row["return_dec"] or 0)))
        net = round_cents_decimal(Decimal(str(row["net_dec"] or 0)))
        ret_complete = bool(ret_cov["complete"]) and not has_unallocated_header
        unattributed_returns = round_cents_decimal(
            Decimal(str(row["unattributed_return_dec"] or 0))
        )
        unattributed_lines = int(row["unattributed_return_lines"] or 0)
        attribution_status = "partial_route_attribution" if unattributed_lines > 0 else "complete"
        metrics: dict[str, Any] = {
            **_period_payload(filters),
            "gross_sales_cents": gross,
            "returns_cents": returns if ret_complete else None,
            "net_sales_cents": net if ret_complete else None,
            "return_rate_pct": safe_ratio_pct(returns, gross) if ret_complete else None,
            "order_count": int(row["order_count"] or 0),
            "active_stores": int(row["active_stores"] or 0),
            "active_skus": int(row["active_skus"] or 0),
            "return_coverage_status": (
                "partial_route_attribution"
                if attribution_status != "complete"
                else (
                    "complete"
                    if ret_complete
                    else (
                        "unallocated_header_returns"
                        if has_unallocated_header
                        else ret_cov["status"]
                    )
                )
            ),
            "unattributed_returns_cents": unattributed_returns,
            "unattributed_return_lines": unattributed_lines,
            "attribution_status": attribution_status,
        }
        if include_cost:
            covered = int(row["covered_cost_rows"] or 0)
            missing = int(row["missing_cost_rows"] or 0)
            gp1 = round_cents_decimal(Decimal(str(row["gp1_dec"] or 0)))
            covered_sales = round_cents_decimal(Decimal(str(row["covered_sales_dec"] or 0)))
            metrics.update(
                {
                    "gross_profit_one_cents": gp1 if ret_complete and covered > 0 else None,
                    "gross_margin_one_pct": (
                        safe_ratio_pct(gp1, covered_sales) if ret_complete and covered > 0 else None
                    ),
                    "covered_cost_rows": covered,
                    "missing_cost_rows": missing,
                    "cost_coverage_status": (
                        "unverified_returns"
                        if not ret_complete
                        else (
                            "none" if covered == 0 else ("partial" if missing > 0 else "complete")
                        )
                    ),
                }
            )
        return metrics

    # ── 工具 17：期间环比/自定义与区域、品牌、品类、门店对比 ───────────────────
    def compare_periods_or_entities(
        self,
        *,
        mode: str,
        left: str = "",
        right: str = "",
        period_start: str = "",
        period_end: str = "",
        as_of_date: str = "",
        baseline_start: str = "",
        baseline_end: str = "",
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        norm_mode = (mode or "").strip()
        if norm_mode not in _VALID_COMPARE_MODES:
            raise ValueError(f"mode 仅支持 {sorted(_VALID_COMPARE_MODES)}")
        left_value = (left or "").strip()
        right_value = (right or "").strip()
        if norm_mode in {"region", "brand_keyword", "category", "store"} and not (
            left_value and right_value
        ):
            raise ValueError(f"mode={norm_mode} 时 left 与 right 均不能为空")
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            current = _resolve_cockpit_filters(
                session,
                viewer,
                period_start=period_start,
                period_end=period_end,
                as_of_date=as_of_date,
            )
            notes: list[str] = [
                "所有期间均采用左闭右开区间 [period_start, period_end)：含起日、不含止日。"
            ]
            right_mtd_metrics: dict[str, Any] | None = None
            if norm_mode == "period_mom":
                baseline_ps, baseline_pe = _previous_month_bounds(current)
                baseline = replace(
                    current,
                    period_start=baseline_ps,
                    period_end=baseline_pe,
                    as_of_date=(date.fromisoformat(baseline_pe) - timedelta(days=1)).isoformat(),
                )
                left_metrics = self._compare_metrics(session, viewer, current)
                right_metrics = self._compare_metrics(session, viewer, baseline)
                left_label = f"本期 [{current.period_start}, {current.period_end})"
                right_label = f"上月整月 [{baseline_ps}, {baseline_pe})"
                current_ps = date.fromisoformat(current.period_start)
                current_pe = date.fromisoformat(current.period_end)
                next_month = (
                    current_ps.replace(year=current_ps.year + 1, month=1, day=1)
                    if current_ps.month == 12
                    else current_ps.replace(month=current_ps.month + 1, day=1)
                )
                is_full_month = current_ps.day == 1 and current_pe == next_month
                if not is_full_month and current_ps.day != 1:
                    notes.append(
                        "本期不是月初起算且并非完整自然月；上月整月仅供参照，"
                        "不自动生成跨月同天数 MTD，避免伪造同口径环比。"
                    )
                if not is_full_month and current_ps.day == 1:
                    elapsed_days = (current_pe - current_ps).days
                    mtd_start = date.fromisoformat(baseline_ps)
                    mtd_end = mtd_start + timedelta(days=elapsed_days)
                    if mtd_end <= date.fromisoformat(baseline_pe):
                        mtd_filters = replace(
                            current,
                            period_start=mtd_start.isoformat(),
                            period_end=mtd_end.isoformat(),
                            as_of_date=(mtd_end - timedelta(days=1)).isoformat(),
                        )
                        right_mtd_metrics = self._compare_metrics(session, viewer, mtd_filters)
                        notes.append(
                            "本期未满整月：除上月整月外，right_mtd_metrics 提供上月同天数 MTD；"
                            "deltas 按同天数 MTD 计算，避免把半月与整月直接相比。"
                        )
            elif norm_mode == "period_custom":
                if not baseline_start.strip() or not baseline_end.strip():
                    raise ValueError(
                        "mode=period_custom 时 baseline_start 与 baseline_end 均不能为空"
                    )
                baseline_start_d = _parse_optional_date(baseline_start, "baseline_start")
                baseline_end_d = _parse_optional_date(baseline_end, "baseline_end")
                assert baseline_start_d is not None and baseline_end_d is not None
                if baseline_start_d >= baseline_end_d:
                    raise ValueError("baseline_start 必须早于 baseline_end")
                baseline = replace(
                    current,
                    period_start=baseline_start_d.isoformat(),
                    period_end=baseline_end_d.isoformat(),
                    as_of_date=(baseline_end_d - timedelta(days=1)).isoformat(),
                )
                left_metrics = self._compare_metrics(session, viewer, current)
                right_metrics = self._compare_metrics(session, viewer, baseline)
                left_label = f"本期 [{current.period_start}, {current.period_end})"
                right_label = f"基期 [{baseline_start_d}, {baseline_end_d})"
            else:
                left_filters = current
                right_filters = current
                left_keyword = ""
                right_keyword = ""
                if norm_mode == "region":
                    left_keyword = ""
                    right_keyword = ""
                elif norm_mode == "category":
                    left_filters = replace(current, category=left_value)
                    right_filters = replace(current, category=right_value)
                elif norm_mode == "store":
                    left_filters = replace(current, store_key=left_value)
                    right_filters = replace(current, store_key=right_value)
                else:
                    left_keyword = left_value
                    right_keyword = right_value
                    notes.append("品牌按商品名称子串匹配；无 SKU 的单头退货不强行分摊到品牌。")
                left_metrics = self._compare_metrics(
                    session,
                    viewer,
                    left_filters,
                    brand_keyword=left_keyword,
                    route_name=left_value if norm_mode == "region" else "",
                )
                right_metrics = self._compare_metrics(
                    session,
                    viewer,
                    right_filters,
                    brand_keyword=right_keyword,
                    route_name=right_value if norm_mode == "region" else "",
                )
                left_label = f"{left_value}（本期 [{current.period_start}, {current.period_end})）"
                right_label = (
                    f"{right_value}（本期 [{current.period_start}, {current.period_end})）"
                )
                if norm_mode == "region":
                    notes.append(
                        "销售按本单 route_name 归属；退货按退货日前最近一张确认订单的"
                        "事件时线路归属，同店跨线路不会整店重复计入。"
                    )
                    if int(left_metrics["unattributed_return_lines"]) > 0:
                        unattr_yuan = Decimal(int(left_metrics["unattributed_returns_cents"])) / 100
                        notes.append(
                            f"本期间另有 {unattr_yuan:.2f} 元"
                            f"（{left_metrics['unattributed_return_lines']} 行）"
                            "无法归属具体线路的退货未计入各线路，各线路之和不等于全公司总计。"
                        )
        entity_mode = norm_mode in {"region", "brand_keyword", "category", "store"}
        left_matched = not entity_mode or bool(
            int(left_metrics["order_count"]) > 0 or int(left_metrics["active_skus"]) > 0
        )
        right_matched = not entity_mode or bool(
            int(right_metrics["order_count"]) > 0 or int(right_metrics["active_skus"]) > 0
        )
        if entity_mode:
            amount_keys = (
                "gross_sales_cents",
                "returns_cents",
                "net_sales_cents",
                "return_rate_pct",
                "gross_profit_one_cents",
                "gross_margin_one_pct",
            )
            for matched, metrics in ((left_matched, left_metrics), (right_matched, right_metrics)):
                metrics["matched"] = matched
                if not matched:
                    for key in amount_keys:
                        if key in metrics:
                            metrics[key] = None
        delta_right = right_mtd_metrics if right_mtd_metrics is not None else right_metrics
        left_net = left_metrics.get("net_sales_cents")
        right_net = delta_right.get("net_sales_cents")
        net_diff = (
            int(left_net) - int(right_net)
            if left_net is not None and right_net is not None
            else None
        )
        left_rate = left_metrics.get("return_rate_pct")
        right_rate = delta_right.get("return_rate_pct")
        deltas: dict[str, Any] = {
            "net_sales_diff_cents": net_diff,
            "net_sales_pct": safe_ratio_pct(net_diff, int(right_net))
            if net_diff is not None and right_net is not None
            else None,
            "return_rate_diff_pp": (
                round(float(left_rate) - float(right_rate), 2)
                if left_rate is not None and right_rate is not None
                else None
            ),
            "order_count_diff": (
                int(left_metrics["order_count"]) - int(delta_right["order_count"])
                if left_matched and right_matched
                else None
            ),
            "active_stores_diff": (
                int(left_metrics["active_stores"]) - int(delta_right["active_stores"])
                if left_matched and right_matched
                else None
            ),
        }
        if viewer.role in FINANCE_ROLES:
            left_gp = left_metrics.get("gross_profit_one_cents")
            right_gp = delta_right.get("gross_profit_one_cents")
            deltas["gross_profit_one_diff_cents"] = (
                int(left_gp) - int(right_gp)
                if left_gp is not None and right_gp is not None
                else None
            )
        data: dict[str, Any] = {
            "mode": norm_mode,
            "period_semantics": "[period_start, period_end)，含起日、不含止日",
            "matched": left_matched and right_matched,
            "left_label": left_label,
            "right_label": right_label,
            "left_metrics": left_metrics,
            "right_metrics": right_metrics,
            "deltas": deltas,
            "notes": notes,
        }
        if norm_mode == "region":
            data.update(
                {
                    "unattributed_returns_cents": left_metrics["unattributed_returns_cents"],
                    "unattributed_return_lines": left_metrics["unattributed_return_lines"],
                    "attribution_status": left_metrics["attribution_status"],
                }
            )
        if right_mtd_metrics is not None:
            data["right_mtd_metrics"] = right_mtd_metrics
        safe_data = _strip_forbidden_keys_for_role(data, viewer.role)
        _assert_role_clean(safe_data, viewer.role, tool_name="compare_periods_or_entities")
        return _wrap_envelope("compare_periods_or_entities", viewer, safe_data)

    # ── 工具 18：全库同步与本期数据完整性审计 ────────────────────────────────
    def get_data_completeness_audit(
        self,
        *,
        period_start: str = "",
        period_end: str = "",
        as_of_date: str = "",
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        is_finance = viewer.role in FINANCE_ROLES
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            filters = _resolve_cockpit_filters(
                session,
                viewer,
                period_start=period_start,
                period_end=period_end,
                as_of_date=as_of_date,
            )
            sync_row = (
                session.execute(
                    text(
                        """
                        WITH docs AS (
                            SELECT business_date, doc_no, 'sale' AS kind
                            FROM std_sales_orders
                            WHERE tenant_id = :t AND order_status = 'confirmed'
                              AND NOT is_reversal
                            UNION ALL
                            SELECT business_date, doc_no, 'return' AS kind
                            FROM std_returns
                            WHERE tenant_id = :t AND return_status = 'confirmed'
                              AND NOT is_reversal
                        )
                        SELECT MIN(business_date)::text AS min_date,
                               MAX(business_date)::text AS max_date,
                               COUNT(DISTINCT business_date) AS business_days,
                               COUNT(*) FILTER (WHERE kind = 'sale') AS confirmed_orders,
                               COUNT(*) FILTER (WHERE kind = 'return') AS confirmed_returns
                        FROM docs
                        """
                    ),
                    {"t": viewer.tenant_id},
                )
                .mappings()
                .one()
            )
            customer_count = int(
                session.scalar(
                    text(
                        "SELECT COUNT(DISTINCT canonical_key) FROM v_canonical_customers"
                        " WHERE tenant_id = :t"
                    ),
                    {"t": viewer.tenant_id},
                )
                or 0
            )
            ret_cov = return_coverage_for_period(
                session, viewer.tenant_id, filters.period_start, filters.period_end
            )
            period_summary = _compute_period_summary(session, viewer, filters)
            inventory = _latest_inventory_coverage(
                session,
                viewer.tenant_id,
                date.fromisoformat(filters.as_of_date),
                include_cost=is_finance,
            )
            ar_ap: dict[str, Any] = {}
            if is_finance:
                ar_row = (
                    session.execute(
                        text(
                            """
                            WITH latest_day AS (
                                SELECT MAX(snapshot_date) AS snapshot_date
                                FROM std_ar_snapshots
                                WHERE tenant_id = :t AND snapshot_date <= CAST(:as_of AS date)
                            )
                            SELECT COUNT(*) AS row_count,
                                   BOOL_AND(
                                       s.bucket_0_30_cents IS NOT NULL
                                       AND s.bucket_31_60_cents IS NOT NULL
                                       AND s.bucket_61_90_cents IS NOT NULL
                                       AND s.bucket_91_plus_cents IS NOT NULL
                                       AND s.bucket_unknown_cents IS NOT NULL
                                   ) AS aging_complete,
                                   BOOL_AND(s.snapshot_scope = 'full') AS full_scope
                            FROM std_ar_snapshots s
                            JOIN latest_day ld ON ld.snapshot_date = s.snapshot_date
                            WHERE s.tenant_id = :t
                            """
                        ),
                        {"t": viewer.tenant_id, "as_of": filters.as_of_date},
                    )
                    .mappings()
                    .one()
                )
                allocation_row = (
                    session.execute(
                        text(
                            """
                            SELECT COUNT(DISTINCT p.payment_id) AS payment_count,
                                   COUNT(DISTINCT a.payment_id) AS allocated_count
                            FROM std_payments p
                            LEFT JOIN std_payment_allocations a
                              ON a.tenant_id = p.tenant_id AND a.payment_id = p.payment_id
                            WHERE p.tenant_id = :t
                            """
                        ),
                        {"t": viewer.tenant_id},
                    )
                    .mappings()
                    .one()
                )
                ap_row = (
                    session.execute(
                        text(
                            """
                            WITH latest_day AS (
                                SELECT MAX(snapshot_date) AS snapshot_date
                                FROM std_ap_snapshots
                                WHERE tenant_id = :t AND snapshot_date <= CAST(:as_of AS date)
                            )
                            SELECT COUNT(*) AS row_count,
                                   BOOL_AND(
                                       s.maturity_source = 'erp_native'
                                       AND s.overdue_cents IS NOT NULL
                                       AND s.due_7d_cents IS NOT NULL
                                       AND s.due_30d_cents IS NOT NULL
                                       AND s.due_later_cents IS NOT NULL
                                       AND s.due_unknown_cents IS NOT NULL
                                   ) AS maturity_complete
                            FROM std_ap_snapshots s
                            JOIN latest_day ld ON ld.snapshot_date = s.snapshot_date
                            WHERE s.tenant_id = :t
                            """
                        ),
                        {"t": viewer.tenant_id, "as_of": filters.as_of_date},
                    )
                    .mappings()
                    .one()
                )
                payment_count = int(allocation_row["payment_count"] or 0)
                allocated_count = int(allocation_row["allocated_count"] or 0)
                ar_ap = {
                    "ar_aging_coverage_status": (
                        "complete"
                        if int(ar_row["row_count"] or 0) > 0 and ar_row["aging_complete"]
                        else "pending"
                    ),
                    "ar_snapshot_scope_status": (
                        "complete"
                        if int(ar_row["row_count"] or 0) > 0 and ar_row["full_scope"]
                        else "pending"
                    ),
                    "payment_allocation_coverage_status": (
                        "complete"
                        if payment_count > 0 and allocated_count == payment_count
                        else "pending"
                    ),
                    "ap_maturity_coverage_status": (
                        "complete"
                        if int(ap_row["row_count"] or 0) > 0 and ap_row["maturity_complete"]
                        else "pending"
                    ),
                }
        pending_reasons: list[str] = []
        if int(sync_row["confirmed_orders"] or 0) == 0:
            pending_reasons.append("当前可见范围无已确认非红冲销售订单，销售同步覆盖待核")
        if not bool(ret_cov["complete"]):
            pending_reasons.append(str(ret_cov.get("note") or "本期退货覆盖待核"))
        if is_finance and period_summary.get("cost_coverage_status") != "complete":
            pending_reasons.append(
                f"本期成本覆盖为 {period_summary.get('cost_coverage_status')}，"
                f"缺成本 {int(period_summary.get('missing_cost_rows') or 0)} 行，未按 0 估算"
            )
        if int(inventory["missing_expiry_rows"] or 0) > 0:
            pending_reasons.append(str(inventory["note"]))
        if int(inventory["total_rows"] or 0) == 0:
            pending_reasons.append("无最新有效库存快照，库存效期与成本覆盖待核")
        if is_finance:
            for key, value in ar_ap.items():
                if value != "complete":
                    pending_reasons.append(f"{key}=pending，相关账龄/到期/核销明细未完整接入")
        period_coverage: dict[str, Any] = {
            "period_start": filters.period_start,
            "period_end": filters.period_end,
            "return_coverage_status": (
                "complete" if bool(ret_cov["complete"]) else ret_cov["status"]
            ),
            "cost_coverage_status": (
                period_summary.get("cost_coverage_status") if is_finance else None
            ),
            "covered_cost_rows": (
                int(period_summary.get("covered_cost_rows") or 0) if is_finance else None
            ),
            "total_cost_rows": (
                int(period_summary.get("total_cost_rows") or 0) if is_finance else None
            ),
            "missing_cost_rows": (
                int(period_summary.get("missing_cost_rows") or 0) if is_finance else None
            ),
        }
        data = {
            "sync_span": {
                "min_date": sync_row["min_date"],
                "max_date": sync_row["max_date"],
                "business_days": int(sync_row["business_days"] or 0),
                "confirmed_orders": int(sync_row["confirmed_orders"] or 0),
                "confirmed_returns": int(sync_row["confirmed_returns"] or 0),
                "customer_count": customer_count,
            },
            "period_coverage": period_coverage,
            "inventory_expiry_coverage": inventory,
            "ar_ap_coverage": ar_ap,
            "pending_reasons": pending_reasons,
        }
        safe_data = _strip_forbidden_keys_for_role(data, viewer.role)
        _assert_role_clean(safe_data, viewer.role, tool_name="get_data_completeness_audit")
        return _wrap_envelope("get_data_completeness_audit", viewer, safe_data)

    def get_distill_insights(
        self,
        *,
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        focus: str = "all",
        limit: int = 10,
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        if viewer.role not in STAFF_ROLE_SET or viewer.role == "sales":
            raise PermissionError("403: 商圈洞察仅向老板、运营、财务、管理员与供应链岗位开放")
        valid_focus = {
            "all",
            "wholesale_isolation",
            "peer_gaps",
            "true_churn",
            "loss_isolated_skus",
        }
        norm_focus = (focus or "all").strip()
        if norm_focus not in valid_focus:
            raise ValueError(f"focus 仅支持 {sorted(valid_focus)}")
        row_limit = max(1, min(100, int(limit)))
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            filters = _resolve_cockpit_filters(
                session,
                viewer,
                period_start=period_start,
                period_end=period_end,
                preset=preset,
                as_of_date=as_of_date,
            )
            ps = date.fromisoformat(filters.period_start)
            pe = date.fromisoformat(filters.period_end)
            as_of = date.fromisoformat(filters.as_of_date)
            insights = compute_distill_insights(
                session,
                viewer,
                period_start=ps,
                period_end=pe,
                as_of_date=as_of,
            )
            health = run_distill_health_gate(
                session,
                viewer.tenant_id,
                period_start=ps,
                period_end=pe,
                include_financial=viewer.role in FINANCE_ROLES,
            )
        health_payload = health.to_dict(
            include_financial=viewer.role in FINANCE_ROLES
        )
        health_checks = health_payload.get("checks")
        customer_metrics: dict[str, Any] = {}
        if isinstance(health_checks, list):
            for check in health_checks:
                if isinstance(check, dict) and check.get("check_code") == "customer_peer_groups":
                    metrics = check.get("metrics")
                    if isinstance(metrics, dict):
                        customer_metrics = metrics
                    break
        all_quadrants = [
            dict(row) for row in insights.get("quadrants", []) if isinstance(row, Mapping)
        ]
        all_gaps = [
            dict(row) for row in insights.get("peer_gaps", []) if isinstance(row, Mapping)
        ]
        all_triage = [
            dict(row) for row in insights.get("store_triage", []) if isinstance(row, Mapping)
        ]
        loss_isolated = [row for row in all_quadrants if row.get("quadrant") == "loss_isolated"]
        unverified = [row for row in all_quadrants if row.get("quadrant") == "unverified_cost"]
        true_churn = [row for row in all_triage if row.get("triage_kind") == "true_churn"]
        selected_quadrants = (
            loss_isolated
            if norm_focus == "loss_isolated_skus"
            else all_quadrants
            if norm_focus == "all"
            else []
        )
        selected_gaps = all_gaps if norm_focus in {"all", "peer_gaps"} else []
        selected_triage = (
            true_churn
            if norm_focus == "true_churn"
            else all_triage
            if norm_focus == "all"
            else []
        )
        data: dict[str, Any] = {
            "period": _period_payload(filters),
            "focus": norm_focus,
            "cost_trust_tier": insights.get("cost_trust_tier"),
            "health_gate": health_payload,
            "wholesale_isolation": {
                "nonterminal_customer_count": int(
                    customer_metrics.get("nonterminal_customer_count") or 0
                ),
                "sub_distributor_count": int(
                    customer_metrics.get("sub_distributor_count") or 0
                ),
                "chain_hq_count": int(customer_metrics.get("chain_hq_count") or 0),
            },
            "population_summary": {
                "quadrant_total_count": len(all_quadrants),
                "peer_gap_total_count": len(all_gaps),
                "store_triage_total_count": len(all_triage),
                "true_churn_total_count": len(true_churn),
                "muted_noise_total_count": sum(
                    1 for row in all_triage if row.get("triage_kind") == "muted_noise"
                ),
                "loss_isolated_sku_count": len(loss_isolated),
                "unverified_cost_sku_count": len(unverified),
                "sub_distributor_count": int(
                    customer_metrics.get("sub_distributor_count") or 0
                ),
            },
            "quadrants": selected_quadrants[:row_limit],
            "peer_gaps": selected_gaps[:row_limit],
            "store_triage": selected_triage[:row_limit],
            "returned_counts": {
                "quadrants": min(len(selected_quadrants), row_limit),
                "peer_gaps": min(len(selected_gaps), row_limit),
                "store_triage": min(len(selected_triage), row_limit),
            },
            "truncated": any(
                len(rows) > row_limit
                for rows in (selected_quadrants, selected_gaps, selected_triage)
            ),
        }
        safe_data = _strip_forbidden_keys_for_role(data, viewer.role)
        _assert_role_clean(safe_data, viewer.role, tool_name="get_distill_insights")
        return _wrap_envelope("get_distill_insights", viewer, safe_data)

    def get_target_and_rebate_progress(
        self,
        *,
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        window_mode: Literal["mtd", "7d", "3d", "1d"] | None = None,
    ) -> dict[str, Any]:
        viewer = self._resolve_viewer()
        if window_mode is not None and window_mode not in {"mtd", "7d", "3d", "1d"}:
            raise ValueError("window_mode 仅支持 mtd / 7d / 3d / 1d")
        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=self._statement_timeout_ms(),
        ) as session:
            filters = _resolve_cockpit_filters(
                session,
                viewer,
                period_start=period_start,
                period_end=period_end,
                preset=preset,
                as_of_date=as_of_date,
            )
            period = classify_target_period(
                period_start=filters.period_start,
                period_end=filters.period_end,
                as_of_date=filters.as_of_date,
                window_mode=window_mode,
            )
            result = query_target_profit_overview(session, viewer, period)
        target_payload = result.model_dump(mode="json")
        target_keys = (
            "target_amount_cents",
            "net_sales_target_amount_cents",
            "net_sales_target_cents",
        )
        configured = False
        for container_key in ("brands", "team_goals", "goals"):
            rows = target_payload.get(container_key)
            if isinstance(rows, list) and any(
                isinstance(row, Mapping)
                and any(row.get(target_key) is not None for target_key in target_keys)
                for row in rows
            ):
                configured = True
                break
        data = {
            "status": "configured" if configured else "unconfigured",
            "period": {
                "period_start": period.period_start,
                "period_end": period.period_end,
                "as_of_date": period.as_of_date,
                "anchor_period": period.anchor_period,
                "window_type": period.window_type,
                "window_mode": period.window_mode,
            },
            "target_profit": target_payload,
        }
        safe_data = _strip_forbidden_keys_for_role(data, viewer.role)
        _assert_role_clean(
            safe_data, viewer.role, tool_name="get_target_and_rebate_progress"
        )
        return _wrap_envelope("get_target_and_rebate_progress", viewer, safe_data)


__all__ = ["ZERO_EGRESS_BLOCKED_CODE", "ShangmaoMcpToolset", "ZeroEgressBlockedError"]
