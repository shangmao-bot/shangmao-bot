"""商贸Bot 只读 MCP 服务组装器（支持 stdio 本机零网络直连与 streamable-http Bearer 鉴权）。"""

from __future__ import annotations

import functools
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, ParamSpec

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import AnyHttpUrl
from sqlalchemy import Engine
from sqlalchemy.exc import DBAPIError

from shangmao import __version__
from shangmao.auth.api_tokens import lookup_api_token
from shangmao.auth.sessions import AuthenticatedSession
from shangmao.auth.viewer import ViewerContext
from shangmao.demo import DEMO_IDENTITY
from shangmao.mcp_server.tools import (
    ZERO_EGRESS_BLOCKED_CODE,
    ShangmaoMcpToolset,
    ZeroEgressBlockedError,
)

_SERVER_INSTRUCTIONS = (
    "你是啄客AI的只读经营数据分析助手。"
    "严禁自行推算或虚构任何财务数字、毛利、成本或单据金额，必须调用本服务提供的确定性只读工具获取数据；"
    "工具返回 null 表示未提供或待核实（NULL ≠ 0），向老板汇报时必须如实披露缺失项与截数口径。"
    f"若工具返回 {ZERO_EGRESS_BLOCKED_CODE}，表示该企业已启用零外传/纯本地模板模式，"
    "应如实告知用户并停止查询，严禁改用估算、推测或其它方式变通获取经营数据与金额。"
)

_P = ParamSpec("_P")


def _surface_zero_egress(fn: Callable[_P, dict[str, Any]]) -> Callable[_P, dict[str, Any]]:
    """把零外传拦截与业务校验/权限错误翻译为 MCP 客户端可见的 ToolError。

    mcp>=2.3 把工具抛出的非 ToolError 异常一律视为崩溃，只向客户端回传通用文案
    `Error executing tool <name>`；业务拒答、参数校验错误与未命中查寻属于预期拒绝，
    必须让调用方明确看到提示信息。
    """

    @functools.wraps(fn)
    def _wrapped(*args: _P.args, **kwargs: _P.kwargs) -> dict[str, Any]:
        try:
            return fn(*args, **kwargs)
        except (ZeroEgressBlockedError, PermissionError, ValueError, LookupError) as exc:
            raise ToolError(str(exc)) from exc
        except DBAPIError as exc:
            orig = getattr(exc, "orig", None)
            sqlstate = str(getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None) or "")
            if sqlstate in {"57014", "25P03"} or type(orig).__name__ == "QueryCanceled":
                raise ToolError("数据库查询超时，请缩小起止日期（如按单月查询）后重试") from None
            # 不向 MCP 客户端回传 SQL、连接串或数据库原始错误。
            raise ToolError("数据库查询失败，请稍后重试；如持续失败请联系管理员") from None

    return _wrapped


def _session_to_viewer(sess: AuthenticatedSession) -> ViewerContext:
    eff_uid = sess.effective_rls_user_id
    return ViewerContext(
        tenant_id=sess.tenant_id,
        user_id=eff_uid,
        role=sess.role,
        is_demo=(sess.tenant_id, eff_uid, sess.role) == DEMO_IDENTITY,
        auth_method="api_token",
        user_pk=sess.user_pk,
        username=sess.username,
        display_name=sess.display_name,
        sales_rep_id=sess.sales_rep_id,
        read_only_token=True,
        must_change_password=sess.must_change_password,
    )


class ShangmaoTokenVerifier(TokenVerifier):
    """MCP Streamable-HTTP Bearer Token 核验器：每次请求实时走 fn_auth_lookup_api_token。"""

    def __init__(self, *, engine: Engine | None = None) -> None:
        self._engine = engine

    async def verify_token(self, token: str) -> AccessToken | None:
        sess = lookup_api_token(token, touch=True, engine=self._engine)
        if sess is None:
            return None
        return AccessToken(
            token=token,
            client_id=f"{sess.tenant_id}:{sess.username}",
            scopes=["readonly"],
            subject=f"{sess.tenant_id}:{sess.user_pk}",
            claims={
                "tenant_id": sess.tenant_id,
                "user_id": sess.effective_rls_user_id,
                "role": sess.role,
                "user_pk": sess.user_pk,
                "username": sess.username,
                "display_name": sess.display_name,
                "sales_rep_id": sess.sales_rep_id,
            },
        )


def create_shangmao_mcp_server(
    *,
    stdio_token: str | None = None,
    enable_http_auth: bool = True,
    resource_server_url: str = "http://127.0.0.1:8100/mcp",
    default_web_base_url: str = "http://127.0.0.1:8000",
    config_dir: Path | None = None,
    engine: Engine | None = None,
) -> MCPServer:
    """构建商贸Bot 只读 MCPServer，注册 21 个确定性经营查询工具。

    鉴权铁律：
    - streamable-http 模式：每个 HTTP 请求均由 ShangmaoTokenVerifier 实时核验 Bearer Token；
    - stdio 模式：每次工具调用均实时对 SMB_API_TOKEN 走 fn_auth_lookup_api_token，
      确保一旦管理员吊销令牌或停用员工，下一次调用即刻被拒。

    零外传铁律：工具集在打开数据库前统一拦截（ZERO_EGRESS_BLOCKED）；本层再把该拦截翻译为
    MCP 客户端可见的 ToolError，确保调用方拿到明确错误码而非通用崩溃文案。
    """

    def _resolve_viewer() -> ViewerContext:
        http_tok = get_access_token()
        if http_tok is not None and http_tok.token:
            sess = lookup_api_token(http_tok.token, touch=False, engine=engine)
            if sess is None:
                raise PermissionError("401: API 令牌已吊销、过期或对应账号已停用")
            return _session_to_viewer(sess)

        raw = (
            stdio_token if stdio_token is not None else (os.getenv("SMB_API_TOKEN") or "")
        ).strip()
        if not raw:
            raise PermissionError(
                "401: 未配置只读 API 令牌（请设置 SMB_API_TOKEN 或携带 Authorization: Bearer 头）"
            )
        sess = lookup_api_token(raw, touch=True, engine=engine)
        if sess is None:
            raise PermissionError("401: API 令牌无效、已吊销、已过期或对应员工账号已停用")
        return _session_to_viewer(sess)

    toolset = ShangmaoMcpToolset(
        _resolve_viewer,
        config_dir=config_dir,
        engine=engine,
        default_web_base_url=default_web_base_url,
    )

    verifier = ShangmaoTokenVerifier(engine=engine) if enable_http_auth else None
    auth_settings = (
        AuthSettings(
            issuer_url=AnyHttpUrl(resource_server_url),
            resource_server_url=AnyHttpUrl(resource_server_url),
            required_scopes=["readonly"],
            validate_token_resource=False,
        )
        if enable_http_auth
        else None
    )

    server = MCPServer(
        name="shangmao-bot",
        title="啄客AI 只读经营数据 MCP",
        description="面向快消经销商的确定性只读经营看板、毛利瀑布、资金安全带与热更新看板查询服务",
        instructions=_SERVER_INSTRUCTIONS,
        version=__version__,
        token_verifier=verifier,
        auth=auth_settings,
    )

    @server.tool(
        name="get_company_overview",
        description="查询经营全貌核心 KPI 与环比（按岗位脱敏，严格 NULL≠0）。",
    )
    @_surface_zero_egress
    def get_company_overview(
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        dim_key: str = "",
        dim_node: str = "",
        warehouse: str = "",
        category: str = "",
        sku: str = "",
    ) -> dict[str, Any]:
        return toolset.get_company_overview(
            period_start=period_start,
            period_end=period_end,
            preset=preset,
            as_of_date=as_of_date,
            dim_key=dim_key,
            dim_node=dim_node,
            warehouse=warehouse,
            category=category,
            sku=sku,
        )

    @server.tool(
        name="get_weekly_trend",
        description="查询周度经营趋势（净销售、订单量、活跃门店等按周走势）。",
    )
    @_surface_zero_egress
    def get_weekly_trend(
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        dim_key: str = "",
        dim_node: str = "",
        warehouse: str = "",
        category: str = "",
        sku: str = "",
    ) -> dict[str, Any]:
        return toolset.get_weekly_trend(
            period_start=period_start,
            period_end=period_end,
            preset=preset,
            as_of_date=as_of_date,
            dim_key=dim_key,
            dim_node=dim_node,
            warehouse=warehouse,
            category=category,
            sku=sku,
        )

    @server.tool(
        name="get_gross_margin_waterfall",
        description=(
            "计算 L1 三因子毛利瀑布（销量/结构/毛利率变动归因；"
            "仅老板/财务/管理员可用，业务员自动拒绝）。"
        ),
    )
    @_surface_zero_egress
    def get_gross_margin_waterfall(
        baseline_period: str,
        current_period: str,
        split_dimension: str = "",
    ) -> dict[str, Any]:
        return toolset.get_gross_margin_waterfall(
            baseline_period=baseline_period,
            current_period=current_period,
            split_dimension=split_dimension,
        )

    @server.tool(
        name="get_top_products_and_customers",
        description="查询畅滞销商品铺货动销与门店/线路排行（业务员自动限定本人片区且剥离成本毛利）。",
    )
    @_surface_zero_egress
    def get_top_products_and_customers(
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        dim_key: str = "",
        dim_node: str = "",
        warehouse: str = "",
        category: str = "",
        sku: str = "",
    ) -> dict[str, Any]:
        return toolset.get_top_products_and_customers(
            period_start=period_start,
            period_end=period_end,
            preset=preset,
            as_of_date=as_of_date,
            dim_key=dim_key,
            dim_node=dim_node,
            warehouse=warehouse,
            category=category,
            sku=sku,
        )

    @server.tool(
        name="get_inventory_and_expiry_alerts",
        description="查询库存健康与临期分级清库预警（按岗位严格隐藏无权查看的采购单价与估值）。",
    )
    @_surface_zero_egress
    def get_inventory_and_expiry_alerts(
        as_of_date: str = "",
        tier: str = "",
        limit: int = 50,
    ) -> dict[str, Any]:
        return toolset.get_inventory_and_expiry_alerts(
            as_of_date=as_of_date,
            tier=tier,
            limit=limit,
        )

    @server.tool(
        name="get_safety_floor_and_dirty_check",
        description=(
            "查询资金安全带 6 项红线与主数据 8 类脏点体检"
            "（仅管理/财务/运营/供应链可用，业务员自动拒绝）。"
        ),
    )
    @_surface_zero_egress
    def get_safety_floor_and_dirty_check(
        as_of_date: str = "",
        limit: int = 50,
        invariant_id: str = "",
        check_id: str = "",
    ) -> dict[str, Any]:
        return toolset.get_safety_floor_and_dirty_check(
            as_of_date=as_of_date,
            limit=limit,
            invariant_id=invariant_id,
            check_id=check_id,
        )

    @server.tool(
        name="get_today_actions",
        description="查询当前登录员工本岗位的今日要办清单与待核验闭环动作。",
    )
    @_surface_zero_egress
    def get_today_actions(
        as_of_date: str = "",
        daily_cap: int = 3,
    ) -> dict[str, Any]:
        return toolset.get_today_actions(
            as_of_date=as_of_date,
            daily_cap=daily_cap,
        )

    @server.tool(
        name="list_and_query_custom_boards",
        description=(
            "列出当前岗位可见的全部自定义/热更新看板；传入 slug 时直接查询该看板的实时确定性数据。"
        ),
    )
    @_surface_zero_egress
    def list_and_query_custom_boards(
        slug: str = "",
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        dim_key: str = "",
        dim_node: str = "",
        warehouse: str = "",
        category: str = "",
        sku: str = "",
    ) -> dict[str, Any]:
        return toolset.list_and_query_custom_boards(
            slug=slug,
            period_start=period_start,
            period_end=period_end,
            preset=preset,
            as_of_date=as_of_date,
            dim_key=dim_key,
            dim_node=dim_node,
            warehouse=warehouse,
            category=category,
            sku=sku,
        )

    @server.tool(
        name="get_cockpit_links",
        description="返回当前岗位对应的 PC 驾驶舱、手机版、V2 今日要办与指定视角/模块的直达链接。",
    )
    @_surface_zero_egress
    def get_cockpit_links(
        tab: str = "",
        module_slug: str = "",
    ) -> dict[str, Any]:
        return toolset.get_cockpit_links(tab=tab, module_slug=module_slug)

    @server.tool(
        name="run_growth_meta_diagnosis",
        description=(
            "执行四层增长元思考只读诊断（先定性与排噪含同片区大盘对照 → 动态选 1~3 个机制技能 → "
            "排查老店假流失/可卖未卖/业务员换人与高应收主动控供/赊销压货 → 重大风险与增长冲突并列"
            "防守/进攻双路径交老板拍板；严格 FORCE RLS 只读与岗位隔离）。"
        ),
    )
    @_surface_zero_egress
    def run_growth_meta_diagnosis(
        query: str,
        store_key: str = "",
        as_of_date: str = "",
        canonical_sku: str = "",
        scenario_credit_limit_yuan: float | None = None,
        business_posture: str = "unspecified",
        max_skills: int = 3,
    ) -> dict[str, Any]:
        return toolset.run_growth_meta_diagnosis(
            query=query,
            store_key=store_key,
            as_of_date=as_of_date,
            canonical_sku=canonical_sku,
            scenario_credit_limit_yuan=scenario_credit_limit_yuan,
            business_posture=business_posture,
            max_skills=max_skills,
        )

    @server.tool(
        name="get_working_capital_and_aging",
        description=(
            "确定性核算应收账龄四档（自然账龄与合同逾期）、应付滚动五档到期节奏与预付厂家款，"
            "以及经营资金占用（库存+应收+预付-应付）和按店/人/品/渠道/经营单元四分量守恒穿透"
            "（仅限老板/财务/管理员，严格三态待核≠0）。"
        ),
    )
    @_surface_zero_egress
    def get_working_capital_and_aging(
        as_of_date: str = "",
        unit_dim: str = "store",
    ) -> dict[str, Any]:
        return toolset.get_working_capital_and_aging(
            as_of_date=as_of_date,
            unit_dim=unit_dim,
        )

    @server.tool(
        name="search_entities",
        description="搜索品牌、SKU、品类、客户和片区线路，并对同名片区/客户显式消歧。",
    )
    @_surface_zero_egress
    def search_entities(
        query: str,
        entity_types: list[str] | None = None,
        limit: int = 12,
    ) -> dict[str, Any]:
        return toolset.search_entities(query=query, entity_types=entity_types, limit=limit)

    @server.tool(
        name="get_returns_analysis",
        description="按商品、客户与终端门店多维分析已确认退货、退货占比、折扣折让虚拟品和退货单据样本。",
    )
    @_surface_zero_egress
    def get_returns_analysis(
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        group_by: str = "product",
        keyword: str = "",
        dim_node: str = "",
        top_n: int = 10,
    ) -> dict[str, Any]:
        return toolset.get_returns_analysis(
            period_start=period_start,
            period_end=period_end,
            preset=preset,
            as_of_date=as_of_date,
            group_by=group_by,
            keyword=keyword,
            dim_node=dim_node,
            top_n=top_n,
        )

    @server.tool(
        name="get_profit_and_loss_ranking",
        description="查询毛利亏损与价格倒挂明细（仅老板/财务/管理员；缺成本行单列且不补零）。",
    )
    @_surface_zero_egress
    def get_profit_and_loss_ranking(
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        sort_by: str = "lowest_margin_pct",
        keyword: str = "",
        dim_node: str = "",
        top_n: int = 10,
        entity_dim: str = "sku",
    ) -> dict[str, Any]:
        return toolset.get_profit_and_loss_ranking(
            period_start=period_start,
            period_end=period_end,
            preset=preset,
            as_of_date=as_of_date,
            sort_by=sort_by,
            keyword=keyword,
            dim_node=dim_node,
            top_n=top_n,
            entity_dim=entity_dim,
        )

    @server.tool(
        name="get_distill_insights",
        description=(
            "商圈洞察：二批隔离、真实终端四象限、同行空白缺口与节雨排噪真掉单；"
            "全集计数不受 limit 截断，sales 不可见。"
        ),
    )
    @_surface_zero_egress
    def get_distill_insights(
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        focus: str = "all",
        limit: int = 10,
    ) -> dict[str, Any]:
        return toolset.get_distill_insights(
            period_start=period_start,
            period_end=period_end,
            preset=preset,
            as_of_date=as_of_date,
            focus=focus,
            limit=limit,
        )

    @server.tool(
        name="get_target_and_rebate_progress",
        description=(
            "销售/进货目标达成、差额与厂投应收/申报/确认/实收及保本状态；"
            "无目标或书面协议时诚实待核，全岗位按专属白名单返回。"
        ),
    )
    @_surface_zero_egress
    def get_target_and_rebate_progress(
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        window_mode: Literal["mtd", "7d", "3d", "1d"] | None = None,
    ) -> dict[str, Any]:
        return toolset.get_target_and_rebate_progress(
            period_start=period_start,
            period_end=period_end,
            preset=preset,
            as_of_date=as_of_date,
            window_mode=window_mode,
        )

    @server.tool(
        name="get_ar_and_fee_summary",
        description="查询应收欠款排行、账龄/核销覆盖与费用投产（费用缺失不影响应收；仅财务岗）。",
    )
    @_surface_zero_egress
    def get_ar_and_fee_summary(
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        top_n: int = 10,
    ) -> dict[str, Any]:
        return toolset.get_ar_and_fee_summary(
            period_start=period_start,
            period_end=period_end,
            preset=preset,
            as_of_date=as_of_date,
            top_n=top_n,
        )

    @server.tool(
        name="get_sales_rep_performance",
        description="查询团队与业务员净销、开单门店和排名；业务员经 RLS 仅见本人且无成本毛利。",
    )
    @_surface_zero_egress
    def get_sales_rep_performance(
        period_start: str = "",
        period_end: str = "",
        preset: str = "",
        as_of_date: str = "",
        rep_name: str = "",
        top_n: int = 15,
    ) -> dict[str, Any]:
        return toolset.get_sales_rep_performance(
            period_start=period_start,
            period_end=period_end,
            preset=preset,
            as_of_date=as_of_date,
            rep_name=rep_name,
            top_n=top_n,
        )

    @server.tool(
        name="compare_periods_or_entities",
        description=(
            "对比期间环比/自定义基期或区域、品牌关键词、品类、门店；未满整月附上月同天数 MTD。"
        ),
    )
    @_surface_zero_egress
    def compare_periods_or_entities(
        mode: str,
        left: str = "",
        right: str = "",
        period_start: str = "",
        period_end: str = "",
        as_of_date: str = "",
        baseline_start: str = "",
        baseline_end: str = "",
    ) -> dict[str, Any]:
        return toolset.compare_periods_or_entities(
            mode=mode,
            left=left,
            right=right,
            period_start=period_start,
            period_end=period_end,
            as_of_date=as_of_date,
            baseline_start=baseline_start,
            baseline_end=baseline_end,
        )

    @server.tool(
        name="get_data_completeness_audit",
        description="审计销售/退货/成本/库存效期及财务应收应付覆盖，所有缺口均给 pending 原因。",
    )
    @_surface_zero_egress
    def get_data_completeness_audit(
        period_start: str = "",
        period_end: str = "",
        as_of_date: str = "",
    ) -> dict[str, Any]:
        return toolset.get_data_completeness_audit(
            period_start=period_start,
            period_end=period_end,
            as_of_date=as_of_date,
        )

    @server.tool(
        name="get_roi_analysis",
        description=(
            "财务专属自费活动增量 ROI；复用活动/基期/T+N 确定性引擎，"
            "泛财务或单品口径只返回范围与证据缺口。"
        ),
    )
    @_surface_zero_egress
    def get_roi_analysis(
        analysis_scope: str = "general_financial",
        campaign_id: str = "",
        campaign_start: str = "",
        campaign_end: str = "",
        baseline_start: str = "",
        baseline_end: str = "",
        t_plus_days: int = 3,
        product_ids: list[int] | None = None,
        customer_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        return toolset.get_roi_analysis(
            analysis_scope=analysis_scope,
            campaign_id=campaign_id,
            campaign_start=campaign_start,
            campaign_end=campaign_end,
            baseline_start=baseline_start,
            baseline_end=baseline_end,
            t_plus_days=t_plus_days,
            product_ids=product_ids,
            customer_ids=customer_ids,
        )

    return server


def run_mcp_server(
    *,
    transport: Literal["stdio", "streamable-http"] = "stdio",
    host: str = "127.0.0.1",
    port: int = 8100,
    web_base_url: str = "http://127.0.0.1:8000",
    config_dir: Path | None = None,
) -> int:
    """运行商贸Bot 只读 MCP 服务（stdio 或 streamable-http）。"""
    if transport == "stdio":
        if not (os.getenv("SMB_API_TOKEN") or "").strip():
            print(
                "提示：未检测到环境变量 SMB_API_TOKEN；"
                "请在 WorkBuddy/Claude MCP 配置的 env 中填入个人只读密钥后再调用工具。",
                file=sys.stderr,
                flush=True,
            )
        server = create_shangmao_mcp_server(
            enable_http_auth=False,
            default_web_base_url=web_base_url,
            config_dir=config_dir,
        )
        server.run(transport="stdio")
        return 0

    import uvicorn
    from mcp.server.transport_security import TransportSecuritySettings

    from shangmao.auth.network_info import build_lan_allowed_hosts
    from shangmao.config import Settings
    from shangmao.security.startup_guard import (
        StartupSecurityError,
        is_loopback_host,
        validate_serve_startup,
    )

    transport_sec: TransportSecuritySettings | None = None
    if not is_loopback_host(host):
        try:
            validate_serve_startup(
                settings=Settings(),
                host=host,
                demo_mode=(os.getenv("SMB_DEMO_MODE") == "1"),
                local_tenant=None,
                has_non_demo_data_fn=lambda: False,
            )
        except (ValueError, StartupSecurityError) as exc:
            print(f"MCP 服务启动安全校验失败：\n{exc}", file=sys.stderr)
            return 2
        lan_hosts = build_lan_allowed_hosts(config_dir=config_dir)
        allowed_patterns: list[str] = []
        for h in lan_hosts:
            allowed_patterns.append(h)
            if ":" not in h:
                allowed_patterns.append(f"{h}:*")
        transport_sec = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed_patterns,
        )

    resource_url = f"http://{host}:{port}/mcp"
    server = create_shangmao_mcp_server(
        enable_http_auth=True,
        resource_server_url=resource_url,
        default_web_base_url=web_base_url,
        config_dir=config_dir,
    )
    starlette_app = server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=transport_sec,
        host=host,
    )
    print(f"啄客AI 只读 MCP（streamable-http）监听 {resource_url}", flush=True)
    uvicorn.run(starlette_app, host=host, port=port)
    return 0


__all__ = [
    "ShangmaoMcpToolset",
    "ShangmaoTokenVerifier",
    "create_shangmao_mcp_server",
    "run_mcp_server",
]
