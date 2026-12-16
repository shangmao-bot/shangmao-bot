"""商贸Bot 只读 MCP 工具集（V21-WO-10 + 四层增长元思考，WorkBuddy / Claude / Cursor 直连）。

安全与确定性红线：
1. 全部 10 个工具强制在令牌绑定员工的 `rls_session(..., read_only=True)` 只读事务内执行；
2. 模型永不算账：100% 复用驾驶舱与 V2.0 确定性查询引擎，与 `/api/workbench/*` 数值完全一致；
3. 严禁任何工具接收 password / secret / token 参数；
4. 硬岗位隔离 + `contains_sensitive_keys` 二次扫雷，业务员越权请求一律硬拦截；
5. 全部返回附带口径披露与 `NULL ≠ 0` 三态声明，严禁把缺失指标补成 0。
6. 统一零外传门禁（Fail-Closed）：全局开关 SMB_ZERO_EGRESS 或租户 V2 纯本地策略锁命中时，
   全部工具在打开数据库连接前以 `ZERO_EGRESS_BLOCKED` 硬拦截，绝不输出任何经营数据与金额。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import fields, is_dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, text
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
    query_operations,
    query_overview,
    query_products,
    query_weekly,
    resolve_filters,
)
from shangmao.api.cockpit_queries_l23 import query_procurement
from shangmao.auth.network_info import detect_lan_ipv4_addresses, load_remote_access_config
from shangmao.config import config_directory
from shangmao.db.engine import app_engine
from shangmao.db.session import rls_session
from shangmao.diagnosis import (
    BusinessPosture,
    classify_query_and_select_skills,
    run_meta_thinking_diagnosis_from_db,
)
from shangmao.finance.working_capital import query_working_capital_report
from shangmao.inventory.expiry_clearance_estimator import evaluate_expiry_clearance
from shangmao.modules.compiler import execute_module_spec
from shangmao.modules.store import ModuleNotFoundError, get_module_by_slug, list_visible_modules
from shangmao.ontology.concepts import stock_health_alerts
from shangmao.reconcile.master_dirty_checks import (
    MASTER_DIRTY_CHECKS,
    sanitize_master_dirty_for_role,
    scan_master_dirty_db,
)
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
from shangmao.v2_runtime import (
    V2RuntimeContext,
    resolve_tenant_v2_runtime,
    sanitize_safety_floor_for_role,
    sanitize_today_actions_for_non_finance,
)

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
_ZERO_EGRESS_BLOCKED_MESSAGE = (
    f"{ZERO_EGRESS_BLOCKED_CODE}: 企业已启用零外传/纯本地模板模式，"
    "MCP 禁止输出经营数据与金额"
)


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


def _strip_forbidden_keys_for_role(obj: Any, role: str) -> Any:
    fragments = ROLE_FORBIDDEN_KEY_FRAGMENTS.get(role, SENSITIVE_SALES_KEY_FRAGMENTS)
    if not fragments:
        return obj
    if isinstance(obj, dict):
        return {
            k: _strip_forbidden_keys_for_role(v, role)
            for k, v in obj.items()
            if not any(frag in str(k).lower() for frag in fragments)
        }
    if isinstance(obj, list):
        return [_strip_forbidden_keys_for_role(v, role) for v in obj]
    return obj


def _assert_role_clean(payload: Any, role: str, *, tool_name: str) -> None:
    hits = contains_sensitive_keys(payload, role)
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
    out = {
        "tool": tool_name,
        "viewer": {
            "tenant_id": viewer.tenant_id,
            "user_id": viewer.user_id,
            "role": viewer.role,
            "display_name": viewer.display_name or viewer.user_id,
            "read_only": True,
        },
        "caliber_notice": _CALIBER_NOTICE,
        **payload,
    }
    _assert_role_clean(out, viewer.role, tool_name=tool_name)
    return out


class ShangmaoMcpToolset:
    """商贸Bot 确定性只读 MCP 10 大工具实现（零 LLM 算账、全 RLS 只读事务）。"""

    def __init__(
        self,
        viewer_resolver: Callable[[], ViewerContext],
        *,
        config_dir: Path | None = None,
        engine: Engine | None = None,
        default_web_base_url: str = "http://127.0.0.1:8000",
    ) -> None:
        self._viewer_resolver = viewer_resolver
        self._config_root = config_directory(config_dir)
        self._engine = engine
        self._default_web_base_url = default_web_base_url.rstrip("/")

    def _eng(self) -> Engine:
        return self._engine if self._engine is not None else app_engine()

    def _resolve_viewer(self) -> ViewerContext:
        """全部工具统一经此取得访问者：身份解析后立即执行零外传门禁，确保 10 个工具 100% 无遗漏。"""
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
            statement_timeout_ms=_MCP_STATEMENT_TIMEOUT_MS,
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
            statement_timeout_ms=_MCP_STATEMENT_TIMEOUT_MS,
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
            statement_timeout_ms=_MCP_STATEMENT_TIMEOUT_MS,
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
            statement_timeout_ms=_MCP_STATEMENT_TIMEOUT_MS,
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
        return _wrap_envelope(
            "get_top_products_and_customers",
            viewer,
            {"products": products_env, "operations": operations_env},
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
            statement_timeout_ms=_MCP_STATEMENT_TIMEOUT_MS,
        ) as session:
            if viewer.role not in STAFF_ROLE_SET:
                # 业务员：只读安全非成本库存提醒，不触碰采购单、成本价与清库成本估值
                concept = stock_health_alerts(session, viewer.tenant_id, as_of_date=eff_day)
                safe_alerts = [
                    _strip_forbidden_keys_for_role(_json_safe(item), viewer.role)
                    for item in list(concept.items)[:clamped_limit]
                ]
                payload: dict[str, Any] = {
                    "as_of_date": eff_day.isoformat(),
                    "stock_alerts": safe_alerts,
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

            filters = _resolve_cockpit_filters(
                session, viewer, as_of_date=eff_day.isoformat()
            )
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
            statement_timeout_ms=_MCP_STATEMENT_TIMEOUT_MS,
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
            statement_timeout_ms=_MCP_STATEMENT_TIMEOUT_MS,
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
            statement_timeout_ms=_MCP_STATEMENT_TIMEOUT_MS,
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

        with rls_session(
            viewer.tenant_id,
            viewer.user_id,
            viewer.role,
            engine=self._eng(),
            read_only=True,
            statement_timeout_ms=_MCP_STATEMENT_TIMEOUT_MS,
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
                # 支持按店名直接匹配可见门店
                by_name = session.execute(
                    text(
                        "SELECT canonical_key FROM v_canonical_customers"
                        " WHERE tenant_id = :t"
                        "   AND (canonical_key = :k OR external_code = :k OR name = :k)"
                        " LIMIT 1"
                    ),
                    {"t": viewer.tenant_id, "k": resolved_ck},
                ).scalar()
                if by_name is not None:
                    resolved_ck = str(by_name)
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
                    safe_p = _strip_forbidden_keys_for_role(_json_safe(payload), viewer.role)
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
                safe_e = _strip_forbidden_keys_for_role(_json_safe(empty_p), viewer.role)
                _assert_role_clean(safe_e, viewer.role, tool_name="run_growth_meta_diagnosis")
                return _wrap_envelope("run_growth_meta_diagnosis", viewer, safe_e)

            meta_res = run_meta_thinking_diagnosis_from_db(
                session,
                viewer.tenant_id,
                query=clean_q,
                store_canonical_key=resolved_ck,
                as_of_date=eff_aod,
                role=diag_role,
                case_id=f"MCP-META-{resolved_ck[-16:]}",
                canonical_sku=clean_sku,
                credit_limit_cents=credit_limit_cents if viewer.role in FINANCE_ROLES else None,
                business_posture=posture,
                max_skills=max_skills,
            )
            data = _strip_forbidden_keys_for_role(_json_safe(meta_res.to_dict()), viewer.role)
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
            statement_timeout_ms=_MCP_STATEMENT_TIMEOUT_MS,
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


__all__ = ["ZERO_EGRESS_BLOCKED_CODE", "ShangmaoMcpToolset", "ZeroEgressBlockedError"]
