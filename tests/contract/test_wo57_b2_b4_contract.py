"""WO-57 批次 B2 + B4 端到端契约回归测试（真实 PostgreSQL 16 + FORCE RLS + FastAPI）。

覆盖：
- Q02（12-15 #4）：最近30天查询 -> 追问公式口径与来源，继承30天窗并附可点销售/退货原单；
- Q06：毛利偏低联合问费用与退货，路由至 margin_waterfall 且同时给出退货与费用核查；
- Q07：双商品与双门店同口径确定性对比（含 sales RLS 隔离）；
- Q08（12-15 #2）：社区便利店试吃 vs 海报对比，返回铺货基线 + 实证 ROI 待核 + A/B 方案；
- Q09（12-15 #2）：纯假设算术（即使选 cloud_expert）零查库、零真实数据污染、零扣分；
- Q10（12-15 #5）：「帮我看看小熊猫这家客户最近买了啥」拦截未知客户，不返全公司汇总；
- Q11：销售目标达成进度（冷启动明示尚未录入；录入计划后精确算目标/实绩/达成率/差额）；
- Q12：厂家返利区分应收/已核/台账实际到账，且明示银行回单非专项返利；
- B4.2：/cloud/status 与 /cloud/activate 暴露清晰诊断原因；
- Z-P2-05：企微回调 corp_id 透传 + 环境变量 AES-256-CBC 自动解密；
- Z-P2-06：What-If 沙盘遇到 confirmed 零明细销售单锁定为 locked_missing_cost。
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import struct
import time
import uuid
from datetime import date, timedelta
from typing import Any

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from shangmao.api.app import CallbackMessage, create_app
from shangmao.api.cockpit_assets import COCKPIT_BUILD_HEADER, get_cockpit_build_hash
from shangmao.auth.passwords import hash_password
from shangmao.db.session import rls_session
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.sandbox_whatif.engine import WhatIfLevers, run_historical_whatif_sandbox

pytestmark = pytest.mark.contract


def _seed_b2_b4_tenant(db: Session, tenant_id: str, *, eff_day: date) -> dict[str, Any]:
    """构建覆盖 B2/B4 全场景的真实账套（单月 + 近30天 + 返利台账 + 银行回单）。"""
    month_start = eff_day.replace(day=1)
    prior_day = month_start - timedelta(days=5)
    ym_cur = f"{eff_day.year:04d}-{eff_day.month:02d}"

    import_package(
        db,
        StandardPackage(
            tenant_id=tenant_id,
            batch_hash=f"wo57-b2-{tenant_id}",
            data_cutoff_at=f"{eff_day.isoformat()}T23:59:59+08:00",
            exporter_name="wo57-b2",
            source_system="wo57-erp",
            tables={
                "customers": [
                    {
                        "external_code": "C-HF",
                        "name": "宏发便利店",
                        "customer_role": "terminal",
                    },
                    {
                        "external_code": "C-WJ",
                        "name": "万家超市",
                        "customer_role": "terminal",
                    },
                ],
                "products": [
                    {
                        "sku": "SKU-GREEN-TEA",
                        "name": "清润绿茶",
                        "base_category": "茶饮",
                        "unit_cost": "30.00",
                    },
                    {
                        "sku": "SKU-OOLONG",
                        "name": "无糖乌龙茶",
                        "base_category": "茶饮",
                        "unit_cost": "36.00",
                    },
                ],
                "warehouses": [
                    {
                        "code": "WH-01",
                        "name": "主仓",
                        "warehouse_type": "main",
                        "is_sellable": True,
                    }
                ],
                "sales_orders": [
                    {
                        "doc_no": "SO-B2-01",
                        "business_date": eff_day.isoformat(),
                        "customer_name": "宏发便利店",
                    },
                    {
                        "doc_no": "SO-B2-02",
                        "business_date": eff_day.isoformat(),
                        "customer_name": "万家超市",
                    },
                    {
                        "doc_no": "SO-B2-PREV",
                        "business_date": prior_day.isoformat(),
                        "customer_name": "宏发便利店",
                    },
                ],
                "sales_order_lines": [
                    {
                        "doc_no": "SO-B2-01",
                        "sku": "SKU-GREEN-TEA",
                        "trade_unit": "箱",
                        "trade_qty": "20",
                        "trade_unit_price": "50.00",
                        "base_unit": "箱",
                        "base_qty": "20",
                        "cost_amount": "600.00",
                    },
                    {
                        "doc_no": "SO-B2-02",
                        "sku": "SKU-OOLONG",
                        "trade_unit": "箱",
                        "trade_qty": "10",
                        "trade_unit_price": "60.00",
                        "base_unit": "箱",
                        "base_qty": "10",
                        "cost_amount": "360.00",
                    },
                    {
                        "doc_no": "SO-B2-PREV",
                        "sku": "SKU-GREEN-TEA",
                        "trade_unit": "箱",
                        "trade_qty": "10",
                        "trade_unit_price": "50.00",
                        "base_unit": "箱",
                        "base_qty": "10",
                        "cost_amount": "300.00",
                    },
                ],
                "returns": [
                    {
                        "doc_no": "RT-B2-01",
                        "business_date": eff_day.isoformat(),
                        "customer_name": "宏发便利店",
                    }
                ],
                "return_lines": [
                    {
                        "doc_no": "RT-B2-01",
                        "source_order_doc_no": "SO-B2-01",
                        "sku": "SKU-GREEN-TEA",
                        "trade_unit": "箱",
                        "trade_qty": "2",
                        "trade_unit_price": "50.00",
                        "base_unit": "箱",
                        "base_qty": "2",
                    }
                ],
                "bank_receipts": [
                    {
                        "doc_no": "BR-WO57-1",
                        "business_date": eff_day.isoformat(),
                        "amount": "80000.00",
                        "counterparty": "宏发便利店",
                    }
                ],
                "assignments": [
                    {
                        "customer_name": "宏发便利店",
                        "rep_user_id": "rep-a",
                        "valid_from": "2020-01-01",
                    }
                ],
            },
        ),
    )

    bid = int(
        db.scalar(
            text(
                "SELECT batch_id FROM sync_batches WHERE tenant_id = :t"
                " ORDER BY batch_id DESC LIMIT 1"
            ),
            {"t": tenant_id},
        )
    )
    db.execute(
        text(
            "INSERT INTO sync_batch_coverage"
            " (tenant_id, batch_id, domain, business_date, status, reason)"
            " SELECT :t, :b, dom, d::date, 'complete', 'wo57-b2'"
            " FROM unnest(ARRAY['sales_lines', 'returns']) AS dom"
            " CROSS JOIN generate_series(:cf, :ct, '1 day') AS d"
            " ON CONFLICT DO NOTHING"
        ),
        {
            "t": tenant_id,
            "b": bid,
            "cf": prior_day - timedelta(days=5),
            "ct": eff_day,
        },
    )
    # 写入当月返利台账（应收 5000 / 已核 3000 / 实收 1200 / 垫付 800）
    db.execute(
        text(
            "INSERT INTO fin_fee_ledger "
            "(tenant_id, period, counterparty, item_name, receivable_cents, "
            " confirmed_comp_cents, received_cents, advanced_cents, evidence_status) "
            "VALUES (:t, :p, '星光饮品厂', '季度陈列返利', 500000, 300000, 120000, 80000, "
            "'complete')"
        ),
        {"t": tenant_id, "p": ym_cur},
    )
    db.commit()
    return {"eff_day": eff_day, "prior_day": prior_day, "ym_cur": ym_cur}


def _login_user(
    client: TestClient, db: Session, tenant_id: str, user_id: str, role: str
) -> dict[str, str]:
    pwd = f"Wo57!{secrets.token_urlsafe(12)}"
    uname = f"{user_id}-{tenant_id[-6:]}".lower()
    db.execute(
        text(
            "INSERT INTO sys_users "
            "(tenant_id, username, display_name, role, sales_rep_id, password_hash, is_active) "
            "VALUES (:t, :un, :dn, :r, :srep, :ph, TRUE) "
            "ON CONFLICT (tenant_id, username) DO UPDATE SET password_hash = EXCLUDED.password_hash"
        ),
        {
            "t": tenant_id,
            "un": uname,
            "dn": user_id,
            "r": role,
            "srep": user_id if role == "sales" else None,
            "ph": hash_password(pwd),
        },
    )
    db.commit()
    r = client.post(
        "/api/auth/login",
        json={"username": uname, "password": pwd},
        headers={"Origin": "http://testserver", "X-SMB-CSRF": "1"},
    )
    assert r.status_code == 200, r.text
    return {"Origin": "http://testserver", "X-SMB-CSRF": "1"}


def test_b2_all_questions_q02_q06_q07_q08_q09_q10_q11_q12_and_b4_activation(
    admin_engine: Engine,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """在真实 PG16 + RLS + FastAPI 下端到端验证 B2 全 8 题 + B4.2 激活诊断。"""
    monkeypatch.delenv("SMB_ADVISOR_MANIFEST_URL", raising=False)
    monkeypatch.delenv("SMB_ADVISOR_CLOUD_BASE_URL", raising=False)
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    tid = f"t-wo57-b2-{uuid.uuid4().hex[:8]}"

    with Session(admin_engine) as db:
        # 按账本截数日而非运行日构造跨月窗口。11 月 26 日的 500 元正好在首日。
        seeded = _seed_b2_b4_tenant(db, tid, eff_day=date(2026, 12, 25))
        ym_cur = seeded["ym_cur"]

        app = create_app(config_dir=tmp_path)
        boss_client = TestClient(app)
        hdrs = _login_user(boss_client, db, tid, "boss-b2", "boss")

        # ── Q02：最近30天 -> 追问公式口径与来源，必须继承 30 天窗并附可点销售/退货原单 ──
        r1 = boss_client.post(
            "/api/workbench/advisor/chat",
            json={"message": "最近30天卖了多少钱？", "advisor_channel": "local"},
            headers=hdrs,
        )
        assert r1.status_code == 200, r1.text
        d1 = r1.json()
        q_scope_30 = d1["query_scope"]
        assert q_scope_30 is not None
        assert q_scope_30["period_start"] == "2026-11-26"
        assert q_scope_30["period_end"] == "2026-12-26"
        assert "¥2,000.00" in d1["reply"]

        r2 = boss_client.post(
            "/api/workbench/advisor/chat",
            json={
                "message": "销售总额、销退、净额是怎么算的，数据从哪来？",
                "advisor_channel": "local",
                "prev_intent": d1["intent"],
                "prev_turn_ts": int(time.time()),
                "prev_scope": q_scope_30,
            },
            headers=hdrs,
        )
        assert r2.status_code == 200, r2.text
        d2 = r2.json()
        assert d2["query_scope"]["period_start"] == q_scope_30["period_start"]
        assert d2["query_scope"]["period_end"] == q_scope_30["period_end"]
        assert "退前毛销售额 − 销退额" in d2["reply"]
        assert "¥2,100.00" in d2["reply"]
        assert "¥100.00" in d2["reply"]
        assert "¥2,000.00" in d2["reply"]
        doc_types = {dr["doc_type"] for dr in d2["doc_refs"]}
        assert {"sales_order", "return"} <= doc_types

        # ── Q06：毛利偏低联合问费用与退货 -> margin_waterfall + 同时核查退货与费用 ──
        r6 = boss_client.post(
            "/api/workbench/advisor/chat",
            json={
                "message": "这个月毛利为什么偏低，费用和退货影响大不大？",
                "advisor_channel": "local",
            },
            headers=hdrs,
        )
        assert r6.status_code == 200, r6.text
        d6 = r6.json()
        assert d6["intent"] == "margin_waterfall"
        assert "退货方面" in d6["reply"]
        assert "费用方面" in d6["reply"]
        assert "¥100.00" in d6["reply"]

        # ── Q07：双商品 & 双门店同口径直算对比 ──
        r7_sku = boss_client.post(
            "/api/workbench/advisor/chat",
            json={
                "message": "对比一下清润绿茶和无糖乌龙茶这个月的表现",
                "advisor_channel": "local",
            },
            headers=hdrs,
        )
        assert r7_sku.status_code == 200, r7_sku.text
        d7_sku = r7_sku.json()
        assert "请指定一个商品" not in d7_sku["reply"]
        assert "清润绿茶" in d7_sku["reply"]
        assert "无糖乌龙茶" in d7_sku["reply"]
        assert "¥900.00" in d7_sku["reply"]
        assert "¥600.00" in d7_sku["reply"]
        assert "¥300.00" in d7_sku["reply"]

        r7_st = boss_client.post(
            "/api/workbench/advisor/chat",
            json={
                "message": "对比一下宏发便利店和万家超市这个月的表现",
                "advisor_channel": "local",
            },
            headers=hdrs,
        )
        assert r7_st.status_code == 200, r7_st.text
        d7_st = r7_st.json()
        assert "请指定一个客户" not in d7_st["reply"]
        assert "宏发便利店" in d7_st["reply"]
        assert "万家超市" in d7_st["reply"]
        assert "¥900.00" in d7_st["reply"]
        assert "¥600.00" in d7_st["reply"]

        # sales 角色对比未授权门店万家超市 -> 按 RLS 拒绝且零财务泄露
        sales_client = TestClient(app)
        s_hdrs = _login_user(sales_client, db, tid, "rep-a", "sales")
        r7_sales_st = sales_client.post(
            "/api/workbench/advisor/chat",
            json={
                "message": "对比一下宏发便利店和万家超市这个月的表现",
                "advisor_channel": "local",
            },
            headers=s_hdrs,
        )
        assert r7_sales_st.status_code == 200
        s7_rep = r7_sales_st.json()["reply"]
        assert "未在当前账本中找到" in s7_rep or "授权负责范围" in s7_rep

        # ── Q08：社区便利店试吃 vs 海报对比（铺货基线 + 缺 ROI 声明，不返畅销/停购）──
        r8 = boss_client.post(
            "/api/workbench/advisor/chat",
            json={
                "message": (
                    "新品在社区便利店推试吃和海报宣传哪种更划算，结合我们当前铺货情况给建议"
                ),
                "advisor_channel": "local",
            },
            headers=hdrs,
        )
        assert r8.status_code == 200, r8.text
        d8 = r8.json()
        assert d8["intent_label"] == "渠道推广方案对比"
        assert "铺货" in d8["reply"]
        assert "待核" in d8["reply"]
        assert "试吃" in d8["reply"]
        assert "海报" in d8["reply"]
        assert "停购老店" not in d8["intent_label"]

        # ── Q09：纯假设算术题（即使选 cloud_expert）绝不查库、零真实金额、精确算账 ──
        r9 = boss_client.post(
            "/api/workbench/advisor/chat",
            json={
                "message": (
                    "纯假设题，不要查真实账本：假设进价 35 元、卖价 48 元、卖 100 箱，毛利多少？"
                ),
                "advisor_channel": "cloud_expert",
            },
            headers=hdrs,
        )
        assert r9.status_code == 200, r9.text
        d9 = r9.json()
        assert d9["route_decision"] == "local_free"
        assert "¥13.00" in d9["reply"]
        assert "27.08%" in d9["reply"]
        assert "¥1,300.00" in d9["reply"]
        assert "宏发便利店" not in d9["reply"]
        assert "清润绿茶" not in d9["reply"]

        # ── Q10：无后缀未知客户「小熊猫这家客户」必须拦截澄清，严禁返全公司汇总 ──
        r10 = boss_client.post(
            "/api/workbench/advisor/chat",
            json={
                "message": "帮我看看小熊猫这家客户最近买了啥，找不到就直说",
                "advisor_channel": "local",
            },
            headers=hdrs,
        )
        assert r10.status_code == 200, r10.text
        d10 = r10.json()
        assert "未在当前账本中找到客户「小熊猫」" in d10["reply"]
        assert "清润绿茶" not in d10["reply"]

        # ── Q11：销售目标进度（先冷启动未录入 -> 再录入目标核算达成率与差额）──
        r11_cold = boss_client.post(
            "/api/workbench/advisor/chat",
            json={"message": "这个月销售目标达成了多少，还差多少？", "advisor_channel": "local"},
            headers=hdrs,
        )
        assert r11_cold.status_code == 200, r11_cold.text
        d11_cold = r11_cold.json()
        assert d11_cold["intent"] == "target_progress"
        assert "尚未录入" in d11_cold["reply"]
        assert "待核" in d11_cold["reply"]
        assert "¥1,500.00" in d11_cold["reply"]

        db.execute(
            text(
                "INSERT INTO tgt_brand_plans "
                "(tenant_id, period, brand_key, brand_display, version_no, is_active, "
                " target_basis, target_amount_cents, std_front_gm_bps, std_source, "
                " owner_name, confirmed_by) "
                "VALUES (:t, :p, 'cat:茶饮', '茶饮', 1, TRUE, 'net_sales', 300000, 3500, "
                "'boss_confirmed', 'boss-b2', 'boss-b2')"
            ),
            {"t": tid, "p": ym_cur},
        )
        db.commit()
        r11_set = boss_client.post(
            "/api/workbench/advisor/chat",
            json={"message": "这个月销售目标达成了多少，还差多少？", "advisor_channel": "local"},
            headers=hdrs,
        )
        assert r11_set.status_code == 200, r11_set.text
        d11_set = r11_set.json()
        assert "¥3,000.00" in d11_set["reply"]
        assert "¥1,500.00" in d11_set["reply"]
        assert "50.0%" in d11_set["reply"]
        assert "还差 ¥1,500.00" in d11_set["reply"]

        # ── Q12：厂家返利进度三口径（应收 5000 / 已核 3000 / 实收 1200）且区分银行回单 ──
        r12 = boss_client.post(
            "/api/workbench/advisor/chat",
            json={
                "message": "这个月的厂家返利进度如何，实际收到多少钱？",
                "advisor_channel": "local",
            },
            headers=hdrs,
        )
        assert r12.status_code == 200, r12.text
        d12 = r12.json()
        assert d12["intent"] == "expenses"
        assert "¥5,000.00" in d12["reply"]
        assert "¥3,000.00" in d12["reply"]
        assert "¥1,200.00" in d12["reply"]
        assert "不可等同于厂家返利实收" in d12["reply"]
        assert any("星光饮品厂" in b and "季度陈列返利" in b for b in d12["bullets"])

        # ── B4.2：云端状态与激活错误诊断分类 ──
        r_st = boss_client.get("/api/workbench/advisor/cloud/status", headers=hdrs)
        assert r_st.status_code == 200
        st_json = r_st.json()
        assert st_json["cloud_url_status"] == "unconfigured"
        assert "未预置" in st_json["cloud_url_hint"]

        r_act = boss_client.post(
            "/api/workbench/advisor/cloud/activate",
            json={
                "activation_code": "XJX-ZK-AAAA-BBBB-CCCC-DDDD",
                "cloud_base_url": "",
                "consent_accepted": True,
            },
            headers={**hdrs, COCKPIT_BUILD_HEADER: get_cockpit_build_hash()},
        )
        assert r_act.status_code == 400
        assert "未预置" in r_act.json()["detail"]


@pytest.mark.parametrize(
    ("cutoff", "start", "end"),
    [
        (date(2026, 12, 26), "2026-11-27", "2026-12-27"),
        (date(2026, 12, 27), "2026-11-28", "2026-12-28"),
    ],
)
def test_b2_rolling_window_excludes_previous_sale(
    admin_engine: Engine, tmp_path: Any, cutoff: date, start: str, end: str
) -> None:
    """复现月底的两个截数日。上月旧单在窗口外，首问和追问均须排除它。"""
    tid = f"t-wo57-month-end-{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db:
        seeded = _seed_b2_b4_tenant(db, tid, eff_day=cutoff)
        assert seeded["prior_day"] == date(2026, 11, 26)
        with TestClient(create_app(config_dir=tmp_path)) as client:
            headers = _login_user(client, db, tid, "boss-b2", "boss")
            first = client.post(
                "/api/workbench/advisor/chat",
                json={"message": "最近30天卖了多少钱？", "advisor_channel": "local"},
                headers=headers,
            )
            assert first.status_code == 200, first.text
            answer = first.json()
            scope = answer["query_scope"]
            assert scope["period_start"] == start
            assert scope["period_end"] == end
            assert "¥1,500.00" in answer["reply"]
            followup = client.post(
                "/api/workbench/advisor/chat",
                json={
                    "message": "销售总额、销退、净额是怎么算的，数据从哪来？",
                    "advisor_channel": "local",
                    "prev_intent": answer["intent"],
                    "prev_turn_ts": int(time.time()),
                    "prev_scope": scope,
                },
                headers=headers,
            )
            assert followup.status_code == 200, followup.text
            detail = followup.json()
            assert detail["query_scope"]["period_start"] == start
            assert detail["query_scope"]["period_end"] == end
            assert "¥1,600.00" in detail["reply"]
            assert "¥100.00" in detail["reply"]
            assert "¥1,500.00" in detail["reply"]


def test_b4_wecom_corp_id_passthrough_and_whatif_zero_line_confirmed_lock(
    admin_engine: Engine,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Z-P2-05 企微 corp_id 透传 + AES 自动解密，以及 Z-P2-06 What-If 零明细 confirmed 锁定。"""
    tid = f"t-wo57-b4-{uuid.uuid4().hex[:8]}"
    with Session(admin_engine) as db:
        import_package(
            db,
            StandardPackage(
                tenant_id=tid,
                batch_hash=f"wo57-b4-{tid}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="wo57-b4",
                source_system="wo57-erp",
                tables={
                    "customers": [
                        {"external_code": "C1", "name": "金华商行", "customer_role": "terminal"}
                    ],
                    "products": [
                        {
                            "sku": "SKU-W1",
                            "name": "山泉水",
                            "base_category": "饮用水",
                            "unit_cost": "10.00",
                        }
                    ],
                    "sales_orders": [
                        {
                            "doc_no": "SO-W1",
                            "business_date": "2026-10-10",
                            "customer_name": "金华商行",
                        }
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-W1",
                            "sku": "SKU-W1",
                            "trade_unit": "箱",
                            "trade_qty": "10",
                            "trade_unit_price": "20.00",
                            "base_unit": "箱",
                            "base_qty": "10",
                            "cost_amount": "100.00",
                        }
                    ],
                },
            ),
        )
        b4_bid = int(
            db.scalar(
                text(
                    "SELECT batch_id FROM sync_batches WHERE tenant_id = :t"
                    " ORDER BY batch_id DESC LIMIT 1"
                ),
                {"t": tid},
            )
        )
        # 注入一张 order_status='confirmed' 但零明细行的销售单（复现 Z-P2-06）
        db.execute(
            text(
                "INSERT INTO std_sales_orders "
                "(tenant_id, doc_no, business_date, posted_at, batch_id, billing_customer_id, "
                " delivery_store_id, order_status, is_reversal) "
                "SELECT :t, 'SO-ZERO-LINES', CAST('2026-10-15' AS date), now(), :bid, customer_id, "
                " customer_id, 'confirmed', FALSE FROM std_customers "
                "WHERE tenant_id = :t LIMIT 1"
            ),
            {"t": tid, "bid": b4_bid},
        )
        # 写入带 corp_id 的企微绑定记录
        db.execute(
            text(
                "INSERT INTO im_user_bindings "
                "(tenant_id, channel, external_user_id, corp_id, user_id, role) "
                "VALUES (:t, 'wecom_app', 'wx_corp_user', 'corp-zcode-01', "
                "'rep-corp', 'sales')"
            ),
            {"t": tid},
        )
        db.commit()

    # 1) Z-P2-06：What-If 沙盘必须锁定（不能静默忽略零明细 confirmed 订单）
    with rls_session(tid, "boss-wi", "boss") as s:
        rep = run_historical_whatif_sandbox(s, tid, period="2026-10", levers=WhatIfLevers())
        assert rep.computable is False
        assert rep.status == "locked_missing_cost"
        assert rep.missing_cost_line_count >= 1

    # 2) Z-P2-05：CallbackMessage.corp_id 透传 + 环境变量 AES 自动解密均可命中 corp-zcode-01 绑定
    token = "wecom_tok_wo57"
    monkeypatch.setenv("SMB_WECOM_TOKEN", token)
    ts = str(int(time.time()))
    nonce = "n12345"

    enc_dummy = "dummy_cipher_payload"
    sig1 = hashlib.sha1("".join(sorted([token, ts, nonce, enc_dummy])).encode()).hexdigest()
    app1 = create_app(
        config_dir=tmp_path,
        decode_callback=lambda _: CallbackMessage(
            msg_id="M-CORP-1",
            from_user="wx_corp_user",
            text="拜访金华商行记录",
            corp_id="corp-zcode-01",
        ),
    )
    c1 = TestClient(app1)
    r_cb1 = c1.post(
        f"/im/wecom/callback?msg_signature={sig1}&timestamp={ts}&nonce={nonce}",
        json={"encrypt_msg": enc_dummy},
    )
    assert r_cb1.status_code == 200, r_cb1.text
    assert r_cb1.json()["status"] == "accepted"

    # 2b) 未传 decode_callback，通过 SMB_WECOM_ENCODING_AES_KEY + SMB_WECOM_CORP_ID 自动真解密
    aes_key_43 = base64.b64encode(os.urandom(32)).decode("ascii").rstrip("=")
    monkeypatch.setenv("SMB_WECOM_ENCODING_AES_KEY", aes_key_43)
    monkeypatch.setenv("SMB_WECOM_CORP_ID", "corp-zcode-01")
    xml_msg = (
        "<xml><MsgId>M-CORP-2</MsgId><FromUserName>wx_corp_user</FromUserName>"
        "<Content>已核实金华商行补货需求</Content></xml>"
    )
    aes_key = base64.b64decode(aes_key_43 + "=")
    plain = (
        b"0123456789abcdef"
        + struct.pack("!I", len(xml_msg.encode("utf-8")))
        + xml_msg.encode("utf-8")
        + b"corp-zcode-01"
    )
    pad_len = 32 - (len(plain) % 32)
    enc = Cipher(algorithms.AES(aes_key), modes.CBC(aes_key[:16])).encryptor()
    enc_xml = base64.b64encode(
        enc.update(plain + bytes([pad_len]) * pad_len) + enc.finalize()
    ).decode("ascii")
    sig2 = hashlib.sha1("".join(sorted([token, ts, nonce, enc_xml])).encode()).hexdigest()
    app2 = create_app(config_dir=tmp_path)
    c2 = TestClient(app2)
    r_cb2 = c2.post(
        f"/im/wecom/callback?msg_signature={sig2}&timestamp={ts}&nonce={nonce}",
        json={"encrypt_msg": enc_xml},
    )
    assert r_cb2.status_code == 200, r_cb2.text
    assert r_cb2.json()["status"] == "accepted"
