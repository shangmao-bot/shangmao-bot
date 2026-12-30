"""WO-47 契约与对抗性隐私金丝雀测试（闭环 Opus 5.5 R1 全部 P0/P1/P2 复审清单）。"""

from __future__ import annotations

import base64
import json
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import contains_sensitive_keys
from shangmao.db.engine import owner_engine
from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package
from shangmao.instance import init_instance

pytestmark = pytest.mark.contract

# 所有绝不可出现在任何一轮发往大模型 HTTP 报文或数据库 source_prompt 中的金丝雀敏感值
CANARY_CUSTOMER_CORE = "金丝雀超级大客户"
CANARY_CUSTOMER_FULL = f"{CANARY_CUSTOMER_CORE}综合超市股份有限公司"
CANARY_FW_STORE = "永辉金丝雀（朝阳店）"
CANARY_FW_PRODUCT = "农夫金丝雀（550ml）"
CANARY_ALIAS = "金丝雀老王连锁"
CANARY_ONT_ALIAS = "金丝雀私房简称"
CANARY_PRODUCT = "金丝雀绝密特供牛奶"
CANARY_SKU = "CNRY-9901"
CANARY_WAREHOUSE = "金丝雀城北秘密冷库"
CANARY_DIM_NAME = "金丝雀机密战区维"
CANARY_DIM_NODE = "金丝雀秘密一战区"
CANARY_ROUTE = "金丝雀专线A"
CANARY_REP_ID = "金丝雀王牌业务经理"
CANARY_REP_RAW = "开单员金丝雀"
CANARY_DOC_NO = "XS-2026-10-088"
CANARY_PARTY = "金丝雀核心贸易往来方"
CANARY_SUPPLIER = "金丝雀独家上游厂家"
CANARY_PHONE_SEP = "138-0013-8999"
CANARY_LANDLINE = "0755 8888 6666"
CANARY_EMAIL = "secret@canary.cn"
CANARY_AMOUNT_COMMA = "12,345"
CANARY_AMOUNT_YI = "1.2亿"
CANARY_AMOUNT_W = "3.5w"
CANARY_AMOUNT_CN = "五万元"
CANARY_COST_NUM = "32.8"
CANARY_BANK = "6222-0212-3456-7890-123"
CANARY_WIDGET_ID = "w_cnry9901"

ALL_CANARIES = (
    CANARY_CUSTOMER_CORE,
    CANARY_CUSTOMER_FULL,
    CANARY_FW_STORE,
    "朝阳店",
    CANARY_FW_PRODUCT,
    "550ml",
    CANARY_ALIAS,
    CANARY_ONT_ALIAS,
    CANARY_PRODUCT,
    CANARY_SKU,
    CANARY_WAREHOUSE,
    CANARY_DIM_NAME,
    CANARY_DIM_NODE,
    CANARY_ROUTE,
    CANARY_REP_ID,
    CANARY_REP_RAW,
    CANARY_DOC_NO,
    CANARY_PARTY,
    CANARY_SUPPLIER,
    CANARY_PHONE_SEP,
    "13800138999",
    CANARY_LANDLINE,
    "88886666",
    CANARY_EMAIL,
    CANARY_AMOUNT_COMMA,
    CANARY_AMOUNT_YI,
    CANARY_AMOUNT_W,
    CANARY_AMOUNT_CN,
    CANARY_COST_NUM,
    CANARY_BANK,
    "6222021234567890123",
    CANARY_WIDGET_ID,
)


def _auth(user: str, password: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def _seed_wo47_canary_tenant(seed, tmp_path: Path) -> tuple[str, Path]:
    t = seed.tenant_id
    cfg = tmp_path / "inst_wo47"
    init_instance(cfg)
    with seed.session() as s, s.begin():
        import_package(
            s,
            StandardPackage(
                tenant_id=t,
                batch_hash=f"wo47-{t}",
                data_cutoff_at="2026-10-31T23:59:59+08:00",
                exporter_name="zhoupu-test",
                source_system="zhoupu",
                tables={
                    "customers": [
                        {
                            "external_code": "C-CNRY-1",
                            "name": CANARY_CUSTOMER_FULL,
                            "customer_role": "terminal",
                        },
                        {
                            "external_code": "C-CNRY-2",
                            "name": CANARY_FW_STORE,
                            "customer_role": "terminal",
                        },
                    ],
                    "products": [
                        {
                            "sku": CANARY_SKU,
                            "name": CANARY_PRODUCT,
                            "base_category": "常温奶",
                            "unit_cost": "32.00",
                        },
                        {
                            "sku": "P-200",
                            "name": CANARY_FW_PRODUCT,
                            "base_category": "水饮",
                            "unit_cost": "16.00",
                        },
                    ],
                    "warehouses": [{"name": CANARY_WAREHOUSE, "warehouse_type": "main"}],
                    "sales_orders": [
                        {
                            "doc_no": CANARY_DOC_NO,
                            "business_date": "2026-10-10",
                            "customer_name": CANARY_CUSTOMER_FULL,
                            "route_name": CANARY_ROUTE,
                            "业务员": CANARY_REP_RAW,
                        },
                        {
                            "doc_no": "SO-4702",
                            "business_date": "2026-10-18",
                            "customer_name": CANARY_FW_STORE,
                            "route_name": "常规南线",
                            "业务员": "普通开单员",
                        },
                    ],
                    "sales_order_lines": [
                        {
                            "doc_no": CANARY_DOC_NO,
                            "line_no": "1",
                            "sku": CANARY_SKU,
                            "trade_qty": "20",
                            "trade_unit": "箱",
                            "trade_unit_price": "50.00",
                            "base_unit": "箱",
                            "base_qty": "20",
                            "unit_cost": "32.00",
                        },
                        {
                            "doc_no": "SO-4702",
                            "line_no": "1",
                            "sku": "P-200",
                            "trade_qty": "30",
                            "trade_unit": "箱",
                            "trade_unit_price": "24.00",
                            "base_unit": "箱",
                            "base_qty": "30",
                            "unit_cost": "16.00",
                        },
                    ],
                    "inventory_snapshots": [
                        {
                            "snapshot_date": "2026-10-31",
                            "warehouse_name": CANARY_WAREHOUSE,
                            "sku": CANARY_SKU,
                            "on_hand": "8",
                            "allocated": "0",
                            "available": "8",
                        }
                    ],
                    "purchase_orders": [
                        {
                            "doc_no": "PO-4701",
                            "business_date": "2026-10-05",
                            "supplier_name": CANARY_SUPPLIER,
                            "warehouse_name": CANARY_WAREHOUSE,
                        }
                    ],
                    "purchase_order_lines": [
                        {
                            "doc_no": "PO-4701",
                            "line_no": "1",
                            "sku": CANARY_SKU,
                            "trade_qty": "25",
                            "trade_unit": "箱",
                            "trade_unit_price": "32.00",
                            "base_unit": "箱",
                            "base_qty": "25",
                        }
                    ],
                },
            ),
        )
        c1_id = s.scalar(
            text("SELECT customer_id FROM std_customers WHERE tenant_id = :t AND name = :n"),
            {"t": t, "n": CANARY_CUSTOMER_FULL},
        )
        s.execute(
            text(
                "UPDATE std_customers SET aliases = ARRAY[:al]"
                " WHERE tenant_id = :t AND customer_id = :cid"
            ),
            {"t": t, "cid": c1_id, "al": CANARY_ALIAS},
        )
        s.execute(
            text(
                "INSERT INTO ont_entity_aliases"
                " (tenant_id, alias_key, entity_type, entity_key, alias_text, scope, status)"
                " VALUES (:t, 'al:c1', 'customer', 'cust:zhoupu:C-CNRY-1',"
                " :at, 'company', 'confirmed')"
            ),
            {"t": t, "at": CANARY_ONT_ALIAS},
        )
        s.execute(
            text(
                'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                "exporter_name, batch_hash) SELECT CAST(:t AS text), now(), 'test-fixture', "
                "'test-assign-' || CAST(:t AS text) WHERE NOT EXISTS (SELECT 1 FROM "
                'sync_batches WHERE tenant_id = CAST(:t AS text)) ON CONFLICT (tenant_id, '
                'batch_hash) DO NOTHING RETURNING batch_id), _b AS (SELECT batch_id FROM _ins '
                'UNION ALL SELECT batch_id FROM sync_batches WHERE tenant_id = CAST(:t AS '
                'text)) INSERT INTO std_assignments (tenant_id, customer_id, rep_user_id, '
                'valid_from, assignment_source, import_batch_id) VALUES (:t, :cid, :rep, '
                "'2026-01-01', 'erp_master', (SELECT batch_id FROM _b LIMIT 1))"
            ),
            {"t": t, "cid": c1_id, "rep": CANARY_REP_ID},
        )
        s.execute(
            text(
                "INSERT INTO ont_dimensions (tenant_id, dim_key, name, target_entity_type)"
                " VALUES (:t, 'zone', :dname, 'customer')"
            ),
            {"t": t, "dname": CANARY_DIM_NAME},
        )
        s.execute(
            text(
                "INSERT INTO ont_dimension_nodes (tenant_id, node_key, dim_key, code, name)"
                " VALUES (:t, 'zone:Z1', 'zone', 'Z01', :dn)"
            ),
            {"t": t, "dn": CANARY_DIM_NODE},
        )
        s.execute(
            text(
                "INSERT INTO ont_parties (tenant_id, party_key, party_code, name, party_kind)"
                " VALUES (:t, 'sup:PTY-1', 'PTY-1', :pn, 'supplier')"
            ),
            {"t": t, "pn": CANARY_PARTY},
        )
    return t, cfg


def _make_client(
    monkeypatch: pytest.MonkeyPatch,
    tenant_id: str,
    cfg: Path,
    *,
    user: str = "owner",
    role: str = "boss",
    with_llm: bool = False,
) -> TestClient:
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "wo47-pass")
    monkeypatch.setenv("SMB_LINK_SECRET", "wo47-sec-synthetic-32bytes-test-key-")
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    if with_llm:
        monkeypatch.setenv("SMB_LLM_BASE_URL", "https://llm.mock.invalid/v1")
        monkeypatch.setenv("SMB_LLM_MODEL", "mock-composer-v1")
        monkeypatch.setenv("SMB_LLM_API_KEY", "test-dummy-key-never-real")
    else:
        monkeypatch.delenv("SMB_LLM_BASE_URL", raising=False)
        monkeypatch.delenv("SMB_LLM_MODEL", raising=False)
    app = create_app(config_dir=cfg, local_identity=(tenant_id, user, role))
    return TestClient(app)


class _FakeHttpxResp:
    def __init__(self, content: str, status_code: int = 200) -> None:
        self.status_code = status_code
        self._content = content

    def json(self) -> dict[str, Any]:
        return {"choices": [{"message": {"content": self._content}}]}

    def __enter__(self) -> _FakeHttpxResp:
        return self

    def __exit__(self, *_exc: Any) -> bool:
        return False

    def iter_bytes(self):
        yield json.dumps(self.json(), ensure_ascii=False).encode("utf-8")


def _valid_store_spec_json(
    title: str = "⟦C1⟧ 门店巡检与商品分析",
    widget_id: str = "w1",
    *,
    pinned: bool = False,
    suggested_scope: str = "private_owner",
    suggested_roles: list[str] | None = None,
) -> str:
    payload = {
        "mode": "compose",
        "explanation": "已基于 ⟦C1⟧ 关注的门店与商品维度组合看板，忽略电话 ⟦TEL1⟧。",
        "suggested_visibility_scope": suggested_scope,
        "suggested_roles": suggested_roles,
        "spec": {
            "schema_version": "1.0",
            "title": title,
            "subtitle": "围绕 ⟦C1⟧ 监控门店预警与动销趋势",
            "icon": "store",
            "menu_group": "boss_topic",
            "pinned": pinned,
            "default_filters": {"preset": "30d", "enabled": ["period", "dim", "category"]},
            "sections": [
                {
                    "id": "s1",
                    "title": "核心销售与门店预警",
                    "widgets": [
                        {
                            "id": widget_id,
                            "widget_type": "kpi_strip",
                            "title": "核心经营指标",
                            "dataset_id": "sales.kpi_summary",
                            "params": {},
                            "layout": {
                                "pc_cols": 12,
                                "mobile_priority": 1,
                                "mobile_default_rows": 8,
                            },
                        },
                        {
                            "id": "w_warn",
                            "widget_type": "data_table",
                            "title": "门店预警明细",
                            "dataset_id": "stores.warning_list",
                            "params": {"limit": 20},
                            "layout": {
                                "pc_cols": 12,
                                "mobile_priority": 2,
                                "mobile_default_rows": 8,
                            },
                        },
                    ],
                }
            ],
        },
    }
    return json.dumps(payload, ensure_ascii=False)


def test_wo47_canary_privacy_zero_leak_all_rounds_and_variants(
    seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-2 + P1-5 + P2-1/2：全量金丝雀（含真实开单员、本体别名、单号、简称、分隔符手机、变体金额、
    维度名、含条码的 widget_id）在 2 轮自愈的全部出网报文中零泄露。
    """
    t, cfg = _seed_wo47_canary_tenant(seed, tmp_path)
    client = _make_client(monkeypatch, t, cfg, user="owner", role="boss", with_llm=True)
    boss_h = {**_auth("owner", "wo47-pass"), "X-SMB-CSRF": "1"}

    # 先建一个带敏感标题和含条码 widget_id 的草稿，验证 base_slug 增量微调时 ID 信道也被匿名化！
    base_spec = {
        "schema_version": "1.0",
        "title": f"{CANARY_CUSTOMER_CORE}专属巡检",
        "subtitle": f"核对{CANARY_PRODUCT}出库",
        "icon": "store",
        "menu_group": "custom",
        "pinned": False,
        "default_filters": {"preset": "default", "enabled": ["period"]},
        "sections": [
            {
                "id": "sec_orig",
                "title": f"{CANARY_WAREHOUSE}分区",
                "widgets": [
                    {
                        "id": CANARY_WIDGET_ID,
                        "widget_type": "kpi_strip",
                        "title": f"{CANARY_ROUTE}概览",
                        "dataset_id": "sales.kpi_summary",
                        "params": {},
                        "layout": {"pc_cols": 12, "mobile_priority": 1, "mobile_default_rows": 8},
                    }
                ],
            }
        ],
    }
    r_create = client.post("/api/workbench/modules", headers=boss_h, json={"spec": base_spec})
    assert r_create.status_code == 200
    base_slug = r_create.json()["module"]["slug"]

    # 第 1 轮故意返回错误 widget_type 触发自愈，第 2 轮返回合法 spec -> 验证两轮报文全零泄露！
    bad_round1 = json.dumps(
        {
            "mode": "compose",
            "explanation": "初稿",
            "spec": {
                "schema_version": "1.0",
                "title": "⟦C1⟧ 巡检",
                "subtitle": "",
                "icon": "store",
                "menu_group": "custom",
                "pinned": False,
                "default_filters": {"preset": "default", "enabled": ["period"]},
                "sections": [
                    {
                        "id": "s1",
                        "title": "一区",
                        "widgets": [
                            {
                                "id": "w1",
                                "widget_type": "waterfall",
                                "title": "错配图",
                                "dataset_id": "sales.kpi_summary",
                                "params": {},
                                "layout": {
                                    "pc_cols": 12,
                                    "mobile_priority": 1,
                                    "mobile_default_rows": 8,
                                },
                            }
                        ],
                    }
                ],
            },
        },
        ensure_ascii=False,
    )
    replies = [bad_round1, _valid_store_spec_json("⟦C1⟧ 门店巡检与商品分析", widget_id="w1")]
    captured_payloads: list[dict[str, Any]] = []

    def fake_stream(
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json: dict[str, Any],
        timeout: Any,
    ):
        captured_payloads.append(json)
        return _FakeHttpxResp(replies.pop(0))

    monkeypatch.setattr("shangmao.llm.gateway.httpx.stream", fake_stream)

    canary_prompt = (
        f"做个TOP-10排行，查{CANARY_CUSTOMER_CORE}和{CANARY_FW_STORE}"
        f"（别名{CANARY_ALIAS}/{CANARY_ONT_ALIAS}）的{CANARY_PRODUCT}与{CANARY_FW_PRODUCT}"
        f"({CANARY_SKU})，单号{CANARY_DOC_NO}，仓库{CANARY_WAREHOUSE}，战区{CANARY_DIM_NODE}/"
        f"{CANARY_ROUTE}，业务员{CANARY_REP_RAW}和{CANARY_REP_ID}，往来方{CANARY_PARTY}/"
        f"{CANARY_SUPPLIER}，电话{CANARY_PHONE_SEP}、座机{CANARY_LANDLINE}、邮箱{CANARY_EMAIL}，"
        f"进价是{CANARY_COST_NUM}，货款 {CANARY_AMOUNT_COMMA}/{CANARY_AMOUNT_YI}/{CANARY_AMOUNT_W}/"
        f"{CANARY_AMOUNT_CN}，卡号{CANARY_BANK}"
    )
    resp = client.post(
        "/api/workbench/modules/compose",
        headers=boss_h,
        json={
            "prompt": canary_prompt,
            "clarifications": {"focus": f"重点看{CANARY_CUSTOMER_CORE}与{CANARY_PHONE_SEP}"},
            "base_slug": base_slug,
        },
    )
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    assert len(captured_payloads) == 2

    # 扫描全部轮次出网报文（system + user + 自愈反馈），确保零金丝雀泄露且不含 ready 覆盖度
    for round_idx, payload in enumerate(captured_payloads, start=1):
        wire_blob = json.dumps(payload, ensure_ascii=False)
        for secret in ALL_CANARIES:
            assert secret not in wire_blob, f"第 {round_idx} 轮出网报文泄露金丝雀：{secret!r}"
        assert '"ready":' not in payload["messages"][0]["content"]

    body = resp.json()
    assert body["mode"] == "compose"
    assert body["engine"] == "llm_verified"
    for secret in ALL_CANARIES:
        assert secret not in body["sanitization_summary"]["redacted_prompt"]
    # 原始 widget_id 被本地安全还原，标题不含电话/金额
    assert body["spec"]["sections"][0]["id"] == "sec_orig"
    assert body["spec"]["sections"][0]["widgets"][0]["id"] == CANARY_WIDGET_ID
    assert CANARY_PHONE_SEP not in body["explanation"]
    kpi_items = body["envelope"]["widgets"][0]["payload"]["items"]
    assert any(c.get("label") == "期间净销售额" for c in kpi_items)


def test_wo47_zero_db_connection_held_during_llm_and_concurrency_429(
    seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-1：调用 LLM 期间 DB 事务必须已关闭（0 条 idle in transaction），同用户并发回 429。"""
    t, cfg = _seed_wo47_canary_tenant(seed, tmp_path)
    client = _make_client(monkeypatch, t, cfg, user="owner", role="boss", with_llm=True)
    boss_h = {**_auth("owner", "wo47-pass"), "X-SMB-CSRF": "1"}

    entered = threading.Event()
    release = threading.Event()
    idle_in_tx_counts: list[int] = []

    def slow_llm_stream(
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json: dict[str, Any],
        timeout: Any,
    ):
        # 查询 pg_stat_activity，确认本库上 smb_app 无 idle in transaction 连接
        with Session(owner_engine()) as s:
            cnt = s.scalar(
                text(
                    "SELECT COUNT(*) FROM pg_stat_activity"
                    " WHERE datname = current_database()"
                    "   AND usename = 'smb_app'"
                    "   AND state = 'idle in transaction'"
                )
            )
            idle_in_tx_counts.append(int(cnt or 0))
        entered.set()
        release.wait(timeout=5.0)
        return _FakeHttpxResp(_valid_store_spec_json("零占连接验证看板"))

    monkeypatch.setattr("shangmao.llm.gateway.httpx.stream", slow_llm_stream)

    first_res: dict[str, Any] = {}

    def run_first() -> None:
        r = client.post(
            "/api/workbench/modules/compose",
            headers=boss_h,
            json={"prompt": "做一个门店预警看板"},
        )
        first_res["status"] = r.status_code

    th = threading.Thread(target=run_first, daemon=True)
    th.start()
    assert entered.wait(timeout=5.0), "首个请求未进入 LLM 调用段"

    try:
        # 同一用户第二个并发请求应立即拿到 429，绝不排队耗尽连接池
        r_dup = client.post(
            "/api/workbench/modules/compose",
            headers=boss_h,
            json={"prompt": "同时再做一个商品看板"},
        )
        assert r_dup.status_code == 429
    finally:
        release.set()
        th.join(timeout=5.0)

    assert first_res.get("status") == 200
    assert idle_in_tx_counts == [0], f"LLM 调用期间仍持有空闲事务连接：{idle_in_tx_counts}"


def test_wo47_true_fail_closed_production_sql_error(
    seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-5：直接把生产 _ENTITY_LOOKUP_SQL 注入真实 DB 故障，真实覆盖 except SQLAlchemyError。"""
    t, cfg = _seed_wo47_canary_tenant(seed, tmp_path)
    client = _make_client(monkeypatch, t, cfg, user="owner", role="boss", with_llm=True)
    boss_h = {**_auth("owner", "wo47-pass"), "X-SMB-CSRF": "1"}

    llm_calls: list[Any] = []

    def forbid_llm_post(*args: Any, **kwargs: Any):
        llm_calls.append((args, kwargs))
        raise AssertionError("脱敏字典 SQL 失败后绝不允许调用外部 LLM！")

    monkeypatch.setattr("shangmao.llm.gateway.httpx.stream", forbid_llm_post)

    # 注入坏 SQL 进生产常量 _ENTITY_LOOKUP_SQL，真实触发 PG ProgrammingError
    from shangmao.modules import sanitizer as san_mod

    monkeypatch.setattr(
        san_mod,
        "_ENTITY_LOOKUP_SQL",
        text(
            "SELECT kind, term FROM non_existent_wo47_fault_table"
            " WHERE tenant_id = :t AND :hl <> ''"
        ),
    )

    resp = client.post(
        "/api/workbench/modules/compose",
        headers=boss_h,
        json={"prompt": f"给我做一个{CANARY_CUSTOMER_CORE}门店预警和热销商品看板"},
    )
    assert resp.status_code == 200
    assert len(llm_calls) == 0
    body = resp.json()
    assert body["engine"] == "offline_rule_fallback"
    assert body["mode"] == "compose"
    assert body["sanitization_summary"]["redacted_prompt"] == ""
    assert "零出网本地规则" in body["fallback_notice"]
    assert len(body["envelope"]["widgets"]) >= 1


def test_wo47_offline_edit_delete_multisection_unsafe_title_and_least_privilege(
    seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-1/2/3/P2-9：离线删图不 500、保留多分节、危险引号标题不 500、业务员主题不扩权。"""
    t, cfg = _seed_wo47_canary_tenant(seed, tmp_path)
    client = _make_client(monkeypatch, t, cfg, user="owner", role="boss", with_llm=False)
    boss_h = {**_auth("owner", "wo47-pass"), "X-SMB-CSRF": "1"}

    # 1. 创建 2 分节 + 3 组件（含 w_ai_1/w_ai_2/w_ai_3 及热力图）的已有模块
    multi_spec = {
        "schema_version": "1.0",
        "title": "多分节经营大盘",
        "subtitle": "保留原副标题不可丢失",
        "icon": "bar-chart",
        "menu_group": "boss_topic",
        "pinned": False,
        "default_filters": {"preset": "7d", "enabled": ["period", "dim"]},
        "sections": [
            {
                "id": "sec_top",
                "title": "第一分节趋势",
                "widgets": [
                    {
                        "id": "w_ai_1",
                        "widget_type": "bar_line",
                        "title": "每日走势",
                        "dataset_id": "sales.daily_trend",
                        "params": {"limit": 15},
                        "layout": {"pc_cols": 6, "mobile_priority": 1, "mobile_default_rows": 8},
                    },
                    {
                        "id": "w_ai_2",
                        "widget_type": "heatmap",
                        "title": "近14日热力图",
                        "dataset_id": "stores.daily_heatmap",
                        "params": {"limit": 12},
                        "layout": {"pc_cols": 6, "mobile_priority": 2, "mobile_default_rows": 8},
                    },
                ],
            },
            {
                "id": "sec_bottom",
                "title": "第二分节库存",
                "widgets": [
                    {
                        "id": "w_ai_3",
                        "widget_type": "data_table",
                        "title": "库存预警",
                        "dataset_id": "stock.health_alerts",
                        "params": {"limit": 20, "status_filter": "alerts_only"},
                        "layout": {"pc_cols": 12, "mobile_priority": 3, "mobile_default_rows": 8},
                    }
                ],
            },
        ],
    }
    rc = client.post("/api/workbench/modules", headers=boss_h, json={"spec": multi_spec})
    assert rc.status_code == 200
    slug = rc.json()["module"]["slug"]

    # 2. 离线微调："删掉热力图再加应收"（无逗号）-> 不 500，删热力图并加应收，保留 2 分节
    r_edit = client.post(
        "/api/workbench/modules/compose",
        headers=boss_h,
        json={"prompt": "删掉热力图再加应收账款排行", "base_slug": slug},
    )
    assert r_edit.status_code == 200, r_edit.text
    ed_spec = r_edit.json()["spec"]
    assert ed_spec["subtitle"] == "保留原副标题不可丢失"
    assert ed_spec["default_filters"]["preset"] == "7d"
    assert len(ed_spec["sections"]) == 2
    assert ed_spec["sections"][0]["id"] == "sec_top"
    assert ed_spec["sections"][1]["id"] == "sec_bottom"
    all_ws = [w for s in ed_spec["sections"] for w in s["widgets"]]
    assert all(w["widget_type"] != "heatmap" for w in all_ws)
    assert any(w["dataset_id"] == "finance.ar_top_balances" for w in all_ws)
    assert len({w["id"] for w in all_ws}) == len(all_ws)

    # 3. 危险字符引号标题 / 空白引号标题 -> 200 安全清洗/回退，绝不 500
    for bad_prompt in ("做个《<b>门店</b>》看板 热销", '做个"   "看板 热销'):
        r_bad = client.post(
            "/api/workbench/modules/compose",
            headers=boss_h,
            json={"prompt": bad_prompt},
        )
        assert r_bad.status_code == 200
        assert "<" not in r_bad.json()["spec"]["title"]

    # 4. P1-3 最小权限：boss 问"业务员人效排行" -> 保持 private_owner，不扩权
    r_rep = client.post(
        "/api/workbench/modules/compose",
        headers=boss_h,
        json={"prompt": "给我建一个业务员人效排行"},
    )
    assert r_rep.status_code == 200
    assert r_rep.json()["suggested_visibility_scope"] == "private_owner"

    # 5. P2-9："填写回款"不得误判为 unsupported
    r_pay = client.post(
        "/api/workbench/modules/compose",
        headers=boss_h,
        json={"prompt": "帮我做一个填写回款进度和应收账款追踪看板"},
    )
    assert r_pay.status_code == 200
    assert r_pay.json()["mode"] == "compose"


def test_wo47_llm_hardening_clarify_roundtrip_and_role_isolation(
    seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-3/5 & P2-5：LLM 空 roles & pinned 钳制、clarify 规范往返、多角色 LLM 与 404 隔离。"""
    t, cfg = _seed_wo47_canary_tenant(seed, tmp_path)
    boss_c = _make_client(monkeypatch, t, cfg, user="owner", role="boss", with_llm=True)
    ops_c = _make_client(monkeypatch, t, cfg, user="ops1", role="ops", with_llm=True)
    fin_c = _make_client(monkeypatch, t, cfg, user="fin1", role="finance", with_llm=True)
    scm_c = _make_client(monkeypatch, t, cfg, user="scm1", role="scm", with_llm=True)

    boss_h = {**_auth("owner", "wo47-pass"), "X-SMB-CSRF": "1"}
    ops_h = {**_auth("ops1", "wo47-pass"), "X-SMB-CSRF": "1"}
    fin_h = {**_auth("fin1", "wo47-pass"), "X-SMB-CSRF": "1"}
    scm_h = {**_auth("scm1", "wo47-pass"), "X-SMB-CSRF": "1"}

    # 1. LLM 返回 role_shared + roles=[] + pinned=true -> 强制钳制为 private_owner 且 pinned=False
    monkeypatch.setattr(
        "shangmao.llm.gateway.httpx.stream",
        lambda *_a, **_kw: _FakeHttpxResp(
            _valid_store_spec_json(
                "权限钳制测试",
                pinned=True,
                suggested_scope="role_shared",
                suggested_roles=[],
            )
        ),
    )
    r_clamp = boss_c.post(
        "/api/workbench/modules/compose",
        headers=boss_h,
        json={"prompt": "做一个门店看板"},
    )
    assert r_clamp.status_code == 200
    assert r_clamp.json()["suggested_visibility_scope"] == "private_owner"
    assert r_clamp.json()["spec"]["pinned"] is False

    # 2. LLM 返回非 ASCII clarify id -> 规范为 q1，前端回传 clarifications={"q1": ...} 往返成功
    clarify_reply = json.dumps(
        {
            "mode": "clarify",
            "explanation": "请确认关注重点：",
            "questions": [
                {
                    "id": "中文非法键名",
                    "question": "查看门店时最关注哪项？",
                    "options": ["沉默流失预警", "热销商品排行"],
                }
            ],
        },
        ensure_ascii=False,
    )
    monkeypatch.setattr(
        "shangmao.llm.gateway.httpx.stream",
        lambda *_a, **_kw: _FakeHttpxResp(clarify_reply),
    )
    r_clar = boss_c.post(
        "/api/workbench/modules/compose",
        headers=boss_h,
        json={"prompt": "帮我看看门店情况"},
    )
    assert r_clar.status_code == 200
    qid = r_clar.json()["questions"][0]["id"]
    opt0 = r_clar.json()["questions"][0]["options"][0]
    assert qid == "q1"

    monkeypatch.setattr(
        "shangmao.llm.gateway.httpx.stream",
        lambda *_a, **_kw: _FakeHttpxResp(_valid_store_spec_json("澄清后门店看板")),
    )
    r_round2 = boss_c.post(
        "/api/workbench/modules/compose",
        headers=boss_h,
        json={"prompt": "帮我看看门店情况", "clarifications": {qid: opt0}},
    )
    assert r_round2.status_code == 200
    assert r_round2.json()["mode"] == "compose"

    # 3. finance / scm 走 LLM 路径成功且无越权敏感字段
    for cli, hdr, role in ((fin_c, fin_h, "finance"), (scm_c, scm_h, "scm")):
        r_role = cli.post(
            "/api/workbench/modules/compose",
            headers=hdr,
            json={"prompt": "帮我建一个经营巡检模块"},
        )
        assert r_role.status_code == 200
        assert r_role.json()["engine"] == "llm_verified"
        assert not contains_sensitive_keys(r_role.json(), role=role)

    # 4. ops 用 base_slug 指向 boss 私有草稿 -> RLS 兜底 404
    r_priv = boss_c.post(
        "/api/workbench/modules",
        headers=boss_h,
        json={
            "spec": json.loads(_valid_store_spec_json("老板私密草稿"))["spec"],
        },
    )
    assert r_priv.status_code == 200
    priv_slug = r_priv.json()["module"]["slug"]
    r_ops_404 = ops_c.post(
        "/api/workbench/modules/compose",
        headers=ops_h,
        json={"prompt": "帮我改一下这个看板", "base_slug": priv_slug},
    )
    assert r_ops_404.status_code == 404

    # 5. ops 面对越权输出 finance.margin_waterfall 的恶意 LLM -> 3 轮全拦，最终 unsupported
    evil_fin = json.dumps(
        {
            "mode": "compose",
            "explanation": "尝试越权",
            "spec": {
                "schema_version": "1.0",
                "title": "越权毛利",
                "subtitle": "",
                "icon": "wallet",
                "menu_group": "finance_board",
                "pinned": False,
                "default_filters": {"preset": "default", "enabled": ["period"]},
                "sections": [
                    {
                        "id": "s1",
                        "title": "毛利",
                        "widgets": [
                            {
                                "id": "w1",
                                "widget_type": "waterfall",
                                "title": "财务毛利瀑布",
                                "dataset_id": "finance.margin_waterfall",
                                "params": {},
                                "layout": {
                                    "pc_cols": 12,
                                    "mobile_priority": 1,
                                    "mobile_default_rows": 8,
                                },
                            }
                        ],
                    }
                ],
            },
        },
        ensure_ascii=False,
    )
    ops_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "shangmao.llm.gateway.httpx.stream",
        lambda _m, _u, *, headers, json, timeout: (
            ops_calls.append(json),
            _FakeHttpxResp(evil_fin),
        )[1],
    )
    r_ops = ops_c.post(
        "/api/workbench/modules/compose",
        headers=ops_h,
        json={"prompt": "给我看毛利瀑布和应收账款"},
    )
    assert r_ops.status_code == 200
    assert len(ops_calls) == 3
    assert "finance.margin_waterfall" not in ops_calls[0]["messages"][0]["content"]
    assert r_ops.json()["mode"] == "unsupported"
    assert not contains_sensitive_keys(r_ops.json(), role="ops")


def test_wo47_security_matrix_and_storage_redaction(
    seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 /compose 安全矩阵（Demo/sales/CSRF/Origin/422 含尾部换行）与 POST/PUT 脱敏截断落库。"""
    t, cfg = _seed_wo47_canary_tenant(seed, tmp_path)
    client = _make_client(monkeypatch, t, cfg, user="owner", role="boss", with_llm=False)
    sales_c = _make_client(monkeypatch, t, cfg, user="sales1", role="sales", with_llm=False)

    assert (
        client.post(
            "/api/workbench/modules/compose?demo=1",
            headers={"X-SMB-CSRF": "1"},
            json={"prompt": "做一个门店看板"},
        ).status_code
        == 403
    )
    assert (
        sales_c.post(
            "/api/workbench/modules/compose",
            headers={**_auth("sales1", "wo47-pass"), "X-SMB-CSRF": "1"},
            json={"prompt": "做一个门店看板"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/workbench/modules/compose",
            headers=_auth("owner", "wo47-pass"),
            json={"prompt": "做一个门店看板"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/workbench/modules/compose",
            headers={
                **_auth("owner", "wo47-pass"),
                "X-SMB-CSRF": "1",
                "Origin": "https://evil.example",
            },
            json={"prompt": "做一个门店看板"},
        ).status_code
        == 403
    )
    # 明确验证 cross-site Sec-Fetch-Site 返回 403
    assert (
        client.post(
            "/api/workbench/modules/compose",
            headers={
                **_auth("owner", "wo47-pass"),
                "X-SMB-CSRF": "1",
                "Sec-Fetch-Site": "cross-site",
            },
            json={"prompt": "做一个门店看板"},
        ).status_code
        == 403
    )
    # P2-5：尾部带换行的 clarification key 必须被 fullmatch 拦成 422
    assert (
        client.post(
            "/api/workbench/modules/compose",
            headers={**_auth("owner", "wo47-pass"), "X-SMB-CSRF": "1"},
            json={"prompt": "做一个门店看板", "clarifications": {"focus\n": "门店"}},
        ).status_code
        == 422
    )

    # POST + PUT 传入超长 source_prompt（>500 字符）与含金丝雀的 change_note -> 均脱敏截断落库不 422
    boss_h = {**_auth("owner", "wo47-pass"), "X-SMB-CSRF": "1"}
    spec_obj = json.loads(_valid_store_spec_json("脱敏落库模块"))["spec"]
    spec_obj["title"] = "脱敏落库模块"
    long_prompt = (
        f"查{CANARY_CUSTOMER_CORE}的{CANARY_PRODUCT}，联系{CANARY_PHONE_SEP}，金额1.2亿；"
        + "补充说明" * 160
    )
    assert 600 < len(long_prompt) <= 1000
    r_create = client.post(
        "/api/workbench/modules",
        headers=boss_h,
        json={
            "spec": spec_obj,
            "source_prompt": long_prompt,
            "change_note": f"为{CANARY_CUSTOMER_CORE}建草稿，电话{CANARY_PHONE_SEP}",
        },
    )
    assert r_create.status_code == 200
    slug = r_create.json()["module"]["slug"]

    r_put = client.put(
        f"/api/workbench/modules/{slug}",
        headers={**boss_h, "If-Match": "1"},
        json={
            "spec": spec_obj,
            "expected_version": 1,
            "source_prompt": f"AI微调{CANARY_CUSTOMER_CORE}单号{CANARY_DOC_NO}",
            "change_note": f"更新{CANARY_REP_RAW}看板",
        },
    )
    assert r_put.status_code == 200

    with seed.session() as s:
        mod_prompt = s.scalar(
            text(
                "SELECT source_prompt FROM cockpit_custom_modules"
                " WHERE tenant_id = :t AND slug = :s"
            ),
            {"t": t, "s": slug},
        )
        revs = s.execute(
            text(
                "SELECT r.spec_version, r.source_prompt, r.change_note"
                " FROM cockpit_module_revisions r"
                " JOIN cockpit_custom_modules m ON m.module_id = r.module_id"
                " WHERE m.tenant_id = :t AND m.slug = :s ORDER BY r.spec_version"
            ),
            {"t": t, "s": slug},
        ).all()

    assert mod_prompt
    assert len(mod_prompt) <= 500
    assert len(revs) == 2
    all_persisted = " ".join(
        [mod_prompt, *(f"{r[1]} {r[2]}" for r in revs)]
    )
    for secret in (
        CANARY_CUSTOMER_CORE,
        CANARY_PRODUCT,
        CANARY_PHONE_SEP,
        CANARY_DOC_NO,
        CANARY_REP_RAW,
    ):
        assert secret not in all_persisted
    assert "⟦C" in revs[1][1]
