"""路线 E 本机自助只读 MCP 连接器参考演练脚本。

用法示例：
  python examples/demo_local_mcp_connector.py --dry-run
  python examples/demo_local_mcp_connector.py --dry-run --non-interactive
  python examples/demo_local_mcp_connector.py --simulate-captcha --non-interactive

安全说明：
  本脚本严禁提供 --password 等明文凭据命令行参数（防止 ps 进程列表泄露）。
  交互模式下通过 getpass 在内存读取密码；--non-interactive 仅用于无终端自动化演练合成口令。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
from pathlib import Path

from shangmao.config import template_dir
from shangmao.connectors.local_mcp_demo import (
    DEFAULT_DEMO_CONNECTOR_ID,
    CaptchaRequiredError,
    SyntheticLocalErpSource,
    create_demo_mcp_server,
    login_local_demo_connector,
    prompt_password_native_or_terminal,
)
from shangmao.connectors.manifest import validate_manifest_file
from shangmao.connectors.runner import run_local_mcp_demo_connector


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--instance-dir",
        type=Path,
        default=None,
        help="受控实例目录（默认使用临时目录演练，不污染仓库）",
    )
    parser.add_argument("--tenant", default="demo-readonly-trial")
    parser.add_argument("--account", default="demo-owner")
    parser.add_argument("--dry-run", action="store_true", help="仅预检并生成契约报告，不写库")
    parser.add_argument(
        "--simulate-captcha", action="store_true", help="演练遇到验证码时的阻断行为"
    )
    parser.add_argument(
        "--include-unconfirmed-sku", action="store_true", help="包含未确认货号样本"
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="自动化演练开关：在内存生成临时合成口令，不等待终端键盘输入",
    )
    args = parser.parse_args(argv)

    manifest_path = template_dir() / "connectors" / DEFAULT_DEMO_CONNECTOR_ID / "manifest.yaml"
    manifest, warnings = validate_manifest_file(manifest_path)

    with tempfile.TemporaryDirectory(prefix="smb-mcp-demo-") as tmp_dir:
        instance_dir = args.instance_dir or Path(tmp_dir)
        instance_dir.mkdir(parents=True, exist_ok=True)
        source = SyntheticLocalErpSource(
            simulate_captcha=args.simulate_captcha,
            include_unconfirmed_sku=args.include_unconfirmed_sku,
        )

        def _pwd_provider(prompt: str) -> str:
            if args.non_interactive:
                return "synthetic-memory-only-pass"
            return prompt_password_native_or_terminal(prompt)

        try:
            login_status = login_local_demo_connector(
                instance_dir=instance_dir,
                account=args.account,
                connector_id=manifest.connector_id,
                token_store_dir=manifest.security.token_store_dir,
                ttl_seconds=3600,
                simulate_captcha=args.simulate_captcha,
                password_provider=_pwd_provider,
                source=source,
            )
        except CaptchaRequiredError as exc:
            print(
                json.dumps(
                    {
                        "status": "blocked",
                        "reason": "captcha_required",
                        "message": str(exc),
                        "captcha_policy": manifest.security.captcha_policy,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 2

        server = create_demo_mcp_server(
            instance_dir,
            connector_id=manifest.connector_id,
            source=source,
            manifest=manifest,
        )

        async def _probe_mcp() -> dict[str, object]:
            tools = await server.list_tools()
            tool_names = [t.name for t in tools]
            status_res = await server.call_tool("token_status", {})
            orders_res = await server.call_tool("query_sales_orders", {"page": 1, "page_size": 1})
            return {
                "registered_tools": tool_names,
                "token_status": getattr(status_res, "structured_content", None),
                "first_order_page": getattr(orders_res, "structured_content", None),
            }

        mcp_probe = asyncio.run(_probe_mcp())
        run_result = run_local_mcp_demo_connector(
            manifest_path,
            instance_dir=instance_dir,
            tenant_id=args.tenant,
            dry_run=True,
            include_unconfirmed_sku=args.include_unconfirmed_sku,
            source=source,
        )
        print(
            json.dumps(
                {
                    "connector_id": manifest.connector_id,
                    "warnings": warnings,
                    "login_status": login_status,
                    "mcp_probe": mcp_probe,
                    "contract_report": run_result.report.to_dict(),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0 if run_result.report.allows_business_conclusions() else 2


if __name__ == "__main__":
    raise SystemExit(main())
