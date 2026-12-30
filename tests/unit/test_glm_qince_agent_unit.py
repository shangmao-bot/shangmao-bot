"""fetchers/qince/qince_agent.py 离线纯单测（w2-qince-unit）：全 mock，严禁联网。"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from urllib.parse import urlparse

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
AGENT_PATH = REPO_ROOT / "fetchers" / "qince" / "qince_agent.py"
GUARD_PATH = REPO_ROOT / "fetchers" / "_shared" / "readonly_guard.py"
BASE = "https://cloud.qince.com"


def _load(name: str, path: Path, monkeypatch: pytest.MonkeyPatch | None = None) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None, f"无法创建模块规格: {path}"
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    if monkeypatch is None:
        sys.modules[name] = module
    else:
        monkeypatch.setitem(sys.modules, name, module)
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    if monkeypatch is None:
        sys.modules.pop(name, None)
    return module


def _raises(exc: BaseException) -> Any:
    def inner(*args: Any, **kwargs: Any) -> Any:
        raise exc

    return inner


def _resp(
    url: str,
    *,
    method: str = "POST",
    headers: dict[str, str] | None = None,
    post_data_json: Any = None,
    post_data: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        url=url,
        ok=True,
        status=200,
        request=SimpleNamespace(
            method=method,
            headers=headers or {},
            post_data_json=post_data_json,
            post_data=post_data,
        ),
    )


@pytest.fixture
def qa(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    return _load("_smb_test_qince_agent", AGENT_PATH, monkeypatch)


# ---------------------------------------------------------------- 只读校验与请求构造


def test_is_export_response_requires_post_and_export_path(qa: ModuleType) -> None:
    assert qa.is_export_response(_resp(f"{BASE}/report/exportReport.do"))
    assert qa.is_export_response(_resp(f"{BASE}/exportData.do?token=abc#x"))
    assert not qa.is_export_response(_resp(f"{BASE}/exportData.do", method="GET"))
    assert not qa.is_export_response(_resp(f"{BASE}/queryList.do"))


def test_capture_response_predicate_only_matches_post_path_fragment(qa: ModuleType) -> None:
    seen: list[Any] = []
    ran: list[str] = []

    class _Page:
        def expect_response(self, predicate: Any, timeout: int) -> _Page:
            seen.append((predicate, timeout))
            return self

        def __enter__(self) -> _Page:
            return self

        def __exit__(self, *exc: Any) -> bool:
            return False

        @property
        def value(self) -> str:
            return "captured"

    result = qa.capture_response(_Page(), "/getBlogListInfo.do", lambda: ran.append("go"))
    assert result == "captured"
    assert ran == ["go"]
    predicate, timeout = seen[0]
    assert timeout == 30_000
    assert predicate(_resp(f"{BASE}/a/getBlogListInfo.do"))
    assert not predicate(_resp(f"{BASE}/a/getBlogListInfo.do", method="GET"))
    assert not predicate(_resp(f"{BASE}/a/other.do"))


def test_shared_readonly_guard_blocks_write_methods_on_qince_endpoints() -> None:
    guard = _load("_smb_test_readonly_guard", GUARD_PATH)
    hosts = ("qince.com",)
    for endpoint in ("getBlogListInfo.do", "getBlogStatistics.do", "task/getGridData.do"):
        ok, reason = guard.is_readonly_request(f"{BASE}/{endpoint}", "POST", allowed_hosts=hosts)
        assert ok, reason
    for method in ("DELETE", "PUT", "PATCH"):
        ok, reason = guard.is_readonly_request(
            f"{BASE}/getBlogListInfo.do", method, allowed_hosts=hosts
        )
        assert not ok
        assert "拦截写方法" in reason
    ok, reason = guard.is_readonly_request(f"{BASE}/deleteOrder.do", "POST")
    assert not ok
    assert "写操作" in reason


def test_request_post_payload_prefers_json_then_form(qa: ModuleType) -> None:
    response = _resp(f"{BASE}/a.do", post_data_json={"page": 2, "rows": 20})
    assert qa.request_post_payload(response) == {"page": 2, "rows": 20}
    form = _resp(f"{BASE}/a.do", post_data="taskType=1%2C2&visitorIds=a&visitorIds=b")
    assert qa.request_post_payload(form) == {"taskType": "1,2", "visitorIds": "b"}
    empty = _resp(f"{BASE}/a.do", post_data_json=None, post_data=None)
    assert qa.request_post_payload(empty) == {}


def test_replay_post_json_builds_request_and_strips_cookie_headers(qa: ModuleType) -> None:
    calls: list[dict[str, Any]] = []
    payload_out = {"rows": [{"id": 1}]}

    def fake_post(url: str, headers: dict[str, str], data: Any, timeout: int) -> Any:
        calls.append({"url": url, "headers": headers, "data": data, "timeout": timeout})
        return SimpleNamespace(ok=True, status=200, json=lambda: payload_out)

    context = SimpleNamespace(request=SimpleNamespace(post=fake_post))
    response = _resp(
        f"{BASE}/getBlogListInfo.do",
        headers={
            "Content-Type": "application/json",
            "Cookie": "sid=1",
            "Host": "h",
            "content-length": "9",
        },
        post_data_json={"page": 1, "rows": 20},
    )
    assert qa.replay_post_json(context, response, {"page": 3, "blog_types": "1"}) == payload_out
    call = calls[0]
    assert call["url"] == response.url
    assert call["timeout"] == 60_000
    assert call["data"] == {"page": 3, "rows": 20, "blog_types": "1"}
    assert {key.lower() for key in call["headers"]} == {"content-type"}


def test_replay_post_json_raises_on_http_error_and_non_json(qa: ModuleType) -> None:
    bad = SimpleNamespace(
        request=SimpleNamespace(post=lambda *a, **k: SimpleNamespace(ok=False, status=500))
    )
    with pytest.raises(qa.AgentError, match="HTTP 500"):
        qa.replay_post_json(bad, _resp(f"{BASE}/a.do"), {})
    broken = SimpleNamespace(
        request=SimpleNamespace(
            post=lambda *a, **k: SimpleNamespace(
                ok=True, status=200, json=_raises(ValueError("nope"))
            )
        )
    )
    with pytest.raises(qa.AgentError, match="没有返回 JSON"):
        qa.replay_post_json(broken, _resp(f"{BASE}/a.do"), {})


# ---------------------------------------------------------------- 响应解析与空表/异常字段容错


def test_nested_rows_tolerates_shapes_and_junk(qa: ModuleType) -> None:
    assert qa.nested_rows([{"a": 1}, "junk", 3]) == [{"a": 1}]
    assert qa.nested_rows({"rows": [{"a": 1}, None]}) == [{"a": 1}]
    assert qa.nested_rows({"data": {"list": [{"b": 2}]}}) == [{"b": 2}]
    assert qa.nested_rows({"rows": {"x": []}, "total": 0}) == []
    assert qa.nested_rows("not-a-dict") == []
    assert qa.nested_rows(None) == []


def test_largest_dict_list_picks_biggest_candidate(qa: ModuleType) -> None:
    payload = {"a": {"x": [{"p": 1}, {"p": 2}, {"p": 3}]}, "b": [{"q": 1}], "c": [1, 2]}
    assert qa.largest_dict_list(payload) == [{"p": 1}, {"p": 2}, {"p": 3}]
    assert qa.largest_dict_list([{"only": 1}]) == [{"only": 1}]
    assert qa.largest_dict_list({"n": None}) == []
    assert qa.largest_dict_list([]) == []


def test_normalize_report_falls_back_through_alias_fields(qa: ModuleType) -> None:
    row = {
        "blog_id": "B1",
        "emp_id": "E1",
        "emp_name": "张三",
        "create_time": "2026-01-05 19:00:00",
        "dept_full_name": "/华东",
        "blog_content": "内容",
        "comments": 2,
        "praise_num": 5,
    }
    out = qa.normalize_report(row)
    assert out["id"] == "B1"
    assert out["publish_id"] == "E1"
    assert out["publish_name"] == "张三"
    assert out["publish_time"] == "2026-01-05 19:00:00"
    assert out["dept_name"] == "/华东"
    assert out["content"] == "内容"
    assert out["comment_num"] == 2
    assert out["like_num"] == 5
    empty = qa.normalize_report({})
    assert empty["content"] == ""
    assert empty["model_value"] == {}
    assert empty["comment_num"] == 0
    assert empty["like_num"] == 0


def test_parse_order_count_and_datetime_errors(qa: ModuleType) -> None:
    assert qa.parse_order_count("第1页 共 128 条数据") == 128
    with pytest.raises(qa.AgentError, match="数据总数"):
        qa.parse_order_count("页面空白")
    assert qa.parse_qince_datetime("2026-01-05T19:30:00").isoformat() == (
        "2026-01-05T19:30:00+08:00"
    )
    assert qa.parse_qince_datetime("2026-01-05 19:30").minute == 30
    with pytest.raises(qa.AgentError, match="无法识别勤策时间"):
        qa.parse_qince_datetime("昨天")


def test_latest_report_per_employee_skips_incomplete_rows(qa: ModuleType) -> None:
    rows = [
        {"publish_id": "E1", "publish_time": "2026-01-05 19:00:00", "content": "early"},
        {"publish_id": "E1", "publish_time": "2026-01-05 19:30:00", "content": "late"},
        {"publish_id": "", "publish_time": "2026-01-05 19:30:00"},
        {"publish_id": "E2"},
        {"emp_id": "E2", "publish_time": "2026-01-06 07:00:00", "content": "only"},
    ]
    latest, dupes = qa.latest_report_per_employee(rows)
    assert [row["content"] for row in latest] == ["late", "only"]
    assert dupes == {"E1": 2}


def test_extract_table_snapshot_picks_table_with_required_header(qa: ModuleType) -> None:
    def node(values: list[str]) -> SimpleNamespace:
        return SimpleNamespace(
            count=lambda: len(values),
            nth=lambda i: SimpleNamespace(inner_text=lambda: values[i]),
        )

    def table(headers: list[str], body: list[list[str]]) -> SimpleNamespace:
        rows = [SimpleNamespace(locator=lambda sel, v=row: node(v)) for row in body]
        tr = SimpleNamespace(count=lambda: len(rows), nth=lambda i: rows[i])
        return SimpleNamespace(locator=lambda sel: {"thead th": node(headers), "tbody tr": tr}[sel])

    tables = [
        table(["备注", "订单号"], [["暂无数据", ""]]),
        table(["订单号", "金额", "备注"], [["S1", "1", ""], ["", "", ""], ["S2", "2", "x"]]),
    ]
    frame = SimpleNamespace(
        locator=lambda sel: SimpleNamespace(count=lambda: 2, nth=lambda i: tables[i])
    )
    headers, rows = qa.extract_table_snapshot(frame)
    assert headers == ["订单号", "金额", "备注"]
    assert rows == [["S1", "1", ""], ["S2", "2", "x"]]
    plain = table(["其他", "数量"], [["1", "2"]])
    only = SimpleNamespace(
        locator=lambda sel: SimpleNamespace(count=lambda: 1, nth=lambda i: plain)
    )
    assert qa.extract_table_snapshot(only) == ([], [])


# ---------------------------------------------------------------- 分页循环


def _stop(qa: ModuleType) -> datetime:
    return datetime(2026, 1, 5, 18, tzinfo=qa.CST)


def _page_rows(n: int) -> list[dict[str, Any]]:
    return [{"publish_id": "E1", "publish_time": "2026-01-05 18:10:00", "i": i} for i in range(n)]


def test_fetch_blog_pages_stops_at_window_and_carries_latest_time(
    qa: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    pages = {
        1: _page_rows(20),
        2: [{"publish_id": "E2", "publish_time": "2026-01-05 17:00:00"}, "junk"],
    }

    def fake_replay(context: Any, response: Any, updates: dict[str, Any]) -> Any:
        calls.append(dict(updates))
        return {"rows": pages[updates["page"]]}

    monkeypatch.setattr(qa, "replay_post_json", fake_replay)
    response = _resp(f"{BASE}/getBlogListInfo.do")
    rows = qa.fetch_blog_pages(None, response, blog_type="1", stop_before=_stop(qa))
    assert len(rows) == 21
    assert [call["page"] for call in calls] == [1, 2]
    assert calls[0]["blog_types"] == "1"
    assert calls[0]["request_type"] == "2"
    assert calls[0]["data_type"] == "1"
    assert "latest_time" not in calls[0]
    assert calls[1]["latest_time"] == "2026-01-05 18:10:00"


def test_fetch_blog_pages_stops_on_empty_and_short_pages(
    qa: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    pages: dict[int, list[dict[str, Any]]] = {1: _page_rows(5), 2: []}
    calls: list[int] = []

    def fake_replay(context: Any, response: Any, updates: dict[str, Any]) -> Any:
        calls.append(updates["page"])
        return {"rows": pages[updates["page"]]}

    monkeypatch.setattr(qa, "replay_post_json", fake_replay)
    response = _resp(f"{BASE}/x.do")
    rows = qa.fetch_blog_pages(None, response, blog_type="1", stop_before=_stop(qa))
    assert len(rows) == 5
    assert calls == [1]
    pages[1] = []
    assert qa.fetch_blog_pages(None, response, blog_type="1", stop_before=_stop(qa)) == []
    assert calls == [1, 1]


def test_fetch_blog_pages_caps_at_hundred_pages(
    qa: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    def fake_replay(context: Any, response: Any, updates: dict[str, Any]) -> Any:
        calls.append(updates["page"])
        return {"rows": _page_rows(20)}

    monkeypatch.setattr(qa, "replay_post_json", fake_replay)
    response = _resp(f"{BASE}/x.do")
    rows = qa.fetch_blog_pages(None, response, blog_type="1", stop_before=_stop(qa))
    assert len(calls) == 100
    assert len(rows) == 2000


def test_fetch_blog_pages_falls_back_to_largest_dict_list(
    qa: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {"payload": {"items": [{"publish_id": "E9"}]}}
    monkeypatch.setattr(qa, "replay_post_json", lambda context, response, updates: payload)
    rows = qa.fetch_blog_pages(None, _resp(f"{BASE}/x.do"), blog_type="2", stop_before=_stop(qa))
    assert rows == [{"publish_id": "E9"}]


# ---------------------------------------------------------------- 隐私剥离 + 团队日报证据


class _Items:
    def __init__(self, page: _TeamPage, count: int) -> None:
        self.page = page
        self._count = count

    def count(self) -> int:
        return self._count

    def click(self, **kwargs: Any) -> None:
        self.page.clicks.append("item")

    @property
    def first(self) -> _Items:
        return self

    @property
    def last(self) -> _Items:
        return self


class _TeamPage:
    def __init__(self) -> None:
        self.clicks: list[str] = []
        self.text_calls = 0

    def get_by_text(self, text: str, exact: bool) -> _Items:
        assert text == "日报"
        assert exact is True
        self.text_calls += 1
        return _Items(self, 1 if self.text_calls == 1 else 2)

    def wait_for_timeout(self, ms: int) -> None:
        return None


class _Browser:
    def __init__(self, page: _TeamPage) -> None:
        self.context = SimpleNamespace(new_page=lambda: page, close=lambda: None)

    def new_context(self, **kwargs: Any) -> Any:
        return self.context

    def close(self) -> None:
        return None


class _Runtime:
    def __init__(self, page: _TeamPage) -> None:
        self.chromium = SimpleNamespace(launch=lambda **kwargs: _Browser(page))

    def __enter__(self) -> _Runtime:
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False


def _roster() -> list[dict[str, Any]]:
    return [
        {"id": "E1", "name": "甲", "dept_name": "一部", "full_names": "/总部/一部", "blog_num": 1},
        {"id": "E2", "name": "乙", "dept_name": "一部", "full_names": "/总部/一部", "blog_num": 2},
    ]


_VISIT_ROW = {"visitor": "甲", "mobile": "13800000000", "phone": "021-1", "emp_code": "C9", "n": 2}
_VISIT_PAYLOAD = {
    "total": 1,
    "footer": [{"visitor": "合计", "n": 2}],
    "rows": [_VISIT_ROW],
}
_PAGES: dict[int, list[dict[str, Any]]] = {
    1: [
        {"publish_id": "E1", "publish_time": "2026-01-05 19:00:00", "content": "first"},
        {"publish_id": "E1", "publish_time": "2026-01-05 19:30:00", "content": "second"},
        {"publish_id": "E2", "publish_time": "2026-01-06 07:30:00"},
        {"publish_id": "E3", "publish_time": "2026-01-05 19:10:00"},
        *[{"publish_id": "E9", "publish_time": "2026-01-05 19:00:00"} for _ in range(16)],
    ],
    2: [
        {"publish_id": "E2", "publish_time": "2026-01-06 07:59:59"},
        {"publish_id": "E4", "publish_time": "2026-01-06 08:00:00"},
        {"publish_id": "E5", "publish_time": "2026-01-05 17:00:00"},
    ],
}
_URLS = {
    "/getBlogStatisticsInDept.do": f"{BASE}/report/getBlogStatisticsInDept.do",
    "/getBlogListInfo.do": f"{BASE}/blog/getBlogListInfo.do",
    "/task/getGridData.do": f"{BASE}/task/getGridData.do",
}


def _run_team_daily(
    qa: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    now: datetime,
    roster: list[dict[str, Any]] | None = None,
) -> tuple[Any, list[tuple[str, dict[str, Any]]], list[str]]:
    page = _TeamPage()
    clicks: list[str] = []
    replays: list[tuple[str, dict[str, Any]]] = []
    roster = roster if roster is not None else _roster()
    monkeypatch.setattr(qa, "require_playwright", lambda: lambda: _Runtime(page))
    monkeypatch.setattr(qa, "credentials", lambda: ("tenant-x", "user-x", "pw-x"))
    monkeypatch.setattr(qa, "login", lambda *a, **k: None)
    monkeypatch.setattr(qa, "now_cst", lambda: now)
    monkeypatch.delenv("QINCE_DEPARTMENT_PREFIX", raising=False)
    monkeypatch.setattr(qa, "click_exact", lambda pg, text, timeout=15_000: clicks.append(text))

    def fake_capture(pg: Any, fragment: str, action: Any) -> Any:
        assert fragment in _URLS
        action()
        return _resp(_URLS[fragment], headers={"Cookie": "sid=1"}, post_data_json={"a": 1})

    def fake_replay(context: Any, response: Any, updates: dict[str, Any]) -> Any:
        name = Path(urlparse(response.url).path).name
        replays.append((name, dict(updates)))
        if name == "getBlogStatisticsInDept.do":
            return {"rows": [{"dept_name": "一部", "blog_num": 3}]}
        if name == "getBlogStatistics.do":
            return {"rows": [dict(row) for row in roster]}
        if name == "getBlogListInfo.do":
            return {"rows": _PAGES[updates["page"]]}
        assert name == "getGridData.do"
        return _VISIT_PAYLOAD

    monkeypatch.setattr(qa, "capture_response", fake_capture)
    monkeypatch.setattr(qa, "replay_post_json", fake_replay)
    result = qa.query_team_daily_evidence(requested_date="2026-01-05", root=root, headed=False)
    return result, replays, clicks


def test_team_daily_evidence_end_to_end_offline(
    qa: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    now = datetime(2026, 1, 6, 12, 0, tzinfo=qa.CST)
    result, replays, clicks = _run_team_daily(qa, monkeypatch, tmp_path, now)
    assert result.status == "success", result.error
    assert result.error is None
    assert result.warnings == []
    assert result.request["daily_submission_window"] == {
        "start_inclusive": "2026-01-05T18:00+08:00",
        "end_exclusive": "2026-01-06T08:00+08:00",
    }
    assert clicks == [
        "报表中心",
        "日常工作分析",
        "日报报表",
        "日常办公",
        "报表中心",
        "外勤分析",
        "拜访报表",
    ]
    dept = next(u for n, u in replays if n == "getBlogStatisticsInDept.do")
    assert dept["startDateStr"] == "2026-01-05 18:00"
    assert dept["endDateStr"] == "2026-01-06 07:59"
    assert dept["blogType"] == "1"
    emp = next(u for n, u in replays if n == "getBlogStatistics.do")
    assert emp["page"] == 1
    assert emp["rows"] == 500
    visit = next(u for n, u in replays if n == "getGridData.do")
    assert visit["startTime"] == "2026-01-05"
    assert visit["endTime"] == "2026-01-05"
    assert visit["visitorIds"] == ""
    assert visit["taskType"] == "1,2,5,6,7,8"
    blog_pages = [u["page"] for n, u in replays if n == "getBlogListInfo.do"]
    assert blog_pages == [1, 2]
    assert result.daily["expected_employees"] == 2
    assert result.daily["blog_list_candidate_count"] == 23
    assert result.daily["report_count"] == 4
    assert result.daily["submitted_employees"] == 2
    assert result.daily["duplicate_employee_counts"] == {"E1": 2, "E2": 2}
    assert [row["publish_time"] for row in result.daily["selected_reports"]] == [
        "2026-01-05 19:30:00",
        "2026-01-06 07:59:59",
    ]
    assert result.validation["daily_employee_count_match"] is True
    assert result.validation["employee_statistics_submitted"] == 2
    assert result.visits["source_total"] == 1


def test_team_daily_evidence_strips_privacy_fields_and_filters_department(
    qa: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("QINCE_DEPARTMENT_PREFIX", "总部/一部")
    now = datetime(2026, 1, 6, 12, 0, tzinfo=qa.CST)
    result, _, _ = _run_team_daily(qa, monkeypatch, tmp_path, now)
    assert result.status == "success", result.error
    assert result.visits["rows"] == [{"visitor": "甲", "n": 2}]
    assert result.daily["roster"][1] == {
        "id": "E2",
        "name": "乙",
        "dept_name": "一部",
        "full_names": "/总部/一部",
        "blog_num": 2,
        "blog_num_commented": 0,
        "blog_num_no_commented": 0,
        "blog_num_supported": 0,
    }
    path = Path(result.evidence_file or "")
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    assert "13800000000" not in text
    assert "emp_code" not in text
    assert "pw-x" not in text


def test_team_daily_evidence_warns_on_count_mismatch_or_open_window(
    qa: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    roster = _roster()
    roster[1]["blog_num"] = 0
    now = datetime(2026, 1, 6, 7, 0, tzinfo=qa.CST)
    result, _, _ = _run_team_daily(qa, monkeypatch, tmp_path, now, roster=roster)
    assert result.status == "warning"
    assert result.validation["daily_employee_count_match"] is False
    assert len(result.warnings) == 2
    assert "暂定" in result.warnings[1]


def test_team_daily_evidence_blocked_when_credentials_missing(
    qa: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(qa, "require_playwright", lambda: lambda: _Runtime(_TeamPage()))
    monkeypatch.setattr(qa, "credentials", _raises(qa.AgentError("勤策凭据缺失: password")))
    result = qa.query_team_daily_evidence(requested_date="2026-01-05", root=tmp_path, headed=False)
    assert result.status == "blocked"
    assert "凭据缺失" in str(result.error)
    assert result.daily == {}
    assert Path(result.evidence_file or "").is_file()


def test_resolve_team_daily_window_is_half_open_fourteen_hours(qa: ModuleType) -> None:
    start, end = qa.resolve_team_daily_window("2026-01-05", datetime(2026, 3, 1, tzinfo=qa.CST))
    assert start.isoformat() == "2026-01-05T18:00:00+08:00"
    assert end.isoformat() == "2026-01-06T08:00:00+08:00"
    assert qa.in_half_open_window("2026-01-06 07:59:59", start, end) is True
    assert qa.in_half_open_window("2026-01-06 08:00:00", start, end) is False
    assert qa.in_half_open_window("2026-01-05 18:00:00", start, end) is True
    assert qa.in_half_open_window("2026-01-05 17:59:59", start, end) is False


# ---------------------------------------------------------------- 导出主流程（文件落盘）


class _ExportPage:
    def __init__(self, response: Any) -> None:
        self.response = response
        self.predicates: list[Any] = []

    def expect_response(self, predicate: Any, timeout: int) -> _ExportPage:
        self.predicates.append((predicate, timeout))
        return self

    def wait_for_timeout(self, ms: int) -> None:
        return None

    def __enter__(self) -> _ExportPage:
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False

    @property
    def value(self) -> Any:
        return self.response


def _export_response(success: bool = True) -> SimpleNamespace:
    response = _resp(f"{BASE}/report/exportReport.do")
    response.json = lambda: {"success": success, "message": "权限不足"}
    return response


class _CM:
    def __init__(self, value: Any) -> None:
        self.value = value

    def __enter__(self) -> Any:
        return self.value

    def __exit__(self, *exc: Any) -> bool:
        return False


def _run_export(
    qa: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    page: _ExportPage | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    page = page or _ExportPage(_export_response())
    context = SimpleNamespace(new_page=lambda: page, close=lambda: None)
    browser = SimpleNamespace(new_context=lambda **kwargs: context, close=lambda: None)
    runtime = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **kwargs: browser))
    cm = _CM(runtime)
    button = SimpleNamespace(count=lambda: 1, click=lambda: None)
    frame = SimpleNamespace(get_by_role=lambda *a, **k: button)
    calls: dict[str, Any] = {"page": page, "done": root / "dl" / "报表 1.xlsx"}
    calls["done"].parent.mkdir(parents=True, exist_ok=True)

    def fake_download(url: str, destination: Path) -> None:
        calls["download"] = (url, destination)
        destination.write_bytes(b"PK\x03\x04demo")

    monkeypatch.setattr(qa, "require_playwright", lambda: lambda: cm)
    monkeypatch.setattr(qa, "credentials", lambda: ("t", "u", "p"))
    monkeypatch.setattr(qa, "login", lambda *a, **k: None)
    monkeypatch.setattr(qa, "dismiss_version_dialog", lambda *a, **k: None)

    def fake_navigate(*args: Any) -> Any:
        calls.setdefault("navigate", args)
        return frame

    monkeypatch.setattr(qa, "navigate_report", fake_navigate)
    monkeypatch.setattr(qa, "set_period", lambda *a: calls.setdefault("period", a[1]))
    monkeypatch.setattr(qa, "apply_filters", lambda *a: calls.setdefault("filters", a[1]))
    monkeypatch.setattr(qa, "wait_for_report", lambda *a: None)
    monkeypatch.setattr(qa, "open_task_queue", lambda *a: "dialog")
    monkeypatch.setattr(
        qa,
        "wait_for_download_link",
        lambda *a: ("报表 1.xlsx", f"{BASE}/dl/%E6%8A%A5.xlsx?sig=1"),
    )
    defaults = {
        "download_file": fake_download,
        "validate_workbook": lambda path: (2, ["客户", "金额"], ["合计", "3"], []),
    }
    for name, value in {**defaults, **overrides}.items():
        monkeypatch.setattr(qa, name, value)
    calls["result"] = qa.export_report(
        top_menu="订单管理",
        tree_path=["订单分析", "订单报表"],
        tab=None,
        period="2026-01",
        filters={"客户": "A"},
        filename_hint="报表",
        root=root,
        headed=False,
        request_metadata={"requested_date": "2026-01-05"},
    )
    return calls


def test_export_report_success_lands_file_and_manifest(
    qa: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _run_export(qa, monkeypatch, tmp_path)
    result = calls["result"]
    assert result.status == "success"
    assert result.error is None
    assert result.request == {
        "top_menu": "订单管理",
        "tree_path": ["订单分析", "订单报表"],
        "tab": None,
        "period": "2026-01",
        "filters": {"客户": "A"},
        "requested_date": "2026-01-05",
    }
    assert calls["navigate"][0] is calls["page"]
    assert calls["navigate"][1:] == ("订单管理", ["订单分析", "订单报表"], None)
    assert calls["period"] == "2026-01"
    assert calls["filters"] == {"客户": "A"}
    assert calls["page"].predicates[0][1] == 30_000
    local = Path(result.local_file or "")
    assert local == calls["download"][1]
    assert local.name == "报表 1.xlsx"
    assert local.is_file()
    assert local.parent.parent.name == result.started_at[:10]
    assert result.remote_filename == "报表 1.xlsx"
    assert result.sha256 == hashlib.sha256(b"PK\x03\x04demo").hexdigest()
    assert result.source_rows == 2
    assert result.headers == ["客户", "金额"]
    assert result.totals == ["合计", "3"]
    assert calls["download"][0].startswith(f"{BASE}/dl/")
    manifest_path = Path(result.manifest_file or "")
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["batch_id"] == result.batch_id
    assert manifest["status"] == "success"
    assert manifest["reused_existing"] is False


def test_export_report_blocked_download_still_writes_manifest(
    qa: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _run_export(
        qa, monkeypatch, tmp_path, download_file=_raises(qa.AgentError("下载文件为空"))
    )
    result = calls["result"]
    assert result.status == "blocked"
    assert result.error == "下载文件为空"
    assert result.local_file is None
    manifest_path = Path(result.manifest_file or "")
    assert manifest_path.is_file()
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert payload["status"] == "blocked"
    assert payload["error"] == "下载文件为空"


def test_export_report_blocked_when_export_api_fails(
    qa: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _run_export(
        qa, monkeypatch, tmp_path, page=_ExportPage(_export_response(success=False))
    )
    result = calls["result"]
    assert result.status == "blocked"
    assert "权限不足" in str(result.error)
    assert "download" not in calls
    assert not (tmp_path / "raw").exists()


def test_download_file_offline_mock_http(
    qa: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[str] = []

    def make(content: bytes, fail: bool = False) -> SimpleNamespace:
        def get(url: str, timeout: int) -> Any:
            seen.append(url)
            assert timeout == 120
            return SimpleNamespace(
                content=content,
                raise_for_status=_raises(RuntimeError("http 500")) if fail else (lambda: None),
            )

        return SimpleNamespace(get=get)

    target = tmp_path / "a.bin"
    monkeypatch.setitem(sys.modules, "requests", make(b"abc"))
    qa.download_file(f"{BASE}/dl/a", target)
    assert seen == [f"{BASE}/dl/a"]
    assert target.read_bytes() == b"abc"
    monkeypatch.setitem(sys.modules, "requests", make(b"abc", fail=True))
    with pytest.raises(RuntimeError, match="http 500"):
        qa.download_file(f"{BASE}/dl/a", target)
    monkeypatch.setitem(sys.modules, "requests", make(b""))
    with pytest.raises(qa.AgentError, match="下载文件为空"):
        qa.download_file(f"{BASE}/dl/a", target)


# ---------------------------------------------------------------- 工作簿校验 / 哈希 / 复用


def _make_xlsx(path: Path, rows: list[list[Any]]) -> None:
    import openpyxl

    book = openpyxl.Workbook()
    for row in rows:
        book.active.append(row)
    book.save(path)


def test_validate_workbook_xlsx_with_total_row(qa: ModuleType, tmp_path: Path) -> None:
    path = tmp_path / "r.xlsx"
    _make_xlsx(path, [["客户", "金额"], ["A", 1], ["B", None], ["合计", 1]])
    source_rows, headers, totals, warnings = qa.validate_workbook(path)
    assert source_rows == 2
    assert headers == ["客户", "金额"]
    assert totals == ["合计", "1"]
    assert warnings == []


def test_validate_workbook_degrades_for_empty_csv_and_missing_libs(
    qa: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    header_only = tmp_path / "h.xlsx"
    _make_xlsx(header_only, [["客户", "金额"]])
    source_rows, headers, totals, warnings = qa.validate_workbook(header_only)
    assert source_rows == 0
    assert headers == ["客户", "金额"]
    assert totals == []
    assert warnings == ["报表没有数据行", "未发现合计行"]
    csv_path = tmp_path / "r.csv"
    csv_path.write_text("a,b\n", encoding="utf-8")
    assert qa.validate_workbook(csv_path) == (None, [], [], ["暂未对 .csv 做结构校验"])
    empty_book = SimpleNamespace(nsheets=0)
    monkeypatch.setitem(sys.modules, "xlrd", SimpleNamespace(open_workbook=lambda p: empty_book))
    with pytest.raises(qa.AgentError, match="没有工作表"):
        qa.validate_workbook(tmp_path / "r.xls")
    monkeypatch.setitem(sys.modules, "xlrd", None)
    monkeypatch.setitem(sys.modules, "openpyxl", None)
    assert qa.validate_workbook(tmp_path / "r.xls")[3] == [
        "xlrd 未安装，文件已下载但未做表格结构校验"
    ]
    assert qa.validate_workbook(header_only)[3] == ["openpyxl 未安装，文件已下载但未做表格结构校验"]


def test_sha256_file_and_safe_filename(qa: ModuleType, tmp_path: Path) -> None:
    path = tmp_path / "x.bin"
    path.write_bytes(b"hello")
    assert qa.sha256_file(path) == hashlib.sha256(b"hello").hexdigest()
    assert qa.safe_filename('a/b\\c:d*e?f"g<h>i|j\x01.png') == "a_b_c_d_e_f_g_h_i_j_.png"
    assert qa.safe_filename("...") == "qince-export.bin"
    assert qa.safe_filename("") == "qince-export.bin"


def _seed_manifest(qa: ModuleType, root: Path, request: dict[str, Any]) -> tuple[Any, Path]:
    local = root / "raw" / "f.xlsx"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_bytes(b"data")
    result = qa.BatchResult(
        status="success",
        batch_id="b1",
        started_at="2026-01-05T10:00:00+08:00",
        request=request,
        local_file=str(local),
        sha256=qa.sha256_file(local),
    )
    return result, qa.write_manifest(root, result)


def test_find_reusable_batch_requires_success_same_request_and_hash(
    qa: ModuleType, tmp_path: Path
) -> None:
    request = {"top_menu": "M", "period": "2026-01", "filters": {}}
    seeded, manifest = _seed_manifest(qa, tmp_path, request)
    found = qa.find_reusable_batch(tmp_path, request)
    assert found is not None
    assert found.batch_id == "b1"
    assert found.reused_existing is True
    assert found.manifest_file == str(manifest)
    assert manifest.parent.name == "2026-01-05"
    assert qa.find_reusable_batch(tmp_path, {"top_menu": "M"}) is None
    Path(seeded.local_file or "").write_bytes(b"tampered")
    assert qa.find_reusable_batch(tmp_path, request) is None
    assert qa.find_reusable_batch(tmp_path / "nope", request) is None


def test_find_reusable_batch_skips_failed_and_corrupt_manifests(
    qa: ModuleType, tmp_path: Path
) -> None:
    request = {"period": "2026-01"}
    local = tmp_path / "f.xlsx"
    local.write_bytes(b"z")
    bad = qa.BatchResult(
        status="blocked",
        batch_id="b2",
        started_at="2026-01-05T10:00:00+08:00",
        request=request,
        local_file=str(local),
        sha256=qa.sha256_file(local),
    )
    manifest = qa.write_manifest(tmp_path, bad)
    assert qa.find_reusable_batch(tmp_path, request) is None
    manifest.write_text("{broken", encoding="utf-8")
    assert qa.find_reusable_batch(tmp_path, request) is None
    gone = qa.BatchResult(
        status="success",
        batch_id="b3",
        started_at="2026-01-05T10:00:00+08:00",
        request=request,
        local_file=str(tmp_path / "missing.xlsx"),
        sha256="00",
    )
    qa.write_manifest(tmp_path, gone)
    assert qa.find_reusable_batch(tmp_path, request) is None


def test_write_query_evidence_lands_json(qa: ModuleType, tmp_path: Path) -> None:
    result = qa.PageQueryResult(
        status="success", query_id="q1", started_at="2026-01-05T10:00:00+08:00", source_rows=1
    )
    path = qa.write_query_evidence(tmp_path, result)
    assert path == tmp_path / "raw" / "qince" / "queries" / "2026-01-05" / "q1.json"
    assert result.evidence_file == str(path)
    assert json.loads(path.read_text(encoding="utf-8"))["source_rows"] == 1


# ---------------------------------------------------------------- 小工具与 CLI 入口


def test_parse_filter_validation(qa: ModuleType) -> None:
    assert qa.parse_filter([" 部门 = 一部 ", "客户=A=B"]) == {"部门": "一部", "客户": "A=B"}
    with pytest.raises(qa.AgentError, match="名称=值"):
        qa.parse_filter(["noequal"])
    with pytest.raises(qa.AgentError, match="不能为空"):
        qa.parse_filter(["=x"])
    with pytest.raises(qa.AgentError, match="不能为空"):
        qa.parse_filter(["x= "])
    assert qa.parse_filter([]) == {}


def test_resolve_daily_period_and_output_root(
    qa: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    current = datetime(2026, 1, 6, 23, 59, tzinfo=qa.CST)
    assert qa.resolve_daily_period(None, current) == "2026-01-05"
    assert qa.resolve_daily_period("yesterday", current) == "2026-01-05"
    assert qa.resolve_daily_period("2025-12-31") == "2025-12-31"
    with pytest.raises(qa.AgentError, match="YYYY-MM-DD"):
        qa.resolve_daily_period("2026/01/05")
    monkeypatch.delenv("QINCE_OUTPUT_ROOT", raising=False)
    assert qa.output_root(str(tmp_path)) == tmp_path.resolve()
    monkeypatch.setenv("QINCE_OUTPUT_ROOT", str(tmp_path))
    assert qa.output_root(None) == tmp_path.resolve()


def test_credentials_env_keychain_and_missing(
    qa: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("QINCE_TENANT", "QINCE_USERNAME", "QINCE_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    keychain = {"tenant": "kt", "username": "ku", "password": "kp"}
    monkeypatch.setattr(qa, "keychain_read", lambda account: keychain.get(account))
    monkeypatch.setenv("QINCE_TENANT", "env-t")
    assert qa.credentials() == ("env-t", "ku", "kp")
    keychain.pop("password")
    monkeypatch.delenv("QINCE_USERNAME", raising=False)
    with pytest.raises(qa.AgentError, match="凭据缺失: password"):
        qa.credentials()


def test_configure_keychain_escapes_password_off_argv(
    qa: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def fake_run(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        captured["argv"] = argv
        captured.update(kwargs)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(qa.subprocess, "run", fake_run)
    monkeypatch.setattr(qa.getpass, "getpass", lambda *a, **k: 'p"w\\s')
    qa.configure_keychain("tenant", "user")
    assert captured["argv"] == ["security", "-i"]
    lines = captured["input"].strip().splitlines()
    assert len(lines) == 3
    assert 'p\\"w\\\\s' in lines[2]
    assert 'p"w\\s' not in captured["input"]
    monkeypatch.setattr(qa.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1))
    with pytest.raises(qa.AgentError, match="Keychain 失败"):
        qa.configure_keychain("tenant", "user")
    monkeypatch.setattr(qa.getpass, "getpass", lambda *a, **k: "")
    with pytest.raises(qa.AgentError, match="密码为空"):
        qa.configure_keychain("tenant", "user")


def test_extract_export_filename(qa: ModuleType) -> None:
    text = "已完成 下载 客户销售 2026-01.xlsx 12:00"
    assert qa.extract_export_filename(text, "") == "已完成 下载 客户销售 2026-01.xlsx"
    assert qa.extract_export_filename("已完成 下载报表.zip\r\n2026", "") == "已完成 下载报表.zip"
    href = f"{BASE}/d/%E5%91%A8%E6%8A%A5.zip?x=1"
    assert qa.extract_export_filename("已完成 下载", href) == "周报.zip"
    assert qa.extract_export_filename("已完成 下载", f"{BASE}/") == "qince-export.bin"


def test_wait_for_download_link_finds_row_or_times_out(
    qa: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    href = f"{BASE}/d/a%20b.xlsx"
    link = SimpleNamespace(get_attribute=lambda name: href)
    row = SimpleNamespace(
        inner_text=lambda: "xxx 已完成 下载 明细.xlsx", get_by_role=lambda *a, **k: link
    )
    rows = SimpleNamespace(count=lambda: 1, nth=lambda i: row)
    dialog = SimpleNamespace(get_by_role=lambda *a, **k: rows)
    monkeypatch.setattr(qa.time, "monotonic", lambda: 0.0)
    assert qa.wait_for_download_link(dialog, "明细") == ("xxx 已完成 下载 明细.xlsx", href)
    clock = iter([0.0, 200.0])
    monkeypatch.setattr(qa.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(qa.time, "sleep", lambda s: None)
    with pytest.raises(qa.AgentError, match="120 秒"):
        qa.wait_for_download_link(dialog, "不匹配")


class _Target:
    def __init__(self, current: str, events: list[str]) -> None:
        self.current = current
        self.events = events

    def input_value(self) -> str:
        return self.current

    def click(self, **kwargs: Any) -> None:
        self.events.append("click")

    def press(self, key: str) -> None:
        self.events.append(key)

    def type(self, value: str) -> None:
        self.events.append(value)


def test_set_datetime_input_and_set_period_short_circuit(qa: ModuleType) -> None:
    events: list[str] = []
    qa.set_datetime_input(_Target("2026-01-05 00:00", events), "2026-01-05 00:00")
    assert events == []
    qa.set_datetime_input(_Target("", events), "2026-01-05 00:00")
    assert events == ["click", "Meta+A", "2026-01-05 00:00", "Enter"]
    frame = SimpleNamespace(
        locator=lambda sel: SimpleNamespace(count=lambda: 1, first=_Target("x", events))
    )
    qa.set_period(frame, None)
    assert len(events) == 4
    qa.set_period(frame, "2026-01")
    assert events[4:] == ["click", "Meta+A", "2026-01", "Tab"]
    empty = SimpleNamespace(locator=lambda sel: SimpleNamespace(count=lambda: 0))
    with pytest.raises(qa.AgentError, match="日期或月份输入框"):
        qa.set_period(empty, "2026-01")


def test_wait_for_report_and_click_exact_and_apply_filters_errors(
    qa: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    qa.wait_for_report(
        SimpleNamespace(locator=lambda sel: SimpleNamespace(inner_text=lambda **k: "共 12 条记录"))
    )
    slow = SimpleNamespace(locator=lambda sel: SimpleNamespace(inner_text=lambda **k: "加载中"))
    clock = iter([0.0, 100.0])
    monkeypatch.setattr(qa.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(qa.time, "sleep", lambda s: None)
    with pytest.raises(qa.AgentError, match="等待报表数据超时"):
        qa.wait_for_report(slow)
    page = SimpleNamespace(get_by_text=lambda *a, **k: SimpleNamespace(count=lambda: 0))
    with pytest.raises(qa.AgentError, match="页面未找到菜单或页签"):
        qa.click_exact(page, "缺失菜单")
    combo = SimpleNamespace(count=lambda: 0)
    with pytest.raises(qa.AgentError, match="未找到筛选字段"):
        qa.apply_filters(SimpleNamespace(get_by_role=lambda *a, **k: combo), {"部门": "一部"})


def test_main_pull_unknown_profile_returns_blocked_json(
    qa: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["qince_agent.py", "pull", "--profile", "nope"])
    monkeypatch.setattr(qa, "read_catalog", lambda: {"profiles": {}})
    assert qa.main() == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "blocked"
    assert "未知 profile" in out["error"]


def test_main_daily_reuses_existing_batch_without_export(
    qa: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    profile = {
        "top_menu": "报表中心",
        "tree_path": ["销售"],
        "tab": "T",
        "filters": {"a": "1"},
        "filename_hint": "h",
    }
    monkeypatch.setattr(qa, "read_catalog", lambda: {"profiles": {"daily-dealer-sales": profile}})
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "qince_agent.py",
            "daily",
            "--date",
            "2026-01-05",
            "--filter",
            "b=2",
            "--output-root",
            str(tmp_path),
        ],
    )
    seen: list[dict[str, Any]] = []
    existing = qa.BatchResult(
        status="success",
        batch_id="old",
        started_at="2026-01-05T10:00:00+08:00",
        reused_existing=True,
    )
    monkeypatch.setattr(
        qa, "find_reusable_batch", lambda root, request: seen.append(request) or existing
    )
    assert qa.main() == 0
    assert seen == [
        {
            "top_menu": "报表中心",
            "tree_path": ["销售"],
            "tab": "T",
            "period": "2026-01",
            "filters": {"a": "1", "b": "2"},
            "requested_date": "2026-01-05",
        }
    ]
    assert json.loads(capsys.readouterr().out)["batch_id"] == "old"


def test_build_parser_defaults(qa: ModuleType) -> None:
    args = qa.build_parser().parse_args(["daily", "--filter", "a=1", "--filter", "b=2"])
    assert args.command == "daily"
    assert args.date == "yesterday"
    assert args.filter == ["a=1", "b=2"]
    assert args.force is False
    assert args.headed is False
    with pytest.raises(SystemExit) as exc:
        qa.build_parser().parse_args(["export"])
    assert exc.value.code == 2
