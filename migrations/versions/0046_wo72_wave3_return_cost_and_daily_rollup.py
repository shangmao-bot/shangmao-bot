"""WO-72 Wave 3: 退货成本类型化列 + RLS 普通日汇总表 + 大库查询索引。

1. std_return_lines 新增 erp_cost_amount_cents BIGINT（不授权给 smb_sales，严格保持列级隔离），
   回填存量 raw_documents(doc_type='erp_return_cost')，彻底消除查询路径扫描 raw_documents。
2. 新建普通表 rpt_daily_store_sales 与 rpt_rollup_state（绝不用不支持 RLS 的物化视图）：
   - 启用 ENABLE + FORCE ROW LEVEL SECURITY；
   - smb_sales 仅获授非成本列 SELECT，且行级策略绑定 fn_sales_visible_customer_ids()；
   - 已核 / 缺成本指标严格分列，去重类指标（如 active_skus）绝不进日表直接相加；
   - 通过语句级（FOR EACH STATEMENT）触发器在任意底层销售/退货表写入后瞬时标脏，
     确保任何直接 SQL 写入或手工修复绝不读到过期缓存。
3. 补齐 std_return_lines(tenant_id, source_line_id) 与 raw_documents 特殊 doc_type 局部索引。
"""

from __future__ import annotations

from alembic import op

revision = "0046_wo72_wave3_return_cost_and_daily_rollup"
down_revision = "0045_wo71_qty_precision_and_cost_state"
branch_labels = None
depends_on = None

_TRIGGER_TABLES: tuple[str, ...] = (
    "std_sales_orders",
    "std_sales_order_lines",
    "std_returns",
    "std_return_lines",
)


def upgrade() -> None:
    # 1. std_return_lines 类型化退货成本列（严禁授予 smb_sales SELECT）
    # 同时幂等兜底修复 v_link_fulfillment 对 smb_sales 的只读授权（与 0009 保持一致）
    op.execute("""
        ALTER TABLE public.std_return_lines
            ADD COLUMN IF NOT EXISTS erp_cost_amount_cents BIGINT;
        GRANT SELECT ON public.v_link_fulfillment TO smb_staff, smb_sales;
    """)

    # 2. 回填存量 raw_documents 中 doc_type='erp_return_cost' 到类型化列
    op.execute("""
        WITH latest_rc AS (
            SELECT DISTINCT ON (d.tenant_id, d.payload->>'doc_no', kv.key)
                   d.tenant_id,
                   d.payload->>'doc_no' AS doc_no,
                   kv.key AS line_no,
                   ROUND((kv.value)::numeric)::bigint AS cost_cents
            FROM public.raw_documents d
            CROSS JOIN LATERAL jsonb_each_text(COALESCE(d.payload->'lines', '{}'::jsonb)) kv
            WHERE d.doc_type = 'erp_return_cost'
              AND kv.value ~ '^-?[0-9]+(\\.[0-9]+)?$'
            ORDER BY d.tenant_id, d.payload->>'doc_no', kv.key, d.id DESC
        )
        UPDATE public.std_return_lines rl
        SET erp_cost_amount_cents = lrc.cost_cents
        FROM public.std_returns r, latest_rc lrc
        WHERE r.return_id = rl.return_id
          AND r.tenant_id = rl.tenant_id
          AND lrc.tenant_id = r.tenant_id
          AND lrc.doc_no = r.doc_no
          AND lrc.line_no = COALESCE(rl.source_line_no, '')
          AND rl.erp_cost_amount_cents IS NULL;
    """)

    # 3. 高频查询局部索引（退货溯源超退检查 + 特殊 raw_documents 轻量过滤）
    op.execute("""
        CREATE INDEX IF NOT EXISTS ix_std_return_lines_tenant_src_line
            ON public.std_return_lines (tenant_id, source_line_id)
            WHERE source_line_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS ix_raw_docs_special_types
            ON public.raw_documents (tenant_id, doc_type, batch_id DESC)
            WHERE doc_type IN (
                'zhoupu_sales_evidence',
                'lakala_expired_inventory_lot',
                'erp_return_cost',
                'zhoupu_inventory_raw',
                'zhoupu_ambiguous_sales_line',
                'zhoupu_pending_return',
                'qince_delivery_header',
                'qince_monthly_report',
                'qince_visit',
                'qince_daily',
                'lakala_pos_product_stock',
                'lakala_pos_outbound',
                'lakala_sales_summary'
            );
    """)

    # 4. 日汇总状态表 rpt_rollup_state（普通表 + FORCE RLS）
    op.execute("""
        CREATE TABLE public.rpt_rollup_state (
            tenant_id TEXT PRIMARY KEY,
            is_dirty BOOLEAN NOT NULL DEFAULT TRUE,
            has_any_over_return BOOLEAN NOT NULL DEFAULT FALSE,
            has_legacy_zhoupu BOOLEAN NOT NULL DEFAULT FALSE,
            refreshed_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        ALTER TABLE public.rpt_rollup_state ENABLE ROW LEVEL SECURITY;
        ALTER TABLE public.rpt_rollup_state FORCE ROW LEVEL SECURITY;
        CREATE POLICY rls_rpt_rollup_state_staff
            ON public.rpt_rollup_state
            FOR ALL TO smb_staff
            USING (tenant_id = current_setting('app.tenant_id', true))
            WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
        CREATE POLICY rls_rpt_rollup_state_sales
            ON public.rpt_rollup_state
            FOR SELECT TO smb_sales
            USING (tenant_id = current_setting('app.tenant_id', true));
        REVOKE ALL ON public.rpt_rollup_state FROM PUBLIC, smb_app, smb_sales, smb_staff;
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.rpt_rollup_state TO smb_staff;
        GRANT SELECT ON public.rpt_rollup_state TO smb_sales;

        -- 4b. 按事务追加的脏标记表（彻底根除 MVCC 丢脏与跨租户锁放大）
        CREATE TABLE public.rpt_rollup_dirty_marks (
            tenant_id TEXT NOT NULL,
            xid xid8 NOT NULL DEFAULT pg_current_xact_id(),
            PRIMARY KEY (tenant_id, xid)
        );
        ALTER TABLE public.rpt_rollup_dirty_marks ENABLE ROW LEVEL SECURITY;
        ALTER TABLE public.rpt_rollup_dirty_marks FORCE ROW LEVEL SECURITY;
        CREATE POLICY rls_rpt_rollup_dirty_marks_staff
            ON public.rpt_rollup_dirty_marks
            FOR ALL TO smb_staff
            USING (tenant_id = current_setting('app.tenant_id', true))
            WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
        CREATE POLICY rls_rpt_rollup_dirty_marks_sales
            ON public.rpt_rollup_dirty_marks
            FOR SELECT TO smb_sales
            USING (tenant_id = current_setting('app.tenant_id', true));
        REVOKE ALL ON public.rpt_rollup_dirty_marks
            FROM PUBLIC, smb_app, smb_sales, smb_staff;
        GRANT SELECT, INSERT, UPDATE, DELETE
            ON public.rpt_rollup_dirty_marks TO smb_staff;
        GRANT SELECT ON public.rpt_rollup_dirty_marks TO smb_sales;
    """)

    # 5. 普通日汇总表 rpt_daily_store_sales（FORCE RLS + 业务员列级隔离）
    # 粒度：(tenant_id, business_date, customer_id, route_name_key)
    # 严禁存放跨日不可直接相加的去重 SKU 数；已核成本与缺成本收入严格分列。
    op.execute("""
        CREATE TABLE public.rpt_daily_store_sales (
            tenant_id TEXT NOT NULL,
            business_date DATE NOT NULL,
            customer_id BIGINT NOT NULL
                REFERENCES public.std_customers(customer_id) ON DELETE CASCADE,
            route_name_key TEXT NOT NULL DEFAULT '',
            gross_sales_dec NUMERIC(24,6) NOT NULL DEFAULT 0,
            return_amount_dec NUMERIC(24,6) NOT NULL DEFAULT 0,
            net_sales_dec NUMERIC(24,6) NOT NULL DEFAULT 0,
            sale_order_count INTEGER NOT NULL DEFAULT 0,
            last_sale_doc_id BIGINT,
            last_sale_doc_no TEXT,
            has_sales_line BOOLEAN NOT NULL DEFAULT FALSE,
            positive_qty_order_count INTEGER NOT NULL DEFAULT 0,
            last_pos_qty_doc_id BIGINT,
            last_pos_qty_doc_no TEXT,
            has_return_header BOOLEAN NOT NULL DEFAULT FALSE,
            has_non_gift_line BOOLEAN NOT NULL DEFAULT FALSE,
            gp1_dec NUMERIC(24,6) NOT NULL DEFAULT 0,
            covered_sales_dec NUMERIC(24,6) NOT NULL DEFAULT 0,
            confirmed_cost_dec NUMERIC(24,6) NOT NULL DEFAULT 0,
            missing_cost_rev_dec NUMERIC(24,6) NOT NULL DEFAULT 0,
            covered_cost_rows INTEGER NOT NULL DEFAULT 0,
            missing_cost_rows INTEGER NOT NULL DEFAULT 0,
            covered_return_rows INTEGER NOT NULL DEFAULT 0,
            unreversed_return_rows INTEGER NOT NULL DEFAULT 0,
            unreversed_return_dec NUMERIC(24,6) NOT NULL DEFAULT 0,
            missing_sale_cost_rows INTEGER NOT NULL DEFAULT 0,
            refreshed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, business_date, customer_id, route_name_key)
        );
        CREATE INDEX ix_rpt_daily_store_sales_tenant_date
            ON public.rpt_daily_store_sales (tenant_id, business_date);
        CREATE INDEX ix_rpt_daily_store_sales_tenant_cust_date
            ON public.rpt_daily_store_sales (tenant_id, customer_id, business_date);

        ALTER TABLE public.rpt_daily_store_sales ENABLE ROW LEVEL SECURITY;
        ALTER TABLE public.rpt_daily_store_sales FORCE ROW LEVEL SECURITY;
        CREATE POLICY rls_rpt_daily_store_sales_staff
            ON public.rpt_daily_store_sales
            FOR ALL TO smb_staff
            USING (tenant_id = current_setting('app.tenant_id', true))
            WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
        CREATE POLICY rls_rpt_daily_store_sales_sales
            ON public.rpt_daily_store_sales
            FOR SELECT TO smb_sales
            USING (
                tenant_id = current_setting('app.tenant_id', true)
                AND customer_id IN (SELECT fn_sales_visible_customer_ids())
            );

        REVOKE ALL ON public.rpt_daily_store_sales FROM PUBLIC, smb_app, smb_sales, smb_staff;
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.rpt_daily_store_sales TO smb_staff;
        -- 业务员仅获授非成本列 SELECT，绝不暴露 gp1_dec / confirmed_cost_dec 等成本字段
        GRANT SELECT (
            tenant_id,
            business_date,
            customer_id,
            route_name_key,
            gross_sales_dec,
            return_amount_dec,
            net_sales_dec,
            sale_order_count,
            last_sale_doc_id,
            last_sale_doc_no,
            has_sales_line,
            positive_qty_order_count,
            last_pos_qty_doc_id,
            last_pos_qty_doc_no,
            has_return_header,
            has_non_gift_line,
            refreshed_at
        ) ON public.rpt_daily_store_sales TO smb_sales;
    """)

    # 5b. 普通商品日汇总表 rpt_daily_product_sales（FORCE RLS，仅限 smb_staff，严格禁授 smb_sales）
    # 粒度：(tenant_id, business_date, product_id)；跨店汇总不暴露给业务员，杜绝越权。
    op.execute("""
        CREATE TABLE public.rpt_daily_product_sales (
            tenant_id TEXT NOT NULL,
            business_date DATE NOT NULL,
            product_id BIGINT NOT NULL
                REFERENCES public.std_products(product_id) ON DELETE CASCADE,
            gross_sales_dec NUMERIC(24,6) NOT NULL DEFAULT 0,
            return_amount_dec NUMERIC(24,6) NOT NULL DEFAULT 0,
            net_sales_dec NUMERIC(24,6) NOT NULL DEFAULT 0,
            signed_base_qty_dec NUMERIC(24,6) NOT NULL DEFAULT 0,
            has_sale_line BOOLEAN NOT NULL DEFAULT FALSE,
            has_valid_sale BOOLEAN NOT NULL DEFAULT FALSE,
            has_non_gift_line BOOLEAN NOT NULL DEFAULT FALSE,
            gp1_dec NUMERIC(24,6) NOT NULL DEFAULT 0,
            covered_sales_dec NUMERIC(24,6) NOT NULL DEFAULT 0,
            confirmed_cost_dec NUMERIC(24,6) NOT NULL DEFAULT 0,
            missing_cost_rev_dec NUMERIC(24,6) NOT NULL DEFAULT 0,
            covered_cost_rows INTEGER NOT NULL DEFAULT 0,
            missing_cost_rows INTEGER NOT NULL DEFAULT 0,
            refreshed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, business_date, product_id)
        );
        CREATE INDEX ix_rpt_daily_product_sales_tenant_date
            ON public.rpt_daily_product_sales (tenant_id, business_date);
        CREATE INDEX ix_rpt_daily_product_sales_tenant_prod_date
            ON public.rpt_daily_product_sales (tenant_id, product_id, business_date);

        ALTER TABLE public.rpt_daily_product_sales ENABLE ROW LEVEL SECURITY;
        ALTER TABLE public.rpt_daily_product_sales FORCE ROW LEVEL SECURITY;
        CREATE POLICY rls_rpt_daily_product_sales_staff
            ON public.rpt_daily_product_sales
            FOR ALL TO smb_staff
            USING (tenant_id = current_setting('app.tenant_id', true))
            WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

        REVOKE ALL ON public.rpt_daily_product_sales
            FROM PUBLIC, smb_app, smb_sales, smb_staff;
        GRANT SELECT, INSERT, UPDATE, DELETE
            ON public.rpt_daily_product_sales TO smb_staff;
    """)

    # 6. 按事务追加的语句级标脏触发器（无跨租户锁竞争、覆盖 INSERT/UPDATE/DELETE/TRUNCATE）
    op.execute("""
        CREATE OR REPLACE FUNCTION public.fn_mark_daily_rollup_dirty_ins()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        BEGIN
            INSERT INTO public.rpt_rollup_dirty_marks (tenant_id)
            SELECT DISTINCT tenant_id FROM new_rows
            ON CONFLICT DO NOTHING;
            RETURN NULL;
        END;
        $$;

        CREATE OR REPLACE FUNCTION public.fn_mark_daily_rollup_dirty_upd()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        BEGIN
            INSERT INTO public.rpt_rollup_dirty_marks (tenant_id)
            SELECT DISTINCT tenant_id FROM (
                SELECT tenant_id FROM old_rows
                UNION
                SELECT tenant_id FROM new_rows
            ) _t
            ON CONFLICT DO NOTHING;
            RETURN NULL;
        END;
        $$;

        CREATE OR REPLACE FUNCTION public.fn_mark_daily_rollup_dirty_del()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        BEGIN
            INSERT INTO public.rpt_rollup_dirty_marks (tenant_id)
            SELECT DISTINCT tenant_id FROM old_rows
            ON CONFLICT DO NOTHING;
            RETURN NULL;
        END;
        $$;

        CREATE OR REPLACE FUNCTION public.fn_mark_daily_rollup_dirty_trunc()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        BEGIN
            INSERT INTO public.rpt_rollup_dirty_marks (tenant_id)
            SELECT tenant_id FROM public.rpt_rollup_state
            ON CONFLICT DO NOTHING;
            RETURN NULL;
        END;
        $$;

        REVOKE ALL ON FUNCTION public.fn_mark_daily_rollup_dirty_ins()
            FROM PUBLIC, smb_app, smb_sales, smb_staff;
        REVOKE ALL ON FUNCTION public.fn_mark_daily_rollup_dirty_upd()
            FROM PUBLIC, smb_app, smb_sales, smb_staff;
        REVOKE ALL ON FUNCTION public.fn_mark_daily_rollup_dirty_del()
            FROM PUBLIC, smb_app, smb_sales, smb_staff;
        REVOKE ALL ON FUNCTION public.fn_mark_daily_rollup_dirty_trunc()
            FROM PUBLIC, smb_app, smb_sales, smb_staff;
    """)
    for tbl in _TRIGGER_TABLES:
        op.execute(f"""
            DROP TRIGGER IF EXISTS trg_mark_rollup_dirty_{tbl} ON public.{tbl};
            DROP TRIGGER IF EXISTS trg_mark_rollup_dirty_{tbl}_ins ON public.{tbl};
            DROP TRIGGER IF EXISTS trg_mark_rollup_dirty_{tbl}_upd ON public.{tbl};
            DROP TRIGGER IF EXISTS trg_mark_rollup_dirty_{tbl}_del ON public.{tbl};
            DROP TRIGGER IF EXISTS trg_mark_rollup_dirty_{tbl}_trunc ON public.{tbl};
            CREATE TRIGGER trg_mark_rollup_dirty_{tbl}_ins
                AFTER INSERT ON public.{tbl}
                REFERENCING NEW TABLE AS new_rows
                FOR EACH STATEMENT
                EXECUTE FUNCTION public.fn_mark_daily_rollup_dirty_ins();
            CREATE TRIGGER trg_mark_rollup_dirty_{tbl}_upd
                AFTER UPDATE ON public.{tbl}
                REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
                FOR EACH STATEMENT
                EXECUTE FUNCTION public.fn_mark_daily_rollup_dirty_upd();
            CREATE TRIGGER trg_mark_rollup_dirty_{tbl}_del
                AFTER DELETE ON public.{tbl}
                REFERENCING OLD TABLE AS old_rows
                FOR EACH STATEMENT
                EXECUTE FUNCTION public.fn_mark_daily_rollup_dirty_del();
            CREATE TRIGGER trg_mark_rollup_dirty_{tbl}_trunc
                AFTER TRUNCATE ON public.{tbl}
                FOR EACH STATEMENT
                EXECUTE FUNCTION public.fn_mark_daily_rollup_dirty_trunc();
        """)


def downgrade() -> None:
    for tbl in reversed(_TRIGGER_TABLES):
        op.execute(f"DROP TRIGGER IF EXISTS trg_mark_rollup_dirty_{tbl}_trunc ON public.{tbl};")
        op.execute(f"DROP TRIGGER IF EXISTS trg_mark_rollup_dirty_{tbl}_del ON public.{tbl};")
        op.execute(f"DROP TRIGGER IF EXISTS trg_mark_rollup_dirty_{tbl}_upd ON public.{tbl};")
        op.execute(f"DROP TRIGGER IF EXISTS trg_mark_rollup_dirty_{tbl}_ins ON public.{tbl};")
        op.execute(f"DROP TRIGGER IF EXISTS trg_mark_rollup_dirty_{tbl} ON public.{tbl};")
    op.execute("DROP FUNCTION IF EXISTS public.fn_mark_daily_rollup_dirty_trunc();")
    op.execute("DROP FUNCTION IF EXISTS public.fn_mark_daily_rollup_dirty_del();")
    op.execute("DROP FUNCTION IF EXISTS public.fn_mark_daily_rollup_dirty_upd();")
    op.execute("DROP FUNCTION IF EXISTS public.fn_mark_daily_rollup_dirty_ins();")
    op.execute("DROP FUNCTION IF EXISTS public.fn_mark_daily_rollup_dirty();")
    op.execute("DROP TABLE IF EXISTS public.rpt_daily_product_sales;")
    op.execute("DROP TABLE IF EXISTS public.rpt_daily_store_sales;")
    op.execute("DROP TABLE IF EXISTS public.rpt_rollup_dirty_marks;")
    op.execute("DROP TABLE IF EXISTS public.rpt_rollup_state;")
    op.execute("DROP INDEX IF EXISTS public.ix_raw_docs_special_types;")
    op.execute("DROP INDEX IF EXISTS public.ix_std_return_lines_tenant_src_line;")
    op.execute("""
        ALTER TABLE public.std_return_lines
            DROP COLUMN IF EXISTS erp_cost_amount_cents;
    """)
