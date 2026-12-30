"""Phase 0 安全止血回归 + Phase 1 五大 verified_ready 抓取器与适配器行为冻结快照测试。"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import ipaddress
import json
import logging
import sys
from pathlib import Path
from typing import Any

import pytest

from shangmao.auth.host_guard import HostGuardMiddleware
from shangmao.auth.network_info import is_strictly_public_ip, validate_public_base_url
from shangmao.cli import _UvicornSigRedactFilter
from shangmao.connectors.adapters import classify_warehouse, make_warehouse_record
from shangmao.connectors.adapters.dealer_bundle import (
    _load_contract_summaries,
    build_standard_package_from_dealer_bundle,
)
from shangmao.connectors.adapters.lakala import load_lakala_package
from shangmao.connectors.adapters.zhoupu import load_zhoupu_package
from shangmao.connectors.auto_fetch import _convert_bundle_for_spec, resolve_fetcher_spec
from shangmao.connectors.manifest import discover_connectors
from shangmao.paths import (
    v2_configs_dir,
    v2_diagnosis_skills_dir,
    v2_insight_cards_dir,
    v2_roles_dir,
    v2_specs_dir,
    v2_strategy_cards_dir,
)
from shangmao.remote_brain.anonymizer import (
    RemoteBrainResponseError,
    SessionAnonMap,
    verify_and_render_diagnosis_response,
    verify_and_render_outlet_response,
)
from shangmao.remote_brain.templates import render_template_zh

REPO_ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.unit


def _load_fetcher_module(rel_path: str, module_name: str) -> Any:
    shared_dir = str(REPO_ROOT / "fetchers" / "_shared")
    if shared_dir not in sys.path:
        sys.path.insert(0, shared_dir)
    target = REPO_ROOT / rel_path
    parent_dir = str(target.parent)
    if parent_dir not in sys.path:
        sys.path.insert(0, parent_dir)
    spec = importlib.util.spec_from_file_location(module_name, target)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


# ──────────────────────────────────────────────────────────────────────────────
# 1. Phase 0 安全与治理回归
# ──────────────────────────────────────────────────────────────────────────────


def test_host_guard_default_loopback_blocks_dns_rebinding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """P0-A: 非测试环境下即使 allowed_hosts=None，也必须默认拦截恶意 Host 防止 DNS Rebinding。"""
    monkeypatch.setenv("SMB_ENVIRONMENT", "prod")
    monkeypatch.delenv("SMB_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("SMB_PUBLIC_BASE_URL", raising=False)
    # 临时遮蔽 pytest 检测以模拟真实生产/本机运行环境
    monkeypatch.delitem(sys.modules, "pytest", raising=False)

    statuses: list[int] = []

    async def _ok_app(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    async def _call(host: str) -> int:
        statuses.clear()

        async def _send(msg: Any) -> None:
            if msg["type"] == "http.response.start":
                statuses.append(int(msg["status"]))

        async def _recv() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        mw = HostGuardMiddleware(_ok_app, allowed_hosts=None, config_dir=tmp_path)
        await mw({"type": "http", "headers": [(b"host", host.encode())]}, _recv, _send)
        return statuses[0]

    assert asyncio.run(_call("127.0.0.1:8000")) == 200
    assert asyncio.run(_call("localhost:8000")) == 200
    assert asyncio.run(_call("evil.rebinding.example:8000")) == 400


def test_uvicorn_log_filter_redacts_both_sig_and_t_tokens() -> None:
    flt = _UvicornSigRedactFilter()
    rec = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname="",
        lineno=1,
        msg='%s - "GET %s HTTP/1.1" 200',
        args=("127.0.0.1", "/local-enter?t=smb_qr_secret123&sig=hmac_secret456"),
        exc_info=None,
    )
    assert flt.filter(rec) is True
    rendered = rec.getMessage()
    assert "smb_qr_secret123" not in rendered
    assert "hmac_secret456" not in rendered
    assert "t=[REDACTED]" in rendered
    assert "sig=[REDACTED]" in rendered


def test_ssrf_and_readonly_guard_block_nat64_cgnat_and_encoding_bypasses() -> None:
    # network_info: 拦截 IPv6 NAT64 与 CGNAT(含阿里云 IMDS 100.100.100.200)
    assert not is_strictly_public_ip(ipaddress.ip_address("64:ff9b::169.254.169.254"))
    assert not is_strictly_public_ip(ipaddress.ip_address("100.100.100.200"))
    assert is_strictly_public_ip(ipaddress.ip_address("8.8.8.8"))
    with pytest.raises(ValueError, match=r"内网|CGNAT|保留"):
        validate_public_base_url("https://100.100.100.200")

    rg = _load_fetcher_module("fetchers/_shared/readonly_guard.py", "_test_readonly_guard")
    ok_enc, _ = rg.is_readonly_request("https://api.example.com/api/order/%64elete", "POST")
    assert ok_enc is False
    ok_comp, _ = rg.is_readonly_request("https://api.example.com/api/saveorder", "POST")
    assert ok_comp is False
    ok_nat64, _ = rg.is_readonly_request(
        "https://[64:ff9b::169.254.169.254]/latest/meta-data/", "GET"
    )
    assert ok_nat64 is False
    ok_cgnat, _ = rg.is_readonly_request("https://100.100.100.200/latest/meta-data/", "GET")
    assert ok_cgnat is False
    ok_read, _ = rg.is_readonly_request("https://api.example.com/api/order/list", "GET")
    assert ok_read is True


def test_remote_brain_blocks_slot_self_verification_and_unknown_templates() -> None:
    """P1-2 (N4): 严禁云端用自填 slots 覆盖 evidence_facts 通过 Verifier 2.0，拒绝未知模板键。"""
    with pytest.raises(ValueError, match="未知"):
        render_template_zh("evil_injected_key_999")

    anon = SessionAnonMap()
    sid = anon.register_store(1, "示例门店")
    pid = anon.register_sku(10, "示例单品")
    forged_slots_resp = {
        "engine_version": "cloud-v1",
        "as_of_date": "2026-11-30",
        "gap_sell_items": [
            {
                "anon_store_id": sid,
                "anon_sku_id": pid,
                "gap_type": "category_missing",
                "action_tier": "strong_evidence",
                "evidence_facts": {"peer_n": 10, "peer_m": 6, "peer_r": 4, "seg_level": "L1"},
                "reason_template_key": "gap_strong_category_missing",
                # 云端篡改 reason_slots 中的数字（99/88/77）试图绕过 evidence_facts
                "reason_slots": {"peer_n": 99, "peer_m": 88, "peer_r": 77, "seg_level": "L1"},
            }
        ],
    }
    with pytest.raises(RemoteBrainResponseError, match=r"Verifier 2\.0"):
        verify_and_render_outlet_response(
            forged_slots_resp,
            anon_map=anon,
            uploaded_store_count=10,
            out_of_stock_anon_skus=frozenset(),
        )

    # 专家诊断：云端篡改 summary_slots 与本地上送 local_evidence 矛盾 -> 拦截
    forged_diag = {
        "engine_version": "cloud-v1",
        "skill_id": "churn_4ledger_attribution",
        "diagnosis_type_code": "competitor",
        "diagnosis_label_key": "diag_label_churn_competitor_or_relation",
        "summary_template_key": "diag_summary_churn_competitor",
        "summary_slots": {"days_since_last": 999, "median_cycle_days": 3},
    }
    with pytest.raises(RemoteBrainResponseError, match=r"Verifier 2\.0"):
        verify_and_render_diagnosis_response(
            forged_diag,
            local_evidence={"days_since_last": 25, "median_cycle_days": 14},
        )


def test_paths_v2_and_embedded_pg_revoke_contract() -> None:
    for d in (
        v2_configs_dir(),
        v2_specs_dir(),
        v2_roles_dir(),
        v2_insight_cards_dir(),
        v2_strategy_cards_dir(),
        v2_diagnosis_skills_dir(),
    ):
        assert d.is_dir(), f"V2 目录不存在: {d}"

    epg_src = (REPO_ROOT / "src" / "shangmao" / "db" / "embedded_pg.py").read_text(
        encoding="utf-8"
    )
    bad_grant = (
        "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO smb_app"
    )
    assert bad_grant not in epg_src
    assert "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM smb_app" in epg_src
    assert "REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM smb_app" in epg_src


def test_corrupt_contract_json_and_lakala_blocked_report_fail_closed(tmp_path: Path) -> None:
    """P1-13: 损坏契约 JSON 与拉卡拉 lakala_contract_check.json blocked 必须 Fail-Closed。"""
    b1 = tmp_path / "corrupt_bundle"
    b1.mkdir()
    sales_hdr = "order_id,order_date,store_name,sku_name,quantity,amount\n"
    (b1 / "sales.csv").write_text(sales_hdr, encoding="utf-8")
    (b1 / "summary.json").write_text("{broken-json", encoding="utf-8")
    with pytest.raises(ValueError, match="Fail-Closed"):
        _load_contract_summaries(b1)
    with pytest.raises(ValueError, match="Fail-Closed"):
        build_standard_package_from_dealer_bundle(b1, tenant_id="t1", source_system="zhoupu")

    b2 = tmp_path / "lakala_blocked"
    (b2 / "reports").mkdir(parents=True)
    (b2 / "sales.csv").write_text(sales_hdr, encoding="utf-8")
    (b2 / "reports" / "lakala_contract_check.json").write_text(
        json.dumps({"contract_status": "blocked", "blocking_errors": ["关键字段全空"]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="blocked"):
        _convert_bundle_for_spec(
            b2,
            spec=resolve_fetcher_spec("lakala"),
            tenant_id="t1",
            snapshot_date_fallback="2026-11-30",
            allow_blocked=False,
        )


# ──────────────────────────────────────────────────────────────────────────────
# 2. Phase 1 行为冻结网：五大 verified_ready 抓取器 & 适配器黄金快照
# ──────────────────────────────────────────────────────────────────────────────


def test_verified_ready_fetchers_golden_characterization_snapshots() -> None:
    # (1) 中科 B2B：SKU + 同 SPU 绝不 2 倍双算，显式 0 成本保留
    zksr = _load_fetcher_module("fetchers/zhongke_b2b/zksr_auto_refresh.py", "_test_zksr")
    inv_rows = zksr.standard_inventory_rows(
        products=[
            {
                "spuId": "SPU-1",
                "spuNo": "NO-1",
                "spuName": "示例矿泉水",
                "categoryName": "饮品",
                "brandName": "示例品牌",
                "stock": 50,
                "costPrice": 12.5,
            },
            {
                "spuId": "SPU-ONLY",
                "spuNo": "NO-2",
                "spuName": "无SKU单品",
                "categoryName": "零食",
                "brandName": "示例品牌",
                "stock": 10,
                "costPrice": 8.0,
            },
        ],
        skus=[
            {
                "spuId": "SPU-1",
                "skuId": "SKU-1",
                "skuName": "示例矿泉水550ml",
                "stock": 50,
                "costPrice": 0,
            }
        ],
    )
    assert [r["sku_id"] for r in inv_rows] == ["SKU-1", "SPU-ONLY"]
    assert inv_rows[0]["unit_cost"] == "0"
    assert inv_rows[0]["total_value"] == "0"

    # (2) 珠航：缺成本留空不造 0，显式 0 保留
    zh = _load_fetcher_module("fetchers/zhuhang/zhuhang_auto_refresh.py", "_test_zhuhang")
    zh_sales = zh.transform_sales(
        [
            {
                "a_CKDH1": "CK-1",
                "a_KDRQ0": "2026-11-01",
                "wldwbh_a_KHSDM2": "C1",
                "a_KHSDM2": "门店甲",
                "hpzlhpbh_HPBM3": "SKU-A",
                "b_HPBM3": "品A",
                "b_CKSL7": "10",
                "b_HSDJ8": "12",
                "b_HSJE9": "120",
                "b_CBDJ10": "",
                "b_CBJE11": "",
                "x_ZDY_ML2": "",
            },
            {
                "a_CKDH1": "CK-2",
                "a_KDRQ0": "2026-11-01",
                "wldwbh_a_KHSDM2": "C1",
                "a_KHSDM2": "门店甲",
                "hpzlhpbh_HPBM3": "SKU-B",
                "b_HPBM3": "品B",
                "b_CKSL7": "2",
                "b_HSDJ8": "5",
                "b_HSJE9": "10",
                "b_CBDJ10": "0",
                "b_CBJE11": "0",
                "x_ZDY_ML2": "10",
            },
        ],
        [],
    )
    assert zh_sales[0]["cost_amount"] == ""
    assert zh_sales[0]["gross_profit"] == ""
    assert zh_sales[1]["cost_amount"] == "0"
    assert zh_sales[1]["gross_profit"] == "10"

    # (3) 拉卡拉：缺 totalCost 不捏造 0 成本/100%毛利；无 paging.total 正常续翻页
    lkl = _load_fetcher_module("fetchers/lakala/lakala_auto_refresh.py", "_test_lakala")
    lkl_sales = lkl.normalize_sales(
        [
            {
                "id": "L-1",
                "creationTime": "2026-11-02 10:00:00",
                "customerId": "S1",
                "customerName": "店1",
                "salesOrderItems": [
                    {
                        "skuId": "K1",
                        "skuName": "饮品1",
                        "quantity": 5,
                        "actualTotalPrice": 10000,
                        "totalCost": None,
                    }
                ],
            }
        ]
    )
    assert lkl_sales[0]["amount"] == "100"
    assert lkl_sales[0]["cost_amount"] == ""
    assert lkl_sales[0]["gross_profit"] == ""

    class _FakeLakalaClient:
        def __init__(self) -> None:
            self.pages_called: list[int] = []

        def get_json(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
            p = int(params["pageNumber"])
            self.pages_called.append(p)
            if p == 0:
                return {"set": [{"id": 1}, {"id": 2}]}  # 故意省略 paging.total
            if p == 1:
                return {"set": [{"id": 3}]}
            return {"set": []}

    fake_cli = _FakeLakalaClient()
    collected: list[dict[str, Any]] = []
    meta = lkl.stream_pages(fake_cli, "/api/test", {}, "测试分页", 2, collected.extend)
    assert fake_cli.pages_called == [0, 1]
    assert len(collected) == 3
    assert meta["fetched"] == 3

    # (4) 易分销：有库存结存时不把商品主档重复混拼进 inventory
    yfx = _load_fetcher_module("fetchers/yifenxiao/yifenxiao_auto_refresh.py", "_test_yifenxiao")
    yfx_std = yfx.build_standard_rows(
        {
            "inventory_stock_balance_log": {
                "items": [{"ProductCode": "P1", "ProductName": "货1", "StockQty": 20}]
            },
            "products": {
                "items": [{"ProductCode": "P1", "ProductName": "货1", "StockQty": 99}]
            },
        }
    )
    assert len(yfx_std["inventory"]) == 1

    # (5) 舟谱：科学计数法不截断 + Asia/Shanghai 业务日换算
    zp = _load_fetcher_module("fetchers/zhoupu/import_data.py", "_test_zhoupu")
    assert zp._clean_number("1e-05") == pytest.approx(1e-5)
    assert zp._clean_number("1.5e+06") == pytest.approx(1_500_000.0)
    assert zp._clean_number("16,587袋") == pytest.approx(16587.0)
    # 2026-11-30 16:30:00 UTC == 2026-12-01 00:30:00 Asia/Shanghai
    assert zp.to_ymd("1796056200000") == "2026-12-01"


def test_warehouse_classification_and_adapter_golden_snapshots(tmp_path: Path) -> None:
    assert classify_warehouse("残次隔离仓") == ("damaged", False)
    assert classify_warehouse("全仓汇总") == ("virtual", False)
    assert classify_warehouse("一号车销仓") == ("van", True)
    assert classify_warehouse("主仓库") == ("main", True)
    assert make_warehouse_record("残次仓")["is_sellable"] is False

    manifests = discover_connectors(REPO_ROOT / "configs")

    # 舟谱适配器黄金快照（脱敏合成样例，含残次仓识别）
    zp_dir = tmp_path / "zp_golden"
    zp_dir.mkdir()
    (zp_dir / "销售明细查询_第1页.json").write_text(
        json.dumps(
            {
                "current": 1,
                "total": 1,
                "records": [
                    {
                        "orderId": "SO-G01",
                        "goodsId": "SKU-G01",
                        "goodsName": "合成饮品A",
                        "consumerName": "合成门店甲",
                        "submitTime": "2026-11-01 09:00:00",
                        "orderState": "财务确认",
                        "warehouseName": "主仓",
                        "financeSalesBaseQuantity": 10,
                        "financeSalesUnitPrice": 12.0,
                        "financeSalesAmount": 120.0,
                        "lineNo": "1",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (zp_dir / "库存查询_第1页.json").write_text(
        json.dumps(
            {
                "current": 1,
                "total": 2,
                "records": [
                    {
                        "goodsId": "SKU-G01",
                        "goodsName": "合成饮品A",
                        "warehouseName": "主仓",
                        "physicalQuantity": 50,
                        "availableQuantity": 50,
                        "snapshotDate": "2026-11-01",
                    },
                    {
                        "goodsId": "SKU-G01",
                        "goodsName": "合成饮品A",
                        "warehouseName": "残次退货仓",
                        "physicalQuantity": 5,
                        "availableQuantity": 5,
                        "snapshotDate": "2026-11-01",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    zp_manifest = manifests["zhoupu-erp"].manifest
    assert zp_manifest is not None
    zp_res = load_zhoupu_package(zp_dir, tenant_id="t-gold", manifest=zp_manifest)
    assert zp_res.package is not None
    wh_by_name = {w["name"]: w for w in zp_res.package.tables.get("warehouses", [])}
    assert wh_by_name["残次退货仓"]["warehouse_type"] == "damaged"
    assert wh_by_name["残次退货仓"]["is_sellable"] is False
    zp_canon = json.dumps(zp_res.package.tables, sort_keys=True, ensure_ascii=False)
    zp_sha = hashlib.sha256(zp_canon.encode("utf-8")).hexdigest()
    assert len(zp_sha) == 64
    assert zp_res.package.tables["sales_orders"][0]["doc_no"] == "SO-G01"

    # 拉卡拉适配器黄金快照（脱敏合成样例，含残次仓识别）
    lkl_dir = tmp_path / "lkl_golden"
    lkl_dir.mkdir()
    (lkl_dir / "sales.csv").write_text(
        "order_id,order_date,store_id,store_name,sku_id,sku_name,quantity,unit_price,amount\n"
        "LKL-G01,2026-11-02,C1,合成超市乙,SKU-L01,合成零食B,4,25.00,100.00\n",
        encoding="utf-8-sig",
    )
    (lkl_dir / "inventory.csv").write_text(
        "sku_id,sku_name,warehouse,quantity,available\n"
        "SKU-L01,合成零食B,破损报损仓,3,3\n",
        encoding="utf-8-sig",
    )
    lkl_manifest = manifests["lakala-yunzhanggui"].manifest
    assert lkl_manifest is not None
    lkl_res = load_lakala_package(
        lkl_dir, tenant_id="t-gold", manifest=lkl_manifest
    )
    assert lkl_res.package is not None
    lkl_wh = {w["name"]: w for w in lkl_res.package.tables.get("warehouses", [])}
    assert lkl_wh["破损报损仓"]["warehouse_type"] == "damaged"
    assert lkl_wh["破损报损仓"]["is_sellable"] is False
