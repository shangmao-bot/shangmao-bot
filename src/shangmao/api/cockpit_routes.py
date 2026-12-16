"""FastAPI 驾驶舱工作台路由（/cockpit 与 /api/workbench/*）。"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import re
import secrets
import time
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from shangmao.api import advisor_router as _advisor_router
from shangmao.api import cloud_advisor as _cloud_advisor
from shangmao.api.ai_advisor import (
    _GENERIC_STORE_STEM_RE,
    _GENERIC_STORE_TERMS,
    _ROLE_LABELS,
    ADVISOR_DATE_RE,
    ADVISOR_STATEMENT_TIMEOUT_MS,
    ADVISOR_TOTAL_DEADLINE_SECONDS,
    AdvisorRateLimitError,
    _extract_asked_rep_name,
    advisor_request_slot,
    build_advisor_draft,
    build_fictional_no_ledger_response,
    match_advisor_products,
    match_advisor_stores,
    maybe_polish_advisor_reply,
)
from shangmao.api.alert_radar import execute_alert_action, query_alert_radar
from shangmao.api.auth_routes import is_mobile_user_agent
from shangmao.api.cockpit_assets import (
    COCKPIT_ASSETS_STALE_HEADER,
    COCKPIT_BUILD_EXPECTED_HEADER,
    COCKPIT_BUILD_HEADER,
    COCKPIT_HTML_CACHE_HEADERS,
    build_stale_assets_http_exception,
    get_cockpit_build_hash,
    inject_cockpit_asset_versions,
    is_cockpit_build_current,
)
from shangmao.api.cockpit_auth import (
    ALL_ROLES,
    SCM_COST_ROLES,
    STAFF_ROLE_SET,
    TAB_ROLES,
    ViewerContext,
    build_login_redirect,
    contains_sensitive_keys,
    needs_login_redirect,
    require_not_demo,
    require_roles,
    require_same_origin,
    require_write_allowed,
    resolve_viewer,
    try_resolve_viewer,
)
from shangmao.api.cockpit_queries import (
    CockpitFilters,
    issue_detail_link,
    query_bootstrap,
    query_data_ontology,
    query_efficiency,
    query_operations,
    query_overview,
    query_products,
    query_weekly,
    resolve_filters,
)
from shangmao.api.cockpit_queries_interactive import (
    execute_confirm_rule,
    execute_replay_quarantine,
    execute_revoke_rule,
    query_attribution,
    query_discover,
    query_preview_rule,
    query_quarantine,
)
from shangmao.api.cockpit_queries_l23 import (
    query_expenses_roi,
    query_finance,
    query_fulfillment,
    query_procurement,
)
from shangmao.api.cockpit_schemas import (
    AdvisorChatRequest,
    AdvisorChatResponse,
    AlertActionRequest,
    BootstrapResponse,
    CloudAdvisorActivateRequest,
    CloudAdvisorByokRequest,
    CloudAdvisorByokTestRequest,
    CloudAdvisorRedeemRequest,
    CloudAdvisorSettingsRequest,
    ConfirmRuleRequest,
    DetailLinkResponse,
    PreviewRuleRequest,
    ReplayQuarantineRequest,
    RevokeRuleRequest,
    TabEnvelope,
)
from shangmao.api.legal import inject_agpl_footer
from shangmao.api.output_verifier import finalize_advisor_response_for_delivery
from shangmao.api.target_profit_routes import register_target_profit_routes
from shangmao.db.engine import app_engine
from shangmao.db.session import http_readonly_rls_session, rls_session
from shangmao.diagnosis import record_diagnosis_snapshot_db
from shangmao.modules.routes import register_module_routes
from shangmao.roles.ontology import resolve_effective_role_lens
from shangmao.security.signed_link import LinkSecretNotConfiguredError

logger = logging.getLogger(__name__)
LocalCredentials = Annotated[HTTPBasicCredentials | None, Depends(HTTPBasic(auto_error=False))]
_STATIC_COCKPIT = Path(__file__).parent / "static" / "cockpit"


def _common_filters(
    period_start: date | None = None,
    period_end: date | None = None,
    preset: Literal["7d", "30d"] | None = None,
    as_of_date: date | None = None,
    dim_key: str | None = None,
    dim_node: str | None = None,
    dimension_as_of: Literal["event_date", "current"] = "event_date",
    warehouse: str | None = None,
    sku: str | None = None,
    category: str | None = None,
) -> dict[str, str | None]:
    return {
        "period_start": period_start.isoformat() if period_start else None,
        "period_end": period_end.isoformat() if period_end else None,
        "preset": preset,
        "as_of_date": as_of_date.isoformat() if as_of_date else None,
        "dim_key": dim_key,
        "dim_node": dim_node,
        "dimension_as_of": dimension_as_of,
        "warehouse": warehouse,
        "sku": sku,
        "category": category,
    }


FilterDep = Annotated[dict[str, str | None], Depends(_common_filters)]


_EXPLICIT_DATE_RANGE_RE = re.compile(
    r"(?:(?P<sy>\d{4})年)?(?P<sm>\d{1,2})月(?P<sd>\d{1,2})[日号]?"
    r"\s*(?:至|到|~|～|—|–|-)\s*"
    r"(?:(?P<ey>\d{4})年)?(?:(?P<em>\d{1,2})月)?(?P<ed>\d{1,2})[日号]"
    r"|(?<![A-Za-z0-9])(?P<isy>\d{4})[-/](?P<ism>\d{1,2})[-/](?P<isd>\d{1,2})"
    r"\s*(?:至|到|~|～|—|–|-)\s*"
    r"(?:(?P<iey>\d{4})[-/])?(?P<iem>\d{1,2})[-/](?P<ied>\d{1,2})(?![0-9])"
    r"|(?<![A-Za-z0-9])(?P<ssm>\d{1,2})/(?P<ssd>\d{1,2})"
    r"\s*(?:至|到|~|～|-)\s*"
    r"(?P<sem>\d{1,2})/(?P<sed>\d{1,2})(?![0-9])"
)
_KEEP_PREV_STORE_RE = re.compile(r"这家|那家|该店|原门店|同一家|同一门店|同门店|这店|那店|本门店")
_KEEP_PREV_PRODUCT_RE = re.compile(r"同款|这款|这个商品|这款商品|该商品|原商品|同一商品|这品|该品")
_COMPARE_CUE_RE = re.compile(
    r"(?:对比|比较|相比|相较|比一下|比一比|PK|pk|vs|VS|"
    r"哪个(?:卖得|更|表现)?(?:好|多|高|强|差|低)|"
    r"哪款(?:卖得|更|表现)?(?:好|多|高|强|差|低)|"
    r"哪家(?:卖得|更|表现)?(?:好|多|高|强|差|低)|"
    r"谁(?:卖得|更)?(?:多|好|高)|差多少|差距)"
)


def _advisor_question_scope(
    session: Session,
    viewer: ViewerContext,
    filters: CockpitFilters,
    body: AdvisorChatRequest,
    turn: _advisor_router.TurnPreprocessResult,
) -> tuple[CockpitFilters, str | None, str]:
    """问题中明确指定的对象优先。追问只恢复筛选条件，取数仍走本轮权限。"""
    # 去掉中文日期间的空格，保留 “SKU 2026” 等英文与编号间的分隔。
    msg = re.sub(r"(?<![A-Za-z0-9]) | (?![A-Za-z0-9])", "", " ".join(body.message.split()))
    req_turn_age_sec = _advisor_router.compute_turn_age_seconds(body.prev_turn_ts)
    is_explicit_card_origin = bool(
        body.prev_scope is not None
        and body.prev_turn_ts is not None
        and (body.origin_source == "card" or bool(body.intent))
    )
    if (
        is_explicit_card_origin
        and req_turn_age_sec is not None
        and not (0.0 <= float(req_turn_age_sec) <= 600.0)
    ):
        return (
            filters,
            None,
            (
                "来源卡片已超过 10 分钟有效期，已停止按旧卡范围查询以免误查全公司数据；"
                "请重新发起提问生成新卡片。"
            ),
        )
    is_fresh_card_origin = bool(
        is_explicit_card_origin
        and req_turn_age_sec is not None
        and 0.0 <= float(req_turn_age_sec) <= 600.0
    )
    previous = body.prev_scope if (turn.inherited_context or is_fresh_card_origin) else None
    cutoff = date.fromisoformat(filters.as_of_date)
    # 先保存本轮有效查询上界（cutoff）与账本时钟（clock_anchor），
    # 严禁被上轮历史统计期末日（previous.as_of_date）覆盖成新的“今天/本月”。
    clock_anchor = cutoff
    latest = filters.latest_sales_date
    if latest is not None and date.fromisoformat(filters.period_start) <= latest < clock_anchor:
        clock_anchor = latest
    if re.search("文章|原文|出处|引用来源|原始报道", msg) and re.search(
        "知识库|新经销|内参|查找|检索|搜索|引用|报道", msg
    ):
        return (
            filters,
            None,
            (
                "本轮没有检索新经销公司知识库原文，无法提供文章或出处。"
                "请在公司知识库中检索原文。如要查本机账本，可直接问库存或销售情况。"
            ),
        )
    if (
        re.search("退货|销退", msg)
        and re.search("门店|哪家|客户", msg)
        and re.search("最大|最高|最多|排行|排名|排第|前几", msg)
    ):
        return filters, None, "暂不支持按门店对退货金额排序，请按门店核对退货明细。"
    if previous:
        if (
            not previous.period_start <= previous.as_of_date < previous.period_end
            or previous.as_of_date > cutoff
        ):
            return filters, None, "上轮区间无效，请重新选择日期。"
        filters = replace(
            filters,
            period_start=previous.period_start.isoformat(),
            period_end=previous.period_end.isoformat(),
            as_of_date=previous.as_of_date.isoformat(),
            category=previous.category,
            sku=previous.sku,
            store_key=previous.store_key,
        )
    if (
        turn.inherited_context
        and turn.effective_intent == "growth_meta_diagnosis"
        and (not previous or not previous.store_key)
    ):
        return filters, None, "请补充要继续核查的门店名称或编号，我会按当前权限重新查账。"

    # 日期换成半开区间：相对日期锚定 clock_anchor，显式年月与起止区间以 cutoff 为上界。
    anchor = clock_anchor
    msg_for_dates = re.sub(
        r"(?:比|和|跟|与|较|不如|不及|赶不上|比不上|差于|逊于|相对|对比)上(?:一)?个?月",
        " ",
        msg,
    )
    unsupported = "请在顶部选择要查询的日期区间，再按选定范围查账。"
    _unsup_cal_re = re.compile(
        r"去年|前年|全年|季度|上半年|下半年|上旬|中旬|下旬|[上本这]周[一二三四五六日天]"
        r"|(?<![0-9])\d{4}年度?(?!\s*\d{1,2}月)"
        r"|(?<![0-9])(?:[一二三四五六七八九十]+月|近[一二三四五六七八九十]+天)"
        r"|上(?:个)?月[0-9]|\d+[日号月]?[至到~-]\d+[日号月]|\d+月\d+(?![0-9日号])"
    )
    range_matches = list(_EXPLICIT_DATE_RANGE_RE.finditer(msg_for_dates))
    if len(range_matches) == 1:
        rm = range_matches[0]
        msg_without_range = msg_for_dates[: rm.start()] + " " + msg_for_dates[rm.end() :]
        if list(ADVISOR_DATE_RE.finditer(msg_without_range)) or _unsup_cal_re.search(
            msg_without_range
        ):
            return filters, None, unsupported
        try:
            if rm.group("sm"):
                sy = int(rm.group("sy") or anchor.year)
                sm = int(rm.group("sm"))
                sd = int(rm.group("sd"))
                ey = int(rm.group("ey") or sy)
                em = int(rm.group("em") or sm)
                ed = int(rm.group("ed"))
            elif rm.group("ism"):
                sy = int(rm.group("isy"))
                sm = int(rm.group("ism"))
                sd = int(rm.group("isd"))
                ey = int(rm.group("iey") or sy)
                em = int(rm.group("iem"))
                ed = int(rm.group("ied"))
            else:
                sy = anchor.year
                sm = int(rm.group("ssm"))
                sd = int(rm.group("ssd"))
                ey = sy
                em = int(rm.group("sem"))
                ed = int(rm.group("sed"))
            start = date(sy, sm, sd)
            end_incl = date(ey, em, ed)
        except (TypeError, ValueError, OverflowError):
            return filters, None, unsupported
        if start > end_incl:
            return filters, None, "起止日期顺序有误，请确认开始日期不晚于结束日期。"
        if start > cutoff:
            return filters, None, f"查询日期晚于当前账本截数日 {cutoff}，请先核实数据覆盖范围。"
        eff_end_incl = min(end_incl, cutoff)
        filters = replace(
            filters,
            period_start=start.isoformat(),
            period_end=(eff_end_incl + timedelta(days=1)).isoformat(),
            as_of_date=eff_end_incl.isoformat(),
            default_period_fallback_note=None,
        )
    else:
        time_tokens = list(ADVISOR_DATE_RE.finditer(msg_for_dates))
        if len(range_matches) > 1 or len(time_tokens) > 1 or _unsup_cal_re.search(msg):
            return filters, None, unsupported
        if time_tokens:
            token = time_tokens[0]
            key = token.group()
            is_prev_month_shift = bool(_advisor_router._PREV_MONTH_SHIFT_RE.fullmatch(key))
            is_explicit_cal = bool(token[2] or token[5] or is_prev_month_shift)
            start = anchor
            try:
                if token[2] or token[5]:
                    start = date(
                        int(token[1] or token[4] or anchor.year),
                        int(token[2] or token[5]),
                        int(token[3] or token[6] or 1),
                    )
                    end = start + timedelta(days=1)
                    if not (token[3] or token[6]):
                        end = (start + timedelta(days=32)).replace(day=1)
                elif is_prev_month_shift:
                    base_m_start = (
                        previous.period_start
                        if previous is not None
                        else date.fromisoformat(filters.period_start)
                    ).replace(day=1)
                    end = base_m_start
                    start = (end - timedelta(days=1)).replace(day=1)
                elif key in {"上月", "上个月"}:
                    end = anchor.replace(day=1)
                    start = (end - timedelta(days=1)).replace(day=1)
                elif key in {"本月", "当月", "这个月", "这月"}:
                    start = anchor.replace(day=1)
                    end = anchor + timedelta(days=1)
                elif key in {"本周", "这周"}:
                    start = anchor - timedelta(days=anchor.weekday())
                    end = anchor + timedelta(days=1)
                elif key in {"上周", "上星期"}:
                    end = anchor - timedelta(days=anchor.weekday())
                    start = end - timedelta(days=7)
                elif token[7]:
                    end = anchor + timedelta(days=1)
                    start = end - timedelta(days=int(token[7]))
                else:
                    start = anchor - timedelta(days={"昨天": 1, "昨日": 1, "前天": 2}.get(key, 0))
                    end = start + timedelta(days=1)
            except (ValueError, OverflowError):
                return filters, None, unsupported
            ceiling = cutoff if is_explicit_cal else anchor
            if start > ceiling:
                return (
                    filters,
                    None,
                    f"查询日期晚于当前账本截数日 {ceiling}，请先核实数据覆盖范围。",
                )
            end = min(end, ceiling + timedelta(days=1))
            if start >= end:
                return filters, None, unsupported
            filters = replace(
                filters,
                period_start=start.isoformat(),
                period_end=end.isoformat(),
                as_of_date=(end - timedelta(days=1)).isoformat(),
                default_period_fallback_note=None,
            )

    is_global_reset = bool(_advisor_router.GLOBAL_COMPANY_RESET_RE.search(msg))
    is_store_reset = bool(_advisor_router.STORE_SCOPE_RESET_RE.search(msg))
    is_product_reset = bool(_advisor_router.PRODUCT_SCOPE_RESET_RE.search(msg))
    is_explicit_prod_switch = bool(
        re.search(
            r"(?:换个|换一款|换一个|另查|改查|换成|换查|改看|换看)(?:品|商品|单品|货品|产品|品项)?",
            msg,
        )
    )
    if is_global_reset:
        filters = replace(
            filters,
            category=None,
            sku=None,
            store_key=None,
            dim_key=None,
            dim_node=None,
            warehouse=None,
        )
    else:
        if is_store_reset:
            filters = replace(filters, store_key=None)
        if is_product_reset or is_explicit_prod_switch:
            filters = replace(filters, category=None, sku=None)

    if turn.effective_intent not in {"help", "growth_meta_diagnosis"}:
        msg_for_entities = _EXPLICIT_DATE_RANGE_RE.sub(" ", msg)
        has_compare_cue = bool(_COMPARE_CUE_RE.search(msg_for_entities))
        named, categories = match_advisor_products(session, viewer.tenant_id, msg_for_entities)
        matched_stores = match_advisor_stores(session, viewer.tenant_id, msg_for_entities)
        compare_targets: tuple[Literal["sku", "category", "store"], tuple[str, str]] | None = None
        if has_compare_cue and len(named) == 2 and not categories and len(matched_stores) <= 1:
            compare_targets = ("sku", (named[0], named[1]))
        elif has_compare_cue and len(categories) == 2 and not named and len(matched_stores) <= 1:
            cat_pair = sorted(categories)
            compare_targets = ("category", (cat_pair[0], cat_pair[1]))
        elif (
            has_compare_cue
            and len(matched_stores) == 2
            and len(named) <= 1
            and len(categories) <= 1
        ):
            compare_targets = ("store", (matched_stores[0][0], matched_stores[1][0]))

        if compare_targets is None:
            if len(categories) > 1 or len(named) > 1:
                return filters, None, "请指定一个商品或品类，我会分别核算。"
            if len(matched_stores) > 1:
                return filters, None, "请指定一个客户或门店，我会分别核算。"
        matched_cat: str | None = None
        if compare_targets is not None and compare_targets[0] in {"sku", "category"}:
            clear_prev_store = bool(
                previous is not None
                and previous.store_key
                and not matched_stores
                and not _KEEP_PREV_STORE_RE.search(msg)
            )
            filters = replace(
                filters,
                category=None,
                sku=None,
                store_key=(None if clear_prev_store else filters.store_key),
                compare_targets=compare_targets,
            )
        elif named:
            # 防前缀误匹配（如仅建档「清润绿茶」时问「清润绿茶柠檬味」，严禁忽略未建档口味给绿茶数）
            p_nm_row = session.execute(
                text("SELECT name FROM std_products WHERE tenant_id = :t AND sku = :s LIMIT 1"),
                {"t": viewer.tenant_id, "s": named[0]},
            ).first()
            matched_p_name = str(p_nm_row[0] or "").strip() if p_nm_row else ""
            if len(matched_p_name) >= 2:
                var_m = re.search(
                    rf"{re.escape(matched_p_name)}"
                    r"([\u4e00-\u9fa5A-Za-z0-9]{1,8}?"
                    r"(?:口味|味|款|版|装|礼盒|系列|\d+(?:ml|ML|毫升|L|升|g|G|克|kg|KG|千克)))",
                    msg,
                )
                if var_m:
                    tail_v = var_m.group(1).strip()
                    if tail_v and not tail_v.startswith(("的", "在", "卖", "销", "有", "是")):
                        full_var = f"{matched_p_name}{tail_v}"
                        return (
                            filters,
                            None,
                            (
                                f"未在当前账本中找到商品「{full_var}」"
                                f"（当前仅建档「{matched_p_name}」），"
                                "请先确认具体品项或 SKU 编码后重试。"
                            ),
                        )
            # Z-P1-10：跨轮切商品且本轮未点名门店或“这家店”指代时，清空残留旧门店
            clear_prev_store = bool(
                previous is not None
                and previous.store_key
                and not matched_stores
                and not _KEEP_PREV_STORE_RE.search(msg)
            )
            filters = replace(
                filters,
                category=None,
                sku=named[0],
                store_key=(None if clear_prev_store else filters.store_key),
            )
        elif categories:
            matched_cat = next(iter(categories))
            clear_prev_store = bool(
                previous is not None
                and previous.store_key
                and not matched_stores
                and not _KEEP_PREV_STORE_RE.search(msg)
            )
            filters = replace(
                filters,
                category=matched_cat,
                sku=None,
                store_key=(None if clear_prev_store else filters.store_key),
            )
        if compare_targets is not None and compare_targets[0] == "store":
            clear_prev_prod = bool(
                previous is not None
                and (previous.sku or previous.category)
                and not named
                and not categories
                and not _KEEP_PREV_PRODUCT_RE.search(msg)
            )
            filters = replace(
                filters,
                store_key=None,
                sku=(None if clear_prev_prod else filters.sku),
                category=(None if clear_prev_prod else filters.category),
                compare_targets=compare_targets,
            )
        elif matched_stores:
            # Z-P1-10：跨轮切门店且本轮未点名商品/品类或“同款/该商品”指代时，清空残留旧商品/品类
            clear_prev_prod = bool(
                previous is not None
                and (previous.sku or previous.category)
                and not named
                and not categories
                and not _KEEP_PREV_PRODUCT_RE.search(msg)
            )
            filters = replace(
                filters,
                store_key=matched_stores[0][0],
                sku=(None if clear_prev_prod else filters.sku),
                category=(None if clear_prev_prod else filters.category),
            )

        # 逐维检查未命中的显式门店与显式商品（严禁命中一维后静默丢弃另一维未知条件）
        clean_msg = _advisor_router.COMPANY_RESET_RE.sub(
            " ", ADVISOR_DATE_RE.sub(" ", msg_for_entities)
        )
        clean_msg = _advisor_router.STORE_SCOPE_RESET_RE.sub(" ", clean_msg)
        clean_msg = _advisor_router.PRODUCT_SCOPE_RESET_RE.sub(" ", clean_msg)
        _lead_verb_re = re.compile(
            r"^(?:那换个(?:品|商品|单品|产品|货品|品项)[，,：:\s]*|"
            r"换个(?:品|商品|单品|产品|货品|品项)[，,：:\s]*|"
            r"换一款(?:品|商品|单品|产品)?[，,：:\s]*|"
            r"那|另外|再看看|还有|顺便|改查|换成|换查|改看|换看|再查|查查|那查|帮我看看|帮我查一下|"
            r"帮我查下|帮我看下|请帮我|请问|公司|全公司|咱们公司|我们公司|"
            r"查一下|查下|看看|看下|查询|查看|统计一下|统计|算一下|算下|告诉我|帮我|"
            r"还有多少|有多少|一共多少|总共多少|还差多少|还欠多少|"
            r"有哪些|哪些|哪家|哪个|什么|近期|最近|目前|当前|现在|眼下|当下|迄今|账上|账面|新开|"
            r"销量下滑的?|下滑的?|亏损的?|沉默的?|流失的?|活跃的?|高潜的?)+"
        )
        _metric_noun_pat = (
            r"(?:净销售额?|毛销售额?|销售额?|毛销|净销|销量|销售量|销售|营收|业绩|"
            r"毛利一|毛利二|毛利三|毛利额?|毛利率|利润额?|利润率?|"
            r"退货额?|退货率?|退货量?|销退额?|销退率?|退货|销退|"
            r"进货额?|进货量?|采购额?|库存额?|库存量?|库存|临期|过期|死货|"
            r"应收账款|应收余额|应收款?|欠款额?|欠款|回款额?|回款率?|回款|收款|"
            r"费用额?|费用率?|费销比|费用|返利额?|返利|"
            r"客单价|单店产出|订单数|订单量|开单数|开单量|开单率|铺货率|动销率|周转天数)"
        )
        _metric_coord_re = re.compile(
            rf"^(?:{_metric_noun_pat})(?:[\s、，,/和与及跟或]|以及|还有|对比|相比)*(?:{_metric_noun_pat})?(?:[和与及跟或]|以及|还有)?$"
        )
        _bad_stem_chars = set("哪什多怎如吗呢呀啊么吧的里有没为最")
        _generic_st_stems = {
            "哪家",
            "哪些",
            "单个",
            "所有",
            "全部",
            "活跃",
            "沉默",
            "流失",
            "空白",
            "重点",
            "核心",
            "高潜",
            "腰部",
            "尾部",
            "头部",
            "标杆",
            "样板",
            "问题",
            "亏损",
            "异常",
            "夫妻",
            "夫妻老婆",
            "终端",
            "渠道",
            "同城",
            "新开",
            "拜访",
            "同业态",
            "这家",
            "那家",
            "同一家",
            "同一",
            "还是这家",
            "还是那家",
            "这个",
            "那个",
            "社区",
            "小型",
            "大型",
            "连锁",
            "乡镇",
            "城区",
            "县城",
            "周边",
            "普通",
            "一般",
        }
        _st_suffix_pat = (
            r"(?:生鲜超市|生鲜店|零食店|折扣店|烟酒店|杂货店|食杂店|副食店|水果店|母婴店|"
            r"专卖店|专营店|集合店|旗舰店|连锁店|校园店|社区店|体验店|形象店|直营店|加盟店|"
            r"烘焙店|饮品店|奶茶店|餐饮店|药店|饭店|酒店|"
            r"总店|分店|[一二三四五六七八九十\d]+店|中心店|广场店|车站店|"
            r"购物中心|供销社|门市部|经营部|批发部|服务部|"
            r"超市|便利店|商行|士多|驿站|小铺|商超|门市|副食|小卖部|百货|烟酒|食杂|商场|卖场|大药房)"
        )
        _st_suffix_re = re.compile(rf"({_st_suffix_pat})$")
        _generic_prod_words = {
            "排行",
            "排名",
            "结构",
            "组合",
            "清单",
            "列表",
            "明细",
            "汇总",
            "总计",
            "毛利",
            "毛利一",
            "毛利率",
            "销售",
            "销售额",
            "净销",
            "净销售额",
            "库存",
            "临期",
            "过期",
            "动销",
            "铺货",
            "滞销",
            "畅销",
            "空白",
            "哪些",
            "哪个",
            "什么",
            "多少",
            "全部",
            "所有",
            "这个",
            "这款",
            "那个",
            "那款",
            "主力",
            "核心",
            "重点",
            "异常",
            "亏损",
            "负毛利",
            "高毛利",
            "低毛利",
            "缺货",
            "积压",
            "分类",
            "品类",
            "大类",
            "情况",
            "数量",
            "金额",
            "货款",
            "业绩",
            "营收",
            "订单",
            "单子",
            "东西",
            "应收",
            "欠款",
            "回款",
            "费用",
            "返利",
            "原因",
            "建议",
            "继续",
            "具体",
            "表现",
        }
        _generic_subjects = {
            "全公司",
            "公司",
            "本月",
            "当月",
            "这月",
            "上月",
            "今年",
            "今天",
            "昨天",
            "前天",
            "本周",
            "上周",
            "这周",
            "这个月",
            "上个月",
            "目前",
            "当前",
            "最近",
            "近期",
            "期间",
            "当期",
            "本期",
            "我",
            "我们",
            "本人",
            "片区",
            "全盘",
            "整体",
            "所有",
            "全部",
            "这个商品",
            "这款商品",
            "这家店",
            "那家店",
            "同一家店",
            "同一门店",
            "同一客户",
            "还是这家",
            "还是这家店",
            "原门店",
            "该店",
            "该商品",
            "这家门店",
            "那家门店",
            "该门店",
            "此店",
            "此门店",
            "此商品",
            "它",
            "其",
            "门店",
            "客户",
            "商品",
            "产品",
            "渠道",
            "终端",
            "二批",
            "团队",
            "业务员",
            "大家",
            "总计",
            "汇总",
            "各门店",
            "各商品",
            "各品类",
            "全品类",
            "主力品",
            "核心品",
            "重点品",
            "仓库",
            "主仓",
            "这段时间",
            "这阵子",
            "那段时间",
            "最近这段时间",
            "这段",
            "平时",
            "往常",
            "日常",
            "一共",
            "总共",
            "累计",
            "生意",
            "业绩",
            "营收",
            "订单",
            "开单",
        }

        def _is_generic_store_phrase(cand_s: str) -> bool:
            if cand_s in _GENERIC_STORE_TERMS or cand_s.endswith(
                ("门店", "网店", "巡店", "进店", "入店", "开店", "关店", "驻店", "探店")
            ):
                return True
            sm = _st_suffix_re.search(cand_s)
            if not sm:
                return False
            stem_s = cand_s[: -len(sm.group(1))]
            return (
                len(stem_s) < 2
                or stem_s in _generic_st_stems
                or bool(_GENERIC_STORE_STEM_RE.fullmatch(stem_s))
                or any(ch in _bad_stem_chars for ch in stem_s)
            )

        def _is_metric_or_generic_cand(cand_p: str) -> bool:
            c = cand_p.strip()
            if len(c) < 2 or c in _generic_prod_words or c in _generic_subjects:
                return True
            if re.search(
                r"(?:业务员|销售员|销售代表|团队|排行|排名|名次|人效|人员|员工|"
                r"刚才|上一条|上一轮|前面|上面|思路|接着|继续|顺着|展开|说说|讲讲|聊聊)",
                c,
            ):
                return True
            if c.startswith(("按", "按照", "依据")) or c.endswith(("按", "按照")):
                return True
            if _metric_coord_re.fullmatch(c) is not None:
                return True
            return c.endswith(("和", "与", "及", "跟")) and (
                _metric_coord_re.fullmatch(c[:-1].strip()) is not None
            )

        # 1) 门店维未命中澄清（即使本句已命中有效商品，也必须拦截未知门店；
        # 先剥离已知商品名与介词“在”）
        if not matched_stores and not is_store_reset:
            msg_for_store = clean_msg
            if named or categories:
                matched_p_rows = session.execute(
                    text("SELECT sku, name, base_category FROM std_products WHERE tenant_id = :t"),
                    {"t": viewer.tenant_id},
                ).all()
                for p_sku, p_name, p_cat in matched_p_rows:
                    if p_sku in named:
                        if p_name:
                            msg_for_store = msg_for_store.replace(str(p_name), " ")
                        if p_sku:
                            msg_for_store = msg_for_store.replace(str(p_sku), " ")
                    if p_cat and p_cat in categories:
                        msg_for_store = msg_for_store.replace(str(p_cat), " ")
            st_cand: str | None = None
            st_kind_zh = "门店"
            colon_st = re.search(
                r"(?:门店|客户)\s*[:：]\s*([\u4e00-\u9fa5A-Za-z0-9·_-]{2,18})",
                msg_for_store,
            )
            if colon_st:
                st_cand = colon_st.group(1)
            else:
                demo_st = re.search(
                    r"(?:^|[，,。？！、\s“\"「在于给到往向从把对和与及跟或]|"
                    r"帮我看看|帮我查一下|帮我查下|帮我看下|看看|看下|看一下|查一下|查下|查查|查询|查看|查|看|问一下|问下|问问)"
                    r"([\u4e00-\u9fa5A-Za-z0-9·_-]{2,14}?)"
                    r"(?:这家|这个|这位|那家|那个|该)(?:客户|门店|店)",
                    msg_for_store,
                )
                if demo_st:
                    cand_demo = _lead_verb_re.sub("", demo_st.group(1)).strip()
                    if (
                        len(cand_demo) >= 2
                        and not _is_generic_store_phrase(cand_demo)
                        and not _is_metric_or_generic_cand(cand_demo)
                        and cand_demo not in _generic_st_stems
                        and not any(ch in _bad_stem_chars for ch in cand_demo)
                    ):
                        st_cand = cand_demo
                        if demo_st.group(0).endswith("客户"):
                            st_kind_zh = "客户"
            if not st_cand:
                st_m = re.search(
                    rf"(?:^|[，,。？！、\s“\"「在于给到往向从把对和与及跟或])"
                    rf"([\u4e00-\u9fa5A-Za-z0-9·]{{2,16}}{_st_suffix_pat})"
                    r"(?!(?:渠道|业态|类型|客户群|系统))",
                    msg_for_store,
                )
                if st_m:
                    raw_st = st_m.group(1).strip()
                    if any(
                        prep in raw_st
                        for prep in ("在", "于", "给", "往", "向", "从", "和", "与", "及", "跟")
                    ):
                        raw_st = re.split(r"[在于给往向从和与及跟]", raw_st)[-1].strip()
                    raw_st = _lead_verb_re.sub("", raw_st).strip()
                    if not _is_generic_store_phrase(raw_st):
                        st_cand = raw_st
            if st_cand:
                return (
                    filters,
                    None,
                    f"未在当前账本中找到{st_kind_zh}「{st_cand}」，请核对{st_kind_zh}名称或编号后重试。",
                )

        # 2) 商品维未命中澄清（即使已命中有效门店、承接了旧范围或写了“全公司/所有门店”，
        # 也必须拦截未知商品）
        if not named and not categories and not is_product_reset:
            msg_no_store = clean_msg
            for _ck, st_nm in matched_stores:
                if st_nm:
                    msg_no_store = msg_no_store.replace(st_nm, " ")
                    msg_no_store = msg_no_store.replace(st_nm.replace("·", ""), " ")
            # 剥离指代门店前缀（如“那这家店的乌梅汤卖了多少钱？”“还是这家，椰蓉面包卖了几箱？”）
            msg_no_store = re.sub(
                r"(?:(?:还是这家|还是那家|同一家)(?:门店|店|客户)?|(?:同一|原|这家|那家|该|此|这个|那个)(?:门店|店|客户))(?:的)?[，,\s]*",
                " ",
                msg_no_store,
            )
            prod_cand: str | None = None
            sku_m = re.search(
                r"(?:SKU|sku)\s*[:：]\s*([A-Za-z0-9][A-Za-z0-9_-]{1,31})"
                r"|(?<![A-Za-z0-9])((?:SKU|sku)-[A-Za-z0-9_-]{1,31})(?![A-Za-z0-9])"
                r"|(?:SKU|sku)\s+([A-Za-z0-9][A-Za-z0-9_-]{1,31})",
                msg_no_store,
            )
            if sku_m:
                prod_cand = sku_m.group(1) or sku_m.group(2) or sku_m.group(3)
            else:
                colon_prod = re.search(
                    r"(?:商品|单品|货品|产品|品项)\s*[:：]\s*([^\s，,。？！]{2,18})",
                    msg_no_store,
                )
                if colon_prod:
                    prod_cand = colon_prod.group(1)
                else:
                    prod_m = re.search(
                        r"(?:商品|单品|货品|产品|品项)"
                        r"([\u4e00-\u9fa5A-Za-z0-9·-]{2,14})"
                        r"(?=(?:的?(?:毛利一?|毛利率|净销售额?|净销|销售额?|销量|退货额?|"
                        r"销退率?|库存|进价|成本|单价|动销|铺货|应收账款|应收余额|应收|欠款)))",
                        msg_no_store,
                    )
                    if prod_m:
                        cand_p = prod_m.group(1).strip()
                        if not any(
                            ch in _bad_stem_chars for ch in cand_p
                        ) and not _is_metric_or_generic_cand(cand_p):
                            prod_cand = cand_p
                    if not prod_cand:
                        rem = re.sub(r"^[\s，,。：:的在里中]+", "", msg_no_store).strip()
                        if not re.match(
                            r"^(?:卖了?(?:多少|几)|卖出去(?:多少|几)|卖出(?:多少|几)|卖过|有卖过|卖得|销售了?(?:多少|几)|销了?(?:多少|几))",
                            rem,
                        ):
                            rem = re.sub(r"^(?:卖|销售)\s*", "", rem).strip()
                        rem = _lead_verb_re.sub("", rem).strip()
                        rem = re.sub(r"^[\s，,。：:的在里中]+", "", rem).strip()
                        _qty_unit_pat = (
                            r"(?:货|量|钱|元|块|箱|件|瓶|包|盒|袋|提|罐|桶|听|条|单|笔)?"
                        )
                        # 2a) 前置宾语：「<未知品> + 指标/卖了多少/卖了几箱/这款产品有多少应收」
                        qual_m = re.match(
                            r"^([\u4e00-\u9fa5A-Za-z0-9·-]{2,14}?)\s*"
                            r"(?:(?:这款|这个|那款|该|此)?(?:产品|商品|单品|品项|货品)?\s*"
                            r"(?:还有|一共|总共|目前|账上)?(?:有多少|还有多少|差多少|欠多少)?\s*"
                            r"(?:的)?(?:净?销售额?|净销|毛利一?|毛利率|退货额?|销退率?|进货额?|销量|销售量|动销|库存|应收账款|应收余额|应收款?|欠款额?|欠款|回款)"
                            r"|(?:一共|总共|合计|累计|最近)?(?:卖了?(?:多少|几)"
                            + _qty_unit_pat
                            + r"|卖出去(?:多少|几)"
                            + _qty_unit_pat
                            + r"|卖出(?:多少|几)"
                            + _qty_unit_pat
                            + r"|销了?(?:多少|几)"
                            + _qty_unit_pat
                            + r"|销售了?(?:多少|几)"
                            + _qty_unit_pat
                            + r"|卖得?(?:怎么样|如何|好不好|好吗)|"
                            r"出了?(?:多少|几)"
                            + _qty_unit_pat
                            + r"|出货(?:多少|几)"
                            + _qty_unit_pat
                            + r"|走了?(?:多少|几)"
                            + _qty_unit_pat
                            + r"|赚了?多少|退了?(?:多少|几)"
                            + _qty_unit_pat
                            + r"|进了?(?:多少|几)"
                            + _qty_unit_pat
                            + r"))",
                            rem,
                        )
                        if qual_m:
                            cand_q = _lead_verb_re.sub("", qual_m.group(1)).strip()
                            asked_rep_q = _extract_asked_rep_name(
                                session, viewer.tenant_id, body.message
                            )
                            if (
                                not _is_metric_or_generic_cand(cand_q)
                                and not (
                                    asked_rep_q and (asked_rep_q in cand_q or cand_q in asked_rep_q)
                                )
                                and not cand_q.endswith(
                                    (
                                        "日",
                                        "月",
                                        "年",
                                        "天",
                                        "周",
                                        "时间",
                                        "渠道",
                                        "业态",
                                        "门店",
                                        "客户",
                                        "商品",
                                        "产品",
                                        "团队",
                                        "公司",
                                        "片区",
                                        "区域",
                                        "情况",
                                        "数据",
                                    )
                                )
                                and not _is_generic_store_phrase(cand_q)
                                and not any(ch in _bad_stem_chars for ch in cand_q)
                            ):
                                prod_cand = cand_q
                        # 2b) 动宾后置：「卖出去多少乌梅汤？」「卖了几瓶青柠汽水？」
                        if not prod_cand:
                            post_vo = re.search(
                                r"(?:有(?:没有)?|曾)?(?:卖出去|卖出|卖了|卖过|销售过|销售了|销了|走了|出了|出过|进过|进了|退过|退了)"
                                r"(?:多少|几)?"
                                r"(?:箱|件|瓶|包|盒|袋|提|罐|桶|听|条)?\s*"
                                r"([\u4e00-\u9fa5A-Za-z0-9·-]{2,14}?)"
                                r"(?:吗|呢|呀|啊|吧|么|没有)?[？?。！!\s]*$",
                                rem,
                            ) or re.search(
                                r"(?:还有|有|欠|差)?(?:多少|几笔?)\s*"
                                r"([\u4e00-\u9fa5A-Za-z0-9·-]{2,14}?)"
                                r"的(?:应收账款|应收余额|应收款?|欠款额?|欠款|货款|未收|回款)",
                                msg_no_store,
                            )
                            if post_vo:
                                cand_vo = _lead_verb_re.sub("", post_vo.group(1)).strip()
                                if (
                                    not _is_metric_or_generic_cand(cand_vo)
                                    and not cand_vo.startswith(("多少", "几"))
                                    and not cand_vo.endswith(
                                        (
                                            "钱",
                                            "元",
                                            "块",
                                            "万",
                                            "单",
                                            "箱",
                                            "件",
                                            "瓶",
                                            "包",
                                            "盒",
                                            "袋",
                                            "提",
                                            "罐",
                                            "桶",
                                            "听",
                                            "条",
                                            "次",
                                            "家",
                                        )
                                    )
                                    and not any(ch in _bad_stem_chars for ch in cand_vo)
                                ):
                                    prod_cand = cand_vo
                        # 2c) 显式换品短问：「那换个品，青梅汁呢」「换查青梅汁」
                        if not prod_cand and is_explicit_prod_switch:
                            sw_p = re.search(
                                r"(?:换个|换一款|换一个|另查|改查|换成|换查|改看|换看)"
                                r"(?:品|商品|单品|货品|产品|品项)?[，,：:\s]*"
                                r"([\u4e00-\u9fa5A-Za-z0-9·-]{2,14}?)"
                                r"(?:呢|吗|呀|啊|怎么样|如何)?[？?。！!\s]*$",
                                msg_no_store,
                            )
                            if sw_p:
                                cand_sw = _lead_verb_re.sub("", sw_p.group(1)).strip()
                                if not _is_metric_or_generic_cand(cand_sw) and not any(
                                    ch in _bad_stem_chars for ch in cand_sw
                                ):
                                    prod_cand = cand_sw
            if prod_cand and not _is_metric_or_generic_cand(prod_cand):
                # 无门店上下文时同样返回未知商品提示，严禁吞掉未知条件退回全盘汇总
                return (
                    filters,
                    None,
                    f"未在当前账本中找到商品「{prod_cand}」，请核对商品名称或 SKU 编码后重试。",
                )

        # 3) 属格主语与短切换追问（「X的净销/应收…」「那黑糖麻花呢？」「改查乌梅汤呢？」）：
        #    显式出现的新未知对象必须澄清，严禁沿用上一轮旧商品或旧门店键
        if not named and not categories and not matched_stores and not is_product_reset:
            subj_cand: str | None = None
            poss_m = re.search(
                r"(?:^|[，,。？！\s“\"「])([\u4e00-\u9fa5A-Za-z0-9·]{2,16})"
                r"的(?:净?销售额?|净销|毛利一?|毛利率|退货额?|销退率?|进货额?|销量|动销|库存|应收账款|应收余额|应收|欠款|回款)",
                clean_msg,
            )
            if poss_m:
                subj_cand = _lead_verb_re.sub("", poss_m.group(1)).strip()
            else:
                sw_m = re.match(
                    r"^\s*(?:改查|换成|换查|改看|换看|查查|再查|那查|那)\s*"
                    r"([\u4e00-\u9fa5A-Za-z0-9·-]{2,14}?)\s*"
                    r"(?:呢|吗|呀|啊|怎么样|如何)?[？?。！!\s]*$",
                    clean_msg,
                )
                if sw_m:
                    raw_sw = _lead_verb_re.sub("", sw_m.group(1)).strip()
                    if raw_sw not in _advisor_router._SHORT_FOLLOWUP_CUES:
                        subj_cand = raw_sw
            if subj_cand:
                asked_rep = _extract_asked_rep_name(session, viewer.tenant_id, body.message)
                if (
                    not _is_metric_or_generic_cand(subj_cand)
                    and not (asked_rep and (asked_rep in subj_cand or subj_cand in asked_rep))
                    and not any(
                        kw in subj_cand
                        for kw in (
                            "继续",
                            "刚才",
                            "上面",
                            "原因",
                            "建议",
                            "为什么",
                            "为啥",
                            "怎么",
                            "风险",
                            "预警",
                            "待办",
                            "走势",
                            "趋势",
                            "排行",
                            "排名",
                            "体检",
                        )
                    )
                    and not subj_cand.endswith(
                        (
                            "日",
                            "月",
                            "年",
                            "天",
                            "周",
                            "渠道",
                            "业态",
                            "门店",
                            "客户",
                            "商品",
                            "产品",
                            "团队",
                            "公司",
                            "片区",
                            "区域",
                            "情况",
                            "数据",
                        )
                    )
                    and not _is_generic_store_phrase(subj_cand)
                    and not any(ch in _bad_stem_chars for ch in subj_cand)
                ):
                    return (
                        filters,
                        None,
                        f"未在当前账本中找到「{subj_cand}」对应的门店或商品，请核对名称或编号后重试。",
                    )

        # 4) 传入或继承的 store_key（含双店对比）一律按本轮身份与 RLS 重新核验可见性与归属
        store_keys_to_check: list[str] = []
        if filters.store_key:
            store_keys_to_check.append(filters.store_key)
        if filters.compare_targets and filters.compare_targets[0] == "store":
            store_keys_to_check.extend(filters.compare_targets[1])
        for sk_chk in store_keys_to_check:
            visible_store = bool(
                session.scalar(
                    text(
                        "SELECT 1 FROM v_canonical_customers"
                        " WHERE tenant_id = :t AND canonical_key = :skey LIMIT 1"
                    ),
                    {"t": viewer.tenant_id, "skey": sk_chk},
                )
            )
            if not visible_store:
                return (
                    filters,
                    None,
                    "当前权限下没有可见门店与传入范围匹配，请重新指定要查询的门店。",
                )
            if viewer.role == "sales":
                in_rep_scope = bool(
                    session.scalar(
                        text(
                            """
                            SELECT 1
                              FROM v_canonical_customers v
                              JOIN std_assignments a
                                ON a.tenant_id = v.tenant_id AND a.customer_id = v.customer_id
                             WHERE v.tenant_id = :t
                               AND v.canonical_key = :skey
                               AND a.rep_user_id = :uid
                               AND a.assignment_source IN ('erp_master', 'admin_grant')
                               AND a.valid_from <= (
                                   CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai'
                               )::date
                               AND (
                                   a.valid_to IS NULL
                                   OR a.valid_to >= (
                                       CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai'
                                   )::date
                               )
                             LIMIT 1
                            """
                        ),
                        {"t": viewer.tenant_id, "skey": sk_chk, "uid": viewer.user_id},
                    )
                )
                if not in_rep_scope:
                    return (
                        filters,
                        None,
                        "该门店不在你当前账号的授权负责范围内，按行级权限无法查看其交易数据；"
                        "如需核对请由管理账号查询，或查询你本人负责门店的数据。",
                    )

        if filters.store_key and turn.effective_intent in {"expenses", "alerts"}:
            return (
                filters,
                None,
                "当前费用/应收与经营预警口径暂不支持按单个门店单独筛选，请清除门店范围后查全盘汇总，或直接问该门店的销售额、毛利或断单原因。",
            )
    return filters, filters.store_key, ""


def build_cockpit_router(
    *,
    config_dir: Path | None = None,
    local_identity: tuple[str, str, str] | None = None,
) -> APIRouter:
    """构建驾驶舱静态入口与只读/受控交互 JSON API 路由器。"""
    router = APIRouter()
    _lock_daily_cap = _cloud_advisor.lock_and_verify_daily_credit_headroom

    _BASIC_CHALLENGE = {"WWW-Authenticate": 'Basic realm="ShangmaoBot"'}

    def _needs_basic_challenge(
        request: Request,
        credentials: LocalCredentials,
        *,
        demo: int,
        local: int,
    ) -> bool:
        if local and local_identity and not credentials:
            return True
        try:
            viewer = try_resolve_viewer(request, demo, credentials, local_identity)
        except HTTPException as exc:
            # 浏览器自动填充了同主机其他端口的旧 Basic 口令或输错口令时，
            # HTML 入口页应按 RFC 7617 重新返回 401 Basic 弹窗，避免用户卡死在 403 JSON。
            if (
                exc.status_code == 403
                and exc.detail == "本机工作台身份验证失败"
                and credentials is not None
                and local_identity is not None
            ):
                return True
            raise
        return bool(viewer is None and local_identity and not demo)

    @router.get("/cockpit", response_class=HTMLResponse)
    def cockpit_shell(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        local: int = 0,
        desktop: int = 0,
    ) -> Response:
        if not desktop and is_mobile_user_agent(request.headers.get("User-Agent", "")):
            m_params: list[str] = []
            if demo == 1:
                m_params.append("demo=1")
            if local == 1:
                m_params.append("local=1")
            target = f"/m?{'&'.join(m_params)}" if m_params else "/m"
            return RedirectResponse(
                url=target,
                status_code=302,
                headers={"Cache-Control": "no-store, private", "Pragma": "no-cache"},
            )
        if _needs_basic_challenge(request, credentials, demo=demo, local=local):
            raise HTTPException(401, "输入本机工作台账号与口令", headers=_BASIC_CHALLENGE)
        if needs_login_redirect(request, credentials, local_identity, demo=demo):
            return build_login_redirect(request, fallback_path="/cockpit")
        html = inject_cockpit_asset_versions(
            inject_agpl_footer((_STATIC_COCKPIT / "index.html").read_text(encoding="utf-8"))
        )
        return HTMLResponse(content=html, headers=dict(COCKPIT_HTML_CACHE_HEADERS))

    def _serve_mobile_shell(
        request: Request,
        credentials: LocalCredentials,
        *,
        demo: int,
        local: int,
        redirect_to_root: bool,
    ) -> Response:
        # RFC 7617 Basic Auth 保护空间按路径父目录生效：未带凭据访问 /cockpit/m 时
        # 若原地 401，浏览器仅在 /cockpit/ 缓存凭据，随后调用 /api/workbench/* 会 403。
        # 先 302 到根路径层级 /m 完成 401 鉴权，即可覆盖 "/" 下全部 API 与 /d/* 短链。
        if _needs_basic_challenge(request, credentials, demo=demo, local=local):
            if redirect_to_root:
                target = "/m?local=1" if local else "/m"
                return RedirectResponse(
                    url=target,
                    status_code=302,
                    headers={"Cache-Control": "no-store"},
                )
            raise HTTPException(401, "输入本机工作台账号与口令", headers=_BASIC_CHALLENGE)
        if needs_login_redirect(request, credentials, local_identity, demo=demo):
            return build_login_redirect(request, fallback_path="/m")
        html = inject_cockpit_asset_versions(
            inject_agpl_footer(
                (_STATIC_COCKPIT / "mobile" / "index.html").read_text(encoding="utf-8")
            )
        )
        return HTMLResponse(content=html, headers=dict(COCKPIT_HTML_CACHE_HEADERS))

    @router.get("/m", response_class=HTMLResponse)
    def cockpit_mobile_root_shell(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        local: int = 0,
    ) -> Response:
        return _serve_mobile_shell(
            request, credentials, demo=demo, local=local, redirect_to_root=False
        )

    @router.get("/cockpit/m", response_class=HTMLResponse)
    def cockpit_mobile_shell(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
        local: int = 0,
    ) -> Response:
        return _serve_mobile_shell(
            request, credentials, demo=demo, local=local, redirect_to_root=True
        )

    @router.get("/api/workbench/bootstrap", response_model=BootstrapResponse)
    def api_bootstrap(
        request: Request,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> BootstrapResponse:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_bootstrap(session, viewer)

    def _resolve_from_query(
        session: object, viewer: object, raw: dict[str, str | None]
    ) -> CockpitFilters:
        assert isinstance(session, Session)
        assert isinstance(viewer, ViewerContext)
        ps_raw = raw["period_start"]
        pe_raw = raw["period_end"]
        if bool(ps_raw) != bool(pe_raw):
            raise HTTPException(422, "period_start 与 period_end 必须成对传入")
        if ps_raw and pe_raw and date.fromisoformat(ps_raw) >= date.fromisoformat(pe_raw):
            raise HTTPException(422, "period_start 必须早于 period_end")
        dim_as_of: Literal["event_date", "current"] = (
            "current" if raw["dimension_as_of"] == "current" else "event_date"
        )
        filters = resolve_filters(
            session,
            viewer,
            period_start=ps_raw,
            period_end=pe_raw,
            preset=raw["preset"],
            as_of_date=raw["as_of_date"],
            dim_key=raw["dim_key"],
            dim_node=raw["dim_node"],
            dimension_as_of=dim_as_of,
            warehouse=raw["warehouse"],
            sku=raw["sku"],
            category=raw["category"],
        )
        ps_d = date.fromisoformat(filters.period_start)
        pe_d = date.fromisoformat(filters.period_end)
        as_of_d = date.fromisoformat(filters.as_of_date)
        if ps_d >= pe_d:
            raise HTTPException(422, "period_start 必须早于 period_end")
        if not (ps_d <= as_of_d < pe_d):
            raise HTTPException(422, "as_of_date 必须落在 [period_start, period_end) 期间内")
        return filters

    def _apply_demo_role_focus(viewer: ViewerContext, demo_role_focus: str | None) -> ViewerContext:
        if viewer.is_demo and demo_role_focus:
            return replace(viewer, role=demo_role_focus)
        return viewer

    @router.get("/api/workbench/overview", response_model=TabEnvelope)
    def api_overview(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["overview"], label="经营总览")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_overview(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/weekly", response_model=TabEnvelope)
    def api_weekly(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["weekly"], label="周度看板")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_weekly(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/operations", response_model=TabEnvelope)
    def api_operations(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["operations"], label="运营视角")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_operations(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/products", response_model=TabEnvelope)
    def api_products(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["products"], label="商品视角")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_products(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/efficiency", response_model=TabEnvelope)
    def api_efficiency(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["efficiency"], label="人效视角")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_efficiency(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/data-ontology", response_model=TabEnvelope)
    def api_data_ontology(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["data-ontology"], label="数据接入与本体")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_data_ontology(
                session,
                viewer,
                _resolve_from_query(session, viewer, f),
                config_dir=config_dir,
            )

    @router.get("/api/workbench/finance", response_model=TabEnvelope)
    def api_finance(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["finance"], label="财务视角")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_finance(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/procurement", response_model=TabEnvelope)
    def api_procurement(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["procurement"], label="采购与库存健康")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            envelope = query_procurement(session, viewer, _resolve_from_query(session, viewer, f))
            if viewer.role not in SCM_COST_ROLES:
                hits = contains_sensitive_keys(envelope.model_dump(), viewer.role)
                if hits:
                    raise HTTPException(
                        500,
                        f"采购视图权限守卫拦截敏感字段（{viewer.role}）：{hits}",
                    )
            return envelope

    @router.get("/api/workbench/fulfillment", response_model=TabEnvelope)
    def api_fulfillment(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["fulfillment"], label="仓配履约与盘点")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_fulfillment(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/expenses-roi", response_model=TabEnvelope)
    def api_expenses_roi(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["expenses-roi"], label="费用与投产")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_expenses_roi(session, viewer, _resolve_from_query(session, viewer, f))

    @router.get("/api/workbench/alerts")
    def api_alert_radar(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="经营预警雷达")
        # 仅演示模式允许切换演示岗位焦点；正式企业模式严格锁死服务端认证角色
        eff_viewer = (
            replace(viewer, role=demo_role_focus)
            if (viewer.is_demo and demo_role_focus)
            else viewer
        )
        with http_readonly_rls_session(
            eff_viewer.tenant_id,
            eff_viewer.user_id,
            eff_viewer.role,
            engine=app_engine(),
        ) as session:
            return query_alert_radar(
                session, eff_viewer, _resolve_from_query(session, eff_viewer, f)
            )

    @router.post("/api/workbench/alerts/action")
    def api_alert_radar_action(
        request: Request,
        credentials: LocalCredentials,
        body: AlertActionRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer, label="预警闭环处置")
        require_roles(viewer, STAFF_ROLE_SET, label="预警闭环处置")
        require_same_origin(request, require_csrf_header=True)
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                res = execute_alert_action(
                    session,
                    viewer,
                    alert_key=body.alert_key,
                    action=body.action,
                    entity_type=body.entity_type,
                    entity_key=body.entity_key,
                    assignee=body.assignee,
                    note=body.note,
                    suppress_days=body.suppress_days,
                    as_of_date=body.as_of_date,
                    reclassify_stage=body.reclassify_stage,
                )
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            with contextlib.suppress(Exception), session.begin_nested():
                _cloud_advisor.invalidate_cloud_advisor_cache(session, tenant_id=viewer.tenant_id)
            return res

    @router.get("/api/workbench/detail-link", response_model=DetailLinkResponse)
    def api_detail_link(
        request: Request,
        credentials: LocalCredentials,
        doc_ref: str = Query(min_length=3),
        demo: int = 0,
    ) -> DetailLinkResponse:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                url = issue_detail_link(session, viewer, doc_ref)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            except PermissionError as exc:
                raise HTTPException(404, str(exc)) from None
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from None
            except LinkSecretNotConfiguredError:
                raise HTTPException(
                    503,
                    "电子回单签名密钥未配置，请管理员在本机运行 smb setup-security 完成初始化",
                ) from None
        return DetailLinkResponse(doc_ref=doc_ref, detail_url=url)

    # ── WO-28C 轻交互本体闭环与波动归因 ──

    @router.get("/api/workbench/ontology/quarantine")
    def api_quarantine(
        request: Request,
        credentials: LocalCredentials,
        status: str = "pending",
        limit: int = Query(default=50, ge=1, le=200),
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, STAFF_ROLE_SET, label="挂起区样本")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_quarantine(session, viewer, status=status, limit=limit)

    @router.get("/api/workbench/ontology/discover")
    def api_discover(
        request: Request,
        credentials: LocalCredentials,
        focus: Literal["quarantine", "merges", "links", "parties"] | None = None,
        limit: int = Query(default=10, ge=1, le=50),
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, STAFF_ROLE_SET, label="本体规则发现")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_discover(session, viewer, focus=focus, limit=limit)

    @router.post("/api/workbench/ontology/preview-rule")
    def api_preview_rule(
        request: Request,
        credentials: LocalCredentials,
        body: PreviewRuleRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer, label="规则预演")
        require_roles(viewer, STAFF_ROLE_SET, label="规则预演")
        require_same_origin(request, require_csrf_header=True)
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return query_preview_rule(session, viewer, body)
            except (ValueError, PermissionError) as exc:
                raise HTTPException(400, str(exc)) from None

    @router.post("/api/workbench/ontology/confirm-rule")
    def api_confirm_rule(
        request: Request,
        credentials: LocalCredentials,
        body: ConfirmRuleRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return execute_confirm_rule(session, viewer, config_dir, body)
            except (ValueError, PermissionError) as exc:
                raise HTTPException(400, str(exc)) from None

    @router.post("/api/workbench/ontology/revoke-rule")
    def api_revoke_rule(
        request: Request,
        credentials: LocalCredentials,
        body: RevokeRuleRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return execute_revoke_rule(session, viewer, config_dir, body)
            except (ValueError, PermissionError) as exc:
                raise HTTPException(400, str(exc)) from None

    @router.post("/api/workbench/ontology/replay-quarantine")
    def api_replay_quarantine(
        request: Request,
        credentials: LocalCredentials,
        body: ReplayQuarantineRequest | None = None,
        demo: int = 0,
    ) -> dict[str, Any]:
        _ = body
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return execute_replay_quarantine(session, viewer, config_dir=config_dir)
            except (ValueError, PermissionError) as exc:
                raise HTTPException(400, str(exc)) from None

    @router.get("/api/workbench/attribution")
    def api_attribution(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        current_start: date | None = None,
        current_end: date | None = None,
        baseline_start: date | None = None,
        baseline_end: date | None = None,
        store_key: str | None = Query(default=None, max_length=256),
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"] | None = Query(
            default=None
        ),
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, ALL_ROLES, label="波动归因")
        if bool(current_start) != bool(current_end):
            raise HTTPException(422, "current_start 与 current_end 必须成对传入")
        if bool(baseline_start) != bool(baseline_end):
            raise HTTPException(422, "baseline_start 与 baseline_end 必须成对传入")
        if current_start and current_end and current_start >= current_end:
            raise HTTPException(422, "current_start 必须早于 current_end")
        if baseline_start and baseline_end and baseline_start >= baseline_end:
            raise HTTPException(422, "baseline_start 必须早于 baseline_end")
        if (
            baseline_start
            and baseline_end
            and current_start
            and current_end
            and baseline_end > current_start
        ):
            raise HTTPException(422, "baseline 期间必须早于且不与 current 期间重叠")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            resolved_filters = _resolve_from_query(session, viewer, f)
            eff_cs_dt = (
                current_start
                if current_start is not None
                else date.fromisoformat(resolved_filters.period_start)
            )
            eff_ce_dt = (
                current_end
                if current_end is not None
                else date.fromisoformat(resolved_filters.period_end)
            )
            if resolved_filters.as_of_date:
                ceil_end_dt = date.fromisoformat(resolved_filters.as_of_date) + timedelta(days=1)
                if current_end is not None and current_end > ceil_end_dt:
                    raise HTTPException(
                        422,
                        f"current_end 不能超过当前账本截数日上界 {ceil_end_dt.isoformat()}",
                    )
                if baseline_end is not None and baseline_end > ceil_end_dt:
                    raise HTTPException(
                        422,
                        f"baseline_end 不能超过当前账本截数日上界 {ceil_end_dt.isoformat()}",
                    )
                eff_ce_dt = min(eff_ce_dt, ceil_end_dt)
            if eff_cs_dt >= eff_ce_dt:
                raise HTTPException(422, "current 有效统计区间为空或超过当前截数日")
            if baseline_start is not None and baseline_end is not None:
                if baseline_start >= baseline_end:
                    raise HTTPException(422, "baseline_start 必须早于 baseline_end")
                if baseline_end > eff_cs_dt:
                    raise HTTPException(422, "baseline 期间必须早于且不与 current 期间重叠")
            if store_key is not None:
                clean_skey = store_key.strip()
                if not clean_skey:
                    raise HTTPException(422, "store_key 不能为空")
                visible_store = bool(
                    session.scalar(
                        text(
                            "SELECT 1 FROM v_canonical_customers"
                            " WHERE tenant_id = :t AND canonical_key = :skey LIMIT 1"
                        ),
                        {"t": viewer.tenant_id, "skey": clean_skey},
                    )
                )
                if not visible_store:
                    raise HTTPException(404, "当前权限下没有可见门店与传入范围匹配")
                if viewer.role == "sales":
                    in_rep_scope = bool(
                        session.scalar(
                            text(
                                """
                                SELECT 1
                                  FROM v_canonical_customers v
                                  JOIN std_assignments a
                                    ON a.tenant_id = v.tenant_id AND a.customer_id = v.customer_id
                                 WHERE v.tenant_id = :t
                                   AND v.canonical_key = :skey
                                   AND a.rep_user_id = :uid
                                   AND a.assignment_source IN ('erp_master', 'admin_grant')
                                   AND a.valid_from <= (
                                       CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai'
                                   )::date
                                   AND (
                                       a.valid_to IS NULL
                                       OR a.valid_to >= (
                                           CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai'
                                       )::date
                                   )
                                 LIMIT 1
                                """
                            ),
                            {"t": viewer.tenant_id, "skey": clean_skey, "uid": viewer.user_id},
                        )
                    )
                    if not in_rep_scope:
                        raise HTTPException(403, "该门店不在当前账号授权负责范围内")
                resolved_filters = replace(resolved_filters, store_key=clean_skey)
            try:
                return query_attribution(
                    session,
                    viewer,
                    resolved_filters,
                    current_start=current_start.isoformat() if current_start else None,
                    current_end=current_end.isoformat() if current_end else None,
                    baseline_start=baseline_start.isoformat() if baseline_start else None,
                    baseline_end=baseline_end.isoformat() if baseline_end else None,
                )
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None

    @router.post("/api/workbench/advisor/chat", response_model=AdvisorChatResponse)
    def api_advisor_chat(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        f: FilterDep,
        body: AdvisorChatRequest,
        demo: int = 0,
    ) -> AdvisorChatResponse:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="啄客AI 参谋问答")
        require_same_origin(request, require_csrf_header=True)
        # 演示模式下允许通过 role_lens 或 demo_role_focus 切换体验岗位；
        # 正式企业模式下仅 boss/admin 可单向向下切换角色视角，非老板岗位切换一律 403
        if viewer.is_demo:
            req_demo_role = body.role_lens or body.demo_role_focus
            lens_switched = bool(req_demo_role and req_demo_role != viewer.role)
            eff_viewer = replace(viewer, role=req_demo_role) if req_demo_role else viewer
            rls_role = (
                viewer.role if (lens_switched and eff_viewer.role == "sales") else eff_viewer.role
            )
        else:
            try:
                eff_lens, lens_switched = resolve_effective_role_lens(viewer.role, body.role_lens)
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            eff_viewer = replace(viewer, role=eff_lens) if lens_switched else viewer
            rls_role = viewer.role

        client_ip = request.client.host if request.client else "unknown"
        t0 = time.monotonic()
        # B2.1：纯假设/虚构或明示「不查询真实账本」题在进库前直接确定性处理，
        # 零数据库账本读取、零日期/实体误拦截、零外部模型扣费。
        if _advisor_router.is_fictional_no_ledger_request(body.message):
            response.headers["Cache-Control"] = "no-store"
            return build_fictional_no_ledger_response(body.message, eff_viewer.role)
        req_now_ts = time.time()
        pre_turn_age_sec = _advisor_router.compute_turn_age_seconds(
            body.prev_turn_ts, now_ts=req_now_ts
        )
        pre_turn = _advisor_router.preprocess_advisor_turn(
            body.message,
            prev_intent=body.prev_intent,
            prev_turn_age_seconds=pre_turn_age_sec,
            explicit_intent=body.intent,
        )
        channel = body.advisor_channel
        utt_directives = _advisor_router.evaluate_utterance_channel_directives(body.message)
        has_fresh_prev_scope = bool(
            body.prev_scope is not None
            and pre_turn_age_sec is not None
            and 0.0 <= float(pre_turn_age_sec) <= 600.0
        )
        explicit_restriction_reset = _advisor_router.is_explicit_restriction_reset_utterance(
            body.message
        )
        prev_has_restriction = bool(
            body.prev_scope is not None
            and (
                body.prev_scope.forbid_remote
                or body.prev_scope.forbid_paid
                or body.prev_scope.forbid_polish
            )
        )
        inherit_prev_restrictions = bool(
            has_fresh_prev_scope
            and not explicit_restriction_reset
            and (
                prev_has_restriction
                or pre_turn.inherited_context
                or _advisor_router.is_continuation_utterance(body.message)
                or body.forbid_remote
                or body.forbid_paid
                or body.forbid_polish
            )
        )
        inh_scope = body.prev_scope if inherit_prev_restrictions else None
        sticky_forbid_remote = bool(
            body.forbid_remote
            or utt_directives.forbid_remote
            or (inh_scope is not None and inh_scope.forbid_remote)
        )
        sticky_forbid_paid = bool(
            sticky_forbid_remote
            or body.forbid_paid
            or utt_directives.forbid_paid
            or (inh_scope is not None and inh_scope.forbid_paid)
        )
        sticky_forbid_polish = bool(
            sticky_forbid_remote
            or sticky_forbid_paid
            or body.forbid_polish
            or utt_directives.forbid_polish
            or utt_directives.forbid_analysis
            or (inh_scope is not None and inh_scope.forbid_polish)
        )
        turn_forbid_remote = bool(channel == "local" or sticky_forbid_remote)
        turn_forbid_paid = bool(turn_forbid_remote or sticky_forbid_paid)
        turn_forbid_polish = bool(
            turn_forbid_remote or turn_forbid_paid or channel == "local" or sticky_forbid_polish
        )
        # 通道授权隔离：仅 auto 且非切视角/演示/只读/业务员/禁外发允许系统 Gateway 润色；
        # 显式 local/byok/cloud_standard/cloud_expert 或切视角预演绝不暗换系统 Gateway。
        eff_allow_polish = (
            body.allow_llm_polish
            and channel == "auto"
            and not turn_forbid_polish
            and not eff_viewer.is_demo
            and not eff_viewer.read_only_token
            and eff_viewer.auth_method != "api_token"
            and eff_viewer.role != "sales"
            and not lens_switched
        )
        eff_explicit_intent = (
            "help"
            if pre_turn.is_chitchat_or_empty
            else (
                body.intent
                if body.intent
                else (
                    pre_turn.effective_intent if pre_turn.effective_intent != "overview" else None
                )
            )
        )
        try:
            with advisor_request_slot(eff_viewer.tenant_id, eff_viewer.user_id, client_ip):
                with rls_session(
                    eff_viewer.tenant_id,
                    eff_viewer.user_id,
                    rls_role,
                    engine=app_engine(),
                    read_only=True,
                    statement_timeout_ms=ADVISOR_STATEMENT_TIMEOUT_MS,
                ) as session:
                    resolved = _resolve_from_query(session, eff_viewer, f)
                    resolved, previous_store, clarification = _advisor_question_scope(
                        session, eff_viewer, resolved, body, pre_turn
                    )
                    if clarification:
                        response.headers["Cache-Control"] = "no-store"
                        return AdvisorChatResponse(
                            intent=pre_turn.effective_intent,
                            intent_label="请确认查询条件",
                            role=eff_viewer.role,
                            role_label=_ROLE_LABELS.get(eff_viewer.role, ""),
                            reply=clarification,
                            engine_mode="deterministic",
                            route_decision="local_free",
                        )
                    draft, polish_ctx = build_advisor_draft(
                        session,
                        eff_viewer,
                        resolved,
                        message=body.message,
                        explicit_intent=eff_explicit_intent,
                        previous_store=previous_store,
                        period_resolved=True,
                        config_dir=config_dir,
                        allow_llm_polish=eff_allow_polish,
                        lens_switched=lens_switched,
                        authenticated_role=viewer.role,
                        credit_limit_cents=body.credit_limit_cents,
                        advisor_channel=channel,
                    )
                    if draft.query_scope is not None and (
                        sticky_forbid_remote or sticky_forbid_paid or sticky_forbid_polish
                    ):
                        draft = draft.model_copy(
                            update={
                                "query_scope": draft.query_scope.model_copy(
                                    update={
                                        "forbid_remote": sticky_forbid_remote,
                                        "forbid_paid": sticky_forbid_paid,
                                        "forbid_polish": sticky_forbid_polish,
                                    }
                                )
                            }
                        )
                    if pre_turn.is_chitchat_or_empty:
                        draft = draft.model_copy(update={"route_decision": "local_free"})
                # 二段式零占连接：关闭只读事务后按通道分发至智能路由 / 云端专家 / BYOK / 本地润色
                has_signal = bool(_cloud_advisor.cloud_signal_metrics(draft))
                if not has_signal:
                    notice = (
                        " · 没有可供外部分析的同口径指标，保留本机结果，未发起外部请求。"
                        if (
                            channel in {"cloud_standard", "cloud_expert", "byok"}
                            and not turn_forbid_remote
                            and not turn_forbid_paid
                        )
                        else ""
                    )
                    draft = draft.model_copy(
                        update={
                            "route_decision": "local_free",
                            "disclosure": draft.disclosure + notice,
                        }
                    )
                handled_external = False
                if (
                    not turn_forbid_remote
                    and not turn_forbid_paid
                    and (
                        channel in {"auto", "cloud_standard", "cloud_expert", "byok"}
                        or (body.trigger_source == "user_confirmed" and channel != "local")
                    )
                    and not eff_viewer.is_demo
                    and not eff_viewer.read_only_token
                    and eff_viewer.auth_method == "session"
                    and not lens_switched
                    and eff_viewer.role != "sales"
                    and draft.engine_mode != "permission_denied"
                ):
                    with http_readonly_rls_session(
                        eff_viewer.tenant_id, eff_viewer.user_id, rls_role, engine=app_engine()
                    ) as cfg_sess:
                        adv_cfg = _cloud_advisor.load_cloud_advisor_config(
                            cfg_sess, eff_viewer.tenant_id
                        )
                        cached_wallet_init = _cloud_advisor.get_cached_wallet_metadata(
                            eff_viewer.tenant_id
                        )
                        policy_init = _cloud_advisor.resolve_live_billing_policy(
                            cached_wallet_init, adv_cfg
                        )
                        daily_used = _cloud_advisor.get_user_daily_credits_used(
                            cfg_sess,
                            eff_viewer.tenant_id,
                            eff_viewer.user_id,
                            std_tariff=int(policy_init["standard"]),
                            exp_tariff=int(policy_init["expert"]),
                        )
                        data_import_epoch = _cloud_advisor.get_data_import_epoch(
                            cfg_sess, eff_viewer.tenant_id
                        )

                    want_byok = body.trigger_source != "user_confirmed" and (
                        channel == "byok"
                        or (
                            channel == "auto" and not adv_cfg.cloud_enabled and adv_cfg.byok_enabled
                        )
                    )
                    want_cloud = (
                        body.trigger_source == "user_confirmed"
                        or channel in {"cloud_standard", "cloud_expert"}
                        or (channel == "auto" and adv_cfg.cloud_enabled)
                    )

                    raw_client_build = str(request.headers.get(COCKPIT_BUILD_HEADER) or "").strip()
                    if (want_cloud or want_byok) and not is_cockpit_build_current(
                        raw_client_build or None
                    ):
                        expected_build = get_cockpit_build_hash()
                        response.headers[COCKPIT_ASSETS_STALE_HEADER] = "1"
                        response.headers[COCKPIT_BUILD_EXPECTED_HEADER] = expected_build
                        stale_msg = (
                            "检测到浏览器缓存了旧版页面，已自动切回本机直查，"
                            "请刷新页面后继续使用外部模型与云端专家服务。"
                        )
                        result = draft.model_copy(
                            update={
                                "route_decision": "local_free",
                                "cloud_cta": {
                                    "kind": "client_assets_stale",
                                    "expected_build": expected_build,
                                    "message": stale_msg,
                                },
                                "disclosure": (
                                    draft.disclosure
                                    + " · 检测到旧版缓存页面，已切回本机直查，请刷新页面"
                                ).strip(" ·"),
                            }
                        )
                        handled_external = True
                    elif want_cloud:
                        if pre_turn.is_chitchat_or_empty:
                            result = draft.model_copy(update={"route_decision": "local_free"})
                            handled_external = True
                        elif not has_signal:
                            result = draft
                            _, code, msg = _cloud_advisor.evaluate_cloud_advisor_eligibility(
                                viewer=eff_viewer,
                                authenticated_role=viewer.role,
                                lens_switched=lens_switched,
                                cfg=adv_cfg,
                                mode="standard",
                                daily_used=daily_used,
                                intent=draft.intent,
                                config_dir=config_dir,
                            )
                            if code == "local_only_intent_blocked":
                                result = draft.model_copy(
                                    update={
                                        "cloud_cta": {"kind": code, "message": msg},
                                        "disclosure": draft.disclosure + " · " + msg,
                                    }
                                )
                            handled_external = True
                        else:
                            cached_wallet = _cloud_advisor.get_cached_wallet_metadata(
                                eff_viewer.tenant_id
                            )
                            policy = _cloud_advisor.resolve_live_billing_policy(
                                cached_wallet, adv_cfg
                            )
                            std_price = int(policy["standard"])
                            exp_price = int(policy["expert"])
                            eco_price = int(policy["economy"])
                            daily_auto_std_cap = int(policy["per_user_daily_auto_standard_cap"])
                            cfg_version = int(policy["config_version"])
                            content_epoch = str(policy["cloud_content_epoch"])
                            caps = dict(policy["capabilities"])
                            proto_ver = "2" if caps.get("protocol_v2") else "1"

                            filters_sig = (
                                f"{resolved.dim_key or ''}|{resolved.dim_node or ''}|"
                                f"{resolved.dimension_as_of}|{resolved.warehouse or ''}|"
                                f"{resolved.sku or ''}|{resolved.category or ''}|"
                                f"{resolved.store_key or ''}"
                            )
                            data_scope_hash = hashlib.sha256(
                                (
                                    f"{eff_viewer.role}|{viewer.role}|{int(lens_switched)}|"
                                    f"{resolved.period_start}|{resolved.period_end}|"
                                    f"{resolved.as_of_date}|{filters_sig}"
                                ).encode("utf-8")
                            ).hexdigest()[:32]
                            eff_followup_focus = _cloud_advisor.infer_followup_focus(
                                body.message, body.followup_focus
                            )
                            question_focus = _cloud_advisor.compute_question_focus_signature(
                                body.message, draft.intent, eff_followup_focus
                            )
                            signal_hash = _cloud_advisor.compute_canonical_signal_hash(
                                local_draft=draft,
                                period_start=str(resolved.period_start or ""),
                                period_end=str(resolved.period_end or ""),
                                as_of_date=str(resolved.as_of_date or ""),
                                filters_sig=filters_sig,
                                prev_intent=str(body.prev_intent or ""),
                                followup_focus=eff_followup_focus,
                                question_focus=question_focus,
                            )
                            prev_turn_age_sec = pre_turn_age_sec

                            def _tier_affordable(price: int) -> bool:
                                cap_tot = int(adv_cfg.per_user_daily_credit_cap or 0)
                                return cap_tot <= 0 or (daily_used + int(price)) <= cap_tot

                            def _make_confirm_cta(
                                *,
                                kind: str = "confirm_cloud_diagnosis",
                                reason: str = "",
                                message_text: str = "",
                                cv: int = cfg_version,
                                p_std: int = std_price,
                                p_exp: int = exp_price,
                                p_eco: int = eco_price,
                                include_expert: bool = True,
                            ) -> dict[str, Any]:
                                allow_std = _tier_affordable(p_std)
                                allow_exp = bool(include_expert and _tier_affordable(p_exp))
                                c_msg_id = f"msg_{secrets.token_hex(12)}"
                                std_tok = (
                                    _cloud_advisor.issue_confirm_token(
                                        tenant_id=eff_viewer.tenant_id,
                                        user_id=eff_viewer.user_id,
                                        principal_id=adv_cfg.principal_id,
                                        message_id=c_msg_id,
                                        signal_hash=signal_hash,
                                        config_version=cv,
                                        chosen_tier="standard",
                                        config_dir=config_dir,
                                    )
                                    if allow_std
                                    else ""
                                )
                                exp_tok = (
                                    _cloud_advisor.issue_confirm_token(
                                        tenant_id=eff_viewer.tenant_id,
                                        user_id=eff_viewer.user_id,
                                        principal_id=adv_cfg.principal_id,
                                        message_id=c_msg_id,
                                        signal_hash=signal_hash,
                                        config_version=cv,
                                        chosen_tier="expert",
                                        config_dir=config_dir,
                                    )
                                    if allow_exp
                                    else ""
                                )
                                default_msg = "检测到复杂经营归因，是否请新经销专家团深度会诊？"
                                return {
                                    "kind": kind,
                                    "reason": reason,
                                    "message": message_text or default_msg,
                                    "confirm_message_id": c_msg_id,
                                    "expected_config_version": cv,
                                    "tariffs": {
                                        "standard": p_std,
                                        "expert": p_exp,
                                        "economy": p_eco,
                                    },
                                    "expert_confirm_token": exp_tok,
                                    "standard_confirm_token": std_tok,
                                    "original_message": body.message,
                                    "original_intent": draft.intent or body.intent or "",
                                    "original_prev_intent": body.prev_intent or "",
                                    "original_prev_turn_ts": body.prev_turn_ts,
                                    "original_followup_focus": eff_followup_focus,
                                }

                            def _handle_cloud_err(
                                c_exc: _cloud_advisor.CloudAdvisorError,
                                *,
                                silent_auto_standard: bool,
                                refund_auto_std: int = 0,
                                refund_admin_exp: int = 0,
                            ) -> AdvisorChatResponse:
                                if c_exc.code == "cloud_submit_timeout_unknown":
                                    # 提交请求已发出但响应超时或连接中断、受理与扣费状态未知：
                                    # 严禁自动重提、提前释放自动封顶占用或伪称已退款/未收费
                                    ex_meta = c_exc.extra if isinstance(c_exc.extra, dict) else {}
                                    amb_req = str(ex_meta.get("req_id") or "").strip()
                                    req_note = f"请求号 {amb_req}，" if amb_req else ""
                                    return draft.model_copy(
                                        update={
                                            "route_decision": "local_free",
                                            "disclosure": (
                                                draft.disclosure + " · 云端提交连接中断或响应超时，"
                                                "受理与费用状态待核"
                                                f"（{req_note}未重复提交，费用以账户明细为准），"
                                                "已先直出本机账本数字"
                                            ).strip(" ·"),
                                        }
                                    )
                                if refund_auto_std > 0 or refund_admin_exp > 0:
                                    with (
                                        contextlib.suppress(Exception),
                                        rls_session(
                                            eff_viewer.tenant_id,
                                            eff_viewer.user_id,
                                            rls_role,
                                            engine=app_engine(),
                                        ) as ref_sess,
                                    ):
                                        if refund_auto_std > 0:
                                            _cloud_advisor.refund_local_auto_standard_cap(
                                                ref_sess,
                                                tenant_id=eff_viewer.tenant_id,
                                                user_id=eff_viewer.user_id,
                                                credits_delta=refund_auto_std,
                                            )
                                        if refund_admin_exp > 0:
                                            _cloud_advisor.refund_local_admin_auto_expert_cap(
                                                ref_sess,
                                                tenant_id=eff_viewer.tenant_id,
                                                user_id=eff_viewer.user_id,
                                                credits_delta=refund_admin_exp,
                                            )
                                if c_exc.code == "tariff_changed":
                                    ex = c_exc.extra if isinstance(c_exc.extra, dict) else {}
                                    ex_cv = ex.get("config_version") or ex.get(
                                        "current_config_version"
                                    )
                                    ex_tariff = ex.get("tariff")
                                    fresh_wallet: dict[str, Any] | None = None
                                    if (
                                        isinstance(ex_cv, int)
                                        and not isinstance(ex_cv, bool)
                                        and ex_cv >= 1
                                        and isinstance(ex_tariff, dict)
                                        and ex_tariff
                                    ):
                                        fresh_wallet = {
                                            "config_version": int(ex_cv),
                                            "tariff": ex_tariff,
                                            "policy": ex.get("policy") or {},
                                            "cloud_content_epoch": ex.get("cloud_content_epoch")
                                            or content_epoch,
                                            "capabilities": caps,
                                        }
                                    else:
                                        fresh_wallet = _cloud_advisor.fetch_cloud_wallet(
                                            adv_cfg, config_dir=config_dir
                                        )
                                    if fresh_wallet is None:
                                        return draft.model_copy(
                                            update={
                                                "route_decision": "local_free",
                                                "disclosure": (
                                                    draft.disclosure
                                                    + " · 云端服务配置已更新，"
                                                    + "请刷新对话面板后重试"
                                                ).strip(" ·"),
                                            }
                                        )
                                    _cloud_advisor.cache_wallet_metadata_in_memory(
                                        eff_viewer.tenant_id, fresh_wallet
                                    )
                                    new_pol = _cloud_advisor.resolve_live_billing_policy(
                                        fresh_wallet, adv_cfg
                                    )
                                    new_cv = int(new_pol["config_version"])
                                    if viewer.role in {"boss", "admin"}:
                                        with (
                                            contextlib.suppress(Exception),
                                            rls_session(
                                                eff_viewer.tenant_id,
                                                eff_viewer.user_id,
                                                rls_role,
                                                engine=app_engine(),
                                            ) as sync_sess,
                                        ):
                                            _cloud_advisor.sync_cloud_wallet_metadata(
                                                sync_sess,
                                                tenant_id=eff_viewer.tenant_id,
                                                wallet=fresh_wallet,
                                            )
                                    n_std = int(new_pol["standard"])
                                    n_exp = int(new_pol["expert"])
                                    n_eco = int(new_pol["economy"])
                                    return draft.model_copy(
                                        update={
                                            "route_decision": "confirm_expert",
                                            "cloud_cta": _make_confirm_cta(
                                                kind="tariff_changed",
                                                reason="tariff_changed",
                                                message_text=(
                                                    "云端服务配置已更新，请重新确认专家档位后继续："
                                                ),
                                                cv=new_cv,
                                                p_std=n_std,
                                                p_exp=n_exp,
                                                p_eco=n_eco,
                                                include_expert=True,
                                            ),
                                            "disclosure": (
                                                draft.disclosure
                                                + " · 云端配置已更新，请重新确认后继续"
                                            ).strip(" ·"),
                                        }
                                    )
                                if c_exc.code == "team_expert_busy":
                                    if silent_auto_standard:
                                        return draft.model_copy(
                                            update={
                                                "route_decision": "local_free",
                                                "disclosure": (
                                                    draft.disclosure
                                                    + " · 云端通道繁忙，"
                                                    + "已直出本机账本数字"
                                                ).strip(" ·"),
                                            }
                                        )
                                    return draft.model_copy(
                                        update={
                                            "route_decision": "confirm_expert",
                                            "cloud_cta": _make_confirm_cta(
                                                kind="team_expert_busy",
                                                reason="team_expert_busy",
                                                message_text=(
                                                    "公司当前已有同事在使用专家团会诊，"
                                                    "可改请资深专家分析或先看本机数字："
                                                ),
                                                include_expert=False,
                                            ),
                                            "disclosure": (
                                                draft.disclosure
                                                + " · 公司已有专家团会诊进行中，可改请资深专家"
                                            ).strip(" ·"),
                                        }
                                    )
                                if c_exc.code == "credits_exhausted":
                                    return draft.model_copy(
                                        update={
                                            "route_decision": "local_free",
                                            "cloud_balance_credits": int(
                                                c_exc.extra.get("balance_credits") or 0
                                            ),
                                            "cloud_cta": (
                                                None
                                                if silent_auto_standard
                                                else {
                                                    "kind": "credits_exhausted",
                                                    "message": c_exc.message,
                                                    "byok_enabled": adv_cfg.byok_enabled,
                                                }
                                            ),
                                            "disclosure": (
                                                draft.disclosure + " · " + c_exc.message
                                            ).strip(" ·"),
                                        }
                                    )
                                return draft.model_copy(
                                    update={
                                        "route_decision": "local_free",
                                        "disclosure": (
                                            draft.disclosure
                                            + f" · 云端暂未就绪（{c_exc.message}），已直出本机"
                                        ).strip(" ·"),
                                    }
                                )

                            def _refund_reserved_caps(
                                *, refund_auto_std: int = 0, refund_admin_exp: int = 0
                            ) -> bool:
                                if refund_auto_std <= 0 and refund_admin_exp <= 0:
                                    return False
                                did_call = False
                                try:
                                    with rls_session(
                                        eff_viewer.tenant_id,
                                        eff_viewer.user_id,
                                        rls_role,
                                        engine=app_engine(),
                                    ) as ref_sess:
                                        if refund_auto_std > 0:
                                            _cloud_advisor.refund_local_auto_standard_cap(
                                                ref_sess,
                                                tenant_id=eff_viewer.tenant_id,
                                                user_id=eff_viewer.user_id,
                                                credits_delta=refund_auto_std,
                                            )
                                            did_call = True
                                        if refund_admin_exp > 0:
                                            _cloud_advisor.refund_local_admin_auto_expert_cap(
                                                ref_sess,
                                                tenant_id=eff_viewer.tenant_id,
                                                user_id=eff_viewer.user_id,
                                                credits_delta=refund_admin_exp,
                                            )
                                            did_call = True
                                    return did_call
                                except Exception:
                                    return False

                            def _handle_unexpected_cloud_err(
                                exc: Exception,
                                *,
                                refund_auto_std: int = 0,
                                refund_admin_exp: int = 0,
                            ) -> AdvisorChatResponse:
                                logger.warning(
                                    "云端专家参谋调用异常，已回退本机确定性草稿：%s",
                                    type(exc).__name__,
                                    exc_info=True,
                                )
                                refunded = _refund_reserved_caps(
                                    refund_auto_std=refund_auto_std,
                                    refund_admin_exp=refund_admin_exp,
                                )
                                hint = (
                                    "云端调用异常，已退回本机自动额度并直出本机账本数字"
                                    if refunded
                                    else "云端调用异常，已直出本机账本数字"
                                )
                                return draft.model_copy(
                                    update={
                                        "route_decision": "local_free",
                                        "disclosure": (
                                            f"{draft.disclosure} · {hint}（费用以账户明细为准）"
                                        ).strip(" ·"),
                                    }
                                )

                            def _lookup_cache_safe(
                                req_tier: Literal["standard", "expert"],
                            ) -> tuple[AdvisorChatResponse, Literal["standard", "expert"]] | None:
                                try:
                                    with http_readonly_rls_session(
                                        eff_viewer.tenant_id,
                                        eff_viewer.user_id,
                                        rls_role,
                                        engine=app_engine(),
                                    ) as cache_sess:
                                        return _cloud_advisor.lookup_cloud_advisor_cache(
                                            cache_sess,
                                            tenant_id=eff_viewer.tenant_id,
                                            user_id=eff_viewer.user_id,
                                            auth_method=eff_viewer.auth_method,
                                            data_scope_hash=data_scope_hash,
                                            waiver_flag=bool(adv_cfg.cloud_sensitive_signal_waiver),
                                            signal_hash=signal_hash,
                                            requested_tier=req_tier,
                                            cloud_content_epoch=content_epoch,
                                            data_import_epoch=data_import_epoch,
                                            viewer_role=eff_viewer.role,
                                            local_draft=draft,
                                        )
                                except Exception:
                                    return None

                            def _check_ambiguous_submit(
                                req_tier: Literal["standard", "expert"],
                            ) -> str | None:
                                mem_hit = _cloud_advisor.get_pending_ambiguous_cloud_submit(
                                    tenant_id=eff_viewer.tenant_id,
                                    user_id=eff_viewer.user_id,
                                    signal_hash=signal_hash,
                                    mode=req_tier,
                                )
                                if mem_hit:
                                    return mem_hit
                                try:
                                    with http_readonly_rls_session(
                                        eff_viewer.tenant_id,
                                        eff_viewer.user_id,
                                        rls_role,
                                        engine=app_engine(),
                                    ) as amb_sess:
                                        return _cloud_advisor.get_pending_ambiguous_cloud_submit(
                                            tenant_id=eff_viewer.tenant_id,
                                            user_id=eff_viewer.user_id,
                                            signal_hash=signal_hash,
                                            mode=req_tier,
                                            session=amb_sess,
                                        )
                                except Exception:
                                    return None

                            # ------ 分支 A：用户点击确认条发起（全路径凭证硬拦截） ------
                            if body.trigger_source == "user_confirmed":
                                chosen = body.chosen_tier
                                if (
                                    chosen not in ("standard", "expert")
                                    or body.expected_config_version is None
                                ):
                                    result = draft.model_copy(
                                        update={
                                            "route_decision": "local_free",
                                            "disclosure": (
                                                draft.disclosure
                                                + " · 缺少有效专家档位确认参数，已直出本机"
                                            ).strip(" ·"),
                                        }
                                    )
                                    handled_external = True
                                else:
                                    ok_elig, elig_code, elig_msg = (
                                        _cloud_advisor.evaluate_cloud_advisor_eligibility(
                                            viewer=eff_viewer,
                                            authenticated_role=viewer.role,
                                            lens_switched=lens_switched,
                                            cfg=adv_cfg,
                                            mode=chosen,
                                            daily_used=daily_used,
                                            intent=draft.intent,
                                            tariff_standard=std_price,
                                            tariff_expert=exp_price,
                                            config_dir=config_dir,
                                        )
                                    )
                                    if not ok_elig:
                                        result = draft.model_copy(
                                            update={
                                                "route_decision": "local_free",
                                                "cloud_cta": {
                                                    "kind": elig_code,
                                                    "message": elig_msg,
                                                },
                                                "disclosure": (
                                                    draft.disclosure + " · " + elig_msg
                                                ).strip(" ·"),
                                            }
                                        )
                                        handled_external = True
                                    else:
                                        # 严格先验凭证再查缓存，确保无合法凭证绝不走任何确认分支
                                        req_id = f"zkreq_{secrets.token_hex(16)}"
                                        if int(body.expected_config_version) != cfg_version:
                                            tok_ok, tok_reason = (
                                                False,
                                                "config_version_mismatch",
                                            )
                                        else:
                                            with rls_session(
                                                eff_viewer.tenant_id,
                                                eff_viewer.user_id,
                                                rls_role,
                                                engine=app_engine(),
                                            ) as tok_sess:
                                                tok_ok, tok_reason = (
                                                    _cloud_advisor.verify_and_consume_confirm_token(
                                                        tok_sess,
                                                        tenant_id=eff_viewer.tenant_id,
                                                        user_id=eff_viewer.user_id,
                                                        principal_id=adv_cfg.principal_id,
                                                        message_id=body.confirm_message_id or "",
                                                        signal_hash=signal_hash,
                                                        config_version=cfg_version,
                                                        chosen_tier=chosen,
                                                        token=body.confirm_token,
                                                        req_id=req_id,
                                                        config_dir=config_dir,
                                                    )
                                                )
                                        if not tok_ok:
                                            if tok_reason == "config_version_mismatch":
                                                result = draft.model_copy(
                                                    update={
                                                        "route_decision": "confirm_expert",
                                                        "cloud_cta": _make_confirm_cta(
                                                            kind="tariff_changed",
                                                            reason="tariff_changed",
                                                            message_text=(
                                                                "云端服务配置已更新，请重新确认专家档位后继续："
                                                            ),
                                                        ),
                                                        "disclosure": (
                                                            draft.disclosure
                                                            + " · 云端配置已更新，请重新确认后继续"
                                                        ).strip(" ·"),
                                                    }
                                                )
                                            else:
                                                result = draft.model_copy(
                                                    update={
                                                        "route_decision": "local_free",
                                                        "disclosure": (
                                                            draft.disclosure
                                                            + " · 确认凭证无效或已使用，"
                                                            + "已直出本机账本数字"
                                                        ).strip(" ·"),
                                                    }
                                                )
                                            handled_external = True
                                        else:
                                            cached_hit = _lookup_cache_safe(chosen)
                                            if cached_hit is not None:
                                                result = cached_hit[0]
                                                handled_external = True
                                            else:
                                                amb_hit = _check_ambiguous_submit(chosen)
                                                if amb_hit:
                                                    amb_txt = (
                                                        " · 上一笔同范围云端请求"
                                                        f"（请求号 {amb_hit}）"
                                                        "受理与费用状态待核，为防重复扣费暂未重复提交，"
                                                        "已先直出本机账本数字"
                                                    )
                                                    result = draft.model_copy(
                                                        update={
                                                            "route_decision": "local_free",
                                                            "disclosure": (
                                                                draft.disclosure + amb_txt
                                                            ).strip(" ·"),
                                                        }
                                                    )
                                                    handled_external = True
                                                else:
                                                    try:
                                                        need_c = (
                                                            exp_price
                                                            if chosen == "expert"
                                                            else std_price
                                                        )
                                                        cap_locked_ok = True
                                                        sub: dict[str, Any] = {}
                                                        with rls_session(
                                                            eff_viewer.tenant_id,
                                                            eff_viewer.user_id,
                                                            rls_role,
                                                            engine=app_engine(),
                                                        ) as job_sess:
                                                            ca_mod = _cloud_advisor
                                                            tot_cap = (
                                                                adv_cfg.per_user_daily_credit_cap
                                                            )
                                                            cap_locked_ok = _lock_daily_cap(
                                                                job_sess,
                                                                tenant_id=eff_viewer.tenant_id,
                                                                user_id=eff_viewer.user_id,
                                                                need_credits=need_c,
                                                                total_daily_cap=tot_cap,
                                                                std_tariff=std_price,
                                                                exp_tariff=exp_price,
                                                            )
                                                            if cap_locked_ok:
                                                                sub_fn = (
                                                                    ca_mod.submit_cloud_advisor_job
                                                                )
                                                                sub = sub_fn(
                                                                    job_sess,
                                                                    viewer=eff_viewer,
                                                                    cfg=adv_cfg,
                                                                    local_draft=draft,
                                                                    mode=chosen,
                                                                    config_dir=config_dir,
                                                                    req_id=req_id,
                                                                    protocol_version=proto_ver,
                                                                    expected_config_version=cfg_version,
                                                                    trigger_source="user_confirmed",
                                                                    client_js_build=raw_client_build,
                                                                    data_scope_hash=data_scope_hash,
                                                                    signal_hash=signal_hash,
                                                                    cloud_content_epoch=content_epoch,
                                                                    data_import_epoch=data_import_epoch,
                                                                    followup_focus=eff_followup_focus,
                                                                )
                                                        if not cap_locked_ok:
                                                            cap_ex_msg = (
                                                                "今日个人云端分析已达每日上限，"
                                                                "已自动切换本机台账直查"
                                                            )
                                                            cap_cta = {
                                                                "kind": "daily_cap_exceeded",
                                                                "message": cap_ex_msg,
                                                            }
                                                            result = draft.model_copy(
                                                                update={
                                                                    "route_decision": "local_free",
                                                                    "cloud_cta": cap_cta,
                                                                    "disclosure": (
                                                                        draft.disclosure
                                                                        + " · "
                                                                        + cap_ex_msg
                                                                    ).strip(" ·"),
                                                                }
                                                            )
                                                        else:
                                                            tier_tag = (
                                                                "专家团会诊"
                                                                if chosen == "expert"
                                                                else "资深专家分析"
                                                            )
                                                            trig_user = "user_confirmed"
                                                            pend_mode = "cloud_expert_pending"
                                                            c_jid = (
                                                                str(sub.get("cloud_job_id") or "")
                                                                or None
                                                            )
                                                            result = draft.model_copy(
                                                                update={
                                                                    "engine_mode": pend_mode,
                                                                    "cloud_job_id": c_jid,
                                                                    "cloud_job_token": sub[
                                                                        "job_token"
                                                                    ],
                                                                    "cloud_poll_after_ms": sub[
                                                                        "poll_after_ms"
                                                                    ],
                                                                    "cloud_actual_tier": chosen,
                                                                    "cloud_trigger_source": (
                                                                        trig_user
                                                                    ),
                                                                    "route_decision": trig_user,
                                                                    "disclosure": (
                                                                        draft.disclosure
                                                                        + f" · 已发起云端{tier_tag}"
                                                                        + "，稍候自动呈现"
                                                                    ).strip(" ·"),
                                                                }
                                                            )
                                                        handled_external = True
                                                    except (
                                                        _cloud_advisor.CloudAdvisorError
                                                    ) as c_exc:
                                                        result = _handle_cloud_err(
                                                            c_exc, silent_auto_standard=False
                                                        )
                                                        handled_external = True
                                                    except HTTPException:
                                                        raise
                                                    except Exception as exc:
                                                        result = _handle_unexpected_cloud_err(exc)
                                                        handled_external = True

                            # ---------- 分支 B：常态对话（确定性 6 步口语智能分流） ----------
                            else:
                                route_res = _advisor_router.route_advisor_message(
                                    body.message,
                                    intent=draft.intent,
                                    prev_intent=body.prev_intent,
                                    prev_turn_age_seconds=prev_turn_age_sec,
                                    cloud_sensitive_signal_waiver=adv_cfg.cloud_sensitive_signal_waiver,
                                    explicit_channel=channel,
                                    forbid_remote=turn_forbid_remote,
                                    forbid_paid=turn_forbid_paid,
                                )
                                # P0-1：若分流器升级或继承了目标意图，重算本机草稿与信号摘要
                                if (
                                    route_res.effective_intent
                                    and route_res.effective_intent != draft.intent
                                ):
                                    with http_readonly_rls_session(
                                        eff_viewer.tenant_id,
                                        eff_viewer.user_id,
                                        rls_role,
                                        engine=app_engine(),
                                    ) as upg_sess:
                                        draft, polish_ctx = build_advisor_draft(
                                            upg_sess,
                                            eff_viewer,
                                            resolved,
                                            message=body.message,
                                            explicit_intent=route_res.effective_intent,
                                            previous_store=previous_store,
                                            period_resolved=True,
                                            config_dir=config_dir,
                                            allow_llm_polish=eff_allow_polish,
                                            lens_switched=lens_switched,
                                            authenticated_role=viewer.role,
                                            credit_limit_cents=body.credit_limit_cents,
                                            advisor_channel=channel,
                                        )
                                    if draft.query_scope is not None and (
                                        turn_forbid_remote or turn_forbid_paid or turn_forbid_polish
                                    ):
                                        draft = draft.model_copy(
                                            update={
                                                "query_scope": draft.query_scope.model_copy(
                                                    update={
                                                        "forbid_remote": turn_forbid_remote,
                                                        "forbid_paid": turn_forbid_paid,
                                                        "forbid_polish": turn_forbid_polish,
                                                    }
                                                )
                                            }
                                        )
                                    has_signal = bool(_cloud_advisor.cloud_signal_metrics(draft))
                                    if not has_signal:
                                        result = draft.model_copy(
                                            update={"route_decision": "local_free"}
                                        )
                                        handled_external = True
                                    q_sig_fn = _cloud_advisor.compute_question_focus_signature
                                    question_focus = q_sig_fn(
                                        body.message, draft.intent, eff_followup_focus
                                    )
                                    signal_hash = _cloud_advisor.compute_canonical_signal_hash(
                                        local_draft=draft,
                                        period_start=str(resolved.period_start or ""),
                                        period_end=str(resolved.period_end or ""),
                                        as_of_date=str(resolved.as_of_date or ""),
                                        filters_sig=filters_sig,
                                        prev_intent=str(body.prev_intent or ""),
                                        followup_focus=eff_followup_focus,
                                        question_focus=question_focus,
                                    )
                                if handled_external:
                                    pass
                                elif route_res.decision == "local_free":
                                    if (
                                        route_res.reason == "local_only_intent_no_waiver"
                                        and channel in {"auto", "cloud_standard", "cloud_expert"}
                                    ):
                                        _, elig_code, elig_msg = (
                                            _cloud_advisor.evaluate_cloud_advisor_eligibility(
                                                viewer=eff_viewer,
                                                authenticated_role=viewer.role,
                                                lens_switched=lens_switched,
                                                cfg=adv_cfg,
                                                mode="standard",
                                                daily_used=daily_used,
                                                intent=draft.intent,
                                                tariff_standard=std_price,
                                                tariff_expert=exp_price,
                                                config_dir=config_dir,
                                            )
                                        )
                                        result = draft.model_copy(
                                            update={
                                                "route_decision": "local_free",
                                                "cloud_cta": {
                                                    "kind": elig_code,
                                                    "message": elig_msg,
                                                },
                                                "disclosure": (
                                                    draft.disclosure + " · " + elig_msg
                                                ).strip(" ·"),
                                            }
                                        )
                                    else:
                                        result = draft.model_copy(
                                            update={"route_decision": "local_free"}
                                        )
                                    handled_external = True
                                else:
                                    # P0 红线：仅 auto_standard 允许自动扣分；
                                    # confirm_expert 在 cloud_standard 下仍须确认条
                                    elig_mode: Literal["standard", "expert"] = (
                                        "standard"
                                        if (
                                            route_res.decision == "auto_standard"
                                            or channel == "cloud_standard"
                                        )
                                        else "expert"
                                    )
                                    ok_elig, elig_code, elig_msg = (
                                        _cloud_advisor.evaluate_cloud_advisor_eligibility(
                                            viewer=eff_viewer,
                                            authenticated_role=viewer.role,
                                            lens_switched=lens_switched,
                                            cfg=adv_cfg,
                                            mode=elig_mode,
                                            daily_used=daily_used,
                                            intent=draft.intent,
                                            tariff_standard=std_price,
                                            tariff_expert=exp_price,
                                            config_dir=config_dir,
                                        )
                                    )
                                    if not ok_elig:
                                        cta = (
                                            {"kind": elig_code, "message": elig_msg}
                                            if channel in {"cloud_standard", "cloud_expert"}
                                            else None
                                        )
                                        result = draft.model_copy(
                                            update={
                                                "route_decision": "local_free",
                                                "cloud_cta": cta,
                                                "disclosure": (
                                                    draft.disclosure + " · " + elig_msg
                                                ).strip(" ·")
                                                if cta
                                                else draft.disclosure,
                                            }
                                        )
                                        handled_external = True
                                    else:
                                        # 鉴权通过后先查本地 9 维缓存：命中 0 分秒回且绝不弹确认条
                                        cached_hit = _lookup_cache_safe(elig_mode)
                                        if cached_hit is not None:
                                            result = cached_hit[0]
                                            handled_external = True
                                        elif route_res.decision == "auto_standard":
                                            amb_auto = _check_ambiguous_submit("standard")
                                            if amb_auto:
                                                amb_auto_txt = (
                                                    f" · 上一笔同范围云端请求（请求号 {amb_auto}）"
                                                    "受理与费用状态待核，为防重复扣费暂未重复提交，"
                                                    "已先直出本机账本数字"
                                                )
                                                result = draft.model_copy(
                                                    update={
                                                        "route_decision": "local_free",
                                                        "disclosure": (
                                                            draft.disclosure + amb_auto_txt
                                                        ).strip(" ·"),
                                                    }
                                                )
                                                handled_external = True
                                                cap_ok = False
                                            else:
                                                # Step 5：本地 DB 事务原子校验当日自动标准封顶
                                                with rls_session(
                                                    eff_viewer.tenant_id,
                                                    eff_viewer.user_id,
                                                    rls_role,
                                                    engine=app_engine(),
                                                ) as cap_sess:
                                                    cap_ok, _after_auto = (
                                                        _cloud_advisor.try_reserve_local_auto_standard_cap(
                                                            cap_sess,
                                                            tenant_id=eff_viewer.tenant_id,
                                                            user_id=eff_viewer.user_id,
                                                            credits_delta=std_price,
                                                            daily_auto_cap=daily_auto_std_cap,
                                                            total_daily_cap=adv_cfg.per_user_daily_credit_cap,
                                                            std_tariff=std_price,
                                                            exp_tariff=exp_price,
                                                        )
                                                    )
                                                    if not cap_ok:
                                                        with contextlib.suppress(Exception):
                                                            ca_mod = _cloud_advisor
                                                            used_fn = (
                                                                ca_mod.get_user_daily_credits_used
                                                            )
                                                            daily_used = used_fn(
                                                                cap_sess,
                                                                eff_viewer.tenant_id,
                                                                eff_viewer.user_id,
                                                                std_tariff=std_price,
                                                                exp_tariff=exp_price,
                                                            )
                                            if handled_external:
                                                pass
                                            elif not cap_ok:
                                                if not _tier_affordable(std_price):
                                                    cap_msg = (
                                                        "今日个人云端分析已达每日上限，"
                                                        "已自动切换本机台账直查"
                                                    )
                                                    result = draft.model_copy(
                                                        update={
                                                            "route_decision": "local_free",
                                                            "cloud_cta": (
                                                                {
                                                                    "kind": "daily_cap_exceeded",
                                                                    "message": cap_msg,
                                                                }
                                                                if channel
                                                                in {
                                                                    "cloud_standard",
                                                                    "cloud_expert",
                                                                }
                                                                else None
                                                            ),
                                                            "disclosure": (
                                                                draft.disclosure + " · " + cap_msg
                                                            ).strip(" ·"),
                                                        }
                                                    )
                                                else:
                                                    result = draft.model_copy(
                                                        update={
                                                            "route_decision": "confirm_expert",
                                                            "cloud_cta": _make_confirm_cta(
                                                                kind="confirm_cloud_diagnosis",
                                                                reason="daily_auto_cap_reached",
                                                                message_text=(
                                                                    "今日自动云端分析已达每日上限，"
                                                                    "如需继续请手动选择专家档位："
                                                                ),
                                                            ),
                                                            "disclosure": (
                                                                draft.disclosure
                                                                + " · 今日自动分析上限已满，"
                                                                + "已直出本机账本数字"
                                                            ).strip(" ·"),
                                                        }
                                                    )
                                                handled_external = True
                                            else:
                                                try:
                                                    with rls_session(
                                                        eff_viewer.tenant_id,
                                                        eff_viewer.user_id,
                                                        rls_role,
                                                        engine=app_engine(),
                                                    ) as job_sess:
                                                        sub_fn = (
                                                            _cloud_advisor.submit_cloud_advisor_job
                                                        )
                                                        sub = sub_fn(
                                                            job_sess,
                                                            viewer=eff_viewer,
                                                            cfg=adv_cfg,
                                                            local_draft=draft,
                                                            mode="standard",
                                                            config_dir=config_dir,
                                                            protocol_version=proto_ver,
                                                            expected_config_version=cfg_version,
                                                            trigger_source="auto_standard_rule",
                                                            client_js_build=raw_client_build,
                                                            data_scope_hash=data_scope_hash,
                                                            signal_hash=signal_hash,
                                                            cloud_content_epoch=content_epoch,
                                                            data_import_epoch=data_import_epoch,
                                                            reserved_auto_standard_credits=std_price,
                                                            followup_focus=eff_followup_focus,
                                                        )
                                                    trig_auto = "auto_standard_rule"
                                                    result = draft.model_copy(
                                                        update={
                                                            "engine_mode": "cloud_expert_pending",
                                                            "cloud_job_id": str(
                                                                sub.get("cloud_job_id") or ""
                                                            )
                                                            or None,
                                                            "cloud_job_token": sub["job_token"],
                                                            "cloud_poll_after_ms": sub[
                                                                "poll_after_ms"
                                                            ],
                                                            "cloud_actual_tier": "standard",
                                                            "cloud_trigger_source": trig_auto,
                                                            "route_decision": "auto_standard",
                                                            "disclosure": (
                                                                draft.disclosure
                                                                + " · 资深专家研判中，稍候自动呈现"
                                                            ).strip(" ·"),
                                                        }
                                                    )
                                                    handled_external = True
                                                except _cloud_advisor.CloudAdvisorError as c_exc:
                                                    result = _handle_cloud_err(
                                                        c_exc,
                                                        silent_auto_standard=True,
                                                        refund_auto_std=std_price,
                                                    )
                                                    handled_external = True
                                                except HTTPException:
                                                    _refund_reserved_caps(refund_auto_std=std_price)
                                                    raise
                                                except Exception as exc:
                                                    result = _handle_unexpected_cloud_err(
                                                        exc, refund_auto_std=std_price
                                                    )
                                                    handled_external = True
                                        elif channel == "cloud_standard":
                                            amb_std_manual = _check_ambiguous_submit("standard")
                                            if amb_std_manual:
                                                amb_std_txt = (
                                                    " · 上一笔同范围云端请求"
                                                    f"（请求号 {amb_std_manual}）"
                                                    "受理与费用状态待核，为防重复扣费暂未重复提交，"
                                                    "已先直出本机账本数字"
                                                )
                                                result = draft.model_copy(
                                                    update={
                                                        "route_decision": "local_free",
                                                        "disclosure": (
                                                            draft.disclosure + amb_std_txt
                                                        ).strip(" ·"),
                                                    }
                                                )
                                            else:
                                                # 用户显式在“日常”模式下触发复杂问题或短追问：
                                                # 严禁静默扣分，仅签发标准档确认条供用户确认！
                                                result = draft.model_copy(
                                                    update={
                                                        "route_decision": "confirm_expert",
                                                        "cloud_cta": _make_confirm_cta(
                                                            kind="confirm_cloud_diagnosis",
                                                            reason=route_res.reason,
                                                            message_text=(
                                                                "是否请资深专家进行云端分析？"
                                                            ),
                                                            include_expert=False,
                                                        ),
                                                        "disclosure": (
                                                            draft.disclosure
                                                            + " · 已先直出本机账本数字，"
                                                            + "如需资深专家分析请点下方确认"
                                                        ).strip(" ·"),
                                                    }
                                                )
                                            handled_external = True
                                        else:
                                            # Step 6：专家深度（检查管理员专家免确认开关）
                                            amb_admin = _check_ambiguous_submit("expert")
                                            admin_auto_reserved = False
                                            if amb_admin:
                                                amb_adm_txt = (
                                                    f" · 上一笔同范围云端请求（请求号 {amb_admin}）"
                                                    "受理与费用状态待核，为防重复扣费暂未重复提交，"
                                                    "已先直出本机账本数字"
                                                )
                                                result = draft.model_copy(
                                                    update={
                                                        "route_decision": "local_free",
                                                        "disclosure": (
                                                            draft.disclosure + amb_adm_txt
                                                        ).strip(" ·"),
                                                    }
                                                )
                                                handled_external = True
                                            elif (
                                                adv_cfg.admin_auto_expert_enabled
                                                and viewer.role in {"boss", "admin"}
                                                and adv_cfg.admin_auto_expert_daily_cap > 0
                                            ):
                                                with rls_session(
                                                    eff_viewer.tenant_id,
                                                    eff_viewer.user_id,
                                                    rls_role,
                                                    engine=app_engine(),
                                                ) as a_sess:
                                                    ca = _cloud_advisor
                                                    admin_auto_reserved = bool(
                                                        ca.try_reserve_local_admin_auto_expert_cap(
                                                            a_sess,
                                                            tenant_id=eff_viewer.tenant_id,
                                                            user_id=eff_viewer.user_id,
                                                            credits_delta=exp_price,
                                                            admin_auto_cap=adv_cfg.admin_auto_expert_daily_cap,
                                                            total_daily_cap=adv_cfg.per_user_daily_credit_cap,
                                                            std_tariff=std_price,
                                                            exp_tariff=exp_price,
                                                        )
                                                    )
                                                    if not admin_auto_reserved:
                                                        with contextlib.suppress(Exception):
                                                            daily_used = (
                                                                ca.get_user_daily_credits_used(
                                                                    a_sess,
                                                                    eff_viewer.tenant_id,
                                                                    eff_viewer.user_id,
                                                                    std_tariff=std_price,
                                                                    exp_tariff=exp_price,
                                                                )
                                                            )
                                            if handled_external:
                                                pass
                                            elif admin_auto_reserved:
                                                req_id = f"zkreq_{secrets.token_hex(16)}"
                                                int_msg_id = f"auto_{secrets.token_hex(12)}"
                                                int_tok = _cloud_advisor.issue_confirm_token(
                                                    tenant_id=eff_viewer.tenant_id,
                                                    user_id=eff_viewer.user_id,
                                                    principal_id=adv_cfg.principal_id,
                                                    message_id=int_msg_id,
                                                    signal_hash=signal_hash,
                                                    config_version=cfg_version,
                                                    chosen_tier="expert",
                                                    config_dir=config_dir,
                                                )
                                                with rls_session(
                                                    eff_viewer.tenant_id,
                                                    eff_viewer.user_id,
                                                    rls_role,
                                                    engine=app_engine(),
                                                ) as tok_sess:
                                                    tok_ok, _ = (
                                                        _cloud_advisor.verify_and_consume_confirm_token(
                                                            tok_sess,
                                                            tenant_id=eff_viewer.tenant_id,
                                                            user_id=eff_viewer.user_id,
                                                            principal_id=adv_cfg.principal_id,
                                                            message_id=int_msg_id,
                                                            signal_hash=signal_hash,
                                                            config_version=cfg_version,
                                                            chosen_tier="expert",
                                                            token=int_tok,
                                                            req_id=req_id,
                                                            config_dir=config_dir,
                                                        )
                                                    )
                                                if not tok_ok:
                                                    with (
                                                        contextlib.suppress(Exception),
                                                        rls_session(
                                                            eff_viewer.tenant_id,
                                                            eff_viewer.user_id,
                                                            rls_role,
                                                            engine=app_engine(),
                                                        ) as ref_sess,
                                                    ):
                                                        _cloud_advisor.refund_local_admin_auto_expert_cap(
                                                            ref_sess,
                                                            tenant_id=eff_viewer.tenant_id,
                                                            user_id=eff_viewer.user_id,
                                                            credits_delta=exp_price,
                                                        )
                                                    result = draft.model_copy(
                                                        update={
                                                            "route_decision": "confirm_expert",
                                                            "cloud_cta": _make_confirm_cta(
                                                                reason=route_res.reason
                                                            ),
                                                        }
                                                    )
                                                    handled_external = True
                                                else:
                                                    try:
                                                        with rls_session(
                                                            eff_viewer.tenant_id,
                                                            eff_viewer.user_id,
                                                            rls_role,
                                                            engine=app_engine(),
                                                        ) as job_sess:
                                                            ca = _cloud_advisor
                                                            sub = ca.submit_cloud_advisor_job(
                                                                job_sess,
                                                                viewer=eff_viewer,
                                                                cfg=adv_cfg,
                                                                local_draft=draft,
                                                                mode="expert",
                                                                config_dir=config_dir,
                                                                req_id=req_id,
                                                                protocol_version=proto_ver,
                                                                expected_config_version=cfg_version,
                                                                trigger_source="admin_auto_expert",
                                                                client_js_build=raw_client_build,
                                                                data_scope_hash=data_scope_hash,
                                                                signal_hash=signal_hash,
                                                                cloud_content_epoch=content_epoch,
                                                                data_import_epoch=data_import_epoch,
                                                                reserved_admin_auto_expert_credits=exp_price,
                                                                followup_focus=eff_followup_focus,
                                                            )
                                                        trig_admin = "admin_auto_expert"
                                                        eng_pend = "cloud_expert_pending"
                                                        result = draft.model_copy(
                                                            update={
                                                                "engine_mode": eng_pend,
                                                                "cloud_job_id": str(
                                                                    sub.get("cloud_job_id") or ""
                                                                )
                                                                or None,
                                                                "cloud_job_token": sub["job_token"],
                                                                "cloud_poll_after_ms": sub[
                                                                    "poll_after_ms"
                                                                ],
                                                                "cloud_actual_tier": "expert",
                                                                "cloud_trigger_source": trig_admin,
                                                                "route_decision": trig_admin,
                                                                "disclosure": (
                                                                    draft.disclosure
                                                                    + " · 专家团会诊中，稍候呈现"
                                                                ).strip(" ·"),
                                                            }
                                                        )
                                                        handled_external = True
                                                    except (
                                                        _cloud_advisor.CloudAdvisorError
                                                    ) as c_exc:
                                                        result = _handle_cloud_err(
                                                            c_exc,
                                                            silent_auto_standard=False,
                                                            refund_admin_exp=exp_price,
                                                        )
                                                        handled_external = True
                                                    except HTTPException:
                                                        _refund_reserved_caps(
                                                            refund_admin_exp=exp_price
                                                        )
                                                        raise
                                                    except Exception as exc:
                                                        result = _handle_unexpected_cloud_err(
                                                            exc, refund_admin_exp=exp_price
                                                        )
                                                        handled_external = True
                                            else:
                                                # 默认零静默扣 50 分：先出本机数 + 确认条
                                                result = draft.model_copy(
                                                    update={
                                                        "route_decision": "confirm_expert",
                                                        "cloud_cta": _make_confirm_cta(
                                                            reason=route_res.reason
                                                        ),
                                                        "disclosure": (
                                                            draft.disclosure
                                                            + " · 已先直出本机账本数字，"
                                                            + "如需专家团会诊请点下方确认"
                                                        ).strip(" ·"),
                                                    }
                                                )
                                                handled_external = True
                    elif want_byok and has_signal and not pre_turn.is_chitchat_or_empty:
                        byok_skip = bool(turn_forbid_remote or turn_forbid_paid)
                        if not byok_skip and channel == "auto":
                            byok_route = _advisor_router.route_advisor_message(
                                body.message,
                                intent=draft.intent,
                                prev_intent=body.prev_intent,
                                prev_turn_age_seconds=pre_turn_age_sec,
                                cloud_sensitive_signal_waiver=adv_cfg.cloud_sensitive_signal_waiver,
                                explicit_channel=channel,
                                forbid_remote=turn_forbid_remote,
                                forbid_paid=turn_forbid_paid,
                            )
                            if byok_route.decision == "local_free":
                                byok_skip = True
                        if byok_skip:
                            result = draft.model_copy(update={"route_decision": "local_free"})
                        else:
                            result = _cloud_advisor.run_byok_advisor_reply(
                                viewer=eff_viewer,
                                authenticated_role=viewer.role,
                                lens_switched=lens_switched,
                                cfg=adv_cfg,
                                local_draft=draft,
                                intent=draft.intent,
                                config_dir=config_dir,
                            )
                        handled_external = True

                if not handled_external:
                    if (
                        lens_switched
                        and channel in {"byok", "cloud_standard", "cloud_expert"}
                        and not turn_forbid_remote
                        and not turn_forbid_paid
                        and not pre_turn.is_chitchat_or_empty
                        and draft.engine_mode != "permission_denied"
                        and has_signal
                    ):
                        ch_zh = "自配大模型" if channel == "byok" else "云端专家"
                        result = draft.model_copy(
                            update={
                                "route_decision": "local_free",
                                "disclosure": (
                                    f"{draft.disclosure} · 切换视角预演模式下暂不调用{ch_zh}，"
                                    "已直出本机确定性结论"
                                ).strip(" ·"),
                            }
                        )
                    elif (
                        not eff_allow_polish
                        or pre_turn.is_chitchat_or_empty
                        or (not has_signal and channel != "local")
                    ):
                        result = (
                            draft.model_copy(update={"route_decision": "local_free"})
                            if (turn_forbid_remote or turn_forbid_paid or channel == "local")
                            else draft
                        )
                    else:
                        remaining = ADVISOR_TOTAL_DEADLINE_SECONDS - (time.monotonic() - t0)
                        result = maybe_polish_advisor_reply(
                            draft,
                            polish_ctx,
                            timeout_seconds=remaining,
                            authenticated_role=viewer.role,
                        )
                if result.query_scope is not None and (
                    sticky_forbid_remote or sticky_forbid_paid or sticky_forbid_polish
                ):
                    result = result.model_copy(
                        update={
                            "query_scope": result.query_scope.model_copy(
                                update={
                                    "forbid_remote": sticky_forbid_remote,
                                    "forbid_paid": sticky_forbid_paid,
                                    "forbid_polish": sticky_forbid_polish,
                                }
                            )
                        }
                    )
                # 四层增长诊断在正式非只读会话下写入不可变快照，供一线直接在对话框一键三态反馈
                if (
                    polish_ctx.diagnosis_snapshot_candidate is not None
                    and not eff_viewer.is_demo
                    and not eff_viewer.read_only_token
                ):
                    primary_rep, snap_obs_date = polish_ctx.diagnosis_snapshot_candidate
                    with rls_session(
                        eff_viewer.tenant_id,
                        eff_viewer.user_id,
                        rls_role,
                        engine=app_engine(),
                    ) as write_sess:
                        snap_meta = record_diagnosis_snapshot_db(
                            write_sess,
                            eff_viewer.tenant_id,
                            primary_rep,
                            observation_date=snap_obs_date,
                            created_by=eff_viewer.user_id,
                            created_by_role=eff_viewer.role,
                        )
                    result = result.model_copy(
                        update={
                            "diagnosis_snapshot_id": str(snap_meta["snapshot_id"]),
                            "diagnosis_skill_id": str(snap_meta["skill_id"]),
                            "diagnosis_as_of_date": snap_obs_date.isoformat(),
                        }
                    )
                result = finalize_advisor_response_for_delivery(
                    result,
                    viewer_role=viewer.role,
                    effective_role=eff_viewer.role,
                    skip_text_scan=(
                        result.engine_mode == "permission_denied"
                        or (result.engine_mode == "deterministic" and draft.intent == "help")
                    ),
                    authoritative_company_rules=getattr(
                        draft, "_authoritative_company_rules", None
                    ),
                    fallback_draft=draft,
                )
        except AdvisorRateLimitError as exc:
            raise HTTPException(
                429,
                str(exc),
                headers={"Retry-After": str(exc.retry_after_seconds)},
            ) from None
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except OperationalError as exc:
            msg = str(exc).lower()
            if "statement timeout" in msg or "canceling statement" in msg or "querycanceled" in msg:
                raise HTTPException(504, "参谋查询超时，请缩小时间区间后重试") from None
            raise
        response.headers["Cache-Control"] = "no-store"
        return result

    # ==========================================================================
    # 啄客AI 云端专家智囊团与客户自配模型（BYOK）专用接口（仅对话窗口登录态可见）
    # ==========================================================================

    @router.get("/api/workbench/advisor/cloud/status")
    def api_advisor_cloud_status(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        demo: int = 0,
        role_lens: str | None = None,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="云端专家参谋状态")
        lens_switched = False
        eff_viewer = viewer
        if not viewer.is_demo and role_lens:
            try:
                eff_lens, lens_switched = resolve_effective_role_lens(viewer.role, role_lens)
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            if lens_switched:
                eff_viewer = replace(viewer, role=eff_lens)
        response.headers["Cache-Control"] = "no-store"
        expected_build = get_cockpit_build_hash()
        raw_client_build = request.headers.get(COCKPIT_BUILD_HEADER)
        if (raw_client_build is not None or request.headers.get("X-SMB-CSRF") == "1") and (
            not is_cockpit_build_current(raw_client_build)
        ):
            response.headers[COCKPIT_ASSETS_STALE_HEADER] = "1"
            response.headers[COCKPIT_BUILD_EXPECTED_HEADER] = expected_build
        if (
            viewer.is_demo
            or eff_viewer.role == "sales"
            or lens_switched
            or viewer.auth_method != "session"
        ):
            promo = _cloud_advisor.load_advisor_channel_promo(
                manifest_url="", tenant_id=viewer.tenant_id, config_dir=config_dir
            )
            return {
                "eligible_for_cloud": False,
                "can_manage": False,
                "cloud_enabled": False,
                "activated": False,
                "byok_enabled": False,
                "cockpit_build": expected_build,
                "tariffs": _cloud_advisor.resolve_live_tariffs(None),
                "promo": promo,
                "byok_providers": _cloud_advisor.ALLOWED_BYOK_PROVIDERS,
            }
        promo = _cloud_advisor.load_advisor_channel_promo(
            tenant_id=viewer.tenant_id, config_dir=config_dir
        )
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            cfg = _cloud_advisor.load_cloud_advisor_config(session, viewer.tenant_id)
            daily_used = _cloud_advisor.get_user_daily_credits_used(
                session, viewer.tenant_id, viewer.user_id
            )
            daily_detail = {
                "credits_used": daily_used,
                "auto_standard_credits_used": 0,
                "admin_auto_expert_credits_used": 0,
            }
            with contextlib.suppress(Exception):
                daily_detail = _cloud_advisor.get_user_daily_usage_detail(
                    session, viewer.tenant_id, viewer.user_id
                )
        wallet_from_cache = True
        wallet = _cloud_advisor.get_cached_wallet_metadata(viewer.tenant_id, max_age_seconds=30.0)
        if wallet is None:
            wallet_from_cache = False
            wallet = _cloud_advisor.fetch_cloud_wallet(cfg, config_dir=config_dir, timeout=2.5)
        can_manage = viewer.role in {"boss", "admin"} and not viewer.read_only_token
        if wallet is not None and not wallet_from_cache:
            _cloud_advisor.cache_wallet_metadata_in_memory(viewer.tenant_id, wallet)
            if can_manage:
                with (
                    contextlib.suppress(Exception),
                    rls_session(
                        viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
                    ) as sync_sess,
                ):
                    _cloud_advisor.sync_cloud_wallet_metadata(
                        sync_sess, tenant_id=viewer.tenant_id, wallet=wallet
                    )
        billing_policy = _cloud_advisor.resolve_live_billing_policy(wallet, cfg)
        byok_key = ""
        byok_secret_error = ""
        try:
            byok_key = _cloud_advisor.read_tenant_byok_secret(
                viewer.tenant_id, config_dir=config_dir
            )
        except _cloud_advisor.CloudAdvisorError as exc:
            byok_secret_error = exc.message if can_manage else ""
        return {
            "eligible_for_cloud": viewer.role in cfg.allowed_roles and not viewer.read_only_token,
            "can_manage": can_manage,
            "cloud_enabled": cfg.cloud_enabled,
            "activated": bool(cfg.instance_id and cfg.activated_at),
            "cockpit_build": expected_build,
            "tariffs": _cloud_advisor.resolve_live_tariffs(wallet, cfg),
            "billing_policy": billing_policy,
            "cloud_base_url": cfg.cloud_base_url or promo.get("cloud_base_url", ""),
            "cloud_url_status": (
                "configured"
                if cfg.cloud_base_url
                else str(promo.get("manifest_status") or "unconfigured")
            ),
            "cloud_url_hint": "" if cfg.cloud_base_url else str(promo.get("manifest_hint") or ""),
            "privacy_tier": cfg.privacy_tier,
            "cloud_sensitive_signal_waiver": cfg.cloud_sensitive_signal_waiver,
            "allowed_roles": list(cfg.allowed_roles),
            "per_user_daily_credit_cap": cfg.per_user_daily_credit_cap,
            "daily_credits_used": daily_used,
            "daily_usage_detail": daily_detail,
            "admin_auto_expert_enabled": cfg.admin_auto_expert_enabled,
            "admin_auto_expert_daily_cap": cfg.admin_auto_expert_daily_cap,
            "wallet": wallet,
            "byok_enabled": cfg.byok_enabled,
            "byok_provider": cfg.byok_provider,
            "byok_base_url": cfg.byok_base_url,
            "byok_model": cfg.byok_model,
            "byok_has_api_key": bool(byok_key),
            "byok_secret_error": byok_secret_error,
            "byok_allow_local_ollama": cfg.byok_allow_local_ollama,
            "promo": promo,
            "byok_providers": _cloud_advisor.ALLOWED_BYOK_PROVIDERS,
        }

    @router.get("/api/workbench/advisor/cloud/jobs-recent")
    def api_advisor_cloud_recent_jobs(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        demo: int = 0,
        role_lens: str | None = None,
        cursor: str | None = Query(default=None, max_length=256),
        limit: int = Query(default=5, ge=1, le=20),
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        response.headers["Cache-Control"] = "no-store"
        lens_switched = False
        eff_viewer = viewer
        if not viewer.is_demo and role_lens:
            try:
                eff_lens, lens_switched = resolve_effective_role_lens(viewer.role, role_lens)
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            if lens_switched:
                eff_viewer = replace(viewer, role=eff_lens)
        if (
            viewer.is_demo
            or viewer.auth_method != "session"
            or viewer.read_only_token
            or eff_viewer.role == "sales"
            or lens_switched
        ):
            return {"items": [], "has_more": False, "next_cursor": None}
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            cfg = _cloud_advisor.load_cloud_advisor_config(session, viewer.tenant_id)
            return _cloud_advisor.list_recoverable_cloud_advisor_jobs(
                session,
                viewer=eff_viewer,
                cfg=cfg,
                config_dir=config_dir,
                cursor=cursor,
                limit=limit,
            )

    @router.get("/api/workbench/advisor/cloud/jobs/{job_token}")
    def api_advisor_cloud_poll_job(
        job_token: str,
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        demo: int = 0,
        role_lens: str | None = None,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer)
        lens_switched = False
        eff_viewer = viewer
        if role_lens:
            try:
                eff_lens, lens_switched = resolve_effective_role_lens(viewer.role, role_lens)
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            if lens_switched:
                eff_viewer = replace(viewer, role=eff_lens)
        if viewer.auth_method != "session" or viewer.read_only_token or viewer.role == "sales":
            raise HTTPException(404, "任务不存在")
        if lens_switched or eff_viewer.role == "sales":
            raise HTTPException(403, "当前处于受限角色视角，已暂停取回更高权限的云端专家任务")
        response.headers["Cache-Control"] = "no-store"
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            cfg = _cloud_advisor.load_cloud_advisor_config(session, viewer.tenant_id)
            try:
                res = _cloud_advisor.poll_cloud_advisor_job(
                    session,
                    viewer=eff_viewer,
                    cfg=cfg,
                    job_token=job_token,
                    config_dir=config_dir,
                    defer_post_commit_ack=True,
                )
            except _cloud_advisor.CloudAdvisorError as exc:
                raise HTTPException(exc.status_code, exc.message) from None
        # 步骤 ② 的明文持久化已在 rls_session 退出时彻底 COMMIT；此后无锁执行 ③ 发 ACK → ④ 擦除私钥
        post_ack = res.pop("_post_commit_ack", None)
        if isinstance(post_ack, dict) and post_ack.get("cloud_job_id") and post_ack.get("tok_hash"):
            acked = False
            with contextlib.suppress(Exception):
                acked = _cloud_advisor.finalize_cloud_advisor_job_delivery(
                    cfg,
                    tenant_id=viewer.tenant_id,
                    owner_user_id=viewer.user_id,
                    tok_hash=str(post_ack["tok_hash"]),
                    cloud_job_id=str(post_ack["cloud_job_id"]),
                    config_dir=config_dir,
                )
            res["acked"] = acked
            if acked:
                with (
                    contextlib.suppress(Exception),
                    rls_session(
                        viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
                    ) as ack_sess,
                ):
                    ack_sess.execute(
                        text(
                            "UPDATE sys_cloud_advisor_jobs "
                            "SET acked_at = now() WHERE job_token_hash = :h"
                        ),
                        {"h": str(post_ack["tok_hash"])},
                    )
        return res

    @router.post("/api/workbench/advisor/cloud/activate")
    def api_advisor_cloud_activate(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: CloudAdvisorActivateRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        require_roles(viewer, frozenset({"boss", "admin"}), label="激活云端专家智囊团")
        if viewer.auth_method != "session":
            raise HTTPException(403, "仅限网页登录会话执行激活操作")
        if not is_cockpit_build_current(request.headers.get(COCKPIT_BUILD_HEADER)):
            raise build_stale_assets_http_exception()
        response.headers["Cache-Control"] = "no-store"
        promo = _cloud_advisor.load_advisor_channel_promo(
            tenant_id=viewer.tenant_id, config_dir=config_dir
        )
        eff_base = body.cloud_base_url.strip() or str(promo.get("cloud_base_url") or "")
        if not eff_base:
            m_status = str(promo.get("manifest_status") or "unconfigured")
            m_hint = str(promo.get("manifest_hint") or "").strip()
            http_st = 403 if m_status == "zero_egress_locked" else 400
            raise HTTPException(
                http_st,
                m_hint
                or (
                    f"尚未配置云端服务地址（原因：{m_status}），"
                    "请手动填写官方云端服务地址或核对安装包 runtime.env 配置"
                ),
            )
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return _cloud_advisor.activate_cloud_advisor(
                    session,
                    tenant_id=viewer.tenant_id,
                    actor_user_id=viewer.user_id,
                    activation_code=body.activation_code,
                    cloud_base_url=eff_base,
                    consent_accepted=body.consent_accepted,
                    display_label=body.display_label,
                    config_dir=config_dir,
                )
            except _cloud_advisor.CloudAdvisorError as exc:
                raise HTTPException(exc.status_code, exc.message) from None

    @router.post("/api/workbench/advisor/cloud/redeem")
    def api_advisor_cloud_redeem(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: CloudAdvisorRedeemRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        require_roles(viewer, frozenset({"boss", "admin"}), label="兑换云端专家积分充值码")
        if viewer.auth_method != "session":
            raise HTTPException(403, "仅限网页登录会话执行充值操作")
        if not is_cockpit_build_current(request.headers.get(COCKPIT_BUILD_HEADER)):
            raise build_stale_assets_http_exception()
        response.headers["Cache-Control"] = "no-store"
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            cfg = _cloud_advisor.load_cloud_advisor_config(session, viewer.tenant_id)
        try:
            return _cloud_advisor.redeem_cloud_topup(
                cfg, topup_code=body.topup_code, config_dir=config_dir
            )
        except _cloud_advisor.CloudAdvisorError as exc:
            raise HTTPException(exc.status_code, exc.message) from None

    @router.post("/api/workbench/advisor/cloud/settings")
    def api_advisor_cloud_settings(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: CloudAdvisorSettingsRequest,
        demo: int = 0,
        role_lens: str | None = None,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        req_lens = body.role_lens or role_lens
        if req_lens:
            try:
                eff_lens, lens_sw = resolve_effective_role_lens(viewer.role, req_lens)
            except PermissionError as exc:
                raise HTTPException(403, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            if lens_sw or eff_lens not in {"boss", "admin"}:
                raise HTTPException(403, "受限视角下禁止修改云端专家参谋配置")
        require_roles(viewer, frozenset({"boss", "admin"}), label="修改云端专家参谋配置")
        if viewer.auth_method != "session":
            raise HTTPException(403, "仅限网页登录会话修改配置")
        if not is_cockpit_build_current(request.headers.get(COCKPIT_BUILD_HEADER)):
            raise build_stale_assets_http_exception()
        response.headers["Cache-Control"] = "no-store"
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            updated = _cloud_advisor.save_cloud_advisor_settings(
                session,
                tenant_id=viewer.tenant_id,
                actor_user_id=viewer.user_id,
                cloud_enabled=body.cloud_enabled,
                cloud_sensitive_signal_waiver=body.cloud_sensitive_signal_waiver,
                allowed_roles=list(body.allowed_roles) if body.allowed_roles is not None else None,
                per_user_daily_credit_cap=body.per_user_daily_credit_cap,
                admin_auto_expert_enabled=body.admin_auto_expert_enabled,
                admin_auto_expert_daily_cap=body.admin_auto_expert_daily_cap,
            )
        return {
            "cloud_enabled": updated.cloud_enabled,
            "cloud_sensitive_signal_waiver": updated.cloud_sensitive_signal_waiver,
            "allowed_roles": list(updated.allowed_roles),
            "per_user_daily_credit_cap": updated.per_user_daily_credit_cap,
            "admin_auto_expert_enabled": updated.admin_auto_expert_enabled,
            "admin_auto_expert_daily_cap": updated.admin_auto_expert_daily_cap,
        }

    @router.post("/api/workbench/advisor/cloud/byok")
    def api_advisor_cloud_byok(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: CloudAdvisorByokRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        require_roles(viewer, frozenset({"boss", "admin"}), label="配置自有大模型（BYOK）")
        if viewer.auth_method != "session":
            raise HTTPException(403, "仅限网页登录会话配置自有大模型")
        if not is_cockpit_build_current(request.headers.get(COCKPIT_BUILD_HEADER)):
            raise build_stale_assets_http_exception()
        response.headers["Cache-Control"] = "no-store"
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            try:
                return _cloud_advisor.save_byok_config(
                    session,
                    tenant_id=viewer.tenant_id,
                    actor_user_id=viewer.user_id,
                    enabled=body.enabled,
                    provider=body.provider,
                    base_url=body.base_url,
                    model=body.model,
                    api_key=body.api_key,
                    allow_local_ollama=body.allow_local_ollama,
                    allow_freeform_ollama=body.allow_freeform_ollama,
                    allow_loopback_under_zero_egress=body.allow_loopback_under_zero_egress,
                    config_dir=config_dir,
                )
            except _cloud_advisor.CloudAdvisorError as exc:
                raise HTTPException(exc.status_code, exc.message) from None

    @router.post("/api/workbench/advisor/cloud/byok-test")
    def api_advisor_cloud_byok_test(
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        body: CloudAdvisorByokTestRequest,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
        require_roles(viewer, frozenset({"boss", "admin"}), label="测试自有大模型连通性")
        if viewer.auth_method != "session":
            raise HTTPException(403, "仅限网页登录会话测试自有大模型")
        if not is_cockpit_build_current(request.headers.get(COCKPIT_BUILD_HEADER)):
            raise build_stale_assets_http_exception()
        response.headers["Cache-Control"] = "no-store"
        preset = _cloud_advisor.ALLOWED_BYOK_PROVIDERS.get(body.provider, {})
        eff_url = body.base_url.strip() or preset.get("base_url", "")
        eff_model = body.model.strip() or preset.get("default_model", "")
        return _cloud_advisor.test_byok_connection(
            tenant_id=viewer.tenant_id,
            base_url=eff_url,
            model=eff_model,
            api_key=body.api_key,
            allow_local_ollama=body.allow_local_ollama,
            allow_loopback_under_zero_egress=body.allow_loopback_under_zero_egress,
            config_dir=config_dir,
        )

    register_target_profit_routes(
        router,
        local_identity=local_identity,
        resolve_filters_fn=_resolve_from_query,
    )

    register_module_routes(
        router,
        local_identity=local_identity,
        resolve_filters_fn=_resolve_from_query,
        config_dir=config_dir,
    )

    return router
