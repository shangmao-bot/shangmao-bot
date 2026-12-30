#!/usr/bin/env python3
"""舟谱插件统一入口（从配置文件读凭据并进程内调用，凭据绝不进命令行）。"""

from __future__ import annotations

import argparse
import contextlib
import csv
import json
import os
import sys
import sys as _smb_sys
from pathlib import Path
from pathlib import Path as _smb_Path

_smb_shared = _smb_Path(__file__).resolve().parent.parent / "_shared"
if _smb_shared.is_dir() and str(_smb_shared) not in _smb_sys.path:
    _smb_sys.path.insert(0, str(_smb_shared))

from readonly_guard import validate_http_url, write_secure_json  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))


CONTRACT_VERSION = "dealer-erp-contract.v1"
KEY_FIELDS = {
    "sales": [
        "order_id",
        "order_date",
        "store_id",
        "store_name",
        "sku_id",
        "sku_name",
        "quantity",
        "amount",
    ],
    "inventory": ["sku_id", "sku_name", "quantity"],
    "stores": ["store_id", "store_name"],
}


def prepare_output_dir(value: str | None) -> Path | None:
    if not value:
        return None
    out_dir = Path(value).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.environ["DEALER_DATA_DIR"] = str(out_dir)
    return out_dir


def inspect_csv(path: Path, key_fields: list[str]) -> tuple[int, dict[str, int], list[str]]:
    if not path.is_file():
        return 0, dict.fromkeys(key_fields, 0), [f"{path.name} 缺失"]
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = set(reader.fieldnames or [])
        coverage = dict.fromkeys(key_fields, 0)
        row_count = 0
        for row in reader:
            row_count += 1
            for field in key_fields:
                if str(row.get(field) or "").strip():
                    coverage[field] += 1
    errors = [
        f"{path.stem}.{field} 关键字段缺失" for field in key_fields if field not in fieldnames
    ]
    return row_count, coverage, errors


def write_standard_summary(out_dir: Path) -> None:
    standard_rows: dict[str, int] = {}
    field_coverage: dict[str, dict[str, int]] = {}
    blocking_errors: list[str] = []
    warnings = [
        "仅完成标准表结构与关键字段覆盖检查；退货、取消、冲销、成本与库存对账口径仍需单独核验"
    ]

    for kind, key_fields in KEY_FIELDS.items():
        row_count, coverage, errors = inspect_csv(out_dir / f"{kind}.csv", key_fields)
        standard_rows[kind] = row_count
        field_coverage[kind] = coverage
        blocking_errors.extend(errors)
        if row_count > 0:
            for field, filled in coverage.items():
                if filled == 0:
                    blocking_errors.append(f"{kind}.{field} 关键字段为空")
                elif filled < row_count:
                    warnings.append(f"{kind}.{field} 覆盖不完整 ({filled}/{row_count})")
        elif kind == "inventory":
            warnings.append(
                "inventory_missing: 本次未抓到实时库存，库存与临期指标将严格标待核（绝不伪造 0）"
            )

    optional_tables = (
        "receivables",
        "payments",
        "purchases",
        "fees",
        "inventory_moves",
    )
    for opt_kind in optional_tables:
        opt_path = out_dir / f"{opt_kind}.csv"
        if opt_path.is_file():
            opt_rows, _, _ = inspect_csv(opt_path, [])
            standard_rows[opt_kind] = opt_rows

    mod_warn_path = out_dir / ".module_warnings.json"
    if mod_warn_path.is_file():
        try:
            mw_obj = json.loads(mod_warn_path.read_text(encoding="utf-8"))
            if isinstance(mw_obj, dict):
                for mw in mw_obj.get("warnings") or []:
                    mw_s = str(mw).strip()
                    if mw_s:
                        warnings.append(mw_s)
        except Exception:
            pass
        finally:
            mod_warn_path.unlink(missing_ok=True)

    status = "blocked" if blocking_errors else "warn_limited"
    scopes = (
        ["data_governance_only"]
        if blocking_errors
        else [
            "data_governance",
            "limited_sales_inventory_advice",
            "confidence_labeled_advice",
        ]
    )
    summary = {
        "contract_version": CONTRACT_VERSION,
        "contract_status": status,
        "blocking_errors": sorted(set(blocking_errors)),
        "warnings": sorted(set(warnings)),
        "field_coverage": field_coverage,
        "fact_support": {},
        "metric_support": {},
        "counting_basis": {
            "standard_rows.sales": "sales.csv 标准销售明细行数",
            "standard_rows.inventory": "inventory.csv 实时库存行数",
            "standard_rows.stores": "stores.csv 客户或门店档案行数",
            "standard_rows.receivables": "receivables.csv 客户应收快照行数（可选）",
            "standard_rows.payments": "payments.csv 资金收支与回款行数（可选）",
            "standard_rows.purchases": "purchases.csv 采购入库明细行数（可选）",
            "standard_rows.fees": "fees.csv 经营费用支出行数（可选）",
            "standard_rows.inventory_moves": "inventory_moves.csv 库存盘盈盘亏调整行数（可选）",
        },
        "llm_allowed_scopes": scopes,
        "standard_rows": standard_rows,
    }
    for name in (
        "sales.csv",
        "inventory.csv",
        "stores.csv",
        "receivables.csv",
        "payments.csv",
        "purchases.csv",
        "fees.csv",
        "inventory_moves.csv",
    ):
        path = out_dir / name
        if path.is_file():
            with contextlib.suppress(OSError):
                path.chmod(0o600)
    summary_path = out_dir / "summary.json"
    write_secure_json(summary_path, summary)


def main() -> int:
    parser = argparse.ArgumentParser(description="舟谱插件入口（从配置读凭据，凭据不进命令行）")
    parser.add_argument(
        "--config", required=True, help="配置文件路径（含 zhoupu.jwt / cid / host）"
    )
    parser.add_argument("--out-dir", help="标准产物输出目录（缺省用配置或默认值）")
    parser.add_argument("--start-date", help="起始营业日 YYYY-MM-DD")
    parser.add_argument("--end-date", help="结束营业日 YYYY-MM-DD")
    parser.add_argument("--dry-run", action="store_true", help="只验证凭据和只读接口，不写标准产物")
    args = parser.parse_args()

    out_dir = prepare_output_dir(args.out_dir)

    config_path = Path(args.config)
    if not config_path.is_file():
        print(json.dumps({"status": "failed", "error_kind": "config_missing"}, ensure_ascii=False))
        return 2

    try:
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
    except Exception:
        print(
            json.dumps({"status": "failed", "error_kind": "config_unreadable"}, ensure_ascii=False)
        )
        return 2

    node = cfg.get("zhoupu") or {}
    jwt = (node.get("jwt") or "").strip()
    if jwt.lower().startswith("bearer "):
        jwt = jwt[7:].strip()
    cid = str(node.get("cid") or "").strip()
    if not jwt or not cid:
        # 只报缺什么，绝不回显已有值
        missing = [k for k, v in (("jwt", jwt), ("cid", cid)) if not v]
        print(
            json.dumps(
                {"status": "failed", "error_kind": "credential_missing", "missing": missing},
                ensure_ascii=False,
            )
        )
        return 3

    argv = ["--source", "zhoupu", "--jwt", jwt, "--cid", cid]
    host = (node.get("host") or "").strip()
    if host:
        validate_http_url(host, allowed_hosts=("zhoupudata.com",), allow_http=False)
        argv += ["--host", host]
    uid = str(node.get("uid") or "").strip()
    if uid:
        argv += ["--uid", uid]
    if args.start_date:
        argv += ["--start-date", args.start_date]
    if args.end_date:
        argv += ["--end-date", args.end_date]

    # 禁止 import_data 将 JWT 回写进 out_dir/config.json（避免 0644 竞争窗口与残留）
    os.environ["SMB_SKIP_CONFIG_WRITE"] = "1"

    # 进程内调用：凭据只在本进程内存里，不出现在任何子进程命令行
    import import_data

    if args.dry_run:
        client = import_data.ZhoupuClient(
            jwt_token=jwt, cid=cid, uid=uid or None, host=host or import_data.DEFAULT_ZHOUPU_HOST
        )
        response, http_status = client.request_json(
            "POST",
            "/saas/pro/goods-price-plan/page",
            data={"current": 1, "pageNum": 1, "pageSize": 1, "size": 1},
        )
        code = import_data.pick_first(response, ("code",), 0)
        if http_status in (401, 403) or code in (10064, "10064"):
            print(
                json.dumps({"status": "failed", "error_kind": "blocked_auth"}, ensure_ascii=False)
            )
            return 4
        if http_status != 200 or code not in (0, 200, "0", "200"):
            print(
                json.dumps(
                    {"status": "failed", "error_kind": "upstream_rejected"}, ensure_ascii=False
                )
            )
            return 5
        records, _total = client.extract_records(response)
        print(
            json.dumps(
                {"status": "ok", "probe": "goods", "records_observed": len(records)},
                ensure_ascii=False,
            )
        )
        return 0

    saved = sys.argv
    try:
        sys.argv = ["import_data.py", *argv]
        import_data.main()
        exit_code = 0
        if exit_code == 0 and out_dir is not None:
            write_standard_summary(out_dir)
        return exit_code
    finally:
        sys.argv = saved
        if out_dir is not None:
            # import_data 会把 JWT 写回 DATA_DIR/config.json；DSH 只需要标准产物，
            # 临时凭据由 Local Core 单独管理，不能残留在产物目录。
            (out_dir / "config.json").unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
