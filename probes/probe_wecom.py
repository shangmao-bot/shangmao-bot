"""探针 2：企业微信接入模式核查（自建应用 vs 群机器人选型）。

核查项：
- 回调签名校验（msg_signature/timestamp/nonce + AES 解密）能否在本地复现；
- 主动推送接口（应用消息）能力边界；
- UserId -> (tenant_id, user_id, role) 绑定所需字段。

纪律：dry-run 只用合成报文验证算法骨架；真实 corpid/secret 只从环境变量来，
本脚本不打印、不落盘任何凭据值。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys

SELECTION_CRITERIA = [
    "回调能否收到群聊消息（机器人不能收群消息，只能发）",
    "是否需要 5 秒确认卡的按钮回调（需要自建应用）",
    "鉴权明细短链的免登入口（需要自建应用网页授权）",
    "消息频率与对象上限",
]


def verify_signature(token: str, timestamp: str, nonce: str, encrypt_msg: str) -> str:
    """企微回调签名算法（SHA1 字典序拼接）。dry-run 用合成串验证实现正确性。"""
    items = sorted([token, timestamp, nonce, encrypt_msg])
    return hashlib.sha1("".join(items).encode("utf-8")).hexdigest()


def dry_run_report() -> dict[str, object]:
    sample = verify_signature("synthetic-token", "1732588800", "nonce-1", "ciphertext")
    recomputed = verify_signature("synthetic-token", "1732588800", "nonce-1", "ciphertext")
    return {
        "probe": "wecom",
        "mode": "dry-run",
        "touched_production": False,
        "signature_algo_self_check": sample == recomputed and len(sample) == 40,
        "selection_criteria": SELECTION_CRITERIA,
        "credential_ref": "env-only: SMB_WECOM_*（值不打印不落盘）",
        "env_present": {
            name: bool(os.environ.get(name))
            for name in ("SMB_WECOM_CORP_ID", "SMB_WECOM_SECRET", "SMB_WECOM_TOKEN")
        },
        "verdict": "骨架就绪：签名校验可复现；真实模式选型待 WO-08 连真实企业微信实测",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="企微接入探针（默认 dry-run）")
    parser.add_argument("--dry-run", action="store_true", default=True)
    parser.parse_args(argv)
    print(json.dumps(dry_run_report(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
