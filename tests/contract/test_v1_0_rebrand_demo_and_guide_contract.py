"""啄客AI v1.0 契约测试：品牌升级、参谋鸟矢量 Logo、去公司名全功能演示版与双读者手册。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import shangmao
from shangmao.api.app import create_app
from shangmao.demo import seed_demo

REPO_ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.contract


def test_v1_brand_logo_and_dual_reader_guide_surface() -> None:
    """校验啄客AI品牌名、参谋鸟矢量 Logo、全前端去旧名及双读者部署手册完整无占位符。"""
    import tomllib

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert shangmao.__version__ == pyproject["project"]["version"]
    assert shangmao.BRAND_NAME == "啄客AI"
    assert shangmao.BRAND_SLOGAN == "经销商生意洞察管家"
    assert shangmao.BRAND_ENDORSEMENT == "新经销旗下AI产品"

    guide = REPO_ROOT / "啄客AI_项目说明与AI自动部署指南.md"
    assert guide.is_file()
    guide_txt = guide.read_text(encoding="utf-8")
    assert "第一部分：给经销商老板" in guide_txt
    assert "第二部分：给 AI 助手看" in guide_txt
    assert "Windows" in guide_txt
    assert "PowerShell" in guide_txt
    assert "https://github.com/shangmao-bot/shangmao-bot.git" in guide_txt
    assert "shangmao-bot/shangmao-bot" in guide_txt
    assert "热更新" in guide_txt
    assert "自动脱敏" in guide_txt
    assert "PLACEHOLDER" not in guide_txt

    # 校验首页总览已统一预警入口，不再渲染重复的旧版「重点预警」手风琴
    cockpit_app_js = (
        REPO_ROOT / "src" / "shangmao" / "api" / "static" / "cockpit" / "app.js"
    ).read_text(encoding="utf-8")
    assert "经营预警雷达（统一入口" in cockpit_app_js
    assert "${buildAlertAccordion(alerts)}" not in cockpit_app_js

    for asset in (
        "src/shangmao/api/static/brand/logo-mark.svg",
        "src/shangmao/api/static/brand/logo-favicon.svg",
        "docs/assets/logo-mark.svg",
        "docs/assets/logo-favicon.svg",
        "docs/assets/logo-banner.svg",
    ):
        svg_txt = (REPO_ROOT / asset).read_text(encoding="utf-8")
        assert "<svg" in svg_txt
        assert "</svg>" in svg_txt

    app = create_app()
    with TestClient(app) as client:
        for path in (
            "/favicon.ico",
            "/static/brand/logo-mark.svg",
            "/static/brand/logo-favicon.svg",
        ):
            resp = client.get(path)
            assert resp.status_code == 200, path
            assert "image/svg+xml" in resp.headers.get("content-type", "")
            assert "<svg" in resp.text

        for page in ("/login", "/setup", "/qr-login", "/cockpit?demo=1", "/m?demo=1", "/v2?demo=1"):
            resp = client.get(page)
            assert resp.status_code == 200, page
            assert "啄客AI" in resp.text, page
            assert "商贸Bot" not in resp.text, page
            assert "经销商AI参谋" not in resp.text, page
            assert "/static/brand/logo-favicon.svg" in resp.text, page
            assert (
                "/static/brand/logo-mark.svg" in resp.text
                or "/static/brand/logo-mark-light.svg" in resp.text
            ), page


def test_v1_rich_anonymized_demo_lights_up_all_tabs_alerts_and_waterfall(
    seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """校验去公司名全功能可视化演示版：12 视角全亮、5 引擎预警与 V2 毛利瀑布均生效。

    WO-58 新增「商圈洞察」页签后演示版可见视角 11 -> 12。
    """
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", "v1-demo-contract-link-secret-0123456789")

    with seed.session() as session, session.begin():
        b1 = seed_demo(session)
    with seed.session() as session, session.begin():
        b2 = seed_demo(session)
    assert b1 == b2

    app = create_app()
    with TestClient(app) as client:
        bs = client.get("/api/workbench/bootstrap?demo=1")
        assert bs.status_code == 200
        tabs = bs.json()["tabs"]
        assert len(tabs) == 12
        assert all(t["status"] == "ready" for t in tabs), [(t["id"], t["status"]) for t in tabs]

        al = client.get("/api/workbench/alerts?demo=1")
        assert al.status_code == 200
        al_data = al.json()
        assert al_data["summary"]["active_count"] >= 8
        cats = {c["label"]: c["count"] for c in al_data["categories"]}
        assert cats.get("核心利润大户掉单", 0) >= 1
        assert cats.get("真临期卖不完抢救", 0) >= 1
        assert cats.get("价格倒挂与毛利骤降", 0) >= 1
        assert cats.get("账面过期死货核销", 0) >= 1
        assert cats.get("团队片区掉单异动", 0) >= 1

        wf = client.get(
            "/api/v2/gross-margin-waterfall?baseline_period=2026-08&current_period=2026-09&demo=1"
        )
        assert wf.status_code == 200
        wf_data = wf.json()
        assert wf_data["status"] == "computed"
        assert wf_data["computable"] is True

        # 校验首页 6 板块体检、仓配时效实数、机会门店、盘点差异、冻结快照与 8/8 场景全亮
        ov = client.get("/api/workbench/overview?demo=1").json()["data"]
        assert ov["fulfillment_summary"]
        assert ov["fulfillment_summary"]["delivery_count"] > 0
        assert ov["fee_summary"]
        assert ov["fee_summary"]["total_fee_cents"] > 0
        assert ov["stock_summary"]["expired_dead_stock_lots"] >= 3

        op = client.get("/api/workbench/operations?demo=1").json()["data"]
        fc = op["fulfillment_card"]
        assert fc["available"] is True
        assert fc["delivery_count"] > 0
        assert fc["same_day_rate_pct"] is not None
        assert len(fc["delay_buckets"]) == 4
        assert len(fc["warehouse_breakdown"]) >= 2

        pr = client.get("/api/workbench/products?demo=1").json()["data"]
        assert len(pr["opportunity_stores"]) >= 4
        assert all(o.get("dim_node_name") for o in pr["opportunity_stores"])
        assert len(pr["sku_gap_opportunity_stores"]) >= 5

        fn = client.get("/api/workbench/finance?demo=1").json()["data"]
        assert len(fn["frozen_snapshots"]) >= 4
        assert len(fn["recalc_diffs"]) >= 1

        proc = client.get("/api/workbench/procurement?demo=1").json()["data"]
        assert all(
            it["product_name"] != it["sku"]
            for it in proc["expired_dead_stock"]["items"]
        )

        # 校验仓配履约、单品费用 ROI、本体维度、归因现场事实与 V2 今日要办全部无缺失
        ful = client.get("/api/workbench/fulfillment?demo=1").json()["data"]
        assert ful["kpi"]["shipped_base_qty"] is not None
        assert ful["kpi"]["fulfill_rate_pct"] is not None
        assert all(c["expected"] is not None for c in ful["count_differences"])
        exp = client.get("/api/workbench/expenses-roi?demo=1").json()["data"]
        assert len(exp["sku_roi"]) >= 6
        ont = client.get("/api/workbench/data-ontology?demo=1").json()["data"]
        assert len(ont["dimensions"]) >= 2
        assert all(s["status"] == "ready" for s in ont["scenarios"]), ont["scenarios"]
        attr = client.get("/api/workbench/attribution?demo=1").json()
        assert len(attr["verified_facts"]) >= 2
        v2_today = client.get("/api/v2/today-actions?demo=1").json()
        assert len(v2_today["items"]) >= 3

        # 核对演示数据与双读者手册本身 100% 通过公开面脱敏扫描
        checker = REPO_ROOT / "scripts" / "check_public_surface.py"
        if checker.is_file():
            res = subprocess.run(
                [sys.executable, str(checker), str(REPO_ROOT / "src" / "shangmao")],
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode == 0, res.stdout
