"""商圈洞察（WO-58）REST API 路由：同商圈缺口四象限、一店三卡、进店反馈与片区排噪配置。

角色矩阵与写保护（冻结契约 WO-58 §3.3，范式对齐 target_profit_routes）：
- GET  /api/workbench/distill-insights       STAFF_ROLE_SET（sales 403；ops/scm 不含毛利口径）
- GET  /api/workbench/distill-visit-cards    ALL_ROLES（sales 仅本人管辖门店，全岗位零敏感键）
- POST /api/workbench/distill-visit-cards/feedback  ALL_ROLES + 非 Demo + 非只读令牌 + 同源 CSRF
- POST /api/workbench/distill-context-config boss/admin/ops + 非 Demo + 非只读令牌 + 同源 CSRF

引擎装载：`shangmao.distill` 是可选计算模块，这里一律按需动态导入，不在模块顶层硬依赖。
包尚未就位（未安装或缺少对应函数）时，GET 返回安全的只读空结构
（availability.status = "engine_pending"），写接口返回 503；包就位后无需改动本文件
即自动直调真实引擎，也可用 `override_distill_engine` 注入替身做测试。

出口铁律：任何响应返回前先按岗位递归剔除敏感键，再断言 `contains_sensitive_keys`
为空；仍不为空则 500 安全阻断，绝不外泄。

路由到界面的稳定契约（引擎输出字段如有差异，只需核对 `_ui` 别名表，不改前端）：
- 四象限气泡 `quadrant.points[*]._ui`：label / quadrant / x / y / size_value / facts
- 门店分诊行 `triage.rows[*]._ui`：customer_name / area_label / triage_kind /
  days_since_last / median_interval_days / latest_doc_no / latest_doc_ref /
  basis_text / gap_summary / noise_reason / suggested_action / ar_blocked
- 一店三卡 `stores[*].cards[*]._ui`：title / kind_label / basis_text / opening_pitch
- 五连体检 `health_gate.checks[*]`：code / label / status / detail / value / value_kind /
  metrics（岗位净化后的原始指标）/ facts（归一化指标）

禁推硬锁（一店三卡）：`GET /api/workbench/distill-visit-cards` 先取「禁推商品 + 逾期欠款门店」
两个纯整数 ID 锁集（近 90 天候选窗 ∪ 近 30 天短窗的并集），能接收入参的引擎在引擎层先行过滤，
出口归一化层再做一次剔除，双保险
确保负毛利亏损品与逾期门店的强推卡在任何合流阶段都不上屏。成本可见岗位复用当前会话取锁集；
其余岗位用一次短生命周期的内部只读 boss 会话，只带出 ID 集合，不带出会话与任何金额。
"""

from __future__ import annotations

import importlib
import inspect
import json
import logging
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal, TypeVar, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import (
    ALL_ROLES,
    COST_VISIBLE_ROLES,
    TAB_ROLES,
    require_not_demo,
    require_roles,
    require_same_origin,
    resolve_viewer,
)
from shangmao.api.cockpit_queries import CockpitFilters, _l1_ready
from shangmao.api.cockpit_queries_core import _disclosure_out, _meta, safe_ratio_pct
from shangmao.api.cockpit_schemas import AvailabilityBlock, TabEnvelope
from shangmao.auth.viewer import (
    ROLE_FORBIDDEN_KEY_FRAGMENTS,
    SENSITIVE_SALES_KEY_FRAGMENTS,
    ViewerContext,
    contains_sensitive_keys,
    contains_sensitive_sales_keys,
)
from shangmao.db.engine import app_engine
from shangmao.db.session import http_readonly_rls_session, rls_session
from shangmao.ontology.concepts import _same_session_disclosure
from shangmao.reconcile.cost_evidence import COSTED_SALES_LINES_SQL, terminal_goods_returns_sql
from shangmao.reconcile.snapshots import OVERDUE_CUSTOMERS_SQL
from shangmao.targets.models import shanghai_today

logger = logging.getLogger(__name__)

EngineFn = Callable[..., Any]
T = TypeVar("T")

DISTILL_TAB_ID = "distill-insights"
DISTILL_TAB_TITLE = "商圈与卖进"

# 冻结契约枚举的本地镜像（与 shangmao.distill.contracts 保持一致，包未就位时同样可用）
FEEDBACK_CODES: tuple[str, ...] = (
    "restock_now",
    "stock_plenty",
    "bought_elsewhere",
    "switched_sku",
    "skip_today",
)
CARD_KINDS: tuple[str, ...] = ("store_churn", "peer_gap", "routine_replenish")
QUADRANT_KINDS: tuple[str, ...] = (
    "star_pillar",
    "high_potential",
    "volume_traffic",
    "loss_isolated",
    "unverified_cost",
)
TRIAGE_KINDS: tuple[str, ...] = ("peer_gap", "true_churn", "muted_noise")
COST_TRUST_TIERS: tuple[str, ...] = (
    "book_verified",
    "book_only_rebate_caveat",
    "cost_unreliable_disabled",
)

_CONTEXT_WRITE_ROLES: frozenset[str] = frozenset({"boss", "admin", "ops"})
_MAX_ANALYSIS_DAYS = 366
_MAX_CONFIG_ROWS = 200
_DEFAULT_FESTIVAL_PACK = "east_central_monsoon"
_CALIBER_NOTE = (
    "商圈与卖进：可卖进主品选品池、同商圈空白缺口与门店真假停购排噪分诊，"
    "全部由已确认单据确定性核算，零大模型算账"
)
_UNLOCK_HINT = "请先导入销售订单、销售商品明细、客户档案与商品主档，即可开启「商圈与卖进」"
_ENGINE_PENDING_NOTICE = "商圈与卖进计算组件尚未就绪，当前暂无数据，请联系管理员升级后再试。"
# 内部只读守卫会话的占位用户标识：仅用于取禁推锁集，不代表任何真实访问者
_GUARD_USER_ID = "__distill_guard__"
# 一店三卡的候选品取自近 90 天同片区进货，锁集窗口与之对齐
_LOCK_WINDOW_DAYS = 90
# 锁集再并入近 30 天短窗（与老板端默认 30d 视图同口径）：近窗由盈转亏的商品同样硬锁
_LOCK_SHORT_WINDOW_DAYS = 30
_LOCK_TOXIC_RETURN_RATE_PCT = 25
_LOCKSET_UNAVAILABLE = "禁推校验暂时无法完成，为避免误推已暂缓展示跟进卡，请稍后重试"
_ENGINE_SELF_CHECK_FAILED = "计算组件自检未通过，本项已安全降级，请联系管理员核查"
_ENGINE_CALC_FAILED = "计算组件执行异常，本项已安全降级，请稍后重试或联系管理员"
# 引擎内部异常一律安全降级，不抛裸 500；PermissionError / LookupError 是明确拒绝，继续上抛
_ENGINE_ERRORS: tuple[type[BaseException], ...] = (
    SQLAlchemyError,
    RuntimeError,
    ValueError,
    ArithmeticError,
)

LocalCredentials = Annotated[HTTPBasicCredentials | None, Depends(HTTPBasic(auto_error=False))]

# ── 引擎装载 ───────────────────────────────────────────────────────────────────

_ENGINE_SPECS: dict[str, tuple[str, str]] = {
    "compute_distill_insights": ("quadrant_and_gaps", "compute_distill_insights"),
    "run_distill_health_gate": ("health_gate", "run_distill_health_gate"),
    "query_store_visit_three_cards": ("visit_cards", "query_store_visit_three_cards"),
    "submit_visit_card_feedback": ("visit_cards", "submit_visit_card_feedback"),
    "compute_rep_anti_gaming_summary": ("visit_cards", "compute_rep_anti_gaming_summary"),
    # 窗口 B 冻结接缝：返回 (excluded_product_ids, blocked_customer_ids) 两个纯整数 ID 集
    "compute_recommendation_exclusions": (
        "quadrant_and_gaps",
        "compute_recommendation_exclusions",
    ),
    "load_national_festival_packs": ("calendar_noise", "load_national_festival_packs"),
}
_injected_engine: dict[str, EngineFn | None] = {}
_imported_engine: dict[str, EngineFn | None] = {}


def _import_engine_fn(name: str) -> EngineFn | None:
    module_name, func_name = _ENGINE_SPECS[name]
    try:
        module = importlib.import_module(f"shangmao.distill.{module_name}")
    except ModuleNotFoundError as exc:
        missing = str(exc.name or "")
        if missing == "shangmao.distill" or missing.startswith("shangmao.distill."):
            return None
        raise
    fn = getattr(module, func_name, None)
    return fn if callable(fn) else None


def resolve_distill_engine(name: str) -> EngineFn | None:
    """解析引擎函数：测试或灰度注入优先，其次动态导入；包未就位时返回 None。"""
    if name not in _ENGINE_SPECS:
        raise KeyError(f"未知的商圈洞察引擎函数: {name}")
    if name in _injected_engine:
        return _injected_engine[name]
    if name not in _imported_engine:
        _imported_engine[name] = _import_engine_fn(name)
    return _imported_engine[name]


@contextmanager
def override_distill_engine(**functions: EngineFn | None) -> Iterator[None]:
    """临时注入引擎函数（传 None 表示强制按未就绪处理），退出时恢复。"""
    saved = dict(_injected_engine)
    _injected_engine.update(functions)
    try:
        yield
    finally:
        _injected_engine.clear()
        _injected_engine.update(saved)


@contextmanager
def _engine_savepoint(session: Session) -> Iterator[None]:
    """引擎调用失败只回滚到保存点，保证同一只读事务内其余体检可继续执行。"""
    try:
        bound = session.in_transaction() and session.get_bind() is not None
    except SQLAlchemyError:
        bound = False
    if not bound:
        yield
        return
    with session.begin_nested():
        yield


def _db_error_http(exc: SQLAlchemyError) -> HTTPException:
    """把数据库异常翻译成不泄露细节的中文提示（只看 sqlstate，不回显原始报错）。"""
    sqlstate = getattr(getattr(exc, "orig", None), "sqlstate", None)
    if sqlstate in {"42P01", "42703"}:
        return HTTPException(
            503, "数据底座尚未升级完成（缺少商圈与卖进所需表或字段），请先执行数据库迁移"
        )
    if sqlstate == "57014":
        return HTTPException(503, "本次核算超时，请缩小时间区间后重试")
    if sqlstate == "42501":
        return HTTPException(403, "当前身份无权执行该操作（数据库行级权限已拒绝）")
    logger.warning("商圈洞察数据库异常: %s", type(exc).__name__)
    return HTTPException(503, "数据服务暂时不可用，请稍后重试或联系管理员查看服务日志")


def _db_error_hint(exc: SQLAlchemyError) -> str:
    http_exc = _db_error_http(exc)
    return str(http_exc.detail)


def _engine_error_hint(exc: BaseException) -> str:
    """引擎内部异常的安全中文提示：只区分自检未通过与执行异常，绝不回显原始报错。"""
    if isinstance(exc, SQLAlchemyError):
        return _db_error_hint(exc)
    return _ENGINE_SELF_CHECK_FAILED if isinstance(exc, RuntimeError) else _ENGINE_CALC_FAILED


def _engine_error_http(exc: BaseException) -> HTTPException:
    if isinstance(exc, SQLAlchemyError):
        return _db_error_http(exc)
    logger.warning("商圈洞察引擎异常: %s", type(exc).__name__)
    return HTTPException(503, _engine_error_hint(exc))


def _accepts_engine_kwargs(fn: Callable[..., Any], names: Sequence[str]) -> bool:
    """判断引擎函数是否显式声明了这些关键字参数（或接受 ``**kwargs``）。"""
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    if any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params):
        return True
    declared = {
        param.name for param in params if param.kind is not inspect.Parameter.VAR_POSITIONAL
    }
    return all(name in declared for name in names)


# ── 敏感键出口扫雷 ─────────────────────────────────────────────────────────────

# 既有岗位片段表之外的兜底片段：毛利额、利润、毛利率对全部非成本可见岗位一律不出
_NON_FINANCIAL_EXTRA_FRAGMENTS: tuple[str, ...] = ("gp_cents", "gp_amount", "profit", "margin")
_OPS_EXTRA_COST_FRAGMENTS: tuple[str, ...] = ("cost_amount", "cost_price", "cost_total")
# 一店三卡对全岗位物理零成本、零毛利、零返利、零账龄，故比岗位片段表更严
VISIT_CARD_FORBIDDEN_KEY_FRAGMENTS: tuple[str, ...] = (
    *SENSITIVE_SALES_KEY_FRAGMENTS,
    *_NON_FINANCIAL_EXTRA_FRAGMENTS,
    "cost",
    "rebate",
    "aging",
)
_SALES_TEXT_DENY = re.compile(r"毛利|成本|进价|底价|利润|返利|账龄")


def _role_fragments(role: str) -> tuple[str, ...]:
    base = ROLE_FORBIDDEN_KEY_FRAGMENTS.get(role, SENSITIVE_SALES_KEY_FRAGMENTS)
    if not base:
        return ()
    extra = _NON_FINANCIAL_EXTRA_FRAGMENTS
    if role == "ops":
        extra = (*extra, *_OPS_EXTRA_COST_FRAGMENTS)
    return (*base, *extra)


def strip_forbidden_keys(payload: Any, fragments: Sequence[str]) -> tuple[Any, list[str]]:
    """递归重建载荷并剔除命中敏感片段的字典键，返回（净化后载荷, 被剔除键名）。"""
    if isinstance(payload, dict):
        cleaned: dict[str, Any] = {}
        removed: list[str] = []
        for key, value in payload.items():
            key_text = str(key)
            if any(frag in key_text.lower() for frag in fragments):
                removed.append(key_text)
                continue
            child, child_removed = strip_forbidden_keys(value, fragments)
            cleaned[key_text] = child
            removed.extend(child_removed)
        return cleaned, removed
    if isinstance(payload, list):
        items: list[Any] = []
        list_removed: list[str] = []
        for value in payload:
            child, child_removed = strip_forbidden_keys(value, fragments)
            items.append(child)
            list_removed.extend(child_removed)
        return items, list_removed
    return payload, []


def enforce_role_safe(payload: T, role: str) -> T:
    """出口铁律：先按岗位剔除敏感键，再断言 `contains_sensitive_keys` 为空，否则 500 阻断。"""
    cleaned, removed = strip_forbidden_keys(payload, _role_fragments(role))
    if removed:
        logger.warning(
            "商圈洞察响应已按岗位 %s 剔除敏感键: %s", role, ",".join(sorted(set(removed)))
        )
    leaks = contains_sensitive_keys(cleaned, role)
    if leaks:
        logger.error("商圈洞察响应仍含岗位 %s 禁止的敏感键，已安全阻断", role)
        raise HTTPException(500, "响应敏感键自检未通过，已安全阻断，请联系管理员核查")
    return cast(T, cleaned)


def enforce_visit_cards_safe(payload: T, role: str) -> T:
    """一店三卡出口：全岗位按最严片段剔除敏感键并断言零命中；业务员另做文本扫雷。"""
    cleaned, removed = strip_forbidden_keys(payload, VISIT_CARD_FORBIDDEN_KEY_FRAGMENTS)
    if removed:
        logger.warning("一店三卡响应已剔除敏感键: %s", ",".join(sorted(set(removed))))
    if role == "sales":
        cleaned = _redact_sensitive_text(cleaned)
    leaks = contains_sensitive_sales_keys(cleaned)
    if leaks:
        logger.error("一店三卡响应仍含敏感键，已安全阻断")
        raise HTTPException(500, "响应敏感键自检未通过，已安全阻断，请联系管理员核查")
    return cast(T, cleaned)


def _redact_sensitive_text(node: Any) -> Any:
    """业务员载荷文本扫雷：命中毛利、成本、进价、底价、利润、返利、账龄的整段文案置空。"""
    if isinstance(node, str):
        return "" if _SALES_TEXT_DENY.search(node) else node
    if isinstance(node, dict):
        return {str(k): _redact_sensitive_text(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_redact_sensitive_text(v) for v in node]
    return node


# ── 归一化工具（别名表：引擎输出字段如有差异仅需在此对齐）──────────────────────


def _pick(node: dict[str, Any], aliases: Sequence[str]) -> Any:
    for key in aliases:
        value = node.get(key)
        if value is not None:
            return value
    return None


def _as_num(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _as_int(value: Any) -> int | None:
    num = _as_num(value)
    return int(num) if num is not None else None


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        return "、".join(part for part in (_as_str(item) for item in value) if part)
    if isinstance(value, (bool, int, float, Decimal, date)):
        return str(value)
    return ""


def _as_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, Decimal)):
        return float(value) != 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "y", "是"}:
            return True
        if normalized in {"false", "0", "no", "n", "否", ""}:
            return False
    return None


def _walk_dicts(node: Any, visit: Callable[[dict[str, Any]], None]) -> None:
    if isinstance(node, dict):
        visit(node)
        for value in node.values():
            _walk_dicts(value, visit)
    elif isinstance(node, list):
        for item in node:
            _walk_dicts(item, visit)


def _kind_of(row: dict[str, Any], keys: Sequence[str], allowed: frozenset[str]) -> str | None:
    for key in keys:
        value = row.get(key)
        if isinstance(value, str) and value in allowed:
            return value
    return None


def _harvest(payload: Any, keys: Sequence[str], allowed: frozenset[str]) -> list[dict[str, Any]]:
    """按契约枚举值在全树采集行（与容器键名无关），同一对象只采一次并保持首次出现顺序。"""
    found: list[dict[str, Any]] = []
    seen: set[int] = set()

    def _visit(row: dict[str, Any]) -> None:
        if id(row) in seen:
            return
        if _kind_of(row, keys, allowed) is not None:
            seen.add(id(row))
            found.append(row)

    _walk_dicts(payload, _visit)
    return found


def _to_plain_dict(result: Any, include_financial: bool) -> dict[str, Any]:
    """把引擎数据类结果转成字典：优先 `to_dict(include_financial=...)`，其次 dataclass/字典。"""
    if result is None:
        return {}
    to_dict = getattr(result, "to_dict", None)
    if callable(to_dict):
        try:
            plain = to_dict(include_financial=include_financial)
        except TypeError:
            plain = to_dict()
        return dict(plain) if isinstance(plain, dict) else {}
    if isinstance(result, dict):
        return dict(result)
    fields = getattr(type(result), "__dataclass_fields__", None)
    if fields:
        return {name: getattr(result, name) for name in fields}
    return {}


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


def _doc_ref(doc_no: str, explicit: Any) -> str:
    raw = _as_str(explicit) or doc_no
    if not raw:
        return ""
    return raw if ":" in raw else f"sales_order:{raw}"


# ── 四象限气泡 ─────────────────────────────────────────────────────────────────

_QUADRANT_KIND_KEYS = ("quadrant", "quadrant_kind")
_POINT_ID_A = ("product_id",)
_POINT_SKU_A = ("sku", "product_sku", "product_code")
_POINT_NAME_A = ("product_name", "name", "sku_name")
_POINT_X_A = (
    "x",
    "x_value",
    "x_score",
    "axis_x",
    "breadth_score",
    "coverage_score",
    "peer_coverage_pct",
    "peer_coverage",
)
_POINT_Y_BASE_A = ("y", "y_value", "y_score", "axis_y")
# 毛利口径别名只对成本可见岗位参与归一：非成本岗位绝不由毛利字段推导纵轴或气泡大小
_POINT_Y_MARGIN_A = ("net_margin_pct", "margin_pct")
_POINT_Y_REBUY_A = (
    "rebuy_rate_pct",
    "rebuy_pct",
    "repeat_rate_pct",
    "reorder_rate_pct",
    "repurchase_pct",
    "repurchase_activity",
)
_POINT_SIZE_COMMON_A = ("size", "bubble_size", "weight")
_POINT_SIZE_GP_A = (
    "monthly_gp_cents",
    "gp_cents",
    "gross_profit_cents",
    "net_margin_cents",
)
_POINT_SIZE_QTY_A = (
    "qty",
    "sold_qty",
    "cartons",
    "base_qty",
    "sales_qty",
    "est_boxes",
    "monthly_sales_qty",
)
_POINT_DIST_A = (
    "distribution_pct",
    "penetration_pct",
    "dist_rate_pct",
    "coverage_pct",
    "peer_coverage_pct",
    "peer_coverage",
)
_POINT_REBUY_A = _POINT_Y_REBUY_A
_POINT_MARGIN_A = ("net_margin_pct", "margin_pct", "gross_margin")
_POINT_GP_A = ("monthly_gp_cents", "gp_cents", "gross_profit_cents", "net_margin_cents")
_POINT_QTY_A = _POINT_SIZE_QTY_A


def _normalize_point(row: dict[str, Any], *, include_financial: bool) -> dict[str, Any]:
    kind = _kind_of(row, _QUADRANT_KIND_KEYS, frozenset(QUADRANT_KINDS)) or "unverified_cost"
    sku = _as_str(_pick(row, _POINT_SKU_A))
    name = _as_str(_pick(row, _POINT_NAME_A))
    y_aliases = (
        (*_POINT_Y_BASE_A, *_POINT_Y_MARGIN_A, *_POINT_Y_REBUY_A)
        if include_financial
        else (*_POINT_Y_BASE_A, *_POINT_Y_REBUY_A)
    )
    size_aliases = (
        (*_POINT_SIZE_COMMON_A, *_POINT_SIZE_GP_A, *_POINT_SIZE_QTY_A)
        if include_financial
        else (*_POINT_SIZE_COMMON_A, *_POINT_SIZE_QTY_A)
    )
    facts: list[dict[str, Any]] = []
    fact_specs: list[tuple[str, Sequence[str], str, bool]] = [
        ("同群铺市率", _POINT_DIST_A, "pct", False),
        ("条件复购率", _POINT_REBUY_A, "pct", False),
        ("账面净毛利率", _POINT_MARGIN_A, "pct", True),
        ("月均毛利额", _POINT_GP_A, "cents", True),
        ("期间销量", _POINT_QTY_A, "num", False),
    ]
    for label, aliases, fact_kind, financial in fact_specs:
        if financial and not include_financial:
            continue
        value = _as_num(_pick(row, aliases))
        if value is not None:
            facts.append({"label": label, "kind": fact_kind, "value": value})
    # 隔离带口径：亏损品对全岗位隔离；「成本待核」只在财务视角下代表确实缺成本，
    # 非成本岗位的纵轴是复购活跃度，正常在售品照常落点，不整批塞进无坐标隔离带
    banded = kind == "loss_isolated" or (kind == "unverified_cost" and include_financial)
    ui = {
        "label": name or sku or "未命名商品",
        "product_id": _as_int(_pick(row, _POINT_ID_A)),
        "sku": sku,
        "quadrant": kind,
        "x": _as_num(_pick(row, _POINT_X_A)),
        "y": None if banded else _as_num(_pick(row, y_aliases)),
        "size_value": _as_num(_pick(row, size_aliases)),
        "facts": facts,
    }
    return {**row, "_ui": ui}


def _normalize_quadrant(
    raw: dict[str, Any], *, include_financial: bool
) -> dict[str, Any]:
    harvested = _harvest(raw, _QUADRANT_KIND_KEYS, frozenset(QUADRANT_KINDS))
    points = [
        _normalize_point(row, include_financial=include_financial) for row in harvested
    ]
    summary = dict.fromkeys(QUADRANT_KINDS, 0)
    for point in points:
        summary[str(point["_ui"]["quadrant"])] += 1
    plotted = [
        point["_ui"]
        for point in points
        if point["_ui"]["x"] is not None and point["_ui"]["y"] is not None
    ]
    x_median = _as_num(_pick(raw, ("x_median", "x_mid", "median_x")))
    if x_median is None:
        x_median = _median([float(item["x"]) for item in plotted])
    y_median = _as_num(_pick(raw, ("y_median", "y_mid", "median_y")))
    if y_median is None:
        y_median = _median([float(item["y"]) for item in plotted])
    axis_labels = {
        "x": _as_str(_pick(raw, ("x_axis_label", "x_label", "axis_x_label"))) or "同群铺市广度",
        "y": _as_str(_pick(raw, ("y_axis_label", "y_label", "axis_y_label")))
        or ("账面净毛利率" if include_financial else "条件复购活跃度"),
    }
    return {
        "points": points,
        "summary": summary,
        "x_median": x_median,
        "y_median": y_median,
        "axis_labels": axis_labels,
    }


# ── 门店真假停购分诊 ───────────────────────────────────────────────────────────

_TRIAGE_KIND_KEYS = ("triage_kind", "triage")
_TRIAGE_ID_A = ("customer_id", "store_id")
_TRIAGE_NAME_A = ("customer_name", "store_name", "name", "customer", "store")
_TRIAGE_AREA_A = (
    "area_label",
    "area_name",
    "area_key",
    "cluster_label",
    "peer_group_label",
    "peer_group",
    "cluster_name",
    "business_area",
    "route_name",
    "category_group",
)
_TRIAGE_DAYS_A = (
    "days_since_last_order",
    "days_since_last",
    "silent_days",
    "days_no_order",
    "days_without_order",
    "gap_days",
)
_TRIAGE_INTERVAL_A = ("median_interval_days", "median_interval", "median_days")
_TRIAGE_DOC_A = ("latest_doc_no", "last_doc_no", "doc_no", "latest_order_doc_no")
_TRIAGE_DOC_REF_A = ("latest_doc_ref", "doc_ref", "last_doc_ref")
_TRIAGE_DATE_A = ("latest_order_date", "last_order_date", "last_order_on", "latest_business_date")
_TRIAGE_BASIS_A = ("basis_text", "reason_text", "plain_reason", "reason", "basis", "evidence_text")
_TRIAGE_NOISE_A = ("noise_reason_label", "noise_reason", "muted_reason", "grace_reason")
_TRIAGE_GRACE_A = ("extra_grace_days", "grace_days")
_TRIAGE_GAP_LIST_A = (
    "gap_product_names",
    "missing_a_names",
    "missing_product_names",
    "gap_names",
    "gap_skus",
    "missing_skus",
)
_TRIAGE_GAP_TEXT_A = ("gap_summary", "gap_text", "missing_summary", "gap_desc")
_TRIAGE_GAP_GP_A = (
    "gap_gp_cents",
    "gap_gross_profit_cents",
    "peer_gap_gp_cents",
    "recoverable_gp_cents",
    "net_margin_cents",
    "est_monthly_gp_cents",
)
_TRIAGE_GAP_QTY_A = ("gap_qty", "gap_cartons", "gap_boxes", "peer_gap_qty", "est_boxes")
_TRIAGE_ACTION_A = ("suggested_action", "recommended_action", "next_action", "action")
_TRIAGE_AR_A = ("ar_overdue_blocked", "ar_blocked", "has_overdue_ar", "overdue_blocked", "ar_hold")
_TRIAGE_CREDIT_A = ("credit_guard_label", "credit_guard_text", "ar_guard_label")
_TRIAGE_BLOCKED_ACTION = "先对账催收，逾期结清后再谈补货缺口"
_TRIAGE_PEER_BASIS = "同群同业态门店都在卖，本店还没进"


def _gap_names_text(products: Any, limit: int = 3) -> str:
    """把引擎结构化缺口商品列表拼成展示文案（只取名称，不碰任何金额）。"""
    if not isinstance(products, (list, tuple)):
        return ""
    names: list[str] = []
    for item in products:
        name = _as_str(_pick(item, _POINT_NAME_A)) if isinstance(item, dict) else _as_str(item)
        if name and name not in names:
            names.append(name)
    if not names:
        return ""
    shown = "、".join(names[:limit])
    return f"{shown}等 {len(names)} 款" if len(names) > limit else shown


def _triage_basis_text(row: dict[str, Any], kind: str) -> str:
    """引擎只给结构化字段时，按进货节奏拼一句大白话依据（不产生任何新数字）。"""
    days = _as_int(_pick(row, _TRIAGE_DAYS_A))
    median = _positive_or_none(_pick(row, _TRIAGE_INTERVAL_A))
    if days is not None and median is not None:
        return f"按平时每 {median} 天进一次货，这次已经 {days} 天没下单"
    # 有缺口才说「同群都在卖」；纯逾期拦截、没有缺口商品的门店只留拦截原因
    if kind == "peer_gap" and (row.get("gap_product_names") or row.get("gap_products")):
        return _TRIAGE_PEER_BASIS
    return ""


def _positive_or_none(value: Any) -> int | None:
    """非正数没有展示意义：归一为 None，前端统一渲染「—」，绝不显示「0 天」。"""
    num = _as_int(value)
    return num if num is not None and num > 0 else None


def _normalize_triage_row(row: dict[str, Any], *, include_financial: bool) -> dict[str, Any]:
    kind = _kind_of(row, _TRIAGE_KIND_KEYS, frozenset(TRIAGE_KINDS)) or "muted_noise"
    doc_no = _as_str(_pick(row, _TRIAGE_DOC_A))
    credit_label = _as_str(_pick(row, _TRIAGE_CREDIT_A))
    ar_blocked = _as_bool(_pick(row, _TRIAGE_AR_A))
    if ar_blocked is None:
        ar_blocked = bool(credit_label)
    basis_text = _as_str(_pick(row, _TRIAGE_BASIS_A)) or _triage_basis_text(row, kind)
    if ar_blocked and credit_label and credit_label not in basis_text:
        # 逾期拦截的原因写进依据，业务员与老板都看得出为什么暂缓强推
        basis_text = f"{credit_label}；{basis_text}" if basis_text else credit_label
    ui = {
        "customer_id": _as_int(_pick(row, _TRIAGE_ID_A)),
        "customer_name": _as_str(_pick(row, _TRIAGE_NAME_A)) or "未命名门店",
        "area_label": _as_str(_pick(row, _TRIAGE_AREA_A)),
        "triage_kind": kind,
        "days_since_last": _as_int(_pick(row, _TRIAGE_DAYS_A)),
        "median_interval_days": _positive_or_none(_pick(row, _TRIAGE_INTERVAL_A)),
        "extra_grace_days": _as_int(_pick(row, _TRIAGE_GRACE_A)),
        "latest_doc_no": doc_no,
        "latest_doc_ref": _doc_ref(doc_no, _pick(row, _TRIAGE_DOC_REF_A)),
        "latest_order_date": _as_str(_pick(row, _TRIAGE_DATE_A)),
        "basis_text": basis_text,
        "gap_summary": (
            _as_str(_pick(row, _TRIAGE_GAP_LIST_A))
            or _as_str(_pick(row, _TRIAGE_GAP_TEXT_A))
            or _gap_names_text(row.get("gap_products"))
        ),
        "noise_reason": _as_str(_pick(row, _TRIAGE_NOISE_A)),
        "gap_qty": _as_num(_pick(row, _TRIAGE_GAP_QTY_A)),
        # 逾期拦截行的建议动作强制为催收优先，不被引擎给的通用补货动作覆盖
        "suggested_action": (_TRIAGE_BLOCKED_ACTION if ar_blocked else "")
        or _as_str(_pick(row, _TRIAGE_ACTION_A)),
        "ar_blocked": ar_blocked,
    }
    # 毛利缺口只对成本可见岗位输出，非成本岗位的 `_ui` 里连键名都不出现
    if include_financial:
        ui["gap_gp_cents"] = _as_int(_pick(row, _TRIAGE_GAP_GP_A))
    return {**row, "_ui": ui}


def _peer_gaps_by_customer(raw: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """引擎 `peer_gaps` 按门店索引（同一门店只取首次出现）。"""
    out: dict[int, dict[str, Any]] = {}
    items = raw.get("peer_gaps")
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        cid = _as_int(_pick(item, _TRIAGE_ID_A))
        if cid is not None and cid not in out:
            out[cid] = item
    return out


def _peer_context(gap: dict[str, Any] | None) -> dict[str, Any]:
    """同商圈缺口行携带的片区 / 同群上下文，用于补全停购分诊行的「片区 / 商圈」。"""
    if gap is None:
        return {}
    ctx = {
        key: gap[key]
        for key in ("route_name", "category_group", "area_key", "customer_name")
        if gap.get(key) not in (None, "")
    }
    return ctx


def _peer_gap_row(gap: dict[str, Any], *, include_financial: bool) -> dict[str, Any]:
    """把一条引擎同商圈缺口记录整理成分诊行原料（`triage_kind = peer_gap`）。"""
    products = gap.get("gap_products")
    items = [p for p in products if isinstance(p, dict)] if isinstance(products, list) else []
    names = [name for name in (_as_str(_pick(p, _POINT_NAME_A)) for p in items) if name]
    credit_label = _as_str(_pick(gap, _TRIAGE_CREDIT_A))
    blocked = _as_bool(_pick(gap, _TRIAGE_AR_A))
    row: dict[str, Any] = {
        **_peer_context(gap),
        "customer_id": _as_int(_pick(gap, _TRIAGE_ID_A)),
        "customer_name": _as_str(_pick(gap, _TRIAGE_NAME_A)),
        "triage_kind": "peer_gap",
        "gap_products": items,
        "gap_product_names": names,
        "gap_product_ids": [
            pid for pid in (_as_int(_pick(p, _POINT_ID_A)) for p in items) if pid is not None
        ],
        "overdue_blocked": bool(blocked) or bool(credit_label),
        "credit_guard_label": credit_label or None,
        "gap_qty": _as_num(_pick(gap, _TRIAGE_GAP_QTY_A)),
    }
    if include_financial:
        row["gap_gp_cents"] = _as_int(_pick(gap, _TRIAGE_GAP_GP_A))
    return row


def _merge_peer_gap(
    target: dict[str, Any], gap_row: dict[str, Any], *, include_financial: bool
) -> None:
    """把缺口商品与逾期标记补入已有分诊行：不新增行、不改动原分诊类型。"""
    merged = {key: value for key, value in target.items() if key != "_ui"}
    owned = merged.get("gap_product_names")
    names = [str(name) for name in owned] if isinstance(owned, (list, tuple)) else []
    names += [name for name in gap_row["gap_product_names"] if name not in names]
    merged["gap_product_names"] = names
    for key in ("route_name", "category_group", "area_key", "credit_guard_label"):
        if gap_row.get(key) and not merged.get(key):
            merged[key] = gap_row[key]
    if gap_row["overdue_blocked"]:
        merged["overdue_blocked"] = True
    for key in ("gap_products", "gap_qty", "gap_gp_cents"):
        if gap_row.get(key) and not merged.get(key):
            merged[key] = gap_row[key]
    target.update(_normalize_triage_row(merged, include_financial=include_financial))


def _normalize_triage(raw: dict[str, Any], *, include_financial: bool) -> dict[str, Any]:
    peer_gaps = _peer_gaps_by_customer(raw)
    rows: list[dict[str, Any]] = []
    by_key: dict[tuple[int | None, str], dict[str, Any]] = {}
    for row in _harvest(raw, _TRIAGE_KIND_KEYS, frozenset(TRIAGE_KINDS)):
        cid = _as_int(_pick(row, _TRIAGE_ID_A))
        kind = _kind_of(row, _TRIAGE_KIND_KEYS, frozenset(TRIAGE_KINDS)) or "muted_noise"
        key = (cid, kind)
        if key in by_key:
            # 同一 (customer_id, triage_kind) 只计一次，避免同一门店重复计数
            continue
        gap = peer_gaps.get(cid) if cid is not None else None
        enriched = {**_peer_context(gap), **row}
        normalized = _normalize_triage_row(enriched, include_financial=include_financial)
        by_key[key] = normalized
        rows.append(normalized)
    # 门店分诊与同商圈缺口合流：有有效缺口或被逾期拦截的门店才进入清单
    for cid, gap in peer_gaps.items():
        gap_row = _peer_gap_row(gap, include_financial=include_financial)
        if not gap_row["gap_product_names"] and not gap_row["overdue_blocked"]:
            continue
        existing = by_key.get((cid, "peer_gap"))
        if existing is None:
            existing = next((row for (owner, _kind), row in by_key.items() if owner == cid), None)
        if existing is not None:
            _merge_peer_gap(existing, gap_row, include_financial=include_financial)
            continue
        normalized = _normalize_triage_row(gap_row, include_financial=include_financial)
        by_key[(cid, "peer_gap")] = normalized
        rows.append(normalized)
    summary = dict.fromkeys(TRIAGE_KINDS, 0)
    for row in rows:
        summary[str(row["_ui"]["triage_kind"])] += 1
    return {"rows": rows, "summary": summary}


# ── 五连数据体检 ───────────────────────────────────────────────────────────────

_HG_TIER_A = ("cost_trust_tier", "trust_tier", "tier")
_HG_CHECKS_KEYS = ("checks", "health_checks", "gate_checks", "items", "results")
_HG_CODE_A = ("code", "key", "check_code", "id", "name")
_HG_LABEL_A = ("label", "title", "check_name", "name", "title_text")
_HG_STATUS_A = ("status", "level", "result", "state", "grade")
_HG_DETAIL_A = ("detail", "detail_text", "message", "note", "hint", "text", "desc", "summary")
_HG_VALUE_A = ("value", "metric_value", "pct", "actual", "actual_value", "observed")
_HG_NOTES_KEYS = ("notes", "caveats", "warnings", "messages")
_HG_STATUS_PASS = frozenset(
    {"pass", "passed", "ok", "good", "green", "healthy", "book_verified", "ready"}
)
_HG_STATUS_WARN = frozenset(
    {"warn", "warning", "attention", "caveat", "degraded", "book_only_rebate_caveat", "partial"}
)
_HG_STATUS_FAIL = frozenset(
    {"fail", "failed", "error", "bad", "blocked", "disabled", "cost_unreliable_disabled", "red"}
)
_HG_STATUS_SKIP = frozenset({"skipped", "skip", "na", "n/a", "not_applicable"})
# 五连体检指标：中文名、格式、阈值方向与阈值（见立项书 1.1 第 1 条）
_HG_METRICS: dict[str, tuple[str, str, float | None]] = {
    "cost_row_coverage_pct": ("成本行覆盖率", "pct", 90.0),
    "cost_amount_coverage_pct": ("成本金额覆盖率", "pct", 95.0),
    "zero_price_rebate_ratio_pct": ("零价赠品与返利折让占比", "pct", -15.0),
    "rep_assignment_rate_pct": ("外勤业务员有效归属率", "pct", 50.0),
    "non_terminal_excluded_count": ("已剥离的非终端大客", "num", None),
    "goods_return_count": ("真实商品退货单", "num", None),
    "rebate_discount_count": ("返利折让与调差单", "num", None),
    "area_county_bound_rate_pct": ("片区已绑定区县代码占比", "pct", 100.0),
}
# 真实引擎 `checks[*].metrics` 内的指标键：归一化指标 -> (体检项 code, 源键, 是否 0..1 小数比率)
_HG_NESTED_SOURCES: dict[str, tuple[str, str, bool]] = {
    "cost_row_coverage_pct": ("cost_coverage", "cost_line_coverage", True),
    "cost_amount_coverage_pct": ("cost_coverage", "amount_coverage", True),
    "zero_price_rebate_ratio_pct": ("cost_coverage", "special_line_ratio", True),
    "rep_assignment_rate_pct": ("rep_assignment", "valid_assignment_rate", True),
    "non_terminal_excluded_count": ("customer_peer_groups", "nonterminal_customer_count", False),
    "goods_return_count": ("return_kind_split", "goods_return_count", False),
    "rebate_discount_count": ("return_kind_split", "rebate_discount_count", False),
}
# 片区已绑定区县占比没有现成源键，由体检项的两个计数相除得到
_HG_AREA_BOUND_SOURCE: tuple[str, str, str] = (
    "area_context_config",
    "config_count",
    "missing_county_count",
)
# 体检项主展示值：体检项 code -> (metrics 内的键, 展示格式)；顶层 value 为空时才回退到这里
_HG_MAIN_VALUES: dict[str, tuple[str, str]] = {
    "cost_coverage": ("cost_line_coverage", "pct"),
    "rep_assignment": ("valid_assignment_rate", "pct"),
    "customer_peer_groups": ("nonterminal_customer_count", "num"),
    "return_kind_split": ("goods_return_count", "num"),
    "area_context_config": ("config_count", "num"),
}
_HG_VALUE_KINDS: frozenset[str] = frozenset({"pct", "num"})


def _check_status(value: Any) -> str:
    if isinstance(value, bool):
        return "pass" if value else "fail"
    if isinstance(value, (int, float, Decimal)):
        return "pass" if float(value) > 0 else "fail"
    normalized = _as_str(value).lower()
    if normalized in _HG_STATUS_PASS:
        return "pass"
    if normalized in _HG_STATUS_WARN:
        return "warn"
    if normalized in _HG_STATUS_FAIL:
        return "fail"
    if normalized in _HG_STATUS_SKIP:
        return "skipped"
    return "warn"


def _plain_metric(value: Any) -> Any:
    """把体检指标值整理成可 JSON 序列化的纯量（日期转 ISO 串，Decimal 转数值）。"""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, (bool, int, float, str)) or value is None:
        return value
    return _as_str(value)


def _metric_allowed(key: str, fragments: Sequence[str], *, include_financial: bool) -> bool:
    """体检指标键的岗位净化：命中岗位禁现片段一律不出；非财务岗位另剔除金额型键。"""
    lowered = key.lower()
    if any(frag in lowered for frag in fragments):
        return False
    if include_financial:
        return True
    return not (lowered.endswith(("_cents", "_amount")) or "price" in lowered)


def _sanitize_metrics(
    raw: Any, fragments: Sequence[str], *, include_financial: bool
) -> dict[str, Any]:
    """保留体检项的原始指标字典，但逐键做岗位净化后再出站。"""
    if not isinstance(raw, dict):
        return {}
    return {
        str(key): _plain_metric(value)
        for key, value in raw.items()
        if _metric_allowed(str(key), fragments, include_financial=include_financial)
    }


def _metric_display(value: Any, is_ratio: bool) -> float | int | None:
    """体检指标的主展示值：0..1 小数比率换算成百分数，其余保持原值。"""
    num = _as_num(value)
    if num is None:
        return None
    shown = round(num * 100, 1) if is_ratio and 0 <= num <= 1 else num
    return int(shown) if float(shown).is_integer() else shown


def _hg_field_allowed(field: str, *, include_financial: bool) -> bool:
    return include_financial or not field.startswith("cost")


def _area_bound_rate(metrics: dict[str, Any]) -> float | int | None:
    total = _as_int(metrics.get(_HG_AREA_BOUND_SOURCE[1]))
    missing = _as_int(metrics.get(_HG_AREA_BOUND_SOURCE[2]))
    if total is None or missing is None or total <= 0 or missing < 0:
        return None
    return safe_ratio_pct(total - missing, total)


def _nested_metric_value(
    field: str, nested: dict[str, dict[str, Any]], *, include_financial: bool
) -> float | int | None:
    if not _hg_field_allowed(field, include_financial=include_financial):
        return None
    if field == "area_county_bound_rate_pct":
        metrics = nested.get(_HG_AREA_BOUND_SOURCE[0])
        return _area_bound_rate(metrics) if metrics else None
    source = _HG_NESTED_SOURCES.get(field)
    if source is None:
        return None
    code, source_key, is_ratio = source
    metrics = nested.get(code)
    if not metrics or source_key not in metrics:
        return None
    return _metric_display(metrics.get(source_key), is_ratio)


def _check_facts(
    code: str,
    source: dict[str, Any],
    fragments: Sequence[str],
    *,
    include_financial: bool,
) -> list[dict[str, Any]]:
    """单项体检下的归一化指标（与顶层 metrics 列表同构），供前端展示真实百分比 / 条数。"""
    facts: list[dict[str, Any]] = []
    for field, (fact_code, source_key, is_ratio) in _HG_NESTED_SOURCES.items():
        if fact_code != code or not _hg_field_allowed(field, include_financial=include_financial):
            continue
        if not _metric_allowed(source_key, fragments, include_financial=include_financial):
            continue
        if source_key in source:
            value = _metric_display(source.get(source_key), is_ratio)
            if value is not None:
                label, kind, _threshold = _HG_METRICS[field]
                facts.append({"label": label, "kind": kind, "value": value})
    if code == _HG_AREA_BOUND_SOURCE[0]:
        rate = _area_bound_rate(source)
        if rate is not None:
            label, kind, _threshold = _HG_METRICS["area_county_bound_rate_pct"]
            facts.append({"label": label, "kind": kind, "value": rate})
    return facts


def _normalize_health_gate(
    raw: dict[str, Any], *, include_financial: bool, role: str = ""
) -> dict[str, Any]:
    fragments = _role_fragments(role) if role else ()
    tier_value = _as_str(_pick(raw, _HG_TIER_A))
    tier = tier_value if tier_value in COST_TRUST_TIERS else ""
    checks: list[dict[str, Any]] = []
    nested: dict[str, dict[str, Any]] = {}
    for key in _HG_CHECKS_KEYS:
        items = raw.get(key)
        candidate = (
            [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
        )
        if candidate:
            for item in candidate:
                code = _as_str(_pick(item, _HG_CODE_A))
                raw_metrics = item.get("metrics")
                source = raw_metrics if isinstance(raw_metrics, dict) else {}
                if code and code not in nested:
                    nested[code] = source
                value = _as_num(_pick(item, _HG_VALUE_A))
                main = _HG_MAIN_VALUES.get(code)
                if main is not None:
                    value_kind = main[1]
                    # 顶层没有展示值时，按体检项从 metrics 提取主展示值
                    if value is None:
                        value = _metric_display(source.get(main[0]), main[1] == "pct")
                else:
                    spec = _HG_METRICS.get(code)
                    value_kind = spec[1] if spec else "pct"
                checks.append(
                    {
                        "code": code,
                        "label": _as_str(_pick(item, _HG_LABEL_A)) or "体检项",
                        "status": _check_status(_pick(item, _HG_STATUS_A)),
                        "detail": _as_str(_pick(item, _HG_DETAIL_A)),
                        "value": value,
                        "value_kind": value_kind if value_kind in _HG_VALUE_KINDS else "num",
                        "metrics": _sanitize_metrics(
                            source, fragments, include_financial=include_financial
                        ),
                        "facts": _check_facts(
                            code, source, fragments, include_financial=include_financial
                        ),
                    }
                )
            break
    metrics: list[dict[str, Any]] = []
    for field, (label, kind, threshold) in _HG_METRICS.items():
        if not _hg_field_allowed(field, include_financial=include_financial):
            continue
        if field in raw and not isinstance(raw.get(field), (dict, list, bool)):
            value = _as_num(raw.get(field))
        else:
            value = _nested_metric_value(field, nested, include_financial=include_financial)
            if value is None:
                continue
        status = "pass"
        if threshold is not None and value is not None:
            met = value >= threshold if threshold > 0 else value <= -threshold
            status = "pass" if met else "warn"
        metrics.append(
            {"key": field, "label": label, "kind": kind, "value": value, "status": status}
        )
    if not checks:
        checks = [
            {
                "code": str(metric["key"]),
                "label": str(metric["label"]),
                "status": str(metric["status"]),
                "detail": "",
                "value": metric["value"],
                "value_kind": str(metric["kind"]),
                "metrics": {},
                "facts": [],
            }
            for metric in metrics
        ]
    notes: list[str] = []
    for key in _HG_NOTES_KEYS:
        items = raw.get(key)
        if isinstance(items, list):
            notes.extend(_as_str(item) for item in items if _as_str(item))
    return {"cost_trust_tier": tier, "checks": checks, "metrics": metrics, "notes": notes}


# ── 一线防消音监控 ─────────────────────────────────────────────────────────────

_AG_NAME_A = ("rep_name", "rep_display_name", "user_name", "display_name")
_AG_ID_A = ("rep_user_id", "rep_id", "user_id")
_AG_MUTED_A = (
    "muted_count",
    "mute_count",
    "muted_feedback_count",
    "silent_clicks",
    "suppress_count",
)
_AG_TOTAL_A = (
    "total_count",
    "feedback_count",
    "total_feedback",
    "total",
    "day_count",
    "total_feedback_count",
)
_AG_RATIO_A = (
    "muted_ratio_pct",
    "muted_pct",
    "mute_ratio_pct",
    "muted_ratio",
    "suppress_ratio",
    "muted_feedback_ratio",
)
_AG_DOWN_A = ("anti_gaming_downgraded", "downgraded", "is_downgraded")
_AG_VERIFIED_A = ("verified_28d_count", "implicit_verified_28d_count", "recent_paid_orders_28d")


def _is_anti_gaming_row(row: dict[str, Any]) -> bool:
    if any(key in row for key in _AG_DOWN_A):
        return True
    return any(key in row for key in _AG_ID_A) and any(key in row for key in _AG_MUTED_A)


def _normalize_anti_gaming(raw: Any) -> dict[str, Any]:
    found: list[dict[str, Any]] = []
    seen: set[int] = set()

    def _visit(row: dict[str, Any]) -> None:
        if id(row) not in seen and _is_anti_gaming_row(row):
            seen.add(id(row))
            found.append(row)

    _walk_dicts(raw, _visit)
    reps: list[dict[str, Any]] = []
    for row in found:
        muted = _as_int(_pick(row, _AG_MUTED_A)) or 0
        total = _as_int(_pick(row, _AG_TOTAL_A))
        ratio = _as_num(_pick(row, _AG_RATIO_A))
        if ratio is not None and ratio <= 1:
            ratio = round(ratio * 100, 2)
        if ratio is None and total:
            ratio = safe_ratio_pct(muted, total)
        downgraded = _as_bool(_pick(row, _AG_DOWN_A))
        if downgraded is None:
            downgraded = muted >= 3 and ratio is not None and ratio >= 60
        rep_id = _as_str(_pick(row, _AG_ID_A))
        reps.append(
            {
                **row,
                "_ui": {
                    "rep_user_id": rep_id,
                    "rep_name": _as_str(_pick(row, _AG_NAME_A)) or rep_id or "业务员",
                    "muted_count": muted,
                    "total_count": total,
                    "muted_ratio_pct": ratio,
                    "downgraded": bool(downgraded),
                    "verified_28d_count": _as_int(_pick(row, _AG_VERIFIED_A)),
                    "contradicted_stock_plenty_count": _as_int(
                        row.get("contradicted_stock_plenty_count")
                    ),
                    "other_product_clue_count": _as_int(row.get("other_product_clue_count")),
                    "unscoped_stock_plenty_count": _as_int(row.get("unscoped_stock_plenty_count")),
                    "unknown_pack_count": _as_int(row.get("unknown_pack_count")),
                },
            }
        )
    return {
        "reps": reps,
        "downgraded_count": sum(1 for rep in reps if rep["_ui"]["downgraded"]),
        "fallback_window_days": 28,
    }


# ── 一店三卡 ───────────────────────────────────────────────────────────────────

_CARD_KIND_LABELS: dict[str, str] = {
    "store_churn": "整店停购排查",
    "peer_gap": "同商圈补货缺口",
    "routine_replenish": "日常补货提醒",
}
_CARD_TITLE_A = ("title", "card_title", "headline")
_CARD_KIND_KEYS = ("card_kind", "kind")
_CARD_BASIS_A = ("basis_text", "basis", "plain_basis", "reason_text", "reason", "evidence_text")
_CARD_PITCH_A = ("opening_pitch", "pitch", "opening_line", "talk_track", "script")
_CARD_ACTION_A = ("recommended_action", "suggested_action", "action", "todo")
_CARD_PID_A = ("product_id",)
_CARD_VERIFIED_A = ("implicit_verified_28d", "verified_28d", "implicit_verified")
_CARD_CONTEXT_KEYS = ("customer_id", "store_id", "customer_name", "store_name")


def _is_visit_card(node: dict[str, Any]) -> bool:
    if _kind_of(node, _CARD_KIND_KEYS, frozenset(CARD_KINDS)) is not None:
        return True
    return bool(node.get("basis_text")) and bool(node.get("opening_pitch"))


def _harvest_visit_cards(payload: Any) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """采集卡片及其最近的门店上下文，按首次出现顺序，同一对象只采一次。"""
    found: list[tuple[dict[str, Any], dict[str, Any]]] = []
    seen: set[int] = set()

    def _walk(node: Any, ctx: dict[str, Any]) -> None:
        if isinstance(node, dict):
            if id(node) not in seen and _is_visit_card(node):
                seen.add(id(node))
                found.append((node, ctx))
                return
            child_ctx = {
                **ctx,
                **{key: node[key] for key in _CARD_CONTEXT_KEYS if node.get(key) is not None},
            }
            for value in node.values():
                _walk(value, child_ctx)
        elif isinstance(node, list):
            for item in node:
                _walk(item, ctx)

    _walk(payload, {})
    return found


def _product_id_of(item: Any) -> int | None:
    pid = _as_int(_pick(item, _CARD_PID_A)) if isinstance(item, dict) else _as_int(item)
    return pid if pid is not None and pid > 0 else None


def _card_product_ids(card: dict[str, Any]) -> list[int]:
    """卡片涉及的商品 ID，卡片文案点名的首个商品排在最前。"""
    ids: list[int] = []
    single = _product_id_of(card.get("product_id"))
    if single is not None:
        ids.append(single)
    raw_list = card.get("product_ids")
    if isinstance(raw_list, (list, tuple)):
        for item in raw_list:
            pid = _product_id_of(item)
            if pid is not None and pid not in ids:
                ids.append(pid)
    return ids


def _normalize_card(card: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    merged = {**ctx, **card}
    kind = _kind_of(card, _CARD_KIND_KEYS, frozenset(CARD_KINDS)) or "routine_replenish"
    # 引擎只给 `product_ids` 列表时取首个有效商品，供反馈落库与禁推校验使用
    product_id = _as_int(_pick(card, _CARD_PID_A))
    if product_id is None:
        product_ids = _card_product_ids(card)
        product_id = product_ids[0] if product_ids else None
    ui = {
        "title": _as_str(_pick(card, _CARD_TITLE_A)) or _CARD_KIND_LABELS[kind],
        "card_kind": kind,
        "kind_label": _CARD_KIND_LABELS[kind],
        "basis_text": _as_str(_pick(card, _CARD_BASIS_A)),
        "opening_pitch": _as_str(_pick(card, _CARD_PITCH_A)),
        "recommended_action": _as_str(_pick(card, _CARD_ACTION_A)),
        "customer_id": _as_int(_pick(merged, _TRIAGE_ID_A)),
        "customer_name": _as_str(_pick(merged, _TRIAGE_NAME_A)),
        "product_id": product_id,
        "implicit_verified_28d": _as_bool(_pick(card, _CARD_VERIFIED_A)),
    }
    return {**card, "_ui": ui}


def _card_passes_locks(
    normalized: dict[str, Any],
    *,
    excluded_product_ids: frozenset[int],
    blocked_customer_ids: frozenset[int],
) -> bool:
    """出口层硬锁：禁推商品的卡片一律剔除；逾期欠款门店只剔除同商圈强推缺口卡。"""
    ui = normalized["_ui"]
    if ui["product_id"] in excluded_product_ids:
        return False
    return not (ui["card_kind"] == "peer_gap" and ui["customer_id"] in blocked_customer_ids)


def normalize_visit_cards_payload(
    raw: Any,
    *,
    as_of_date: str,
    customer_id: int | None,
    rep_filter: str | None,
    viewer_role: str,
    excluded_product_ids: frozenset[int] = frozenset(),
    blocked_customer_ids: frozenset[int] = frozenset(),
    can_submit_feedback: bool = True,
) -> dict[str, Any]:
    """把引擎三卡结果归一为「门店 → 卡片」结构，单店首屏最多 3 张。

    `excluded_product_ids` / `blocked_customer_ids` 为禁推锁集：命中即整卡剔除（文案点名的
    就是该商品，改指其他商品会名实不符），列表里其余命中的候选 ID 同步剔除。
    """
    stores: dict[str, dict[str, Any]] = {}
    card_count = 0
    for card, ctx in _harvest_visit_cards(raw):
        normalized = _normalize_card(card, ctx)
        if not _card_passes_locks(
            normalized,
            excluded_product_ids=excluded_product_ids,
            blocked_customer_ids=blocked_customer_ids,
        ):
            continue
        raw_list = card.get("product_ids")
        if excluded_product_ids and isinstance(raw_list, list):
            normalized["product_ids"] = [
                item for item in raw_list if _product_id_of(item) not in excluded_product_ids
            ]
        merged = {**ctx, **card}
        cid = _as_int(_pick(merged, _TRIAGE_ID_A))
        cname = _as_str(_pick(merged, _TRIAGE_NAME_A))
        key = str(cid) if cid is not None else (cname or f"store-{len(stores)}")
        store = stores.setdefault(
            key, {"customer_id": cid, "customer_name": cname or "未命名门店", "cards": []}
        )
        cards = store["cards"]
        if isinstance(cards, list) and len(cards) < 3:
            cards.append(normalized)
            card_count += 1
    # 锁集剔除后已无卡的门店不再占位，避免手机端出现空店
    kept_stores = [store for store in stores.values() if store["cards"]]
    if viewer_role == "sales":
        mode = "sales_self"
    elif customer_id is not None:
        mode = "store_preview"
    elif rep_filter:
        mode = "rep_preview"
    else:
        mode = "staff_all"
    return {
        "availability": {"status": "ready", "missing_tables": [], "unlock_hint": ""},
        "as_of_date": as_of_date,
        "scope": {"mode": mode, "customer_id": customer_id, "rep_filter": rep_filter},
        "stores": kept_stores,
        "store_count": len(kept_stores),
        "card_count": card_count,
        "feedback_codes": list(FEEDBACK_CODES),
        "can_submit_feedback": can_submit_feedback,
    }


def empty_visit_cards_payload(
    *, status: str, unlock_hint: str, can_submit_feedback: bool = True
) -> dict[str, Any]:
    return {
        "availability": {"status": status, "missing_tables": [], "unlock_hint": unlock_hint},
        "as_of_date": shanghai_today().isoformat(),
        "scope": {"mode": "sales_self", "customer_id": None, "rep_filter": None},
        "stores": [],
        "store_count": 0,
        "card_count": 0,
        "feedback_codes": list(FEEDBACK_CODES),
        "can_submit_feedback": can_submit_feedback,
    }


# ── 禁推锁集：负毛利 / 缺成本 / 毒性退货商品与逾期欠款门店 ─────────────────────

# 路由内置只读兜底（窗口 B 的 compute_recommendation_exclusions 未就位时使用）：
# 口径与引擎 `_is_recommendable` / `_overdue_customers` 对齐，只输出整数 ID，不带任何金额。
_FALLBACK_EXCLUDED_PRODUCTS_SQL = text(
    f"""
    WITH sales AS (
        SELECT l.product_id,
               COUNT(*) AS line_cnt,
               COUNT(*) FILTER (
                   WHERE NULLIF(l.cost_amount_cents, 0) > 0
                      OR (NULLIF(l.cost_amount_cents, 0) IS NULL
                          AND l.base_qty > 0 AND NULLIF(l.unit_cost_cents, 0) > 0)
               ) AS costed_line_cnt,
               SUM((CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                   * l.trade_qty * l.trade_unit_price_cents) AS sales_cents,
               SUM((CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                   * l.trade_qty) AS trade_qty,
               SUM((CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                   * COALESCE(NULLIF(l.cost_amount_cents, 0),
                              l.base_qty * NULLIF(l.unit_cost_cents, 0))) AS cost_cents
        FROM std_sales_orders o
        JOIN {COSTED_SALES_LINES_SQL} l ON l.order_id=o.order_id AND l.tenant_id=o.tenant_id
        JOIN std_customers c ON c.customer_id=o.billing_customer_id AND c.tenant_id=o.tenant_id
        WHERE o.tenant_id=:t AND o.order_status = 'confirmed'
          AND o.business_date BETWEEN :ps AND :pe
          AND c.customer_role = 'terminal' AND NOT l.is_free_gift
        GROUP BY l.product_id
    ), ret AS ({terminal_goods_returns_sql()})
    SELECT s.product_id FROM sales s LEFT JOIN ret r ON r.product_id=s.product_id
    WHERE s.costed_line_cnt < s.line_cnt OR r.missing_return_cost_rows > 0
       OR ROUND(s.sales_cents - COALESCE(r.return_cents,0)
                - s.cost_cents + COALESCE(r.return_cost_cents,0)) <= 0
       OR s.trade_qty <= 0 OR r.return_trade_qty * 100 > s.trade_qty * :toxic
    UNION
    SELECT r.product_id FROM ret r
    WHERE NOT EXISTS (SELECT 1 FROM sales s WHERE s.product_id=r.product_id)
        AND (r.missing_return_cost_rows > 0 OR r.return_trade_qty > 0)
    """
)
_FALLBACK_BLOCKED_CUSTOMERS_SQL = OVERDUE_CUSTOMERS_SQL


def _lock_ids(values: Iterable[Any]) -> frozenset[int]:
    """只保留正整数 ID，任何非法值静默丢弃（锁集里绝不出现金额或文本）。"""
    ids = (_as_int(value) for value in values)
    return frozenset(pid for pid in ids if pid is not None and pid > 0)


def _fallback_recommendation_exclusions(
    session: Session, tenant_id: str, *, period_start: date, period_end: date, as_of_date: date
) -> tuple[frozenset[int], frozenset[int]]:
    """路由内置兜底锁集：近窗内净毛利不为正、缺成本行或真实退货超阈值的商品，与逾期欠款门店。"""
    product_rows = (
        session.execute(
            _FALLBACK_EXCLUDED_PRODUCTS_SQL,
            {
                "t": tenant_id,
                "ps": period_start,
                "pe": period_end,
                "toxic": _LOCK_TOXIC_RETURN_RATE_PCT,
            },
        )
        .mappings()
        .all()
    )
    customer_rows = (
        session.execute(_FALLBACK_BLOCKED_CUSTOMERS_SQL, {"t": tenant_id, "as_of": as_of_date})
        .mappings()
        .all()
    )
    return (
        _lock_ids(row.get("product_id") for row in product_rows),
        _lock_ids(row.get("customer_id") for row in customer_rows),
    )


def _call_exclusions(
    fn_excl: EngineFn | None,
    session: Session,
    tenant_id: str,
    *,
    period_start: date,
    period_end: date,
    as_of_date: date,
) -> tuple[frozenset[int], frozenset[int]]:
    if fn_excl is None:
        return _fallback_recommendation_exclusions(
            session, tenant_id, period_start=period_start, period_end=period_end,
            as_of_date=as_of_date,
        )
    raw = fn_excl(
        session,
        tenant_id,
        period_start=period_start,
        period_end=period_end,
        as_of_date=as_of_date,
    )
    if not isinstance(raw, tuple) or len(raw) != 2:
        raise RuntimeError("compute_recommendation_exclusions 返回结构非法")
    return _lock_ids(raw[0]), _lock_ids(raw[1])


@contextmanager
def _lock_session(session: Session, viewer: ViewerContext) -> Iterator[Session]:
    """取锁集用的会话：成本可见岗位复用当前会话，其余岗位走内部只读 boss 守卫会话。"""
    if viewer.role in COST_VISIBLE_ROLES:
        yield session
        return
    with http_readonly_rls_session(
        viewer.tenant_id, _GUARD_USER_ID, "boss", engine=app_engine()
    ) as guard_session:
        yield guard_session


def resolve_recommendation_locks(
    session: Session,
    viewer: ViewerContext,
    *,
    period_start: date,
    period_end: date,
    as_of_date: date,
) -> tuple[frozenset[int], frozenset[int]]:
    """禁推锁集 `(excluded_product_ids, blocked_customer_ids)`：优先窗口 B 引擎，未就位走内置兜底。

    只带出两个纯整数 ID 集合；守卫会话与任何金额都留在函数内。锁集算不出来时 fail-closed，
    由调用方返回安全提示，绝不在没有锁的情况下放行跟进卡。

    锁集取「入参窗口（近 90 天候选窗）∪ 近 30 天短窗」的并集：近 30 天由盈转亏的商品在
    老板端默认 30d 视图已标亏损隔离，手机三卡同样整卡剔除，锁集只增不减。
    """
    fn_excl = resolve_distill_engine("compute_recommendation_exclusions")
    excluded_pids: set[int] = set()
    blocked_cids: set[int] = set()
    try:
        with (
            _lock_session(session, viewer) as lock_session,
            _engine_savepoint(lock_session),
        ):
            for win_start in (period_start, period_end - timedelta(days=_LOCK_SHORT_WINDOW_DAYS)):
                excluded, blocked = _call_exclusions(
                    fn_excl,
                    lock_session,
                    viewer.tenant_id,
                    period_start=win_start,
                    period_end=period_end,
                    as_of_date=as_of_date,
                )
                excluded_pids |= excluded
                blocked_cids |= blocked
    except SQLAlchemyError as exc:
        raise _db_error_http(exc) from None
    except _ENGINE_ERRORS as exc:
        # fail-closed：锁集算不出来就不放行跟进卡，只给安全中文提示
        logger.warning("禁推锁集核算失败: %s", type(exc).__name__)
        raise HTTPException(503, _LOCKSET_UNAVAILABLE) from None
    return frozenset(excluded_pids), frozenset(blocked_cids)


# ── 写权限标记（透传给双端界面禁用写按钮）──────────────────────────────────────


def can_write_context_config(viewer: ViewerContext) -> bool:
    """片区排噪配置可写：仅 boss / admin / ops，且非演示、非只读访问令牌。"""
    return (
        viewer.role in _CONTEXT_WRITE_ROLES and not viewer.is_demo and not viewer.read_only_token
    )


def can_submit_visit_feedback(viewer: ViewerContext) -> bool:
    """进店反馈可提交：全岗位，但演示模式与只读访问令牌一律不可提交。"""
    return not viewer.is_demo and not viewer.read_only_token


# ── 片区节庆与雨季排噪配置 ─────────────────────────────────────────────────────

_CONTEXT_SELECT_SQL = text(
    "SELECT config_id, area_key, zone_type, county_adcode, festival_pack_code,"
    "       enabled_festivals, rain_grace_enabled, weather_temp_weight_locked, updated_at"
    " FROM distill_area_context_configs"
    " WHERE tenant_id = :t"
    " ORDER BY area_key"
    " LIMIT :lim"
)
# 一期气温加权恒为锁定：插入与更新都强制写 TRUE，绝不接受前端传入
_CONTEXT_UPSERT_SQL = text(
    "INSERT INTO distill_area_context_configs"
    " (tenant_id, area_key, zone_type, county_adcode, festival_pack_code, enabled_festivals,"
    "  rain_grace_enabled, weather_temp_weight_locked, updated_by)"
    " VALUES (:t, :area_key, :zone_type, :county_adcode, :festival_pack_code,"
    "         CAST(:enabled_festivals AS jsonb), :rain_grace_enabled, TRUE, :updated_by)"
    " ON CONFLICT (tenant_id, area_key) DO UPDATE SET"
    "  zone_type = EXCLUDED.zone_type,"
    "  county_adcode = EXCLUDED.county_adcode,"
    "  festival_pack_code = EXCLUDED.festival_pack_code,"
    "  enabled_festivals = EXCLUDED.enabled_festivals,"
    "  rain_grace_enabled = EXCLUDED.rain_grace_enabled,"
    "  weather_temp_weight_locked = TRUE,"
    "  updated_by = EXCLUDED.updated_by,"
    "  updated_at = NOW()"
    " RETURNING config_id, area_key, zone_type, county_adcode, festival_pack_code,"
    "           enabled_festivals, rain_grace_enabled, weather_temp_weight_locked, updated_at"
)
_SALES_OWNERSHIP_SQL = text(
    "SELECT 1 FROM std_assignments a"
    " WHERE a.tenant_id = :t AND a.customer_id = :cid"
    "   AND a.rep_user_id = current_setting('app.user_id', true)"
    "   AND a.assignment_source IN ('erp_master', 'admin_grant')"
    "   AND a.valid_from <= :as_of AND (a.valid_to IS NULL OR a.valid_to >= :as_of)"
    " LIMIT 1"
)
# 反馈落库前的同租户存在性校验：与 RLS WITH CHECK 双保险，跨租户 ID 一律拦在路由层
_CUSTOMER_EXISTS_SQL = text(
    "SELECT 1 FROM std_customers WHERE tenant_id = :t AND customer_id = :cid LIMIT 1"
)
_PRODUCT_EXISTS_SQL = text(
    "SELECT 1 FROM std_products WHERE tenant_id = :t AND product_id = :pid LIMIT 1"
)

# ── 区域气候节庆包目录（单一真源是引擎离线节庆包；引擎未就绪时用内置镜像兜底）──

_FESTIVAL_PACK_ORDER: tuple[str, ...] = (
    "east_central_monsoon",
    "south_coastal_typhoon",
    "north_severe_winter",
    "plateau_dry_wet_tourism",
)
# 与 configs_v2/context_packs/national_festivals_2025_2027.yaml 的 regional_contexts 逐项对齐
_BUILTIN_FESTIVAL_PACKS: tuple[dict[str, Any], ...] = (
    {
        "code": "east_central_monsoon",
        "name": "东中部季风区",
        "description": "梅雨与盛夏集中降雨，节庆以春节、端午、中秋为主",
        "optional_festivals": (
            {
                "key": "university_winter_vacation",
                "name": "高校寒假窗口",
                "months": [1, 2],
                "grace_days": 2,
            },
            {
                "key": "university_summer_vacation",
                "name": "高校暑假窗口",
                "months": [7, 8],
                "grace_days": 2,
            },
            {"key": "market_day", "name": "赶集日", "months": [], "grace_days": 0},
        ),
    },
    {
        "code": "south_coastal_typhoon",
        "name": "南部沿海台风区",
        "description": "夏秋台风季降雨集中，节庆以春节、端午、中秋为主",
        "optional_festivals": (
            {"key": "typhoon_season", "name": "台风季窗口", "months": [7, 8, 9], "grace_days": 3},
            {"key": "market_day", "name": "赶集日", "months": [], "grace_days": 0},
        ),
    },
    {
        "code": "north_severe_winter",
        "name": "北部严寒越冬区",
        "description": "冬季严寒与降雪影响配送，节庆以春节、元旦为主",
        "optional_festivals": (
            {"key": "severe_winter", "name": "严寒越冬窗口", "months": [12, 1], "grace_days": 3},
            {
                "key": "university_winter_vacation",
                "name": "高校寒假窗口",
                "months": [1, 2],
                "grace_days": 2,
            },
        ),
    },
    {
        "code": "plateau_dry_wet_tourism",
        "name": "高原干湿季文旅区",
        "description": "干湿季分明，旺季客流与节庆节点叠加",
        "optional_festivals": (
            {"key": "march_street_fair", "name": "三月街", "months": [4], "grace_days": 2},
            {"key": "torch_festival", "name": "火把节", "months": [7, 8], "grace_days": 2},
            {"key": "market_day", "name": "赶集日", "months": [], "grace_days": 0},
        ),
    },
)


def _festival_option(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    key = _as_str(raw.get("key"))
    if not key:
        return None
    raw_months = raw.get("months")
    months = (
        [month for month in (_as_int(item) for item in raw_months) if month is not None]
        if isinstance(raw_months, list)
        else []
    )
    return {
        "key": key,
        "name": _as_str(raw.get("name")) or key,
        "months": months,
        "grace_days": _as_int(raw.get("grace_days")) or 0,
    }


def _normalize_festival_packs(raw: Any) -> list[dict[str, Any]]:
    contexts = raw.get("regional_contexts") if isinstance(raw, dict) else None
    packs: list[dict[str, Any]] = []
    for code, spec in contexts.items() if isinstance(contexts, dict) else []:
        if not isinstance(spec, dict):
            continue
        raw_options = spec.get("optional_festivals")
        options: list[dict[str, Any]] = []
        for raw_option in raw_options if isinstance(raw_options, list) else []:
            option = _festival_option(raw_option)
            if option is not None:
                options.append(option)
        packs.append(
            {
                "code": _as_str(spec.get("code")) or str(code),
                "name": _as_str(spec.get("name")) or str(code),
                "description": _as_str(spec.get("description")),
                "optional_festivals": options,
            }
        )
    order = {code: index for index, code in enumerate(_FESTIVAL_PACK_ORDER)}
    packs.sort(key=lambda pack: (order.get(str(pack["code"]), len(order)), str(pack["code"])))
    return packs


def festival_pack_catalog() -> dict[str, Any]:
    """区域气候节庆包目录：引擎离线包可读时以它为准，否则返回内置镜像。"""
    fn_packs = resolve_distill_engine("load_national_festival_packs")
    packs: list[dict[str, Any]] = []
    source = "builtin"
    if fn_packs is not None:
        try:
            packs = _normalize_festival_packs(fn_packs())
        except (OSError, LookupError, RuntimeError, TypeError, ValueError) as exc:
            logger.warning("读取离线节庆包失败，改用内置镜像: %s", type(exc).__name__)
        else:
            source = "engine" if packs else "builtin"
    if not packs:
        packs = deepcopy(list(_BUILTIN_FESTIVAL_PACKS))
    return {"packs": packs, "source": source}


def _context_row_out(row: dict[str, Any]) -> dict[str, Any]:
    festivals = row.get("enabled_festivals")
    updated_at = row.get("updated_at")
    return {
        "config_id": row.get("config_id"),
        "area_key": _as_str(row.get("area_key")),
        "zone_type": _as_str(row.get("zone_type")) or "community",
        "county_adcode": _as_str(row.get("county_adcode")) or None,
        "festival_pack_code": _as_str(row.get("festival_pack_code")) or _DEFAULT_FESTIVAL_PACK,
        "enabled_festivals": (
            [str(item) for item in festivals] if isinstance(festivals, list) else []
        ),
        "rain_grace_enabled": _as_bool(row.get("rain_grace_enabled")) is not False,
        "weather_temp_weight_locked": True,
        "updated_at": (
            updated_at.isoformat()
            if isinstance(updated_at, (date, datetime))
            else _as_str(updated_at)
        ),
    }


def load_area_context_configs(session: Session, tenant_id: str) -> list[dict[str, Any]]:
    rows = (
        session.execute(_CONTEXT_SELECT_SQL, {"t": tenant_id, "lim": _MAX_CONFIG_ROWS}).mappings()
    )
    return [_context_row_out(dict(row)) for row in rows.all()]


class VisitCardFeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    customer_id: int = Field(gt=0)
    product_id: int | None = Field(default=None, gt=0)
    card_kind: str = Field(min_length=1, max_length=32)
    feedback_code: str = Field(min_length=1, max_length=32)
    note: str = Field(default="", max_length=200)


class DistillContextConfigRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    area_key: str = Field(min_length=1, max_length=128, pattern=r"^[\w\-·（）()]{1,128}$")
    zone_type: str = Field(default="community", pattern=r"^[a-z][a-z0-9_]{0,31}$")
    county_adcode: str | None = Field(default=None, pattern=r"^[0-9]{6}$")
    festival_pack_code: str = Field(
        default=_DEFAULT_FESTIVAL_PACK, pattern=r"^[a-z0-9_]{1,48}$"
    )
    enabled_festivals: list[str] = Field(default_factory=list, max_length=50)
    rain_grace_enabled: bool = True


# ── 组装：商圈洞察主载荷 ───────────────────────────────────────────────────────


def _empty_kpi(include_financial: bool) -> dict[str, Any]:
    return {
        "peer_gap_store_count": 0,
        "true_churn_store_count": 0,
        "muted_noise_store_count": 0,
        "store_total": 0,
        "downgraded_rep_count": 0,
        "peer_gap_value_cents": None,
        "peer_gap_qty": None,
        "include_financial": include_financial,
    }


def build_distill_insights(
    session: Session,
    viewer: ViewerContext,
    *,
    period_start: date,
    period_end: date,
    as_of_date: date,
    live_feedback: bool = False,
) -> dict[str, Any]:
    """在调用方给定的 RLS 会话内组装商圈洞察载荷（引擎缺失或失败时逐项降级，绝不填 0 冒充）。"""
    include_financial = viewer.role in COST_VISIBLE_ROLES
    base: dict[str, Any] = {
        "tab": DISTILL_TAB_ID,
        "period": {
            "period_start": period_start.isoformat(),
            "period_end": period_end.isoformat(),
            "as_of_date": as_of_date.isoformat(),
        },
        "role": viewer.role,
        "include_financial": include_financial,
        "can_write_config": can_write_context_config(viewer),
        "festival_pack_catalog": festival_pack_catalog(),
    }
    engine_state = {
        "insights": "pending",
        "health_gate": "pending",
        "anti_gaming": "pending",
        "context_config": "pending",
    }
    l1_ok, missing_tables = _l1_ready(session, viewer)
    if not l1_ok:
        return {
            **base,
            "availability": {
                "status": "locked",
                "missing_tables": missing_tables,
                "unlock_hint": _UNLOCK_HINT,
            },
            "metric_basis": "margin" if include_financial else "carton",
            "engine": dict.fromkeys(engine_state, "skipped"),
            "kpi": _empty_kpi(include_financial),
            "quadrant": {
                "points": [],
                "summary": dict.fromkeys(QUADRANT_KINDS, 0),
                "x_median": None,
                "y_median": None,
                "axis_labels": {"x": "同群铺市广度", "y": "账面净毛利率"},
            },
            "triage": {"rows": [], "summary": dict.fromkeys(TRIAGE_KINDS, 0)},
            "health_gate": None,
            "anti_gaming": None,
            "area_context_configs": [],
            "insights_meta": {},
            "notice": "",
        }

    notices: list[str] = []
    # 路由与驾驶舱契约为左闭右开 [period_start, period_end)，底层洞察与体检为闭区间，
    # 跨层边界减 1 天对齐，杜绝止日越界多算一天（ZK-EDGE）。
    engine_period_end = (
        period_end - timedelta(days=1) if period_end > period_start else period_end
    )
    raw_insights: dict[str, Any] = {}
    fn_insights = resolve_distill_engine("compute_distill_insights")
    if fn_insights is None:
        notices.append(_ENGINE_PENDING_NOTICE)
    else:
        try:
            with _engine_savepoint(session):
                raw = fn_insights(
                    session,
                    viewer,
                    period_start=period_start,
                    period_end=engine_period_end,
                    as_of_date=as_of_date,
                )
        except _ENGINE_ERRORS as exc:
            logger.warning("商圈洞察引擎 compute_distill_insights 失败: %s", type(exc).__name__)
            engine_state["insights"] = "error"
            notices.append(_engine_error_hint(exc))
        else:
            raw_insights = raw if isinstance(raw, dict) else {}
            engine_state["insights"] = "ready"

    quadrant = _normalize_quadrant(raw_insights, include_financial=include_financial)
    triage = _normalize_triage(raw_insights, include_financial=include_financial)

    health_raw: dict[str, Any] | None = None
    fn_gate = resolve_distill_engine("run_distill_health_gate")
    if fn_gate is None:
        notices.append(_ENGINE_PENDING_NOTICE)
    else:
        try:
            with _engine_savepoint(session):
                gate = fn_gate(
                    session,
                    viewer.tenant_id,
                    period_start=period_start,
                    period_end=engine_period_end,
                    include_financial=include_financial,
                )
        except _ENGINE_ERRORS as exc:
            logger.warning("商圈洞察引擎 run_distill_health_gate 失败: %s", type(exc).__name__)
            engine_state["health_gate"] = "error"
            notices.append("五连数据体检暂时不可用：" + _engine_error_hint(exc))
        else:
            health_raw = _to_plain_dict(gate, include_financial)
            engine_state["health_gate"] = "ready"
    health_gate = (
        _normalize_health_gate(health_raw, include_financial=include_financial, role=viewer.role)
        if health_raw is not None
        else None
    )

    anti_gaming: dict[str, Any] | None = None
    fn_ag = resolve_distill_engine("compute_rep_anti_gaming_summary")
    if fn_ag is None:
        notices.append(_ENGINE_PENDING_NOTICE)
    else:
        try:
            with _engine_savepoint(session):
                # 只有默认滚动看板取当日反馈。显式回看必须与请求截点一致。
                feedback_day = shanghai_today() if live_feedback else as_of_date
                summaries = fn_ag(
                    session,
                    viewer.tenant_id,
                    as_of_date=feedback_day,
                )
        except _ENGINE_ERRORS as exc:
            logger.warning(
                "商圈洞察引擎 compute_rep_anti_gaming_summary 失败: %s", type(exc).__name__
            )
            engine_state["anti_gaming"] = "error"
            notices.append("一线防消音监控暂时不可用：" + _engine_error_hint(exc))
        else:
            items = summaries if isinstance(summaries, list) else []
            anti_gaming = _normalize_anti_gaming(
                [_to_plain_dict(item, False) for item in items]
            )
            anti_gaming["as_of_date"] = feedback_day.isoformat()
            engine_state["anti_gaming"] = "ready"

    configs: list[dict[str, Any]] = []
    try:
        with _engine_savepoint(session):
            configs = load_area_context_configs(session, viewer.tenant_id)
    except SQLAlchemyError as exc:
        logger.warning("读取片区排噪配置失败: %s", type(exc).__name__)
        engine_state["context_config"] = "error"
    else:
        engine_state["context_config"] = "ready"

    gap_values = [
        int(row["_ui"]["gap_gp_cents"])
        for row in triage["rows"]
        if row["_ui"].get("gap_gp_cents") is not None
    ]
    gap_qtys = [
        float(row["_ui"]["gap_qty"]) for row in triage["rows"] if row["_ui"]["gap_qty"] is not None
    ]
    kpi = {
        "peer_gap_store_count": triage["summary"]["peer_gap"],
        "true_churn_store_count": triage["summary"]["true_churn"],
        "muted_noise_store_count": triage["summary"]["muted_noise"],
        "store_total": len(triage["rows"]),
        "downgraded_rep_count": anti_gaming["downgraded_count"] if anti_gaming else 0,
        "peer_gap_value_cents": sum(gap_values) if gap_values else None,
        "peer_gap_qty": round(sum(gap_qtys), 2) if gap_qtys else None,
        "include_financial": include_financial,
    }
    tier = str(health_gate["cost_trust_tier"]) if health_gate else ""
    if not include_financial:
        metric_basis = "carton"
    elif tier == "cost_unreliable_disabled":
        metric_basis = "cost_disabled"
    else:
        metric_basis = "margin"

    states = set(engine_state.values())
    if engine_state["insights"] == "pending" and "error" not in states:
        status = "engine_pending"
    elif "error" not in states and "pending" not in states and tier != "cost_unreliable_disabled":
        status = "ready"
    else:
        status = "partial"
    deduped_notices = list(dict.fromkeys(notices))

    return {
        **base,
        "availability": {
            "status": status,
            "missing_tables": [],
            "unlock_hint": deduped_notices[0] if deduped_notices else "",
        },
        "metric_basis": metric_basis,
        "engine": engine_state,
        "kpi": kpi,
        "quadrant": quadrant,
        "triage": triage,
        "health_gate": health_gate,
        "anti_gaming": anti_gaming,
        "area_context_configs": configs,
        "insights_meta": {
            key: value
            for key, value in raw_insights.items()
            if not isinstance(value, (dict, list))
        },
        "notice": " ".join(deduped_notices),
    }


def probe_distill_tab_status(session: Session, viewer: ViewerContext) -> Literal["ready", "locked"]:
    """bootstrap 页签状态：销售三表齐备即可开通（引擎是否就绪在页内如实提示）。"""
    l1_ok, _missing = _l1_ready(session, viewer)
    return "ready" if l1_ok else "locked"


# ── 路由注册 ───────────────────────────────────────────────────────────────────


def _distill_filters(
    period_start: date | None = None,
    period_end: date | None = None,
    preset: Literal["7d", "30d"] | None = None,
    as_of_date: date | None = None,
) -> dict[str, str | None]:
    return {
        "period_start": period_start.isoformat() if period_start else None,
        "period_end": period_end.isoformat() if period_end else None,
        "preset": preset,
        "as_of_date": as_of_date.isoformat() if as_of_date else None,
        "dim_key": None,
        "dim_node": None,
        "dimension_as_of": "event_date",
        "warehouse": None,
        "sku": None,
        "category": None,
    }


DistillFilterDep = Annotated[dict[str, str | None], Depends(_distill_filters)]


def _validate_feedback(body: VisitCardFeedbackRequest) -> tuple[str, str]:
    if body.feedback_code not in FEEDBACK_CODES:
        raise HTTPException(422, "反馈选项不合法，请从五档核验选项中选择")
    if body.card_kind not in CARD_KINDS:
        raise HTTPException(422, "卡片类型不合法")
    note = body.note.strip()
    if any(ord(ch) < 32 for ch in note):
        raise HTTPException(422, "备注不能包含控制字符")
    return body.feedback_code, note


def _validate_festival_codes(codes: list[str]) -> list[str]:
    cleaned: list[str] = []
    for raw in codes:
        code = raw.strip()
        if not code or len(code) > 48 or not all(ch.isalnum() or ch in "_-" for ch in code):
            raise HTTPException(422, "节庆代码只能由中英文、数字、下划线与短横线组成")
        if code not in cleaned:
            cleaned.append(code)
    return cleaned


def _sales_owns_customer(
    session: Session, *, tenant_id: str, customer_id: int, as_of: date
) -> bool:
    row = session.execute(
        _SALES_OWNERSHIP_SQL, {"t": tenant_id, "cid": customer_id, "as_of": as_of}
    ).first()
    return row is not None


def _assert_feedback_targets_exist(
    session: Session, viewer: ViewerContext, customer_id: int, product_id: int | None
) -> None:
    """反馈落库前在路由层拦截越权与跨租户 ID（与 RLS WITH CHECK 双保险）。

    业务员对「同租户非管辖门店」与「跨租户门店」统一回 403，不给出可探测门店是否存在的差别；
    其余岗位门店不存在回 404；任何岗位的商品不存在一律回 404。
    """
    if viewer.role == "sales":
        if not _sales_owns_customer(
            session, tenant_id=viewer.tenant_id, customer_id=customer_id, as_of=shanghai_today()
        ):
            raise HTTPException(403, "该门店不在你的管辖范围内")
    elif (
        session.execute(
            _CUSTOMER_EXISTS_SQL, {"t": viewer.tenant_id, "cid": customer_id}
        ).first()
        is None
    ):
        raise HTTPException(404, "未找到该门店")
    if (
        product_id is not None
        and session.execute(
            _PRODUCT_EXISTS_SQL, {"t": viewer.tenant_id, "pid": product_id}
        ).first()
        is None
    ):
        raise HTTPException(404, "未找到该商品")


def _passes_locks_to_engine(fn: Callable[..., Any]) -> bool:
    """锁集是否直接传给引擎：引擎声明了锁集入参，且不是「只替换了三卡函数」的测试替身场景。"""
    if not _accepts_engine_kwargs(fn, ("excluded_product_ids", "blocked_customer_ids")):
        return False
    return (
        "query_store_visit_three_cards" not in _injected_engine
        or resolve_distill_engine("compute_recommendation_exclusions") is not None
    )


def register_distill_routes(
    router: APIRouter,
    *,
    local_identity: tuple[str, str, str] | None,
    resolve_filters_fn: Callable[[Session, Any, dict[str, str | None]], CockpitFilters],
) -> None:
    """将商圈洞察 4 条 REST 路由挂载到驾驶舱路由器。"""

    @router.get("/api/workbench/distill-insights", response_model=TabEnvelope)
    def api_distill_insights(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        f: DistillFilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm"] | None = None,
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, TAB_ROLES[DISTILL_TAB_ID], label=DISTILL_TAB_TITLE)
        response.headers["Cache-Control"] = "no-store"
        eff_role = demo_role_focus if (viewer.is_demo and demo_role_focus) else viewer.role
        if eff_role == "sales":
            raise HTTPException(403, "业务员角色禁止访问商圈与卖进")
        eff_viewer = replace(viewer, role=eff_role)

        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            filters = resolve_filters_fn(session, viewer, f)
            period_start = date.fromisoformat(filters.period_start)
            period_end = date.fromisoformat(filters.period_end)
            as_of = date.fromisoformat(filters.as_of_date)
            # 滚动视图的销售日可能早于最新欠款日。让账期与禁推锁共用同一可见截点。
            # 明确的业务区间或历史截点一律按传入日期回看。
            if (
                eff_role in COST_VISIBLE_ROLES
                and f.get("preset")
                and not f.get("period_start")
                and not f.get("period_end")
                and not f.get("as_of_date")
            ):
                latest = session.execute(
                    text("SELECT MAX(snapshot_date) AS day FROM std_ar_snapshots "
                         "WHERE tenant_id=:t AND snapshot_date<=:today"),
                    {"t": viewer.tenant_id, "today": shanghai_today()},
                ).mappings().first()
                latest_day = latest.get("day") if latest else None
                if isinstance(latest_day, date) and latest_day > as_of:
                    shift = latest_day - as_of
                    period_start += shift
                    period_end += shift
                    as_of = latest_day
                    filters = replace(
                        filters,
                        period_start=period_start.isoformat(),
                        period_end=period_end.isoformat(),
                        as_of_date=as_of.isoformat(),
                    )
            if period_start >= period_end or not (period_start <= as_of < period_end):
                raise HTTPException(422, "统计区间非法：止日须晚于起日且截数日落在区间内")
            if period_end - period_start > timedelta(days=_MAX_ANALYSIS_DAYS):
                raise HTTPException(
                    422, f"商圈与卖进单次分析区间最长 {_MAX_ANALYSIS_DAYS} 天，请缩小时间范围"
                )
            try:
                payload = build_distill_insights(
                    session,
                    eff_viewer,
                    period_start=period_start,
                    period_end=period_end,
                    as_of_date=as_of,
                    live_feedback=not any(
                        f.get(key) for key in ("as_of_date", "period_start", "period_end")
                    ),
                )
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            data = enforce_role_safe(payload, eff_viewer.role)
            disc = _same_session_disclosure(
                session, viewer.tenant_id, caliber_note=_CALIBER_NOTE
            )
            note = "；".join(part for part in (disc.note, str(data["notice"])) if part)
            inner = dict(data["availability"])
            status = str(inner["status"])
            envelope = TabEnvelope(
                tab=DISTILL_TAB_ID,
                meta=_meta(
                    replace(viewer, role=eff_role),
                    replace(
                        filters,
                        dim_key=None,
                        dim_node=None,
                        warehouse=None,
                        sku=None,
                        category=None,
                    ),
                ),
                availability=AvailabilityBlock(
                    status=(
                        "locked"
                        if status == "locked"
                        else "partial" if status in {"partial", "engine_pending"} else "ready"
                    ),
                    missing_tables=[str(item) for item in inner["missing_tables"]],
                    unlock_hint=str(inner["unlock_hint"]),
                ),
                data=data,
                disclosure=_disclosure_out(replace(disc, note=note), eff_viewer),
            )
            leaks = contains_sensitive_keys(envelope.model_dump(), eff_viewer.role)
            if leaks:
                logger.error("商圈洞察信封仍含岗位 %s 禁止的敏感键，已安全阻断", eff_viewer.role)
                raise HTTPException(500, "响应敏感键自检未通过，已安全阻断，请联系管理员核查")
            return envelope

    @router.get("/api/workbench/distill-visit-cards")
    def api_distill_visit_cards(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        demo: int = 0,
        customer_id: Annotated[int | None, Query(gt=0)] = None,
        rep_id: Annotated[str | None, Query(max_length=128)] = None,
        as_of_date: date | None = None,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="一店三卡")
        response.headers["Cache-Control"] = "no-store"
        today = shanghai_today()
        eff_as_of = as_of_date or today
        if eff_as_of > today:
            raise HTTPException(422, "截数日不能晚于今天")
        rep_filter: str | None = None
        if viewer.role == "sales":
            if rep_id is not None and rep_id != viewer.user_id:
                raise HTTPException(403, "业务员仅可查看本人管辖门店的三卡")
        else:
            rep_filter = (rep_id or "").strip() or None

        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            if (
                viewer.role == "sales"
                and customer_id is not None
                and not _sales_owns_customer(
                    session, tenant_id=viewer.tenant_id, customer_id=customer_id, as_of=eff_as_of
                )
            ):
                raise HTTPException(403, "该门店不在你的管辖范围内")
            fn = resolve_distill_engine("query_store_visit_three_cards")
            if fn is None:
                payload = empty_visit_cards_payload(
                    status="engine_pending",
                    unlock_hint=_ENGINE_PENDING_NOTICE,
                    can_submit_feedback=can_submit_visit_feedback(viewer),
                )
            else:
                excluded_pids, blocked_cids = resolve_recommendation_locks(
                    session,
                    viewer,
                    period_start=eff_as_of - timedelta(days=_LOCK_WINDOW_DAYS),
                    period_end=eff_as_of,
                    as_of_date=eff_as_of,
                )
                engine_kwargs: dict[str, Any] = {}
                if _passes_locks_to_engine(fn):
                    engine_kwargs = {
                        "excluded_product_ids": excluded_pids,
                        "blocked_customer_ids": blocked_cids,
                    }
                try:
                    with _engine_savepoint(session):
                        raw = fn(
                            session,
                            viewer,
                            as_of_date=eff_as_of,
                            customer_id=customer_id,
                            rep_filter=rep_filter,
                            **engine_kwargs,
                        )
                except PermissionError as exc:
                    raise HTTPException(403, str(exc)) from None
                except SQLAlchemyError as exc:
                    raise _db_error_http(exc) from None
                except _ENGINE_ERRORS as exc:
                    raise _engine_error_http(exc) from None
                payload = normalize_visit_cards_payload(
                    raw,
                    as_of_date=eff_as_of.isoformat(),
                    customer_id=customer_id,
                    rep_filter=rep_filter,
                    viewer_role=viewer.role,
                    excluded_product_ids=excluded_pids,
                    blocked_customer_ids=blocked_cids,
                    can_submit_feedback=can_submit_visit_feedback(viewer),
                )
            return enforce_visit_cards_safe(payload, viewer.role)

    @router.post("/api/workbench/distill-visit-cards/feedback")
    def api_submit_visit_card_feedback(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: VisitCardFeedbackRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer, label="提交进店三卡反馈")
        require_roles(viewer, ALL_ROLES, label="提交进店三卡反馈")
        require_same_origin(request, require_csrf_header=True)
        response.headers["Cache-Control"] = "no-store"
        feedback_code, note = _validate_feedback(body)
        fn = resolve_distill_engine("submit_visit_card_feedback")
        if fn is None:
            raise HTTPException(503, "进店反馈组件尚未就绪，暂不能提交，请联系管理员升级")
        try:
            with (
                rls_session(
                    viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
                ) as session,
                _engine_savepoint(session),
            ):
                _assert_feedback_targets_exist(session, viewer, body.customer_id, body.product_id)
                result = fn(
                    session,
                    viewer,
                    customer_id=body.customer_id,
                    product_id=body.product_id,
                    card_kind=body.card_kind,
                    feedback_code=feedback_code,
                    as_of_date=shanghai_today(),
                    note=note,
                )
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except SQLAlchemyError as exc:
            raise _db_error_http(exc) from None
        except _ENGINE_ERRORS as exc:
            raise _engine_error_http(exc) from None
        payload = result if isinstance(result, dict) else {"accepted": True}
        return enforce_visit_cards_safe(payload, viewer.role)

    @router.post("/api/workbench/distill-context-config")
    def api_upsert_distill_context_config(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: DistillContextConfigRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer, label="保存片区节庆与雨季排噪配置")
        require_roles(viewer, _CONTEXT_WRITE_ROLES, label="保存片区节庆与雨季排噪配置")
        require_same_origin(request, require_csrf_header=True)
        response.headers["Cache-Control"] = "no-store"
        festivals = _validate_festival_codes(body.enabled_festivals)
        params = {
            "t": viewer.tenant_id,
            "area_key": body.area_key.strip(),
            "zone_type": body.zone_type,
            "county_adcode": body.county_adcode,
            "festival_pack_code": body.festival_pack_code,
            "enabled_festivals": json.dumps(festivals, ensure_ascii=False),
            "rain_grace_enabled": bool(body.rain_grace_enabled),
            "updated_by": viewer.user_id[:128],
        }
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                row = session.execute(_CONTEXT_UPSERT_SQL, params).mappings().one()
            except SQLAlchemyError as exc:
                raise _db_error_http(exc) from None
            config = _context_row_out(dict(row))
        config["weather_temp_weight_locked"] = True
        return {"config": config, "weather_temp_weight_locked": True}
