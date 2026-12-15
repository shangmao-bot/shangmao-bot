"""客户自带高德企业版 Key 的只读地理采集客户端（V22-WO-02）。

安全与合规约束：
- 仅从环境变量 SMB_AMAP_KEY 读取，严禁写死官方 Key 或读取 .env 文件；
- 严格锁定 https://restapi.amap.com/v3/ 防止 SSRF；
- 默认 2.5 QPS 限速（>= 0.4s/次）+ 月度调用硬上限（默认 1,500 次）；
- 所有日志与异常自动脱敏 Key（key=[REDACTED]）。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from shangmao.security.egress import is_zero_egress_locked

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None  # type: ignore[assignment]

try:
    import msvcrt as _msvcrt
except ImportError:
    _msvcrt = None  # type: ignore[assignment]

_AMAP_BASE_URL = "https://restapi.amap.com/v3"
_KEY_QS_RE = re.compile(r"([?&]key=)[^&\s]+", re.IGNORECASE)


class AmapNotConfiguredError(RuntimeError):
    """未配置 SMB_AMAP_KEY 环境变量。"""


class AmapZeroEgressBlockedError(AmapNotConfiguredError):
    """命中零外传总闸，高德地理采集已强制离线降级。"""


class AmapQuotaExceededError(RuntimeError):
    """触发本机安全调用上限，自动熔断保护高德配额。"""


class AmapApiError(RuntimeError):
    """高德接口返回非成功状态或网络错误（已自动脱敏 Key）。"""


def redact_amap_key(text_val: str, raw_key: str = "") -> str:
    masked = _KEY_QS_RE.sub(r"\1[REDACTED]", text_val)
    if raw_key:
        masked = masked.replace(raw_key, "[REDACTED]")
    return masked


def load_amap_key_from_env() -> str:
    return os.environ.get("SMB_AMAP_KEY", "").strip()


def load_amap_monthly_cap_from_env() -> int:
    raw = os.environ.get("SMB_AMAP_MONTHLY_CAP", "1500").strip()
    try:
        val = int(raw)
    except ValueError:
        return 1500
    return max(10, min(val, 100000))


@dataclass(frozen=True)
class GeoPoint:
    lng: float
    lat: float


@contextmanager
def _exclusive_file_lock(lock_path: Path) -> Iterator[None]:
    """跨平台排他文件锁（POSIX 使用 fcntl.flock，Windows 使用 msvcrt.locking）。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if _fcntl is not None:
        with lock_path.open("a+", encoding="utf-8") as lock_fh:
            _fcntl.flock(lock_fh.fileno(), _fcntl.LOCK_EX)
            try:
                yield
            finally:
                _fcntl.flock(lock_fh.fileno(), _fcntl.LOCK_UN)
        return
    if _msvcrt is not None:
        with lock_path.open("a+b") as lock_fh:
            lock_fh.seek(0, os.SEEK_END)
            if lock_fh.tell() == 0:
                lock_fh.write(b"0")
                lock_fh.flush()
            deadline = time.monotonic() + 5.0
            locked = False
            msvcrt_locking = _msvcrt.locking
            lk_nblck = _msvcrt.LK_NBLCK
            lk_unlck = _msvcrt.LK_UNLCK
            while not locked:
                try:
                    lock_fh.seek(0)
                    msvcrt_locking(lock_fh.fileno(), lk_nblck, 1)
                    locked = True
                except OSError:
                    if time.monotonic() >= deadline:
                        raise AmapQuotaExceededError(
                            "高德月度配额文件锁等待超时，按 Fail-Closed 自动熔断"
                        ) from None
                    time.sleep(0.02)
            try:
                yield
            finally:
                lock_fh.seek(0)
                msvcrt_locking(lock_fh.fileno(), lk_unlck, 1)
        return
    raise AmapQuotaExceededError(
        "当前运行环境缺少跨进程文件锁支持，高德月度配额按 Fail-Closed 熔断"
    )


def _resolve_quota_state_path(
    quota_state_path: Path | None = None, config_dir: Path | None = None
) -> Path:
    if quota_state_path is not None:
        return Path(quota_state_path)
    if os.environ.get("SMB_AMAP_QUOTA_STATE", "").strip():
        return Path(os.environ["SMB_AMAP_QUOTA_STATE"].strip())
    if config_dir is not None:
        return Path(config_dir) / "amap_quota_state.json"
    return Path.home() / ".local" / "state" / "shangmao-bot" / "amap_quota_state.json"


def _read_locked_quota_counts(state_path: Path, month_key: str) -> dict[str, int]:
    """在持有 fcntl 文件锁的前提下读取月度计数；状态文件损坏时 Fail-Closed 熔断。"""
    if not state_path.is_file():
        return {}
    try:
        parsed = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AmapQuotaExceededError(
            f"高德月度配额状态文件损坏或不可读（{type(exc).__name__}），按 Fail-Closed 自动熔断"
        ) from None
    if not isinstance(parsed, dict):
        raise AmapQuotaExceededError("高德月度配额状态文件结构非法，按 Fail-Closed 自动熔断")
    if parsed.get("month") != month_key:
        return {}
    raw_counts = parsed.get("counts")
    if not isinstance(raw_counts, dict):
        raise AmapQuotaExceededError("高德月度配额计数字段非法，按 Fail-Closed 自动熔断")
    out: dict[str, int] = {}
    for k, v in raw_counts.items():
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise AmapQuotaExceededError("高德月度配额计数值非法，按 Fail-Closed 自动熔断")
        out[str(k)] = int(v)
    return out


def read_amap_monthly_usage(
    *,
    quota_state_path: Path | None = None,
    config_dir: Path | None = None,
) -> int:
    """在文件锁保护下读取当前月份（上海时区）全机累计已用高德调用次数。"""
    month_key = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")
    state_path = _resolve_quota_state_path(quota_state_path, config_dir)
    if not state_path.is_file():
        return 0
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = state_path.with_suffix(".lock")
    with _exclusive_file_lock(lock_path):
        counts = _read_locked_quota_counts(state_path, month_key)
        return sum(counts.values())


class AmapClient:
    """带 QPS 限流、配额硬顶与 Key 脱敏的高德 Web 服务只读客户端。"""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        max_qps: float = 2.5,
        monthly_cap: int | None = None,
        timeout_seconds: float = 10.0,
        http_client: httpx.Client | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        tenant_id: str | None = None,
        config_dir: Path | None = None,
        quota_state_path: Path | None = None,
    ) -> None:
        self._tenant_id = tenant_id
        self._config_dir = config_dir
        key = (api_key if api_key is not None else load_amap_key_from_env()).strip()
        if not key:
            raise AmapNotConfiguredError(
                "未检测到 SMB_AMAP_KEY 环境变量；"
                "请按 docs/amap-onboarding-guide.md 配置高德企业版 Key"
            )
        self._key = key
        self._min_interval = 1.0 / max(0.1, max_qps)
        self._monthly_cap = (
            monthly_cap if monthly_cap is not None else load_amap_monthly_cap_from_env()
        )
        self._timeout = timeout_seconds
        self._external_client = http_client
        self._clock = clock
        self._sleeper = sleeper
        self._last_call_at: float | None = None
        self.call_count: int = 0
        self._quota_state_path = _resolve_quota_state_path(quota_state_path, config_dir)

    @classmethod
    def read_monthly_usage(
        cls,
        *,
        quota_state_path: Path | None = None,
        config_dir: Path | None = None,
    ) -> int:
        """在文件锁保护下读取当前月份（上海时区）全机累计已用高德调用次数。"""
        return read_amap_monthly_usage(
            quota_state_path=quota_state_path, config_dir=config_dir
        )

    def _assert_egress_allowed(self) -> None:
        locked, reason = is_zero_egress_locked(self._tenant_id, self._config_dir)
        if locked:
            raise AmapZeroEgressBlockedError(reason)

    def _consume_monthly_quota(self) -> None:
        month_key = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")
        tenant_key = (self._tenant_id or "__default__").strip() or "__default__"
        state_path = self._quota_state_path
        state_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = state_path.with_suffix(".lock")
        with _exclusive_file_lock(lock_path):
            counts = _read_locked_quota_counts(state_path, month_key)
            machine_used = sum(counts.values())
            if machine_used >= self._monthly_cap or self.call_count >= self._monthly_cap:
                raise AmapQuotaExceededError(
                    f"已达到本机高德月度调用硬上限（{self._monthly_cap} 次，本月累计 "
                    f"{machine_used} 次），已自动停止请求"
                )
            counts[tenant_key] = counts.get(tenant_key, 0) + 1
            payload = json.dumps({"month": month_key, "counts": counts}, ensure_ascii=False)
            fd, tmp_name = tempfile.mkstemp(
                prefix="amap_quota_", suffix=".tmp", dir=str(state_path.parent)
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as tmp_fh:
                    tmp_fh.write(payload)
                os.replace(tmp_name, state_path)
            except Exception:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise

    def _throttle_and_count(self) -> None:
        self._consume_monthly_quota()
        now = self._clock()
        if self._last_call_at is not None:
            wait = self._min_interval - (now - self._last_call_at)
            if wait > 0:
                self._sleeper(wait)
        self._last_call_at = self._clock()
        self.call_count += 1

    def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        self._assert_egress_allowed()
        self._throttle_and_count()
        full_params = {**params, "key": self._key, "output": "JSON"}
        url = f"{_AMAP_BASE_URL}/{path.lstrip('/')}"
        try:
            if self._external_client is not None:
                resp = self._external_client.get(url, params=full_params, timeout=self._timeout)
            else:
                with httpx.Client(
                    timeout=self._timeout, follow_redirects=False, trust_env=False
                ) as cli:
                    resp = cli.get(url, params=full_params)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            safe_msg = redact_amap_key(str(exc), self._key)
            raise AmapApiError(f"高德接口请求失败: {safe_msg}") from None

        if not isinstance(data, dict) or str(data.get("status")) != "1":
            info = redact_amap_key(str(data.get("info", "UNKNOWN")), self._key)
            infocode = str(data.get("infocode", ""))
            raise AmapApiError(f"高德接口返回异常: infocode={infocode} info={info}")
        return data

    def geocode(self, address: str, *, city: str = "") -> GeoPoint | None:
        params: dict[str, Any] = {"address": address}
        if city:
            params["city"] = city
        data = self._get("geocode/geo", params)
        geocodes = data.get("geocodes") or []
        if not geocodes:
            return None
        loc = str(geocodes[0].get("location", ""))
        parts = loc.split(",")
        if len(parts) != 2:
            return None
        try:
            return GeoPoint(lng=float(parts[0]), lat=float(parts[1]))
        except ValueError:
            return None

    def around_search(
        self,
        lng: float,
        lat: float,
        *,
        types: str,
        radius_m: int = 500,
        page: int = 1,
        offset: int = 25,
    ) -> tuple[int, list[dict[str, Any]]]:
        data = self._get(
            "place/around",
            {
                "location": f"{lng:.6f},{lat:.6f}",
                "types": types,
                "radius": max(100, min(radius_m, 3000)),
                "page": page,
                "offset": max(1, min(offset, 25)),
            },
        )
        total = int(data.get("count") or 0)
        pois = data.get("pois") or []
        return total, [p for p in pois if isinstance(p, dict)]

    def polygon_search(
        self,
        lng_min: float,
        lat_min: float,
        lng_max: float,
        lat_max: float,
        *,
        types: str,
        page: int = 1,
        offset: int = 25,
    ) -> tuple[int, list[dict[str, Any]]]:
        polygon = f"{lng_min:.6f},{lat_min:.6f}|{lng_max:.6f},{lat_max:.6f}"
        data = self._get(
            "place/polygon",
            {
                "polygon": polygon,
                "types": types,
                "page": page,
                "offset": max(1, min(offset, 25)),
            },
        )
        total = int(data.get("count") or 0)
        pois = data.get("pois") or []
        return total, [p for p in pois if isinstance(p, dict)]


def doctor_check_amap(
    *, tenant_id: str | None = None, config_dir: Path | None = None
) -> dict[str, Any]:
    """零出网检查当前高德企业版配置状态与零外传总闸状态（绝不打印 Key 明文）。"""
    key = load_amap_key_from_env()
    cap = load_amap_monthly_cap_from_env()
    locked, lock_reason = is_zero_egress_locked(tenant_id, config_dir)
    if locked:
        hint = f"{lock_reason}；高德地图在线采集已禁用，自动降级纯本地模式"
    elif key:
        hint = "已检测到 SMB_AMAP_KEY（请确认已完成高德企业开发者认证与商用授权）"
    else:
        hint = "未配置 SMB_AMAP_KEY，自动运行纯 ERP 模式（参考 docs/amap-onboarding-guide.md）"
    return {
        "amap_configured": bool(key),
        "key_length": len(key) if key else 0,
        "monthly_call_cap": cap,
        "zero_egress_locked": locked,
        "zero_egress_reason": lock_reason,
        "mode_hint": hint,
    }
