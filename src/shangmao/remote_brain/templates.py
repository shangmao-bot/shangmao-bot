# ruff: noqa: E501
"""远端云端大脑响应的本地中文文案渲染模板（纯 UI 展示字典，零闭源算法或权重）。"""

from __future__ import annotations

import re
from typing import Any

_STATIC_DAY_LITERAL_RE = re.compile(r"(\d+)(?:至(\d+))?\s*天")


def template_static_day_literals(key: str) -> tuple[int, ...]:
    """提取本地静态模板正文里固化的天数常量（绝不含云端 slots），供 Verifier 2.0 核对。"""
    tpl = REMOTE_BRAIN_TEMPLATES.get(key)
    if not tpl:
        return ()
    # 剔除 {slot} 占位后再抽取静态数字常量
    stripped = re.sub(r"\{[^{}]*\}", "", tpl)
    out: list[int] = []
    for m in _STATIC_DAY_LITERAL_RE.finditer(stripped):
        out.append(int(m.group(1)))
        if m.group(2):
            out.append(int(m.group(2)))
    return tuple(dict.fromkeys(out))


def render_template_zh(key: str, slots: dict[str, Any] | None = None) -> str:
    tpl = REMOTE_BRAIN_TEMPLATES.get(key)
    if tpl is None:
        raise ValueError(f"未知的云端文案模板键: {key!r}")
    try:
        return tpl.format(**(slots or {}))
    except KeyError as exc:
        raise ValueError(f"云端文案模板 {key!r} 缺少必需槽位: {exc}") from None

REMOTE_BRAIN_TEMPLATES: dict[str, str] = {
    # 能力说明
    "cap_outlet_scoring": "基于同类店对比、商品结构空缺与商圈环境先验，生成高潜售点与该卖未卖清单",
    "cap_churn_4ledger": "结合采购周期、应收账龄、近期退货与价盘变化四本账，对大客户断单做排查归因",
    "cap_margin_bleed_stop": "按资金安全带、价格倒挂、临过期费用与临期库存排定止血优先级，并指引本地沙盘试算",
    "cap_tier_b_placeholder": "预留外部合作专家技能插槽（未登记有效商业授权前处于停用状态）",
    # 空白高潜（清单 1a）
    "prospect_high_multi_signal": "周边环境先验属{trade_area_code}，邻近有{nearby_peer_count}家已合作同业态老店（最近距离档位：{distance_band}），主推品类契合度较高",
    "prospect_chain_central_buy_warning": "疑似统采连锁门店（环境先验{trade_area_code}，邻近同业态老店{nearby_peer_count}家），单店直推可能受总部统采约束，建议先确认采购权限",
    "prospect_watch_limited_factors": "当前可用判断维度仅{valid_factor_count}项，证据有限，先列为观察名单待补充信息",
    # 老店深挖（清单 1b）
    "existing_high_headroom": "在{seg_level}级同类店（样本{peer_n}家）中，该店在售品项宽度低于中位数约{sku_width_gap}个且采购规模档位有提升空间",
    "existing_moderate_headroom": "对照{seg_level}级同类店（样本{peer_n}家），该店存在部分品类或规模档位提升空间，可供老板抽查复核",
    "existing_watch_small_sample": "当前{seg_level}级同类店完整观察样本仅{peer_n}家，先作观察记录，待样本充足后再定级",
    # 该卖未卖与铺货覆盖（清单 2/3）
    "gap_strong_category_missing": "{seg_level}级同类店{peer_n}家中已有{peer_m}家在售（其中{peer_r}家近期复购），该店暂未采购此品类且供货条件齐备",
    "gap_strong_hero_missing": "{seg_level}级同类店{peer_n}家中已有{peer_m}家铺入该核心单品（{peer_r}家复购），该店尚未引入",
    "gap_normal_review": "{seg_level}级同类店{peer_n}家中有{peer_m}家在售，属{gap_type}空缺，建议结合门店实际情况评估",
    "gap_substitute_present": "{seg_level}级同类店{peer_n}家中有{peer_m}家在售，但该店已购同品牌系列相近品，优先级已自动下调",
    "gap_missing_condition": "同类店{peer_n}家中有{peer_m}家在售，但存在待核条件（{missing_condition_summary}），暂不列入强推",
    # 断单四账归因
    "diag_label_churn_insufficient_data": "历史采购记录不足或尚未超周期（暂不判流失）",
    "diag_label_churn_credit_ar_lock": "授信锁单或超期欠款阻断下单",
    "diag_label_churn_return_dispute": "近期退货异常或售后客诉疑似引发停购",
    "diag_label_churn_price_or_sku_cut": "价盘变动或单品被替代（整店仍在合作）",
    "diag_label_churn_competitor_or_relation": "无明显账务与售后异常，疑似竞品切入或客情松动",
    "diag_label_churn_seasonal_watch": "季节性波动或正常消化期，先观察复核",
    "diag_summary_churn_insufficient": "该店历史仅{order_count_history}次下单，距上次采购{days_since_last}天（参考周期{median_cycle_days}天），证据不足，不作流失定性",
    "diag_summary_churn_credit_ar": "该店已{days_since_last}天未下单（中位周期{median_cycle_days}天），同期应收账龄处于{ar_overdue_bucket}档或触发授信锁单，优先核对往来账务",
    "diag_summary_churn_return_dispute": "该店已{days_since_last}天未下单（中位周期{median_cycle_days}天），近期退货率档位为{recent_return_rate_band}且出现异常抬升，优先复核退货原单与货损原因",
    "diag_summary_churn_price_sku": "该品已{days_since_last}天未补单，但近30天该店仍有{active_other_skus_30d}个其他品在动销（价盘变化：{price_change_band}），更偏向单品价格或结构切换",
    "diag_summary_churn_competitor": "该店已{days_since_last}天整店无下单（中位周期{median_cycle_days}天），账龄、退货与价盘均未见明显异常，疑似外部竞品切走或客情变化",
    "diag_summary_churn_seasonal": "该店已{days_since_last}天未下单（中位周期{median_cycle_days}天），当前处于{seasonal_tag}场景，建议先核实营业与库存消化节奏",
    # 负毛利与资金止血
    "diag_label_bleed_cost_missing": "成本主数据缺失，暂不对盈利作定性判断",
    "diag_label_bleed_cash_emergency": "优先守住现金流与资金安全带红线",
    "diag_label_bleed_promo_expiry_leak": "优先堵住临过期厂家费用与临期库存失血口",
    "diag_label_bleed_price_inversion": "优先止住多级倒挂与负毛利单品出血",
    "diag_label_bleed_margin_drift": "毛利结构承压，建议复核品类与价格带配置",
    "diag_label_bleed_healthy": "当前未触发资金安全带或倒挂告警，按常规节奏巡检",
    "diag_summary_bleed_cost_missing": "当前范围成本缺失档位为{missing_cost_ratio_band}，按确定性口径无法核算真实毛利，建议先由财务补齐采购成本后再复算",
    "diag_summary_bleed_cash_emergency": "已触发{safety_floor_count}项不可降级资金安全带红线（应收账龄档位：{ar_overdue_bucket}），建议先堵资金与授信敞口再谈规模扩张",
    "diag_summary_bleed_promo_expiry": "存在{unclaimed_promo_expiring_count}笔临近申报期的厂家费用与{expiry_risk_sku_count}个临期风险品项，时间窗口紧迫，建议先清点凭据与临期批次",
    "diag_summary_bleed_price_inversion": "检测到倒挂明细（一级{l1_count}条、二级{l2_count}条、三级{l3_count}条）及{negative_margin_sku_count}个负毛利品项，建议先按已核成本行止血并用本地沙盘测算调价影响",
    "diag_summary_bleed_margin_drift": "当前毛利处于{margin_band}档（走势：{margin_trend_band}），暂未触发紧急安全带，建议结合本地毛利瀑布排查拉低品项",
    "diag_summary_bleed_healthy": "资金安全带、价格倒挂与临期费用指标均未触警，保持现有核对节奏即可",
    # 反例核查
    "ce_hq_central_billing_cycle": "反例核查：该店由连锁总部统一结算，应收账龄延长可能是总部集中对账周期所致，未必是坏账或停合作",
    "ce_cross_month_settlement_lag": "反例核查：已确认存在跨月对账或返利后结习惯，请先核查未过账回单与红冲单再定性",
    "ce_seasonal_or_holiday_pause": "反例核查：当前存在{seasonal_tag}因素（如寒暑假、节后消库存或暂停营业），先核实门店是否正常营业",
    "ce_partial_sku_active": "反例核查：该店近30天仍在采购其他{active_other_skus_30d}个品项，并非整店流失，避免按整店断单方式误沟通",
    "ce_high_missing_cost_bias": "反例核查：成本缺失比例较高（{missing_cost_ratio_band}），整体毛利趋势存在偏差风险，仅针对已核清成本的明细处置",
    "ce_promo_rebate_off_invoice": "反例核查：部分看似倒挂的单品可能存在账外厂家货补或季度返利，核对厂家有效政策后再决定是否停供",
    "ce_unallocated_receipt_false_overdue": "反例核查：存在未认领或未核销银行回单，实际回款可能已到账，先完成回单勾稽再催收",
    # 老板建议与权衡
    "opt_finance_reconcile_ar_act": "请财务先拉取该客户近90天往来对账单与未核销回单，确认真实欠款后再决定是否临时解封额度",
    "opt_finance_reconcile_ar_tradeoff": "权衡：先对账可避免误催大客伤客情，但会多花1至2天核对时间",
    "opt_manager_credit_review_act": "由销售经理带对账单上门沟通回款节点，视历史信用协商分期回款或先款后货方案",
    "opt_manager_credit_review_tradeoff": "权衡：先款后货能立刻控住坏账风险，但短期可能降低该店单次拿货量",
    "opt_review_return_vouchers_act": "调阅近期退货原单并核对破损/临期/发错货原因，由主管回访门店确认售后方案",
    "opt_review_return_vouchers_tradeoff": "权衡：主动处理售后有助于挽回合作，若涉及货损赔付需先明确责任归属与费用口径",
    "opt_check_price_policy_act": "请运营核对近期调价记录与竞品同类规格价盘，评估是否恢复原搭赠或替换更适配规格",
    "opt_check_price_policy_tradeoff": "权衡：给搭赠可提高恢复下单机会，但需在本地确认不会拉穿底价红线",
    "opt_manager_relationship_visit_act": "安排销售主管下一次顺路拜访该店（可配合录音卡留档），摸清门店当前陈列与竞品政策",
    "opt_manager_relationship_visit_tradeoff": "权衡：面对面了解真实原因最准确，但会占用主管外勤时间",
    "opt_observe_one_more_cycle_act": "暂不主动干预，留待下一个采购周期结束后由系统自动复查是否自然复购",
    "opt_observe_one_more_cycle_tradeoff": "权衡：零打扰成本低，但若确属外部切客会晚半个月察觉",
    "opt_backfill_cost_master_act": "请财务优先补齐缺成本品项的基准采购价与换算单位，再重新触发毛利与倒挂核验",
    "opt_backfill_cost_master_tradeoff": "权衡：前期需花时间核对采购入库单，但能避免按失真成本做错停供或调价决策",
    "opt_freeze_risky_credit_act": "先对触发安全带的超期账款与未认领回单逐笔勾稽，由老板与财务共审高风险客户授信上限",
    "opt_freeze_risky_credit_tradeoff": "权衡：收紧授信能直接保护现金流，但可能阶段性影响部分老客户出货节奏",
    "opt_collect_promo_vouchers_act": "按到期日倒排清单，由财务牵头催齐临过期厂家费用的执行照片与签收回执，优先完成申报",
    "opt_collect_promo_vouchers_tradeoff": "权衡：可在过期前挽回已垫付费用，需占用财务与经办人短期核单精力",
    "opt_clearance_expiry_plan_act": "请仓配与运营对照本地临期分级清单，按先调拨快消渠道、再折让清库的顺序处理正常仓临期批次",
    "opt_clearance_expiry_plan_tradeoff": "权衡：提前折让会牺牲部分当期毛利，但可减少过期全损与退货成本",
    "opt_run_local_whatif_inversion_act": "针对一级/二级倒挂品项，先核对是否存在账外厂家返利，再用本地只读沙盘试算调价或停赠后的影响",
    "opt_run_local_whatif_inversion_tradeoff": "权衡：先在本地沙盘测算不冒业务风险，调价执行时需兼顾重点渠道价盘稳定",
    "opt_review_margin_waterfall_act": "在本地工作台查看三因子毛利瀑布，区分是售价下滑、进价抬升还是低毛利品占比扩大所致",
    "opt_review_margin_waterfall_tradeoff": "权衡：先定因再动手不易误伤引流大单品，见效节奏相对温和",
    "opt_keep_routine_monitor_act": "维持现有周度复盘与月底两道对账节奏，无需额外干预",
    "opt_keep_routine_monitor_tradeoff": "权衡：节省管理精力，继续依赖既有安全带阈值自动预警",
    # 复查建议
    "followup_check_store_reorder_14d": "14天后自动核查该门店在本地ERP是否产生净出库复购订单",
    "followup_check_ar_reconciled_7d": "7天后复查该客户应收账龄档位与未核销回单是否下降",
    "followup_check_return_rate_30d": "30天后复查该门店退货率是否回落至正常区间",
    "followup_check_safety_floor_7d": "7天后复查已触发的资金安全带红线数量是否减少",
    "followup_check_promo_claimed_14d": "14天后核对临过期厂家费用申报状态是否补齐回执",
    "followup_check_inversion_count_14d": "14天后复查一级与二级价格倒挂明细条数是否收敛",
    "followup_check_cost_coverage_7d": "7天后核查采购成本主数据覆盖率是否达到可核算阈值",
}
