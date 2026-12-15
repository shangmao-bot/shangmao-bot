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
from typing import Any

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

# WO-49 K08：云端/自配模型组装结论走最严出口口径——规矩摘要自带「冲突」字样不再视为已提醒
_CLOUD_ASSEMBLED_MODES: frozenset[str] = frozenset({"cloud_expert_verified", "byok_verified"})

# 同一动作模式同时核对本地禁令和候选提议。规则文本不加入云端请求。
_RULE_ACTION_PROFILES = (
    r"(?:延长|放宽|加长|拉长)[^。;，,]{0,6}(?:账期|信用期|回款期)",
    r"(?:放松|放宽|提高|扩大)[^。;，,]{0,5}(?:授信|信用额度)",
    r"(?:开放|开启|恢复|批准|扩大|允许)[^。;，,]{0,6}(?:赊销|挂账|赊欠)",
    r"(?:垫资|垫款|代垫|先垫付)",
    r"(?:降价|破价|亏本|赔本|低于(?:单位)?成本价销售)",
)
_FORBIDDEN = r"(?:禁止|严禁|不得|不允许|不许|不可)[^。;，,]{0,12}"
_NEGATED = r"(?<!禁止)(?<!严禁)(?<!不得)(?<!不)(?<!不要)(?<!避免)(?<!停止)(?<!拒绝)"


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
            m = pat.search(blob) or pat.search(normalize_for_forbidden_scan(blob))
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
    if response.engine_mode in _CLOUD_ASSEMBLED_MODES:
        # 规则即使尚未被当前实数触发，明确禁止的行动也不得作为新建议。
        # 优先使用水化阶段保留的完整未截断权威禁令集，防止第 3 条以后红线被展示截断丢弃。
        if authoritative_company_rules is not None:
            rule_source: Sequence[Any] = authoritative_company_rules
        else:
            attached = getattr(response, "_authoritative_company_rules", None)
            rule_source = (
                attached
                if attached is not None
                else tuple(
                    it for it in response.judgment_context if it.kind == "company_rule"
                )
            )
        rules = "。".join(
            f"{getattr(it, 'title', '')}。{getattr(it, 'summary', '')}"
            for it in rule_source
            if getattr(it, "kind", None) == "company_rule"
        )
        if rules:
            proposed = "。".join([
                response.reply, *response.bullets,
                *(s.label for s in response.suggestions),
            ])
            rules = normalize_for_forbidden_scan(unicodedata.normalize("NFKC", rules))
            proposed = normalize_for_forbidden_scan(unicodedata.normalize("NFKC", proposed))
            if any(
                re.search(_FORBIDDEN + action, rules) and re.search(_NEGATED + action, proposed)
                for action in _RULE_ACTION_PROFILES
            ):
                violations.append("行动建议与公司规则冲突，已拦截并回退本机结论")

    return OutputVerificationResult(
        ok=len(violations) == 0,
        violations=tuple(violations),
        conflict_surface_required=has_conflict,
        conflict_surfaced=conflict_surfaced,
    )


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
