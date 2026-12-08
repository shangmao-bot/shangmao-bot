"""WO-34 多系统适配、产品五项指标缺陷与公开包实装口径端到端测试。

覆盖：
1. 舟谱乙（缺售后列）与舟谱甲（真实零退货）同源同码隔离、待确认分离与跨批幂等；
2. 勤策直营单头（385 元）、无金额待核、发货单缺 SKU 留存与 `/d` 下钻三态；
3. 拉卡拉云掌柜缺仓库名 15 件交接无虚构入库、分页去重、分元换算与 L-402 待核；
4. 同单同 SKU 多行（5 件 + 2 件，仅首行发 4 件）不重复认领（1/2 覆盖、全单待核）；
5. 昆明中科直映 `demandNum` 原值留存 + 旧实例缺 `ordered_base_qty` 升级重导 + 回归；
6. 三厂商适配器四类源诊断状态（缺表 / 未授权 / 无权限 / 筛选零行）。
"""

from __future__ import annotations

import base64
import csv
import html
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.app import create_app
from shangmao.connectors.runner import run_file_import_connector
from shangmao.finance.fee_ledger import upsert_fee_entry
from shangmao.ingest.source_reader import load_mapping, read_package
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import ImportRejected, import_package
from shangmao.ontology.primitives import run_primitive
from shangmao.reconcile.business_facts import (
    evidenced_shipped_base_qty,
    net_shipped_base_qty,
    ordered_base_qty,
    shipped_base_qty,
    signed_base_qty,
)
from shangmao.reconcile.metrics import (
    gross_profit_one_cents,
    net_sales_cents,
)
from shangmao.security.signed_link import sign_detail_link
from shangmao.semantic.registry import run_query

pytestmark = pytest.mark.e2e

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _auth(user: str, password: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_csv(path: Path, headers: list[str], rows: list[list[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(headers)
        w.writerows(rows)


def _configure_connector(inst_dir: Path, connector_id: str) -> Path:
    subprocess.run(
        [
            sys.executable,
            "-m",
            "shangmao.cli",
            "--config-dir",
            str(inst_dir),
            "connectors",
            "configure",
            connector_id,
            "--verify-unit",
            "测试核对原单金额单位已确认",
        ],
        check=True,
    )
    return inst_dir / "connectors" / connector_id / "manifest.yaml"


def _run_conn(admin_engine: Any, manifest: Path, src: Path, tenant_id: str) -> Any:
    with Session(admin_engine) as s, s.begin():
        return run_file_import_connector(manifest, source_dir=src, tenant_id=tenant_id, session=s)


def _extract_doc_url(home_html: str, doc_no: str) -> str:
    m = re.search(rf"href='(/d\?doc=sales_order(?::|%3A){re.escape(doc_no)}[^']*)'", home_html)
    assert m is not None, f"首页未找到单据 {doc_no} 下钻链接"
    return html.unescape(m.group(1))


def _zp_rec(
    day: str,
    doc: str,
    sku: str,
    planned: int,
    confirmed: int,
    unit_price: float,
    *,
    returned: int | None = None,
    state: str = "财务确认",
    cust: str = "合成门店",
    wh: str = "合成仓",
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "originStr": doc,
        "orderId": doc,
        "submitTime": f"{day} 10:00:00",
        "orderState": state,
        "consumerId": "0001",
        "consumerName": cust,
        "goodsId": sku,
        "goodsName": "合成青茶" if sku == "0007" else "合成小米饼",
        "specifications": "每瓶" if sku == "0007" else "每袋",
        "planBaseQuantity": planned,
        "planAmount": f"{planned * unit_price:.2f}",
        "financeSalesBaseQuantity": confirmed,
        "financeSalesAmount": f"{confirmed * unit_price:.2f}",
        "baseSalesPrice": f"{unit_price:.2f}",
        "warehouseName": wh,
    }
    if returned is not None:
        rec["financeReturnAmount"] = f"{returned * unit_price:.2f}"
        rec["financeReturnBaseQuantity"] = returned
    return rec


def test_zhoupu_missing_returns_vs_real_zero_and_cross_tenant_isolation(
    admin_engine, as_role, monkeypatch, tmp_path: Path
) -> None:
    """舟谱乙缺售后全待核、舟谱甲真实零退货、同单号 ZP-101 跨租户隔离与重导幂等。"""
    t_a = f"t-zp-a-{tmp_path.name}"
    t_b = f"t-zp-b-{tmp_path.name}"
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "zp-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "zp-secret-synthetic-32bytes-test-key")

    zp_manifest_a = _configure_connector(tmp_path / "inst_a", "zhoupu-erp")
    zp_manifest_b = _configure_connector(tmp_path / "inst_b", "zhoupu-erp")

    # 1) 舟谱甲：两批，第二批真实零退货
    a_b1 = tmp_path / "zp_a_b1"
    a_b1_orders = [
        _zp_rec(
            "2026-10-05",
            "ZP-101",
            "0007",
            8,
            6,
            10.0,
            returned=1,
            cust="合成甲门店",
            wh="合成甲仓",
        ),
        _zp_rec(
            "2026-10-05",
            "ZP-101",
            "0042",
            2,
            2,
            15.0,
            returned=0,
            cust="合成甲门店",
            wh="合成甲仓",
        ),
    ]
    _write_json(
        a_b1 / "销售明细查询_第1页.json", {"current": 1, "total": 2, "records": a_b1_orders}
    )
    _write_json(
        a_b1 / "销售明细查询_第2页.json", {"current": 2, "total": 2, "records": [a_b1_orders[-1]]}
    )
    _write_json(
        a_b1 / "库存查询快照.json",
        {
            "capturedAt": "2026-10-05 18:00:00",
            "records": [
                {
                    "goodsId": "0007",
                    "goodsName": "合成青茶",
                    "warehouseName": "合成甲仓",
                    "physicalQuantity": 31,
                    "availableQuantity": 29,
                }
            ],
        },
    )
    a_b2 = tmp_path / "zp_a_b2"
    _write_json(
        a_b2 / "销售明细查询_第1页.json",
        {
            "current": 1,
            "total": 1,
            "records": [
                _zp_rec(
                    "2026-10-12",
                    "ZP-201",
                    "0007",
                    3,
                    3,
                    10.0,
                    returned=0,
                    cust="合成甲门店",
                    wh="合成甲仓",
                )
            ],
        },
    )
    _write_json(
        a_b2 / "库存查询快照.json",
        {
            "capturedAt": "2026-10-12 18:00:00",
            "records": [
                {
                    "goodsId": "0007",
                    "goodsName": "合成青茶",
                    "warehouseName": "合成甲仓",
                    "physicalQuantity": 28,
                    "availableQuantity": 26,
                }
            ],
        },
    )

    for src in (a_b1, a_b2, a_b1, a_b2):
        rep = _run_conn(admin_engine, zp_manifest_a, src, t_a)
        assert rep.report.allows_business_conclusions(), rep.report.blocking_errors

    # 2) 舟谱乙：两批都缺退货字段，首期含待财务确认 ZP-P01 (17.00 元)
    b_b1 = tmp_path / "zp_b_b1"
    _write_json(
        b_b1 / "销售明细查询_第1页.json",
        {
            "current": 1,
            "total": 2,
            "records": [
                _zp_rec(
                    "2026-10-05", "ZP-101", "0007", 3, 3, 8.5, cust="合成乙门店", wh="合成乙仓"
                ),
                _zp_rec(
                    "2026-10-05",
                    "ZP-P01",
                    "0007",
                    2,
                    0,
                    8.5,
                    state="待财务确认",
                    cust="合成乙门店",
                    wh="合成乙仓",
                ),
            ],
        },
    )
    _write_json(
        b_b1 / "库存查询快照.json",
        {
            "capturedAt": "2026-10-05 18:00:00",
            "records": [
                {
                    "goodsId": "0007",
                    "goodsName": "合成青茶",
                    "warehouseName": "合成乙仓",
                    "physicalQuantity": 12,
                    "availableQuantity": 10,
                }
            ],
        },
    )
    b_b2 = tmp_path / "zp_b_b2"
    _write_json(
        b_b2 / "销售明细查询_第1页.json",
        {
            "current": 1,
            "total": 1,
            "records": [
                _zp_rec("2026-10-12", "ZP-202", "0007", 5, 5, 8.5, cust="合成乙门店", wh="合成乙仓")
            ],
        },
    )
    _write_json(
        b_b2 / "库存查询快照.json",
        {
            "capturedAt": "2026-10-12 18:00:00",
            "records": [
                {
                    "goodsId": "0007",
                    "goodsName": "合成青茶",
                    "warehouseName": "合成乙仓",
                    "physicalQuantity": 9,
                    "availableQuantity": 7,
                }
            ],
        },
    )
    for src in (b_b1, b_b2, b_b1, b_b2):
        rep = _run_conn(admin_engine, zp_manifest_b, src, t_b)
        assert rep.report.allows_business_conclusions(), rep.report.blocking_errors

    # 验证批次数幂等（各仅 2 批）及最新库存快照
    with admin_engine.connect() as conn:
        cnt_a = conn.execute(
            text("SELECT COUNT(*) FROM sync_batches WHERE tenant_id=:t"), {"t": t_a}
        ).scalar_one()
        cnt_b = conn.execute(
            text("SELECT COUNT(*) FROM sync_batches WHERE tenant_id=:t"), {"t": t_b}
        ).scalar_one()
        stock_a = conn.execute(
            text(
                "SELECT on_hand, available FROM std_inventory_snapshots"
                " WHERE tenant_id=:t ORDER BY snapshot_date DESC LIMIT 1"
            ),
            {"t": t_a},
        ).first()
        stock_b = conn.execute(
            text(
                "SELECT on_hand, available FROM std_inventory_snapshots"
                " WHERE tenant_id=:t ORDER BY snapshot_date DESC LIMIT 1"
            ),
            {"t": t_b},
        ).first()
    assert cnt_a == 2
    assert cnt_b == 2
    assert tuple(float(x) for x in stock_a) == (28.0, 26.0)
    assert tuple(float(x) for x in stock_b) == (9.0, 7.0)

    # 舟谱甲指标核验（真实零退货）
    with as_role(t_a, "boss", "boss") as s:
        assert net_sales_cents(s, t_a, "2026-10-05", "2026-10-06") == 8000
        assert net_sales_cents(s, t_a, "2026-10-12", "2026-10-13") == 3000
        assert net_sales_cents(s, t_a, "2026-10-05", "2026-10-13") == 11000
        assert run_query(
            s, "period_net_sales", {"period_start": "2026-10-05", "period_end": "2026-10-06"}
        ) == [{"net_sales_cents": 8000}]
        assert run_query(
            s, "period_net_sales", {"period_start": "2026-10-12", "period_end": "2026-10-13"}
        ) == [{"net_sales_cents": 3000}]
        assert run_query(
            s, "period_net_sales", {"period_start": "2026-10-05", "period_end": "2026-10-13"}
        ) == [{"net_sales_cents": 11000}]

    # 舟谱乙指标核验（缺售后全待核）
    with as_role(t_b, "boss", "boss") as s:
        for ps, pe in (
            ("2026-10-05", "2026-10-06"),
            ("2026-10-12", "2026-10-13"),
            ("2026-10-05", "2026-10-13"),
        ):
            q_b = run_query(s, "period_net_sales", {"period_start": ps, "period_end": pe})
            assert q_b[0]["net_sales_cents"] is None
            assert q_b[0]["status"] == "待核"

    # 驾驶舱首页 & 原单 & 跨租户隔离（ZP-101 分别为 90 元 vs 25.50 元，独有单号跨户 404）
    app_a = create_app(local_identity=(t_a, "boss", "boss"))
    app_b = create_app(local_identity=(t_b, "boss", "boss"))
    headers = _auth("boss", "zp-pass")

    with TestClient(app_a) as ca:
        ov_a = ca.get(
            "/api/workbench/overview?period_start=2026-10-05&period_end=2026-10-13",
            headers=headers,
        ).json()["data"]
        assert ov_a["kpi"]["gross_sales_cents"] == 12000
        assert ov_a["kpi"]["returns_cents"] == 1000
        assert ov_a["kpi"]["net_sales_cents"] == 11000
        assert ov_a["kpi"]["return_coverage_status"] == "complete"
        assert "110.00 元" in ov_a["verdict"]
        home_a = ca.get("/", headers=headers).text
        assert "90.00 元（明细）" in home_a
        d_a = ca.get(_extract_doc_url(home_a, "ZP-101"), headers=headers)
        assert d_a.status_code == 200
        assert d_a.json()["detail"]["amount_cents"] == 9000
        forged = sign_detail_link("/d", "sales_order:ZP-202")
        assert ca.get(forged, headers=headers).status_code == 404

    with TestClient(app_b) as cb:
        ov_b = cb.get(
            "/api/workbench/overview?period_start=2026-10-05&period_end=2026-10-13",
            headers=headers,
        ).json()["data"]
        assert ov_b["kpi"]["gross_sales_cents"] == 6800
        assert ov_b["kpi"]["returns_cents"] is None
        assert ov_b["kpi"]["net_sales_cents"] is None
        assert ov_b["kpi"]["return_rate_pct"] is None
        assert ov_b["kpi"]["return_coverage_status"] == "missing"
        assert ov_b["kpi"]["pending_confirmation_order_count"] == 1
        assert ov_b["kpi"]["pending_confirmation_amount_cents"] == 1700
        assert "待核" in ov_b["verdict"]
        home_b = cb.get("/", headers=headers).text
        assert "25.50 元（明细）" in home_b
        assert "17.00 元（待财务确认）" in home_b
        assert "17.00 元（明细）" not in home_b
        d_b_101 = cb.get(_extract_doc_url(home_b, "ZP-101"), headers=headers)
        assert d_b_101.status_code == 200
        assert d_b_101.json()["detail"]["amount_cents"] == 2550
        d_b_p01 = cb.get(_extract_doc_url(home_b, "ZP-P01"), headers=headers)
        assert d_b_p01.status_code == 200
        assert d_b_p01.json()["detail"]["amount_label"] == "待财务确认计划金额"
        assert d_b_p01.json()["detail"]["amount_cents"] == 1700
        assert (
            cb.get(sign_detail_link("/d", "sales_order:ZP-201"), headers=headers).status_code == 404
        )

    # 舟谱乙新增一批有退货数据的日期后，跨覆盖/无覆盖整期查仍待核
    b_b3 = tmp_path / "zp_b_b3"
    _write_json(
        b_b3 / "销售明细查询_第1页.json",
        {
            "current": 1,
            "total": 1,
            "records": [
                _zp_rec(
                    "2026-10-19",
                    "ZP-301",
                    "0007",
                    2,
                    2,
                    10.0,
                    returned=0,
                    cust="合成乙门店",
                    wh="合成乙仓",
                )
            ],
        },
    )
    rep_b3 = _run_conn(admin_engine, zp_manifest_b, b_b3, t_b)
    assert rep_b3.report.allows_business_conclusions(), rep_b3.report.blocking_errors
    with as_role(t_b, "boss", "boss") as s:
        q_mix = run_query(
            s, "period_net_sales", {"period_start": "2026-10-05", "period_end": "2026-10-20"}
        )
        assert q_mix[0]["net_sales_cents"] is None
    with TestClient(app_b) as cb:
        ov_mix = cb.get(
            "/api/workbench/overview?period_start=2026-10-05&period_end=2026-10-20",
            headers=headers,
        ).json()["data"]
        assert ov_mix["kpi"]["gross_sales_cents"] == 8800
        assert ov_mix["kpi"]["returns_cents"] is None
        assert ov_mix["kpi"]["net_sales_cents"] is None


def test_qince_header_only_orders_and_pending_amount_and_granularity(
    admin_engine, monkeypatch, tmp_path: Path
) -> None:
    """勤策直营单头 Q-101/102/201 显示 160/90/135 与合计 385 元，无金额待核，发货单月报留粒度。"""
    t = f"t-qc-{tmp_path.name}"
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "qc-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "qc-secret-synthetic-32bytes-test-key")
    qc_manifest = _configure_connector(tmp_path / "inst_qc", "qince-sfa")

    b1 = tmp_path / "qc_b1"
    _write_json(
        b1 / "直营订单页面快照.json",
        {
            "complete": True,
            "source_rows": 2,
            "headers": ["订单号", "订单日期", "客户名称", "订货金额（元）"],
            "rows": [
                ["Q-101", "2026-10-05", "合成红店", "160.00"],
                ["Q-102", "2026-10-05", "合成蓝店", "90.00"],
            ],
        },
    )
    _write_json(
        b1 / "团队日报与拜访.json",
        {
            "business_date": "2026-10-05",
            "daily": {
                "roster": ["演练甲", "演练乙"],
                "selected_reports": [
                    {"employee": "演练甲", "reportDate": "2026-10-05"},
                    {"employee": "演练乙", "reportDate": "2026-10-05"},
                ],
                "submitted_employees": 2,
            },
            "visits": {
                "rows": [
                    {"temp_number": "V-101", "visitor": "演练甲", "终端名称": "合成红店"},
                    {"temp_number": "V-102", "visitor": "演练乙", "终端名称": "合成蓝店"},
                    {"temp_number": "V-103", "visitor": "演练甲", "终端名称": "合成红店"},
                ]
            },
        },
    )
    _write_csv(
        b1 / "发货单导出.csv", ["发货单号", "订单号", "发货金额"], [["FH-101", "Q-101", "160.00"]]
    )
    _write_csv(b1 / "订单月报.csv", ["月份", "直营订货总额"], [["2026-10", "385.00"]])

    b2 = tmp_path / "qc_b2"
    _write_json(
        b2 / "直营订单页面快照.json",
        {
            "complete": True,
            "source_rows": 2,
            "headers": ["订单号", "订单日期", "客户名称", "订货金额（元）"],
            "rows": [
                ["Q-201", "2026-10-12", "合成绿店", "135.00"],
                ["Q-NOAMT", "2026-10-12", "合成灰店", ""],
            ],
        },
    )
    _write_json(
        b2 / "团队日报与拜访.json",
        {
            "business_date": "2026-10-12",
            "daily": {"roster": ["演练甲", "演练乙"], "submitted_employees": 2},
            "visits": {
                "rows": [
                    {"temp_number": "V-201", "visitor": "演练乙", "终端名称": "合成红店"},
                    {"temp_number": "V-202", "visitor": "演练甲", "终端名称": "合成绿店"},
                ]
            },
        },
    )

    for src in (b1, b2, b1, b2):
        rep = _run_conn(admin_engine, qc_manifest, src, t)
        assert rep.report.allows_business_conclusions(), rep.report.blocking_errors

    with admin_engine.connect() as conn:
        extra_types = {
            r[0]: r[1]
            for r in conn.execute(
                text(
                    "SELECT doc_type, COUNT(*) FROM raw_documents "
                    "WHERE tenant_id=:t GROUP BY doc_type"
                ),
                {"t": t},
            ).fetchall()
        }
    assert extra_types.get("qince_visit") == 5
    assert extra_types.get("qince_delivery_header") == 1
    assert extra_types.get("qince_monthly_report") == 1

    app = create_app(local_identity=(t, "boss", "boss"))
    headers = _auth("boss", "qc-pass")
    with TestClient(app) as c:
        env = c.get(
            "/api/workbench/overview?period_start=2026-10-05&period_end=2026-10-13",
            headers=headers,
        ).json()
        assert env["availability"]["status"] == "partial"
        ov = env["data"]
        assert ov["mode"] == "header_only"
        assert ov["kpi"]["header_order_amount_cents"] == 38500
        assert ov["kpi"]["missing_header_amount_count"] == 1
        assert ov["kpi"]["net_sales_cents"] is None
        assert any("发货单单头" in er["title"] for er in ov["execution_records"])
        assert any("可回答" in note for note in ov["capability_notes"])

        home = c.get("/", headers=headers).text
        assert "160.00 元（" in home
        assert "90.00 元（" in home
        assert "135.00 元（" in home
        assert "金额待核" in home

        links = {h["doc_no"]: h["detail_url"] for h in ov["header_orders"]}
        assert all("sig=" not in u for u in links.values()), "列表 JSON 不得预签暴露 sig="
        expected = {"Q-101": 16000, "Q-102": 9000, "Q-201": 13500}
        for doc_no, exp_cents in expected.items():
            issued = c.get(links[doc_no], headers=headers)
            assert issued.status_code == 200
            resp = c.get(issued.json()["detail_url"], headers=headers)
            assert resp.status_code == 200
            d = resp.json()["detail"]
            assert d["amount_cents"] == exp_cents
            assert d["amount_label"] == "订货金额"
            assert d["amount_status"] == "header_only"
            assert d["line_count"] == 0
            assert "待核" in d["net_sales_status"]

        noamt_issued = c.get(links["Q-NOAMT"], headers=headers)
        assert noamt_issued.status_code == 200
        noamt = c.get(noamt_issued.json()["detail_url"], headers=headers)
        assert noamt.status_code == 200
        nd = noamt.json()["detail"]
        assert nd["amount_cents"] is None
        assert nd["amount_label"] == "金额待核"
        assert nd["amount_status"] == "pending"


def test_lakala_missing_warehouse_deliveries_and_sales_refunds(
    admin_engine, as_role, monkeypatch, tmp_path: Path
) -> None:
    """拉卡拉缺仓库 15 件已证交接正常入库，不虚构仓库，L-402 待核，净销 93.60。"""
    t = f"t-lk-{tmp_path.name}"
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "lk-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "lk-secret-synthetic-32bytes-test-key")
    lk_manifest = _configure_connector(tmp_path / "inst_lk", "lakala-yunzhanggui")

    def _item(iid: str, sku: str, q: int, price: int, ret: int = 0) -> dict[str, Any]:
        return {
            "id": iid,
            "skuCode": sku,
            "skuName": "合成青茶" if sku == "0007" else "合成米饼",
            "salesUnit": "件",
            "quantity": q,
            "actualUnitPrice": price,
            "actualTotalPrice": q * price,
            "refundAmount": ret * price,
            "refundedQuantity": ret,
        }

    def _order(no: str, cust: str, day: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "id": f"ID-{no}",
            "dataNumber": no,
            "creationTime": f"{day}T12:00:00+08:00",
            "shopId": "SIM-S",
            "customerId": cust,
            "customerName": f"合成店{cust}",
            "actualTotalPrice": sum(i["actualTotalPrice"] for i in items),
            "refundAmount": sum(i["refundAmount"] for i in items),
            "salesOrderItems": items,
        }

    b1 = tmp_path / "lk_b1"
    o1 = [
        _order(
            "L-401",
            "甲",
            "2026-10-05",
            [_item("401a", "0007", 8, 420, 2), _item("401b", "0062", 5, 600)],
        ),
        _order("L-402", "乙", "2026-10-05", [_item("402a", "0007", 2, 420)]),
    ]
    _write_json(b1 / "订单查询_第1页.json", {"pageNo": 1, "orders": o1})
    _write_json(b1 / "订单查询_第2页.json", {"pageNo": 2, "orders": [o1[-1]]})
    _write_csv(
        b1 / "仓库另附_交接单.csv",
        ["交接单号", "来源订单号", "来源行标识", "货号", "实发件数", "出库日期"],
        [
            ["D-401", "L-401", "401a", "0007", 6, "2026-10-05"],
            ["D-401", "L-401", "401b", "0062", 4, "2026-10-05"],
        ],
    )

    b2 = tmp_path / "lk_b2"
    _write_json(
        b2 / "订单查询_第1页.json",
        {
            "pageNo": 1,
            "orders": [_order("L-501", "乙", "2026-10-12", [_item("501a", "0062", 6, 600, 1)])],
        },
    )
    _write_csv(
        b2 / "仓库另附_交接单.csv",
        ["交接单号", "来源订单号", "来源行标识", "货号", "实发件数", "出库日期"],
        [["D-501", "L-501", "501a", "0062", 5, "2026-10-12"]],
    )

    for src in (b1, b2, b1, b2):
        rep = _run_conn(admin_engine, lk_manifest, src, t)
        assert rep.report.allows_business_conclusions(), rep.report.blocking_errors

    with admin_engine.connect() as conn:
        wh_cnt = conn.execute(
            text("SELECT COUNT(*) FROM std_warehouses WHERE tenant_id=:t"), {"t": t}
        ).scalar_one()
        null_wh_deliv = conn.execute(
            text("SELECT COUNT(*) FROM std_deliveries WHERE tenant_id=:t AND warehouse_id IS NULL"),
            {"t": t},
        ).scalar_one()
    assert wh_cnt == 0
    assert null_wh_deliv == 2

    with as_role(t, "boss", "boss") as s:
        assert float(ordered_base_qty(s, "", period=("2026-10-05", "2026-10-13"))) == 21.0
        assert float(evidenced_shipped_base_qty(s, "", period=("2026-10-05", "2026-10-13"))) == 15.0
        assert shipped_base_qty(s, "", period=("2026-10-05", "2026-10-13")) is None
        assert signed_base_qty(s, "", period=("2026-10-05", "2026-10-13")) is None
        assert net_shipped_base_qty(s, "", period=("2026-10-05", "2026-10-13")) is None
        assert net_sales_cents(s, t, "2026-10-05", "2026-10-13") == 9360

    app = create_app(local_identity=(t, "boss", "boss"))
    headers = _auth("boss", "lk-pass")
    with TestClient(app) as c:
        ov = c.get(
            "/api/workbench/overview?period_start=2026-10-05&period_end=2026-10-13",
            headers=headers,
        ).json()["data"]
        assert ov["kpi"]["gross_sales_cents"] == 10800
        assert ov["kpi"]["returns_cents"] == 1440
        assert ov["kpi"]["net_sales_cents"] == 9360
        home = c.get("/", headers=headers).text
        d401 = c.get(_extract_doc_url(home, "L-401"), headers=headers).json()["detail"]
        assert d401["amount_cents"] == 6360
        assert d401["amount_status"] == "from_lines"

        ful = c.get(
            "/api/workbench/fulfillment?period_start=2026-10-05&period_end=2026-10-13",
            headers=headers,
        ).json()["data"]
        assert ful["kpi"]["ordered_base_qty"] == pytest.approx(21.0)
        assert ful["kpi"]["evidenced_shipped_base_qty"] == pytest.approx(15.0)
        assert ful["kpi"]["shipped_base_qty"] is None
        assert ful["kpi"]["fulfill_rate_pct"] is None
        assert ful["kpi"]["signed_base_qty"] is None
        assert ful["kpi"]["verified_return_received_base_qty"] is None
        assert ful["kpi"]["deliveries_missing_warehouse_count"] == 2
        assert any(u["doc_no"] == "L-402" for u in ful["uncovered_orders"])


def test_same_order_same_sku_two_lines_partial_handover_no_double_claim(
    seed, as_role, monkeypatch
) -> None:
    """同单同 SKU 两行（5 件 + 2 件，仅首行交接 4 件）不能被第二行误认领。"""
    t = seed.tenant_id
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "dup-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "dup-secret-synthetic-32bytes-test-ke")

    pkg = StandardPackage(
        tenant_id=t,
        batch_hash="dup-sku-b1",
        data_cutoff_at="2026-10-05T12:00:00+08:00",
        exporter_name="test-erp",
        tables={
            "customers": [
                {"external_code": "C1", "name": "合成同品客户", "customer_role": "terminal"}
            ],
            "products": [{"sku": "SKU-DUP", "name": "合成同品饮料", "base_category": "饮料"}],
            "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
            "sales_orders": [
                {
                    "doc_no": "DUP-1",
                    "business_date": "2026-10-05",
                    "posted_at": "2026-10-05T10:00:00+08:00",
                    "customer_name": "合成同品客户",
                }
            ],
            "sales_order_lines": [
                {
                    "doc_no": "DUP-1",
                    "line_no": "1",
                    "sku": "SKU-DUP",
                    "trade_unit": "件",
                    "trade_qty": "5",
                    "trade_unit_price": "10.00",
                    "base_unit": "件",
                    "base_qty": "5",
                    "ordered_base_qty": "5",
                },
                {
                    "doc_no": "DUP-1",
                    "line_no": "2",
                    "sku": "SKU-DUP",
                    "trade_unit": "件",
                    "trade_qty": "2",
                    "trade_unit_price": "10.00",
                    "base_unit": "件",
                    "base_qty": "2",
                    "ordered_base_qty": "2",
                },
            ],
            "deliveries": [
                {
                    "doc_no": "DL-1",
                    "business_date": "2026-10-05",
                    "posted_at": "2026-10-05T12:00:00+08:00",
                    "sales_order_doc": "DUP-1",
                    "warehouse_name": "主仓",
                }
            ],
            "delivery_lines": [
                {
                    "doc_no": "DL-1",
                    "line_no": "1",
                    "sku": "SKU-DUP",
                    "base_qty": "4",
                    "order_doc_no": "DUP-1",
                    "order_line_no": "1",
                }
            ],
        },
        source_system="test-erp",
    )
    with seed.session() as s, s.begin():
        res = import_package(s, pkg)
    assert not res.skipped_as_duplicate

    with as_role(t, "boss", "boss") as s:
        assert float(ordered_base_qty(s, "", period=("2026-10-05", "2026-10-06"))) == 7.0
        assert float(evidenced_shipped_base_qty(s, "", period=("2026-10-05", "2026-10-06"))) == 4.0
        assert shipped_base_qty(s, "", period=("2026-10-05", "2026-10-06")) is None
        prim = run_primitive(s, t, "shipped_base_qty", period=("2026-10-05", "2026-10-06"))
        assert prim.total is None

    app = create_app(local_identity=(t, "boss", "boss"))
    with TestClient(app) as c:
        ful = c.get(
            "/api/workbench/fulfillment?period_start=2026-10-05&period_end=2026-10-06",
            headers=_auth("boss", "dup-pass"),
        ).json()["data"]
        assert ful["kpi"]["ordered_base_qty"] == pytest.approx(7.0)
        assert ful["kpi"]["evidenced_shipped_base_qty"] == pytest.approx(4.0)
        assert ful["kpi"]["shipped_base_qty"] is None
        assert ful["kpi"]["fulfill_rate_pct"] is None
        assert ful["kpi"]["covered_order_lines"] == 1
        assert ful["kpi"]["total_order_lines"] == 2
        by_ordered = {int(row["ordered_base_qty"]): row for row in ful["order_line_fulfillment"]}
        assert by_ordered[5]["delivery_covered"] is True
        assert by_ordered[5]["evidenced_shipped_base_qty"] == pytest.approx(4.0)
        assert by_ordered[2]["delivery_covered"] is False
        assert by_ordered[2]["evidenced_shipped_base_qty"] == pytest.approx(0.0)


def test_kunming_demandnum_retention_old_instance_reimport_and_regressions(
    admin_engine, seed, as_role, monkeypatch, tmp_path: Path
) -> None:
    """中科直映 demandNum 保留原值、旧实例缺 ordered_base_qty 重导无损补齐及零毛利与阻断回归。"""
    t = seed.tenant_id
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "km-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "km-secret-synthetic-32bytes-test-key")
    src_dir = tmp_path / "km_src"
    _write_csv(
        src_dir / "customers.csv",
        ["客户编码", "名称", "客户类型"],
        [["M1", "合成门店1", "terminal"], ["M2", "合成门店2", "terminal"]],
    )
    _write_csv(
        src_dir / "products.csv",
        ["商品编码", "名称", "品类"],
        [
            ["DEMO-Z-A", "演练乌龙茶", "饮料"],
            ["DEMO-Z-B", "演练苏打水", "饮料"],
            ["DEMO-Z-C", "演练山楂汁", "饮料"],
        ],
    )
    _write_csv(src_dir / "warehouses.csv", ["名称", "仓库类型"], [["合成虚拟履约仓", "virtual"]])
    _write_csv(
        src_dir / "sales_orders.csv",
        ["单据号", "业务日期", "客户名称"],
        [
            ["ZK-101", "2026-10-05", "合成门店1"],
            ["ZK-102", "2026-10-05", "合成门店2"],
            ["ZK-201", "2026-10-12", "合成门店1"],
        ],
    )
    _write_csv(
        src_dir / "sales_order_lines.csv",
        [
            "单据号",
            "行号",
            "商品编码",
            "交易单位",
            "交易数量",
            "成交单价",
            "基础单位",
            "基础数量",
            "demandNum",
        ],
        [
            ["ZK-101", "1", "DEMO-Z-A", "瓶", "7", "7.50", "瓶", "7", "10"],
            ["ZK-101", "2", "DEMO-Z-B", "瓶", "3", "12.00", "瓶", "3", "3"],
            ["ZK-102", "1", "DEMO-Z-C", "瓶", "5", "6.25", "瓶", "5", "5"],
            ["ZK-201", "1", "DEMO-Z-A", "瓶", "10", "7.50", "瓶", "10", "12"],
            ["ZK-201", "2", "DEMO-Z-B", "瓶", "4", "12.00", "瓶", "4", "4"],
        ],
    )
    _write_csv(
        src_dir / "deliveries.csv",
        ["单据号", "业务日期", "仓库名称", "关联订单号"],
        [
            ["PF-ZK-101", "2026-10-05", "合成虚拟履约仓", "ZK-101"],
            ["PF-ZK-102", "2026-10-05", "合成虚拟履约仓", "ZK-102"],
            ["PF-ZK-201", "2026-10-12", "合成虚拟履约仓", "ZK-201"],
        ],
    )
    _write_csv(
        src_dir / "delivery_lines.csv",
        ["单据号", "行号", "商品编码", "基础数量", "签收数量", "关联订单号", "关联订单行号"],
        [
            ["PF-ZK-101", "1", "DEMO-Z-A", "8", "7", "ZK-101", "1"],
            ["PF-ZK-101", "2", "DEMO-Z-B", "3", "3", "ZK-101", "2"],
            ["PF-ZK-102", "1", "DEMO-Z-C", "5", "5", "ZK-102", "1"],
            ["PF-ZK-201", "1", "DEMO-Z-A", "11", "10", "ZK-201", "1"],
            ["PF-ZK-201", "2", "DEMO-Z-B", "4", "4", "ZK-201", "2"],
        ],
    )
    _write_csv(
        src_dir / "returns.csv",
        ["单据号", "业务日期", "客户名称"],
        [["ZKA-101", "2026-10-05", "合成门店1"], ["ZKA-201", "2026-10-12", "合成门店1"]],
    )
    _write_csv(
        src_dir / "return_lines.csv",
        [
            "单据号",
            "行号",
            "商品编码",
            "交易单位",
            "交易数量",
            "成交单价",
            "基础单位",
            "基础数量",
            "关联订单号",
        ],
        [
            ["ZKA-101", "1", "DEMO-Z-B", "瓶", "1", "12.00", "瓶", "1", "ZK-101"],
            ["ZKA-201", "1", "DEMO-Z-A", "瓶", "2", "7.50", "瓶", "2", "ZK-201"],
        ],
    )

    old_map_path = tmp_path / "km_old_map.yaml"
    base_map: dict[str, Any] = {
        "amount_unit": "yuan",
        "tables": {
            "customers": {
                "file": "customers.csv",
                "columns": {
                    "external_code": {"source": "客户编码"},
                    "name": {"source": "名称"},
                    "customer_role": {"source": "客户类型"},
                },
            },
            "products": {
                "file": "products.csv",
                "columns": {
                    "sku": {"source": "商品编码"},
                    "name": {"source": "名称"},
                    "base_category": {"source": "品类"},
                },
            },
            "warehouses": {
                "file": "warehouses.csv",
                "columns": {"name": {"source": "名称"}, "warehouse_type": {"source": "仓库类型"}},
            },
            "sales_orders": {
                "file": "sales_orders.csv",
                "columns": {
                    "doc_no": {"source": "单据号"},
                    "business_date": {"source": "业务日期"},
                    "customer_name": {"source": "客户名称"},
                },
            },
            "sales_order_lines": {
                "file": "sales_order_lines.csv",
                "columns": {
                    "doc_no": {"source": "单据号"},
                    "line_no": {"source": "行号"},
                    "sku": {"source": "商品编码"},
                    "trade_unit": {"source": "交易单位"},
                    "trade_qty": {"source": "交易数量"},
                    "trade_unit_price": {"source": "成交单价", "convert": "amount"},
                    "base_unit": {"source": "基础单位"},
                    "base_qty": {"source": "基础数量"},
                },
            },
            "deliveries": {
                "file": "deliveries.csv",
                "columns": {
                    "doc_no": {"source": "单据号"},
                    "business_date": {"source": "业务日期"},
                    "warehouse_name": {"source": "仓库名称"},
                    "sales_order_doc": {"source": "关联订单号"},
                },
            },
            "delivery_lines": {
                "file": "delivery_lines.csv",
                "columns": {
                    "doc_no": {"source": "单据号"},
                    "line_no": {"source": "行号"},
                    "sku": {"source": "商品编码"},
                    "base_qty": {"source": "基础数量"},
                    "signed_base_qty": {"source": "签收数量"},
                    "order_doc_no": {"source": "关联订单号"},
                    "order_line_no": {"source": "关联订单行号"},
                },
            },
            "returns": {
                "file": "returns.csv",
                "columns": {
                    "doc_no": {"source": "单据号"},
                    "business_date": {"source": "业务日期"},
                    "customer_name": {"source": "客户名称"},
                },
            },
            "return_lines": {
                "file": "return_lines.csv",
                "columns": {
                    "doc_no": {"source": "单据号"},
                    "line_no": {"source": "行号"},
                    "sku": {"source": "商品编码"},
                    "trade_unit": {"source": "交易单位"},
                    "trade_qty": {"source": "交易数量"},
                    "trade_unit_price": {"source": "成交单价", "convert": "amount"},
                    "base_unit": {"source": "基础单位"},
                    "base_qty": {"source": "基础数量"},
                    "order_doc_no": {"source": "关联订单号"},
                },
            },
        },
    }
    old_map_path.write_text(yaml.safe_dump(base_map, allow_unicode=True, sort_keys=False))
    old_pkg, _ = read_package(src_dir, load_mapping(old_map_path), t, [], source_system="km-old")
    with seed.session() as s, s.begin():
        old_res = import_package(s, old_pkg)
    assert not old_res.skipped_as_duplicate

    # 2) 升级后配置直映 demandNum 并重导（不重复建行/翻倍，回填 ordered_base_qty + 留 demandNum）
    new_map = json.loads(json.dumps(base_map))
    new_map["tables"]["sales_order_lines"]["columns"]["ordered_base_qty"] = {"source": "demandNum"}
    new_map_path = tmp_path / "km_new_map.yaml"
    new_map_path.write_text(yaml.safe_dump(new_map, allow_unicode=True, sort_keys=False))
    new_pkg, _ = read_package(src_dir, load_mapping(new_map_path), t, [], source_system="km-new")
    assert all("demandNum" in ln for ln in new_pkg.tables["sales_order_lines"])

    with seed.session() as s, s.begin():
        up_res = import_package(s, new_pkg)
    assert not up_res.skipped_as_duplicate

    with admin_engine.connect() as conn:
        line_cnt = conn.execute(
            text("SELECT COUNT(*) FROM std_sales_order_lines WHERE tenant_id=:t"), {"t": t}
        ).scalar_one()
        raw_demands = (
            conn.execute(
                text(
                    "SELECT payload->>'demandNum' FROM raw_documents "
                    "WHERE tenant_id=:t AND batch_id=:bid AND doc_type='sales_order_lines' "
                    "AND payload ? 'demandNum'"
                ),
                {"t": t, "bid": up_res.batch_id},
            )
            .scalars()
            .all()
        )
    assert line_cnt == 5
    assert sorted(raw_demands) == ["10", "12", "3", "4", "5"]

    with as_role(t, "boss", "boss") as s:
        assert float(ordered_base_qty(s, "", period=("2026-10-05", "2026-10-13"))) == 34.0
        assert float(shipped_base_qty(s, "", period=("2026-10-05", "2026-10-13"))) == 31.0
        assert float(signed_base_qty(s, "", period=("2026-10-05", "2026-10-13"))) == 29.0
        assert net_sales_cents(s, t, "2026-10-05", "2026-10-13") == 21575
        gp_cents, miss_rows, _ = gross_profit_one_cents(s, t, "2026-10-05", "2026-10-13")
        assert miss_rows == 7
        assert gp_cents == 0

    app = create_app(local_identity=(t, "boss", "boss"))
    with TestClient(app) as c:
        ov_km = c.get(
            "/api/workbench/overview?period_start=2026-10-05&period_end=2026-10-13",
            headers=_auth("boss", "km-pass"),
        ).json()["data"]
        assert ov_km["kpi"]["gross_profit_one_cents"] is None
        assert "毛利待核" in ov_km["verdict"]
        ful = c.get(
            "/api/workbench/fulfillment?period_start=2026-10-05&period_end=2026-10-13",
            headers=_auth("boss", "km-pass"),
        ).json()["data"]
        assert ful["kpi"]["ordered_base_qty"] == pytest.approx(34.0)
        assert ful["kpi"]["shipped_base_qty"] == pytest.approx(31.0)
        assert ful["kpi"]["signed_base_qty"] == pytest.approx(29.0)
        assert ful["kpi"]["shortage_base_qty"] == pytest.approx(2.0)
        assert ful["kpi"]["fulfill_rate_pct"] == pytest.approx(91.18)

    # 3) 回归：盈亏相抵成本齐全零毛利显示 0.00 + 重复 CK-101 单头阻断
    even_pkg = StandardPackage(
        tenant_id=t,
        batch_hash="km-even-gp",
        data_cutoff_at="2026-10-19T10:00:00+08:00",
        exporter_name="km-even",
        tables={
            "products": [{"sku": "SKU-EVEN", "name": "演练盈亏平衡品", "base_category": "饮料"}],
            "sales_orders": [
                {
                    "doc_no": "EVEN-1",
                    "business_date": "2026-10-19",
                    "posted_at": "2026-10-19T10:00:00+08:00",
                    "customer_name": "合成门店1",
                }
            ],
            "sales_order_lines": [
                {
                    "doc_no": "EVEN-1",
                    "line_no": "1",
                    "sku": "SKU-EVEN",
                    "trade_unit": "瓶",
                    "trade_qty": "3",
                    "trade_unit_price": "10.00",
                    "base_unit": "瓶",
                    "base_qty": "3",
                    "unit_cost": "10.00",
                }
            ],
            "returns": [],
        },
        source_system="km-even",
    )
    with seed.session() as s, s.begin():
        import_package(s, even_pkg)
        upsert_fee_entry(
            s,
            t,
            "2026-10",
            "厂",
            "月返",
            confirmed_comp_cents=0,
            advanced_cents=0,
            cost_offset_cents=0,
        )
    with TestClient(app) as c:
        ov_even = c.get(
            "/api/workbench/overview?period_start=2026-10-19&period_end=2026-10-20",
            headers=_auth("boss", "km-pass"),
        ).json()["data"]
        assert ov_even["kpi"]["gross_profit_one_cents"] == 0
        assert "0.00 元" in ov_even["verdict"]

    dup_pkg = StandardPackage(
        tenant_id=t,
        batch_hash="ck-dup",
        data_cutoff_at="2026-10-05T10:00:00+08:00",
        exporter_name="km-dup",
        tables={
            "sales_orders": [
                {
                    "doc_no": "CK-101",
                    "business_date": "2026-10-05",
                    "posted_at": "2026-10-05T10:00:00+08:00",
                    "customer_name": "合成门店1",
                },
                {
                    "doc_no": "CK-101",
                    "business_date": "2026-10-05",
                    "posted_at": "2026-10-05T10:00:00+08:00",
                    "customer_name": "合成门店1",
                },
            ]
        },
        source_system="km-dup",
    )
    with pytest.raises(ImportRejected), seed.session() as s, s.begin():
        import_package(s, dup_pkg)


def test_adapter_source_diagnostics_states(tmp_path: Path) -> None:
    """缺表、无权限、未授权与筛选结果为零行各自明确区分提示。"""
    zp_manifest = _REPO_ROOT / "configs" / "connectors" / "zhoupu-erp" / "manifest.yaml"

    empty_dir = tmp_path / "missing_tbl"
    empty_dir.mkdir()
    r_missing = run_file_import_connector(
        zp_manifest, source_dir=empty_dir, tenant_id="t-diag", dry_run=True
    )
    assert not r_missing.report.allows_business_conclusions()
    assert any(d["status"] == "missing_table" for d in r_missing.report.source_diagnostics)

    unauth_dir = tmp_path / "unauth"
    unauth_dir.mkdir()
    _write_json(
        unauth_dir / "_source_status.json",
        {"authorized": False, "reason": "待经办人完成短信与滑块授权"},
    )
    r_unauth = run_file_import_connector(
        zp_manifest, source_dir=unauth_dir, tenant_id="t-diag", dry_run=True
    )
    assert not r_unauth.report.allows_business_conclusions()
    assert any(d["status"] == "unauthorized" for d in r_unauth.report.source_diagnostics)

    noperm_dir = tmp_path / "noperm"
    noperm_dir.mkdir()
    _write_json(
        noperm_dir / "_source_status.json",
        {
            "authorized": True,
            "denied_tables": [{"table": "B2B销售订单", "reason": "云收银账号无 B2B 订单模块权限"}],
        },
    )
    r_noperm = run_file_import_connector(
        _REPO_ROOT / "configs" / "connectors" / "lakala-yunzhanggui" / "manifest.yaml",
        source_dir=noperm_dir,
        tenant_id="t-diag",
        dry_run=True,
    )
    assert not r_noperm.report.allows_business_conclusions()
    assert any(d["status"] == "no_permission" for d in r_noperm.report.source_diagnostics)

    zero_dir = tmp_path / "zero_rows"
    zero_dir.mkdir()
    _write_json(zero_dir / "销售明细查询_第1页.json", {"current": 1, "total": 0, "records": []})
    r_zero = run_file_import_connector(
        zp_manifest, source_dir=zero_dir, tenant_id="t-diag", dry_run=True
    )
    assert not r_zero.report.allows_business_conclusions()
    assert any(d["status"] == "zero_rows_filtered" for d in r_zero.report.source_diagnostics)


def test_missing_returns_with_dimensions_and_assignments_all_cockpit_tabs_200(
    admin_engine, monkeypatch, tmp_path: Path
) -> None:
    """缺售后且配置线路维度与业务员片区时，十视角全部 HTTP 200 且不泄露退前金额为净销售。"""
    t = f"t-dim-nr-{tmp_path.name}"
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "dim-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "dim-secret-synthetic-32bytes-test-ke")

    zp_manifest = _configure_connector(tmp_path / "inst_dim", "zhoupu-erp")
    b1 = tmp_path / "zp_dim_b1"
    _write_json(
        b1 / "销售明细查询_第1页.json",
        {
            "current": 1,
            "total": 1,
            "records": [
                _zp_rec("2026-10-05", "ZP-D1", "0007", 3, 3, 10.0, cust="合成线路店", wh="合成仓")
            ],
        },
    )
    rep = _run_conn(admin_engine, zp_manifest, b1, t)
    assert rep.report.allows_business_conclusions(), rep.report.blocking_errors

    with admin_engine.begin() as conn:
        row_c = conn.execute(
            text(
                "SELECT vc.customer_id, vc.natural_key FROM v_canonical_customers vc"
                " WHERE vc.tenant_id=:t AND vc.name='合成线路店'"
            ),
            {"t": t},
        ).one()
        cid, cust_nkey = int(row_c[0]), str(row_c[1])
        conn.execute(
            text(
                'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                "exporter_name, batch_hash) SELECT CAST(:t AS text), now(), 'test-fixture', "
                "'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS (SELECT 1 FROM "
                'sync_batches WHERE tenant_id = CAST(:t AS text)) ON CONFLICT (tenant_id, '
                'batch_hash) DO NOTHING RETURNING batch_id), _b AS (SELECT batch_id FROM _ins '
                'UNION ALL SELECT batch_id FROM sync_batches WHERE tenant_id = CAST(:t AS '
                'text)) INSERT INTO std_assignments (tenant_id, customer_id, rep_user_id, '
                "valid_from, assignment_source, import_batch_id) VALUES (:t, :cid, 'rep-1', "
                "'2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1))"
            ),
            {"t": t, "cid": cid},
        )
        conn.execute(
            text(
                "INSERT INTO ont_dimensions (tenant_id, dim_key, name, target_entity_type)"
                " VALUES (:t, 'route', '线路', 'customer')"
            ),
            {"t": t},
        )
        conn.execute(
            text(
                "INSERT INTO ont_dimension_nodes (tenant_id, node_key, dim_key, code, name)"
                " VALUES (:t, 'route:r1', 'route', 'r1', '一区线路')"
            ),
            {"t": t},
        )
        conn.execute(
            text(
                "INSERT INTO ont_entity_dimension_bindings"
                " (tenant_id, binding_key, entity_type, entity_key, dim_key, node_key, valid_from)"
                " VALUES (:t, 'bind-r1', 'customer', :ek, 'route', 'route:r1', '2026-01-01')"
            ),
            {"t": t, "ek": cust_nkey},
        )
    # 补一条出库交接单解锁 fulfillment 页，验证缺售后时退货率排行置空而非报 0%
    dl_pkg = StandardPackage(
        tenant_id=t,
        batch_hash="dl-dim-nr",
        data_cutoff_at="2026-10-05T12:00:00+08:00",
        exporter_name="test-dim",
        tables={
            "deliveries": [
                {
                    "doc_no": "DL-DIM-1",
                    "business_date": "2026-10-05",
                    "posted_at": "2026-10-05T12:00:00+08:00",
                    "sales_order_doc": "ZP-D1",
                }
            ],
            "delivery_lines": [
                {
                    "doc_no": "DL-DIM-1",
                    "line_no": "1",
                    "sku": "0007",
                    "base_qty": "3",
                    "order_doc_no": "ZP-D1",
                }
            ],
        },
        source_system="test-dim",
    )
    with Session(admin_engine) as s, s.begin():
        import_package(s, dl_pkg)

    app = create_app(local_identity=(t, "boss", "boss"))
    headers = _auth("boss", "dim-pass")
    tabs = (
        "overview",
        "weekly",
        "operations",
        "products",
        "efficiency",
        "data-ontology",
        "finance",
        "procurement",
        "fulfillment",
        "expenses-roi",
    )
    with TestClient(app) as c:
        payloads: dict[str, Any] = {}
        for tab in tabs:
            resp = c.get(
                f"/api/workbench/{tab}?period_start=2026-10-05&period_end=2026-10-06",
                headers=headers,
            )
            assert resp.status_code == 200, (tab, resp.text)
            payloads[tab] = resp.json()["data"]

        assert payloads["overview"]["route_distribution"] == []
        assert payloads["overview"]["kpi"]["net_sales_cents"] is None
        assert payloads["efficiency"]["team_kpi"]["team_net_sales_cents"] is None
        assert payloads["efficiency"]["ranking"] == []
        assert payloads["efficiency"]["rep_rows"][0]["net_sales_cents"] is None
        assert payloads["finance"]["dimension_margins"][0]["net_sales_cents"] is None
        assert payloads["fulfillment"]["return_rate_ranking"] == []


def test_qince_with_order_line_csv_upgrades_to_confirmed_lines(
    admin_engine, monkeypatch, tmp_path: Path
) -> None:
    """勤策目录同时提供 *商品行*.csv 时写入商品明细行并披露，缺售后仍保持净销待核。"""
    t = f"t-qc-ln-{tmp_path.name}"
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "qcln-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "qcln-secret-synthetic-32bytes-test-k")
    qc_manifest = _configure_connector(tmp_path / "inst_qc_ln", "qince-sfa")

    src = tmp_path / "qc_with_lines"
    _write_json(
        src / "直营订单页面快照.json",
        {
            "complete": True,
            "source_rows": 1,
            "headers": ["订单号", "订单日期", "客户名称", "订货金额（元）"],
            "rows": [["Q-LN-1", "2026-10-05", "合成有行店", "160.00"]],
        },
    )
    _write_csv(
        src / "直营订单商品行.csv",
        ["订单号", "行号", "商品编码", "商品名称", "交易单位", "交易数量", "成交单价"],
        [["Q-LN-1", "1", "SKU-Q1", "合成红茶", "件", "8", "20.00"]],
    )
    rep = _run_conn(admin_engine, qc_manifest, src, t)
    assert rep.report.allows_business_conclusions(), rep.report.blocking_errors

    app = create_app(local_identity=(t, "boss", "boss"))
    headers = _auth("boss", "qcln-pass")
    with TestClient(app) as c:
        env = c.get(
            "/api/workbench/overview?period_start=2026-10-05&period_end=2026-10-06",
            headers=headers,
        ).json()
        assert env["availability"]["status"] == "ready"
        assert env["data"]["kpi"]["gross_sales_cents"] == 16000
        assert env["data"]["kpi"]["net_sales_cents"] is None
        home = c.get("/", headers=headers).text
        detail = c.get(_extract_doc_url(home, "Q-LN-1"), headers=headers).json()["detail"]
        assert detail["amount_status"] == "from_lines"
        assert detail["amount_cents"] == 16000
        assert detail["line_count"] == 1
