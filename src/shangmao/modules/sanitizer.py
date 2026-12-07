"""WO-47 本地 Fail-Closed 隐私脱敏守门员（PromptSanitizer）。

闭环 09 号方案 V0.2 §四 + Opus 5.5 R1 P0-2 / P2-3 / P2-8：
1. 无循环导入：ViewerContext 仅在 TYPE_CHECKING 下引用，可作为任意入口首导模块；
2. 输入先转义用户伪造占位符（⟦→〔、⟧→〕）并执行 Unicode NFKC 归一化；
3. 在调用者自己的 rls_session 内动态匹配当前租户已知实体字典（客户全名/核心简称/编码/别名、
   本体别名表 ont_entity_aliases、商品名/条码、仓库名、维度节点名/编码、线路名、
   单据号 doc_no、供应商/往来方名与编码、业务员 ID 与 raw_documents 真实业务员姓名），
   两端去空白/全角空格后比对，不设行数截断盲区；
4. 计算全部命中区间并合并重叠区间后整体替换，杜绝两实体交叠时外泄残片；
5. 叠加容忍空格/连字符的正则拦截身份证、银行卡、手机、座机、邮箱、单号、多种金额变体
   （千分位/亿/万/千/w/k/中文数字金额/进价成本上下文数字）与 5 位以上长数字；
6. 任何字典查询异常经 begin_nested 保存点回滚并抛 SanitizerLoadError（Fail-Closed），
   绝不放行调用外部大模型，且不污染外层事务；
7. 占位符仅在本地安全还原单实体非 PII 展示名（合并重叠块、PII、单号与金额永不还原）。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from shangmao.auth.viewer import ViewerContext


class SanitizerLoadError(RuntimeError):
    """本地实体字典加载失败（Fail-Closed：调用方必须禁止请求外部 LLM，退回本地模式）。"""


_ENTITY_PREFIX: dict[str, str] = {
    "customer": "C",
    "product": "P",
    "supplier": "S",
    "dimension": "D",
    "warehouse": "W",
    "rep": "U",
    "doc": "DOC",
}

# ── 正则脱敏规则（在 NFKC + 去零宽字符后执行，容忍空格/连字符/斜杠/破折号/千分位）──
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_ID_CARD_RE = re.compile(r"(?<!\d)\d{6}[\s\-—–/]?\d{8}[\s\-—–/]?\d{3}[\dXx](?!\d)")
_BANK_RE = re.compile(r"(?<!\d)(?:\d[\s\-—–/]?){15,18}\d(?!\d)")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[\s.\-—–/]?)?1[3-9]\d(?:[\s.\-—–/]?\d){8}(?!\d)")
_LANDLINE_RE = re.compile(r"(?<!\d)0\d{2,3}[\s\-—–/]?\d{3,4}[\s\-—–/]?\d{4}(?!\d)")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_DOC_NO_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]{1,6}[-_](?=(?:[A-Za-z0-9_-]*\d){3})[A-Za-z0-9_-]{3,}(?![A-Za-z0-9])"
)
_MONEY_PREFIX_RE = re.compile(
    r"(?:¥|￥|RMB\s*|人民币\s*)\d+(?:,\d{3})*(?:\.\d+)?"
    r"(?:\s*(?:亿元|万元|千元|百元|元|块钱|块|亿|万|千|w|k))?",
    re.IGNORECASE,
)
_MONEY_SUFFIX_RE = re.compile(
    r"(?<!\d)\d+(?:,\d{3})*(?:\.\d+)?\s*(?:亿元|万元|千元|百元|元|块钱|块|亿|万|千|w|k)(?![A-Za-z])",
    re.IGNORECASE,
)
_MONEY_CN_RE = re.compile(
    r"[一二三四五六七八九十百千万两零]+(?:点[零一二三四五六七八九]+)?"
    r"\s*(?:亿元|万元|千元|百元|元|块钱|块|亿|万)"
)
# 带业务上下文词的金额/成本数字：保留前缀词（如"进价是 "）仅掩码数值部分
_MONEY_CONTEXT_RE = re.compile(
    r"((?:进价|成本价|成本|单价|售价|报价|底价|毛利|利润|余额|欠款|回款|应收)"
    r"\s*(?:[:：]|是|为|大概|大约|约|在)?\s*)"
    r"(\d+(?:,\d{3})*(?:\.\d+)?)"
)
_COMMA_NUM_RE = re.compile(r"(?<!\d)\d{1,3}(?:,\d{3})+(?:\.\d+)?(?!\d)")
_LONG_NUM_RE = re.compile(r"(?<!\d)\d{5,}(?:\.\d+)?(?!\d)")

# (prefix, pattern, keep_group_1)
_REGEX_RULES: tuple[tuple[str, re.Pattern[str], bool], ...] = (
    ("ID", _ID_CARD_RE, False),
    ("ACCT", _BANK_RE, False),
    ("TEL", _PHONE_RE, False),
    ("TEL", _LANDLINE_RE, False),
    ("MAIL", _EMAIL_RE, False),
    ("DOC", _DOC_NO_RE, False),
    ("AMT", _MONEY_PREFIX_RE, False),
    ("AMT", _MONEY_SUFFIX_RE, False),
    ("AMT", _MONEY_CN_RE, False),
    ("AMT", _MONEY_CONTEXT_RE, True),
    ("AMT", _COMMA_NUM_RE, False),
    ("NUM", _LONG_NUM_RE, False),
)

# 仅允许在本地标题/副标题还原的单实体非 PII 展示前缀（重叠合并块 E、单号 DOC、PII 与金额绝不还原）
_RESTORABLE_PREFIXES: frozenset[str] = frozenset({"C", "P", "S", "D", "W", "U"})
_PLACEHOLDER_RE = re.compile(r"⟦([A-Z]+)(\d+)⟧")
_WS_RE = re.compile(r"[\s\u3000]+")

# 客户核心简称去后缀规则（用于把"北京华联综合超市股份有限公司"推导出"北京华联"参与匹配）
_CORP_SUFFIX_SQL = (
    r"((?:（[^）]*）|\([^)]*\)|股份有限公司|有限责任公司|有限公司|"
    r"综合超市|连锁超市|生活超市|购物中心|商贸公司|贸易公司|批发部|"
    r"便利店|超市|商贸|总店|分店|门店|商店)+)$"
)

# 模块级 SQL（支持测试直接注入故障，真实覆盖 production except SQLAlchemyError 路径）
_ENTITY_LOOKUP_SQL = text(
    f"""
    WITH raw_terms AS (
        SELECT 'customer' AS kind, TRIM(name) AS term
        FROM std_customers
        WHERE tenant_id = :t AND name IS NOT NULL
        UNION ALL
        SELECT 'customer' AS kind,
               regexp_replace(TRIM(name), '{_CORP_SUFFIX_SQL}', '', 'g') AS term
        FROM std_customers
        WHERE tenant_id = :t AND name IS NOT NULL
        UNION ALL
        SELECT 'customer' AS kind, TRIM(external_code) AS term
        FROM std_customers
        WHERE tenant_id = :t AND external_code IS NOT NULL AND char_length(TRIM(external_code)) >= 3
        UNION ALL
        SELECT 'customer' AS kind, TRIM(al) AS term
        FROM std_customers c, LATERAL unnest(c.aliases) AS al
        WHERE c.tenant_id = :t
        UNION ALL
        SELECT CASE entity_type
                 WHEN 'customer' THEN 'customer'
                 WHEN 'product' THEN 'product'
                 WHEN 'pack' THEN 'product'
                 WHEN 'warehouse' THEN 'warehouse'
                 WHEN 'party' THEN 'supplier'
                 ELSE 'dimension'
               END AS kind,
               TRIM(alias_text) AS term
        FROM ont_entity_aliases
        WHERE tenant_id = :t AND status <> 'rejected' AND alias_text IS NOT NULL
        UNION ALL
        SELECT 'product' AS kind, TRIM(name) AS term
        FROM std_products
        WHERE tenant_id = :t AND name IS NOT NULL
        UNION ALL
        SELECT 'product' AS kind, TRIM(sku) AS term
        FROM std_products
        WHERE tenant_id = :t AND sku IS NOT NULL AND char_length(TRIM(sku)) >= 3
        UNION ALL
        SELECT 'warehouse' AS kind, TRIM(name) AS term
        FROM std_warehouses
        WHERE tenant_id = :t AND name IS NOT NULL
        UNION ALL
        SELECT 'dimension' AS kind, TRIM(name) AS term
        FROM ont_dimension_nodes
        WHERE tenant_id = :t AND name IS NOT NULL
        UNION ALL
        SELECT 'dimension' AS kind, TRIM(code) AS term
        FROM ont_dimension_nodes
        WHERE tenant_id = :t AND code IS NOT NULL AND char_length(TRIM(code)) >= 3
        UNION ALL
        SELECT 'dimension' AS kind, TRIM(route_name) AS term
        FROM std_sales_orders
        WHERE tenant_id = :t AND route_name IS NOT NULL
        UNION ALL
        SELECT 'doc' AS kind, TRIM(doc_no) AS term
        FROM std_sales_orders
        WHERE tenant_id = :t AND doc_no IS NOT NULL AND char_length(TRIM(doc_no)) >= 3
        UNION ALL
        SELECT 'doc' AS kind, TRIM(doc_no) AS term
        FROM std_returns
        WHERE tenant_id = :t AND doc_no IS NOT NULL AND char_length(TRIM(doc_no)) >= 3
        UNION ALL
        SELECT 'rep' AS kind, TRIM(rep_user_id) AS term
        FROM std_assignments
        WHERE tenant_id = :t AND rep_user_id IS NOT NULL
        UNION ALL
        SELECT 'supplier' AS kind, TRIM(name) AS term
        FROM ont_parties
        WHERE tenant_id = :t AND name IS NOT NULL
        UNION ALL
        SELECT 'supplier' AS kind, TRIM(party_code) AS term
        FROM ont_parties
        WHERE tenant_id = :t AND party_code IS NOT NULL AND char_length(TRIM(party_code)) >= 3
    ),
    normalized AS (
        SELECT DISTINCT
               kind,
               term,
               lower(regexp_replace(normalize(term, NFKC), '[[:space:]　]+', '', 'g')) AS norm_term
        FROM raw_terms
        WHERE term IS NOT NULL AND term <> ''
    )
    SELECT kind, term
    FROM normalized
    WHERE char_length(norm_term) >= 2
      AND position(norm_term IN :hl) > 0
    ORDER BY char_length(norm_term) DESC, kind ASC, term ASC
    """
)


# 仅 smb_staff 可读的脱敏词源（std_purchase_orders / raw_documents 对 smb_sales 无 SELECT 权限）
_STAFF_EXTRA_LOOKUP_SQL = text(
    """
    WITH raw_staff_terms AS (
        SELECT 'doc' AS kind, TRIM(doc_no) AS term
        FROM std_purchase_orders
        WHERE tenant_id = :t AND doc_no IS NOT NULL AND char_length(TRIM(doc_no)) >= 3
        UNION ALL
        SELECT 'supplier' AS kind, TRIM(supplier_name) AS term
        FROM std_purchase_orders
        WHERE tenant_id = :t AND supplier_name IS NOT NULL
        UNION ALL
        SELECT DISTINCT 'rep' AS kind, TRIM(v.val) AS term
        FROM raw_documents rd
        CROSS JOIN LATERAL (
            VALUES
                (rd.payload->>'业务员'),
                (rd.payload->>'salesperson'),
                (rd.payload->>'经手人'),
                (rd.payload->>'staff1Name'),
                (rd.payload->>'开单人'),
                (rd.payload->>'制单人'),
                (rd.payload->>'salesman_ref'),
                (rd.payload->>'creator_ref')
        ) AS v(val)
        WHERE rd.tenant_id = :t
          AND rd.doc_type = 'sales_orders'
          AND NULLIF(TRIM(v.val), '') IS NOT NULL
    ),
    normalized AS (
        SELECT DISTINCT
               kind,
               term,
               lower(regexp_replace(normalize(term, NFKC), '[[:space:]　]+', '', 'g')) AS norm_term
        FROM raw_staff_terms
        WHERE term IS NOT NULL AND term <> ''
    )
    SELECT kind, term
    FROM normalized
    WHERE char_length(norm_term) >= 2
      AND position(norm_term IN :hl) > 0
    ORDER BY char_length(norm_term) DESC, kind ASC, term ASC
    """
)


_STAFF_ACTORS_LOOKUP_SQL = text(
    """
    WITH raw_actors AS (
        SELECT 'rep' AS kind, TRIM(salesman_ref) AS term
        FROM std_sales_order_actors
        WHERE tenant_id = :t AND salesman_ref <> ''
        UNION ALL
        SELECT 'rep' AS kind, TRIM(creator_ref) AS term
        FROM std_sales_order_actors
        WHERE tenant_id = :t AND creator_ref <> ''
    ),
    normalized AS (
        SELECT DISTINCT
               kind,
               term,
               lower(regexp_replace(normalize(term, NFKC), '[[:space:]　]+', '', 'g')) AS norm_term
        FROM raw_actors
        WHERE term IS NOT NULL AND term <> ''
    )
    SELECT kind, term
    FROM normalized
    WHERE char_length(norm_term) >= 2
      AND position(norm_term IN :hl) > 0
    ORDER BY char_length(norm_term) DESC, term ASC
    """
)


def _normalize_input(raw: str) -> str:
    """NFKC 归一化 + 去零宽字符 + 转义用户伪造占位符，避免与内部脱敏占位符冲突。"""
    cleaned = _ZERO_WIDTH_RE.sub("", raw or "")
    nfkc = unicodedata.normalize("NFKC", cleaned)
    return nfkc.replace("⟦", "〔").replace("⟧", "〕")


def _compact_for_lookup(text_value: str) -> str:
    """去全角/半角空白并转小写，用于与数据库归一化实体比对。"""
    return _WS_RE.sub("", text_value).lower()


def _space_tolerant_pattern(term: str) -> re.Pattern[str] | None:
    compact = _WS_RE.sub("", unicodedata.normalize("NFKC", term))
    if len(compact) < 2:
        return None
    body = r"[\s\u3000]*".join(re.escape(ch) for ch in compact)
    return re.compile(body, re.IGNORECASE)


@dataclass
class SanitizationResult:
    """一次本地脱敏的完整结果与本地还原映射表。"""

    redacted_text: str
    entities_masked: int = 0
    patterns_masked: int = 0
    placeholder_to_value: dict[str, str] = field(default_factory=dict)

    def restore_safe_display(self, text_value: str) -> str:
        """仅在本地将单实体非 PII 占位符还原为可读名称；合并块/单号/手机号/金额永不还原。"""
        if not text_value or not self.placeholder_to_value:
            return text_value

        def _rep(match: re.Match[str]) -> str:
            token = match.group(0)
            prefix = match.group(1)
            if prefix not in _RESTORABLE_PREFIXES:
                return token
            return self.placeholder_to_value.get(token, token)

        return _PLACEHOLDER_RE.sub(_rep, text_value)


def _query_matching_entities(
    session: Session,
    viewer: ViewerContext,
    haystack: str,
) -> list[tuple[str, str]]:
    """在调用者 rls_session 内检索所有出现在输入文本中的租户实体（无截断盲区）。"""
    compact_hay = _compact_for_lookup(haystack)
    if len(compact_hay) < 2:
        return []
    try:
        with session.begin_nested():
            rows = list(
                session.execute(
                    _ENTITY_LOOKUP_SQL,
                    {"t": viewer.tenant_id, "hl": compact_hay},
                ).all()
            )
            # std_purchase_orders / raw_documents / std_sales_order_actors 仅对 smb_staff 开放
            if viewer.role != "sales":
                rows.extend(
                    session.execute(
                        _STAFF_EXTRA_LOOKUP_SQL,
                        {"t": viewer.tenant_id, "hl": compact_hay},
                    ).all()
                )
                has_actors = bool(
                    session.scalar(
                        text("SELECT to_regclass('public.std_sales_order_actors') IS NOT NULL")
                    )
                )
                if has_actors:
                    rows.extend(
                        session.execute(
                            _STAFF_ACTORS_LOOKUP_SQL,
                            {"t": viewer.tenant_id, "hl": compact_hay},
                        ).all()
                    )
    except SQLAlchemyError as exc:
        raise SanitizerLoadError(
            f"本地实体脱敏字典加载失败，已阻断外部大模型调用：{type(exc).__name__}"
        ) from exc
    seen: set[tuple[str, str]] = set()
    deduped: list[tuple[str, str]] = []
    for r in rows:
        if r[1]:
            pair = (str(r[0]), str(r[1]))
            if pair not in seen:
                seen.add(pair)
                deduped.append(pair)
    deduped.sort(key=lambda item: (-len(_compact_for_lookup(item[1])), item[0], item[1]))
    return deduped


def _replace_entities_merged(
    text_value: str,
    compiled_entities: list[tuple[str, str, str, re.Pattern[str]]],
    counters: dict[str, int],
    term_to_token: dict[str, str],
    token_to_term: dict[str, str],
) -> tuple[str, int]:
    """查找全部实体命中区间并合并重叠区间后整体替换，杜绝交叠残片外泄。"""
    if not text_value or not compiled_entities:
        return text_value, 0

    spans: list[tuple[int, int, str, str, str]] = []
    for norm_key, kind, term, pat in compiled_entities:
        for m in pat.finditer(text_value):
            if m.end() > m.start():
                spans.append((m.start(), m.end(), norm_key, kind, term))
    if not spans:
        return text_value, 0

    spans.sort(key=lambda item: (item[0], -(item[1] - item[0])))

    merged: list[tuple[int, int, str, str, str, bool]] = []
    for st, ed, nk, kd, tm in spans:
        if not merged or st >= merged[-1][1]:
            merged.append((st, ed, nk, kd, tm, False))
            continue
        p_st, p_ed, p_nk, _p_kd, _p_tm, _p_multi = merged[-1]
        if ed <= p_ed:
            # 完全被前一个更长区间覆盖，保持原主实体不变
            continue
        # 真正部分重叠（例如 "华润利民" 与 "利民超市总店"）：合并为一个不可还原整体，绝不漏残片
        merged[-1] = (p_st, ed, f"{p_nk}+{nk}", "merged", text_value[p_st:ed], True)

    out_parts: list[str] = []
    cursor = 0
    count = 0
    for st, ed, nk, kd, tm, is_multi in merged:
        out_parts.append(text_value[cursor:st])
        if is_multi:
            idx = counters.get("E", 0) + 1
            counters["E"] = idx
            tok = f"⟦E{idx}⟧"
        else:
            tok = term_to_token.get(nk, "")
            if not tok:
                prefix = _ENTITY_PREFIX.get(kd, "E")
                idx = counters.get(prefix, 0) + 1
                counters[prefix] = idx
                tok = f"⟦{prefix}{idx}⟧"
                term_to_token[nk] = tok
                token_to_term[tok] = tm
        out_parts.append(tok)
        cursor = ed
        count += 1
    out_parts.append(text_value[cursor:])
    return "".join(out_parts), count


def _apply_regex_skipping_placeholders(
    text_value: str,
    prefix: str,
    pat: re.Pattern[str],
    keep_group_1: bool,
    counters: dict[str, int],
    token_to_term: dict[str, str],
) -> tuple[str, int]:
    """在保护已有 ⟦...⟧ 占位符的前提下执行正则脱敏。"""
    if not text_value:
        return text_value, 0
    protected = [(m.start(), m.end()) for m in _PLACEHOLDER_RE.finditer(text_value)]

    def _overlaps_placeholder(s: int, e: int) -> bool:
        return any(s < pe and e > ps for ps, pe in protected)

    count = 0

    def _sub(m: re.Match[str]) -> str:
        nonlocal count
        if _overlaps_placeholder(m.start(), m.end()):
            return m.group(0)
        count += 1
        idx = counters.get(prefix, 0) + 1
        counters[prefix] = idx
        tok = f"⟦{prefix}{idx}⟧"
        if keep_group_1:
            token_to_term[tok] = m.group(2)
            return f"{m.group(1)}{tok}"
        token_to_term[tok] = m.group(0)
        return tok

    return pat.sub(_sub, text_value), count


def sanitize_prompt_texts(
    session: Session,
    viewer: ViewerContext,
    texts: list[str],
) -> tuple[list[str], SanitizationResult]:
    """对一组待发往大模型（或落库）的自由文本做统一区间合并实体脱敏与 PII/金额掩码。

    Fail-Closed：字典加载失败直接抛 SanitizerLoadError，调用方不得放行请求 LLM。
    """
    normalized_inputs = [_normalize_input(t) for t in texts]
    joined = "\n".join(t for t in normalized_inputs if t)
    matched = _query_matching_entities(session, viewer, joined)

    # 去重并编译空格容忍正则（长度降序）
    seen_norm: set[str] = set()
    compiled_entities: list[tuple[str, str, str, re.Pattern[str]]] = []
    for kind, term in matched:
        norm_key = _compact_for_lookup(term)
        if len(norm_key) < 2 or norm_key in seen_norm:
            continue
        pat = _space_tolerant_pattern(term)
        if pat is None:
            continue
        seen_norm.add(norm_key)
        compiled_entities.append((norm_key, kind, term, pat))

    counters: dict[str, int] = {}
    term_to_token: dict[str, str] = {}
    token_to_term: dict[str, str] = {}
    entities_masked = 0
    patterns_masked = 0
    redacted_list: list[str] = []

    for cur in normalized_inputs:
        cur, ent_cnt = _replace_entities_merged(
            cur, compiled_entities, counters, term_to_token, token_to_term
        )
        entities_masked += ent_cnt

        for prefix, pat, keep_g1 in _REGEX_RULES:
            if not cur:
                break
            cur, pat_cnt = _apply_regex_skipping_placeholders(
                cur, prefix, pat, keep_g1, counters, token_to_term
            )
            patterns_masked += pat_cnt

        redacted_list.append(cur)

    summary = SanitizationResult(
        redacted_text=redacted_list[0] if redacted_list else "",
        entities_masked=entities_masked,
        patterns_masked=patterns_masked,
        placeholder_to_value=token_to_term,
    )
    return redacted_list, summary


def sanitize_single_prompt(
    session: Session,
    viewer: ViewerContext,
    raw_prompt: str,
) -> SanitizationResult:
    """对单条自然语言提示词脱敏（用于持久化 source_prompt / change_note 前的二次防线）。"""
    if not raw_prompt or not raw_prompt.strip():
        return SanitizationResult(redacted_text="")
    _, summary = sanitize_prompt_texts(session, viewer, [raw_prompt])
    return summary
