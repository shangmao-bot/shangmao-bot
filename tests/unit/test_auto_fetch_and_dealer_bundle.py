"""内置 11 大 ERP 自动抓取器套件与标准三表转译器单元测试（含 v1.3.1 红队回归门禁）。"""

from __future__ import annotations

import base64
import csv
import importlib.util
import json
import os
import stat
import subprocess
import sys
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from shangmao.connectors.adapters.dealer_bundle import (
    build_standard_package_from_dealer_bundle,
)
from shangmao.connectors.auto_fetch import (
    FETCHER_SPECS,
    AutoFetchCredentials,
    _build_ephemeral_config,
    find_repo_fetchers_root,
    list_fetchers_status,
    login_fetcher,
    resolve_fetcher_spec,
    token_config_path,
    validate_erp_host,
    validate_tenant_id,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.unit


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(headers)
        writer.writerows(rows)


def _make_fake_jwt(exp_ts: int, cid: str = "90001") -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
    body = (
        base64.urlsafe_b64encode(json.dumps({"cid": cid, "exp": exp_ts}).encode())
        .decode()
        .rstrip("=")
    )
    return f"{hdr}.{body}.sig"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_all_ten_fetchers_registered_with_honest_maturity_and_scripts(tmp_path: Path) -> None:
    assert len(FETCHER_SPECS) == 11
    root = find_repo_fetchers_root(REPO_ROOT)
    assert (root / "_shared" / "readonly_guard.py").is_file()

    alias_checks = {
        "舟谱": "zhoupu",
        "zhoupu-erp": "zhoupu",
        "拉卡拉": "lakala",
        "龙虾": "zhongke-b2b",
        "zksr": "zhongke-b2b",
        "助航": "zhuhang",
        "好帮你": "haobangni",
        "好帮你D系列": "haobangni",
        "奋德": "haobangni",
        "勤策": "qince",
        "用友T+": "yonyou-tplus",
        "好业财": "yongyou-haoyecai",
        "益分销": "yifenxiao",
        "蜂翅": "laiken-fengchi",
        "管家婆A8": "guanjiapo-a8",
    }
    for alias, expected in alias_checks.items():
        assert resolve_fetcher_spec(alias).system_id == expected

    items = list_fetchers_status(tmp_path, repo_root=REPO_ROOT)
    assert len(items) == 11
    assert all(item["script_ready"] is True for item in items), items
    maturity_by_id = {item["system_id"]: item["maturity"] for item in items}
    assert maturity_by_id["zhoupu"] == "verified_ready"
    assert maturity_by_id["lakala"] == "verified_ready"
    assert maturity_by_id["zhongke-b2b"] == "verified_ready"
    assert maturity_by_id["zhuhang"] == "verified_ready"
    assert maturity_by_id["haobangni"] == "verified_ready"
    assert maturity_by_id["guanjiapo-a8"] == "verified_ready"
    assert maturity_by_id["yifenxiao"] == "session_capture"
    assert maturity_by_id["yonyou-tplus"] == "session_capture"
    assert maturity_by_id["yongyou-haoyecai"] == "session_capture"
    assert maturity_by_id["qince"] == "experimental"
    assert maturity_by_id["laiken-fengchi"] == "experimental"


def test_all_fetcher_entrypoints_help_smoke() -> None:
    entrypoints = [
        "fetchers/zhoupu/login_grab_jwt.py",
        "fetchers/zhoupu/plugin_entry.py",
        "fetchers/zhoupu/import_data.py",
        "fetchers/lakala/lakala_auto_refresh.py",
        "fetchers/zhongke_b2b/zksr_auto_refresh.py",
        "fetchers/qince/qince_refresh.py",
        "fetchers/yonyou_tplus/chanjet_tplus_auto_refresh.py",
        "fetchers/yonyou_tplus/capture_session.py",
        "fetchers/yongyou_haoyecai/chanjet_hyc_auto_refresh.py",
        "fetchers/yongyou_haoyecai/capture_session.py",
        "fetchers/zhuhang/zhuhang_auto_refresh.py",
        "fetchers/haobangni/haobangni_auto_refresh.py",
        "fetchers/yifenxiao/yifenxiao_auto_refresh.py",
        "fetchers/yifenxiao/capture_session.py",
        "fetchers/laiken_fengchi/fengchi_auto_refresh.py",
        "fetchers/laiken_fengchi/capture_session.py",
        "fetchers/guanjiapo_a8/import_guanjia_a8_feed.py",
    ]
    for rel in entrypoints:
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / rel), "--help"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 0, f"{rel} --help 失败: {proc.stderr}"


def test_zhoupu_token_cache_0600_jwt_exp_decode_and_fail_closed(tmp_path: Path) -> None:
    future_ts = int((datetime.now(UTC) + timedelta(days=10)).timestamp())
    jwt_valid = _make_fake_jwt(future_ts)

    res = login_fetcher(
        "舟谱",
        home_dir=tmp_path,
        creds=AutoFetchCredentials(
            token=f"Bearer {jwt_valid}",
            cid="90001",
            uid="7",
            password="should-never-be-persisted",
        ),
        repo_root=REPO_ROOT,
    )
    assert res["ok"] is True
    assert res["expires_at"]
    cfg_path = token_config_path(tmp_path, "zhoupu")
    assert cfg_path.is_file()
    raw_txt = cfg_path.read_text(encoding="utf-8")
    assert "should-never-be-persisted" not in raw_txt
    if os.name != "nt":
        assert (cfg_path.stat().st_mode & 0o777) == 0o600

    statuses = {x["system_id"]: x["session"] for x in list_fetchers_status(tmp_path, REPO_ROOT)}
    assert statuses["zhoupu"]["valid"] is True
    assert statuses["zhoupu"]["remaining_days"] >= 9.0

    # 无可解析过期时间（且非 JWT）时必须 fail-closed（valid=False）
    cfg_obj = json.loads(raw_txt)
    cfg_obj["zhoupu"]["jwt"] = "opaque-non-jwt"
    cfg_obj["zhoupu"]["expires_at"] = ""
    cfg_path.write_text(json.dumps(cfg_obj), encoding="utf-8")
    statuses_no_exp = {
        x["system_id"]: x["session"] for x in list_fetchers_status(tmp_path, REPO_ROOT)
    }
    assert statuses_no_exp["zhoupu"]["valid"] is False


def test_tenant_id_ssrf_and_lakala_config_guards() -> None:
    assert validate_tenant_id("tenant-01") == "tenant-01"
    for bad in ("", "../etc", "a/b", "a\\b", "-leading", "a..b"):
        with pytest.raises(ValueError, match="非法租户代号"):
            validate_tenant_id(bad)

    zp_spec = resolve_fetcher_spec("zhoupu")
    assert validate_erp_host(zp_spec, "https://portal.zhoupudata.com/") == (
        "https://portal.zhoupudata.com"
    )
    for bad_host, pattern in (
        ("file:///etc/passwd", "非法 ERP 地址协议"),
        ("javascript:alert(1)", "非法 ERP 地址协议"),
        ("http://169.254.169.254/latest/meta-data", "仅允许 HTTPS 地址"),
        ("https://evil.example.com", "安全拦截"),
        ("http://portal.zhoupudata.com", "仅允许 HTTPS 地址"),
    ):
        with pytest.raises(ValueError, match=pattern):
            validate_erp_host(zp_spec, bad_host)

    # 拉卡拉 fetch_days 必须同时落到 lakala.fetch_days，避免 --days 90 静默退回 30 天
    lkl_cfg = _build_ephemeral_config(
        resolve_fetcher_spec("lakala"),
        AutoFetchCredentials(account="u", password="p"),
        fetch_days=90,
    )
    assert lkl_cfg["lakala"]["fetch_days"] == 90


def test_readonly_guard_blocks_mutations_and_ssrf() -> None:
    guard = _load_module("readonly_guard", REPO_ROOT / "fetchers" / "_shared" / "readonly_guard.py")
    ok, _ = guard.is_readonly_request(
        "https://portal.zhoupudata.com/toliman/report/sales/detail",
        "POST",
        allowed_hosts=("zhoupudata.com",),
    )
    assert ok is True

    for method, url in (
        ("DELETE", "https://portal.zhoupudata.com/api/order/1"),
        ("PUT", "https://portal.zhoupudata.com/api/order/1"),
        ("PATCH", "https://portal.zhoupudata.com/api/order/1"),
        ("POST", "https://hyc.chanjet.com/gw/api/v1/order/save"),
        ("POST", "https://hyc.chanjet.com/gw/api/v1/bill/delete"),
        ("POST", "https://hyc.chanjet.com/gw/api/v1/order/audit"),
        ("POST", "https://hyc.chanjet.com/gw/api/v1/order/saveAndGet"),
        ("GET", "https://hyc.chanjet.com/gw/api/v1/order?method=query&action=update"),
        ("GET", "file:///etc/passwd"),
        ("GET", "http://169.254.169.254/latest/meta-data"),
    ):
        allowed, _reason = guard.is_readonly_request(url, method)
        assert allowed is False, f"应拦截 {method} {url}"

    # 益分销与勤策 SSRF 防护验证（禁止配置篡改外发令牌至非官方域名或元数据 IP）
    yfx_mod = _load_module(
        "yfx_refresh", REPO_ROOT / "fetchers" / "yifenxiao" / "yifenxiao_auto_refresh.py"
    )
    with pytest.raises(RuntimeError):
        yfx_mod.api_base({"yifenxiao": {"api_base": "http://169.254.169.254/latest"}})
    with pytest.raises(RuntimeError):
        yfx_mod.http_json("GET", "https://evil.example.com/api/list", {})
    assert yfx_mod.api_base({"yifenxiao": {"api_base": "https://kdsa1-api.wilmar.cn/"}}) == (
        "https://kdsa1-api.wilmar.cn"
    )

    qince_mod = _load_module(
        "qince_refresh", REPO_ROOT / "fetchers" / "qince" / "qince_refresh.py"
    )
    with pytest.raises(RuntimeError):
        qince_mod.connector_env({"qince_sfa": {"base_url": "https://evil.example.com/"}})


def test_dealer_bundle_penny_conservation_per_day_coverage_and_returns(tmp_path: Path) -> None:
    _write_csv(
        tmp_path / "stores.csv",
        ["store_id", "store_name", "area", "store_type", "tier", "salesperson", "monthly_target"],
        [
            ["00101", "示例便利店A", "东区一线", "终端门店", "A", "业务员甲", "5000"],
            ["00102", "示例批发部B", "西区二线", "二批商", "B", "业务员乙", "20000"],
        ],
    )
    _write_csv(
        tmp_path / "sales.csv",
        [
            "order_id",
            "origin_order_no",
            "order_date",
            "store_id",
            "store_name",
            "sku_id",
            "sku_name",
            "category",
            "quantity",
            "unit_price",
            "cost_price",
            "amount",
            "return_quantity",
            "return_amount",
            "order_status",
            "unit_basis",
            "line_no", "source_system", "source_table", "data_confidence",
            "source_base_qty", "source_base_unit", "source_cost_price",
        ],
        [
            # Day 1: 半厘精度行 16587×0.8550=14181.89 + 同单同 SKU 双行内嵌退货（含负数退货）
            [
                "10001",
                "XD202611010001",
                "2026-11-01",
                "00101.0",
                "示例便利店A",
                "00881",
                "示例绿茶500ml",
                "饮料",
                "16587",
                "0.8550",
                "0.60",
                "14181.89",
                "2",
                "1.71",
                "confirmed",
                "袋",
                "1", "zhoupu", "toliman_report_sales_detail", "baseCostPrice",
                "16587", "袋", "0.60",
            ],
            [
                "10001",
                "XD202611010001",
                "2026-11-01",
                "00101",
                "示例便利店A",
                "00881",
                "示例绿茶500ml",
                "饮料",
                "10",
                "2.00",
                "1.50",
                "20.00",
                "-1",
                "-2.00",
                "confirmed",
                "袋",
                "2", "zhoupu", "toliman_report_sales_detail", "baseCostPrice", "10", "袋", "1.50",
            ],
            # Day 2: 缺成本 + 缺退货 + 缺单价（绝不判免费赠品）+ 负金额调账 + 作废单 + 待确认单
            [
                "10002",
                "XD202611020001",
                "2026-11-02",
                "00102",
                "示例批发部B",
                "00882",
                "示例矿泉水550ml",
                "饮料",
                "5",
                "",
                "",
                "",
                "",
                "",
                "confirmed",
                "",
            ],
            [
                "10003",
                "XD202611020002",
                "2026-11-02",
                "00102",
                "示例批发部B",
                "00882",
                "示例矿泉水550ml",
                "饮料",
                "5",
                "-2.00",
                "",
                "-10.00",
                "",
                "",
                "confirmed",
                "瓶",
            ],
            [
                "10004",
                "XD202611020003",
                "2026-11-02",
                "00102",
                "示例批发部B",
                "00882",
                "示例矿泉水550ml",
                "饮料",
                "3",
                "10.00",
                "7.00",
                "30.00",
                "0",
                "0",
                "cancelled",
                "瓶",
            ],
            [
                "10005",
                "XD202611020004",
                "2026-11-02",
                "00102",
                "示例批发部B",
                "00882",
                "示例矿泉水550ml",
                "饮料",
                "4",
                "10.00",
                "7.00",
                "40.00",
                "0",
                "0",
                "pending",
                "瓶",
            ],
        ],
    )
    _write_csv(
        tmp_path / "inventory.csv",
        ["sku_id", "sku_name", "category", "quantity", "unit_cost", "expiry_date", "warehouse"],
        [
            ["00881", "示例绿茶500ml", "饮料", "40", "0.60", "2027-02-01", "主仓"],
            ["00881", "示例绿茶500ml", "饮料", "15", "0.60", "2026-12-20", "主仓"],
            ["00882", "示例矿泉水550ml", "饮料", "0", "", "", ""],
            ["00883", "示例残次品", "饮料", "8", "", "", "残次破损仓"],
        ],
    )

    conv = build_standard_package_from_dealer_bundle(
        tmp_path, tenant_id="t-bundle", source_system="zhoupu"
    )
    pkg = conv.package

    # 1) 1 分钱守恒：16587 × 0.8550 = 14181.89 走 trade_qty=1, price=14181.89, base_qty=16587
    line1 = pkg.tables["sales_order_lines"][0]
    assert line1["trade_unit"] == "结算(袋)"
    assert line1["trade_qty"] == "1"
    assert line1["trade_unit_price"] == "14181.89"
    assert line1["base_unit"] == "袋"
    assert line1["base_qty"] == "16587"

    # 2) 同单同 SKU 内嵌退货（含负数退货列）均带精确 order_line_no 且绝对值正确
    ret_by_doc_line = [
        (r["doc_no"], r.get("order_doc_no"), r.get("order_line_no"), r["trade_unit_price"])
        for r in pkg.tables["return_lines"]
    ]
    assert ("RET-XD202611010001", "XD202611010001", "1", "1.71") in ret_by_doc_line
    assert ("RET-XD202611010001", "XD202611010001", "2", "2.0000") in ret_by_doc_line
    # 负金额调账进入退货单（不进销售单负单价）
    assert ("RET-XD202611020002", None, None, "10.00") in ret_by_doc_line

    # 3) 作废单已剔除，待确认单保留 pending_confirmation
    orders_by_doc = {o["doc_no"]: o for o in pkg.tables["sales_orders"]}
    assert "XD202611020003" not in orders_by_doc
    assert orders_by_doc["XD202611020004"]["order_status"] == "pending_confirmation"

    # 4) 缺单价行绝不标赠品
    missing_price_line = next(
        ln for ln in pkg.tables["sales_order_lines"] if ln["doc_no"] == "XD202611020001"
    )
    assert missing_price_line["is_free_gift"] is False
    assert missing_price_line["base_unit"] == "基本单位"

    # 5) 逐营业日覆盖度：Day 1 全覆盖 complete，Day 2 有缺口 missing
    cov = {(c["business_date"], c["domain"]): c["status"] for c in pkg.coverage}
    assert cov[("2026-11-01", "cost")] == "complete"
    assert cov[("2026-11-01", "returns")] == "complete"
    assert cov[("2026-11-02", "cost")] == "missing"
    assert cov[("2026-11-02", "returns")] == "missing"

    # 6) 缺仓库默认「全仓汇总」且显式 0 库存原样保留
    inv_by_key = {(r["warehouse_name"], r["sku"]): r for r in pkg.tables["inventory_snapshots"]}
    assert inv_by_key[("主仓", "00881")]["on_hand"] == "55"
    assert inv_by_key[("全仓汇总", "00882")]["on_hand"] == "0"
    whs = {w["name"]: w for w in pkg.tables["warehouses"]}
    assert whs["残次破损仓"]["is_sellable"] is False


def test_dealer_bundle_blocks_contract_status_blocked_and_surfaces_warnings(tmp_path: Path) -> None:
    _write_csv(
        tmp_path / "sales.csv",
        [
            "order_id", "order_date", "store_id", "store_name",
            "sku_id", "sku_name", "quantity", "amount",
        ],
        [["O1", "2026-11-01", "S1", "店A", "K1", "品A", "2", "20.00"]],
    )
    (tmp_path / "summary.json").write_text(
        json.dumps(
            {
                "contract_status": "blocked",
                "blocking_errors": ["sales.amount 关键字段为空"],
                "warnings": ["inventory_missing: 未抓到库存"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="contract_status=blocked"):
        build_standard_package_from_dealer_bundle(
            tmp_path, tenant_id="t-block", source_system="zhoupu"
        )

    conv = build_standard_package_from_dealer_bundle(
        tmp_path, tenant_id="t-block", source_system="zhoupu", allow_blocked=True
    )
    assert any("inventory_missing" in w for w in conv.warnings)

    # 根 summary.json 无 contract_status 时，不得遮蔽 reports/*_contract_check.json 的 blocked 结论
    (tmp_path / "summary.json").write_text(json.dumps({"note": "ok"}), encoding="utf-8")
    (tmp_path / "reports").mkdir(exist_ok=True)
    (tmp_path / "reports" / "erp_contract_check.json").write_text(
        json.dumps({"contract_status": "blocked", "blocking_errors": ["关键字段缺失"]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="contract_status=blocked"):
        build_standard_package_from_dealer_bundle(
            tmp_path, tenant_id="t-block", source_system="zhoupu"
        )


def test_zhoupu_normalizers_preserve_zero_stock_and_avoid_pkg_cost_mixing() -> None:
    zp_mod = _load_module("zp_import_data", REPO_ROOT / "fetchers" / "zhoupu" / "import_data.py")
    by_id, by_name = zp_mod.build_goods_index(
        [
            {
                "goodsId": "101",
                "goodsName": "某饮料",
                "pkgPurchase": 48.0,  # 整箱价，绝不能被误当作基本单位成本！
                "baseUnitName": "瓶",
            }
        ]
    )
    assert by_id["101"]["cost_price"] is None

    sales_rows = zp_mod.normalize_sales_rows(
        [
            {
                "orderId": "O1",
                "submitTime": "2026-11-01 10:00:00",
                "goodsId": "101",
                "goodsName": "某饮料",
                "financeSalesBaseQuantity": 10,
                "financeSalesAmount": 30.0,
                "orderStateName": "已完成",
            },
            {
                "orderId": "O2",
                "submitTime": "2026-11-01 11:00:00",
                "goodsId": "101",
                "goodsName": "某饮料",
                "salesPlanBaseQuantity": 5,
                "salesPlanAmount": 15.0,
                "orderStateName": "待财务确认",
            },
            {
                "orderId": "O3",
                "submitTime": "2026-11-01 12:00:00",
                "goodsId": "101",
                "goodsName": "某饮料",
                "financeSalesBaseQuantity": 2,
                "financeSalesAmount": 6.0,
                "orderStateName": "已作废",
            },
        ],
        by_id,
        by_name,
        default_date="",
    )
    assert sales_rows[0]["cost_price"] == ""
    assert sales_rows[0]["gross_profit"] == ""  # 缺成本绝不假造 100% 毛利
    assert sales_rows[0]["order_status"] == "confirmed"
    assert sales_rows[0]["unit_basis"] == "瓶"
    assert sales_rows[1]["order_status"] == "pending"
    assert sales_rows[2]["order_status"] == "cancelled"

    inv_rows = zp_mod.normalize_inventory_rows(
        [
            {"goodsId": "101", "goodsName": "某饮料", "physicalQuantity": 0, "pkgCostPrice": 48.0},
            {"goodsId": "102", "goodsName": "无数量品"},
        ],
        by_id,
        by_name,
    )
    assert inv_rows[0]["quantity"] == "0.0"
    assert inv_rows[0]["unit_cost"] == ""
    assert inv_rows[1]["quantity"] == ""


def test_guanjiapo_a8_zip_symlink_blocked_and_dry_run_safe(tmp_path: Path) -> None:
    script = REPO_ROOT / "fetchers" / "guanjiapo_a8" / "import_guanjia_a8_feed.py"
    bad_zip = tmp_path / "symlink.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zi = zipfile.ZipInfo("sales.csv")
        zi.create_system = 3
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "/etc/passwd")
    proc_bad = subprocess.run(
        [sys.executable, str(script), "--file", str(bad_zip), "--out-dir", str(tmp_path / "out")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bad.returncode != 0
    assert "符号链接" in (proc_bad.stderr + proc_bad.stdout)

    good_dir = tmp_path / "feed"
    good_dir.mkdir()
    _write_csv(good_dir / "sales.csv", ["order_id", "amount"], [["1", "10"]])
    _write_csv(good_dir / "inventory.csv", ["sku_id", "quantity"], [["K1", "5"]])
    _write_csv(good_dir / "stores.csv", ["store_id", "store_name"], [["S1", "店1"]])
    out_dry = tmp_path / "out_dry"
    proc_dry = subprocess.run(
        [
            sys.executable,
            str(script),
            "--file",
            str(good_dir),
            "--out-dir",
            str(out_dry),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_dry.returncode == 0
    assert not (out_dry / "sales.csv").exists()


def test_check_public_surface_catches_new_leaks_and_secrets(tmp_path: Path) -> None:
    checker = _load_module(
        "check_public_surface", REPO_ROOT / "scripts" / "check_public_surface.py"
    )
    (tmp_path / "leak.txt").write_text(
        "\u7cae\u4e30\n"
        + "\x39\x38\x38\x33\x38\x30\x30\x31\n"
        + "\x2froot\x2f.dealer-data\n"
        + "-----BEGIN RSA PRI"
        + "VATE KEY-----\n"
        + "gh"
        + "p_1234567890abcdefghij123456\n",
        encoding="utf-8",
    )
    problems = checker.check(tmp_path, [], strict_clean=True)
    assert len(problems) == 1
    assert "1,2,3,4,5" in problems[0]


def _make_test_jwt(payload: dict[str, object]) -> str:
    import base64

    hdr = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
    body = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode().rstrip("=")
    return f"{hdr}.{body}.sig_test_placeholder"


def test_zhoupu_token_stdin_parse_fail_closed_and_secure_write(tmp_path: Path) -> None:
    from shangmao.connectors.auto_fetch import (
        AutoFetchCredentials,
        login_fetcher,
        parse_token_stdin_payload,
        token_config_path,
    )

    future_exp = 2_000_000_000
    valid_jwt = _make_test_jwt({"cid": "778899", "uid": "42", "exp": future_exp})

    # 1. 支持 JSON / Cookie 串 / URL 编码 Bearer / 原始 JWT 四种格式
    assert parse_token_stdin_payload(f"Bearer {valid_jwt}")["token"] == valid_jwt
    ck = parse_token_stdin_payload(f"foo=bar; authorization=Bearer%20{valid_jwt}; cid=112233")
    assert ck["token"] == valid_jwt
    assert ck["cid"] == "112233"
    js = parse_token_stdin_payload(json.dumps({"jwt": valid_jwt, "cid": "998877"}))
    assert js["token"] == valid_jwt
    assert js["cid"] == "998877"

    # 2. secret_values 同时覆盖原始 token 与去除 Bearer 后的 JWT
    creds_bearer = AutoFetchCredentials(token=f"Bearer {valid_jwt}")
    assert valid_jwt in creds_bearer.secret_values()
    assert f"Bearer {valid_jwt}" in creds_bearer.secret_values()

    # 3. 缺 exp 或已过期 -> 严格 Fail-Closed 拒绝落盘
    no_exp_jwt = _make_test_jwt({"cid": "778899"})
    bad1 = login_fetcher("zhoupu", home_dir=tmp_path, creds=AutoFetchCredentials(token=no_exp_jwt))
    assert bad1["ok"] is False
    assert not token_config_path(tmp_path, "zhoupu").exists()

    expired_jwt = _make_test_jwt({"cid": "778899", "exp": 1_000_000_000})
    bad2 = login_fetcher("zhoupu", home_dir=tmp_path, creds=AutoFetchCredentials(token=expired_jwt))
    assert bad2["ok"] is False
    assert not token_config_path(tmp_path, "zhoupu").exists()

    # 4. 合法 JWT 自动解出 cid/uid，原子写入 0600，返回体零明文令牌泄露
    ok_res = login_fetcher("zhoupu", home_dir=tmp_path, creds=creds_bearer)
    assert ok_res["ok"] is True
    assert valid_jwt not in json.dumps(ok_res, ensure_ascii=False)
    assert ok_res["cid_masked"] == "77***99"
    cfg_path = token_config_path(tmp_path, "zhoupu")
    assert cfg_path.is_file()
    if os.name != "nt":
        assert (cfg_path.stat().st_mode & 0o777) == 0o600
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["zhoupu"]["cid"] == "778899"
    assert saved["zhoupu"]["uid"] == "42"
    assert saved["zhoupu"]["jwt"] == valid_jwt


def test_login_grab_jwt_native_helpers_and_token_stdin_cli(tmp_path: Path) -> None:
    from http.cookies import SimpleCookie

    mod = _load_module("login_grab_jwt", REPO_ROOT / "fetchers" / "zhoupu" / "login_grab_jwt.py")
    valid_jwt = _make_test_jwt({"u": {"cid": "665544", "uid": "9", "exp": 2_000_000_000}})

    assert mod._sanitize_url("https://portal.zhoupudata.com/saas/home?ticket=secret#frag") == (
        "https://portal.zhoupudata.com/saas/home"
    )
    assert mod.normalize_jwt(f'"Bearer%20{valid_jwt}"') == valid_jwt

    sc = SimpleCookie()
    sc["authorization"] = f"Bearer {valid_jwt}"
    sc["cid"] = "665544"
    # 同时验证单个 SimpleCookie（非列表）与 list[SimpleCookie] 两种形态
    auth_single, cid_single = mod._extract_auth_from_cookie_objects(sc)
    assert mod.normalize_jwt(auth_single) == valid_jwt
    assert cid_single == "665544"
    auth, cid = mod._extract_auth_from_cookie_objects([sc])
    assert mod.normalize_jwt(auth) == valid_jwt
    assert cid == "665544"

    # 非法 dict/特殊字符 cid 必须被拒绝
    bad_cid_jwt = _make_test_jwt({"cid": {"evil": 1}, "exp": 2_000_000_000})
    assert mod.infer_ids(bad_cid_jwt)[0] == ""

    # 过期 JWT 在脚本 --token-stdin 路径同样必须 Fail-Closed 拒绝落盘
    expired_jwt = _make_test_jwt({"cid": "665544", "exp": 1_000_000_000})
    out_expired = tmp_path / "zp_expired.json"
    proc_exp = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "fetchers" / "zhoupu" / "login_grab_jwt.py"),
            "--out",
            str(out_expired),
            "--token-stdin",
        ],
        input=expired_jwt,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_exp.returncode != 0
    assert not out_expired.exists()

    # CLI --token-stdin 端到端写入 0600 配置
    out_file = tmp_path / "zp_cfg.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "fetchers" / "zhoupu" / "login_grab_jwt.py"),
            "--out",
            str(out_file),
            "--token-stdin",
        ],
        input=f"authorization=Bearer%20{valid_jwt}; cid=665544",
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert valid_jwt not in proc.stdout
    assert "665544" not in proc.stdout
    assert out_file.is_file()
    saved = json.loads(out_file.read_text(encoding="utf-8"))
    assert saved["zhoupu"]["cid"] == "665544"
    assert saved["zhoupu"]["jwt"] == valid_jwt


def test_login_grab_jwt_non_incognito_default_and_native_browser_discipline() -> None:
    """严禁默认启用无痕浏览导致滑块失败，并校验全部 AI 入口手册写入原生浏览器纪律。"""
    import inspect

    mod = _load_module("login_grab_jwt", REPO_ROOT / "fetchers" / "zhoupu" / "login_grab_jwt.py")
    sig_native = inspect.signature(mod._login_via_native_webview)
    sig_entry = inspect.signature(mod.login_and_grab_jwt)
    assert sig_native.parameters["private_mode"].default is False
    assert sig_entry.parameters["private_mode"].default is False

    help_proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "fetchers" / "zhoupu" / "login_grab_jwt.py"),
            "--help",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_proc.returncode == 0
    assert "--open-system-browser" in help_proc.stdout

    internal_tree = (REPO_ROOT / "scripts/build_public_tree.py").is_file()
    for rel in (
        "docs/public-agents.md" if internal_tree else "AGENTS.md",
        "docs/public-claude.md" if internal_tree else "CLAUDE.md",
        "啄客AI_项目说明与AI自动部署指南.md",
        "START_HERE.md",
        "fetchers/zhoupu/API_SPEC.md",
        "docs/erp-fetch-playbook.md",
    ):
        txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "无痕" in txt, rel
        assert "原生" in txt, rel


def test_token_stdin_multi_format_curl_powershell_fetch_and_fail_closed(tmp_path: Path) -> None:
    """--token-stdin 共享解析器覆盖 cURL/PowerShell/fetch/请求头等 7 种格式且严守 Fail-Closed。"""
    from shangmao.connectors.auto_fetch import (
        AutoFetchCredentials,
        login_fetcher,
        parse_token_stdin_payload,
        token_config_path,
    )

    mod = _load_module("login_grab_jwt", REPO_ROOT / "fetchers" / "zhoupu" / "login_grab_jwt.py")
    valid_jwt = _make_test_jwt({"cid": "778899", "uid": "42", "exp": 2_000_000_000})
    expired_jwt = _make_test_jwt({"cid": "778899", "exp": 1_000_000_000})

    curl_bash = (
        "curl 'https://portal.zhoupudata.com/toliman/report/sales/detail' \\\n"
        "  -H 'accept: application/json' \\\n"
        f"  -H 'authorization: Bearer {valid_jwt}' \\\n"
        f"  -b 'cid=778899; authorization=Bearer%20{valid_jwt}'"
    )
    curl_cmd = (
        'curl ^"https://portal.zhoupudata.com/toliman/report/sales/detail^" ^\n'
        '  -H ^"accept: application/json^" ^\n'
        f'  -H ^"authorization: Bearer {valid_jwt}^" ^\n'
        f'  -H ^"cookie: cid=778899; authorization=Bearer%20{valid_jwt}^"'
    )
    ps_snippet = (
        '$session = New-Object Microsoft.PowerShell.Commands.WebRequestSession\n'
        '$session.Cookies.Add((New-Object System.Net.Cookie("authorization", '
        f'"Bearer%20{valid_jwt}", "/", "portal.zhoupudata.com")))\n'
        'Invoke-WebRequest -UseBasicParsing -Uri "https://portal.zhoupudata.com/api/x" '
        f'-Headers @{{"authorization"="Bearer {valid_jwt}"}}'
    )
    fetch_snippet = (
        'fetch("https://portal.zhoupudata.com/toliman/report/sales/detail", {\n'
        '  "headers": {\n'
        f'    "authorization": "Bearer {valid_jwt}",\n'
        '    "content-type": "application/json"\n'
        "  }\n"
        "});"
    )
    raw_headers = (
        "Host: portal.zhoupudata.com\n"
        f"Authorization: Bearer {valid_jwt}\n"
        "Cookie: cid=778899; uid=42"
    )
    doc_cookie = f"foo=bar; cid=778899; authorization=Bearer%20{valid_jwt}"

    for sample in (curl_bash, curl_cmd, ps_snippet, fetch_snippet, raw_headers, doc_cookie):
        p1 = parse_token_stdin_payload(sample)
        p2 = mod.parse_token_input(sample)
        assert p1["token"] == valid_jwt
        assert p2["jwt"] == valid_jwt
        assert p1["host"] in ("", "https://portal.zhoupudata.com")

    # cURL 中若不含 authorization，必须返回空 token 而不误吞整段命令
    no_auth_curl = "curl 'https://portal.zhoupudata.com/saas/tologin' -H 'accept: text/html'"
    assert parse_token_stdin_payload(no_auth_curl)["token"] == ""
    assert mod.parse_token_input(no_auth_curl)["jwt"] == ""

    # Copy as cURL (cmd) 传入已过期 JWT 时仍严格 Fail-Closed 拒绝落盘
    expired_curl_cmd = (
        'curl ^"https://portal.zhoupudata.com/toliman/x^" ^\n'
        f'  -H ^"authorization: Bearer {expired_jwt}^"'
    )
    parsed_exp = parse_token_stdin_payload(expired_curl_cmd)
    assert parsed_exp["token"] == expired_jwt
    res_exp = login_fetcher(
        "zhoupu",
        home_dir=tmp_path,
        creds=AutoFetchCredentials(token=parsed_exp["token"], host=parsed_exp["host"]),
    )
    assert res_exp["ok"] is False
    assert "过期" in res_exp["message"]
    assert not token_config_path(tmp_path, "zhoupu").exists()


def test_login_grab_jwt_webview_mshtml_and_blank_screen_fail_fast(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """pywebview 退化 mshtml 或白屏超阈值时自动销毁窗口并立刻返回 error_code/fallback_hint。"""
    import types

    mod = _load_module("login_grab_jwt", REPO_ROOT / "fetchers" / "zhoupu" / "login_grab_jwt.py")

    def _run_fake_webview(
        *, renderer: str, loaded: bool, body_len: int, nodes: int
    ) -> dict[str, Any]:
        destroyed = {"count": 0}
        start_calls: list[dict[str, Any]] = []

        class _Event:
            def __init__(self) -> None:
                self.cbs: list[Any] = []

            def __iadd__(self, cb: Any) -> _Event:
                self.cbs.append(cb)
                return self

            def fire(self) -> None:
                for cb in self.cbs:
                    cb()

        class _FakeWin:
            def __init__(self) -> None:
                self.events = types.SimpleNamespace(loaded=_Event(), closed=_Event())

            def get_cookies(self) -> list[Any]:
                return []

            def evaluate_js(self, script: str) -> Any:
                if "readyState" in script:
                    return json.dumps({"rs": "complete", "len": body_len, "nodes": nodes})
                return ""

            def load_url(self, _url: str) -> None:
                pass

            def clear_cookies(self) -> None:
                pass

            def destroy(self) -> None:
                destroyed["count"] += 1

        fake_win = _FakeWin()
        fake_webview: Any = types.ModuleType("webview")
        fake_webview.renderer = renderer

        def _create_window(*_args: Any, **_kwargs: Any) -> _FakeWin:
            return fake_win

        def _start(
            func: Any,
            args: tuple[Any, ...] = (),
            *,
            gui: str = "",
            private_mode: bool = False,
            storage_path: str = "",
        ) -> None:
            start_calls.append(
                {
                    "gui": gui,
                    "private_mode": private_mode,
                    "storage_path": storage_path,
                }
            )
            if loaded:
                fake_win.events.loaded.fire()
            func(*args)

        fake_webview.create_window = _create_window
        fake_webview.start = _start
        monkeypatch.setitem(sys.modules, "webview", fake_webview)
        monkeypatch.setattr(mod.sys, "platform", "win32")

        res = mod._login_via_native_webview(
            "",
            "",
            "https://portal.zhoupudata.com",
            timeout_sec=30,
            manual=True,
            private_mode=False,
            storage_dir=tmp_path / f"prof_{renderer}",
            blank_check_sec=0.25,
        )
        assert destroyed["count"] >= 1
        assert start_calls
        assert start_calls[0]["gui"] == "edgechromium"
        assert start_calls[0]["private_mode"] is False
        return res

    res_mshtml = _run_fake_webview(renderer="mshtml", loaded=False, body_len=0, nodes=0)
    assert res_mshtml["ok"] is False
    assert res_mshtml["error_code"] == "WEBVIEW_MSHTML_FALLBACK"
    assert res_mshtml["fallback_hint"] == "open_system_browser_or_token_stdin"

    res_blank = _run_fake_webview(renderer="edgechromium", loaded=True, body_len=0, nodes=0)
    assert res_blank["ok"] is False
    assert res_blank["error_code"] == "WEBVIEW_BLANK_SCREEN"
    assert res_blank["fallback_hint"] == "open_system_browser_or_token_stdin"


def test_zhoupu_client_retries_transient_503_non_json_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    from urllib import error as url_error

    mod = _load_module("zhoupu_import_retry", REPO_ROOT / "fetchers" / "zhoupu" / "import_data.py")
    valid_jwt = _make_test_jwt({"cid": "665544", "uid": "1", "exp": 2_000_000_000})
    client = mod.ZhoupuClient(valid_jwt, cid="665544", uid="1")

    calls = {"n": 0}
    slept: list[float] = []

    class _FakeResp:
        def __init__(self, body: bytes, code: int = 200) -> None:
            self._body = body
            self._code = code

        def getcode(self) -> int:
            return self._code

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    def _fake_urlopen(req: object, timeout: int = 35, context: object = None) -> _FakeResp:
        calls["n"] += 1
        if calls["n"] <= 2:
            raise url_error.HTTPError(
                "https://portal.zhoupudata.com/toliman/report/sales/detail",
                503,
                "Service Unavailable",
                hdrs=None,  # type: ignore[arg-type]
                fp=io.BytesIO(b"<html>503 Service Temporarily Unavailable</html>"),
            )
        return _FakeResp(b'{"code":0,"data":{"records":[{"id":1}],"total":1}}', 200)

    monkeypatch.setattr(mod.request, "urlopen", _fake_urlopen)
    data, status = client.request_json(
        "POST",
        "/toliman/report/sales/detail",
        data={"pageNum": 13},
        max_retries=4,
        base_backoff=1.0,
        sleep_fn=slept.append,
    )
    assert status == 200
    assert data["code"] == 0
    assert calls["n"] == 3
    assert slept == [1.0, 2.0]

    # 默认 7 天切段（避免舟谱大单量深分页触发后端异常）与显式 15 天切段均应连续无重叠且不漏首尾日
    chunks_7 = mod._iter_date_chunks("2026-01-01", "2026-01-21")
    assert chunks_7 == [
        ("2026-01-01", "2026-01-07"),
        ("2026-01-08", "2026-01-14"),
        ("2026-01-15", "2026-01-21"),
    ]
    chunks = mod._iter_date_chunks("2026-01-01", "2026-03-31", chunk_days=15)
    assert chunks[0][0] == "2026-01-01"
    assert chunks[-1][1] == "2026-03-31"
    assert len(chunks) == 6
    assert chunks[0] == ("2026-01-01", "2026-01-15")
    assert chunks[1] == ("2026-01-16", "2026-01-30")

    # 回归测试：
    # 1) 接口只返回 size=100 而缺少 total 时，绝不可在第 1 页 100 条处静默截断；
    # 2) 每页首行按 key 排序后前 >350 字符完全一致（复现舟谱实时库存接口真实结构）时，
    #    整页 SHA-256 指纹绝不可误判第 2 页重复而丢弃后续全部库存。
    shared_prefix_fields = {
        f"a_{idx:02d}_common_nullable_field": None for idx in range(15)
    }
    assert len(json.dumps(shared_prefix_fields, sort_keys=True)) > 350
    recs_p1 = [{**shared_prefix_fields, "z_skuId": f"SKU{i}"} for i in range(100)]
    recs_p2 = [{**shared_prefix_fields, "z_skuId": f"SKU{i}"} for i in range(100, 200)]
    recs_p3 = [{**shared_prefix_fields, "z_skuId": f"SKU{i}"} for i in range(200, 250)]
    r_ext, t_ext = mod.ZhoupuClient.extract_records(
        {"code": 0, "data": {"records": recs_p1, "size": 100, "current": 1}}
    )
    assert len(r_ext) == 100
    assert t_ext == 0

    page_responses = [
        ({"code": 0, "data": {"records": recs_p1, "size": 100, "current": 1}}, 200),
        ({"code": 0, "data": {"records": recs_p2, "size": 100, "current": 2}}, 200),
        ({"code": 0, "data": {"records": recs_p3, "size": 100, "current": 3}}, 200),
    ]
    call_idx = {"i": 0}

    def _fake_req(
        self_client: object,
        method: str,
        path: str,
        data: object = None,
        params: object = None,
        **kw: object,
    ) -> tuple[dict[str, object], int]:
        out = page_responses[call_idx["i"]]
        call_idx["i"] += 1
        return out

    with monkeypatch.context() as mp:
        mp.setattr(mod.ZhoupuClient, "request_json", _fake_req)
        mp.setattr(mod.time, "sleep", lambda _s: None)
        all_inv = client.fetch_paged(
            "/toliman/stock/report/query-realtime-stock-search",
            base_payload={},
            page_size=100,
            name="库存明细",
        )
    assert len(all_inv) == 250
    assert call_idx["i"] == 3

    # 回归测试 3：若服务端忽略分页参数反复吐同一页数据，整页指纹仍须在第 2 页及时熔断止步
    dup_calls = {"i": 0}

    def _fake_dup_req(
        self_client: object,
        method: str,
        path: str,
        data: object = None,
        params: object = None,
        **kw: object,
    ) -> tuple[dict[str, object], int]:
        dup_calls["i"] += 1
        return ({"code": 0, "data": {"records": recs_p1, "total": 9999}}, 200)

    with monkeypatch.context() as mp:
        mp.setattr(mod.ZhoupuClient, "request_json", _fake_dup_req)
        mp.setattr(mod.time, "sleep", lambda _s: None)
        dup_out = client.fetch_paged(
            "/toliman/stock/report/query-realtime-stock-search",
            base_payload={},
            page_size=100,
            name="重复页熔断测试",
        )
    assert len(dup_out) == 100
    assert dup_calls["i"] == 2

    # 连续 503 用尽所有重试次数后，哪怕返回空响应体也必须抛错（绝不静默返回空页）
    def _always_503(req: object, timeout: int = 35, context: object = None) -> _FakeResp:
        raise url_error.HTTPError(
            "https://portal.zhoupudata.com/toliman/report/sales/detail",
            503,
            "Service Unavailable",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b""),
        )

    monkeypatch.setattr(mod.request, "urlopen", _always_503)
    with pytest.raises(RuntimeError, match="HTTP 503"):
        client.request_json(
            "POST",
            "/toliman/report/sales/detail",
            data={"pageNum": 1},
            max_retries=2,
            base_backoff=0.1,
            sleep_fn=lambda _s: None,
        )


def test_run_fetcher_with_progress_redacts_bounds_and_handles_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io

    from shangmao.connectors.auto_fetch import (
        AutoFetchCredentials,
        _run_fetcher_with_progress,
    )

    creds = AutoFetchCredentials(password="SuperSecret99!", token="Bearer tok_secret_abc123")
    captured_err = io.StringIO()
    monkeypatch.setattr(sys, "stderr", captured_err)

    # 1. 大体积输出（>64KB）裁剪有界 + 密码/Cookie/Token 脱敏不落实时 stderr 与返回尾
    rc, out, err = _run_fetcher_with_progress(
        [
            sys.executable,
            "-c",
            (
                "import sys;"
                "sys.stdout.write(('A'*500 + '\\n') * 200);"
                "sys.stderr.write('progress SuperSecret99! Cookie: sid=xyz999\\n');"
                "sys.exit(3)"
            ),
        ],
        env=os.environ.copy(),
        timeout_sec=15,
        creds=creds,
    )
    assert rc == 3
    assert len(out) <= 17_000
    assert "SuperSecret99!" not in err
    assert "SuperSecret99!" not in captured_err.getvalue()
    assert "xyz999" not in captured_err.getvalue()

    # 2. 超时必须可靠强杀子进程并抛出 TimeoutExpired
    with pytest.raises(subprocess.TimeoutExpired):
        _run_fetcher_with_progress(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            env=os.environ.copy(),
            timeout_sec=1,
            creds=creds,
        )


def test_dealer_bundle_emits_assignments_deliveries_sales_lines_and_zhoupu_explicit_zero(
    tmp_path: Path,
) -> None:
    """v1.3.6 回归：
    1) 舟谱 normalize_sales_rows 区分 schema 显式携带退货键(null→0.00)与真缺键("")，
       以及显式 0 元赠品(0.0→"0.0")；
    2) dealer_bundle 自动补齐 assignments、deliveries/delivery_lines、sales_lines 覆盖度。
    """
    mod = _load_module("zhoupu_import_v136", REPO_ROOT / "fetchers" / "zhoupu" / "import_data.py")
    rows = mod.normalize_sales_rows(
        [
            {
                "originOrderNo": "XD20261201001",
                "submitTime": "2026-12-01 09:00:00",
                "stockTime": "2026-12-01 11:30:00",
                "signTime": "2026-12-01 16:00:00",
                "consumerId": "C001",
                "consumerName": "示例门店甲",
                "goodsId": "G001",
                "goodsName": "示例饮料A",
                "financeSalesBaseQuantity": 10,
                "baseSalesPrice": 5.0,
                "baseCostPrice": 3.5,
                "financeSalesAmount": 50.0,
                "financeReturnAmount": None,
                "financeReturnBaseQuantity": None,
                "signDifferenceBaseQuantity": 1,
                "salesmanName": "张业务",
            },
            # 显式 0 元赠品行 + 无退货键的记录（绝不臆造 0 退货）
            {
                "originOrderNo": "XD20261201002",
                "submitTime": "2026-12-01 10:00:00",
                "consumerId": "C002",
                "consumerName": "示例门店乙",
                "goodsId": "G002",
                "goodsName": "示例赠品B",
                "financeSalesBaseQuantity": 2,
                "baseSalesPrice": 0.0,
                "baseCostPrice": 2.0,
                "financeSalesAmount": 0.0,
                "salesmanName": "李业务",
            },
        ],
        {},
        {},
        "",
    )
    assert rows[0]["return_amount"] == "0.00"
    assert rows[0]["return_quantity"] == "0"
    assert rows[0]["return_source"] == "zhoupu_sales_detail_inline"
    assert rows[1]["amount"] == "0.00"
    assert rows[1]["return_amount"] == ""

    _write_csv(
        tmp_path / "stores.csv",
        ["store_id", "store_name", "area", "store_type", "tier", "salesperson", "monthly_target"],
        [["C001", "示例门店甲", "一区", "终端门店", "A", "张业务", ""]],
    )
    _write_csv(
        tmp_path / "sales.csv",
        [
            "order_id",
            "origin_order_no",
            "order_date",
            "store_id",
            "store_name",
            "sku_id",
            "sku_name",
            "category",
            "quantity",
            "unit_price",
            "cost_price",
            "amount",
            "return_quantity",
            "return_amount",
            "salesman_name",
            "stock_time",
            "sign_time",
            "sign_diff_quantity",
            "order_status",
            "unit_basis",
            "source_system", "source_table", "data_confidence",
            "source_base_qty", "source_base_unit", "source_cost_price",
        ],
        [
            [
                "1",
                "XD20261201001",
                "2026-12-01",
                "C001",
                "示例门店甲",
                "G001",
                "示例饮料A",
                "饮料",
                "10",
                "5.0",
                "3.5",
                "50.0",
                "0",
                "0.00",
                "张业务",
                "2026-12-01 11:30:00",
                "2026-12-01 16:00:00",
                "1",
                "confirmed",
                "箱",
                "zhoupu", "toliman_report_sales_detail", "baseCostPrice", "10", "箱", "3.5",
            ],
            [
                "2",
                "XD20261201002",
                "2026-12-01",
                "C002",
                "示例门店乙",
                "G002",
                "示例赠品B",
                "饮料",
                "2",
                "0.0",
                "2.0",
                "0.0",
                "0",
                "0.00",
                "李业务",
                "",
                "",
                "0",
                "confirmed",
                "瓶",
                "zhoupu", "toliman_report_sales_detail", "baseCostPrice", "2", "瓶", "2.0",
            ],
        ],
    )
    conv = build_standard_package_from_dealer_bundle(
        tmp_path, tenant_id="t-v136", source_system="zhoupu"
    )
    pkg = conv.package
    assign_pairs = {(a["customer_name"], a["rep_user_id"]) for a in pkg.tables["assignments"]}
    assert ("示例门店甲", "张业务") in assign_pairs
    # 严禁 sales.csv 开单人污染 std_assignments；仅写入订单伴生字段 salesman_ref
    assert ("示例门店乙", "李业务") not in assign_pairs
    order_map = {o["doc_no"]: o for o in pkg.tables["sales_orders"]}
    assert order_map["XD20261201001"]["salesman_ref"] == "张业务"
    assert order_map["XD20261201002"]["salesman_ref"] == "李业务"

    assert len(pkg.tables["deliveries"]) == 1
    assert pkg.tables["deliveries"][0]["doc_no"] == "DLV-XD20261201001"
    assert pkg.tables["deliveries"][0]["sales_order_doc"] == "XD20261201001"
    assert len(pkg.tables["delivery_lines"]) == 1
    assert pkg.tables["delivery_lines"][0]["signed_base_qty"] == "9"

    cov_map = {(c["domain"], c["business_date"]): c["status"] for c in pkg.coverage}
    assert cov_map[("sales_lines", "2026-12-01")] == "complete"
    assert cov_map[("returns", "2026-12-01")] == "complete"
    assert cov_map[("cost", "2026-12-01")] == "complete"
    gift_line = next(
        ln for ln in pkg.tables["sales_order_lines"] if ln["doc_no"] == "XD20261201002"
    )
    assert gift_line["is_free_gift"] is True


def test_v137_zhoupu_five_modules_and_empty_string_returns_and_readonly_guard(
    tmp_path: Path,
) -> None:
    """v1.3.7 回归：
    1) 舟谱 sales/detail 空串 "" 退货列归一化为 "0.00"/"0" 并保留 warehouseName；
    2) 批次效期合并仅取在库正数量批次最早效期，且不篡改主库存移动平均成本；
    3) ZhoupuClient.request_json 运行时强制执行只读守卫（拦截写动词路径）；
    4) 应收/回款/采购/费用/盘点调整 5 类扩展模块完整转译为 StandardPackage 并通过 precheck_package。
    """
    from shangmao.ingest.tabular_importer import precheck_package

    mod = _load_module("zhoupu_import_v137", REPO_ROOT / "fetchers" / "zhoupu" / "import_data.py")

    # 1. 空串 "" 退货列 + warehouseName
    s_rows = mod.normalize_sales_rows(
        [
            {
                "originStr": "XD20261203001",
                "submitTime": "2026-12-03 09:00:00",
                "stockTime": "2026-12-03 10:00:00",
                "consumerId": "C100",
                "consumerName": "华联超市",
                "goodsId": "G100",
                "goodsName": "矿泉水550ml",
                "warehouseName": "一号主仓",
                "financeSalesBaseQuantity": 24,
                "baseUnitName": "瓶",
                "baseSalesPrice": 2.0,
                "baseCostPrice": 1.2,
                "financeSalesAmount": "48.00",
                "financeReturnAmount": "",
                "financeReturnBaseQuantity": "",
                "salesmanName": "王业务",
            }
        ],
        {},
        {},
        "",
    )
    assert s_rows[0]["warehouse"] == "一号主仓"
    assert s_rows[0]["return_amount"] == "0.00"
    assert s_rows[0]["return_quantity"] == "0"
    assert s_rows[0]["return_source"] == "zhoupu_sales_detail_inline"

    # 2. 批次效期合并（忽略 0 库存旧批，取正库存最早效期；保留主库存移动平均成本与可售库存）
    exp_id, exp_name = mod.build_batch_expiry_index(
        [
            {
                "warehouseId": 1,
                "warehouseName": "一号主仓",
                "goodsId": 100,
                "physicalAllBaseQuantity": "0",
                "expiredDate": "2025-01-01",
            },
            {
                "warehouseId": 1,
                "warehouseName": "一号主仓",
                "goodsId": 100,
                "physicalAllBaseQuantity": "10",
                "expiredDate": "2027-06-01",
            },
            {
                "warehouseId": 1,
                "warehouseName": "一号主仓",
                "goodsId": 100,
                "physicalAllBaseQuantity": "5",
                "expiredDate": "2027-02-15",
            },
        ]
    )
    inv_rows = mod.normalize_inventory_rows(
        [
            {
                "warehouseId": 1,
                "warehouseName": "一号主仓",
                "goodsId": 100,
                "goodsName": "矿泉水550ml",
                "physicalQuantity": 15,
                "availableQuantity": 12,
                "baseCostPrice": "1.20",
                "physicalCostAmount": "18.00",
                "baseUnitName": "瓶",
            },
            {
                "warehouseId": 1,
                "warehouseName": "一号主仓",
                "goodsId": 101,
                "goodsName": "无移动平均成本品",
                "physicalQuantity": 10,
                "availableQuantity": 8,
                "baseReferenceCostPrice": "9.99",
                "physicalReferenceCostAmount": "99.90",
                "baseUnitName": "瓶",
            },
        ],
        {},
        {},
        batch_expiry_by_id=exp_id,
        batch_expiry_by_name=exp_name,
    )
    assert inv_rows[0]["expiry_date"] == "2027-02-15"
    assert inv_rows[0]["available_quantity"] == "12.0"
    assert inv_rows[0]["unit_cost"] == "1.2"
    assert inv_rows[0]["total_value"] == "18.0"
    # 绝不拿参考成本冒充移动平均记账成本
    assert inv_rows[1]["unit_cost"] == ""
    assert inv_rows[1]["total_value"] == ""

    # 3. 运行时只读守卫阻断含写动词（如 pay）或 DELETE 方法
    valid_jwt = _make_test_jwt({"cid": "889900", "uid": "1", "exp": 2_000_000_000})
    client = mod.ZhoupuClient(valid_jwt, cid="889900", uid="1")
    with pytest.raises(Exception, match="只读守卫"):
        client.request_json("POST", "/saas/pro/report/pay-record/summary", data={})
    with pytest.raises(Exception, match="只读守卫"):
        client.request_json("DELETE", "/toliman/report/sales/detail")

    # 4. 5 类新模块规范化 + 落盘 CSV + dealer_bundle 转译 + precheck_package
    ar_rows = mod.normalize_receivables_rows(
        [
            {
                "settlerId": "C100",
                "settlerName": "华联超市",
                "beginAmount": "1,000.00",
                "receiptAmount": "500.00",
                "receiptPaidAmount": "300.00",
                "leftAmount": "1,200.00",
                "daysSinceLastSale": 3,
                "salesmanName": "王业务",
                "areaName": "城东",
            },
            {"settlerId": "C101", "settlerName": "预付门店", "leftAmount": "-200.00"},
        ],
        snapshot_date="2026-12-03",
    )
    pay_rows = mod.normalize_payments_rows(
        [
            {"billId": 1, "billType": "INIT", "accountName": "期初", "income": "9999"},
            {
                "billId": 2,
                "billStr": "SK20261203001",
                "billType": "CONSUMER_PAID",
                "traderType": "STORE",
                "traderId": "C100",
                "traderName": "华联超市",
                "accountName": "微信收款",
                "workTime": "2026-12-03 10:00:00",
                "income": "100.00",
                "feeAmount": "0.60",
            },
            {
                "billId": 3,
                "billStr": "SK20261203001",
                "billType": "CONSUMER_PAID",
                "traderType": "STORE",
                "traderId": "C100",
                "traderName": "华联超市",
                "accountName": "现金账户",
                "workTime": "2026-12-03 10:05:00",
                "income": "200.00",
            },
            {
                "billId": 4,
                "billStr": "FK20261203001",
                "billType": "SUPPLIER_PAID",
                "traderType": "SUPPLIER",
                "traderId": "S1",
                "traderName": "供应商甲",
                "workTime": "2026-12-03 11:00:00",
                "expenditure": "500.00",
            },
        ]
    )
    po_rows = mod.normalize_purchases_rows(
        [
            (
                "2026-12-03",
                {
                    "supplierId": "S1",
                    "supplierName": "康师傅厂方",
                    "warehouseName": "一号主仓",
                    "goodsId": "G100",
                    "goodsName": "矿泉水550ml",
                    "goodsBaseUnitName": "瓶",
                    "financePurchaseBaseQuantity": "7",
                    "financePurchaseAmount": "1,180.50",
                    "financeReturnBaseQuantity": "20",
                    "financeReturnAmount": "23.61",
                },
            ),
            (
                "2026-12-03",
                {
                    "supplierId": "S2",
                    "supplierName": "待审供应商",
                    "warehouseName": "一号主仓",
                    "goodsId": "G100",
                    "goodsName": "矿泉水550ml",
                    "planPurchaseBaseQuantity": "50",
                    "financePurchaseBaseQuantity": "0",
                    "financePurchaseAmount": "0",
                },
            ),
        ],
        {},
        {},
    )
    # 纯计划量行被 normalize_purchases_rows 直接过滤，不冒充已确认采购入库
    assert len(po_rows) == 1
    assert po_rows[0]["po_status"] == "confirmed"
    # 另构造一行显式 pending 采购单，验证 dealer_bundle 下游同样拦截不入库
    po_rows.append(
        {
            **po_rows[0],
            "doc_no": "ZP-PO-2026-12-03-pending",
            "supplier_name": "待审供应商",
            "po_status": "pending",
        }
    )
    fee_rows = mod.normalize_fees_rows(
        [
            (
                "2026-12-03",
                {
                    "billTypeId": 10,
                    "billTypeName": "客户费用单",
                    "costSubjectTypeId": 201,
                    "costSubjectTypeName": "大店冲差、补差、特价",
                    "amount": "350.00",
                    "noTaxAmount": "310.00",
                    "taxAmount": "40.00",
                },
            )
        ]
    )
    move_rows = mod.normalize_inventory_moves_rows(
        [
            (
                "2026-12-03",
                {
                    "goodsId": "G100",
                    "goodsName": "矿泉水550ml",
                    "warehouseName": "一号主仓",
                    "adjustType": 1,
                    "adjustTypeName": "盘盈",
                    "baseQuantity": "5",
                    "adjustCostTotal": "6.00",
                },
            ),
            (
                "2026-12-03",
                {
                    "goodsId": "G100",
                    "goodsName": "矿泉水550ml",
                    "warehouseName": "一号主仓",
                    "adjustType": 2,
                    "adjustTypeName": "盘亏",
                    "baseQuantity": "-3",
                    "adjustCostTotal": "3.60",
                },
            ),
        ],
        {},
        {},
    )

    mod.write_csv_with_header(str(tmp_path / "sales.csv"), s_rows, mod.SALES_COLUMNS)
    mod.write_csv_with_header(str(tmp_path / "inventory.csv"), inv_rows, mod.INVENTORY_COLUMNS)
    _write_csv(
        tmp_path / "stores.csv",
        mod.STORES_COLUMNS,
        [["C100", "华联超市", "城东", "终端门店", "A", "王业务", ""]],
    )
    mod.write_csv_with_header(str(tmp_path / "receivables.csv"), ar_rows, mod.RECEIVABLES_COLUMNS)
    if os.name != "nt":
        assert ((tmp_path / "receivables.csv").stat().st_mode & 0o777) == 0o600
    mod.write_csv_with_header(str(tmp_path / "payments.csv"), pay_rows, mod.PAYMENTS_COLUMNS)
    mod.write_csv_with_header(str(tmp_path / "purchases.csv"), po_rows, mod.PURCHASES_COLUMNS)
    mod.write_csv_with_header(str(tmp_path / "fees.csv"), fee_rows, mod.FEES_COLUMNS)
    mod.write_csv_with_header(
        str(tmp_path / "inventory_moves.csv"), move_rows, mod.INVENTORY_MOVES_COLUMNS
    )

    conv = build_standard_package_from_dealer_bundle(
        tmp_path, tenant_id="t-v137", source_system="zhoupu"
    )
    pkg = conv.package
    precheck_package(pkg)

    # 覆盖度：returns / sales_lines / cost 全绿
    cov_map = {(c["domain"], c["business_date"]): c["status"] for c in pkg.coverage}
    assert cov_map[("returns", "2026-12-03")] == "complete"
    assert cov_map[("sales_lines", "2026-12-03")] == "complete"
    assert cov_map[("cost", "2026-12-03")] == "complete"

    # 库存效期与可售库存
    assert pkg.tables["inventory_snapshots"][0]["expiry_date"] == "2027-02-15"
    assert pkg.tables["inventory_snapshots"][0]["available"] == "12"
    # 出库单携带真实仓库
    assert pkg.tables["deliveries"][0]["warehouse_name"] == "一号主仓"

    # 应收快照保留正欠款与负预付
    ar_by_name = {r["customer_name"]: r["balance"] for r in pkg.tables["ar_snapshots"]}
    assert ar_by_name == {"华联超市": "1200.00", "预付门店": "-200.00"}

    # 回款与银行回单均按 (原单号, 客户, 账户) 确定性分键保跨批幂等，合计精确守恒 300.00
    assert len(pkg.tables["payments"]) == 2
    assert sum(float(r["amount"]) for r in pkg.tables["payments"]) == pytest.approx(300.0)
    assert len(pkg.tables["bank_receipts"]) == 2
    assert sum(float(r["amount"]) for r in pkg.tables["bank_receipts"]) == pytest.approx(300.0)

    # 采购单：1 正常（非整除 1180.50 / 7 精确守恒到分）+ 1 退货冲红；pending 采购计划已被拦截过滤
    assert len(pkg.tables["purchase_orders"]) == 2
    assert any(
        po["is_reversal"] is False and po["po_status"] == "confirmed"
        for po in pkg.tables["purchase_orders"]
    )
    assert any(po["is_reversal"] is True for po in pkg.tables["purchase_orders"])
    assert not any(po["po_status"] == "pending" for po in pkg.tables["purchase_orders"])
    confirmed_po_doc = next(
        po["doc_no"]
        for po in pkg.tables["purchase_orders"]
        if po["is_reversal"] is False and po["po_status"] == "confirmed"
    )
    confirmed_po_line = next(
        ln for ln in pkg.tables["purchase_order_lines"] if ln["doc_no"] == confirmed_po_doc
    )
    # 1180.50 / 7 非整数分：按 1 分钱守恒打包为 trade_qty=1, trade_unit_price=1180.50, base_qty=7
    assert confirmed_po_line["trade_qty"] == "1"
    assert confirmed_po_line["trade_unit_price"] == "1180.50"
    assert confirmed_po_line["base_qty"] == "7"

    # 费用包含支出分类（350.00）+ 资金手续费（0.60）
    fee_by_type = {f["charge_type"]: f["amount"] for f in pkg.tables["fee_items"]}
    assert fee_by_type == {"大店冲差、补差、特价": "350.00", "资金手续费": "0.60"}

    # 库存盘点调整满足盘盈 to_warehouse / 盘亏 from_warehouse 且数量恒正
    assert len(pkg.tables["inventory_moves"]) == 2
    gain = next(m for m in pkg.tables["inventory_moves"] if m["to_warehouse"] is not None)
    loss = next(m for m in pkg.tables["inventory_moves"] if m["from_warehouse"] is not None)
    assert gain["from_warehouse"] is None
    assert gain["to_warehouse"] == "一号主仓"
    assert gain["base_qty"] == "5"
    assert loss["to_warehouse"] is None
    assert loss["from_warehouse"] == "一号主仓"
    assert loss["base_qty"] == "3"


def test_v138_zhoupu_default_page_size_200_and_server_clamp_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """v1.3.8 回归：舟谱默认分页 200，且服务端钳制页长绝不截断或漂移 OFFSET。"""
    import inspect

    mod = _load_module("zhoupu_import_v138", REPO_ROOT / "fetchers" / "zhoupu" / "import_data.py")
    sig = inspect.signature(mod.ZhoupuClient.fetch_paged)
    assert sig.parameters["page_size"].default == 200

    valid_jwt = _make_test_jwt({"cid": "1001", "uid": "1", "exp": 2_000_000_000})
    client = mod.ZhoupuClient(jwt_token=valid_jwt, cid="1001", uid="1")
    recs_p1 = [{"id": i} for i in range(100)]
    recs_p2 = [{"id": 100 + i} for i in range(100)]
    recs_p3 = [{"id": 200 + i} for i in range(50)]

    # 场景 1：请求 page_size=200，服务端钳制每页只吐 100 条且声明 total=250
    seen_payloads_1: list[dict[str, object]] = []
    pages_with_total = [
        ({"code": 0, "data": {"records": recs_p1, "total": 250, "current": 1}}, 200),
        ({"code": 0, "data": {"records": recs_p2, "total": 250, "current": 2}}, 200),
        ({"code": 0, "data": {"records": recs_p3, "total": 250, "current": 3}}, 200),
    ]

    def _fake_req_total(
        self_client: object,
        method: str,
        path: str,
        data: dict[str, object] | None = None,
        params: object = None,
        **kw: object,
    ) -> tuple[dict[str, object], int]:
        idx = len(seen_payloads_1)
        seen_payloads_1.append(dict(data or {}))
        return pages_with_total[idx]

    with monkeypatch.context() as mp:
        mp.setattr(mod.ZhoupuClient, "request_json", _fake_req_total)
        mp.setattr(mod.time, "sleep", lambda _s: None)
        out1 = client.fetch_paged(
            "/toliman/report/sales/detail",
            base_payload={},
            name="有总数钳制",
        )
    assert len(out1) == 250
    # 请求页长在翻页过程中保持恒定 200，绝不中途改小导致 SQL OFFSET 重叠
    assert [p["pageSize"] for p in seen_payloads_1] == [200, 200, 200]
    assert [p["size"] for p in seen_payloads_1] == [200, 200, 200]

    # 场景 2：请求 page_size=200，服务端无 total 且通过容器 size=100 回传钳制页长
    seen_payloads_2: list[dict[str, object]] = []
    pages_no_total = [
        ({"code": 0, "data": {"records": recs_p1, "size": 100, "current": 1}}, 200),
        ({"code": 0, "data": {"records": recs_p2, "size": 100, "current": 2}}, 200),
        ({"code": 0, "data": {"records": recs_p3, "size": 100, "current": 3}}, 200),
    ]

    def _fake_req_no_total(
        self_client: object,
        method: str,
        path: str,
        data: dict[str, object] | None = None,
        params: object = None,
        **kw: object,
    ) -> tuple[dict[str, object], int]:
        idx = len(seen_payloads_2)
        seen_payloads_2.append(dict(data or {}))
        return pages_no_total[idx]

    with monkeypatch.context() as mp:
        mp.setattr(mod.ZhoupuClient, "request_json", _fake_req_no_total)
        mp.setattr(mod.time, "sleep", lambda _s: None)
        out2 = client.fetch_paged(
            "/toliman/stock/report/query-realtime-stock-search",
            base_payload={},
            name="无总数钳制",
        )
    assert len(out2) == 250
    assert [p["pageSize"] for p in seen_payloads_2] == [200, 200, 200]


def test_v141_auto_fetch_lakala_routes_to_dedicated_adapter(tmp_path: Path) -> None:
    """v1.4.1 回归：smb fetch import-bundle lakala 直走拉卡拉专用适配器。

    验证：
    1) 自动剔除 order_status_code=8 取消单；
    2) 退后净额 amount + line_refund_amount 按 0 分误差还原退前销售与退货（绝不重复扣减）；
    3) usable_quantity 正确写入库存 available，WMS 把生产日期错填在 expiry_date 时按保质期还原；
    4) 手机号/地址等个人隐私字段自动剥离；
    5) summary.json 为 blocked 时默认 Fail-Closed 拦截，--allow-blocked 方可放行。
    """
    from shangmao.connectors.auto_fetch import (
        _convert_bundle_for_spec,
        import_existing_bundle,
        resolve_fetcher_spec,
    )

    bundle = tmp_path / "lakala_bundle"
    bundle.mkdir()
    (bundle / "stores.csv").write_text(
        "store_id,store_name,area,store_type,tier,salesperson,staff_phone,address,status\n"
        "S001,示范门店A,东区,超市,A,业务员甲,13900000001,示范路1号,正常\n",
        encoding="utf-8",
    )
    (bundle / "sales.csv").write_text(
        "order_id,order_line_id,order_date,store_id,store_name,sku_id,sku_name,category,brand,"
        "quantity,unit_price,cost_price,amount,cost_amount,line_refund_amount,"
        "line_refund_quantity,order_status_code,sale_unit,unit_conversion,salesman_name\n"
        # 正常含内嵌退款订单：净额 90.00 + 退款 10.00 => 退前销售 100.00，退款 10.00
        "ORD-1,L-1,2026-10-20,S001,示范门店A,SKU01,示范饮品,饮料,示例牌,"
        "10,10.00,7.50,90.00,75.00,10.00,1,5,件,1,业务员甲\n"
        # order_status_code=8 取消单：必须剔除
        "ORD-CANCEL,L-2,2026-10-20,S001,示范门店A,SKU01,示范饮品,饮料,示例牌,"
        "5,10.00,7.50,0.00,0.00,0.00,0,8,件,1,业务员甲\n",
        encoding="utf-8",
    )
    # expiry_date 错填为生产日期 20260901，保质期 180 天 -> 应还原为 2027-02-28
    (bundle / "inventory.csv").write_text(
        "sku_id,sku_code,sku_name,category,brand,quantity,usable_quantity,unit_cost,total_value,"
        "production_date,expiration_days,expiry_date,warehouse,stocktake_at\n"
        "SKU01,SKU01,示范饮品,饮料,示例牌,20,18,7.50,150.00,"
        "20260901,180,20260901,示范主仓,2026-10-20\n",
        encoding="utf-8",
    )

    res = import_existing_bundle(
        bundle, system="lakala", tenant_id="default", session=None, dry_run=True
    )
    assert res.ok is True
    assert res.source_rows["sales_orders"] == 1
    assert res.source_rows["sales_order_lines"] == 1
    assert res.source_rows["return_lines"] == 1
    assert res.source_rows["inventory_snapshots"] == 1

    conv = _convert_bundle_for_spec(
        bundle,
        spec=resolve_fetcher_spec("lakala"),
        tenant_id="default",
        snapshot_date_fallback="2026-10-20",
        allow_blocked=False,
    )
    pkg = conv.package
    # 取消单被剔除，仅留 ORD-1
    assert [o["doc_no"] for o in pkg.tables["sales_orders"]] == ["ORD-1"]
    # 退前销售 = 90 + 10 = 100.00，退款 = 10.00
    sol = pkg.tables["sales_order_lines"][0]
    assert float(sol["trade_qty"]) * float(sol["trade_unit_price"]) == pytest.approx(100.0)
    ret_l = pkg.tables["return_lines"][0]
    assert float(ret_l["trade_qty"]) * float(ret_l["trade_unit_price"]) == pytest.approx(10.0)
    # 可售库存与 WMS 效期自动还原（2026-09-01 + 180 天 = 2027-02-28）
    snap = pkg.tables["inventory_snapshots"][0]
    assert snap["available"] == "18"
    assert snap["expiry_date"] == "2027-02-28"
    # 隐私字段绝不进入客户表或额外原单
    for cust in pkg.tables["customers"]:
        assert "staff_phone" not in cust
        assert "address" not in cust

    # summary.json 为 blocked 时默认拦截
    (bundle / "summary.json").write_text(
        '{"contract_status": "blocked", "blocking_errors": ["测试阻断"]}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="blocked"):
        import_existing_bundle(
            bundle, system="lakala", tenant_id="default", session=None, dry_run=True
        )
    res_allowed = import_existing_bundle(
        bundle,
        system="lakala",
        tenant_id="default",
        session=None,
        dry_run=True,
        allow_blocked=True,
    )
    assert res_allowed.ok is True


def test_v141_v2_health_unbounded_hard_cap_2000(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """v1.4.1 回归：大账套未传 limit 时 safety-floor 与 master-dirty 自动钳制 2000 条防爆内存。"""
    import base64
    from contextlib import contextmanager
    from datetime import date

    from fastapi.testclient import TestClient

    from shangmao.api import v2_routes
    from shangmao.api.app import create_app
    from shangmao.reconcile.master_dirty_checks import (
        DirtyCheckReport,
        DirtyFinding,
        DirtySeverity,
    )
    from shangmao.reconcile.safety_floor import (
        SafetyFloorAlert,
        SafetyFloorReport,
    )

    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "cap-test-pw")
    monkeypatch.setenv("SMB_LINK_SECRET", "cap-test-secret-key-32bytes-123456")

    @contextmanager
    def _dummy_rls(*_args: object, **_kwargs: object):
        yield object()

    big_alerts = [
        SafetyFloorAlert(
            invariant_id="sf_01_price_inversion",
            severity="critical",
            delivery_channel="im_boss",
            title=f"告警{i}",
            detail="合成测试",
            amount_cents=100,
            billing_customer_id=None,
            evidence_docs=[],
            missing_data_disclosure=None,
        )
        for i in range(2505)
    ]
    big_findings = [
        DirtyFinding(
            check_id="md_01_pack_conversion_missing",
            severity=DirtySeverity.HIGH,
            entity_type="sku",
            entity_key=f"SKU-{i}",
            detail="合成测试",
            affected_amount_cents=100,
            remediation_action="补录换算",
        )
        for i in range(2505)
    ]

    monkeypatch.setattr(v2_routes, "rls_session", _dummy_rls)
    monkeypatch.setattr(v2_routes, "_lock_readonly_tx", lambda _s: None)
    monkeypatch.setattr(
        v2_routes,
        "evaluate_safety_floor",
        lambda *_a, **_kw: SafetyFloorReport(
            as_of_date=date(2026, 10, 27), alerts=big_alerts, disclosures=[]
        ),
    )
    monkeypatch.setattr(
        v2_routes,
        "scan_master_dirty_db",
        lambda *_a, **_kw: DirtyCheckReport(
            findings=big_findings,
            blocking_count=0,
            todo_ranked=big_findings,
            disclosures=[],
            unconfirmed_checks=(),
            data_complete=True,
        ),
    )

    client = TestClient(create_app(config_dir=tmp_path, local_identity=("t-cap", "boss", "boss")))
    token = base64.b64encode(b"boss:cap-test-pw").decode("ascii")
    hdrs = {"Authorization": f"Basic {token}"}

    r_sf = client.get("/api/v2/health/safety-floor", headers=hdrs)
    assert r_sf.status_code == 200
    b_sf = r_sf.json()
    assert b_sf["total_alerts"] == 2505
    assert b_sf["returned_count"] == 2000
    assert len(b_sf["alerts"]) == 2000
    assert b_sf["truncated"] is True

    r_md = client.get("/api/v2/health/master-dirty", headers=hdrs)
    assert r_md.status_code == 200
    b_md = r_md.json()
    assert b_md["total_findings"] == 2505
    assert b_md["returned_count"] == 2000
    assert len(b_md["findings"]) == 2000
    assert len(b_md["todo_ranked"]) == 2000
    assert b_md["truncated"] is True


def test_fetch_zhoupu_fees_by_date_bisect_multi_day_and_reconcile() -> None:
    """回归：多日费用稀疏二分右半区间必须用 timedelta(days=1)，且单日与守恒校验均准确。"""
    mod = _load_module(
        "zhoupu_import_v164_fee",
        REPO_ROOT / "fetchers" / "zhoupu" / "import_data.py",
    )
    valid_jwt = _make_test_jwt({"cid": "1001", "uid": "1", "exp": 2_000_000_000})
    client = mod.ZhoupuClient(jwt_token=valid_jwt, cid="1001", uid="1")

    day_fees = {
        "2026-11-07": [
            {
                "billTypeId": 10,
                "billTypeName": "客户费用单",
                "costSubjectTypeId": 201,
                "costSubjectTypeName": "大店陈列费",
                "amount": "120.50",
            }
        ],
        "2026-11-10": [
            {
                "billTypeId": 12,
                "billTypeName": "日常支出单",
                "costSubjectTypeId": 305,
                "costSubjectTypeName": "配送油费",
                "amount": "80.00",
            }
        ],
    }

    def _fake_fee_req(
        self_client: object,
        method: str,
        path: str,
        data: object = None,
        params: dict[str, str] | None = None,
        **kw: object,
    ) -> tuple[dict[str, object], int]:
        assert method == "GET"
        assert path == "/saas/pro/report/expenditure/category-summary"
        p = dict(params or {})
        d_from = p["submitTimeFrom"]
        d_to = p["submitTimeTo"]
        matched: list[dict[str, object]] = []
        for day, items in sorted(day_fees.items()):
            if d_from <= day <= d_to:
                matched.extend(items)
        return (
            {"code": 0, "data": {"records": matched, "total": len(matched)}},
            200,
        )

    client.request_json = _fake_fee_req.__get__(client, mod.ZhoupuClient)  # type: ignore[method-assign]

    # 1) 多日稀疏二分（含空日与跨右半区间）：不能报 TypeError，精确归日
    res_multi = mod._fetch_zhoupu_fees_by_date(client, "2026-11-06", "2026-11-10")
    assert [(d, r["costSubjectTypeName"], r["amount"]) for d, r in res_multi] == [
        ("2026-11-07", "大店陈列费", "120.50"),
        ("2026-11-10", "配送油费", "80.00"),
    ]
    fee_csv_rows = mod.normalize_fees_rows(res_multi)
    assert [(r["business_date"], r["charge_type"], r["amount"]) for r in fee_csv_rows] == [
        ("2026-11-07", "大店陈列费", "120.50"),
        ("2026-11-10", "配送油费", "80.00"),
    ]

    # 2) 单日直返
    res_single = mod._fetch_zhoupu_fees_by_date(client, "2026-11-07", "2026-11-07")
    assert [(d, r["amount"]) for d, r in res_single] == [("2026-11-07", "120.50")]

    # 3) 父子区间金额不一致 (>0.01 元) 触发守恒拦截
    def _fake_mismatch_req(
        self_client: object,
        method: str,
        path: str,
        data: object = None,
        params: dict[str, str] | None = None,
        **kw: object,
    ) -> tuple[dict[str, object], int]:
        p = dict(params or {})
        if p["submitTimeFrom"] != p["submitTimeTo"]:
            recs = [{"billTypeId": 10, "billTypeName": "费用单", "amount": "100.00"}]
        else:
            recs = [{"billTypeId": 10, "billTypeName": "费用单", "amount": "40.00"}]
        return ({"code": 0, "data": {"records": recs, "total": len(recs)}}, 200)

    client.request_json = _fake_mismatch_req.__get__(client, mod.ZhoupuClient)  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="二分对账存在边界差异"):
        mod._fetch_zhoupu_fees_by_date(client, "2026-11-06", "2026-11-07")
