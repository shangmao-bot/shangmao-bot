"""探针 3：录音卡 MCP Server 字段与权限核查。

核查项（决定 kb_personal_records 的真实字段粒度）：
- 转译文本是否带说话人分离与时间轴（得到类数据源实测为纯文本，无说话人，
  所以入公司档前必须走 5 秒确认卡）；
- 账号隔离：录音卡 MCP 返回的数据属于哪个登录账号；
- 可拉取的历史范围与分页方式；
- 录音原件是否可下载（红线：原件不入仓、不入库）。

纪律：dry-run 不连真实 MCP Server；真实 token 只从环境变量来，值不打印。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

FIELD_CHECKLIST = [
    "transcript_text（逐字稿）",
    "speaker_labels（说话人分离：有/无）",
    "time_segments（时间轴：有/无）",
    "consent_status（会谈同意状态如何登记）",
    "retention_policy（留存期与删除接口）",
    "account_scope（token 对应的账号边界）",
]


def dry_run_report() -> dict[str, object]:
    return {
        "probe": "audio_mcp",
        "mode": "dry-run",
        "touched_production": False,
        "field_checklist": FIELD_CHECKLIST,
        "design_assumption": "按基线：无说话人/时间轴 -> 个人库落原文，公司档必须经 5 秒确认卡",
        "credential_ref": "env-only: SMB_AUDIO_MCP_*（值不打印不落盘）",
        "env_present": {"SMB_AUDIO_MCP_ENDPOINT": bool(os.environ.get("SMB_AUDIO_MCP_ENDPOINT"))},
        "verdict": "骨架就绪：待 WO-08 连接所配录音卡 MCP 实测字段粒度与账号隔离",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="录音卡 MCP 探针（默认 dry-run）")
    parser.add_argument("--dry-run", action="store_true", default=True)
    parser.parse_args(argv)
    print(json.dumps(dry_run_report(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
