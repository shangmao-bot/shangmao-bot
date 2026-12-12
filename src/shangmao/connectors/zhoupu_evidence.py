"""舟谱标准包本机补证清单。只复用只读预检，绝不将清单读作凭据。"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from shangmao.connectors.auto_fetch import FetcherSpec, read_existing_bundle
from shangmao.ingest.tabular_importer import precheck_package


def write_zhoupu_evidence(
    bundle_dir: Path, output: Path, *, spec: FetcherSpec, tenant_id: str
) -> dict[str, Any]:
    """写本机最小清单，只将无明细的状态返回终端。"""
    root = bundle_dir.resolve()
    parent = output.parent.resolve()
    name = output.name.lower()
    if (parent == root and (name == "summary.json" or name.endswith(".csv"))) or (
        parent == root / "reports" and name.endswith("_contract_check.json")
    ):
        raise ValueError("不能覆盖标准包输入")

    conflicts: list[dict[str, Any]] = []
    package = None
    try:
        package = read_existing_bundle(bundle_dir, spec=spec, tenant_id=tenant_id).package
        precheck_package(package, line_conflicts=conflicts)
        reason = None
    except ValueError:
        # 解析或预检错误可能含客户原文，只输出受控原因。
        reason = "line_conflict" if conflicts else "invalid_bundle"

    report: dict[str, Any] = {
        "status": "passed" if reason is None else "blocked",
        "reason": reason,
        "batch_hash": package.batch_hash if package else None,
        "conflicts": conflicts,
        "instructions": (
            "仅供本机补证，未写库，不可签收。groups 按组列出 sales.csv 从 1 起的有效数据行位置，"
            "不可当作来源行号。逐组核对原单，正常拆行须补真实行号，重复导出须由来源方确认并重新出包。"
            "销售成本须补交易行原始成本、基本数量和单位。独立退货须核对原销售单号及行号，"
            "填有引用不代表已匹配。请在另一个空库核对新包。"
        ),
    }
    if package:
        line_numbers = {}
        for table in ("sales_order_lines", "return_lines"):
            rows = package.tables.get(table, [])
            explicit = sum(row["line_key_kind"] == "explicit" for row in rows)
            line_numbers[table] = {"explicit": explicit, "file_ordinal": len(rows) - explicit}
        sales = package.tables.get("sales_order_lines", [])
        costs = Counter(row["cost_evidence"] for row in sales)
        refs: Counter[str] = Counter()
        for row in package.tables.get("return_lines", []):
            if not row.get("order_doc_no"):
                refs["missing_order"] += 1
            elif not row.get("standalone_return"):
                refs["same_row"] += 1
            elif not row.get("order_line_no"):
                refs["missing_order_line"] += 1
            else:
                refs["provided"] += 1
        report.update(
            line_numbers=line_numbers,
            cost_evidence=costs,
            pending_cost_rows=len(sales) - costs["financeCostAmount"] - costs["baseCostPrice"],
            return_references=refs,
        )

    with output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write("\n")

    if reason == "line_conflict":
        message = "舟谱预检拒收，来源行号冲突或缺号行内容重复。"
    elif reason:
        message = "舟谱预检拒收，请核对标准包格式与契约。"
    else:
        message = f"舟谱预检通过，销售成本待核 {report['pending_cost_rows']} 行。"
    return {"ok": reason is None, "message": message + "本机补证清单已生成，未写库。"}
