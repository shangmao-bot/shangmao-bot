"""三本体 L1 共享探针与身份净身核心库（唯一口径，供首日三张决策卡与人效诊断共用）。

严格遵循 Claude 四轮对抗评审终审 PASS 规格：
1. 员工清洗顺序：剥离手机号 -> 分隔符拆词 -> 整词交替式占位符正则（绝不误杀纯数字工号 `0231`
   与英文名 `Leon`/`Noel`）；
2. 内勤集中录单自动标定：单 `salesman_ref`/`creator_ref` 占观察窗单量 > 60% 且跨 >= 3 条线路
   （缺线路时以跨 >= 3 名不同主档业务员兜底）自动标定为内勤集中录单账号并从归属漂移告警豁免；
3. L1 首屏严格只出 3 张高价值决策卡（零空壳、100% 真数据）：
   - 卡 1「数据与员工地基净身」：同名异码重复客户 Top 5、内部/散客池、未归一员工、内勤集中录单；
   - 卡 2「老板首日特例豁免引导」：100% 纯事实排序（赠品/大单 Top 5、连锁/二批），零统计比价；
   - 卡 3「归属待对齐 Top 20」：限 erp_master、排除 name_fallback/未归一/内勤、有效单 >= 4 笔；
4. 补充客观底盘（默认折叠）：门店帕累托 A/B/C 分级 + 可选应收 Top/超期仍发货清单（绝不虚构 DSO）；
5. 仅限管理岗（STAFF_ROLES）调用，业务员严禁读取，且措辞保持中性业务语言（零员工排行/监控）。
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.db.session import STAFF_ROLES
from shangmao.reconcile.snapshots import balance_snapshot, effective_on

PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
REP_SPLIT_RE = re.compile(r"[,，、;；/|]+")
PLACEHOLDER_REP_RE = re.compile(r"^(?:无|暂无|待分配|空|none|null|-+|—+)$", re.IGNORECASE)
_SURROUND_PUNCT = " \t\r\n()（）[]【】:：·'\"`"
_DISAMBIG_SUFFIX_RE = re.compile(r"\s*(?:\([^()]+\)|（[^（）]+）)\s*$")
_INTERNAL_CUST_RE = re.compile(r"散客|测试|内部|样品|自用|员工|临时户|现金客|零散")

MIN_DRIFT_ORDERS = 4
CENTRALIZED_CLERK_SHARE_THRESHOLD = 0.60
CENTRALIZED_CLERK_MIN_ROUTES = 3


def clean_rep_tokens(raw: str | None) -> list[str]:
    """清洗业务员/制单人字段：先剥离手机号，再按分隔符拆分，再用整词占位符正则过滤。

    绝不误杀纯数字工号（如 `0231`）与英文名（如 `Leon` / `Noel`）。
    """
    if not raw:
        return []
    stripped_phone = PHONE_RE.sub(" ", str(raw))
    tokens: list[str] = []
    seen: set[str] = set()
    for part in REP_SPLIT_RE.split(stripped_phone):
        tok = part.strip(_SURROUND_PUNCT)
        if not tok:
            continue
        if PLACEHOLDER_REP_RE.match(tok):
            continue
        if tok not in seen:
            seen.add(tok)
            tokens.append(tok)
    return tokens


def clean_single_rep_ref(raw: str | None) -> str:
    """提取订单开单人/制单人的首选清洗标识（多个时取首个非占位符词元）。"""
    toks = clean_rep_tokens(raw)
    return toks[0] if toks else ""


def ownership_drift_fingerprint(customer_natural_key: str, actual_rep: str) -> str:
    """生成“属临时帮忙”拒绝指纹（写入 ont_rejected_candidates 后永不再推）。"""
    material = f"ownership_drift|{customer_natural_key}|{actual_rep}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def duplicate_customer_fingerprint(norm_name: str, codes: list[str]) -> str:
    material = f"dup_customer|{norm_name}|{'|'.join(sorted(codes))}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CentralizedClerkInfo:
    actor_ref: str
    order_count: int
    total_window_orders: int
    order_share: float
    distinct_routes: int
    distinct_master_reps: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "actor_ref": self.actor_ref,
            "order_count": self.order_count,
            "total_window_orders": self.total_window_orders,
            "order_share_pct": round(self.order_share * 100.0, 1),
            "distinct_routes": self.distinct_routes,
            "distinct_master_reps": self.distinct_master_reps,
        }


def _load_rep_alias_map(session: Session, tenant_id: str) -> dict[str, str]:
    """读取 ont_entity_aliases(entity_type='rep', status='confirmed') 别名映射（确定性排序）。"""
    rows = session.execute(
        text(
            "SELECT alias_text, entity_key FROM ont_entity_aliases"
            " WHERE tenant_id = :t AND entity_type = 'rep'"
            "   AND scope = 'company' AND status = 'confirmed'"
            " ORDER BY confirmed_at ASC, alias_key ASC"
        ),
        {"t": tenant_id},
    ).all()
    mapping: dict[str, str] = {}
    for alias_txt, ent_key in rows:
        a = str(alias_txt or "").strip()
        ek = str(ent_key or "").strip()
        if ek.startswith("rep:"):
            ek = ek[4:]
        if a and ek:
            mapping[a] = ek
    return mapping


def _load_known_master_reps(session: Session, tenant_id: str) -> set[str]:
    """读取主档已存在的规范业务员标识（erp_master / admin_grant + ont_entity_aliases 目标）。"""
    reps = {
        str(r[0]).strip()
        for r in session.execute(
            text(
                "SELECT DISTINCT rep_user_id FROM std_assignments"
                " WHERE tenant_id = :t AND assignment_source IN ('erp_master', 'admin_grant')"
            ),
            {"t": tenant_id},
        ).all()
        if str(r[0] or "").strip()
    }
    alias_targets = {
        str(r[0])[4:] if str(r[0]).startswith("rep:") else str(r[0])
        for r in session.execute(
            text(
                "SELECT DISTINCT entity_key FROM ont_entity_aliases"
                " WHERE tenant_id = :t AND entity_type = 'rep' AND status = 'confirmed'"
            ),
            {"t": tenant_id},
        ).all()
        if str(r[0] or "").strip()
    }
    return reps | alias_targets


def resolve_rep_identity(
    raw_ref: str,
    alias_map: dict[str, str],
    known_reps: set[str],
) -> tuple[str | None, bool]:
    """将原始开单人文本归一为规范 rep_user_id；返回 (resolved_rep, is_mapped)。"""
    cleaned = clean_single_rep_ref(raw_ref)
    if not cleaned:
        return None, False
    if cleaned in alias_map:
        return alias_map[cleaned], True
    if cleaned in known_reps:
        return cleaned, True
    return cleaned, False


def detect_centralized_clerks(
    session: Session,
    tenant_id: str,
    *,
    window_start: date | None = None,
    window_end: date | None = None,
) -> list[CentralizedClerkInfo]:
    """自动标定内勤集中录单：单人占窗内单量 > 60% 且跨 >= 3 条线路（或 >= 3 名主档业务员）。"""
    params: dict[str, Any] = {"t": tenant_id}
    date_cond = ""
    if window_start is not None:
        date_cond += " AND o.business_date >= :d0"
        params["d0"] = window_start
    if window_end is not None:
        date_cond += " AND o.business_date <= :d1"
        params["d1"] = window_end

    params["d1"] = window_end
    rows = session.execute(
        text(
            "SELECT o.order_id, COALESCE(NULLIF(btrim(a.salesman_ref), ''), btrim(a.creator_ref))"
            "       AS actor_ref,"
            "       COALESCE(NULLIF(btrim(o.route_name), ''), '') AS route_name,"
            "       COALESCE(asn.rep_user_id, '') AS master_rep"
            " FROM std_sales_orders o"
            " JOIN std_sales_order_actors a"
            "   ON a.tenant_id = o.tenant_id AND a.order_id = o.order_id"
            " LEFT JOIN std_assignments asn"
            "   ON asn.tenant_id = o.tenant_id"
            "  AND asn.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)"
            "  AND asn.valid_from <= COALESCE(CAST(:d1 AS date), CURRENT_DATE)"
            "  AND (asn.valid_to IS NULL"
            "       OR asn.valid_to >= COALESCE(CAST(:d1 AS date), CURRENT_DATE))"
            "  AND asn.assignment_source = 'erp_master'"
            " WHERE o.tenant_id = :t"
            "   AND o.order_status = 'confirmed'"
            "   AND NOT o.is_reversal"
            f"  {date_cond}"
        ),
        params,
    ).all()

    actor_orders: dict[str, set[int]] = defaultdict(set)
    actor_routes: dict[str, set[str]] = defaultdict(set)
    actor_master_reps: dict[str, set[str]] = defaultdict(set)
    all_orders: set[int] = set()

    for oid_raw, raw_actor, route, mrep in rows:
        oid = int(oid_raw)
        actor = clean_single_rep_ref(str(raw_actor or ""))
        if not actor:
            continue
        all_orders.add(oid)
        actor_orders[actor].add(oid)
        if str(route or "").strip():
            actor_routes[actor].add(str(route).strip())
        if str(mrep or "").strip():
            actor_master_reps[actor].add(str(mrep).strip())

    total_orders = len(all_orders)
    if total_orders == 0:
        return []

    detected: list[CentralizedClerkInfo] = []
    for actor, oids in sorted(actor_orders.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        cnt = len(oids)
        share = cnt / total_orders
        r_cnt = len(actor_routes[actor])
        m_cnt = len(actor_master_reps[actor])
        if share > CENTRALIZED_CLERK_SHARE_THRESHOLD and (
            r_cnt >= CENTRALIZED_CLERK_MIN_ROUTES or m_cnt >= CENTRALIZED_CLERK_MIN_ROUTES
        ):
            detected.append(
                CentralizedClerkInfo(
                    actor_ref=actor,
                    order_count=cnt,
                    total_window_orders=total_orders,
                    order_share=share,
                    distinct_routes=r_cnt,
                    distinct_master_reps=m_cnt,
                )
            )
    return detected


def probe_ownership_alignment(
    session: Session,
    tenant_id: str,
    *,
    as_of_date: date | None = None,
    window_days: int = 90,
    limit: int = 20,
    customer_ids: list[int] | None = None,
) -> dict[str, Any]:
    """唯一共享探针：名义档案归属(erp_master) vs 实际开单人偏差 Top N。

    被 L1 卡 3 与 `people_supply_skill.py` 共同调用，确保单一真相口径。
    """
    alias_map = _load_rep_alias_map(session, tenant_id)
    known_reps = _load_known_master_reps(session, tenant_id)

    end_d = as_of_date
    if end_d is None:
        max_d = session.scalar(
            text(
                "SELECT MAX(business_date) FROM std_sales_orders"
                " WHERE tenant_id = :t AND order_status = 'confirmed' AND NOT is_reversal"
            ),
            {"t": tenant_id},
        )
        end_d = max_d if isinstance(max_d, date) else date.today()
    start_d = end_d - timedelta(days=max(7, int(window_days)))

    clerks = detect_centralized_clerks(
        session, tenant_id, window_start=start_d, window_end=end_d
    )
    clerk_refs = {c.actor_ref for c in clerks}

    rejected_fps = set(
        session.scalars(
            text(
                "SELECT fingerprint FROM ont_rejected_candidates"
                " WHERE tenant_id = :t AND link_type = 'OWNERSHIP_DRIFT'"
            ),
            {"t": tenant_id},
        ).all()
    )

    # 统计因缺少外部客户编码(name_fallback)被明文排除出归属漂移探针的客户数
    name_fallback_excluded = int(
        session.scalar(
            text(
                "SELECT COUNT(*) FROM std_customers"
                " WHERE tenant_id = :t AND key_quality = 'name_fallback'"
            ),
            {"t": tenant_id},
        )
        or 0
    )

    params: dict[str, Any] = {"t": tenant_id, "d0": start_d, "d1": end_d}
    cid_filter = ""
    if customer_ids:
        cid_filter = " AND c.customer_id = ANY(:cids)"
        params["cids"] = list(customer_ids)

    # 统计数据充分性：观察窗订单数、开单人覆盖数、在效主档/历史归属数（绝不缺数据时假报“一致”）
    cov_row = session.execute(
        text(
            "SELECT COUNT(DISTINCT o.order_id) AS total_orders,"
            "       COUNT(DISTINCT act.order_id) AS orders_with_actors"
            " FROM std_sales_orders o"
            " LEFT JOIN std_sales_order_actors act"
            "   ON act.tenant_id = o.tenant_id AND act.order_id = o.order_id"
            "  AND (btrim(act.salesman_ref) <> '' OR btrim(act.creator_ref) <> '')"
            " WHERE o.tenant_id = :t"
            "   AND o.order_status = 'confirmed'"
            "   AND NOT o.is_reversal"
            "   AND o.business_date >= :d0 AND o.business_date <= :d1"
        ),
        {"t": tenant_id, "d0": start_d, "d1": end_d},
    ).one()
    total_window_orders = int(cov_row[0] or 0)
    orders_with_actors = int(cov_row[1] or 0)
    actor_coverage_ratio = (
        round(orders_with_actors / total_window_orders, 4) if total_window_orders > 0 else 0.0
    )

    asn_cov = session.execute(
        text(
            "SELECT COUNT(*) FILTER (WHERE assignment_source IN ('erp_master', 'admin_grant'))"
            "           AS master_cnt,"
            "       COUNT(*) FILTER (WHERE assignment_source = 'legacy_unknown') AS legacy_cnt"
            " FROM std_assignments"
            " WHERE tenant_id = :t"
            "   AND valid_from <= :d1 AND (valid_to IS NULL OR valid_to >= :d1)"
        ),
        {"t": tenant_id, "d1": end_d},
    ).one()
    active_master_assignments = int(asn_cov[0] or 0)
    active_legacy_assignments = int(asn_cov[1] or 0)

    # 强制门禁：
    # 1) 仅纳入 assignment_source = 'erp_master' 且 valid_to IS NULL 的有效主档归属；
    # 2) 明文排除 key_quality = 'name_fallback' 客户；
    # 3) 金额聚合子查询下推日期窗与可选 customer_ids 过滤，杜绝全表扫描。
    rows = session.execute(
        text(
            "WITH rev_order AS ("
            "    SELECT rv.original_doc_id AS order_id,"
            "           BOOL_OR(rl.line_id IS NULL) AS has_header_rev,"
            "           COALESCE(SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift"
            "                             THEN rl.base_qty ELSE 0 END), 0) AS rev_qty,"
            "           COALESCE(SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift"
            "                             THEN rl.trade_qty * rl.trade_unit_price_cents"
            "                             ELSE 0 END), 0) AS rev_amt"
            "    FROM std_sales_orders rv"
            "    LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id"
            "    WHERE rv.tenant_id = :t AND rv.is_reversal"
            "      AND rv.order_status = 'confirmed'"
            "      AND rv.original_doc_id IS NOT NULL"
            "      AND rv.business_date <= :d1"
            "    GROUP BY rv.original_doc_id"
            "), orig_agg AS ("
            "    SELECT o.order_id,"
            "           SUM(CASE WHEN NOT l.is_free_gift THEN l.base_qty ELSE 0 END) AS orig_qty,"
            "           SUM(CASE WHEN NOT l.is_free_gift"
            "                    THEN l.trade_qty * l.trade_unit_price_cents ELSE 0 END)"
            "               AS orig_amt"
            "    FROM std_sales_orders o"
            "    JOIN std_sales_order_lines l ON l.order_id = o.order_id"
            "    WHERE o.tenant_id = :t AND o.order_status = 'confirmed' AND NOT o.is_reversal"
            "      AND o.business_date >= :d0 AND o.business_date <= :d1"
            "    GROUP BY o.order_id"
            "), scoped_orders AS ("
            "    SELECT o.order_id, c.customer_id, c.source_system, c.external_code, c.name,"
            "           asn.rep_user_id AS nominal_rep,"
            "           COALESCE(NULLIF(btrim(act.salesman_ref), ''), btrim(act.creator_ref))"
            "               AS raw_actor,"
            "           GREATEST(oa.orig_amt - COALESCE(ro.rev_amt, 0), 0) AS amt_cents"
            "    FROM std_sales_orders o"
            "    JOIN orig_agg oa ON oa.order_id = o.order_id"
            "    LEFT JOIN rev_order ro ON ro.order_id = o.order_id"
            "    JOIN std_sales_order_actors act"
            "      ON act.tenant_id = o.tenant_id AND act.order_id = o.order_id"
            "    JOIN std_customers c"
            "      ON c.tenant_id = o.tenant_id"
            "     AND c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)"
            "    JOIN std_assignments asn"
            "      ON asn.tenant_id = c.tenant_id"
            "     AND asn.customer_id = c.customer_id"
            "     AND asn.valid_from <= :d1"
            "     AND (asn.valid_to IS NULL OR asn.valid_to >= :d1)"
            "     AND asn.assignment_source = 'erp_master'"
            "    WHERE o.tenant_id = :t"
            "      AND o.order_status = 'confirmed'"
            "      AND NOT o.is_reversal"
            "      AND c.key_quality = 'external_code'"
            "      AND o.business_date >= :d0 AND o.business_date <= :d1"
            "      AND oa.orig_qty > 0"
            "      AND NOT COALESCE(ro.has_header_rev, FALSE)"
            "      AND COALESCE(ro.rev_qty, 0) < oa.orig_qty"
            f"     {cid_filter}"
            ")"
            " SELECT so.customer_id, so.source_system, so.external_code, so.name,"
            "        so.nominal_rep, so.order_id, so.raw_actor,"
            "        COALESCE(so.amt_cents, 0) AS order_amt_cents"
            " FROM scoped_orders so"
        ),
        params,
    ).all()

    unmapped_counter: Counter[str] = Counter()
    phone_only_actor_orders = 0
    # 按客户聚合名义归属集与实际开单人计数/金额
    cust_meta: dict[int, dict[str, Any]] = {}
    cust_nominal_reps: dict[int, set[str]] = defaultdict(set)
    cust_actor_orders: dict[int, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
    cust_actor_amt: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    seen_order_amt: set[tuple[int, str, int]] = set()

    for cid_raw, src_sys, ext_code, cname, nom_rep, oid_raw, raw_actor, amt_raw in rows:
        cid = int(cid_raw)
        oid = int(oid_raw)
        cust_meta[cid] = {
            "customer_id": cid,
            "external_code": str(ext_code or ""),
            "customer_name": str(cname),
            "customer_natural_key": f"cust:{src_sys}:{ext_code}",
        }
        nom_clean = clean_single_rep_ref(str(nom_rep or "")) or str(nom_rep or "").strip()
        nom_resolved = alias_map.get(nom_clean, nom_clean)
        if nom_resolved:
            cust_nominal_reps[cid].add(nom_resolved)

        raw_actor_txt = str(raw_actor or "").strip()
        cleaned_actor = clean_single_rep_ref(raw_actor_txt)
        if not cleaned_actor:
            if raw_actor_txt and PHONE_RE.search(raw_actor_txt):
                phone_only_actor_orders += 1
            continue
        if cleaned_actor in clerk_refs:
            continue
        resolved_actor, is_mapped = resolve_rep_identity(cleaned_actor, alias_map, known_reps)
        if not is_mapped or resolved_actor is None:
            unmapped_counter[cleaned_actor] += 1
            continue
        if resolved_actor in clerk_refs:
            continue

        cust_actor_orders[cid][resolved_actor].add(oid)
        dedup_k = (cid, resolved_actor, oid)
        if dedup_k not in seen_order_amt:
            seen_order_amt.add(dedup_k)
            cust_actor_amt[cid][resolved_actor] += int(amt_raw or 0)

    candidates: list[dict[str, Any]] = []
    for cid, actor_map in cust_actor_orders.items():
        nominal_set = cust_nominal_reps[cid]
        if not nominal_set:
            continue
        total_valid_orders = len({oid for oids in actor_map.values() for oid in oids})
        if total_valid_orders < MIN_DRIFT_ORDERS:
            continue
        # 找出非名义归属且单数最多的实际开单人
        drift_actors = [
            (rep, len(oids), cust_actor_amt[cid][rep])
            for rep, oids in actor_map.items()
            if rep not in nominal_set and len(oids) >= MIN_DRIFT_ORDERS
        ]
        if not drift_actors:
            continue
        drift_actors.sort(key=lambda x: (-x[2], -x[1], x[0]))
        top_rep, drift_cnt, drift_amt = drift_actors[0]
        meta = cust_meta[cid]
        fp = ownership_drift_fingerprint(meta["customer_natural_key"], top_rep)
        if fp in rejected_fps:
            continue
        candidates.append(
            {
                "customer_id": cid,
                "external_code": meta["external_code"],
                "customer_name": meta["customer_name"],
                "customer_natural_key": meta["customer_natural_key"],
                "nominal_reps": sorted(nominal_set),
                "actual_rep": top_rep,
                "drift_order_count": drift_cnt,
                "total_window_orders": total_valid_orders,
                "affected_sales_cents": drift_amt,
                "rejection_fingerprint": fp,
            }
        )

    candidates.sort(
        key=lambda x: (
            -int(x["affected_sales_cents"]),
            -int(x["drift_order_count"]),
            str(x["customer_name"]),
        )
    )
    insufficient_reasons: list[str] = []
    if total_window_orders == 0:
        insufficient_reasons.append("观察窗内暂无已确认销售订单")
    elif orders_with_actors == 0 or actor_coverage_ratio < 0.2:
        insufficient_reasons.append(
            f"开单人伴生表覆盖率仅 {round(actor_coverage_ratio * 100, 1)}%"
            f"（{orders_with_actors}/{total_window_orders} 单），数据不足无法判断归属偏差"
        )
    if active_master_assignments == 0:
        if active_legacy_assignments > 0:
            insufficient_reasons.append(
                f"当前 {active_legacy_assignments} 条存量归属尚未完成主档溯源（legacy_unknown），"
                "请重导门店主档后再核对"
            )
        else:
            insufficient_reasons.append("当前缺少有效的门店主档归属（erp_master=0），无法比对名义归属")
    data_sufficiency = "insufficient_data" if insufficient_reasons else "sufficient"

    return {
        "window_start": start_d.isoformat(),
        "window_end": end_d.isoformat(),
        "items": candidates[: max(1, int(limit))],
        "total_detected": len(candidates),
        "dismissed_count": len(rejected_fps),
        "total_window_orders": total_window_orders,
        "orders_with_actors": orders_with_actors,
        "actor_coverage_ratio": actor_coverage_ratio,
        "active_master_assignments": active_master_assignments,
        "active_legacy_assignments": active_legacy_assignments,
        "phone_only_actor_orders": phone_only_actor_orders,
        "data_sufficiency": data_sufficiency,
        "insufficient_reason": "；".join(insufficient_reasons),
        "name_fallback_excluded_count": name_fallback_excluded,
        "name_fallback_notice": (
            f"另有 {name_fallback_excluded} 家客户缺少 ERP 客户编码（name_fallback），"
            "已按红线排除出归属偏差检测，请先在数据净身卡补齐编码。"
            if name_fallback_excluded > 0
            else ""
        ),
        "centralized_clerks": [c.to_dict() for c in clerks],
        "unmapped_reps": [
            {"raw_ref": ref, "order_count": cnt}
            for ref, cnt in unmapped_counter.most_common(20)
        ],
    }


def probe_data_and_rep_hygiene(
    session: Session,
    tenant_id: str,
    *,
    ownership_probe: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """卡 1「数据与员工地基净身」：同名异码重复客户 Top 5 + 散客/测试户 + 未归一员工 + 内勤标定。"""
    merged_members = set(
        session.scalars(
            text(
                "SELECT member_key FROM ont_canonical_merges"
                " WHERE tenant_id = :t AND entity_type = 'customer' AND status = 'confirmed'"
            ),
            {"t": tenant_id},
        ).all()
    )
    rejected_dup_fps = set(
        session.scalars(
            text(
                "SELECT fingerprint FROM ont_rejected_candidates"
                " WHERE tenant_id = :t AND link_type = 'DUPLICATE_CUSTOMER'"
            ),
            {"t": tenant_id},
        ).all()
    )

    cust_rows = session.execute(
        text(
            "SELECT customer_id, source_system, external_code, name, customer_role, key_quality"
            " FROM std_customers"
            " WHERE tenant_id = :t"
            " ORDER BY customer_id"
        ),
        {"t": tenant_id},
    ).all()

    by_norm_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    internal_or_walkin: list[dict[str, Any]] = []
    name_fallback_rows: list[dict[str, Any]] = []

    for cid_raw, src_sys, ext_code, cname, crole, kq in cust_rows:
        cid = int(cid_raw)
        name_str = str(cname or "").strip()
        code_str = str(ext_code or "").strip()
        role_str = str(crole or "terminal")
        kq_str = str(kq or "external_code")
        if role_str == "walk_in_pool" or _INTERNAL_CUST_RE.search(name_str):
            internal_or_walkin.append(
                {
                    "customer_id": cid,
                    "external_code": code_str,
                    "name": name_str,
                    "customer_role": role_str,
                }
            )
        if kq_str == "name_fallback":
            name_fallback_rows.append(
                {"customer_id": cid, "name": name_str, "external_code": code_str}
            )
            continue
        nk = f"cust:{src_sys}:{code_str}"
        if nk in merged_members:
            continue
        base_name = _DISAMBIG_SUFFIX_RE.sub("", name_str).strip().lower()
        base_name = re.sub(r"[\s\-_·]+", "", base_name)
        if base_name:
            by_norm_name[base_name].append(
                {
                    "customer_id": cid,
                    "external_code": code_str,
                    "name": name_str,
                    "natural_key": nk,
                }
            )

    dup_candidates: list[dict[str, Any]] = []
    for norm_name, group in by_norm_name.items():
        if len(group) < 2:
            continue
        codes = [g["external_code"] for g in group]
        fp = duplicate_customer_fingerprint(norm_name, codes)
        if fp in rejected_dup_fps:
            continue
        dup_candidates.append(
            {
                "normalized_name": norm_name,
                "display_name": _DISAMBIG_SUFFIX_RE.sub("", group[0]["name"]).strip(),
                "member_count": len(group),
                "members": group,
                "rejection_fingerprint": fp,
            }
        )
    dup_candidates.sort(key=lambda x: (-int(x["member_count"]), str(x["display_name"])))

    if ownership_probe is None:
        ownership_probe = probe_ownership_alignment(session, tenant_id)

    # 补充扫描全部订单开单人里未归一的员工（不仅限有主档归属的门店）
    alias_map = _load_rep_alias_map(session, tenant_id)
    known_reps = _load_known_master_reps(session, tenant_id)
    clerk_refs = {c["actor_ref"] for c in ownership_probe["centralized_clerks"]}
    raw_actor_rows = session.execute(
        text(
            "SELECT COALESCE(NULLIF(btrim(salesman_ref), ''), btrim(creator_ref)), COUNT(*)"
            " FROM std_sales_order_actors"
            " WHERE tenant_id = :t"
            " GROUP BY 1"
        ),
        {"t": tenant_id},
    ).all()
    unmapped_all: Counter[str] = Counter()
    phone_only_total = 0
    for raw_ref, cnt in raw_actor_rows:
        raw_txt = str(raw_ref or "").strip()
        cleaned = clean_single_rep_ref(raw_txt)
        if not cleaned:
            if raw_txt and PHONE_RE.search(raw_txt):
                phone_only_total += int(cnt or 0)
            continue
        if cleaned in clerk_refs:
            continue
        _, is_mapped = resolve_rep_identity(cleaned, alias_map, known_reps)
        if not is_mapped:
            unmapped_all[cleaned] += int(cnt or 0)

    orders_with_actors = int(ownership_probe.get("orders_with_actors") or 0)
    total_window_orders = int(ownership_probe.get("total_window_orders") or 0)
    actor_coverage_ratio = float(ownership_probe.get("actor_coverage_ratio") or 0.0)
    actor_sufficiency = (
        "insufficient_data"
        if (total_window_orders > 0 and (orders_with_actors == 0 or actor_coverage_ratio < 0.2))
        else "sufficient"
    )
    actor_insuff_reason = (
        f"近窗销售订单仅 {orders_with_actors}/{total_window_orders} 单"
        f"（{round(actor_coverage_ratio * 100, 1)}%）包含开单人明细，员工维度暂不可判定干净"
        if actor_sufficiency == "insufficient_data"
        else ""
    )

    return {
        "duplicate_customers_top5": dup_candidates[:5],
        "duplicate_customers_total": len(dup_candidates),
        "internal_or_walkin_accounts": internal_or_walkin[:10],
        "name_fallback_customers_count": len(name_fallback_rows),
        "unmapped_reps": [
            {"raw_ref": ref, "order_count": cnt}
            for ref, cnt in unmapped_all.most_common(15)
        ],
        "phone_only_actor_orders": phone_only_total,
        "orders_with_actors": orders_with_actors,
        "total_window_orders": total_window_orders,
        "actor_coverage_ratio": actor_coverage_ratio,
        "data_sufficiency": actor_sufficiency,
        "insufficient_reason": actor_insuff_reason,
        "centralized_clerks": ownership_probe["centralized_clerks"],
    }


def probe_boss_day1_fact_exemptions(
    session: Session,
    tenant_id: str,
    *,
    as_of_date: date | None = None,
) -> dict[str, Any]:
    """卡 2「老板首日特例豁免引导」：纯事实排序（赠品/大单 Top 5、连锁/二批），零统计推断。"""
    ref_day = as_of_date or date.today()
    active_exc_keys = {
        (str(r[0]), str(r[1]))
        for r in session.execute(
            text(
                "SELECT process_code, scope_value FROM ont_process_exceptions"
                " WHERE tenant_id = :t AND scope_type = 'customer'"
                "   AND status = 'active' AND review_by_date >= :d"
            ),
            {"t": tenant_id, "d": ref_day},
        ).all()
    }

    # 统一取 v_canonical_customers.canonical_key（与 alert_radar / 流程白名单函数同键）
    # 1) 赠品行数量/折算笔数 Top 5 客户（剔除单头红冲并扣减明细红冲赠品量）
    gift_rows = session.execute(
        text(
            "WITH rev_gift AS ("
            "    SELECT rv.original_doc_id AS order_id,"
            "           BOOL_OR(rl.line_id IS NULL) AS has_header_rev,"
            "           COALESCE(SUM(CASE WHEN rl.line_id IS NOT NULL AND rl.is_free_gift = TRUE"
            "                             THEN rl.base_qty ELSE 0 END), 0) AS rev_gift_qty"
            "    FROM std_sales_orders rv"
            "    LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id"
            "    WHERE rv.tenant_id = :t AND rv.is_reversal"
            "      AND rv.order_status = 'confirmed'"
            "      AND rv.original_doc_id IS NOT NULL"
            "      AND rv.business_date <= :d"
            "    GROUP BY rv.original_doc_id"
            "), ord_gift AS ("
            "    SELECT o.order_id,"
            "           COALESCE(o.delivery_store_id, o.billing_customer_id) AS cid,"
            "           SUM(l.base_qty) - COALESCE(rg.rev_gift_qty, 0) AS net_gift_qty"
            "    FROM std_sales_orders o"
            "    JOIN std_sales_order_lines l ON l.order_id = o.order_id"
            "    LEFT JOIN rev_gift rg ON rg.order_id = o.order_id"
            "    WHERE o.tenant_id = :t"
            "      AND o.order_status = 'confirmed'"
            "      AND NOT o.is_reversal"
            "      AND o.business_date <= :d"
            "      AND l.is_free_gift = TRUE"
            "      AND NOT COALESCE(rg.has_header_rev, FALSE)"
            "    GROUP BY o.order_id, cid, rg.rev_gift_qty"
            ")"
            " SELECT c.customer_id, c.external_code, c.name, vc.canonical_key,"
            "        COUNT(DISTINCT og.order_id) AS gift_order_cnt,"
            "        SUM(og.net_gift_qty) AS gift_base_qty"
            " FROM ord_gift og"
            " JOIN std_customers c ON c.tenant_id = :t AND c.customer_id = og.cid"
            " JOIN v_canonical_customers vc"
            "   ON vc.tenant_id = c.tenant_id AND vc.customer_id = c.customer_id"
            " WHERE og.net_gift_qty > 0"
            " GROUP BY c.customer_id, c.external_code, c.name, vc.canonical_key"
            " ORDER BY gift_base_qty DESC, gift_order_cnt DESC, c.customer_id"
            " LIMIT 10"
        ),
        {"t": tenant_id, "d": ref_day},
    ).all()
    top_gifts = [
        {
            "customer_id": int(r[0]),
            "external_code": str(r[1] or ""),
            "customer_name": str(r[2]),
            "canonical_key": str(r[3]),
            "gift_order_count": int(r[4]),
            "gift_base_qty": float(r[5] or 0),
            "suggested_process_code": "free_gift_threshold",
            "radar_wired": False,
            "already_whitelisted": (
                ("free_gift_threshold", str(r[3])) in active_exc_keys
                or ("free_gift_threshold", str(int(r[0]))) in active_exc_keys
            ),
        }
        for r in gift_rows
    ][:5]

    # 2) 单笔最大成交额 Top 5 客户（剔除单头与全额红冲，部分红冲按净额）
    big_order_rows = session.execute(
        text(
            "WITH rev_order AS ("
            "    SELECT rv.original_doc_id AS order_id,"
            "           BOOL_OR(rl.line_id IS NULL) AS has_header_rev,"
            "           COALESCE(SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift"
            "                             THEN rl.base_qty ELSE 0 END), 0) AS rev_qty,"
            "           COALESCE(SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift"
            "                             THEN rl.trade_qty * rl.trade_unit_price_cents"
            "                             ELSE 0 END), 0) AS rev_amt"
            "    FROM std_sales_orders rv"
            "    LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id"
            "    WHERE rv.tenant_id = :t AND rv.is_reversal"
            "      AND rv.order_status = 'confirmed'"
            "      AND rv.original_doc_id IS NOT NULL"
            "      AND rv.business_date <= :d"
            "    GROUP BY rv.original_doc_id"
            "), ord_totals AS ("
            "    SELECT o.order_id,"
            "           COALESCE(o.delivery_store_id, o.billing_customer_id) AS cid,"
            "           o.doc_no, o.business_date,"
            "           SUM(CASE WHEN NOT l.is_free_gift THEN l.base_qty ELSE 0 END) AS orig_qty,"
            "           GREATEST("
            "               SUM(CASE WHEN NOT l.is_free_gift"
            "                        THEN l.trade_qty * l.trade_unit_price_cents ELSE 0 END)"
            "               - COALESCE(ro.rev_amt, 0), 0"
            "           ) AS amt_cents,"
            "           COALESCE(ro.has_header_rev, FALSE) AS has_header_rev,"
            "           COALESCE(ro.rev_qty, 0) AS rev_qty"
            "    FROM std_sales_orders o"
            "    JOIN std_sales_order_lines l ON l.order_id = o.order_id"
            "    LEFT JOIN rev_order ro ON ro.order_id = o.order_id"
            "    WHERE o.tenant_id = :t"
            "      AND o.order_status = 'confirmed'"
            "      AND NOT o.is_reversal"
            "      AND o.business_date <= :d"
            "    GROUP BY o.order_id, cid, o.doc_no, o.business_date,"
            "             ro.rev_amt, ro.has_header_rev, ro.rev_qty"
            ")"
            " SELECT c.customer_id, c.external_code, c.name, vc.canonical_key,"
            "        MAX(ot.amt_cents) AS max_order_cents,"
            "        COUNT(*) AS order_cnt"
            " FROM ord_totals ot"
            " JOIN std_customers c ON c.tenant_id = :t AND c.customer_id = ot.cid"
            " JOIN v_canonical_customers vc"
            "   ON vc.tenant_id = c.tenant_id AND vc.customer_id = c.customer_id"
            " WHERE ot.amt_cents > 0 AND ot.orig_qty > 0"
            "   AND NOT ot.has_header_rev AND ot.rev_qty < ot.orig_qty"
            " GROUP BY c.customer_id, c.external_code, c.name, vc.canonical_key"
            " ORDER BY max_order_cents DESC, c.customer_id"
            " LIMIT 5"
        ),
        {"t": tenant_id, "d": ref_day},
    ).all()
    top_big_orders = [
        {
            "customer_id": int(r[0]),
            "external_code": str(r[1] or ""),
            "customer_name": str(r[2]),
            "canonical_key": str(r[3]),
            "max_order_cents": int(r[4] or 0),
            "order_count": int(r[5] or 0),
            "suggested_process_code": "large_order_credit",
            "radar_wired": False,
            "already_whitelisted": (
                ("large_order_credit", str(r[3])) in active_exc_keys
                or ("large_order_credit", str(int(r[0]))) in active_exc_keys
            ),
        }
        for r in big_order_rows
    ]

    # 3) 系统已标记连锁总部 / 二批商客户（剔除已红冲原单并扣减部分红冲净额）
    special_role_rows = session.execute(
        text(
            "WITH rev_order AS ("
            "    SELECT rv.original_doc_id AS order_id,"
            "           BOOL_OR(rl.line_id IS NULL) AS has_header_rev,"
            "           COALESCE(SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift"
            "                             THEN rl.base_qty ELSE 0 END), 0) AS rev_qty,"
            "           COALESCE(SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift"
            "                             THEN rl.trade_qty * rl.trade_unit_price_cents"
            "                             ELSE 0 END), 0) AS rev_amt"
            "    FROM std_sales_orders rv"
            "    LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id"
            "    WHERE rv.tenant_id = :t AND rv.is_reversal"
            "      AND rv.order_status = 'confirmed'"
            "      AND rv.original_doc_id IS NOT NULL"
            "      AND rv.business_date <= :d"
            "    GROUP BY rv.original_doc_id"
            "), net_orders AS ("
            "    SELECT COALESCE(o.delivery_store_id, o.billing_customer_id) AS cid,"
            "           GREATEST("
            "               SUM(CASE WHEN NOT l.is_free_gift"
            "                        THEN l.trade_qty * l.trade_unit_price_cents ELSE 0 END)"
            "               - COALESCE(ro.rev_amt, 0), 0"
            "           ) AS net_amt"
            "    FROM std_sales_orders o"
            "    JOIN std_sales_order_lines l ON l.order_id = o.order_id"
            "    LEFT JOIN rev_order ro ON ro.order_id = o.order_id"
            "    WHERE o.tenant_id = :t AND o.order_status = 'confirmed' AND NOT o.is_reversal"
            "      AND o.business_date <= :d"
            "      AND NOT COALESCE(ro.has_header_rev, FALSE)"
            "    GROUP BY o.order_id, cid, ro.rev_amt, ro.rev_qty"
            "    HAVING SUM(CASE WHEN NOT l.is_free_gift THEN l.base_qty ELSE 0 END)"
            "           > COALESCE(ro.rev_qty, 0)"
            ")"
            " SELECT c.customer_id, c.external_code, c.name, c.customer_role, vc.canonical_key,"
            "        COALESCE(SUM(no.net_amt), 0) AS total_sales_cents"
            " FROM std_customers c"
            " JOIN v_canonical_customers vc"
            "   ON vc.tenant_id = c.tenant_id AND vc.customer_id = c.customer_id"
            " LEFT JOIN net_orders no ON no.cid = c.customer_id"
            " WHERE c.tenant_id = :t"
            "   AND c.customer_role IN ('chain_hq', 'sub_distributor')"
            " GROUP BY c.customer_id, c.external_code, c.name, c.customer_role, vc.canonical_key"
            " ORDER BY total_sales_cents DESC, c.customer_id"
            " LIMIT 5"
        ),
        {"t": tenant_id, "d": ref_day},
    ).all()
    special_roles = [
        {
            "customer_id": int(r[0]),
            "external_code": str(r[1] or ""),
            "customer_name": str(r[2]),
            "customer_role": str(r[3]),
            "canonical_key": str(r[4]),
            "total_sales_cents": int(r[5] or 0),
            "suggested_process_code": "channel_special_terms",
            "radar_wired": False,
            "already_whitelisted": (
                ("channel_special_terms", str(r[4])) in active_exc_keys
                or ("channel_special_terms", str(int(r[0]))) in active_exc_keys
            ),
        }
        for r in special_role_rows
    ]

    return {
        "top_gift_customers": top_gifts,
        "top_single_order_customers": top_big_orders,
        "special_role_customers": special_roles,
    }


def probe_objective_baseline_facts(
    session: Session,
    tenant_id: str,
    *,
    as_of_date: date | None = None,
) -> dict[str, Any]:
    """补充客观底盘（默认折叠）：门店帕累托 A/B/C + 可选应收余额 Top & 超期仍发货（零虚构 DSO）。"""
    as_of = as_of_date
    if as_of is None:
        max_order_date = session.scalar(
            text(
                "SELECT MAX(business_date) FROM std_sales_orders"
                " WHERE tenant_id = :t AND order_status = 'confirmed' AND NOT is_reversal"
            ),
            {"t": tenant_id},
        )
        as_of = max_order_date if isinstance(max_order_date, date) else date.today()
    sales_rows = session.execute(
        text(
            "WITH rev_order AS ("
            "    SELECT rv.original_doc_id AS order_id,"
            "           BOOL_OR(rl.line_id IS NULL) AS has_header_rev,"
            "           COALESCE(SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift"
            "                             THEN rl.base_qty ELSE 0 END), 0) AS rev_qty,"
            "           COALESCE(SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift"
            "                             THEN rl.trade_qty * rl.trade_unit_price_cents"
            "                             ELSE 0 END), 0) AS rev_amt"
            "    FROM std_sales_orders rv"
            "    LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id"
            "    WHERE rv.tenant_id = :t AND rv.is_reversal"
            "      AND rv.order_status = 'confirmed'"
            "      AND rv.original_doc_id IS NOT NULL"
            "      AND rv.business_date <= :as_of"
            "    GROUP BY rv.original_doc_id"
            "), ord_agg AS ("
            "    SELECT o.order_id,"
            "           COALESCE(o.delivery_store_id, o.billing_customer_id) AS cid,"
            "           o.business_date,"
            "           SUM(CASE WHEN NOT l.is_free_gift THEN l.base_qty ELSE 0 END) AS orig_qty,"
            "           GREATEST("
            "               SUM(CASE WHEN NOT l.is_free_gift"
            "                        THEN l.trade_qty * l.trade_unit_price_cents ELSE 0 END)"
            "               - COALESCE(ro.rev_amt, 0), 0"
            "           ) AS net_amt,"
            "           COALESCE(ro.has_header_rev, FALSE) AS has_header_rev,"
            "           COALESCE(ro.rev_qty, 0) AS rev_qty"
            "    FROM std_sales_orders o"
            "    JOIN std_sales_order_lines l ON l.order_id = o.order_id"
            "    LEFT JOIN rev_order ro ON ro.order_id = o.order_id"
            "    WHERE o.tenant_id = :t AND o.order_status = 'confirmed' AND NOT o.is_reversal"
            "      AND o.business_date <= :as_of"
            "    GROUP BY o.order_id, cid, o.business_date,"
            "             ro.rev_amt, ro.has_header_rev, ro.rev_qty"
            ")"
            " SELECT cid, SUM(net_amt) AS amt_cents, MAX(business_date) AS last_date"
            " FROM ord_agg"
            " WHERE orig_qty > 0 AND NOT has_header_rev AND rev_qty < orig_qty"
            " GROUP BY cid"
            " HAVING SUM(net_amt) > 0"
            " ORDER BY amt_cents DESC"
        ),
        {"t": tenant_id, "as_of": as_of},
    ).all()

    total_gmv = sum(int(r[1] or 0) for r in sales_rows)
    tier_counts = {"A": 0, "B": 0, "C": 0}
    cum = 0
    for _cid, amt_raw, _ld in sales_rows:
        amt = int(amt_raw or 0)
        ratio_before = (cum / total_gmv) if total_gmv > 0 else 1.0
        if ratio_before < 0.80:
            tier_counts["A"] += 1
        elif ratio_before < 0.95:
            tier_counts["B"] += 1
        else:
            tier_counts["C"] += 1
        cum += amt

    ref_day = as_of
    lifecycle = {"active_30d": 0, "cooling_31_60d": 0, "dormant_over_60d": 0}
    for _cid, _amt, ld in sales_rows:
        if not isinstance(ld, date):
            continue
        gap = (ref_day - ld).days
        if gap <= 30:
            lifecycle["active_30d"] += 1
        elif gap <= 60:
            lifecycle["cooling_31_60d"] += 1
        else:
            lifecycle["dormant_over_60d"] += 1

    # 可选应收快照：仅出客观应收 Top 与超期仍发货清单（绝不虚构 DSO 数字）
    ar_meta = balance_snapshot(session, tenant_id, as_of)
    latest_ar_date = ar_meta.day
    ar_top: list[dict[str, Any]] = []
    overdue_still_shipping: list[dict[str, Any]] = []
    overdue_pending: list[dict[str, Any]] = []
    if isinstance(latest_ar_date, date):
        ar_rows = session.execute(
            text(
                "WITH rev_order AS ("
                "  SELECT rv.original_doc_id AS order_id,"
                "         BOOL_OR(rl.line_id IS NULL) AS has_header_rev,"
                "         COALESCE(SUM(CASE WHEN rl.line_id IS NOT NULL AND NOT rl.is_free_gift"
                "                           THEN rl.base_qty ELSE 0 END), 0) AS rev_qty"
                "  FROM std_sales_orders rv"
                "  LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id"
                "  WHERE rv.tenant_id = :t AND rv.is_reversal"
                "    AND rv.order_status = 'confirmed'"
                "    AND rv.original_doc_id IS NOT NULL"
                "    AND rv.business_date <= :as_of"
                "  GROUP BY rv.original_doc_id"
                "), valid_last_orders AS ("
                "  SELECT COALESCE(o.delivery_store_id, o.billing_customer_id) AS cid,"
                "         MAX(o.business_date) AS last_order_date"
                "  FROM std_sales_orders o"
                "  JOIN std_sales_order_lines l ON l.order_id = o.order_id"
                "  LEFT JOIN rev_order ro ON ro.order_id = o.order_id"
                "  WHERE o.tenant_id = :t AND o.order_status = 'confirmed' AND NOT o.is_reversal"
                "    AND o.business_date <= :as_of"
                "    AND NOT COALESCE(ro.has_header_rev, FALSE)"
                "  GROUP BY o.order_id, cid, ro.rev_qty"
                "  HAVING SUM(CASE WHEN NOT l.is_free_gift THEN l.base_qty ELSE 0 END)"
                "         > COALESCE(ro.rev_qty, 0)"
                "), cust_last_order AS ("
                "  SELECT cid, MAX(last_order_date) AS last_order_date"
                "  FROM valid_last_orders GROUP BY cid"
                ")"
                " SELECT c.customer_id, c.name, a.balance_cents, c.payment_term_days,"
                "        clo.last_order_date,a.snapshot_date"
                " FROM (SELECT DISTINCT ON (customer_id) * FROM std_ar_snapshots old_ar"
                f" WHERE tenant_id=:t AND {effective_on('old_ar', ':as_of')}"
                " ORDER BY customer_id, snapshot_date DESC, snapshot_id DESC) a"
                " JOIN std_customers c"
                "   ON c.tenant_id = a.tenant_id AND c.customer_id = a.customer_id"
                " LEFT JOIN cust_last_order clo ON clo.cid = c.customer_id"
                " WHERE a.tenant_id = :t AND a.balance_cents > 0"
                " ORDER BY a.balance_cents DESC, c.customer_id"
                " LIMIT 10"
            ),
            {"t": tenant_id, "sd": latest_ar_date, "as_of": as_of},
        ).all()
        for cid_raw, cname, bal, term_days, last_od, observed_day in ar_rows:
            cid = int(cid_raw)
            item = {
                "customer_id": cid,
                "customer_name": str(cname),
                "ar_balance_cents": int(bal or 0),
                "snapshot_date": observed_day.isoformat(),
                "payment_term_days": int(term_days) if term_days is not None else None,
                "last_order_date": last_od.isoformat() if isinstance(last_od, date) else None,
            }
            if len(ar_top) < 5:
                ar_top.append(item)
            if not isinstance(last_od, date) or (latest_ar_date - last_od).days > 14:
                continue
            term_val = int(term_days) if term_days is not None else None
            if term_val is None or term_val <= 0:
                overdue_pending.append(item)
                continue
            overdue_cutoff = latest_ar_date - timedelta(days=term_val)
            # 持续欠款证据：截止日前有正余额快照且至 :sd 期间不存在已清零（<= 0）快照
            has_old_ar = bool(
                session.scalar(
                    text(
                        "SELECT EXISTS("
                        "  SELECT 1 FROM std_ar_snapshots a2"
                        "  WHERE a2.tenant_id = :t AND a2.customer_id = :cid"
                        "    AND a2.snapshot_date <= :cut AND a2.snapshot_date < :sd"
                        "    AND a2.balance_cents > 0"
                        "    AND (a2.retired_on IS NULL OR a2.retired_on > a2.snapshot_date)"
                        "    AND NOT EXISTS (SELECT 1 FROM snapshot_editions se"
                        "    WHERE se.tenant_id=:t AND se.domain='ar' AND se.snapshot_scope='full'"
                        "        AND se.source_system=a2.source_system"
                        "        AND se.snapshot_date>a2.snapshot_date AND se.snapshot_date<=:sd"
                        "        AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(se.members) m"
                        "                         WHERE m->>'key'=CAST(:cid AS text)"
                        "                           AND CAST(m->>'balance_cents' AS bigint)>0))"
                        "    AND NOT EXISTS ("
                        "      SELECT 1 FROM std_ar_snapshots a3"
                        "      WHERE a3.tenant_id = :t AND a3.customer_id = :cid"
                        "        AND a3.snapshot_date > a2.snapshot_date"
                        "        AND a3.snapshot_date < :sd"
                        "        AND a3.balance_cents <= 0"
                        "    ))"
                    ),
                    {"t": tenant_id, "cid": cid, "cut": overdue_cutoff, "sd": latest_ar_date},
                )
            )
            has_old_unsettled_order = False
            if not has_old_ar:
                has_old_unsettled_order = bool(
                    session.scalar(
                        text(
                            "WITH rev_order AS ("
                            "  SELECT rv.original_doc_id AS order_id,"
                            "         BOOL_OR(rl.line_id IS NULL) AS has_header_rev,"
                            "         COALESCE(SUM(CASE WHEN rl.line_id IS NOT NULL"
                            "           AND NOT rl.is_free_gift THEN rl.base_qty ELSE 0 END), 0)"
                            "           AS rev_qty,"
                            "         COALESCE(SUM(CASE WHEN rl.line_id IS NOT NULL"
                            "                           AND NOT rl.is_free_gift"
                            "                           THEN rl.trade_qty"
                            "                                * rl.trade_unit_price_cents"
                            "                           ELSE 0 END), 0) AS rev_amt"
                            "  FROM std_sales_orders rv"
                            "  LEFT JOIN std_sales_order_lines rl ON rl.order_id = rv.order_id"
                            "  WHERE rv.tenant_id = :t AND rv.is_reversal"
                            "    AND rv.order_status = 'confirmed'"
                            "    AND rv.original_doc_id IS NOT NULL"
                            "    AND rv.business_date <= :sd"
                            "  GROUP BY rv.original_doc_id"
                            ")"
                            " SELECT EXISTS ("
                            "  SELECT 1 FROM ("
                            "    SELECT o.order_id,"
                            "           GREATEST("
                            "               SUM(CASE WHEN NOT l.is_free_gift"
                            "                        THEN l.trade_qty * l.trade_unit_price_cents"
                            "                        ELSE 0 END) - COALESCE(ro.rev_amt, 0), 0"
                            "           ) AS amt_cents"
                            "    FROM std_sales_orders o"
                            "    JOIN std_sales_order_lines l ON l.order_id = o.order_id"
                            "    LEFT JOIN rev_order ro ON ro.order_id = o.order_id"
                            "    WHERE o.tenant_id = :t"
                            "      AND COALESCE(o.delivery_store_id, o.billing_customer_id) = :cid"
                            "      AND o.order_status = 'confirmed' AND NOT o.is_reversal"
                            "      AND o.business_date <= :cut"
                            "      AND NOT COALESCE(ro.has_header_rev, FALSE)"
                            "    GROUP BY o.order_id, ro.rev_qty, ro.rev_amt"
                            "    HAVING SUM(CASE WHEN NOT l.is_free_gift"
                            "                    THEN l.base_qty ELSE 0 END)"
                            "           > COALESCE(ro.rev_qty, 0)"
                            "  ) oo"
                            "  WHERE oo.amt_cents > COALESCE(("
                            "    SELECT SUM(pa.amount_cents)"
                            "    FROM std_payment_allocations pa"
                            "    JOIN std_payments p"
                            "      ON p.payment_id = pa.payment_id"
                            "     AND p.tenant_id = pa.tenant_id"
                            "    WHERE pa.tenant_id = :t AND pa.order_id = oo.order_id"
                            "      AND p.business_date <= :sd"
                            "  ), 0)"
                            ")"
                        ),
                        {"t": tenant_id, "cid": cid, "cut": overdue_cutoff, "sd": latest_ar_date},
                    )
                )
            if has_old_ar or has_old_unsettled_order:
                overdue_still_shipping.append(item)
            else:
                overdue_pending.append(item)

    return {
        "as_of_date": ref_day.isoformat(),
        "pareto_store_tiers": tier_counts,
        "store_lifecycle": lifecycle,
        "ar_snapshot_date": (
            latest_ar_date.isoformat() if isinstance(latest_ar_date, date) else None
        ),
        "ar_scope_note": ar_meta.note(),
        "ar_top_customers": ar_top,
        "overdue_still_shipping": overdue_still_shipping[:5],
        "overdue_still_shipping_pending": overdue_pending[:5],
    }


def build_l1_onboarding_cards(
    session: Session,
    tenant_id: str,
    *,
    viewer_role: str,
    as_of_date: date | None = None,
) -> dict[str, Any]:
    """组装 L1 首屏三张高价值决策卡与折叠底盘（仅限管理岗，零空壳）。"""
    if viewer_role not in STAFF_ROLES:
        raise PermissionError("三本体确认卡仅限管理岗（boss/finance/ops/scm/admin）查看")

    card3 = probe_ownership_alignment(session, tenant_id, as_of_date=as_of_date, limit=20)
    card1 = probe_data_and_rep_hygiene(session, tenant_id, ownership_probe=card3)
    card2 = probe_boss_day1_fact_exemptions(session, tenant_id, as_of_date=as_of_date)
    folded = probe_objective_baseline_facts(session, tenant_id, as_of_date=as_of_date)

    # 非财务/老板岗位隐藏应收明细
    if viewer_role not in ("boss", "finance", "admin"):
        folded["ar_top_customers"] = []
        folded["overdue_still_shipping"] = []
        folded["overdue_still_shipping_pending"] = []
        folded["ar_snapshot_date"] = None
        folded.pop("ar_scope_note", None)

    active_exc_rows = session.execute(
        text(
            "SELECT exception_id, process_code, scope_type, scope_value,"
            "       reason, valid_from, review_by_date, status"
            " FROM ont_process_exceptions"
            " WHERE tenant_id = :t AND status = 'active'"
            " ORDER BY updated_at DESC, exception_id"
            " LIMIT 50"
        ),
        {"t": tenant_id},
    ).all()
    active_exceptions = [
        {
            "exception_id": str(r[0]),
            "process_code": str(r[1]),
            "scope_type": str(r[2]),
            "scope_value": str(r[3]),
            "reason": str(r[4] or ""),
            "valid_from": str(r[5]),
            "review_by_date": str(r[6]),
            "status": str(r[7]),
        }
        for r in active_exc_rows
    ]

    return {
        "tenant_id": tenant_id,
        "card_1_hygiene": card1,
        "card_2_exemptions": card2,
        "card_3_ownership_alignment": card3,
        "folded_baseline_facts": folded,
        "active_process_exceptions": active_exceptions,
    }
