"""V2.0 参数治理核：最小核参数注册表、8 条 Config Lint 阻断、能力位滞回与角色解释单。"""

from shangmao.v2_config.compiler import (
    CapabilityState,
    CompiledConfig,
    ConfigCandidate,
    ConfigLintError,
    LintViolation,
    compile_config,
    derive_capability_bits,
    load_v2_config_or_none,
    render_explanation_sheet,
    run_config_lint,
    write_lock_file,
)
from shangmao.v2_config.registry import (
    MAX_PARAMS_PER_BEHAVIOR_FAMILY,
    NEVER_GUESS_FIELDS,
    PRECEDENCE_LAYERS,
    SAFETY_FLOOR_IDS,
    ParamRegistry,
    ParamSpec,
    load_param_registry,
)

__all__ = [
    "MAX_PARAMS_PER_BEHAVIOR_FAMILY",
    "NEVER_GUESS_FIELDS",
    "PRECEDENCE_LAYERS",
    "SAFETY_FLOOR_IDS",
    "CapabilityState",
    "CompiledConfig",
    "ConfigCandidate",
    "ConfigLintError",
    "LintViolation",
    "ParamRegistry",
    "ParamSpec",
    "compile_config",
    "derive_capability_bits",
    "load_param_registry",
    "load_v2_config_or_none",
    "render_explanation_sheet",
    "run_config_lint",
    "write_lock_file",
]
