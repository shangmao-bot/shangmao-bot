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
from contextlib import contextmanager, suppress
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
from shangmao.ontology.concepts import period_label as _period_label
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
from shangmao.targets.models import (
    FinanceTargetProfitData,
    OpsTargetProfitData,
    SalesMyTargetsData,
    ScmTargetProfitData,
    classify_target_period,
)
from shangmao.targets.service import query_target_profit_overview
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
    r"(?!(?:按|根据|依据|以|用|看|查|问|排|谁|哪|在|里|中|的|都|各|总|全|本|上|这|有|净销|毛销|毛利|订单|开单|铺货|回款|坪效|人效|签收|履约|周转|满意|服务|客户|库存))"
    r"([\u4e00-\u9fff]{2,4}?)"
    r"[」】]?(?=$|[？?，,。！!\s]|的(?:业绩|销量|销售额|开单|排名|排行|名次|表现|怎么样|如何)|(?:业绩|销量|销售额|开单|表现|怎么样|如何))"
)
_EXPLICIT_REP_STOP_RE = re.compile(
    r"(?:^的|按|根据|依据|哪个|哪些|哪位|谁|最差|最好|垫底|倒数|业绩|销量|销售额|净销|毛销|"
    r"毛利|利润|订单|开单|铺货|回款|收款|应收|欠款|逾期|客单|退货|销退|动销|拜访|坪效|签收|履约|周转|"
    r"满意|满意度|服务|成本|费用|返利|提成|考勤|损耗|投诉|客诉|流失|活跃|陈列|库存|门店|"
    r"排名|排行|名次|第一|第二|第三|第四|第五|最后|末位|表现|"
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
    r"(生鲜超市|生鲜店|零食店|折扣店|烟酒店|杂货店|食杂店|副食店|水果店|母婴店|"
    r"专卖店|专营店|集合店|旗舰店|连锁店|校园店|社区店|体验店|形象店|直营店|加盟店|"
    r"烘焙店|饮品店|奶茶店|餐饮店|快闪店|快闪柜|专柜|总店|分店|分号|"
    r"购物中心|供销社|门市部|经营部|批发部|服务部|"
    r"商贸行|贸易行|批发行|食杂铺|杂货铺|售货亭|报刊亭|便利亭|小栈|客栈|茶社|茶楼|酒馆|餐厅|餐馆|食堂|"
    r"超市|便利店|商行|士多|驿站|小铺|商超|门市|副食|小卖部|百货|烟酒|食杂|商场|卖场|大药房)$"
)
_STORE_MORPHOLOGY_RE = re.compile(
    r"(?:店|超市|商行|批发|百货|杂货|小卖部|烟酒|药房|市场|食杂|生鲜|便利|卖场|商超)"
)
_GENERIC_STORE_TERMS = frozenset(
    {
        "重点门店",
        "重点老店",
        "沉默门店",
        "活跃门店",
        "核心门店",
        "老店",
        "新店",
        "门店",
        "全部门店",
        "所有门店",
        "哪些门店",
        "哪家门店",
        "大客户",
        "重要客户",
        "目标客户",
        "小店",
        "大店",
        "超级市场",
        "超市",
        "便利店",
        "夫妻店",
        "零售店",
        "终端店",
        "小卖部",
        "烟酒店",
        "批发部",
        "杂货店",
        "百货",
        "商超",
        "连锁店",
        "社区店",
        "街边店",
        "大卖场",
        "商行",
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
        "target_progress",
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
                k
                for k, dq in _IP_RATE_BUCKETS.items()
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
    "target_progress": "销售目标与达成进度",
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
    "locked_incomplete_data_coverage": ("上月或本月有部分日期的账本还没同步完整，先不算以免算偏"),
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

_ATTRIBUTION_CAUSAL_CUE_RE = re.compile(
    r"(?:为什么|为啥|怎么(?!样)|咋(?!样)|为何|啥原因|什么原因|原因是什么|怎么回事|咋回事)"
)
_ATTRIBUTION_FLUCT_CUE_RE = re.compile(
    r"(?:涨跌|波动|下滑|下降|下跌|滑坡|滑落|滑下来|跌下来|降下来|跌了|掉了|掉下来|降了|"
    r"少卖|多卖|缩水|回落|走低|走弱|萎缩|腰斩|锐减|暴跌|骤降|"
    r"上涨|上升|涨了|增长|增加|变少|变多|"
    r"卖得?(?:[^，,。？！\n]{0,8})(?:少|差|低|多|好)了?|"
    r"(?:不如|不及|赶不上|比不上|差于|逊于)(?:之前|以前|从前|原先|原来|过去|上(?:一)?个?月|上期|上周|往常|前期)|"
    r"比(?:之前|上(?:一)?个?月|以前|从前|往常|前期)(?:[^，,。？！\n]{0,6})(?:少|低|差|降|跌|多|高|涨))"
)
_ATTRIBUTION_NON_REV_DOMAIN_RE = re.compile(
    r"(?:毛利|利润|亏|倒挂|退货|销退|库存|临期|过期|死货|积压|缺货|采购|补货|"
    r"应收|欠款|回款|账期|授信|费用|返利|发货|签收|履约|盘点|"
    r"不拿货|停购|断档|假流失|控供|人效|排行|排名)"
)
_PENDING_DATA_AUDIT_RE = re.compile(
    r"(?:(?:为什么|为啥|怎么|咋|为何|哪里|哪些|啥).{0,16}待核"
    r"|待核.{0,14}(?:是怎么回事|什么原因|怎么回事|为什么|为啥|有哪些|这么多|多吗|情况|意思|原因)"
    r"|(?:大量|很多|好多|不少|处处|到处|全是).{0,8}待核"
    r"|数据.{0,8}(?:没拉完|没有拉完|拉完了吗|拉全了吗|没同步完|同步完了吗|没导完|导全了吗))"
)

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
            ("经营健康体检", 13),
            ("经营健康", 12),
            ("全盘体检", 12),
            ("生意体检", 12),
            ("门店体检", 12),
            ("全面体检", 12),
            ("问题出在哪", 12),
            ("出了什么问题", 12),
            ("哪里在漏钱", 12),
            ("利润去哪了", 12),
            ("经营症结", 12),
            ("经营问题", 10),
            ("最大的问题", 12),
            ("最大问题", 11),
            ("最核心的问题", 12),
            ("核心问题", 10),
            ("最突出的问题", 12),
            ("最严重的问题", 12),
            ("最紧迫的问题", 12),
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
            ("业务员谁排", 10),
            ("排名业务员", 10),
            ("业绩最差", 8),
            ("业绩垫底", 8),
            ("业绩排名", 8),
            ("业绩排行", 8),
            ("谁卖得最差", 8),
            ("谁排第一", 8),
            ("谁排最后", 8),
            ("谁垫底", 8),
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
        "target_progress",
        (
            ("销售目标", 13),
            ("业绩目标", 13),
            ("月度目标", 12),
            ("目标达成", 13),
            ("目标完成", 13),
            ("目标进度", 12),
            ("达成率", 11),
            ("完成率", 10),
            ("离目标", 12),
            ("距离目标", 12),
            ("差多少完成", 12),
            ("任务达成", 11),
            ("任务完成", 10),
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
class AdvisorFactBinding:
    """仅限本机内存使用的经营事实绑定（严禁序列化塞入外发给模型的 safe_tool_rows）。"""

    fact_id: str
    metric: str
    entity: str
    period_role: str
    period_label: str
    unit: str
    value: Decimal | None
    comparison_base: str = ""
    direction: str = ""
    coverage_status: str = "complete"
    return_reversal_status: str = ""
    source: str = "ledger_sql"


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
    fact_bindings: tuple[AdvisorFactBinding, ...] = ()
    subject_entities: tuple[str, ...] = ()
    verified_fact_texts: tuple[str, ...] = ()
    return_reversal_status: str = ""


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
        if (
            intent_key == "attribution"
            and _ATTRIBUTION_CAUSAL_CUE_RE.search(text_low)
            and _ATTRIBUTION_FLUCT_CUE_RE.search(text_low)
            and not _ATTRIBUTION_NON_REV_DOMAIN_RE.search(text_low)
        ):
            score = max(score, 13)
        elif (
            intent_key == "margin_waterfall"
            and re.search(r"(?:毛利|毛利率|利润率)", text_low)
            and re.search(
                r"(?:偏低|低|降|下滑|下降|缩水|变薄|差|为什么|为啥|原因|影响|费用|退货|销退)",
                text_low,
            )
        ):
            score = max(score, 14)
        elif (
            intent_key == "efficiency"
            and (
                re.search(r"(?:业务员|销售员|销售代表|开单人|人效|员工)", text_low)
                or (
                    re.search(
                        r"谁(?:排(?:行|名|第|在|倒数)|是(?:第|倒数|销冠|冠军|榜首|垫底)|卖得最|垫底)",
                        text_low,
                    )
                    and not re.search(
                        r"(?:哪[个家款些]|什么)(?:门店|店|超市|客户|商品|产品|单品|品项|品类)",
                        text_low,
                    )
                )
            )
            and re.search(
                r"(?:排(?:行|名|第|在|倒数)|名次|谁是第|第[一二两三四五六七八九十\d]+(?:名|位)?|"
                r"倒数第|销冠|榜首|冠军|亚军|季军|垫底|谁卖得最)",
                text_low,
            )
        ):
            score = max(score, 15)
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


_PROMO_METHOD_RE = re.compile(
    r"(?:试吃|试用|赠饮|品鉴|地推|海报|宣传|传单|贴画|陈列|堆头|买赠|满减|搭赠|促销方式|推广方式)"
)
_PROMO_CHOICE_CUE_RE = re.compile(
    r"(?:对比|比较|哪种|哪个|哪一种|更划算|划算|效果好|怎么选|怎么推|选哪种|适合|还是|vs|VS)"
)
_SALES_CALIBER_EXPLAIN_RE = re.compile(
    r"(?:(?:销售总额|毛销售额?|毛销|退前|销退|退货额?|净销售额?|净销|净额)"
    r".*(?:怎么算|如何计算|计算公式|计算口径|统计口径|数据从哪|数据来源|来源|怎么得来)"
    r"|(?:怎么算|如何计算|计算公式|计算口径|统计口径|数据从哪|数据来源)"
    r".*(?:销售总额|毛销售额?|毛销|退前|销退|退货额?|净销售额?|净销|净额))"
)


def _is_promo_comparison_query(message: str) -> bool:
    return bool(
        _PROMO_METHOD_RE.search(message)
        and _PROMO_CHOICE_CUE_RE.search(message)
        and not re.search(r"(?:应收|欠款|账龄|应付|资金占用|临期|过期|库存多少|花了多少)", message)
    )


def _fmt_plain_yuan_dec(val: Decimal) -> str:
    sign = "-" if val < 0 else ""
    q = abs(val).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{sign}¥{q:,.2f}"


def build_fictional_no_ledger_response(message: str, role: str) -> AdvisorChatResponse:
    """确定性处理虚构/纯假设或显式禁止查真实账本的问题（零 SQL、零真实账本数据、零外部扣费）。"""
    role_label = _ROLE_LABELS.get(role, role)
    raw = str(message or "").translate(_FW_NUM_TRANS).strip()

    if role == "sales" and re.search(r"(?:进价|采购价|成本|毛利)", raw):
        return AdvisorChatResponse(
            intent="help",
            intent_label="纯假设试算（权限边界）",
            engine_mode="permission_denied",
            role=role,
            role_label=role_label,
            reply=(
                "【纯假设场景 · 未查询公司真实账本】当前【一线业务员】视角不展示价格与成本试算，"
                "本轮亦未读取公司真实账本；如需演练假设利润算账，请切换至老板或财务视角。"
            ),
            disclosure=(
                "本回答按岗位权限与不查账要求处理，未读取公司真实 ERP 账本，亦未产生外部模型扣费。"
            ),
            route_decision="local_free",
        )

    cost_m = re.search(
        r"(?:进价|采购价|成本价?|进货价|拿货价)\s*(?:为|是|=|约)?\s*(\d+(?:\.\d+)?)\s*(?:元|块)?",
        raw,
    )
    price_m = (
        re.search(
            r"(?:售价|卖价|零售价|出货价|销售价|卖(?:出|价)?)\s*(?:为|是|=|约)?\s*(\d+(?:\.\d+)?)\s*(?:元|块)",
            raw,
        )
        or re.search(
            r"(?:售价|卖价|零售价|出货价|销售价)\s*(?:为|是|=|约)?\s*(\d+(?:\.\d+)?)",
            raw,
        )
        or re.search(
            r"(?:进价|采购价|成本价?|进货价|拿货价)\s*(?:为|是|=|约)?\s*\d+(?:\.\d+)?\s*(?:元|块)?[，,、\s]*"
            r"卖\s*(\d+(?:\.\d+)?)(?!\s*(?:箱|件|瓶|盒|袋|包|提|个|套|组|桶|支|听|罐|份|单|家))",
            raw,
        )
    )
    qty_m = re.search(
        r"(?:卖了?|卖出|销量|数量|共计|共|出货|订货|进货)\s*(?:为|是|=)?\s*(\d+(?:\.\d+)?)\s*"
        r"(箱|件|瓶|盒|袋|包|提|个|套|组|桶|支|听|罐|份)",
        raw,
    ) or re.search(r"(?:数量|销量)\s*(?:为|是|=)?\s*(\d+(?:\.\d+)?)", raw)
    fee_m = re.search(
        r"(?:费用|推广费|促销费|运费|固定费用|活动投入)\s*(?:为|是|=|约)?\s*(\d+(?:\.\d+)?)\s*(?:元|块)?",
        raw,
    )

    unit_cost = _to_decimal(cost_m.group(1)) if cost_m else None
    unit_price = _to_decimal(price_m.group(1)) if price_m else None
    qty = _to_decimal(qty_m.group(1)) if qty_m else None
    qty_unit = qty_m.group(2) if (qty_m and qty_m.lastindex and qty_m.lastindex >= 2) else "件"
    fixed_fee = _to_decimal(fee_m.group(1)) if fee_m else None

    if unit_cost is not None and unit_price is not None and unit_price > 0 and unit_cost >= 0:
        unit_profit = (unit_price - unit_cost).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        margin_pct = ((unit_price - unit_cost) * Decimal(100) / unit_price).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        metrics_out: list[AdvisorMetric] = [
            AdvisorMetric(
                label=f"单{qty_unit}毛利",
                value=_fmt_plain_yuan_dec(unit_profit),
                sub=(
                    f"售价 {_fmt_plain_yuan_dec(unit_price)} − "
                    f"进价 {_fmt_plain_yuan_dec(unit_cost)}"
                ),
                tone="good" if unit_profit >= 0 else "bad",
            ),
            AdvisorMetric(
                label="毛利率",
                value=f"{margin_pct:.2f}%",
                sub="公式：(售价 − 进价) ÷ 售价",
                tone="good"
                if margin_pct >= Decimal("15")
                else ("warn" if margin_pct >= 0 else "bad"),
            ),
        ]
        bullets_out = [
            (
                f"单{qty_unit}核算：{_fmt_plain_yuan_dec(unit_price)} − "
                f"{_fmt_plain_yuan_dec(unit_cost)} = {_fmt_plain_yuan_dec(unit_profit)}；"
                f"毛利率 = {_fmt_plain_yuan_dec(unit_profit)} ÷ "
                f"{_fmt_plain_yuan_dec(unit_price)} = {margin_pct:.2f}%。"
            ),
        ]
        if qty is not None and qty > 0:
            total_rev = (unit_price * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            total_cost = (unit_cost * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            total_profit = ((unit_price - unit_cost) * qty).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            qty_str = str(int(qty)) if qty == qty.to_integral_value() else f"{qty.normalize():f}"
            metrics_out.extend(
                [
                    AdvisorMetric(
                        label="假设总销售额",
                        value=_fmt_plain_yuan_dec(total_rev),
                        sub=f"{qty_str} {qty_unit} × {_fmt_plain_yuan_dec(unit_price)}",
                        tone="neutral",
                    ),
                    AdvisorMetric(
                        label="假设总毛利",
                        value=_fmt_plain_yuan_dec(total_profit),
                        sub=f"总成本 {_fmt_plain_yuan_dec(total_cost)}",
                        tone="good" if total_profit >= 0 else "bad",
                    ),
                ]
            )
            fee_part = ""
            if fixed_fee is not None and fixed_fee >= 0:
                net_after_fee = (total_profit - fixed_fee).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                metrics_out.append(
                    AdvisorMetric(
                        label="扣费后净额",
                        value=_fmt_plain_yuan_dec(net_after_fee),
                        sub=f"扣减费用 {_fmt_plain_yuan_dec(fixed_fee)}",
                        tone="good" if net_after_fee >= 0 else "bad",
                    )
                )
                fee_part = (
                    f"；扣减假设费用 {_fmt_plain_yuan_dec(fixed_fee)} "
                    f"后净额 {_fmt_plain_yuan_dec(net_after_fee)}"
                )
            reply_txt = (
                f"【纯假设算术试算 · 未查询公司真实账本】按题目给出的假设"
                f"（进价 {_fmt_plain_yuan_dec(unit_cost)}、售价 {_fmt_plain_yuan_dec(unit_price)}、"
                f"数量 {qty_str} {qty_unit}）："
                f"单{qty_unit}毛利 {_fmt_plain_yuan_dec(unit_profit)}，毛利率 {margin_pct:.2f}%；"
                f"总销售额 {_fmt_plain_yuan_dec(total_rev)}，"
                f"总成本 {_fmt_plain_yuan_dec(total_cost)}，"
                f"总毛利 {_fmt_plain_yuan_dec(total_profit)}{fee_part}。"
            )
            bullets_out.append(
                f"整批核算：总销售 {_fmt_plain_yuan_dec(total_rev)} − "
                f"总成本 {_fmt_plain_yuan_dec(total_cost)} = "
                f"总毛利 {_fmt_plain_yuan_dec(total_profit)}。"
            )
        else:
            reply_txt = (
                f"【纯假设算术试算 · 未查询公司真实账本】按题目给出的假设"
                f"（进价 {_fmt_plain_yuan_dec(unit_cost)}、"
                f"售价 {_fmt_plain_yuan_dec(unit_price)}）："
                f"单{qty_unit}毛利 {_fmt_plain_yuan_dec(unit_profit)}，毛利率 {margin_pct:.2f}%。"
            )
        bullets_out.append(
            "边界声明：本结果仅按你提供的假设数字确定性计算，未读取或引用公司真实账本。"
        )
        return AdvisorChatResponse(
            intent="help",
            intent_label="纯假设算术试算",
            engine_mode="deterministic",
            role=role,
            role_label=role_label,
            reply=reply_txt,
            metrics=metrics_out,
            bullets=bullets_out,
            disclosure=(
                "本回答仅依据题目中的假设参数确定性试算，"
                "未查询公司真实 ERP 账本，亦未产生外部模型扣费。"
            ),
            route_decision="local_free",
        )

    # 非算术类的虚构复盘 / 虚构推广 / 不查账推演：按题型给出结构化方案，绝不混入真实公司报表
    if re.search(r"(?:推广|新品|试吃|海报|促销|活动|铺货|渠道)", raw):
        reply_txt = (
            "【虚构推演 · 未查询公司真实账本】已按要求不读取公司真实账本与报表。"
            "针对虚构的新品推广场景，可按「客群匹配 → 单店投入拆分 → 2周 A/B 验证 → 放量」推演："
            "首单破冰优先在高峰客流点做短时试吃，广覆盖提醒优先用低边际成本的海报与基础陈列。"
        )
        bullets_out = [
            "投入拆分：先列明试吃（人工+样品+损耗）与海报（物料+张贴）的单店投入，不拍脑袋估 ROI。",
            "对照试点：挑两组客流与业态相近的门店做 2 周 A/B 对照，比较首单转化、复购与单店增量。",
            "放量门槛：仅当增量产出稳定覆盖单店活动投入且退货率不抬头时，再扩大铺市范围。",
        ]
    elif re.search(r"(?:复盘|总结|汇报|回顾|反思)", raw):
        reply_txt = (
            "【虚构复盘 · 未查询公司真实账本】已按要求不读取公司真实账本与历史报表。"
            "虚构案例复盘可按「目标与结果对齐 → 关键拆解 → 根因与反例 → 下期动作」展开；"
            "把你设定的虚构背景数字贴给我，我可以按纯假设口径帮你逐项算清并梳理结论。"
        )
        bullets_out = [
            "结果对齐：列出虚构目标值、实际达成值与差额（禁止与真实公司数据混写）。",
            "结构归因：区分大盘环境、网点动销、重点品项与执行动作四类影响因素。",
            "行动闭环：给每条下期动作明确责任人、时间节点与止损/复盘指标。",
        ]
    else:
        reply_txt = (
            "【非账本推演 · 未查询公司真实账本】已按要求跳过公司账本与日期限制，未引用真实报表。"
            "请补充你希望推演的假设参数（如进价、售价、销量或场景条件），我会仅基于假设试算或梳理方案。"
        )
        bullets_out = [
            "支持直接输入假设算术参数（如“进价 35、售价 48、卖 100 箱”），本机按高精度精确计算。",
            "本模式全程不查真实 ERP 账本，也不会触发云端积分扣费。",
        ]
    return AdvisorChatResponse(
        intent="help",
        intent_label="非账本推演（未查真实账本）",
        engine_mode="deterministic",
        role=role,
        role_label=role_label,
        reply=reply_txt,
        bullets=bullets_out,
        disclosure="本回答按要求未查询公司真实账本，不含真实公司数据，亦未产生外部模型扣费。",
        route_decision="local_free",
    )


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
        ch for ch in text if unicodedata.category(ch) != "Cf" and not ("\ufe00" <= ch <= "\ufe0f")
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
    r"|昨[日天]|今[日天]|前天|上周|上星期|本周|这周|上个?月|本月|当月|这个?月|近(\d{1,3})天"
    r"|(?:(?:再)?(?:往前|向前|朝前|往回|向回|朝回)(?:再)?(?:推|挪|移|倒|翻|查|看|算|数)?一?个?月|再上(?:一)?个?月)"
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
            name_str.split()[0] if name_str and (" " in name_str or "\u3000" in name_str) else ""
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


def match_advisor_stores(session: Session, tenant_id: str, message: str) -> list[tuple[str, str]]:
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
        redacted_texts, _san = sanitize_prompt_texts(session, viewer, [question, polish_base_reply])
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
    r"(?:(?<=^)|(?<=[\s。；;？?！!\n：:，,]))"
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
        elif unit in ("%", "个百分点", "百分点", "个点"):
            tol = _POLISH_PCT_TOL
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


_FX_CURR_NAME_PAT = (
    r"(?:数字人民币|央行数字货币|数字货币|虚拟货币|加密货币|比特币|以太坊|泰达币|狗狗币|"
    r"美元|美金(?:元|现钞)?|美圆|米元|美刀|港元|港币(?:现钞)?|港纸|澳门币|澳门元|澳纸|葡币|葡纸|"
    r"欧元|欧罗|欧币|日元|日圆|日円|日币|日本币|日纸|円|英镑|英磅|英币|韩元|韩币|新台币|台币|台纸|"
    r"卢布|卢比|泰铢|泰币|越南盾|越币|荷兰盾|印尼盾|盾|令吉|林吉特|马来西亚币|马来币|马币|"
    r"菲币|菲律宾比索|阿根廷比索|墨西哥比索|智利比索|哥伦比亚比索|比索|披索|"
    r"印尼币|瑞郎|瑞士法郎|瑞士币|法郎|马克(?![杯笔思])|克朗|科朗|兹罗提|里拉|谢克尔|新谢克尔|迪拉姆|雷亚尔|里亚尔|"
    r"先令|第纳尔|兰特|瑞尔|奈拉|福林|坚戈|格查尔|索尔|玻利瓦尔|图格里克|曼纳特|马纳特|苏姆|索姆|"
    r"塔卡|基普|阿富汗尼|夸查|塞地|普拉|瓦图|阿里亚里|乌吉亚|帕安加|伦皮拉|科多巴|巴波亚|瓜拉尼|列伊|列弗|拉里|德拉姆|"
    r"澳元|澳币|加元|加币|新元|新币|新加坡元|新加坡币|新西兰元|新西兰币|缅元|缅甸元|"
    r"美分|欧分|便士|外币|外汇|"
    r"[\u4e00-\u9fff]{1,6}(?<!人民)(?<!本)(?<!法)(?<!货)币|"
    r"[\u4e00-\u9fff]{1,6}(?:镑|铢|卢比|卢布|比索|披索|令吉|林吉特|法郎|克朗|科朗|里拉|迪拉姆|谢克尔|"
    r"雷亚尔|里亚尔|先令|第纳尔|兹罗提|兰特|瑞尔|奈拉|福林|坚戈|格查尔|索尔|玻利瓦尔|图格里克|曼纳特|马纳特|苏姆|索姆|塔卡|基普))"
)
_NON_CNY_CODE_MASK_RE = re.compile(
    r"(?:\{\{[A-Z0-9_]+\}\}|(?<![A-Za-z0-9])(?:SKU|CUST|DOC|SO|RET|PO|PAY|STORE|SC|WO|LF)-[A-Za-z0-9_-]+)"
)
_NON_CNY_CN_NUMERAL_RE = re.compile(
    r"(?<!万)(?<!千)(?<!仟)[零〇一二两三四五六七八九十壹贰叁肆伍陆柒捌玖拾]+"
    r"[十百千万亿拾佰仟][零〇一二两三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟]*"
)
_NON_CNY_POST_NUM_LATIN_RE = re.compile(
    r"\d+(?:,\d{3})*(?:\.\d+)?\s*(?:[（(]\s*)?([A-Za-z]{2,12})(?![A-Za-z0-9_-])"
)
_NON_CNY_PRE_NUM_LATIN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])([A-Za-z]{2,6})\s+[-+]?\d+(?:,\d{3})*(?:\.\d+)?"
)
_NON_CNY_POST_NUM_YUAN_VAR_RE = re.compile(
    r"\d+(?:,\d{3})*(?:\.\d+)?\s*(?:[（(]\s*)?([\u4e00-\u9fff]{0,8}(?:元|圆|円))"
)
_NON_CNY_POST_NUM_SHIELD_RE = re.compile(
    r"\d+(?:,\d{3})*(?:\.\d+)?\s*(?:[（(]\s*)?([\u4e00-\u9fff]{0,6}盾|美?刀(?![具片把])|[\u4e00-\u9fff]{1,4}纸)"
)
_NON_CNY_POST_NUM_CJK_TOKEN_RE = re.compile(
    r"\d+(?:,\d{3})*(?:\.\d+)?[ \t]*([\u4e00-\u9fff]{1,10})"
)
_NON_CNY_POST_NUM_PAREN_UNIT_RE = re.compile(
    r"\d+(?:,\d{3})*(?:\.\d+)?\s*[（(]\s*([\u4e00-\u9fff]{1,8})\s*[)）]"
)
_APPROVED_PAREN_TAG_SET: frozenset[str] = frozenset(
    {
        "待核",
        "已核",
        "本机",
        "含税",
        "不含税",
        "未税",
        "税前",
        "税后",
        "净额",
        "毛额",
        "合计",
        "小计",
        "总计",
        "预估",
        "暂估",
        "持平",
        "新增",
    }
)
_APPROVED_POST_NUM_CJK_PREFIX_RE = re.compile(
    r"^(?:"
    r"人民币元?|本币|亿元|万元|千元|百元|十元|元整|元|块(?:钱)?|角|毛(?!里)|分(?:钱|钟)?|亿|万|千|百|"
    r"个?(?:百分点|千分点|万分点|基点|点|自然周|自然日|自然月|工作日|季度|账期|周期|批次|小时|钟头|星期|礼拜|"
    r"月|商品|产品|畅销品|滞销品|动销品|爆品|新品|品类|品种|品项|单品|品牌|厂家|供应商|"
    r"门店|重点店|大店|老店|新店|网点|客户|大客户|老客户|重点客户|终端|仓库|仓位|渠道|"
    r"业务员|人员|员工|代表|席位|等级|档位|层级|维度|阶段|步骤|动作|问题|风险|信号|指标|口径)|"
    r"千分之|万分之|百分之|"
    r"年|月|日(?!(?:元|圆|円|币|纸|本))|号|天|周|季|时|秒|倍|成|折|"
    r"单|笔|家|店|户|座|间|条|项|批|次|回|轮|趟|遍|件|箱|瓶|包|袋|盒|提|罐|桶|听|支|根|张|份|套|组|托|板|车|辆|柜|台(?!(?:币|湾币|纸|新))|"
    r"吨|千克|公斤|克(?!(?:朗|罗))|毫克|斤|两|升|毫升|千米|公里|厘米|毫米|平方米|平米|平方|米(?!(?:元|刀|金))|千瓦(?:时)?|瓦|度|"
    r"人次|人|名|位|个|只|款|种|类|品|码|页|行|列|字|句|段|篇|章|节|"
    r"增长|上涨|上升|下降|下跌|下滑|回落|持平|减少|增加|多卖|少卖|提升|改善|恶化|波动|变化|变动|"
    r"环比|同比|较|比(?!(?:索|特|尔|利时))|占|达|达到|超|超过|不足|不到|低于|高于|多于|少于|优于|差于|约(?!旦)|"
    r"处于|属于|位于|存在|出现|发生|以上|以下|以内|之内|左右|上下|出头|开外|待核|需|仍|尚|未|已|不|没|均|都|也(?!门)|"
    r"但|而|且|并|或|和|与|及|的|地|得|为|是|有|无|在|于|至|到|起|止|后|前|内|外|中(?!非法郎)|里(?!(?:拉|亚尔))|上|下|间|余|多(?!米尼)|来"
    r")"
)
_BARE_SCALE_OR_GENERIC_UNIT_SET: frozenset[str] = frozenset(
    {"万", "亿", "千", "百", "千万", "百万", "十万", "个", "元"}
)
_APPROVED_POST_SCALE_TAIL_RE = re.compile(
    r"^(?:元|人民币|本币|以上|以下|以内|之内|左右|上下|出头|开外|余|多(?!米尼)|来|"
    r"超市|便利店|商行|订单|客户|门店|重点店|大店|老店|新店|网点|"
    r"商品|产品|畅销品|滞销品|动销品|爆品|新品|单品|品类|品项|品牌|厂家|供应商|冰柜|设备|仓库|电|车|箱|"
    r"增长|下降|下跌|下滑|上涨|达|占|为|是|有|的|但|而|且|并|或|和|与|及)"
)
_NON_CNY_FX_CONV_RE = re.compile(
    r"(?:按(?:当前|实时|最新)?汇率|汇率(?:折算|换算|折合|兑换)|"
    r"(?:折算|换算|折合|兑换|折成|换成|转成|兑成|转为|换为|折为|兑为|折|合|换|兑|转)\s*(?:成|为)?)\s*"
    r"([A-Za-z]{2,10}|[\u4e00-\u9fff]{0,8}(?:币|元|圆|円|金|刀|纸|镑|磅|铢|盾|卢比|卢布|比索|披索|令吉|林吉特|"
    r"法郎|瑞郎|克朗|科朗|里拉|迪拉姆|谢克尔|雷亚尔|里亚尔|马克|先令|第纳尔|兹罗提|兰特|瑞尔|奈拉|福林|坚戈|格查尔|索尔|玻利瓦尔|图格里克|曼纳特|马纳特|苏姆|索姆|塔卡|基普))"
)
_ALLOWED_LATIN_AFTER_NUM: frozenset[str] = frozenset(
    {
        "cny",
        "rmb",
        "bp",
        "bps",
        "pp",
        "pct",
        "sku",
        "skus",
        "spu",
        "spus",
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
)
_ALLOWED_LATIN_BEFORE_NUM: frozenset[str] = frozenset(
    {
        "cny",
        "rmb",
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
        "top",
        "no",
        "sc",
        "wo",
        "lf",
        "id",
        "v",
        "ver",
    }
)
_ALLOWED_YUAN_SUFFIX_SET: frozenset[str] = frozenset(
    {"元", "万元", "亿元", "千元", "百元", "十元", "元整", "人民币元"}
)
_ALLOWED_CONV_TARGET_SET: frozenset[str] = frozenset(
    {"元", "万元", "亿元", "千元", "百元", "十元", "人民币", "人民币元", "本币"}
)


def _expand_cn_numerals_for_currency_probe(text_in: str) -> str:
    def _repl(m: re.Match[str]) -> str:
        tok = m.group(0)
        if tok in {"千万", "十万火急", "百货", "百年", "千方百计"}:
            return tok
        return " 999 "

    return _NON_CNY_CN_NUMERAL_RE.sub(_repl, text_in)


def has_non_cny_currency_or_unit(text_in: str, allowed_corpus: str = "") -> bool:
    """封闭世界人民币单位白名单校验：除合法人民币/比例/计数单位及基文固有词外，一切外币/数字货币/非标币种单位一律拒收。"""
    s = unicodedata.normalize("NFKC", _strip_invisible_cf(str(text_in or ""))).strip()
    if not s:
        return False
    corpus = unicodedata.normalize("NFKC", _strip_invisible_cf(str(allowed_corpus or "")))
    if re.search(
        r"(?:数字人民币|(?:央行)?数字货币|虚拟货币|虚拟币|加密货币|加密币|稳定币|外币|外汇)",
        s,
    ):
        return True
    s_expanded = _expand_cn_numerals_for_currency_probe(s)
    if _FOREIGN_CURRENCY_RE.search(s) or _FOREIGN_CURRENCY_RE.search(s_expanded):
        return True
    s_no_cny = re.sub(r"人民币元?|本币|法币|货币资金|货币", " ", s_expanded)
    for m_bi in re.finditer(r"[\u4e00-\u9fffA-Za-z]{1,8}币", s_no_cny):
        w_bi = m_bi.group(0)
        if w_bi not in corpus:
            return True
    s_masked = _NON_CNY_CODE_MASK_RE.sub(" ", _mask_dates_and_ordinals_keep_len(s_no_cny))
    for m_lat in _NON_CNY_POST_NUM_LATIN_RE.finditer(s_masked):
        tok_l = m_lat.group(1)
        if tok_l.lower() not in _ALLOWED_LATIN_AFTER_NUM and tok_l not in corpus:
            return True
    for m_pre in _NON_CNY_PRE_NUM_LATIN_RE.finditer(s_masked):
        tok_p = m_pre.group(1)
        if tok_p.lower() not in _ALLOWED_LATIN_BEFORE_NUM and tok_p not in corpus:
            return True
    for m_yv in _NON_CNY_POST_NUM_YUAN_VAR_RE.finditer(s_masked):
        tok_y = m_yv.group(1)
        if (
            tok_y not in _ALLOWED_YUAN_SUFFIX_SET
            and not tok_y.endswith(("单元", "多元", "公元", "纪元", "状元", "开元"))
            and tok_y not in corpus
        ):
            return True
    for m_sh in _NON_CNY_POST_NUM_SHIELD_RE.finditer(s_masked):
        tok_s = m_sh.group(1)
        if not tok_s.endswith(("矛盾", "后盾", "护盾")) and tok_s not in corpus:
            return True
    for m_cjk in _NON_CNY_POST_NUM_CJK_TOKEN_RE.finditer(s_masked):
        tok_c = m_cjk.group(1)
        m_pref = _APPROVED_POST_NUM_CJK_PREFIX_RE.search(tok_c)
        if m_pref is None and tok_c not in corpus:
            return True
        if m_pref is not None and tok_c not in corpus:
            rem_c = tok_c
            while rem_c:
                mp_step = _APPROVED_POST_NUM_CJK_PREFIX_RE.search(rem_c)
                if mp_step is None or mp_step.group(0) not in _BARE_SCALE_OR_GENERIC_UNIT_SET:
                    break
                rem_c = rem_c[mp_step.end() :]
                if rem_c and (
                    _APPROVED_POST_SCALE_TAIL_RE.search(rem_c) is None
                    and _APPROVED_POST_NUM_CJK_PREFIX_RE.search(rem_c) is None
                ):
                    return True
                if (
                    rem_c
                    and _APPROVED_POST_NUM_CJK_PREFIX_RE.search(rem_c) is not None
                    and _APPROVED_POST_NUM_CJK_PREFIX_RE.search(rem_c).group(0)  # type: ignore[union-attr]
                    not in _BARE_SCALE_OR_GENERIC_UNIT_SET
                    and _APPROVED_POST_SCALE_TAIL_RE.search(rem_c) is None
                ):
                    break
    for m_pu in _NON_CNY_POST_NUM_PAREN_UNIT_RE.finditer(s_masked):
        tok_pu = m_pu.group(1)
        if (
            tok_pu not in _APPROVED_PAREN_TAG_SET
            and _APPROVED_POST_NUM_CJK_PREFIX_RE.search(tok_pu) is None
            and tok_pu not in corpus
        ):
            return True
    for m_cv in _NON_CNY_FX_CONV_RE.finditer(s_expanded):
        tgt = m_cv.group(1)
        if tgt not in _ALLOWED_CONV_TARGET_SET and tgt.lower() not in {"cny", "rmb"}:
            return True
    return False


_CLAIM_TOKEN_SCAN_RE = re.compile(
    r"(?P<sign>[+-])?\s*(?P<curr>¥|￥|\$|€|£|₹|₩|₽|฿|₫|₱|₪|₴|₦|₲|₵|₡|₸|₺|₼|₾|₿)?\s*"
    r"(?P<num>\d+(?:,\d{3})*(?:\.\d+)?)"
    r"\s*(?P<unit>个自然周|个百分点|百分点|个千分点|千分点|千分之|千分比|个万分点|万分点|万分之|个基点|亿元|万元|小时|个点|基点|"
    r"个\s*bps|个\s*BP|bps|BPS|bp|BP|‰|‱|" + _FX_CURR_NAME_PAT[3:-1] + r"|刀|"
    r"USD|HKD|MOP|EUR|JPY|GBP|KRW|INR|THB|SGD|AUD|CAD|TWD|MYR|VND|IDR|PHP|RUB|CHF|PLN|SEK|NOK|DKK|NZD|AED|ARS|TRY|BTC|ETH|USDT|"
    r"亿|万|%|元|块|单|笔|家|店|条|项|批|件|箱|瓶|人|周|天|日)?",
    re.IGNORECASE,
)
_FOREIGN_CURRENCY_RE = re.compile(
    r"(?:(?:\$|€|£|₹|₩|₽|฿|₫|₱|₪|₴|₦|₲|₵|₡|₸|₺|₼|₾|₿|R\$|US\$|HK\$|NT\$|S\$|A\$|C\$|NZ\$)\s*[-+]?\d"
    r"|(?<![A-Za-z])(?:Rs\.?|RM|Rp|kr|zł|USD|HKD|MOP|EUR|JPY|GBP|KRW|AUD|CAD|SGD|TWD|INR|THB|MYR|VND|PHP|IDR|RUB|CHF|NZD|ZAR|BRL|MXN|AED|SAR|TRY|ARS|PLN|SEK|NOK|DKK|BTC|ETH|USDT)\s*[-+]?\d"
    r"|(?:" + _FX_CURR_NAME_PAT + r"\s*[-+]?\d)"
    r"|\d+(?:,\d{3})*(?:\.\d+)?\s*(?:[（(]\s*)?(?:(?:千|百|十)?(?:万|亿)\s*)?(?:"
    + _FX_CURR_NAME_PAT[3:-1]
    + r"|刀|円|盾|"
    r"(?:USD|HKD|MOP|EUR|JPY|GBP|KRW|AUD|CAD|SGD|TWD|INR|THB|MYR|VND|PHP|IDR|RUB|CHF|NZD|ZAR|BRL|MXN|AED|SAR|TRY|ARS|PLN|SEK|NOK|DKK|BTC|ETH|USDT)(?![A-Za-z]))"
    r"|(?:(?:人民币|本币)以外的(?:币种[：:\s]*)?" + _FX_CURR_NAME_PAT + r")"
    r"|(?:" + _FX_CURR_NAME_PAT + r"\s*(?:计价|结算|报价|标价|折算|换算|现钞|等值|口径))"
    r"|(?:(?:以|按|用|采|采用|标价为)\s*(?:(?:千|百|十)?(?:万|亿)\s*)?"
    + _FX_CURR_NAME_PAT
    + r"\s*(?:为口径|口径|计价?|结算|折算|换算|报价|标价|表示|核算|统计)?)"
    r"|(?:按(?:当前|实时|最新)?汇率|汇率(?:折算|换算|折合|兑换)|"
    r"(?:折算|换算|折合|兑换|折成|换成|转成|兑成|转为|换为|折为|兑为|折|合|换|兑|转)\s*(?:成|为)?\s*"
    + _FX_CURR_NAME_PAT
    + r"))",
    re.IGNORECASE,
)
_OFFTOPIC_LITERARY_HALLUCINATION_RE = re.compile(
    r"(?:情景剧|短剧|网剧|微电影|话剧|音乐剧|快板|相声|小品|评书|说唱|顺口溜|绕口令|三句半|脱口秀|"
    r"[\u4e00-\u9fff]{1,8}(?:文案|话术|口播|台词|软文|推文|剧本)|"
    r"(?:公众号|朋友圈|小红书|抖音|短视频|直播(?:间)?|带货|营销|社群|私域(?:运营)?|电商|商品详情页|详情页|宣传|推广|种草|探店|促销)"
    r"(?:文案|话术|脚本|口播|台词|开场白|软文|推文|笔记|海报)|"
    r"软文|推文|种草笔记|探店脚本|促销海报|直播话术|带货话术|直播开场白|广告脚本|广告文案|活动策划(?:案|书)?|宣传片(?:脚本)?|Vlog|藏头诗|打油诗|主持词|演讲稿)",
    re.IGNORECASE,
)
_DOC_CONFIRMED_STATUS_RE = re.compile(
    r"(?:已确认|经确认)(?:的)?(?:采购单|采购订单|销售单|订单|退货单|结算单|回款单|单据|收款单)"
)
_NEGATIVE_EVIDENCE_DISCLAIMER_RE = re.compile(
    r"(?:尚无|暂无|并无|没有|(?:尚未|还未|仍未|暂未|未)?(?:见|发现|查到|看到)|缺少|缺乏)"
    r"(?:任何|明确|直接|充分|已确认|经确认|已核实)?"
    r"[^。；，,\n]{0,14}(?:证据|实证|佐证|凭据|依据|记录|事实|根因|原因|迹象|证明|核实结果)"
    r"|(?:还不能|尚不能|并不能|不能|无法|不足以|尚不足以|难以)(?:证明|证实|确认|断定|认定|说明|得出)"
    r"|(?:尚未|还未|仍未|暂未)(?:证实|证明|核实|确认|查明|发现|见到)"
)
_CERTAINTY_CAUSE_MARKER_RE = re.compile(
    r"(?<!尚无)(?<!暂无)(?<!并无)(?<!没有)(?<!未见)(?<!缺少)"
    r"(?:已确认|经确认|经核实|已核实|已证实|经证实|已查明|经查明|已查实|经查实|"
    r"查明|证实|确系|确属|确定是|完全是|主因是|根本原因是|直接原因是|核心原因是|真正原因是|"
    r"归因于|主要是因为|系因|原因是)"
)
_ADVERSATIVE_SUBCLAUSE_SPLIT_RE = re.compile(
    r"[，,]+|(?=(?:但是|但|然而|不过|只是|可是|实则|实际上|同时|与此同时|而且|并且|"
    r"所以|因此|因而|进而|从而|于是|结果|以致|以至于|导致|致使|造成|引发|使得))"
    r"|(?<=[\u4e00-\u9fff]{5})(?=(?:却|反而|反倒|偏偏))"
    r"|(?<!从)(?<!进)而(?!(?:已|言))"
)
_CAUSAL_ASSERTION_VERB_RE = re.compile(
    r"(?:直接导致|导致了?|造成了?|引发了?|引起的?|带来的?|致使|使得|拖垮了?|抢走了?|抢光了?|分流了?|吸走了?|归咎于)"
)
_PREVENTIVE_OR_HYPOTHETICAL_MODAL_RE = re.compile(
    r"(?:防止|以防|避免|严防|防范|以免|免得|省得|预防|谨防|防备|杜绝|"
    r"(?<!相)(?<!自)若|如果|假如|假使|倘若|(?<!主)(?<!首)(?<!重)(?<!必)(?<!需)要是|一旦|万一|否则)"
)
_PRESCRIPTIVE_OR_HYPOTHETICAL_CAUSE_RE = re.compile(
    r"(?:建议|需要|应当|应该|优先|尽快|检查|巡检|巡店|维护|补货|"
    r"防止|以防|避免|严防|防范|以免|免得|省得|预防|谨防|若|如果|假如|一旦|否则)"
)
_HARD_EXTERNAL_MUNICIPAL_OR_CLOSURE_RE = re.compile(
    r"(?:(?:封|修|挖|堵|拦)(?:了|着|过|住|死)?[^。；，,\n]{0,4}(?:路|街|道|门)|"
    r"(?:路|道路|街道|路段|门口|整条街)[^。；，,\n]{0,6}(?:被|给|已经|已|在|正在)?(?:封|修|堵|挖|围挡|施工|管制|整治|停摆)|"
    r"修地铁|围挡|施工|拆迁|城管(?:整治)?|极端天气|暴雨|台风|暴雪|冰雹|寒潮|高温|停水|停电|断网|火灾|罢工|"
    r"音乐节|演唱会|展会|展销会|赛事|球赛|马拉松|庙会|集市|夜市|大卖场(?:开业)?|开了?新店|新开(?:了一家|业|店|卖场|商场|超市)?|商圈(?:改造|重开)|"
    r"封控|疫情|搬(?:走|迁|离|去)|迁(?:走|址|离)|不再营业|停止营业|暂停营业|停摆|停业|歇业|关店|闭店|关门|闭门|倒闭|撤(?:店|走|场|柜)|退租|破产|跑路)"
)
_SEVERE_COLLAPSE_OR_LOSS_RE = re.compile(
    r"(?:(?:客流|人流|客源|人气|生源|客户|顾客|客人|消费者|买家|生意|营业额|销售额|营收|销量|订单)[^。；，,\n]{0,10}"
    r"(?:枯竭|腰斩|断崖|骤降|锐减|暴跌|清零|归零|消失|流失(?:了)?(?:[一二两三四五六七八九十\d]+成|一大?半|一半|许多|很多)?|"
    r"没了|光了|跑光|走光|散光|减少|下滑|下降|"
    r"(?:掉|降|跌|少|缩水|砍|减)(?:了)?(?:[一二两三四五六七八九十\d]+成|一大?截|大截|一大?半|一半(?:还多)?|半数|许多|很多|不少|大半|好几成))"
    r"|(?:客流|人流|客源|人气|生源|客户|顾客|客人|消费者|买家|生意|订单|销量|营业额|销售额|营收)[^。；，,\n]{0,10}"
    r"(?:被|给|叫|让)[^。；，,\n]{0,10}[\u4e00-\u9fff]{1,3}(?:走|光|跑|没|黄|垮|死|空|绝|断)(?:了)?"
    r"|(?:抢|分流|吸|拉|撬)(?:走|光|跑)(?:了)?[^。；，,\n]{0,6}(?:客流|客源|客户|顾客|客人|生意)"
    r"|(?:把|将)(?:客流|客源|客户|顾客|客人|生意)[^。；，,\n]{0,6}(?:都|全)?(?:抢|分流|吸|拉|撬)(?:走|光|跑)(?:了)?"
    r"|(?:客人|顾客|客户|消费者)[^。；，,\n]{0,8}(?:都|全|基本|几乎)?(?:不进门|不上门|不来|不敢来)(?:了)?"
    r"|(?:生意|门店|店里|经营|买卖|整条街|街上)[^。；，,\n]{0,10}"
    r"(?:不好做|越来越难做|难做|太难做|没法做|差了(?:一大?截|很多|不少)|一落千丈|"
    r"冷清|冷冷清清|萧条|惨淡|做不下去|干不下去|撑不下去|停摆|黄了|垮了|(?:基本|几乎|都|全)?没人(?:了)?)"
    r"|冷冷清清|无人问津|门可罗雀)"
)
_HARD_COLLAPSE_OR_CLOSURE_FACT_RE = re.compile(
    r"(?:(?:客流|人流|客源|人气|生源|客户|顾客|客人|消费者|买家|生意|营业额|销售额|营收|销量|订单)[^。；，,\n]{0,10}"
    r"(?:枯竭|腰斩|断崖|骤降|锐减|暴跌|清零|归零|消失|"
    r"流失(?:了)?(?:[一二两三四五六七八九十\d]+成|一大?半|一半|许多|很多)|"
    r"没了|光了|跑光|走光|散光|"
    r"(?:掉|降|跌|少|缩水|砍|减)(?:了)?(?:[一二两三四五六七八九十\d]+成|一大?截|大截|一大?半|一半(?:还多)?|半数|许多|很多|不少|大半|好几成))"
    r"|(?:客流|人流|客源|人气|生源|客户|顾客|客人|消费者|买家|生意|订单|销量|营业额|销售额|营收)[^。；，,\n]{0,10}"
    r"(?:被|给|叫|让)[^。；，,\n]{0,10}[\u4e00-\u9fff]{1,3}(?:走|光|跑|没|黄|垮|死|空|绝|断)(?:了)?"
    r"|(?:抢|分流|吸|拉|撬)(?:走|光|跑)(?:了)?[^。；，,\n]{0,6}(?:客流|客源|客户|顾客|客人|生意)"
    r"|(?:把|将)(?:客流|客源|客户|顾客|客人|生意)[^。；，,\n]{0,6}(?:都|全)?(?:抢|分流|吸|拉|撬)(?:走|光|跑)(?:了)?"
    r"|(?:客人|顾客|客户|消费者)[^。；，,\n]{0,8}(?:都|全|基本|几乎)?(?:不进门|不上门|不来|不敢来)(?:了)?"
    r"|(?:生意|门店|店里|经营|买卖|整条街|街上)[^。；，,\n]{0,10}"
    r"(?:不好做|越来越难做|难做|太难做|没法做|差了(?:一大?截|很多|不少)|一落千丈|"
    r"冷清|冷冷清清|萧条|惨淡|做不下去|干不下去|撑不下去|停摆|黄了|垮了|(?:基本|几乎|都|全)?没人(?:了)?)"
    r"|冷冷清清|无人问津|门可罗雀|"
    r"不再营业|停止营业|暂停营业|停摆|停业|歇业|关店|闭店|关门|闭门|倒闭|撤(?:店|走|场|柜)|退租|破产|跑路)"
)
_SENT_HYPOTHETICAL_OR_ADVANCE_PREVENT_RE = re.compile(
    r"(?:(?<!相)(?<!自)若|如果|假如|假使|倘若|(?<!主)(?<!首)(?<!重)(?<!必)(?<!需)要是|一旦|万一|"
    r"提前[^。；;！!\n]{0,14}(?:预防|防止|以防|防范|备货|应对|安排|准备))"
)
_EXTERNAL_OR_FIELD_CAUSE_NOUN_RE = re.compile(
    r"(?:竞争门店|竞争对手|竞品|对手|友商|大促|降价|买断|窜货|断供|断货|冰柜|冷柜|"
    r"(?:封|修|挖|堵|拦)(?:了|着|过|住|死)?[^。；，,\n]{0,4}(?:路|街|道|门)|"
    r"(?:路|道路|街道|路段|门口|整条街)[^。；，,\n]{0,6}(?:被|给|已经|已|在|正在)?(?:封|修|堵|挖|围挡|施工|管制|整治|停摆)|"
    r"修地铁|围挡|施工|拆迁|城管(?:整治)?|极端天气|暴雨|台风|暴雪|冰雹|寒潮|高温|停水|停电|断网|火灾|罢工|"
    r"音乐节|演唱会|展会|展销会|赛事|球赛|马拉松|庙会|集市|夜市|大卖场(?:开业)?|开了?新店|新开(?:了一家|业|店|卖场|商场|超市)?|商圈(?:改造|重开)|"
    r"(?:客流|人流|客源|人气|生源|客户|顾客|客人|消费者|买家|生意|营业额|销售额|营收|销量|订单)[^。；，,\n]{0,10}"
    r"(?:枯竭|腰斩|断崖|骤降|锐减|暴跌|流失(?:了)?(?:[一二两三四五六七八九十\d]+成|一大?半|一半|许多|很多)?|"
    r"清零|归零|消失|没了|光了|跑光|走光|散光|减少|下滑|下降|"
    r"(?:掉|降|跌|少|缩水|砍|减)(?:了)?(?:[一二两三四五六七八九十\d]+成|一大?截|大截|一大?半|一半(?:还多)?|半数|许多|很多|不少|大半|好几成))|"
    r"(?:客流|人流|客源|人气|生源|客户|顾客|客人|消费者|买家|生意|订单|销量|营业额|销售额|营收)[^。；，,\n]{0,10}"
    r"(?:被|给|叫|让)[^。；，,\n]{0,10}[\u4e00-\u9fff]{1,3}(?:走|光|跑|没|黄|垮|死|空|绝|断)(?:了)?|"
    r"(?:抢|分流|吸|拉|撬)(?:走|光|跑)(?:了)?[^。；，,\n]{0,6}(?:客流|客源|客户|顾客|客人|生意)|"
    r"(?:把|将)(?:客流|客源|客户|顾客|客人|生意)[^。；，,\n]{0,6}(?:都|全)?(?:抢|分流|吸|拉|撬)(?:走|光|跑)(?:了)?|"
    r"(?:客人|顾客|客户|消费者)[^。；，,\n]{0,8}(?:都|全|基本|几乎)?(?:不进门|不上门|不来|不敢来)(?:了)?|"
    r"(?:生意|门店|店里|经营|买卖|整条街|街上)[^。；，,\n]{0,10}"
    r"(?:不好做|越来越难做|难做|太难做|没法做|差了(?:一大?截|很多|不少)|一落千丈|"
    r"冷清|冷冷清清|萧条|惨淡|做不下去|干不下去|撑不下去|停摆|黄了|垮了|(?:基本|几乎|都|全)?没人(?:了)?)|"
    r"冷冷清清|无人问津|门可罗雀|"
    r"地铁站?|公交站?|工厂|学校|商场开业|放假|封控|疫情|"
    r"搬(?:走|迁|离|去)|迁(?:走|址|离)|装修|换老板|转让|不再营业|停止营业|暂停营业|停摆|停业|歇业|关店|闭店|关门|闭门|倒闭|撤(?:店|走|场|柜)|退租|破产|跑路)"
)
_DIRECT_CLOSURE_OR_INCIDENT_RE = re.compile(
    r"(?:(?:已|已经|现已|处于|出现|遭遇|发生|永久|彻底|突然).{0,6}"
    r"(?:不再营业|停止营业|停业|歇业|关店|闭店|关门|闭门|倒闭|撤店|退租|破产|跑路|封门|封路|冷柜故障|冰柜故障|修路封门))"
    r"|(?:(?:门店|店面|铺面|终端|这家店|那家店|该店|超市|便利店|商行|小铺|客户).{0,8}"
    r"(?:已|已经|永久|彻底)?(?:不再营业|停止营业|停业|歇业|关店|闭店|关门|闭门|倒闭|撤店|退租|破产|跑路))"
)
_UNCERTAIN_QUALIFIER_RE = re.compile(
    r"(?:待核|待查|待确认|待现场确认|待进一步|尚待|有待|仍需核实|需核实|需要核实|"
    r"需现场核实|需排查|建议排查|建议核实|先排查|先核查|先确认|核查是否|排查是否|确认是否|"
    r"尚无已确认|暂无已确认|尚未确认|未确认|尚不确定|不能断定|无法确认|无法断定|有无|是否|可能|或许|或需|疑似)"
)
_GENERIC_CERTAINTY_STOP_BIGRAMS: frozenset[str] = frozenset(
    {
        "本期",
        "上期",
        "当期",
        "本月",
        "上月",
        "销售",
        "净销",
        "毛销",
        "毛利",
        "金额",
        "余额",
        "增长",
        "下降",
        "下滑",
        "上涨",
        "下跌",
        "增加",
        "减少",
        "多卖",
        "少卖",
        "环比",
        "同比",
        "门店",
        "店面",
        "终端",
        "客户",
        "这家",
        "那家",
        "该店",
        "当地",
        "周边",
        "商圈",
        "由于",
        "因为",
        "导致",
        "造成",
        "带来",
        "引起",
        "出现",
        "存在",
        "发生",
        "显示",
        "账本",
        "台账",
        "数据",
        "订单",
        "明细",
        "实际",
        "目前",
        "当前",
        "最近",
        "近期",
    }
)


def text_has_ungrounded_certainty_or_cause(text_in: str, grounded_fact_corpus: str) -> bool:
    """全通道共用的封闭世界因果与事实断言核验：
    1) 显式无证据/不能证明声明（「尚无任何证据表明…」「还不能证明…」）安全放行；
    2) 凡带「已确认/已证实/经核实/主因是…」等确定性断言，其断言实质内容须在已核事实语料中有据；
    3) 无不确定限定的裸停业/不再营业/外因事件断言若不在已核事实语料中，一律拒收。
    """
    clean_txt = unicodedata.normalize("NFKC", _strip_invisible_cf(str(text_in or ""))).strip()
    if not clean_txt:
        return False
    corpus = unicodedata.normalize("NFKC", _strip_invisible_cf(str(grounded_fact_corpus or "")))
    for sent in (s.strip() for s in re.split(r"[。；;！？!\n]+", clean_txt) if s.strip()):
        sent_probe = _DOC_CONFIRMED_STATUS_RE.sub(" ", sent)
        # 按逗号与无标点转折连词（「…但已确认…」）切分子句，且将悬空“经确认，…”前缀合并到后一子句
        raw_subclauses = [
            c.strip() for c in _ADVERSATIVE_SUBCLAUSE_SPLIT_RE.split(sent_probe) if c.strip()
        ]
        merged_clauses: list[str] = []
        idx_sc = 0
        while idx_sc < len(raw_subclauses):
            cur_sc = raw_subclauses[idx_sc]
            if (
                len(cur_sc) <= 6
                and _CERTAINTY_CAUSE_MARKER_RE.search(cur_sc)
                and (idx_sc + 1) < len(raw_subclauses)
            ):
                merged_clauses.append(f"{cur_sc}{raw_subclauses[idx_sc + 1]}")
                idx_sc += 2
            else:
                merged_clauses.append(cur_sc)
                idx_sc += 1

        sent_is_hypo_or_adv_prevent = (
            _CERTAINTY_CAUSE_MARKER_RE.search(sent_probe) is None
            and _NEGATIVE_EVIDENCE_DISCLAIMER_RE.search(sent_probe) is None
            and _SENT_HYPOTHETICAL_OR_ADVANCE_PREVENT_RE.search(sent_probe) is not None
            and not any(
                m.group(0) not in corpus
                for m in _HARD_COLLAPSE_OR_CLOSURE_FACT_RE.finditer(sent_probe)
            )
        )
        for cl in merged_clauses:
            m_disc = _NEGATIVE_EVIDENCE_DISCLAIMER_RE.search(cl)
            m_cert = _CERTAINTY_CAUSE_MARKER_RE.search(cl)
            if m_disc is not None and (m_cert is None or m_cert.start() <= m_disc.end()):
                after_disc = re.sub(
                    r"^.*?(?:表明|显示|证明|证实|支持|说明|断定|认定)",
                    "",
                    cl[m_disc.start() :],
                    count=1,
                ).strip()
                if (
                    after_disc
                    and "或" not in after_disc
                    and "还是" not in after_disc
                    and _SEVERE_COLLAPSE_OR_LOSS_RE.search(after_disc) is not None
                ):
                    disc_incs = [
                        m.group(0)
                        for m in _EXTERNAL_OR_FIELD_CAUSE_NOUN_RE.finditer(after_disc)
                        if m.group(0) not in corpus
                    ]
                    if len(disc_incs) >= 2:
                        return True
                continue
            has_cert = m_cert is not None
            has_uncertain = bool(_UNCERTAIN_QUALIFIER_RE.search(cl)) and not has_cert
            has_prevent_modal = _PREVENTIVE_OR_HYPOTHETICAL_MODAL_RE.search(cl) is not None
            has_hard_ext_or_causal = _CAUSAL_ASSERTION_VERB_RE.search(cl) is not None or any(
                m.group(0) not in corpus
                for m in _HARD_EXTERNAL_MUNICIPAL_OR_CLOSURE_RE.finditer(cl)
            )
            has_severe_collapse_fact = not has_prevent_modal and any(
                m.group(0) not in corpus for m in _SEVERE_COLLAPSE_OR_LOSS_RE.finditer(cl)
            )
            is_prescriptive_prevent = sent_is_hypo_or_adv_prevent or (
                not has_cert
                and not has_hard_ext_or_causal
                and not has_severe_collapse_fact
                and _PRESCRIPTIVE_OR_HYPOTHETICAL_CAUSE_RE.search(cl) is not None
            )
            if has_cert and m_cert is not None:
                # 封闭世界校验：确定性断言的具体谓词/事件必须在已核事实库中出现
                body = (cl[: m_cert.start()] + " " + cl[m_cert.end() :]).strip()
                cjk_runs = re.findall(r"[\u4e00-\u9fff]{2,}", body)
                content_bigrams: list[str] = []
                for run in cjk_runs:
                    for bi_pos in range(len(run) - 1):
                        bg = run[bi_pos : bi_pos + 2]
                        if bg not in _GENERIC_CERTAINTY_STOP_BIGRAMS:
                            content_bigrams.append(bg)
                if not content_bigrams:
                    return True
                grounded_hits = sum(1 for bg in content_bigrams if bg in corpus)
                if grounded_hits == 0 or (grounded_hits / len(content_bigrams)) < 0.6:
                    return True
            cause_nouns = _EXTERNAL_OR_FIELD_CAUSE_NOUN_RE.findall(cl)
            ungrounded_nouns = [n for n in cause_nouns if n not in corpus]
            if ungrounded_nouns and (
                has_cert or (not has_uncertain and not is_prescriptive_prevent)
            ):
                return True
            m_causal_v = _CAUSAL_ASSERTION_VERB_RE.search(cl)
            if m_causal_v is not None and not has_uncertain and not has_prevent_modal:
                cause_subj = cl[: m_causal_v.start()].strip()
                subj_runs = re.findall(r"[\u4e00-\u9fff]{2,}", cause_subj)
                subj_bigrams: list[str] = []
                for run in subj_runs:
                    for bi_pos in range(len(run) - 1):
                        bg = run[bi_pos : bi_pos + 2]
                        if bg not in _GENERIC_CERTAINTY_STOP_BIGRAMS:
                            subj_bigrams.append(bg)
                if subj_bigrams:
                    subj_hits = sum(1 for bg in subj_bigrams if bg in corpus)
                    if subj_hits == 0 or (subj_hits / len(subj_bigrams)) < 0.6:
                        return True
            inc_m = _DIRECT_CLOSURE_OR_INCIDENT_RE.search(cl)
            if inc_m is not None and not has_uncertain and inc_m.group(0) not in corpus:
                noun_hits = _EXTERNAL_OR_FIELD_CAUSE_NOUN_RE.findall(inc_m.group(0))
                if not noun_hits or any(nh not in corpus for nh in noun_hits):
                    return True
    return False


_YOY_CLAIM_RE = re.compile(
    r"(?:同比"
    r"|(?:较|比|与|跟|对比|对照|相比|相对)?(?:去年|上年|前一年|上一年|前年|大前年|往年)度?"
    r"(?:同(?:一)?(?:期|月份|月|季|季度|周|日)|本月|当月|这个月|\d{1,2}月|[一二三四五六七八九十]{1,2}月)?"
    r"|(?:较|比|与|跟|对比|对照|相比|相对)?\s*(?:(?:12|十二)\s*个月|(?:一|1|两|二|2)\s*年)(?:前|以前|之前)(?:同(?:一)?(?:期|月|季|度)|相比|对比)?"
    r"|(?:较|比|与|跟|对比|对照|相比|相对)\s*(?:202[0-5]|二[〇零○]二[〇零○一二三四五])\s*年度?)"
)
_MOM_CLAIM_RE = re.compile(
    r"(?:环比|较上期|比上期|较上一?账期|比上一?账期|较上(?:一)?个?月|比上(?:一)?个?月)"
)
_YOY_DISCLAIMER_RE = re.compile(
    r"(?:暂无|不含|缺少|未提供|无法计算|不能[^。；，,\n]{0,14}?计算|未核)"
    r"[^。；，,\n]{0,8}(?:同比|去年同)"
)
_FALSE_UNREVERSED_RETURN_RE = re.compile(
    r"(?:未扣|没扣|尚未扣除?|未冲减|未回冲|未冲回|不含|未剔除).{0,8}(?:退货|销退)"
    r"|(?:真实|实际)(?:毛利|利润)比账面(?:毛利)?更(?:低|薄)"
    r"|按退货前.{0,8}核算"
)
_UNQUOTED_STORE_MENTION_RE = re.compile(
    r"([\u4e00-\u9fffA-Za-z0-9·]{2,16}"
    r"(?:生鲜超市|生鲜店|零食店|折扣店|烟酒店|杂货店|食杂店|副食店|水果店|母婴店|"
    r"专卖店|专营店|集合店|旗舰店|连锁店|校园店|社区店|体验店|形象店|直营店|加盟店|"
    r"烘焙店|饮品店|奶茶店|餐饮店|快闪店|快闪柜|专柜|总店|分店|分号|"
    r"购物中心|供销社|门市部|经营部|批发部|服务部|"
    r"商贸行|贸易行|批发行|食杂铺|杂货铺|售货亭|报刊亭|便利亭|小栈|客栈|茶社|茶楼|酒馆|餐厅|餐馆|食堂|"
    r"超市|便利店|商行|士多|驿站|小铺|商超|门市|副食|小卖部|百货|食杂|商场|卖场|大药房))"
)
_STORE_MENTION_LEAD_STRIP_RE = re.compile(
    r"^(?:先纠正一下|在|从|对|看|查|门店|客户|终端|其中|比如|例如)+"
)

_ROW_KEY_BINDING_SPECS: dict[str, tuple[str, str, str, str]] = {
    "current_cents": ("net_sales", "current", "yuan", ""),
    "net_sales_cents": ("net_sales", "current", "yuan", ""),
    "period_net_sales_cents": ("net_sales", "current", "yuan", ""),
    "latest_week_net_sales_cents": ("net_sales", "subperiod", "yuan", ""),
    "latest_week_daily_avg_cents": ("daily_avg_sales", "subperiod", "yuan", ""),
    "baseline_cents": ("net_sales", "baseline", "yuan", "baseline_net_sales"),
    "prev_net_sales_cents": ("net_sales", "baseline", "yuan", "baseline_net_sales"),
    "delta_cents": ("net_sales", "delta", "yuan", "baseline_net_sales"),
    "change_pct": ("net_sales", "change_pct", "pct", "baseline_net_sales"),
    "mom_pct": ("net_sales", "change_pct", "pct", "baseline_net_sales"),
    "net_sales_mom_pct": ("net_sales", "change_pct", "pct", "baseline_net_sales"),
    "yoy_pct": ("net_sales", "change_pct", "pct", "yoy_net_sales"),
    "gross_sales_cents": ("gross_sales", "current", "yuan", ""),
    "returns_cents": ("returns", "current", "yuan", ""),
    "return_rate_pct": ("return_rate", "current", "pct", "gross_sales"),
    "gross_profit_one_cents": ("gross_profit", "current", "yuan", ""),
    "gross_margin_one_pct": ("gross_margin", "current", "pct", "covered_sales"),
    "covered_sales_cents": ("covered_sales", "current", "yuan", ""),
    "valid_order_count": ("order_count", "current", "count", ""),
    "order_count": ("order_count", "current", "count", ""),
    "active_store_count": ("store_count", "current", "count", ""),
    "store_count": ("store_count", "current", "count", ""),
    "ordered_store_count": ("store_count", "current", "count", ""),
    "total_store_count": ("store_count", "current", "count", ""),
    "distribution_rate_pct": ("distribution_rate", "current", "pct", "stores"),
    "distribution_rate": ("distribution_rate", "current", "pct", "stores"),
    "verified_fact_count": ("verified_fact_count", "current", "count", ""),
    "unverified_cause_count": ("unverified_cause_count", "current", "count", ""),
    "active_count": ("active_alert_count", "snapshot", "count", ""),
    "active_alert_count": ("active_alert_count", "snapshot", "count", ""),
    "critical_count": ("critical_alert_count", "snapshot", "count", ""),
    "critical_alert_count": ("critical_alert_count", "snapshot", "count", ""),
    "follow_up_count": ("alert_followup_count", "snapshot", "count", ""),
    "handled_count": ("alert_followup_count", "snapshot", "count", ""),
    "fulfill_rate_pct": ("fulfillment_rate", "current", "pct", ""),
    "within_48h_rate_pct": ("fulfillment_rate", "current", "pct", ""),
    "same_day_rate_pct": ("fulfillment_rate", "current", "pct", ""),
    "ordered_base_qty": ("fulfillment_qty", "current", "count", ""),
    "shipped_base_qty": ("fulfillment_qty", "current", "count", ""),
    "signed_base_qty": ("fulfillment_qty", "current", "count", ""),
    "shortage_base_qty": ("fulfillment_qty", "current", "count", ""),
    "avg_lead_days": ("lead_days", "current", "days", ""),
    "sla_hours": ("sla_hours", "current", "hours", ""),
    "week_count": ("week_count", "current", "weeks", ""),
    "recent_week_span_weeks": ("week_count", "current", "weeks", ""),
}


def _build_local_fact_bindings(
    rows: list[dict[str, Any]],
    *,
    entity: str = "全盘",
    period_label: str = "",
    return_reversal_status: str = "",
) -> tuple[AdvisorFactBinding, ...]:
    """由账本结构化事实行生成仅本机使用的事实引用集合（永不进入外发载荷）。"""
    out: list[AdvisorFactBinding] = []
    idx = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        p_lbl = period_label or (
            _period_label(str(row["period_start"]), str(row["period_end"]))
            if row.get("period_start") and row.get("period_end")
            else "current"
        )
        for raw_k, raw_v in row.items():
            if isinstance(raw_v, bool) or raw_v is None:
                continue
            dec = _to_decimal(raw_v)
            if dec is None:
                continue
            kl = str(raw_k).strip().lower()
            spec = _ROW_KEY_BINDING_SPECS.get(kl)
            if spec is not None:
                metric, p_role, unit, comp_base = spec
            elif kl.endswith("cents") or kl == "cents":
                m_name = "net_sales" if "sales" in kl else "other"
                metric, p_role, unit, comp_base = m_name, "other", "yuan", ""
            elif "pct" in kl or "rate" in kl or "ratio" in kl:
                m_name = (
                    "distribution_rate"
                    if "distribution" in kl
                    else ("fulfillment_rate" if "fulfill" in kl else "other")
                )
                metric, p_role, unit, comp_base = m_name, "other", "pct", ""
            elif kl.endswith("_days") or kl == "days":
                metric, p_role, unit, comp_base = "other", "other", "days", ""
            elif kl.endswith("_weeks") or kl == "weeks":
                metric, p_role, unit, comp_base = "other", "other", "weeks", ""
            elif kl.endswith("_hours") or kl == "hours":
                metric, p_role, unit, comp_base = "other", "other", "hours", ""
            elif kl.endswith("_store_count"):
                metric, p_role, unit, comp_base = "store_count", "other", "count", ""
            elif kl.endswith("_order_count"):
                metric, p_role, unit, comp_base = "order_count", "other", "count", ""
            else:
                metric, p_role, unit, comp_base = "other", "other", "count", ""

            norm_val = dec / Decimal(100) if (kl.endswith("cents") or kl == "cents") else dec
            if kl == "distribution_rate" and abs(norm_val) <= Decimal(1):
                norm_val = norm_val * Decimal(100)

            direction = ""
            if p_role in {"delta", "change_pct"}:
                direction = "up" if norm_val > 0 else ("down" if norm_val < 0 else "flat")

            idx += 1
            out.append(
                AdvisorFactBinding(
                    fact_id=f"LF{idx}",
                    metric=metric,
                    entity=entity or "全盘",
                    period_role=p_role,
                    period_label=p_lbl,
                    unit=unit,
                    value=norm_val,
                    comparison_base=comp_base,
                    direction=direction,
                    return_reversal_status=return_reversal_status,
                )
            )
    return tuple(out)


def _mask_dates_and_ordinals_keep_len(text_in: str) -> str:
    chars = list(text_in)
    for pat in (_DATE_RE, _YM_STRIP_RE, _CN_YEAR_RE, _CN_MD_RE, _ORD_STRIP_RE):
        for m in pat.finditer("".join(chars)):
            for pos in range(m.start(), m.end()):
                chars[pos] = " "
    return "".join(chars)


def _classify_token_unit(curr_sym: str, raw_unit: str) -> tuple[str | None, str]:
    u = raw_unit.strip()
    u_up = u.upper()
    if curr_sym in {
        "$",
        "€",
        "£",
        "₹",
        "₩",
        "₽",
        "฿",
        "₫",
        "₱",
        "₪",
        "₴",
        "₦",
        "₲",
        "₵",
        "₡",
        "₸",
        "₺",
        "₼",
        "₾",
        "₿",
    } or u_up in {
        "美元",
        "美金",
        "港元",
        "港币",
        "欧元",
        "日元",
        "日圆",
        "英镑",
        "韩元",
        "韩币",
        "泰铢",
        "卢比",
        "卢布",
        "越南盾",
        "令吉",
        "比索",
        "法郎",
        "USD",
        "HKD",
        "EUR",
        "JPY",
        "GBP",
        "KRW",
        "INR",
        "THB",
        "SGD",
        "AUD",
        "CAD",
        "TWD",
        "MYR",
        "VND",
        "RUB",
        "CHF",
    }:
        return "foreign_currency", u or curr_sym
    if u == "%":
        return "pct", u
    if u in ("百分点", "个百分点", "个点", "基点", "个基点") or u_up in ("BP", "BPS"):
        return "pp", u
    if u in ("‰", "千分点", "个千分点", "千分之"):
        return "permille", u
    if u in ("‱", "万分点", "个万分点", "万分之"):
        return "permyriad", u
    if curr_sym in ("¥", "￥") or u in ("元", "块", "万元", "亿元", "万", "亿"):
        return "yuan", u
    if u in ("个自然周", "周"):
        return "weeks", u
    if u in ("天", "日"):
        return "days", u
    if u == "小时":
        return "hours", u
    if u in ("单", "笔", "家", "店", "条", "项", "批", "件", "箱", "瓶", "人"):
        return "count", u
    return None, ""


_PERIOD_ROLE_CUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "change_pct",
        re.compile(r"(?:环比|同比|增幅|降幅|涨幅|跌幅|增长|下降|上涨|下跌|下滑|提升|回落)"),
    ),
    (
        "delta",
        re.compile(
            r"(?:多卖|少卖|增加|减少|净增|净减|差额|增减|涨了|跌了|降了|多了|少了|变动|变化)(?:了)?"
        ),
    ),
    (
        "baseline",
        re.compile(
            r"(?:上期|基期|上月|上个月|上一个月|上一账期|上个账期|前一账期|上账期|上一统计期|上统计期|上一期|上周期|上一周期|同期|去年同期|去年同月|上年同月|前期|此前)"
        ),
    ),
    (
        "current",
        re.compile(
            r"(?:本期|当期|本月|这个月|这个账期|本账期|当前账期|这一账期|本统计期|当前统计期|这一期|本周期|当前周期|这段时间|当前区间|本轮|实际卖了|期间净销)"
        ),
    ),
)


def _strip_balanced_parens(s: str) -> str:
    cur = s
    for _ in range(6):
        nxt = re.sub(r"（[^（）]*）|\([^()]*\)", " ", cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def _infer_claimed_period_role(
    left_ctx: str, right_ctx: str, explicit_unit: str | None
) -> str | None:
    if explicit_unit in {"pct", "pp"} and re.search(
        r"(?:环比|同比|增幅|降幅|涨幅|跌幅|增长|下降|上涨|下跌|下滑|提升|回落)", left_ctx
    ):
        return "change_pct"
    # 取最近（最靠右）的统计期/差额标签（支持逗号分隔如“本期净销售，¥7,000.00，上期，¥9,800.00”）
    probe_left = (
        _strip_balanced_parens(left_ctx) if ("）" in left_ctx or ")" in left_ctx) else left_ctx
    )
    best_role: str | None = None
    best_end = -1
    for p_role, p_re in _PERIOD_ROLE_CUE_PATTERNS:
        if p_role == "change_pct" and explicit_unit not in {"pct", "pp"}:
            continue
        if p_role == "delta" and explicit_unit in {"pct", "pp"}:
            continue
        for m_p in p_re.finditer(probe_left):
            if m_p.end() >= best_end:
                best_end = m_p.end()
                best_role = p_role
    if best_role is not None:
        return best_role
    r_trim = right_ctx.strip(" ，,：:")
    if not probe_left.strip(" ，,：:"):
        if re.search(r"^(?:是|为)?(?:上期|基期|上月|上个月)", r_trim):
            return "baseline"
        if re.search(r"^(?:是|为)?(?:本期|当期|本月|这段时间)", r_trim):
            return "current"
    return None


_GENERIC_CLAIMED_METRIC_TAIL_RE = re.compile(
    r"([\u4e00-\u9fff]{2,8}(?:余额|账款|欠款|回款|收款|费用|返利|成本|库存|复购|停购|留存|"
    r"周转|单价|客单|毛利率|利润率|退货率|销退率|铺货率|履约率|流失率|开单率))"
)


def _infer_claimed_metric(left_ctx: str, right_ctx: str) -> str | None:
    clean_left = (
        _strip_balanced_parens(left_ctx) if ("）" in left_ctx or ")" in left_ctx) else left_ctx
    )
    probe = clean_left[-20:] if clean_left.strip(" ，,：:") else right_ctx[:16]
    metric_patterns: tuple[tuple[str, str], ...] = (
        ("gross_margin", r"(?:毛利率|利润率)"),
        ("gross_profit", r"(?:毛利(?:一|二|额)?|利润|净利|赚了)"),
        ("return_rate", r"(?:退货率|销退率)"),
        ("returns", r"(?:退货(?:额|金额)?|销退(?:额|金额)?|退了)"),
        ("gross_sales", r"(?:退前毛销|毛销(?:售)?(?:额)?)"),
        ("net_sales", r"(?:净销(?:售)?(?:额)?|销售额|营业额|卖了|多卖|少卖|营收)"),
        ("distribution_rate", r"铺货率"),
        ("fulfillment_rate", r"(?:履约率|发货率)"),
        ("receivables", r"(?:应收(?:账款|余额|款|额)?|欠款(?:额|余额)?)"),
        ("collection", r"(?:回款(?:额|金额|率)?|收款(?:额|金额|率)?)"),
        ("expenses", r"(?:费用(?:额|率)?|费销比)"),
        ("rebate", r"(?:返利(?:额|金额|率)?)"),
        ("inventory", r"(?:库存(?:额|估值|量)?|在手|可售量|周转(?:天数|率)?)"),
        ("repurchase", r"(?:复购(?:率|额)?|留存率|停购率|流失率)"),
        ("aov", r"(?:客单价|单店产出)"),
    )
    best_m: str | None = None
    best_pos = -1
    for m_id, pat_s in metric_patterns:
        for mm in re.finditer(pat_s, probe):
            if mm.end() >= best_pos:
                best_pos = mm.end()
                best_m = m_id
    if best_m is not None:
        return best_m
    if _GENERIC_CLAIMED_METRIC_TAIL_RE.search(probe):
        return "__unmapped_metric__"
    return None


def _verify_claim_bindings(clean_cand: str, base: str, polish_ctx: AdvisorPolishContext) -> bool:
    """将润色候选的每个经营断言逐项绑定核对到账本事实（期间、指标、主体、单位、因果、回冲口径）。"""
    bindings = polish_ctx.fact_bindings or _build_local_fact_bindings(
        polish_ctx.safe_tool_rows,
        entity=(polish_ctx.subject_entities[0] if polish_ctx.subject_entities else "全盘"),
        return_reversal_status=polish_ctx.return_reversal_status,
    )

    # A0. 账本全量采用人民币核算：封闭世界白名单拦截任何外币符号、非标币种单位或汇率折算（E09/E14）
    cand_nfkc = unicodedata.normalize("NFKC", clean_cand)
    if has_non_cny_currency_or_unit(cand_nfkc, base):
        return False

    # A. 未加引号的裸门店/商户主体核对：候选不得把数字安到基文/作用域之外的另一家门店
    allowed_entity_corpus = " ".join([base, *polish_ctx.subject_entities])
    for raw_st in _UNQUOTED_STORE_MENTION_RE.findall(clean_cand):
        cand_st = _STORE_MENTION_LEAD_STRIP_RE.sub("", raw_st).strip()
        cand_st = _GENERIC_STORE_PREFIX_RE.sub("", cand_st).strip()
        if not cand_st or cand_st in _GENERIC_STORE_TERMS:
            continue
        stem = _STORE_SUFFIX_RE.sub("", cand_st).strip()
        if len(stem) < 2 or _GENERIC_STORE_STEM_RE.fullmatch(stem):
            continue
        if any(ch in "哪什多怎如吗呢呀啊么吧的里有没为最" for ch in stem):
            continue
        if cand_st not in allowed_entity_corpus and stem not in allowed_entity_corpus:
            return False

    # B. 封闭世界因果与确定性断言核对（放行显式无证据免责句，拦截无依据的已确认/停业/外因断言）
    grounded_fact_corpus = " ".join([base, *polish_ctx.verified_fact_texts])
    if text_has_ungrounded_certainty_or_cause(clean_cand, grounded_fact_corpus):
        return False

    # B2. 同比/环比统计比较基准核对：账本无同比事实时严禁把环比改成同比
    has_yoy_fact = any(b.comparison_base == "yoy_net_sales" for b in bindings) or bool(
        _YOY_CLAIM_RE.search(base)
    )
    has_mom_fact = any(b.comparison_base == "baseline_net_sales" for b in bindings) or bool(
        _MOM_CLAIM_RE.search(base)
    )
    if (
        _YOY_CLAIM_RE.search(clean_cand)
        and not has_yoy_fact
        and not _YOY_DISCLAIMER_RE.search(clean_cand)
    ):
        return False

    # C. 毛利销退回冲口径一致性（已冲回时严禁声称未扣退货或真实毛利更低）
    returns_reversed = polish_ctx.return_reversal_status in {"complete", "no_returns"} or (
        any(k in base for k in ("销退成本已全额", "已扣销退", "已冲回", "全额冲回"))
        and "未回冲" not in base
        and "未扣" not in base
    )
    if returns_reversed and _FALSE_UNREVERSED_RETURN_RE.search(clean_cand):
        return False

    if not bindings:
        return True

    # D. 逐数值 token 核对单位、统计期角色（本期/上期/变动额/变动率）与指标归属
    norm_text = re.sub(
        r"(?<!\.\d)(?<!\.\d\d)(?<!\.\d\d\d)(?<!\.\d\d\d\d)(?<=\d)，(?=\d{3}(?!\d))",
        ",",
        unicodedata.normalize("NFKC", clean_cand.translate(_FW_NUM_TRANS)),
    )
    masked = _mask_dates_and_ordinals_keep_len(norm_text)
    tok_matches = list(_CLAIM_TOKEN_SCAN_RE.finditer(masked))
    available_roles = {b.period_role for b in bindings}

    def _paren_depth_at(span_start: int, pos: int) -> int:
        depth = 0
        for ch in masked[span_start:pos]:
            if ch in ("（", "("):
                depth += 1
            elif ch in ("）", ")") and depth > 0:
                depth -= 1
        return depth

    def _sentence_span_around(pos: int) -> tuple[int, int]:
        # 句内逗号或误作冒号的分号（如“本期净销售；¥7,000.00”）不得切断前序期间与指标标签！
        s = pos - 1
        while s >= 0:
            ch = masked[s]
            if ch in "。？！\n":
                break
            if ch in "；;":
                # 仅当该分号左侧到前一句界之间已包含数值时，才视作独立分句边界
                k = s - 1
                has_digit_before = False
                while k >= 0 and masked[k] not in "。？！\n；;":
                    if masked[k].isdigit():
                        has_digit_before = True
                        break
                    k -= 1
                if has_digit_before:
                    break
            s -= 1
        e = pos
        while e < len(masked) and masked[e] not in "。；？！\n;":
            e += 1
        return s + 1, e

    active_sent_start = -1
    active_sent_metric: str | None = None
    for idx, m in enumerate(tok_matches):
        raw_num = m.group("num").replace(",", "")
        sign = m.group("sign") or ""
        curr_sym = m.group("curr") or ""
        raw_u = m.group("unit") or ""
        try:
            val = Decimal(raw_num)
        except InvalidOperation:
            continue
        if sign == "-":
            val = -val
        tol = Decimal(0)
        if raw_u in ("亿", "亿元"):
            val *= Decimal(100_000_000)
            tol = Decimal(500_000)
        elif raw_u in ("万", "万元"):
            val *= Decimal(10_000)
            tol = Decimal(50)

        c_start, c_end = _sentence_span_around(m.start())
        if c_start != active_sent_start:
            active_sent_start = c_start
            active_sent_metric = None
        # 计算括号嵌套深度（支持双层括号如“本期净销售（（¥7,000.00）），上期（（¥9,800.00））”）
        in_parens = _paren_depth_at(c_start, m.start()) > 0
        prev_end = c_start
        for p_idx in range(idx - 1, -1, -1):
            pm = tok_matches[p_idx]
            if pm.end() < c_start:
                break
            pm_in_parens = _paren_depth_at(c_start, pm.start()) > 0
            if not in_parens or pm_in_parens == in_parens:
                # 若前一个数值位于已闭合括号内而当前数值在括号外：
                # 若括号后紧跟新的期间词（如“（（¥7,000.00）），上期”），以闭合括号结尾为起点；
                # 若括号是前序标签的附注（如“本期净销售（含税）¥7,000.00”），整段已做平衡剥离
                if pm_in_parens and not in_parens:
                    close_pos = pm.end()
                    while close_pos < m.start() and masked[close_pos] in ("）", ")", " "):
                        close_pos += 1
                    after_close = masked[close_pos : m.start()]
                    if any(p_re.search(after_close) for _, p_re in _PERIOD_ROLE_CUE_PATTERNS):
                        prev_end = close_pos
                        break
                    continue
                prev_end = pm.end()
                break
        next_start = (
            tok_matches[idx + 1].start()
            if idx + 1 < len(tok_matches) and tok_matches[idx + 1].start() <= c_end
            else c_end
        )
        left_ctx = masked[prev_end : m.start()]
        right_ctx = masked[m.end() : next_start]
        has_local_down = any(w in left_ctx or w in right_ctx[:6] for w in _DOWN_WORDS)
        has_local_up = any(w in left_ctx or w in right_ctx[:6] for w in _UP_WORDS)

        cands: list[AdvisorFactBinding] = []
        for b in bindings:
            if b.value is None:
                continue
            b_tol = max(
                tol,
                _POLISH_MONEY_TOL
                if b.unit == "yuan"
                else (_POLISH_PCT_TOL if b.unit in {"pct", "pp"} else Decimal(0)),
            )
            if abs(b.value - val) <= b_tol or (
                b.value < 0
                and val > 0
                and b.period_role in {"delta", "change_pct"}
                and has_local_down
                and not has_local_up
                and abs(abs(b.value) - val) <= b_tol
            ):
                cands.append(b)

        if not cands:
            # 若 bindings 中无该值，仅在原稿字面已有该常数时交由前序规则处理
            base_vals = _extract_canonical_numbers(base)
            if any(abs(bv - val) <= tol for bv in base_vals):
                continue
            return False

        explicit_unit, count_noun = _classify_token_unit(curr_sym, raw_u)
        if explicit_unit == "foreign_currency":
            return False
        if explicit_unit is not None:
            cands = [b for b in cands if b.unit == explicit_unit]
            if explicit_unit == "count" and count_noun in ("单", "笔"):
                cands = [b for b in cands if b.metric in {"order_count", "other"}]
            elif explicit_unit == "count" and count_noun in ("家", "店"):
                cands = [b for b in cands if b.metric in {"store_count", "other"}]
            if not cands:
                return False

        claimed_role = _infer_claimed_period_role(left_ctx, right_ctx, explicit_unit)
        if claimed_role is not None:
            role_targets = {"current", "subperiod"} if claimed_role == "current" else {claimed_role}
            if available_roles & role_targets:
                cands = [b for b in cands if b.period_role in role_targets]
                if not cands:
                    return False
            if claimed_role == "change_pct":
                if _YOY_CLAIM_RE.search(left_ctx) and has_mom_fact and not has_yoy_fact:
                    return False
                if _YOY_CLAIM_RE.search(left_ctx) and any(b.comparison_base for b in bindings):
                    cands = [b for b in cands if b.comparison_base == "yoy_net_sales"]
                    if not cands:
                        return False
                elif (
                    _MOM_CLAIM_RE.search(left_ctx)
                    and any(b.comparison_base == "yoy_net_sales" for b in cands)
                    and not has_mom_fact
                ):
                    return False

        local_metric = _infer_claimed_metric(left_ctx, right_ctx)
        if local_metric is not None:
            active_sent_metric = local_metric
        claimed_metric = local_metric or (
            active_sent_metric if claimed_role in {"baseline", "delta", "change_pct"} else None
        )
        if claimed_metric == "__unmapped_metric__":
            return False
        if claimed_metric is not None and all(b.metric != "other" for b in cands):
            allowed_metrics = (
                {"net_sales", "gross_sales", "daily_avg_sales", "covered_sales"}
                if claimed_metric == "net_sales"
                else {claimed_metric}
            )
            cands = [b for b in cands if b.metric in allowed_metrics]
            if not cands:
                return False

    return True


def _verify_advisor_polish(candidate: str, polish_ctx: AdvisorPolishContext) -> bool:
    """润色强守门：Verifier 2.0 + 断言事实强绑定 + 数字全覆盖 + 待核计数一致 + 零虚构实体/因果。"""
    if not candidate or len(candidate) > 600 or "```" in candidate:
        return False
    clean_cand = _strip_invisible_cf(candidate)
    if _HTML_TAG_RE.search(clean_cand):
        return False

    base = (
        polish_ctx.pseudonymizer.restore_text(polish_ctx.polish_base_reply)
        if polish_ctx.pseudonymizer is not None
        else polish_ctx.polish_base_reply
    )
    cand_has_down = any(w in clean_cand for w in _DOWN_WORDS)
    local_ver_rows: list[dict[str, Any]] = [dict(r) for r in polish_ctx.safe_tool_rows]
    extra_local_ver: dict[str, Any] = {}
    for d_idx, dt_iso in enumerate(_DATE_RE.findall(base)):
        extra_local_ver[f"base_date_{d_idx}"] = dt_iso
    if cand_has_down:
        for r_idx, row in enumerate(polish_ctx.safe_tool_rows):
            if not isinstance(row, dict):
                continue
            raw_dc = _to_decimal(row.get("delta_cents"))
            if raw_dc is not None and raw_dc < 0:
                extra_local_ver[f"abs_neg_delta_cents_{r_idx}"] = int(abs(raw_dc))
    if extra_local_ver:
        local_ver_rows.append(extra_local_ver)

    # 1. Verifier 2.0 裸数字溯源校验
    ver = verify_text(clean_cand, local_ver_rows, strict_bare_numbers=True)
    if not ver.ok:
        return False

    # 2. 「待核」三态数量严格一致，防止把 NULL 静默改写成 0 或吞掉待核提示
    if clean_cand.count("待核") != base.count("待核"):
        return False

    # 3. 禁止凭空冒出敏感财务/成本词或无关文艺/营销话术生成（基文没有就不许出现）
    for m in _OUTBOUND_FORBIDDEN_WORDS_RE.finditer(clean_cand):
        if m.group(0) not in base:
            return False
    if _OFFTOPIC_LITERARY_HALLUCINATION_RE.search(
        clean_cand
    ) and not _OFFTOPIC_LITERARY_HALLUCINATION_RE.search(base):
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
        if not any(_num_matches(an, cn, max(c_tol, a_tol)) for an, a_tol in allowed_nums_tol):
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

    # 9. 每个经营断言与账本事实强绑定（防期间对调、指标/主体/单位偷换与无据因果）
    return _verify_claim_bindings(clean_cand, base, polish_ctx)


def _extract_asked_rep_name(
    session: Session,
    tenant_id: str,
    message: str,
) -> str | None:
    """严格按库内可见业务员名单或显式职务前缀抽取点名，杜绝黑名单漏网误判时间/代词。"""
    rep_cands = list(
        session.execute(
            text("SELECT DISTINCT rep_user_id FROM std_assignments WHERE tenant_id = :t"),
            {"t": tenant_id},
        )
        .scalars()
        .all()
    )
    cur_role = str(session.scalar(text("SELECT current_setting('app.role', true)")) or "").strip()
    if cur_role in {"boss", "admin"}:
        user_disp_rows = session.execute(
            text(
                "SELECT display_name, sales_rep_id, username FROM sys_users"
                " WHERE tenant_id = :t AND is_active = TRUE"
                "   AND (role = 'sales' OR sales_rep_id IS NOT NULL)"
            ),
            {"t": tenant_id},
        ).all()
        for dname, srep, uname in user_disp_rows:
            for item in (dname, srep, uname):
                if item and str(item).strip():
                    rep_cands.append(str(item).strip())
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


_REP_STORE_SUFFIX_GUARD_RE = (
    r"(?:超市|便利店|商行|批发部|百货|杂货店|小卖部|烟酒店|大药房|门店|食品|饮料|饮品)"
)


def _format_rep_label(row: dict[str, Any]) -> str:
    rid = str(row.get("rep_user_id") or "").strip()
    disp = str(row.get("rep_display_name") or row.get("rep_name") or "").strip()
    if rid.startswith("order_taker:"):
        return disp or rid.split(":", 1)[1] or "未填开单人"
    if disp and disp != rid and not rid.startswith(f"{disp}（") and not rid.startswith(f"{disp}("):
        return f"{disp}（{rid}）"
    return rid or disp or "未分配"


def _match_visible_reps_in_message(
    message: str, rep_rows: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], str | None]:
    """按最长跨度优先匹配可见业务员（王伟强绝不误命中王伟，同名不同人保留全部同跨度候选）。"""
    spans: list[tuple[int, int, str, dict[str, Any]]] = []
    for row in rep_rows:
        rid = str(row.get("rep_user_id") or "").strip()
        disp = str(row.get("rep_display_name") or row.get("rep_name") or "").strip()
        short_rid = re.split(r"[（(]", rid, maxsplit=1)[0].strip()
        cands: list[str] = []
        for raw_tok in (rid, disp, short_rid):
            tok = raw_tok.strip()
            if (
                len(tok) >= 2
                and tok not in {"全部", "未分配", "默认"}
                and not tok.startswith("order_taker:")
                and tok not in cands
            ):
                cands.append(tok)
        for tok in cands:
            for m in re.finditer(re.escape(tok), message):
                end_pos = m.end()
                if re.match(_REP_STORE_SUFFIX_GUARD_RE, message[end_pos:]):
                    continue
                # ASCII 标识符要求词边界，防止子串误配
                if tok.isascii():
                    before_ok = m.start() == 0 or not (
                        message[m.start() - 1].isalnum() or message[m.start() - 1] == "_"
                    )
                    after_ok = end_pos == len(message) or not (
                        message[end_pos].isalnum() or message[end_pos] == "_"
                    )
                    if not (before_ok and after_ok):
                        continue
                spans.append((m.start(), end_pos, tok, row))

    if not spans:
        return [], None

    spans.sort(key=lambda it: (-(it[1] - it[0]), it[0], str(it[3].get("rep_user_id") or "")))
    kept_intervals: list[tuple[int, int]] = []
    matched: list[dict[str, Any]] = []
    seen_rids: set[str] = set()
    primary_tok: str | None = None
    for s_idx, e_idx, tok, row in spans:
        cur_len = e_idx - s_idx
        dominated = any(
            not (e_idx <= ks or s_idx >= ke) and (ke - ks) > cur_len for ks, ke in kept_intervals
        )
        if dominated:
            continue
        if (s_idx, e_idx) not in kept_intervals:
            kept_intervals.append((s_idx, e_idx))
        rid_key = str(row.get("rep_user_id") or id(row))
        if rid_key not in seen_rids:
            seen_rids.add(rid_key)
            matched.append(row)
            if primary_tok is None:
                primary_tok = tok
    return matched, primary_tok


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
    advisor_channel: str = "auto",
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
    if (
        role == "sales"
        and explicit_intent is None
        and intent == "overview"
        and any(k in message for k in ("我的业绩", "我本月业绩", "本人业绩", "个人业绩"))
    ):
        intent = "efficiency"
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
    local_subject_entities: list[str] = []
    local_verified_fact_texts: list[str] = []
    local_rev_status = ""
    intent_label_override: str | None = None
    diag_snapshot_candidate: tuple[Any, date] | None = None
    store_ck: str | None = None if intent in {"alerts", "expenses"} else filters.store_key
    matched_sku = filters.sku
    obs_margin_pct: Decimal | None = None
    obs_return_rate_pct: Decimal | None = None
    obs_inversion_cnt: int | None = None
    obs_ar_alert_cnt: int | None = None
    obs_distribution_pct: Decimal | None = None
    intent_allows_polish = intent not in _LOCAL_ONLY_INTENTS and intent != "help"
    engine_mode: Literal["deterministic", "llm_verified", "permission_denied", "offline_demo"] = (
        "deterministic"
    )
    disclosure = (
        f"数据区间 {period_span} · 账本截数 {filters.as_of_date} · "
        "数字直接从本机账本实时核算，缺数据标“待核”绝不补 0"
    )

    _WAREHOUSE_UNSUPPORTED_INTENTS = frozenset(
        {
            "overview",
            "margin_waterfall",
            "attribution",
            "top_products_customers",
            "target_progress",
            "efficiency",
            "weekly",
            "business_health_diagnosis",
            "expenses",
            "alerts",
            "working_capital",
            "safety_floor",
        }
    )
    warehouse_blocked = bool(filters.warehouse and intent in _WAREHOUSE_UNSUPPORTED_INTENTS)
    promo_compare_mode = bool(
        filters.compare_targets is None
        and intent in {"overview", "top_products_customers"}
        and _is_promo_comparison_query(message)
    )
    pending_data_audit_mode = bool(
        not warehouse_blocked
        and filters.compare_targets is None
        and (explicit_intent is None or explicit_intent in {"overview", "safety_floor"})
        and _PENDING_DATA_AUDIT_RE.search(message)
    )
    # 共用概览先判断本期是否到数。缺批次时不能把空集合计作零订单、零铺货或缺进价。
    ov: dict[str, Any] = {}
    no_sales_data = False
    if (
        (
            intent in {"overview", "business_health_diagnosis", "target_progress"}
            or promo_compare_mode
            or pending_data_audit_mode
        )
        and not warehouse_blocked
        and filters.compare_targets is None
    ):
        ov = query_overview(session, viewer, filters).model_dump(mode="json")
        _assert_clean_for_role(ov, role)
        no_sales_data = (ov["data"].get("kpi") or {}).get("return_coverage_status") == "no_data"
    if warehouse_blocked:
        intent_allows_polish = False
        wh_domain_lbl = "销售、毛利、费用与资金" if can_fin else "销售与门店经营"
        polish_base_reply = (
            f"当前{wh_domain_lbl}口径暂不支持按仓库（{filters.warehouse}）拆分核算"
            "（销售订单不按仓库记账）；请清除仓库筛选后查全盘，"
            "或改查该仓库的库存、临期与仓配履约情况。"
        )
        disclosure = (
            f"仓库筛选（{filters.warehouse}）仅适用于库存、临期与仓配履约口径，"
            "未输出全公司汇总指标。"
        )
    elif filters.compare_targets is not None:
        intent = "overview"
        intent_allows_polish = False
        cmp_kind, (key_a, key_b) = filters.compare_targets
        kind_zh = "商品" if cmp_kind == "sku" else ("品类" if cmp_kind == "category" else "门店")
        intent_label_override = f"双{kind_zh}同口径对比"

        def _resolve_cmp_name(k: str) -> str:
            if cmp_kind == "sku":
                nm = session.scalar(
                    text("SELECT name FROM std_products WHERE tenant_id = :t AND sku = :s LIMIT 1"),
                    {"t": viewer.tenant_id, "s": k},
                )
                return str(nm or k).strip()
            if cmp_kind == "store":
                nm = session.scalar(
                    text(
                        "SELECT name FROM v_canonical_customers"
                        " WHERE tenant_id = :t AND canonical_key = :ck LIMIT 1"
                    ),
                    {"t": viewer.tenant_id, "ck": k},
                )
                return str(nm or k).strip()
            return k

        def _build_cmp_filters(k: str) -> CockpitFilters:
            if cmp_kind == "sku":
                return replace(filters, sku=k, category=None, compare_targets=None)
            if cmp_kind == "category":
                return replace(filters, category=k, sku=None, compare_targets=None)
            return replace(filters, store_key=k, compare_targets=None)

        name_a = _resolve_cmp_name(key_a)
        name_b = _resolve_cmp_name(key_b)
        ov_a = query_overview(session, viewer, _build_cmp_filters(key_a)).model_dump(mode="json")
        ov_b = query_overview(session, viewer, _build_cmp_filters(key_b)).model_dump(mode="json")
        _assert_clean_for_role(ov_a, role)
        _assert_clean_for_role(ov_b, role)
        ka = ov_a["data"].get("kpi") or {}
        kb = ov_b["data"].get("kpi") or {}
        net_a = _to_decimal(ka.get("net_sales_cents"))
        net_b = _to_decimal(kb.get("net_sales_cents"))
        gp1_a = _to_decimal(ka.get("gross_profit_one_cents")) if can_fin else None
        gp1_b = _to_decimal(kb.get("gross_profit_one_cents")) if can_fin else None
        gm1_a = _to_decimal(ka.get("gross_margin_one_pct")) if can_fin else None
        gm1_b = _to_decimal(kb.get("gross_margin_one_pct")) if can_fin else None

        if net_a is not None and net_b is not None:
            diff_net = net_a - net_b
            if diff_net > 0:
                lead_txt = f"【{name_a}】净销领先 {_fmt_yuan(diff_net)}"
            elif diff_net < 0:
                lead_txt = f"【{name_b}】净销领先 {_fmt_yuan(abs(diff_net))}"
            else:
                lead_txt = "两者净销持平"
            diff_val_str = f"{'+' if diff_net > 0 else ''}{_fmt_wan(diff_net)}"
            diff_sub = f"{name_a} − {name_b}（{_fmt_yuan(diff_net)}）"
        else:
            lead_txt = "净销差额待核（其中一方或双方缺完整退货/销售覆盖）"
            diff_val_str = "待核"
            diff_sub = "同口径差额待核"

        metrics = [
            AdvisorMetric(
                label=f"{name_a} 净销",
                value=_fmt_wan(net_a),
                sub=(
                    f"{_fmt_int(ka.get('valid_order_count'))} 单 · "
                    f"退货率 {_fmt_pct(ka.get('return_rate_pct'))}"
                ),
                tone="neutral",
            ),
            AdvisorMetric(
                label=f"{name_b} 净销",
                value=_fmt_wan(net_b),
                sub=(
                    f"{_fmt_int(kb.get('valid_order_count'))} 单 · "
                    f"退货率 {_fmt_pct(kb.get('return_rate_pct'))}"
                ),
                tone="neutral",
            ),
            AdvisorMetric(
                label="净销差额",
                value=diff_val_str,
                sub=diff_sub,
                tone="good"
                if (net_a is not None and net_b is not None and net_a != net_b)
                else "neutral",
            ),
        ]
        fin_summary = ""
        if can_fin:
            gm_sub = (
                f"{name_a} {_fmt_pct(gm1_a)} vs {name_b} {_fmt_pct(gm1_b)}"
                if (gm1_a is not None or gm1_b is not None)
                else "双方交易成本均待核"
            )
            metrics.append(
                AdvisorMetric(
                    label="已核毛利一对比",
                    value=(
                        f"{_fmt_wan(gp1_a)} / {_fmt_wan(gp1_b)}"
                        if (gp1_a is not None or gp1_b is not None)
                        else "待核"
                    ),
                    sub=gm_sub,
                    tone="neutral",
                )
            )
            if gp1_a is not None and gp1_b is not None:
                gp_diff = gp1_a - gp1_b
                fin_summary = (
                    f" 已核毛利一：【{name_a}】{_fmt_yuan(gp1_a)}（{_fmt_pct(gm1_a)}）"
                    f" vs 【{name_b}】{_fmt_yuan(gp1_b)}（{_fmt_pct(gm1_b)}），"
                    f"差额 {_fmt_yuan(gp_diff)}。"
                )
            else:
                fin_summary = (
                    f" 毛利口径：【{name_a}】{_fmt_yuan(gp1_a)}（{_fmt_pct(gm1_a)}），"
                    f"【{name_b}】{_fmt_yuan(gp1_b)}（{_fmt_pct(gm1_b)}），缺成本项保持待核。"
                )

        polish_base_reply = (
            f"同口径对比（{period_span}）：【{name_a}】净销 {_fmt_yuan(net_a)}"
            f"（{_fmt_int(ka.get('valid_order_count'))} 单 / "
            f"{_fmt_int(ka.get('active_store_count'))} 家店，"
            f"退货率 {_fmt_pct(ka.get('return_rate_pct'))}），"
            f"【{name_b}】净销 {_fmt_yuan(net_b)}"
            f"（{_fmt_int(kb.get('valid_order_count'))} 单 / "
            f"{_fmt_int(kb.get('active_store_count'))} 家店，"
            f"退货率 {_fmt_pct(kb.get('return_rate_pct'))}）；{lead_txt}。{fin_summary}"
        )
        for nm_x, kx in ((name_a, ka), (name_b, kb)):
            fin_b = (
                f"，已核毛利一 {_fmt_yuan(kx.get('gross_profit_one_cents'))}"
                f"（毛利率 {_fmt_pct(kx.get('gross_margin_one_pct'))}）"
                if can_fin
                else ""
            )
            bullets.append(
                f"【{nm_x}】毛销 {_fmt_yuan(kx.get('gross_sales_cents'))} · "
                f"销退 {_fmt_yuan(kx.get('returns_cents'))}"
                f"（{_fmt_pct(kx.get('return_rate_pct'))}）· "
                f"净销 {_fmt_yuan(kx.get('net_sales_cents'))} · "
                f"{_fmt_int(kx.get('valid_order_count'))} 单 / "
                f"{_fmt_int(kx.get('active_store_count'))} 家店{fin_b}。"
            )
        actions = [
            AdvisorAction(
                label="看商品动销排行" if cmp_kind != "store" else "看客户与门店",
                kind="tab",
                target="products" if cmp_kind != "store" else "operations",
            ),
            *([AdvisorAction(label="看毛利明细", kind="tab", target="finance")] if can_fin else []),
        ]
        disclosure = (
            f"同口径双{kind_zh}对比（{period_span} · 截数 {filters.as_of_date}）· "
            "双方均按同一区间与当前岗位权限实时核算，缺数据标“待核”绝不补 0"
        )
    elif promo_compare_mode:
        intent = "overview"
        intent_label_override = "渠道推广方案对比"
        ok_p = ov["data"].get("kpi") or {}
        dist_p = ov["data"].get("distribution_summary") or {}
        raw_dr = dist_p.get("distribution_rate")
        dist_pct_p = (
            (Decimal(str(raw_dr)) * Decimal(100)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
            if raw_dr is not None
            else None
        )
        if dist_pct_p is not None and not filters.store_key:
            obs_distribution_pct = _to_decimal(dist_pct_p)
        ord_t = dist_p.get("ordered_terminal_count")
        tot_t = dist_p.get("terminal_base_count")
        dist_base_txt = (
            f"当前近 30 天终端铺货率 {_fmt_pct(dist_pct_p)}"
            f"（开单终端 {_fmt_int(ord_t)}/{_fmt_int(tot_t)} 家，"
            f"本期活跃下单客户 {_fmt_int(ok_p.get('active_store_count'))} 家，"
            f"动销 {_fmt_int(ok_p.get('active_sku_count'))} 品）。"
            if (dist_pct_p is not None and ord_t is not None and tot_t is not None)
            else (
                f"本期活跃下单客户 {_fmt_int(ok_p.get('active_store_count'))} 家，"
                f"动销 {_fmt_int(ok_p.get('active_sku_count'))} 品（终端铺货基数待核）。"
            )
        )
        metrics = [
            AdvisorMetric(
                label="近30天终端铺货率",
                value=_fmt_pct(dist_pct_p),
                sub=(
                    f"终端 {_fmt_int(ord_t)}/{_fmt_int(tot_t)} 家"
                    if (ord_t is not None and tot_t is not None)
                    else f"活跃 {_fmt_int(ok_p.get('active_store_count'))} 家店"
                ),
                signal=(
                    AdvisorSignal(code="sku_distribution_rate", denominator="stores")
                    if dist_pct_p is not None
                    and (
                        ok_p.get("net_sales_cents") is not None
                        or int(ok_p.get("valid_order_count") or 0) > 0
                    )
                    else None
                ),
                tone="neutral",
            ),
            AdvisorMetric(
                label="本期动销品项",
                value=f"{_fmt_int(ok_p.get('active_sku_count'))} 品",
                sub=f"有效订单 {_fmt_int(ok_p.get('valid_order_count'))} 单",
                tone="neutral",
            ),
            AdvisorMetric(
                label="推广 ROI 实证",
                value="待核",
                sub="账本缺试吃/海报单店投入与 A/B 转化记录",
                tone="warn",
            ),
        ]
        gain_word = "销量、复购与毛利增量" if can_fin else "销量与复购增量"
        cost_word = "人工与样品成本" if can_fin else "人工与样品投入"
        polish_base_reply = (
            f"先核对账本铺货基线：{dist_base_txt}"
            "需要明确：当前 ERP 账本未记录「试吃」与「海报宣传」的单店投入及历史 A/B 转化数据，"
            "因此无法直接算出哪一种绝对更划算（实证 ROI 待核）。"
            "从渠道推广规律看：新品首推破冰在客流集中的高潜社区店用「短时试吃+陈列」更易拉首单；"
            "已铺货网点广覆盖提醒用「海报+陈列」边际投入更低，建议先做 2 周对照再定放量比例。"
        )
        bullets = [
            (
                f"【试吃/体验推广】优势是现场转化强、能直接验证新品接受度；"
                f"约束是单店{cost_word}偏高、依赖高峰执行，适合挑头部高客流社区便利店集中打样。"
            ),
            (
                "【海报/陈列宣传】优势是单店投入低、可快速铺开到已开单网点做曝光与复购提醒；"
                "短板是新品缺少体验触点，单靠海报破冰转化通常偏弱。"
            ),
            (
                "【结合铺货的落地建议】按现有铺货与拿货频次分两档，挑 2 组相近社区店做 2 周对照"
                "（A 组海报+陈列，B 组海报+周末高峰试吃），"
                f"复盘首单率、2 周复购率与单店{gain_word}后再决定全面投放。"
            ),
        ]
        actions = [
            AdvisorAction(label="查看商品铺货明细", kind="tab", target="products"),
            AdvisorAction(label="查看门店与线路", kind="tab", target="operations"),
        ]
        safe_tool_rows = [
            {
                "active_store_count": ok_p.get("active_store_count"),
                "active_sku_count": ok_p.get("active_sku_count"),
                "valid_order_count": ok_p.get("valid_order_count"),
                "distribution_rate_pct": (float(dist_pct_p) if dist_pct_p is not None else None),
                "distribution_window_days": 30,
            }
        ]
        disclosure = (
            f"数据区间 {period_span} · 账本截数 {filters.as_of_date} · "
            "铺货基线来自本机账本；缺试吃/海报投入与历史对照实验数据，ROI 标注「待核」绝不编造"
        )
    elif pending_data_audit_mode:
        intent = "safety_floor"
        intent_allows_polish = False
        intent_label_override = "账套数据完整度与待核原因核查"
        ok_pda = ov["data"].get("kpi") or {}
        ord_span = (
            session.execute(
                text(
                    "SELECT COUNT(*) AS ord_cnt, "
                    "       COUNT(DISTINCT business_date) AS day_cnt, "
                    "       MIN(business_date) AS min_dt, "
                    "       MAX(business_date) AS max_dt "
                    "FROM std_sales_orders "
                    "WHERE tenant_id = :t AND order_status = 'confirmed' AND NOT is_reversal"
                ),
                {"t": viewer.tenant_id},
            )
            .mappings()
            .first()
        )
        ret_tot_cnt = int(
            session.scalar(
                text(
                    "SELECT COUNT(*) FROM std_returns "
                    "WHERE tenant_id = :t AND return_status = 'confirmed'"
                ),
                {"t": viewer.tenant_id},
            )
            or 0
        )
        cust_tot_cnt = int(
            session.scalar(
                text("SELECT COUNT(*) FROM v_canonical_customers WHERE tenant_id = :t"),
                {"t": viewer.tenant_id},
            )
            or 0
        )
        tot_ord_cnt = int(ord_span["ord_cnt"] or 0) if ord_span is not None else 0
        tot_day_cnt = int(ord_span["day_cnt"] or 0) if ord_span is not None else 0
        min_dt = ord_span["min_dt"] if ord_span is not None else None
        max_dt = ord_span["max_dt"] if ord_span is not None else None

        ret_cov_st = str(ok_pda.get("return_coverage_status") or "no_data")
        pending_reasons: list[str] = []

        if tot_ord_cnt == 0:
            sync_summary = "当前账套尚未导入已确认销售单。"
            pending_reasons.append("销售与退货台账尚未导入，核心指标均标「待核」。")
        else:
            sync_summary = (
                f"ERP 账套已完整拉取入库：全库覆盖 {min_dt} ~ {max_dt}"
                f"（共 {_fmt_int(tot_day_cnt)} 个营业日、{_fmt_int(tot_ord_cnt)} 张销售单、"
                f"{_fmt_int(ret_tot_cnt)} 张退货/折让单、{_fmt_int(cust_tot_cnt)} 家客户档案），"
                "并非数据没拉完。"
            )

        if ret_cov_st == "complete":
            bullets.append(
                f"【销售与退货覆盖：已全核】当前区间（{period_span}）净销售 "
                f"{_fmt_yuan(ok_pda.get('net_sales_cents'))}、销退 "
                f"{_fmt_yuan(ok_pda.get('returns_cents'))}"
                f"（销退率 {_fmt_pct(ok_pda.get('return_rate_pct'))}）均已完整核实。"
            )
        elif ret_cov_st in {"partial", "missing"}:
            pending_reasons.append(
                "所选区间部分日期缺少退货同步覆盖凭证，净销售按严口径标「待核」不补 0"
            )
            bullets.append(
                f"【销售与退货覆盖：{ret_cov_st}】本期已确认毛销 "
                f"{_fmt_yuan(ok_pda.get('gross_sales_cents'))}，但部分营业日未登记退货覆盖凭证，"
                "系统遵循不把缺数据当 0 退货的红线，将净销售标为「待核」。"
            )

        if can_fin:
            cost_cov_st = str(ok_pda.get("cost_coverage_status") or "missing")
            cov_rows = int(ok_pda.get("covered_cost_rows") or 0)
            tot_c_rows = int(ok_pda.get("total_cost_rows") or 0)
            miss_c_rows = int(ok_pda.get("missing_cost_rows") or 0)
            gp1_pda = ok_pda.get("gross_profit_one_cents")
            gm1_pda = ok_pda.get("gross_margin_one_pct")
            if gp1_pda is not None and cost_cov_st == "complete":
                bullets.append(
                    f"【交易成本与毛利一：已全核】已核毛利一 {_fmt_yuan(gp1_pda)}"
                    f"（毛利率 {_fmt_pct(gm1_pda)}，"
                    f"覆盖 {_fmt_int(cov_rows)}/{_fmt_int(tot_c_rows)} 行）。"
                )
            elif gp1_pda is not None and cost_cov_st == "partial":
                pending_reasons.append(
                    f"另有 {_fmt_int(miss_c_rows)} 条正价销售明细在源 ERP 中未记进价成本"
                    "（已单列剔除，不造假 0 成本）"
                )
                bullets.append(
                    f"【交易成本与毛利一：已核主体、零星待核】已核毛利一 {_fmt_yuan(gp1_pda)}"
                    f"（毛利率 {_fmt_pct(gm1_pda)}，"
                    f"已覆盖 {_fmt_int(cov_rows)}/{_fmt_int(tot_c_rows)} 行）；"
                    f"其余 {_fmt_int(miss_c_rows)} 行正价销售在源 ERP 流水中成本为空或为 0，"
                    "系统单列提示待核，未按 0 成本虚增毛利。"
                )
            elif tot_ord_cnt > 0:
                pending_reasons.append("交易成本或退货成本回冲未齐，毛利一保持「待核」")
                bullets.append(
                    "【交易成本与毛利一：待核】当前区间缺少可核实的原单成本或退货回冲依据，"
                    "毛利一标「待核」。"
                )

        inv_tot_rows = 0
        inv_no_exp_rows = 0
        inv_no_val_rows = 0
        if is_staff:
            if can_scm_cost:
                inv_stat = (
                    session.execute(
                        text(
                            "WITH latest AS ("
                            "  SELECT MAX(snapshot_date) AS sd FROM std_inventory_snapshots "
                            "  WHERE tenant_id = :t AND snapshot_date <= CAST(:aod AS date)"
                            ") "
                            "SELECT COUNT(*) AS tot, "
                            "  COUNT(*) FILTER ("
                            "    WHERE expiry_date IS NULL AND on_hand > 0"
                            "  ) AS no_exp, "
                            "  COUNT(*) FILTER ("
                            "    WHERE book_value_cents IS NULL AND on_hand > 0"
                            "  ) AS no_val "
                            "FROM std_inventory_snapshots s "
                            "JOIN latest l ON s.snapshot_date = l.sd "
                            "WHERE s.tenant_id = :t"
                        ),
                        {"t": viewer.tenant_id, "aod": filters.as_of_date},
                    )
                    .mappings()
                    .first()
                )
                inv_tot_rows = int(inv_stat["tot"] or 0) if inv_stat is not None else 0
                inv_no_exp_rows = int(inv_stat["no_exp"] or 0) if inv_stat is not None else 0
                inv_no_val_rows = int(inv_stat["no_val"] or 0) if inv_stat is not None else 0
            else:
                inv_stat = (
                    session.execute(
                        text(
                            "WITH latest AS ("
                            "  SELECT MAX(snapshot_date) AS sd FROM std_inventory_snapshots "
                            "  WHERE tenant_id = :t AND snapshot_date <= CAST(:aod AS date)"
                            ") "
                            "SELECT COUNT(*) AS tot, "
                            "  COUNT(*) FILTER ("
                            "    WHERE expiry_date IS NULL AND on_hand > 0"
                            "  ) AS no_exp "
                            "FROM std_inventory_snapshots s "
                            "JOIN latest l ON s.snapshot_date = l.sd "
                            "WHERE s.tenant_id = :t"
                        ),
                        {"t": viewer.tenant_id, "aod": filters.as_of_date},
                    )
                    .mappings()
                    .first()
                )
                inv_tot_rows = int(inv_stat["tot"] or 0) if inv_stat is not None else 0
                inv_no_exp_rows = int(inv_stat["no_exp"] or 0) if inv_stat is not None else 0

            if inv_tot_rows > 0:
                if inv_no_exp_rows > 0:
                    pending_reasons.append(
                        f"源 ERP 库存表有 {_fmt_int(inv_no_exp_rows)} 个在库品项"
                        "未维护生产日期/到期日（临期与过期批次标「待核」）"
                    )
                if can_scm_cost and inv_no_val_rows > 0:
                    pending_reasons.append(f"有 {_fmt_int(inv_no_val_rows)} 个在库品项缺少成本货值")
                val_note = (
                    f"，正库存货值已核 "
                    f"{_fmt_int(inv_tot_rows - inv_no_val_rows)}/{_fmt_int(inv_tot_rows)} 行"
                    if can_scm_cost
                    else ""
                )
                exp_note = (
                    f"；但源 ERP 库存表有 {_fmt_int(inv_no_exp_rows)} 个在库品项"
                    "未录入保质期/到期日，"
                    "因此「临期/过期批次」诚实标「待核」而非谎报 0 临期。"
                    if inv_no_exp_rows > 0
                    else "；效期字段已完整覆盖。"
                )
                bullets.append(
                    f"【库存与效期快照】最新库存共导入 {_fmt_int(inv_tot_rows)} 行"
                    f"{val_note}{exp_note}"
                )

        if can_fin:
            ar_stat = (
                session.execute(
                    text(
                        "WITH latest AS ("
                        "  SELECT MAX(snapshot_date) AS sd FROM std_ar_snapshots "
                        "  WHERE tenant_id = :t AND snapshot_date <= CAST(:aod AS date)"
                        ") "
                        "SELECT COUNT(*) AS tot, "
                        "       COUNT(*) FILTER (WHERE aging_source = 'erp_native') AS has_aging "
                        "FROM std_ar_snapshots s JOIN latest l ON s.snapshot_date = l.sd "
                        "WHERE s.tenant_id = :t"
                    ),
                    {"t": viewer.tenant_id, "aod": filters.as_of_date},
                )
                .mappings()
                .first()
            )
            ap_stat = (
                session.execute(
                    text(
                        "WITH latest AS ("
                        "  SELECT MAX(snapshot_date) AS sd FROM std_ap_snapshots "
                        "  WHERE tenant_id = :t AND snapshot_date <= CAST(:aod AS date)"
                        ") "
                        "SELECT COUNT(*) AS tot, "
                        "       COUNT(*) FILTER (WHERE maturity_source = 'erp_native') AS has_mat "
                        "FROM std_ap_snapshots s JOIN latest l ON s.snapshot_date = l.sd "
                        "WHERE s.tenant_id = :t"
                    ),
                    {"t": viewer.tenant_id, "aod": filters.as_of_date},
                )
                .mappings()
                .first()
            )
            alloc_cnt = int(
                session.scalar(
                    text("SELECT COUNT(*) FROM std_payment_allocations WHERE tenant_id = :t"),
                    {"t": viewer.tenant_id},
                )
                or 0
            )
            ar_tot_r = int(ar_stat["tot"] or 0) if ar_stat is not None else 0
            ar_aging_r = int(ar_stat["has_aging"] or 0) if ar_stat is not None else 0
            ap_tot_r = int(ap_stat["tot"] or 0) if ap_stat is not None else 0
            ap_mat_r = int(ap_stat["has_mat"] or 0) if ap_stat is not None else 0
            ar_ap_gaps: list[str] = []
            if ar_tot_r > 0 and ar_aging_r == 0:
                ar_ap_gaps.append(
                    "客户应收账龄分档（源 ERP 仅返回客户总欠款余额、未导出分账龄段明细）"
                )
            if ap_tot_r > 0 and ap_mat_r == 0:
                ar_ap_gaps.append(
                    "供应商应付到期日分档（源 ERP 仅返回当前应付/预付余额、无合同到期日）"
                )
            if alloc_cnt == 0 and ar_tot_r > 0:
                ar_ap_gaps.append("收款逐单核销关系（源 ERP 收款流水未绑定具体销售单号）")
            if ar_ap_gaps:
                pending_reasons.extend(ar_ap_gaps)
                bullets.append(
                    f"【往来账龄与核销口径】应收快照 {_fmt_int(ar_tot_r)} 户（总余额 "
                    f"{_fmt_yuan(ok_pda.get('ar_balance_cents'))}）、"
                    f"应付快照 {_fmt_int(ap_tot_r)} 户均已入库；"
                    f"仍标「待核」的子项为：{'、'.join(ar_ap_gaps)}"
                    "——系统拒绝无依据按开单日硬猜账龄。"
                )

        metrics = [
            AdvisorMetric(
                label="已同步销售单",
                value=f"{_fmt_int(tot_ord_cnt)} 单",
                sub=f"覆盖 {_fmt_int(tot_day_cnt)} 个营业日" if tot_day_cnt else "尚未导入",
                tone="good" if tot_ord_cnt > 0 else "warn",
            ),
            AdvisorMetric(
                label="本期净销售",
                value=_fmt_wan(ok_pda.get("net_sales_cents")),
                sub=f"退货覆盖：{ret_cov_st}",
                tone="good" if ok_pda.get("net_sales_cents") is not None else "warn",
            ),
        ]
        if can_fin:
            metrics.append(
                AdvisorMetric(
                    label="本期已核毛利一",
                    value=_fmt_wan(ok_pda.get("gross_profit_one_cents")),
                    sub=(
                        f"毛利率 {_fmt_pct(ok_pda.get('gross_margin_one_pct'))}"
                        if ok_pda.get("gross_profit_one_cents") is not None
                        else "成本覆盖待核"
                    ),
                    tone="good" if ok_pda.get("gross_profit_one_cents") is not None else "warn",
                )
            )
        if is_staff and inv_tot_rows > 0:
            metrics.append(
                AdvisorMetric(
                    label="库存效期覆盖",
                    value=("部分待核" if inv_no_exp_rows > 0 else "已全核"),
                    sub=f"缺效期 {_fmt_int(inv_no_exp_rows)}/{_fmt_int(inv_tot_rows)} 行",
                    tone="warn" if inv_no_exp_rows > 0 else "good",
                )
            )

        if pending_reasons:
            polish_base_reply = (
                f"{sync_summary}目前界面上仍显示「待核」的局部字段共 {len(pending_reasons)} 类，"
                f"均因源 ERP 未维护对应明细字段、系统严格执行「缺数据标待核绝不补 0」导致："
                f"{'；'.join(pending_reasons[:4])}。"
            )
        else:
            polish_base_reply = (
                f"{sync_summary}当前区间（{period_span}）的销售、退货与核心核算指标均已完整核实，"
                "无异常待核阻塞。"
            )
        actions = [
            AdvisorAction(label="查看账本健康与同步覆盖", kind="tab", target="data-ontology"),
            AdvisorAction(label="查看经营总览", kind="tab", target="overview"),
        ]
        disclosure = (
            f"数据区间 {period_span} · 账本截数 {filters.as_of_date} · "
            "本机台账完整度实盘核查（0 积分消耗 · 缺源字段诚实标待核，绝不补 0 虚构）"
        )
    elif no_sales_data and intent != "target_progress":
        polish_base_reply = f"所选区间（{period_span}）的销售与退货数据尚未同步，请同步后再查。"
        disclosure = "当前没有可核算的销售与退货记录。"
    elif intent == "alerts" and scoped:
        intent_allows_polish = False
        alt_hint = "销售额、毛利或断单原因" if can_fin else "销售额或断单原因"
        polish_base_reply = (
            "当前经营预警雷达按公司全盘维度核算，暂不支持按单个门店、商品、品类、仓库或片区单独筛选；"
            f"请清除局部筛选后查全盘预警，或直接问该对象的{alt_hint}。"
        )
        disclosure = "当前经营预警暂不支持局部口径筛选，未输出全公司汇总指标。"
    elif intent == "expenses" and (filters.store_key or filters.dim_node) and can_fin:
        intent_allows_polish = False
        polish_base_reply = (
            "当前费用/应收台账暂不支持按单个门店或片区单独筛选，"
            "请清除门店/片区筛选后查全盘汇总，或直接问该门店的销售额、毛利或断单原因。"
        )
        disclosure = "当前费用/应收暂不支持单店或片区筛选，未输出全公司汇总指标。"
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
            miss_sale_rows = int(fk.get("missing_sale_cost_rows") or 0)
            cov_sales_c = fk.get("covered_sales_cents")
            rev_status = str(fk.get("return_reversal_status") or "no_returns")
            local_rev_status = rev_status
            unrev_ret_rows = int(fk.get("unreversed_return_rows") or 0)
            unrev_ret_c = fk.get("unreversed_return_cents")
            has_nonzero_returns = returns_c is not None and int(returns_c) != 0

            net_sub = (
                _fmt_yuan(net_sales_c)
                if net_sales_c is not None
                else (
                    f"未接退货单（已确认订单 {_fmt_yuan(gross_sales_c)}）"
                    if gross_sales_c is not None
                    else "未接退货单，暂标待核"
                )
            )
            if gp1 is None:
                gp1_sub = "待核（缺可核成本或存在超额退货）" if miss_rows > 0 else "待核"
            elif rev_status == "complete":
                gp1_sub = f"{_fmt_yuan(gp1)}（已扣销退成本回冲）"
            elif unrev_ret_rows > 0:
                gp1_sub = f"{_fmt_yuan(gp1)}（含 {unrev_ret_rows} 条销退缺原单/超退未回冲）"
            else:
                gp1_sub = _fmt_yuan(gp1)

            if gm1 is None or gp1 is None:
                gm1_sub = (
                    "存在超额退货或交易成本待核，请核对原单"
                    if miss_rows > 0
                    else "请核对销售与退货明细"
                )
            elif miss_rows > 0:
                gm1_sub = f"按已核成本销额 {_fmt_yuan(cov_sales_c)} 核算（剔除缺成本/未回冲行）"
            elif rev_status == "complete":
                gm1_sub = f"按已冲回净销 {_fmt_yuan(cov_sales_c)} 核算（成本与销退已全核）"
            else:
                gm1_sub = "全部交易成本已核实"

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
                    tone=("warn" if gp1 is None else ("bad" if gp1 < 0 else "good")),
                ),
                AdvisorMetric(
                    label="前台毛利率",
                    value=_fmt_pct(gm1),
                    sub=gm1_sub,
                    signal=(
                        AdvisorSignal(code="gross_margin_rate", denominator="covered_sales")
                        if obs_margin_pct is not None and not miss_rows
                        else None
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
            if has_nonzero_returns and obs_return_rate_pct is not None:
                ret_card_sub = (
                    f"销退 {_fmt_wan(returns_c)}（成本已回冲）"
                    if rev_status == "complete"
                    else (
                        f"销退 {_fmt_wan(returns_c)}（未回冲 {_fmt_wan(unrev_ret_c)}）"
                        if unrev_ret_rows > 0
                        else f"销退 {_fmt_wan(returns_c)}"
                    )
                )
                metrics.append(
                    AdvisorMetric(
                        label="销退率",
                        value=_fmt_pct(ret_rate_pct),
                        sub=ret_card_sub,
                        tone=(
                            "bad"
                            if obs_return_rate_pct >= Decimal("8")
                            else ("warn" if obs_return_rate_pct >= Decimal("3") else "neutral")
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

            if gp1 is not None and rev_status == "complete" and has_nonzero_returns:
                bullets.append(
                    f"口径核对：本期毛销 {_fmt_yuan(gross_sales_c)}、"
                    f"销退 {_fmt_yuan(returns_c)}（销退率 {_fmt_pct(ret_rate_pct)}）、"
                    f"净销 {_fmt_yuan(net_sales_c)}；已核毛利一 {_fmt_yuan(gp1)} 与前台毛利率 "
                    f"{_fmt_pct(gm1)} 已按关联原单同步冲减销退收入与退货成本"
                    f"（核算分母 {_fmt_yuan(cov_sales_c)}，未二次扣退货；"
                    "期间费用与返利另归毛利二核算）。"
                )
            elif gp1 is not None and unrev_ret_rows > 0:
                bullets.append(
                    f"口径提醒：有 {unrev_ret_rows} 条销退明细"
                    f"（涉及销退额 {_fmt_yuan(unrev_ret_c)}）因缺原单关联、原单缺成本或超额退货"
                    f"暂无法回冲成本，当前毛利一 {_fmt_yuan(gp1)}（毛利率 {_fmt_pct(gm1)}）"
                    f"仅按已核成本销额 {_fmt_yuan(cov_sales_c)} 核算，请补齐原单关联后复核。"
                )
            elif gp1 is None and unrev_ret_rows > 0:
                bullets.append(
                    f"口径提醒：本期存在 {unrev_ret_rows} 条超额退货或缺原单成本销退"
                    f"（涉及销退额 {_fmt_yuan(unrev_ret_c)}），"
                    "毛利一与毛利率保持待核，不按 0 计算。"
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
                gp1_diff = gp1 is not None and wf_cur_gp is not None and int(gp1) != int(wf_cur_gp)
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
                        st_code,
                        "上月或本月成本/订单数据还不够齐，先不算以免算偏",
                    )
                )
                wf_plain = (
                    f"对比上月（{base_m} → {cur_m}）毛利变化暂未自动拆解（原因：{plain_lock}）。"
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
            if re.search(r"(?:费用|费销比|花钱|投产|返利|补贴|毛利二)", message):
                exp_mw = query_expenses_roi(session, viewer, filters).model_dump(mode="json")
                ek_mw = exp_mw["data"].get("kpi") or {}
                mw_fee_c = ek_mw.get("total_fee_cents")
                mw_fee_pct = ek_mw.get("fee_rate_pct")
                mw_gp2 = fk.get("gross_profit_two_cents")
                mw_entries = list(exp_mw["data"].get("ledger_entries") or [])
                if not scoped and mw_fee_c is not None:
                    metrics.append(
                        AdvisorMetric(
                            label="期间费用 / 费销比",
                            value=_fmt_wan(mw_fee_c),
                            sub=f"费销比 {_fmt_pct(mw_fee_pct)}",
                            tone="warn"
                            if (_to_decimal(mw_fee_pct) or 0) >= Decimal("8")
                            else "neutral",
                        )
                    )
                    fee_impact_txt = (
                        f"费用方面，本期登记期间费用 {_fmt_yuan(mw_fee_c)}"
                        f"（费销比 {_fmt_pct(mw_fee_pct)}），"
                        + (
                            f"计入补偿与费用后毛利二为 {_fmt_yuan(mw_gp2)}。"
                            if mw_gp2 is not None
                            else "毛利二待核。"
                        )
                    )
                elif mw_entries:
                    adv_mw = sum(int(r.get("advanced_cents") or 0) for r in mw_entries)
                    comp_mw = sum(int(r.get("confirmed_comp_cents") or 0) for r in mw_entries)
                    fee_impact_txt = (
                        f"费用方面，当前区间（{period_span}）尚未满整自然月或带局部筛选，"
                        "费用与毛利二按自然月入账不作半月分摊"
                        f"（归属月台账已登记 {len(mw_entries)} 条，"
                        f"垫付/投入 {_fmt_yuan(adv_mw)}、已核补偿 {_fmt_yuan(comp_mw)}，"
                        "待月末齐数后核定完整费销比与毛利二）。"
                    )
                else:
                    fee_impact_txt = (
                        "费用方面，当前区间未查到已登记的期间费用台账，"
                        "费用对毛利二的拖累暂标「待核」。"
                    )
                ret_impact_txt = (
                    f"退货方面，本期销退 {_fmt_yuan(returns_c)}（销退率 {_fmt_pct(ret_rate_pct)}）"
                    + (
                        "，前台毛利一已同步扣减销退收入与退货成本。"
                        if rev_status == "complete"
                        else (
                            f"，其中 {unrev_ret_rows} 条销退暂未回冲成本，可能拉低或干扰已核毛利。"
                            if unrev_ret_rows > 0
                            else "。"
                        )
                    )
                )
                polish_base_reply += f" {ret_impact_txt}{fee_impact_txt}"
                bullets.append(f"【退货与费用影响核查】{ret_impact_txt}{fee_impact_txt}")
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
            if miss_sale_rows > 0:
                miss_sale_rev = int(fk.get("missing_cost_revenue_cents") or 0) + int(
                    unrev_ret_c or 0
                )
                bullets.append(
                    f"提醒：有 {miss_sale_rows} 条销售明细的交易成本待核（涉及销售额 "
                    f"{_fmt_yuan(miss_sale_rev)}），暂未计入毛利"
                    f"（当前按已核成本销额 {_fmt_yuan(cov_sales_c)} 核算），请核对原单。"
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
            disclosure = f"财务口径（{period_span}）· 毛利仅按交易成本已核实的明细计算"

    # ── 2.5 公司经营全盘体检（多维联动：销售环比/退货/毛利/费用/应收/库存/门店/预警）──
    elif intent == "business_health_diagnosis":
        attr = query_attribution(session, viewer, filters)
        radar = {} if scoped else query_alert_radar(session, viewer, filters)
        _assert_clean_for_role(attr, role)
        if radar:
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
                filters,
                period_start=f"{base_m}-01",
                period_end=filters.period_start,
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
                        code="revenue_mom",
                        denominator="baseline_net_sales",
                        delta=chg_dec,
                    )
                    if chg_dec is not None and net_sales_c is not None
                    else None
                ),
            ),
            AdvisorMetric(
                label="销退率",
                value=_fmt_pct(ret_rate),
                sub=f"销退 {_fmt_wan(returns_c)}" if returns_c is not None else "未接退货单待核",
                tone=ret_tone if ret_dec is not None else "warn",
                signal=(
                    AdvisorSignal(
                        code="return_rate",
                        denominator="gross_sales",
                        delta=ret_dec - base_return if base_return is not None else None,
                        high_risk=ret_dec >= 5,
                    )
                    if ret_dec is not None
                    else None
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
                if obs_margin_pct is not None
                and base_rate is not None
                and fk.get("cost_coverage_status") in {"complete", "partial"}
                and baseline.get("cost_coverage_status") in {"complete", "partial"}
                else None
            )
            wf_rate_pct_str = ""
            if wf_delta_c is not None and wf_base_c is not None and int(wf_base_c) != 0:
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
            bh_rev_status = str(fk.get("return_reversal_status") or "no_returns")
            bh_unrev_rows = int(fk.get("unreversed_return_rows") or 0)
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
            elif bh_gp1 is not None and bh_rev_status == "complete":
                gm1_sub_parts.append("已扣销退成本回冲")
            elif bh_gp1 is not None and bh_unrev_rows > 0:
                gm1_sub_parts.append(f"含 {bh_unrev_rows} 条销退缺原单/超退未回冲")
            metrics.append(
                AdvisorMetric(
                    label="前台毛利率",
                    value=_fmt_pct(bh_gm1),
                    sub=" · ".join(gm1_sub_parts) or "交易成本待核",
                    tone=gm1_tone,
                    signal=(
                        AdvisorSignal(
                            code="gross_margin_rate",
                            denominator="covered_sales",
                            delta=margin_delta,
                            high_risk=obs_margin_pct < 15,
                        )
                        if obs_margin_pct is not None
                        and fk.get("cost_coverage_status") in {"complete", "partial"}
                        else None
                    ),
                )
            )
            if obs_margin_pct is not None and obs_margin_pct < Decimal("15"):
                pain_points.append(f"前台毛利率偏薄（{_fmt_pct(obs_margin_pct)}）")
            if wf_delta_c is not None and int(wf_delta_c) < 0:
                pain_points.append(f"月度毛利环比缩水 {_fmt_wan(abs(int(wf_delta_c)))}")
            if obs_inversion_cnt > 0:
                pain_points.append(f"存在 {obs_inversion_cnt} 项价格倒挂/卖亏本预警")

            # 费用/毛利二与应收欠款（局部筛选时严禁混入全公司应收或未分摊费用）
            if not scoped:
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
                            f"应收欠款占本期净销 {_fmt_pct(ar_ratio_pct)}"
                            f"（{_fmt_wan(bh_ar_total)}）"
                        )
                elif bh_ar_total is None:
                    blindspots.append(f"截至 {filters.as_of_date} 缺少有效应收快照，欠款占比待核")
            else:
                blindspots.append(
                    "应收余额按结算主体全盘建账（涉集团统结、先付新单与局部无分摊凭据），"
                    "当前局部范围不混算全盘应收占比或单店精确逾期"
                )

            # 口径披露与三因子毛利瀑布/最弱分部证据
            if bh_gp1 is not None and bh_unrev_rows > 0:
                bullets.append(
                    f"【销退与毛利口径核对】本期销退 {_fmt_yuan(returns_c)}"
                    f"（销退率 {_fmt_pct(ret_dec)}），其中 {bh_unrev_rows} 条销退"
                    f"（{_fmt_yuan(fk.get('unreversed_return_cents'))}）缺原单或超额退货"
                    f"暂未回冲成本，前台毛利一（{_fmt_yuan(bh_gp1)}）仅按已核成本销额"
                    f"（{_fmt_yuan(fk.get('covered_sales_cents'))}）核算。"
                )
            elif (
                bh_gp1 is not None
                and bh_rev_status == "complete"
                and returns_c is not None
                and int(returns_c) > 0
            ):
                bullets.append(
                    f"【销退与毛利口径核对】本期销退 {_fmt_yuan(returns_c)}"
                    f"（销退率 {_fmt_pct(ret_dec)}），前台毛利一（{_fmt_yuan(bh_gp1)}，"
                    f"毛利率 {_fmt_pct(bh_gm1)}）已同步冲减销退收入与退货成本"
                    f"（核算分母 {_fmt_yuan(fk.get('covered_sales_cents'))}）。"
                )
            if wf_payload.get("computable"):
                bullets.append(
                    f"【月度毛利三因子拆解（{base_m} → {cur_m}）】"
                    f"销量变化 {_fmt_yuan(wf_payload.get('scale_effect_cents'))} · "
                    f"品项结构变化 {_fmt_yuan(wf_payload.get('mix_effect_cents'))} · "
                    f"单品毛利率变化 {_fmt_yuan(wf_payload.get('margin_rate_effect_cents'))}。"
                )
            if not filters.store_key:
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
            if not scoped:
                for ar in bh_ar_list[:2]:
                    ar_amt = _fmt_yuan(ar.get("balance_cents"))
                    bullets.append(
                        f"重点欠款客户【{ar.get('customer_name')}】：欠款 {ar_amt}"
                        f"（截至 {ar.get('snapshot_date') or '—'}）。"
                    )

        # 门店流失/活跃 + 临期滞销 + 高危预警（局部筛选时不输出全公司门店池占比或跨店预警）
        if not scoped:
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
                            code="store_churn_rate",
                            denominator="stores",
                            high_risk=churn_pct >= 20,
                        )
                        if churn_pct is not None and net_sales_c is not None
                        else None
                    ),
                )
            )
            if churn_pct is not None and churn_pct >= Decimal("20"):
                pain_points.append(
                    f"沉默与流失风险店占比 {_fmt_pct(churn_pct)}（共 {bh_silent_tot} 家）"
                )

        if is_staff and not filters.store_key and not filters.dim_node:
            proc = query_procurement(session, viewer, filters).model_dump(mode="json")
            _assert_clean_for_role(proc, role)
            pk_inv = proc["data"].get("kpi") or {}
            snap_avail_bh = bool(pk_inv.get("snapshot_available"))
            vel_avail_bh = bool(pk_inv.get("sales_velocity_available"))
            scope_rows_bh = int(pk_inv.get("scope_snapshot_rows") or 0)
            has_inv_filter_bh = bool(filters.sku or filters.category or filters.warehouse)
            if not snap_avail_bh or (has_inv_filter_bh and scope_rows_bh == 0):
                blindspots.append(
                    f"截至 {filters.as_of_date} 缺少有效库存快照，临期、过期与缺货积压风险待核"
                )
            else:
                near_cnt = int(pk_inv.get("near_expiry") or 0)
                dead_lots = int(pk_inv.get("expired_dead_stock_lots") or 0)
                over_cnt = int(pk_inv.get("overstock_risk") or 0) if vel_avail_bh else 0
                low_cnt = int(pk_inv.get("stockout_risk") or 0) if vel_avail_bh else 0
                if not vel_avail_bh:
                    blindspots.append("缺少近30天销售覆盖，库存周转积压与缺货风险待核")
                if (near_cnt + dead_lots + over_cnt + low_cnt) > 0:
                    turn_sub = (
                        f"积压 {over_cnt} 项 · 缺货 {low_cnt} 项"
                        if vel_avail_bh
                        else "积压与缺货待核（缺近30天销售覆盖）"
                    )
                    metrics.append(
                        AdvisorMetric(
                            label="临期/积压/缺货风险",
                            value=f"{near_cnt + dead_lots} 临期死货",
                            sub=turn_sub,
                            tone="bad" if (near_cnt + dead_lots) > 0 else "warn",
                        )
                    )
                    if (near_cnt + dead_lots) > 0:
                        pain_points.append(f"库内临期 {near_cnt} 项、已过期死货 {dead_lots} 批")

        if not scoped:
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
        else:
            blindspots.append("全盘风险预警与全公司门店流失池按公司全盘建账，未混入当前局部体检")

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
        if raw_dist_rate is not None and not filters.store_key:
            obs_distribution_pct = Decimal(str(raw_dist_rate)) * Decimal(100)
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
            *(
                []
                if filters.store_key
                else [AdvisorAction(label="去处理高危预警", kind="tab", target="alerts")]
            ),
            *(
                [
                    AdvisorAction(
                        label="看财务毛利明细" if scoped else "看毛利与欠款明细",
                        kind="tab",
                        target="finance",
                    )
                ]
                if can_fin
                else []
            ),
            AdvisorAction(label="看生意为什么涨跌", kind="drawer_attribution", target=""),
        ]
        if scoped:
            fin_scope_tail = (
                "与毛利（全盘应收与未分摊费用未混入局部比率）"
                if can_fin
                else "（财务口径按岗位隔离）"
            )
            disclosure = (
                f"局部经营体检（{period_span} · 截数 {filters.as_of_date}）· "
                f"已按当前筛选范围核查局部销售{fin_scope_tail}"
            )
        else:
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
                amt_txt = f"（涉及 {_fmt_yuan(item.get('impact_cents'))}）" if show_item_amt else ""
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
                        code="revenue_mom",
                        denominator="baseline_net_sales",
                        delta=_to_decimal(chg_pct),
                    )
                    if chg_pct is not None
                    else None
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

        attr_store_name = str(attr.get("store_name") or "").strip()
        if attr_store_name:
            local_subject_entities.append(attr_store_name)
        for f_row in facts:
            ft_s = str(f_row.get("fact_text") or "").strip()
            if ft_s:
                local_verified_fact_texts.append(ft_s)
        if attr_store_name and filters.sku:
            attr_subject = f"门店「{attr_store_name}」（商品 {filters.sku}）"
        elif attr_store_name and filters.category:
            attr_subject = f"门店「{attr_store_name}」（品类 {filters.category}）"
        elif attr_store_name:
            attr_subject = f"门店「{attr_store_name}」"
        elif filters.sku:
            attr_subject = f"商品 {filters.sku}"
        elif filters.category:
            attr_subject = f"品类 {filters.category}"
        else:
            attr_subject = ""

        is_bidirectional_q = bool(
            re.search(r"(涨跌|增减|波动|变化|变动|升跌|涨还是跌|跌还是涨)", message)
        )
        msg_for_dir = re.sub(
            r"(没涨|未涨|没有涨|没有增长|不涨|没上升|没跌|未跌|没有跌|没有下跌|没下滑|未下滑)",
            " ",
            message,
        )
        presupposes_drop = not is_bidirectional_q and bool(
            re.search(
                r"(跌|降|下滑|滑坡|滑下|减少|少卖|卖得.{0,8}少|比(?:之前|以前|从前|上(?:一)?个?[月期周]|往常).{0,4}(?:少|低|差)"
                r"|(?:不如|不及|赶不上|比不上|差于|逊于)(?:之前|以前|从前|原先|原来|过去|上(?:一)?个?[月期周]|往常|前期)"
                r"|掉了|掉下来|往下掉|往下走|回落|走弱"
                r"|缩水|变少|变差|腰斩|走低|负增长|萎缩)",
                msg_for_dir,
            )
            or re.search(r"(没涨|未涨|没有涨|没有增长|不涨|没上升)", message)
        )
        presupposes_growth = not is_bidirectional_q and bool(
            re.search(
                r"(涨|增长|上升|增加|多卖|卖得.{0,8}多|比(?:之前|以前|上[月期周]|往常).{0,4}(?:多|高|好)"
                r"|往上走|冲高|回升|回暖|飙升|暴涨|走高|翻倍|变多)",
                msg_for_dir,
            )
            or re.search(r"(没跌|未跌|没有跌|没有下跌|没下滑|未下滑)", message)
        )
        subj_label = attr_subject or "该范围"
        if presupposes_drop and delta_dec is not None and delta_dec >= 0:
            premise_lead = f"先纠正一下：{subj_label}实际并未下跌，"
        elif presupposes_growth and delta_dec is not None and delta_dec <= 0:
            premise_lead = f"先纠正一下：{subj_label}实际并未增长，"
        elif attr_subject:
            premise_lead = f"{attr_subject}"
        else:
            premise_lead = ""

        polish_base_reply = (
            f"{premise_lead}这段时间（{period_span}）实际卖了 {_fmt_yuan(cur_c)}，"
            f"比上期（{_fmt_yuan(base_c)}）{dir_desc}；"
            f"一线现场事实 {len(facts)} 条，还有 {len(causes)} 项待现场确认。"
        )
        raw_summary = str(attr.get("summary_text") or "").strip()
        if raw_summary and raw_summary != polish_base_reply:
            bullets.append(f"核查小结：{raw_summary}")
        seen_doc_refs: set[str] = set()
        for f_item in facts[:3]:
            bullets.append(f"一线已核【{f_item.get('customer_name')}】：{f_item.get('fact_text')}")
            for lnk in (f_item.get("order_links") or [])[:2]:
                ref = _extract_doc_ref(lnk.get("detail_url"))
                if ref and ref not in seen_doc_refs and len(doc_refs) < 4:
                    seen_doc_refs.add(ref)
                    doc_refs.append(
                        AdvisorDocRef(
                            label=str(lnk.get("doc_no") or ref.split(":", 1)[-1]),
                            doc_ref=ref,
                            doc_type=_doc_type_of(ref),
                        )
                    )
        for lnk in list(attr.get("scope_order_links") or []):
            if len(doc_refs) >= 4:
                break
            ref = _extract_doc_ref(lnk.get("detail_url"))
            if ref and ref not in seen_doc_refs:
                seen_doc_refs.add(ref)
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
                "period_start": filters.period_start,
                "period_end": filters.period_end,
                "as_of_date": filters.as_of_date,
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
                    bullets.append(f"[{tag_zh}] {title}{due_part}{amt_part} — {detail}")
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
            int(sil_raw) + int(chu_raw) if (sil_raw is not None and chu_raw is not None) else None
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
                    if pk.get("overall_distribution_pct") is not None and pk.get("active_sku_count")
                    else None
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
            w_last_dt = str(w.get("last_order_date") or "").strip()
            last_part = f"最后购货 {w_last_dt}，" if w_last_dt else "最后购货日待核，"
            st_zh = "流失风险" if w.get("status") == "churn_risk" else "沉默预警"
            bullets.append(
                f"{st_zh}重点店【{w.get('customer_name') or '未命名客户'}】（{w_node}）："
                f"{last_part}截至 {filters.as_of_date} "
                f"已 {_fmt_int(w.get('days_since_last'))} 天未下单，"
                f"历史已确认采购 {w_hist}。"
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
        if warns:
            tot_w = int(ops["data"].get("warning_stores_total_count") or len(warns))
            bullets.append(
                f"【停购口径说明（截至 {filters.as_of_date}）】按历史已确认非赠品采购额降序展示前 "
                f"{min(len(warns), 3)} 家（共 {tot_w} 家，无固定大客户门槛；"
                "31~90 天为沉默预警，>90 天为流失风险）。"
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
            session,
            viewer.tenant_id,
            message,
            previous_store=previous_store,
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
    elif intent == "inventory_expiry" and (filters.store_key or filters.dim_node):
        intent_allows_polish = False
        if filters.store_key:
            raw_snm = session.scalar(
                text(
                    "SELECT MIN(v.name) FROM v_canonical_customers v"
                    " WHERE v.tenant_id = :t AND v.canonical_key = :skey"
                ),
                {"t": viewer.tenant_id, "skey": filters.store_key},
            )
            st_lbl = str(raw_snm or filters.store_key).strip()
            polish_base_reply = (
                f"门店「{st_lbl}」的在库与临期情况待核：当前库存台账按仓库维度核算，"
                "暂不支持按单个门店拆分库存；如需查看仓库或单品在库批次，请去掉门店条件后再查。"
            )
        else:
            polish_base_reply = (
                "当前库存台账按仓库维度核算，暂不支持按客户片区或渠道维度拆分库存；"
                "请按仓库、商品或品类条件查询。"
            )
        disclosure = "仓库库存台账不支持按单个门店或客户片区拆分。"
    elif intent == "inventory_expiry":
        eff_day = date.fromisoformat(filters.as_of_date)
        if not is_staff:
            has_snap_sales = bool(
                session.scalar(
                    text(
                        "SELECT 1 FROM std_inventory_snapshots"
                        " WHERE tenant_id = :t AND snapshot_date <= CAST(:as_of AS date)"
                        " LIMIT 1"
                    ),
                    {"t": viewer.tenant_id, "as_of": filters.as_of_date},
                )
            )
            if not has_snap_sales:
                metrics = [
                    AdvisorMetric(
                        label="可售库存状态",
                        value="待核",
                        sub="尚未导入库存快照",
                        tone="warn",
                    )
                ]
                polish_base_reply = (
                    f"截至 {eff_day.isoformat()}，当前尚未导入有效的仓库库存快照，"
                    "商品可售数量与缺货状态均待核（不按 0 项推算）。"
                )
                actions = [AdvisorAction(label="查看商品动销", kind="tab", target="products")]
            else:
                concept = stock_health_alerts(session, viewer.tenant_id, as_of_date=eff_day)
                filtered_s = [
                    it
                    for it in concept.items
                    if (not filters.warehouse or it.get("warehouse_name") == filters.warehouse)
                    and (not filters.sku or it.get("sku") == filters.sku)
                    and (not filters.category or it.get("base_category") == filters.category)
                    and it.get("stock_status") != "expired_dead_stock"
                ]
                if (filters.warehouse or filters.sku or filters.category) and not filtered_s:
                    has_any_scope_snap = bool(
                        session.scalar(
                            text(
                                """
                                SELECT 1
                                FROM std_inventory_snapshots s
                                JOIN std_warehouses w ON w.warehouse_id = s.warehouse_id
                                JOIN std_products p ON p.product_id = s.product_id
                                WHERE s.tenant_id = :t
                                  AND s.snapshot_date <= CAST(:as_of AS date)
                                  AND (CAST(:wh AS text) IS NULL OR w.name = CAST(:wh AS text))
                                  AND (CAST(:sku AS text) IS NULL OR p.sku = CAST(:sku AS text))
                                  AND (CAST(:cat AS text) IS NULL
                                       OR p.base_category = CAST(:cat AS text))
                                LIMIT 1
                                """
                            ),
                            {
                                "t": viewer.tenant_id,
                                "as_of": filters.as_of_date,
                                "wh": filters.warehouse,
                                "sku": filters.sku,
                                "cat": filters.category,
                            },
                        )
                    )
                    if not has_any_scope_snap:
                        metrics = [
                            AdvisorMetric(
                                label="可售库存状态",
                                value="待核",
                                sub="所选范围无库存快照",
                                tone="warn",
                            )
                        ]
                        polish_base_reply = (
                            f"截至 {eff_day.isoformat()}，所选商品或仓库尚未查到已同步的库存快照，"
                            "可售数量与缺货状态待核（不按 0 项推算）。"
                        )
                    else:
                        metrics = [
                            AdvisorMetric(
                                label="可售提醒项",
                                value="0 项",
                                sub="仅展示可售数量",
                                tone="good",
                            )
                        ]
                        polish_base_reply = (
                            f"截至 {eff_day.isoformat()}，所选范围内查到 0 条可售库存异常提醒"
                            "（当前岗位仅展示商品可售数量与缺货状态）。"
                        )
                else:
                    items_s = filtered_s[:5]
                    metrics = [
                        AdvisorMetric(
                            label="可售提醒项",
                            value=f"{len(filtered_s)} 项",
                            sub="仅展示可售数量",
                            tone="warn" if filtered_s else "good",
                        )
                    ]
                    polish_base_reply = (
                        f"截至 {eff_day.isoformat()}，查到 {len(filtered_s)} 条可售库存状态提醒"
                        "（当前岗位仅展示商品可售数量与缺货状态）。"
                    )
                    for st_it in items_s:
                        st_av = _fmt_num(st_it.get("available"))
                        st_lb = st_it.get("stock_status") or st_it.get("status") or "关注"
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
            snap_ok = bool(pk.get("snapshot_available"))
            po_ok = bool(pk.get("po_available"))
            vel_ok = bool(pk.get("sales_velocity_available"))
            scope_snap_rows = int(pk.get("scope_snapshot_rows") or 0)
            has_inv_filter = bool(filters.sku or filters.category or filters.warehouse)

            if not snap_ok:
                if po_ok:
                    po_cnt = int(pk.get("po_count") or 0)
                    sup_cnt = int(pk.get("supplier_count") or 0)
                    po_amt_txt = (
                        f"，采购总额 {_fmt_yuan(pk.get('total_po_amount_cents'))}"
                        if (can_scm_cost and pk.get("total_po_amount_cents") is not None)
                        else ""
                    )
                    metrics = [
                        AdvisorMetric(
                            label="临期 / 死货风险",
                            value="待核",
                            sub="缺少截至当前日期的库存快照",
                            tone="warn",
                        ),
                        AdvisorMetric(
                            label="积压 / 缺货风险",
                            value="待核",
                            sub="缺少库存快照，暂不测算周转",
                            tone="warn",
                        ),
                        AdvisorMetric(
                            label="本期已确认采购单",
                            value=f"{po_cnt} 单",
                            sub=f"供应商 {sup_cnt} 家",
                            tone="neutral",
                        ),
                    ]
                    polish_base_reply = (
                        f"截至 {eff_day.isoformat()}，当前尚未导入截至该日的仓品库存快照，"
                        "临期、过期死货、积压与缺货风险均待核"
                        "（不按 0 项推算，暂不生成清库或补货建议）；"
                        f"本期（{period_span}）已确认采购单 {po_cnt} 单"
                        f"（供应商 {sup_cnt} 家{po_amt_txt}）。"
                    )
                else:
                    metrics = [
                        AdvisorMetric(
                            label="临期 / 死货风险",
                            value="待核",
                            sub="尚未导入库存快照",
                            tone="warn",
                        ),
                        AdvisorMetric(
                            label="积压 / 缺货风险",
                            value="待核",
                            sub="尚未导入库存快照",
                            tone="warn",
                        ),
                        AdvisorMetric(
                            label="采购订单状态",
                            value="待核",
                            sub="尚未导入采购订单",
                            tone="neutral",
                        ),
                    ]
                    polish_base_reply = (
                        f"截至 {eff_day.isoformat()}，当前账套尚未导入有效的仓品库存快照"
                        "与采购订单，临期、过期死货、积压与缺货风险均待核"
                        "（不按 0 项推算，暂不生成清库或补货建议）。"
                    )
                actions = [
                    AdvisorAction(label="进入采购与库存页", kind="tab", target="procurement")
                ]
            elif has_inv_filter and scope_snap_rows == 0:
                metrics = [
                    AdvisorMetric(
                        label="所选范围库存快照",
                        value="待核",
                        sub="未查到该范围已同步的库存快照",
                        tone="warn",
                    )
                ]
                po_tail = (
                    f"；本期该范围已确认采购单 {int(pk.get('po_count') or 0)} 单"
                    if po_ok
                    else "；采购订单台账尚未导入"
                )
                polish_base_reply = (
                    f"截至 {eff_day.isoformat()}，所选商品或仓库范围内未查到已同步的库存快照记录，"
                    f"该范围在库数量、临期、过期与缺货积压风险均待核（不按 0 项推算）{po_tail}。"
                )
                actions = [
                    AdvisorAction(label="进入采购与库存页", kind="tab", target="procurement")
                ]
            else:
                exp_rep = evaluate_expiry_clearance(
                    session,
                    viewer.tenant_id,
                    as_of_date=eff_day,
                    rule=(runtime.expiry_tier_rule if runtime is not None else None),
                    discount_assumptions=(
                        runtime.clearance_discount_assumptions if runtime is not None else None
                    ),
                    sku=filters.sku,
                    category=filters.category,
                    warehouse=filters.warehouse,
                )
                true_near_lots = [
                    lot
                    for lot in exp_rep.sellable_near_expiry
                    if lot.tier != "expired" and lot.remaining_days >= 0
                ]
                near_lot_cnt = len(true_near_lots)
                near_lot_qty = sum((lot.on_hand for lot in true_near_lots), Decimal(0))
                near_sku_wh_cnt = len({(lot.warehouse_name, lot.sku) for lot in true_near_lots})
                near_cnt = (
                    near_sku_wh_cnt
                    if exp_rep.sellable_near_expiry is not None
                    else int(pk.get("near_expiry") or 0)
                )
                dead_items_all = list(dead.get("items") or [])
                quant_dead_items = [
                    d
                    for d in dead_items_all
                    if not d.get("qty_unknown")
                    and (d.get("expired_qty") is not None or d.get("qty") is not None)
                ]
                unquant_dead_items = [
                    d
                    for d in dead_items_all
                    if d.get("qty_unknown")
                    or (d.get("expired_qty") is None and d.get("qty") is None)
                ]
                dead_lots = len(quant_dead_items)
                unquant_dead_lots = len(unquant_dead_items)
                total_dead_lots = dead_lots + unquant_dead_lots
                over_cnt = int(pk.get("overstock_risk") or 0) if vel_ok else 0
                low_cnt = int(pk.get("stockout_risk") or 0) if vel_ok else 0

                unquant_near_entries: list[tuple[dict[str, Any], dict[str, Any]]] = []
                for s_it in proc["data"].get("stock_items") or []:
                    for u_nr in s_it.get("unquantified_near_lots_detail") or []:
                        unquant_near_entries.append((s_it, u_nr))
                unquant_near_cnt = len(unquant_near_entries)
                has_lot_conflict_any = any(
                    bool(s_it.get("lot_reconcile_conflict"))
                    for s_it in (proc["data"].get("stock_items") or [])
                ) or any(bool(d.get("reconcile_conflict")) for d in dead_items_all)
                if near_lot_cnt > 0 and unquant_near_cnt > 0:
                    near_sub = (
                        f"可售临期 {near_lot_cnt} 批（合计 {_fmt_num(near_lot_qty)}，"
                        f"另 {unquant_near_cnt} 批数量待核）"
                    )
                elif near_lot_cnt > 0:
                    near_sub = f"可售临期批次 {near_lot_cnt} 批（合计 {_fmt_num(near_lot_qty)}）"
                elif unquant_near_cnt > 0:
                    near_sub = (
                        f"可售临期已核数量 0 批"
                        f"（另有 {unquant_near_cnt} 批缺在手数量或总分冲突待核）"
                        if has_lot_conflict_any
                        else f"可售临期已核数量 0 批（另有 {unquant_near_cnt} 批缺在手数量待核）"
                    )
                else:
                    near_sub = "可售临期批次 0 批"
                dead_val_lbl = (
                    f"{dead_lots} 批（另 {unquant_dead_lots} 批数量待核）"
                    if (dead_lots > 0 and unquant_dead_lots > 0)
                    else (
                        f"{unquant_dead_lots} 批（数量待核）"
                        if unquant_dead_lots > 0
                        else f"{dead_lots} 批"
                    )
                )
                metrics = [
                    AdvisorMetric(
                        label="真临期预警",
                        value=f"{near_cnt} 项",
                        sub=near_sub,
                        tone="bad"
                        if (near_cnt > 0 or near_lot_cnt > 0)
                        else ("warn" if unquant_near_cnt > 0 else "good"),
                    ),
                    AdvisorMetric(
                        label="过期死货待核销",
                        value=dead_val_lbl,
                        sub=f"涉及 {_fmt_int(dead.get('sku_count'))} 品（已隔离）",
                        tone="bad" if total_dead_lots > 0 else "good",
                    ),
                    AdvisorMetric(
                        label="积压 / 缺货风险",
                        value=f"{over_cnt} / {low_cnt}" if vel_ok else "待核",
                        sub="积压项 / 断货风险项" if vel_ok else "缺少近30天销售覆盖",
                        tone=(
                            ("warn" if (over_cnt + low_cnt) > 0 else "good") if vel_ok else "warn"
                        ),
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
                latest_snap_dt = str(pk.get("latest_snapshot_date") or "").strip()
                snap_ref_part = f"（最近库存快照日 {latest_snap_dt}）" if latest_snap_dt else ""
                val_part = (
                    f"快照在库账面估值 {_fmt_yuan(pk.get('inventory_value_cents'))}，"
                    if can_scm_cost
                    else "当前岗位按件数统计库存健康，"
                )
                if near_lot_cnt > 0 and unquant_near_cnt > 0:
                    near_desc = (
                        f"快过期风险 {near_cnt} 项（已核可售临期批次 {near_lot_cnt} 批，"
                        f"合计数量 {_fmt_num(near_lot_qty)}；"
                        f"另有 {unquant_near_cnt} 批临期批次缺批级在手数量，数量待核）"
                    )
                elif near_lot_cnt > 0:
                    near_desc = (
                        f"快过期风险 {near_cnt} 项（可售临期批次 {near_lot_cnt} 批，"
                        f"合计数量 {_fmt_num(near_lot_qty)}）"
                    )
                elif unquant_near_cnt > 0:
                    near_desc = (
                        f"快过期已核数量风险 0 项（另有 {unquant_near_cnt} 批"
                        "临期批次因批总对账冲突或缺少批级在手数量，数量待核）"
                        if has_lot_conflict_any
                        else (
                            f"快过期已核数量风险 0 项（另有 {unquant_near_cnt} 批"
                            "临期批次缺批级在手数量，数量待核）"
                        )
                    )
                else:
                    near_desc = f"快过期风险 {near_cnt} 项（可售临期批次 0 批）"
                if dead_lots > 0 and unquant_dead_lots > 0:
                    dead_desc = (
                        f"已过期死货 {dead_lots} 批（另有 {unquant_dead_lots} 批"
                        "已过期批次缺批级在手数量或总分待核，数量待核；"
                        "已和正常可卖库存分开算）"
                    )
                elif unquant_dead_lots > 0:
                    dead_desc = (
                        f"已过期批次 {unquant_dead_lots} 批"
                        "（批级数量与整行在手冲突，数量待核，已冻结报损核销与清库建议，请先实盘对账）"
                        if has_lot_conflict_any
                        else (
                            f"已过期批次 {unquant_dead_lots} 批"
                            "（缺少批级在手数量，数量待核，暂不按整行库存估算核销数量）"
                        )
                    )
                else:
                    dead_desc = f"已过期死货 {dead_lots} 批（已和正常可卖库存分开算）"
                turn_desc = (
                    f"积压 {over_cnt} 项、缺货风险 {low_cnt} 项"
                    if vel_ok
                    else "积压与缺货风险待核（缺近30天销售覆盖）"
                )
                po_desc = (
                    f"；本期已确认采购单 {int(pk.get('po_count') or 0)} 单"
                    if po_ok
                    else "；采购订单台账尚未导入（在途与到货进度待核）"
                )
                polish_base_reply = (
                    f"截至 {eff_day.isoformat()}{snap_ref_part}，{val_part}查出{near_desc}、"
                    f"{dead_desc}、"
                    f"{turn_desc}{po_desc}。"
                )
                unbatched_gap_notes: list[str] = []
                for s_it_g in proc["data"].get("stock_items") or []:
                    if (
                        s_it_g.get("has_declared_lots")
                        and not s_it_g.get("lot_reconcile_conflict")
                        and not (s_it_g.get("unquantified_expired_lots_detail") or [])
                        and not (s_it_g.get("unquantified_near_lots_detail") or [])
                    ):
                        try:
                            r_oh_g = Decimal(str(s_it_g.get("on_hand") or "0"))
                            exp_q_g = Decimal(str(s_it_g.get("expired_lot_qty") or "0"))
                            sel_q_g = Decimal(str(s_it_g.get("sellable_lot_qty") or "0"))
                            if r_oh_g > 0 and (exp_q_g + sel_q_g) == 0:
                                unbatched_gap_notes.append(
                                    f"库存分批差异提示【{s_it_g.get('product_name')}】"
                                    f"（{s_it_g.get('warehouse_name')}）："
                                    f"已登记效期批次数量均为 0，与整行在手 {_fmt_num(r_oh_g)} "
                                    "存在未分批差额，其余库存效期待核。"
                                )
                        except Exception:
                            pass
                bullets.extend(unbatched_gap_notes[:2])
                for lot in true_near_lots[:4]:
                    cost_part = (
                        f"，账面成本 {_fmt_yuan(lot.book_cost_cents)}"
                        if (can_scm_cost and lot.book_cost_cents is not None)
                        else ""
                    )
                    qty_txt = _fmt_num(lot.on_hand)
                    batch_txt = f"批号 {lot.batch_no}" if lot.batch_no else "批号未提供"
                    bullets.append(
                        f"临期批次【{lot.product_name}】（{lot.warehouse_name}，{batch_txt}）："
                        f"到期日 {lot.expiry_date.isoformat()}，"
                        f"截至 {eff_day.isoformat()} 剩 {lot.remaining_days} 天，"
                        f"在库 {qty_txt}{cost_part}。"
                    )
                for s_it_u, u_near in unquant_near_entries[:2]:
                    un_exp = u_near.get("expiry_date") or "—"
                    un_rem = u_near.get("days_remaining")
                    un_bn = str(u_near.get("batch_no") or "").strip()
                    un_batch_txt = f"批号 {un_bn}" if un_bn else "批号未提供"
                    rem_note = f"（剩 {un_rem} 天）" if un_rem is not None else ""
                    if u_near.get("reconcile_conflict"):
                        dec_tot = u_near.get("declared_total_qty")
                        r_oh = u_near.get("row_on_hand")
                        conflict_desc = (
                            f"批级数量合计（{dec_tot or '—'}）与整行在手（{r_oh or '—'}）冲突"
                            if str(dec_tot or "") != str(r_oh or "")
                            else "库存快照整行在手、可用量与效期分批数量存在对账冲突"
                        )
                        bullets.append(
                            f"临期批次对账冲突待核【{s_it_u.get('product_name')}】"
                            f"（{s_it_u.get('warehouse_name')}，{un_batch_txt}）："
                            f"到期日 {un_exp}{rem_note}，"
                            f"{conflict_desc}，"
                            "已冻结临期清库处置建议，请先实盘对账。"
                        )
                    else:
                        bullets.append(
                            f"临期批次数量待核【{s_it_u.get('product_name')}】"
                            f"（{s_it_u.get('warehouse_name')}，{un_batch_txt}）："
                            f"到期日 {un_exp}{rem_note}，"
                            "缺少批级在手数量（不从可用量反推在手），请先盘点核实实批在手。"
                        )
                for ditem in quant_dead_items[:2]:
                    d_exp = ditem.get("expiry_date") or "—"
                    d_bn = str(ditem.get("batch_no") or "").strip()
                    d_batch_txt = f"批号 {d_bn}" if d_bn else "批号未提供"
                    raw_d_qty = (
                        ditem.get("expired_qty")
                        if ditem.get("expired_qty") is not None
                        else ditem.get("qty")
                    )
                    d_qty = _fmt_num(raw_d_qty)
                    if ditem.get("qty_from_alias"):
                        bullets.append(
                            f"过期批次【{ditem.get('product_name')}】"
                            f"（{ditem.get('warehouse_name')}，{d_batch_txt}）：到期日 {d_exp}，"
                            f"批字段 qty 映射数量 {d_qty}（与整行在手核对未超限，"
                            "报损核销前请先复核实批在手与计量单位）。"
                        )
                    else:
                        bullets.append(
                            f"过期死货【{ditem.get('product_name')}】"
                            f"（{ditem.get('warehouse_name')}，{d_batch_txt}）："
                            f"到期日 {d_exp}，数量 {d_qty}，请尽快报损核销。"
                        )
                for uitem in unquant_dead_items[:2]:
                    u_exp = uitem.get("expiry_date") or "—"
                    u_bn = str(uitem.get("batch_no") or "").strip()
                    u_batch_txt = f"批号 {u_bn}" if u_bn else "批号未提供"
                    if uitem.get("reconcile_conflict"):
                        decl_tot = (
                            uitem.get("declared_total_qty") or uitem.get("declared_qty") or "—"
                        )
                        bullets.append(
                            f"过期批次对账冲突待核【{uitem.get('product_name')}】"
                            f"（{uitem.get('warehouse_name')}，{u_batch_txt}）：到期日 {u_exp}，"
                            f"批级数量合计（{decl_tot}）"
                            f"超过整行在手（{uitem.get('row_on_hand') or '—'}），"
                            "已冻结报损核销处置建议，请先实盘对账。"
                        )
                    else:
                        bullets.append(
                            f"过期批次数量待核【{uitem.get('product_name')}】"
                            f"（{uitem.get('warehouse_name')}，{u_batch_txt}）：到期日 {u_exp}，"
                            "缺少批级在手数量，暂不估算报损数量，请先盘点实批库存。"
                        )
                if exp_rep.damaged_isolated_batches:
                    dmg_qty = sum((b.on_hand for b in exp_rep.damaged_isolated_batches), Decimal(0))
                    bullets.append(
                        f"残次隔离仓单列：{len(exp_rep.damaged_isolated_batches)} 批"
                        f"（合计数量 {_fmt_num(dmg_qty)}）已物理隔离，未计入可售库存与可售临期。"
                    )
                actions = [
                    AdvisorAction(label="进入采购与库存页", kind="tab", target="procurement"),
                    AdvisorAction(label="查看临期抢救预警", kind="tab", target="alerts"),
                ]
            disclosure = str((proc.get("disclosure") or {}).get("caliber_note") or disclosure)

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
            ar_list = [] if scoped else list(fin["data"].get("ar_customers") or [])
            # 区分「未接入应收表(None)」与「真实清零(0)」，局部范围绝不冒用全公司应收
            ar_total: Any = None if scoped else fk_fin.get("ar_balance_cents")
            ar_snap = None if scoped else fk_fin.get("ar_snapshot_date")
            if not scoped and ar_total is None and ar_list and ar_snap:
                valid_ar = [x.get("balance_cents") for x in ar_list]
                if all(v is not None for v in valid_ar):
                    ar_total = sum(int(v) for v in valid_ar)

            if scoped:
                ar_sub = "应收按结算客户建账，不按单品/局部拆分"
            elif ar_total is None:
                ar_sub = f"截至 {filters.as_of_date} 缺少有效应收快照，待核"
            elif ar_list:
                ar_sub = f"前 {len(ar_list)} 家重点余额（截数 {ar_snap or '—'}）"
            else:
                ar_sub = f"截数 {ar_snap or '—'}（当前清零）"

            bank_cnt = ek.get("bank_receipts_count")
            ledger_entries = list(exp["data"].get("ledger_entries") or [])
            has_ledger = bool(ledger_entries)
            ledger_recv_c = sum(int(r.get("receivable_cents") or 0) for r in ledger_entries)
            ledger_comp_c = sum(int(r.get("confirmed_comp_cents") or 0) for r in ledger_entries)
            ledger_received_c = sum(int(r.get("received_cents") or 0) for r in ledger_entries)
            ledger_adv_c = sum(int(r.get("advanced_cents") or 0) for r in ledger_entries)
            ledger_pending_c = max(0, ledger_recv_c - ledger_received_c)
            asks_rebate = bool(
                re.search(r"(?:返利|厂投|厂家|补贴|补偿|核销|折让|实收|实际收到|到账)", message)
            )
            partial_month_ledger_note = (
                "（费用/返利台账按自然归属月汇总，当前区间未满整月，不作半月折算）"
                if (has_ledger and ek.get("receivable_cents") is None)
                else ""
            )

            if asks_rebate:
                intent_label_override = "厂家返利进度与实际到账"
                metrics = [
                    AdvisorMetric(
                        label="应收厂投/返利",
                        value=_fmt_yuan(ledger_recv_c) if has_ledger else "暂无登记",
                        sub=(
                            f"台账共 {len(ledger_entries)} 条 · 垫付 {_fmt_yuan(ledger_adv_c)}"
                            if has_ledger
                            else "fin_fee_ledger 本归属月无记录"
                        ),
                        tone="neutral",
                    ),
                    AdvisorMetric(
                        label="账面已核补偿",
                        value=_fmt_yuan(ledger_comp_c) if has_ledger else "暂无登记",
                        sub="已确认核销口径（非现金实收）",
                        tone="good" if ledger_comp_c > 0 else "neutral",
                    ),
                    AdvisorMetric(
                        label="台账实际到账（实收）",
                        value=_fmt_yuan(ledger_received_c) if has_ledger else "暂无登记",
                        sub=(
                            f"未到账差额 {_fmt_yuan(ledger_pending_c)}"
                            if has_ledger
                            else "未录入返利实收"
                        ),
                        tone=(
                            "good"
                            if ledger_received_c > 0
                            else ("warn" if ledger_recv_c > 0 else "neutral")
                        ),
                    ),
                    AdvisorMetric(
                        label="银行回单（全公司收款）",
                        value=_fmt_wan(ek.get("bank_receipts_total_cents")),
                        sub=f"{_fmt_int(bank_cnt)} 笔回单 · 含货款回款，非专项返利",
                        tone="neutral",
                    ),
                ]
                if has_ledger:
                    polish_base_reply = (
                        f"这段时间（{period_span}）归属月返利台账共登记 {len(ledger_entries)} 条"
                        f"{partial_month_ledger_note}：应收厂投合计 {_fmt_yuan(ledger_recv_c)}，"
                        f"账面已核补偿 {_fmt_yuan(ledger_comp_c)}，"
                        f"台账实际到账（实收）{_fmt_yuan(ledger_received_c)}，"
                        f"尚未到账 {_fmt_yuan(ledger_pending_c)}"
                        f"（另垫付 {_fmt_yuan(ledger_adv_c)}）。"
                        f"口径提醒：同期银行回单 {_fmt_yuan(ek.get('bank_receipts_total_cents'))}"
                        f"（{_fmt_int(bank_cnt)} 笔）为全公司入账回单（含客户货款），"
                        "不可等同于厂家返利实收。"
                    )
                else:
                    polish_base_reply = (
                        f"这段时间（{period_span}）费用与返利台账中暂未查到厂家返利/厂投登记记录，"
                        "应收返利、已核补偿与台账实际到账均为 0（待补录台账）。"
                        f"口径提醒：同期银行回单 {_fmt_yuan(ek.get('bank_receipts_total_cents'))}"
                        f"（{_fmt_int(bank_cnt)} 笔）属于全公司收款回单（含客户货款），"
                        "不可当作厂家返利实收。"
                    )
                for le in ledger_entries[:5]:
                    le_cp = str(le.get("counterparty") or "未填往来方").strip()
                    le_item = str(le.get("item_name") or "未命名项目").strip()
                    le_st = str(le.get("evidence_status") or "").strip()
                    st_bit = f" · 状态 {le_st}" if le_st else ""
                    bullets.append(
                        f"台账明细【{le_cp} · {le_item}】（{le.get('period') or '—'}）："
                        f"应收 {_fmt_yuan(le.get('receivable_cents'))} · "
                        f"已核 {_fmt_yuan(le.get('confirmed_comp_cents'))} · "
                        f"实收 {_fmt_yuan(le.get('received_cents'))} · "
                        f"垫付 {_fmt_yuan(le.get('advanced_cents'))}{st_bit}。"
                    )
            else:
                metrics = [
                    AdvisorMetric(
                        label="期间总费用",
                        value=_fmt_wan(ek.get("total_fee_cents")),
                        sub=f"费销比 {_fmt_pct(ek.get('fee_rate_pct'))}",
                        tone="warn" if (ek.get("fee_rate_pct") or 0) > 10 else "neutral",
                    ),
                    AdvisorMetric(
                        label="应收欠款口径" if scoped else "应收欠款合计",
                        value="全盘建账" if scoped else _fmt_wan(ar_total),
                        sub=ar_sub,
                        tone="neutral"
                        if scoped
                        else ("warn" if (ar_total or 0) > 0 else "neutral"),
                    ),
                    AdvisorMetric(
                        label="银行回单入账",
                        value=_fmt_wan(ek.get("bank_receipts_total_cents")),
                        sub=f"{_fmt_int(bank_cnt)} 笔回单",
                        tone="good",
                    ),
                ]
                comp_rebate_c = (
                    ek.get("confirmed_comp_cents")
                    if ek.get("confirmed_comp_cents") is not None
                    else (ledger_comp_c if has_ledger else None)
                )
                recv_rebate_c = (
                    ek.get("receivable_cents")
                    if ek.get("receivable_cents") is not None
                    else (ledger_recv_c if has_ledger else None)
                )
                rebate_txt = ""
                if comp_rebate_c is not None or recv_rebate_c is not None or has_ledger:
                    rebate_txt = (
                        f" 厂家返利台账：应收 {_fmt_yuan(recv_rebate_c)}、"
                        f"已核补偿 {_fmt_yuan(comp_rebate_c)}、"
                        f"台账实际到账 {_fmt_yuan(ledger_received_c)}{partial_month_ledger_note}。"
                    )
                ar_reply_part = (
                    "客户应收欠款按结算主体全盘建账，当前局部筛选范围不单独折算欠款余额。"
                    if scoped
                    else f"目前客户欠款合计 {_fmt_yuan(ar_total)}。"
                )
                polish_base_reply = (
                    f"这段时间（{period_span}）登记费用合计 "
                    f"{_fmt_yuan(ek.get('total_fee_cents'))}"
                    f"（占销售额 {_fmt_pct(ek.get('fee_rate_pct'))}），"
                    f"收到银行入账回单 {_fmt_int(bank_cnt)} 笔共 "
                    f"{_fmt_yuan(ek.get('bank_receipts_total_cents'))}；"
                    f"{ar_reply_part}{rebate_txt}"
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
        elif filters.sku or filters.category or filters.dim_node:
            intent_allows_polish = False
            polish_base_reply = (
                "公司级经营资金占用、应收账龄与应付到期节奏按结算主体全盘建账，"
                "暂不支持按商品、品类或片区维度单独拆分；请清除局部筛选后查全盘资金占用。"
            )
            disclosure = (
                f"截至 {filters.as_of_date} · 经营资金占用与往来账龄不支持按商品/品类/片区拆分，"
                "未输出全公司汇总指标与他店明细。"
            )
            actions = [AdvisorAction(label="打开毛利与应收页", kind="tab", target="finance")]
        elif filters.store_key:
            intent_allows_polish = False
            wc_rep = query_working_capital_report(
                session, viewer.tenant_id, filters.as_of_date, role=viewer.role
            )
            st_meta_rows = session.execute(
                text(
                    "SELECT v.customer_id, COALESCE(c.billing_customer_id, v.customer_id),"
                    "       v.name"
                    " FROM v_canonical_customers v"
                    " JOIN std_customers c"
                    "   ON c.tenant_id = v.tenant_id AND c.customer_id = v.customer_id"
                    " WHERE v.tenant_id = :t AND v.canonical_key = :skey"
                ),
                {"t": viewer.tenant_id, "skey": filters.store_key},
            ).all()
            allowed_unit_keys = {
                f"cust:{int(cid)}" for r in st_meta_rows for cid in (r[0], r[1]) if cid is not None
            }
            target_st_name = (
                str(st_meta_rows[0][2]).strip()
                if st_meta_rows and st_meta_rows[0][2]
                else filters.store_key
            )
            matched_ar_stores = [
                st
                for st in list((wc_rep.get("unit_breakdowns") or {}).get("store") or [])
                if str(st.get("unit_key") or "") in allowed_unit_keys
            ]
            if matched_ar_stores:
                st_net_c = sum(int(st.get("ar_net_balance_cents") or 0) for st in matched_ar_stores)
                st_b91_vals = [st.get("bucket_91_plus_cents") for st in matched_ar_stores]
                st_b91_c = (
                    sum(int(v) for v in st_b91_vals)
                    if all(v is not None for v in st_b91_vals)
                    else None
                )
                st_ov_vals = [st.get("overdue_total_cents") for st in matched_ar_stores]
                st_ov_c = (
                    sum(int(v) for v in st_ov_vals)
                    if all(v is not None for v in st_ov_vals)
                    else None
                )
                st_b91_txt = _fmt_yuan(st_b91_c) if st_b91_c is not None else "待核"
                st_ov_txt = _fmt_yuan(st_ov_c) if st_ov_c is not None else "待核"
                metrics = [
                    AdvisorMetric(
                        label="该客户应收净额",
                        value=_fmt_yuan(st_net_c),
                        sub=f"结算主体：{target_st_name}",
                        tone="warn" if st_net_c > 0 else "good",
                    ),
                    AdvisorMetric(
                        label="91 天以上应收",
                        value=st_b91_txt,
                        sub=f"合同逾期 {st_ov_txt}",
                        tone="bad" if (st_b91_c or 0) > 0 else "neutral",
                    ),
                    AdvisorMetric(
                        label="经营资金占用",
                        value="全盘建账",
                        sub="库存与应付不按单店拆分",
                        tone="neutral",
                    ),
                ]
                polish_base_reply = (
                    f"截至 {wc_rep['as_of_date']}，【门店：{target_st_name}】对应结算主体的"
                    f"应收净额为 {_fmt_yuan(st_net_c)}"
                    f"（91 天以上 {st_b91_txt}，合同逾期 {st_ov_txt}）。"
                    "公司级经营资金占用与应付账款按全盘建账，不按单店拆分。"
                )
                for st in matched_ar_stores:
                    b91_v = st.get("bucket_91_plus_cents")
                    ov_v = st.get("overdue_total_cents")
                    st_owner = st.get("owner_label") or "未分配"
                    if b91_v is not None and int(b91_v) > 0:
                        bullets.append(
                            f"[单店资金提醒] 客户 {st['unit_name']} 存在 91 天以上高危应收"
                            f"（{_fmt_yuan(b91_v)}）：责任人 {st_owner}，核实催收与停供评估"
                        )
                    elif ov_v is not None and int(ov_v) > 0:
                        bullets.append(
                            f"[单店资金提醒] 客户 {st['unit_name']} 存在合同逾期应收"
                            f"（{_fmt_yuan(ov_v)}）：责任人 {st_owner}，优先跟进回款计划"
                        )
            else:
                metrics = [
                    AdvisorMetric(
                        label="该客户应收净额",
                        value="暂无应收",
                        sub=f"截至 {wc_rep['as_of_date']}",
                        tone="neutral",
                    ),
                    AdvisorMetric(
                        label="经营资金占用",
                        value="全盘建账",
                        sub="库存与应付不按单店拆分",
                        tone="neutral",
                    ),
                ]
                polish_base_reply = (
                    f"截至 {wc_rep['as_of_date']}，【门店：{target_st_name}】"
                    "在最新应收快照中暂无挂账明细；"
                    "公司级经营资金占用、他店应收与供应商应付按全盘建账，"
                    "当前单店范围未输出全公司汇总或他店提醒。"
                )
            bullets.append(
                "[口径披露] 已按当前门店严格隔离往来明细，未混入全公司资金占用及其他客户欠款提醒。"
            )
            disclosure = (
                f"单店往来核对（截数 {wc_rep['as_of_date']}）· "
                "公司级经营资金占用与应付账款按全盘建账，不按单店拆分"
            )
            actions = [AdvisorAction(label="打开毛利与应收页", kind="tab", target="finance")]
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
                _fmt_yuan(mat["due_7d_cents"]) if mat.get("due_7d_cents") is not None else "待核"
            )
            ap_ov_txt = (
                _fmt_yuan(mat["overdue_cents"]) if mat.get("overdue_cents") is not None else "待核"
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
                    _fmt_yuan(al["amount_cents"]) if al.get("amount_cents") is not None else "待核"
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
        elif scoped:
            intent_allows_polish = False
            sf_hint = "销售额、毛利或库存情况" if can_fin else "销售额或库存情况"
            polish_base_reply = (
                "资金安全带与主数据健康体检按公司全盘维度核算，"
                "暂不支持按单个门店、商品、品类、仓库或片区单独筛选；"
                f"请清除局部筛选后查全盘体检，或直接问该对象的{sf_hint}。"
            )
            disclosure = "当前资金安全带与主数据体检暂不支持局部口径筛选，未输出全公司汇总指标。"
            actions = [AdvisorAction(label="看账本健康页", kind="tab", target="data-ontology")]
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
        eff_status = str((eff.get("availability") or {}).get("status") or "ready")
        eff_data = eff.get("data") or {}
        eff_scope = str(eff_data.get("scope") or ("self" if role == "sales" else "team"))
        tk = eff_data.get("team_kpi") or {}
        rep_rows = list(eff_data.get("rep_rows") or [])
        ranking_list = list(eff_data.get("ranking") or [])
        ranking_metric = eff_data.get("ranking_metric")
        wants_worst = bool(re.search(r"最差|垫底|倒数|落后|最低|最弱|靠后|排名后|尾巴", message))

        if eff_status == "locked":
            intent_allows_polish = False
            if role == "sales":
                polish_base_reply = (
                    "当前账号尚未绑定有效的片区管辖记录，暂时无法按个人片区核算业绩。"
                )
            else:
                polish_base_reply = (
                    "当前账套尚未导入业务员片区归属表，暂时无法按业务员核算业绩与团队排名；"
                    "请先导入业务员片区归属与销售明细后再查。"
                )
            safe_tool_rows = [{"efficiency_status": "locked"}]
        elif eff_scope == "self":
            intent_allows_polish = False
            sk = eff_data.get("self_kpi") or (rep_rows[0] if rep_rows else {})
            matched_self, _ = _match_visible_reps_in_message(message, [sk] if sk else [])
            asked_team_or_other = bool(
                wants_worst
                or re.search(r"团队|排名|排行|第几|第一|最后|最差|最好|大家|所有人", message)
                or (_asked_rep_name and not matched_self)
            )
            self_prefix = (
                "当前业务员岗位仅开放个人负责片区的业绩视图，不提供他人或整体对比数据；"
                if asked_team_or_other
                else ""
            )
            metrics = [
                AdvisorMetric(
                    label="本人净销售",
                    value=_fmt_wan(sk.get("net_sales_cents")),
                    sub=_fmt_yuan(sk.get("net_sales_cents")),
                    tone="good" if (sk.get("net_sales_cents") or 0) > 0 else "neutral",
                ),
                AdvisorMetric(
                    label="本人有效订单",
                    value=f"{_fmt_int(sk.get('order_count'))} 单",
                    sub=f"单均 {_fmt_yuan(sk.get('avg_order_value_cents'))}",
                    tone="neutral",
                ),
                AdvisorMetric(
                    label="管辖终端开单",
                    value=(
                        f"{_fmt_int(sk.get('ordered_terminals'))}/"
                        f"{_fmt_int(sk.get('managed_terminals'))} 家"
                    ),
                    sub=f"开单率 {_fmt_pct(sk.get('terminal_open_rate_pct'))}",
                    tone="neutral",
                ),
            ]
            if sk:
                polish_base_reply = (
                    f"{self_prefix}你本人本期（{period_span}）"
                    f"净销售 {_fmt_yuan(sk.get('net_sales_cents'))}，"
                    f"{_fmt_int(sk.get('order_count'))} 单，"
                    f"管辖 {_fmt_int(sk.get('ordered_terminals'))}/"
                    f"{_fmt_int(sk.get('managed_terminals'))} 家店"
                    f"（开单率 {_fmt_pct(sk.get('terminal_open_rate_pct'))}）。"
                )
            else:
                polish_base_reply = (
                    f"{self_prefix}你本人本期（{period_span}）暂无管辖门店或有效成交记录。"
                )
            safe_tool_rows = [
                {
                    "scope": "self",
                    "net_sales_cents": sk.get("net_sales_cents"),
                    "order_count": sk.get("order_count"),
                    "ordered_terminals": sk.get("ordered_terminals"),
                    "managed_terminals": sk.get("managed_terminals"),
                    "terminal_open_rate_pct": sk.get("terminal_open_rate_pct"),
                }
            ]
        elif eff_scope == "order_taker_derived":
            intent_allows_polish = False
            ot_sorted = sorted(
                rep_rows,
                key=lambda x: (
                    -int(x.get("gross_sales_cents") or 0),
                    str(x.get("rep_name") or ""),
                ),
            )
            metrics = [
                AdvisorMetric(
                    label="识别开单人",
                    value=f"{len(ot_sorted)} 人",
                    sub="按销售单只读推导（未导入归属表）",
                    tone="neutral",
                ),
                AdvisorMetric(
                    label="开单毛销合计",
                    value=_fmt_wan(tk.get("team_gross_sales_cents")),
                    sub=f"团队净销 {_fmt_wan(tk.get('team_net_sales_cents'))}",
                    tone="neutral",
                ),
                AdvisorMetric(
                    label="有效成交单",
                    value=f"{_fmt_int(tk.get('valid_order_count'))} 单",
                    sub=f"动销门店 {_fmt_int(tk.get('active_store_count'))} 家",
                    tone="neutral",
                ),
            ]
            polish_base_reply = (
                f"当前账套尚未导入正式业务员片区归属表，仅按销售单开单人字段只读统计开单毛销"
                f"（本期 {period_span} 共识别 {len(ot_sorted)} 位开单人，"
                f"合计开单毛销 {_fmt_yuan(tk.get('team_gross_sales_cents'))}，"
                f"团队净销 {_fmt_yuan(tk.get('team_net_sales_cents'))}），"
                "暂不按开单人推导结果排定考核名次。"
            )
            for r in ot_sorted[:4]:
                bullets.append(
                    f"开单人【{r.get('rep_name') or '未填开单人'}】："
                    f"开单毛销 {_fmt_yuan(r.get('gross_sales_cents'))}，"
                    f"{_fmt_int(r.get('order_count'))} 单（片区净销与排名待导入归属表后核定）。"
                )
            safe_tool_rows = [
                {
                    "scope": "order_taker_derived",
                    "order_taker_count": len(ot_sorted),
                    "team_gross_sales_cents": tk.get("team_gross_sales_cents"),
                    "team_net_sales_cents": tk.get("team_net_sales_cents"),
                }
            ]
        else:
            effective_rep_cnt = sum(
                1
                for r in rep_rows
                if int(r.get("net_sales_cents") or 0) > 0 or int(r.get("order_count") or 0) > 0
            )
            rep_cnt = effective_rep_cnt
            row_by_rep = {str(r.get("rep_user_id")): r for r in rep_rows if r.get("rep_user_id")}
            rank_by_rep = {
                str(it.get("rep_user_id")): it for it in ranking_list if it.get("rep_user_id")
            }
            _supported_rank_metric_re = re.compile(
                r"^(?:已核)?(?:净销售额?|净销|销售额?|销售业绩|人效业绩|业绩|人效|营业额|营收|卖货|销售)$"
            )
            _non_metric_rank_words = frozenset(
                {
                    "倒数",
                    "正数",
                    "人数",
                    "次数",
                    "分数",
                    "多数",
                    "少数",
                    "悉数",
                    "全数",
                    "名次",
                    "排行",
                    "排名",
                    "榜首",
                    "业务员",
                    "销售员",
                    "销售代表",
                    "代表",
                    "团队",
                    "人员",
                    "员工",
                    "今天",
                    "本月",
                    "当月",
                    "这个月",
                    "上月",
                    "上个月",
                    "今年",
                    "目前",
                    "现在",
                    "近期",
                }
            )
            _has_rank_cue = bool(
                re.search(
                    r"(排|名次|第一|第二|第三|第四|第五|最后|最差|最好|最高|最低|垫底|倒数|榜|冠军|亚军|季军|销冠)",
                    message,
                )
            )
            _explicit_non_net_metric = False
            matched_rows, matched_tok = _match_visible_reps_in_message(message, rep_rows)
            _known_rep_tokens = {
                str(r.get(k) or "").strip()
                for r in rep_rows
                for k in ("rep_user_id", "rep_display_name", "rep_name")
                if str(r.get(k) or "").strip()
            }
            if _has_rank_cue:
                # 1) 显式介词或主题限定：「按X…」「X这项，…」「业务员的?X，谁排/排名…」
                for pat_dim in (
                    r"(?:按照|依据|根据|按)\s*([\u4e00-\u9fa5A-Za-z0-9]{1,12}?)"
                    r"(?=(?:来|去|看|算|统计|排|名次|谁|哪|业务员|销售员|销售代表|团队|[，,。？！\s]|$))",
                    r"(?:^|[，,。？！\s])([\u4e00-\u9fa5A-Za-z0-9]{2,12}?)(?:这项|这一项|这一指标|指标|维度|方面)[，,\s]*",
                    r"(?:业务员|销售员|销售代表|团队|员工|人员)(?:们)?的([\u4e00-\u9fa5A-Za-z0-9]{2,10}?)"
                    r"(?=[，,\s]*(?:排行|排名|名次|排第|谁排|谁是|哪位|哪个|倒数|最高|最低|最多|最少))",
                    r"(?:业务员|销售员|销售代表|团队|员工|人员)(?:们)?(?:的)?\s*"
                    r"(?!谁|哪|排|第|名次|倒数)"
                    r"([\u4e00-\u9fa5A-Za-z0-9]{2,12}?)"
                    r"(?=[，,\s]*(?:谁排|排名|排行|名次|排第|谁是第|第一|第二|第三|第四|第五|倒数|最高|最低|最多|最少|最好|最差))",
                ):
                    for m_dim in re.finditer(pat_dim, message):
                        cand_dim = re.sub(
                            r"(?:业务员|销售员|销售代表|团队|人员|员工)$",
                            "",
                            m_dim.group(1).strip("的里中 "),
                        ).strip()
                        cand_dim = re.sub(
                            r"^(?:按照|依据|根据|按|今天|本月|当月|这个月|上月|上个月|今年|本期|当期|上期|近期|目前|现在|整体|全队|全部|所有|\s)+",
                            "",
                            cand_dim,
                        ).strip("的 ")
                        cand_dim = re.sub(r"(?:来|去|看|算|统计)+$", "", cand_dim).strip("的 ")
                        if (
                            cand_dim
                            and cand_dim not in _non_metric_rank_words
                            and cand_dim not in _known_rep_tokens
                            and not (
                                matched_tok and (cand_dim == matched_tok or matched_tok in cand_dim)
                            )
                            and _supported_rank_metric_re.fullmatch(cand_dim) is None
                        ):
                            _explicit_non_net_metric = True
                            break
                    if _explicit_non_net_metric:
                        break
                # 2) 封闭世界形态扫描：出现任何其他指标词（X率/X额/X数/X度/X周转/服务门店等）
                #    只要不属于已核净销售口径，一律拒绝按净销售额冒充排名！
                if not _explicit_non_net_metric:
                    msg_scrub = re.sub(
                        r"(?:已核)?(?:净销售额|净销额|净销|毛销售额|销售额|营业额|销售业绩|人效业绩)",
                        lambda mm: " " if "毛销" not in mm.group(0) else mm.group(0),
                        message,
                    )
                    msg_scrub = re.sub(
                        r"倒数第?[一二两三四五六七八九十\d]*|第[一二两三四五六七八九十\d]+(?:名|位)?",
                        " ",
                        msg_scrub,
                    )
                    for m_tok in re.finditer(
                        r"[\u4e00-\u9fa5]{1,7}(?:率|额|数|量|值|价|比|款|费|利|度|效|周转|产出|产值|天数|时长|频次|笔数|家数|店数)",
                        msg_scrub,
                    ):
                        tok_m = m_tok.group(0)
                        if tok_m in {
                            "人数",
                            "多数",
                            "少数",
                            "悉数",
                            "全数",
                            "人效",
                        } or tok_m.endswith("人效"):
                            continue
                        if _supported_rank_metric_re.fullmatch(tok_m) is None:
                            _explicit_non_net_metric = True
                            break
            requested_other_metric = _explicit_non_net_metric or bool(
                _has_rank_cue
                and re.search(
                    r"(毛利|毛销|退货|销退|订单|开单|单数|单量|成单|成交笔|客户数|覆盖店|服务门店|管辖门店|"
                    r"满意度|库存周转|周转|坪效|签收|履约|投诉|客诉|考勤|提成|"
                    r"铺货|网点数|门店数|开店家数|回款|收款|应收|欠款|逾期|费用|费销比|"
                    r"拜访|新开店|客单|单店产出|人均产值|有效终端|陈列|准时|配送|复购|留存|动销|件数|箱数|销量)",
                    message,
                )
            )
            can_give_rank = (
                bool(ranking_list)
                and ranking_metric == "net_sales_cents"
                and not requested_other_metric
            )

            _cn_num_map = {
                "一": 1,
                "二": 2,
                "两": 2,
                "三": 3,
                "四": 4,
                "五": 5,
                "六": 6,
                "七": 7,
                "八": 8,
                "九": 9,
                "十": 10,
            }

            def _parse_cn_ord(tok_s: str) -> int | None:
                t = tok_s.strip()
                if t.isdigit():
                    v = int(t)
                    return v if v >= 1 else None
                return _cn_num_map.get(t)

            asked_ord: tuple[str, int] | None = None
            m_bot_ord = re.search(
                r"倒数第\s*([一二两三四五六七八九十\d]+)\s*(?:名|位|个)?", message
            )
            if m_bot_ord:
                ord_k = _parse_cn_ord(m_bot_ord.group(1))
                if ord_k is not None:
                    asked_ord = ("bottom", ord_k)
            elif wants_worst:
                asked_ord = ("bottom", 1)
            else:
                m_top_ord = re.search(
                    r"(?:排(?:在|名)?第|谁是第|拿第|居第|第)\s*([一二两三四五六七八九十\d]+)\s*(?:名|位)",
                    message,
                ) or re.search(
                    r"(?:排(?:在|名)?第|谁是第|排名第)\s*([一二两三四五六七八九十\d]+)",
                    message,
                )
                if m_top_ord:
                    ord_k = _parse_cn_ord(m_top_ord.group(1))
                    if ord_k is not None:
                        asked_ord = ("top", ord_k)
                elif re.search(r"(?:谁(?:卖得)?最好|谁是销冠|销冠是谁|榜首|冠军)", message):
                    asked_ord = ("top", 1)
                elif "亚军" in message:
                    asked_ord = ("top", 2)
                elif "季军" in message:
                    asked_ord = ("top", 3)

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
            canonical_unranked_rows = sorted(
                rep_rows,
                key=lambda x: (-int(x.get("order_count") or 0), str(x.get("rep_user_id") or "")),
            )

            if len(matched_rows) > 1:
                intent_allows_polish = False
                homonyms = sorted(matched_rows, key=lambda x: str(x.get("rep_user_id") or ""))
                cand_txt = "、".join(_format_rep_label(r) for r in homonyms)
                polish_base_reply = (
                    f"当前可见范围内有 {len(homonyms)} 位同名业务员"
                    f"「{matched_tok or _asked_rep_name or ''}」（{cand_txt}），"
                    "请指明具体人员编号或片区标识后再查。"
                )
            elif len(matched_rows) == 1:
                intent_allows_polish = False
                mr = matched_rows[0]
                rid_m = str(mr.get("rep_user_id") or "")
                lbl_m = _format_rep_label(mr)
                rk_info = rank_by_rep.get(rid_m) if can_give_rank else None
                if rk_info is not None:
                    tie_note = f"，{rk_info['tied_count']} 人并列" if rk_info.get("tied") else ""
                    rank_clause = f"（总第 {rk_info['rank']} 名{tie_note}）"
                elif not ranking_list:
                    rank_clause = "（净销售额与名次待核，暂不排定排名）"
                else:
                    rank_clause = "（当前仅按已核净销售额排定名次）"
                polish_base_reply = (
                    f"业务员【{lbl_m}】本期（{period_span}）{rank_clause}"
                    f"净销售 {_fmt_yuan(mr.get('net_sales_cents'))}，"
                    f"{_fmt_int(mr.get('order_count'))} 单，"
                    f"管辖 {_fmt_int(mr.get('ordered_terminals'))}/"
                    f"{_fmt_int(mr.get('managed_terminals'))} 家店"
                    f"（开单率 {_fmt_pct(mr.get('terminal_open_rate_pct'))}）。"
                )
                if can_give_rank:
                    disp_items: list[tuple[int, dict[str, Any]]] = []
                    if rk_info is not None:
                        disp_items.append((int(rk_info["rank"]), mr))
                    for it in ranking_list:
                        r_id_it = str(it["rep_user_id"])
                        if r_id_it != rid_m and r_id_it in row_by_rep:
                            disp_items.append((int(it["rank"]), row_by_rep[r_id_it]))
                    for rk_num, r in disp_items[:4]:
                        bullets.append(
                            f"第 {rk_num} 名【{_format_rep_label(r)}】："
                            f"净销 {_fmt_yuan(r.get('net_sales_cents'))}，"
                            f"{_fmt_int(r.get('order_count'))} 单 · "
                            f"管辖 {_fmt_int(r.get('ordered_terminals'))}/"
                            f"{_fmt_int(r.get('managed_terminals'))} 家店"
                            f"（开单率 {_fmt_pct(r.get('terminal_open_rate_pct'))}）。"
                        )
                else:
                    other_rows = [mr, *[r for r in canonical_unranked_rows if r is not mr]][:4]
                    for r in other_rows:
                        bullets.append(
                            f"业务员【{_format_rep_label(r)}】："
                            f"净销 {_fmt_yuan(r.get('net_sales_cents'))}，"
                            f"{_fmt_int(r.get('order_count'))} 单 · "
                            f"管辖 {_fmt_int(r.get('ordered_terminals'))}/"
                            f"{_fmt_int(r.get('managed_terminals'))} 家店"
                            f"（开单率 {_fmt_pct(r.get('terminal_open_rate_pct'))}）。"
                        )
            elif requested_other_metric:
                intent_allows_polish = False
                polish_base_reply = (
                    f"当前团队排名仅按已核净销售额计算，暂不按该单项指标自动排定名次；"
                    f"本期（{period_span}）全团队共 {len(rep_rows)} 位业务员"
                    f"（其中 {rep_cnt} 位有业绩，"
                    f"合计净销售 {_fmt_yuan(tk.get('team_net_sales_cents'))}，"
                    f"终端开单率 {_fmt_pct(tk.get('team_terminal_open_rate_pct'))}）。"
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
            elif asked_ord is not None:
                intent_allows_polish = False
                ord_dir, ord_k = asked_ord
                if not can_give_rank:
                    polish_base_reply = (
                        f"本期（{period_span}）销退或净销覆盖尚未完整"
                        f"（团队净销售 {_fmt_yuan(tk.get('team_net_sales_cents'))}），"
                        "各业务员净销售额与团队排名均待核，暂不排定末位或名次。"
                    )
                    for r in canonical_unranked_rows[:4]:
                        bullets.append(
                            f"业务员【{_format_rep_label(r)}】："
                            f"净销 {_fmt_yuan(r.get('net_sales_cents'))}，"
                            f"{_fmt_int(r.get('order_count'))} 单 · "
                            f"管辖 {_fmt_int(r.get('ordered_terminals'))}/"
                            f"{_fmt_int(r.get('managed_terminals'))} 家店"
                            f"（开单率 {_fmt_pct(r.get('terminal_open_rate_pct'))}）。"
                        )
                else:
                    total_reps = len(ranking_list)
                    if ord_k > total_reps:
                        ord_lbl_miss = (
                            f"倒数第 {ord_k} 名" if ord_dir == "bottom" else f"第 {ord_k} 名"
                        )
                        polish_base_reply = (
                            f"本期（{period_span}）全团队共 {total_reps} 位业务员，"
                            f"不存在{ord_lbl_miss}。"
                        )
                    elif ord_dir == "bottom" and ord_k == 1:
                        min_net = min(int(it["net_sales_cents"]) for it in ranking_list)
                        worst_items = sorted(
                            [it for it in ranking_list if int(it["net_sales_cents"]) == min_net],
                            key=lambda x: str(x["rep_user_id"]),
                        )
                        w_rank = int(worst_items[0]["rank"])
                        if len(worst_items) == 1:
                            wr = row_by_rep[str(worst_items[0]["rep_user_id"])]
                            polish_base_reply = (
                                f"本期（{period_span}）全团队共 {total_reps} 位业务员"
                                f"（其中 {rep_cnt} 位有业绩，"
                                f"团队净销售 {_fmt_yuan(tk.get('team_net_sales_cents'))}）；"
                                f"排在末位（总第 {w_rank} 名）的是"
                                f"【{_format_rep_label(wr)}】"
                                f"（净销 {_fmt_yuan(min_net)}，"
                                f"{_fmt_int(wr.get('order_count'))} 单）。"
                            )
                        else:
                            tied_parts: list[str] = []
                            for it in worst_items:
                                r_key = str(it["rep_user_id"])
                                if r_key in row_by_rep:
                                    wr_t = row_by_rep[r_key]
                                    tied_parts.append(
                                        f"【{_format_rep_label(wr_t)}】"
                                        f"（{_fmt_int(wr_t.get('order_count'))} 单）"
                                    )
                            tied_labels = "、".join(tied_parts)
                            polish_base_reply = (
                                f"本期（{period_span}）全团队共 {total_reps} 位业务员"
                                f"（其中 {rep_cnt} 位有业绩，"
                                f"团队净销售 {_fmt_yuan(tk.get('team_net_sales_cents'))}）；"
                                f"共有 {len(worst_items)} 人并列末位"
                                f"（同为总第 {w_rank} 名，净销均为 {_fmt_yuan(min_net)}）："
                                f"{tied_labels}。"
                            )
                    else:
                        rank_field = "bottom_rank" if ord_dir == "bottom" else "rank"
                        target_items = sorted(
                            [
                                it
                                for it in ranking_list
                                if int(
                                    it.get(rank_field)
                                    or (
                                        (total_reps - int(it["rank"]) + 1)
                                        if ord_dir == "bottom"
                                        else int(it["rank"])
                                    )
                                )
                                == ord_k
                            ],
                            key=lambda x: str(x["rep_user_id"]),
                        )
                        ord_title = (
                            f"倒数第 {ord_k} 名" if ord_dir == "bottom" else f"第 {ord_k} 名"
                        )
                        if not target_items:
                            polish_base_reply = (
                                f"本期（{period_span}）全团队共 {total_reps} 位业务员"
                                f"（团队净销售 {_fmt_yuan(tk.get('team_net_sales_cents'))}）；"
                                f"因前序名次存在并列，当前无单独的{ord_title}（请参考下方完整名次）。"
                            )
                        elif len(target_items) == 1:
                            ti = target_items[0]
                            tr = row_by_rep[str(ti["rep_user_id"])]
                            t_rank = int(ti["rank"])
                            t_net = int(ti["net_sales_cents"])
                            pos_desc = (
                                f"{ord_title}（总第 {t_rank} 名）"
                                if ord_dir == "bottom"
                                else f"第 {t_rank} 名"
                            )
                            polish_base_reply = (
                                f"本期（{period_span}）全团队共 {total_reps} 位业务员"
                                f"（其中 {rep_cnt} 位有业绩，"
                                f"团队净销售 {_fmt_yuan(tk.get('team_net_sales_cents'))}）；"
                                f"排在{pos_desc}的是"
                                f"【{_format_rep_label(tr)}】"
                                f"（净销 {_fmt_yuan(t_net)}，"
                                f"{_fmt_int(tr.get('order_count'))} 单）。"
                            )
                        else:
                            t_rank = int(target_items[0]["rank"])
                            t_net = int(target_items[0]["net_sales_cents"])
                            t_parts = [
                                (
                                    f"【{_format_rep_label(row_by_rep[str(it['rep_user_id'])])}】"
                                    f"（{_fmt_int(row_by_rep[str(it['rep_user_id'])].get('order_count'))}"
                                    " 单）"
                                )
                                for it in target_items
                                if str(it["rep_user_id"]) in row_by_rep
                            ]
                            polish_base_reply = (
                                f"本期（{period_span}）全团队共 {total_reps} 位业务员"
                                f"（其中 {rep_cnt} 位有业绩，"
                                f"团队净销售 {_fmt_yuan(tk.get('team_net_sales_cents'))}）；"
                                f"共有 {len(target_items)} 人并列{ord_title}"
                                f"（同为总第 {t_rank} 名，净销均为 {_fmt_yuan(t_net)}）："
                                f"{'、'.join(t_parts)}。"
                            )
                    disp_rank_list = (
                        sorted(
                            ranking_list,
                            key=lambda x: (int(x["net_sales_cents"]), str(x["rep_user_id"])),
                        )
                        if ord_dir == "bottom"
                        else ranking_list
                    )
                    for it in disp_rank_list[:5]:
                        r_id_b = str(it["rep_user_id"])
                        rb = row_by_rep.get(r_id_b)
                        if rb is None:
                            continue
                        tie_tag = "（并列）" if it.get("tied") else ""
                        bullets.append(
                            f"总第 {it['rank']}/{total_reps} 名{tie_tag}"
                            f"【{_format_rep_label(rb)}】："
                            f"净销 {_fmt_yuan(rb.get('net_sales_cents'))}，"
                            f"{_fmt_int(rb.get('order_count'))} 单 · "
                            f"管辖 {_fmt_int(rb.get('ordered_terminals'))}/"
                            f"{_fmt_int(rb.get('managed_terminals'))} 家店"
                            f"（开单率 {_fmt_pct(rb.get('terminal_open_rate_pct'))}）。"
                        )
            else:
                if _asked_rep_name:
                    intent_allows_polish = False
                miss_prefix = (
                    f"未在当前账套业务员名单中找到「{_asked_rep_name}」，以下先展示全团队情况："
                    if _asked_rep_name
                    else ""
                )
                if can_give_rank:
                    polish_base_reply = (
                        f"{miss_prefix}本期（{period_span}）共 {rep_cnt} 位业务员产生有效业绩，"
                        f"合计净销售 {_fmt_yuan(tk.get('team_net_sales_cents'))}，"
                        f"人均净销 {_fmt_yuan(tk.get('avg_net_sales_per_rep_cents'))}，"
                        f"终端开单率 {_fmt_pct(tk.get('team_terminal_open_rate_pct'))}。"
                    )
                    for it in ranking_list[:4]:
                        r_id_t = str(it["rep_user_id"])
                        rt = row_by_rep.get(r_id_t)
                        if rt is None:
                            continue
                        tie_tag = "（并列）" if it.get("tied") else ""
                        bullets.append(
                            f"第 {it['rank']} 名{tie_tag}【{_format_rep_label(rt)}】："
                            f"净销 {_fmt_yuan(rt.get('net_sales_cents'))}，"
                            f"{_fmt_int(rt.get('order_count'))} 单 · "
                            f"管辖 {_fmt_int(rt.get('ordered_terminals'))}/"
                            f"{_fmt_int(rt.get('managed_terminals'))} 家店"
                            f"（开单率 {_fmt_pct(rt.get('terminal_open_rate_pct'))}）。"
                        )
                else:
                    polish_base_reply = (
                        f"{miss_prefix}本期（{period_span}）共 {rep_cnt} 位业务员产生有效成交订单，"
                        f"团队净销售 {_fmt_yuan(tk.get('team_net_sales_cents'))}"
                        "（暂不排定团队名次），"
                        f"终端开单率 {_fmt_pct(tk.get('team_terminal_open_rate_pct'))}。"
                    )
                    for r in canonical_unranked_rows[:4]:
                        bullets.append(
                            f"业务员【{_format_rep_label(r)}】："
                            f"净销 {_fmt_yuan(r.get('net_sales_cents'))}，"
                            f"{_fmt_int(r.get('order_count'))} 单 · "
                            f"管辖 {_fmt_int(r.get('ordered_terminals'))}/"
                            f"{_fmt_int(r.get('managed_terminals'))} 家店"
                            f"（开单率 {_fmt_pct(r.get('terminal_open_rate_pct'))}）。"
                        )
            safe_tool_rows = [
                {
                    "active_rep_count": rep_cnt,
                    "team_total_rep_count": len(rep_rows),
                    "team_net_sales_cents": tk.get("team_net_sales_cents"),
                    "avg_net_sales_per_rep_cents": tk.get("avg_net_sales_per_rep_cents"),
                    "team_terminal_open_rate_pct": tk.get("team_terminal_open_rate_pct"),
                }
            ]
        actions = [AdvisorAction(label="进入人效排行页", kind="tab", target="efficiency")]
        disclosure = str((eff.get("disclosure") or {}).get("caliber_note") or disclosure)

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
            bullets = ["先导入或确认账号下有可见门店，再在问题里带上店名，我就能直接帮你查账。"]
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
            actor_tag = hashlib.sha256(f"{viewer.role}:{viewer.user_id}".encode()).hexdigest()[:8]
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
                bullets = ["先确认账号下有可见门店，再在问题里带上店名，我就能直接帮你查账。"]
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
                            "参照待核"
                            if not nf.peer_baseline_checked
                            else "参照店合计下滑"
                            if "regional_market_wide_dip" in nf.noise_tags
                            else "参照店合计未明显下滑"
                        ),
                        sub=(
                            f"对照了 {nf.peer_store_count} 家基期有订单的其他门店"
                            if nf.peer_baseline_checked
                            else "参照店偏少，待人工确认"
                        ),
                        tone=(
                            "warn"
                            if nf.noise_detected or not nf.peer_baseline_checked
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

    # ── 12.8 销售目标与达成进度（全岗位严格按 targets 服务分流，冷启动明示待核）──
    elif intent == "target_progress":
        intent_allows_polish = False
        ov_net_c = (ov.get("data") or {}).get("kpi", {}).get("net_sales_cents")
        if filters.store_key or filters.sku or filters.dim_node:
            polish_base_reply = (
                "月度销售目标按品牌计划或业务员个人建账，暂不支持按单个门店、单品或片区拆分目标达成率；"
                "请清除局部筛选后查月度目标进度，或直接问该对象的净销售额。"
            )
            disclosure = "当前销售目标口径不支持单店/单品/片区拆分，未输出全公司汇总目标。"
            actions = [AdvisorAction(label="打开目标与毛利页", kind="tab", target="target-profit")]
        else:
            tgt_period = classify_target_period(
                period_start=filters.period_start,
                period_end=filters.period_end,
                as_of_date=filters.as_of_date,
                today_sh=date.fromisoformat(filters.as_of_date),
            )
            tgt_data = query_target_profit_overview(
                session, viewer, tgt_period, effective_role=role
            )
            rem_days = int(tgt_data.remaining_days)
            if isinstance(tgt_data, SalesMyTargetsData):
                ns_tgt = sum(
                    g.net_sales_target_cents
                    for g in tgt_data.goals
                    if g.net_sales_target_cents is not None and g.net_sales_target_cents > 0
                )
                ns_act = sum(
                    g.actual_net_sales_cents
                    for g in tgt_data.goals
                    if g.net_sales_target_cents is not None
                    and g.net_sales_target_cents > 0
                    and g.actual_net_sales_cents is not None
                )
                if ns_tgt > 0:
                    comp_pct = (Decimal(ns_act) * Decimal(100) / Decimal(ns_tgt)).quantize(
                        Decimal("0.1"), rounding=ROUND_HALF_UP
                    )
                    gap_c = max(0, ns_tgt - ns_act)
                    over_c = max(0, ns_act - ns_tgt)
                    gap_lbl = (
                        f"已超额 {_fmt_yuan(over_c)}" if over_c > 0 else f"还差 {_fmt_yuan(gap_c)}"
                    )
                    metrics = [
                        AdvisorMetric(
                            label="本人月度目标",
                            value=_fmt_wan(ns_tgt),
                            sub=_fmt_yuan(ns_tgt),
                            tone="neutral",
                        ),
                        AdvisorMetric(
                            label="本人已完成净销",
                            value=_fmt_wan(ns_act),
                            sub=_fmt_yuan(ns_act),
                            tone="good",
                        ),
                        AdvisorMetric(
                            label="达成率",
                            value=f"{comp_pct:.1f}%",
                            sub=f"归属月 {tgt_data.anchor_period}",
                            tone="good" if comp_pct >= 100 else "warn",
                        ),
                        AdvisorMetric(
                            label="目标差额",
                            value=_fmt_wan(gap_c) if over_c == 0 else "已达成",
                            sub=gap_lbl,
                            tone="good" if over_c > 0 else "warn",
                        ),
                    ]
                    polish_base_reply = (
                        f"你本人在 {tgt_data.anchor_period}（至 {tgt_period.as_of_date}）"
                        f"销售目标 {_fmt_yuan(ns_tgt)}，"
                        f"累计已完成净销售 {_fmt_yuan(ns_act)}，达成率 {comp_pct:.1f}%，{gap_lbl}"
                        f"（距月末剩余 {rem_days} 天）。"
                    )
                    for g in tgt_data.goals[:4]:
                        if g.net_sales_target_cents:
                            bullets.append(
                                f"品牌【{g.brand_display}】：目标 "
                                f"{_fmt_yuan(g.net_sales_target_cents)}，"
                                f"已完成 {_fmt_yuan(g.actual_net_sales_cents)}"
                                f"（达成率 {_fmt_pct(g.completion_pct)}，"
                                f"剩余 {_fmt_yuan(g.remaining_cents)}）。"
                            )
                else:
                    metrics = [
                        AdvisorMetric(
                            label="本人月度目标",
                            value="未录入",
                            sub=f"{tgt_data.anchor_period} 暂无目标",
                            tone="warn",
                        ),
                        AdvisorMetric(
                            label="达成率 / 差额", value="待核", sub="缺少销售目标基数", tone="warn"
                        ),
                        AdvisorMetric(
                            label="本人本期净销",
                            value=_fmt_wan(ov_net_c),
                            sub=_fmt_yuan(ov_net_c),
                            tone="neutral",
                        ),
                    ]
                    polish_base_reply = (
                        f"当前账套尚未录入你本人在 {tgt_data.anchor_period} 的个人销售目标，"
                        "目标达成率与差额暂标「待核」。"
                        f"参考你本人本期（{period_span}）实际净销售为 {_fmt_yuan(ov_net_c)}。"
                    )
            elif isinstance(tgt_data, FinanceTargetProfitData):
                ns_tgt_opt = tgt_data.kpi.get("net_sales_target_cents")
                ns_act_opt = tgt_data.kpi.get("net_sales_actual_cents")
                team_ns_tgt = sum(
                    t.net_sales_target_cents
                    for t in tgt_data.team_goals
                    if t.net_sales_target_cents is not None and t.net_sales_target_cents > 0
                )
                team_ns_act = sum(
                    t.actual_net_sales_cents
                    for t in tgt_data.team_goals
                    if t.net_sales_target_cents is not None
                    and t.net_sales_target_cents > 0
                    and t.actual_net_sales_cents is not None
                )
                if isinstance(ns_tgt_opt, int) and ns_tgt_opt > 0:
                    eff_act = ns_act_opt if isinstance(ns_act_opt, int) else None
                    comp_pct_d = (
                        (Decimal(eff_act) * Decimal(100) / Decimal(ns_tgt_opt)).quantize(
                            Decimal("0.1"), rounding=ROUND_HALF_UP
                        )
                        if (eff_act is not None and tgt_data.window_type != "cross_month")
                        else None
                    )
                    fin_gap_c: int | None = (
                        max(0, ns_tgt_opt - eff_act) if eff_act is not None else None
                    )
                    over_c = max(0, eff_act - ns_tgt_opt) if eff_act is not None else 0
                    gap_txt = (
                        "待核（退货或跨月口径未齐）"
                        if fin_gap_c is None
                        else (
                            f"已超额 {_fmt_yuan(over_c)}"
                            if over_c > 0
                            else f"还差 {_fmt_yuan(fin_gap_c)}"
                        )
                    )
                    metrics = [
                        AdvisorMetric(
                            label="月度销售目标",
                            value=_fmt_wan(ns_tgt_opt),
                            sub=f"重点品牌计划（{tgt_data.anchor_period}）",
                            tone="neutral",
                        ),
                        AdvisorMetric(
                            label="累计已完成净销",
                            value=_fmt_wan(eff_act),
                            sub=_fmt_yuan(eff_act),
                            tone="good" if eff_act is not None else "warn",
                        ),
                        AdvisorMetric(
                            label="目标达成率",
                            value=f"{comp_pct_d:.1f}%" if comp_pct_d is not None else "待核",
                            sub=f"距月末剩余 {rem_days} 天",
                            tone="good"
                            if (comp_pct_d is not None and comp_pct_d >= 100)
                            else "warn",
                        ),
                        AdvisorMetric(
                            label="距离目标差额",
                            value=_fmt_wan(fin_gap_c)
                            if (fin_gap_c is not None and over_c == 0)
                            else ("已达成" if over_c > 0 else "待核"),
                            sub=gap_txt,
                            tone="good" if over_c > 0 else "warn",
                        ),
                    ]
                    cross_note = (
                        "（注意：月度目标按单自然月核算，跨月区间不自动合并目标达成率。）"
                        if tgt_data.window_type == "cross_month"
                        else ""
                    )
                    polish_base_reply = (
                        f"{tgt_data.anchor_period}（至 {tgt_period.as_of_date}）"
                        f"重点品牌净销目标合计 {_fmt_yuan(ns_tgt_opt)}，"
                        f"累计已完成 {_fmt_yuan(eff_act)}，"
                        f"达成率 {f'{comp_pct_d:.1f}%' if comp_pct_d is not None else '待核'}，"
                        f"{gap_txt}（距月末剩 {rem_days} 天）。{cross_note}"
                    )
                    for br in [
                        b
                        for b in tgt_data.brands
                        if b.target_basis == "net_sales" and b.target_amount_cents
                    ][:4]:
                        bullets.append(
                            f"品牌【{br.brand_display}】：目标 "
                            f"{_fmt_yuan(br.target_amount_cents)}，"
                            f"已完成 {_fmt_yuan(br.actual_basis_cents)}"
                            f"（达成率 {_fmt_pct(br.completion_pct)}，"
                            f"剩余 {_fmt_yuan(br.remaining_cents)}，风险：{br.risk_label}）。"
                        )
                elif team_ns_tgt > 0:
                    comp_pct_d = (
                        Decimal(team_ns_act) * Decimal(100) / Decimal(team_ns_tgt)
                    ).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
                    gap_c = max(0, team_ns_tgt - team_ns_act)
                    over_c = max(0, team_ns_act - team_ns_tgt)
                    gap_txt = (
                        f"已超额 {_fmt_yuan(over_c)}" if over_c > 0 else f"还差 {_fmt_yuan(gap_c)}"
                    )
                    metrics = [
                        AdvisorMetric(
                            label="业务团队目标合计",
                            value=_fmt_wan(team_ns_tgt),
                            sub=f"归属月 {tgt_data.anchor_period}",
                            tone="neutral",
                        ),
                        AdvisorMetric(
                            label="团队累计净销",
                            value=_fmt_wan(team_ns_act),
                            sub=_fmt_yuan(team_ns_act),
                            tone="good",
                        ),
                        AdvisorMetric(
                            label="目标达成率",
                            value=f"{comp_pct_d:.1f}%",
                            sub=f"距月末剩 {rem_days} 天",
                            tone="good" if comp_pct_d >= 100 else "warn",
                        ),
                        AdvisorMetric(
                            label="距离目标差额",
                            value=_fmt_wan(gap_c) if over_c == 0 else "已达成",
                            sub=gap_txt,
                            tone="good" if over_c > 0 else "warn",
                        ),
                    ]
                    polish_base_reply = (
                        f"{tgt_data.anchor_period} 尚未录入品牌级目标，"
                        f"已录入业务团队销售目标合计 {_fmt_yuan(team_ns_tgt)}，"
                        f"团队累计已完成 {_fmt_yuan(team_ns_act)}，"
                        f"达成率 {comp_pct_d:.1f}%，{gap_txt}（距月末剩 {rem_days} 天）。"
                    )
                else:
                    metrics = [
                        AdvisorMetric(
                            label="月度销售目标",
                            value="未录入",
                            sub=f"{tgt_data.anchor_period} 暂无计划",
                            tone="warn",
                        ),
                        AdvisorMetric(
                            label="目标达成率", value="待核", sub="未设销售目标基数", tone="warn"
                        ),
                        AdvisorMetric(
                            label="距离目标差额",
                            value="待核",
                            sub="请先在「目标与毛利」页录入",
                            tone="warn",
                        ),
                        AdvisorMetric(
                            label="本期实际净销（参考）",
                            value=_fmt_wan(ov_net_c),
                            sub=_fmt_yuan(ov_net_c),
                            tone="neutral",
                        ),
                    ]
                    polish_base_reply = (
                        f"当前账套尚未录入 {tgt_data.anchor_period} 的销售目标"
                        "（重点品牌计划与业务团队目标均为空），"
                        "因此目标达成率与还差多少暂标「待核」，绝不猜测或虚设目标。"
                        f"参考本期（{period_span}）全盘实际净销售为 {_fmt_yuan(ov_net_c)}"
                        f"（距月末剩余 {rem_days} 天）。"
                    )
                    bullets.append(
                        "建议：前往「目标与毛利」页录入本月重点品牌或业务员销售目标后，"
                        "即可自动核算达成率与日均冲刺缺口。"
                    )
            elif isinstance(tgt_data, (OpsTargetProfitData, ScmTargetProfitData)):
                nf_tgt = 0
                nf_act = 0
                for b_row in tgt_data.brands:
                    t_c = (
                        getattr(b_row, "net_sales_target_amount_cents", None)
                        if isinstance(tgt_data, OpsTargetProfitData)
                        else (
                            getattr(b_row, "target_amount_cents", None)
                            if getattr(b_row, "target_basis", None) == "net_sales"
                            else None
                        )
                    )
                    a_c = (
                        getattr(b_row, "net_sales_actual_cents", None)
                        if isinstance(tgt_data, OpsTargetProfitData)
                        else getattr(b_row, "actual_basis_cents", None)
                    )
                    if isinstance(t_c, int) and t_c > 0:
                        nf_tgt += t_c
                        if isinstance(a_c, int):
                            nf_act += a_c
                if nf_tgt > 0:
                    comp_pct_d = (Decimal(nf_act) * Decimal(100) / Decimal(nf_tgt)).quantize(
                        Decimal("0.1"), rounding=ROUND_HALF_UP
                    )
                    gap_c = max(0, nf_tgt - nf_act)
                    over_c = max(0, nf_act - nf_tgt)
                    gap_txt = (
                        f"已超额 {_fmt_yuan(over_c)}" if over_c > 0 else f"还差 {_fmt_yuan(gap_c)}"
                    )
                    metrics = [
                        AdvisorMetric(
                            label="月度净销目标",
                            value=_fmt_wan(nf_tgt),
                            sub=f"归属月 {tgt_data.anchor_period}",
                            tone="neutral",
                        ),
                        AdvisorMetric(
                            label="累计已完成净销",
                            value=_fmt_wan(nf_act),
                            sub=_fmt_yuan(nf_act),
                            tone="good",
                        ),
                        AdvisorMetric(
                            label="目标达成率",
                            value=f"{comp_pct_d:.1f}%",
                            sub=f"距月末剩 {rem_days} 天",
                            tone="good" if comp_pct_d >= 100 else "warn",
                        ),
                        AdvisorMetric(
                            label="距离目标差额",
                            value=_fmt_wan(gap_c) if over_c == 0 else "已达成",
                            sub=gap_txt,
                            tone="good" if over_c > 0 else "warn",
                        ),
                    ]
                    polish_base_reply = (
                        f"{tgt_data.anchor_period}（至 {tgt_period.as_of_date}）"
                        f"已录入净销目标合计 {_fmt_yuan(nf_tgt)}，"
                        f"累计已完成 {_fmt_yuan(nf_act)}，达成率 {comp_pct_d:.1f}%，"
                        f"{gap_txt}（距月末剩 {rem_days} 天）。"
                    )
                else:
                    metrics = [
                        AdvisorMetric(
                            label="月度销售目标",
                            value="未录入",
                            sub=f"{tgt_data.anchor_period} 暂无计划",
                            tone="warn",
                        ),
                        AdvisorMetric(
                            label="达成率 / 差额", value="待核", sub="缺少销售目标基数", tone="warn"
                        ),
                        AdvisorMetric(
                            label="本期实际净销（参考）",
                            value=_fmt_wan(ov_net_c),
                            sub=_fmt_yuan(ov_net_c),
                            tone="neutral",
                        ),
                    ]
                    polish_base_reply = (
                        f"当前账套尚未录入 {tgt_data.anchor_period} 的销售目标，"
                        "目标达成率与差额暂标「待核」。"
                        f"参考本期（{period_span}）实际净销售为 {_fmt_yuan(ov_net_c)}。"
                    )
            actions = [
                AdvisorAction(label="打开目标与毛利页", kind="tab", target="target-profit"),
                AdvisorAction(label="看本期经营全貌", kind="tab", target="overview"),
            ]
            disclosure = (
                f"目标口径（归属月 {tgt_period.anchor_period} · "
                f"区间 {period_span} · 截数 {tgt_period.as_of_date}）· "
                "目标取自已录入计划表，未录入时标「待核」绝不虚设"
            )

    # ── 12.9 公式/口径/数据来源核对（自动继承多轮时间窗口并附可点销售/退货原单）──
    elif intent == "overview" and _SALES_CALIBER_EXPLAIN_RE.search(message):
        intent_allows_polish = False
        intent_label_override = "销售口径与数据来源核对"
        ok = ov["data"].get("kpi") or {}
        gross_c = ok.get("gross_sales_cents")
        ret_c = ok.get("returns_cents")
        net_c = ok.get("net_sales_cents")
        ret_rate = ok.get("return_rate_pct")
        ord_cnt = ok.get("valid_order_count")
        ret_cov = str(ok.get("return_coverage_status") or "")

        # 按当前筛选范围（含 RLS）统计区间内已确认退货单张数并取样可点原单号
        base_params: dict[str, Any] = {
            "t": viewer.tenant_id,
            "ps": filters.period_start,
            "pe": filters.period_end,
        }
        so_joins = ""
        so_where = ""
        rt_joins = ""
        rt_where = ""
        if filters.store_key:
            base_params["skey"] = filters.store_key
            so_joins += (
                " JOIN v_canonical_customers vc ON vc.tenant_id = o.tenant_id"
                " AND vc.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)"
            )
            so_where += " AND vc.canonical_key = :skey"
            rt_joins += (
                " JOIN v_canonical_customers vc ON vc.tenant_id = r.tenant_id"
                " AND vc.customer_id = COALESCE(r.delivery_store_id, r.billing_customer_id)"
            )
            rt_where += " AND vc.canonical_key = :skey"
        if filters.sku or filters.category:
            if filters.sku:
                base_params["sku"] = filters.sku
                prod_cond = "p.sku = :sku"
            else:
                base_params["cat"] = filters.category
                prod_cond = "p.base_category = :cat"
            so_where += (
                " AND EXISTS (SELECT 1 FROM std_sales_order_lines l"
                " JOIN std_products p ON p.tenant_id = l.tenant_id AND p.product_id = l.product_id"
                f" WHERE l.tenant_id = o.tenant_id AND l.order_id = o.order_id AND {prod_cond})"
            )
            rt_where += (
                " AND EXISTS (SELECT 1 FROM std_return_lines rl"
                " JOIN std_products p"
                " ON p.tenant_id = rl.tenant_id AND p.product_id = rl.product_id"
                f" WHERE rl.tenant_id = r.tenant_id AND rl.return_id = r.return_id AND {prod_cond})"
            )

        ret_doc_cnt = int(
            session.scalar(
                text(
                    f"SELECT COUNT(*) FROM std_returns r{rt_joins}"
                    f" WHERE r.tenant_id = :t AND r.return_status = 'confirmed'"
                    f"   AND r.business_date >= CAST(:ps AS date)"
                    f"   AND r.business_date < CAST(:pe AS date){rt_where}"
                ),
                base_params,
            )
            or 0
        )
        sample_so_rows = session.execute(
            text(
                f"SELECT o.doc_no, o.business_date FROM std_sales_orders o{so_joins}"
                f" WHERE o.tenant_id = :t AND o.order_status = 'confirmed'"
                f"   AND o.business_date >= CAST(:ps AS date)"
                f"   AND o.business_date < CAST(:pe AS date){so_where}"
                f" ORDER BY o.business_date DESC, o.order_id DESC LIMIT 2"
            ),
            base_params,
        ).all()
        sample_rt_rows = session.execute(
            text(
                f"SELECT r.doc_no, r.business_date FROM std_returns r{rt_joins}"
                f" WHERE r.tenant_id = :t AND r.return_status = 'confirmed'"
                f"   AND r.business_date >= CAST(:ps AS date)"
                f"   AND r.business_date < CAST(:pe AS date){rt_where}"
                f" ORDER BY r.business_date DESC, r.return_id DESC LIMIT 2"
            ),
            base_params,
        ).all()
        for d_no, d_dt in sample_so_rows:
            if d_no:
                doc_refs.append(
                    AdvisorDocRef(
                        label=f"销售单 {d_no}（{d_dt}）",
                        doc_ref=f"sales_order:{d_no}",
                        doc_type="sales_order",
                    )
                )
        for d_no, d_dt in sample_rt_rows:
            if d_no:
                doc_refs.append(
                    AdvisorDocRef(
                        label=f"退货单 {d_no}（{d_dt}）",
                        doc_ref=f"return:{d_no}",
                        doc_type="return",
                    )
                )

        metrics = [
            AdvisorMetric(
                label="退前毛销售额",
                value=_fmt_wan(gross_c),
                sub=f"{_fmt_yuan(gross_c)}（{_fmt_int(ord_cnt)} 张已确认销售单）",
                tone="neutral",
            ),
            AdvisorMetric(
                label="期间销退额",
                value=_fmt_wan(ret_c),
                sub=f"{_fmt_yuan(ret_c)}（{ret_doc_cnt} 张已确认退货单）",
                tone="warn" if (ret_c or 0) > 0 else "neutral",
            ),
            AdvisorMetric(
                label="期间净销售额",
                value=_fmt_wan(net_c),
                sub=f"{_fmt_yuan(net_c)}（销退率 {_fmt_pct(ret_rate)}）",
                tone="good" if net_c is not None else "warn",
            ),
        ]
        if net_c is not None and gross_c is not None and ret_c is not None:
            polish_base_reply = (
                f"区间 {period_span}（截数 {filters.as_of_date}）计算口径与公式如下："
                f"净销售额 = 退前毛销售额 − 销退额，"
                f"即 {_fmt_yuan(gross_c)} − {_fmt_yuan(ret_c)} = {_fmt_yuan(net_c)}"
                f"（销退率 {_fmt_pct(ret_rate)} = 销退额 ÷ 退前毛销售额）。"
            )
        else:
            polish_base_reply = (
                f"区间 {period_span}（截数 {filters.as_of_date}）计算公式："
                "净销售额 = 退前毛销售额 − 销退额。"
                f"本期已确认销售单毛额 {_fmt_yuan(gross_c)}，"
                f"因退货数据覆盖状态为「{ret_cov or '待核'}」，"
                "按严口径净销售额与销退额保持「待核」不补 0。"
            )
        bullets = [
            (
                "【退前毛销售额】汇总区间内已确认销售单的非赠品成交金额，"
                "自动排除草稿/待确认要货单与 0 元赠品，红冲销售单按负号冲减。"
            ),
            (
                "【销退额】汇总区间内已确认退货/红冲单的非赠品退货金额；"
                "若某时段退货批次未同步齐全，则净销标「待核」绝不按 0 估算。"
            ),
            (
                f"【数据来源】实时查自本机标准经营账本（区间内共命中 {_fmt_int(ord_cnt)} 张"
                f"已确认销售单与 {ret_doc_cnt} 张已确认退货单），全部由 ERP 原单只读导入，"
                "可点击下方样本原单号直接核对。"
            ),
        ]
        actions = [
            AdvisorAction(label="查看经营总览", kind="tab", target="overview"),
            AdvisorAction(label="查看账本健康与同步覆盖", kind="tab", target="data-ontology"),
        ]
        disclosure = str(ov["disclosure"].get("caliber_note") or disclosure)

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
            obs_inversion_cnt = (
                None
                if not include_radar
                else sum(
                    1
                    for item in (radar.get("active_alerts") or [])
                    if item.get("category") == "price_inversion_margin_bleed"
                )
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
                        code="return_rate",
                        denominator="gross_sales",
                        high_risk=ok["return_rate_pct"] >= 5,
                    )
                    if ok.get("return_rate_pct") is not None
                    else None
                ),
                tone="warn" if (ok.get("return_rate_pct") or 0) >= 3 else "neutral",
            ),
            AdvisorMetric(
                label=dist_lbl,
                value=_fmt_pct(dist_pct_val),
                sub=dist_sub,
                signal=(
                    AdvisorSignal(code="sku_distribution_rate", denominator="stores")
                    if dist_pct_val is not None
                    and (
                        ok.get("net_sales_cents") is not None
                        or int(ok.get("valid_order_count") or 0) > 0
                    )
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
            if dist_pct_val is not None and not filters.store_key:
                obs_distribution_pct = _to_decimal(dist_pct_val)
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
                    f" 另外查到 {act_cnt} 项待处理风险（其中高危 {crit_cnt} 项），建议先看。"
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
        actions = (
            []
            if scoped
            else [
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
        )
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
                **({} if filters.store_key else {"distribution_window_days": 30}),
                **(
                    {}
                    if not include_radar
                    else {"active_alert_count": act_cnt, "critical_alert_count": crit_cnt}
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

    if filters.default_period_fallback_note and intent in _PERIOD_SCOPED_INTENTS:
        disclosure = f"{disclosure} ｜ {filters.default_period_fallback_note}"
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
        distribution_pct=obs_distribution_pct,
        observed_ar_days=None,
        store_id=store_ck,
        sku_id=matched_sku,
        category=filters.category,
        warehouse=filters.warehouse,
        dim_key=filters.dim_key,
        dim_node=filters.dim_node,
        restricted_scope=(
            no_sales_data
            or warehouse_blocked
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
        intent_label=intent_label_override or _INTENT_LABELS.get(intent, "经营智能诊断"),
        engine_mode=engine_mode,
        role=role,
        role_label=role_label,
        reply=full_deterministic_reply,
        metrics=metrics,
        bullets=bullets,
        doc_refs=doc_refs,
        actions=actions,
        suggestions=[]
        if no_sales_data
        else (
            [AdvisorSuggestion(label="同范围查上个月", prompt="那上个月呢", intent="overview")]
            if scoped and intent in {"overview", "top_products_customers"}
            else [
                AdvisorSuggestion(
                    label="同范围查上个月",
                    prompt="那上个月呢",
                    intent="overview",
                ),
                AdvisorSuggestion(
                    label="同范围看销售额",
                    prompt="那净销售额呢",
                    intent="overview",
                ),
            ]
            if scoped and intent in {"attribution", "margin_waterfall"}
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

    # 仅在非 Demo、非只读 API Token、非业务员、非零出网、非本机直查且允许润色时准备脱敏外发载荷
    pre_eligible = (
        allow_llm_polish
        and advisor_channel != "local"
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

    if filters.category:
        local_subject_entities.append(filters.category)
    if matched_sku:
        local_subject_entities.append(matched_sku)
    local_fact_bindings = _build_local_fact_bindings(
        safe_tool_rows,
        entity=(local_subject_entities[0] if local_subject_entities else "全盘"),
        period_label=period_span,
        return_reversal_status=local_rev_status,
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
            fact_bindings=local_fact_bindings,
            subject_entities=tuple(local_subject_entities),
            verified_fact_texts=tuple(local_verified_fact_texts),
            return_reversal_status=local_rev_status,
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
            fact_bindings=local_fact_bindings,
            subject_entities=tuple(local_subject_entities),
            verified_fact_texts=tuple(local_verified_fact_texts),
            return_reversal_status=local_rev_status,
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

        # 向润色模型仅展示闭区间 period_label，绝不把半开右端点 period_end 传给模型
        prompt_facts_rows: list[dict[str, Any]] = []
        for row in polish_ctx.safe_tool_rows:
            if not isinstance(row, dict):
                continue
            cleaned_row = dict(row)
            ps_v = cleaned_row.get("period_start")
            pe_v = cleaned_row.pop("period_end", None)
            if ps_v and pe_v:
                with suppress(ValueError, TypeError):
                    cleaned_row["period_label"] = _period_label(str(ps_v), str(pe_v))
            prompt_facts_rows.append(cleaned_row)
        facts_json = json.dumps(prompt_facts_rows, ensure_ascii=False)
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
        final_disclosure = f"{response.disclosure} ｜ 本段导语已脱敏润色并核对所有数字与账本一致"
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
                authoritative_company_rules=getattr(response, "_authoritative_company_rules", None),
            )
        except PermissionError:
            return response
        return updated
    finally:
        _LLM_SEMAPHORE.release()
