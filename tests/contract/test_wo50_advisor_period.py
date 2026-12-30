"""按半个月的合成账检查问答与筛选。不借助月末恰好有数据的演示库。"""
import csv

import pytest
from fastapi.testclient import TestClient

from shangmao.api import ai_advisor
from shangmao.api.app import create_app
from shangmao.connectors.auto_fetch import import_existing_bundle

pytestmark = pytest.mark.contract


@pytest.fixture
def ledger(seed, tmp_path, monkeypatch):
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo50-local-only")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo50-test-only-synth-link-secret-000")
    with (tmp_path / "sales.csv").open("w", newline="", encoding="utf-8-sig") as out:
        writer = csv.writer(out)
        writer.writerow([
            "order_id", "order_date", "store_id", "store_name", "sku_id", "sku_name", "quantity",
            "amount", "unit_price", "return_quantity", "return_amount", "unit_basis",
        ])
        for i, (day, sku, amount) in enumerate([
            ("2026-11-07", "2026", 10),
            ("2026-11-29", "A7", 20),
            ("2026-11-30", "A7", 40),
            ("2026-12-06", "2026", 80),
        ]):
            writer.writerow([f"ORD-{i}", day, "S1", "测试店", sku, f"测试品{i % 2}",
                             1, amount, amount, 0, 0, "袋"])
    with seed.session() as session:
        assert import_existing_bundle(
            tmp_path, system="zhoupu", tenant_id=seed.tenant_id, session=session
        ).ok
    ai_advisor.reset_advisor_rate_limits()
    with TestClient(create_app(local_identity=(seed.tenant_id, "boss", "boss"))) as client:
        client.auth = ("boss", "wo50-local-only")
        yield client
    ai_advisor.reset_advisor_rate_limits()


def _ask(client, question, **filters):
    res = client.post(
        "/api/workbench/advisor/chat", params=filters, headers={"X-SMB-CSRF": "1"},
        json={"message": question, "advisor_channel": "local", "allow_llm_polish": False},
    )
    assert res.status_code == 200, res.text
    return res.json()


@pytest.mark.parametrize(
    ("days", "start", "amount"), [(7, "2026-11-30", 120), (30, "2026-11-07", 150)]
)
def test_partial_month_question_matches_preset_and_ui(ledger, days, start, amount):
    from datetime import date, datetime
    from zoneinfo import ZoneInfo

    boot = ledger.get("/api/workbench/bootstrap").json()["filters"]
    ui = {"period_start": boot["default_period_start"], "period_end": boot["default_period_end"]}
    today_sh = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    # WO-57 B1.1：进行中自然月默认收束至实际可证截数次日（2026-12-07），历史完整月保持 2027-01-01
    expected_end = (
        "2026-12-07" if date(2026, 12, 1) <= today_sh < date(2026, 12, 31) else "2027-01-01"
    )
    assert ui == {"period_start": "2026-12-01", "period_end": expected_end}
    selected = _ask(ledger, "本期净销售额是多少？", preset=f"{days}d")
    assert f"{amount}.00" in selected["reply"]
    for params in ({}, ui):
        asked = _ask(ledger, f"近{days}天的净销售额是多少？", **params)
        assert asked["query_scope"] == selected["query_scope"]
        assert asked["query_scope"]["period_start"] == start
        assert asked["query_scope"]["period_end"] == "2026-12-07"
        assert asked["metrics"] == selected["metrics"]
        assert f"{start} ~ 2026-12-06" in asked["reply"]
        assert "2026-12-07" not in asked["reply"]


def test_historical_and_empty_selection_keep_their_scope(ledger):
    historic = _ask(
        ledger, "近7天的净销售额是多少？", period_start="2026-11-01", period_end="2026-12-01",
        as_of_date="2026-11-29",
    )
    assert historic["query_scope"]["period_end"] == "2026-11-30"
    assert "20.00" in historic["reply"]
    assert not _ask(ledger, "本期净销售额是多少？", period_start="2027-01-01",
                    period_end="2027-02-01")["metrics"]
    assert not _ask(ledger, "12月8日净销售额是多少？")["metrics"]


def test_year_does_not_select_a_single_numeric_sku(ledger):
    month = _ask(ledger, "2026年11月净销售额是多少？")
    assert month["query_scope"]["sku"] is None
    assert "70.00" in month["reply"]
    assert "2026-11-01 ~ 2026-11-30" in month["reply"]
    assert _ask(ledger, "2026年11月商品A7净销售额是多少？")["query_scope"]["sku"] == "A7"
    assert _ask(ledger, "2026-11-30净销售额是多少？")["query_scope"]["sku"] is None
    assert _ask(ledger, "2026年11月净销售额是多少？", sku="A7")["query_scope"]["sku"] == "A7"


def test_numeric_sku_requires_a_whole_code(ledger, seed):
    from sqlalchemy import text

    with seed.session() as session, session.begin():
        session.execute(
            text("UPDATE std_products SET sku='20', base_category='26', name='A2026' "
                 "WHERE tenant_id=:t AND sku='A7'"),
            {"t": seed.tenant_id},
        )
    assert _ask(ledger, "2026年11月净销售额是多少？")["query_scope"]["sku"] is None
    hit = _ask(ledger, "商品编码2026的净销售额是多少？")
    assert hit["query_scope"]["sku"] == "2026"
    assert hit["query_scope"]["category"] is None
    other = _ask(ledger, "商品A2026的净销售额是多少？")
    assert other["query_scope"]["sku"] == "20"
    assert other["query_scope"]["category"] is None
    assert "80.00" in hit["reply"]


@pytest.mark.parametrize("month", ["2026-11", "2026/11", "2026 年 11 月"])
def test_numeric_month_preserves_explicit_sku(ledger, month):
    all_sales = _ask(ledger, f"{month} 净销售额是多少？")
    assert all_sales["query_scope"]["sku"] is None
    assert all_sales["query_scope"]["period_start"] == "2026-11-01"
    assert "70.00" in all_sales["reply"]
    single = _ask(ledger, f"{month} SKU 2026 的净销售额是多少？")
    assert single["query_scope"]["sku"] == "2026"
    assert "10.00" in single["reply"]


def test_rolling_window_preserves_explicit_sku(ledger):
    single = _ask(ledger, "近30天 SKU  2026 净销售额是多少？")
    assert single["query_scope"]["sku"] == "2026"
    assert "90.00" in single["reply"]
