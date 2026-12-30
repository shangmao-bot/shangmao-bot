"""WO-58 Track-C 路由实库契约测试（真实 0042 库 + 合成标准包 + 真实引擎 + TestClient）。

严禁注入替身引擎：五个岗位全链路走 `shangmao.distill` 真实引擎，验证路由层对真实输出键名的
归一化、负毛利亏损品的手机三卡硬锁（引擎层 + 出口层双保险，锁集取 90 天候选窗与
30 天短窗的并集）、跨租户 / 越权反馈 ID 的
404 / 403 拦截，以及业务员当日反馈在默认 30d 驾驶舱视图下的即时可见。

合成数据全部经 `import_package` 标准包导入器入库；每个租户用随机独立 tenant_id，可重入。
"""

from __future__ import annotations

import base64
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api import distill_routes
from shangmao.api.app import create_app
from shangmao.auth.viewer import (
    ViewerContext,
    contains_sensitive_keys,
    contains_sensitive_sales_keys,
)
from shangmao.db.session import rls_session
from shangmao.distill.calendar_noise import evaluate_store_noise_grace
from shangmao.distill.visit_cards import query_store_visit_three_cards
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.instance import init_instance
from shangmao.targets.models import shanghai_today
from tests.conftest import Seed

pytestmark = pytest.mark.contract

_PASSWORD = "wo58-track-c-pass"
_CSRF = {"X-SMB-CSRF": "1"}
_FEEDBACK_URL = "/api/workbench/distill-visit-cards/feedback"
_INSIGHTS_URL = "/api/workbench/distill-insights"
_CARDS_URL = "/api/workbench/distill-visit-cards"

ROUTE_EAST = "城东社区片区"
ROUTE_WEST = "城西亏损片区"
PEER_EAST_1 = "同群壹号店"
PEER_EAST_2 = "同群贰号店"
PEER_WEST_1 = "同群叁号店"
PEER_WEST_2 = "同群肆号店"
TARGET_GAP = "新城东缺口店"  # 东线：本店未进盈利绿茶，同群都进了
TARGET_CHURN = "老城流失店"  # 西线：自己常进亏损果汁且已停购
TARGET_OVERDUE = "逾期欠款店"  # 西线：有逾期应收，强推缺口须拦截
TARGET_BLANK = "新品空白店"  # 西线：从未进货，基线引擎会把亏损果汁排到缺口首位

# sku -> (名称, 售价, 单位成本)
PRODUCTS: dict[str, tuple[str, str, str]] = {
    "SKU-PROFIT": ("盈利绿茶", "100.00", "60.00"),
    "SKU-LOSS": ("亏损果汁", "50.00", "60.00"),
    "SKU-MILK": ("常销牛奶", "40.00", "20.00"),
    "SKU-THIN": ("薄利苏打水", "40.00", "38.00"),
    # 近 15 天促销价低于成本：默认售价即促销价，前 75 天的高价单单独传价
    "SKU-FLIP": ("促销转亏苏打水", "20.00", "30.00"),
}
FLIP_HIGH_PRICE = "100.00"
REP_A = "rep-a"
REP_B = "rep-b"


def _auth(user: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{_PASSWORD}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _order(doc_no: str, day: str, customer: str, route: str) -> dict[str, str]:
    return {
        "doc_no": doc_no,
        "business_date": day,
        "customer_name": customer,
        "route_name": route,
        "salesman_ref": REP_A,
    }


def _line(
    doc_no: str, idx: int, sku: str, qty: int, price: str | None = None
) -> dict[str, str]:
    _name, default_price, cost = PRODUCTS[sku]
    return {
        "doc_no": doc_no,
        "line_no": str(idx),
        "sku": sku,
        "trade_unit": "箱",
        "trade_qty": str(qty),
        "trade_unit_price": price or default_price,
        "base_unit": "箱",
        "base_qty": str(qty),
        "unit_cost": cost,
    }


def _tenant_a_package(t: str, today) -> tuple[StandardPackage, list[dict[str, str]]]:
    """合成标准包：同群门店把盈利品与亏损品都进了，目标店留下可被识别的缺口与停购。"""
    orders: list[dict[str, str]] = []
    lines: list[dict[str, str]] = []

    def add(
        doc_no: str,
        offset: int,
        customer: str,
        route: str,
        items: list[tuple[str, int]],
        price: str | None = None,
    ) -> None:
        orders.append(_order(doc_no, _days_ago(offset), customer, route))
        for idx, (sku, qty) in enumerate(items, start=1):
            lines.append(_line(doc_no, idx, sku, qty, price))

    # 东线：同群两家都进了盈利绿茶（各进 2 天）与常销牛奶，亏损果汁只进过 1 天
    add(
        "SO-E01",
        20,
        PEER_EAST_1,
        ROUTE_EAST,
        [("SKU-PROFIT", 10), ("SKU-MILK", 5), ("SKU-THIN", 4)],
    )
    add("SO-E02", 4, PEER_EAST_1, ROUTE_EAST, [("SKU-PROFIT", 8), ("SKU-MILK", 6)])
    add("SO-E03", 6, PEER_EAST_1, ROUTE_EAST, [("SKU-LOSS", 3)])
    add(
        "SO-E04", 19, PEER_EAST_2, ROUTE_EAST, [("SKU-PROFIT", 9), ("SKU-MILK", 5), ("SKU-THIN", 3)]
    )
    add("SO-E05", 3, PEER_EAST_2, ROUTE_EAST, [("SKU-PROFIT", 7), ("SKU-MILK", 4)])
    add("SO-E06", 5, PEER_EAST_2, ROUTE_EAST, [("SKU-LOSS", 2)])
    # 东线目标店：只进常销牛奶，近期仍在进货（不触发停购卡）
    add("SO-E07", 40, TARGET_GAP, ROUTE_EAST, [("SKU-MILK", 5)])
    add("SO-E08", 3, TARGET_GAP, ROUTE_EAST, [("SKU-MILK", 6)])
    # 促销转亏苏打水：东线同群两家都进了，新城东缺口店没进。前 75 天高价盈利，近 15 天
    # 促销价低于成本：近 90 天合并仍盈利，近 30 天净毛利为负。只按 90 天窗取锁集会漏掉它
    add("SO-E09", 75, PEER_EAST_1, ROUTE_EAST, [("SKU-FLIP", 40)], price=FLIP_HIGH_PRICE)
    add("SO-E10", 14, PEER_EAST_1, ROUTE_EAST, [("SKU-FLIP", 2)])
    add("SO-E11", 9, PEER_EAST_1, ROUTE_EAST, [("SKU-FLIP", 2)])
    add("SO-E12", 12, PEER_EAST_2, ROUTE_EAST, [("SKU-FLIP", 2)])
    add("SO-E13", 6, PEER_EAST_2, ROUTE_EAST, [("SKU-FLIP", 2)])
    # 西线：同群两家常进亏损果汁（各 2 天，复购率高），会把亏损果汁顶到缺口首位
    add("SO-W01", 20, PEER_WEST_1, ROUTE_WEST, [("SKU-LOSS", 6), ("SKU-MILK", 5), ("SKU-THIN", 2)])
    add("SO-W02", 6, PEER_WEST_1, ROUTE_WEST, [("SKU-LOSS", 4), ("SKU-MILK", 5)])
    add("SO-W03", 5, PEER_WEST_1, ROUTE_WEST, [("SKU-PROFIT", 3)])
    add("SO-W04", 18, PEER_WEST_2, ROUTE_WEST, [("SKU-LOSS", 5), ("SKU-MILK", 4), ("SKU-THIN", 2)])
    add("SO-W05", 7, PEER_WEST_2, ROUTE_WEST, [("SKU-LOSS", 3), ("SKU-MILK", 6)])
    add("SO-W06", 4, PEER_WEST_2, ROUTE_WEST, [("SKU-PROFIT", 2)])
    # 西线流失店：自己常进亏损果汁，最近 32 天没下单
    add("SO-W07", 40, TARGET_CHURN, ROUTE_WEST, [("SKU-LOSS", 4)])
    add("SO-W08", 32, TARGET_CHURN, ROUTE_WEST, [("SKU-LOSS", 3)])
    # 西线逾期店：近期仍进货，但应收已逾期
    add("SO-W09", 10, TARGET_OVERDUE, ROUTE_WEST, [("SKU-MILK", 3)])
    # 西线空白店：只有一笔 120 天前的老单（用来确定片区），近 90 天没有任何进货
    add("SO-W10", 120, TARGET_BLANK, ROUTE_WEST, [("SKU-THIN", 2)])

    customers = [
        {
            "external_code": f"C{idx}",
            "name": name,
            "customer_role": "terminal",
            "erp_category_raw": "便利店",
        }
        for idx, name in enumerate(
            [
                PEER_EAST_1,
                PEER_EAST_2,
                PEER_WEST_1,
                PEER_WEST_2,
                TARGET_GAP,
                TARGET_CHURN,
                TARGET_OVERDUE,
                TARGET_BLANK,
            ],
            start=1,
        )
    ]
    assignments = [
        {
            "customer_name": name,
            "rep_user_id": REP_A,
            "valid_from": "2026-01-01",
            "assignment_source": "erp_master",
        }
        for name in (PEER_EAST_1, PEER_EAST_2, TARGET_GAP, TARGET_CHURN, TARGET_BLANK)
    ]
    assignments.append(
        {
            "customer_name": TARGET_OVERDUE,
            "rep_user_id": REP_B,
            "valid_from": "2026-01-01",
            "assignment_source": "erp_master",
        }
    )
    package = StandardPackage(
        tenant_id=t,
        batch_hash=f"wo58-c-{t}",
        data_cutoff_at=f"{today.isoformat()}T23:59:59+08:00",
        exporter_name="wo58-track-c",
        source_system="wo58-track-c",
        tables={
            "customers": customers,
            "products": [
                {"sku": sku, "name": name, "base_category": "饮料", "unit_cost": cost}
                for sku, (name, _price, cost) in PRODUCTS.items()
            ],
            "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
            "assignments": assignments,
            "sales_orders": orders,
            "sales_order_lines": lines,
            "ar_snapshots": [
                {
                    "snapshot_date": _days_ago(1),
                    "customer_name": TARGET_OVERDUE,
                    "balance": "9000.00",
                    "overdue_1_30": "9000.00",
                    "overdue_31_60": "0",
                    "overdue_61_plus": "0",
                    "overdue_unknown": "0",
                }
            ],
        },
    )
    return package, assignments


def _tenant_b_package(t: str, today) -> StandardPackage:
    """乙租户：一家门店、一个商品，用来验证跨租户 ID 被 404 拦下。"""
    return StandardPackage(
        tenant_id=t,
        batch_hash=f"wo58-c-b-{t}",
        data_cutoff_at=f"{today.isoformat()}T23:59:59+08:00",
        exporter_name="wo58-track-c",
        source_system="wo58-track-c-b",
        tables={
            "customers": [
                {"external_code": "B1", "name": "乙租户门店", "customer_role": "terminal"}
            ],
            "products": [
                {"sku": "SKU-B", "name": "乙租户商品", "base_category": "饮料", "unit_cost": "5.00"}
            ],
            "warehouses": [{"name": "乙仓", "warehouse_type": "main"}],
            "sales_orders": [_order("SO-B01", _days_ago(2), "乙租户门店", "乙租户线路")],
            "sales_order_lines": [
                {
                    "doc_no": "SO-B01",
                    "line_no": "1",
                    "sku": "SKU-B",
                    "trade_unit": "箱",
                    "trade_qty": "2",
                    "trade_unit_price": "30.00",
                    "base_unit": "箱",
                    "base_qty": "2",
                    "unit_cost": "5.00",
                }
            ],
        },
    )


def _days_ago(offset: int) -> str:
    return (shanghai_today() - timedelta(days=offset)).isoformat()


class _World:
    """一个随机租户的全链路环境：合成标准包 + 五岗位 TestClient + 关键 ID。"""

    def __init__(self, seed, admin_engine, tmp_path: Path) -> None:
        today = shanghai_today()
        self.today = today
        self.tenant = seed.tenant_id
        cfg = tmp_path / "inst_wo58_track_c"
        init_instance(cfg)
        with seed.session() as s, s.begin():
            package, _assignments = _tenant_a_package(self.tenant, today)
            import_package(s, package)
        self.cfg = cfg
        self.admin_engine = admin_engine
        with seed.session() as s:
            self.customers: dict[str, int] = {
                name: int(cid)
                for name, cid in s.execute(
                    text("SELECT name, customer_id FROM std_customers WHERE tenant_id = :t"),
                    {"t": self.tenant},
                )
            }
            self.products: dict[str, int] = {
                sku: int(pid)
                for sku, pid in s.execute(
                    text("SELECT sku, product_id FROM std_products WHERE tenant_id = :t"),
                    {"t": self.tenant},
                )
            }
        self.clients: dict[str, tuple[TestClient, dict[str, str]]] = {}
        for role, user in (
            ("boss", "boss-1"),
            ("finance", "fin-1"),
            ("ops", "ops-1"),
            ("scm", "scm-1"),
            ("sales", REP_A),
        ):
            self.clients[role] = (
                TestClient(create_app(config_dir=cfg, local_identity=(self.tenant, user, role))),
                _auth(user),
            )

    def get(self, role: str, url: str) -> Any:
        client, headers = self.clients[role]
        return client.get(url, headers=headers)

    def post(self, role: str, url: str, json: dict[str, Any]) -> Any:
        client, headers = self.clients[role]
        return client.post(url, json=json, headers={**headers, **_CSRF})

    def count_feedbacks(self) -> int:
        with Session(self.admin_engine) as s:
            return int(
                s.scalar(
                    text("SELECT COUNT(*) FROM distill_visit_card_feedbacks WHERE tenant_id = :t"),
                    {"t": self.tenant},
                )
                or 0
            )


@pytest.fixture
def world(seed, admin_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _World:
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", _PASSWORD)
    monkeypatch.setenv("SMB_LINK_SECRET", "wo58-c-synthetic-link-secret-0123456789")
    return _World(seed, admin_engine, tmp_path)


def _data(resp: Any) -> dict[str, Any]:
    body = resp.json()
    assert {"tab", "meta", "availability", "data", "disclosure"} <= set(body)
    return body["data"]


def _cards(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [card for store in payload["stores"] for card in store["cards"]]


def _assert_loss_product_absent(payload: dict[str, Any], loss_pid: int) -> None:
    """负毛利亏损品绝不出现在任何门店的手机三卡：ID、候选列表与文案三处都要干净。"""
    _assert_product_absent(payload, loss_pid, PRODUCTS["SKU-LOSS"][0])
    for card in _cards(payload):
        ui = card["_ui"]
        assert ui["card_kind"] in {"store_churn", "peer_gap", "routine_replenish"}
        assert ui["customer_id"] is not None
        assert ui["customer_name"]


def _assert_product_absent(payload: dict[str, Any], pid: int, name: str) -> None:
    assert contains_sensitive_sales_keys(payload) == []
    assert payload["availability"]["status"] == "ready"
    assert _cards(payload)
    for card in _cards(payload):
        ui = card["_ui"]
        assert ui["product_id"] != pid
        assert pid not in (card.get("product_ids") or [])
        for key in ("title", "basis_text", "opening_pitch"):
            assert name not in ui[key]


def test_insights_boss_bubbles_loss_isolation_and_health(world: _World) -> None:
    """boss：正常商品气泡三坐标齐全，负毛利亏损品落隔离带，五连体检带真实数值。"""
    resp = world.get("boss", f"{_INSIGHTS_URL}?preset=30d")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    envelope = resp.json()
    assert envelope["availability"]["status"] == "ready"
    assert envelope["meta"]["role"] == "boss"
    payload = envelope["data"]
    assert contains_sensitive_keys(envelope, "boss") == []
    assert payload["metric_basis"] == "margin"
    assert payload["include_financial"] is True
    assert payload["engine"] == {
        "insights": "ready",
        "health_gate": "ready",
        "anti_gaming": "ready",
        "context_config": "ready",
    }

    points = {point["_ui"]["product_id"]: point["_ui"] for point in payload["quadrant"]["points"]}
    assert set(points) == set(world.products.values())
    for sku in ("SKU-PROFIT", "SKU-MILK", "SKU-THIN"):
        ui = points[world.products[sku]]
        assert ui["quadrant"] in {"star_pillar", "high_potential", "volume_traffic"}
        assert ui["x"] is not None
        assert ui["y"] is not None
        assert ui["size_value"] is not None
        assert ui["x"] > 0
        assert ui["y"] > 0
        assert ui["size_value"] > 0
    # 亏损果汁与近 15 天促销转亏的苏打水都落隔离带：不给纵轴坐标，但仍留在清单里硬锁禁推
    loss = points[world.products["SKU-LOSS"]]
    assert loss["quadrant"] == "loss_isolated"
    assert loss["y"] is None
    assert payload["quadrant"]["summary"]["loss_isolated"] == 2
    assert {fact["label"] for fact in points[world.products["SKU-PROFIT"]]["facts"]} >= {
        "同群铺市率",
        "条件复购率",
        "账面净毛利率",
        "月均毛利额",
    }

    checks = payload["health_gate"]["checks"]
    assert {check["code"] for check in checks} >= {
        "cost_coverage",
        "rep_assignment",
        "customer_peer_groups",
        "return_kind_split",
        "area_context_config",
    }
    assert all(check["value"] is not None for check in checks)
    cost = next(check for check in checks if check["code"] == "cost_coverage")
    assert cost["value"] == 100.0
    assert cost["value_kind"] == "pct"
    assert cost["facts"]
    assert all(fact["value"] is not None for fact in cost["facts"])
    assert payload["health_gate"]["metrics"]
    assert payload["health_gate"]["cost_trust_tier"] == "book_verified"

    # 门店分诊与同商圈缺口合流：同一 (customer_id, triage_kind) 不重复，逾期门店带欠款拦截
    rows = payload["triage"]["rows"]
    keys = [(row["_ui"]["customer_id"], row["_ui"]["triage_kind"]) for row in rows]
    assert len(keys) == len(set(keys))
    by_name = {row["_ui"]["customer_name"]: row["_ui"] for row in rows}
    assert "盈利绿茶" in by_name[TARGET_GAP]["gap_summary"]
    assert by_name[TARGET_GAP]["triage_kind"] == "peer_gap"
    assert "常销牛奶" in by_name[TARGET_CHURN]["gap_summary"]
    assert by_name[TARGET_CHURN]["triage_kind"] in {"true_churn", "muted_noise"}
    assert by_name[TARGET_OVERDUE]["ar_blocked"] is True
    assert by_name[TARGET_OVERDUE]["gap_summary"] == ""
    assert by_name[TARGET_OVERDUE]["suggested_action"]
    assert by_name[TARGET_BLANK]["gap_summary"] == "常销牛奶"
    assert all(peer not in by_name for peer in (PEER_EAST_1, PEER_EAST_2, PEER_WEST_1, PEER_WEST_2))
    assert payload["kpi"]["peer_gap_store_count"] == payload["triage"]["summary"]["peer_gap"]
    assert payload["kpi"]["peer_gap_store_count"] >= 2
    assert payload["can_write_config"] is True
    assert [pack["code"] for pack in payload["festival_pack_catalog"]["packs"]] == [
        "east_central_monsoon",
        "south_coastal_typhoon",
        "north_severe_winter",
        "plateau_dry_wet_tourism",
    ]
    option_keys = {
        opt["key"]
        for pack in payload["festival_pack_catalog"]["packs"]
        for opt in pack["optional_festivals"]
    }
    assert option_keys >= {
        "university_winter_vacation",
        "university_summer_vacation",
        "typhoon_season",
        "severe_winter",
        "march_street_fair",
        "torch_festival",
    }


def test_insights_finance_matches_boss_and_ops_scm_leak_nothing(world: _World) -> None:
    resp = world.get("finance", f"{_INSIGHTS_URL}?preset=30d")
    assert resp.status_code == 200
    finance = _data(resp)
    assert finance["metric_basis"] == "margin"
    assert finance["can_write_config"] is False

    for role in ("ops", "scm"):
        resp = world.get(role, f"{_INSIGHTS_URL}?preset=30d")
        assert resp.status_code == 200, role
        assert contains_sensitive_keys(resp.json(), role) == []
        payload = _data(resp)
        assert resp.json()["availability"]["status"] == "ready"
        assert payload["metric_basis"] == "carton"
        assert payload["include_financial"] is False
        points = {
            point["_ui"]["product_id"]: point["_ui"] for point in payload["quadrant"]["points"]
        }
        for sku in ("SKU-PROFIT", "SKU-MILK", "SKU-THIN"):
            # 非成本岗位的纵轴是复购活跃度，正常在售品照常落点
            assert points[world.products[sku]]["y"] is not None
            assert points[world.products[sku]]["x"] is not None
        for ui in points.values():
            assert all(fact["kind"] != "cents" for fact in ui["facts"])
        dumped = str(resp.json()).lower()
        for fragment in ("net_margin", "gross_profit", "gp_cents", "paid_amount", "有逾期欠款"):
            assert fragment not in dumped, (role, fragment)
        by_name = {row["_ui"]["customer_name"]: row["_ui"] for row in payload["triage"]["rows"]}
        if TARGET_OVERDUE in by_name:
            assert by_name[TARGET_OVERDUE]["ar_blocked"] is False
        assert payload["can_write_config"] is (role == "ops")

    # 业务员角色禁止访问商圈洞察
    forbidden = world.get("sales", f"{_INSIGHTS_URL}?preset=30d")
    assert forbidden.status_code == 403
    assert "业务员" in forbidden.json()["detail"] or "无权访问" in forbidden.json()["detail"]


def test_visit_cards_lock_loss_products_for_every_role(world: _World, app_engine) -> None:
    """五岗位全链路：亏损品的强推卡 / 顺手补货卡一律不上屏，盈利品缺口卡照常保留。"""
    loss_pid = world.products["SKU-LOSS"]
    profit_pid = world.products["SKU-PROFIT"]
    thin_pid = world.products["SKU-THIN"]
    with Session(world.admin_engine) as s:
        grace, _reason = evaluate_store_noise_grace(
            s,
            world.tenant,
            as_of_date=world.today,
            area_key=ROUTE_WEST,
            median_interval_days=8,
        )
    churn_expected = not (grace > 0 and 8 + grace >= 32)

    if distill_routes.resolve_distill_engine("compute_recommendation_exclusions") is None:
        # 合流前的基线引擎自身不剔亏损品：证明拦截完全来自路由层兜底锁集 + 出口剔除
        with rls_session(world.tenant, REP_A, "sales", engine=app_engine) as s:
            raw = query_store_visit_three_cards(
                s,
                ViewerContext(tenant_id=world.tenant, user_id=REP_A, role="sales", is_demo=False),
                as_of_date=world.today,
            )
        raw_cards = raw["cards"]
        assert any("亏损果汁" in card["title"] for card in raw_cards)
        assert any(loss_pid in (card.get("product_ids") or []) for card in raw_cards)

    for role in ("boss", "finance", "ops", "scm", "sales"):
        resp = world.get(role, _CARDS_URL)
        assert resp.status_code == 200, role
        assert resp.headers["cache-control"] == "no-store"
        payload = resp.json()
        assert payload["availability"]["status"] == "ready"
        assert contains_sensitive_sales_keys(payload) == []
        assert "亏损果汁" not in resp.text
        _assert_loss_product_absent(payload, loss_pid)
        stores = {store["customer_name"]: store for store in payload["stores"]}
        assert payload["store_count"] == len(stores)
        assert payload["card_count"] == len(_cards(payload))
        assert all(store["cards"] for store in stores.values())
        # 盈利品的缺口卡照常保留：文案点名的就是盈利绿茶，候选列表里的亏损品已被剔除
        gap_cards = [
            card
            for card in stores.get(TARGET_GAP, {"cards": []})["cards"]
            if card["_ui"]["card_kind"] == "peer_gap"
        ]
        assert gap_cards, role
        assert gap_cards[0]["_ui"]["product_id"] == profit_pid
        assert gap_cards[0]["product_ids"] == [profit_pid, thin_pid]
        assert "盈利绿茶" in gap_cards[0]["_ui"]["opening_pitch"]
        # 老城流失店的「顺手补亏损果汁」卡已被整卡剔除；逾期欠款店的强推卡同样不上屏
        churn_cards = stores.get(TARGET_CHURN, {"cards": []})["cards"]
        assert not any(card["_ui"]["card_kind"] == "routine_replenish" for card in churn_cards)
        assert (
            "store_churn" in {card["_ui"]["card_kind"] for card in churn_cards}
        ) is churn_expected
        if role == "sales":
            # 业务员只看得到本人管辖门店：西线同群可见店不足 2 家，空白店凑不出缺口卡
            assert TARGET_BLANK not in stores
        else:
            # 管理岗看得到西线同群：亏损果汁被硬锁后，空白店的缺口卡合法落在盈利的常销牛奶上
            assert TARGET_BLANK in stores
            blank_cards = stores[TARGET_BLANK]["cards"]
            assert [card["_ui"]["card_kind"] for card in blank_cards] == ["peer_gap"]
            assert blank_cards[0]["_ui"]["product_id"] == world.products["SKU-MILK"]
            assert loss_pid not in (blank_cards[0].get("product_ids") or [])
        assert TARGET_OVERDUE not in stores
        if role == "sales":
            assert payload["scope"]["mode"] == "sales_self"
        assert payload["can_submit_feedback"] is True
    # 管理岗比业务员多看到西线同群数据：老城流失店另有常销牛奶的缺口卡
    staff = world.get("boss", _CARDS_URL).json()
    staff_churn = next(s for s in staff["stores"] if s["customer_name"] == TARGET_CHURN)
    assert any(
        card["_ui"]["product_id"] == world.products["SKU-MILK"] for card in staff_churn["cards"]
    )


def test_visit_cards_lock_recent_loss_flip_on_top_of_long_window(world: _World, app_engine) -> None:
    """近 30 天由盈转亏的商品：老板端默认 30d 视图判亏损隔离，手机三卡按双窗口并集同样硬锁。"""
    flip_pid = world.products["SKU-FLIP"]
    flip_name = PRODUCTS["SKU-FLIP"][0]
    resp = world.get("boss", f"{_INSIGHTS_URL}?preset=30d")
    assert resp.status_code == 200
    points = {
        point["_ui"]["product_id"]: point["_ui"] for point in _data(resp)["quadrant"]["points"]
    }
    assert points[flip_pid]["quadrant"] == "loss_isolated"
    assert points[flip_pid]["y"] is None

    # Track B R3 引擎对超过 30 天的窗口已内置并入近 30 天锁，路由层保留双窗口并集作纵深防御
    fn_excl = distill_routes.resolve_distill_engine("compute_recommendation_exclusions")
    assert fn_excl is not None
    viewer = ViewerContext(tenant_id=world.tenant, user_id="boss-1", role="boss", is_demo=False)
    with rls_session(world.tenant, viewer.user_id, viewer.role, engine=app_engine) as s:
        excl_90d, _ = fn_excl(
            s,
            world.tenant,
            period_start=world.today - timedelta(days=90),
            period_end=world.today,
            as_of_date=world.today,
        )
        excl_30d, _ = fn_excl(
            s,
            world.tenant,
            period_start=world.today - timedelta(days=30),
            period_end=world.today,
            as_of_date=world.today,
        )
        union_pids, _ = distill_routes.resolve_recommendation_locks(
            s,
            viewer,
            period_start=world.today - timedelta(days=90),
            period_end=world.today,
            as_of_date=world.today,
        )
    assert flip_pid in excl_90d
    assert flip_pid in excl_30d
    assert union_pids == excl_90d | excl_30d

    # 业务员与老板两端：转亏品绝不出现在任何门店三卡的文案、点名商品与候选列表里
    for role in ("sales", "boss"):
        resp = world.get(role, _CARDS_URL)
        assert resp.status_code == 200, role
        assert flip_name not in resp.text
        _assert_product_absent(resp.json(), flip_pid, flip_name)


def test_feedback_cross_tenant_404_403_and_same_day_anti_gaming(world: _World) -> None:
    """双租户：跨租户 ID 回 404、非管辖门店回 403；当日反馈在默认 30d 视图立即可见。"""
    today = shanghai_today()
    other = Seed(world.admin_engine)
    with other.session() as s, s.begin():
        import_package(s, _tenant_b_package(other.tenant_id, today))
    with other.session() as s:
        b_customer = int(
            s.scalar(
                text("SELECT customer_id FROM std_customers WHERE tenant_id = :t"),
                {"t": other.tenant_id},
            )
        )
        b_product = int(
            s.scalar(
                text("SELECT product_id FROM std_products WHERE tenant_id = :t"),
                {"t": other.tenant_id},
            )
        )
    b_client = TestClient(
        create_app(config_dir=world.cfg, local_identity=(other.tenant_id, "boss-b", "boss"))
    )

    own_gap = world.customers[TARGET_GAP]
    own_churn = world.customers[TARGET_CHURN]
    not_owned = world.customers[TARGET_OVERDUE]
    profit_pid = world.products["SKU-PROFIT"]
    before = world.count_feedbacks()

    # 租户 A 的 boss 提交租户 B 的门店 -> 404，租户 A 零写入
    cross_customer = world.post(
        "boss",
        _FEEDBACK_URL,
        {"customer_id": b_customer, "card_kind": "store_churn", "feedback_code": "skip_today"},
    )
    assert cross_customer.status_code == 404
    assert cross_customer.json()["detail"] == "未找到该门店"
    # 租户 A 的 boss 提交租户 B 的商品 -> 404
    cross_product = world.post(
        "boss",
        _FEEDBACK_URL,
        {
            "customer_id": own_gap,
            "product_id": b_product,
            "card_kind": "peer_gap",
            "feedback_code": "restock_now",
        },
    )
    assert cross_product.status_code == 404
    assert cross_product.json()["detail"] == "未找到该商品"
    # 租户 A 的 sales 提交同租户非管辖门店 -> 403；提交租户 B 的门店 -> 同样 403（无存在性探测差别）
    not_owned_resp = world.post(
        "sales",
        _FEEDBACK_URL,
        {"customer_id": not_owned, "card_kind": "store_churn", "feedback_code": "skip_today"},
    )
    assert not_owned_resp.status_code == 403
    foreign_store = world.post(
        "sales",
        _FEEDBACK_URL,
        {"customer_id": b_customer, "card_kind": "store_churn", "feedback_code": "skip_today"},
    )
    assert foreign_store.status_code == 403
    assert foreign_store.json()["detail"] == not_owned_resp.json()["detail"]
    # 租户 A 的 sales 提交本人门店 + 租户 B 的商品 -> 404
    own_store_foreign_product = world.post(
        "sales",
        _FEEDBACK_URL,
        {
            "customer_id": own_gap,
            "product_id": b_product,
            "card_kind": "peer_gap",
            "feedback_code": "restock_now",
        },
    )
    assert own_store_foreign_product.status_code == 404
    assert own_store_foreign_product.json()["detail"] == "未找到该商品"
    assert world.count_feedbacks() == before

    # 业务员当日正常提交：一次「余货还多」（消音）+ 一次「当场要补」
    muted = world.post(
        "sales",
        _FEEDBACK_URL,
        {
            "customer_id": own_gap,
            "product_id": profit_pid,
            "card_kind": "peer_gap",
            "feedback_code": "stock_plenty",
        },
    )
    assert muted.status_code == 200, muted.text
    assert muted.headers["cache-control"] == "no-store"
    assert contains_sensitive_sales_keys(muted.json()) == []
    active = world.post(
        "sales",
        _FEEDBACK_URL,
        {
            "customer_id": own_churn,
            "card_kind": "store_churn",
            "feedback_code": "restock_now",
            "note": "老板说周末补货",
        },
    )
    assert active.status_code == 200, active.text
    assert active.json()["business_date"] == today.isoformat()
    assert world.count_feedbacks() == before + 2

    # 租户 A 的 boss 在默认 30d 视图立即可见该业务员当日的真实次数与占比
    resp = world.get("boss", f"{_INSIGHTS_URL}?preset=30d")
    assert resp.status_code == 200
    payload = _data(resp)
    reps = {rep["_ui"]["rep_user_id"]: rep["_ui"] for rep in payload["anti_gaming"]["reps"]}
    assert reps[REP_A]["total_count"] == 2
    assert reps[REP_A]["muted_count"] == 1
    assert reps[REP_A]["muted_ratio_pct"] == 50.0
    assert reps[REP_A]["downgraded"] is False
    assert payload["kpi"]["downgraded_rep_count"] == 0

    # 租户 B 看不到租户 A 的反馈与门店：隔离成立
    b_resp = b_client.get("/api/workbench/bootstrap", headers=_auth("boss-b"))
    assert b_resp.status_code == 200
    b_cards = b_client.get(_CARDS_URL, headers=_auth("boss-b")).json()
    assert {store["customer_name"] for store in b_cards["stores"]} <= {"乙租户门店"}
    b_insights = b_client.get(f"{_INSIGHTS_URL}?preset=30d", headers=_auth("boss-b")).json()
    assert b_insights["data"]["anti_gaming"]["reps"] == []
