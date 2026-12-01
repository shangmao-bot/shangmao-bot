"""探针 1：ERP 样表/快照可解析性核查（WO-08 输出实测报告的骨架）。

用途：拿到首客导表或离线快照后，核查字段完备度、历史月数、18 点录单时效、
二批商/总部/散客池占比等，输出《ERP 样表实测报告》；
另提供 probe_snapshot_dirty_checks 对离线快照跑 8 类主数据高频脏点扫描。

纪律：
- 默认 --dry-run：只校验工具链与合成样例，不读任何真实导出表。
- 真实文件路径一律来自命令行参数；客户原始导出表（.xlsx/.csv）不入库、不进仓。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shangmao.reconcile.master_dirty_checks import (
    MASTER_DIRTY_CHECKS,
    DirtyFinding,
    scan_master_dirty_snapshot,
)

REQUIRED_FIELDS = {
    "sales_orders": ["doc_no", "business_date", "customer_name", "line_amount"],
    "products": ["sku", "name", "base_category"],
    "customers": ["name", "customer_role"],
}

PROBE_CHECKLIST = [
    "历史月份覆盖 >= 12 个月",
    "18:00 前订单当日入库时效",
    "二批商 / 连锁总部 / 散客池占比（分群基线不得混入）",
    "缺成本 SKU 占比（降级矩阵输入）",
    "无账期客户占比",
    "md_01 换算缺失：订单行双单位但缺已确认 ont_product_packs 或 base_qty",
    "md_02 一码多品：同一非空 gtin 对应多个 SKU",
    "md_03 单价 3 倍离散：同 SKU 非赠品件/箱计价混用",
    "md_04 规格未归族：去规格数字/单位后同名多 SKU",
    "md_05 离职遗留客户（blocking，待办置顶）",
    "md_06 客户疑似重复：归一重名或共享平台店 ID",
    "md_07 活跃客户缺账期或客户角色",
    "md_08 过期政策仍被过期后订单引用",
]


def dry_run_report() -> dict[str, object]:
    return {
        "probe": "erp_sample",
        "mode": "dry-run",
        "touched_production": False,
        "checklist": PROBE_CHECKLIST,
        "required_fields": REQUIRED_FIELDS,
        "verdict": "骨架就绪：待 WO-08 提供首客样表或离线快照后出实测报告",
    }


def probe_file(path: Path) -> dict[str, object]:
    """真实核查入口（WO-08 使用）。骨架阶段只检查后缀白名单与文件存在性，绝不打开真实表。"""
    if path.suffix.lower() not in {".xlsx", ".csv"}:
        return {"probe": "erp_sample", "file": str(path), "error": "仅支持 .xlsx/.csv 样表路径"}
    if not path.exists():
        return {"probe": "erp_sample", "file": str(path), "error": "文件不存在"}
    return {
        "probe": "erp_sample",
        "file": str(path),
        "note": "骨架阶段不做真实解析；WO-08 实测时补字段级核查",
    }


def _serialize_finding(finding: DirtyFinding) -> dict[str, object]:
    return {
        "check_id": finding.check_id,
        "severity": str(finding.severity.value),
        "entity_type": finding.entity_type,
        "entity_key": finding.entity_key,
        "detail": finding.detail,
        "affected_amount_cents": finding.affected_amount_cents,
        "remediation_action": finding.remediation_action,
    }


def probe_snapshot_dirty_checks(
    snapshot: dict[str, list[dict[str, Any]]], *, as_of_date: date
) -> dict[str, Any]:
    """对离线字典快照跑 8 类主数据高频脏点扫描，输出 blocking_dirty_count 与完备标志。"""
    report = scan_master_dirty_snapshot(snapshot, as_of_date=as_of_date)
    blocking_dirty_count: int | None = report.blocking_count if report.data_complete else None
    if report.blocking_count:
        verdict = f"存在 {report.blocking_count} 条 blocking 脏点（离职遗留客户优先接管）"
    elif not report.data_complete or report.disclosures:
        verdict = (
            f"存在 {len(report.unconfirmed_checks)} 项未确认检查 / "
            f"{len(report.disclosures)} 条披露项，绝不视为无脏点"
        )
    else:
        verdict = "无 blocking 脏点；按价值排序处理 high/medium 待办"
    return {
        "probe": "erp_sample_dirty_checks",
        "check_ids": [check[0] for check in MASTER_DIRTY_CHECKS],
        "blocking_count": report.blocking_count,
        "blocking_dirty_count": blocking_dirty_count,
        "data_complete": report.data_complete,
        "unconfirmed_checks": list(report.unconfirmed_checks),
        "finding_count": len(report.findings),
        "findings": [_serialize_finding(f) for f in report.findings],
        "todo_ranked": [_serialize_finding(f) for f in report.todo_ranked],
        "disclosures": list(report.disclosures),
        "verdict": verdict,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ERP 样表探针（默认 dry-run）")
    parser.add_argument("--file", type=Path, default=None, help="样表/快照路径（WO-08 才用）")
    parser.add_argument(
        "--dry-run", action=argparse.BooleanOptionalAction, default=True, help="默认仅运行 dry-run"
    )
    args = parser.parse_args(argv)

    use_file = args.file is not None and not args.dry_run
    report = probe_file(args.file) if use_file else dry_run_report()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if "error" in report else 0


if __name__ == "__main__":
    sys.exit(main())
