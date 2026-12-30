"""ZK1-07 契约测试：停止无依据的团队排名、长短名错配、跨视角团队泄露与同名混淆（T09）。"""

from __future__ import annotations

import secrets
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api import ai_advisor
from shangmao.api.app import create_app
from shangmao.auth.passwords import hash_password
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package

pytestmark = pytest.mark.contract


def _seed_zk1_07_efficiency_tenant(db: Any, tid: str) -> dict[str, int]:
    import_package(
        db,
        StandardPackage(
            tenant_id=tid,
            batch_hash=f"zk1-07-{tid}",
            data_cutoff_at="2026-09-30T23:59:59+08:00",
            exporter_name="zk1-07",
            source_system="zk1-erp",
            tables={
                "customers": [
                    {"external_code": "C-WW", "name": "东街超市", "customer_role": "terminal"},
                    {"external_code": "C-WWQ", "name": "西街超市", "customer_role": "terminal"},
                    {"external_code": "C-LY", "name": "南街超市", "customer_role": "terminal"},
                    {"external_code": "C-ZWN", "name": "北街一号店", "customer_role": "terminal"},
                    {"external_code": "C-ZWS", "name": "北街二号店", "customer_role": "terminal"},
                ],
                "products": [
                    {
                        "sku": "SKU-EFF-1",
                        "name": "纯悦矿泉水",
                        "base_category": "饮料",
                        "unit_cost": "6.00",
                    }
                ],
                "sales_orders": [
                    {
                        "doc_no": "SO-WW-01",
                        "business_date": "2026-09-10",
                        "customer_name": "东街超市",
                    },
                    {
                        "doc_no": "SO-WWQ-01",
                        "business_date": "2026-09-11",
                        "customer_name": "西街超市",
                    },
                    {
                        "doc_no": "SO-LY-01",
                        "business_date": "2026-09-12",
                        "customer_name": "南街超市",
                    },
                    {
                        "doc_no": "SO-ZWN-01",
                        "business_date": "2026-09-13",
                        "customer_name": "北街一号店",
                    },
                    {
                        "doc_no": "SO-ZWS-01",
                        "business_date": "2026-09-14",
                        "customer_name": "北街二号店",
                    },
                ],
                "sales_order_lines": [
                    {
                        "doc_no": "SO-WW-01",
                        "sku": "SKU-EFF-1",
                        "trade_unit": "箱",
                        "trade_qty": "50",
                        "trade_unit_price": "100.00",
                        "base_unit": "箱",
                        "base_qty": "50",
                        "cost_amount": "3000.00",
                    },
                    {
                        "doc_no": "SO-WWQ-01",
                        "sku": "SKU-EFF-1",
                        "trade_unit": "箱",
                        "trade_qty": "30",
                        "trade_unit_price": "100.00",
                        "base_unit": "箱",
                        "base_qty": "30",
                        "cost_amount": "1800.00",
                    },
                    {
                        "doc_no": "SO-LY-01",
                        "sku": "SKU-EFF-1",
                        "trade_unit": "箱",
                        "trade_qty": "10",
                        "trade_unit_price": "100.00",
                        "base_unit": "箱",
                        "base_qty": "10",
                        "cost_amount": "600.00",
                    },
                    {
                        "doc_no": "SO-ZWN-01",
                        "sku": "SKU-EFF-1",
                        "trade_unit": "箱",
                        "trade_qty": "40",
                        "trade_unit_price": "100.00",
                        "base_unit": "箱",
                        "base_qty": "40",
                        "cost_amount": "2400.00",
                    },
                    {
                        "doc_no": "SO-ZWS-01",
                        "sku": "SKU-EFF-1",
                        "trade_unit": "箱",
                        "trade_qty": "20",
                        "trade_unit_price": "100.00",
                        "base_unit": "箱",
                        "base_qty": "20",
                        "cost_amount": "1200.00",
                    },
                ],
            },
        ),
    )
    rows = (
        db.execute(
            text("SELECT external_code, customer_id FROM std_customers WHERE tenant_id = :t"),
            {"t": tid},
        )
        .mappings()
        .all()
    )
    by_code = {str(r["external_code"]): int(r["customer_id"]) for r in rows}
    bid = int(
        db.scalar(
            text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t LIMIT 1"),
            {"t": tid},
        )
    )
    db.execute(
        text(
            "INSERT INTO std_assignments"
            " (tenant_id, customer_id, rep_user_id, valid_from,"
            "  assignment_source, import_batch_id)"
            " VALUES"
            " (:t, :c1, '王伟', '2026-01-01', 'erp_master', :b),"
            " (:t, :c2, '王伟强', '2026-01-01', 'erp_master', :b),"
            " (:t, :c3, '李乙', '2026-01-01', 'erp_master', :b),"
            " (:t, :c4, 'rep_zw_north', '2026-01-01', 'erp_master', :b),"
            " (:t, :c5, 'rep_zw_south', '2026-01-01', 'erp_master', :b)"
        ),
        {
            "t": tid,
            "c1": by_code["C-WW"],
            "c2": by_code["C-WWQ"],
            "c3": by_code["C-LY"],
            "c4": by_code["C-ZWN"],
            "c5": by_code["C-ZWS"],
            "b": bid,
        },
    )
    # 两个不同 rep_user_id 对应同名 display_name="张伟"
    ph = hash_password("Zk1TestPass#2026")
    db.execute(
        text(
            "INSERT INTO sys_users"
            " (tenant_id, username, display_name, role, sales_rep_id, password_hash, is_active)"
            " VALUES"
            " (:t, 'rep_zw_north', '张伟', 'sales', 'rep_zw_north', :ph, TRUE),"
            " (:t, 'rep_zw_south', '张伟', 'sales', 'rep_zw_south', :ph, TRUE)"
        ),
        {"t": tid, "ph": ph},
    )
    # 初始仅写入 sales_lines 覆盖（缺 returns 覆盖）
    db.execute(
        text(
            "INSERT INTO sync_batch_coverage"
            " (tenant_id, batch_id, domain, business_date, status, reason)"
            " SELECT :t, :b, 'sales_lines', d::date, 'complete', 'zk1-07-sales-only'"
            " FROM generate_series('2026-09-01'::date, '2026-09-30'::date, '1 day') AS d"
            " ON CONFLICT DO NOTHING"
        ),
        {"t": tid, "b": bid},
    )
    return {**by_code, "batch_id": bid}


def test_zk1_07_t09_missing_return_cov_prefix_collision_permutation_tie_and_self_view(
    seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-07-link-secret-00000000000000")
    pwd = secrets.token_urlsafe(16)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    tid = f"{seed.tenant_id}-zk107"
    with seed.session() as db, db.begin():
        meta = _seed_zk1_07_efficiency_tenant(db, tid)

    qparams = {
        "local": 1,
        "period_start": "2026-09-01",
        "period_end": "2026-10-01",
        "as_of_date": "2026-09-30",
    }

    def _chat(client: TestClient, user: str, msg: str) -> dict[str, Any]:
        ai_advisor.reset_advisor_rate_limits()
        r = client.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            auth=(user, pwd),
            headers={"X-SMB-CSRF": "1"},
            json={"message": msg, "advisor_channel": "local", "allow_llm_polish": False},
        )
        assert r.status_code == 200, r.text
        return r.json()

    with TestClient(create_app(local_identity=(tid, "boss-1", "boss"))) as boss_c:
        # 1) 缺销退覆盖时（ranking == []）：严禁点名李乙垫底或声称并列，严禁虚构“第 X 名”
        for q_nocov in ("业务员里本月谁的业绩最差？", "本月谁的业绩最差？"):
            r_no_cov_worst = _chat(boss_c, "boss-1", q_nocov)
            blob_no_cov = " ".join([r_no_cov_worst["reply"], *r_no_cov_worst["bullets"]])
            assert "李乙" not in r_no_cov_worst["reply"], r_no_cov_worst["reply"]
            assert "并列" not in blob_no_cov, blob_no_cov
            assert "倒数第 1" not in blob_no_cov, blob_no_cov
            assert "总第" not in blob_no_cov, blob_no_cov
            assert "待核" in r_no_cov_worst["reply"], r_no_cov_worst["reply"]

        # 缺销退时点名王伟强：不能答成王伟，也不能给“总第 X 名”，但仍返回可用订单与管辖开单数
        r_wwq_nocov = _chat(boss_c, "boss-1", "王伟强本月业绩怎么样？")
        assert "王伟强" in r_wwq_nocov["reply"]
        assert "业务员【王伟】" not in r_wwq_nocov["reply"]
        assert "总第" not in r_wwq_nocov["reply"]
        assert "1 单" in r_wwq_nocov["reply"]

        # 2) 补齐 returns 覆盖后：王伟 5k(#1)、张伟北 4k(#2)、王伟强 3k(#3)、张伟南 2k(#4)、李乙 1k
        with seed.session() as db, db.begin():
            db.execute(
                text(
                    "INSERT INTO sync_batch_coverage"
                    " (tenant_id, batch_id, domain, business_date, status, reason)"
                    " SELECT :t, :b, 'returns', d::date, 'complete', 'zk1-07-ret'"
                    " FROM generate_series('2026-09-01'::date, '2026-09-30'::date, '1 day') AS d"
                    " ON CONFLICT DO NOTHING"
                ),
                {"t": tid, "b": meta["batch_id"]},
            )

        # 点名王伟强绝不能误命中排在前面的王伟；点名王伟只命中王伟
        r_wwq = _chat(boss_c, "boss-1", "王伟强本月业绩怎么样？")
        assert "王伟强" in r_wwq["reply"]
        assert "业务员【王伟】" not in r_wwq["reply"]
        assert "3,000.00" in r_wwq["reply"]
        assert "总第 3 名" in r_wwq["reply"]

        r_ww = _chat(boss_c, "boss-1", "王伟本月业绩怎么样？")
        assert "业务员【王伟】" in r_ww["reply"]
        assert "5,000.00" in r_ww["reply"]
        assert "总第 1 名" in r_ww["reply"]

        # 明确末位：李乙 1,000.00（总第 5 名）
        r_worst = _chat(boss_c, "boss-1", "本月谁的业绩最差？")
        assert "李乙" in r_worst["reply"]
        assert "1,000.00" in r_worst["reply"]
        assert "总第 5 名" in r_worst["reply"]

        # 3) 调换 rep_rows 明细顺序，回答、金额与名次完全不变
        orig_qe = ai_advisor.query_efficiency

        def _permuted_qe(session: Any, viewer: Any, filters: Any) -> Any:
            env = orig_qe(session, viewer, filters)
            if "rep_rows" in env.data:
                env.data["rep_rows"] = list(reversed(env.data["rep_rows"]))
            return env

        monkeypatch.setattr(ai_advisor, "query_efficiency", _permuted_qe)
        try:
            r_wwq_perm = _chat(boss_c, "boss-1", "王伟强本月业绩怎么样？")
            r_worst_perm = _chat(boss_c, "boss-1", "本月谁的业绩最差？")
            assert r_wwq_perm["reply"] == r_wwq["reply"]
            assert r_worst_perm["reply"] == r_worst["reply"]
        finally:
            monkeypatch.setattr(ai_advisor, "query_efficiency", orig_qe)

        # 4) 请求指标不匹配（问毛利排名/拜访排名）：不拿净销名次冒充毛利名次
        r_mismatch = _chat(boss_c, "boss-1", "按毛利排名业务员谁排第一？")
        assert "净销售额" in r_mismatch["reply"] or "暂不按" in r_mismatch["reply"]
        assert "排在第一名的是" not in r_mismatch["reply"]

        # 5) 同名不同人（张伟 -> rep_zw_north / south）：老板视角澄清，按 rep_user_id 精确返回
        r_homonym = _chat(boss_c, "boss-1", "张伟本月业绩怎么样？")
        assert "同名" in r_homonym["reply"]
        assert "rep_zw_north" in r_homonym["reply"]
        assert "rep_zw_south" in r_homonym["reply"]
        assert "4,000.00" not in r_homonym["reply"]
        assert "2,000.00" not in r_homonym["reply"]

        r_zw_south = _chat(boss_c, "boss-1", "rep_zw_south 本月业绩怎么样？")
        assert "2,000.00" in r_zw_south["reply"]
        assert "张伟" in r_zw_south["reply"]
        assert "总第 4 名" in r_zw_south["reply"]

        # 6) 确实并列末位：给李乙补 1,000.00 元订单，使李乙与张伟南并列 2,000.00 元（同为总第 4 名）
        with seed.session() as db, db.begin():
            pid = int(
                db.scalar(
                    text("SELECT product_id FROM std_products WHERE tenant_id = :t LIMIT 1"),
                    {"t": tid},
                )
            )
            oid_tie = int(
                db.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  delivery_store_id, order_status, batch_id)"
                        " VALUES (:t, 'SO-LY-02', '2026-09-20', now(), :ly, :ly, 'confirmed', :b)"
                        " RETURNING order_id"
                    ),
                    {"t": tid, "ly": meta["C-LY"], "b": meta["batch_id"]},
                ).scalar_one()
            )
            db.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, cost_amount_cents)"
                    " VALUES (:t, :o, :p, '箱', 10, 10000, '箱', 10, 60000)"
                ),
                {"t": tid, "o": oid_tie, "p": pid},
            )

        r_tie_1 = _chat(boss_c, "boss-1", "本月谁的业绩最差？")
        assert "并列" in r_tie_1["reply"]
        assert "李乙" in r_tie_1["reply"]
        assert "rep_zw_south" in r_tie_1["reply"]
        assert "2,000.00" in r_tie_1["reply"]

        monkeypatch.setattr(ai_advisor, "query_efficiency", _permuted_qe)
        try:
            r_tie_2 = _chat(boss_c, "boss-1", "本月谁的业绩最差？")
            assert r_tie_2["reply"] == r_tie_1["reply"]
        finally:
            monkeypatch.setattr(ai_advisor, "query_efficiency", orig_qe)

    # 7) 业务员本人视图（rep_zw_north）：绝不出现全团队人数、均值、名次或另一位同名“张伟”/其他业务员
    with TestClient(create_app(local_identity=(tid, "rep_zw_north", "sales"))) as sales_c:
        for q_sales in ("我本月业绩怎么样？", "张伟本月业绩怎么样？", "团队里谁业绩最差？"):
            rs = _chat(sales_c, "rep_zw_north", q_sales)
            s_blob = " ".join(
                [
                    rs["reply"],
                    *rs["bullets"],
                    *[f"{m['label']}:{m['value']}:{m['sub']}" for m in rs["metrics"]],
                ]
            )
            assert "4,000.00" in rs["reply"], (q_sales, rs["reply"])
            assert "全团队" not in s_blob, (q_sales, s_blob)
            assert "人均" not in s_blob, (q_sales, s_blob)
            assert "总第" not in s_blob, (q_sales, s_blob)
            assert "第 1 名" not in s_blob, (q_sales, s_blob)
            assert "rep_zw_south" not in s_blob
            assert "王伟" not in s_blob
            assert "李乙" not in s_blob

    # 8) 锁定状态与开单人只读推导状态（order_taker_derived）：绝不虚构排名或报“0人成交”
    tid_locked = f"{seed.tenant_id}-zk107lock"
    with TestClient(create_app(local_identity=(tid_locked, "boss-1", "boss"))) as lock_c:
        rl = _chat(lock_c, "boss-1", "业务员团队业绩排名怎么样？")
        l_blob = " ".join([rl["reply"], *rl["bullets"]])
        assert "尚未导入" in rl["reply"] or "未导入" in rl["reply"] or "归属" in rl["reply"]
        assert "第 1 名" not in l_blob
        assert "0 位业务员产生有效业绩" not in l_blob

    tid_ot = f"{seed.tenant_id}-zk107ot"
    with seed.session() as db, db.begin():
        import_package(
            db,
            StandardPackage(
                tenant_id=tid_ot,
                batch_hash=f"zk1-07-ot-{tid_ot}",
                data_cutoff_at="2026-09-30T23:59:59+08:00",
                exporter_name="zk1-07-ot",
                source_system="zk1-erp",
                tables={
                    "customers": [
                        {"external_code": "OT-1", "name": "城北超市", "customer_role": "terminal"},
                        {"external_code": "OT-2", "name": "城南超市", "customer_role": "terminal"},
                    ],
                    "products": [
                        {"sku": "OT-SKU", "name": "矿泉水", "base_category": "饮料"}
                    ],
                    "sales_orders": [
                        {
                            "doc_no": "SO-OT-1",
                            "business_date": "2026-09-10",
                            "customer_name": "城北超市",
                            "业务员": "张开单",
                        },
                        {
                            "doc_no": "SO-OT-2",
                            "business_date": "2026-09-12",
                            "customer_name": "城南超市",
                            "业务员": "李开单",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-OT-1",
                            "sku": "OT-SKU",
                            "trade_unit": "箱",
                            "trade_qty": "20",
                            "trade_unit_price": "50.00",
                            "base_unit": "箱",
                            "base_qty": "20",
                        },
                        {
                            "doc_no": "SO-OT-2",
                            "sku": "OT-SKU",
                            "trade_unit": "箱",
                            "trade_qty": "10",
                            "trade_unit_price": "50.00",
                            "base_unit": "箱",
                            "base_qty": "10",
                        },
                    ],
                    "returns": [],
                },
            ),
        )
    with TestClient(create_app(local_identity=(tid_ot, "boss-1", "boss"))) as ot_c:
        rot = _chat(ot_c, "boss-1", "本月谁的业绩最差？")
        ot_blob = " ".join([rot["reply"], *rot["bullets"]])
        assert "暂不按开单人" in rot["reply"] or "尚未导入正式" in rot["reply"]
        assert "排在末位" not in ot_blob
        assert "第 1 名" not in ot_blob
        assert "总第" not in ot_blob
