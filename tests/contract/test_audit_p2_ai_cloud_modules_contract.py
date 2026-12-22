"""Phase 2 对抗审计 PG16 契约测试（CA-01/06/08/09/10/11/12/14/17/19/20/23 & AL-23）。"""

from __future__ import annotations

import base64
import json
import os
import stat
from datetime import date, datetime, timedelta, timezone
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

from shangmao.api import alert_radar, cloud_advisor
from shangmao.api.app import create_app
from shangmao.api.cockpit_assets import get_cockpit_build_hash
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters
from shangmao.api.cockpit_schemas import AdvisorChatResponse, AdvisorMetric
from shangmao.auth.service import create_user_account
from shangmao.db.session import rls_session
from shangmao.knowledge.judgment_kb import upsert_judgment_rule
from shangmao.modules import composer
from shangmao.modules.spec import ModuleSpec
from shangmao.remote_brain import (
    RemoteBrainClient,
    RemoteBrainCredentials,
    ensure_local_ed25519_keypair,
    invoke_bleed_stop_diagnosis,
    invoke_churn_diagnosis,
    refresh_opportunities_with_brain,
)

pytestmark = pytest.mark.contract


def _enc_v1(pub_b64: str, clear_obj: dict[str, Any], job_id: str) -> dict[str, Any]:
    srv_priv = X25519PrivateKey.generate()
    c_pub = X25519PublicKey.from_public_bytes(base64.b64decode(pub_b64))
    key = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=cloud_advisor.HKDF_INFO
    ).derive(srv_priv.exchange(c_pub))
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(
        nonce,
        json.dumps(clear_obj, ensure_ascii=False).encode("utf-8"),
        f"zhuoke-v1:{job_id}".encode("utf-8"),
    )
    return {
        "aad_version": "v1",
        "ephemeral_server_pubkey_b64": base64.b64encode(
            srv_priv.public_key().public_bytes_raw()
        ).decode("ascii"),
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
    }


def _seed_bleed_and_churn_tenant(admin_engine, tid: str, as_of: date) -> tuple[int, int]:
    with Session(admin_engine) as s, s.begin():
        bid = int(
            s.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, :cut, 'p2', :bh) RETURNING batch_id"
                ),
                {
                    "t": tid,
                    "cut": datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc),
                    "bh": f"b-{tid}",
                },
            ).scalar_one()
        )
        cid = int(
            s.execute(
                text(
                    "INSERT INTO std_customers (tenant_id, name, customer_role, external_code)"
                    " VALUES (:t, :n, 'terminal', :ec) RETURNING customer_id"
                ),
                {"t": tid, "n": f"测试流失门店_{tid}", "ec": f"C_{tid}"},
            ).scalar_one()
        )
        p_inv = int(
            s.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, :s, :n, 'rtd_beverage', 500) RETURNING product_id"
                ),
                {"t": tid, "s": f"INV_{tid}", "n": f"倒挂单品_{tid}"},
            ).scalar_one()
        )
        p_other = int(
            s.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, :s, :n, 'packaged_water', 200) RETURNING product_id"
                ),
                {"t": tid, "s": f"OTH_{tid}", "n": f"其他动销单品_{tid}"},
            ).scalar_one()
        )
        # 历史正常采购 + 近期倒挂销售 + 近 30d 其他动销单品
        for days_ago, pid, price in (
            (55, p_inv, 650),
            (40, p_inv, 650),
            (15, p_inv, 400),
            (5, p_other, 350),
        ):
            bd = as_of - timedelta(days=days_ago)
            oid = int(
                s.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at,"
                        "  billing_customer_id, delivery_store_id, batch_id)"
                        " VALUES (:t, :doc, :bd, :pa, :cid, :cid, :bid) RETURNING order_id"
                    ),
                    {
                        "t": tid,
                        "doc": f"SO-{days_ago}-{pid}",
                        "bd": bd,
                        "pa": datetime(bd.year, bd.month, bd.day, 10, 0, tzinfo=timezone.utc),
                        "cid": cid,
                        "bid": bid,
                    },
                ).scalar_one()
            )
            s.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                    " VALUES (:t, :oid, :pid, '箱', 1, :prc, '瓶', 10, :cst)"
                ),
                {
                    "t": tid,
                    "oid": oid,
                    "pid": pid,
                    "prc": price * 10,
                    "cst": 500 if pid == p_inv else 200,
                },
            )
        # 应收快照截止 as_of，与在库订单同口径匹配账龄 + 临过期费用 + 60 天内临期库存
        s.execute(
            text(
                "INSERT INTO std_ar_snapshots"
                " (tenant_id, snapshot_date, customer_id, balance_cents, snapshot_scope)"
                " VALUES (:t, :sd, :cid, 88000, 'full')"
            ),
            {"t": tid, "sd": as_of, "cid": cid},
        )
        s.execute(
            text(
                "INSERT INTO fin_fee_ledger"
                " (tenant_id, period, counterparty, item_name,"
                "  receivable_cents, received_cents, due_date, evidence_status)"
                " VALUES (:t, '2026-11', '品牌方A', '陈列返利', 50000, 0, :dd, 'pending')"
            ),
            {"t": tid, "dd": as_of + timedelta(days=10)},
        )
        wid = int(
            s.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:t, '主仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"t": tid},
            ).scalar_one()
        )
        s.execute(
            text(
                "INSERT INTO std_inventory_snapshots"
                " (tenant_id, snapshot_date, warehouse_id, product_id, on_hand, expiry_date)"
                " VALUES (:t, :sd, :wid, :pid, 30, :ex)"
            ),
            {
                "t": tid,
                "sd": as_of,
                "wid": wid,
                "pid": p_inv,
                "ex": as_of + timedelta(days=20),
            },
        )
    return cid, p_inv


def test_ca01_ca12_ca19_bleed_stop_churn_and_degrade_on_pg16(
    admin_engine, app_engine, seed, tmp_path: Path
) -> None:
    """CA-01/12/19: 真实统计倒挂/欠款/临期/动销 SKU，上游 500 与坏 JSON 均平滑降级本地。"""
    tid = f"t-p2-rb-{seed.tenant_id}"
    as_of = date(2026, 11, 30)
    cid, _pid = _seed_bleed_and_churn_tenant(admin_engine, tid, as_of)

    captured_bleed: list[dict[str, Any]] = []
    captured_churn: list[dict[str, Any]] = []

    def _mock_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/expert-diagnosis"):
            body = json.loads(req.content.decode("utf-8"))
            if body.get("skill_id") == "margin_and_cash_bleed_stop":
                captured_bleed.append(body)
            elif body.get("skill_id") == "churn_4ledger_attribution":
                captured_churn.append(body)
            return httpx.Response(503, json={"error": "down"})
        if req.url.path.endswith("/outlet-scoring"):
            return httpx.Response(200, text="<html>bad gateway</html>")
        return httpx.Response(503)

    key_path = tmp_path / "rb_contract.key"
    ensure_local_ed25519_keypair(key_path)
    rb_cli = RemoteBrainClient(
        tenant_id=tid,
        credentials=RemoteBrainCredentials(
            base_url="https://brain.example.invalid", instance_id="inst_rb", key_path=key_path
        ),
        http_client=httpx.Client(transport=httpx.MockTransport(_mock_handler)),
    )

    with rls_session(tid, "boss-1", "boss", engine=app_engine) as s:
        res_bleed = invoke_bleed_stop_diagnosis(
            s, tid, caller_role="boss", as_of=as_of, client_override=rb_cli
        )
        assert res_bleed["mode"] == "local_offline"
        assert res_bleed["fallback_reason"] == "云端智脑暂不可达"
        assert "down" not in res_bleed["summary_text"]
        assert len(captured_bleed) == 1
        bc = captured_bleed[0]["entity_context"]
        assert bc["inversion_tier_counts"]["L1"] >= 1
        # 缺合同账期 payment_term_days=NULL 时不得用最近下单日伪造 1_30d，必须诚实标 unknown
        assert bc["ar_overdue_bucket"] == "unknown"
        assert bc["unclaimed_promo_expiring_count"] >= 1
        assert bc["expiry_risk_sku_count"] >= 1

        res_churn = invoke_churn_diagnosis(
            s, tid, customer_id=cid, caller_role="boss", as_of=as_of, client_override=rb_cli
        )
        assert res_churn["mode"] == "local_offline"
        assert res_churn["fallback_reason"] == "云端智脑暂不可达"
        assert len(captured_churn) == 1
        assert captured_churn[0]["entity_context"]["active_other_skus_30d"] >= 1
        assert captured_churn[0]["entity_context"]["ar_overdue_bucket"] == "unknown"
        assert captured_churn[0]["entity_context"]["recent_return_rate_band"] == "none"

        # 未捕获 HTML 200 时不再炸 500，降级 local_fallback 且不透传原始异常正文
        res_opp = refresh_opportunities_with_brain(s, tid, as_of, client_override=rb_cli)
        assert res_opp["run_mode"] == "local_fallback"
        assert res_opp["fallback_reason"] == "云端返回结果未通过本地安全复检"

    # R3 P1-2: 仅有退货单号无退货金额时标 unknown，补齐真实退货金额约 6.8% -> high_5_10pct
    with Session(admin_engine) as sa, sa.begin():
        bid_ret = int(
            sa.execute(
                text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t LIMIT 1"),
                {"t": tid},
            ).scalar_one()
        )
        sa.execute(
            text(
                "INSERT INTO std_returns"
                " (tenant_id, doc_no, business_date, posted_at, customer_id,"
                "  return_status, is_reversal, batch_id)"
                " VALUES (:t, :doc, :bd, :pa, :cid, 'confirmed', FALSE, :bid)"
            ),
            {
                "t": tid,
                "doc": f"RET-NULL-{tid}",
                "bd": as_of - timedelta(days=10),
                "pa": datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc),
                "cid": cid,
                "bid": bid_ret,
            },
        )
    with rls_session(tid, "boss-1", "boss", engine=app_engine) as s:
        captured_churn.clear()
        invoke_churn_diagnosis(
            s, tid, customer_id=cid, caller_role="boss", as_of=as_of, client_override=rb_cli
        )
        assert captured_churn[-1]["entity_context"]["recent_return_rate_band"] == "unknown"
    with Session(admin_engine) as sa, sa.begin():
        sa.execute(
            text("UPDATE std_returns SET header_return_amount_cents = 1400 WHERE tenant_id = :t"),
            {"t": tid},
        )
    with rls_session(tid, "boss-1", "boss", engine=app_engine) as s:
        captured_churn.clear()
        invoke_churn_diagnosis(
            s, tid, customer_id=cid, caller_role="boss", as_of=as_of, client_override=rb_cli
        )
        assert captured_churn[-1]["entity_context"]["recent_return_rate_band"] == "high_5_10pct"
        # R4 P2: ops 岗位不得调用包含毛利/成本/倒挂信号的资金止血诊断
        with pytest.raises(PermissionError):
            invoke_bleed_stop_diagnosis(
                s, tid, caller_role="ops", as_of=as_of, client_override=rb_cli
            )

    # 配置客户合同账期 15 天后：55d 订单已覆盖 88000 余额的一部分，逾期 55-15=40d -> 31_60d
    with Session(admin_engine) as sa, sa.begin():
        sa.execute(
            text("UPDATE std_customers SET payment_term_days = 15 WHERE customer_id = :cid"),
            {"cid": cid},
        )
    with rls_session(tid, "boss-1", "boss", engine=app_engine) as s:
        captured_bleed.clear()
        invoke_bleed_stop_diagnosis(
            s, tid, caller_role="boss", as_of=as_of, client_override=rb_cli
        )
        assert captured_bleed[-1]["entity_context"]["ar_overdue_bucket"] == "31_60d"

    # 应收余额降为 3000 cents（仅覆盖 5d 前订单 3500，未超 15 天账期）-> none
    with Session(admin_engine) as sa, sa.begin():
        sa.execute(
            text("UPDATE std_ar_snapshots SET balance_cents = 3000 WHERE customer_id = :cid"),
            {"cid": cid},
        )
    with rls_session(tid, "boss-1", "boss", engine=app_engine) as s:
        captured_bleed.clear()
        invoke_bleed_stop_diagnosis(
            s, tid, caller_role="boss", as_of=as_of, client_override=rb_cli
        )
        assert captured_bleed[-1]["entity_context"]["ar_overdue_bucket"] == "none"

    # R5: 陈旧 AR 快照（早于后续订单 75 天且快照前无历史单）不得错配快照后订单，诚实标 unknown
    with Session(admin_engine) as sa, sa.begin():
        sa.execute(
            text(
                "UPDATE std_ar_snapshots"
                " SET balance_cents = 88000, snapshot_date = :old_sd"
                " WHERE customer_id = :cid"
            ),
            {"cid": cid, "old_sd": as_of - timedelta(days=75)},
        )
    with rls_session(tid, "boss-1", "boss", engine=app_engine) as s:
        captured_bleed.clear()
        invoke_bleed_stop_diagnosis(
            s, tid, caller_role="boss", as_of=as_of, client_override=rb_cli
        )
        assert captured_bleed[-1]["entity_context"]["ar_overdue_bucket"] == "unknown"


def test_ca07_ca08_ca09_poll_refunds_and_daily_usage_on_pg16(app_engine, tmp_path: Path) -> None:
    """CA-07/08/09: failed/410 退回自动额度，复检失败记实扣防刷且退自动封顶额度。"""
    tid = "t_p2_refund_contract"
    uid = "admin_p2"
    viewer = ViewerContext(
        tenant_id=tid, user_id=uid, role="admin", auth_method="session", is_demo=False
    )
    cfg = cloud_advisor.CloudAdvisorConfigRow(
        tenant_id=tid,
        cloud_enabled=True,
        cloud_base_url="https://cloud.example.invalid",
        instance_id="inst_refund",
        principal_id="pri_refund",
        allowed_roles=("boss", "admin"),
        admin_auto_expert_enabled=True,
        admin_auto_expert_daily_cap=150,
        per_user_daily_credit_cap=200,
    )
    cloud_advisor.ensure_local_ed25519_keypair(cloud_advisor._ed25519_key_path(tid, tmp_path))
    draft = AdvisorChatResponse(
        intent="overview",
        intent_label="经营总览",
        engine_mode="deterministic",
        role="admin",
        role_label="管理员",
        reply="本机概览。",
        metrics=[AdvisorMetric(label="期间净销售额", value="10.00万", sub="")],
        disclosure="本机账本",
    )

    with rls_session(tid, uid, "admin", engine=app_engine) as s:
        assert cloud_advisor.try_reserve_local_admin_auto_expert_cap(
            s, tenant_id=tid, user_id=uid, credits_delta=50, admin_auto_cap=150, total_daily_cap=200
        )
        sub_http = httpx.Client(
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(202, json={"job_id": "cj_fail_1", "status": "running"})
            )
        )
        sub = cloud_advisor.submit_cloud_advisor_job(
            s,
            viewer=viewer,
            cfg=cfg,
            local_draft=draft,
            mode="expert",
            config_dir=tmp_path,
            http_client=sub_http,
            reserved_admin_auto_expert_credits=50,
        )
        tok1 = sub["job_token"]
        detail_pre = cloud_advisor.get_user_daily_usage_detail(s, tid, uid)
        assert detail_pre["admin_auto_expert_credits_used"] == 50

        # 1) failed -> 全额退回 admin_auto_expert 50 分
        poll_fail = httpx.Client(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"status": "failed"}))
        )
        out1 = cloud_advisor.poll_cloud_advisor_job(
            s, viewer=viewer, cfg=cfg, job_token=tok1, config_dir=tmp_path, http_client=poll_fail
        )
        assert out1["status"] == "failed"
        assert (
            cloud_advisor.get_user_daily_usage_detail(s, tid, uid)["admin_auto_expert_credits_used"]
            == 0
        )

        # 2) ready 但云端编造数字被本地复检拦截 -> 不计 credits_used 且退回 50 分
        assert cloud_advisor.try_reserve_local_admin_auto_expert_cap(
            s, tenant_id=tid, user_id=uid, credits_delta=50, admin_auto_cap=150, total_daily_cap=200
        )
        sub2 = cloud_advisor.submit_cloud_advisor_job(
            s,
            viewer=viewer,
            cfg=cfg,
            local_draft=draft,
            mode="expert",
            config_dir=tmp_path,
            http_client=httpx.Client(
                transport=httpx.MockTransport(
                    lambda _r: httpx.Response(202, json={"job_id": "cj_bad_2", "status": "running"})
                )
            ),
            reserved_admin_auto_expert_credits=50,
        )
        ctx2 = cloud_advisor._JOB_CACHE.get(
            tid, uid, __import__("hashlib").sha256(sub2["job_token"].encode("utf-8")).hexdigest()
        )
        assert ctx2 is not None
        env2 = _enc_v1(
            ctx2.packet["client_x25519_pubkey_b64"],
            {
                "actual_tier": "expert",
                "settled_credits": 50,
                "reply": {
                    "headline": "编造暴跌 999 万。",
                    "diagnosis_claims": [],
                    "root_causes": [],
                    "action_plan": [],
                    "risk_warnings": [],
                    "followups": [],
                },
            },
            "cj_bad_2",
        )
        poll_bad = httpx.Client(
            transport=httpx.MockTransport(
                lambda r: (
                    httpx.Response(200, json={"ok": True})
                    if r.method == "POST"
                    else httpx.Response(
                        200,
                        json={
                            "status": "ready",
                            "credits_charged": 50,
                            "balance_credits": 950,
                            "envelope": env2,
                        },
                    )
                )
            )
        )
        out2 = cloud_advisor.poll_cloud_advisor_job(
            s,
            viewer=viewer,
            cfg=cfg,
            job_token=sub2["job_token"],
            config_dir=tmp_path,
            http_client=poll_bad,
        )
        assert out2["response"]["engine_mode"] == "deterministic"
        assert out2["credits_charged"] == 50
        det2 = cloud_advisor.get_user_daily_usage_detail(s, tid, uid)
        # 云端实扣 50 分记入日耗封顶防反复白嫖，同时退回 admin_auto_expert 免确认额度
        assert det2["credits_used"] == 50
        assert det2["admin_auto_expert_credits_used"] == 0
        # 幂等重放 poll 返回一致的 credits_charged
        out2_replay = cloud_advisor.poll_cloud_advisor_job(
            s, viewer=viewer, cfg=cfg, job_token=sub2["job_token"], config_dir=tmp_path
        )
        assert out2_replay["credits_charged"] == 50

        # 3) HTTP 410 过期退还预扣额度，且重放不二次退额
        assert cloud_advisor.try_reserve_local_auto_standard_cap(
            s, tenant_id=tid, user_id=uid, credits_delta=20, daily_auto_cap=60, total_daily_cap=200
        )
        sub3 = cloud_advisor.submit_cloud_advisor_job(
            s,
            viewer=viewer,
            cfg=cfg,
            local_draft=draft,
            mode="standard",
            config_dir=tmp_path,
            http_client=httpx.Client(
                transport=httpx.MockTransport(
                    lambda _r: httpx.Response(202, json={"job_id": "cj_exp_3", "status": "running"})
                )
            ),
            reserved_auto_standard_credits=20,
        )
        poll_410 = httpx.Client(
            transport=httpx.MockTransport(lambda _r: httpx.Response(410, json={"detail": "gone"}))
        )
        out3 = cloud_advisor.poll_cloud_advisor_job(
            s,
            viewer=viewer,
            cfg=cfg,
            job_token=sub3["job_token"],
            config_dir=tmp_path,
            http_client=poll_410,
        )
        assert out3["status"] == "expired"
        assert (
            cloud_advisor.get_user_daily_usage_detail(s, tid, uid)["auto_standard_credits_used"]
            == 0
        )
        # 重放直接幂等返回 expired，不会触发二次退额或再次请求云端
        out3_replay = cloud_advisor.poll_cloud_advisor_job(
            s, viewer=viewer, cfg=cfg, job_token=sub3["job_token"], config_dir=tmp_path
        )
        assert out3_replay["status"] == "expired"

        # 4) 轮询解密 InvalidTag 确定性终态错误：标记 failed、退回预扣额度、不炸 502
        assert cloud_advisor.try_reserve_local_admin_auto_expert_cap(
            s, tenant_id=tid, user_id=uid, credits_delta=50, admin_auto_cap=150, total_daily_cap=200
        )
        sub4 = cloud_advisor.submit_cloud_advisor_job(
            s,
            viewer=viewer,
            cfg=cfg,
            local_draft=draft,
            mode="expert",
            config_dir=tmp_path,
            http_client=httpx.Client(
                transport=httpx.MockTransport(
                    lambda _r: httpx.Response(
                        202, json={"job_id": "cj_bad_tag_4", "status": "running"}
                    )
                )
            ),
            reserved_admin_auto_expert_credits=50,
        )
        ctx4 = cloud_advisor._JOB_CACHE.get(
            tid, uid, __import__("hashlib").sha256(sub4["job_token"].encode("utf-8")).hexdigest()
        )
        assert ctx4 is not None
        tampered_poll = httpx.Client(
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(
                    200,
                    json={
                        "status": "ready",
                        "credits_charged": 50,
                        "balance_credits": 950,
                        "envelope": _enc_v1(
                            ctx4.packet["client_x25519_pubkey_b64"],
                            {"reply": {"headline": "x"}},
                            "wrong_job",
                        ),
                    },
                )
            )
        )
        out4 = cloud_advisor.poll_cloud_advisor_job(
            s,
            viewer=viewer,
            cfg=cfg,
            job_token=sub4["job_token"],
            config_dir=tmp_path,
            http_client=tampered_poll,
        )
        assert out4["status"] == "failed" and out4["error_code"] == "decrypt_failed"
        assert (
            cloud_advisor.get_user_daily_usage_detail(s, tid, uid)["admin_auto_expert_credits_used"]
            == 0
        )


def test_ca06_ca10_ca11_ca17_ca20_and_al23_routes_on_pg16(
    admin_engine, app_engine, seed, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CA-06/10/11/17/20 & AL-23: /status 容错、quota 回滚 400、原子 publish 与 epoch 失效。"""
    tid = f"t-p2-routes-{seed.tenant_id}"
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "p2-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "p2-link-secret-32bytes-synthetic!")
    app = create_app(config_dir=tmp_path, local_identity=(tid, "boss-p2", "boss"))
    client = TestClient(app)

    # 1) AL-23: sync_batches 之外修改判断规则 / 预警处置也必须立刻刷新 epoch
    with rls_session(tid, "boss-p2", "boss", engine=app_engine) as s:
        ep_init = cloud_advisor.get_data_import_epoch(s, tid)
        assert ep_init == "0:0"
        upsert_judgment_rule(
            s,
            tid,
            actor_user_id="boss-p2",
            actor_role="boss",
            rule_code="P2-AL23-RULE",
            domain="boss_redline",
            title="毛利底线规则",
            rule_statement="任何商品不得低于进价出货，需严格复核。",
            visibility_tier="fin_cost",
            allowed_roles=("boss", "finance"),
        )
        ep_kb = cloud_advisor.get_data_import_epoch(s, tid)
        assert ep_kb != ep_init
        alert_radar.execute_alert_action(
            s,
            ViewerContext(
                tenant_id=tid,
                user_id="boss-p2",
                role="boss",
                auth_method="session",
                is_demo=False,
            ),
            alert_key="INV_TEST_01",
            action="suppress",
            suppress_days=7,
        )
        ep_disp = cloud_advisor.get_data_import_epoch(s, tid)
        assert ep_disp != ep_kb

    # 2) CA-06 / CA-17 / CA-20: 真实 session 登录态验 /cloud/status 坏密钥容错、tariffs 与 auto 引导
    pw = "P2Strong!Password1"
    with Session(admin_engine) as sa, sa.begin():
        sa.execute(
            text(
                "INSERT INTO sys_cloud_advisor_config"
                " (tenant_id, cloud_enabled, cloud_base_url, instance_id, principal_id,"
                "  activated_at, last_cloud_tariff_json, byok_enabled)"
                " VALUES (:t, TRUE, 'https://cloud.example.invalid', 'inst_p2', 'pri_p2',"
                "  now(), CAST(:tj AS jsonb), TRUE)"
            ),
            {"t": tid, "tj": '{"standard":35,"expert":90}'},
        )
        create_user_account(
            sa,
            tenant_id=tid,
            username="boss-p2",
            display_name="boss-p2",
            role="boss",
            password=pw,
        )
    sec_path = cloud_advisor._byok_secret_path(tid, tmp_path)
    sec_path.parent.mkdir(parents=True, exist_ok=True)
    sec_path.write_text("bad-secret", encoding="utf-8")
    if os.name != "nt":
        os.chmod(sec_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IROTH)

    session_hdrs = {
        "Origin": "http://testserver",
        "X-SMB-CSRF": "1",
        "X-Cockpit-Build": get_cockpit_build_hash(),
    }
    login_r = client.post(
        "/api/auth/login",
        headers=session_hdrs,
        json={"tenant_id": tid, "username": "boss-p2", "password": pw},
    )
    assert login_r.status_code == 200, login_r.text
    st_resp = client.get("/api/workbench/advisor/cloud/status", headers=session_hdrs)
    assert st_resp.status_code == 200
    st_data = st_resp.json()
    assert st_data["tariffs"] == {"standard": 35, "expert": 90}
    assert st_data["byok_secret_error"]

    # CA-17: auto + cloud_enabled=True + waiver=False 遇敏感意图给轻提示 cloud_cta
    chat_r = client.post(
        "/api/workbench/advisor/chat",
        headers=session_hdrs,
        json={"message": "毛利为什么下滑", "advisor_channel": "auto"},
    )
    assert chat_r.status_code == 200
    assert chat_r.json()["cloud_cta"] is not None

    # 3) CA-14 / CA-23 离线编排 on real PG16：8 卡上限提示 & 删空保护
    with rls_session(tid, "boss-p2", "boss", engine=app_engine) as s:
        eight_widgets = [
            {
                "id": f"w_{i}",
                "widget_type": wt,
                "title": f"卡{i}",
                "dataset_id": ds,
                "params": {},
                "layout": {"pc_cols": 6, "mobile_priority": min(5, i), "mobile_default_rows": 6},
            }
            for i, (ds, wt) in enumerate(
                [
                    ("sales.kpi_summary", "kpi_strip"),
                    ("sales.daily_trend", "bar_line"),
                    ("sales.route_distribution", "hbar"),
                    ("stores.warning_list", "data_table"),
                    ("stores.reorder_overdue", "data_table"),
                    ("stores.lifecycle_summary", "donut"),
                    ("products.pareto_abc", "pareto"),
                    ("stock.health_alerts", "data_table"),
                ],
                start=1,
            )
        ]
        base_8 = ModuleSpec.model_validate(
            {
                "schema_version": "1.0",
                "title": "满8卡模块",
                "subtitle": "",
                "icon": "layers",
                "menu_group": "custom",
                "pinned": False,
                "default_filters": {"preset": "30d", "enabled": ["period"]},
                "sections": [{"id": "s1", "title": "主分节", "widgets": eight_widgets}],
            }
        )
        out_cap = composer._compose_offline_fallback(
            s,
            ViewerContext(
                tenant_id=tid,
                user_id="boss-p2",
                role="boss",
                auth_method="session",
                is_demo=False,
            ),
            CockpitFilters(
                period_start="2026-11-01", period_end="2026-12-01", as_of_date="2026-11-30"
            ),
            "加上毛利瀑布和应收",
            {},
            base_8,
            composer.SanitizationResult(redacted_text="加上毛利瀑布和应收"),
            "",
        )
        assert out_cap.mode == "compose" and "8 张卡片上限" in out_cap.explanation

        base_1 = ModuleSpec.model_validate(
            {
                "schema_version": "1.0",
                "title": "单卡模块",
                "subtitle": "",
                "icon": "layers",
                "menu_group": "custom",
                "pinned": False,
                "default_filters": {"preset": "30d", "enabled": ["period"]},
                "sections": [
                    {
                        "id": "s1",
                        "title": "主分节",
                        "widgets": [
                            {
                                "id": "w_h",
                                "widget_type": "heatmap",
                                "title": "热力图",
                                "dataset_id": "stores.daily_heatmap",
                                "params": {},
                                "layout": {
                                    "pc_cols": 12,
                                    "mobile_priority": 1,
                                    "mobile_default_rows": 6,
                                },
                            }
                        ],
                    }
                ],
            }
        )
        out_empty = composer._compose_offline_fallback(
            s,
            ViewerContext(
                tenant_id=tid,
                user_id="boss-p2",
                role="boss",
                auth_method="session",
                is_demo=False,
            ),
            CockpitFilters(
                period_start="2026-11-01", period_end="2026-12-01", as_of_date="2026-11-30"
            ),
            "把热力图去掉",
            {},
            base_1,
            composer.SanitizationResult(redacted_text="把热力图去掉"),
            "",
        )
        assert out_empty.mode == "unsupported" and "至少需保留 1 张" in out_empty.explanation

    # 4) CA-11: 30 个活跃模块满额时 rollback 返回 400（而非 500）
    pub_spec = {
        "schema_version": "1.0",
        "title": "测试模块",
        "subtitle": "",
        "icon": "layers",
        "menu_group": "custom",
        "pinned": False,
        "default_filters": {"preset": "30d", "enabled": ["period"]},
        "sections": [
            {
                "id": "s1",
                "title": "总览",
                "widgets": [
                    {
                        "id": "w1",
                        "widget_type": "kpi_strip",
                        "title": "销售",
                        "dataset_id": "sales.kpi_summary",
                        "params": {},
                        "layout": {"pc_cols": 12, "mobile_priority": 1, "mobile_default_rows": 6},
                    }
                ],
            }
        ],
    }
    first_slug = ""
    for i in range(30):
        sp = {**pub_spec, "title": f"模块_{i}"}
        cr = client.post("/api/workbench/modules", headers=session_hdrs, json={"spec": sp})
        assert cr.status_code == 200
        if i == 0:
            first_slug = cr.json()["module"]["slug"]
    # 创建并下架第 31 个模块（先 archive 第 0 个，腾出 1 槽创建第 31 个再回滚第 0 个触配额）
    ar = client.post(
        f"/api/workbench/modules/{first_slug}/archive",
        headers={**session_hdrs, "If-Match": "1"},
        json={"expected_version": 1, "reason": "test"},
    )
    assert ar.status_code == 200
    cr31 = client.post(
        "/api/workbench/modules",
        headers=session_hdrs,
        json={"spec": {**pub_spec, "title": "模块_31"}},
    )
    assert cr31.status_code == 200
    rb = client.post(
        f"/api/workbench/modules/{first_slug}/rollback",
        headers={**session_hdrs, "If-Match": "2"},
        json={"expected_version": 2, "target_version": 1, "reason": "restore"},
    )
    assert rb.status_code == 400

    # 5) 核验 /cloud/status 缓存命中时不自续 TTL 且 /redeem 后清除缓存
    cloud_advisor.cache_wallet_metadata_in_memory(
        tid, {"balance_credits": 777, "config_version": 2}
    )
    entry_before = cloud_advisor._WALLET_META_CACHE[tid][0]
    st_hit = client.get("/api/workbench/advisor/cloud/status", headers=session_hdrs)
    assert st_hit.status_code == 200
    assert cloud_advisor._WALLET_META_CACHE[tid][0] == entry_before

    # 6) R2 P1 #11: role_shared 缩角色 + 原子 POST /publish 携带 spec 返回 200
    cr31_slug = cr31.json()["module"]["slug"]
    ar2 = client.post(
        f"/api/workbench/modules/{cr31_slug}/archive",
        headers={**session_hdrs, "If-Match": "1"},
        json={"expected_version": 1, "reason": "free quota"},
    )
    assert ar2.status_code == 200, ar2.text
    shared_create = client.post(
        "/api/workbench/modules",
        headers=session_hdrs,
        json={"spec": {**pub_spec, "title": "共享待改模块"}},
    )
    assert shared_create.status_code == 200, shared_create.text
    shared_slug = shared_create.json()["module"]["slug"]
    shared_pub = client.post(
        f"/api/workbench/modules/{shared_slug}/publish",
        headers={**session_hdrs, "If-Match": "1"},
        json={
            "expected_version": 1,
            "visibility_scope": "role_shared",
            "allowed_roles": ["boss", "ops"],
        },
    )
    assert shared_pub.status_code == 200, shared_pub.text
    fin_spec = {
        **pub_spec,
        "title": "财务毛利专属",
        "sections": [
            {
                "id": "s1",
                "title": "财务",
                "widgets": [
                    {
                        "id": "w_fin",
                        "widget_type": "waterfall",
                        "title": "毛利瀑布",
                        "dataset_id": "finance.margin_waterfall",
                        "params": {},
                        "layout": {"pc_cols": 12, "mobile_priority": 1, "mobile_default_rows": 8},
                    }
                ],
            }
        ],
    }
    bad_put = client.put(
        f"/api/workbench/modules/{shared_slug}",
        headers={**session_hdrs, "If-Match": "2"},
        json={"expected_version": 2, "spec": fin_spec},
    )
    assert bad_put.status_code == 422
    atomic_pub = client.post(
        f"/api/workbench/modules/{shared_slug}/publish",
        headers={**session_hdrs, "If-Match": "2"},
        json={
            "expected_version": 2,
            "visibility_scope": "role_shared",
            "allowed_roles": ["boss"],
            "spec": fin_spec,
            "source_prompt": "仅老板看毛利瀑布",
            "change_note": "收紧为仅老板并更换财务组件",
        },
    )
    assert atomic_pub.status_code == 200, atomic_pub.text
    pub_body = atomic_pub.json()
    assert pub_body["module"]["allowed_roles"] == ["boss"]
    assert pub_body["module"]["status"] == "published"
    got = client.get(f"/api/workbench/modules/{shared_slug}", headers=session_hdrs)
    assert got.status_code == 200
    w0 = got.json()["spec"]["sections"][0]["widgets"][0]
    assert w0["dataset_id"] == "finance.margin_waterfall"

    # 7) R6 P2: bleed-stop 路由在 PG16 上严格执行角色隔离（ops -> 403, finance -> 200）
    with Session(admin_engine) as sa, sa.begin():
        create_user_account(
            sa,
            tenant_id=tid,
            username="ops_r6",
            display_name="运营R6",
            role="ops",
            password=pw,
        )
        create_user_account(
            sa,
            tenant_id=tid,
            username="fin_r6",
            display_name="财务R6",
            role="finance",
            password=pw,
        )
    ops_cli = TestClient(app)
    ops_login = ops_cli.post(
        "/api/auth/login",
        json={"tenant_id": tid, "username": "ops_r6", "password": pw},
        headers=session_hdrs,
    )
    assert ops_login.status_code == 200, ops_login.text
    r_ops_bleed = ops_cli.post(
        "/api/workbench/radar/diagnose/bleed-stop",
        json={},
        headers=session_hdrs,
    )
    assert r_ops_bleed.status_code == 403

    fin_cli = TestClient(app)
    fin_login = fin_cli.post(
        "/api/auth/login",
        json={"tenant_id": tid, "username": "fin_r6", "password": pw},
        headers=session_hdrs,
    )
    assert fin_login.status_code == 200, fin_login.text
    r_fin_bleed = fin_cli.post(
        "/api/workbench/radar/diagnose/bleed-stop",
        json={},
        headers=session_hdrs,
    )
    assert r_fin_bleed.status_code == 200, r_fin_bleed.text
