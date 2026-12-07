"""客户自带高德企业版 Key 的只读地理采集客户端（V22-WO-02）。

安全与合规约束：
- 仅从环境变量 SMB_AMAP_KEY 读取，严禁写死官方 Key 或读取 .env 文件；
- 严格锁定 https://restapi.amap.com/v3/ 防止 SSRF；
- 默认 2.5 QPS 限速（>= 0.4s/次）+ 月度调用硬上限（默认 1,500 次）；
- 所有日志与异常自动脱敏 Key（key=[REDACTED]）。
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

_AMAP_BASE_URL = "https://restapi.amap.com/v3"
_KEY_QS_RE = re.compile(r"([?&]key=)[^&\s]+", re.IGNORECASE)


class AmapNotConfiguredError(RuntimeError):
    """未配置 SMB_AMAP_KEY 环境变量。"""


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
    ) -> None:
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

    def _throttle_and_count(self) -> None:
        if self.call_count >= self._monthly_cap:
            raise AmapQuotaExceededError(
                f"已达到本机高德调用硬上限（{self._monthly_cap} 次），已自动停止请求"
            )
        now = self._clock()
        if self._last_call_at is not None:
            wait = self._min_interval - (now - self._last_call_at)
            if wait > 0:
                self._sleeper(wait)
        self._last_call_at = self._clock()
        self.call_count += 1

    def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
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


def doctor_check_amap() -> dict[str, Any]:
    """零出网检查当前高德企业版配置状态（绝不打印 Key 明文）。"""
    key = load_amap_key_from_env()
    cap = load_amap_monthly_cap_from_env()
    return {
        "amap_configured": bool(key),
        "key_length": len(key) if key else 0,
        "monthly_call_cap": cap,
        "mode_hint": (
            "已检测到 SMB_AMAP_KEY（请确认已完成高德企业开发者认证与商用授权）"
            if key
            else "未配置 SMB_AMAP_KEY，自动运行纯 ERP 模式"
            "（参考 docs/amap-onboarding-guide.md）"
        ),
    }
