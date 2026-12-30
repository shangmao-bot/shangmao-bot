"""Plan A + Claude 审计合并修复单元测试。"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

from shangmao.auth.api_tokens import build_workbuddy_mcp_snippets
from shangmao.config import Settings
from shangmao.im.webhooks import GroupBriefContent, render_webhook_payload
from shangmao.instance_env import (
    RuntimeEnvError,
    generate_url_safe_secret,
    load_instance_runtime_env,
    setup_instance_security,
    write_runtime_env_atomic,
)
from shangmao.scheduler.runtime import parse_hhmm
from shangmao.security.signed_link import LinkSecretNotConfiguredError, sign_detail_link
from shangmao.updater.app_updater import (
    apply_app_update,
    backup_database_with_pg_dump,
    verify_releases_manifest,
)
from shangmao.updater.http_fetch import (
    RemoteFetchError,
    UnsafeSourceUrlError,
    _assert_global_dns,
    safe_https_fetch_bytes,
    validate_https_source_url,
)
from shangmao.updater.trust import (
    SignatureVerificationError,
    canonical_json_bytes,
    generate_ed25519_keypair,
    sha256_hex,
    sign_ed25519,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.unit


def test_instance_env_loader_security_and_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inst = tmp_path / "inst"
    inst.mkdir(mode=0o700)
    env_file = inst / "runtime.env"

    # 1) 正常原子写 0600 + 白名单加载 + 真实环境变量优先 + 忽略高危键
    write_runtime_env_atomic(
        env_file,
        {
            "SMB_PG_PORT": "5444",
            "SMB_LINK_SECRET": generate_url_safe_secret(32),
            "SMB_COMPOSE_PROJECT": "dealer_unit_test",
        },
    )
    if os.name != "nt":
        assert stat.S_IMODE(env_file.stat().st_mode) == 0o600

    # 手工追加高危键以验证会被忽略
    raw_txt = env_file.read_text(encoding="utf-8")
    raw_txt += "SMB_DATABASE_URL=postgresql://evil@127.0.0.1/x\n"
    raw_txt += "SMB_DEMO_MODE=1\n"
    raw_txt += "SMB_API_TOKEN=smb_pat_should_not_load\n"
    raw_txt += "UNKNOWN_KEY=foo\n"
    env_file.write_text(raw_txt, encoding="utf-8")
    if os.name != "nt":
        os.chmod(env_file, 0o600)

    target_env: dict[str, str] = {"SMB_PG_PORT": "5499"}
    res = load_instance_runtime_env(inst, environ=target_env)
    assert res.path == env_file.resolve()
    assert target_env["SMB_PG_PORT"] == "5499"  # 进程真实环境变量优先
    assert "SMB_PG_PORT" in res.skipped_existing_keys
    assert "SMB_LINK_SECRET" in res.loaded_keys
    assert "SMB_COMPOSE_PROJECT" in res.loaded_keys
    assert "SMB_DATABASE_URL" not in target_env
    assert "SMB_DEMO_MODE" not in target_env
    assert "SMB_API_TOKEN" not in target_env
    assert "UNKNOWN_KEY" not in target_env
    assert "SMB_DATABASE_URL" in res.ignored_keys

    # 2) 权限为 0644 必须拒绝（POSIX）
    if os.name != "nt":
        os.chmod(env_file, 0o644)
        with pytest.raises(RuntimeEnvError, match="权限过宽"):
            load_instance_runtime_env(inst, environ={})
        os.chmod(env_file, 0o600)

    # 3) 符号链接必须拒绝
    sym_inst = tmp_path / "sym_inst"
    sym_inst.mkdir(mode=0o700)
    (sym_inst / "runtime.env").symlink_to(env_file)
    with pytest.raises(RuntimeEnvError, match="符号链接"):
        load_instance_runtime_env(sym_inst, environ={})

    # 4) 含引号或控制字符的值必须拒绝
    bad_q = tmp_path / "bad_q"
    bad_q.mkdir(mode=0o700)
    bad_file = bad_q / "runtime.env"
    bad_file.write_text('SMB_PG_PORT="5433"\n', encoding="utf-8")
    if os.name != "nt":
        os.chmod(bad_file, 0o600)
    with pytest.raises(RuntimeEnvError, match="引号"):
        load_instance_runtime_env(bad_q, environ={})

    # 5) SMB_DB_PORT 与 SMB_PG_PORT 冲突必须拒绝
    bad_port = tmp_path / "bad_port"
    bad_port.mkdir(mode=0o700)
    bp_file = bad_port / "runtime.env"
    bp_file.write_text("SMB_DB_PORT=5438\nSMB_PG_PORT=5439\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(bp_file, 0o600)
    with pytest.raises(RuntimeEnvError, match="冲突"):
        load_instance_runtime_env(bad_port, environ={})

    # 6) 绝不自动读取 cwd/shangmao-instance/runtime.env
    evil_cwd = tmp_path / "untrusted_cwd"
    (evil_cwd / "shangmao-instance").mkdir(parents=True)
    evil_env = evil_cwd / "shangmao-instance" / "runtime.env"
    evil_env.write_text("SMB_PG_PORT=6666\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(evil_env, 0o600)
    monkeypatch.chdir(evil_cwd)
    monkeypatch.setenv("SHANGMAO_HOME", str(tmp_path / "empty_trusted_home"))
    safe_env: dict[str, str] = {}
    res_untrusted = load_instance_runtime_env(None, environ=safe_env)
    assert res_untrusted.path is None
    assert "SMB_PG_PORT" not in safe_env


def test_signed_link_secret_missing_raises_dedicated_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SMB_LINK_SECRET", raising=False)
    with pytest.raises(LinkSecretNotConfiguredError):
        sign_detail_link("/d", "sales_order:S-1")

    monkeypatch.setenv("SMB_LINK_SECRET", "too-short")
    with pytest.raises(LinkSecretNotConfiguredError):
        sign_detail_link("/d", "sales_order:S-1")


def test_config_port_conflict_and_password_url_encoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SMB_DATABASE_URL", raising=False)
    monkeypatch.delenv("SMB_MIGRATION_DATABASE_URL", raising=False)
    monkeypatch.setenv("SMB_DB_PORT", "5438")
    monkeypatch.setenv("SMB_PG_PORT", "5439")
    with pytest.raises(ValueError, match="不一致"):
        Settings()

    monkeypatch.delenv("SMB_DB_PORT", raising=False)
    monkeypatch.setenv("SMB_PG_PORT", "5439")
    monkeypatch.setenv("SMB_PG_APP_PASSWORD", "p@ss:w0rd/100%safe")
    s = Settings()
    assert ":5439/" in s.database_url
    assert "p%40ss%3Aw0rd%2F100%25safe" in s.database_url


def test_http_fetch_fakeip_and_proxy_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    # 本用例使用 MockTransport 校验代理重定向与 SSRF 策略，不受外层沙箱 SMB_ZERO_EGRESS 干扰
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)
    # 1) 非 443 端口一律拒绝
    with pytest.raises(UnsafeSourceUrlError, match="443"):
        validate_https_source_url("https://github.com:8443/shangmao-bot/shangmao-bot")

    # 2) 官方白名单域名 + 198.18.0.133（Clash/Surge Fake-IP）放行
    def _dns_fakeip(_h: str, _p: int, **_kw: Any) -> list[tuple[Any, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.133", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", _dns_fakeip)
    _assert_global_dns("github.com", 443)
    _assert_global_dns("objects.githubusercontent.com", 443)

    # 3) 非官方域名 + 198.18.0.133 依然严格拒绝
    with pytest.raises(RemoteFetchError, match="SSRF"):
        _assert_global_dns("custom-evil.example.com", 443)

    # 4) 官方白名单域名解析到私网/回环/云元数据/CGNAT 依然严格拒绝
    bad_ips = (
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
    )
    for bad_ip in bad_ips:
        def _dns_bad(_h: str, _p: int, _ip: str = bad_ip, **_kw: Any) -> list[tuple[Any, ...]]:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (_ip, 443))]

        monkeypatch.setattr(socket, "getaddrinfo", _dns_bad)
        with pytest.raises(RemoteFetchError, match="SSRF"):
            _assert_global_dns("github.com", 443)

    # 5) 显式代理禁止重定向到非官方域名
    monkeypatch.setenv("SMB_UPDATE_HTTPS_PROXY", "http://127.0.0.1:7890")
    import httpx

    orig_client_cls = httpx.Client

    class _RedirectClient(orig_client_cls):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(
                        302, headers={"Location": "https://evil.example.com/payload"}
                    )
                )
            )

    monkeypatch.setattr(httpx, "Client", _RedirectClient)
    with pytest.raises(RemoteFetchError, match="禁止重定向到非官方域名"):
        safe_https_fetch_bytes(
            "https://github.com/shangmao-bot/shangmao-bot/releases/latest",
            max_bytes=1024,
        )

    # 6) GitHub Release 302 跳转至 ~950 字符云存储预签名 CDN 地址应放行，超 4096 字符仍拦截
    monkeypatch.setattr(httpx, "Client", orig_client_cls)
    monkeypatch.delenv("SMB_UPDATE_HTTPS_PROXY", raising=False)
    long_sas = "https://release-assets.githubusercontent.com/asset/123?sig=" + ("a" * 900)
    too_long_sas = "https://release-assets.githubusercontent.com/asset/123?sig=" + ("b" * 4100)

    def _cdn_handler(req: httpx.Request) -> httpx.Response:
        if str(req.url).endswith("/releases-manifest.json"):
            return httpx.Response(302, headers={"Location": long_sas})
        if str(req.url).endswith("/too-long.json"):
            return httpx.Response(302, headers={"Location": too_long_sas})
        return httpx.Response(200, content=b'{"ok":true}')

    with orig_client_cls(transport=httpx.MockTransport(_cdn_handler)) as cdn_client:
        body = safe_https_fetch_bytes(
            "https://github.com/shangmao-bot/shangmao-bot/releases/latest/download/releases-manifest.json",
            max_bytes=1024,
            http_client=cdn_client,
        )
        assert body == b'{"ok":true}'
        with pytest.raises(UnsafeSourceUrlError, match="更新源地址过长"):
            safe_https_fetch_bytes(
                "https://github.com/shangmao-bot/shangmao-bot/releases/latest/download/too-long.json",
                max_bytes=1024,
                http_client=cdn_client,
            )


def test_setup_security_idempotent_charset_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SMB_PG_APP_PASSWORD", raising=False)
    monkeypatch.delenv("SMB_PG_SUPER_PASSWORD", raising=False)
    monkeypatch.delenv("SMB_LINK_SECRET", raising=False)
    monkeypatch.delenv("SMB_DATABASE_URL", raising=False)
    monkeypatch.delenv("SMB_MIGRATION_DATABASE_URL", raising=False)

    inst = tmp_path / "sec_inst"
    calls: list[dict[str, Any]] = []

    def _ok_alter(**kw: Any) -> None:
        calls.append(kw)

    res1 = setup_instance_security(
        explicit_config_dir=inst,
        pg_port=5445,
        compose_project="dealer_sec_1",
        alter_db_roles=True,
        role_alter_fn=_ok_alter,
    )
    assert res1.app_password_rotated is True
    assert res1.super_password_rotated is True
    assert res1.link_secret_rotated is True
    assert res1.db_roles_altered is True
    assert len(calls) == 1
    assert all(c in "0123456789abcdef" for c in calls[0]["new_app_pw"])
    assert len(calls[0]["new_app_pw"]) >= 48

    # 幂等重跑：已有强凭据不再轮换也不再次 ALTER ROLE
    res2 = setup_instance_security(
        explicit_config_dir=inst,
        pg_port=5445,
        compose_project="dealer_sec_1",
        alter_db_roles=True,
        role_alter_fn=_ok_alter,
    )
    assert res2.app_password_rotated is False
    assert res2.super_password_rotated is False
    assert res2.link_secret_rotated is False
    assert res2.db_roles_altered is False
    assert res2.app_password_fingerprint == res1.app_password_fingerprint
    assert len(calls) == 1

    # 失败回滚：模拟 ALTER ROLE 抛错，原 runtime.env 保持不变且无残留 .new 文件
    before_bytes = res1.runtime_env_path.read_bytes()

    def _fail_alter(**_kw: Any) -> None:
        raise RuntimeEnvError("模拟数据库改密失败")

    with pytest.raises(RuntimeEnvError, match="模拟数据库改密失败"):
        setup_instance_security(
            explicit_config_dir=inst,
            rotate=True,
            alter_db_roles=True,
            role_alter_fn=_fail_alter,
        )
    assert res1.runtime_env_path.read_bytes() == before_bytes
    assert not list(inst.glob("*.new"))

    # 模拟 os.replace 失败时自动回滚已改的数据库角色口令
    rollback_calls: list[dict[str, Any]] = []

    def _track_alter(**kw: Any) -> None:
        rollback_calls.append(kw)

    def _boom_replace(_src: Any, _dst: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", _boom_replace)
    with pytest.raises(OSError, match="disk full"):
        setup_instance_security(
            explicit_config_dir=inst,
            rotate=True,
            alter_db_roles=True,
            role_alter_fn=_track_alter,
        )
    assert len(rollback_calls) == 2
    assert rollback_calls[1]["new_app_pw"] == rollback_calls[0]["old_app_pw"]
    assert rollback_calls[1]["new_super_pw"] == rollback_calls[0]["old_super_pw"]
    assert res1.runtime_env_path.read_bytes() == before_bytes


def test_backup_file_mode_and_container_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    monkeypatch.setattr(
        shutil, "which", lambda name: "/usr/bin/pg_dump" if name == "pg_dump" else None
    )
    seen_cmds: list[list[str]] = []

    def _runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        seen_cmds.append(cmd)
        if len(seen_cmds) == 1:
            mismatch_err = (
                b"pg_dump: error: server version: 16.4; "
                b"pg_dump version: 14.12 (server version mismatch)"
            )
            return subprocess.CompletedProcess(cmd, 1, b"", mismatch_err)
        return subprocess.CompletedProcess(cmd, 0, b"PGDMP_FALLBACK_OK", b"")

    res = backup_database_with_pg_dump(
        tmp_path / "bkp",
        runner=_runner,
        compose_project="dealer_custom_proj",
    )
    assert res.method == "docker_compose_pg_dump"
    assert len(seen_cmds) == 2
    assert "-p" in seen_cmds[1]
    assert "dealer_custom_proj" in seen_cmds[1]
    assert "-f" in seen_cmds[1]
    if os.name != "nt":
        assert stat.S_IMODE(res.backup_path.stat().st_mode) == 0o600


def test_app_updater_pip_missing_stops_before_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util
    import shutil

    import httpx

    # 本用例使用 MockTransport 校验缺 pip 时停在迁移前，不受外层沙箱 SMB_ZERO_EGRESS 干扰
    monkeypatch.delenv("SMB_ZERO_EGRESS", raising=False)

    priv, pub = generate_ed25519_keypair()
    wheel_bytes = b"PK\x03\x04wheel-missing-pip"
    wheel_url = "https://releases.shangmao-demo.example/shangmao_bot-2.9.0-py3-none-any.whl"
    manifest_url = "https://releases.shangmao-demo.example/releases-manifest.json"
    unsigned = {
        "schema_version": "1.0",
        "generated_at": "2026-12-03T00:00:00Z",
        "key_id": "k-pip",
        "latest": {
            "version": "2.9.0",
            "published_at": "2026-12-03T00:00:00Z",
            "changelog": "test",
            "release_notes_url": "https://github.com/shangmao-bot/shangmao-bot/releases/tag/v2.9.0",
            "wheel_url": wheel_url,
            "mirror_wheel_url": None,
            "wheel_sha256": sha256_hex(wheel_bytes),
            "min_python": "3.11",
            "requires_migration": True,
            "git_tag": "v2.9.0",
        },
    }
    sig = sign_ed25519(canonical_json_bytes(unsigned), priv)
    manifest_bytes = json.dumps({**unsigned, "signature": sig}).encode("utf-8")

    blobs = {manifest_url: manifest_bytes, wheel_url: wheel_bytes}
    client = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=blobs[str(req.url)]))
    )
    called: list[list[str]] = []

    def _ok_backup_runner(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        called.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"PGDMP_OK", b"")

    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: None)
    monkeypatch.setattr(
        shutil, "which", lambda name: "/usr/bin/pg_dump" if name == "pg_dump" else None
    )

    rep = apply_app_update(
        manifest_url=manifest_url,
        backup_dir=tmp_path / "bkp",
        dry_run=False,
        http_client=client,
        extra_pubkeys={"k-pip": pub},
        current_version="1.1.1",
        runner=_ok_backup_runner,
    )
    assert rep.ok is False
    assert rep.status == "failed"
    assert "缺少 pip" in rep.error
    # 仅执行了备份，绝未继续跑 alembic 迁移
    assert len(called) == 1
    assert "pg_dump" in " ".join(called[0])


def test_mcp_snippet_uv_and_no_secrets(tmp_path: Path) -> None:
    inst = tmp_path / "my_inst"
    inst.mkdir()
    boss_snips = build_workbuddy_mcp_snippets(
        token_placeholder="smb_pat_test_placeholder",
        repo_dir=tmp_path / "repo",
        instance_dir=inst,
        uv_bin="/opt/homebrew/bin/uv",
        include_local_paths=True,
    )
    stdio_obj = json.loads(boss_snips["stdio_json"])
    srv = stdio_obj["mcpServers"]["shangmao-bot"]
    assert srv["command"] == "/opt/homebrew/bin/uv"
    assert "--directory" in srv["args"]
    assert str((tmp_path / "repo").resolve()) in srv["args"]
    assert srv["env"]["SHANGMAO_HOME"] == str(inst.resolve())
    assert "PASSWORD" not in boss_snips["stdio_json"]
    assert "smb_app_local_dev" not in boss_snips["stdio_json"]
    assert "postgres:" not in boss_snips["stdio_json"]

    # 非管理员不暴露服务端本地路径
    sales_snips = build_workbuddy_mcp_snippets(
        token_placeholder="smb_pat_sales_placeholder",
        repo_dir=tmp_path / "repo",
        instance_dir=inst,
        include_local_paths=False,
    )
    sales_srv = json.loads(sales_snips["stdio_json"])["mcpServers"]["shangmao-bot"]
    assert sales_srv["command"] == "uv"
    assert "<你的啄客AI项目路径>" in sales_srv["args"]
    assert "SHANGMAO_HOME" not in sales_srv["env"]


def test_scheduler_hhmm_parsing_and_empty_webhook_links() -> None:
    assert parse_hhmm("09:15", default=(8, 30)) == (9, 15)
    assert parse_hhmm("", default=(8, 30)) == (8, 30)
    assert parse_hhmm("25:99", default=(8, 30)) == (8, 30)
    assert parse_hhmm("invalid", default=(20, 30)) == (20, 30)

    brief = GroupBriefContent(
        title="啄客AI 早报",
        report_kind="morning",
        report_date="2026-12-03",
        audience_level="sales_team",
        highlights=("今日单量 10 单",),
        footnote="NULL ≠ 0",
        pc_url="",
        mobile_url="",
        structured_metrics={"order_count": 10},
    )
    wc, _ = render_webhook_payload("wecom_webhook", brief)
    assert "127.0.0.1" not in wc["markdown"]["content"]
    assert "打开电脑驾驶舱" not in wc["markdown"]["content"]

    fs, _ = render_webhook_payload("feishu_webhook", brief)
    assert all(el.get("tag") != "action" for el in fs["card"]["elements"])

    dt, _ = render_webhook_payload("dingtalk_webhook", brief)
    assert dt["msgtype"] == "markdown"
    assert "127.0.0.1" not in dt["markdown"]["text"]


def test_preflight_script_json_output() -> None:
    """验证 preflight.sh 真实可执行并输出合法脱敏 JSON（公开仓与研发仓共用）。"""
    if os.name != "nt":
        pf = subprocess.run(
            ["bash", str(REPO_ROOT / "scripts" / "preflight.sh")],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert pf.returncode == 0, pf.stderr
        pf_data = json.loads(pf.stdout)
        assert pf_data["read_only_preflight"] is True
        assert "tools" in pf_data
        assert "ports" in pf_data
        assert "network" in pf_data
        assert str(Path.home()) not in pf.stdout


@pytest.mark.skipif(
    not (
        (REPO_ROOT / "scripts" / "build_public_tree.py").is_file()
        and (REPO_ROOT / "scripts" / "build_release_manifests.py").is_file()
    ),
    reason="仅在含内部发版打包脚本的研发仓运行",
)
def test_public_tree_preflight_public_agents_and_release_bundle(tmp_path: Path) -> None:
    import shutil

    from scripts.build_public_tree import (
        PUBLIC_AGENTS_MARKER,
        PUBLIC_DIRS,
        PUBLIC_FILES,
        ROOT_MAPPINGS,
    )
    from scripts.build_public_tree import build as build_public_tree
    from scripts.build_release_manifests import build_release_bundle
    from scripts.check_public_surface import check as check_public_surface

    # 1) 验证 build_public_tree 产出公开版 AGENTS.md / CLAUDE.md / preflight 且零敏感泄露
    out_tree = tmp_path / "pub_tree"
    source_repo = REPO_ROOT
    if not (REPO_ROOT / ".git").exists():
        # 在无 .git 的隔离导出快照（如 AIQA 沙箱）中，基于当前公开面文件构建临时隔离 git 索引
        snap_repo = tmp_path / "snap_repo"
        snap_repo.mkdir()
        skip_names = {
            ".git",
            ".venv",
            "__pycache__",
            ".mypy_cache",
            ".pytest_cache",
            ".ruff_cache",
            "private",
            "token_cache",
            "snapshots",
        }

        def _ignore(_src: str, names: list[str]) -> set[str]:
            return {
                n
                for n in names
                if n in skip_names
                or n == ".env"
                or n.startswith(".env.")
                or n.endswith(".pyc")
            }

        for dname in PUBLIC_DIRS:
            src_dir = REPO_ROOT / dname
            if src_dir.is_dir():
                shutil.copytree(src_dir, snap_repo / dname, symlinks=False, ignore=_ignore)
        for rel in (*PUBLIC_FILES, *ROOT_MAPPINGS.keys(), "AGENTS.md"):
            src_f = REPO_ROOT / rel
            if src_f.is_file():
                dst_f = snap_repo / rel
                dst_f.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_f, dst_f)
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"}
        }
        subprocess.run(["git", "init", "-q"], cwd=snap_repo, env=clean_env, check=True)
        subprocess.run(["git", "add", "-A"], cwd=snap_repo, env=clean_env, check=True)
        source_repo = snap_repo

    build_public_tree(out_tree, allow_dirty=True, repo_root=source_repo)
    for req in (
        "AGENTS.md",
        "CLAUDE.md",
        "scripts/preflight.sh",
        "scripts/preflight.ps1",
        "scripts/windows-local.ps1",
    ):
        assert (out_tree / req).is_file(), f"缺少公开文件 {req}"
    pub_agents = (out_tree / "AGENTS.md").read_bytes()
    int_agents = (REPO_ROOT / "AGENTS.md").read_bytes()
    assert PUBLIC_AGENTS_MARKER.encode("utf-8") in pub_agents
    assert hashlib.sha256(pub_agents).hexdigest() != hashlib.sha256(int_agents).hexdigest()
    assert not (out_tree / "docs" / "public-agents.md").exists()
    assert not (out_tree / "docs" / "public-claude.md").exists()
    assert check_public_surface(out_tree, [], strict_clean=True) == []

    # 2) 验证 build_release_bundle 双向验签与篡改拦截
    priv, pub = generate_ed25519_keypair()
    dummy_wheel = tmp_path / "shangmao_bot-1.1.2-py3-none-any.whl"
    dummy_wheel.write_bytes(b"PK\x03\x04synthetic-release-wheel")
    bundle = build_release_bundle(
        out_dir=tmp_path / "release_out",
        version="1.1.2",
        base_download_url="https://github.com/shangmao-bot/shangmao-bot/releases/download/v1.1.2",
        private_key_b64=priv,
        key_id="unit-rel-key",
        wheel_path=dummy_wheel,
    )
    rel_bytes = bundle["releases_manifest"].read_bytes()
    manifest, signer = verify_releases_manifest(rel_bytes, extra_pubkeys={"unit-rel-key": pub})
    assert signer == "unit-rel-key"
    assert manifest.latest.version == "1.1.2"
    assert bundle["packs_manifest"].is_file()
    with pytest.raises(SignatureVerificationError):
        verify_releases_manifest(
            rel_bytes.replace(b'"1.1.2"', b'"9.9.9"'), extra_pubkeys={"unit-rel-key": pub}
        )


def test_setup_security_two_step_skip_then_sync_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证先 --skip-db-alter 落盘、启库后再跑 setup-security 时能自动对齐库密并幂等。"""
    import shangmao.instance_env as ie

    monkeypatch.delenv("SMB_PG_APP_PASSWORD", raising=False)
    monkeypatch.delenv("SMB_PG_SUPER_PASSWORD", raising=False)
    monkeypatch.delenv("SMB_LINK_SECRET", raising=False)
    monkeypatch.delenv("SMB_DATABASE_URL", raising=False)
    monkeypatch.delenv("SMB_MIGRATION_DATABASE_URL", raising=False)

    inst = tmp_path / "two_step"
    r1 = setup_instance_security(
        explicit_config_dir=inst,
        pg_port=5449,
        compose_project="two_step_proj",
        alter_db_roles=False,
    )
    assert r1.db_roles_altered is False

    # 模拟 PG 刚启动仍为默认口令，随后被 sync 改成 runtime.env 里的强口令
    live_db = {"postgres": "shangmao_local_dev", "smb_app": "smb_app_local_dev"}
    sync_calls: list[dict[str, Any]] = []

    def _fake_can_connect(*, user: str, password: str, **_kw: Any) -> bool:
        return live_db.get(user) == password

    def _fake_alter(**kw: Any) -> None:
        sync_calls.append(kw)
        assert kw["old_super_pw"] == live_db["postgres"]
        live_db["postgres"] = kw["new_super_pw"]
        live_db["smb_app"] = kw["new_app_pw"]

    monkeypatch.setattr(ie, "_pg_role_can_connect", _fake_can_connect)
    monkeypatch.setattr(ie, "_alter_and_verify_pg_roles", _fake_alter)

    r2 = setup_instance_security(explicit_config_dir=inst, alter_db_roles=True)
    assert r2.db_roles_altered is True
    assert r2.app_password_rotated is False
    assert len(sync_calls) == 1

    # 第三次重跑：PG 已与 runtime.env 对齐，真正幂等不再改密
    r3 = setup_instance_security(explicit_config_dir=inst, alter_db_roles=True)
    assert r3.db_roles_altered is False
    assert len(sync_calls) == 1


def test_doctor_requirement_marker_filter() -> None:
    """doctor 依赖检查遵循 PEP 508 平台 marker，不在非 Windows 上误报缺 tzdata。"""
    import sys

    from shangmao.cli import _requirement_applies

    name, applies = _requirement_applies("tzdata>=2024.1; sys_platform == 'win32'")
    assert name == "tzdata"
    assert applies is (sys.platform == "win32")
    name2, applies2 = _requirement_applies("fastapi>=0.115")
    assert name2 == "fastapi"
    assert applies2 is True
