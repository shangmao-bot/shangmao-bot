"""整包事务内登记快照版本。每批保留主体和分值，具体分档、效期按批次查原始行。"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from shangmao.ingest.standard_package import StandardPackage, snapshot_page_complete

_TABLES = {
    "ar": "std_ar_snapshots",
    "ap": "std_ap_snapshots",
    "inventory": "std_inventory_snapshots",
}


class InvalidSnapshot(ValueError):
    """单日内成员重复或范围不一致，必须整批退回。"""


class SnapshotEditions:
    def __init__(self, session: Session, pkg: StandardPackage, batch: int):
        self.session = session
        self.tenant = pkg.tenant_id
        self.source = pkg.source_system or "default"
        self.cutoff = pkg.data_cutoff_at
        self.batch = batch
        self.groups: dict[tuple[str, str], dict[str, int | None]] = {}
        self.overdue: dict[tuple[str, str], int] = {}
        self.scopes: dict[tuple[str, str], str] = {}
        self.incomplete = {
            (
                str(c.get("domain", "")).removesuffix("_snapshots"),
                str(c.get("business_date", ""))[:10],
            )
            for c in pkg.coverage
            if c.get("status") != "complete"
        }
        if any(pkg.tables.get(f"{k}_snapshots") for k in _TABLES):
            # 同租户串行发布批次，旧截数补录不得使新版本倒退。
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:k,0))"),
                {"k": f"snapshot-editions:{self.tenant}"},
            )

    def add(self, domain: str, day: str, row: dict[str, Any], key: str, balance: int | None) -> str:
        group = (domain, day)
        scope = str(row.get("snapshot_scope") or "").strip().lower() or "unknown"
        if scope not in {"unknown", "partial", "full"}:
            raise InvalidSnapshot(f"{domain}_snapshots.snapshot_scope 非法")
        if group in self.scopes and self.scopes[group] != scope:
            raise InvalidSnapshot(
                f"{domain}_snapshots 在同一快照日 {day} 混用了 full 与 partial 或未知范围"
            )
        self.scopes[group] = scope
        members = self.groups.setdefault(group, {})
        if key in members:
            raise InvalidSnapshot(f"{domain}_snapshots 在同一快照日 {day} 存在重复主体 {key}")
        members[key] = balance
        if not snapshot_page_complete(row):
            self.incomplete.add(group)
        return scope

    def publish(self) -> None:
        params = {"t": self.tenant, "src": self.source, "b": self.batch, "cut": self.cutoff}
        for (domain, day), members in self.groups.items():
            scope = self.scopes[(domain, day)]
            if (domain, day) in self.incomplete or (domain, "") in self.incomplete:
                scope = "unknown"
            table = _TABLES[domain]
            args = {**params, "domain": domain, "day": day, "scope": scope}
            # 冲突行按时间保留新版本。历史补录仍完整登记在版本表和 raw_documents。
            if scope != self.scopes[(domain, day)]:
                self.session.execute(
                    text(f"""
                    UPDATE {table} SET snapshot_scope=:scope
                    WHERE tenant_id=:t AND snapshot_date=:day AND batch_id=:b
                """),
                    args,
                )
            self.session.execute(
                text("""
                INSERT INTO snapshot_editions(tenant_id,domain,source_system,snapshot_date,
                    batch_id,cutoff_at,snapshot_scope,member_count,balance_cents,members)
                VALUES(:t,:domain,:src,:day,:b,:cut,:scope,:n,:total,CAST(:rows AS jsonb))
            """),
                {
                    **args,
                    "n": len(members),
                    "total": None
                    if domain == "inventory"
                    else sum(v or 0 for v in members.values()),
                    "rows": json.dumps(
                        [
                            {
                                "key": k,
                                "balance_cents": v,
                                **(
                                    {"overdue_cents": self.overdue.get((day, k))}
                                    if domain == "ar"
                                    else {}
                                ),
                            }
                            for k, v in sorted(members.items())
                        ]
                    ),
                },
            )
        for domain in sorted({d for d, _ in self.groups}):
            table = _TABLES[domain]
            # 失效日为下一次明确全量的业务日。回看更早日期时旧行仍可见。
            # 0044 升级前未记录来源的 legacy_scope 行，遇任一明确全量版本即按该日退场；
            # 非 legacy 行严格按 source_system 隔离，互不淘汰。
            self.session.execute(
                text(f"""
                WITH bounds AS (
                    SELECT s.snapshot_id,(
                        SELECT e.snapshot_date FROM snapshot_editions e
                        WHERE e.tenant_id=s.tenant_id AND e.domain=:domain
                          AND (e.source_system=s.source_system OR s.legacy_scope)
                          AND e.snapshot_scope='full'
                          AND (e.snapshot_date,e.cutoff_at,e.batch_id) >
                              (s.snapshot_date,s.cutoff_at,COALESCE(s.batch_id,0))
                        ORDER BY e.snapshot_date,e.cutoff_at,e.batch_id LIMIT 1
                    ) AS stop
                    FROM {table} s
                    WHERE s.tenant_id=:t AND (s.source_system=:src OR s.legacy_scope)
                )
                UPDATE {table} s SET retired_on=bounds.stop FROM bounds
                WHERE s.snapshot_id=bounds.snapshot_id AND s.retired_on IS DISTINCT FROM bounds.stop
            """),
                {**params, "domain": domain},
            )
