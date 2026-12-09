"""Shared ERP fetcher utilities: HTTP retry, number cleaning, date chunking, and warnings.

All ERP fetchers under `fetchers/` share this pure-stdlib layer so transient HTTP 429/5xx
storms, connection drops, formatted/unit-suffixed numeric strings, multi-day date windows,
pagination loop detection, and module-level graceful degradation behave uniformly.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import ssl
import time
from datetime import datetime, timedelta
from http.client import HTTPException
from typing import Any, Callable, Iterable
from urllib import error, request

from readonly_guard import redact_secrets

RETRYABLE_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})
DEFAULT_MAX_PAGES = 500

_LEADING_NUM_RE = re.compile(r"^([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)")


def atomic_write_text(path: Any, content: str, *, encoding: str = "utf-8") -> None:
    """Write text atomically via a temporary sibling file and os.replace."""
    import os
    from pathlib import Path

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(content, encoding=encoding)
        os.replace(tmp, target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def atomic_write_csv(
    path: Any,
    fieldnames: list[str],
    rows: list[dict[str, Any]],
    *,
    encoding: str = "utf-8-sig",
) -> None:
    """Write CSV rows atomically via a temporary sibling file and os.replace."""
    import csv
    import os
    from pathlib import Path

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding=encoding, newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            for row in rows:
                writer.writerow({col: row.get(col, "") for col in fieldnames})
        os.replace(tmp, target)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _parse_retry_after(headers: Any) -> float | None:
    if not headers:
        return None
    raw = headers.get("Retry-After") if hasattr(headers, "get") else None
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        secs = float(text)
    except ValueError:
        return None
    if not math.isfinite(secs):
        return None
    return min(30.0, max(1.0, secs))


def _read_resp_bytes(resp: Any, max_read_bytes: int | None) -> bytes:
    if max_read_bytes is None:
        return bytes(resp.read())
    return bytes(resp.read(int(max_read_bytes)))


def urlopen_with_retry(
    req: request.Request,
    *,
    timeout: float = 45.0,
    context: ssl.SSLContext | None = None,
    opener: Any = None,
    max_retries: int = 3,
    base_backoff: float = 1.5,
    max_backoff: float = 25.0,
    max_read_bytes: int | None = None,
    retryable_statuses: Iterable[int] = RETRYABLE_HTTP_STATUSES,
    raise_for_http_error: bool = False,
    sleep_fn: Callable[[float], Any] | None = None,
    on_retry: Callable[[int, int, str, float], Any] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Open an HTTP request with exponential backoff on 429/5xx and transient network errors."""
    retry_codes = frozenset(int(c) for c in retryable_statuses)
    attempts = max(1, int(max_retries) + 1)
    sleeper = sleep_fn if sleep_fn is not None else time.sleep
    last_err: Exception | None = None

    for attempt in range(1, attempts + 1):
        retry_after: float | None = None
        try:
            if opener is not None:
                cm = opener.open(req, timeout=timeout)
            else:
                cm = request.urlopen(req, timeout=timeout, context=context)
            with cm as resp:
                status = int(resp.getcode() or 200)
                raw_hdrs = dict(getattr(resp, "headers", {}) or {})
                headers = {str(k): str(v) for k, v in raw_hdrs.items()}
                body = _read_resp_bytes(resp, max_read_bytes)
                retry_after = _parse_retry_after(getattr(resp, "headers", None))
        except error.HTTPError as exc:
            status = int(exc.code)
            headers = {str(k): str(v) for k, v in dict(getattr(exc, "headers", {}) or {}).items()}
            retry_after = _parse_retry_after(getattr(exc, "headers", None))
            body = _read_resp_bytes(exc, max_read_bytes) if hasattr(exc, "read") else b""
            if status in retry_codes and attempt < attempts:
                delay = (
                    retry_after
                    if retry_after is not None
                    else min(float(max_backoff), float(base_backoff) * (2 ** (attempt - 1)))
                )
                if on_retry is not None:
                    on_retry(attempt, attempts - 1, f"HTTP {status}", delay)
                sleeper(delay)
                continue
            if raise_for_http_error:
                raise
            return status, headers, body
        except (error.URLError, TimeoutError, HTTPException, OSError) as exc:
            last_err = exc
            if attempt < attempts:
                delay = min(float(max_backoff), float(base_backoff) * (2 ** (attempt - 1)))
                if on_retry is not None:
                    on_retry(attempt, attempts - 1, type(exc).__name__, delay)
                sleeper(delay)
                continue
            raise

        if status in retry_codes and attempt < attempts:
            delay = (
                retry_after
                if retry_after is not None
                else min(float(max_backoff), float(base_backoff) * (2 ** (attempt - 1)))
            )
            if on_retry is not None:
                on_retry(attempt, attempts - 1, f"HTTP {status}", delay)
            sleeper(delay)
            continue
        return status, headers, body

    raise RuntimeError(f"HTTP 请求重试耗尽: {last_err}")


def clean_erp_number(val: Any, *, default: float | None = 0.0) -> float | None:
    """Clean formatted ERP numbers (commas, currency marks, %, trailing Chinese units).

    Preserves `default` (including `None`) on blank inputs so callers enforcing `NULL ≠ 0`
    never silently turn missing values into 0.
    """
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        fval = float(val)
        return fval if math.isfinite(fval) else default
    raw_text = str(val).strip()
    if "%" in raw_text:
        return default
    if (raw_text.startswith("(") and raw_text.endswith(")")) or (
        raw_text.startswith("（") and raw_text.endswith("）")
    ):
        raw_text = f"-{raw_text[1:-1].strip()}"
    text = (
        raw_text.replace(",", "")
        .replace("¥", "")
        .replace("￥", "")
        .replace("$", "")
        .strip()
    )
    if not text:
        return default
    match = _LEADING_NUM_RE.match(text)
    if not match:
        return default
    try:
        parsed = float(match.group(1))
    except ValueError:
        return default
    return parsed if math.isfinite(parsed) else default


def iter_date_chunks(
    start_date: str,
    end_date: str,
    *,
    chunk_days: int = 7,
) -> list[tuple[str, str]]:
    """Split YYYY-MM-DD bounds into inclusive <=chunk_days intervals safely."""
    try:
        d_start = datetime.strptime(start_date[:10], "%Y-%m-%d").date()
        d_end = datetime.strptime(end_date[:10], "%Y-%m-%d").date()
    except ValueError:
        return [(start_date, end_date)]
    if d_end < d_start or (d_end - d_start).days + 1 <= max(1, int(chunk_days)):
        return [(d_start.isoformat(), d_end.isoformat())]
    chunks: list[tuple[str, str]] = []
    cur = d_start
    step = max(1, int(chunk_days))
    while cur <= d_end:
        seg_end = min(d_end, cur + timedelta(days=step - 1))
        chunks.append((cur.isoformat(), seg_end.isoformat()))
        cur = seg_end + timedelta(days=1)
    return chunks


def page_fingerprint_sha256(records: Any) -> str:
    """Compute a deterministic full-page SHA-256 digest for pagination loop detection."""
    payload = json.dumps(records, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def record_module_warning(
    warnings_list: list[str],
    code: str,
    message: str,
    *,
    exc: Exception | None = None,
    secrets: Iterable[str] = (),
) -> str:
    """Append a redacted, bounded module warning string and return it."""
    suffix = ""
    if exc is not None:
        safe_exc = redact_secrets(f"{type(exc).__name__}: {exc}", secrets)
        suffix = f"（{safe_exc[:120]}）"
    entry = redact_secrets(f"{code}: {message}{suffix}", secrets)[:200]
    warnings_list.append(entry)
    return entry
