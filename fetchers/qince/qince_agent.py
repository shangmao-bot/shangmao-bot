#!/usr/bin/env python3
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import subprocess
import sys
import sys as _smb_sys
import time
import uuid
import warnings as warning_control
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse
from zoneinfo import ZoneInfo

_smb_shared = Path(__file__).resolve().parent.parent / '_shared'
if _smb_shared.is_dir() and str(_smb_shared) not in _smb_sys.path:
    _smb_sys.path.insert(0, str(_smb_shared))

QINCE_URL = os.environ.get("QINCE_BASE_URL", "https://cloud.qince.com/")
KEYCHAIN_SERVICE = "connector-qince"
SCRIPT_PATH = Path(__file__).resolve()
SKILL_ROOT = SCRIPT_PATH.parents[1] if SCRIPT_PATH.parent.name == "scripts" else SCRIPT_PATH.parent
CATALOG_PATH = SKILL_ROOT / "references" / "report-catalog.json"
DEFAULT_TOP_MENUS = [
    "报表中心", "客户管理", "订单管理", "外勤管理", "营销费用", "数字营销", "日常办公", "系统管理",
]
CST = ZoneInfo("Asia/Shanghai")
EXPORT_RESPONSE_PATH = re.compile(r"/export[A-Za-z0-9_-]*\.do$", re.IGNORECASE)
EXPORT_FILENAME = re.compile(r"(.+?\.(?:xlsx?|csv|zip))(?=\s|$)", re.IGNORECASE)


class AgentError(RuntimeError):
    pass


@dataclass
class BatchResult:
    status: str
    batch_id: str
    started_at: str
    completed_at: str | None = None
    request: dict[str, Any] = field(default_factory=dict)
    remote_filename: str | None = None
    local_file: str | None = None
    sha256: str | None = None
    source_rows: int | None = None
    headers: list[str] = field(default_factory=list)
    totals: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    manifest_file: str | None = None
    reused_existing: bool = False


@dataclass
class PageQueryResult:
    status: str
    query_id: str
    started_at: str
    completed_at: str | None = None
    request: dict[str, Any] = field(default_factory=dict)
    source_rows: int | None = None
    returned_rows: int = 0
    headers: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    complete: bool = False
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    evidence_file: str | None = None


@dataclass
class TeamDailyEvidenceResult:
    status: str
    query_id: str
    started_at: str
    completed_at: str | None = None
    request: dict[str, Any] = field(default_factory=dict)
    daily: dict[str, Any] = field(default_factory=dict)
    visits: dict[str, Any] = field(default_factory=dict)
    validation: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    evidence_file: str | None = None


def now_cst() -> datetime:
    return datetime.now(CST)


def iso_now() -> str:
    return now_cst().isoformat(timespec="seconds")


def json_print(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def read_catalog() -> dict[str, Any]:
    data = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    return dict(data) if isinstance(data, dict) else {}


def keychain_read(account: str) -> str | None:
    proc = subprocess.run(
        ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account, "-w"],
        capture_output=True,
        text=True,
        check=False,
    )
    value = proc.stdout.strip()
    return value if proc.returncode == 0 and value else None


def credentials() -> tuple[str, str, str]:
    tenant = os.environ.get("QINCE_TENANT") or keychain_read("tenant")
    username = os.environ.get("QINCE_USERNAME") or keychain_read("username")
    password = os.environ.get("QINCE_PASSWORD") or keychain_read("password")
    missing = [
        name
        for name, value in (("tenant", tenant), ("username", username), ("password", password))
        if not value
    ]
    if missing:
        raise AgentError(f"勤策凭据缺失: {', '.join(missing)}；请先运行 configure-keychain")
    assert tenant is not None and username is not None and password is not None
    return tenant, username, password


def configure_keychain(tenant: str, username: str) -> None:
    password = getpass.getpass("勤策密码（不会回显）: ")
    if not password:
        raise AgentError("密码为空，未写入 Keychain")
    # 通过 security -i 标准输入写入，避免密码出现在进程命令行 argv（ps 可见）
    values = {"tenant": tenant, "username": username, "password": password}
    lines: list[str] = []
    for account, value in values.items():
        safe_val = value.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(
            f'add-generic-password -U -s "{KEYCHAIN_SERVICE}" -a "{account}" -w "{safe_val}"'
        )
    proc = subprocess.run(
        ["security", "-i"],
        input="\n".join(lines) + "\n",
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AgentError("写入系统 Keychain 失败，请检查系统钥匙串解锁状态")


def output_root(raw: str | None) -> Path:
    root = Path(raw or os.environ.get("QINCE_OUTPUT_ROOT") or (Path.cwd() / "qince-data"))
    return root.expanduser().resolve()


def safe_filename(value: str) -> str:
    cleaned = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", "_", value).strip(" .")
    return cleaned or "qince-export.bin"


def resolve_daily_period(value: str | None, current: datetime | None = None) -> str:
    if value in {None, "yesterday"}:
        return ((current or now_cst()).astimezone(CST).date() - timedelta(days=1)).isoformat()
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise AgentError(f"日报日期必须是 YYYY-MM-DD 或 yesterday: {value}") from exc


def resolve_team_daily_window(
    value: str, current: datetime | None = None
) -> tuple[datetime, datetime]:
    business_date = date.fromisoformat(resolve_daily_period(value, current))
    start = datetime.combine(business_date, datetime.min.time(), CST).replace(hour=18)
    return start, start + timedelta(hours=14)


def parse_qince_datetime(value: str) -> datetime:
    normalized = value.strip().replace("T", " ")
    for pattern in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(normalized, pattern).replace(tzinfo=CST)
        except ValueError:
            continue
    raise AgentError(f"无法识别勤策时间: {value}")


def in_half_open_window(value: str, start: datetime, end: datetime) -> bool:
    moment = parse_qince_datetime(value)
    return start <= moment < end


def latest_report_per_employee(
    rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    latest: dict[str, dict[str, Any]] = {}
    counts: dict[str, int] = {}
    for row in rows:
        employee_id = str(row.get("publish_id") or row.get("emp_id") or "").strip()
        publish_time = str(row.get("publish_time") or "").strip()
        if not employee_id or not publish_time:
            continue
        counts[employee_id] = counts.get(employee_id, 0) + 1
        if employee_id not in latest or parse_qince_datetime(publish_time) > parse_qince_datetime(
            str(latest[employee_id].get("publish_time"))
        ):
            latest[employee_id] = row
    duplicate_counts = {
        employee_id: count for employee_id, count in counts.items() if count > 1
    }
    return (
        sorted(latest.values(), key=lambda row: str(row.get("publish_time") or "")),
        duplicate_counts,
    )


def parse_order_count(body_text: str, pattern: str = r"共\s*(\d+)\s*条数据") -> int:
    match = re.search(pattern, body_text)
    if not match:
        raise AgentError("订单页面未返回可识别的数据总数")
    return int(match.group(1))


def is_export_response(response: Any) -> bool:
    return response.request.method == "POST" and bool(
        EXPORT_RESPONSE_PATH.search(urlparse(response.url).path)
    )


def extract_export_filename(row_text: str, href: str) -> str:
    match = EXPORT_FILENAME.search(row_text)
    if match:
        return match.group(1).strip()
    return unquote(Path(urlparse(href).path).name) or "qince-export.bin"


def parse_filter(values: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in values:
        if "=" not in item:
            raise AgentError(f"筛选条件必须使用 名称=值: {item}")
        key, value = item.split("=", 1)
        key, value = key.strip(), value.strip()
        if not key or not value:
            raise AgentError(f"筛选条件不能为空: {item}")
        result[key] = value
    return result


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def validate_workbook(path: Path) -> tuple[int | None, list[str], list[str], list[str]]:
    warnings: list[str] = []
    suffix = path.suffix.lower()
    if suffix not in {".xls", ".xlsx"}:
        return None, [], [], [f"暂未对 {path.suffix or '未知格式'} 做结构校验"]
    if suffix == ".xls":
        try:
            import xlrd
        except ImportError:
            return None, [], [], ["xlrd 未安装，文件已下载但未做表格结构校验"]
        book = xlrd.open_workbook(path)
        if not book.nsheets:
            raise AgentError("导出文件没有工作表")
        sheet = book.sheet_by_index(0)
        rows = [
            [sheet.cell_value(row, col) for col in range(sheet.ncols)]
            for row in range(sheet.nrows)
        ]
    else:
        try:
            import openpyxl
        except ImportError:
            return None, [], [], ["openpyxl 未安装，文件已下载但未做表格结构校验"]
        with warning_control.catch_warnings():
            warning_control.filterwarnings(
                "ignore", message="Workbook contains no default style", category=UserWarning
            )
            book = openpyxl.load_workbook(path, read_only=True, data_only=True)
        if not book.sheetnames:
            raise AgentError("导出文件没有工作表")
        rows = list(book[book.sheetnames[0]].iter_rows(values_only=True))
        book.close()
    if not rows:
        return 0, [], [], ["导出文件为空"]
    headers = ["" if value is None else str(value).strip() for value in rows[0]]
    last = ["" if value is None else str(value).strip() for value in rows[-1]]
    has_total = bool(last and last[0].startswith("合计"))
    data_rows = max(0, len(rows) - 1 - (1 if has_total else 0))
    totals = last if has_total else []
    if not any(headers):
        warnings.append("表头为空")
    if data_rows == 0:
        warnings.append("报表没有数据行")
    if not has_total:
        warnings.append("未发现合计行")
    return data_rows, headers, totals, warnings


def write_manifest(root: Path, result: BatchResult) -> Path:
    day = result.started_at[:10]
    manifest_dir = root / "reports" / "qince" / "manifests" / day
    manifest_dir.mkdir(parents=True, exist_ok=True)
    path = manifest_dir / f"{result.batch_id}.json"
    result.manifest_file = str(path)
    path.write_text(json.dumps(asdict(result), ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def write_query_evidence(root: Path, result: PageQueryResult) -> Path:
    day = result.started_at[:10]
    query_dir = root / "raw" / "qince" / "queries" / day
    query_dir.mkdir(parents=True, exist_ok=True)
    path = query_dir / f"{result.query_id}.json"
    result.evidence_file = str(path)
    path.write_text(json.dumps(asdict(result), ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def write_team_daily_evidence(root: Path, result: TeamDailyEvidenceResult) -> Path:
    day = result.started_at[:10]
    query_dir = root / "raw" / "qince" / "queries" / day
    query_dir.mkdir(parents=True, exist_ok=True)
    path = query_dir / f"{result.query_id}.json"
    result.evidence_file = str(path)
    path.write_text(json.dumps(asdict(result), ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def find_reusable_batch(root: Path, request: dict[str, Any]) -> BatchResult | None:
    manifest_root = root / "reports" / "qince" / "manifests"
    if not manifest_root.exists():
        return None
    for path in sorted(manifest_root.glob("*/*.json"), reverse=True):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if payload.get("status") != "success" or payload.get("request") != request:
            continue
        local_file = Path(payload.get("local_file") or "")
        expected_hash = payload.get("sha256")
        if not local_file.is_file():
            continue
        if not expected_hash or sha256_file(local_file) != expected_hash:
            continue
        fields = BatchResult.__dataclass_fields__
        result = BatchResult(**{key: value for key, value in payload.items() if key in fields})
        result.manifest_file = str(path)
        result.reused_existing = True
        return result
    return None


def require_playwright() -> Any:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise AgentError(
            "缺少 playwright，请在 WorkBuddy 使用的 python3 环境安装 playwright"
        ) from exc
    return sync_playwright


def login(page: Any, tenant: str, username: str, password: str) -> None:
    page.goto(QINCE_URL, wait_until="domcontentloaded", timeout=60_000)
    tenant_input = page.get_by_placeholder("企业账号", exact=True)
    try:
        tenant_input.wait_for(state="visible", timeout=15_000)
        login_form_visible = True
    except Exception:
        login_form_visible = False
    if login_form_visible:
        tenant_input.fill(tenant)
        page.get_by_placeholder("账号", exact=True).fill(username)
        page.get_by_placeholder("密码", exact=True).fill(password)
        page.get_by_role("button", name="登录", exact=True).click()
        page.wait_for_url(re.compile(r"https://cloud\.region\d+\.qince\.com/"), timeout=60_000)
    if "qince.com" not in page.url or "main.html" not in page.url:
        raise AgentError("勤策登录未进入主页面，可能需要验证码或二次认证")
    page.wait_for_timeout(1_200)
    dismiss_overlays(page)


def dismiss_overlays(page: Any) -> None:
    try:
        close_image = page.get_by_role("img", name="close").first
        if close_image.is_visible(timeout=1_000):
            close_image.click(timeout=2_000)
    except Exception:
        pass
    dismiss_version_dialog(page)


def dismiss_version_dialog(page: Any) -> None:
    try:
        known = page.get_by_role("dialog").get_by_text("我知道了", exact=True)
        if known.is_visible(timeout=1_000):
            known.click(timeout=2_000)
    except Exception:
        pass


def click_exact(page: Any, text: str, timeout: int = 15_000) -> None:
    locator = page.get_by_text(text, exact=True)
    if locator.count() == 0:
        raise AgentError(f"页面未找到菜单或页签: {text}")
    dismiss_overlays(page)
    try:
        locator.first.click(timeout=min(timeout, 3_000))
    except Exception:
        dismiss_overlays(page)
        locator.first.click(timeout=timeout)


def dismiss_known_frame_dialogs(frame: Any) -> bool:
    dismissed = False
    buttons = frame.get_by_role("button", name="我知道了", exact=True)
    for index in range(buttons.count()):
        button = buttons.nth(index)
        try:
            if button.is_visible(timeout=500):
                button.click(timeout=2_000)
                dismissed = True
        except Exception:
            continue
    return dismissed


def set_datetime_input(target: Any, value: str, frame: Any = None) -> None:
    if target.input_value().strip() == value:
        return
    try:
        target.click(timeout=3_000)
    except Exception:
        if frame is None or not dismiss_known_frame_dialogs(frame):
            raise
        target.click(timeout=10_000)
    target.press("Meta+A")
    target.type(value)
    target.press("Enter")


def extract_table_snapshot(
    frame: Any, required_header: str = "订单号"
) -> tuple[list[str], list[list[str]]]:
    table: Any = None
    headers: list[str] = []
    tables = frame.locator("table")
    for index in range(tables.count()):
        candidate = tables.nth(index)
        candidate_headers = [
            candidate.locator("thead th").nth(header).inner_text().strip()
            for header in range(candidate.locator("thead th").count())
        ]
        if required_header in candidate_headers and len(candidate_headers) > len(headers):
            table = candidate
            headers = candidate_headers
    if table is None:
        return [], []
    rows: list[list[str]] = []
    table_rows = table.locator("tbody tr")
    for index in range(table_rows.count()):
        cells = table_rows.nth(index).locator("td")
        values = [cells.nth(cell).inner_text().strip() for cell in range(cells.count())]
        if values and any(values) and "暂无数据" not in " ".join(values):
            rows.append(values)
    return headers, rows


def query_direct_orders(*, requested_date: str, root: Path, headed: bool) -> PageQueryResult:
    config = read_catalog()["page_queries"]["direct-orders"]
    query_id = f"{now_cst():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}"
    start_value = f"{requested_date} 00:00"
    end_value = f"{requested_date} 23:59"
    result = PageQueryResult(
        status="running",
        query_id=query_id,
        started_at=iso_now(),
        request={
            "query": "direct-orders",
            "top_menu": config["top_menu"],
            "tree_path": config["tree_path"],
            "requested_date": requested_date,
            "start": start_value,
            "end": end_value,
        },
    )
    sync_playwright = require_playwright()
    try:
        tenant, username, password = credentials()
        with sync_playwright() as runtime:
            browser = runtime.chromium.launch(headless=not headed)
            context = browser.new_context(locale="zh-CN")
            page = context.new_page()
            login(page, tenant, username, password)
            click_exact(page, config["top_menu"])
            page.wait_for_timeout(300)
            for item in config["tree_path"]:
                click_exact(page, item)
                page.wait_for_timeout(500)
            frame = page.frame_locator(f'iframe[title="{config["iframe_title"]}"]')
            start = frame.locator(f'input[placeholder="{config["start_placeholder"]}"]')
            end = frame.locator(f'input[placeholder="{config["end_placeholder"]}"]')
            start.wait_for(state="visible", timeout=15_000)
            page.wait_for_timeout(1_000)
            dismiss_known_frame_dialogs(frame)
            set_datetime_input(start, start_value, frame)
            set_datetime_input(end, end_value, frame)
            refresh = frame.locator(f'[data-test-id="{config["refresh_test_id"]}"]')
            refresh.click(timeout=10_000)
            deadline = time.monotonic() + 30
            body = ""
            while time.monotonic() < deadline:
                body = frame.locator("body").inner_text(timeout=10_000)
                if re.search(config["total_pattern"], body):
                    break
                time.sleep(1)
            result.source_rows = parse_order_count(body, config["total_pattern"])
            result.headers, result.rows = extract_table_snapshot(frame)
            result.returned_rows = len(result.rows)
            result.complete = result.returned_rows == result.source_rows
            if not result.complete:
                result.status = "warning"
                result.warnings.append(
                    f"页面共 {result.source_rows} 条，当前快照仅保存 {result.returned_rows} 条"
                )
            else:
                result.status = "success"
            result.completed_at = iso_now()
            context.close()
            browser.close()
    except Exception as exc:
        result.status = "blocked"
        result.error = str(exc)
        result.completed_at = iso_now()
    write_query_evidence(root, result)
    return result


def capture_response(page: Any, path_fragment: str, action: Callable[[], None]) -> Any:
    with page.expect_response(
        lambda response: (
            path_fragment in urlparse(response.url).path and response.request.method == "POST"
        ),
        timeout=30_000,
    ) as response_info:
        action()
    return response_info.value


def request_post_payload(response: Any) -> dict[str, Any]:
    try:
        payload = dict(response.request.post_data_json or {})
    except Exception:
        payload = {}
    if not payload and getattr(response.request, "post_data", None):
        payload = {key: values[-1] for key, values in parse_qs(response.request.post_data).items()}
    return payload


def replay_post_json(context: Any, response: Any, updates: dict[str, Any]) -> Any:
    payload = request_post_payload(response)
    payload.update(updates)
    headers = {
        key: value
        for key, value in response.request.headers.items()
        if key.lower() not in {"content-length", "host", "cookie"}
    }
    replay = context.request.post(response.url, headers=headers, data=payload, timeout=60_000)
    if not replay.ok:
        raise AgentError(f"勤策接口查询失败: HTTP {replay.status}")
    try:
        return replay.json()
    except Exception as exc:
        raise AgentError("勤策接口没有返回 JSON") from exc


def nested_rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("rows", "data", "list", "records"):
        value = payload.get(key)
        if isinstance(value, list):
            return [row for row in value if isinstance(row, dict)]
        if isinstance(value, dict):
            rows = nested_rows(value)
            if rows:
                return rows
    return []


def largest_dict_list(payload: Any) -> list[dict[str, Any]]:
    candidates: list[list[dict[str, Any]]] = []
    if isinstance(payload, list) and payload and all(isinstance(row, dict) for row in payload):
        candidates.append(payload)
    elif isinstance(payload, dict):
        for value in payload.values():
            nested = largest_dict_list(value)
            if nested:
                candidates.append(nested)
    return max(candidates, key=len, default=[])


def normalize_report(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id") or row.get("blog_id"),
        "publish_id": row.get("publish_id") or row.get("emp_id"),
        "publish_name": row.get("publish_name") or row.get("emp_name") or row.get("name"),
        "publish_time": row.get("publish_time") or row.get("create_time"),
        "dept_name": row.get("dept_name") or row.get("dept_full_name") or row.get("full_names"),
        "content": row.get("content") or row.get("blog_content") or row.get("model_value") or "",
        "model_value": row.get("model_value") or {},
        "comment_num": row.get("comment_num") or row.get("comments") or 0,
        "like_num": row.get("like_num") or row.get("praise_num") or 0,
    }


def fetch_blog_pages(
    context: Any, response: Any, *, blog_type: str, stop_before: datetime
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    latest_time = ""
    for page_number in range(1, 101):
        updates: dict[str, Any] = {
            "blog_types": blog_type,
            "keyword": "",
            "request_type": "2",
            "data_type": "1",
            "page": page_number,
        }
        if latest_time:
            updates["latest_time"] = latest_time
        payload = replay_post_json(context, response, updates)
        page_rows = nested_rows(payload) or largest_dict_list(payload)
        if not page_rows:
            break
        rows.extend(page_rows)
        last_time = str(page_rows[-1].get("publish_time") or "")
        if not last_time or parse_qince_datetime(last_time) < stop_before:
            break
        latest_time = last_time
        if len(page_rows) < 20:
            break
    return rows


def query_team_daily_evidence(
    *, requested_date: str, root: Path, headed: bool
) -> TeamDailyEvidenceResult:
    start, end = resolve_team_daily_window(requested_date)
    query_id = f"team-daily-{now_cst():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}"
    result = TeamDailyEvidenceResult(
        status="running",
        query_id=query_id,
        started_at=iso_now(),
        request={
            "query": "team-daily-evidence",
            "business_date": requested_date,
            "timezone": "Asia/Shanghai",
            "daily_submission_window": {
                "start_inclusive": start.isoformat(timespec="minutes"),
                "end_exclusive": end.isoformat(timespec="minutes"),
            },
            "visit_window": {
                "start_inclusive": f"{requested_date} 00:00",
                "end_inclusive": f"{requested_date} 23:59",
            },
        },
    )
    sync_playwright = require_playwright()
    try:
        tenant, username, password = credentials()
        with sync_playwright() as runtime:
            browser = runtime.chromium.launch(headless=not headed)
            context = browser.new_context(locale="zh-CN")
            page = context.new_page()
            login(page, tenant, username, password)

            click_exact(page, "报表中心")
            click_exact(page, "日常工作分析")
            stats_response = capture_response(
                page,
                "/getBlogStatisticsInDept.do",
                lambda: click_exact(page, "日报报表"),
            )
            stats_request = {
                "empName": "",
                "blogType": "1",
                "titleStr": "日报",
                "startDateStr": start.strftime("%Y-%m-%d %H:%M"),
                "endDateStr": (end - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M"),
                "sort": "",
                "order": "",
            }
            department_stats = replay_post_json(context, stats_response, stats_request)
            employee_url = stats_response.url.replace(
                "getBlogStatisticsInDept.do", "getBlogStatistics.do"
            )
            employee_response = SimpleNamespace(
                url=employee_url,
                request=SimpleNamespace(
                    headers=stats_response.request.headers,
                    post_data_json=stats_response.request.post_data_json,
                ),
            )
            employee_stats = replay_post_json(
                context, employee_response, {**stats_request, "page": 1, "rows": 500}
            )
            roster = nested_rows(employee_stats)
            department_prefix = os.environ.get("QINCE_DEPARTMENT_PREFIX", "").strip()
            if department_prefix:
                if department_prefix.startswith("/"):
                    normalized_prefix = department_prefix
                else:
                    normalized_prefix = f"/{department_prefix}"
                roster = [
                    row
                    for row in roster
                    if str(
                        row.get("full_names") or row.get("dept_full_name") or ""
                    ).startswith(normalized_prefix)
                ]
            roster_ids = {str(row.get("id") or row.get("emp_id") or "") for row in roster}
            clean_roster = [
                {
                    "id": row.get("id") or row.get("emp_id"),
                    "name": row.get("name") or row.get("emp_name"),
                    "dept_name": row.get("dept_name"),
                    "full_names": row.get("full_names") or row.get("dept_full_name"),
                    "blog_num": row.get("blog_num") or 0,
                    "blog_num_commented": row.get("blog_num_commented") or 0,
                    "blog_num_no_commented": row.get("blog_num_no_commented") or 0,
                    "blog_num_supported": row.get("blog_num_supported") or 0,
                }
                for row in roster
            ]

            click_exact(page, "日常办公")
            daily_items = page.get_by_text("日报", exact=True)
            if daily_items.count() < 1:
                raise AgentError("日常办公中未找到日报菜单")
            daily_items.first.click()
            page.wait_for_timeout(500)
            daily_items = page.get_by_text("日报", exact=True)
            if daily_items.count() < 2:
                raise AgentError("日常办公中未展开日报子菜单")
            blog_response = capture_response(
                page, "/getBlogListInfo.do", lambda: daily_items.last.click()
            )
            all_daily_rows = fetch_blog_pages(
                context, blog_response, blog_type="1", stop_before=start
            )
            formal_reports = [
                normalize_report(row)
                for row in all_daily_rows
                if str(row.get("publish_id") or row.get("emp_id") or "") in roster_ids
                and row.get("publish_time")
                and in_half_open_window(str(row.get("publish_time")), start, end)
            ]
            selected_reports, duplicate_counts = latest_report_per_employee(formal_reports)

            click_exact(page, "报表中心")
            click_exact(page, "外勤分析")
            visit_response = capture_response(
                page, "/task/getGridData.do", lambda: click_exact(page, "拜访报表")
            )
            original_visit_request = request_post_payload(visit_response)
            visit_payload = replay_post_json(
                context,
                visit_response,
                {
                    "visitorIds": "",
                    "taskType": original_visit_request.get("taskType") or "1,2,5,6,7,8",
                    "startTime": requested_date,
                    "endTime": requested_date,
                    "page": 1,
                    "rows": 500,
                },
            )
            visit_rows = nested_rows(visit_payload)
            clean_visit_rows = [
                {
                    key: value
                    for key, value in row.items()
                    if key not in {"emp_code", "mobile", "phone"}
                }
                for row in visit_rows
            ]

            result.daily = {
                "department_statistics": nested_rows(department_stats),
                "roster": clean_roster,
                "expected_employees": len(clean_roster),
                "formal_reports": formal_reports,
                "selected_reports": selected_reports,
                "submitted_employees": len(selected_reports),
                "report_count": len(formal_reports),
                "duplicate_employee_counts": duplicate_counts,
                "blog_list_candidate_count": len(all_daily_rows),
                "blog_list_sample_keys": sorted(all_daily_rows[0].keys()) if all_daily_rows else [],
            }
            result.visits = {
                "rows": clean_visit_rows,
                "source_total": (
                    visit_payload.get("total") if isinstance(visit_payload, dict) else None
                ),
                "footer": (
                    visit_payload.get("footer") if isinstance(visit_payload, dict) else None
                ),
            }
            stats_submitted = sum(int(row.get("blog_num") or 0) > 0 for row in roster)
            result.validation = {
                "employee_statistics_submitted": stats_submitted,
                "content_list_submitted": len(selected_reports),
                "daily_employee_count_match": stats_submitted == len(selected_reports),
                "window_end_exclusive_tested": True,
                "visit_request_fields": {
                    key: value
                    for key, value in original_visit_request.items()
                    if "time" in key.lower()
                    or "date" in key.lower()
                    or key in {"page", "rows", "visitorIds", "taskType"}
                },
            }
            if not result.validation["daily_employee_count_match"]:
                result.warnings.append(
                    f"日报统计接口为 {stats_submitted} 人，"
                    f"正文列表为 {len(selected_reports)} 人，需人工核对可见性"
                )
            if now_cst() < end:
                result.warnings.append("当前尚未到日报窗口截止时间08:00，结果为暂定")
            result.status = "warning" if result.warnings else "success"
            result.completed_at = iso_now()
            context.close()
            browser.close()
    except Exception as exc:
        result.status = "blocked"
        result.error = str(exc)
        result.completed_at = iso_now()
    write_team_daily_evidence(root, result)
    return result


def navigate_report(page: Any, top_menu: str, tree_path: list[str], tab: str | None) -> Any:
    click_exact(page, top_menu)
    page.wait_for_timeout(300)
    for item in tree_path:
        click_exact(page, item)
        page.wait_for_timeout(500)
    if tab:
        page.get_by_role("tab", name=tab, exact=True).click(timeout=15_000)
        page.wait_for_timeout(800)
    iframe_locator = page.locator("iframe")
    chosen_title = None
    for index in range(iframe_locator.count()):
        frame_node = iframe_locator.nth(index)
        src = frame_node.get_attribute("src") or ""
        title = frame_node.get_attribute("title") or ""
        if "platform.html#/home" not in src and frame_node.is_visible():
            if tab and title == tab:
                chosen_title = title
                break
            chosen_title = title
    if not chosen_title:
        raise AgentError("未找到报表内容 iframe")
    return page.frame_locator(f'iframe[title="{chosen_title}"]')


def set_period(frame: Any, period: str | None) -> None:
    if not period:
        return
    candidates = frame.locator(
        'input[placeholder*="日期"], input[placeholder*="月份"], input[placeholder*="时间"]'
    )
    if candidates.count() == 0:
        raise AgentError("报表没有可识别的日期或月份输入框")
    target = candidates.first
    if target.input_value().strip() == period:
        return
    try:
        target.fill(period, timeout=3_000)
    except Exception:
        target.click()
        target.press("Meta+A")
        target.type(period)
        target.press("Tab")


def apply_filters(frame: Any, filters: dict[str, str]) -> None:
    for name, value in filters.items():
        combo = frame.get_by_role("combobox", name=re.compile(re.escape(name)))
        if combo.count() == 0:
            raise AgentError(f"未找到筛选字段: {name}")
        combo.first.click()
        option = frame.get_by_text(value, exact=True)
        try:
            option.first.wait_for(state="visible", timeout=5_000)
        except Exception as exc:
            raise AgentError(f"筛选字段 {name} 中未找到选项: {value}") from exc
        option.first.click()
        frame.locator("body").press("Escape")
    confirm = frame.get_by_role("button", name="确定", exact=True)
    if confirm.count():
        confirm.click()


def wait_for_report(frame: Any) -> None:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        body = frame.locator("body").inner_text(timeout=10_000)
        if re.search(r"共\s*\d+\s*条记录", body) or "暂无数据" in body:
            return
        time.sleep(1)
    raise AgentError("等待报表数据超时")


def open_task_queue(page: Any) -> Any:
    icon = page.locator(".wq-main-nav-icon.animate")
    if icon.count() == 0:
        raise AgentError("导出已提交，但未找到任务队列入口")
    icon.first.click()
    dialog = page.get_by_role("dialog", name=re.compile("任务队列"))
    dialog.wait_for(state="visible", timeout=10_000)
    return dialog


def wait_for_download_link(dialog: Any, filename_hint: str | None) -> tuple[str, str]:
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        rows = dialog.get_by_role("row")
        for index in range(rows.count()):
            row = rows.nth(index)
            text = row.inner_text()
            if "下载" not in text or "已完成" not in text:
                continue
            if filename_hint and filename_hint not in text:
                continue
            link = row.get_by_role("link", name="下载", exact=True)
            href = link.get_attribute("href")
            if href:
                filename = extract_export_filename(text, href)
                return filename, href
        refresh = dialog.get_by_role("button", name="刷新", exact=True)
        if refresh.count():
            refresh.click()
        time.sleep(2)
    raise AgentError("导出任务未在 120 秒内完成")


def download_file(url: str, destination: Path) -> None:
    import requests

    response = requests.get(url, timeout=120)
    response.raise_for_status()
    destination.write_bytes(response.content)
    if destination.stat().st_size == 0:
        raise AgentError("下载文件为空")


def export_report(
    *,
    top_menu: str,
    tree_path: list[str],
    tab: str | None,
    period: str | None,
    filters: dict[str, str],
    filename_hint: str | None,
    root: Path,
    headed: bool,
    request_metadata: dict[str, Any] | None = None,
) -> BatchResult:
    batch_id = f"{now_cst():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}"
    request = {
        "top_menu": top_menu,
        "tree_path": tree_path,
        "tab": tab,
        "period": period,
        "filters": filters,
    }
    request.update(request_metadata or {})
    result = BatchResult(
        status="running",
        batch_id=batch_id,
        started_at=iso_now(),
        request=request,
    )
    sync_playwright = require_playwright()
    try:
        tenant, username, password = credentials()
        with sync_playwright() as runtime:
            browser = runtime.chromium.launch(headless=not headed)
            context = browser.new_context(accept_downloads=True, locale="zh-CN")
            page = context.new_page()
            login(page, tenant, username, password)
            frame = navigate_report(page, top_menu, tree_path, tab)
            dismiss_version_dialog(page)
            set_period(frame, period)
            apply_filters(frame, filters)
            wait_for_report(frame)
            export_button = frame.get_by_role("button", name="导出", exact=True)
            if export_button.count() == 0:
                raise AgentError("当前页面没有导出按钮")
            with page.expect_response(is_export_response, timeout=30_000) as response_info:
                export_button.click()
            response = response_info.value
            try:
                payload = response.json()
            except Exception as exc:
                raise AgentError("导出接口没有返回可识别结果") from exc
            if not payload.get("success"):
                raise AgentError(f"导出接口失败: {payload.get('message') or payload.get('code')}")
            page.wait_for_timeout(1_000)
            dialog = open_task_queue(page)
            remote_filename, download_url = wait_for_download_link(dialog, filename_hint)
            raw_dir = root / "raw" / "qince" / result.started_at[:10] / batch_id
            raw_dir.mkdir(parents=True, exist_ok=True)
            url_name = unquote(Path(urlparse(download_url).path).name)
            filename = safe_filename(remote_filename or url_name)
            destination = raw_dir / filename
            download_file(download_url, destination)
            source_rows, headers, totals, warnings = validate_workbook(destination)
            result.status = "warning" if warnings else "success"
            result.remote_filename = remote_filename
            result.local_file = str(destination)
            result.sha256 = sha256_file(destination)
            result.source_rows = source_rows
            result.headers = headers
            result.totals = totals
            result.warnings = warnings
            result.completed_at = iso_now()
            context.close()
            browser.close()
    except Exception as exc:
        result.status = "blocked"
        result.error = str(exc)
        result.completed_at = iso_now()
    write_manifest(root, result)
    return result


def discover(root: Path, headed: bool) -> dict[str, Any]:
    sync_playwright = require_playwright()
    tenant, username, password = credentials()
    discovered: dict[str, Any] = {
        "status": "success",
        "captured_at": iso_now(),
        "sections": {},
    }
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=not headed)
        context = browser.new_context(locale="zh-CN")
        page = context.new_page()
        login(page, tenant, username, password)
        for menu in DEFAULT_TOP_MENUS:
            try:
                click_exact(page, menu)
                page.wait_for_timeout(400)
                tree = page.locator('[role="tree"]')
                text = tree.inner_text(timeout=3_000) if tree.count() else ""
                items = [
                    line.strip()
                    for line in text.splitlines()
                    if line.strip() and line.strip() != "for screen reader"
                ]
                discovered["sections"][menu] = list(dict.fromkeys(items))
            except Exception as exc:
                discovered["sections"][menu] = {"status": "blocked", "error": str(exc)}
        context.close()
        browser.close()
    day = discovered["captured_at"][:10]
    target_dir = root / "raw" / "qince" / "catalogs" / day
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / f"catalog-{now_cst():%H%M%S}.json"
    path.write_text(json.dumps(discovered, ensure_ascii=False, indent=2), encoding="utf-8")
    discovered["catalog_file"] = str(path)
    return discovered


def doctor() -> dict[str, Any]:
    checks: dict[str, Any] = {
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "catalog_exists": CATALOG_PATH.exists(),
        "credentials": {},
        "modules": {},
        "browser": {"chromium": False},
    }
    for account in ("tenant", "username", "password"):
        checks["credentials"][account] = bool(
            os.environ.get(f"QINCE_{account.upper()}") or keychain_read(account)
        )
    for module in ("playwright", "requests", "xlrd", "openpyxl"):
        try:
            __import__(module)
            checks["modules"][module] = True
        except ImportError:
            checks["modules"][module] = False
    if checks["modules"].get("playwright"):
        try:
            sync_playwright = require_playwright()
            with sync_playwright() as runtime:
                browser = runtime.chromium.launch(headless=True)
                browser.close()
            checks["browser"]["chromium"] = True
        except Exception as exc:
            checks["browser"]["error"] = str(exc)
    checks["ready"] = (
        all(checks["credentials"].values())
        and all(checks["modules"].values())
        and checks["browser"]["chromium"]
        and checks["catalog_exists"]
    )
    return checks


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="勤策只读数据发现与报表导出 Agent")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", help="检查运行依赖和凭据是否就绪")
    sub.add_parser("catalog", help="列出已登记报表 profile")
    configure = sub.add_parser("configure-keychain", help="交互式写入 macOS Keychain")
    configure.add_argument("--tenant", required=True)
    configure.add_argument("--username", required=True)
    discover_parser = sub.add_parser("discover", help="登录勤策并发现当前账号可见菜单")
    discover_parser.add_argument("--output-root")
    discover_parser.add_argument("--headed", action="store_true")
    pull = sub.add_parser("pull", help="按已登记 profile 导出报表")
    pull.add_argument("--profile", required=True)
    pull.add_argument("--period")
    pull.add_argument("--filter", action="append", default=[])
    pull.add_argument("--output-root")
    pull.add_argument("--headed", action="store_true")
    daily = sub.add_parser("daily", help="导出销售日报，默认拉取 CST 昨天")
    daily.add_argument("--date", default="yesterday", help="YYYY-MM-DD 或 yesterday")
    daily.add_argument("--filter", action="append", default=[])
    daily.add_argument("--output-root")
    daily.add_argument("--headed", action="store_true")
    daily.add_argument("--force", action="store_true", help="忽略已有成功批次并重新导出")
    orders = sub.add_parser("orders", help="查询直营订单页面，默认查 CST 昨天")
    orders.add_argument("--date", default="yesterday", help="YYYY-MM-DD 或 yesterday")
    orders.add_argument("--output-root")
    orders.add_argument("--headed", action="store_true")
    team_daily = sub.add_parser(
        "team-daily-evidence", help="查询团队拜访和固定18:00至次日08:00日报证据"
    )
    team_daily.add_argument("--date", default="yesterday", help="业务日 YYYY-MM-DD 或 yesterday")
    team_daily.add_argument("--output-root")
    team_daily.add_argument("--headed", action="store_true")
    export = sub.add_parser("export", help="按可见菜单路径导出任意报表")
    export.add_argument("--top-menu", required=True)
    export.add_argument("--tree-path", required=True, help="使用 / 分隔，如 订单分析/订单报表")
    export.add_argument("--tab")
    export.add_argument("--period")
    export.add_argument("--filter", action="append", default=[])
    export.add_argument("--filename-hint")
    export.add_argument("--output-root")
    export.add_argument("--headed", action="store_true")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        if args.command == "doctor":
            json_print(doctor())
            return 0
        if args.command == "catalog":
            json_print(read_catalog())
            return 0
        if args.command == "configure-keychain":
            configure_keychain(args.tenant, args.username)
            json_print({
                "status": "success",
                "service": KEYCHAIN_SERVICE,
                "accounts": ["tenant", "username", "password"],
            })
            return 0
        if args.command == "discover":
            json_print(discover(output_root(args.output_root), args.headed))
            return 0
        if args.command == "pull":
            catalog = read_catalog()
            profile = catalog["profiles"].get(args.profile)
            if not profile:
                raise AgentError(f"未知 profile: {args.profile}")
            filters = dict(profile.get("filters", {}))
            filters.update(parse_filter(args.filter))
            result = export_report(
                top_menu=profile["top_menu"],
                tree_path=profile["tree_path"],
                tab=profile.get("tab"),
                period=args.period,
                filters=filters,
                filename_hint=profile.get("filename_hint"),
                root=output_root(args.output_root),
                headed=args.headed,
            )
            json_print(asdict(result))
            return 0 if result.status in {"success", "warning"} else 1
        if args.command == "daily":
            profile = read_catalog()["profiles"]["daily-dealer-sales"]
            filters = dict(profile.get("filters", {}))
            filters.update(parse_filter(args.filter))
            requested_date = resolve_daily_period(args.date)
            period = requested_date[:7]
            root = output_root(args.output_root)
            request = {
                "top_menu": profile["top_menu"],
                "tree_path": profile["tree_path"],
                "tab": profile.get("tab"),
                "period": period,
                "filters": filters,
                "requested_date": requested_date,
            }
            if not args.force:
                existing = find_reusable_batch(root, request)
                if existing:
                    json_print(asdict(existing))
                    return 0
            result = export_report(
                top_menu=profile["top_menu"],
                tree_path=profile["tree_path"],
                tab=profile.get("tab"),
                period=period,
                filters=filters,
                filename_hint=profile.get("filename_hint"),
                root=root,
                headed=args.headed,
                request_metadata={"requested_date": requested_date},
            )
            json_print(asdict(result))
            if result.status == "success":
                return 0
            return 2 if result.status == "warning" else 1
        if args.command == "orders":
            query_result = query_direct_orders(
                requested_date=resolve_daily_period(args.date),
                root=output_root(args.output_root),
                headed=args.headed,
            )
            json_print(asdict(query_result))
            if query_result.status == "success":
                return 0
            return 2 if query_result.status == "warning" else 1
        if args.command == "team-daily-evidence":
            evidence_result = query_team_daily_evidence(
                requested_date=resolve_daily_period(args.date),
                root=output_root(args.output_root),
                headed=args.headed,
            )
            json_print(asdict(evidence_result))
            if evidence_result.status == "success":
                return 0
            return 2 if evidence_result.status == "warning" else 1
        if args.command == "export":
            result = export_report(
                top_menu=args.top_menu,
                tree_path=[item for item in args.tree_path.split("/") if item],
                tab=args.tab,
                period=args.period,
                filters=parse_filter(args.filter),
                filename_hint=args.filename_hint,
                root=output_root(args.output_root),
                headed=args.headed,
            )
            json_print(asdict(result))
            return 0 if result.status in {"success", "warning"} else 1
        raise AgentError(f"不支持的命令: {args.command}")
    except AgentError as exc:
        json_print({"status": "blocked", "error": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
