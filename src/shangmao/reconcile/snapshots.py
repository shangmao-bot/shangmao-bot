"""按业务日、来源、截数和批次选取有效快照。缺失或局部没有全司余额。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class BalanceSnapshot:
    day: date | None = None
    scope: str | None = None
    current: int | None = None
    partial: int | None = None
    full_day: date | None = None
    full_value: int | None = None
    version: int | None = None
    mixed: bool = False
    cutoff: str | None = None
    stale: bool = False

    @property
    def label(self) -> str | None:
        return "mixed" if self.mixed else self.scope

    def fields(self, domain: str = "ar") -> dict[str, Any]:
        return {
            f"{domain}_{k}": v
            for k, v in {
                "latest_date": str(self.day) if self.day else None,
                "latest_scope": self.scope,
                "current_cents": self.current,
                "partial_cents": self.partial,
                "last_full_date": str(self.full_day) if self.full_day else None,
                "last_full_cents": self.full_value,
                "snapshot_version": self.version,
                "snapshot_cutoff": self.cutoff,
                "snapshot_stale": self.stale,
                "scope_note": self.note(domain),
            }.items()
        }

    def note(self, domain: str = "ar") -> str:
        subject = "应收" if domain == "ar" else "应付"
        if self.day is None:
            return f"没有{subject}快照，全司余额待核"
        if self.current is not None:
            return f"{self.day} 完整{subject}快照" + ("，早于查询日" if self.stale else "")
        scope = "局部" if self.scope == "partial" else "范围未知"
        info = f"{self.day} {subject}{scope}"
        if self.partial is not None:
            info += f" {Decimal(self.partial) / 100:,.2f} 元"
        info += "，全司余额待核"
        if self.full_day and self.full_value is not None:
            info += f"。最近完整 {self.full_day} {Decimal(self.full_value) / 100:,.2f} 元"
        return info


def balance_snapshot(
    session: Session,
    tenant: str,
    as_of: str | date | None,
    domain: Literal["ar", "ap"] = "ar",
    *,
    known_at: datetime | None = None,
) -> BalanceSnapshot:
    """完整批次才可汇总，历史截数通过版本簿回看。原始行由版本号关联 raw_documents。"""
    table = {"ar": "std_ar_snapshots", "ap": "std_ap_snapshots"}[domain]
    day = date.fromisoformat(str(as_of)[:10]) if as_of else None
    # 未经导入器的明确 SQL 样本按同日一批处理。迁移前 full 可能是系统默认值。
    versions = (
        session.execute(
            text(f"""
        WITH editions AS (
            SELECT source_system,snapshot_date,batch_id,cutoff_at,snapshot_scope,balance_cents
            FROM snapshot_editions
            WHERE tenant_id=:t AND domain=:domain
            UNION ALL
            SELECT s.source_system,s.snapshot_date,0,'-infinity'::timestamptz,
                CASE WHEN bool_or(s.legacy_scope) OR count(DISTINCT s.snapshot_scope)>1
                     THEN 'unknown' ELSE min(s.snapshot_scope) END,
                SUM(s.balance_cents)
            FROM {table} s
            WHERE s.tenant_id=:t AND (s.batch_id IS NULL OR s.legacy_scope)
              AND NOT (
                  s.legacy_scope AND EXISTS (
                      SELECT 1 FROM snapshot_editions e
                      WHERE e.tenant_id=s.tenant_id AND e.domain=:domain
                        AND e.snapshot_scope='full'
                        AND (CAST(:day AS date) IS NULL
                             OR e.snapshot_date<=CAST(:day AS date))
                        AND (CAST(:known AS timestamptz) IS NULL
                             OR e.cutoff_at<=CAST(:known AS timestamptz))
                        AND (e.snapshot_date,e.cutoff_at,e.batch_id) >
                            (s.snapshot_date,s.cutoff_at,COALESCE(s.batch_id,0))
                  )
              )
            GROUP BY s.source_system,s.snapshot_date
        ), ranked AS (
            SELECT *,row_number() OVER (
                PARTITION BY source_system,snapshot_scope='full'
                ORDER BY snapshot_date DESC,cutoff_at DESC,batch_id DESC) AS rn
            FROM editions
            WHERE (CAST(:day AS date) IS NULL OR snapshot_date<=CAST(:day AS date))
              AND (CAST(:known AS timestamptz) IS NULL OR cutoff_at<=CAST(:known AS timestamptz))
        )
        SELECT source_system,snapshot_date,batch_id,
               CASE WHEN isfinite(cutoff_at) THEN cutoff_at END AS cutoff,
               snapshot_scope,balance_cents
        FROM ranked WHERE rn=1
        ORDER BY snapshot_date DESC,cutoff_at DESC,batch_id DESC
    """),
            {"t": tenant, "domain": domain, "day": day, "known": known_at},
        )
        .mappings()
        .all()
    )
    if not versions:
        return BalanceSnapshot()
    latest: dict[str, Any] = {}
    full: dict[str, Any] = {}
    for row in versions:
        src = row["source_system"]
        latest.setdefault(src, row)
        if row["snapshot_scope"] == "full":
            full[src] = row
    top = versions[0]
    sd = top["snapshot_date"]
    complete = all(
        r["snapshot_scope"] == "full" and r["snapshot_date"] == sd for r in latest.values()
    )
    full_dates = {r["snapshot_date"] for r in full.values()}
    full_known = len(full) == len(latest) and len(full_dates) == 1
    full_day = next(iter(full_dates)) if full_known else None
    full_value = sum(int(r["balance_cents"]) for r in full.values()) if full_known else None
    scope = "full" if complete else ("unknown" if top["snapshot_scope"] != "partial" else "partial")
    return BalanceSnapshot(
        day=sd,
        scope=scope,
        current=full_value if complete else None,
        partial=None if complete else int(top["balance_cents"]),
        full_day=full_day,
        full_value=full_value,
        version=int(top["batch_id"]) or None,
        mixed=not complete and any(r["snapshot_date"] == sd for r in full.values()),
        cutoff=top["cutoff"].isoformat() if top["cutoff"] else None,
        stale=day is not None and sd < day,
    )


def effective_on(alias: str, day: str) -> str:
    """供已授权的分析入口拼接，参数仅接收代码内的固定 SQL 表别名和日期表达式。"""
    return (
        f"{alias}.snapshot_date <= {day} AND "
        f"({alias}.retired_on IS NULL OR {alias}.retired_on > {day})"
    )


def snapshot_filter(
    session: Session, domain: Literal["ar", "inventory"], alias: str, day: date
) -> str:
    """业务员保持原列白名单，失效日期由库内 RESTRICTIVE 策略执行。"""
    if session.scalar(text("SELECT current_user='smb_sales'")):
        session.execute(
            text("SELECT set_config(:k,:day,true)"),
            {"k": f"app.{domain}_snapshot_day", "day": str(day)},
        )
        return "TRUE"
    return f"({alias}.retired_on IS NULL OR {alias}.retired_on > CAST(:as_of AS date))"


# 局部包可增加逾期证据，只有下一份完整快照才能清除先前逾期。
# 同一客户同日覆盖时，旧证据仍在版本簿。旧数据和直接入库样本走有效行。
OVERDUE_CUSTOMERS_SQL = text("""
    WITH full_cut AS (
        SELECT DISTINCT ON (source_system) source_system,snapshot_date,cutoff_at,batch_id
        FROM snapshot_editions
        WHERE tenant_id=:t AND domain='ar' AND snapshot_scope='full'
          AND snapshot_date<=CAST(:as_of AS date)
        ORDER BY source_system,snapshot_date DESC,cutoff_at DESC,batch_id DESC
    ), relevant AS (
        SELECT e.members
        FROM snapshot_editions e LEFT JOIN full_cut f USING(source_system)
        WHERE e.tenant_id=:t AND e.domain='ar' AND e.snapshot_date<=CAST(:as_of AS date)
          AND (f.batch_id IS NULL OR (e.snapshot_date,e.cutoff_at,e.batch_id) >=
             (f.snapshot_date,f.cutoff_at,f.batch_id))
    )
    SELECT ar.customer_id FROM std_ar_snapshots ar
    WHERE ar.tenant_id=:t AND ar.snapshot_date<=CAST(:as_of AS date)
      AND (ar.retired_on IS NULL OR ar.retired_on>CAST(:as_of AS date))
      AND COALESCE(ar.overdue_1_30_cents,0) + COALESCE(ar.overdue_31_60_cents,0)
          + COALESCE(ar.overdue_61_plus_cents,0)>0
    UNION
    SELECT CAST(m->>'key' AS bigint)
    FROM relevant r CROSS JOIN LATERAL jsonb_array_elements(r.members) AS m
    WHERE CAST(m->>'overdue_cents' AS bigint)>0
""")


def overdue_customers(session: Session, tenant: str, as_of: date | str) -> set[int]:
    return {
        int(cid)
        for cid in session.execute(OVERDUE_CUSTOMERS_SQL, {"t": tenant, "as_of": as_of}).scalars()
        if cid is not None
    }


def inventory_rows_sql(session: Session, as_of: date, *, include_cost: bool = False) -> str:
    """截至指定日的有效仓品。保证查询只投影岗位可读列。SQL 需要绑定 :t 和 :as_of。"""
    lots, scope = session.execute(
        text("""
        SELECT has_column_privilege(current_user,'std_inventory_snapshots','expiry_lots','SELECT'),
               has_column_privilege(current_user,'std_inventory_snapshots','snapshot_scope','SELECT')
    """)
    ).one()
    visibility = snapshot_filter(session, "inventory", "s", as_of)
    lot_sql = "s.expiry_lots" if lots else "NULL::jsonb AS expiry_lots"
    scope_sql = (
        "CASE WHEN s.legacy_scope THEN 'unknown' ELSE s.snapshot_scope END AS snapshot_scope"
        if scope
        else "'unknown'::text AS snapshot_scope"
    )
    cost_sql = ", s.book_value_cents,s.unit_cost_cents,s.cost_source" if include_cost else ""
    return f"""
        SELECT DISTINCT ON (s.warehouse_id,s.product_id)
               s.tenant_id,s.warehouse_id,s.product_id,s.snapshot_id,s.snapshot_date,
               s.on_hand,s.allocated,s.available,s.expiry_date,{lot_sql},{scope_sql}{cost_sql}
        FROM std_inventory_snapshots s
        WHERE s.tenant_id=:t AND s.snapshot_date<=CAST(:as_of AS date)
          AND {visibility}
        ORDER BY s.warehouse_id,s.product_id,s.snapshot_date DESC,s.snapshot_id DESC
    """


def balance_quality(
    session: Session, tenant: str, as_of: date | str, domain: Literal["ar", "ap"]
) -> tuple[BalanceSnapshot, dict[str, Any]]:
    edition = balance_snapshot(session, tenant, as_of, domain)
    table, source, fields = {
        "ar": (
            "std_ar_snapshots",
            "aging_source",
            ("bucket_0_30", "bucket_31_60", "bucket_61_90", "bucket_91_plus", "bucket_unknown"),
        ),
        "ap": (
            "std_ap_snapshots",
            "maturity_source",
            ("overdue", "due_7d", "due_30d", "due_later", "due_unknown"),
        ),
    }[domain]
    present = " AND ".join(f"{k}_cents IS NOT NULL" for k in fields)
    row = (
        session.execute(
            text(f"""
        SELECT count(*) AS total,
               count(*) FILTER (WHERE {source}='erp_native' AND {present}) AS native
        FROM {table} s WHERE tenant_id=:t AND snapshot_date=:sd
          AND {effective_on("s", "CAST(:as_of AS date)")}
        """),
            {"t": tenant, "sd": edition.day, "as_of": as_of},
        )
        .mappings()
        .one()
    )
    return edition, dict(
        row, complete=edition.current is not None and row["native"] == row["total"] > 0
    )


def customer_ar(
    session: Session, tenant: str, ids: list[int], as_of: date
) -> dict[str, Any] | None:
    """逐门店取最近有效证据，局部、缺失不能冲掉其他门店的未结款。"""
    if not ids:
        return None
    pred = snapshot_filter(session, "ar", "a", as_of)
    row = (
        session.execute(
            text(f"""
        WITH active AS (
            SELECT DISTINCT ON (a.customer_id) a.snapshot_date,a.balance_cents
            FROM std_ar_snapshots a WHERE a.tenant_id=:t AND a.customer_id=ANY(:ids)
              AND a.snapshot_date<=:as_of AND {pred}
            ORDER BY a.customer_id,a.snapshot_date DESC,a.snapshot_id DESC
        )
        SELECT MAX(snapshot_date) AS snapshot_date, SUM(balance_cents) AS bal
        FROM active HAVING COUNT(*)>0
        """),
            {"t": tenant, "ids": ids, "as_of": as_of},
        )
        .mappings()
        .first()
    )
    return dict(row) if row is not None else None
