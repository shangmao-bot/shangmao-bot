"""WO-49 K03/K06 回归契约测试。

- K03：排噪层参照基线必须按观察日有效片区（sales_region）取同一批可比门店；
  缺片区时只能全公司参考并取消单店因果断言；无关片区增单不得改变参照结果。
- K06：诊断反馈回填区分「历史判断是否准确」与「采纳后是否改善」，采纳窗口以采纳时间为
  下限；观察窗未覆盖保留待核；证据单号与证据日期必须取自同一行单据。

全部使用合成演示数据，不读任何客户导出表或生产数据。
"""

from __future__ import annotations

import hashlib
from datetime import date
from typing import Any

import pytest
from sqlalchemy import text

from shangmao.db.session import rls_session
from shangmao.diagnosis import evaluate_erp_noise_filter
from shangmao.diagnosis.flywheel_store import (
    backfill_diagnosis_outcomes_db,
    submit_diagnosis_feedback_db,
)
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package

pytestmark = pytest.mark.contract


def _ord(doc_no: str, business_date: str, customer_name: str) -> dict[str, str]:
    return {"doc_no": doc_no, "business_date": business_date, "customer_name": customer_name}


def _line(doc_no: str, qty: str = "10") -> dict[str, str]:
    return {
        "doc_no": doc_no,
        "line_no": "1",
        "sku": "SKU-TEA",
        "trade_unit": "箱",
        "trade_qty": qty,
        "trade_unit_price": "40.00",
        "base_unit": "瓶",
        "base_qty": str(int(qty) * 12),
        "unit_cost": "2.00",
    }


def _seed_wo49_region_tenant(seed: Any) -> str:
    """构造含城西/城南两片区与一家无片区档案店的合成租户（as_of=2026-09-30）。

    城西基期 28 单 / 近 30 天 7 单（0.50 ≤ 0.70 -> 正确片区应触发整体下滑提示）；
    城南 4 家对照店基期 32 单 / 近 30 天 20 单（旧全公司口径会把结论判反）。
    """
    t = str(seed.tenant_id)
    plan: dict[str, tuple[list[str], list[str]]] = {
        "ST-WT": (
            ["2026-07-10", "2026-07-20", "2026-08-05", "2026-08-20"],
            ["2026-09-15"],
        ),
        "ST-W1": (
            [
                "2026-07-03",
                "2026-07-08",
                "2026-07-13",
                "2026-07-18",
                "2026-07-23",
                "2026-07-28",
            ],
            ["2026-09-03", "2026-09-13"],
        ),
        "ST-W2": (
            [
                "2026-07-04",
                "2026-07-09",
                "2026-07-14",
                "2026-07-19",
                "2026-07-24",
                "2026-07-29",
            ],
            ["2026-09-04", "2026-09-14"],
        ),
        "ST-W3": (
            [
                "2026-07-05",
                "2026-07-10",
                "2026-07-15",
                "2026-07-20",
                "2026-07-25",
                "2026-07-30",
            ],
            ["2026-09-05"],
        ),
        "ST-W4": (
            ["2026-07-06", "2026-07-11", "2026-07-16", "2026-07-21", "2026-07-26"],
            ["2026-09-06"],
        ),
        "ST-W5": (
            ["2026-07-07", "2026-07-12", "2026-07-17", "2026-07-22", "2026-07-27"],
            ["2026-09-07"],
        ),
        "ST-S1": (
            [
                "2026-07-01",
                "2026-07-08",
                "2026-07-15",
                "2026-07-22",
                "2026-07-29",
                "2026-08-05",
                "2026-08-12",
                "2026-08-19",
            ],
            ["2026-09-01", "2026-09-08", "2026-09-15", "2026-09-22", "2026-09-29"],
        ),
        "ST-S2": (
            [
                "2026-07-02",
                "2026-07-09",
                "2026-07-16",
                "2026-07-23",
                "2026-07-30",
                "2026-08-06",
                "2026-08-13",
                "2026-08-20",
            ],
            ["2026-09-02", "2026-09-09", "2026-09-16", "2026-09-23"],
        ),
        "ST-S3": (
            [
                "2026-07-03",
                "2026-07-10",
                "2026-07-17",
                "2026-07-24",
                "2026-07-31",
                "2026-08-07",
                "2026-08-14",
                "2026-08-21",
            ],
            ["2026-09-03", "2026-09-10", "2026-09-17", "2026-09-24"],
        ),
        "ST-S4": (
            [
                "2026-07-04",
                "2026-07-11",
                "2026-07-18",
                "2026-07-25",
                "2026-08-01",
                "2026-08-08",
                "2026-08-15",
                "2026-08-22",
            ],
            ["2026-09-04", "2026-09-11", "2026-09-18", "2026-09-25"],
        ),
        "ST-NEW": ([], ["2026-09-15", "2026-09-19"]),
        "ST-NR": (
            ["2026-07-12", "2026-07-22", "2026-08-08", "2026-08-18"],
            [],
        ),
    }
    name_by_code = {
        "ST-WT": "wo49城西目标量贩店",
        "ST-W1": "wo49城西参照一店",
        "ST-W2": "wo49城西参照二店",
        "ST-W3": "wo49城西参照三店",
        "ST-W4": "wo49城西参照四店",
        "ST-W5": "wo49城西参照五店",
        "ST-S1": "wo49城南对照一店",
        "ST-S2": "wo49城南对照二店",
        "ST-S3": "wo49城南对照三店",
        "ST-S4": "wo49城南对照四店",
        "ST-NR": "wo49无片区档案店",
        "ST-NEW": "wo49城西本月新开店",
    }
    orders: list[dict[str, str]] = []
    for code, (base_days, cur_days) in plan.items():
        nm = name_by_code[code]
        for i, d in enumerate(base_days, start=1):
            orders.append(_ord(f"WO49-{code}-B{i:02d}", d, nm))
        for i, d in enumerate(cur_days, start=1):
            orders.append(_ord(f"WO49-{code}-C{i:02d}", d, nm))

    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"wo49-region-{t}",
                data_cutoff_at="2026-09-30T23:59:59+08:00",
                exporter_name="wo49-region-test",
                source_system="erp_demo",
                tables={
                    "customers": [
                        {"external_code": c, "name": nm, "customer_role": "terminal"}
                        for c, nm in name_by_code.items()
                    ],
                    "products": [
                        {
                            "sku": "SKU-TEA",
                            "name": "无糖绿茶 500ml",
                            "base_category": "茶饮",
                            "unit_cost": "2.00",
                        }
                    ],
                    "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                    "sales_orders": orders,
                    "sales_order_lines": [_line(o["doc_no"]) for o in orders],
                },
            ),
        )
        # 本体片区维度：直接挂片区的店 + 经线路节点挂片区的店（覆盖 parent 解析路径）
        s.execute(
            text(
                "INSERT INTO ont_dimensions (tenant_id, dim_key, name, target_entity_type)"
                " VALUES (:t, 'sales_region', '片区与配送线路', 'customer')"
                " ON CONFLICT (tenant_id, dim_key) DO NOTHING"
            ),
            {"t": t},
        )
        for code, nm in (("area_west", "城西片区"), ("area_south", "城南片区")):
            s.execute(
                text(
                    "INSERT INTO ont_dimension_nodes"
                    " (tenant_id, node_key, dim_key, code, name, parent_node_key, depth)"
                    " VALUES (:t, :nk, 'sales_region', :c, :n, NULL, 0)"
                    " ON CONFLICT (tenant_id, node_key) DO NOTHING"
                ),
                {"t": t, "nk": f"sales_region:{code}", "c": code, "n": nm},
            )
        s.execute(
            text(
                "INSERT INTO ont_dimension_nodes"
                " (tenant_id, node_key, dim_key, code, name, parent_node_key, depth)"
                " VALUES (:t, 'sales_region:route_w1', 'sales_region', 'route_w1',"
                " 'wo49城西一区线路', 'sales_region:area_west', 1)"
                " ON CONFLICT (tenant_id, node_key) DO NOTHING"
            ),
            {"t": t},
        )
        canon_rows = s.execute(
            text("SELECT name, canonical_key FROM v_canonical_customers WHERE tenant_id = :t"),
            {"t": t},
        ).all()
        canon_key_by_name = {str(r[0]): str(r[1]) for r in canon_rows}
        bindings = [
            ("wo49城西目标量贩店", "sales_region:area_west"),
            ("wo49城西本月新开店", "sales_region:area_west"),
            ("wo49城西参照一店", "sales_region:area_west"),
            ("wo49城西参照二店", "sales_region:area_west"),
            ("wo49城西参照三店", "sales_region:route_w1"),
            ("wo49城西参照四店", "sales_region:route_w1"),
            ("wo49城西参照五店", "sales_region:area_west"),
            ("wo49城南对照一店", "sales_region:area_south"),
            ("wo49城南对照二店", "sales_region:area_south"),
            ("wo49城南对照三店", "sales_region:area_south"),
            ("wo49城南对照四店", "sales_region:area_south"),
        ]
        for idx, (nm, nk) in enumerate(bindings):
            s.execute(
                text(
                    "INSERT INTO ont_entity_dimension_bindings"
                    " (tenant_id, binding_key, entity_type, entity_key, dim_key, node_key,"
                    "  valid_from, source, evidence_ref, confirmed_by)"
                    " VALUES (:t, :bk, 'customer', :ek, 'sales_region', :nk,"
                    "  '2026-08-01', 'manual', '合成测试片区台账', 'wo49-test')"
                    " ON CONFLICT (tenant_id, binding_key) DO NOTHING"
                ),
                {
                    "t": t,
                    "bk": f"wo49_region:{idx:02d}",
                    "ek": canon_key_by_name[nm],
                    "nk": nk,
                },
            )
    return t


def test_wo49_k03_peer_baseline_region_scoped_and_invariant(
    app_engine: Any, seed: Any
) -> None:
    t = _seed_wo49_region_tenant(seed)
    as_of = date(2026, 9, 30)

    # 1) 城西目标店：参照集只含城西 5 家可比店（基期 28 单 -> 月均 14.0，近 30 天 7 单 -> 下滑）
    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as s:
        nf_west = evaluate_erp_noise_filter(s, t, store_canonical_key="ST-WT", as_of_date=as_of)
    assert nf_west.peer_baseline_checked is True
    assert nf_west.peer_store_count == 5
    assert "regional_market_wide_dip" in nf_west.noise_tags
    assert nf_west.peer_trend_summary is not None
    assert "同片区其他 5 家店" in nf_west.peer_trend_summary
    assert "近 30 天 7 单" in nf_west.peer_trend_summary
    assert "之前月均 14.0 单" in nf_west.peer_trend_summary

    # 2) 无片区档案店：只能全公司参考，取消「主要是这家店自己的问题」单店因果断言
    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as s:
        nf_nr = evaluate_erp_noise_filter(s, t, store_canonical_key="ST-NR", as_of_date=as_of)
    assert nf_nr.peer_baseline_checked is True
    assert nf_nr.peer_trend_summary is not None
    assert "全公司其他 10 家店" in nf_nr.peer_trend_summary
    assert "主要是这家店自己的问题" not in nf_nr.peer_trend_summary
    assert any("不能据此做单店归因" in m for m in nf_nr.external_context_missing)

    # 3) 给无关片区（城南）增加订单，不得改变城西参照结果
    with seed.session() as s, s.begin():
        extra_orders = [
            _ord("WO49-EXTRA-S1-01", "2026-09-10", "wo49城南对照一店"),
            _ord("WO49-EXTRA-S1-02", "2026-09-18", "wo49城南对照一店"),
            _ord("WO49-EXTRA-S1-03", "2026-09-24", "wo49城南对照一店"),
        ]
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"wo49-extra-{t}",
                data_cutoff_at="2026-09-30T23:59:59+08:00",
                exporter_name="wo49-region-test",
                source_system="erp_demo",
                tables={
                    "sales_orders": extra_orders,
                    "sales_order_lines": [_line(o["doc_no"]) for o in extra_orders],
                },
            ),
        )
    with rls_session(t, "boss-1", "boss", engine=app_engine, read_only=True) as s:
        nf_west2 = evaluate_erp_noise_filter(s, t, store_canonical_key="ST-WT", as_of_date=as_of)
    assert nf_west2.peer_store_count == nf_west.peer_store_count
    assert nf_west2.peer_trend_summary == nf_west.peer_trend_summary
    assert nf_west2.peer_trend_summary is not None
    assert "之前月均 14.0 单" in nf_west2.peer_trend_summary


def _seed_wo49_feedback_tenant(seed: Any) -> str:
    """构造 3 家采纳反馈验证店：观测日 2026-08-31，采纳日 2026-10-01。

    - ST-WA：采纳前 9 月两单 + 采纳后两单（10-03 单号字典序最大、10-08 日期最新，
      用于验证证据单号与日期必须取自同一行）；
    - ST-WB / ST-WC：仅采纳前 9 月订单，采纳后无新单。
    """
    t = str(seed.tenant_id)
    orders = [
        _ord("WO49-WA-PRE-01", "2026-09-10", "wo49采纳改善验证店"),
        _ord("WO49-WA-PRE-02", "2026-09-24", "wo49采纳改善验证店"),
        _ord("WO49-WA-POST-Z", "2026-10-03", "wo49采纳改善验证店"),
        _ord("WO49-WA-POST-A", "2026-10-08", "wo49采纳改善验证店"),
        _ord("WO49-WB-PRE-01", "2026-09-12", "wo49采纳待核验证店"),
        _ord("WO49-WB-PRE-02", "2026-09-26", "wo49采纳待核验证店"),
        _ord("WO49-WC-PRE-01", "2026-09-14", "wo49采纳窗口验证店"),
    ]
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"wo49-fb-{t}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="wo49-feedback-test",
                source_system="erp_demo",
                tables={
                    "customers": [
                        {"external_code": "ST-WA", "name": "wo49采纳改善验证店",
                         "customer_role": "terminal"},
                        {"external_code": "ST-WB", "name": "wo49采纳待核验证店",
                         "customer_role": "terminal"},
                        {"external_code": "ST-WC", "name": "wo49采纳窗口验证店",
                         "customer_role": "terminal"},
                    ],
                    "products": [
                        {
                            "sku": "SKU-TEA",
                            "name": "无糖绿茶 500ml",
                            "base_category": "茶饮",
                            "unit_cost": "2.00",
                        }
                    ],
                    "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                    "sales_orders": orders,
                    "sales_order_lines": [_line(o["doc_no"]) for o in orders],
                },
            ),
        )
        for sid, ck in (
            ("wo49-snap-wa", "ST-WA"),
            ("wo49-snap-wb", "ST-WB"),
            ("wo49-snap-wc", "ST-WC"),
        ):
            s.execute(
                text(
                    """
                    INSERT INTO diag_snapshots (
                        tenant_id, snapshot_id, skill_id, skill_version, case_id,
                        store_canonical_key, observation_date, fault_stage,
                        recommended_action, judgment_status, evidence_fingerprint
                    )
                    VALUES (
                        :t, :sid, 'apparent_churn_hidden_blocker', '1.0.0', 'WO49-K06',
                        :ck, '2026-08-31', 'repurchase_stall',
                        'visit_and_recover', 'needs_action', :fp
                    )
                    ON CONFLICT (tenant_id, snapshot_id) DO NOTHING
                    """
                ),
                {
                    "t": t,
                    "sid": sid,
                    "ck": ck,
                    "fp": hashlib.sha256(sid.encode()).hexdigest(),
                },
            )
    return t


def test_wo49_k06_adopted_window_lower_bound_and_same_row_evidence(
    app_engine: Any, seed: Any
) -> None:
    t = _seed_wo49_feedback_tenant(seed)

    # 1) 三笔采纳反馈（2026-10-01），均从 pending 开始
    with rls_session(t, "boss-1", "boss", engine=app_engine) as wr:
        for sid in ("wo49-snap-wa", "wo49-snap-wb", "wo49-snap-wc"):
            fb = submit_diagnosis_feedback_db(
                wr,
                t,
                snapshot_id=sid,
                actor_id="boss-1",
                actor_role="boss",
                decision="adopted",
                feedback_date=date(2026, 10, 1),
                actual_reason="已安排业务员按建议恢复定期拜访补货",
            )
            assert fb["outcome_status"] == "pending"

    # 2) 采纳后仅过 4 天：观察窗未被完整数据覆盖 -> 全部保留待核，绝不拿 9 月旧单凑数
    with rls_session(t, "boss-1", "boss", engine=app_engine) as wr:
        r1 = backfill_diagnosis_outcomes_db(wr, t, as_of_date=date(2026, 10, 5), role="boss")
    assert r1["updated_count"] == 0
    assert r1["improved_count"] == 0
    assert r1["still_pending_count"] == 3

    # 3) 采纳后 T+7 窗口覆盖：只有采纳后的单据能记成改善，且证据单号与日期取同一行
    with rls_session(t, "boss-1", "boss", engine=app_engine) as wr:
        r2 = backfill_diagnosis_outcomes_db(wr, t, as_of_date=date(2026, 10, 8), role="boss")
    assert r2["improved_count"] == 1
    d2 = {d["snapshot_id"]: d for d in r2["details"]}
    assert d2["wo49-snap-wa"]["outcome_status"] == "improved"
    assert d2["wo49-snap-wa"]["outcome_start_date"] == "2026-10-01"
    assert d2["wo49-snap-wa"]["evidence_ref"] == "std_sales_orders#WO49-WA-POST-A"
    assert d2["wo49-snap-wa"]["outcome_date"] == "2026-10-08"
    assert "WO49-WA-PRE" not in d2["wo49-snap-wa"]["evidence_ref"]
    # ST-WB / ST-WC：T+7 窗口内无新单且 horizon<14 -> 保留待核，不被采纳前 9 月单据判成改善
    assert r2["still_pending_count"] == 2
    assert "wo49-snap-wb" not in d2
    assert "wo49-snap-wc" not in d2

    # 日历已过两周但没有同步覆盖时，缺单不等于没有改善。
    with rls_session(t, "boss-1", "boss", engine=app_engine) as wr:
        gap = backfill_diagnosis_outcomes_db(wr, t, as_of_date=date(2026, 10, 15), role="boss")
    assert gap["updated_count"] == 0
    assert gap["still_pending_count"] == 2
    with seed.session() as s, s.begin():
        s.execute(
            text(
                """
                INSERT INTO sync_batch_coverage (tenant_id, batch_id, domain, business_date, status)
                SELECT tenant_id, batch_id, 'sales_lines', DATE '2026-10-01' + n, 'complete'
                FROM sync_batches CROSS JOIN generate_series(1,14) AS n
                WHERE tenant_id=:t
                """
            ),
            {"t": t},
        )

    # 4) T+14 覆盖后才判 no_change；已终态的 ST-WA 不再被复查改写
    with rls_session(t, "boss-1", "boss", engine=app_engine) as wr:
        r3 = backfill_diagnosis_outcomes_db(wr, t, as_of_date=date(2026, 10, 15), role="boss")
    assert r3["updated_count"] == 2
    d3 = {d["snapshot_id"]: d for d in r3["details"]}
    assert d3["wo49-snap-wb"]["outcome_status"] == "no_change"
    assert d3["wo49-snap-wb"]["evidence_ref"] == "no_order_or_pay_T+14"
    assert d3["wo49-snap-wc"]["outcome_status"] == "no_change"
    assert d3["wo49-snap-wc"]["outcome_start_date"] == "2026-10-01"
    assert "wo49-snap-wa" not in d3
