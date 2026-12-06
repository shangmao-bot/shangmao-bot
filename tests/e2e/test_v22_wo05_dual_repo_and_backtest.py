"""V22-WO-05 端到端联调与时间切分回测：
1. 开源仓 <-> 独立闭源云服务真进程联调（激活、满血重算、异步 X25519 取后即焚、
   四账归因、资金止血、转入 /v2、线缆零敏感词与云端零落盘审计、5 岗 RLS 边界）；
2. 历史时间切分回测（隐藏最近 30 天，严防未来泄漏，客观验证复购/断单/补品清单命中）；
3. 纯离线零外传总闸（SMB_ZERO_EGRESS=1 保证零出网且无缝回退本地清单）。
"""

from __future__ import annotations

import gzip
import json
import os
import socket
import sqlite3
import subprocess
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.app import create_app
from shangmao.remote_brain.bridge import (
    build_anonymized_outlet_scoring_payload,
    load_remote_brain_config,
    save_remote_brain_config,
)
from shangmao.remote_brain.client import RemoteBrainClient, RemoteBrainCredentials
from shangmao.sales.local_fallback_lists import (
    compute_local_churn_alerts,
    compute_local_fallback_gap_lists,
    compute_local_restock_due,
)

pytestmark = pytest.mark.e2e


def _find_sibling_brain_cloud_repo() -> Path | None:
    env_dir = os.environ.get("SMB_BRAIN_CLOUD_REPO", "").strip()
    if env_dir:
        p = Path(env_dir)
        if p.is_dir():
            return p
    for ancestor_idx in (3, 4):
        if len(Path(__file__).resolve().parents) > ancestor_idx:
            cand = Path(__file__).resolve().parents[ancestor_idx] / "shangmao-brain-cloud"
            if (cand / ".venv" / "bin" / "python").is_file():
                return cand
    return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _WireSpyTransport(httpx.BaseTransport):
    """包装真实 HTTPTransport，记录每一笔出网 URL 与解压后的明文字节，用于零泄漏审计。"""

    def __init__(self) -> None:
        self._inner = httpx.HTTPTransport()
        self.captures: list[dict[str, Any]] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        raw_bytes = request.read()
        encoding = request.headers.get("content-encoding", "").lower()
        decoded = gzip.decompress(raw_bytes) if encoding == "gzip" and raw_bytes else raw_bytes
        self.captures.append(
            {
                "method": request.method,
                "url": str(request.url),
                "encoding": encoding,
                "wire_bytes_len": len(raw_bytes),
                "decoded_text": decoded.decode("utf-8", errors="replace"),
            }
        )
        return self._inner.handle_request(request)

    def close(self) -> None:
        self._inner.close()


def _seed_full_e2e_tenant(admin_engine, tenant_id: str, as_of: date) -> dict[str, Any]:
    with Session(admin_engine) as s, s.begin():
        bid = int(
            s.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:tid, :cut, 'synth_e2e', :bh) RETURNING batch_id"
                ),
                {
                    "tid": tenant_id,
                    "cut": datetime(as_of.year, as_of.month, as_of.day, 18, 0, tzinfo=timezone.utc),
                    "bh": f"e2e-{tenant_id}",
                },
            ).scalar_one()
        )
        wh = int(
            s.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:tid, '中心主仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"tid": tenant_id},
            ).scalar_one()
        )

        # 4 个 SKU：核心无糖茶、包装水、需冷链酸奶、以及 1 个缺货商品（绝不可被推荐）
        skus: dict[str, int] = {}
        sku_defs = [
            ("tea", "绝密无糖青茶500ml", "rtd_beverage", [], 120),
            ("water", "绝密矿泉水550ml", "packaged_water", [], 200),
            ("dairy", "绝密低温酸奶200g", "dairy_chilled", ["cold_chain"], 80),
            ("oos", "绝密缺货苏打水", "rtd_beverage", [], 0),
        ]
        for key, pname, bcat, tags, avail in sku_defs:
            pid = int(
                s.execute(
                    text(
                        "INSERT INTO std_products"
                        " (tenant_id, sku, name, base_category, channel_scope, attr_tags)"
                        " VALUES (:tid, :sku, :n, :cat, 'all_channels', :tags)"
                        " RETURNING product_id"
                    ),
                    {
                        "tid": tenant_id,
                        "sku": f"E2E-{key}-{tenant_id}",
                        "n": pname,
                        "cat": bcat,
                        "tags": tags,
                    },
                ).scalar_one()
            )
            skus[key] = pid
            s.execute(
                text(
                    "INSERT INTO std_inventory_snapshots"
                    " (tenant_id, snapshot_date, warehouse_id, product_id,"
                    "  on_hand, allocated, available)"
                    " VALUES (:tid, :sd, :wh, :pid, :av, 0, :av)"
                ),
                {"tid": tenant_id, "sd": as_of, "wh": wh, "pid": pid, "av": avail},
            )

        # 6 家老店（带明确秘密真实店名用于验证零出网泄漏）
        stores: dict[str, int] = {}
        store_defs = [
            ("peer1", "极密一号模范便利", "rep-1", True, False),
            ("peer2", "极密二号标杆超市", "rep-1", True, False),
            ("peer3", "极密三号旗舰终端", "rep-2", True, False),
            ("peer4", "极密四号社区店", "rep-2", True, False),
            ("target_gap", "极密五号缺品待补店", "rep-1", True, False),
            ("churn_vip", "极密六号断单大客", "rep-2", False, False),
        ]
        for key, sname, rep, has_c, has_f in store_defs:
            cid = int(
                s.execute(
                    text(
                        "INSERT INTO std_customers"
                        " (tenant_id, name, customer_role, has_cooler, has_freezer)"
                        " VALUES (:tid, :n, 'terminal', :hc, :hf) RETURNING customer_id"
                    ),
                    {"tid": tenant_id, "n": sname, "hc": has_c, "hf": has_f},
                ).scalar_one()
            )
            stores[key] = cid
            s.execute(
                text(
                    'WITH _ins AS (INSERT INTO sync_batches (tenant_id, data_cutoff_at, '
                    'exporter_name, batch_hash) SELECT CAST(:tid AS text), now(), '
                    "'test-fixture', 'test-assign-' || CAST(:tid AS text) WHERE NOT EXISTS "
                    '(SELECT 1 FROM sync_batches WHERE tenant_id = CAST(:tid AS text)) ON '
                    'CONFLICT (tenant_id, batch_hash) DO NOTHING RETURNING batch_id), _b AS '
                    '(SELECT batch_id FROM _ins UNION ALL SELECT batch_id FROM sync_batches '
                    'WHERE tenant_id = CAST(:tid AS text)) INSERT INTO std_assignments '
                    '(tenant_id, customer_id, rep_user_id, valid_from, assignment_source, '
                    "import_batch_id) VALUES (:tid, :cid, :rep, DATE '2026-01-01', "
                    "'erp_master', (SELECT batch_id FROM _b LIMIT 1))"
                ),
                {"tid": tenant_id, "cid": cid, "rep": rep},
            )

        def _add_order(
            cid: int,
            doc_no: str,
            bd: date,
            items: list[tuple[int, int, int]],
        ) -> None:
            oid = int(
                s.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at,"
                        "  billing_customer_id, delivery_store_id, batch_id)"
                        " VALUES (:tid, :doc, :bd, :pa, :cid, :cid, :bid) RETURNING order_id"
                    ),
                    {
                        "tid": tenant_id,
                        "doc": doc_no,
                        "bd": bd,
                        "pa": datetime(bd.year, bd.month, bd.day, 10, 0, tzinfo=timezone.utc),
                        "cid": cid,
                        "bid": bid,
                    },
                ).scalar_one()
            )
            for pid, qty, price_cents in items:
                s.execute(
                    text(
                        "INSERT INTO std_sales_order_lines"
                        " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                        "  trade_unit_price_cents, base_unit, base_qty)"
                        " VALUES (:tid, :oid, :pid, '箱', :q, :p, '瓶', :bq)"
                    ),
                    {
                        "tid": tenant_id,
                        "oid": oid,
                        "pid": pid,
                        "q": qty,
                        "p": price_cents,
                        "bq": qty * 12,
                    },
                )

        # 4 家模范同行店近 60 天反复采购 tea + water + dairy + oos
        for idx, pkey in enumerate(("peer1", "peer2", "peer3", "peer4"), start=1):
            for step, offset in enumerate((45, 30, 15, 4), start=1):
                _add_order(
                    stores[pkey],
                    f"P-{idx}-{step}-{tenant_id}",
                    as_of - timedelta(days=offset),
                    [
                        (skus["tea"], 4, 4800),
                        (skus["water"], 5, 2400),
                        (skus["dairy"], 2, 6000),
                        (skus["oos"], 1, 3600),
                    ],
                )

        # target_gap 只买过 water（缺 tea 和 dairy，且缺货 oos 绝不能推给它）
        for step, offset in enumerate((42, 28, 14), start=1):
            _add_order(
                stores["target_gap"],
                f"TG-{step}-{tenant_id}",
                as_of - timedelta(days=offset),
                [(skus["water"], 2, 2400)],
            )

        # churn_vip 曾每 10 天高频拿货，但已断单 35 天，且近期有 2 笔退货 + 逾期应收
        for step, offset in enumerate((75, 65, 55, 45, 35), start=1):
            _add_order(
                stores["churn_vip"],
                f"CH-{step}-{tenant_id}",
                as_of - timedelta(days=offset),
                [(skus["tea"], 5, 4800)],
            )
        for r_idx, offset in enumerate((40, 36), start=1):
            rbd = as_of - timedelta(days=offset)
            s.execute(
                text(
                    "INSERT INTO std_returns"
                    " (tenant_id, doc_no, business_date, posted_at, customer_id, reason, batch_id)"
                    " VALUES (:tid, :doc, :bd, :pa, :cid, '破损退货', :bid)"
                ),
                {
                    "tid": tenant_id,
                    "doc": f"RET-{r_idx}-{tenant_id}",
                    "bd": rbd,
                    "pa": datetime(rbd.year, rbd.month, rbd.day, 14, 0, tzinfo=timezone.utc),
                    "cid": stores["churn_vip"],
                    "bid": bid,
                },
            )
        s.execute(
            text(
                "INSERT INTO std_ar_snapshots"
                " (tenant_id, snapshot_date, customer_id, balance_cents)"
                " VALUES (:tid, :sd, :cid, 128000)"
            ),
            {"tid": tenant_id, "sd": as_of, "cid": stores["churn_vip"]},
        )

        # 高德 500m 网格先验 + 空白高潜候选店（含极密真实名）
        s.execute(
            text(
                "INSERT INTO geo_grid_priors"
                " (tenant_id, grid_key, facility_bands_json, competitor_bands_json,"
                "  observed_at, expires_at)"
                " VALUES (:tid, 'G_500M_CORE_A', CAST(:fb AS jsonb), CAST(:cb AS jsonb),"
                "         now(), now() + interval '30 days')"
            ),
            {
                "tid": tenant_id,
                "fb": json.dumps(
                    {
                        "residential": "gt_10",
                        "office": "3_5",
                        "school": "1_2",
                        "factory_park": "0",
                        "hospital": "1_2",
                        "transport": "3_5",
                        "food_entertainment": "6_10",
                        "convenience_retail": "3_5",
                    }
                ),
                "cb": json.dumps({"lt_300m": "1_2", "300_600m": "3_5", "600_1000m": "gt_5"}),
            },
        )
        s.execute(
            text(
                "INSERT INTO mkt_prospect_outlets"
                " (tenant_id, prospect_id, name, format_code, grid_key,"
                "  nearest_customer_id, nearest_distance_band, chain_signal,"
                "  boss_status, business_proxy_json)"
                " VALUES (:tid, 'P_BLANK_001', '绝密空白高潜便利店', 'mini_mart', 'G_500M_CORE_A',"
                "         :ncid, 'le_300m', 'independent', 'active', CAST(:bp AS jsonb))"
            ),
            {
                "tid": tenant_id,
                "ncid": stores["peer1"],
                "bp": json.dumps(
                    {
                        "open_status": "open",
                        "rating_band": "high",
                        "cost_band": "mid",
                        "nearby_same_format_customer_ids": [
                            stores["peer1"],
                            stores["peer2"],
                            stores["peer3"],
                        ],
                    }
                ),
            },
        )

    return {"stores": stores, "skus": skus}


def test_dual_repo_live_e2e_full_journey_and_zero_leak_audit(
    admin_engine, seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud_repo = _find_sibling_brain_cloud_repo()
    if cloud_repo is None:
        pytest.skip("sibling private brain-cloud repo not present in standalone public tree")

    cloud_python = cloud_repo / ".venv" / "bin" / "python"
    meta_db = tmp_path / "cloud_meta.sqlite3"
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"

    cloud_env = os.environ.copy()
    cloud_env["BRAIN_CLOUD_META_DB_PATH"] = str(meta_db)
    cloud_env["BRAIN_CLOUD_ENV"] = "prod"
    cloud_env["PYTHONPATH"] = str(cloud_repo / "src")

    # 1. 使用真实闭源 CLI 签发社区激活码
    code_proc = subprocess.run(
        [
            str(cloud_python),
            "-m",
            "brain_cloud.cli",
            "issue-code",
            "--max-uses",
            "2",
            "--ttl-days",
            "7",
        ],
        cwd=cloud_repo,
        env=cloud_env,
        capture_output=True,
        text=True,
        check=True,
    )
    activation_code = code_proc.stdout.strip().splitlines()[-1].strip()
    assert len(activation_code) >= 8

    # 2. 启动真实闭源云端 FastAPI 进程（零业务落盘、RAM-only 作业库）
    srv = subprocess.Popen(
        [
            str(cloud_python),
            "-m",
            "brain_cloud.cli",
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=cloud_repo,
        env=cloud_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # 等待健康检查就绪（禁用代理以免受本机 ALL_PROXY 干扰回环地址）
        ready = False
        with httpx.Client(trust_env=False, timeout=1.0) as probe_cli:
            for _ in range(50):
                try:
                    r = probe_cli.get(f"{base_url}/healthz")
                    if r.status_code == 200:
                        ready = True
                        break
                except Exception:
                    time.sleep(0.1)
        if not ready:
            stderr_tail = ""
            if srv.poll() is not None and srv.stderr is not None:
                stderr_tail = srv.stderr.read()
            raise AssertionError(
                f"闭源云服务未在规定时间内就绪 (rc={srv.poll()}): {stderr_tail}"
            )

        monkeypatch.setenv("SMB_LOCAL_PASSWORD", "StrongE2EPass!2026")
        monkeypatch.setenv("SMB_LINK_SECRET", "strong_e2e_link_secret_for_signed_detail_links_32b!")
        monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
        # 生产默认仅允许 https 公网地址；本用例真实拉起 127.0.0.1 闭源云进程，须显式声明本地联调模式
        monkeypatch.setenv("SMB_ALLOW_INSECURE_CLOUD_URL", "1")

        as_of = date(2026, 11, 30)
        tid = f"t-v22-e2e-{seed.tenant_id}"
        seeded = _seed_full_e2e_tenant(admin_engine, tid, as_of)
        cfg_dir = tmp_path / "tenant_cfg"
        cfg_dir.mkdir(parents=True, exist_ok=True)

        spy = _WireSpyTransport()
        shared_httpx = httpx.Client(transport=spy, timeout=20.0, trust_env=False)
        boss_auth = ("boss-1", "StrongE2EPass!2026")
        sales_auth = ("rep-1", "StrongE2EPass!2026")
        csrf = {"X-SMB-CSRF": "1", "Origin": "http://testserver"}

        boss_app = create_app(
            config_dir=cfg_dir,
            local_identity=(tid, "boss-1", "boss"),
            brain_http_client_factory=lambda: shared_httpx,
        )
        boss_cli = TestClient(boss_app)

        # 3. 老板一键激活云端智脑
        act_resp = boss_cli.post(
            "/api/workbench/radar/activate",
            auth=boss_auth,
            headers=csrf,
            json={
                "cloud_base_url": base_url,
                "activation_code": activation_code,
                "instance_label": "e2e_dealer_01",
            },
        )
        assert act_resp.status_code == 200, act_resp.text
        act_data = act_resp.json()
        assert act_data["ok"] is True
        assert act_data["instance_id"]

        # 核验 Ed25519 私钥文件权限 0o600
        key_file = cfg_dir / "keys" / f"{tid}_remote_brain_ed25519.key"
        assert key_file.is_file()
        assert (key_file.stat().st_mode & 0o777) == 0o600

        # 4. 满血版刷新五大清单（命中真实闭源引擎）
        ref_resp = boss_cli.post(
            "/api/workbench/radar/refresh",
            auth=boss_auth,
            headers=csrf,
            json={"as_of_date": as_of.isoformat()},
        )
        assert ref_resp.status_code == 200, ref_resp.text
        ref_data = ref_resp.json()
        assert ref_data["run_mode"] == "full_cloud", f"意外降级: {ref_data}"
        assert ref_data["counts"]["high_pot_prospect"] >= 1
        assert ref_data["counts"]["gap_sell"] >= 1
        assert ref_data["counts"]["churn_alert"] >= 1

        # 核验缺货商品绝不会出现在 gap_sell 清单中
        gap_resp = boss_cli.get("/api/workbench/radar/lists/gap_sell", auth=boss_auth)
        assert gap_resp.status_code == 200
        gap_pids = {it["product_id"] for it in gap_resp.json()["items"]}
        assert seeded["skus"]["oos"] not in gap_pids

        # 5. 异步 X25519 端到端加密通道 + 取后即焚真机验证
        with Session(admin_engine) as s:
            cfg = load_remote_brain_config(s, tid)
            assert cfg is not None
            payload, anon_map, _, _ = build_anonymized_outlet_scoring_payload(s, tid, as_of)
        direct_cli = RemoteBrainClient(
            tenant_id=tid,
            config_dir=cfg_dir,
            credentials=RemoteBrainCredentials(
                base_url=base_url,
                instance_id=cfg["instance_id"],
                key_path=Path(cfg["key_file_ref"]),
            ),
            http_client=shared_httpx,
        )
        async_res = direct_cli.score_outlets(
            payload, anon_map=anon_map, force_async_encrypted=True
        )
        assert async_res["engine_version"]
        assert len(async_res["high_potential_prospects"]) >= 1
        # 验证第二次拉取同一个 job_id 必定返回 404（取后即焚）
        job_fetches = [
            c["url"]
            for c in spy.captures
            if c["method"] == "GET" and "/v1/brain/outlet-scoring/jobs/" in c["url"]
        ]
        assert job_fetches, "未捕获异步作业拉取请求"
        job_path = "/v1/brain/outlet-scoring/jobs/" + job_fetches[-1].split("/")[-1]
        second_poll = direct_cli._send("GET", job_path, b"")
        assert second_poll.status_code == 404

        # 6. 断单四账归因 + 负毛利/资金止血（真实闭源专家引擎）+ 一键转入 /v2
        churn_resp = boss_cli.post(
            "/api/workbench/radar/diagnose/churn",
            auth=boss_auth,
            headers=csrf,
            json={"customer_id": seeded["stores"]["churn_vip"], "as_of_date": as_of.isoformat()},
        )
        assert churn_resp.status_code == 200, churn_resp.text
        churn_data = churn_resp.json()
        assert churn_data["mode"] == "cloud"
        assert churn_data["store_name"] == "极密六号断单大客"
        assert churn_data["summary_text"]
        assert len(churn_data["boss_options"]) >= 1
        assert len(churn_data["local_signed_links"]) == 1
        assert churn_data["local_signed_links"][0]["url"].startswith("/d")

        bleed_resp = boss_cli.post(
            "/api/workbench/radar/diagnose/bleed-stop",
            auth=boss_auth,
            headers=csrf,
            json={"as_of_date": as_of.isoformat()},
        )
        assert bleed_resp.status_code == 200, bleed_resp.text
        assert bleed_resp.json()["mode"] == "cloud"

        adopt_resp = boss_cli.post(
            "/api/workbench/radar/adopt-to-v2",
            auth=boss_auth,
            headers=csrf,
            json={
                "kind": "churn",
                "title": "核查断单大客退货与超期应收",
                "detail": churn_data["summary_text"][:200],
                "customer_id": seeded["stores"]["churn_vip"],
            },
        )
        assert adopt_resp.status_code == 200
        assert adopt_resp.json()["action_id"] > 0

        # 7. 业务员权限与片区 RLS 隔离验证（零管理权限、看不到 mgmt_only 与 rep-2 客户）
        sales_app = create_app(
            config_dir=cfg_dir,
            local_identity=(tid, "rep-1", "sales"),
            brain_http_client_factory=lambda: shared_httpx,
        )
        sales_cli = TestClient(sales_app)
        assert (
            sales_cli.get("/api/workbench/radar/lists/high_pot_prospect", auth=sales_auth).json()[
                "items"
            ]
            == []
        )
        sales_gap_cids = {
            it["customer_id"]
            for it in sales_cli.get("/api/workbench/radar/lists/gap_sell", auth=sales_auth).json()[
                "items"
            ]
        }
        assert seeded["stores"]["peer3"] not in sales_gap_cids
        assert seeded["stores"]["churn_vip"] not in sales_gap_cids
        assert (
            sales_cli.post(
                "/api/workbench/radar/diagnose/bleed-stop", auth=sales_auth, headers=csrf, json={}
            ).status_code
            == 403
        )

        # 8. 线缆字节级零敏感信息审计（绝不允许任何真实店名/品名/空白店名/成本字段出网！）
        assert len(spy.captures) >= 5
        forbidden_wire_tokens = (
            "极密一号",
            "极密二号",
            "极密五号",
            "极密六号",
            "绝密无糖青茶",
            "绝密矿泉水",
            "绝密空白高潜便利店",
            "unit_cost_cents",
            "revenue_cents",
            "balance_cents",
            "G_500M_CORE_A",
        )
        for cap in spy.captures:
            body_txt = cap["decoded_text"]
            for token in forbidden_wire_tokens:
                assert token not in body_txt, f"出网请求 {cap['url']} 疑似泄漏敏感词: {token}"

        # 9. 闭源云端 SQLite 零业务落盘审计（仅允许元数据表，绝不含任何门店/匿名ID/业务分数）
        with sqlite3.connect(meta_db) as conn:
            tbl_rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
            tables = [r[0] for r in tbl_rows]
            dumped = "\n".join(
                str(row) for tbl in tables for row in conn.execute(f'SELECT * FROM "{tbl}"')
            )
            for forbidden in ("极密", "绝密", "st_0001", "sk_0001", "pr_0001", "gap_sell"):
                assert forbidden not in dumped, f"云端 SQLite 疑似残留业务数据: {forbidden}"
        shared_httpx.close()
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except subprocess.TimeoutExpired:
            srv.kill()


def test_temporal_holdout_backtest_no_future_leakage(admin_engine, seed) -> None:
    """时间切分回测：在 T-30d 切分点生成清单，用 [T-29d..T] 留出窗校验命中与零泄漏。"""
    t_end = date(2026, 11, 30)
    cutoff = t_end - timedelta(days=30)  # 2026-10-31
    tid = f"t-v22-bt-{seed.tenant_id}"

    with Session(admin_engine) as s, s.begin():
        bid = int(
            s.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:tid, :cut, 'synth_bt', :bh) RETURNING batch_id"
                ),
                {
                    "tid": tid,
                    "cut": datetime(t_end.year, t_end.month, t_end.day, 18, 0, tzinfo=timezone.utc),
                    "bh": f"bt-{tid}",
                },
            ).scalar_one()
        )
        wh = int(
            s.execute(
                text(
                    "INSERT INTO std_warehouses (tenant_id, name, warehouse_type, is_sellable)"
                    " VALUES (:tid, '回测仓', 'main', TRUE) RETURNING warehouse_id"
                ),
                {"tid": tid},
            ).scalar_one()
        )
        p_core = int(
            s.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:tid, :sku, '回测核心水', 'packaged_water') RETURNING product_id"
                ),
                {"tid": tid, "sku": f"BT-W-{tid}"},
            ).scalar_one()
        )
        p_hero = int(
            s.execute(
                text(
                    "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                    " VALUES (:tid, :sku, '回测爆款茶', 'rtd_beverage') RETURNING product_id"
                ),
                {"tid": tid, "sku": f"BT-T-{tid}"},
            ).scalar_one()
        )
        for pid in (p_core, p_hero):
            s.execute(
                text(
                    "INSERT INTO std_inventory_snapshots"
                    " (tenant_id, snapshot_date, warehouse_id, product_id,"
                    "  on_hand, allocated, available)"
                    " VALUES (:tid, :sd, :wh, :pid, 500, 0, 500)"
                ),
                {"tid": tid, "sd": t_end, "wh": wh, "pid": pid},
            )

        def _mk_store(name: str) -> int:
            return int(
                s.execute(
                    text(
                        "INSERT INTO std_customers (tenant_id, name, customer_role)"
                        " VALUES (:tid, :n, 'terminal') RETURNING customer_id"
                    ),
                    {"tid": tid, "n": name},
                ).scalar_one()
            )

        def _order(cid: int, doc: str, bd: date, pids: list[int]) -> None:
            oid = int(
                s.execute(
                    text(
                        "INSERT INTO std_sales_orders"
                        " (tenant_id, doc_no, business_date, posted_at,"
                        "  billing_customer_id, delivery_store_id, batch_id)"
                        " VALUES (:tid, :doc, :bd, :pa, :cid, :cid, :bid) RETURNING order_id"
                    ),
                    {
                        "tid": tid,
                        "doc": doc,
                        "bd": bd,
                        "pa": datetime(bd.year, bd.month, bd.day, 10, 0, tzinfo=timezone.utc),
                        "cid": cid,
                        "bid": bid,
                    },
                ).scalar_one()
            )
            for pid in pids:
                s.execute(
                    text(
                        "INSERT INTO std_sales_order_lines"
                        " (tenant_id, order_id, product_id, trade_unit, trade_qty,"
                        "  trade_unit_price_cents, base_unit, base_qty)"
                        " VALUES (:tid, :oid, :pid, '箱', 3, 3000, '瓶', 36)"
                    ),
                    {"tid": tid, "oid": oid, "pid": pid},
                )

        # 4 家单品超期该补未补店：p_hero 每 7 天拿货（最近一单在 cutoff-11d >= 1.5x），
        # 但整店在 cutoff-3d 仍在买 p_core（活跃非流失），留出窗 cutoff+2d 真实复购 p_hero
        restock_stores = [_mk_store(f"回测复购店{i}") for i in range(1, 5)]
        for i, cid in enumerate(restock_stores, start=1):
            for step, off in enumerate((39, 32, 25, 18, 11), start=1):
                _order(cid, f"RS-{i}-{step}-{tid}", cutoff - timedelta(days=off), [p_core, p_hero])
            _order(cid, f"RS-ACT-{i}-{tid}", cutoff - timedelta(days=3), [p_core])
            # 留出窗内的真实复购（不可被 cutoff 查询提前窥见！）
            _order(cid, f"RS-FUT-{i}-{tid}", cutoff + timedelta(days=2), [p_core, p_hero])

        # 2 家真实断单店：切分前每 10 天拿货但已停购 35 天，留出窗内零订单
        churn_stores = [_mk_store(f"回测断单店{i}") for i in range(1, 3)]
        for i, cid in enumerate(churn_stores, start=1):
            for step, off in enumerate((75, 65, 55, 45, 35), start=1):
                _order(cid, f"CH-{i}-{step}-{tid}", cutoff - timedelta(days=off), [p_core, p_hero])

        # 2 家补品潜力店：切分前只买 p_core，留出窗内真实引入了 p_hero
        gap_stores = [_mk_store(f"回测补品店{i}") for i in range(1, 3)]
        for i, cid in enumerate(gap_stores, start=1):
            for step, off in enumerate((45, 30, 15), start=1):
                _order(cid, f"GP-{i}-{step}-{tid}", cutoff - timedelta(days=off), [p_core])
            _order(cid, f"GP-FUT-{i}-{tid}", cutoff + timedelta(days=10), [p_core, p_hero])

    # 在 cutoff 时间点运行清单，严禁窥视留出窗
    with Session(admin_engine) as s:
        restock_pred = compute_local_restock_due(s, tid, cutoff)
        churn_pred = compute_local_churn_alerts(s, tid, cutoff)
        gap_pred, _ = compute_local_fallback_gap_lists(s, tid, cutoff)

        # 读取留出窗 (cutoff, t_end] 的真实成交作为基准真值
        future_orders = s.execute(
            text(
                "SELECT DISTINCT COALESCE(o.delivery_store_id, o.billing_customer_id), l.product_id"
                " FROM std_sales_orders o"
                " JOIN std_sales_order_lines l"
                "   ON l.order_id = o.order_id AND l.tenant_id = o.tenant_id"
                " WHERE o.tenant_id = :tid AND o.business_date > :cut AND o.business_date <= :end"
            ),
            {"tid": tid, "cut": cutoff, "end": t_end},
        ).all()

    future_stores = {int(r[0]) for r in future_orders}
    future_pairs = {(int(r[0]), int(r[1])) for r in future_orders}

    # 1) 复购到期清单在留出窗真实复购命中率
    pred_restock_cids = {r.customer_id for r in restock_pred if r.customer_id is not None}
    assert set(restock_stores).issubset(pred_restock_cids)
    restock_hit_rate = len(pred_restock_cids & future_stores) / max(1, len(pred_restock_cids))
    assert restock_hit_rate >= 0.66

    # 2) 断单预警清单中，真实继续停购（留出窗无单）的精确率 == 100%
    pred_churn_cids = {r.customer_id for r in churn_pred if r.customer_id is not None}
    assert set(churn_stores).issubset(pred_churn_cids)
    true_churn_precision = len(pred_churn_cids - future_stores) / max(1, len(pred_churn_cids))
    assert true_churn_precision == 1.0

    # 3) 补品推荐在留出窗真实被引入的命中（证明无未来泄漏且有效命中）
    pred_gap_pairs = {
        (r.customer_id, r.product_id)
        for r in gap_pred
        if r.customer_id is not None and r.product_id is not None
    }
    assert all((cid, p_hero) in pred_gap_pairs for cid in gap_stores)
    assert len(pred_gap_pairs & future_pairs) >= len(gap_stores)


def test_zero_egress_lock_blocks_all_cloud_calls_and_falls_back_cleanly(
    admin_engine, seed, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SMB_ZERO_EGRESS=1 开启时，即便库中已激活云端，刷新清单也必须零出网并无缝降级本地模式。"""
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "StrongZeroPass!2026")
    monkeypatch.setenv("SMB_ZERO_EGRESS", "1")
    # 仅为把 http 回环地址写入已激活配置以构造「库中已激活云端」前提；出网仍由 SMB_ZERO_EGRESS 硬拦
    monkeypatch.setenv("SMB_ALLOW_INSECURE_CLOUD_URL", "1")

    as_of = date(2026, 11, 30)
    tid = f"t-v22-zero-{seed.tenant_id}"
    _seed_full_e2e_tenant(admin_engine, tid, as_of)

    with Session(admin_engine) as s, s.begin():
        save_remote_brain_config(
            s,
            tid,
            cloud_base_url="http://127.0.0.1:9",
            instance_id="inst_zero_test",
            pubkey_fingerprint="0" * 16,
            key_file_ref=str(tmp_path / "dummy.key"),
            is_enabled=True,
            updated_by="boss-1",
        )

    spy = _WireSpyTransport()
    cli_http = httpx.Client(transport=spy)
    app = create_app(
        config_dir=tmp_path,
        local_identity=(tid, "boss-1", "boss"),
        brain_http_client_factory=lambda: cli_http,
    )
    client = TestClient(app)
    resp = client.post(
        "/api/workbench/radar/refresh",
        auth=("boss-1", "StrongZeroPass!2026"),
        headers={"X-SMB-CSRF": "1", "Origin": "http://testserver"},
        json={"as_of_date": as_of.isoformat()},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["run_mode"] == "local_fallback"
    assert "SMB_ZERO_EGRESS" in data.get("fallback_reason", "")
    assert len(spy.captures) == 0, "SMB_ZERO_EGRESS=1 期间发生了非预期出网请求"
    cli_http.close()
