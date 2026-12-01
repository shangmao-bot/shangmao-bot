"""V2-WO-08 历史账套 What-If 只读试算沙盘（仅限 boss/finance，物理零写入）。"""

from shangmao.sandbox_whatif.engine import (
    WhatIfLevers,
    WhatIfSandboxReport,
    WhatIfScenarioRow,
    render_whatif_summary,
    run_historical_whatif_sandbox,
    run_whatif_simulation_pure,
)
from shangmao.sandbox_whatif.guard import (
    SANDBOX_ALLOWED_ROLES,
    SANDBOX_MANDATORY_BANNER,
    enforce_sandbox_role,
    require_sandbox_rls_readonly,
)

__all__ = [
    "SANDBOX_ALLOWED_ROLES",
    "SANDBOX_MANDATORY_BANNER",
    "WhatIfLevers",
    "WhatIfSandboxReport",
    "WhatIfScenarioRow",
    "enforce_sandbox_role",
    "render_whatif_summary",
    "require_sandbox_rls_readonly",
    "run_historical_whatif_sandbox",
    "run_whatif_simulation_pure",
]
