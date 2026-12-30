"""WO-41 端到端测试：单头挂起零未解释差额、超额分页拦截写库、舟谱三态退货签收与零假值防护。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text

from shangmao.api.cockpit_auth import ViewerContext
from shangmao.api.cockpit_queries import CockpitFilters, query_overview
from shangmao.connectors.adapters import render_finance_signoff_markdown
from shangmao.connectors.runner import run_file_import_connector

pytestmark = pytest.mark.e2e


def _configure(inst: Path, connector_id: str, account: str = "WO41测试账套") -> Path:
    subprocess.run(
        [
            sys.executable,
            "-m",
            "shangmao.cli",
            "--config-dir",
            str(inst),
            "connectors",
            "configure",
            connector_id,
            "--account",
            account,
            "--verify-unit",
            "WO41回归测试",
        ],
        check=True,
    )
    return inst / "connectors" / connector_id / "manifest.yaml"


def test_wo41_unknown_customer_quarantine_header_and_line_zero_unexplained(
    seed, tmp_path: Path
) -> None:
    """未知客户同时挂起 1 张单头与 1 条明细：首导与复导 unexplained_variance_rows 均为 0。"""
    t = seed.tenant_id
    inst = tmp_path / "inst_q"
    manifest = _configure(inst, "generic-l1-erp")
    src = tmp_path / "src_q"
    src.mkdir()
    (src / "customers.csv").write_text(
        "客户编码,名称,客户类型\nC-1,终端甲,terminal\n", encoding="utf-8"
    )
    (src / "products.csv").write_text(
        "商品编码,名称,品类\n000088,青茶,饮品\n", encoding="utf-8"
    )
    (src / "warehouses.csv").write_text("名称,仓库类型\n主仓,main\n", encoding="utf-8")
    (src / "sales_orders.csv").write_text(
        "单据号,业务日期,客户名称,线路\nSO-UNK-1,2026-10-12,未知新店,城东线\n",
        encoding="utf-8",
    )
    (src / "sales_order_lines.csv").write_text(
        "单据号,行号,商品编码,交易单位,交易数量,成交单价,基础单位,基础数量\n"
        "SO-UNK-1,1,000088,瓶,2,15.00,瓶,2\n",
        encoding="utf-8",
    )
    (src / "inventory_snapshots.csv").write_text(
        "快照日期,仓库名称,商品编码,现存数量\n2026-10-12,主仓,000088,10\n",
        encoding="utf-8",
    )

    with seed.session() as s:
        r1 = run_file_import_connector(
            manifest,
            source_dir=src,
            tenant_id=t,
            quarantine_unresolved=True,
            session=s,
            instance_dir=inst,
        )
        s.commit()
    rec1 = r1.report.reconciliation_receipt["db_reconciliation"]
    assert rec1["status"] == "quarantine_pending"
    assert rec1["variance_rows"] == 2
    assert rec1["unexplained_variance_rows"] == 0
    assert rec1["header_reconciliation"]["quarantined_total"] == 1
    md1 = render_finance_signoff_markdown(r1.report.to_dict())
    assert "未核平（含 2 行待核挂起未进入正式表" in md1

    with seed.session() as s:
        r2 = run_file_import_connector(
            manifest,
            source_dir=src,
            tenant_id=t,
            quarantine_unresolved=True,
            session=s,
            instance_dir=inst,
        )
        s.commit()
    rec2 = r2.report.reconciliation_receipt["db_reconciliation"]
    assert rec2["status"] == "duplicate_batch_skipped_with_pending_quarantine"
    assert rec2["unexplained_variance_rows"] == 0


def test_wo41_zhoupu_excess_order_blocks_db_and_inline_return_signoff(
    seed, tmp_path: Path
) -> None:
    """舟谱超额单拒收不入库；明细自带 5 元销退在正式库与签收单均体现 5.00 元。"""
    t = seed.tenant_id
    inst = tmp_path / "inst_zp"
    manifest = _configure(inst, "zhoupu-erp")

    # 1. 超额 3 单对声明 2 单 -> 阻断、0 行入库
    src_exc = tmp_path / "zp_exc"
    src_exc.mkdir()
    (src_exc / "销售明细查询_第1页.json").write_text(
        json.dumps(
            {
                "current": 1,
                "total": 2,
                "records": [
                    {
                        "orderId": f"ZP-E-{i}",
                        "goodsId": "0007",
                        "goodsName": "青茶",
                        "consumerName": "甲店",
                        "submitTime": "2026-10-10 09:00:00",
                        "financeSalesBaseQuantity": 1,
                        "baseSalesPrice": 15,
                        "financeSalesAmount": 15,
                        "lineNo": "1",
                    }
                    for i in (1, 2, 3)
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with seed.session() as s:
        r_exc = run_file_import_connector(
            manifest,
            source_dir=src_exc,
            tenant_id=t,
            quarantine_unresolved=True,
            session=s,
            instance_dir=inst,
        )
        cnt = s.execute(
            text("SELECT COUNT(*) FROM std_sales_orders WHERE tenant_id = :t"), {"t": t}
        ).scalar()
    assert r_exc.report.contract_status == "blocked"
    assert int(cnt or 0) == 0
    md_exc = render_finance_signoff_markdown(r_exc.report.to_dict())
    assert "已阻断" in md_exc
    assert "已核平" not in md_exc

    # 2. 明细自带 5 元销退 -> 数据库 500 分 + 签收单 5.00
    src_ok = tmp_path / "zp_ok"
    src_ok.mkdir()
    (src_ok / "销售明细查询_第1页.json").write_text(
        json.dumps(
            {
                "current": 1,
                "total": 1,
                "records": [
                    {
                        "orderId": "ZP-5",
                        "goodsId": "0007",
                        "goodsName": "青茶",
                        "consumerName": "甲店",
                        "submitTime": "2026-10-10 09:00:00",
                        "financeSalesBaseQuantity": 3,
                        "baseSalesPrice": 10,
                        "financeSalesAmount": 30,
                        "financeReturnBaseQuantity": 1,
                        "financeReturnAmount": 5,
                        "lineNo": "1",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with seed.session() as s:
        r_ok = run_file_import_connector(
            manifest,
            source_dir=src_ok,
            tenant_id=t,
            quarantine_unresolved=True,
            session=s,
            instance_dir=inst,
        )
        s.commit()
    assert r_ok.report.contract_status == "passed"
    assert (
        r_ok.report.reconciliation_receipt["source_totals"]["control_return_amount_yuan"] == "5.00"
    )
    with seed.session() as s:
        ret_cents = s.execute(
            text(
                "SELECT SUM(trade_qty * trade_unit_price_cents)"
                " FROM std_return_lines WHERE tenant_id = :t"
            ),
            {"t": t},
        ).scalar()
        assert int(ret_cents or 0) == 500
    md_ok = render_finance_signoff_markdown(r_ok.report.to_dict())
    assert "退货 `5.00`" in md_ok
    assert "已核平" in md_ok


def test_wo41_partial_scope_raw_inventory_non_numeric_and_missing_safe(seed, as_role) -> None:
    """最小单表无仓名库存原始行缺列或非数字不报 500，也不伪造 0.0。"""
    t = seed.tenant_id
    with seed.session() as s, s.begin():
        bid = int(
            s.execute(
                text(
                    "INSERT INTO sync_batches"
                    " (tenant_id, data_cutoff_at, exporter_name, batch_hash)"
                    " VALUES (:t, now(), 'zhoupu-erp', :h) RETURNING batch_id"
                ),
                {"t": t, "h": f"wo41-raw-{t}"},
            ).scalar()
        )
        s.execute(
            text(
                "INSERT INTO raw_documents (tenant_id, batch_id, doc_type, payload)"
                " VALUES (:t, :b, 'zhoupu_inventory_raw', CAST(:p AS jsonb))"
            ),
            {
                "t": t,
                "b": bid,
                "p": json.dumps(
                    {
                        "商品编码": "0009",
                        "商品名称": "合成库存品",
                        "实物库存": "暂无",
                        "占用库存": "",
                    },
                    ensure_ascii=False,
                ),
            },
        )

    f = CockpitFilters(period_start="2026-10-01", period_end="2026-11-01", as_of_date="2026-10-20")
    viewer = ViewerContext(tenant_id=t, user_id="boss-1", role="boss", is_demo=False)
    with as_role(t, "boss-1", "boss") as s:
        env = query_overview(s, viewer, f)
        assert env.data["mode"] == "partial_scope"
        item = env.data["stock_items"][0]
        assert item["on_hand"] is None
        assert item["allocated"] is None
        assert item["available"] is None
