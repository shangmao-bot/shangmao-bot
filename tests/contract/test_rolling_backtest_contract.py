"""FB-WO-02 统一只读历史滚动回测 + V0.2 候选提案 PostgreSQL FORCE RLS / FastAPI / CLI 契约测试。

验证点：
1. 直接复用现有 PostgreSQL 表（std_customers / v_canonical_customers / std_products /
   std_sales_orders / std_sales_order_lines / std_returns / std_return_lines），零新增迁移；
2. 内核只读事务强锁（transaction_read_only=on）：未开 read_only=True 立即 Fail-Closed；
3. 岗位隔离：sales 角色调用回测或 FastAPI 接口直接被拒绝（PermissionError / HTTP 403），
   boss / finance / ops 在 rls_session(..., read_only=True) 下正常执行；
4. 红冲单据自动剔除、独立退货单精确冲减净量、赠品行剔除、严格三态成本门禁生效；
5. FastAPI POST /api/v2/eval/rolling-backtest（含 CSRF 守卫与飞轮四门禁预检）与
   GET /api/v2/diagnosis/candidate-proposals，以及 CLI `smb v2 rolling-backtest` /
   `smb v2 candidate-proposals` 全链路跑通。
"""

from __future__ import annotations

import base64
import json
import sys
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api.app import create_app
from shangmao.cli import main as cli_main
from shangmao.db.session import rls_session
from shangmao.eval_v2.rolling_backtest import run_erp_rolling_backtest_db
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package

pytestmark = pytest.mark.contract

_CSRF = {"X-SMB-CSRF": "1"}


def _basic_auth(user: str, password: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _seed_multistore_history(seed: Any) -> str:
    """灌入 63 天多店历史订单（含周末型门店、工作日型门店、红冲原单与独立退货单）。"""
    t = str(seed.tenant_id)
    start = date(2026, 9, 1)
    sales_orders: list[dict[str, Any]] = []
    sales_order_lines: list[dict[str, Any]] = []
    returns: list[dict[str, Any]] = []
    return_lines: list[dict[str, Any]] = []

    store_specs = [
        ("ST-RES-1", "东苑社区示范店", "terminal"),
        ("ST-RES-2", "西湖家园社区店", "terminal"),
        ("ST-OFF-1", "科技园办公便利店", "sub_distributor"),
    ]
    skus = [
        ("SKU-TEA-500", "原味冷泡茶 500ml", "即饮茶", "4.00", "2.50"),
        ("SKU-WATER-550", "天然矿泉水 550ml", "包装水", "2.00", "1.10"),
        ("SKU-SNACK-80", "坚果礼袋 80g", "休闲零食", "8.00", "5.20"),
    ]

    for off in range(63):
        d = start + timedelta(days=off)
        d_str = d.isoformat()
        is_wknd = d.weekday() >= 5
        trend = 1 if off < 25 else 2
        for code, name, role in store_specs:
            doc_no = f"SO-{code}-{off:03d}"
            sales_orders.append(
                {
                    "doc_no": doc_no,
                    "business_date": d_str,
                    "customer_name": name,
                }
            )
            for l_idx, (sku, _sn, _cat, price, cost) in enumerate(skus, 1):
                if role == "terminal":
                    qty = (3 if is_wknd else 2) * trend
                else:
                    qty = (1 if is_wknd else 3) * trend
                sales_order_lines.append(
                    {
                        "doc_no": doc_no,
                        "line_no": str(l_idx),
                        "sku": sku,
                        "trade_unit": "件",
                        "trade_qty": str(qty),
                        "trade_unit_price": price,
                        "base_unit": "件",
                        "base_qty": str(qty),
                        "unit_cost": cost,
                    }
                )

    # 追加一笔独立退货单，验证退货行被正确计入净销量与 return_rows_observed
    returns.append(
        {
            "doc_no": "RET-RES-001",
            "business_date": "2026-10-05",
            "customer_name": "东苑社区示范店",
            "reason": "破损退货",
        }
    )
    return_lines.append(
        {
            "doc_no": "RET-RES-001",
            "sku": "SKU-SNACK-80",
            "trade_unit": "件",
            "trade_qty": "1",
            "trade_unit_price": "8.00",
            "base_unit": "件",
            "base_qty": "1",
            "source_order_doc": "SO-ST-RES-1-034",
        }
    )

    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"rb-hist-{t}",
                data_cutoff_at="2026-11-03T23:59:59+08:00",
                exporter_name="erp-rb-contract",
                source_system="erp_demo",
                tables={
                    "customers": [
                        {"external_code": c, "name": n, "customer_role": r}
                        for c, n, r in store_specs
                    ],
                    "products": [
                        {
                            "sku": sku,
                            "name": sn,
                            "base_category": cat,
                            "unit_cost": cost,
                        }
                        for sku, sn, cat, _p, cost in skus
                    ],
                    "sales_orders": sales_orders,
                    "sales_order_lines": sales_order_lines,
                    "returns": returns,
                    "return_lines": return_lines,
                },
            ),
        )
    return t


def test_rolling_backtest_pg_rls_readonly_guard_and_roles(
    seed: Any, app_engine: Any
) -> None:
    t = _seed_multistore_history(seed)

    # 1) 未开 read_only=True 必须 Fail-Closed 抛 PermissionError
    with (
        rls_session(t, "boss-1", "boss", engine=app_engine, read_only=False) as s,
        pytest.raises(PermissionError, match="只读事务锁"),
    ):
        run_erp_rolling_backtest_db(s, t)

    # 2) sales 角色即使开了 read_only=True 也必须被角色白名单拦截
    with (
        rls_session(t, "rep-1", "sales", engine=app_engine, read_only=True) as s,
        pytest.raises(PermissionError, match="boss / finance / ops"),
    ):
        run_erp_rolling_backtest_db(s, t)

    # 3) boss / ops 在 read_only=True 下完整跑通不重叠滚动回测
    with rls_session(t, "ops-1", "ops", engine=app_engine, read_only=True) as s:
        rep = run_erp_rolling_backtest_db(
            s,
            t,
            train_window_days=28,
            horizon_days=7,
            embargo_days=0,
            min_folds=2,
            min_samples=5,
        )
    assert rep.read_only is True
    assert rep.auto_writeback_allowed is False
    assert rep.active_store_count == 3
    assert len(rep.folds) >= 4
    assert rep.return_rows_observed == 1
    assert rep.cost_coverage_ok is True
    assert rep.gate_status == "passed"
    ewma = rep.strategy_by_id("ewma_hl7_shadow")
    ma28 = rep.strategy_by_id("ma28_baseline")
    assert ewma is not None
    assert ma28 is not None
    assert ewma.wmape is not None
    assert ma28.wmape is not None
    assert ewma.wmape <= ma28.wmape


def test_rolling_backtest_and_proposals_fastapi_and_cli(
    seed: Any,
    app_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    t = _seed_multistore_history(seed)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "pw-rb")
    monkeypatch.setattr("shangmao.api.v2_routes.app_engine", lambda: app_engine)
    monkeypatch.setattr("shangmao.db.engine.app_engine", lambda: app_engine)

    sales_basic = _basic_auth("rep-1", "pw-rb")
    boss_basic = _basic_auth("boss-1", "pw-rb")
    sales_hdr = {**sales_basic, **_CSRF}
    boss_hdr = {**boss_basic, **_CSRF}

    # 1) FastAPI 角色隔离与 CSRF 守卫
    sales_client = TestClient(create_app(local_identity=(t, "rep-1", "sales")))
    r_sales_rb = sales_client.post(
        "/api/v2/eval/rolling-backtest",
        json={"train_window_days": 28, "horizon_days": 7},
        headers=sales_hdr,
    )
    assert r_sales_rb.status_code == 403
    r_sales_prop = sales_client.get(
        "/api/v2/diagnosis/candidate-proposals", headers=sales_basic
    )
    assert r_sales_prop.status_code == 403

    boss_client = TestClient(create_app(local_identity=(t, "boss-1", "boss")))
    # 缺 CSRF 头拒绝 POST
    r_no_csrf = boss_client.post(
        "/api/v2/eval/rolling-backtest",
        json={"train_window_days": 28, "horizon_days": 7},
        headers=boss_basic,
    )
    assert r_no_csrf.status_code == 403

    # 带 CSRF 头正常返回完整只读回测 + 飞轮四门禁预检
    r_ok = boss_client.post(
        "/api/v2/eval/rolling-backtest",
        json={"train_window_days": 28, "horizon_days": 7, "embargo_days": 1},
        headers=boss_hdr,
    )
    assert r_ok.status_code == 200, r_ok.text
    body = r_ok.json()
    assert body["read_only"] is True
    assert body["auto_writeback_allowed"] is False
    assert body["gate_status"] == "passed"
    assert body["promotion_gate_preview"]["promotion_status"] == "ready_for_human_approval"
    assert body["promotion_gate_preview"]["active_version"] == "1.0.0"

    # 查看候选算法提案
    r_prop = boss_client.get("/api/v2/diagnosis/candidate-proposals", headers=boss_basic)
    assert r_prop.status_code == 200, r_prop.text
    p_body = r_prop.json()
    assert p_body["auto_applied"] is False
    assert p_body["production_defaults_modified"] is False
    assert len(p_body["registry"]["proposals"]) == 2

    # 2) CLI `smb v2 candidate-proposals --json` 与 `smb v2 rolling-backtest --json`
    monkeypatch.setattr(sys, "argv", ["smb", "v2", "candidate-proposals", "--json"])
    assert cli_main() == 0
    cli_prop = json.loads(capsys.readouterr().out)
    assert cli_prop["auto_applied"] is False
    assert len(cli_prop["registry"]["proposals"]) == 2

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "smb",
            "v2",
            "rolling-backtest",
            "--tenant",
            t,
            "--train-days",
            "28",
            "--horizon-days",
            "7",
            "--role",
            "boss",
            "--json",
        ],
    )
    assert cli_main() == 0
    cli_rb = json.loads(capsys.readouterr().out)
    assert cli_rb["gate_status"] == "passed"
    assert cli_rb["promotion_gate_preview"]["promotion_status"] == "ready_for_human_approval"


def test_rolling_backtest_pg_excludes_reversals_gifts_and_gates_missing_cost(
    seed: Any, app_engine: Any
) -> None:
    """验证 PG 查询剔除红冲原单与赠品行，且缺成本超 10% 时毛利严格置空（NULL != 0）。"""
    t = str(seed.tenant_id)
    start = date(2026, 9, 1)
    sales_orders: list[dict[str, Any]] = []
    sales_order_lines: list[dict[str, Any]] = []
    for off in range(56):
        d_str = (start + timedelta(days=off)).isoformat()
        for st_code, st_name in (("ST-M1", "南区便利店1"), ("ST-M2", "南区便利店2")):
            doc_no = f"SO-{st_code}-{off:03d}"
            sales_orders.append(
                {"doc_no": doc_no, "business_date": d_str, "customer_name": st_name}
            )
            # 主品不填成本（缺成本行占 100%），附加一行赠品行应被剔除不计入付费用量
            sales_order_lines.append(
                {
                    "doc_no": doc_no,
                    "line_no": "1",
                    "sku": "SKU-NOCOST",
                    "trade_unit": "件",
                    "trade_qty": "3",
                    "trade_unit_price": "10.00",
                    "base_unit": "件",
                    "base_qty": "3",
                }
            )
            sales_order_lines.append(
                {
                    "doc_no": doc_no,
                    "line_no": "2",
                    "sku": "SKU-NOCOST",
                    "trade_unit": "件",
                    "trade_qty": "5",
                    "trade_unit_price": "0.00",
                    "base_unit": "件",
                    "base_qty": "5",
                    "is_free_gift": "true",
                }
            )

    # 追加一笔被红冲的大额异常单 + 对应红冲单：若未正确剔除将触发 spike 结构断点
    sales_orders.append(
        {"doc_no": "SO-REV-ORIG", "business_date": "2026-10-01", "customer_name": "南区便利店1"}
    )
    sales_order_lines.append(
        {
            "doc_no": "SO-REV-ORIG",
            "line_no": "1",
            "sku": "SKU-NOCOST",
            "trade_unit": "件",
            "trade_qty": "500",
            "trade_unit_price": "10.00",
            "base_unit": "件",
            "base_qty": "500",
        }
    )
    sales_orders.append(
        {
            "doc_no": "SO-REV-UNDO",
            "business_date": "2026-10-01",
            "customer_name": "南区便利店1",
            "is_reversal": "true",
            "original_doc_no": "SO-REV-ORIG",
        }
    )
    sales_order_lines.append(
        {
            "doc_no": "SO-REV-UNDO",
            "line_no": "1",
            "sku": "SKU-NOCOST",
            "trade_unit": "件",
            "trade_qty": "500",
            "trade_unit_price": "10.00",
            "base_unit": "件",
            "base_qty": "500",
        }
    )

    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"rb-nocost-{t}",
                data_cutoff_at="2026-10-27T23:59:59+08:00",
                exporter_name="erp-rb-nocost",
                source_system="erp_demo",
                tables={
                    "customers": [
                        {
                            "external_code": "ST-M1",
                            "name": "南区便利店1",
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "ST-M2",
                            "name": "南区便利店2",
                            "customer_role": "terminal",
                        },
                    ],
                    "products": [
                        {
                            "sku": "SKU-NOCOST",
                            "name": "未维护成本示例品",
                            "base_category": "日用",
                        }
                    ],
                    "sales_orders": sales_orders,
                    "sales_order_lines": sales_order_lines,
                },
            ),
        )
        # 将红冲单绑定到被红冲原单的 order_id（模拟真实 ERP 红冲关联）
        s.execute(
            text(
                """
                UPDATE std_sales_orders rev
                SET is_reversal = TRUE,
                    original_doc_id = orig.order_id
                FROM std_sales_orders orig
                WHERE rev.tenant_id = :t
                  AND orig.tenant_id = :t
                  AND rev.doc_no = 'SO-REV-UNDO'
                  AND orig.doc_no = 'SO-REV-ORIG'
                """
            ),
            {"t": t},
        )

    with rls_session(t, "fin-1", "finance", engine=app_engine, read_only=True) as s:
        rep = run_erp_rolling_backtest_db(s, t, train_window_days=28, horizon_days=7)

    # 红冲巨单已被剔除 → 无假 spike、恒定付费量 3/天 → WMAPE=0；缺成本 → 全部毛利 None
    assert rep.regime_break_detected is False
    assert rep.cost_coverage_ok is False
    assert rep.gate_status == "passed"
    ma28 = rep.strategy_by_id("ma28_baseline")
    assert ma28 is not None
    assert ma28.wmape == Decimal("0.0000")
    assert ma28.estimated_gross_profit_cents is None
