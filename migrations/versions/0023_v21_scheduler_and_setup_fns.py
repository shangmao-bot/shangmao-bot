"""Plan A / P0-4 & P1-6：调度器活跃租户发现函数、建号唯一租户探测函数与同日推送幂等索引。"""

from __future__ import annotations

from alembic import op

revision = "0023_v21_sched"
down_revision = "0022"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
-- 1) 调度器活跃租户发现（SECURITY DEFINER，固定 search_path，仅返回有活跃管理员与启用订阅的非 demo 租户）
CREATE OR REPLACE FUNCTION fn_scheduler_list_active_webhook_tenants()
RETURNS TABLE(tenant_id TEXT)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
    SELECT DISTINCT s.tenant_id
    FROM im_webhook_subscriptions s
    WHERE s.is_enabled = TRUE
      AND s.schedule_kind IN ('morning', 'evening', 'both')
      AND s.tenant_id <> 'demo'
      AND EXISTS (
          SELECT 1
          FROM sys_users u
          WHERE u.tenant_id = s.tenant_id
            AND u.is_active = TRUE
            AND u.role IN ('boss', 'admin')
      )
    ORDER BY s.tenant_id;
$$;

REVOKE ALL ON FUNCTION fn_scheduler_list_active_webhook_tenants() FROM PUBLIC, smb_sales;
GRANT EXECUTE ON FUNCTION fn_scheduler_list_active_webhook_tenants() TO smb_app, smb_staff;

-- 2) 开箱建号服务端唯一数据租户探测（不返回多租户列表，避免未认证枚举）
CREATE OR REPLACE FUNCTION fn_setup_detect_sole_data_tenant()
RETURNS TABLE(
    candidate_count INTEGER,
    sole_tenant_id  TEXT
)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
    WITH distinct_tenants AS (
        SELECT DISTINCT tenant_id FROM sync_batches WHERE tenant_id <> 'demo'
        UNION
        SELECT DISTINCT tenant_id FROM std_sales_orders WHERE tenant_id <> 'demo'
        UNION
        SELECT DISTINCT tenant_id FROM std_customers WHERE tenant_id <> 'demo'
    )
    SELECT COUNT(*)::INTEGER AS candidate_count,
           CASE WHEN COUNT(*) = 1 THEN MIN(tenant_id) ELSE NULL END AS sole_tenant_id
    FROM distinct_tenants;
$$;

REVOKE ALL ON FUNCTION fn_setup_detect_sole_data_tenant() FROM PUBLIC, smb_sales;
GRANT EXECUTE ON FUNCTION fn_setup_detect_sole_data_tenant() TO smb_app, smb_staff;

-- 3) 群机器人早晚报定时推送同日幂等唯一部分索引（同一订阅同一天同一早/晚报仅允许成功发送一次）
CREATE UNIQUE INDEX IF NOT EXISTS uq_im_webhook_sched_sent_once
    ON im_webhook_delivery_logs (tenant_id, subscription_id, report_kind, report_date)
    WHERE status = 'sent'
      AND report_kind IN ('morning', 'evening')
      AND triggered_by = 'scheduler';
"""

_DOWNGRADE_SQL = """
DROP INDEX IF EXISTS uq_im_webhook_sched_sent_once;
DROP FUNCTION IF EXISTS fn_setup_detect_sole_data_tenant();
DROP FUNCTION IF EXISTS fn_scheduler_list_active_webhook_tenants();
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
