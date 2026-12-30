"""WO-53 二轮复审单元回归：跨平台文件锁、舟谱库存成本防回填与零外传调度可观测。"""

from __future__ import annotations

import runpy
import subprocess
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from shangmao.diagnosis.growth_skills import (
    CaseGrain,
    HiddenChurnCaseInput,
    diagnose_apparent_churn_hidden_blocker,
)
from shangmao.geo import amap_client
from shangmao.scheduler import runtime as sched_runtime

REPO_ROOT = Path(__file__).resolve().parents[2]
_ZP = runpy.run_path(str(REPO_ROOT / "fetchers" / "zhoupu" / "import_data.py"))


def test_r1_create_app_without_fcntl_module() -> None:
    """模拟 Windows（fcntl 不可用）：App 工厂加载与离线启动绝不触发 ModuleNotFoundError。"""
    code = (
        "import sys; sys.modules['fcntl'] = None; "
        "from shangmao.api.app import create_app; "
        "app = create_app(local_identity=('t_win', 'boss', 'boss')); "
        "assert app is not None; print('WIN_APP_OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "WIN_APP_OK" in proc.stdout


def test_r1_amap_quota_lock_msvcrt_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows msvcrt 锁可完成月度配额读写与熔断；双锁均缺失时严格 Fail-Closed。"""
    monkeypatch.setenv("SMB_ZERO_EGRESS", "0")
    quota_path = tmp_path / "amap_quota_state.json"
    calls: list[tuple[int, int]] = []

    class _FakeMsvcrt:
        LK_NBLCK = 2
        LK_UNLCK = 0

        @staticmethod
        def locking(_fd: int, mode: int, nbytes: int) -> None:
            calls.append((mode, nbytes))

    monkeypatch.setattr(amap_client, "_fcntl", None)
    monkeypatch.setattr(amap_client, "_msvcrt", _FakeMsvcrt)

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"status": "1", "geocodes": [{"location": "121.4737,31.2304"}]},
        )

    transport = httpx.MockTransport(_ok_handler)
    with httpx.Client(transport=transport) as http_cli:
        cli = amap_client.AmapClient(
            api_key="test-amap-key-placeholder",
            monthly_cap=1,
            max_qps=100.0,
            http_client=http_cli,
            config_dir=tmp_path,
            quota_state_path=quota_path,
        )
        pt = cli.geocode("上海市")
        assert pt is not None
        assert amap_client.read_amap_monthly_usage(quota_state_path=quota_path) == 1
        with pytest.raises(amap_client.AmapQuotaExceededError):
            cli.geocode("北京市")

    # 校验确实走到了 msvcrt 的加锁(2)与解锁(0)
    assert (2, 1) in calls
    assert (0, 1) in calls

    monkeypatch.setattr(amap_client, "_msvcrt", None)
    with pytest.raises(amap_client.AmapQuotaExceededError):
        amap_client.read_amap_monthly_usage(quota_state_path=quota_path)


@pytest.mark.parametrize(
    ("mode", "expected_unit", "expected_total"),
    [
        ("normal", "9.0", "90.0"),
        ("no_price", "", ""),
        ("catalog_only", "", ""),
        ("total_only", "", "90.0"),
        ("no_goods", "", "90.0"),
        ("real_zero", "", ""),
        ("earliest", "9.0", "90.0"),
    ],
)
def test_x02_zhoupu_inventory_never_backfills_catalog_cost(
    mode: str, expected_unit: str, expected_total: str
) -> None:
    """X02：舟谱库存标准化严禁把商品档案 cost_price 追认为快照 unit_cost 或 total_value。"""
    goods = [{"goodsId": "A", "goodsName": "货", "baseUnitName": "瓶", "basePurchase": 6}]
    raw: dict[str, object] = {
        "goodsId": "A",
        "goodsName": "货",
        "warehouseName": "主仓",
        "physicalQuantity": 10,
        "availableQuantity": 10,
    }
    if mode in ("normal", "earliest"):
        raw.update({"baseCostPrice": 9, "physicalCostAmount": 90})
    elif mode == "total_only":
        raw.update({"physicalCostAmount": 90})
    elif mode == "real_zero":
        raw.update({"baseCostPrice": 0, "physicalCostAmount": 0})
    elif mode in ("no_goods", "no_price"):
        goods = []
    if mode == "no_goods":
        raw.update({"physicalCostAmount": 90})
    if mode == "earliest":
        raw.update({"expiredDate": "2026-11-26"})

    by_id, by_name = _ZP["build_goods_index"](goods)
    rows = _ZP["normalize_inventory_rows"]([raw], by_id, by_name)
    assert len(rows) == 1
    assert rows[0]["unit_cost"] == expected_unit
    assert rows[0]["total_value"] == expected_total


def test_ar_f2_scheduler_runtime_surfaces_zero_egress_blocked_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AR-F2：零外传锁拦截租户推送时，SchedulerRuntime 摘要必须计入 blocked_count。"""
    fake_eng = SimpleNamespace()
    monkeypatch.setattr(
        sched_runtime, "discover_active_webhook_tenants", lambda *, engine: ["t_lock"]
    )
    monkeypatch.setattr(
        sched_runtime,
        "run_im_webhook_briefs_cycle",
        lambda *_a, **_kw: {
            "sent_count": 0,
            "failed_count": 0,
            "blocked_count": 0,
            "skipped_idempotent_count": 0,
            "zero_egress_blocked": True,
        },
    )
    rt = sched_runtime.SchedulerRuntime(enabled=False, engine=fake_eng)  # type: ignore[arg-type]
    summary = rt.run_webhook_job(report_kind="morning")
    assert summary["tenants_count"] == 1
    assert summary["sent_count"] == 0
    assert summary["blocked_count"] == 1
    assert summary["zero_egress_blocked_tenants"] == 1


def test_r1_amap_msvcrt_retry_and_timeout_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows msvcrt 争用先失败两次后重试成功，超时仍严格 Fail-Closed。"""
    lock_file = tmp_path / "amap.lock"
    attempts = 0

    class _RetryMsvcrt:
        LK_NBLCK = 2
        LK_UNLCK = 0

        @staticmethod
        def locking(_fd: int, mode: int, _nbytes: int) -> None:
            nonlocal attempts
            if mode == 2:
                attempts += 1
                if attempts <= 2:
                    raise OSError("busy")

    monkeypatch.setattr(amap_client, "_fcntl", None)
    monkeypatch.setattr(amap_client, "_msvcrt", _RetryMsvcrt)
    monkeypatch.setattr(amap_client.time, "sleep", lambda _s: None)
    with amap_client._exclusive_file_lock(lock_file):
        assert attempts == 3

    class _AlwaysBusyMsvcrt:
        LK_NBLCK = 2
        LK_UNLCK = 0

        @staticmethod
        def locking(_fd: int, _mode: int, _nbytes: int) -> None:
            raise OSError("always busy")

    ticks = iter([0.0, 0.0, 10.0])
    monkeypatch.setattr(amap_client, "_msvcrt", _AlwaysBusyMsvcrt)
    monkeypatch.setattr(amap_client.time, "monotonic", lambda: next(ticks, 10.0))
    with (
        pytest.raises(amap_client.AmapQuotaExceededError),
        amap_client._exclusive_file_lock(lock_file),
    ):
        pass


def test_opus_b3_zero_ar_without_credit_limit_is_credit_pass() -> None:
    """零应收欠款且未传授信上限时，假流失与空白门店均不得误锁待核授信。"""
    rep = diagnose_apparent_churn_hidden_blocker(
        HiddenChurnCaseInput(
            case_id="zero-ar-nolim",
            grain=CaseGrain(
                store_canonical_key="S-0",
                store_display_name="现款店",
                canonical_sku="ALL",
                pack_key="ALL",
                sku_display_name="全部",
                category="饮",
                channel="terminal",
                channel_pattern="conv",
                window_start=date(2026, 11, 1),
                window_end=date(2026, 11, 30),
            ),
            historical_order_count=6,
            median_gap_days=Decimal("10"),
            days_since_last_order=26,
            last_order_vs_median_ratio=Decimal("1.0"),
            ar_balance_cents=0,
            credit_limit_cents=None,
            data_authenticity="simulated",
        )
    )
    assert rep.business_chain[1].state == "pass"
    assert rep.priority_action.action_kind == "rep_follow_up_churn"
