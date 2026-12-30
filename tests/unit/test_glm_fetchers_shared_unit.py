"""w2-fetchers-shared-unit：fetchers/_shared 纯逻辑模块的离线单元测试。"""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

SHARED_DIR = Path(__file__).resolve().parents[2] / "fetchers" / "_shared"


def _load_shared(name: str) -> Any:
    if str(SHARED_DIR) not in sys.path:
        sys.path.insert(0, str(SHARED_DIR))
    full_name = f"_smb_shared_unit_{name}"
    if full_name in sys.modules:
        return sys.modules[full_name]
    spec = importlib.util.spec_from_file_location(full_name, SHARED_DIR / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    spec.loader.exec_module(module)
    return module


token_parser = _load_shared("token_parser")


def _b64(obj: dict[str, Any]) -> str:
    raw = base64.urlsafe_b64encode(json.dumps(obj).encode("utf-8")).decode("ascii")
    return raw.rstrip("=")


def _jwt(payload: dict[str, Any]) -> str:
    return f"{_b64({'alg': 'HS256', 'typ': 'JWT'})}.{_b64(payload)}.sigsigsigsig"


def test_normalize_jwt_token_strips_bearer_quotes_and_urlencoding() -> None:
    token = _jwt({"cid": "c1"})

    assert token_parser.normalize_jwt_token(f'  "Bearer {token}"  ') == token
    assert token_parser.normalize_jwt_token(f"Bearer%20{token}") == token


def test_normalize_jwt_token_blank_returns_empty() -> None:
    assert token_parser.normalize_jwt_token("") == ""
    assert token_parser.normalize_jwt_token("   ") == ""


def test_parse_json_input_returns_token_and_hints() -> None:
    token = _jwt({"exp": 4102444800, "cid": "c-9"})
    raw = json.dumps({"token": f"Bearer {token}", "cid": "c-9", "uid": "u-1", "host": "h"})

    out = token_parser.parse_zhoupu_token_input(raw)

    assert out["token"] == token
    assert out["jwt"] == token
    assert out["cid"] == "c-9"
    assert out["uid"] == "u-1"
    assert out["host"] == "h"


def test_parse_json_input_malformed_raises_value_error() -> None:
    with pytest.raises(json.JSONDecodeError):
        token_parser.parse_zhoupu_token_input('{"token": "abc",')


def test_parse_json_input_missing_token_yields_empty() -> None:
    out = token_parser.parse_zhoupu_token_input('{"cid": "c-9"}')

    assert out["token"] == ""
    assert out["cid"] == "c-9"


def test_decode_jwt_payload_reads_exp_and_detects_expiry() -> None:
    expired = token_parser._decode_jwt_dict(_jwt({"exp": 1, "cid": "c"}))
    live = token_parser._decode_jwt_dict(_jwt({"exp": 4102444800, "cid": "c"}))

    assert expired.get("exp") == 1
    assert expired["exp"] < live["exp"]
    assert live.get("exp") == 4102444800


def test_decode_jwt_malformed_and_missing_fields_return_empty() -> None:
    assert token_parser._decode_jwt_dict("not-a-jwt") == {}
    assert token_parser._decode_jwt_dict("a.!!!.c") == {}
    assert token_parser._decode_jwt_dict("") == {}
    assert token_parser._decode_jwt_dict(f"{_b64([1, 2])}.x.y") == {}


def test_parse_curl_header_prefers_token_with_exp_and_cid() -> None:
    weak = _jwt({"foo": "bar"})
    strong = _jwt({"exp": 4102444800, "cid": "c-2"})
    text = (
        "curl 'https://x.zhoupudata.com/api/p' "
        f"-H 'authorization: Bearer {weak}' -b 'cid=c-2; authorization={strong}'"
    )

    out = token_parser.parse_zhoupu_token_input(text)

    assert out["token"] == strong
    assert out["cid"] == "c-2"
    assert out["host"] == "https://x.zhoupudata.com"


def test_parse_empty_and_plain_garbage_input() -> None:
    assert token_parser.parse_zhoupu_token_input("") == {}
    assert token_parser.parse_zhoupu_token_input("hello world")["token"] == "hello world"


def test_parse_curl_without_token_returns_empty_token() -> None:
    out = token_parser.parse_zhoupu_token_input(
        "curl 'https://x.zhoupudata.com/api/p' -H 'accept: application/json'"
    )

    assert out["token"] == ""
    assert out["host"] == "https://x.zhoupudata.com"


formatters = _load_shared("formatters")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1234567.89", "¥1,234,568"),
        (9999.999, "¥10,000.00"),
        (-1234.5, "¥-1,234.50"),
        (None, "¥0.00"),
        ("abc", "¥0.00"),
        ("", "$0.00"),
    ],
)
def test_fmt_money(value: object, expected: str) -> None:
    prefix = "$" if value == "" else "¥"
    assert formatters.fmt_money(value, prefix) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [("20.55", "20.6%"), (-0.125, "-0.1%"), (None, "0.0%"), ("x", "0.0%"), (0.5, "0.5%")],
)
def test_fmt_pct(value: object, expected: str) -> None:
    assert formatters.fmt_pct(value) == expected


def test_fmt_number_rounding_and_decimals() -> None:
    assert formatters.fmt_number("1234.567") == "1,235"
    assert formatters.fmt_number("1234.567", 2) == "1,234.57"
    assert formatters.fmt_number(None) == "0"
    assert formatters.fmt_number(-0.4) == "-0"


def test_fmt_days() -> None:
    assert formatters.fmt_days("45.6") == "46天"
    assert formatters.fmt_days(None) == "0天"
    assert formatters.fmt_days("n/a") == "0天"


def test_trend_arrow_thresholds() -> None:
    assert formatters.trend_arrow(110, 100) == "↑"
    assert formatters.trend_arrow(90, 100) == "↓"
    assert formatters.trend_arrow(100.5, 100) == "→"
    assert formatters.trend_arrow(None, 100) == "→"


def test_trend_arrow_zero_previous_base() -> None:
    assert formatters.trend_arrow(1, 0) == "↑"
    assert formatters.trend_arrow(-1, 0) == "↓"


def test_trend_emoji_direction() -> None:
    assert formatters.trend_emoji(120, 100) == "📈"
    assert formatters.trend_emoji(120, 100, higher_is_better=False) == "📉"
    assert formatters.trend_emoji(80, 100) == "📉"
    assert formatters.trend_emoji(100, 100) == "➡️"
    assert formatters.trend_emoji("x", 1) == ""


def test_make_table_empty_rows() -> None:
    assert formatters.make_table(["a"], []) == "（无数据）"


def test_make_table_pads_chinese_and_fills_short_rows() -> None:
    out = formatters.make_table(["名称", "值"], [["门店", 5], ["短"]], col_widths=[8, 4])

    lines = out.split("\n")
    assert lines[0].startswith("┌─")
    assert lines[-1].startswith("└─")
    assert "名称" in lines[1]
    assert "│ 门店     │ 5    │" in lines[3]
    assert "│ 短       │      │" in lines[4]


def test_make_bar_ratio_and_invalid_input() -> None:
    out = formatters.make_bar("x", 25, 100, width=10)
    assert out.startswith("x [██░░░░░░░░] 25.0%")

    assert formatters.make_bar("x", 200, 100, width=4).count("█") == 4
    assert formatters.make_bar("x", "a", 0, width=4).count("░") == 4


def test_section_header() -> None:
    out = formatters.section_header("标题", width=5)

    assert out == "\n━━━━━\n  标题\n━━━━━"


data_loader = _load_shared("data_loader")


@pytest.fixture
def data_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "dealer"
    monkeypatch.setattr(data_loader, "DATA_DIR", str(root))
    monkeypatch.setattr(data_loader, "RAW_DIR", str(root / "raw"))
    monkeypatch.setattr(data_loader, "REPORTS_DIR", str(root / "reports"))
    monkeypatch.setattr(data_loader, "CONFIG_FILE", str(root / "config.json"))
    monkeypatch.setattr(data_loader, "SALES_CSV", str(root / "sales.csv"))
    monkeypatch.setattr(data_loader, "INVENTORY_CSV", str(root / "inventory.csv"))
    monkeypatch.setattr(data_loader, "STORES_CSV", str(root / "stores.csv"))
    return root


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1,234.5", 1234.5),
        ("¥88", 88.0),
        ("（12.00）", -12.0),
        ("3件", 3.0),
        (True, 0.0),
        (None, 0.0),
        ("", 0.0),
        ("abc", 0.0),
    ],
)
def test_safe_float(value: object, expected: float) -> None:
    assert data_loader.safe_float(value) == expected


def test_safe_float_default_is_preserved_for_missing_values() -> None:
    assert data_loader.safe_float(None, default=-1.0) == -1.0
    assert data_loader.safe_float("", default=9.5) == 9.5
    assert data_loader.safe_int("12.9", 7) == 12
    assert data_loader.safe_int(None, 7) == 7


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-01-02", datetime(2026, 1, 2)),
        ("2026/01/02", datetime(2026, 1, 2)),
        ("2026/01/02 03:04:05", datetime(2026, 1, 2, 3, 4, 5)),
        ("2026.01.02 03:04:05", None),
        ("", None),
        (None, None),
        ("not-a-date", None),
    ],
)
def test_safe_date(value: object, expected: datetime | None) -> None:
    assert data_loader.safe_date(value) == expected


def test_load_csv_missing_file_returns_empty(tmp_path: Path) -> None:
    assert data_loader.load_csv(str(tmp_path / "nope.csv")) == []


def test_save_and_load_csv_roundtrip(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "rows.csv"
    rows = [{"sku_id": "1", "amount": "10.5"}, {"sku_id": "2", "amount": "¥20"}]

    data_loader.save_csv(str(target), rows)

    assert target.exists()
    assert target.read_bytes().startswith(b"\xef\xbb\xbf")
    assert data_loader.load_csv(str(target)) == rows


def test_save_csv_empty_rows_writes_nothing(tmp_path: Path) -> None:
    target = tmp_path / "rows.csv"

    data_loader.save_csv(str(target), [])

    assert not target.exists()


def test_save_csv_explicit_fieldnames(tmp_path: Path) -> None:
    target = tmp_path / "rows.csv"

    data_loader.save_csv(str(target), [{"b": 2, "a": 1}], fieldnames=["b", "a"])

    assert target.read_text(encoding="utf-8-sig").splitlines()[0] == "b,a"
    assert data_loader.load_csv(str(target)) == [{"b": "2", "a": "1"}]


def test_ensure_dirs_creates_all_three(data_dirs: Path) -> None:
    data_loader.ensure_dirs()

    assert data_dirs.is_dir()
    assert (data_dirs / "raw").is_dir()
    assert (data_dirs / "reports").is_dir()
    data_loader.ensure_dirs()


def test_load_config_default_when_missing_and_roundtrip(data_dirs: Path) -> None:
    default = data_loader.load_config()

    assert default["industry"] == "副食"
    assert "created_at" in default

    data_loader.save_config({"industry": "饮料"})

    assert data_loader.load_config() == {"industry": "饮料"}


def test_typed_loaders_and_data_exists(data_dirs: Path) -> None:
    assert data_loader.data_exists() is False

    data_loader.save_csv(data_loader.SALES_CSV, [{"order_id": "A1", "quantity": "3"}])
    data_loader.save_csv(data_loader.INVENTORY_CSV, [{"sku_id": "S1"}])
    data_loader.save_csv(data_loader.STORES_CSV, [{"store_id": "T1"}])

    assert data_loader.data_exists() is True
    assert data_loader.load_sales() == [{"order_id": "A1", "quantity": "3"}]
    assert data_loader.load_inventory() == [{"sku_id": "S1"}]
    assert data_loader.load_stores() == [{"store_id": "T1"}]


def test_get_date_range_ignores_unparseable_rows() -> None:
    rows = [
        {"order_date": "2026-03-05"},
        {"order_date": "bad"},
        {"order_date": "2026/01/01"},
        {"order_date": ""},
    ]

    assert data_loader.get_date_range(rows) == (datetime(2026, 1, 1), datetime(2026, 3, 5))
    assert data_loader.get_date_range([]) == (None, None)


@pytest.mark.parametrize(
    "row",
    [
        {"business_attr": "cx"},
        {"business_attr_name": "促销活动"},
        {"promotion_cost": "5"},
    ],
)
def test_is_promo_order_true(row: dict[str, object]) -> None:
    assert data_loader.is_promo_order(row) is True


def test_is_promo_order_false() -> None:
    assert data_loader.is_promo_order({"business_attr": "SX", "promotion_cost": "0"}) is False
    assert data_loader.is_promo_order({}) is False


def test_save_report_writes_into_reports(data_dirs: Path) -> None:
    path = data_loader.save_report("r.md", "内容")

    assert Path(path) == data_dirs / "reports" / "r.md"
    assert Path(path).read_text(encoding="utf-8") == "内容"


metric_contract = _load_shared("metric_contract")

SUPPORTED = metric_contract.SUPPORTED
WARNING = metric_contract.WARNING
BLOCKED = metric_contract.BLOCKED
UNSUPPORTED = metric_contract.UNSUPPORTED


def _sales_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "order_date": "2026-01-02",
        "sku_id": "S1",
        "sku_name": "可乐",
        "quantity": "10",
        "amount": "100",
        "cost_amount": "80",
        "gross_profit": "20",
        "return_amount": "0",
        "return_source": "erp_negative_line",
        "sign_diff_amount": "0",
    }
    row.update(overrides)
    return row


def _inventory_row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "sku_id": "S1",
        "sku_name": "可乐",
        "quantity": "5",
        "total_value": "40",
        "stocktake_at": "2026-01-01",
    }
    row.update(overrides)
    return row


def _store_row() -> dict[str, object]:
    return {"store_id": "T1", "store_name": "小店"}


def _full_rows() -> dict[str, list[dict[str, object]]]:
    return {
        "sales": [_sales_row(), _sales_row(sku_id="S2", order_date="2026-01-03")],
        "inventory": [_inventory_row()],
        "stores": [_store_row()],
    }


def _full_support(**overrides: object) -> dict[str, object]:
    kwargs: dict[str, object] = {
        "field_coverage": {},
        "row_counts": {"sales": 2, "inventory": 1, "stores": 1},
        "rows_by_table": _full_rows(),
    }
    kwargs.update(overrides)
    return metric_contract.build_core_fact_support(**kwargs)


def _facts(facts: dict[str, object], name: str) -> str:
    return str(facts[name]["status"])


def _metrics(facts: dict[str, object]) -> dict[str, object]:
    return metric_contract.build_metric_support(facts)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("pass", SUPPORTED),
        ("WARN_LIMITED", WARNING),
        ("missing", BLOCKED),
        ("", UNSUPPORTED),
        (None, UNSUPPORTED),
        ("whatever", UNSUPPORTED),
    ],
)
def test_normalize_support_status(raw: object, expected: str) -> None:
    assert metric_contract.normalize_support_status(raw) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0, True), (" 0 ", True), (None, False), ("--", False), ("N/A", False), (True, False)],
)
def test_value_is_available(value: object, expected: bool) -> None:
    assert metric_contract.value_is_available(value) is expected


def test_finite_number_and_date_parsing() -> None:
    assert metric_contract.finite_number("¥1,234.5") == 1234.5
    assert metric_contract.finite_number("12%") is None
    assert metric_contract.finite_number(float("nan")) is None
    assert metric_contract.finite_number(True) is None
    assert metric_contract.parse_date_value("2026/01/02") == datetime(2026, 1, 2)
    assert metric_contract.parse_date_value(1767225600) is not None
    assert metric_contract.parse_date_value("unknown") is None
    assert metric_contract.parse_date_value([1]) is None


def test_contract_gate_status() -> None:
    assert metric_contract.contract_gate_status("pass") == SUPPORTED
    assert metric_contract.contract_gate_status("pass", blocking_errors=["e"]) == BLOCKED
    assert metric_contract.contract_gate_status("pass", blocking_errors=[""]) == SUPPORTED
    gate = metric_contract.contract_gate_status("pass", llm_allowed_scopes=["data_governance_only"])
    assert gate == BLOCKED
    assert metric_contract.contract_gate_status("weird") == UNSUPPORTED


def test_restrictive_status_and_merge_never_promotes() -> None:
    assert metric_contract.restrictive_status(SUPPORTED, WARNING, UNSUPPORTED) == UNSUPPORTED
    assert metric_contract.restrictive_status(BLOCKED, UNSUPPORTED) == BLOCKED
    assert metric_contract.restrictive_status() == UNSUPPORTED

    local = {"a": metric_contract.support_item(WARNING, "r", required_facts=["x"])}
    merged = metric_contract.restrictive_merge_support(local, {"a": {"status": "pass"}, "b": {}})
    assert merged["a"]["status"] == WARNING
    assert merged["b"]["status"] == UNSUPPORTED
    assert "missing_local_contract" in merged["b"]["reason_codes"]


def test_metric_gate_permissions_follow_status() -> None:
    gate = metric_contract.MetricGate("warn")
    assert gate.status == WARNING
    assert gate.numeric_allowed is True
    assert gate.definitive_allowed is False
    assert metric_contract.MetricGate(SUPPORTED).definitive_allowed is True
    assert metric_contract.MetricGate(BLOCKED).numeric_allowed is False
    assert metric_contract.MetricGate.from_item("junk").status == UNSUPPORTED
    assert metric_contract.MetricGate.from_item(None).reason_codes == ["missing_metric_support"]


def test_core_fact_support_full_rows_are_supported() -> None:
    facts = _full_support()

    assert _facts(facts, "sales_detail") == SUPPORTED
    assert _facts(facts, "sales_amount_basis") == SUPPORTED
    assert _facts(facts, "sales_cost_basis") == SUPPORTED
    assert _facts(facts, "inventory_snapshot") == SUPPORTED
    assert _facts(facts, "returns") == SUPPORTED
    assert _facts(facts, "gross_profit_basis") == SUPPORTED
    assert _facts(facts, "stocktake") == SUPPORTED
    assert _facts(facts, "sign_diff_basis") == SUPPORTED
    assert _facts(facts, "stores_master") == SUPPORTED
    assert facts["time_grain_basis"]["evidence"]["analysis_window"]["end"] == "2026-01-03"


def test_core_fact_support_unwired_ledgers_stay_fail_closed() -> None:
    facts = _full_support()

    assert _facts(facts, "receivables_ledger") == UNSUPPORTED
    assert _facts(facts, "collection_facts") == UNSUPPORTED
    assert _facts(facts, "payables_ledger") == UNSUPPORTED
    assert _facts(facts, "fee_rebate_policy") == UNSUPPORTED
    assert _facts(facts, "big_ledger_snapshot") == BLOCKED
    assert _facts(facts, "manufacturer_fee_ledger") == BLOCKED


def test_core_fact_support_empty_samples_use_three_states() -> None:
    facts = _full_support(rows_by_table={"sales": [], "inventory": [], "stores": []})

    assert _facts(facts, "sales_detail") == BLOCKED
    assert _facts(facts, "sales_amount_basis") == UNSUPPORTED
    assert _facts(facts, "sales_cost_basis") == UNSUPPORTED
    assert _facts(facts, "time_grain_basis") == BLOCKED
    assert _facts(facts, "inventory_snapshot") == BLOCKED
    assert _facts(facts, "returns") == WARNING
    assert _facts(facts, "stocktake") == WARNING
    assert facts["sales_detail"]["missing_fields"] == [
        "sales.order_date",
        "sales.sku_id|sku_name",
        "sales.quantity",
    ]


def test_core_fact_support_missing_table_blocks_inventory() -> None:
    facts = _full_support(row_counts={"sales": 2, "inventory": 0, "stores": 0}, rows_by_table=None)

    assert _facts(facts, "inventory_snapshot") == BLOCKED
    assert _facts(facts, "stores_master") == BLOCKED
    assert _facts(facts, "sales_amount_basis") == UNSUPPORTED


def test_core_fact_support_partial_coverage_is_warning_with_boundary() -> None:
    rows = _full_rows()
    rows["sales"].append(_sales_row(amount="", gross_profit=""))

    facts = _full_support(row_counts={"sales": 3}, rows_by_table=rows)
    item = facts["sales_amount_basis"]

    assert item["status"] == WARNING
    assert item["numeric_allowed"] is True
    assert item["definitive_allowed"] is False
    assert item["evidence"]["coverage"] == pytest.approx(2 / 3)
    assert "2/3" in item["boundary"]


def test_core_fact_support_contract_blocked_overrides_everything() -> None:
    facts = _full_support(blocking_errors=["sales.amount 缺失"])

    for name in ("sales_detail", "sales_amount_basis", "inventory_snapshot", "stores_master"):
        assert _facts(facts, name) == BLOCKED
    assert _facts(facts, "gross_profit_basis") == BLOCKED


def test_core_fact_support_without_rows_falls_back_to_field_coverage() -> None:
    coverage = {"sales": {"order_date": 5, "sku_id": 5, "quantity": 5, "amount": 5}}

    facts = metric_contract.build_core_fact_support(coverage, row_counts={"sales": 5})

    assert _facts(facts, "sales_detail") == SUPPORTED
    assert _facts(facts, "sales_amount_basis") == SUPPORTED
    assert _facts(facts, "inventory_snapshot") == BLOCKED


def test_metric_support_full_data_thresholds() -> None:
    metrics = _metrics(_full_support())

    assert set(metrics) == set(metric_contract.KNOWN_METRICS)
    assert _facts(metrics, "sales_amount") == SUPPORTED
    assert _facts(metrics, "net_sales") == SUPPORTED
    assert _facts(metrics, "gross_profit") == SUPPORTED
    assert _facts(metrics, "inventory_turnover") == SUPPORTED
    assert _facts(metrics, "gmroi") == SUPPORTED
    assert _facts(metrics, "morning_brief") == SUPPORTED
    assert _facts(metrics, "sign_diff_amount") == SUPPORTED
    assert _facts(metrics, "sign_diff_rate") == SUPPORTED
    assert _facts(metrics, "net_profit") == UNSUPPORTED
    assert _facts(metrics, "receivable_alert") == UNSUPPORTED
    assert _facts(metrics, "collection_rate") == UNSUPPORTED
    assert _facts(metrics, "cash_conversion_cycle") == UNSUPPORTED
    assert _facts(metrics, "big_ledger_result") == BLOCKED
    assert _facts(metrics, "manufacturer_fee_alert") == BLOCKED


def test_metric_support_empty_data_fail_closed() -> None:
    metrics = _metrics(_full_support(rows_by_table={"sales": [], "inventory": [], "stores": []}))

    assert _facts(metrics, "sales_amount") == BLOCKED
    assert _facts(metrics, "morning_brief") == BLOCKED
    assert _facts(metrics, "net_sales") == UNSUPPORTED
    assert _facts(metrics, "gross_profit") == UNSUPPORTED
    assert _facts(metrics, "sign_diff_rate") == UNSUPPORTED
    assert metrics["sales_amount"]["numeric_allowed"] is False
    assert "metric_blocked" in metrics["sales_amount"]["reason_codes"]


def test_metric_support_zero_denominator_blocks_ratio() -> None:
    rows = _full_rows()
    rows["inventory"] = [_inventory_row(quantity="0", total_value="0")]
    metrics = _metrics(_full_support(rows_by_table=rows))

    assert "zero_denominator" in metrics["gmroi"]["reason_codes"]
    assert _facts(metrics, "gmroi") == BLOCKED
    assert _facts(metrics, "inventory_turnover") == SUPPORTED


def test_metric_support_contract_warning_limits_all_metrics() -> None:
    metrics = metric_contract.build_metric_support(_full_support(), contract_status="warn_limited")

    assert _facts(metrics, "sales_amount") == WARNING
    assert _facts(metrics, "morning_brief") == WARNING
    assert metrics["sales_amount"]["numeric_allowed"] is True
    assert metrics["sales_amount"]["definitive_allowed"] is False
    assert "contract_warning" in metrics["sales_amount"]["reason_codes"]
    assert _facts(metrics, "big_ledger_result") == BLOCKED


def test_metric_support_contract_blocked_spares_local_ledger_only() -> None:
    metrics = _metrics(_full_support(blocking_errors=["e"]))

    assert _facts(metrics, "sales_amount") == BLOCKED
    assert metrics["sales_amount"]["evidence"]["contract_gate"]["applicable"] is True
    ledger_gate = metrics["big_ledger_result"]["evidence"]["contract_gate"]
    assert ledger_gate["applicable"] is False
    assert ledger_gate["status"] == "not_applicable"
    assert "contract_blocked" not in metrics["big_ledger_result"]["reason_codes"]


def test_metric_support_missing_returns_downgrades_net_sales_to_warning() -> None:
    rows = _full_rows()
    for row in rows["sales"]:
        row.pop("return_source")

    facts = _full_support(rows_by_table=rows)

    assert _facts(facts, "returns") == WARNING
    assert facts["returns"]["evidence"]["confirmation"]["nonzero_fact_present"] is False

    metrics = _metrics(facts)

    assert _facts(metrics, "net_sales") == WARNING
    assert "退货" in metrics["net_sales"]["boundary"]


def test_metric_support_return_policy_confirm_unlocks_zero_returns() -> None:
    rows = _full_rows()
    for row in rows["sales"]:
        row.pop("return_source")

    facts = _full_support(rows_by_table=rows, return_policy_confirmed=True)

    assert _facts(facts, "returns") == SUPPORTED
    assert _facts(_metrics(facts), "net_sales") == SUPPORTED


def test_bucket_metric_support() -> None:
    buckets = metric_contract.bucket_metric_support(
        {
            "a": {"status": "pass"},
            "b": {"status": "warn"},
            "c": {"status": "blocked"},
            "d": "junk",
        }
    )

    assert buckets == {
        "metrics_supported": ["a"],
        "metrics_warning": ["b"],
        "metrics_blocked": ["c"],
        "metrics_unsupported": [],
    }
    assert metric_contract.bucket_metric_support(None)["metrics_supported"] == []


def _load_fetcher_file(rel_path: str, mod_name: str) -> Any:
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    file_path = SHARED_DIR.parent / rel_path
    spec = importlib.util.spec_from_file_location(mod_name, file_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def test_load_config_rejects_non_dict_json(data_dirs: Path) -> None:
    data_loader.ensure_dirs()
    Path(data_loader.CONFIG_FILE).write_text("[]", encoding="utf-8")

    with pytest.raises(ValueError, match="期望 JSON 对象"):
        data_loader.load_config()


def test_yifenxiao_load_json_safe_rejects_and_backs_up_non_dict(tmp_path: Path) -> None:
    config_io = _load_fetcher_file("yifenxiao/config_io.py", "_smb_audit_yfx_config_io")
    bad = tmp_path / "cfg.json"
    bad.write_text('["not-a-dict"]', encoding="utf-8")

    with pytest.raises(RuntimeError, match="已损坏"):
        config_io.load_json_safe(bad)

    backups = list(tmp_path.glob("cfg.json.corrupt.*"))
    assert len(backups) == 1
    assert config_io.load_json_safe(bad, on_corrupt="empty") == {}


def test_tplus_and_hyc_infer_kind_handle_null_record_path_and_url() -> None:
    tplus = _load_fetcher_file(
        "yonyou_tplus/chanjet_tplus_auto_refresh.py", "_smb_audit_tplus_refresh"
    )
    hyc = _load_fetcher_file(
        "yongyou_haoyecai/chanjet_hyc_auto_refresh.py", "_smb_audit_hyc_refresh"
    )
    item: dict[str, Any] = {"kind": "unknown", "url": None, "extract": {"record_path": None}}
    payload = [{"sale_amount": 100, "order_no": "SO-1"}]

    assert tplus.infer_kind_from_payload(item, payload) == "sales"
    assert hyc.infer_kind_from_payload(item, payload) == "sales"


def test_tplus_login_ajax_call_rejects_non_dict_response(monkeypatch: pytest.MonkeyPatch) -> None:
    tplus = _load_fetcher_file(
        "yonyou_tplus/chanjet_tplus_auto_refresh.py", "_smb_audit_tplus_refresh"
    )

    class _FakeResp:
        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            return b'["unexpected-list"]'

    monkeypatch.setattr(tplus, "read_http_response", lambda req, timeout, opener: _FakeResp())

    with pytest.raises(RuntimeError, match="返回非对象 JSON"):
        tplus.login_ajax_call("https://tplus.example", object(), "ValidCloudUser", "{}")
