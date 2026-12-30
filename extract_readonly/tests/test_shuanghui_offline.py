"""经营包主程序离线契约。采集端独立，不加载啄客应用。"""

import hashlib
import json
import sys

from extract_readonly import shuanghui_demo as demo
from extract_readonly import shuanghui_reconcile as rec


def test_trial_reference_binds_the_accepted_account_and_month(tmp_path, monkeypatch, capsys):
    source = tmp_path / "raw"
    source.mkdir()
    demo.create(source)
    refs = []
    for n, scope in enumerate(["1" * 64, "1" * 64, "2" * 64]):
        data = rec.read_batches([source])
        for doc in data[demo.MONTH].values():
            doc["scope"] = scope
        out = tmp_path / f"case-{n}"
        with monkeypatch.context() as patch:
            patch.setattr(rec, "read_batches", lambda _folders, docs=data: docs)
            patch.setattr(
                sys, "argv", ["check", str(source), "--out", str(out), "--effective-previews"]
            )
            rec.main()
        directory = out / demo.MONTH
        raw = (directory / "summary.json").read_bytes()
        info = json.loads(raw)
        assert info["schema"] == "shys-effective-v1"
        assert info["control_cents"] == {
            "outbound": 10000,
            "returned": 1000,
            "net_sales": 9000,
            "line_cost": 5700,
            "line_gross": 3300,
        }
        assert (
            hashlib.sha256((directory / "sales.csv").read_bytes()).hexdigest()
            == info["sales_sha256"]
        )
        code = hashlib.sha256(raw).hexdigest()[:24]
        output = capsys.readouterr().out
        assert scope not in output
        assert scope.encode() not in raw
        assert f"{demo.MONTH} 本机试算码 --trial-code {code}" in output
        refs.append(code)
    assert refs[0] == refs[1] != refs[2]


def test_unfiltered_ledger_does_not_get_a_trial_reference(tmp_path, monkeypatch, capsys):
    source = tmp_path / "raw"
    source.mkdir()
    demo.create(source)
    out = tmp_path / "check"
    monkeypatch.setattr(
        sys, "argv", ["check", str(source), "--out", str(out), "--monthly-previews"]
    )
    rec.main()
    note = json.loads((out / demo.MONTH / "summary.json").read_bytes())
    assert "control_cents" not in note
    assert "sales_sha256" not in note
    assert "--trial-code" not in capsys.readouterr().out
