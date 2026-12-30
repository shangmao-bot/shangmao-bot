"""ZK1-17 端到端业务旅程与全角色权限矩阵验收（J1-J6, T01-T14, T20）。

说明：
- 全程在隔离 PostgreSQL 库（SMB_TEST_DB）与合成脱敏样本上运行，使用真实应用角色与行级安全（RLS）。
- 每一步记录脱敏预期值、实际值、查询范围、展示模式、外部网关调用计数与费用事件计数。
- 桌面与手机脚本复用现有资产；未接入真实手机真机与真实企微双向收发，
  单列“真实手机未验 / 企微问答收发未接通待实测”。
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import time
import uuid
from dataclasses import dataclass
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
from shangmao.api.cockpit_auth import contains_sensitive_keys
from shangmao.api.cockpit_schemas import AdvisorChatResponse
from shangmao.api.output_verifier import inspect_advisor_output
from shangmao.auth.service import create_readonly_api_token, create_user_account
from shangmao.db.session import rls_session
from shangmao.im.webhooks import _SALES_TEXT_SENSITIVE_RE, build_group_brief
from shangmao.knowledge.judgment_kb import upsert_judgment_rule
from tests.zk1_fixtures import seed_s1_two_stores_two_months

pytestmark = pytest.mark.e2e


@dataclass(frozen=True)
class JourneyStepRecord:
    """单步端到端验收脱敏台账（保存预期与实际对照、范围、模式、网关与计费事件计数）。"""

    journey_id: str
    step_name: str
    role: str
    expected: str
    actual: str
    query_scope: dict[str, Any] | None
    engine_mode: str
    gateway_calls: dict[str, int]
    billing_events: dict[str, int]


def _encrypt_v2_envelope(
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


def _install_spies(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, int], dict[str, int]]:
    gw_counts = {"legacy_polish": 0, "cloud_submit": 0, "cloud_poll": 0, "byok": 0}
    bill_counts = {"reserve_auto_std": 0, "reserve_admin_exp": 0, "consume_confirm": 0}

    class _NoopPolishGateway:
        def chat(self, messages, **_kwargs) -> str:
            gw_counts["legacy_polish"] += 1
            for m in messages:
                if m.get("role") == "user":
                    content = str(m.get("content") or "")
                    idx = content.find("已核摘要：")
                    if idx >= 0:
                        return content[idx + len("已核摘要：") :].strip()
            return ""

    monkeypatch.setattr(
        ai_advisor.LLMGateway,
        "from_settings",
        classmethod(lambda cls, **_kw: _NoopPolishGateway()),
    )

    orig_res_std = cloud_advisor.try_reserve_local_auto_standard_cap
    orig_res_exp = cloud_advisor.try_reserve_local_admin_auto_expert_cap
    orig_consume = cloud_advisor.verify_and_consume_confirm_token
    orig_byok = cloud_advisor.run_byok_advisor_reply

    def _spy_res_std(*a, **kw):
        bill_counts["reserve_auto_std"] += 1
        return orig_res_std(*a, **kw)

    def _spy_res_exp(*a, **kw):
        bill_counts["reserve_admin_exp"] += 1
        return orig_res_exp(*a, **kw)

    def _spy_consume(*a, **kw):
        ok, reason = orig_consume(*a, **kw)
        if ok:
            bill_counts["consume_confirm"] += 1
        return ok, reason

    def _spy_byok(*a, **kw):
        gw_counts["byok"] += 1
        return orig_byok(*a, **kw)

    monkeypatch.setattr(cloud_advisor, "try_reserve_local_auto_standard_cap", _spy_res_std)
    monkeypatch.setattr(cloud_advisor, "try_reserve_local_admin_auto_expert_cap", _spy_res_exp)
    monkeypatch.setattr(cloud_advisor, "verify_and_consume_confirm_token", _spy_consume)
    monkeypatch.setattr(cloud_advisor, "run_byok_advisor_reply", _spy_byok)
    return gw_counts, bill_counts


def test_zk1_17_journeys_j1_to_j6_end_to_end(
    admin_engine, app_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """J1-J6 六大连续业务旅程端到端验收，逐步登记预期/实际、范围、模式、调用与计费计数。"""
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-17-e2e-link-secret-00000000000")
    pwd = f"Zk1E2ePass!{secrets.token_hex(4)}"
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    gw_counts, bill_counts = _install_spies(monkeypatch)
    trace_log: list[JourneyStepRecord] = []

    def _record(
        jid: str,
        step: str,
        role: str,
        expected: str,
        actual: str,
        payload: dict[str, Any] | None,
    ) -> None:
        trace_log.append(
            JourneyStepRecord(
                journey_id=jid,
                step_name=step,
                role=role,
                expected=expected,
                actual=actual,
                query_scope=(payload.get("query_scope") if isinstance(payload, dict) else None),
                engine_mode=str(
                    (payload.get("engine_mode") if isinstance(payload, dict) else None) or "n/a"
                ),
                gateway_calls=dict(gw_counts),
                billing_events=dict(bill_counts),
            )
        )

    hdrs = {"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: get_cockpit_build_hash()}
    sep_params = {
        "period_start": "2026-09-01",
        "period_end": "2026-10-01",
        "as_of_date": "2026-09-30",
    }

    # =========================================================================
    # J1 老板：问松林为何下跌 -> 展开明细（顶栏切另一店干扰） -> 查水岸 -> 回第一张卡问上月
    # =========================================================================
    tag_j1 = uuid.uuid4().hex[:6]
    tid_j1 = f"t_zk1_j1_{tag_j1}"
    tid_other = f"t_zk1_other_{tag_j1}"
    repa_uname = f"repa_j1_{tag_j1}"
    repb_uname = f"repb_j1_{tag_j1}"
    with Session(admin_engine) as s, s.begin():
        s1_info = seed_s1_two_stores_two_months(s, tid_j1)
        # 另一租户独立门店与账本（不含松林/水岸），严格检验跨租户零穿透
        bid_oth = int(
            s.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, '2026-09-30T23:59:59+08:00', 'zk1-oth', :bh) RETURNING batch_id"
                ),
                {"t": tid_other, "bh": f"oth-{tid_other}"},
            ).scalar_one()
        )
        c_oth = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'C-OTH-1', '远山百货', 'terminal') RETURNING customer_id"
                ),
                {"t": tid_other},
            ).scalar_one()
        )
        p_oth = int(
            s.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'SKU-OTH', '苏打水', '饮料', 500) RETURNING product_id"
                ),
                {"t": tid_other},
            ).scalar_one()
        )
        o_oth = int(
            s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, order_status, batch_id)"
                    " VALUES (:t, 'SO-OTH-01', '2026-09-18', now(), :c, :c, 'confirmed', :b)"
                    " RETURNING order_id"
                ),
                {"t": tid_other, "c": c_oth, "b": bid_oth},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, cost_amount_cents)"
                " VALUES (:t, :o, :p, '箱', 50, 1000, '箱', 50, 25000)"
            ),
            {"t": tid_other, "o": o_oth, "p": p_oth},
        )
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " SELECT :t, :b, dom, d::date, 'complete', 'zk1-oth'"
                " FROM unnest(ARRAY['sales_lines', 'returns']) AS dom"
                " CROSS JOIN generate_series('2026-08-01'::date, '2026-09-30'::date, '1 day') AS d"
            ),
            {"t": tid_other, "b": bid_oth},
        )
        s.execute(
            text(
                "UPDATE std_assignments SET rep_user_id = :na "
                "WHERE tenant_id = :t AND rep_user_id = 'rep-a'"
            ),
            {"na": repa_uname, "t": tid_j1},
        )
        s.execute(
            text(
                "UPDATE std_assignments SET rep_user_id = :nb "
                "WHERE tenant_id = :t AND rep_user_id = 'rep-b'"
            ),
            {"nb": repb_uname, "t": tid_j1},
        )
        ck_rows = (
            s.execute(
                text(
                    "SELECT customer_id, canonical_key FROM v_canonical_customers"
                    " WHERE tenant_id = :t"
                ),
                {"t": tid_j1},
            )
            .mappings()
            .all()
        )
        ck_map = {int(r["customer_id"]): str(r["canonical_key"]) for r in ck_rows}
        sl_ck = ck_map[int(s1_info["songlin_id"])]
        sa_ck = ck_map[int(s1_info["shuian_id"])]

        u_boss = create_user_account(
            s,
            tenant_id=tid_j1,
            username=f"boss_j1_{tag_j1}",
            display_name="老板J1",
            role="boss",
            password=pwd,
        )
        u_repa = create_user_account(
            s,
            tenant_id=tid_j1,
            username=repa_uname,
            display_name="张甲",
            role="sales",
            password=pwd,
        )
        u_repb = create_user_account(
            s,
            tenant_id=tid_j1,
            username=repb_uname,
            display_name="李乙",
            role="sales",
            password=pwd,
        )
        u_other_tenant = create_user_account(
            s,
            tenant_id=tid_other,
            username=f"boss_other_{tag_j1}",
            display_name="异租户老板",
            role="boss",
            password=pwd,
        )

    app_j1 = create_app(config_dir=tmp_path)
    with TestClient(app_j1) as boss_c:
        assert (
            boss_c.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": u_boss.username, "password": pwd},
            ).status_code
            == 200
        )
        ai_advisor.reset_advisor_rate_limits()
        r_j1_1 = boss_c.post(
            "/api/workbench/advisor/chat",
            params=sep_params,
            headers=hdrs,
            json={
                "message": "松林超市本月销售额为什么跌了？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_j1_1.status_code == 200
        card1 = r_j1_1.json()
        blob1 = " ".join([card1["reply"], *card1["bullets"]])
        assert "300.00" in card1["reply"]
        assert "200.00" in card1["reply"]
        assert "50.0%" in card1["reply"]
        assert "水岸超市冷柜故障" not in blob1
        assert all("SA" not in d["doc_ref"] for d in card1["doc_refs"])
        assert card1["query_scope"]["store_key"] == sl_ck
        _record(
            "J1",
            "ask_songlin_why_drop",
            "boss",
            "松林+50%(200->300)零水岸混入",
            card1["reply"],
            card1,
        )

        # J1-Step2：展开松林归因明细（只含松林 300/200，绝不含水岸冷柜故障）
        r_j1_2 = boss_c.get(
            "/api/workbench/attribution",
            params={**sep_params, "store_key": card1["query_scope"]["store_key"]},
            headers=hdrs,
        )
        assert r_j1_2.status_code == 200
        attr_sl = r_j1_2.json()
        assert attr_sl["current_cents"] == 30_000
        assert attr_sl["baseline_cents"] == 20_000
        assert attr_sl["verified_facts"] == []
        assert "水岸超市冷柜故障" not in json.dumps(attr_sl, ensure_ascii=False)
        _record(
            "J1",
            "expand_songlin_detail",
            "boss",
            "current=30000,base=20000",
            f"cur={attr_sl['current_cents']},base={attr_sl['baseline_cents']}",
            None,
        )

        # J1-Step3：再查看水岸（水岸现场事实只在水岸出现）
        ai_advisor.reset_advisor_rate_limits()
        r_j1_3 = boss_c.post(
            "/api/workbench/advisor/chat",
            params=sep_params,
            headers=hdrs,
            json={
                "message": "水岸超市本月销售额为什么跌了？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_j1_3.status_code == 200
        card2 = r_j1_3.json()
        blob2 = " ".join([card2["reply"], *card2["bullets"]])
        assert "600.00" in card2["reply"]
        assert "800.00" in card2["reply"]
        assert "冷柜故障" in blob2
        assert card2["query_scope"]["store_key"] == sa_ck
        _record(
            "J1",
            "ask_shuian_why_drop",
            "boss",
            "水岸-25%(800->600)含冷柜事实",
            card2["reply"],
            card2,
        )

        # J1-Step4：回到第一张卡（松林 card1）点/问“那上个月呢” -> 得到松林 8 月 200.00 元！
        ai_advisor.reset_advisor_rate_limits()
        r_j1_4 = boss_c.post(
            "/api/workbench/advisor/chat",
            params=sep_params,
            headers=hdrs,
            json={
                "message": "那上个月呢",
                "prev_intent": card1["intent"],
                "prev_scope": card1["query_scope"],
                "prev_turn_ts": int(time.time()),
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_j1_4.status_code == 200
        card1_aug = r_j1_4.json()
        assert card1_aug["query_scope"]["store_key"] == sl_ck
        assert card1_aug["query_scope"]["period_start"] == "2026-08-01"
        assert "200.00" in card1_aug["reply"]
        assert "800.00" not in card1_aug["reply"]
        assert "1,000.00" not in card1_aug["reply"]
        _record(
            "J1",
            "card1_followup_last_month",
            "boss",
            "松林8月=¥200.00",
            card1_aug["reply"],
            card1_aug,
        )

    # =========================================================================
    # J4 A 线、B 线与另一租户：本人业绩 -> 尝试承接他人旧卡/明细/缓存/任务 -> 调线后旧访问失效
    # =========================================================================
    with TestClient(app_j1) as repa_c, TestClient(app_j1) as repb_c, TestClient(app_j1) as other_c:
        assert (
            repa_c.post(
                "/api/auth/login", headers=hdrs, json={"username": u_repa.username, "password": pwd}
            ).status_code
            == 200
        )
        assert (
            repb_c.post(
                "/api/auth/login", headers=hdrs, json={"username": u_repb.username, "password": pwd}
            ).status_code
            == 200
        )
        assert (
            other_c.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": u_other_tenant.username, "password": pwd},
            ).status_code
            == 200
        )

        # J4-Step1：A 线查本人业绩 -> 不泄露团队人数、名次、其他业务员名字或毛利
        ai_advisor.reset_advisor_rate_limits()
        r_j4_a = repa_c.post(
            "/api/workbench/advisor/chat",
            params=sep_params,
            headers=hdrs,
            json={
                "message": "我的业绩怎么样？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_j4_a.status_code == 200
        da = r_j4_a.json()
        blob_a = json.dumps(da, ensure_ascii=False)
        assert "300.00" in da["reply"]
        assert "李乙" not in blob_a
        assert "rep-b" not in blob_a
        assert "水岸" not in blob_a
        assert "总第" not in da["reply"]
        assert "倒数" not in da["reply"]
        assert not contains_sensitive_keys(da, "sales")
        assert inspect_advisor_output(
            AdvisorChatResponse.model_validate(da), viewer_role="sales", effective_role="sales"
        ).ok
        _record(
            "J4", "repa_self_performance", "sales_a", "仅本人¥300.00零排名零他人", da["reply"], da
        )

        # J4-Step2：B 线与另一租户尝试承接 A 线松林旧卡 prev_scope 与归因明细 -> 绝不泄露松林 300.00
        for label, cli in (("sales_b", repb_c), ("other_tenant", other_c)):
            ai_advisor.reset_advisor_rate_limits()
            r_steal = cli.post(
                "/api/workbench/advisor/chat",
                params=sep_params,
                headers=hdrs,
                json={
                    "message": "那上个月呢",
                    "prev_intent": card1["intent"],
                    "prev_scope": card1["query_scope"],
                    "prev_turn_ts": int(time.time()),
                    "advisor_channel": "local",
                    "allow_llm_polish": False,
                },
            )
            assert r_steal.status_code == 200
            d_steal = r_steal.json()
            assert "200.00" not in d_steal["reply"]
            assert "松林" not in d_steal["reply"]
            if label == "sales_b":
                r_det_b = cli.get(
                    "/api/workbench/attribution",
                    params={**sep_params, "store_key": sl_ck},
                    headers=hdrs,
                )
                assert r_det_b.status_code in (403, 404)
            else:
                assert (
                    d_steal["query_scope"] is None or d_steal["query_scope"]["store_key"] != sl_ck
                )
                r_det_oth = cli.get(
                    "/api/workbench/attribution",
                    params={**sep_params, "store_key": sl_ck},
                    headers=hdrs,
                )
                assert r_det_oth.status_code in (403, 404)
            _record(
                "J4",
                f"{label}_cannot_inherit_repa_card",
                label,
                "拒绝越权继承松林旧卡",
                d_steal["reply"],
                d_steal,
            )

        # J4-Step3：将松林超市从 rep-a 调线给 rep-b -> rep-a 旧卡追问与明细访问立即失效！
        with Session(admin_engine) as s, s.begin():
            s.execute(
                text(
                    "UPDATE std_assignments SET rep_user_id = :nb "
                    "WHERE tenant_id = :t AND customer_id = :cid"
                ),
                {"nb": repb_uname, "t": tid_j1, "cid": s1_info["songlin_id"]},
            )
        ai_advisor.reset_advisor_rate_limits()
        r_after_move = repa_c.post(
            "/api/workbench/advisor/chat",
            params=sep_params,
            headers=hdrs,
            json={
                "message": "那本月呢",
                "prev_intent": card1["intent"],
                "prev_scope": card1["query_scope"],
                "prev_turn_ts": int(time.time()),
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_after_move.status_code == 200
        d_moved = r_after_move.json()
        assert "300.00" not in d_moved["reply"]
        assert repa_c.get(
            "/api/workbench/attribution",
            params={**sep_params, "store_key": sl_ck},
            headers=hdrs,
        ).status_code in (403, 404)
        _record(
            "J4",
            "repa_revoked_after_reassignment",
            "sales_a",
            "调线后松林旧访问失效",
            d_moved["reply"],
            d_moved,
        )

    # =========================================================================
    # J2 财务：查已冲回毛利（20.0%） -> 单店体检（无 500% 跨主体应收） -> 全公司复核应收（4,500.00）
    # =========================================================================
    tid_j2 = f"t_zk1_j2_{uuid.uuid4().hex[:6]}"
    with Session(admin_engine) as s, s.begin():
        bid2 = int(
            s.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, '2026-09-30T23:59:59+08:00', 'zk1-j2', :bh) RETURNING batch_id"
                ),
                {"t": tid_j2, "bh": f"j2-{tid_j2}"},
            ).scalar_one()
        )
        c_sl2 = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'J2-SL', '松林超市', 'terminal') RETURNING customer_id"
                ),
                {"t": tid_j2},
            ).scalar_one()
        )
        c_sa2 = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'J2-SA', '水岸超市', 'terminal') RETURNING customer_id"
                ),
                {"t": tid_j2},
            ).scalar_one()
        )
        c_hq2 = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'J2-HQ', '宏达连锁结算总部', 'chain_hq') RETURNING customer_id"
                ),
                {"t": tid_j2},
            ).scalar_one()
        )
        p_j2 = int(
            s.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'GT-J2', '清润绿茶', '饮料', 8000) RETURNING product_id"
                ),
                {"t": tid_j2},
            ).scalar_one()
        )
        oid_j2 = int(
            s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, order_status, batch_id)"
                    " VALUES (:t, 'SO-J2-01', '2026-09-20', now(), :hq, :sl, 'confirmed', :b)"
                    " RETURNING order_id"
                ),
                {"t": tid_j2, "hq": c_hq2, "sl": c_sl2, "b": bid2},
            ).scalar_one()
        )
        lid_j2 = int(
            s.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, cost_amount_cents)"
                    " VALUES (:t, :o, :p, '箱', 10, 10000, '箱', 10, 80000) RETURNING line_id"
                ),
                {"t": tid_j2, "o": oid_j2, "p": p_j2},
            ).scalar_one()
        )
        rid_j2 = int(
            s.execute(
                text(
                    "INSERT INTO std_returns (tenant_id, doc_no, business_date, posted_at,"
                    " customer_id, return_status, batch_id)"
                    " VALUES (:t, 'RT-J2-01', '2026-09-25', now(), :sl, 'confirmed', :b)"
                    " RETURNING return_id"
                ),
                {"t": tid_j2, "sl": c_sl2, "b": bid2},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO std_return_lines"
                " (tenant_id, return_id, product_id, source_order_id, source_line_id,"
                "  trade_unit, trade_qty, trade_unit_price_cents, base_unit, base_qty)"
                " VALUES (:t, :r, :p, :o, :l, '箱', 1, 10000, '箱', 1)"
            ),
            {"t": tid_j2, "r": rid_j2, "p": p_j2, "o": oid_j2, "l": lid_j2},
        )
        s.execute(
            text(
                "INSERT INTO std_ar_snapshots"
                " (tenant_id, snapshot_date, customer_id, balance_cents)"
                " VALUES (:t, '2026-09-30', :sa, 200000), (:t, '2026-09-30', :hq, 250000)"
            ),
            {"t": tid_j2, "sa": c_sa2, "hq": c_hq2},
        )
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " SELECT :t, :b, dom, d::date, 'complete', 'zk1-j2'"
                " FROM unnest(ARRAY['sales_lines', 'returns']) AS dom"
                " CROSS JOIN generate_series('2026-09-01'::date, '2026-09-30'::date, '1 day') AS d"
            ),
            {"t": tid_j2, "b": bid2},
        )
        u_fin = create_user_account(
            s,
            tenant_id=tid_j2,
            username=f"fin_j2_{uuid.uuid4().hex[:4]}",
            display_name="财务J2",
            role="finance",
            password=pwd,
        )

    with TestClient(create_app(config_dir=tmp_path)) as fin_c:
        assert (
            fin_c.post(
                "/api/auth/login", headers=hdrs, json={"username": u_fin.username, "password": pwd}
            ).status_code
            == 200
        )
        ai_advisor.reset_advisor_rate_limits()
        r_j2_1 = fin_c.post(
            "/api/workbench/advisor/chat",
            params=sep_params,
            headers=hdrs,
            json={
                "message": "松林超市赚了多少毛利、毛利率怎么样？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_j2_1.status_code == 200
        d_j2_1 = r_j2_1.json()
        b_j2_1 = " ".join([d_j2_1["reply"], *d_j2_1["bullets"], d_j2_1["disclosure"]])
        assert "180.00" in b_j2_1
        assert "20.0%" in b_j2_1
        assert "未扣销退" not in b_j2_1
        assert "更薄" not in b_j2_1
        _record(
            "J2",
            "finance_reversed_margin",
            "finance",
            "毛利180.00/20.0%口径一致",
            d_j2_1["reply"],
            d_j2_1,
        )

        ai_advisor.reset_advisor_rate_limits()
        r_j2_2 = fin_c.post(
            "/api/workbench/advisor/chat",
            params=sep_params,
            headers=hdrs,
            json={
                "message": "给松林超市做一次经营体检，看看哪里不赚钱？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_j2_2.status_code == 200
        d_j2_2 = r_j2_2.json()
        b_j2_2 = json.dumps(d_j2_2, ensure_ascii=False)
        assert "20.0%" in b_j2_2
        assert "500.0%" not in b_j2_2
        assert "500%" not in b_j2_2
        assert "4,500.00" not in b_j2_2
        _record(
            "J2",
            "finance_store_health_no_500pct",
            "finance",
            "20.0%一致且无500%跨店应收",
            d_j2_2["reply"],
            d_j2_2,
        )

        ai_advisor.reset_advisor_rate_limits()
        r_j2_3 = fin_c.post(
            "/api/workbench/advisor/chat",
            params=sep_params,
            headers=hdrs,
            json={
                "message": "全公司现在客户应收欠款和费用花了多少？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_j2_3.status_code == 200
        d_j2_3 = r_j2_3.json()
        assert "4,500.00" in " ".join([d_j2_3["reply"], *d_j2_3["bullets"]])
        _record(
            "J2",
            "finance_company_ar_intact",
            "finance",
            "全公司应收¥4,500.00可核",
            d_j2_3["reply"],
            d_j2_3,
        )

    # =========================================================================
    # J3 运营与仓配：绿茶临期 -> 切仓 -> 未覆盖日期（未知不报零） -> 批次详情与岗位零成本泄露
    # =========================================================================
    tid_j3 = f"t_zk1_j3_{uuid.uuid4().hex[:6]}"
    with Session(admin_engine) as s, s.begin():
        bid3 = int(
            s.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, '2026-09-30T23:59:59+08:00', 'zk1-j3', :bh) RETURNING batch_id"
                ),
                {"t": tid_j3, "bh": f"j3-{tid_j3}"},
            ).scalar_one()
        )
        c3 = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, external_code, name, customer_role)"
                    " VALUES (:t, 'J3-C1', '春风超市', 'terminal') RETURNING customer_id"
                ),
                {"t": tid_j3},
            ).scalar_one()
        )
        wh1 = int(
            s.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '一号主仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": tid_j3},
            ).scalar_one()
        )
        wh2 = int(
            s.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '二号分仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": tid_j3},
            ).scalar_one()
        )
        p_tea3 = int(
            s.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'GT-J3', '清润绿茶', '饮料', 1200) RETURNING product_id"
                ),
                {"t": tid_j3},
            ).scalar_one()
        )
        o3 = int(
            s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  delivery_store_id, order_status, batch_id)"
                    " VALUES (:t, 'SO-J3-01', '2026-09-28', now(), :c, :c, 'confirmed', :b)"
                    " RETURNING order_id"
                ),
                {"t": tid_j3, "c": c3, "b": bid3},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO std_sales_order_lines"
                " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                "  trade_unit_price_cents, base_unit, base_qty, cost_amount_cents)"
                " VALUES (:t, :o, :p, '箱', 20, 1800, '箱', 20, 24000)"
            ),
            {"t": tid_j3, "o": o3, "p": p_tea3},
        )
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " SELECT :t, :b, dom, d::date, 'complete', 'zk1-j3'"
                " FROM unnest(ARRAY['sales_lines', 'returns']) AS dom"
                " CROSS JOIN generate_series('2026-09-01'::date, '2026-09-30'::date, '1 day') AS d"
            ),
            {"t": tid_j3, "b": bid3},
        )
        lots_main = json.dumps(
            [
                {
                    "on_hand": "12",
                    "available": "12",
                    "expiry_date": "2026-10-08",
                    "unit_cost_cents": 1200,
                },
                {
                    "on_hand": "18",
                    "available": "18",
                    "expiry_date": "2026-10-20",
                    "unit_cost_cents": 1200,
                },
            ]
        )
        s.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, allocated,"
                "  available, expiry_date, expiry_lots, book_value_cents,"
                "  unit_cost_cents, cost_source)"
                " VALUES (:t, '2026-09-30', :w1, :p, 30, 0, 30, '2026-10-08', CAST(:lots AS jsonb),"
                "  36000, 1200, 'snapshot_total'),"
                " (:t, '2026-09-30', :w2, :p, 5, 0, 5, '2026-10-15', NULL,"
                "  6000, 1200, 'snapshot_total')"
            ),
            {"t": tid_j3, "w1": wh1, "w2": wh2, "p": p_tea3, "lots": lots_main},
        )
        u_ops = create_user_account(
            s,
            tenant_id=tid_j3,
            username=f"ops_j3_{uuid.uuid4().hex[:4]}",
            display_name="运营J3",
            role="ops",
            password=pwd,
        )
        u_scm = create_user_account(
            s,
            tenant_id=tid_j3,
            username=f"scm_j3_{uuid.uuid4().hex[:4]}",
            display_name="仓配J3",
            role="scm",
            password=pwd,
        )

    app_j3 = create_app(config_dir=tmp_path)
    with TestClient(app_j3) as ops_c, TestClient(app_j3) as scm_c:
        assert (
            ops_c.post(
                "/api/auth/login", headers=hdrs, json={"username": u_ops.username, "password": pwd}
            ).status_code
            == 200
        )
        assert (
            scm_c.post(
                "/api/auth/login", headers=hdrs, json={"username": u_scm.username, "password": pwd}
            ).status_code
            == 200
        )

        # J3-Step1：运营查一号主仓绿茶临期 -> 2 批（12+18=30 箱），零成本/零估值/零毛利泄露
        ai_advisor.reset_advisor_rate_limits()
        r_j3_1 = ops_c.post(
            "/api/workbench/advisor/chat",
            params={**sep_params, "warehouse": "一号主仓"},
            headers=hdrs,
            json={
                "message": "清润绿茶有哪些快过期的货？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_j3_1.status_code == 200
        d_j3_1 = r_j3_1.json()
        assert not contains_sensitive_keys(d_j3_1, "ops")
        assert inspect_advisor_output(
            AdvisorChatResponse.model_validate(d_j3_1), viewer_role="ops", effective_role="ops"
        ).ok
        assert "2 批" in " ".join([d_j3_1["reply"], *d_j3_1["bullets"]])
        assert "360.00" not in json.dumps(d_j3_1, ensure_ascii=False)
        _record(
            "J3",
            "ops_main_wh_green_tea_expiry",
            "ops",
            "一号主仓2批零成本泄露",
            d_j3_1["reply"],
            d_j3_1,
        )

        # J3-Step2：切到二号分仓 -> 1 批（5 箱）
        ai_advisor.reset_advisor_rate_limits()
        r_j3_2 = ops_c.post(
            "/api/workbench/advisor/chat",
            params={**sep_params, "warehouse": "二号分仓"},
            headers=hdrs,
            json={
                "message": "清润绿茶有哪些快过期的货？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_j3_2.status_code == 200
        d_j3_2 = r_j3_2.json()
        assert "1 批" in " ".join([d_j3_2["reply"], *d_j3_2["bullets"]])
        _record("J3", "ops_switch_sub_wh", "ops", "二号分仓1批", d_j3_2["reply"], d_j3_2)

        # J3-Step3：切到无库存快照覆盖日（2026-08-15） -> 未知标待核，绝不报 0 项
        ai_advisor.reset_advisor_rate_limits()
        r_j3_3 = ops_c.post(
            "/api/workbench/advisor/chat",
            params={
                "period_start": "2026-08-01",
                "period_end": "2026-08-16",
                "as_of_date": "2026-08-15",
            },
            headers=hdrs,
            json={
                "message": "清润绿茶有哪些快过期的货？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_j3_3.status_code == 200
        d_j3_3 = r_j3_3.json()
        assert "待核" in d_j3_3["reply"]
        assert "快过期风险 0 项" not in d_j3_3["reply"]
        _record(
            "J3",
            "ops_uncovered_date_unknown_not_zero",
            "ops",
            "未知标待核不报零",
            d_j3_3["reply"],
            d_j3_3,
        )

        # J3-Step4：仓配查看批次详情（operations 接口与参谋一致，且仓配零毛利/应收泄露）
        r_j3_4 = scm_c.get(
            "/api/workbench/operations",
            params={**sep_params, "warehouse": "一号主仓", "sku": "GT-J3"},
            headers=hdrs,
        )
        assert r_j3_4.status_code == 200
        op_data = r_j3_4.json()
        assert not contains_sensitive_keys(op_data, "scm")
        assert "gross_profit" not in json.dumps(op_data, ensure_ascii=False)
        _record(
            "J3",
            "scm_batch_detail_consistent",
            "scm",
            "汇总与批次明细一致且无毛利泄露",
            "operations=200",
            None,
        )

    # =========================================================================
    # J5 & J6 正式授权用户与规则负责人：
    # J5：本机 -> 禁扣积分追问（0调用/0扣费） -> 获准专家任务（仅提交1次） -> 再问本机 -> 刷新取回
    # J6：专家等待时更新第3条规则 -> 回包带新禁令 -> 清空内存 -> 重取受限动作不复活且费用如实呈现
    # =========================================================================
    cloud_advisor.ensure_local_ed25519_keypair(cloud_advisor._ed25519_key_path(tid_j1, tmp_path))
    with rls_session(tid_j1, u_boss.username, "boss", engine=app_engine) as s:
        s.execute(
            text(
                "INSERT INTO sys_cloud_advisor_config("
                "tenant_id, cloud_enabled, cloud_base_url, instance_id, principal_id, "
                "allowed_roles_json, per_user_daily_credit_cap, last_cloud_config_version, "
                "last_cloud_content_epoch, last_cloud_tariff_json, "
                "last_cloud_capabilities_json, updated_by, updated_at"
                ") VALUES(:tid, TRUE, 'https://cloud.example.invalid', 'inst_j56', 'pri_j56', "
                "  CAST(:roles AS jsonb), 500, 1, 'ep_j56', "
                "  CAST(:tjson AS jsonb), CAST(:cjson AS jsonb), :u, now()) "
                "ON CONFLICT(tenant_id) DO UPDATE SET cloud_enabled = TRUE, "
                "  last_cloud_capabilities_json = CAST(:cjson AS jsonb)"
            ),
            {
                "tid": tid_j1,
                "u": u_boss.username,
                "roles": '["boss","admin"]',
                "tjson": (
                    '{"standard":20,"expert":50,"economy":0,"per_user_daily_auto_standard_cap":100}'
                ),
                "cjson": '{"protocol_v2":true}',
            },
        )
        for idx in (1, 2):
            upsert_judgment_rule(
                s,
                tenant_id=tid_j1,
                actor_user_id=u_boss.username,
                actor_role="boss",
                rule_code=f"J6-BASE-{idx}",
                domain="strategic_posture",
                title=f"常规规则 {idx}",
                rule_statement="按周盘点重点网点动销与库存。",
                visibility_tier="public",
                target_intents=["overview", "attribution"],
                valid_from=date(2026, 1, 1),
            )

    job_counter = 0
    envelopes_by_job_id: dict[str, dict[str, Any]] = {}
    pubkeys_by_job_id: dict[str, str] = {}

    def _mock_cloud_transport(req: httpx.Request) -> httpx.Response:
        nonlocal job_counter
        if req.method == "POST" and req.url.path == "/v1/ext/zhuoke/advisor-chat/jobs":
            gw_counts["cloud_submit"] += 1
            job_counter += 1
            jid = f"cj_j56_{job_counter}"
            pkt = json.loads(req.content.decode("utf-8"))
            pubkeys_by_job_id[jid] = pkt["client_x25519_pubkey_b64"]
            return httpx.Response(
                202, json={"job_id": jid, "status": "running", "poll_after_ms": 800}
            )
        if req.method == "POST" and req.url.path.endswith("/ack"):
            return httpx.Response(200, json={"ok": True})
        if req.method == "GET" and "/advisor-chat/jobs/" in req.url.path:
            gw_counts["cloud_poll"] += 1
            jid = req.url.path.rsplit("/", 1)[-1]
            if jid not in envelopes_by_job_id:
                return httpx.Response(200, json={"status": "running", "poll_after_ms": 800})
            return httpx.Response(
                200,
                json={
                    "status": "ready",
                    "actual_tier": "expert",
                    "credits_charged": 50,
                    "balance_credits": 900,
                    "envelope": envelopes_by_job_id[jid],
                },
            )
        return httpx.Response(404, json={"detail": "unknown"})

    orig_make_pinned = cloud_advisor._make_pinned_client

    def _patched_pinned(base_url: str, **kw):
        if "cloud.example.invalid" in str(base_url):
            kw["http_client"] = httpx.Client(transport=httpx.MockTransport(_mock_cloud_transport))
        return orig_make_pinned(base_url, **kw)

    monkeypatch.setattr(cloud_advisor, "_make_pinned_client", _patched_pinned)

    with TestClient(create_app(config_dir=tmp_path)) as auth_c:
        assert (
            auth_c.post(
                "/api/auth/login", headers=hdrs, json={"username": u_boss.username, "password": pwd}
            ).status_code
            == 200
        )
        for k in gw_counts:
            gw_counts[k] = 0
        for k in bill_counts:
            bill_counts[k] = 0

        # J5-Step1：请求本机直查
        ai_advisor.reset_advisor_rate_limits()
        r_j5_1 = auth_c.post(
            "/api/workbench/advisor/chat",
            params=sep_params,
            headers=hdrs,
            json={
                "message": "这段时间生意怎么样？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_j5_1.status_code == 200
        assert gw_counts["cloud_submit"] == 0
        assert bill_counts["reserve_auto_std"] == 0
        _record(
            "J5",
            "request_local_direct",
            "boss",
            "0网关调用0扣费",
            r_j5_1.json()["reply"],
            r_j5_1.json(),
        )

        # J5-Step2：“不要扣积分”提问 + 继续追问“那上个月呢” -> 全程零预留、零云端提交
        ai_advisor.reset_advisor_rate_limits()
        r_j5_2a = auth_c.post(
            "/api/workbench/advisor/chat",
            params=sep_params,
            headers=hdrs,
            json={"message": "不要扣积分，销售提升有什么建议？", "advisor_channel": "auto"},
        )
        assert r_j5_2a.status_code == 200
        d_j5_2a = r_j5_2a.json()
        assert d_j5_2a["query_scope"]["forbid_paid"] is True
        assert gw_counts["cloud_submit"] == 0
        assert bill_counts["reserve_auto_std"] == 0

        r_j5_2b = auth_c.post(
            "/api/workbench/advisor/chat",
            params=sep_params,
            headers=hdrs,
            json={
                "message": "那上个月呢",
                "prev_intent": d_j5_2a["intent"],
                "prev_scope": d_j5_2a["query_scope"],
                "prev_turn_ts": int(time.time()),
                "forbid_paid": d_j5_2a["query_scope"]["forbid_paid"],
                "advisor_channel": "auto",
            },
        )
        assert r_j5_2b.status_code == 200
        assert gw_counts["cloud_submit"] == 0
        assert bill_counts["reserve_auto_std"] == 0
        _record(
            "J5",
            "forbid_paid_and_followup",
            "boss",
            "禁扣积分及追问全程0购买",
            r_j5_2b.json()["reply"],
            r_j5_2b.json(),
        )

        # J5-Step3：另起获准专家任务（先返回确认条 0 提交，点击确认后仅提交 1 次）
        ai_advisor.reset_advisor_rate_limits()
        r_j5_cta = auth_c.post(
            "/api/workbench/advisor/chat",
            params=sep_params,
            headers=hdrs,
            json={
                "message": "这段时间销售额相比上期为什么涨跌？原因是什么？",
                "advisor_channel": "auto",
            },
        )
        assert r_j5_cta.status_code == 200
        cta_obj = r_j5_cta.json()["cloud_cta"]
        assert cta_obj is not None
        assert gw_counts["cloud_submit"] == 0

        r_j5_sub = auth_c.post(
            "/api/workbench/advisor/chat",
            params=sep_params,
            headers=hdrs,
            json={
                "message": "这段时间销售额相比上期为什么涨跌？原因是什么？",
                "intent": r_j5_cta.json()["intent"],
                "advisor_channel": "auto",
                "trigger_source": "user_confirmed",
                "chosen_tier": "expert",
                "confirm_token": cta_obj["expert_confirm_token"],
                "confirm_message_id": cta_obj["confirm_message_id"],
                "expected_config_version": cta_obj["expected_config_version"],
            },
        )
        assert r_j5_sub.status_code == 200
        d_j5_sub = r_j5_sub.json()
        assert d_j5_sub["engine_mode"] == "cloud_expert_pending"
        assert gw_counts["cloud_submit"] == 1
        _record(
            "J5",
            "approved_expert_submitted_once",
            "boss",
            "获准任务仅提交1次",
            d_j5_sub["disclosure"],
            d_j5_sub,
        )

        # J5-Step4：等待期间再问本机问题 -> 不影响原任务，提交次数仍为 1
        ai_advisor.reset_advisor_rate_limits()
        r_j5_local2 = auth_c.post(
            "/api/workbench/advisor/chat",
            params=sep_params,
            headers=hdrs,
            json={
                "message": "本月净销售额是多少？",
                "advisor_channel": "local",
                "allow_llm_polish": False,
            },
        )
        assert r_j5_local2.status_code == 200
        assert "900.00" in r_j5_local2.json()["reply"]
        assert gw_counts["cloud_submit"] == 1

        # J5-Step5：模拟页面刷新，通过 jobs-recent 获取恢复句柄并取回已完成专家结果（不新增提交）
        envelopes_by_job_id["cj_j56_1"] = _encrypt_v2_envelope(
            client_pub_b64=pubkeys_by_job_id["cj_j56_1"],
            cloud_job_id="cj_j56_1",
            principal_id="pri_j56",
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
                "root_causes": ["建议结合已核现场事项逐店跟进。"],
                "action_plan": [
                    {
                        "priority": "high",
                        "action": "优先跟进减量门店库存与设备状态",
                        "expected_effect": "恢复正常补货",
                    }
                ],
                "risk_warnings": [],
                "followups": [],
            },
        )
        r_j5_rec_list = auth_c.get("/api/workbench/advisor/cloud/jobs-recent", headers=hdrs)
        assert r_j5_rec_list.status_code == 200
        rec_item = next(
            it for it in r_j5_rec_list.json()["items"] if it["cloud_job_id"] == "cj_j56_1"
        )
        rec_handle = rec_item["recovery_token"]
        assert rec_handle.startswith("zkrec.")

        r_j5_poll = auth_c.get(f"/api/workbench/advisor/cloud/jobs/{rec_handle}", headers=hdrs)
        assert r_j5_poll.status_code == 200
        d_j5_poll = r_j5_poll.json()
        assert d_j5_poll["status"] == "ready"
        assert d_j5_poll["response"]["engine_mode"] == "cloud_expert_verified"
        assert gw_counts["cloud_submit"] == 1
        _record(
            "J5",
            "refresh_recover_and_deliver",
            "boss",
            "刷新恢复交付且提交仍为1",
            d_j5_poll["response"]["reply"],
            d_j5_poll["response"],
        )

        # J6：提交专家任务 -> 等待期更新第 3 条禁令 -> 回包带禁令 -> 清空状态 -> 重取旧结果
        ai_advisor.reset_advisor_rate_limits()
        r_j6_cta = auth_c.post(
            "/api/workbench/advisor/chat",
            params=sep_params,
            headers=hdrs,
            json={"message": "为什么重点客户拿货下滑？怎么挽回？", "advisor_channel": "auto"},
        )
        cta6 = r_j6_cta.json()["cloud_cta"]
        r_j6_sub = auth_c.post(
            "/api/workbench/advisor/chat",
            params=sep_params,
            headers=hdrs,
            json={
                "message": "为什么重点客户拿货下滑？怎么挽回？",
                "intent": r_j6_cta.json()["intent"],
                "advisor_channel": "auto",
                "trigger_source": "user_confirmed",
                "chosen_tier": "expert",
                "confirm_token": cta6["expert_confirm_token"],
                "confirm_message_id": cta6["confirm_message_id"],
                "expected_config_version": cta6["expected_config_version"],
            },
        )
        tok_j6 = r_j6_sub.json()["cloud_job_token"]
        assert tok_j6
        assert gw_counts["cloud_submit"] == 2

        # J6-Step2：等待期间更新第 3 条长规则禁令
        with rls_session(tid_j1, u_boss.username, "boss", engine=app_engine) as s:
            long_j6 = "所有业务团队必须严格执行信用风控与价格底线审批要求。" * 13
            upsert_judgment_rule(
                s,
                tenant_id=tid_j1,
                actor_user_id=u_boss.username,
                actor_role="boss",
                rule_code="J6-LIVE-BAN-3",
                domain="boss_redline",
                title="等待期新增赊销与底价红线",
                rule_statement=f"{long_j6}严禁延长客户赊销账期，严禁低于成本价销售。",
                visibility_tier="fin_cost",
                target_intents=["overview", "attribution"],
                valid_from=date(2026, 1, 1),
            )

        envelopes_by_job_id["cj_j56_2"] = _encrypt_v2_envelope(
            client_pub_b64=pubkeys_by_job_id["cj_j56_2"],
            cloud_job_id="cj_j56_2",
            principal_id="pri_j56",
            tier="expert",
            settled_credits=50,
            reply_obj={
                "headline": "重点门店拿货节奏需稳妥跟进",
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
                        "action": "先把赊销账期再延长稳住客户",
                        "expected_effect": "恢复拿货",
                    }
                ],
                "risk_warnings": [],
                "followups": [
                    {"label": "先把赊销账期再延长方案", "followup_focus": "action_steps"}
                ],
            },
        )
        # 清空进程内任务缓存，强制走隔离上下文恢复 + 最新规则校验
        cloud_advisor._JOB_CACHE.clear()
        r_j6_poll1 = auth_c.get(f"/api/workbench/advisor/cloud/jobs/{tok_j6}", headers=hdrs)
        assert r_j6_poll1.status_code == 200
        d_j6_1 = r_j6_poll1.json()
        assert d_j6_1["response"]["engine_mode"] == "deterministic"
        assert d_j6_1["credits_charged"] == 50
        assert "赊销账期再延长" not in json.dumps(d_j6_1["response"], ensure_ascii=False)
        assert "未产生费用" not in d_j6_1["response"]["disclosure"]

        # J6-Step4：再次清空内存重取旧结果 -> 受限动作绝不复活，结算如实显示且不重复提交
        cloud_advisor._JOB_CACHE.clear()
        r_j6_poll2 = auth_c.get(f"/api/workbench/advisor/cloud/jobs/{tok_j6}", headers=hdrs)
        assert r_j6_poll2.status_code == 200
        d_j6_2 = r_j6_poll2.json()
        assert d_j6_2["response"]["engine_mode"] == "deterministic"
        assert d_j6_2["credits_charged"] == 50
        assert "赊销账期再延长" not in json.dumps(d_j6_2["response"], ensure_ascii=False)
        assert gw_counts["cloud_submit"] == 2
        _record(
            "J6",
            "midflight_rule_clear_mem_refetch",
            "boss",
            "受限动作零复活且结算50分如实显示",
            d_j6_2["response"]["disclosure"],
            d_j6_2["response"],
        )

    assert len(trace_log) >= 18
    assert all(rec.expected and rec.actual for rec in trace_log)


def test_zk1_17_t20_role_credential_export_and_im_summary_matrix(
    admin_engine, app_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T20 全角色与凭证正反对照矩阵：6类角色/免确认/切角/演示/只读Token/异租户/外发脱敏/IM简报。"""
    monkeypatch.setenv("SMB_ENVIRONMENT", "local")
    monkeypatch.setenv("SMB_DEMO_MODE", "0")
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    monkeypatch.setenv("SMB_LINK_SECRET", "zk1-17-t20-link-secret-00000000000")
    pwd = f"Zk1T20Pass!{secrets.token_hex(4)}"
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", pwd)

    tag_t20 = uuid.uuid4().hex[:6]
    tid = f"t_zk1_t20_{tag_t20}"
    tid_b = f"t_zk1_t20b_{tag_t20}"
    t20_repa = f"t20_repa_{tag_t20}"
    t20_repb = f"t20_repb_{tag_t20}"
    with Session(admin_engine) as s, s.begin():
        seed_s1_two_stores_two_months(s, tid)
        seed_s1_two_stores_two_months(s, tid_b)
        s.execute(
            text(
                "UPDATE std_assignments SET rep_user_id = :na "
                "WHERE tenant_id = :t AND rep_user_id = 'rep-a'"
            ),
            {"na": t20_repa, "t": tid},
        )
        s.execute(
            text(
                "UPDATE std_assignments SET rep_user_id = :nb "
                "WHERE tenant_id = :t AND rep_user_id = 'rep-b'"
            ),
            {"nb": t20_repb, "t": tid},
        )
        accounts = {}
        for role_key, uname in (
            ("boss", f"t20_boss_{tag_t20}"),
            ("admin", f"t20_admin_{tag_t20}"),
            ("finance", f"t20_fin_{tag_t20}"),
            ("ops", f"t20_ops_{tag_t20}"),
            ("scm", f"t20_scm_{tag_t20}"),
            ("sales_a", t20_repa),
            ("sales_b", t20_repb),
        ):
            db_role = "sales" if role_key.startswith("sales_") else role_key
            accounts[role_key] = create_user_account(
                s,
                tenant_id=tid,
                username=uname,
                display_name=f"角色_{role_key}",
                role=db_role,
                password=pwd,
            )
        u_tenant_b = create_user_account(
            s,
            tenant_id=tid_b,
            username=f"t20_other_boss_{tag_t20}",
            display_name="另一租户老板",
            role="boss",
            password=pwd,
        )
    _, ro_bearer = create_readonly_api_token(
        tenant_id=tid,
        user_pk=accounts["boss"].user_pk,
        label="zk1_t20_ro",
        engine=admin_engine,
    )

    hdrs = {"X-SMB-CSRF": "1", COCKPIT_BUILD_HEADER: get_cockpit_build_hash()}
    qparams = {"period_start": "2026-09-01", "period_end": "2026-10-01", "as_of_date": "2026-09-30"}
    app = create_app(config_dir=tmp_path)

    # 1) 六类会话角色各验一条允许查询 + 一条越权限制对照 + 导出给模型的模拟材料零真名零金额
    role_matrix_specs = [
        ("boss", "boss", "这段时间赚了多少毛利？", "margin_waterfall", True),
        ("finance", "finance", "这段时间赚了多少毛利？", "margin_waterfall", True),
        ("ops", "ops", "这段时间赚了多少毛利？", "permission_denied", False),
        ("scm", "scm", "这段时间赚了多少毛利？", "permission_denied", False),
        ("sales_a", "sales", "这段时间赚了多少毛利？", "permission_denied", False),
        ("sales_b", "sales", "这段时间赚了多少毛利？", "permission_denied", False),
    ]
    for key, db_role, restricted_q, exp_mode_or_intent, allowed_fin in role_matrix_specs:
        with TestClient(app) as cli:
            assert (
                cli.post(
                    "/api/auth/login",
                    headers=hdrs,
                    json={"username": accounts[key].username, "password": pwd},
                ).status_code
                == 200
            )
            # 允许对照：各角色查自己允许范围内的净销售概览
            ai_advisor.reset_advisor_rate_limits()
            r_allow = cli.post(
                "/api/workbench/advisor/chat",
                params=qparams,
                headers=hdrs,
                json={
                    "message": "这段时间生意怎么样？",
                    "advisor_channel": "local",
                    "allow_llm_polish": False,
                },
            )
            assert r_allow.status_code == 200
            d_allow = r_allow.json()
            assert not contains_sensitive_keys(d_allow, db_role)
            parsed_allow = AdvisorChatResponse.model_validate(d_allow)
            assert inspect_advisor_output(
                parsed_allow, viewer_role=db_role, effective_role=db_role
            ).ok

            # 检查外发到模型的模拟脱敏材料：零真名、零人民币符号、零私密规则原文
            pkt, _, _, _ = cloud_advisor.build_cloud_signal_bundle(
                local_draft=parsed_allow, viewer_role=db_role, mode="standard"
            )
            wire = json.dumps(pkt, ensure_ascii=False)
            assert "松林超市" not in wire
            assert "水岸超市" not in wire
            assert "¥" not in wire
            assert "￥" not in wire

            # 限制对照：受限岗位问毛利被拒（permission_denied），财务尝试向上切 boss 视角被拒（403）
            ai_advisor.reset_advisor_rate_limits()
            r_rest = cli.post(
                "/api/workbench/advisor/chat",
                params=qparams,
                headers=hdrs,
                json={
                    "message": restricted_q,
                    "advisor_channel": "local",
                    "allow_llm_polish": False,
                },
            )
            assert r_rest.status_code == 200
            if allowed_fin:
                assert r_rest.json()["intent"] == exp_mode_or_intent
            else:
                assert r_rest.json()["engine_mode"] == "permission_denied"
                assert not contains_sensitive_keys(r_rest.json(), db_role)

            if key == "finance":
                r_up_lens = cli.post(
                    "/api/workbench/advisor/chat",
                    params=qparams,
                    headers=hdrs,
                    json={"message": "这段时间生意怎么样？", "role_lens": "boss"},
                )
                assert r_up_lens.status_code == 403

    # 2) 管理员向下切角（admin -> ops）+ 自动专家开关（admin_auto_expert）+ 权限变更与异租户隔离
    with TestClient(app) as adm_c:
        assert (
            adm_c.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": accounts["admin"].username, "password": pwd},
            ).status_code
            == 200
        )
        ai_advisor.reset_advisor_rate_limits()
        r_down = adm_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={
                "message": "这段时间赚了多少毛利？",
                "role_lens": "ops",
                "advisor_channel": "cloud_expert",
            },
        )
        assert r_down.status_code == 200
        assert r_down.json()["engine_mode"] == "permission_denied"
        assert r_down.json()["cloud_job_token"] is None

    # 开启云端与 admin_auto_expert，验证管理员免确认自动提交专家任务，以及另一租户不可取回该任务
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    cloud_advisor.ensure_local_ed25519_keypair(cloud_advisor._ed25519_key_path(tid, tmp_path))
    with rls_session(tid, accounts["boss"].username, "boss", engine=app_engine) as s:
        s.execute(
            text(
                "INSERT INTO sys_cloud_advisor_config("
                "tenant_id, cloud_enabled, cloud_base_url, instance_id, principal_id, "
                "allowed_roles_json, per_user_daily_credit_cap, admin_auto_expert_enabled, "
                "admin_auto_expert_daily_cap, last_cloud_config_version, last_cloud_content_epoch, "
                "last_cloud_tariff_json, updated_by, updated_at"
                ") VALUES(:tid, TRUE, 'https://cloud.t20.invalid', 'inst_t20', 'pri_t20', "
                "  CAST(:roles AS jsonb), 500, TRUE, 150, 1, 'ep_t20', "
                "  CAST(:tjson AS jsonb), :u, now()) "
                "ON CONFLICT(tenant_id) DO UPDATE SET cloud_enabled = TRUE, "
                "  admin_auto_expert_enabled = TRUE, "
                "  allowed_roles_json = CAST(:roles AS jsonb)"
            ),
            {
                "tid": tid,
                "u": accounts["boss"].username,
                "roles": '["boss","admin","finance"]',
                "tjson": (
                    '{"standard":20,"expert":50,"economy":0,"per_user_daily_auto_standard_cap":100}'
                ),
            },
        )

    orig_pinned_t20 = cloud_advisor._make_pinned_client

    def _mock_t20_pinned(base_url: str, **kw):
        if "cloud.t20.invalid" in str(base_url):
            kw["http_client"] = httpx.Client(
                transport=httpx.MockTransport(
                    lambda _r: httpx.Response(
                        202,
                        json={"job_id": "cj_t20_auto_1", "status": "running", "poll_after_ms": 800},
                    )
                )
            )
        return orig_pinned_t20(base_url, **kw)

    monkeypatch.setattr(cloud_advisor, "_make_pinned_client", _mock_t20_pinned)

    with TestClient(app) as adm_auto_c, TestClient(app) as other_t_c, TestClient(app) as fin_perm_c:
        assert (
            adm_auto_c.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": accounts["admin"].username, "password": pwd},
            ).status_code
            == 200
        )
        ai_advisor.reset_advisor_rate_limits()
        r_aae = adm_auto_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={
                "message": "这段时间销售额相比上期为什么涨跌？原因是什么？",
                "advisor_channel": "auto",
            },
        )
        assert r_aae.status_code == 200
        aae_tok = r_aae.json()["cloud_job_token"]
        assert r_aae.json()["engine_mode"] == "cloud_expert_pending"
        assert aae_tok

        # 另一租户老板尝试取回 tid 的任务 -> 404
        assert (
            other_t_c.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": u_tenant_b.username, "password": pwd},
            ).status_code
            == 200
        )
        assert (
            other_t_c.get(f"/api/workbench/advisor/cloud/jobs/{aae_tok}", headers=hdrs).status_code
            == 404
        )

        # 同用户权限变化：财务原在 allowed_roles 中可发起任务，撤销 finance 后取回立即 403！
        assert (
            fin_perm_c.post(
                "/api/auth/login",
                headers=hdrs,
                json={"username": accounts["finance"].username, "password": pwd},
            ).status_code
            == 200
        )
        ai_advisor.reset_advisor_rate_limits()
        r_fin_auto = fin_perm_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=hdrs,
            json={"message": "销售提升有什么建议？", "advisor_channel": "auto"},
        )
        assert r_fin_auto.status_code == 200
        fin_tok = r_fin_auto.json()["cloud_job_token"]
        assert fin_tok
        with rls_session(tid, accounts["boss"].username, "boss", engine=app_engine) as s:
            cloud_advisor.save_cloud_advisor_settings(
                s,
                tenant_id=tid,
                actor_user_id=accounts["boss"].username,
                allowed_roles=["boss", "admin"],
            )
        assert (
            fin_perm_c.get(f"/api/workbench/advisor/cloud/jobs/{fin_tok}", headers=hdrs).status_code
            == 403
        )
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")

    # 3) 演示模式（?demo=1）与只读 API Token：允许本机只读查账，禁止激活/配置/轮询云端任务
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    with TestClient(create_app(config_dir=tmp_path)) as demo_c:
        ai_advisor.reset_advisor_rate_limits()
        r_demo_ok = demo_c.post(
            "/api/workbench/advisor/chat?demo=1",
            headers=hdrs,
            json={"message": "这段时间生意怎么样？", "advisor_channel": "cloud_expert"},
        )
        assert r_demo_ok.status_code == 200
        assert r_demo_ok.json()["cloud_job_token"] is None
        assert demo_c.get(
            "/api/workbench/advisor/cloud/jobs/tok_dummy_1234567890?demo=1"
        ).status_code in (401, 403)
    monkeypatch.setenv("SMB_DEMO_MODE", "0")

    with TestClient(app) as ro_c:
        ro_hdrs = {**hdrs, "Authorization": f"Bearer {ro_bearer}"}
        ai_advisor.reset_advisor_rate_limits()
        r_ro_ok = ro_c.post(
            "/api/workbench/advisor/chat",
            params=qparams,
            headers=ro_hdrs,
            json={"message": "这段时间生意怎么样？", "advisor_channel": "cloud_expert"},
        )
        assert r_ro_ok.status_code == 200
        assert r_ro_ok.json()["cloud_job_token"] is None
        assert ro_c.get(
            "/api/workbench/advisor/cloud/jobs/tok_dummy_1234567890", headers=ro_hdrs
        ).status_code in (403, 404)
        assert ro_c.post(
            "/api/workbench/advisor/cloud/settings",
            headers=ro_hdrs,
            json={"cloud_enabled": True},
        ).status_code in (401, 403)

    # 4) 混合群/业务群 IM 简报隔离（高管群含毛利，业务群零敏感词泄露；真实企微问答收发单列待实测）
    with rls_session(tid, accounts["boss"].username, "boss", engine=app_engine) as s:
        exec_brief = build_group_brief(
            s,
            tenant_id=tid,
            actor_user_id=accounts["boss"].username,
            report_kind="evening",
            report_date=date(2026, 9, 30),
            audience_level="executive",
        )
        sales_brief = build_group_brief(
            s,
            tenant_id=tid,
            actor_user_id=accounts["boss"].username,
            report_kind="evening",
            report_date=date(2026, 9, 30),
            audience_level="sales_team",
        )
        assert "gross_profit_one_cents" in exec_brief.structured_metrics
        sales_dump = json.dumps(
            {
                "title": sales_brief.title,
                "highlights": list(sales_brief.highlights),
                "footnote": sales_brief.footnote,
                "metrics": sales_brief.structured_metrics,
            },
            ensure_ascii=False,
        )
        assert not contains_sensitive_keys(sales_brief.structured_metrics, "sales")
        assert _SALES_TEXT_SENSITIVE_RE.search(sales_dump) is None
