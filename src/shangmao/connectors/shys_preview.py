"""双汇本地销退预检。只读独立工具的月包，使用现有标准转换和预检，不创建会话。"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
from collections import Counter
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

_FIELDS = [
    "order_id",
    "line_no",
    "order_date",
    "order_status",
    "store_id",
    "store_name",
    "sku_id",
    "sku_name",
    "brand",
    "unit_basis",
    "quantity",
    "amount",
    "cost_amount",
    "gross_profit",
    "data_confidence",
    "return_source",
    "source_bill_type",
    "source_red",
    "source_reversed",
    "source_gift",
    "source_item_qty",
]


class _Stop(ValueError):
    """仅允许使用固定提示，不能在日志里引用输入值。"""


def _require(ok: object, hint: str = "销退行不符合双汇经营预检格式，请从原单重新核对。") -> None:
    if not ok:
        raise _Stop(hint)


def _documents(folder: Path) -> tuple[bytes, bytes]:
    hint = "请选择单月脱敏目录，仅保留原始 summary.json 和 sales.csv。"
    _require(not str(folder.absolute()).startswith(("//", "\\\\")), hint)
    _require(not folder.is_symlink() and folder.is_dir(), hint)
    files = list(folder.iterdir())
    _require({p.name for p in files} == {"summary.json", "sales.csv"}, hint)
    _require(all(not p.is_symlink() and p.is_file() for p in files), hint)
    summary = folder / "summary.json"
    _require(summary.stat().st_size <= 65536, hint)
    return summary.read_bytes(), (folder / "sales.csv").read_bytes()


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    _require(len(result) == len(pairs), "摘要含重复字段，请重新生成。")
    return result


def _number(raw: str) -> Decimal:
    _require(re.fullmatch(r"-?[0-9]{1,18}(?:\.[0-9]{1,16})?", raw))
    return Decimal(raw)


def _cents(raw: str) -> int:
    value = _number(raw) * 100
    _require(value == value.to_integral_value())
    return int(value)


def _verify_lines(data: bytes, note: dict[str, Any]) -> tuple[dict[str, int], dict[str, int]]:
    rows = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    _require(rows.fieldnames == _FIELDS)
    sequence: Counter[str] = Counter()
    orders: dict[str, tuple[str, str, str]] = {}
    products: dict[str, tuple[str, str]] = {}
    outbound = returned = cost = gross = returns = gifts = unpriced = 0
    for r in rows:
        _require(None not in r and all(r.values()))
        for key, prefix in (("order_id", "B"), ("store_id", "C"), ("sku_id", "P"), ("brand", "G")):
            _require(re.fullmatch(prefix + r"-[a-f0-9]{24}", r[key]))
        _require(r["sku_id"] == r["sku_name"] and r["store_id"] == r["store_name"])
        _require(
            r["data_confidence"] == "erp_verified" and r["return_source"] == "erp_sales_flow_report"
        )
        _require(
            r["order_status"] == "confirmed"
            and r["source_red"] == "N"
            and r["source_reversed"] == "否",
            "请使用排除配对红冲的有效销退，勿导入完整流水。",
        )
        day = r["order_date"]
        _require(day[:7] == note["period"] and date.fromisoformat(day).isoformat() == day)
        kind = r["source_bill_type"]
        _require(kind in ("销售出库单", "销售退货单"))
        doc = r["order_id"]
        sequence[doc] += 1
        head = (day, r["store_id"], kind)
        _require(
            str(sequence[doc]) == r["line_no"] and orders.setdefault(doc, head) == head,
            "同单行号、日期、客户或方向冲突。",
        )
        unit = r["unit_basis"]
        _require(re.fullmatch(r"[\w（）()/·.-]{1,24}", unit) and not unit.startswith(("-", ".")))
        sku = (unit, r["brand"])
        _require(products.setdefault(r["sku_id"], sku) == sku)
        back = kind == "销售退货单"
        sign = -1 if back else 1
        base = _number(r["quantity"])
        _require(
            base * sign > 0
            and _number(r["source_item_qty"]) * sign > 0
            and base == base.quantize(Decimal(".0001"))
        )
        amt, ca, gp = (_cents(r[k]) for k in ("amount", "cost_amount", "gross_profit"))
        _require(amt * sign >= 0 and ca * sign >= 0 and amt - ca == gp)
        _require(r["source_gift"] == ("是" if amt == 0 else "否"))
        gifts += int(amt == 0)
        unpriced += int(amt != 0 and ca == 0)
        if back:
            returns += 1
            returned -= amt
        else:
            outbound += amt
        cost += ca
        gross += gp
    _require(sequence and sum(sequence.values()) == note["rows"], "有效行数不符。")
    totals = {
        "outbound": outbound,
        "returned": returned,
        "net_sales": outbound - returned,
        "line_cost": cost,
        "line_gross": gross,
    }
    check = note["control_cents"]
    _require(totals == check and all(type(x) is int for x in check.values()), "与原单控制数不符。")
    return totals, {
        "paid_zero_cost_rows": unpriced,
        "unlinked_returns": returns,
        "gift_rows": gifts,
    }


def _check(folder: Path, code: str | None) -> dict[str, Any]:
    from shangmao.connectors.adapters.dealer_bundle import build_standard_package_from_dealer_bundle
    from shangmao.ingest.tabular_importer import precheck_package

    raw, data = _documents(folder)
    note = json.loads(raw, object_pairs_hook=_unique)
    _require(
        isinstance(note, dict)
        and note.get("source") == "shys"
        and note.get("scope") == "sales_only"
        and note.get("effective_only") is True
        and note.get("schema") == "shys-effective-v1",
        "仅接收新版双汇有效销退，请用 --effective-previews 重新生成。",
    )
    _require(
        set(note)
        == {
            "schema",
            "source",
            "scope",
            "effective_only",
            "source_rows",
            "rows",
            "period",
            "name_review_rows",
            "warnings",
            "sales_sha256",
            "control_cents",
        },
        "摘要存在未核字段或阻断标记。",
    )
    _require(isinstance(note["warnings"], list) and all(type(w) is str for w in note["warnings"]))
    _require(
        re.fullmatch(r"[0-9]{4}-[0-9]{2}", note["period"]) and folder.name == note["period"],
        "目录月份与预检包不一致。",
    )
    _require(all(type(note[k]) is int for k in ("source_rows", "rows", "name_review_rows")))
    removed = note["source_rows"] - note["rows"]
    _require(removed >= 0 and removed % 2 == 0 and 0 <= note["name_review_rows"] <= note["rows"])
    _require(hashlib.sha256(data).hexdigest() == note["sales_sha256"], "销售文件与核对摘要不符。")
    if code is not None:
        _require(
            code == hashlib.sha256(raw).hexdigest()[:24], "试算码不符，请核对账套、月份和批次。"
        )
    totals, counts = _verify_lines(data, note)
    # 只构造内存标准包，不读取实例、任意租户或数据库，不暴露可写入的包。
    package = build_standard_package_from_dealer_bundle(
        folder, tenant_id="shys-trial", source_system="shys"
    ).package
    precheck_package(package)
    _require(_documents(folder) == (raw, data), "预检期间文件发生变化。")
    for table, key, n in (
        ("sales_order_lines", "outbound", note["rows"] - counts["unlinked_returns"]),
        ("return_lines", "returned", counts["unlinked_returns"]),
    ):
        lines = package.tables.get(table, [])
        # 交易数量可能与最小单位数量不同，依照标准转换的分位单价回验。
        amount = sum(
            Decimal(r["trade_qty"])
            * (Decimal(r["trade_unit_price"]) * 100).to_integral_value(ROUND_HALF_UP)
            for r in lines
        )
        _require(len(lines) == n and amount == totals[key], "标准转换后行数或销退金额变化。")
    return {
        "stage": "isolated_trial" if code is not None else "precheck",
        "period": note["period"],
        "rows": note["rows"],
        "source_rows": note["source_rows"],
        "name_review_rows": note["name_review_rows"],
        **counts,
        "trial_cents": totals if code is not None else None,
        "message": (
            "隔离试算仅列销售单行，未写库。"
            if code is not None
            else "预检通过，未写库。用核对时的 --trial-code 在本机试算。"
        )
        + "有价零成本、历史品名、未关联退货及厂投待核，不代表最终利润。",
    }


def run_preview(args: argparse.Namespace) -> int:
    result: dict[str, Any] = {
        "system_id": "shys",
        "ok": False,
        "stage": "blocked",
        "database_written": False,
        "dry_run": True,
        "release": False,
        "trial_cents": None,
        "final_profit": None,
        "confirmed_support": None,
        "bank_receipts": None,
    }
    try:
        _require(
            args.dry_run
            and args.tenant == "default"
            and not args.allow_blocked
            and not args.allow_confirmed_update
            and args.evidence_out is None,
            "双汇只支持 --dry-run，不可指定企业租户、放行、更新或正式入库。",
        )
        result.update(_check(args.bundle_dir, args.trial_code))
        result["ok"] = True
    except _Stop as exc:
        result["message"] = str(exc)
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, csv.Error, RecursionError):
        result["message"] = "文件无法读取或标准预检拒收，请核对来源、格式和权限。"
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(result["message"])
        if result["ok"]:
            print(
                f"{result['period']} 有效 {result['rows']} 行，"
                f"异名 {result['name_review_rows']} 行，"
                f"有价零成本 {result['paid_zero_cost_rows']} 行，"
                f"未关联退货 {result['unlinked_returns']} 行。"
            )
        if result["trial_cents"] is not None:
            t = result["trial_cents"]
            print(
                "，".join(
                    f"{label} {Decimal(t[k]) / 100:.2f} 元"
                    for label, k in (
                        ("出库", "outbound"),
                        ("退货", "returned"),
                        ("净销", "net_sales"),
                        ("行成本", "line_cost"),
                        ("行毛利", "line_gross"),
                    )
                )
            )
    return 0 if result["ok"] else 2
