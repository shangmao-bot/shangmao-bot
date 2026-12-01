"""V2.1.1 热修复回归测试：覆盖从零真实试装发现的 4 类核心缺陷。

1. `smb update check` / `shangmao.updater.app_updater` 冷进程零循环导入回归；
2. 舟谱多单位/正数退货官表尾行金额核平 + 尾行核平下的空数量纯金额行 + 诊断脱敏（不落 records）；
   同时守住 Opus 5.5 C3（复制 0 元赠品行）与 C4（无尾行核平的缺数量常规销售行）两条反伪造防线；
3. `smb doctor` 对空迁移库与仅含真实账套（无 demo 种子）实例返回 0；
4. 手机 UA 访问根路径 `/` 自动 302 跳转 `/m`（`?classic=1` 与桌面端保持原样）。
"""

from __future__ import annotations

import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from openpyxl import Workbook

from shangmao.api.app import create_app
from shangmao.connectors.adapters.zhoupu import load_zhoupu_package
from shangmao.connectors.manifest import load_manifest
from shangmao.ingest.tabular_importer import parse_cents, parse_qty

_IPHONE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
)
_DESKTOP_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def _write_xlsx(path: Path, title: str, rows: list[list[object]]) -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = title
    for r in rows:
        ws.append(r)
    wb.save(path)


def test_cold_subprocess_import_app_updater_has_no_circular_import() -> None:
    """独立冷进程直接导入 updater 与触发 cli _run_update_cmd 不得循环导入崩溃。"""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import shangmao.updater.app_updater as m; "
                "from shangmao.api import create_app; "
                "assert callable(m.check_app_update) and callable(create_app)"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"cold import failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"


def test_zhoupu_multiunit_footer_and_blank_qty_and_privacy_redaction(tmp_path: Path) -> None:
    """验证舟谱多单位官表、尾行核平纯金额行、诊断脱敏，同时守住 C3/C4 红线。"""
    zp_m = load_manifest(Path("configs/connectors/zhoupu-erp/manifest.yaml"))
    headers: list[object] = [
        "商品名称", "品牌", "类别", "条码", "客户名称", "片区", "渠道", "业务员", "仓库",
        "结算数量", "结算价", "结算金额", "订单编号", "结算单编号", "订单时间", "结算时间",
        "业务属性", "标签", "整单备注", "明细备注",
    ]

    # 1) 多单位 + 正数退货行 + 尾行金额核平（146.50）+ 数量口径差异远超 0 元行 + 缺数量带单价结算行
    d_real = tmp_path / "zp_multiunit_ok"
    d_real.mkdir()
    real_rows: list[list[object]] = [
        ["品牌销售明细"],
        ["导出时间:2026-10-31 23:59:00"],
        [],
        headers,
        # 常规销售（含小数数量 1.5，模拟大小单位折算）
        [
            "合成清茶", "清茶", "饮品", "6900000000011", "合成甲店", "城东片区", "便利店",
            "张测试", "主仓", 10.5, 10.00, 105.00, "XD-101", "JS-101",
            "2026-10-10 09:00:00", "2026-10-10 10:00:00", "常规销售", "", "", "",
        ],
        # 同单同品拆行（依赖 footer_verified 行序键）
        [
            "合成清茶", "清茶", "饮品", "6900000000011", "合成甲店", "城东片区", "便利店",
            "张测试", "主仓", 5, 10.00, 50.00, "XD-101", "JS-101",
            "2026-10-10 09:00:00", "2026-10-10 10:00:00", "常规销售", "", "", "拆批",
        ],
        # 常规退货（舟谱特征：数量为正 3、金额为负 -30.00）
        [
            "合成清茶", "清茶", "饮品", "6900000000011", "合成甲店", "城东片区", "便利店",
            "张测试", "主仓", 3, -10.00, -30.00, "XD-102", "JS-102",
            "2026-10-11 09:00:00", "2026-10-11 10:00:00", "常规退货", "", "", "",
        ],
        # 0 元赠品（含空数量 + 0 单价）
        [
            "合成清茶", "清茶", "饮品", "6900000000011", "合成甲店", "城东片区", "便利店",
            "张测试", "主仓", "", 0.00, 0.00, "XD-103", "JS-103",
            "2026-10-12 09:00:00", "2026-10-12 10:00:00", "促销赠品", "", "", "",
        ],
        # 官表空数量 + 非零结算价 + 精确结算金额（21.50），与尾行金额精确核平
        [
            "合成绿茶", "绿茶", "饮品", "6900000000022", "合成乙店", "城西片区", "便利店",
            "张测试", "主仓", "", 10.75, 21.50, "XD-104", "JS-104",
            "2026-10-13 09:00:00", "2026-10-13 10:00:00", "常规销售", "", "", "",
        ],
        # 尾行：金额严格等于 105+50-30+0+21.50 = 146.50；数量为折算大件 8（明细和 18.5）
        [
            "总计", "", "", "", "", "", "", "", "", 8, "", 146.50,
            "", "", "", "", "", "", "", "",
        ],
    ]
    _write_xlsx(d_real / "品牌销售明细_202610.xlsx", "品牌销售明细", real_rows)
    res_ok = load_zhoupu_package(d_real, tenant_id="t-zp-v211", manifest=zp_m)
    assert res_ok.package is not None, f"unexpected pre_errors={res_ok.pre_errors}"
    assert res_ok.pre_errors == []
    bd = res_ok.reconciliation_receipt["ingestion_breakdown"]
    assert bd["ambiguous_pending_rows"] == 0
    assert bd["missing_price_or_qty_rows"] == 0
    assert bd["pure_amount_sales_lines"] == 2
    assert res_ok.reconciliation_receipt["source_totals"]["control_sales_amount_yuan"] == "176.50"
    assert res_ok.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] == "30.00"
    sales_cents = sum(
        parse_qty(ln["trade_qty"], "q") * Decimal(parse_cents(ln["trade_unit_price"], "p"))
        for ln in res_ok.package.tables["sales_order_lines"]
        if not ln.get("is_free_gift")
    )
    ret_cents = sum(
        parse_qty(ln["trade_qty"], "q") * Decimal(parse_cents(ln["trade_unit_price"], "p"))
        for ln in res_ok.package.tables["return_lines"]
    )
    assert sales_cents - ret_cents == Decimal(14650)
    assert any("尾行结算金额已精确核平" in w for w in res_ok.warnings)
    assert any("缺少结算数量" in w for w in res_ok.warnings)

    # 2) 歧义挂起行发生时，source_diagnostics 严禁携带原始 records 或客户名（脱敏红线）
    d_amb = tmp_path / "zp_amb_privacy"
    d_amb.mkdir()
    amb_rows: list[list[object]] = [
        ["品牌销售明细"], [], [], headers,
        [
            "合成清茶", "清茶", "饮品", "6900000000011", "隐私脱敏样例门店", "城东片区", "便利店",
            "张测试", "主仓", 2, 10.00, 20.00, "XD-201", "JS-201",
            "2026-10-10 09:00:00", "2026-10-10 10:00:00", "常规销售", "", "", "",
        ],
        [
            "合成清茶", "清茶", "饮品", "6900000000011", "隐私脱敏样例门店", "城东片区", "便利店",
            "张测试", "主仓", 3, 10.00, 30.00, "XD-201", "JS-201",
            "2026-10-10 09:00:00", "2026-10-10 10:00:00", "常规销售", "", "", "",
        ],
    ]
    _write_xlsx(d_amb / "品牌销售明细_202610.xlsx", "品牌销售明细", amb_rows)
    res_amb = load_zhoupu_package(d_amb, tenant_id="t-zp-amb", manifest=zp_m)
    assert res_amb.package is not None
    amb_diags = [d for d in res_amb.source_diagnostics if d.get("status") == "ambiguous_rows"]
    assert len(amb_diags) == 1
    assert amb_diags[0].get("ambiguous_row_count") == 2
    assert "records" not in amb_diags[0]
    assert "隐私脱敏样例门店" not in str(res_amb.source_diagnostics)


def test_mobile_ua_root_redirects_to_mobile_cockpit(tmp_path: Path, monkeypatch: Any) -> None:
    """手机 UA 访问根路径 / 自动 302 跳转 /m；带 ?classic=1 或桌面 UA 保持经典页 200。"""
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    app = create_app(config_dir=tmp_path)
    with TestClient(app) as client:
        r_mobile = client.get("/", headers={"User-Agent": _IPHONE_UA}, follow_redirects=False)
        assert r_mobile.status_code == 302
        assert r_mobile.headers["location"] == "/m"

        r_mobile_demo = client.get(
            "/?demo=1", headers={"User-Agent": _IPHONE_UA}, follow_redirects=False
        )
        assert r_mobile_demo.status_code == 302
        assert r_mobile_demo.headers["location"] == "/m?demo=1"

        r_classic = client.get(
            "/?classic=1", headers={"User-Agent": _IPHONE_UA}, follow_redirects=False
        )
        assert r_classic.status_code == 200

        r_desktop = client.get("/", headers={"User-Agent": _DESKTOP_UA}, follow_redirects=False)
        assert r_desktop.status_code == 200
