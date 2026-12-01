"""策略卡库加载与强制契约校验器（V2-WO-02）。

严格执行 configs_v2/specs/param_registry_v2.yaml 中 strategy_card_contract：
- 11 项必填字段齐全；
- 候选动作限定 2~3 项且必须带利弊说明，禁用命令式口吻（必须/务必/一律/严禁/不得/禁止/强制）；
- 严禁出现无出处预期收益金额/百分比承诺（覆盖中文数字、全角数字、无前缀增利承诺与英文表述）；
- 严禁出现伪精确多因子归因比例（如“策略70%/执行22%/季节8%”，豁免“毛利率5%，费用率3%”）；
- 强制校验 review_by_date 有效期（过期卡不可激活）；
- 资金安全带卡（sf_01..sf_06）永不依赖下层能力位降级，保证不可关闭。
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml

VALID_BUSINESS_GOALS: frozenset[str] = frozenset({"增量", "增利", "降本", "增效"})
VALID_SIGNAL_CODES: frozenset[str] = frozenset(
    {
        "S1",
        "S2",
        "S3",
        "S4",
        "S5",
        "S6",
        "sf_01",
        "sf_02",
        "sf_03",
        "sf_04",
        "sf_05",
        "sf_06",
        "leak_detector",
    }
)
SAFETY_FLOOR_SIGNAL_CODES: frozenset[str] = frozenset(
    {"sf_01", "sf_02", "sf_03", "sf_04", "sf_05", "sf_06"}
)
VALID_OWNER_ROLES: frozenset[str] = frozenset({"boss", "finance", "ops", "scm", "sales"})
VALID_VERIFICATION_LEVELS: frozenset[str] = frozenset(
    {"A_direct_erp_doc", "B_indirect_observation", "C_owner_report"}
)

REQUIRED_CARD_FIELDS: tuple[str, ...] = (
    "card_id",
    "title",
    "business_goal",
    "trigger_signal_ref",
    "required_capability_bits",
    "candidate_actions",
    "decision_owner_role",
    "verification_level",
    "counter_examples",
    "source_ref",
    "review_by_date",
)

# 中文数字（含“约/近”后的汉字数词）归一化为阿拉伯数字，防中文数字绕过（Opus P1-5）
_CN_DIGIT_MAP: dict[str, int] = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_CN_SMALL_UNIT: dict[str, int] = {"十": 10, "百": 100, "千": 1000}
_RE_CN_NUM_SEQ = re.compile(r"[零〇一二两三四五六七八九十百千]+")


def _cn_seq_to_int(seq: str) -> str:
    if not seq:
        return seq
    # 单纯的普通非数词不误转（如“一定/一致”等仅靠单字“一”且后续接非数词，只保留纯数串转换）
    if seq in ("一", "二", "两", "三", "四", "五", "六", "七", "八", "九", "十") and len(seq) == 1:
        val = 10 if seq == "十" else _CN_DIGIT_MAP[seq]
        return str(val)
    total = 0
    current = 0
    for ch in seq:
        if ch in _CN_DIGIT_MAP:
            current = _CN_DIGIT_MAP[ch]
        elif ch in _CN_SMALL_UNIT:
            unit = _CN_SMALL_UNIT[ch]
            if current == 0:
                current = 1
            total += current * unit
            current = 0
    total += current
    return str(total)


def _normalize_for_claim_check(text_value: str) -> str:
    nfkc = unicodedata.normalize("NFKC", text_value)
    # 1) 归一化“百分之五十 / 百分之25” -> “50% / 25%”
    nfkc = re.sub(
        r"百分之\s*([零〇一二两三四五六七八九十百千]+|\d+(?:\.\d+)?)",
        lambda m: (
            f"{m.group(1)}%"
            if m.group(1)[0].isdigit()
            else f"{_cn_seq_to_int(m.group(1))}%"
        ),
        nfkc,
    )
    # 2) 归一化“三成 / 三成半 / 五成” -> “30% / 35% / 50%”
    nfkc = re.sub(
        r"([一二两三四五六七八九])成(半)?",
        lambda m: f"{_CN_DIGIT_MAP[m.group(1)] * 10 + (5 if m.group(2) else 0)}%",
        nfkc,
    )
    # 3) 仅在后面紧跟货币/比例单位前把中文数字归一化，避免破坏普通中文语境
    return re.sub(
        r"([零〇一二两三四五六七八九十百千]+)(?=\s*(?:万|千万|亿|元|块|%|个百分点|bp))",
        lambda m: _cn_seq_to_int(m.group(1)),
        nfkc,
    )


# 禁止无出处预期收益金额/百分比承诺（中英文、全角、中文数字、百分之/几成、有无前缀全覆盖）
_RE_CN_PROFIT_CLAIM = re.compile(
    r"(?:"
    r"(?:预计|预期|预测|可带来|将提升|有望提升|至少提升|保底提升|可增收|可增利|可赚)"
    r"[^\n，。；]{0,20}?"
    r"(?:净利|净利润|毛利|毛利额|毛利率|利润|收益|增收|创收|回款|销售额|营收|增利)"
    r"[^\n，。；]{0,16}?"
    r"[+\-]?\s*\d+(?:\.\d+)?\s*(?:万|千万|亿|元|块|%|个百分点|bp)"
    r"|"
    r"(?:预计|预期|预测)[^\n，。；]{0,10}?(?:可增利|可增收|增利|增收|提升|增长)"
    r"[^\n，。；]{0,8}?[+\-]?\s*\d+(?:\.\d+)?\s*(?:万|千万|亿|元|块|%|个百分点|bp)"
    r"|"
    r"(?:净利|净利润|毛利|毛利额|毛利率|利润|收益|增收|创收|销售额|营收)"
    r"[^\n，。；]{0,8}?"
    r"(?:提升|增加|增长|提高|多赚|净增|\+)"
    r"[^\n，。；]{0,8}?"
    r"[+\-]?\s*\d+(?:\.\d+)?\s*(?:万|千万|亿|元|块|%|个百分点|bp)"
    r")"
)

_RE_EN_PROFIT_CLAIM = re.compile(
    r"(?:expected|projected|estimated|predicted|incremental|target|lift|gain|increase|boost)?"
    r"\s*(?:net\s+)?(?:profit|margin|revenue|sales|earnings|roi)\b"
    r"[^\n.;,]{0,24}?"
    r"(?:[+\-]\s*|\bby\s+|\bof\s+)"
    r"(?:USD|CNY|RMB|\$|¥)?\s*\d+(?:\.\d+)?\s*(?:k|m|b|w|%|bp|cny|rmb|usd|yuan)?",
    re.IGNORECASE,
)

# 禁止伪精确多因子归因比例（>=2 个非“*率”因子名+百分比，豁免“毛利率5%，费用率3%”等正常指标）
_RE_FAKE_ATTRIBUTION_SPLIT = re.compile(
    r"(?<![\u4e00-\u9fffA-Za-z])"
    r"(?:[\u4e00-\u9fffA-Za-z]{1,8}(?<!率))\s*\d{1,3}(?:\.\d+)?\s*%"
    r"(?:\s*[/+、,，]\s*(?:[\u4e00-\u9fffA-Za-z]{1,8}(?<!率))\s*\d{1,3}(?:\.\d+)?\s*%){1,}"
)

# 禁止命令式强词出现在候选动作中（动作应呈利弊供岗位决策，Opus P1-5 扩充词表）
_RE_IMPERATIVE_COMMAND = re.compile(
    r"必须|务必|一律|严禁|不得|禁止|强制|应当|要求|切勿|只能|切记"
)

DEFAULT_CARDS_PATH: Path = (
    Path(__file__).resolve().parents[3] / "configs_v2" / "strategy_cards" / "cards_v1.yaml"
)


class CardValidationError(ValueError):
    """策略卡违反 strategy_card_contract 时抛出。"""

    def __init__(self, issues: list[str]) -> None:
        self.issues = list(issues)
        super().__init__("; ".join(self.issues))


@dataclass(frozen=True)
class CandidateAction:
    option_id: str
    label: str
    tradeoff: str


@dataclass(frozen=True)
class StrategyCard:
    card_id: str
    title: str
    business_goal: str
    trigger_signal_ref: str
    required_capability_bits: tuple[str, ...]
    candidate_actions: tuple[CandidateAction, ...]
    decision_owner_role: str
    verification_level: str
    counter_examples: tuple[str, ...]
    source_ref: str
    review_by_date: date

    def is_expired(self, as_of_date: date) -> bool:
        return self.review_by_date < as_of_date

    def option_ids(self) -> frozenset[str]:
        return frozenset(opt.option_id for opt in self.candidate_actions)


def _check_non_empty_str(value: Any, field_name: str, card_ref: str, issues: list[str]) -> str:
    if not isinstance(value, str) or not value.strip():
        issues.append(f"{card_ref}: 字段 {field_name} 必须为非空字符串")
        return ""
    return value.strip()


def _parse_iso_date(value: Any, card_ref: str, issues: list[str]) -> date | None:
    if isinstance(value, datetime):
        issues.append(f"{card_ref}: review_by_date 必须为 ISO 日期 YYYY-MM-DD，不能为 datetime")
        return None
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
        issues.append(f"{card_ref}: review_by_date 必须为 YYYY-MM-DD 格式")
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        issues.append(f"{card_ref}: review_by_date 非法日期 {value!r}")
        return None


def _check_forbidden_claims(text_value: str, field_path: str, issues: list[str]) -> None:
    norm = _normalize_for_claim_check(text_value)
    if _RE_CN_PROFIT_CLAIM.search(norm) or _RE_EN_PROFIT_CLAIM.search(norm):
        issues.append(f"{field_path}: 命中禁令（严禁写无出处预期收益金额/百分比承诺）")
    if _RE_FAKE_ATTRIBUTION_SPLIT.search(norm):
        issues.append(f"{field_path}: 命中禁令（严禁写伪精确多因子归因比例）")


def validate_strategy_card_data(
    raw_cards: Any,
    *,
    as_of_date: date | None = None,
) -> tuple[StrategyCard, ...]:
    """校验原始策略卡列表并返回不可变 StrategyCard 元组；任何违规即抛出 CardValidationError。"""
    if not isinstance(raw_cards, list) or not raw_cards:
        raise CardValidationError(["cards 必须为非空列表"])

    issues: list[str] = []
    cards: list[StrategyCard] = []
    seen_ids: set[str] = set()

    for idx, item in enumerate(raw_cards):
        card_ref = f"cards[{idx}]"
        if not isinstance(item, Mapping):
            issues.append(f"{card_ref}: 必须为对象映射")
            continue

        raw_cid = item.get("card_id")
        if isinstance(raw_cid, str) and raw_cid.strip():
            card_ref = f"card({raw_cid.strip()})"

        missing = [k for k in REQUIRED_CARD_FIELDS if k not in item]
        if missing:
            issues.append(f"{card_ref}: 缺少必填字段 {missing}")
            continue

        card_id = _check_non_empty_str(item["card_id"], "card_id", card_ref, issues)
        if card_id:
            if card_id in seen_ids:
                issues.append(f"{card_ref}: card_id 重复")
            seen_ids.add(card_id)

        title = _check_non_empty_str(item["title"], "title", card_ref, issues)
        goal = _check_non_empty_str(item["business_goal"], "business_goal", card_ref, issues)
        if goal and goal not in VALID_BUSINESS_GOALS:
            issues.append(
                f"{card_ref}: business_goal={goal!r} 非法，须属于 {sorted(VALID_BUSINESS_GOALS)}"
            )

        sig_ref = _check_non_empty_str(
            item["trigger_signal_ref"], "trigger_signal_ref", card_ref, issues
        )
        if sig_ref and sig_ref not in VALID_SIGNAL_CODES:
            issues.append(f"{card_ref}: trigger_signal_ref={sig_ref!r} 未注册")

        raw_bits = item["required_capability_bits"]
        req_bits: list[str] = []
        if not isinstance(raw_bits, list) or any(
            not isinstance(b, str) or not b.strip() for b in raw_bits
        ):
            issues.append(f"{card_ref}: required_capability_bits 必须为非空字符串列表")
        else:
            req_bits = [b.strip() for b in raw_bits]
            if sig_ref in SAFETY_FLOOR_SIGNAL_CODES and req_bits:
                issues.append(
                    f"{card_ref}: 资金安全带卡（{sig_ref}）不可设置 required_capability_bits 门控"
                )

        raw_actions = item["candidate_actions"]
        parsed_actions: list[CandidateAction] = []
        if not isinstance(raw_actions, list) or not (2 <= len(raw_actions) <= 3):
            issues.append(f"{card_ref}: candidate_actions 必须包含 2~3 个候选动作")
        else:
            seen_opts: set[str] = set()
            for a_idx, act in enumerate(raw_actions):
                act_ref = f"{card_ref}.candidate_actions[{a_idx}]"
                if not isinstance(act, Mapping):
                    issues.append(f"{act_ref}: 必须为对象映射")
                    continue
                opt_id = _check_non_empty_str(act.get("option_id"), "option_id", act_ref, issues)
                label = _check_non_empty_str(act.get("label"), "label", act_ref, issues)
                tradeoff = _check_non_empty_str(act.get("tradeoff"), "tradeoff", act_ref, issues)
                if opt_id:
                    if opt_id in seen_opts:
                        issues.append(f"{act_ref}: option_id={opt_id!r} 重复")
                    seen_opts.add(opt_id)
                for sub_name, sub_txt in (("label", label), ("tradeoff", tradeoff)):
                    if sub_txt:
                        _check_forbidden_claims(sub_txt, f"{act_ref}.{sub_name}", issues)
                        if _RE_IMPERATIVE_COMMAND.search(sub_txt):
                            issues.append(
                                f"{act_ref}.{sub_name}: 候选动作禁用命令式强词，"
                                "应列明利弊由岗位拍板"
                            )
                if opt_id and label and tradeoff:
                    parsed_actions.append(CandidateAction(opt_id, label, tradeoff))

        owner_role = _check_non_empty_str(
            item["decision_owner_role"], "decision_owner_role", card_ref, issues
        )
        if owner_role and owner_role not in VALID_OWNER_ROLES:
            issues.append(f"{card_ref}: decision_owner_role={owner_role!r} 非法")

        ver_level = _check_non_empty_str(
            item["verification_level"], "verification_level", card_ref, issues
        )
        if ver_level and ver_level not in VALID_VERIFICATION_LEVELS:
            issues.append(f"{card_ref}: verification_level={ver_level!r} 非法")

        raw_counter = item["counter_examples"]
        counters: list[str] = []
        if not isinstance(raw_counter, list) or not raw_counter or any(
            not isinstance(c, str) or not c.strip() for c in raw_counter
        ):
            issues.append(f"{card_ref}: counter_examples 必须为至少含 1 条的非空字符串列表")
        else:
            for c_idx, c_txt in enumerate(raw_counter):
                clean_c = c_txt.strip()
                _check_forbidden_claims(clean_c, f"{card_ref}.counter_examples[{c_idx}]", issues)
                counters.append(clean_c)

        source_ref = _check_non_empty_str(item["source_ref"], "source_ref", card_ref, issues)
        review_dt = _parse_iso_date(item["review_by_date"], card_ref, issues)
        if title:
            _check_forbidden_claims(title, f"{card_ref}.title", issues)

        if review_dt is not None and as_of_date is not None and review_dt < as_of_date:
            issues.append(
                f"{card_ref}: review_by_date={review_dt.isoformat()} "
                f"已早于 {as_of_date.isoformat()} 过期"
            )

        if (
            card_id
            and title
            and goal in VALID_BUSINESS_GOALS
            and sig_ref in VALID_SIGNAL_CODES
            and owner_role in VALID_OWNER_ROLES
            and ver_level in VALID_VERIFICATION_LEVELS
            and review_dt is not None
            and 2 <= len(parsed_actions) <= 3
            and counters
            and source_ref
        ):
            cards.append(
                StrategyCard(
                    card_id=card_id,
                    title=title,
                    business_goal=goal,
                    trigger_signal_ref=sig_ref,
                    required_capability_bits=tuple(req_bits),
                    candidate_actions=tuple(parsed_actions),
                    decision_owner_role=owner_role,
                    verification_level=ver_level,
                    counter_examples=tuple(counters),
                    source_ref=source_ref,
                    review_by_date=review_dt,
                )
            )

    if issues:
        raise CardValidationError(issues)
    return tuple(cards)


# 编译器能力位名称与策略卡能力位名称的统一双向映射（解决 Codex P1-12 命名漂移）
CAPABILITY_BIT_ALIASES: dict[str, tuple[str, ...]] = {
    "gross_margin": ("gross_profit_ready",),
    "gross_profit_ready": ("gross_margin",),
    "near_expiry_alert": ("inventory_expiry_ready",),
    "inventory_expiry_ready": ("near_expiry_alert",),
    "fee_and_gp2": ("fee_ledger_ready",),
    "fee_ledger_ready": ("fee_and_gp2",),
    "terminal_baseline": ("customer_assignment_ready",),
    "customer_assignment_ready": ("terminal_baseline",),
}


def expand_capability_bits(bits: Iterable[str] | None) -> frozenset[str]:
    """将能力位集合按统一映射双向展开，保证 compiler 与 StrategyCardLibrary 零断链。"""
    expanded: set[str] = set()
    for raw in bits or ():
        if not isinstance(raw, str):
            continue
        key = raw.strip()
        if not key:
            continue
        expanded.add(key)
        expanded.update(CAPABILITY_BIT_ALIASES.get(key, ()))
    return frozenset(expanded)


def extract_unlocked_card_bits(capability_bits: Mapping[str, Any]) -> frozenset[str]:
    """从 CompiledConfig.capability_bits 或 capability_matrix 提取 ready 能力位并展开别名。"""
    ready: list[str] = []
    for metric, state in capability_bits.items():
        status: Any = state
        if isinstance(state, Mapping):
            status = state.get("status")
        elif hasattr(state, "status"):
            status = state.status
        if status == "ready":
            ready.append(str(metric))
    return expand_capability_bits(ready)


class StrategyCardLibrary:
    """不可变策略卡查询库（含能力位门控与过期阻断）。"""

    def __init__(self, cards: Iterable[StrategyCard]) -> None:
        self._cards: tuple[StrategyCard, ...] = tuple(cards)
        self._by_id: dict[str, StrategyCard] = {c.card_id: c for c in self._cards}
        by_sig: dict[str, list[StrategyCard]] = {}
        for card in self._cards:
            by_sig.setdefault(card.trigger_signal_ref, []).append(card)
        self._by_signal: dict[str, tuple[StrategyCard, ...]] = {
            k: tuple(v) for k, v in by_sig.items()
        }

    @property
    def cards(self) -> tuple[StrategyCard, ...]:
        return self._cards

    def get(self, card_id: str) -> StrategyCard | None:
        return self._by_id.get(card_id)

    def match_for_signal(
        self,
        signal_code: str,
        *,
        as_of_date: date,
        unlocked_capability_bits: Iterable[str] | None = None,
    ) -> tuple[list[StrategyCard], list[str]]:
        """按信号码匹配可激活策略卡，同时显式返回未满足能力位或过期的披露原因。"""
        unlocked = expand_capability_bits(unlocked_capability_bits)
        matched: list[StrategyCard] = []
        disclosures: list[str] = []
        for card in self._by_signal.get(signal_code, ()):
            if card.is_expired(as_of_date):
                disclosures.append(
                    f"策略卡 {card.card_id} 已于 {card.review_by_date.isoformat()} 过复核期，已停用"
                )
                continue
            missing_bits = [
                bit for bit in card.required_capability_bits if bit not in unlocked
            ]
            if missing_bits and card.trigger_signal_ref not in SAFETY_FLOOR_SIGNAL_CODES:
                disclosures.append(
                    f"策略卡 {card.card_id} 缺少能力位 {missing_bits}，已按只降不升原则暂缓启用"
                )
                continue
            matched.append(card)
        return matched, disclosures


def load_strategy_cards(
    path: Path | None = None,
    *,
    as_of_date: date | None = None,
) -> StrategyCardLibrary:
    """从 YAML 加载并校验策略卡库。"""
    target = path if path is not None else DEFAULT_CARDS_PATH
    with target.open("r", encoding="utf-8") as fh:
        payload = yaml.safe_load(fh)
    if not isinstance(payload, Mapping) or "cards" not in payload:
        raise CardValidationError([f"{target}: 顶层必须为包含 cards 列表的对象"])
    cards = validate_strategy_card_data(payload["cards"], as_of_date=as_of_date)
    return StrategyCardLibrary(cards)
