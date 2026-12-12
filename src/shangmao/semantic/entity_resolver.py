"""口语实体消歧。

支持两级能力：
1. resolve_customer：兼容既有客户消歧契约（并纳入 ont_entity_aliases 中的客户/个人别名）；
2. resolve_entity：四类统一消歧（customer / product / pack / warehouse / party），
   精确命中 -> 别名命中 -> pg_trgm 相似度 -> 包含子串，
   多候选一律 AMBIGUOUS 强制反问，绝不瞎猜。
   包含子串层为纯字符串匹配，不依赖 trgm（--locale=C 下中文无 trigram 也能消歧）：
   完整店名出现在口述里优先认定；仅短别名包含或口述为店名前缀的松散命中，
   只在唯一候选时才认定，多候选并入 AMBIGUOUS 强制反问。
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.orm import Session

SIMILARITY_THRESHOLD = 0.25
AMBIGUITY_MARGIN = 0.15


@dataclass(frozen=True)
class Resolved:
    customer_id: int
    name: str
    via: str  # exact / alias / fuzzy / contains


@dataclass(frozen=True)
class Ambiguous:
    candidates: tuple[tuple[int, str, float], ...]  # (customer_id, name, score)

    def prompt_options(self) -> str:
        return "、".join(f"{i + 1}) {name}" for i, (_, name, _) in enumerate(self.candidates))


@dataclass(frozen=True)
class NotFound:
    spoken: str


@dataclass(frozen=True)
class ResolvedEntity:
    entity_type: str
    entity_key: str
    name: str
    via: str


@dataclass(frozen=True)
class AmbiguousEntity:
    candidates: tuple[tuple[str, str, str, float], ...]  # (entity_type, entity_key, name, score)

    def prompt_options(self) -> str:
        return "、".join(f"{i + 1}) {name}" for i, (_, _, name, _) in enumerate(self.candidates))


@dataclass(frozen=True)
class NotFoundEntity:
    spoken: str


def resolve_customer(
    session: Session, tenant: str, spoken_name: str
) -> Resolved | Ambiguous | NotFound:
    spoken = spoken_name.strip()
    if not spoken:
        return NotFound(spoken_name)

    exact = session.execute(
        text(
            "SELECT DISTINCT v.customer_id, v.name, (v.name = :s) AS is_exact_name"
            " FROM v_canonical_customers v"
            " WHERE v.tenant_id = :t"
            "   AND (v.name = :s OR :s = ANY(v.aliases)"
            "        OR EXISTS ("
            "            SELECT 1 FROM ont_entity_aliases a"
            "            WHERE a.tenant_id = :t AND a.entity_type = 'customer'"
            "              AND a.status = 'confirmed' AND a.alias_text = :s"
            "              AND (a.entity_key = v.natural_key OR a.entity_key = v.canonical_key)"
            "        ))"
            " LIMIT 3"
        ),
        {"t": tenant, "s": spoken},
    ).all()
    if len(exact) == 1:
        cid, name, is_exact = exact[0]
        return Resolved(int(cid), str(name), "exact" if is_exact else "alias")
    if len(exact) > 1:
        return Ambiguous(tuple((int(c), str(n), 1.0) for c, n, _ in exact))

    # 包含子串层：纯字符串匹配，不依赖 trgm，C locale 下中文同样可用。
    # 分两档：完整店名出现在口述里优先认定；短别名包含 / 口述为店名前缀
    # （前缀至少 2 字，防过短片段）属松散命中，只在唯一候选时才认定，
    # 多候选一律 AMBIGUOUS（如"江岸餐饮"同时命中总部短别名"江岸"与两家门店前缀）。
    contains = session.execute(
        text(
            """
WITH hits AS (
    SELECT DISTINCT v.customer_id, v.name, (position(v.name in :s) > 0) AS full_name_hit
    FROM v_canonical_customers v
    WHERE v.tenant_id = :t AND (
        position(v.name in :s) > 0
        OR EXISTS (SELECT 1 FROM unnest(v.aliases) AS a
                   WHERE length(a) >= 2 AND position(a in :s) > 0)
        OR EXISTS (SELECT 1 FROM ont_entity_aliases ea
                   WHERE ea.tenant_id = :t AND ea.entity_type = 'customer'
                     AND ea.status = 'confirmed' AND length(ea.alias_text) >= 2
                     AND position(ea.alias_text in :s) > 0
                     AND (ea.entity_key = v.natural_key
                          OR ea.entity_key = v.canonical_key))
        OR (char_length(:s) >= 2 AND position(:s in v.name) = 1)
    )
)
SELECT customer_id, name FROM hits
WHERE full_name_hit
   OR NOT EXISTS (SELECT 1 FROM hits loose WHERE loose.full_name_hit)
"""
        ),
        {"t": tenant, "s": spoken},
    ).all()
    if len(contains) == 1:
        cid, name = contains[0]
        return Resolved(int(cid), str(name), "contains")
    if len(contains) > 1:
        return Ambiguous(tuple((int(c), str(n), 0.99) for c, n in contains))

    fuzzy = session.execute(
        text(
            """
SELECT v.customer_id, v.name,
       GREATEST(
           similarity(v.name, :s),
           COALESCE((SELECT MAX(similarity(a, :s)) FROM unnest(v.aliases) AS a), 0),
           COALESCE((
               SELECT MAX(similarity(ea.alias_text, :s))
               FROM ont_entity_aliases ea
               WHERE ea.tenant_id = :t AND ea.entity_type = 'customer'
                 AND ea.status = 'confirmed'
                 AND (ea.entity_key = v.natural_key OR ea.entity_key = v.canonical_key)
           ), 0)
       ) AS score
FROM v_canonical_customers v
WHERE v.tenant_id = :t
  AND (
      v.name % :s
      OR EXISTS (SELECT 1 FROM unnest(v.aliases) AS a WHERE a % :s)
      OR EXISTS (
          SELECT 1 FROM ont_entity_aliases ea
          WHERE ea.tenant_id = :t AND ea.entity_type = 'customer'
            AND ea.status = 'confirmed' AND ea.alias_text % :s
            AND (ea.entity_key = v.natural_key OR ea.entity_key = v.canonical_key)
      )
  )
ORDER BY score DESC LIMIT 3
"""
        ),
        {"t": tenant, "s": spoken},
    ).all()
    if fuzzy:
        top = [(int(c), str(n), float(sc)) for c, n, sc in fuzzy]
        if top[0][2] >= SIMILARITY_THRESHOLD:
            close = [c for c in top if top[0][2] - c[2] < AMBIGUITY_MARGIN]
            if len(close) > 1:
                return Ambiguous(tuple(close[:3]))
            cid, name, _ = top[0]
            return Resolved(cid, name, "fuzzy")

    return NotFound(spoken_name)


def resolve_entity(
    session: Session,
    tenant: str,
    spoken_name: str,
    *,
    entity_types: tuple[str, ...] = ("customer", "product", "pack", "warehouse", "party"),
) -> ResolvedEntity | AmbiguousEntity | NotFoundEntity:
    """四类统一实体消歧（客户 / 商品及包装 / 仓库 / 厂家）。"""
    spoken = spoken_name.strip()
    if not spoken:
        return NotFoundEntity(spoken_name)

    types = list(entity_types)
    exact_rows = session.execute(
        text(
            """
            WITH candidates AS (
                SELECT 'customer'::text AS etype, v.canonical_key AS ekey, v.name AS ename
                FROM v_canonical_customers v
                WHERE v.tenant_id = :t AND (v.name = :s OR :s = ANY(v.aliases))
                UNION ALL
                SELECT 'product'::text, 'sku:' || p.sku, p.name
                FROM std_products p
                WHERE p.tenant_id = :t AND (p.name = :s OR p.sku = :s)
                UNION ALL
                SELECT 'warehouse'::text,
                       'wh:' || w.source_system || ':' || w.name, w.name
                FROM std_warehouses w
                WHERE w.tenant_id = :t AND w.name = :s
                UNION ALL
                SELECT 'party'::text, op.party_key, op.name
                FROM ont_parties op
                WHERE op.tenant_id = :t AND op.status = 'confirmed'
                  AND (op.name = :s OR op.party_code = :s)
                UNION ALL
                SELECT a.entity_type, a.entity_key,
                       COALESCE(
                           (SELECT p.name FROM std_products p
                            WHERE p.tenant_id = :t AND 'sku:' || p.sku = a.entity_key LIMIT 1),
                           (SELECT v.name FROM v_canonical_customers v
                            WHERE v.tenant_id = :t
                              AND (v.canonical_key = a.entity_key OR v.natural_key = a.entity_key)
                            LIMIT 1),
                           (SELECT op.name FROM ont_parties op
                            WHERE op.tenant_id = :t AND op.party_key = a.entity_key LIMIT 1),
                           a.alias_text
                       ) AS ename
                FROM ont_entity_aliases a
                WHERE a.tenant_id = :t AND a.status = 'confirmed' AND a.alias_text = :s
            )
            SELECT DISTINCT etype, ekey, ename FROM candidates
            WHERE etype = ANY(:types)
            ORDER BY etype, ekey
            LIMIT 5
            """
        ),
        {"t": tenant, "s": spoken, "types": types},
    ).all()
    if len(exact_rows) == 1:
        et, ek, en = exact_rows[0]
        return ResolvedEntity(str(et), str(ek), str(en), "exact_or_alias")
    if len(exact_rows) > 1:
        return AmbiguousEntity(
            tuple((str(et), str(ek), str(en), 1.0) for et, ek, en in exact_rows[:3])
        )

    fuzzy_rows = session.execute(
        text(
            """
            WITH pool AS (
                SELECT 'customer'::text AS etype, v.canonical_key AS ekey, v.name AS ename,
                       v.name AS match_txt
                FROM v_canonical_customers v WHERE v.tenant_id = :t
                UNION ALL
                SELECT 'product'::text, 'sku:' || p.sku, p.name, p.name
                FROM std_products p WHERE p.tenant_id = :t
                UNION ALL
                SELECT 'warehouse'::text, 'wh:' || w.source_system || ':' || w.name, w.name, w.name
                FROM std_warehouses w WHERE w.tenant_id = :t
                UNION ALL
                SELECT 'party'::text, op.party_key, op.name, op.name
                FROM ont_parties op WHERE op.tenant_id = :t AND op.status = 'confirmed'
                UNION ALL
                SELECT a.entity_type, a.entity_key, a.alias_text, a.alias_text
                FROM ont_entity_aliases a WHERE a.tenant_id = :t AND a.status = 'confirmed'
            )
            SELECT etype, ekey, ename, MAX(similarity(match_txt, :s)) AS score
            FROM pool
            WHERE etype = ANY(:types) AND match_txt % :s
            GROUP BY etype, ekey, ename
            ORDER BY score DESC
            LIMIT 3
            """
        ),
        {"t": tenant, "s": spoken, "types": types},
    ).all()
    if fuzzy_rows:
        top = [(str(et), str(ek), str(en), float(sc)) for et, ek, en, sc in fuzzy_rows]
        if top[0][3] >= SIMILARITY_THRESHOLD:
            close = [c for c in top if top[0][3] - c[3] < AMBIGUITY_MARGIN]
            if len(close) > 1:
                return AmbiguousEntity(tuple(close[:3]))
            return ResolvedEntity(top[0][0], top[0][1], top[0][2], "fuzzy")

    return NotFoundEntity(spoken_name)
