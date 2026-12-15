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
    _ROLE_LABELS,
    ADVISOR_DATE_RE,
    ADVISOR_STATEMENT_TIMEOUT_MS,
    ADVISOR_TOTAL_DEADLINE_SECONDS,
    AdvisorRateLimitError,
    _extract_asked_rep_name,
    advisor_request_slot,
    build_advisor_draft,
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
    previous = body.prev_scope if turn.inherited_context else None
    cutoff = date.fromisoformat(filters.as_of_date)
    if re.search("文章|原文|出处|引用来源|原始报道", msg) and re.search(
        "知识库|新经销|内参|查找|检索|搜索|引用|报道", msg
    ):
        return filters, None, (
            "本轮没有检索新经销公司知识库原文，无法提供文章或出处。"
            "请在公司知识库中检索原文。如要查本机账本，可直接问库存或销售情况。"
        )
    if re.search("退货|销退", msg) and re.search("门店|哪家|客户", msg) and re.search(
        "最大|最高|最多|排行|排名|排第|前几", msg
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
    if turn.inherited_context and turn.effective_intent == "growth_meta_diagnosis" and (
        not previous or not previous.store_key
    ):
        return filters, None, "请补充要继续核查的门店名称或编号，我会按当前权限重新查账。"

    # 日期统一换成驾驶舱半开区间：相对日期锚定账本截数日，显式年月以 cutoff 为上界。
    anchor = date.fromisoformat(filters.as_of_date)
    latest = filters.latest_sales_date
    if latest is not None and date.fromisoformat(filters.period_start) <= latest < anchor:
        anchor = latest
    time_tokens = list(ADVISOR_DATE_RE.finditer(msg))
    unsupported = "请在顶部选择要查询的日期区间，再按选定范围查账。"
    if len(time_tokens) > 1 or re.search(
        r"去年|前年|全年|季度|上半年|下半年|上旬|中旬|下旬|[上本这]周[一二三四五六日天]"
        r"|(?<![0-9])\d{4}年度?(?!\s*\d{1,2}月)"
        r"|(?<![0-9])(?:[一二三四五六七八九十]+月|近[一二三四五六七八九十]+天)"
        r"|上(?:个)?月[0-9]|\d+[日号月]?[至到~-]\d+[日号月]|\d+月\d+(?![0-9日号])", msg
    ):
        return filters, None, unsupported
    if time_tokens and not re.search(r"(比|和|跟|与|较)上个?月", msg):
        token = time_tokens[0]
        key = token.group()
        is_explicit_cal = bool(token[2] or token[5])
        start = anchor
        try:
            if token[2] or token[5]:
                start = date(
                    int(token[1] or token[4] or anchor.year),
                    int(token[2] or token[5]), int(token[3] or token[6] or 1)
                )
                end = start + timedelta(days=1)
                if not (token[3] or token[6]):
                    end = (start + timedelta(days=32)).replace(day=1)
            elif key in {"上月", "上个月"}:
                end = anchor.replace(day=1)
                start = (end - timedelta(days=1)).replace(day=1)
            elif key in {"本月", "这个月"}:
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
            return filters, None, f"查询日期晚于当前账本截数日 {ceiling}，请先核实数据覆盖范围。"
        end = min(end, ceiling + timedelta(days=1))
        if start >= end:
            return filters, None, unsupported
        filters = replace(filters, period_start=start.isoformat(), period_end=end.isoformat(),
                          as_of_date=(end - timedelta(days=1)).isoformat())

    is_company_reset = bool(_advisor_router.COMPANY_RESET_RE.search(msg))
    if is_company_reset:
        filters = replace(filters, category=None, sku=None, store_key=None)

    if not is_company_reset and turn.effective_intent not in {"help", "growth_meta_diagnosis"}:
        named, categories = match_advisor_products(session, viewer.tenant_id, msg)
        if len(categories) > 1 or len(named) > 1:
            return filters, None, "请指定一个商品或品类，我会分别核算。"
        if named:
            filters = replace(filters, category=None, sku=named[0])
        elif categories:
            filters = replace(filters, category=categories.pop(), sku=None)
        matched_stores = match_advisor_stores(session, viewer.tenant_id, msg)
        if len(matched_stores) > 1:
            return filters, None, "请指定一个客户或门店，我会分别核算。"
        if matched_stores:
            filters = replace(filters, store_key=matched_stores[0][0])

        # 业务员查询跨线/未授权门店：按 0029 有效归属直接拒答并提示，绝不返回假 ¥0.00 / 100% 铺货率
        if viewer.role == "sales" and filters.store_key:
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
                    {"t": viewer.tenant_id, "skey": filters.store_key, "uid": viewer.user_id},
                )
            )
            if not in_rep_scope:
                return (
                    filters,
                    None,
                    "该门店不在你当前账号的授权负责范围内，按行级权限无法查看其交易数据；"
                    "如需核对请由管理账号查询，或查询你本人负责门店的数据。",
                )

        if (
            not named
            and not categories
            and not matched_stores
            and not is_company_reset
            and not (
                turn.inherited_context
                and previous
                and (previous.sku or previous.category or previous.store_key)
            )
        ):
            clean_msg = ADVISOR_DATE_RE.sub(" ", msg)
            _lead_verb_re = re.compile(
                r"^(?:帮我看看|帮我查一下|帮我查下|帮我看下|请帮我|请问|查一下|查下|"
                r"看看|看下|查询|查看|统计一下|统计|算一下|算下|告诉我|帮我|"
                r"有哪些|哪些|哪家|哪个|什么|近期|最近|目前|当前|新开|"
                r"销量下滑的?|下滑的?|亏损的?|沉默的?|流失的?|活跃的?|高潜的?)+"
            )
            _bad_stem_chars = set("哪什多怎如吗呢呀啊么吧么的里有没为最")

            _generic_st_stems = {
                "哪家", "哪些", "单个", "所有", "全部", "活跃", "沉默", "流失", "空白",
                "重点", "核心", "同业态", "这家", "那家", "这个", "那个", "社区", "小型",
                "大型", "连锁", "校园", "乡镇", "城区", "县城", "周边", "普通", "一般",
            }
            _st_suffix_re = re.compile(
                r"(超市|便利店|商行|副食|小卖部|百货|烟酒|食杂|商场|卖场|批发部|大药房)$"
            )

            def _is_generic_store_phrase(cand_s: str) -> bool:
                sm = _st_suffix_re.search(cand_s)
                if not sm:
                    return False
                stem_s = cand_s[: -len(sm.group(1))]
                return (
                    len(stem_s) < 2
                    or stem_s in _generic_st_stems
                    or any(ch in _bad_stem_chars for ch in stem_s)
                )

            # 1) 门店未命中澄清：仅对显式「门店：X」或具体业态后缀实体名拦截，跳过“渠道/业态/泛词”
            st_cand: str | None = None
            colon_st = re.search(
                r"(?:门店|客户)\s*[:：]\s*([\u4e00-\u9fa5A-Za-z0-9·_-]{2,18})",
                clean_msg,
            )
            if colon_st:
                st_cand = colon_st.group(1)
            else:
                st_m = re.search(
                    r"(?:^|[，,。？！\s“\"「])([\u4e00-\u9fa5A-Za-z0-9·]{2,16}"
                    r"(?:超市|便利店|商行|副食|小卖部|百货|烟酒|食杂|商场|卖场|批发部|大药房))"
                    r"(?!(?:渠道|业态|类型|客户群|系统))",
                    clean_msg,
                )
                if st_m:
                    raw_st = _lead_verb_re.sub("", st_m.group(1)).strip()
                    if not _is_generic_store_phrase(raw_st):
                        st_cand = raw_st
            if st_cand:
                return (
                    filters,
                    None,
                    f"未在当前账本中找到门店「{st_cand}」，请核对门店名称或编号后重试。",
                )

            # 2) 商品未命中澄清：仅匹配显式 SKU、冒号前缀「商品：X」，或紧跟指标的紧凑商品名
            prod_cand: str | None = None
            sku_m = re.search(r"(?:SKU|sku)\s*[:：]?\s*([A-Za-z0-9][A-Za-z0-9_-]{1,31})", clean_msg)
            if sku_m:
                prod_cand = sku_m.group(1)
            else:
                colon_prod = re.search(
                    r"(?:商品|单品|货品|产品|品项)\s*[:：]\s*([^\s，,。？！]{2,18})",
                    clean_msg,
                )
                if colon_prod:
                    prod_cand = colon_prod.group(1)
                else:
                    prod_m = re.search(
                        r"(?:商品|单品|货品|产品|品项)"
                        r"([\u4e00-\u9fa5A-Za-z0-9·-]{2,14})"
                        r"(?=(?:的?(?:毛利一?|毛利率|净销售额?|净销|销售额?|销量|退货额?|"
                        r"销退率?|库存|进价|成本|单价|动销|铺货)))",
                        clean_msg,
                    )
                    if prod_m:
                        cand_p = prod_m.group(1).strip()
                        if not any(ch in _bad_stem_chars for ch in cand_p):
                            prod_cand = cand_p
            _generic_prod_words = {
                "排行", "排名", "结构", "组合", "清单", "列表", "明细", "汇总", "总计",
                "毛利", "销售", "净销", "库存", "临期", "过期", "动销", "铺货", "滞销",
                "畅销", "空白", "哪些", "哪个", "什么", "多少", "全部", "所有", "这个",
                "这款", "那个", "那款", "主力", "核心", "重点", "异常", "亏损", "负毛利",
                "高毛利", "低毛利", "缺货", "积压", "分类", "品类", "大类", "情况",
                "数量", "金额", "表现",
            }
            if prod_cand and len(prod_cand) >= 2 and prod_cand not in _generic_prod_words:
                return (
                    filters,
                    None,
                    f"未在当前账本中找到商品「{prod_cand}」，请核对商品名称或 SKU 编码后重试。",
                )

            # 3) 属格主语「X的净销/毛利…」：先剥除前置问句动词再检验，跳过时间/通用主体/泛称后缀
            poss_m = re.search(
                r"(?:^|[，,。？！\s“\"「])([\u4e00-\u9fa5A-Za-z0-9·]{2,16})"
                r"的(?:净?销售额?|净销|毛利一?|毛利率|退货额?|销退率?|进货额?|销量|动销|库存)",
                clean_msg,
            )
            _generic_subjects = {
                "全公司", "公司", "本月", "上月", "今年", "今天", "昨天", "前天", "本周", "上周",
                "这周", "这个月", "上个月", "目前", "当前", "最近", "近期", "期间", "当期", "本期",
                "我", "我们", "本人", "片区", "全盘", "整体", "所有", "全部", "这个商品",
                "这款商品", "这家店", "那家店", "该店", "该商品", "门店", "客户", "商品", "产品",
                "渠道", "终端", "二批", "团队", "业务员", "大家", "总计", "汇总", "各门店",
                "各商品", "各品类", "全品类", "主力品", "核心品", "重点品", "仓库", "主仓",
            }
            if poss_m:
                subj = _lead_verb_re.sub("", poss_m.group(1)).strip()
                asked_rep = _extract_asked_rep_name(session, viewer.tenant_id, body.message)
                if (
                    len(subj) >= 2
                    and subj not in _generic_subjects
                    and not (asked_rep and (asked_rep in subj or subj in asked_rep))
                    and not subj.endswith(
                        (
                            "日", "月", "年", "天", "周", "渠道", "业态", "门店", "客户",
                            "商品", "产品", "团队", "公司", "片区", "区域", "情况", "数据",
                        )
                    )
                    and not _is_generic_store_phrase(subj)
                    and not any(ch in _bad_stem_chars for ch in subj)
                ):
                    return (
                        filters,
                        None,
                        f"未在当前账本中找到「{subj}」对应的门店或商品，请核对名称或编号后重试。",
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

    def _apply_demo_role_focus(
        viewer: ViewerContext, demo_role_focus: str | None
    ) -> ViewerContext:
        if viewer.is_demo and demo_role_focus:
            return replace(viewer, role=demo_role_focus)
        return viewer

    @router.get("/api/workbench/overview", response_model=TabEnvelope)
    def api_overview(
        request: Request,
        credentials: LocalCredentials,
        f: FilterDep,
        demo: int = 0,
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"]
        | None = Query(default=None),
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
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"]
        | None = Query(default=None),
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
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"]
        | None = Query(default=None),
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
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"]
        | None = Query(default=None),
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
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"]
        | None = Query(default=None),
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
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"]
        | None = Query(default=None),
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
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"]
        | None = Query(default=None),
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
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"]
        | None = Query(default=None),
    ) -> TabEnvelope:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        viewer = _apply_demo_role_focus(viewer, demo_role_focus)
        require_roles(viewer, TAB_ROLES["procurement"], label="采购与库存健康")
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            envelope = query_procurement(
                session, viewer, _resolve_from_query(session, viewer, f)
            )
            if viewer.role not in SCM_COST_ROLES:
                hits = contains_sensitive_keys(
                    envelope.model_dump(), viewer.role
                )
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
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"]
        | None = Query(default=None),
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
        demo_role_focus: Literal["boss", "finance", "ops", "scm", "sales"]
        | None = Query(default=None),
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
                _cloud_advisor.invalidate_cloud_advisor_cache(
                    session, tenant_id=viewer.tenant_id
                )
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
        with http_readonly_rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            return query_attribution(
                session,
                viewer,
                _resolve_from_query(session, viewer, f),
                current_start=current_start.isoformat() if current_start else None,
                current_end=current_end.isoformat() if current_end else None,
                baseline_start=baseline_start.isoformat() if baseline_start else None,
                baseline_end=baseline_end.isoformat() if baseline_end else None,
            )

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

        # 演示身份、只读 API Token 或向下切换至受限视角时强禁外部模型润色
        eff_allow_polish = (
            body.allow_llm_polish
            and not eff_viewer.is_demo
            and not eff_viewer.read_only_token
            and eff_viewer.auth_method != "api_token"
            and not (lens_switched and eff_viewer.role in {"sales", "ops", "scm"})
        )
        client_ip = request.client.host if request.client else "unknown"
        t0 = time.monotonic()
        pre_turn_age_sec: float | None = None
        if body.prev_turn_ts is not None:
            pre_turn_age_sec = time.time() - float(body.prev_turn_ts)
        pre_turn = _advisor_router.preprocess_advisor_turn(
            body.message,
            prev_intent=body.prev_intent,
            prev_turn_age_seconds=pre_turn_age_sec,
            explicit_intent=body.intent,
        )
        eff_explicit_intent = (
            "help"
            if pre_turn.is_chitchat_or_empty
            else (
                body.intent
                if body.intent
                else (
                    pre_turn.effective_intent
                    if pre_turn.effective_intent != "overview"
                    else None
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
                            intent=pre_turn.effective_intent, intent_label="请确认查询条件",
                            role=eff_viewer.role, role_label=_ROLE_LABELS.get(eff_viewer.role, ""),
                            reply=clarification, engine_mode="deterministic",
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
                    )
                    if pre_turn.is_chitchat_or_empty:
                        draft = draft.model_copy(update={"route_decision": "local_free"})
                # 二段式零占连接：关闭只读事务后按通道分发至智能路由 / 云端专家 / BYOK / 本地润色
                channel = body.advisor_channel
                has_signal = bool(_cloud_advisor.cloud_signal_metrics(draft))
                if not has_signal:
                    notice = (
                        " · 没有可供外部分析的同口径指标，保留本机结果，未发起外部请求。"
                        if channel in {"cloud_standard", "cloud_expert", "byok"} else ""
                    )
                    draft = draft.model_copy(update={
                        "route_decision": "local_free", "disclosure": draft.disclosure + notice
                    })
                handled_external = False
                if (
                    (
                        channel in {"auto", "cloud_standard", "cloud_expert", "byok"}
                        or body.trigger_source == "user_confirmed"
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
                        daily_used = _cloud_advisor.get_user_daily_credits_used(
                            cfg_sess, eff_viewer.tenant_id, eff_viewer.user_id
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

                    if want_cloud:
                        raw_client_build = str(
                            request.headers.get(COCKPIT_BUILD_HEADER) or ""
                        ).strip()
                        if not is_cockpit_build_current(raw_client_build or None):
                            expected_build = get_cockpit_build_hash()
                            response.headers[COCKPIT_ASSETS_STALE_HEADER] = "1"
                            response.headers[COCKPIT_BUILD_EXPECTED_HEADER] = expected_build
                            stale_msg = (
                                "检测到浏览器缓存了旧版页面，已自动切回本机直查，"
                                "请刷新页面后继续使用云端专家服务。"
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
                        elif pre_turn.is_chitchat_or_empty:
                            result = draft.model_copy(update={"route_decision": "local_free"})
                            handled_external = True
                        elif not has_signal:
                            result = draft
                            _, code, msg = _cloud_advisor.evaluate_cloud_advisor_eligibility(
                                viewer=eff_viewer, authenticated_role=viewer.role,
                                lens_switched=lens_switched, cfg=adv_cfg,
                                mode="standard", daily_used=daily_used, intent=draft.intent,
                                config_dir=config_dir,
                            )
                            if code == "local_only_intent_blocked":
                                result = draft.model_copy(update={
                                    "cloud_cta": {"kind": code, "message": msg},
                                    "disclosure": draft.disclosure + " · " + msg,
                                })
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
                                f"{resolved.sku or ''}|{resolved.category or ''}"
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
                            prev_turn_age_sec: float | None = None
                            if body.prev_turn_ts is not None:
                                now_ts = time.time()
                                if float(body.prev_turn_ts) <= now_ts + 60.0:
                                    prev_turn_age_sec = max(0.0, now_ts - float(body.prev_turn_ts))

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
                                c_msg_id = f"msg_{secrets.token_hex(12)}"
                                std_tok = _cloud_advisor.issue_confirm_token(
                                    tenant_id=eff_viewer.tenant_id,
                                    user_id=eff_viewer.user_id,
                                    principal_id=adv_cfg.principal_id,
                                    message_id=c_msg_id,
                                    signal_hash=signal_hash,
                                    config_version=cv,
                                    chosen_tier="standard",
                                    config_dir=config_dir,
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
                                    if include_expert
                                    else ""
                                )
                                default_msg = (
                                    "检测到复杂经营归因，是否请新经销专家团深度会诊？"
                                )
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
                                            f"{draft.disclosure} · {hint}"
                                            "（费用以账户明细为准）"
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
                                                try:
                                                    with rls_session(
                                                        eff_viewer.tenant_id,
                                                        eff_viewer.user_id,
                                                        rls_role,
                                                        engine=app_engine(),
                                                    ) as job_sess:
                                                        sub = (
                                                            _cloud_advisor.submit_cloud_advisor_job(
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
                                                        )
                                                    tier_tag = (
                                                        "专家团会诊"
                                                        if chosen == "expert"
                                                        else "资深专家分析"
                                                    )
                                                    trig_user = "user_confirmed"
                                                    result = draft.model_copy(
                                                        update={
                                                            "engine_mode": "cloud_expert_pending",
                                                            "cloud_job_token": sub["job_token"],
                                                            "cloud_poll_after_ms": sub[
                                                                "poll_after_ms"
                                                            ],
                                                            "cloud_actual_tier": chosen,
                                                            "cloud_trigger_source": trig_user,
                                                            "route_decision": trig_user,
                                                            "disclosure": (
                                                                draft.disclosure
                                                                + f" · 已发起云端{tier_tag}"
                                                                + "，稍候自动呈现"
                                                            ).strip(" ·"),
                                                        }
                                                    )
                                                    handled_external = True
                                                except _cloud_advisor.CloudAdvisorError as c_exc:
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
                                            # Step 5：单一本地 DB 事务原子校验并累加当日自动标准封顶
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
                                                    )
                                                )
                                            if not cap_ok:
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
                                            admin_auto_reserved = False
                                            if (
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
                                                        )
                                                    )
                                            if admin_auto_reserved:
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
                                                                followup_focus=eff_followup_focus,
                                                            )
                                                        trig_admin = "admin_auto_expert"
                                                        eng_pend = "cloud_expert_pending"
                                                        result = draft.model_copy(
                                                            update={
                                                                "engine_mode": eng_pend,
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
                        byok_skip = False
                        if channel == "auto":
                            byok_route = _advisor_router.route_advisor_message(
                                body.message,
                                intent=draft.intent,
                                prev_intent=body.prev_intent,
                                prev_turn_age_seconds=(
                                    max(0.0, time.time() - float(body.prev_turn_ts))
                                    if body.prev_turn_ts is not None
                                    and float(body.prev_turn_ts) <= time.time() + 60.0
                                    else None
                                ),
                                cloud_sensitive_signal_waiver=adv_cfg.cloud_sensitive_signal_waiver,
                                explicit_channel=channel,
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
                    if pre_turn.is_chitchat_or_empty or (not has_signal and channel != "local"):
                        result = draft
                    else:
                        remaining = ADVISOR_TOTAL_DEADLINE_SECONDS - (time.monotonic() - t0)
                        result = maybe_polish_advisor_reply(
                            draft,
                            polish_ctx,
                            timeout_seconds=remaining,
                            authenticated_role=viewer.role,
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
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_roles(viewer, ALL_ROLES, label="云端专家参谋状态")
        response.headers["Cache-Control"] = "no-store"
        expected_build = get_cockpit_build_hash()
        raw_client_build = request.headers.get(COCKPIT_BUILD_HEADER)
        if (raw_client_build is not None or request.headers.get("X-SMB-CSRF") == "1") and (
            not is_cockpit_build_current(raw_client_build)
        ):
            response.headers[COCKPIT_ASSETS_STALE_HEADER] = "1"
            response.headers[COCKPIT_BUILD_EXPECTED_HEADER] = expected_build
        promo = _cloud_advisor.load_advisor_channel_promo(
            tenant_id=viewer.tenant_id, config_dir=config_dir
        )
        if viewer.is_demo or viewer.role == "sales" or viewer.auth_method != "session":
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
        wallet = _cloud_advisor.get_cached_wallet_metadata(
            viewer.tenant_id, max_age_seconds=30.0
        )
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

    @router.get("/api/workbench/advisor/cloud/jobs/{job_token}")
    def api_advisor_cloud_poll_job(
        job_token: str,
        request: Request,
        response: Response,
        credentials: LocalCredentials,
        demo: int = 0,
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_not_demo(viewer)
        if viewer.auth_method != "session" or viewer.read_only_token or viewer.role == "sales":
            raise HTTPException(404, "任务不存在")
        response.headers["Cache-Control"] = "no-store"
        with rls_session(
            viewer.tenant_id, viewer.user_id, viewer.role, engine=app_engine()
        ) as session:
            cfg = _cloud_advisor.load_cloud_advisor_config(session, viewer.tenant_id)
            try:
                res = _cloud_advisor.poll_cloud_advisor_job(
                    session,
                    viewer=viewer,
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
            raise HTTPException(400, "尚未配置云端服务地址，请联系新经销官方客服或核对安装包配置")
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
    ) -> dict[str, Any]:
        viewer = resolve_viewer(request, demo, credentials, local_identity)
        require_write_allowed(request, viewer)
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
