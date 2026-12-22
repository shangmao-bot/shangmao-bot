"""商贸Bot CLI 命令处理器子包（按业务域拆分：admin_ops / data_ops / runtime_ops / v2）。

供 `shangmao.cli` 顶层注册与分发，本子包严禁反向导入 `shangmao.cli`。
"""

from __future__ import annotations

from shangmao.cli_cmds.admin_ops import (
    _requirement_applies,
    _run_create_shortcut_cmd,
    _run_open_cockpit_cmd,
    _run_update_cmd,
    _run_users_cmd,
    _UvicornSigRedactFilter,
    doctor,
)
from shangmao.cli_cmds.data_ops import (
    _run_connectors_cmd,
    _run_fetch_cmd,
    _run_geo_cmd,
    _run_mapping_or_import_cmd,
    _run_ontology_cmd,
)
from shangmao.cli_cmds.runtime_ops import (
    _run_db_cmd,
    _run_serve_cmd,
    _run_setup_security_cmd,
)
from shangmao.cli_cmds.v2 import _run_v2_cmd

__all__ = [
    "_UvicornSigRedactFilter",
    "_requirement_applies",
    "_run_connectors_cmd",
    "_run_create_shortcut_cmd",
    "_run_db_cmd",
    "_run_fetch_cmd",
    "_run_geo_cmd",
    "_run_mapping_or_import_cmd",
    "_run_ontology_cmd",
    "_run_open_cockpit_cmd",
    "_run_serve_cmd",
    "_run_setup_security_cmd",
    "_run_update_cmd",
    "_run_users_cmd",
    "_run_v2_cmd",
    "doctor",
]
