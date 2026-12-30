"""WO-54 Wave 3D 回归测试：自定义模块脱敏/投影、MCP、IM/Webhook、调度器与 V2 配置引擎。

覆盖 W7-01 ~ W7-10 的反例与正向对照。
"""

from __future__ import annotations

import contextlib
import shutil
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from shangmao.api.cockpit_auth import ViewerContext
from shangmao.cli import main as cli_main
from shangmao.im.webhooks import (
    WebhookValidationError,
    validate_cockpit_base_url,
    validate_webhook_url,
)
from shangmao.mcp_server import tools as mcp_tools
from shangmao.modules import catalog as catalog_mod
from shangmao.modules import composer as composer_mod
from shangmao.modules import sanitizer as san_mod
from shangmao.scheduler import runtime as sched_mod
from shangmao.security.egress import PLATFORM_IMMUTABLE_LLM_DENY
from shangmao.v2_config.compiler import ConfigCandidate, compile_config, write_lock_file

pytestmark = pytest.mark.contract


def _viewer(role: str = "boss", tenant_id: str = "t-wo54-w3d") -> ViewerContext:
    return ViewerContext(tenant_id=tenant_id, user_id="u-1", role=role, is_demo=False)


def _write_lock(
    out_dir: Path, tenant_id: str, *, mode: str = "local_db_masked_domestic_api"
) -> Path:
    compiled = compile_config(
        tenant_id,
        [
            ConfigCandidate(
                key="security.deployment_mode",
                value=mode,
                layer="L1_security_and_safety_floor",
                source="wo54-w3d-test",
                signoff_owner="owner_boss",
                evidence_ref="WO54-W3D-EV-001",
            )
        ],
        available_evidence_refs=frozenset({"WO54-W3D-EV-001"}),
        allowed_signoff_owners=frozenset({"owner_boss"}),
        as_of_date=date(2026, 11, 20),
    )
    return write_lock_file(compiled, out_dir)


def _tab_env(data: dict[str, Any], *, status: str = "ready") -> Any:
    return SimpleNamespace(
        data=data,
        availability=SimpleNamespace(
            status=status, missing_tables=[], missing_dimensions=[], unlock_hint=""
        ),
    )


# ── W7-02：不可见/控制字符绕过防护 ────────────────────────────────────────────


def test_w7_02_sanitizer_strips_invisible_control_chars_before_masking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        san_mod, "_query_matching_entities", lambda _s, _v, _h: [("customer", "华润万家")]
    )
    raw = "查华\u200b润\u00ad万\u2060家\x00门店\x07\n手机１３８００１３８０００\u2066\u2069\x7f"
    redacted_list, summary = san_mod.sanitize_prompt_texts(
        session=None,  # type: ignore[arg-type]
        viewer=_viewer(),
        texts=[raw],
    )
    out = redacted_list[0]
    assert "华润万家" not in out
    assert "13800138000" not in out
    assert "\n" in out
    for ch in ("\u200b", "\u00ad", "\u2060", "\u2066", "\u2069", "\x00", "\x07", "\x7f"):
        assert ch not in out
    assert summary.entities_masked == 1


# ── W7-01：跨字段拆分实体脱敏 ─────────────────────────────────────────────────


def test_w7_01_sanitizer_cross_field_split_entity_masked_unrestorable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        san_mod, "_query_matching_entities", lambda _s, _v, _h: [("customer", "华润万家")]
    )
    texts = ["请核查客户华润", "万家近期动销", "同一字段内的华润万家也应脱敏"]
    redacted_list, summary = san_mod.sanitize_prompt_texts(
        session=None,  # type: ignore[arg-type]
        viewer=_viewer(),
        texts=texts,
    )
    assert "华润" not in redacted_list[0]
    assert "万家" not in redacted_list[1]
    assert "⟦ENT_SPLIT_1⟧" in redacted_list[0]
    assert "⟦ENT_SPLIT_1⟧" in redacted_list[1]
    assert "请核查客户" in redacted_list[0]
    assert "近期动销" in redacted_list[1]
    assert "⟦C1⟧" in redacted_list[2]
    assert summary.entities_masked >= 2
    restored_split = summary.restore_safe_display(
        redacted_list[0] + redacted_list[1]
    )
    assert restored_split == "请核查客户⟦ENT_SPLIT_1⟧⟦ENT_SPLIT_1⟧近期动销"


def test_w7_01_sanitizer_single_field_behaviour_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        san_mod, "_query_matching_entities", lambda _s, _v, _h: [("customer", "华润万家")]
    )
    redacted_list, summary = san_mod.sanitize_prompt_texts(
        session=None,  # type: ignore[arg-type]
        viewer=_viewer(),
        texts=["查华润万家销售"],
    )
    assert redacted_list[0] == "查⟦C1⟧销售"
    assert summary.entities_masked == 1
    assert summary.restore_safe_display(redacted_list[0]) == "查华润万家销售"


# ── W7-03：MCP get_today_actions 非财务岗位统一脱敏 ───────────────────────────


@pytest.mark.parametrize("role", ["sales", "ops", "scm"])
def test_w7_03_mcp_today_actions_non_finance_sanitized(
    role: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_report = {
        "items": [
            {
                "item_kind": "action",
                "signal_code": "S5",
                "title": "应收 ¥1000 门店回访",
                "detail": "门店应收余额 5000元 待核",
                "decision_title": "确认欠款 800元",
                "decision_detail": "冻结授信 3000元",
                "amount_cents": 123456,
                "unit_cost_cents": 999,
            },
            {
                "item_kind": "signal",
                "signal_code": "S4",
                "title": "成本倒挂",
                "detail": "单位成本 200 cents",
                "amount_cents": 400,
            },
            {
                "item_kind": "signal",
                "signal_code": "sf_06",
                "title": "成本倒挂",
                "detail": "单位成本 200 cents",
                "amount_cents": 400,
            },
        ],
        "disclosures": [],
    }

    @contextlib.contextmanager
    def _fake_rls(*_args: Any, **_kwargs: Any):
        yield object()

    monkeypatch.setattr(mcp_tools, "rls_session", _fake_rls)
    monkeypatch.setattr(mcp_tools, "_load_runtime", lambda _root, _tid: None)
    monkeypatch.setattr(
        mcp_tools, "get_role_home_today_todos", lambda *_a, **_kw: dict(raw_report)
    )
    toolset = mcp_tools.ShangmaoMcpToolset(
        lambda: _viewer(role, "t-wo54-w3d"), config_dir=tmp_path, engine=object()
    )
    result = toolset.get_today_actions(as_of_date="2026-06-15")
    assert result["v2_lock_applied"] is False
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert "amount_cents" not in item
    if role in {"sales", "ops"}:
        assert "unit_cost_cents" not in item
    assert "5000" not in item["detail"]
    assert "1000" not in item["title"]
    assert all(i.get("signal_code") not in {"S4", "sf_06"} for i in result["items"])


def test_w7_03_mcp_today_actions_finance_keeps_finance_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_report = {
        "items": [
            {
                "item_kind": "signal",
                "signal_code": "S4",
                "title": "价格倒挂核验",
                "detail": "单位成本 200 cents",
                "amount_cents": 400,
            }
        ],
        "disclosures": [],
    }

    @contextlib.contextmanager
    def _fake_rls(*_args: Any, **_kwargs: Any):
        yield object()

    monkeypatch.setattr(mcp_tools, "rls_session", _fake_rls)
    monkeypatch.setattr(mcp_tools, "_load_runtime", lambda _root, _tid: None)
    monkeypatch.setattr(
        mcp_tools, "get_role_home_today_todos", lambda *_a, **_kw: dict(raw_report)
    )
    toolset = mcp_tools.ShangmaoMcpToolset(
        lambda: _viewer("boss", "t-wo54-w3d"), config_dir=tmp_path, engine=object()
    )
    result = toolset.get_today_actions(as_of_date="2026-06-15")
    assert len(result["items"]) == 1
    assert result["items"][0]["signal_code"] == "S4"
    assert result["items"][0]["amount_cents"] == 400


# ── W7-04：MCP _load_runtime 复用统一租户解析优先级 ──────────────────────────


def test_w7_04_mcp_load_runtime_priority_paths(tmp_path: Path) -> None:
    tid = "t-wo54-w3d-priority"
    _write_lock(tmp_path / tid, tid)
    rt = mcp_tools._load_runtime(tmp_path, tid)
    assert rt is not None
    assert rt.tenant_id == tid

    shutil.rmtree(tmp_path / tid)
    _write_lock(tmp_path / "tenants" / tid, tid)
    rt2 = mcp_tools._load_runtime(tmp_path, tid)
    assert rt2 is not None
    assert rt2.tenant_id == tid

    shutil.rmtree(tmp_path / "tenants" / tid)
    _write_lock(tmp_path / "customers" / tid, tid)
    rt3 = mcp_tools._load_runtime(tmp_path, tid)
    assert rt3 is not None
    assert rt3.tenant_id == tid

    shutil.rmtree(tmp_path / "customers" / tid)
    _write_lock(tmp_path, tid)
    rt4 = mcp_tools._load_runtime(tmp_path, tid)
    assert rt4 is not None
    assert rt4.tenant_id == tid

    (tmp_path / "effective_config.lock.yaml").unlink()
    assert mcp_tools._load_runtime(tmp_path, tid) is None


# ── W7-05：AI 定制零外传走中央 Fail-Closed 门禁 + 捕获 YAML 异常 ─────────────


def test_w7_05_composer_zero_egress_central_fail_closed_and_yaml_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)

    # 空配置根无租户目录无锁：正向放行
    blocked, _notice = composer_mod._resolve_zero_egress_policy("t-wo54-w3d", config_dir=tmp_path)
    assert blocked is False

    # 租户目录存在但锁缺失：中央门禁 Fail-Closed
    (tmp_path / "customers" / "t-wo54-w3d").mkdir(parents=True)
    blocked_missing, notice_missing = composer_mod._resolve_zero_egress_policy(
        "t-wo54-w3d", config_dir=tmp_path
    )
    assert blocked_missing is True
    assert notice_missing

    # 租户锁损坏 YAML：不抛异常，Fail-Closed
    bad_dir = tmp_path / "tenants" / "t-wo54-bad"
    bad_dir.mkdir(parents=True)
    (bad_dir / "effective_config.lock.yaml").write_text("{{{broken: [", encoding="utf-8")
    blocked_bad, notice_bad = composer_mod._resolve_zero_egress_policy(
        "t-wo54-bad", config_dir=tmp_path
    )
    assert blocked_bad is True
    assert "校验失败" in notice_bad

    # 根目录锁损坏 YAML：补充检查捕获 yaml.YAMLError，不抛 500
    root_bad = tmp_path / "root_bad"
    root_bad.mkdir()
    (root_bad / "effective_config.lock.yaml").write_text("{{{[bad yaml", encoding="utf-8")
    blocked_root, notice_root = composer_mod._resolve_zero_egress_policy(
        "t-wo54-root", config_dir=root_bad
    )
    assert blocked_root is True
    assert "校验失败" in notice_root


# ── W7-06 / W7-08：自定义模块投影三态 NULL ≠ 0 与文案 ────────────────────────


def test_w7_06_sales_kpi_summary_preserves_none_and_zero() -> None:
    env_none = _tab_env(
        {
            "kpi": {
                "net_sales_cents": None,
                "valid_order_count": None,
                "active_store_count": None,
                "active_sku_count": None,
            },
            "distribution_summary": {"distribution_rate": None},
        }
    )
    raw_proj, payload, _avail = catalog_mod._proj_sales_kpi_summary(
        env_none, None, "kpi_strip", None  # type: ignore[arg-type]
    )
    assert raw_proj["valid_order_count"] is None
    assert raw_proj["active_store_count"] is None
    assert raw_proj["active_sku_count"] is None
    assert raw_proj["distribution_rate_pct"] is None
    items = {item.key: item for item in payload.items}
    for key in (
        "valid_order_count",
        "active_store_count",
        "active_sku_count",
        "distribution_rate_pct",
    ):
        assert items[key].value is None
        assert items[key].pending is True

    env_zero = _tab_env(
        {
            "kpi": {
                "net_sales_cents": 0,
                "valid_order_count": 0,
                "active_store_count": 0,
                "active_sku_count": 0,
            },
            "distribution_summary": {"distribution_rate": 0.0},
        }
    )
    raw_zero, payload_zero, _ = catalog_mod._proj_sales_kpi_summary(
        env_zero, None, "kpi_strip", None  # type: ignore[arg-type]
    )
    assert raw_zero["valid_order_count"] == 0
    assert raw_zero["distribution_rate_pct"] == 0.0
    items_zero = {item.key: item for item in payload_zero.items}
    for key in (
        "valid_order_count",
        "active_store_count",
        "active_sku_count",
        "distribution_rate_pct",
    ):
        assert items_zero[key].value == 0 or items_zero[key].value == 0.0
        assert items_zero[key].pending is False


def test_w7_08_margin_waterfall_gp1_none_sub_text() -> None:
    env_none = _tab_env(
        {
            "kpi": {
                "net_sales_cents": 0,
                "gross_profit_one_cents": None,
                "gross_margin_one_pct": None,
                "missing_cost_rows": 0,
            },
            "blocks": {},
        }
    )
    _raw, payload, _avail = catalog_mod._proj_finance_margin_waterfall(
        env_none, None, "kpi_strip", None  # type: ignore[arg-type]
    )
    gp1_item = next(i for i in payload.items if i.key == "gross_profit_one_cents")
    assert gp1_item.sub == "毛利一待核（缺已确认销售明细或成本凭据）"
    assert gp1_item.pending is True
    assert gp1_item.tone == "warn"

    env_ok = _tab_env(
        {
            "kpi": {
                "net_sales_cents": 10000,
                "gross_profit_one_cents": 2000,
                "gross_margin_one_pct": 20.0,
                "missing_cost_rows": 0,
            },
            "blocks": {},
        }
    )
    _, payload_ok, _ = catalog_mod._proj_finance_margin_waterfall(
        env_ok, None, "kpi_strip", None  # type: ignore[arg-type]
    )
    gp1_ok = next(i for i in payload_ok.items if i.key == "gross_profit_one_cents")
    assert gp1_ok.sub == "全量销售行已核成本"
    assert gp1_ok.pending is False

    env_miss = _tab_env(
        {
            "kpi": {
                "net_sales_cents": 10000,
                "gross_profit_one_cents": 2000,
                "gross_margin_one_pct": 20.0,
                "missing_cost_rows": 3,
            },
            "blocks": {},
        }
    )
    _, payload_miss, _ = catalog_mod._proj_finance_margin_waterfall(
        env_miss, None, "kpi_strip", None  # type: ignore[arg-type]
    )
    gp1_miss = next(i for i in payload_miss.items if i.key == "gross_profit_one_cents")
    assert gp1_miss.sub == "缺成本 3 行已单列"


# ── W7-07：畸形 URL / 非法端口统一转 WebhookValidationError ─────────────────


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://qyapi.weixin.qq.com:abc/hook",
        "https://[bad/x",
        "https://qyapi.weixin.qq.com:99999/hook",
    ],
)
def test_w7_07_validate_webhook_url_converts_value_error(bad_url: str) -> None:
    with pytest.raises(WebhookValidationError) as exc:
        validate_webhook_url("wecom_webhook", bad_url, resolve_dns=False)
    assert type(exc.value) is WebhookValidationError
    assert "格式非法" in str(exc.value)


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://qyapi.weixin.qq.com:abc/hook",
        "https://[bad/x",
        "http://example.com:99999",
    ],
)
def test_w7_07_validate_cockpit_base_url_converts_value_error(bad_url: str) -> None:
    with pytest.raises(WebhookValidationError) as exc:
        validate_cockpit_base_url(bad_url)
    assert type(exc.value) is WebhookValidationError
    assert "格式非法" in str(exc.value)


def test_w7_07_valid_urls_still_pass() -> None:
    valid = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abcdef"
    assert validate_webhook_url("wecom_webhook", valid, resolve_dns=False) == valid
    assert validate_cockpit_base_url("https://cockpit.example.com/") == (
        "https://cockpit.example.com"
    )


# ── W7-09：smb v2 compile-config 自动加载旧锁跨锁单调校验 ────────────────────


def _run_cli(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]):
    monkeypatch.setattr(sys, "argv", ["smb", *argv])
    try:
        rc = cli_main()
    except SystemExit as exc:
        out = capsys.readouterr()
        return int(exc.code or 0), out.out, out.err
    out = capsys.readouterr()
    return rc, out.out, out.err


def _write_answers(path: Path) -> None:
    path.write_text(
        "available_evidence_refs:\n"
        "  - WO54-W3D-EV-001\n"
        "allowed_signoff_owners:\n"
        "  - owner_boss\n"
        "answers:\n"
        "  security.deployment_mode:\n"
        "    value: local_db_masked_domestic_api\n"
        "    evidence_ref: WO54-W3D-EV-001\n"
        "    signoff_owner: owner_boss\n",
        encoding="utf-8",
    )


def test_w7_09_compile_config_loads_previous_lock_and_blocks_regression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tid = "t-wo54-w3d-cli"
    answers = tmp_path / "answers.yaml"
    _write_answers(answers)
    out_dir = tmp_path / "out"
    base_argv = [
        "v2",
        "compile-config",
        "--tenant",
        tid,
        "--answers",
        str(answers),
        "--out",
        str(out_dir),
        "--as-of",
        "2026-11-20",
    ]

    # 1) 无旧锁：正常编译成功
    rc, out, _err = _run_cli(monkeypatch, capsys, base_argv)
    assert rc == 0
    assert "config_hash" in out
    assert (out_dir / "effective_config.lock.yaml").is_file()

    # 2) 旧锁含追加禁列，新答案省略 -> 跨锁单调守卫必须拦截
    old_lock_compile = compile_config(
        tid,
        [
            ConfigCandidate(
                "security.egress_deny_llm",
                sorted(PLATFORM_IMMUTABLE_LLM_DENY | {"supplier_secret_rebate_cents"}),
                "L1_security_and_safety_floor",
                "old_lock",
            )
        ],
    )
    write_lock_file(old_lock_compile, out_dir)
    rc2, _out2, err2 = _run_cli(monkeypatch, capsys, base_argv)
    assert rc2 == 2
    assert "历史 LLM 禁列缩减" in err2 or "lint_04_safety_regression" in err2

    # 3) 旧锁租户不匹配 -> Fail-Closed 拒绝覆盖
    other_dir = tmp_path / "out_other"
    write_lock_file(compile_config("other-tenant", []), other_dir)
    rc3, _out3, err3 = _run_cli(
        monkeypatch,
        capsys,
        [
            "v2",
            "compile-config",
            "--tenant",
            tid,
            "--answers",
            str(answers),
            "--out",
            str(other_dir),
            "--as-of",
            "2026-11-20",
        ],
    )
    assert rc3 == 2
    assert "不匹配" in err3

    # 4) 旧锁损坏 -> Fail-Closed 拒绝静默丢弃
    corrupt_dir = tmp_path / "out_corrupt"
    corrupt_dir.mkdir()
    (corrupt_dir / "effective_config.lock.yaml").write_text("{{{[bad", encoding="utf-8")
    rc4, _out4, err4 = _run_cli(
        monkeypatch,
        capsys,
        [
            "v2",
            "compile-config",
            "--tenant",
            tid,
            "--answers",
            str(answers),
            "--out",
            str(corrupt_dir),
            "--as-of",
            "2026-11-20",
        ],
    )
    assert rc4 == 2
    assert "拒绝" in err4


# ── W7-10：SchedulerRuntime 周报/月报加载并传入租户 v2_runtime ────────────────


def test_w7_10_scheduler_weekly_monthly_pass_v2_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = "t-wo54-w3d-sched"
    _write_lock(tmp_path / "customers" / tid, tid)

    @contextlib.contextmanager
    def _fake_rls(*_args: Any, **_kwargs: Any):
        yield object()

    captured: list[tuple[str, str, Any]] = []

    def _fake_weekly(_session: Any, tenant: str, as_of_date: date, *, v2_runtime: Any = None):
        captured.append(("weekly", tenant, v2_runtime))
        return {
            "kind": "v2_weekly_brief",
            "as_of_date": as_of_date.isoformat(),
            "actions_summary": {},
            "master_dirty_summary": {},
            "near_expiry_summary": {},
        }

    def _fake_monthly(
        _session: Any,
        tenant: str,
        *,
        baseline_period: str,
        current_period: str,
        v2_runtime: Any = None,
    ):
        captured.append(("monthly", tenant, v2_runtime))
        return {
            "kind": "v2_monthly_close_review",
            "gross_margin_waterfall": {},
            "voucher_conservation_summary": {},
        }

    monkeypatch.setattr(sched_mod, "discover_active_flywheel_tenants", lambda **_kw: [tid])
    monkeypatch.setattr(sched_mod, "rls_session", _fake_rls)
    monkeypatch.setattr(sched_mod, "build_v2_weekly_brief", _fake_weekly)
    monkeypatch.setattr(sched_mod, "build_v2_monthly_close_review", _fake_monthly)

    runtime = sched_mod.SchedulerRuntime(enabled=False, engine=object(), config_dir=tmp_path)
    weekly_summary = runtime.run_weekly_brief_job()
    monthly_summary = runtime.run_monthly_review_job()
    assert weekly_summary["completed_count"] == 1
    assert monthly_summary["completed_count"] == 1
    assert len(captured) == 2
    for _kind, tenant, rt in captured:
        assert tenant == tid
        assert rt is not None
        assert rt.tenant_id == tid
    digests = runtime.get_tenant_digests(tid)
    assert digests[sched_mod.V2_WEEKLY_BRIEF_JOB_ID]["v2_lock_applied"] is True
    assert digests[sched_mod.V2_MONTHLY_REVIEW_JOB_ID]["v2_lock_applied"] is True


def test_w7_10_scheduler_corrupt_lock_fail_closed_isolates_tenant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """独立审计加固：损坏/篡改 V2 参数锁必须按 Fail-Closed 隔离本租户，绝不降级无锁推送错报。"""
    tid = "t-wo54-w3d-bad-sched"
    bad_dir = tmp_path / "customers" / tid
    bad_dir.mkdir(parents=True)
    (bad_dir / "effective_config.lock.yaml").write_text("{{{[bad", encoding="utf-8")

    @contextlib.contextmanager
    def _fake_rls(*_args: Any, **_kwargs: Any):
        yield object()

    captured: list[Any] = []

    def _fake_weekly(_session: Any, tenant: str, as_of_date: date, *, v2_runtime: Any = None):
        captured.append(v2_runtime)
        return {
            "kind": "v2_weekly_brief",
            "as_of_date": as_of_date.isoformat(),
            "actions_summary": {},
            "master_dirty_summary": {},
            "near_expiry_summary": {},
        }

    monkeypatch.setattr(sched_mod, "discover_active_flywheel_tenants", lambda **_kw: [tid])
    monkeypatch.setattr(sched_mod, "rls_session", _fake_rls)
    monkeypatch.setattr(sched_mod, "build_v2_weekly_brief", _fake_weekly)

    runtime = sched_mod.SchedulerRuntime(enabled=False, engine=object(), config_dir=tmp_path)
    with caplog.at_level("WARNING"):
        summary = runtime.run_weekly_brief_job()
    assert summary["completed_count"] == 0
    assert summary["error_count"] == 1
    assert captured == []
    assert "租户级异常" in caplog.text
    assert runtime.get_tenant_digests(tid) == {}


def test_audit_w7_01_cross_field_split_phone_pii_redacted(seed: Any, as_role: Any) -> None:
    """独立审计加固：跨字段拆分为 3/4/4 位短段手机号同样被不可还原脱敏，不绕过单字段正则。"""
    t = seed.tenant_id
    viewer = ViewerContext(t, "boss-1", "boss", False)
    with as_role(t, "boss-1", "boss") as s:
        redacted, summary = san_mod.sanitize_prompt_texts(
            s,
            viewer,
            ["请核对联系手机 138", "1234", "5678 的回款进度"],
        )
    joined_out = "\n".join(redacted)
    assert "138" not in joined_out
    assert "1234" not in joined_out
    assert "5678" not in joined_out
    assert "⟦TEL_SPLIT_1⟧" in joined_out
    assert summary.patterns_masked >= 1


def test_p4_p1_19_cross_field_split_pii_with_trailing_separators_and_4digit_id(
    seed: Any, as_role: Any
) -> None:
    """P1-#19：带尾部分隔符的跨字段手机号与任意 4 位切分身份证号/银行卡号均须被拦截脱敏。"""
    t = seed.tenant_id
    viewer = ViewerContext(t, "boss-1", "boss", False)
    with as_role(t, "boss-1", "boss") as s:
        r_dash, _ = san_mod.sanitize_prompt_texts(
            s, viewer, ["请核对手机 138-", "1234", "5678 回款"]
        )
        out_dash = "\n".join(r_dash)
        assert "138" not in out_dash
        assert "1234" not in out_dash
        assert "5678" not in out_dash
        assert "⟦TEL_SPLIT_" in out_dash

        r_sp, _ = san_mod.sanitize_prompt_texts(s, viewer, ["138 ", "1234", "5678"])
        out_sp = "\n".join(r_sp)
        assert "138" not in out_sp
        assert "1234" not in out_sp
        assert "5678" not in out_sp
        assert "⟦TEL_SPLIT_" in out_sp

        r_id, _ = san_mod.sanitize_prompt_texts(
            s, viewer, ["1101", "0119", "9001", "0112", "34X"]
        )
        out_id = "\n".join(r_id)
        for seg in ("1101", "0119", "9001", "0112", "34X"):
            assert seg not in out_id
        assert "⟦ID_SPLIT_" in out_id

        r_acct, _ = san_mod.sanitize_prompt_texts(
            s, viewer, ["6222", "0202", "0000", "1234", "567"]
        )
        out_acct = "\n".join(r_acct)
        for seg in ("6222", "0202", "1234", "567"):
            assert seg not in out_acct
        assert "⟦ACCT_SPLIT_" in out_acct


# ── WO-54 Wave P2-5 反例测试（W3D-P2-1 ~ W3D-P2-3）─────────────────────────────


def test_p2_w3d_1_overlapping_cross_field_entities_deduplicated_single_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """W3D-P2-1：重叠实体跨字段命中时先合并区间，只产出 1 个 ENT_SPLIT 且计数为 1。"""
    monkeypatch.setattr(
        san_mod,
        "_query_matching_entities",
        lambda _s, _v, _h: [("customer", "华润万家超市"), ("customer", "华润万家")],
    )
    redacted_list, summary = san_mod.sanitize_prompt_texts(
        session=None,  # type: ignore[arg-type]
        viewer=_viewer(),
        texts=["请核查华润", "万家超市近期动销"],
    )
    joined = "\n".join(redacted_list)
    assert "华润" not in joined
    assert "万家" not in joined
    assert "超市" not in joined
    assert "⟦ENT_SPLIT_1⟧" in redacted_list[0]
    assert "⟦ENT_SPLIT_1⟧" in redacted_list[1]
    assert "⟦ENT_SPLIT_2⟧" not in joined
    assert summary.entities_masked == 1


def test_p2_w3d_2_pipe_and_multi_separator_id_phone_bank_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """W3D-P2-2：单字段竖线切分身份证与跨字段多分隔符手机/身份证/银行卡均脱敏且不双计。"""
    monkeypatch.setattr(san_mod, "_query_matching_entities", lambda _s, _v, _h: [])
    single_id, s_single = san_mod.sanitize_prompt_texts(
        session=None,  # type: ignore[arg-type]
        viewer=_viewer(),
        texts=["核对身份 1101|0119|9001|0112|34X 完成"],
    )
    assert "1101" not in single_id[0]
    assert "34X" not in single_id[0]
    assert s_single.patterns_masked == 1

    cross_id, s_cross_id = san_mod.sanitize_prompt_texts(
        session=None,  # type: ignore[arg-type]
        viewer=_viewer(),
        texts=["1101|", "0119|", "9001|", "0112|", "34X"],
    )
    out_id = "\n".join(cross_id)
    assert "1101" not in out_id
    assert "34X" not in out_id
    assert "⟦ID_SPLIT_1⟧" in out_id
    assert "⟦ACCT_SPLIT_" not in out_id
    assert s_cross_id.patterns_masked == 1

    cross_phone, s_phone = san_mod.sanitize_prompt_texts(
        session=None,  # type: ignore[arg-type]
        viewer=_viewer(),
        texts=["联系 138--", "1234/", "5678 回款"],
    )
    out_phone = "\n".join(cross_phone)
    assert "138" not in out_phone
    assert "1234" not in out_phone
    assert "5678" not in out_phone
    assert "⟦TEL_SPLIT_1⟧" in out_phone
    assert s_phone.patterns_masked == 1


def test_p2_w3d_3_compile_config_new_out_dir_still_enforces_existing_tenant_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """W3D-P2-3：--out 指向全新空目录时仍须发现实例配置目录中该租户既有锁并阻断安全降级。"""
    tid = "t-wo54-w3d-p2-3"
    cfg_dir = tmp_path / "cfg_root"
    old_lock = compile_config(
        tid,
        [
            ConfigCandidate(
                "security.egress_deny_llm",
                sorted(PLATFORM_IMMUTABLE_LLM_DENY | {"supplier_secret_rebate_cents"}),
                "L1_security_and_safety_floor",
                "existing_tenant_lock",
            )
        ],
    )
    write_lock_file(old_lock, cfg_dir / "tenants" / tid)

    answers = tmp_path / "answers.yaml"
    _write_answers(answers)
    brand_new_out = tmp_path / "brand_new_out_dir"
    rc, _out, err = _run_cli(
        monkeypatch,
        capsys,
        [
            "--config-dir",
            str(cfg_dir),
            "v2",
            "compile-config",
            "--tenant",
            tid,
            "--answers",
            str(answers),
            "--out",
            str(brand_new_out),
            "--as-of",
            "2026-11-20",
        ],
    )
    assert rc == 2
    assert "历史 LLM 禁列缩减" in err or "lint_04_safety_regression" in err
    assert not (brand_new_out / "effective_config.lock.yaml").exists()
