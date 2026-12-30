"""Phase 3 核心业务逻辑引擎单元测试回归（BL-05, BL-07, BL-13, BL-19, BL-20, BL-21, BL-24）。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import sys
from datetime import date

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from shangmao import cli
from shangmao.actions.loop import RoleHomeReport, RoleHomeTodoItem
from shangmao.diagnosis.models import CaseGrain
from shangmao.diagnosis.people_supply_skill import (
    PeopleSupplyCaseInput,
    diagnose_sales_org_incentive_supply,
)
from shangmao.im.notes import _extract_reassign_target
from shangmao.im.v2_commands import render_today_todos_text
from shangmao.im.webhooks import _append_query_params, _dingtalk_sign
from shangmao.mcp_server.server import _surface_zero_egress
from shangmao.ontology.attribution import AttributionResult
from shangmao.ontology.links import validate_safe_regex
from shangmao.orchestrator.meeting_fsm import Conclusion
from shangmao.scheduler.jobs import _VOLATILE_METRIC_RE
from shangmao.semantic.gross_margin_waterfall import _extract_brand

pytestmark = pytest.mark.unit


def test_bl05_people_supply_equal_daily_rate_window_not_flagged() -> None:
    """BL-05：基期 60 天 12 单 vs 近 30 天 6 单（同为 0.20 单/天），不得误判主动控供。"""
    grain = CaseGrain(
        store_canonical_key="S-STEADY",
        store_display_name="稳态健康店",
        canonical_sku="ALL",
        pack_key="ALL",
        sku_display_name="全品",
        category="ALL",
        channel="terminal",
        channel_pattern="terminal",
        window_start=date(2026, 8, 1),
        window_end=date(2026, 9, 1),
    )
    inp = PeopleSupplyCaseInput(
        case_id="case-steady",
        grain=grain,
        current_rep_user_id="rep-1",
        assignment_changed_within_days=None,
        prior_rep_user_id=None,
        store_baseline_orders=12,
        store_current_orders=6,
        days_since_last_store_order=4,
        rep_other_active_stores_baseline=10,
        rep_other_active_stores_current=10,
        ar_balance_cents=90_000,
        credit_limit_cents=None,
        baseline_monthly_sales_cents=300_000,
        baseline_window_days=60,
        current_window_days=30,
    )
    report = diagnose_sales_org_incentive_supply(inp, role="boss")
    assert report.current_judgment.status != "supported"
    assert report.current_judgment.fault_stage != "ar_pressure_suppression"


def test_bl07_dingtalk_sign_no_double_url_encoding() -> None:
    """BL-07：钉钉签名仅由 urlencode 编码一次，严禁 %2F 变 %252F。"""
    ts_ms = 1700000000000
    secret = "SECtestsecret123456"
    sig = _dingtalk_sign(ts_ms, secret)
    expected_raw = base64.b64encode(
        hmac.new(
            secret.encode("utf-8"),
            f"{ts_ms}\n{secret}".encode(),
            digestmod=hashlib.sha256,
        ).digest()
    ).decode("utf-8")
    assert sig == expected_raw
    url = _append_query_params(
        "https://oapi.dingtalk.com/robot/send?access_token=tok1",
        {"timestamp": str(ts_ms), "sign": sig},
    )
    assert "%25" not in url


def test_bl13_extract_brand_all_supported_tag_formats() -> None:
    """BL-13：支持 brand:/brand=/品牌:/品牌=/品牌： 全部五种写法。"""
    assert _extract_brand(["brand:BrandA"]) == "BrandA"
    assert _extract_brand(["brand=BrandB"]) == "BrandB"
    assert _extract_brand(["品牌:中国好茶"]) == "中国好茶"
    assert _extract_brand(["品牌=天山乳品"]) == "天山乳品"
    assert _extract_brand(["品牌：青禾饮品"]) == "青禾饮品"
    assert _extract_brand(["other_tag"]) == "未标品牌"
    assert _extract_brand(None) == "未标品牌"


def test_bl18_attribution_result_allows_none_for_incomplete_coverage() -> None:
    """BL-18：NULL != 0，缺覆盖期禁止强行填 0 与 -100%。"""
    res = AttributionResult(
        current_period=("2026-09-01", "2026-10-01"),
        baseline_period=("2026-08-01", "2026-09-01"),
        sku="SKU-1",
        current_cents=None,
        baseline_cents=10_000,
        delta_cents=None,
        change_pct=None,
        threshold_pct=15.0,
        conclusion=Conclusion.INSUFFICIENT_EVIDENCE,
    )
    assert res.current_cents is None
    assert res.delta_cents is None
    assert res.change_pct is None


def test_bl20_mcp_surfaces_business_errors_and_cli_handles_permission_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """BL-20：MCP 业务/权限异常透传 ToolError；CLI 权限拒绝打印友好提示返回 2。"""

    @_surface_zero_egress
    def _deny() -> dict[str, str]:
        raise PermissionError("业务员无权执行全盘沙盘")

    @_surface_zero_egress
    def _bad_arg() -> dict[str, str]:
        raise ValueError("period 须为 YYYY-MM")

    @_surface_zero_egress
    def _missing() -> dict[str, str]:
        raise LookupError("行动 #99 不存在")

    with pytest.raises(ToolError, match="业务员无权执行全盘沙盘"):
        _deny()
    with pytest.raises(ToolError, match="period 须为 YYYY-MM"):
        _bad_arg()
    with pytest.raises(ToolError, match="行动 #99 不存在"):
        _missing()

    def _raise_perm(*_a: object, **_kw: object) -> int:
        raise PermissionError("当前岗位 sales 无权运行沙盘")

    monkeypatch.setattr(cli, "_run_v2_cmd", _raise_perm)
    monkeypatch.setattr(
        sys,
        "argv",
        ["smb", "v2", "whatif-sandbox", "--tenant", "t1", "--period", "2026-11", "--role", "sales"],
    )
    rc = cli.main()
    assert rc == 2
    err = capsys.readouterr().err
    assert "权限拒绝" in err
    assert "当前岗位 sales 无权运行沙盘" in err


def test_bl21_render_today_todos_text_conditional_command_hints() -> None:
    """BL-21：仅信号时提示 /accept，仅行动时提示 /ack /ignore，空列表不误导。"""
    sig_only = RoleHomeReport(
        role="boss",
        user_id="b1",
        as_of_date=date(2026, 11, 20),
        effective_push_cap=3,
        items=(
            RoleHomeTodoItem(
                item_kind="signal",
                ref_id=439,
                signal_code="sf_01",
                severity="critical",
                title="「华联超市」超账期欠款",
                detail="待处理",
                is_overdue=False,
                due_date=None,
                amount_cents=None,
                card_id=None,
            ),
        ),
        overflow_count=0,
    )
    txt_sig = render_today_todos_text(sig_only)
    assert "/accept <信号ID>" in txt_sig
    assert "/ack <行动ID>" not in txt_sig

    act_only = RoleHomeReport(
        role="sales",
        user_id="rep-a",
        as_of_date=date(2026, 11, 20),
        effective_push_cap=3,
        items=(
            RoleHomeTodoItem(
                item_kind="action",
                ref_id=12,
                signal_code="S5",
                severity="high",
                title="停购回访",
                detail="待处理",
                is_overdue=False,
                due_date=date(2026, 11, 23),
                amount_cents=None,
                card_id="SC-05",
            ),
        ),
        overflow_count=0,
    )
    txt_act = render_today_todos_text(act_only)
    assert "/ack <行动ID>" in txt_act
    assert "/accept <信号ID>" not in txt_act


def test_bl24_validate_safe_regex_blocks_invalid_and_redos() -> None:
    """BL-24②：非法正则与灾难回溯特征均抛出 ValueError 而非崩溃 PatternError。"""
    with pytest.raises(ValueError, match="语法错误"):
        validate_safe_regex("[unclosed")
    with pytest.raises(ValueError, match="嵌套量词"):
        validate_safe_regex("(a+)+$")


def test_bl16_volatile_metric_regex_strips_currency_and_commas() -> None:
    """BL-16：千分位 ¥1,234.56 与 ¥2,345.67 归一同指纹，不因金额波动重复建信号。"""
    s1 = _VOLATILE_METRIC_RE.sub("#", "应收累计 ¥1,234.56 超授信 200.00元")
    s2 = _VOLATILE_METRIC_RE.sub("#", "应收累计 ¥9,876.54 超授信 5,432.10元")
    assert s1 == s2
    assert "¥" not in s1
    assert "," not in s1


def test_bl19_extract_reassign_target_ignores_non_store_phrases() -> None:
    """BL-19：'改为明天送/改到下周三/改善陈列后动销好' 不误判改记，仅显式店名改记命中。"""
    for txt in (
        "改为明天送",
        "改到下周三",
        "改善陈列后动销好",
        "改天去顺发超市送货",
        "改进陈列，下周补货",
    ):
        assert _extract_reassign_target(txt) is None
    assert _extract_reassign_target("改顺发超市") == "顺发超市"
    assert _extract_reassign_target("改记到 顺发超市") == "顺发超市"
