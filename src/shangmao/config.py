"""应用配置。

只读环境变量（前缀 SMB_），刻意不配置 env_file：本项目的红线是不读、不提交任何 .env。
默认值指向本机开发容器，不是任何生产凭据；生产环境必须用环境变量覆盖。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["local", "test", "prod"]


def template_dir() -> Path:
    bundled = Path(__file__).resolve().parent / "templates"
    return bundled if bundled.is_dir() else Path(__file__).resolve().parents[2] / "configs"


def config_directory(explicit: Path | None = None) -> Path:
    if explicit:
        return explicit.expanduser().resolve()
    if location := os.getenv("SHANGMAO_HOME"):
        return Path(location).expanduser().resolve()
    for folder in (Path.cwd() / "shangmao-instance", Path.home() / ".shangmao"):
        if folder.is_dir():
            return folder
    return template_dir()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SMB_", extra="ignore")

    environment: Environment = "local"

    db_host: str = "127.0.0.1"
    db_port: int = 5433
    db_name: str = "shangmao"

    # 应用连接：smb_app，受行级安全约束。
    database_url: str = "postgresql+psycopg://smb_app:smb_app_local_dev@127.0.0.1:5433/shangmao"
    # 迁移、对账修复、测试造数：表所有者，不受行级安全约束。请求路径禁止使用。
    migration_database_url: str = (
        "postgresql+psycopg://postgres:shangmao_local_dev@127.0.0.1:5433/shangmao"
    )

    configs_dir: Path = Field(default_factory=config_directory)

    # 大模型：国内合规、OpenAI 兼容、可切换。密钥只从环境变量来，代码里不出现。
    llm_base_url: str = ""
    llm_api_key_env: str = "SMB_LLM_API_KEY"
    llm_model: str = ""

    # 鉴权明细短链的签名密钥：环境变量名，不存值。
    link_secret_env: str = "SMB_LINK_SECRET"
    link_ttl_seconds: int = 900

    # AGPL-3.0 第 13 条：工作台页脚展示的对应源代码地址，可通过 SMB_SOURCE_URL 覆盖。
    source_url: str = "https://github.com/shangmao-bot/shangmao-bot"

    @model_validator(mode="after")
    def _resolve_database_urls(self) -> Settings:
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]{0,62}", self.db_name):
            raise ValueError(f"非法的 SMB_DB_NAME 数据库名: {self.db_name!r}")
        raw_db_port = (os.environ.get("SMB_DB_PORT") or "").strip()
        raw_pg_port = (os.environ.get("SMB_PG_PORT") or "").strip()
        if (
            raw_db_port
            and raw_pg_port
            and raw_db_port != raw_pg_port
            and str(self.db_port) == raw_db_port
        ):
            raise ValueError(
                f"检测到 SMB_DB_PORT={raw_db_port} 与 SMB_PG_PORT={raw_pg_port} 不一致，"
                "请统一仅使用 SMB_PG_PORT 以避免连错数据库。"
            )
        host = (
            self.db_host
            if "db_host" in self.model_fields_set
            else (os.environ.get("SMB_PG_HOST") or self.db_host)
        )
        port = (
            self.db_port
            if "db_port" in self.model_fields_set
            else int(raw_pg_port or self.db_port)
        )
        app_pw = os.environ.get("SMB_PG_APP_PASSWORD") or "smb_app_local_dev"
        super_pw = os.environ.get("SMB_PG_SUPER_PASSWORD") or "shangmao_local_dev"
        app_pw_q = quote(app_pw, safe="")
        super_pw_q = quote(super_pw, safe="")
        if "SMB_DATABASE_URL" not in os.environ and "database_url" not in self.model_fields_set:
            self.database_url = (
                f"postgresql+psycopg://smb_app:{app_pw_q}@{host}:{port}/{self.db_name}"
            )
        if (
            "SMB_MIGRATION_DATABASE_URL" not in os.environ
            and "migration_database_url" not in self.model_fields_set
        ):
            self.migration_database_url = (
                f"postgresql+psycopg://postgres:{super_pw_q}@{host}:{port}/{self.db_name}"
            )
        if self.environment == "prod":
            from shangmao.security.startup_guard import validate_database_passwords

            pw_errors = validate_database_passwords(self)
            if pw_errors:
                raise ValueError("\n".join(pw_errors))
        return self
