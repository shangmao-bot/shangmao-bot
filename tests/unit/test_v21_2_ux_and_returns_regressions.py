"""V2.1.2 回归测试：舟谱内置常规退货拆分、三态纠偏、MCP 端口与驾驶舱去噪。"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

from openpyxl import Workbook

from shangmao.api.cockpit_auth import ViewerContext
from shangmao.connectors.adapters.zhoupu import load_zhoupu_package
from shangmao.connectors.manifest import load_manifest
from shangmao.ingest.tabular_importer import parse_cents, parse_qty
from shangmao.mcp_server.tools import ShangmaoMcpToolset
from shangmao.semantic.gross_margin_waterfall import (
    GrossMarginWaterfallReport,
    MissingCostDisclosure,
)


def _write_xlsx(path: Path, title: str, rows: list[list[object]]) -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = title
    for r in rows:
        ws.append(r)
    wb.save(path)


def test_zhoupu_inline_regular_returns_split_and_complete_coverage(tmp_path: Path) -> None:
    """舟谱品牌销售明细含「常规退货」负结算行时，原生拆入 std_returns 并点亮退货覆盖。"""
    zp_m = load_manifest(Path("configs/connectors/zhoupu-erp/manifest.yaml"))
    headers: list[object] = [
        "商品名称", "品牌", "类别", "条码", "客户名称", "片区", "渠道", "业务员", "仓库",
        "结算数量", "结算价", "结算金额", "订单编号", "结算单编号", "订单时间", "结算时间",
        "业务属性", "标签", "整单备注", "明细备注",
    ]
    d = tmp_path / "zp_inline_ret"
    d.mkdir()
    rows: list[list[object]] = [
        ["品牌销售明细"], [], [], headers,
        [
            "合成清茶", "清茶", "饮品", "6900000000011", "合成甲店", "城东片区", "便利店",
            "张测试", "主仓", 10, 10.00, 100.00, "XD-301", "JS-301",
            "2026-10-10 09:00:00", "2026-10-10 10:00:00", "常规销售", "", "", "",
        ],
        [
            "合成清茶", "清茶", "饮品", "6900000000011", "合成甲店", "城东片区", "便利店",
            "张测试", "主仓", 2, -10.00, -20.00, "XD-302", "JS-302",
            "2026-10-11 09:00:00", "2026-10-11 10:00:00", "常规退货", "", "", "",
        ],
        # 空数量纯金额常规退货行
        [
            "合成绿茶", "绿茶", "饮品", "6900000000022", "合成乙店", "城西片区", "便利店",
            "张测试", "主仓", "", -5.00, -5.00, "XD-303", "JS-303",
            "2026-10-11 10:00:00", "2026-10-11 11:00:00", "常规退货", "", "", "",
        ],
        [
            "总计", "", "", "", "", "", "", "", "", 8, "", 75.00,
            "", "", "", "", "", "", "", "",
        ],
    ]
    _write_xlsx(d / "品牌销售明细_202610.xlsx", "品牌销售明细", rows)
    res = load_zhoupu_package(d, tenant_id="t-zp-ret-v212", manifest=zp_m)
    assert res.package is not None, res.pre_errors
    assert res.pre_errors == []

    # 正向销售 100.00，标准退货 25.00，净销精确等于 75.00
    assert res.reconciliation_receipt["source_totals"]["control_sales_amount_yuan"] == "100.00"
    assert res.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] == "25.00"
    assert len(res.package.tables["sales_order_lines"]) == 1
    assert len(res.package.tables["return_lines"]) == 2
    assert len(res.package.tables["returns"]) == 2
    assert len(res.package.tables["sales_orders"]) == 1

    ret_cents = sum(
        parse_qty(ln["trade_qty"], "q") * Decimal(parse_cents(ln["trade_unit_price"], "p"))
        for ln in res.package.tables["return_lines"]
    )
    assert ret_cents == Decimal(2500)

    # 覆盖全部销售与退货业务日
    cov = {
        c["business_date"]: c["status"]
        for c in res.package.coverage
        if c["domain"] == "returns"
    }
    assert cov == {"2026-10-10": "complete", "2026-10-11": "complete"}


def test_waterfall_locked_zero_coverage_omits_zero_placeholders() -> None:
    """V2 毛利瀑布锁定且无已核成本销售额时，to_internal_payload 金额为 None 而非 0 占位。"""
    rep = GrossMarginWaterfallReport(
        split_dimension="category",
        baseline_period="2026-10",
        current_period="2026-11",
        computable=False,
        status="locked_insufficient_cost_coverage",
        baseline_sales_cents=0,
        current_sales_cents=0,
        baseline_gross_margin_cents=0,
        current_gross_margin_cents=0,
        delta_gross_margin_cents=0,
        baseline_margin_rate=None,
        current_margin_rate=None,
        scale_effect_cents=None,
        mix_effect_cents=None,
        margin_rate_effect_cents=None,
        scale_effect_exact=None,
        mix_effect_exact=None,
        margin_rate_effect_exact=None,
        rounding_adjustment_cents=0,
        cross_period_reversal_count=0,
        cross_period_reversal_cents=0,
        unlinked_reversal_count=0,
        invalid_line_count=0,
        unconfirmed_order_count=0,
        excluded_missing_cost_disclosure=MissingCostDisclosure(
            baseline_missing_cost_line_count=10,
            current_missing_cost_line_count=12,
        ),
        bucket_labels=(),
        bucket_details=(),
        disclosures=("全量缺成本锁定",),
    )
    payload = rep.to_internal_payload()
    assert payload["computable"] is False
    assert payload["baseline_sales_cents"] is None
    assert payload["current_sales_cents"] is None
    assert payload["baseline_gross_margin_cents"] is None
    assert payload["current_gross_margin_cents"] is None
    assert payload["delta_gross_margin_cents"] is None
    assert payload["rounding_adjustment_cents"] is None


def test_mcp_cockpit_links_inherits_port_and_filters_proxy_ips(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """MCP get_cockpit_links 继承真实端口且过滤 198.18.* 与 169.254.* 虚拟地址。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setattr(
        "shangmao.mcp_server.tools.detect_lan_ipv4_addresses",
        lambda: ["198.18.0.1", "169.254.12.3", "192.168.1.88"],
    )
    viewer = ViewerContext(
        tenant_id="t-mcp-port",
        user_id="boss1",
        role="boss",
        is_demo=False,
        auth_method="api_token",
    )
    toolset = ShangmaoMcpToolset(
        lambda: viewer,
        config_dir=tmp_path,
        default_web_base_url="http://127.0.0.1:19383",
    )
    out = toolset.get_cockpit_links()
    links = out["links"]
    assert links["lan_urls"] == ["http://192.168.1.88:19383/cockpit"]
    assert links["lan_mobile_urls"] == ["http://192.168.1.88:19383/m"]
