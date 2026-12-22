"""以本次导入或回放的租户为界解析客户。单据有编码时绝不按名称回退。"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session


def normalize_code(value: object) -> str:
    return "" if value is None else str(value).strip()


@dataclass(frozen=True)
class CustomerMatch:
    customer_id: int | None
    source: str
    name: str
    code: str
    candidates: tuple[str, ...] = ()

    def detail(self) -> str:
        ids = "、".join(self.candidates) or "无"
        return f"客户未建档或有歧义 {self.name}（{self.source}/{self.code or '缺码'}），候选 {ids}"


class CustomerDirectory:
    """主档写完后按需建立订单和回放共享的索引，每个租户每次处理只读取一次。"""

    def __init__(self, session: Session, tenant: str):
        self.session = session
        self.tenant = tenant
        self._loaded = False
        self._by_code: dict[tuple[str, str], set[int]] = defaultdict(set)
        self._by_name: dict[str, set[int]] = defaultdict(set)
        self._label: dict[int, str] = {}
        self._source: dict[int, str] = {}
        self._trusted: set[int] = set()

    def _load(self) -> None:
        aliases: dict[str, set[str]] = defaultdict(set)
        for k, a in self.session.execute(
            text("""
            SELECT entity_key,alias_text FROM ont_entity_aliases
            WHERE tenant_id=:t AND entity_type='customer'
              AND scope='company' AND status='confirmed'
        """),
            {"t": self.tenant},
        ):
            aliases[k].add(a)
        customers = self.session.execute(
            text("""
            SELECT customer_id,source_system,external_code,name,aliases,
                   key_quality,natural_key,canonical_key
            FROM v_canonical_customers WHERE tenant_id=:t
        """),
            {"t": self.tenant},
        )
        for cid, src, external, name, other, quality, natural, canonical in customers:
            code = normalize_code(external)
            self._source[cid] = src
            self._label[cid] = f"{src}/{code or '缺码'}#{cid}"
            if code:
                self._by_code[(src, code)].add(cid)
                if quality == "external_code":
                    self._trusted.add(cid)
            names = {name, *(other or ()), *aliases.get(natural, ()), *aliases.get(canonical, ())}
            # 老批次可能只保留带编码的展示名，没有将原名写入 aliases。
            for suffix in (f"（{code}）", f" ({code})"):
                if code and name.endswith(suffix):
                    names.add(name.removesuffix(suffix))
            for n in names:
                if n and n.strip():
                    self._by_name[n.strip()].add(cid)
        self._loaded = True

    def resolve(self, source: str, name: str, code: Any = None) -> CustomerMatch:
        if not self._loaded:
            self._load()
        name = name.strip()
        external = normalize_code(code)
        names = self._by_name.get(name, set())
        # 旧包按同来源唯一名称解析，找不到时仅允许全租户也唯一的历史映射。
        local = {i for i in names if self._source[i] == source}
        by_name = local or names
        hits = self._by_code.get((source, external), set()) if external else by_name
        if len(hits) == 1:
            cid = next(iter(hits))
            if not external or (cid in self._trusted and (not by_name or cid in by_name)):
                return CustomerMatch(cid, source, name, external)
        candidates = tuple(self._label[i] for i in sorted(hits | by_name))
        return CustomerMatch(None, source, name, external, candidates)


def _resolve_customer_for_doc(
    directory: CustomerDirectory, source_system: str, row: dict[str, Any], *, delivery: bool = False
) -> CustomerMatch:
    prefix = "delivery_store" if delivery else "customer"
    return directory.resolve(
        source_system, str(row.get(prefix + "_name") or ""), row.get(prefix + "_code")
    )


def has_delivery_customer(row: dict[str, Any]) -> bool:
    return bool(
        normalize_code(row.get("delivery_store_code"))
        or str(row.get("delivery_store_name") or "").strip()
    )
