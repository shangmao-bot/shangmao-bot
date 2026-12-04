"""0027 三本体（数据×组织×流程）事务级单轨事件源、伴生事实表与归属防洗白铁律。

严格遵循 Claude 四轮对抗评审终审 PASS 规格：
1. 新增精确 5 张小表（全部 ENABLE + FORCE ROW LEVEL SECURITY、零 USING(true)、REVOKE DELETE）：
   - std_sales_order_actors（订单实际开单/制单人伴生表，smb_sales 零权限，不动热表）；
   - ont_event_heads（租户级事件头串行锁表，FOR UPDATE 保障 seq 零空洞与哈希链连贯）；
   - ont_events（PG 事务级单轨真相源，全角色 REVOKE UPDATE, DELETE，smb_sales 零权限）；
   - ont_role_registry（角色本体 YAML 版本与哈希单向登记表，smb_sales 仅读 sales 自身）；
   - ont_process_exceptions（老板签认合法流程特例白名单，smb_sales 表级零权限）；
2. 已有表 2 处安全扩列：
   - std_assignments：三步零 DEFAULT DDL（严禁任何时候设 DEFAULT）+ raw_documents 保守溯源回填
     + BACKFILL_MARKER 审计事件 + 三态证明 CHECK + 局部索引 + smb_sales 白名单收紧；
   - ont_dimension_nodes：新增 path_keys TEXT[] 与 retired_at TIMESTAMPTZ，并放开 rep 维度/别名/属性
     支持的同时锁紧 smb_sales 仅见本人组织路径与本人属性；
3. 受限 SECURITY DEFINER 函数 fn_is_process_exception_active()（固定 search_path、强绑 tenant_id、
   对 smb_sales 强制校验客户本人有效归属，防跨片区枚举探测）。
"""

from __future__ import annotations

from alembic import op

revision = "0027_org_process_ontology_v1"
down_revision = "0026_company_judgment_kb"
branch_labels = None
depends_on = None

_STAFF = "('boss','finance','ops','scm','admin')"

_CUST_NK = (
    "(CASE WHEN c.key_quality = 'external_code' "
    "AND c.external_code IS NOT NULL AND c.external_code <> '' "
    "THEN 'cust:' || c.source_system || ':' || c.external_code "
    "ELSE 'cust:' || c.source_system || ':name:' || c.name END)"
)

_VALID_SRC = "a.assignment_source IN ('erp_master', 'admin_grant')"

_RESTRICTIVE_0017_TIGHTENED: tuple[tuple[str, str, str], ...] = (
    (
        "std_sales_orders",
        "rls_std_sales_orders_rep_scope",
        f"""EXISTS (
            SELECT 1 FROM std_assignments a
            WHERE a.tenant_id = std_sales_orders.tenant_id
              AND a.customer_id = COALESCE(
                  std_sales_orders.delivery_store_id,
                  std_sales_orders.billing_customer_id
              )
              AND a.rep_user_id = current_setting('app.user_id', true)
              AND a.valid_to IS NULL
              AND {_VALID_SRC}
        )""",
    ),
    (
        "std_sales_order_lines",
        "rls_sol_rep_scope",
        f"""EXISTS (
            SELECT 1 FROM std_sales_orders o
            JOIN std_assignments a
              ON a.tenant_id = o.tenant_id
             AND a.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
             AND a.rep_user_id = current_setting('app.user_id', true)
             AND a.valid_to IS NULL
             AND {_VALID_SRC}
            WHERE o.order_id = std_sales_order_lines.order_id
        )""",
    ),
    (
        "std_returns",
        "rls_std_returns_rep_scope",
        f"""EXISTS (
            SELECT 1 FROM std_assignments a
            WHERE a.tenant_id = std_returns.tenant_id
              AND a.customer_id = std_returns.customer_id
              AND a.rep_user_id = current_setting('app.user_id', true)
              AND a.valid_to IS NULL
              AND {_VALID_SRC}
        )""",
    ),
    (
        "std_return_lines",
        "rls_return_lines_rep_scope",
        f"""EXISTS (
            SELECT 1 FROM std_returns rt
            JOIN std_assignments a
              ON a.tenant_id = rt.tenant_id
             AND a.customer_id = rt.customer_id
             AND a.rep_user_id = current_setting('app.user_id', true)
             AND a.valid_to IS NULL
             AND {_VALID_SRC}
            WHERE rt.return_id = std_return_lines.return_id
        )""",
    ),
    (
        "std_deliveries",
        "rls_deliveries_rep_scope",
        f"""EXISTS (
            SELECT 1 FROM std_sales_orders o
            JOIN std_assignments a
              ON a.tenant_id = o.tenant_id
             AND a.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
             AND a.rep_user_id = current_setting('app.user_id', true)
             AND a.valid_to IS NULL
             AND {_VALID_SRC}
            WHERE o.order_id = std_deliveries.sales_order_id
        )""",
    ),
    (
        "std_delivery_lines",
        "rls_delivery_lines_rep_scope",
        f"""EXISTS (
            SELECT 1 FROM std_deliveries d
            JOIN std_sales_orders o ON o.order_id = d.sales_order_id
            JOIN std_assignments a
              ON a.tenant_id = o.tenant_id
             AND a.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
             AND a.rep_user_id = current_setting('app.user_id', true)
             AND a.valid_to IS NULL
             AND {_VALID_SRC}
            WHERE d.delivery_id = std_delivery_lines.delivery_id
        )""",
    ),
    (
        "std_payments",
        "rls_std_payments_rep_scope",
        f"""EXISTS (
            SELECT 1 FROM std_assignments a
            WHERE a.tenant_id = std_payments.tenant_id
              AND a.customer_id = std_payments.customer_id
              AND a.rep_user_id = current_setting('app.user_id', true)
              AND a.valid_to IS NULL
              AND {_VALID_SRC}
        )""",
    ),
    (
        "std_payment_allocations",
        "rls_allocations_rep_scope",
        f"""EXISTS (
            SELECT 1 FROM std_payments p
            JOIN std_assignments a
              ON a.tenant_id = p.tenant_id
             AND a.customer_id = p.customer_id
             AND a.rep_user_id = current_setting('app.user_id', true)
             AND a.valid_to IS NULL
             AND {_VALID_SRC}
            WHERE p.payment_id = std_payment_allocations.payment_id
        )""",
    ),
    (
        "std_ar_snapshots",
        "rls_std_ar_snapshots_rep_scope",
        f"""EXISTS (
            SELECT 1 FROM std_assignments a
            WHERE a.tenant_id = std_ar_snapshots.tenant_id
              AND a.customer_id = std_ar_snapshots.customer_id
              AND a.rep_user_id = current_setting('app.user_id', true)
              AND a.valid_to IS NULL
              AND {_VALID_SRC}
        )""",
    ),
)

_MERGES_SALES_COND_TIGHT = f"""(
    status = 'confirmed'
    AND (
        entity_type <> 'customer'
        OR EXISTS (
            SELECT 1 FROM std_customers c
            JOIN std_assignments a
              ON a.tenant_id = c.tenant_id
             AND a.customer_id = c.customer_id
             AND a.rep_user_id = current_setting('app.user_id', true)
             AND a.valid_to IS NULL
             AND {_VALID_SRC}
            WHERE c.tenant_id = ont_canonical_merges.tenant_id
              AND {_CUST_NK} = ont_canonical_merges.member_key
        )
    )
)"""

_BINDINGS_SALES_COND_TIGHT = f"""(
    (entity_type = 'rep' AND entity_key = 'rep:' || current_setting('app.user_id', true))
    OR (entity_type NOT IN ('customer', 'rep'))
    OR (
        entity_type = 'customer'
        AND EXISTS (
            SELECT 1 FROM std_customers c
            JOIN std_assignments a
              ON a.tenant_id = c.tenant_id
             AND a.customer_id = c.customer_id
             AND a.rep_user_id = current_setting('app.user_id', true)
             AND a.valid_to IS NULL
             AND {_VALID_SRC}
            WHERE c.tenant_id = ont_entity_dimension_bindings.tenant_id
              AND (
                  {_CUST_NK} = ont_entity_dimension_bindings.entity_key
                  OR EXISTS (
                      SELECT 1 FROM ont_canonical_merges cm
                      WHERE cm.tenant_id = c.tenant_id
                        AND cm.entity_type = 'customer'
                        AND cm.status = 'confirmed'
                        AND cm.member_key = {_CUST_NK}
                        AND cm.canonical_key = ont_entity_dimension_bindings.entity_key
                  )
              )
        )
    )
)"""

_FIVE_NEW_TABLES_SQL = f"""
-- ============ 1. 新表 1: std_sales_order_actors（订单实际开单/制单人伴生表） ============
CREATE TABLE std_sales_order_actors (
    tenant_id       TEXT NOT NULL CHECK (char_length(btrim(tenant_id)) BETWEEN 1 AND 64),
    order_id        BIGINT NOT NULL REFERENCES std_sales_orders(order_id) ON DELETE CASCADE,
    salesman_ref    TEXT NOT NULL DEFAULT '',
    creator_ref     TEXT NOT NULL DEFAULT '',
    source_system   TEXT NOT NULL DEFAULT 'default',
    import_batch_id BIGINT REFERENCES sync_batches(batch_id),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, order_id)
);
CREATE INDEX ix_std_order_actors_tenant_salesman
    ON std_sales_order_actors (tenant_id, salesman_ref)
    WHERE salesman_ref <> '';
CREATE INDEX ix_std_order_actors_tenant_creator
    ON std_sales_order_actors (tenant_id, creator_ref)
    WHERE creator_ref <> '';
ALTER TABLE std_sales_order_actors ENABLE ROW LEVEL SECURITY;
ALTER TABLE std_sales_order_actors FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_std_sales_order_actors_staff ON std_sales_order_actors
    TO smb_staff
    USING (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN {_STAFF}
    )
    WITH CHECK (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN {_STAFF}
    );
GRANT SELECT, INSERT, UPDATE ON std_sales_order_actors TO smb_staff;
REVOKE DELETE ON std_sales_order_actors FROM smb_app, smb_staff, smb_sales;
REVOKE ALL ON std_sales_order_actors FROM smb_sales;

-- ============ 2. 新表 2: ont_event_heads（租户级事件头串行锁表） ============
CREATE TABLE ont_event_heads (
    tenant_id  TEXT PRIMARY KEY CHECK (char_length(btrim(tenant_id)) BETWEEN 1 AND 64),
    last_seq   BIGINT NOT NULL DEFAULT 0 CHECK (last_seq >= 0),
    last_hash  CHAR(64) NOT NULL DEFAULT repeat('0', 64),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE ont_event_heads ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_event_heads FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_event_heads_staff ON ont_event_heads
    TO smb_staff
    USING (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN {_STAFF}
    )
    WITH CHECK (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN {_STAFF}
    );
GRANT SELECT, INSERT, UPDATE ON ont_event_heads TO smb_staff;
REVOKE DELETE ON ont_event_heads FROM smb_app, smb_staff, smb_sales;
REVOKE ALL ON ont_event_heads FROM smb_sales;

-- ============ 3. 新表 3: ont_events（PG 事务级单轨事件真相源） ============
CREATE TABLE ont_events (
    event_id     TEXT PRIMARY KEY CHECK (char_length(btrim(event_id)) BETWEEN 1 AND 128),
    tenant_id    TEXT NOT NULL CHECK (char_length(btrim(tenant_id)) BETWEEN 1 AND 64),
    seq          BIGINT NOT NULL CHECK (seq >= 1),
    event_type   TEXT NOT NULL CHECK (char_length(btrim(event_type)) BETWEEN 1 AND 64),
    occurred_at  TIMESTAMPTZ NOT NULL,
    prev_hash    CHAR(64) NOT NULL,
    event_hash   CHAR(64) NOT NULL,
    payload      JSONB NOT NULL DEFAULT '{{}}'::jsonb,
    actor        TEXT NOT NULL CHECK (char_length(btrim(actor)) BETWEEN 1 AND 120),
    evidence_ref TEXT NOT NULL DEFAULT '',
    UNIQUE (tenant_id, seq),
    UNIQUE (tenant_id, event_id)
);
CREATE INDEX ix_ont_events_tenant_type_seq
    ON ont_events (tenant_id, event_type, seq DESC);
ALTER TABLE ont_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_events FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_events_staff ON ont_events
    TO smb_staff
    USING (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN {_STAFF}
    )
    WITH CHECK (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN {_STAFF}
    );
GRANT SELECT, INSERT ON ont_events TO smb_staff;
REVOKE UPDATE, DELETE ON ont_events FROM smb_app, smb_staff, smb_sales;
REVOKE ALL ON ont_events FROM smb_sales;

-- ============ 4. 新表 4: ont_role_registry（角色本体 YAML 哈希登记表） ============
CREATE TABLE ont_role_registry (
    tenant_id       TEXT NOT NULL CHECK (char_length(btrim(tenant_id)) BETWEEN 1 AND 64),
    role_id         TEXT NOT NULL CHECK (char_length(btrim(role_id)) BETWEEN 1 AND 64),
    version         TEXT NOT NULL CHECK (char_length(btrim(version)) BETWEEN 1 AND 64),
    yaml_sha256     CHAR(64) NOT NULL,
    retired_at      TIMESTAMPTZ,
    source_event_id TEXT NOT NULL,
    updated_at      TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, role_id),
    FOREIGN KEY (tenant_id, source_event_id) REFERENCES ont_events(tenant_id, event_id)
);
ALTER TABLE ont_role_registry ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_role_registry FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_role_registry_staff ON ont_role_registry
    TO smb_staff
    USING (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN {_STAFF}
    )
    WITH CHECK (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN {_STAFF}
    );
CREATE POLICY rls_ont_role_registry_sales ON ont_role_registry
    FOR SELECT
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
        AND role_id = 'sales'
        AND retired_at IS NULL
    );
GRANT SELECT, INSERT, UPDATE ON ont_role_registry TO smb_staff;
GRANT SELECT ON ont_role_registry TO smb_sales;
REVOKE DELETE ON ont_role_registry FROM smb_app, smb_staff, smb_sales;

-- ============ 5. 新表 5: ont_process_exceptions（老板签认流程特例白名单） ============
CREATE TABLE ont_process_exceptions (
    exception_id    TEXT PRIMARY KEY CHECK (char_length(btrim(exception_id)) BETWEEN 1 AND 128),
    tenant_id       TEXT NOT NULL CHECK (char_length(btrim(tenant_id)) BETWEEN 1 AND 64),
    process_code    TEXT NOT NULL CHECK (char_length(btrim(process_code)) BETWEEN 1 AND 80),
    scope_type      TEXT NOT NULL CHECK (
        scope_type IN ('company', 'customer', 'warehouse', 'category', 'sku', 'route', 'rep')
    ),
    scope_value     TEXT NOT NULL CHECK (char_length(btrim(scope_value)) BETWEEN 1 AND 160),
    reason          TEXT NOT NULL DEFAULT '' CHECK (char_length(reason) <= 400),
    valid_from      DATE NOT NULL,
    review_by_date  DATE NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('active', 'expired', 'revoked')),
    source_event_id TEXT NOT NULL,
    updated_at      TIMESTAMPTZ NOT NULL,
    CHECK (review_by_date >= valid_from),
    FOREIGN KEY (tenant_id, source_event_id) REFERENCES ont_events(tenant_id, event_id)
);
CREATE INDEX ix_ont_proc_exc_lookup
    ON ont_process_exceptions (tenant_id, process_code, scope_type, scope_value, status)
    WHERE status = 'active';
CREATE INDEX ix_ont_proc_exc_review
    ON ont_process_exceptions (tenant_id, status, review_by_date)
    WHERE status = 'active';
ALTER TABLE ont_process_exceptions ENABLE ROW LEVEL SECURITY;
ALTER TABLE ont_process_exceptions FORCE ROW LEVEL SECURITY;
CREATE POLICY rls_ont_process_exceptions_staff ON ont_process_exceptions
    TO smb_staff
    USING (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN {_STAFF}
    )
    WITH CHECK (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN {_STAFF}
    );
GRANT SELECT, INSERT, UPDATE ON ont_process_exceptions TO smb_staff;
REVOKE DELETE ON ont_process_exceptions FROM smb_app, smb_staff, smb_sales;
REVOKE ALL ON ont_process_exceptions FROM smb_sales;
"""

_STD_ASSIGNMENTS_THREE_STEP_SQL = """
-- ============ 6. 已有表扩列 +1: std_assignments 三步零 DEFAULT 防洗白 DDL ============
-- Step 1: 严格无 DEFAULT 加列
ALTER TABLE std_assignments
    ADD COLUMN assignment_source TEXT NULL,
    ADD COLUMN import_batch_id   BIGINT NULL REFERENCES sync_batches(batch_id),
    ADD COLUMN grant_event_id    TEXT NULL;
ALTER TABLE std_assignments
    ADD CONSTRAINT fk_std_assignments_grant_event
    FOREIGN KEY (tenant_id, grant_event_id) REFERENCES ont_events(tenant_id, event_id);

-- Step 2: 显式保守回填并写 BACKFILL_MARKER 审计事件（绝不洗白存量未知归属）
DO $$
DECLARE
    v_rec     RECORD;
    v_seq     BIGINT;
    v_prev    CHAR(64);
    v_ev_id   TEXT;
    v_payload JSONB;
    v_hash    CHAR(64);
    v_now     TIMESTAMPTZ := clock_timestamp();
BEGIN
    UPDATE std_assignments a
    SET assignment_source = 'erp_master',
        import_batch_id = matched.batch_id
    FROM (
        SELECT DISTINCT ON (a2.assignment_id)
            a2.assignment_id,
            rd.batch_id
        FROM std_assignments a2
        JOIN std_customers c
          ON c.tenant_id = a2.tenant_id AND c.customer_id = a2.customer_id
        JOIN raw_documents rd
          ON rd.tenant_id = a2.tenant_id
         AND rd.doc_type = 'assignments'
         AND COALESCE(
             rd.payload->>'assignment_source',
             rd.payload->>'provenance',
             ''
         ) IN ('erp_master', 'stores_master')
         AND COALESCE(rd.payload->>'customer_name', '') = c.name
         AND COALESCE(rd.payload->>'rep_user_id', '') = a2.rep_user_id
        ORDER BY a2.assignment_id, rd.batch_id DESC
    ) matched
    WHERE a.assignment_id = matched.assignment_id
      AND a.assignment_source IS NULL;

    UPDATE std_assignments
    SET assignment_source = 'legacy_unknown'
    WHERE assignment_source IS NULL;

    FOR v_rec IN
        SELECT tenant_id,
               COUNT(*) FILTER (WHERE assignment_source = 'erp_master') AS erp_cnt,
               COUNT(*) FILTER (WHERE assignment_source = 'legacy_unknown') AS legacy_cnt
        FROM std_assignments
        GROUP BY tenant_id
    LOOP
        INSERT INTO ont_event_heads (tenant_id)
        VALUES (v_rec.tenant_id)
        ON CONFLICT (tenant_id) DO NOTHING;

        SELECT last_seq, last_hash INTO v_seq, v_prev
        FROM ont_event_heads
        WHERE tenant_id = v_rec.tenant_id
        FOR UPDATE;

        v_seq := v_seq + 1;
        v_ev_id := 'mig0027-backfill-' || v_rec.tenant_id || '-' || v_seq::text;
        v_payload := jsonb_build_object(
            'migration', '0027_org_process_ontology_v1',
            'erp_master_count', v_rec.erp_cnt,
            'legacy_unknown_count', v_rec.legacy_cnt
        );
        v_hash := encode(
            sha256(convert_to(
                v_prev || '|' || v_ev_id || '|BACKFILL_MARKER|' || v_payload::text,
                'UTF8'
            )),
            'hex'
        );

        INSERT INTO ont_events (
            event_id, tenant_id, seq, event_type, occurred_at,
            prev_hash, event_hash, payload, actor, evidence_ref
        ) VALUES (
            v_ev_id, v_rec.tenant_id, v_seq, 'BACKFILL_MARKER', v_now,
            v_prev, v_hash, v_payload, 'migration:0027',
            'migration://0027_org_process_ontology_v1'
        );

        UPDATE ont_event_heads
        SET last_seq = v_seq, last_hash = v_hash, updated_at = v_now
        WHERE tenant_id = v_rec.tenant_id;
    END LOOP;
END $$;

-- Step 3: SET NOT NULL（仍不设任何 DEFAULT）+ 三态证明硬约束 + 局部索引 + 业务员白名单 RLS
ALTER TABLE std_assignments
    ALTER COLUMN assignment_source SET NOT NULL;

ALTER TABLE std_assignments
    ADD CONSTRAINT ck_std_assignments_source_proof CHECK (
        (assignment_source = 'erp_master'
            AND import_batch_id IS NOT NULL
            AND grant_event_id IS NULL)
        OR (assignment_source = 'admin_grant'
            AND grant_event_id IS NOT NULL)
        OR (assignment_source = 'legacy_unknown'
            AND grant_event_id IS NULL)
    );

CREATE INDEX ix_std_assignments_active_valid_scope
    ON std_assignments (tenant_id, customer_id, rep_user_id)
    WHERE valid_to IS NULL AND assignment_source IN ('erp_master', 'admin_grant');

CREATE POLICY rls_std_assignments_sales_source ON std_assignments
    AS RESTRICTIVE
    FOR SELECT
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND current_setting('app.role', true) = 'sales'
        AND assignment_source IN ('erp_master', 'admin_grant')
    );
"""

_ONT_DIM_AND_REP_EXT_SQL = f"""
-- ============ 7. 已有表扩列 +2: ont_dimension_nodes.path_keys & rep 实体类型支持 ============
ALTER TABLE ont_dimension_nodes
    ADD COLUMN path_keys TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
    ADD COLUMN retired_at TIMESTAMPTZ NULL;

WITH RECURSIVE tree AS (
    SELECT tenant_id, node_key, ARRAY[node_key]::TEXT[] AS pkeys
    FROM ont_dimension_nodes
    WHERE parent_node_key IS NULL
    UNION ALL
    SELECT c.tenant_id, c.node_key, t.pkeys || c.node_key
    FROM ont_dimension_nodes c
    JOIN tree t ON t.tenant_id = c.tenant_id AND t.node_key = c.parent_node_key
    WHERE NOT (c.node_key = ANY(t.pkeys))
)
UPDATE ont_dimension_nodes n
SET path_keys = tree.pkeys
FROM tree
WHERE n.tenant_id = tree.tenant_id AND n.node_key = tree.node_key;

-- 动态放开四张既有本体表的 rep 实体类型 CHECK 约束
DO $$
DECLARE
    v_con TEXT;
BEGIN
    SELECT conname INTO v_con
    FROM pg_constraint
    WHERE conrelid = 'ont_dimensions'::regclass
      AND contype = 'c'
      AND pg_get_constraintdef(oid) LIKE '%target_entity_type%'
    LIMIT 1;
    IF v_con IS NOT NULL THEN
        EXECUTE format('ALTER TABLE ont_dimensions DROP CONSTRAINT %I', v_con);
    END IF;
    ALTER TABLE ont_dimensions
        ADD CONSTRAINT ck_ont_dimensions_target_entity_type
        CHECK (target_entity_type IN ('customer', 'product', 'warehouse', 'party', 'rep'));

    SELECT conname INTO v_con
    FROM pg_constraint
    WHERE conrelid = 'ont_entity_aliases'::regclass
      AND contype = 'c'
      AND pg_get_constraintdef(oid) LIKE '%entity_type%'
    LIMIT 1;
    IF v_con IS NOT NULL THEN
        EXECUTE format('ALTER TABLE ont_entity_aliases DROP CONSTRAINT %I', v_con);
    END IF;
    ALTER TABLE ont_entity_aliases
        ADD CONSTRAINT ck_ont_entity_aliases_entity_type
        CHECK (entity_type IN (
            'customer', 'product', 'pack', 'warehouse', 'party', 'dimension_node', 'rep'
        ));

    SELECT conname INTO v_con
    FROM pg_constraint
    WHERE conrelid = 'ont_entity_dimension_bindings'::regclass
      AND contype = 'c'
      AND pg_get_constraintdef(oid) LIKE '%entity_type%'
    LIMIT 1;
    IF v_con IS NOT NULL THEN
        EXECUTE format('ALTER TABLE ont_entity_dimension_bindings DROP CONSTRAINT %I', v_con);
    END IF;
    ALTER TABLE ont_entity_dimension_bindings
        ADD CONSTRAINT ck_ont_entity_dim_bindings_entity_type
        CHECK (entity_type IN ('customer', 'product', 'warehouse', 'party', 'rep'));

    SELECT conname INTO v_con
    FROM pg_constraint
    WHERE conrelid = 'ont_entity_attributes'::regclass
      AND contype = 'c'
      AND pg_get_constraintdef(oid) LIKE '%entity_type%'
    LIMIT 1;
    IF v_con IS NOT NULL THEN
        EXECUTE format('ALTER TABLE ont_entity_attributes DROP CONSTRAINT %I', v_con);
    END IF;
    ALTER TABLE ont_entity_attributes
        ADD CONSTRAINT ck_ont_entity_attributes_entity_type
        CHECK (entity_type IN ('customer', 'product', 'pack', 'warehouse', 'party', 'rep'));
END $$;

-- 受限组织路径辅助函数（避免 ont_dimension_nodes 自引用 RLS 递归）
CREATE OR REPLACE FUNCTION fn_sales_my_org_path_keys(p_tenant_id TEXT)
RETURNS TEXT[]
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_tenant TEXT := COALESCE(current_setting('app.tenant_id', true), '');
    v_role   TEXT := COALESCE(current_setting('app.role', true), '');
    v_user   TEXT := COALESCE(current_setting('app.user_id', true), '');
    v_keys   TEXT[];
BEGIN
    IF v_tenant = '' OR p_tenant_id IS DISTINCT FROM v_tenant OR v_role <> 'sales' THEN
        RETURN ARRAY[]::TEXT[];
    END IF;
    SELECT COALESCE(array_agg(DISTINCT pk), ARRAY[]::TEXT[])
    INTO v_keys
    FROM (
        SELECT unnest(n.path_keys) AS pk
        FROM ont_entity_dimension_bindings b
        JOIN ont_dimension_nodes n
          ON n.tenant_id = b.tenant_id
         AND n.node_key = b.node_key
         AND n.dim_key = 'org_unit'
         AND n.retired_at IS NULL
        WHERE b.tenant_id = v_tenant
          AND b.entity_type = 'rep'
          AND b.entity_key = 'rep:' || v_user
          AND b.dim_key = 'org_unit'
          AND b.valid_to IS NULL
    ) sub;
    RETURN COALESCE(v_keys, ARRAY[]::TEXT[]);
END;
$$;
REVOKE ALL ON FUNCTION fn_sales_my_org_path_keys(TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION fn_sales_my_org_path_keys(TEXT) TO smb_staff, smb_sales;

-- ont_dimension_nodes 按组角色拆分 RLS：业务员查 org_unit 仅限本人路径
DROP POLICY IF EXISTS rls_ont_dim_nodes_tenant ON ont_dimension_nodes;
CREATE POLICY rls_ont_dim_nodes_staff ON ont_dimension_nodes
    TO smb_staff
    USING (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN {_STAFF}
    )
    WITH CHECK (
        current_user = 'smb_staff'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) IN {_STAFF}
    );
CREATE POLICY rls_ont_dim_nodes_sales ON ont_dimension_nodes
    FOR SELECT
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
        AND (
            dim_key <> 'org_unit'
            OR (
                retired_at IS NULL
                AND node_key = ANY(fn_sales_my_org_path_keys(tenant_id))
            )
        )
    );

-- 收紧 ont_entity_aliases / ont_entity_attributes 对 entity_type='rep' 的业务员可见性（仅见本人）
DROP POLICY IF EXISTS rls_ont_aliases_scope ON ont_entity_aliases;
CREATE POLICY rls_ont_aliases_scope ON ont_entity_aliases
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (
            (scope = 'personal' AND owner_user_id = current_setting('app.user_id', true))
            OR (
                scope = 'company'
                AND (
                    current_setting('app.role', true) IN {_STAFF}
                    OR (
                        status = 'confirmed'
                        AND (
                            (entity_type = 'rep'
                                AND entity_key = 'rep:' || current_setting('app.user_id', true))
                            OR entity_type NOT IN ('customer', 'rep')
                            OR (
                                entity_type = 'customer'
                                AND EXISTS (
                                    SELECT 1 FROM std_customers c
                                    JOIN std_assignments a
                                      ON a.tenant_id = c.tenant_id
                                     AND a.customer_id = c.customer_id
                                     AND a.rep_user_id = current_setting('app.user_id', true)
                                     AND a.valid_to IS NULL
                                     AND {_VALID_SRC}
                                    WHERE c.tenant_id = ont_entity_aliases.tenant_id
                                      AND (
                                          {_CUST_NK} = ont_entity_aliases.entity_key
                                          OR EXISTS (
                                              SELECT 1 FROM ont_canonical_merges cm
                                              WHERE cm.tenant_id = c.tenant_id
                                                AND cm.entity_type = 'customer'
                                                AND cm.status = 'confirmed'
                                                AND cm.member_key = {_CUST_NK}
                                                AND cm.canonical_key = ont_entity_aliases.entity_key
                                          )
                                      )
                                )
                            )
                        )
                    )
                )
            )
        )
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

DROP POLICY IF EXISTS rls_ont_attrs_scope ON ont_entity_attributes;
CREATE POLICY rls_ont_attrs_scope ON ont_entity_attributes
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (
            current_setting('app.role', true) IN {_STAFF}
            OR (entity_type = 'rep'
                AND entity_key = 'rep:' || current_setting('app.user_id', true))
            OR entity_type NOT IN ('customer', 'rep')
            OR (
                entity_type = 'customer'
                AND EXISTS (
                    SELECT 1 FROM std_customers c
                    JOIN std_assignments a
                      ON a.tenant_id = c.tenant_id
                     AND a.customer_id = c.customer_id
                     AND a.rep_user_id = current_setting('app.user_id', true)
                     AND a.valid_to IS NULL
                     AND {_VALID_SRC}
                    WHERE c.tenant_id = ont_entity_attributes.tenant_id
                      AND (
                          {_CUST_NK} = ont_entity_attributes.entity_key
                          OR EXISTS (
                              SELECT 1 FROM ont_canonical_merges cm
                              WHERE cm.tenant_id = c.tenant_id
                                AND cm.entity_type = 'customer'
                                AND cm.status = 'confirmed'
                                AND cm.member_key = {_CUST_NK}
                                AND cm.canonical_key = ont_entity_attributes.entity_key
                          )
                      )
                )
            )
        )
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
"""

_FN_PROCESS_EXCEPTION_SQL = f"""
-- ============ 8. 受限只读安全函数：fn_is_process_exception_active ============
CREATE OR REPLACE FUNCTION fn_is_process_exception_active(
    p_tenant_id    TEXT,
    p_process_code TEXT,
    p_scope_type   TEXT,
    p_scope_value  TEXT,
    p_as_of_date   DATE DEFAULT CURRENT_DATE
) RETURNS BOOLEAN
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_tenant TEXT := COALESCE(current_setting('app.tenant_id', true), '');
    v_role   TEXT := COALESCE(current_setting('app.role', true), '');
    v_user   TEXT := COALESCE(current_setting('app.user_id', true), '');
    v_owned  BOOLEAN := FALSE;
BEGIN
    IF v_tenant = '' OR p_tenant_id IS DISTINCT FROM v_tenant THEN
        RETURN FALSE;
    END IF;

    IF v_role NOT IN ('boss', 'finance', 'ops', 'scm', 'admin', 'sales') THEN
        RETURN FALSE;
    END IF;

    IF v_role = 'sales' THEN
        IF p_scope_type = 'customer' THEN
            SELECT EXISTS (
                SELECT 1
                FROM std_customers c
                JOIN std_assignments a
                  ON a.tenant_id = c.tenant_id
                 AND a.customer_id = c.customer_id
                 AND a.rep_user_id = v_user
                 AND a.valid_to IS NULL
                 AND a.assignment_source IN ('erp_master', 'admin_grant')
                WHERE c.tenant_id = v_tenant
                  AND (
                      c.customer_id::text = p_scope_value
                      OR {_CUST_NK} = p_scope_value
                      OR EXISTS (
                          SELECT 1 FROM ont_canonical_merges cm
                          WHERE cm.tenant_id = c.tenant_id
                            AND cm.entity_type = 'customer'
                            AND cm.status = 'confirmed'
                            AND cm.canonical_key = p_scope_value
                            AND cm.member_key = {_CUST_NK}
                      )
                  )
            ) INTO v_owned;
            IF NOT v_owned THEN
                RETURN FALSE;
            END IF;
        ELSIF p_scope_type = 'rep' THEN
            IF p_scope_value NOT IN (v_user, 'rep:' || v_user) THEN
                RETURN FALSE;
            END IF;
        ELSIF p_scope_type NOT IN ('company', 'sku', 'category') THEN
            RETURN FALSE;
        END IF;
    END IF;

    RETURN EXISTS (
        SELECT 1
        FROM ont_process_exceptions e
        WHERE e.tenant_id = v_tenant
          AND e.process_code = p_process_code
          AND e.scope_type = p_scope_type
          AND e.scope_value = p_scope_value
          AND e.status = 'active'
          AND e.valid_from <= p_as_of_date
          AND e.review_by_date >= p_as_of_date
    );
END;
$$;
REVOKE ALL ON FUNCTION fn_is_process_exception_active(TEXT, TEXT, TEXT, TEXT, DATE) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION fn_is_process_exception_active(TEXT, TEXT, TEXT, TEXT, DATE)
    TO smb_staff, smb_sales;
"""


def upgrade() -> None:
    op.execute(_FIVE_NEW_TABLES_SQL)
    op.execute(_STD_ASSIGNMENTS_THREE_STEP_SQL)
    op.execute(_ONT_DIM_AND_REP_EXT_SQL)
    op.execute(_FN_PROCESS_EXCEPTION_SQL)

    # 收紧 0017 全量 smb_sales 策略：显式携带 assignment_source 白名单以命中局部索引
    for table, policy_base, sales_exists in _RESTRICTIVE_0017_TIGHTENED:
        op.execute(f"DROP POLICY IF EXISTS {policy_base}_sales ON {table}")
        op.execute(
            f"""
CREATE POLICY {policy_base}_sales ON {table}
    AS RESTRICTIVE
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND current_setting('app.role', true) = 'sales'
        AND {sales_exists}
    );
"""
        )

    op.execute("DROP POLICY IF EXISTS rls_ont_merges_scope_sales ON ont_canonical_merges")
    op.execute(
        f"""
CREATE POLICY rls_ont_merges_scope_sales ON ont_canonical_merges
    FOR SELECT
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
        AND {_MERGES_SALES_COND_TIGHT}
    );
"""
    )

    op.execute(
        "DROP POLICY IF EXISTS rls_ont_dim_bindings_scope_sales ON ont_entity_dimension_bindings"
    )
    op.execute(
        f"""
CREATE POLICY rls_ont_dim_bindings_scope_sales ON ont_entity_dimension_bindings
    FOR SELECT
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
        AND {_BINDINGS_SALES_COND_TIGHT}
    );
"""
    )


def downgrade() -> None:
    # 1) 恢复 0017 smb_sales 策略（去掉 assignment_source 条件，以便删除列）
    for table, policy_base, sales_exists in _RESTRICTIVE_0017_TIGHTENED:
        restored = sales_exists.replace(f"\n              AND {_VALID_SRC}", "").replace(
            f"\n             AND {_VALID_SRC}", ""
        )
        op.execute(f"DROP POLICY IF EXISTS {policy_base}_sales ON {table}")
        op.execute(
            f"""
CREATE POLICY {policy_base}_sales ON {table}
    AS RESTRICTIVE
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND current_setting('app.role', true) = 'sales'
        AND {restored}
    );
"""
        )

    merges_restored = _MERGES_SALES_COND_TIGHT.replace(f"\n             AND {_VALID_SRC}", "")
    op.execute("DROP POLICY IF EXISTS rls_ont_merges_scope_sales ON ont_canonical_merges")
    op.execute(
        f"""
CREATE POLICY rls_ont_merges_scope_sales ON ont_canonical_merges
    FOR SELECT
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
        AND {merges_restored}
    );
"""
    )

    bindings_restored = f"""(
    entity_type <> 'customer'
    OR EXISTS (
        SELECT 1 FROM std_customers c
        JOIN std_assignments a
          ON a.tenant_id = c.tenant_id
         AND a.customer_id = c.customer_id
         AND a.rep_user_id = current_setting('app.user_id', true)
         AND a.valid_to IS NULL
        WHERE c.tenant_id = ont_entity_dimension_bindings.tenant_id
          AND (
              {_CUST_NK} = ont_entity_dimension_bindings.entity_key
              OR EXISTS (
                  SELECT 1 FROM ont_canonical_merges cm
                  WHERE cm.tenant_id = c.tenant_id
                    AND cm.entity_type = 'customer'
                    AND cm.status = 'confirmed'
                    AND cm.member_key = {_CUST_NK}
                    AND cm.canonical_key = ont_entity_dimension_bindings.entity_key
              )
          )
    )
)"""
    op.execute(
        "DROP POLICY IF EXISTS rls_ont_dim_bindings_scope_sales ON ont_entity_dimension_bindings"
    )
    op.execute(
        f"""
CREATE POLICY rls_ont_dim_bindings_scope_sales ON ont_entity_dimension_bindings
    FOR SELECT
    TO smb_sales
    USING (
        current_user = 'smb_sales'
        AND tenant_id = current_setting('app.tenant_id', true)
        AND current_setting('app.role', true) = 'sales'
        AND {bindings_restored}
    );
"""
    )

    # 2) 恢复 ont_entity_aliases / ont_entity_attributes / ont_dimension_nodes 原策略与列
    op.execute(
        "DROP FUNCTION IF EXISTS fn_is_process_exception_active(TEXT, TEXT, TEXT, TEXT, DATE)"
    )
    op.execute("DROP POLICY IF EXISTS rls_ont_dim_nodes_staff ON ont_dimension_nodes")
    op.execute("DROP POLICY IF EXISTS rls_ont_dim_nodes_sales ON ont_dimension_nodes")
    op.execute(
        """
CREATE POLICY rls_ont_dim_nodes_tenant ON ont_dimension_nodes
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
"""
    )
    op.execute("DROP FUNCTION IF EXISTS fn_sales_my_org_path_keys(TEXT)")
    op.execute(
        "ALTER TABLE ont_dimension_nodes"
        " DROP COLUMN IF EXISTS retired_at,"
        " DROP COLUMN IF EXISTS path_keys"
    )

    op.execute("DROP POLICY IF EXISTS rls_ont_aliases_scope ON ont_entity_aliases")
    op.execute(
        f"""
CREATE POLICY rls_ont_aliases_scope ON ont_entity_aliases
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (
            (scope = 'personal' AND owner_user_id = current_setting('app.user_id', true))
            OR (
                scope = 'company'
                AND (
                    current_setting('app.role', true) IN {_STAFF}
                    OR (
                        status = 'confirmed'
                        AND (
                            entity_type <> 'customer'
                            OR EXISTS (
                                SELECT 1 FROM std_customers c
                                JOIN std_assignments a
                                  ON a.tenant_id = c.tenant_id
                                 AND a.customer_id = c.customer_id
                                 AND a.rep_user_id = current_setting('app.user_id', true)
                                 AND a.valid_to IS NULL
                                WHERE c.tenant_id = ont_entity_aliases.tenant_id
                                  AND (
                                      {_CUST_NK} = ont_entity_aliases.entity_key
                                      OR EXISTS (
                                          SELECT 1 FROM ont_canonical_merges cm
                                          WHERE cm.tenant_id = c.tenant_id
                                            AND cm.entity_type = 'customer'
                                            AND cm.status = 'confirmed'
                                            AND cm.member_key = {_CUST_NK}
                                            AND cm.canonical_key = ont_entity_aliases.entity_key
                                      )
                                  )
                            )
                        )
                    )
                )
            )
        )
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
"""
    )

    op.execute("DROP POLICY IF EXISTS rls_ont_attrs_scope ON ont_entity_attributes")
    op.execute(
        f"""
CREATE POLICY rls_ont_attrs_scope ON ont_entity_attributes
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND (
            current_setting('app.role', true) IN {_STAFF}
            OR entity_type <> 'customer'
            OR EXISTS (
                SELECT 1 FROM std_customers c
                JOIN std_assignments a
                  ON a.tenant_id = c.tenant_id
                 AND a.customer_id = c.customer_id
                 AND a.rep_user_id = current_setting('app.user_id', true)
                 AND a.valid_to IS NULL
                WHERE c.tenant_id = ont_entity_attributes.tenant_id
                  AND (
                      {_CUST_NK} = ont_entity_attributes.entity_key
                      OR EXISTS (
                          SELECT 1 FROM ont_canonical_merges cm
                          WHERE cm.tenant_id = c.tenant_id
                            AND cm.entity_type = 'customer'
                            AND cm.status = 'confirmed'
                            AND cm.member_key = {_CUST_NK}
                            AND cm.canonical_key = ont_entity_attributes.entity_key
                      )
                  )
            )
        )
    )
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));
"""
    )

    op.execute(
        "ALTER TABLE ont_dimensions DROP CONSTRAINT IF EXISTS ck_ont_dimensions_target_entity_type"
    )
    op.execute(
        "ALTER TABLE ont_dimensions ADD CONSTRAINT ont_dimensions_target_entity_type_check"
        " CHECK (target_entity_type IN ('customer', 'product', 'warehouse', 'party'))"
    )
    op.execute(
        "ALTER TABLE ont_entity_aliases"
        " DROP CONSTRAINT IF EXISTS ck_ont_entity_aliases_entity_type"
    )
    op.execute(
        "ALTER TABLE ont_entity_aliases ADD CONSTRAINT ont_entity_aliases_entity_type_check"
        " CHECK (entity_type IN ('customer', 'product', 'pack', 'warehouse', 'party',"
        " 'dimension_node'))"
    )
    op.execute(
        "ALTER TABLE ont_entity_dimension_bindings"
        " DROP CONSTRAINT IF EXISTS ck_ont_entity_dim_bindings_entity_type"
    )
    op.execute(
        "ALTER TABLE ont_entity_dimension_bindings"
        " ADD CONSTRAINT ont_entity_dimension_bindings_entity_type_check"
        " CHECK (entity_type IN ('customer', 'product', 'warehouse', 'party'))"
    )
    op.execute(
        "ALTER TABLE ont_entity_attributes"
        " DROP CONSTRAINT IF EXISTS ck_ont_entity_attributes_entity_type"
    )
    op.execute(
        "ALTER TABLE ont_entity_attributes"
        " ADD CONSTRAINT ont_entity_attributes_entity_type_check"
        " CHECK (entity_type IN ('customer', 'product', 'pack', 'warehouse', 'party'))"
    )

    # 3) 恢复 std_assignments 与卸载 5 张新表
    op.execute("DROP POLICY IF EXISTS rls_std_assignments_sales_source ON std_assignments")
    op.execute("DROP INDEX IF EXISTS ix_std_assignments_active_valid_scope")
    op.execute(
        "ALTER TABLE std_assignments DROP CONSTRAINT IF EXISTS ck_std_assignments_source_proof"
    )
    op.execute(
        "ALTER TABLE std_assignments DROP CONSTRAINT IF EXISTS fk_std_assignments_grant_event"
    )
    op.execute(
        "ALTER TABLE std_assignments"
        " DROP COLUMN IF EXISTS grant_event_id,"
        " DROP COLUMN IF EXISTS import_batch_id,"
        " DROP COLUMN IF EXISTS assignment_source"
    )

    for tbl in (
        "ont_process_exceptions",
        "ont_role_registry",
        "ont_events",
        "ont_event_heads",
        "std_sales_order_actors",
    ):
        op.execute(f"DROP TABLE IF EXISTS {tbl} CASCADE")
