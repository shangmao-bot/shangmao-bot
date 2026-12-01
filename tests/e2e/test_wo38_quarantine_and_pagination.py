"""WO-38 端到端测试：待核批次首导与复导如实核对、及舟谱跨页重复掩盖缺行检出。"""

from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.connectors.runner import run_file_import_connector

pytestmark = pytest.mark.e2e


def _write_csv(path: Path, headers: list[str], rows: list[list[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(headers)
        w.writerows(rows)


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _configure(inst_dir: Path, connector_id: str, *, account: str = "WO38测试账套") -> Path:
    subprocess.run(
        [
            sys.executable,
            "-m",
            "shangmao.cli",
            "--config-dir",
            str(inst_dir),
            "connectors",
            "configure",
            connector_id,
            "--account",
            account,
            "--verify-unit",
            "WO38回归测试核对单位",
        ],
        check=True,
    )
    return inst_dir / "connectors" / connector_id / "manifest.yaml"


def test_wo38_quarantine_first_run_and_duplicate_replay_reconciliation(
    admin_engine, tmp_path: Path
) -> None:
    """2 行中 1 行挂起：首导实落 1 行且 reconciled=False；复导保留待核状态，解决后转绿。"""
    tenant = f"t-wo38-q-{tmp_path.name}"
    inst = tmp_path / "inst"
    manifest = _configure(inst, "generic-l1-erp")
    src = tmp_path / "src_l1"

    _write_csv(
        src / "customers.csv",
        ["客户编码", "名称", "客户类型"],
        [["C-1", "终端甲", "terminal"]],
    )
    _write_csv(
        src / "products.csv",
        ["商品编码", "名称", "品类"],
        [["000088", "已建档青茶", "饮品"]],
    )
    _write_csv(src / "warehouses.csv", ["名称", "仓库类型"], [["主仓", "main"]])
    _write_csv(
        src / "sales_orders.csv",
        ["单据号", "业务日期", "客户名称", "线路"],
        [["SO-1", "2026-10-12", "终端甲", "城东线"]],
    )
    _write_csv(
        src / "sales_order_lines.csv",
        ["单据号", "行号", "商品编码", "交易单位", "交易数量", "成交单价", "基础单位", "基础数量"],
        [
            ["SO-1", "1", "000088", "瓶", "2", "10.00", "瓶", "2"],
            ["SO-1", "2", "SKU-MISSING", "瓶", "1", "15.00", "瓶", "1"],
        ],
    )
    _write_csv(
        src / "inventory_snapshots.csv",
        ["快照日期", "仓库名称", "商品编码", "现存数量"],
        [["2026-10-12", "主仓", "000088", "10"]],
    )

    # 1) 首导
    with Session(admin_engine) as s:
        res1 = run_file_import_connector(
            manifest,
            source_dir=src,
            tenant_id=tenant,
            quarantine_unresolved=True,
            session=s,
            instance_dir=inst,
        )
        s.commit()

    assert res1.report.contract_status == "passed_with_quarantine"
    q1 = res1.report.quarantine_summary
    assert q1 is not None
    assert q1["quarantined_rows"] == 1
    assert q1["newly_quarantined_rows"] == 1
    assert q1["skipped_as_duplicate"] is False
    recon1 = res1.report.reconciliation_receipt["db_reconciliation"]
    assert recon1["status"] == "quarantine_pending"
    assert recon1["reconciled"] is False
    assert recon1["raw_rows_per_table"]["sales_order_lines"] == 2
    assert recon1["loaded_rows_per_table"]["sales_order_lines"] == 1
    assert recon1["quarantined_rows_per_table"] == {"sales_order_lines": 1}
    assert recon1["pending_quarantined_rows"] == 1
    assert recon1["variance_per_table"]["sales_order_lines"] == 1
    assert recon1["variance_rows"] == 1
    assert recon1["unexplained_variance_rows"] == 0

    # 2) 待核未解前原样复导：必须继续揭示待核与未核平，同时不得重插批次或明细
    with Session(admin_engine) as s:
        res2 = run_file_import_connector(
            manifest,
            source_dir=src,
            tenant_id=tenant,
            quarantine_unresolved=True,
            session=s,
            instance_dir=inst,
        )
        s.commit()

    assert res2.report.contract_status == "passed_with_quarantine"
    q2 = res2.report.quarantine_summary
    assert q2 is not None
    assert q2["quarantined_rows"] == 1
    assert q2["newly_quarantined_rows"] == 0
    assert q2["skipped_as_duplicate"] is True
    recon2 = res2.report.reconciliation_receipt["db_reconciliation"]
    assert recon2["status"] == "duplicate_batch_skipped_with_pending_quarantine"
    assert recon2["skipped_as_duplicate"] is True
    assert recon2["reconciled"] is False
    assert recon2["pending_quarantined_rows"] == 1
    assert recon2["loaded_rows_per_table"]["sales_order_lines"] == 1
    assert recon2["newly_loaded_rows_per_table"] == {}
    assert recon2["variance_per_table"]["sales_order_lines"] == 1
    assert recon2["variance_rows"] == 1
    assert recon2["unexplained_variance_rows"] == 0

    with Session(admin_engine) as s:
        counts = s.execute(
            text(
                "SELECT"
                " (SELECT COUNT(*) FROM sync_batches WHERE tenant_id=:t),"
                " (SELECT COUNT(*) FROM std_sales_order_lines WHERE tenant_id=:t),"
                " (SELECT COUNT(*) FROM ingest_quarantine_rows"
                "  WHERE tenant_id=:t AND status='pending')"
            ),
            {"t": tenant},
        ).one()
        assert tuple(int(x) for x in counts) == (1, 1, 1)

        # 3a) 反向校验（WO-42 42.1）：仅手工改 status='resolved' 但未真实入库 std_*，
        #     实测库表对账必须拒绝“核平”（variance_rows=1, reconciled=False）！
        s.execute(
            text(
                "UPDATE ingest_quarantine_rows SET status='resolved' "
                "WHERE tenant_id=:t AND status='pending'"
            ),
            {"t": tenant},
        )
        s.commit()

    with Session(admin_engine) as s:
        res3_fake = run_file_import_connector(
            manifest,
            source_dir=src,
            tenant_id=tenant,
            quarantine_unresolved=True,
            session=s,
            instance_dir=inst,
        )
        s.commit()

    recon3_fake = res3_fake.report.reconciliation_receipt["db_reconciliation"]
    assert recon3_fake["status"] == "variance_detected"
    assert recon3_fake["reconciled"] is False
    assert recon3_fake["loaded_rows_per_table"]["sales_order_lines"] == 1
    assert recon3_fake["variance_rows"] == 1
    assert recon3_fake["unexplained_variance_rows"] == 1

    # 3b) 正向校验（WO-42 42.1）：恢复 pending、补建商品 SKU-MISSING 并执行真实 replay_quarantine，
    #     实测 std_sales_order_lines=2 与回执完全一致；无官方控制数时标 source_unverified，
    #     补齐官方控制数后 reconciled=True。
    from shangmao.ontology.quarantine import replay_quarantine

    with Session(admin_engine) as s:
        s.execute(
            text(
                "UPDATE ingest_quarantine_rows SET status='pending' "
                "WHERE tenant_id=:t AND status='resolved'"
            ),
            {"t": tenant},
        )
        s.execute(
            text(
                "INSERT INTO std_products (tenant_id, sku, name, base_category)"
                " VALUES (:t, 'SKU-MISSING', '补建档商品', '饮品')"
                " ON CONFLICT (tenant_id, sku) DO NOTHING"
            ),
            {"t": tenant},
        )
        replay_res = replay_quarantine(s, tenant)
        s.commit()
        assert replay_res.resolved_count == 1
        assert replay_res.still_pending_count == 0
        real_line_cnt = int(
            s.scalar(
                text("SELECT COUNT(*) FROM std_sales_order_lines WHERE tenant_id=:t"),
                {"t": tenant},
            )
            or 0
        )
        assert real_line_cnt == 2

    with Session(admin_engine) as s:
        res3_unver = run_file_import_connector(
            manifest,
            source_dir=src,
            tenant_id=tenant,
            quarantine_unresolved=True,
            session=s,
            instance_dir=inst,
        )
        s.commit()

    assert res3_unver.report.contract_status == "passed"
    assert res3_unver.report.quarantine_summary["quarantined_rows"] == 0
    recon3_unver = res3_unver.report.reconciliation_receipt["db_reconciliation"]
    assert recon3_unver["status"] == "duplicate_batch_skipped_source_unverified"
    assert recon3_unver["row_count_reconciled"] is True
    assert recon3_unver["reconciled"] is False
    assert recon3_unver["loaded_rows_per_table"]["sales_order_lines"] == 2
    assert recon3_unver["variance_rows"] == 0

    _write_json(
        src / "_source_status.json",
        {"authorized": True, "official_control_total": "35.00"},
    )
    with Session(admin_engine) as s:
        res3 = run_file_import_connector(
            manifest,
            source_dir=src,
            tenant_id=tenant,
            quarantine_unresolved=True,
            session=s,
            instance_dir=inst,
        )
        s.commit()

    recon3 = res3.report.reconciliation_receipt["db_reconciliation"]
    assert recon3["status"] == "duplicate_batch_skipped"
    assert recon3["reconciled"] is True
    assert recon3["variance_rows"] == 0


def test_wo38_zhoupu_cross_page_duplicate_masking_missing_detail_detected(
    tmp_path: Path,
) -> None:
    """舟谱 2 页声明 total=3，第 2 页重复 B 行使去重后仅 2 条：必须检出未核平。"""
    inst = tmp_path / "inst_zp"
    manifest = _configure(inst, "zhoupu-erp")
    src = tmp_path / "src_zp_overlap"

    def _rec(oid: str, amt: float) -> dict[str, Any]:
        return {
            "orderId": oid,
            "goodsId": "SKU-1",
            "goodsName": "合成青茶",
            "consumerId": "C1",
            "consumerName": "店甲",
            "submitTime": "2026-10-05 10:00:00",
            "orderState": "财务确认",
            "financeSalesBaseQuantity": 1,
            "baseSalesPrice": amt,
            "financeSalesAmount": amt,
        }

    _write_json(
        src / "销售明细查询_第1页.json",
        {"current": 1, "total": 3, "records": [_rec("SIM-A", 20.0), _rec("SIM-B", 10.0)]},
    )
    _write_json(
        src / "销售明细查询_第2页.json",
        {"current": 2, "total": 3, "records": [_rec("SIM-B", 10.0)]},
    )

    res = run_file_import_connector(
        manifest,
        source_dir=src,
        tenant_id=f"t-wo38-ov-{tmp_path.name}",
        dry_run=True,
        instance_dir=inst,
    )
    assert res.report.allows_business_conclusions()
    st = res.report.reconciliation_receipt["source_totals"]
    assert st["integrity_status"] == "incomplete_coverage"
    gaps = res.report.reconciliation_receipt["coverage_and_gaps"]
    assert gaps["missing_pages"] == []
    assert gaps["page_count_reconciled"] == "missing"
    assert "跨页重叠" in str(gaps["pagination_note"])
    assert any("跨页重叠" in w for w in res.report.warnings)
