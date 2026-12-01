"""本人确认入档与冻结差异的来源、成本覆盖。"""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
ALTER POLICY rls_matters_sales_confirmed_only ON kb_customer_matters USING (
    status = 'confirmed' OR created_by = current_setting('app.user_id', true)
);
CREATE POLICY rls_matter_owner_create ON kb_customer_matters AS RESTRICTIVE FOR INSERT
    WITH CHECK (created_by = current_setting('app.user_id', true) AND status = 'pending_confirm'
        AND EXISTS (SELECT FROM public.kb_personal_records r
                    WHERE r.record_id = source_record_id AND r.owner_user_id = created_by
                      AND r.tenant_id = kb_customer_matters.tenant_id));
CREATE POLICY rls_matter_owner_update ON kb_customer_matters AS RESTRICTIVE FOR UPDATE
    USING (created_by = current_setting('app.user_id', true) AND status = 'pending_confirm')
    WITH CHECK (created_by = current_setting('app.user_id', true));

-- 业务员只有事项状态更新权。事实来自同一事务中本人确认的原行。
CREATE FUNCTION public.publish_confirmed_matter() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    IF NEW.created_by IS DISTINCT FROM current_setting('app.user_id', true)
       OR NEW.tenant_id IS DISTINCT FROM current_setting('app.tenant_id', true) THEN
        RAISE EXCEPTION '确认人和租户必须与当前会话一致';
    END IF;
    INSERT INTO public.kb_company_customer_facts
        (tenant_id, customer_id, fact_text, speaker_role, source_matter_id, created_by)
    VALUES (NEW.tenant_id, NEW.customer_id, NEW.matter_text, NEW.speaker_role,
            NEW.matter_id, NEW.created_by);
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION public.publish_confirmed_matter() FROM PUBLIC;
CREATE TRIGGER publish_confirmed_matter AFTER UPDATE OF status ON kb_customer_matters
FOR EACH ROW WHEN (OLD.status = 'pending_confirm' AND NEW.status = 'confirmed')
EXECUTE FUNCTION public.publish_confirmed_matter();

-- 授权按租户现行规则配置。应用用户仅能核实自己是否获准处理当前事项。
CREATE TABLE meeting_approvers (
    tenant_id text NOT NULL, user_id text NOT NULL, intent text NOT NULL,
    PRIMARY KEY (tenant_id, user_id, intent)
);
ALTER TABLE meeting_approvers ENABLE ROW LEVEL SECURITY;
ALTER TABLE meeting_approvers FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_own_approval_grants ON meeting_approvers FOR SELECT USING (
    tenant_id = current_setting('app.tenant_id', true)
    AND user_id = current_setting('app.user_id', true)
);
REVOKE ALL ON meeting_approvers FROM smb_staff, smb_sales;
GRANT SELECT ON meeting_approvers TO smb_staff, smb_sales;

-- 历史冻结缺少当时的覆盖依据，保留 NULL，不补写推算值。
ALTER TABLE metric_frozen_snapshots ADD COLUMN cost_coverage jsonb;
ALTER TABLE metric_recalc_diffs ADD COLUMN old_cost_coverage jsonb,
    ADD COLUMN new_cost_coverage jsonb, ADD COLUMN changed_doc_refs text[];
""")


def downgrade() -> None:
    op.execute("""
DROP TABLE meeting_approvers;
ALTER TABLE metric_recalc_diffs DROP COLUMN changed_doc_refs,
    DROP COLUMN new_cost_coverage, DROP COLUMN old_cost_coverage;
ALTER TABLE metric_frozen_snapshots DROP COLUMN cost_coverage;
DROP TRIGGER publish_confirmed_matter ON kb_customer_matters;
DROP FUNCTION public.publish_confirmed_matter();
DROP POLICY rls_matter_owner_create ON kb_customer_matters;
DROP POLICY rls_matter_owner_update ON kb_customer_matters;
ALTER POLICY rls_matters_sales_confirmed_only ON kb_customer_matters USING (
    current_setting('app.role', true) IN ('boss','finance','ops','scm','admin')
    OR status = 'confirmed' OR created_by = current_setting('app.user_id', true)
);
""")
