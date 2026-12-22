"""目标与毛利模块（target-profit）确定性 SQL 查询与版本化写服务（TP-WO-02）。

硬约束（Claude 红队 5 轮终审 PASS v2.3）：
1. 零反向依赖 `shangmao.api.*`（由路由层解析期间后传入 TargetPeriodSpec）；
2. 全部 SQL 为 `text("...")` 静态字面量，显式过滤 `order_status = 'confirmed'`、
   `return_status = 'confirmed'`、`po_status = 'confirmed'`；
3. 毛利一逐行判定直接复用 `semantic.gross_margin_waterfall.evaluate_line_revenue_and_cost`；
4. 厂投池严守防双计且保留排除行垫付，8 步兑现底线优先级严格按序执行；
5. 四级岗位模型物理隔离并通过 `enforce_target_payload_safe` Fail-Closed 扫雷；
6. 业务员归属在团队拆解、管理岗预览与真实 sales 会话中共用同一 `0029` 上海在效白名单 SQL。
"""

from __future__ import annotations

import json
import statistics
from collections import defaultdict
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal, cast

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.auth.viewer import FINANCE_ROLES, ViewerContext
from shangmao.finance.v2_wave1 import upsert_v2_fee_entry
from shangmao.money import round_cents_decimal
from shangmao.reconcile.cost_evidence import (
    COSTED_SALES_LINES_SQL,
    over_returned_source_lines_sql,
)
from shangmao.reconcile.metrics import return_coverage_for_period
from shangmao.semantic.gross_margin_waterfall import evaluate_line_revenue_and_cost
from shangmao.targets.calc import (
    FeeLedgerRowInput,
    PaceMetrics,
    compute_margin_gap_and_surplus,
    compute_pace_metrics,
    compute_rate_bps,
    compute_rebate_pool_and_break_even,
    resolve_brand_identity,
)
from shangmao.targets.models import (
    BrandDecisionCreateRequest,
    BrandPlanUpsertRequest,
    BrandSource,
    DecisionFullOut,
    DecisionKind,
    DecisionSummaryOut,
    FeeClaimUpsertRequest,
    FinanceBrandDetailData,
    FinanceBrandRowOut,
    FinanceTargetProfitData,
    NonFinanceBrandDetailData,
    NonFinanceShortWindowBehaviorOut,
    OpsBrandRowOut,
    OpsTargetProfitData,
    OrphanBrandKeyOut,
    RepGoalUpsertRequest,
    SalesGapStoreOut,
    SalesMyGoalRowOut,
    SalesMyTargetsData,
    ScmBrandRowOut,
    ScmTargetProfitData,
    ShortWindowBehaviorOut,
    TargetBasis,
    TargetPeriodSpec,
    TeamRepProgressOut,
    UnallocatedBrandGapOut,
)
from shangmao.targets.security import enforce_target_payload_safe


class VersionConflictError(RuntimeError):
    """乐观锁版本号冲突（HTTP 409）。"""


class InvalidRepError(ValueError):
    """个人目标中的 rep_user_id 不在有效归属中（HTTP 422）。"""


# ─────────────────────────────────────────────────────────────────────────────
# 静态 SQL 常量（全部字面量，确保 test_sql_invariant_lint.py 完整可见）
# ─────────────────────────────────────────────────────────────────────────────

_PRODUCTS_WITH_BRAND_SQL = text(
    """
    WITH active_brand_bind AS (
        SELECT DISTINCT ON (b.entity_key)
               b.entity_key,
               n.code AS node_code,
               n.name AS node_name
        FROM ont_entity_dimension_bindings b
        JOIN ont_dimension_nodes n
          ON n.tenant_id = b.tenant_id AND n.node_key = b.node_key
        WHERE b.tenant_id = :t
          AND b.entity_type = 'product'
          AND b.dim_key = 'brand'
          AND b.valid_from <= CAST(:as_of AS date)
          AND (b.valid_to IS NULL OR CAST(:as_of AS date) <= b.valid_to)
        ORDER BY b.entity_key, b.valid_from DESC, b.confirmed_at DESC
    )
    SELECT p.product_id,
           p.sku,
           p.base_category,
           p.attr_tags,
           ab.node_code,
           ab.node_name
    FROM std_products p
    LEFT JOIN active_brand_bind ab ON ab.entity_key = ('sku:' || p.sku)
    WHERE p.tenant_id = :t
    """
)

_OVER_RET_SALES_CTE = over_returned_source_lines_sql(pe_param=":pe")
_OVER_RET_3M_CTE = over_returned_source_lines_sql(pe_param=":m3_end")

_SALES_LINES_CONFIRMED_SQL = text(
    f"""
    WITH over_ret_lines AS MATERIALIZED {_OVER_RET_SALES_CTE}
    SELECT l.product_id,
           p.sku,
           p.name AS product_name,
           p.base_category,
           l.trade_qty,
           l.base_qty,
           l.trade_unit_price_cents,
           COALESCE(l.is_free_gift, FALSE) AS is_free_gift,
           COALESCE(o.is_reversal, FALSE) AS is_reversal,
           CASE WHEN l.line_id IN (SELECT source_line_id FROM over_ret_lines) THEN NULL
                WHEN NULLIF(l.cost_amount_cents, 0) IS NOT NULL AND l.base_qty > 0
                THEN l.cost_amount_cents::numeric / l.base_qty
                ELSE l.unit_cost_cents END AS line_cost_cents,
           o.business_date,
           COALESCE(o.delivery_store_id, o.billing_customer_id) AS store_id,
           COALESCE(o.original_doc_id, o.order_id) AS root_doc_id
    FROM std_sales_orders o
    JOIN {COSTED_SALES_LINES_SQL} l
      ON l.order_id = o.order_id AND l.tenant_id = o.tenant_id
    JOIN std_products p
      ON p.product_id = l.product_id AND p.tenant_id = o.tenant_id
    WHERE o.tenant_id = :t
      AND o.order_status = 'confirmed'
      AND o.business_date >= CAST(:ps AS date)
      AND o.business_date < CAST(:pe AS date)
    """
)

_RETURN_LINES_CONFIRMED_SQL = text(
    f"""
    WITH over_ret_lines AS MATERIALIZED {_OVER_RET_SALES_CTE}
    SELECT rl.product_id,
           p.sku,
           p.name AS product_name,
           p.base_category,
           rl.trade_qty,
           rl.base_qty,
           rl.trade_unit_price_cents,
           COALESCE(rl.is_free_gift, FALSE) OR COALESCE(sol.is_free_gift, FALSE) AS is_free_gift,
           COALESCE(r.is_reversal, FALSE) AS is_reversal,
           CASE WHEN rl.source_line_id IN (SELECT source_line_id FROM over_ret_lines) THEN NULL
                WHEN NULLIF(sol.cost_amount_cents, 0) IS NOT NULL AND sol.base_qty > 0
                THEN sol.cost_amount_cents::numeric / sol.base_qty
                ELSE sol.unit_cost_cents END AS line_cost_cents,
           r.business_date,
           r.customer_id AS store_id,
           COALESCE(r.original_doc_id, r.return_id) AS root_doc_id
    FROM std_returns r
    JOIN std_return_lines rl
      ON rl.return_id = r.return_id AND rl.tenant_id = r.tenant_id
    LEFT JOIN {COSTED_SALES_LINES_SQL} sol
      ON sol.line_id = rl.source_line_id AND sol.tenant_id = r.tenant_id
    JOIN std_products p
      ON p.product_id = rl.product_id AND p.tenant_id = r.tenant_id
    WHERE r.tenant_id = :t
      AND r.return_status = 'confirmed'
      AND r.business_date >= CAST(:ps AS date)
      AND r.business_date < CAST(:pe AS date)
    """
)

# 业务员（smb_sales）无 unit_cost_cents 列权限：独立零成本列静态 SQL
_REP_SALES_LINES_CONFIRMED_SQL = text(
    """
    SELECT l.product_id,
           l.trade_qty,
           l.trade_unit_price_cents,
           COALESCE(l.is_free_gift, FALSE) AS is_free_gift,
           COALESCE(o.is_reversal, FALSE) AS is_reversal,
           o.business_date,
           COALESCE(o.delivery_store_id, o.billing_customer_id) AS store_id,
           COALESCE(o.original_doc_id, o.order_id) AS root_doc_id
    FROM std_sales_orders o
    JOIN std_sales_order_lines l
      ON l.order_id = o.order_id
    WHERE o.tenant_id = :t
      AND o.order_status = 'confirmed'
      AND o.business_date >= CAST(:ps AS date)
      AND o.business_date < CAST(:pe AS date)
    """
)

_REP_RETURN_LINES_CONFIRMED_SQL = text(
    """
    SELECT rl.product_id,
           rl.trade_qty,
           rl.trade_unit_price_cents,
           COALESCE(rl.is_free_gift, FALSE) OR COALESCE(sol.is_free_gift, FALSE) AS is_free_gift,
           COALESCE(r.is_reversal, FALSE) AS is_reversal,
           r.business_date,
           r.customer_id AS store_id,
           COALESCE(r.original_doc_id, r.return_id) AS root_doc_id
    FROM std_returns r
    JOIN std_return_lines rl
      ON rl.return_id = r.return_id
    LEFT JOIN std_sales_order_lines sol ON sol.line_id = rl.source_line_id
    WHERE r.tenant_id = :t
      AND r.return_status = 'confirmed'
      AND r.business_date >= CAST(:ps AS date)
      AND r.business_date < CAST(:pe AS date)
    """
)

_REP_GAP_STORES_SQL = text(
    """
    WITH active_cust AS (
        SELECT DISTINCT a.customer_id
        FROM std_assignments a
        WHERE a.tenant_id = :t
          AND a.rep_user_id = :rep
          AND a.assignment_source IN ('erp_master', 'admin_grant')
          AND a.valid_from <= (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai')::date
          AND (
              a.valid_to IS NULL
              OR a.valid_to >= (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai')::date
          )
    ),
    rep_lines AS (
        SELECT COALESCE(o.delivery_store_id, o.billing_customer_id) AS store_id,
               l.product_id,
               p.name AS prod_name,
               l.trade_qty * l.trade_unit_price_cents AS amt_dec
        FROM std_sales_orders o
        JOIN std_sales_order_lines l
          ON l.order_id = o.order_id
        JOIN std_products p
          ON p.product_id = l.product_id AND p.tenant_id = o.tenant_id
        JOIN active_cust ac
          ON ac.customer_id = COALESCE(o.delivery_store_id, o.billing_customer_id)
        WHERE o.tenant_id = :t
          AND o.order_status = 'confirmed'
          AND COALESCE(o.is_reversal, FALSE) = FALSE
          AND COALESCE(l.is_free_gift, FALSE) = FALSE
          AND o.business_date >= CAST(:ps AS date)
          AND o.business_date < CAST(:pe AS date)
    )
    SELECT c.customer_id,
           c.name AS customer_name,
           rl.product_id,
           rl.prod_name,
           COALESCE(SUM(rl.amt_dec), 0) AS amt_dec
    FROM active_cust ac
    JOIN std_customers c
      ON c.customer_id = ac.customer_id AND c.tenant_id = :t
    LEFT JOIN rep_lines rl ON rl.store_id = ac.customer_id
    GROUP BY c.customer_id, c.name, rl.product_id, rl.prod_name
    ORDER BY c.customer_id, rl.product_id NULLS LAST
    """
)

_HEADER_ONLY_SUM_SQL = text(
    """
    SELECT COALESCE(SUM(o.header_order_amount_cents), 0)::BIGINT AS hdr_cents
    FROM std_sales_orders o
    WHERE o.tenant_id = :t
      AND o.order_status = 'header_only'
      AND COALESCE(o.is_reversal, FALSE) = FALSE
      AND o.business_date >= CAST(:ps AS date)
      AND o.business_date < CAST(:pe AS date)
    """
)

_UNALLOCATED_RETURNS_SQL = text(
    """
    SELECT r.customer_id, r.header_return_amount_cents AS amount
    FROM std_returns r
    WHERE r.tenant_id = :t AND r.return_status = 'confirmed' AND NOT r.is_reversal
      AND r.business_date >= CAST(:ps AS date) AND r.business_date < CAST(:pe AS date)
      AND NOT EXISTS (SELECT 1 FROM std_return_lines rl WHERE rl.return_id = r.return_id)
      AND NOT EXISTS (
          SELECT 1 FROM std_returns rv WHERE rv.tenant_id = :t AND rv.original_doc_id = r.return_id
          AND rv.is_reversal AND rv.return_status = 'confirmed'
          AND rv.business_date < CAST(:pe AS date)
      )
    """
)

_PENDING_REP_RETURNS_SQL = text(
    """
    SELECT DISTINCT r.customer_id
    FROM std_returns r
    WHERE r.tenant_id = :t
      AND r.return_status = 'pending'
      AND r.business_date >= CAST(:ps AS date)
      AND r.business_date < CAST(:pe AS date)
    """
)

_BRAND_REVERSAL_LOCK_SQL = text(
    """
    WITH bad_sales_rev AS (
        SELECT DISTINCT l.product_id
        FROM std_sales_orders rev
        LEFT JOIN std_sales_orders orig
          ON orig.order_id = rev.original_doc_id AND orig.tenant_id = rev.tenant_id
        JOIN std_sales_order_lines l
          ON l.order_id = rev.order_id AND l.tenant_id = rev.tenant_id
        WHERE rev.tenant_id = :t
          AND rev.order_status = 'confirmed'
          AND rev.is_reversal = TRUE
          AND (
              (
                  orig.order_id IS NOT NULL
                  AND (
                      (
                          orig.business_date >= CAST(:ps AS date)
                          AND orig.business_date < CAST(:pe AS date)
                          AND NOT (
                              rev.business_date >= CAST(:ps AS date)
                              AND rev.business_date < CAST(:pe AS date)
                          )
                      )
                      OR (
                          rev.business_date >= CAST(:ps AS date)
                          AND rev.business_date < CAST(:pe AS date)
                          AND NOT (
                              orig.business_date >= CAST(:ps AS date)
                              AND orig.business_date < CAST(:pe AS date)
                          )
                      )
                  )
              )
              OR (
                  (rev.original_doc_id IS NULL OR orig.order_id IS NULL)
                  AND rev.business_date >= CAST(:ps AS date)
                  AND rev.business_date < CAST(:pe AS date)
              )
          )
    ),
    bad_ret_rev AS (
        SELECT DISTINCT rl.product_id
        FROM std_returns rrev
        LEFT JOIN std_returns rorig
          ON rorig.return_id = rrev.original_doc_id AND rorig.tenant_id = rrev.tenant_id
        JOIN std_return_lines rl
          ON rl.return_id = rrev.return_id AND rl.tenant_id = rrev.tenant_id
        WHERE rrev.tenant_id = :t
          AND rrev.return_status = 'confirmed'
          AND rrev.is_reversal = TRUE
          AND (
              (
                  rorig.return_id IS NOT NULL
                  AND (
                      (
                          rorig.business_date >= CAST(:ps AS date)
                          AND rorig.business_date < CAST(:pe AS date)
                          AND NOT (
                              rrev.business_date >= CAST(:ps AS date)
                              AND rrev.business_date < CAST(:pe AS date)
                          )
                      )
                      OR (
                          rrev.business_date >= CAST(:ps AS date)
                          AND rrev.business_date < CAST(:pe AS date)
                          AND NOT (
                              rorig.business_date >= CAST(:ps AS date)
                              AND rorig.business_date < CAST(:pe AS date)
                          )
                      )
                  )
              )
              OR (
                  (rrev.original_doc_id IS NULL OR rorig.return_id IS NULL)
                  AND rrev.business_date >= CAST(:ps AS date)
                  AND rrev.business_date < CAST(:pe AS date)
              )
          )
    )
    SELECT product_id FROM bad_sales_rev
    UNION
    SELECT product_id FROM bad_ret_rev
    """
)

_PURCHASE_BY_PRODUCT_SQL = text(
    """
    SELECT pol.product_id,
           SUM(
               (CASE WHEN COALESCE(po.is_reversal, FALSE) THEN -1 ELSE 1 END)
               * pol.trade_qty * pol.trade_unit_price_cents
           ) AS po_amount_dec
    FROM std_purchase_orders po
    JOIN std_purchase_order_lines pol
      ON pol.po_id = po.po_id AND pol.tenant_id = po.tenant_id
    WHERE po.tenant_id = :t
      AND po.po_status = 'confirmed'
      AND po.business_date >= CAST(:ps AS date)
      AND po.business_date < CAST(:pe AS date)
    GROUP BY pol.product_id
    """
)

_INVENTORY_BY_PRODUCT_SQL = text(
    """
    WITH latest_snap AS (
        SELECT MAX(snapshot_date) AS max_d
        FROM std_inventory_snapshots
        WHERE tenant_id = :t AND snapshot_date <= CAST(:as_of AS date)
    )
    SELECT s.product_id,
           CASE WHEN BOOL_AND(s.available IS NOT NULL)
                THEN SUM(GREATEST(0, s.available)) END AS sellable_qty
    FROM std_inventory_snapshots s
    JOIN std_warehouses w
      ON w.warehouse_id = s.warehouse_id AND w.tenant_id = s.tenant_id
    JOIN latest_snap ls ON s.snapshot_date = ls.max_d
    WHERE s.tenant_id = :t
      AND w.is_sellable = TRUE
      AND ls.max_d IS NOT NULL
    GROUP BY s.product_id
    """
)

_PRIOR_3M_PRODUCT_MONTHLY_SQL = text(
    f"""
    WITH over_ret_lines AS MATERIALIZED {_OVER_RET_3M_CTE},
    sales_agg AS (
        SELECT to_char(o.business_date, 'YYYY-MM') AS ym,
               l.product_id,
               SUM(
                   (CASE WHEN COALESCE(o.is_reversal, FALSE) THEN -1 ELSE 1 END)
                   * CASE WHEN COALESCE(l.is_free_gift, FALSE) THEN 0
                          ELSE l.trade_qty * l.trade_unit_price_cents END
               ) AS rev_dec,
               SUM(
                   (CASE WHEN COALESCE(o.is_reversal, FALSE) THEN -1 ELSE 1 END)
                   * COALESCE(
                       NULLIF(l.cost_amount_cents, 0),
                       l.base_qty * NULLIF(l.unit_cost_cents, 0)
                   )
               ) AS cost_dec
        FROM std_sales_orders o
        JOIN {COSTED_SALES_LINES_SQL} l
          ON l.order_id = o.order_id
        JOIN std_products p
          ON p.product_id = l.product_id AND p.tenant_id = o.tenant_id
        WHERE o.tenant_id = :t
          AND o.order_status = 'confirmed'
          AND o.business_date >= CAST(:m3_start AS date)
          AND o.business_date < CAST(:m3_end AS date)
          AND l.line_id NOT IN (SELECT source_line_id FROM over_ret_lines)
          AND (l.unit_cost_cents > 0 OR l.cost_amount_cents > 0)
        GROUP BY 1, 2
    ),
    ret_agg AS (
        SELECT to_char(r.business_date, 'YYYY-MM') AS ym,
               rl.product_id,
               SUM(
                   (CASE WHEN COALESCE(r.is_reversal, FALSE) THEN -1 ELSE 1 END)
                   * CASE WHEN rl.is_free_gift OR sol.is_free_gift THEN 0
                          ELSE rl.trade_qty * rl.trade_unit_price_cents END
               ) AS rev_dec,
               SUM(
                   (CASE WHEN COALESCE(r.is_reversal, FALSE) THEN -1 ELSE 1 END)
                   * CASE WHEN NULLIF(sol.cost_amount_cents, 0) IS NOT NULL AND sol.base_qty > 0
                          THEN rl.base_qty * sol.cost_amount_cents::numeric / sol.base_qty
                          ELSE rl.base_qty * sol.unit_cost_cents END
               ) AS cost_dec
        FROM std_returns r
        JOIN std_return_lines rl
          ON rl.return_id = r.return_id AND rl.tenant_id = r.tenant_id
        LEFT JOIN {COSTED_SALES_LINES_SQL} sol
          ON sol.line_id = rl.source_line_id AND sol.tenant_id = r.tenant_id
        JOIN std_products p
          ON p.product_id = rl.product_id AND p.tenant_id = r.tenant_id
        WHERE r.tenant_id = :t
          AND r.return_status = 'confirmed'
          AND r.business_date >= CAST(:m3_start AS date)
          AND r.business_date < CAST(:m3_end AS date)
          AND (rl.source_line_id IS NULL
               OR rl.source_line_id NOT IN (SELECT source_line_id FROM over_ret_lines))
          AND (sol.unit_cost_cents > 0 OR sol.cost_amount_cents > 0)
        GROUP BY 1, 2
    )
    SELECT ym, product_id, SUM(rev_dec) AS net_rev_dec, SUM(cost_dec) AS net_cost_dec
    FROM (
        SELECT ym, product_id, rev_dec, cost_dec FROM sales_agg
        UNION ALL
        SELECT ym, product_id, -rev_dec AS rev_dec, -cost_dec AS cost_dec FROM ret_agg
    ) u
    GROUP BY ym, product_id
    """
)

# 与 0029_sales_rls_source_cutover.py 完全同源的上海当日在效 + 归属来源白名单 SQL
_ACTIVE_REP_CUSTOMERS_SQL = text(
    """
    SELECT DISTINCT a.rep_user_id, a.customer_id
    FROM std_assignments a
    WHERE a.tenant_id = :t
      AND a.assignment_source IN ('erp_master', 'admin_grant')
      AND a.valid_from <= (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai')::date
      AND (
          a.valid_to IS NULL
          OR a.valid_to >= (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai')::date
      )
      AND (CAST(:rep_filter AS TEXT) IS NULL OR a.rep_user_id = :rep_filter)
    """
)

_ACTIVE_PLANS_SQL = text(
    """
    SELECT plan_id, period, brand_key, brand_display, version_no,
           target_basis, target_amount_cents, std_front_gm_bps,
           std_source, owner_name, fee_counterparty, note, confirmed_by, confirmed_at
    FROM tgt_brand_plans
    WHERE tenant_id = :t AND period = :p AND is_active = TRUE
    ORDER BY brand_key
    """
)

_ACTIVE_FEE_LEDGER_SQL = text(
    """
    SELECT entry_id, period, counterparty, item_name, brand_key,
           receivable_cents, claimed_cents, claim_submitted_at,
           received_cents, confirmed_comp_cents, advanced_cents,
           cost_offset_cents, due_date, evidence_status,
           unique_offset_target, COALESCE(subsidy_already_in_book_cost, FALSE) AS in_book_cost
    FROM fin_fee_ledger
    WHERE tenant_id = :t AND period = :p
    ORDER BY entry_id
    """
)

_LATEST_DECISIONS_SQL = text(
    """
    SELECT DISTINCT ON (brand_key)
           decision_id, brand_key, decision, reason, snapshot_json, decided_by, decided_at
    FROM tgt_brand_decisions
    WHERE tenant_id = :t AND period = :p
    ORDER BY brand_key, decided_at DESC, decision_id DESC
    """
)

_BRAND_ALL_DECISIONS_SQL = text(
    """
    SELECT decision_id, decision, reason, snapshot_json, decided_by, decided_at
    FROM tgt_brand_decisions
    WHERE tenant_id = :t AND period = :p AND brand_key = :bk
    ORDER BY decided_at DESC, decision_id DESC
    LIMIT 20
    """
)

_ACTIVE_REP_GOALS_STAFF_SQL = text(
    """
    SELECT goal_id, rep_user_id, brand_key, version_no,
           net_sales_target_cents, target_dist_stores, confirmed_by, confirmed_at
    FROM tgt_rep_goals
    WHERE tenant_id = :t AND period = :p AND is_active = TRUE
      AND (CAST(:rep_filter AS TEXT) IS NULL OR rep_user_id = :rep_filter)
    ORDER BY rep_user_id, brand_key
    """
)

_SHORT_WIN_RETURNS_SQL = text(
    """
    SELECT COUNT(DISTINCT r.return_id)::BIGINT AS ret_cnt,
           COALESCE(
               SUM(
                   (CASE WHEN COALESCE(r.is_reversal, FALSE) THEN -1 ELSE 1 END)
                   * CASE WHEN rl.line_id IS NULL THEN r.header_return_amount_cents
                          WHEN rl.is_free_gift OR sol.is_free_gift THEN 0
                          ELSE rl.trade_qty * rl.trade_unit_price_cents END
               ),
               0
           ) AS ret_dec
    FROM std_returns r
    LEFT JOIN std_return_lines rl ON rl.return_id = r.return_id AND rl.tenant_id = r.tenant_id
    LEFT JOIN std_sales_order_lines sol
      ON sol.line_id = rl.source_line_id AND sol.tenant_id = r.tenant_id
    WHERE r.tenant_id = :t
      AND r.return_status = 'confirmed'
      AND r.business_date >= CAST(:ps AS date)
      AND r.business_date < CAST(:pe AS date)
    """
)

_NEW_DIST_STORES_SQL = text(
    """
    SELECT COUNT(DISTINCT (COALESCE(o.delivery_store_id, o.billing_customer_id), l.product_id))
    FROM std_sales_orders o
    JOIN std_sales_order_lines l
      ON l.order_id = o.order_id AND l.tenant_id = o.tenant_id
    WHERE o.tenant_id = :t
      AND o.order_status = 'confirmed'
      AND COALESCE(o.is_reversal, FALSE) = FALSE
      AND COALESCE(l.is_free_gift, FALSE) = FALSE
      AND o.business_date >= CAST(:ps AS date)
      AND o.business_date < CAST(:pe AS date)
      AND NOT EXISTS (
          SELECT 1 FROM std_sales_orders rev
          WHERE rev.tenant_id = :t AND rev.original_doc_id = o.order_id
            AND rev.is_reversal AND rev.order_status = 'confirmed'
            AND rev.business_date < CAST(:pe AS date)
      )
      AND NOT EXISTS (
          SELECT 1
          FROM std_sales_orders po
          JOIN std_sales_order_lines pl
            ON pl.order_id = po.order_id AND pl.tenant_id = po.tenant_id
          WHERE po.tenant_id = :t
            AND po.order_status = 'confirmed'
            AND COALESCE(po.is_reversal, FALSE) = FALSE
            AND COALESCE(po.delivery_store_id, po.billing_customer_id)
                = COALESCE(o.delivery_store_id, o.billing_customer_id)
            AND pl.product_id = l.product_id
            AND NOT COALESCE(pl.is_free_gift, FALSE)
            AND NOT EXISTS (
                SELECT 1 FROM std_sales_orders rev
                WHERE rev.tenant_id = :t AND rev.original_doc_id = po.order_id
                  AND rev.is_reversal AND rev.order_status = 'confirmed'
                  AND rev.business_date < CAST(:pe AS date)
            )
            AND po.business_date >= CAST(:ps AS date) - INTERVAL '90 days'
            AND po.business_date < CAST(:ps AS date)
      )
    """
)


# ─────────────────────────────────────────────────────────────────────────────
# 分角色 Bootstrap 探针（新 P1-3 闭环：sales 绝不触碰 tgt_brand_plans）
# ─────────────────────────────────────────────────────────────────────────────


def probe_target_profit_tab_status(
    session: Session, viewer: ViewerContext
) -> Literal["ready", "partial", "locked"]:
    """分角色探测 target-profit 视角开通状态（sales 无订单仍可看本人个人目标）。"""
    if viewer.role == "sales":
        has_my_goal = bool(
            session.scalar(
                text(
                    "SELECT 1 FROM tgt_rep_goals"
                    " WHERE tenant_id = :t AND is_active = TRUE LIMIT 1"
                ),
                {"t": viewer.tenant_id},
            )
        )
        if has_my_goal:
            return "ready"
        has_my_scope = any(
            bool(
                session.scalar(
                    text(f"SELECT 1 FROM {tbl} WHERE tenant_id = :t LIMIT 1"),
                    {"t": viewer.tenant_id},
                )
            )
            for tbl in ("std_assignments", "std_sales_orders", "std_products")
        )
        return "partial" if has_my_scope else "locked"

    has_sales = bool(
        session.scalar(
            text("SELECT 1 FROM std_sales_orders WHERE tenant_id = :t LIMIT 1"),
            {"t": viewer.tenant_id},
        )
    )
    has_lines = bool(
        session.scalar(
            text(
                "SELECT 1 FROM std_sales_order_lines l"
                " JOIN std_sales_orders o ON o.order_id = l.order_id"
                " WHERE o.tenant_id = :t LIMIT 1"
            ),
            {"t": viewer.tenant_id},
        )
    )
    has_prods = bool(
        session.scalar(
            text("SELECT 1 FROM std_products WHERE tenant_id = :t LIMIT 1"),
            {"t": viewer.tenant_id},
        )
    )
    if not (has_sales and has_lines and has_prods):
        return "locked"

    has_plan = bool(
        session.scalar(
            text(
                "SELECT 1 FROM tgt_brand_plans"
                " WHERE tenant_id = :t AND is_active = TRUE LIMIT 1"
            ),
            {"t": viewer.tenant_id},
        )
    )
    return "ready" if has_plan else "partial"


# ─────────────────────────────────────────────────────────────────────────────
# 内部公共解析与聚合辅助
# ─────────────────────────────────────────────────────────────────────────────


def _load_product_brand_map(
    session: Session, tenant_id: str, as_of_date: str
) -> dict[int, tuple[str, str, BrandSource, str]]:
    """返回 product_id -> (brand_key, brand_display, brand_source, category_label)。"""
    rows = session.execute(
        _PRODUCTS_WITH_BRAND_SQL, {"t": tenant_id, "as_of": as_of_date}
    ).mappings().all()
    out: dict[int, tuple[str, str, BrandSource, str]] = {}
    for r in rows:
        bkey, bdisp, bsrc = resolve_brand_identity(
            ontology_node_code=r["node_code"],
            ontology_node_name=r["node_name"],
            attr_tags=r["attr_tags"],
            base_category=r["base_category"],
        )
        cat = str(r["base_category"] or "").strip() or "未分类"
        out[int(r["product_id"])] = (bkey, bdisp, bsrc, cat)
    return out


def _prior_3_full_months_bounds(anchor_period: str) -> tuple[str, str]:
    y, m = int(anchor_period[:4]), int(anchor_period[5:7])
    end_d = date(y, m, 1)
    start_m = m - 3
    start_y = y
    if start_m <= 0:
        start_m += 12
        start_y -= 1
    start_d = date(start_y, start_m, 1)
    return start_d.isoformat(), end_d.isoformat()


def _compute_prior_3m_ref_bps(
    session: Session,
    tenant_id: str,
    anchor_period: str,
    prod_brand: dict[int, tuple[str, str, BrandSource, str]],
) -> dict[str, int]:
    """用单条 PG SQL CTE 在库内聚合前 3 个完整自然月，有效月 >= 2 时取中位数（bps）。"""
    m3_start, m3_end = _prior_3_full_months_bounds(anchor_period)
    rows = session.execute(
        _PRIOR_3M_PRODUCT_MONTHLY_SQL,
        {"t": tenant_id, "m3_start": m3_start, "m3_end": m3_end},
    ).mappings().all()

    by_brand_ym: dict[str, dict[str, list[Decimal]]] = defaultdict(dict)
    for r in rows:
        pid = int(r["product_id"])
        meta = prod_brand.get(pid)
        if not meta:
            continue
        bkey = meta[0]
        ym = str(r["ym"])
        pair = by_brand_ym[bkey].setdefault(ym, [Decimal("0"), Decimal("0")])
        pair[0] += Decimal(str(r["net_rev_dec"] or 0))
        pair[1] += Decimal(str(r["net_cost_dec"] or 0))

    ref_map: dict[str, int] = {}
    for bkey, ym_map in by_brand_ym.items():
        monthly_bps: list[int] = []
        for rev_d, cost_d in ym_map.values():
            rev_c = round_cents_decimal(rev_d)
            gp_c = round_cents_decimal(rev_d - cost_d)
            bps = compute_rate_bps(gp_c, rev_c)
            if bps is not None:
                monthly_bps.append(bps)
        if len(monthly_bps) >= 2:
            med = statistics.median(monthly_bps)
            ref_map[bkey] = int(Decimal(str(med)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return ref_map


def _top_reference_products(totals: dict[int, Decimal]) -> list[int]:
    """本人缺品和管理全盘均按当期销售额选前五，平额按商品 ID 固定次序。"""
    return sorted(totals, key=lambda pid: (-totals[pid], pid))[:5]


class _BestsellerRisks:
    """只在管理全盘收集各业务员必铺参照和全公司畅销品的成本风险。"""

    def __init__(self, session: Session, tenant: str, locked: set[int]) -> None:
        self.locked = locked
        self.reps: dict[int, set[str]] = defaultdict(set)
        for rep in session.execute(
            _ACTIVE_REP_CUSTOMERS_SQL, {"t": tenant, "rep_filter": None}
        ).mappings():
            self.reps[int(rep["customer_id"])].add(str(rep["rep_user_id"]))
        self.totals: dict[str | None, dict[int, Decimal]] = defaultdict(
            lambda: defaultdict(Decimal)
        )
        self.gp: dict[tuple[str | None, int], Decimal] = defaultdict(Decimal)
        self.pending: set[tuple[str | None, int]] = set()
        self.names: dict[int, str] = {}

    def record(
        self,
        *,
        pid: int,
        store: int | None,
        name: str,
        ranking_sales: Decimal | None,
        signed_gp: Decimal | None,
    ) -> None:
        if ranking_sales is not None:
            self.names[pid] = name
        scopes: list[str | None] = [None]
        if store is not None:
            scopes.extend(self.reps.get(store, ()))
        for scope in scopes:
            if ranking_sales is not None:
                self.totals[scope][pid] += ranking_sales
            if signed_gp is None:
                self.pending.add((scope, pid))
            else:
                self.gp[scope, pid] += signed_gp

    def messages(self, returns_unknown: bool) -> list[str]:
        messages = []
        for scope in sorted(self.totals, key=lambda value: value or ""):
            for pid in _top_reference_products(self.totals[scope]):
                if (scope, pid) in self.pending or pid in self.locked:
                    label = "成本待核"
                elif returns_unknown:
                    label = "售后待核，盈亏未定"
                elif self.gp[scope, pid] < 0:
                    label = "负毛利"
                else:
                    continue
                messages.append(
                    f"{scope or '全公司'}销售额前五的「{self.names[pid]}」{label}，"
                    "请确认是否为引流品。"
                )
        return messages


def _evaluate_brand_sales_and_margin(
    session: Session,
    tenant_id: str,
    period: TargetPeriodSpec,
    prod_brand: dict[int, tuple[str, str, BrandSource, str]],
    *,
    include_risks: bool,
) -> tuple[dict[str, dict[str, Any]], int, _BestsellerRisks | None, int]:
    """使用共用瀑布逐行纯函数核算各品牌净销、毛利一、赠品成本、缺成本与近期流速。

    返回:
    - brand_acc: brand_key -> 确定性累计字典
    - neg_margin_line_count: 短窗口可信正成本单笔负毛利行数（仅管理财务使用）
    - risks: 管理端畅销品风险（非管理岗位不收集）
    - ordered_store_cnt: 区间有效开单门店总数
    """
    params = {"t": tenant_id, "ps": period.target_start, "pe": period.effective_fact_end}
    sales_rows = session.execute(_SALES_LINES_CONFIRMED_SQL, params).mappings().all()
    ret_rows = session.execute(_RETURN_LINES_CONFIRMED_SQL, params).mappings().all()
    locked_pids = {
        int(x) for x in session.execute(_BRAND_REVERSAL_LOCK_SQL, params).scalars().all()
    }

    risks = _BestsellerRisks(session, tenant_id, locked_pids) if include_risks else None
    as_of_d = date.fromisoformat(period.as_of_date)
    w7_start = as_of_d - timedelta(days=6)
    w30_start = as_of_d - timedelta(days=29)

    brand_acc: dict[str, dict[str, Any]] = {}
    store_sales_net: dict[int, Decimal] = defaultdict(Decimal)
    store_qty_net: dict[int, Decimal] = defaultdict(Decimal)
    brand_store_sales_net: dict[tuple[str, int], Decimal] = defaultdict(Decimal)
    brand_store_qty_net: dict[tuple[str, int], Decimal] = defaultdict(Decimal)
    # 按 (brand_key, doc_kind, root_doc_id, product_id) 聚合缺成本敞口：
    # 仅同一原单同品在同期内被完整红冲抵零时归零，严禁跨单/跨期红冲抵消另一笔缺成本单据
    missing_buckets: dict[tuple[str, str, int, int], dict[str, Any]] = {}
    neg_margin_lines = 0

    def _ensure(pid: int) -> dict[str, Any] | None:
        meta = prod_brand.get(pid)
        if not meta:
            return None
        bkey, bdisp, bsrc, cat = meta
        acc = brand_acc.get(bkey)
        if acc is None:
            acc = {
                "brand_key": bkey,
                "brand_display": bdisp,
                "brand_source": bsrc,
                "category_label": cat,
                "total_net_sales_dec": Decimal("0"),
                "covered_sales_dec": Decimal("0"),
                "covered_gp1_dec": Decimal("0"),
                "gift_cost_dec": Decimal("0"),
                "missing_sales_dec": Decimal("0"),
                "missing_cnt": 0,
                "zero_price_missing_cnt": 0,
                "invalid_cnt": 0,
                "covered_cnt": 0,
                "recent_7d_sales_dec": Decimal("0"),
                "recent_30d_base_qty": Decimal("0"),
                "cross_rev_locked": False,
                "store_ids": set(),
            }
            brand_acc[bkey] = acc
        if pid in locked_pids:
            acc["cross_rev_locked"] = True
        return acc

    def _consume(rows: list[Any], sign: Decimal) -> None:
        nonlocal neg_margin_lines
        for r in rows:
            pid = int(r["product_id"])
            acc = _ensure(pid)
            if acc is None:
                continue
            bdate = r["business_date"]
            sid = int(r["store_id"]) if r["store_id"] is not None else None
            row_sign = -sign if bool(r["is_reversal"]) else sign

            ev = evaluate_line_revenue_and_cost(
                trade_qty=r["trade_qty"],
                base_qty=r["base_qty"],
                trade_unit_price_cents=r["trade_unit_price_cents"],
                is_free_gift=r["is_free_gift"],
                line_cost_cents=r["line_cost_cents"],
                prod_cost_cents=None,
            )
            if risks is not None:
                ranked = sign > 0 and not r["is_reversal"] and not r["is_free_gift"]
                risks.record(
                    pid=pid, store=sid, name=str(r["product_name"] or r["sku"]),
                    ranking_sales=ev.line_sales if ranked else None,
                    signed_gp=(
                        row_sign * (ev.line_sales - ev.line_cost) if ev.status == "valid" else None
                    ),
                )
            if ev.status == "invalid":
                acc["invalid_cnt"] += 1
                continue

            if sign > 0 and sid is not None:
                bqty_raw = Decimal(str(r["base_qty"] or 0))
                rev_sign = Decimal("-1") if bool(r["is_reversal"]) else Decimal("1")
                store_sales_net[sid] += rev_sign * ev.line_sales
                store_qty_net[sid] += rev_sign * bqty_raw
                brand_store_sales_net[(acc["brand_key"], sid)] += rev_sign * ev.line_sales
                brand_store_qty_net[(acc["brand_key"], sid)] += rev_sign * bqty_raw

            acc["total_net_sales_dec"] += row_sign * ev.line_sales
            if bdate >= w7_start and bdate <= as_of_d:
                acc["recent_7d_sales_dec"] += row_sign * ev.line_sales
            if sign > 0 and bdate >= w30_start and bdate <= as_of_d:
                bqty = Decimal(str(r["base_qty"] or 0))
                if bqty > 0:
                    acc["recent_30d_base_qty"] += (-bqty if bool(r["is_reversal"]) else bqty)

            if ev.status == "missing_cost":
                doc_kind = "sales" if sign > 0 else "return"
                root_id = int(r["root_doc_id"])
                rev_sign_int = -1 if bool(r["is_reversal"]) else 1
                rev_sign_dec = Decimal(rev_sign_int)
                bqty_miss = Decimal(str(r["base_qty"] or 0))
                mkey = (acc["brand_key"], doc_kind, root_id, pid)
                mb = missing_buckets.get(mkey)
                if mb is None:
                    mb = {
                        "net_lines": 0,
                        "net_qty": Decimal("0"),
                        "net_sales": Decimal("0"),
                        "net_zp_lines": 0,
                        "net_zp_qty": Decimal("0"),
                    }
                    missing_buckets[mkey] = mb
                mb["net_lines"] += rev_sign_int
                mb["net_qty"] += rev_sign_dec * bqty_miss
                mb["net_sales"] += rev_sign_dec * ev.excluded_abs_sales
                if ev.is_zero_price_missing:
                    mb["net_zp_lines"] += rev_sign_int
                    mb["net_zp_qty"] += rev_sign_dec * bqty_miss
                continue

            acc["covered_sales_dec"] += row_sign * ev.line_sales
            acc["covered_gp1_dec"] += row_sign * (ev.line_sales - ev.line_cost)
            acc["covered_cnt"] += 1
            if ev.is_gift:
                acc["gift_cost_dec"] += row_sign * ev.line_cost
            if row_sign > 0 and not ev.is_gift and ev.line_sales < ev.line_cost:
                neg_margin_lines += 1

    _consume(list(sales_rows), Decimal("1"))
    _consume(list(ret_rows), Decimal("-1"))
    for (bk, _doc_kind, _root_id, _pid), mb in missing_buckets.items():
        if mb["net_qty"] == 0 and mb["net_sales"] == 0:
            continue
        acc_b = brand_acc[bk]
        acc_b["missing_cnt"] += max(1, abs(int(mb["net_lines"])))
        acc_b["missing_sales_dec"] += abs(mb["net_sales"])
        if mb["net_zp_qty"] != 0:
            acc_b["zero_price_missing_cnt"] += max(1, abs(int(mb["net_zp_lines"])))
    ordered_stores = {
        sid
        for sid in (store_sales_net.keys() | store_qty_net.keys())
        if store_sales_net[sid] > 0 or store_qty_net[sid] > 0
    }
    for key in brand_store_sales_net.keys() | brand_store_qty_net.keys():
        bk, sid = key
        if (brand_store_sales_net[key] > 0 or brand_store_qty_net[key] > 0) and bk in brand_acc:
            brand_acc[bk]["store_ids"].add(sid)
    return brand_acc, neg_margin_lines, risks, len(ordered_stores)


def _load_purchase_by_brand(
    session: Session,
    tenant_id: str,
    period: TargetPeriodSpec,
    prod_brand: dict[int, tuple[str, str, BrandSource, str]],
) -> dict[str, int]:
    rows = session.execute(
        _PURCHASE_BY_PRODUCT_SQL,
        {"t": tenant_id, "ps": period.target_start, "pe": period.effective_fact_end},
    ).mappings().all()
    acc: dict[str, Decimal] = defaultdict(Decimal)
    for r in rows:
        meta = prod_brand.get(int(r["product_id"]))
        if not meta:
            continue
        acc[meta[0]] += Decimal(str(r["po_amount_dec"] or 0))
    return {k: round_cents_decimal(v) for k, v in acc.items()}


def _load_inventory_days_by_brand(
    session: Session,
    tenant_id: str,
    period: TargetPeriodSpec,
    prod_brand: dict[int, tuple[str, str, BrandSource, str]],
    brand_acc: dict[str, dict[str, Any]],
) -> dict[str, int | None]:
    rows = session.execute(
        _INVENTORY_BY_PRODUCT_SQL, {"t": tenant_id, "as_of": period.as_of_date}
    ).mappings().all()
    qty_by_brand: dict[str, Decimal] = defaultdict(Decimal)
    missing_available: set[str] = set()
    for r in rows:
        meta = prod_brand.get(int(r["product_id"]))
        if not meta:
            continue
        if r["sellable_qty"] is None:
            missing_available.add(meta[0])
        else:
            qty_by_brand[meta[0]] += Decimal(str(r["sellable_qty"]))

    span_days = max(
        1,
        min(
            30,
            (
                date.fromisoformat(period.effective_fact_end)
                - date.fromisoformat(period.target_start)
            ).days,
        ),
    )
    out: dict[str, int | None] = {}
    for bkey, stock_qty in qty_by_brand.items():
        if bkey in missing_available:
            continue
        if stock_qty <= 0:
            out[bkey] = 0
            continue
        sold_qty = brand_acc.get(bkey, {}).get("recent_30d_base_qty", Decimal("0"))
        if sold_qty <= 0:
            out[bkey] = None
            continue
        daily_qty = sold_qty / Decimal(span_days)
        if daily_qty <= 0:
            out[bkey] = None
        else:
            out[bkey] = int((stock_qty / daily_qty).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return out


def _match_fee_rows_to_brands(
    fee_rows: list[Any],
    plans_by_brand: dict[str, Any],
) -> tuple[dict[str, list[FeeLedgerRowInput]], set[str], list[OrphanBrandKeyOut]]:
    """严格按 brand_key 优先 + 同期间唯一 fee_counterparty 归属，防多品牌双算。"""
    cp_to_brands: dict[str, list[str]] = defaultdict(list)
    for bkey, pl in plans_by_brand.items():
        cp = str(pl.get("fee_counterparty") or "").strip()
        if cp:
            cp_to_brands[cp].append(bkey)

    by_brand: dict[str, list[FeeLedgerRowInput]] = defaultdict(list)
    unalloc_brands: set[str] = set()

    for r in fee_rows:
        item = FeeLedgerRowInput(
            entry_id=int(r["entry_id"]),
            receivable_cents=int(r["receivable_cents"] or 0),
            claimed_cents=int(r["claimed_cents"]) if r["claimed_cents"] is not None else None,
            confirmed_comp_cents=int(r["confirmed_comp_cents"] or 0),
            received_cents=int(r["received_cents"] or 0),
            advanced_cents=int(r["advanced_cents"] or 0),
            cost_offset_cents=int(r["cost_offset_cents"] or 0),
            unique_offset_target=(
                str(r["unique_offset_target"]) if r["unique_offset_target"] is not None else None
            ),
            subsidy_already_in_book_cost=bool(r["in_book_cost"]),
        )
        explicit_bk = str(r["brand_key"] or "").strip()
        if explicit_bk:
            by_brand[explicit_bk].append(item)
            continue

        cp = str(r["counterparty"] or "").strip()
        matched = cp_to_brands.get(cp, [])
        if len(matched) == 1:
            by_brand[matched[0]].append(item)
        elif len(matched) > 1:
            for bk in matched:
                unalloc_brands.add(bk)

    return by_brand, unalloc_brands, []


def _query_rep_sales_and_stores(
    session: Session,
    tenant_id: str,
    period: TargetPeriodSpec,
    prod_brand: dict[int, tuple[str, str, BrandSource, str]],
    rep_filter: str | None = None,
) -> tuple[
    dict[tuple[str, str], int],
    dict[tuple[str, str], int],
    dict[tuple[str, str], int],
    list[str],
    set[str],
]:
    """采用与 0029 完全同源的上海当日在效 + 来源白名单计算业务员净销、开单店数与近 7 日日均。"""
    assign_rows = session.execute(
        _ACTIVE_REP_CUSTOMERS_SQL, {"t": tenant_id, "rep_filter": rep_filter}
    ).mappings().all()
    cust_to_reps: dict[int, set[str]] = defaultdict(set)
    reps_seen: set[str] = set()
    for a in assign_rows:
        rid = str(a["rep_user_id"])
        cid = int(a["customer_id"])
        cust_to_reps[cid].add(rid)
        reps_seen.add(rid)

    if not cust_to_reps:
        return {}, {}, {}, sorted(reps_seen), set()

    params = {"t": tenant_id, "ps": period.target_start, "pe": period.effective_fact_end}
    sales_rows = session.execute(_REP_SALES_LINES_CONFIRMED_SQL, params).mappings().all()
    ret_rows = session.execute(_REP_RETURN_LINES_CONFIRMED_SQL, params).mappings().all()
    as_of_d = date.fromisoformat(period.as_of_date)
    p_start_d = date.fromisoformat(period.target_start)
    w7_start = as_of_d - timedelta(days=6)
    w7_days = max(1, min(7, (as_of_d - p_start_d).days + 1))

    net_dec: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    w7_dec: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    store_sales_net: dict[tuple[str, str, int], Decimal] = defaultdict(Decimal)

    def _apply(rows: list[Any], sign: Decimal) -> None:
        for r in rows:
            sid = int(r["store_id"]) if r["store_id"] is not None else None
            if sid is None:
                continue
            rids = cust_to_reps.get(sid)
            if not rids:
                continue
            pid = int(r["product_id"])
            bmeta = prod_brand.get(pid)
            if not bmeta:
                continue
            bkey = bmeta[0]
            if bool(r["is_free_gift"]):
                continue
            amt = Decimal(str(r["trade_qty"] or 0)) * Decimal(str(r["trade_unit_price_cents"] or 0))
            bdate = r["business_date"]
            row_sign = -sign if bool(r["is_reversal"]) else sign
            for rid in rids:
                net_dec[(rid, "__ALL__")] += row_sign * amt
                net_dec[(rid, bkey)] += row_sign * amt
                if bdate >= w7_start and bdate <= as_of_d:
                    w7_dec[(rid, "__ALL__")] += row_sign * amt
                    w7_dec[(rid, bkey)] += row_sign * amt
                if sign > 0:
                    s_delta = -amt if bool(r["is_reversal"]) else amt
                    store_sales_net[(rid, "__ALL__", sid)] += s_delta
                    store_sales_net[(rid, bkey, sid)] += s_delta

    _apply(list(sales_rows), Decimal("1"))
    _apply(list(ret_rows), Decimal("-1"))
    stores: dict[tuple[str, str], set[int]] = defaultdict(set)
    for (rid, bscope, sid), tot in store_sales_net.items():
        if tot > 0:
            stores[(rid, bscope)].add(sid)

    # 锁定存在未拆退货或待核（pending）退货（无论单头还是带明细）的客户对应业务员。
    pending_reps: set[str] = set()
    for ret in session.execute(_UNALLOCATED_RETURNS_SQL, params):
        for rid in cust_to_reps.get(ret.customer_id, ()):
            pending_reps.add(rid)
    for pending_cid in session.execute(_PENDING_REP_RETURNS_SQL, params).scalars().all():
        for rid in cust_to_reps.get(int(pending_cid), ()):
            pending_reps.add(rid)
    net_cents = {k: round_cents_decimal(v) for k, v in net_dec.items()}
    w7_daily = {k: round_cents_decimal(v / Decimal(w7_days)) for k, v in w7_dec.items()}
    store_cnts = {k: len(v) for k, v in stores.items()}
    return net_cents, store_cnts, w7_daily, sorted(reps_seen), pending_reps


# ─────────────────────────────────────────────────────────────────────────────
# 主查询：四级角色隔离入口
# ─────────────────────────────────────────────────────────────────────────────


def _query_sales_gap_stores_0029(
    session: Session,
    tenant_id: str,
    period: TargetPeriodSpec,
    target_rep: str,
) -> list[SalesGapStoreOut]:
    """与 0029 白名单完全同源的业务员本人缺口铺货店（零成本列，管理岗预览与真实 sales 全等）。"""
    rows = session.execute(
        _REP_GAP_STORES_SQL,
        {
            "t": tenant_id,
            "rep": target_rep,
            "ps": period.target_start,
            "pe": period.effective_fact_end,
        },
    ).mappings().all()
    if not rows:
        return []

    store_names: dict[int, str] = {}
    store_sales: dict[int, Decimal] = defaultdict(Decimal)
    store_pids: dict[int, set[int]] = defaultdict(set)
    pid_totals: dict[int, Decimal] = defaultdict(Decimal)
    pid_names: dict[int, str] = {}

    for r in rows:
        cid = int(r["customer_id"])
        store_names[cid] = str(r["customer_name"])
        if r["product_id"] is not None:
            pid = int(r["product_id"])
            amt = Decimal(str(r["amt_dec"] or 0))
            store_pids[cid].add(pid)
            store_sales[cid] += amt
            pid_totals[pid] += amt
            pid_names[pid] = str(r["prod_name"] or f"SKU-{pid}")

    # 取该业务员当期最畅销前 5 个品作为必铺参照
    top_pids = _top_reference_products(pid_totals)
    if not top_pids:
        return []

    gap_out: list[SalesGapStoreOut] = []
    for cid, cname in sorted(store_names.items(), key=lambda kv: (-store_sales[kv[0]], kv[0])):
        bought = store_pids.get(cid, set())
        missing = [pid for pid in top_pids if pid not in bought]
        if not missing:
            continue
        gap_out.append(
            SalesGapStoreOut(
                canonical_key=f"cust:{cid}",
                customer_name=cname,
                dim_node_name="本人片区",
                missing_a_count=len(missing),
                missing_a_names=[pid_names[p] for p in missing[:3]],
                period_sales_cents=round_cents_decimal(store_sales[cid]),
            )
        )
        if len(gap_out) >= 12:
            break
    return gap_out


def query_sales_my_targets(
    session: Session,
    viewer: ViewerContext,
    period: TargetPeriodSpec,
    *,
    preview_rep_id: str | None = None,
    gap_stores: list[SalesGapStoreOut] | None = None,
) -> SalesMyTargetsData:
    """业务员本人或财务岗只读预览（共用同源 0029 白名单 SQL，逐字段全等）。"""
    if viewer.role == "sales":
        if preview_rep_id is not None:
            raise PermissionError("sales 角色禁止使用 preview_rep_id")
        target_rep = viewer.user_id
        view_mode: Literal["sales_self", "sales_preview"] = "sales_self"
    else:
        if viewer.role not in FINANCE_ROLES:
            raise PermissionError("仅老板/财务/管理员可使用业务员视角预览")
        if not preview_rep_id or not preview_rep_id.strip():
            raise ValueError("管理岗预览必须指定有效的 preview_rep_id")
        target_rep = preview_rep_id.strip()
        view_mode = "sales_preview"

    prod_brand = _load_product_brand_map(session, viewer.tenant_id, period.as_of_date)
    bdisp_map = {meta[0]: meta[1] for meta in prod_brand.values()}
    bdisp_map["__ALL__"] = "全品牌汇总"

    goal_rows = session.execute(
        _ACTIVE_REP_GOALS_STAFF_SQL,
        {"t": viewer.tenant_id, "p": period.anchor_period, "rep_filter": target_rep},
    ).mappings().all()

    net_map, store_map, w7_map, _, pending_reps = _query_rep_sales_and_stores(
        session, viewer.tenant_id, period, prod_brand, rep_filter=target_rep
    )
    ret_cov = return_coverage_for_period(
        session, viewer.tenant_id, period.target_start, period.effective_fact_end
    )
    ret_incomplete = not bool(ret_cov["complete"])
    rep_unavailable = (
        period.window_type == "cross_month"
        or ret_incomplete
        or target_rep in pending_reps
    )

    goals_out: list[SalesMyGoalRowOut] = []
    if goal_rows:
        for g in goal_rows:
            bk = str(g["brand_key"])
            raw_tgt_c = g["net_sales_target_cents"]
            raw_tgt_d = g["target_dist_stores"]
            tgt_c = int(raw_tgt_c) if raw_tgt_c is not None else None
            tgt_d = int(raw_tgt_d) if raw_tgt_d is not None else None
            act_c = (
                net_map.get((target_rep, bk), 0) if not rep_unavailable else None
            )
            act_d = store_map.get((target_rep, bk), 0)
            if rep_unavailable:
                progress = PaceMetrics()
            else:
                progress = compute_pace_metrics(
                    actual_cents=act_c,
                    target_cents=tgt_c,
                    remaining_days=period.remaining_days,
                    recent_7d_daily_cents=w7_map.get((target_rep, bk)),
                )
            goals_out.append(
                SalesMyGoalRowOut(
                    brand_key=bk,
                    brand_display=bdisp_map.get(bk, bk),
                    net_sales_target_cents=tgt_c,
                    actual_net_sales_cents=act_c,
                    completion_pct=progress.completion_pct,
                    achieved=progress.achieved,
                    remaining_cents=progress.remaining_cents,
                    required_daily_cents=progress.required_daily_cents,
                    pace_hint=progress.pace_hint,
                    target_dist_stores=tgt_d,
                    actual_dist_stores=act_d,
                )
            )
    else:
        # 冷启动：未设个人目标时仍老实展示本人当期净销与开单门店事实
        goals_out.append(
            SalesMyGoalRowOut(
                brand_key="__ALL__",
                brand_display="全品牌汇总（未设目标）",
                net_sales_target_cents=None,
                actual_net_sales_cents=(
                    net_map.get((target_rep, "__ALL__"), 0)
                    if not rep_unavailable
                    else None
                ),
                completion_pct=None,
                achieved=False,
                remaining_cents=None,
                required_daily_cents=None,
                pace_hint="unavailable",
                target_dist_stores=None,
                actual_dist_stores=store_map.get((target_rep, "__ALL__"), 0),
            )
        )

    resolved_gaps = (
        list(gap_stores)
        if gap_stores is not None
        else _query_sales_gap_stores_0029(session, viewer.tenant_id, period, target_rep)
    )
    out = SalesMyTargetsData(
        view_mode=view_mode,
        rep_user_id=target_rep,
        anchor_period=period.anchor_period,
        window_type=period.window_type,
        remaining_days=period.remaining_days,
        goals=goals_out,
        gap_stores=resolved_gaps,
    )
    enforce_target_payload_safe(out.model_dump(), "sales")
    return out


def _build_team_and_unallocated(
    session: Session,
    tenant_id: str,
    period: TargetPeriodSpec,
    prod_brand: dict[int, tuple[str, str, BrandSource, str]],
    plans_by_brand: dict[str, Any],
    *,
    ret_incomplete: bool = False,
) -> tuple[
    list[TeamRepProgressOut],
    list[UnallocatedBrandGapOut],
    list[str],
    list[OrphanBrandKeyOut],
]:
    goal_rows = session.execute(
        _ACTIVE_REP_GOALS_STAFF_SQL,
        {"t": tenant_id, "p": period.anchor_period, "rep_filter": None},
    ).mappings().all()
    net_map, store_map, w7_map, active_reps, pending_reps = _query_rep_sales_and_stores(
        session, tenant_id, period, prod_brand, rep_filter=None
    )

    known_brands = {meta[0] for meta in prod_brand.values()}
    orphans: list[OrphanBrandKeyOut] = []
    team_out: list[TeamRepProgressOut] = []
    alloc_sum_by_brand: dict[str, int] = defaultdict(int)

    for g in goal_rows:
        rid = str(g["rep_user_id"])
        bk = str(g["brand_key"])
        if bk != "__ALL__" and bk not in known_brands:
            orphans.append(
                OrphanBrandKeyOut(source_table="tgt_rep_goals", brand_key=bk, label=f"{rid} · {bk}")
            )
        raw_tgt_c = g["net_sales_target_cents"]
        raw_tgt_d = g["target_dist_stores"]
        tgt_c = int(raw_tgt_c) if raw_tgt_c is not None else None
        tgt_d = int(raw_tgt_d) if raw_tgt_d is not None else None
        if bk != "__ALL__" and tgt_c is not None:
            alloc_sum_by_brand[bk] += tgt_c
        rep_unavailable = (
            period.window_type == "cross_month"
            or ret_incomplete
            or rid in pending_reps
        )
        act_c = net_map.get((rid, bk), 0) if not rep_unavailable else None
        act_d = store_map.get((rid, bk), 0)
        if rep_unavailable:
            progress = PaceMetrics()
        else:
            progress = compute_pace_metrics(
                actual_cents=act_c,
                target_cents=tgt_c,
                remaining_days=period.remaining_days,
                recent_7d_daily_cents=w7_map.get((rid, bk)),
            )
        team_out.append(
            TeamRepProgressOut(
                rep_user_id=rid,
                brand_key=bk,
                version_no=int(g["version_no"]),
                net_sales_target_cents=tgt_c,
                actual_net_sales_cents=act_c,
                completion_pct=progress.completion_pct,
                achieved=progress.achieved,
                remaining_cents=progress.remaining_cents,
                required_daily_cents=progress.required_daily_cents,
                pace_hint=progress.pace_hint,
                target_dist_stores=tgt_d,
                actual_dist_stores=act_d,
            )
        )

    unalloc_out: list[UnallocatedBrandGapOut] = []
    for bk, pl in sorted(plans_by_brand.items()):
        if pl.get("target_basis") == "net_sales" and pl.get("target_amount_cents") is not None:
            btgt = int(pl["target_amount_cents"])
            asum = alloc_sum_by_brand.get(bk, 0)
            unalloc_out.append(
                UnallocatedBrandGapOut(
                    brand_key=bk,
                    brand_display=str(pl["brand_display"]),
                    brand_target_cents=btgt,
                    allocated_sum_cents=asum,
                    unallocated_cents=btgt - asum,
                )
            )
    return team_out, unalloc_out, active_reps, orphans


def query_target_profit_overview(
    session: Session,
    viewer: ViewerContext,
    period: TargetPeriodSpec,
    *,
    effective_role: str | None = None,
    preview_rep_id: str | None = None,
    sales_gap_stores: list[SalesGapStoreOut] | None = None,
) -> FinanceTargetProfitData | ScmTargetProfitData | OpsTargetProfitData | SalesMyTargetsData:
    """四级角色物理隔离主查询入口（支持 demo_role_focus 通过 effective_role 降权）。"""
    role = effective_role or viewer.role
    if role == "sales" or preview_rep_id is not None:
        return query_sales_my_targets(
            session,
            viewer,
            period,
            preview_rep_id=preview_rep_id,
            gap_stores=sales_gap_stores,
        )

    is_finance = role in FINANCE_ROLES
    is_scm = role == "scm"
    is_ops = role == "ops"

    prod_brand = _load_product_brand_map(session, viewer.tenant_id, period.as_of_date)
    known_brands = {meta[0] for meta in prod_brand.values()}
    brand_acc, neg_margin_lines, risks, ordered_store_cnt = _evaluate_brand_sales_and_margin(
        session, viewer.tenant_id, period, prod_brand,
        include_risks=is_finance and viewer.role in FINANCE_ROLES,
    )
    hdr_only_cents = int(
        session.scalar(
            _HEADER_ONLY_SUM_SQL,
            {"t": viewer.tenant_id, "ps": period.target_start, "pe": period.effective_fact_end},
        )
        or 0
    )
    hdr_returns = session.execute(
        _UNALLOCATED_RETURNS_SQL,
        {"t": viewer.tenant_id, "ps": period.target_start, "pe": period.effective_fact_end},
    ).all()
    hdr_return_cents = (
        sum(int(r.amount) for r in hdr_returns)
        if all(r.amount is not None for r in hdr_returns)
        else None
    )
    inv_days_map = _load_inventory_days_by_brand(
        session, viewer.tenant_id, period, prod_brand, brand_acc
    )

    plan_rows = session.execute(
        _ACTIVE_PLANS_SQL, {"t": viewer.tenant_id, "p": period.anchor_period}
    ).mappings().all()
    plans_by_brand: dict[str, dict[str, Any]] = {str(r["brand_key"]): dict(r) for r in plan_rows}

    decision_rows = session.execute(
        _LATEST_DECISIONS_SQL, {"t": viewer.tenant_id, "p": period.anchor_period}
    ).mappings().all()
    decisions_by_brand: dict[str, DecisionSummaryOut] = {
        str(r["brand_key"]): DecisionSummaryOut(
            decision=cast(DecisionKind, str(r["decision"])),
            decided_by=str(r["decided_by"]),
            decided_at=r["decided_at"].isoformat(),
        )
        for r in decision_rows
    }

    # 仅财务与 scm 加载采购额（ops 绝不展示采购额；ops 仅算整数完成率）
    po_by_brand = _load_purchase_by_brand(session, viewer.tenant_id, period, prod_brand)

    # 短窗口行为统计（非财务角色走物理隔离模型，绝不序列化 negative_margin_line_count）
    short_behavior_fin: ShortWindowBehaviorOut | None = None
    short_behavior_nf: NonFinanceShortWindowBehaviorOut | None = None
    is_short = period.window_type == "short_window"
    if is_short:
        ret_row = session.execute(
            _SHORT_WIN_RETURNS_SQL,
            {"t": viewer.tenant_id, "ps": period.target_start, "pe": period.effective_fact_end},
        ).mappings().one()
        new_dist = int(
            session.scalar(
                _NEW_DIST_STORES_SQL,
                {"t": viewer.tenant_id, "ps": period.target_start, "pe": period.effective_fact_end},
            )
            or 0
        )
        ret_cnt_v = int(ret_row["ret_cnt"] or 0)
        ret_cents_v = round_cents_decimal(Decimal(str(ret_row["ret_dec"] or 0)))
        if is_finance:
            short_behavior_fin = ShortWindowBehaviorOut(
                ordered_store_count=ordered_store_cnt,
                confirmed_return_count=ret_cnt_v,
                confirmed_return_cents=ret_cents_v,
                new_dist_store_count=new_dist,
                negative_margin_line_count=neg_margin_lines,
            )
        else:
            short_behavior_nf = NonFinanceShortWindowBehaviorOut(
                ordered_store_count=ordered_store_cnt,
                confirmed_return_count=ret_cnt_v,
                confirmed_return_cents=ret_cents_v,
                new_dist_store_count=new_dist,
            )

    all_brand_keys = sorted(set(brand_acc.keys()) | set(plans_by_brand.keys()))
    ret_cov = return_coverage_for_period(
        session, viewer.tenant_id, period.target_start, period.effective_fact_end
    )
    ret_incomplete = not bool(ret_cov["complete"])
    team_goals, unalloc_by_brand, active_reps, team_orphans = _build_team_and_unallocated(
        session,
        viewer.tenant_id,
        period,
        prod_brand,
        plans_by_brand,
        ret_incomplete=ret_incomplete,
    )

    orphans: list[OrphanBrandKeyOut] = list(team_orphans)
    for bk, pl in plans_by_brand.items():
        if bk not in known_brands:
            orphans.append(
                OrphanBrandKeyOut(
                    source_table="tgt_brand_plans",
                    brand_key=bk,
                    label=str(pl["brand_display"]),
                )
            )
    target_period_status: Literal["ready", "partial", "cross_month_unsupported"] = (
        "cross_month_unsupported"
        if period.window_type == "cross_month"
        else ("partial" if hdr_only_cents > 0 or hdr_returns or ret_incomplete else "ready")
    )

    as_of_d = date.fromisoformat(period.as_of_date)
    p_start_d = date.fromisoformat(period.target_start)
    w7_days = max(1, min(7, (as_of_d - p_start_d).days + 1))

    # ── 分流 1：非财务管理岗（ops / scm）独立白名单模型 ──
    if is_ops or is_scm:
        ops_rows: list[OpsBrandRowOut] = []
        scm_rows: list[ScmBrandRowOut] = []
        for bk in all_brand_keys:
            acc = brand_acc.get(bk)
            pl_opt: dict[str, Any] | None = plans_by_brand.get(bk)
            bdisp = str(
                (pl_opt or {}).get("brand_display") or (acc or {}).get("brand_display") or bk
            )
            bsrc: BrandSource = (acc or {}).get("brand_source", "category_fallback")
            cat = str((acc or {}).get("category_label") or "未分类")
            owner = str((pl_opt or {}).get("owner_name") or "未指定")
            basis: TargetBasis | None = (pl_opt or {}).get("target_basis")
            raw_tgt = pl_opt.get("target_amount_cents") if pl_opt else None
            tgt_amt = int(raw_tgt) if raw_tgt is not None else None
            net_c = round_cents_decimal(acc["total_net_sales_dec"]) if acc else 0
            w7_daily = (
                round_cents_decimal(acc["recent_7d_sales_dec"] / Decimal(w7_days))
                if acc
                else None
            )
            inv_d = inv_days_map.get(bk)
            latest_dec = decisions_by_brand.get(bk)

            if (
                period.window_type == "cross_month"
                or basis is None
                or tgt_amt is None
                or (basis == "net_sales" and (hdr_returns or ret_incomplete))
            ):
                act_basis: int | None = None
                progress = PaceMetrics()
            elif basis == "confirmed_purchase":
                act_basis = po_by_brand.get(bk, 0)
                progress = compute_pace_metrics(
                    actual_cents=act_basis,
                    target_cents=tgt_amt,
                    remaining_days=period.remaining_days,
                    recent_7d_daily_cents=None,
                )
            else:
                act_basis = net_c
                progress = compute_pace_metrics(
                    actual_cents=act_basis,
                    target_cents=tgt_amt,
                    remaining_days=period.remaining_days,
                    recent_7d_daily_cents=w7_daily,
                )

            if ret_incomplete and basis != "confirmed_purchase":
                nf_code, nf_lbl = "return_unverified", "售后/退货覆盖待核"
            elif hdr_returns and basis != "confirmed_purchase":
                nf_code, nf_lbl = "unallocated_returns", "退货归属待核"
            elif inv_d is not None and inv_d >= 35:
                nf_code, nf_lbl = "high_inventory", f"库存可卖 {inv_d} 天"
            elif progress.pace_hint == "missed":
                nf_code, nf_lbl = "missed", "本月目标未达"
            elif progress.pace_hint == "need_speedup":
                nf_code, nf_lbl = "need_speedup", "进度需提速"
            elif pl_opt is None or progress.pace_hint == "unavailable":
                nf_code, nf_lbl = "no_target", "未设目标"
            else:
                nf_code, nf_lbl = "normal", "进度正常"

            if is_ops:
                is_ns = basis == "net_sales" and period.window_type != "cross_month"
                ops_rows.append(
                    OpsBrandRowOut(
                        brand_key=bk,
                        brand_display=bdisp,
                        brand_source=bsrc,
                        category_label=cat,
                        owner_name=owner,
                        target_basis=basis,
                        net_sales_target_amount_cents=tgt_amt if is_ns else None,
                        net_sales_actual_cents=(
                            net_c
                            if (
                                basis != "confirmed_purchase"
                                and not hdr_returns
                                and not ret_incomplete
                            )
                            else None
                        ),
                        net_sales_remaining_cents=progress.remaining_cents if is_ns else None,
                        net_sales_required_daily_cents=(
                            progress.required_daily_cents if is_ns else None
                        ),
                        completion_pct=progress.completion_pct,
                        achieved=progress.achieved,
                        pace_hint=progress.pace_hint,
                        inventory_days=inv_d,
                        non_finance_risk_code=nf_code,
                        non_finance_risk_label=nf_lbl,
                        latest_decision=latest_dec,
                    )
                )
            else:
                scm_rows.append(
                    ScmBrandRowOut(
                        brand_key=bk,
                        brand_display=bdisp,
                        brand_source=bsrc,
                        category_label=cat,
                        owner_name=owner,
                        target_basis=basis,
                        target_amount_cents=tgt_amt,
                        actual_basis_cents=act_basis,
                        completion_pct=progress.completion_pct,
                        achieved=progress.achieved,
                        remaining_cents=progress.remaining_cents,
                        required_daily_cents=progress.required_daily_cents,
                        pace_hint=progress.pace_hint,
                        net_sales_cents=None if (hdr_returns or ret_incomplete) else net_c,
                        inventory_days=inv_d,
                        non_finance_risk_code=nf_code,
                        non_finance_risk_label=nf_lbl,
                        latest_decision=latest_dec,
                    )
                )

        if is_ops:
            ops_rows.sort(key=lambda x: (x.net_sales_actual_cents or 0), reverse=True)
            ops_data = OpsTargetProfitData(
                anchor_period=period.anchor_period,
                window_type=period.window_type,
                remaining_days=period.remaining_days,
                short_window_behavior_only=is_short,
                short_window_behavior=short_behavior_nf,
                target_period_status=target_period_status,
                unattributed_header_only_cents=hdr_only_cents,
                unattributed_return_count=len(hdr_returns),
                unattributed_return_cents=hdr_return_cents,
                brands=ops_rows,
                team_goals=team_goals,
                unallocated_by_brand=unalloc_by_brand,
                orphaned_brand_keys=orphans,
            )
            enforce_target_payload_safe(ops_data.model_dump(), "ops")
            return ops_data
        scm_rows.sort(key=lambda x: (x.net_sales_cents or 0), reverse=True)
        scm_data = ScmTargetProfitData(
            anchor_period=period.anchor_period,
            window_type=period.window_type,
            remaining_days=period.remaining_days,
            short_window_behavior_only=is_short,
            short_window_behavior=short_behavior_nf,
            target_period_status=target_period_status,
            unattributed_header_only_cents=hdr_only_cents,
            unattributed_return_count=len(hdr_returns),
            unattributed_return_cents=hdr_return_cents,
            brands=scm_rows,
            team_goals=team_goals,
            unallocated_by_brand=unalloc_by_brand,
            orphaned_brand_keys=orphans,
        )
        enforce_target_payload_safe(scm_data.model_dump(), "scm")
        return scm_data

    # ── 分流 2：老板/财务/管理员（FINANCE_ROLES）完整视角 ──
    fee_rows = session.execute(
        _ACTIVE_FEE_LEDGER_SQL, {"t": viewer.tenant_id, "p": period.anchor_period}
    ).mappings().all()
    fee_by_brand, unalloc_cp_brands, _ = _match_fee_rows_to_brands(list(fee_rows), plans_by_brand)
    for r in fee_rows:
        ebk = str(r["brand_key"] or "").strip()
        if ebk and ebk not in known_brands:
            orphans.append(
                OrphanBrandKeyOut(
                    source_table="fin_fee_ledger",
                    brand_key=ebk,
                    label=f"{r['counterparty']} · {r['item_name']}",
                )
            )

    ref_3m_map = _compute_prior_3m_ref_bps(
        session, viewer.tenant_id, period.anchor_period, prod_brand
    )

    fin_rows: list[FinanceBrandRowOut] = []
    for bk in all_brand_keys:
        acc = brand_acc.get(bk)
        pl_fin: dict[str, Any] | None = plans_by_brand.get(bk)
        bdisp = str(
            (pl_fin or {}).get("brand_display") or (acc or {}).get("brand_display") or bk
        )
        bsrc = (acc or {}).get("brand_source", "category_fallback")
        cat = str((acc or {}).get("category_label") or "未分类")
        owner = str((pl_fin or {}).get("owner_name") or "未指定")
        plan_ver = int(pl_fin["version_no"]) if pl_fin else None
        std_src = (pl_fin or {}).get("std_source")
        basis = (pl_fin or {}).get("target_basis")
        raw_tgt_fin = pl_fin.get("target_amount_cents") if pl_fin else None
        tgt_amt = int(raw_tgt_fin) if raw_tgt_fin is not None else None
        raw_gm = pl_fin.get("std_front_gm_bps") if pl_fin else None
        std_gm_bps = int(raw_gm) if raw_gm is not None else None

        net_c = round_cents_decimal(acc["total_net_sales_dec"]) if acc else 0
        cov_c = round_cents_decimal(acc["covered_sales_dec"]) if acc else 0
        miss_c = max(0, round_cents_decimal(acc["missing_sales_dec"])) if acc else 0
        gift_cost_c = round_cents_decimal(acc["gift_cost_dec"]) if acc else 0
        w7_daily = (
            round_cents_decimal(acc["recent_7d_sales_dec"] / Decimal(w7_days)) if acc else None
        )
        inv_d = inv_days_map.get(bk)

        if (
            period.window_type == "cross_month"
            or basis is None
            or tgt_amt is None
            or (basis == "net_sales" and (hdr_returns or ret_incomplete))
        ):
            act_basis = None
            progress = PaceMetrics()
        elif basis == "confirmed_purchase":
            act_basis = po_by_brand.get(bk, 0)
            progress = compute_pace_metrics(
                actual_cents=act_basis,
                target_cents=tgt_amt,
                remaining_days=period.remaining_days,
                recent_7d_daily_cents=None,
            )
        else:
            act_basis = net_c
            progress = compute_pace_metrics(
                actual_cents=act_basis,
                target_cents=tgt_amt,
                remaining_days=period.remaining_days,
                recent_7d_daily_cents=w7_daily,
            )

        # 毛利一与差标准毛利判定（短窗口强制清空平均毛利判决）
        margin_lock_reason: str | None = None
        cost_cov_status: Literal["full", "partial", "missing", "locked"]
        front_gp1_c: int | None = None
        front_gm_bps: int | None = None
        margin_gap_c: int | None = None
        front_surplus_c: int | None = None
        zero_net_complete = False

        if is_short:
            cost_cov_status = "locked"
            margin_lock_reason = "short_window_behavior_only"
        elif ret_incomplete:
            cost_cov_status = "locked"
            margin_lock_reason = "return_coverage_incomplete"
        elif hdr_returns:
            cost_cov_status = "locked"
            margin_lock_reason = "unallocated_header_returns"
        elif acc is not None and acc["cross_rev_locked"]:
            cost_cov_status = "locked"
            margin_lock_reason = "cross_period_reversal"
        elif acc is None:
            cost_cov_status = "missing"
        elif (
            max(0, int(acc["zero_price_missing_cnt"])) > 0
            or max(0, int(acc["invalid_cnt"])) > 0
        ):
            cost_cov_status = "locked"
            margin_lock_reason = "zero_price_missing_or_invalid_cost"
        elif (
            acc["covered_sales_dec"] <= 0 and max(0, int(acc["missing_cnt"])) == 0
        ):
            # 存在有效有成本明细但销售与退货/红冲相抵为 0 或跨期退货超销售为负净销：
            # 成本覆盖完整，不再误标 missing_cost；毛利一如实取 covered_gp1_dec，
            # 毛利率因分母 <= 0 置 None。
            if int(acc.get("covered_cnt", 0)) > 0:
                cost_cov_status = "full"
                zero_net_complete = True
                front_gp1_c = round_cents_decimal(acc["covered_gp1_dec"])
                front_gm_bps = None
                if (
                    period.window_type in ("full_month", "partial_month")
                    and std_gm_bps is not None
                ):
                    _, margin_gap_c, front_surplus_c = compute_margin_gap_and_surplus(
                        covered_net_sales_cents=max(0, cov_c),
                        actual_gp1_cents=front_gp1_c,
                        std_front_gm_bps=std_gm_bps,
                    )
            else:
                cost_cov_status = "missing"
        elif cov_c <= 0:
            cost_cov_status = "missing"
        else:
            cost_cov_status = "partial" if max(0, int(acc["missing_cnt"])) > 0 else "full"
            front_gp1_c = round_cents_decimal(acc["covered_gp1_dec"])
            front_gm_bps = compute_rate_bps(front_gp1_c, cov_c)
            if (
                cost_cov_status == "full"
                and period.window_type in ("full_month", "partial_month")
                and std_gm_bps is not None
            ):
                _, margin_gap_c, front_surplus_c = compute_margin_gap_and_surplus(
                    covered_net_sales_cents=cov_c,
                    actual_gp1_cents=front_gp1_c,
                    std_front_gm_bps=std_gm_bps,
                )

        reb = compute_rebate_pool_and_break_even(
            rows=fee_by_brand.get(bk, ()),
            window_type=period.window_type,
            margin_gap_cents=margin_gap_c,
            front_surplus_cents=front_surplus_c,
            unallocated_counterparty=(bk in unalloc_cp_brands),
        )

        # 确定性大白话风险码与标签
        if ret_incomplete:
            rk_code, rk_lbl = "return_unverified", "售后/退货覆盖待核"
        elif hdr_returns:
            rk_code, rk_lbl = "unallocated_returns", "退货归属待核"
        elif cost_cov_status == "partial":
            rk_code, rk_lbl = "missing_cost", "部分缺进价，达标待核"
        elif margin_lock_reason == "cross_period_reversal":
            rk_code, rk_lbl = "cross_rev_lock", "跨期红冲待核"
        elif margin_lock_reason == "zero_price_missing_or_invalid_cost":
            rk_code, rk_lbl = "gift_cost_lock", "赠品/0价缺进价"
        elif cost_cov_status == "missing":
            rk_code, rk_lbl = "missing_cost", "缺进价暂不算"
        elif std_gm_bps is None:
            rk_code, rk_lbl = "no_standard", "未定标准"
        elif reb.break_even_status == "advance_exceeds_receivable":
            rk_code, rk_lbl = "advance_overhang", "垫付大于应得厂投"
        elif reb.break_even_status == "deficit_even_full":
            rk_code, rk_lbl = "deficit_even_full", "厂投全给也亏"
        elif reb.break_even_status in (
            "rebate_dependent",
            "rebate_dependent_partial_month_provisional",
        ):
            rk_code, rk_lbl = "rebate_hold", "靠厂投兜底"
        elif reb.break_even_status == "no_rebate":
            rk_code, rk_lbl = "front_margin_gap", "前台未达标"
        elif reb.break_even_status == "offset_target_unverified":
            rk_code, rk_lbl = "offset_unverified", "冲抵待核"
        elif reb.break_even_status == "unallocated_counterparty":
            rk_code, rk_lbl = "unalloc_cp", "厂投待绑品牌"
        elif inv_d is not None and inv_d >= 35:
            rk_code, rk_lbl = "high_inventory", f"库存可卖 {inv_d} 天"
        elif progress.pace_hint == "missed":
            rk_code, rk_lbl = "missed", "本月目标未达"
        elif progress.pace_hint == "need_speedup":
            rk_code, rk_lbl = "need_speedup", "进度需提速"
        elif progress.achieved:
            rk_code, rk_lbl = "clean", "健康达成"
        elif progress.pace_hint == "unavailable":
            rk_code, rk_lbl = "no_target", "目标或实绩待核"
        else:
            rk_code, rk_lbl = "in_progress", "目标进行中"

        fin_rows.append(
            FinanceBrandRowOut(
                brand_key=bk,
                brand_display=bdisp,
                brand_source=bsrc,
                category_label=cat,
                owner_name=owner,
                plan_version_no=plan_ver,
                std_source=std_src,
                target_basis=basis,
                target_amount_cents=tgt_amt,
                actual_basis_cents=act_basis,
                completion_pct=progress.completion_pct,
                achieved=progress.achieved,
                remaining_cents=progress.remaining_cents,
                required_daily_cents=progress.required_daily_cents,
                pace_hint=progress.pace_hint,
                net_sales_cents=None if (hdr_returns or ret_incomplete) else net_c,
                covered_net_sales_cents=(
                    cov_c if ((cov_c > 0 or zero_net_complete) and not ret_incomplete) else None
                ),
                missing_cost_sales_cents=miss_c,
                cost_coverage_status=cost_cov_status,
                margin_lock_reason=margin_lock_reason,
                gift_cost_cents=gift_cost_c,
                front_gp1_cents=front_gp1_c,
                front_gm_bps=front_gm_bps,
                std_front_gm_bps=std_gm_bps,
                ref_90d_gm_bps=ref_3m_map.get(bk) if std_gm_bps is None else None,
                margin_gap_cents=margin_gap_c,
                front_surplus_cents=front_surplus_c,
                rebate_status=reb.rebate_status,
                accrued_cents=reb.accrued_cents,
                claimed_cents=reb.claimed_cents,
                confirmed_comp_cents=reb.confirmed_comp_cents,
                received_cents=reb.received_cents,
                pending_rebate_cents=reb.pending_rebate_cents,
                over_received_cents=reb.over_received_cents,
                total_advanced_cents=reb.total_advanced_cents,
                excluded_rows_advanced_cents=reb.excluded_rows_advanced_cents,
                advance_overhang_cents=reb.advance_overhang_cents,
                eligible_cost_offset_disclosed_cents=reb.eligible_cost_offset_disclosed_cents,
                excluded_book_cost_subsidy_cents=reb.excluded_book_cost_subsidy_cents,
                net_policy_rebate_cents=reb.net_policy_rebate_cents,
                break_even_status=reb.break_even_status,
                break_even_fulfillment_pct=reb.break_even_fulfillment_pct,
                break_even_deficit_cents=reb.break_even_deficit_cents,
                inventory_days=inv_d,
                risk_code=rk_code,
                risk_label=rk_lbl,
                latest_decision=decisions_by_brand.get(bk),
                fee_counterparty=(
                    str(pl_fin["fee_counterparty"]).strip() or None
                    if (pl_fin and pl_fin.get("fee_counterparty"))
                    else None
                ),
                note=str(pl_fin.get("note") or "") if pl_fin else "",
            )
        )

    # 默认按差标准毛利降序、净销额降序
    fin_rows.sort(
        key=lambda x: (
            x.margin_gap_cents if x.margin_gap_cents is not None else -1,
            x.net_sales_cents or 0,
        ),
        reverse=True,
    )

    total_gap = sum(br.margin_gap_cents for br in fin_rows if br.margin_gap_cents is not None)
    std_brand_cnt = sum(
        1
        for br in fin_rows
        if br.std_front_gm_bps is not None and br.margin_gap_cents is not None
    )
    unconf_or_miss_cnt = sum(1 for br in fin_rows if br.margin_gap_cents is None)
    rebate_hold_rows = [
        br
        for br in fin_rows
        if br.break_even_status
        in ("rebate_dependent", "rebate_dependent_partial_month_provisional")
    ]
    pending_reb_total = sum(br.pending_rebate_cents or 0 for br in rebate_hold_rows)

    # 分账汇总（进货与净销严禁合并！）
    def aggregate_progress(basis: str) -> tuple[int | None, int | None, PaceMetrics]:
        rows = [
            br for br in fin_rows
            if br.target_basis == basis and (br.target_amount_cents or 0) > 0
        ]
        target = sum(br.target_amount_cents or 0 for br in rows) or None
        actual = (
            sum(br.actual_basis_cents or 0 for br in rows)
            if rows and all(br.actual_basis_cents is not None for br in rows)
            and period.window_type != "cross_month"
            else None
        )
        return target, actual, compute_pace_metrics(
            actual_cents=actual, target_cents=target, remaining_days=period.remaining_days,
            recent_7d_daily_cents=None,
        )

    ns_target_sum, ns_actual_sum, ns_progress = aggregate_progress("net_sales")
    po_target_sum, po_actual_sum, po_progress = aggregate_progress("confirmed_purchase")

    # 品类热力卡片汇总
    cat_agg: dict[str, dict[str, int]] = {}
    for br in fin_rows:
        ckey = "待补标准/进价" if br.margin_gap_cents is None else br.category_label
        entry = cat_agg.setdefault(ckey, {"total": 0, "missed": 0, "gap_cents": 0, "hold": 0})
        entry["total"] += 1
        if br.margin_gap_cents is not None and br.margin_gap_cents > 0:
            entry["missed"] += 1
            entry["gap_cents"] += br.margin_gap_cents
        if br.break_even_status in (
            "rebate_dependent",
            "rebate_dependent_partial_month_provisional",
        ):
            entry["hold"] += 1
    cat_cards = [
        {"category": k, **v}
        for k, v in sorted(
            cat_agg.items(),
            key=lambda kv: (kv[0] == "待补标准/进价", -kv[1]["gap_cents"], kv[0]),
        )
    ]

    rebate_period_status: Literal[
        "full_month", "partial_month_provisional", "cross_month_unsupported"
    ] = (
        "cross_month_unsupported"
        if period.window_type == "cross_month"
        else ("full_month" if period.window_type == "full_month" else "partial_month_provisional")
    )

    return FinanceTargetProfitData(
        bestseller_risks=risks.messages(ret_incomplete or bool(hdr_returns)) if risks else [],
        anchor_period=period.anchor_period,
        window_type=period.window_type,
        remaining_days=period.remaining_days,
        short_window_behavior_only=is_short,
        short_window_behavior=short_behavior_fin,
        target_period_status=target_period_status,
        rebate_period_status=rebate_period_status,
        unattributed_header_only_cents=hdr_only_cents,
        unattributed_return_count=len(hdr_returns),
        unattributed_return_cents=hdr_return_cents,
        kpi={
            "total_net_sales_cents": (
                round_cents_decimal(
                    sum((a["total_net_sales_dec"] for a in brand_acc.values()), Decimal(0))
                )
                + hdr_only_cents
                - hdr_return_cents
                if hdr_return_cents is not None and not ret_incomplete
                else None
            ),
            "missing_cost_sales_cents": sum(br.missing_cost_sales_cents for br in fin_rows),
            "recent_7d_sales_cents": (
                round_cents_decimal(
                    sum((a["recent_7d_sales_dec"] for a in brand_acc.values()), Decimal(0))
                )
                if not hdr_returns and not ret_incomplete
                else None
            ),
            "net_sales_target_cents": ns_target_sum,
            "net_sales_actual_cents": ns_actual_sum,
            "net_sales_completion_pct": ns_progress.completion_pct,
            "net_sales_achieved": ns_progress.achieved,
            "purchase_target_cents": po_target_sum,
            "purchase_actual_cents": po_actual_sum,
            "purchase_completion_pct": po_progress.completion_pct,
            "purchase_achieved": po_progress.achieved,
            "total_margin_gap_cents": (
                None
                if (is_short or period.window_type == "cross_month" or not std_brand_cnt)
                else total_gap
            ),
            "confirmed_std_brand_count": std_brand_cnt,
            "incomplete_brand_count": unconf_or_miss_cnt,
            "rebate_hold_brand_count": len(rebate_hold_rows),
            "rebate_hold_pending_cents": pending_reb_total,
            "decided_brand_count": len(decisions_by_brand),
        },
        category_cards=cat_cards,
        brands=fin_rows,
        team_goals=team_goals,
        unallocated_by_brand=unalloc_by_brand,
        orphaned_brand_keys=orphans,
        preview_rep_options=active_reps,
        caliber_notes={
            "gp1_caliber": (
                "本模块毛利一与 /v2 毛利瀑布同源（含赠品成本与退货原行成本回溯）；"
                "与老「财务」页（未含赠品成本与退货回溯）存在正常口径差异。"
            ),
            "rebate_caliber": (
                "季返/年返按台账归属月计入；随货折让已冲进价部分仅披露不重复加回厂投池，"
                "但该类行上的经销商垫付照常全额扣除。"
            ),
        },
    )


def query_brand_detail(
    session: Session,
    viewer: ViewerContext,
    period: TargetPeriodSpec,
    brand_key: str,
    *,
    effective_role: str | None = None,
) -> FinanceBrandDetailData | NonFinanceBrandDetailData:
    """品牌详情抽屉（sales 禁止调用；ops/scm 零财务字段且拍板仅三字段）。"""
    role = effective_role or viewer.role
    if role == "sales":
        raise PermissionError("sales 角色禁止查看品牌详情")

    overview = query_target_profit_overview(session, viewer, period, effective_role=role)
    if isinstance(overview, SalesMyTargetsData):
        raise PermissionError("sales 视角不可访问品牌详情")

    team_sub = [t for t in overview.team_goals if t.brand_key in (brand_key, "__ALL__")]
    dec_rows = session.execute(
        _BRAND_ALL_DECISIONS_SQL,
        {"t": viewer.tenant_id, "p": period.anchor_period, "bk": brand_key},
    ).mappings().all()

    if isinstance(overview, FinanceTargetProfitData):
        hit_fin = next((b for b in overview.brands if b.brand_key == brand_key), None)
        if hit_fin is None:
            raise LookupError(f"未找到品牌 {brand_key}")
        fee_rows = session.execute(
            _ACTIVE_FEE_LEDGER_SQL, {"t": viewer.tenant_id, "p": period.anchor_period}
        ).mappings().all()
        plan_rows = session.execute(
            _ACTIVE_PLANS_SQL, {"t": viewer.tenant_id, "p": period.anchor_period}
        ).mappings().all()
        plans_by_brand = {str(r["brand_key"]): dict(r) for r in plan_rows}
        matched_map, _, _ = _match_fee_rows_to_brands(list(fee_rows), plans_by_brand)
        matched_ids = {x.entry_id for x in matched_map.get(brand_key, ())}
        entries_out: list[dict[str, int | str | bool | None]] = [
            {
                "entry_id": int(r["entry_id"]),
                "counterparty": str(r["counterparty"]),
                "item_name": str(r["item_name"]),
                "receivable_cents": int(r["receivable_cents"] or 0),
                "claimed_cents": (
                    int(r["claimed_cents"]) if r["claimed_cents"] is not None else None
                ),
                "claim_submitted_at": (
                    r["claim_submitted_at"].isoformat() if r["claim_submitted_at"] else None
                ),
                "confirmed_comp_cents": int(r["confirmed_comp_cents"] or 0),
                "received_cents": int(r["received_cents"] or 0),
                "advanced_cents": int(r["advanced_cents"] or 0),
                "cost_offset_cents": int(r["cost_offset_cents"] or 0),
                "unique_offset_target": (
                    str(r["unique_offset_target"]) if r["unique_offset_target"] else None
                ),
                "subsidy_already_in_book_cost": bool(r["in_book_cost"]),
            }
            for r in fee_rows
            if int(r["entry_id"]) in matched_ids
        ]
        full_decs = [
            DecisionFullOut(
                decision_id=int(d["decision_id"]),
                decision=cast(DecisionKind, str(d["decision"])),
                reason=str(d["reason"] or ""),
                decided_by=str(d["decided_by"]),
                decided_at=d["decided_at"].isoformat(),
                snapshot_json=dict(d["snapshot_json"] or {}),
            )
            for d in dec_rows
        ]
        return FinanceBrandDetailData(
            anchor_period=period.anchor_period,
            brand=hit_fin,
            fee_entries=entries_out,
            decisions=full_decs,
            team_breakdown=team_sub,
            waterfall_caliber_note=(
                "本模块毛利一与 /v2 毛利瀑布采用同一逐行判定（含赠品成本与退货回溯），"
                "与老「财务」页口径差异属正常披露项。"
            ),
        )

    hit_nf = next((b for b in overview.brands if b.brand_key == brand_key), None)
    if hit_nf is None:
        raise LookupError(f"未找到品牌 {brand_key}")
    summ_decs = [
        DecisionSummaryOut(
            decision=cast(DecisionKind, str(d["decision"])),
            decided_by=str(d["decided_by"]),
            decided_at=d["decided_at"].isoformat(),
        )
        for d in dec_rows
    ]
    nf_out = NonFinanceBrandDetailData(
        view_mode="ops" if role == "ops" else "scm",
        anchor_period=period.anchor_period,
        brand=hit_nf,
        decisions=summ_decs,
        team_breakdown=team_sub,
    )
    enforce_target_payload_safe(nf_out.model_dump(), role)
    return nf_out


def query_overview_target_banner(
    session: Session,
    viewer: ViewerContext,
    period: TargetPeriodSpec,
    *,
    effective_role: str | None = None,
) -> dict[str, int | str | None] | None:
    """老「总览」轻量协同摘要：仅限 FINANCE_ROLES 且包裹于独立 SAVEPOINT，失败静默降级。"""
    role = effective_role or viewer.role
    if role not in FINANCE_ROLES:
        return None
    try:
        with session.begin_nested():
            has_plan = session.scalar(
                text(
                    "SELECT 1 FROM tgt_brand_plans"
                    " WHERE tenant_id = :t AND period = :p AND is_active = TRUE LIMIT 1"
                ),
                {"t": viewer.tenant_id, "p": period.anchor_period},
            )
            if not has_plan:
                return None
            data = query_target_profit_overview(session, viewer, period, effective_role=role)
            if not isinstance(data, FinanceTargetProfitData):
                return None
            gap_raw = data.kpi.get("total_margin_gap_cents")
            return {
                "anchor_period": data.anchor_period,
                "total_margin_gap_cents": int(gap_raw) if isinstance(gap_raw, int) else None,
                "rebate_hold_brand_count": int(data.kpi.get("rebate_hold_brand_count") or 0),
                "confirmed_std_brand_count": int(data.kpi.get("confirmed_std_brand_count") or 0),
            }
    except Exception:
        return None


# ─────────────────────────────────────────────────────────────────────────────
# 版本化写入服务（并发锁 + 409 乐观锁 + 防双计校验）
# ─────────────────────────────────────────────────────────────────────────────


def upsert_brand_plan(
    session: Session, viewer: ViewerContext, req: BrandPlanUpsertRequest
) -> dict[str, Any]:
    """版本化登记/更新重点品牌目标与标准（pg_advisory_xact_lock + expected_version_no）。"""
    lock_key = f"tgt_plan:{viewer.tenant_id}:{req.period}:{req.brand_key}"
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:lk, 0))"), {"lk": lock_key}
    )

    cur = session.execute(
        text(
            "SELECT plan_id, version_no FROM tgt_brand_plans"
            " WHERE tenant_id = :t AND period = :p AND brand_key = :bk AND is_active = TRUE"
            " FOR UPDATE"
        ),
        {"t": viewer.tenant_id, "p": req.period, "bk": req.brand_key},
    ).mappings().first()

    cur_ver = int(cur["version_no"]) if cur is not None else 0
    if req.expected_version_no != cur_ver:
        raise VersionConflictError(
            f"版本冲突：当前生效版本为 v{cur_ver}，"
            f"提交预期为 v{req.expected_version_no}，请刷新后重试"
        )

    if cur is not None:
        session.execute(
            text(
                "UPDATE tgt_brand_plans SET is_active = FALSE, superseded_at = now()"
                " WHERE plan_id = :pid"
            ),
            {"pid": int(cur["plan_id"])},
        )

    next_ver = cur_ver + 1
    row = session.execute(
        text(
            "INSERT INTO tgt_brand_plans("
            " tenant_id, period, brand_key, brand_display, version_no,"
            " target_basis, target_amount_cents, std_front_gm_bps, std_source,"
            " owner_name, fee_counterparty, note, confirmed_by"
            ") VALUES ("
            " :t, :p, :bk, :bd, :ver, :basis, :amt, :gm, :src, :own, :cp, :note, :uid"
            ") RETURNING plan_id, version_no, confirmed_at"
        ),
        {
            "t": viewer.tenant_id,
            "p": req.period,
            "bk": req.brand_key,
            "bd": req.brand_display.strip(),
            "ver": next_ver,
            "basis": req.target_basis,
            "amt": req.target_amount_cents,
            "gm": req.std_front_gm_bps,
            "src": req.std_source,
            "own": req.owner_name.strip(),
            "cp": req.fee_counterparty.strip() if req.fee_counterparty else None,
            "note": req.note.strip(),
            "uid": viewer.user_id,
        },
    ).mappings().one()
    return {
        "plan_id": int(row["plan_id"]),
        "brand_key": req.brand_key,
        "period": req.period,
        "version_no": int(row["version_no"]),
        "confirmed_at": row["confirmed_at"].isoformat(),
    }


def upsert_rep_goal(
    session: Session, viewer: ViewerContext, req: RepGoalUpsertRequest
) -> dict[str, Any]:
    """版本化登记个人净销/铺货目标（仅查 std_assignments 校验在效 rep_user_id，兼容 ops）。"""
    rep = req.rep_user_id.strip()
    exists = session.scalar(
        text(
            "SELECT 1 FROM std_assignments a"
            " WHERE a.tenant_id = :t AND a.rep_user_id = :rep"
            "   AND a.assignment_source IN ('erp_master', 'admin_grant')"
            "   AND a.valid_from <= (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai')::date"
            "   AND ("
            "       a.valid_to IS NULL"
            "       OR a.valid_to >= (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Shanghai')::date"
            "   )"
            " LIMIT 1"
        ),
        {"t": viewer.tenant_id, "rep": rep},
    )
    if not exists:
        raise InvalidRepError(f"业务员 {rep!r} 在当前上海业务日无有效归属门店，禁止设置目标")

    lock_key = f"tgt_rep:{viewer.tenant_id}:{req.period}:{rep}:{req.brand_key}"
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:lk, 0))"), {"lk": lock_key}
    )

    cur = session.execute(
        text(
            "SELECT goal_id, version_no FROM tgt_rep_goals"
            " WHERE tenant_id = :t AND period = :p AND rep_user_id = :rep"
            "   AND brand_key = :bk AND is_active = TRUE"
            " FOR UPDATE"
        ),
        {"t": viewer.tenant_id, "p": req.period, "rep": rep, "bk": req.brand_key},
    ).mappings().first()

    cur_ver = int(cur["version_no"]) if cur is not None else 0
    if req.expected_version_no != cur_ver:
        raise VersionConflictError(
            f"版本冲突：当前生效版本为 v{cur_ver}，"
            f"提交预期为 v{req.expected_version_no}，请刷新后重试"
        )

    if cur is not None:
        session.execute(
            text(
                "UPDATE tgt_rep_goals SET is_active = FALSE, superseded_at = now()"
                " WHERE goal_id = :gid"
            ),
            {"gid": int(cur["goal_id"])},
        )

    next_ver = cur_ver + 1
    row = session.execute(
        text(
            "INSERT INTO tgt_rep_goals("
            " tenant_id, period, rep_user_id, brand_key, version_no,"
            " net_sales_target_cents, target_dist_stores, confirmed_by"
            ") VALUES (:t, :p, :rep, :bk, :ver, :amt, :dist, :uid)"
            " RETURNING goal_id, version_no, confirmed_at"
        ),
        {
            "t": viewer.tenant_id,
            "p": req.period,
            "rep": rep,
            "bk": req.brand_key,
            "ver": next_ver,
            "amt": req.net_sales_target_cents,
            "dist": req.target_dist_stores,
            "uid": viewer.user_id,
        },
    ).mappings().one()
    return {
        "goal_id": int(row["goal_id"]),
        "rep_user_id": rep,
        "brand_key": req.brand_key,
        "period": req.period,
        "version_no": int(row["version_no"]),
        "confirmed_at": row["confirmed_at"].isoformat(),
    }


def upsert_fee_claim(
    session: Session, viewer: ViewerContext, req: FeeClaimUpsertRequest
) -> dict[str, Any]:
    """复用 v2_wave1 防双计写入门禁，并同步写入 brand_key / claimed_cents / claim_submitted_at。"""
    fields_set = req.model_fields_set
    has_brand_key = "brand_key" in fields_set
    has_subsidy_flag = "subsidy_already_in_book_cost" in fields_set
    has_claimed_cents = "claimed_cents" in fields_set
    has_claim_submitted_at = "claim_submitted_at" in fields_set
    entry_id = upsert_v2_fee_entry(
        session,
        viewer.tenant_id,
        req.period,
        req.counterparty,
        req.item_name,
        receivable_cents=req.receivable_cents,
        received_cents=req.received_cents,
        confirmed_comp_cents=req.confirmed_comp_cents,
        advanced_cents=req.advanced_cents,
        cost_offset_cents=req.cost_offset_cents,
        due_date=req.due_date,
        owner_dept=req.owner_dept,
        evidence_status=req.evidence_status,
        voucher_no=req.voucher_no,
        voucher_amount_cents=req.voucher_amount_cents,
        unique_offset_target=req.unique_offset_target,
        subsidy_already_in_book_cost=(
            bool(req.subsidy_already_in_book_cost) if has_subsidy_flag else None
        ),
        campaign_id=req.campaign_id,
        preserve_extensions=True,
        create_only=req.create_only,
    )
    actual_bk = session.execute(
        text(
            "UPDATE fin_fee_ledger"
            " SET brand_key = CASE WHEN :has_bk THEN :bk ELSE brand_key END,"
            "     claimed_cents = CASE WHEN :has_cl THEN :cl ELSE claimed_cents END,"
            "     claim_submitted_at = CASE WHEN :has_csd THEN :csd ELSE claim_submitted_at END,"
            "     updated_at = now()"
            " WHERE tenant_id = :t AND entry_id = :eid"
            " RETURNING brand_key"
        ),
        {
            "t": viewer.tenant_id,
            "eid": entry_id,
            "has_bk": has_brand_key,
            "bk": req.brand_key,
            "has_cl": has_claimed_cents,
            "cl": req.claimed_cents,
            "has_csd": has_claim_submitted_at,
            "csd": req.claim_submitted_at,
        },
    ).scalar()
    return {"entry_id": entry_id, "period": req.period, "brand_key": actual_bk}


def create_brand_decision(
    session: Session,
    viewer: ViewerContext,
    period: TargetPeriodSpec,
    req: BrandDecisionCreateRequest,
) -> dict[str, Any]:
    """老板只追加拍板，由服务端抓取当期确定性快照固化落盘（含匹配台账 entry_id）。"""
    overview = query_target_profit_overview(session, viewer, period)
    snap: dict[str, Any] = {"period": req.period, "brand_key": req.brand_key}
    if isinstance(overview, FinanceTargetProfitData):
        hit = next((b for b in overview.brands if b.brand_key == req.brand_key), None)
        if hit is None:
            raise ValueError(f"品牌 {req.brand_key!r} 不存在或当期无有效主档，禁止写入拍板记录")
        snap["brand_snapshot"] = hit.model_dump()
        fee_rows = session.execute(
            _ACTIVE_FEE_LEDGER_SQL, {"t": viewer.tenant_id, "p": req.period}
        ).mappings().all()
        plan_rows = session.execute(
            _ACTIVE_PLANS_SQL, {"t": viewer.tenant_id, "p": req.period}
        ).mappings().all()
        plans_by_brand = {str(r["brand_key"]): dict(r) for r in plan_rows}
        matched_map, _, _ = _match_fee_rows_to_brands(list(fee_rows), plans_by_brand)
        snap["matched_fee_entry_ids"] = [x.entry_id for x in matched_map.get(req.brand_key, ())]

    row = session.execute(
        text(
            "INSERT INTO tgt_brand_decisions("
            " tenant_id, period, brand_key, decision, reason, snapshot_json, decided_by"
            ") VALUES (:t, :p, :bk, :dec, :rsn, CAST(:snap AS jsonb), :uid)"
            " RETURNING decision_id, decided_at"
        ),
        {
            "t": viewer.tenant_id,
            "p": req.period,
            "bk": req.brand_key,
            "dec": req.decision,
            "rsn": req.reason.strip(),
            "snap": json.dumps(snap, ensure_ascii=False),
            "uid": viewer.user_id,
        },
    ).mappings().one()
    return {
        "decision_id": int(row["decision_id"]),
        "brand_key": req.brand_key,
        "decision": req.decision,
        "decided_at": row["decided_at"].isoformat(),
    }
