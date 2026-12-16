"""三本体统一动作契约注册表（ActionSpec：只读影响面干跑预演 preview + 令牌绑定落事件 execute）。

借鉴 Palantir Operational Ontology Action Types 与用友 LOM-action 隔离预演思想：
1. 所有面向老板/管理岗的本体写动作统一登记为带角色白名单的 ActionSpec；
2. preview() 强制在 PostgreSQL `transaction_read_only=on` 只读事务内干跑（Fail-Closed），
   使用与 execute() 100% 相同的规范化键与匹配口径，并返回绑定租户事件头序号 `event_head_seq`
   的防篡改签名令牌 `preview_token`；
3. execute() 在二次确认后校验可选 `preview_token` 未过期且参数未被篡改，经
   `append_and_apply_event()` 原子落入 `ont_events` 真相源，绝不自动双写判断库；
4. 同时提供成对撤销入口（REVOKE_REP_SCOPE / REVOKE_EXCEPTION），兑现“随时可撤”承诺。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters
from shangmao.ontology.discovery_probes import clean_single_rep_ref, detect_centralized_clerks
from shangmao.ontology.event_log import OntologyEvent
from shangmao.ontology.event_store import StoredOntologyEvent, append_and_apply_event

OntologyActionType = Literal[
    "GRANT_REP_SCOPE",
    "UPSERT_PROCESS_EXCEPTION",
    "UPSERT_REP_ALIAS",
]

RiskLevel = Literal["low", "medium", "high"]

_BOSS_ADMIN_ROLES: frozenset[str] = frozenset({"boss", "admin"})
_ORG_OPS_ROLES: frozenset[str] = frozenset({"boss", "ops", "admin"})

# 与 alert_radar.py 严格 1:1 对齐的实效雷达白名单映射（唯一真源）
RADAR_PROCESS_SCOPE_MAP: dict[str, str] = {
    "core_customer_drop": "customer",
    "price_inversion_margin_bleed": "sku",
    "near_expiry_unsellable": "sku",
    "expired_dead_stock_writeoff": "warehouse",
    "rep_performance_anomaly": "rep",
}

# 参谋公司红线受控动作族精确豁免码（读写唯一真源，历史异码或拒绝码一律不豁免）
ADVISOR_RULE_EXEMPTION_CODES_BY_FAMILY: dict[str, frozenset[str]] = {
    "extend_credit_term": frozenset({"CREDIT_TERM_EXTENSION_APPROVED"}),
    "expand_credit_limit": frozenset({"CREDIT_LIMIT_EXPANSION_APPROVED"}),
    "open_credit_sale": frozenset({"OPEN_CREDIT_SALE_APPROVED"}),
    "advance_funds": frozenset({"EXPENSE_ADVANCE_APPROVED"}),
    "below_cost_sale": frozenset({"BELOW_COST_CLEARANCE_APPROVED"}),
}
ADVISOR_APPROVED_EXEMPTION_CODES: frozenset[str] = frozenset(
    code for codes in ADVISOR_RULE_EXEMPTION_CODES_BY_FAMILY.values() for code in codes
)

# 卡 2 事实排序类业务政策备忘（供参谋与人工复核参考，当前不静默雷达预警，预演显式明示 0 条）
POLICY_MEMO_PROCESS_CODES: frozenset[str] = (
    frozenset({"free_gift_threshold", "large_order_credit", "channel_special_terms"})
    | ADVISOR_APPROVED_EXEMPTION_CODES
)

ALLOWED_PROCESS_CODES: frozenset[str] = (
    frozenset(RADAR_PROCESS_SCOPE_MAP.keys()) | POLICY_MEMO_PROCESS_CODES
)


class PreviewStaleError(ValueError):
    """预演令牌失效、事件头已推进或提交参数与预演不一致（路由层映射 HTTP 409）。"""


@dataclass(frozen=True)
class ActionImpactPreview:
    action_type: OntologyActionType
    allowed_roles: tuple[str, ...]
    summary_lines: tuple[str, ...]
    metrics: dict[str, Any]
    risk_level: RiskLevel
    warnings: tuple[str, ...] = ()
    preview_token: str = ""
    event_head_seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_type": self.action_type,
            "allowed_roles": list(self.allowed_roles),
            "summary_lines": list(self.summary_lines),
            "metrics": dict(self.metrics),
            "risk_level": self.risk_level,
            "warnings": list(self.warnings),
            "preview_token": self.preview_token,
            "event_head_seq": self.event_head_seq,
            "read_only_preview": True,
        }


@dataclass(frozen=True)
class ActionSpec:
    action_type: OntologyActionType
    allowed_roles: frozenset[str]
    normalize_fn: Callable[[Session, ViewerContext, dict[str, Any], date], dict[str, Any]]
    preview_fn: Callable[[Session, ViewerContext, dict[str, Any], date], ActionImpactPreview]
    execute_fn: Callable[
        [Session, ViewerContext, dict[str, Any], date], tuple[StoredOntologyEvent, dict[str, Any]]
    ]


def _assert_readonly_tx(session: Session) -> None:
    mode = str(session.execute(text("SHOW transaction_read_only")).scalar() or "").strip().lower()
    if mode != "on":
        raise PermissionError(
            "安全阻断：本体动作影响面预演必须在 PostgreSQL "
            "只读事务（transaction_read_only=on）内执行"
        )


def _current_event_head_seq(session: Session, tenant_id: str) -> int:
    row = session.scalar(
        text("SELECT last_seq FROM ont_event_heads WHERE tenant_id = :t"),
        {"t": tenant_id},
    )
    return int(row or 0)


def _compute_preview_token(
    tenant_id: str,
    action_type: str,
    normalized_payload: dict[str, Any],
    head_seq: int,
) -> str:
    canonical = json.dumps(
        normalized_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    mat = f"smb-ont-preview-v1|{tenant_id}|{action_type}|{head_seq}|{canonical}"
    return hashlib.sha256(mat.encode("utf-8")).hexdigest()[:32]


def _fmt_yuan(cents: int) -> str:
    return f"{cents / 100:,.2f} 元"


def _deterministic_exception_id(process_code: str, scope_type: str, scope_value: str) -> str:
    raw = f"exc:{process_code}:{scope_type}:{scope_value}"
    if len(raw) <= 120:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"exc:{process_code[:40]}:{scope_type}:{digest}"


# ── 1) GRANT_REP_SCOPE ───────────────────────────────────────────────────────


def _normalize_grant_rep_scope(
    session: Session,
    viewer: ViewerContext,
    payload: dict[str, Any],
    as_of: date,
) -> dict[str, Any]:
    cid = int(payload["customer_id"])
    if cid <= 0:
        raise ValueError("customer_id 必须为正整数")
    rep_uid = str(payload["rep_user_id"]).strip()
    if not rep_uid:
        raise ValueError("缺少目标业务员 rep_user_id")
    pl_id = str(payload.get("product_line_id") or "ALL").strip() or "ALL"
    vf = date.fromisoformat(str(payload["valid_from"])[:10]) if payload.get("valid_from") else as_of
    cust_exists = session.scalar(
        text("SELECT 1 FROM std_customers WHERE tenant_id = :t AND customer_id = :cid LIMIT 1"),
        {"t": viewer.tenant_id, "cid": cid},
    )
    if cust_exists is None:
        raise LookupError(f"未找到客户 customer_id={cid}")
    return {
        "customer_id": cid,
        "rep_user_id": rep_uid,
        "product_line_id": pl_id,
        "valid_from": vf.isoformat(),
    }


def _preview_grant_rep_scope(
    session: Session,
    viewer: ViewerContext,
    norm: dict[str, Any],
    as_of: date,
) -> ActionImpactPreview:
    t = viewer.tenant_id
    cid = int(norm["customer_id"])
    new_rep = str(norm["rep_user_id"])

    cust_row = session.execute(
        text(
            "SELECT name, external_code, key_quality FROM std_customers"
            " WHERE tenant_id = :t AND customer_id = :cid"
        ),
        {"t": t, "cid": cid},
    ).one()
    cname, ext_code, kq = str(cust_row[0]), str(cust_row[1] or ""), str(cust_row[2])

    cur_rows = session.execute(
        text(
            "SELECT rep_user_id, assignment_source FROM std_assignments"
            " WHERE tenant_id = :t AND customer_id = :cid AND valid_to IS NULL"
            " ORDER BY rep_user_id"
        ),
        {"t": t, "cid": cid},
    ).all()
    current_reps = sorted({str(r[0]) for r in cur_rows})
    already_granted = any(
        str(r[0]) == new_rep and str(r[1]) in ("erp_master", "admin_grant") for r in cur_rows
    )

    d0 = as_of - timedelta(days=90)
    ord_row = session.execute(
        text(
            "SELECT COUNT(DISTINCT o.order_id) AS cnt,"
            "       COALESCE(SUM(CASE WHEN NOT l.is_free_gift"
            "                         THEN l.trade_qty * l.trade_unit_price_cents ELSE 0 END), 0)"
            "       AS amt_cents"
            " FROM std_sales_orders o"
            " LEFT JOIN std_sales_order_lines l ON l.order_id = o.order_id"
            " WHERE o.tenant_id = :t"
            "   AND COALESCE(o.delivery_store_id, o.billing_customer_id) = :cid"
            "   AND o.order_status = 'confirmed' AND NOT o.is_reversal"
            "   AND o.business_date >= :d0 AND o.business_date <= :d1"
        ),
        {"t": t, "cid": cid, "d0": d0, "d1": as_of},
    ).one()
    ord_cnt = int(ord_row[0] or 0)
    amt_cents = int(ord_row[1] or 0)

    warnings: list[str] = []
    if kq == "name_fallback":
        warnings.append("该客户缺少 ERP 客户编码（name_fallback），建议先在卡 1 核验编码后再授权。")
    if already_granted:
        warnings.append(
            f"业务员「{new_rep}」当前已拥有该门店有效视野，确认将按幂等规则不重复插行。"
        )

    old_desc = "、".join(current_reps) if current_reps else "无有效主档归属"
    summary_lines = (
        f"门店「{cname}」将通过管理员授权（admin_grant）向「{new_rep}」开放业务视野"
        f"（原有效归属：{old_desc}，原主档记录保持只读可追溯）。",
        f"近 90 天涉及已确认订单 {ord_cnt} 笔（成交额 {_fmt_yuan(amt_cents)}）；"
        "确认后写入单轨事件并支持随时通过撤销接口成对撤销（REVOKE_REP_SCOPE）。",
    )
    risk: RiskLevel = "high" if kq == "name_fallback" else ("medium" if ord_cnt >= 10 else "low")
    return ActionImpactPreview(
        action_type="GRANT_REP_SCOPE",
        allowed_roles=tuple(sorted(_ORG_OPS_ROLES)),
        summary_lines=summary_lines,
        metrics={
            "customer_id": cid,
            "customer_name": cname,
            "external_code": ext_code,
            "key_quality": kq,
            "current_active_reps": current_reps,
            "target_rep_user_id": new_rep,
            "already_has_scope": already_granted,
            "affected_orders_90d": ord_cnt,
            "affected_sales_cents_90d": amt_cents,
        },
        risk_level=risk,
        warnings=tuple(warnings),
    )


def _execute_grant_rep_scope(
    session: Session,
    viewer: ViewerContext,
    norm: dict[str, Any],
    as_of: date,
) -> tuple[StoredOntologyEvent, dict[str, Any]]:
    _ = as_of
    reason = str(norm.get("_reason") or "三本体卡3确认归属划转").strip()[:120]
    ev = OntologyEvent(
        tenant_id=viewer.tenant_id,
        event_type="GRANT_REP_SCOPE",
        occurred_at=datetime.now(timezone.utc).isoformat(),
        actor=viewer.user_id,
        evidence_ref=f"v2_card3:{reason}",
        payload={
            "customer_id": int(norm["customer_id"]),
            "rep_user_id": str(norm["rep_user_id"]),
            "product_line_id": str(norm["product_line_id"]),
            "valid_from": str(norm["valid_from"]),
        },
    )
    stored = append_and_apply_event(session, ev)
    return stored, {"assignment_source": "admin_grant", "grant_event_id": stored.event.event_id}


# ── 2) UPSERT_PROCESS_EXCEPTION ──────────────────────────────────────────────


def _normalize_upsert_process_exception(
    session: Session,
    viewer: ViewerContext,
    payload: dict[str, Any],
    as_of: date,
) -> dict[str, Any]:
    t = viewer.tenant_id
    pcode = str(payload["process_code"]).strip()
    if pcode not in ALLOWED_PROCESS_CODES:
        raise ValueError(
            f"未登记的流程白名单类目 process_code={pcode!r}；"
            f"允许值：{sorted(ALLOWED_PROCESS_CODES)}"
        )
    stype = str(payload["scope_type"]).strip()
    raw_sval = str(payload["scope_value"]).strip()
    if not raw_sval:
        raise ValueError("scope_value 不能为空")

    expected_radar_scope = RADAR_PROCESS_SCOPE_MAP.get(pcode)
    if stype == "company":
        if raw_sval != "*":
            raise ValueError("公司级白名单（scope_type='company'）的 scope_value 必须严格为 '*'")
        norm_sval = "*"
        scope_label = "全公司（company:*）"
    elif expected_radar_scope and stype != expected_radar_scope:
        raise ValueError(
            f"流程类目 {pcode} 仅支持作用域 {expected_radar_scope!r} 或 'company'，收到 {stype!r}"
        )
    elif stype == "customer":
        c_row = session.execute(
            text(
                "SELECT customer_id, name, canonical_key FROM v_canonical_customers"
                " WHERE tenant_id = :t"
                "   AND (customer_id::text = :sv OR canonical_key = :sv OR natural_key = :sv)"
                " LIMIT 1"
            ),
            {"t": t, "sv": raw_sval},
        ).first()
        if c_row is None:
            raise LookupError(f"未在当前租户找到客户范围 scope_value={raw_sval!r}")
        # 强制统一落库为 canonical_key，与 alert_radar 及 fn_is_process_exception_active 一致
        norm_sval = str(c_row[2])
        scope_label = f"客户「{c_row[1]}」"
    else:
        norm_sval = raw_sval
        scope_label = f"{stype}:{norm_sval}"

    vf = date.fromisoformat(str(payload["valid_from"])[:10]) if payload.get("valid_from") else as_of
    rbd = (
        date.fromisoformat(str(payload["review_by_date"])[:10])
        if payload.get("review_by_date")
        else vf + timedelta(days=90)
    )
    if rbd < vf:
        raise ValueError("复核日期 review_by_date 不得早于生效日期")

    return {
        "process_code": pcode,
        "scope_type": stype,
        "scope_value": norm_sval,
        "valid_from": vf.isoformat(),
        "review_by_date": rbd.isoformat(),
        "_scope_label": scope_label,
    }


def _exception_matches_radar_alert(
    pcode: str,
    stype: str,
    norm_sval: str,
    alert: dict[str, Any],
) -> bool:
    """与 alert_radar.py + fn_is_process_exception_active 100% 共用的精确匹配谓词。"""
    cat = str(alert.get("category") or "")
    if cat != pcode:
        return False
    expected_st = RADAR_PROCESS_SCOPE_MAP.get(cat)
    if not expected_st:
        return False
    if stype == "company" and norm_sval == "*":
        return True
    if stype != expected_st:
        return False
    return str(alert.get("entity_key") or "") == norm_sval


def _preview_upsert_process_exception(
    session: Session,
    viewer: ViewerContext,
    norm: dict[str, Any],
    as_of: date,
) -> ActionImpactPreview:
    from shangmao.api.alert_radar import query_alert_radar

    t = viewer.tenant_id
    pcode = str(norm["process_code"])
    stype = str(norm["scope_type"])
    sval = str(norm["scope_value"])
    vf_s = str(norm["valid_from"])
    rbd_s = str(norm["review_by_date"])
    scope_label = str(norm.get("_scope_label") or f"{stype}:{sval}")

    existing_cnt = int(
        session.scalar(
            text(
                "SELECT COUNT(*) FROM ont_process_exceptions"
                " WHERE tenant_id = :t AND process_code = :pc"
                "   AND scope_type = :st AND scope_value = :sv AND status = 'active'"
            ),
            {"t": t, "pc": pcode, "st": stype, "sv": sval},
        )
        or 0
    )

    is_radar_wired = pcode in RADAR_PROCESS_SCOPE_MAP
    matched_alerts: list[dict[str, Any]] = []
    if is_radar_wired and vf_s <= as_of.isoformat() <= rbd_s:
        flt = CockpitFilters(
            period_start=(as_of - timedelta(days=59)).isoformat(),
            period_end=(as_of + timedelta(days=1)).isoformat(),
            as_of_date=as_of.isoformat(),
        )
        radar = query_alert_radar(session, viewer, flt, categories=frozenset({pcode}))
        matched_alerts = [
            a
            for a in radar.get("active_alerts", [])
            if _exception_matches_radar_alert(pcode, stype, sval, a)
        ]

    warnings: list[str] = []
    if stype == "company" and sval == "*":
        warnings.append("公司级全局白名单（company:*）覆盖范围较广，请务必设定明确复核截止日。")
    if existing_cnt > 0:
        warnings.append("该作用域已存在生效中的同类型白名单，确认后将覆盖更新复核截止日与原因。")
    if not is_radar_wired:
        warnings.append(
            f"规则项 {pcode} 属于业务政策备忘白名单（供参谋回答与人工复核参考），"
            "不会自动静默经营预警雷达；如需静默大户掉单预警请使用 core_customer_drop。"
        )

    summary_lines = (
        f"将为 {scope_label} 生效流程特例白名单"
        f"（规则项 {pcode}，统一范围键 {sval}，复核期 {vf_s} 至 {rbd_s}）。",
        f"预计直接豁免当前活跃预警 {len(matched_alerts)} 条；"
        "本操作仅记录流程白名单事件，绝不自动改写《这家公司的生意逻辑》判断库。",
    )
    risk: RiskLevel = "high" if (stype == "company" and sval == "*") else "low"
    return ActionImpactPreview(
        action_type="UPSERT_PROCESS_EXCEPTION",
        allowed_roles=tuple(sorted(_BOSS_ADMIN_ROLES)),
        summary_lines=summary_lines,
        metrics={
            "process_code": pcode,
            "scope_type": stype,
            "scope_value": sval,
            "valid_from": vf_s,
            "review_by_date": rbd_s,
            "radar_wired": is_radar_wired,
            "existing_active_count": existing_cnt,
            "affected_active_alerts": len(matched_alerts),
            "will_mutate_judgment_kb": False,
        },
        risk_level=risk,
        warnings=tuple(warnings),
    )


def _execute_upsert_process_exception(
    session: Session,
    viewer: ViewerContext,
    norm: dict[str, Any],
    as_of: date,
) -> tuple[StoredOntologyEvent, dict[str, Any]]:
    _ = as_of
    pcode = str(norm["process_code"])
    stype = str(norm["scope_type"])
    sval = str(norm["scope_value"])
    # 始终由服务端基于规范化键生成 exception_id，禁止客户端传入任意 ID 覆盖他人白名单
    exc_id = _deterministic_exception_id(pcode, stype, sval)
    ev = OntologyEvent(
        tenant_id=viewer.tenant_id,
        event_type="UPSERT_PROCESS_EXCEPTION",
        occurred_at=datetime.now(timezone.utc).isoformat(),
        actor=viewer.user_id,
        evidence_ref=f"v2_card2:{viewer.role}",
        payload={
            "exception_id": exc_id,
            "process_code": pcode,
            "scope_type": stype,
            "scope_value": sval,
            "reason": str(norm.get("_reason") or "").strip()[:400],
            "valid_from": str(norm["valid_from"]),
            "review_by_date": str(norm["review_by_date"]),
        },
    )
    stored = append_and_apply_event(session, ev)
    return stored, {
        "exception_id": exc_id,
        "scope_value": sval,
        "status": "active",
    }


# ── 3) UPSERT_REP_ALIAS ──────────────────────────────────────────────────────


def _normalize_upsert_rep_alias(
    session: Session,
    viewer: ViewerContext,
    payload: dict[str, Any],
    as_of: date,
) -> dict[str, Any]:
    _ = (session, viewer, as_of)
    raw_ref = clean_single_rep_ref(str(payload["raw_ref"])) or str(payload["raw_ref"]).strip()
    canon_rep = str(payload["canonical_rep_user_id"]).strip()
    if not raw_ref or not canon_rep:
        raise ValueError("raw_ref 与 canonical_rep_user_id 不能为空")
    return {"raw_ref": raw_ref, "canonical_rep_user_id": canon_rep}


def _preview_upsert_rep_alias(
    session: Session,
    viewer: ViewerContext,
    norm: dict[str, Any],
    as_of: date,
) -> ActionImpactPreview:
    t = viewer.tenant_id
    raw_ref = str(norm["raw_ref"])
    canon_rep = str(norm["canonical_rep_user_id"])

    # 与 discovery_probes 保持同一清洗口径统计命中单数
    actor_rows = session.execute(
        text(
            "SELECT COALESCE(NULLIF(btrim(salesman_ref), ''), btrim(creator_ref)), COUNT(*)"
            " FROM std_sales_order_actors"
            " WHERE tenant_id = :t"
            " GROUP BY 1"
        ),
        {"t": t},
    ).all()
    matched_orders = sum(
        int(cnt or 0)
        for ref_txt, cnt in actor_rows
        if (clean_single_rep_ref(str(ref_txt or "")) or str(ref_txt or "").strip()) == raw_ref
    )

    existing_target = session.scalar(
        text(
            "SELECT entity_key FROM ont_entity_aliases"
            " WHERE tenant_id = :t AND entity_type = 'rep' AND scope = 'company'"
            "   AND alias_text = :r AND status = 'confirmed'"
            " ORDER BY confirmed_at DESC, alias_key DESC LIMIT 1"
        ),
        {"t": t, "r": raw_ref},
    )
    clerks = {
        c.actor_ref
        for c in detect_centralized_clerks(
            session, t, window_start=as_of - timedelta(days=90), window_end=as_of
        )
    }
    warnings: list[str] = []
    if existing_target and str(existing_target) != f"rep:{canon_rep}":
        warnings.append(
            f"别名「{raw_ref}」原映射至 {existing_target}，确认后将旧映射置为失效并切换至"
            f" rep:{canon_rep}。"
        )
    if raw_ref in clerks:
        warnings.append(
            f"「{raw_ref}」已被识别为内勤集中录单账号，请确认是否确需归一到个人业务员。"
        )

    summary_lines = (
        f"将开单标识「{raw_ref}」归一映射至规范业务员「{canon_rep}」。",
        f"历史订单伴生表中共命中 {matched_orders} 笔单据，"
        "归一后将参与卡 3 门店归属核对（不改动历史原单）。",
    )
    risk: RiskLevel = "medium" if warnings else "low"
    return ActionImpactPreview(
        action_type="UPSERT_REP_ALIAS",
        allowed_roles=tuple(sorted(_ORG_OPS_ROLES)),
        summary_lines=summary_lines,
        metrics={
            "raw_ref": raw_ref,
            "canonical_rep_user_id": canon_rep,
            "matched_actor_orders": matched_orders,
            "existing_mapped_target": str(existing_target) if existing_target else None,
            "is_centralized_clerk": raw_ref in clerks,
        },
        risk_level=risk,
        warnings=tuple(warnings),
    )


def _execute_upsert_rep_alias(
    session: Session,
    viewer: ViewerContext,
    norm: dict[str, Any],
    as_of: date,
) -> tuple[StoredOntologyEvent, dict[str, Any]]:
    _ = as_of
    raw_ref = str(norm["raw_ref"])
    canon_rep = str(norm["canonical_rep_user_id"])
    reason = str(norm.get("_reason") or "三本体卡1员工编码/别名归一").strip()[:120]
    ev = OntologyEvent(
        tenant_id=viewer.tenant_id,
        event_type="UPSERT_ALIAS",
        occurred_at=datetime.now(timezone.utc).isoformat(),
        actor=viewer.user_id,
        evidence_ref=f"v2_card1:{reason}",
        payload={
            "entity_type": "rep",
            "entity_key": f"rep:{canon_rep}",
            "alias_text": raw_ref,
        },
    )
    stored = append_and_apply_event(session, ev)
    return stored, {"mapped": True, "raw_ref": raw_ref, "canonical_rep_user_id": canon_rep}


ACTION_REGISTRY: dict[OntologyActionType, ActionSpec] = {
    "GRANT_REP_SCOPE": ActionSpec(
        action_type="GRANT_REP_SCOPE",
        allowed_roles=_ORG_OPS_ROLES,
        normalize_fn=_normalize_grant_rep_scope,
        preview_fn=_preview_grant_rep_scope,
        execute_fn=_execute_grant_rep_scope,
    ),
    "UPSERT_PROCESS_EXCEPTION": ActionSpec(
        action_type="UPSERT_PROCESS_EXCEPTION",
        allowed_roles=_BOSS_ADMIN_ROLES,
        normalize_fn=_normalize_upsert_process_exception,
        preview_fn=_preview_upsert_process_exception,
        execute_fn=_execute_upsert_process_exception,
    ),
    "UPSERT_REP_ALIAS": ActionSpec(
        action_type="UPSERT_REP_ALIAS",
        allowed_roles=_ORG_OPS_ROLES,
        normalize_fn=_normalize_upsert_rep_alias,
        preview_fn=_preview_upsert_rep_alias,
        execute_fn=_execute_upsert_rep_alias,
    ),
}


def _strip_internal_fields(norm: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in norm.items() if not k.startswith("_")}


def preview_ontology_action(
    session: Session,
    viewer: ViewerContext,
    action_type: OntologyActionType,
    payload: dict[str, Any],
    *,
    as_of_date: date | None = None,
) -> ActionImpactPreview:
    """只读事务干跑：校验角色权限 -> 校验只读事务 -> 规范化键 -> 计算影响面与签名令牌。"""
    spec = ACTION_REGISTRY.get(action_type)
    if spec is None:
        raise ValueError(f"未登记的本体动作类型: {action_type}")
    if viewer.role not in spec.allowed_roles:
        raise PermissionError(
            f"岗位 {viewer.role} 无权预演动作 {action_type}，仅允许 {sorted(spec.allowed_roles)}"
        )
    _assert_readonly_tx(session)
    eff_date = as_of_date or date.today()
    norm = spec.normalize_fn(session, viewer, payload, eff_date)
    head_seq = _current_event_head_seq(session, viewer.tenant_id)
    token = _compute_preview_token(
        viewer.tenant_id, action_type, _strip_internal_fields(norm), head_seq
    )
    raw_preview = spec.preview_fn(session, viewer, norm, eff_date)
    return ActionImpactPreview(
        action_type=raw_preview.action_type,
        allowed_roles=raw_preview.allowed_roles,
        summary_lines=raw_preview.summary_lines,
        metrics=raw_preview.metrics,
        risk_level=raw_preview.risk_level,
        warnings=raw_preview.warnings,
        preview_token=token,
        event_head_seq=head_seq,
    )


def execute_ontology_action(
    session: Session,
    viewer: ViewerContext,
    action_type: OntologyActionType,
    payload: dict[str, Any],
    *,
    as_of_date: date | None = None,
    preview_token: str | None = None,
) -> tuple[StoredOntologyEvent, dict[str, Any]]:
    """二次确认执行入口：校验角色权限、规范化参数、可选校验预演令牌，再单轨落事件。"""
    spec = ACTION_REGISTRY.get(action_type)
    if spec is None:
        raise ValueError(f"未登记的本体动作类型: {action_type}")
    if viewer.role not in spec.allowed_roles:
        raise PermissionError(
            f"岗位 {viewer.role} 无权执行动作 {action_type}，仅允许 {sorted(spec.allowed_roles)}"
        )
    eff_date = as_of_date or date.today()
    norm = spec.normalize_fn(session, viewer, payload, eff_date)
    if payload.get("reason") is not None:
        norm["_reason"] = str(payload.get("reason") or "")
    if preview_token is not None and str(preview_token).strip():
        head_seq = _current_event_head_seq(session, viewer.tenant_id)
        expected_tok = _compute_preview_token(
            viewer.tenant_id, action_type, _strip_internal_fields(norm), head_seq
        )
        if str(preview_token).strip() != expected_tok:
            raise PreviewStaleError(
                "预演令牌已过期或提交参数与预演不一致，请重新点击预演核对最新影响面后再确认。"
            )
    return spec.execute_fn(session, viewer, norm, eff_date)


def revoke_process_exception(
    session: Session,
    viewer: ViewerContext,
    exception_id: str,
    *,
    reason: str = "管理员撤销流程特例白名单",
) -> StoredOntologyEvent:
    """成对撤销流程特例白名单（REVOKE_EXCEPTION，仅老板/管理员）。"""
    if viewer.role not in _BOSS_ADMIN_ROLES:
        raise PermissionError(f"岗位 {viewer.role} 无权撤销流程白名单")
    eid = str(exception_id or "").strip()
    if not eid:
        raise ValueError("缺少待撤销的 exception_id")
    exists = session.scalar(
        text(
            "SELECT 1 FROM ont_process_exceptions"
            " WHERE tenant_id = :t AND exception_id = :eid LIMIT 1"
        ),
        {"t": viewer.tenant_id, "eid": eid},
    )
    if exists is None:
        raise LookupError(f"未找到流程白名单 exception_id={eid}")
    ev = OntologyEvent(
        tenant_id=viewer.tenant_id,
        event_type="REVOKE_EXCEPTION",
        occurred_at=datetime.now(timezone.utc).isoformat(),
        actor=viewer.user_id,
        evidence_ref=f"v2_revoke_exc:{reason[:120]}",
        payload={"exception_id": eid, "reason": reason[:300]},
    )
    return append_and_apply_event(session, ev)


def revoke_rep_scope(
    session: Session,
    viewer: ViewerContext,
    *,
    grant_event_id: str | None = None,
    customer_id: int | None = None,
    rep_user_id: str | None = None,
    product_line_id: str = "ALL",
    valid_to: date | None = None,
    reason: str = "管理员撤销临时门店视野授权",
) -> StoredOntologyEvent:
    """成对撤销 admin_grant 门店视野授权（REVOKE_REP_SCOPE，不动 erp_master）。"""
    if viewer.role not in _ORG_OPS_ROLES:
        raise PermissionError(f"岗位 {viewer.role} 无权撤销门店视野授权")
    geid = str(grant_event_id or "").strip()
    rep = str(rep_user_id or "").strip()
    if not geid and (customer_id is None or not rep):
        raise ValueError("撤销授权必须提供 grant_event_id 或 (customer_id, rep_user_id)")
    payload: dict[str, Any] = {
        "product_line_id": str(product_line_id or "ALL").strip() or "ALL",
        "reason": reason[:300],
    }
    if geid:
        payload["grant_event_id"] = geid
    if customer_id is not None:
        payload["customer_id"] = int(customer_id)
    if rep:
        payload["rep_user_id"] = rep
    if valid_to is not None:
        payload["valid_to"] = valid_to.isoformat()
    ev = OntologyEvent(
        tenant_id=viewer.tenant_id,
        event_type="REVOKE_REP_SCOPE",
        occurred_at=datetime.now(timezone.utc).isoformat(),
        actor=viewer.user_id,
        evidence_ref=f"v2_revoke_scope:{reason[:120]}",
        payload=payload,
    )
    return append_and_apply_event(session, ev)
