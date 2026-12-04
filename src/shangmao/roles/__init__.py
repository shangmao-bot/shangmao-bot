"""岗位确定性规则引擎与角色本体（Role Ontology）运行时契约。"""

from shangmao.roles.ontology import (
    PRIMARY_ROLE_IDS,
    VALID_JUDGMENT_DOMAINS,
    VALID_ROLE_IDS,
    RoleMandate,
    RoleOntology,
    RoleOntologyError,
    clear_role_ontology_cache,
    get_role_ontology,
    list_visible_role_ontologies,
    load_all_role_ontologies,
    load_role_ontology_file,
    normalize_role_id,
    resolve_effective_role_lens,
)
from shangmao.roles.ops import PolicyConflict, detect_policy_conflicts
from shangmao.roles.scm import StockCommitWarning, detect_stock_commit_gaps

__all__ = [
    "PRIMARY_ROLE_IDS",
    "VALID_JUDGMENT_DOMAINS",
    "VALID_ROLE_IDS",
    "PolicyConflict",
    "RoleMandate",
    "RoleOntology",
    "RoleOntologyError",
    "StockCommitWarning",
    "clear_role_ontology_cache",
    "detect_policy_conflicts",
    "detect_stock_commit_gaps",
    "get_role_ontology",
    "list_visible_role_ontologies",
    "load_all_role_ontologies",
    "load_role_ontology_file",
    "normalize_role_id",
    "resolve_effective_role_lens",
]
