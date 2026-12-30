"""舟谱补证清单。只用合成标准包，禁止打开数据库会话。"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pytest

from shangmao import cli
from shangmao.db import session

SALE = {
    "order_id": "secret-order",
    "order_date": "2026-11-16",
    "store_id": "secret-store",
    "store_name": "合成门店",
    "sku_id": "secret-sku",
    "sku_name": "合成商品",
    "quantity": "10",
    "unit_basis": "瓶",
    "amount": "87654.30",
    "source_system": "zhoupu",
    "source_table": "toliman_report_sales_detail",
}


def _write_sales(path: Path, rows: list[dict[str, str]]) -> None:
    with (path / "sales.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=sorted({k for row in rows for k in row}))
        writer.writeheader()
        writer.writerows(rows)


@pytest.fixture
def invoke(monkeypatch, capsys, tmp_path):
    def no_session():
        pytest.fail("预检不得打开 owner_session")

    monkeypatch.setattr(session, "owner_session", no_session)

    def run(output: Path, *, system="zhoupu", flags=("--dry-run", "--json")):
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "smb",
                "fetch",
                "import-bundle",
                system,
                "--dir",
                str(tmp_path),
                "--tenant",
                "secret-tenant",
                "--evidence-out",
                str(output),
                *flags,
            ],
        )
        try:
            code = cli.main()
        except SystemExit as exc:
            code = exc.code
        captured = capsys.readouterr()
        text = captured.out + captured.err
        content = output.read_text(encoding="utf-8") if output.is_file() else ""
        for item in ("secret-", "合成门店", "合成商品", "87654", "toliman_report", str(tmp_path)):
            assert item not in text + content
        assert "groups" not in text
        assert "batch_hash" not in text
        return code, text

    return run


def test_blocked_group_counts_and_locations(tmp_path, invoke):
    rows = []
    for i in range(73):
        row = dict(SALE, order_id=f"secret-order-{i}")
        rows.extend([row, row])
        if i < 15:
            rows.extend([dict(row, sku_id="secret-other")] * 3)
    _write_sales(tmp_path, rows)
    output = tmp_path / "evidence.json"
    code, text = invoke(output)
    assert code == 2
    assert json.loads(text)["ok"] is False
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["status"] == "blocked"
    assert len(report["batch_hash"]) == 64
    assert report["line_numbers"]["sales_order_lines"] == {"explicit": 0, "file_ordinal": 191}
    assert report["cost_evidence"] == {"missing_cost": 191}
    assert report["pending_cost_rows"] == 191
    (conflict,) = report["conflicts"]
    assert conflict["table"] == "sales_order_lines"
    assert conflict["reason"] == "missing_source_line"
    assert conflict["documents"] == 73
    assert conflict["rows"] == 191
    assert len(conflict["groups"]) == 88
    assert conflict["groups"][:2] == [[1, 2], [3, 4, 5]]
    assert sorted(i for group in conflict["groups"] for i in group) == list(range(1, 192))
    assert "不可当作来源行号" in report["instructions"]

    # 报告不能被当作放行凭据，重复试导结果与批次摘要不变。
    output.write_text('{"status":"passed"}', encoding="utf-8")
    again = tmp_path / "again.json"
    assert invoke(again, flags=("--dry-run",))[0] == 2
    assert json.loads(again.read_text(encoding="utf-8")) == report
    assert (tmp_path / "sales.csv").is_file()


def test_three_identical_lines_cannot_be_released_by_reordering(tmp_path, invoke):
    single = dict(SALE, line_no="1", sku_id="secret-distinct")
    for i in (0, 1):
        rows = [SALE] * 3
        if i:
            rows.insert(0, single)
        _write_sales(tmp_path, rows)
        output = tmp_path / f"check-{i}.json"
        assert invoke(output)[0] == 2
        report = json.loads(output.read_text(encoding="utf-8"))
        (conflict,) = report["conflicts"]
        assert conflict["groups"] == [[1 + i, 2 + i, 3 + i]]
        assert conflict["documents"] == 1
        assert conflict["rows"] == 3


def test_refund_reference_counts_only(tmp_path, invoke):
    inline = dict(SALE, return_quantity="2", return_amount="20")
    refund = dict(
        SALE,
        order_id="secret-refund",
        quantity="-1",
        amount="-20",
        line_no="secret-ref-line",
        order_doc_no="secret-origin",
    )
    linked = dict(refund, line_no="secret-ref-other", order_line_no="secret-origin-line")
    _write_sales(tmp_path, [inline, refund, linked])
    output = tmp_path / "evidence.json"
    assert invoke(output, system="舟谱")[0] == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["return_references"] == {"missing_order_line": 1, "provided": 1, "same_row": 1}
    assert report["line_numbers"]["return_lines"] == {"explicit": 2, "file_ordinal": 1}


def test_conflicting_sales_and_return_lines(tmp_path, invoke):
    sale = dict(SALE, line_no="secret-line")
    refund = dict(SALE, order_id="secret-refund", quantity="-1", amount="-20")
    _write_sales(tmp_path, [sale, refund, sale, refund])
    output = tmp_path / "evidence.json"
    assert invoke(output)[0] == 2
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["line_numbers"]["return_lines"] == {"explicit": 0, "file_ordinal": 2}
    assert report["return_references"] == {"missing_order": 2}
    assert [(c["table"], c["reason"], c["groups"]) for c in report["conflicts"]] == [
        ("sales_order_lines", "duplicate_source_line", [[1, 3]]),
        ("return_lines", "missing_source_line", [[2, 4]]),
    ]


def test_partial_cost_is_not_a_line_blocker(tmp_path, invoke):
    sale = dict(
        SALE,
        line_no="01",
        cost_amount="60",
        data_confidence="financeCostAmount",
        source_base_qty="10",
        source_base_unit="瓶",
        source_cost_amount="60",
    )
    _write_sales(tmp_path, [sale, dict(sale, line_no="1", data_confidence="secret-flag")])
    output = tmp_path / "evidence.json"
    code, text = invoke(output)
    assert code == 0
    assert json.loads(text)["ok"] is True
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["status"] == "passed"
    assert not report["conflicts"]
    assert report["line_numbers"]["sales_order_lines"] == {"explicit": 2, "file_ordinal": 0}
    assert report["cost_evidence"] == {"financeCostAmount": 1, "unknown_source": 1}
    assert report["pending_cost_rows"] == 1
    original = output.read_bytes()
    code, text = invoke(output)
    assert code == 2
    assert "已存在" in text
    assert output.read_bytes() == original


def test_report_does_not_echo_contract_error(tmp_path, invoke):
    _write_sales(tmp_path, [SALE])
    (tmp_path / "summary.json").write_text(
        json.dumps({"contract_status": "blocked", "blocking_errors": ["secret-diagnostic"]})
    )
    output = tmp_path / "evidence.json"
    assert invoke(output)[0] == 2
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["status"] == "blocked"
    assert report["reason"] == "invalid_bundle"


@pytest.mark.parametrize(
    ("system", "flags", "filename"),
    [
        ("qince", ("--dry-run",), "evidence.json"),
        ("zhoupu", (), "evidence.json"),
        ("zhoupu", ("--dry-run", "--allow-blocked"), "evidence.json"),
        ("zhoupu", ("--dry-run", "--allow-confirmed-update"), "evidence.json"),
        ("zhoupu", ("--dry-run",), "summary.json"),
        ("zhoupu", ("--dry-run",), "inventory.csv"),
        ("zhoupu", ("--dry-run",), "reports/sales_contract_check.json"),
    ],
)
def test_evidence_only_for_readonly_zhoupu(tmp_path, invoke, system, flags, filename):
    _write_sales(tmp_path, [SALE])
    (tmp_path / "reports").mkdir()
    output = tmp_path / filename
    code, text = invoke(output, system=system, flags=flags)
    assert code == 2
    assert "--evidence-out" in text
    assert not output.exists()
