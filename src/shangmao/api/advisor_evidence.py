"""本轮工具投影的字段级数字证据注册表。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

EvidenceDomain = Literal["ledger_fact", "knowledge_reference", "derived_scenario", "hypothesis"]

_SIMPLE_PATH_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DECIMAL_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_MONEY_RE = re.compile(r"(-?\d[\d,]*(?:\.\d+)?)\s*(亿元|万元|元)")
_ENTITY_KEYS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("store", "store_name", ("store_key", "customer_id", "customer_name")),
    ("customer", "customer_name", ("customer_id", "store_key", "canonical_key")),
    ("product", "product_name", ("canonical_sku", "sku", "product_id")),
    ("region", "region_name", ("route_name", "region_key", "region_id")),
    ("sales_rep", "rep_name", ("sales_rep_name", "rep_id", "user_id")),
    ("warehouse", "warehouse_name", ("warehouse", "warehouse_id")),
    ("brand", "brand", ("brand_keyword",)),
    ("category", "base_category", ("category",)),
    ("unit", "unit_name", ("unit_key",)),
)
_FREQUENCY_LABELS = {
    "current": "当前频次",
    "biweekly": "双周配",
    "monthly": "低潜月配",
}
_NON_NUMERIC_KEYS = frozenset(
    {
        "id",
        "code",
        "date",
        "month",
        "year",
        "period",
        "sku",
        "barcode",
        "doc_no",
        "doc_ref",
        "order_no",
        "return_no",
        "external_code",
        "store_key",
        "canonical_key",
        "entity_key",
    }
)
_COUNT_KEY_RE = re.compile(
    r"(?:_count|_rows|_visits|_terminals|_stores|_orders|_docs|_items|_days|_units)$"
)

def _unit_for_key(key: str, value: Any) -> str:
    lowered = key.lower()
    if lowered in {"healthy_return_rate_range", "margin_reference_pct_points"}:
        return "percent"
    if lowered.endswith("_cents"):
        return "cents"
    if lowered.endswith(("_yuan", "_gross_profit")):
        return "yuan"
    if lowered.endswith(("_pct", "_pct_points")):
        return "percent"
    if lowered.endswith("_rate"):
        if isinstance(value, (int, float, Decimal, str)) and not isinstance(value, bool):
            try:
                if abs(Decimal(str(value).strip())) <= 1:
                    return "ratio"
            except InvalidOperation:
                pass
        return "percent"
    if lowered.endswith(("_ratio", "_ratio_range")):
        return "ratio"
    if lowered.endswith("_fraction"):
        return "fraction"
    if lowered.endswith("_rows"):
        return "row"
    if _COUNT_KEY_RE.search(lowered) or lowered in {"monthly_visits", "active_stores"}:
        return "count"
    if isinstance(value, int) and not isinstance(value, bool):
        return "count"
    return "number"


def _path_key(parent: str, key: str) -> str:
    if _SIMPLE_PATH_KEY_RE.fullmatch(key):
        return f"{parent}.{key}"
    escaped = key.replace("\\", "\\\\").replace("'", "\\'")
    return f"{parent}['{escaped}']"


def _money_value(text: str, key: str) -> Decimal | None:
    matches = list(_MONEY_RE.finditer(text))
    if matches:
        exact_yuan = next((m for m in matches if m.group(2) == "元"), matches[0])
        value = Decimal(exact_yuan.group(1).replace(",", ""))
        if exact_yuan.group(2) == "万元":
            value *= Decimal(10_000)
        elif exact_yuan.group(2) == "亿元":
            value *= Decimal(100_000_000)
        return value
    if _DECIMAL_RE.fullmatch(text.strip()):
        return Decimal(text.strip())
    return None


def _collect_row_names(row: Mapping[str, Any], *extra: str) -> tuple[str, ...]:
    candidates: list[str] = []

    def _push(txt: str) -> None:
        if len(txt) <= 1:
            return
        if txt.isdigit() and len(txt) < 6:
            return
        variants = [txt]
        stripped_corp = re.sub(r"(?:有限责任|有限)公司$", "", txt).strip()
        if len(stripped_corp) >= 4 and stripped_corp != txt:
            variants.append(stripped_corp)
            if stripped_corp.endswith("供应链管理") and len(stripped_corp) - 2 >= 4:
                sc_short = stripped_corp[:-2].strip()
                if sc_short not in variants:
                    variants.append(sc_short)
            cur = stripped_corp
            while True:
                nxt = re.sub(
                    r"(?:供应链管理|供应链|物流配送|物流|商贸|贸易|商号|配送|实业|商业|电子商务)$",
                    "",
                    cur,
                ).strip()
                if len(nxt) < 4 or nxt == cur:
                    break
                if nxt not in variants:
                    variants.append(nxt)
                cur = nxt
            if "供销" in stripped_corp:
                gx_idx = stripped_corp.find("供销")
                gx_prefix = stripped_corp[: gx_idx + 2].strip()
                if len(gx_prefix) >= 4 and gx_prefix not in variants:
                    variants.append(gx_prefix)
                after_gx = cur[cur.find("供销") + 2 :].strip() if "供销" in cur else ""
                if len(after_gx) >= 4 and after_gx not in variants:
                    variants.append(after_gx)
        stripped_spec = re.sub(
            r"(?:中国)?\s*\d+(?:\.\d+)?\s*(?:[mM][lL]|[lL]|[kK]?[gG]|克|毫升|升)"
            r"(?:\s*[*×xX]\s*\d+)*$",
            "",
            txt,
        ).strip()
        if len(stripped_spec) >= 6 and stripped_spec != txt:
            variants.append(stripped_spec)
        stripped_code = re.sub(r"^\d{3,6}(?=[\u4e00-\u9fffA-Za-z])", "", txt).strip()
        if len(stripped_code) >= 4 and stripped_code != txt:
            variants.append(stripped_code)
        stripped_wh = re.sub(r"(?:大理仓|总仓|分仓|中心仓|配送仓)$", "", txt).strip()
        if len(stripped_wh) >= 4 and stripped_wh != txt and stripped_wh not in variants:
            variants.append(stripped_wh)
        for geo_prefix in (
            "云南省",
            "云南",
            "大理州",
            "大理市",
            "洱源县",
            "祥云县",
            "宾川县",
            "弥渡县",
            "南涧县",
            "巍山县",
            "永平县",
            "云龙县",
            "剑川县",
            "鹤庆县",
            "南涧",
            "喜洲",
            "江尾",
            "大理",
            "丽江",
            "洱源",
            "祥云",
            "宾川",
            "弥渡",
            "巍山",
            "永平",
            "云龙",
            "剑川",
            "鹤庆",
            "凤仪",
            "上关",
            "长沙",
        ):
            for base_v in list(variants):
                rem_len = len(base_v) - len(geo_prefix)
                if base_v.startswith(geo_prefix) and (
                    rem_len >= 3
                    or (
                        rem_len == 2
                        and not base_v.endswith(
                            (
                                "超市",
                                "商店",
                                "商行",
                                "副食",
                                "百货",
                                "分仓",
                                "总仓",
                                "门店",
                                "客户",
                                "药房",
                                "便利",
                                "批发",
                            )
                        )
                    )
                ):
                    geo_stripped = base_v[len(geo_prefix) :].strip()
                    if geo_stripped not in variants:
                        variants.append(geo_stripped)
        for base_v in list(variants):
            if base_v.endswith(("生活超市", "综合超市", "百货超市")) and len(base_v) >= 6:
                short_mkt = f"{base_v[:-4]}超市"
                if short_mkt not in variants:
                    variants.append(short_mkt)
            no_mkt = re.sub(r"(?:生活超市|综合超市|百货超市|大卖场)$", "", base_v).strip()
            if len(no_mkt) >= 4 and no_mkt != base_v and no_mkt not in variants:
                variants.append(no_mkt)
        for quoted in re.findall(r"「([^」]{2,40})」", txt):
            q_clean = quoted.strip()
            if len(q_clean) >= 2 and q_clean not in variants:
                variants.append(q_clean)
        if ("(" in txt or "（" in txt) and "植物饮料" in txt:
            short_prod = txt.replace("植物饮料", "").strip()
            if len(short_prod) >= 6:
                variants.append(short_prod)
            if "凉茶植物饮料" in txt:
                shorter_prod = txt.replace("凉茶植物饮料", "").strip()
                if len(shorter_prod) >= 5 and shorter_prod not in variants:
                    variants.append(shorter_prod)
            for pv in list(variants):
                no_can = re.sub(r"铝罐(?=[)）])", "", pv)
                if no_can != pv and len(no_can) >= 5 and no_can not in variants:
                    variants.append(no_can)
            for pv in list(variants):
                if "(" in pv or "（" in pv:
                    unparen = re.sub(r"\s*[（(]([^）)]+)[）)]", r"\1", pv).strip()
                    spaced_unparen = re.sub(r"\s*[（(]([^）)]+)[）)]", r" \1", pv).strip()
                    for up in (unparen, spaced_unparen):
                        if len(up) >= 5 and up not in variants:
                            variants.append(up)
        if "中国" in txt and re.search(r"中国\s*\d+\s*(?:g|kg|ml|mL|L)\b", txt):
            short_cn = re.sub(r"中国(?=\s*\d+\s*(?:g|kg|ml|mL|L)\b)", "", txt).strip()
            if len(short_cn) >= 6:
                variants.append(short_cn)
                spaced_cn = re.sub(
                    r"(?<=[\u4e00-\u9fff])(?=\d+\s*(?:g|kg|ml|mL|L)\b)", " ", short_cn
                )
                if spaced_cn != short_cn:
                    variants.append(spaced_cn)
                paren_cn = re.sub(
                    r"(?<=[\u4e00-\u9fff])(\d+\s*(?:g|kg|ml|mL|L))$", r"(\1)", short_cn
                )
                if paren_cn != short_cn:
                    variants.append(paren_cn)
        if "双重薄荷牙膏" in txt:
            for base_txt in list(variants):
                if "双重薄荷牙膏" in base_txt:
                    v_short1 = base_txt.replace("双重薄荷", "").strip()
                    v_short2 = base_txt.replace("双重薄荷牙膏", "双重薄荷").strip()
                    for vs in (v_short1, v_short2):
                        if len(vs) >= 4 and vs not in variants:
                            variants.append(vs)
        expanded_variants = list(variants)
        for v in list(variants):
            if "*" in v:
                expanded_variants.append(v.replace("*", "×"))
            if "×" in v:
                expanded_variants.append(v.replace("×", "*"))
            swapped = re.sub(
                r"(\d+)\s*[*×]\s*(\d+(?:\.\d+)?\s*(?:mL|ml|ML|L|g|kg|G|KG))",
                r"\2*\1",
                v,
            )
            if swapped != v:
                expanded_variants.append(swapped)
                expanded_variants.append(swapped.replace("*", "×"))
        for v in expanded_variants:
            candidates.append(v)
            if "(" in v or ")" in v:
                candidates.append(v.replace("(", "（").replace(")", "）"))
            if "（" in v or "）" in v:
                candidates.append(v.replace("（", "(").replace("）", ")"))

    for key in (
        "store_name",
        "customer_name",
        "product_name",
        "region_name",
        "route_name",
        "rep_name",
        "sales_rep_name",
        "warehouse_name",
        "unit_name",
        "doc_no",
        "order_no",
        "return_no",
        "name",
        "title",
    ):
        val = row.get(key)
        if val not in (None, ""):
            _push(str(val).strip())
    for item in extra:
        _push(str(item or "").strip())
    return tuple(dict.fromkeys(candidates))


def _entity_from_row(
    row: Mapping[str, Any], path: str = ""
) -> tuple[str, str, tuple[str, ...]]:
    if ".top_return_customers" in path:
        display_text = str(row.get("customer_name") or row.get("store_key") or "").strip()
        key_text = str(row.get("customer_id") or row.get("store_key") or display_text).strip()
        names = _collect_row_names(row, display_text, key_text)
        return "customer", key_text, names
    if ".store_returns" in path or ".top_return_stores" in path:
        display_text = str(row.get("store_name") or row.get("store_key") or "").strip()
        key_text = str(row.get("store_key") or display_text).strip()
        names = _collect_row_names(row, display_text, key_text)
        return "store", key_text, names
    role_hint = str(row.get("customer_role") or row.get("customer_type") or "").strip().lower()
    if role_hint == "sub_distributor" or (
        row.get("store_name") in (None, "") and row.get("customer_name") not in (None, "")
    ):
        display_text = str(
            row.get("customer_name") or row.get("name") or row.get("store_key") or ""
        ).strip()
        key_text = str(
            row.get("customer_id")
            or row.get("canonical_key")
            or row.get("store_key")
            or display_text
        ).strip()
        if display_text or key_text:
            return "customer", key_text, _collect_row_names(row, display_text, key_text)
    for dim, display_key, key_candidates in _ENTITY_KEYS:
        display = row.get(display_key)
        key = next((row.get(k) for k in key_candidates if row.get(k) not in (None, "")), None)
        if display in (None, "") and key in (None, ""):
            continue
        display_text = str(display if display not in (None, "") else key).strip()
        key_text = str(key if key not in (None, "") else display).strip()
        names = _collect_row_names(row, display_text, key_text)
        return dim, key_text, names
    if row.get("week_label") not in (None, "") or row.get("week") not in (None, ""):
        wk_raw = str(row.get("week_label") or row.get("week") or "").strip()
        wk_extras = [wk_raw]
        m_wk = re.search(r"[Ww](\d{1,2})\b", wk_raw)
        if m_wk:
            wn = m_wk.group(1)
            wk_extras.extend([f"W{wn}", f"w{wn}", f"第{int(wn)}周"])
        ws = str(row.get("week_start") or "").strip()
        we = str(row.get("week_end") or "").strip()
        if len(ws) == 10 and len(we) == 10:
            wk_extras.extend([f"{ws[5:]}~{we[5:]}", f"{ws[5:]}至{we[5:]}"])
            try:
                m1, d1 = int(ws[5:7]), int(ws[8:10])
                m2, d2 = int(we[5:7]), int(we[8:10])
                wk_extras.extend(
                    [
                        f"{m1}月{d1}日至{m2}月{d2}日",
                        f"{m1}月{d1}日到{m2}月{d2}日",
                        f"{m1}月{d1}日~{m2}月{d2}日",
                        f"{m1}月{d1}日-{m2}月{d2}日",
                    ]
                )
            except ValueError:
                pass
        return "week", wk_raw, _collect_row_names(row, *wk_extras)
    if ".fee_mix" in path and row.get("label") not in (None, ""):
        lbl = str(row["label"]).strip()
        if lbl:
            if lbl in {"其他", "其它"}:
                return (
                    "fee_type",
                    lbl,
                    ("其他费用", "其他支出", "其他开销", "其他项", "其它费用"),
                )
            return "fee_type", lbl, _collect_row_names(row, lbl)
    if "safety_floor.alerts[" in path and row.get("detail") not in (None, ""):
        m_subj = re.search(r"结算主体\s+(\S+)\s+", str(row["detail"]))
        if m_subj:
            subj = m_subj.group(1).strip()
            key_txt = str(row.get("billing_customer_id") or subj).strip()
            return "customer", key_txt, _collect_row_names(row, subj, key_txt)
    if row.get("entity_type") not in (None, "") and row.get("entity_key") not in (None, ""):
        e_type = str(row["entity_type"]).strip()
        e_key = str(row["entity_key"]).strip()
        parts = [p.strip() for p in e_key.split("/") if len(p.strip()) >= 2]
        return e_type, e_key, _collect_row_names(row, e_key, *parts)
    for aux_dim, aux_keys in (
        ("bucket", ("bucket_key", "bucket_label", "aging_bucket", "age_bucket", "bucket")),
        ("fee_type", ("fee_type", "expense_type", "fee_category", "item_name", "type_label")),
        ("segment", ("quadrant", "tier", "segment", "level_label")),
        ("module", ("table_name", "domain", "module", "dimension", "title", "label")),
    ):
        aux_val = next((row.get(k) for k in aux_keys if row.get(k) not in (None, "")), None)
        if aux_val is not None:
            aux_txt = str(aux_val).strip()
            if aux_txt:
                return aux_dim, aux_txt, _collect_row_names(row, aux_txt)
    if row.get("name") not in (None, ""):
        name_txt = str(row["name"]).strip()
        return "entity", name_txt, _collect_row_names(row, name_txt)
    frequency = str(row.get("frequency_code") or "").strip()
    if frequency:
        label = _FREQUENCY_LABELS.get(frequency, frequency)
        return "scenario", frequency, (label, frequency)
    return "unknown", "", ()


def _scope_entity(
    args: Mapping[str, Any], projected: Mapping[str, Any] | None = None
) -> tuple[str, str, tuple[str, ...]]:
    if args.get("campaign_id"):
        value = str(args["campaign_id"])
        return "campaign", value, (value,)
    if args.get("sku") or args.get("canonical_sku"):
        value = str(args.get("sku") or args["canonical_sku"])
        return "product", value, (value,)
    if args.get("category"):
        value = str(args["category"])
        return "category", value, (value,)
    if args.get("dim_node"):
        value = str(args["dim_node"])
        return str(args.get("dim_key") or "dimension"), value, (value,)
    if args.get("keyword"):
        value = str(args["keyword"])
        return "keyword", value, (value,)
    if projected is not None:
        nested = projected.get("data")
        root_has_entity = bool(projected.get("entity_dim") and projected.get("entity_key"))
        metadata = (
            projected
            if root_has_entity or not isinstance(nested, Mapping)
            else nested
        )
        entity_dim = str(metadata.get("entity_dim") or "").strip()
        entity_key = str(metadata.get("entity_key") or "").strip()
        if entity_dim and entity_key:
            entity_name = str(metadata.get("entity_name") or "").strip()
            names = tuple(dict.fromkeys(name for name in (entity_key, entity_name) if name))
            return entity_dim, entity_key, names
    return "company", "company", ()


def _find_metadata(node: Any, keys: frozenset[str], depth: int = 0) -> str:
    if depth > 6:
        return ""
    if isinstance(node, Mapping):
        for key, value in node.items():
            if str(key) in keys and value not in (None, "") and not isinstance(value, (dict, list)):
                return str(value)
        for value in node.values():
            found = _find_metadata(value, keys, depth + 1)
            if found:
                return found
    elif isinstance(node, list):
        for value in node[:5]:
            found = _find_metadata(value, keys, depth + 1)
            if found:
                return found
    return ""


def _domain_for_path(
    tool: str, path: str, args: Mapping[str, Any] | None = None
) -> EvidenceDomain:
    lowered = path.lower()
    if tool == "query_advisor_knowledge":
        return "knowledge_reference"
    if (
        tool == "run_growth_meta_diagnosis"
        and "credit_limit" in lowered
        and (args or {}).get("scenario_credit_limit_yuan") is not None
        and (args or {}).get("credit_limit_cents") is None
    ):
        return "derived_scenario"
    if any(word in lowered for word in ("hypothesis", "hypotheses", "candidate_cause")):
        return "hypothesis"
    if "breakeven_zero_count" not in lowered and any(
        word in lowered for word in ("scenario", "breakeven", "what_if", "simulation")
    ):
        return "derived_scenario"
    if tool.startswith("expert_mcp_"):
        if any(
            marker in lowered
            for marker in ("benchmark", "reference_thresholds", "sku_btkq_framework")
        ):
            return "knowledge_reference"
        if lowered.startswith(("$.input_ratios.", "$.input_parameters.")):
            metric = path.rsplit(".", 1)[-1].split("[", 1)[0]
            derived = (args or {}).get("derived_from")
            if isinstance(derived, Mapping) and metric in derived:
                return "ledger_fact"
            return (
                "derived_scenario"
                if tool == "expert_mcp_store_breakeven_and_sku_btkq"
                else "knowledge_reference"
            )
        return (
            "derived_scenario"
            if tool == "expert_mcp_store_breakeven_and_sku_btkq"
            else "knowledge_reference"
        )
    return "ledger_fact"


@dataclass(frozen=True)
class EvidenceEntry:
    tenant_id: str
    role: str
    user_id: str
    period_start: str
    period_end: str
    as_of: str
    data_epoch: str
    entity_dim: str
    entity_key: str
    entity_names: tuple[str, ...]
    metric_key: str
    unit: str
    tool: str
    json_path: str
    evidence_domain: EvidenceDomain
    value: Decimal
    qualifiers: tuple[tuple[str, str], ...] = ()
    allow_implicit: bool = False

    @property
    def period(self) -> tuple[str, str, str]:
        return self.period_start, self.period_end, self.as_of


@dataclass(frozen=True)
class EvidenceRejection:
    problem_code: str
    metric_key: str
    json_path: str
    rejected_token: str


@dataclass
class _WalkContext:
    entity_dim: str
    entity_key: str
    entity_names: tuple[str, ...]
    period_start: str
    period_end: str
    as_of: str
    qualifiers: tuple[tuple[str, str], ...] = ()
    allow_implicit: bool = False

    @property
    def period(self) -> tuple[str, str, str]:
        return self.period_start, self.period_end, self.as_of


@dataclass
class EvidenceRegistry:
    tenant_id: str
    role: str
    user_id: str
    default_period_start: str = ""
    default_period_end: str = ""
    default_as_of: str = ""
    entries: list[EvidenceEntry] = field(default_factory=list)
    _entry_keys: set[tuple[Any, ...]] = field(default_factory=set)
    baseline_periods: set[tuple[str, str]] = field(default_factory=set)

    @property
    def default_period(self) -> tuple[str, str, str]:
        return self.default_period_start, self.default_period_end, self.default_as_of

    def register_projection(
        self,
        tool: str,
        content: str,
        args: Mapping[str, Any],
        *,
        evidence_domain: EvidenceDomain | None = None,
    ) -> int:
        try:
            projected = json.loads(content)
        except (TypeError, ValueError):
            return 0
        if not isinstance(projected, Mapping) or projected.get("error"):
            return 0
        period_start = str(args.get("period_start") or "")
        period_end = str(args.get("period_end") or "")
        baseline_start = str(args.get("baseline_start") or "")
        baseline_end = str(args.get("baseline_end") or "")
        if baseline_start and baseline_end:
            self.baseline_periods.add((baseline_start, baseline_end))
        as_of = str(
            args.get("as_of_date")
            or _find_metadata(projected, frozenset({"as_of_date", "as_of", "cutoff_at"}))
        )
        def _month_bounds(val: Any) -> tuple[str, str]:
            if isinstance(val, Mapping):
                ps = str(val.get("period_start") or val.get("start") or "")
                pe = str(val.get("period_end") or val.get("end") or "")
                return (ps, pe) if (ps and pe) else ("", "")
            txt = str(val or "").strip()
            if ".." in txt:
                left_s, right_s = txt.split("..", 1)
                try:
                    d_left = date.fromisoformat(left_s.strip())
                    d_right = date.fromisoformat(right_s.strip())
                    return d_left.isoformat(), (d_right + timedelta(days=1)).isoformat()
                except ValueError:
                    return "", ""
            if re.fullmatch(r"\d{4}-\d{2}", txt):
                try:
                    ms = date.fromisoformat(f"{txt}-01")
                    nm = (ms.replace(day=28) + timedelta(days=4)).replace(day=1)
                    return ms.isoformat(), nm.isoformat()
                except ValueError:
                    return "", ""
            return "", ""

        walk_args: dict[str, Any] = dict(args)
        payload_data = projected.get("data")
        payload_body = payload_data if isinstance(payload_data, Mapping) else projected
        if not period_start and not period_end:
            for candidate in (
                args.get("current_period"),
                payload_body.get("current_period") if isinstance(payload_body, Mapping) else None,
                payload_body.get("period") if isinstance(payload_body, Mapping) else None,
            ):
                p_start, p_end = _month_bounds(candidate)
                if p_start and p_end:
                    if (
                        tool == "get_gross_margin_waterfall"
                        and self.default_period_start
                        and self.default_period_end
                        and p_start[:7] == self.default_period_start[:7]
                    ):
                        period_start = self.default_period_start
                        period_end = self.default_period_end
                        if not as_of and self.default_as_of:
                            as_of = self.default_as_of
                    else:
                        period_start, period_end = p_start, p_end
                    break
        for b_cand in (
            args.get("baseline_period"),
            payload_body.get("baseline_period") if isinstance(payload_body, Mapping) else None,
        ):
            b_start, b_end = _month_bounds(b_cand)
            if b_start and b_end:
                self.baseline_periods.add((b_start, b_end))
                walk_args["_baseline_period"] = (b_start, b_end)
                break
        if tool == "get_roi_analysis":
            roi_data = projected.get("data")
            roi_body = roi_data if isinstance(roi_data, Mapping) else projected
            roi_period = roi_body.get("period")
            period_info = roi_period if isinstance(roi_period, Mapping) else {}
            period_start = str(period_info.get("review_start") or "")
            period_end = str(period_info.get("review_end") or "")
            as_of = str(period_info.get("review_end") or "")
            walk_args["_roi_period"] = period_info
        if tool.startswith("expert_mcp_") and not period_start and not period_end and not as_of:
            period_start = self.default_period_start
            period_end = self.default_period_end
            as_of = self.default_as_of
        data_epoch = _find_metadata(
            projected, frozenset({"data_epoch", "epoch", "snapshot_hash", "sync_version"})
        )
        entity_dim, entity_key, entity_names = _scope_entity(args, projected)
        root = _WalkContext(
            entity_dim=entity_dim,
            entity_key=entity_key,
            entity_names=entity_names,
            period_start=period_start,
            period_end=period_end,
            as_of=as_of,
            allow_implicit=entity_key != "company",
        )
        before = len(self.entries)
        self._walk(
            projected,
            "$",
            root,
            tool=tool,
            args=walk_args,
            data_epoch=data_epoch,
            forced_domain=evidence_domain,
            in_list_row=False,
        )
        return len(self.entries) - before

    def _walk(
        self,
        node: Any,
        path: str,
        context: _WalkContext,
        *,
        tool: str,
        args: Mapping[str, Any],
        data_epoch: str,
        forced_domain: EvidenceDomain | None,
        in_list_row: bool,
    ) -> None:
        if isinstance(node, Mapping):
            if tool == "get_roi_analysis" and path in {
                "$.data.period",
                "$.data.scope",
                "$.period",
                "$.scope",
            }:
                return
            current = context
            if in_list_row:
                dim, key, names = _entity_from_row(node, path)
                if dim == "unknown":
                    current = _WalkContext("unknown", "", (), *context.period)
                else:
                    qualifiers: tuple[tuple[str, str], ...] = ()
                    if dim == "scenario" and node.get("target_gross_margin_pct") is not None:
                        qualifiers = (
                            ("target_gross_margin_pct", str(node["target_gross_margin_pct"])),
                        )
                    if dim == "week":
                        m_widx = re.search(r"\.weeks\[(\d+)\]$", path)
                        if m_widx:
                            w_ord = int(m_widx.group(1)) + 1
                            cn_ord = {1: "一", 2: "二", 3: "三", 4: "四", 5: "五", 6: "六"}.get(
                                w_ord, ""
                            )
                            ord_aliases = [f"第{w_ord}周", f"第 {w_ord} 周"]
                            if cn_ord:
                                ord_aliases.extend([f"第{cn_ord}周"])
                            if w_ord == 1:
                                ord_aliases.extend(["首周", "头一周", "月初第一周"])
                            if node.get("_is_latest_week"):
                                ord_aliases.extend(
                                    ["最新一周", "最近一周", "最后一周", "本周", "当周"]
                                )
                            names = tuple(dict.fromkeys([*names, *ord_aliases]))
                    current = _WalkContext(dim, key, names, *context.period, qualifiers)
            if path.endswith(".latest_week_kpi") and node.get("week_label") not in (None, ""):
                wk_dim, wk_key, wk_names = _entity_from_row(node, path)
                if wk_dim == "week":
                    wk_names = tuple(
                        dict.fromkeys(
                            [*wk_names, "最新一周", "最近一周", "最后一周", "本周", "当周"]
                        )
                    )
                    wk_ctx = _WalkContext(
                        wk_dim,
                        wk_key,
                        wk_names,
                        *current.period,
                        current.qualifiers,
                        allow_implicit=True,
                    )
                    for raw_key, value in node.items():
                        self._walk(
                            value,
                            _path_key(path, str(raw_key)),
                            wk_ctx,
                            tool=tool,
                            args=args,
                            data_epoch=data_epoch,
                            forced_domain=forced_domain,
                            in_list_row=False,
                        )
            if path.endswith(".population_summary"):
                pop_dim = str(node.get("entity_dim") or args.get("entity_dim") or "").strip()
                if pop_dim:
                    current = _WalkContext(
                        current.entity_dim,
                        current.entity_key,
                        current.entity_names,
                        *current.period,
                        (*current.qualifiers, ("population_entity_dim", pop_dim)),
                        current.allow_implicit,
                    )
            if tool == "get_gross_margin_waterfall" and path.endswith(
                (".baseline_period", ".baseline")
            ):
                b_pair = args.get("_baseline_period")
                if isinstance(b_pair, tuple) and len(b_pair) == 2:
                    current = _WalkContext(
                        current.entity_dim,
                        current.entity_key,
                        current.entity_names,
                        str(b_pair[0]),
                        str(b_pair[1]),
                        current.as_of,
                        current.qualifiers,
                        current.allow_implicit,
                    )
            if tool == "compare_periods_or_entities":
                side = ""
                if path.startswith(("$.data.left_", "$.left_")):
                    side = "left"
                elif path.startswith(("$.data.right_", "$.right_")):
                    side = "right"
                if side:
                    baseline = side == "right"
                    node_start = str(node.get("period_start") or "")
                    node_end = str(node.get("period_end") or "")
                    start = (
                        str(args.get("baseline_start") or node_start or "")
                        if baseline
                        else (node_start or context.period_start)
                    )
                    end = (
                        str(args.get("baseline_end") or node_end or "")
                        if baseline
                        else (node_end or context.period_end)
                    )
                    if baseline and start and end:
                        self.baseline_periods.add((start, end))
                    dim, key, names = current.entity_dim, current.entity_key, current.entity_names
                    if str(args.get("mode") or "") not in {"period_mom", "period_custom"}:
                        key = str(args.get(side) or "")
                        dim = str(args.get("mode") or "entity")
                        names = (key,) if key else ()
                    current = _WalkContext(
                        dim, key, names, start, end, context.as_of, current.qualifiers
                    )
            for raw_key, value in node.items():
                key = str(raw_key)
                child_ctx = current
                if tool == "get_gross_margin_waterfall" and key.startswith("baseline_"):
                    b_pair = args.get("_baseline_period")
                    if isinstance(b_pair, tuple) and len(b_pair) == 2:
                        child_ctx = _WalkContext(
                            current.entity_dim,
                            current.entity_key,
                            current.entity_names,
                            str(b_pair[0]),
                            str(b_pair[1]),
                            current.as_of,
                            current.qualifiers,
                            current.allow_implicit,
                        )
                self._walk(
                    value,
                    _path_key(path, key),
                    child_ctx,
                    tool=tool,
                    args=args,
                    data_epoch=data_epoch,
                    forced_domain=forced_domain,
                    in_list_row=False,
                )
            return
        if isinstance(node, list):
            if (
                tool == "get_profit_and_loss_ranking"
                and path.endswith(".inversion_items")
                and ((context.period_start and context.period_end) or context.as_of)
            ):
                sku_rows: dict[str, list[Mapping[str, Any]]] = {}
                for item in node:
                    if isinstance(item, Mapping) and item.get("sku") not in (None, ""):
                        sku_rows.setdefault(str(item["sku"]), []).append(item)
                for _sku_key, rows_for_sku in sku_rows.items():
                    e_dim, e_key, e_names = _entity_from_row(rows_for_sku[0], f"{path}[0]")
                    if e_dim != "unknown":
                        cnt_val = Decimal(len(rows_for_sku))
                        cnt_path = f"{path}[sku={e_key}].inversion_doc_count"
                        cnt_entry = EvidenceEntry(
                            tenant_id=self.tenant_id,
                            role=self.role,
                            user_id=self.user_id,
                            period_start=context.period_start,
                            period_end=context.period_end,
                            as_of=context.as_of,
                            data_epoch=data_epoch,
                            entity_dim=e_dim,
                            entity_key=e_key,
                            entity_names=e_names,
                            metric_key="inversion_doc_count",
                            unit="count",
                            tool=tool,
                            json_path=cnt_path,
                            evidence_domain="ledger_fact",
                            value=cnt_val,
                            qualifiers=context.qualifiers,
                            allow_implicit=False,
                        )
                        cnt_dedupe = (
                            tool,
                            cnt_path,
                            "inversion_doc_count",
                            str(cnt_val),
                            context.period_start,
                            context.period_end,
                            context.as_of,
                            data_epoch,
                            e_dim,
                            e_key,
                            "count",
                            "ledger_fact",
                            context.qualifiers,
                        )
                        if cnt_dedupe not in self._entry_keys:
                            self._entry_keys.add(cnt_dedupe)
                            self.entries.append(cnt_entry)
            total_list_len = len(node)
            for index, value in enumerate(node):
                row_val = (
                    {**value, "_is_latest_week": True}
                    if total_list_len > 0
                    and index == total_list_len - 1
                    and path.endswith(".weeks")
                    and isinstance(value, Mapping)
                    else value
                )
                self._walk(
                    row_val,
                    f"{path}[{index}]",
                    context,
                    tool=tool,
                    args=args,
                    data_epoch=data_epoch,
                    forced_domain=forced_domain,
                    in_list_row=isinstance(row_val, Mapping),
                )
            return
        if isinstance(node, bool) or node is None or context.entity_dim == "unknown":
            return
        key = path.rsplit(".", 1)[-1].split("[", 1)[0]
        if not key or key in _NON_NUMERIC_KEYS or key == "_is_latest_week":
            return
        numeric_value: Decimal | None = None
        if isinstance(node, (int, float, Decimal)):
            try:
                numeric_value = Decimal(str(node))
            except InvalidOperation:
                return
        elif isinstance(node, str) and len(node) <= 240:
            if (
                tool == "get_gross_margin_waterfall"
                and ".disclosures[" in path
            ):
                b_pair = args.get("_baseline_period")
                b_ps = str(b_pair[0]) if isinstance(b_pair, tuple) and len(b_pair) == 2 else ""
                b_pe = str(b_pair[1]) if isinstance(b_pair, tuple) and len(b_pair) == 2 else ""
                wf_pairs: list[tuple[str, Decimal, str, str, str]] = []
                m_bucket = re.search(r"共\s*(\d+)\s*个有效成本桶", node)
                if m_bucket:
                    wf_pairs.append(
                        (
                            "valid_cost_bucket_count",
                            Decimal(m_bucket.group(1)),
                            "count",
                            context.period_start,
                            context.period_end,
                        )
                    )
                m_bl = re.search(r"基期\s*(\d+)\s*行", node)
                if m_bl and b_ps and b_pe:
                    wf_pairs.append(
                        (
                            "baseline_missing_cost_line_count",
                            Decimal(m_bl.group(1)),
                            "count",
                            b_ps,
                            b_pe,
                        )
                    )
                m_cl = re.search(r"本期\s*(\d+)\s*行", node)
                if m_cl:
                    wf_pairs.append(
                        (
                            "current_missing_cost_line_count",
                            Decimal(m_cl.group(1)),
                            "count",
                            context.period_start,
                            context.period_end,
                        )
                    )
                m_br = re.search(r"基期[^；]*?占比\s*(0\.\d+)", node)
                if m_br and b_ps and b_pe:
                    wf_pairs.append(
                        ("baseline_missing_cost_ratio", Decimal(m_br.group(1)), "ratio", b_ps, b_pe)
                    )
                m_cr = re.search(r"本期[^；]*?占比\s*(0\.\d+)", node)
                if m_cr:
                    wf_pairs.append(
                        (
                            "current_missing_cost_ratio",
                            Decimal(m_cr.group(1)),
                            "ratio",
                            context.period_start,
                            context.period_end,
                        )
                    )
                for m_key, m_val, m_unit, p_s, p_e in wf_pairs:
                    sub_path = f"{path}.{m_key}"
                    sub_entry = EvidenceEntry(
                        tenant_id=self.tenant_id,
                        role=self.role,
                        user_id=self.user_id,
                        period_start=p_s,
                        period_end=p_e,
                        as_of=context.as_of,
                        data_epoch=data_epoch,
                        entity_dim="company",
                        entity_key="company",
                        entity_names=(),
                        metric_key=m_key,
                        unit=m_unit,
                        tool=tool,
                        json_path=sub_path,
                        evidence_domain="ledger_fact",
                        value=m_val,
                        qualifiers=context.qualifiers,
                        allow_implicit=False,
                    )
                    sub_dedupe = (
                        tool,
                        sub_path,
                        m_key,
                        str(m_val),
                        p_s,
                        p_e,
                        context.as_of,
                        data_epoch,
                        "company",
                        "company",
                        m_unit,
                        "ledger_fact",
                        context.qualifiers,
                    )
                    if sub_dedupe not in self._entry_keys:
                        self._entry_keys.add(sub_dedupe)
                        self.entries.append(sub_entry)
                return
            if key in {"title", "detail"} and tool in {"get_company_overview", "get_today_actions"}:
                extracted_pairs: list[tuple[str, Decimal, str, str, str, tuple[str, ...]]] = []
                if tool == "get_company_overview" and ".alerts[" in path:
                    for rx, m_key in (
                        (r"沉默/流失预警终端\s*(\d+)\s*家", "silent_or_churn_count"),
                        (r"复购超期未订\s*(\d+)\s*组", "reorder_overdue_count"),
                        (r"样本不足降级\s*(\d+)\s*组", "insufficient_sample_count"),
                        (r"待核同单同品无行号记录\s*(\d+)\s*条", "ambiguous_sales_line_count"),
                    ):
                        m_al = re.search(rx, node)
                        if m_al:
                            extracted_pairs.append(
                                (m_key, Decimal(m_al.group(1)), "count", "company", "company", ())
                            )
                elif tool == "get_today_actions" and ".items[" in path:
                    m_th = re.search(r"预警线\s*[¥￥]?\s*([\d,]+(?:\.\d+)?)", node)
                    if m_th:
                        extracted_pairs.append(
                            (
                                "warning_threshold_yuan",
                                Decimal(m_th.group(1).replace(",", "")),
                                "yuan",
                                context.entity_dim,
                                context.entity_key,
                                context.entity_names,
                            )
                        )
                    m_ar = re.search(r"(\d+)\s*家门店有欠款", node)
                    if m_ar:
                        extracted_pairs.append(
                            (
                                "arrears_store_count",
                                Decimal(m_ar.group(1)),
                                "count",
                                context.entity_dim,
                                context.entity_key,
                                context.entity_names,
                            )
                        )
                for m_key, m_val, m_unit, e_dim, e_key, e_names in extracted_pairs:
                    sub_path = f"{path}.{m_key}"
                    domain = forced_domain or _domain_for_path(tool, sub_path, args)
                    if domain == "ledger_fact" and not (
                        (context.period_start and context.period_end) or context.as_of
                    ):
                        continue
                    sub_entry = EvidenceEntry(
                        tenant_id=self.tenant_id,
                        role=self.role,
                        user_id=self.user_id,
                        period_start=context.period_start,
                        period_end=context.period_end,
                        as_of=context.as_of,
                        data_epoch=data_epoch,
                        entity_dim=e_dim,
                        entity_key=e_key,
                        entity_names=e_names,
                        metric_key=m_key,
                        unit=m_unit,
                        tool=tool,
                        json_path=sub_path,
                        evidence_domain=domain,
                        value=m_val,
                        qualifiers=context.qualifiers,
                        allow_implicit=context.allow_implicit,
                    )
                    sub_dedupe = (
                        tool,
                        sub_path,
                        m_key,
                        str(m_val),
                        context.period_start,
                        context.period_end,
                        context.as_of,
                        data_epoch,
                        e_dim,
                        e_key,
                        m_unit,
                        domain,
                        context.qualifiers,
                    )
                    if sub_dedupe not in self._entry_keys:
                        self._entry_keys.add(sub_dedupe)
                        self.entries.append(sub_entry)
                return
            try:
                if key.endswith("_yuan"):
                    numeric_value = _money_value(node, key)
                elif len(node) <= 160 and _DECIMAL_RE.fullmatch(node.strip()):
                    numeric_value = Decimal(node.strip())
            except InvalidOperation:
                return
        if numeric_value is None or not numeric_value.is_finite():
            return
        if tool == "get_roi_analysis" and key == "investment_cents":
            period_info = args.get("_roi_period")
            roi_period = period_info if isinstance(period_info, Mapping) else {}
            context = _WalkContext(
                context.entity_dim,
                context.entity_key,
                context.entity_names,
                str(roi_period.get("campaign_start") or ""),
                str(roi_period.get("campaign_end") or ""),
                context.as_of,
                context.qualifiers,
                context.allow_implicit,
            )
        unit = _unit_for_key(key, node)
        domain = forced_domain or _domain_for_path(tool, path, args)
        if domain == "ledger_fact" and not (
            (context.period_start and context.period_end) or context.as_of
        ):
            return
        entry = EvidenceEntry(
            tenant_id=self.tenant_id,
            role=self.role,
            user_id=self.user_id,
            period_start=context.period_start,
            period_end=context.period_end,
            as_of=context.as_of,
            data_epoch=data_epoch,
            entity_dim=context.entity_dim,
            entity_key=context.entity_key,
            entity_names=context.entity_names,
            metric_key=key,
            unit=unit,
            tool=tool,
            json_path=path,
            evidence_domain=domain,
            value=numeric_value,
            qualifiers=context.qualifiers,
            allow_implicit=context.allow_implicit,
        )
        dedupe = (
            tool,
            path,
            key,
            str(numeric_value),
            context.period_start,
            context.period_end,
            context.as_of,
            data_epoch,
            context.entity_dim,
            context.entity_key,
            unit,
            domain,
            context.qualifiers,
        )
        if dedupe not in self._entry_keys:
            self._entry_keys.add(dedupe)
            self.entries.append(entry)

    def resolve_reference(
        self, ref: Mapping[str, Any]
    ) -> tuple[EvidenceEntry | None, EvidenceRejection]:
        tool = str(ref.get("tool") or "")
        json_path = str(ref.get("json_path") or "")
        metric_key = str(ref.get("metric_key") or "")
        candidates = [
            entry
            for entry in self.entries
            if entry.json_path == json_path and (not tool or entry.tool == tool)
        ]
        if not candidates:
            return None, EvidenceRejection("invalid_evidence_path", metric_key, json_path, "")
        checks = (
            ("tenant_id", "tenant_id", "cross_tenant"),
            ("role", "role", "cross_role"),
            ("user_id", "user_id", "cross_user"),
            ("period_start", "period_start", "cross_period"),
            ("period_end", "period_end", "cross_period"),
            ("as_of", "as_of", "cross_period"),
            ("data_epoch", "data_epoch", "cross_epoch"),
            ("entity_dim", "entity_dim", "cross_entity"),
            ("entity_key", "entity_key", "cross_entity"),
            ("metric_key", "metric_key", "cross_metric"),
            ("unit", "unit", "cross_unit"),
            ("evidence_domain", "evidence_domain", "cross_domain"),
        )
        for ref_key, entry_key, code in checks:
            expected = str(ref.get(ref_key) or "")
            if not expected:
                continue
            candidates = [
                entry for entry in candidates if str(getattr(entry, entry_key)) == expected
            ]
            if not candidates:
                return None, EvidenceRejection(code, metric_key, json_path, "")
        if len(candidates) != 1:
            return None, EvidenceRejection("ambiguous_evidence_ref", metric_key, json_path, "")
        return candidates[0], EvidenceRejection("", metric_key, json_path, "")

