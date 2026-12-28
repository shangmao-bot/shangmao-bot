"""数据自适应经营预警雷达与一键处置闭环引擎（V21-WO-17 / v2.1.12）。

设计原则（响应规模化经销商老板痛点：不拍脑袋配阈值，由底层利润与行为分布自动推导）：
1. 100% 确定性 PostgreSQL SQL 核算，零 LLM 算账，严格在调用者 rls_session 内执行；
2. 五大高价值预警均由企业自身数据分布推导阈值，并附带白话「数据推导依据」与原单电子小票穿透：
   - core_customer_drop：核心利润/销售大户掉单预警（帕累托 80% 贡献盘 × 单店中位复购节拍 × 2）；
   - near_expiry_unsellable：动销测算真临期抢救预警（按近 30 日流速卖不完才报，按压货损失排）；
   - price_inversion_margin_bleed：价格倒挂 / 核心品毛利骤降预警（仅成本可见岗位可见）；
   - expired_dead_stock_writeoff：账面已过期未核销死货隔离提醒；
   - rep_performance_anomaly：团队片区业绩/开单率异动预警（对比团队中位与上期基线）；
3. 严守岗位权限红线：sales 角色绝不接触成本/毛利/估值字段，且仅看本人管辖片区内的客户掉单预警；
4. 一键处置闭环（登记跟进 / 已处理 / 忽略30天 / 永久加白名单 / 撤销恢复）持久化在已有 FORCE RLS 表
   `ont_concept_params` + `ont_entity_attributes` 与审计日志，零额外迁移冲突。
"""

from __future__ import annotations

import hashlib
import json
import re
import statistics
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import (
    COST_VISIBLE_ROLES,
    SCM_COST_ROLES,
    STAFF_ROLE_SET,
    ViewerContext,
)
from shangmao.api.cockpit_queries import (
    CockpitFilters,
    _dim_filter_join_and_where,
    is_likely_internal_account,
    load_alert_excluded_customer_keys,
    make_detail_issuer_url,
    table_has_rows,
)
from shangmao.db.session import rls_session
from shangmao.diagnosis import (
    diagnose_hidden_churn_from_db,
    diagnose_people_supply_from_db,
    evaluate_erp_noise_filter,
    load_active_skill_policy_db,
    record_diagnosis_snapshot_db,
    render_report_for_role,
    submit_diagnosis_feedback_db,
)
from shangmao.diagnosis.flywheel_store import _clamp_decimal
from shangmao.money import round_cents_decimal
from shangmao.ontology.concepts import dead_lot_applies_as_of
from shangmao.ontology.threshold_resolver import (
    batch_active_process_exceptions,
    resolve_process_threshold,
)
from shangmao.reconcile.cost_evidence import (
    COSTED_SALES_LINES_SQL,
    EFF_SALES_LINE_COST_SQL,
    over_returned_source_lines_sql,
    snapshot_effective_unit_cost_sql,
)
from shangmao.telemetry.pilot_metrics import log_event

AlertCategory = Literal[
    "core_customer_drop",
    "near_expiry_unsellable",
    "price_inversion_margin_bleed",
    "expired_dead_stock_writeoff",
    "rep_performance_anomaly",
]
AlertActionKind = Literal[
    "follow_up",
    "resolved",
    "dismissed",
    "whitelist_customer",
    "reopen",
]

_DISPOSITION_CONCEPT_KEY = "alert_radar_disposition"
_DISPOSITION_SCOPE = "ACTIVE"

_CATEGORY_LABELS_ZH: dict[str, str] = {
    "core_customer_drop": "核心利润大户掉单",
    "near_expiry_unsellable": "真临期卖不完抢救",
    "price_inversion_margin_bleed": "价格倒挂与毛利骤降",
    "expired_dead_stock_writeoff": "账面过期死货核销",
    "rep_performance_anomaly": "团队片区掉单异动",
}

_NON_FINANCE_DIAG_LEAK_RE = re.compile(r"毛利|进价|成本|应收|欠款|授信|账期|坏账|赊销")
_RADAR_DEFAULT_DROP_MULTIPLIER = Decimal("2.0")
_RADAR_MAX_ENRICH_STORES = 5

# U06：大户掉单两类月度预估口径标签（分项严格单列，严禁与已实现口径混加）
_IMPACT_LABEL_EST_MONTHLY_GP = "预计月毛利流失"
_IMPACT_LABEL_EST_MONTHLY_SALES = "预计月销流失"


@contextmanager
def _readonly_diag_session(
    session: Session,
    tenant_id: str,
    user_id: str,
    role: str,
) -> Iterator[Session]:
    """确保四层增长诊断始终运行在 PostgreSQL transaction_read_only=on + FORCE RLS 会话中。"""
    mode = str(session.execute(text("SHOW transaction_read_only")).scalar() or "").strip().lower()
    if mode == "on":
        yield session
        return
    bind = session.get_bind()
    eng: Engine = bind if isinstance(bind, Engine) else bind.engine
    with rls_session(tenant_id, user_id, role, engine=eng, read_only=True) as ro_sess:
        yield ro_sess


def _load_radar_drop_policy(session: Session, tenant_id: str) -> tuple[float, str, bool]:
    """读取老板在自学习进化卡签认生效的假流失超期倍数（未校准过时维持原 2.0× 基线）。"""
    try:
        with session.begin_nested():
            pol = load_active_skill_policy_db(session, tenant_id, "apparent_churn_hidden_blocker")
    except (SQLAlchemyError, ValueError, PermissionError):
        return float(_RADAR_DEFAULT_DROP_MULTIPLIER), "1.0.0", False

    if pol.approved_by and "overdue_gap_multiplier" in pol.params:
        eff = _clamp_decimal(
            pol.params.get("overdue_gap_multiplier"),
            default=_RADAR_DEFAULT_DROP_MULTIPLIER,
            lo=Decimal("1.2"),
            hi=Decimal("2.5"),
        )
        return float(eff), pol.version, True

    resolved = resolve_process_threshold(
        session,
        tenant_id,
        process_code="core_customer_drop",
        scope_type="company",
        scope_value="*",
        param_key="overdue_gap_multiplier",
        builtin_default=float(_RADAR_DEFAULT_DROP_MULTIPLIER),
    )
    if resolved.source == "company_baseline" and resolved.threshold_value is not None:
        eff = _clamp_decimal(
            resolved.threshold_value,
            default=_RADAR_DEFAULT_DROP_MULTIPLIER,
            lo=Decimal("1.2"),
            hi=Decimal("2.5"),
        )
        return float(eff), "baseline", True
    return float(_RADAR_DEFAULT_DROP_MULTIPLIER), pol.version, False


def _enrich_drop_alerts_with_growth_diagnosis(
    session: Session,
    viewer: ViewerContext,
    as_of: date,
    active_alerts: list[dict[str, Any]],
    *,
    can_cost: bool,
    max_stores: int = _RADAR_MAX_ENRICH_STORES,
    config_dir: Path | None = None,
) -> None:
    """为排名前 N 的核心大户掉单预警附加四层增长思考初判（严守只读事务与岗位隔离）。"""
    targets = [
        a
        for a in active_alerts
        if a.get("category") == "core_customer_drop" and a.get("entity_key")
    ][:max_stores]
    if not targets:
        return

    diag_role = viewer.role if can_cost else "sales"
    try:
        with _readonly_diag_session(session, viewer.tenant_id, viewer.user_id, viewer.role) as ro_s:
            for item in targets:
                store_ck = str(item["entity_key"])
                try:
                    noise = evaluate_erp_noise_filter(
                        ro_s,
                        viewer.tenant_id,
                        store_canonical_key=store_ck,
                        as_of_date=as_of,
                    )
                    churn_rep = diagnose_hidden_churn_from_db(
                        ro_s,
                        viewer.tenant_id,
                        case_id=f"RADAR-{store_ck[-16:]}",
                        store_canonical_key=store_ck,
                        as_of_date=as_of,
                        role=diag_role,
                        config_dir=config_dir,
                    )
                    churn_view = render_report_for_role(churn_rep, diag_role)

                    primary_view = churn_view
                    dual_summary: dict[str, str] | None = None
                    if can_cost:
                        people_rep = diagnose_people_supply_from_db(
                            ro_s,
                            viewer.tenant_id,
                            case_id=f"RADAR-P-{store_ck[-14:]}",
                            store_canonical_key=store_ck,
                            as_of_date=as_of,
                            role=diag_role,
                        )
                        people_view = render_report_for_role(people_rep, diag_role)
                        if (
                            people_rep.current_judgment.status == "supported"
                            and people_rep.current_judgment.fault_stage
                            in (
                                "ar_pressure_suppression",
                                "assignment_continuity",
                                "rep_portfolio_contrast",
                            )
                        ):
                            primary_view = people_view
                        dp = people_rep.risk_growth_dual_path or churn_rep.risk_growth_dual_path
                        if dp is not None and dp.triggered and dp.defense_path and dp.offense_path:
                            dual_summary = {
                                "defense": dp.defense_path.action_summary,
                                "offense": dp.offense_path.action_summary,
                                "owner_note": "保现金与抢增长存在权衡，请老板拍板权重。",
                            }

                    headline = str(primary_view["current_judgment"]["headline"])
                    alt_lbl = str(primary_view["strongest_alternative"]["label"])
                    act_lbl = str(primary_view["priority_action"]["label"])
                    blind_list = list(primary_view.get("missing_data_blindspots") or [])
                    blind_hint = (
                        str(blind_list[0])
                        if blind_list
                        else (
                            str(noise.external_context_missing[0])
                            if noise.external_context_missing
                            else ""
                        )
                    )
                    noise_note = str(noise.adjusted_baseline_note)
                    peer_note = str(noise.peer_trend_summary or "")

                    if not can_cost:
                        # 纵深防线：非财务岗位绝不允许出现毛利/成本/应收/授信字眼
                        for val in (headline, alt_lbl, act_lbl, blind_hint, noise_note, peer_note):
                            if _NON_FINANCE_DIAG_LEAK_RE.search(val):
                                headline = (
                                    "老店停购原因待核，请先按最低成本核查门店近期进销与拜访记录。"
                                )
                                alt_lbl = "门店周期性波动或外部经营环境变化"
                                act_lbl = "核查最近一笔订单与门店现场经营状态"
                                blind_hint = (
                                    "系统暂缺门店现场陈列与周边环境信息，须人工低成本核实。"
                                )
                                break
                        dual_summary = None

                    local_v31_raw = churn_view.get("local_model_diagnosis")
                    local_v31 = dict(local_v31_raw) if isinstance(local_v31_raw, dict) else None
                    if not can_cost and local_v31 is not None:
                        for lv in (
                            str(local_v31.get("verdict_label_zh") or ""),
                            str(local_v31.get("diagnosis_reason") or ""),
                            str(local_v31.get("lowest_cost_check") or ""),
                        ):
                            if _NON_FINANCE_DIAG_LEAK_RE.search(lv):
                                local_v31 = None
                                break

                    item["growth_diagnosis"] = {
                        "problem_label": ("AI 深度交叉排查" if can_cost else "老店停购原因初判"),
                        "noise_detected": bool(noise.noise_detected),
                        "noise_note": noise_note,
                        "peer_trend_summary": peer_note or None,
                        "primary_skill": str(primary_view["skill_id"]),
                        "policy_version": str(primary_view["skill_version"]),
                        "model_binding": str(
                            churn_view.get("model_binding") or "none_deterministic_default"
                        ),
                        "local_model_v3_1": local_v31,
                        "judgment_status": str(primary_view["current_judgment"]["status"]),
                        "primary_conclusion": headline,
                        "strongest_alternative": alt_lbl,
                        "priority_action": act_lbl,
                        "blindspot_hint": blind_hint,
                        "dual_path_summary": dual_summary,
                    }
                except (LookupError, ValueError, PermissionError, SQLAlchemyError):
                    continue
    except (LookupError, ValueError, PermissionError, SQLAlchemyError):
        return


def _fmt_yuan_zh(cents: int | None) -> str:
    if cents is None:
        return "待核"
    return f"¥{cents / 100:,.2f}"


def _load_dispositions(session: Session, tenant_id: str) -> dict[str, dict[str, Any]]:
    rows = session.execute(
        text(
            "SELECT param_key, param_value, confirmed_by, confirmed_at"
            " FROM ont_concept_params"
            " WHERE tenant_id = :t"
            "   AND concept_key = :ck"
            "   AND scope_filter = :sc"
        ),
        {"t": tenant_id, "ck": _DISPOSITION_CONCEPT_KEY, "sc": _DISPOSITION_SCOPE},
    ).all()
    out: dict[str, dict[str, Any]] = {}
    today_iso = date.today().isoformat()
    for pkey, pval, cby, cat in rows:
        data = dict(pval) if isinstance(pval, dict) else {}
        action = str(data.get("action") or "")
        exp = data.get("expires_at")
        if action == "dismissed" and exp and str(exp)[:10] < today_iso:
            continue
        data.setdefault("updated_by", str(cby or ""))
        if cat is not None and "updated_at" not in data:
            data["updated_at"] = cat.isoformat()
        out[str(pkey)] = data
    return out


def _detect_core_customer_drops(
    session: Session,
    viewer: ViewerContext,
    as_of: date,
    excluded_keys: set[str],
    *,
    can_cost: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """引擎 1：核心利润/销售贡献大户掉单预警（帕累托 80% 贡献盘 × 单店自身复购中位周期）。"""
    hist_start = as_of - timedelta(days=180)
    sales_lines = COSTED_SALES_LINES_SQL if can_cost else "std_sales_order_lines"
    orig_sku_cost_cte = (
        """,
            orig_sku_cost AS MATERIALIZED (
                SELECT p.order_id,
                       l.product_id,
                       SUM(
                           COALESCE(
                               NULLIF(l.cost_amount_cents, 0),
                               l.base_qty * NULLIF(l.unit_cost_cents, 0)
                           )
                       ) / NULLIF(SUM(l.base_qty), 0) AS orig_unit_cost
                FROM prim p
                JOIN {sl} l ON l.order_id = p.order_id
                WHERE NOT l.is_free_gift
                  AND COALESCE(
                      NULLIF(l.cost_amount_cents, 0), NULLIF(l.unit_cost_cents, 0)
                  ) > 0
                GROUP BY p.order_id, l.product_id
            )""".format(sl=sales_lines)
        if can_cost
        else ""
    )
    rev_gp_select = (
        ", COALESCE(SUM(CASE WHEN COALESCE("
        "NULLIF(l.cost_amount_cents, 0), NULLIF(l.unit_cost_cents, 0), osc.orig_unit_cost) > 0"
        " THEN (l.trade_qty * l.trade_unit_price_cents)"
        "      - COALESCE(NULLIF(l.cost_amount_cents, 0),"
        "                 l.base_qty * NULLIF(l.unit_cost_cents, 0),"
        "                 l.base_qty * osc.orig_unit_cost)"
        " ELSE 0 END), 0) AS gp_dec"
        ", COALESCE(SUM(CASE WHEN COALESCE("
        "NULLIF(l.cost_amount_cents, 0), NULLIF(l.unit_cost_cents, 0), osc.orig_unit_cost) > 0"
        " THEN 1 ELSE 0 END), 0) AS cost_line_cnt"
        if can_cost
        else ""
    )
    rev_osc_join = (
        "LEFT JOIN orig_sku_cost osc"
        "  ON osc.order_id = r.original_doc_id AND osc.product_id = l.product_id"
        if can_cost
        else ""
    )
    gp_select = (
        ", COALESCE(SUM(CASE WHEN COALESCE("
        "NULLIF(l.cost_amount_cents, 0), NULLIF(l.unit_cost_cents, 0)) > 0"
        " THEN (l.trade_qty * l.trade_unit_price_cents)"
        "      - COALESCE(NULLIF(l.cost_amount_cents, 0),"
        "                 l.base_qty * NULLIF(l.unit_cost_cents, 0))"
        " ELSE 0 END), 0) AS gp_dec"
        ", COALESCE(SUM(CASE WHEN COALESCE("
        "NULLIF(l.cost_amount_cents, 0), NULLIF(l.unit_cost_cents, 0)) > 0"
        " THEN 1 ELSE 0 END), 0) AS cost_line_cnt"
        if can_cost
        else ""
    )
    cost_net_select = (
        ", pa.gp_dec - COALESCE(ra.gp_dec, 0) AS order_gp_dec"
        ", CASE WHEN pa.cost_line_cnt > 0 THEN 1 ELSE 0 END AS cost_line_cnt"
        if can_cost
        else ""
    )
    gp_agg_select = (
        ", SUM(oa.order_gp_dec) AS total_gp_dec, SUM(oa.cost_line_cnt) AS total_cost_lines"
        if can_cost
        else ""
    )
    rows = (
        session.execute(
            text(
                f"""
            WITH header_rev_ids AS MATERIALIZED (
                SELECT DISTINCT rev0.original_doc_id
                FROM std_sales_orders rev0
                WHERE rev0.tenant_id = :t
                  AND rev0.order_status = 'confirmed'
                  AND COALESCE(rev0.is_reversal, FALSE) = TRUE
                  AND rev0.original_doc_id IS NOT NULL
                  AND rev0.business_date <= :as_of
                  AND NOT EXISTS (
                      SELECT 1 FROM std_sales_order_lines rl0
                      WHERE rl0.order_id = rev0.order_id
                  )
            ),
            prim AS MATERIALIZED (
                SELECT o.order_id,
                       o.doc_no,
                       o.business_date AS bdate,
                       o.route_name,
                       v.canonical_key,
                       v.name AS customer_name
                FROM std_sales_orders o
                JOIN v_canonical_customers v
                  ON v.tenant_id = o.tenant_id
                 AND v.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                LEFT JOIN header_rev_ids hri
                  ON hri.original_doc_id = o.order_id
                WHERE o.tenant_id = :t
                  AND o.order_status = 'confirmed'
                  AND COALESCE(o.is_reversal, FALSE) = FALSE
                  AND o.business_date BETWEEN :hs AND :as_of
                  AND v.customer_role = 'terminal'
                  AND hri.original_doc_id IS NULL
            ),
            rev AS MATERIALIZED (
                SELECT o.order_id, o.original_doc_id
                FROM std_sales_orders o
                WHERE o.tenant_id = :t
                  AND o.order_status = 'confirmed'
                  AND COALESCE(o.is_reversal, FALSE) = TRUE
                  AND o.original_doc_id IS NOT NULL
                  AND o.business_date <= :as_of
            ),
            prim_agg AS MATERIALIZED (
                SELECT p.order_id,
                       p.doc_no,
                       p.bdate,
                       p.route_name,
                       p.canonical_key,
                       p.customer_name,
                       COALESCE(SUM(l.trade_qty * l.trade_unit_price_cents), 0) AS sales_dec,
                       COALESCE(SUM(l.base_qty), 0) AS qty_dec
                       {gp_select}
                FROM prim p
                JOIN {sales_lines} l ON l.order_id = p.order_id
                WHERE NOT l.is_free_gift
                GROUP BY p.order_id, p.doc_no, p.bdate, p.route_name,
                         p.canonical_key, p.customer_name
            ){orig_sku_cost_cte},
            rev_agg AS MATERIALIZED (
                SELECT r.original_doc_id AS order_id,
                       COALESCE(SUM(l.trade_qty * l.trade_unit_price_cents), 0) AS sales_dec,
                       COALESCE(SUM(l.base_qty), 0) AS qty_dec
                       {rev_gp_select}
                FROM rev r
                JOIN {sales_lines} l ON l.order_id = r.order_id
                {rev_osc_join}
                WHERE NOT l.is_free_gift
                GROUP BY r.original_doc_id
            ),
            order_net AS (
                SELECT pa.order_id,
                       pa.doc_no,
                       pa.bdate,
                       pa.route_name,
                       pa.canonical_key,
                       pa.customer_name,
                       pa.sales_dec - COALESCE(ra.sales_dec, 0) AS order_sales_dec,
                       pa.qty_dec - COALESCE(ra.qty_dec, 0) AS net_qty
                       {cost_net_select}
                FROM prim_agg pa
                LEFT JOIN rev_agg ra ON ra.order_id = pa.order_id
            ),
            order_agg AS MATERIALIZED (
                SELECT * FROM order_net
                WHERE order_sales_dec > 0 OR net_qty > 0
            ),
            cust_day_gaps AS (
                SELECT canonical_key,
                       bdate,
                       (bdate - LAG(bdate) OVER (
                           PARTITION BY canonical_key ORDER BY bdate
                       )) AS gap_days
                FROM (
                    SELECT DISTINCT canonical_key, bdate FROM order_agg
                ) d
            ),
            gap_stats AS MATERIALIZED (
                SELECT canonical_key,
                       PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY gap_days) AS med_gap
                FROM cust_day_gaps
                WHERE gap_days IS NOT NULL AND gap_days > 0
                GROUP BY canonical_key
            ),
            cust_summary AS MATERIALIZED (
                SELECT oa.canonical_key,
                       MAX(oa.customer_name) AS customer_name,
                       MIN(oa.bdate) AS first_date,
                       MAX(oa.bdate) AS last_date,
                       COUNT(DISTINCT oa.order_id) AS order_cnt,
                       SUM(oa.order_sales_dec) AS total_sales_dec,
                       (ARRAY_AGG(oa.doc_no ORDER BY oa.bdate DESC, oa.order_id DESC))[1]
                         AS last_doc_no,
                       (ARRAY_AGG(oa.route_name ORDER BY oa.bdate DESC, oa.order_id DESC)
                        FILTER (WHERE NULLIF(TRIM(COALESCE(oa.route_name, '')), '') IS NOT NULL))[1]
                         AS latest_route
                       {gp_agg_select}
                FROM order_agg oa
                GROUP BY oa.canonical_key
            )
            SELECT cs.*, gs.med_gap
            FROM cust_summary cs
            LEFT JOIN gap_stats gs ON gs.canonical_key = cs.canonical_key
            WHERE cs.total_sales_dec > 0
            """
            ),
            {"t": viewer.tenant_id, "hs": hist_start, "as_of": as_of},
        )
        .mappings()
        .all()
    )

    if not rows:
        return [], {
            "basis": "暂无足够交易记录",
            "pareto_core_stores": 0,
            "company_median_reorder_days": None,
            "company_p75_reorder_days": None,
            "excluded_internal_count": 0,
        }

    # 拉取门店负责业务员（单次轻量查询，受 RLS 保护）
    rep_rows = session.execute(
        text(
            """
            SELECT v.canonical_key,
                   STRING_AGG(DISTINCT a.rep_user_id, ' / ' ORDER BY a.rep_user_id) AS reps
            FROM std_assignments a
            JOIN v_canonical_customers v
              ON v.tenant_id = a.tenant_id
             AND v.customer_id = a.customer_id
            WHERE a.tenant_id = :t
              AND a.valid_to IS NULL
            GROUP BY v.canonical_key
            """
        ),
        {"t": viewer.tenant_id},
    ).all()
    rep_map = {str(r[0]): str(r[1]) for r in rep_rows if r[1]}

    # 剔除内部/业务员/测试账号与老板白名单
    clean_rows: list[dict[str, Any]] = []
    excluded_internal = 0
    for r in rows:
        ck = str(r["canonical_key"])
        cname = str(r["customer_name"] or "")
        if is_likely_internal_account(cname) or ck in excluded_keys or cname in excluded_keys:
            excluded_internal += 1
            continue
        sales_c = round_cents_decimal(Decimal(str(r["total_sales_dec"] or 0)))
        gp_c: int | None = None
        if can_cost and int(r.get("total_cost_lines") or 0) > 0:
            gp_c = round_cents_decimal(Decimal(str(r.get("total_gp_dec") or 0)))
        clean_rows.append(
            {
                "canonical_key": ck,
                "customer_name": cname,
                "first_date": r["first_date"],
                "last_date": r["last_date"],
                "order_cnt": int(r["order_cnt"] or 0),
                "sales_cents": sales_c,
                "gp_cents": gp_c,
                "last_doc_no": str(r["last_doc_no"] or ""),
                "route_name": str(r["latest_route"] or "").strip() or "未分配区域",
                "rep_name": rep_map.get(ck) or "",
                "med_gap": float(r["med_gap"]) if r["med_gap"] is not None else None,
            }
        )

    if not clean_rows:
        return [], {
            "basis": "已自动剔除内部/测试账号，暂无外部核心终端记录",
            "pareto_core_stores": 0,
            "company_median_reorder_days": None,
            "company_p75_reorder_days": None,
            "excluded_internal_count": excluded_internal,
        }

    # 判断按「毛利贡献」还是「净销贡献」划分帕累托 80% 核心盘
    use_profit_basis = bool(
        can_cost
        and sum(1 for x in clean_rows if (x["gp_cents"] or 0) > 0) >= max(1, len(clean_rows) // 3)
    )
    metric_key = "gp_cents" if use_profit_basis else "sales_cents"
    clean_rows.sort(key=lambda x: -(int(x[metric_key] or 0)))
    total_metric = sum(max(0, int(x[metric_key] or 0)) for x in clean_rows)

    # 核算公司整体复购间隔分布（P50 / P75），无需人工拍脑袋填“30天”
    all_gaps = sorted(float(x["med_gap"]) for x in clean_rows if x["med_gap"] is not None)
    company_p50 = round(statistics.median(all_gaps), 1) if all_gaps else 14.0
    p75_idx = min(len(all_gaps) - 1, int(len(all_gaps) * 0.75)) if all_gaps else 0
    company_p75 = round(all_gaps[p75_idx], 1) if all_gaps else 21.0
    eff_mult, policy_ver, policy_calibrated = _load_radar_drop_policy(session, viewer.tenant_id)

    # 划定帕累托前 80% 贡献盘（小样本至少保留前 5 名）
    core_rows: list[dict[str, Any]] = []
    cum = 0
    for rank, x in enumerate(clean_rows, 1):
        val = max(0, int(x[metric_key] or 0))
        cum += val
        x["contrib_rank"] = rank
        x["contrib_pct"] = round((val / total_metric) * 100, 2) if total_metric > 0 else 0.0
        x["cum_contrib_pct"] = round((cum / total_metric) * 100, 2) if total_metric > 0 else 0.0
        if x["cum_contrib_pct"] <= 80.0 or rank <= 5:
            core_rows.append(x)

    # 数据窗口跨度（月），用于把历史贡献折算成“预计每月流失影响额”
    global_first = min(x["first_date"] for x in clean_rows)
    span_days = max(14, (as_of - global_first).days + 1)
    span_months = Decimal(span_days) / Decimal(30)

    alerts: list[dict[str, Any]] = []
    for x in core_rows:
        # 至少历史复购 2 单才算稳定老客（偶发一次性采购不误报）
        if x["order_cnt"] < 2:
            continue
        days_since = (as_of - x["last_date"]).days
        if days_since <= 0 or days_since > 150:
            continue
        own_gap = x["med_gap"] if x["med_gap"] is not None else company_p50
        # 优先采用老板在自学习进化卡签认生效的假流失超期倍数（未校准过时维持默认 2.0×）
        derived_threshold = max(
            10,
            round(own_gap * eff_mult),
            round(company_p50 + 7.0),
        )
        if days_since <= derived_threshold:
            continue

        monthly_sales_c = round_cents_decimal(Decimal(x["sales_cents"]) / span_months)
        if use_profit_basis and x["gp_cents"] is not None and x["gp_cents"] > 0:
            impact_c = round_cents_decimal(Decimal(x["gp_cents"]) / span_months)
            impact_lbl = _IMPACT_LABEL_EST_MONTHLY_GP
            contrib_desc = (
                f"近 {span_days} 天贡献毛利 {_fmt_yuan_zh(x['gp_cents'])}"
                f"（采买 {_fmt_yuan_zh(x['sales_cents'])}，共 {x['order_cnt']} 单）"
            )
            tier_desc = "公司前 80% 核心毛利盘"
        else:
            impact_c = monthly_sales_c
            impact_lbl = _IMPACT_LABEL_EST_MONTHLY_SALES
            contrib_desc = (
                f"近 {span_days} 天累计采买 {_fmt_yuan_zh(x['sales_cents'])}"
                f"（共 {x['order_cnt']} 单）"
            )
            tier_desc = "公司前 80% 核心销售盘"

        ratio_x = round(days_since / max(1.0, own_gap), 1)
        severity = (
            "critical"
            if (x["contrib_rank"] <= max(20, len(core_rows) // 5) or ratio_x >= 3.5)
            else "high"
        )
        rep_target = f"负责业务员「{x['rep_name']}」" if x["rep_name"] else "片区主管"
        doc_no = x["last_doc_no"]
        alert_item: dict[str, Any] = {
            "alert_key": f"core_drop:customer:{x['canonical_key']}",
            "category": "core_customer_drop",
            "category_label": _CATEGORY_LABELS_ZH["core_customer_drop"],
            "severity": severity,
            "entity_type": "customer",
            "entity_key": x["canonical_key"],
            "entity_name": x["customer_name"],
            "route_name": x["route_name"],
            "owner_hint": x["rep_name"] or "待分配业务员",
            "title": f"核心大户「{x['customer_name']}」已连续 {days_since} 天未下单",
            "impact_cents": impact_c,
            "impact_label": impact_lbl,
            "derivation_note": (
                f"数据自动推导：该店属{tier_desc}（排名第 {x['contrib_rank']}），"
                f"{contrib_desc}；该店自身正常每 {own_gap:.0f} 天进货 1 次"
                f"（公司中位 {company_p50:.0f} 天），现已停单 {days_since} 天"
                f"（达自身节拍 {ratio_x} 倍，超过自动阈值 {derived_threshold} 天）。"
            ),
            "suggested_action": (
                f"建议立即提醒{rep_target}"
                "核实停单原因（竞品切入/账期纠纷/缺货/闭店），先点原单核对上次拿货品项。"
            ),
            "last_order_date": x["last_date"].isoformat(),
            "days_since_last": days_since,
            "own_median_cycle_days": round(own_gap, 1),
            "derived_threshold_days": derived_threshold,
            "doc_no": doc_no or None,
            "detail_url": (
                make_detail_issuer_url(f"sales_order:{doc_no}", is_demo=viewer.is_demo)
                if doc_no
                else None
            ),
            "target_tab": "operations",
            "can_whitelist": viewer.role in STAFF_ROLE_SET,
        }
        alerts.append(alert_item)

    alerts.sort(key=lambda a: (-int(a["impact_cents"] or 0), -int(a["days_since_last"] or 0)))
    meta = {
        "basis": "毛利贡献前 80% 核心盘" if use_profit_basis else "净销贡献前 80% 核心盘",
        "pareto_core_stores": len(core_rows),
        "total_active_stores": len(clean_rows),
        "company_median_reorder_days": company_p50,
        "company_p75_reorder_days": company_p75,
        "excluded_internal_count": excluded_internal,
        "overdue_gap_multiplier": eff_mult,
        "policy_version": policy_ver,
        "policy_calibrated": policy_calibrated,
    }
    return alerts[:40], meta


def _detect_near_expiry_unsellable(
    session: Session,
    viewer: ViewerContext,
    as_of: date,
    *,
    can_scm_cost: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """引擎 2：动销测算真临期抢救预警（仅对到期前按当前日销卖不完的批次报警）。"""
    horizon_date = as_of + timedelta(days=120)
    win_start = as_of - timedelta(days=29)
    snap_cost_expr = snapshot_effective_unit_cost_sql("ls", "p", "lot")
    cost_col = f", {snap_cost_expr} AS unit_cost_cents" if can_scm_cost else ""
    rows = (
        session.execute(
            text(
                f"""
            WITH latest_snap AS (
                SELECT DISTINCT ON (s.warehouse_id, s.product_id)
                       s.warehouse_id, s.product_id, s.snapshot_date,
                       s.on_hand, s.available, s.expiry_date, s.expiry_lots,
                       s.cost_source, s.book_value_cents, s.unit_cost_cents
                FROM std_inventory_snapshots s
                WHERE s.tenant_id = :t
                  AND s.snapshot_date <= :as_of
                  AND (s.retired_on IS NULL OR s.retired_on > :as_of)
                ORDER BY s.warehouse_id, s.product_id, s.snapshot_date DESC
            ),
            lots AS (
                SELECT w.name AS warehouse_name,
                       p.product_id,
                       p.sku,
                       p.name AS product_name,
                       p.base_category,
                       CASE WHEN ls.expiry_lots IS NULL THEN ls.available
                            WHEN lot.on_hand > 0 THEN lot.available END AS available,
                       CASE WHEN ls.expiry_lots IS NULL THEN ls.expiry_date
                            ELSE lot.expiry_date END AS expiry_date
                       {cost_col}
                FROM latest_snap ls
                LEFT JOIN LATERAL jsonb_to_recordset(ls.expiry_lots)
                    AS lot(on_hand numeric, available numeric, expiry_date date,
                           unit_cost_cents bigint) ON TRUE
                JOIN std_warehouses w ON w.warehouse_id = ls.warehouse_id
                JOIN std_products p ON p.product_id = ls.product_id
                WHERE w.is_sellable
            ),
            cand AS (
                SELECT * FROM lots WHERE available > 0 AND expiry_date BETWEEN :as_of AND :horizon
            ),
            vel AS (
                SELECT l.product_id,
                       COALESCE(SUM(
                           (CASE WHEN o.is_reversal THEN -1 ELSE 1 END) * l.base_qty
                       ), 0) AS qty_30d
                FROM std_sales_orders o
                JOIN std_sales_order_lines l ON l.order_id = o.order_id
                WHERE o.tenant_id = :t
                  AND o.order_status = 'confirmed'
                  AND o.business_date BETWEEN :ws AND :as_of
                  AND NOT l.is_free_gift
                  AND l.product_id IN (SELECT product_id FROM cand)
                GROUP BY l.product_id
            )
            SELECT c.*, COALESCE(v.qty_30d, 0) AS qty_30d
            FROM cand c
            LEFT JOIN vel v ON v.product_id = c.product_id
            """
            ),
            {"t": viewer.tenant_id, "as_of": as_of, "horizon": horizon_date, "ws": win_start},
        )
        .mappings()
        .all()
    )

    alerts: list[dict[str, Any]] = []
    skipped_fast_movers = 0
    for r in rows:
        avail = Decimal(str(r["available"] or 0))
        if avail <= Decimal(0):
            continue
        exp_d: date = r["expiry_date"]
        days_left = max(1, (exp_d - as_of).days)
        qty_30d = max(Decimal(0), Decimal(str(r["qty_30d"] or 0)))
        daily_vel = qty_30d / Decimal(30)
        projected_sell = daily_vel * Decimal(days_left)
        unsellable = avail - projected_sell
        if unsellable <= Decimal("0.5"):
            # 当前动销流速在到期前可以自然卖完 -> 绝不误报！
            skipped_fast_movers += 1
            continue
        unsellable_ratio = float(unsellable / avail)
        # 90~120 天窗口仅在滞留比例 >= 50% 时提前预警；<= 90 天只要卖不完即预警
        if days_left > 90 and unsellable_ratio < 0.5:
            continue

        impact_c: int | None = None
        impact_lbl = "预计到期压货损失"
        if can_scm_cost and r.get("unit_cost_cents") is not None:
            uc_dec = Decimal(str(r["unit_cost_cents"]))
            if uc_dec > 0:
                impact_c = round_cents_decimal(unsellable * uc_dec)
        if impact_c is None:
            impact_lbl = "预计到期滞留量"

        severity = (
            "critical"
            if (days_left <= 30 or (impact_c is not None and impact_c >= 300000))
            else "high"
            if days_left <= 60
            else "medium"
        )
        wh = str(r["warehouse_name"])
        sku = str(r["sku"])
        pname = str(r["product_name"] or sku)
        vel_desc = (
            f"按近 30 天实际日均动销 {daily_vel:.1f} 件/天，"
            f"到期前最多自然售出 {projected_sell:.0f} 件"
            if daily_vel > 0
            else "近 30 天动销为 0（滞销状态）"
        )
        loss_tail = f"，潜在报损货值约 {_fmt_yuan_zh(impact_c)}" if impact_c is not None else ""
        alerts.append(
            {
                "alert_key": f"near_expiry:{wh}:{sku}",
                "category": "near_expiry_unsellable",
                "category_label": _CATEGORY_LABELS_ZH["near_expiry_unsellable"],
                "severity": severity,
                "entity_type": "product",
                "entity_key": sku,
                "entity_name": pname,
                "route_name": wh,
                "owner_hint": "采购 / 仓配 / 销售主管",
                "title": f"「{pname}」剩 {days_left} 天到期，预计 {unsellable:.0f} 件卖不完",
                "impact_cents": impact_c,
                "impact_label": impact_lbl,
                "unsellable_qty": round(float(unsellable), 1),
                "available_qty": round(float(avail), 1),
                "daily_velocity": round(float(daily_vel), 2),
                "days_to_expiry": days_left,
                "expiry_date": exp_d.isoformat(),
                "derivation_note": (
                    f"数据自动推导：仓库「{wh}」真实到期日 {exp_d.isoformat()}"
                    f"（剩 {days_left} 天），当前可售 {avail:.0f} 件；{vel_desc}，"
                    f"预计到期将滞留 {unsellable:.0f} 件"
                    f"（占库存 {unsellable_ratio * 100:.0f}%{loss_tail}）。"
                ),
                "suggested_action": (
                    "建议立即启动特价搭赠、捆绑清货或优先调拨给高频大店消化，避免过期后全额报损。"
                ),
                "doc_no": None,
                "detail_url": None,
                "target_tab": "procurement",
                "can_whitelist": False,
            }
        )

    alerts.sort(
        key=lambda a: (
            -(int(a["impact_cents"] or 0)),
            -float(a.get("unsellable_qty") or 0),
            int(a.get("days_to_expiry") or 999),
        )
    )
    return alerts[:30], {
        "evaluated_batches": len(rows),
        "filtered_fast_movers": skipped_fast_movers,
    }


def query_gift_margin(
    session: Session, viewer: ViewerContext, filters: CockpitFilters, *, page: int
) -> dict[str, Any] | None:
    """仅雷达页展示的整单含赠毛利，不进入倒挂损失、处置或推送。"""
    if viewer.role not in COST_VISIBLE_ROLES or filters.warehouse:
        # 销售行没有仓库归属，不能把全公司数据当成单仓结果。
        return None
    page_size = 50
    dim_join, dim_where = _dim_filter_join_and_where(
        filters, "COALESCE(o.delivery_store_id, o.billing_customer_id)", "o.business_date"
    )
    # dealer_bundle 的 auto_fetch 批次按零价推断赠品，无法区分陈列和兑奖。
    # 单据有任何未核成本、未标用途的零价行、已确认红冲，整张不参加。
    # SKU 和品类只选单，不能先裁掉同单其他行再计算整单毛利。
    rows = (
        session.execute(
            text(f"""
        WITH over_ret AS MATERIALIZED {over_returned_source_lines_sql()},
        lines AS (
            SELECT o.order_id, o.doc_no, o.business_date,
                   COALESCE(o.delivery_store_id, o.billing_customer_id) AS customer_id,
                   l.is_free_gift, l.trade_qty * l.trade_unit_price_cents AS amount,
                   CASE WHEN l.trade_qty > 0 AND l.base_qty > 0
                             AND l.cost_amount_cents IS DISTINCT FROM 0
                             AND l.line_id NOT IN (SELECT source_line_id FROM over_ret)
                        THEN {EFF_SALES_LINE_COST_SQL} END AS cost,
                   (CAST(:sku AS text) IS NULL OR p.sku = :sku)
                     AND (CAST(:cat AS text) IS NULL OR p.base_category = :cat) AS in_scope
            FROM std_sales_orders o
            JOIN sync_batches b ON b.batch_id=o.batch_id AND b.tenant_id=o.tenant_id
            JOIN {COSTED_SALES_LINES_SQL} l ON l.order_id=o.order_id AND l.tenant_id=o.tenant_id
            JOIN std_products p ON p.product_id=l.product_id AND p.tenant_id=o.tenant_id
            {dim_join}
            WHERE o.tenant_id=:t AND o.business_date>=:ps AND o.business_date<:pe
              AND o.order_status='confirmed' AND NOT o.is_reversal
              AND NOT starts_with(b.exporter_name, 'auto_fetch:')
              {dim_where}
              AND NOT EXISTS (
                  SELECT 1 FROM std_sales_orders rev
                  WHERE rev.tenant_id=o.tenant_id AND rev.original_doc_id=o.order_id
                    AND rev.is_reversal AND rev.order_status='confirmed' AND rev.business_date<:pe
              )
        ), orders AS (
            SELECT order_id, doc_no, business_date, customer_id,
                   ROUND(SUM(amount))::bigint AS sales_cents,
                   ROUND(SUM(cost) FILTER (WHERE NOT is_free_gift))::bigint AS paid_cost_cents,
                   ROUND(SUM(cost) FILTER (WHERE is_free_gift))::bigint AS gift_cost_cents
            FROM lines
            GROUP BY order_id, doc_no, business_date, customer_id
            HAVING BOOL_OR(in_scope) AND BOOL_OR(is_free_gift) AND BOOL_OR(NOT is_free_gift)
               AND BOOL_AND((cost > 0 AND CASE WHEN is_free_gift THEN amount=0
                                               ELSE amount>=cost END) IS TRUE)
        ), hits AS MATERIALIZED (
            SELECT *, sales_cents - paid_cost_cents - gift_cost_cents AS margin_cents
            FROM orders
            WHERE sales_cents >= paid_cost_cents AND sales_cents < paid_cost_cents + gift_cost_cents
        ), totals AS (
            SELECT COUNT(*) AS order_count, COUNT(DISTINCT customer_id) AS customer_count,
                   SUM(sales_cents - paid_cost_cents) AS paid_margin_cents,
                   SUM(gift_cost_cents) AS total_gift, SUM(margin_cents) AS total_margin
            FROM hits
        )
        SELECT t.*, h.*, c.name AS customer_name
        FROM totals t LEFT JOIN (
            SELECT * FROM hits ORDER BY margin_cents, business_date, doc_no
            LIMIT :limit OFFSET :offset
        ) h ON TRUE
        LEFT JOIN std_customers c ON c.tenant_id=:t AND c.customer_id=h.customer_id
        WHERE t.order_count > 0
        ORDER BY h.margin_cents, h.business_date, h.doc_no
        """),
            {
                "t": viewer.tenant_id,
                "ps": filters.period_start,
                "pe": filters.period_end,
                "dk": filters.dim_key,
                "dnode": filters.dim_node,
                "as_of": filters.as_of_date,
                "skey": filters.store_key,
                "sku": filters.sku,
                "cat": filters.category,
                "limit": page_size,
                "offset": (page - 1) * page_size,
            },
        )
        .mappings()
        .all()
    )
    if not rows:
        return None
    total = rows[0]
    return {
        "order_count": total["order_count"],
        "customer_count": total["customer_count"],
        "paid_margin_cents": int(total["paid_margin_cents"]),
        "gift_cost_cents": int(total["total_gift"]),
        "margin_cents": int(total["total_margin"]),
        "page": page,
        "page_size": page_size,
        "orders": [
            {
                "doc_no": r["doc_no"],
                "business_date": r["business_date"].isoformat(),
                "customer_name": r["customer_name"],
                "sales_cents": r["sales_cents"],
                "paid_cost_cents": r["paid_cost_cents"],
                "gift_cost_cents": r["gift_cost_cents"],
                "margin_cents": r["margin_cents"],
                "detail_url": make_detail_issuer_url(
                    f"sales_order:{r['doc_no']}", is_demo=viewer.is_demo
                ),
            }
            for r in rows
            if r["doc_no"] is not None
        ],
    }


def _detect_price_inversion_and_margin_bleed(
    session: Session,
    viewer: ViewerContext,
    filters: CockpitFilters,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """引擎 3：真实价格倒挂（赔钱卖货）+ 核心品毛利率骤降预警（严格仅 COST_VISIBLE_ROLES）。

    U09/U10：倒挂预警 key 绑定本期已确认订单行证据批次摘要（同批查询摘要稳定，
    证据变化即新批次，旧「已处理」存档不会压掉新证据批次）；本期已确认红冲按行
    冲抵原倒挂（净额核算），待确认与期间外红冲因不满足期间/状态条件不参与冲抵。
    """
    ps = date.fromisoformat(filters.period_start)
    pe = date.fromisoformat(filters.period_end)
    period_days = max(1, (pe - ps).days)
    prior_start = ps - timedelta(days=period_days)

    # 3A: 真实价格倒挂（成交额 < 进价成本额；期间内已确认红冲按行负向冲抵）
    inv_rows = (
        session.execute(
            text(
                f"""
            WITH per_order AS (
                SELECT p.sku, p.name AS product_name, p.base_category,
                       CASE WHEN o.is_reversal THEN o.original_doc_id ELSE o.order_id END AS oid,
                       SUM((CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                           * l.trade_qty * l.trade_unit_price_cents) AS sales,
                       SUM((CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                           * COALESCE(NULLIF(l.cost_amount_cents, 0),
                                      l.base_qty * NULLIF(l.unit_cost_cents, 0))) AS cost,
                       SUM(COALESCE(NULLIF(l.cost_amount_cents, 0),
                                    l.base_qty * NULLIF(l.unit_cost_cents, 0))
                           - l.trade_qty * l.trade_unit_price_cents)
                           FILTER (WHERE o.is_reversal) AS offset_amt,
                       COUNT(DISTINCT o.order_id) AS evidence_orders,
                       STRING_AGG(l.line_id::text, ',' ORDER BY l.line_id) AS lines
                FROM std_sales_orders o
                JOIN {COSTED_SALES_LINES_SQL} l ON l.order_id = o.order_id
                JOIN std_products p ON p.product_id = l.product_id
                WHERE o.tenant_id = :t AND o.order_status = 'confirmed'
                  AND o.business_date >= :ps AND o.business_date < :pe
                  AND NOT l.is_free_gift
                  AND COALESCE(NULLIF(l.cost_amount_cents, 0),
                               NULLIF(l.unit_cost_cents, 0)) > 0
                  AND l.trade_qty * l.trade_unit_price_cents
                      < COALESCE(NULLIF(l.cost_amount_cents, 0),
                                 l.base_qty * NULLIF(l.unit_cost_cents, 0))
                GROUP BY p.sku, p.name, p.base_category, oid
                HAVING BOOL_OR(NOT o.is_reversal)
            )
            SELECT i.sku, i.product_name, i.base_category, COUNT(*) AS order_cnt,
                   SUM(i.evidence_orders) AS evidence_orders,
                   SUM(i.sales) AS sales_dec, SUM(i.cost) AS cost_dec,
                   SUM(i.cost - i.sales) AS loss_dec, SUM(i.offset_amt) AS offset_dec,
                   (ARRAY_AGG(o.doc_no ORDER BY i.cost - i.sales DESC, i.oid))[1] AS worst_doc_no,
                   (ARRAY_AGG(c.name ORDER BY i.cost - i.sales DESC, i.oid))[1] AS worst_customer,
                   STRING_AGG(i.lines, ';' ORDER BY i.oid) AS evidence_lines
            FROM per_order i
            JOIN std_sales_orders o ON o.order_id = i.oid
            JOIN std_customers c
              ON c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
            WHERE i.cost > i.sales
            GROUP BY i.sku, i.product_name, i.base_category
            HAVING SUM(i.cost - i.sales) >= 5000
            ORDER BY loss_dec DESC
            LIMIT 25
            """
            ),
            {"t": viewer.tenant_id, "ps": ps, "pe": pe},
        )
        .mappings()
        .all()
    )

    alerts: list[dict[str, Any]] = []
    seen_skus: set[str] = set()
    for r in inv_rows:
        sku = str(r["sku"])
        seen_skus.add(sku)
        pname = str(r["product_name"] or sku)
        loss_c = round_cents_decimal(Decimal(str(r["loss_dec"] or 0)))
        sales_c = round_cents_decimal(Decimal(str(r["sales_dec"] or 0)))
        cost_c = round_cents_decimal(Decimal(str(r["cost_dec"] or 0)))
        offset_c = round_cents_decimal(Decimal(str(r.get("offset_dec") or 0)))
        ocnt = int(r["order_cnt"] or 0)
        wdoc = str(r["worst_doc_no"] or "")
        wcust = str(r["worst_customer"] or "")
        margin_pct = round(((sales_c - cost_c) / sales_c) * 100, 1) if sales_c > 0 else -100.0
        # 同一批亏损行复查保持处理状态，新行或冲销改变证据后重新提示。
        evidence_digest = hashlib.sha256(r["evidence_lines"].encode()).hexdigest()[:12]
        alert_key = f"price_inversion:{sku[:120]}:{evidence_digest}"
        offset_tail = (
            f"；期间内已确认红冲已按行冲抵 {_fmt_yuan_zh(offset_c)}" if offset_c > 0 else ""
        )
        alerts.append(
            {
                "alert_key": alert_key,
                "category": "price_inversion_margin_bleed",
                "category_label": _CATEGORY_LABELS_ZH["price_inversion_margin_bleed"],
                "severity": "critical" if loss_c >= 50000 else "high",
                "entity_type": "product",
                "entity_key": sku,
                "entity_name": pname,
                "route_name": str(r["base_category"] or "未分类"),
                "owner_hint": "财务 / 业务主管",
                "title": f"「{pname}」出现价格倒挂，{ocnt} 笔订单净亏损 {_fmt_yuan_zh(loss_c)}",
                "impact_cents": loss_c,
                "impact_label": "期间倒挂净亏损",
                "derivation_note": (
                    f"数据自动推导：本期共有 {ocnt} 笔已确认销售单成交价低于记账进价，"
                    f"冲抵红冲后净成交 {_fmt_yuan_zh(sales_c)}、净成本 {_fmt_yuan_zh(cost_c)}"
                    f"（倒挂毛利率 {margin_pct:.1f}%），最大一笔发生在「{wcust}」"
                    f"{offset_tail}。"
                ),
                "suggested_action": (
                    "点右侧原单核查是否为特批清货、赠品误录成低价，还是业务员越权低价放货或进价录入错误。"
                ),
                "evidence_order_count": int(r["evidence_orders"]),
                "reversal_offset_cents": offset_c,
                "doc_no": wdoc or None,
                "detail_url": (
                    make_detail_issuer_url(f"sales_order:{wdoc}", is_demo=viewer.is_demo)
                    if wdoc
                    else None
                ),
                "target_tab": "finance",
                "can_whitelist": False,
            }
        )

    # 3B: 核心品毛利率环比骤降（单次扫描条件聚合，避免冷库未 ANALYZE 时双 CTE 重复扫表超时）
    drop_rows = (
        session.execute(
            text(
                f"""
            SELECT p.sku,
                   p.name AS product_name,
                   p.base_category,
                   COALESCE(SUM((CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                       * l.trade_qty * l.trade_unit_price_cents)
                       FILTER (WHERE o.business_date >= :ps), 0) AS cur_sales,
                   COALESCE(SUM((CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                       * COALESCE(NULLIF(l.cost_amount_cents, 0),
                                  l.base_qty * NULLIF(l.unit_cost_cents, 0)))
                       FILTER (WHERE o.business_date >= :ps), 0) AS cur_cost,
                   COALESCE(SUM((CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                       * l.trade_qty * l.trade_unit_price_cents)
                       FILTER (WHERE o.business_date < :ps), 0) AS prev_sales,
                   COALESCE(SUM((CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                       * COALESCE(NULLIF(l.cost_amount_cents, 0),
                                  l.base_qty * NULLIF(l.unit_cost_cents, 0)))
                       FILTER (WHERE o.business_date < :ps), 0) AS prev_cost
            FROM std_sales_orders o
            JOIN {COSTED_SALES_LINES_SQL} l
              ON l.tenant_id = o.tenant_id AND l.order_id = o.order_id
            JOIN std_products p
              ON p.tenant_id = l.tenant_id AND p.product_id = l.product_id
            WHERE o.tenant_id = :t
              AND l.tenant_id = :t
              AND p.tenant_id = :t
              AND o.order_status = 'confirmed'
              AND o.business_date >= :prior_s AND o.business_date < :pe
              AND NOT l.is_free_gift
              AND COALESCE(NULLIF(l.cost_amount_cents, 0),
                           NULLIF(l.unit_cost_cents, 0)) > 0
            GROUP BY p.sku, p.name, p.base_category
            HAVING COALESCE(SUM((CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                       * l.trade_qty * l.trade_unit_price_cents)
                       FILTER (WHERE o.business_date >= :ps), 0) >= 100000
               AND COALESCE(SUM((CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                       * l.trade_qty * l.trade_unit_price_cents)
                       FILTER (WHERE o.business_date < :ps), 0) >= 100000
            """
            ),
            {"t": viewer.tenant_id, "ps": ps, "pe": pe, "prior_s": prior_start},
        )
        .mappings()
        .all()
    )

    margin_drop_cnt = 0
    for r in drop_rows:
        sku = str(r["sku"])
        if sku in seen_skus:
            continue
        cs = Decimal(str(r["cur_sales"] or 0))
        cc = Decimal(str(r["cur_cost"] or 0))
        ps_d = Decimal(str(r["prev_sales"] or 0))
        pc = Decimal(str(r["prev_cost"] or 0))
        if cs <= 0 or ps_d <= 0:
            continue
        cur_m_dec = (cs - cc) / cs * Decimal(100)
        prev_m_dec = (ps_d - pc) / ps_d * Decimal(100)
        drop_pp_dec = prev_m_dec - cur_m_dec
        erosion_c = round_cents_decimal(cs * drop_pp_dec / Decimal(100))
        cur_m = float(cur_m_dec)
        prev_m = float(prev_m_dec)
        drop_pp = float(drop_pp_dec)
        if drop_pp_dec < Decimal("5.0") or erosion_c < 50000:
            continue
        margin_drop_cnt += 1
        pname = str(r["product_name"] or sku)
        alerts.append(
            {
                "alert_key": f"margin_drop:{sku}",
                "category": "price_inversion_margin_bleed",
                "category_label": _CATEGORY_LABELS_ZH["price_inversion_margin_bleed"],
                "severity": "high" if erosion_c >= 200000 else "medium",
                "entity_type": "product",
                "entity_key": sku,
                "entity_name": pname,
                "route_name": str(r["base_category"] or "未分类"),
                "owner_hint": "采购 / 财务",
                "title": f"主力品「{pname}」毛利率骤降 {drop_pp:.1f} 个百分点",
                "impact_cents": erosion_c,
                "impact_label": "毛利环比缩水",
                "derivation_note": (
                    f"数据自动推导：该品本期销售额 {_fmt_yuan_zh(round_cents_decimal(cs))}，"
                    f"毛利率由上期 {prev_m:.1f}% 跌至本期 {cur_m:.1f}%（下降 {drop_pp:.1f} pct），"
                    f"按本期销额折算直接少赚毛利 {_fmt_yuan_zh(erosion_c)}。"
                ),
                "suggested_action": (
                    "建议核查进货成本上涨是否未及时调价，或渠道促销折扣力度超标。"
                ),
                "doc_no": None,
                "detail_url": None,
                "target_tab": "products",
                "can_whitelist": False,
            }
        )

    alerts.sort(key=lambda a: -int(a["impact_cents"] or 0))
    return alerts[:25], {
        "inverted_skus": len(inv_rows),
        "margin_drop_skus": margin_drop_cnt,
    }


def _detect_expired_dead_stock(
    session: Session,
    viewer: ViewerContext,
    *,
    can_scm_cost: bool,
    as_of: date | None = None,
) -> list[dict[str, Any]]:
    """引擎 4：账面已过期未核销死货隔离提醒（兼容拉卡拉隔离批次与全 ERP 标准库存快照）。"""
    as_of_str = as_of.isoformat() if as_of is not None else None
    has_snap_as_of = True
    if as_of_str is not None:
        has_snap_as_of = bool(
            session.scalar(
                text(
                    "SELECT 1 FROM std_inventory_snapshots"
                    " WHERE tenant_id = :t AND snapshot_date <= CAST(:as_of AS date)"
                    " LIMIT 1"
                ),
                {"t": viewer.tenant_id, "as_of": as_of_str},
            )
        )
    rows = session.execute(
        text(
            """
            WITH latest_b AS (
                SELECT MAX(batch_id) AS bid
                FROM raw_documents
                WHERE tenant_id = :t
                  AND doc_type = 'lakala_expired_inventory_lot'
            )
            SELECT r.payload, sb.data_cutoff_at::date AS cutoff_date
            FROM raw_documents r
            JOIN latest_b b ON b.bid = r.batch_id
            LEFT JOIN sync_batches sb ON sb.tenant_id = r.tenant_id AND sb.batch_id = r.batch_id
            WHERE r.tenant_id = :t
              AND r.doc_type = 'lakala_expired_inventory_lot'
            """
        ),
        {"t": viewer.tenant_id},
    ).all()

    by_wh: dict[str, dict[str, Any]] = {}
    lakala_wh_skus: set[tuple[str, str]] = set()
    for pl, cutoff_d in rows:
        if not dead_lot_applies_as_of(pl, cutoff_d, as_of_str, has_snap_as_of=has_snap_as_of):
            continue
        wh = str(pl.get("warehouse_name") or "默认仓")
        sku_str = str(pl.get("sku") or "")
        b = by_wh.setdefault(
            wh,
            {
                "lots": 0,
                "skus": set(),
                "qty": Decimal(0),
                "val_cents": 0,
                "has_val": False,
                "missing_val_lots": 0,
            },
        )
        b["lots"] += 1
        b["skus"].add(sku_str)
        if sku_str:
            lakala_wh_skus.add((wh, sku_str))
        b["qty"] += Decimal(str(pl.get("expired_qty") or "0"))
        if can_scm_cost:
            if pl.get("expired_value_yuan") not in (None, ""):
                b["val_cents"] += round_cents_decimal(
                    Decimal(str(pl["expired_value_yuan"])) * Decimal(100)
                )
                b["has_val"] = True
            else:
                b["missing_val_lots"] += 1

    # 补充标准库存快照的已过期批次（按 (仓, SKU) 细粒度去重，避免同仓新过期 SKU 漏报）
    if as_of is not None:
        snap_cost_expr = snapshot_effective_unit_cost_sql("l", "p", "lot")
        cost_col = snap_cost_expr if can_scm_cost else "CAST(NULL AS BIGINT)"
        std_expired = session.execute(
            text(
                f"""
                WITH latest_snap AS (
                    SELECT DISTINCT ON (s.warehouse_id, s.product_id)
                           s.warehouse_id, s.product_id, s.expiry_date, s.on_hand,
                           s.expiry_lots, s.cost_source, s.book_value_cents,
                           s.unit_cost_cents
                    FROM std_inventory_snapshots s
                    WHERE s.tenant_id = :t
                      AND s.snapshot_date <= CAST(:as_of AS date)
                      AND (s.retired_on IS NULL OR s.retired_on > CAST(:as_of AS date))
                    ORDER BY s.warehouse_id, s.product_id,
                             s.snapshot_date DESC, s.snapshot_id DESC
                )
                SELECT w.name AS warehouse_name,
                       p.sku,
                       (CASE WHEN l.expiry_lots IS NULL THEN l.on_hand ELSE lot.on_hand END),
                       {cost_col}
                FROM latest_snap l
                LEFT JOIN LATERAL jsonb_to_recordset(l.expiry_lots)
                    AS lot(on_hand numeric, expiry_date date, unit_cost_cents bigint) ON TRUE
                JOIN std_products p ON p.product_id = l.product_id AND p.tenant_id = :t
                JOIN std_warehouses w ON w.warehouse_id = l.warehouse_id AND w.tenant_id = :t
                WHERE (CASE WHEN l.expiry_lots IS NULL THEN l.on_hand ELSE lot.on_hand END) > 0
                  AND (CASE WHEN l.expiry_lots IS NULL THEN l.expiry_date
                            ELSE lot.expiry_date END) < CAST(:as_of AS date)
                  AND w.is_sellable
                """
            ),
            {"t": viewer.tenant_id, "as_of": as_of.isoformat()},
        ).all()
        for wh_name, sku_val, on_hand_val, unit_cost_val in std_expired:
            wh = str(wh_name or "默认仓")
            sku_str = str(sku_val or "")
            if (wh, sku_str) in lakala_wh_skus:
                continue
            b = by_wh.setdefault(
                wh,
                {
                    "lots": 0,
                    "skus": set(),
                    "qty": Decimal(0),
                    "val_cents": 0,
                    "has_val": False,
                    "missing_val_lots": 0,
                },
            )
            b["lots"] += 1
            b["skus"].add(sku_str)
            qty_d = Decimal(str(on_hand_val or "0"))
            b["qty"] += qty_d
            if can_scm_cost:
                if unit_cost_val is not None:
                    uc_dec = Decimal(str(unit_cost_val))
                    if uc_dec > 0:
                        b["val_cents"] += round_cents_decimal(qty_d * uc_dec)
                        b["has_val"] = True
                    else:
                        b["missing_val_lots"] += 1
                else:
                    b["missing_val_lots"] += 1

    alerts: list[dict[str, Any]] = []
    for wh, info in sorted(by_wh.items(), key=lambda kv: -kv[1]["val_cents"]):
        miss_lots = int(info.get("missing_val_lots") or 0)
        # NULL ≠ 0：同仓只要存在缺成本批次，整仓货值不按 0 混加，impact_cents 置 None 并显式披露
        if can_scm_cost and info["has_val"] and miss_lots == 0:
            impact_c: int | None = int(info["val_cents"])
            val_txt = f"，账面挂账货值约 {_fmt_yuan_zh(impact_c)}"
        elif can_scm_cost and info["has_val"] and miss_lots > 0:
            impact_c = None
            val_txt = (
                f"，其中 {miss_lots} 批缺成本待核"
                f"（已核部分货值约 {_fmt_yuan_zh(int(info['val_cents']))}，整仓货值待核）"
            )
        elif can_scm_cost and miss_lots > 0:
            impact_c = None
            val_txt = f"（{miss_lots} 批缺成本，账面货值待核）"
        else:
            impact_c = None
            val_txt = ""
        alerts.append(
            {
                "alert_key": f"dead_stock:{wh}",
                "category": "expired_dead_stock_writeoff",
                "category_label": _CATEGORY_LABELS_ZH["expired_dead_stock_writeoff"],
                "severity": "medium",
                "entity_type": "warehouse",
                "entity_key": wh,
                "entity_name": wh,
                "route_name": wh,
                "owner_hint": "仓管 / 财务",
                "title": f"「{wh}」有 {info['lots']} 批过期死货仍在账面未核销",
                "impact_cents": impact_c,
                "impact_label": "账面死货待核销" if impact_c is not None else "待核销死货批次",
                "derivation_note": (
                    f"数据自动推导：按真实到期日核算，该仓有 {info['lots']} 个批次"
                    f"（涉及 {len(info['skus'])} 个商品，合计 {info['qty']:.0f} 件{val_txt}）"
                    "已过保质期但尚未在 ERP 做报损核销。系统已将其自动剥离，不污染正常可售库存。"
                ),
                "suggested_action": (
                    "点击进入「库存与采购」查看待核销过期死货明细清单，"
                    "安排仓管实物复核并在 ERP 报损核销。"
                ),
                "doc_no": None,
                "detail_url": None,
                "target_tab": "procurement",
                "can_whitelist": False,
            }
        )
    return alerts


def _detect_rep_anomalies(
    session: Session,
    viewer: ViewerContext,
    filters: CockpitFilters,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """引擎 5：团队片区掉单异动预警（对比团队自身分布与上期业绩，不拍脑袋定 KPI）。"""
    if not table_has_rows(session, viewer, "std_assignments"):
        return [], {"team_median_sales_cents": None}
    ps = date.fromisoformat(filters.period_start)
    pe = date.fromisoformat(filters.period_end)
    as_of_d = date.fromisoformat(filters.as_of_date)
    period_days = max(1, (pe - ps).days)
    prior_start = ps - timedelta(days=period_days)

    store_rows = (
        session.execute(
            text(
                """
            WITH active_assign AS MATERIALIZED (
                SELECT DISTINCT a.rep_user_id, a.customer_id
                FROM std_assignments a
                WHERE a.tenant_id = :t
                  AND a.assignment_source IN ('erp_master', 'admin_grant')
                  AND a.valid_from <= CAST(:as_of AS date)
                  AND (a.valid_to IS NULL OR a.valid_to >= CAST(:as_of AS date))
            ),
            cur_header_revs AS MATERIALIZED (
                SELECT rev0.order_id, rev0.original_doc_id
                FROM std_sales_orders rev0
                WHERE rev0.tenant_id = :t
                  AND rev0.order_status = 'confirmed'
                  AND COALESCE(rev0.is_reversal, FALSE) = TRUE
                  AND rev0.original_doc_id IS NOT NULL
                  AND rev0.business_date >= :ps AND rev0.business_date < :pe
                  AND NOT EXISTS (
                      SELECT 1 FROM std_sales_order_lines rl0
                      WHERE rl0.order_id = rev0.order_id
                  )
            ),
            cur_header_rev_targets AS MATERIALIZED (
                SELECT DISTINCT original_doc_id FROM cur_header_revs
            ),
            prev_header_revs AS MATERIALIZED (
                SELECT rev0.order_id, rev0.original_doc_id
                FROM std_sales_orders rev0
                WHERE rev0.tenant_id = :t
                  AND rev0.order_status = 'confirmed'
                  AND COALESCE(rev0.is_reversal, FALSE) = TRUE
                  AND rev0.original_doc_id IS NOT NULL
                  AND rev0.business_date >= :prior_s AND rev0.business_date < :ps
                  AND NOT EXISTS (
                      SELECT 1 FROM std_sales_order_lines rl0
                      WHERE rl0.order_id = rev0.order_id
                  )
            ),
            prev_header_rev_targets AS MATERIALIZED (
                SELECT DISTINCT original_doc_id FROM prev_header_revs
            ),
            cur_events AS (
                -- 本期正常销售行与带明细红冲行（排除被本期单头红冲抵消的本期原单）
                SELECT COALESCE(o.delivery_store_id, o.billing_customer_id) AS store_id,
                       (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                           * l.trade_qty * l.trade_unit_price_cents AS amt_dec
                FROM std_sales_orders o
                JOIN std_sales_order_lines l ON l.order_id = o.order_id
                LEFT JOIN cur_header_rev_targets chr
                  ON COALESCE(o.is_reversal, FALSE) = FALSE
                 AND chr.original_doc_id = o.order_id
                WHERE o.tenant_id = :t
                  AND o.order_status = 'confirmed'
                  AND o.business_date >= :ps AND o.business_date < :pe
                  AND NOT l.is_free_gift
                  AND chr.original_doc_id IS NULL
                UNION ALL
                -- 跨期无明细单头红冲：红冲发生在本期、原单早于本期，按原单有效额在本期扣减
                SELECT COALESCE(orig.delivery_store_id, orig.billing_customer_id) AS store_id,
                       -(l.trade_qty * l.trade_unit_price_cents) AS amt_dec
                FROM cur_header_revs rev
                JOIN std_sales_orders orig
                  ON orig.tenant_id = :t AND orig.order_id = rev.original_doc_id
                JOIN std_sales_order_lines l ON l.order_id = orig.order_id
                WHERE orig.order_status = 'confirmed'
                  AND COALESCE(orig.is_reversal, FALSE) = FALSE
                  AND orig.business_date < :ps
                  AND NOT l.is_free_gift
            ),
            prev_events AS (
                SELECT COALESCE(o.delivery_store_id, o.billing_customer_id) AS store_id,
                       (CASE WHEN o.is_reversal THEN -1 ELSE 1 END)
                           * l.trade_qty * l.trade_unit_price_cents AS amt_dec
                FROM std_sales_orders o
                JOIN std_sales_order_lines l ON l.order_id = o.order_id
                LEFT JOIN prev_header_rev_targets phr
                  ON COALESCE(o.is_reversal, FALSE) = FALSE
                 AND phr.original_doc_id = o.order_id
                WHERE o.tenant_id = :t
                  AND o.order_status = 'confirmed'
                  AND o.business_date >= :prior_s AND o.business_date < :ps
                  AND NOT l.is_free_gift
                  AND phr.original_doc_id IS NULL
                UNION ALL
                SELECT COALESCE(orig.delivery_store_id, orig.billing_customer_id) AS store_id,
                       -(l.trade_qty * l.trade_unit_price_cents) AS amt_dec
                FROM prev_header_revs rev
                JOIN std_sales_orders orig
                  ON orig.tenant_id = :t AND orig.order_id = rev.original_doc_id
                JOIN std_sales_order_lines l ON l.order_id = orig.order_id
                WHERE orig.order_status = 'confirmed'
                  AND COALESCE(orig.is_reversal, FALSE) = FALSE
                  AND orig.business_date < :prior_s
                  AND NOT l.is_free_gift
            ),
            cur_store AS MATERIALIZED (
                SELECT store_id, SUM(amt_dec) AS net_sales
                FROM cur_events
                GROUP BY store_id
            ),
            prev_store AS MATERIALIZED (
                SELECT store_id, SUM(amt_dec) AS net_sales
                FROM prev_events
                GROUP BY store_id
            )
            SELECT aa.rep_user_id,
                   aa.customer_id AS store_id,
                   COALESCE(ps.net_sales, 0) AS prev_sales,
                   COALESCE(cs.net_sales, 0) AS cur_sales
            FROM active_assign aa
            LEFT JOIN prev_store ps ON ps.store_id = aa.customer_id
            LEFT JOIN cur_store cs ON cs.store_id = aa.customer_id
            WHERE COALESCE(ps.net_sales, 0) <> 0 OR COALESCE(cs.net_sales, 0) <> 0
            """
            ),
            {
                "t": viewer.tenant_id,
                "ps": ps,
                "pe": pe,
                "prior_s": prior_start,
                "as_of": as_of_d,
            },
        )
        .mappings()
        .all()
    )

    if not store_rows:
        return [], {"team_median_sales_cents": None}

    rep_acc: dict[str, dict[str, Any]] = {}
    store_prev_map: dict[int, Decimal] = {}
    store_cur_map: dict[int, Decimal] = {}
    for sr in store_rows:
        rep_id = str(sr["rep_user_id"])
        sid = int(sr["store_id"])
        p_dec = Decimal(str(sr["prev_sales"] or 0))
        c_dec = Decimal(str(sr["cur_sales"] or 0))
        store_prev_map[sid] = p_dec
        store_cur_map[sid] = c_dec
        ra = rep_acc.setdefault(
            rep_id,
            {
                "prev_sales": Decimal(0),
                "cur_sales": Decimal(0),
                "prev_stores": 0,
                "cur_stores": 0,
                "store_ids": set(),
            },
        )
        ra["prev_sales"] += p_dec
        ra["cur_sales"] += c_dec
        if p_dec > 0:
            ra["prev_stores"] += 1
        if c_dec > 0:
            ra["cur_stores"] += 1
        ra["store_ids"].add(sid)

    rows = [
        {"rep_user_id": rep_id, **info}
        for rep_id, info in rep_acc.items()
        if info["prev_sales"] > 0
    ]
    if not rows:
        return [], {"team_median_sales_cents": None}

    prev_vals = [round_cents_decimal(r["prev_sales"]) for r in rows]
    team_med = int(statistics.median(prev_vals)) if prev_vals else 0
    # 至少达到团队中位一半或 ¥5,000 基数才预警，避免实习生/兼职噪音
    min_base = max(500000, team_med // 2)

    alerts: list[dict[str, Any]] = []
    flagged_store_ids: set[int] = set()
    for r in rows:
        rep = str(r["rep_user_id"])
        prev_c = round_cents_decimal(r["prev_sales"])
        cur_c = round_cents_decimal(r["cur_sales"])
        if prev_c < min_base or cur_c >= prev_c:
            continue
        drop_c = prev_c - cur_c
        drop_pct = round((drop_c / prev_c) * 100, 1)
        if drop_pct < 30.0:
            continue
        flagged_store_ids.update(r["store_ids"])
        prev_st = int(r["prev_stores"] or 0)
        cur_st = int(r["cur_stores"] or 0)
        alerts.append(
            {
                "alert_key": f"rep_drop:{rep}",
                "category": "rep_performance_anomaly",
                "category_label": _CATEGORY_LABELS_ZH["rep_performance_anomaly"],
                "severity": "high" if drop_pct >= 50.0 else "medium",
                "entity_type": "rep",
                "entity_key": rep,
                "entity_name": rep,
                "route_name": "业务团队",
                "owner_hint": "销售经理 / 老板",
                "title": f"业务员「{rep}」本期业绩环比下滑 {drop_pct:.1f}%",
                "impact_cents": drop_c,
                "impact_label": "环比业绩下滑",
                "derivation_note": (
                    f"数据自动推导：团队上期中位业绩 {_fmt_yuan_zh(team_med)}；"
                    f"该业务员由上期 {_fmt_yuan_zh(prev_c)}（开单 {prev_st} 店）"
                    f"跌至本期 {_fmt_yuan_zh(cur_c)}（开单 {cur_st} 店），"
                    f"单期少做 {_fmt_yuan_zh(drop_c)}（跌幅 {drop_pct:.1f}%）。"
                ),
                "suggested_action": (
                    "建议进入「人效排行」核查该片区头部门店掉单明细，确认是人员异动、区域调整还是跑店松懈。"
                ),
                "doc_no": None,
                "detail_url": None,
                "target_tab": "efficiency",
                "can_whitelist": False,
            }
        )

    alerts.sort(key=lambda a: -int(a["impact_cents"] or 0))
    top_alerts = alerts[:15]
    top_reps = {str(a["entity_key"]) for a in top_alerts}
    top_store_ids: set[int] = set()
    for rep_id in top_reps:
        top_store_ids.update(rep_acc[rep_id]["store_ids"])
    deduped_drop_c = (
        max(
            0,
            round_cents_decimal(
                sum((store_prev_map.get(s, Decimal(0)) for s in top_store_ids), Decimal(0))
                - sum((store_cur_map.get(s, Decimal(0)) for s in top_store_ids), Decimal(0))
            ),
        )
        if top_store_ids
        else 0
    )
    return top_alerts, {
        "team_median_sales_cents": team_med,
        "deduped_sales_drop_cents": deduped_drop_c,
        "rep_store_map": {rep_id: set(rep_acc[rep_id]["store_ids"]) for rep_id in top_reps},
        "store_prev_map": store_prev_map,
        "store_cur_map": store_cur_map,
    }


_IMPACT_BASIS_BY_CATEGORY: dict[str, str] = {
    "price_inversion_margin_bleed": "realized_margin_loss",
    "near_expiry_unsellable": "inventory_value",
    "expired_dead_stock_writeoff": "inventory_value",
    "rep_performance_anomaly": "period_sales_delta",
}


def _impact_basis_of(alert: dict[str, Any]) -> str:
    """U06：每个预警归属唯一影响口径；不同口径金额严禁混加合计。"""
    cat = str(alert.get("category") or "")
    if cat == "core_customer_drop":
        return (
            "estimated_monthly_gp"
            if alert.get("impact_label") == _IMPACT_LABEL_EST_MONTHLY_GP
            else "estimated_monthly_sales"
        )
    return _IMPACT_BASIS_BY_CATEGORY.get(cat, cat)


def _has_sales_sync_coverage(session: Session, tenant_id: str, filters: CockpitFilters) -> bool:
    """有逐日同步记录时须整期完整，缺日不能推断零销量。旧接入无覆盖记录时才以本期确认订单兜底。"""
    return bool(
        session.scalar(
            text(
                """
            WITH coverage AS (
                SELECT DISTINCT ON (business_date) business_date, status
                FROM sync_batch_coverage
                WHERE tenant_id = :t AND domain = 'sales_lines'
                  AND business_date >= :ps AND business_date < :pe
                ORDER BY business_date, coverage_id DESC
            )
            SELECT CASE WHEN COUNT(*) > 0 THEN
                COUNT(*) FILTER (WHERE status = 'complete') = CAST(:pe AS date) - CAST(:ps AS date)
            ELSE EXISTS (
                SELECT 1 FROM std_sales_orders WHERE tenant_id = :t AND order_status = 'confirmed'
                AND business_date >= :ps AND business_date < :pe
            ) END FROM coverage
            """
            ),
            {"t": tenant_id, "ps": filters.period_start, "pe": filters.period_end},
        )
    )


def query_alert_radar(
    session: Session,
    viewer: ViewerContext,
    filters: CockpitFilters,
    *,
    categories: frozenset[str] | None = None,
    config_dir: Path | None = None,
) -> dict[str, Any]:
    """计算全量或按类目裁剪的数据自适应经营预警雷达（自动合入处置状态与特例白名单）。"""
    as_of = date.fromisoformat(filters.as_of_date)
    can_cost = viewer.role in COST_VISIBLE_ROLES
    can_scm_cost = viewer.role in SCM_COST_ROLES
    is_staff = viewer.role in STAFF_ROLE_SET

    def _want(cat: str) -> bool:
        return categories is None or cat in categories

    excluded_keys = load_alert_excluded_customer_keys(session, viewer.tenant_id)
    dispositions = _load_dispositions(session, viewer.tenant_id)

    all_raw: list[dict[str, Any]] = []
    # U05：无任何销售/同步覆盖（交易数据未落地）时，掉单/人效等依赖交易的结论一律不触发
    sales_sync_covered = _has_sales_sync_coverage(session, viewer.tenant_id, filters)
    drop_meta: dict[str, Any] = {"basis": "本次查询未参与核算"}
    if _want("core_customer_drop"):
        if sales_sync_covered:
            drop_alerts, drop_meta = _detect_core_customer_drops(
                session, viewer, as_of, excluded_keys, can_cost=can_cost
            )
            all_raw.extend(drop_alerts)
        else:
            drop_meta = {
                "basis": "本期销售覆盖不足，暂不判定核心大户掉单",
                "pareto_core_stores": 0,
                "sales_sync_covered": False,
            }

    expiry_meta: dict[str, Any] = {"evaluated_batches": 0, "filtered_fast_movers": 0}
    margin_meta: dict[str, Any] = {"inverted_skus": 0, "margin_drop_skus": 0}
    rep_meta: dict[str, Any] = {"team_median_sales_cents": None}

    if is_staff:
        if sales_sync_covered and _want("near_expiry_unsellable"):
            exp_alerts, expiry_meta = _detect_near_expiry_unsellable(
                session, viewer, as_of, can_scm_cost=can_scm_cost
            )
            all_raw.extend(exp_alerts)

        if can_cost and _want("price_inversion_margin_bleed"):
            m_alerts, margin_meta = _detect_price_inversion_and_margin_bleed(
                session, viewer, filters
            )
            all_raw.extend(m_alerts)

        if _want("expired_dead_stock_writeoff"):
            dead_alerts = _detect_expired_dead_stock(
                session, viewer, can_scm_cost=can_scm_cost, as_of=as_of
            )
            all_raw.extend(dead_alerts)

        if _want("rep_performance_anomaly"):
            if sales_sync_covered:
                rep_alerts, rep_meta = _detect_rep_anomalies(session, viewer, filters)
                all_raw.extend(rep_alerts)
            else:
                rep_meta = {
                    "team_median_sales_cents": None,
                    "basis": "本期销售覆盖不足，暂不判定人效环比异动",
                }

    # 合入持久化处置状态（open / follow_up 保留在活跃流；resolved / dismissed 移入已处置流）
    active_alerts: list[dict[str, Any]] = []
    handled_alerts: list[dict[str, Any]] = []
    sev_weight = {"critical": 3, "high": 2, "medium": 1, "info": 0}

    _CAT_TO_SCOPE_TYPE: dict[str, str] = {
        "core_customer_drop": "customer",
        "price_inversion_margin_bleed": "sku",
        "near_expiry_unsellable": "sku",
        "expired_dead_stock_writeoff": "warehouse",
        "rep_performance_anomaly": "rep",
    }

    exc_targets: list[tuple[str, str, str]] = []
    for item in all_raw:
        cat_key_item = str(item.get("category") or "")
        ent_key_item = str(item.get("entity_key") or "")
        scope_t = _CAT_TO_SCOPE_TYPE.get(cat_key_item)
        if scope_t and ent_key_item:
            exc_targets.append((cat_key_item, scope_t, ent_key_item))
    exempted_set = batch_active_process_exceptions(
        session, viewer.tenant_id, exc_targets, as_of_date=as_of
    )

    for item in all_raw:
        # 经批量阈值解析器（单次 SQL 调受限 SECURITY DEFINER 函数）检查老板特例白名单
        cat_key_item = str(item.get("category") or "")
        ent_key_item = str(item.get("entity_key") or "")
        scope_t = _CAT_TO_SCOPE_TYPE.get(cat_key_item)
        if scope_t and ent_key_item and (cat_key_item, scope_t, ent_key_item) in exempted_set:
            item["disposition"] = {
                "action": "process_exception_exempted",
                "assignee": "",
                "note": "已命中老板签认的合法流程特例白名单，自动豁免不打扰",
                "expires_at": None,
                "updated_by": "process_exception",
                "updated_at": as_of.isoformat(),
            }
            handled_alerts.append(item)
            continue

        disp = dispositions.get(item["alert_key"])
        if disp:
            act = str(disp.get("action") or "open")
            item["disposition"] = {
                "action": act,
                "assignee": disp.get("assignee") or "",
                "note": disp.get("note") or "",
                "expires_at": disp.get("expires_at"),
                "updated_by": disp.get("updated_by") or "",
                "updated_at": disp.get("updated_at") or "",
            }
            if act in ("resolved", "dismissed"):
                handled_alerts.append(item)
                continue
        else:
            item["disposition"] = None
        active_alerts.append(item)

    active_alerts.sort(
        key=lambda a: (
            0 if (a.get("disposition") and a["disposition"].get("action") == "follow_up") else -1,
            -sev_weight.get(str(a.get("severity")), 0),
            -int(a.get("impact_cents") or 0),
        )
    )

    # 阶段 4C：对高危核心大户掉单预警自动叠加四层排噪 + 假流失/主动控供初判（严守只读与岗位隔离）
    _enrich_drop_alerts_with_growth_diagnosis(
        session, viewer, as_of, active_alerts, can_cost=can_cost, config_dir=config_dir
    )

    rep_store_map_meta = rep_meta.pop("rep_store_map", None)
    store_prev_meta = rep_meta.pop("store_prev_map", None)
    store_cur_meta = rep_meta.pop("store_cur_map", None)
    rep_meta.pop("deduped_sales_drop_cents", None)

    def _deduped_rep_drop(rep_items: list[dict[str, Any]]) -> int:
        if not rep_items:
            return 0
        if (
            isinstance(rep_store_map_meta, dict)
            and isinstance(store_prev_meta, dict)
            and isinstance(store_cur_meta, dict)
        ):
            union_stores: set[int] = set()
            for item in rep_items:
                union_stores.update(rep_store_map_meta.get(str(item.get("entity_key") or ""), ()))
            if union_stores:
                return max(
                    0,
                    round_cents_decimal(
                        sum((store_prev_meta.get(s, Decimal(0)) for s in union_stores), Decimal(0))
                        - sum((store_cur_meta.get(s, Decimal(0)) for s in union_stores), Decimal(0))
                    ),
                )
        return sum(int(a["impact_cents"] or 0) for a in rep_items)

    by_category: dict[str, dict[str, Any]] = {}
    for cat_key, cat_lbl in _CATEGORY_LABELS_ZH.items():
        if not is_staff and cat_key != "core_customer_drop":
            continue
        if not can_cost and cat_key == "price_inversion_margin_bleed":
            continue
        cat_items = [a for a in active_alerts if a["category"] == cat_key]
        cat_impact = (
            _deduped_rep_drop(cat_items)
            if cat_key == "rep_performance_anomaly"
            else sum(int(a["impact_cents"] or 0) for a in cat_items)
        )
        by_category[cat_key] = {
            "key": cat_key,
            "label": cat_lbl,
            "count": len(cat_items),
            "impact_cents": (
                cat_impact
                if len({_impact_basis_of(a) for a in cat_items if a["impact_cents"] is not None})
                == 1
                else None
            ),
        }

    def _bucket_impact(cats: set[str], allowed: bool) -> int | None:
        if not allowed:
            return None
        b_items = [a for a in active_alerts if a["category"] in cats]
        if not b_items:
            return 0
        if not any(a["impact_cents"] is not None for a in b_items):
            return None
        return sum(int(a["impact_cents"] or 0) for a in b_items)

    def _bucket_estimated_core_drop(label: str) -> int | None:
        est_items = [
            a
            for a in active_alerts
            if a["category"] == "core_customer_drop" and a.get("impact_label") == label
        ]
        if not est_items:
            return 0
        if not any(a["impact_cents"] is not None for a in est_items):
            return None
        return sum(int(a["impact_cents"] or 0) for a in est_items)

    profit_loss_impact_cents = _bucket_impact({"price_inversion_margin_bleed"}, can_cost)
    inventory_value_impact_cents = _bucket_impact(
        {"near_expiry_unsellable", "expired_dead_stock_writeoff"}, is_staff and can_scm_cost
    )
    # U06：销售下滑分项仅收人员异动环比差额（共管门店按门店并集去重，绝不双计）
    active_rep_items = [a for a in active_alerts if a["category"] == "rep_performance_anomaly"]
    sales_drop_impact_cents = _deduped_rep_drop(active_rep_items)
    estimated_profit_impact_cents = (
        _bucket_estimated_core_drop(_IMPACT_LABEL_EST_MONTHLY_GP) if can_cost else None
    )
    estimated_sales_impact_cents = _bucket_estimated_core_drop(_IMPACT_LABEL_EST_MONTHLY_SALES)

    if can_cost and can_scm_cost:
        impact_breakdown_note = (
            "分项严格按口径单列：倒挂毛利蚀损（已实现）、临期/死货库存账面货值、"
            "人员异动环比销售差额、大户预计月毛利与预计月销（预估推算）；"
            "不同口径不可混加，预估与已实现口径间可能重叠，多种口径并存时总敞口不提供合计"
        )
    elif can_scm_cost:
        impact_breakdown_note = (
            "分项按口径单列（临期/死货库存账面货值、人员异动环比差额、大户预计月销），"
            "不同口径不可混加，多种口径并存时总敞口不提供合计"
        )
    elif is_staff:
        impact_breakdown_note = (
            "分项按口径单列（大户预计月销、人员异动环比差额，仅统计业务可见项），"
            "不同口径不可混加，多种口径并存时总敞口不提供合计"
        )
    else:
        impact_breakdown_note = "按本人管辖核心大户预计月销单列（仅统计业务员本人可见项）"

    # U06：total 仅在所有金额归属同一口径时给出合计；跨口径合计会重复计算
    # （预估与已实现可能重叠），多种口径并存时留空并在分项说明中披露。
    impacted_alerts = [a for a in active_alerts if a.get("impact_cents") is not None]
    impact_bases = {_impact_basis_of(a) for a in impacted_alerts}
    if impact_bases == {"period_sales_delta"}:
        total_impact_cents: int | None = sales_drop_impact_cents
    elif len(impact_bases) == 1:
        total_impact_cents = sum(int(a["impact_cents"]) for a in impacted_alerts)
    else:
        total_impact_cents = None
    critical_cnt = sum(1 for a in active_alerts if a["severity"] == "critical")
    followup_cnt = sum(
        1
        for a in active_alerts
        if a.get("disposition") and a["disposition"].get("action") == "follow_up"
    )

    summary_out: dict[str, Any] = {
        "active_count": len(active_alerts),
        "critical_count": critical_cnt,
        "follow_up_count": followup_cnt,
        "handled_count": len(handled_alerts),
        "total_impact_cents": total_impact_cents,
        "sales_drop_impact_cents": sales_drop_impact_cents,
        "estimated_sales_impact_cents": estimated_sales_impact_cents,
        "impact_breakdown_note": impact_breakdown_note,
        "whitelisted_customers_count": len(excluded_keys),
    }
    if can_cost:
        summary_out["profit_loss_impact_cents"] = profit_loss_impact_cents
        summary_out["estimated_profit_impact_cents"] = estimated_profit_impact_cents
    if is_staff and can_scm_cost:
        summary_out["inventory_value_impact_cents"] = inventory_value_impact_cents

    # U11：方法说明仅展示本次实际参与核算的口径；未参与类目不再触发缺 drop_meta['basis'] 崩溃
    drop_participated = _want("core_customer_drop")
    expiry_participated = is_staff and _want("near_expiry_unsellable")
    method_parts: list[str] = []
    if drop_participated and not sales_sync_covered:
        method_parts.append("本期销售覆盖不足，暂不判断大户掉单")
    elif drop_participated and drop_meta.get("basis"):
        method_parts.append(
            f"核心大户按「{drop_meta['basis']}」与单店自身复购中位周期"
            f" × {drop_meta.get('overdue_gap_multiplier', 2.0):g} 倍判定"
            + (
                f"（已启用老板签认自学习校准版本 v{drop_meta['policy_version']}）"
                if drop_meta.get("policy_calibrated")
                else ""
            )
            + "；前 5 家高危掉单自动叠加四层排噪与供给机制初判"
        )
    if expiry_participated:
        method_parts.append(
            "临期按批次到期日与近 30 天日均流速测算滞留量"
            if sales_sync_covered
            else "本期销售覆盖不足，暂停估算临期滞留量"
        )
    if can_cost and _want("price_inversion_margin_bleed"):
        method_parts.append("倒挂按本期已核成本和对应红冲计算，毛利率与前期比较")
    if is_staff and _want("expired_dead_stock_writeoff"):
        method_parts.append("过期库存按已到期未核销的批次单列")
    if is_staff and _want("rep_performance_anomaly"):
        method_parts.append(
            "人效按团队中位与前期基线比较"
            if sales_sync_covered
            else "本期销售覆盖不足，暂不判断人效"
        )
    coverage_notes = []
    if not sales_sync_covered and (
        drop_participated or expiry_participated or (is_staff and _want("rep_performance_anomaly"))
    ):
        coverage_notes.append("本期销售覆盖不足，依赖完整销售的预警待核")
    if is_staff and (expiry_participated or _want("expired_dead_stock_writeoff")):
        # 只检查每个可售仓品的最新证据。不可把缺批次的实物库存当成全部临期或零风险。
        incomplete = session.scalar(
            text("""
            WITH latest AS (
                SELECT DISTINCT ON (s.warehouse_id, s.product_id)
                    s.on_hand, s.expiry_date, s.expiry_lots
                FROM std_inventory_snapshots s
                JOIN std_warehouses w ON w.warehouse_id = s.warehouse_id
                    AND w.tenant_id = s.tenant_id
                WHERE s.tenant_id = :t AND s.snapshot_date <= :day AND w.is_sellable
                  AND w.warehouse_type <> 'damaged'
                  AND (s.retired_on IS NULL OR s.retired_on > :day)
                ORDER BY s.warehouse_id, s.product_id, s.snapshot_date DESC, s.snapshot_id DESC
            )
            SELECT EXISTS (
                SELECT 1 FROM latest l
                LEFT JOIN LATERAL jsonb_to_recordset(l.expiry_lots)
                    AS lot(on_hand numeric, available numeric, expiry_date date) ON TRUE
                WHERE l.on_hand > 0 AND CASE WHEN l.expiry_lots IS NULL THEN l.expiry_date IS NULL
                    ELSE lot.expiry_date IS NULL OR lot.on_hand IS NULL
                      OR (lot.expiry_date >= :day AND lot.available IS NULL) END
            )
        """),
            {"t": viewer.tenant_id, "day": as_of},
        )
        if incomplete:
            coverage_notes.append("部分库存缺效期或批次数量，相关数量与货值待核")
    summary_out["coverage_note"] = "；".join(coverage_notes)
    methodology_note = "；".join(method_parts)

    return {
        "as_of_date": filters.as_of_date,
        "period_start": filters.period_start,
        "period_end": filters.period_end,
        "can_action": is_staff and not viewer.is_demo and not viewer.read_only_token,
        "summary": summary_out,
        "thresholds_derived": {
            "core_customer_drop": drop_meta,
            "near_expiry_unsellable": expiry_meta,
            "price_inversion_margin_bleed": margin_meta if can_cost else None,
            "rep_performance_anomaly": rep_meta if is_staff else None,
            "methodology_note": methodology_note,
        },
        "categories": list(by_category.values()),
        "active_alerts": active_alerts,
        "handled_alerts": handled_alerts,
    }


def execute_alert_action(
    session: Session,
    viewer: ViewerContext,
    *,
    alert_key: str,
    action: AlertActionKind,
    entity_type: str = "",
    entity_key: str = "",
    assignee: str = "",
    note: str = "",
    suppress_days: int = 30,
    as_of_date: date | None = None,
    reclassify_stage: str = "",
    config_dir: Path | None = None,
) -> dict[str, Any]:
    """执行预警闭环处置动作（写入 FORCE RLS 参数/属性表并留审计日志）。"""
    clean_key = alert_key.strip()
    if not clean_key or len(clean_key) > 180:
        raise ValueError("alert_key 不能为空且长度不得超过 180 字符")

    now_iso = datetime.now(timezone.utc).isoformat()
    if action == "reopen":
        session.execute(
            text(
                "DELETE FROM ont_concept_params"
                " WHERE tenant_id = :t"
                "   AND concept_key = :ck"
                "   AND param_key = :pk"
                "   AND scope_filter = :sc"
            ),
            {
                "t": viewer.tenant_id,
                "ck": _DISPOSITION_CONCEPT_KEY,
                "pk": clean_key,
                "sc": _DISPOSITION_SCOPE,
            },
        )
        if entity_type == "customer" and entity_key.strip():
            session.execute(
                text(
                    "DELETE FROM ont_entity_attributes"
                    " WHERE tenant_id = :t"
                    "   AND attr_record_key = :ark"
                ),
                {
                    "t": viewer.tenant_id,
                    "ark": f"alert_exclude:customer:{entity_key.strip()}",
                },
            )
        log_event(
            session,
            viewer.tenant_id,
            "alert_radar_action",
            actor=viewer.user_id,
            payload={"alert_key": clean_key, "action": "reopen", "entity_key": entity_key},
        )
        return {"ok": True, "alert_key": clean_key, "action": "reopen"}

    if action == "whitelist_customer":
        ckey = entity_key.strip()
        if not ckey:
            raise ValueError("加入白名单必须指定客户标识 entity_key")
        ark = f"alert_exclude:customer:{ckey}"
        session.execute(
            text(
                """
                INSERT INTO ont_entity_attributes (
                    tenant_id, attr_record_key, entity_type, entity_key,
                    attr_key, value_type, value_bool, evidence_ref, confirmed_by
                )
                VALUES (
                    :t, :ark, 'customer', :ek,
                    'alert_exclude', 'bool', TRUE, :ev, :by
                )
                ON CONFLICT (tenant_id, attr_record_key) DO UPDATE SET
                    value_bool = TRUE,
                    valid_to = NULL,
                    evidence_ref = EXCLUDED.evidence_ref,
                    confirmed_by = EXCLUDED.confirmed_by,
                    confirmed_at = now()
                """
            ),
            {
                "t": viewer.tenant_id,
                "ark": ark,
                "ek": ckey,
                "ev": note.strip() or "驾驶舱一键标记为非终端/白名单账号（永久免预警）",
                "by": viewer.user_id,
            },
        )
        log_event(
            session,
            viewer.tenant_id,
            "alert_radar_action",
            actor=viewer.user_id,
            payload={
                "alert_key": clean_key,
                "action": "whitelist_customer",
                "entity_key": ckey,
                "note": note.strip(),
            },
        )
        return {
            "ok": True,
            "alert_key": clean_key,
            "action": "whitelist_customer",
            "entity_key": ckey,
        }

    expires_at: str | None = None
    if action == "dismissed":
        days = max(1, min(365, int(suppress_days or 30)))
        expires_at = (date.today() + timedelta(days=days)).isoformat()

    payload_obj = {
        "action": action,
        "assignee": assignee.strip()[:80],
        "note": note.strip()[:300],
        "expires_at": expires_at,
        "updated_by": viewer.user_id,
        "updated_at": now_iso,
    }
    session.execute(
        text(
            """
            INSERT INTO ont_concept_params (
                tenant_id, concept_key, param_key, param_value,
                scope_filter, evidence_ref, confirmed_by
            )
            VALUES (
                :t, :ck, :pk, CAST(:pv AS jsonb),
                :sc, :ev, :by
            )
            ON CONFLICT (tenant_id, concept_key, param_key, scope_filter) DO UPDATE SET
                param_value = EXCLUDED.param_value,
                evidence_ref = EXCLUDED.evidence_ref,
                confirmed_by = EXCLUDED.confirmed_by,
                confirmed_at = now()
            """
        ),
        {
            "t": viewer.tenant_id,
            "ck": _DISPOSITION_CONCEPT_KEY,
            "pk": clean_key,
            "pv": json.dumps(payload_obj, ensure_ascii=False),
            "sc": _DISPOSITION_SCOPE,
            "ev": f"alert_radar:{action}",
            "by": viewer.user_id,
        },
    )
    log_event(
        session,
        viewer.tenant_id,
        "alert_radar_action",
        actor=viewer.user_id,
        payload={"alert_key": clean_key, **payload_obj},
    )

    # 阶段 4C：大户掉单预警日常处置自动沉淀为自学习飞轮快照 + 三态反馈，驱动 T+7/14/30 实绩回测
    flywheel_recorded = False
    flywheel_snap_id: str | None = None
    flywheel_decision: str | None = None
    if (
        clean_key.startswith("core_drop:customer:")
        and action in ("follow_up", "resolved", "dismissed")
        and not viewer.is_demo
        and not viewer.read_only_token
    ):
        store_ck = entity_key.strip() or clean_key.removeprefix("core_drop:customer:").strip()
        if store_ck:
            obs_d = as_of_date or date.today()
            fb_d = max(date.today(), obs_d)
            diag_role = viewer.role if viewer.role in COST_VISIBLE_ROLES else "sales"
            clean_stage = reclassify_stage.strip()[:80]
            clean_note = note.strip()[:240]
            if action in ("follow_up", "resolved"):
                dec: Literal["adopted", "reclassified", "dismissed"] = "adopted"
                fb_stage = ""
                fb_reason = clean_note or (
                    "预警雷达已登记跟进" if action == "follow_up" else "预警雷达确认已处理跟进"
                )
            elif clean_stage:
                dec = "reclassified"
                fb_stage = clean_stage
                fb_reason = clean_note or f"预警雷达一线改判：{clean_stage}"
            else:
                dec = "dismissed"
                fb_stage = ""
                fb_reason = clean_note or "预警雷达标记暂缓关注30天"
            try:
                with _readonly_diag_session(
                    session, viewer.tenant_id, viewer.user_id, viewer.role
                ) as ro_s:
                    rep = diagnose_hidden_churn_from_db(
                        ro_s,
                        viewer.tenant_id,
                        case_id=f"RADAR-{store_ck[-16:]}",
                        store_canonical_key=store_ck,
                        as_of_date=obs_d,
                        role=diag_role,
                        config_dir=config_dir,
                    )
                with session.begin_nested():
                    snap_meta = record_diagnosis_snapshot_db(
                        session,
                        viewer.tenant_id,
                        rep,
                        observation_date=obs_d,
                        created_by=viewer.user_id,
                        created_by_role=viewer.role,
                    )
                    flywheel_snap_id = str(snap_meta["snapshot_id"])
                    try:
                        submit_diagnosis_feedback_db(
                            session,
                            viewer.tenant_id,
                            snapshot_id=flywheel_snap_id,
                            actor_id=viewer.user_id,
                            actor_role=viewer.role,
                            decision=dec,
                            feedback_date=fb_d,
                            actual_fault_stage=fb_stage,
                            actual_reason=fb_reason,
                        )
                    except ValueError:
                        # 备注若含违禁空话，自动回落为客观事实默认描述，绝不阻断正常预警处置
                        fallback_reason = (
                            "预警雷达已登记跟进"
                            if dec == "adopted"
                            else (
                                f"预警雷达改判：{fb_stage}"
                                if dec == "reclassified"
                                else "预警雷达暂缓关注30天"
                            )
                        )
                        submit_diagnosis_feedback_db(
                            session,
                            viewer.tenant_id,
                            snapshot_id=flywheel_snap_id,
                            actor_id=viewer.user_id,
                            actor_role=viewer.role,
                            decision=dec,
                            feedback_date=fb_d,
                            actual_fault_stage=fb_stage,
                            actual_reason=fallback_reason,
                        )
                    flywheel_recorded = True
                    flywheel_decision = dec
            except (LookupError, ValueError, PermissionError, SQLAlchemyError):
                flywheel_recorded = False

    return {
        "ok": True,
        "alert_key": clean_key,
        **payload_obj,
        "flywheel_feedback_recorded": flywheel_recorded,
        "flywheel_snapshot_id": flywheel_snap_id,
        "flywheel_decision": flywheel_decision,
    }
