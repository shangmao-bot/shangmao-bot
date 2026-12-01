"""受控实例目录的令牌缓存（只存脱敏账号提示与有时效令牌，严禁写入密码）。"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

_FORBIDDEN_KEY_RE = re.compile(r"(password|passwd|pwd)", re.IGNORECASE)
_SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")


def _contains_forbidden_key(value: Any) -> str | None:
    if isinstance(value, dict):
        for k, v in value.items():
            if _FORBIDDEN_KEY_RE.search(str(k)):
                return str(k)
            found = _contains_forbidden_key(v)
            if found is not None:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _contains_forbidden_key(item)
            if found is not None:
                return found
    return None


class TokenRecord(BaseModel):
    """落盘至受控实例目录的令牌记录。"""

    model_config = ConfigDict(extra="forbid")

    connector_id: str
    account_hint: str = Field(min_length=1)
    access_token: str = Field(min_length=8)
    issued_at: str
    expires_at: str
    scopes: list[str] = Field(default_factory=lambda: ["readonly"])
    extra: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_record(self) -> TokenRecord:
        if not _SAFE_ID_RE.fullmatch(self.connector_id):
            raise ValueError(f"非法的 connector_id: {self.connector_id}")
        bad_key = _contains_forbidden_key(self.extra)
        if bad_key is not None:
            raise ValueError(f"TokenStore 严禁写入密码类字段: {bad_key}")
        # 校验 ISO8601 时间戳可解析
        datetime.fromisoformat(self.issued_at)
        datetime.fromisoformat(self.expires_at)
        return self

    def is_expired(self, *, now: datetime | None = None) -> bool:
        current = now or datetime.now(timezone.utc)
        exp = datetime.fromisoformat(self.expires_at)
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        return current >= exp

    def remaining_seconds(self, *, now: datetime | None = None) -> int:
        current = now or datetime.now(timezone.utc)
        exp = datetime.fromisoformat(self.expires_at)
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        return max(0, int((exp - current).total_seconds()))


class TokenStore:
    """实例级受控令牌存储（默认 <instance>/token_cache/<connector_id>.json）。"""

    def __init__(self, instance_dir: Path, subdir: str = "token_cache") -> None:
        sub = Path(subdir)
        if sub.is_absolute() or ".." in sub.parts or not subdir.strip():
            raise ValueError(f"令牌子目录必须是安全的相对路径: {subdir}")
        if sub.parts[0] != "token_cache":
            raise ValueError(f"令牌子目录必须位于 token_cache 下: {subdir}")
        self.instance_dir = instance_dir.resolve()
        self.base_dir = (self.instance_dir / sub).resolve()
        if not self.base_dir.is_relative_to(self.instance_dir):
            raise ValueError("令牌目录越界")

    def path_for(self, connector_id: str) -> Path:
        if not _SAFE_ID_RE.fullmatch(connector_id):
            raise ValueError(f"非法的 connector_id: {connector_id}")
        return self.base_dir / f"{connector_id}.json"

    def save(self, record: TokenRecord) -> Path:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.base_dir, 0o700)
        target = self.path_for(record.connector_id)
        payload = json.dumps(record.model_dump(), ensure_ascii=False, indent=2) + "\n"
        target.write_text(payload, encoding="utf-8")
        os.chmod(target, 0o600)
        return target

    def load(self, connector_id: str) -> TokenRecord | None:
        target = self.path_for(connector_id)
        if not target.is_file():
            return None
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("令牌文件格式有误")
        bad_key = _contains_forbidden_key(raw)
        if bad_key is not None:
            raise ValueError(f"令牌文件含禁止字段: {bad_key}")
        return TokenRecord.model_validate(raw)

    def status(self, connector_id: str, *, now: datetime | None = None) -> dict[str, Any]:
        """返回脱敏后的令牌状态（绝不返回 access_token 明文）。"""
        rec = self.load(connector_id)
        if rec is None:
            return {
                "connector_id": connector_id,
                "present": False,
                "valid": False,
                "expired": False,
                "remaining_seconds": 0,
                "account_hint": None,
                "expires_at": None,
            }
        expired = rec.is_expired(now=now)
        return {
            "connector_id": connector_id,
            "present": True,
            "valid": not expired,
            "expired": expired,
            "remaining_seconds": rec.remaining_seconds(now=now),
            "account_hint": rec.account_hint,
            "expires_at": rec.expires_at,
        }

    def clear(self, connector_id: str) -> bool:
        target = self.path_for(connector_id)
        if target.is_file():
            target.unlink()
            return True
        return False
