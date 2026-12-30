"""V2-WO-04.5 产品全链路入口接线契约与端到端测试。

覆盖五大产品入口与红线门禁：
1. FastAPI `/v2` + `/api/v2/*`（5 岗位 RLS、CSRF、Demo 只读、锁文件 Fail-Closed）；
2. 企微回调 `/im/wecom/callback` V2 命令（幂等防重放 + V1.2 留言零回归）；
3. 调度器 `create_scheduler` 与 `run_v2_daily_patrol_cycle`（信号幂等 + Fail-Closed 推送）；
4. 语义注册表 4 个 V2 模板 + `answer_question` 洞见卡隔离挂载 + 含成本模板永不出网；
5. CLI `smb v2` 全部 8 个子命令（含岗位权限阻断与 JSON 输出）。
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.actions.loop import create_action_from_signal, upsert_signal_event
from shangmao.api.app import CallbackMessage, create_app
from shangmao.api.cockpit_auth import contains_sensitive_sales_keys
from shangmao.cli import main as cli_main
from shangmao.eval_v2.toggle_and_holdout import FACT_FRAMING_DELIMITER
from shangmao.finance.v2_wave1 import upsert_v2_fee_entry
from shangmao.im.gateway import IMGateway
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.knowledge.v2_insight_cards import load_insight_card_library
from shangmao.llm.gateway import LLMGateway
from shangmao.reconcile.safety_floor import SafetyFloorAlert, SafetyFloorReport
from shangmao.scheduler.jobs import (
    V2_PATROL_JOB_ID,
    create_scheduler,
    run_v2_daily_patrol,
    run_v2_daily_patrol_cycle,
)
from shangmao.semantic.answer import (
    INSIGHT_FRAMING_DELIMITER,
    answer_question,
    render_template_answer,
)
from shangmao.semantic.registry import run_query
from shangmao.v2_config.compiler import ConfigCandidate, compile_config, write_lock_file
from shangmao.v2_runtime import V2RuntimeContext, sanitize_safety_floor_for_role

pytestmark = pytest.mark.contract

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SAMPLE_INSIGHT_CARDS = (
    _REPO_ROOT / "configs_v2" / "insight_cards" / "sample_licensed_cards.yaml"
)
_AS_OF = date(2026, 11, 20)


class _MemoryIM(IMGateway):
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    def verify_callback(
        self, msg_signature: str, timestamp: str, nonce: str, encrypt_msg: str
    ) -> bool:
        return True

    def send_text(self, tenant_id: str, to_user: str, body: str) -> None:
        self.sent.append((tenant_id, to_user, body))

    def send_card(self, tenant_id: str, to_user: str, card: dict[str, Any]) -> None:
        self.sent.append((tenant_id, to_user, json.dumps(card, ensure_ascii=False)))


class _CountingGateway(LLMGateway):
    def __init__(self, reply: str = "期间净销售额 100.00 元。") -> None:
        super().__init__(
            base_url="http://127.0.0.1:9999",
            model="stub",
            api_key="stub",
            allow_external_calls=True,
        )
        self.calls: list[list[dict[str, str]]] = []
        self._reply = reply

    def chat(self, messages: list[dict[str, str]]) -> str:
        self.calls.append(messages)
        return self._reply


def _basic_auth(user: str, password: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _wecom_sig(token: str, ts: str, nonce: str, enc: str) -> str:
    return hashlib.sha1("".join(sorted([token, ts, nonce, enc])).encode("utf-8")).hexdigest()


def _seed_v2_wiring_tenant(seed) -> dict[str, Any]:
    """造齐基期/当期订单（含成本）、负库存、欠款、费用台账、业务员分配与企微绑定。"""
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        imp = import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"v2w-{t}",
                data_cutoff_at="2026-11-20T23:59:59+08:00",
                exporter_name="erp-v2-wiring",
                source_system="erp-v2-wiring",
                tables={
                    "customers": [
                        {"external_code": "C1", "name": "东线门店甲", "customer_role": "terminal"},
                        {"external_code": "C2", "name": "西线门店乙", "customer_role": "terminal"},
                    ],
                    "products": [
                        {
                            "sku": "SKU-A",
                            "name": "绿茶箱装",
                            "base_category": "茶饮",
                            "unit_cost": "30.00",
                        },
                        {
                            "sku": "SKU-B",
                            "name": "果汁箱装",
                            "base_category": "果汁",
                            "unit_cost": "40.00",
                        },
                    ],
                    "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                    "sales_orders": [
                        {
                            "doc_no": "SO-BASE-1",
                            "business_date": "2026-10-10",
                            "customer_name": "东线门店甲",
                        },
                        {
                            "doc_no": "SO-CUR-1",
                            "business_date": "2026-11-10",
                            "customer_name": "东线门店甲",
                        },
                        {
                            "doc_no": "SO-CUR-2",
                            "business_date": "2026-11-12",
                            "customer_name": "西线门店乙",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": "SO-BASE-1",
                            "line_no": "1",
                            "sku": "SKU-A",
                            "trade_unit": "箱",
                            "trade_qty": "10",
                            "trade_unit_price": "50.00",
                            "base_unit": "箱",
                            "base_qty": "10",
                            "unit_cost": "30.00",
                        },
                        {
                            "doc_no": "SO-CUR-1",
                            "line_no": "1",
                            "sku": "SKU-A",
                            "trade_unit": "箱",
                            "trade_qty": "12",
                            "trade_unit_price": "55.00",
                            "base_unit": "箱",
                            "base_qty": "12",
                            "unit_cost": "30.00",
                        },
                        {
                            "doc_no": "SO-CUR-2",
                            "line_no": "1",
                            "sku": "SKU-B",
                            "trade_unit": "箱",
                            "trade_qty": "10",
                            "trade_unit_price": "60.00",
                            "base_unit": "箱",
                            "base_qty": "10",
                            "unit_cost": "40.00",
                        },
                    ],
                    "inventory_snapshots": [
                        {
                            "snapshot_date": "2026-11-20",
                            "warehouse_name": "主仓",
                            "sku": "SKU-A",
                            "on_hand": "-80",
                            "allocated": "0",
                            "available": "-80",
                        }
                    ],
                },
            ),
        )
        cust_rows = (
            s.execute(
                text(
                    "SELECT customer_id, external_code FROM std_customers"
                    " WHERE tenant_id = :t ORDER BY external_code"
                ),
                {"t": t},
            )
            .mappings()
            .all()
        )
        cust_map = {str(r["external_code"]): int(r["customer_id"]) for r in cust_rows}
        # 分配业务员与企微绑定
        s.execute(
            text(
                'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                "exporter_name, batch_hash) SELECT CAST(:t AS text), now(), 'test-fixture', "
                "'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS (SELECT 1 FROM "
                'sync_batches WHERE tenant_id = CAST(:t AS text)) ON CONFLICT (tenant_id, '
                'batch_hash) DO NOTHING RETURNING batch_id), _b AS (SELECT batch_id FROM _ins '
                'UNION ALL SELECT batch_id FROM sync_batches WHERE tenant_id = CAST(:t AS '
                'text)) INSERT INTO std_assignments (tenant_id, customer_id, rep_user_id, '
                "valid_from, assignment_source, import_batch_id) VALUES (:t, :c1, 'rep-a', "
                "'2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1)), (:t, :c2, "
                "'rep-b', '2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1))"
            ),
            {"t": t, "c1": cust_map["C1"], "c2": cust_map["C2"]},
        )
        s.execute(
            text(
                "INSERT INTO im_user_bindings (tenant_id, channel, external_user_id, user_id, role)"
                " VALUES (:t, 'wecom_app', :eb, 'u-boss', 'boss'),"
                "        (:t, 'wecom_app', :ef, 'u-fin', 'finance'),"
                "        (:t, 'wecom_app', :ea, 'rep-a', 'sales'),"
                "        (:t, 'wecom_app', :eb2, 'rep-b', 'sales')"
            ),
            {
                "t": t,
                "eb": f"wx-boss-{t}",
                "ef": f"wx-fin-{t}",
                "ea": f"wx-rep-a-{t}",
                "eb2": f"wx-rep-b-{t}",
            },
        )
        # 补齐 2026-10 ~ 2026-11 三域完整覆盖记录，使 L1 毛利瀑布可计算
        s.execute(
            text(
                "INSERT INTO sync_batch_coverage"
                " (tenant_id, batch_id, domain, business_date, status, reason)"
                " SELECT :t, :b, d.dom, gs::date, 'complete', 'test_seed'"
                " FROM generate_series(DATE '2026-10-01', DATE '2026-11-30', interval '1 day') gs"
                " CROSS JOIN (VALUES ('returns'), ('cost'), ('sales_lines')) AS d(dom)"
            ),
            {"t": t, "b": imp.batch_id},
        )
        # 补一笔已确认回款单用于 Level A 核验关闭，并确认订单行成本落库
        s.execute(
            text(
                "UPDATE std_sales_order_lines l SET unit_cost_cents = 3000"
                " FROM std_sales_orders o"
                " WHERE l.order_id = o.order_id AND o.tenant_id = :t"
                "   AND l.unit_cost_cents IS NULL"
            ),
            {"t": t},
        )
        sh_today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        sh_posted = datetime(
            sh_today.year, sh_today.month, sh_today.day, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai")
        )
        s.execute(
            text(
                "INSERT INTO std_payments (tenant_id, doc_no, business_date, posted_at,"
                " customer_id, amount_cents, batch_id)"
                " VALUES (:t, 'PAY-2026-1118', :biz_dt, :posted_at,"
                " :c1, 20000, :b)"
            ),
            {
                "t": t,
                "biz_dt": sh_today,
                "posted_at": sh_posted,
                "c1": cust_map["C1"],
                "b": imp.batch_id,
            },
        )
    return {"tenant_id": t, "c1": cust_map["C1"], "c2": cust_map["C2"]}


def _compile_test_lock(tenant_id: str, out_dir: Path, *, cloud: bool = False) -> Path:
    mode = (
        "local_db_masked_domestic_api"
        if cloud
        else "pure_on_premise_template_only"
    )
    compiled = compile_config(
        tenant_id,
        [
            ConfigCandidate(
                key="security.deployment_mode",
                value=mode,
                layer="L1_security_and_safety_floor",
                source="test",
                signoff_owner="owner_boss",
                evidence_ref="DOC-SEC-2026-01",
            ),
            ConfigCandidate(
                key="expression.role_knobs",
                value={"daily_push_cap": 2, "language_style": "plain_vernacular"},
                layer="L5_role_expression",
                source="test",
            ),
        ],
        available_evidence_refs=frozenset({"DOC-SEC-2026-01"}),
        allowed_signoff_owners=frozenset({"owner_boss"}),
        as_of_date=_AS_OF,
    )
    return write_lock_file(compiled, out_dir)


class TestV2ApiAndRoleGuards:
    def test_v2_shell_and_role_matrix_and_action_lifecycle(
        self, seed, as_role, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("SMB_LOCAL_PASSWORD", "pw-v2")
        monkeypatch.setenv("SMB_DEMO_MODE", "1")
        monkeypatch.setenv("SMB_LINK_SECRET", "v2-test-secret-0123456789-synthetic-")
        info = _seed_v2_wiring_tenant(seed)
        t, c1 = info["tenant_id"], info["c1"]

        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()

        # 写入凭据台账 + 一条信号与两条分配给不同业务员的行动
        with as_role(t, "u-boss", "boss") as s:
            upsert_v2_fee_entry(
                s,
                t,
                "2026-11",
                "厂家甲",
                "11月陈列补贴",
                receivable_cents=10000,
                confirmed_comp_cents=10000,
                advanced_cents=10000,
                unique_offset_target="platform_or_promo_expense",
                voucher_no="V-2026-11-01",
                voucher_amount_cents=10000,
                campaign_id="CMP-11",
            )
            sig = upsert_signal_event(
                s,
                t,
                dedup_key=f"sig-c1-{t}",
                signal_code="sf_01",
                entity_type="customer",
                entity_id=str(c1),
                billing_customer_id=c1,
                rep_user_id="rep-a",
                severity="critical",
                title="东线门店甲欠款 600000 cents 超限",
                detail="结算主体 东线门店甲 有欠款 600000 cents 且存在超过账期的订单",
                amount_cents=600000,
                evidence_docs=["SO-CUR-1"],
            )
            act_sales_a = create_action_from_signal(
                s,
                t,
                signal_id=sig.signal_id,
                card_id="SC-07",
                selected_option="opt_credit_hold_review",
                owner_user_id="rep-a",
                owner_role_override="sales",
                billing_customer_id=c1,
                due_date=date(2026, 11, 25),
                as_of_date=_AS_OF,
            )
            sig2 = upsert_signal_event(
                s,
                t,
                dedup_key=f"sig-c2-{t}",
                signal_code="sf_03",
                entity_type="warehouse",
                entity_id="主仓",
                severity="critical",
                title="主仓绿茶负库存异常",
                detail="账面负库存 -80 箱",
                amount_cents=240000,
                evidence_docs=["SKU-A"],
            )

        # 1) Boss 视角全量路由可用
        boss_app = create_app(config_dir=cfg_dir, local_identity=(t, "u-boss", "boss"))
        boss_client = TestClient(boss_app)
        hdr_boss = _basic_auth("u-boss", "pw-v2")
        hdr_boss_csrf = {**hdr_boss, "X-SMB-CSRF": "1"}

        home_resp = boss_client.get("/", headers=hdr_boss)
        assert home_resp.status_code == 200
        assert "/v2" in home_resp.text

        v2_page = boss_client.get("/v2", headers=hdr_boss)
        assert v2_page.status_code == 200
        assert "/static/v2/v2_app.js" in v2_page.text
        v2_js = boss_client.get("/static/v2/v2_app.js")
        assert v2_js.status_code == 200
        assert "escHtml(" in v2_js.text

        wf = boss_client.get(
            "/api/v2/gross-margin-waterfall",
            params={"baseline_period": "2026-10", "current_period": "2026-11"},
            headers=hdr_boss,
        )
        assert wf.status_code == 200
        wf_json = wf.json()
        assert wf_json["computable"] is True
        assert (
            wf_json["scale_effect_cents"]
            + wf_json["mix_effect_cents"]
            + wf_json["margin_rate_effect_cents"]
            == wf_json["delta_gross_margin_cents"]
        )
        assert "summary_text" in wf_json

        va = boss_client.get(
            "/api/v2/finance/voucher-audit",
            params={"period": "2026-11", "gross_profit_one_cents": 50000},
            headers=hdr_boss,
        )
        assert va.status_code == 200
        assert va.json()["voucher_conservation"]["audited_voucher_count"] >= 1
        assert va.json()["double_counting"]["violation_count"] == 0

        roi = boss_client.get(
            "/api/v2/finance/self-funded-roi",
            params={
                "campaign_id": "CMP-11",
                "campaign_period": "2026-11",
                "baseline_period": "2026-10",
            },
            headers=hdr_boss,
        )
        assert roi.status_code == 200
        assert roi.json()["campaign_id"] == "CMP-11"

        sf_res = boss_client.get(
            "/api/v2/health/safety-floor",
            params={"as_of_date": _AS_OF.isoformat()},
            headers=hdr_boss,
        )
        assert sf_res.status_code == 200
        assert len(sf_res.json()["alerts"]) >= 1

        md_res = boss_client.get(
            "/api/v2/health/master-dirty",
            params={"as_of_date": _AS_OF.isoformat()},
            headers=hdr_boss,
        )
        assert md_res.status_code == 200
        assert "findings" in md_res.json()

        # 缺 CSRF / 跨站 Origin 必须 403
        no_csrf = boss_client.post(
            "/api/v2/actions",
            headers=hdr_boss,
            json={
                "signal_id": sig2.signal_id,
                "card_id": "SC-09",
                "selected_option": "opt_spot_inventory_count",
                "owner_user_id": "u-ops",
                "due_date": "2026-11-26",
                "as_of_date": _AS_OF.isoformat(),
            },
        )
        assert no_csrf.status_code == 403
        bad_origin = boss_client.post(
            "/api/v2/actions",
            headers={**hdr_boss, "Origin": "https://evil.example"},
            json={
                "signal_id": sig2.signal_id,
                "card_id": "SC-09",
                "selected_option": "opt_spot_inventory_count",
                "owner_user_id": "u-ops",
                "due_date": "2026-11-26",
                "as_of_date": _AS_OF.isoformat(),
            },
        )
        assert bad_origin.status_code == 403

        # Boss 创建行动 -> 空白 reason 忽略 422 -> 合法 reason 忽略成功
        created = boss_client.post(
            "/api/v2/actions",
            headers=hdr_boss_csrf,
            json={
                "signal_id": sig2.signal_id,
                "card_id": "SC-09",
                "selected_option": "opt_spot_inventory_count",
                "owner_user_id": "u-boss",
                "owner_role_override": "boss",
                "due_date": "2026-11-26",
                "as_of_date": _AS_OF.isoformat(),
            },
        )
        assert created.status_code == 200
        boss_act_id = created.json()["action_id"]

        bad_ign = boss_client.post(
            f"/api/v2/actions/{boss_act_id}/ignore",
            headers=hdr_boss_csrf,
            json={"reason": "   ", "as_of_date": _AS_OF.isoformat()},
        )
        assert bad_ign.status_code == 422

        ok_ign = boss_client.post(
            f"/api/v2/actions/{boss_act_id}/ignore",
            headers=hdr_boss_csrf,
            json={"reason": "盘点已合并到月底全盘", "as_of_date": _AS_OF.isoformat()},
        )
        assert ok_ign.status_code == 200
        assert ok_ign.json()["status"] == "rejected"

        # 2) Ops 角色渗透：能看安全带/脏数据，不能看毛利瀑布/财务（403）
        ops_client = TestClient(create_app(config_dir=cfg_dir, local_identity=(t, "u-ops", "ops")))
        hdr_ops = _basic_auth("u-ops", "pw-v2")
        assert ops_client.get("/api/v2/health/safety-floor", headers=hdr_ops).status_code == 200
        assert (
            ops_client.get(
                "/api/v2/gross-margin-waterfall",
                params={"baseline_period": "2026-10", "current_period": "2026-11"},
                headers=hdr_ops,
            ).status_code
            == 403
        )
        assert (
            ops_client.get(
                "/api/v2/finance/voucher-audit",
                params={"period": "2026-11"},
                headers=hdr_ops,
            ).status_code
            == 403
        )

        # 3) Sales 角色渗透：仅看本人今日要办（剥离 amount_cents/敏感键）并确认自己行动，其余 403
        sales_a_client = TestClient(
            create_app(config_dir=cfg_dir, local_identity=(t, "rep-a", "sales"))
        )
        hdr_sa = _basic_auth("rep-a", "pw-v2")
        hdr_sa_csrf = {**hdr_sa, "X-SMB-CSRF": "1"}
        assert sales_a_client.get("/api/v2/health/safety-floor", headers=hdr_sa).status_code == 403
        assert sales_a_client.get("/api/v2/health/master-dirty", headers=hdr_sa).status_code == 403
        assert (
            sales_a_client.get(
                "/api/v2/gross-margin-waterfall",
                params={"baseline_period": "2026-10", "current_period": "2026-11"},
                headers=hdr_sa,
            ).status_code
            == 403
        )
        assert (
            sales_a_client.post(
                "/api/v2/actions",
                headers=hdr_sa_csrf,
                json={
                    "signal_id": sig.signal_id,
                    "card_id": "SC-01",
                    "selected_option": "opt_rep_call",
                    "owner_user_id": "rep-a",
                    "due_date": "2026-11-26",
                },
            ).status_code
            == 403
        )

        sa_todos = sales_a_client.get(
            "/api/v2/today-actions",
            params={"as_of_date": _AS_OF.isoformat(), "daily_push_cap": 99},
            headers=hdr_sa,
        )
        assert sa_todos.status_code == 200
        sa_body = sa_todos.json()
        assert sa_body["effective_push_cap"] <= 3
        assert contains_sensitive_sales_keys(sa_body) == []
        for it in sa_body["items"]:
            assert "amount_cents" not in it
            assert "600000" not in str(it.get("detail") or "")
            assert "600000" not in str(it.get("title") or "")

        # rep-a 确认本人行动成功，rep-b 越权确认 rep-a 行动必须失败
        ack_a = sales_a_client.post(
            f"/api/v2/actions/{act_sales_a.action_id}/ack",
            headers=hdr_sa_csrf,
            json={"as_of_date": _AS_OF.isoformat()},
        )
        assert ack_a.status_code == 200
        assert ack_a.json()["status"] == "in_progress"

        sales_b_client = TestClient(
            create_app(config_dir=cfg_dir, local_identity=(t, "rep-b", "sales"))
        )
        ack_b = sales_b_client.post(
            f"/api/v2/actions/{act_sales_a.action_id}/ack",
            headers={**_basic_auth("rep-b", "pw-v2"), "X-SMB-CSRF": "1"},
            json={"as_of_date": _AS_OF.isoformat()},
        )
        assert ack_b.status_code in (403, 404, 422)

        # Finance 通过 Level A 真实回款单核验关闭该行动（锚定上海当日防 30 天窗过期）
        sh_verify_day = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
        fin_client = TestClient(
            create_app(config_dir=cfg_dir, local_identity=(t, "u-fin", "finance"))
        )
        close_res = fin_client.post(
            f"/api/v2/actions/{act_sales_a.action_id}/verify-close",
            headers={**_basic_auth("u-fin", "pw-v2"), "X-SMB-CSRF": "1"},
            json={
                "as_of_date": sh_verify_day,
                "evidence": {
                    "confidence_tier": "level_a_erp_fact",
                    "doc_type": "payment",
                    "erp_doc_nos": ["PAY-2026-1118"],
                    "verified_at": sh_verify_day,
                },
            },
        )
        assert close_res.status_code == 200
        assert close_res.json()["action"]["status"] == "verified_closed"
        assert close_res.json()["signal_closed"] is True

        # Demo 模式禁止写入
        demo_ack = boss_client.post(
            f"/api/v2/actions/{act_sales_a.action_id}/ack?demo=1",
            headers={"X-SMB-CSRF": "1"},
            json={"as_of_date": _AS_OF.isoformat()},
        )
        assert demo_ack.status_code == 403

        # 4) 锁文件解释单：无锁 -> 编译锁 -> 篡改锁 Fail-Closed (500) -> 断链符号链接 (500)
        unconf = boss_client.get("/api/v2/config/explanation", headers=hdr_boss)
        assert unconf.status_code == 200
        assert unconf.json()["configured"] is False

        tenant_lock_dir = cfg_dir / t
        lock_file = _compile_test_lock(t, tenant_lock_dir)
        boss_exp = boss_client.get("/api/v2/config/explanation", headers=hdr_boss)
        assert boss_exp.status_code == 200
        assert boss_exp.json()["configured"] is True

        sales_exp = sales_a_client.get("/api/v2/config/explanation", headers=hdr_sa)
        assert sales_exp.status_code == 200
        assert contains_sensitive_sales_keys(sales_exp.json()) == []
        assert "unit_cost" not in sales_exp.json()["markdown"]

        # 篡改锁文件真实字段值（例如偷改为云端出网）必须 500 阻断
        lock_file.write_text(
            lock_file.read_text(encoding="utf-8").replace(
                "pure_on_premise_template_only", "local_db_masked_domestic_api"
            ),
            encoding="utf-8",
        )
        assert boss_client.get("/api/v2/config/explanation", headers=hdr_boss).status_code == 500
        assert boss_client.get("/api/v2/today-actions", headers=hdr_boss).status_code == 500

        # 断链符号链接也必须 500 阻断（绝不静默退回 V1.2）
        lock_file.unlink()
        lock_file.symlink_to(tmp_path / "nonexistent_target.yaml")
        assert boss_client.get("/api/v2/config/explanation", headers=hdr_boss).status_code == 500

        # Codex P2-1：其他租户的合法锁文件绝不可被当前租户复用（500 阻断）
        lock_file.unlink()
        _compile_test_lock("other-tenant-999", tenant_lock_dir)
        assert boss_client.get("/api/v2/config/explanation", headers=hdr_boss).status_code == 500
        assert boss_client.get("/api/v2/today-actions", headers=hdr_boss).status_code == 500

        # Codex P1-3：ops 不可通过安全带接口看到 finance_private 告警或 sf_06 单位成本/亏损金额
        synth_report = SafetyFloorReport(
            as_of_date=_AS_OF,
            alerts=[
                SafetyFloorAlert(
                    invariant_id="sf_01_ar_overdue_or_credit_breach",
                    severity="critical",
                    delivery_channel="finance_private",
                    title="应收超限",
                    detail="客户欠款 600000 cents",
                    amount_cents=600000,
                    billing_customer_id=None,
                    evidence_docs=(),
                    missing_data_disclosure=None,
                ),
                SafetyFloorAlert(
                    invariant_id="sf_06_verified_cost_inversion_and_near_expiry",
                    severity="critical",
                    delivery_channel="finance_and_ops_private",
                    title="成本倒挂",
                    detail=(
                        "订单 SYNTH-1 成本倒挂：售价 100 cents < 成本 200 cents，行亏损 100 cents"
                    ),
                    amount_cents=100,
                    billing_customer_id=None,
                    evidence_docs=(),
                    missing_data_disclosure=None,
                ),
            ],
            disclosures=[],
        )
        ops_filtered = sanitize_safety_floor_for_role(synth_report, "ops")
        assert len(ops_filtered.alerts) == 1
        assert ops_filtered.alerts[0].invariant_id.startswith("sf_06")
        assert ops_filtered.alerts[0].amount_cents is None
        assert "200 cents" not in ops_filtered.alerts[0].detail
        assert "100 cents" not in ops_filtered.alerts[0].detail
        with pytest.raises(PermissionError):
            sanitize_safety_floor_for_role(synth_report, "sales")


class TestWeComV2CommandsAndPatrol:
    def test_wecom_v2_commands_idempotency_and_v12_note_regression(
        self, seed, as_role, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("SMB_WECOM_TOKEN", "tok-v2-cmd")
        info = _seed_v2_wiring_tenant(seed)
        t, c1 = info["tenant_id"], info["c1"]
        with as_role(t, "u-boss", "boss") as s:
            sig = upsert_signal_event(
                s,
                t,
                dedup_key=f"wx-sig-{t}",
                signal_code="sf_01",
                entity_type="customer",
                entity_id=str(c1),
                billing_customer_id=c1,
                rep_user_id="rep-a",
                severity="critical",
                title="企微测试欠款提醒",
                detail="需回访",
                evidence_docs=["SO-CUR-1"],
            )
            act = create_action_from_signal(
                s,
                t,
                signal_id=sig.signal_id,
                card_id="SC-07",
                selected_option="opt_credit_hold_review",
                owner_user_id="rep-a",
                owner_role_override="sales",
                billing_customer_id=c1,
                due_date=date(2026, 12, 10),
                as_of_date=_AS_OF,
            )

        im = _MemoryIM()
        decoded_map: dict[str, CallbackMessage] = {}
        app = create_app(im=im, decode_callback=lambda enc: decoded_map[enc])
        client = TestClient(app)

        def _send(enc_key: str, msg_id: str, from_user: str, text_body: str) -> dict[str, Any]:
            decoded_map[enc_key] = CallbackMessage(
                msg_id=msg_id, from_user=from_user, text=text_body
            )
            ts, nonce = "1700000000", "n1"
            sig_hex = _wecom_sig("tok-v2-cmd", ts, nonce, enc_key)
            resp = client.post(
                "/im/wecom/callback",
                params={"msg_signature": sig_hex, "timestamp": ts, "nonce": nonce},
                json={"encrypt_msg": enc_key},
            )
            assert resp.status_code == 200
            return resp.json()

        # 1) /today 与 /safety（sales 拒看安全带，boss 可看）
        r_today = _send("e1", "m-today-1", f"wx-rep-a-{t}", "今日要办")
        assert f"行动#{act.action_id}" in r_today["reply"]
        r_safe_sales = _send("e2", "m-safe-s", f"wx-rep-a-{t}", "/safety")
        assert "无权" in r_safe_sales["reply"]
        r_safe_boss = _send("e3", "m-safe-b", f"wx-boss-{t}", "资金安全带")
        assert "资金安全带" in r_safe_boss["reply"]

        # 2) /ack 成功 + 重放同一 msg_id 被幂等拦截不重复推送
        sent_before = len(im.sent)
        r_ack1 = _send("e4", "m-ack-1", f"wx-rep-a-{t}", f"/ack {act.action_id}")
        assert "已确认接手" in r_ack1["reply"]
        assert len(im.sent) == sent_before + 1
        r_ack_dup = _send("e4", "m-ack-1", f"wx-rep-a-{t}", f"/ack {act.action_id}")
        assert r_ack_dup["reply"] == ""
        assert len(im.sent) == sent_before + 1

        # 3) 普通留言走回 V1.2 handle_note_message（零回归）
        r_note = _send("e5", "m-note-1", f"wx-rep-a-{t}", "东线门店甲今天暂缓要货")
        assert "已记" in r_note["reply"] or "门店" in r_note["reply"]

    def test_scheduler_v2_patrol_cycle_and_fail_closed_push(self, seed, app_engine):
        info = _seed_v2_wiring_tenant(seed)
        t = info["tenant_id"]

        # 调度器可选注册 08:15 巡检任务
        sched = create_scheduler(v2_patrol=lambda: None, v2_patrol_hour=8)
        job = sched.get_job(V2_PATROL_JOB_ID)
        assert job is not None

        im = _MemoryIM()
        # 未配置接收人时 Fail-Closed：0 推送，但信号落库
        res1 = run_v2_daily_patrol_cycle(
            t,
            _AS_OF,
            patrol_user_id="u-fin",
            patrol_role="finance",
            im=im,
            recipients_by_role=None,
            engine=app_engine,
        )
        assert res1["safety_alert_count"] >= 1
        assert len(res1["upserted_signal_ids"]) >= 1
        assert res1["pushed_count"] == 0
        assert len(im.sent) == 0

        # 配置接收人后，Tx1 提交后 Tx2 可立刻按各自 RLS 推送，且重复跑幂等不增信号
        res2 = run_v2_daily_patrol_cycle(
            t,
            _AS_OF,
            patrol_user_id="u-fin",
            patrol_role="finance",
            im=im,
            recipients_by_role={"boss": ["u-boss"], "sales": ["rep-a"]},
            daily_push_cap=10,
            engine=app_engine,
        )
        assert set(res2["upserted_signal_ids"]) == set(res1["upserted_signal_ids"])
        assert res2["pushed_count"] >= 1
        assert any(u == "u-boss" for _t, u, _txt in im.sent)

        # Codex P2-3：单事务入口 run_v2_daily_patrol 禁止未提交前另开连接推送
        from shangmao.db.session import rls_session

        with (
            rls_session(t, "u-fin", "finance", engine=app_engine) as s,
            pytest.raises(ValueError, match="run_v2_daily_patrol_cycle"),
        ):
            run_v2_daily_patrol(
                s,
                t,
                _AS_OF,
                im=im,
                recipients_by_role={"boss": ["u-boss"]},
            )


class TestSemanticInsightAndCliWiring:
    def test_semantic_v2_templates_and_insight_framing_and_llm_fail_closed(
        self, seed, as_role, tmp_path: Path
    ):
        info = _seed_v2_wiring_tenant(seed)
        t = info["tenant_id"]

        # sales 调用敏感模板必须抛 PermissionError
        with as_role(t, "rep-a", "sales") as s:
            for tpl, params in (
                (
                    "v2_gross_margin_waterfall",
                    {"baseline_period": "2026-10", "current_period": "2026-11"},
                ),
                ("v2_safety_floor", {"as_of_date": _AS_OF.isoformat()}),
                ("v2_master_dirty_scan", {"as_of_date": _AS_OF.isoformat()}),
            ):
                with pytest.raises(PermissionError):
                    run_query(s, tpl, params)

        # 含成本毛利瀑布在云端模式下也绝不调外部 LLM（未入 V2_ANSWER_TOOL_SCHEMAS）
        lock_path = _compile_test_lock(t, tmp_path / t, cloud=True)
        import yaml

        v2_rt = V2RuntimeContext.from_lock_doc(yaml.safe_load(lock_path.read_text("utf-8")))
        assert not v2_rt.is_pure_on_premise
        gw = _CountingGateway()
        lib = load_insight_card_library(_SAMPLE_INSIGHT_CARDS, as_of_date=_AS_OF)

        with as_role(t, "u-boss", "boss") as s:
            # Codex P1-1：即使未传 v2_runtime 与 guard，含成本/脏客户模板也绝不可进入 LLM 网关
            gw_no_rt = _CountingGateway()
            for local_tpl, local_params in (
                (
                    "v2_gross_margin_waterfall",
                    {"baseline_period": "2026-10", "current_period": "2026-11"},
                ),
                ("v2_master_dirty_scan", {"as_of_date": _AS_OF.isoformat()}),
            ):
                ans_local = answer_question(
                    s,
                    template_name=local_tpl,
                    params=local_params,
                    footnote_obj="全公司",
                    footnote_caliber="本地确定性模板",
                    footnote_period="2026-11",
                    cutoff_at="2026-11-20",
                    gateway=gw_no_rt,
                    v2_runtime=None,
                    guard=None,
                )
                assert ans_local.source == "template"
                assert len(gw_no_rt.calls) == 0

            # Codex P2-2：安全带 0 告警但含缺失披露时绝不可误报“检查通过”
            inc_text = render_template_answer(
                "v2_safety_floor",
                [
                    {
                        "alert_count": 0,
                        "all_checks_verified": False,
                        "alerts": [],
                        "disclosures": ["sf_01 应收快照表为空，不视为平安"],
                    }
                ],
                "（注脚）",
            )
            assert "检查通过" not in inc_text
            assert "不视为平安" in inc_text

            ans_off = answer_question(
                s,
                template_name="v2_gross_margin_waterfall",
                params={"baseline_period": "2026-10", "current_period": "2026-11"},
                footnote_obj="全公司",
                footnote_caliber="L1三因子毛利瀑布",
                footnote_period="2026-10 vs 2026-11",
                cutoff_at="2026-11-20",
                gateway=gw,
                v2_runtime=v2_rt,
            )
            assert ans_off.source == "template"
            assert len(gw.calls) == 0  # Fail-Closed：毛利瀑布绝不出网
            assert INSIGHT_FRAMING_DELIMITER not in ans_off.text

            ans_on = answer_question(
                s,
                template_name="v2_gross_margin_waterfall",
                params={"baseline_period": "2026-10", "current_period": "2026-11"},
                footnote_obj="全公司",
                footnote_caliber="L1三因子毛利瀑布",
                footnote_period="2026-10 vs 2026-11",
                cutoff_at="2026-11-20",
                gateway=gw,
                v2_runtime=v2_rt,
                insight_library=lib,
                insight_signal_codes=["sf_01"],
                insight_role="boss",
                insight_as_of_date=_AS_OF,
            )
            assert INSIGHT_FRAMING_DELIMITER == FACT_FRAMING_DELIMITER
            assert INSIGHT_FRAMING_DELIMITER in ans_on.text
            fact_part, framing_part = ans_on.text.split(INSIGHT_FRAMING_DELIMITER, 1)
            assert fact_part == ans_off.text  # 事实段逐字节零篡改
            assert "分析框架" in framing_part or "参考" in framing_part

            # 缺 insight_role 时 Fail-Closed 不挂载
            ans_no_role = answer_question(
                s,
                template_name="v2_safety_floor",
                params={"as_of_date": _AS_OF.isoformat()},
                footnote_obj="全公司",
                footnote_caliber="资金安全带",
                footnote_period="2026-11-20",
                cutoff_at="2026-11-20",
                insight_library=lib,
                insight_signal_codes=["sf_01"],
                insight_role=None,
                insight_as_of_date=_AS_OF,
            )
            assert INSIGHT_FRAMING_DELIMITER not in ans_no_role.text

    def test_cli_v2_all_subcommands(
        self, seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ):
        info = _seed_v2_wiring_tenant(seed)
        t = info["tenant_id"]

        def _run_cli(argv: list[str]) -> tuple[int, str]:
            monkeypatch.setattr(sys, "argv", ["smb", *argv])
            rc = cli_main()
            out = capsys.readouterr().out
            return rc, out

        rc, out = _run_cli(["v2", "eval", "--seed", "2026", "--json"])
        assert rc == 0
        ev_data = json.loads(out)
        assert ev_data["total_cases"] == 216
        assert ev_data["failed_cases"] == 0

        rc, out = _run_cli(["v2", "validate-cards", "--as-of", _AS_OF.isoformat()])
        assert rc == 0
        assert "策略卡 12" in out
        assert "洞见卡 6" in out

        answers_yaml = tmp_path / "answers.yaml"
        answers_yaml.write_text(
            "available_evidence_refs:\n"
            "  - DOC-SEC-2026-01\n"
            "allowed_signoff_owners:\n"
            "  - owner_boss\n"
            "answers:\n"
            "  security.deployment_mode:\n"
            "    value: pure_on_premise_template_only\n"
            "    evidence_ref: DOC-SEC-2026-01\n"
            "    signoff_owner: owner_boss\n"
            "  expression.role_knobs:\n"
            "    daily_push_cap: 2\n"
            "    language_style: plain_vernacular\n",
            encoding="utf-8",
        )
        out_dir = tmp_path / "compiled" / t
        rc, out = _run_cli(
            [
                "v2",
                "compile-config",
                "--tenant",
                t,
                "--answers",
                str(answers_yaml),
                "--out",
                str(out_dir),
                "--as-of",
                _AS_OF.isoformat(),
            ]
        )
        assert rc == 0
        assert (out_dir / "effective_config.lock.yaml").is_file()

        rc, out = _run_cli(
            [
                "v2",
                "explain-config",
                "--tenant-dir",
                str(out_dir),
                "--role",
                "sales",
                "--allowed-root",
                str(tmp_path / "compiled"),
            ]
        )
        assert rc == 0
        assert "unit_cost" not in out

        rc, out = _run_cli(
            ["v2", "check-dirty", "--tenant", t, "--as-of", _AS_OF.isoformat(), "--json"]
        )
        assert rc == 0
        assert "blocking_count" in json.loads(out)

        rc, out = _run_cli(
            ["v2", "safety-floor", "--tenant", t, "--as-of", _AS_OF.isoformat(), "--json"]
        )
        assert rc == 0
        assert len(json.loads(out)["alerts"]) >= 1

        rc, out = _run_cli(
            [
                "v2",
                "today-actions",
                "--tenant",
                t,
                "--role",
                "sales",
                "--user",
                "rep-a",
                "--as-of",
                _AS_OF.isoformat(),
                "--cap",
                "9",
                "--json",
            ]
        )
        assert rc == 0
        for item in json.loads(out)["items"]:
            assert "amount_cents" not in item
            assert "600000" not in str(item.get("title") or "")

        # 普通文本模式（不带 --json）同样脱敏 sales 标题中的金额
        rc, out_txt = _run_cli(
            [
                "v2",
                "today-actions",
                "--tenant",
                t,
                "--role",
                "sales",
                "--user",
                "rep-a",
                "--as-of",
                _AS_OF.isoformat(),
                "--cap",
                "9",
            ]
        )
        assert rc == 0
        assert "600000" not in out_txt

        rc, out = _run_cli(
            [
                "v2",
                "waterfall",
                "--tenant",
                t,
                "--baseline",
                "2026-10",
                "--current",
                "2026-11",
                "--json",
            ]
        )
        assert rc == 0
        assert json.loads(out)["computable"] is True

        # 业务员越权调用 CLI 敏感命令必须退出码 2 拦截
        for bad_args in (
            ["v2", "check-dirty", "--tenant", t, "--role", "sales"],
            ["v2", "safety-floor", "--tenant", t, "--role", "sales"],
            [
                "v2",
                "waterfall",
                "--tenant",
                t,
                "--baseline",
                "2026-10",
                "--current",
                "2026-11",
                "--role",
                "sales",
            ],
        ):
            monkeypatch.setattr(sys, "argv", ["smb", *bad_args])
            with pytest.raises(SystemExit) as exc_info:
                cli_main()
            assert exc_info.value.code == 2


class TestV2RealScaleHardening:
    """V2-WO-04.6：真实 5 万行级实测暴露的披露封顶、瀑布负单价分类披露与主数据分页筛选回归锁。"""

    def test_safety_floor_caps_per_row_disclosures_with_exact_overflow(
        self, seed, as_role
    ) -> None:
        from shangmao.reconcile.safety_floor import evaluate_safety_floor

        t = seed.tenant_id
        with seed.session() as s, s.begin():
            imp = import_package(
                s,
                StandardPackage(
                    tenant_id=t,
                    batch_hash=f"sfcap-{t}",
                    data_cutoff_at="2026-11-20T23:59:59+08:00",
                    exporter_name="erp-sfcap",
                    source_system="erp-sfcap",
                    tables={
                        "customers": [
                            {
                                "external_code": "C-CAP",
                                "name": "封顶测试客",
                                "customer_role": "terminal",
                            }
                        ],
                        "warehouses": [{"name": "主仓", "warehouse_type": "main"}],
                        "products": [
                            {
                                "sku": f"SKU-CAP-{i:02d}",
                                "name": f"封顶商品{i:02d}",
                                "base_category": "饮品",
                            }
                            for i in range(14)
                        ],
                    },
                ),
            )
            cust_id = s.execute(
                text("SELECT customer_id FROM std_customers WHERE tenant_id = :t LIMIT 1"),
                {"t": t},
            ).scalar_one()
            wh_id = s.execute(
                text("SELECT warehouse_id FROM std_warehouses WHERE tenant_id = :t LIMIT 1"),
                {"t": t},
            ).scalar_one()
            ord_id = s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  batch_id, order_status)"
                    " VALUES (:t, 'SO-CAP-1', '2026-11-10', '2026-11-10T10:00:00+08:00',"
                    "  :c, :b, 'confirmed') RETURNING order_id"
                ),
                {"t": t, "c": cust_id, "b": imp.batch_id},
            ).scalar_one()
            pids = s.execute(
                text("SELECT product_id FROM std_products WHERE tenant_id = :t ORDER BY sku"),
                {"t": t},
            ).scalars().all()
            for pid in pids:
                s.execute(
                    text(
                        "INSERT INTO std_sales_order_lines"
                        " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                        "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                        " VALUES (:t, :o, :p, '箱', 1, 5000, '箱', 1, NULL)"
                    ),
                    {"t": t, "o": ord_id, "p": pid},
                )
                s.execute(
                    text(
                        "INSERT INTO std_inventory_snapshots"
                        " (tenant_id, snapshot_date, warehouse_id, product_id,"
                        "  on_hand, expiry_date)"
                        " VALUES (:t, '2026-11-20', :w, :p, 10, NULL)"
                    ),
                    {"t": t, "w": wh_id, "p": pid},
                )

        with as_role(t, "u-boss", "boss") as s:
            rep = evaluate_safety_floor(s, t, as_of_date=_AS_OF)

        cost_discs = [d for d in rep.disclosures if "缺成本或零成本" in d]
        exp_discs = [d for d in rep.disclosures if "缺效期数据" in d]
        assert len(cost_discs) == 11  # 10 条明细 + 1 条余数汇总
        assert "另有 4 个 SKU" in cost_discs[-1]
        assert "合计 14 个 SKU / 14 行" in cost_discs[-1]
        assert len(exp_discs) == 11  # 10 条明细 + 1 条余数汇总
        assert "另有 4 条可售仓有库存记录（合计 14 条）缺效期数据" in exp_discs[-1]

    def test_waterfall_invalid_neg_price_breakdown_and_materialized_reversal(
        self, seed, as_role
    ) -> None:
        from shangmao.semantic.gross_margin_waterfall import compute_gross_margin_waterfall_db

        info = _seed_v2_wiring_tenant(seed)
        t = info["tenant_id"]
        with as_role(t, "u-boss", "boss") as s:
            wf_before = compute_gross_margin_waterfall_db(
                s, t, baseline_period="2026-10", current_period="2026-11"
            )
        assert wf_before.computable is True
        expected_curr_sales = wf_before.current_sales_cents

        with seed.session() as s, s.begin():
            batch_id = s.execute(
                text("SELECT batch_id FROM sync_batches WHERE tenant_id = :t LIMIT 1"),
                {"t": t},
            ).scalar_one()
            prod_id = s.execute(
                text("SELECT product_id FROM std_products WHERE tenant_id = :t LIMIT 1"),
                {"t": t},
            ).scalar_one()
            existing_order_id = s.execute(
                text(
                    "SELECT order_id FROM std_sales_orders"
                    " WHERE tenant_id = :t AND business_date >= '2026-11-01' LIMIT 1"
                ),
                {"t": t},
            ).scalar_one()
            # 插入同期间已确认红冲对（验证 MATERIALIZED CTE 仍能准确双向抵消）
            orig_id = s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  batch_id, order_status, is_reversal)"
                    " VALUES (:t, 'SO-REV-ORIG', '2026-11-12', '2026-11-12T10:00:00+08:00',"
                    "  :c, :b, 'confirmed', FALSE) RETURNING order_id"
                ),
                {"t": t, "c": info["c1"], "b": batch_id},
            ).scalar_one()
            s.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                    " VALUES (:t, :o, :p, '箱', 5, 9000, '箱', 5, 6000)"
                ),
                {"t": t, "o": orig_id, "p": prod_id},
            )
            s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  batch_id, order_status, is_reversal, original_doc_id)"
                    " VALUES (:t, 'SO-REV-1', '2026-11-13', '2026-11-13T10:00:00+08:00',"
                    "  :c, :b, 'confirmed', TRUE, :orig)"
                ),
                {"t": t, "c": info["c1"], "b": batch_id, "orig": orig_id},
            )
        with as_role(t, "u-boss", "boss") as s:
            wf_ok = compute_gross_margin_waterfall_db(
                s, t, baseline_period="2026-10", current_period="2026-11"
            )
        assert wf_ok.computable is True
        assert wf_ok.current_sales_cents == expected_curr_sales

        # 再追加 1 条负单价折让行 -> 仍严格锁定并输出分类披露
        with seed.session() as s, s.begin():
            s.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                    " VALUES (:t, :o, :p, '项', 1, -500, '项', 0, NULL)"
                ),
                {"t": t, "o": existing_order_id, "p": prod_id},
            )
        with as_role(t, "u-boss", "boss") as s:
            wf_locked = compute_gross_margin_waterfall_db(
                s, t, baseline_period="2026-10", current_period="2026-11"
            )
        assert wf_locked.computable is False
        assert wf_locked.status == "locked_invalid_line_data"
        assert any("非法明细分类：负单价 1 行" in d for d in wf_locked.disclosures)

    def test_master_dirty_http_pagination_and_check_filter(
        self,
        seed,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        t = seed.tenant_id
        monkeypatch.setenv("SMB_LOCAL_PASSWORD", "test-pw-v2")
        monkeypatch.setenv("SMB_LINK_SECRET", "v2-test-secret-0123456789-synthetic-")
        monkeypatch.delenv("SMB_DEMO_MODE", raising=False)
        with seed.session() as s, s.begin():
            import_package(
                s,
                StandardPackage(
                    tenant_id=t,
                    batch_hash=f"mdpage-{t}",
                    data_cutoff_at="2026-11-20T23:59:59+08:00",
                    exporter_name="erp-mdpage",
                    source_system="erp-mdpage",
                    tables={
                        "customers": [
                            {
                                "external_code": f"C-MD-{i}",
                                "name": f"测试缺失客{i}",
                                "customer_role": "terminal",
                            }
                            for i in range(4)
                        ],
                        "products": [
                            {"sku": "SKU-MD-1", "name": "测试品1", "base_category": "饮品"}
                        ],
                        "sales_orders": [
                            {
                                "doc_no": f"SO-MD-{i}",
                                "business_date": "2026-11-10",
                                "posted_at": "2026-11-10T10:00:00+08:00",
                                "customer_name": f"测试缺失客{i}",
                            }
                            for i in range(4)
                        ],
                        "sales_order_lines": [
                            {
                                "doc_no": f"SO-MD-{i}",
                                "line_no": "1",
                                "sku": "SKU-MD-1",
                                "trade_unit": "箱",
                                "trade_qty": "2",
                                "trade_unit_price": "50.00",
                                "base_unit": "箱",
                                "base_qty": "2",
                            }
                            for i in range(4)
                        ],
                    },
                ),
            )
        client = TestClient(
            create_app(config_dir=tmp_path, local_identity=(t, "u-boss", "boss"))
        )
        headers = _basic_auth("u-boss", "test-pw-v2")

        full = client.get(
            "/api/v2/health/master-dirty",
            params={"as_of_date": _AS_OF.isoformat()},
            headers=headers,
        )
        assert full.status_code == 200
        full_body = full.json()
        assert full_body["total_findings"] >= 4
        assert full_body["truncated"] is False
        assert "counts_by_check" in full_body

        paged = client.get(
            "/api/v2/health/master-dirty",
            params={
                "as_of_date": _AS_OF.isoformat(),
                "limit": 2,
                "check_id": "md_07_missing_payment_term_or_role",
            },
            headers=headers,
        )
        assert paged.status_code == 200
        paged_body = paged.json()
        assert paged_body["returned_count"] == 2
        assert len(paged_body["todo_ranked"]) == 2
        assert len(paged_body["findings"]) == 2
        assert paged_body["truncated"] is True
        assert paged_body["matching_findings"] == 4
        assert paged_body["total_findings"] == full_body["total_findings"]
        assert all(
            f["check_id"] == "md_07_missing_payment_term_or_role"
            for f in paged_body["todo_ranked"]
        )

        zero_hit = client.get(
            "/api/v2/health/master-dirty",
            params={
                "as_of_date": _AS_OF.isoformat(),
                "limit": 100,
                "check_id": "md_02_multi_sku_single_barcode",
            },
            headers=headers,
        )
        assert zero_hit.status_code == 200
        zh_body = zero_hit.json()
        assert zh_body["total_findings"] == full_body["total_findings"]
        assert zh_body["matching_findings"] == 0
        assert zh_body["returned_count"] == 0
        assert zh_body["truncated"] is False

        bad = client.get(
            "/api/v2/health/master-dirty",
            params={"check_id": "not_a_real_check"},
            headers=headers,
        )
        assert bad.status_code == 422

    def test_safety_floor_http_pagination_and_patrol_signal_cap(
        self,
        seed,
        as_role,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        from shangmao.scheduler.jobs import (
            MAX_PATROL_SIGNALS_PER_INVARIANT,
            _persist_safety_alerts,
        )

        t = seed.tenant_id
        monkeypatch.setenv("SMB_LOCAL_PASSWORD", "test-pw-v2")
        monkeypatch.setenv("SMB_LINK_SECRET", "v2-test-secret-0123456789-synthetic-")
        monkeypatch.delenv("SMB_DEMO_MODE", raising=False)
        with seed.session() as s, s.begin():
            imp = import_package(
                s,
                StandardPackage(
                    tenant_id=t,
                    batch_hash=f"sfpage-{t}",
                    data_cutoff_at="2026-11-20T23:59:59+08:00",
                    exporter_name="erp-sfpage",
                    source_system="erp-sfpage",
                    tables={
                        "customers": [
                            {
                                "external_code": "C-SFP",
                                "name": "安全带分页测试客",
                                "customer_role": "terminal",
                            }
                        ],
                        "products": [
                            {
                                "sku": "SKU-SFP-1",
                                "name": "倒挂测试品",
                                "base_category": "饮品",
                                "unit_cost": "100.00",
                            }
                        ],
                    },
                ),
            )
            cust_id = s.execute(
                text("SELECT customer_id FROM std_customers WHERE tenant_id = :t LIMIT 1"),
                {"t": t},
            ).scalar_one()
            prod_id = s.execute(
                text("SELECT product_id FROM std_products WHERE tenant_id = :t LIMIT 1"),
                {"t": t},
            ).scalar_one()
            # 造 5 笔不同亏损额的成本倒挂单（验证按亏损降序优先展示 + limit 截断）
            for i in range(5):
                ord_id = s.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                        "  batch_id, order_status)"
                        " VALUES (:t, :doc, '2026-11-10', '2026-11-10T10:00:00+08:00',"
                        "  :c, :b, 'confirmed') RETURNING order_id"
                    ),
                    {"t": t, "doc": f"SO-INV-{i}", "c": cust_id, "b": imp.batch_id},
                ).scalar_one()
                # 成本 10000 分，售价 (9000 - i*1000) 分 -> 亏损 1000..5000 分
                s.execute(
                    text(
                        "INSERT INTO std_sales_order_lines"
                        " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                        "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                        " VALUES (:t, :o, :p, '箱', 1, :price, '箱', 1, 10000)"
                    ),
                    {"t": t, "o": ord_id, "p": prod_id, "price": 9000 - i * 1000},
                )

        boss_c = TestClient(
            create_app(config_dir=tmp_path, local_identity=(t, "u-boss", "boss"))
        )
        ops_c = TestClient(
            create_app(config_dir=tmp_path, local_identity=(t, "u-ops", "ops"))
        )
        hb = _basic_auth("u-boss", "test-pw-v2")
        ho = _basic_auth("u-ops", "test-pw-v2")

        paged = boss_c.get(
            "/api/v2/health/safety-floor",
            params={
                "as_of_date": _AS_OF.isoformat(),
                "limit": 2,
                "invariant_id": "sf_06_verified_cost_inversion_and_near_expiry",
            },
            headers=hb,
        )
        assert paged.status_code == 200
        pb = paged.json()
        assert pb["total_alerts"] == 5
        assert pb["matching_alerts"] == 5
        assert pb["returned_count"] == 2
        assert pb["truncated"] is True
        assert pb["critical_count"] == 5
        assert pb["counts_by_invariant"]["sf_06_verified_cost_inversion_and_near_expiry"] == 5
        # 按亏损降序，前两条必须为亏损 5000 分与 4000 分
        assert [a["amount_cents"] for a in pb["alerts"]] == [5000, 4000]

        ops_paged = ops_c.get(
            "/api/v2/health/safety-floor",
            params={"as_of_date": _AS_OF.isoformat(), "limit": 2},
            headers=ho,
        )
        assert ops_paged.status_code == 200
        assert all(a["amount_cents"] is None for a in ops_paged.json()["alerts"])

        bad_inv = boss_c.get(
            "/api/v2/health/safety-floor",
            params={"invariant_id": "sf_99_fake"},
            headers=hb,
        )
        assert bad_inv.status_code == 422

        # 日巡检单类封顶：55 条同不变量告警 -> 封顶入库 50 条（最高金额优先）+ 披露余数 5 条
        synthetic_alerts = [
            SafetyFloorAlert(
                invariant_id="sf_06_verified_cost_inversion_and_near_expiry",
                severity="critical",
                delivery_channel="finance_and_ops_private",
                title="成本倒挂与临期预警",
                detail=f"倒挂样本 #{idx}",
                amount_cents=(idx + 1) * 100,
                billing_customer_id=None,
                evidence_docs=[f"SO-CAP-{idx:03d}"],
                missing_data_disclosure=None,
            )
            for idx in range(MAX_PATROL_SIGNALS_PER_INVARIANT + 5)
        ]
        with as_role(t, "u-fin", "finance") as s:
            ids, fails, discs, capped_by_inv = _persist_safety_alerts(
                s, t, _AS_OF, synthetic_alerts
            )
            assert len(ids) == MAX_PATROL_SIGNALS_PER_INVARIANT
            assert fails == []
            assert capped_by_inv == {"sf_06_verified_cost_inversion_and_near_expiry": 5}
            assert any("另有 5 条" in d for d in discs)
            # 验证入库的最低金额应为 600 分（前 5 条最小金额 100..500 被封顶排除，高额全保留）
            min_persisted = s.execute(
                text(
                    "SELECT MIN(amount_cents) FROM sig_signal_events"
                    " WHERE tenant_id = :t AND signal_code = 'sf_06'"
                ),
                {"t": t},
            ).scalar_one()
            assert min_persisted == 600

        # Codex P1 回归锁：同结算主体同日两张单金额反转重跑，signal_id 与单据严格一一绑定不串单
        def _mk_sf04(doc: str, amt: int) -> SafetyFloorAlert:
            return SafetyFloorAlert(
                invariant_id="sf_04_large_return_or_reversal",
                severity="critical",
                delivery_channel="finance_private",
                title="大额退货或跨月红冲",
                detail=f"退货单 {doc} 单笔金额 {amt} cents 超过大额线",
                amount_cents=amt,
                billing_customer_id=cust_id,
                evidence_docs=[doc],
                missing_data_disclosure=None,
            )

        with as_role(t, "u-fin", "finance") as s:
            ids1, f1, _, _ = _persist_safety_alerts(
                s, t, _AS_OF, [_mk_sf04("RET-A", 1_000_000), _mk_sf04("RET-B", 2_000_000)]
            )
            assert f1 == []
            assert len(ids1) == 2
            rows1 = dict(
                s.execute(
                    text(
                        "SELECT evidence_docs->>0, signal_id FROM sig_signal_events"
                        " WHERE tenant_id = :t AND signal_code = 'sf_04'"
                    ),
                    {"t": t},
                ).all()
            )
            # 同日仅把 RET-A 调高为 3,000,000（排序反超 RET-B），重跑后不得互换 signal_id
            ids2, f2, _, _ = _persist_safety_alerts(
                s, t, _AS_OF, [_mk_sf04("RET-A", 3_000_000), _mk_sf04("RET-B", 2_000_000)]
            )
            assert f2 == []
            assert len(ids2) == 2
            rows2 = dict(
                s.execute(
                    text(
                        "SELECT evidence_docs->>0, signal_id FROM sig_signal_events"
                        " WHERE tenant_id = :t AND signal_code = 'sf_04'"
                    ),
                    {"t": t},
                ).all()
            )
            assert rows2["RET-A"] == rows1["RET-A"]
            assert rows2["RET-B"] == rows1["RET-B"]

        # Codex P1 深度回归：同一订单内两个数字编码 SKU（SKU-001/SKU-002）亏损反转重跑不串单
        from shangmao.reconcile.safety_floor import evaluate_safety_floor

        with seed.session() as s, s.begin():
            p_a = s.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'SKU-001', '同单品1', '饮品', 10000) RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
            p_b = s.execute(
                text(
                    "INSERT INTO std_products"
                    " (tenant_id, sku, name, base_category, unit_cost_cents)"
                    " VALUES (:t, 'SKU-002', '同单品2', '饮品', 10000) RETURNING product_id"
                ),
                {"t": t},
            ).scalar_one()
            same_ord = s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  batch_id, order_status)"
                    " VALUES (:t, 'SO-SAME-MULTI', '2026-11-11', '2026-11-11T10:00:00+08:00',"
                    "  :c, :b, 'confirmed') RETURNING order_id"
                ),
                {"t": t, "c": cust_id, "b": imp.batch_id},
            ).scalar_one()
            l_a = s.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                    " VALUES (:t, :o, :p, '箱', 1, 8000, '箱', 1, 10000) RETURNING line_id"
                ),
                {"t": t, "o": same_ord, "p": p_a},
            ).scalar_one()
            l_b = s.execute(
                text(
                    "INSERT INTO std_sales_order_lines"
                    " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                    "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                    " VALUES (:t, :o, :p, '箱', 1, 9000, '箱', 1, 10000) RETURNING line_id"
                ),
                {"t": t, "o": same_ord, "p": p_b},
            ).scalar_one()

        with as_role(t, "u-fin", "finance") as s:
            sf_r1 = evaluate_safety_floor(s, t, as_of_date=_AS_OF)
            same_alerts_1 = [a for a in sf_r1.alerts if a.evidence_docs == ["SO-SAME-MULTI"]]
            assert len(same_alerts_1) == 2
            _persist_safety_alerts(s, t, _AS_OF, same_alerts_1)
            sig_map_1 = {
                ("SKU-001" if "SKU-001" in d else "SKU-002"): sid
                for sid, d in s.execute(
                    text(
                        "SELECT signal_id, detail FROM sig_signal_events"
                        " WHERE tenant_id = :t AND evidence_docs->>0 = 'SO-SAME-MULTI'"
                    ),
                    {"t": t},
                ).all()
            }
        # 反转两行亏损额：SKU-001 亏损 2000->500，SKU-002 亏损 1000->3000
        with seed.session() as s, s.begin():
            s.execute(
                text(
                    "UPDATE std_sales_order_lines"
                    " SET trade_unit_price_cents = 9500 WHERE line_id = :id"
                ),
                {"id": l_a},
            )
            s.execute(
                text(
                    "UPDATE std_sales_order_lines"
                    " SET trade_unit_price_cents = 7000 WHERE line_id = :id"
                ),
                {"id": l_b},
            )
        with as_role(t, "u-fin", "finance") as s:
            sf_r2 = evaluate_safety_floor(s, t, as_of_date=_AS_OF)
            same_alerts_2 = [a for a in sf_r2.alerts if a.evidence_docs == ["SO-SAME-MULTI"]]
            _persist_safety_alerts(s, t, _AS_OF, same_alerts_2)
            sig_map_2 = {
                ("SKU-001" if "SKU-001" in d else "SKU-002"): sid
                for sid, d in s.execute(
                    text(
                        "SELECT signal_id, detail FROM sig_signal_events"
                        " WHERE tenant_id = :t AND evidence_docs->>0 = 'SO-SAME-MULTI'"
                    ),
                    {"t": t},
                ).all()
            }
        assert sig_map_2 == sig_map_1

    def test_patrol_cycle_delivers_capped_notice_to_ops_without_sales_leak(
        self, seed, app_engine
    ) -> None:
        """Codex P2 回归锁：仅超封顶 sf_06 且 ops 无待办时仍推送提示，且不向 sales 泄露。"""
        t = seed.tenant_id
        with seed.session() as s, s.begin():
            imp = import_package(
                s,
                StandardPackage(
                    tenant_id=t,
                    batch_hash=f"opscap-{t}",
                    data_cutoff_at="2026-11-20T23:59:59+08:00",
                    exporter_name="erp-opscap",
                    source_system="erp-opscap",
                    tables={
                        "customers": [
                            {
                                "external_code": "C-OC",
                                "name": "超封顶通知测试客",
                                "customer_role": "terminal",
                            }
                        ],
                        "products": [
                            {
                                "sku": "SKU-OC-1",
                                "name": "超封顶倒挂品",
                                "base_category": "饮品",
                                "unit_cost": "100.00",
                            }
                        ],
                    },
                ),
            )
            cid = s.execute(
                text("SELECT customer_id FROM std_customers WHERE tenant_id = :t LIMIT 1"),
                {"t": t},
            ).scalar_one()
            pid = s.execute(
                text("SELECT product_id FROM std_products WHERE tenant_id = :t LIMIT 1"),
                {"t": t},
            ).scalar_one()
            oid = s.execute(
                text(
                    "INSERT INTO std_sales_orders"
                    " (tenant_id, doc_no, business_date, posted_at, billing_customer_id,"
                    "  batch_id, order_status)"
                    " VALUES (:t, 'SO-OC-1', '2026-11-12', '2026-11-12T10:00:00+08:00',"
                    "  :c, :b, 'confirmed') RETURNING order_id"
                ),
                {"t": t, "c": cid, "b": imp.batch_id},
            ).scalar_one()
            for idx in range(55):
                s.execute(
                    text(
                        "INSERT INTO std_sales_order_lines"
                        " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                        "  trade_unit_price_cents, base_unit, base_qty, unit_cost_cents)"
                        " VALUES (:t, :o, :p, '箱', 1, :price, '箱', 1, 10000)"
                    ),
                    {"t": t, "o": oid, "p": pid, "price": 9000 - idx * 10},
                )

        im = _MemoryIM()
        res = run_v2_daily_patrol_cycle(
            t,
            _AS_OF,
            patrol_user_id="u-fin",
            patrol_role="finance",
            im=im,
            recipients_by_role={"ops": ["u-ops"], "sales": ["u-sales"]},
            engine=app_engine,
        )
        assert res["capped_alert_count"] == 5
        ops_msgs = [body for _t, uid, body in im.sent if uid == "u-ops"]
        sales_msgs = [body for _t, uid, body in im.sent if uid == "u-sales"]
        assert len(ops_msgs) == 1
        assert "5 条超封顶安全带告警" in ops_msgs[0]
        assert sales_msgs == []
