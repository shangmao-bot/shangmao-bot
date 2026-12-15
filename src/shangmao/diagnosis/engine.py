"""「按机制找连接」核心经营诊断执行引擎（首版：有货但没卖动）。

四步落地：
1. 先锁定目标决策与最短业务链（有货 → 看得到 → 点得了 → 成交）与四维粒度；
2. 消费严格标识对齐后的确定性指标与可回查证据，按机制签名召回待核案例；
3. 针对有实际分歧的问题输出 2~3 条导向不同动作的竞争解释，写明证实期待、证伪条件与低成本检查；
4. 每案只给老板一个优先动作（无证据改变决策时输出「先不处理」），固定五段输出且严格只读。

模型中立约定：
- 默认纯本地确定性运行（model_binding='none_deterministic_default'），不绑定 MiniMax-M4；
- 如调用方显式开启 allow_external_llm=True 并传入现有任意 OpenAI 兼容 LLMGateway，
  外发前必经 DataEgressGuard + StorePseudonymizer 脱敏，返回文本必经 Verifier 2.0 +
  lint_media_fluff + check_entity_id_bindings 三重守门，任意不通过立即 Fail-Closed 回落确定性模板。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from shangmao.auth.viewer import (
    ROLE_FORBIDDEN_KEY_FRAGMENTS,
    SENSITIVE_SALES_KEY_FRAGMENTS,
    contains_sensitive_keys,
)
from shangmao.diagnosis.case_retrieval import (
    MechanismCaseRecord,
    load_mechanism_cases,
    retrieve_cases_by_mechanism,
)
from shangmao.diagnosis.chain_evidence import (
    IdentityRegistry,
    fetch_erp_case_evidence_db,
)
from shangmao.diagnosis.models import (
    AlignedCaseEvidence,
    BusinessChainStage,
    ChainStageState,
    CompetingHypothesis,
    CurrentJudgment,
    DataAuthenticity,
    DiagnosisReport,
    FlipCondition,
    MechanismSignature,
    NextVerificationPlan,
    PriorityAction,
)
from shangmao.diagnosis.skill_spec import MechanismSkillSpec, load_skill_spec
from shangmao.eval_v2.fluff_lint import check_entity_id_bindings, lint_media_fluff
from shangmao.llm.gateway import GatewayError, LLMGateway
from shangmao.llm.verifier import verify_text
from shangmao.security.egress import (
    PLATFORM_IMMUTABLE_LLM_DENY,
    DataEgressGuard,
    EgressContext,
    EgressPolicy,
    StorePseudonymizer,
)


def _fmt_dec(val: Decimal | None) -> str:
    if val is None:
        return "待核"
    s = format(val.normalize(), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _fmt_yuan(cents: int | None) -> str:
    if cents is None:
        return "待核"
    return f"{Decimal(cents) / Decimal(100):.2f}元"


def _stage_ev_ids(aligned: AlignedCaseEvidence, stage_id: str) -> tuple[str, ...]:
    return tuple(e.evidence_id for e in aligned.evidence_items if e.chain_stage == stage_id)


def _has_critical_mapping_block(aligned: AlignedCaseEvidence) -> bool:
    """检查是否存在阻断本案菜单或 POS 关键环节归因的未对应记录。"""
    critical_tables = {
        "terminal_menu_status_snapshot",
        "terminal_pos_sales",
        "terminal_display_inventory_snapshot",
    }
    return any(
        u.source_table in critical_tables and u.reason != "out_of_window"
        for u in aligned.unmapped_records
    )


def _build_chain_stages(
    aligned: AlignedCaseEvidence,
    spec: MechanismSkillSpec,
) -> tuple[BusinessChainStage, ...]:
    m = aligned.metrics

    # 1) 有货 (in_stock)
    in_stock_state: ChainStageState
    if m.store_on_hand_qty is not None:
        if m.store_on_hand_qty > Decimal("0"):
            in_stock_state = "pass"
            in_stock_sum = f"门店实盘在库 {_fmt_dec(m.store_on_hand_qty)}（确认有货）"
        else:
            in_stock_state = "fail"
            in_stock_sum = "门店实盘在库 0（已缺货）"
    elif m.erp_delivered_qty is not None and m.erp_delivered_qty > Decimal("0"):
        in_stock_state = "pass"
        in_stock_sum = (
            f"近期 ERP 已向本门店发货 {_fmt_dec(m.erp_delivered_qty)}（门店现存实物待核）"
        )
    else:
        in_stock_state = "unknown_pending"
        in_stock_sum = "缺少门店实盘与近期 ERP 发货凭据（有货状态待核）"

    # 2) 看得到 (visible)
    visible_state: ChainStageState
    if m.display_visible == "good":
        visible_state = "pass"
        visible_sum = "现场陈列可见度良好"
    elif m.display_visible == "weak":
        visible_state = "weak"
        visible_sum = "现场陈列位置偏弱或易被遮挡"
    elif m.display_visible == "hidden":
        visible_state = "fail"
        visible_sum = "商品未摆出或处于隐藏位置"
    else:
        visible_state = "unknown_pending"
        visible_sum = "缺少现场陈列排面与菜单曝光位观测（待核）"

    # 3) 点得了 (orderable)
    orderable_state: ChainStageState
    if m.menu_orderable is True:
        orderable_state = "pass"
        orderable_sum = f"菜单已上架且可正常下单（状态 {m.menu_status_code or 'active'}）"
    elif m.menu_orderable is False:
        orderable_state = "fail"
        orderable_sum = f"点单入口不可点（状态 {m.menu_status_code or 'unavailable'}）"
    else:
        orderable_state = "unknown_pending"
        orderable_sum = "缺少已可靠标识对应的菜单可点状态（待核）"

    # 4) 成交 (sold)
    sold_state: ChainStageState
    if m.pos_sold_qty is None:
        sold_state = "unknown_pending"
        sold_sum = "缺少已可靠标识对应的终端 POS 实销记录（待核）"
    elif m.pos_sold_qty <= Decimal("0"):
        sold_state = "fail"
        sold_sum = "观察窗口内终端 POS 实销 0（零动销）"
    elif (
        m.sell_through_vs_baseline_ratio is not None
        and m.sell_through_vs_baseline_ratio <= spec.low_sales_ratio_threshold
    ):
        sold_state = "fail"
        ratio_pct = (m.sell_through_vs_baseline_ratio * Decimal("100")).quantize(Decimal("0.01"))
        sold_sum = (
            f"观察窗口内终端 POS 实销 {_fmt_dec(m.pos_sold_qty)}，"
            f"仅为同店同品类基线 {_fmt_dec(m.peer_baseline_qty)} 的 {_fmt_dec(ratio_pct)}%"
        )
    elif (
        m.sell_through_vs_baseline_ratio is not None
        and m.sell_through_vs_baseline_ratio >= spec.normal_sales_ratio_floor
    ):
        sold_state = "pass"
        ratio_pct = (m.sell_through_vs_baseline_ratio * Decimal("100")).quantize(Decimal("0.01"))
        sold_sum = (
            f"观察窗口内终端 POS 实销 {_fmt_dec(m.pos_sold_qty)}，"
            f"达同店同品类基线 {_fmt_dec(m.peer_baseline_qty)} 的 "
            f"{_fmt_dec(ratio_pct)}%（动销正常）"
        )
    else:
        sold_state = "weak"
        sold_sum = f"观察窗口内终端 POS 实销 {_fmt_dec(m.pos_sold_qty)}（偏慢，待结合基线核查）"

    return (
        BusinessChainStage(
            "in_stock", "有货", in_stock_state, in_stock_sum, _stage_ev_ids(aligned, "in_stock")
        ),
        BusinessChainStage(
            "visible", "看得到", visible_state, visible_sum, _stage_ev_ids(aligned, "visible")
        ),
        BusinessChainStage(
            "orderable",
            "点得了",
            orderable_state,
            orderable_sum,
            _stage_ev_ids(aligned, "orderable"),
        ),
        BusinessChainStage(
            "sold", "成交", sold_state, sold_sum, _stage_ev_ids(aligned, "sold")
        ),
    )


def _optional_llm_narrative(
    report_facts: dict[str, Any],
    summary_text: str,
    *,
    llm_gateway: LLMGateway | None,
    allow_external_llm: bool,
) -> tuple[str | None, str | None, str]:
    """模型中立的可选解读挂点：不绑定 MiniMax-M4，默认关闭；启用时必经脱敏与 Verifier 2.0 守门。"""
    if not allow_external_llm or llm_gateway is None:
        return None, None, "none_deterministic_default"

    pseudo = StorePseudonymizer()
    guard = DataEgressGuard(
        policy=EgressPolicy(deny_fields={EgressContext.LLM: PLATFORM_IMMUTABLE_LLM_DENY}),
    )
    egress_res = guard.filter(report_facts, EgressContext.LLM, pseudonymizer=pseudo)
    scrubbed_summary, _ = pseudo.scrub_text(summary_text)
    messages = [
        {
            "role": "system",
            "content": (
                "你是快消经销商经营诊断复述助手。严格只基于提供的脱敏确定性事实做简洁中文说明，"
                "严禁编造任何新数字、新日期或新单号，严禁使用媒体黑话，严禁把相关性写成因果。"
            ),
        },
        {
            "role": "user",
            "content": (
                "请用两句大白话复述以下确定性诊断结论，不得改动数字与单号：\n"
                f"确定性摘要：{scrubbed_summary}\n"
                f"脱敏事实：{json.dumps(egress_res.payload, ensure_ascii=False, default=str)}"
            ),
        },
    ]
    try:
        raw_candidate = llm_gateway.chat(messages, temperature=0.0, max_tokens=256)
    except GatewayError as exc:
        return None, f"llm_gateway_error:{exc}", "provider_agnostic_fallback_deterministic"

    candidate = pseudo.restore_text(raw_candidate)

    ver = verify_text(candidate, [report_facts])
    fluff = lint_media_fluff(candidate, tool_facts=report_facts)
    ent = check_entity_id_bindings(candidate, report_facts)
    if not (ver.ok and fluff.ok and ent.ok):
        reasons: list[str] = []
        if not ver.ok:
            reasons.append(f"verifier:{ver.unverified}")
        if not fluff.ok:
            reasons.append(f"fluff:{[v.category for v in fluff.violations]}")
        if not ent.ok:
            reasons.append(f"entity:{[v.cited_id for v in ent.violations]}")
        return (
            None,
            "guard_rejected:" + ";".join(reasons),
            "provider_agnostic_fallback_deterministic",
        )
    return candidate.strip(), None, "provider_agnostic_openai_compatible"


_RETAIL_SHELF_PRICE_ALLOW_RE = re.compile(
    r"(?:终端售价|同商圈对照价|对照价|零售价|标价|价签价|指导价)"
    r"\s*[:：]?\s*[¥￥]?\d[\d,]*(?:\.\d+)?\s*(?:元|块)",
)

_ROLE_SENSITIVE_FIN_TEXT_RE = re.compile(
    r"(?:应收余额|应收|授信上限|授信额度|授信|回款金额|回款|销售金额|本期销售|基期销售|"
    r"收款合计|净销|毛利|利润|进价|采购价|成本价|成本|欠款|货款|返利|垫付|费销|货值)"
    r"\s*[:：]?\s*(?:为|达|约|仅|共|有|已达)?\s*"
    r"[¥￥]?\d[\d,]*(?:\.\d+)?\s*(?:亿元|万元|千元|亿|万|千|元|块钱|RMB|CNY)?"
    r"|\d[\d,]*(?:\.\d+)?\s*(?:万元|千元|亿元|元|块钱|RMB|CNY)"
    r"|(?:毛利率|净利率|回款率|费销比|返利率|欠款占比|应收占比|毛利占比)"
    r"\s*[:：]?\s*(?:为|达|约|仅|约占)?\s*"
    r"(?:\d+(?:\.\d+)?\s*[%％]|百分之[零〇一二两三四五六七八九十百千万亿]+)",
    re.IGNORECASE,
)


def _scrub_for_role(payload: dict[str, Any], role: str) -> dict[str, Any]:
    fragments = ROLE_FORBIDDEN_KEY_FRAGMENTS.get(role, SENSITIVE_SALES_KEY_FRAGMENTS)
    if not fragments:
        return payload

    def _clean(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {
                k: _clean(v)
                for k, v in obj.items()
                if not any(frag in str(k).lower() for frag in fragments)
            }
        if isinstance(obj, list):
            return [_clean(v) for v in obj]
        return obj

    cleaned = dict(_clean(payload))
    hits = contains_sensitive_keys(cleaned, role)
    if hits:
        raise PermissionError(f"安全守门拦截：诊断返回含岗位 {role} 禁用敏感字段 {hits}")
    if role not in {"boss", "finance", "admin"}:
        leaked_paths: list[str] = []

        def _scan_text(node: Any, path: str) -> None:
            if isinstance(node, dict):
                for k, v in node.items():
                    _scan_text(v, f"{path}.{k}" if path else str(k))
            elif isinstance(node, list):
                for i, v in enumerate(node):
                    _scan_text(v, f"{path}[{i}]")
            elif isinstance(node, str) and _ROLE_SENSITIVE_FIN_TEXT_RE.search(
                _RETAIL_SHELF_PRICE_ALLOW_RE.sub("", node)
            ):
                leaked_paths.append(path or "<root>")

        _scan_text(cleaned, "")
        if leaked_paths:
            raise PermissionError(
                f"安全守门拦截：诊断返回文本含岗位 {role} 禁用敏感金额/应收授信表述 "
                f"{sorted(set(leaked_paths))[:5]}"
            )
    return cleaned


def diagnose_stocked_not_selling(
    aligned: AlignedCaseEvidence,
    *,
    skill_spec: MechanismSkillSpec | None = None,
    mechanism_cases: Sequence[MechanismCaseRecord] | None = None,
    role: str = "boss",
    llm_gateway: LLMGateway | None = None,
    allow_external_llm: bool = False,
) -> DiagnosisReport:
    """执行首版「有货但没卖动」按机制找连接四步诊断，返回固定五段只读报告。"""
    spec = skill_spec if skill_spec is not None else load_skill_spec()
    cases = mechanism_cases if mechanism_cases is not None else load_mechanism_cases()

    chain = _build_chain_stages(aligned, spec)
    stage_map = {s.stage_id: s for s in chain}
    m = aligned.metrics
    g = aligned.grain
    has_unmapped_block = _has_critical_mapping_block(aligned)

    # ── 判定故障落点环节（严格区隔 5 种机制状态） ──
    # 分支 1：门店明确实盘缺货（store_on_hand_qty == 0）
    if stage_map["in_stock"].state == "fail":
        fault_stage = "in_stock"
    # 分支 2：数据/菜单/身份映射缺失 → 严禁误判点单入口，进入待核临时判断
    elif (
        stage_map["in_stock"].state == "unknown_pending"
        or stage_map["orderable"].state == "unknown_pending"
        or stage_map["sold"].state == "unknown_pending"
        or has_unmapped_block
    ):
        fault_stage = "pending_verification"
    # 分支 3：有货 + 菜单不可点 + 零/极低动销 → 唯一优先排查点单入口
    elif stage_map["orderable"].state == "fail" and stage_map["sold"].state in {"fail", "weak"}:
        fault_stage = "orderable"
    # 分支 4：有货 + 菜单可点 + 销量显著偏低 → 排除入口故障，进入露出/价格/需求分流
    elif stage_map["orderable"].state == "pass" and stage_map["sold"].state in {"fail", "weak"}:
        fault_stage = "visible_price_demand"
    # 分支 5：有货 + 菜单可点 + 动销正常 → 无证据改变决策，允许输出「先不处理」
    else:
        fault_stage = "none_detected"

    sig = MechanismSignature(
        skill_id=spec.skill_id,
        broken_stage=fault_stage,
        stage_vector={s.stage_id: s.state for s in chain},
        channel_pattern=g.channel_pattern,
        has_unmapped_gap=(has_unmapped_block or stage_map["orderable"].state == "unknown_pending"),
    )
    recalled = retrieve_cases_by_mechanism(sig, cases, top_k=2)

    # ── 按分支生成：当前判断、2-3 条分歧假设、唯一优先动作、最低成本验证与改判条件 ──
    stock_desc = (
        f"门店实盘在库 {_fmt_dec(m.store_on_hand_qty)}"
        if m.store_on_hand_qty is not None
        else (
            f"近期 ERP 发货 {_fmt_dec(m.erp_delivered_qty)}"
            if m.erp_delivered_qty is not None
            else "门店在库待核"
        )
    )
    pos_desc = (
        f"终端 POS 实销 {_fmt_dec(m.pos_sold_qty)}"
        if m.pos_sold_qty is not None
        else "终端 POS 实销待核"
    )

    hypotheses: tuple[CompetingHypothesis, ...]
    if fault_stage == "orderable":
        judgment = CurrentJudgment(
            status="supported",
            fault_stage="orderable",
            headline="最值得先查的故障点在「点得了（点单入口）」环节，而非商品滞销或需求差",
            summary=(
                f"{g.store_display_name}的{g.sku_display_name}在 {g.window_start.isoformat()} 至 "
                f"{g.window_end.isoformat()} 期间，{stock_desc}，但渠道 {g.channel} 菜单不可点"
                f"（{m.menu_status_code or 'unavailable'}），同期{pos_desc}；"
                "阻断发生在「点得了」环节，应优先核查并恢复点单入口，勿先调价或停发。"
            ),
            is_provisional=False,
        )
        hypotheses = (
            CompetingHypothesis(
                hypothesis_id="H-ENTRY-BLOCK",
                label="点单入口故障（菜单未上架或误锁售罄）",
                fault_stage="orderable",
                leads_to_action_kind="check_ordering_entry",
                rationale="同店同规格已有货，但菜单快照直接显示不可点，顾客无法在数字点单入口完成下单。",
                expected_if_true="现场扫码打开门店点单页或查看收银/外卖后台可见该规格下架或售罄锁死；恢复可点后动销应回升。",
                falsified_by="核查点单页与后台发现该规格实际一直可正常下单且归属同一规格编码（即菜单快照采集错位）。",
                distinguishing_check="远程或由驻店人员扫码打开该店点单页并截屏后台商品上下架与售罄开关。",
                check_cost_level="low",
                is_primary=True,
            ),
            CompetingHypothesis(
                hypothesis_id="H-POST-ENTRY-DEMAND",
                label="入口阻断叠加露出/价格/需求偏弱",
                fault_stage="visible_price_demand",
                leads_to_action_kind="check_visibility_price_demand",
                rationale="即使当前菜单不可点是直接断点，门店冰柜陈列或零售价带也可能存在次级瓶颈。",
                expected_if_true=(
                    "点单入口恢复可点后，观察下个周期终端 POS 仍远低于同店同品类基线，"
                    "且存在陈列遮挡或加价偏高。"
                ),
                falsified_by="恢复菜单可点后，未做调价或换陈列即恢复正常动销。",
                distinguishing_check=(
                    "先完成低成本点单入口恢复，再在下个观察周期复核 POS 动销是否回升。"
                ),
                check_cost_level="low",
                is_primary=False,
            ),
            CompetingHypothesis(
                hypothesis_id="H-SNAPSHOT-STALE",
                label="菜单快照滞后或渠道规格回传异常",
                fault_stage="pending_verification",
                leads_to_action_kind="verify_missing_menu_or_mapping",
                rationale="若终端点单后台已恢复但接口回传滞后，可能造成快照仍显示不可点。",
                expected_if_true="后台实时状态显示可点且存在未被同步回来的同规格点单流水。",
                falsified_by="实时打开点单页与快照状态一致，确认确实不可点。",
                distinguishing_check="对照菜单快照记录号与实时点单页截图核验一致度。",
                check_cost_level="low",
                is_primary=False,
            ),
        )
        strongest_alt = hypotheses[1]
        priority_action = PriorityAction(
            action_kind="check_ordering_entry",
            label="优先排查点单入口（核验并确认菜单上架/售罄状态）",
            owner_role="ops",
            cost_level="low",
            is_hold_no_action=False,
            instruction=(
                f"请运营或负责业务员优先核查{g.store_display_name}在 {g.channel} 渠道的点单入口，"
                f"对照证据核验{g.sku_display_name}为何处于 "
                f"{m.menu_status_code or '不可点'} 状态并留存截屏，"
                "由门店确认后再人工恢复上架/可点；恢复前暂不做降价、促销或停发。"
            ),
            why_this_first="排查点单入口成本最低且命中唯一已证实的链路断点，能立刻排除把入口故障误当滞销的风险。",
        )
        next_plan = NextVerificationPlan(
            lowest_cost_check="扫码进入该门店点单页并截屏收银/外卖后台的上下架与售罄开关状态。",
            owner_role="ops",
            cost_level="low",
            pending_verifications=(
                "确认后台售罄/未上架是误操作还是门店主动下架",
                "入口恢复可点后复核下个周期 POS 实销变化",
            ),
            flip_conditions=(
                FlipCondition(
                    observed_result="实时点单页其实可正常下单，仅快照采集延迟或接口错误",
                    flip_to_judgment="入口未阻断，故障下移至露出/价格/需求环节或数据采集口径异常",
                    flip_to_action="排查门店陈列露出、终端价签与竞品需求，并校正菜单采集口径",
                ),
                FlipCondition(
                    observed_result="菜单恢复可点后下个周期 POS 实销仍持续低迷",
                    flip_to_judgment="存在露出不足、终端溢价或需求偏弱等次级瓶颈",
                    flip_to_action="启动门店排面、售价带与客流需求的专项核查",
                ),
            ),
        )

    elif fault_stage == "visible_price_demand":
        price_note = ""
        if m.price_premium_pct is not None and m.price_premium_pct >= spec.price_premium_alert_pct:
            price_note = (
                f"；终端售价 {_fmt_yuan(m.terminal_price_cents)} 较同商圈对照价 "
                f"{_fmt_yuan(m.peer_price_cents)} 偏高 {_fmt_dec(m.price_premium_pct)}%"
            )
        vis_note = "；现场陈列可见度偏弱" if m.display_visible in {"weak", "hidden"} else ""
        judgment = CurrentJudgment(
            status="supported",
            fault_stage="visible_price_demand",
            headline="已排除点单入口故障；故障落在「看得到 / 价格 / 需求」下游转化环节",
            summary=(
                f"{g.store_display_name}的{g.sku_display_name}在 {g.window_start.isoformat()} 至 "
                f"{g.window_end.isoformat()} 期间，{stock_desc}且 {g.channel} 菜单确认可点，"
                f"但{pos_desc}（同店同品类对照基线 {_fmt_dec(m.peer_baseline_qty)}）"
                f"{vis_note}{price_note}；不应再归咎于点单入口，需区分露出、价格与需求。"
            ),
            is_provisional=False,
        )
        # 按线索排序主假设（陈列弱 vs 终端溢价 vs 客流需求），始终给出 3 条不同动作假设
        h_vis = CompetingHypothesis(
            hypothesis_id="H-VISIBILITY-WEAK",
            label="露出不足（冰柜排面靠下/被遮挡或菜单排序折叠）",
            fault_stage="visible",
            leads_to_action_kind="check_visibility_price_demand",
            rationale="菜单虽可点，但顾客在冰柜与点单页首屏不易看到该规格，导致曝光转化偏低。",
            expected_if_true="现场冰柜照片显示排面位于底层/角落，或点单页该规格排在折叠分类底部；调整排面与排序后动销改善。",
            falsified_by="门店冰柜黄金位满排面陈列且点单首页首屏可见，但销量依旧低迷。",
            distinguishing_check="收集冰柜正视图与点单页分类排序截屏，同时记录门店实售价与同品类主销竞品价。",
            check_cost_level="low",
            is_primary=(m.display_visible in {"weak", "hidden"}),
        )
        h_price = CompetingHypothesis(
            hypothesis_id="H-PRICE-PREMIUM",
            label="终端售价偏高（零售加价偏离同商圈/同菜单竞品价带）",
            fault_stage="sold",
            leads_to_action_kind="review_terminal_pricing",
            rationale=(
                "菜单可点但终端标价显著高于周边同规格或同菜单替代品，顾客倾向点更便宜的同类饮品。"
            ),
            expected_if_true="核对价签与菜单价格确认高于同商圈对照价带，且同店同品类平价竞品动销明显更好。",
            falsified_by="实售价与周边持平，或同菜单高价位竞品同样热销而仅本规格卖不动。",
            distinguishing_check="远程截屏菜单内本品与同品类主销品标价对比（成本最低，无需立刻让利降价）。",
            check_cost_level="low",
            is_primary=(
                m.display_visible not in {"weak", "hidden"}
                and m.price_premium_pct is not None
                and m.price_premium_pct >= spec.price_premium_alert_pct
            ),
        )
        h_demand = CompetingHypothesis(
            hypothesis_id="H-DEMAND-OR-COMPETITOR",
            label="门店客流下滑或已被竞品/替代规格分流",
            fault_stage="sold",
            leads_to_action_kind="review_store_demand_and_mix",
            rationale="若曝光和售价均正常，低动销更可能来自整店客流收缩、季节切换或竞品强推搭赠替代。",
            expected_if_true="同门店同品类整体 POS 同步下滑，或店员反馈顾客集中转向特定竞品规格。",
            falsified_by="同门店同品类总体动销平稳，仅本规格单独掉量且可归因于排面或价差。",
            distinguishing_check="对照同门店同品类本周总单量与竞品动销反馈，避免错把整店客流下滑当单品问题。",
            check_cost_level="medium",
            is_primary=(not h_vis.is_primary and not h_price.is_primary),
        )
        has_price_signal = (
            m.price_premium_pct is not None
            and m.price_premium_pct >= spec.price_premium_alert_pct
        )
        ordered = sorted(
            (h_vis, h_price, h_demand),
            key=lambda h: (
                0 if h.is_primary else 1,
                0 if (h.hypothesis_id == "H-PRICE-PREMIUM" and has_price_signal) else 1,
                h.hypothesis_id,
            ),
        )
        hypotheses = tuple(ordered)
        strongest_alt = hypotheses[1]
        priority_action = PriorityAction(
            action_kind="check_visibility_price_demand",
            label="先做低成本露出/价签/同品类基线三合一核查（不查点单入口，不先降价）",
            owner_role="sales",
            cost_level="low",
            is_hold_no_action=False,
            instruction=(
                f"已确认{g.store_display_name}的 {g.channel} 菜单可点，无需排查点单入口；"
                "请业务员先远程或巡店核查以下事项：点单页排序位置与标价、冰柜排面照片、同店同品类主销竞品表现，"
                "区分清是露出弱、终端加价偏高还是客流需求下滑后再决定调排面或谈价。"
            ),
            why_this_first="一次低成本图文核查即可同时区分「露出」「价格」「需求」三条路径，避免未经核查就盲目给特价或停供。",
        )
        next_plan = NextVerificationPlan(
            lowest_cost_check=(
                "远程截屏点单页排序与实售价 + 业务员拍一张冰柜正视图并核对同店同品类总单量走势。"
            ),
            owner_role="sales",
            cost_level="low",
            pending_verifications=(
                "核对冰柜实际排面层位与是否被竞品遮挡",
                "核对终端菜单标价与同商圈同品类主销价带差异",
                "核对同门店同品类整体客流/单量是否同步下滑",
            ),
            flip_conditions=(
                FlipCondition(
                    observed_result="冰柜处于黄金位且菜单首屏可见，但终端标价明显高于同店竞品",
                    flip_to_judgment="终端售价偏高（非露出不足）",
                    flip_to_action="与门店协商合理零售价带或活动组合，而非反复调陈列",
                ),
                FlipCondition(
                    observed_result="排面良好、价格持平，且同门店同品类整体单量同步下跌",
                    flip_to_judgment="门店客流或需求波动（非单品执行故障）",
                    flip_to_action="下调补货节奏防压货与临期，暂不做单品费用投入",
                ),
            ),
        )

    elif fault_stage == "pending_verification":
        gap_summary = "；".join(aligned.data_gaps) if aligned.data_gaps else "关键环节证据缺失"
        unmapped_hint = (
            f"检测到 {len(aligned.unmapped_records)} 条疑似外部记录缺少可靠标识映射，"
            "已单列至 unmapped_records，严禁按名称或时间相近强行合并。"
            if aligned.unmapped_records
            else "未拉取到本门店本规格的菜单可点状态或终端实销快照。"
        )
        judgment = CurrentJudgment(
            status="provisional_insufficient_data",
            fault_stage="pending_verification",
            headline="证据不足，暂不下定论（待核：菜单状态或跨表身份映射缺失）",
            summary=(
                f"{g.store_display_name}的{g.sku_display_name}在 {g.window_start.isoformat()} 至 "
                f"{g.window_end.isoformat()} 期间，{stock_desc}，{pos_desc}，但当前关键链路存在缺口"
                f"（{gap_summary}）。{unmapped_hint}临时判断仅停留在「待补核验」，不得误判为点单入口故障或需求差。"
            ),
            is_provisional=True,
            provisional_reason=gap_summary,
        )
        hypotheses = (
            CompetingHypothesis(
                hypothesis_id="H-DATA-MAPPING-GAP",
                label="跨表标识映射断链或菜单采集缺失（先补映射与状态再定因）",
                fault_stage="pending_verification",
                leads_to_action_kind="verify_missing_menu_or_mapping",
                rationale="缺少已确认的外部门店编码/商品规格映射或菜单快照时，无法确认「点得了」环节真实状态。",
                expected_if_true="补录可靠门店编码与规格映射（或补查菜单快照）后，未对应记录可准确归位并显露真实链路断点。",
                falsified_by="确认外部系统不存在映射错位且菜单快照完整回传后，问题转为明确的入口故障或下游转化偏低。",
                distinguishing_check=(
                    "核对 1 张门店收银/点单商品编码与 ERP 门店编码、商品条码，"
                    "确认并补齐可靠映射与菜单可点状态。"
                ),
                check_cost_level="low",
                is_primary=True,
            ),
            CompetingHypothesis(
                hypothesis_id="H-SUSPECT-ENTRY-UNVERIFIED",
                label="待核候选：门店点单入口实际不可点",
                fault_stage="orderable",
                leads_to_action_kind="check_ordering_entry",
                rationale="若补核后发现门店菜单确未上架或售罄，则将迅速收敛为点单入口故障。",
                expected_if_true="补齐可靠映射并打开该门店真实点单页后，确认本规格处于未上架或售罄状态。",
                falsified_by="打开真实点单页可见本规格正常上架且可下单。",
                distinguishing_check="核实门店真实身份后，扫码确认点单页中该规格是否可点。",
                check_cost_level="low",
                is_primary=False,
            ),
            CompetingHypothesis(
                hypothesis_id="H-SUSPECT-DEMAND-UNVERIFIED",
                label="待核候选：入口正常但陈列露出、售价或需求偏弱",
                fault_stage="visible_price_demand",
                leads_to_action_kind="check_visibility_price_demand",
                rationale="若补核后确认菜单可点，则需转向核查门店露出、标价和客流需求。",
                expected_if_true="菜单确认可点但 POS 仍低，同时出现排面偏弱、溢价或客流下滑证据。",
                falsified_by="补齐映射后发现实际 POS 销量归位正常（此前仅因断链漏计）。",
                distinguishing_check="先补齐可靠映射重算实销与菜单状态，再决定是否启动巡店核查。",
                check_cost_level="medium",
                is_primary=False,
            ),
        )
        strongest_alt = hypotheses[1]
        priority_action = PriorityAction(
            action_kind="verify_missing_menu_or_mapping",
            label="先补核缺失的菜单状态或门店/规格可靠标识映射（暂不改价、不停发）",
            owner_role="ops",
            cost_level="low",
            is_hold_no_action=False,
            instruction=(
                f"请运营先核实{g.store_display_name}（{g.store_canonical_key}）与{g.sku_display_name}"
                f"（{g.canonical_sku}）在 {g.channel} 系统的准确编码映射并补查菜单可点状态；"
                "未核清前不对门店下定论，也不调整供货价或停发货。"
            ),
            why_this_first="在关键链路数据缺失或映射未核实前采取任何业务干预都存在高误判风险，先用最低成本补齐单次核验最稳妥。",
        )
        pending_items = list(aligned.data_gaps)
        if aligned.unmapped_records:
            pending_items.append(
                "逐条核对 unmapped_records 中隔离的未对应记录，确认真实归属后再通过可靠标识绑定"
            )
        next_plan = NextVerificationPlan(
            lowest_cost_check="核对门店真实外部编码与商品条码/规格映射，并截屏确认当前点单页可点状态。",
            owner_role="ops",
            cost_level="low",
            pending_verifications=tuple(pending_items),
            flip_conditions=(
                FlipCondition(
                    observed_result="补齐可靠映射后确认菜单不可点（未上架或售罄锁死）",
                    flip_to_judgment="「点得了」环节故障",
                    flip_to_action="优先排查并恢复点单入口",
                ),
                FlipCondition(
                    observed_result="补齐可靠映射后确认菜单可点，且 POS 仍显著低于基线",
                    flip_to_judgment="露出/价格/需求转化问题",
                    flip_to_action="低成本核查陈列位、终端标价与同品类客流",
                ),
                FlipCondition(
                    observed_result="补齐可靠映射后实际 POS 销量归位且与基线持平",
                    flip_to_judgment="正常动销（此前仅因断链漏计）",
                    flip_to_action="先不处理",
                ),
            ),
        )

    elif fault_stage == "in_stock":
        judgment = CurrentJudgment(
            status="supported",
            fault_stage="in_stock",
            headline="上游断点在「有货」环节：门店当前实盘结存为 0，应先核查补货履约",
            summary=(
                f"{g.store_display_name}的{g.sku_display_name}在 {g.window_start.isoformat()} 至 "
                f"{g.window_end.isoformat()} 期间门店实盘在库 0，"
                "并非「有货没卖动」；应先核实补货与配送履约。"
            ),
            is_provisional=False,
        )
        hypotheses = (
            CompetingHypothesis(
                hypothesis_id="H-STORE-OOS",
                label="门店已卖空或未及时补货上架",
                fault_stage="in_stock",
                leads_to_action_kind="check_store_replenishment",
                rationale="门店实盘在库为 0，下游无法产生转化。",
                expected_if_true="后仓与货架均无实物，或近期送货未签收到店。",
                falsified_by="门店后仓有整箱库存仅未补进冰柜（属于陈列补货执行问题）。",
                distinguishing_check="核对最近一张送货单签收情况并确认门店后仓是否存货。",
                check_cost_level="low",
                is_primary=True,
            ),
            CompetingHypothesis(
                hypothesis_id="H-BACKROOM-UNSHELVED",
                label="后仓有货但未补货到前台货架/冰柜",
                fault_stage="visible",
                leads_to_action_kind="check_visibility_price_demand",
                rationale="若 ERP 近期已签收但前台盘点为 0，可能是货堆在后仓未上架。",
                expected_if_true="门店后仓存在未拆箱库存，前台冰柜空位。",
                falsified_by="后仓同样无库存，确认需重新下补货单。",
                distinguishing_check="电话或巡店确认后仓结存并核对最近签收单。",
                check_cost_level="low",
                is_primary=False,
            ),
        )
        strongest_alt = hypotheses[1]
        priority_action = PriorityAction(
            action_kind="check_store_replenishment",
            label="先核查门店缺货原因与最近送货签收（后仓积压 vs 真缺货）",
            owner_role="sales",
            cost_level="low",
            is_hold_no_action=False,
            instruction=(
                f"请业务员先核对{g.store_display_name}最近签收记录与后仓实物，区分真缺货补单还是后仓未补上架。"
            ),
            why_this_first="有货是整条业务链的前提，门店结存为 0 时排查菜单或价格无实际意义。",
        )
        next_plan = NextVerificationPlan(
            lowest_cost_check="核对最近送货单签收状态并确认门店后仓是否有未拆箱库存。",
            owner_role="sales",
            cost_level="low",
            pending_verifications=("确认后仓是否存在未补上架库存",),
            flip_conditions=(
                FlipCondition(
                    observed_result="后仓仍有充足库存仅未补进冰柜",
                    flip_to_judgment="陈列补货执行问题",
                    flip_to_action="协助店员完成补货上架，暂不新增订货",
                ),
            ),
        )

    else:
        # fault_stage == "none_detected" → 允许输出「先不处理」
        judgment = CurrentJudgment(
            status="hold_no_action",
            fault_stage="none_detected",
            headline="当前无证据需要改变经营决策，建议「先不处理」",
            summary=(
                f"{g.store_display_name}的{g.sku_display_name}在 {g.window_start.isoformat()} 至 "
                f"{g.window_end.isoformat()} 期间，{stock_desc}，{g.channel} 菜单可点，"
                f"且{pos_desc}（同店同品类对照基线 {_fmt_dec(m.peer_baseline_qty)}），"
                "业务链各环未见异常断点，无需额外干预。"
            ),
            is_provisional=False,
        )
        hypotheses = (
            CompetingHypothesis(
                hypothesis_id="H-NORMAL-VARIATION",
                label="正常动销波动（无需干预）",
                fault_stage="none_detected",
                leads_to_action_kind="hold_no_action",
                rationale="有货、菜单可点、POS 实销处于同店同品类正常区间，无改判依据。",
                expected_if_true="下个观察周期继续保持平稳动销与正常补货节拍。",
                falsified_by="下个观察周期 POS 实销跌破基线警戒比例或菜单转为不可点。",
                distinguishing_check="保持常规周期监控，不增加人工巡店或促销动作。",
                check_cost_level="low",
                is_primary=True,
            ),
            CompetingHypothesis(
                hypothesis_id="H-EARLY-SOFTENING",
                label="早期动销放缓前兆（暂缺足够证据）",
                fault_stage="visible_price_demand",
                leads_to_action_kind="check_visibility_price_demand",
                rationale="小幅低于基线可能是偶发波动，也可能是排面弱化或竞品切入的早期信号。",
                expected_if_true="连续观察窗口内 POS 相对基线持续下滑，且伴随排面缩减或价差扩大。",
                falsified_by="下个观察周期实销回稳或维持在正常基线区间。",
                distinguishing_check="等待下个自然周期数据自然复核，避免对正常噪声过度反应。",
                check_cost_level="low",
                is_primary=False,
            ),
        )
        strongest_alt = hypotheses[1]
        priority_action = PriorityAction(
            action_kind="hold_no_action",
            label="先不处理",
            owner_role="ops",
            cost_level="low",
            is_hold_no_action=True,
            instruction="当前各环节数据正常且无证据改变既有补货与定价决策，先不处理，按常规周期复查即可。",
            why_this_first="在缺乏明确异常证据时不贸然干预，可避免打扰门店与浪费业务员巡店成本。",
        )
        next_plan = NextVerificationPlan(
            lowest_cost_check="继续沿用常规周期观测，不发起额外人工核查。",
            owner_role="ops",
            cost_level="low",
            pending_verifications=(),
            flip_conditions=(
                FlipCondition(
                    observed_result="下个观察周期菜单转为不可点（下架或售罄锁死）",
                    flip_to_judgment="「点得了」环节故障",
                    flip_to_action="立即优先排查点单入口",
                ),
                FlipCondition(
                    observed_result="下个观察周期 POS 相对同店同品类基线出现显著断崖下滑",
                    flip_to_judgment="露出/价格/需求异常",
                    flip_to_action="启动低成本陈列、价签与客流核查",
                ),
            ),
        )

    all_disclosures = list(aligned.disclosures)
    all_disclosures.append(
        "本报告仅执行只读诊断，不自动写回 ERP、停发、调价或联系客户；"
        "历史机制案例仅提供待核解释，不改写本案事实。"
    )
    if role == "sales":
        all_disclosures.append("当前为业务员岗位视角：所有成本、进价、毛利与财务敏感字段已硬隔离。")

    draft_report = DiagnosisReport(
        skill_id=spec.skill_id,
        skill_version=spec.version,
        case_id=aligned.case_id,
        target_decision=spec.target_decision,
        grain=aligned.grain,
        business_chain=chain,
        mechanism_signature=sig,
        data_authenticity=aligned.data_authenticity,
        is_business_acceptance=False,
        model_binding="none_deterministic_default",
        current_judgment=judgment,
        case_evidence=aligned.evidence_items,
        unmapped_records=aligned.unmapped_records,
        retrieved_mechanism_cases=recalled,
        strongest_alternative=strongest_alt,
        competing_hypotheses=hypotheses,
        priority_action=priority_action,
        next_verification_and_flip_conditions=next_plan,
        aligned_metrics=aligned.metrics,
        disclosures=tuple(all_disclosures),
    )

    llm_text, fallback_reason, model_binding = _optional_llm_narrative(
        draft_report.to_verifier_facts(),
        draft_report.render_verified_summary_text(),
        llm_gateway=llm_gateway,
        allow_external_llm=allow_external_llm,
    )

    final_report = DiagnosisReport(
        skill_id=draft_report.skill_id,
        skill_version=draft_report.skill_version,
        case_id=draft_report.case_id,
        target_decision=draft_report.target_decision,
        grain=draft_report.grain,
        business_chain=draft_report.business_chain,
        mechanism_signature=draft_report.mechanism_signature,
        data_authenticity=draft_report.data_authenticity,
        is_business_acceptance=False,
        model_binding=model_binding,
        current_judgment=draft_report.current_judgment,
        case_evidence=draft_report.case_evidence,
        unmapped_records=draft_report.unmapped_records,
        retrieved_mechanism_cases=draft_report.retrieved_mechanism_cases,
        strongest_alternative=draft_report.strongest_alternative,
        competing_hypotheses=draft_report.competing_hypotheses,
        priority_action=draft_report.priority_action,
        next_verification_and_flip_conditions=draft_report.next_verification_and_flip_conditions,
        aligned_metrics=draft_report.aligned_metrics,
        disclosures=draft_report.disclosures,
        llm_narrative=llm_text,
        llm_narrative_fallback_reason=fallback_reason,
    )
    # 角色敏感键纵深复检
    _scrub_for_role(final_report.to_dict(), role)
    return final_report


def diagnose_case_from_db(
    session: Session,
    tenant_id: str,
    *,
    case_id: str,
    store_canonical_key: str,
    canonical_sku: str,
    channel: str,
    window_start: date,
    window_end: date,
    role: str = "boss",
    pack_key: str | None = None,
    channel_pattern: str = "digital_menu_ordering",
    terminal_observations: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    extra_identity_registry: IdentityRegistry | None = None,
    terminal_data_authenticity: DataAuthenticity | None = None,
    llm_gateway: LLMGateway | None = None,
    allow_external_llm: bool = False,
) -> DiagnosisReport:
    """复用现有 PostgreSQL 只读会话与 FORCE RLS 执行单案「按机制找连接」经营诊断。"""
    aligned = fetch_erp_case_evidence_db(
        session,
        tenant_id,
        case_id=case_id,
        store_canonical_key=store_canonical_key,
        canonical_sku=canonical_sku,
        channel=channel,
        window_start=window_start,
        window_end=window_end,
        pack_key=pack_key,
        channel_pattern=channel_pattern,
        terminal_observations=terminal_observations,
        extra_identity_registry=extra_identity_registry,
        terminal_data_authenticity=terminal_data_authenticity,
    )
    return diagnose_stocked_not_selling(
        aligned,
        role=role,
        llm_gateway=llm_gateway,
        allow_external_llm=allow_external_llm,
    )


def render_report_for_role(report: DiagnosisReport, role: str) -> dict[str, Any]:
    """按岗位权限脱敏输出可 JSON 序列化的固定五段报告字典。"""
    return _scrub_for_role(report.to_dict(), role)
