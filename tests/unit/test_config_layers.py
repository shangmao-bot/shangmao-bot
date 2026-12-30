from pathlib import Path

import pytest

from shangmao.config import Settings, config_directory, template_dir
from shangmao.instance import init_instance


def test_instance_priority_and_upgrade(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("SHANGMAO_HOME", raising=False)
    assert config_directory() == template_dir()
    project = Path.cwd() / "shangmao-instance"
    init_instance(project)
    assert config_directory() == project
    tenant = tmp_path / "company"
    monkeypatch.setenv("SHANGMAO_HOME", str(tenant))
    assert config_directory() == tenant
    assert config_directory(project) == project
    init_instance(tenant)
    custom = tenant / "erp_mapping.yaml"
    custom.write_text("独立字段")
    page = tenant / "pages/inventory.yaml"
    page.write_text("独立页面")
    init_instance(tenant)
    assert custom.read_text() == "独立字段"
    assert page.read_text() == "独立页面"
    assert (tenant / "manifest.json").is_file()


def test_settings_db_name_and_url_precedence(monkeypatch) -> None:
    monkeypatch.delenv("SMB_PG_PORT", raising=False)
    monkeypatch.delenv("SMB_DATABASE_URL", raising=False)
    monkeypatch.delenv("SMB_MIGRATION_DATABASE_URL", raising=False)
    monkeypatch.setenv("SMB_DB_HOST", "127.0.0.1")
    monkeypatch.setenv("SMB_DB_PORT", "5434")
    monkeypatch.setenv("SMB_DB_NAME", "shangmao_wo37_isolated")

    cfg = Settings()
    assert cfg.database_url == (
        "postgresql+psycopg://smb_app:smb_app_local_dev@127.0.0.1:5434/shangmao_wo37_isolated"
    )
    assert cfg.migration_database_url == (
        "postgresql+psycopg://postgres:shangmao_local_dev@127.0.0.1:5434/shangmao_wo37_isolated"
    )

    # 显式 SMB_DATABASE_URL / SMB_MIGRATION_DATABASE_URL 优先级更高
    monkeypatch.setenv(
        "SMB_DATABASE_URL",
        "postgresql+psycopg://smb_app:custom@127.0.0.1:5439/override_db",
    )
    monkeypatch.setenv(
        "SMB_MIGRATION_DATABASE_URL",
        "postgresql+psycopg://postgres:custom@127.0.0.1:5439/override_db",
    )
    cfg_override = Settings()
    assert cfg_override.database_url.endswith("/override_db")
    assert cfg_override.migration_database_url.endswith("/override_db")

    monkeypatch.delenv("SMB_DATABASE_URL", raising=False)
    monkeypatch.delenv("SMB_MIGRATION_DATABASE_URL", raising=False)
    monkeypatch.setenv("SMB_DB_NAME", "bad;db")
    with pytest.raises(ValueError, match="SMB_DB_NAME"):
        Settings()
