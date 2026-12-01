"""社区只读元本体（core_v1.yaml）加载与严格结构校验。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from shangmao.config import template_dir


class ObjectSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    group: str
    table: str
    natural_key: str
    description: str


class LinkSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_type: str
    to_type: str
    carrier: Literal["fk_only", "link_table_only", "coalesce_view"]
    target: str
    sales_visible: bool


class RequiresSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tables: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    optional_dimensions: list[str] = Field(default_factory=list)
    min_history_days: int = 0


class ConceptSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    description: str
    defaults: dict[str, Any] = Field(default_factory=dict)
    requires: RequiresSpec


class PrimitiveSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    fact_domain: str
    unit: str
    requires: RequiresSpec


class ScenarioSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: Literal["L1", "L2", "L3", "L4"]
    title: str
    allowed_roles: list[str]
    requires: RequiresSpec
    cards: list[str]


class CoreOntology(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str
    objects: dict[str, ObjectSpec]
    links: dict[str, LinkSpec]
    concepts: dict[str, ConceptSpec]
    primitives: dict[str, PrimitiveSpec]
    scenarios: dict[str, ScenarioSpec]


def core_ontology_path() -> Path:
    return template_dir() / "ontology" / "core_v1.yaml"


def load_core_ontology(path: Path | None = None) -> CoreOntology:
    target = path or core_ontology_path()
    raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    return CoreOntology.model_validate(raw)
