"""可复用「按机制找连接」诊断技能规范加载与校验器。

加载 configs_v2/diagnosis_skills/*.yaml，确保：
- 零修改 V1.2 configs/；
- 禁止 YAML 重复键与锚点别名；
- 强制校验目标决策、最短业务链、四维粒度、跨表防误合并规则、只读边界与固定五段输出契约。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

DEFAULT_DIAGNOSIS_SKILLS_DIR: Path = (
    Path(__file__).resolve().parents[3] / "configs_v2" / "diagnosis_skills"
)
DEFAULT_STOCKED_NOT_SELLING_SPEC: Path = (
    DEFAULT_DIAGNOSIS_SKILLS_DIR / "stocked_not_selling_v1.yaml"
)
DEFAULT_MECHANISM_CASES_PATH: Path = (
    DEFAULT_DIAGNOSIS_SKILLS_DIR / "mechanism_cases_simulated_v1.yaml"
)
DEFAULT_REGRESSION_CASES_PATH: Path = (
    DEFAULT_DIAGNOSIS_SKILLS_DIR / "regression_cases_v1.yaml"
)

_REQUIRED_OUTPUT_SECTIONS: frozenset[str] = frozenset(
    {
        "current_judgment",
        "case_evidence",
        "strongest_alternative",
        "priority_action",
        "next_verification_and_flip_conditions",
    }
)
_REQUIRED_GRAIN_DIMS: frozenset[str] = frozenset({"store", "sku_spec", "channel", "time_window"})


class DiagnosisSpecError(ValueError):
    """诊断技能或案例 YAML 契约校验失败时抛出。"""


class _NoDupYamlLoader(yaml.SafeLoader):
    def compose_node(
        self, parent: yaml.nodes.Node | None, index: Any
    ) -> yaml.nodes.Node | None:
        if self.check_event(yaml.AliasEvent):
            event = self.get_event()  # type: ignore[no-untyped-call]
            raise yaml.constructor.ConstructorError(
                "while composing a node",
                event.start_mark,
                "YAML aliases/anchors are forbidden in diagnosis skill specs",
                event.start_mark,
            )
        return super().compose_node(parent, index)


def _construct_no_dup_map(
    loader: yaml.SafeLoader, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for k_node, v_node in node.value:
        key = loader.construct_object(k_node, deep=deep)
        if key in mapping:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"duplicate YAML key: {key!r}",
                k_node.start_mark,
            )
        mapping[key] = loader.construct_object(v_node, deep=deep)
    return mapping


_NoDupYamlLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_no_dup_map,
)


def load_strict_yaml(path: Path) -> dict[str, Any]:
    try:
        raw_text = path.read_text(encoding="utf-8")
        parsed = yaml.load(raw_text, Loader=_NoDupYamlLoader)
    except (OSError, yaml.YAMLError) as exc:
        raise DiagnosisSpecError(f"无法读取诊断规范文件 {path.name}: {exc}") from exc
    if not isinstance(parsed, Mapping):
        raise DiagnosisSpecError(f"诊断规范文件 {path.name} 顶层必须为映射对象")
    return dict(parsed)


@dataclass(frozen=True)
class ChainStageSpec:
    stage_id: str
    label: str
    description: str
    primary_evidence_sources: tuple[str, ...]


@dataclass(frozen=True)
class FutureExtensionSpec:
    skill_id: str
    title: str
    status: str
    target_decision: str
    shortest_business_chain: tuple[str, ...]


@dataclass(frozen=True)
class MechanismSkillSpec:
    skill_id: str
    version: str
    status: str
    category: str
    title: str
    target_decision: str
    shortest_business_chain: tuple[ChainStageSpec, ...]
    required_grain_dimensions: tuple[str, ...]
    low_sales_ratio_threshold: Decimal
    normal_sales_ratio_floor: Decimal
    price_premium_alert_pct: Decimal
    read_only: bool
    auto_writeback_allowed: bool
    not_available_in_erp_v1: tuple[str, ...]
    future_extensions: tuple[FutureExtensionSpec, ...]
    retrieval_summary: str

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "version": self.version,
            "status": self.status,
            "category": self.category,
            "title": self.title,
            "target_decision": self.target_decision,
            "shortest_business_chain": [
                {
                    "stage_id": s.stage_id,
                    "label": s.label,
                    "description": s.description,
                    "primary_evidence_sources": list(s.primary_evidence_sources),
                }
                for s in self.shortest_business_chain
            ],
            "required_grain_dimensions": list(self.required_grain_dimensions),
            "read_only": self.read_only,
            "auto_writeback_allowed": self.auto_writeback_allowed,
            "not_available_in_erp_v1": list(self.not_available_in_erp_v1),
            "retrieval_summary": self.retrieval_summary,
            "future_extensions": [
                {
                    "skill_id": ext.skill_id,
                    "title": ext.title,
                    "status": ext.status,
                    "target_decision": ext.target_decision,
                    "shortest_business_chain": list(ext.shortest_business_chain),
                }
                for ext in self.future_extensions
            ],
        }


def load_skill_spec(path: Path | None = None) -> MechanismSkillSpec:
    target = path if path is not None else DEFAULT_STOCKED_NOT_SELLING_SPEC
    data = load_strict_yaml(target)

    for req in (
        "skill_id",
        "version",
        "status",
        "category",
        "title",
        "target_decision",
        "shortest_business_chain",
        "grain_contract",
        "field_contract",
        "read_only_boundary",
        "output_contract",
        "retrieval_contract",
    ):
        if req not in data:
            raise DiagnosisSpecError(f"{target.name}: 缺少必填字段 {req}")

    ro = data["read_only_boundary"]
    if not isinstance(ro, Mapping) or ro.get("read_only") is not True:
        raise DiagnosisSpecError(f"{target.name}: read_only_boundary.read_only 必须恒为 true")
    if ro.get("auto_writeback_allowed") is not False:
        raise DiagnosisSpecError(
            f"{target.name}: read_only_boundary.auto_writeback_allowed 必须恒为 false"
        )

    out_contract = data["output_contract"]
    if not isinstance(out_contract, Mapping):
        raise DiagnosisSpecError(f"{target.name}: output_contract 必须为对象")
    sec_set = set(out_contract.get("required_sections") or [])
    if not _REQUIRED_OUTPUT_SECTIONS.issubset(sec_set):
        raise DiagnosisSpecError(
            f"{target.name}: output_contract.required_sections 缺少固定五段"
        )
    if out_contract.get("allow_hold_no_action") is not True:
        raise DiagnosisSpecError(f"{target.name}: 必须允许在无证据改变决策时输出「先不处理」")

    grain_raw = data["grain_contract"]
    if not isinstance(grain_raw, Mapping):
        raise DiagnosisSpecError(f"{target.name}: grain_contract 必须为对象")
    req_dims = tuple(str(x) for x in (grain_raw.get("required_dimensions") or []))
    if not _REQUIRED_GRAIN_DIMS.issubset(set(req_dims)):
        raise DiagnosisSpecError(
            f"{target.name}: grain_contract.required_dimensions "
            "必须包含 store/sku_spec/channel/time_window"
        )

    raw_chain = data["shortest_business_chain"]
    if not isinstance(raw_chain, list) or len(raw_chain) < 3:
        raise DiagnosisSpecError(f"{target.name}: shortest_business_chain 至少需包含 3 个业务环节")
    stages: list[ChainStageSpec] = []
    for item in raw_chain:
        if not isinstance(item, Mapping):
            raise DiagnosisSpecError(f"{target.name}: 业务链节点必须为对象")
        stages.append(
            ChainStageSpec(
                stage_id=str(item["stage_id"]).strip(),
                label=str(item["label"]).strip(),
                description=str(item.get("description") or "").strip(),
                primary_evidence_sources=tuple(
                    str(s).strip() for s in (item.get("primary_evidence_sources") or [])
                ),
            )
        )

    thresholds = data.get("deterministic_thresholds") or {}
    if not isinstance(thresholds, Mapping):
        raise DiagnosisSpecError(f"{target.name}: deterministic_thresholds 必须为对象")

    field_contract = data["field_contract"]
    if not isinstance(field_contract, Mapping):
        raise DiagnosisSpecError(f"{target.name}: field_contract 必须为对象")
    not_in_erp = tuple(
        str(x).strip() for x in (field_contract.get("not_available_in_erp_v1") or [])
    )

    future_exts: list[FutureExtensionSpec] = []
    for ext in data.get("future_extensions") or []:
        if not isinstance(ext, Mapping):
            continue
        future_exts.append(
            FutureExtensionSpec(
                skill_id=str(ext["skill_id"]).strip(),
                title=str(ext["title"]).strip(),
                status=str(ext.get("status") or "planned_after_v1").strip(),
                target_decision=str(ext.get("target_decision") or "").strip(),
                shortest_business_chain=tuple(
                    str(c).strip() for c in (ext.get("shortest_business_chain") or [])
                ),
            )
        )

    retrieval = data["retrieval_contract"]
    retrieval_summary = (
        str(retrieval.get("summary") or "").strip() if isinstance(retrieval, Mapping) else ""
    )

    return MechanismSkillSpec(
        skill_id=str(data["skill_id"]).strip(),
        version=str(data["version"]).strip(),
        status=str(data["status"]).strip(),
        category=str(data["category"]).strip(),
        title=str(data["title"]).strip(),
        target_decision=str(data["target_decision"]).strip(),
        shortest_business_chain=tuple(stages),
        required_grain_dimensions=req_dims,
        low_sales_ratio_threshold=Decimal(
            str(thresholds.get("low_sales_ratio_threshold", "0.35"))
        ),
        normal_sales_ratio_floor=Decimal(str(thresholds.get("normal_sales_ratio_floor", "0.70"))),
        price_premium_alert_pct=Decimal(str(thresholds.get("price_premium_alert_pct", "15.0"))),
        read_only=True,
        auto_writeback_allowed=False,
        not_available_in_erp_v1=not_in_erp,
        future_extensions=tuple(future_exts),
        retrieval_summary=retrieval_summary,
    )


def list_registered_skills(skills_dir: Path | None = None) -> tuple[MechanismSkillSpec, ...]:
    base = skills_dir if skills_dir is not None else DEFAULT_DIAGNOSIS_SKILLS_DIR
    specs: list[MechanismSkillSpec] = []
    for path in sorted(base.glob("*_v*.yaml")):
        raw = load_strict_yaml(path)
        if "shortest_business_chain" in raw and "skill_id" in raw:
            specs.append(load_skill_spec(path))
    return tuple(specs)
