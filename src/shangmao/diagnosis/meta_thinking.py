"""商贸Bot 四层增长元思考调度层（先定性与排噪 → 动态选工具 1~3 个 → 六维交叉取证 → 双路径拍板）。

与平级项目「新经销公司知识库」方法论母库（v2.0.0）保持 1:1 规范工具 ID 与四层思考范式对齐：
- 第一层（价值判断）：追问噪声/复合因果/盲区；遇「保现金控风险 vs 放货抢增长」冲突时，
  绝不暗中写死保守或激进偏好，强制并列防守/进攻双路径交老板拍板（记录当季 business_posture 参考）；
- 第二层（核心逻辑）：定性问题与对象 → 确定性 ERP 排噪层 →
  六维交叉网（客×货×人×财×场×外）→ 四级真源分级；
- 第三层（动态选工具）：在商贸Bot 5 个本地机制技能中按定性动态挑选 1~3 个协同运行；
- 严格只读：PG FORCE RLS + transaction_read_only=on + 全整型分/Decimal + NULL != 0。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from statistics import median
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.auth.viewer import STAFF_ROLE_SET
from shangmao.diagnosis.chain_evidence import _assert_pg_readonly_transaction
from shangmao.diagnosis.engine import render_report_for_role
from shangmao.diagnosis.growth_skills import (
    _resolve_visible_store_db,
    diagnose_credit_stuffing_from_db,
    diagnose_hidden_churn_from_db,
    diagnose_whitespace_from_db,
)
from shangmao.diagnosis.models import (
    FORBIDDEN_AUTOMATED_ACTIONS,
    BusinessPosture,
    DiagnosisReport,
    NoiseFilterResult,
    RiskGrowthDualPath,
    build_risk_growth_dual_path,
)
from shangmao.diagnosis.people_supply_skill import diagnose_people_supply_from_db

PARADIGM_VERSION = "2.0.0"

ALL_SIX_DIMENSIONS: tuple[str, ...] = ("客", "货", "人", "财", "场", "外")

STAFF_ONLY_SKILLS: frozenset[str] = frozenset(
    {
        "credit_fueled_growth_or_stuffing",
        "sales_org_incentive_supply_diag",
    }
)

SKILL_DIMENSIONS_MAP: dict[str, tuple[str, ...]] = {
    "stocked_not_selling": ("客", "货", "场"),
    "sellable_not_sold_whitespace": ("客", "货", "财"),
    "apparent_churn_hidden_blocker": ("客", "人", "财"),
    "sales_org_incentive_supply_diag": ("人", "客", "财"),
    "credit_fueled_growth_or_stuffing": ("财", "客", "货"),
}

PROBLEM_TYPE_LABELS: dict[str, str] = {
    "single_point_anomaly": "单店销量异常",
    "repurchase_stall": "老店停购或假流失",
    "mix_whitespace": "好卖的品还没铺进去",
    "org_incentive_distortion": "业务员跟进或控供问题",
    "cash_credit_risk": "赊销欠款与压货风险",
}

OBJECT_TYPE_LABELS: dict[str, str] = {
    "store": "单家门店",
    "sku": "单个商品",
    "sales_rep": "业务员与团队",
    "region": "片区市场",
    "dealer_overall": "公司全盘",
}

_PROBLEM_RULES: tuple[tuple[str, tuple[tuple[str, int], ...]], ...] = (
    (
        "single_point_anomaly",
        (
            ("有货没卖动", 8),
            ("有货但没卖动", 8),
            ("卖不动", 6),
            ("扫码", 5),
            ("点单", 5),
            ("冰柜", 4),
            ("陈列", 4),
            ("售罄", 5),
            ("波动", 3),
            ("噪声", 4),
        ),
    ),
    (
        "repurchase_stall",
        (
            ("假流失", 8),
            ("停购", 6),
            ("超期未下单", 7),
            ("老店", 4),
            ("复购断档", 7),
            ("流失", 5),
            ("催单", 5),
            ("锁单", 5),
            ("退货", 3),
            ("压货消化", 6),
        ),
    ),
    (
        "mix_whitespace",
        (
            ("可卖未卖", 8),
            ("组合空白", 8),
            ("OBPPC", 7),
            ("obppc", 7),
            ("空白", 5),
            ("未铺", 6),
            ("产品组合", 6),
            ("规格", 4),
            ("扩品", 5),
        ),
    ),
    (
        "org_incentive_distortion",
        (
            ("主动控供", 9),
            ("主动降低", 8),
            ("不敢拜访", 8),
            ("坏账追责", 7),
            ("业务员", 5),
            ("换人", 6),
            ("换团队", 7),
            ("交接断档", 7),
            ("提成", 5),
            ("拜访", 4),
            ("挑肥拣瘦", 7),
        ),
    ),
    (
        "cash_credit_risk",
        (
            ("赊销", 8),
            ("虚假繁荣", 8),
            ("压货透支", 8),
            ("回款", 5),
            ("应收", 4),
            ("超授信", 6),
            ("冲量", 5),
            ("返利坎级", 6),
            ("放账", 6),
            ("现金流", 5),
        ),
    ),
)

_SKILL_SCORING_RULES: dict[str, tuple[tuple[str, int], ...]] = {
    "stocked_not_selling": (
        ("有货没卖动", 10),
        ("有货但没卖动", 10),
        ("没卖动", 7),
        ("卖不动", 6),
        ("扫码", 6),
        ("点单", 6),
        ("售罄", 6),
        ("冰柜", 5),
        ("陈列", 5),
        ("编码映射", 6),
    ),
    "sellable_not_sold_whitespace": (
        ("可卖未卖", 10),
        ("组合空白", 10),
        ("OBPPC", 8),
        ("obppc", 8),
        ("空白", 6),
        ("未铺", 6),
        ("产品组合", 6),
        ("扩品", 6),
        ("规格", 4),
        ("同业态", 5),
    ),
    "apparent_churn_hidden_blocker": (
        ("假流失", 10),
        ("超期未下单", 9),
        ("停购", 7),
        ("老店", 5),
        ("复购断档", 8),
        ("流失", 6),
        ("降价催单", 6),
        ("退货", 4),
        ("压货消化", 8),
        ("锁单", 6),
    ),
    "sales_org_incentive_supply_diag": (
        ("主动控供", 10),
        ("主动降低", 9),
        ("不敢拜访", 9),
        ("坏账追责", 8),
        ("换人", 7),
        ("换团队", 8),
        ("交接断档", 8),
        ("业务员", 6),
        ("提成", 6),
        ("拜访断档", 8),
        ("挑肥拣瘦", 8),
        ("人效", 5),
    ),
    "credit_fueled_growth_or_stuffing": (
        ("赊销", 10),
        ("虚假繁荣", 10),
        ("压货透支", 10),
        ("冲量", 7),
        ("返利坎级", 7),
        ("回款掉队", 8),
        ("回款", 5),
        ("放账", 7),
        ("开单大涨", 8),
        ("开单暴涨", 8),
        ("现金流", 5),
        ("应收", 4),
    ),
}

_OBJECT_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("store", ("门店", "老店", "单店", "客户", "售点", "网点")),
    ("sales_rep", ("业务员", "销售团队", "团队", "拜访", "换人")),
    ("sku", ("单品", "SKU", "sku", "规格", "包装", "无糖茶")),
    ("region", ("片区", "区域", "城市")),
    ("dealer_overall", ("经销商", "全盘", "公司")),
)

_CONFLICT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:超授信|高应收|欠款|账期|赊销).{0,20}(?:冲量|放货|旺季|增长|要货|供货)"),
    re.compile(
        r"(?:旺季|冲量|抢份额|返利坎级|价格战).{0,20}(?:保现金|控风险|控费|压货|现金流|回款)"
    ),
    re.compile(
        r"(?:保现金|控风险|守价).{0,14}(?:还是|vs|VS|与|或).{0,14}(?:放货|抢增长|冲量|抢份额|压货)"
    ),
)


@dataclass(frozen=True)
class MetaThinkingRoutingPlan:
    """步骤 1~3：问题定性、对象定性、动态挑选 1~3 个技能与冲突检测。"""

    paradigm_version: str
    problem_type: str
    problem_type_label: str
    analysis_object: str
    analysis_object_label: str
    selected_skill_ids: tuple[str, ...]
    blocked_by_role_skills: tuple[str, ...]
    conflict_hint_detected: bool
    business_posture: BusinessPosture

    def to_dict(self) -> dict[str, Any]:
        return {
            "paradigm_version": self.paradigm_version,
            "problem_type": self.problem_type,
            "problem_type_label": self.problem_type_label,
            "analysis_object": self.analysis_object,
            "analysis_object_label": self.analysis_object_label,
            "selected_skill_ids": list(self.selected_skill_ids),
            "blocked_by_role_skills": list(self.blocked_by_role_skills),
            "conflict_hint_detected": self.conflict_hint_detected,
            "business_posture": self.business_posture,
        }


def classify_query_and_select_skills(
    query: str,
    *,
    role: str = "boss",
    business_posture: BusinessPosture = "unspecified",
    max_skills: int = 3,
) -> MetaThinkingRoutingPlan:
    """确定性问题定性 + 动态挑选 1~3 个商贸Bot本地诊断技能（严守岗位权限边界）。"""
    q = str(query or "").strip()
    cap = max(1, min(int(max_skills or 3), 3))

    # 1. 定性问题类型
    pt_scores: list[tuple[int, str]] = []
    for ptype, rules in _PROBLEM_RULES:
        sc = sum(w for kw, w in rules if kw in q)
        if sc > 0:
            pt_scores.append((sc, ptype))
    pt_scores.sort(key=lambda x: (-x[0], x[1]))
    problem_type = pt_scores[0][1] if pt_scores else "repurchase_stall"

    # 2. 定性分析对象
    obj_scores: list[tuple[int, str]] = []
    for otype, kws in _OBJECT_RULES:
        sc = sum(1 for kw in kws if kw in q)
        if sc > 0:
            obj_scores.append((sc, otype))
    obj_scores.sort(key=lambda x: (-x[0], x[1]))
    analysis_object = obj_scores[0][1] if obj_scores else "store"

    # 3. 技能打分
    raw_scored: list[tuple[int, str]] = []
    for sid, rules in _SKILL_SCORING_RULES.items():
        sc = sum(w for kw, w in rules if kw in q)
        if sc > 0:
            raw_scored.append((sc, sid))
    raw_scored.sort(key=lambda x: (-x[0], x[1]))

    # 无直接命中时按定性给兜底组合
    if not raw_scored:
        default_map = {
            "single_point_anomaly": ["stocked_not_selling", "apparent_churn_hidden_blocker"],
            "repurchase_stall": [
                "apparent_churn_hidden_blocker",
                "sales_org_incentive_supply_diag",
            ],
            "mix_whitespace": ["sellable_not_sold_whitespace"],
            "org_incentive_distortion": [
                "sales_org_incentive_supply_diag",
                "apparent_churn_hidden_blocker",
            ],
            "cash_credit_risk": ["credit_fueled_growth_or_stuffing"],
        }
        fallback_ids = default_map.get(problem_type, ["apparent_churn_hidden_blocker"])
        raw_scored = [(5, sid) for sid in fallback_ids]

    # 角色门禁过滤：sales 岗位绝不调度仅管理岗可见的财务/人效审计技能
    is_staff = role in STAFF_ROLE_SET
    blocked: list[str] = []
    allowed_scored: list[tuple[int, str]] = []
    for sc, sid in raw_scored:
        if not is_staff and sid in STAFF_ONLY_SKILLS:
            blocked.append(sid)
            continue
        allowed_scored.append((sc, sid))

    if not allowed_scored:
        allowed_scored = [(3, "apparent_churn_hidden_blocker")]

    top_sc = allowed_scored[0][0]
    selected: list[str] = []
    for sc, sid in allowed_scored:
        if len(selected) >= cap:
            break
        if len(selected) == 0 or sc >= max(4, int(top_sc * 0.4)):
            selected.append(sid)

    # 若问题涉及老店假流失且管理岗有空位，自动协同挂载「人/组织行为」排查避免漏掉主动控供
    if (
        is_staff
        and "apparent_churn_hidden_blocker" in selected
        and "sales_org_incentive_supply_diag" not in selected
        and len(selected) < cap
        and any(k in q for k in ("业务员", "换人", "应收", "控供", "老店", "停购"))
    ):
        selected.append("sales_org_incentive_supply_diag")

    risk_kws = ("保现金", "控风险", "超授信", "高应收", "欠款", "账期", "赊销", "坏账")
    growth_kws = ("冲量", "放货", "旺季", "抢增长", "抢份额", "返利坎级", "压货")
    has_risk_kw = any(k in q for k in risk_kws)
    has_growth_kw = any(k in q for k in growth_kws)
    conflict_hint = bool(
        any(p.search(q) for p in _CONFLICT_PATTERNS) or (has_risk_kw and has_growth_kw)
    )

    return MetaThinkingRoutingPlan(
        paradigm_version=PARADIGM_VERSION,
        problem_type=problem_type,
        problem_type_label=PROBLEM_TYPE_LABELS[problem_type],
        analysis_object=analysis_object,
        analysis_object_label=OBJECT_TYPE_LABELS[analysis_object],
        selected_skill_ids=tuple(selected[:cap]),
        blocked_by_role_skills=tuple(blocked),
        conflict_hint_detected=conflict_hint,
        business_posture=business_posture,
    )


def evaluate_erp_noise_filter(
    session: Session,
    tenant_id: str,
    *,
    store_canonical_key: str,
    as_of_date: date,
    lookback_days: int = 90,
) -> NoiseFilterResult:
    """确定性 ERP 前置排噪层：检测一次性团购大单尖峰、数据断档与外部天气/节假盲区（严格只读）。"""
    _assert_pg_readonly_transaction(session)
    _ck, _store_name, cids, _cooler = _resolve_visible_store_db(
        session, tenant_id, store_canonical_key
    )
    start_d = as_of_date - timedelta(days=max(30, int(lookback_days)))

    rows = (
        session.execute(
            text(
                """
                WITH rev_order AS (
                    SELECT rv.original_doc_id,
                           COALESCE(
                               SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift
                                        THEN rl.base_qty ELSE 0 END),
                               0
                           ) AS rev_qty,
                           COALESCE(
                               SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift
                                        THEN rl.trade_qty * rl.trade_unit_price_cents
                                        ELSE 0 END),
                               0
                           ) AS rev_amt,
                           BOOL_OR(rl.line_id IS NULL) AS has_header_rev
                    FROM std_sales_orders rv
                    LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id
                    WHERE rv.tenant_id = :t AND rv.is_reversal
                      AND rv.order_status = 'confirmed'
                      AND rv.original_doc_id IS NOT NULL
                      AND rv.business_date <= :aod
                    GROUP BY rv.original_doc_id
                ),
                orig AS (
                    SELECT o.order_id, o.doc_no, o.business_date,
                           SUM(CASE WHEN NOT l.is_free_gift THEN l.base_qty ELSE 0 END)
                               AS orig_qty,
                           SUM(CASE WHEN NOT l.is_free_gift
                                    THEN l.trade_qty * l.trade_unit_price_cents ELSE 0 END)
                               AS orig_amt
                    FROM std_sales_orders o
                    JOIN std_sales_order_lines l ON l.order_id = o.order_id
                    WHERE o.tenant_id = :t
                      AND o.order_status = 'confirmed'
                      AND NOT o.is_reversal
                      AND COALESCE(o.delivery_store_id, o.billing_customer_id) = ANY(:cids)
                      AND o.business_date >= :d0 AND o.business_date <= :aod
                    GROUP BY o.order_id, o.doc_no, o.business_date
                )
                SELECT o.doc_no, o.business_date,
                       GREATEST(o.orig_amt - COALESCE(rv.rev_amt, 0), 0) AS ord_cents,
                       (o.orig_amt < COALESCE(rv.rev_amt, 0)) AS amt_over_rev
                FROM orig o
                LEFT JOIN rev_order rv ON rv.original_doc_id = o.order_id
                WHERE o.orig_qty > 0
                  AND NOT COALESCE(rv.has_header_rev, FALSE)
                  AND COALESCE(rv.rev_qty, 0) < o.orig_qty
                ORDER BY o.business_date ASC, o.order_id ASC
                """
            ),
            {"t": tenant_id, "cids": cids, "d0": start_d, "aod": as_of_date},
        )
        .mappings()
        .all()
    )

    noise_tags: list[str] = []
    ev_refs: list[str] = []
    notes: list[str] = []
    requires_hold = False

    over_rev_docs = [str(r["doc_no"]) for r in rows if r["amt_over_rev"]]
    if over_rev_docs:
        noise_tags.append("amount_over_reversal_clamped")
        ev_refs.extend(f"std_sales_orders#{doc_no}" for doc_no in over_rev_docs[:3])
        notes.append(
            f"存在 {len(over_rev_docs)} 笔部分红冲订单的冲销金额高于原单金额"
            f"（如 {over_rev_docs[0]}），已按 0 下限截断并单列待核，请财务核对原单与红冲价差。"
        )

    if len(rows) < 2:
        noise_tags.append("insufficient_baseline_data")
        notes.append(
            f"近 {max(30, int(lookback_days))} 天确认订单不足 2 笔，"
            "统计基线薄弱，严防偶发波动误判。"
        )
        requires_hold = True
    else:
        amts = [Decimal(str(r["ord_cents"] or 0)) for r in rows]
        pos_amts = [a for a in amts if a > Decimal("0")]
        if len(pos_amts) >= 3:
            med = Decimal(str(median(pos_amts)))
            max_row = max(rows, key=lambda r: Decimal(str(r["ord_cents"] or 0)))
            max_amt = Decimal(str(max_row["ord_cents"] or 0))
            if med > Decimal("0") and max_amt >= med * Decimal("3.0"):
                noise_tags.append("one_off_bulk_order_spike")
                ev_refs.append(f"std_sales_orders#{max_row['doc_no']}")
                notes.append(
                    f"检测到疑似一次性团购/备货大单 {max_row['doc_no']}"
                    "（金额达中位单额 3 倍以上），"
                    "后续消化期掉单须先排除大单透支噪声。"
                )

    external_missing_list = [
        "账本里没有天气、节假日和门口修路等外部记录，若赶上恶劣天气或修路须现场核实。",
    ]

    # 同租户参照门店大盘基线对照（排除目标门店，区分全区/全盘环境波动与单店独立问题）。
    # K03：先按观察日有效的本体片区（sales_region）绑定解析目标门店所属片区，参照集严格
    # 限定为同片区可比门店（基期/近期同一批门店）；缺片区时只能作全公司参考，并取消
    # 「主要是这家店自己的问题」单店因果断言。
    peer_cur_start = as_of_date - timedelta(days=29)
    peer_base_start = peer_cur_start - timedelta(days=60)
    target_natural_keys = session.execute(
        text(
            "SELECT ARRAY_AGG(DISTINCT natural_key) FROM v_canonical_customers"
            " WHERE tenant_id = :t AND canonical_key = :ck"
        ),
        {"t": tenant_id, "ck": _ck},
    ).scalar()
    area_keys = [str(_ck)] + [
        str(x) for x in (target_natural_keys or []) if x and str(x) != str(_ck)
    ]
    target_role_raw = session.execute(
        text(
            "SELECT customer_role FROM v_canonical_customers"
            " WHERE tenant_id = :t AND canonical_key = :ck LIMIT 1"
        ),
        {"t": tenant_id, "ck": _ck},
    ).scalar_one_or_none()
    target_role = str(target_role_raw) if target_role_raw else "terminal"
    area_row = (
        session.execute(
            text(
                """
                SELECT COALESCE(n.parent_node_key, n.node_key) AS area_key
                FROM ont_entity_dimension_bindings b
                JOIN ont_dimension_nodes n
                  ON n.tenant_id = b.tenant_id AND n.node_key = b.node_key
                WHERE b.tenant_id = :t
                  AND b.entity_type = 'customer'
                  AND b.dim_key = 'sales_region'
                  AND b.entity_key = ANY(CAST(:keys AS TEXT[]))
                  AND b.valid_from <= :d
                  AND (b.valid_to IS NULL OR :d <= b.valid_to)
                ORDER BY CASE WHEN b.entity_key = :ck THEN 0 ELSE 1 END,
                         b.valid_from DESC
                LIMIT 1
                """
            ),
            {"t": tenant_id, "ck": _ck, "keys": area_keys, "d": as_of_date},
        )
        .mappings()
        .first()
    )
    peer_area_key = str(area_row["area_key"]) if area_row else None
    # 两期均统计同一批在基期有订单的可见老店，排除新开店对近期订单数的影响。
    ro_key = session.info.get("_smb_ro_cache_key")
    if ro_key is not None:
        peers_cache = session.info.setdefault("_smb_ro_noise_peers", {})
        peers_k = (ro_key, tenant_id, peer_base_start, peer_cur_start, as_of_date, target_role)
        if peers_k not in peers_cache:
            peer_rows = (
                session.execute(
                    text(
                        """
                    WITH rev_order AS (
                        SELECT rv.original_doc_id,
                               COALESCE(
                                   SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift
                                            THEN rl.base_qty ELSE 0 END),
                                   0
                               ) AS rev_qty,
                               BOOL_OR(rl.line_id IS NULL) AS has_header_rev
                        FROM std_sales_orders rv
                        LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id
                        WHERE rv.tenant_id = :t
                          AND rv.is_reversal = TRUE
                          AND rv.order_status = 'confirmed'
                          AND rv.original_doc_id IS NOT NULL
                          AND rv.business_date <= :aod
                        GROUP BY rv.original_doc_id
                    ),
                    orig_order AS (
                        SELECT o.order_id, o.business_date, v.canonical_key, v.natural_key,
                               SUM(CASE WHEN NOT l.is_free_gift THEN l.base_qty ELSE 0 END)
                                   AS orig_qty
                        FROM std_sales_orders o
                        JOIN std_sales_order_lines l ON l.order_id = o.order_id
                        JOIN v_canonical_customers v
                          ON v.tenant_id = o.tenant_id
                         AND v.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                        WHERE o.tenant_id = :t
                          AND o.order_status = 'confirmed'
                          AND NOT o.is_reversal
                          AND v.customer_role = :target_role
                          AND o.business_date BETWEEN :b0 AND :aod
                        GROUP BY o.order_id, o.business_date, v.canonical_key, v.natural_key
                    ),
                    store_orders AS (
                        SELECT oo.canonical_key,
                               ARRAY_AGG(DISTINCT oo.natural_key) AS natural_keys,
                               COUNT(DISTINCT oo.order_id) FILTER (
                                   WHERE oo.business_date < :c0
                               ) AS before_n,
                               COUNT(DISTINCT oo.order_id) FILTER (
                                   WHERE oo.business_date >= :c0
                               ) AS now_n
                        FROM orig_order oo
                        LEFT JOIN rev_order ro ON ro.original_doc_id = oo.order_id
                        WHERE oo.orig_qty > 0
                          AND NOT COALESCE(ro.has_header_rev, FALSE)
                          AND COALESCE(ro.rev_qty, 0) < oo.orig_qty
                        GROUP BY oo.canonical_key
                        HAVING COUNT(DISTINCT oo.order_id) FILTER (WHERE oo.business_date < :c0) > 0
                    )
                    SELECT so.canonical_key,
                           so.before_n,
                           so.now_n,
                           ARRAY(
                               SELECT DISTINCT COALESCE(n.parent_node_key, n.node_key)
                               FROM ont_entity_dimension_bindings b
                               JOIN ont_dimension_nodes n
                                 ON n.tenant_id = b.tenant_id AND n.node_key = b.node_key
                               WHERE b.tenant_id = :t
                                 AND (b.entity_key = so.canonical_key
                                      OR b.entity_key = ANY(so.natural_keys))
                                 AND b.entity_type = 'customer'
                                 AND b.dim_key = 'sales_region'
                                 AND b.valid_from <= :aod
                                 AND (b.valid_to IS NULL OR :aod <= b.valid_to)
                           ) AS areas
                    FROM store_orders so
                    """
                    ),
                    {
                        "t": tenant_id,
                        "b0": peer_base_start,
                        "c0": peer_cur_start,
                        "aod": as_of_date,
                        "target_role": target_role,
                    },
                )
                .mappings()
                .all()
            )
            peers_cache[peers_k] = [
                (
                    str(r["canonical_key"]),
                    int(r["before_n"] or 0),
                    int(r["now_n"] or 0),
                    frozenset(str(a) for a in (r["areas"] or ())),
                )
                for r in peer_rows
            ]
        peer_base_stores = 0
        peer_base_orders = 0
        peer_cur_orders = 0
        for p_ck, b_n, n_n, areas in peers_cache[peers_k]:
            if p_ck == _ck:
                continue
            if peer_area_key is not None and peer_area_key not in areas:
                continue
            peer_base_stores += 1
            peer_base_orders += b_n
            peer_cur_orders += n_n
    else:
        peer_row = (
            session.execute(
                text(
                    """
                WITH rev_order AS (
                    SELECT rv.original_doc_id,
                           COALESCE(
                               SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift
                                        THEN rl.base_qty ELSE 0 END),
                               0
                           ) AS rev_qty,
                           BOOL_OR(rl.line_id IS NULL) AS has_header_rev
                    FROM std_sales_orders rv
                    LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id
                    WHERE rv.tenant_id = :t
                      AND rv.is_reversal = TRUE
                      AND rv.order_status = 'confirmed'
                      AND rv.original_doc_id IS NOT NULL
                      AND rv.business_date <= :aod
                    GROUP BY rv.original_doc_id
                ),
                orig_order AS (
                    SELECT o.order_id, o.business_date, v.tenant_id, v.canonical_key, v.natural_key,
                           SUM(CASE WHEN NOT l.is_free_gift THEN l.base_qty ELSE 0 END)
                               AS orig_qty
                    FROM std_sales_orders o
                    JOIN std_sales_order_lines l ON l.order_id = o.order_id
                    JOIN v_canonical_customers v
                      ON v.tenant_id = o.tenant_id
                     AND v.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                    WHERE o.tenant_id = :t AND o.order_status = 'confirmed' AND NOT o.is_reversal
                      AND v.customer_role = :target_role
                      AND o.business_date BETWEEN :b0 AND :aod
                      AND v.canonical_key <> :ck
                    GROUP BY o.order_id, o.business_date,
                             v.tenant_id, v.canonical_key, v.natural_key
                ),
                peers AS (
                    SELECT oo.canonical_key,
                           COUNT(DISTINCT oo.order_id) FILTER (
                               WHERE oo.business_date < :c0
                           ) AS before_n,
                           COUNT(DISTINCT oo.order_id) FILTER (
                               WHERE oo.business_date >= :c0
                           ) AS now_n
                    FROM orig_order oo
                    LEFT JOIN rev_order ro ON ro.original_doc_id = oo.order_id
                    WHERE oo.orig_qty > 0
                      AND NOT COALESCE(ro.has_header_rev, FALSE)
                      AND COALESCE(ro.rev_qty, 0) < oo.orig_qty
                      AND (CAST(:area AS TEXT) IS NULL OR EXISTS (
                          SELECT 1 FROM ont_entity_dimension_bindings b
                          JOIN ont_dimension_nodes n
                            ON n.tenant_id = b.tenant_id AND n.node_key = b.node_key
                          WHERE b.tenant_id = oo.tenant_id
                            AND (b.entity_key = oo.canonical_key
                                 OR b.entity_key = oo.natural_key)
                            AND b.entity_type = 'customer' AND b.dim_key = 'sales_region'
                            AND b.valid_from <= :aod AND (b.valid_to IS NULL OR :aod <= b.valid_to)
                            AND COALESCE(n.parent_node_key, n.node_key) = :area
                      ))
                    GROUP BY oo.canonical_key
                )
                SELECT COUNT(*) AS base_stores,
                       SUM(before_n) AS base_orders,
                       SUM(now_n) AS cur_orders
                FROM peers WHERE before_n > 0
                """
                ),
                {
                    "t": tenant_id,
                    "ck": _ck,
                    "b0": peer_base_start,
                    "c0": peer_cur_start,
                    "aod": as_of_date,
                    "area": peer_area_key,
                    "target_role": target_role,
                },
            )
            .mappings()
            .one()
        )
        peer_base_stores = int(peer_row["base_stores"] or 0)
        peer_base_orders = int(peer_row["base_orders"] or 0)
        peer_cur_orders = int(peer_row["cur_orders"] or 0)
    peer_checked = False
    peer_trend_summary: str | None = None
    peer_scope_is_region = peer_area_key is not None

    if peer_base_stores >= 3 and peer_base_orders >= 3:
        peer_checked = True
        base_per_30d = (Decimal(peer_base_orders) / Decimal("2")).quantize(Decimal("0.1"))
        peer_ratio = Decimal(peer_cur_orders) / base_per_30d if base_per_30d > 0 else Decimal("1")
        if peer_ratio <= Decimal("0.70"):
            noise_tags.append("regional_market_wide_dip")
            if peer_scope_is_region:
                peer_trend_summary = (
                    f"同片区其他 {peer_base_stores} 家店近 30 天合计下滑"
                    f"（近 30 天 {peer_cur_orders} 单，之前月均 {base_per_30d} 单），"
                    "可能是整体市场偏淡，不一定是这家店单独出事。"
                )
            else:
                peer_trend_summary = (
                    f"全公司其他 {peer_base_stores} 家店近 30 天合计下滑"
                    f"（近 30 天 {peer_cur_orders} 单，之前月均 {base_per_30d} 单），"
                    "该店未配置片区，这只是全公司参考，还不能断定是片区还是单店的原因。"
                )
            notes.append(peer_trend_summary)
        elif peer_scope_is_region:
            peer_trend_summary = (
                f"同片区其他 {peer_base_stores} 家店近 30 天合计未明显下滑"
                f"（近 30 天 {peer_cur_orders} 单，之前月均 {base_per_30d} 单），"
                "仍须核实本店的补货周期和现场情况。"
            )
            notes.append(peer_trend_summary)
        else:
            peer_trend_summary = (
                f"全公司其他 {peer_base_stores} 家店近 30 天合计未明显下滑"
                f"（近 30 天 {peer_cur_orders} 单，之前月均 {base_per_30d} 单），"
                "但未按片区对照，只能作全公司参考，不能据此断定是这家店单独出问题。"
            )
            notes.append(peer_trend_summary)
    elif peer_scope_is_region:
        external_missing_list.append(
            "同片区可对照的门店不到 3 家，暂时不好判断是全区变淡还是单店出问题。"
        )
    else:
        external_missing_list.append(
            "该店未配置片区档案，全公司口径可对照门店也不足 3 家，"
            "暂时不好判断是整体变淡还是单店出问题。"
        )

    if not peer_scope_is_region:
        external_missing_list.append(
            "该店缺少观察日有效的片区档案，以上大盘对照仅为可见范围参考，不能据此做单店归因。"
        )

    if not peer_checked:
        notes.append("可比门店不足，暂无法判断是整体波动还是单店问题。")

    return NoiseFilterResult(
        checked=True,
        noise_detected=bool(noise_tags),
        noise_tags=tuple(noise_tags),
        adjusted_baseline_note=" ".join(notes),
        requires_restraint_hold=requires_hold,
        evidence_refs=tuple(ev_refs),
        external_context_missing=tuple(external_missing_list),
        peer_baseline_checked=peer_checked,
        peer_store_count=peer_base_stores,
        peer_trend_summary=peer_trend_summary,
    )


@dataclass(frozen=True)
class MetaThinkingDiagnosisResult:
    """商贸Bot 元思考统一只读输出：排噪 + 动态选 1~3 个技能 + 六维盲区 + 老板双路径拍板。"""

    case_id: str
    store_canonical_key: str
    as_of_date: date
    routing_plan: MetaThinkingRoutingPlan
    noise_filter: NoiseFilterResult
    executed_reports: tuple[dict[str, Any], ...]
    skipped_skills: tuple[dict[str, str], ...]
    six_dimensions_covered: tuple[str, ...]
    blindspot_dimensions: tuple[str, ...]
    missing_data_blindspots: tuple[str, ...]
    risk_growth_dual_path: RiskGrowthDualPath | None
    primary_report: DiagnosisReport | None = None
    read_only: bool = True
    auto_writeback_allowed: bool = False
    is_business_acceptance: bool = False
    forbidden_automated_actions: tuple[str, ...] = FORBIDDEN_AUTOMATED_ACTIONS

    def to_dict(self) -> dict[str, Any]:
        return {
            "paradigm_version": self.routing_plan.paradigm_version,
            "case_id": self.case_id,
            "store_canonical_key": self.store_canonical_key,
            "as_of_date": self.as_of_date.isoformat(),
            "read_only": self.read_only,
            "auto_writeback_allowed": self.auto_writeback_allowed,
            "is_business_acceptance": self.is_business_acceptance,
            "forbidden_automated_actions": list(self.forbidden_automated_actions),
            "routing_plan": self.routing_plan.to_dict(),
            "noise_filter": self.noise_filter.to_dict(),
            "executed_reports": list(self.executed_reports),
            "skipped_skills": list(self.skipped_skills),
            "six_dimensions_covered": list(self.six_dimensions_covered),
            "blindspot_dimensions": list(self.blindspot_dimensions),
            "missing_data_blindspots": list(self.missing_data_blindspots),
            "risk_growth_dual_path": (
                self.risk_growth_dual_path.to_dict() if self.risk_growth_dual_path else None
            ),
        }


def run_meta_thinking_diagnosis_from_db(
    session: Session,
    tenant_id: str,
    *,
    query: str,
    store_canonical_key: str,
    as_of_date: date,
    role: str = "boss",
    case_id: str = "META-DIAG",
    canonical_sku: str | None = None,
    window_start: date | None = None,
    window_end: date | None = None,
    baseline_start: date | None = None,
    baseline_end: date | None = None,
    lookback_days: int = 180,
    credit_limit_cents: int | None = None,
    business_posture: BusinessPosture = "unspecified",
    max_skills: int = 3,
    as_known_at: datetime | None = None,
    config_dir: Path | None = None,
) -> MetaThinkingDiagnosisResult:
    """统一元思考只读编排入口：FORCE RLS + 排噪 + 动态执行 1~3 个技能 + 汇总盲区与双路径。"""
    _assert_pg_readonly_transaction(session)
    plan = classify_query_and_select_skills(
        query,
        role=role,
        business_posture=business_posture,
        max_skills=max_skills,
    )
    noise = evaluate_erp_noise_filter(
        session,
        tenant_id,
        store_canonical_key=store_canonical_key,
        as_of_date=as_of_date,
    )

    eff_win_end = window_end or (as_of_date + timedelta(days=1))
    eff_win_start = window_start or (eff_win_end - timedelta(days=30))
    eff_base_end = baseline_end or eff_win_start
    eff_base_start = baseline_start or (eff_base_end - timedelta(days=30))

    raw_reports: list[DiagnosisReport] = []
    skipped: list[dict[str, str]] = []
    covered_dims: set[str] = {"外"}  # 排噪层已显式校验并披露外部环境盲区
    blindspots: list[str] = list(noise.external_context_missing)

    for sid in plan.blocked_by_role_skills:
        skipped.append(
            {
                "skill_id": sid,
                "reason": (
                    f"当前岗位（{role}）无权调用财务/组织审计技能 {sid}，已按最小权限隔离跳过。"
                ),
            }
        )

    for sid in plan.selected_skill_ids:
        if sid == "stocked_not_selling":
            skipped.append(
                {
                    "skill_id": sid,
                    "reason": (
                        "未提供终端 POS/扫码点单快照参数；"
                        "请改用 /api/v2/diagnosis/mechanism 传入终端观测快照。"
                    ),
                }
            )
            blindspots.append("缺少门店终端扫码点单与 POS 动销快照，无法确认有货不动销的入口断点。")
            continue

        if sid == "sellable_not_sold_whitespace":
            if not canonical_sku:
                skipped.append(
                    {
                        "skill_id": sid,
                        "reason": (
                            "未指定 canonical_sku，跳过单品可卖未卖空白排查（绝不瞎猜目标规格）。"
                        ),
                    }
                )
                blindspots.append(
                    "未指定目标商品规格编码 canonical_sku，待补充后可跑可卖未卖空白。"
                )
                continue
            rep = diagnose_whitespace_from_db(
                session,
                tenant_id,
                case_id=f"{case_id}-WS",
                store_canonical_key=store_canonical_key,
                canonical_sku=canonical_sku,
                window_start=eff_win_start,
                window_end=eff_win_end,
                role=role,
                credit_limit_cents=credit_limit_cents,
                business_posture=business_posture,
            )
            raw_reports.append(rep)
        elif sid == "apparent_churn_hidden_blocker":
            rep = diagnose_hidden_churn_from_db(
                session,
                tenant_id,
                case_id=f"{case_id}-CHURN",
                store_canonical_key=store_canonical_key,
                as_of_date=as_of_date,
                role=role,
                lookback_days=lookback_days,
                credit_limit_cents=credit_limit_cents,
                business_posture=business_posture,
                config_dir=config_dir,
            )
            raw_reports.append(rep)
        elif sid == "sales_org_incentive_supply_diag":
            rep = diagnose_people_supply_from_db(
                session,
                tenant_id,
                case_id=f"{case_id}-PEOPLE",
                store_canonical_key=store_canonical_key,
                as_of_date=as_of_date,
                role=role,
                credit_limit_cents=credit_limit_cents,
                business_posture=business_posture,
                as_known_at=as_known_at,
            )
            raw_reports.append(rep)
        elif sid == "credit_fueled_growth_or_stuffing":
            rep = diagnose_credit_stuffing_from_db(
                session,
                tenant_id,
                case_id=f"{case_id}-CREDIT",
                store_canonical_key=store_canonical_key,
                baseline_start=eff_base_start,
                baseline_end=eff_base_end,
                current_start=eff_win_start,
                current_end=eff_win_end,
                role=role,
                business_posture=business_posture,
            )
            raw_reports.append(rep)

        for d in SKILL_DIMENSIONS_MAP.get(sid, ()):
            covered_dims.add(d)

    # 聚合双路径拍板、盲区与按角色脱敏输出
    rendered_reports: list[dict[str, Any]] = []
    chosen_dual: RiskGrowthDualPath | None = None
    for rep in raw_reports:
        for d in rep.six_dimensions_covered or SKILL_DIMENSIONS_MAP.get(rep.skill_id, ()):
            covered_dims.add(d)
        for b in rep.missing_data_blindspots:
            if b not in blindspots:
                blindspots.append(b)
        if (
            chosen_dual is None
            and rep.risk_growth_dual_path is not None
            and rep.risk_growth_dual_path.triggered
        ):
            chosen_dual = rep.risk_growth_dual_path
        rendered = render_report_for_role(rep, role)
        rendered["noise_filter"] = noise.to_dict()
        rendered_reports.append(rendered)

    # 若提问本身含保现金 vs 冲量权衡且子技能未构建双路径，按管理岗合规要求补齐双路径
    if chosen_dual is None and plan.conflict_hint_detected and role in STAFF_ROLE_SET:
        ctype = (
            "stuffing_vs_rebate_tier"
            if "credit_fueled_growth_or_stuffing" in plan.selected_skill_ids
            else "credit_risk_vs_peak_growth"
        )
        chosen_dual = build_risk_growth_dual_path(
            conflict_type=ctype,
            business_posture=business_posture,
        )

    cov_ordered = tuple(d for d in ALL_SIX_DIMENSIONS if d in covered_dims)
    blind_dims = tuple(d for d in ALL_SIX_DIMENSIONS if d not in covered_dims)

    return MetaThinkingDiagnosisResult(
        case_id=case_id,
        store_canonical_key=store_canonical_key,
        as_of_date=as_of_date,
        routing_plan=plan,
        noise_filter=noise,
        executed_reports=tuple(rendered_reports),
        skipped_skills=tuple(skipped),
        six_dimensions_covered=cov_ordered,
        blindspot_dimensions=blind_dims,
        missing_data_blindspots=tuple(blindspots),
        risk_growth_dual_path=chosen_dual,
        primary_report=(raw_reports[0] if raw_reports else None),
    )
