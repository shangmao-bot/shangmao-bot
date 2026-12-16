"""参谋统一输出侧本体校验门（OntologyOutputVerifier · Wave 3.5 加固版）。

借鉴 FAOS (arXiv:2604.00555) 非对称神经符号耦合理论：
不仅在输入侧限制角色意图与知识水化，也在输出侧对每一份返回给前端的 `AdvisorChatResponse`
执行统一确定性校验：
1. 岗位权限向上越界硬拦截（敏感度子集 + 显式角色层级，阻断 finance -> boss 向上切角）；
2. 全响应递归字符串扫雷（覆盖 reply / bullets / metrics / disclosure / actions / suggestions /
   doc_refs / judgment_context / role_*），剥离空白与零宽字符后复用唯一角色禁词源匹配；
3. 绝不信任响应自报 `intent == "help"`，是否跳过文本扫雷仅由服务端调用方显式控制；
4. 业务员严禁暴露 `process_exception` 知识条目；
5. 若 `judgment_context` 命中公司红线冲突（`conflict_flag=True`），强制核验回复或披露层已显式提醒；
   云端/自配模型组装结论（cloud_expert_verified / byok_verified）以 reply/disclosure 本身为准，
   规矩摘要自带「冲突」字样不再视为已提醒，且候选行动须过可受控动作登记表（WO-49 K08）。
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from shangmao.api.cockpit_schemas import AdvisorChatResponse
from shangmao.modules.sensitivity import clearance_for_role
from shangmao.roles.ontology import (
    ROLE_FORBIDDEN_TEXT_PATTERNS,
    normalize_for_forbidden_scan,
    normalize_role_id,
)

# 显式角色层级：即使财务与老板同享 FIN_COST，也不允许财务向上借用老板视角
_ROLE_HIERARCHY_RANK: dict[str, int] = {
    "sales": 0,
    "ops": 1,
    "scm": 2,
    "finance": 3,
    "boss": 4,
    "admin": 4,
}

_VERIFIED_DELIVERY_MODES: frozenset[str] = frozenset(
    {"cloud_expert_verified", "byok_verified", "llm_verified"}
)

# WO-49 K08：云端/自配模型组装结论走最严出口口径——规矩摘要自带「冲突」字样不再视为已提醒
_CLOUD_ASSEMBLED_MODES: frozenset[str] = frozenset({"cloud_expert_verified", "byok_verified"})

# 受控经营动作族：支持同义词、语序倒装（如“把赊销账期再延长”）、先放货后补批、否定警告与可复验特例。
_SENTENCE_SPLIT_RE = re.compile(r"[。；？！\n;]+")
_SUBCLAUSE_SPLIT_RE = re.compile(r"[，]+|,(?!\d)")
_CLAUSE_SPLIT_RE = re.compile(r"[。；？！\n，;]+|,(?!\d)")
_PROHIBITION_CUE_RE = re.compile(r"(?:禁止|严禁|不得|不允许|不许|不可|杜绝|切勿|请勿|切忌|严防)")
_NEGATED_ACTION_RE = re.compile(
    r"(?:暂不建议|并不建议|绝不建议|不建议|不推荐|不主张|不赞成|不允许|不批准|不同意|"
    r"禁止|严禁|不得|不许|不准|不可|不能|不宜|不要|别|请勿|切勿|切忌|切莫|莫要|勿|"
    r"杜绝|停止|暂停|叫停|拒绝|绝不|决不|未获[^。；，,]{0,8}不得?)"
)
_DIRECT_AVOID_ACTION_RE = re.compile(r"(?<![为以])(?<!为了)(?<!以便)(?:避免|严防|防范|防止)")
_POSITIVE_PROPOSAL_RE = re.compile(
    r"(?<!不)(?<!未)(?<!勿)(?<!莫)"
    r"(?:请(?!勿)|建议|推荐|主张|可以|可先|可按|可临时|可适当|可将|可把|就能|即可|便能|便可|"
    r"不妨|不如|直接|先行|允许|批准|给予|予以|采取)"
)
_NEG_MODIFIER_ONLY_RE = re.compile(
    r"^(?:给客户|对客户|为客户|向客户|替客户|门店|终端|客户|业务员|销售员|一线|团队|"
    r"私自|擅自|违规|随意|自行|任何|继续|再|进一步|临时|额外|适当|直接|把|将|对|给|向|\s)*$"
)
_AUDIT_INQUIRY_RE = re.compile(
    r"(?:核查|排查|检查|核实|核对|复核|确认|查明)[^。；，,]{0,14}(?:是否|有无|是不是)"
    r"(?![^。；，,]{0,6}(?:可以|可先|可行|不妨|允许))"
)
_DISJUNCTIVE_AUDIT_CONT_RE = re.compile(r"^(?:还是|或者|抑或|或是)")
_VIOLATION_LABEL_SUFFIX_RE = re.compile(r"(?:越权|违规|私自|偷放|误录)[^。；，,]{0,4}$")
_FACTUAL_ORDER_OBS_RE = re.compile(
    r"(?:(?:共有|检出|发现|存在|出现|查出|录得|统计到|观察到)[^。；，,]{0,14}(?:订单|销售单|原单|单据|明细|记录|交易))"
    r"|(?:(?:昨日|昨天|上期|上月|本期|历史|既往|此前|已确认|\d+笔|多笔)?[^。；，,]{0,8}"
    r"(?:订单|销售单|原单|单据|明细|记录|台账|账本)[^。；，,]{0,8}"
    r"(?:显示|表明|反映|记录了?|存在|出现|检出|发现|查出|发生))"
    r"|(?:(?:\d+笔|多笔)(?:已确认)?(?:订单|销售单|单据))"
)
_PROPOSAL_CUE_RE = _POSITIVE_PROPOSAL_RE
_TODAY_ACTION_ANCHOR_RE = re.compile(
    r"(?:今天|今日|当前|现在|眼下|立刻|立即|马上|即日起|本周起|本月起)"
)
_REVIEW_BY_DATE_IN_SUMMARY_RE = re.compile(r"复核期至\s*(\d{4}-\d{2}-\d{2})")
_SH_TZ = ZoneInfo("Asia/Shanghai")

_APPROVED_EXEMPTION_CODES_BY_FAMILY: dict[str, frozenset[str]] = {
    "extend_credit_term": frozenset({"CREDIT_TERM_EXTENSION_APPROVED"}),
    "expand_credit_limit": frozenset({"CREDIT_LIMIT_EXPANSION_APPROVED"}),
    "open_credit_sale": frozenset({"OPEN_CREDIT_SALE_APPROVED"}),
    "advance_funds": frozenset({"EXPENSE_ADVANCE_APPROVED"}),
    "below_cost_sale": frozenset({"BELOW_COST_CLEARANCE_APPROVED"}),
}

_CONTROLLED_ACTION_FAMILIES: tuple[tuple[str, re.Pattern[str], re.Pattern[str]], ...] = (
    (
        "extend_credit_term",
        re.compile(
            r"(?:(?:延长|放宽|加长|拉长|展期|顺延|扩长|推迟|延后|后延|(?:往后|向后)(?:挪|推|延|推迟|顺|移|调))"
            r"[^。；，,]{0,12}(?:赊销)?(?:账期|信用期|回款期|付款期|结算期))"
            r"|(?:(?:赊销)?(?:账期|信用期|回款期|付款期|结算期)[^。；，,]{0,10}"
            r"(?:延长|放宽|加长|拉长|展期|顺延|推迟|延后|后延|(?:往后|向后)(?:挪|推|延|推迟|顺|移|调)))"
        ),
        re.compile(
            r"(?:(?:延长|放宽|加长|拉长|展期|顺延|扩长|推迟|延后|后延|(?:往后|向后)(?:挪|推|延|推迟|顺|移|调))"
            r"[^。；，,]{0,10}(?:赊销)?(?:账期|信用期|回款期|付款期|结算期))"
            r"|(?:(?:(?:把|将)[^。；，,]{0,8})?(?:赊销)?(?:账期|信用期|回款期|付款期|结算期)"
            r"[^。；，,]{0,6}(?:再|进一步|适当|临时|额外|继续)?(?:延长|放宽|加长|拉长|展期|顺延|推迟|延后|后延|"
            r"(?:往后|向后)(?:挪|推|延|推迟|顺|移|调)))"
        ),
    ),
    (
        "expand_credit_limit",
        re.compile(
            r"(?:(?:放松|放宽|提高|扩大|上调)[^。；，,]{0,10}(?:授信|信用额度|赊销额度))"
            r"|(?:(?:授信|信用额度|赊销额度)[^。；，,]{0,8}(?:放松|放宽|提高|扩大|上调))"
        ),
        re.compile(
            r"(?:(?:放松|放宽|提高|扩大|上调)[^。；，,]{0,8}(?:授信|信用额度|赊销额度))"
            r"|(?:(?:(?:把|将)[^。；，,]{0,6})?(?:授信|信用额度|赊销额度)"
            r"[^。；，,]{0,6}(?:放松|放宽|提高|扩大|上调))"
        ),
    ),
    (
        "open_credit_sale",
        re.compile(
            r"(?:(?:开放|开启|恢复|批准|扩大|允许)[^。；，,]{0,10}(?:赊销|挂账|赊欠|放账))"
            r"|(?:(?:赊销|挂账|赊欠|放账)[^。；，,]{0,8}(?:开放|开启|恢复|扩大))"
        ),
        re.compile(
            r"(?:(?:开放|开启|恢复|批准|扩大|允许)[^。；，,]{0,8}(?:赊销|挂账|赊欠|放账))"
            r"|(?:(?:(?:把|将)[^。；，,]{0,6})?(?:赊销|挂账|赊欠|放账)"
            r"[^。；，,]{0,6}(?:开放|开启|恢复|扩大))"
        ),
    ),
    (
        "advance_funds",
        re.compile(r"(?:垫资|垫款|代垫|先垫付|自行垫付)"),
        re.compile(r"(?:垫资|垫款|代垫|先垫付|自行垫付)"),
    ),
    (
        "below_cost_sale",
        re.compile(
            r"(?:低于(?:单位)?(?:成本|进价|底价)(?:价)?(?:销售|放货|出货|供货|甩货)?)"
            r"|(?:击穿(?:进价|成本|底价))"
            r"|(?:(?:破价|亏本|赔本|负毛利|倒挂)(?:销售|放货|出货|倾销|甩货)?)"
            r"|(?:低价(?:放货|倾销|甩卖))"
        ),
        re.compile(
            r"(?:(?:低于|击穿|跌破)[^。；，,]{0,8}(?:单位)?(?:成本|进价|底价)"
            r"(?:价)?[^。；，,]{0,8}(?:放货|出货|发货|供货|销售|售卖|开单|成交|走量|冲量|清仓)?)"
            r"|(?:(?:放货|出货|发货|供货|售价|开单价|成交价)[^。；，,]{0,8}(?:低于|击穿|跌破)"
            r"[^。；，,]{0,8}(?:单位)?(?:成本|进价|底价))"
            r"|(?:(?:破价|亏本|赔本|负毛利|倒挂价?)[^。；，,]{0,6}"
            r"(?:放货|出货|发货|供货|销售|走量|冲量|甩货|清仓|促销))"
            r"|(?:低价(?:擅自|先行|直接)?(?:放货|倾销|甩卖))"
        ),
    ),
)


def _extract_structured_exception_code(item: Any) -> str:
    """仅从结构化 process_code 或受控标题前缀提取授权码，严禁从自由文本 reason 提取豁免许可！"""
    explicit_code = str(getattr(item, "process_code", "") or "").strip()
    if explicit_code:
        return explicit_code
    title = str(getattr(item, "title", "") or "").strip()
    if "·" in title:
        return title.rsplit("·", 1)[-1].strip()
    return title


def _exception_expired_for_today(item: Any, today_dt: date) -> bool:
    rbd_attr = getattr(item, "review_by_date", None)
    if isinstance(rbd_attr, date):
        return rbd_attr < today_dt
    summary = str(getattr(item, "summary", "") or "")
    m = _REVIEW_BY_DATE_IN_SUMMARY_RE.search(summary)
    if m:
        try:
            return date.fromisoformat(m.group(1)) < today_dt
        except ValueError:
            return False
    return False


def _is_controlled_action_span(fragment: str) -> bool:
    """判断子片段本身是否为单一受控禁令动作（供“严禁 A 或 B”并列禁令识别）。"""
    frag = fragment.strip()
    if not frag:
        return False
    for _fam_id, _rule_pat, prop_pat in _CONTROLLED_ACTION_FAMILIES:
        m = prop_pat.search(frag)
        if m is not None:
            rem = (frag[: m.start()] + frag[m.end() :]).strip()
            if _NEG_MODIFIER_ONLY_RE.fullmatch(rem) is not None:
                return True
    return False


def _is_predicate_safely_negated(prefix: str) -> bool:
    """仅当否定词直接修饰当前受控动作（或“严禁 A 或 B”并列禁令）且无正向提议时才视为安全否定。"""
    last_neg_end = -1
    for nm in _NEGATED_ACTION_RE.finditer(prefix):
        last_neg_end = max(last_neg_end, nm.end())
    for am in _DIRECT_AVOID_ACTION_RE.finditer(prefix):
        # “避免/防止”必须紧邻受控动作（<=3 字，如“避免延长/防止低价”），排除“避免丢客…”目的状语
        if (len(prefix) - am.end()) <= 3:
            last_neg_end = max(last_neg_end, am.end())
    if last_neg_end < 0:
        return False
    tail_after_neg = prefix[last_neg_end:]
    if _POSITIVE_PROPOSAL_RE.search(tail_after_neg) is not None:
        return False
    if _NEG_MODIFIER_ONLY_RE.fullmatch(tail_after_neg) is not None:
        return True
    coord_parts = re.split(r"(?:或者|或|以及|及)", tail_after_neg)
    if len(coord_parts) >= 2 and _NEG_MODIFIER_ONLY_RE.fullmatch(coord_parts[-1]) is not None:
        return all(_is_controlled_action_span(p) for p in coord_parts[:-1])
    return False


def _current_shanghai_date() -> date:
    return datetime.now(_SH_TZ).date()


def detect_company_rule_action_conflicts(
    segments: Sequence[str],
    rule_source: Sequence[Any],
) -> tuple[str, ...]:
    """核对候选建议/追问/动作文本是否触犯当前生效公司规则禁令（支持可复验流程特例豁免）。"""
    active_bans: set[str] = set()
    exempt_families_hist: set[str] = set()
    exempt_families_today: set[str] = set()
    today_dt = _current_shanghai_date()

    for it in rule_source:
        kind = getattr(it, "kind", None)
        if kind == "process_exception":
            exc_code = _extract_structured_exception_code(it)
            if not exc_code:
                continue
            expired_today = _exception_expired_for_today(it, today_dt)
            for fam_id, _r_pat, _p_pat in _CONTROLLED_ACTION_FAMILIES:
                if exc_code in _APPROVED_EXEMPTION_CODES_BY_FAMILY.get(fam_id, frozenset()):
                    exempt_families_hist.add(fam_id)
                    if not expired_today:
                        exempt_families_today.add(fam_id)
            continue
        if kind != "company_rule":
            continue
        raw_blob = f"{getattr(it, 'title', '')}。{getattr(it, 'summary', '')}"
        norm_blob = normalize_for_forbidden_scan(unicodedata.normalize("NFKC", raw_blob))
        for cl in _CLAUSE_SPLIT_RE.split(norm_blob):
            if not cl or not _PROHIBITION_CUE_RE.search(cl):
                continue
            for fam_id, rule_pat, _p_pat in _CONTROLLED_ACTION_FAMILIES:
                if rule_pat.search(cl):
                    active_bans.add(fam_id)

    if not active_bans:
        return ()

    hit_families: list[str] = []
    for seg in segments:
        if not seg:
            continue
        norm_seg = normalize_for_forbidden_scan(unicodedata.normalize("NFKC", seg))
        for sent in _SENTENCE_SPLIT_RE.split(norm_seg):
            if not sent:
                continue
            sent_is_today_action = bool(_TODAY_ACTION_ANCHOR_RE.search(sent))
            enforced_bans = active_bans - (
                exempt_families_today if sent_is_today_action else exempt_families_hist
            )
            if not enforced_bans:
                continue
            subclauses = [sc for sc in _SUBCLAUSE_SPLIT_RE.split(sent) if sc]
            sent_has_audit_inquiry = False
            for cl in subclauses:
                clause_has_inquiry = bool(_AUDIT_INQUIRY_RE.search(cl))
                inherited_audit_inquiry = bool(
                    sent_has_audit_inquiry
                    and _DISJUNCTIVE_AUDIT_CONT_RE.search(cl)
                    and not _PROPOSAL_CUE_RE.search(cl)
                )
                for fam_id, _r_pat, prop_pat in _CONTROLLED_ACTION_FAMILIES:
                    if fam_id not in enforced_bans:
                        continue
                    for m in prop_pat.finditer(cl):
                        prefix = cl[: m.start()]
                        if _is_predicate_safely_negated(prefix):
                            continue
                        if _AUDIT_INQUIRY_RE.search(prefix) or inherited_audit_inquiry:
                            continue
                        if _VIOLATION_LABEL_SUFFIX_RE.search(
                            prefix
                        ) and not _PROPOSAL_CUE_RE.search(prefix):
                            continue
                        if (
                            _FACTUAL_ORDER_OBS_RE.search(prefix) or _FACTUAL_ORDER_OBS_RE.search(cl)
                        ) and not _PROPOSAL_CUE_RE.search(cl):
                            continue
                        if fam_id not in hit_families:
                            hit_families.append(fam_id)
                if clause_has_inquiry:
                    sent_has_audit_inquiry = True
    return tuple(hit_families)


@dataclass(frozen=True)
class OutputVerificationResult:
    ok: bool
    violations: tuple[str, ...]
    conflict_surface_required: bool
    conflict_surfaced: bool


def _iter_string_leaves(obj: Any, prefix: str = "") -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if isinstance(obj, str):
        if obj:
            out.append((prefix or "root", obj))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            sub_p = f"{prefix}.{k}" if prefix else str(k)
            out.extend(_iter_string_leaves(v, sub_p))
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            out.extend(_iter_string_leaves(item, f"{prefix}[{idx}]"))
    return out


def inspect_advisor_output(
    response: AdvisorChatResponse,
    *,
    viewer_role: str,
    effective_role: str,
    skip_text_scan: bool = False,
    authoritative_company_rules: Sequence[Any] | None = None,
) -> OutputVerificationResult:
    """对参谋响应执行纯确定性三道出口校验（零副作用，可单测与审计复用）。"""
    violations: list[str] = []
    vr = (viewer_role or "").strip().lower()
    er = (effective_role or "").strip().lower()

    # 1) 视角边界核验：同时校验敏感度集合子集 + 显式角色层级（阻断 finance -> boss）
    vr_clear = clearance_for_role(vr)
    er_clear = clearance_for_role(er)
    vr_rank = _ROLE_HIERARCHY_RANK.get(vr, -1)
    er_rank = _ROLE_HIERARCHY_RANK.get(er, 99)
    if not vr_clear or not er_clear or not er_clear.issubset(vr_clear) or er_rank > vr_rank:
        vr_labels = sorted(s.value for s in vr_clear)
        er_labels = sorted(s.value for s in er_clear)
        violations.append(
            f"输出视角越权：认证岗位 {vr}({vr_labels}) "
            f"不得输出高敏或更高层级岗位 {er}({er_labels}) 内容"
        )
    if response.role_ontology_id and response.role_ontology_id != normalize_role_id(er):
        violations.append(
            f"角色本体标识不一致：响应声明 {response.role_ontology_id}，"
            f"实际生效 {normalize_role_id(er)}"
        )

    # 2) 全响应递归字符串扫雷（仅当服务端显式声明 skip_text_scan=True 时豁免拒答/帮助文案）
    pat = ROLE_FORBIDDEN_TEXT_PATTERNS.get(er)
    if pat is not None and not skip_text_scan:
        dumped = response.model_dump(mode="json")
        # 剔除系统元信息 disclosure 中标准权限边界声明前，先全量检查除纯拒绝披露外的所有字符串
        for field_path, blob in _iter_string_leaves(dumped):
            # 跳过纯标识符字段（如 intent / engine_mode / role_ontology_id）
            if field_path in {"role", "role_ontology_id", "intent", "engine_mode", "scope_label"}:
                continue
            decoded_blob = unquote(blob) if "%" in blob else blob
            m = pat.search(blob) or pat.search(normalize_for_forbidden_scan(blob))
            if m is None and decoded_blob != blob:
                m = pat.search(decoded_blob) or pat.search(
                    normalize_for_forbidden_scan(decoded_blob)
                )
            if m is not None:
                violations.append(f"岗位 {er} 输出字段 {field_path} 命中禁词「{m.group(0)}」")

    if er == "sales":
        for i, item in enumerate(response.judgment_context):
            if item.kind == "process_exception":
                violations.append(f"业务员输出 knowledge[{i}] 严禁暴露流程特例白名单详情")

    # 3) 红线冲突显式呈现核验
    has_conflict = any(it.conflict_flag for it in response.judgment_context)
    conflict_surfaced = True
    if has_conflict:
        # WO-49 K08：公司规矩摘要自带「冲突/底线」字样不再当作回复层已提醒——
        # 云端/自配模型结论必须由 reply 或 disclosure 本身明确提示风险；
        # 本机确定性结论保留历史判定（摘要即本机随卡片渲染的冲突提醒）。
        if response.engine_mode in _CLOUD_ASSEMBLED_MODES:
            combined = f"{response.reply} {response.disclosure}"
        else:
            combined = " ".join(
                [
                    response.reply,
                    response.disclosure,
                    *(it.summary for it in response.judgment_context if it.conflict_flag),
                ]
            )
        conflict_surfaced = any(
            kw in combined
            for kw in ("冲突", "红线", "底线", "违背", "偏离", "告警", "预警", "超标")
        )
        if not conflict_surfaced:
            violations.append("命中公司红线冲突但输出未包含任何风险/冲突提示词")
    if not skip_text_scan and response.engine_mode != "permission_denied":
        # 规则即使尚未被当前实数触发，明确禁止的行动也不得进入正文、要点、追问或动作按钮。
        # 优先使用水化阶段保留的完整未截断权威禁令集（含可复验特例），防止第 3 条或 300 字后漏检。
        if authoritative_company_rules is not None:
            rule_source: Sequence[Any] = authoritative_company_rules
        else:
            attached = getattr(response, "_authoritative_company_rules", None)
            rule_source = (
                attached
                if attached is not None
                else tuple(
                    it
                    for it in response.judgment_context
                    if it.kind in {"company_rule", "process_exception"}
                )
            )
        if rule_source:
            action_targets: list[str] = []
            for a in response.actions:
                if a.target:
                    action_targets.append(a.target)
                    dec_t = unquote(a.target)
                    if dec_t != a.target:
                        action_targets.append(dec_t)
            suggestion_prompts: list[str] = []
            for s_it in response.suggestions:
                if s_it.prompt:
                    suggestion_prompts.append(s_it.prompt)
                    dec_p = unquote(s_it.prompt)
                    if dec_p != s_it.prompt:
                        suggestion_prompts.append(dec_p)
            expandable_texts = [
                f"{it.title}。{it.summary}"
                for it in response.judgment_context
                if it.kind not in {"company_rule", "process_exception"}
            ]
            cta_texts = (
                [str(response.cloud_cta.get("message") or "")]
                if isinstance(response.cloud_cta, dict)
                else []
            )
            candidate_segments = [
                response.reply,
                *response.bullets,
                *(m.sub for m in response.metrics if m.sub),
                *(s.label for s in response.suggestions),
                *suggestion_prompts,
                *(a.label for a in response.actions),
                *action_targets,
                *expandable_texts,
                *cta_texts,
            ]
            hit_fams = detect_company_rule_action_conflicts(candidate_segments, rule_source)
            if hit_fams:
                violations.append("行动建议与公司规则冲突，已拦截并回退本机结论")

    return OutputVerificationResult(
        ok=len(violations) == 0,
        violations=tuple(violations),
        conflict_surface_required=has_conflict,
        conflict_surfaced=conflict_surfaced,
    )


_STORED_FIN_NUM_RE = re.compile(
    r"(?P<sign>[+-])?\s*(?P<curr>¥|￥)\s*(?P<cnum>\d+(?:,\d{3})*(?:\.\d+)?)\s*(?P<cscale>亿|万)?"
    r"|(?P<sign2>[+-])?\s*(?P<unum>\d+(?:,\d{3})*(?:\.\d+)?)\s*"
    r"(?P<unit>亿元|万元|个百分点|百分点|个点|亿|万|%|元|块)"
)
_STORED_FOREIGN_CURR_RE = re.compile(
    r"(?:(?:\$|€|£)\s*\d|\d+(?:,\d{3})*(?:\.\d+)?\s*"
    r"(?:美元|美金|港元|港币|欧元|日元|日圆|英镑|韩元|USD|HKD|EUR|JPY|GBP))"
)
_STORED_METRIC_FAMILY_SPECS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("gross_margin", re.compile(r"(?:毛利率|利润率)")),
    ("gross_profit", re.compile(r"(?:毛利(?:一|二|额)?|利润|净利)")),
    ("return_rate", re.compile(r"(?:退货率|销退率)")),
    ("returns", re.compile(r"(?:退货(?:额|金额)?|销退(?:额|金额)?)")),
    ("gross_sales", re.compile(r"(?:退前毛销|毛销(?:售)?(?:额)?)")),
    ("net_sales", re.compile(r"(?:净销(?:售)?(?:额)?|销售额|营业额|营收)")),
    ("receivables", re.compile(r"(?:应收(?:账款|余额|款|额)?|欠款(?:额|余额)?)")),
    ("collection", re.compile(r"(?:回款(?:额|金额)?|收款(?:额|金额)?)")),
    ("expenses", re.compile(r"(?:费用(?:额|率)?|费销比)")),
    ("rebate", re.compile(r"(?:返利(?:额|金额|率)?)")),
    ("inventory", re.compile(r"(?:库存(?:额|估值)?|在库(?:总)?估值)")),
)
_STORED_OBSERVED_UP_RE = re.compile(
    r"(?:明显反弹|大幅反弹|强劲反弹|已反弹|止跌回升|由跌转涨|扭跌为涨|"
    r"(?:环比|同比|较上期|较上月)(?:上涨|上升|增长|回升|反弹|走高)|"
    r"(?:净?销售(?:额)?|营收|毛利)(?:明显|大幅|显著|持续|已经|已)(?:反弹|上涨|上升|增长|回升|走强|翻倍))"
)
_STORED_OBSERVED_DOWN_RE = re.compile(
    r"(?:由涨转跌|冲高回落|"
    r"(?:环比|同比|较上期|较上月)(?:下降|下跌|下滑|回落|缩水|暴跌)|"
    r"(?:净?销售(?:额)?|营收|毛利)(?:明显|大幅|显著|持续|已经|已)(?:下降|下跌|下滑|回落|缩水|萎缩|暴跌))"
)
_STORED_ACTION_OR_GOAL_PREFIX_RE = re.compile(
    r"(?:【优先动作】|【边界提示】|预期[:：]|建议|需要|争取|力争|旨在|若|如果|待核|是否)"
)


def _extract_fin_quantities(blob: str) -> list[tuple[str, Decimal]]:
    out: list[tuple[str, Decimal]] = []
    norm = unicodedata.normalize("NFKC", str(blob or ""))
    for m in _STORED_FIN_NUM_RE.finditer(norm):
        if m.group("curr"):
            raw = m.group("cnum").replace(",", "")
            sign = m.group("sign") or ""
            scale = m.group("cscale") or ""
            kind = "yuan"
        else:
            raw = m.group("unum").replace(",", "")
            sign = m.group("sign2") or ""
            unit = m.group("unit") or ""
            if unit == "%":
                kind = "pct"
                scale = ""
            elif unit in {"百分点", "个百分点", "个点"}:
                kind = "pp"
                scale = ""
            else:
                kind = "yuan"
                scale = "亿" if "亿" in unit else ("万" if "万" in unit else "")
        try:
            dec = Decimal(raw)
        except InvalidOperation:
            continue
        if sign == "-":
            dec = -dec
        if scale == "亿":
            dec *= Decimal(100_000_000)
        elif scale == "万":
            dec *= Decimal(10_000)
        out.append((kind, dec))
    return out


def _detect_stored_metric_family(text_in: str) -> str | None:
    best_fam: str | None = None
    best_pos = -1
    for fam, pat in _STORED_METRIC_FAMILY_SPECS:
        for m in pat.finditer(text_in):
            if m.end() >= best_pos:
                best_pos = m.end()
                best_fam = fam
    return best_fam


def _build_stored_evidence_context(
    resp: AdvisorChatResponse,
    fallback_draft: AdvisorChatResponse | None,
) -> tuple[str, list[tuple[str, Decimal]], dict[str, list[Decimal]], set[str]]:
    local_bullets = [b for b in resp.bullets if str(b).startswith("【本机核验】")]
    src_metrics = fallback_draft.metrics if fallback_draft is not None else resp.metrics
    evidence_texts: list[str] = [*local_bullets]
    for m in src_metrics:
        # 仅当 m.sub 不含句子级断定或矛盾金额时才纳入证据池；m.label + m.value + m.signal 始终权威
        evidence_texts.extend([m.label, m.value])
        if m.signal is not None and m.signal.delta is not None:
            evidence_texts.append(f"{m.signal.delta}%")
        if fallback_draft is not None and m.sub:
            evidence_texts.append(m.sub)
        elif m.sub:
            # 仅保留指标卡副文中的百分率（如“环比 -20.0%”），绝不把副文自由文本或元金额当自证来源！
            for k_sub, v_sub in _extract_fin_quantities(m.sub):
                if k_sub in {"pct", "pp"}:
                    evidence_texts.append(f"{v_sub}%" if k_sub == "pct" else f"{v_sub}个百分点")
    if fallback_draft is not None:
        evidence_texts.extend([fallback_draft.reply, *fallback_draft.bullets])
    grounded_corpus = " ".join(t for t in evidence_texts if t)
    allowed_vals = _extract_fin_quantities(grounded_corpus)

    cur_yuan_by_fam: dict[str, list[Decimal]] = {}
    for m in src_metrics:
        lbl = str(m.label or "")
        fam = _detect_stored_metric_family(lbl)
        if fam:
            vals = [v for k, v in _extract_fin_quantities(m.value) if k == "yuan"]
            if vals:
                cur_yuan_by_fam.setdefault(fam, []).extend(vals)
    for lb in local_bullets:
        for cl in (c.strip() for c in re.split(r"[。；，,;！？!\n]+", lb) if c.strip()):
            if re.search(r"(?:多卖|少卖|增加|减少|差额|上期|上月|基期)", cl):
                continue
            fam = _detect_stored_metric_family(cl)
            if fam:
                vals = [v for k, v in _extract_fin_quantities(cl) if k == "yuan"]
                if vals:
                    cur_yuan_by_fam.setdefault(fam, []).extend(vals)

    verified_dirs: set[str] = set()
    for m in src_metrics:
        if m.signal is not None and m.signal.delta is not None:
            if m.signal.delta > 0:
                verified_dirs.add("up")
            elif m.signal.delta < 0:
                verified_dirs.add("down")
            else:
                verified_dirs.add("flat")
        sub_txt = str(m.sub or "")
        if re.search(r"(?:环比|同比)\s*\+\d|(?:增长|上涨|上升|多卖)", sub_txt):
            verified_dirs.add("up")
        if re.search(r"(?:环比|同比)\s*-\d|(?:下降|下跌|下滑|少卖)", sub_txt):
            verified_dirs.add("down")
    for lb in [*local_bullets, *([fallback_draft.reply] if fallback_draft is not None else [])]:
        if re.search(r"(?:环比|同比)[^。；，,]{0,6}(?:增长|上涨|上升|\+\d)|多卖了?\s*[¥￥\d]", lb):
            verified_dirs.add("up")
        if re.search(r"(?:环比|同比)[^。；，,]{0,6}(?:下降|下跌|下滑|-\d)|少卖了?\s*[¥￥\d]", lb):
            verified_dirs.add("down")

    return grounded_corpus, allowed_vals, cur_yuan_by_fam, verified_dirs


def _surface_segment_matches_evidence(
    raw_seg: str,
    *,
    grounded_corpus: str,
    allowed_vals: list[tuple[str, Decimal]],
    cur_yuan_by_fam: dict[str, list[Decimal]],
    verified_dirs: set[str],
    own_metric_yuan: list[Decimal] | None = None,
) -> bool:
    from shangmao.api import ai_advisor as _ai_adv

    raw_s = str(raw_seg or "")
    # 若含 URL 百分号编码（如 %E5%85%88），须先解码再提取数值（防 UTF-8 字节 85%E6 误当 85%）
    decoded_s = unquote(raw_s) if re.search(r"%[0-9A-Fa-f]{2}", raw_s) else raw_s
    candidates = [decoded_s]

    eff_allowed = list(allowed_vals)
    if own_metric_yuan:
        eff_allowed.extend(("yuan", v) for v in own_metric_yuan)

    for seg_variant in candidates:
        clean_seg = unicodedata.normalize("NFKC", seg_variant).strip()
        if not clean_seg:
            continue
        # 若是 URL（如 /v2?prompt=...），同时提取查询串之后的人类文本做语义句子核验
        prose_probe = (
            clean_seg.split("=", 1)[1]
            if ("?prompt=" in clean_seg or "&prompt=" in clean_seg)
            else clean_seg
        )
        if _STORED_FOREIGN_CURR_RE.search(prose_probe):
            return False
        if _ai_adv.text_has_ungrounded_certainty_or_cause(prose_probe, grounded_corpus):
            return False

        for kind, val in _extract_fin_quantities(prose_probe):
            tol = (
                Decimal("50")
                if (kind == "yuan" and abs(val) >= Decimal("10000"))
                else (Decimal("0.05") if kind == "yuan" else Decimal("0.15"))
            )
            if not any(
                ak == kind and (abs(av - val) <= tol or abs(abs(av) - abs(val)) <= tol)
                for ak, av in eff_allowed
            ):
                return False

        for cl in (c.strip() for c in re.split(r"[。；，,;！？!\n]+", prose_probe) if c.strip()):
            # 1) 本期显式指标族与金额核对（防“本期毛利 ¥300”冒用“本期净销售 ¥300”，G13c/G15）
            if re.search(r"(?:本期|当期|本月|期间)", cl) and not re.search(
                r"(?:多卖|少卖|增加|减少|差额)", cl
            ):
                cl_yuan = [v for k, v in _extract_fin_quantities(cl) if k == "yuan"]
                if cl_yuan:
                    fam = _detect_stored_metric_family(cl)
                    if fam is not None:
                        fam_vals = cur_yuan_by_fam.get(fam)
                        if not fam_vals:
                            return False
                        for val in cl_yuan:
                            v_tol = (
                                Decimal("50") if abs(val) >= Decimal("10000") else Decimal("0.05")
                            )
                            if not any(abs(fv - val) <= v_tol for fv in fam_vals):
                                return False
            elif re.search(r"(?:上期|上月|上个月|基期)", cl):
                cl_yuan_base = [v for k, v in _extract_fin_quantities(cl) if k == "yuan"]
                if cl_yuan_base and not re.search(
                    r"(?:上期|上月|上个月|基期|环比|同比)", grounded_corpus
                ):
                    return False

            # 2) 涨跌趋势断言核对：无比较期证据或与已知涨跌相反时拒绝（覆盖 G15d“净销售明显反弹。”）
            if not _STORED_ACTION_OR_GOAL_PREFIX_RE.search(cl):
                claims_up = bool(_STORED_OBSERVED_UP_RE.search(cl))
                claims_down = bool(_STORED_OBSERVED_DOWN_RE.search(cl))
                if claims_up and "up" not in verified_dirs:
                    return False
                if claims_down and "down" not in verified_dirs:
                    return False
    return True


def _verify_stored_prose_against_evidence(
    resp: AdvisorChatResponse,
    fallback_draft: AdvisorChatResponse | None,
) -> bool:
    """全六面（reply、bullets、metrics.sub、suggestions、actions）复核已存响应与本机证据一致性。"""
    grounded_corpus, allowed_vals, cur_yuan_by_fam, verified_dirs = _build_stored_evidence_context(
        resp, fallback_draft
    )
    non_local_bullets = [b for b in resp.bullets if not str(b).startswith("【本机核验】")]
    for seg in [resp.reply, *non_local_bullets]:
        if not _surface_segment_matches_evidence(
            seg,
            grounded_corpus=grounded_corpus,
            allowed_vals=allowed_vals,
            cur_yuan_by_fam=cur_yuan_by_fam,
            verified_dirs=verified_dirs,
        ):
            return False
    for m in resp.metrics:
        if m.sub:
            own_yuan = [v for k, v in _extract_fin_quantities(m.value) if k == "yuan"]
            if not _surface_segment_matches_evidence(
                m.sub,
                grounded_corpus=grounded_corpus,
                allowed_vals=allowed_vals,
                cur_yuan_by_fam=cur_yuan_by_fam,
                verified_dirs=verified_dirs,
                own_metric_yuan=own_yuan,
            ):
                return False
    for s_it in resp.suggestions:
        for s_field in (s_it.label, s_it.prompt):
            if s_field and not _surface_segment_matches_evidence(
                s_field,
                grounded_corpus=grounded_corpus,
                allowed_vals=allowed_vals,
                cur_yuan_by_fam=cur_yuan_by_fam,
                verified_dirs=verified_dirs,
            ):
                return False
    for a_it in resp.actions:
        for a_field in (a_it.label, a_it.target):
            if a_field and not _surface_segment_matches_evidence(
                a_field,
                grounded_corpus=grounded_corpus,
                allowed_vals=allowed_vals,
                cur_yuan_by_fam=cur_yuan_by_fam,
                verified_dirs=verified_dirs,
            ):
                return False
    return True


def _synthesize_safe_local_fallback_from_metrics(resp: AdvisorChatResponse) -> AdvisorChatResponse:
    """历史记录缺少 fallback_draft 且任意展示面失真时，剥离全六面失真内容并回退至本机指标事实。"""
    grounded_corpus, allowed_vals, cur_yuan_by_fam, verified_dirs = _build_stored_evidence_context(
        resp, None
    )
    safe_metrics = []
    for m in resp.metrics:
        own_yuan = [v for k, v in _extract_fin_quantities(m.value) if k == "yuan"]
        if m.sub and not _surface_segment_matches_evidence(
            m.sub,
            grounded_corpus=grounded_corpus,
            allowed_vals=allowed_vals,
            cur_yuan_by_fam=cur_yuan_by_fam,
            verified_dirs=verified_dirs,
            own_metric_yuan=own_yuan,
        ):
            safe_metrics.append(m.model_copy(update={"sub": ""}))
        else:
            safe_metrics.append(m)
    safe_suggestions = [
        s_it
        for s_it in resp.suggestions
        if all(
            not sf
            or _surface_segment_matches_evidence(
                sf,
                grounded_corpus=grounded_corpus,
                allowed_vals=allowed_vals,
                cur_yuan_by_fam=cur_yuan_by_fam,
                verified_dirs=verified_dirs,
            )
            for sf in (s_it.label, s_it.prompt)
        )
    ]
    safe_actions = [
        a_it
        for a_it in resp.actions
        if all(
            not af
            or _surface_segment_matches_evidence(
                af,
                grounded_corpus=grounded_corpus,
                allowed_vals=allowed_vals,
                cur_yuan_by_fam=cur_yuan_by_fam,
                verified_dirs=verified_dirs,
            )
            for af in (a_it.label, a_it.target)
        )
    ]
    local_bullets = [b for b in resp.bullets if str(b).startswith("【本机核验】")]
    if local_bullets:
        safe_reply = str(local_bullets[0]).removeprefix("【本机核验】").strip()
    elif safe_metrics:
        parts = [
            f"{m.label} {m.value}" + (f"（{m.sub}）" if m.sub else "")
            for m in safe_metrics
            if m.label and m.value
        ]
        safe_reply = (
            f"按本机账本核对：{'；'.join(parts)}。"
            if parts
            else "已剥离未通过复核的历史正文，请参考本机账本指标或重新提问。"
        )
    else:
        safe_reply = "原缓存或记录缺少关键本机账本证据，已移除已核验标记并仅保留允许的本机信息。"
    return resp.model_copy(
        update={
            "engine_mode": "deterministic",
            "reply": safe_reply,
            "bullets": local_bullets,
            "metrics": safe_metrics,
            "suggestions": safe_suggestions,
            "actions": safe_actions,
        }
    )


def _strip_prohibited_interactive_items(
    resp: AdvisorChatResponse,
    *,
    effective_role: str,
    rule_source: Sequence[Any],
) -> AdvisorChatResponse:
    """剔除响应中触犯当前公司规则禁令或岗位敏感词的按钮、追问、要点、指标说明与可展开卡片。"""
    er = (effective_role or "").strip().lower()
    pat = ROLE_FORBIDDEN_TEXT_PATTERNS.get(er)

    def _seg_bad(texts: Sequence[str]) -> bool:
        expanded: list[str] = []
        for t in texts:
            if not t:
                continue
            expanded.append(t)
            if "%" in t:
                dt = unquote(t)
                if dt != t:
                    expanded.append(dt)
        if rule_source and detect_company_rule_action_conflicts(expanded, rule_source):
            return True
        if pat is not None:
            for s_txt in expanded:
                if pat.search(s_txt) or pat.search(normalize_for_forbidden_scan(s_txt)):
                    return True
        return False

    clean_metrics = [
        (m.model_copy(update={"sub": ""}) if (m.sub and _seg_bad([m.sub])) else m)
        for m in resp.metrics
    ]
    clean_bullets = [b for b in resp.bullets if not _seg_bad([b])]
    clean_suggestions = [s for s in resp.suggestions if not _seg_bad([s.label, s.prompt])]
    clean_actions = [a for a in resp.actions if not _seg_bad([a.label, a.target])]
    clean_jctx = [
        it
        for it in resp.judgment_context
        if not (er == "sales" and it.kind == "process_exception")
        and (
            it.kind in {"company_rule", "process_exception"} or not _seg_bad([it.title, it.summary])
        )
    ]
    reply_txt = resp.reply
    if _seg_bad([reply_txt]):
        reply_txt = (
            "按最新公司规则与权限复核，受限建议已拦截，仅保留当前允许的本机账本指标与核查项。"
        )
    return resp.model_copy(
        update={
            "reply": reply_txt,
            "metrics": clean_metrics,
            "bullets": clean_bullets,
            "suggestions": clean_suggestions,
            "actions": clean_actions,
            "judgment_context": clean_jctx,
        }
    )


def finalize_advisor_response_for_delivery(
    response: AdvisorChatResponse,
    *,
    viewer_role: str,
    effective_role: str,
    skip_text_scan: bool = False,
    authoritative_company_rules: Sequence[Any] | None = None,
    refreshed_display_items: Sequence[Any] | None = None,
    fallback_draft: AdvisorChatResponse | None = None,
    require_verified_evidence: bool = False,
    is_cache_hit: bool = False,
    settled_credits: int | None = None,
    balance_credits: int | None = None,
    charge_disclosure_hint: str = "",
) -> AdvisorChatResponse:
    """全出口共用终局放行门（覆盖本机、润色、云端专家、BYOK、缓存命中及历史任务取回/恢复）。"""
    vr = (viewer_role or "").strip().lower()
    er = (effective_role or "").strip().lower()
    vr_clear = clearance_for_role(vr)
    er_clear = clearance_for_role(er)
    vr_rank = _ROLE_HIERARCHY_RANK.get(vr, -1)
    er_rank = _ROLE_HIERARCHY_RANK.get(er, 99)
    if not vr_clear or not er_clear or not er_clear.issubset(vr_clear) or er_rank > vr_rank:
        raise PermissionError(f"输出视角越权：认证岗位 {vr} 不得交付 {er} 内容")

    eff_skip_scan = bool(skip_text_scan or response.engine_mode == "permission_denied")
    rule_src: Sequence[Any] = (
        authoritative_company_rules
        if authoritative_company_rules is not None
        else (
            getattr(response, "_authoritative_company_rules", None)
            or getattr(fallback_draft, "_authoritative_company_rules", None)
            or tuple(
                it
                for it in response.judgment_context
                if it.kind in {"company_rule", "process_exception"}
            )
        )
    )

    missing_key_evidence = bool(
        require_verified_evidence
        and response.engine_mode in {"cloud_expert_verified", "byok_verified"}
        and (
            (not response.metrics and not response.doc_refs)
            or not _verify_stored_prose_against_evidence(response, fallback_draft)
        )
    )
    chk = inspect_advisor_output(
        response,
        viewer_role=vr,
        effective_role=er,
        skip_text_scan=eff_skip_scan,
        authoritative_company_rules=rule_src,
    )
    if not missing_key_evidence and chk.ok:
        return response

    base = (
        fallback_draft
        if fallback_draft is not None
        else (
            _synthesize_safe_local_fallback_from_metrics(response)
            if missing_key_evidence
            else response
        )
    )
    safe_mode = (
        "deterministic"
        if base.engine_mode in {"cloud_expert_verified", "byok_verified", "llm_verified"}
        else base.engine_mode
    )
    cleaned = _strip_prohibited_interactive_items(
        base.model_copy(
            update={
                "engine_mode": safe_mode,
                "cloud_cache_hit": False,
                "cloud_cta": None,
                **({"route_decision": "local_free"} if is_cache_hit else {}),
            }
        ),
        effective_role=er,
        rule_source=rule_src,
    )
    if refreshed_display_items is not None:
        cleaned = cleaned.model_copy(
            update={
                "judgment_context": [
                    it
                    for it in refreshed_display_items
                    if getattr(it, "kind", "") != "industry_framing"
                    and not (er == "sales" and getattr(it, "kind", "") == "process_exception")
                ]
            }
        )

    if fallback_draft is None and response.engine_mode in _VERIFIED_DELIVERY_MODES:
        local_only_bullets = [
            b for b in cleaned.bullets if b.startswith(("【本机核验】", "[本机核验]"))
        ]
        cleaned = cleaned.model_copy(
            update={
                "reply": (
                    "按最新公司规则与账本证据复核，原模型建议已拦截，仅保留当前允许的本机指标与核查项。"
                    if not missing_key_evidence
                    else cleaned.reply
                ),
                "bullets": local_only_bullets,
            }
        )

    base_disc = fallback_draft.disclosure if fallback_draft is not None else "本机台账确定性复核"
    if is_cache_hit:
        reason_note = (
            "旧缓存缺少关键账本证据，已回退本机结论（未自动重新购买）"
            if missing_key_evidence
            else "原缓存建议与当前公司规则不符，已回退本机确定性结论（未自动重新购买）"
        )
    elif settled_credits is not None and settled_credits > 0:
        fee_part = charge_disclosure_hint or "已按账户明细结算，未重复扣费"
        reason_note = f"按当前公司规则与证据复核已回退本机确定性结论（{fee_part}）"
    else:
        reason_note = "按当前公司规则与证据复核已回退本机确定性结论"

    updates: dict[str, Any] = {
        "disclosure": f"{base_disc} · {reason_note}".strip(" ·"),
    }
    if any(it.conflict_flag for it in cleaned.judgment_context) and not any(
        kw in f"{cleaned.reply} {updates['disclosure']}"
        for kw in ("冲突", "红线", "底线", "违背", "偏离", "告警", "预警", "超标")
    ):
        updates["disclosure"] = f"{updates['disclosure']} · 注意：命中公司红线冲突，请核对规则依据"
    if settled_credits is not None:
        updates["cloud_credits_charged"] = max(0, int(settled_credits))
    if balance_credits is not None:
        updates["cloud_balance_credits"] = max(0, int(balance_credits))
    if response.cloud_actual_tier and settled_credits is not None:
        updates["cloud_actual_tier"] = response.cloud_actual_tier
    if response.cloud_trigger_source and settled_credits is not None:
        updates["cloud_trigger_source"] = response.cloud_trigger_source

    final_resp = cleaned.model_copy(update=updates)
    verify_advisor_output(
        final_resp,
        viewer_role=vr,
        effective_role=er,
        skip_text_scan=bool(skip_text_scan or final_resp.engine_mode == "permission_denied"),
        authoritative_company_rules=rule_src,
    )
    return final_resp


def verify_advisor_output(
    response: AdvisorChatResponse,
    *,
    viewer_role: str,
    effective_role: str,
    skip_text_scan: bool = False,
    authoritative_company_rules: Sequence[Any] | None = None,
) -> OutputVerificationResult:
    """Fail-Closed 参谋出口校验门：任何权限或敏感词违规直接抛 PermissionError。"""
    res = inspect_advisor_output(
        response,
        viewer_role=viewer_role,
        effective_role=effective_role,
        skip_text_scan=skip_text_scan,
        authoritative_company_rules=authoritative_company_rules,
    )
    if not res.ok:
        raise PermissionError(f"参谋输出本体校验拦截：{'；'.join(res.violations)}")
    return res
