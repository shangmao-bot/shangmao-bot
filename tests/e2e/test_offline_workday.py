"""审计补修 4 复验：企微/模型/数字校验的离线闭环。

用合成消息 + 内存适配器走 HTTP 入口：留言、更正、重复投递、撤回、
本人查明细（越权不可见）、一次数字问答（编造数字回落模板）。
"""

from __future__ import annotations

import hashlib
import os
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api.app import CallbackMessage, create_app
from shangmao.im.gateway import InMemoryAdapter
from shangmao.llm.gateway import LLMGateway
from shangmao.llm.verifier import verify_text
from shangmao.security.egress import DataEgressGuard, EgressContext, EgressPolicy
from shangmao.security.signed_link import sign_detail_link
from shangmao.semantic.answer import answer_question

pytestmark = pytest.mark.e2e

TOKEN = "test-wecom-token-for-signature"


def _sig(ts: str, nonce: str, encrypt: str) -> str:
    return hashlib.sha1("".join(sorted([TOKEN, ts, nonce, encrypt])).encode()).hexdigest()


@pytest.fixture
def im_seed(seed, monkeypatch):
    monkeypatch.setenv("SMB_WECOM_TOKEN", TOKEN)
    monkeypatch.setenv("SMB_LINK_SECRET", "test-link-secret-32bytes-long-enough")
    t = seed.tenant_id
    with seed.session() as s:
        s.execute(
            text("INSERT INTO sync_batches (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                 " VALUES (:t, now(), 'seed', :h)"),
            {"t": t, "h": f"im-{t}"},
        )
        batch = s.execute(text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t"),
                          {"t": t}).scalar()
        cid = s.execute(
            text("INSERT INTO std_customers (tenant_id, name, customer_role, aliases)"
                 " VALUES (:t, '桥西店', 'terminal', '{桥西}') RETURNING customer_id"),
            {"t": t},
        ).scalar()
        s.execute(
            text('WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                 "exporter_name, batch_hash) SELECT CAST(:t AS text), now(), 'test-fixture', "
                 "'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS (SELECT 1 FROM "
                 'sync_batches WHERE tenant_id = CAST(:t AS text)) ON CONFLICT (tenant_id, '
                 'batch_hash) DO NOTHING RETURNING batch_id), _b AS (SELECT batch_id FROM _ins '
                 'UNION ALL SELECT batch_id FROM sync_batches WHERE tenant_id = CAST(:t AS '
                 'text)) INSERT INTO std_assignments (tenant_id, customer_id, rep_user_id, '
                 "valid_from, assignment_source, import_batch_id) VALUES (:t, :c, 'rep-a', "
                 "'2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1))"),
            {"t": t, "c": cid},
        )
        s.execute(
            text("INSERT INTO std_products (tenant_id, sku, name, base_category)"
                 " VALUES (:t, 'P1', '测试奶', '乳品')"),
            {"t": t},
        )
        oid = s.execute(
            text("INSERT INTO std_sales_orders"
                 " (tenant_id, doc_no, business_date, posted_at, billing_customer_id, batch_id)"
                 " VALUES (:t, 'S-217', '2026-11-20', now(), :c, :b) RETURNING order_id"),
            {"t": t, "c": cid, "b": batch},
        ).scalar()
        pid = s.execute(text("SELECT product_id FROM std_products WHERE tenant_id = :t"),
                        {"t": t}).scalar()
        s.execute(
            text("INSERT INTO std_sales_order_lines"
                 " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                 "  trade_unit_price_cents, base_unit, base_qty)"
                 " VALUES (:t, :o, :p, '箱', 2, 10000, '瓶', 24)"),
            {"t": t, "o": oid, "p": pid},
        )
        # 企微身份绑定：WQ-A -> rep-a(sales)；WQ-BOSS -> boss-1(boss)
        s.execute(
            text(
                "DELETE FROM im_user_bindings"
                " WHERE channel = 'wecom_app' AND corp_id = ''"
                "   AND external_user_id IN ('WQ-A', 'WQ-BOSS', 'WQ-OUTSIDER')"
            )
        )
        s.execute(
            text("INSERT INTO im_user_bindings"
                 " (tenant_id, channel, external_user_id, user_id, role) VALUES"
                 " (:t, 'wecom_app', 'WQ-A', 'rep-a', 'sales'),"
                 " (:t, 'wecom_app', 'WQ-BOSS', 'boss-1', 'boss'),"
                 " (:t, 'wecom_app', 'WQ-OUTSIDER', 'rep-x', 'sales')"),
            {"t": t},
        )
        s.commit()
    adapter = InMemoryAdapter()
    app = create_app(im=adapter, decode_callback=CallbackMessage.model_validate_json)

    # 合成登录会话由测试中间件持有，应用读取认证主体。
    @app.middleware("http")
    async def attach_login(request, call_next):
        user = {"session-a": "WQ-A", "session-x": "WQ-OUTSIDER"}.get(
            request.cookies.get("test_session"))
        if user:
            request.scope["user"] = SimpleNamespace(is_authenticated=True, identity=user)
        return await call_next(request)

    client = TestClient(app)
    try:
        yield t, client, adapter
    finally:
        with seed.session() as s:
            s.execute(text("DELETE FROM im_user_bindings WHERE tenant_id = :t"), {"t": t})
            s.commit()


def _post(client, msg_id: str, user: str, body: str):
    ts, nonce = "1732588800", "n1"
    enc = CallbackMessage(msg_id=msg_id, from_user=user, text=body).model_dump_json()
    return client.post(
        f"/im/wecom/callback?msg_signature={_sig(ts, nonce, enc)}&timestamp={ts}&nonce={nonce}",
        json={"encrypt_msg": enc},
    )


class TestOfflineWorkday:
    def test_note_correction_withdraw_and_dedup(self, im_seed):
        _t, client, adapter = im_seed
        # 1. 留言 -> 入档 + 1 行回执进发件箱
        r = _post(client, "m-001", "WQ-A", "桥西店说想再补两箱奶")
        assert r.status_code == 200
        assert "桥西店" in r.json()["reply"]
        assert len(adapter.sent) == 1
        assert "已记到 桥西店" in adapter.sent[0]["text"]
        # 2. 重复投递 -> 幂等，不再发回执
        r2 = _post(client, "m-001", "WQ-A", "桥西店说想再补两箱奶")
        assert r2.status_code == 200
        assert len(adapter.sent) == 1
        # 3. 改店 -> 更正回执
        r3 = _post(client, "m-002", "WQ-A", "改桥西店")
        assert "已改记到 桥西店" in r3.json()["reply"]
        # 4. 撤回 -> 状态撤回
        r4 = _post(client, "m-003", "WQ-A", "撤回")
        assert "已撤回" in r4.json()["reply"]

    def test_bad_signature_rejected(self, im_seed):
        _, client, _ = im_seed
        r = client.post(
            "/im/wecom/callback?msg_signature=bad&timestamp=1&nonce=1",
            json={"msg_id": "m-x", "from_user": "WQ-A", "text": "hi", "encrypt_msg": ""},
        )
        assert r.status_code == 401

    def test_unbound_user_rejected(self, im_seed):
        _, client, _ = im_seed
        r = _post(client, "m-404", "WQ-NOBODY", "你好")
        assert r.status_code == 403

    def test_detail_page_respects_rls(self, im_seed):
        _t, client, _ = im_seed
        link = sign_detail_link("https://bot.local/d", "sales_order:S-217", ttl_seconds=300)
        from urllib.parse import parse_qs, urlparse

        qs = parse_qs(urlparse(link).query)
        params = {"doc": qs["doc"][0], "exp": qs["exp"][0], "sig": qs["sig"][0]}
        # 归属业务员可见
        client.cookies.set("test_session", "session-a")
        r = client.get("/d", params=params)
        assert r.status_code == 200
        assert r.json()["detail"]["doc_no"] == "S-217"
        # 未绑定/越权用户不可见（rep-x 无归属 -> 404）
        assert client.get("/d", params=params).status_code == 410
        client.cookies.set("test_session", "session-x")
        r2 = client.get("/d", params=params)
        assert r2.status_code == 404
        # 篡改签名 -> 403
        bad = dict(params, doc="sales_order:S-999")
        r3 = client.get("/d", params=bad)
        assert r3.status_code == 403


class FakeGateway(LLMGateway):
    def __init__(self, reply: str) -> None:
        self.reply = reply

    def chat(self, messages, *, temperature: float = 0.0) -> str:
        return self.reply


class TestAnswerPipeline:
    def test_fabricated_number_falls_back_to_template(self, im_seed):
        t, _, _ = im_seed
        from shangmao.db.engine import make_engine
        from shangmao.db.session import rls_session

        engine = make_engine(os.environ["SMB_DATABASE_URL"])
        guard = DataEgressGuard(EgressPolicy.from_dict(
            {"deny_fields": {"llm": ["unit_cost_cents"]}}))
        with rls_session(t, "boss-1", "boss", engine=engine) as s:
            ans = answer_question(
                s, template_name="period_net_sales",
                params={"period_start": "2026-11-01", "period_end": "2026-12-01"},
                footnote_obj="全公司", footnote_caliber="净销售额",
                footnote_period="2026-11", cutoff_at="2026-11-25 08:00",
                guard=guard,
                gateway=FakeGateway("这个月净销售额大概 888.00 元。"),  # 编造数字
            )
            assert ans.source == "template"  # 校验不过 -> 回落模板
            assert "200.00 元" in ans.text
            assert "888" not in ans.text
            assert ans.text.endswith("[全公司 | 净销售额 | 2026-11 | 截数 2026-11-25 08:00]")

    def test_verifier_accepts_date_objects(self):
        """审计发现：真实查询返回的 date 对象曾被误判无出处。"""
        out = verify_text("订单日是 2026-11-20。", [{"business_date": date(2026, 11, 20)}])
        assert out.ok, out.unverified

    def test_verifier_blocks_unit_confusion(self):
        """数量 2 箱不能因为金额里有 2 元就算有出处。"""
        out = verify_text("客户买了 2 箱。", [{"amount_cents": 200}])
        assert not out.ok

    def test_egress_masks_nested_fields(self):
        """审计发现：掩码只管顶层字段。"""
        guard = DataEgressGuard(EgressPolicy.from_dict(
            {"deny_fields": {"llm": ["unit_cost_cents"]}}))
        payload = {"order": {"doc_no": "S-1", "unit_cost_cents": 500,
                             "contact": {"phone": "13812345678"}},
                   "lines": [{"sku": "P1", "unit_cost_cents": 300}]}
        result = guard.filter(payload, EgressContext.LLM)
        assert "unit_cost_cents" not in result.payload["order"]
        assert result.payload["order"]["contact"]["phone"] == "138****"
        assert "unit_cost_cents" not in result.payload["lines"][0]
