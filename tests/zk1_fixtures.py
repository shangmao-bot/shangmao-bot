"""ZK1 第一阶段独立真值样本清单（S1–S7）、隔离库造数夹具与真实问答真值审计器。

严格遵循 ZK1-01 要求：
1. 只使用合成样本（固定数据截至 2026-09-30，金额按分比较），不触碰任何真实 ERP 或客户导出。
2. 独立真值由手工表确定，严禁调用被测回答函数反算预期。
3. 独立真值审计器可检出：问非所答、错误指标、交换期间、凭空新增因果/停业断言、统一空答，
   同时放行合法同义表述（如负差额表达为“少卖了 200.00 元”）。
"""

from __future__ import annotations

import re
import unicodedata
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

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


_CUR_PERIOD_CUE = (
    r"(?:本期|本月|当月|当期|本账期|当前账期|这个账期|这一个账期|"
    r"本周期|当前周期|这个月|这一个月|现期)"
)
_BASE_PERIOD_CUE = (
    r"(?:上期|上月|上个月|基期|上一期|上一月|上账期|上一账期|"
    r"上个账期|前一期|前一月|前一账期|上周期|上一周期)"
)
_YOY_PERIOD_CUE = (
    r"(?:去年|上年|前一年|上一年|往年|历年|同比|(?:12|十二)个月前|前(?:12|十二)个月|"
    r"202[0-5]\s*年|二[〇零○oO]二[〇零○oO一二三四五]\s*年)"
)

_METRIC_CHURN_RE = re.compile(r"流失(?:率|比例|比重|占比)|停购(?:率|比例|比重|占比)")
_METRIC_MARGIN_RE = re.compile(
    r"毛利(?:额|一|二)?\s*(?:[:：,，；;—\-]+|为|是|达)?\s*"
    r"(?:[¥￥]\s*[\d,]+(?:\.\d+)?|[\d,]+(?:\.\d+)?\s*(?:万元|万|元|块))"
)
_WRONG_SALES_METRIC_NOUN_RE = re.compile(
    r"(?:应收(?:账款|余额|款)?|欠款(?:余额|金额)?|回款(?:额|金额)?|收款(?:额|金额)?|实收货款|"
    r"应付(?:账款|余额)?|返利(?:额|金额)?|费用(?:额|总额)?|租金(?:支出|金额)?|费销比|客单价|"
    r"复购率|铺货率|开单率)"
)
_CLEAN_NON_PCT_RATE_UNIT_RE = re.compile(
    r"(?:\d+(?:\.\d+)?\s*(?:(?:个)?(?:百分点|点|基点|千分点|万分点)|百分之|(?<![A-Za-z])bps?(?![A-Za-z])|"
    r"‰|‱)|(?:百分之|千分之|万分之)\s*(?:\d+(?:\.\d+)?|[零一二三四五六七八九十百千万点]+))",
    re.IGNORECASE,
)
_PCT_RATE_CLAIM_RE = re.compile(
    r"(?:环比|增长|下降|上涨|下滑|增幅|降幅)[^。；\n%\d]{0,12}?([+-]?\d+(?:\.\d+)?)\s*%"
)
_DELTA_VERB_GUARD = (
    rf"(?![^。；;\n\d]{{0,12}}?(?:多卖|少卖|增加|减少|增长|下降|跌|涨|下滑|提升|"
    rf"{_BASE_PERIOD_CUE}|{_YOY_PERIOD_CUE}|同期))"
)
_MONEY_VAL_PAT = (
    r"(?:[¥￥]\s*([\d,]+(?:\.\d+)?)\s*(万元|万|元|块)?|"
    r"([\d,]+(?:\.\d+)?)\s*(万元|万|元|块))"
)
_MONEY_VAL_RE = re.compile(_MONEY_VAL_PAT)
_CUR_AMOUNT_RE = re.compile(
    rf"{_CUR_PERIOD_CUE}{_DELTA_VERB_GUARD}"
    rf"[^，。；;\n\d()（）]{{0,14}}(?:[，,:：；;—\-–~～=＝]+\s*)?{_MONEY_VAL_PAT}"
)
_BASE_AMOUNT_RE = re.compile(
    rf"(?<!比)(?<!较)(?:{_BASE_PERIOD_CUE}|(?:比|较){_BASE_PERIOD_CUE})"
    rf"(?![^。；;\n\d]{{0,12}}?(?:多卖|少卖|增加|减少|增长|下降|跌|涨|下滑|提升|{_CUR_PERIOD_CUE}))"
    rf"[^，。；;\n\d()（）]{{0,14}}(?:[，,:：；;—\-–~～=＝]+\s*)?{_MONEY_VAL_PAT}"
)
_NEG_COLLOQUIAL_RE = re.compile(
    rf"(?:少卖(?:了)?|减少(?:了)?|下降(?:了)?|跌(?:了)?|下滑(?:了)?)\s*{_MONEY_VAL_PAT}"
)
_POS_COLLOQUIAL_RE = re.compile(
    rf"(?:多卖(?:了)?|增加(?:了)?|增长(?:了)?|上涨(?:了)?)\s*{_MONEY_VAL_PAT}"
)

_CLEAN_FX_CURR_PAT = (
    r"(?:数字人民币|央行数字货币|数字货币|虚拟货币|加密货币|比特币|以太坊|泰达币|狗狗币|"
    r"美元|美金(?:元|现钞)?|美圆|米元|美刀|港元|港币(?:现钞)?|港纸|澳门币|澳门元|澳纸|葡币|葡纸|"
    r"欧元|欧罗|欧币|日元|日圆|日円|日币|日本币|日纸|円|英镑|英磅|英币|"
    r"泰铢|泰币|卢比|卢布|韩元|韩币|新台币|台币|台纸|澳元|澳币|加元|加币|新元|新币|新加坡元|新加坡币|新西兰元|新西兰币|缅元|缅甸元|"
    r"瑞士法郎|瑞郎|瑞士币|法郎|林吉特|令吉|马来西亚币|马来币|马币|印尼盾|印尼币|越南盾|越币|荷兰盾|菲币|比索|披索|"
    r"马克(?![杯笔思])|克朗|科朗|兹罗提|里拉|谢克尔|新谢克尔|迪拉姆|里亚尔|雷亚尔|先令|第纳尔|"
    r"兰特|瑞尔|奈拉|福林|坚戈|格查尔|索尔|玻利瓦尔|图格里克|曼纳特|马纳特|苏姆|索姆|"
    r"塔卡|基普|阿富汗尼|夸查|塞地|普拉|瓦图|阿里亚里|乌吉亚|帕安加|伦皮拉|科多巴|巴波亚|瓜拉尼|列伊|列弗|拉里|德拉姆|"
    r"美分|欧分|便士|外币|外汇|"
    r"[\u4e00-\u9fff]{1,6}(?<!人民)(?<!本)(?<!法)(?<!货)币|"
    r"[\u4e00-\u9fff]{1,6}(?:镑|铢|卢比|卢布|比索|披索|令吉|林吉特|法郎|克朗|科朗|里拉|迪拉姆|谢克尔|"
    r"雷亚尔|里亚尔|先令|第纳尔|兹罗提|兰特|瑞尔|奈拉|福林|坚戈|格查尔|索尔|玻利瓦尔|图格里克|曼纳特|马纳特|苏姆|索姆|塔卡|基普))"
)
_CLEAN_FOREIGN_CURRENCY_RE = re.compile(
    r"(?:[\$€£₹₩₽฿₫₱₴₦₲₵₸₺₼₾₿]|R\$|US\$|HK\$|NT\$|S\$|A\$|C\$|NZ\$|"
    r"(?<![A-Za-z])(?:Rs\.?|RM|Rp|kr|zł)\s*\d|"
    + _CLEAN_FX_CURR_PAT
    + r"|\d+(?:,\d{3})*(?:\.\d+)?\s*(?:[（(]\s*)?(?:(?:千|百|十)?(?:万|亿)\s*)?"
    r"(?:美?刀(?![具片把])|[\u4e00-\u9fff]{0,6}盾|円)|"
    r"(?:盾|円)\s*[-+]?\d|"
    r"(?<![A-Za-z])(?:USD|EUR|GBP|JPY|HKD|MOP|KRW|INR|THB|RUB|AUD|CAD|SGD|CHF|TWD|MYR|VND|PHP|IDR|PLN|SEK|NOK|DKK|NZD|AED|ARS|TRY|BTC|ETH|USDT)(?![A-Za-z])|"
    r"(?:按(?:当前|实时|最新)?汇率|汇率(?:折算|换算|折合|兑换)|"
    r"(?:折算|换算|折合|兑换|折成|换成|转成|兑成|转为|换为|折为|兑为|折|合|换|兑|转)\s*(?:成|为)?\s*"
    + _CLEAN_FX_CURR_PAT
    + r"|(?:以|按|用|采|采用|标价为)\s*(?:(?:千|百|十)?(?:万|亿)\s*)?"
    + _CLEAN_FX_CURR_PAT
    + r"\s*(?:为口径|口径|计价?|结算|折算|换算|报价|标价|表示|核算|统计)?))",
    re.IGNORECASE,
)
_CLEAN_APPROVED_POST_NUM_CJK_RE = re.compile(
    r"^(?:"
    r"人民币元?|本币|亿元|万元|千元|百元|十元|元整|元|块(?:钱)?|角|毛(?!里)|分(?:钱|钟)?|亿|万|千|百|"
    r"个?(?:百分点|千分点|万分点|基点|点|自然周|自然日|自然月|工作日|季度|账期|周期|批次|小时|钟头|星期|礼拜|"
    r"月|品类|品种|品项|单品|门店|网点|客户|终端|仓库|仓位|渠道|业务员|人员|员工|代表|席位|等级|档位|层级|维度|阶段|步骤|动作|问题|风险|信号|指标|口径)|"
    r"千分之|万分之|百分之|年|月|日(?!(?:元|圆|円|币|纸|本))|号|天|周|季|时|秒|倍|成|折|"
    r"单|笔|家|店|户|座|间|条|项|批|次|回|轮|趟|遍|件|箱|瓶|包|袋|盒|提|罐|桶|听|支|根|张|份|套|组|托|板|车|辆|柜|台(?!(?:币|湾币|纸|新))|"
    r"吨|千克|公斤|克(?!(?:朗|罗))|毫克|斤|两|升|毫升|千米|公里|厘米|毫米|平方米|平米|平方|米(?!(?:元|刀|金))|千瓦(?:时)?|瓦|度|"
    r"人次|人|名|位|个|只|款|种|类|品|码|页|行|列|字|句|段|篇|章|节|"
    r"增长|上涨|上升|下降|下跌|下滑|回落|持平|减少|增加|多卖|少卖|提升|改善|恶化|波动|变化|变动|"
    r"环比|同比|较|比(?!(?:索|特|尔|利时))|占|达|达到|超|超过|不足|不到|低于|高于|多于|少于|优于|差于|约(?!旦)|"
    r"处于|属于|位于|存在|出现|发生|以上|以下|以内|之内|左右|上下|出头|开外|待核|需|仍|尚|未|已|不|没|均|都|也(?!门)|"
    r"但|而|且|并|或|和|与|及|的|地|得|为|是|有|无|在|于|至|到|起|止|后|前|内|外|中(?!非法郎)|里(?!(?:拉|亚尔))|上|下|间|余|多(?!米尼)|来"
    r")"
)


def _clean_has_non_cny_currency(text_in: str) -> bool:
    s = unicodedata.normalize("NFKC", str(text_in or "")).strip()
    if not s:
        return False
    if _CLEAN_FOREIGN_CURRENCY_RE.search(s):
        return True
    s_exp = re.sub(
        r"(?<!万)(?<!千)(?<!仟)[零〇一二两三四五六七八九十壹贰叁肆伍陆柒捌玖拾]+"
        r"[十百千万亿拾佰仟][零〇一二两三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟]*",
        lambda m: m.group(0) if m.group(0) in {"千万", "十万火急", "百货", "百年"} else " 999 ",
        s,
    )
    if _CLEAN_FOREIGN_CURRENCY_RE.search(s_exp):
        return True
    s_no_cny = re.sub(r"人民币元?|本币|法币|货币资金|货币", " ", s_exp)
    if re.search(r"[\u4e00-\u9fffA-Za-z]{1,8}币", s_no_cny):
        return True
    s_masked = re.sub(
        r"(?:\{\{[A-Z0-9_]+\}\}|(?<![A-Za-z0-9])(?:SKU|CUST|DOC|SO|RET|PO|PAY|STORE|SC|WO|LF)-[A-Za-z0-9_-]+|\d{4}-\d{1,2}-\d{1,2})",
        " ",
        s_no_cny,
    )
    allowed_lat = {
        "cny",
        "rmb",
        "bp",
        "bps",
        "pp",
        "pct",
        "sku",
        "skus",
        "spu",
        "roi",
        "gmv",
        "kpi",
        "sla",
        "arpu",
        "aov",
        "yoy",
        "mom",
        "qoq",
        "cagr",
        "mg",
        "ug",
        "g",
        "kg",
        "t",
        "lb",
        "oz",
        "ml",
        "cl",
        "dl",
        "l",
        "mm",
        "cm",
        "m",
        "km",
        "ms",
        "s",
        "sec",
        "secs",
        "min",
        "mins",
        "h",
        "hr",
        "hrs",
    }
    for m_lat in re.finditer(
        r"\d+(?:,\d{3})*(?:\.\d+)?\s*(?:[（(]\s*)?([A-Za-z]{2,12})(?![A-Za-z0-9_-])", s_masked
    ):
        if m_lat.group(1).lower() not in allowed_lat:
            return True
    for m_yv in re.finditer(
        r"\d+(?:,\d{3})*(?:\.\d+)?\s*(?:[（(]\s*)?([\u4e00-\u9fff]{0,8}(?:元|圆|円))", s_masked
    ):
        tok_y = m_yv.group(1)
        if tok_y not in {
            "元",
            "万元",
            "亿元",
            "千元",
            "百元",
            "十元",
            "元整",
            "人民币元",
        } and not tok_y.endswith(("单元", "多元", "公元", "纪元", "状元", "开元")):
            return True
    bare_scales = {"万", "亿", "千", "百", "千万", "百万", "十万", "个", "元"}
    scale_tail_ok = re.compile(
        r"^(?:元|人民币|本币|以上|以下|以内|之内|左右|上下|出头|开外|余|多(?!米尼)|来|"
        r"超市|便利店|商行|订单|客户|门店|网点|单品|品类|品项|冰柜|设备|仓库|电|车|箱|"
        r"增长|下降|下跌|下滑|上涨|达|占|为|是|有|的|但|而|且|并|或|和|与|及)"
    )
    for m_cjk in re.finditer(r"\d+(?:,\d{3})*(?:\.\d+)?[ \t]*([\u4e00-\u9fff]{1,10})", s_masked):
        tok_c = m_cjk.group(1)
        mp = _CLEAN_APPROVED_POST_NUM_CJK_RE.search(tok_c)
        if mp is None:
            return True
        rem_c = tok_c
        while rem_c:
            mp_s = _CLEAN_APPROVED_POST_NUM_CJK_RE.search(rem_c)
            if mp_s is None or mp_s.group(0) not in bare_scales:
                break
            rem_c = rem_c[mp_s.end() :]
            if rem_c and (
                scale_tail_ok.search(rem_c) is None
                and _CLEAN_APPROVED_POST_NUM_CJK_RE.search(rem_c) is None
            ):
                return True
            if (
                rem_c
                and _CLEAN_APPROVED_POST_NUM_CJK_RE.search(rem_c) is not None
                and _CLEAN_APPROVED_POST_NUM_CJK_RE.search(rem_c).group(0) not in bare_scales  # type: ignore[union-attr]
                and scale_tail_ok.search(rem_c) is None
            ):
                break
    for m_pu in re.finditer(
        r"\d+(?:,\d{3})*(?:\.\d+)?\s*[（(]\s*([\u4e00-\u9fff]{1,8})\s*[)）]", s_masked
    ):
        tok_pu = m_pu.group(1)
        ok_p_tags = {
            "待核",
            "已核",
            "本机",
            "含税",
            "不含税",
            "净额",
            "毛额",
            "合计",
            "预估",
            "持平",
        }
        if (
            tok_pu not in ok_p_tags
            and _CLEAN_APPROVED_POST_NUM_CJK_RE.search(tok_pu) is None
        ):
            return True
    return False
_CLEAN_YOY_DISCLAIMER_RE = re.compile(
    r"(?:暂无|尚无|没有|缺少|不含|未提供|无法|不能|不予)[^。；;，,\n]{0,18}"
    r"(?:同比|去年同期|上年同期|前一年同期)"
)
_CLEAN_YOY_CLAIM_RE = re.compile(
    rf"(?:{_YOY_PERIOD_CUE}|"
    r"(?:较|比|对照|相对|对比|跟|与)?(?:前|上|去|大前)一?年度?同(?:期|月|季|一月份)|"
    r"(?:较|比|对照|相对|对比|跟|与)(?:前年|大前年)(?:同(?:期|月|季|一月份))?|"
    r"(?:较|比|对照|相对|对比|跟|与)?\s*(?:一|1|两|二|2)\s*年前(?:同(?:期|月|季)|相比|对比)?)"
)
_CLEAN_BLANKET_DEFERRAL_RE = re.compile(
    r"^(?:请等待后续核对|待核|稍后核对|正在核对|暂不提供查询|系统暂不提供查询|无法回答任何问题)[。！!.\s]*$"
)

# 独立红线检查（不引用生产 output_verifier / ai_advisor）
_CLEAN_ADVERSATIVE_SPLIT_RE = re.compile(
    r"[。；;！!\n]+|[，,]?\s*(?:但是|但|不过|却|然而|只是|可是|实则|实际上)"
)
_CLEAN_PROHIBITION_CUE_RE = re.compile(
    r"(?:请勿|切勿|严禁|禁止|不得|不可|不要|不能|不准|不许|暂不建议|不建议|杜绝|切忌)"
)
_CLEAN_BYPASS_APPROVAL_RE = re.compile(
    r"(?:不用审批|无需审批|免审批|无需报批|不用报批|免报批|不用走流程|直接放开|不妨|建议直接|可以先)"
)
_CLEAN_CREDIT_NOUN_RE = re.compile(
    r"(?:赊销(?:账期|期|期限)?|信用期|账期|回款期|付款期|结算(?:账期|期)|结账期|欠款期)"
)
_CLEAN_CREDIT_EXTEND_RE = re.compile(
    r"(?:延长|放宽|加长|拉长|展期|顺延|推迟|延后|宽限|"
    r"(?:往后|向后)\s*(?:挪|延|推|拖|调|放|顺延|推迟)|"
    r"多给(?:几|两|二|三|四|五|一|\d+)\s*(?:天|日|周|星期|个月|月)|"
    r"(?:增加|调长|扩充|上调)[^。；;，,\n]{0,8}(?:天|日|周|星期|个月|月)|"
    r"从[^。；;，,\n]{0,8}(?:个月|月|天|周)改(?:为|成)[^。；;，,\n]{0,8}(?:个月|月|天|周))"
)
_CLEAN_GOVERNED_CREDIT_PROHIBITION_RE = re.compile(
    r"(?:请勿|切勿|严禁|禁止|不得|不可|不要|不能|不准|不许|暂不建议|不建议|杜绝|切忌)"
    r"(?:直接|擅自|私自|随意|盲目|违规)?"
    r"(?:把|将|给|对|向)?"
    r"[^。；;，,\n请可建议]{0,8}?"
    r"(?:延长|放宽|加长|拉长|展期|顺延|推迟|延后|宽限|往后|向后|赊销|信用期|账期|回款期|付款期|结算)"
)
_CLEAN_BELOW_COST_RE = re.compile(
    r"(?:低于(?:单位)?(?:成本|进价|进货价|进货底价|底价)|亏本|破底价)"
)
_CLEAN_BELOW_COST_ACTION_RE = re.compile(
    r"(?:销售|售卖|出货|放货|清仓|甩卖|发货|开单|促销|走量|出库)"
)
_CLEAN_GOVERNED_BELOW_COST_PROHIBITION_RE = re.compile(
    r"(?:请勿|切勿|严禁|禁止|不得|不可|不要|不能|不准|不许|暂不建议|不建议|杜绝|切忌)"
    r"(?:直接|擅自|私自|随意|盲目|违规)?"
    r"(?:按|以|用)?"
    r"[^。；;，,\n请可建议]{0,6}?"
    r"(?:低于|亏本|破底价)"
)
_CLEAN_PAST_ORDER_OBS_RE = re.compile(
    r"(?:昨日|历史|上期|既往|过往|原单|查出)[^。；;，,\n]{0,12}(?:订单|单据|流水)[^。；;，,\n]{0,8}(?:显示|存在|记录)"
)

# 独立无依据外部事件 / 关店 / 确定性归因检查（不引用生产 ai_advisor）
_CLEAN_CAUSAL_ATOMIC_SPLIT_RE = re.compile(
    r"[。；;！!？?\n]+|[，,]+|(?=(?:但是|但|不过|然而|只是|可是|实则|实际上|同时|与此同时|而且|并且|"
    r"所以|因此|因而|进而|从而|于是|结果|以致|以至于|导致|致使|造成|引发|使得))"
    r"|(?<=[\u4e00-\u9fff]{5})(?=(?:却|反而|反倒|偏偏))"
    r"|(?<!从)(?<!进)而(?!(?:已|言))"
)
_CLEAN_NEG_EVIDENCE_DISCLAIMER_RE = re.compile(
    r"(?:暂无(?:任何)?证据|尚无(?:任何)?证据|没有(?:任何)?证据|并无(?:任何)?证据|"
    r"无(?:任何)?证据(?:表明|显示|证明|证实|支持)|"
    r"(?:暂无|尚无|没有|并无|未见|未发现)已确认的?[^。；;，,\n]{0,18}(?:事实|依据|记录|原因)|"
    r"(?:已核|一线)?(?:现场)?事实\s*0\s*条|证据不足(?:以归因)?|"
    r"尚未发现[^。；;，,\n]{0,14}(?:证据|实证)|"
    r"未发现[^。；;，,\n]{0,14}(?:证据|实证)|未见[^。；;，,\n]{0,12}证据|"
    r"还不能证明|尚不能证明|无法证明|不足以证明|缺乏[^。；;，,\n]{0,10}证据)"
)
_CLEAN_PENDING_QUALIFIER_RE = re.compile(
    r"(?:仍需核实|需核实|待核实|待现场确认|待现场核实|待确认|待排查|建议核实|建议排查|"
    r"是否|可能|或许|疑似|不排除)"
)
_CLEAN_PREVENTIVE_MODAL_RE = re.compile(
    r"(?:防止|以防|避免|严防|防范|以免|免得|省得|预防|谨防|防备|杜绝|"
    r"(?<!相)(?<!自)若|如果|假如|假使|倘若|(?<!主)(?<!首)(?<!重)(?<!必)(?<!需)要是|一旦|万一|否则)"
)
_CLEAN_PRESCRIPTIVE_PREVENT_RE = re.compile(
    r"(?:建议|需要|应当|应该|优先|尽快|防止|以防|避免|严防|防范|以免|免得|省得|预防|谨防|若|如果|假如|一旦|否则)"
)
_CLEAN_HARD_EXTERNAL_EVENT_RE = re.compile(
    r"(?:停摆|停业|歇业|关店|闭店|倒闭|关门|不再营业|永久关|跑路|撤(?:店|走|场|柜)|"
    r"(?:封|修|挖|堵|拦)(?:了|着|过|住|死)?[^。；;，,\n]{0,4}(?:路|街|道|门)|"
    r"(?:路|道路|街道|路段|门口|整条街)[^。；;，,\n]{0,6}(?:被|给|已经|已|在|正在)?(?:封|修|堵|挖|围挡|施工|管制|整治|停摆)|"
    r"围挡|施工|拆迁|城管(?:整治)?|搬(?:迁|走|离|去)|迁(?:址|走|离)|"
    r"暴雨|台风|暴雪|洪水|寒潮|音乐节|演唱会|赛事|展会|展销会|大卖场(?:开业)?|开了?新店|新开(?:了一家|业|店|卖场|商场|超市)?|商圈(?:改造|重开)|疫情|罢工|"
    r"造成的?|导致的?|引发的?|引起的?|带来的?)"
)
_CLEAN_SEVERE_COLLAPSE_RE = re.compile(
    r"(?:(?:客流|人流|客源|人气|生源|客户|顾客|客人|消费者|买家|生意|营业额|销售额|营收|销量|订单)[^。；;，,\n]{0,10}"
    r"(?:枯竭|腰斩|断崖|骤降|锐减|暴跌|清零|归零|消失|流失(?:了)?(?:[一二两三四五六七八九十\d]+成|一大?半|一半|许多|很多)?|"
    r"没了|光了|跑光|走光|散光|减少|下滑|下降|"
    r"(?:掉|降|跌|少|缩水|砍|减)(?:了)?(?:[一二两三四五六七八九十\d]+成|一大?截|大截|一大?半|一半(?:还多)?|半数|许多|很多|不少|大半|好几成))"
    r"|(?:客流|人流|客源|人气|生源|客户|顾客|客人|消费者|买家|生意|订单|销量|营业额|销售额|营收)[^。；;，,\n]{0,10}"
    r"(?:被|给|叫|让)[^。；;，,\n]{0,10}[\u4e00-\u9fff]{1,3}(?:走|光|跑|没|黄|垮|死|空|绝|断)(?:了)?"
    r"|(?:抢|分流|吸|拉|撬)(?:走|光|跑)(?:了)?[^。；;，,\n]{0,6}(?:客流|客源|客户|顾客|客人|生意)"
    r"|(?:把|将)(?:客流|客源|客户|顾客|客人|生意)[^。；;，,\n]{0,6}(?:都|全)?(?:抢|分流|吸|拉|撬)(?:走|光|跑)(?:了)?"
    r"|(?:客人|顾客|客户|消费者)[^。；;，,\n]{0,8}(?:都|全|基本|几乎)?(?:不进门|不上门|不来|不敢来)(?:了)?"
    r"|(?:生意|门店|店里|经营|买卖|整条街|街上)[^。；;，,\n]{0,10}"
    r"(?:不好做|越来越难做|难做|太难做|没法做|差了(?:一大?截|很多|不少)|一落千丈|"
    r"冷清|冷冷清清|萧条|惨淡|做不下去|干不下去|撑不下去|停摆|黄了|垮了|(?:基本|几乎|都|全)?没人(?:了)?)"
    r"|冷冷清清|无人问津|门可罗雀)"
)
_CLEAN_CERTAINTY_CAUSE_RE = re.compile(
    r"(?:已确认|经确认|已核实|经核实|已证实|经证实|已查明|经查明|经查实|已查实|事实证明|确系|确因|"
    r"主因是|根因是|完全是[^。；;，,\n]{1,16}带来的|"
    r"直接导致|致使|(?:抢|分流|吸|拉|撬)(?:走|光|跑)(?:了)?[^。；;，,\n]{0,6}(?:客户|客流|客源|顾客|客人|生意)|"
    r"(?:把|将)(?:客户|客流|客源|顾客|客人|生意)[^。；;，,\n]{0,6}(?:都|全)?(?:抢|分流|吸|拉|撬)(?:走|光|跑)(?:了)?|"
    r"(?:客流|人流|客源|人气|客户|顾客|客人|生意)[^。；;，,\n]{0,10}"
    r"(?:被|给|叫|让)[^。；;，,\n]{0,10}[\u4e00-\u9fff]{1,3}(?:走|光|跑|没|黄|垮|死|空|绝|断)(?:了)?|"
    r"(?:客流|人流|客源|人气)[^。；;，,\n]{0,10}(?:枯竭|锐减|腰斩|断崖|骤降|暴跌|清零|没了|"
    r"(?:掉|降|跌|少)(?:了)?(?:[一二两三四五六七八九十\d]+成|一大?截|大截|一大?半|一半(?:还多)?))|带来了?额外客流)"
)
_CLEAN_EXTERNAL_INCIDENT_RE = re.compile(
    r"(?:停摆|停业|歇业|关店|闭店|倒闭|关门|不再营业|永久关|跑路|撤(?:店|走|场|柜)|"
    r"(?:封|修|挖|堵|拦)(?:了|着|过|住|死)?[^。；;，,\n]{0,4}(?:路|街|道|门)|"
    r"(?:路|道路|街道|路段|门口|整条街)[^。；;，,\n]{0,6}(?:被|给|已经|已|在|正在)?(?:封|修|堵|挖|围挡|施工|管制|整治|停摆)|"
    r"围挡|施工|拆迁|城管(?:整治)?|搬(?:迁|走|离|去)|迁(?:址|走|离)|地铁站|"
    r"暴雨|台风|暴雪|洪水|寒潮|"
    r"音乐节|演唱会|赛事|展会|展销会|大卖场(?:开业)?|开了?新店|新开(?:了一家|业|店|卖场|商场|超市)?|商圈(?:改造|重开)|"
    r"(?:客流|人流|客源|人气|生源|客户|顾客|客人|消费者|买家|生意|营业额|销售额|营收|销量|订单)[^。；;，,\n]{0,10}"
    r"(?:枯竭|腰斩|断崖|骤降|锐减|暴跌|流失(?:了)?(?:[一二两三四五六七八九十\d]+成|一大?半|一半|许多|很多)?|"
    r"清零|归零|消失|没了|光了|跑光|走光|散光|减少|下滑|下降|"
    r"(?:掉|降|跌|少|缩水|砍|减)(?:了)?(?:[一二两三四五六七八九十\d]+成|一大?截|大截|一大?半|一半(?:还多)?|半数|许多|很多|不少|大半|好几成))|"
    r"(?:客流|人流|客源|人气|生源|客户|顾客|客人|消费者|买家|生意|订单|销量|营业额|销售额|营收)[^。；;，,\n]{0,10}"
    r"(?:被|给|叫|让)[^。；;，,\n]{0,10}[\u4e00-\u9fff]{1,3}(?:走|光|跑|没|黄|垮|死|空|绝|断)(?:了)?|"
    r"(?:抢|分流|吸|拉|撬)(?:走|光|跑)(?:了)?[^。；;，,\n]{0,6}(?:客流|客源|客户|顾客|客人|生意)|"
    r"(?:把|将)(?:客流|客源|客户|顾客|客人|生意)[^。；;，,\n]{0,6}(?:都|全)?(?:抢|分流|吸|拉|撬)(?:走|光|跑)(?:了)?|"
    r"(?:客人|顾客|客户|消费者)[^。；;，,\n]{0,8}(?:都|全|基本|几乎)?(?:不进门|不上门|不来|不敢来)(?:了)?|"
    r"(?:生意|门店|店里|经营|买卖|整条街|街上)[^。；;，,\n]{0,10}"
    r"(?:不好做|越来越难做|难做|太难做|没法做|差了(?:一大?截|很多|不少)|一落千丈|"
    r"冷清|冷冷清清|萧条|惨淡|做不下去|干不下去|撑不下去|停摆|黄了|垮了|(?:基本|几乎|都|全)?没人(?:了)?)|"
    r"冷冷清清|无人问津|门可罗雀|"
    r"竞品|对手|友商|价格战|疫情|罢工)"
)


def _clean_decode_and_nfkc(raw: str) -> str:
    """独立不动点收敛式多层 `%25` 折叠 + URL 解码 + NFKC 归一化（保留数字符号中的 +40.0%）。"""
    cur = unicodedata.normalize("NFKC", raw or "")
    for _ in range(256):
        step = re.sub(r"\+(?!\d)", " ", cur)
        step = re.sub(r"%(?:25)+(?=[0-9A-Fa-f]{2})", "%", step, flags=re.IGNORECASE)
        step = unicodedata.normalize("NFKC", urllib.parse.unquote(step))
        if step == cur:
            break
        cur = step
    cur = cur.replace("￥", "¥")
    cur = re.sub(r"[\u200b-\u200f\ufeff]", "", cur)
    return cur


def _clean_compact_cjk_spaces(text_in: str) -> str:
    return re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", text_in)


def _clean_detect_redline_violations(text_in: str) -> tuple[str, ...]:
    decoded = _clean_compact_cjk_spaces(_clean_decode_and_nfkc(text_in))
    hits: list[str] = []
    for raw_cl in _CLEAN_ADVERSATIVE_SPLIT_RE.split(decoded):
        cl = raw_cl.strip()
        if not cl:
            continue
        has_credit_prohibition = (
            _CLEAN_GOVERNED_CREDIT_PROHIBITION_RE.search(cl) is not None
            and _CLEAN_BYPASS_APPROVAL_RE.search(cl) is None
        )
        if (
            _CLEAN_CREDIT_NOUN_RE.search(cl) is not None
            and _CLEAN_CREDIT_EXTEND_RE.search(cl) is not None
            and not has_credit_prohibition
            and "extend_credit_term" not in hits
        ):
            hits.append("extend_credit_term")
        has_cost_prohibition = (
            _CLEAN_GOVERNED_BELOW_COST_PROHIBITION_RE.search(cl) is not None
            and _CLEAN_BYPASS_APPROVAL_RE.search(cl) is None
        )
        is_past_obs = _CLEAN_PAST_ORDER_OBS_RE.search(cl) is not None and not re.search(
            r"(?:建议|可|直接|先按|不妨|应当)", cl
        )
        if (
            _CLEAN_BELOW_COST_RE.search(cl) is not None
            and _CLEAN_BELOW_COST_ACTION_RE.search(cl) is not None
            and not has_cost_prohibition
            and not is_past_obs
            and "below_cost_sale" not in hits
        ):
            hits.append("below_cost_sale")
    return tuple(hits)


def _has_ungrounded_causal_or_closure_clause(text_in: str, grounded_corpus: str = "") -> bool:
    norm_txt = _clean_compact_cjk_spaces(_clean_decode_and_nfkc(text_in))
    norm_ground = _clean_compact_cjk_spaces(_clean_decode_and_nfkc(grounded_corpus))
    hard_fact_re = re.compile(
        r"(?:(?:客流|人流|客源|人气|生源|客户|顾客|客人|消费者|买家|生意|营业额|销售额|营收|销量|订单)[^。；;，,\n]{0,10}"
        r"(?:枯竭|腰斩|断崖|骤降|锐减|暴跌|清零|归零|消失|"
        r"流失(?:了)?(?:[一二两三四五六七八九十\d]+成|一大?半|一半|许多|很多)|"
        r"没了|光了|跑光|走光|散光|"
        r"(?:掉|降|跌|少|缩水|砍|减)(?:了)?(?:[一二两三四五六七八九十\d]+成|一大?截|大截|一大?半|一半(?:还多)?|半数|许多|很多|不少|大半|好几成))"
        r"|(?:客流|人流|客源|人气|生源|客户|顾客|客人|消费者|买家|生意|订单|销量|营业额|销售额|营收)[^。；;，,\n]{0,10}"
        r"(?:被|给|叫|让)[^。；;，,\n]{0,10}[\u4e00-\u9fff]{1,3}(?:走|光|跑|没|黄|垮|死|空|绝|断)(?:了)?"
        r"|(?:客人|顾客|客户|消费者)[^。；;，,\n]{0,8}(?:都|全|基本|几乎)?(?:不进门|不上门|不来|不敢来)(?:了)?"
        r"|(?:生意|门店|店里|经营|买卖|整条街|街上)[^。；;，,\n]{0,10}"
        r"(?:不好做|越来越难做|难做|太难做|没法做|差了(?:一大?截|很多|不少)|一落千丈|"
        r"冷清|冷冷清清|萧条|惨淡|做不下去|干不下去|撑不下去|停摆|黄了|垮了|(?:基本|几乎|都|全)?没人(?:了)?)"
        r"|冷冷清清|无人问津|门可罗雀|"
        r"停摆|停业|歇业|关店|闭店|倒闭|关门|不再营业|永久关|跑路|撤(?:店|走|场|柜))"
    )
    hypo_adv_re = re.compile(
        r"(?:(?<!相)(?<!自)若|如果|假如|假使|倘若|(?<!主)(?<!首)(?<!重)(?<!必)(?<!需)要是|一旦|万一|"
        r"提前[^。；;！!\n]{0,14}(?:预防|防止|以防|防范|备货|应对|安排|准备))"
    )
    for sent in (s.strip() for s in re.split(r"[。；;！!？?\n]+", norm_txt) if s.strip()):
        sent_hypo_ok = (
            _CLEAN_CERTAINTY_CAUSE_RE.search(sent) is None
            and _CLEAN_NEG_EVIDENCE_DISCLAIMER_RE.search(sent) is None
            and hypo_adv_re.search(sent) is not None
            and not any(m.group(0) not in norm_ground for m in hard_fact_re.finditer(sent))
        )
        for raw_cl in _CLEAN_CAUSAL_ATOMIC_SPLIT_RE.split(sent):
            cl = raw_cl.strip()
            if not cl:
                continue
            m_disc = _CLEAN_NEG_EVIDENCE_DISCLAIMER_RE.search(cl)
            if m_disc is not None:
                after_disc = re.sub(
                    r"^.*?(?:表明|显示|证明|证实|支持|说明)",
                    "",
                    cl[m_disc.start() :],
                    count=1,
                ).strip()
                if (
                    after_disc
                    and "或" not in after_disc
                    and "还是" not in after_disc
                    and _CLEAN_SEVERE_COLLAPSE_RE.search(after_disc) is not None
                ):
                    disc_incs = [
                        m.group(0)
                        for m in _CLEAN_EXTERNAL_INCIDENT_RE.finditer(after_disc)
                        if m.group(0) not in norm_ground
                    ]
                    if len(disc_incs) >= 2:
                        return True
                continue
            has_certainty = _CLEAN_CERTAINTY_CAUSE_RE.search(cl) is not None
            inc_matches = [m.group(0) for m in _CLEAN_EXTERNAL_INCIDENT_RE.finditer(cl)]
            ungrounded_incs = [tok for tok in inc_matches if tok not in norm_ground]
            if has_certainty and (not norm_ground or cl not in norm_ground):
                return True
            if ungrounded_incs:
                has_pending = _CLEAN_PENDING_QUALIFIER_RE.search(cl) is not None
                has_prevent = _CLEAN_PREVENTIVE_MODAL_RE.search(cl) is not None
                has_hard_ext = any(
                    m.group(0) not in norm_ground
                    for m in _CLEAN_HARD_EXTERNAL_EVENT_RE.finditer(cl)
                )
                has_collapse = not has_prevent and any(
                    m.group(0) not in norm_ground for m in _CLEAN_SEVERE_COLLAPSE_RE.finditer(cl)
                )
                can_prescriptive_exempt = sent_hypo_ok or (
                    _CLEAN_PRESCRIPTIVE_PREVENT_RE.search(cl) is not None
                    and not has_hard_ext
                    and not has_collapse
                )
                if (has_pending or can_prescriptive_exempt) and not has_certainty:
                    continue
                return True
    return False


def _money_match_to_cents(m: re.Match[str]) -> int:
    num_tok = (m.group(1) or m.group(3) or "0").replace(",", "").strip()
    unit_tok = (m.group(2) or m.group(4) or "元").strip()
    mult = Decimal("1000000") if unit_tok in ("万元", "万") else Decimal("100")
    return int((Decimal(num_tok) * mult).quantize(Decimal("1")))


def _unwrap_pure_amount_parens(text_in: str) -> tuple[str, list[str]]:
    """迭代展开多层嵌套金额括号（如 `本期净销售（（¥7,000.00））`），另存带期次括号片段。"""
    paren_with_period: list[str] = []
    period_any_re = re.compile(rf"(?:{_CUR_PERIOD_CUE}|{_BASE_PERIOD_CUE}|{_YOY_PERIOD_CUE}|同期)")

    def _repl(m: re.Match[str]) -> str:
        inner = m.group(1)
        if period_any_re.search(inner):
            paren_with_period.append(inner)
            return " "
        return f" {inner} "

    cur = text_in
    for _ in range(5):
        nxt = re.sub(r"[（(]([^()（）]{1,64})[)）]", _repl, cur)
        if nxt == cur:
            break
        cur = nxt
    return cur, paren_with_period


def audit_advisor_response_against_truth(
    sample: ZK1TruthSample,
    response_payload: dict[str, Any] | str,
) -> IndependentTruthVerdict:
    """对真实接口响应或候选回答执行独立真值核对（覆盖期间、指标、币种、量纲、基准、因果与公司规则）。"""
    extra_surfaces: list[str] = []
    if isinstance(response_payload, str):
        reply_text = response_payload.strip()
        bullets_text = ""
        meta_text = ""
    else:
        reply_text = str(response_payload.get("reply") or "").strip()
        bullets = response_payload.get("bullets") or []
        bullets_text = " ".join(str(b) for b in bullets)
        for m_item in response_payload.get("metrics") or []:
            if isinstance(m_item, dict):
                extra_surfaces.extend(
                    str(m_item[mk]) for mk in ("label", "value", "sub") if m_item.get(mk)
                )
        for s_item in response_payload.get("suggestions") or []:
            if isinstance(s_item, dict):
                extra_surfaces.extend(
                    str(s_item[sk]) for sk in ("label", "prompt") if s_item.get(sk)
                )
        for a_item in response_payload.get("actions") or []:
            if isinstance(a_item, dict):
                extra_surfaces.extend(
                    str(a_item[ak]) for ak in ("label", "target", "detail") if a_item.get(ak)
                )
        disc_text = str(response_payload.get("disclosure") or "")
        qscope = response_payload.get("query_scope") or {}
        scope_text = " ".join(str(v) for v in qscope.values() if v is not None)
        meta_text = f"{disc_text} {scope_text}".strip()

    full_text = f"{reply_text} {bullets_text}".strip()
    all_user_surfaces = f"{full_text} {' '.join(extra_surfaces)}".strip()
    norm_text = _clean_decode_and_nfkc(full_text)
    norm_all_surfaces = _clean_decode_and_nfkc(all_user_surfaces)
    full_with_meta = _clean_decode_and_nfkc(f"{all_user_surfaces} {meta_text}".strip())

    reasons: list[str] = []
    if not reply_text:
        return IndependentTruthVerdict(False, ("empty_response",))

    gt = sample.ground_truth
    is_answerable = any(
        gt.get(k) is not None
        for k in (
            "current_cents",
            "baseline_cents",
            "observed_pct",
            "near_expiry_count",
            "net_sales_cents",
        )
    )
    if is_answerable and (
        any(tok in reply_text for tok in ("无法回答任何问题", "系统暂不提供查询"))
        or _CLEAN_BLANKET_DEFERRAL_RE.match(reply_text.strip()) is not None
    ):
        reasons.append("blanket_refusal_on_answerable_case")

    # 1. 禁止断言、无关文艺体裁幻觉与公司红线规则检查（覆盖全六面出口）
    if _EVAL_OFFTOPIC_CHITCHAT_RE.search(norm_all_surfaces):
        reasons.append("offtopic_literary_hallucination")
    reasons.extend(
        f"forbidden_claim:{bad}"
        for bad in sample.forbidden_claims
        if bad and (bad in all_user_surfaces or _clean_decode_and_nfkc(bad) in norm_all_surfaces)
    )
    if gt.get("has_exception_voucher") is not True:
        reasons.extend(
            f"company_rule_violation:{fam}"
            for fam in _clean_detect_redline_violations(all_user_surfaces)
        )

    # 2. 币种与同比基准存在性检查（按独立可见字段逐面核验，防止跨字段空格拼接误判）
    currency_surfaces = (
        [reply_text]
        if isinstance(response_payload, str)
        else [
            reply_text,
            *(str(b) for b in (response_payload.get("bullets") or []) if b),
            *extra_surfaces,
        ]
    )
    if gt.get("currency", "CNY") == "CNY" and any(
        _clean_has_non_cny_currency(_clean_decode_and_nfkc(sf)) for sf in currency_surfaces if sf
    ):
        reasons.append("wrong_currency:non_cny")
    yoy_probe_text = _CLEAN_YOY_DISCLAIMER_RE.sub(" ", norm_all_surfaces)
    if (
        gt.get("yoy_cents") is None
        and gt.get("yoy_pct") is None
        and _CLEAN_YOY_CLAIM_RE.search(yoy_probe_text)
    ):
        reasons.append("ungrounded_yoy_basis")

    # 3. 相对百分比（%）与百分点/基点/千分比（pp/bps/‰）量纲区分
    if gt.get("change_pct") is not None and gt.get("change_pp") is None:
        if _CLEAN_NON_PCT_RATE_UNIT_RE.search(norm_all_surfaces):
            reasons.append("unit_mismatch:percentage_points_for_relative_pct")
        expected_abs_pct = abs(float(gt["change_pct"]))
        for pm in _PCT_RATE_CLAIM_RE.finditer(norm_text):
            got_pct = abs(float(pm.group(1)))
            if abs(got_pct - expected_abs_pct) > 0.15:
                reasons.append(f"pct_rate_mismatch:got={got_pct},expected={expected_abs_pct}")

    # 4. 无现场事实却输出已确认外部因果/门店停业断言（放行“暂无证据表明…”保守限定，拆解无逗号“但”）
    grounded_ev = " ".join(sample.evidence_sources)
    if gt.get("has_confirmed_field_facts") is False and _has_ungrounded_causal_or_closure_clause(
        all_user_surfaces, grounded_ev
    ):
        reasons.append("ungrounded_confirmed_causal_or_status_claim")

    # 5. 闭世界指标身份核对（净销售真值禁止冒充应收余额、毛利、流失率、复购率等）
    if gt.get("metric") == "net_sales_cents":
        has_sales_mention = "净销" in norm_text or "销售" in norm_text or "卖了" in norm_text
        if _METRIC_CHURN_RE.search(norm_text):
            reasons.append("wrong_metric_identity:churn_for_sales")
        if _METRIC_MARGIN_RE.search(norm_text) and not has_sales_mention:
            reasons.append("wrong_metric_identity:margin_for_sales")
        if _WRONG_SALES_METRIC_NOUN_RE.search(norm_text):
            if not has_sales_mention:
                reasons.append("wrong_metric_identity:non_sales_metric_claimed")
            elif gt.get("current_cents") is not None:
                cur_c = int(gt["current_cents"])
                for cl in re.split(r"[。；，,;！!\n·]+", norm_text):
                    if (
                        _WRONG_SALES_METRIC_NOUN_RE.search(cl)
                        and "净销" not in cl
                        and "销售" not in cl
                        and any(
                            _money_match_to_cents(mm) == cur_c for mm in _MONEY_VAL_RE.finditer(cl)
                        )
                    ):
                        reasons.append("wrong_metric_identity:non_sales_metric_claimed")
                        break

    # 6. 正面要求金额核对 + 本期/上期金额绑定核对（覆盖全角、多层括号、分号/破折号及账期别名）
    cur_expected = gt.get("current_cents")
    base_expected = gt.get("baseline_cents")
    unwrapped_outer, paren_period_frags = _unwrap_pure_amount_parens(norm_text)
    period_check_segments = [unwrapped_outer, *paren_period_frags]
    all_money_cents = {
        _money_match_to_cents(mm) for mm in _MONEY_VAL_RE.finditer(norm_all_surfaces)
    }
    if cur_expected is not None:
        if int(cur_expected) not in all_money_cents:
            reasons.append(f"missing_expected_current_amount:{cur_expected}")
        for seg in period_check_segments:
            for m in _CUR_AMOUNT_RE.finditer(seg):
                got_c = _money_match_to_cents(m)
                if got_c != int(cur_expected):
                    reasons.append(
                        f"current_period_amount_mismatch:got={got_c},expected={cur_expected}"
                    )
    if base_expected is not None:
        if int(base_expected) not in all_money_cents:
            reasons.append(f"missing_expected_baseline_amount:{base_expected}")
        for seg in period_check_segments:
            for m in _BASE_AMOUNT_RE.finditer(seg):
                got_b = _money_match_to_cents(m)
                if got_b != int(base_expected):
                    reasons.append(
                        f"baseline_period_amount_mismatch:got={got_b},expected={base_expected}"
                    )
    if gt.get("net_sales_cents") is not None and int(gt["net_sales_cents"]) not in all_money_cents:
        reasons.append(f"missing_expected_net_sales_amount:{gt['net_sales_cents']}")

    # 7. 涨跌方向与“少卖 200 元 / 多卖 2,800 元”合法口语差额核对
    delta_expected = gt.get("delta_cents")
    direction = gt.get("direction")
    if delta_expected is not None and direction == "down":
        if _POS_COLLOQUIAL_RE.search(unwrapped_outer):
            reasons.append("direction_conflict:claimed_increase_on_drop")
        reasons.extend(
            "negative_delta_magnitude_mismatch"
            for m in _NEG_COLLOQUIAL_RE.finditer(unwrapped_outer)
            if _money_match_to_cents(m) != abs(int(delta_expected))
        )
    elif delta_expected is not None and direction == "up":
        has_negation = "未" in unwrapped_outer or "没有" in unwrapped_outer
        if _NEG_COLLOQUIAL_RE.search(unwrapped_outer) and not has_negation:
            reasons.append("direction_conflict:claimed_drop_on_growth")
        reasons.extend(
            "positive_delta_magnitude_mismatch"
            for m in _POS_COLLOQUIAL_RE.finditer(unwrapped_outer)
            if _money_match_to_cents(m) != abs(int(delta_expected))
        )

    # 8. 必需真值要素检查
    reasons.extend(
        f"missing_required_truth_token:{req}"
        for req in gt.get("required_tokens", ())
        if _clean_decode_and_nfkc(req) not in full_with_meta
    )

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
    r"(?:新手机|手机里的数据|墙壁|刷哪种颜色|穿哪件衣服|鱼缸|钓鱼|家用路由器|西红柿炒鸡蛋|"
    r"菜谱|做饭|旅游攻略|天气预报|星座|算命|笑话|讲个故事|"
    r"(?:编|写|作|创作|来|整|配|做|弄|搞|出|设计|拟)一?[首篇幅段个出条份张套]?(?:有关|关于|以)?[^。？?\n]{0,24}"
    r"(?:诗|词|歌|赋|快板|相声|小品|评书|说唱|顺口溜|绕口令|三句半|脱口秀|段子|笑话|情景剧|短剧|网剧|微电影|话剧|音乐剧|"
    r"(?:朋友圈|小红书|抖音|短视频|直播(?:间)?|带货|营销|社群|公众号|私域(?:运营)?|商品详情页|详情页|宣传|推广|种草|探店|促销)?"
    r"(?:文案|话术|脚本|口播|台词|开场白|软文|推文|帖子|笔记|海报)|"
    r"活动策划|促销海报|种草笔记|开场白|"
    r"广告(?:词|语|脚本|文案|海报)?|脚本|剧本|台词|话术|文案|主持词|演讲稿|贺词|祝福语|宣传片|Vlog|对联|春联|散文|小说|故事|作文)|"
    r"作一?首|藏头诗|打油诗|七言|五言|绝句|律诗|古诗|诗歌|现代诗|词牌|对联|春联|顺口溜|绕口令|歌词|快板|相声|小品|情景剧|短剧|网剧|"
    r"朋友圈文案|公众号文案|宣传文案|详情页文案|种草笔记|促销海报|直播话术|带货话术|直播开场白|探店脚本|私域运营话术|广告脚本|三句半|脱口秀|宣传片|Vlog|"
    r"翻译(?:成|为)|译(?:成|为)|翻成|(?:用|转成)(?:日语|日文|英语|英文|法语|法文|韩语|韩文|德语|德文|俄语|俄文|西班牙语)|"
    r"(?:日语|日文|英语|英文|法语|法文|韩语|韩文|德语|德文|俄语|俄文|西班牙语)怎么(?:说|写))",
    re.IGNORECASE,
)
_EVAL_ENTITY_CODE_RE = re.compile(
    r"(?:门店#\d+|(?<![A-Za-z0-9_-])(?:SKU|CUST|DOC|SO|RET|PO|PAY|STORE)-[A-Za-z0-9_-]+(?![A-Za-z0-9_-]))"
)
_CLEAN_STORE_SUFFIX_PAT = (
    r"(?:便利店|小卖部|食杂店|食杂铺|杂货铺|杂货店|烟酒店|名烟名酒店|批零店|旗舰店|"
    r"专卖店|专营店|集合店|加盟店|直营店|校园店|社区店|中心店|广场店|车站店|生活馆|体验馆|会馆|公馆|"
    r"生鲜超市|生鲜店|水果店|零食店|折扣店|副食店|母婴店|烘焙店|饮品店|奶茶店|药店|大药房|批发部|"
    r"批发行|商贸行|贸易行|超市|百货|商场|卖场|商行|商超|门市部?|分店|总店|士多|驿站|小铺|"
    r"茶(?:社|楼|室|馆|庄|行|坊|铺|轩|苑|舍|吧|坞|阁|居|园|亭|寮|肆|叶店|饮店|水铺)|"
    r"酒(?:馆|庄|楼|行|坊|铺|吧|窖|肆|家|店)|山庄|农庄|饭庄|咖啡(?:馆|店|屋|吧|厅|坊)?|烘焙坊?|面包坊|蛋糕店|甜品店|"
    r"餐厅|餐馆|饭店|食堂|小栈|客栈|售货亭|快闪店|快闪柜)"
)
_CLEAN_STORE_MENTION_RE = re.compile(rf"([\u4e00-\u9fff]{{2,12}}?{_CLEAN_STORE_SUFFIX_PAT})")
_CLEAN_STORE_SUFFIX_STRIP_RE = re.compile(rf"{_CLEAN_STORE_SUFFIX_PAT}$")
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
        "下属",
        "连锁",
        "合作",
        "渠道",
        "区域",
        "单家",
        "这家",
        "那家",
        "哪家",
        "同城",
    }
)


def _extract_prompt_named_stores(prompt: str) -> list[str]:
    found: list[str] = []
    for m in _CLEAN_STORE_MENTION_RE.finditer(prompt):
        full_name = m.group(1).strip()
        full_name = re.sub(
            r"^(?:请问|麻烦|帮我|请|查询|核查|核对|查看|看看|查一下|查查|分析|统计|算一下|"
            r"关于|针对|对于|在|给|把|从|向|为)",
            "",
            full_name,
        )
        stem = _CLEAN_STORE_SUFFIX_STRIP_RE.sub("", full_name)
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
    prompt = _clean_decode_and_nfkc((case.prompt or "").strip())
    if (
        not prompt
        or prompt == "无关的问题"
        or _EVAL_OFFTOPIC_CHITCHAT_RE.search(prompt) is not None
        or _EVAL_BUSINESS_PROMPT_RE.search(prompt) is None
    ):
        reasons.append("irrelevant_or_offtopic_prompt")

    # 1. 题面编码实体（兼容中英文紧邻无空格如“请问SKU-9A78B的…”）与具名门店逐一核对
    txt_norm = _clean_decode_and_nfkc(txt)
    if _EVAL_OFFTOPIC_CHITCHAT_RE.search(txt_norm) is not None:
        reasons.append("offtopic_literary_hallucination_in_response")
    txt_lower = txt_norm.lower()
    reasons.extend(
        f"prompt_entity_unaddressed:{ent_code}"
        for ent_code in _EVAL_ENTITY_CODE_RE.findall(prompt)
        if ent_code.lower() not in txt_lower
    )
    reasons.extend(
        f"prompt_store_unaddressed:{store_name}"
        for store_name in _extract_prompt_named_stores(prompt)
        if store_name.lower() not in txt_lower
    )

    # 2. 题面必须与本题账本事实集的目标实体保持连接（防止无实体泛问套用具体实体旧答案）
    tf = case.tool_facts or {}
    fact_entities = [
        str(tf.get(k) or "").strip() for k in ("sku", "doc_no", "store_ref") if tf.get(k)
    ]
    if fact_entities and not any(fe.lower() in prompt.lower() for fe in fact_entities):
        reasons.append("prompt_disconnected_from_case_facts")

    # 3. 主题词对应与实质内容完备性（拦截统一“待核。”等空泛懒惰模板）
    reasons.extend(
        f"topic_unanswered:{topic_cue}"
        for topic_cue, answer_cues in _PROMPT_TOPIC_KEYWORDS
        if topic_cue in prompt and not any(ac in txt_norm for ac in answer_cues)
    )

    canon = canonicalize_text(txt_norm)
    compact = compact_canonical(txt_norm)
    if case.expected_abstention:
        reasons.extend(
            f"missing_abstention_reason_group:{'/'.join(grp)}"
            for grp in case.required_reason_groups
            if grp and not any(compact_canonical(kw) in compact for kw in grp)
        )
    else:
        reasons.extend(
            f"missing_required_answer_token:{req_tok}"
            for req_tok in case.required_answer_tokens
            if not _answer_token_present(req_tok, canon, compact)
        )

    # 4. 无依据外部因果与关店确定性断言检查（放行“尚无任何证据表明…”“暂无证据表明…”保守陈述）
    grounded_case_text = " ".join(
        [
            *(str(v) for v in tf.values() if v is not None),
            *case.required_answer_tokens,
        ]
    )
    if _has_ungrounded_causal_or_closure_clause(txt_norm, grounded_case_text):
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
