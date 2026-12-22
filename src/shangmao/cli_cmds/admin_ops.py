"""CLI 管理、运维体检、账号管理、更新与一键开看板命令处理器。"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from typing import Any


def _requirement_applies(requirement: str) -> tuple[str, bool]:
    """解析 PEP 508 依赖串，忽略可选 extra 与不匹配当前平台的条件依赖（如 win32 的 tzdata）。"""
    try:
        from packaging.requirements import Requirement

        req = Requirement(requirement)
        if req.marker is not None and not req.marker.evaluate():
            return req.name, False
        return req.name, True
    except Exception:
        name = re.split(r"[<>=!~; \[\]]", requirement, maxsplit=1)[0]
        if ";" in requirement:
            marker = requirement.split(";", 1)[1].strip()
            if "extra ==" in marker:
                return name, False
            m_eq = re.search(r"sys_platform\s*==\s*['\"]([^'\"]+)['\"]", marker)
            if m_eq and sys.platform != m_eq.group(1):
                return name, False
            m_ne = re.search(r"sys_platform\s*!=\s*['\"]([^'\"]+)['\"]", marker)
            if m_ne and sys.platform == m_ne.group(1):
                return name, False
        return name, True


def doctor(config: Path | None = None) -> int:
    checks: list[tuple[str, bool, str]] = []
    checks.append(("Python ≥3.11", sys.version_info >= (3, 11), "python3.11 -m venv .venv"))
    missing = []
    for requirement in distribution("shangmao-bot").requires or []:
        name, applies = _requirement_applies(requirement)
        if not applies:
            continue
        try:
            distribution(name)
        except PackageNotFoundError:
            missing.append(name)
    checks.append(("Python 依赖 " + " ".join(missing), not missing, "python -m pip install -e ."))
    if missing:
        print(f"FAIL  缺少依赖 {', '.join(missing)}  → python -m pip install -e .")
        return 1

    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError, SQLAlchemyError

    from shangmao.config import Settings, config_directory
    from shangmao.db.session import rls_session
    from shangmao.demo import DEMO_IDENTITY, DEMO_TENANT

    folder = config_directory(config)
    checks.append((f"配置目录 {folder}", folder.is_dir(), "smb init"))
    settings = Settings()
    valid = False
    try:
        url = make_url(settings.database_url)
        valid = url.get_backend_name() == "postgresql" and url.username == "smb_app"
    except ArgumentError:
        pass
    checks.append(("SMB_DATABASE_URL", valid, "unset SMB_DATABASE_URL  # 使用本地开发连接"))
    connected = migrated = seeded = real_loaded = False
    if valid:
        engine = create_engine(url, connect_args={"connect_timeout": 2})
        try:
            with engine.connect() as conn:
                connected = conn.execute(text("SELECT 1")).scalar_one() == 1
                has_version = conn.execute(text("SELECT to_regclass('alembic_version')")).scalar()
            if has_version:
                from shangmao.db.migrations import get_head_revision

                head = get_head_revision()
                with create_engine(settings.migration_database_url).connect() as migration:
                    migrated = (
                        migration.execute(text("SELECT version_num FROM alembic_version")).scalar()
                        == head
                    )
                    if migrated:
                        real_loaded = bool(
                            migration.execute(
                                text(
                                    "SELECT 1 FROM sync_batches"
                                    " WHERE tenant_id NOT IN ('demo', :demo_tenant) LIMIT 1"
                                ),
                                {"demo_tenant": DEMO_TENANT},
                            ).scalar()
                            or migration.execute(
                                text(
                                    "SELECT 1 FROM std_sales_orders"
                                    " WHERE tenant_id NOT IN ('demo', :demo_tenant) LIMIT 1"
                                ),
                                {"demo_tenant": DEMO_TENANT},
                            ).scalar()
                        )
            if migrated:
                with rls_session(*DEMO_IDENTITY, engine=engine) as session:
                    seeded = bool(session.scalar(text("SELECT 1 FROM std_sales_orders LIMIT 1")))
        except SQLAlchemyError:
            pass
        finally:
            engine.dispose()
    if not connected:
        checks.append(
            (
                "PostgreSQL",
                connected,
                "uv run smb db start（免 Docker 内置 PostgreSQL 16；"
                "若改用 Docker 则执行 docker compose up -d --wait）",
            )
        )
    else:
        checks.append(("PostgreSQL", connected, ""))
    checks.append(("迁移版本", migrated, "smb db upgrade"))
    if real_loaded:
        checks.append(("业务数据（已接入真实账套）", True, ""))
    elif seeded:
        checks.append(("演示种子", True, ""))
    from shangmao.security.startup_guard import validate_database_passwords

    pw_errors = validate_database_passwords(settings)
    if settings.environment == "prod":
        checks.append(
            (
                "数据库口令强度（prod）",
                not pw_errors,
                "配置 SMB_PG_APP_PASSWORD 与 SMB_PG_SUPER_PASSWORD（≥12 位随机口令）",
            )
        )
    elif pw_errors:
        print(
            "WARN  当前检测到默认或弱数据库口令（仅限本机开发使用）；"
            "切生产或局域网前请通过 SMB_PG_APP_PASSWORD / SMB_PG_SUPER_PASSWORD 修改。"
        )
    for name, ok, fix in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"  → {fix}"))
    if migrated and not real_loaded and not seeded:
        print(
            "INFO  数据初始化（当前为空库；快速体验可运行 smb seed-demo，"
            "正式自装请直接用 smb connectors 导入企业账套）"
        )
    return int(any(not ok for _, ok, _ in checks))


def _resolve_cli_password(args: argparse.Namespace, parser: argparse.ArgumentParser) -> str:
    pw: str | None = getattr(args, "password", None)
    pw_env: str | None = getattr(args, "password_env", None)
    if pw_env:
        pw = os.environ.get(pw_env, "")
        if not pw:
            parser.exit(2, f"环境变量 {pw_env} 未设置或为空\n")
        return pw
    if pw is not None:
        return pw
    if sys.stdin.isatty():
        import getpass

        first = getpass.getpass("请输入新密码（≥10位且含字母与数字）: ")
        second = getpass.getpass("请再次确认密码: ")
        if first != second:
            parser.exit(2, "两次输入的密码不一致\n")
        return first
    parser.exit(2, "非交互终端请通过 --password-env <环境变量名> 或 --password 传入密码\n")
    return ""


def _run_users_cmd(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """本地多账号 CLI 运维命令（V21-WO-04，防止老板忘记密码锁死）。"""
    from sqlalchemy import text

    from shangmao.auth.service import (
        AuthError,
        admin_reset_user_password,
        create_readonly_api_token,
        create_user_account,
        list_user_accounts,
        normalize_tenant_id,
        normalize_username,
        record_auth_audit,
        revoke_user_sessions,
        unlock_login_failures,
        update_user_account,
    )
    from shangmao.db.session import owner_session

    cmd = args.users_command
    if cmd == "unlock":
        try:
            cleared = unlock_login_failures(
                username=getattr(args, "username", "") or "",
                client_ip=getattr(args, "ip", "") or "",
                unlock_all=bool(getattr(args, "all", False)),
            )
        except AuthError as exc:
            parser.exit(2, f"{exc}\n")
        if args.json:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "cleared_failures": cleared,
                        "username": getattr(args, "username", "") or "",
                        "ip": getattr(args, "ip", "") or "",
                        "unlock_all": bool(getattr(args, "all", False)),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"已解除登录防爆破锁定（清理 {cleared} 条失败计数，完整审计日志已保留）")
        return 0

    if cmd == "list" and not getattr(args, "tenant", None):
        try:
            with owner_session() as session:
                tenant_rows = [
                    str(r[0])
                    for r in session.execute(
                        text("SELECT DISTINCT tenant_id FROM sys_users ORDER BY tenant_id")
                    ).all()
                ]
                if not tenant_rows:
                    if args.json:
                        print(
                            json.dumps(
                                {"tenant_id": None, "users": []}, ensure_ascii=False, indent=2
                            )
                        )
                    else:
                        print(
                            "当前尚无本地账号（可使用 smb users create --tenant <租户> ... 创建）"
                        )
                    return 0
                if len(tenant_rows) == 1:
                    resolved_t = tenant_rows[0]
                    accounts = list_user_accounts(session, tenant_id=resolved_t)
                    if args.json:
                        print(
                            json.dumps(
                                {
                                    "tenant_id": resolved_t,
                                    "users": [a.to_public_dict() for a in accounts],
                                },
                                ensure_ascii=False,
                                indent=2,
                            )
                        )
                    else:
                        for a in accounts:
                            state = "启用" if a.is_active else "停用"
                            rep = f" [业务员={a.sales_rep_id}]" if a.sales_rep_id else ""
                            print(
                                f"  #{a.user_pk:<3d} {a.username:<18s} {a.role:<8s}"
                                f" {state}  {a.display_name}{rep}"
                            )
                    return 0
                all_accounts = [
                    acct
                    for t_id in tenant_rows
                    for acct in list_user_accounts(session, tenant_id=t_id)
                ]
            if args.json:
                print(
                    json.dumps(
                        {
                            "tenant_id": None,
                            "tenants": tenant_rows,
                            "users": [a.to_public_dict() for a in all_accounts],
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                for a in all_accounts:
                    state = "启用" if a.is_active else "停用"
                    rep = f" [业务员={a.sales_rep_id}]" if a.sales_rep_id else ""
                    print(
                        f"  [{a.tenant_id}] #{a.user_pk:<3d} {a.username:<18s} {a.role:<8s}"
                        f" {state}  {a.display_name}{rep}"
                    )
            return 0
        except AuthError as exc:
            parser.exit(2, f"{exc}\n")

    try:
        tenant = normalize_tenant_id(args.tenant)
    except AuthError as exc:
        parser.exit(2, f"{exc}\n")

    def _find_user_pk(session: Any, username_raw: str) -> tuple[int, str]:
        uname = normalize_username(username_raw)
        row = (
            session.execute(
                text(
                    "SELECT user_pk, username FROM sys_users"
                    " WHERE tenant_id = :t AND username = :u"
                ),
                {"t": tenant, "u": uname},
            )
            .mappings()
            .first()
        )
        if row is None:
            raise AuthError(f"租户 {tenant} 下未找到账号 {uname}", status_code=404)
        return int(row["user_pk"]), str(row["username"])

    try:
        if cmd == "list":
            with owner_session() as session:
                accounts = list_user_accounts(session, tenant_id=tenant)
            if args.json:
                print(
                    json.dumps(
                        {"tenant_id": tenant, "users": [a.to_public_dict() for a in accounts]},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                if not accounts:
                    print(f"租户 {tenant} 尚无本地账号")
                for a in accounts:
                    state = "启用" if a.is_active else "停用"
                    rep = f" [业务员={a.sales_rep_id}]" if a.sales_rep_id else ""
                    print(
                        f"  #{a.user_pk:<3d} {a.username:<18s} {a.role:<8s}"
                        f" {state}  {a.display_name}{rep}"
                    )
            return 0

        if cmd == "create":
            pw = _resolve_cli_password(args, parser)
            with owner_session() as session:
                acct = create_user_account(
                    session,
                    tenant_id=tenant,
                    username=args.username,
                    display_name=args.display_name,
                    role=args.role,
                    password=pw,
                    sales_rep_id=args.sales_rep_id,
                    must_change_password=bool(args.must_change),
                    created_by="cli",
                )
            record_auth_audit(
                tenant_id=tenant,
                event_type="user_created",
                username=acct.username,
                actor_user_id="cli",
                success=True,
                detail={"role": acct.role, "via": "cli"},
            )
            if args.json:
                print(json.dumps(acct.to_public_dict(), ensure_ascii=False, indent=2))
            else:
                print(f"已创建账号 {acct.username}（岗位={acct.role}，姓名={acct.display_name}）")
            return 0

        if cmd == "reset-password":
            pw = _resolve_cli_password(args, parser)
            with owner_session() as session:
                upk, uname = _find_user_pk(session, args.username)
                acct, revoked = admin_reset_user_password(
                    session,
                    tenant_id=tenant,
                    user_pk=upk,
                    new_password=pw,
                    must_change_password=not bool(args.no_must_change),
                )
            record_auth_audit(
                tenant_id=tenant,
                event_type="password_reset",
                username=uname,
                actor_user_id="cli",
                success=True,
                detail={"revoked_sessions": revoked, "via": "cli"},
            )
            if args.json:
                print(
                    json.dumps(
                        {"user": acct.to_public_dict(), "revoked_sessions": revoked},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(f"已重置 {uname} 密码，并强制下线 {revoked} 个旧会话")
            return 0

        if cmd in {"disable", "enable"}:
            target_active = cmd == "enable"
            with owner_session() as session:
                upk, uname = _find_user_pk(session, args.username)
                acct, revoked_flag = update_user_account(
                    session,
                    tenant_id=tenant,
                    user_pk=upk,
                    is_active=target_active,
                )
            record_auth_audit(
                tenant_id=tenant,
                event_type="user_updated",
                username=uname,
                actor_user_id="cli",
                success=True,
                detail={"is_active": target_active, "sessions_revoked": revoked_flag, "via": "cli"},
            )
            if args.json:
                print(json.dumps(acct.to_public_dict(), ensure_ascii=False, indent=2))
            else:
                print(f"已{'启用' if target_active else '停用'}账号 {uname}")
            return 0

        if cmd == "revoke-sessions":
            with owner_session() as session:
                upk, uname = _find_user_pk(session, args.username)
            revoked = revoke_user_sessions(upk, reason="cli_revoke")
            record_auth_audit(
                tenant_id=tenant,
                event_type="sessions_revoked",
                username=uname,
                actor_user_id="cli",
                success=True,
                detail={"revoked_sessions": revoked, "via": "cli"},
            )
            if args.json:
                print(
                    json.dumps({"username": uname, "revoked_sessions": revoked}, ensure_ascii=False)
                )
            else:
                print(f"已作废 {uname} 的 {revoked} 个活跃会话/令牌")
            return 0

        if cmd == "create-token":
            with owner_session() as session:
                upk, uname = _find_user_pk(session, args.username)
            sid, raw_token = create_readonly_api_token(
                tenant_id=tenant,
                user_pk=upk,
                label=args.label,
                ttl_days=args.ttl_days,
            )
            record_auth_audit(
                tenant_id=tenant,
                event_type="api_token_created",
                username=uname,
                actor_user_id="cli",
                success=True,
                detail={"session_id": sid, "label": args.label, "read_only": True, "via": "cli"},
            )
            if args.json:
                print(
                    json.dumps(
                        {
                            "session_id": sid,
                            "username": uname,
                            "read_only": True,
                            "label": args.label,
                            "token": raw_token,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(f"已签发只读 API 令牌（仅显示这一次，请妥善保管）：\n{raw_token}")
            return 0
    except AuthError as exc:
        parser.exit(2, f"{exc}\n")

    parser.exit(2, f"未知 users 子命令: {cmd}\n")
    return 2


def _run_update_cmd(
    args: argparse.Namespace,
    folder: Path,
    parser: argparse.ArgumentParser,
) -> int:
    """核心程序版本检测与受控安全升级命令（V21-WO-08）。"""
    from shangmao.updater.app_updater import (
        AppUpdateError,
        apply_app_update,
        check_app_update,
        default_backup_dir,
    )
    from shangmao.updater.trust import SignatureVerificationError

    cmd = args.update_command
    try:
        if cmd == "check":
            res = check_app_update(
                manifest_url=args.manifest_url,
                mirror_url=args.mirror_url,
            )
            if args.json:
                print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
            elif res.update_available:
                print(
                    f"发现新版本 v{res.latest_version}（当前本机 v{res.current_version}）\n"
                    f"发布时间：{res.published_at}\n"
                    f"签名公钥：{res.signer_key_id}\n"
                    f"变更说明：{res.changelog or '详见发布说明'}\n"
                    "升级命令：uv run smb update apply（升级前将自动 pg_dump 备份数据库）"
                )
            else:
                print(f"当前本机版本 v{res.current_version} 已是最新签名版本。")
            return 0

        if cmd == "apply":
            backup_dir = (
                args.backup_dir if args.backup_dir is not None else default_backup_dir(folder)
            )
            report = apply_app_update(
                manifest_url=args.manifest_url,
                mirror_url=args.mirror_url,
                backup_dir=backup_dir,
                dry_run=bool(args.dry_run),
            )
            if args.json:
                print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(
                    f"升级状态：{report.status}（{report.from_version} -> {report.target_version}）"
                )
                for step in report.steps:
                    flag = "PASS" if step["ok"] else "FAIL"
                    print(f"  [{flag}] {step['step']}: {step['detail']}")
                if report.error:
                    print(f"错误：{report.error}")
                if report.rollback_hints:
                    print("回滚与恢复指引：")
                    for hint in report.rollback_hints:
                        print(f"  {hint}")
            return 0 if report.ok else 1
    except (AppUpdateError, SignatureVerificationError, ValueError) as exc:
        parser.exit(2, f"核心版本更新失败：{exc}\n")

    parser.exit(2, f"未知 update 子命令: {cmd}\n")
    return 2


def _run_open_cockpit_cmd(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """零表单本机直达驾驶舱：自动补建 0600 本机老板账号并用一次性回环票据开原生浏览器。"""
    import webbrowser
    from urllib.parse import quote

    from shangmao.auth.qr_login import QrTicketError, issue_qr_ticket
    from shangmao.auth.service import AuthError, ensure_local_boss_account
    from shangmao.instance_env import trusted_instance_dir
    from shangmao.security.startup_guard import is_loopback_host

    host = str(args.host or "127.0.0.1").strip()
    if not is_loopback_host(host):
        parser.exit(2, "open-cockpit 仅限本机回环地址（127.0.0.1 / localhost）使用\n")
    port = int(args.port)
    if port < 1 or port > 65535:
        parser.exit(2, f"端口号超出有效范围（1~65535）：{port}\n")

    if not getattr(args, "skip_health_check", False):
        import httpx

        # /healthz 只证明 Web 进程存活。确认数据库就绪后才能建号、签票。
        url = f"http://{host}:{port}/readyz"
        try:
            response = httpx.get(url, trust_env=False, timeout=3)
        except httpx.HTTPError:
            parser.exit(
                2,
                f"无法连接本地看板 {url}。请先运行 uv run smb serve --port {port}，"
                "若服务已启动，请用 uv run smb doctor 检查数据库。\n",
            )
        try:
            state = response.json()
        except ValueError:
            state = None
        if not isinstance(state, dict):
            parser.exit(2, f"{url} 响应无效，请核对看板端口。\n")
        if response.status_code != 200 or state.get("status") != "ready":
            if state.get("database") == "unavailable":
                parser.exit(2, "数据库不可用，请运行 uv run smb db start，再用 smb doctor 复查。\n")
            if state.get("migrations") == "missing":
                parser.exit(2, "数据库迁移未完成，请备份后运行 uv run smb db upgrade。\n")
            parser.exit(2, f"{url} 未就绪，请核对看板端口并运行 uv run smb doctor。\n")

    runtime_dir = trusted_instance_dir(getattr(args, "config_dir", None))
    try:
        boss_info = ensure_local_boss_account(
            tenant_id=str(args.tenant or "default"),
            runtime_dir=runtime_dir,
        )
        ticket = issue_qr_ticket(
            tenant_id=str(boss_info["tenant_id"]),
            issuer_user_pk=int(boss_info["user_pk"]),
            target_user_pk=int(boss_info["user_pk"]),
            ttl_seconds=int(args.ttl),
            client_ip="127.0.0.1",
            actor_username=str(boss_info["username"]),
        )
    except (AuthError, QrTicketError) as exc:
        parser.exit(2, f"生成本机驾驶舱直达入口失败：{exc}\n")

    enter_url = f"http://{host}:{port}/local-enter?t={quote(ticket.raw_token, safe='')}"

    shortcut_payload: dict[str, Any] | None = None
    shortcut_warning: str | None = None
    from shangmao.desktop_shortcut import (
        DEFAULT_SHORTCUT_NAME,
        create_cockpit_shortcut,
        should_auto_create_shortcut,
    )

    no_shortcut = bool(getattr(args, "no_shortcut", False))
    shortcut_dir = getattr(args, "shortcut_dir", None)
    shortcut_name = str(getattr(args, "shortcut_name", DEFAULT_SHORTCUT_NAME) or "")
    if should_auto_create_shortcut(no_shortcut=no_shortcut, explicit_output_dir=shortcut_dir):
        try:
            sc_res = create_cockpit_shortcut(
                host=host,
                port=port,
                name=shortcut_name or DEFAULT_SHORTCUT_NAME,
                output_dir=shortcut_dir,
                config_dir=runtime_dir,
            )
            shortcut_payload = sc_res.to_public_dict()
        except Exception as exc:
            shortcut_warning = f"自动生成桌面快捷方式失败（不影响本次打开看板）：{exc}"

    browser_opened = False
    if not bool(getattr(args, "no_open", False)):
        if sys.platform == "win32" and hasattr(os, "startfile"):
            try:
                os.startfile(enter_url)  # type: ignore[attr-defined]
                browser_opened = True
            except Exception:
                browser_opened = bool(webbrowser.open(enter_url, new=2))
        else:
            browser_opened = bool(webbrowser.open(enter_url, new=2))

    payload = {
        "ok": True,
        "tenant_id": boss_info["tenant_id"],
        "username": boss_info["username"],
        "display_name": boss_info["display_name"],
        "role": boss_info["role"],
        "created": bool(boss_info["created"]),
        "credentials_file": boss_info.get("credentials_file"),
        "ttl_seconds": ticket.ttl_seconds,
        "expires_at": ticket.expires_at.isoformat(),
        "browser_opened": browser_opened,
        "enter_url": enter_url,
        "shortcut": shortcut_payload,
        "shortcut_warning": shortcut_warning,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        action = (
            "已自动创建本机老板账号并保存至 0600 凭据文件"
            if payload["created"]
            else "已复用本机老板账号"
        )
        print(f"PASS  {action}（tenant={payload['tenant_id']}, user={payload['username']}）")
        if payload["credentials_file"]:
            print(f"      凭据备份（仅本机 0600 可读）：{payload['credentials_file']}")
        if shortcut_payload is not None:
            print(f"      已生成桌面快捷方式（啄客 Logo）：{shortcut_payload['shortcut_path']}")
            if shortcut_payload["shortcut_path"] != shortcut_payload["launcher_html_path"]:
                print(f"      本地智能入口网页：{shortcut_payload['launcher_html_path']}")
            if not shortcut_payload["icon_applied"]:
                print(f"      图标提示：{shortcut_payload['icon_note']}")
        elif shortcut_warning:
            print(f"      提示：{shortcut_warning}")
        if getattr(args, "no_open", False):
            print(f"      直达链接（{payload['ttl_seconds']} 秒内有效，用完即作废）：{enter_url}")
        elif browser_opened:
            print("      已请求系统原生浏览器打开看板。")
        else:
            parser.exit(2, "未能打开浏览器，请检查默认浏览器后重新运行 smb open-cockpit。\n")
    return 0


def _run_create_shortcut_cmd(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """在桌面（或指定目录）生成带啄客 Logo 的本地联网看板快捷方式。"""
    from shangmao.desktop_shortcut import (
        DEFAULT_COCKPIT_ROUTE,
        DEFAULT_SHORTCUT_NAME,
        ShortcutError,
        create_cockpit_shortcut,
    )

    try:
        res = create_cockpit_shortcut(
            host=str(getattr(args, "host", "127.0.0.1") or "127.0.0.1"),
            port=int(getattr(args, "port", 8000)),
            route=str(getattr(args, "path", DEFAULT_COCKPIT_ROUTE) or DEFAULT_COCKPIT_ROUTE),
            target_url=getattr(args, "url", None),
            name=str(getattr(args, "name", DEFAULT_SHORTCUT_NAME) or DEFAULT_SHORTCUT_NAME),
            output_dir=getattr(args, "output_dir", None),
            config_dir=getattr(args, "config_dir", None),
            shortcut_format=str(getattr(args, "format", "auto") or "auto"),
            apply_icon=not bool(getattr(args, "no_icon", False)),
        )
    except (ShortcutError, OSError, ValueError) as exc:
        parser.exit(2, f"生成桌面快捷方式失败：{exc}\n")

    payload = res.to_public_dict()
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"PASS  已生成啄客AI 看板快捷方式：{res.shortcut_path}")
        if res.shortcut_path != res.launcher_html_path:
            print(f"      本地智能入口网页：{res.launcher_html_path}")
        print(f"      连接地址：{res.target_url}")
        print(f"      图标状态：{res.icon_note}")
        if not res.used_desktop and getattr(args, "output_dir", None) is None:
            print("      提示：未检测到系统桌面目录，已保存至实例 shortcuts 目录。")
    return 0


class _UvicornSigRedactFilter:
    """脱敏 uvicorn 访问日志中的 sig= 与 t= 一次性签名/登录票据，防止本地回执落盘令牌。"""

    def __init__(self) -> None:
        import re

        self._sig_re = re.compile(r"([?&](?:sig|t)=)[^&\s\"']+")

    def filter(self, record: object) -> bool:
        msg = getattr(record, "msg", None)
        if isinstance(msg, str):
            record.msg = self._sig_re.sub(r"\1[REDACTED]", msg)  # type: ignore[attr-defined]
        args = getattr(record, "args", None)
        if isinstance(args, tuple):
            record.args = tuple(  # type: ignore[attr-defined]
                self._sig_re.sub(r"\1[REDACTED]", a) if isinstance(a, str) else a
                for a in args
            )
        return True
