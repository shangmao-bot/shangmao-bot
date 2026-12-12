"""问答总装：白名单取数 -> 出网掩码 -> （可选）LLM 润色 -> 裸数字校验 -> 回落模板。

模型润色失败或校验不过，一律回落确定性模板回答；数字永远来自工具结果。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import Session

from shangmao.llm.gateway import GatewayError, LLMGateway
from shangmao.llm.verifier import verify_text
from shangmao.security.egress import DataEgressGuard, EgressContext
from shangmao.semantic.footnote import caliber_footnote
from shangmao.semantic.registry import run_query

if TYPE_CHECKING:
    from shangmao.knowledge.v2_insight_cards import InsightCardLibrary
    from shangmao.v2_runtime import V2RuntimeContext

# 洞见卡挂载分隔线：与 shangmao.eval_v2.toggle_and_holdout.FACT_FRAMING_DELIMITER 逐字节一致，
# 保证开关对照回归（OFF/ON/OPPOSING_VIEW）能按同一分隔线拆分事实段与洞见参考段。
INSIGHT_FRAMING_DELIMITER = "\n\n---[INSIGHT_FRAMING_ONLY]---\n"


@dataclass
class Answer:
    text: str
    source: str  # "template" / "llm_verified"
    rows: list[dict[str, Any]]


def render_template_answer(
    template_name: str, rows: list[dict[str, Any]], footnote: str
) -> str:
    """确定性模板回答：只搬工具结果，不算数。"""
    if template_name == "period_net_sales" and rows:
        row = rows[0]
        raw_net = row.get("net_sales_cents")
        pend_cnt = int(row.get("pending_confirmation_order_count") or 0)
        pending = ""
        if pend_cnt:
            amount = row.get("pending_confirmation_amount_cents")
            pending = f"；另有待财务确认 {pend_cnt} 单 " + (
                f"{int(amount) / 100:.2f} 元" if amount is not None else "金额待核"
            )
        if raw_net is None:
            miss = "、".join(str(d) for d in (row.get("missing_dates") or [])) or "当前期间"
            hdr_cnt = int(row.get("header_only_order_count") or 0)
            if hdr_cnt > 0 and row.get("gross_sales_cents") is None:
                hdr_amt = row.get("header_only_amount_cents")
                amt_part = (
                    f"单头订货总额 {int(hdr_amt) / 100:.2f} 元"
                    if hdr_amt is not None
                    else "单头订货金额待核"
                )
                parts = [
                    f"期间净销售额：待核（缺商品明细行，退前已确认销售待核；"
                    f"已录订货单头 {hdr_cnt} 单（{amt_part}）"
                ]
            else:
                gap = "销售同步范围待核" if row.get("sales_missing") else f"缺 {miss} 售后/退货资料"
                parts = [f"期间净销售额：待核（{gap}"]
                if row.get("gross_sales_cents") is not None:
                    gross_y = int(row["gross_sales_cents"]) / 100
                    parts.append(f"；退前已确认销售 {gross_y:.2f} 元")
                elif row.get("sales_missing"):
                    parts.append("；退前已确认销售待核")
            parts.append(pending)
            amb_cnt = int(row.get("ambiguous_line_count") or 0)
            if amb_cnt > 0:
                parts.append(f"；另有 {amb_cnt} 条同单同品缺行号/结算号记录整组待核")
            parts.append("）。")
            return "".join(parts) + footnote
        cents = int(raw_net)
        return f"期间净销售额 {cents / 100:.2f} 元{pending}。{footnote}"
    if template_name == "warehouse_stock":
        if not rows:
            return f"没有可售库存记录。{footnote}"
        parts = [
            f"{r['product_name']}({r['sku']}) 可售 "
            f"{r['available'] if r['available'] is not None else '待核'}"
            for r in rows[:5]
        ]
        return "；".join(parts) + f"。{footnote}"
    if template_name == "v2_today_actions":
        if not rows:
            return f"今日暂无待办行动。{footnote}"
        parts = [
            f"[{r.get('severity') or 'info'}] {r.get('title') or ''}"
            f" ({r.get('ref_id')}, 截止 {r.get('due_date') or '无'})"
            for r in rows[:3]
        ]
        return "；".join(parts) + f"。{footnote}"
    if template_name == "v2_gross_margin_waterfall":
        if rows and rows[0].get("summary_text"):
            return f"{rows[0]['summary_text']}{footnote}"
        return f"毛利归因瀑布无结果。{footnote}"
    if template_name == "v2_safety_floor":
        if not rows:
            return f"资金安全带未返回体检结果（不视为平安，请核对数据源与权限）。{footnote}"
        row = rows[0]
        raw_alerts = row.get("alerts")
        alerts: list[Any] = raw_alerts if isinstance(raw_alerts, list) else []
        alert_count = int(row.get("alert_count") or len(alerts))
        raw_disclosures = row.get("disclosures")
        disclosures: list[Any] = raw_disclosures if isinstance(raw_disclosures, list) else []
        disc_tail = (
            "；披露：" + "；".join(str(d) for d in disclosures[:3])
            if disclosures
            else ""
        )
        if alert_count == 0 and not alerts:
            if disclosures:
                return f"资金安全带本次 0 命中，但存在核验缺失（不视为平安）{disc_tail}。{footnote}"
            return f"资金安全带 6 项完整核验，本次 0 命中（仍请结合工作台核对）。{footnote}"
        parts = [
            f"[{a.get('invariant_id')}|{a.get('severity')}] {a.get('title') or ''}"
            for a in alerts[:6]
            if isinstance(a, dict)
        ]
        if not parts:
            return f"命中 {alert_count} 条安全带告警（详情请登录工作台查看）{disc_tail}。{footnote}"
        return f"命中 {alert_count} 条告警：" + "；".join(parts) + f"{disc_tail}。{footnote}"
    if template_name == "v2_master_dirty_scan":
        if not rows:
            return f"主数据脏点体检无结果。{footnote}"
        row = rows[0]
        blocking = int(row.get("blocking_count") or 0)
        finding_count = int(row.get("finding_count") or 0)
        parts = [f"阻断项 {blocking} 项，异常共 {finding_count} 项"]
        todo = row.get("todo_ranked") or []
        if todo:
            parts.append(
                "待办：" + "；".join(
                    f"{t.get('check_id')}：{t.get('detail') or ''}" for t in todo[:3]
                )
            )
        return "主数据脏点体检：" + "；".join(parts) + f"。{footnote}"
    return f"查到 {len(rows)} 行记录。{footnote}"


def _mount_insight_framing(
    fact_text: str,
    *,
    insight_library: InsightCardLibrary | None,
    insight_signal_codes: Sequence[str] | None,
    insight_role: str | None,
    insight_as_of_date: date | None,
) -> str:
    """Fail-Closed 挂载授权洞见卡：绝不参与 LLM prompt、绝不改事实段任何字符、绝不校验数值。

    仅在同时满足「库非空 + 信号码非空 + 角色为合法非空字符串」时检索；
    每个 signal_code 独立召回、按 item_id 保序去重、总计硬上限 2 张；命中才追加隔离参考段。
    """
    if insight_library is None or not insight_signal_codes or not insight_role:
        return fact_text
    from shangmao.knowledge.v2_insight_cards import (
        MAX_CARDS_PER_RESPONSE,
        VALID_ROLES,
        RetrievedInsightBundle,
        format_insight_framing_block,
        retrieve_insight_cards,
    )

    if insight_role not in VALID_ROLES:
        return fact_text
    eff_date = insight_as_of_date if insight_as_of_date is not None else date.today()

    merged: list[Any] = []
    seen: set[str] = set()
    disclaimer = ""
    for code in insight_signal_codes:
        if not isinstance(code, str) or not code.strip():
            continue
        try:
            bundle = retrieve_insight_cards(
                insight_library,
                signal_code=code,
                role=insight_role,
                as_of_date=eff_date,
                max_cards=MAX_CARDS_PER_RESPONSE,
            )
        except (ValueError, TypeError):
            continue
        if not disclaimer:
            disclaimer = bundle.framing_disclaimer
        for card in bundle.cards:
            if card.item_id not in seen:
                seen.add(card.item_id)
                merged.append(card)
        if len(merged) >= MAX_CARDS_PER_RESPONSE:
            break

    if not merged:
        return fact_text
    merged = merged[:MAX_CARDS_PER_RESPONSE]
    combined = RetrievedInsightBundle(
        signal_code=",".join(c for c in insight_signal_codes if isinstance(c, str)),
        role=insight_role,
        as_of_date=eff_date,
        cards=tuple(merged),
        framing_disclaimer=disclaimer,
        is_fact_override=False,
        expired_skipped_count=0,
    )
    framing_block = format_insight_framing_block(combined)
    if not framing_block:
        return fact_text
    return f"{fact_text}{INSIGHT_FRAMING_DELIMITER}{framing_block}"


def answer_question(
    session: Session,
    *,
    template_name: str,
    params: dict[str, Any],
    footnote_obj: str,
    footnote_caliber: str,
    footnote_period: str,
    cutoff_at: str,
    guard: DataEgressGuard | None = None,
    gateway: LLMGateway | None = None,
    v2_runtime: V2RuntimeContext | None = None,
    insight_library: InsightCardLibrary | None = None,
    insight_signal_codes: Sequence[str] | None = None,
    insight_role: str | None = None,
    insight_as_of_date: date | None = None,
) -> Answer:
    """一次受控问答。RLS 由传入会话保证；出网字段由 guard/v2_runtime 强制剥离。"""
    rows = run_query(session, template_name, params, v2_runtime=v2_runtime)
    fn = caliber_footnote(footnote_obj, footnote_caliber, footnote_period, cutoff_at)
    safe_rows: list[dict[str, Any]] = rows
    llm_fn = fn
    pseudonymizer = None
    template_allowlisted = True
    from shangmao.v2_runtime import V2_LOCAL_ONLY_TEMPLATES

    is_local_only = template_name in V2_LOCAL_ONLY_TEMPLATES
    if v2_runtime is not None:
        from shangmao.v2_runtime import scrub_rows_and_footnote_for_llm

        effective_guard = v2_runtime.build_egress_guard(guard)
        safe_rows, llm_fn, pseudonymizer, template_allowlisted = scrub_rows_and_footnote_for_llm(
            template_name, rows, fn, effective_guard
        )
    elif guard is not None:
        safe_rows = [guard.filter(r, EgressContext.LLM).payload for r in rows]
    allow_llm = (
        gateway is not None
        and not is_local_only
        and (v2_runtime is None or (not v2_runtime.is_pure_on_premise and template_allowlisted))
    )
    fact_text: str
    source: str
    out_rows: list[dict[str, Any]]
    if allow_llm and gateway is not None:
        try:
            text_out = gateway.chat([
                {"role": "system", "content": "只复述给定数据，不得补充任何数字。"},
                {"role": "user", "content": f"数据：{safe_rows}\n口径注脚：{llm_fn}"},
            ])
            # 纳入口径注脚中的期间与截数日期（仅字符串日期，不放宽任何数值桶，Fable A P1-5）
            verify_facts = [
                *safe_rows,
                {"footnote_period": footnote_period, "cutoff_at": cutoff_at},
            ]
            if verify_text(text_out, verify_facts).ok:
                final_text = (
                    pseudonymizer.restore_text(text_out) if pseudonymizer is not None else text_out
                )
                fact_text = final_text
                source = "llm_verified"
                out_rows = safe_rows
            else:
                template_rows = safe_rows if (v2_runtime is None or template_allowlisted) else rows
                fact_text = render_template_answer(template_name, template_rows, fn)
                source = "template"
                out_rows = template_rows
        except GatewayError:
            template_rows = safe_rows if (v2_runtime is None or template_allowlisted) else rows
            fact_text = render_template_answer(template_name, template_rows, fn)
            source = "template"
            out_rows = template_rows
    else:
        template_rows = safe_rows if (v2_runtime is None or template_allowlisted) else rows
        fact_text = render_template_answer(template_name, template_rows, fn)
        source = "template"
        out_rows = template_rows
    framed_text = _mount_insight_framing(
        fact_text,
        insight_library=insight_library,
        insight_signal_codes=insight_signal_codes,
        insight_role=insight_role,
        insight_as_of_date=insight_as_of_date,
    )
    return Answer(framed_text, source, out_rows)
