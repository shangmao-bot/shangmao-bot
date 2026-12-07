"""唯一流程阈值与特例白名单解析器（单口径，供预警雷达与参谋共享）。

解析顺序严格锁定：
1. 调用受限只读 PG SECURITY DEFINER 函数 `fn_is_process_exception_active` 判定老板签认的特例
   白名单（自动校验 tenant_id 与业务员客户本人有效归属，物理杜绝跨片区枚举探测）；
2. 读取 `ont_concept_params` 中经确认的本公司流程基线（精确作用域优先于 `'ALL'`）；
3. 回退到内置安全默认阈值。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)
ThresholdSource = Literal["process_exception", "company_baseline", "builtin_default"]
_RECOVERABLE_PG_CODES = frozenset({"42883", "42P01", "42501"})  # undefined_fn/table, perm


def _is_recoverable_schema_error(exc: SQLAlchemyError) -> bool:
    orig = getattr(exc, "orig", None)
    code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return str(code or "") in _RECOVERABLE_PG_CODES


@dataclass(frozen=True)
class ResolvedProcessThreshold:
    process_code: str
    scope_type: str
    scope_value: str
    exempted: bool
    threshold_value: Any
    source: ThresholdSource
    evidence_ref: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "process_code": self.process_code,
            "scope_type": self.scope_type,
            "scope_value": self.scope_value,
            "exempted": self.exempted,
            "threshold_value": self.threshold_value,
            "source": self.source,
            "evidence_ref": self.evidence_ref,
        }


def is_process_exception_active(
    session: Session,
    tenant_id: str,
    *,
    process_code: str,
    scope_type: str,
    scope_value: str,
    as_of_date: date | None = None,
    as_known_at: datetime | None = None,
) -> bool:
    """经 PostgreSQL SECURITY DEFINER 布尔函数判定流程特例白名单（对 sales 零枚举）。

    当传入 `as_known_at`（仅管理岗历史复盘/飞轮回测）时启用双时间轴重放，严防未来信息穿越。
    """
    ref_day = as_of_date or date.today()
    if as_known_at is not None:
        from shangmao.ontology.event_store import is_exception_active_bitemporal

        try:
            with session.begin_nested():
                return is_exception_active_bitemporal(
                    session,
                    tenant_id,
                    process_code=process_code,
                    scope_type=scope_type,
                    scope_value=scope_value,
                    business_date=ref_day,
                    as_known_at=as_known_at,
                )
        except SQLAlchemyError as exc:
            if _is_recoverable_schema_error(exc):
                return False
            logger.warning("is_process_exception_active bitemporal DB error: %s", exc)
            raise
    try:
        with session.begin_nested():
            matched = bool(
                session.execute(
                    text(
                        "SELECT fn_is_process_exception_active(:t, :pc, :st, :sv, CAST(:d AS date))"
                    ),
                    {
                        "t": tenant_id,
                        "pc": process_code,
                        "st": scope_type,
                        "sv": scope_value,
                        "d": ref_day.isoformat(),
                    },
                ).scalar_one()
            )
            if matched:
                return True
            if scope_type != "company" or scope_value != "*":
                return bool(
                    session.execute(
                        text(
                            "SELECT fn_is_process_exception_active("
                            " :t, :pc, 'company', '*', CAST(:d AS date))"
                        ),
                        {"t": tenant_id, "pc": process_code, "d": ref_day.isoformat()},
                    ).scalar_one()
                )
            return False
    except SQLAlchemyError as exc:
        if _is_recoverable_schema_error(exc):
            return False
        logger.warning("is_process_exception_active DB error: %s", exc)
        raise


def batch_active_process_exceptions(
    session: Session,
    tenant_id: str,
    targets: list[tuple[str, str, str]],
    *,
    as_of_date: date | None = None,
) -> set[tuple[str, str, str]]:
    """单次 SQL 批量核验一组 (process_code, scope_type, scope_value) 是否命中流程特例白名单。

    消除预警雷达逐条循环调用 `resolve_process_threshold` 的 N+1 数据库往返，
    同时严格复用受限 SECURITY DEFINER 函数 `fn_is_process_exception_active`（保 smb_sales 边界）。
    """
    unique_targets = list(dict.fromkeys(targets))
    if not unique_targets:
        return set()
    ref_day = as_of_date or date.today()
    pcs = [t[0] for t in unique_targets]
    sts = [t[1] for t in unique_targets]
    svs = [t[2] for t in unique_targets]
    try:
        with session.begin_nested():
            rows = session.execute(
                text(
                    """
                    WITH targets AS (
                        SELECT DISTINCT pc, st, sv
                        FROM UNNEST(
                            CAST(:pcs AS text[]),
                            CAST(:sts AS text[]),
                            CAST(:svs AS text[])
                        ) AS u(pc, st, sv)
                    )
                    SELECT t.pc, t.st, t.sv
                    FROM targets t
                    WHERE fn_is_process_exception_active(
                              :tenant_id, t.pc, t.st, t.sv, CAST(:d AS date)
                          )
                       OR (
                           (t.st <> 'company' OR t.sv <> '*')
                           AND fn_is_process_exception_active(
                               :tenant_id, t.pc, 'company', '*', CAST(:d AS date)
                           )
                       )
                    """
                ),
                {
                    "tenant_id": tenant_id,
                    "pcs": pcs,
                    "sts": sts,
                    "svs": svs,
                    "d": ref_day.isoformat(),
                },
            ).all()
            return {(str(r[0]), str(r[1]), str(r[2])) for r in rows}
    except SQLAlchemyError as exc:
        if _is_recoverable_schema_error(exc):
            return set()
        logger.warning("batch_active_process_exceptions DB error: %s", exc)
        raise


def resolve_process_threshold(
    session: Session,
    tenant_id: str,
    *,
    process_code: str,
    scope_type: str = "company",
    scope_value: str = "*",
    param_key: str = "threshold",
    builtin_default: Any = None,
    as_of_date: date | None = None,
    as_known_at: datetime | None = None,
) -> ResolvedProcessThreshold:
    """按 白名单(SECURITY DEFINER/双时间轴) -> 本公司基线(ont_concept_params) -> 内置默认 解析。"""
    if is_process_exception_active(
        session,
        tenant_id,
        process_code=process_code,
        scope_type=scope_type,
        scope_value=scope_value,
        as_of_date=as_of_date,
        as_known_at=as_known_at,
    ):
        return ResolvedProcessThreshold(
            process_code=process_code,
            scope_type=scope_type,
            scope_value=scope_value,
            exempted=True,
            threshold_value=builtin_default,
            source="process_exception",
            evidence_ref=f"process_exception:{process_code}:{scope_type}:{scope_value}",
        )

    concept_key = f"process_baseline:{process_code}"
    exact_scope = f"{scope_type}:{scope_value}"
    # 双时间回测优先重放 ont_events(DEFINE_CONCEPT_PARAM)，避免 ont_concept_params 覆盖写丢失历史
    if as_known_at is not None:
        from shangmao.ontology.event_store import resolve_concept_param_bitemporal

        try:
            with session.begin_nested():
                ev_hit = resolve_concept_param_bitemporal(
                    session,
                    tenant_id,
                    concept_key=concept_key,
                    param_key=param_key,
                    exact_scope=exact_scope,
                    as_known_at=as_known_at,
                )
        except SQLAlchemyError as exc:
            if not _is_recoverable_schema_error(exc):
                logger.warning("resolve_concept_param_bitemporal DB error: %s", exc)
                raise
            ev_hit = None
        if ev_hit is not None:
            sc_hit, val_hit, ref_hit = ev_hit
            return ResolvedProcessThreshold(
                process_code=process_code,
                scope_type=scope_type,
                scope_value=scope_value,
                exempted=False,
                threshold_value=val_hit,
                source="company_baseline",
                evidence_ref=ref_hit or f"ont_events:{concept_key}:{sc_hit}",
            )

    try:
        with session.begin_nested():
            params: dict[str, Any] = {
                "t": tenant_id,
                "ck": concept_key,
                "pk": param_key,
                "exact_sc": exact_scope,
            }
            known_cond = ""
            if as_known_at is not None:
                known_cond = " AND confirmed_at <= :known"
                params["known"] = as_known_at
            rows = session.execute(
                text(
                    "SELECT scope_filter, param_value, evidence_ref"
                    " FROM ont_concept_params"
                    " WHERE tenant_id = :t"
                    "   AND concept_key = :ck"
                    "   AND param_key = :pk"
                    "   AND scope_filter IN (:exact_sc, 'ALL')"
                    f"  {known_cond}"
                ),
                params,
            ).all()
    except SQLAlchemyError as exc:
        if _is_recoverable_schema_error(exc):
            rows = []
        else:
            logger.warning("resolve_process_threshold DB error: %s", exc)
            raise

    if rows:
        # 精确作用域优先于 ALL
        chosen = next((r for r in rows if str(r[0]) == exact_scope), rows[0])
        return ResolvedProcessThreshold(
            process_code=process_code,
            scope_type=scope_type,
            scope_value=scope_value,
            exempted=False,
            threshold_value=chosen[1],
            source="company_baseline",
            evidence_ref=str(chosen[2] or f"ont_concept_params:{concept_key}:{chosen[0]}"),
        )

    return ResolvedProcessThreshold(
        process_code=process_code,
        scope_type=scope_type,
        scope_value=scope_value,
        exempted=False,
        threshold_value=builtin_default,
        source="builtin_default",
        evidence_ref=f"builtin:{process_code}:{param_key}",
    )
