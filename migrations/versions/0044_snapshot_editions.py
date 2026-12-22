"""1C 批次范围与生效成员。原始明细继续按 batch_id 保存在 raw_documents。"""

from alembic import op

revision = "0044_snapshot_editions"
down_revision = "0043b_action_document_counts"
branch_labels = None
depends_on = None

_TABLES = ("ar", "ap", "inventory")


def upgrade() -> None:
    op.execute("""
    CREATE TABLE public.snapshot_editions (
        tenant_id text NOT NULL,
        domain text NOT NULL CHECK (domain IN ('ar','ap','inventory')),
        source_system text NOT NULL,
        snapshot_date date NOT NULL,
        batch_id bigint NOT NULL REFERENCES public.sync_batches(batch_id),
        cutoff_at timestamptz NOT NULL,
        snapshot_scope text NOT NULL CHECK (snapshot_scope IN ('full','partial','unknown')),
        member_count integer NOT NULL CHECK (member_count>0),
        balance_cents numeric,
        members jsonb NOT NULL CHECK (jsonb_typeof(members)='array'
                                      AND jsonb_array_length(members)=member_count),
        PRIMARY KEY (tenant_id,domain,snapshot_date,batch_id)
    );
    CREATE INDEX ix_snapshot_editions_scope ON public.snapshot_editions
        (tenant_id,domain,source_system,snapshot_date DESC,cutoff_at DESC,batch_id DESC);
    ALTER TABLE public.snapshot_editions ENABLE ROW LEVEL SECURITY;
    ALTER TABLE public.snapshot_editions FORCE ROW LEVEL SECURITY;
    CREATE POLICY editions_tenant ON public.snapshot_editions FOR ALL TO smb_staff
        USING (tenant_id=current_setting('app.tenant_id',true))
        WITH CHECK (tenant_id=current_setting('app.tenant_id',true));
    CREATE POLICY editions_finance ON public.snapshot_editions AS RESTRICTIVE
        FOR ALL TO smb_staff
        USING (domain='inventory' OR current_setting('app.role',true) IN ('boss','finance','admin'))
        WITH CHECK (domain='inventory'
                    OR current_setting('app.role',true) IN ('boss','finance','admin'));
    REVOKE ALL ON public.snapshot_editions FROM PUBLIC,smb_app,smb_sales,smb_staff;
    GRANT SELECT, INSERT ON public.snapshot_editions TO smb_staff;
    """)
    for domain in _TABLES:
        table = f"public.std_{domain}_snapshots"
        if domain != "ap":
            op.execute(
                f"ALTER TABLE {table} ADD COLUMN batch_id bigint"
                " REFERENCES public.sync_batches(batch_id)"
            )
        if domain == "inventory":
            op.execute(
                f"ALTER TABLE {table} ADD COLUMN snapshot_scope text NOT NULL DEFAULT 'unknown'"
            )
        else:
            op.execute(
                f"ALTER TABLE {table} DROP CONSTRAINT ck_std_{domain}_snapshots_scope,"
                " ALTER COLUMN snapshot_scope SET DEFAULT 'unknown'"
            )
        # 旧版本未声明与显式 full 无法区分。保留原值，另标为待核的旧版证据。
        op.execute(f"""
            ALTER TABLE {table}
                ADD CONSTRAINT ck_std_{domain}_snapshots_scope
                    CHECK(snapshot_scope IN ('full','partial','unknown')),
                ADD COLUMN source_system text NOT NULL DEFAULT 'default',
                ADD COLUMN cutoff_at timestamptz NOT NULL DEFAULT '-infinity',
                ADD COLUMN retired_on date,
                ADD COLUMN legacy_scope boolean NOT NULL DEFAULT true;
            ALTER TABLE {table} ALTER COLUMN legacy_scope SET DEFAULT false;
            CREATE INDEX ix_{domain}_effective_editions ON {table}
                (tenant_id,source_system,snapshot_date,cutoff_at,batch_id);
        """)
        if domain in ("ar", "inventory"):
            # 不开放任何列。原始历史默认按行所属日可见，业务查询另按截点剔除已失效行。
            op.execute(f"""
                CREATE POLICY {domain}_current_sales ON {table} AS RESTRICTIVE
                    FOR SELECT TO smb_sales USING (
                        retired_on IS NULL OR retired_on > COALESCE(
                            NULLIF(current_setting('app.{domain}_snapshot_day',true),'')::date,
                            {"snapshot_date" if domain == "ar" else "CURRENT_DATE"}
                        )
                    )
            """)


def downgrade() -> None:
    for domain in reversed(_TABLES):
        table = f"public.std_{domain}_snapshots"
        if domain in ("ar", "inventory"):
            op.execute(f"DROP POLICY {domain}_current_sales ON {table}")
        op.execute(f"""
            ALTER TABLE {table}
                DROP CONSTRAINT ck_std_{domain}_snapshots_scope,
                DROP COLUMN source_system, DROP COLUMN cutoff_at,
                DROP COLUMN retired_on, DROP COLUMN legacy_scope;
        """)
        if domain != "ap":
            op.execute(f"ALTER TABLE {table} DROP COLUMN batch_id")
        if domain == "inventory":
            op.execute(f"ALTER TABLE {table} DROP COLUMN snapshot_scope")
        else:
            op.execute(f"""
                UPDATE {table} SET snapshot_scope='partial' WHERE snapshot_scope='unknown';
                ALTER TABLE {table} ALTER COLUMN snapshot_scope SET DEFAULT 'full',
                    ADD CONSTRAINT ck_std_{domain}_snapshots_scope
                        CHECK (snapshot_scope IN ('full','partial'));
            """)
    op.execute("DROP TABLE public.snapshot_editions")
