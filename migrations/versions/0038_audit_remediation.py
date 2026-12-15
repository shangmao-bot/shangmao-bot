"""WO-53 对抗审计全量修复迁移：快照成本、行成本、零外传日志、雷达空批、行动幂等与核验门禁。"""

from __future__ import annotations

from alembic import op
from alembic.script import ScriptDirectory

revision = "0038_audit_remediation"
down_revision = "0037_action_evidence"
branch_labels = None
depends_on = None

_SCHEMA_UPGRADE_SQL = """
-- 1) F02: std_inventory_snapshots 保留快照来源总金额/单价与成本来源
ALTER TABLE std_inventory_snapshots
    ADD COLUMN IF NOT EXISTS book_value_cents BIGINT,
    ADD COLUMN IF NOT EXISTS unit_cost_cents BIGINT,
    ADD COLUMN IF NOT EXISTS cost_source TEXT;

ALTER TABLE std_inventory_snapshots
    DROP CONSTRAINT IF EXISTS ck_std_inventory_snapshots_cost_source,
    ADD CONSTRAINT ck_std_inventory_snapshots_cost_source
        CHECK (
            cost_source IS NULL
            OR cost_source IN ('snapshot_total', 'snapshot_unit', 'lots_sum', 'missing', 'conflict')
        );

-- 1b) 存量升级幂等回填历史库存快照成本（仅补未填行，绝不覆盖人工更正，无依据明确标 missing）
WITH arr_snaps AS MATERIALIZED (
    SELECT s.snapshot_id,
           s.on_hand,
           s.expiry_lots,
           CASE
               WHEN jsonb_typeof(s.expiry_lots) = 'array'
               THEN jsonb_array_length(s.expiry_lots)
               ELSE 0
           END AS lot_len
      FROM std_inventory_snapshots s
     WHERE s.cost_source IS NULL
       AND s.book_value_cents IS NULL
       AND s.unit_cost_cents IS NULL
       AND s.on_hand > 0
       AND CASE
               WHEN jsonb_typeof(s.expiry_lots) = 'array'
               THEN jsonb_array_length(s.expiry_lots) > 0
               ELSE FALSE
           END
),
lot_calc AS (
    SELECT s.snapshot_id,
           s.on_hand,
           s.lot_len,
           COUNT(*) FILTER (
               WHERE lot_qty_raw IS NOT NULL
                 AND lot_qty_raw ~ '^-?\\d+(\\.\\d+)?$'
                 AND CASE
                         WHEN lot_qty_raw ~ '^-?\\d+(\\.\\d+)?$'
                         THEN lot_qty_raw::numeric > 0
                         ELSE FALSE
                     END
           ) AS pos_lot_cnt,
           COUNT(*) FILTER (
               WHERE lot_qty_raw IS NULL
                  OR lot_qty_raw !~ '^-?\\d+(\\.\\d+)?$'
                  OR CASE
                         WHEN lot_qty_raw ~ '^-?\\d+(\\.\\d+)?$'
                         THEN lot_qty_raw::numeric <= 0
                         ELSE TRUE
                     END
                  OR lot_uc_cents IS NULL
                  OR lot_uc_cents <= 0
           ) AS bad_lot_cnt,
           SUM(
               CASE WHEN lot_qty_raw ~ '^-?\\d+(\\.\\d+)?$'
                    THEN CASE WHEN lot_qty_raw::numeric > 0
                              THEN lot_qty_raw::numeric ELSE 0 END
                    ELSE 0 END
           ) AS sum_qty,
           SUM(
               CASE WHEN lot_qty_raw ~ '^-?\\d+(\\.\\d+)?$'
                         AND lot_uc_cents IS NOT NULL AND lot_uc_cents > 0
                    THEN CASE WHEN lot_qty_raw::numeric > 0
                              THEN lot_qty_raw::numeric * lot_uc_cents ELSE 0 END
                    ELSE 0 END
           ) AS sum_val_cents
      FROM arr_snaps s
      CROSS JOIN LATERAL (
          SELECT COALESCE(
                     NULLIF(btrim(lot->>'on_hand'), ''),
                     NULLIF(btrim(lot->>'available'), ''),
                     NULLIF(btrim(lot->>'qty'), '')
                 ) AS lot_qty_raw,
                 CASE
                     WHEN NULLIF(btrim(lot->>'unit_cost'), '') ~ '^\\d+(\\.\\d+)?$'
                     THEN CASE WHEN (btrim(lot->>'unit_cost'))::numeric > 0
                               THEN (btrim(lot->>'unit_cost'))::numeric * 100
                               ELSE NULL END
                     WHEN NULLIF(btrim(lot->>'unit_cost_cents'), '') ~ '^\\d+(\\.\\d+)?$'
                     THEN CASE WHEN (btrim(lot->>'unit_cost_cents'))::numeric > 0
                               THEN (btrim(lot->>'unit_cost_cents'))::numeric
                               ELSE NULL END
                     ELSE NULL
                 END AS lot_uc_cents
            FROM jsonb_array_elements(
                     CASE
                         WHEN jsonb_typeof(s.expiry_lots) = 'array'
                         THEN s.expiry_lots
                         ELSE '[]'::jsonb
                     END
                 ) AS lot
      ) x
     GROUP BY s.snapshot_id, s.on_hand, s.lot_len
)
UPDATE std_inventory_snapshots s
   SET book_value_cents = ROUND(lc.sum_val_cents)::bigint,
       unit_cost_cents = ROUND(lc.sum_val_cents / lc.on_hand)::bigint,
       cost_source = CASE WHEN lc.lot_len > 1 THEN 'lots_sum' ELSE 'snapshot_unit' END
  FROM lot_calc lc
 WHERE s.snapshot_id = lc.snapshot_id
   AND lc.pos_lot_cnt > 0
   AND lc.bad_lot_cnt = 0
   AND ABS(lc.sum_qty - lc.on_hand) <= 0.0001
   AND lc.sum_val_cents > 0
   AND s.cost_source IS NULL
   AND s.book_value_cents IS NULL
   AND s.unit_cost_cents IS NULL;

WITH raw_snap AS (
    SELECT DISTINCT ON (s.snapshot_id)
           s.snapshot_id,
           s.on_hand,
           COALESCE(
               NULLIF(btrim(rd.payload->>'book_value'), ''),
               NULLIF(btrim(rd.payload->>'total_value'), '')
           ) AS raw_bv,
           NULLIF(btrim(rd.payload->>'unit_cost'), '') AS raw_uc,
           NULLIF(btrim(rd.payload->>'cost_source'), '') AS raw_cs
      FROM std_inventory_snapshots s
      JOIN std_warehouses w
        ON w.tenant_id = s.tenant_id AND w.warehouse_id = s.warehouse_id
      JOIN std_products p
        ON p.tenant_id = s.tenant_id AND p.product_id = s.product_id
      JOIN raw_documents rd
        ON rd.tenant_id = s.tenant_id
       AND rd.doc_type = 'inventory_snapshots'
       AND rd.payload->>'snapshot_date' = s.snapshot_date::text
       AND rd.payload->>'warehouse_name' = w.name
       AND rd.payload->>'sku' = p.sku
     WHERE s.cost_source IS NULL
       AND s.book_value_cents IS NULL
       AND s.unit_cost_cents IS NULL
     ORDER BY s.snapshot_id, rd.id DESC
)
UPDATE std_inventory_snapshots s
   SET book_value_cents = CASE
           WHEN rs.raw_cs IN ('missing', 'conflict') THEN NULL
           WHEN rs.raw_bv ~ '^\\d+(\\.\\d+)?$' AND rs.raw_bv::numeric > 0
           THEN ROUND(rs.raw_bv::numeric * 100)::bigint
           WHEN rs.raw_uc ~ '^\\d+(\\.\\d+)?$' AND rs.raw_uc::numeric > 0 AND s.on_hand > 0
           THEN ROUND(s.on_hand * rs.raw_uc::numeric * 100)::bigint
           ELSE NULL
       END,
       unit_cost_cents = CASE
           WHEN rs.raw_cs IN ('missing', 'conflict') THEN NULL
           WHEN rs.raw_uc ~ '^\\d+(\\.\\d+)?$' AND rs.raw_uc::numeric > 0
           THEN ROUND(rs.raw_uc::numeric * 100)::bigint
           WHEN rs.raw_bv ~ '^\\d+(\\.\\d+)?$' AND rs.raw_bv::numeric > 0 AND s.on_hand > 0
           THEN ROUND(rs.raw_bv::numeric * 100 / s.on_hand)::bigint
           ELSE NULL
       END,
       cost_source = CASE
           WHEN rs.raw_cs IN ('missing', 'conflict', 'lots_sum', 'snapshot_total', 'snapshot_unit')
           THEN rs.raw_cs
           WHEN rs.raw_bv ~ '^\\d+(\\.\\d+)?$' AND rs.raw_bv::numeric > 0 THEN 'snapshot_total'
           WHEN rs.raw_uc ~ '^\\d+(\\.\\d+)?$' AND rs.raw_uc::numeric > 0 AND s.on_hand > 0
           THEN 'snapshot_unit'
           ELSE 'missing'
       END
  FROM raw_snap rs
 WHERE s.snapshot_id = rs.snapshot_id
   AND s.cost_source IS NULL
   AND s.book_value_cents IS NULL
   AND s.unit_cost_cents IS NULL;

UPDATE std_inventory_snapshots
   SET cost_source = 'missing'
 WHERE cost_source IS NULL
   AND book_value_cents IS NULL
   AND unit_cost_cents IS NULL
   AND on_hand <> 0;

-- 2) F07: std_sales_order_lines 保留精确行级整分成本（smb_sales 通过列白名单保持零权限）
ALTER TABLE std_sales_order_lines
    ADD COLUMN IF NOT EXISTS cost_amount_cents BIGINT;

ALTER TABLE std_sales_order_lines
    DROP CONSTRAINT IF EXISTS ck_std_sales_order_lines_cost_amount,
    ADD CONSTRAINT ck_std_sales_order_lines_cost_amount
        CHECK (cost_amount_cents IS NULL OR cost_amount_cents >= 0);

-- 3) AR-F2: im_webhook_delivery_logs.status 增加 blocked_zero_egress
DO $$
DECLARE
    v_con TEXT;
BEGIN
    FOR v_con IN
        SELECT c.conname
          FROM pg_constraint c
          JOIN pg_class r ON r.oid = c.conrelid
          JOIN pg_namespace n ON n.oid = r.relnamespace
         WHERE n.nspname = 'public'
           AND r.relname = 'im_webhook_delivery_logs'
           AND c.contype = 'c'
           AND pg_get_constraintdef(c.oid) LIKE '%blocked_ssrf%'
    LOOP
        EXECUTE format('ALTER TABLE public.im_webhook_delivery_logs DROP CONSTRAINT %I', v_con);
    END LOOP;
END
$$;

ALTER TABLE im_webhook_delivery_logs
    DROP CONSTRAINT IF EXISTS ck_im_webhook_delivery_logs_status,
    ADD CONSTRAINT ck_im_webhook_delivery_logs_status
        CHECK (status IN (
            'sent', 'failed', 'blocked_sensitive', 'blocked_ssrf', 'blocked_zero_egress'
        ));

UPDATE im_webhook_delivery_logs
   SET status = 'blocked_zero_egress',
       error_message = CASE
           WHEN error_message = '[blocked_zero_egress]' THEN ''
           WHEN error_message LIKE '[blocked_zero_egress] %'
           THEN substr(error_message, length('[blocked_zero_egress] ') + 1)
           ELSE error_message
       END
 WHERE status = 'failed'
   AND error_message LIKE '[blocked_zero_egress]%';

-- 4) P-04: 售点雷达每次刷新按 list_type 留存批次元数据（支持成功空批）
CREATE TABLE IF NOT EXISTS sales_opportunity_batches (
    run_id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id      TEXT NOT NULL,
    batch_id       TEXT NOT NULL CHECK (char_length(btrim(batch_id)) BETWEEN 4 AND 64),
    list_type      TEXT NOT NULL CHECK (list_type IN (
        'high_pot_prospect',
        'high_pot_existing',
        'gap_sell',
        'brand_dist',
        'restock_due',
        'churn_alert'
    )),
    as_of_date     DATE NOT NULL,
    run_mode       TEXT NOT NULL CHECK (run_mode IN ('full_cloud', 'erp_cloud', 'local_fallback')),
    engine_version TEXT NOT NULL DEFAULT 'local-v2.2',
    status         TEXT NOT NULL DEFAULT 'succeeded' CHECK (status IN ('succeeded', 'failed')),
    item_count     INTEGER NOT NULL DEFAULT 0 CHECK (item_count >= 0),
    error_note     TEXT NOT NULL DEFAULT '',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, batch_id, list_type)
);

CREATE INDEX IF NOT EXISTS ix_opp_batches_tenant_list_latest
    ON sales_opportunity_batches (
        tenant_id, list_type, status, as_of_date DESC, created_at DESC, run_id DESC
    );

ALTER TABLE sales_opportunity_batches ENABLE ROW LEVEL SECURITY;
ALTER TABLE sales_opportunity_batches FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS rls_opp_batches_staff ON sales_opportunity_batches;
CREATE POLICY rls_opp_batches_staff ON sales_opportunity_batches
    TO smb_staff
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

DROP POLICY IF EXISTS rls_opp_batches_sales ON sales_opportunity_batches;
CREATE POLICY rls_opp_batches_sales ON sales_opportunity_batches
    FOR SELECT
    TO smb_sales
    USING (
        tenant_id = current_setting('app.tenant_id', true)
        AND list_type IN ('gap_sell', 'brand_dist', 'restock_due', 'churn_alert')
    );

GRANT SELECT, INSERT, UPDATE, DELETE ON sales_opportunity_batches TO smb_staff;
GRANT USAGE, SELECT ON SEQUENCE sales_opportunity_batches_run_id_seq TO smb_staff;
GRANT SELECT ON sales_opportunity_batches TO smb_sales;

-- 5) P-05: act_action_records 增加决定快照字段与活动幂等索引
ALTER TABLE act_action_records
    ADD COLUMN IF NOT EXISTS decision_title TEXT,
    ADD COLUMN IF NOT EXISTS decision_detail TEXT,
    ADD COLUMN IF NOT EXISTS source_ref TEXT,
    ADD COLUMN IF NOT EXISTS idempotency_key TEXT;

CREATE UNIQUE INDEX IF NOT EXISTS uq_act_records_active_idempotency
    ON act_action_records (tenant_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL AND status IN ('open', 'in_progress');

-- 6) AR-F9: 遥测留存清理租户发现函数
CREATE OR REPLACE FUNCTION fn_scheduler_list_telemetry_tenants()
RETURNS TABLE(tenant_id TEXT)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET row_security = off
AS $$
    SELECT DISTINCT t.tenant_id
      FROM public.telemetry_events t
     WHERE t.tenant_id NOT IN ('demo', 'smb-synthetic-demo')
     ORDER BY t.tenant_id;
$$;

REVOKE ALL ON FUNCTION fn_scheduler_list_telemetry_tenants() FROM PUBLIC, smb_sales;
GRANT EXECUTE ON FUNCTION fn_scheduler_list_telemetry_tenants() TO smb_app, smb_staff;
"""

_ACTION_GUARD_UPGRADE_SQL = """
CREATE OR REPLACE FUNCTION fn_act_action_records_guard()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET row_security = off
AS $$
DECLARE
    v_role TEXT := COALESCE(current_setting('app.role', true), '');
    v_user TEXT := COALESCE(current_setting('app.user_id', true), '');
BEGIN
    IF NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
       OR NEW.signal_id IS DISTINCT FROM OLD.signal_id
       OR NEW.card_id IS DISTINCT FROM OLD.card_id
       OR NEW.selected_option IS DISTINCT FROM OLD.selected_option
       OR NEW.owner_role IS DISTINCT FROM OLD.owner_role
       OR NEW.owner_user_id IS DISTINCT FROM OLD.owner_user_id
       OR NEW.billing_customer_id IS DISTINCT FROM OLD.billing_customer_id
       OR NEW.verification_level IS DISTINCT FROM OLD.verification_level
       OR NEW.due_date IS DISTINCT FROM OLD.due_date
       OR NEW.created_at IS DISTINCT FROM OLD.created_at
       OR NEW.decision_title IS DISTINCT FROM OLD.decision_title
       OR NEW.decision_detail IS DISTINCT FROM OLD.decision_detail
       OR NEW.source_ref IS DISTINCT FROM OLD.source_ref
       OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key THEN
        RAISE EXCEPTION 'act_action_records immutable columns cannot be modified';
    END IF;

    IF OLD.status IN ('verified_closed', 'rejected', 'expired') THEN
        RAISE EXCEPTION 'terminal action status % cannot be modified', OLD.status;
    END IF;

    IF NEW.status IN ('verified_closed', 'rejected', 'expired') THEN
        IF v_user <> '' AND NEW.closed_by IS DISTINCT FROM v_user THEN
            RAISE EXCEPTION 'closed_by must match session app.user_id';
        END IF;
        IF NEW.status = 'verified_closed' THEN
            PERFORM public.fn_verify_action_evidence_in_db(
                NEW.tenant_id,
                NEW.signal_id,
                NEW.verification_level,
                NEW.billing_customer_id,
                NEW.verification_evidence,
                COALESCE(NEW.closed_by, v_user)
            );
        END IF;
        IF NEW.status = 'expired' THEN
            IF v_role NOT IN ('boss', 'finance', 'admin') THEN
                RAISE EXCEPTION 'role % is not permitted to expire actions', v_role;
            END IF;
            IF NEW.closed_at IS NULL
               OR (NEW.closed_at AT TIME ZONE 'Asia/Shanghai')::date <= OLD.due_date THEN
                RAISE EXCEPTION 'action cannot be expired before due_date';
            END IF;
        END IF;
        IF NEW.status = 'rejected' THEN
            IF v_role NOT IN ('boss', 'finance', 'ops', 'scm', 'admin') THEN
                RAISE EXCEPTION 'role % is not permitted to reject actions', v_role;
            END IF;
        END IF;
    END IF;

    NEW.updated_at := now();
    RETURN NEW;
END;
$$;
"""

_VERIFICATION_HELPERS_SQL = """
CREATE OR REPLACE FUNCTION public.fn_action_window_covered(
    t TEXT, dom TEXT, d1 DATE, d2 DATE
) RETURNS BOOLEAN
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET row_security = off
AS $$
    SELECT d1 <= d2
       AND (
           SELECT COUNT(*)
             FROM (
                 SELECT DISTINCT ON (c.business_date) c.status
                   FROM public.sync_batch_coverage c
                  WHERE c.tenant_id = t
                    AND c.domain = dom
                    AND c.business_date BETWEEN d1 AND d2
                  ORDER BY c.business_date, c.coverage_id DESC
             ) latest
            WHERE latest.status = 'complete'
       ) = (d2 - d1 + 1);
$$;
REVOKE ALL ON FUNCTION public.fn_action_window_covered(TEXT, TEXT, DATE, DATE)
    FROM PUBLIC, smb_staff, smb_sales;

CREATE OR REPLACE FUNCTION public.fn_action_window_has_explicit_gap(
    t TEXT, dom TEXT, d1 DATE, d2 DATE
) RETURNS BOOLEAN
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET row_security = off
AS $$
    SELECT EXISTS (
        SELECT 1
          FROM (
              SELECT DISTINCT ON (c.business_date) c.status
                FROM public.sync_batch_coverage c
               WHERE c.tenant_id = t
                 AND c.domain = dom
                 AND c.business_date BETWEEN d1 AND d2
               ORDER BY c.business_date, c.coverage_id DESC
          ) latest
         WHERE latest.status <> 'complete'
    );
$$;
REVOKE ALL ON FUNCTION public.fn_action_window_has_explicit_gap(TEXT, TEXT, DATE, DATE)
    FROM PUBLIC, smb_staff, smb_sales;

CREATE OR REPLACE FUNCTION public.fn_action_has_pending_returns(
    t TEXT, d1 DATE, d2 DATE
) RETURNS BOOLEAN
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET row_security = off
AS $$
    SELECT EXISTS (
        SELECT 1
          FROM public.std_returns r
         WHERE r.tenant_id = t
           AND r.return_status = 'pending'
           AND COALESCE(r.is_reversal, FALSE) = FALSE
           AND r.business_date BETWEEN d1 AND d2
    );
$$;
REVOKE ALL ON FUNCTION public.fn_action_has_pending_returns(TEXT, DATE, DATE)
    FROM PUBLIC, smb_staff, smb_sales;

CREATE OR REPLACE FUNCTION public.fn_action_stock_resolved(
    t TEXT, sid BIGINT, dtype TEXT, docs TEXT[], cutoff DATE
) RETURNS BOOLEAN
LANGUAGE plpgsql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET row_security = off
AS $$
DECLARE
    v_sig_eid   TEXT;
    v_ev_docs   JSONB;
    v_created   DATE;
    v_snap_str  TEXT;
    v_snap_id   BIGINT;
    v_wh_id       BIGINT;
    v_prod_id     BIGINT;
    v_snap_dt     DATE;
    v_snap_synced TIMESTAMPTZ;
    v_wh_name     TEXT;
    v_sku         TEXT;
    v_min_dt      DATE := cutoff - 30;
    v_expected    BIGINT := COALESCE(cardinality(docs), 0);
    v_found       BIGINT := 0;
    v_latest_oh   NUMERIC;
BEGIN
    IF v_expected = 0 OR dtype NOT IN ('stock_count', 'inventory_move', 'purchase_order') THEN
        RETURN FALSE;
    END IF;

    SELECT s.entity_id, s.evidence_docs, (s.created_at AT TIME ZONE 'Asia/Shanghai')::date
      INTO v_sig_eid, v_ev_docs, v_created
      FROM public.sig_signal_events s
     WHERE s.tenant_id = t
       AND s.signal_id = sid
       AND s.signal_code = 'sf_03';
    IF NOT FOUND THEN
        RETURN FALSE;
    END IF;

    v_snap_str := substring(COALESCE(v_sig_eid, '') FROM '^INV-(\\d+)$');
    IF v_snap_str IS NULL AND jsonb_typeof(v_ev_docs) = 'array' THEN
        SELECT substring((elem #>> '{}') FROM '^INV-(\\d+)$')
          INTO v_snap_str
          FROM jsonb_array_elements(v_ev_docs) AS elem
         WHERE (elem #>> '{}') ~ '^INV-\\d+$'
         LIMIT 1;
    END IF;

    IF v_snap_str IS NOT NULL THEN
        v_snap_id := v_snap_str::BIGINT;
        SELECT snap.warehouse_id, snap.product_id, snap.snapshot_date,
               snap.synced_at, w.name, p.sku
          INTO v_wh_id, v_prod_id, v_snap_dt, v_snap_synced, v_wh_name, v_sku
          FROM public.std_inventory_snapshots snap
          JOIN public.std_warehouses w
            ON w.tenant_id = snap.tenant_id AND w.warehouse_id = snap.warehouse_id
          JOIN public.std_products p
            ON p.tenant_id = snap.tenant_id AND p.product_id = snap.product_id
         WHERE snap.tenant_id = t
           AND snap.snapshot_id = v_snap_id;
        IF NOT FOUND THEN
            RETURN FALSE;
        END IF;
        IF v_snap_dt <= cutoff THEN
            v_min_dt := GREATEST(v_min_dt, v_snap_dt);
        END IF;
    ELSE
        SELECT w.warehouse_id, w.name
          INTO v_wh_id, v_wh_name
          FROM public.std_warehouses w
         WHERE w.tenant_id = t
           AND w.name = v_sig_eid
         LIMIT 1;
    END IF;

    IF v_created IS NOT NULL AND v_created <= cutoff THEN
        v_min_dt := GREATEST(v_min_dt, v_created);
    END IF;

    IF dtype = 'stock_count' THEN
        SELECT COUNT(DISTINCT sc.doc_no)
          INTO v_found
          FROM public.std_stock_counts sc
         WHERE sc.tenant_id = t
           AND sc.doc_no = ANY(docs)
           AND sc.business_date BETWEEN v_min_dt AND cutoff
           AND (
               v_snap_dt IS NULL
               OR sc.business_date > v_snap_dt
               OR (
                   sc.business_date = v_snap_dt
                   AND (v_snap_synced IS NULL OR sc.synced_at >= v_snap_synced)
               )
           )
           AND (v_wh_name IS NULL OR sc.warehouse_name = v_wh_name)
           AND EXISTS (
               SELECT 1
                 FROM public.std_stock_count_lines scl
                WHERE scl.tenant_id = sc.tenant_id
                  AND scl.doc_no = sc.doc_no
                  AND scl.counted_qty >= 0
                  AND (v_sku IS NULL OR scl.sku = v_sku)
           );
        IF v_found < v_expected THEN
            RETURN FALSE;
        END IF;
        IF v_wh_id IS NOT NULL AND v_prod_id IS NOT NULL THEN
            SELECT snap.on_hand, snap.snapshot_date
              INTO v_latest_oh, v_snap_dt
              FROM public.std_inventory_snapshots snap
             WHERE snap.tenant_id = t
               AND snap.warehouse_id = v_wh_id
               AND snap.product_id = v_prod_id
               AND snap.snapshot_date <= cutoff
             ORDER BY snap.snapshot_date DESC, snap.snapshot_id DESC
             LIMIT 1;
            IF FOUND AND v_latest_oh < 0 THEN
                RETURN FALSE;
            END IF;
        ELSIF v_wh_id IS NOT NULL THEN
            IF EXISTS (
                SELECT 1
                  FROM (
                      SELECT DISTINCT ON (snap.product_id) snap.on_hand
                        FROM public.std_inventory_snapshots snap
                       WHERE snap.tenant_id = t
                         AND snap.warehouse_id = v_wh_id
                         AND snap.snapshot_date <= cutoff
                       ORDER BY snap.product_id, snap.snapshot_date DESC, snap.snapshot_id DESC
                  ) cur_snap
                 WHERE cur_snap.on_hand < 0
            ) THEN
                RETURN FALSE;
            END IF;
        END IF;
        RETURN TRUE;
    ELSIF dtype = 'inventory_move' THEN
        SELECT COUNT(DISTINCT m.doc_no)
          INTO v_found
          FROM public.std_inventory_moves m
         WHERE m.tenant_id = t
           AND m.doc_no = ANY(docs)
           AND m.business_date BETWEEN v_min_dt AND cutoff
           AND (v_sku IS NULL OR m.sku = v_sku)
           AND (
               v_wh_name IS NULL
               OR m.to_warehouse = v_wh_name
               OR m.from_warehouse = v_wh_name
           );
        IF v_found < v_expected THEN
            RETURN FALSE;
        END IF;
    ELSIF dtype = 'purchase_order' THEN
        SELECT COUNT(DISTINCT po.doc_no)
          INTO v_found
          FROM public.std_purchase_orders po
         WHERE po.tenant_id = t
           AND po.doc_no = ANY(docs)
           AND po.po_status = 'confirmed'
           AND COALESCE(po.is_reversal, FALSE) = FALSE
           AND po.business_date BETWEEN v_min_dt AND cutoff
           AND NOT EXISTS (
               SELECT 1 FROM public.std_purchase_orders prv
                WHERE prv.tenant_id = po.tenant_id
                  AND prv.po_status = 'confirmed'
                  AND prv.is_reversal = TRUE
                  AND prv.original_doc_id = po.po_id
           )
           AND (
               v_sku IS NULL
               OR EXISTS (
                   SELECT 1
                     FROM public.std_purchase_order_lines pol
                     JOIN public.std_products sp
                       ON sp.tenant_id = t AND sp.product_id = pol.product_id
                    WHERE pol.tenant_id = t
                      AND pol.po_id = po.po_id
                      AND sp.sku = v_sku
               )
           );
        IF v_found < v_expected THEN
            RETURN FALSE;
        END IF;
    END IF;

    IF v_wh_id IS NOT NULL AND v_prod_id IS NOT NULL THEN
        SELECT snap.on_hand
          INTO v_latest_oh
          FROM public.std_inventory_snapshots snap
         WHERE snap.tenant_id = t
           AND snap.warehouse_id = v_wh_id
           AND snap.product_id = v_prod_id
           AND snap.snapshot_date <= cutoff
         ORDER BY snap.snapshot_date DESC, snap.snapshot_id DESC
         LIMIT 1;
        IF NOT FOUND OR v_latest_oh < 0 THEN
            RETURN FALSE;
        END IF;
    ELSIF v_wh_id IS NOT NULL THEN
        IF EXISTS (
            SELECT 1
              FROM (
                  SELECT DISTINCT ON (snap.product_id) snap.on_hand
                    FROM public.std_inventory_snapshots snap
                   WHERE snap.tenant_id = t
                     AND snap.warehouse_id = v_wh_id
                     AND snap.snapshot_date <= cutoff
                   ORDER BY snap.product_id, snap.snapshot_date DESC, snap.snapshot_id DESC
              ) cur_snap
             WHERE cur_snap.on_hand < 0
        ) THEN
            RETURN FALSE;
        END IF;
    END IF;

    RETURN TRUE;
END;
$$;
REVOKE ALL ON FUNCTION public.fn_action_stock_resolved(TEXT, BIGINT, TEXT, TEXT[], DATE)
    FROM PUBLIC, smb_staff, smb_sales;
"""

_VERIFY_FN_0038_SQL = """
CREATE OR REPLACE FUNCTION fn_verify_action_evidence_in_db(
    p_tenant_id TEXT,
    p_signal_id BIGINT,
    p_vlevel TEXT,
    p_bc BIGINT,
    p_evidence JSONB,
    p_actor TEXT
)
RETURNS VOID
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
SET row_security = off
AS $$
DECLARE
    v_sig_code   TEXT;
    v_sig_etype  TEXT;
    v_sig_eid    TEXT;
    v_sig_bc     BIGINT;
    v_eff_bc     BIGINT;
    v_sku        TEXT;
    v_doc_type   TEXT;
    v_docs       TEXT[];
    v_ver_str    TEXT;
    v_ver_dt     DATE;
    v_min_dt     DATE;
    v_expected   BIGINT := 0;
    v_found      BIGINT := 0;
    v_mkey       TEXT;
    v_win_num    NUMERIC;
    v_win        INT;
    v_as_of      DATE;
    v_obs_s      DATE;
    v_base_e     DATE;
    v_base_s     DATE;
    v_base_v     NUMERIC := 0;
    v_obs_v      NUMERIC := 0;
    v_today      DATE := (now() AT TIME ZONE 'Asia/Shanghai')::date;
    v_created_dt DATE;
    v_po_sku     TEXT;
BEGIN
    IF p_evidence IS NULL OR jsonb_typeof(p_evidence) <> 'object' THEN
        RAISE EXCEPTION 'verification_evidence must be a JSON object'
            USING ERRCODE = 'check_violation';
    END IF;

    SELECT s.signal_code, s.entity_type, s.entity_id, s.billing_customer_id,
           COALESCE(
               (SELECT (
                   COALESCE(
                       MIN(a.created_at) FILTER (WHERE a.status IN ('open', 'in_progress')),
                       MAX(a.created_at)
                   ) AT TIME ZONE 'Asia/Shanghai'
               )::date
                  FROM public.act_action_records a
                 WHERE a.tenant_id = p_tenant_id
                   AND a.signal_id = p_signal_id
                   AND a.verification_level = p_vlevel),
               (s.created_at AT TIME ZONE 'Asia/Shanghai')::date
           )
      INTO v_sig_code, v_sig_etype, v_sig_eid, v_sig_bc, v_created_dt
      FROM public.sig_signal_events s
     WHERE s.tenant_id = p_tenant_id
       AND s.signal_id = p_signal_id;

    v_eff_bc := COALESCE(
        p_bc,
        v_sig_bc,
        CASE
            WHEN v_sig_etype = 'customer' AND COALESCE(v_sig_eid, '') ~ '^\\d+$'
            THEN v_sig_eid::BIGINT
            ELSE NULL
        END
    );
    v_sku := CASE
        WHEN v_eff_bc IS NULL AND v_sig_etype = 'product' AND COALESCE(v_sig_eid, '') <> ''
        THEN v_sig_eid
        ELSE NULL
    END;

    IF p_vlevel = 'C_owner_report' THEN
        IF COALESCE(p_evidence->>'confidence_tier', '') <> 'level_c_self_reported_unverified_by_erp'
           OR length(trim(COALESCE(p_evidence->>'report_summary', ''))) < 4
           OR COALESCE(p_evidence->>'reported_by', '') = ''
           OR (COALESCE(p_actor, '') <> '' AND COALESCE(p_evidence->>'reported_by', '') <> p_actor)
        THEN
            RAISE EXCEPTION 'Level C reported_by must match actor and summary >= 4 chars'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN;
    END IF;

    IF p_vlevel = 'A_direct_erp_doc' THEN
        IF COALESCE(p_evidence->>'confidence_tier', '') <> 'level_a_erp_verified'
           OR COALESCE(jsonb_typeof(p_evidence->'erp_doc_nos'), '') <> 'array'
           OR jsonb_array_length(p_evidence->'erp_doc_nos') = 0
        THEN
            RAISE EXCEPTION 'Level A requires non-empty erp_doc_nos and level_a_erp_verified'
                USING ERRCODE = 'check_violation';
        END IF;

        IF EXISTS (
            SELECT 1
              FROM jsonb_array_elements(p_evidence->'erp_doc_nos') AS elem
             WHERE jsonb_typeof(elem) <> 'string'
                OR length(trim(elem #>> '{}')) = 0
        ) THEN
            RAISE EXCEPTION 'Level A erp_doc_nos must contain only non-empty strings'
                USING ERRCODE = 'check_violation';
        END IF;

        v_ver_str := substring(
            COALESCE(p_evidence->>'verified_at', '') from '^(\\d{4}-\\d{2}-\\d{2})'
        );
        IF v_ver_str IS NULL THEN
            RAISE EXCEPTION 'Level A requires valid ISO verified_at date'
                USING ERRCODE = 'check_violation';
        END IF;
        BEGIN
            v_ver_dt := v_ver_str::DATE;
        EXCEPTION WHEN OTHERS THEN
            RAISE EXCEPTION 'Level A verified_at is not a valid calendar date'
                USING ERRCODE = 'check_violation';
        END;
        IF v_ver_dt > v_today OR v_ver_dt < v_today - 30 THEN
            RAISE EXCEPTION
                'Level A verified_at % out of server window '
                '[Asia/Shanghai today-30, Asia/Shanghai today]',
                v_ver_dt
                USING ERRCODE = 'check_violation';
        END IF;
        v_min_dt := v_ver_dt - 30;

        v_doc_type := COALESCE(p_evidence->>'doc_type', '');
        SELECT ARRAY(
            SELECT DISTINCT trim(elem #>> '{}')
              FROM jsonb_array_elements(p_evidence->'erp_doc_nos') AS elem
        ) INTO v_docs;
        v_expected := COALESCE(cardinality(v_docs), 0);
        IF v_expected = 0 THEN
            RAISE EXCEPTION 'Level A requires non-empty erp_doc_nos'
                USING ERRCODE = 'check_violation';
        END IF;

        -- P-01: 按策略卡信号类型限定允许的 A 级凭据类型
        IF (v_sig_code = 'sf_02' AND v_doc_type <> 'payment')
           OR (v_sig_code = 'sf_01' AND v_doc_type <> 'payment')
           OR (
               v_sig_code = 'sf_03'
               AND v_doc_type NOT IN ('stock_count', 'inventory_move', 'purchase_order')
           )
           OR (
               v_sig_code = 'S1'
               AND v_doc_type NOT IN (
                   'purchase_order', 'inventory_move', 'sales_order', 'delivery'
               )
           )
           OR (
               v_sig_code = 'S2'
               AND v_doc_type NOT IN ('sales_order', 'delivery', 'inventory_move')
           )
           OR (v_sig_code = 'S4' AND v_doc_type NOT IN ('payment', 'policy'))
           OR (
               v_sig_code = 'sf_04'
               AND v_doc_type NOT IN ('return_order', 'sales_order', 'delivery')
           )
           OR (v_sig_code = 'sf_05' AND v_doc_type NOT IN ('policy', 'sales_order'))
           OR (
               v_sig_code = 'sf_06'
               AND v_doc_type NOT IN ('policy', 'sales_order', 'purchase_order', 'inventory_move')
           )
        THEN
            RAISE EXCEPTION 'Level A doc_type % is not valid for signal_code %',
                v_doc_type, COALESCE(v_sig_code, '')
                USING ERRCODE = 'check_violation';
        END IF;

        IF v_doc_type = 'sales_order' THEN
            SELECT COUNT(DISTINCT o.doc_no) INTO v_found
              FROM public.std_sales_orders o
             WHERE o.tenant_id = p_tenant_id
               AND o.doc_no = ANY(v_docs)
               AND o.order_status = 'confirmed'
               AND (
                   (v_sig_code = 'sf_05' AND COALESCE(o.is_reversal, FALSE) = TRUE)
                   OR (
                       COALESCE(v_sig_code, '') <> 'sf_05'
                       AND COALESCE(o.is_reversal, FALSE) = FALSE
                       AND NOT EXISTS (
                           SELECT 1 FROM public.std_sales_orders rv
                            WHERE rv.tenant_id = o.tenant_id
                              AND rv.order_status = 'confirmed'
                              AND rv.is_reversal = TRUE
                              AND rv.original_doc_id = o.order_id
                       )
                   )
               )
               AND o.business_date BETWEEN v_min_dt AND v_ver_dt
               AND (
                   v_eff_bc IS NULL
                   OR o.billing_customer_id = v_eff_bc
                   OR o.delivery_store_id = v_eff_bc
                   OR EXISTS (
                       SELECT 1 FROM public.std_customers c
                        WHERE c.tenant_id = p_tenant_id
                          AND c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                          AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                   )
               )
               AND (
                   v_sku IS NULL
                   OR EXISTS (
                       SELECT 1 FROM public.std_sales_order_lines sl
                       JOIN public.std_products sp
                         ON sp.tenant_id = p_tenant_id AND sp.product_id = sl.product_id
                      WHERE sl.tenant_id = p_tenant_id
                        AND sl.order_id = o.order_id
                        AND sp.sku = v_sku
                   )
               );
        ELSIF v_doc_type = 'payment' THEN
            SELECT COUNT(DISTINCT p.doc_no) INTO v_found
              FROM public.std_payments p
              LEFT JOIN public.std_customers c
                ON c.tenant_id = p.tenant_id AND c.customer_id = p.customer_id
             WHERE p.tenant_id = p_tenant_id
               AND p.doc_no = ANY(v_docs)
               AND p.business_date BETWEEN v_min_dt AND v_ver_dt
               AND (
                   v_eff_bc IS NULL
                   OR p.customer_id = v_eff_bc
                   OR COALESCE(c.billing_customer_id, p.customer_id) = v_eff_bc
               );
        ELSIF v_doc_type = 'return_order' THEN
            SELECT COUNT(DISTINCT r.doc_no) INTO v_found
              FROM public.std_returns r
              LEFT JOIN public.std_customers c
                ON c.tenant_id = r.tenant_id AND c.customer_id = r.customer_id
             WHERE r.tenant_id = p_tenant_id
               AND r.doc_no = ANY(v_docs)
               AND r.return_status = 'confirmed'
               AND COALESCE(r.is_reversal, FALSE) = FALSE
               AND r.business_date BETWEEN v_min_dt AND v_ver_dt
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_returns rrv
                    WHERE rrv.tenant_id = r.tenant_id
                      AND rrv.is_reversal = TRUE
                      AND rrv.return_status = 'confirmed'
                      AND rrv.original_doc_id = r.return_id
               )
               AND (
                   v_eff_bc IS NULL
                   OR r.customer_id = v_eff_bc
                   OR COALESCE(c.billing_customer_id, r.customer_id) = v_eff_bc
               );
        ELSIF v_doc_type = 'delivery' THEN
            SELECT COUNT(DISTINCT d.doc_no) INTO v_found
              FROM public.std_deliveries d
              LEFT JOIN public.std_sales_orders o
                ON o.tenant_id = d.tenant_id AND o.order_id = d.sales_order_id
             WHERE d.tenant_id = p_tenant_id
               AND d.doc_no = ANY(v_docs)
               AND COALESCE(d.is_reversal, FALSE) = FALSE
               AND d.business_date BETWEEN v_min_dt AND v_ver_dt
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_deliveries drv
                    WHERE drv.tenant_id = d.tenant_id
                      AND drv.is_reversal = TRUE
                      AND drv.original_doc_id = d.delivery_id
               )
               AND (
                   v_eff_bc IS NULL
                   OR o.billing_customer_id = v_eff_bc
                   OR o.delivery_store_id = v_eff_bc
                   OR EXISTS (
                       SELECT 1 FROM public.std_customers c
                        WHERE c.tenant_id = p_tenant_id
                          AND c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                          AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                   )
               )
               AND (
                   v_sku IS NULL
                   OR EXISTS (
                       SELECT 1 FROM public.std_delivery_lines dl
                       JOIN public.std_products sp
                         ON sp.tenant_id = p_tenant_id AND sp.product_id = dl.product_id
                      WHERE dl.tenant_id = p_tenant_id
                        AND dl.delivery_id = d.delivery_id
                        AND sp.sku = v_sku
                   )
               );
        ELSIF v_doc_type = 'purchase_order' THEN
            v_po_sku := CASE
                WHEN v_sig_etype = 'product' AND COALESCE(v_sig_eid, '') <> ''
                THEN v_sig_eid
                ELSE NULL
            END;
            SELECT COUNT(DISTINCT po.doc_no) INTO v_found
              FROM public.std_purchase_orders po
             WHERE po.tenant_id = p_tenant_id
               AND po.doc_no = ANY(v_docs)
               AND po.po_status = 'confirmed'
               AND COALESCE(po.is_reversal, FALSE) = FALSE
               AND po.business_date BETWEEN (
                   CASE WHEN v_created_dt IS NOT NULL AND v_created_dt <= v_ver_dt
                        THEN GREATEST(v_min_dt, v_created_dt)
                        ELSE v_min_dt
                   END
               ) AND v_ver_dt
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_purchase_orders prv
                    WHERE prv.tenant_id = po.tenant_id
                      AND prv.po_status = 'confirmed'
                      AND prv.is_reversal = TRUE
                      AND prv.original_doc_id = po.po_id
               )
               AND (
                   v_po_sku IS NULL
                   OR EXISTS (
                       SELECT 1 FROM public.std_purchase_order_lines pol
                       JOIN public.std_products sp
                         ON sp.product_id = pol.product_id
                        AND sp.tenant_id = p_tenant_id
                      WHERE pol.po_id = po.po_id
                        AND pol.tenant_id = p_tenant_id
                        AND sp.sku = v_po_sku
                   )
               );
        ELSIF v_doc_type = 'stock_count' THEN
            SELECT COUNT(DISTINCT sc.doc_no) INTO v_found
              FROM public.std_stock_counts sc
             WHERE sc.tenant_id = p_tenant_id
               AND sc.doc_no = ANY(v_docs)
               AND sc.business_date BETWEEN v_min_dt AND v_ver_dt
               AND EXISTS (
                   SELECT 1 FROM public.std_stock_count_lines scl
                    WHERE scl.tenant_id = sc.tenant_id
                      AND scl.doc_no = sc.doc_no
                      AND scl.counted_qty >= 0
                      AND (v_sku IS NULL OR scl.sku = v_sku)
               );
        ELSIF v_doc_type = 'inventory_move' THEN
            SELECT COUNT(DISTINCT m.doc_no) INTO v_found
              FROM public.std_inventory_moves m
             WHERE m.tenant_id = p_tenant_id
               AND m.doc_no = ANY(v_docs)
               AND m.business_date BETWEEN (
                   CASE WHEN v_created_dt IS NOT NULL AND v_created_dt <= v_ver_dt
                        THEN GREATEST(v_min_dt, v_created_dt)
                        ELSE v_min_dt
                   END
               ) AND v_ver_dt
               AND (v_sku IS NULL OR m.sku = v_sku);
        ELSIF v_doc_type = 'policy' THEN
            SELECT COUNT(DISTINCT pl.name) INTO v_found
              FROM public.std_policies pl
             WHERE pl.tenant_id = p_tenant_id
               AND pl.name = ANY(v_docs)
               AND (pl.valid_from IS NULL OR pl.valid_from <= v_ver_dt)
               AND (
                   pl.valid_to IS NULL
                   OR (v_sig_code = 'sf_05' AND pl.valid_to >= v_ver_dt)
                   OR (COALESCE(v_sig_code, '') <> 'sf_05' AND pl.valid_to >= v_min_dt)
               );
        ELSE
            RAISE EXCEPTION 'unsupported Level A doc_type: %', v_doc_type
                USING ERRCODE = 'check_violation';
        END IF;

        IF v_found < v_expected THEN
            RAISE EXCEPTION 'Level A ERP document verification failed in DB'
                USING ERRCODE = 'check_violation';
        END IF;

        IF v_sig_code = 'sf_02'
           AND NOT public.fn_action_payment_cleared(p_tenant_id, p_signal_id, v_docs, v_ver_dt)
        THEN
            RAISE EXCEPTION 'Level A payment evidence not reconciled'
                USING ERRCODE = 'check_violation';
        END IF;

        IF v_sig_code = 'sf_03'
           AND NOT public.fn_action_stock_resolved(
               p_tenant_id, p_signal_id, v_doc_type, v_docs, v_ver_dt
           )
        THEN
            RAISE EXCEPTION 'Level A inventory anomaly not resolved in DB'
                USING ERRCODE = 'check_violation';
        END IF;

        RETURN;
    END IF;

    IF p_vlevel = 'B_indirect_observation' THEN
        IF COALESCE(p_evidence->>'confidence_tier', '') <> 'level_b_indirect_observation'
           OR COALESCE(p_evidence->>'computed_by_server', 'false') <> 'true'
           OR COALESCE(p_evidence->>'as_of_date', '') !~ '^\\d{4}-\\d{2}-\\d{2}$'
           OR COALESCE(jsonb_typeof(p_evidence->'observation_window_days'), '') <> 'number'
           OR COALESCE(jsonb_typeof(p_evidence->'baseline_value'), '') <> 'number'
           OR COALESCE(jsonb_typeof(p_evidence->'observed_value'), '') <> 'number'
        THEN
            RAISE EXCEPTION 'Level B requires server-computed observation with as_of_date'
                USING ERRCODE = 'check_violation';
        END IF;

        v_win_num := (p_evidence->>'observation_window_days')::NUMERIC;
        v_win := trunc(v_win_num)::INT;
        IF v_win_num <> v_win OR v_win < 1 OR v_win > 90 THEN
            RAISE EXCEPTION 'Level B observation_window_days must be integer 1..90'
                USING ERRCODE = 'check_violation';
        END IF;
        BEGIN
            v_as_of := (p_evidence->>'as_of_date')::DATE;
        EXCEPTION WHEN OTHERS THEN
            RAISE EXCEPTION 'Level B as_of_date is not a valid calendar date'
                USING ERRCODE = 'check_violation';
        END;
        IF v_as_of > v_today OR v_as_of < v_today - 30 THEN
            RAISE EXCEPTION
                'Level B as_of_date % out of server window '
                '[Asia/Shanghai today-30, Asia/Shanghai today]',
                v_as_of
                USING ERRCODE = 'check_violation';
        END IF;

        IF v_eff_bc IS NULL AND v_sku IS NULL AND v_sig_etype IN ('customer', 'product') THEN
            RAISE EXCEPTION 'Level B refuses tenant-wide fallback for unbound entity_type %',
                v_sig_etype
                USING ERRCODE = 'check_violation';
        END IF;

        v_mkey := COALESCE(p_evidence->>'metric_key', '');
        v_obs_s := v_as_of - (v_win - 1);
        v_base_e := v_obs_s - 1;
        v_base_s := v_base_e - (v_win - 1);

        IF v_mkey = 'order_count' THEN
            IF public.fn_action_window_has_explicit_gap(
                   p_tenant_id, 'sales_lines', v_base_s, v_base_e
               )
               OR public.fn_action_window_has_explicit_gap(
                   p_tenant_id, 'sales_lines', v_obs_s, v_as_of
               )
               OR (
                   EXISTS (
                       SELECT 1 FROM public.sync_batch_coverage c
                        WHERE c.tenant_id = p_tenant_id AND c.domain = 'sales_lines'
                   )
                   AND (
                       NOT public.fn_action_window_covered(
                           p_tenant_id, 'sales_lines', v_base_s, v_base_e
                       )
                       OR NOT public.fn_action_window_covered(
                           p_tenant_id, 'sales_lines', v_obs_s, v_as_of
                       )
                   )
               )
            THEN
                RAISE EXCEPTION 'Level B sales coverage is incomplete'
                    USING ERRCODE = 'check_violation';
            END IF;
            SELECT COUNT(*) INTO v_base_v
              FROM public.std_sales_orders o
             WHERE o.tenant_id = p_tenant_id AND o.order_status = 'confirmed'
               AND COALESCE(o.is_reversal, FALSE) = FALSE
               AND o.business_date BETWEEN v_base_s AND v_base_e
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_sales_orders rv
                    WHERE rv.tenant_id = o.tenant_id
                      AND rv.order_status = 'confirmed'
                      AND rv.is_reversal = TRUE
                      AND rv.original_doc_id = o.order_id
                      AND rv.business_date BETWEEN v_base_s AND v_base_e
               )
               AND (
                   v_eff_bc IS NULL
                   OR o.billing_customer_id = v_eff_bc
                   OR o.delivery_store_id = v_eff_bc
                   OR EXISTS (
                       SELECT 1 FROM public.std_customers c
                        WHERE c.tenant_id = p_tenant_id
                          AND c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                          AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                   )
               )
               AND (
                   v_sku IS NULL
                   OR EXISTS (
                       SELECT 1 FROM public.std_sales_order_lines sl
                       JOIN public.std_products sp ON sp.product_id = sl.product_id
                      WHERE sl.order_id = o.order_id AND sp.tenant_id = p_tenant_id
                        AND sp.sku = v_sku
                   )
               );
            SELECT COUNT(*) INTO v_obs_v
              FROM public.std_sales_orders o
             WHERE o.tenant_id = p_tenant_id AND o.order_status = 'confirmed'
               AND COALESCE(o.is_reversal, FALSE) = FALSE
               AND o.business_date BETWEEN v_obs_s AND v_as_of
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_sales_orders rv
                    WHERE rv.tenant_id = o.tenant_id
                      AND rv.order_status = 'confirmed'
                      AND rv.is_reversal = TRUE
                      AND rv.original_doc_id = o.order_id
                      AND rv.business_date BETWEEN v_obs_s AND v_as_of
               )
               AND (
                   v_eff_bc IS NULL
                   OR o.billing_customer_id = v_eff_bc
                   OR o.delivery_store_id = v_eff_bc
                   OR EXISTS (
                       SELECT 1 FROM public.std_customers c
                        WHERE c.tenant_id = p_tenant_id
                          AND c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                          AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                   )
               )
               AND (
                   v_sku IS NULL
                   OR EXISTS (
                       SELECT 1 FROM public.std_sales_order_lines sl
                       JOIN public.std_products sp ON sp.product_id = sl.product_id
                      WHERE sl.order_id = o.order_id AND sp.tenant_id = p_tenant_id
                        AND sp.sku = v_sku
                   )
               );
            IF COALESCE(v_base_v, 0) = 0
               AND NOT public.fn_action_window_covered(
                   p_tenant_id, 'sales_lines', v_base_s, v_base_e
               )
            THEN
                RAISE EXCEPTION 'Level B baseline sales coverage is missing'
                    USING ERRCODE = 'check_violation';
            END IF;
        ELSIF v_mkey = 'active_store_count' THEN
            IF public.fn_action_window_has_explicit_gap(
                   p_tenant_id, 'sales_lines', v_base_s, v_base_e
               )
               OR public.fn_action_window_has_explicit_gap(
                   p_tenant_id, 'sales_lines', v_obs_s, v_as_of
               )
               OR (
                   EXISTS (
                       SELECT 1 FROM public.sync_batch_coverage c
                        WHERE c.tenant_id = p_tenant_id AND c.domain = 'sales_lines'
                   )
                   AND (
                       NOT public.fn_action_window_covered(
                           p_tenant_id, 'sales_lines', v_base_s, v_base_e
                       )
                       OR NOT public.fn_action_window_covered(
                           p_tenant_id, 'sales_lines', v_obs_s, v_as_of
                       )
                   )
               )
            THEN
                RAISE EXCEPTION 'Level B sales coverage is incomplete'
                    USING ERRCODE = 'check_violation';
            END IF;
            SELECT COUNT(DISTINCT COALESCE(o.delivery_store_id, o.billing_customer_id))
              INTO v_base_v
              FROM public.std_sales_orders o
             WHERE o.tenant_id = p_tenant_id AND o.order_status = 'confirmed'
               AND COALESCE(o.is_reversal, FALSE) = FALSE
               AND o.business_date BETWEEN v_base_s AND v_base_e
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_sales_orders rv
                    WHERE rv.tenant_id = o.tenant_id
                      AND rv.order_status = 'confirmed'
                      AND rv.is_reversal = TRUE
                      AND rv.original_doc_id = o.order_id
                      AND rv.business_date BETWEEN v_base_s AND v_base_e
               )
               AND (
                   v_eff_bc IS NULL
                   OR o.billing_customer_id = v_eff_bc
                   OR o.delivery_store_id = v_eff_bc
                   OR EXISTS (
                       SELECT 1 FROM public.std_customers c
                        WHERE c.tenant_id = p_tenant_id
                          AND c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                          AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                   )
               )
               AND (
                   v_sku IS NULL
                   OR EXISTS (
                       SELECT 1 FROM public.std_sales_order_lines sl
                       JOIN public.std_products sp ON sp.product_id = sl.product_id
                      WHERE sl.order_id = o.order_id AND sp.tenant_id = p_tenant_id
                        AND sp.sku = v_sku
                   )
               );
            SELECT COUNT(DISTINCT COALESCE(o.delivery_store_id, o.billing_customer_id))
              INTO v_obs_v
              FROM public.std_sales_orders o
             WHERE o.tenant_id = p_tenant_id AND o.order_status = 'confirmed'
               AND COALESCE(o.is_reversal, FALSE) = FALSE
               AND o.business_date BETWEEN v_obs_s AND v_as_of
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_sales_orders rv
                    WHERE rv.tenant_id = o.tenant_id
                      AND rv.order_status = 'confirmed'
                      AND rv.is_reversal = TRUE
                      AND rv.original_doc_id = o.order_id
                      AND rv.business_date BETWEEN v_obs_s AND v_as_of
               )
               AND (
                   v_eff_bc IS NULL
                   OR o.billing_customer_id = v_eff_bc
                   OR o.delivery_store_id = v_eff_bc
                   OR EXISTS (
                       SELECT 1 FROM public.std_customers c
                        WHERE c.tenant_id = p_tenant_id
                          AND c.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
                          AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                   )
               )
               AND (
                   v_sku IS NULL
                   OR EXISTS (
                       SELECT 1 FROM public.std_sales_order_lines sl
                       JOIN public.std_products sp ON sp.product_id = sl.product_id
                      WHERE sl.order_id = o.order_id AND sp.tenant_id = p_tenant_id
                        AND sp.sku = v_sku
                   )
               );
            IF COALESCE(v_base_v, 0) = 0
               AND NOT public.fn_action_window_covered(
                   p_tenant_id, 'sales_lines', v_base_s, v_base_e
               )
            THEN
                RAISE EXCEPTION 'Level B baseline sales coverage is missing'
                    USING ERRCODE = 'check_violation';
            END IF;
        ELSIF v_mkey = 'return_count' THEN
            IF NOT public.fn_action_window_covered(p_tenant_id, 'returns', v_base_s, v_base_e)
               OR NOT public.fn_action_window_covered(p_tenant_id, 'returns', v_obs_s, v_as_of)
               OR public.fn_action_has_pending_returns(p_tenant_id, v_base_s, v_base_e)
               OR public.fn_action_has_pending_returns(p_tenant_id, v_obs_s, v_as_of)
            THEN
                RAISE EXCEPTION 'Level B return coverage is incomplete'
                    USING ERRCODE = 'check_violation';
            END IF;
            SELECT COUNT(*) INTO v_base_v
              FROM public.std_returns r
             WHERE r.tenant_id = p_tenant_id
               AND r.return_status = 'confirmed'
               AND COALESCE(r.is_reversal, FALSE) = FALSE
               AND r.business_date BETWEEN v_base_s AND v_base_e
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_returns rrv
                    WHERE rrv.tenant_id = r.tenant_id AND rrv.is_reversal = TRUE
                      AND rrv.return_status = 'confirmed'
                      AND rrv.original_doc_id = r.return_id
                      AND rrv.business_date BETWEEN v_base_s AND v_base_e
               )
               AND (
                   v_eff_bc IS NULL
                   OR r.customer_id = v_eff_bc
                   OR EXISTS (
                       SELECT 1 FROM public.std_customers c
                        WHERE c.tenant_id = p_tenant_id AND c.customer_id = r.customer_id
                          AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                   )
               )
               AND (
                   v_sku IS NULL
                   OR EXISTS (
                       SELECT 1 FROM public.std_return_lines rl
                       JOIN public.std_products sp ON sp.product_id = rl.product_id
                      WHERE rl.return_id = r.return_id AND sp.tenant_id = p_tenant_id
                        AND sp.sku = v_sku
                   )
               );
            SELECT COUNT(*) INTO v_obs_v
              FROM public.std_returns r
             WHERE r.tenant_id = p_tenant_id
               AND r.return_status = 'confirmed'
               AND COALESCE(r.is_reversal, FALSE) = FALSE
               AND r.business_date BETWEEN v_obs_s AND v_as_of
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_returns rrv
                    WHERE rrv.tenant_id = r.tenant_id AND rrv.is_reversal = TRUE
                      AND rrv.return_status = 'confirmed'
                      AND rrv.original_doc_id = r.return_id
                      AND rrv.business_date BETWEEN v_obs_s AND v_as_of
               )
               AND (
                   v_eff_bc IS NULL
                   OR r.customer_id = v_eff_bc
                   OR EXISTS (
                       SELECT 1 FROM public.std_customers c
                        WHERE c.tenant_id = p_tenant_id AND c.customer_id = r.customer_id
                          AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                   )
               )
               AND (
                   v_sku IS NULL
                   OR EXISTS (
                       SELECT 1 FROM public.std_return_lines rl
                       JOIN public.std_products sp ON sp.product_id = rl.product_id
                      WHERE rl.return_id = r.return_id AND sp.tenant_id = p_tenant_id
                        AND sp.sku = v_sku
                   )
               );
        ELSIF v_mkey = 'net_sales_cents' THEN
            IF NOT public.fn_action_window_covered(p_tenant_id, 'returns', v_base_s, v_base_e)
               OR NOT public.fn_action_window_covered(p_tenant_id, 'returns', v_obs_s, v_as_of)
               OR (
                   EXISTS (
                       SELECT 1 FROM public.sync_batch_coverage sc
                        WHERE sc.tenant_id = p_tenant_id AND sc.domain = 'sales_lines'
                   )
                   AND (
                       NOT public.fn_action_window_covered(
                           p_tenant_id, 'sales_lines', v_base_s, v_base_e
                       )
                       OR NOT public.fn_action_window_covered(
                           p_tenant_id, 'sales_lines', v_obs_s, v_as_of
                       )
                   )
               )
               OR public.fn_action_has_pending_returns(p_tenant_id, v_base_s, v_base_e)
               OR public.fn_action_has_pending_returns(p_tenant_id, v_obs_s, v_as_of)
               OR public.fn_action_window_has_explicit_gap(
                   p_tenant_id, 'sales_lines', v_base_s, v_base_e
               )
               OR public.fn_action_window_has_explicit_gap(
                   p_tenant_id, 'sales_lines', v_obs_s, v_as_of
               )
            THEN
                RAISE EXCEPTION 'Level B return or sales coverage is incomplete'
                    USING ERRCODE = 'check_violation';
            END IF;
            v_base_v := public.fn_action_net_sales(
                p_tenant_id, v_base_s, v_base_e, v_eff_bc, v_sku
            );
            v_obs_v := public.fn_action_net_sales(
                p_tenant_id, v_obs_s, v_as_of, v_eff_bc, v_sku
            );
            IF v_base_v IS NULL OR v_obs_v IS NULL THEN
                RAISE EXCEPTION 'Level B return scope is unverified'
                    USING ERRCODE = 'check_violation';
            END IF;
        ELSE
            RAISE EXCEPTION 'Level B direct DB recompute requires verified metric_key'
                USING ERRCODE = 'check_violation';
        END IF;

        IF (p_evidence->>'baseline_value') IS NULL
           OR (p_evidence->>'observed_value') IS NULL
           OR ABS((p_evidence->>'baseline_value')::NUMERIC - COALESCE(v_base_v, 0)) > 0.000001
           OR ABS((p_evidence->>'observed_value')::NUMERIC - COALESCE(v_obs_v, 0)) > 0.000001
        THEN
            RAISE EXCEPTION 'Level B observation values do not match DB recomputation'
                USING ERRCODE = 'check_violation';
        END IF;

        IF v_mkey IN ('order_count', 'active_store_count')
           AND NOT (COALESCE(v_obs_v, 0) > COALESCE(v_base_v, 0))
        THEN
            RAISE EXCEPTION 'Level B % did not improve (% -> %)',
                v_mkey, COALESCE(v_base_v, 0), COALESCE(v_obs_v, 0)
                USING ERRCODE = 'check_violation';
        ELSIF v_mkey = 'net_sales_cents'
           AND NOT (COALESCE(v_obs_v, 0) > COALESCE(v_base_v, 0) AND COALESCE(v_obs_v, 0) > 0)
        THEN
            RAISE EXCEPTION 'Level B net_sales_cents did not improve (% -> %)',
                COALESCE(v_base_v, 0), COALESCE(v_obs_v, 0)
                USING ERRCODE = 'check_violation';
        ELSIF v_mkey = 'return_count'
           AND NOT (COALESCE(v_obs_v, 0) < COALESCE(v_base_v, 0))
        THEN
            RAISE EXCEPTION 'Level B return_count did not decrease (% -> %)',
                COALESCE(v_base_v, 0), COALESCE(v_obs_v, 0)
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN;
    END IF;

    RAISE EXCEPTION 'unknown verification_level: %', p_vlevel
        USING ERRCODE = 'check_violation';
END;
$$;

REVOKE ALL ON FUNCTION fn_verify_action_evidence_in_db(
    TEXT, BIGINT, TEXT, BIGINT, JSONB, TEXT
) FROM PUBLIC, smb_staff, smb_sales;
"""


def upgrade() -> None:
    op.execute(_SCHEMA_UPGRADE_SQL)
    op.execute(_ACTION_GUARD_UPGRADE_SQL)
    op.execute(_VERIFICATION_HELPERS_SQL)
    op.execute(_VERIFY_FN_0038_SQL)


def downgrade() -> None:
    cfg = op.get_context().config
    assert cfg is not None
    scripts = ScriptDirectory.from_config(cfg)
    mod_0035 = scripts.get_revision("0035_audit_tz_setup_guards").module
    mod_0037 = scripts.get_revision("0037_action_evidence").module

    # 恢复 0037 的 fn_verify_action_evidence_in_db
    sql_37 = mod_0035._build_verify_fn_sql(patched=True)
    start = sql_37.index("        ELSIF v_mkey = 'net_sales_cents' THEN")
    end = sql_37.index("        ELSE\n            RAISE EXCEPTION 'Level B direct DB", start)
    sql_37 = (
        sql_37[:start]
        + """
        ELSIF v_mkey = 'net_sales_cents' THEN
            v_base_v := public.fn_action_net_sales(
                p_tenant_id, v_base_s, v_base_e, v_eff_bc, v_sku);
            v_obs_v := public.fn_action_net_sales(p_tenant_id, v_obs_s, v_as_of, v_eff_bc, v_sku);
            IF v_base_v IS NULL OR v_obs_v IS NULL THEN
                RAISE EXCEPTION 'Level B return scope is unverified'
                    USING ERRCODE = 'check_violation';
            END IF;
"""
        + sql_37[end:]
    )
    insert = sql_37.index("        RETURN;", sql_37.index("        IF v_found < v_expected THEN"))
    sql_37 = (
        sql_37[:insert]
        + """
        IF EXISTS (SELECT 1 FROM public.sig_signal_events WHERE tenant_id = p_tenant_id
                   AND signal_id = p_signal_id AND signal_code = 'sf_02')
           AND (v_doc_type <> 'payment' OR NOT public.fn_action_payment_cleared(
                    p_tenant_id, p_signal_id, v_docs, v_ver_dt)) THEN
            RAISE EXCEPTION 'Level A payment evidence not reconciled'
                USING ERRCODE = 'check_violation';
        END IF;
"""
        + sql_37[insert:]
    )
    sql_37 = sql_37.replace(
        "AND rv.original_doc_id = o.order_id",
        "AND rv.order_status = 'confirmed' AND rv.original_doc_id = o.order_id",
    )
    op.execute(sql_37)
    _ = mod_0037
    op.execute(mod_0035._build_action_guard_fn_sql(patched=True))

    op.execute("""
        DROP FUNCTION IF EXISTS public.fn_action_stock_resolved(TEXT, BIGINT, TEXT, TEXT[], DATE);
        DROP FUNCTION IF EXISTS public.fn_action_has_pending_returns(TEXT, DATE, DATE);
        DROP FUNCTION IF EXISTS public.fn_action_window_has_explicit_gap(TEXT, TEXT, DATE, DATE);
        DROP FUNCTION IF EXISTS public.fn_action_window_covered(TEXT, TEXT, DATE, DATE);
        DROP FUNCTION IF EXISTS public.fn_scheduler_list_telemetry_tenants();
        DROP INDEX IF EXISTS uq_act_records_active_idempotency;
        ALTER TABLE act_action_records
            DROP COLUMN IF EXISTS idempotency_key,
            DROP COLUMN IF EXISTS source_ref,
            DROP COLUMN IF EXISTS decision_detail,
            DROP COLUMN IF EXISTS decision_title;
        DROP TABLE IF EXISTS sales_opportunity_batches;
        UPDATE im_webhook_delivery_logs
           SET status = 'failed',
               error_message = CASE
                   WHEN error_message LIKE '[blocked_zero_egress]%' THEN error_message
                   WHEN COALESCE(error_message, '') = '' THEN '[blocked_zero_egress]'
                   ELSE '[blocked_zero_egress] ' || error_message
               END
         WHERE status = 'blocked_zero_egress';
        ALTER TABLE im_webhook_delivery_logs
            DROP CONSTRAINT IF EXISTS ck_im_webhook_delivery_logs_status,
            ADD CONSTRAINT im_webhook_delivery_logs_status_check
                CHECK (status IN ('sent', 'failed', 'blocked_sensitive', 'blocked_ssrf'));
        ALTER TABLE std_sales_order_lines
            DROP CONSTRAINT IF EXISTS ck_std_sales_order_lines_cost_amount,
            DROP COLUMN IF EXISTS cost_amount_cents;
        ALTER TABLE std_inventory_snapshots
            DROP CONSTRAINT IF EXISTS ck_std_inventory_snapshots_cost_source,
            DROP COLUMN IF EXISTS cost_source,
            DROP COLUMN IF EXISTS unit_cost_cents,
            DROP COLUMN IF EXISTS book_value_cents;
    """)
