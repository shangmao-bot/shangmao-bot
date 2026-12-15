"""V2-WO-03 模块 A：L1 严格保守三因子毛利瀑布（Opus 红队全量 P0/P1 加固版）。

核心设计铁律：
1. 固定切分维度（对齐 param_registry_v2.yaml finance.waterfall_split_dimension）：
   仅允许 brand_x_channel / category_x_channel / category_x_region；
2. 精确三因子恒等式（prec=60 Decimal + 最大余数法量化整数分）：
   ΔGM_cents ≡ scale_effect_cents + mix_effect_cents + margin_rate_effect_cents（分毫不差）；
   出现零销售非零毛利桶（如搭赠桶）或净负销售桶时一律降级 computable=False 锁定，绝不 500；
3. 逐期缺成本/0成本占位隔离：基期与本期分别计算缺成本排除销售额占比，任一期超过阈值即锁定，
   杜绝单期严重缺成本被另一期稀释绕过；绝对值累加 excluded_sales_cents 防止负行压低占比；
4. 订单状态 + 退货/红冲严格对称：仅纳入 order_status='confirmed' 订单，同期间红冲与原单双向抵消，
   真实扣减 std_returns/std_return_lines，侦测未关联红冲（LEFT JOIN）与跨期红冲，均触发锁定；
5. 安全与权限双保险：强制核验 PG 会话 GUC（app.tenant_id/role/user_id），严禁 sales/scm 访问；
   WATERFALL_TOOL_SCHEMA + DataEgressGuard.filter_llm_allowlist 剥离全部成本/毛利/三因子字段；
   生产渲染路径零 assert、整数分直接格式化、全量通过 Verifier 2.0。
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.reconcile.cost_evidence import (
    COSTED_SALES_LINES_SQL,
    over_returned_source_lines_sql,
)
from shangmao.security.egress import (
    DataEgressGuard,
    EgressClass,
    EgressResult,
    FieldSpec,
    ToolOutputSchema,
)

VALID_SPLIT_DIMENSIONS: tuple[str, ...] = (
    "brand_x_channel",
    "category_x_channel",
    "category_x_region",
)
ALLOWED_WATERFALL_ROLES: frozenset[str] = frozenset({"boss", "finance", "ops", "admin"})
_MONTH_RE = re.compile(r"^\d{4}-(?:0[1-9]|1[0-2])$")
_HARD_MAX_MISSING_COST_RATIO = Decimal("0.05")
_MAX_SKU_LIST = 50


def _require_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 必须为非空字符串")
    return value.strip()


def _require_nonneg_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} 必须为非负整数分（拒绝 bool）")
    return value


def _require_signed_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须为整数分（拒绝 bool）")
    return value


def _require_ratio(
    value: Decimal | int | str,
    name: str,
    *,
    hard_cap: Decimal | None = None,
) -> Decimal:
    if isinstance(value, (bool, float)):
        raise ValueError(f"{name} 禁止 float/bool，请传 Decimal")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{name} 非法 Decimal: {value!r}") from exc
    if not dec.is_finite() or dec < Decimal("0") or dec > Decimal("1"):
        raise ValueError(f"{name} 必须在 [0, 1] 区间内")
    if hard_cap is not None and dec > hard_cap:
        raise ValueError(f"{name} 不得超过平台硬上限 {hard_cap}（收到 {dec}）")
    return dec


def _fmt_yuan(cents: int) -> str:
    """用精确 Decimal 将整数分格式化为两位小数元，彻底避免 float 精度丢失。"""
    val = (Decimal(cents) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{val:.2f}"


def _resolve_period(spec: str | tuple[str, str]) -> tuple[date, date]:
    if isinstance(spec, tuple):
        if len(spec) != 2:
            raise ValueError("期间元组必须为 (start, end)")
        d1 = date.fromisoformat(_require_text(spec[0], "start"))
        d2 = date.fromisoformat(_require_text(spec[1], "end"))
        if d1 > d2:
            raise ValueError(f"期间起止倒置: {spec}")
        return d1, d2
    clean = _require_text(spec, "period")
    if _MONTH_RE.fullmatch(clean):
        y, m = int(clean[:4]), int(clean[5:7])
        return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
    d = date.fromisoformat(clean)
    return d, d


def _require_waterfall_rls_context(session: Session, tenant_id: str) -> tuple[str, str, str]:
    t_id = _require_text(tenant_id, "tenant_id")
    row = session.execute(
        text(
            "SELECT current_setting('app.tenant_id', true),"
            "       current_setting('app.role', true),"
            "       current_setting('app.user_id', true)"
        )
    ).one()
    s_tenant = str(row[0] or "").strip()
    s_role = str(row[1] or "").strip()
    s_user = str(row[2] or "").strip()
    if not s_tenant or not s_role or not s_user:
        raise PermissionError(
            "RLS 会话上下文缺失（app.tenant_id / app.role / app.user_id 均须非空）"
        )
    if s_tenant != t_id:
        raise PermissionError(f"租户上下文不匹配：会话 {s_tenant!r} != 入参 {t_id!r}")
    if s_role not in ALLOWED_WATERFALL_ROLES:
        raise PermissionError(
            f"角色 {s_role!r} 无权访问公司级成本与三因子毛利瀑布（仅限 boss/finance/ops/admin）"
        )
    return s_tenant, s_role, s_user


@dataclass(frozen=True)
class WaterfallBucketInput:
    """单个切分桶（如品牌×渠道）在某一期间的已核净销售与毛利（整数分）。"""

    bucket_key: str
    sales_cents: int
    gross_margin_cents: int


@dataclass(frozen=True)
class MissingCostDisclosure:
    """逐期拆分的缺成本/零成本占位行披露，含 0 价缺成本行（防赠品缺成本按 0% 绕过，Fable P1-2）。"""

    baseline_missing_cost_line_count: int = 0
    baseline_zero_cost_line_count: int = 0
    baseline_excluded_sales_cents: int = 0
    current_missing_cost_line_count: int = 0
    current_zero_cost_line_count: int = 0
    current_excluded_sales_cents: int = 0
    missing_cost_skus: tuple[str, ...] = ()
    baseline_zero_price_missing_cost_count: int = 0
    current_zero_price_missing_cost_count: int = 0

    @property
    def missing_cost_line_count(self) -> int:
        return self.baseline_missing_cost_line_count + self.current_missing_cost_line_count

    @property
    def zero_cost_line_count(self) -> int:
        return self.baseline_zero_cost_line_count + self.current_zero_cost_line_count

    @property
    def excluded_sales_cents(self) -> int:
        return self.baseline_excluded_sales_cents + self.current_excluded_sales_cents

    @property
    def zero_price_missing_cost_line_count(self) -> int:
        return (
            self.baseline_zero_price_missing_cost_count
            + self.current_zero_price_missing_cost_count
        )


@dataclass(frozen=True)
class BucketWaterfallContribution:
    """单桶在规模/结构/毛利率三因子上的精确贡献（隐藏高精度 repr 防日志泄露）。"""

    bucket_key: str
    baseline_sales_cents: int
    baseline_gross_margin_cents: int
    current_sales_cents: int
    current_gross_margin_cents: int
    delta_gross_margin_cents: int
    mix_effect_exact: Decimal = field(repr=False)
    margin_rate_effect_exact: Decimal = field(repr=False)


@dataclass(frozen=True)
class GrossMarginWaterfallReport:
    """L1 三因子毛利瀑布结果：严格保证 ΔGM == scale + mix + margin_rate（分毫不差）。"""

    split_dimension: str
    baseline_period: str
    current_period: str
    computable: bool
    status: str
    baseline_sales_cents: int
    current_sales_cents: int
    baseline_gross_margin_cents: int
    current_gross_margin_cents: int
    delta_gross_margin_cents: int
    baseline_margin_rate: Decimal | None = field(repr=False)
    current_margin_rate: Decimal | None = field(repr=False)
    scale_effect_cents: int | None
    mix_effect_cents: int | None
    margin_rate_effect_cents: int | None
    scale_effect_exact: Decimal | None = field(repr=False)
    mix_effect_exact: Decimal | None = field(repr=False)
    margin_rate_effect_exact: Decimal | None = field(repr=False)
    rounding_adjustment_cents: int
    cross_period_reversal_count: int
    cross_period_reversal_cents: int
    unlinked_reversal_count: int
    invalid_line_count: int
    unconfirmed_order_count: int
    excluded_missing_cost_disclosure: MissingCostDisclosure
    bucket_labels: tuple[str, ...]
    bucket_details: tuple[BucketWaterfallContribution, ...] = field(repr=False)
    disclosures: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.computable:
            if (
                self.scale_effect_cents is None
                or self.mix_effect_cents is None
                or self.margin_rate_effect_cents is None
            ):
                raise ValueError("computable=True 时三因子整数分不可为 None")
            if (
                self.scale_effect_cents
                + self.mix_effect_cents
                + self.margin_rate_effect_cents
                != self.delta_gross_margin_cents
            ):
                raise ValueError("三因子整数分之和必须严格等于 delta_gross_margin_cents")

    def to_internal_payload(self) -> dict[str, Any]:
        """内部财务/老板端全量字典；严禁直接发往 LLM，出网必须走 to_llm_safe_payload。"""
        miss = self.excluded_missing_cost_disclosure
        # 锁定且无任何已核成本销售额时，金额字段输出 None 而非 0 占位（严守 NULL ≠ 0）
        hide_zero_placeholders = (
            not self.computable
            and self.baseline_sales_cents == 0
            and self.current_sales_cents == 0
            and (miss.missing_cost_line_count > 0 or self.invalid_line_count > 0)
        )
        return {
            "split_dimension": self.split_dimension,
            "baseline_period": self.baseline_period,
            "current_period": self.current_period,
            "computable": self.computable,
            "status": self.status,
            "baseline_sales_cents": None if hide_zero_placeholders else self.baseline_sales_cents,
            "current_sales_cents": None if hide_zero_placeholders else self.current_sales_cents,
            "baseline_gross_margin_cents": (
                None if hide_zero_placeholders else self.baseline_gross_margin_cents
            ),
            "current_gross_margin_cents": (
                None if hide_zero_placeholders else self.current_gross_margin_cents
            ),
            "delta_gross_margin_cents": (
                None if hide_zero_placeholders else self.delta_gross_margin_cents
            ),
            "baseline_margin_rate": (
                str(self.baseline_margin_rate) if self.baseline_margin_rate is not None else None
            ),
            "current_margin_rate": (
                str(self.current_margin_rate) if self.current_margin_rate is not None else None
            ),
            "scale_effect_cents": self.scale_effect_cents,
            "mix_effect_cents": self.mix_effect_cents,
            "margin_rate_effect_cents": self.margin_rate_effect_cents,
            "rounding_adjustment_cents": (
                None if hide_zero_placeholders else self.rounding_adjustment_cents
            ),
            "cross_period_reversal_count": self.cross_period_reversal_count,
            "cross_period_reversal_cents": self.cross_period_reversal_cents,
            "unlinked_reversal_count": self.unlinked_reversal_count,
            "invalid_line_count": self.invalid_line_count,
            "unconfirmed_order_count": self.unconfirmed_order_count,
            "missing_cost_line_count": miss.missing_cost_line_count,
            "zero_cost_line_count": miss.zero_cost_line_count,
            "excluded_sales_cents": miss.excluded_sales_cents,
            "baseline_excluded_sales_cents": miss.baseline_excluded_sales_cents,
            "current_excluded_sales_cents": miss.current_excluded_sales_cents,
            "missing_cost_skus": list(miss.missing_cost_skus[:_MAX_SKU_LIST]),
            "bucket_labels": list(self.bucket_labels[:_MAX_SKU_LIST]),
            "bucket_details": [
                {
                    "bucket_key": b.bucket_key,
                    "baseline_sales_cents": b.baseline_sales_cents,
                    "baseline_gross_margin_cents": b.baseline_gross_margin_cents,
                    "current_sales_cents": b.current_sales_cents,
                    "current_gross_margin_cents": b.current_gross_margin_cents,
                    "delta_gross_margin_cents": b.delta_gross_margin_cents,
                }
                for b in self.bucket_details
            ],
            "disclosures": list(self.disclosures),
        }

    def to_llm_safe_payload(self, guard: DataEgressGuard) -> EgressResult:
        """经 DataEgressGuard 2.0 白名单与成本污染传播剥离所有成本/毛利/三因子金额后出网。"""
        return guard.filter_llm_allowlist(self.to_internal_payload(), WATERFALL_TOOL_SCHEMA)

    def to_verifier_facts(self) -> dict[str, Any]:
        """供 Verifier 2.0 校验本地确定性摘要的数字事实字典（含拆分日期键以精确核验日期）。"""
        miss = self.excluded_missing_cost_disclosure
        facts: dict[str, Any] = {
            "split_dimension": self.split_dimension,
            "baseline_period": self.baseline_period,
            "current_period": self.current_period,
            "status": self.status,
            "baseline_sales_cents": self.baseline_sales_cents,
            "current_sales_cents": self.current_sales_cents,
            "missing_cost_line_count": miss.missing_cost_line_count,
            "excluded_sales_cents": miss.excluded_sales_cents,
            "baseline_excluded_sales_cents": miss.baseline_excluded_sales_cents,
            "current_excluded_sales_cents": miss.current_excluded_sales_cents,
            "cross_period_reversal_count": self.cross_period_reversal_count,
            "unlinked_reversal_count": self.unlinked_reversal_count,
        }
        if ".." in self.baseline_period:
            b1, b2 = self.baseline_period.split("..", 1)
            facts["baseline_start_date"] = b1
            facts["baseline_end_date"] = b2
        if ".." in self.current_period:
            c1, c2 = self.current_period.split("..", 1)
            facts["current_start_date"] = c1
            facts["current_end_date"] = c2
        if self.computable:
            facts.update(
                {
                    "baseline_gross_margin_cents": self.baseline_gross_margin_cents,
                    "current_gross_margin_cents": self.current_gross_margin_cents,
                    "delta_gross_margin_cents": self.delta_gross_margin_cents,
                    "scale_effect_cents": self.scale_effect_cents,
                    "mix_effect_cents": self.mix_effect_cents,
                    "margin_rate_effect_cents": self.margin_rate_effect_cents,
                }
            )
        return facts


WATERFALL_TOOL_SCHEMA = ToolOutputSchema(
    tool_name="gross_margin_waterfall",
    fields={
        "unit_cost_cents": FieldSpec("unit_cost_cents", EgressClass.RESTRICTED_COST),
        "split_dimension": FieldSpec("split_dimension", EgressClass.PUBLIC_SAFE),
        "baseline_period": FieldSpec("baseline_period", EgressClass.PUBLIC_SAFE),
        "current_period": FieldSpec("current_period", EgressClass.PUBLIC_SAFE),
        "computable": FieldSpec("computable", EgressClass.PUBLIC_SAFE),
        "status": FieldSpec("status", EgressClass.PUBLIC_SAFE),
        "baseline_sales_cents": FieldSpec("baseline_sales_cents", EgressClass.PUBLIC_SAFE),
        "current_sales_cents": FieldSpec("current_sales_cents", EgressClass.PUBLIC_SAFE),
        "baseline_gross_margin_cents": FieldSpec(
            "baseline_gross_margin_cents",
            EgressClass.RESTRICTED_COST,
            derived_from=("unit_cost_cents",),
        ),
        "current_gross_margin_cents": FieldSpec(
            "current_gross_margin_cents",
            EgressClass.RESTRICTED_COST,
            derived_from=("unit_cost_cents",),
        ),
        "delta_gross_margin_cents": FieldSpec(
            "delta_gross_margin_cents",
            EgressClass.RESTRICTED_COST,
            derived_from=("unit_cost_cents",),
        ),
        "baseline_margin_rate": FieldSpec(
            "baseline_margin_rate",
            EgressClass.RESTRICTED_COST,
            derived_from=("unit_cost_cents",),
        ),
        "current_margin_rate": FieldSpec(
            "current_margin_rate",
            EgressClass.RESTRICTED_COST,
            derived_from=("unit_cost_cents",),
        ),
        "scale_effect_cents": FieldSpec(
            "scale_effect_cents",
            EgressClass.RESTRICTED_COST,
            derived_from=("unit_cost_cents",),
        ),
        "mix_effect_cents": FieldSpec(
            "mix_effect_cents",
            EgressClass.RESTRICTED_COST,
            derived_from=("unit_cost_cents",),
        ),
        "margin_rate_effect_cents": FieldSpec(
            "margin_rate_effect_cents",
            EgressClass.RESTRICTED_COST,
            derived_from=("unit_cost_cents",),
        ),
        "rounding_adjustment_cents": FieldSpec(
            "rounding_adjustment_cents",
            EgressClass.RESTRICTED_COST,
            derived_from=("unit_cost_cents",),
        ),
        "cross_period_reversal_count": FieldSpec(
            "cross_period_reversal_count", EgressClass.PUBLIC_SAFE
        ),
        "cross_period_reversal_cents": FieldSpec(
            "cross_period_reversal_cents", EgressClass.PUBLIC_SAFE
        ),
        "unlinked_reversal_count": FieldSpec("unlinked_reversal_count", EgressClass.PUBLIC_SAFE),
        "invalid_line_count": FieldSpec("invalid_line_count", EgressClass.PUBLIC_SAFE),
        "unconfirmed_order_count": FieldSpec("unconfirmed_order_count", EgressClass.PUBLIC_SAFE),
        "missing_cost_line_count": FieldSpec("missing_cost_line_count", EgressClass.PUBLIC_SAFE),
        "zero_cost_line_count": FieldSpec("zero_cost_line_count", EgressClass.PUBLIC_SAFE),
        "excluded_sales_cents": FieldSpec("excluded_sales_cents", EgressClass.PUBLIC_SAFE),
        "baseline_excluded_sales_cents": FieldSpec(
            "baseline_excluded_sales_cents", EgressClass.PUBLIC_SAFE
        ),
        "current_excluded_sales_cents": FieldSpec(
            "current_excluded_sales_cents", EgressClass.PUBLIC_SAFE
        ),
        "missing_cost_skus": FieldSpec("missing_cost_skus", EgressClass.PUBLIC_SAFE),
        "bucket_labels": FieldSpec("bucket_labels", EgressClass.PUBLIC_SAFE),
        "bucket_details": FieldSpec(
            "bucket_details",
            EgressClass.RESTRICTED_COST,
            derived_from=("unit_cost_cents",),
        ),
        "disclosures": FieldSpec("disclosures", EgressClass.PUBLIC_SAFE),
    },
)


def _reconcile_three_cents_exact(
    exact_values: tuple[Decimal, Decimal, Decimal],
    target_total_cents: int,
) -> tuple[tuple[int, int, int], int] | None:
    """最大余数法量化三项 Decimal 至整数分；异常时返回 None 交由上层锁定而非抛 500。"""
    with localcontext() as ctx:
        ctx.prec = 60
        floors = [int(v.to_integral_value(rounding=ROUND_FLOOR)) for v in exact_values]
        raw_rounded = [int(v.quantize(Decimal("1"), rounding=ROUND_HALF_UP)) for v in exact_values]
        rem = target_total_cents - sum(floors)
        if not (0 <= rem <= 3):
            return None
        remainders = [(exact_values[i] - Decimal(floors[i]), -i, i) for i in range(3)]
        remainders.sort(reverse=True)
        reconciled = list(floors)
        for k in range(rem):
            reconciled[remainders[k][2]] += 1
        adj = target_total_cents - sum(raw_rounded)
        return (reconciled[0], reconciled[1], reconciled[2]), adj


def _validate_missing_cost_disclosure(miss: MissingCostDisclosure) -> None:
    _require_nonneg_int(miss.baseline_missing_cost_line_count, "baseline_missing_cost_line_count")
    _require_nonneg_int(miss.baseline_zero_cost_line_count, "baseline_zero_cost_line_count")
    _require_nonneg_int(miss.baseline_excluded_sales_cents, "baseline_excluded_sales_cents")
    _require_nonneg_int(miss.current_missing_cost_line_count, "current_missing_cost_line_count")
    _require_nonneg_int(miss.current_zero_cost_line_count, "current_zero_cost_line_count")
    _require_nonneg_int(miss.current_excluded_sales_cents, "current_excluded_sales_cents")
    _require_nonneg_int(
        miss.baseline_zero_price_missing_cost_count, "baseline_zero_price_missing_cost_count"
    )
    _require_nonneg_int(
        miss.current_zero_price_missing_cost_count, "current_zero_price_missing_cost_count"
    )


def _index_buckets(
    buckets: Iterable[WaterfallBucketInput], label: str
) -> tuple[dict[str, WaterfallBucketInput], list[str], list[str]]:
    """索引并分类异常桶：返回 (map, negative_sales_keys, zero_sales_nonzero_gm_keys)。"""
    out: dict[str, WaterfallBucketInput] = {}
    neg_sales: list[str] = []
    zero_sales_nonzero_gm: list[str] = []
    for b in buckets:
        key = _require_text(b.bucket_key, f"{label}.bucket_key")
        sales = _require_signed_int(b.sales_cents, f"{label}[{key}].sales_cents")
        gm = _require_signed_int(b.gross_margin_cents, f"{label}[{key}].gross_margin_cents")
        if key in out:
            raise ValueError(f"{label} 出现重复切分桶 {key!r}")
        if sales < 0:
            neg_sales.append(f"{label}:{key}")
        elif sales == 0 and gm != 0:
            zero_sales_nonzero_gm.append(f"{label}:{key}")
        out[key] = WaterfallBucketInput(bucket_key=key, sales_cents=sales, gross_margin_cents=gm)
    return out, neg_sales, zero_sales_nonzero_gm


def compute_gross_margin_waterfall(
    baseline_buckets: Iterable[WaterfallBucketInput],
    current_buckets: Iterable[WaterfallBucketInput],
    *,
    split_dimension: str = "brand_x_channel",
    baseline_period: str = "baseline",
    current_period: str = "current",
    missing_cost_disclosure: MissingCostDisclosure | None = None,
    max_missing_cost_sales_ratio: Decimal = Decimal("0.05"),
    cross_period_reversal_count: int = 0,
    cross_period_reversal_cents: int = 0,
    unlinked_reversal_count: int = 0,
    invalid_line_count: int = 0,
    unconfirmed_order_count: int = 0,
    data_coverage_incomplete: bool = False,
    periods_overlap: bool = False,
    extra_disclosures: Iterable[str] = (),
) -> GrossMarginWaterfallReport:
    """纯确定性计算 L1 三因子毛利瀑布（逐期缺成本校验 + 零销售非零毛利/负销售桶降级锁定）。"""
    dim = _require_text(split_dimension, "split_dimension")
    if dim not in VALID_SPLIT_DIMENSIONS:
        raise ValueError(
            f"split_dimension 必须属于 {VALID_SPLIT_DIMENSIONS}，收到 {split_dimension!r}"
        )
    base_label = _require_text(baseline_period, "baseline_period")
    curr_label = _require_text(current_period, "current_period")
    if "\n" in base_label or "\r" in base_label or "\n" in curr_label or "\r" in curr_label:
        raise ValueError("baseline_period / current_period 不可包含换行或控制字符")
    baseline_period = base_label
    current_period = curr_label
    max_ratio = _require_ratio(
        max_missing_cost_sales_ratio,
        "max_missing_cost_sales_ratio",
        hard_cap=_HARD_MAX_MISSING_COST_RATIO,
    )
    rev_cnt = _require_nonneg_int(cross_period_reversal_count, "cross_period_reversal_count")
    rev_cents = _require_nonneg_int(cross_period_reversal_cents, "cross_period_reversal_cents")
    unlinked_cnt = _require_nonneg_int(unlinked_reversal_count, "unlinked_reversal_count")
    invalid_cnt = _require_nonneg_int(invalid_line_count, "invalid_line_count")
    unconf_cnt = _require_nonneg_int(unconfirmed_order_count, "unconfirmed_order_count")

    miss = (
        missing_cost_disclosure
        if missing_cost_disclosure is not None
        else MissingCostDisclosure()
    )
    _validate_missing_cost_disclosure(miss)

    base_map, base_neg, base_zero_nz = _index_buckets(baseline_buckets, "baseline")
    curr_map, curr_neg, curr_zero_nz = _index_buckets(current_buckets, "current")

    all_keys = tuple(sorted(set(base_map) | set(curr_map)))
    s0 = sum(b.sales_cents for b in base_map.values())
    gm0 = sum(b.gross_margin_cents for b in base_map.values())
    s1 = sum(b.sales_cents for b in curr_map.values())
    gm1 = sum(b.gross_margin_cents for b in curr_map.values())
    delta_gm = gm1 - gm0

    disclosures: list[str] = [f"固定切分维度：{dim}（共 {len(all_keys)} 个有效成本桶）"]
    disclosures.extend(extra_disclosures)

    # 逐期计算缺成本排除销售额占比，彻底杜绝单期缺成本被另一期稀释绕过（Opus P0-2）
    base_denom = s0 + miss.baseline_excluded_sales_cents
    curr_denom = s1 + miss.current_excluded_sales_cents
    base_excl_ratio = (
        Decimal(miss.baseline_excluded_sales_cents) / Decimal(base_denom)
        if base_denom > 0
        else Decimal("0")
    )
    curr_excl_ratio = (
        Decimal(miss.current_excluded_sales_cents) / Decimal(curr_denom)
        if curr_denom > 0
        else Decimal("0")
    )
    if miss.missing_cost_line_count > 0 or miss.zero_cost_line_count > 0:
        disclosures.append(
            f"逐期缺有效成本隔离：基期 {miss.baseline_missing_cost_line_count} 行"
            f"（排除额 {miss.baseline_excluded_sales_cents} 分，占比 {base_excl_ratio:.4f}）；"
            f"本期 {miss.current_missing_cost_line_count} 行"
            f"（排除额 {miss.current_excluded_sales_cents} 分，占比 {curr_excl_ratio:.4f}）；"
            "绝不按 0 成本补齐"
        )
    if unconf_cnt > 0:
        disclosures.append(f"期间内另有 {unconf_cnt} 张非 confirmed 状态订单未纳入已核瀑布")

    neg_buckets = base_neg + curr_neg
    zero_nz_buckets = base_zero_nz + curr_zero_nz

    lock_status: str | None = None
    if periods_overlap:
        lock_status = "locked_overlapping_periods"
        disclosures.append("基期与本期存在时间重叠，三因子瀑布已锁定")
    elif invalid_cnt > 0:
        lock_status = "locked_invalid_line_data"
        disclosures.append(
            f"存在 {invalid_cnt} 行数量/单价/成本非法（为空或为负）脏数据，三因子瀑布已锁定"
        )
    elif data_coverage_incomplete:
        lock_status = "locked_incomplete_data_coverage"
        disclosures.append(
            "存在销售/退货/成本域同步覆盖缺失或未知状态，或存在无明细单头，净毛利不完整，三因子瀑布已锁定"
        )
    elif neg_buckets:
        lock_status = "locked_negative_sales_bucket"
        disclosures.append(f"存在净负销售桶 {neg_buckets[:5]}，不适用常规比例三因子分解，已锁定")
    elif zero_nz_buckets:
        lock_status = "locked_zero_sales_nonzero_margin_bucket"
        disclosures.append(
            f"存在零销售额且非零毛利桶 {zero_nz_buckets[:5]}（如搭赠/0价出库），"
            "为防恒等残差污染三因子瀑布已锁定"
        )
    elif s0 <= 0 or s1 <= 0:
        lock_status = "locked_empty_period"
        disclosures.append(
            f"基期有效净销售 {s0} 分或本期有效净销售 {s1} 分不大于 0，三因子瀑布已锁定"
        )
    elif miss.zero_price_missing_cost_line_count > 0:
        lock_status = "locked_zero_price_missing_cost"
        disclosures.append(
            f"存在 {miss.zero_price_missing_cost_line_count} 行 0 价（搭赠/免费）缺成本明细，"
            "无法以销售额占比衡量成本缺口，三因子瀑布已锁定"
        )
    elif base_excl_ratio > max_ratio or curr_excl_ratio > max_ratio:
        lock_status = "locked_insufficient_cost_coverage"
        disclosures.append(
            f"单期缺成本排除额占比超限（基期 {base_excl_ratio:.4f} / 本期 {curr_excl_ratio:.4f}"
            f" > 上限 {max_ratio}），三因子瀑布已锁定"
        )
    elif unlinked_cnt > 0:
        lock_status = "locked_unlinked_reversal"
        disclosures.append(
            f"发现 {unlinked_cnt} 张未关联原单（original_doc_id 缺失或失效）的红冲单，瀑布已锁定"
        )
    elif rev_cnt > 0:
        lock_status = "locked_cross_period_reversal"
        disclosures.append(
            f"发现 {rev_cnt} 张跨期红冲单（涉及 {rev_cents} 分）冲回对比期原单，三因子瀑布已锁定"
        )

    def _locked_report(st: str) -> GrossMarginWaterfallReport:
        return GrossMarginWaterfallReport(
            split_dimension=dim,
            baseline_period=baseline_period,
            current_period=current_period,
            computable=False,
            status=st,
            baseline_sales_cents=s0,
            current_sales_cents=s1,
            baseline_gross_margin_cents=gm0,
            current_gross_margin_cents=gm1,
            delta_gross_margin_cents=delta_gm,
            baseline_margin_rate=(Decimal(gm0) / Decimal(s0)) if s0 > 0 else None,
            current_margin_rate=(Decimal(gm1) / Decimal(s1)) if s1 > 0 else None,
            scale_effect_cents=None,
            mix_effect_cents=None,
            margin_rate_effect_cents=None,
            scale_effect_exact=None,
            mix_effect_exact=None,
            margin_rate_effect_exact=None,
            rounding_adjustment_cents=0,
            cross_period_reversal_count=rev_cnt,
            cross_period_reversal_cents=rev_cents,
            unlinked_reversal_count=unlinked_cnt,
            invalid_line_count=invalid_cnt,
            unconfirmed_order_count=unconf_cnt,
            excluded_missing_cost_disclosure=miss,
            bucket_labels=all_keys,
            bucket_details=(),
            disclosures=tuple(disclosures),
        )

    if lock_status is not None:
        return _locked_report(lock_status)

    with localcontext() as ctx:
        ctx.prec = 60
        r0 = Decimal(gm0) / Decimal(s0)
        r1 = Decimal(gm1) / Decimal(s1)
        scale_exact = Decimal(s1 - s0) * r0
        mix_exact = Decimal("0")
        rate_exact = Decimal("0")
        bucket_details: list[BucketWaterfallContribution] = []

        for key in all_keys:
            b0 = base_map.get(key)
            b1 = curr_map.get(key)
            bs0 = b0.sales_cents if b0 is not None else 0
            bg0 = b0.gross_margin_cents if b0 is not None else 0
            bs1 = b1.sales_cents if b1 is not None else 0
            bg1 = b1.gross_margin_cents if b1 is not None else 0
            r0_ref = (Decimal(bg0) / Decimal(bs0)) if bs0 > 0 else r0
            w0 = Decimal(bs0) / Decimal(s0)
            b_mix = (Decimal(bs1) - Decimal(s1) * w0) * r0_ref
            b_rate = (
                Decimal(bs1) * ((Decimal(bg1) / Decimal(bs1)) - r0_ref)
                if bs1 > 0
                else Decimal("0")
            )
            mix_exact += b_mix
            rate_exact += b_rate
            bucket_details.append(
                BucketWaterfallContribution(
                    bucket_key=key,
                    baseline_sales_cents=bs0,
                    baseline_gross_margin_cents=bg0,
                    current_sales_cents=bs1,
                    current_gross_margin_cents=bg1,
                    delta_gross_margin_cents=bg1 - bg0,
                    mix_effect_exact=b_mix,
                    margin_rate_effect_exact=b_rate,
                )
            )

        exact_sum = scale_exact + mix_exact + rate_exact
        rel_tol = max(Decimal("1e-9"), abs(Decimal(delta_gm)) * Decimal("1e-12"))
        if abs(exact_sum - Decimal(delta_gm)) > rel_tol:
            disclosures.append("三因子高精度恒等校验未通过，已自动锁定")
            return _locked_report("locked_identity_check_failed")

    reconciled = _reconcile_three_cents_exact((scale_exact, mix_exact, rate_exact), delta_gm)
    if reconciled is None:
        disclosures.append("三因子量化对平校验未通过，已自动锁定")
        return _locked_report("locked_identity_check_failed")

    (scale_cents, mix_cents, rate_cents), rounding_adj = reconciled
    if rounding_adj != 0:
        disclosures.append(f"三因子已按最大余数法精确对平至整数分（舍入调平 {rounding_adj} 分）")

    return GrossMarginWaterfallReport(
        split_dimension=dim,
        baseline_period=baseline_period,
        current_period=current_period,
        computable=True,
        status="computed",
        baseline_sales_cents=s0,
        current_sales_cents=s1,
        baseline_gross_margin_cents=gm0,
        current_gross_margin_cents=gm1,
        delta_gross_margin_cents=delta_gm,
        baseline_margin_rate=r0,
        current_margin_rate=r1,
        scale_effect_cents=scale_cents,
        mix_effect_cents=mix_cents,
        margin_rate_effect_cents=rate_cents,
        scale_effect_exact=scale_exact,
        mix_effect_exact=mix_exact,
        margin_rate_effect_exact=rate_exact,
        rounding_adjustment_cents=rounding_adj,
        cross_period_reversal_count=rev_cnt,
        cross_period_reversal_cents=rev_cents,
        unlinked_reversal_count=unlinked_cnt,
        invalid_line_count=invalid_cnt,
        unconfirmed_order_count=unconf_cnt,
        excluded_missing_cost_disclosure=miss,
        bucket_labels=all_keys,
        bucket_details=tuple(bucket_details),
        disclosures=tuple(disclosures),
    )


def _extract_brand(attr_tags: Any) -> str:
    if isinstance(attr_tags, (list, tuple)):
        for tag in attr_tags:
            if not isinstance(tag, str):
                continue
            cleaned = tag.strip()
            low = cleaned.lower()
            for prefix in ("brand:", "brand=", "品牌:", "品牌=", "品牌："):
                if low.startswith(prefix):
                    val = cleaned[len(prefix) :].strip()
                    if val:
                        return val
    return "未标品牌"


def _bucket_key_for_row(
    split_dimension: str,
    *,
    base_category: str | None,
    channel_scope: str | None,
    attr_tags: Any,
    route_name: str | None,
) -> str:
    cat = (base_category or "").strip().replace("::", "/") or "未分类"
    ch = (channel_scope or "").strip().replace("::", "/") or "未分渠道"
    brand = _extract_brand(attr_tags).replace("::", "/")
    region = (route_name or "").strip().replace("::", "/") or "未分片区"
    if split_dimension == "brand_x_channel":
        return f"{brand}::{ch}"
    if split_dimension == "category_x_channel":
        return f"{cat}::{ch}"
    return f"{cat}::{region}"


_OVER_RET_WF_CTE = over_returned_source_lines_sql(pe_param=":d2", inclusive_end=True)

# 仅纳入 order_status='confirmed' 的销售与红冲单，统一带符号逐行聚合：
# 部分红冲按行净额留存剩余有效数量，全额红冲自然相抵归 0，绝不整单抹杀原单。
_SALES_LINE_QUERY = text(
    f"WITH over_ret_lines AS MATERIALIZED {_OVER_RET_WF_CTE} "
    "SELECT p.sku, p.base_category, p.channel_scope, p.attr_tags, o.route_name,"
    "       l.trade_qty, l.base_qty, l.trade_unit_price_cents,"
    "       COALESCE(l.is_free_gift, FALSE) AS is_free_gift,"
    "       CASE WHEN COALESCE(o.is_reversal, FALSE) THEN -1 ELSE 1 END AS line_sign,"
    "       CASE WHEN l.line_id IN (SELECT source_line_id FROM over_ret_lines) THEN NULL"
    "            WHEN NULLIF(l.cost_amount_cents, 0) IS NOT NULL AND l.base_qty > 0"
    "            THEN l.cost_amount_cents::numeric / l.base_qty"
    "            ELSE l.unit_cost_cents END AS line_cost_cents"
    " FROM std_sales_orders o"
    f" JOIN {COSTED_SALES_LINES_SQL} l ON l.order_id = o.order_id AND l.tenant_id = o.tenant_id"
    " LEFT JOIN std_products p ON p.product_id = l.product_id AND p.tenant_id = o.tenant_id"
    " WHERE o.tenant_id = :t"
    "   AND o.order_status = 'confirmed'"
    "   AND o.business_date BETWEEN :d1 AND :d2"
    "   AND NOT (COALESCE(o.is_reversal, FALSE) = FALSE AND EXISTS ("
    "     SELECT 1 FROM std_sales_orders rev0"
    "     WHERE rev0.tenant_id = o.tenant_id"
    "       AND rev0.is_reversal = TRUE"
    "       AND rev0.order_status = 'confirmed'"
    "       AND rev0.original_doc_id = o.order_id"
    "       AND rev0.business_date BETWEEN :d1 AND :d2"
    "       AND NOT EXISTS ("
    "         SELECT 1 FROM std_sales_order_lines x"
    "         WHERE x.order_id = rev0.order_id AND x.tenant_id = o.tenant_id"
    "       )"
    "   ))"
)

# 真实扣减独立退货表 std_returns + std_return_lines（红冲退货带负号净额回补，部分红冲同样净额）
_RETURN_LINE_QUERY = text(
    f"WITH over_ret_lines AS MATERIALIZED {_OVER_RET_WF_CTE} "
    "SELECT p.sku, p.base_category, p.channel_scope, p.attr_tags,"
    "       COALESCE("
    "         NULLIF(TRIM(so.route_name), ''),"
    "         (SELECT NULLIF(TRIM(so2.route_name), '')"
    "            FROM std_sales_orders so2"
    "           WHERE so2.tenant_id = r.tenant_id"
    "             AND COALESCE(so2.delivery_store_id, so2.billing_customer_id) = r.customer_id"
    "             AND so2.order_status = 'confirmed'"
    "             AND COALESCE(so2.is_reversal, FALSE) = FALSE"
    "             AND NULLIF(TRIM(so2.route_name), '') IS NOT NULL"
    "           ORDER BY so2.business_date DESC, so2.order_id DESC"
    "           LIMIT 1)"
    "       ) AS route_name,"
    "       rl.trade_qty, rl.base_qty, rl.trade_unit_price_cents,"
    "       COALESCE(rl.is_free_gift, FALSE) AS is_free_gift,"
    "       CASE WHEN COALESCE(r.is_reversal, FALSE) THEN -1 ELSE 1 END AS line_sign,"
    "       CASE WHEN rl.source_line_id IN (SELECT source_line_id FROM over_ret_lines) THEN NULL"
    "            WHEN NULLIF(sol.cost_amount_cents, 0) IS NOT NULL AND sol.base_qty > 0"
    "            THEN sol.cost_amount_cents::numeric / sol.base_qty"
    "            ELSE sol.unit_cost_cents END AS line_cost_cents"
    " FROM std_returns r"
    " JOIN std_return_lines rl ON rl.return_id = r.return_id AND rl.tenant_id = r.tenant_id"
    " LEFT JOIN std_sales_orders so ON so.order_id = rl.source_order_id"
    "   AND so.tenant_id = r.tenant_id"
    f" LEFT JOIN {COSTED_SALES_LINES_SQL} sol ON sol.line_id = rl.source_line_id"
    "   AND sol.tenant_id = r.tenant_id"
    " LEFT JOIN std_products p ON p.product_id = rl.product_id AND p.tenant_id = r.tenant_id"
    " WHERE r.tenant_id = :t"
    "   AND r.return_status = 'confirmed'"
    "   AND r.business_date BETWEEN :d1 AND :d2"
    "   AND NOT (COALESCE(r.is_reversal, FALSE) = FALSE AND EXISTS ("
    "     SELECT 1 FROM std_returns rrev0"
    "     WHERE rrev0.tenant_id = r.tenant_id"
    "       AND rrev0.is_reversal = TRUE"
    "       AND rrev0.return_status = 'confirmed'"
    "       AND rrev0.original_doc_id = r.return_id"
    "       AND rrev0.business_date BETWEEN :d1 AND :d2"
    "       AND NOT EXISTS ("
    "         SELECT 1 FROM std_return_lines rx"
    "         WHERE rx.return_id = rrev0.return_id AND rx.tenant_id = r.tenant_id"
    "       )"
    "   ))"
)

# LEFT JOIN 同时覆盖销售单红冲 + 退货单红冲（跨期与未关联原单均锁定，Opus P0-3 & P0-A）
_REVERSAL_AUDIT_QUERY = text(
    "WITH rev_events AS ("
    "  SELECT"
    "    'sales:' || rev.order_id::TEXT AS doc_key,"
    "    rev.business_date AS rev_date,"
    "    rev.original_doc_id AS orig_ref,"
    "    orig.order_id AS orig_found,"
    "    orig.business_date AS orig_date,"
    "    ABS(COALESCE(rl.trade_qty * rl.trade_unit_price_cents, 0)) AS line_abs_cents"
    "  FROM std_sales_orders rev"
    "  LEFT JOIN std_sales_orders orig ON orig.order_id = rev.original_doc_id"
    "    AND orig.tenant_id = rev.tenant_id"
    "  LEFT JOIN std_sales_order_lines rl ON rl.order_id = rev.order_id"
    "    AND rl.tenant_id = rev.tenant_id"
    "  WHERE rev.tenant_id = :t"
    "    AND rev.is_reversal = TRUE"
    "    AND rev.order_status = 'confirmed'"
    "  UNION ALL"
    "  SELECT"
    "    'return:' || rrev.return_id::TEXT AS doc_key,"
    "    rrev.business_date AS rev_date,"
    "    rrev.original_doc_id AS orig_ref,"
    "    rorig.return_id AS orig_found,"
    "    rorig.business_date AS orig_date,"
    "    ABS(COALESCE(rrl.trade_qty * rrl.trade_unit_price_cents, 0)) AS line_abs_cents"
    "  FROM std_returns rrev"
    "  LEFT JOIN std_returns rorig ON rorig.return_id = rrev.original_doc_id"
    "    AND rorig.tenant_id = rrev.tenant_id"
    "  LEFT JOIN std_return_lines rrl ON rrl.return_id = rrev.return_id"
    "    AND rrl.tenant_id = rrev.tenant_id"
    "  WHERE rrev.tenant_id = :t"
    "    AND rrev.is_reversal = TRUE"
    "    AND rrev.return_status = 'confirmed'"
    ")"
    "SELECT"
    "  COUNT(DISTINCT doc_key) FILTER ("
    "    WHERE orig_found IS NOT NULL AND ("
    "      (orig_date BETWEEN :b1 AND :b2 AND NOT (rev_date BETWEEN :b1 AND :b2))"
    "      OR (rev_date BETWEEN :b1 AND :b2 AND NOT (orig_date BETWEEN :b1 AND :b2))"
    "      OR (orig_date BETWEEN :c1 AND :c2 AND NOT (rev_date BETWEEN :c1 AND :c2))"
    "      OR (rev_date BETWEEN :c1 AND :c2 AND NOT (orig_date BETWEEN :c1 AND :c2))"
    "    )"
    "  ) AS cross_cnt,"
    "  COALESCE(ROUND(SUM(line_abs_cents) FILTER ("
    "    WHERE orig_found IS NOT NULL AND ("
    "      (orig_date BETWEEN :b1 AND :b2 AND NOT (rev_date BETWEEN :b1 AND :b2))"
    "      OR (rev_date BETWEEN :b1 AND :b2 AND NOT (orig_date BETWEEN :b1 AND :b2))"
    "      OR (orig_date BETWEEN :c1 AND :c2 AND NOT (rev_date BETWEEN :c1 AND :c2))"
    "      OR (rev_date BETWEEN :c1 AND :c2 AND NOT (orig_date BETWEEN :c1 AND :c2))"
    "    )"
    "  )), 0)::BIGINT AS cross_cents,"
    "  COUNT(DISTINCT doc_key) FILTER ("
    "    WHERE (orig_ref IS NULL OR orig_found IS NULL)"
    "      AND (rev_date BETWEEN :b1 AND :b2"
    "           OR rev_date BETWEEN :c1 AND :c2"
    "           OR rev_date > :c2)"
    "  ) AS unlinked_cnt"
    " FROM rev_events"
)

# 全域覆盖审计：fail-closed 校验两对比期全部日历日 × (returns/cost/sales_lines) 均存在 complete 覆盖
_UNCONFIRMED_AND_COVERAGE_QUERY = text(
    "WITH latest_cov AS ("
    "  SELECT DISTINCT ON (domain, business_date) domain, business_date, status"
    "  FROM sync_batch_coverage"
    "  WHERE tenant_id = :t"
    "    AND domain IN ('returns', 'cost', 'sales_lines')"
    "    AND (business_date BETWEEN :b1 AND :b2 OR business_date BETWEEN :c1 AND :c2)"
    "  ORDER BY domain, business_date, coverage_id DESC"
    "), required_dates AS ("
    "  SELECT gs::date AS business_date"
    "  FROM generate_series(CAST(:b1 AS date), CAST(:b2 AS date), interval '1 day') AS gs"
    "  UNION"
    "  SELECT gs::date AS business_date"
    "  FROM generate_series(CAST(:c1 AS date), CAST(:c2 AS date), interval '1 day') AS gs"
    "), required_slots AS ("
    "  SELECT rd.business_date, d.domain"
    "  FROM required_dates rd"
    "  CROSS JOIN (VALUES ('returns'), ('cost'), ('sales_lines')) AS d(domain)"
    ")"
    "SELECT"
    "  (SELECT COUNT(*) FROM std_sales_orders"
    "   WHERE tenant_id = :t"
    "     AND (order_status IS NULL OR order_status <> 'confirmed')"
    "     AND (business_date BETWEEN :b1 AND :b2 OR business_date BETWEEN :c1 AND :c2))"
    "   AS unconfirmed_cnt,"
    "  (SELECT COUNT(*) FROM latest_cov WHERE status <> 'complete')"
    "   AS incomplete_cov_cnt,"
    "  (SELECT COUNT(*) FROM required_slots rs"
    "   LEFT JOIN latest_cov lc"
    "     ON lc.business_date = rs.business_date AND lc.domain = rs.domain"
    "   WHERE lc.status IS DISTINCT FROM 'complete')"
    "   AS missing_cov_slots,"
    "  (SELECT COUNT(*) FROM std_returns r"
    "   WHERE r.tenant_id = :t AND COALESCE(r.is_reversal, FALSE) = FALSE"
    "     AND r.return_status = 'confirmed'"
    "     AND (r.business_date BETWEEN :b1 AND :b2 OR r.business_date BETWEEN :c1 AND :c2)"
    "     AND NOT EXISTS ("
    "       SELECT 1 FROM std_return_lines rl"
    "       WHERE rl.return_id = r.return_id AND rl.tenant_id = r.tenant_id"
    "     ))"
    "   AS header_only_ret_cnt,"
    "  (SELECT COUNT(*) FROM std_sales_orders o"
    "   WHERE o.tenant_id = :t AND o.order_status = 'confirmed'"
    "     AND COALESCE(o.is_reversal, FALSE) = FALSE"
    "     AND (o.business_date BETWEEN :b1 AND :b2 OR o.business_date BETWEEN :c1 AND :c2)"
    "     AND NOT EXISTS ("
    "       SELECT 1 FROM std_sales_order_lines l"
    "       WHERE l.order_id = o.order_id AND l.tenant_id = o.tenant_id"
    "     ))"
    "   AS header_only_sales_cnt"
)


@dataclass
class _PeriodLoadResult:
    buckets: list[WaterfallBucketInput]
    missing_cnt: int
    zero_cnt: int
    zero_price_missing_cnt: int
    excluded_sales_cents: int
    invalid_line_count: int
    missing_skus: set[str]
    neg_price_cnt: int = 0
    neg_qty_cnt: int = 0
    neg_both_cnt: int = 0
    neg_cost_cnt: int = 0
    null_qty_or_price_cnt: int = 0


def _parse_decimal_safe(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        d = Decimal(str(val))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


@dataclass(frozen=True)
class EvaluatedLineResult:
    """单条销售/退货行的确定性收入与成本判定结果（瀑布与目标毛利模块共用单一真源）。"""

    status: str  # "valid" | "missing_cost" | "invalid"
    invalid_kind: str | None  # null_qty_or_price | neg_both | neg_price | neg_qty | neg_cost
    line_sales: Decimal
    line_cost: Decimal
    is_gift: bool
    is_zero_cost_placeholder: bool
    is_zero_price_missing: bool
    excluded_abs_sales: Decimal


def evaluate_line_revenue_and_cost(
    *,
    trade_qty: Any,
    base_qty: Any,
    trade_unit_price_cents: Any,
    is_free_gift: Any,
    line_cost_cents: Any,
    prod_cost_cents: Any,
) -> EvaluatedLineResult:
    """经 Opus 终审的四分支逐行成本与收入判定纯函数（零 DB 依赖）。"""
    qty = _parse_decimal_safe(trade_qty)
    bqty = _parse_decimal_safe(base_qty)
    price = _parse_decimal_safe(trade_unit_price_cents)
    is_gift = bool(is_free_gift)
    if (
        qty is None
        or bqty is None
        or price is None
        or qty < 0
        or bqty < 0
        or price < 0
    ):
        if qty is None or bqty is None or price is None:
            ikind = "null_qty_or_price"
        elif price < 0 and (qty < 0 or bqty < 0):
            ikind = "neg_both"
        elif price < 0:
            ikind = "neg_price"
        else:
            ikind = "neg_qty"
        return EvaluatedLineResult(
            status="invalid",
            invalid_kind=ikind,
            line_sales=Decimal("0"),
            line_cost=Decimal("0"),
            is_gift=is_gift,
            is_zero_cost_placeholder=False,
            is_zero_price_missing=False,
            excluded_abs_sales=Decimal("0"),
        )

    line_cost_d = _parse_decimal_safe(line_cost_cents)
    prod_cost_d = _parse_decimal_safe(prod_cost_cents)
    if (line_cost_d is not None and line_cost_d < 0) or (
        prod_cost_d is not None and prod_cost_d < 0
    ):
        return EvaluatedLineResult(
            status="invalid",
            invalid_kind="neg_cost",
            line_sales=Decimal("0"),
            line_cost=Decimal("0"),
            is_gift=is_gift,
            is_zero_cost_placeholder=False,
            is_zero_price_missing=False,
            excluded_abs_sales=Decimal("0"),
        )

    eff_cost: Decimal | None = None
    if line_cost_d is not None and line_cost_d > 0:
        eff_cost = line_cost_d
    elif prod_cost_d is not None and prod_cost_d > 0:
        eff_cost = prod_cost_d
    elif bqty == 0:
        # 纯金额折让/调差行（基础物理数量为 0），无实物出库成本，COGS 确定为 0
        eff_cost = Decimal("0")
    elif line_cost_d is not None and line_cost_d == 0 and price == 0:
        # 官表已显式核实 0 价且 0 成本（如 0 元包材/试用品），非缺成本行
        eff_cost = Decimal("0")

    line_sales = Decimal("0") if is_gift else (qty * price)
    if eff_cost is None:
        is_zero_ph = (line_cost_d is not None and line_cost_d == 0) or (
            line_cost_d is None and prod_cost_d is not None and prod_cost_d == 0
        )
        is_zp_miss = (is_gift or price == 0) and (qty > 0 or bqty > 0)
        return EvaluatedLineResult(
            status="missing_cost",
            invalid_kind=None,
            line_sales=line_sales,
            line_cost=Decimal("0"),
            is_gift=is_gift,
            is_zero_cost_placeholder=is_zero_ph,
            is_zero_price_missing=is_zp_miss,
            excluded_abs_sales=abs(line_sales),
        )

    return EvaluatedLineResult(
        status="valid",
        invalid_kind=None,
        line_sales=line_sales,
        line_cost=bqty * eff_cost,
        is_gift=is_gift,
        is_zero_cost_placeholder=False,
        is_zero_price_missing=False,
        excluded_abs_sales=Decimal("0"),
    )


def _load_period_buckets(
    session: Session,
    tenant_id: str,
    start: date,
    end: date,
    split_dimension: str,
) -> _PeriodLoadResult:
    sales_rows = session.execute(
        _SALES_LINE_QUERY, {"t": tenant_id, "d1": start, "d2": end}
    ).mappings().all()
    return_rows = session.execute(
        _RETURN_LINE_QUERY, {"t": tenant_id, "d1": start, "d2": end}
    ).mappings().all()

    bucket_sales: dict[str, Decimal] = {}
    bucket_gm: dict[str, Decimal] = {}
    missing_cnt = 0
    zero_cnt = 0
    zero_price_missing_cnt = 0
    invalid_cnt = 0
    neg_price_cnt = 0
    neg_qty_cnt = 0
    neg_both_cnt = 0
    neg_cost_cnt = 0
    null_qty_or_price_cnt = 0
    excluded_sales = Decimal("0")
    missing_skus: set[str] = set()

    def _consume(rows: list[Any], sign: Decimal) -> None:
        nonlocal missing_cnt, zero_cnt, zero_price_missing_cnt, invalid_cnt
        nonlocal neg_price_cnt, neg_qty_cnt, neg_both_cnt, neg_cost_cnt
        nonlocal null_qty_or_price_cnt, excluded_sales
        for r in rows:
            doc_sign = int(r["line_sign"])
            row_sign = sign * Decimal(doc_sign)
            ev = evaluate_line_revenue_and_cost(
                trade_qty=r["trade_qty"],
                base_qty=r["base_qty"],
                trade_unit_price_cents=r["trade_unit_price_cents"],
                is_free_gift=r["is_free_gift"],
                line_cost_cents=r["line_cost_cents"],
                prod_cost_cents=None,
            )
            if ev.status == "invalid":
                invalid_cnt += 1
                if ev.invalid_kind == "null_qty_or_price":
                    null_qty_or_price_cnt += 1
                elif ev.invalid_kind == "neg_both":
                    neg_both_cnt += 1
                elif ev.invalid_kind == "neg_price":
                    neg_price_cnt += 1
                elif ev.invalid_kind == "neg_qty":
                    neg_qty_cnt += 1
                elif ev.invalid_kind == "neg_cost":
                    neg_cost_cnt += 1
                continue
            if ev.status == "missing_cost":
                # 任意缺成本行（含正常销售、正常退货、或自身缺成本的红冲行）均单调累加缺成本计数，
                # 严禁红冲行用 -1 跨单抵消另一笔缺成本单据或被 max(0, -1) 吞零！
                missing_cnt += 1
                if ev.is_zero_cost_placeholder:
                    zero_cnt += 1
                if ev.is_zero_price_missing:
                    zero_price_missing_cnt += 1
                excluded_sales += ev.excluded_abs_sales
                sku_str = str(r["sku"]) if r["sku"] is not None else "UNKNOWN_SKU"
                missing_skus.add(sku_str)
                continue

            bkey = _bucket_key_for_row(
                split_dimension,
                base_category=r["base_category"],
                channel_scope=r["channel_scope"],
                attr_tags=r["attr_tags"],
                route_name=r["route_name"],
            )
            bucket_sales[bkey] = bucket_sales.get(bkey, Decimal("0")) + row_sign * ev.line_sales
            bucket_gm[bkey] = bucket_gm.get(bkey, Decimal("0")) + row_sign * (
                ev.line_sales - ev.line_cost
            )

    _consume(list(sales_rows), Decimal("1"))
    _consume(list(return_rows), Decimal("-1"))

    buckets = [
        WaterfallBucketInput(
            bucket_key=k,
            sales_cents=int(bucket_sales[k].quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
            gross_margin_cents=int(bucket_gm[k].quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
        )
        for k in sorted(bucket_sales)
    ]
    excl_cents = max(0, int(excluded_sales.quantize(Decimal("1"), rounding=ROUND_HALF_UP)))
    return _PeriodLoadResult(
        buckets=buckets,
        missing_cnt=max(0, missing_cnt),
        zero_cnt=max(0, zero_cnt),
        zero_price_missing_cnt=max(0, zero_price_missing_cnt),
        excluded_sales_cents=excl_cents,
        invalid_line_count=invalid_cnt,
        missing_skus=missing_skus,
        neg_price_cnt=neg_price_cnt,
        neg_qty_cnt=neg_qty_cnt,
        neg_both_cnt=neg_both_cnt,
        neg_cost_cnt=neg_cost_cnt,
        null_qty_or_price_cnt=null_qty_or_price_cnt,
    )


def compute_gross_margin_waterfall_db(
    session: Session,
    tenant_id: str,
    *,
    baseline_period: str | tuple[str, str],
    current_period: str | tuple[str, str],
    split_dimension: str = "brand_x_channel",
    max_missing_cost_sales_ratio: Decimal = Decimal("0.05"),
) -> GrossMarginWaterfallReport:
    """从真实 PG 销售与退货明细计算 L1 三因子毛利瀑布（RLS + 角色门控 + 全日历日覆盖）。"""
    t_id, _role, _user = _require_waterfall_rls_context(session, tenant_id)
    dim = _require_text(split_dimension, "split_dimension")
    if dim not in VALID_SPLIT_DIMENSIONS:
        raise ValueError(
            f"split_dimension 必须属于 {VALID_SPLIT_DIMENSIONS}，收到 {split_dimension!r}"
        )
    b1, b2 = _resolve_period(baseline_period)
    c1, c2 = _resolve_period(current_period)
    overlap = b1 <= c2 and c1 <= b2

    base_res = _load_period_buckets(session, t_id, b1, b2, dim)
    curr_res = _load_period_buckets(session, t_id, c1, c2, dim)

    rev_row = session.execute(
        _REVERSAL_AUDIT_QUERY, {"t": t_id, "b1": b1, "b2": b2, "c1": c1, "c2": c2}
    ).one()
    cov_row = session.execute(
        _UNCONFIRMED_AND_COVERAGE_QUERY, {"t": t_id, "b1": b1, "b2": b2, "c1": c1, "c2": c2}
    ).one()

    missing_slots = int(cov_row.missing_cov_slots or 0)
    coverage_incomplete = (
        int(cov_row.incomplete_cov_cnt or 0) > 0
        or missing_slots > 0
        or int(cov_row.header_only_ret_cnt or 0) > 0
        or int(cov_row.header_only_sales_cnt or 0) > 0
    )

    disclosure = MissingCostDisclosure(
        baseline_missing_cost_line_count=base_res.missing_cnt,
        baseline_zero_cost_line_count=base_res.zero_cnt,
        baseline_excluded_sales_cents=base_res.excluded_sales_cents,
        current_missing_cost_line_count=curr_res.missing_cnt,
        current_zero_cost_line_count=curr_res.zero_cnt,
        current_excluded_sales_cents=curr_res.excluded_sales_cents,
        missing_cost_skus=tuple(sorted(base_res.missing_skus | curr_res.missing_skus)),
        baseline_zero_price_missing_cost_count=base_res.zero_price_missing_cnt,
        current_zero_price_missing_cost_count=curr_res.zero_price_missing_cnt,
    )
    total_invalid = base_res.invalid_line_count + curr_res.invalid_line_count
    extra_disclosures: list[str] = [
        "口径声明：仅纳入 confirmed 订单，同期间红冲带符号净额抵减（部分红冲保留剩余有效数量）"
        "并已净额扣减 std_returns 退货明细",
    ]
    if total_invalid > 0:
        neg_p = base_res.neg_price_cnt + curr_res.neg_price_cnt
        neg_q = base_res.neg_qty_cnt + curr_res.neg_qty_cnt
        neg_b = base_res.neg_both_cnt + curr_res.neg_both_cnt
        neg_c = base_res.neg_cost_cnt + curr_res.neg_cost_cnt
        null_qp = base_res.null_qty_or_price_cnt + curr_res.null_qty_or_price_cnt
        both_part = f"，双负 {neg_b} 行" if neg_b > 0 else ""
        extra_disclosures.append(
            f"非法明细分类：负单价 {neg_p} 行（可能为折让/销退未拆单），"
            f"负数量 {neg_q} 行{both_part}，负成本 {neg_c} 行，空值 {null_qp} 行"
        )
    return compute_gross_margin_waterfall(
        base_res.buckets,
        curr_res.buckets,
        split_dimension=dim,
        baseline_period=f"{b1}..{b2}",
        current_period=f"{c1}..{c2}",
        missing_cost_disclosure=disclosure,
        max_missing_cost_sales_ratio=max_missing_cost_sales_ratio,
        cross_period_reversal_count=int(rev_row.cross_cnt or 0),
        cross_period_reversal_cents=int(rev_row.cross_cents or 0),
        unlinked_reversal_count=int(rev_row.unlinked_cnt or 0),
        invalid_line_count=total_invalid,
        unconfirmed_order_count=int(cov_row.unconfirmed_cnt or 0),
        data_coverage_incomplete=coverage_incomplete,
        periods_overlap=overlap,
        extra_disclosures=tuple(extra_disclosures),
    )


def render_waterfall_summary(report: GrossMarginWaterfallReport) -> str:
    """生成纯确定性三因子毛利瀑布摘要（零 assert、精确分格式化、直接通过 Verifier 2.0）。"""
    miss = report.excluded_missing_cost_disclosure
    if (
        not report.computable
        or report.scale_effect_cents is None
        or report.mix_effect_cents is None
        or report.margin_rate_effect_cents is None
    ):
        return (
            f"维度 {report.split_dimension}（基期 {report.baseline_period} 对比"
            f" 本期 {report.current_period}）三因子毛利瀑布已锁定（状态 {report.status}），"
            f"缺有效成本行 {miss.missing_cost_line_count} 行"
            f"（排除销售额 {_fmt_yuan(miss.excluded_sales_cents)} 元），"
            f"跨期红冲 {report.cross_period_reversal_count} 单，"
            f"未关联红冲 {report.unlinked_reversal_count} 单，待核清后重算。"
        )
    return (
        f"维度 {report.split_dimension}（基期 {report.baseline_period} 对比"
        f" 本期 {report.current_period}）："
        f"基期毛利 {_fmt_yuan(report.baseline_gross_margin_cents)} 元，"
        f"本期毛利 {_fmt_yuan(report.current_gross_margin_cents)} 元，"
        f"毛利变动 {_fmt_yuan(report.delta_gross_margin_cents)} 元"
        f"（规模效应 {_fmt_yuan(report.scale_effect_cents)} 元、"
        f"结构效应 {_fmt_yuan(report.mix_effect_cents)} 元、"
        f"毛利率效应 {_fmt_yuan(report.margin_rate_effect_cents)} 元）。"
        f"缺有效成本行 {miss.missing_cost_line_count} 行已单独隔离。"
    )
