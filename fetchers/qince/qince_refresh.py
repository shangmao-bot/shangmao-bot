#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import sys as _smb_sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_smb_shared = Path(__file__).resolve().parent.parent / '_shared'
if _smb_shared.is_dir() and str(_smb_shared) not in _smb_sys.path:
    _smb_sys.path.insert(0, str(_smb_shared))

from readonly_guard import validate_http_url  # noqa: E402

CST = ZoneInfo("Asia/Shanghai")
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_DATA_ROOT = Path(os.environ.get("DEALER_DATA_DIR", "~/.dealer-data")).expanduser()
DEFAULT_CONFIG = DEFAULT_DATA_ROOT / "config.json"
PLACEHOLDERS = {"<enterprise-account>", "<username>", "<password>"}
UNSUPPORTED_METRICS = [
    "net_sales",
    "complete_order_count",
    "returns_cancellations_reversals",
    "gross_profit",
    "inventory_balance_and_turnover",
    "receivables",
    "collections",
    "expenses_and_rebates",
]


def reexec_in_runtime_venv() -> None:
    required = ("openpyxl", "requests", "xlrd", "playwright")
    if all(importlib.util.find_spec(name) is not None for name in required):
        return
    # 仅在用户显式配置 QINCE_RUNTIME_PYTHON 时才切换解释器，绝不静默跳往 ~/.dealer-data 旧环境
    explicit = (os.environ.get("QINCE_RUNTIME_PYTHON") or "").strip()
    if not explicit:
        return
    runtime_python = Path(explicit).expanduser()
    if runtime_python.is_file() and Path(sys.executable).resolve() != runtime_python.resolve():
        os.execv(
            str(runtime_python),
            [str(runtime_python), str(Path(__file__).resolve()), *sys.argv[1:]],
        )


def atomic_write_bytes(path: Path, content: bytes) -> tuple[bool, str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(content).hexdigest()
    if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == digest:
        return False, digest
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=f".{path.name}.", delete=False
    ) as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
        temp_path = Path(handle.name)
    os.replace(temp_path, path)
    return True, digest


def atomic_write_json(path: Path, value: Any) -> tuple[bool, str]:
    content = (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    return atomic_write_bytes(path, content)


def atomic_write_csv(
    path: Path, fieldnames: list[str], rows: list[dict[str, Any]]
) -> tuple[bool, str]:
    from io import StringIO

    buffer = StringIO(newline="")
    writer = csv.DictWriter(
        buffer, fieldnames=fieldnames, extrasaction="ignore", lineterminator="\n"
    )
    writer.writeheader()
    writer.writerows(rows)
    return atomic_write_bytes(path, buffer.getvalue().encode("utf-8-sig"))


def load_config(path: Path, *, allow_placeholders: bool = False) -> dict[str, Any]:
    if not path.is_file():
        raise RuntimeError(f"配置文件不存在: {path}")
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"配置文件不可读: {path}") from exc
    section = config.get("qince_sfa")
    if not isinstance(section, dict):
        raise RuntimeError("配置缺少 qince_sfa 段")
    missing = []
    for field in ("tenant", "username", "password"):
        value = str(section.get(field) or "").strip()
        if not value or (value in PLACEHOLDERS and not allow_placeholders):
            missing.append(field)
    if missing:
        raise RuntimeError("勤策配置缺少: " + ", ".join(missing))
    return dict(config)


def connector_env(config: dict[str, Any]) -> dict[str, str]:
    section = config["qince_sfa"]
    base_url = str(section.get("base_url") or "https://cloud.qince.com/").strip()
    validate_http_url(base_url, allowed_hosts=("qince.com",), allow_http=False)
    env = os.environ.copy()
    env.update(
        {
            "QINCE_TENANT": str(section.get("tenant") or ""),
            "QINCE_USERNAME": str(section.get("username") or ""),
            "QINCE_PASSWORD": str(section.get("password") or ""),
            "QINCE_BASE_URL": base_url,
            "QINCE_DEPARTMENT_PREFIX": str(section.get("department_prefix") or ""),
        }
    )
    return env


def parse_agent_json(stdout: str) -> dict[str, Any]:
    try:
        value = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("勤策底层脚本没有返回有效 JSON") from exc
    if not isinstance(value, dict):
        raise RuntimeError("勤策底层脚本返回类型错误")
    return value


def run_agent(
    args: list[str], config: dict[str, Any], timeout: int = 360
) -> tuple[int, dict[str, Any]]:
    process = subprocess.run(
        [sys.executable, str(SCRIPT_DIR / "qince_agent.py"), *args],
        env=connector_env(config),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    payload = parse_agent_json(process.stdout)
    if process.stderr.strip():
        payload.setdefault("warnings", []).append("底层脚本产生了本地诊断输出")
    return process.returncode, payload


def read_workbook(path: Path) -> tuple[list[str], list[list[Any]]]:
    if path.suffix.lower() == ".xlsx":
        import openpyxl

        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
        rows = list(book[book.sheetnames[0]].iter_rows(values_only=True))
        book.close()
    elif path.suffix.lower() == ".xls":
        import xlrd

        sheet = xlrd.open_workbook(path).sheet_by_index(0)
        rows = [
            [sheet.cell_value(row, col) for col in range(sheet.ncols)]
            for row in range(sheet.nrows)
        ]
    else:
        raise RuntimeError(f"不支持的报表格式: {path.suffix}")
    if not rows:
        return [], []
    headers = ["" if value is None else str(value).strip() for value in rows[0]]
    data = [list(row) for row in rows[1:] if any(value not in (None, "") for value in row)]
    if data and str(data[-1][0] or "").strip().startswith("合计"):
        data.pop()
    return headers, data


def cell(row: list[Any], indexes: dict[str, int], name: str) -> str:
    index = indexes[name]
    if index >= len(row) or row[index] is None:
        return ""
    return str(row[index]).strip()


EXPORT_SPECS: dict[str, dict[str, Any]] = {
    "monthly-customer-product": {
        "scope": "shipment_summary",
        "filename": "customer_product_monthly",
        "required": [
            "客户编码", "客户名称", "商品编码", "商品名称", "发货主品数量", "发货金额",
        ],
        "fields": [
            "period", "customer_id", "customer_name", "sku_id", "sku_name",
            "main_quantity", "shipment_amount", "gift_quantity", "gift_amount",
            "source_system", "source_file_sha256",
        ],
        "mapping": {
            "customer_id": "客户编码", "customer_name": "客户名称",
            "sku_id": "商品编码", "sku_name": "商品名称",
            "main_quantity": "发货主品数量", "shipment_amount": "发货金额",
            "gift_quantity": "发货赠品数量", "gift_amount": "发货赠品金额",
        },
    },
    "monthly-employee": {
        "scope": "employee_sales_summary",
        "filename": "employee_product_monthly",
        "required": ["部门", "业务员", "商品编码", "商品名称", "销售主品数量", "销售金额"],
        "fields": [
            "period", "department", "employee_name", "sku_id", "sku_name",
            "main_quantity", "sales_amount", "gift_quantity", "gift_amount",
            "source_system", "source_file_sha256",
        ],
        "mapping": {
            "department": "部门", "employee_name": "业务员",
            "sku_id": "商品编码", "sku_name": "商品名称",
            "main_quantity": "销售主品数量", "sales_amount": "销售金额",
            "gift_quantity": "销售赠品数量", "gift_amount": "销售赠品金额",
        },
    },
}


def _bridge_qince_to_root_bundle(
    period: str, standard_rows: list[dict[str, Any]], data_root: Path
) -> None:
    """将勤策月度客户×商品发货汇总桥接至根目录标准三表（绝不伪造库存/退货/成本）。"""
    sales_fields = [
        "period", "store_id", "store_name",
        "sku_id", "sku_name", "category", "brand",
        "quantity", "unit_price", "cost_price", "amount",
        "cost_amount", "gross_profit", "source_system", "data_confidence",
    ]
    stores_fields = [
        "store_id", "store_name", "area", "store_type", "tier", "salesperson", "monthly_target",
    ]
    inv_fields = [
        "sku_id", "sku_name", "category", "brand",
        "quantity", "unit_cost", "total_value", "warehouse",
    ]
    sales_out: list[dict[str, Any]] = []
    stores_seen: dict[str, dict[str, Any]] = {}
    for r in standard_rows:
        cid = str(r.get("customer_id") or "").strip()
        cname = str(r.get("customer_name") or "").strip()
        if cid or cname:
            stores_seen.setdefault(
                cid or cname,
                {
                    "store_id": cid,
                    "store_name": cname,
                    "area": "",
                    "store_type": "",
                    "tier": "",
                    "salesperson": "",
                    "monthly_target": "",
                },
            )
        sales_out.append(
            {
                "period": period,
                "store_id": cid,
                "store_name": cname,
                "sku_id": str(r.get("sku_id") or "").strip(),
                "sku_name": str(r.get("sku_name") or "").strip(),
                "category": "",
                "brand": "",
                "quantity": str(r.get("main_quantity") or "").strip(),
                "unit_price": "",
                "cost_price": "",
                "amount": str(r.get("shipment_amount") or "").strip(),
                "cost_amount": "",
                "gross_profit": "",
                "source_system": "qince_sfa",
                "data_confidence": "monthly_summary",
            }
        )
    atomic_write_csv(data_root / "sales.csv", sales_fields, sales_out)
    atomic_write_csv(data_root / "stores.csv", stores_fields, list(stores_seen.values()))
    # 勤策 SFA 不含仓库实物库存，只写空表头，下游自动标「待核」
    atomic_write_csv(data_root / "inventory.csv", inv_fields, [])


def standardize_export(
    task: str, period: str, payload: dict[str, Any], data_root: Path
) -> dict[str, Any]:
    spec = EXPORT_SPECS[task]
    source = Path(str(payload.get("local_file") or ""))
    if not source.is_file():
        raise RuntimeError("导出结果缺少本地原始文件")
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    headers, rows = read_workbook(source)
    missing = [name for name in spec["required"] if name not in headers]
    if missing:
        raise RuntimeError("导出报表缺少关键字段: " + ", ".join(missing))
    indexes = {name: headers.index(name) for name in headers if name}
    standard_rows = []
    for row in rows:
        item = {
            "period": period,
            "source_system": "qince_sfa",
            "source_file_sha256": source_hash,
        }
        for target, source_name in spec["mapping"].items():
            item[target] = cell(row, indexes, source_name) if source_name in indexes else ""
        standard_rows.append(item)
    target = data_root / "standard" / "qince" / f"{spec['filename']}-{period}.csv"
    changed, digest = atomic_write_csv(target, spec["fields"], standard_rows)
    if task == "monthly-customer-product":
        _bridge_qince_to_root_bundle(period, standard_rows, data_root)
    return {
        "scope": spec["scope"],
        "path": str(target),
        "sha256": digest,
        "changed": changed,
        "source_rows": len(rows),
        "standardized_rows": len(standard_rows),
        "required_fields": spec["required"],
        "available_fields": headers,
        "missing_fields": missing,
    }


def standardize_orders(
    requested_date: str, payload: dict[str, Any], data_root: Path
) -> dict[str, Any]:
    if not payload.get("complete"):
        raise RuntimeError("直营订单页面快照不完整")
    headers = [str(value) for value in payload.get("headers") or []]
    if "订单号" not in headers:
        raise RuntimeError("直营订单结果缺少订单号")
    rows = payload.get("rows") or []
    dictionaries = [
        {headers[index]: (row[index] if index < len(row) else "") for index in range(len(headers))}
        for row in rows
    ]
    target = data_root / "standard" / "qince" / f"direct_orders-{requested_date}.csv"
    changed, digest = atomic_write_csv(target, headers, dictionaries)
    return {
        "scope": "direct_order_snapshot",
        "path": str(target),
        "sha256": digest,
        "changed": changed,
        "source_rows": payload.get("source_rows"),
        "standardized_rows": len(dictionaries),
        "required_fields": ["订单号"],
        "available_fields": headers,
        "missing_fields": [],
    }


def standardize_team_daily(
    requested_date: str, payload: dict[str, Any], data_root: Path
) -> dict[str, Any]:
    daily = payload.get("daily") or {}
    visits = payload.get("visits") or {}
    validation = payload.get("validation") or {}
    if not daily.get("roster") or validation.get("daily_employee_count_match") is False:
        raise RuntimeError("团队日报证据不完整或人数校验失败")
    standard = {
        "business_date": requested_date,
        "request": payload.get("request") or {},
        "roster": daily.get("roster") or [],
        "selected_reports": daily.get("selected_reports") or [],
        "report_count": daily.get("report_count"),
        "submitted_employees": daily.get("submitted_employees"),
        "validation": validation,
    }
    daily_target = data_root / "standard" / "qince" / f"team_daily-{requested_date}.json"
    daily_changed, daily_hash = atomic_write_json(daily_target, standard)
    visit_rows = visits.get("rows") or []
    visit_fields = sorted(
        {str(key) for row in visit_rows if isinstance(row, dict) for key in row}
    )
    visit_target = data_root / "standard" / "qince" / f"visits-{requested_date}.csv"
    visit_changed, visit_hash = atomic_write_csv(
        visit_target, visit_fields or ["visitor", "temp_number"], visit_rows
    )
    return {
        "scope": "field_execution",
        "path": str(daily_target),
        "sha256": daily_hash,
        "changed": daily_changed or visit_changed,
        "visits_path": str(visit_target),
        "visits_sha256": visit_hash,
        "source_rows": len(daily.get("formal_reports") or []) + len(visit_rows),
        "standardized_rows": len(daily.get("selected_reports") or []) + len(visit_rows),
        "required_fields": [
            "daily.roster", "daily.selected_reports", "visits.rows", "validation",
        ],
        "available_fields": ["daily", "visits", "validation"],
        "missing_fields": [],
    }


def contract_report(
    task: str,
    payload: dict[str, Any],
    standard: dict[str, Any] | None,
    error: str = "",
) -> dict[str, Any]:
    blocked = payload.get("status") == "blocked" or bool(error)
    scopes = [standard["scope"]] if standard and not blocked else []
    warnings = list(payload.get("warnings") or [])
    if error:
        warnings.append(error)
    blocking_error = error or str(payload.get("error") or "勤策抓取失败")
    return {
        "schema_version": "1.0",
        "source_system": "qince_sfa",
        "task": task,
        "generated_at": datetime.now(CST).isoformat(timespec="seconds"),
        "contract_status": "blocked" if blocked else "warn_limited",
        "blocking_errors": [blocking_error] if blocked else [],
        "field_coverage": {
            "required": (standard or {}).get("required_fields", []),
            "available": (standard or {}).get("available_fields", []),
            "missing": (standard or {}).get("missing_fields", []),
        },
        "counting_basis": {
            "source_rows": (standard or {}).get("source_rows", payload.get("source_rows")),
            "standardized_rows": (standard or {}).get("standardized_rows", 0),
            "grain": "task-specific summary or evidence; not complete ERP transaction facts",
        },
        "llm_allowed_scopes": scopes,
        "supported_metrics": scopes,
        "degraded_metrics": scopes,
        "blocked_metrics": ["requested_scope"] if blocked else [],
        "unsupported_metrics": UNSUPPORTED_METRICS,
        "warnings": warnings,
        "source_evidence": payload.get("local_file") or payload.get("evidence_file") or "",
        "standard_output": standard or {},
    }


def doctor(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config, allow_placeholders=args.allow_placeholders)
        modules = {}
        for name in ("openpyxl", "requests", "xlrd", "playwright"):
            modules[name] = importlib.util.find_spec(name) is not None
        browser = "skipped" if args.skip_browser else "unchecked"
        ready = all(modules.values())
        if not args.skip_browser and ready:
            code, payload = run_agent(["doctor"], config, timeout=120)
            ready = code == 0 and bool(payload.get("ready"))
            browser = (payload.get("checks") or {}).get("browser", {}).get("chromium", False)
        output = {
            "status": "success" if ready else "blocked",
            "ready": ready,
            "modules": modules,
            "browser": browser,
        }
    except RuntimeError as exc:
        output = {"status": "blocked", "ready": False, "error": str(exc)}
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0 if output["ready"] else 1


def discover(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
        result = run_agent(["discover", "--output-root", str(args.data_root)], config)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        result = (1, {"status": "blocked", "error": str(exc)})
    code, payload = result
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if code == 0 and payload.get("status") == "success" else 1


def refresh(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
        requested_date = (
            args.date or (datetime.now(CST).date() - timedelta(days=1)).isoformat()
        )
        period = args.month or requested_date[:7]
        agent_args = {
            "daily": ["daily", "--date", requested_date],
            "orders": ["orders", "--date", requested_date],
            "team-daily-evidence": ["team-daily-evidence", "--date", requested_date],
            "monthly-customer-product": [
                "pull", "--profile", "monthly-customer-product", "--period", period,
            ],
            "monthly-employee": [
                "pull", "--profile", "monthly-employee", "--period", period,
            ],
        }[args.task]
        department = str(config["qince_sfa"].get("department_prefix") or "").strip()
        if args.task == "monthly-employee" and department:
            agent_args.extend(["--filter", f"业务员部门={department.lstrip('/')}"])
        agent_args.extend(["--output-root", str(args.data_root)])
        _, payload = run_agent(agent_args, config)
        standard = None
        standard_error = ""
        if payload.get("status") in {"success", "warning"}:
            try:
                if args.task in EXPORT_SPECS:
                    standard = standardize_export(args.task, period, payload, args.data_root)
                elif args.task == "orders":
                    standard = standardize_orders(requested_date, payload, args.data_root)
                elif args.task == "team-daily-evidence":
                    standard = standardize_team_daily(requested_date, payload, args.data_root)
            except RuntimeError as exc:
                standard_error = str(exc)
        report = contract_report(args.task, payload, standard, standard_error)
        report_path = args.data_root / "reports" / "qince_contract_check.json"
        changed, digest = atomic_write_json(report_path, report)
        batch_id = str(
            payload.get("batch_id")
            or payload.get("query_id")
            or datetime.now(CST).strftime("%Y%m%d-%H%M%S")
        )
        atomic_write_json(
            args.data_root / "reports" / "qince" / "batches" / f"{batch_id}.json", report
        )
        output = {
            "status": payload.get("status"),
            "task": args.task,
            "requested_date": requested_date,
            "period": period,
            "contract_status": report["contract_status"],
            "llm_allowed_scopes": report["llm_allowed_scopes"],
            "contract_report": str(report_path),
            "contract_sha256": digest,
            "contract_changed": changed,
            "source_evidence": report["source_evidence"],
            "standard_output": standard or {},
            "warnings": report["warnings"],
            "error": report["blocking_errors"][0] if report["blocking_errors"] else None,
        }
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        output = {"status": "blocked", "contract_status": "blocked", "error": str(exc)}
    print(json.dumps(output, ensure_ascii=False, indent=2))
    if output.get("contract_status") == "blocked":
        return 1
    return 2 if output.get("status") == "warning" else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="勤策 C 包确定性刷新与受限数据合同")
    sub = parser.add_subparsers(dest="command", required=True)
    doctor_parser = sub.add_parser("doctor")
    doctor_parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    doctor_parser.add_argument("--allow-placeholders", action="store_true")
    doctor_parser.add_argument("--skip-browser", action="store_true")
    doctor_parser.set_defaults(func=doctor)
    discover_parser = sub.add_parser("discover")
    discover_parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    discover_parser.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    discover_parser.set_defaults(func=discover)
    refresh_parser = sub.add_parser("refresh")
    refresh_parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    refresh_parser.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    refresh_parser.add_argument(
        "--task",
        default="monthly-customer-product",
        choices=[
            "daily",
            "orders",
            "team-daily-evidence",
            "monthly-customer-product",
            "monthly-employee",
        ],
    )
    refresh_parser.add_argument("--date")
    refresh_parser.add_argument("--month")
    refresh_parser.set_defaults(func=refresh)
    return parser


def main() -> int:
    reexec_in_runtime_venv()
    args = build_parser().parse_args()
    args.config = args.config.expanduser().resolve()
    if hasattr(args, "data_root"):
        args.data_root = args.data_root.expanduser().resolve()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
