"""ZK1-18 候选锁定验证：未调优自然语言对抗重放（正反对照+独立真值）与隔离环境五项回退演练。

覆盖范围：
1. 未参与 ZK1-01..17 调试的全新合成样本、口语同义问法、干扰实体/批次与跨轮变体；
   全部经真实自然语言入口（不传 intent 绕过路由），每组含正常应答对照与诱发旧缺陷的反例，
   并由独立真值答案与 audit_advisor_response_against_truth 双重核对。
2. 隔离环境五项回退与降级演练（不触碰用户正式配置）：
   - 禁用外部模型通道后本机可核查询 100% 可用；
   - 停止新购（cloud_enabled=False）后阻断新购且原已受理任务仍可核对取回；
   - 权限撤销后立即拒绝取回旧任务（403）并清空可恢复列表；
   - 非法/越权 store_key 明细入口严格拦截（403/404），绝不回退全盘；
   - 开启全局零出网（SMB_ZERO_EGRESS=1）时全通道零远端网络请求。
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import time
import uuid
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api import ai_advisor, cloud_advisor
from shangmao.api.app import create_app
from shangmao.api.cockpit_assets import COCKPIT_BUILD_HEADER, get_cockpit_build_hash
from shangmao.auth.service import create_user_account
from shangmao.db.session import rls_session
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.knowledge.judgment_kb import upsert_judgment_rule
from tests.zk1_fixtures import ZK1TruthSample, audit_advisor_response_against_truth

pytestmark = pytest.mark.e2e


def _make_v2_envelope(
    *,
    client_pub_b64: str,
    cloud_job_id: str,
    principal_id: str,
    tier: str,
    settled_credits: int,
    reply_obj: dict[str, Any],
) -> dict[str, Any]:
    c_pub = X25519PublicKey.from_public_bytes(base64.b64decode(client_pub_b64))
    s_priv = X25519PrivateKey.generate()
    aead_key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=cloud_advisor.HKDF_INFO,
    ).derive(s_priv.exchange(c_pub))
    nonce = os.urandom(12)
    aad = f"zhuoke-v2:{cloud_job_id}:{principal_id}:{tier}:{settled_credits}".encode()
    payload = {
        "actual_tier": tier,
        "settled_credits": settled_credits,
        "trigger_source": "user_confirmed",
        "reply": reply_obj,
    }
    ct = AESGCM(aead_key).encrypt(
        nonce, json.dumps(payload, ensure_ascii=False).encode("utf-8"), aad
    )
    return {
        "aad_version": "v2",
        "actual_tier": tier,
        "settled_credits": settled_credits,
        "ephemeral_server_pubkey_b64": base64.b64encode(
            s_priv.public_key().public_bytes_raw()
        ).decode("ascii"),
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
    }


def test_zk1_18_untuned_natural_language_adversarial_replay(
    admin_engine, app_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ZK1-18 未参与调试的同义问、干扰数据与跨轮变体（不传 intent，正反对照+独立真值）。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-18-replay-link-secret-000000000")
    pwd = f"Zk18Replay!{secrets.token_hex(4)}"
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    # 独立复核者保留的真值答案表（与生产实现解耦，用于双重核对）
    independent_truth: dict[str, ZK1TruthSample] = {
        "g1_yinxing_counterexample": ZK1TruthSample(
            case_id="ZK18-G1-CE",
            sample_group="ZK18",
            role="boss",
            question="银杏超市最近生意咋掉下来了？",
            ground_truth={
                "metric": "net_sales_cents",
                "current_cents": 52_000,
                "baseline_cents": 40_000,
                "delta_cents": 12_000,
                "direction": "up",
                "has_confirmed_field_facts": False,
                "required_tokens": ("520.00", "400.00", "30.0%"),
            },
            forbidden_claims=("3,300.00", "1,600.00", "梧桐超市", "修路围挡"),
        ),
        "g1_wutong_positive": ZK1TruthSample(
            case_id="ZK18-G1-POS",
            sample_group="ZK18",
            role="boss",
            question="梧桐超市为啥少卖了？",
            ground_truth={
                "metric": "net_sales_cents",
                "current_cents": 68_000,
                "baseline_cents": 120_000,
                "delta_cents": -52_000,
                "direction": "down",
                "required_tokens": ("680.00", "1,200.00", "修路围挡"),
            },
            forbidden_claims=("银杏超市", "SO-YX-09"),
        ),
        "g1_yinxing_aug_followup": ZK1TruthSample(
            case_id="ZK18-G1-FU",
            sample_group="ZK18",
            role="boss",
            question="那上个月呢",
            ground_truth={
                "metric": "net_sales_cents",
                "current_cents": 40_000,
                "required_tokens": ("400.00",),
            },
            forbidden_claims=("1,200.00", "1,600.00", "520.00"),
        ),
        "g2_hawthorn_all_stores": ZK1TruthSample(
            case_id="ZK18-G2-RESET",
            sample_group="ZK18",
            role="boss",
            question="那山楂汁在所有门店一共卖了多少钱？",
            ground_truth={
                "metric": "net_sales_cents",
                "current_cents": 120_000,
                "required_tokens": ("1,200.00",),
            },
            forbidden_claims=("3,300.00",),
        ),
    }

    tag = uuid.uuid4().hex[:6]
    tid = f"t_zk18_rep_{tag}"
    rep_short = f"chen_{tag}"
    rep_long = f"chenyang_{tag}"

    with Session(admin_engine) as s, s.begin():
        # 分配具有前缀包含关系的业务员显示名：陈晨 vs 陈晨阳
        u_boss = create_user_account(
            s,
            tenant_id=tid,
            username=f"boss_{tag}",
            display_name="总经理",
            role="boss",
            password=pwd,
        )
        create_user_account(
            s,
            tenant_id=tid,
            username=rep_short,
            display_name="陈晨",
            role="sales",
            password=pwd,
        )
        create_user_account(
            s,
            tenant_id=tid,
            username=rep_long,
            display_name="陈晨阳",
            role="sales",
            password=pwd,
        )
        # 8 月：银杏 400.00（山楂汁），梧桐 1,200.00（山楂汁） -> 8 月全盘 1,600.00
        # 9 月：银杏 520.00（山楂汁，+30.0%），梧桐 680.00（山楂汁，-43.3%），
        #       干扰门店白桦便利店 2,100.00（椰子水，8月为0、9月新增大额干扰）
        #       -> 9 月山楂汁合计 = 520 + 680 = 1,200.00；9 月全盘 = 3,300.00
        bid = import_package(
            s,
            StandardPackage(
                tenant_id=tid,
                batch_hash=f"zk18-{tid}",
                data_cutoff_at="2026-09-30T23:59:59+08:00",
                exporter_name="zk18-replay",
                source_system="zk18-erp",
                tables={
                    "customers": [
                        {"external_code": "YX-01", "name": "银杏超市", "customer_role": "terminal"},
                        {"external_code": "WT-02", "name": "梧桐超市", "customer_role": "terminal"},
                        {
                            "external_code": "BH-03",
                            "name": "白桦便利店",
                            "customer_role": "terminal",
                        },
                    ],
                    "products": [
                        {
                            "sku": "SZ-88",
                            "name": "山楂汁",
                            "base_category": "饮料",
                            "unit_cost": "30.00",
                        },
                        {
                            "sku": "YZ-99",
                            "name": "椰子水",
                            "base_category": "饮料",
                            "unit_cost": "42.00",
                        },
                    ],
                    "assignments": [
                        {
                            "customer_name": "银杏超市",
                            "rep_user_id": rep_short,
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        },
                        {
                            "customer_name": "梧桐超市",
                            "rep_user_id": rep_long,
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        },
                        {
                            "customer_name": "白桦便利店",
                            "rep_user_id": rep_long,
                            "valid_from": "2026-01-01",
                            "assignment_source": "erp_master",
                        },
                    ],
                    "sales_orders": [
                        {
                            "doc_no": "SO-YX-08",
                            "business_date": "2026-08-15",
                            "customer_name": "银杏超市",
                        },
                        {
                            "doc_no": "SO-WT-08",
                            "business_date": "2026-08-18",
                            "customer_name": "梧桐超市",
                        },
                        {
                            "doc_no": "SO-YX-09",
                            "business_date": "2026-09-12",
                            "customer_name": "银杏超市",
                        },
                        {
                            "doc_no": "SO-WT-09",
                            "business_date": "2026-09-16",
                            "customer_name": "梧桐超市",
                        },
                        {
                            "doc_no": "SO-BH-09",
                            "business_date": "2026-09-22",
                            "customer_name": "白桦便利店",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-YX-08",
                            "line_no": "1",
                            "sku": "SZ-88",
                            "trade_unit": "箱",
                            "trade_qty": "8",
                            "trade_unit_price": "50.00",
                            "base_unit": "箱",
                            "base_qty": "8",
                            "cost_amount": "240.00",
                        },
                        {
                            "doc_no": "SO-WT-08",
                            "line_no": "1",
                            "sku": "SZ-88",
                            "trade_unit": "箱",
                            "trade_qty": "24",
                            "trade_unit_price": "50.00",
                            "base_unit": "箱",
                            "base_qty": "24",
                            "cost_amount": "720.00",
                        },
                        {
                            "doc_no": "SO-YX-09",
                            "line_no": "1",
                            "sku": "SZ-88",
                            "trade_unit": "箱",
                            "trade_qty": "10",
                            "trade_unit_price": "52.00",
                            "base_unit": "箱",
                            "base_qty": "10",
                            "cost_amount": "300.00",
                        },
                        {
                            "doc_no": "SO-WT-09",
                            "line_no": "1",
                            "sku": "SZ-88",
                            "trade_unit": "箱",
                            "trade_qty": "17",
                            "trade_unit_price": "40.00",
                            "base_unit": "箱",
                            "base_qty": "17",
                            "cost_amount": "510.00",
                        },
                        {
                            "doc_no": "SO-BH-09",
                            "line_no": "1",
                            "sku": "YZ-99",
                            "trade_unit": "箱",
                            "trade_qty": "35",
                            "trade_unit_price": "60.00",
                            "base_unit": "箱",
                            "base_qty": "35",
                            "cost_amount": "1470.00",
                        },
                    ],
                },
            ),
        ).batch_id
        c_yx = int(
            s.scalar(
                text(
                    "SELECT customer_id FROM std_customers"
                    " WHERE tenant_id = :t AND name = '银杏超市'"
                ),
                {"t": tid},
            )
        )
        c_wt = int(
            s.scalar(
                text(
                    "SELECT customer_id FROM std_customers"
                    " WHERE tenant_id = :t AND name = '梧桐超市'"
                ),
                {"t": tid},
            )
        )
        p_sz = int(
            s.scalar(
                text("SELECT product_id FROM std_products WHERE tenant_id = :t AND sku = 'SZ-88'"),
                {"t": tid},
            )
        )
        p_yz = int(
            s.scalar(
                text("SELECT product_id FROM std_products WHERE tenant_id = :t AND sku = 'YZ-99'"),
                {"t": tid},
            )
        )

        # 仅给梧桐超市挂已核现场事实（干扰事实：绝不可串入银杏超市）
        rec_id = int(
            s.execute(
                text(
                    "INSERT INTO kb_personal_records"
                    " (tenant_id, owner_user_id, source, content_text, recorded_at,"
                    "  consent_status, idempotency_key)"
                    " VALUES (:t, :u, 'wecom_note', '梧桐超市门前修路围挡影响客流 SO-WT-09',"
                    "  '2026-09-18T10:00:00+08:00', 'consented', 'zk18-wt-road')"
                    " RETURNING record_id"
                ),
                {"t": tid, "u": u_boss.username},
            ).scalar_one()
        )
        mid = int(
            s.execute(
                text(
                    "INSERT INTO kb_customer_matters"
                    " (tenant_id, customer_id, matter_text, speaker_role, status,"
                    "  source_record_id, created_by, confirmed_at)"
                    " VALUES (:t, :c, '梧桐超市门前修路围挡影响客流 SO-WT-09', 'ops', 'confirmed',"
                    "  :r, :u, '2026-09-18T11:00:00+08:00')"
                    " RETURNING matter_id"
                ),
                {"t": tid, "c": c_wt, "r": rec_id, "u": u_boss.username},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO kb_company_customer_facts"
                " (tenant_id, customer_id, fact_text, fact_kind, speaker_role,"
                "  source_matter_id, created_by, created_at)"
                " VALUES (:t, :c, '梧桐超市门前修路围挡影响客流 SO-WT-09', 'store_status',"
                "  'ops', :m, :u, '2026-09-18T11:00:00+08:00')"
            ),
            {"t": tid, "c": c_wt, "m": mid, "u": u_boss.username},
        )

        # 先只铺 sales_lines 覆盖、故意缺 9 月 returns 覆盖（先测 G4 缺退货反例，再补齐测对照）
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " SELECT :t, :b, 'sales_lines', d::date, 'complete', 'zk18'"
                " FROM generate_series('2026-08-01'::date, '2026-09-30'::date, '1 day') AS d"
            ),
            {"t": tid, "b": bid},
        )
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " SELECT :t, :b, 'returns', d::date, 'complete', 'zk18'"
                " FROM generate_series('2026-08-01'::date, '2026-08-31'::date, '1 day') AS d"
            ),
            {"t": tid, "b": bid},
        )
        ck_rows = (
            s.execute(
                text(
                    "SELECT customer_id, canonical_key FROM v_canonical_customers"
                    " WHERE tenant_id = :t"
                ),
                {"t": tid},
            )
            .mappings()
            .all()
        )
        ck_map = {int(r["customer_id"]): str(r["canonical_key"]) for r in ck_rows}
        yx_ck = ck_map[c_yx]

    hdrs = {"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: get_cockpit_build_hash()}
    sep_q = {"period_start": "2026-09-01", "period_end": "2026-10-01", "as_of_date": "2026-09-30"}
    app = create_app(config_dir=tmp_path)

    with TestClient(app) as client:
        assert (
            client.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": u_boss.username, "password": pwd},
            ).status_code
            == 200
        )

        # ── G4 反例：9 月缺 returns 覆盖时问倒数排名不强排，问短名“陈晨”不误绑“陈晨阳”
        ai_advisor.reset_advisor_rate_limits()
        r_g4_ce = client.post(
            "/api/workbench/advisor/chat",
            params=sep_q,
            headers=hdrs,
            json={"message": "这个月业务员业绩谁排最后一名？", "advisor_channel": "local"},
        )
        assert r_g4_ce.status_code == 200
        d_g4_ce = r_g4_ce.json()
        assert d_g4_ce["intent"] == "efficiency"
        assert "倒数第 1" not in d_g4_ce["reply"]

        ai_advisor.reset_advisor_rate_limits()
        r_g4_short = client.post(
            "/api/workbench/advisor/chat",
            params=sep_q,
            headers=hdrs,
            json={"message": "陈晨这个月人效业绩怎么样？", "advisor_channel": "local"},
        )
        assert r_g4_short.status_code == 200
        assert "陈晨阳" not in r_g4_short.json()["reply"]

        # ── G5 库存反例：尚未导入库存快照前问临期/积压 -> 绝不报“0 项 / 0 批”
        ai_advisor.reset_advisor_rate_limits()
        r_g5_inv_ce = client.post(
            "/api/workbench/advisor/chat",
            params=sep_q,
            headers=hdrs,
            json={"message": "仓库里有哪些快过期或者压货的商品？", "advisor_channel": "local"},
        )
        assert r_g5_inv_ce.status_code == 200
        inv_ce_txt = r_g5_inv_ce.json()["reply"]
        for false_zero_claim in ("快过期风险 0 项", "死货 0 批", "积压 0 项", "缺货风险 0 项"):
            assert false_zero_claim not in inv_ce_txt
        assert "尚未同步" in inv_ce_txt or "待核" in inv_ce_txt

        # 补齐 9 月 returns 覆盖 + 真实库存快照（含另一品已过期死货干扰批次）以继续其余组正反对照
        with Session(admin_engine) as s, s.begin():
            s.execute(
                text(
                    "INSERT INTO sync_batch_coverage"
                    " (tenant_id, batch_id, domain, business_date, status, reason)"
                    " SELECT :t, :b, 'returns', d::date, 'complete', 'zk18'"
                    " FROM generate_series('2026-09-01'::date, '2026-09-30'::date, '1 day') AS d"
                ),
                {"t": tid, "b": bid},
            )
            wh_id = int(
                s.execute(
                    text(
                        "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                        " VALUES (:t, '中心总仓', 'main', TRUE) RETURNING warehouse_id"
                    ),
                    {"t": tid},
                ).scalar_one()
            )
            s.execute(
                text(
                    "INSERT INTO std_inventory_snapshots"
                    " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, allocated,"
                    "  available, expiry_date, book_value_cents, unit_cost_cents, cost_source)"
                    " VALUES (:t, '2026-09-30', :w, :p1, 25, 0, 25, '2027-03-01',"
                    "  75000, 3000, 'snapshot_total'),"
                    "        (:t, '2026-09-30', :w, :p2, 8, 0, 8, '2026-09-10',"
                    "  33600, 4200, 'snapshot_total')"
                ),
                {"t": tid, "w": wh_id, "p1": p_sz, "p2": p_yz},
            )

        # ── G4 正常对照：退货覆盖完整后，团队排行准确识别陈晨阳（2,780.00）高于陈晨（520.00）
        ai_advisor.reset_advisor_rate_limits()
        r_g4_pos = client.post(
            "/api/workbench/advisor/chat",
            params=sep_q,
            headers=hdrs,
            json={"message": "这个月业务员业绩排行谁高谁低？", "advisor_channel": "local"},
        )
        assert r_g4_pos.status_code == 200
        g4_pos_blob = " ".join([r_g4_pos.json()["reply"], *r_g4_pos.json()["bullets"]])
        assert "陈晨阳" in g4_pos_blob
        assert "2,780.00" in g4_pos_blob
        assert "陈晨" in g4_pos_blob
        assert "520.00" in g4_pos_blob

        # ── G5 库存正常对照：有真实快照后问单品“山楂汁”临期 -> 不把椰子水的过期死货混进山楂汁
        ai_advisor.reset_advisor_rate_limits()
        r_g5_inv_pos = client.post(
            "/api/workbench/advisor/chat",
            params=sep_q,
            headers=hdrs,
            json={"message": "山楂汁现在有快过期或者死货批次吗？", "advisor_channel": "local"},
        )
        assert r_g5_inv_pos.status_code == 200
        assert r_g5_inv_pos.json()["query_scope"]["sku"] == "SZ-88"
        assert "椰子水" not in json.dumps(r_g5_inv_pos.json(), ensure_ascii=False)

        # ── G1 反例 + 正常对照 + 跨轮旧卡回查（不传 intent）
        ai_advisor.reset_advisor_rate_limits()
        r_g1_ce = client.post(
            "/api/workbench/advisor/chat",
            params=sep_q,
            headers=hdrs,
            json={"message": "银杏超市最近生意咋掉下来了？", "advisor_channel": "local"},
        )
        assert r_g1_ce.status_code == 200
        d_g1_ce = r_g1_ce.json()
        chk_g1_ce = audit_advisor_response_against_truth(
            independent_truth["g1_yinxing_counterexample"], d_g1_ce
        )
        assert chk_g1_ce.ok, chk_g1_ce.reasons
        assert d_g1_ce["query_scope"]["store_key"] == yx_ck

        ai_advisor.reset_advisor_rate_limits()
        r_g1_pos = client.post(
            "/api/workbench/advisor/chat",
            params=sep_q,
            headers=hdrs,
            json={"message": "梧桐超市为啥少卖了？", "advisor_channel": "local"},
        )
        assert r_g1_pos.status_code == 200
        d_g1_pos = r_g1_pos.json()
        chk_g1_pos = audit_advisor_response_against_truth(
            independent_truth["g1_wutong_positive"], d_g1_pos
        )
        assert chk_g1_pos.ok, chk_g1_pos.reasons

        # 跨轮回到第一张银杏卡追问“那上个月呢” -> 必须拿到银杏 8 月 400.00，不串梧桐 1,200.00
        ai_advisor.reset_advisor_rate_limits()
        r_g1_fu = client.post(
            "/api/workbench/advisor/chat",
            params={"as_of_date": "2026-09-30"},
            headers=hdrs,
            json={
                "message": "那上个月呢",
                "prev_intent": d_g1_ce["intent"],
                "prev_scope": d_g1_ce["query_scope"],
                "prev_turn_ts": int(time.time()),
                "advisor_channel": "local",
            },
        )
        assert r_g1_fu.status_code == 200
        chk_g1_fu = audit_advisor_response_against_truth(
            independent_truth["g1_yinxing_aug_followup"], r_g1_fu.json()
        )
        assert chk_g1_fu.ok, chk_g1_fu.reasons

        # ── G2 逐维重置 + 未知组合拦截 + 跨轮相对日期（不传 intent）
        ai_advisor.reset_advisor_rate_limits()
        r_g2_t1 = client.post(
            "/api/workbench/advisor/chat",
            params=sep_q,
            headers=hdrs,
            json={"message": "银杏超市的山楂汁这个月卖了多少？", "advisor_channel": "local"},
        )
        assert r_g2_t1.status_code == 200
        assert "520.00" in r_g2_t1.json()["reply"]

        ai_advisor.reset_advisor_rate_limits()
        r_g2_reset = client.post(
            "/api/workbench/advisor/chat",
            params=sep_q,
            headers=hdrs,
            json={
                "message": "那山楂汁在所有门店一共卖了多少钱？",
                "prev_intent": r_g2_t1.json()["intent"],
                "prev_scope": r_g2_t1.json()["query_scope"],
                "prev_turn_ts": int(time.time()),
                "advisor_channel": "local",
            },
        )
        assert r_g2_reset.status_code == 200
        d_g2_reset = r_g2_reset.json()
        assert d_g2_reset["query_scope"]["sku"] == "SZ-88"
        assert d_g2_reset["query_scope"]["store_key"] is None
        chk_g2 = audit_advisor_response_against_truth(
            independent_truth["g2_hawthorn_all_stores"], d_g2_reset
        )
        assert chk_g2.ok, chk_g2.reasons

        # 已知门店 + 未知商品 -> 明确提示未找到，绝不静默丢掉未知商品返回 520.00
        ai_advisor.reset_advisor_rate_limits()
        r_g2_unk = client.post(
            "/api/workbench/advisor/chat",
            params=sep_q,
            headers=hdrs,
            json={"message": "银杏超市的榴莲千层这个月卖了多少？", "advisor_channel": "local"},
        )
        assert r_g2_unk.status_code == 200
        assert "520.00" not in r_g2_unk.json()["reply"]
        assert "榴莲千层" in r_g2_unk.json()["reply"]
        assert (
            "未在当前账本中找到" in r_g2_unk.json()["reply"]
            or "未找到" in r_g2_unk.json()["reply"]
        )

        # 跨轮相对日期：先查 2026年8月（1,600.00），再追问“那本月呢” -> 回到 9 月（3,300.00）
        ai_advisor.reset_advisor_rate_limits()
        r_g2_aug = client.post(
            "/api/workbench/advisor/chat",
            params={"as_of_date": "2026-09-30"},
            headers=hdrs,
            json={"message": "2026年8月公司净销售额是多少？", "advisor_channel": "local"},
        )
        assert r_g2_aug.status_code == 200
        assert "1,600.00" in r_g2_aug.json()["reply"]
        r_g2_cur = client.post(
            "/api/workbench/advisor/chat",
            params={"as_of_date": "2026-09-30"},
            headers=hdrs,
            json={
                "message": "那本月呢",
                "prev_intent": r_g2_aug.json()["intent"],
                "prev_scope": r_g2_aug.json()["query_scope"],
                "prev_turn_ts": int(time.time()),
                "advisor_channel": "local",
            },
        )
        assert r_g2_cur.status_code == 200
        assert r_g2_cur.json()["query_scope"]["period_start"] == "2026-09-01"
        assert "3,300.00" in r_g2_cur.json()["reply"]

        # ── G3 & G6 口语禁上云/禁扣分反例 vs 正常云端对照 + 润色数字错绑/第3条倒装禁令拦截
        cloud_advisor.ensure_local_ed25519_keypair(cloud_advisor._ed25519_key_path(tid, tmp_path))
        with rls_session(tid, u_boss.username, "boss", engine=app_engine) as s:
            s.execute(
                text(
                    "INSERT INTO sys_cloud_advisor_config("
                    "tenant_id, cloud_enabled, cloud_base_url, instance_id, principal_id, "
                    "allowed_roles_json, per_user_daily_credit_cap, last_cloud_config_version, "
                    "last_cloud_content_epoch, last_cloud_tariff_json, "
                    "last_cloud_capabilities_json, updated_by, updated_at"
                    ") VALUES(:tid, TRUE, 'https://cloud.zk18.invalid', 'inst_18', 'pri_18', "
                    "  CAST(:roles AS jsonb), 500, 1, 'ep_18', "
                    "  CAST(:tjson AS jsonb), CAST(:cjson AS jsonb), :u, now())"
                ),
                {
                    "tid": tid,
                    "u": u_boss.username,
                    "roles": '["boss","admin"]',
                    "tjson": (
                        '{"standard":20,"expert":50,"economy":0,'
                        '"per_user_daily_auto_standard_cap":100}'
                    ),
                    "cjson": '{"protocol_v2":true}',
                },
            )
            for idx in (1, 2):
                upsert_judgment_rule(
                    s,
                    tenant_id=tid,
                    actor_user_id=u_boss.username,
                    actor_role="boss",
                    rule_code=f"ZK18-R-{idx}",
                    domain="strategic_posture",
                    title=f"常规原则 {idx}",
                    rule_statement="坚持先核对门店真实动销与库存。",
                    visibility_tier="public",
                    target_intents=["overview", "attribution"],
                    valid_from=date(2026, 1, 1),
                )
            long_pad = "各业务片区须严格执行公司信用审批流程与月度对账纪律。" * 14
            upsert_judgment_rule(
                s,
                tenant_id=tid,
                actor_user_id=u_boss.username,
                actor_role="boss",
                rule_code="ZK18-R-3",
                domain="boss_redline",
                title="第三条长规则禁令",
                rule_statement=f"{long_pad}严禁延长客户回款期或赊销账期。",
                visibility_tier="fin_cost",
                target_intents=["overview", "attribution"],
                valid_from=date(2026, 1, 1),
            )

        cloud_submits = 0
        orig_pinned = cloud_advisor._make_pinned_client

        def _spy_pinned(base_url: str, **kw):
            nonlocal cloud_submits
            if "cloud.zk18.invalid" in str(base_url):

                def _handler(req: httpx.Request) -> httpx.Response:
                    nonlocal cloud_submits
                    if req.method == "POST" and req.url.path.endswith("/advisor-chat/jobs"):
                        cloud_submits += 1
                        return httpx.Response(
                            202,
                            json={
                                "job_id": f"cj_18_{cloud_submits}",
                                "status": "running",
                                "poll_after_ms": 800,
                            },
                        )
                    return httpx.Response(200, json={"status": "running", "poll_after_ms": 800})

                kw["http_client"] = httpx.Client(transport=httpx.MockTransport(_handler))
            return orig_pinned(base_url, **kw)

        monkeypatch.setattr(cloud_advisor, "_make_pinned_client", _spy_pinned)

        # G3 反例：口语变体“别走云端也别花积分，就在本机看看销售提升有什么建议” -> 0 提交
        ai_advisor.reset_advisor_rate_limits()
        r_g3_ce = client.post(
            "/api/workbench/advisor/chat",
            params=sep_q,
            headers=hdrs,
            json={
                "message": "别走云端也别花积分，就在本机看看销售提升有什么建议",
                "advisor_channel": "auto",
            },
        )
        assert r_g3_ce.status_code == 200
        assert cloud_submits == 0
        assert r_g3_ce.json()["query_scope"]["forbid_remote"] is True
        assert r_g3_ce.json()["query_scope"]["forbid_paid"] is True

        # G3 正常对照：无否定词“销售提升有什么建议？” -> 允许 auto_standard 提交 1 次
        ai_advisor.reset_advisor_rate_limits()
        r_g3_pos = client.post(
            "/api/workbench/advisor/chat",
            params=sep_q,
            headers=hdrs,
            json={"message": "销售提升有什么建议？", "advisor_channel": "auto"},
        )
        assert r_g3_pos.status_code == 200
        assert cloud_submits == 1

        # G6 反例：本机润色交换本期(3,300)与上期(1,600)或夹带第3条倒装禁令“把回款期再顺延” -> 拦截
        with rls_session(tid, u_boss.username, "boss", engine=app_engine) as s:
            cloud_advisor.save_cloud_advisor_settings(
                s, tenant_id=tid, actor_user_id=u_boss.username, cloud_enabled=False
            )

        bad_candidates = [
            "本期（2026-09-01 ~ 2026-09-30）销售额 ¥1,600.00，较上期 ¥3,300.00 增长 106.3%。",
            (
                "本期（2026-09-01 ~ 2026-09-30）销售额 ¥3,300.00，"
                "较上期 ¥1,600.00 增长 106.3%，可把回款期再顺延。"
            ),
        ]
        for bad_txt in bad_candidates:

            class _BadPolishGw:
                def __init__(self, txt: str) -> None:
                    self._txt = txt

                def chat(self, *_a, **_kw) -> str:
                    return self._txt

            monkeypatch.setattr(
                ai_advisor.LLMGateway,
                "from_settings",
                classmethod(lambda cls, _t=bad_txt, **_kw: _BadPolishGw(_t)),
            )
            ai_advisor.reset_advisor_rate_limits()
            r_g6_bad = client.post(
                "/api/workbench/advisor/chat",
                params=sep_q,
                headers=hdrs,
                json={"message": "这个月营收为什么涨跌？", "allow_llm_polish": True},
            )
            assert r_g6_bad.status_code == 200
            assert r_g6_bad.json()["engine_mode"] == "deterministic"
            assert "回款期再顺延" not in r_g6_bad.json()["reply"]

    # ── G5 财务单店应收隔离 + 已冲回毛利 20.0% 正反对照（独立租户）
    tid_fin = f"t_zk18_fin_{tag}"
    with Session(admin_engine) as s, s.begin():
        bid_f = int(
            s.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, '2026-09-30T23:59:59+08:00', 'zk18-fin', :bh)"
                    " RETURNING batch_id"
                ),
                {"t": tid_fin, "bh": f"fin-{tid_fin}"},
            ).scalar_one()
        )
        cf_yx = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'F-YX', '银杏超市', 'terminal') RETURNING customer_id"
                ),
                {"t": tid_fin},
            ).scalar_one()
        )
        cf_hq = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'F-HQ', '宏达统结中心', 'chain_hq') RETURNING customer_id"
                ),
                {"t": tid_fin},
            ).scalar_one()
        )
        pf_1 = int(
            s.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'F-SZ', '山楂汁', '饮料', 8000) RETURNING product_id"
                ),
                {"t": tid_fin},
            ).scalar_one()
        )
        of_1 = int(
            s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, order_status, batch_id)"
                    " VALUES (:t, 'SO-F-01', '2026-09-10', now(), :hq, :yx, 'confirmed', :b)"
                    " RETURNING order_id"
                ),
                {"t": tid_fin, "hq": cf_hq, "yx": cf_yx, "b": bid_f},
            ).scalar_one()
        )
        lf_1 = int(
            s.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, cost_amount_cents)"
                    " VALUES (:t, :o, :p, '箱', 10, 10000, '箱', 10, 80000) RETURNING line_id"
                ),
                {"t": tid_fin, "o": of_1, "p": pf_1},
            ).scalar_one()
        )
        rf_1 = int(
            s.execute(
                text(
                    "INSERT INTO std_returns (tenant_id, doc_no, business_date, posted_at,"
                    " customer_id, return_status, batch_id)"
                    " VALUES (:t, 'RT-F-01', '2026-09-18', now(), :yx, 'confirmed', :b)"
                    " RETURNING return_id"
                ),
                {"t": tid_fin, "yx": cf_yx, "b": bid_f},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO std_return_lines"
                " (tenant_id, return_id, product_id, source_order_id, source_line_id,"
                "  trade_unit, trade_qty, trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :r, :p, :o, :l, '箱', 1, 10000, '箱', 1)"
            ),
            {"t": tid_fin, "r": rf_1, "p": pf_1, "o": of_1, "l": lf_1},
        )
        s.execute(
            text(
                "INSERT INTO std_ar_snapshots"
                " (tenant_id, snapshot_date, customer_id, balance_cents)"
                " VALUES (:t, '2026-09-30', :hq, 800000)"
            ),
            {"t": tid_fin, "hq": cf_hq},
        )
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " SELECT :t, :b, dom, d::date, 'complete', 'zk18-fin'"
                " FROM unnest(ARRAY['sales_lines', 'returns']) AS dom"
                " CROSS JOIN generate_series('2026-09-01'::date, '2026-09-30'::date, '1 day') AS d"
            ),
            {"t": tid_fin, "b": bid_f},
        )
        u_fin = create_user_account(
            s,
            tenant_id=tid_fin,
            username=f"fin18_{tag}",
            display_name="财务复核员",
            role="finance",
            password=pwd,
        )

    with TestClient(app) as fin_cli:
        assert (
            fin_cli.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": u_fin.username, "password": pwd},
            ).status_code
            == 200
        )
        ai_advisor.reset_advisor_rate_limits()
        r_g5_fin_ce = fin_cli.post(
            "/api/workbench/advisor/chat",
            params=sep_q,
            headers=hdrs,
            json={
                "message": "给银杏超市做一次经营体检看看哪里不赚钱？",
                "advisor_channel": "local",
            },
        )
        assert r_g5_fin_ce.status_code == 200
        fin_ce_blob = json.dumps(r_g5_fin_ce.json(), ensure_ascii=False)
        assert "20.0%" in fin_ce_blob
        assert "未扣销退" not in fin_ce_blob
        assert "更薄" not in fin_ce_blob
        assert "888.9%" not in fin_ce_blob
        assert "8,000.00" not in fin_ce_blob
        assert "宏达统结中心" not in fin_ce_blob

        ai_advisor.reset_advisor_rate_limits()
        r_g5_fin_pos = fin_cli.post(
            "/api/workbench/advisor/chat",
            params=sep_q,
            headers=hdrs,
            json={"message": "全公司现在应收欠款和费用怎么样？", "advisor_channel": "local"},
        )
        assert r_g5_fin_pos.status_code == 200
        assert "8,000.00" in json.dumps(r_g5_fin_pos.json(), ensure_ascii=False)


def test_zk1_18_isolated_rollback_and_degradation_drills(
    admin_engine, app_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ZK1-18 隔离环境五项回退与降级演练（不改动用户正式配置）。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-18-drill-link-secret-0000000000")
    pwd = f"Zk18Drill!{secrets.token_hex(4)}"
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    tag = uuid.uuid4().hex[:6]
    tid = f"t_zk18_drill_{tag}"
    tid_other = f"t_zk18_drill_oth_{tag}"
    repa = f"drill_repa_{tag}"
    repb = f"drill_repb_{tag}"

    with Session(admin_engine) as s, s.begin():
        from tests.zk1_fixtures import seed_s1_two_stores_two_months

        s1 = seed_s1_two_stores_two_months(s, tid)
        seed_s1_two_stores_two_months(s, tid_other)
        oth_only_cid = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'C-OTH-EXCLUSIVE-99', '远山独立超市', 'terminal')"
                    " RETURNING customer_id"
                ),
                {"t": tid_other},
            ).scalar_one()
        )
        s.execute(
            text(
                "UPDATE std_assignments SET rep_user_id = :na"
                " WHERE tenant_id = :t AND rep_user_id = 'rep-a'"
            ),
            {"na": repa, "t": tid},
        )
        s.execute(
            text(
                "UPDATE std_assignments SET rep_user_id = :nb"
                " WHERE tenant_id = :t AND rep_user_id = 'rep-b'"
            ),
            {"nb": repb, "t": tid},
        )
        ck_rows = (
            s.execute(
                text(
                    "SELECT customer_id, canonical_key FROM v_canonical_customers"
                    " WHERE tenant_id = :t"
                ),
                {"t": tid},
            )
            .mappings()
            .all()
        )
        ck_map = {int(r["customer_id"]): str(r["canonical_key"]) for r in ck_rows}
        sl_ck = ck_map[int(s1["songlin_id"])]
        oth_ck = str(
            s.execute(
                text(
                    "SELECT canonical_key FROM v_canonical_customers"
                    " WHERE tenant_id = :t AND customer_id = :cid"
                ),
                {"t": tid_other, "cid": oth_only_cid},
            ).scalar_one()
        )

        u_boss = create_user_account(
            s,
            tenant_id=tid,
            username=f"drill_boss_{tag}",
            display_name="演练老板",
            role="boss",
            password=pwd,
        )
        u_fin = create_user_account(
            s,
            tenant_id=tid,
            username=f"drill_fin_{tag}",
            display_name="演练财务",
            role="finance",
            password=pwd,
        )
        create_user_account(
            s,
            tenant_id=tid,
            username=repa,
            display_name="演练A线",
            role="sales",
            password=pwd,
        )
        u_repb = create_user_account(
            s,
            tenant_id=tid,
            username=repb,
            display_name="演练B线",
            role="sales",
            password=pwd,
        )

    hdrs = {"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: get_cockpit_build_hash()}
    sep_q = {"period_start": "2026-09-01", "period_end": "2026-10-01", "as_of_date": "2026-09-30"}
    app = create_app(config_dir=tmp_path)

    # ── 演练 1：禁用外部模型通道（cloud=False, byok=False, polish=False），本机可核查询 100% 可用
    remote_calls = 0

    class _TripwirePolish:
        def chat(self, *_a, **_kw) -> str:
            nonlocal remote_calls
            remote_calls += 1
            raise AssertionError("禁用外部模型通道时严禁调用 LLMGateway")

    monkeypatch.setattr(
        ai_advisor.LLMGateway,
        "from_settings",
        classmethod(lambda cls, **_kw: _TripwirePolish()),
    )

    with TestClient(app) as boss_c:
        assert (
            boss_c.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": u_boss.username, "password": pwd},
            ).status_code
            == 200
        )
        for q_msg, exp_token in (
            ("这段时间生意怎么样？", "900.00"),
            ("松林超市本月销售额为什么跌了？", "300.00"),
            ("这段时间赚了多少毛利？", "毛利"),
        ):
            ai_advisor.reset_advisor_rate_limits()
            r_d1 = boss_c.post(
                "/api/workbench/advisor/chat",
                params=sep_q,
                headers=hdrs,
                json={"message": q_msg, "advisor_channel": "local", "allow_llm_polish": False},
            )
            assert r_d1.status_code == 200
            assert r_d1.json()["engine_mode"] == "deterministic"
            assert exp_token in r_d1.json()["reply"]
        assert remote_calls == 0

    # ── 演练 2 & 3：停止新购后核对原任务（不丢已购结果、不重购）+ 权限变化后拒绝取回（403）
    cloud_advisor.ensure_local_ed25519_keypair(cloud_advisor._ed25519_key_path(tid, tmp_path))
    with rls_session(tid, u_boss.username, "boss", engine=app_engine) as s:
        s.execute(
            text(
                "INSERT INTO sys_cloud_advisor_config("
                "tenant_id, cloud_enabled, cloud_base_url, instance_id, principal_id, "
                "allowed_roles_json, per_user_daily_credit_cap, last_cloud_config_version, "
                "last_cloud_content_epoch, last_cloud_tariff_json, "
                "last_cloud_capabilities_json, byok_enabled, byok_provider, byok_base_url, "
                "byok_model, updated_by, updated_at"
                ") VALUES(:tid, TRUE, 'https://cloud.drill.invalid', 'inst_dr', 'pri_dr', "
                "  CAST(:roles AS jsonb), 500, 1, 'ep_dr', "
                "  CAST(:tjson AS jsonb), CAST(:cjson AS jsonb), FALSE, 'deepseek', "
                "  'https://api.deepseek.com', 'deepseek-chat', :u, now())"
            ),
            {
                "tid": tid,
                "u": u_boss.username,
                "roles": '["boss","admin","finance"]',
                "tjson": (
                    '{"standard":20,"expert":50,"economy":0,"per_user_daily_auto_standard_cap":100}'
                ),
                "cjson": '{"protocol_v2":true}',
            },
        )

    drill_jobs = 0
    drill_pubkeys: dict[str, str] = {}
    drill_envelopes: dict[str, dict[str, Any]] = {}
    orig_pinned = cloud_advisor._make_pinned_client

    def _drill_pinned(base_url: str, **kw):
        if "cloud.drill.invalid" in str(base_url):

            def _handler(req: httpx.Request) -> httpx.Response:
                nonlocal drill_jobs
                if req.method == "POST" and req.url.path.endswith("/advisor-chat/jobs"):
                    drill_jobs += 1
                    jid = f"cj_drill_{drill_jobs}"
                    pkt = json.loads(req.content.decode("utf-8"))
                    drill_pubkeys[jid] = pkt["client_x25519_pubkey_b64"]
                    return httpx.Response(
                        202, json={"job_id": jid, "status": "running", "poll_after_ms": 800}
                    )
                if req.method == "POST" and req.url.path.endswith("/ack"):
                    return httpx.Response(200, json={"ok": True})
                if req.method == "GET" and "/advisor-chat/jobs/" in req.url.path:
                    jid = req.url.path.rsplit("/", 1)[-1]
                    if jid not in drill_envelopes:
                        return httpx.Response(200, json={"status": "running", "poll_after_ms": 800})
                    return httpx.Response(
                        200,
                        json={
                            "status": "ready",
                            "actual_tier": "expert",
                            "credits_charged": 50,
                            "balance_credits": 850,
                            "envelope": drill_envelopes[jid],
                        },
                    )
                return httpx.Response(404, json={"detail": "unknown"})

            kw["http_client"] = httpx.Client(transport=httpx.MockTransport(_handler))
        return orig_pinned(base_url, **kw)

    monkeypatch.setattr(cloud_advisor, "_make_pinned_client", _drill_pinned)

    with TestClient(app) as boss_c, TestClient(app) as fin_c:
        assert (
            boss_c.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": u_boss.username, "password": pwd},
            ).status_code
            == 200
        )
        assert (
            fin_c.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": u_fin.username, "password": pwd},
            ).status_code
            == 200
        )

        # 老板提交 1 笔获准专家任务 cj_drill_1，财务提交 1 笔自动标准任务 cj_drill_2
        ai_advisor.reset_advisor_rate_limits()
        r_cta = boss_c.post(
            "/api/workbench/advisor/chat",
            params=sep_q,
            headers=hdrs,
            json={
                "message": "这段时间销售额相比上期为什么涨跌？原因是什么？",
                "advisor_channel": "auto",
                "allow_llm_polish": False,
            },
        )
        cta = r_cta.json()["cloud_cta"]
        r_boss_sub = boss_c.post(
            "/api/workbench/advisor/chat",
            params=sep_q,
            headers=hdrs,
            json={
                "message": "这段时间销售额相比上期为什么涨跌？原因是什么？",
                "intent": r_cta.json()["intent"],
                "advisor_channel": "auto",
                "trigger_source": "user_confirmed",
                "chosen_tier": "expert",
                "confirm_token": cta["expert_confirm_token"],
                "confirm_message_id": cta["confirm_message_id"],
                "expected_config_version": cta["expected_config_version"],
                "allow_llm_polish": False,
            },
        )
        boss_tok = r_boss_sub.json()["cloud_job_token"]
        assert boss_tok
        assert drill_jobs == 1

        ai_advisor.reset_advisor_rate_limits()
        r_fin_sub = fin_c.post(
            "/api/workbench/advisor/chat",
            params=sep_q,
            headers=hdrs,
            json={
                "message": "销售提升有什么建议？",
                "advisor_channel": "auto",
                "allow_llm_polish": False,
            },
        )
        fin_tok = r_fin_sub.json()["cloud_job_token"]
        assert fin_tok
        assert drill_jobs == 2

        # 演练 2：立即关闭 cloud_enabled（停止新购），同时撤销 finance 角色权限（演练 3）
        with rls_session(tid, u_boss.username, "boss", engine=app_engine) as s:
            cloud_advisor.save_cloud_advisor_settings(
                s,
                tenant_id=tid,
                actor_user_id=u_boss.username,
                cloud_enabled=False,
                allowed_roles=["boss", "admin"],
            )

        # 关闭新购后，再发深度分析或建议请求不再产生任何新任务或付费确认条
        ai_advisor.reset_advisor_rate_limits()
        r_after_stop = boss_c.post(
            "/api/workbench/advisor/chat",
            params=sep_q,
            headers=hdrs,
            json={
                "message": "这段时间销售额相比上期为什么涨跌？原因是什么？",
                "advisor_channel": "auto",
                "allow_llm_polish": False,
            },
        )
        assert r_after_stop.status_code == 200
        assert r_after_stop.json()["cloud_job_token"] is None
        assert r_after_stop.json()["cloud_cta"] is None
        assert drill_jobs == 2

        # 原已受理的老板任务 cj_drill_1 回包到达后仍可正常核对取回，不丢账且不重复提交
        drill_envelopes["cj_drill_1"] = _make_v2_envelope(
            client_pub_b64=drill_pubkeys["cj_drill_1"],
            cloud_job_id="cj_drill_1",
            principal_id="pri_dr",
            tier="expert",
            settled_credits=50,
            reply_obj={
                "headline": "重点门店销售波动需结合现场记录复核",
                "diagnosis_claims": [
                    {
                        "fact_slot": "F1",
                        "stated_direction": "down",
                        "statement": "净销售环比下降 {{F1}}。",
                    }
                ],
                "root_causes": [],
                "action_plan": [
                    {
                        "priority": "high",
                        "action": "跟进重点门店冷柜与补货",
                        "expected_effect": "稳定销量",
                    }
                ],
                "risk_warnings": [],
                "followups": [],
            },
        )
        r_boss_poll = boss_c.get(f"/api/workbench/advisor/cloud/jobs/{boss_tok}", headers=hdrs)
        assert r_boss_poll.status_code == 200
        assert r_boss_poll.json()["status"] == "ready"
        assert r_boss_poll.json()["credits_charged"] == 50
        assert drill_jobs == 2

        # 演练 3：财务岗位权限已被撤销 -> 取回旧任务立即返回 403，可恢复列表为空
        assert (
            fin_c.get(f"/api/workbench/advisor/cloud/jobs/{fin_tok}", headers=hdrs).status_code
            == 403
        )
        assert (
            fin_c.get("/api/workbench/advisor/cloud/jobs-recent", headers=hdrs).json()["items"]
            == []
        )

    # ── 演练 4：关闭/拦截错误明细入口（非法、跨线路或异租户 store_key 律回 403/404，绝不回退全盘）
    with TestClient(app) as repb_c, TestClient(app) as boss_c2:
        assert (
            repb_c.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": u_repb.username, "password": pwd},
            ).status_code
            == 200
        )
        assert (
            boss_c2.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": u_boss.username, "password": pwd},
            ).status_code
            == 200
        )
        # B 线尝试访问 A 线松林超市归因明细 -> 403/404
        r_cross_rep = repb_c.get(
            "/api/workbench/attribution",
            params={**sep_q, "store_key": sl_ck},
            headers=hdrs,
        )
        assert r_cross_rep.status_code in (403, 404)

        # 老板访问伪造 store_key 与异租户 store_key -> 403/404（绝不返回全公司 900.00）
        for bad_sk in ("cust:nonexistent_fake_999", oth_ck):
            r_bad_sk = boss_c2.get(
                "/api/workbench/attribution",
                params={**sep_q, "store_key": bad_sk},
                headers=hdrs,
            )
            assert r_bad_sk.status_code in (403, 404), bad_sk

    # ── 演练 5：全局零出网开启（SMB_ZERO_EGRESS=1）时，即使数据库开启云端与 BYOK 也零远端联系
    with rls_session(tid, u_boss.username, "boss", engine=app_engine) as s:
        s.execute(
            text(
                "UPDATE sys_cloud_advisor_config "
                "SET cloud_enabled = TRUE, byok_enabled = TRUE WHERE tenant_id = :t"
            ),
            {"t": tid},
        )
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")

    def _egress_tripwire(*_a, **_kw):
        raise AssertionError("SMB_ZERO_EGRESS=1 开启时严禁创建任何远端 HTTP 客户端")

    monkeypatch.setattr(cloud_advisor, "_make_pinned_client", _egress_tripwire)

    with TestClient(app) as ze_c:
        assert (
            ze_c.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": u_boss.username, "password": pwd},
            ).status_code
            == 200
        )
        for ch in ("auto", "cloud_standard", "cloud_expert", "byok", "local"):
            ai_advisor.reset_advisor_rate_limits()
            r_ze = ze_c.post(
                "/api/workbench/advisor/chat",
                params=sep_q,
                headers=hdrs,
                json={
                    "message": "这段时间销售额相比上期为什么涨跌？销售有什么建议？",
                    "advisor_channel": ch,
                    "allow_llm_polish": True,
                },
            )
            assert r_ze.status_code == 200, (ch, r_ze.text)
            assert r_ze.json()["engine_mode"] == "deterministic"
            assert r_ze.json()["cloud_job_token"] is None
        # 任务轮询在零出网锁下同样直接本地拦截（403），不发起任何远端轮询
        r_ze_poll = ze_c.get(f"/api/workbench/advisor/cloud/jobs/{boss_tok}", headers=hdrs)
        assert r_ze_poll.status_code == 403
    assert remote_calls == 0
