"""双汇仅接收脱敏经营预检包。合成数据不依赖采集端或用户配置。"""

from __future__ import annotations

import csv
import hashlib
import json
import sys

import pytest

from shangmao import cli, instance_env
from shangmao.connectors import auto_fetch
from shangmao.db import session
from shangmao.ingest import tabular_importer

HEADER = [
    "order_id",
    "line_no",
    "order_date",
    "order_status",
    "store_id",
    "store_name",
    "sku_id",
    "sku_name",
    "brand",
    "unit_basis",
    "quantity",
    "amount",
    "cost_amount",
    "gross_profit",
    "data_confidence",
    "return_source",
    "source_bill_type",
    "source_red",
    "source_reversed",
    "source_gift",
    "source_item_qty",
]


def line(tag, qty, amount, cost, gross, *, back=False):
    return dict(
        zip(
            HEADER,
            [
                "B-" + tag * 24,
                "1",
                "2024-02-29",
                "confirmed",
                "C-" + "a" * 24,
                "C-" + "a" * 24,
                "P-" + "b" * 24,
                "P-" + "b" * 24,
                "G-" + "c" * 24,
                "瓶",
                str(qty),
                str(amount),
                str(cost),
                str(gross),
                "erp_verified",
                "erp_sales_flow_report",
                "销售退货单" if back else "销售出库单",
                "N",
                "否",
                "是" if amount == 0 else "否",
                str(1 if qty > 0 else -1),
            ],
            strict=True,
        )
    )


@pytest.fixture
def pack(tmp_path):
    folder = tmp_path / "2024-02"
    folder.mkdir()
    rows = [
        line("1", 12, "100.01", "60.02", "39.99"),
        line("2", 12, 0, 3, -3),
        line("3", -6, -10, -6, -4, back=True),
        line("4", -2, 0, -1, 1, back=True),
        line("5", 1, 2, 0, 2),
    ]
    note = {
        "source": "shys",
        "scope": "sales_only",
        "effective_only": True,
        "source_rows": 7,
        "name_review_rows": 1,
        "period": "2024-02",
        "rows": 5,
        "warnings": ["不可回显的备注"],
        "schema": "shys-effective-v1",
        "control_cents": {
            "outbound": 10201,
            "returned": 1000,
            "net_sales": 9201,
            "line_cost": 5602,
            "line_gross": 3599,
        },
    }

    def write():
        p = folder / "sales.csv"
        with p.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=HEADER)
            w.writeheader()
            w.writerows(rows)
        note["sales_sha256"] = hashlib.sha256(p.read_bytes()).hexdigest()
        raw = json.dumps(note, ensure_ascii=False).encode()
        (folder / "summary.json").write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()[:24]

    return folder, rows, note, write


@pytest.fixture
def invoke(monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("离线检查不得加载实例、抓取、连库、正式写入或发起网络连接")

    monkeypatch.setattr(instance_env, "should_autoload_runtime_env", lambda: True)
    monkeypatch.setattr(instance_env, "load_instance_runtime_env", forbidden)
    monkeypatch.setattr(session, "owner_session", forbidden)
    monkeypatch.setattr(auto_fetch, "import_existing_bundle", forbidden)
    monkeypatch.setattr(auto_fetch, "run_auto_fetch", forbidden)
    monkeypatch.setattr(tabular_importer, "import_package", forbidden)
    monkeypatch.setattr("socket.socket.connect", forbidden)

    def run(folder, *opts, system="shys", raw=False):
        cmd = ["smb", "fetch", "import-bundle", system, "--dir", str(folder), *opts]
        monkeypatch.setattr(sys, "argv", cmd if raw else [*cmd, "--json"])
        try:
            rc = cli.main()
        except SystemExit as exc:
            rc = exc.code
        cp = capsys.readouterr()
        for secret in ("不可回显", "secret-", "a" * 24, "B-" + "1" * 24, str(folder), "Traceback"):
            assert secret not in cp.out + cp.err
        if raw:
            return rc, cp.out + cp.err
        result = json.loads(cp.out)
        assert not cp.err
        assert result["ok"] is (rc == 0)
        assert not result["release"]
        assert not result["database_written"]
        assert result["final_profit"] is None
        assert result["confirmed_support"] is None
        assert result["bank_receipts"] is None
        if rc:
            assert result["trial_cents"] is None
        return rc, result

    return run


def test_precheck_then_isolated_trial_and_repeat(pack, invoke, monkeypatch):
    directory, _, __, write = pack
    code = write()
    before = {f.name: f.read_bytes() for f in directory.iterdir()}
    original = tabular_importer.precheck_package
    calls = []

    def check(pkg, **kwargs):
        assert not kwargs.get("session")
        assert pkg.tenant_id == "shys-trial"
        calls.append(len(pkg.tables["return_lines"]))
        original(pkg, **kwargs)

    monkeypatch.setattr(tabular_importer, "precheck_package", check)
    rc, first = invoke(directory, "--dry-run")
    assert rc == 0
    assert first["stage"] == "precheck"
    assert first["trial_cents"] is None
    assert code not in json.dumps(first)
    assert (first["source_rows"], first["rows"], first["name_review_rows"]) == (7, 5, 1)
    args = ["--dry-run", "--trial-code", code]
    rc, trial = invoke(directory, *args, system="双汇云商")
    assert rc == 0
    assert trial["stage"] == "isolated_trial"
    assert trial["trial_cents"] == {
        "outbound": 10201,
        "returned": 1000,
        "net_sales": 9201,
        "line_cost": 5602,
        "line_gross": 3599,
    }
    assert trial["paid_zero_cost_rows"] == 1
    assert trial["unlinked_returns"] == 2
    assert trial["gift_rows"] == 2
    assert trial["period"] == "2024-02"
    assert invoke(directory, *args) == (0, trial)
    assert calls == [2, 2, 2]
    rc, msg = invoke(directory, *args, system="双汇", raw=True)
    assert rc == 0
    assert "92.01" in msg
    assert "35.99" in msg
    assert "未写库" in msg
    assert "待核" in msg
    assert {f.name: f.read_bytes() for f in directory.iterdir()} == before


@pytest.mark.parametrize(
    "opts",
    [
        [],
        ["--allow-blocked"],
        ["--dry-run", "--allow-blocked"],
        ["--dry-run", "--allow-confirmed-update"],
        ["--dry-run", "--evidence-out", "secret-out"],
        ["--dry-run", "--tenant", "secret-tenant"],
        ["--dry-run", "--trial-code", ""],
        ["--trial-code", "1" * 24],
        ["--dry-run", "--trial-code", "a" * 24],
    ],
)
def test_closed_by_default(pack, invoke, opts):
    directory, _, __, write = pack
    write()
    assert invoke(directory, *opts)[0] == 2
    with pytest.raises(ValueError, match=r"未识别的 ERP 系统"):
        auto_fetch.resolve_fetcher_spec("shys")


def test_no_trial_on_other_erp(pack, invoke):
    folder, _, __, write = pack
    rc, msg = invoke(folder, "--dry-run", "--trial-code", write(), system="zhoupu", raw=True)
    assert rc == 2
    assert "双汇" in msg


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("effective_only", False),
        ("effective_only", 1),
        ("source", "zhoupu"),
        ("scope", "all"),
        ("rows", 4),
        ("source_rows", 6),
        ("source_rows", 4),
        ("name_review_rows", 6),
        ("period", "2024-03"),
        ("schema", "old"),
        ("contract_status", "blocked"),
        ("control_cents", {}),
        ("blocking_errors", ["secret-error"]),
    ],
)
def test_malformed_or_wrong_scope_rejected(pack, invoke, field, value):
    directory, _, note, write = pack
    note[field] = value
    assert invoke(directory, "--dry-run", "--trial-code", write())[0] == 2


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source_red", "Y"),
        ("source_reversed", "是"),
        ("source_bill_type", "销售退货单"),
        ("source_gift", "是"),
        ("quantity", "0"),
        ("quantity", "NaN"),
        ("source_item_qty", "-1"),
        ("order_status", "cancelled"),
        ("order_date", "2024-01-31"),
        ("order_date", "2024-02-30"),
        ("amount", "100.011"),
        ("cost_amount", ""),
        ("gross_profit", "40"),
        ("line_no", "2"),
        ("store_name", "secret-store"),
        ("sku_id", "secret-product"),
        ("brand", "secret-brand"),
        ("data_confidence", "unknown"),
        ("return_source", "unknown"),
    ],
)
def test_invalid_lines_rejected_even_with_new_digest(pack, invoke, field, value):
    directory, rows, _, write = pack
    rows[0][field] = value
    assert invoke(directory, "--dry-run", "--trial-code", write())[0] == 2


def test_cross_bundle_extra_file_duplicate_and_changes(pack, invoke):
    directory, rows, note, write = pack
    prior = write()
    for row in rows:
        row["store_id"] = row["store_name"] = "C-" + "f" * 24
    current = write()
    assert current != prior
    assert invoke(directory, "--dry-run", "--trial-code", prior)[0] == 2
    p = directory / "sales.csv"
    p.write_bytes(p.read_bytes().replace(b",12,", b",11,", 1))
    assert invoke(directory, "--dry-run")[0] == 2
    rows[1]["order_id"] = rows[0]["order_id"]
    assert invoke(directory, "--dry-run", "--trial-code", write())[0] == 2
    rows[1]["order_id"] = "B-" + "2" * 24
    note["control_cents"]["net_sales"] += 1
    assert invoke(directory, "--dry-run", "--trial-code", write())[0] == 2
    note["control_cents"]["net_sales"] -= 1
    (directory / "inventory.csv").write_text("secret-raw")
    assert invoke(directory, "--dry-run", "--trial-code", write())[0] == 2


def test_standard_rejection_redacted_and_input_untouched(pack, invoke, monkeypatch):
    folder, _, __, write = pack

    def fail(*args, **kwargs):
        raise tabular_importer.ImportRejected("secret-store")

    monkeypatch.setattr(tabular_importer, "precheck_package", fail)
    assert invoke(folder, "--dry-run", "--trial-code", write())[0] == 2


def test_wrong_source_file_and_symlink(pack, invoke, tmp_path):
    directory, _, __, write = pack
    write()
    p = directory / "summary.json"
    p.write_text("secret-malformed")
    assert invoke(directory, "--dry-run")[0] == 2
    write()
    target = tmp_path / "moved"
    p.rename(target)
    try:
        p.symlink_to(target)
    except OSError:
        return
    assert invoke(directory, "--dry-run")[0] == 2
