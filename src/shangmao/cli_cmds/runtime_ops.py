"""CLI 运行时初始化（setup-security）、数据库管理（db）与 Web 服务启动（serve）处理器。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from shangmao.cli_cmds.admin_ops import _UvicornSigRedactFilter


def _run_setup_security_cmd(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> int:
    """执行 smb setup-security 实例安全初始化。"""
    from shangmao.instance_env import RuntimeEnvError, setup_instance_security

    try:
        sec_res = setup_instance_security(
            explicit_config_dir=args.config_dir,
            pg_host=args.pg_host,
            pg_port=args.pg_port,
            db_name=args.db_name,
            compose_project=args.compose_project,
            rotate=bool(args.rotate),
            alter_db_roles=not bool(args.skip_db_alter),
        )
    except RuntimeEnvError as exc:
        parser.exit(2, f"安全初始化失败：{exc}\n")
    if args.json:
        print(json.dumps(sec_res.to_public_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"PASS  实例安全配置已原子落盘（0600）：{sec_res.runtime_env_path}")
        print(
            f"      PG={sec_res.pg_host}:{sec_res.pg_port}/{sec_res.db_name}"
            f"  compose={sec_res.compose_project}"
            f"  db_roles_altered={sec_res.db_roles_altered}"
        )
        print(
            f"      指纹：app={sec_res.app_password_fingerprint}"
            f"  super={sec_res.super_password_fingerprint}"
            f"  link_secret={sec_res.link_secret_fingerprint}"
        )
    return 0


def _run_db_cmd(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """执行 smb db start/stop/status/upgrade/current 命令。"""
    from sqlalchemy import create_engine, text

    from shangmao.config import Settings
    from shangmao.db.embedded_pg import (
        start_embedded_pg,
        status_embedded_pg,
        stop_embedded_pg,
    )
    from shangmao.db.migrations import get_head_revision, upgrade_database

    try:
        if args.db_command == "start":
            pg_res = start_embedded_pg(
                config_dir=args.config_dir,
                pg_port=args.pg_port,
                db_name=args.db_name,
            )
            if args.json:
                print(json.dumps(pg_res.to_public_dict(), ensure_ascii=False, indent=2))
            else:
                state = "已在运行" if pg_res.already_running else "已启动"
                vec_note = (
                    "已启用 pgvector"
                    if pg_res.vector_available
                    else "标准 PG16 模式（无 pgvector，向量列自动降级为 TEXT）"
                )
                print(
                    f"PASS  免 Docker 内置 PostgreSQL {pg_res.pg_version} {state}："
                    f"{pg_res.host}:{pg_res.port}/{pg_res.db_name}（pid={pg_res.pid}，{vec_note}）"
                )
                print(f"      数据目录：{pg_res.data_dir}")
            return 0
        if args.db_command == "stop":
            pg_res = stop_embedded_pg(config_dir=args.config_dir)
            if args.json:
                print(json.dumps(pg_res.to_public_dict(), ensure_ascii=False, indent=2))
            else:
                print(
                    f"PASS  内置 PostgreSQL {pg_res.pg_version} 已停止"
                    f"（数据目录保留：{pg_res.data_dir}）"
                )
            return 0
        if args.db_command == "status":
            pg_res = status_embedded_pg(config_dir=args.config_dir, pg_port=args.pg_port)
            if args.json:
                print(json.dumps(pg_res.to_public_dict(), ensure_ascii=False, indent=2))
            else:
                label = (
                    f"运行中（pid={pg_res.pid}，{pg_res.host}:{pg_res.port}）"
                    if pg_res.running
                    else "未运行"
                )
                print(f"INFO  内置 PostgreSQL {pg_res.pg_version}：{label}")
                print(f"      数据目录：{pg_res.data_dir}")
            return 0
        if args.db_command == "upgrade":
            head = upgrade_database(args.revision)
            print(f"数据库迁移已完成（head={head}）")
            return 0
        if args.db_command == "current":
            head = get_head_revision()
            settings = Settings()
            eng = create_engine(
                settings.migration_database_url, connect_args={"connect_timeout": 3}
            )
            try:
                with eng.connect() as db_conn:
                    has_ver = db_conn.execute(
                        text("SELECT to_regclass('alembic_version')")
                    ).scalar()
                    current = (
                        db_conn.execute(
                            text("SELECT version_num FROM alembic_version")
                        ).scalar()
                        if has_ver
                        else None
                    )
            finally:
                eng.dispose()
            if args.json:
                print(
                    json.dumps(
                        {
                            "current": current,
                            "head": head,
                            "up_to_date": bool(current and current == head),
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(f"当前迁移版本={current or '未初始化'}  目标头版本={head}")
            return 0
    except Exception as exc:
        parser.exit(2, f"数据库迁移命令失败：{exc}\n")
    return 0


def _check_port_available(host: str, port: int) -> str | None:
    """启动 uvicorn 前探测监听端口是否已被占用，冲突时给出中文处理指引。"""
    import socket

    if not port or port <= 0:
        return None
    probe_host = "127.0.0.1" if host in {"0.0.0.0", ""} else ("::1" if host == "::" else host)
    try:
        with socket.create_connection((probe_host, port), timeout=0.3):
            return (
                f"端口 {port} 已被其他进程占用（{probe_host}:{port} 已响应）。\n"
                "请先停掉旧服务，或改用其他端口启动："
                f"uv run smb serve --port {port + 1}"
            )
    except OSError:
        pass

    family = socket.AF_INET6 if ":" in host and host != "" else socket.AF_INET
    bind_host = host or "127.0.0.1"
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((bind_host, port))
    except OSError as exc:
        return (
            f"无法监听端口 {bind_host}:{port}（{exc}）。\n"
            f"请检查端口是否被占用或无权限，可改用其他端口：uv run smb serve --port {port + 1}"
        )
    return None


def _warn_if_db_not_ready() -> None:
    """启动前快速检查 PostgreSQL 连通性与迁移状态，异常时仅告警不阻塞 /readyz 诊断。"""
    from sqlalchemy import text
    from sqlalchemy.exc import SQLAlchemyError

    from shangmao.db.engine import app_engine

    try:
        with app_engine().connect() as conn:
            has_auth = bool(
                conn.execute(
                    text("SELECT to_regprocedure('public.fn_auth_has_admin(text)') IS NOT NULL")
                ).scalar()
            )
    except SQLAlchemyError:
        print(
            "警告：当前无法连接本地 PostgreSQL 数据库，Web 页面将提示数据库未就绪。"
            "建议先运行 `uv run smb db start` 并通过 `/readyz` 复查状态。",
            file=sys.stderr,
            flush=True,
        )
        return
    if not has_auth:
        print(
            "警告：数据库尚缺少最新认证/业务表结构迁移，"
            "请先运行 `uv run smb db upgrade` 后再使用工作台。",
            file=sys.stderr,
            flush=True,
        )


def _run_serve_cmd(
    args: argparse.Namespace, folder: Path, parser: argparse.ArgumentParser
) -> int:
    """执行 smb serve 启动工作台服务（含回环 HostGuard、日志脱敏与调度器）。"""
    import logging

    import uvicorn
    from sqlalchemy import text

    from shangmao.api.app import create_app
    from shangmao.auth.network_info import (
        build_lan_allowed_hosts,
        detect_lan_ipv4_addresses,
    )
    from shangmao.config import Settings
    from shangmao.db.engine import owner_engine
    from shangmao.demo import DEMO_TENANT
    from shangmao.security.startup_guard import (
        StartupSecurityError,
        is_loopback_host,
        validate_serve_startup,
    )

    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _UvicornSigRedactFilter) for f in access_logger.filters):
        access_logger.addFilter(_UvicornSigRedactFilter())

    effective_host = (
        "0.0.0.0"
        if getattr(args, "lan", False) and args.host == "127.0.0.1"
        else args.host
    )
    demo_enabled = os.getenv("SMB_DEMO_MODE") == "1"

    try:
        settings = Settings()
    except ValueError as exc:
        parser.exit(2, f"启动安全校验失败：\n{exc}\n")

    def _db_has_non_demo_data() -> bool:
        try:
            with owner_engine().connect() as conn:
                row = conn.execute(
                    text(
                        "SELECT EXISTS ("
                        "  SELECT 1 FROM std_customers WHERE tenant_id <> :demo LIMIT 1"
                        ") OR EXISTS ("
                        "  SELECT 1 FROM std_sales_orders WHERE tenant_id <> :demo LIMIT 1"
                        ")"
                    ),
                    {"demo": DEMO_TENANT},
                ).scalar()
                return bool(row)
        except Exception:
            # 无法确认库内无企业数据时 Fail-Closed 视为可能混库
            return True

    try:
        validate_serve_startup(
            settings=settings,
            host=effective_host,
            demo_mode=demo_enabled,
            local_tenant=args.local_tenant,
            has_non_demo_data_fn=_db_has_non_demo_data,
        )
    except StartupSecurityError as exc:
        parser.exit(2, f"启动安全校验失败：\n{exc}\n")

    if is_loopback_host(effective_host):
        allowed_hosts = ["127.0.0.1", "localhost", "::1"]
    else:
        allowed_hosts = build_lan_allowed_hosts(config_dir=folder)

    port_err = _check_port_available(effective_host, int(args.port))
    if port_err:
        print(f"启动失败：{port_err}", file=sys.stderr, flush=True)
        return 3

    _warn_if_db_not_ready()

    if args.port:
        print(f"工作台 http://{effective_host}:{args.port}/", flush=True)
        if is_loopback_host(effective_host):
            print(
                "Host 白名单防 DNS Rebinding 已开启（默认仅放行 127.0.0.1/localhost/::1；"
                "若走公网反向代理/Tunnel，请配 SMB_PUBLIC_BASE_URL 或 SMB_ALLOWED_HOSTS）",
                flush=True,
            )
        else:
            for lan_ip in detect_lan_ipv4_addresses():
                print(f"局域网访问 http://{lan_ip}:{args.port}/login", flush=True)
                print(f"手机版入口 http://{lan_ip}:{args.port}/m", flush=True)
            print(
                f"Host 白名单防 DNS Rebinding 已开启：{', '.join(allowed_hosts or [])}",
                flush=True,
            )
    identity = None
    if args.local_tenant:
        if (
            not is_loopback_host(effective_host)
            or not os.getenv("SMB_LOCAL_PASSWORD")
            or not os.getenv("SMB_LINK_SECRET")
        ):
            parser.error("企业本机登录需要回环地址，以及 SMB_LOCAL_PASSWORD、SMB_LINK_SECRET")
        identity = (args.local_tenant, args.local_user, args.local_role)
    if demo_enabled and not os.getenv("SMB_LINK_SECRET"):
        import secrets

        os.environ["SMB_LINK_SECRET"] = secrets.token_urlsafe(32)
    if not demo_enabled and is_loopback_host(effective_host) and not os.getenv(
        settings.link_secret_env
    ):
        print(
            "提示：当前未配置电子回单签名密钥，点开订单回单将返回 503；"
            "建议先在本机运行 `uv run smb setup-security` 完成持久安全初始化。",
            file=sys.stderr,
            flush=True,
        )
    scheduler_flag = (
        not demo_enabled
        and settings.environment != "test"
        and os.getenv("SMB_SCHEDULER", "").strip().lower() not in {"0", "off", "false"}
    )
    trusted_proxy_cidrs = (os.getenv("SMB_TRUSTED_PROXY_CIDRS") or "").strip()
    if (os.getenv("SMB_PUBLIC_BASE_URL") or "").strip() and not trusted_proxy_cidrs:
        print(
            "安全提示：检测到已配置 SMB_PUBLIC_BASE_URL 但未配置 SMB_TRUSTED_PROXY_CIDRS；"
            "若经本机反向代理/Cloudflare Tunnel 对外提供服务，建议配置 "
            "SMB_TRUSTED_PROXY_CIDRS=127.0.0.1/32（Cloudflare 场景再加 "
            "SMB_TRUSTED_CLOUDFLARE_PROXY=1），以便登录限流按真实客户端 IP 独立计数。",
            file=sys.stderr,
            flush=True,
        )
    # 统一由 create_app 最外层 TrustedProxyMiddleware 解析可信代理头（保留 smb_raw_peer 供
    # CF-Connecting-IP 与限流器使用），避免 uvicorn ProxyHeadersMiddleware 抢先覆盖 client。
    uvicorn.run(
        create_app(
            config_dir=folder,
            local_identity=identity,
            allowed_hosts=allowed_hosts,
            enable_scheduler=scheduler_flag,
            bound_host=effective_host,
            bound_port=args.port,
        ),
        host=effective_host,
        port=args.port,
        proxy_headers=False,
    )
    return 0
