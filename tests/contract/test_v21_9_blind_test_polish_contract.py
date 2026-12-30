"""V2.1.9 契约测试：服务端 302 跳登录、留痕表严格幂等、顶栏/逐页状态一致与跨目录迁移。"""

from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import sys
import warnings
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import yaml
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.api.app import create_app
from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters, query_bootstrap
from shangmao.api.cockpit_queries_l23 import (
    query_expenses_roi,
    query_finance,
    query_fulfillment,
    query_procurement,
)
from shangmao.auth.service import create_user_account
from shangmao.connectors.adapters import load_tabular_with_meta, write_connector_confirmation
from shangmao.connectors.adapters.zhoupu import load_zhoupu_package
from shangmao.connectors.manifest import load_manifest
from shangmao.connectors.runner import run_file_import_connector
from shangmao.db.migrations import build_alembic_config, get_head_revision
from shangmao.db.session import rls_session
from shangmao.ingest.source_reader import file_rows

pytestmark = pytest.mark.contract
REPO_ROOT = Path(__file__).resolve().parents[2]


def _write_csv(path: Path, rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows(rows)


def _zhoupu_manifest_path() -> Path:
    return REPO_ROOT / "configs" / "connectors" / "zhoupu-erp" / "manifest.yaml"


def test_v219_server_side_302_redirect_when_auth_initialized(
    admin_engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已建本地账号后，未登录访问 /cockpit、/v2、/m、/cockpit/m 返回真正服务端 302 跳转。"""
    tid = f"t_v219_auth_{uuid4().hex[:6]}"
    uname = f"boss_{uuid4().hex[:6]}"
    pw = "BlindPolish2026!"
    monkeypatch.setenv("SMB_DEMO_MODE", "1")
    with Session(admin_engine) as s:
        create_user_account(
            s,
            tenant_id=tid,
            username=uname,
            display_name="老板",
            role="boss",
            password=pw,
            created_by="test",
        )
        s.commit()

    app = create_app()
    try:
        with TestClient(app) as client:
            # 1) 未登录访问受保护壳页：直接 302 -> /login?next=...
            for path, expected_next in (
                ("/cockpit", "/cockpit"),
                ("/cockpit?tab=finance", "/cockpit%3Ftab%3Dfinance"),
                ("/v2", "/v2"),
                ("/m", "/m"),
                ("/cockpit/m", "/cockpit/m"),
            ):
                resp = client.get(path, follow_redirects=False)
                assert resp.status_code == 302, f"{path} 预期 302，实得 {resp.status_code}"
                assert resp.headers["location"] == f"/login?next={expected_next}"
                assert "no-store" in resp.headers.get("cache-control", "")

            # 2) Demo 显式放行（?demo=1 且 SMB_DEMO_MODE=1）不跳转
            r_demo = client.get("/cockpit?demo=1", follow_redirects=False)
            assert r_demo.status_code == 200

            # 3) 登录后原路访问返回 200
            r_login = client.post(
                "/api/auth/login",
                json={"tenant_id": tid, "username": uname, "password": pw, "next_url": "/cockpit"},
                headers={"X-SMB-CSRF": "1"},
            )
            assert r_login.status_code == 200, r_login.text
            for path in ("/cockpit", "/v2", "/m"):
                r_ok = client.get(path, follow_redirects=False)
                assert r_ok.status_code == 200, f"登录后 {path} 应返回 200"
    finally:
        with Session(admin_engine) as s:
            s.execute(text("DELETE FROM sys_users WHERE tenant_id = :t"), {"t": tid})
            s.commit()


def test_v219_duplicate_reimport_strict_raw_documents_idempotency_and_top_level_json(
    admin_engine: Any, tmp_path: Path
) -> None:
    """原样复导时 raw_documents 零增行；--dry-run --json 顶层透出契约状态与阻断列表。"""
    tid = f"t_v219_idem_{uuid4().hex[:6]}"
    inst_dir = tmp_path / "inst_idem"
    inst_dir.mkdir()
    conn_dir = inst_dir / "zhoupu-erp"
    shutil.copytree(_zhoupu_manifest_path().parent, conn_dir)
    manifest_copy = conn_dir / "manifest.yaml"
    manifest_raw = yaml.safe_load(manifest_copy.read_text(encoding="utf-8"))
    for out in manifest_raw.get("outputs", []):
        if out.get("amount_unit") is not None:
            out["amount_unit_verified"] = True
            out["amount_unit_evidence"] = "v2.1.9 合成测试确认人民币元口径"
    manifest_copy.write_text(
        yaml.safe_dump(manifest_raw, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    write_connector_confirmation(
        inst_dir,
        "zhoupu-erp",
        {"amount_unit_verified": True, "amount_unit_evidence": "v2.1.9 合成测试确认人民币元口径"},
    )
    src_dir = tmp_path / "zp_idem"
    src_dir.mkdir()
    _write_csv(
        src_dir / "品牌销售明细_202611.csv",
        [
            [
                "商品名称",
                "类别",
                "条码",
                "客户名称",
                "仓库",
                "结算数量",
                "结算价",
                "结算金额",
                "订单编号",
                "结算单编号",
                "订单时间",
                "结算时间",
                "业务属性",
            ],
            [
                "测试豆奶500ml",
                "饮品",
                "690000000219",
                "城西副食",
                "总仓",
                "2",
                "50.00",
                "100.00",
                "XD2611100001",
                "XSJS2611100001",
                "2026-11-10 09:00:00",
                "2026-11-10 10:00:00",
                "常规销售",
            ],
        ],
    )

    manifest_path = manifest_copy
    dry = run_file_import_connector(
        manifest_path,
        source_dir=src_dir,
        tenant_id=tid,
        dry_run=True,
        session=None,
        instance_dir=inst_dir,
    )
    dry_dict = dry.to_dict()
    assert dry_dict["contract_status"] == dry.report.contract_status
    assert dry_dict["blocking_errors"] == []
    assert isinstance(dry_dict["warnings"], list)
    assert "contract_report" in dry_dict

    with Session(admin_engine) as s:
        res1 = run_file_import_connector(
            manifest_path,
            source_dir=src_dir,
            tenant_id=tid,
            dry_run=False,
            session=s,
            instance_dir=inst_dir,
        )
        assert res1.import_summary is not None
        assert res1.import_summary.skipped_as_duplicate is False
        s.commit()

        raw_cnt_1 = int(
            s.execute(
                text("SELECT COUNT(*) FROM raw_documents WHERE tenant_id = :t"), {"t": tid}
            ).scalar_one()
        )
        assert raw_cnt_1 >= 1

        res2 = run_file_import_connector(
            manifest_path,
            source_dir=src_dir,
            tenant_id=tid,
            dry_run=False,
            session=s,
            instance_dir=inst_dir,
        )
        assert res2.import_summary is not None
        assert res2.import_summary.skipped_as_duplicate is True
        assert (
            res2.report.reconciliation_receipt["db_reconciliation"]["skipped_as_duplicate"] is True
        )
        s.commit()

        raw_cnt_2 = int(
            s.execute(
                text("SELECT COUNT(*) FROM raw_documents WHERE tenant_id = :t"), {"t": tid}
            ).scalar_one()
        )
        assert raw_cnt_2 == raw_cnt_1, (
            f"复导不应增加 raw_documents 行数: {raw_cnt_1} -> {raw_cnt_2}"
        )


def test_v219_bootstrap_tabs_match_page_availability_status(
    admin_engine: Any, app_engine: Any, tmp_path: Path
) -> None:
    """bootstrap.tabs 各视角状态与逐页接口 availability.status 保持完全一致。"""
    tid = f"t_v219_tab_{uuid4().hex[:6]}"
    d = tmp_path / "zp_tabs"
    d.mkdir()
    _write_csv(
        d / "品牌销售明细_202611.csv",
        [
            [
                "商品名称",
                "类别",
                "条码",
                "客户名称",
                "仓库",
                "结算数量",
                "结算价",
                "结算金额",
                "订单编号",
                "结算单编号",
                "订单时间",
                "结算时间",
                "业务属性",
            ],
            [
                "测试汤圆",
                "速冻",
                "690000000220",
                "东关超市",
                "总仓",
                "3",
                "60.00",
                "180.00",
                "XD2611120001",
                "XSJS2611120001",
                "2026-11-12 09:00:00",
                "2026-11-12 10:00:00",
                "常规销售",
            ],
        ],
    )
    _write_csv(
        d / "应收款汇总表_202611.csv",
        [
            ["客户名称", "期末余额"],
            ["东关超市", "180.00"],
        ],
    )
    _write_csv(
        d / "盈亏汇总表_202611.csv",
        [
            ["盈亏汇总表"],
            ["统计时间：2026-11-01 ~ 2026-11-30", "仓库：全部"],
            ["商品名称", "条形码", "盈亏类型", "盈亏数量（小）", "盈亏金额"],
            ["测试汤圆", "690000000220", "盘盈", "2", "120.00"],
        ],
    )
    _write_csv(
        d / "费用单汇总表_202611.csv",
        [
            ["费用单汇总表"],
            ["统计时间：2026-11-01 ~ 2026-11-30"],
            ["单据类型", "费用类别", "费用金额(元)"],
            ["客户费用单", "搬运费", "25.00"],
        ],
    )

    manifest = load_manifest(_zhoupu_manifest_path())
    loaded = load_zhoupu_package(d, tenant_id=tid, manifest=manifest)
    assert loaded.package is not None
    with Session(admin_engine) as s:
        from shangmao.ingest.tabular_importer import import_package

        import_package(s, loaded.package)
        s.commit()

    viewer = ViewerContext(tenant_id=tid, user_id="boss", role="boss", is_demo=False)
    filters = CockpitFilters(
        period_start="2026-11-01",
        period_end="2026-12-01",
        as_of_date="2026-11-30",
        dim_key=None,
        dim_node=None,
        dimension_as_of="event_date",
        warehouse=None,
        sku=None,
        category=None,
    )
    with rls_session(tid, "boss", "boss", engine=app_engine) as session:
        boot = query_bootstrap(session, viewer)
        boot_status = {tb.id: tb.status for tb in boot.tabs}
        fin = query_finance(session, viewer, filters)
        proc = query_procurement(session, viewer, filters)
        ful = query_fulfillment(session, viewer, filters)
        exp = query_expenses_roi(session, viewer, filters)

    assert boot_status["finance"] == fin.availability.status == "partial"
    assert boot_status["procurement"] == proc.availability.status
    assert boot_status["fulfillment"] == ful.availability.status
    assert boot_status["expenses-roi"] == exp.availability.status


def test_v219_cwd_independent_migrations_users_list_default_and_openpyxl_quiet(
    admin_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """跨目录定位 alembic、smb users list 省 --tenant 与 openpyxl 无默认样式静默降噪。"""
    # 1) 切到仓库外目录也能正确定位 alembic.ini 与头版本
    outside = tmp_path / "outside_cwd"
    outside.mkdir()
    monkeypatch.chdir(outside)
    cfg = build_alembic_config()
    assert Path(str(cfg.get_main_option("script_location"))).is_dir()
    head = get_head_revision()
    assert head is not None
    assert len(head) >= 4

    # 2) 子进程在仓库外跑 smb db current --json 与 smb users list --json（不带 --tenant）
    tid = f"t_v219_cli_{uuid4().hex[:6]}"
    uname = f"boss_{uuid4().hex[:6]}"
    with Session(admin_engine) as s:
        s.execute(text("DELETE FROM sys_users"))
        create_user_account(
            s,
            tenant_id=tid,
            username=uname,
            display_name="CLI测试老板",
            role="boss",
            password="CliUsersTest2026!",
            created_by="test",
        )
        s.commit()

    env = dict(os.environ)
    try:
        db_cur = subprocess.run(
            [sys.executable, "-m", "shangmao.cli", "db", "current", "--json"],
            cwd=outside,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert db_cur.returncode == 0, db_cur.stderr
        db_info = json.loads(db_cur.stdout)
        assert db_info["up_to_date"] is True
        assert db_info["head"] == head

        u_list = subprocess.run(
            [sys.executable, "-m", "shangmao.cli", "users", "list", "--json"],
            cwd=outside,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert u_list.returncode == 0, u_list.stderr
        u_info = json.loads(u_list.stdout)
        assert u_info["tenant_id"] == tid
        assert [u["username"] for u in u_info["users"]] == [uname]
    finally:
        with Session(admin_engine) as s:
            s.execute(text("DELETE FROM sys_users WHERE tenant_id = :t"), {"t": tid})
            s.commit()

    # 3) openpyxl 无样式警告静默
    xlsx_path = tmp_path / "plain.xlsx"
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["单据号", "金额"])
    ws.append(["D1", "10.00"])
    wb.save(xlsx_path)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        rows = file_rows(xlsx_path, None)
        res = load_tabular_with_meta(
            xlsx_path,
            expected_header_sets=[("单据号", "金额")],
            file_role="测试表",
        )
    assert len(rows) == 2
    assert res.status == "ok"
    style_warns = [w for w in caught if "Workbook contains no default style" in str(w.message)]
    assert style_warns == []
