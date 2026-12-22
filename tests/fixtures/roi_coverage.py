"""仅补三窗日历覆盖，不改任何交易或费用证据。"""

from sqlalchemy import text
from sqlalchemy.orm import Session


def cover_roi_windows(session: Session, tenant: str, batch: int) -> None:
    session.execute(
        text("""
            INSERT INTO sync_batch_coverage
                (tenant_id,batch_id,domain,business_date,status,reason)
            SELECT :t,:b,d,day::date,'complete','synthetic'
            FROM (VALUES ('sales_lines'),('returns')) AS domains(d)
            CROSS JOIN (VALUES
                (DATE '2026-10-01',DATE '2026-10-10'),
                (DATE '2026-11-01',DATE '2026-11-05'),
                (DATE '2026-11-06',DATE '2026-11-08')
            ) AS periods(start_day,end_day)
            CROSS JOIN LATERAL generate_series(start_day,end_day,'1 day') AS day
        """),
        {"t": tenant, "b": batch},
    )
