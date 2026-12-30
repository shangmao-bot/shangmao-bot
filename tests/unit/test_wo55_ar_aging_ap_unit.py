"""WO-55 单元测试与静态守卫：应收账龄、应付到期、9 表适配器、纯 DOM 守卫与敏感键隔离。"""

from __future__ import annotations

import ast
import csv
from decimal import Decimal
from pathlib import Path

from shangmao.api.ai_advisor import _LOCAL_ONLY_INTENTS, classify_advisor_intent
from shangmao.auth.viewer import contains_sensitive_keys
from shangmao.connectors.adapters._common import (
    extract_ap_snapshot_dict,
    extract_ar_aging_extras,
)
from shangmao.connectors.adapters.dealer_bundle import (
    build_standard_package_from_dealer_bundle,
)
from shangmao.connectors.adapters.lakala import load_lakala_package
from shangmao.connectors.adapters.zhoupu import load_zhoupu_package
from shangmao.connectors.manifest import load_manifest

REPO_ROOT = Path(__file__).resolve().parents[2]
PKG_ROOT = REPO_ROOT / "src" / "shangmao"


def test_wo55_ast_guard_every_ar_snapshot_insert_sets_aging_source() -> None:
    """静态 AST 守卫：src/shangmao 下任何写入 std_ar_snapshots 必须显式写 aging_source。"""
    bad_hits: list[str] = []
    for path in sorted(PKG_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(PKG_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = (
                    node.func.id
                    if isinstance(node.func, ast.Name)
                    else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
                )
                if fn == "text" and node.args:
                    sql_src = ast.unparse(node.args[0])
                    low = sql_src.lower()
                    if "insert into std_ar_snapshots" in low and "aging_source" not in low:
                        bad_hits.append(f"{rel}:{node.lineno}")
    assert not bad_hits, f"检测到未显式写 aging_source 的 std_ar_snapshots 写入点: {bad_hits}"


def test_wo55_working_capital_js_zero_innerhtml() -> None:
    """新建纯 DOM 组件 working_capital.js 严禁使用 innerHTML 等高危拼接。"""
    js_path = PKG_ROOT / "api" / "static" / "cockpit" / "working_capital.js"
    src = js_path.read_text(encoding="utf-8")
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert forbidden not in src, f"working_capital.js 禁止出现 {forbidden}"


def test_wo55_extract_ar_and_ap_fail_closed_and_exact_decimal() -> None:
    extras, scope, errs = extract_ar_aging_extras(
        {
            "0-30天": "1,200.50",
            "31-60天": "300.00",
            "61-90天": "0.00",
            "91天以上": "100.25",
            "预收余额": "50.00",
            "snapshot_scope": "partial",
        }
    )
    assert not errs
    assert scope == "partial"
    assert extras["bucket_0_30"] == Decimal("1200.50")
    assert extras["bucket_91_plus"] == Decimal("100.25")
    assert extras["credit_balance"] == Decimal("50.00")

    # 负数账龄桶必须 Fail-Closed 报错
    _, _, neg_errs = extract_ar_aging_extras({"0-30天": "-10.00"})
    assert neg_errs

    # 应付正常解析 + 负毛额报错
    ap_ok, ap_errs = extract_ap_snapshot_dict(
        {
            "供应商名称": "星河饮品",
            "供应商编码": "SUP-01",
            "期末余额": "80000.00",
            "应付货款": "100000.00",
            "预付厂家款": "20000.00",
            "已逾期": "10000.00",
            "0-7天": "30000.00",
            "8-30天": "40000.00",
            "31天以上": "20000.00",
            "缺到期日": "0.00",
        },
        default_snapshot_date="2026-10-15",
    )
    assert not ap_errs
    assert ap_ok is not None
    assert ap_ok["balance"] == "80000.00"
    assert ap_ok["payable"] == "100000.00"
    assert ap_ok["prepayment"] == "20000.00"

    _, bad_ap_errs = extract_ap_snapshot_dict(
        {"供应商名称": "星河饮品", "期末余额": "100.00", "应付货款": "-50.00"},
        default_snapshot_date="2026-10-15",
    )
    assert bad_ap_errs


def test_wo55_dealer_bundle_9_tables_hash_and_ap_parsing(tmp_path: Path) -> None:
    """payables.csv 必须纳入 dealer_bundle 批哈希，仅改 AP 文件也须生成新 batch_hash。"""
    ar_csv = tmp_path / "receivables.csv"
    with ar_csv.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "snapshot_date",
                "store_id",
                "store_name",
                "balance",
                "bucket_0_30",
                "bucket_31_60",
                "bucket_61_90",
                "bucket_91_plus",
                "bucket_unknown",
                "credit_balance",
            ]
        )
        w.writerow(
            [
                "2026-10-15",
                "C01",
                "桥东便利",
                "1000.00",
                "600.00",
                "200.00",
                "100.00",
                "100.00",
                "0.00",
                "0.00",
            ]
        )

    ap_csv = tmp_path / "payables.csv"
    with ap_csv.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "snapshot_date",
                "supplier_code",
                "supplier_name",
                "brand_code",
                "balance",
                "payable",
                "prepayment",
                "overdue",
                "due_7d",
                "due_30d",
                "due_later",
                "due_unknown",
            ]
        )
        w.writerow(
            [
                "2026-10-15",
                "S01",
                "晨光饮品",
                "饮料",
                "800.00",
                "1000.00",
                "200.00",
                "100.00",
                "300.00",
                "400.00",
                "200.00",
                "0.00",
            ]
        )

    res1 = build_standard_package_from_dealer_bundle(
        tmp_path, tenant_id="t-bundle", source_system="zhoupu"
    )
    assert "payables.csv" in res1.files_read
    assert len(res1.package.tables["ar_snapshots"]) == 1
    assert len(res1.package.tables["ap_snapshots"]) == 1

    # 仅改 payables.csv 金额，批哈希必须改变
    with ap_csv.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "snapshot_date",
                "supplier_code",
                "supplier_name",
                "brand_code",
                "balance",
                "payable",
                "prepayment",
                "overdue",
                "due_7d",
                "due_30d",
                "due_later",
                "due_unknown",
            ]
        )
        w.writerow(
            [
                "2026-10-15",
                "S01",
                "晨光饮品",
                "饮料",
                "750.00",
                "950.00",
                "200.00",
                "50.00",
                "300.00",
                "400.00",
                "200.00",
                "0.00",
            ]
        )
    res2 = build_standard_package_from_dealer_bundle(
        tmp_path, tenant_id="t-bundle", source_system="zhoupu"
    )
    assert res2.package.batch_hash != res1.package.batch_hash


def test_wo55_zhoupu_and_lakala_adapters_parse_ar_aging_and_ap(tmp_path: Path) -> None:
    """验证舟谱与拉卡拉适配器均可直接识别并解析应收账龄表与应付到期表。"""
    zp_dir = tmp_path / "zp"
    zp_dir.mkdir()
    with (zp_dir / "客户应收账龄_2026-10-15.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["结算单位", "期末余额", "0-30天", "31-60天", "61-90天", "91天以上", "预收余额"])
        w.writerow(["星辰超市", "500.00", "300.00", "100.00", "50.00", "50.00", "0.00"])
    ap_f = zp_dir / "供应商应付到期_2026-10-15.csv"
    with ap_f.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "供应商名称",
                "期末余额",
                "应付货款",
                "预付厂家款",
                "已逾期",
                "0-7天",
                "8-30天",
                "31天以上",
            ]
        )
        w.writerow(
            ["星河厂商", "300.00", "400.00", "100.00", "50.00", "150.00", "100.00", "100.00"]
        )

    zp_manifest = load_manifest(
        REPO_ROOT / "configs" / "connectors" / "zhoupu-erp" / "manifest.yaml"
    )
    zp_res = load_zhoupu_package(zp_dir, tenant_id="t-zp", manifest=zp_manifest)
    assert zp_res.package is not None
    assert len(zp_res.package.tables.get("ar_snapshots", [])) == 1
    assert len(zp_res.package.tables.get("ap_snapshots", [])) == 1
    assert zp_res.package.tables["ar_snapshots"][0]["bucket_91_plus"] == "50.00"
    assert zp_res.package.tables["ap_snapshots"][0]["prepayment"] == "100.00"

    lkl_dir = tmp_path / "lkl"
    lkl_dir.mkdir()
    lkl_ar = lkl_dir / "receivables_2026-10-15.csv"
    with lkl_ar.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "snapshot_date",
                "store_name",
                "balance",
                "bucket_0_30",
                "bucket_31_60",
                "bucket_61_90",
                "bucket_91_plus",
            ]
        )
        w.writerow(["2026-10-15", "晨曦商超", "400.00", "250.00", "100.00", "50.00", "0.00"])
    lkl_ap = lkl_dir / "payables_2026-10-15.csv"
    with lkl_ap.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "snapshot_date",
                "supplier_name",
                "balance",
                "payable",
                "prepayment",
                "overdue",
                "due_7d",
                "due_30d",
                "due_later",
            ]
        )
        w.writerow(
            [
                "2026-10-15",
                "丰年供应商",
                "200.00",
                "200.00",
                "0.00",
                "0.00",
                "80.00",
                "70.00",
                "50.00",
            ]
        )

    lkl_manifest = load_manifest(
        REPO_ROOT / "configs" / "connectors" / "lakala-yunzhanggui" / "manifest.yaml"
    )
    lkl_res = load_lakala_package(lkl_dir, tenant_id="t-lkl", manifest=lkl_manifest)
    assert lkl_res.package is not None
    assert len(lkl_res.package.tables.get("ar_snapshots", [])) == 1
    assert len(lkl_res.package.tables.get("ap_snapshots", [])) == 1


def test_wo55_sensitive_key_fragments_and_local_advisor_intent() -> None:
    """校验新增资金字段在 sales/ops/scm 下均命中敏感键扫雷，且 AI 意图强锁纯本地。"""
    sample = {
        "working_capital_cents": 100,
        "payable_total_cents": 200,
        "prepayment_total_cents": 50,
        "bucket_91_plus_cents": 30,
        "due_7d_cents": 40,
        "overdue_61_plus_cents": 20,
    }
    for role in ("sales", "ops", "scm"):
        hits = contains_sensitive_keys(sample, role)
        assert len(hits) == len(sample), f"{role} 漏检敏感资金键: {set(sample) - set(hits)}"
    for role in ("boss", "finance", "admin"):
        assert contains_sensitive_keys(sample, role) == []

    assert "working_capital" in _LOCAL_ONLY_INTENTS
    for q in (
        "目前公司经营资金占用是多少？",
        "帮我查一下应收账龄 91 天以上有哪些客户？",
        "本周到期应付账款和预付厂家款各有多少？",
    ):
        assert classify_advisor_intent(q) == "working_capital"
