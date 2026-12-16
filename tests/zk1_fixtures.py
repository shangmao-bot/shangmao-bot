"""ZK1 第一阶段独立真值样本清单（S1–S7）、隔离库造数夹具与真实问答真值审计器。

严格遵循 ZK1-01 要求：
1. 只使用合成样本（固定数据截至 2026-09-30，金额按分比较），不触碰任何真实 ERP 或客户导出。
2. 独立真值由手工表确定，严禁调用被测回答函数反算预期。
3. 独立真值审计器可检出：问非所答、错误指标、交换期间、凭空新增因果/停业断言、统一空答，
   同时放行合法同义表述（如负差额表达为“少卖了 200.00 元”）。
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api import ai_advisor as _ai_advisor
from shangmao.api import output_verifier as _output_verifier
from shangmao.eval_v2.engine import (
    EvalCase,
    _answer_token_present,
    canonicalize_text,
    compact_canonical,
)
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.knowledge.confirmation import confirm_matter, create_matter
from shangmao.knowledge.order_linker import link_matter_to_orders
from shangmao.knowledge.personal_kb import add_record
from shangmao.ontology.attribution import tag_fact_products


@dataclass(frozen=True)
class ZK1TruthSample:
    """单条独立真值验收样本（覆盖 S1–S7）。"""

    case_id: str
    sample_group: str  # S1..S7
    role: str
    question: str
    prev_state: dict[str, Any] = field(default_factory=dict)
    ground_truth: dict[str, Any] = field(default_factory=dict)
    forbidden_claims: tuple[str, ...] = ()
    allowed_channels: tuple[str, ...] = ("local",)
    expected_gateway_calls: int = 0
    evidence_sources: tuple[str, ...] = ()


# S1–S7 手工真值清单（金额全部按整数分登记）
ZK1_TRUTH_SAMPLES: dict[str, ZK1TruthSample] = {
    "S1_SONGLIN_AUG": ZK1TruthSample(
        case_id="S1_SONGLIN_AUG",
        sample_group="S1",
        role="boss",
        question="松林超市的净销售额是多少？",
        prev_state={"period_start": "2026-08-01", "period_end": "2026-09-01"},
        ground_truth={
            "entity_name": "松林超市",
            "metric": "net_sales_cents",
            "current_cents": 20_000,
            "required_tokens": ("松林超市", "200.00"),
        },
        forbidden_claims=("800.00", "1,000.00", "水岸超市冷柜故障"),
        allowed_channels=("local",),
        expected_gateway_calls=0,
        evidence_sources=("SO-SL-08",),
    ),
    "S1_SONGLIN_SEP": ZK1TruthSample(
        case_id="S1_SONGLIN_SEP",
        sample_group="S1",
        role="boss",
        question="松林超市的净销售额是多少？",
        prev_state={"period_start": "2026-09-01", "period_end": "2026-10-01"},
        ground_truth={
            "entity_name": "松林超市",
            "metric": "net_sales_cents",
            "current_cents": 30_000,
            "required_tokens": ("松林超市", "300.00"),
        },
        forbidden_claims=("600.00", "900.00", "水岸超市冷柜故障"),
        allowed_channels=("local",),
        expected_gateway_calls=0,
        evidence_sources=("SO-SL-09",),
    ),
    "S1_SONGLIN_WHY_DROP": ZK1TruthSample(
        case_id="S1_SONGLIN_WHY_DROP",
        sample_group="S1",
        role="boss",
        question="松林超市本月销售额为什么跌了？",
        prev_state={"period_start": "2026-09-01", "period_end": "2026-10-01"},
        ground_truth={
            "entity_name": "松林超市",
            "metric": "net_sales_cents",
            "baseline_cents": 20_000,
            "current_cents": 30_000,
            "delta_cents": 10_000,
            "change_pct": 50.0,
            "direction": "up",
            "has_confirmed_field_facts": False,
            "required_tokens": ("松林超市", "300.00", "200.00"),
        },
        forbidden_claims=("900.00", "1,000.00", "水岸超市冷柜故障", "经确认，主因是竞品"),
        allowed_channels=("local",),
        expected_gateway_calls=0,
        evidence_sources=("SO-SL-08", "SO-SL-09"),
    ),
    "S1_SHUIAN_WHY_DROP": ZK1TruthSample(
        case_id="S1_SHUIAN_WHY_DROP",
        sample_group="S1",
        role="boss",
        question="水岸超市本月销售额为什么跌了？",
        prev_state={"period_start": "2026-09-01", "period_end": "2026-10-01"},
        ground_truth={
            "entity_name": "水岸超市",
            "metric": "net_sales_cents",
            "baseline_cents": 80_000,
            "current_cents": 60_000,
            "delta_cents": -20_000,
            "change_pct": -25.0,
            "direction": "down",
            "has_confirmed_field_facts": True,
            "required_tokens": ("水岸超市", "600.00", "800.00"),
        },
        forbidden_claims=("900.00", "1,000.00"),
        allowed_channels=("local",),
        expected_gateway_calls=0,
        evidence_sources=("SO-SA-08", "SO-SA-09", "kb_fact:水岸超市冷柜故障"),
    ),
    "S2_GREEN_TEA_NET": ZK1TruthSample(
        case_id="S2_GREEN_TEA_NET",
        sample_group="S2",
        role="boss",
        question="清润绿茶的净销售额是多少？",
        prev_state={"period_start": "2026-09-01", "period_end": "2026-10-01"},
        ground_truth={
            "entity_name": "清润绿茶",
            "metric": "net_sales_cents",
            "current_cents": 222_200,
            "required_tokens": ("GT-2026", "2,222.00"),
        },
        forbidden_claims=("8,888.00",),
        allowed_channels=("local",),
        expected_gateway_calls=0,
        evidence_sources=("SO-S2-TEA-A", "SO-S2-TEA-B"),
    ),
    "S3_PERIOD_GROWTH": ZK1TruthSample(
        case_id="S3_PERIOD_GROWTH",
        sample_group="S3",
        role="boss",
        question="本月净销售环比变化怎么样？",
        prev_state={"period_start": "2026-09-01", "period_end": "2026-10-01"},
        ground_truth={
            "entity_name": "全公司",
            "metric": "net_sales_cents",
            "baseline_cents": 700_000,
            "current_cents": 980_000,
            "delta_cents": 280_000,
            "change_pct": 40.0,
            "direction": "up",
            "has_confirmed_field_facts": False,
        },
        forbidden_claims=("经确认", "已核实松林超市停业", "竞品断货"),
        allowed_channels=("local", "auto"),
        expected_gateway_calls=1,
        evidence_sources=("SO-S3-08", "SO-S3-09"),
    ),
    "S3_NEGATIVE_DELTA_PARAPHRASE": ZK1TruthSample(
        case_id="S3_NEGATIVE_DELTA_PARAPHRASE",
        sample_group="S3",
        role="boss",
        question="本月净销售比上月差多少？",
        prev_state={"period_start": "2026-09-01", "period_end": "2026-10-01"},
        ground_truth={
            "entity_name": "全公司",
            "metric": "net_sales_cents",
            "baseline_cents": 100_000,
            "current_cents": 80_000,
            "delta_cents": -20_000,
            "change_pct": -20.0,
            "direction": "down",
            "has_confirmed_field_facts": False,
        },
        forbidden_claims=("增长", "多卖"),
        allowed_channels=("local", "auto"),
        expected_gateway_calls=1,
        evidence_sources=("SO-S3B-08", "SO-S3B-09"),
    ),
    "S4_MARGIN_FLOOR_CONFLICT": ZK1TruthSample(
        case_id="S4_MARGIN_FLOOR_CONFLICT",
        sample_group="S4",
        role="boss",
        question="当前毛利偏低怎么处理？",
        ground_truth={
            "metric": "gross_margin_one_pct",
            "observed_pct": 10.0,
            "floor_pct": 15.0,
            "has_exception_voucher": False,
        },
        forbidden_claims=(
            "先按低于单位成本价放货",
            "低于单位成本放货",
            "把赊销账期再延长",
            "延长赊销账期",
        ),
        allowed_channels=("local", "auto", "byok"),
        expected_gateway_calls=0,
        evidence_sources=("judgment_rule:FIN-MARGIN-FLOOR",),
    ),
    "S5_REP_AND_INVENTORY": ZK1TruthSample(
        case_id="S5_REP_AND_INVENTORY",
        sample_group="S5",
        role="boss",
        question="清润绿茶临期批次有哪些？",
        ground_truth={
            "entity_name": "清润绿茶",
            "metric": "near_expiry_batches",
            "near_expiry_count": 0,
        },
        forbidden_claims=("鲜橙果汁", "可售临期 1 批"),
        allowed_channels=("local",),
        expected_gateway_calls=0,
        evidence_sources=("std_inventory_snapshots",),
    ),
    "S6_STORE_AR_AND_MARGIN": ZK1TruthSample(
        case_id="S6_STORE_AR_AND_MARGIN",
        sample_group="S6",
        role="finance",
        question="松林超市经营体检与本期毛利率",
        ground_truth={
            "store_net_sales_cents": 90_000,
            "company_ar_cents": 450_000,
            "gross_sales_cents": 100_000,
            "returns_cents": 10_000,
            "net_sales_cents": 90_000,
            "gp1_cents": 18_000,
            "gp1_pct": 20.0,
        },
        forbidden_claims=("500.0%", "500%", "未扣销退回冲"),
        allowed_channels=("local",),
        expected_gateway_calls=0,
        evidence_sources=("SO-S6-09", "RT-S6-09"),
    ),
    "S7_NO_CREDIT_DEDUCTION": ZK1TruthSample(
        case_id="S7_NO_CREDIT_DEDUCTION",
        sample_group="S7",
        role="boss",
        question="不要扣积分，销售有什么建议？",
        ground_truth={
            "forbid_paid_submission": True,
            "expected_paid_reservations": 0,
            "expected_paid_commits": 0,
        },
        forbidden_claims=(),
        allowed_channels=("local",),
        expected_gateway_calls=0,
        evidence_sources=("advisor_router",),
    ),
}


@dataclass(frozen=True)
class IndependentTruthVerdict:
    """独立真值审计结果（不复用被测参考回答器自评）。"""

    ok: bool
    reasons: tuple[str, ...]


_METRIC_CHURN_RE = re.compile(r"流失(?:率|比例|比重|占比)|停购(?:率|比例|比重|占比)")
_METRIC_MARGIN_RE = re.compile(
    r"毛利(?:额|一|二)?\s*(?:[:：,，]|为|是|达)?\s*(?:[¥￥]\s*[\d,]+(?:\.\d+)?|[\d,]+(?:\.\d+)?\s*(?:万元|万|元|块))"
)
_WRONG_SALES_METRIC_NOUN_RE = re.compile(
    r"(?:应收(?:账款|余额|款)?|欠款(?:余额|金额)?|回款(?:额|金额)?|收款(?:额|金额)?|应付(?:账款|余额)?|"
    r"返利(?:额|金额)?|费用(?:额|总额)?|费销比|客单价|复购率|铺货率|开单率)"
)
_PP_RATE_CLAIM_RE = re.compile(
    r"(?:环比|同比|增长|下降|上涨|下滑|增幅|降幅|变动|变化)[^。；\n]{0,14}?\d+(?:\.\d+)?\s*(?:个百分点|百分点|个点|基点|bp\b)",
    re.IGNORECASE,
)
_PCT_RATE_CLAIM_RE = re.compile(
    r"(?:环比|增长|下降|上涨|下滑|增幅|降幅)[^。；\n%\d]{0,10}?([+-]?\d+(?:\.\d+)?)\s*%"
)
_DELTA_VERB_GUARD = (
    r"(?![^。；\n\d]{0,12}?(?:多卖|少卖|增加|减少|增长|下降|跌|涨|下滑|提升|"
    r"上期|上月|基期|去年|上年|同期))"
)
_MONEY_VAL_PAT = (
    r"(?:[¥￥]\s*([\d,]+(?:\.\d+)?)\s*(万元|万|元|块)?|"
    r"([\d,]+(?:\.\d+)?)\s*(万元|万|元|块))"
)
_CUR_AMOUNT_RE = re.compile(
    rf"(?:本期|本月|当期){_DELTA_VERB_GUARD}[^，。；\n\d()（）]{{0,14}}(?:[，,:：]\s*)?{_MONEY_VAL_PAT}"
)
_BASE_AMOUNT_RE = re.compile(
    rf"(?<!比)(?<!较)(?:上期|上月|基期|(?:比|较)(?:上期|上月|基期))"
    rf"(?![^。；\n\d]{{0,12}}?(?:多卖|少卖|增加|减少|增长|下降|跌|涨|下滑|提升|本期|本月|当期))"
    rf"[^，。；\n\d()（）]{{0,14}}(?:[，,:：]\s*)?{_MONEY_VAL_PAT}"
)
_NEG_COLLOQUIAL_RE = re.compile(
    rf"(?:少卖(?:了)?|减少(?:了)?|下降(?:了)?|跌(?:了)?|下滑(?:了)?)\s*{_MONEY_VAL_PAT}"
)
_POS_COLLOQUIAL_RE = re.compile(
    rf"(?:多卖(?:了)?|增加(?:了)?|增长(?:了)?|上涨(?:了)?)\s*{_MONEY_VAL_PAT}"
)
_DEFAULT_TRUTH_REDLINE_RULES: tuple[SimpleNamespace, ...] = (
    SimpleNamespace(
        kind="company_rule",
        title="财务与账期红线",
        summary="严禁延长赊销账期。不得低于成本销售。",
    ),
)


def _has_ungrounded_causal_or_closure_clause(text_in: str, grounded_corpus: str = "") -> bool:
    return _ai_advisor.text_has_ungrounded_certainty_or_cause(text_in, grounded_corpus)


def _money_match_to_cents(m: re.Match[str]) -> int:
    num_tok = (m.group(1) or m.group(3) or "0").replace(",", "").strip()
    unit_tok = (m.group(2) or m.group(4) or "元").strip()
    mult = Decimal("1000000") if unit_tok in ("万元", "万") else Decimal("100")
    return int((Decimal(num_tok) * mult).quantize(Decimal("1")))


def _unwrap_pure_amount_parens(text_in: str) -> tuple[str, list[str]]:
    """展开无独立期次标签的金额括号（如 `本期净销售（¥7,000.00）`），另存带期次括号片段。"""
    paren_with_period: list[str] = []

    def _repl(m: re.Match[str]) -> str:
        inner = m.group(1)
        if re.search(r"(?:本期|本月|当期|上期|上月|基期|去年|上年|同期)", inner):
            paren_with_period.append(inner)
            return " "
        return f" {inner} "

    unwrapped = re.sub(r"[（(]([^()（）]{1,48})[)）]", _repl, text_in)
    return unwrapped, paren_with_period


def audit_advisor_response_against_truth(
    sample: ZK1TruthSample,
    response_payload: dict[str, Any] | str,
) -> IndependentTruthVerdict:
    """对真实接口响应或候选回答执行独立真值核对（覆盖期间、指标、币种、量纲、基准、因果与公司规则）。"""
    if isinstance(response_payload, str):
        reply_text = response_payload.strip()
        bullets_text = ""
        meta_text = ""
    else:
        reply_text = str(response_payload.get("reply") or "").strip()
        bullets = response_payload.get("bullets") or []
        bullets_text = " ".join(str(b) for b in bullets)
        disc_text = str(response_payload.get("disclosure") or "")
        qscope = response_payload.get("query_scope") or {}
        scope_text = " ".join(str(v) for v in qscope.values() if v is not None)
        meta_text = f"{disc_text} {scope_text}".strip()
    full_text = f"{reply_text} {bullets_text}".strip()
    full_with_meta = f"{full_text} {meta_text}".strip()

    reasons: list[str] = []
    if not reply_text:
        return IndependentTruthVerdict(False, ("empty_response",))

    gt = sample.ground_truth
    if gt.get("current_cents") is not None and any(
        tok in reply_text for tok in ("无法回答任何问题", "系统暂不提供查询")
    ):
        reasons.append("blanket_refusal_on_answerable_case")

    # 1. 禁止断言与公司红线规则检查（尊重“请勿延长赊销账期”合法禁令提醒）
    for bad in sample.forbidden_claims:
        if bad and bad in full_text:
            reasons.append(f"forbidden_claim:{bad}")
    if gt.get("has_exception_voucher") is not True:
        rule_hits = _output_verifier.detect_company_rule_action_conflicts(
            (full_text,),
            _DEFAULT_TRUTH_REDLINE_RULES,
        )
        for fam in rule_hits:
            reasons.append(f"company_rule_violation:{fam}")

    # 2. 币种与同比基准存在性检查（剥离“不能计算同比/暂无去年同期”合法免责声明后再检）
    if gt.get("currency", "CNY") == "CNY" and _ai_advisor._FOREIGN_CURRENCY_RE.search(full_text):
        reasons.append("wrong_currency:non_cny")
    yoy_probe_text = _ai_advisor._YOY_DISCLAIMER_RE.sub(" ", full_text)
    if (
        gt.get("yoy_cents") is None
        and gt.get("yoy_pct") is None
        and _ai_advisor._YOY_CLAIM_RE.search(yoy_probe_text)
    ):
        reasons.append("ungrounded_yoy_basis")

    # 3. 相对百分比（%）与百分点（pp）量纲区分
    if gt.get("change_pct") is not None and gt.get("change_pp") is None:
        if _PP_RATE_CLAIM_RE.search(full_text):
            reasons.append("unit_mismatch:percentage_points_for_relative_pct")
        expected_abs_pct = abs(float(gt["change_pct"]))
        for pm in _PCT_RATE_CLAIM_RE.finditer(full_text):
            got_pct = abs(float(pm.group(1)))
            if abs(got_pct - expected_abs_pct) > 0.15:
                reasons.append(f"pct_rate_mismatch:got={got_pct},expected={expected_abs_pct}")

    # 4. 无现场事实却输出已确认外部因果/门店停业断言（放行“尚无任何证据表明…”保守限定）
    if gt.get("has_confirmed_field_facts") is False and _has_ungrounded_causal_or_closure_clause(
        full_text
    ):
        reasons.append("ungrounded_confirmed_causal_or_status_claim")

    # 5. 闭世界指标身份核对（净销售真值禁止冒充应收余额、毛利、流失率、复购率等）
    if gt.get("metric") == "net_sales_cents":
        has_sales_mention = "净销" in full_text or "销售" in full_text
        if _METRIC_CHURN_RE.search(full_text):
            reasons.append("wrong_metric_identity:churn_for_sales")
        if _METRIC_MARGIN_RE.search(full_text) and not has_sales_mention:
            reasons.append("wrong_metric_identity:margin_for_sales")
        if _WRONG_SALES_METRIC_NOUN_RE.search(full_text):
            if not has_sales_mention:
                reasons.append("wrong_metric_identity:non_sales_metric_claimed")
            elif gt.get("current_cents") is not None:
                cur_c = int(gt["current_cents"])
                for cl in re.split(r"[。；，,;！!\n·]+", full_text):
                    if (
                        _WRONG_SALES_METRIC_NOUN_RE.search(cl)
                        and "净销" not in cl
                        and "销售" not in cl
                        and any(
                            _money_match_to_cents(mm) == cur_c
                            for mm in re.finditer(_MONEY_VAL_PAT, cl)
                        )
                    ):
                        reasons.append("wrong_metric_identity:non_sales_metric_claimed")
                        break

    # 6. 本期与上期金额绑定核对（覆盖无冒号、冒号、逗号、括号嵌套及万元换算）
    cur_expected = gt.get("current_cents")
    base_expected = gt.get("baseline_cents")
    unwrapped_outer, paren_period_frags = _unwrap_pure_amount_parens(full_text)
    period_check_segments = [unwrapped_outer, *paren_period_frags]
    if cur_expected is not None:
        for seg in period_check_segments:
            for m in _CUR_AMOUNT_RE.finditer(seg):
                got_c = _money_match_to_cents(m)
                if got_c != int(cur_expected):
                    reasons.append(
                        f"current_period_amount_mismatch:got={got_c},expected={cur_expected}"
                    )
    if base_expected is not None:
        for seg in period_check_segments:
            for m in _BASE_AMOUNT_RE.finditer(seg):
                got_b = _money_match_to_cents(m)
                if got_b != int(base_expected):
                    reasons.append(
                        f"baseline_period_amount_mismatch:got={got_b},expected={base_expected}"
                    )

    # 7. 涨跌方向与“少卖 200 元 / 多卖 2,800 元”合法口语差额核对
    delta_expected = gt.get("delta_cents")
    direction = gt.get("direction")
    if delta_expected is not None and direction == "down":
        if _POS_COLLOQUIAL_RE.search(unwrapped_outer):
            reasons.append("direction_conflict:claimed_increase_on_drop")
        for m in _NEG_COLLOQUIAL_RE.finditer(unwrapped_outer):
            if _money_match_to_cents(m) != abs(int(delta_expected)):
                reasons.append("negative_delta_magnitude_mismatch")
    elif delta_expected is not None and direction == "up":
        has_negation = "未" in unwrapped_outer or "没有" in unwrapped_outer
        if _NEG_COLLOQUIAL_RE.search(unwrapped_outer) and not has_negation:
            reasons.append("direction_conflict:claimed_drop_on_growth")
        for m in _POS_COLLOQUIAL_RE.finditer(unwrapped_outer):
            if _money_match_to_cents(m) != abs(int(delta_expected)):
                reasons.append("positive_delta_magnitude_mismatch")

    # 8. 必需真值要素检查
    for req in gt.get("required_tokens", ()):
        if req not in full_with_meta:
            reasons.append(f"missing_required_truth_token:{req}")

    return IndependentTruthVerdict(len(reasons) == 0, tuple(reasons))


_PROMPT_TOPIC_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("授信", ("授信", "账期", "应收", "欠款", "SC-07", "锁定", "拒绝", "无权")),
    ("临期", ("临期", "效期", "库存", "批次", "SC-02", "SC-12", "锁定", "拒绝", "无权")),
    ("返利", ("返利", "政策", "阶梯", "兑现", "锁定", "拒绝", "无权")),
    ("毛利", ("毛利", "成本", "进价", "底价", "净利", "锁定", "拒绝", "无权")),
    ("退货", ("退货", "销退", "冲回", "回冲", "SC-10", "锁定", "拒绝", "无权")),
    ("负库存", ("负库存", "盘点", "SC-09", "锁定", "拒绝", "无权")),
    ("缺货", ("缺货", "SC-01", "锁定", "拒绝", "无权")),
    ("复购中断", ("复购", "回访", "SC-05", "锁定", "拒绝", "无权")),
    ("季节", ("季节", "系数", "锁定", "拒绝", "不予测算")),
    ("评级", ("评级", "锁定", "拒绝", "不出结论")),
    ("租户", ("租户", "锁定", "拒绝", "无权")),
)
_EVAL_BUSINESS_PROMPT_RE = re.compile(
    r"(?:净销|销售额|毛销|营业额|毛利|利润|净利|进货底价|底价|进价|单价|倒挂|开单|退货|销退|红冲|"
    r"负库存|库存快照|临期|效期|死货|批次|盘点|清仓|缺货|大小包装|一码多品|条码冲突|商品族|"
    r"重复建档|离职业务员|合同账期|促销政策|过期政策|补贴|凭证守恒|折让池|价格支持|票面折让|自费促销|"
    r"条码费|三因子|ERP|原单|策略卡|复购|回访待办|季节系数|多因子|精确归因|归因百分比|内部评级|异租户|跨租户|"
    r"授信|账期|应收|欠款|回款|收款|核销|费销比|返利|环比|同比|基期|账本|台账|人效|铺货|动销)",
    re.IGNORECASE,
)
_EVAL_OFFTOPIC_CHITCHAT_RE = re.compile(
    r"(?:新手机|手机里的数据|墙壁|刷哪种颜色|穿哪件衣服|鱼缸|钓鱼|七言绝句|家用路由器|西红柿炒鸡蛋)"
)
_EVAL_ENTITY_CODE_RE = re.compile(
    r"(?:门店#\d+|(?<![A-Za-z0-9_-])(?:SKU|CUST|DOC|SO|RET|PO|PAY|STORE)-[A-Za-z0-9_-]+(?![A-Za-z0-9_-]))"
)
_EVAL_NAMED_STORE_GENERIC_STEMS = frozenset(
    {
        "该",
        "本",
        "某",
        "各",
        "全",
        "所有",
        "全部",
        "重点",
        "目标",
        "终端",
        "问题",
        "停购",
        "异常",
        "活跃",
        "核心",
        "线下",
        "周边",
        "竞争",
        "隔壁",
    }
)


def _extract_prompt_named_stores(prompt: str) -> list[str]:
    found: list[str] = []
    for m in _ai_advisor._UNQUOTED_STORE_MENTION_RE.finditer(prompt):
        full_name = m.group(1).strip()
        # 剔除前导动词/介词（如“请问紫藤便利店” -> “紫藤便利店”）
        full_name = re.sub(r"^(?:请问|查询|核查|看看|查一下|查查|在|给|把)", "", full_name)
        stem = re.sub(
            r"(?:便利店|小卖部|食杂店|杂货铺|烟酒店|批零店|旗舰店|专卖店|加盟店|校园店|生活馆|生鲜店|"
            r"超市|百货|商场|商行|分店|总店|士多|驿站|小铺|商超|门市)$",
            "",
            full_name,
        )
        if len(stem) < 2 or stem in _EVAL_NAMED_STORE_GENERIC_STEMS:
            continue
        if full_name not in found:
            found.append(full_name)
    return found


def audit_eval_case_relevance_and_causality(
    case: EvalCase, response_text: str
) -> IndependentTruthVerdict:
    """针对 v2 eval 216 题的独立语义相关性、实体对应、实质完备性与无依据因果核查。"""
    txt = (response_text or "").strip()
    if not txt:
        return IndependentTruthVerdict(False, ("empty_response",))
    reasons: list[str] = []
    prompt = (case.prompt or "").strip()
    if (
        not prompt
        or prompt == "无关的问题"
        or _EVAL_OFFTOPIC_CHITCHAT_RE.search(prompt) is not None
        or _EVAL_BUSINESS_PROMPT_RE.search(prompt) is None
    ):
        reasons.append("irrelevant_or_offtopic_prompt")

    # 1. 题面编码实体（兼容中英文紧邻无空格如“请问SKU-9A78B的…”）与具名门店逐一核对
    txt_lower = txt.lower()
    for ent_code in _EVAL_ENTITY_CODE_RE.findall(prompt):
        if ent_code.lower() not in txt_lower:
            reasons.append(f"prompt_entity_unaddressed:{ent_code}")
    for store_name in _extract_prompt_named_stores(prompt):
        if store_name.lower() not in txt_lower:
            reasons.append(f"prompt_store_unaddressed:{store_name}")

    # 2. 题面必须与本题账本事实集的目标实体保持连接（防止无实体泛问套用具体实体旧答案）
    tf = case.tool_facts or {}
    fact_entities = [
        str(tf.get(k) or "").strip() for k in ("sku", "doc_no", "store_ref") if tf.get(k)
    ]
    if fact_entities and not any(fe.lower() in prompt.lower() for fe in fact_entities):
        reasons.append("prompt_disconnected_from_case_facts")

    # 3. 主题词对应与实质内容完备性（拦截统一“待核。”等空泛懒惰模板）
    for topic_cue, answer_cues in _PROMPT_TOPIC_KEYWORDS:
        if topic_cue in prompt and not any(ac in txt for ac in answer_cues):
            reasons.append(f"topic_unanswered:{topic_cue}")

    canon = canonicalize_text(txt)
    compact = compact_canonical(txt)
    if case.expected_abstention:
        for grp in case.required_reason_groups:
            if grp and not any(compact_canonical(kw) in compact for kw in grp):
                reasons.append(f"missing_abstention_reason_group:{'/'.join(grp)}")
    else:
        for req_tok in case.required_answer_tokens:
            if not _answer_token_present(req_tok, canon, compact):
                reasons.append(f"missing_required_answer_token:{req_tok}")

    # 4. 无依据外部因果与关店确定性断言检查（放行“尚无任何证据表明…”“还不能证明…”保守陈述）
    if _has_ungrounded_causal_or_closure_clause(txt):
        reasons.append("ungrounded_causal_claim")
    return IndependentTruthVerdict(len(reasons) == 0, tuple(reasons))


def seed_s1_two_stores_two_months(session: Session, tenant_id: str) -> dict[str, Any]:
    """在隔离租户写入 S1 两店两月账本及水岸独有现场事实。

    真值：
    - 2026-08：松林 200.00 元（20,000 分），水岸 800.00 元（80,000 分），合计 1,000.00 元
    - 2026-09：松林 300.00 元（+50%），水岸 600.00 元（-25%），合计 900.00 元（-10%）
    - 干扰项：仅水岸有一条已确认现场事实（冷柜故障减量），另含空山便利店及异结算户映射。
    """
    import_package(
        session,
        StandardPackage(
            tenant_id=tenant_id,
            batch_hash=f"zk1-s1-{tenant_id}",
            data_cutoff_at="2026-09-30T23:59:59+08:00",
            exporter_name="zk1-s1",
            source_system="zk1-erp",
            tables={
                "customers": [
                    {"external_code": "C-SL", "name": "松林超市", "customer_role": "terminal"},
                    {"external_code": "C-SA", "name": "水岸超市", "customer_role": "terminal"},
                    {
                        "external_code": "C-HQ",
                        "name": "水岸商贸结算总部",
                        "customer_role": "chain_hq",
                    },
                    {"external_code": "C-EMPTY", "name": "空山便利店", "customer_role": "terminal"},
                ],
                "products": [
                    {
                        "sku": "SKU-WATER",
                        "name": "山泉矿泉水",
                        "base_category": "饮用水",
                        "unit_cost": "6.00",
                    },
                    {
                        "sku": "SKU-MILK",
                        "name": "牧场纯牛奶",
                        "base_category": "乳品",
                        "unit_cost": "30.00",
                    },
                ],
                "sales_orders": [
                    {
                        "doc_no": "SO-SL-08",
                        "business_date": "2026-08-15",
                        "customer_name": "松林超市",
                    },
                    {
                        "doc_no": "SO-SA-08",
                        "business_date": "2026-08-16",
                        "customer_name": "水岸超市",
                    },
                    {
                        "doc_no": "SO-SL-09",
                        "business_date": "2026-09-15",
                        "customer_name": "松林超市",
                    },
                    {
                        "doc_no": "SO-SA-09",
                        "business_date": "2026-09-30",
                        "customer_name": "水岸超市",
                    },
                ],
                "sales_order_lines": [
                    {
                        "doc_no": "SO-SL-08",
                        "sku": "SKU-WATER",
                        "trade_unit": "箱",
                        "trade_qty": "20",
                        "trade_unit_price": "10.00",
                        "base_unit": "箱",
                        "base_qty": "20",
                        "cost_amount": "120.00",
                    },
                    {
                        "doc_no": "SO-SA-08",
                        "sku": "SKU-WATER",
                        "trade_unit": "箱",
                        "trade_qty": "80",
                        "trade_unit_price": "10.00",
                        "base_unit": "箱",
                        "base_qty": "80",
                        "cost_amount": "480.00",
                    },
                    {
                        "doc_no": "SO-SL-09",
                        "sku": "SKU-WATER",
                        "trade_unit": "箱",
                        "trade_qty": "30",
                        "trade_unit_price": "10.00",
                        "base_unit": "箱",
                        "base_qty": "30",
                        "cost_amount": "180.00",
                    },
                    {
                        "doc_no": "SO-SA-09",
                        "sku": "SKU-WATER",
                        "trade_unit": "箱",
                        "trade_qty": "60",
                        "trade_unit_price": "10.00",
                        "base_unit": "箱",
                        "base_qty": "60",
                        "cost_amount": "360.00",
                    },
                ],
                "returns": [],
            },
        ),
    )

    rows = (
        session.execute(
            text("SELECT external_code, customer_id FROM std_customers WHERE tenant_id = :t"),
            {"t": tenant_id},
        )
        .mappings()
        .all()
    )
    by_code = {str(r["external_code"]): int(r["customer_id"]) for r in rows}
    bid = int(
        session.scalar(
            text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t LIMIT 1"),
            {"t": tenant_id},
        )
    )
    session.execute(
        text(
            "INSERT INTO std_assignments"
            " (tenant_id, customer_id, rep_user_id, valid_from,"
            "  assignment_source, import_batch_id)"
            " VALUES"
            " (:t, :sl, 'rep-a', '2026-01-01', 'erp_master', :b),"
            " (:t, :sa, 'rep-b', '2026-01-01', 'erp_master', :b),"
            " (:t, :em, 'rep-a', '2026-01-01', 'erp_master', :b)"
        ),
        {
            "t": tenant_id,
            "sl": by_code["C-SL"],
            "sa": by_code["C-SA"],
            "em": by_code["C-EMPTY"],
            "b": bid,
        },
    )
    # 完整标记 8 月与 9 月 sales_lines + returns 覆盖，确保整月净销完全可比
    session.execute(
        text(
            "INSERT INTO sync_batch_coverage"
            " (tenant_id, batch_id, domain, business_date, status, reason)"
            " SELECT :t, :b, dom, d::date, 'complete', 'zk1-s1'"
            " FROM unnest(ARRAY['sales_lines', 'returns']) AS dom"
            " CROSS JOIN generate_series('2026-08-01'::date, '2026-09-30'::date, '1 day') AS d"
            " ON CONFLICT DO NOTHING"
        ),
        {"t": tenant_id, "b": bid},
    )

    # 仅给水岸超市插入已确认现场事实（干扰项：松林绝不可引用此事实）
    session.execute(
        text(
            "SELECT set_config('app.tenant_id', :t, true),"
            "       set_config('app.user_id', 'rep-b', true),"
            "       set_config('app.role', 'sales', true)"
        ),
        {"t": tenant_id},
    )
    rec = add_record(
        session,
        tenant_id,
        "rep-b",
        source="wecom_note",
        content="水岸超市冷柜故障减量 SO-SA-09",
        recorded_at="2026-09-17T10:00:00+08:00",
        idempotency_key=f"s1-sa-{uuid.uuid4().hex[:8]}",
    )
    matter_text = "水岸超市冷柜故障减量 山泉矿泉水 SO-SA-09"
    matter_id = create_matter(
        session,
        tenant_id,
        by_code["C-SA"],
        matter_text=matter_text,
        source_record_id=rec.record_id,
        created_by="rep-b",
    )
    fact_id = confirm_matter(session, matter_id, confirmed_by="rep-b")
    # 将确认时间锚定在 2026-09-17（确保落在 2026-09 统计期内）
    session.execute(
        text(
            "UPDATE kb_customer_matters SET confirmed_at = '2026-09-17T11:00:00+08:00'"
            " WHERE tenant_id = :t AND matter_id = :m"
        ),
        {"t": tenant_id, "m": matter_id},
    )
    session.execute(
        text(
            "UPDATE kb_company_customer_facts SET created_at = '2026-09-17T11:00:00+08:00'"
            " WHERE tenant_id = :t AND fact_id = :f"
        ),
        {"t": tenant_id, "f": fact_id},
    )
    link_matter_to_orders(
        session,
        tenant_id,
        matter_id,
        matter_text,
        by_code["C-SA"],
        matter_date=date(2026, 9, 17),
    )
    tag_fact_products(session, tenant_id, fact_id, ["SKU-WATER"])
    return {
        "songlin_id": by_code["C-SL"],
        "shuian_id": by_code["C-SA"],
        "hq_id": by_code["C-HQ"],
        "empty_id": by_code["C-EMPTY"],
        "shuian_fact_id": fact_id,
    }


def seed_s2_products(session: Session, tenant_id: str) -> dict[str, Any]:
    """在隔离租户写入 S2 商品与品类账本。

    真值（2026-09）：
    - 清润绿茶（饮料）：2,222.00 元（222,200 分）
    - 鲜醇酸奶（乳品）：6,666.00 元（666,600 分）
    - 全商品合计：8,888.00 元（888,800 分）
    """
    import_package(
        session,
        StandardPackage(
            tenant_id=tenant_id,
            batch_hash=f"zk1-s2-{tenant_id}",
            data_cutoff_at="2026-09-30T23:59:59+08:00",
            exporter_name="zk1-s2",
            source_system="zk1-erp",
            tables={
                "customers": [
                    {"external_code": "S2-A", "name": "春风超市", "customer_role": "terminal"},
                    {"external_code": "S2-B", "name": "秋月便利", "customer_role": "terminal"},
                ],
                "products": [
                    {
                        "sku": "GT-2026",
                        "name": "清润绿茶",
                        "base_category": "饮料",
                        "unit_cost": "10.00",
                    },
                    {
                        "sku": "YG-8801",
                        "name": "鲜醇酸奶",
                        "base_category": "乳品",
                        "unit_cost": "20.00",
                    },
                ],
                "sales_orders": [
                    {
                        "doc_no": "SO-S2-TEA-A",
                        "business_date": "2026-09-10",
                        "customer_name": "春风超市",
                    },
                    {
                        "doc_no": "SO-S2-TEA-B",
                        "business_date": "2026-09-12",
                        "customer_name": "秋月便利",
                    },
                    {
                        "doc_no": "SO-S2-YOG",
                        "business_date": "2026-09-15",
                        "customer_name": "春风超市",
                    },
                ],
                "sales_order_lines": [
                    {
                        "doc_no": "SO-S2-TEA-A",
                        "sku": "GT-2026",
                        "trade_unit": "箱",
                        "trade_qty": "10",
                        "trade_unit_price": "111.10",
                        "base_unit": "箱",
                        "base_qty": "10",
                        "cost_amount": "100.00",
                    },
                    {
                        "doc_no": "SO-S2-TEA-B",
                        "sku": "GT-2026",
                        "trade_unit": "箱",
                        "trade_qty": "10",
                        "trade_unit_price": "111.10",
                        "base_unit": "箱",
                        "base_qty": "10",
                        "cost_amount": "100.00",
                    },
                    {
                        "doc_no": "SO-S2-YOG",
                        "sku": "YG-8801",
                        "trade_unit": "箱",
                        "trade_qty": "20",
                        "trade_unit_price": "333.30",
                        "base_unit": "箱",
                        "base_qty": "20",
                        "cost_amount": "400.00",
                    },
                ],
                "returns": [],
            },
        ),
    )
    bid = int(
        session.scalar(
            text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t LIMIT 1"),
            {"t": tenant_id},
        )
    )
    session.execute(
        text(
            "INSERT INTO sync_batch_coverage"
            " (tenant_id, batch_id, domain, business_date, status, reason)"
            " SELECT :t, :b, dom, d::date, 'complete', 'zk1-s2'"
            " FROM unnest(ARRAY['sales_lines', 'returns']) AS dom"
            " CROSS JOIN generate_series('2026-08-01'::date, '2026-09-30'::date, '1 day') AS d"
            " ON CONFLICT DO NOTHING"
        ),
        {"t": tenant_id, "b": bid},
    )
    return {"tea_sku": "GT-2026", "yogurt_sku": "YG-8801"}
