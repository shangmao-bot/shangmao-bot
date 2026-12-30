import importlib.util
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shangmao.api.app import create_app
from shangmao.ingest.source_reader import load_mapping, read_package
from shangmao.ingest.tabular_importer import import_package
from shangmao.instance import init_instance
from shangmao.reconcile.business_facts import (
    count_differences,
    net_shipped_base_qty,
    ordered_base_qty,
    settlement_evidence,
    shipped_base_qty,
    signed_base_qty,
)


@pytest.fixture(params=["csv", "xlsx"])
def business(request, seed, tmp_path):
    script = Path(__file__).resolve().parents[2] / "examples/make_demo_source.py"
    spec = importlib.util.spec_from_file_location("demo_exports", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = tmp_path / "exports"
    module.generate(source, request.param)
    mapping = load_mapping(source / "mapping.yaml")
    pkg, _ = read_package(source, mapping, seed.tenant_id, [])
    with seed.session() as s, s.begin():
        result = import_package(s, pkg)
        assert not result.skipped_as_duplicate
        # 第二批即使批次号变化也不能重复计费或累计库存。
        pkg.batch_hash += "-repeat"
        import_package(s, pkg)
    return seed.tenant_id


@pytest.mark.parametrize(
    ("metric", "expected"),
    [
        (ordered_base_qty, 100),
        (shipped_base_qty, 80),
        (signed_base_qty, 78),
        (net_shipped_base_qty, 75),
    ],
)
def test_fulfillment_fact(business, as_role, metric, expected):
    with as_role(business, "viewer", "boss") as s:
        assert metric(s, "0007") == expected


def test_two_local_pages_and_evidence(business, as_role, seed, tmp_path, monkeypatch):
    with as_role(business, "viewer", "boss") as s:
        (row,) = count_differences(s, "0007")
        assert (row["expected"], row["counted_qty"], row["difference"]) == (25, 24, -1)
        (settlement,) = settlement_evidence(s, "PAYOUT1")
        assert (settlement["settled"], settlement["fees"], settlement["bank"]) == (
            75000,
            3000,
            72000,
        )
        assert settlement["fee_docs"] == ["F1"]
        assert settlement["bank_docs"] == ["B1"]
    folder = tmp_path / "instance"
    init_instance(folder)
    monkeypatch.setenv("SMB_LOCAL_PASSWORD", "test-password")
    monkeypatch.setenv("SMB_LINK_SECRET", "synthetic-synthetic-32bytes-test-key")
    client = TestClient(
        create_app(config_dir=folder, local_identity=(business, "reader", "finance"))
    )
    auth = ("reader", "test-password")
    html = client.get("/?page=inventory&selector=0007", auth=auth).text
    assert "S1" in client.get("/?route=城东线", auth=auth).text
    assert "sales_order%3AS1" not in client.get("/?route=城西线", auth=auth).text
    assert "PR1" in html
    assert "T1" in html
    assert "库存差异" in html
    assert "PR1" not in client.get("/?page=inventory&selector=absent", auth=auth).text
    custom = folder / "pages/settlement.yaml"
    custom.write_text("title: 乙公司结算台账\nview: settlements\n")
    init_instance(folder)
    html = client.get("/?page=settlement&selector=PAYOUT1", auth=auth).text
    assert "乙公司结算台账" in html
    assert "72000" in html
    assert "缺成本商品 1 项" in html
    assert "未分配到商品" in html
    assert "F1" in html
    with seed.session() as s, s.begin():
        s.execute(text("DELETE FROM std_bank_receipts WHERE tenant_id=:t"), {"t": business})
    html = client.get("/?page=settlement&selector=PAYOUT1", auth=auth).text
    assert "72000" not in html
    assert "待核" in html
    assert "75000" in html
    assert "3000" in html


def test_rebate_applied_to_payable_only_once(seed):
    from shangmao.ingest.standard_package import StandardPackage

    row = {
        "doc_no": "credit",
        "line_no": "1",
        "business_date": "2026-01-02",
        "charge_type": "返利",
        "amount": "-12",
        "benefit_ref": "SUPPORT-1",
    }
    with seed.session() as s, s.begin():
        for doc in ["厂家确认", "抵货款"]:
            pkg = StandardPackage(
                seed.tenant_id,
                doc,
                "2026-01-02T18:00Z",
                "fixture",
                {"fee_items": [{**row, "doc_no": doc}]},
            )
            import_package(s, pkg)
        assert (
            s.scalar(
                text("SELECT SUM(amount_cents) FROM std_fee_items WHERE tenant_id=:t"),
                {"t": seed.tenant_id},
            )
            == -1200
        )
