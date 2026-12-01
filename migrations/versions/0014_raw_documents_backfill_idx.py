"""0014 raw_documents_backfill_idx：为 30 天回补差异下推查询补充表达式复合索引。

- 配合 _detect_backfill_diffs 按 (tenant_id, doc_type, payload->>'doc_no'/'name', id DESC)
  的 DISTINCT ON + ANY(:keys) 批量下推，避免随历史数据增长退化为大范围扫描；
- 回滚安全可逆（仅删除两个索引）。

Revision ID: 0013 -> 0014
"""

from __future__ import annotations

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_raw_documents_backfill_doc_no
            ON raw_documents (tenant_id, doc_type, (payload->>'doc_no'), id DESC)
            WHERE (payload->>'doc_no') IS NOT NULL;
        CREATE INDEX IF NOT EXISTS ix_raw_documents_backfill_name
            ON raw_documents (tenant_id, doc_type, (payload->>'name'), id DESC)
            WHERE (payload->>'name') IS NOT NULL;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP INDEX IF EXISTS ix_raw_documents_backfill_name;
        DROP INDEX IF EXISTS ix_raw_documents_backfill_doc_no;
        """
    )
