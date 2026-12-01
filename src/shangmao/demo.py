"""独立的合成演示租户。重复运行 seed 复用同一批次。"""

from sqlalchemy.orm import Session

from shangmao.ingest.standard_package import StandardPackage
from shangmao.ingest.tabular_importer import import_package

DEMO_TENANT = "smb-synthetic-demo"
DEMO_IDENTITY = (DEMO_TENANT, "demo-viewer", "boss")


def seed_demo(session: Session) -> int:
    package = StandardPackage(
        tenant_id=DEMO_TENANT,
        batch_hash="demo-order-v1",
        data_cutoff_at="2026-01-02T12:00:00Z",
        exporter_name="synthetic-demo",
        tables={
            "customers": [
                {"external_code": "C01", "name": "青禾演示店", "customer_role": "terminal"}
            ],
            "products": [{"sku": "000123", "name": "演示茶", "base_category": "饮品"}],
            "sales_orders": [
                {"doc_no": "DEMO-001", "business_date": "2026-01-02", "customer_name": "青禾演示店"}
            ],
            "sales_order_lines": [
                {
                    "doc_no": "DEMO-001",
                    "sku": "000123",
                    "trade_unit": "瓶",
                    "base_unit": "瓶",
                    "trade_qty": "2",
                    "base_qty": "2",
                    "trade_unit_price": "3.50",
                }
            ],
        },
        coverage=[
            {
                "domain": "returns",
                "business_date": "2026-01-02",
                "status": "complete",
                "reason": "合成演示租户已证实当日无退货",
            }
        ],
    )
    return import_package(session, package).batch_id
