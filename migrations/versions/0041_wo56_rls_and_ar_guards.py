"""WO-56 安全纵深与 WO-55 应收逾期完整性护栏迁移。

变更清单（严格可逆，承接 0040_ar_aging_ap_working_capital）：
1. 封堵 PostgreSQL FORCE RLS 缺口（Z-P0-02）：
   - 对 std_ar_snapshots 增设 RESTRICTIVE 策略，限制 smb_staff 仅 boss/finance/admin 可读写
     （ops/scm 在数据库层返回 0 行；smb_sales 维持其独立片区 RLS 与 0040 基础 6 列白名单）；
   - 对 raw_documents 增设 RESTRICTIVE 策略，限制 smb_staff 仅 boss/finance/admin 可读写
     doc_type='ar_snapshots' 原始留痕（与 0040 的 ap_snapshots 策略独立正交，严格可逆）；
2. 补齐 std_ar_snapshots 合同逾期四档完备性 CHECK（Z-P1-07）：
   - 先将历史残缺/冲突的 erp_native/term_derived 行归一化为 conflict；
   - 新增 ck_std_ar_snapshots_overdue_complete：当 overdue_source 为
     'erp_native'/'term_derived' 时，四档逾期列必须全非空且合计不超过
     GREATEST(balance_cents, 0) + COALESCE(credit_balance_cents, 0)。
"""

from __future__ import annotations

from alembic import op

revision = "0041_wo56_rls_and_ar_guards"
down_revision = "0040_ar_aging_ap_working_capital"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
-- 1. 封堵 std_ar_snapshots 跨岗位 RLS：ops/scm 严禁在数据库层读取应收快照与账龄/逾期新列
DROP POLICY IF EXISTS rls_std_ar_snapshots_finance_staff ON public.std_ar_snapshots;
CREATE POLICY rls_std_ar_snapshots_finance_staff ON public.std_ar_snapshots
    AS RESTRICTIVE
    FOR ALL
    TO smb_staff
    USING (
        current_setting('app.role', true) IN ('boss', 'finance', 'admin')
    )
    WITH CHECK (
        current_setting('app.role', true) IN ('boss', 'finance', 'admin')
    );

-- 2. 封堵 raw_documents 旁路：ops/scm 严禁读取 ar_snapshots 原始留痕载荷
DROP POLICY IF EXISTS rls_raw_documents_ar_finance_only ON public.raw_documents;
CREATE POLICY rls_raw_documents_ar_finance_only ON public.raw_documents
    AS RESTRICTIVE
    FOR ALL
    TO smb_staff
    USING (
        doc_type <> 'ar_snapshots'
        OR current_setting('app.role', true) IN ('boss', 'finance', 'admin')
    )
    WITH CHECK (
        doc_type <> 'ar_snapshots'
        OR current_setting('app.role', true) IN ('boss', 'finance', 'admin')
    );

-- 3. 历史残缺/冲突合同逾期行先降级为 conflict，再启用四档完备性与上界 CHECK 约束
UPDATE public.std_ar_snapshots
SET overdue_source = 'conflict'
WHERE overdue_source IN ('erp_native', 'term_derived')
  AND (
      overdue_1_30_cents IS NULL
      OR overdue_31_60_cents IS NULL
      OR overdue_61_plus_cents IS NULL
      OR overdue_unknown_cents IS NULL
      OR (
          overdue_1_30_cents
          + overdue_31_60_cents
          + overdue_61_plus_cents
          + overdue_unknown_cents
      ) > GREATEST(balance_cents, 0) + COALESCE(credit_balance_cents, 0)
  );

ALTER TABLE public.std_ar_snapshots
    DROP CONSTRAINT IF EXISTS ck_std_ar_snapshots_overdue_complete,
    ADD CONSTRAINT ck_std_ar_snapshots_overdue_complete
        CHECK (
            overdue_source IS NULL
            OR overdue_source NOT IN ('erp_native', 'term_derived')
            OR (
                overdue_1_30_cents IS NOT NULL
                AND overdue_31_60_cents IS NOT NULL
                AND overdue_61_plus_cents IS NOT NULL
                AND overdue_unknown_cents IS NOT NULL
                AND (
                    overdue_1_30_cents
                    + overdue_31_60_cents
                    + overdue_61_plus_cents
                    + overdue_unknown_cents
                ) <= GREATEST(balance_cents, 0) + COALESCE(credit_balance_cents, 0)
            )
        );
"""

_DOWNGRADE_SQL = """
ALTER TABLE public.std_ar_snapshots
    DROP CONSTRAINT IF EXISTS ck_std_ar_snapshots_overdue_complete;

DROP POLICY IF EXISTS rls_raw_documents_ar_finance_only ON public.raw_documents;
DROP POLICY IF EXISTS rls_std_ar_snapshots_finance_staff ON public.std_ar_snapshots;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
