"""WO-49 预警雷达回归契约测试（U05/U06/U09/U10/U11）。

- U09：价格倒挂 alert_key 绑定本期已确认订单行证据批次摘要：同批查询稳定、
  旧证据「已处理」存档不压掉新增证据的新批次、key 长度合法、存量档保留不清理。
- U10：本期已确认红冲按行冲抵原倒挂（部分冲减金额正确、全冲无亏损不报警）；
  待确认与期间外红冲不得提前消损。
- U11：单类目预演不再因缺 drop_meta['basis'] 崩溃，方法说明仅展示参与口径。
- U06：summary 分项按口径单列（人员异动销售下滑 / 大户预计月毛利 / 大户预计月销），
  跨口径不混加，多种口径并存时 total_impact_cents 为空。
- U05：无任何销售/同步覆盖时不触发掉单/人效下降等依赖交易的结论。

全部使用合成数据，不读任何客户导出表或生产数据。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy import text

from shangmao.api.alert_radar import execute_alert_action, query_alert_radar
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters
from shangmao.db.session import rls_session
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package

pytestmark = pytest.mark.contract

_FLT = CockpitFilters(
    period_start="2026-09-01",
    period_end="2026-10-01",
    as_of_date="2026-09-30",
)


def _ord(
    doc_no: str,
    business_date: str,
    customer_name: str,
    *,
    is_reversal: bool = False,
    original_doc_no: str | None = None,
    order_status: str = "confirmed",
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "doc_no": doc_no,
        "business_date": business_date,
        "customer_name": customer_name,
    }
    if is_reversal:
        row["is_reversal"] = True
    if original_doc_no:
        row["original_doc_no"] = original_doc_no
    if order_status != "confirmed":
        row["order_status"] = order_status
    return row


def _line(
    doc_no: str,
    sku: str,
    qty: str,
    *,
    price: str = "6.00",
    cost: str = "10.00",
) -> dict[str, str]:
    """倒挂行：成交 6 元 < 进价 10 元，每件净亏 400 分。"""
    return {
        "doc_no": doc_no,
        "line_no": "1",
        "sku": sku,
        "trade_unit": "箱",
        "trade_qty": qty,
        "trade_unit_price": price,
        "base_unit": "件",
        "base_qty": qty,
        "unit_cost": cost,
    }


def _import_pkg(seed: Any, t: str, tag: str, tables: dict[str, list[dict[str, Any]]]) -> None:
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"wo49-radar-{tag}-{t}",
                data_cutoff_at="2026-09-30T23:59:59+08:00",
                exporter_name="wo49-radar-test",
                source_system="erp_demo",
                tables=tables,
            ),
        )


def _inversion_alerts(radar: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        a["entity_key"]: a
        for a in radar["active_alerts"]
        if a["category"] == "price_inversion_margin_bleed"
    }


def test_wo49_radar_u09_u10_u11_inversion_key_netting_and_single_category(
    app_engine: Any, seed: Any
) -> None:
    """U09/U10/U11：证据批次 key、按期红冲冲抵与单类目预演方法说明。"""
    t = str(seed.tenant_id)
    store = "wo49倒挂验证店"
    _import_pkg(
        seed,
        t,
        "inv",
        {
            "customers": [{"external_code": "ST-INV", "name": store, "customer_role": "terminal"}],
            "products": [
                {"sku": "SKU-INV-P", "name": "wo49倒挂零食部分冲", "base_category": "零食"},
                {"sku": "SKU-INV-F", "name": "wo49倒挂零食全冲", "base_category": "零食"},
                {"sku": "SKU-INV-PD", "name": "wo49倒挂零食待确认", "base_category": "零食"},
                {"sku": "SKU-INV-OD", "name": "wo49倒挂零食期间外", "base_category": "零食"},
            ],
            "sales_orders": [
                # U10 部分冲减：50 件亏 20000 分，期内已确认红冲 30 件冲抵 12000 分
                _ord("SO-INV-P1", "2026-09-10", store),
                _ord(
                    "SO-REV-P", "2026-09-20", store, is_reversal=True, original_doc_no="SO-INV-P1"
                ),
                # U10 全冲：20 件亏 8000 分被同额红冲全额冲抵 -> 净亏损 0，不报警
                _ord("SO-INV-F1", "2026-09-12", store),
                _ord(
                    "SO-REV-F", "2026-09-18", store, is_reversal=True, original_doc_no="SO-INV-F1"
                ),
                # U10 待确认红冲：不得提前消损 -> 仍按 25 件 10000 分报警
                _ord("SO-INV-PD1", "2026-09-15", store),
                _ord(
                    "SO-REV-PD",
                    "2026-09-19",
                    store,
                    is_reversal=True,
                    original_doc_no="SO-INV-PD1",
                    order_status="pending_confirmation",
                ),
                # U10 期间外红冲（期前/期后已确认）：不得提前消损 -> 仍按 10000 分报警
                _ord("SO-INV-OD1", "2026-09-15", store),
                _ord("SO-REV-OD-EARLY", "2026-08-20", store, is_reversal=True),
                _ord(
                    "SO-REV-OD-LATE",
                    "2026-10-05",
                    store,
                    is_reversal=True,
                    original_doc_no="SO-INV-OD1",
                ),
            ],
            "sales_order_lines": [
                _line("SO-INV-P1", "SKU-INV-P", "50"),
                _line("SO-REV-P", "SKU-INV-P", "30"),
                _line("SO-INV-F1", "SKU-INV-F", "20"),
                _line("SO-REV-F", "SKU-INV-F", "20"),
                _line("SO-INV-PD1", "SKU-INV-PD", "25"),
                _line("SO-REV-PD", "SKU-INV-PD", "25"),
                _line("SO-INV-OD1", "SKU-INV-OD", "25"),
                _line("SO-REV-OD-EARLY", "SKU-INV-OD", "25"),
                _line("SO-REV-OD-LATE", "SKU-INV-OD", "25"),
            ],
        },
    )

    boss = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
    with rls_session(t, "boss-1", "boss", engine=app_engine) as s:
        # ---- U10：按期间确认的红冲冲抵原倒挂 ----
        radar = query_alert_radar(s, boss, _FLT)
        inv = _inversion_alerts(radar)
        assert {"SKU-INV-P", "SKU-INV-PD", "SKU-INV-OD"} <= set(inv)
        # 全冲无亏损：净亏损归零的 SKU 不再报警
        assert "SKU-INV-F" not in inv
        # 部分冲减正确：20000 - 12000 = 8000
        assert inv["SKU-INV-P"]["impact_cents"] == 8000
        assert inv["SKU-INV-P"]["reversal_offset_cents"] == 12000
        assert inv["SKU-INV-P"]["evidence_order_count"] == 2
        assert "红冲" in inv["SKU-INV-P"]["derivation_note"]
        # 待确认红冲不得提前消损
        assert inv["SKU-INV-PD"]["impact_cents"] == 10000
        assert inv["SKU-INV-PD"]["reversal_offset_cents"] == 0
        # 期间外红冲不得提前消损
        assert inv["SKU-INV-OD"]["impact_cents"] == 10000
        assert inv["SKU-INV-OD"]["reversal_offset_cents"] == 0

        # ---- U09：key 绑定确认订单行证据批次 ----
        k1 = inv["SKU-INV-P"]["alert_key"]
        assert k1.startswith("price_inversion:SKU-INV-P:")
        assert len(k1.split(":")) == 3
        assert len(k1.rsplit(":", 1)[-1]) == 12
        assert len(k1) <= 180
        # 同一批查询保持稳定
        r2 = query_alert_radar(s, boss, _FLT)
        assert (
            next(a["alert_key"] for a in r2["active_alerts"] if a["entity_key"] == "SKU-INV-P")
            == k1
        )
        # 旧批次标记已处理 -> 移入已处置流
        execute_alert_action(s, boss, alert_key=k1, action="resolved", note="已核实为特批清货")
        r3 = query_alert_radar(s, boss, _FLT)
        assert all(
            a["entity_key"] != "SKU-INV-P"
            for a in r3["active_alerts"]
            if a["category"] == "price_inversion_margin_bleed"
        )
        assert any(a["alert_key"] == k1 for a in r3["handled_alerts"])

    # 后续新增证据单：新批次 -> 旧「已处理」存档不再压掉新单
    _import_pkg(
        seed,
        t,
        "inv-new",
        {
            "sales_orders": [_ord("SO-INV-P3", "2026-09-24", store)],
            "sales_order_lines": [_line("SO-INV-P3", "SKU-INV-P", "10")],
        },
    )
    with rls_session(t, "boss-1", "boss", engine=app_engine) as s:
        r4 = query_alert_radar(s, boss, _FLT)
        inv4 = _inversion_alerts(r4)
        k2 = inv4["SKU-INV-P"]["alert_key"]
        assert k2 != k1
        assert inv4["SKU-INV-P"]["impact_cents"] == 12000
        assert inv4["SKU-INV-P"]["evidence_order_count"] == 3
        # 已有存档保留：旧 key 处置记录不删除、不迁移
        kept = s.scalar(
            text(
                "SELECT COUNT(*) FROM ont_concept_params"
                " WHERE tenant_id = :t AND concept_key = 'alert_radar_disposition'"
                "   AND param_key = :k"
            ),
            {"t": t, "k": k1},
        )
        assert kept == 1

        # ---- U11：单类目预演不崩溃，方法说明仅展示参与口径 ----
        r_exp = query_alert_radar(s, boss, _FLT, categories=frozenset({"near_expiry_unsellable"}))
        td_exp = r_exp["thresholds_derived"]
        assert td_exp["core_customer_drop"]["basis"] == "本次查询未参与核算"
        assert "核心大户" not in td_exp["methodology_note"]
        assert "临期" in td_exp["methodology_note"]

        r_rep = query_alert_radar(s, boss, _FLT, categories=frozenset({"rep_performance_anomaly"}))
        td_rep = r_rep["thresholds_derived"]
        assert "人效" in td_rep["methodology_note"]
        assert "核心大户" not in td_rep["methodology_note"]

        r_drop = query_alert_radar(s, boss, _FLT, categories=frozenset({"core_customer_drop"}))
        td_drop = r_drop["thresholds_derived"]
        assert "核心大户按「" in td_drop["methodology_note"]
        assert "临期预警" not in td_drop["methodology_note"]
        assert td_drop["core_customer_drop"]["basis"] != "本次查询未参与核算"


@pytest.mark.parametrize("covered_days", [29, 30])
def test_wo49_radar_u06_summary_impact_buckets(
    app_engine: Any, seed: Any, covered_days: int
) -> None:
    """U06：分项按口径单列（人员异动环比差额 / 大户预计月毛利 / 大户预计月销）。"""
    t = str(seed.tenant_id)
    drop_names = ["wo49大户掉单甲店", "wo49大户掉单乙店", "wo49大户掉单丙店", "wo49大户掉单丁店"]
    active_name = "wo49动销对照店"
    orders: list[dict[str, Any]] = []
    lines: list[dict[str, str]] = []
    # 4 家掉单店：7 月各 2 单（成交 50 元/箱、进价 30 元/箱），此后停单
    for i, nm in enumerate(drop_names, 1):
        for j, d in enumerate(("2026-07-05", "2026-07-10"), 1):
            orders.append(_ord(f"SO-D{i}-{j}", d, nm))
            lines.append(_line(f"SO-D{i}-{j}", "SKU-NORM", "100", price="50.00", cost="30.00"))
    # 对照店：8 月大单（rep_a 上期 20000 元）+ 9 月小单（本期 5000 元，环比 -75%）
    orders.append(_ord("SO-R1-1", "2026-08-20", active_name))
    lines.append(_line("SO-R1-1", "SKU-NORM", "400", price="50.00", cost="30.00"))
    orders.append(_ord("SO-R1-2", "2026-09-20", active_name))
    lines.append(_line("SO-R1-2", "SKU-NORM", "100", price="50.00", cost="30.00"))
    _import_pkg(
        seed,
        t,
        "u06",
        {
            "customers": [
                {"external_code": f"ST-D{i}", "name": nm, "customer_role": "terminal"}
                for i, nm in enumerate(drop_names, 1)
            ]
            + [{"external_code": "ST-R1", "name": active_name, "customer_role": "terminal"}],
            "products": [{"sku": "SKU-NORM", "name": "wo49常规气泡水", "base_category": "饮料"}],
            "assignments": [
                {
                    "customer_name": nm,
                    "rep_user_id": "rep_b",
                    "valid_from": "2026-01-01",
                    "assignment_source": "erp_master",
                }
                for nm in drop_names
            ]
            + [
                {
                    "customer_name": active_name,
                    "rep_user_id": "rep_a",
                    "valid_from": "2026-01-01",
                    "assignment_source": "erp_master",
                }
            ],
            "sales_orders": orders,
            "sales_order_lines": lines,
        },
    )

    with seed.session() as s, s.begin():
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status)"
                " SELECT :t, (SELECT MIN(batch_id) FROM sync_batches WHERE tenant_id=:t),"
                " 'sales_lines', d, 'complete'"
                " FROM generate_series(date '2026-09-01', date '2026-09-01' + :days - 1, '1 day') d"
                " ON CONFLICT DO NOTHING"
            ),
            {"t": t, "days": covered_days},
        )

    boss = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
    sales_b = ViewerContext(tenant_id=t, user_id="rep_b", role="sales", is_demo=False)
    with rls_session(t, "boss-1", "boss", engine=app_engine) as s:
        radar = query_alert_radar(s, boss, _FLT)
        su = radar["summary"]

        # 有当月成交也不能把未同步的最后一天当成零销售。明示缺口，完整后恢复判断。
        if covered_days < 30:
            assert not {a["category"] for a in radar["active_alerts"]} & {
                "core_customer_drop", "rep_performance_anomaly", "near_expiry_unsellable"
            }
            note = radar["thresholds_derived"]["methodology_note"]
            assert "暂不判断大户掉单" in note
            assert "暂不判断人效" in note
            assert "暂停估算临期滞留量" in note
            return

        # 销售下滑分项只收人员异动环比差额（rep_a 上期 20000 -> 本期 5000）
        rep_alerts = [
            a for a in radar["active_alerts"] if a["category"] == "rep_performance_anomaly"
        ]
        assert len(rep_alerts) == 1
        assert rep_alerts[0]["impact_cents"] == 1500000
        assert su["sales_drop_impact_cents"] == 1500000

        # 成本可见岗位：4 家掉单店均按「预计月毛利流失」单列，不与人员异动混加
        gp_alerts = [a for a in radar["active_alerts"] if a["category"] == "core_customer_drop"]
        assert len(gp_alerts) == 4
        assert all(a["impact_label"] == "预计月毛利流失" for a in gp_alerts)
        assert su["estimated_profit_impact_cents"] == sum(a["impact_cents"] for a in gp_alerts)
        assert su["estimated_sales_impact_cents"] == 0
        assert su["profit_loss_impact_cents"] == 0
        assert su["inventory_value_impact_cents"] == 0

        # 预估毛利与人员环比差额两种口径并存 -> total 不提供混加合计
        assert su["total_impact_cents"] is None
        assert "不可混加" in su["impact_breakdown_note"]
        assert "重叠" in su["impact_breakdown_note"]

    with rls_session(t, "rep_b", "sales", engine=app_engine) as s:
        r_sales = query_alert_radar(s, sales_b, _FLT)
        ss = r_sales["summary"]
        sales_alerts = [
            a for a in r_sales["active_alerts"] if a["category"] == "core_customer_drop"
        ]
        assert len(sales_alerts) == 4, (
            r_sales["thresholds_derived"]["core_customer_drop"],
            s.scalar(text("SELECT COUNT(*) FROM std_sales_orders WHERE tenant_id=:t"), {"t": t}),
        )
        assert all(a["impact_label"] == "预计月销流失" for a in sales_alerts)
        assert ss["estimated_sales_impact_cents"] == sum(a["impact_cents"] for a in sales_alerts)
        assert "estimated_profit_impact_cents" not in ss
        assert ss["sales_drop_impact_cents"] == 0
        # 单一口径时仍给出合计，且不跨口径混加
        assert ss["total_impact_cents"] == ss["estimated_sales_impact_cents"]
        assert "毛利" not in json.dumps(r_sales, ensure_ascii=False)


def test_wo49_radar_u05_no_sales_sync_coverage_gate(app_engine: Any, seed: Any) -> None:
    """U05：无任何销售/同步覆盖时不触发掉单/人效下降等依赖交易的结论。"""
    t = str(seed.tenant_id)
    store = "wo49覆盖未到店"
    _import_pkg(
        seed,
        t,
        "cov",
        {
            "customers": [{"external_code": "ST-COV", "name": store, "customer_role": "terminal"}],
            "products": [{"sku": "SKU-TEA", "name": "wo49覆盖验证茶", "base_category": "茶饮"}],
        },
    )

    boss = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
    with rls_session(t, "boss-1", "boss", engine=app_engine) as s:
        radar = query_alert_radar(s, boss, _FLT)
        assert all(
            a["category"] not in ("core_customer_drop", "rep_performance_anomaly")
            for a in radar["active_alerts"]
        )
        td = radar["thresholds_derived"]
        assert td["core_customer_drop"]["basis"].startswith("本期销售覆盖不足")
        assert td["rep_performance_anomaly"]["basis"].startswith("本期销售覆盖不足")
        assert "暂不判断大户掉单" in td["methodology_note"]

    # 只有 7 月历史订单，9 月尚未同步，不能推断 9 月掉单。
    orders = [
        _ord("SO-COV-1", "2026-07-05", store),
        _ord("SO-COV-2", "2026-07-10", store),
    ]
    _import_pkg(
        seed,
        t,
        "cov-arrived",
        {
            "sales_orders": orders,
            "sales_order_lines": [
                _line("SO-COV-1", "SKU-TEA", "100", price="40.00", cost="20.00"),
                _line("SO-COV-2", "SKU-TEA", "100", price="40.00", cost="20.00"),
            ],
        },
    )
    with rls_session(t, "boss-1", "boss", engine=app_engine) as s:
        assert not query_alert_radar(s, boss, _FLT)["active_alerts"]
    # 补齐 9 月 30 天零销售证据，掉单可核。
    with seed.session() as s, s.begin():
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status)"
                " SELECT :t, (SELECT MIN(batch_id) FROM sync_batches WHERE tenant_id=:t),"
                " 'sales_lines', d, 'complete'"
                " FROM generate_series(date '2026-09-01', date '2026-09-30', '1 day') d"
                " ON CONFLICT DO NOTHING"
            ),
            {"t": t},
        )
    with rls_session(t, "boss-1", "boss", engine=app_engine) as s:
        radar2 = query_alert_radar(s, boss, _FLT)
        td2 = radar2["thresholds_derived"]
        assert not td2["core_customer_drop"]["basis"].startswith("本期销售覆盖不足")
        drop2 = [a for a in radar2["active_alerts"] if a["category"] == "core_customer_drop"]
        assert len(drop2) == 1
        assert drop2[0]["entity_key"].startswith("ST-COV") or drop2[0]["entity_name"] == store


def test_wo49_radar_u09_legacy_key_archive_does_not_suppress_new_batch(
    app_engine: Any, seed: Any
) -> None:
    """U09：历史旧格式（price_inversion:{sku}）已处理存档保留，且不压掉新证据批次预警。"""
    t = str(seed.tenant_id)
    store = "wo49旧档验证店"
    _import_pkg(
        seed,
        t,
        "legacy",
        {
            "customers": [{"external_code": "ST-LG", "name": store, "customer_role": "terminal"}],
            "products": [
                {"sku": "SKU-INV-LG", "name": "wo49旧档倒挂零食", "base_category": "零食"}
            ],
            "sales_orders": [_ord("SO-INV-LG1", "2026-09-10", store)],
            "sales_order_lines": [_line("SO-INV-LG1", "SKU-INV-LG", "30")],
        },
    )
    legacy_key = "price_inversion:SKU-INV-LG"
    with seed.session() as s, s.begin():
        s.execute(
            text(
                "INSERT INTO ont_concept_params"
                " (tenant_id, concept_key, param_key, param_value, scope_filter,"
                "  evidence_ref, confirmed_by)"
                " VALUES (:t, 'alert_radar_disposition', :k, CAST(:pv AS jsonb), 'ACTIVE',"
                "  'alert_radar:resolved', 'boss-1')"
            ),
            {
                "t": t,
                "k": legacy_key,
                "pv": json.dumps({"action": "resolved", "note": "历史旧格式批次已处理"}),
            },
        )

    boss = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
    with rls_session(t, "boss-1", "boss", engine=app_engine) as s:
        radar = query_alert_radar(s, boss, _FLT)
        inv = _inversion_alerts(radar)
        # 旧格式存档（无证据批次摘要）不匹配新 key -> 不压制当前活跃预警
        assert "SKU-INV-LG" in inv
        new_key = inv["SKU-INV-LG"]["alert_key"]
        assert new_key != legacy_key
        assert new_key.startswith("price_inversion:SKU-INV-LG:")
        # 已有存档保留：旧格式处置记录原样在库
        kept = s.scalar(
            text(
                "SELECT COUNT(*) FROM ont_concept_params"
                " WHERE tenant_id = :t AND concept_key = 'alert_radar_disposition'"
                "   AND param_key = :k"
            ),
            {"t": t, "k": legacy_key},
        )
        assert kept == 1
