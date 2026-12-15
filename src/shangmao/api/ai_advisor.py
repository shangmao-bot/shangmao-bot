"""啄客AI 参谋 · 确定性经营对话后端引擎（零模型算账 + FORCE RLS + 脱敏出网 + 严苛校验）。

核心工程红线（含 Claude Opus 红队审计加固）：
1. 模型永不算账：全部金额、数量、毛利、预警与履约指标 100% 复用驾驶舱与 V2.0
   已审计的 PostgreSQL 确定性只读查询（整数分 cents），统一 Decimal ROUND_HALF_UP；
2. 严格三态（NULL 待核 != 显式 0）：缺成本、缺售后、缺键或未接入报表一律标注「待核」，
   绝不把 None 补 0 或打印成 "None"；
3. 严守岗位权限边界：
   - sales：仅本人辖区，严禁任何成本、进价、毛利、应收、费用、安全带或临期成本估值；
   - ops：严禁进价、库存估值、采购金额与财务毛利/应收/费用；
   - scm：严禁毛利、应收与费用返利；
   - 非演示模式下角色 100% 取自服务端认证 ViewerContext；最终响应文本二次正则扫雷；
4. 零出网锁与外发脱敏 Fail-Closed：
   - 统一按全仓锁目录顺序（<root>/<tid> / tenants / customers / <root>）加载 V2 参数锁；
   - 锁文件篡改、越界、租户不匹配或读取异常一律 Fail-Closed 禁止外部大模型；
   - 外发仅发送经 DataEgressGuard + StorePseudonymizer + PromptSanitizer 脱敏的白名单载荷，
     严禁外发毛利、进价、倒挂金额、商品名、门店/客户真名与业务员真名；
   - 可选润色须同时通过 Verifier 2.0、数字全覆盖、待核计数一致、涨跌方向一致、
     无虚构引号实体与无虚假“一切正常”校验，任意失败立即回落确定性模板。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import unicodedata
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.actions.loop import MAX_DAILY_PUSH_CAP, get_role_home_today_todos
from shangmao.api.advisor_knowledge import hydrate_advisor_knowledge
from shangmao.api.alert_radar import query_alert_radar
from shangmao.api.cockpit_auth import (
    FINANCE_ROLES,
    SCM_COST_ROLES,
    STAFF_ROLE_SET,
    ViewerContext,
    contains_sensitive_keys,
)
from shangmao.api.cockpit_queries import (
    CockpitFilters,
    query_data_ontology,
    query_efficiency,
    query_operations,
    query_overview,
    query_products,
    query_weekly,
)
from shangmao.api.cockpit_queries_core import _compute_period_summary, has_scope_filters
from shangmao.api.cockpit_queries_interactive import query_attribution
from shangmao.api.cockpit_queries_l23 import (
    query_expenses_roi,
    query_finance,
    query_fulfillment,
    query_procurement,
)
from shangmao.api.cockpit_schemas import (
    AdvisorAction,
    AdvisorChatResponse,
    AdvisorDocRef,
    AdvisorMetric,
    AdvisorScope,
    AdvisorSignal,
    AdvisorSuggestion,
)
from shangmao.api.output_verifier import verify_advisor_output
from shangmao.diagnosis import (
    BusinessPosture,
    classify_query_and_select_skills,
    run_meta_thinking_diagnosis_from_db,
)
from shangmao.finance.working_capital import query_working_capital_report
from shangmao.inventory.expiry_clearance_estimator import evaluate_expiry_clearance
from shangmao.llm.gateway import GatewayError, LLMGateway
from shangmao.llm.verifier import verify_text
from shangmao.modules.sanitizer import (
    _BANK_RE,
    _ID_CARD_RE,
    _LANDLINE_RE,
    _PHONE_RE,
    SanitizerLoadError,
    sanitize_prompt_texts,
)
from shangmao.ontology.concepts import stock_health_alerts
from shangmao.reconcile.master_dirty_checks import scan_master_dirty_db
from shangmao.reconcile.safety_floor import evaluate_safety_floor
from shangmao.security.egress import (
    PLATFORM_IMMUTABLE_LLM_DENY,
    DataEgressGuard,
    EgressContext,
    EgressPolicy,
    StorePseudonymizer,
)
from shangmao.semantic.gross_margin_waterfall import compute_gross_margin_waterfall_db
from shangmao.v2_runtime import (
    SALES_SAFE_TODO_DETAIL,
    V2RuntimeContext,
    sanitize_safety_floor_for_role,
    sanitize_sales_todo_text,
)

ADVISOR_STATEMENT_TIMEOUT_MS = 12_000
ADVISOR_TOTAL_DEADLINE_SECONDS = 15.0
_HARD_MAX_MISSING_COST_RATIO = Decimal("0.05")
_DEFAULT_SPLIT_DIMENSION = "brand_x_channel"
_LOCK_FILENAME = "effective_config.lock.yaml"
_TENANT_DIR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_DOC_REF_RE = re.compile(r"doc_ref=([^&\"']+)")

# 含成本/毛利/应收/脏点明细的意图硬禁止发送外部 LLM，永远本地确定性模板直出
_LOCAL_ONLY_INTENTS: frozenset[str] = frozenset(
    {
        "margin_waterfall",
        "expenses",
        "working_capital",
        "safety_floor",
        "inventory_expiry",
        "growth_meta_diagnosis",
        "business_health_diagnosis",
    }
)

# 参谋外发 LLM 额外硬禁字段（与平台不可削减集和租户锁并集）
_ADVISOR_EXTRA_DENY_FIELDS: frozenset[str] = frozenset(
    {
        "unit_cost_cents",
        "phone",
        "bank_account",
        "id_number",
        "cost",
        "毛利一",
        "gross_profit_one_cents",
        "gross_profit_two_cents",
        "gross_margin_one_pct",
        "gross_margin_rate",
        "total_impact_cents",
        "pending_confirmation_amount_cents",
        "ar_balance_cents",
        "payable_cents",
        "prepayment_cents",
        "ap_net_balance_cents",
        "working_capital_cents",
        "supplier_name",
        "supplier_code",
        "total_fee_cents",
        "product_name",
        "customer_name",
        "store_name",
        "store_real_name",
        "rep_user_id",
        "rep_name",
        "warehouse_name",
        "doc_no",
    }
)

# 外发文本禁词硬防线（任何命中直接拒绝外发，Fail-Closed 走本地确定性模板）
_OUTBOUND_FORBIDDEN_WORDS_RE = re.compile(
    r"毛利|进价|成本价|单位成本|账面成本|底价|返利|倒挂|累计亏损|应收欠款|待确认要货"
    r"|应付账款|应付余额|预付厂家|预付款|经营资金占用|逾期应付"
)

# 岗位最终文本纵深扫雷（仅用于非 permission_denied 正常数据回答）
_SALES_TEXT_LEAK_RE = re.compile(
    r"已核毛利|毛利一|毛利二|前台毛利率|进价|单位成本|账面成本|库存估值|在库账面估值"
    r"|采购金额|价格倒挂|累计亏损|应收欠款|应收余额|费销比|期间总费用|单品费用投产"
    r"|应付账款|应付余额|应付毛额|预付厂家|经营资金占用|逾期应付"
)
_OPS_TEXT_LEAK_RE = re.compile(
    r"已核毛利|毛利一|毛利二|前台毛利率|进价|成本价|单位成本|账面成本|库存估值|在库账面估值"
    r"|采购金额|价格倒挂|累计亏损|应收欠款|应收余额|费销比|期间总费用|单品费用投产"
    r"|应付账款|应付余额|应付毛额|预付厂家|经营资金占用|逾期应付"
)
_SCM_TEXT_LEAK_RE = re.compile(
    r"已核毛利|毛利一|毛利二|前台毛利率|应收欠款|应收余额|费销比|期间总费用|单品费用投产"
)

# 润色校验词表与正则
_UP_WORDS: tuple[str, ...] = (
    "上涨",
    "上升",
    "增长",
    "增加",
    "提升",
    "提高",
    "扩大",
    "高于",
    "多卖",
    "正向",
    "拉动",
    "回升",
    "暴涨",
    "大涨",
    "飙升",
    "走高",
    "猛增",
    "翻倍",
    "正增长",
    "向好",
    "改善",
)
_DOWN_WORDS: tuple[str, ...] = (
    "下降",
    "下滑",
    "下跌",
    "减少",
    "降低",
    "缩水",
    "萎缩",
    "低于",
    "少卖",
    "负向",
    "拖累",
    "回落",
    "亏损",
    "暴跌",
    "大跌",
    "腰斩",
    "锐减",
    "惨淡",
    "滑坡",
    "走低",
    "骤降",
    "下挫",
    "负增长",
    "跌去",
    "恶化",
)
_FALSE_ALL_CLEAR_RE = re.compile(
    r"一切(?:正常|良好|向好|安好|顺利|平稳|无虞)|"
    r"(?:无需|不必|不用)(?:处理|干预|担忧|担心|操心|理会)|"
    r"(?:无|没有|未见|暂无|并无|零)(?:任何|明显|异常|重大)?(?:风险|预警|告警|异常|隐患|大碍)|"
    r"(?:无|没有|未见|暂无|并无)(?:任何|明显|重大)问题|"
    r"(?:风险|预警|告警|隐患|异常)(?:已|均已|全部)(?:解除|消除|清零|排除|消失)|"
    r"放心忽略|"
    r"(?:整体|全部|全都|所有|公司|生意|账本|经营|状况|总体|目前|当前|基本|运行|各项|完全|全盘|均|都很).{0,4}"
    r"(?:正常|良好|健康|向好|没有问题|无问题|没问题|无大碍|没大碍|可放心|不必担心|无需担心)|"
    r"全面(?:健康|向好|正常|良好)|非常(?:健康|良好)|完全(?:健康|正常)"
)
_QUOTED_ENTITY_RE = re.compile(r"(?:「[^」]+」|【[^】]+】|《[^》]+》)")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_YM_STRIP_RE = re.compile(r"(?<!\d)\d{4}-(?:0[1-9]|1[0-2])(?!-\d|\d)")
_CN_YEAR_RE = re.compile(r"(?<!\d)20\d{2}年")
_CN_MD_RE = re.compile(r"(?<!\d)\d{1,2}月\d{1,2}日")
_HTML_TAG_RE = re.compile(r"<[a-zA-Z/!][^>]*>")
_VAGUE_CN_APPROX_RE = re.compile(
    r"一半以上|半数以上|十几[家个单品箱瓶]|几十[家个单品箱瓶]|"
    r"上百[家个单品箱瓶]|数[千万百][家元万]|成倍|"
    r"千分之[零一二两三四五六七八九十百千万点\d.]+|"
    r"万分之[零一二两三四五六七八九十百千万点\d.]+|"
    r"翻(?:了)?(?:[一二两兩三四五六七八九十百\d]+)?(?:番|倍)|"
    r"(?:[一二两兩三四五六七八九十百\d.]+)\s*倍"
)
_CENTS_RAW_RE = re.compile(r"(?<!\d)(-?\d[\d,]*(?:\.\d+)?)\s*cents\b", re.IGNORECASE)
_EXPLICIT_REP_PREFIX_RE = re.compile(
    r"(?:业务员|销售员|销售代表|销售主管)\s*[:：]?\s*[「【]?"
    r"([\u4e00-\u9fff]{2,4}?)"
    r"[」】]?(?=$|[？?，,。！!\s]|的?(?:业绩|销量|销售额|开单|排名|表现|怎么样|如何))"
)
_EXPLICIT_REP_STOP_RE = re.compile(
    r"(?:^的|哪个|哪些|哪位|谁|最差|最好|垫底|倒数|业绩|销量|销售额|开单|排名|表现|"
    r"怎么|如何|多少|人效|团队|全部|所有|情况|问题|名单|数据|对比|比较|平均|人均|各位|"
    r"每位|每个|大家|整体|全体|昨天|昨日|今天|今日|明天|明日|前天|当天|当日|今早|今晚|"
    r"近期|近日|本日|这周|最近|本月|上月|目前|现在|这段|前阵|日常)"
)
_TIME_WORD_RE = re.compile(
    r"(?:今天|今日|昨天|昨日|明天|明日|前天|当天|当日|今早|今晚|上午|下午|晚上|周末|日常|"
    r"近期|近日|本日|这周|本周|上周|下周|本月|上月|下月|当月|个月|季度|半年|今年|去年|前年|"
    r"近一|近两|近三|近六|近半|"
    r"全年|同期|最近|目前|现在|这段|前阵|以前|过去|平时|平常|每天|每日|每周|每月|历史|"
    r"年初|年中|年底|月初|月中|月底)"
)
_GENERIC_STORE_PREFIX_RE = re.compile(
    r"^(?:请问|帮我查一下|帮我查|查一下|看看|为什么|为啥|怎么|为何|哪些|哪个|哪家|"
    r"所有|全部|这些|那些|最近|目前|现在|关于|针对|对于|排查|诊断|分析)+"
)
_STORE_SUFFIX_RE = re.compile(
    r"(超市|便利店|商行|批发部|百货|杂货店|小卖部|烟酒店|大药房)$"
)
_STORE_MORPHOLOGY_RE = re.compile(
    r"(?:店|超市|商行|批发|百货|杂货|小卖部|烟酒|药房|市场|食杂|生鲜|便利|卖场|商超)"
)
_GENERIC_STORE_TERMS = frozenset(
    {
        "重点门店", "重点老店", "沉默门店", "活跃门店", "核心门店", "老店", "新店",
        "门店", "全部门店", "所有门店", "哪些门店", "哪家门店", "大客户", "重要客户",
        "目标客户", "小店", "大店", "超级市场", "超市", "便利店", "夫妻店", "零售店",
        "终端店", "小卖部", "烟酒店", "批发部", "杂货店", "百货", "商超", "连锁店",
        "社区店", "街边店", "大卖场", "商行",
    }
)
_GENERIC_STORE_STEM_RE = re.compile(
    r"^(?:小|大|老|新|好|多|连锁|社区|夫妻|终端|重点|普通|一般|传统|现代|街边|校园|"
    r"乡镇|农村|周边|附近|当地|本地|城里|城郊|中型|小型|大型|标准|精品|综合|生鲜|"
    r"日用|食品|副食|零食|酒水|烟酒|单体|直营|加盟|标超|大卖场|超级|微型|一些|很多|"
    r"部分|不少|某些|个别|其他|别的)+$"
)
_NON_PERSON_SUBSTR_RE = re.compile(
    r"(?:今天|今日|昨天|昨日|明天|明日|前天|当天|当日|今早|今晚|近期|近日|本日|这周|日常|这段|前阵|"
    r"个月|季度|半年|本周|上周|下周|本月|上月|下月|当月|今年|去年|前年|同期|同比|环比|"
    r"一月|二月|三月|四月|五月|六月|七月|八月|九月|十月|十一月|十二月|月份|近一|近两|近三|近六|近半|"
    r"月初|月中|月底|年初|年中|年底|老店|新店|大店|大户|重点|门店|客户|商品|单品|品类|品牌|"
    r"厂家|厂商|渠道|片区|区域|大区|线路|团队|公司|全司|本司|整体|全盘|仓库|库存|生意|市场|"
    r"财务|运营|老板|业务员|销售员|全部|所有|每个|各个|哪个|哪些|畅销|滞销|爆品|核心|主力)"
)
_PERIOD_SCOPED_INTENTS = frozenset(
    {
        "overview",
        "margin_waterfall",
        "business_health_diagnosis",
        "attribution",
        "top_products_customers",
        "expenses",
        "efficiency",
        "fulfillment",
        "weekly",
    }
)
_FW_NUM_TRANS = str.maketrans("０１２３４５６７８９．－−–—％", "0123456789.----%")
_NUM_TOKEN_RE = re.compile(
    r"(?P<sign>[+-])?\s*(?:¥|￥)?\s*(?P<num>\d+(?:,\d{3})*(?:\.\d+)?)"
    r"\s*(?P<unit>亿元|万元|亿|万|%|元)?"
)
_POLISH_MONEY_TOL = Decimal("0.01")
_POLISH_PCT_TOL = Decimal("0.05")
_ENTITY_PLACEHOLDER_RE = re.compile(r"⟦(?:C|P|S|D|W|U|DOC|TEL|ID|ACCT|MAIL|E)\d+⟧")

# ── 限流与并发守卫（防 Starlette 线程池耗尽与外部模型刷费）────────────────────
_ADVISOR_USER_RATE_LIMIT = 10
_ADVISOR_IP_RATE_LIMIT = 24
_ADVISOR_RATE_WINDOW_SECONDS = 60.0
_ADVISOR_GLOBAL_CONCURRENCY = 6
_ADVISOR_LLM_CONCURRENCY = 2

_GUARD_LOCK = threading.Lock()
_USER_RATE_BUCKETS: dict[tuple[str, str], deque[float]] = {}
_IP_RATE_BUCKETS: dict[str, deque[float]] = {}
_ACTIVE_USERS: set[tuple[str, str]] = set()
_ACTIVE_TOTAL = 0
_LLM_SEMAPHORE = threading.BoundedSemaphore(_ADVISOR_LLM_CONCURRENCY)


class AdvisorRateLimitError(RuntimeError):
    """触发对话频控或并发上限（路由层映射为 HTTP 429）。"""

    def __init__(self, message: str, *, retry_after_seconds: int = 5) -> None:
        super().__init__(message)
        self.retry_after_seconds = max(1, int(retry_after_seconds))


def reset_advisor_rate_limits() -> None:
    """重置内存级频控桶（供自动化测试独立场景初始化使用）。"""
    global _ACTIVE_TOTAL
    with _GUARD_LOCK:
        _USER_RATE_BUCKETS.clear()
        _IP_RATE_BUCKETS.clear()
        _ACTIVE_USERS.clear()
        _ACTIVE_TOTAL = 0


def _prune_and_check_bucket(
    buckets: dict[Any, deque[float]],
    key: Any,
    limit: int,
    now: float,
) -> int | None:
    q = buckets.get(key)
    cutoff = now - _ADVISOR_RATE_WINDOW_SECONDS
    if q is None:
        q = deque()
        buckets[key] = q
    while q and q[0] <= cutoff:
        q.popleft()
    if len(q) >= limit:
        wait = int(_ADVISOR_RATE_WINDOW_SECONDS - (now - q[0])) + 1
        return max(1, wait)
    return None


@contextmanager
def advisor_request_slot(
    tenant_id: str,
    user_id: str,
    client_ip: str,
    *,
    user_limit: int = _ADVISOR_USER_RATE_LIMIT,
    ip_limit: int = _ADVISOR_IP_RATE_LIMIT,
) -> Iterator[None]:
    """同步请求并发槽 + 用户/IP 滑动窗口频控（任一触发立即抛 AdvisorRateLimitError -> 429）。"""
    global _ACTIVE_TOTAL
    user_key = (tenant_id, user_id)
    ip_key = (client_ip or "unknown").strip() or "unknown"
    now = time.monotonic()

    with _GUARD_LOCK:
        if user_key in _ACTIVE_USERS:
            raise AdvisorRateLimitError(
                "你上一条参谋提问仍在计算中，请稍候片刻再发。",
                retry_after_seconds=2,
            )
        if _ACTIVE_TOTAL >= _ADVISOR_GLOBAL_CONCURRENCY:
            raise AdvisorRateLimitError(
                "当前参谋提问人数较多，请几秒后重试。",
                retry_after_seconds=3,
            )
        u_wait = _prune_and_check_bucket(_USER_RATE_BUCKETS, user_key, user_limit, now)
        if u_wait is not None:
            raise AdvisorRateLimitError(
                f"提问过于频繁，请在 {u_wait} 秒后再试。",
                retry_after_seconds=u_wait,
            )
        ip_wait = _prune_and_check_bucket(_IP_RATE_BUCKETS, ip_key, ip_limit, now)
        if ip_wait is not None:
            raise AdvisorRateLimitError(
                f"当前网络请求过于频繁，请在 {ip_wait} 秒后再试。",
                retry_after_seconds=ip_wait,
            )
        _USER_RATE_BUCKETS[user_key].append(now)
        _IP_RATE_BUCKETS[ip_key].append(now)
        _ACTIVE_USERS.add(user_key)
        _ACTIVE_TOTAL += 1
        # 防止极端扫描导致桶字典无限增长
        if len(_IP_RATE_BUCKETS) > 1024:
            stale_ips = [
                k for k, dq in _IP_RATE_BUCKETS.items()
                if not dq or dq[-1] <= now - _ADVISOR_RATE_WINDOW_SECONDS
            ]
            for sk in stale_ips:
                _IP_RATE_BUCKETS.pop(sk, None)
    try:
        yield
    finally:
        with _GUARD_LOCK:
            _ACTIVE_USERS.discard(user_key)
            _ACTIVE_TOTAL = max(0, _ACTIVE_TOTAL - 1)


_ROLE_LABELS: dict[str, str] = {
    "boss": "老板全局",
    "admin": "系统管理员",
    "finance": "财务主管",
    "ops": "运营经理",
    "scm": "仓配采购",
    "sales": "一线业务员",
}

_INTENT_LABELS: dict[str, str] = {
    "overview": "这段时间生意全貌",
    "alerts": "现在最要紧的风险",
    "margin_waterfall": "赚了多少毛利、差在哪",
    "attribution": "生意为什么涨跌",
    "top_products_customers": "畅销品与停购老店",
    "inventory_expiry": "库存与快过期的货",
    "today_actions": "今天先办哪几件事",
    "safety_floor": "资金风险与账本体检",
    "efficiency": "业务团队业绩排行",
    "fulfillment": "发货履约与仓库盘点",
    "expenses": "客户欠款与费用明细",
    "working_capital": "应收账龄、应付到期与经营资金占用",
    "weekly": "最近几周走势",
    "growth_meta_diagnosis": "老店停购与业务排查",
    "business_health_diagnosis": "公司经营全盘体检",
    "help": "使用指南与 ERP 接入",
}

_WATERFALL_DIM_ZH: dict[str, str] = {
    "brand_x_channel": "按品牌和渠道",
    "category_x_channel": "按品类和渠道",
    "category_x_region": "按品类和片区",
}

_WATERFALL_LOCK_ZH: dict[str, str] = {
    "locked_overlapping_periods": "对比的两个月份有重叠",
    "locked_invalid_line_data": "账本里有异常订单明细，需先核清原单",
    "locked_incomplete_data_coverage": (
        "上月或本月有部分日期的账本还没同步完整，先不算以免算偏"
    ),
    "locked_negative_sales_bucket": "部分分类当月退货大于销售，需先核清退货单",
    "locked_zero_sales_nonzero_margin_bucket": "有零销售但带毛利变动的记录，需先核对成本单",
    "locked_empty_period": "上月或本月缺少可对比的已确认销售订单",
    "locked_zero_price_missing_cost": "部分赠品或零元单的交易成本待核",
    "locked_insufficient_cost_coverage": "已核交易成本覆盖不足，暂缓比较毛利",
    "locked_unlinked_reversal": "有未关联原单的红冲退货单，需先对账核清",
    "locked_cross_period_reversal": "有跨月红冲退货单，需先核清归属月份",
    "locked_identity_check_failed": "分项加总未能严丝合缝对平，按财务底线先不算",
}

_SAFETY_INV_ZH: dict[str, str] = {
    "sf_01_ar_overdue_or_credit_breach": "超期欠款/超授信",
    "sf_02_payment_vs_ar_gap": "收款与欠款未对平",
    "sf_03_large_negative_stock": "大额负库存",
    "sf_04_large_return_or_reversal": "大额退货/跨月红冲",
    "sf_05_expired_policy_in_use": "过期价格政策仍在用",
    "sf_06_verified_cost_inversion_and_near_expiry": "卖亏本或临期风险",
}

_DIRTY_CHECK_ZH: dict[str, str] = {
    "md_01_pack_conversion_missing": "箱瓶换算缺失",
    "md_02_multi_sku_single_barcode": "一码多品",
    "md_03_unit_price_3x_mismatch": "单价异常波动",
    "md_04_spec_family_unmerged": "同品规格未归并",
    "md_05_terminated_rep_orphan_customer": "离职业务员孤儿客户",
    "md_06_duplicate_customer_candidate": "疑似重复客户",
    "md_07_missing_payment_term_or_role": "缺账期或客户类型",
    "md_08_expired_policy_still_transacting": "过期政策仍在成交",
}

_VALID_EXPLICIT_INTENTS: frozenset[str] = frozenset(_INTENT_LABELS.keys())

# 关键词意图加权匹配表（先匹配高特异词组，再匹配通用词）
_INTENT_RULES: tuple[tuple[str, tuple[tuple[str, int], ...]], ...] = (
    (
        "help",
        (
            ("怎么接", 5),
            ("接入", 4),
            ("workbuddy", 6),
            ("mcp", 6),
            ("cursor", 5),
            ("claude", 4),
            ("导入", 4),
            ("导表", 5),
            ("只读密钥", 6),
            ("你能做什么", 6),
            ("能干什么", 6),
            ("怎么用", 5),
            ("帮助", 4),
            ("使用指南", 6),
            ("erp", 4),
        ),
    ),
    (
        "growth_meta_diagnosis",
        (
            ("四层元思考", 12),
            ("增长机制诊断", 12),
            ("按机制找连接", 12),
            ("主动控供", 12),
            ("主动降低销售供给", 12),
            ("不敢拜访", 10),
            ("坏账追责", 10),
            ("交接断档", 10),
            ("换人断档", 10),
            ("假流失", 11),
            ("超期未下单", 10),
            ("复购断档", 10),
            ("老店停购", 10),
            ("可卖未卖", 11),
            ("组合空白", 10),
            ("有货没卖动", 11),
            ("有货但没卖动", 11),
            ("赊销虚假繁荣", 12),
            ("压货透支", 11),
            ("双路径拍板", 11),
            ("保现金还是放货", 11),
            ("保现金还是冲量", 11),
            ("为什么不拿货", 11),
            ("不拿货", 10),
            ("不敢供货", 11),
            ("账期卡住", 10),
        ),
    ),
    (
        "business_health_diagnosis",
        (
            ("为什么不赚钱", 14),
            ("为啥不赚钱", 14),
            ("怎么不赚钱", 14),
            ("不赚钱", 10),
            ("全面诊断", 13),
            ("全盘诊断", 13),
            ("系统诊断", 13),
            ("经营诊断", 13),
            ("经营体检", 13),
            ("全面体检", 12),
            ("问题出在哪", 12),
            ("出了什么问题", 12),
            ("哪里在漏钱", 12),
            ("利润去哪了", 12),
            ("经营症结", 12),
            ("经营问题", 10),
            ("主要的问题", 10),
            ("主要问题", 9),
            ("漏钱", 9),
            ("公司经营", 6),
            ("诊断一下", 6),
            ("把把脉", 6),
        ),
    ),
    (
        "margin_waterfall",
        (
            ("毛利瀑布", 8),
            ("三因子", 8),
            ("毛利率", 6),
            ("毛利", 5),
            ("利润", 5),
            ("赚了多少", 6),
            ("赚钱", 4),
            ("价格倒挂", 6),
            ("倒挂", 5),
            ("亏钱", 5),
            ("亏损", 5),
        ),
    ),
    (
        "alerts",
        (
            ("高危预警", 8),
            ("最要紧的风险", 9),
            ("经营预警", 8),
            ("预警雷达", 8),
            ("出血点", 7),
            ("掉单预警", 7),
            ("卖亏本", 6),
            ("预警", 6),
            ("警报", 6),
            ("报警", 5),
            ("高危", 5),
            ("异常", 4),
            ("风险", 4),
            ("隐患", 5),
            ("掉单", 4),
        ),
    ),
    (
        "attribution",
        (
            ("波动归因", 8),
            ("营收归因", 8),
            ("为什么涨跌", 9),
            ("多卖还是少卖", 8),
            ("为什么涨", 7),
            ("为什么跌", 7),
            ("为什么降", 7),
            ("为什么升", 7),
            ("为什么少", 6),
            ("涨跌", 6),
            ("归因", 6),
            ("波动", 5),
            ("环比", 4),
            ("对比上月", 6),
            ("和上月比", 6),
        ),
    ),
    (
        "today_actions",
        (
            ("今日要办", 8),
            ("今天要办", 8),
            ("先办哪几件", 9),
            ("先办什么", 8),
            ("要办", 7),
            ("今天干什么", 8),
            ("今天做什么", 8),
            ("今日待办", 8),
            ("今日决策", 7),
            ("待办", 6),
            ("早会", 5),
            ("先处理什么", 7),
            ("先干什么", 7),
            ("行动闭环", 6),
        ),
    ),
    (
        "inventory_expiry",
        (
            ("临期清库", 8),
            ("快过期", 9),
            ("卖不完", 7),
            ("过期死货", 8),
            ("临期", 7),
            ("死货", 7),
            ("过期", 6),
            ("效期", 6),
            ("库存", 6),
            ("积压", 6),
            ("缺货", 6),
            ("断货", 6),
            ("清库", 6),
            ("采购", 5),
            ("补货", 5),
            ("仓库", 4),
        ),
    ),
    (
        "working_capital",
        (
            ("经营资金占用", 14),
            ("资金占用", 12),
            ("应收账龄", 12),
            ("账龄分档", 12),
            ("账龄", 10),
            ("应付账款", 12),
            ("应付到期", 12),
            ("本周到期应付", 13),
            ("逾期应付", 12),
            ("供应商应付", 12),
            ("预付厂家", 12),
            ("预付款", 9),
            ("应付余额", 11),
            ("91天以上", 11),
            ("90天以上", 11),
        ),
    ),
    (
        "expenses",
        (
            ("应收账款", 8),
            ("客户欠款", 8),
            ("费用投产", 8),
            ("花了多少", 7),
            ("应收", 6),
            ("欠款", 6),
            ("回款", 6),
            ("收款", 5),
            ("账款", 6),
            ("挂账", 6),
            ("赊账", 6),
            ("欠账", 6),
            ("压款", 6),
            ("费用", 6),
            ("返利", 6),
            ("roi", 6),
            ("投产", 5),
            ("结算单", 6),
            ("银行回单", 6),
        ),
    ),
    (
        "safety_floor",
        (
            ("资金安全带", 9),
            ("主数据脏点", 9),
            ("数据健康", 7),
            ("数据体检", 7),
            ("安全带", 7),
            ("脏数据", 7),
            ("脏点", 7),
            ("体检", 5),
            ("对账", 5),
            ("挂起", 6),
            ("本体", 5),
            ("缺报表", 6),
        ),
    ),
    (
        "fulfillment",
        (
            ("发货时效", 8),
            ("仓配履约", 8),
            ("盘点差异", 8),
            ("仓配", 6),
            ("履约", 6),
            ("发货", 6),
            ("签收", 6),
            ("时效", 6),
            ("盘点", 6),
            ("短缺", 6),
            ("缺发", 6),
            ("出库", 5),
            ("配送", 5),
        ),
    ),
    (
        "efficiency",
        (
            ("业务员排行", 8),
            ("团队人效", 8),
            ("业务员", 7),
            ("人效", 7),
            ("销售员", 7),
            ("开单人", 7),
            ("团队", 5),
            ("员工业绩", 7),
            ("谁卖得最好", 7),
        ),
    ),
    (
        "top_products_customers",
        (
            ("畅销品", 8),
            ("滞销品", 8),
            ("热销商品", 8),
            ("沉默门店", 8),
            ("流失门店", 8),
            ("机会门店", 8),
            ("铺货机会", 8),
            ("大客户", 6),
            ("畅销", 6),
            ("热销", 6),
            ("滞销", 6),
            ("爆品", 6),
            ("单品", 5),
            ("商品", 5),
            ("sku", 5),
            ("沉默", 6),
            ("流失", 5),
            ("铺货", 5),
            ("门店", 4),
            ("客户", 4),
            ("线路", 4),
            ("区域", 4),
        ),
    ),
    (
        "weekly",
        (
            ("周度趋势", 8),
            ("周报", 7),
            ("每周", 6),
            ("近几周", 7),
            ("走势", 6),
            ("趋势", 5),
            ("本周", 5),
        ),
    ),
    (
        "overview",
        (
            ("经营全貌", 8),
            ("经营总览", 8),
            ("生意怎么样", 7),
            ("卖了多少", 7),
            ("销售额", 6),
            ("净销售", 6),
            ("营收", 5),
            ("总览", 6),
            ("全貌", 6),
            ("晨报", 6),
            ("概况", 5),
            ("业绩", 5),
            ("总结", 4),
        ),
    ),
)


@dataclass(frozen=True)
class AdvisorPolishContext:
    """二段式可选 LLM 润色载荷（仅含脱敏后的白名单事实与文本，严禁携带未脱敏真名或毛利）。"""

    eligible: bool
    intent: str
    redacted_question: str
    polish_base_reply: str
    local_reply_suffix: str
    safe_tool_rows: list[dict[str, Any]]
    pure_on_premise: bool
    pseudonymizer: StorePseudonymizer | None = None
    egress_block_notice: str = ""
    diagnosis_snapshot_candidate: tuple[Any, date] | None = None


def classify_advisor_intent_with_score(
    message: str, explicit_intent: str | None = None
) -> tuple[str, int]:
    """确定性意图分类（返回最佳意图与得分）：显式意图优先，其次按关键词权重打分。"""
    if explicit_intent:
        cleaned = explicit_intent.strip().lower()
        if cleaned in _VALID_EXPLICIT_INTENTS:
            return cleaned, 10_000

    text_low = message.strip().lower()
    if not text_low:
        return "overview", 0

    best_intent = "overview"
    best_score = 0
    for intent_key, rules in _INTENT_RULES:
        score = sum(weight for kw, weight in rules if kw in text_low)
        if score > best_score:
            best_score = score
            best_intent = intent_key
    return best_intent, best_score


def classify_advisor_intent(message: str, explicit_intent: str | None = None) -> str:
    """确定性意图分类：显式意图优先，其次按关键词权重打分，未命中归 overview。"""
    intent, _ = classify_advisor_intent_with_score(message, explicit_intent)
    return intent


def _to_decimal(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        dec = val if isinstance(val, Decimal) else Decimal(str(val))
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite():
        return None
    return dec


def _fmt_yuan(cents: Any) -> str:
    dec = _to_decimal(cents)
    if dec is None:
        return "待核"
    sign = "-" if dec < 0 else ""
    abs_yuan = (abs(dec) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{sign}¥{abs_yuan:,.2f}"


def _fmt_wan(cents: Any) -> str:
    dec = _to_decimal(cents)
    if dec is None:
        return "待核"
    yuan = dec / Decimal(100)
    if abs(yuan) >= Decimal(10_000):
        sign = "-" if yuan < 0 else ""
        abs_wan = (abs(yuan) / Decimal(10_000)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return f"{sign}{abs_wan:.2f}万"
    return _fmt_yuan(dec)


def _fmt_pct(pct: Any) -> str:
    dec = _to_decimal(pct)
    if dec is None:
        return "待核"
    q = dec.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return f"{q:.1f}%"


def _fmt_num(val: Any, suffix: str = "") -> str:
    dec = _to_decimal(val)
    if dec is None:
        return "待核"
    if dec == dec.to_integral_value():
        return f"{int(dec)}{suffix}"
    q = dec.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return f"{q:.1f}{suffix}"


def _fmt_int(val: Any, suffix: str = "") -> str:
    dec = _to_decimal(val)
    if dec is None:
        return "待核"
    return f"{int(dec.quantize(Decimal('1'), rounding=ROUND_HALF_UP))}{suffix}"


def _extract_doc_ref(detail_url: str | None) -> str | None:
    if not detail_url:
        return None
    m = _DOC_REF_RE.search(detail_url)
    if not m:
        return None
    return unquote(m.group(1))


def _doc_type_of(doc_ref: str) -> str:
    if ":" in doc_ref:
        return doc_ref.split(":", 1)[0]
    return "sales_order"


def _collect_doc_refs_from_alerts(
    alerts: list[dict[str, Any]], limit: int = 4
) -> list[AdvisorDocRef]:
    seen: set[str] = set()
    out: list[AdvisorDocRef] = []
    for item in alerts:
        ref = _extract_doc_ref(item.get("detail_url"))
        if not ref or ref in seen:
            continue
        seen.add(ref)
        doc_no = str(item.get("doc_no") or ref.split(":", 1)[-1])
        entity = str(item.get("entity_name") or "").strip()
        label = f"{doc_no}（{entity[:10]}）" if entity else doc_no
        out.append(AdvisorDocRef(label=label, doc_ref=ref, doc_type=_doc_type_of(ref)))
        if len(out) >= limit:
            break
    return out


def _role_suggestions(role: str, current_intent: str) -> list[AdvisorSuggestion]:
    """按岗位权限生成 4 条下一步可直接点击的提问芯片（绝不向无权岗位推荐越权问题）。"""
    can_fin = role in FINANCE_ROLES
    is_staff = role in STAFF_ROLE_SET

    pool: list[AdvisorSuggestion] = [
        AdvisorSuggestion(
            label="这段时间生意怎么样",
            prompt="这段时间生意怎么样？销售额、订单和铺货情况如何？",
            intent="overview",
        ),
        AdvisorSuggestion(
            label="最要紧的风险",
            prompt="现在最要紧的风险有哪些，哪几件要先处理？",
            intent="alerts",
        ),
        AdvisorSuggestion(
            label="生意为什么涨跌",
            prompt="这段时间生意相比上期为什么涨跌？一线核实到哪些原因？",
            intent="attribution",
        ),
        AdvisorSuggestion(
            label="今天先办哪几件事",
            prompt="今天先办哪几件事最要紧？",
            intent="today_actions",
        ),
        AdvisorSuggestion(
            label="畅销品与停购老店",
            prompt="最近哪些商品最好卖，哪些重点老店停购了需要回访？",
            intent="top_products_customers",
        ),
    ]
    if can_fin:
        pool.insert(
            2,
            AdvisorSuggestion(
                label="赚了多少毛利",
                prompt="这段时间赚了多少毛利、毛利率怎么样？对比上月差在哪？",
                intent="margin_waterfall",
            ),
        )
        pool.append(
            AdvisorSuggestion(
                label="看欠款和费用",
                prompt="现在客户欠款、回款和费用花了多少？",
                intent="expenses",
            )
        )
    if is_staff:
        pool.append(
            AdvisorSuggestion(
                label="查快过期的货",
                prompt="仓库里有哪些快过期卖不完的货和过期死货需要立刻处理？",
                intent="inventory_expiry",
            )
        )
        pool.append(
            AdvisorSuggestion(
                label="业务团队排行",
                prompt="业务员团队最近业绩和开单率排行怎么样？",
                intent="efficiency",
            )
        )
        pool.append(
            AdvisorSuggestion(
                label="账本健康体检",
                prompt="帮我查一下资金风险和账本数据有没有错漏。",
                intent="safety_floor",
            )
        )
    else:
        pool.append(
            AdvisorSuggestion(
                label="查可卖库存",
                prompt="帮我看看现在商品可卖库存和缺货提醒。",
                intent="inventory_expiry",
            )
        )
        pool.append(
            AdvisorSuggestion(
                label="最近几周走势",
                prompt="我负责的片区最近几周销售走势怎么样？",
                intent="weekly",
            )
        )

    filtered = [s for s in pool if s.intent != current_intent]
    return filtered[:4]


def _infer_posture_from_message(message: str) -> BusinessPosture:
    msg = message.strip()
    if any(k in msg for k in ("防守优先", "保现金优先", "偏防守", "防守姿态")):
        return "defensive"
    if any(k in msg for k in ("进攻优先", "冲量优先", "偏进攻", "进攻姿态")):
        return "offensive"
    if any(k in msg for k in ("均衡", "平衡姿态")):
        return "balanced"
    return "unspecified"


def _humanize_cents_text(raw: str) -> str:
    """将安全带等文本中的英文裸分（如 `1120000 cents`）转换为人民币 `¥11,200.00`。"""
    return _CENTS_RAW_RE.sub(
        lambda m: _fmt_yuan(m.group(1).replace(",", "")),
        str(raw or ""),
    )


def _strip_invisible_cf(text: str) -> str:
    """剥离全部 Unicode 格式控制符（Cf）与变体选择符，防止拆分数字绕过。"""
    return "".join(
        ch
        for ch in text
        if unicodedata.category(ch) != "Cf" and not ("\ufe00" <= ch <= "\ufe0f")
    )


def _cross_period_prefix(message: str, period_span: str) -> str:
    msg = str(message or "")
    has_explicit_hist = bool(
        re.search(
            r"去年同期|去年|前年|今年一共|全年|几月和几月|\d{1,2}月和\d{1,2}月",
            msg,
        )
    )
    has_non_cmp_last_month = bool(
        re.search(r"上个月|上月", msg)
        and not re.search(
            r"(?:对比|比较|相比|较|比)上个?月|(?:和|与|跟)上个?月(?:比|对比|相比)",
            msg,
        )
    )
    if has_explicit_hist or has_non_cmp_last_month:
        return (
            f"【区间提示】以下数据仍按顶部当前区间（{period_span}）核算，"
            "尚未自动切到你问的历史/跨期时间；如需查该时段请先在顶部切换日期。\n"
        )
    return ""


ADVISOR_DATE_RE = re.compile(
    r"(?:(\d{4})年)?(\d{1,2})月(?:(\d{1,2})[日号])?"
    r"|(?<![A-Za-z0-9])(\d{4})[-/](\d{1,2})(?:[-/](\d{1,2}))?(?![0-9])"
    r"|昨[日天]|今[日天]|前天|上周|上星期|本周|这周|上个?月|本月|这个月|近(\d{1,3})天"
)


def match_advisor_products(
    session: Session, tenant_id: str, message: str
) -> tuple[list[str], set[str]]:
    """在可见商品中按名称或编码匹配。时间不参与匹配，纯数字编码须整段命中。"""
    product_text = ADVISOR_DATE_RE.sub(" ", message)
    numbers = set(re.findall(r"(?<![A-Za-z0-9])\d+(?![A-Za-z0-9])", product_text))
    rows = session.execute(
        text("""
            SELECT sku, name, base_category FROM std_products
            WHERE tenant_id=:tenant AND (
                (length(base_category) >= 2 AND position(lower(base_category) IN lower(:msg)) > 0)
                OR (length(sku) >= 2 AND position(lower(sku) IN lower(:msg)) > 0)
                OR (length(name) >= 2 AND position(lower(name) IN lower(:msg)) > 0)
                OR (
                    length(
                        split_part(
                            regexp_replace(trim(coalesce(name, '')), '[[:space:]　]+', ' ', 'g'),
                            ' ',
                            1
                        )
                    ) >= 2
                    AND position(
                        lower(
                            split_part(
                                regexp_replace(
                                    trim(coalesce(name, '')), '[[:space:]　]+', ' ', 'g'
                                ),
                                ' ',
                                1
                            )
                        ) IN lower(:msg)
                    ) > 0
                )
            )
        """),
        {"tenant": tenant_id, "msg": product_text},
    ).all()
    matches: dict[str, int] = {}
    categories: set[str] = set()
    product_text_lower = product_text.lower()
    for sku, name, category in rows:
        name_str = str(name or "").strip()
        base_nm = (
            name_str.split()[0]
            if name_str and (" " in name_str or "\u3000" in name_str)
            else ""
        )
        candidates = [(str(sku), True), (name_str, False)]
        if len(base_nm) >= 2 and base_nm != category:
            candidates.append((base_nm, False))
        for label, is_sku_tok in candidates:
            if not label or len(label) < 2:
                continue
            if label.isdecimal():
                hit = label in numbers
            elif is_sku_tok and label.isascii():
                hit = (
                    re.search(
                        rf"(?<![A-Za-z0-9]){re.escape(label)}(?![A-Za-z0-9])",
                        product_text,
                        re.IGNORECASE,
                    )
                    is not None
                )
            else:
                hit = label.lower() in product_text_lower
            if hit:
                matches[sku] = max(matches.get(sku, 0), len(label))
        if category and len(category) >= 2:
            cat_hit = (
                category in numbers
                if category.isdecimal()
                else category.lower() in product_text_lower
            )
            if cat_hit:
                categories.add(category)
    # 门店诊断沿用最长匹配规则；全盘问数在多个候选时先向用户澄清。
    return sorted(matches, key=lambda sku: (-matches[sku], sku)), categories


def match_advisor_stores(
    session: Session, tenant_id: str, message: str
) -> list[tuple[str, str]]:
    """在当前 RLS 可见客户/门店中按名称或外码匹配，纯数字外码须整段命中，去重子串后返回。"""
    clean_text = ADVISOR_DATE_RE.sub(" ", message)
    numbers = set(re.findall(r"(?<![A-Za-z0-9])\d+(?![A-Za-z0-9])", clean_text))
    rows = session.execute(
        text(
            """
            SELECT DISTINCT v.canonical_key, v.name, v.external_code,
                   GREATEST(
                       CASE WHEN LENGTH(TRIM(COALESCE(v.name, ''))) >= 2
                             AND POSITION(TRIM(v.name) IN :msg) > 0
                            THEN LENGTH(TRIM(v.name)) ELSE 0 END,
                       CASE WHEN LENGTH(REPLACE(TRIM(COALESCE(v.name, '')), '·', '')) >= 2
                             AND POSITION(REPLACE(TRIM(COALESCE(v.name, '')), '·', '') IN :msg) > 0
                            THEN LENGTH(REPLACE(TRIM(COALESCE(v.name, '')), '·', '')) ELSE 0 END,
                       CASE WHEN POSITION('·' IN TRIM(COALESCE(v.name, ''))) > 0
                             AND LENGTH(TRIM(SPLIT_PART(TRIM(v.name), '·', 2))) >= 2
                             AND POSITION(TRIM(SPLIT_PART(TRIM(v.name), '·', 2)) IN :msg) > 0
                            THEN LENGTH(TRIM(SPLIT_PART(TRIM(v.name), '·', 2))) ELSE 0 END,
                       CASE WHEN LENGTH(TRIM(COALESCE(v.external_code, ''))) >= 2
                             AND POSITION(LOWER(TRIM(v.external_code)) IN LOWER(:msg)) > 0
                            THEN LENGTH(TRIM(v.external_code)) ELSE 0 END
                   ) AS mlen
            FROM v_canonical_customers v
            WHERE v.tenant_id = :t
              AND (
                  (LENGTH(TRIM(COALESCE(v.name, ''))) >= 2
                   AND POSITION(TRIM(v.name) IN :msg) > 0)
                  OR (LENGTH(REPLACE(TRIM(COALESCE(v.name, '')), '·', '')) >= 2
                      AND POSITION(REPLACE(TRIM(COALESCE(v.name, '')), '·', '') IN :msg) > 0)
                  OR (POSITION('·' IN TRIM(COALESCE(v.name, ''))) > 0
                      AND LENGTH(TRIM(SPLIT_PART(TRIM(v.name), '·', 2))) >= 2
                      AND POSITION(TRIM(SPLIT_PART(TRIM(v.name), '·', 2)) IN :msg) > 0)
                  OR (LENGTH(TRIM(COALESCE(v.external_code, ''))) >= 2
                      AND POSITION(LOWER(TRIM(v.external_code)) IN LOWER(:msg)) > 0)
              )
            ORDER BY mlen DESC, v.name ASC
            """
        ),
        {"t": tenant_id, "msg": clean_text},
    ).all()
    picked: list[tuple[str, str]] = []
    seen_names: list[str] = []
    for ck, nm, ext_code, _mlen in rows:
        ck_s = str(ck or "").strip()
        nm_s = str(nm or "").strip()
        ext_s = str(ext_code or "").strip()
        if not ck_s or not nm_s:
            continue
        name_hits = [
            cand
            for cand in (
                nm_s,
                nm_s.replace("·", ""),
                nm_s.split("·", 1)[1].strip() if "·" in nm_s else "",
            )
            if len(cand) >= 2 and cand in (numbers if cand.isdecimal() else clean_text)
        ]
        if len(ext_s) < 2:
            ext_hit = False
        elif ext_s.isdecimal():
            ext_hit = ext_s in numbers
        elif ext_s.isascii():
            ext_hit = (
                re.search(
                    rf"(?<![A-Za-z0-9]){re.escape(ext_s)}(?![A-Za-z0-9])",
                    clean_text,
                    re.IGNORECASE,
                )
                is not None
            )
        else:
            ext_hit = ext_s.lower() in clean_text.lower()
        if not name_hits and not ext_hit:
            continue
        if any(nm_s != prev and nm_s in prev for prev in seen_names):
            continue
        if any(k == ck_s for k, _ in picked):
            continue
        picked.append((ck_s, nm_s))
        seen_names.append(nm_s)
    return picked


def _resolve_advisor_diag_target(
    session: Session,
    tenant_id: str,
    message: str,
    *,
    as_of_date: date | None = None,
    previous_store: str | None = None,
) -> tuple[str | None, str | None, bool, str | None]:
    """在当前 RLS 会话内从提问中 SQL 下推全量匹配可见门店与 SKU；未点名时按提问场景抽样本店。"""
    eff_as_of = as_of_date or date.today()
    clean_text = ADVISOR_DATE_RE.sub(" ", message)
    numbers = set(re.findall(r"(?<![A-Za-z0-9])\d+(?![A-Za-z0-9])", clean_text))
    candidate_rows = (
        session.execute(
            text(
                """
                SELECT v.canonical_key,
                       v.name,
                       v.external_code,
                       GREATEST(
                           CASE WHEN LENGTH(TRIM(COALESCE(v.name, ''))) >= 2
                                 AND POSITION(TRIM(v.name) IN :msg) > 0
                                THEN LENGTH(TRIM(v.name)) ELSE 0 END,
                           CASE WHEN LENGTH(REPLACE(TRIM(COALESCE(v.name, '')), '·', '')) >= 2
                                 AND POSITION(
                                     REPLACE(TRIM(COALESCE(v.name, '')), '·', '') IN :msg
                                 ) > 0
                                THEN LENGTH(REPLACE(TRIM(COALESCE(v.name, '')), '·', ''))
                                ELSE 0 END,
                           CASE WHEN POSITION('·' IN TRIM(COALESCE(v.name, ''))) > 0
                                 AND LENGTH(TRIM(SPLIT_PART(TRIM(v.name), '·', 2))) >= 2
                                 AND POSITION(
                                     TRIM(SPLIT_PART(TRIM(v.name), '·', 2)) IN :msg
                                 ) > 0
                                THEN LENGTH(TRIM(SPLIT_PART(TRIM(v.name), '·', 2))) ELSE 0 END,
                           CASE WHEN LENGTH(TRIM(COALESCE(v.external_code, ''))) >= 2
                                 AND POSITION(TRIM(v.external_code) IN :msg) > 0
                                THEN LENGTH(TRIM(v.external_code)) ELSE 0 END,
                           CASE WHEN LENGTH(TRIM(COALESCE(v.canonical_key, ''))) >= 2
                                 AND POSITION(TRIM(v.canonical_key) IN :msg) > 0
                                THEN LENGTH(TRIM(v.canonical_key)) ELSE 0 END
                       ) AS match_len
                FROM v_canonical_customers v
                WHERE v.tenant_id = :t
                  AND (
                      current_setting('app.role', true) IN ('boss','finance','ops','scm','admin')
                      OR EXISTS (
                          SELECT 1 FROM std_assignments a
                          WHERE a.tenant_id = v.tenant_id
                            AND a.customer_id = v.customer_id
                            AND TRIM(a.rep_user_id) = TRIM(current_setting('app.user_id', true))
                            AND (a.valid_from IS NULL OR a.valid_from <= CAST(:aod AS date))
                            AND (a.valid_to IS NULL OR a.valid_to >= CAST(:aod AS date))
                      )
                  )
                  AND (
                      v.canonical_key = CAST(:previous AS text)
                      OR (LENGTH(TRIM(COALESCE(v.name, ''))) >= 2
                       AND POSITION(TRIM(v.name) IN :msg) > 0)
                      OR (LENGTH(REPLACE(TRIM(COALESCE(v.name, '')), '·', '')) >= 2
                       AND POSITION(REPLACE(TRIM(COALESCE(v.name, '')), '·', '') IN :msg) > 0)
                      OR (POSITION('·' IN TRIM(COALESCE(v.name, ''))) > 0
                       AND LENGTH(TRIM(SPLIT_PART(TRIM(v.name), '·', 2))) >= 2
                       AND POSITION(TRIM(SPLIT_PART(TRIM(v.name), '·', 2)) IN :msg) > 0)
                      OR (LENGTH(TRIM(COALESCE(v.external_code, ''))) >= 2
                          AND POSITION(TRIM(v.external_code) IN :msg) > 0)
                      OR (LENGTH(TRIM(COALESCE(v.canonical_key, ''))) >= 2
                          AND POSITION(TRIM(v.canonical_key) IN :msg) > 0)
                  )
                ORDER BY match_len DESC, v.customer_id ASC
                LIMIT 200
                """
            ),
            {"t": tenant_id, "aod": eff_as_of, "msg": clean_text, "previous": previous_store},
        )
        .mappings()
        .all()
    )
    exact_row = None
    for cand_r in candidate_rows:
        ck_c = str(cand_r["canonical_key"] or "").strip()
        nm_c = str(cand_r["name"] or "").strip()
        ext_c = str(cand_r["external_code"] or "").strip()
        if previous_store and ck_c == previous_store:
            exact_row = cand_r
            break
        hit_labels = [
            s
            for s in (
                nm_c,
                nm_c.replace("·", ""),
                nm_c.split("·", 1)[1].strip() if "·" in nm_c else "",
                ext_c,
                ck_c,
            )
            if len(s) >= 2 and s in (numbers if s.isdecimal() else clean_text)
        ]
        if hit_labels:
            exact_row = cand_r
            break
    matched_ck: str | None = None
    matched_nm: str | None = None
    explicit = False
    if exact_row is not None:
        matched_ck = str(exact_row["canonical_key"] or "")
        matched_nm = str(exact_row["name"] or matched_ck)
        explicit = True
    elif previous_store:
        return None, None, False, None
    else:
        any_visible = (
            session.execute(
                text(
                    """
                    SELECT v.canonical_key, v.name
                    FROM v_canonical_customers v
                    WHERE v.tenant_id = :t
                      AND (
                          current_setting('app.role', true)
                              IN ('boss','finance','ops','scm','admin')
                          OR EXISTS (
                              SELECT 1 FROM std_assignments a
                              WHERE a.tenant_id = v.tenant_id
                                AND a.customer_id = v.customer_id
                                AND TRIM(a.rep_user_id)
                                    = TRIM(current_setting('app.user_id', true))
                                AND (a.valid_from IS NULL OR a.valid_from <= CAST(:aod AS date))
                                AND (a.valid_to IS NULL OR a.valid_to >= CAST(:aod AS date))
                          )
                      )
                    ORDER BY v.canonical_key, v.customer_id ASC
                    LIMIT 1
                    """
                ),
                {"t": tenant_id, "aod": eff_as_of},
            )
            .mappings()
            .first()
        )
        if any_visible is not None:
            wants_stale = any(
                k in message for k in ("停购", "不拿货", "流失", "断档", "控供", "未下单", "掉单")
            )
            picked = None
            if wants_stale and as_of_date is not None:
                stale_cut = as_of_date - timedelta(days=14)
                picked = (
                    session.execute(
                        text(
                            """
                            SELECT v.canonical_key, v.name
                            FROM std_sales_orders o
                            JOIN v_canonical_customers v
                              ON v.tenant_id = o.tenant_id
                             AND v.customer_id
                                 = COALESCE(o.delivery_store_id, o.billing_customer_id)
                            WHERE o.tenant_id = :t
                              AND o.order_status = 'confirmed'
                              AND NOT o.is_reversal
                              AND o.business_date <= :aod
                              AND (
                                  current_setting('app.role', true)
                                      IN ('boss','finance','ops','scm','admin')
                                  OR EXISTS (
                                      SELECT 1 FROM std_assignments a
                                      WHERE a.tenant_id = v.tenant_id
                                        AND a.customer_id = v.customer_id
                                        AND TRIM(a.rep_user_id)
                                            = TRIM(current_setting('app.user_id', true))
                                        AND (a.valid_from IS NULL
                                             OR a.valid_from <= CAST(:aod AS date))
                                        AND (a.valid_to IS NULL
                                             OR a.valid_to >= CAST(:aod AS date))
                                  )
                              )
                            GROUP BY v.canonical_key, v.name
                            HAVING COUNT(DISTINCT o.order_id) >= 2
                               AND MAX(o.business_date) <= :stale_cut
                            ORDER BY COUNT(DISTINCT o.order_id) DESC, MAX(o.business_date) ASC
                            LIMIT 1
                            """
                        ),
                        {"t": tenant_id, "aod": eff_as_of, "stale_cut": stale_cut},
                    )
                    .mappings()
                    .first()
                )
            if picked is None:
                picked = (
                    session.execute(
                        text(
                            """
                            SELECT v.canonical_key, v.name
                            FROM std_sales_orders o
                            JOIN v_canonical_customers v
                              ON v.tenant_id = o.tenant_id
                             AND v.customer_id
                                 = COALESCE(o.delivery_store_id, o.billing_customer_id)
                            WHERE o.tenant_id = :t
                              AND o.order_status = 'confirmed'
                              AND NOT o.is_reversal
                              AND o.business_date <= :aod
                              AND (
                                  current_setting('app.role', true)
                                      IN ('boss','finance','ops','scm','admin')
                                  OR EXISTS (
                                      SELECT 1 FROM std_assignments a
                                      WHERE a.tenant_id = v.tenant_id
                                        AND a.customer_id = v.customer_id
                                        AND TRIM(a.rep_user_id)
                                            = TRIM(current_setting('app.user_id', true))
                                        AND (a.valid_from IS NULL
                                             OR a.valid_from <= CAST(:aod AS date))
                                        AND (a.valid_to IS NULL
                                             OR a.valid_to >= CAST(:aod AS date))
                                  )
                              )
                            ORDER BY o.business_date DESC, o.order_id DESC
                            LIMIT 1
                            """
                        ),
                        {"t": tenant_id, "aod": eff_as_of},
                    )
                    .mappings()
                    .first()
                )
            if picked is not None:
                matched_ck = str(picked["canonical_key"])
                matched_nm = str(picked["name"] or matched_ck)
            else:
                matched_ck = str(any_visible["canonical_key"])
                matched_nm = str(any_visible["name"] or matched_ck)

    skus, _ = match_advisor_products(session, tenant_id, message)
    return matched_ck, matched_nm, explicit, skus[0] if skus else None


def _default_mcp_or_demo_action(viewer: ViewerContext) -> AdvisorAction:
    if viewer.is_demo:
        return AdvisorAction(label="怎么接公司 ERP", kind="drawer_demo_guide", target="demo")
    if viewer.auth_method == "session" and not viewer.read_only_token:
        return AdvisorAction(label="连接电脑 AI 助手", kind="drawer_mcp", target="mcp")
    return AdvisorAction(label="看生意总览", kind="tab", target="overview")


def _load_runtime_strict(
    config_dir: Path | None, tenant_id: str
) -> tuple[V2RuntimeContext | None, bool, str]:
    """统一复用中央零外传门禁加载租户 V2 参数锁；目录缺锁/损坏/篡改/越界一律 Fail-Closed。

    返回：(runtime, pure_on_premise_blocked, notice)
    """
    from shangmao.security.egress import check_zero_egress_status
    from shangmao.v2_runtime import resolve_tenant_v2_runtime

    try:
        rt, _ = resolve_tenant_v2_runtime(config_dir, tenant_id)
    except Exception:
        return (
            None,
            True,
            "租户 V2 参数锁校验失败，已按零外传 Fail-Closed 策略禁用外部大模型并切至本地模式。",
        )
    if rt is not None and rt.is_pure_on_premise:
        return (
            rt,
            True,
            "当前租户策略锁定为纯本地零出网模式，已禁用外部大模型调用。",
        )
    status = check_zero_egress_status(tenant_id, config_dir)
    if status.tenant_v2_locked:
        return rt, True, status.reason
    return rt, False, ""


def _advisor_egress_guard(runtime: V2RuntimeContext | None) -> DataEgressGuard:
    """构建参谋外发纵深守卫：平台不可削减集 ∪ 参谋硬禁集 ∪ 租户锁禁列 + PII 正则掩码。"""
    base_deny = PLATFORM_IMMUTABLE_LLM_DENY | _ADVISOR_EXTRA_DENY_FIELDS
    base_guard = DataEgressGuard(
        EgressPolicy(
            deny_fields=dict.fromkeys(EgressContext, base_deny),
            mask_patterns=(_ID_CARD_RE, _BANK_RE, _PHONE_RE, _LANDLINE_RE),
        )
    )
    if runtime is not None:
        return runtime.build_egress_guard(base_guard)
    return base_guard


def _derive_waterfall_periods(filters: CockpitFilters) -> tuple[str, str]:
    """根据当前筛选止日或起日推导连续两个自然月（YYYY-MM），供三因子毛利瀑布使用。"""
    ps = date.fromisoformat(filters.period_start)
    pe = date.fromisoformat(filters.period_end)
    anchor = pe if pe <= ps else date.fromordinal(pe.toordinal() - 1)
    cur_y, cur_m = anchor.year, anchor.month
    if cur_m == 1:
        base_y, base_m = cur_y - 1, 12
    else:
        base_y, base_m = cur_y, cur_m - 1
    return f"{base_y:04d}-{base_m:02d}", f"{cur_y:04d}-{cur_m:02d}"


def _is_single_month_span(filters: CockpitFilters, target_month: str) -> bool:
    """判断当前筛选区间是否恰好对应目标自然月（用于口径一致性说明）。"""
    try:
        ps = date.fromisoformat(filters.period_start)
        pe = date.fromisoformat(filters.period_end)
    except ValueError:
        return False
    anchor = pe if pe <= ps else date.fromordinal(pe.toordinal() - 1)
    return (
        ps.day == 1
        and pe.day == 1
        and anchor.isoformat() == filters.as_of_date
        and f"{ps.year:04d}-{ps.month:02d}" == target_month
        and f"{anchor.year:04d}-{anchor.month:02d}" == target_month
    )


def _zero_egress_active() -> bool:
    return os.environ.get("SMB_ZERO_EGRESS", "").strip().lower() in {"1", "true", "yes", "on"}


def _assert_clean_for_role(payload: dict[str, Any], role: str) -> None:
    if contains_sensitive_keys(payload, role):
        raise PermissionError(f"岗位 {role} 响应命中敏感字段隔离防线，已拦截输出")


def _assert_response_text_clean(response: AdvisorChatResponse, role: str) -> None:
    """对最终响应文本执行岗位敏感词二次扫雷（拦截任何经文案侧漏的财务/成本口径）。"""
    if response.engine_mode == "permission_denied" or response.intent == "help":
        return
    pattern: re.Pattern[str] | None = None
    if role == "sales":
        pattern = _SALES_TEXT_LEAK_RE
    elif role == "ops":
        pattern = _OPS_TEXT_LEAK_RE
    elif role == "scm":
        pattern = _SCM_TEXT_LEAK_RE
    if pattern is None:
        return

    segments: list[str] = [
        response.reply,
        response.role_title,
        response.role_stance,
        *response.role_boundaries,
        *response.bullets,
    ]
    for m in response.metrics:
        segments.extend([m.label, m.value, m.sub])
    for d in response.doc_refs:
        segments.append(d.label)
    for kb_item in response.judgment_context:
        segments.extend([kb_item.title, kb_item.summary, kb_item.authority_label])

    for seg in segments:
        if seg and pattern.search(seg):
            raise PermissionError(f"岗位 {role} 输出文本命中敏感口径防线，已拦截响应")


def _prepare_outbound_polish_payload(
    session: Session,
    viewer: ViewerContext,
    *,
    runtime: V2RuntimeContext | None,
    question: str,
    polish_base_reply: str,
    safe_tool_rows: list[dict[str, Any]],
) -> tuple[bool, str, str, list[dict[str, Any]], StorePseudonymizer | None, str]:
    """在只读会话内执行外发全链路脱敏（Fail-Closed）：
    1. PromptSanitizer 脱敏用户原话 + 检测基础摘要是否夹带真实实体/PII；
    2. DataEgressGuard（合并平台不可削减集 + 租户锁禁列）过滤结构化事实白名单；
    3. StorePseudonymizer 兜底扫描门店真名；
    4. 禁词复检拦截任何毛利/进价/成本/倒挂外泄。
    """
    try:
        redacted_texts, _san = sanitize_prompt_texts(
            session, viewer, [question, polish_base_reply]
        )
    except SanitizerLoadError:
        return (
            False,
            "",
            polish_base_reply,
            [],
            None,
            "本地脱敏字典不可用，已按 Fail-Closed 策略禁用外部大模型润色。",
        )

    redacted_q = redacted_texts[0]
    sanitized_base_probe = redacted_texts[1]
    # 若基础摘要被检测到夹带任何业务实体（门店/客户/商品/仓库/业务员/单号）或 PII，拒绝外发
    if _ENTITY_PLACEHOLDER_RE.search(sanitized_base_probe):
        return False, "", polish_base_reply, [], None, ""

    guard = _advisor_egress_guard(runtime)
    pseudonymizer = StorePseudonymizer()

    egress_res = guard.filter(
        {
            "facts": safe_tool_rows,
            "question": redacted_q,
            "draft": polish_base_reply,
        },
        EgressContext.LLM,
    )
    filtered_payload = egress_res.payload
    filtered_facts_raw = filtered_payload.get("facts")
    filtered_facts = (
        [dict(row) for row in filtered_facts_raw if isinstance(row, dict) and row]
        if isinstance(filtered_facts_raw, list)
        else []
    )
    if not filtered_facts:
        return False, "", polish_base_reply, [], None, ""

    safe_q, _ = pseudonymizer.scrub_text(str(filtered_payload.get("question") or ""))
    safe_draft, _ = pseudonymizer.scrub_text(str(filtered_payload.get("draft") or ""))
    if not safe_draft:
        return False, "", polish_base_reply, [], None, ""

    # 最终禁词扫雷：确保发往外部模型的任意字段不含成本/毛利/倒挂字眼
    facts_json = json.dumps(filtered_facts, ensure_ascii=False)
    if (
        _OUTBOUND_FORBIDDEN_WORDS_RE.search(safe_q)
        or _OUTBOUND_FORBIDDEN_WORDS_RE.search(safe_draft)
        or _OUTBOUND_FORBIDDEN_WORDS_RE.search(facts_json)
    ):
        return False, "", polish_base_reply, [], None, ""

    return True, safe_q, safe_draft, filtered_facts, pseudonymizer, ""


_ORD_STRIP_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s。；？！\n：:，,]))"
    r"(?:[(（]\s*[1-9]\d?\s*[)）]|[1-9]\d?\s*[、）)](?!\d)|[1-9]\d?[.．](?=\s|$))"
    r"|第\s*[1-9]\d?"
)


def _extract_canonical_numbers_with_tol(text: str) -> list[tuple[Decimal, Decimal]]:
    """提取文本中除日期/年份/列表序号外的全部数值及其单位容差（万元/亿元允许合理舍入尾差）。"""
    norm = _strip_invisible_cf(str(text or "")).translate(_FW_NUM_TRANS)
    norm = re.sub(
        r"(?<!\.\d)(?<!\.\d\d)(?<!\.\d\d\d)(?<!\.\d\d\d\d)(?<=\d)，(?=\d{3}(?!\d))",
        ",",
        norm,
    )
    stripped = _DATE_RE.sub(" ", norm)
    stripped = _YM_STRIP_RE.sub(" ", stripped)
    stripped = _CN_YEAR_RE.sub(" ", stripped)
    stripped = _CN_MD_RE.sub(" ", stripped)
    stripped = _ORD_STRIP_RE.sub(" ", stripped)
    out: list[tuple[Decimal, Decimal]] = []
    for m in _NUM_TOKEN_RE.finditer(stripped):
        raw_num = m.group("num").replace(",", "")
        unit = m.group("unit") or ""
        sign = m.group("sign") or ""
        try:
            val = Decimal(raw_num)
        except InvalidOperation:
            continue
        if sign == "-":
            val = -val
        tol = Decimal(0)
        if unit in ("亿", "亿元"):
            val *= Decimal(100_000_000)
            tol = Decimal(500_000)
        elif unit in ("万", "万元"):
            val *= Decimal(10_000)
            tol = Decimal(50)
        out.append((val, tol))
    return out


def _extract_canonical_numbers(text: str) -> list[Decimal]:
    """提取文本中除 ISO 日期外的全部数值（统一归一化到元或原值 Decimal，供完整性核对）。"""
    return [v for v, _ in _extract_canonical_numbers_with_tol(text)]


def _check_alert_count_swap(cand_clauses: list[str], safe_tool_rows: list[dict[str, Any]]) -> bool:
    """防止模型将总风险数与高危数互换（如 11 项高危 7 项 -> 7 项高危 11 项）。"""
    act_vals: set[int] = set()
    crit_vals: set[int] = set()
    for row in safe_tool_rows:
        for ak in ("active_count", "active_alert_count"):
            if row.get(ak) is not None:
                act_vals.add(int(row[ak]))
        for ck in ("critical_count", "critical_alert_count"):
            if row.get(ck) is not None:
                crit_vals.add(int(row[ck]))
    if not (act_vals and crit_vals) or act_vals == crit_vals:
        return True
    subset_strip_re = re.compile(r"高危(?:风险|预警)?中(?:有)?\s*\d+\s*项?")
    crit_re = re.compile(
        r"(?:其中|包含|含|共)?\s*高危[^\d。；，,）)]{0,4}(\d+)\s*项?"
        r"|(\d+)\s*项(?:(?!风险|预警|待处理)[^\d。；，,（(]){0,8}高危(?!\s*\d)"
    )
    act_re = re.compile(
        r"(?:待处理|需处理|未处理|活跃)(?:风险|预警)\s*(\d+)\s*项"
        r"|(?:待处理|需处理|未处理|共[查有]?[到]?|合计|有)[^\d。；，,]{0,6}(\d+)\s*项[^\d。；，,]{0,6}(?:待处理|需处理|未处理)?(?:风险|预警)"
    )
    for cl in cand_clauses:
        cleaned_cl = subset_strip_re.sub("", cl)
        for m in crit_re.finditer(cleaned_cl):
            n = int(m.group(1) or m.group(2))
            if n not in crit_vals:
                return False
        for m in act_re.finditer(cleaned_cl):
            n = int(m.group(1) or m.group(2))
            if n not in act_vals:
                return False
    return True


def _verify_advisor_polish(candidate: str, polish_ctx: AdvisorPolishContext) -> bool:
    """润色强守门：Verifier 2.0 + 数字全覆盖 + 待核计数一致 + 方向一致 + 零虚构实体。"""
    if not candidate or len(candidate) > 600 or "```" in candidate:
        return False
    clean_cand = _strip_invisible_cf(candidate)
    if _HTML_TAG_RE.search(clean_cand):
        return False

    base = polish_ctx.polish_base_reply
    # 1. Verifier 2.0 裸数字溯源校验
    ver = verify_text(clean_cand, polish_ctx.safe_tool_rows, strict_bare_numbers=True)
    if not ver.ok:
        return False

    # 2. 「待核」三态数量严格一致，防止把 NULL 静默改写成 0 或吞掉待核提示
    if clean_cand.count("待核") != base.count("待核"):
        return False

    # 3. 禁止凭空冒出敏感财务/成本词（基文没有就不许出现）
    for m in _OUTBOUND_FORBIDDEN_WORDS_RE.finditer(clean_cand):
        if m.group(0) not in base:
            return False

    # 4. 禁止凭空杜撰「」【】《》实体名、年份或模糊中文概数
    for ent in _QUOTED_ENTITY_RE.findall(clean_cand):
        if ent not in base:
            return False
    base_years = set(re.findall(r"(?<!\d)(20\d{2})(?!\d)", base))
    for yr in _CN_YEAR_RE.findall(clean_cand):
        if yr[:-1] not in base_years:
            return False
    for vag in _VAGUE_CN_APPROX_RE.findall(clean_cand):
        if vag not in base:
            return False

    # 5. ISO 日期必须原样保留
    for d_str in _DATE_RE.findall(base):
        if d_str not in clean_cand:
            return False

    # 6. 数字全覆盖检查：防止“一切正常”无数字绕过或悄悄丢弃核心指标，也禁止凭空引入 0
    base_nums = _extract_canonical_numbers(base)
    cand_nums_tol = _extract_canonical_numbers_with_tol(clean_cand)
    cand_nums = [v for v, _ in cand_nums_tol]
    if base_nums and not cand_nums:
        return False
    base_has_zero = any(n == Decimal(0) for n in base_nums)
    if not base_has_zero and any(n == Decimal(0) for n in cand_nums):
        return False
    base_has_down = any(w in base for w in _DOWN_WORDS)
    cand_has_down = any(w in clean_cand for w in _DOWN_WORDS)

    def _num_matches(val_a: Decimal, val_b: Decimal, tol: Decimal) -> bool:
        if abs(val_a - val_b) <= tol:
            return True
        # 支持 "-5%" <-> "下降 5%" 双向合法润色（第 8 节另行强绑定涨跌方向词防反转）
        if (val_a < 0 and val_b > 0 and cand_has_down) or (
            val_b < 0 and val_a > 0 and base_has_down
        ):
            return abs(abs(val_a) - abs(val_b)) <= tol
        return False

    for bn in base_nums:
        if not any(_num_matches(bn, cn, c_tol) for cn, c_tol in cand_nums_tol):
            return False
    # 6.5 严格拒绝候选文本新增未在确定性草稿/证据中出现过的数字（防夹带编造数字）
    base_nums_tol = _extract_canonical_numbers_with_tol(base)
    evidence_nums_tol: list[tuple[Decimal, Decimal]] = []

    def _collect_evidence_nums(obj: Any, key: str = "") -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                _collect_evidence_nums(v, str(k))
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                _collect_evidence_nums(item, key)
        elif isinstance(obj, bool) or obj is None:
            return
        elif isinstance(obj, (int, float, Decimal)):
            try:
                v = Decimal(str(obj))
            except InvalidOperation:
                return
            kl = key.lower()
            if kl.endswith("cents") or kl == "cents":
                evidence_nums_tol.append((v / Decimal(100), _POLISH_MONEY_TOL))
            elif "rate" in kl or "ratio" in kl or "pct" in kl:
                evidence_nums_tol.append((v, _POLISH_PCT_TOL))
                if abs(v) <= 1:
                    evidence_nums_tol.append((v * Decimal(100), _POLISH_PCT_TOL))
            else:
                evidence_nums_tol.append((v, Decimal(0)))
        elif isinstance(obj, str):
            evidence_nums_tol.extend(_extract_canonical_numbers_with_tol(obj))

    _collect_evidence_nums(polish_ctx.safe_tool_rows)
    allowed_nums_tol = [*base_nums_tol, *evidence_nums_tol]
    for cn, c_tol in cand_nums_tol:
        if not any(
            _num_matches(an, cn, max(c_tol, a_tol)) for an, a_tol in allowed_nums_tol
        ):
            return False

    # 7. 有活跃预警时禁止输出“一切正常/无需处理”
    has_active_alerts = any(
        int(row.get("active_alert_count") or 0) > 0 or int(row.get("active_count") or 0) > 0
        for row in polish_ctx.safe_tool_rows
    )
    if has_active_alerts and _FALSE_ALL_CLEAR_RE.search(clean_cand):
        return False

    # 8. 涨跌方向与关键计数子句强绑定
    cand_clauses = [c.strip() for c in re.split(r"[。；，,;!\n]+", clean_cand) if c.strip()]
    if not _check_alert_count_swap(cand_clauses, polish_ctx.safe_tool_rows):
        return False
    for row in polish_ctx.safe_tool_rows:
        for dir_key in ("delta_cents", "change_pct"):
            raw_v = _to_decimal(row.get(dir_key))
            if raw_v is None or raw_v == 0:
                continue
            target_abs = (
                (abs(raw_v) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if dir_key == "delta_cents"
                else abs(raw_v).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
            )
            matched_clauses = [
                cl
                for cl in cand_clauses
                if any(abs(cn) == target_abs for cn in _extract_canonical_numbers(cl))
            ]
            if raw_v > 0:
                if any(w in clean_cand and w not in base for w in _DOWN_WORDS):
                    return False
                if any(cn < 0 for cn in cand_nums) and not any(bn < 0 for bn in base_nums):
                    return False
                for cl in matched_clauses:
                    if any(w in cl for w in _DOWN_WORDS):
                        return False
                    if any(cn < 0 for cn in _extract_canonical_numbers(cl)):
                        return False
            elif raw_v < 0:
                if any(w in clean_cand and w not in base for w in _UP_WORDS):
                    return False
                for cl in matched_clauses:
                    if any(w in cl for w in _UP_WORDS):
                        return False

    return True


def _extract_asked_rep_name(
    session: Session,
    tenant_id: str,
    message: str,
) -> str | None:
    """严格按库内业务员全量名单或显式职务前缀抽取点名，杜绝黑名单漏网误判时间/代词。"""
    rep_cands = (
        session.execute(
            text("SELECT DISTINCT rep_user_id FROM std_assignments WHERE tenant_id = :t"),
            {"t": tenant_id},
        )
        .scalars()
        .all()
    )
    tokens: list[tuple[str, str]] = []
    for r_uid in rep_cands:
        rid_s = str(r_uid or "").strip()
        short_s = re.split(r"[（(]", rid_s, maxsplit=1)[0].strip()
        if (
            len(rid_s) >= 2
            and rid_s not in {"全部", "未分配", "默认"}
            and _TIME_WORD_RE.search(short_s or rid_s) is None
        ):
            tokens.append((rid_s, short_s or rid_s))
        if (
            len(short_s) >= 2
            and short_s not in {"全部", "未分配", "默认"}
            and _TIME_WORD_RE.search(short_s) is None
            and _EXPLICIT_REP_STOP_RE.fullmatch(short_s) is None
        ):
            tokens.append((short_s, short_s))
    tokens.sort(key=lambda x: len(x[0]), reverse=True)
    for tok, _short in tokens:
        if tok in message and not re.search(
            rf"{re.escape(tok)}(?:超市|便利店|商行|批发部|百货|杂货店|小卖部|烟酒店|大药房|门店|食品|饮料|饮品)",
            message,
        ):
            return tok

    m_exp = _EXPLICIT_REP_PREFIX_RE.search(message)
    if m_exp is not None:
        cand = m_exp.group(1).strip()
        if (
            len(cand) >= 2
            and _TIME_WORD_RE.search(cand) is None
            and _EXPLICIT_REP_STOP_RE.search(cand) is None
            and _NON_PERSON_SUBSTR_RE.search(cand) is None
        ):
            return cand
    return None


def build_advisor_draft(
    session: Session,
    viewer: ViewerContext,
    filters: CockpitFilters,
    *,
    message: str,
    explicit_intent: str | None = None,
    config_dir: Path | None = None,
    allow_llm_polish: bool = True,
    lens_switched: bool = False,
    authenticated_role: str | None = None,
    previous_store: str | None = None,
    period_resolved: bool = False,
    credit_limit_cents: int | None = None,
) -> tuple[AdvisorChatResponse, AdvisorPolishContext]:
    """第一段（只读 RLS 事务内）：确定性 SQL 取数、岗位校验并准备脱敏后的润色载荷。"""
    if (
        authenticated_role is not None
        and not viewer.is_demo
        and viewer.role != authenticated_role
        and authenticated_role not in {"boss", "admin"}
    ):
        raise PermissionError("当前岗位无权切换其他角色视角")

    intent = classify_advisor_intent(message, explicit_intent)
    _asked_rep_name = _extract_asked_rep_name(session, viewer.tenant_id, message)
    if _asked_rep_name and explicit_intent is None and intent == "overview":
        intent = "efficiency"
    role = viewer.role
    role_label = _ROLE_LABELS.get(role, role)
    can_fin = role in FINANCE_ROLES
    can_scm_cost = role in SCM_COST_ROLES
    is_staff = role in STAFF_ROLE_SET

    runtime, pure_on_premise, lock_notice = _load_runtime_strict(config_dir, viewer.tenant_id)
    period_span = filters.period_label
    scoped = has_scope_filters(filters)

    metrics: list[AdvisorMetric] = []
    bullets: list[str] = []
    doc_refs: list[AdvisorDocRef] = []
    actions: list[AdvisorAction] = []
    safe_tool_rows: list[dict[str, Any]] = []
    polish_base_reply = ""
    local_reply_suffix = ""
    diag_snapshot_candidate: tuple[Any, date] | None = None
    store_ck: str | None = None if intent in {"alerts", "expenses"} else filters.store_key
    matched_sku = filters.sku
    obs_margin_pct: Decimal | None = None
    obs_return_rate_pct: Decimal | None = None
    obs_inversion_cnt: int | None = None
    obs_ar_alert_cnt: int | None = None
    intent_allows_polish = intent not in _LOCAL_ONLY_INTENTS and intent != "help"
    engine_mode: Literal["deterministic", "llm_verified", "permission_denied", "offline_demo"] = (
        "deterministic"
    )
    disclosure = (
        f"数据区间 {period_span} · 账本截数 {filters.as_of_date} · "
        "数字直接从本机账本实时核算，缺数据标“待核”绝不补 0"
    )

    # 共用概览先判断本期是否到数。缺批次时不能把空集合计作零订单、零铺货或缺进价。
    ov: dict[str, Any] = {}
    no_sales_data = False
    if intent in {"overview", "business_health_diagnosis"}:
        ov = query_overview(session, viewer, filters).model_dump(mode="json")
        _assert_clean_for_role(ov, role)
        no_sales_data = (ov["data"].get("kpi") or {}).get("return_coverage_status") == "no_data"
    if no_sales_data:
        polish_base_reply = (
            f"所选区间（{period_span}）的销售与退货数据尚未同步，请同步后再查。"
        )
        disclosure = "当前没有可核算的销售与退货记录。"
    elif (
        intent in {"alerts", "expenses"}
        and filters.store_key
        and (intent == "alerts" or can_fin)
    ):
        intent_allows_polish = False
        if intent == "alerts":
            polish_base_reply = (
                "当前经营预警口径暂不支持按单个门店单独筛选，"
                "请清除门店范围后查全盘预警，或直接问该门店的销售额或断单原因。"
            )
            disclosure = "当前经营预警暂不支持单店口径筛选，未输出全公司汇总指标。"
        else:
            polish_base_reply = (
                "当前费用/应收与经营预警口径暂不支持按单个门店单独筛选，"
                "请清除门店范围后查全盘汇总，或直接问该门店的销售额、毛利或断单原因。"
            )
            disclosure = "当前费用/应收暂不支持单店口径筛选，未输出全公司汇总指标。"
    # ── 1. 帮助与接入指南 ───────────────────────────────────────────────────────
    elif intent == "help":
        scope_desc = (
            "全盘生意、风险预警、毛利明细、客户欠款、临期库存和原单核查"
            if can_fin
            else (
                "门店动销、商品排行、库存发货与团队业绩（财务毛利按权限隔离）"
                if is_staff
                else "你负责片区的门店销量、铺货进度、可卖库存和今日待办"
            )
        )
        polish_base_reply = (
            f"你好！我是「啄客AI 参谋」，现在按【{role_label}】权限帮你查账。"
            f"你直接打字问就行，所有数字都实时查公司真实账本并附可点原单，"
            f"可以帮你看：{scope_desc}。"
        )
        bullets = [
            "问生意全貌：比如“这段时间卖了多少钱？铺货率怎么样？”",
            "查高危风险：比如“现在最要紧的风险有哪些？哪个大客户停购了？”",
            "追背后原因：比如“生意为什么涨跌？今天先办哪几件事？”",
            "想把自家 ERP 接进来，或在电脑 AI 助手里直接查账，点下面按钮就能拿到指引。",
        ]
        actions = [
            AdvisorAction(label="看高危风险预警", kind="tab", target="alerts"),
            AdvisorAction(label="看生意为什么涨跌", kind="drawer_attribution", target=""),
            _default_mcp_or_demo_action(viewer),
        ]

    # ── 2. 毛利赚了多少、差在哪（仅 boss/finance/admin，永不外发 LLM）──────────────
    elif intent == "margin_waterfall":
        if not can_fin:
            engine_mode = "permission_denied"
            polish_base_reply = (
                f"当前岗位（{role_label}）看不到进价、成本、毛利和卖亏本金额，"
                "按公司权限设置仅对老板和财务开放。"
            )
            bullets = [
                "你仍可以查权限范围内的销售额、订单数、门店铺货、畅销品和跟进待办。",
                "如需核对毛利，请换老板或财务账号登录查看。",
            ]
            actions = [
                AdvisorAction(
                    label="看这段时间生意怎么样", kind="ask", target="这段时间生意怎么样？"
                ),
                AdvisorAction(label="看畅销品与门店", kind="tab", target="products"),
            ]
        else:
            fin = query_finance(session, viewer, filters).model_dump(mode="json")
            base_m, cur_m = _derive_waterfall_periods(filters)
            dim = (
                runtime.waterfall_split_dimension
                if runtime is not None
                else _DEFAULT_SPLIT_DIMENSION
            )
            ratio_max = (
                min(runtime.missing_cost_sales_ratio_max, _HARD_MAX_MISSING_COST_RATIO)
                if runtime is not None
                else _HARD_MAX_MISSING_COST_RATIO
            )
            wf_payload: dict[str, Any] = {}
            if _is_single_month_span(filters, cur_m) and not (
                filters.sku
                or filters.category
                or filters.dim_node
                or filters.warehouse
                or filters.store_key
            ):
                wf = compute_gross_margin_waterfall_db(
                    session,
                    viewer.tenant_id,
                    baseline_period=base_m,
                    current_period=cur_m,
                    split_dimension=dim,
                    max_missing_cost_sales_ratio=ratio_max,
                )
                wf_payload = dict(wf.to_internal_payload())
            fk = fin["data"].get("kpi") or {}
            net_sales_c = fk.get("net_sales_cents")
            gross_sales_c = fk.get("gross_sales_cents")
            returns_c = fk.get("returns_cents")
            ret_rate_pct = fk.get("return_rate_pct")
            gp1 = fk.get("gross_profit_one_cents")
            gm1 = fk.get("gross_margin_one_pct")
            obs_margin_pct = _to_decimal(gm1)
            obs_return_rate_pct = _to_decimal(ret_rate_pct)
            miss_rows = int(fk.get("missing_cost_rows") or 0)

            net_sub = (
                _fmt_yuan(net_sales_c)
                if net_sales_c is not None
                else (
                    f"未接退货单（已确认订单 {_fmt_yuan(gross_sales_c)}）"
                    if gross_sales_c is not None
                    else "未接退货单，暂标待核"
                )
            )
            has_material_returns = (
                returns_c is not None
                and int(returns_c) > 0
                and ret_rate_pct is not None
                and float(ret_rate_pct) >= 1.0
            )
            gp1_sub = (
                f"{_fmt_yuan(gp1)}（未扣销退回冲）"
                if (gp1 is not None and has_material_returns)
                else _fmt_yuan(gp1)
            )
            gm1_sub = (
                ("交易成本待核，请核对原单" if miss_rows else "请核对销售与退货明细")
                if (gm1 is None or gp1 is None)
                else (
                    "仅计入交易成本已核实的明细"
                    if miss_rows > 0
                    else (
                        "按退货前含成本销售核算"
                        if has_material_returns
                        else "全部交易成本已核实"
                    )
                )
            )
            metrics = [
                AdvisorMetric(
                    label="本期净销售",
                    value=_fmt_wan(net_sales_c),
                    sub=net_sub,
                    tone="warn" if net_sales_c is None else "neutral",
                ),
                AdvisorMetric(
                    label="已核毛利一",
                    value=_fmt_wan(gp1),
                    sub=gp1_sub,
                    tone=(
                        "warn"
                        if gp1 is None
                        else ("bad" if gp1 < 0 else "good")
                    ),
                ),
                AdvisorMetric(
                    label="前台毛利率",
                    value=_fmt_pct(gm1),
                    sub=gm1_sub,
                    signal=(
                        AdvisorSignal(code="gross_margin_rate", denominator="covered_sales")
                        if obs_margin_pct is not None and not miss_rows else None
                    ),
                    tone=(
                        "warn"
                        if (
                            gm1 is None
                            or gp1 is None
                            or miss_rows > 0
                            or (obs_margin_pct is not None and obs_margin_pct < Decimal("15"))
                        )
                        else "good"
                    ),
                ),
            ]
            if has_material_returns and obs_return_rate_pct is not None:
                metrics.append(
                    AdvisorMetric(
                        label="销退率",
                        value=_fmt_pct(ret_rate_pct),
                        sub=f"销退 {_fmt_wan(returns_c)}",
                        tone=(
                            "bad"
                            if obs_return_rate_pct >= Decimal("8")
                            else (
                                "warn"
                                if obs_return_rate_pct >= Decimal("3")
                                else "neutral"
                            )
                        ),
                    )
                )
            if fk.get("gross_profit_two_cents") is not None:
                gp2 = int(fk["gross_profit_two_cents"])
                comp_c = fk.get("confirmed_comp_cents")
                adv_c = fk.get("advanced_cents")
                gp2_sub = (
                    f"含补偿 +{_fmt_wan(comp_c)} · 垫付 -{_fmt_wan(adv_c)}"
                    if (
                        comp_c is not None
                        and adv_c is not None
                        and (int(comp_c) != 0 or int(adv_c) != 0)
                    )
                    else _fmt_yuan(gp2)
                )
                metrics.append(
                    AdvisorMetric(
                        label="净额毛利二（含返利补偿）",
                        value=_fmt_wan(gp2),
                        sub=gp2_sub,
                        tone="bad" if gp2 < 0 else "good",
                    )
                )

            if has_material_returns:
                bullets.append(
                    f"口径提醒：本期发生销退 {_fmt_yuan(returns_c)}"
                    f"（销退率 {_fmt_pct(ret_rate_pct)}），"
                    f"已核毛利一与前台毛利率按退货前含成本销售（{_fmt_yuan(gross_sales_c)}）核算、"
                    "尚未扣减退货毛利回冲，真实净贡献会低于账面毛利一。"
                )

            dim_zh = _WATERFALL_DIM_ZH.get(dim, "按品牌和渠道")
            same_month = _is_single_month_span(filters, cur_m)
            if wf_payload.get("computable"):
                wf_base_gp = wf_payload.get("baseline_gross_margin_cents")
                wf_cur_gp = wf_payload.get("current_gross_margin_cents")
                wf_delta_gp = (
                    wf_payload.get("delta_gross_margin_cents")
                    if wf_payload.get("delta_gross_margin_cents") is not None
                    else wf_payload.get("total_delta_cents")
                )
                scale_c = wf_payload.get("scale_effect_cents")
                mix_c = wf_payload.get("mix_effect_cents")
                rate_c = wf_payload.get("margin_rate_effect_cents")
                wf_plain = (
                    f"对比上月（{base_m} → {cur_m}，{dim_zh}拆解），"
                    f"月度毛利从 {_fmt_yuan(wf_base_gp)} 变到 {_fmt_yuan(wf_cur_gp)}"
                    f"（变动 {_fmt_yuan(wf_delta_gp)}）："
                    f"卖得多/少影响 {_fmt_yuan(scale_c)}，"
                    f"高低毛利品结构变化影响 {_fmt_yuan(mix_c)}，"
                    f"单品毛利率升降影响 {_fmt_yuan(rate_c)}。"
                )
                gp1_diff = (
                    gp1 is not None and wf_cur_gp is not None and int(gp1) != int(wf_cur_gp)
                )
                diff_note = (
                    f"（说明：对比拆解固定看 {base_m} 与 {cur_m} 两个整月，"
                    f"和所选区间 {period_span} 范围略有不同。）"
                    if (not same_month or gp1_diff)
                    else ""
                )
                bullets.append(
                    f"对比上月（{base_m} → {cur_m}）毛利差在哪："
                    f"销量变化 {_fmt_yuan(scale_c)} · "
                    f"品项结构变化 {_fmt_yuan(mix_c)} · "
                    f"单品毛利率变化 {_fmt_yuan(rate_c)}。{diff_note}"
                )
            else:
                st_code = str(wf_payload.get("status") or "")
                plain_lock = (
                    "当前筛选不是全公司完整自然月"
                    if not wf_payload
                    else _WATERFALL_LOCK_ZH.get(
                        st_code, "上月或本月成本/订单数据还不够齐，先不算以免算偏",
                    )
                )
                wf_plain = (
                    f"对比上月（{base_m} → {cur_m}）毛利变化暂未自动拆解"
                    f"（原因：{plain_lock}）。"
                )
                bullets.append(f"为什么暂未拆解上月对比（{base_m} → {cur_m}）：{plain_lock}。")

            gross_txt = _fmt_yuan(gross_sales_c)
            sales_lead = (
                f"净销售 {_fmt_yuan(net_sales_c)}"
                if net_sales_c is not None
                else (
                    f"因还没同步退货单，净销售暂标“待核”（已确认订单卖了 {gross_txt}）"
                    if gross_sales_c is not None
                    else "净销售待核"
                )
            )
            polish_base_reply = (
                f"这段时间（{period_span}）{sales_lead}，"
                f"已核毛利一 {_fmt_yuan(gp1)}（毛利率 {_fmt_pct(gm1)}）。{wf_plain}"
            )
            if any(k in message for k in ("商品", "单品", "产品", "哪个品", "哪款", "sku", "SKU")):
                prod_rank = query_products(session, viewer, filters).model_dump(mode="json")
                sku_margins: list[tuple[Decimal, dict[str, Any]]] = []
                for sp in prod_rank["data"].get("sku_items") or []:
                    gm_dec = _to_decimal(sp.get("gross_margin_one_pct"))
                    if gm_dec is not None:
                        sku_margins.append((gm_dec, sp))
                if sku_margins:
                    ask_low = any(k in message for k in ("最低", "最差", "倒数", "亏"))
                    sku_margins.sort(key=lambda item: item[0], reverse=not ask_low)
                    rank_lbl = "毛利率最低商品" if ask_low else "毛利率最高商品"
                    for r_idx, (_, sp) in enumerate(sku_margins[:3], start=1):
                        bullets.append(
                            f"{rank_lbl} TOP{r_idx}【{sp.get('product_name') or sp.get('sku')}】："
                            f"毛利率 {_fmt_pct(sp.get('gross_margin_one_pct'))}，"
                            f"毛利一 {_fmt_yuan(sp.get('gross_profit_one_cents'))}，"
                            f"净销 {_fmt_wan(sp.get('net_sales_cents'))}。"
                        )
            if miss_rows > 0:
                bullets.append(
                    f"提醒：有 {miss_rows} 条销售明细的交易成本待核（涉及销售额 "
                    f"{_fmt_yuan(fk.get('missing_cost_revenue_cents'))}），暂未计入毛利，请核对原单。"
                )
            dim_margins = (fin["data"].get("dimension_margins") or [])[:3]
            for dm in dim_margins:
                dm_net = _fmt_wan(dm.get("net_sales_cents"))
                dm_gp1 = _fmt_wan(dm.get("gross_profit_one_cents"))
                dm_gm = _fmt_pct(dm.get("gross_margin_one_pct"))
                bullets.append(
                    f"分部毛利【{dm.get('node_name')}】：净销 {dm_net}，"
                    f"毛利一 {dm_gp1}（{dm_gm}）。"
                )
            actions = [
                AdvisorAction(label="看毛利与欠款明细", kind="tab", target="finance"),
                AdvisorAction(label="看完整月度毛利对比", kind="link", target="/v2"),
                AdvisorAction(label="看卖亏本的预警", kind="tab", target="alerts"),
            ]
            disclosure = (
                f"财务口径（{period_span}）· 毛利仅按交易成本已核实的明细计算"
            )

    # ── 2.5 公司经营全盘体检（多维联动：销售环比/退货/毛利/费用/应收/库存/门店/预警）──
    elif intent == "business_health_diagnosis":
        attr = query_attribution(session, viewer, filters)
        radar = query_alert_radar(session, viewer, filters)
        _assert_clean_for_role(attr, role)
        _assert_clean_for_role(radar, role)

        ok = ov["data"].get("kpi") or {}
        dist = ov["data"].get("distribution_summary") or {}
        life = ov["data"].get("lifecycle_summary") or {}
        al_sum = radar.get("summary") or {}
        active_alerts = list(radar.get("active_alerts") or [])
        act_cnt = int(al_sum.get("active_count") or 0)
        crit_cnt = int(al_sum.get("critical_count") or 0)

        net_sales_c = ok.get("net_sales_cents")
        gross_sales_c = ok.get("gross_sales_cents")
        returns_c = ok.get("returns_cents")
        ret_rate = ok.get("return_rate_pct")
        obs_return_rate_pct = _to_decimal(ret_rate)
        chg_pct = attr.get("change_pct")
        chg_dec = _to_decimal(chg_pct)
        chg_signed = (
            f"{'+' if chg_dec > 0 else ''}{_fmt_pct(chg_dec)}"
            if chg_dec is not None
            else "环比待核"
        )
        sales_tone: Literal["good", "warn", "bad", "neutral"] = (
            "bad"
            if (chg_dec is not None and chg_dec <= Decimal("-5"))
            else (
                "warn"
                if (chg_dec is not None and chg_dec < Decimal("0"))
                else ("good" if (chg_dec is not None and chg_dec > Decimal("2")) else "neutral")
            )
        )
        ret_dec = _to_decimal(ret_rate)
        # 只对完整月、相同筛选和可比口径比较比率；金额变化不得代替百分点。
        base_m, cur_m = _derive_waterfall_periods(filters)
        baseline = {}
        if (
            filters.period_start == f"{cur_m}-01"
            and _is_single_month_span(filters, cur_m)
            and net_sales_c is not None
        ):
            prev = replace(
                filters, period_start=f"{base_m}-01", period_end=filters.period_start,
                as_of_date=(
                    date.fromisoformat(filters.period_start) - timedelta(days=1)
                ).isoformat(),
            )
            baseline = _compute_period_summary(session, viewer, prev)
        base_return = _to_decimal(baseline.get("return_rate_pct"))
        ret_tone: Literal["good", "warn", "bad", "neutral"] = (
            "bad"
            if (ret_dec is not None and ret_dec >= Decimal("8"))
            else ("warn" if (ret_dec is not None and ret_dec >= Decimal("3")) else "good")
        )

        metrics = [
            AdvisorMetric(
                label="本期净销售（环比）",
                value=_fmt_wan(net_sales_c),
                sub=f"环比 {chg_signed}" if chg_dec is not None else _fmt_yuan(net_sales_c),
                tone=sales_tone,
                signal=(
                    AdvisorSignal(
                        code="revenue_mom", denominator="baseline_net_sales", delta=chg_dec,
                    )
                    if chg_dec is not None and net_sales_c is not None else None
                ),
            ),
            AdvisorMetric(
                label="销退率",
                value=_fmt_pct(ret_rate),
                sub=f"销退 {_fmt_wan(returns_c)}" if returns_c is not None else "未接退货单待核",
                tone=ret_tone if ret_dec is not None else "warn",
                signal=(
                    AdvisorSignal(
                        code="return_rate", denominator="gross_sales",
                        delta=ret_dec - base_return if base_return is not None else None,
                        high_risk=ret_dec >= 5,
                    )
                    if ret_dec is not None else None
                ),
            ),
        ]

        pain_points: list[str] = []
        blindspots: list[str] = []
        if chg_dec is not None and chg_dec < Decimal("-2"):
            pain_points.append(f"营收环比下滑 {_fmt_pct(abs(chg_dec))}")
        if ret_dec is not None and ret_dec >= Decimal("5"):
            pain_points.append(f"销退率偏高（{_fmt_pct(ret_dec)}，退货 {_fmt_wan(returns_c)}）")
        elif ret_dec is None:
            blindspots.append("退货单未接入")

        if can_fin:
            fin = query_finance(session, viewer, filters).model_dump(mode="json")
            exp_data = query_expenses_roi(session, viewer, filters).model_dump(mode="json")
            fk = fin["data"].get("kpi") or {}
            ek = exp_data["data"].get("kpi") or {}
            bh_gp1 = fk.get("gross_profit_one_cents")
            bh_gm1 = fk.get("gross_margin_one_pct")
            bh_gp2 = fk.get("gross_profit_two_cents")
            bh_fee_total = ek.get("total_fee_cents")
            bh_fee_rate = ek.get("fee_rate_pct")
            bh_ar_total = fk.get("ar_balance_cents")
            bh_ar_list = list(fin["data"].get("ar_customers") or [])
            obs_margin_pct = _to_decimal(bh_gm1)
            obs_inversion_cnt = sum(
                1
                for item in active_alerts
                if item.get("category") == "price_inversion_margin_bleed"
            )

            dim = (
                runtime.waterfall_split_dimension
                if runtime is not None
                else _DEFAULT_SPLIT_DIMENSION
            )
            ratio_max = (
                min(runtime.missing_cost_sales_ratio_max, _HARD_MAX_MISSING_COST_RATIO)
                if runtime is not None
                else _HARD_MAX_MISSING_COST_RATIO
            )
            wf_payload = {}
            if baseline and not (
                filters.sku or filters.category or filters.dim_node or filters.warehouse
            ):
                wf = compute_gross_margin_waterfall_db(
                    session,
                    viewer.tenant_id,
                    baseline_period=base_m,
                    current_period=cur_m,
                    split_dimension=dim,
                    max_missing_cost_sales_ratio=ratio_max,
                )
                wf_payload = dict(wf.to_internal_payload())
            raw_wf_delta = (
                wf_payload.get("delta_gross_margin_cents")
                if wf_payload.get("delta_gross_margin_cents") is not None
                else wf_payload.get("total_delta_cents")
            )
            wf_delta_c = raw_wf_delta if wf_payload.get("computable") else None
            wf_base_c = (
                wf_payload.get("baseline_gross_margin_cents")
                if wf_payload.get("computable")
                else None
            )
            base_rate = _to_decimal(baseline.get("gross_margin_one_pct"))
            margin_delta = (
                obs_margin_pct - base_rate
                if obs_margin_pct is not None and base_rate is not None
                and fk.get("cost_coverage_status") in {"complete", "partial"}
                and baseline.get("cost_coverage_status") in {"complete", "partial"}
                else None
            )
            wf_rate_pct_str = ""
            if (
                wf_delta_c is not None
                and wf_base_c is not None
                and int(wf_base_c) != 0
            ):
                wf_pct = (Decimal(int(wf_delta_c)) * Decimal(100)) / Decimal(abs(int(wf_base_c)))
                wf_sign = "+" if wf_pct > 0 else ""
                wf_rate_pct_str = f"毛利额较上月 {wf_sign}{wf_pct.quantize(Decimal('0.1'))}%"

            gm1_tone: Literal["good", "warn", "bad", "neutral"] = (
                "warn"
                if obs_margin_pct is None
                else (
                    "bad"
                    if obs_margin_pct < Decimal("10")
                    else ("warn" if obs_margin_pct < Decimal("15") else "good")
                )
            )
            gm1_sub_parts: list[str] = []
            if fk.get("cost_coverage_status") == "partial":
                gm1_sub_parts.append(
                    f"仅已核成本行 {fk.get('covered_cost_rows')}/{fk.get('total_cost_rows')}"
                )
            if bh_gp1 is not None:
                gm1_sub_parts.append(f"毛利一 {_fmt_wan(bh_gp1)}")
            if margin_delta is not None:
                gm1_sub_parts.append(f"毛利率较上月 {margin_delta:+.2f} 个百分点")
            if not baseline:
                gm1_sub_parts.append("未对齐完整可比月，毛利环比待核")
            elif margin_delta is None:
                gm1_sub_parts.append("缺少可比成本数据，毛利率环比待核")
            if wf_rate_pct_str:
                bullets.append(f"【月度毛利额】{wf_rate_pct_str}。")
            elif ret_dec is not None and ret_dec >= Decimal("1"):
                gm1_sub_parts.append("按退货前口径、未扣销退")
            metrics.append(
                AdvisorMetric(
                    label="前台毛利率",
                    value=_fmt_pct(bh_gm1),
                    sub=" · ".join(gm1_sub_parts) or "交易成本待核",
                    tone=gm1_tone,
                    signal=(
                        AdvisorSignal(
                            code="gross_margin_rate", denominator="covered_sales",
                            delta=margin_delta, high_risk=obs_margin_pct < 15,
                        )
                        if obs_margin_pct is not None and fk.get("cost_coverage_status")
                        in {"complete", "partial"} else None
                    ),
                )
            )
            if obs_margin_pct is not None and obs_margin_pct < Decimal("15"):
                pain_points.append(f"前台毛利率偏薄（{_fmt_pct(obs_margin_pct)}）")
            if wf_delta_c is not None and int(wf_delta_c) < 0:
                pain_points.append(f"月度毛利环比缩水 {_fmt_wan(abs(int(wf_delta_c)))}")
            if obs_inversion_cnt > 0:
                pain_points.append(f"存在 {obs_inversion_cnt} 项价格倒挂/卖亏本预警")

            # 费用/毛利二与应收欠款
            if bh_fee_rate is not None or bh_gp2 is not None:
                fee_dec = _to_decimal(bh_fee_rate)
                metrics.append(
                    AdvisorMetric(
                        label="期间费用 / 费销比",
                        value=(
                            _fmt_pct(bh_fee_rate)
                            if fee_dec is not None
                            else _fmt_wan(bh_fee_total)
                        ),
                        sub=(
                            f"费用 {_fmt_wan(bh_fee_total)}"
                            + (f" · 毛利二 {_fmt_wan(bh_gp2)}" if bh_gp2 is not None else "")
                        ),
                        tone=(
                            "bad"
                            if (
                                (bh_gp2 is not None and int(bh_gp2) < 0)
                                or (fee_dec is not None and fee_dec >= Decimal("12"))
                            )
                            else (
                                "warn"
                                if (fee_dec is not None and fee_dec >= Decimal("8"))
                                else "neutral"
                            )
                        ),
                    )
                )
                if bh_gp2 is not None and int(bh_gp2) < 0:
                    pain_points.append(f"扣完费用毛利二为负（{_fmt_wan(bh_gp2)}）")
                elif fee_dec is not None and fee_dec >= Decimal("10"):
                    pain_points.append(f"期间费销比偏高（{_fmt_pct(fee_dec)}）")
            else:
                blindspots.append("期间费用台账未接入（毛利二暂待核）")

            if bh_ar_total is not None and int(bh_ar_total) > 0:
                ar_ratio_pct: Decimal | None = None
                if net_sales_c is not None and int(net_sales_c) > 0:
                    ar_ratio_pct = (Decimal(int(bh_ar_total)) * Decimal(100)) / Decimal(
                        int(net_sales_c)
                    )
                ar_tone: Literal["good", "warn", "bad", "neutral"] = (
                    "bad"
                    if (ar_ratio_pct is not None and ar_ratio_pct >= Decimal("60"))
                    else (
                        "warn"
                        if (ar_ratio_pct is not None and ar_ratio_pct >= Decimal("30"))
                        else "neutral"
                    )
                )
                metrics.append(
                    AdvisorMetric(
                        label="应收欠款占比",
                        value=(
                            _fmt_pct(ar_ratio_pct)
                            if ar_ratio_pct is not None
                            else _fmt_wan(bh_ar_total)
                        ),
                        sub=(
                            f"应收余额 {_fmt_wan(bh_ar_total)}"
                            f"（快照日 {fk.get('ar_snapshot_date')}）"
                        ),
                        tone=ar_tone,
                    )
                )
                if ar_ratio_pct is not None and ar_ratio_pct >= Decimal("30"):
                    pain_points.append(
                        f"应收欠款占本期净销 {_fmt_pct(ar_ratio_pct)}（{_fmt_wan(bh_ar_total)}）"
                    )
            elif bh_ar_total is None:
                blindspots.append(f"截至 {filters.as_of_date} 缺少有效应收快照，欠款占比待核")

            # 口径披露与三因子毛利瀑布/最弱分部证据
            if (
                returns_c is not None
                and int(returns_c) > 0
                and ret_dec is not None
                and ret_dec >= Decimal("3")
            ):
                bullets.append(
                    f"【销退与毛利口径核对】本期销退 {_fmt_yuan(returns_c)}"
                    f"（销退率 {_fmt_pct(ret_dec)}），而前台毛利一（{_fmt_yuan(bh_gp1)}）"
                    f"按退货前销售（{_fmt_yuan(gross_sales_c)}）核算、尚未扣减退货毛利回冲，"
                    "真实利润比账面毛利更薄。"
                )
            if wf_payload.get("computable"):
                bullets.append(
                    f"【月度毛利三因子拆解（{base_m} → {cur_m}）】"
                    f"销量变化 {_fmt_yuan(wf_payload.get('scale_effect_cents'))} · "
                    f"品项结构变化 {_fmt_yuan(wf_payload.get('mix_effect_cents'))} · "
                    f"单品毛利率变化 {_fmt_yuan(wf_payload.get('margin_rate_effect_cents'))}。"
                )
            dim_margins = list(fin["data"].get("dimension_margins") or [])
            dim_margins_sorted = sorted(
                [d for d in dim_margins if d.get("gross_margin_one_pct") is not None],
                key=lambda x: float(x.get("gross_margin_one_pct") or 999.0),
            )
            for dm in dim_margins_sorted[:2]:
                dm_net = _fmt_wan(dm.get("net_sales_cents"))
                bullets.append(
                    f"分部毛利偏低【{dm.get('node_name')}】：净销 {dm_net}，"
                    f"毛利一 {_fmt_wan(dm.get('gross_profit_one_cents'))}"
                    f"（{_fmt_pct(dm.get('gross_margin_one_pct'))}）。"
                )
            for ar in bh_ar_list[:2]:
                ar_amt = _fmt_yuan(ar.get("balance_cents"))
                bullets.append(
                    f"重点欠款客户【{ar.get('customer_name')}】：欠款 {ar_amt}"
                    f"（截至 {ar.get('snapshot_date') or '—'}）。"
                )

        # 门店流失/活跃 + 临期滞销 + 高危预警（严格按岗位权限）
        bh_act_t = int(life.get("active") or 0)
        bh_new_t = int(life.get("new") or 0)
        bh_sil_t = int(life.get("silent") or 0)
        bh_chu_t = int(life.get("churn_risk") or 0)
        bh_silent_tot = bh_sil_t + bh_chu_t
        tot_life = bh_act_t + bh_new_t + bh_silent_tot
        churn_pct = (
            (Decimal(bh_silent_tot) * Decimal(100)) / Decimal(tot_life)
            if tot_life > 0
            else None
        )
        churn_tone: Literal["good", "warn", "bad", "neutral"] = (
            "bad"
            if (churn_pct is not None and churn_pct >= Decimal("30"))
            else ("warn" if bh_silent_tot > 0 else "good")
        )
        metrics.append(
            AdvisorMetric(
                label="沉默/流失门店占比",
                value=_fmt_pct(churn_pct) if churn_pct is not None else f"{bh_silent_tot} 家",
                sub=f"沉默 {bh_sil_t} · 流失风险 {bh_chu_t}（活跃 {bh_act_t + bh_new_t} 家）",
                tone=churn_tone,
                signal=(
                    AdvisorSignal(
                        code="store_churn_rate", denominator="stores", high_risk=churn_pct >= 20
                    )
                    if churn_pct is not None and net_sales_c is not None else None
                ),
            )
        )
        if churn_pct is not None and churn_pct >= Decimal("20"):
            pain_points.append(
                f"沉默与流失风险店占比 {_fmt_pct(churn_pct)}（共 {bh_silent_tot} 家）"
            )

        if is_staff:
            proc = query_procurement(session, viewer, filters).model_dump(mode="json")
            _assert_clean_for_role(proc, role)
            pk_inv = proc["data"].get("kpi") or {}
            near_cnt = int(pk_inv.get("near_expiry") or 0)
            dead_lots = int(pk_inv.get("expired_dead_stock_lots") or 0)
            over_cnt = int(pk_inv.get("overstock_risk") or 0)
            low_cnt = int(pk_inv.get("stockout_risk") or 0)
            if (near_cnt + dead_lots + over_cnt + low_cnt) > 0:
                metrics.append(
                    AdvisorMetric(
                        label="临期/积压/缺货风险",
                        value=f"{near_cnt + dead_lots} 临期死货",
                        sub=f"积压 {over_cnt} 项 · 缺货 {low_cnt} 项",
                        tone="bad" if (near_cnt + dead_lots) > 0 else "warn",
                    )
                )
                if (near_cnt + dead_lots) > 0:
                    pain_points.append(
                        f"库内临期 {near_cnt} 项、已过期死货 {dead_lots} 批"
                    )

        metrics.append(
            AdvisorMetric(
                label="待处理风险预警",
                value=f"{act_cnt} 项",
                sub=f"高危 {crit_cnt} 项",
                tone="bad" if crit_cnt > 0 else ("warn" if act_cnt > 0 else "good"),
            )
        )
        if crit_cnt > 0:
            pain_points.append(f"当前待处理高危预警 {crit_cnt} 项（共 {act_cnt} 项）")

        for item in active_alerts[:3]:
            sev_zh = "高危" if item.get("severity") == "critical" else "关注"
            amt_txt = (
                f"（涉及 {_fmt_yuan(item.get('impact_cents'))}）"
                if (can_fin and item.get("impact_cents") is not None)
                else ""
            )
            ent_name = str(item.get("entity_name") or "").strip()
            ent_tag = f"【{ent_name}】" if ent_name else ""
            bullets.append(
                f"[{sev_zh}·{item.get('category_label')}]{ent_tag} "
                f"{item.get('title')}{amt_txt} — 建议：{item.get('suggested_action')}"
            )
        if blindspots:
            bullets.append(f"【数据盲区提醒】{'；'.join(blindspots)}，补齐后可进一步穿透真实净利。")

        raw_dist_rate = dist.get("distribution_rate")
        dist_pct_txt = (
            _fmt_pct(Decimal(str(raw_dist_rate)) * Decimal(100))
            if raw_dist_rate is not None
            else "待核"
        )
        if net_sales_c is None:
            polish_base_reply = (
                f"当前区间（{period_span}）缺少完整的销售或退货数据，"
                "净销售与整体经营趋势待核。请先核实账本覆盖日期。"
            )
        elif pain_points:
            polish_base_reply = (
                f"本机已完成多维经营体检（{period_span}，铺货率 {dist_pct_txt}），"
                f"查出 {len(pain_points)} 处主要经营症结，重点包括："
                f"{'；'.join(pain_points[:4])}{'等' if len(pain_points) > 4 else ''}。"
            )
        else:
            polish_base_reply = (
                f"本机已完成多维经营体检（{period_span}，净销售 {_fmt_yuan(net_sales_c)}，"
                f"铺货率 {dist_pct_txt}），当前未触发明显高危红线，但仍建议核查费用台账与返利口径。"
            )
        doc_refs = _collect_doc_refs_from_alerts(active_alerts, limit=4)
        actions = [
            AdvisorAction(label="去处理高危预警", kind="tab", target="alerts"),
            *(
                [AdvisorAction(label="看毛利与欠款明细", kind="tab", target="finance")]
                if can_fin
                else []
            ),
            AdvisorAction(label="看生意为什么涨跌", kind="drawer_attribution", target=""),
        ]
        disclosure = (
            f"全盘经营体检（{period_span} · 截数 {filters.as_of_date}）· "
            "已联动核查销售环比、销退、预警、门店流失与库存"
            + ("及毛利/费用/应收" if can_fin else "（财务口径按岗位隔离）")
        )

    # ── 3. 经营预警雷达 ─────────────────────────────────────────────────────────
    elif intent == "alerts":
        radar = query_alert_radar(session, viewer, filters)
        _assert_clean_for_role(radar, role)
        s = radar.get("summary") or {}
        act_cnt = int(s.get("active_count") or 0)
        crit_cnt = int(s.get("critical_count") or 0)
        fu_cnt = int(s.get("follow_up_count") or 0)
        active_list: list[dict[str, Any]] = list(radar.get("active_alerts") or [])
        inv_cnt = sum(
            1 for item in active_list if item.get("category") == "price_inversion_margin_bleed"
        )
        if can_fin:
            obs_inversion_cnt = inv_cnt
        # 预警含成本/倒挂/核算影响金额时强制仅限本地，绝不外发外部大模型
        intent_allows_polish = False

        _stock_profit_cats = {
            "price_inversion_margin_bleed",
            "near_expiry_unsellable",
            "expired_dead_stock_writeoff",
        }
        # 倒挂、库存货值、人员异动、预计损失分项展示；同店或同一订单可能重复出现。
        impact_metrics = [
            AdvisorMetric(
                label=label, value=_fmt_wan(s[field]), sub=_fmt_yuan(s[field]), tone="warn"
            )
            for field, label, visible in (
                ("profit_loss_impact_cents", "价格倒挂损失", can_fin),
                ("inventory_value_impact_cents", "风险库存货值", can_scm_cost),
                ("sales_drop_impact_cents", "人员异动销售下滑", True),
                ("estimated_profit_impact_cents", "大户预计月毛利流失", can_fin),
                ("estimated_sales_impact_cents", "大户预计月销影响", True),
            )
            if visible and s.get(field)
        ]
        metrics = [
            AdvisorMetric(
                label="待处理风险",
                value=f"{act_cnt} 项",
                sub=f"其中高危 {crit_cnt} 项",
                tone="bad" if crit_cnt > 0 else ("warn" if act_cnt > 0 else "good"),
            ),
            *impact_metrics,
            AdvisorMetric(
                label="已派人跟进",
                value=f"{fu_cnt} 项",
                sub=f"已办完 {_fmt_int(s.get('handled_count'))} 项",
                tone="good" if fu_cnt > 0 else "neutral",
            ),
        ]

        if act_cnt == 0:
            polish_base_reply = (
                f"截至 {radar.get('as_of_date') or filters.as_of_date}，"
                "当前权限下没有待处理的风险预警。"
            )
        else:
            cats = [
                f"{c['label']} {c['count']} 项"
                for c in (radar.get("categories") or [])
                if int(c.get("count") or 0) > 0
            ]
            imp_part = " 各项影响金额单列，不作合计。" if impact_metrics else ""
            polish_base_reply = (
                f"截至 {radar.get('as_of_date') or filters.as_of_date}，"
                f"共查到 {act_cnt} 项待处理风险（其中高危 {crit_cnt} 项）。"
            )
            local_reply_suffix = f"{imp_part} 主要是：{'、'.join(cats) or '见下方明细'}。"
            for item in active_list[:5]:
                sev_zh = "高危" if item.get("severity") == "critical" else "关注"
                cat = item.get("category")
                show_item_amt = item.get("impact_cents") is not None and (
                    cat not in _stock_profit_cats
                    or (can_scm_cost and (can_fin or cat != "price_inversion_margin_bleed"))
                )
                amt_txt = (
                    f"（涉及 {_fmt_yuan(item.get('impact_cents'))}）"
                    if show_item_amt
                    else ""
                )
                bullets.append(
                    f"[{sev_zh}·{item.get('category_label')}] {item.get('title')}{amt_txt} — "
                    f"建议：{item.get('suggested_action')}"
                )
            doc_refs = _collect_doc_refs_from_alerts(active_list, limit=4)

        actions = [
            AdvisorAction(label="去处理风险预警", kind="tab", target="alerts"),
            AdvisorAction(
                label="看今天先办哪几件事", kind="ask", target="今天先办哪几件事最要紧？"
            ),
        ]
        safe_tool_rows = [
            {
                "active_count": act_cnt,
                "critical_count": crit_cnt,
                "follow_up_count": fu_cnt,
                "handled_count": int(s.get("handled_count") or 0),
            }
        ]

    # ── 4. 营收波动归因 ─────────────────────────────────────────────────────────
    elif intent == "attribution":
        attr = query_attribution(session, viewer, filters)
        _assert_clean_for_role(attr, role)
        cur_c = attr.get("current_cents")
        base_c = attr.get("baseline_cents")
        delta_c = attr.get("delta_cents")
        chg_pct = attr.get("change_pct")
        facts = list(attr.get("verified_facts") or [])
        causes = list(attr.get("unverified_causes") or [])

        metrics = [
            AdvisorMetric(
                label="本期销售额",
                value=_fmt_wan(cur_c),
                sub=_fmt_yuan(cur_c),
                tone="neutral",
            ),
            AdvisorMetric(
                label="上期销售额",
                value=_fmt_wan(base_c),
                sub=_fmt_yuan(base_c),
                tone="neutral",
            ),
            AdvisorMetric(
                label="比上期涨跌",
                value=_fmt_wan(delta_c),
                sub=f"环比 {_fmt_pct(chg_pct)}",
                signal=(
                    AdvisorSignal(
                        code="revenue_mom", denominator="baseline_net_sales",
                        delta=_to_decimal(chg_pct),
                    )
                    if chg_pct is not None else None
                ),
                tone="good" if (delta_c or 0) >= 0 else "bad",
            ),
            AdvisorMetric(
                label="一线现场事实",
                value=f"{len(facts)} 条",
                sub=f"还有 {len(causes)} 项待确认",
                tone="good" if facts else "warn",
            ),
        ]
        delta_dec = _to_decimal(delta_c)
        if delta_dec is None:
            dir_desc = "涨跌待核"
        elif delta_dec > 0:
            dir_desc = f"多卖了 {_fmt_yuan(delta_dec)}（环比增长 {_fmt_pct(chg_pct)}）"
        elif delta_dec < 0:
            abs_pct = abs(Decimal(str(chg_pct))) if chg_pct is not None else None
            dir_desc = f"少卖了 {_fmt_yuan(abs(delta_dec))}（环比下降 {_fmt_pct(abs_pct)}）"
        else:
            dir_desc = f"基本持平（环比 {_fmt_pct(chg_pct)}）"
        polish_base_reply = (
            f"这段时间（{period_span}）实际卖了 {_fmt_yuan(cur_c)}，比上期（{_fmt_yuan(base_c)}）"
            f"{dir_desc}；一线现场事实 {len(facts)} 条，还有 {len(causes)} 项待现场确认。"
        )
        raw_summary = str(attr.get("summary_text") or "").strip()
        if raw_summary and raw_summary != polish_base_reply:
            bullets.append(f"核查小结：{raw_summary}")
        for f_item in facts[:3]:
            bullets.append(f"一线已核【{f_item.get('customer_name')}】：{f_item.get('fact_text')}")
            for lnk in (f_item.get("order_links") or [])[:2]:
                ref = _extract_doc_ref(lnk.get("detail_url"))
                if ref and len(doc_refs) < 4:
                    doc_refs.append(
                        AdvisorDocRef(
                            label=str(lnk.get("doc_no") or ref.split(":", 1)[-1]),
                            doc_ref=ref,
                            doc_type=_doc_type_of(ref),
                        )
                    )
        for c_txt in causes[:2]:
            bullets.append(f"待现场确认：{c_txt}")

        actions = [
            AdvisorAction(label="展开涨跌明细", kind="drawer_attribution", target=""),
            AdvisorAction(label="看最近几周走势", kind="tab", target="weekly"),
        ]
        safe_tool_rows = [
            {
                "current_cents": cur_c,
                "baseline_cents": base_c,
                "delta_cents": delta_c,
                "change_pct": chg_pct,
                "verified_fact_count": len(facts),
                "unverified_cause_count": len(causes),
            }
        ]
        disclosure = str((attr.get("disclosure") or {}).get("caliber_note") or disclosure)

    # ── 5. 今日要办与决策闭环（admin 无业务决策卡归属，在真实 admin RLS 下聚合高危预警与脏点）──
    elif intent == "today_actions":
        eff_day = date.fromisoformat(filters.as_of_date)
        if role == "admin":
            radar_adm = query_alert_radar(session, viewer, filters)
            dirty_adm = scan_master_dirty_db(session, viewer.tenant_id, as_of_date=eff_day)
            al_list = list(radar_adm.get("active_alerts") or [])
            al_sum = radar_adm.get("summary") or {}
            act_cnt = int(al_sum.get("active_count") or 0)
            crit_cnt = int(al_sum.get("critical_count") or 0)
            dirty_cnt = len(dirty_adm.findings)
            blk_cnt = dirty_adm.blocking_count
            metrics = [
                AdvisorMetric(
                    label="待处理风险",
                    value=f"{act_cnt} 项",
                    sub=f"其中高危 {crit_cnt} 项",
                    tone="bad" if crit_cnt > 0 else ("warn" if act_cnt > 0 else "good"),
                ),
                AdvisorMetric(
                    label="账本待修错漏",
                    value=f"{dirty_cnt} 项",
                    sub=f"必须先修 {blk_cnt} 项",
                    tone="bad" if blk_cnt > 0 else ("warn" if dirty_cnt > 0 else "good"),
                ),
            ]
            polish_base_reply = (
                f"截至 {eff_day.isoformat()}，管理员优先处理项：待处理风险 {act_cnt} 项"
                f"（高危 {crit_cnt} 项）、账本错漏 {dirty_cnt} 项（必须先修 {blk_cnt} 项）。"
            )
            local_reply_suffix = (
                "（说明：系统管理员不负责具体业务签收，"
                "如需处理具体业务待办，请切到老板/财务/运营/仓配账号。）"
            )
            for item in al_list[:3]:
                bullets.append(
                    f"[风险·{item.get('category_label')}] {item.get('title')} — "
                    f"建议：{item.get('suggested_action')}"
                )
            for d_item in list(dirty_adm.todo_ranked)[:2]:
                d_lbl = _DIRTY_CHECK_ZH.get(d_item.check_id, "账本数据核对")
                bullets.append(f"[账本错漏·{d_lbl}] {d_item.detail}")
            doc_refs = _collect_doc_refs_from_alerts(al_list, limit=3)
            actions = [
                AdvisorAction(label="去处理风险预警", kind="tab", target="alerts"),
                AdvisorAction(label="去看账本健康页", kind="tab", target="data-ontology"),
            ]
            # 管理员汇总可能涉及财务高危预警，保守仅限本地
            intent_allows_polish = False
            safe_tool_rows = [
                {
                    "active_count": act_cnt,
                    "critical_count": crit_cnt,
                    "dirty_count": dirty_cnt,
                    "blocking_count": blk_cnt,
                }
            ]
        else:
            cap = (
                min(MAX_DAILY_PUSH_CAP, runtime.daily_push_cap)
                if runtime is not None
                else MAX_DAILY_PUSH_CAP
            )
            todo_role = "boss" if role == "admin" else role
            report = get_role_home_today_todos(
                session,
                viewer.tenant_id,
                role=todo_role,
                user_id=viewer.user_id,
                as_of_date=eff_day,
                daily_push_cap=cap,
                unlocked_capability_bits=(
                    runtime.unlocked_card_bits if runtime is not None else None
                ),
                allow_admin_role_lens=bool(
                    (lens_switched and authenticated_role in {"boss", "admin"})
                    or (authenticated_role == "admin" and todo_role == "boss")
                ),
            )
            raw_items = list(report.items)
            # 非财务岗位（ops/scm/sales）过滤纯财务倒挂/费用信号，并对残余文案剥离成本/毛利明细
            fin_only_codes = frozenset(
                {"S4", "sf_06", "sf_06_verified_cost_inversion_and_near_expiry"}
            )
            items_raw = (
                raw_items
                if can_fin
                else [it for it in raw_items if str(it.signal_code or "") not in fin_only_codes]
            )
            ovd_cnt = sum(1 for it in items_raw if it.is_overdue)
            metrics = [
                AdvisorMetric(
                    label="今日待办项",
                    value=f"{len(items_raw)} 项",
                    sub=f"岗位上限 {report.effective_push_cap} 项",
                    tone="warn" if items_raw else "good",
                ),
                AdvisorMetric(
                    label="已逾期未闭环",
                    value=f"{ovd_cnt} 项",
                    sub="建议优先处理",
                    tone="bad" if ovd_cnt > 0 else "good",
                ),
            ]
            if not items_raw:
                if lens_switched and role == "sales":
                    polish_base_reply = (
                        f"当前由老板/管理账号切换至【{role_label}】视角，本账号未绑定具体销售片区，"
                        f"截至 {eff_day.isoformat()} 暂无个人待办；"
                        "如需看具体业务员待办，请用对应业务员账号登录。"
                    )
                else:
                    polish_base_reply = (
                        f"截至 {eff_day.isoformat()}，今天没有挂着等拍板的待办事项。"
                    )
            else:
                polish_base_reply = (
                    f"截至 {eff_day.isoformat()}，今天有 {len(items_raw)} 件事要先办"
                    f"（其中 {ovd_cnt} 件已经超期了）。"
                )
                for it in items_raw[:5]:
                    raw_title = str(it.title or "")
                    raw_detail = str(it.detail or "")
                    if role == "sales":
                        title = sanitize_sales_todo_text(raw_title)
                        detail = SALES_SAFE_TODO_DETAIL
                    elif not can_fin:
                        title = sanitize_sales_todo_text(raw_title)
                        role_leak_re = _OPS_TEXT_LEAK_RE if role == "ops" else _SCM_TEXT_LEAK_RE
                        has_fin_hint = (
                            bool(role_leak_re.search(raw_detail))
                            or "毛利" in raw_detail
                            or "倒挂" in raw_detail
                            or (role == "ops" and "货值" in raw_detail)
                        )
                        if has_fin_hint:
                            detail = (
                                "请结合业务权限在看板核查对应单据并跟进处理"
                                "（财务与成本测算仅对老板/财务开放）。"
                            )
                        else:
                            detail = raw_detail
                    else:
                        title = raw_title
                        detail = raw_detail
                    # 仅财务/老板/管理员展示金额，防非财务岗位经行动单金额侧漏
                    amt_part = (
                        f"，涉及金额 {_fmt_yuan(it.amount_cents)}"
                        if (can_fin and it.amount_cents is not None)
                        else ""
                    )
                    due_part = f"（截止 {it.due_date}）" if it.due_date else ""
                    tag_zh = "已超期" if it.is_overdue else "今日优先"
                    bullets.append(
                        f"[{tag_zh}] {title}{due_part}{amt_part} — {detail}"
                    )
            actions = [
                AdvisorAction(label="打开今日要办工作台", kind="link", target="/v2"),
                AdvisorAction(label="查看风险预警", kind="tab", target="alerts"),
            ]
            safe_tool_rows = [
                {
                    "todo_count": len(items_raw),
                    "overdue_count": ovd_cnt,
                }
            ]

    # ── 6. 商品动销与客户结构 ───────────────────────────────────────────────────
    elif intent == "top_products_customers":
        prod = query_products(session, viewer, filters).model_dump(mode="json")
        ops = query_operations(session, viewer, filters).model_dump(mode="json")
        _assert_clean_for_role(prod, role)
        _assert_clean_for_role(ops, role)
        pk = prod["data"].get("kpi") or {}
        ok = ops["data"].get("kpi") or {}
        pareto = list(prod["data"].get("pareto") or [])
        warns = list(ops["data"].get("warning_stores") or [])
        opp_stores = list(prod["data"].get("sku_gap_opportunity_stores") or [])

        ord_t_raw = ok.get("ordered_terminal_count")
        tot_t_raw = ok.get("total_terminals")
        sil_raw = ok.get("silent_terminals")
        chu_raw = ok.get("churn_risk_terminals")
        sil_chu_val: int | None = (
            int(sil_raw) + int(chu_raw)
            if (sil_raw is not None and chu_raw is not None)
            else None
        )
        metrics = [
            AdvisorMetric(
                label="动销商品数",
                value=_fmt_num(pk.get("active_sku_count"), " 品"),
                sub=f"A类 {_fmt_int(pk.get('a_count'))} · B类 {_fmt_int(pk.get('b_count'))}",
                tone="neutral",
            ),
            AdvisorMetric(
                label="整体铺货率",
                signal=(
                    AdvisorSignal(code="sku_distribution_rate", denominator="stores")
                    if pk.get("overall_distribution_pct") is not None
                    and pk.get("active_sku_count") else None
                ),
                value=_fmt_pct(pk.get("overall_distribution_pct")),
                sub=f"开单门店 {_fmt_int(ord_t_raw)}/{_fmt_int(tot_t_raw)}",
                tone="good",
            ),
            AdvisorMetric(
                label="沉默/流失店",
                value=_fmt_int(sil_chu_val, " 家"),
                sub=f"沉默 {_fmt_int(sil_raw)} · 流失风险 {_fmt_int(chu_raw)}",
                tone="warn" if warns else "good",
            ),
            AdvisorMetric(
                label="补品机会店",
                value=f"{len(opp_stores)} 家",
                sub="已开单但缺主力 A 品",
                tone="neutral",
            ),
        ]

        top3_names = "、".join(
            f"{p.get('product_name') or '未命名商品'}（{_fmt_wan(p.get('net_sales_cents'))}）"
            for p in pareto[:3]
        )
        # 基础摘要只含脱敏数值，商品名仅留本地后缀，绝不外发给外部 LLM
        polish_base_reply = (
            f"本期共动销 {_fmt_int(pk.get('active_sku_count'))} 个商品，整体铺货率 "
            f"{_fmt_pct(pk.get('overall_distribution_pct'))}，TOP3 畅销品合计占比 "
            f"{_fmt_pct(pk.get('top3_concentration_pct'))}，沉默与流失预警门店 "
            f"{_fmt_int(sil_chu_val, ' 家')}。"
        )
        local_reply_suffix = f" 头部畅销品：{top3_names}。" if top3_names else " 暂无动销商品记录。"

        for p in pareto[:3]:
            p_net = _fmt_yuan(p.get("net_sales_cents"))
            p_share = _fmt_pct(p.get("share_pct"))
            p_name = p.get("product_name") or "未命名商品"
            p_abc = p.get("abc_class") or "—"
            bullets.append(
                f"主力商品【{p_name}】（{p_abc}类）："
                f"净销 {p_net}（占比 {p_share}），"
                f"铺货 {_fmt_int(p.get('ordered_terminals'))} 家店。"
            )
        for w in warns[:3]:
            w_node = w.get("dim_node_name") or "未分组"
            w_hist = _fmt_yuan(w.get("hist_sales_cents"))
            bullets.append(
                f"沉默/流失重点店【{w.get('customer_name') or '未命名客户'}】（{w_node}）："
                f"已 {_fmt_int(w.get('days_since_last'))} 天未下单，历史采购 {w_hist}。"
            )
            ref = _extract_doc_ref(w.get("detail_url"))
            if ref and len(doc_refs) < 3:
                d_no = w.get("last_doc_no") or ref.split(":", 1)[-1]
                c_short = str(w.get("customer_name") or "")[:8]
                doc_refs.append(
                    AdvisorDocRef(
                        label=f"{d_no}（{c_short}）",
                        doc_ref=ref,
                        doc_type=_doc_type_of(ref),
                    )
                )
        if opp_stores:
            top_opp = opp_stores[0]
            missing = "、".join((top_opp.get("missing_a_names") or [])[:2])
            opp_amt = _fmt_wan(top_opp.get("period_sales_cents"))
            bullets.append(
                f"铺货机会提醒：共 {len(opp_stores)} 家已开单门店缺主力 A 品，"
                f"例如【{top_opp.get('customer_name') or '未命名客户'}】本期采购 {opp_amt}，"
                f"缺 {missing or '主力A品'}。"
            )
        actions = [
            AdvisorAction(label="进入商品动销页", kind="tab", target="products"),
            AdvisorAction(label="进入门店与区域页", kind="tab", target="operations"),
        ]
        safe_tool_rows = [
            {
                "active_sku_count": pk.get("active_sku_count"),
                "overall_distribution_pct": pk.get("overall_distribution_pct"),
                "top3_concentration_pct": pk.get("top3_concentration_pct"),
                "warning_store_count": sil_chu_val,
            }
        ]
        disclosure = str(prod["disclosure"].get("caliber_note") or disclosure)

    # ── 7. 库存与临期死货（永不外发 LLM；sales 无成本；ops 无库存估值）──────────
    elif intent == "inventory_expiry" and previous_store:
        # 切换到库存意图仍核验原店。仓库库存不能作为门店实盘或缺货原因。
        store_ck, store_nm, _, named_sku = _resolve_advisor_diag_target(
            session, viewer.tenant_id, message, previous_store=previous_store,
            as_of_date=date.fromisoformat(filters.as_of_date),
        )
        if store_ck:
            matched_sku = named_sku or filters.sku
            polish_base_reply = (
                f"「{store_nm}」的缺货原因待核。当前账本只记录仓库库存，"
                "请先核对门店实盘、最近一次到货和补货申请。"
            )
        else:
            matched_sku = None
            polish_base_reply = "当前权限下没有可见门店与上轮目标匹配，请重新指定门店。"
        disclosure = "仓库库存不能证明门店是否缺货。"
    elif intent == "inventory_expiry":
        eff_day = date.fromisoformat(filters.as_of_date)
        if not is_staff:
            concept = stock_health_alerts(session, viewer.tenant_id, as_of_date=eff_day)
            items_s = list(concept.items)[:5]
            metrics = [
                AdvisorMetric(
                    label="可售提醒项",
                    value=f"{len(concept.items)} 项",
                    sub="仅展示可售数量",
                    tone="warn" if concept.items else "good",
                )
            ]
            polish_base_reply = (
                f"截至 {eff_day.isoformat()}，查到 {len(concept.items)} 条可售库存状态提醒"
                "（当前岗位仅展示商品可售数量与缺货状态）。"
            )
            for st_it in items_s:
                st_av = _fmt_num(st_it.get("available"))
                st_lb = st_it.get("status") or "关注"
                bullets.append(
                    f"【{st_it.get('product_name') or st_it.get('sku')}】"
                    f"可售 {st_av}，状态：{st_lb}。"
                )
            actions = [AdvisorAction(label="查看商品动销", kind="tab", target="products")]
            disclosure = concept.disclosure.caliber_note
        else:
            proc = query_procurement(session, viewer, filters).model_dump(mode="json")
            _assert_clean_for_role(proc, role)
            pk = proc["data"].get("kpi") or {}
            dead = proc["data"].get("expired_dead_stock") or {}
            exp_rep = evaluate_expiry_clearance(
                session,
                viewer.tenant_id,
                as_of_date=eff_day,
                rule=(runtime.expiry_tier_rule if runtime is not None else None),
                discount_assumptions=(
                    runtime.clearance_discount_assumptions if runtime is not None else None
                ),
            )
            near_cnt = int(pk.get("near_expiry") or 0)
            dead_lots = int(pk.get("expired_dead_stock_lots") or 0)
            over_cnt = int(pk.get("overstock_risk") or 0)
            low_cnt = int(pk.get("stockout_risk") or 0)

            metrics = [
                AdvisorMetric(
                    label="真临期预警",
                    value=f"{near_cnt} 项",
                    sub=f"可售临期批次 {len(exp_rep.sellable_near_expiry)} 批",
                    tone="bad" if near_cnt > 0 else "good",
                ),
                AdvisorMetric(
                    label="过期死货待核销",
                    value=f"{dead_lots} 批",
                    sub=f"涉及 {_fmt_int(dead.get('sku_count'))} 品（已隔离）",
                    tone="bad" if dead_lots > 0 else "good",
                ),
                AdvisorMetric(
                    label="积压 / 缺货风险",
                    value=f"{over_cnt} / {low_cnt}",
                    sub="积压项 / 断货风险项",
                    tone="warn" if (over_cnt + low_cnt) > 0 else "good",
                ),
            ]
            if can_scm_cost:
                inv_val = pk.get("inventory_value_cents")
                metrics.insert(
                    0,
                    AdvisorMetric(
                        label="在库总估值",
                        value=_fmt_wan(inv_val),
                        sub=_fmt_yuan(inv_val) if inv_val is not None else "缺进价待核",
                        tone="neutral",
                    ),
                )
            val_part = (
                f"当前在库账面估值 {_fmt_yuan(pk.get('inventory_value_cents'))}，"
                if can_scm_cost
                else "当前岗位按件数统计库存健康，"
            )
            polish_base_reply = (
                f"截至 {eff_day.isoformat()}，{val_part}查出快过期风险 {near_cnt} 项、"
                f"已过期死货 {dead_lots} 批（已和正常可卖库存分开算）、"
                f"积压 {over_cnt} 项、缺货风险 {low_cnt} 项。"
            )
            for lot in list(exp_rep.sellable_near_expiry)[:3]:
                cost_part = (
                    f"，账面成本 {_fmt_yuan(lot.book_cost_cents)}"
                    if (can_scm_cost and lot.book_cost_cents is not None)
                    else ""
                )
                qty_txt = _fmt_num(lot.on_hand)
                bullets.append(
                    f"临期批次【{lot.product_name}】（{lot.warehouse_name}）："
                    f"剩 {lot.remaining_days} 天到期，在库 {qty_txt}{cost_part}。"
                )
            for ditem in (dead.get("items") or [])[:2]:
                d_exp = ditem.get("expiry_date") or "—"
                raw_d_qty = (
                    ditem.get("expired_qty")
                    if ditem.get("expired_qty") is not None
                    else ditem.get("qty")
                )
                d_qty = _fmt_num(raw_d_qty)
                bullets.append(
                    f"过期死货【{ditem.get('product_name')}】（{ditem.get('warehouse_name')}）："
                    f"到期日 {d_exp}，数量 {d_qty}，请尽快报损核销。"
                )
            actions = [
                AdvisorAction(label="进入采购与库存页", kind="tab", target="procurement"),
                AdvisorAction(label="查看临期抢救预警", kind="tab", target="alerts"),
            ]
            disclosure = str(proc["disclosure"].get("caliber_note") or disclosure)

    # ── 8. 应收回款与费用投产（仅 boss/finance/admin，永不外发 LLM）──────────────
    elif intent == "expenses":
        if not can_fin:
            engine_mode = "permission_denied"
            polish_base_reply = (
                f"当前岗位（{role_label}）无权查看客户应收欠款、费用台账及单品返利投产金额。"
                "该项受财务数据权限保护。"
            )
            bullets = ["如需核对费用或应收进度，请由老板或财务账号登录查看。"]
            actions = [AdvisorAction(label="看本期经营全貌", kind="tab", target="overview")]
        else:
            fin = query_finance(session, viewer, filters).model_dump(mode="json")
            exp = query_expenses_roi(session, viewer, filters).model_dump(mode="json")
            fk_fin = fin["data"].get("kpi") or {}
            ek = exp["data"].get("kpi") or {}
            ar_list = list(fin["data"].get("ar_customers") or [])
            # 严格区分「未接入应收表(None)」与「真实清零(0)」，并优先取全公司口径 ar_balance_cents
            ar_total: Any = fk_fin.get("ar_balance_cents")
            ar_snap = fk_fin.get("ar_snapshot_date")
            if ar_total is None and ar_list and ar_snap:
                valid_ar = [x.get("balance_cents") for x in ar_list]
                if all(v is not None for v in valid_ar):
                    ar_total = sum(int(v) for v in valid_ar)

            if ar_total is None:
                ar_sub = f"截至 {filters.as_of_date} 缺少有效应收快照，待核"
            elif ar_list:
                ar_sub = f"前 {len(ar_list)} 家重点余额（截数 {ar_snap or '—'}）"
            else:
                ar_sub = f"截数 {ar_snap or '—'}（当前清零）"

            bank_cnt = ek.get("bank_receipts_count")
            metrics = [
                AdvisorMetric(
                    label="期间总费用",
                    value=_fmt_wan(ek.get("total_fee_cents")),
                    sub=f"费销比 {_fmt_pct(ek.get('fee_rate_pct'))}",
                    tone="warn" if (ek.get("fee_rate_pct") or 0) > 10 else "neutral",
                ),
                AdvisorMetric(
                    label="应收欠款合计",
                    value=_fmt_wan(ar_total),
                    sub=ar_sub,
                    tone="warn" if (ar_total or 0) > 0 else "neutral",
                ),
                AdvisorMetric(
                    label="银行回单入账",
                    value=_fmt_wan(ek.get("bank_receipts_total_cents")),
                    sub=f"{_fmt_int(bank_cnt)} 笔回单",
                    tone="good",
                ),
            ]
            comp_rebate_c = ek.get("confirmed_comp_cents")
            recv_rebate_c = ek.get("receivable_cents")
            rebate_txt = ""
            if comp_rebate_c is not None or recv_rebate_c is not None:
                rebate_txt = (
                    f" 已核厂家返利补偿 {_fmt_yuan(comp_rebate_c)}"
                    f"（应收厂投 {_fmt_yuan(recv_rebate_c)}）。"
                )
            polish_base_reply = (
                f"这段时间（{period_span}）账本登记费用合计 {_fmt_yuan(ek.get('total_fee_cents'))}"
                f"（占销售额 {_fmt_pct(ek.get('fee_rate_pct'))}），"
                f"收到银行入账回单 {_fmt_int(bank_cnt)} 笔共 "
                f"{_fmt_yuan(ek.get('bank_receipts_total_cents'))}；"
                f"目前客户欠款合计 {_fmt_yuan(ar_total)}。{rebate_txt}"
            )
            for ar in ar_list[:3]:
                ar_amt = _fmt_yuan(ar.get("balance_cents"))
                bullets.append(
                    f"重点欠款客户【{ar.get('customer_name')}】：还欠 {ar_amt}"
                    f"（截至 {ar.get('snapshot_date') or '—'}）。"
                )
            for sroi in (exp["data"].get("sku_roi") or [])[:3]:
                f_amt = _fmt_yuan(sroi.get("fee_cents"))
                n_amt = _fmt_yuan(sroi.get("net_sales_cents"))
                f_pct = _fmt_pct(sroi.get("fee_rate_pct"))
                bullets.append(
                    f"单品花钱与卖货【{sroi.get('product_name')}】：花了 {f_amt}，"
                    f"卖了 {n_amt}（占销售额 {f_pct}）。"
                )
            actions = [
                AdvisorAction(label="进入费用与返利页", kind="tab", target="expenses-roi"),
                AdvisorAction(label="进入毛利与应收页", kind="tab", target="finance"),
            ]
            disclosure = str(exp["disclosure"].get("caliber_note") or disclosure)

    # ── 8b. 应收账龄、应付到期与经营资金占用（严格 FINANCE_ROLES，永不外发 LLM）────
    elif intent == "working_capital":
        if not can_fin:
            engine_mode = "permission_denied"
            polish_base_reply = (
                f"当前岗位（{role_label}）无权查看公司级应收账龄、应付到期节奏与经营资金占用，"
                "该视图仅对老板、财务与管理员岗位开放。"
            )
            bullets = ["你可以直接问我：本期片区销量、库存缺货/临期风险或今日要办。"]
            actions = [AdvisorAction(label="看今日要办", kind="ask", target="今天有哪些今日要办？")]
        else:
            wc_rep = query_working_capital_report(
                session, viewer.tenant_id, filters.as_of_date, role=viewer.role
            )
            wc = wc_rep["working_capital"]
            ar = wc_rep["ar_aging"]
            ap = wc_rep["ap_maturity"]
            nat = ar.get("natural_aging") or {}
            mat = ap.get("maturity") or {}

            wc_val_txt = (
                _fmt_yuan(wc["working_capital_cents"])
                if wc["working_capital_cents"] is not None
                else "待核"
            )
            ar_net_txt = (
                _fmt_yuan(ar["ar_net_balance_cents"])
                if ar["ar_net_balance_cents"] is not None
                else "待核"
            )
            ar_91_txt = (
                _fmt_yuan(nat["bucket_91_plus_cents"])
                if nat.get("bucket_91_plus_cents") is not None
                else "待核"
            )
            ap_due7_txt = (
                _fmt_yuan(mat["due_7d_cents"])
                if mat.get("due_7d_cents") is not None
                else "待核"
            )
            ap_ov_txt = (
                _fmt_yuan(mat["overdue_cents"])
                if mat.get("overdue_cents") is not None
                else "待核"
            )
            pre_txt = (
                _fmt_yuan(ap["prepayment_total_cents"])
                if ap["prepayment_total_cents"] is not None
                else "待核"
            )

            metrics = [
                AdvisorMetric(
                    label="经营资金占用",
                    value=wc_val_txt,
                    sub=(
                        "库存 + 应收 + 预付 − 应付"
                        if wc["basis"] == "full_four_component"
                        else (
                            "往来净额口径（毛额待核）"
                            if wc["basis"] == "net_ap_only"
                            else "存在缺口（见口径披露）"
                        )
                    ),
                    tone="good" if wc["status"] == "ready" else "warn",
                ),
                AdvisorMetric(
                    label="91 天以上高危应收",
                    value=ar_91_txt,
                    sub=f"应收净额 {ar_net_txt}",
                    tone="bad" if (nat.get("bucket_91_plus_cents") or 0) > 0 else "neutral",
                ),
                AdvisorMetric(
                    label="已逾期 / 本周到期应付",
                    value=f"{ap_ov_txt} / {ap_due7_txt}",
                    sub=f"预付厂家款 {pre_txt}",
                    tone="bad" if (mat.get("overdue_cents") or 0) > 0 else "warn",
                ),
            ]
            polish_base_reply = (
                f"截至 {wc_rep['as_of_date']}，公司经营资金占用为 {wc_val_txt}"
                f"（应收净额 {ar_net_txt}，91 天以上应收 {ar_91_txt}；"
                f"应付已逾期 {ap_ov_txt}，未来 0-7 天到期 {ap_due7_txt}）。"
            )
            for al in list(wc_rep.get("top_alerts") or [])[:4]:
                amt_t = (
                    _fmt_yuan(al["amount_cents"])
                    if al.get("amount_cents") is not None
                    else "待核"
                )
                bullets.append(f"[资金提醒] {al['title']}（{amt_t}）：{al['action_hint']}")
            for d_msg in list(wc_rep.get("disclosures") or [])[:3]:
                bullets.append(f"[口径披露] {d_msg}")
            actions = [
                AdvisorAction(label="打开毛利与应收页", kind="tab", target="finance"),
                AdvisorAction(
                    label="查看资金安全带", kind="ask", target="资金安全带有什么高危项？"
                ),
            ]

    # ── 9. 资金安全带与数据体检（sales 拦截，永不外发 LLM）───────────────────────
    elif intent == "safety_floor":
        if not is_staff:
            engine_mode = "permission_denied"
            polish_base_reply = (
                f"当前岗位（{role_label}）无权查看公司级资金安全带与主数据健康体检，"
                "该视图仅对老板、管理员、财务、运营与供应链岗位开放。"
            )
            bullets = ["你可以直接问我：本期片区销量、沉默门店或今日要办。"]
            actions = [AdvisorAction(label="看今日要办", kind="ask", target="今天有哪些今日要办？")]
        else:
            eff_day = date.fromisoformat(filters.as_of_date)
            raw_sf = evaluate_safety_floor(session, viewer.tenant_id, as_of_date=eff_day)
            sf = sanitize_safety_floor_for_role(raw_sf, role)
            dirty = scan_master_dirty_db(session, viewer.tenant_id, as_of_date=eff_day)
            ont = query_data_ontology(session, viewer, filters).model_dump(mode="json")
            _assert_clean_for_role(ont, role)
            sf_crit = sum(1 for a in sf.alerts if a.severity == "critical")
            if can_fin:
                obs_ar_alert_cnt = sum(
                    1 for a in sf.alerts if a.invariant_id == "sf_01_ar_overdue_or_credit_breach"
                )
            scenarios = list(ont["data"].get("scenarios") or [])
            ready_sc = sum(1 for sc in scenarios if sc.get("status") == "ready")

            metrics = [
                AdvisorMetric(
                    label="资金风控提醒",
                    value=f"{len(sf.alerts)} 条",
                    sub=f"高危 {sf_crit} 条（不可关闭）",
                    tone="bad" if sf_crit > 0 else ("warn" if sf.alerts else "good"),
                ),
                AdvisorMetric(
                    label="账本错漏项",
                    value=f"{len(dirty.findings)} 项",
                    sub=f"必须先修 {dirty.blocking_count} 项",
                    tone="bad"
                    if dirty.blocking_count > 0
                    else ("warn" if dirty.findings else "good"),
                ),
                AdvisorMetric(
                    label="已打通报表",
                    value=f"{ready_sc}/{len(scenarios)}",
                    sub="账本数据齐全度",
                    tone="good" if ready_sc == len(scenarios) else "warn",
                ),
            ]
            polish_base_reply = (
                f"截至 {eff_day.isoformat()}，查出 {len(sf.alerts)} 条资金风控提醒"
                f"（高危 {sf_crit} 条）；账本基础资料有 {len(dirty.findings)} 处错漏"
                f"（必须先修 {dirty.blocking_count} 处）；"
                f"常用经营报表已打通 {ready_sc}/{len(scenarios)} 个。"
            )
            if not can_fin:
                if sf.alerts:
                    bullets.append(
                        f"[风控提醒] 检测到 {len(sf.alerts)} 条异常风险单据已留痕"
                        "（涉及财务明细仅对老板/财务开放）。"
                    )
            else:
                for a in list(sf.alerts)[:3]:
                    sf_lbl = _SAFETY_INV_ZH.get(a.invariant_id, "风控提醒")
                    bullets.append(
                        f"[{sf_lbl}] {_humanize_cents_text(a.title)}："
                        f"{_humanize_cents_text(a.detail)}"
                    )
            for d_item in list(dirty.todo_ranked)[:2]:
                d_lbl = _DIRTY_CHECK_ZH.get(d_item.check_id, "账本错漏")
                bullets.append(f"[账本错漏·{d_lbl}] {_humanize_cents_text(d_item.detail)}")
            actions = [
                AdvisorAction(label="看账本健康页", kind="tab", target="data-ontology"),
                AdvisorAction(label="打开完整体检工作台", kind="link", target="/v2"),
            ]

    # ── 10. 团队人效排行 ────────────────────────────────────────────────────────
    elif intent == "efficiency":
        eff = query_efficiency(session, viewer, filters).model_dump(mode="json")
        _assert_clean_for_role(eff, role)
        tk = eff["data"].get("team_kpi") or {}
        rep_rows = list(eff["data"].get("rep_rows") or [])
        effective_rep_cnt = sum(
            1
            for r in rep_rows
            if int(r.get("net_sales_cents") or 0) > 0 or int(r.get("order_count") or 0) > 0
        )
        rep_cnt = effective_rep_cnt
        wants_worst = bool(
            re.search(r"最差|垫底|倒数|落后|最低|最弱|靠后|排名后|尾巴", message)
        )
        matched_reps: list[tuple[int, dict[str, Any]]] = []
        for rank_i, r in enumerate(rep_rows, start=1):
            rid = str(r.get("rep_user_id") or "").strip()
            short_rid = re.split(r"[（(]", rid, maxsplit=1)[0].strip()
            if (rid and rid in message) or (len(short_rid) >= 2 and short_rid in message):
                matched_reps.append((rank_i, r))

        metrics = [
            AdvisorMetric(
                label="有业绩业务员",
                value=f"{rep_cnt} 人",
                sub=f"团队开单率 {_fmt_pct(tk.get('team_terminal_open_rate_pct'))}",
                tone="neutral",
            ),
            AdvisorMetric(
                label="团队净销售",
                value=_fmt_wan(tk.get("team_net_sales_cents")),
                sub=f"人均 {_fmt_wan(tk.get('avg_net_sales_per_rep_cents'))}",
                tone="good" if (tk.get("team_net_sales_cents") or 0) > 0 else "neutral",
            ),
            AdvisorMetric(
                label="人均单店产出",
                value=_fmt_yuan(tk.get("avg_store_output_cents")),
                sub=f"人均开单 {_fmt_num(tk.get('avg_orders_per_rep'), ' 单')}",
                tone="neutral",
            ),
        ]
        if matched_reps:
            top_rank, mr = matched_reps[0]
            polish_base_reply = (
                f"业务员【{mr.get('rep_user_id') or '未分配'}】"
                f"本期（{period_span}，总第 {top_rank} 名）"
                f"净销售 {_fmt_yuan(mr.get('net_sales_cents'))}，"
                f"{_fmt_int(mr.get('order_count'))} 单，"
                f"管辖 {_fmt_int(mr.get('ordered_terminals'))}/"
                f"{_fmt_int(mr.get('managed_terminals'))} 家店"
                f"（开单率 {_fmt_pct(mr.get('terminal_open_rate_pct'))}）。"
            )
            matched_ranks = {rk for rk, _ in matched_reps}
            display_rows = (
                list(matched_reps)
                + [(i, r) for i, r in enumerate(rep_rows, start=1) if i not in matched_ranks]
            )[:4]
            for orig_rank, r in display_rows:
                bullets.append(
                    f"第 {orig_rank} 名【{r.get('rep_user_id') or '未分配'}】："
                    f"净销 {_fmt_yuan(r.get('net_sales_cents'))}，"
                    f"{_fmt_int(r.get('order_count'))} 单 · "
                    f"管辖 {_fmt_int(r.get('ordered_terminals'))}/"
                    f"{_fmt_int(r.get('managed_terminals'))} 家店"
                    f"（开单率 {_fmt_pct(r.get('terminal_open_rate_pct'))}）。"
                )
        elif effective_rep_cnt == 0:
            miss_prefix = (
                f"未在当前账套业务员名单中找到「{_asked_rep_name}」；"
                if _asked_rep_name
                else ""
            )
            team_net_txt = _fmt_yuan(tk.get("team_net_sales_cents"))
            polish_base_reply = (
                f"{miss_prefix}本期（{period_span}）暂无业务员产生有效成交订单，"
                f"团队净销售 {team_net_txt}。"
            )
        elif wants_worst and rep_rows:
            intent_allows_polish = False
            total_reps = len(rep_rows)
            ranked_worst = list(reversed(list(enumerate(rep_rows, start=1))))
            worst_rank, worst_r = ranked_worst[0]
            worst_net = worst_r.get("net_sales_cents")
            tied_cnt = sum(1 for _, rr in ranked_worst if rr.get("net_sales_cents") == worst_net)
            tied_note = f"（另有 {tied_cnt - 1} 人并列末位）" if tied_cnt > 1 else ""
            polish_base_reply = (
                f"本期（{period_span}）全团队共 {total_reps} 位业务员（其中 {rep_cnt} 位有业绩，"
                f"团队净销售 {_fmt_yuan(tk.get('team_net_sales_cents'))}）；"
                f"排在末位（倒数第 1 / 总第 {worst_rank} 名）的是"
                f"【{worst_r.get('rep_user_id') or '未分配'}】"
                f"（净销 {_fmt_yuan(worst_net)}，"
                f"{_fmt_int(worst_r.get('order_count'))} 单）{tied_note}。"
            )
            for b_pos, (orig_rank, r) in enumerate(ranked_worst[:4], start=1):
                bullets.append(
                    f"倒数第 {b_pos} 名（总第 {orig_rank}/{total_reps} 名）"
                    f"【{r.get('rep_user_id') or '未分配'}】："
                    f"净销 {_fmt_yuan(r.get('net_sales_cents'))}，"
                    f"{_fmt_int(r.get('order_count'))} 单 · "
                    f"管辖 {_fmt_int(r.get('ordered_terminals'))}/"
                    f"{_fmt_int(r.get('managed_terminals'))} 家店"
                    f"（开单率 {_fmt_pct(r.get('terminal_open_rate_pct'))}）。"
                )
        else:
            if _asked_rep_name or matched_reps:
                intent_allows_polish = False
            miss_prefix = (
                f"未在当前账套业务员名单中找到「{_asked_rep_name}」，以下先展示全团队情况："
                if _asked_rep_name
                else ""
            )
            polish_base_reply = (
                f"{miss_prefix}本期（{period_span}）共 {rep_cnt} 位业务员产生有效业绩，"
                f"合计净销售 {_fmt_yuan(tk.get('team_net_sales_cents'))}，"
                f"人均净销 {_fmt_yuan(tk.get('avg_net_sales_per_rep_cents'))}，"
                f"终端开单率 {_fmt_pct(tk.get('team_terminal_open_rate_pct'))}。"
            )
            for idx, r in enumerate(rep_rows[:4], start=1):
                r_net = _fmt_yuan(r.get("net_sales_cents"))
                r_ord = _fmt_int(r.get("ordered_terminals"))
                r_mng = _fmt_int(r.get("managed_terminals"))
                bullets.append(
                    f"第 {idx} 名【{r.get('rep_user_id') or '未分配'}】：净销 {r_net}，"
                    f"{_fmt_int(r.get('order_count'))} 单 · "
                    f"管辖 {r_ord}/{r_mng} 家店"
                    f"（开单率 {_fmt_pct(r.get('terminal_open_rate_pct'))}）。"
                )
        if matched_reps:
            intent_allows_polish = False
        actions = [AdvisorAction(label="进入人效排行页", kind="tab", target="efficiency")]
        safe_tool_rows = [
            {
                "active_rep_count": rep_cnt,
                "team_total_rep_count": len(rep_rows),
                "team_net_sales_cents": tk.get("team_net_sales_cents"),
                "avg_net_sales_per_rep_cents": tk.get("avg_net_sales_per_rep_cents"),
                "team_terminal_open_rate_pct": tk.get("team_terminal_open_rate_pct"),
            }
        ]
        disclosure = str(eff["disclosure"].get("caliber_note") or disclosure)

    # ── 11. 仓配履约与盘点 ──────────────────────────────────────────────────────
    elif intent == "fulfillment":
        if not is_staff:
            engine_mode = "permission_denied"
            polish_base_reply = (
                f"当前岗位（{role_label}）暂不开放全公司仓配发货与盘点差异看板，"
                "如需查某笔订单状态，请前往「原单与本体」按单号核查。"
            )
            actions = [AdvisorAction(label="打开原单查询", kind="link", target="/")]
        else:
            ful = query_fulfillment(session, viewer, filters).model_dump(mode="json")
            ops = query_operations(session, viewer, filters).model_dump(mode="json")
            _assert_clean_for_role(ful, role)
            fk = ful["data"].get("kpi") or {}
            fc = ops["data"].get("fulfillment_card") or {}
            diffs = list(ful["data"].get("count_differences") or [])
            ord_q = _fmt_num(fk.get("ordered_base_qty"))
            shp_q = _fmt_num(fk.get("shipped_base_qty"))
            sgn_q = _fmt_num(fk.get("signed_base_qty"))
            shrt_q = _fmt_num(fk.get("shortage_base_qty"))
            r48 = _fmt_pct(fc.get("within_48h_rate_pct"))
            avg_d = _fmt_num(fc.get("avg_lead_days"), " 天")
            metrics = [
                AdvisorMetric(
                    label="订单履约率",
                    value=_fmt_pct(fk.get("fulfill_rate_pct")),
                    sub=f"订 {ord_q} / 发 {shp_q}",
                    tone=(
                        "good"
                        if (
                            fk.get("fulfill_rate_pct") is not None
                            and 95 <= float(fk["fulfill_rate_pct"]) <= 100
                        )
                        else "warn"
                    ),
                ),
                AdvisorMetric(
                    label="48小时发货率",
                    value=r48,
                    sub=f"当日发货率 {_fmt_pct(fc.get('same_day_rate_pct'))}",
                    tone="good" if (fc.get("within_48h_rate_pct") or 0) >= 90 else "warn",
                ),
                AdvisorMetric(
                    label="发后签收短缺",
                    value=shrt_q,
                    sub=f"签收 {sgn_q} · 盘点差异 {len(diffs)} 条",
                    tone="warn" if (fk.get("shortage_base_qty") or 0) > 0 else "good",
                ),
            ]
            polish_base_reply = (
                f"本期（{period_span}）订单履约率 {_fmt_pct(fk.get('fulfill_rate_pct'))}，"
                f"要货 {ord_q}、实发 {shp_q}、签收 {sgn_q}、发后短缺 {shrt_q}；"
                f"仓配 48 小时内发货率 {r48}（平均耗时 {avg_d}）。"
            )
            for cd in diffs[:3]:
                bullets.append(
                    f"盘点差异【{cd.get('warehouse_name')} · {cd.get('product_name')}】："
                    f"应存 {_fmt_num(cd.get('expected'))}、实盘 {_fmt_num(cd.get('counted_qty'))}、"
                    f"差异 {_fmt_num(cd.get('difference'))}。"
                )
            actions = [AdvisorAction(label="进入仓配与盘点页", kind="tab", target="fulfillment")]
            safe_tool_rows = [
                {
                    "fulfill_rate_pct": fk.get("fulfill_rate_pct"),
                    "ordered_base_qty": fk.get("ordered_base_qty"),
                    "shipped_base_qty": fk.get("shipped_base_qty"),
                    "signed_base_qty": fk.get("signed_base_qty"),
                    "shortage_base_qty": fk.get("shortage_base_qty"),
                    "within_48h_rate_pct": fc.get("within_48h_rate_pct"),
                    "avg_lead_days": fc.get("avg_lead_days"),
                    "sla_hours": 48,
                }
            ]
            disclosure = str(ful["disclosure"].get("caliber_note") or disclosure)

    # ── 12. 周度经营趋势 ────────────────────────────────────────────────────────
    elif intent == "weekly":
        wk = query_weekly(session, viewer, filters).model_dump(mode="json")
        _assert_clean_for_role(wk, role)
        weeks = list(wk["data"].get("weeks") or [])
        latest = wk["data"].get("latest_week_kpi") or (weeks[-1] if weeks else {})
        metrics = [
            AdvisorMetric(
                label="期间累计净销",
                value=_fmt_wan(wk["data"].get("period_net_sales_cents")),
                sub=f"共 {len(weeks)} 个自然周",
                tone="neutral",
            ),
            AdvisorMetric(
                label="最近一周净销",
                value=_fmt_wan(latest.get("net_sales_cents")),
                sub=str(latest.get("week_label") or "—"),
                tone="good",
            ),
            AdvisorMetric(
                label="最近周日均净销",
                value=_fmt_yuan(latest.get("daily_avg_net_sales_cents")),
                sub=(
                    f"{_fmt_int(latest.get('order_count'))} 单 · "
                    f"{_fmt_int(latest.get('store_count'))} 店"
                ),
                tone="neutral",
            ),
        ]
        lw_lbl = str(latest.get("week_label") or "—")
        lw_net = _fmt_yuan(latest.get("net_sales_cents"))
        polish_base_reply = (
            f"本期共覆盖 {len(weeks)} 个自然周，累计净销售 "
            f"{_fmt_yuan(wk['data'].get('period_net_sales_cents'))}；"
            f"最近一周净销 {lw_net}，"
            f"日均 {_fmt_yuan(latest.get('daily_avg_net_sales_cents'))}。"
        )
        local_reply_suffix = f"（最近周区间：{lw_lbl}）" if lw_lbl != "—" else ""
        for w in weeks[-4:]:
            part_flag = "（未满周）" if w.get("is_partial_week") else ""
            bullets.append(
                f"{w.get('week_label')}{part_flag}：净销 {_fmt_yuan(w.get('net_sales_cents'))}，"
                f"{_fmt_int(w.get('order_count'))} 单 / "
                f"{_fmt_int(w.get('store_count'))} 家活跃店，"
                f"退货率 {_fmt_pct(w.get('return_rate_pct'))}。"
            )
        actions = [AdvisorAction(label="进入周度趋势页", kind="tab", target="weekly")]
        safe_tool_rows = [
            {
                "period_net_sales_cents": wk["data"].get("period_net_sales_cents"),
                "latest_week_net_sales_cents": latest.get("net_sales_cents"),
                "latest_week_daily_avg_cents": latest.get("daily_avg_net_sales_cents"),
                "week_count": len(weeks),
                "recent_week_span_weeks": 1,
            }
        ]
        disclosure = str(wk["disclosure"].get("caliber_note") or disclosure)

    # ── 12.5 四层增长机制与组织供给诊断（严格本地只读 FORCE RLS，永不外发 LLM）──
    elif intent == "growth_meta_diagnosis":
        diag_role = role if can_fin else "sales"
        posture = _infer_posture_from_message(message)
        try:
            as_of_d = date.fromisoformat(filters.as_of_date)
        except ValueError:
            as_of_d = date.fromisoformat(filters.period_end)
        store_ck, store_nm, is_explicit_store, matched_sku = _resolve_advisor_diag_target(
            session, viewer.tenant_id, message, as_of_date=as_of_d, previous_store=previous_store
        )
        matched_sku = matched_sku or filters.sku
        _explicit_store_ask: str | None = None
        if not is_explicit_store and not matched_sku:
            _sm = re.search(
                r"「([^」]{2,20})」|【([^】]{2,20})】|"
                r"([\u4e00-\u9fffA-Za-z0-9·]{2,16}(?:超市|便利店|商行|批发部|百货|杂货店|小卖部|烟酒店|大药房))",
                message,
            )
            if _sm:
                from_brackets = bool(_sm.group(1) or _sm.group(2))
                cand_store = (_sm.group(1) or _sm.group(2) or _sm.group(3) or "").strip()
                cand_store = _GENERIC_STORE_PREFIX_RE.sub("", cand_store).strip()
                stem = _STORE_SUFFIX_RE.sub("", cand_store).strip()
                stem_d = re.sub(r"(?:门店|老店|新店|小店|大店|店)$", "", cand_store).strip()
                is_generic_suffix = bool(
                    _STORE_SUFFIX_RE.search(cand_store)
                    and (len(stem) < 2 or _GENERIC_STORE_STEM_RE.fullmatch(stem) is not None)
                )
                is_generic_tail = bool(
                    cand_store.endswith(("门店", "老店", "新店", "小店", "大店", "店"))
                    and (
                        not stem_d
                        or len(stem_d) < 2
                        or _GENERIC_STORE_STEM_RE.fullmatch(stem_d) is not None
                    )
                )
                has_store_shape = (
                    True
                    if not from_brackets
                    else _STORE_MORPHOLOGY_RE.search(cand_store) is not None
                )
                if (
                    cand_store
                    and has_store_shape
                    and not is_generic_suffix
                    and not is_generic_tail
                    and cand_store not in _GENERIC_STORE_TERMS
                ):
                    _explicit_store_ask = cand_store

        if store_ck is None:
            plan = classify_query_and_select_skills(
                message, role=diag_role, business_posture=posture
            )
            polish_base_reply = (
                f"已经先帮你把问题归了类（{plan.problem_type_label} / "
                f"围绕{plan.analysis_object_label}），"
                "但你当前账号权限下还没有可见门店档案，暂时没法拉具体门店账本核查。"
            )
            metrics = [
                AdvisorMetric(label="问题类型", value=plan.problem_type_label, tone="neutral"),
                AdvisorMetric(
                    label="匹配排查项", value=f"{len(plan.selected_skill_ids)} 项", tone="neutral"
                ),
            ]
            bullets = [
                "先导入或确认账号下有可见门店，再在问题里带上店名，我就能直接帮你查账。"
            ]
        elif _explicit_store_ask is not None:
            store_ck = None
            polish_base_reply = (
                f"在当前权限的客户档案中没有找到门店「{_explicit_store_ask}」，"
                "因此没有替你随便换别的店来算；请核对店名全称或简称后再问。"
            )
            metrics = [
                AdvisorMetric(
                    label="门店匹配",
                    value="未找到",
                    sub=f"未命中：{_explicit_store_ask}",
                    tone="warn",
                )
            ]
            bullets = [
                f"代表门店参考：如果你要排查的其实是【{store_nm}】，可以直接点名「{store_nm}为什么不拿货」。"
            ]
            actions = [
                AdvisorAction(label="查看客户与门店", kind="tab", target="operations"),
                AdvisorAction(label="看全部风险预警", kind="tab", target="alerts"),
            ]
        else:
            actor_tag = hashlib.sha256(
                f"{viewer.role}:{viewer.user_id}".encode()
            ).hexdigest()[:8]
            try:
                meta_res = run_meta_thinking_diagnosis_from_db(
                    session,
                    viewer.tenant_id,
                    query=message,
                    store_canonical_key=store_ck,
                    as_of_date=as_of_d,
                    role=diag_role,
                    case_id=f"ADVISOR-{actor_tag}-{store_ck[-16:]}",
                    canonical_sku=matched_sku,
                    credit_limit_cents=credit_limit_cents if can_fin else None,
                    business_posture=posture,
                )
            except LookupError as exc:
                if isinstance(exc, (KeyError, IndexError)):
                    raise
                plan = classify_query_and_select_skills(
                    message, role=diag_role, business_posture=posture
                )
                polish_base_reply = (
                    f"已经先帮你把问题归了类（{plan.problem_type_label} / "
                    f"围绕{plan.analysis_object_label}），"
                    "但你当前账号权限下还没有可见门店档案，暂时没法拉具体门店账本核查。"
                )
                metrics = [
                    AdvisorMetric(label="问题类型", value=plan.problem_type_label, tone="neutral"),
                ]
                bullets = [
                    "先确认账号下有可见门店，再在问题里带上店名，我就能直接帮你查账。"
                ]
                meta_res = None
            if meta_res is not None:
                rp = meta_res.routing_plan
                nf = meta_res.noise_filter
                dp = meta_res.risk_growth_dual_path
                if meta_res.primary_report is not None:
                    diag_snapshot_candidate = (meta_res.primary_report, as_of_d)
                _skill_zh: dict[str, str] = {
                    "apparent_churn_hidden_blocker": "老店假流失排查",
                    "sales_org_incentive_supply_diag": "业务员供给与交接排查",
                    "sellable_not_sold_whitespace": "可卖未卖组合空白",
                    "credit_fueled_growth_or_stuffing": "赊销放账与压货排查",
                    "stocked_not_selling": "有货未动销排查",
                }
                target_note = (
                    f"门店「{store_nm}」"
                    if is_explicit_store
                    else f"「{store_nm}」（你没点具体店名，我先挑了最典型的一家店来查）"
                )
                first_hl = (
                    str(meta_res.executed_reports[0]["current_judgment"]["headline"])
                    if meta_res.executed_reports
                    else "还需要补充具体商品或门店现场情况后再进一步核实"
                )
                peer_dip = "regional_market_wide_dip" in nf.noise_tags
                if peer_dip and rp.problem_type == "repurchase_stall":
                    first_hl = "先核实片区需求和本店补货计划，现有订单不足以认定单店流失"
                polish_base_reply = (
                    f"刚帮你查了{target_note}的账本：属于【{rp.problem_type_label}】；"
                    f"大盘对照：{nf.adjusted_baseline_note} "
                    f"初步结论：{first_hl}。"
                )
                _posture_zh: dict[str, str] = {
                    "unspecified": "未预设（遇冲突亮两套方案）",
                    "defensive": "保现金优先",
                    "cash_first": "保现金优先",
                    "balanced": "风险与增长平衡",
                    "offensive": "旺季抢增长",
                    "growth_first": "旺季抢增长",
                }
                metrics = [
                    AdvisorMetric(
                        label="问题类型",
                        value=rp.problem_type_label,
                        sub=f"对象：{rp.analysis_object_label}",
                        tone="neutral",
                    ),
                    AdvisorMetric(
                        label="大盘对照",
                        value=(
                            "参照待核" if not nf.peer_baseline_checked
                            else "参照店合计下滑" if "regional_market_wide_dip" in nf.noise_tags
                            else "参照店合计未明显下滑"
                        ),
                        sub=(
                            f"对照了 {nf.peer_store_count} 家基期有订单的其他门店"
                            if nf.peer_baseline_checked
                            else "参照店偏少，待人工确认"
                        ),
                        tone=(
                            "warn" if nf.noise_detected or not nf.peer_baseline_checked
                            else "neutral"
                        ),
                    ),
                    AdvisorMetric(
                        label="已查经营维度",
                        value="·".join(meta_res.six_dimensions_covered) or "待核",
                        sub=(
                            f"暂缺：{'·'.join(meta_res.blindspot_dimensions)}"
                            if meta_res.blindspot_dimensions
                            else "人货客财场外都查全了"
                        ),
                        tone="neutral",
                    ),
                    AdvisorMetric(
                        label="是否需老板拍板",
                        value="需权衡保现金/抢增长" if (dp and dp.triggered) else "常规排查即可",
                        sub=(
                            f"经营姿态：{_posture_zh.get(rp.business_posture, rp.business_posture)}"
                        ),
                        tone="warn" if (dp and dp.triggered) else "good",
                    ),
                ]
                for rep_d in meta_res.executed_reports[:3]:
                    cj = rep_d["current_judgment"]
                    pa = rep_d["priority_action"]
                    alt = rep_d["strongest_alternative"]
                    sk_lbl = _skill_zh.get(str(rep_d["skill_id"]), str(rep_d["skill_id"]))
                    headline = (
                        "参照店同步下滑，单店原因待核"
                        if peer_dip and rep_d["skill_id"] == "apparent_churn_hidden_blocker"
                        else cj["headline"]
                    )
                    bullets.append(
                        f"【{sk_lbl}】{headline}｜建议先做：{pa['label']}"
                        f"｜另一种可能：{alt['label']}"
                    )
                if dp is not None and dp.triggered and dp.defense_path and dp.offense_path:
                    bullets.append(
                        f"【防守/保现金】{dp.defense_path.action_summary}"
                        f"（好处：{dp.defense_path.expected_benefit}；"
                        f"底线：{dp.defense_path.stop_loss_redline}）"
                    )
                    bullets.append(
                        f"【进攻/抢增长】{dp.offense_path.action_summary}"
                        f"（好处：{dp.offense_path.expected_benefit}；"
                        f"底线：{dp.offense_path.stop_loss_redline}）"
                    )
                if not can_fin and rp.blocked_by_role_skills:
                    bullets.append(
                        "按岗位权限已自动跳过账款和团队考核排查，如需看全盘请换老板或财务账号。"
                    )
                if meta_res.missing_data_blindspots:
                    clean_blinds = "；".join(
                        s.rstrip("。；") for s in meta_res.missing_data_blindspots[:2]
                    )
                    bullets.append(f"【目前看不到的信息】{clean_blinds}。")
                actions = [
                    AdvisorAction(label="打开今日要办", kind="link", target="/v2"),
                    *(
                        [
                            AdvisorAction(
                                label="看自学习进化卡",
                                kind="link",
                                target="/v2?tab=evolution",
                            )
                        ]
                        if is_staff
                        else []
                    ),
                    AdvisorAction(label="看全部风险预警", kind="tab", target="alerts"),
                    _default_mcp_or_demo_action(viewer),
                ]
                disclosure = (
                    f"账本截数 {as_of_d.isoformat()} · 只查账不自动改账，也不把数据发给外部模型"
                )

    # ── 13. 默认：经营全貌速览（overview：毛利与待确认金额严格留本地后缀，绝不外发）──
    else:
        intent = "overview"
        # 只问金额时不运行全公司风险诊断，也不给未查的风险填 0。
        direct_sales = re.fullmatch(
            r"(?:请问|帮我查一下|查一下|查)?(?:本期|当期|今天|昨天|本月|上个月|上月|本周|上周|"
            r"近[0-9一二三四五六七八九十]+天|(?:[0-9]{4}年)?[0-9]{1,2}月份?(?:[0-9]{1,2}[日号])?)?"
            r"的?(?:(?:净销(?:售)?|销售)额?(?:是|有)?(?:多少(?:钱|元)?)?|卖了多少(?:钱|元)?)[？?。]?",
            "".join(message.split()),
        )
        include_radar = not scoped and direct_sales is None
        radar = query_alert_radar(session, viewer, filters) if include_radar else {}
        _assert_clean_for_role(radar, role)
        ok = ov["data"].get("kpi") or {}
        dist = ov["data"].get("distribution_summary") or {}
        life = (ov["data"].get("lifecycle_summary") or {}) if include_radar else {}
        al_sum = radar.get("summary") or {}
        act_cnt = int(al_sum.get("active_count") or 0)
        crit_cnt = int(al_sum.get("critical_count") or 0)
        obs_return_rate_pct = _to_decimal(ok.get("return_rate_pct"))
        if can_fin:
            obs_margin_pct = _to_decimal(ok.get("gross_margin_one_pct"))
            obs_inversion_cnt = None if not include_radar else sum(
                1
                for item in (radar.get("active_alerts") or [])
                if item.get("category") == "price_inversion_margin_bleed"
            )

        raw_dist_rate = dist.get("distribution_rate")
        dist_pct_val = (
            (Decimal(str(raw_dist_rate)) * Decimal(100)).quantize(
                Decimal("0.1"), rounding=ROUND_HALF_UP
            )
            if raw_dist_rate is not None
            else None
        )
        ord_term_c = dist.get("ordered_terminal_count")
        tot_term_c = dist.get("terminal_base_count")
        dist_lbl = (
            "终端铺货率"
            if (ord_term_c is not None and tot_term_c is not None)
            else "开单门店 / 铺货率"
        )
        dist_sub = (
            f"终端 {_fmt_int(ord_term_c)}/{_fmt_int(tot_term_c)} 家 · "
            f"总下单客户 {_fmt_int(ok.get('active_store_count'))} 家 · "
            f"{_fmt_int(ok.get('valid_order_count'))} 单"
            if (ord_term_c is not None and tot_term_c is not None)
            else (
                f"{_fmt_int(ok.get('active_store_count'))} 家店 · "
                f"{_fmt_int(ok.get('valid_order_count'))} 单"
            )
        )
        metrics = [
            AdvisorMetric(
                label="期间净销售",
                value=_fmt_wan(ok.get("net_sales_cents")),
                sub=_fmt_yuan(ok.get("net_sales_cents")),
                tone="good",
            ),
            AdvisorMetric(
                label="销退率",
                value=_fmt_pct(ok.get("return_rate_pct")),
                sub=f"销退 {_fmt_yuan(ok.get('returns_cents'))}",
                signal=(
                    AdvisorSignal(
                        code="return_rate", denominator="gross_sales",
                        high_risk=ok["return_rate_pct"] >= 5,
                    )
                    if ok.get("return_rate_pct") is not None else None
                ),
                tone="warn" if (ok.get("return_rate_pct") or 0) >= 3 else "neutral",
            ),
            AdvisorMetric(
                label=dist_lbl,
                value=_fmt_pct(dist_pct_val),
                sub=dist_sub,
                signal=(
                    AdvisorSignal(code="sku_distribution_rate", denominator="stores")
                    if dist_pct_val is not None and ok.get("net_sales_cents") is not None
                    else None
                ),
                tone="neutral",
            ),
        ]
        if include_radar:
            metrics.append(
                AdvisorMetric(
                    label="待处理预警",
                    value=f"{act_cnt} 项",
                    sub=f"高危 {crit_cnt} 项",
                    tone="bad" if crit_cnt > 0 else ("warn" if act_cnt > 0 else "good"),
                )
            )
        if can_fin and ok.get("gross_profit_one_cents") is not None:
            metrics.append(
                AdvisorMetric(
                    label="已核毛利一",
                    value=_fmt_wan(ok.get("gross_profit_one_cents")),
                    sub=f"毛利率 {_fmt_pct(ok.get('gross_margin_one_pct'))}",
                    tone="good" if (ok.get("gross_profit_one_cents") or 0) >= 0 else "bad",
                )
            )

        ret_c = ok.get("returns_cents")
        ret_rate = ok.get("return_rate_pct")
        ret_bit = (
            f"（销退 {_fmt_yuan(ret_c)} / {_fmt_pct(ret_rate)}）"
            if (ret_c is not None and int(ret_c) > 0 and ret_rate is not None)
            else ""
        )
        is_admin_sales_preview = lens_switched and (
            viewer.is_demo or authenticated_role in {"boss", "admin"}
        )
        if (
            is_admin_sales_preview
            and role == "sales"
            and ok.get("net_sales_cents") is None
            and ok.get("valid_order_count") is None
        ):
            polish_base_reply = (
                f"当前由管理账号切换至【{role_label}】预览视角，你的账号未绑定具体销售片区，"
                f"所选区间（{period_span}）的片区销售业绩与门店开单按行级权限隐藏。"
                "如需看全公司业绩请切回「老板全局」，或点击下方「团队人效」查看各业务员数据。"
            )
        else:
            dist_txt = "" if filters.store_key else f" · 近30天铺货率 {_fmt_pct(dist_pct_val)}"
            polish_base_reply = (
                f"{period_span}："
                f"净销售 {_fmt_yuan(ok.get('net_sales_cents'))}{ret_bit}，"
                f"{_fmt_int(ok.get('valid_order_count'))} 单 · "
                f"{_fmt_int(ok.get('active_store_count'))} 家店"
                f"{dist_txt}"
                f"（{_fmt_int(ok.get('active_sku_count'))} 品动销）。"
            )
            if act_cnt > 0:
                polish_base_reply += (
                    f" 另外查到 {act_cnt} 项待处理风险"
                    f"（其中高危 {crit_cnt} 项），建议先看。"
                )

        # 毛利一与待确认要货严格保留在本地后缀，绝不进入外发给 LLM 的文本与事实行
        suffix_parts: list[str] = []
        if not scoped and int(ok.get("pending_confirmation_order_count") or 0) > 0:
            suffix_parts.append(
                f"另待确认要货 {_fmt_yuan(ok.get('pending_confirmation_amount_cents'))}。"
            )
        if can_fin and "gross_profit_one_cents" in ok:
            gp1_out = ok.get("gross_profit_one_cents")
            cov_status = ok.get("cost_coverage_status")
            if gp1_out is None:
                if cov_status == "unverified_returns":
                    suffix_parts.append("毛利待核（请核对退货金额及覆盖范围）。")
                elif ok.get("missing_cost_rows"):
                    suffix_parts.append("毛利待核（请核对原单交易成本）。")
                else:
                    suffix_parts.append("毛利待核（暂无已确认销售明细）。")
            elif cov_status == "partial":
                suffix_parts.append(
                    f"已核毛利一 {_fmt_yuan(gp1_out)}"
                    f"（仅覆盖 {_fmt_int(ok.get('covered_cost_rows'))}/"
                    f"{_fmt_int(ok.get('total_cost_rows'))} 行）。"
                )
            else:
                suffix_parts.append(f"已核毛利一 {_fmt_yuan(gp1_out)}。")
        local_reply_suffix = (" " + " ".join(suffix_parts)) if suffix_parts else ""

        top_routes = list(ov["data"].get("route_distribution") or [])[:3]
        if top_routes and not scoped:
            route_txt = "、".join(
                f"{r.get('name') or '未分组'}（{_fmt_wan(r.get('net_sales_cents'))}）"
                for r in top_routes
            )
            bullets.append(f"头部贡献前 3：{route_txt}。")
        new_t = life.get("new")
        act_t = life.get("active")
        sil_t = life.get("silent")
        chu_t = life.get("churn_risk")
        silent_tot = int(sil_t or 0) + int(chu_t or 0)
        if silent_tot > 0:
            bullets.append(
                f"终端健康：新开 {_fmt_int(new_t)} 家、活跃 {_fmt_int(act_t)} 家，"
                f"沉默与流失预警 {silent_tot} 家。"
            )
        if can_fin and include_radar and ok.get("ar_balance_cents") is not None:
            bullets.append(
                f"财务关注：最新应收余额 {_fmt_yuan(ok.get('ar_balance_cents'))}"
                f"（快照日 {ok.get('ar_snapshot_date') or '—'}）。"
            )
        doc_refs = _collect_doc_refs_from_alerts(list(radar.get("active_alerts") or []), limit=3)
        actions = [] if scoped else [
            *(
                [AdvisorAction(label="看各业务员团队业绩", kind="tab", target="efficiency")]
                if (lens_switched and role == "sales")
                else []
            ),
            AdvisorAction(label="看生意为什么涨跌", kind="drawer_attribution", target=""),
            AdvisorAction(label="去处理风险预警", kind="tab", target="alerts"),
            AdvisorAction(label="看今天先办什么", kind="link", target="/v2"),
            _default_mcp_or_demo_action(viewer),
        ]
        safe_tool_rows = [
            {
                "net_sales_cents": ok.get("net_sales_cents"),
                "gross_sales_cents": ok.get("gross_sales_cents"),
                "returns_cents": ok.get("returns_cents"),
                "return_rate_pct": ok.get("return_rate_pct"),
                "valid_order_count": ok.get("valid_order_count"),
                "active_store_count": ok.get("active_store_count"),
                "active_sku_count": ok.get("active_sku_count"),
                "distribution_rate_pct": (
                    float(dist_pct_val) if dist_pct_val is not None else None
                ),
                **(
                    {} if not include_radar else {
                        "active_alert_count": act_cnt, "critical_alert_count": crit_cnt
                    }
                ),
            }
        ]
        disclosure = str(ov["disclosure"].get("caliber_note") or disclosure)

    if safe_tool_rows:
        safe_tool_rows = [
            {
                "period_start": filters.period_start,
                "period_end": filters.period_end,
                "as_of_date": filters.as_of_date,
                **row,
            }
            for row in safe_tool_rows
        ]

    if lock_notice:
        disclosure = f"{disclosure} ｜ {lock_notice}"

    hydrated = hydrate_advisor_knowledge(
        session,
        tenant_id=viewer.tenant_id,
        role=role,
        intent=intent,
        as_of_date=date.fromisoformat(filters.as_of_date),
        engine_mode=engine_mode,
        gross_margin_pct=obs_margin_pct,
        return_rate_pct=obs_return_rate_pct,
        active_inversion_count=obs_inversion_cnt,
        active_ar_alert_count=obs_ar_alert_cnt,
        store_id=store_ck,
        sku_id=matched_sku,
        category=filters.category,
        restricted_scope=(
            no_sales_data
            or (scoped and intent != "growth_meta_diagnosis")
            or (intent == "inventory_expiry" and previous_store is not None)
        ),
    )
    if lens_switched:
        disclosure = (
            f"当前由管理账号切换至【{hydrated.ontology.title}】视角对照研判"
            f"（已按该岗位口径过滤敏感字段） ｜ {disclosure}"
        )

    cross_prefix = (
        _cross_period_prefix(message, period_span)
        if intent in _PERIOD_SCOPED_INTENTS and not period_resolved
        else ""
    )
    if intent == "top_products_customers" and (filters.sku or filters.category):
        local_reply_suffix += f" 查询范围：{filters.sku or filters.category}。"
    scope_prefix = ""
    if intent in {
        "overview",
        "attribution",
        "margin_waterfall",
        "top_products_customers",
        "expenses",
        "fulfillment",
        "alerts",
    }:
        scope_tags: list[str] = []
        if filters.store_key and store_ck == filters.store_key:
            store_nm_row = session.scalar(
                text(
                    "SELECT name FROM v_canonical_customers"
                    " WHERE tenant_id = :t AND canonical_key = :ck LIMIT 1"
                ),
                {"t": viewer.tenant_id, "ck": filters.store_key},
            )
            if store_nm_row:
                scope_tags.append(f"【门店：{store_nm_row}】")
        if filters.sku:
            scope_tags.append(f"【商品：{filters.sku}】")
        elif filters.category:
            scope_tags.append(f"【品类：{filters.category}】")
        if scope_tags and intent in {"overview", "attribution", "margin_waterfall"}:
            scope_prefix = "".join(scope_tags)
    if cross_prefix:
        intent_allows_polish = False

    full_deterministic_reply = (
        f"{cross_prefix}{scope_prefix}{polish_base_reply}{local_reply_suffix}"
    )
    response = AdvisorChatResponse(
        intent=intent,
        intent_label=_INTENT_LABELS.get(intent, "经营智能诊断"),
        engine_mode=engine_mode,
        role=role,
        role_label=role_label,
        reply=full_deterministic_reply,
        metrics=metrics,
        bullets=bullets,
        doc_refs=doc_refs,
        actions=actions,
        suggestions=[] if no_sales_data else (
            [AdvisorSuggestion(label="同范围查上个月", prompt="那上个月呢")]
            if scoped and intent in {"overview", "top_products_customers"}
            else _role_suggestions(role, intent)
        ),
        disclosure=disclosure,
        role_ontology_id=hydrated.ontology.role_id,
        role_title=hydrated.ontology.title,
        role_stance=hydrated.ontology.stance,
        role_boundaries=list(hydrated.ontology.mandate.forbidden_actions),
        judgment_context=list(hydrated.items),
        query_scope=AdvisorScope(
            period_start=date.fromisoformat(filters.period_start),
            period_end=date.fromisoformat(filters.period_end),
            as_of_date=date.fromisoformat(filters.as_of_date),
            store_key=store_ck,
            sku=matched_sku,
            category=filters.category,
        ),
    )
    # 完整未截断权威禁令集随响应携带（不改变对外展示字段），供云端/BYOK 出口门复核
    object.__setattr__(
        response, "_authoritative_company_rules", hydrated.authoritative_company_rules
    )
    # 最终响应文本二次岗位防漏扫雷 + Wave 3.5 统一输出侧本体校验门（任何侧漏回 403）
    _assert_response_text_clean(response, role)
    verify_advisor_output(
        response,
        viewer_role=authenticated_role or viewer.role,
        effective_role=role,
        skip_text_scan=(engine_mode == "permission_denied" or intent == "help"),
        authoritative_company_rules=hydrated.authoritative_company_rules,
    )

    # 仅在非 Demo、非只读 API Token、非业务员、非零出网且允许润色时准备脱敏外发载荷
    pre_eligible = (
        allow_llm_polish
        and not viewer.is_demo
        and not viewer.read_only_token
        and viewer.auth_method != "api_token"
        and engine_mode == "deterministic"
        and intent_allows_polish
        and not pure_on_premise
        and not _zero_egress_active()
        and bool(safe_tool_rows)
        and role != "sales"
    )

    if pre_eligible:
        (
            san_ok,
            redacted_q,
            safe_draft,
            filtered_facts,
            pseudonymizer,
            san_notice,
        ) = _prepare_outbound_polish_payload(
            session,
            viewer,
            runtime=runtime,
            question=message.strip(),
            polish_base_reply=polish_base_reply,
            safe_tool_rows=safe_tool_rows,
        )
        if san_notice:
            response = response.model_copy(
                update={"disclosure": f"{response.disclosure} ｜ {san_notice}"}
            )
        polish_ctx = AdvisorPolishContext(
            eligible=san_ok,
            intent=intent,
            redacted_question=redacted_q,
            polish_base_reply=safe_draft,
            local_reply_suffix=local_reply_suffix,
            safe_tool_rows=filtered_facts,
            pure_on_premise=pure_on_premise,
            pseudonymizer=pseudonymizer,
            egress_block_notice=lock_notice or san_notice,
        )
    else:
        polish_ctx = AdvisorPolishContext(
            eligible=False,
            intent=intent,
            redacted_question="",
            polish_base_reply=polish_base_reply,
            local_reply_suffix=local_reply_suffix,
            safe_tool_rows=[],
            pure_on_premise=pure_on_premise,
            pseudonymizer=None,
            egress_block_notice=lock_notice,
            diagnosis_snapshot_candidate=diag_snapshot_candidate,
        )
    return response, polish_ctx


def maybe_polish_advisor_reply(
    response: AdvisorChatResponse,
    polish_ctx: AdvisorPolishContext,
    *,
    gateway: LLMGateway | None = None,
    timeout_seconds: float = 8.0,
    authenticated_role: str | None = None,
) -> AdvisorChatResponse:
    """第二段（数据库连接已关闭后）：可选脱敏 LLM 润色，必过并发信号量与严苛校验。"""
    if (
        not getattr(polish_ctx, "eligible", False)
        or getattr(polish_ctx, "pure_on_premise", False)
        or _zero_egress_active()
        or not getattr(polish_ctx, "safe_tool_rows", None)
        or timeout_seconds < 1.5
    ):
        return response

    # 非阻塞信号量：同时最多 2 路外部模型润色，满额时瞬时回落确定性 SQL 模板，绝不排队拖垮服务
    if not _LLM_SEMAPHORE.acquire(blocking=False):
        return response
    try:
        try:
            active_gw = gateway or LLMGateway.from_settings(allow_external_calls=True)
        except GatewayError:
            return response

        facts_json = json.dumps(polish_ctx.safe_tool_rows, ensure_ascii=False)
        # 最终外发前再次阻断任何敏感词（纵深防线）
        if (
            _OUTBOUND_FORBIDDEN_WORDS_RE.search(polish_ctx.redacted_question)
            or _OUTBOUND_FORBIDDEN_WORDS_RE.search(polish_ctx.polish_base_reply)
            or _OUTBOUND_FORBIDDEN_WORDS_RE.search(facts_json)
        ):
            return response

        system_prompt = (
            "你是快消经销商经营助手「啄客AI 参谋」。"
            "请用 2～3 句简洁大白话改写下方的脱敏事实摘要，直接回应问题。"
            "硬规则：1) 必须原样保留原文里的全部数字、金额、百分比和日期，"
            "严禁改动、增删或四舍五入；"
            "2) 严禁反转涨跌方向；原文标注“待核”的指标必须保持“待核”，严禁改成 0；"
            "3) 严禁杜撰任何门店/商品/人物名或 Markdown 代码块，仅输出纯中文段落。"
        )
        # 严格零原话外发（R2-P2-5）：仅发固定意图标签 + 脱敏白名单事实 + 脱敏摘要，
        # 绝不外发用户自由输入文本，彻底杜绝未入库真实客户/业务员名经问题外泄
        topic_label = _INTENT_LABELS.get(polish_ctx.intent, "经营概况")
        user_prompt = (
            f"咨询主题：{topic_label}\n"
            f"脱敏事实白名单：{facts_json}\n"
            f"已核摘要：{polish_ctx.polish_base_reply}"
        )
        try:
            candidate = active_gw.chat(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.0,
                max_tokens=320,
                timeout_seconds=min(8.0, float(timeout_seconds)),
            ).strip()
        except GatewayError:
            return response

        if polish_ctx.pseudonymizer is not None:
            candidate = polish_ctx.pseudonymizer.restore_text(candidate)

        if not _verify_advisor_polish(candidate, polish_ctx):
            return response

        final_reply = f"{candidate}{polish_ctx.local_reply_suffix}"
        final_disclosure = (
            f"{response.disclosure} ｜ 本段导语已脱敏润色并核对所有数字与账本一致"
        )
        updated = response.model_copy(
            update={
                "reply": final_reply,
                "engine_mode": "llm_verified",
                "disclosure": final_disclosure,
            }
        )
        try:
            _assert_response_text_clean(updated, response.role)
            verify_advisor_output(
                updated,
                viewer_role=authenticated_role or response.role,
                effective_role=response.role,
                skip_text_scan=False,
            )
        except PermissionError:
            return response
        return updated
    finally:
        _LLM_SEMAPHORE.release()
