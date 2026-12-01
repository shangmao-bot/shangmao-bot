"""WO-27 端到端验收：路线 A L1/L3 模板、路线 E MCP 样板、契约门禁、挂起与 CLI。"""

from __future__ import annotations

import csv
import json
import shutil
import subprocess
import sys
from pathlib import Path

import yaml
from sqlalchemy import text

from shangmao.config import template_dir
from shangmao.connectors.local_mcp_demo import DEFAULT_DEMO_CONNECTOR_ID, login_local_demo_connector
from shangmao.connectors.runner import run_connector, run_file_import_connector
from shangmao.instance import init_instance


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(headers)
        writer.writerows(rows)


def _prepare_l1_csv_dir(source_dir: Path) -> None:
    _write_csv(
        source_dir / "customers.csv",
        ["客户编码", "名称", "客户类型"],
        [["001", "青禾便利东店", "terminal"]],
    )
    _write_csv(
        source_dir / "products.csv",
        ["商品编码", "名称", "品类"],
        [["000088", "合成清茶", "茶饮"]],
    )
    _write_csv(
        source_dir / "warehouses.csv",
        ["名称", "仓库类型"],
        [["中心主仓", "main"]],
    )
    _write_csv(
        source_dir / "sales_orders.csv",
        ["单据号", "业务日期", "客户名称", "线路"],
        [["000101", "2026-10-15", "青禾便利东店", "城东线"]],
    )
    _write_csv(
        source_dir / "sales_order_lines.csv",
        ["单据号", "行号", "商品编码", "交易单位", "交易数量", "成交单价", "基础单位", "基础数量"],
        [
            ["000101", "1", "000088", "瓶", "24", "10.00", "瓶", "24"],
            ["000101", "2", "SRC-UNCONFIRMED-99", "箱", "1", "60.00", "瓶", "12"],
        ],
    )
    _write_csv(
        source_dir / "inventory_snapshots.csv",
        ["快照日期", "仓库名称", "商品编码", "现存数量"],
        [["2026-10-16", "中心主仓", "000088", "50"]],
    )


def _prepare_l3_csv_dir(source_dir: Path) -> None:
    _write_csv(
        source_dir / "settlements.csv",
        ["单据号", "业务日期", "结算方"],
        [["000ST1", "2026-10-20", "合成平台"]],
    )
    _write_csv(
        source_dir / "settlement_lines.csv",
        ["单据号", "行号", "业务日期", "来源单号", "金额"],
        [["000ST1", "1", "2026-10-20", "CK-000101", "240.00"]],
    )
    _write_csv(
        source_dir / "fee_items.csv",
        ["单据号", "行号", "业务日期", "费用性质", "金额", "结算单号", "商品编码", "返利凭据号"],
        [["000FEE1", "1", "2026-10-20", "平台服务费", "12.00", "000ST1", "000088", "BEN-01"]],
    )
    _write_csv(
        source_dir / "bank_receipts.csv",
        ["单据号", "业务日期", "金额", "结算单号"],
        [["000RCP1", "2026-10-21", "228.00", "000ST1"]],
    )


def _enable_amount_unit_verified(manifest_path: Path, evidence: str) -> None:
    raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    for out in raw["outputs"]:
        if out.get("amount_unit", "none") != "none":
            out["amount_unit_verified"] = True
            out["amount_unit_evidence"] = evidence
    manifest_path.write_text(
        yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )


def test_route_a_l1_and_l3_e2e_with_contract_gate_and_quarantine(tmp_path: Path, seed) -> None:
    instance_dir = tmp_path / "instance"
    init_instance(instance_dir)

    l1_source = tmp_path / "l1_export"
    _prepare_l1_csv_dir(l1_source)
    l1_manifest = instance_dir / "connectors" / "generic-l1-erp" / "manifest.yaml"

    # 1. 默认模板（amount_unit_verified: false）必须阻断入库，DB 零写入
    with seed.session() as s, s.begin():
        blocked = run_file_import_connector(
            l1_manifest,
            source_dir=l1_source,
            tenant_id=seed.tenant_id,
            dry_run=False,
            quarantine_unresolved=True,
            session=s,
        )
        assert blocked.report.contract_status == "blocked"
        assert blocked.import_summary is None
        batch_cnt = s.scalar(
            text("SELECT COUNT(*) FROM sync_batches WHERE tenant_id=:t"), {"t": seed.tenant_id}
        )
        assert batch_cnt == 0

    # 2. 实例副本核实金额单位后，--dry-run 通过且零写库
    _enable_amount_unit_verified(l1_manifest, "合成测试单据已核对为人民币元")
    dry_res = run_file_import_connector(
        l1_manifest,
        source_dir=l1_source,
        tenant_id=seed.tenant_id,
        dry_run=True,
        quarantine_unresolved=True,
    )
    assert dry_res.report.contract_status == "passed"
    assert dry_res.report.quarantine_summary is None

    # 3. 实跑 + --quarantine-unresolved：保留前导零，未确认货号隔离至挂起区
    with seed.session() as s, s.begin():
        live_res = run_file_import_connector(
            l1_manifest,
            source_dir=l1_source,
            tenant_id=seed.tenant_id,
            dry_run=False,
            quarantine_unresolved=True,
            session=s,
        )
        assert live_res.report.contract_status == "passed_with_quarantine"
        assert live_res.import_summary is not None
        assert live_res.import_summary.quarantined_rows == 1
        assert live_res.report.quarantine_summary is not None
        assert live_res.report.quarantine_summary["quarantined_rows"] == 1

        doc_nos = s.scalars(
            text("SELECT doc_no FROM std_sales_orders WHERE tenant_id=:t"),
            {"t": seed.tenant_id},
        ).all()
        assert doc_nos == ["000101"]
        q_cnt = s.scalar(
            text(
                "SELECT COUNT(*) FROM ingest_quarantine_rows"
                " WHERE tenant_id=:t AND status='pending'"
            ),
            {"t": seed.tenant_id},
        )
        assert q_cnt == 1

    # 4. 路线 A L3 结算/费用/回单核实后导入
    l3_source = tmp_path / "l3_export"
    _prepare_l3_csv_dir(l3_source)
    l3_manifest = instance_dir / "connectors" / "generic-l3-settlement" / "manifest.yaml"
    _enable_amount_unit_verified(l3_manifest, "合成结算表已核对为人民币元")
    with seed.session() as s, s.begin():
        l3_res = run_file_import_connector(
            l3_manifest,
            source_dir=l3_source,
            tenant_id=seed.tenant_id,
            dry_run=False,
            quarantine_unresolved=True,
            session=s,
        )
        assert l3_res.report.contract_status == "passed"
        assert l3_res.import_summary is not None
        assert l3_res.import_summary.rows_per_table["bank_receipts"] == 1


def test_route_e_local_mcp_connector_e2e(tmp_path: Path, seed) -> None:
    instance_dir = tmp_path / "instance"
    init_instance(instance_dir)
    manifest_path = instance_dir / "connectors" / DEFAULT_DEMO_CONNECTOR_ID / "manifest.yaml"

    # 未登录先跑：阻断
    unauth = run_connector(
        manifest_path,
        instance_dir=instance_dir,
        tenant_id=seed.tenant_id,
        dry_run=True,
    )
    assert unauth.report.contract_status == "blocked"
    assert any("smb connectors login" in err for err in unauth.report.blocking_errors)

    # 带外内存登录写入 token_cache/
    login_local_demo_connector(
        instance_dir=instance_dir,
        account="demo-boss",
        connector_id=DEFAULT_DEMO_CONNECTOR_ID,
        password_provider=lambda _p: "in-memory-pass",
    )

    # dry-run 通过且零写库
    dry = run_connector(
        manifest_path,
        instance_dir=instance_dir,
        tenant_id=seed.tenant_id,
        dry_run=True,
        include_unconfirmed_sku=True,
    )
    assert dry.report.contract_status == "passed"
    assert dry.report.quarantine_summary is None

    # 实跑 + quarantine_unresolved：前导零单号与未确认货号同时正确处理
    with seed.session() as s, s.begin():
        live = run_connector(
            manifest_path,
            instance_dir=instance_dir,
            tenant_id=seed.tenant_id,
            dry_run=False,
            quarantine_unresolved=True,
            include_unconfirmed_sku=True,
            session=s,
        )
        assert live.report.contract_status == "passed_with_quarantine"
        assert live.import_summary is not None
        assert live.import_summary.quarantined_rows == 1
        doc_nos = sorted(
            s.scalars(
                text("SELECT doc_no FROM std_sales_orders WHERE tenant_id=:t"),
                {"t": seed.tenant_id},
            ).all()
        )
        assert doc_nos == ["000101", "000102"]


def test_cli_connectors_commands_and_import_compat(tmp_path: Path, seed) -> None:
    instance_dir = tmp_path / "instance"
    init_instance(instance_dir)
    shutil.copyfile(
        template_dir() / "customers" / "_template" / "erp_mapping.yaml",
        instance_dir / "connectors" / "legacy-erp.yaml",
    )

    def _run_smb(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "shangmao.cli", *args],
            capture_output=True,
            text=True,
            check=False,
        )

    # 向后兼容无子命令 `smb connectors`
    bare = _run_smb("--config-dir", str(instance_dir), "connectors")
    assert bare.returncode == 0
    assert "generic-l1-erp" in bare.stdout
    assert "legacy-erp" in bare.stdout

    listed = _run_smb("--config-dir", str(instance_dir), "connectors", "list", "--json")
    assert listed.returncode == 0
    assert len(json.loads(listed.stdout)) >= 4

    validated = _run_smb(
        "--config-dir", str(instance_dir), "connectors", "validate", "--all", "--json"
    )
    assert validated.returncode == 0
    assert all(item["ok"] for item in json.loads(validated.stdout))

    # 启用单位核实后走 CLI `connectors run --dry-run` 与 `import --connector --dry-run`
    l1_dir = tmp_path / "l1_cli"
    _prepare_l1_csv_dir(l1_dir)
    _enable_amount_unit_verified(
        instance_dir / "connectors" / "generic-l1-erp" / "manifest.yaml", "CLI 测试确认"
    )
    report_out = tmp_path / "reports" / "contract.json"
    crun = _run_smb(
        "--config-dir",
        str(instance_dir),
        "connectors",
        "run",
        "generic-l1-erp",
        "--tenant",
        seed.tenant_id,
        "--dir",
        str(l1_dir),
        "--dry-run",
        "--quarantine-unresolved",
        "--report-out",
        str(report_out),
        "--json",
    )
    assert crun.returncode == 0, crun.stderr
    assert report_out.is_file()
    assert json.loads(report_out.read_text(encoding="utf-8"))["contract_status"] == "passed"

    imp_dry = _run_smb(
        "--config-dir",
        str(instance_dir),
        "import",
        str(l1_dir),
        "--connector",
        "generic-l1-erp",
        "--tenant",
        seed.tenant_id,
        "--quarantine-unresolved",
        "--dry-run",
    )
    assert imp_dry.returncode == 0, imp_dry.stderr
    assert json.loads(imp_dry.stdout.splitlines()[-1])["dry_run"] is True
