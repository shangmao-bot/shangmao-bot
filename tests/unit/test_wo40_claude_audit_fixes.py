"""WO-40 单元测试：覆盖 Claude 终审 P1-1 / P1-4 / P2-7 与公开面守卫回归。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from shangmao.connectors.adapters.lakala import load_lakala_package
from shangmao.connectors.adapters.qince import load_qince_package
from shangmao.connectors.manifest import load_manifest

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_wo40_check_public_surface_flags_retired_client_name(tmp_path: Path) -> None:
    (tmp_path / "note.md").write_text("测试样例包含上海\u53cc\u9526记录\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "check_public_surface.py"), str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "note.md" in proc.stdout


def test_wo40_lakala_amount_only_refund_does_not_overdeduct(tmp_path: Path) -> None:
    """P1-4：仅退款不退货（refundedQuantity=0、refundAmount=500）只扣 5.00 元。"""
    src = tmp_path / "lakala"
    src.mkdir()
    b2b = {
        "total": 1,
        "page": 1,
        "total_pages": 1,
        "orders": [
            {
                "id": "O-401",
                "shopId": "S-1",
                "dataNumber": "LKL-AMTONLY-1",
                "customerId": "CUST-401",
                "customerName": "合成B2B门店",
                "creationTime": "2026-10-12 10:00:00",
                "actualTotalPrice": 1200,
                "salesOrderItems": [
                    {
                        "id": "1",
                        "skuCode": "SKU-AO",
                        "skuName": "仅退款商品",
                        "salesUnit": "件",
                        "quantity": 3,
                        "actualUnitPrice": 400,
                        "actualTotalPrice": 1200,
                        "refundedQuantity": 0,
                        "refundAmount": 500,
                    }
                ],
            }
        ],
    }
    (src / "订单查询_p1.json").write_text(json.dumps(b2b, ensure_ascii=False), encoding="utf-8")
    manifest = load_manifest(REPO_ROOT / "configs/connectors/lakala-yunzhanggui/manifest.yaml")
    res = load_lakala_package(src, tenant_id="t-wo40-lkl", manifest=manifest)
    assert res.package is not None
    ret_lines = res.package.tables["return_lines"]
    assert len(ret_lines) == 1
    assert ret_lines[0]["trade_qty"] == "1"
    assert ret_lines[0]["trade_unit_price"] == "5.00"
    assert ret_lines[0]["base_qty"] == "0"
    assert ret_lines[0]["received_base_qty"] == "0"
    assert ret_lines[0]["refund_kind"] == "amount_only"
    assert res.reconciliation_receipt["source_totals"]["control_refund_amount_yuan"] == "5.00"


def test_wo40_qince_visit_dedup_includes_business_date(tmp_path: Path) -> None:
    """P2-7：同一 temp_number 在不同 business_date 的两条拜访应全部保留，仅同日同号去重。"""
    src = tmp_path / "qince"
    src.mkdir()
    d1 = {
        "business_date": "2026-10-10",
        "visits": {"rows": [{"temp_number": "V-100", "customer": "门甲"}]},
    }
    d2 = {
        "business_date": "2026-10-11",
        "visits": {
            "rows": [
                {"temp_number": "V-100", "customer": "门甲"},
                {"temp_number": "V-100", "customer": "门甲"},
            ]
        },
    }
    (src / "2026-10-10_团队日报与拜访.json").write_text(
        json.dumps(d1, ensure_ascii=False), encoding="utf-8"
    )
    (src / "2026-10-11_团队日报与拜访.json").write_text(
        json.dumps(d2, ensure_ascii=False), encoding="utf-8"
    )

    manifest = load_manifest(REPO_ROOT / "configs/connectors/qince-sfa/manifest.yaml")
    res = load_qince_package(src, tenant_id="t-wo40-qc", manifest=manifest)
    assert res.package is not None
    visits = [r for r in res.package.extra_raw_docs if r[0] == "qince_visit"]
    assert len(visits) == 2
    assert sorted(v[1]["business_date"] for v in visits) == ["2026-10-10", "2026-10-11"]
