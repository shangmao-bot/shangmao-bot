"""个人只读 API Token 生命周期与 WorkBuddy/MCP 配置片段生成（V21-WO-10）。

安全红线：
1. 生成 256-bit 随机令牌（smb_pat_ 前缀），数据库只保存 SHA-256 摘要，绝不落明文；
2. 所有个人令牌强制绑定单个活跃员工 `(tenant_id, user_pk, role)` 且强制 `readonly` 作用域；
3. 令牌吊销、过期或员工账号停用/离职后，下一次调用即刻失效；
4. 提供的配置片段默认仅使用只读 MCP 入口，严禁暴露数据库超级密码。
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text

from shangmao.auth.sessions import AuthenticatedSession, generate_token, hash_token
from shangmao.db.engine import app_engine
from shangmao.db.session import system_session

API_TOKEN_PREFIX = "smb_pat_"
DEFAULT_API_TOKEN_TTL_DAYS = 90
MIN_API_TOKEN_TTL_DAYS = 1
MAX_API_TOKEN_TTL_DAYS = 365


@dataclass(frozen=True)
class ApiTokenMeta:
    """只读 API Token 非敏感元数据（供个人面板与管理员审计列表展示）。"""

    token_id: int
    user_pk: int
    username: str
    display_name: str
    role: str
    user_is_active: bool
    token_prefix: str
    label: str
    scopes: tuple[str, ...]
    created_by: str
    created_at: datetime | None
    expires_at: datetime | None
    last_used_at: datetime | None
    last_used_ip: str
    revoked_at: datetime | None
    revoked_reason: str

    @property
    def status(self) -> str:
        if self.revoked_at is not None:
            return "revoked"
        if not self.user_is_active:
            return "user_disabled"
        if self.expires_at is not None and self.expires_at <= datetime.now(self.expires_at.tzinfo):
            return "expired"
        return "active"

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "token_id": self.token_id,
            "user_pk": self.user_pk,
            "username": self.username,
            "display_name": self.display_name,
            "role": self.role,
            "user_is_active": self.user_is_active,
            "token_prefix": self.token_prefix,
            "label": self.label,
            "scopes": list(self.scopes),
            "status": self.status,
            "created_by": self.created_by,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "last_used_at": self.last_used_at.isoformat() if self.last_used_at else None,
            "last_used_ip": self.last_used_ip,
            "revoked_at": self.revoked_at.isoformat() if self.revoked_at else None,
            "revoked_reason": self.revoked_reason,
        }


def create_personal_api_token(
    *,
    tenant_id: str,
    user_pk: int,
    label: str = "WorkBuddy 只读密钥",
    ttl_days: int = DEFAULT_API_TOKEN_TTL_DAYS,
    created_by: str = "",
    engine: Engine | None = None,
) -> tuple[int, str, str]:
    """签发个人只读 API Token，返回 (token_id, raw_token, token_prefix)。"""
    clamped_days = max(MIN_API_TOKEN_TTL_DAYS, min(MAX_API_TOKEN_TTL_DAYS, int(ttl_days)))
    ttl_seconds = clamped_days * 86400
    clean_label = (label or "WorkBuddy 只读密钥").strip()[:80] or "WorkBuddy 只读密钥"
    raw_token, token_digest = generate_token(prefix=API_TOKEN_PREFIX)
    prefix = raw_token[:14]

    eng = engine if engine is not None else app_engine()
    with system_session(engine=eng) as session:
        tid = session.execute(
            text(
                "SELECT fn_auth_create_api_token("
                "  :tenant, :upk, :thash, :prefix, :lbl, :ttl, :creator"
                ")"
            ),
            {
                "tenant": tenant_id,
                "upk": user_pk,
                "thash": token_digest,
                "prefix": prefix,
                "lbl": clean_label,
                "ttl": ttl_seconds,
                "creator": (created_by or "")[:80],
            },
        ).scalar_one()
    return int(tid), raw_token, prefix


def lookup_api_token(
    raw_token: str,
    *,
    touch: bool = True,
    client_ip: str = "",
    engine: Engine | None = None,
) -> AuthenticatedSession | None:
    """经由 fn_auth_lookup_api_token 核验个人只读 API Token；失效/吊销/停用一律返回 None。"""
    cleaned = (raw_token or "").strip()
    if len(cleaned) < 20 or len(cleaned) > 256:
        return None
    digest = hash_token(cleaned)
    eng = engine if engine is not None else app_engine()
    with system_session(engine=eng) as session:
        row = (
            session.execute(
                text(
                    "SELECT token_id, user_pk, tenant_id, username, display_name,"
                    "       role, sales_rep_id, label, scopes, expires_at,"
                    "       must_change_password"
                    " FROM fn_auth_lookup_api_token(:thash, :touch, :ip)"
                ),
                {"thash": digest, "touch": touch, "ip": (client_ip or "")[:64]},
            )
            .mappings()
            .first()
        )
    if row is None:
        return None
    scopes = tuple(str(s) for s in (row["scopes"] or ()))
    if scopes != ("readonly",):
        return None
    return AuthenticatedSession(
        session_id=int(row["token_id"]),
        user_pk=int(row["user_pk"]),
        tenant_id=str(row["tenant_id"]),
        username=str(row["username"]),
        display_name=str(row["display_name"]),
        role=str(row["role"]),
        sales_rep_id=str(row["sales_rep_id"]) if row["sales_rep_id"] else None,
        kind="api_token",
        read_only=True,
        must_change_password=bool(row["must_change_password"]),
    )


def list_api_tokens(
    *,
    tenant_id: str,
    user_pk: int | None = None,
    engine: Engine | None = None,
) -> list[ApiTokenMeta]:
    """列出指定租户（或单名员工）的只读 API Token 元数据。"""
    eng = engine if engine is not None else app_engine()
    with system_session(engine=eng) as session:
        rows = (
            session.execute(
                text(
                    "SELECT token_id, user_pk, username, display_name, role, user_is_active,"
                    "       token_prefix, label, scopes, created_by, created_at, expires_at,"
                    "       last_used_at, last_used_ip, revoked_at, revoked_reason"
                    " FROM fn_auth_list_api_tokens(:tenant, :upk)"
                ),
                {"tenant": tenant_id, "upk": user_pk},
            )
            .mappings()
            .all()
        )
    return [
        ApiTokenMeta(
            token_id=int(r["token_id"]),
            user_pk=int(r["user_pk"]),
            username=str(r["username"]),
            display_name=str(r["display_name"]),
            role=str(r["role"]),
            user_is_active=bool(r["user_is_active"]),
            token_prefix=str(r["token_prefix"] or ""),
            label=str(r["label"]),
            scopes=tuple(str(s) for s in (r["scopes"] or ())),
            created_by=str(r["created_by"] or ""),
            created_at=r["created_at"],
            expires_at=r["expires_at"],
            last_used_at=r["last_used_at"],
            last_used_ip=str(r["last_used_ip"] or ""),
            revoked_at=r["revoked_at"],
            revoked_reason=str(r["revoked_reason"] or ""),
        )
        for r in rows
    ]


def revoke_api_token(
    *,
    tenant_id: str,
    token_id: int,
    user_pk: int | None = None,
    reason: str = "revoked",
    engine: Engine | None = None,
) -> int:
    """按 token_id 吊销只读 API Token（user_pk 非空时仅允许吊销本人令牌）。"""
    eng = engine if engine is not None else app_engine()
    with system_session(engine=eng) as session:
        cnt = session.execute(
            text("SELECT fn_auth_revoke_api_token(:tenant, :tid, :upk, :reason)"),
            {
                "tenant": tenant_id,
                "tid": int(token_id),
                "upk": user_pk,
                "reason": (reason or "revoked")[:80],
            },
        ).scalar_one()
    return int(cnt or 0)


def revoke_user_api_tokens(
    user_pk: int,
    *,
    reason: str = "user_revoked",
    engine: Engine | None = None,
) -> int:
    """批量吊销指定员工的全部活跃只读 API Token。"""
    eng = engine if engine is not None else app_engine()
    with system_session(engine=eng) as session:
        cnt = session.execute(
            text("SELECT fn_auth_revoke_user_api_tokens(:upk, :reason)"),
            {"upk": int(user_pk), "reason": (reason or "user_revoked")[:80]},
        ).scalar_one()
    return int(cnt or 0)


def _default_repo_dir() -> Path | None:
    candidate = Path(__file__).resolve().parents[3]
    if (candidate / "pyproject.toml").is_file() and (candidate / "src" / "shangmao").is_dir():
        return candidate
    return None


def build_workbuddy_mcp_snippets(
    *,
    token_placeholder: str = "<在此粘贴你的只读密钥>",
    http_base_url: str = "http://127.0.0.1:8100",
    repo_dir: Path | None = None,
    instance_dir: Path | None = None,
    uv_bin: str | None = None,
    include_local_paths: bool = False,
) -> dict[str, str]:
    """生成可直接粘贴进 WorkBuddy / Claude Desktop / Cursor 的标准 MCP 配置片段。

    安全与可用性约束：
    - 绝不写入任何数据库密码或连接串（运行时由 `smb mcp-serve` 自动加载 runtime.env）；
    - 使用 `uv run --directory <项目路径> smb mcp-serve --transport stdio`，
      避免 `.venv/bin/smb` 不在全局 PATH 报错；
    - 仅 `include_local_paths=True`（boss/admin）时填入真实路径，防向普通成员暴露主机名。
    """
    clean_base = (http_base_url or "http://127.0.0.1:8100").rstrip("/")
    mcp_endpoint = clean_base if clean_base.endswith("/mcp") else f"{clean_base}/mcp"

    resolved_uv = (uv_bin or shutil.which("uv") or "uv").strip()
    env_map: dict[str, str] = {"SMB_API_TOKEN": token_placeholder}
    if include_local_paths:
        effective_repo = repo_dir if repo_dir is not None else _default_repo_dir()
        repo_arg = (
            str(effective_repo.resolve())
            if effective_repo is not None
            else "<你的啄客AI项目路径>"
        )
        if instance_dir is not None:
            env_map["SHANGMAO_HOME"] = str(instance_dir.expanduser().resolve())
    else:
        repo_arg = "<你的啄客AI项目路径>"

    stdio_cfg = {
        "mcpServers": {
            "shangmao-bot": {
                "command": resolved_uv if include_local_paths else "uv",
                "args": [
                    "run",
                    "--directory",
                    repo_arg,
                    "smb",
                    "mcp-serve",
                    "--transport",
                    "stdio",
                ],
                "env": env_map,
            }
        }
    }
    http_cfg = {
        "mcpServers": {
            "shangmao-bot": {
                "url": mcp_endpoint,
                "headers": {"Authorization": f"Bearer {token_placeholder}"},
            }
        }
    }
    return {
        "stdio_json": json.dumps(stdio_cfg, ensure_ascii=False, indent=2),
        "streamable_http_json": json.dumps(http_cfg, ensure_ascii=False, indent=2),
        "mcp_http_url": mcp_endpoint,
    }


__all__ = [
    "API_TOKEN_PREFIX",
    "DEFAULT_API_TOKEN_TTL_DAYS",
    "MAX_API_TOKEN_TTL_DAYS",
    "MIN_API_TOKEN_TTL_DAYS",
    "ApiTokenMeta",
    "build_workbuddy_mcp_snippets",
    "create_personal_api_token",
    "list_api_tokens",
    "lookup_api_token",
    "revoke_api_token",
    "revoke_user_api_tokens",
]
