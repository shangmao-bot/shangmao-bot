"""Phase 3 审计加固：动作核验触发器北京时间窗口/单据状态/SKU/改善校验 + 演示租户隔离。

覆盖缺陷：
- BL-06：fn_verify_action_evidence_in_db 统一使用 `(now() AT TIME ZONE 'Asia/Shanghai')::date`，
  修复北京时间 00:00~08:00 与 PostgreSQL 容器 UTC CURRENT_DATE 跨日导致的 A/B 级核验必崩；
- BL-04：同步加固 DB 触发器中 A 级退货/采购单状态（confirmed）、PO SKU 与建单后时间匹配，
  以及 B 级退货状态过滤与指标改善方向校验；
- E2E-01：fn_setup_detect_sole_data_tenant / fn_scheduler_list_active_webhook_tenants /
  fn_scheduler_list_flywheel_tenants 统一排除 `'demo'` 与 `'smb-synthetic-demo'`。
"""

from __future__ import annotations

from alembic import op

revision = "0035_audit_tz_setup_guards"
down_revision = "0034_advisor_smart_routing_cache"
branch_labels = None
depends_on = None


def _build_verify_fn_sql(*, patched: bool) -> str:
    today_decl = (
        "    v_today      DATE := (now() AT TIME ZONE 'Asia/Shanghai')::date;\n"
        "    v_created_dt DATE;\n"
        "    v_po_sku     TEXT;\n"
        if patched
        else ""
    )
    today_expr = "v_today" if patched else "CURRENT_DATE"
    tz_label = "Asia/Shanghai today" if patched else "CURRENT_DATE"
    sig_select = (
        """    SELECT s.entity_type, s.entity_id, s.billing_customer_id,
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
      INTO v_sig_etype, v_sig_eid, v_sig_bc, v_created_dt
      FROM public.sig_signal_events s
     WHERE s.tenant_id = p_tenant_id
       AND s.signal_id = p_signal_id;"""
        if patched
        else """    SELECT s.entity_type, s.entity_id, s.billing_customer_id
      INTO v_sig_etype, v_sig_eid, v_sig_bc
      FROM public.sig_signal_events s
     WHERE s.tenant_id = p_tenant_id
       AND s.signal_id = p_signal_id;"""
    )
    ret_status_clause = "\n               AND r.return_status = 'confirmed'" if patched else ""
    ret_rev_status_clause = (
        "\n                      AND rrv.return_status = 'confirmed'" if patched else ""
    )
    ret_b_status_clause = "\n                AND r.return_status = 'confirmed'" if patched else ""
    ret_b_sku_status = (
        "\n                        AND r.return_status = 'confirmed'" if patched else ""
    )
    ret_b_sku_rev = (
        "\n                                AND rrv.return_status = 'confirmed'" if patched else ""
    )

    po_block = (
        """        ELSIF v_doc_type = 'purchase_order' THEN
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
               );"""
        if patched
        else """        ELSIF v_doc_type = 'purchase_order' THEN
            SELECT COUNT(DISTINCT po.doc_no) INTO v_found
              FROM public.std_purchase_orders po
             WHERE po.tenant_id = p_tenant_id
               AND po.doc_no = ANY(v_docs)
               AND COALESCE(po.is_reversal, FALSE) = FALSE
               AND po.business_date BETWEEN v_min_dt AND v_ver_dt
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_purchase_orders prv
                    WHERE prv.tenant_id = po.tenant_id
                      AND prv.is_reversal = TRUE
                      AND prv.original_doc_id = po.po_id
               );"""
    )

    level_b_improve_gate = (
        """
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
        END IF;"""
        if patched
        else ""
    )

    return f"""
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
    v_sig_etype TEXT;
    v_sig_eid   TEXT;
    v_sig_bc    BIGINT;
    v_eff_bc    BIGINT;
    v_sku       TEXT;
    v_doc_type  TEXT;
    v_docs      TEXT[];
    v_ver_str   TEXT;
    v_ver_dt    DATE;
    v_min_dt    DATE;
    v_expected  BIGINT := 0;
    v_found     BIGINT := 0;
    v_mkey      TEXT;
    v_win_num   NUMERIC;
    v_win       INT;
    v_as_of     DATE;
    v_obs_s     DATE;
    v_base_e    DATE;
    v_base_s    DATE;
    v_base_v    NUMERIC := 0;
    v_obs_v     NUMERIC := 0;
{today_decl}BEGIN
    IF p_evidence IS NULL OR jsonb_typeof(p_evidence) <> 'object' THEN
        RAISE EXCEPTION 'verification_evidence must be a JSON object'
            USING ERRCODE = 'check_violation';
    END IF;

{sig_select}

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
                OR length(trim(elem #>> '{{}}')) = 0
        ) THEN
            RAISE EXCEPTION 'Level A erp_doc_nos must contain only non-empty strings'
                USING ERRCODE = 'check_violation';
        END IF;

        v_ver_str := substring(
            COALESCE(p_evidence->>'verified_at', '') from '^(\\d{{4}}-\\d{{2}}-\\d{{2}})'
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
        IF v_ver_dt > {today_expr} OR v_ver_dt < {today_expr} - 30 THEN
            RAISE EXCEPTION
                'Level A verified_at % out of server window [{tz_label}-30, {tz_label}]',
                v_ver_dt
                USING ERRCODE = 'check_violation';
        END IF;
        v_min_dt := v_ver_dt - 30;

        v_doc_type := COALESCE(p_evidence->>'doc_type', '');
        SELECT ARRAY(
            SELECT DISTINCT trim(elem #>> '{{}}')
              FROM jsonb_array_elements(p_evidence->'erp_doc_nos') AS elem
        ) INTO v_docs;
        v_expected := COALESCE(cardinality(v_docs), 0);
        IF v_expected = 0 THEN
            RAISE EXCEPTION 'Level A requires non-empty erp_doc_nos'
                USING ERRCODE = 'check_violation';
        END IF;

        IF v_doc_type = 'sales_order' THEN
            SELECT COUNT(DISTINCT o.doc_no) INTO v_found
              FROM public.std_sales_orders o
             WHERE o.tenant_id = p_tenant_id
               AND o.doc_no = ANY(v_docs)
               AND o.order_status = 'confirmed'
               AND COALESCE(o.is_reversal, FALSE) = FALSE
               AND o.business_date BETWEEN v_min_dt AND v_ver_dt
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_sales_orders rv
                    WHERE rv.tenant_id = o.tenant_id
                      AND rv.is_reversal = TRUE
                      AND rv.original_doc_id = o.order_id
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
               AND r.doc_no = ANY(v_docs){ret_status_clause}
               AND COALESCE(r.is_reversal, FALSE) = FALSE
               AND r.business_date BETWEEN v_min_dt AND v_ver_dt
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_returns rrv
                    WHERE rrv.tenant_id = r.tenant_id
                      AND rrv.is_reversal = TRUE{ret_rev_status_clause}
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
               );
{po_block}
        ELSIF v_doc_type = 'policy' THEN
            SELECT COUNT(DISTINCT pl.name) INTO v_found
              FROM public.std_policies pl
             WHERE pl.tenant_id = p_tenant_id
               AND pl.name = ANY(v_docs)
               AND (pl.valid_from IS NULL OR pl.valid_from <= v_ver_dt)
               AND (pl.valid_to IS NULL OR pl.valid_to >= v_min_dt);
        ELSE
            RAISE EXCEPTION 'unsupported Level A doc_type: %', v_doc_type
                USING ERRCODE = 'check_violation';
        END IF;

        IF v_found < v_expected THEN
            RAISE EXCEPTION 'Level A ERP document verification failed in DB'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN;
    END IF;

    IF p_vlevel = 'B_indirect_observation' THEN
        IF COALESCE(p_evidence->>'confidence_tier', '') <> 'level_b_indirect_observation'
           OR COALESCE(p_evidence->>'computed_by_server', 'false') <> 'true'
           OR COALESCE(p_evidence->>'as_of_date', '') !~ '^\\d{{4}}-\\d{{2}}-\\d{{2}}$'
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
        IF v_as_of > {today_expr} OR v_as_of < {today_expr} - 30 THEN
            RAISE EXCEPTION
                'Level B as_of_date % out of server window [{tz_label}-30, {tz_label}]',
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
            SELECT COUNT(*) INTO v_base_v
              FROM public.std_sales_orders o
             WHERE o.tenant_id = p_tenant_id AND o.order_status = 'confirmed'
               AND COALESCE(o.is_reversal, FALSE) = FALSE
               AND o.business_date BETWEEN v_base_s AND v_base_e
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_sales_orders rv
                    WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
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
                    WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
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
        ELSIF v_mkey = 'active_store_count' THEN
            SELECT COUNT(DISTINCT COALESCE(o.delivery_store_id, o.billing_customer_id))
              INTO v_base_v
              FROM public.std_sales_orders o
             WHERE o.tenant_id = p_tenant_id AND o.order_status = 'confirmed'
               AND COALESCE(o.is_reversal, FALSE) = FALSE
               AND o.business_date BETWEEN v_base_s AND v_base_e
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_sales_orders rv
                    WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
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
                    WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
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
        ELSIF v_mkey = 'return_count' THEN
            SELECT COUNT(*) INTO v_base_v
              FROM public.std_returns r
             WHERE r.tenant_id = p_tenant_id AND COALESCE(r.is_reversal, FALSE) = FALSE
               AND r.business_date BETWEEN v_base_s AND v_base_e{ret_b_status_clause}
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_returns rrv
                    WHERE rrv.tenant_id = r.tenant_id AND rrv.is_reversal = TRUE
                      AND rrv.original_doc_id = r.return_id
                      AND rrv.business_date BETWEEN v_base_s AND v_base_e{ret_rev_status_clause}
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
             WHERE r.tenant_id = p_tenant_id AND COALESCE(r.is_reversal, FALSE) = FALSE
               AND r.business_date BETWEEN v_obs_s AND v_as_of{ret_b_status_clause}
               AND NOT EXISTS (
                   SELECT 1 FROM public.std_returns rrv
                    WHERE rrv.tenant_id = r.tenant_id AND rrv.is_reversal = TRUE
                      AND rrv.original_doc_id = r.return_id
                      AND rrv.business_date BETWEEN v_obs_s AND v_as_of{ret_rev_status_clause}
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
            IF v_sku IS NOT NULL THEN
                SELECT COALESCE(
                    (SELECT SUM(ROUND(l.trade_qty * l.trade_unit_price_cents))
                       FROM public.std_sales_order_lines l
                       JOIN public.std_sales_orders o
                         ON o.order_id = l.order_id AND o.tenant_id = l.tenant_id
                       JOIN public.std_products sp
                         ON sp.product_id = l.product_id AND sp.tenant_id = p_tenant_id
                      WHERE o.tenant_id = p_tenant_id AND o.order_status = 'confirmed'
                        AND COALESCE(o.is_reversal, FALSE) = FALSE
                        AND o.business_date BETWEEN v_base_s AND v_base_e
                        AND sp.sku = v_sku
                        AND NOT EXISTS (
                            SELECT 1 FROM public.std_sales_orders rv
                             WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
                               AND rv.original_doc_id = o.order_id
                               AND rv.business_date BETWEEN v_base_s AND v_base_e
                        )), 0
                ) - COALESCE(
                    (SELECT SUM(ROUND(rl.trade_qty * rl.trade_unit_price_cents))
                       FROM public.std_return_lines rl
                       JOIN public.std_returns r
                         ON r.return_id = rl.return_id AND r.tenant_id = rl.tenant_id
                       JOIN public.std_products sp
                         ON sp.product_id = rl.product_id AND sp.tenant_id = p_tenant_id
                      WHERE r.tenant_id = p_tenant_id{ret_b_sku_status}
                        AND COALESCE(r.is_reversal, FALSE) = FALSE
                        AND r.business_date BETWEEN v_base_s AND v_base_e
                        AND sp.sku = v_sku
                        AND NOT EXISTS (
                            SELECT 1 FROM public.std_returns rrv
                             WHERE rrv.tenant_id = r.tenant_id
                               AND rrv.is_reversal = TRUE{ret_b_sku_rev}
                               AND rrv.original_doc_id = r.return_id
                               AND rrv.business_date BETWEEN v_base_s AND v_base_e
                        )), 0
                ) INTO v_base_v;
                SELECT COALESCE(
                    (SELECT SUM(ROUND(l.trade_qty * l.trade_unit_price_cents))
                       FROM public.std_sales_order_lines l
                       JOIN public.std_sales_orders o
                         ON o.order_id = l.order_id AND o.tenant_id = l.tenant_id
                       JOIN public.std_products sp
                         ON sp.product_id = l.product_id AND sp.tenant_id = p_tenant_id
                      WHERE o.tenant_id = p_tenant_id AND o.order_status = 'confirmed'
                        AND COALESCE(o.is_reversal, FALSE) = FALSE
                        AND o.business_date BETWEEN v_obs_s AND v_as_of
                        AND sp.sku = v_sku
                        AND NOT EXISTS (
                            SELECT 1 FROM public.std_sales_orders rv
                             WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
                               AND rv.original_doc_id = o.order_id
                               AND rv.business_date BETWEEN v_obs_s AND v_as_of
                        )), 0
                ) - COALESCE(
                    (SELECT SUM(ROUND(rl.trade_qty * rl.trade_unit_price_cents))
                       FROM public.std_return_lines rl
                       JOIN public.std_returns r
                         ON r.return_id = rl.return_id AND r.tenant_id = rl.tenant_id
                       JOIN public.std_products sp
                         ON sp.product_id = rl.product_id AND sp.tenant_id = p_tenant_id
                      WHERE r.tenant_id = p_tenant_id{ret_b_sku_status}
                        AND COALESCE(r.is_reversal, FALSE) = FALSE
                        AND r.business_date BETWEEN v_obs_s AND v_as_of
                        AND sp.sku = v_sku
                        AND NOT EXISTS (
                            SELECT 1 FROM public.std_returns rrv
                             WHERE rrv.tenant_id = r.tenant_id
                               AND rrv.is_reversal = TRUE{ret_b_sku_rev}
                               AND rrv.original_doc_id = r.return_id
                               AND rrv.business_date BETWEEN v_obs_s AND v_as_of
                        )), 0
                ) INTO v_obs_v;
            ELSE
                SELECT COALESCE(
                    (SELECT SUM(ROUND(l.trade_qty * l.trade_unit_price_cents))
                       FROM public.std_sales_order_lines l
                       JOIN public.std_sales_orders o
                         ON o.order_id = l.order_id AND o.tenant_id = l.tenant_id
                      WHERE o.tenant_id = p_tenant_id AND o.order_status = 'confirmed'
                        AND COALESCE(o.is_reversal, FALSE) = FALSE
                        AND o.business_date BETWEEN v_base_s AND v_base_e
                        AND NOT EXISTS (
                            SELECT 1 FROM public.std_sales_orders rv
                             WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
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
                                   AND c.customer_id = COALESCE(
                                       o.delivery_store_id, o.billing_customer_id
                                   )
                                   AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                            )
                        )), 0
                ) - COALESCE(
                    (SELECT SUM(COALESCE(
                        r.header_return_amount_cents,
                        (SELECT SUM(ROUND(rl.trade_qty * rl.trade_unit_price_cents))
                           FROM public.std_return_lines rl
                          WHERE rl.return_id = r.return_id AND rl.tenant_id = r.tenant_id),
                        0))
                       FROM public.std_returns r
                      WHERE r.tenant_id = p_tenant_id{ret_b_sku_status}
                        AND COALESCE(r.is_reversal, FALSE) = FALSE
                        AND r.business_date BETWEEN v_base_s AND v_base_e
                        AND NOT EXISTS (
                            SELECT 1 FROM public.std_returns rrv
                             WHERE rrv.tenant_id = r.tenant_id
                               AND rrv.is_reversal = TRUE{ret_b_sku_rev}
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
                        )), 0
                ) INTO v_base_v;
                SELECT COALESCE(
                    (SELECT SUM(ROUND(l.trade_qty * l.trade_unit_price_cents))
                       FROM public.std_sales_order_lines l
                       JOIN public.std_sales_orders o
                         ON o.order_id = l.order_id AND o.tenant_id = l.tenant_id
                      WHERE o.tenant_id = p_tenant_id AND o.order_status = 'confirmed'
                        AND COALESCE(o.is_reversal, FALSE) = FALSE
                        AND o.business_date BETWEEN v_obs_s AND v_as_of
                        AND NOT EXISTS (
                            SELECT 1 FROM public.std_sales_orders rv
                             WHERE rv.tenant_id = o.tenant_id AND rv.is_reversal = TRUE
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
                                   AND c.customer_id = COALESCE(
                                       o.delivery_store_id, o.billing_customer_id
                                   )
                                   AND COALESCE(c.billing_customer_id, c.customer_id) = v_eff_bc
                            )
                        )), 0
                ) - COALESCE(
                    (SELECT SUM(COALESCE(
                        r.header_return_amount_cents,
                        (SELECT SUM(ROUND(rl.trade_qty * rl.trade_unit_price_cents))
                           FROM public.std_return_lines rl
                          WHERE rl.return_id = r.return_id AND rl.tenant_id = r.tenant_id),
                        0))
                       FROM public.std_returns r
                      WHERE r.tenant_id = p_tenant_id{ret_b_sku_status}
                        AND COALESCE(r.is_reversal, FALSE) = FALSE
                        AND r.business_date BETWEEN v_obs_s AND v_as_of
                        AND NOT EXISTS (
                            SELECT 1 FROM public.std_returns rrv
                             WHERE rrv.tenant_id = r.tenant_id
                               AND rrv.is_reversal = TRUE{ret_b_sku_rev}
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
                        )), 0
                ) INTO v_obs_v;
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
        END IF;{level_b_improve_gate}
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


def _build_tenant_discovery_fns_sql(*, exclude_synth_demo: bool) -> str:
    if exclude_synth_demo:
        not_demo_s = "s.tenant_id NOT IN ('demo', 'smb-synthetic-demo')"
        not_demo_raw = "tenant_id NOT IN ('demo', 'smb-synthetic-demo')"
        not_demo_u = "u.tenant_id NOT IN ('demo', 'smb-synthetic-demo')"
    else:
        not_demo_s = "s.tenant_id <> 'demo'"
        not_demo_raw = "tenant_id <> 'demo'"
        not_demo_u = "u.tenant_id <> 'demo'"
    return f"""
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
      AND {not_demo_s}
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
        SELECT DISTINCT tenant_id FROM sync_batches WHERE {not_demo_raw}
        UNION
        SELECT DISTINCT tenant_id FROM std_sales_orders WHERE {not_demo_raw}
        UNION
        SELECT DISTINCT tenant_id FROM std_customers WHERE {not_demo_raw}
    )
    SELECT COUNT(*)::INTEGER AS candidate_count,
           CASE WHEN COUNT(*) = 1 THEN MIN(tenant_id) ELSE NULL END AS sole_tenant_id
    FROM distinct_tenants;
$$;

REVOKE ALL ON FUNCTION fn_setup_detect_sole_data_tenant() FROM PUBLIC, smb_sales;
GRANT EXECUTE ON FUNCTION fn_setup_detect_sole_data_tenant() TO smb_app, smb_staff;

CREATE OR REPLACE FUNCTION fn_scheduler_list_flywheel_tenants()
RETURNS TABLE(tenant_id TEXT)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
    SELECT DISTINCT u.tenant_id
    FROM sys_users u
    WHERE u.is_active = TRUE
      AND u.role IN ('boss', 'admin')
      AND {not_demo_u}
      AND (
          EXISTS (SELECT 1 FROM diag_snapshots s WHERE s.tenant_id = u.tenant_id)
          OR EXISTS (SELECT 1 FROM std_sales_orders o WHERE o.tenant_id = u.tenant_id)
      )
    ORDER BY u.tenant_id;
$$;

REVOKE ALL ON FUNCTION fn_scheduler_list_flywheel_tenants() FROM PUBLIC, smb_sales;
GRANT EXECUTE ON FUNCTION fn_scheduler_list_flywheel_tenants() TO smb_app, smb_staff;
"""


def _build_action_guard_fn_sql(*, patched: bool) -> str:
    cmp_expr = (
        "(NEW.closed_at AT TIME ZONE 'Asia/Shanghai')::date <= OLD.due_date"
        if patched
        else "NEW.closed_at::date < OLD.due_date"
    )
    return f"""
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
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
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
            IF NEW.closed_at IS NULL OR {cmp_expr} THEN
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


def upgrade() -> None:
    op.execute(_build_verify_fn_sql(patched=True))
    op.execute(_build_action_guard_fn_sql(patched=True))
    op.execute(_build_tenant_discovery_fns_sql(exclude_synth_demo=True))


def downgrade() -> None:
    op.execute(_build_verify_fn_sql(patched=False))
    op.execute(_build_action_guard_fn_sql(patched=False))
    op.execute(_build_tenant_discovery_fns_sql(exclude_synth_demo=False))
